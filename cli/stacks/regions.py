"""Which Region each stack is deployed to and destroyed in.

``RegionsMixin`` maps a stack name to its Region through cdk.json, and decides
when a regional API bridge whose Region was removed from cdk.json may be
deleted directly through CloudFormation.
"""

from __future__ import annotations

import json
from functools import lru_cache

from gco.stacks.constants import (
    known_cloudformation_regions,
    validated_deployment_partition,
    validated_regional_deployment_regions,
)

from .base import StackManagerBase, logger
from .ordering import _is_pre_regional_stack, _persistent_stack_region


@lru_cache(maxsize=1)
def _known_cloudformation_regions() -> frozenset[str]:
    """Return every AWS SDK-known Region that exposes CloudFormation."""
    return known_cloudformation_regions()


class RegionsMixin(StackManagerBase):
    """Resolve the Region of each stack."""

    def _validated_regional_api_region(self, stack_name: str) -> str | None:
        """Return an exact project bridge's SDK-known CloudFormation Region."""
        bridge_prefix = f"{self.config.project_name}-regional-api-"
        if not stack_name.startswith(bridge_prefix):
            return None

        region = stack_name[len(bridge_prefix) :]
        if not region:
            return None
        try:
            return region if region in _known_cloudformation_regions() else None
        except Exception:
            logger.debug(
                "Could not validate regional API bridge Region for %s",
                stack_name,
                exc_info=True,
            )
            return None

    def _configured_regional_api_regions(
        self,
    ) -> tuple[frozenset[str], str] | None:
        """Read valid root regions and their partition for orphan deletion.

        Returning ``None`` means the configuration could not prove anything:
        missing, unreadable, malformed, wrong-project, incomplete, empty, and
        duplicate Region configurations all fail closed under the same contract
        used by :class:`ConfigLoader`.
        """
        path = self.project_root / "cdk.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            context = data.get("context")
            if not isinstance(context, dict):
                return None
            configured_project = context.get("project_name")
            if (
                not isinstance(configured_project, str)
                or not configured_project
                or configured_project != self.config.project_name
            ):
                return None
            deployment_regions = context.get("deployment_regions")
            if not isinstance(deployment_regions, dict):
                return None

            known_regions = _known_cloudformation_regions()
            for key in ("global", "api_gateway", "monitoring"):
                region = deployment_regions.get(key)
                if not isinstance(region, str) or region not in known_regions:
                    return None

            try:
                regional = validated_regional_deployment_regions(
                    deployment_regions.get("regional"),
                    known_regions=known_regions,
                )
                deployment_partition = validated_deployment_partition(
                    (
                        deployment_regions["global"],
                        deployment_regions["api_gateway"],
                        deployment_regions["monitoring"],
                        *regional,
                    )
                )
            except RuntimeError, ValueError:
                return None
            return frozenset(regional), deployment_partition
        except OSError, UnicodeError, json.JSONDecodeError, TypeError:
            logger.debug(
                "Could not read authoritative regional configuration from %s",
                path,
                exc_info=True,
            )
            return None

    def _get_orphan_regional_api_region(self, stack_name: str) -> str | None:
        """Return a bridge Region only when valid root config proves it absent.

        This result authorizes bypassing CDK and deleting a stack directly via
        CloudFormation. Merely failing a normal configuration lookup can never
        be interpreted as proof that the stack is orphaned.
        """
        region = self._validated_regional_api_region(stack_name)
        if region is None:
            return None
        configured = self._configured_regional_api_regions()
        if configured is None:
            return None
        configured_regions, deployment_partition = configured
        if region in configured_regions:
            return None
        try:
            candidate_partition = validated_deployment_partition((region,))
        except RuntimeError, ValueError:
            return None
        if candidate_partition != deployment_partition:
            return None
        return region

    def _get_destroy_region(self, stack_name: str) -> str:
        """Determine a configured or cryptographically bounded destroy Region.

        Deploy resolution intentionally requires bridge Regions to remain in
        ``cdk.json``. A removed bridge may still resolve through the orphan
        path, but that path validates the exact project-scoped name, SDK-known
        CloudFormation Region, authoritative root configuration, and matching
        AWS partition. Reconciliation must reuse that same proof rather than
        trusting a bridge-shaped suffix independently.
        """
        try:
            region = self._get_deploy_region(stack_name)
        except Exception:
            logger.debug(
                "Configured deploy Region lookup failed for %s; checking orphan shape",
                stack_name,
                exc_info=True,
            )
        else:
            if region:
                return region

        orphan_region = self._get_orphan_regional_api_region(stack_name)
        return orphan_region or self.config.api_gateway_region

    def _get_deploy_region(self, stack_name: str) -> str | None:
        """Determine the target AWS region for a given stack name."""
        from ..config import _load_cdk_json

        cdk_regions = _load_cdk_json()

        # Named stacks are classified by suffix and regional stacks by the
        # ``<project>-`` prefix (#139) so a non-``gco`` deployment resolves
        # regions for its own ``<project>-*`` stacks — otherwise the image
        # mirror (which calls this to pick a regional stack's region) would
        # silently no-op. For the default ``gco`` behaviour is unchanged.
        region: str | None
        if stack_name.endswith("-global"):
            region = cdk_regions.get("global") or self.config.global_region
            return region
        if stack_name.endswith("-api-gateway"):
            region = cdk_regions.get("api_gateway") or self.config.api_gateway_region
            return region
        if stack_name.endswith("-monitoring"):
            region = cdk_regions.get("monitoring") or self.config.monitoring_region
            return region
        if stack_name.endswith("-analytics"):
            # The analytics stack shares the API gateway region so the
            # presigned-URL Lambda can hook into the existing /studio/*
            # routes on the same API Gateway.
            region = cdk_regions.get("api_gateway") or self.config.api_gateway_region
            return region

        # Regional API bridges use ``<project>-regional-api-<region>``. Resolve
        # this exact shape before generic regional stacks; otherwise the generic
        # project-prefix branch returns the malformed ``regional-api-<region>``.
        # Requiring a configured deployment region also prevents bridge-shaped
        # typos from being treated as valid AWS regions.
        bridge_prefix = f"{self.config.project_name}-regional-api-"
        if stack_name.startswith(bridge_prefix):
            region = stack_name[len(bridge_prefix) :]
            configured_regions = {str(item) for item in (cdk_regions.get("regional") or [])}
            return region if region in configured_regions else None

        # A Region's persistent bucket: <project>-<region>-persistent, in that
        # Region, which must be configured like a bridge's.
        persistent_region = _persistent_stack_region(
            stack_name, project_name=self.config.project_name
        )
        if persistent_region is not None:
            configured_regions = {str(item) for item in (cdk_regions.get("regional") or [])}
            return persistent_region if persistent_region in configured_regions else None
        # Base regional stacks: {project}-{region}. The region is whatever
        # follows the project prefix (regions contain hyphens, so we strip
        # the known prefix rather than guess a split point).
        prefix = f"{self.config.project_name}-"
        if stack_name.startswith(prefix):
            return stack_name[len(prefix) :]

        return None

    def _regional_stack_region(self, stack_name: str) -> str | None:
        """Return the Region a base regional stack ``<project>-<region>`` names, else None.

        Only base regional stacks own an EKS cluster, its CSI volumes, its
        security group and the ``/{project}/addons/{region}`` parameters. The
        sweeps for those derive the Region from the stack name, so every other
        stack (global, API Gateway, monitoring, analytics, the regional API
        bridges) must yield None rather than a pseudo-Region such as
        ``analytics``, which would send AWS calls to an endpoint like
        ``eks.analytics.amazonaws.com``.
        """
        project_name = self.config.project_name
        prefix = f"{project_name}-"
        if not stack_name.startswith(prefix) or stack_name.endswith("-monitoring"):
            return None
        if _is_pre_regional_stack(stack_name, project_name=project_name):
            return None
        if stack_name.startswith(f"{prefix}regional-api-"):
            return None
        return stack_name[len(prefix) :] or None
