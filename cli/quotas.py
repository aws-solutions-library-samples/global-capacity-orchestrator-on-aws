"""The AWS quotas GCO workloads run into, and requests to raise them.

GCO's NodePools launch EC2 instances whose vCPUs count against per-Region,
per-instance-class quotas (``Running On-Demand P instances``, ``All G and VT
Spot Instance Requests``, ...). Mission, Mission memory, the capacity
advisor and ``gco autopilot`` call Amazon Bedrock models, whose
tokens-per-minute quotas apply in the Region a call is made from. AWS's
default for the P, G, Trn and Inf quotas can be 0, and then an account's
first GPU job stays Pending until an increase is approved; a model whose
quota is 0 in an account has every call to it throttled.

:data:`INSTANCE_QUOTAS` names the EC2 quotas GCO's NodePools use, each with a
short alias (``g``, ``p-spot``), and :func:`instance_quota_for_type` picks one
for an instance type. :func:`bedrock_call_scope` and
:func:`bedrock_quota_names` give the name of a Bedrock model's
tokens-per-minute quota, and :func:`configured_bedrock_uses` the models GCO's
features call by default (cdk.json ``context.bedrock``) and the Regions they
call them from.
:class:`QuotaService` reads quotas (the applied value, AWS's default, the usage
CloudWatch records, any open increase request) and submits increase requests
through Service Quotas. ``gco quotas`` (``cli/commands/quotas_cmd.py``) and the
MCP quota tools (``gco_mcp/tools/quotas.py``) are its callers.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from gco.aws_client_config import service_quotas_config
from gco.bedrock import INFERENCE_PROFILE_GEO_PREFIX_RE

logger = logging.getLogger(__name__)

#: Service codes of the quotas this module knows by name.
EC2 = "ec2"
BEDROCK = "bedrock"

#: Statuses of an increase request that AWS has not decided yet.
OPEN_STATUSES: tuple[str, ...] = ("PENDING", "CASE_OPENED")

#: Every status Service Quotas reports for an increase request.
REQUEST_STATUSES: tuple[str, ...] = (
    "PENDING",
    "CASE_OPENED",
    "APPROVED",
    "DENIED",
    "CASE_CLOSED",
    "NOT_APPROVED",
    "INVALID_REQUEST",
)

#: The largest ``DesiredValue`` Service Quotas accepts.
MAX_DESIRED_VALUE = 10_000_000_000

#: Regions read or planned at once.
MAX_REGION_WORKERS = 8

#: What Service Quotas needs to open a Support case for a request, quoted in
#: the message of a refused request (Service Quotas User Guide, "Requesting a
#: quota increase").
_SUPPORT_CASE_PERMISSION = (
    "requesting an increase needs servicequotas:RequestServiceQuotaIncrease, and "
    "iam:CreateServiceLinkedRole so Service Quotas can open a Support case for it "
    "(the ServiceQuotasFullAccess managed policy has both)"
)


class QuotaError(Exception):
    """A quota that cannot be looked up or requested, for a reason the user can act on."""


# ---------------------------------------------------------------------------
# The EC2 instance quotas GCO's NodePools use
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InstanceQuota:
    """An EC2 quota on the vCPUs of one instance class, as GCO uses it.

    ``node_pools`` are the GCO NodePools whose instances count against it
    (``lambda/kubectl-applier-simple/manifests/4*-nodepool-*.yaml``); the
    Local Zone pools count against their Region's quotas too.
    """

    alias: str
    quota_code: str
    quota_name: str
    spot: bool
    node_pools: tuple[str, ...]


_P_POOLS = ("gpu-efa-pool", "mooncake-efa-pool")
_G_POOLS = ("gpu-x86-pool", "gpu-arm-pool", "gpu-inference-pool", "gpu-keep-warm-pool")
_NEURON_POOLS = ("neuron-pool",)
_STANDARD_POOLS = ("system", "general-purpose", "cpu-general-pool")

#: The EC2 quotas GCO's NodePools draw on, On-Demand then Spot per class.
#: Quota codes are the same in every commercial Region.
INSTANCE_QUOTAS: tuple[InstanceQuota, ...] = (
    InstanceQuota("p", "L-417A185B", "Running On-Demand P instances", False, _P_POOLS),
    InstanceQuota("p-spot", "L-7212CCBC", "All P Spot Instance Requests", True, _P_POOLS),
    InstanceQuota("g", "L-DB2E81BA", "Running On-Demand G and VT instances", False, _G_POOLS),
    InstanceQuota("g-spot", "L-3819A6DF", "All G and VT Spot Instance Requests", True, _G_POOLS),
    InstanceQuota("trn", "L-2C3B7624", "Running On-Demand Trn instances", False, _NEURON_POOLS),
    InstanceQuota("trn-spot", "L-6B0D517C", "All Trn Spot Instance Requests", True, _NEURON_POOLS),
    InstanceQuota("inf", "L-1945791B", "Running On-Demand Inf instances", False, _NEURON_POOLS),
    InstanceQuota("inf-spot", "L-B5D1601B", "All Inf Spot Instance Requests", True, _NEURON_POOLS),
    InstanceQuota(
        "standard",
        "L-1216C47A",
        "Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances",
        False,
        _STANDARD_POOLS,
    ),
    InstanceQuota(
        "standard-spot",
        "L-34B43A08",
        "All Standard (A, C, D, H, I, M, R, T, Z) Spot Instance Requests",
        True,
        _STANDARD_POOLS,
    ),
)

INSTANCE_QUOTAS_BY_ALIAS: Mapping[str, InstanceQuota] = {q.alias: q for q in INSTANCE_QUOTAS}
_INSTANCE_QUOTA_CODES = frozenset(q.quota_code for q in INSTANCE_QUOTAS)

#: An instance family's quota class, from the letters before its generation
#: digit: ``p5en`` is P, ``g6e`` and ``gr6`` are G and VT, ``im4gn`` is
#: Standard. ``dl``, ``hpc``, ``mac``, ``u-``, ``x`` and ``f`` families have
#: classes GCO's NodePools never launch, and match none of these.
_INSTANCE_CLASS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"trn\d"), "trn"),
    (re.compile(r"inf\d"), "inf"),
    (re.compile(r"p\d"), "p"),
    (re.compile(r"(?:g|gr|vt)\d"), "g"),
    (re.compile(r"(?:a|c|d|h|i|im|is|m|r|t|z)\d"), "standard"),
)


def instance_quota_for_type(instance_type: str, *, spot: bool = False) -> InstanceQuota:
    """The quota the vCPUs of ``instance_type`` count against (its Spot quota with ``spot``)."""
    family = instance_type.strip().lower().split(".", 1)[0]
    for pattern, alias in _INSTANCE_CLASS_PATTERNS:
        if pattern.match(family):
            return INSTANCE_QUOTAS_BY_ALIAS[f"{alias}-spot" if spot else alias]
    raise QuotaError(
        f"{instance_type} is not in an instance class GCO's NodePools launch "
        f"({', '.join(q.alias for q in INSTANCE_QUOTAS if not q.spot)}); "
        "name its quota with --service-code ec2 and its quota code instead"
    )


# ---------------------------------------------------------------------------
# Bedrock tokens-per-minute quotas
# ---------------------------------------------------------------------------

#: The start of a tokens-per-minute quota's name for each way a model is
#: called: through a global inference profile, a geographic one (``us.``,
#: ``eu.``, ...), or in-Region on demand. Each applies in the source Region.
_GLOBAL_PROFILE_QUOTAS = "Global cross-region model inference"
_GEO_PROFILE_QUOTAS = "Cross-region model inference"
_ON_DEMAND_QUOTAS = "On-demand model inference"


def is_bedrock_model_id(value: str) -> bool:
    """Whether ``value`` reads as a Bedrock model or system inference profile id.

    Bedrock ids are dotted (``amazon.titan-embed-text-v2:0``,
    ``us.amazon.nova-pro-v1:0``); quota aliases and quota codes are not.
    """
    return "." in value and not value.startswith("arn:")


def bedrock_call_scope(model_id: str) -> tuple[str, str]:
    """``(base model id, quota-name prefix)`` of a model or system inference profile id.

    ``us.amazon.nova-pro-v1:0`` is ``amazon.nova-pro-v1:0`` through a
    geographic profile; ``amazon.titan-embed-text-v2:0`` is called on demand
    in its Region.
    """
    if model_id.startswith("arn:"):
        raise QuotaError(
            f"{model_id} is an ARN; pass the model id or the system inference profile id "
            "it calls (for example us.amazon.nova-pro-v1:0)"
        )
    match = INFERENCE_PROFILE_GEO_PREFIX_RE.match(model_id)
    if match is None:
        return model_id, _ON_DEMAND_QUOTAS
    scope = match.group(0).removesuffix(".")
    prefix = _GLOBAL_PROFILE_QUOTAS if scope == "global" else _GEO_PROFILE_QUOTAS
    return model_id[match.end() :], prefix


def bedrock_quota_names(prefix: str, provider_name: str, model_name: str) -> tuple[str, ...]:
    """The names Service Quotas can give a model's tokens-per-minute quota.

    Most name the provider and the model (``... tokens per minute for
    Anthropic Claude Opus 5.5``), OpenAI's the model alone (``... for GPT-6.2
    Sol``), so both are candidates.
    """
    subjects = [f"{provider_name} {model_name}".strip(), model_name.strip()]
    unique = dict.fromkeys(subject for subject in subjects if subject)
    return tuple(f"{prefix} tokens per minute for {subject}" for subject in unique)


#: Where Mission calls Bedrock from: ``GCO_MISSION_BEDROCK_REGION``, else
#: us-east-1 (``ENV_BEDROCK_REGION`` and ``DEFAULT_BEDROCK_REGION`` in
#: ``gco_mcp/mission/sampling.py``).
MISSION_BEDROCK_REGION_ENV = "GCO_MISSION_BEDROCK_REGION"
MISSION_BEDROCK_REGION = "us-east-1"


@dataclass(frozen=True)
class BedrockUse:
    """A GCO feature that calls a Bedrock model, and the Region it calls from."""

    feature: str
    model_id: str
    region: str


#: GCO's features that call Bedrock: the :mod:`gco.bedrock` getter of the
#: cdk.json default each calls, and how it picks the Region it calls from
#: (see :func:`configured_bedrock_uses`).
_BEDROCK_FEATURES: tuple[tuple[str, str, str], ...] = (
    ("Mission", "get_default_mission_model_id", "mission"),
    ("Mission memory", "get_default_embedding_model_id", "sdk"),
    ("capacity advisor", "get_default_capacity_advisor_model_id", "environment"),
    ("autopilot (Claude Code)", "get_default_claude_code_model_id", "environment"),
    ("autopilot (Codex)", "get_default_codex_model_id", "environment"),
    ("autopilot (OpenCode)", "get_default_opencode_model_id", "environment"),
)


def bedrock_call_region(default_region: str) -> str:
    """The Region the capacity advisor and ``gco autopilot`` call Bedrock from.

    ``AWS_REGION``, then ``AWS_DEFAULT_REGION``, then ``default_region``, the
    CLI's default Region (``gco -r``, ``GCO_DEFAULT_REGION``, the config file,
    or cdk.json's first regional Region).
    """
    return os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or default_region


def _feature_region(kind: str, default_region: str) -> str:
    if kind == "mission":
        return os.environ.get(MISSION_BEDROCK_REGION_ENV) or MISSION_BEDROCK_REGION
    if kind == "sdk":
        # Mission memory's embedding client takes the SDK's own Region,
        # which a profile's config can set too.
        import boto3

        return boto3.session.Session().region_name or bedrock_call_region(default_region)
    return bedrock_call_region(default_region)


def configured_bedrock_uses(default_region: str) -> list[BedrockUse]:
    """The model each of GCO's Bedrock features calls by default, and where from.

    The models are cdk.json ``context.bedrock``'s (:mod:`gco.bedrock`). Mission
    calls from :data:`MISSION_BEDROCK_REGION` unless
    ``GCO_MISSION_BEDROCK_REGION`` names another; Mission memory from the AWS
    SDK's Region; the capacity advisor and ``gco autopilot`` from
    :func:`bedrock_call_region`. A model override such as
    ``GCO_MISSION_BEDROCK_MODEL_ID`` is the operator's own choice, and its
    quota can be requested by id.
    """
    from gco import bedrock

    return [
        BedrockUse(feature, str(getattr(bedrock, getter)()), _feature_region(kind, default_region))
        for feature, getter, kind in _BEDROCK_FEATURES
    ]


def bedrock_models_by_region(
    uses: Iterable[BedrockUse], regions: Sequence[str] | None = None
) -> dict[str, dict[str, list[str]]]:
    """``Region -> {model id -> features}``: each use in the Region it calls from.

    With ``regions``, every model is placed in each of them instead.
    """
    grouped: dict[str, dict[str, list[str]]] = {}
    for use in uses:
        for region in regions or (use.region,):
            grouped.setdefault(region, {}).setdefault(use.model_id, []).append(use.feature)
    return grouped


# ---------------------------------------------------------------------------
# What the reads and requests return
# ---------------------------------------------------------------------------


@dataclass
class QuotaRow:
    """One quota in one Region: its value, AWS's default, usage and open request.

    ``alias`` is how ``gco quotas request`` names the quota: an EC2 alias or
    a Bedrock model id. ``value`` is the applied value, or AWS's default for
    a quota the account never had changed. ``in_use`` is the latest usage
    CloudWatch recorded in the last hour, ``None`` when it has none (Service
    Quotas names a usage metric for EC2's instance quotas, none for
    Bedrock's). ``open_request`` is the newest increase request AWS has not
    decided, if any.
    """

    region: str
    service_code: str
    quota_code: str
    quota_name: str
    alias: str = ""
    value: float | None = None
    default_value: float | None = None
    unit: str = ""
    adjustable: bool | None = None
    in_use: float | None = None
    used_by: list[str] = field(default_factory=list)
    open_request: dict[str, Any] | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class QuotaRequest:
    """One increase to request, or that was requested, in one Region.

    ``outcome`` is ``ready`` (planned, not yet sent), ``submitted``,
    ``already-sufficient`` (the quota is at or above the desired value),
    ``open-request`` (AWS has not decided an earlier request yet),
    ``not-adjustable``, ``not-found`` or ``failed``.
    """

    region: str
    service_code: str
    quota_code: str
    quota_name: str
    desired_value: float
    current_value: float | None = None
    unit: str = ""
    outcome: str = "ready"
    request_id: str | None = None
    status: str | None = None
    case_id: str | None = None
    message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


#: Outcomes that leave nothing for the user to fix.
SETTLED_OUTCOMES = frozenset({"ready", "submitted", "already-sufficient", "open-request"})


def format_number(value: float | None) -> str:
    """``768``, ``2.5``, or ``-`` for no value: the way a table shows a quota."""
    if value is None:
        return "-"
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,}"


def _unit(service_code: str, record: Mapping[str, Any]) -> str:
    """The quota's unit as a person reads it."""
    unit = str(record.get("Unit") or "")
    if service_code == EC2 and str(record.get("QuotaCode")) in _INSTANCE_QUOTA_CODES:
        return "vCPUs"
    if service_code == BEDROCK and "tokens per minute" in str(record.get("QuotaName", "")):
        return "tokens/min"
    return "" if unit == "None" else unit


def _error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _error_message(exc: ClientError) -> str:
    error = exc.response.get("Error", {})
    return f"{error.get('Code', 'Error')}: {error.get('Message', exc)}"


def describe_error(exc: BaseException) -> str:
    """``Code: message`` of an AWS error, the message of any other."""
    return _error_message(exc) if isinstance(exc, ClientError) else str(exc)


def each_at_once[Item, Result](
    items: Sequence[Item], call: Callable[[Item], Result]
) -> list[Result]:
    """``call`` on every item at once (up to :data:`MAX_REGION_WORKERS`), results in order."""
    if len(items) <= 1:
        return [call(item) for item in items]
    with ThreadPoolExecutor(max_workers=min(MAX_REGION_WORKERS, len(items))) as pool:
        return list(pool.map(call, items))


def _open_request_summary(request: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": request.get("Id"),
        "status": request.get("Status"),
        "desired_value": request.get("DesiredValue"),
        "case_id": request.get("CaseId") or None,
        "created": request.get("Created"),
    }


def _created(request: Mapping[str, Any]) -> datetime:
    """When an increase request was created; the earliest time for one with none."""
    created = request.get("Created")
    return created if isinstance(created, datetime) else datetime.min.replace(tzinfo=UTC)


def _default_client(service: str, region: str) -> Any:
    import boto3

    if service == "service-quotas":
        return boto3.client(service, region_name=region, config=service_quotas_config())
    return boto3.client(service, region_name=region)


def _request_record(region: str, request: Mapping[str, Any]) -> dict[str, Any]:
    """An increase request the way ``gco quotas history`` reports it."""
    return {
        "region": region,
        "request_id": request.get("Id"),
        "service_code": request.get("ServiceCode"),
        "quota_code": request.get("QuotaCode"),
        "quota_name": request.get("QuotaName"),
        "desired_value": request.get("DesiredValue"),
        "status": request.get("Status"),
        "case_id": request.get("CaseId") or None,
        "created": request.get("Created"),
        "last_updated": request.get("LastUpdated"),
    }


# ---------------------------------------------------------------------------
# Requesting increases
# ---------------------------------------------------------------------------

#: A Service Quotas quota code (``L-DB2E81BA``); the API's own pattern.
_QUOTA_CODE_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9-]{1,128}")
_SERVICE_CODE_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9-]{1,63}")


