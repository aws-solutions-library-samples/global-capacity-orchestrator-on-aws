"""API Gateway execution-log groups: their names and the stage identity behind them.

API Gateway writes the execution logs of a REST API's stage to
``API-Gateway-Execution-Logs_<rest api id>/<stage name>``, a group it creates
on the first request the stage logs and never deletes. The name holds no
project name and the group carries no tags, so the inventory's name and tag
rules never see it, and only the run's own stacks tie it to the run: the REST
API is an ``AWS::ApiGateway::RestApi`` resource of a run-owned stack (its
physical id is the API id), and the stage is one of that stack's
``AWS::ApiGateway::Stage`` resources (its physical id is the stage name) that
API Gateway lists on that API.

GCO's API stacks delete these groups with the stack (``gco/stacks/log_retention.py``),
but a request logged during the deletion makes API Gateway create the group
again, and the stacks of a release without that deletion, such as the regional
API bridges an upgrade run's base release destroys, leave their groups behind.
``ownership/log_groups.py`` checkpoints them like the other derived groups.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from typing import Any

from botocore.exceptions import ClientError

from ..models import RunContext

#: The start of every execution-log group name; the REST API id and
#: ``/<stage name>`` follow it.
EXECUTION_LOG_GROUP_PREFIX = "API-Gateway-Execution-Logs_"

#: A REST API id: lowercase letters and digits (API Gateway issues ten).
_REST_API_ID = re.compile(r"[a-z0-9]+")

#: A stage name as API Gateway accepts it: letters, digits, hyphens and
#: underscores, at most 128 characters. It never holds the ``/`` that ends the
#: API id in the group name.
_STAGE_NAME = re.compile(r"[A-Za-z0-9_-]{1,128}")

#: ``ACTIVE`` when API Gateway lists the stage on the REST API; ``DELETED`` for
#: the tombstone a rolled-back create leaves once the API itself is gone.
_STAGE_IDENTITY_STATUSES = frozenset({"ACTIVE", "DELETED"})

_STAGE_IDENTITY_FIELDS = frozenset({"rest_api_id", "stage_name", "status"})


def execution_log_group_names(
    rest_api_id: str,
    stage_identity: Mapping[str, Any] | None,
) -> tuple[str, ...]:
    """The execution-log group of the one stage ``stage_identity`` names.

    Nothing without an identity, or with one that names another API, a
    malformed API id or a malformed stage name.
    """
    stage_name = str((stage_identity or {}).get("stage_name") or "")
    if (
        not _REST_API_ID.fullmatch(rest_api_id)
        or (stage_identity or {}).get("rest_api_id") != rest_api_id
        or not _STAGE_NAME.fullmatch(stage_name)
    ):
        return ()
    return (f"{EXECUTION_LOG_GROUP_PREFIX}{rest_api_id}/{stage_name}",)


def is_exact_stage_identity(stage_identity: Any, rest_api_id: str) -> bool:
    """Whether a checkpointed identity has exactly the shape the checkpoint records."""
    return (
        isinstance(stage_identity, Mapping)
        and set(stage_identity) == _STAGE_IDENTITY_FIELDS
        and stage_identity.get("rest_api_id") == rest_api_id
        and stage_identity.get("status") in _STAGE_IDENTITY_STATUSES
    )


def stack_stage_names(
    resources: Iterable[Mapping[str, Any]],
    statuses: Collection[str],
) -> list[str]:
    """The names of a stack's ``AWS::ApiGateway::Stage`` resources in ``statuses``.

    A stage resource's physical id is the stage's name.
    """
    return sorted(
        {
            str(item.get("PhysicalResourceId") or "")
            for item in resources
            if item.get("ResourceType") == "AWS::ApiGateway::Stage"
            and item.get("PhysicalResourceId")
            and str(item.get("ResourceStatus") or "") in statuses
        }
    )


def rest_api_stage_identities(
    ctx: RunContext,
    region: str,
    rest_api_id: str,
    stage_names: Collection[str],
    *,
    allow_deleted: bool,
) -> list[dict[str, str]]:
    """One identity per stage of the stack whose execution-log group the run owns.

    A stage counts only when API Gateway lists it on this REST API
    (``GetStages``), so a stack with two APIs never pairs one API with the
    other's stage, and a stage someone added outside the stack is not the
    stack's. A rolled-back create may have deleted the API while a group it
    logged to survives; then each of the stack's stages names a ``DELETED``
    tombstone, whose group name still starts with this API's own id and so is
    never another API's group. Any other refusal fails closed.
    """
    if not _REST_API_ID.fullmatch(rest_api_id):
        raise RuntimeError(f"REST API id is not an API Gateway id in {region}: {rest_api_id!r}")
    apigateway = ctx.session.client("apigateway", region_name=region)
    try:
        response = apigateway.get_stages(restApiId=rest_api_id)
    except ClientError as exc:
        if not (
            allow_deleted and exc.response.get("Error", {}).get("Code", "") == "NotFoundException"
        ):
            raise
        listed, status = set(stage_names), "DELETED"
    else:
        listed = {str(stage.get("stageName") or "") for stage in response.get("item") or []}
        status = "ACTIVE"
    return [
        {"rest_api_id": rest_api_id, "stage_name": stage_name, "status": status}
        for stage_name in sorted(set(stage_names))
        if stage_name in listed
    ]
