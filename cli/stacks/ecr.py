"""ECR around a deploy: the replication-rule fences, the pre-deploy image mirror
and the lifecycle policies of the project's repositories.

Deploying or destroying the global stack must not delete or overwrite registry
replication rules GCO did not create (see ``cli/ecr_replication.py``). When
``volcano_image_mirror`` is enabled, a regional deploy first mirrors the
third-party images into ECR. Every regional deploy that succeeds then puts the
project's ECR lifecycle policy on the Region's ``<project_name>/*``
repositories that have none (see ``cli/ecr_lifecycle.py``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .base import EcrRepositoryCreatedCallback
from .cdk_json import _find_cdk_json
from .ordering import _is_persistent_stack
from .regions import RegionsMixin

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``EcrMixin._mirror_images_if_enabled`` -> ``diagrams/code_diagrams/cli/stacks/ecr.EcrMixin__mirror_images_if_enabled.html``
#     (PNG: ``diagrams/code_diagrams/cli/stacks/ecr.EcrMixin__mirror_images_if_enabled.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


class EcrMixin(RegionsMixin):
    """Fence ECR replication rules and mirror images before a deploy."""

    def _ecr_replication_context(self) -> dict[str, Any]:
        """The cdk.json context the global stack's replication rule is built from."""
        cdk_json_path = _find_cdk_json()
        if not cdk_json_path:
            return {}
        with open(cdk_json_path, encoding="utf-8") as handle:
            context = json.load(handle).get("context") or {}
        return context if isinstance(context, dict) else {}

    def _ecr_replication_deploy_preflight(self) -> str | None:
        """Why deploying the global stack would break the registry's replication rules.

        See ``cli/ecr_replication.py``. Returns ``None`` when the deploy cannot
        delete or overwrite a rule GCO did not create.
        """
        import boto3

        from cli import ecr_replication as replication

        project = self.config.project_name
        region = self.config.global_region
        context = self._ecr_replication_context()
        managed = (
            replication.desired_gco_rule(context, project_name=project, account_id="") is not None
        )
        state = replication.deployed_state(
            boto3.client("cloudformation", region_name=region), f"{project}-global"
        )
        if not managed and state != "deletes":
            return None
        account_id, rules = replication.read_registry(boto3.client("ecr", region_name=region))
        return replication.deploy_conflict(
            rules,
            desired=replication.desired_gco_rule(
                context, project_name=project, account_id=account_id
            ),
            state=state,
            project_name=project,
            account_id=account_id,
            region=region,
        )

    def _ecr_replication_destroy_preflight(self) -> str | None:
        """Why destroying the global stack would delete replication rules GCO did not create."""
        import boto3

        from cli import ecr_replication as replication

        project = self.config.project_name
        region = self.config.global_region
        state = replication.deployed_state(
            boto3.client("cloudformation", region_name=region), f"{project}-global"
        )
        if state != "deletes":
            return None
        account_id, rules = replication.read_registry(boto3.client("ecr", region_name=region))
        return replication.destroy_conflict(
            rules, state=state, project_name=project, account_id=account_id, region=region
        )

    def _remove_gco_replication_rules(self) -> int:
        """Remove this project's retained replication rule after the global stack is gone."""
        import boto3

        from cli import ecr_replication as replication

        return replication.remove_gco_rules(
            boto3.client("ecr", region_name=self.config.global_region),
            project_name=self.config.project_name,
        )

    def _mirror_target_regions(self, stack_name: str | None, all_stacks: bool) -> list[str]:
        """Regional regions to auto-mirror images for on this deploy.

        Only regional stacks (``gco-<region>``) run a Helm install that needs the
        mirror; the named global / api-gateway / monitoring / analytics stacks do
        not. For ``--all`` the regional regions come straight from cdk.json
        (``deployment_regions.regional``) so no synth is required. Returns a
        de-duplicated, order-stable list. The repository lifecycle policies are
        checked in the same Regions (:meth:`_put_missing_lifecycle_policies`).
        """
        # Derive the prefix from project_name (#139) so a non-``gco``
        # deployment's regional stacks (``<project>-<region>``) are still
        # recognised — otherwise the mirror would silently no-op and the
        # regional Volcano Helm install would have no images to pull.
        prefix = f"{self.config.project_name}-"
        named = {
            f"{prefix}global",
            f"{prefix}api-gateway",
            f"{prefix}monitoring",
            f"{prefix}analytics",
        }
        if all_stacks:
            from ..config import _load_cdk_json

            regional = _load_cdk_json().get("regional") or []
            return list(dict.fromkeys(str(r) for r in regional))

        # Bridge stacks contain no regional Helm consumers and must not trigger
        # image mirroring. Match the exact project-scoped prefix so a project
        # name containing ``regional-api`` remains unambiguous.
        bridge_prefix = f"{self.config.project_name}-regional-api-"
        if stack_name and stack_name.startswith(bridge_prefix):
            return []
        # A persistent-bucket stack holds no Helm consumer either.
        if stack_name and _is_persistent_stack(stack_name, project_name=self.config.project_name):
            return []

        if stack_name and stack_name.startswith(prefix) and stack_name not in named:
            region = self._get_deploy_region(stack_name)
            return [region] if region else []
        return []

    def _mirror_images_if_enabled(
        self,
        stack_name: str | None,
        all_stacks: bool,
        repository_tags: Mapping[str, str] | None = None,
        on_repository_created: EcrRepositoryCreatedCallback | None = None,
    ) -> None:
        """Mirror third-party images into ECR before a regional stack deploys.

        No-op unless ``volcano_image_mirror.enabled`` is set in cdk.json. Mirrors
        every relevant regional region (see :meth:`_mirror_target_regions`); the
        copy is idempotent and skips images already present, so a fresh deploy
        seeds the mirror automatically and repeat deploys cost only a few ECR
        describe calls. Raises **before** any CDK call if an enabled mirror fails,
        so a deploy never points a consumer (e.g. Volcano's ``image_registry``)
        at images that aren't in ECR yet.
        """
        from .. import _image_mirror as image_mirror

        cfg = image_mirror.read_mirror_config(self.project_root / "cdk.json")
        if not cfg["enabled"]:
            return

        regions = self._mirror_target_regions(stack_name, all_stacks)
        for region in regions:
            print(f"Mirroring third-party images into ECR for {region} ...")
            try:
                image_mirror.mirror_images(
                    region,
                    ecr_namespace=cfg["ecr_namespace"],
                    skip_existing=True,
                    repository_tags=repository_tags,
                    on_repository_created=on_repository_created,
                )
            except Exception as exc:  # surface a clear, actionable failure
                raise RuntimeError(
                    f"Image mirror failed for region {region}: {exc}\n"
                    "volcano_image_mirror is enabled but the images could not be "
                    "mirrored into ECR. Fix the cause (container runtime / network / "
                    "credentials) or run "
                    f"'gco images mirror --region {region}' manually, "
                    "then retry. Aborting before CDK so the deploy never points a "
                    "consumer at images that aren't in ECR."
                ) from exc

    def _put_missing_lifecycle_policies(self, stack_name: str | None, all_stacks: bool) -> None:
        """Put the project's ECR lifecycle policy on the deploy's repositories that have none.

        Runs in the Regions the image mirror runs in
        (:meth:`_mirror_target_regions`), whether the mirror is on or not, and
        checks every ``<project_name>/*`` repository there: the copies ECR
        replication created before the regional stack's repository creation
        template existed get the policy the template gives new copies, and so
        does a repository created some other way. A repository that has a
        policy keeps it (``cli/ecr_lifecycle.py``).

        :meth:`deploy` calls this only after the stack's deploy has succeeded,
        so in a Region the replication rule copies to, the stack's repository
        creation template exists. Each copy ECR replication makes there is
        then either already there for this check (one made from the image
        mirror's pushes just before the deploy, say) or created later with
        the template's policy. A failed or cancelled deploy does not call
        this, and a cancellation while it runs stops it before the next
        Region; the next successful deploy checks again.

        The stack is deployed by the time this runs and nothing depends on
        the policy, so it never raises: an error is printed as a warning, the
        other Regions are still checked, and the deploy's result stands.
        """
        import boto3

        from cli import ecr_lifecycle

        prefix = f"{self.config.project_name}/"
        for region in self._mirror_target_regions(stack_name, all_stacks):
            if self._cdk_cancel_event.is_set():
                return
            try:
                backfill = ecr_lifecycle.put_missing_lifecycle_policies(
                    boto3.client("ecr", region_name=region), prefix
                )
            except Exception as exc:  # the deploy succeeded; a warning must not undo that
                print(
                    f"  Warning: could not check the lifecycle policies of the ECR "
                    f"repositories in {region} (non-fatal): {exc}"
                )
                continue
            if backfill.put:
                print(
                    f"  Put the ECR lifecycle policy on the repositories in {region} "
                    f"that had none: {', '.join(backfill.put)}"
                )
            for name, error in backfill.failed:
                print(
                    f"  Warning: could not put the ECR lifecycle policy on {name} in "
                    f"{region} (non-fatal): {error}"
                )