@dataclass(frozen=True)
class QuotaTarget:
    """The quota an increase is for.

    An EC2 alias and an explicit code name the quota code up front; a Bedrock
    model's quota code is looked up by name in each Region (``model_id``).
    ``label`` is how the user named it.
    """

    service_code: str
    quota_code: str = ""
    model_id: str = ""
    label: str = ""


def resolve_target(
    quota: str | None,
    *,
    service_code: str | None = None,
    instance_type: str | None = None,
    spot: bool = False,
) -> QuotaTarget:
    """What ``gco quotas request`` was asked to raise.

    ``quota`` is an alias from :data:`INSTANCE_QUOTAS` (``g``, ``p-spot``), a
    Bedrock model or system inference profile id, or a quota code with
    ``service_code``. ``instance_type`` instead names the EC2 quota its vCPUs
    count against (the Spot one with ``spot``).
    """
    if instance_type:
        if quota or service_code:
            raise QuotaError("name the quota or --instance-type, not both")
        found = instance_quota_for_type(instance_type, spot=spot)
        return QuotaTarget(EC2, found.quota_code, label=found.alias)
    if spot:
        raise QuotaError("--spot goes with --instance-type; the Spot aliases end in -spot")
    if not quota:
        raise QuotaError("name the quota to raise, or pass --instance-type")
    alias = INSTANCE_QUOTAS_BY_ALIAS.get(quota.strip().lower())
    if alias is not None:
        if service_code not in (None, EC2):
            raise QuotaError(f"{quota} is an EC2 quota alias; leave out --service-code")
        return QuotaTarget(EC2, alias.quota_code, label=alias.alias)
    if is_bedrock_model_id(quota):
        if service_code not in (None, BEDROCK):
            raise QuotaError(f"{quota} is a Bedrock model id; leave out --service-code")
        return QuotaTarget(BEDROCK, model_id=quota, label=quota)
    if service_code:
        if not _SERVICE_CODE_RE.fullmatch(service_code):
            raise QuotaError(f"{service_code!r} is not a Service Quotas service code")
        if not _QUOTA_CODE_RE.fullmatch(quota):
            raise QuotaError(f"{quota!r} is not a Service Quotas quota code such as L-DB2E81BA")
        return QuotaTarget(service_code, quota, label=quota)
    aliases = ", ".join(q.alias for q in INSTANCE_QUOTAS)
    raise QuotaError(
        f"{quota!r} is not a quota GCO knows: use one of {aliases}, a Bedrock model id, "
        "or a quota code with --service-code (find one with gco quotas search)"
    )


