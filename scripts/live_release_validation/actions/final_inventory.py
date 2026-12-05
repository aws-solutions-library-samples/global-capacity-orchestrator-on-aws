"""final-inventory: verify zero residual resources and baseline preservation."""

from __future__ import annotations

import copy
import json
from typing import Any

from ..constants import _API_GATEWAY_EXECUTION_LOG_GROUP_PREFIX
from ..context import (
    _topology_regions,
)
from ..inventory import (
    capture_baseline,
    collect_project_resources,
    compare_baseline,
    project_resources_are_absent,
    summarize_project_resources,
)
from ..models import RunContext, utc_now
from ..ownership.analytics_resources import _strip_deleted_analytics_resources
from ..ownership.dynamodb_streams import (
    _strip_expired_table_streams,
)
from ..ownership.ebs_volumes import _strip_deleted_volumes
from ..ownership.ecr import (
    _strip_accepted_retained_ecr,
    _strip_added_default_ecr_lifecycle_policies,
    _strip_baseline_ecr,
    _strip_expected_retained_ecr,
)
from ..ownership.efs_automatic_backups import (
    _strip_accepted_efs_automatic_backup_recovery_points,
)
from ..ownership.hyperpod_clusters import _strip_deleted_hyperpod_clusters
from ..ownership.kms import (
    _strip_expected_pending_kms,
)
from ..ownership.log_groups import (
    _validated_owned_log_group_identity,
)
from ..ownership.stacks import (
    _verify_target_stack_absence,
)
from ..ownership.transaction_search import (
    _verify_transaction_search_restored,
)
from ..ownership.vpc_endpoints import (
    _strip_deleted_vpc_endpoints,
)


def _run_owned_log_group_prefixes(ctx: RunContext) -> dict[str, list[str]]:
    """``API-Gateway-Execution-Logs_<api id>/`` for each REST API the run checkpointed.

    API Gateway names a stage's execution-log group after the API's id alone
    and tags it with nothing, so the inventory can find what remains of these
    groups, of any stage, only by the ids of the run's own REST APIs: those of
    the checkpointed execution-log groups, each record validated again.
    """
    records = ctx.checkpoint.state.get("owned_log_groups", [])
    if not isinstance(records, list):
        raise RuntimeError("Checkpoint owned_log_groups must be a list")
    prefixes: dict[str, set[str]] = {}
    for record in records:
        if not isinstance(record, dict):
            raise RuntimeError("Checkpoint owned_log_groups must contain objects")
        if record.get("source_resource_type") != "AWS::ApiGateway::RestApi":
            continue
        region, _name = _validated_owned_log_group_identity(ctx, record)
        prefixes.setdefault(region, set()).add(
            f"{_API_GATEWAY_EXECUTION_LOG_GROUP_PREFIX}{record['source_physical_id']}/"
        )
    return {region: sorted(values) for region, values in sorted(prefixes.items())}


