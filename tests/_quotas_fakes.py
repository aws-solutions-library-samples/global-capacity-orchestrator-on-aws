"""An in-memory AWS for :class:`cli.quotas.QuotaService`.

:class:`FakeQuotaAws` holds quotas, increase requests, Bedrock foundation
models, instance types and usage figures, and answers the Service Quotas,
CloudWatch, Bedrock and EC2 calls ``QuotaService`` makes from them. Every call
is recorded in :attr:`FakeQuotaAws.calls` with the IAM action it needs and
the resource it is on, so a test can check what was read or requested and
that a policy grants it. :meth:`FakeQuotaAws.factory` is the
``client_factory`` a ``QuotaService`` takes.

Listings come back two quotas per page, so every paginated read is shown to
follow more than one page.

Usage::

    aws = FakeQuotaAws()
    aws.add_quota("us-east-1", "ec2", "L-DB2E81BA", "Running On-Demand G and VT instances", 64, default=0)
    service = QuotaService(aws.factory)
"""

from __future__ import annotations

import functools
import itertools
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3

from tests._aws import client_error

#: The IAM service prefix of each boto3 service the fake serves.
_IAM_PREFIXES = {
    "service-quotas": "servicequotas",
    "cloudwatch": "cloudwatch",
    "bedrock": "bedrock",
    "ec2": "ec2",
}

#: Service Quotas operations whose IAM resource is the quota.
_QUOTA_RESOURCE_OPERATIONS = frozenset(
    {
        "GetServiceQuota",
        "ListRequestedServiceQuotaChangeHistoryByQuota",
        "RequestServiceQuotaIncrease",
    }
)

#: Quotas per listing page.
PAGE_SIZE = 2

#: When the fake's increase requests are created, an hour apart from this.
_EPOCH = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@functools.cache
def _api_names(service: str) -> dict[str, str]:
    """boto3 method name -> API operation name, from botocore's own model."""
    client = boto3.client(service, region_name="us-east-1")
    return dict(client.meta.method_to_api_mapping)


@dataclass(frozen=True)
class Call:
    """One call a client made: its Region, boto3 service, operation and parameters."""

    region: str
    service: str
    operation: str
    params: dict[str, Any]

    @property
    def action(self) -> str:
        return f"{_IAM_PREFIXES[self.service]}:{self.operation}"

    def resource(self, *, partition: str = "aws", account: str = "123456789012") -> str:
        """The ARN IAM authorizes the call on, or ``*`` for an action with no resource type."""
        if self.service == "service-quotas" and self.operation in _QUOTA_RESOURCE_OPERATIONS:
            quota = f"{self.params['ServiceCode']}/{self.params['QuotaCode']}"
            return f"arn:{partition}:servicequotas:{self.region}:{account}:{quota}"
        if self.service == "bedrock" and self.operation == "GetFoundationModel":
            model = self.params["modelIdentifier"]
            return f"arn:{partition}:bedrock:{self.region}::foundation-model/{model}"
        return "*"