# ---------------------------------------------------------------------------
# Reading quotas
# ---------------------------------------------------------------------------


class QuotaService:
    """Read quotas and request increases, one Region at a time.

    ``client_factory(service, region)`` returns a boto3 client; the default
    builds Service Quotas clients with :func:`service_quotas_config` (adaptive
    retries, since a Bedrock listing pages through more than 900 quotas).
    Clients and Bedrock model names are cached for the service's lifetime.
    """

    def __init__(self, client_factory: Callable[[str, str], Any] | None = None) -> None:
        self._client_factory = client_factory or _default_client
        self._clients: dict[tuple[str, str], Any] = {}
        # Callers read several Regions at once; creating a boto3 client is
        # not thread-safe (the clients are), so creation takes this lock.
        self._client_lock = threading.Lock()
        self._listings: dict[tuple[str, str, str], dict[str, dict[str, Any]]] = {}
        self._model_names: dict[str, tuple[str, str]] = {}

    def _client(self, service: str, region: str) -> Any:
        key = (service, region)
        with self._client_lock:
            if key not in self._clients:
                self._clients[key] = self._client_factory(service, region)
            return self._clients[key]

    def _listing(self, operation: str, service_code: str, region: str) -> dict[str, dict[str, Any]]:
        """``quota code -> quota`` from a paginated ``ListServiceQuotas``-style operation.

        A listing is read once per Region: Bedrock's runs to more than 900
        quotas, and every model looked up by name reads the same one.
        """
        key = (operation, service_code, region)
        if key not in self._listings:
            paginator = self._client("service-quotas", region).get_paginator(operation)
            quotas: dict[str, dict[str, Any]] = {}
            # The API's largest page; the default is far smaller.
            pages = paginator.paginate(ServiceCode=service_code, PaginationConfig={"PageSize": 100})
            for page in pages:
                for quota in page.get("Quotas") or []:
                    quotas[str(quota["QuotaCode"])] = quota
            self._listings[key] = quotas
        return self._listings[key]

    def _quota(self, service_code: str, quota_code: str, region: str) -> dict[str, Any]:
        """The quota's applied record, or AWS's default for one never changed."""
        client = self._client("service-quotas", region)
        try:
            return dict(
                client.get_service_quota(ServiceCode=service_code, QuotaCode=quota_code)["Quota"]
            )
        except ClientError as exc:
            if _error_code(exc) != "NoSuchResourceException":
                raise
        response = client.get_aws_default_service_quota(
            ServiceCode=service_code, QuotaCode=quota_code
        )
        return dict(response["Quota"])

    def _default_value(self, service_code: str, quota_code: str, region: str) -> float | None:
        client = self._client("service-quotas", region)
        try:
            quota = client.get_aws_default_service_quota(
                ServiceCode=service_code, QuotaCode=quota_code
            )["Quota"]
        except ClientError as exc:
            if _error_code(exc) == "NoSuchResourceException":
                return None
            raise
        return float(quota["Value"])

    def open_requests(self, service_code: str, region: str) -> dict[str, dict[str, Any]]:
        """``quota code -> newest open increase request`` of one service in ``region``."""
        paginator = self._client("service-quotas", region).get_paginator(
            "list_requested_service_quota_change_history"
        )
        by_code: dict[str, list[Mapping[str, Any]]] = {}
        for status in OPEN_STATUSES:
            for page in paginator.paginate(ServiceCode=service_code, Status=status):
                for request in page.get("RequestedQuotas") or []:
                    by_code.setdefault(str(request.get("QuotaCode")), []).append(request)
        return {
            code: _open_request_summary(max(requests, key=_created))
            for code, requests in by_code.items()
        }

    def instance_quotas(self, region: str) -> list[QuotaRow]:
        """The EC2 quotas GCO's NodePools use in ``region``, with usage and open requests.

        Each quota is read by its code: listing EC2's quotas to find ten of
        them pages through more than 900.
        """
        open_requests = self.open_requests(EC2, region)
        rows: list[QuotaRow] = []
        metrics: dict[int, Mapping[str, Any]] = {}
        for quota in INSTANCE_QUOTAS:
            try:
                default = self._default_value(EC2, quota.quota_code, region)
                record = self._quota(EC2, quota.quota_code, region)
            except ClientError as exc:
                if _error_code(exc) != "NoSuchResourceException":
                    raise
                rows.append(
                    QuotaRow(
                        region,
                        EC2,
                        quota.quota_code,
                        quota.quota_name,
                        alias=quota.alias,
                        unit="vCPUs",
                        used_by=list(quota.node_pools),
                        error=f"Service Quotas has no {quota.quota_code} in {region}",
                    )
                )
                continue
            row = QuotaRow(
                region,
                EC2,
                quota.quota_code,
                str(record.get("QuotaName") or quota.quota_name),
                alias=quota.alias,
                value=float(record["Value"]),
                default_value=default,
                unit="vCPUs",
                adjustable=bool(record.get("Adjustable")),
                used_by=list(quota.node_pools),
                open_request=open_requests.get(quota.quota_code),
            )
            if record.get("UsageMetric"):
                metrics[len(rows)] = record["UsageMetric"]
            rows.append(row)
        try:
            usage = self._usage(region, metrics)
        except (BotoCoreError, ClientError) as exc:
            # Usage is context for the quotas, which are already read.
            logger.debug("Could not read EC2 quota usage in %s: %s", region, exc)
            usage = {}
        for index, value in usage.items():
            rows[index].in_use = value
        return rows

    def _usage(self, region: str, metrics: Mapping[int, Mapping[str, Any]]) -> dict[int, float]:
        """The latest value of each usage metric in the last hour, one CloudWatch call."""
        if not metrics:
            return {}
        now = datetime.now(UTC)
        queries = [
            {
                "Id": f"q{index}",
                "MetricStat": {
                    "Metric": {
                        "Namespace": metric["MetricNamespace"],
                        "MetricName": metric["MetricName"],
                        "Dimensions": [
                            {"Name": name, "Value": value}
                            for name, value in sorted(metric.get("MetricDimensions", {}).items())
                        ],
                    },
                    "Period": 300,
                    "Stat": metric.get("MetricStatisticRecommendation") or "Maximum",
                },
                "ReturnData": True,
            }
            for index, metric in metrics.items()
        ]
        response = self._client("cloudwatch", region).get_metric_data(
            MetricDataQueries=queries,
            StartTime=now - timedelta(hours=1),
            EndTime=now,
            ScanBy="TimestampDescending",
        )
        usage: dict[int, float] = {}
        for result in response.get("MetricDataResults") or []:
            values = result.get("Values") or []
            if values:
                usage[int(str(result["Id"]).removeprefix("q"))] = float(values[0])
        return usage

    def _model_name(self, base_model_id: str, region: str) -> tuple[str, str]:
        """``(provider name, model name)`` of a Bedrock foundation model."""
        if base_model_id not in self._model_names:
            try:
                details = self._client("bedrock", region).get_foundation_model(
                    modelIdentifier=base_model_id
                )["modelDetails"]
            except ClientError as exc:
                raise QuotaError(
                    f"Bedrock could not describe {base_model_id} in {region} "
                    f"({_error_message(exc)}), so its quota cannot be found by name"
                ) from exc
            self._model_names[base_model_id] = (
                str(details.get("providerName") or ""),
                str(details.get("modelName") or ""),
            )
        return self._model_names[base_model_id]

    def bedrock_model_quota(self, model_id: str, region: str) -> dict[str, Any]:
        """The tokens-per-minute quota record of ``model_id`` called from ``region``."""
        base, prefix = bedrock_call_scope(model_id)
        provider, name = self._model_name(base, region)
        wanted = {candidate.casefold() for candidate in bedrock_quota_names(prefix, provider, name)}
        # ListServiceQuotas leaves out a quota with no applied value, so
        # AWS's defaults are the fallback.
        for operation in ("list_service_quotas", "list_aws_default_service_quotas"):
            for record in self._listing(operation, BEDROCK, region).values():
                if str(record.get("QuotaName", "")).casefold() in wanted:
                    return dict(record)
        raise QuotaError(
            f"Service Quotas has no '{prefix} tokens per minute' quota for {provider} {name} "
            f'in {region}; find it with: gco quotas search bedrock "{name}" -r {region}'
        )

    def bedrock_quotas(self, region: str, models: Mapping[str, Sequence[str]]) -> list[QuotaRow]:
        """The tokens-per-minute quota of each of ``models`` (``id -> features``) in ``region``."""
        open_requests = self.open_requests(BEDROCK, region)
        rows: list[QuotaRow] = []
        for model_id, features in models.items():
            try:
                record = self.bedrock_model_quota(model_id, region)
            except QuotaError as exc:
                rows.append(
                    QuotaRow(
                        region,
                        BEDROCK,
                        "",
                        "",
                        alias=model_id,
                        unit="tokens/min",
                        used_by=list(features),
                        error=str(exc),
                    )
                )
                continue
            code = str(record["QuotaCode"])
            rows.append(
                QuotaRow(
                    region,
                    BEDROCK,
                    code,
                    str(record["QuotaName"]),
                    alias=model_id,
                    value=float(record["Value"]),
                    default_value=self._default_value(BEDROCK, code, region),
                    unit="tokens/min",
                    adjustable=bool(record.get("Adjustable")),
                    used_by=list(features),
                    open_request=open_requests.get(code),
                )
            )
        return rows

    def search(self, service_code: str, text: str, region: str) -> list[QuotaRow]:
        """The quotas of ``service_code`` in ``region`` whose name contains ``text``."""
        defaults = self._listing("list_aws_default_service_quotas", service_code, region)
        applied = self._listing("list_service_quotas", service_code, region)
        needle = text.casefold()
        rows: list[QuotaRow] = []
        for code, record in sorted(
            {**defaults, **applied}.items(), key=lambda kv: kv[1]["QuotaName"]
        ):
            if needle not in str(record.get("QuotaName", "")).casefold():
                continue
            default = defaults.get(code)
            rows.append(
                QuotaRow(
                    region,
                    service_code,
                    code,
                    str(record["QuotaName"]),
                    value=float(record["Value"]),
                    default_value=None if default is None else float(default["Value"]),
                    unit=_unit(service_code, record),
                    adjustable=bool(record.get("Adjustable")),
                )
            )
        return rows

    def history(
        self, region: str, *, service_code: str | None = None, statuses: Sequence[str] = ()
    ) -> list[dict[str, Any]]:
        """The account's increase requests in ``region``, newest first.

        ``service_code`` keeps one service's requests, and ``statuses`` the
        requests in any of those statuses.
        """
        paginator = self._client("service-quotas", region).get_paginator(
            "list_requested_service_quota_change_history"
        )
        arguments: dict[str, str] = {}
        if service_code:
            arguments["ServiceCode"] = service_code
        found: list[Mapping[str, Any]] = []
        for status in dict.fromkeys(statuses) or (None,):
            status_filter = {"Status": status} if status else {}
            for page in paginator.paginate(**arguments, **status_filter):
                found.extend(page.get("RequestedQuotas") or [])
        found.sort(key=_created, reverse=True)
        return [_request_record(region, request) for request in found]

    def instance_vcpus(self, instance_type: str, regions: Sequence[str]) -> int:
        """The default vCPU count of ``instance_type``, from the first Region that offers it."""
        for region in regions:
            try:
                types = self._client("ec2", region).describe_instance_types(
                    InstanceTypes=[instance_type]
                )["InstanceTypes"]
            except ClientError as exc:
                if _error_code(exc) == "InvalidInstanceType":
                    continue
                raise
            if types:
                return int(types[0]["VCpuInfo"]["DefaultVCpus"])
        raise QuotaError(f"EC2 offers no {instance_type} in {', '.join(regions)}")

    def _open_request(
        self, service_code: str, quota_code: str, region: str
    ) -> dict[str, Any] | None:
        """The newest increase request of one quota that AWS has not decided, if any."""
        paginator = self._client("service-quotas", region).get_paginator(
            "list_requested_service_quota_change_history_by_quota"
        )
        open_requests = [
            request
            for page in paginator.paginate(ServiceCode=service_code, QuotaCode=quota_code)
            for request in page.get("RequestedQuotas") or []
            if request.get("Status") in OPEN_STATUSES
        ]
        if not open_requests:
            return None
        return _open_request_summary(max(open_requests, key=_created))

    def plan_increase(
        self, target: QuotaTarget, desired_value: float, regions: Sequence[str]
    ) -> list[QuotaRequest]:
        """What requesting ``desired_value`` for ``target`` would do in each Region.

        Nothing is submitted: a quota at or above the value, one AWS does not
        adjust, and one with an undecided request are reported as such, and
        the rest come back ``ready`` for :meth:`submit`. The Regions are
        planned at once.
        """
        return each_at_once(regions, lambda region: self._plan(target, desired_value, region))

    def _plan(self, target: QuotaTarget, desired_value: float, region: str) -> QuotaRequest:
        request = QuotaRequest(
            region, target.service_code, target.quota_code, target.label, desired_value
        )
        try:
            if target.model_id:
                record = self.bedrock_model_quota(target.model_id, region)
            else:
                record = self._quota(target.service_code, target.quota_code, region)
        except QuotaError as exc:
            request.outcome, request.message = "not-found", str(exc)
            return request
        except ClientError as exc:
            missing = _error_code(exc) == "NoSuchResourceException"
            request.outcome = "not-found" if missing else "failed"
            request.message = _error_message(exc)
            return request
        except BotoCoreError as exc:
            request.outcome, request.message = "failed", str(exc)
            return request
        request.quota_code = str(record["QuotaCode"])
        request.quota_name = str(record["QuotaName"])
        request.current_value = float(record["Value"])
        request.unit = _unit(target.service_code, record)
        if not record.get("Adjustable"):
            request.outcome = "not-adjustable"
            request.message = "AWS does not take increase requests for this quota"
        elif request.current_value >= desired_value:
            request.outcome = "already-sufficient"
            request.message = f"the quota is already {format_number(request.current_value)}"
        else:
            try:
                open_request = self._open_request(request.service_code, request.quota_code, region)
            except (BotoCoreError, ClientError) as exc:
                request.outcome, request.message = "failed", describe_error(exc)
                return request
            if open_request is not None:
                request.outcome = "open-request"
                request.request_id = open_request["id"]
                request.status = open_request["status"]
                request.case_id = open_request["case_id"]
                request.message = (
                    f"AWS has not decided request {open_request['id']} for "
                    f"{format_number(open_request['desired_value'])} yet"
                )
        return request

    def submit(self, request: QuotaRequest) -> QuotaRequest:
        """Send a ``ready`` request to Service Quotas and record AWS's answer on it."""
        client = self._client("service-quotas", request.region)
        try:
            response = client.request_service_quota_increase(
                ServiceCode=request.service_code,
                QuotaCode=request.quota_code,
                DesiredValue=request.desired_value,
            )
        except ClientError as exc:
            already = _error_code(exc) == "ResourceAlreadyExistsException"
            request.outcome = "open-request" if already else "failed"
            request.message = _refusal(exc, request.region)
            return request
        except BotoCoreError as exc:
            # A connection that failed after sending may still have made the request.
            request.outcome = "failed"
            request.message = (
                f"{exc}; see whether AWS received it with: gco quotas history -r {request.region}"
            )
            return request
        requested = response["RequestedQuota"]
        request.outcome = "submitted"
        request.request_id = requested.get("Id")
        request.status = requested.get("Status")
        request.case_id = requested.get("CaseId") or None
        return request


def _refusal(exc: ClientError, region: str) -> str:
    """Why Service Quotas refused a request, with what the user can do about it."""
    code = _error_code(exc)
    message = _error_message(exc)
    if code in ("AccessDeniedException", "DependencyAccessDeniedException"):
        return f"{message}; {_SUPPORT_CASE_PERMISSION}"
    if code == "ResourceAlreadyExistsException":
        return f"{message}; see it with: gco quotas history -r {region}"
    if code == "QuotaExceededException":
        return (
            f"{message}; the account has as many open increase requests as Service Quotas "
            "allows, so wait for one to be decided"
        )
    return message