def action_final_inventory(ctx: RunContext) -> dict[str, Any]:
    """Prove cleanup and exact protected-stack/ECR and Transaction Search baseline preservation.

    The ECR comparison accepts, and reports as
    ``accepted_ecr_lifecycle_policies``, GCO's default lifecycle policy on a
    baselined ``<project_name>/`` repository that had none: the run's own
    deploys and image mirror put it there
    (:func:`_strip_added_default_ecr_lifecycle_policies`).

    Transaction Search is account-level state no stack owns, so it gets its
    own comparison: every regional Region's X-Ray destination, GCO resource
    policy, and span log groups must match the baseline again, except a span
    log group that appeared while Transaction Search was already enabled at
    baseline, which is reported as accepted.

    The log-group scan also lists every remaining execution-log group of a
    REST API the run checkpointed groups of (:func:`_run_owned_log_group_prefixes`),
    which neither the project's name nor its tags would claim.
    """
    if ctx.checkpoint.baseline is None:
        raise RuntimeError("Final inventory cannot compare without a baseline")
    enabled_regions = ctx.checkpoint.state.get("enabled_regions")
    if not enabled_regions:
        raise RuntimeError("Checkpoint omitted enabled Regions")

    stack_absence = _verify_target_stack_absence(ctx)
    final_baseline = capture_baseline(
        ctx.session,
        enabled_regions=enabled_regions,
        ecr_regions=ctx.checkpoint.baseline.get("ecr_regions") or _topology_regions(ctx),
        protected_stack_names=ctx.settings.protected_stack_names,
    )
    comparison_baseline, accepted_retained_ecr = _strip_expected_retained_ecr(
        ctx,
        final_baseline,
    )
    comparison_baseline, accepted_lifecycle_policies = _strip_added_default_ecr_lifecycle_policies(
        ctx, comparison_baseline
    )
    differences = compare_baseline(ctx.checkpoint.baseline, comparison_baseline)
    project_inventory = collect_project_resources(
        ctx.session,
        enabled_regions=enabled_regions,
        expected_account=ctx.settings.expected_account,
        project_name=ctx.config.project_name,
        seed_region=ctx.config.global_region,
        validation_run_id=ctx.settings.run_id,
        run_owned_log_group_prefixes=_run_owned_log_group_prefixes(ctx),
    )
    residual_inventory = _strip_baseline_ecr(
        project_inventory,
        ctx.checkpoint.baseline,
    )
    residual_inventory = _strip_accepted_retained_ecr(
        residual_inventory,
        accepted_retained_ecr,
    )
    residual_inventory, accepted_pending_kms = _strip_expected_pending_kms(
        ctx,
        residual_inventory,
    )
    residual_inventory, accepted_efs_backups = _strip_accepted_efs_automatic_backup_recovery_points(
        ctx, residual_inventory
    )
    residual_inventory, accepted_expired_streams = _strip_expired_table_streams(
        ctx,
        residual_inventory,
    )
    residual_inventory, accepted_deleted_vpc_endpoints = _strip_deleted_vpc_endpoints(
        ctx,
        residual_inventory,
    )
    residual_inventory, accepted_deleted_volumes = _strip_deleted_volumes(
        ctx,
        residual_inventory,
    )
    residual_inventory, accepted_deleted_hyperpod_clusters = _strip_deleted_hyperpod_clusters(
        ctx,
        residual_inventory,
    )
    residual_inventory, accepted_deleted_analytics_resources = _strip_deleted_analytics_resources(
        ctx, residual_inventory
    )
    transaction_search = _verify_transaction_search_restored(ctx)
    summary = summarize_project_resources(residual_inventory)
    result = {
        "summary": summary,
        "stack_absence": stack_absence,
        "baseline_differences": differences,
        "protected_and_ecr_inventory": final_baseline,
        "comparison_inventory": comparison_baseline,
        "accepted_retained_ecr": accepted_retained_ecr,
        "accepted_ecr_lifecycle_policies": accepted_lifecycle_policies,
        "project_resources": project_inventory,
        "accepted_pending_kms_keys": accepted_pending_kms,
        "accepted_efs_automatic_backup_recovery_points": accepted_efs_backups,
        "accepted_expired_dynamodb_streams": accepted_expired_streams,
        "accepted_deleted_vpc_endpoints": accepted_deleted_vpc_endpoints,
        "accepted_deleted_volumes": accepted_deleted_volumes,
        "accepted_deleted_hyperpod_clusters": accepted_deleted_hyperpod_clusters,
        "accepted_deleted_analytics_resources": accepted_deleted_analytics_resources,
        "residual_project_resources": residual_inventory,
        "transaction_search": transaction_search,
    }
    ctx.report.final_inventory = result
    ctx.checkpoint.state["final_inventory"] = copy.deepcopy(result)
    if not stack_absence["all_absent"] and ctx.checkpoint.destroyed:
        ctx.checkpoint.destroyed = False
        for action_name in ("destroy", "final-inventory"):
            if action_name in ctx.checkpoint.completed_actions:
                ctx.checkpoint.completed_actions.remove(action_name)
        ctx.checkpoint.state.setdefault("stale_destroyed_reconciliations", []).append(
            {"at": utc_now(), "stack_absence": stack_absence, "source": "final-inventory"}
        )
    ctx.persist()
    if not stack_absence["all_absent"]:
        raise RuntimeError(
            "Target stacks remain after teardown: "
            + json.dumps(stack_absence["residual"], sort_keys=True)
        )
    if differences:
        raise RuntimeError(
            "Protected stack/ECR baseline changed: " + json.dumps(differences, sort_keys=True)
        )
    if transaction_search["differences"]:
        raise RuntimeError(
            "Transaction Search state differs from the baseline: "
            + "; ".join(transaction_search["differences"])
        )
    if not project_resources_are_absent(residual_inventory):
        raise RuntimeError(
            "Project resources remain after teardown: "
            + json.dumps(residual_inventory, sort_keys=True)
        )
    return result