@dataclass
class FakeQuotaAws:
    """Quotas, requests, models and instance types, by Region where AWS keeps them so.

    ``applied`` and ``defaults`` map ``(region, service code, quota code)`` to
    a quota record; ``requests`` maps a Region to its increase requests;
    ``models`` maps a base model id to ``(provider name, model name)``;
    ``vcpus`` maps ``(region, instance type)`` to its vCPUs; ``usage`` maps
    ``(region, usage Class dimension)`` to the latest datapoint. A
    ``failures`` entry ``(region or "*", operation) -> exception`` makes that
    call raise.
    """

    applied: dict[tuple[str, str, str], dict[str, Any]] = field(default_factory=dict)
    defaults: dict[tuple[str, str, str], dict[str, Any]] = field(default_factory=dict)
    requests: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    models: dict[str, tuple[str, str]] = field(default_factory=dict)
    vcpus: dict[tuple[str, str], int] = field(default_factory=dict)
    usage: dict[tuple[str, str], float] = field(default_factory=dict)
    failures: dict[tuple[str, str], Exception] = field(default_factory=dict)
    calls: list[Call] = field(default_factory=list)
    _ids: Iterator[int] = field(default_factory=lambda: itertools.count(1))

    # -- setting up ---------------------------------------------------------

    def add_quota(
        self,
        region: str,
        service_code: str,
        quota_code: str,
        name: str,
        value: float | None,
        *,
        default: float,
        adjustable: bool = True,
        usage_class: str | None = None,
    ) -> None:
        """A quota AWS defaults to ``default``; ``value`` is the applied one (``None``: never set)."""
        record: dict[str, Any] = {
            "ServiceCode": service_code,
            "QuotaCode": quota_code,
            "QuotaName": name,
            "Value": default,
            "Unit": "None",
            "Adjustable": adjustable,
        }
        if usage_class:
            record["UsageMetric"] = {
                "MetricNamespace": "AWS/Usage",
                "MetricName": "ResourceCount",
                "MetricDimensions": {
                    "Class": usage_class,
                    "Resource": "vCPU",
                    "Service": "EC2",
                    "Type": "Resource",
                },
                "MetricStatisticRecommendation": "Maximum",
            }
        self.defaults[(region, service_code, quota_code)] = dict(record)
        if value is not None:
            self.applied[(region, service_code, quota_code)] = {**record, "Value": value}

    def add_request(
        self,
        region: str,
        service_code: str,
        quota_code: str,
        desired: float,
        status: str,
        *,
        name: str = "",
        hours_ago: int = 0,
        case_id: str = "",
    ) -> str:
        """An increase request the account made; returns its id."""
        request_id = f"req-{next(self._ids)}"
        self.requests.setdefault(region, []).append(
            {
                "Id": request_id,
                "CaseId": case_id,
                "ServiceCode": service_code,
                "QuotaCode": quota_code,
                "QuotaName": name or quota_code,
                "DesiredValue": desired,
                "Status": status,
                "Created": _EPOCH - timedelta(hours=hours_ago),
                "LastUpdated": _EPOCH - timedelta(hours=hours_ago),
            }
        )
        return request_id

    def fail(self, operation: str, code: str, *, region: str = "*", message: str = "") -> None:
        """Make ``operation`` (an API name such as ``GetServiceQuota``) raise ``code``."""
        self.failures[(region, operation)] = client_error(
            code, message=message or code, operation=operation
        )

    # -- what boto3 sees ----------------------------------------------------

    def factory(self, service: str, region: str) -> Any:
        return _Client(self, service, region)

    def operations(self) -> list[str]:
        """The API operations called, in order."""
        return [call.operation for call in self.calls]

    def _record(self, region: str, service: str, method: str, params: dict[str, Any]) -> None:
        operation = _api_names(service)[method]
        self.calls.append(Call(region, service, operation, dict(params)))
        for key in ((region, operation), ("*", operation)):
            if key in self.failures:
                raise self.failures[key]


#: The models cdk.json's ``context.bedrock`` sets, and their quotas' names.
OPUS = "global.anthropic.claude-opus-5-5"
OPUS_QUOTA = "Global cross-region model inference tokens per minute for Anthropic Claude Opus 5.5"
GPT = "global.openai.gpt-6.2-sol"
GPT_QUOTA = "Global cross-region model inference tokens per minute for GPT-6.2 Sol"
KIMI = "global.moonshotai.kimi-k3"
KIMI_QUOTA = "Global cross-region model inference tokens per minute for Moonshot AI Kimi K3"
TITAN = "amazon.titan-embed-text-v2:0"
TITAN_QUOTA = "On-demand model inference tokens per minute for Amazon Titan Text Embeddings V2"


def add_instance_quotas(aws: FakeQuotaAws, region: str, *, value: float = 64) -> None:
    """Every EC2 quota of ``cli.quotas.INSTANCE_QUOTAS`` in ``region``, AWS's default 0."""
    from cli.quotas import INSTANCE_QUOTAS

    for quota in INSTANCE_QUOTAS:
        purchase = "Spot" if quota.spot else "OnDemand"
        aws.add_quota(
            region,
            "ec2",
            quota.quota_code,
            quota.quota_name,
            value,
            default=0,
            usage_class=f"{quota.alias.removesuffix('-spot').upper()}/{purchase}",
        )


def add_bedrock_quotas(aws: FakeQuotaAws, region: str) -> None:
    """The cdk.json models' quotas in ``region``: Kimi K3 at AWS's default only, Titan fixed."""
    aws.models.update(
        {
            "anthropic.claude-opus-5-5": ("Anthropic", "Claude Opus 5.5"),
            "openai.gpt-6.2-sol": ("OpenAI", "GPT-6.2 Sol"),
            "moonshotai.kimi-k3": ("Moonshot AI", "Kimi K3"),
            TITAN: ("Amazon", "Titan Text Embeddings V2"),
        }
    )
    aws.add_quota(region, "bedrock", "L-OPUS", OPUS_QUOTA, 30_000_000, default=30_000_000)
    aws.add_quota(region, "bedrock", "L-GPT", GPT_QUOTA, 2_000_000, default=2_000_000)
    aws.add_quota(region, "bedrock", "L-KIMI", KIMI_QUOTA, None, default=10_000_000)
    aws.add_quota(
        region, "bedrock", "L-TITAN", TITAN_QUOTA, 300_000, default=300_000, adjustable=False
    )
    aws.add_quota(region, "bedrock", "L-OTHER", "Batch inference jobs per model", 20, default=20)


