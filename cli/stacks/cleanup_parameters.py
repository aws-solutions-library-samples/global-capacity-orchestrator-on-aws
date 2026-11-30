"""Teardown cleanup: the SSM parameters no stack owns.

The runtime traffic-dial parameters, and the add-on bookkeeping each regional
deploy writes under ``/<project>/addons/<region>/``.
"""

from __future__ import annotations

from typing import Any

from .base import logger
from .regions import RegionsMixin


class ParameterCleanupMixin(RegionsMixin):
    """Delete the SSM parameters no stack owns."""

    def _cleanup_traffic_dial_parameters(self) -> dict[str, Any]:
        """Best-effort purge of the runtime traffic-dial SSM parameter tree.

        The traffic-dial controller Lambda writes ``/{project}/traffic-dial/
        state`` and ``gco capacity traffic-dial set`` writes ``override-*``
        siblings at runtime; CloudFormation never owns them, so stack
        deletion leaves them behind. A surviving override is the real
        hazard: the scheduled controller honors overrides indefinitely, so
        the next deployment in this account would silently pin that region's
        dial until someone noticed. Runs only after a *fully* successful
        teardown — while any stack remains, the accelerator may still be
        live and an override on it is standing operator intent.
        """
        from ..capacity.traffic_dial import TrafficDialManager

        outcome: dict[str, Any] = {"deleted": [], "errors": []}
        try:
            outcome["deleted"] = TrafficDialManager(self.config).purge_runtime_parameters()
        except Exception as exc:  # best-effort cleanup
            outcome["errors"].append(f"{type(exc).__name__}: {exc}")
        if outcome["deleted"]:
            print(
                f"  Deleted {len(outcome['deleted'])} runtime traffic-dial SSM "
                "parameter(s) (controller state / manual overrides)."
            )
        for failure in outcome["errors"]:
            logger.warning("Traffic-dial parameter cleanup failed: %s", failure)
        return outcome

    def _cleanup_addon_parameters(
        self,
        stack_name: str,
        *,
        region: str | None = None,
    ) -> dict[str, Any]:
        """Delete the add-on bookkeeping a destroyed regional stack left in SSM.

        The Helm orchestrator, the Helm installer, the kubectl applier and the
        teardown provider write ``/{project}/addons/{region}/*`` at runtime:
        the convergence replay input and execution identity, per-chart and
        per-phase status records, and the teardown fence. CloudFormation never
        owned them, so every teardown left them behind (28 per Region on a
        live two-Region run). The caller runs this only once the regional stack
        is verifiably absent, so nothing writes the tree again. Like the
        traffic-dial purge it also runs in strict teardowns: the parameters are
        untagged, so the live-validation inventory cannot see them and nothing
        else removes them. Best-effort: errors are recorded, never raised.
        """
        import boto3

        project_name = self.config.project_name
        stack_region = self._regional_stack_region(stack_name)
        region = region or stack_region
        path = f"/{project_name}/addons/{region}"
        outcome: dict[str, Any] = {
            "stack": stack_name,
            "region": region,
            "deleted": [],
            "errors": [],
        }
        if stack_region is None:
            # The tree belongs to the Region's regional stack. Resolving any other
            # stack to a real Region (the analytics stack's is the API Gateway
            # Region) would delete a live regional stack's records.
            outcome["skipped"] = "not-a-regional-stack"
            return outcome
        try:
            ssm = boto3.client("ssm", region_name=region)
            paginator = ssm.get_paginator("get_parameters_by_path")
            names = [
                str(parameter["Name"])
                for page in paginator.paginate(Path=path, Recursive=True)
                for parameter in page.get("Parameters", [])
                if parameter.get("Name")
            ]
        except Exception as exc:  # best-effort cleanup
            outcome["errors"].append(f"{path}: {type(exc).__name__}: {exc}")
            names = []
        # DeleteParameters accepts at most ten names per call.
        for start in range(0, len(names), 10):
            batch = names[start : start + 10]
            try:
                response = ssm.delete_parameters(Names=batch)
            except Exception as exc:  # best-effort cleanup
                outcome["errors"].append(f"{', '.join(batch)}: {type(exc).__name__}: {exc}")
                continue
            outcome["deleted"].extend(str(name) for name in response.get("DeletedParameters", []))
        outcome["deleted"].sort()
        if outcome["deleted"]:
            print(f"  Deleted {len(outcome['deleted'])} add-on SSM parameter(s) under {path}.")
        for failure in outcome["errors"]:
            logger.warning("Add-on parameter cleanup failed for %s: %s", stack_name, failure)
        return outcome