class _Client:
    """A boto3 client of one service in one Region, backed by a :class:`FakeQuotaAws`."""

    def __init__(self, aws: FakeQuotaAws, service: str, region: str) -> None:
        self._aws = aws
        self._service = service
        self._region = region

    def _record(self, method: str, **params: Any) -> None:
        self._aws._record(self._region, self._service, method, params)

    def _key(self, service_code: str, quota_code: str) -> tuple[str, str, str]:
        return (self._region, service_code, quota_code)

    # -- Service Quotas -----------------------------------------------------

    def get_service_quota(self, **params: Any) -> dict[str, Any]:
        self._record("get_service_quota", **params)
        record = self._aws.applied.get(self._key(params["ServiceCode"], params["QuotaCode"]))
        if record is None:
            raise client_error("NoSuchResourceException", operation="GetServiceQuota")
        return {"Quota": dict(record)}

    def get_aws_default_service_quota(self, **params: Any) -> dict[str, Any]:
        self._record("get_aws_default_service_quota", **params)
        record = self._aws.defaults.get(self._key(params["ServiceCode"], params["QuotaCode"]))
        if record is None:
            raise client_error("NoSuchResourceException", operation="GetAWSDefaultServiceQuota")
        return {"Quota": dict(record)}

    def request_service_quota_increase(self, **params: Any) -> dict[str, Any]:
        self._record("request_service_quota_increase", **params)
        self._aws.add_request(
            self._region,
            params["ServiceCode"],
            params["QuotaCode"],
            params["DesiredValue"],
            "PENDING",
        )
        return {"RequestedQuota": dict(self._aws.requests[self._region][-1])}

    def get_paginator(self, method: str) -> _Paginator:
        return _Paginator(self, method)

    # -- CloudWatch, Bedrock, EC2 -------------------------------------------

    def get_metric_data(self, **params: Any) -> dict[str, Any]:
        self._record("get_metric_data", **params)
        results = []
        for query in params["MetricDataQueries"]:
            dimensions = {
                item["Name"]: item["Value"] for item in query["MetricStat"]["Metric"]["Dimensions"]
            }
            latest = self._aws.usage.get((self._region, dimensions.get("Class", "")))
            results.append({"Id": query["Id"], "Values": [] if latest is None else [latest, 1.0]})
        return {"MetricDataResults": results}

    def get_foundation_model(self, **params: Any) -> dict[str, Any]:
        self._record("get_foundation_model", **params)
        names = self._aws.models.get(params["modelIdentifier"])
        if names is None:
            raise client_error("ResourceNotFoundException", operation="GetFoundationModel")
        provider, model = names
        return {"modelDetails": {"providerName": provider, "modelName": model}}

    def describe_instance_types(self, **params: Any) -> dict[str, Any]:
        self._record("describe_instance_types", **params)
        [instance_type] = params["InstanceTypes"]
        vcpus = self._aws.vcpus.get((self._region, instance_type))
        if vcpus is None:
            raise client_error("InvalidInstanceType", operation="DescribeInstanceTypes")
        return {
            "InstanceTypes": [{"InstanceType": instance_type, "VCpuInfo": {"DefaultVCpus": vcpus}}]
        }


class _Paginator:
    def __init__(self, client: _Client, method: str) -> None:
        self._client = client
        self._method = method

    def paginate(self, **params: Any) -> Iterator[dict[str, Any]]:
        aws, region = self._client._aws, self._client._region
        self._client._record(self._method, **params)
        if self._method in ("list_service_quotas", "list_aws_default_service_quotas"):
            source = aws.applied if self._method == "list_service_quotas" else aws.defaults
            items = [
                dict(record)
                for (where, service_code, _), record in source.items()
                if where == region and service_code == params["ServiceCode"]
            ]
            key = "Quotas"
        else:
            items = [
                dict(request)
                for request in aws.requests.get(region, [])
                if params.get("ServiceCode") in (None, request["ServiceCode"])
                and params.get("QuotaCode") in (None, request["QuotaCode"])
                and params.get("Status") in (None, request["Status"])
            ]
            key = "RequestedQuotas"
        for start in range(0, max(len(items), 1), PAGE_SIZE):
            yield {key: items[start : start + PAGE_SIZE]}
