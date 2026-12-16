"""CDK configuration-matrix synthesis test. `tests/_cdk_config_matrix.CONFIGS`:
Full-app `app.synth()` validation parameterised over every entry in the shared
matrix, run serially to avoid shared CDK asset-staging races. Pairs with
`test_nag_compliance.py` which fans the IAM-relevant subset across CI runners
for cdk-nag; both build through `tests/_cdk_app_builder.py`. Each synthesized
config is also checked for one thing cdk-nag cannot see: every Secrets Manager
grant names exactly one secret (an exact reference, or an ARN ending in the
six-character suffix or `-??????`, never `*`), and every grant on the API
Gateway auth secret targets the API Gateway Region; and every CloudWatch alarm
reads metrics of, and notifies a topic in, its own Region (a dimension's
`Ref`/`Fn::GetAtt`/`Fn::ImportValue` or literal resource name places the
metric, CDK's cross-Region reader is another Region, and a metric naming no
resource must come from a namespace with a known publisher Region); and every
bucket that receives S3 server access logs is SSE-S3, as S3 requires of a log
destination; and every bucket aborts incomplete multipart uploads, and every
rule that expires objects in a versioned bucket has a rule that deletes the
noncurrent versions it leaves; and every default Lambda log group has exactly
one `Custom::LogRetention` of the configured period, and no template's
resources depend on one another in a circle. Also holds the knob-coverage guard: every
`try_get_context` key the `ConfigLoader` reads (AST-extracted) must be varied
by at least one matrix entry or carry a justification in
`MATRIX_COVERAGE_ALLOWLIST` — with staleness checks in both directions.

Parameterized over every entry in ``tests/_cdk_config_matrix.CONFIGS``
(the full set a user can pick from cdk.json — multi-region, FSx
toggles, analytics fixtures, and so on).

What this replaces
------------------
The previous workflow invoked the standalone script, which:
    * rewrote ``cdk.json`` in-place for each config (race-prone; can't
      parallelize without a lock),
    * shelled out to ``cdk synth --quiet`` 24 times, paying the
      Node.js + JSII cold start per invocation.

Running the same configs as an in-process pytest gives us:
    * serial execution in CI, avoiding CDK's shared in-process asset-staging
      cache races while still removing subprocess cold-start overhead,
    * context passed via ``cdk.App(context=…)`` — the supported
      CDK-level injection point, no file mutation,
    * the same builder and Docker image stand-in as ``test_nag_compliance.py``
      (``tests/_cdk_app_builder.py``), so Docker isn't required on the
      runner.

What this does *not* replace
----------------------------
``test_nag_compliance.py`` parameterizes over ``NAG_CONFIGS`` — a
curated IAM-relevant subset — and asserts zero unsuppressed cdk-nag
findings. That test stays as-is. This file asserts that ``app.synth()``
completes without raising for every config in ``CONFIGS``, mirroring what
the old script checked, plus two template invariants cdk-nag cannot see:
every Secrets Manager grant names exactly one secret, and the API Gateway
auth secret's grants target the Region that secret lives in; every
CloudWatch alarm reads metrics of, and notifies a topic in, its own Region;
every bucket that receives S3 server access logs uses SSE-S3; no bucket
keeps abandoned multipart uploads, or the noncurrent versions an expiry
leaves in a versioned bucket, without end; every default Lambda log group
gets exactly one retention, with no circular dependency in any template; and
every function's Lambda permissions form one ``DependsOn`` chain, so
CloudFormation never changes two of them at once.

The same synthesis guards logical IDs (``tests/_cdk_logical_ids.py``): a
configuration in ``SNAPSHOT_CONFIGS`` must synthesize exactly the logical IDs
``tests/snapshots/cdk_logical_ids.json`` records, and any other configuration
may synthesize only stateful resources some recorded configuration has.
"""

from __future__ import annotations

import graphlib
import json
import re
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aws_cdk as cdk
import pytest

from gco.stacks.log_retention import LOG_RETENTION_PROVIDER_ID
from tests._cdk_app_builder import load_context, synthesize_app
from tests._cdk_config_matrix import CONFIGS
from tests._cdk_logical_ids import (
    SNAPSHOT_CONFIGS,
    assert_matches_snapshot,
    assert_stateful_resources_recorded,
    logical_ids,
)

#: One ARN field as ``_render`` prints it: a literal, or a pseudo parameter such
#: as ``<AWS::AccountId>``, whose own colons a plain ``[^:]+`` would stop at.
_ARN_FIELD = r"(?:<[^>]+>|[^:<>]+)"
#: A secret ARN that names one secret: the six random characters Secrets Manager
#: appends either spelled out or matched with ``-??????``. A trailing ``*`` would
#: also match every other secret whose name starts the same way.
_SECRET_ARN = re.compile(
    rf"arn:{_ARN_FIELD}:secretsmanager:(?P<region>{_ARN_FIELD}):{_ARN_FIELD}:secret:"
    r"(?P<name>.+)-(?:\?{6}|[A-Za-z0-9]{6})"
)
#: CloudFormation functions that resolve to one secret's complete ARN.
_EXACT_REFERENCES = frozenset({"Ref", "Fn::GetAtt", "Fn::ImportValue"})


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _render(value: Any) -> str:
    """Flatten a CloudFormation value the way cdk-nag prints one in a finding.

    ``Fn::Join`` parts are joined, ``Ref`` becomes ``<Name>`` and ``Fn::GetAtt``
    ``<Name.Attr>``; anything else renders as compact JSON.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and len(value) == 1:
        ((function, argument),) = value.items()
        if function == "Fn::Join":
            separator, parts = argument
            return separator.join(_render(part) for part in parts)
        if function == "Ref":
            return f"<{argument}>"
        if function == "Fn::GetAtt":
            return f"<{'.'.join(argument) if isinstance(argument, list) else argument}>"
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _secret_grants(assembly: Any) -> list[tuple[str, Any]]:
    """``(location, resource)`` for every resource an Allow statement grants a
    Secrets Manager action on, from managed and inline policies alike."""
    grants: list[tuple[str, Any]] = []
    for stack in assembly.stacks:
        for logical_id, resource in (stack.template.get("Resources") or {}).items():
            properties = resource.get("Properties") or {}
            if resource.get("Type") in {"AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"}:
                documents = [properties.get("PolicyDocument") or {}]
            elif resource.get("Type") == "AWS::IAM::Role":
                documents = [
                    policy.get("PolicyDocument") or {}
                    for policy in properties.get("Policies") or []
                ]
            else:
                continue
            for document in documents:
                for statement in _as_list(document.get("Statement")):
                    actions = _as_list(statement.get("Action"))
                    if statement.get("Effect") != "Allow" or not any(
                        str(action).startswith("secretsmanager:") for action in actions
                    ):
                        continue
                    grants.extend(
                        (f"{stack.stack_name}/{logical_id}", granted)
                        for granted in _as_list(statement.get("Resource"))
                    )
    return grants


def _secret_grant_problems(
    assembly: Any, *, auth_secret: str, api_gateway_region: str
) -> list[str]:
    """Every Secrets Manager grant in ``assembly`` that does not name one secret
    in the Region it lives in, described for an assertion message.

    A grant is either an exact reference to a secret (``Ref``, ``Fn::GetAtt``,
    ``Fn::ImportValue``), an ARN ending in the six-character suffix or in
    ``-??????``, or ``*`` (actions such as ``GetRandomPassword`` that take no
    resource, covered by cdk-nag's IAM5 and the role's acknowledgment). The API
    Gateway auth secret is read from other stacks through an ARN built from its
    name, which must use the API Gateway Region: ``deployment_regions`` lets that
    differ from the global Region (``api-gateway-region-split``), where a grant in
    the wrong Region synthesizes cleanly and then denies every read. cdk-nag
    cannot catch that, because only ``*`` counts as a wildcard to IAM5.
    """
    problems = []
    for location, granted in _secret_grants(assembly):
        rendered = _render(granted)
        if rendered == "*" or (isinstance(granted, dict) and set(granted) <= _EXACT_REFERENCES):
            continue
        match = _SECRET_ARN.fullmatch(rendered)
        if match is None:
            problems.append(f"{location}: {rendered} does not name exactly one secret")
        elif match["name"] == auth_secret and match["region"] != api_gateway_region:
            problems.append(
                f"{location}: {rendered} reads the auth secret outside the API Gateway "
                f"Region {api_gateway_region}, where the API Gateway stack creates it"
            )
    return problems


def _fake_assembly(*resources: Any) -> SimpleNamespace:
    """A one-stack assembly holding one IAM policy per resource value."""
    template = {
        "Resources": {
            f"Policy{index}": {
                "Type": "AWS::IAM::Policy",
                "Properties": {
                    "PolicyDocument": {
                        "Statement": [
                            {
                                "Effect": "Allow",
                                "Action": ["secretsmanager:GetSecretValue"],
                                "Resource": resource,
                            }
                        ]
                    }
                },
            }
            for index, resource in enumerate(resources)
        }
    }
    return SimpleNamespace(stacks=[SimpleNamespace(stack_name="gco-us-east-1", template=template)])


def _joined_arn(region: str, name: str) -> dict[str, Any]:
    """An ARN the way a stack builds it from ``self.partition`` and ``self.account``."""
    return {
        "Fn::Join": [
            "",
            [
                "arn:",
                {"Ref": "AWS::Partition"},
                f":secretsmanager:{region}:",
                {"Ref": "AWS::AccountId"},
                f":secret:{name}",
            ],
        ]
    }


_AUTH_SECRET = "gco/api-gateway-auth-token"


@pytest.mark.parametrize(
    ("resource", "problem"),
    [
        (_joined_arn("us-west-2", f"{_AUTH_SECRET}-??????"), None),
        ({"Ref": "GCOAuthSecret12345678"}, None),
        ({"Fn::ImportValue": "gco-api-gateway:ExportsOutputRefGCOAuthSecret1234"}, None),
        ("arn:aws:secretsmanager:eu-west-1:123456789012:secret:other-AbCd12", None),
        ("*", None),
        (_joined_arn("us-west-2", f"{_AUTH_SECRET}*"), "does not name exactly one secret"),
        (_joined_arn("us-west-2", _AUTH_SECRET), "does not name exactly one secret"),
        (
            {
                "Fn::Join": [
                    "",
                    [{"Fn::ImportValue": "gco-api-gateway:ExportsOutputRefGCOAuthSecret1"}, "*"],
                ]
            },
            "does not name exactly one secret",
        ),
        (_joined_arn("us-east-2", f"{_AUTH_SECRET}-??????"), "outside the API Gateway Region"),
    ],
    ids=[
        "deterministic",
        "same-stack-ref",
        "import",
        "literal-full-arn",
        "bare-star",
        "trailing-star",
        "partial-arn",
        "import-star",
        "global-region",
    ],
)
def test_secret_grant_check(resource: Any, problem: str | None) -> None:
    """The template check behind ``test_synth_succeeds`` accepts each exact form
    and rejects each wildcard or wrong-Region one (here us-west-2 is the API
    Gateway Region), so it cannot pass vacuously."""
    problems = _secret_grant_problems(
        _fake_assembly(resource), auth_secret=_AUTH_SECRET, api_gateway_region="us-west-2"
    )
    if problem is None:
        assert problems == []
    else:
        assert len(problems) == 1 and problem in problems[0], problems


#: Resource types an alarm dimension can name by a literal physical name, and
#: the property that holds the name.
_NAMED_RESOURCES = {
    "AWS::ApiGateway::RestApi": "Name",
    "AWS::DynamoDB::Table": "TableName",
    "AWS::EKS::Cluster": "Name",
    "AWS::Lambda::Function": "FunctionName",
    "AWS::SQS::Queue": "QueueName",
}
#: The custom resource through which CDK reads a value from another Region.
_CROSS_REGION_READER = "Custom::CrossRegionExportReader"
_ALARM_TYPES = frozenset({"AWS::CloudWatch::Alarm", "AWS::CloudWatch::CompositeAlarm"})
_ACTION_KEYS = ("AlarmActions", "OKActions", "InsufficientDataActions")


def _alarm_metrics(properties: dict[str, Any]) -> list[dict[str, Any]]:
    """The metrics an alarm reads: its single metric, or each metric of its math."""
    if "Namespace" in properties:
        return [properties]
    return [
        query["MetricStat"]["Metric"]
        for query in properties.get("Metrics") or []
        if "MetricStat" in query
    ]


def _alarm_region_problems(assembly: Any, *, publisher_regions: Mapping[str, str]) -> list[str]:
    """Every alarm that reads a metric, or notifies a topic, outside its own Region.

    CloudWatch evaluates an alarm only against metrics of its own Region and an
    alarm's SNS action must be a topic of that Region, so an alarm on another
    Region's resource synthesizes and deploys cleanly and then never leaves
    ``OK``. A metric's Region is that of the resource one of its dimensions
    names: a ``Ref`` or ``Fn::GetAtt`` is the alarm's own stack, an
    ``Fn::ImportValue`` its Region (CloudFormation exports are regional), CDK's
    cross-Region reader another Region, and a literal the Region of every
    resource deployed under that physical name. A metric whose dimensions name
    no resource must be in a namespace of ``publisher_regions``, which says
    where it is published; any other namespace is a problem, so a new alarm
    cannot pass unchecked.
    """
    names: dict[str, set[str]] = {}
    for stack in assembly.stacks:
        for resource in (stack.template.get("Resources") or {}).values():
            name_property = _NAMED_RESOURCES.get(resource.get("Type"), "")
            name = (resource.get("Properties") or {}).get(name_property)
            if isinstance(name, str):
                names.setdefault(name, set()).add(stack.environment.region)

    problems = []
    for stack in assembly.stacks:
        region = stack.environment.region
        resources = stack.template.get("Resources") or {}

        def regions_of(value: Any, *, own_region: str = region, own: dict = resources) -> Any:
            """The Regions ``value`` places its resource in, or None if it names none."""
            if isinstance(value, str):
                return names.get(value)
            if isinstance(value, dict) and len(value) == 1:
                ((function, argument),) = value.items()
                if function == "Fn::ImportValue":
                    return {own_region}
                if function in {"Ref", "Fn::GetAtt"}:
                    target = argument if isinstance(argument, str) else argument[0]
                    if (own.get(target) or {}).get("Type") == _CROSS_REGION_READER:
                        return {"another Region"}
                    return {own_region}
            return None

        for logical_id, resource in resources.items():
            if resource.get("Type") not in _ALARM_TYPES:
                continue
            where = f"{stack.stack_name}/{logical_id}"
            properties = resource.get("Properties") or {}
            for metric in _alarm_metrics(properties):
                namespace = metric.get("Namespace")
                sources = [
                    found
                    for dimension in metric.get("Dimensions") or []
                    if (found := regions_of(dimension.get("Value"))) is not None
                ]
                if not sources:
                    publisher = publisher_regions.get(namespace)
                    if publisher is None:
                        problems.append(
                            f"{where}: no dimension of its {namespace} metric names a resource "
                            "and the namespace has no known publisher Region"
                        )
                    elif publisher != region:
                        problems.append(f"{where}: {namespace} is published in {publisher}")
                problems.extend(
                    f"{where}: reads {namespace} data from {', '.join(sorted(found))}"
                    for found in sources
                    if region not in found
                )
            for key in _ACTION_KEYS:
                for action in properties.get(key) or []:
                    found = regions_of(action)
                    if found is None:
                        match = re.search(r":sns:([^:]+):", _render(action))
                        found = {match[1].replace("<AWS::Region>", region)} if match else set()
                    if region not in found:
                        problems.append(f"{where}: notifies {_render(action)} in another Region")
    return problems


def _alarm_template(region: str, *resources: tuple[str, dict[str, Any]]) -> SimpleNamespace:
    """One synthesized stack in ``region`` holding ``(logical id, resource)`` pairs."""
    return SimpleNamespace(
        stack_name=f"gco-{region}",
        environment=SimpleNamespace(region=region),
        template={"Resources": dict(resources)},
    )


def _alarm(namespace: str, dimensions: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """A single-metric alarm on ``namespace`` with the given dimension values."""
    return {
        "Type": "AWS::CloudWatch::Alarm",
        "Properties": {
            "Namespace": namespace,
            "MetricName": "Errors",
            "Dimensions": [{"Name": key, "Value": value} for key, value in dimensions.items()],
            **extra,
        },
    }


_TOPIC = ("Topic", {"Type": "AWS::SNS::Topic"})
_REST_API = ("Api", {"Type": "AWS::ApiGateway::RestApi", "Properties": {"Name": "gco-global-api"}})
_READER = ("ExportsReader", {"Type": _CROSS_REGION_READER})


@pytest.mark.parametrize(
    ("stacks", "problem"),
    [
        (
            [
                _alarm_template(
                    "us-east-2",
                    _REST_API,
                    _TOPIC,
                    (
                        "A",
                        _alarm(
                            "AWS/ApiGateway",
                            {"ApiName": "gco-global-api"},
                            AlarmActions=[{"Ref": "Topic"}],
                        ),
                    ),
                )
            ],
            None,
        ),
        (
            [
                _alarm_template(
                    "us-east-2",
                    (
                        "A",
                        _alarm(
                            "AWS/Lambda",
                            {"FunctionName": {"Fn::ImportValue": "gco-api-gateway:Proxy"}},
                        ),
                    ),
                )
            ],
            None,
        ),
        (
            [
                _alarm_template(
                    "us-east-2",
                    (
                        "A",
                        {
                            "Type": "AWS::CloudWatch::Alarm",
                            "Properties": {
                                "Metrics": [
                                    {"Id": "e", "Expression": "SUM(METRICS())"},
                                    {
                                        "Id": "m0",
                                        "MetricStat": {
                                            "Metric": {
                                                "Namespace": "AWS/DynamoDB",
                                                "Dimensions": [
                                                    {"Name": "Operation", "Value": "GetItem"},
                                                    {
                                                        "Name": "TableName",
                                                        "Value": {"Ref": "Table"},
                                                    },
                                                ],
                                            }
                                        },
                                    },
                                ]
                            },
                        },
                    ),
                )
            ],
            None,
        ),
        ([_alarm_template("us-west-2", ("A", _alarm("GCO/BackendTLS", {"Project": "gco"})))], None),
        (
            [
                _alarm_template(
                    "us-east-2",
                    _REST_API,
                    (
                        "A",
                        _alarm(
                            "AWS/ApiGateway",
                            {"ApiName": "gco-global-api"},
                            AlarmActions=["arn:aws:sns:us-east-2:123456789012:alerts"],
                        ),
                    ),
                )
            ],
            None,
        ),
        (
            [
                _alarm_template("us-west-2", _REST_API),
                _alarm_template(
                    "us-east-2", ("A", _alarm("AWS/ApiGateway", {"ApiName": "gco-global-api"}))
                ),
            ],
            "reads AWS/ApiGateway data from us-west-2",
        ),
        (
            [
                _alarm_template(
                    "us-east-2",
                    _READER,
                    (
                        "A",
                        _alarm(
                            "AWS/Lambda",
                            {
                                "FunctionName": {
                                    "Fn::GetAtt": ["ExportsReader", "/cdk/exports/proxy"]
                                }
                            },
                        ),
                    ),
                )
            ],
            "reads AWS/Lambda data from another Region",
        ),
        (
            [_alarm_template("us-east-2", ("A", _alarm("GCO/BackendTLS", {"Project": "gco"})))],
            "GCO/BackendTLS is published in us-west-2",
        ),
        (
            [_alarm_template("us-east-2", ("A", _alarm("GCO/Unknown", {"Project": "gco"})))],
            "has no known publisher Region",
        ),
        (
            [
                _alarm_template(
                    "us-east-2",
                    _REST_API,
                    _READER,
                    (
                        "A",
                        _alarm(
                            "AWS/ApiGateway",
                            {"ApiName": "gco-global-api"},
                            AlarmActions=[{"Fn::GetAtt": ["ExportsReader", "/cdk/exports/topic"]}],
                        ),
                    ),
                )
            ],
            "notifies",
        ),
        (
            [
                _alarm_template(
                    "us-east-2",
                    _REST_API,
                    (
                        "A",
                        _alarm(
                            "AWS/ApiGateway",
                            {"ApiName": "gco-global-api"},
                            OKActions=["arn:aws:sns:us-west-2:123456789012:alerts"],
                        ),
                    ),
                )
            ],
            "notifies arn:aws:sns:us-west-2",
        ),
        (
            [
                _alarm_template(
                    "us-east-2",
                    (
                        "A",
                        {
                            "Type": "AWS::CloudWatch::CompositeAlarm",
                            "Properties": {
                                "AlarmActions": [
                                    {
                                        "Fn::Join": [
                                            "",
                                            [
                                                "arn:aws:sns:us-west-2:",
                                                {"Ref": "AWS::AccountId"},
                                                ":alerts",
                                            ],
                                        ]
                                    }
                                ]
                            },
                        },
                    ),
                )
            ],
            "notifies",
        ),
    ],
    ids=[
        "literal-name-same-region",
        "import",
        "metric-math-ref",
        "known-publisher",
        "literal-topic-arn",
        "literal-name-other-region",
        "cross-region-reader",
        "publisher-other-region",
        "unknown-publisher",
        "cross-region-topic",
        "literal-topic-other-region",
        "joined-topic-other-region",
    ],
)
def test_alarm_region_check(stacks: list[SimpleNamespace], problem: str | None) -> None:
    """The template check behind ``test_synth_succeeds`` accepts each same-Region
    form and rejects each other-Region one (``GCO/BackendTLS`` is published in
    us-west-2 here), so it cannot pass vacuously."""
    problems = _alarm_region_problems(
        SimpleNamespace(stacks=stacks), publisher_regions={"GCO/BackendTLS": "us-west-2"}
    )
    if problem is None:
        assert problems == []
    else:
        assert len(problems) == 1 and problem in problems[0], problems


def _default_encryption(bucket: Mapping[str, Any]) -> list[Any]:
    """The ``SSEAlgorithm`` of each default-encryption rule of a bucket."""
    encryption = (bucket.get("Properties") or {}).get("BucketEncryption") or {}
    return [
        (rule.get("ServerSideEncryptionByDefault") or {}).get("SSEAlgorithm")
        for rule in encryption.get("ServerSideEncryptionConfiguration") or []
    ]


def _access_log_destination_problems(assembly: Any) -> list[str]:
    """Every bucket that receives S3 server access logs without SSE-S3.

    The S3 User Guide (Enabling Amazon S3 server access logging) requires the
    destination bucket to use SSE-S3: with SSE-KMS default encryption, log
    objects might be delivered encrypted with a key the bucket owner cannot
    access. Each source bucket's ``LoggingConfiguration`` names its destination
    by ``Ref``; a destination outside the source's stack cannot be checked here,
    so it is reported too. cdk-nag does not relate the two buckets.
    """
    problems = []
    for stack in assembly.stacks:
        resources = stack.template.get("Resources") or {}
        for logical_id, resource in resources.items():
            properties = resource.get("Properties") or {}
            if (
                resource.get("Type") != "AWS::S3::Bucket"
                or "LoggingConfiguration" not in properties
            ):
                continue
            destination = properties["LoggingConfiguration"].get("DestinationBucketName")
            target_id = destination.get("Ref") if isinstance(destination, dict) else None
            target = resources.get(target_id) if isinstance(target_id, str) else None
            if target is None or target.get("Type") != "AWS::S3::Bucket":
                problems.append(
                    f"{stack.stack_name}/{logical_id}: access logs go to "
                    f"{_render(destination)}, not a bucket of this stack"
                )
            elif _default_encryption(target) != ["AES256"]:
                problems.append(
                    f"{stack.stack_name}/{target_id}: receives the access logs of {logical_id} "
                    f"with default encryption {_default_encryption(target)}, not SSE-S3"
                )
    return problems


def _logged_bucket(destination: Any) -> dict[str, Any]:
    return {
        "Type": "AWS::S3::Bucket",
        "Properties": {"LoggingConfiguration": {"DestinationBucketName": destination}},
    }


def _encrypted_bucket(algorithm: str) -> dict[str, Any]:
    return {
        "Type": "AWS::S3::Bucket",
        "Properties": {
            "BucketEncryption": {
                "ServerSideEncryptionConfiguration": [
                    {"ServerSideEncryptionByDefault": {"SSEAlgorithm": algorithm}}
                ]
            }
        },
    }


@pytest.mark.parametrize(
    ("resources", "problem"),
    [
        ({"Data": _logged_bucket({"Ref": "Logs"}), "Logs": _encrypted_bucket("AES256")}, None),
        (
            {"Data": _logged_bucket({"Ref": "Logs"}), "Logs": _encrypted_bucket("aws:kms")},
            "gco-global/Logs: receives the access logs of Data with default encryption ['aws:kms']",
        ),
        (
            {"Data": _logged_bucket({"Ref": "Logs"}), "Logs": {"Type": "AWS::S3::Bucket"}},
            "with default encryption [], not SSE-S3",
        ),
        (
            {"Data": _logged_bucket({"Fn::ImportValue": "logs-bucket"})},
            "gco-global/Data: access logs go to",
        ),
        ({"Data": _logged_bucket("literal-bucket-name")}, "not a bucket of this stack"),
        (
            {"Data": _logged_bucket({"Ref": "Queue"}), "Queue": {"Type": "AWS::SQS::Queue"}},
            "not a bucket of this stack",
        ),
    ],
    ids=[
        "sse-s3-destination",
        "sse-kms-destination",
        "no-default-encryption",
        "imported-destination",
        "literal-destination",
        "destination-not-a-bucket",
    ],
)
def test_access_log_destination_check(resources: dict[str, Any], problem: str | None) -> None:
    """The template check behind ``test_synth_succeeds`` accepts an SSE-S3
    destination and rejects every other one, so it cannot pass vacuously."""
    stack = SimpleNamespace(stack_name="gco-global", template={"Resources": resources})
    problems = _access_log_destination_problems(SimpleNamespace(stacks=[stack]))
    if problem is None:
        assert problems == []
    else:
        assert len(problems) == 1 and problem in problems[0], problems


#: The rule properties that delete noncurrent versions: CDK renders the first,
#: and CloudFormation still accepts the older second one.
_NONCURRENT_EXPIRATIONS = ("NoncurrentVersionExpiration", "NoncurrentVersionExpirationInDays")


def _rule_covers(rule: Mapping[str, Any], prefix: str) -> bool:
    """Whether a lifecycle rule applies to every key that starts with ``prefix``.

    It does when it filters on nothing but a prefix of ``prefix`` (no prefix
    matches every key); tag and size filters leave keys out.
    """
    if rule.get("TagFilters") or "ObjectSizeGreaterThan" in rule or "ObjectSizeLessThan" in rule:
        return False
    return prefix.startswith(rule.get("Prefix") or "")


def _bucket_lifecycle_problems(assembly: Any) -> list[str]:
    """Every bucket that keeps abandoned uploads or expired data without end.

    The parts of a multipart upload that never completed are billed until a
    rule aborts the upload, so every bucket needs an enabled
    ``AbortIncompleteMultipartUpload`` rule over all of its keys. In a
    versioned bucket an ``Expiration`` action only adds a delete marker, and
    the expired data stays, billed, as a noncurrent version until a
    ``NoncurrentVersionExpiration`` action deletes it (S3 User Guide, Expiring
    objects). So every enabled rule that expires objects in a versioned bucket
    needs an enabled rule over the same keys that deletes noncurrent versions:
    the rule itself, or one that covers its prefix.
    """
    problems = []
    for stack in assembly.stacks:
        for logical_id, resource in (stack.template.get("Resources") or {}).items():
            if resource.get("Type") != "AWS::S3::Bucket":
                continue
            properties = resource.get("Properties") or {}
            rules = [
                rule
                for rule in (properties.get("LifecycleConfiguration") or {}).get("Rules") or []
                if rule.get("Status") == "Enabled"
            ]
            location = f"{stack.stack_name}/{logical_id}"
            if not any(
                "AbortIncompleteMultipartUpload" in rule and _rule_covers(rule, "")
                for rule in rules
            ):
                problems.append(f"{location}: no rule aborts incomplete multipart uploads")
            versioning = (properties.get("VersioningConfiguration") or {}).get("Status")
            if versioning not in ("Enabled", "Suspended"):
                continue
            for rule in rules:
                if "ExpirationInDays" not in rule and "ExpirationDate" not in rule:
                    continue
                prefix = rule.get("Prefix") or ""
                if not any(
                    any(key in other for key in _NONCURRENT_EXPIRATIONS)
                    and (other is rule or _rule_covers(other, prefix))
                    for other in rules
                ):
                    problems.append(
                        f"{location}: rule {rule.get('Id')!r} expires objects in a versioned "
                        "bucket, but no rule deletes the noncurrent versions it leaves"
                    )
    return problems


_ABORT_RULE = {
    "Id": "Abort",
    "Status": "Enabled",
    "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7},
}
_NONCURRENT_RULE = {
    "Id": "Noncurrent",
    "Status": "Enabled",
    "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
    "ExpiredObjectDeleteMarker": True,
}


def _expiring_rule(prefix: str | None = None, **extra: Any) -> dict[str, Any]:
    rule: dict[str, Any] = {"Id": "Expire", "Status": "Enabled", "ExpirationInDays": 90, **extra}
    if prefix is not None:
        rule["Prefix"] = prefix
    return rule


def _lifecycle_bucket(*rules: dict[str, Any], versioning: str | None = "Enabled") -> dict[str, Any]:
    properties: dict[str, Any] = {"LifecycleConfiguration": {"Rules": list(rules)}}
    if versioning is not None:
        properties["VersioningConfiguration"] = {"Status": versioning}
    return {"Type": "AWS::S3::Bucket", "Properties": properties}


@pytest.mark.parametrize(
    ("bucket", "problem"),
    [
        (_lifecycle_bucket(_expiring_rule(), _NONCURRENT_RULE, _ABORT_RULE), None),
        (
            _lifecycle_bucket(
                _expiring_rule("logs/", NoncurrentVersionExpiration={"NoncurrentDays": 1}),
                _ABORT_RULE,
            ),
            None,
        ),
        (
            _lifecycle_bucket(
                _expiring_rule("logs/2026/"), {**_NONCURRENT_RULE, "Prefix": "logs/"}, _ABORT_RULE
            ),
            None,
        ),
        (
            _lifecycle_bucket(
                _expiring_rule(),
                {"Id": "Old", "Status": "Enabled", "NoncurrentVersionExpirationInDays": 1},
                _ABORT_RULE,
            ),
            None,
        ),
        (_lifecycle_bucket(_expiring_rule(), _ABORT_RULE, versioning=None), None),
        (_lifecycle_bucket(_ABORT_RULE), None),
        (
            _lifecycle_bucket(_expiring_rule(), _ABORT_RULE),
            "gco-global/Bucket: rule 'Expire' expires objects in a versioned bucket",
        ),
        (
            _lifecycle_bucket(_expiring_rule(), _ABORT_RULE, versioning="Suspended"),
            "rule 'Expire' expires objects in a versioned bucket",
        ),
        (
            _lifecycle_bucket(
                {"Id": "Expire", "Status": "Enabled", "ExpirationDate": "2030-01-01T00:00:00Z"},
                _ABORT_RULE,
            ),
            "rule 'Expire' expires objects in a versioned bucket",
        ),
        (
            _lifecycle_bucket(
                _expiring_rule("reports/"), {**_NONCURRENT_RULE, "Prefix": "adhoc/"}, _ABORT_RULE
            ),
            "no rule deletes the noncurrent versions it leaves",
        ),
        (
            _lifecycle_bucket(
                _expiring_rule(), {**_NONCURRENT_RULE, "Status": "Disabled"}, _ABORT_RULE
            ),
            "no rule deletes the noncurrent versions it leaves",
        ),
        (
            _lifecycle_bucket(
                _expiring_rule(),
                {**_NONCURRENT_RULE, "TagFilters": [{"Key": "tier", "Value": "cold"}]},
                _ABORT_RULE,
            ),
            "no rule deletes the noncurrent versions it leaves",
        ),
        (
            _lifecycle_bucket(
                _expiring_rule(), {**_NONCURRENT_RULE, "ObjectSizeLessThan": 128}, _ABORT_RULE
            ),
            "no rule deletes the noncurrent versions it leaves",
        ),
        (
            _lifecycle_bucket(_expiring_rule(), _NONCURRENT_RULE),
            "gco-global/Bucket: no rule aborts incomplete multipart uploads",
        ),
        ({"Type": "AWS::S3::Bucket"}, "no rule aborts incomplete multipart uploads"),
        (
            _lifecycle_bucket({**_ABORT_RULE, "Prefix": "uploads/"}),
            "no rule aborts incomplete multipart uploads",
        ),
        (
            _lifecycle_bucket({**_ABORT_RULE, "Status": "Disabled"}),
            "no rule aborts incomplete multipart uploads",
        ),
    ],
    ids=[
        "noncurrent-rule-over-every-key",
        "noncurrent-in-the-expiring-rule",
        "noncurrent-rule-over-a-shorter-prefix",
        "legacy-noncurrent-property",
        "unversioned-expiry",
        "no-expiry",
        "no-noncurrent-rule",
        "versioning-suspended",
        "expiry-by-date",
        "noncurrent-rule-on-another-prefix",
        "noncurrent-rule-disabled",
        "noncurrent-rule-tag-filtered",
        "noncurrent-rule-size-filtered",
        "no-abort-rule",
        "no-lifecycle",
        "abort-rule-under-a-prefix",
        "abort-rule-disabled",
    ],
)
def test_bucket_lifecycle_check(bucket: dict[str, Any], problem: str | None) -> None:
    """The template check behind ``test_synth_succeeds`` accepts each bounded
    lifecycle and rejects every gap, so it cannot pass vacuously."""
    stack = SimpleNamespace(stack_name="gco-global", template={"Resources": {"Bucket": bucket}})
    problems = _bucket_lifecycle_problems(SimpleNamespace(stacks=[stack]))
    if problem is None:
        assert problems == []
    else:
        assert len(problems) == 1 and problem in problems[0], problems


def _references(value: Any) -> set[str]:
    """The names a CloudFormation value refers to: ``Ref``, ``Fn::GetAtt`` and
    the ``${Name}``/``${Name.Attribute}`` of ``Fn::Sub`` that its own variables
    do not define. Pseudo parameters and template parameters are included; the
    caller keeps the names of resources."""
    if isinstance(value, list):
        return set().union(*(_references(item) for item in value))
    if not isinstance(value, dict):
        return set()
    found: set[str] = set()
    for function, argument in value.items():
        if function == "Ref" and isinstance(argument, str):
            found.add(argument)
        elif function == "Fn::GetAtt":
            found.add(str(argument[0] if isinstance(argument, list) else argument.split(".")[0]))
        elif function == "Fn::Sub":
            text, variables = (argument, {}) if isinstance(argument, str) else argument
            names = {name.split(".")[0] for name in re.findall(r"\$\{([^!}][^}]*)\}", text)}
            found |= (names - set(variables)) | _references(variables)
        else:
            found |= _references(argument)
    return found


def _dependency_cycle(resources: Mapping[str, Any]) -> list[str]:
    """A circle of references and ``DependsOn`` among ``resources``, or ``[]``.

    CloudFormation rejects a template whose resources depend on one another in
    a circle, which ``app.synth()`` does not: aws-cdk-lib's own template
    validation reports it only as a warning unless a feature flag is set.
    """
    graph = {
        logical_id: (
            _references(resource.get("Properties"))
            | {str(name) for name in _as_list(resource.get("DependsOn"))}
        )
        & resources.keys()
        for logical_id, resource in resources.items()
    }
    try:
        graphlib.TopologicalSorter(graph).prepare()
    except graphlib.CycleError as error:
        return [str(node) for node in error.args[1]]
    return []


def _log_retention_problems(assembly: Any, *, retention_days: int) -> list[str]:
    """Every default Lambda log group without exactly one retention, and every circle.

    Lambda logs a function that names no group of its own
    (``LoggingConfig.LogGroup``) to ``/aws/lambda/<function>``, which it creates
    with no retention. Each such function needs one ``Custom::LogRetention``
    naming that group, except the stack's LogRetention function, which gives its
    own group a retention itself (``gco/stacks/log_retention.py``); no other
    function may have one, no two of a stack may name the same group, and each
    carries cdk.json's ``cloudwatch_logs.retention_days``. The stack's resources
    must not depend on one another in a circle: the EKS cluster waits for its
    group's ``Custom::LogRetention``, and Lambda functions whose groups the same
    LogRetention function serves wait for the cluster.
    """
    problems = []
    for stack in assembly.stacks:
        resources = stack.template.get("Resources") or {}
        retentions = {
            logical_id: resource.get("Properties") or {}
            for logical_id, resource in resources.items()
            if resource.get("Type") == "Custom::LogRetention"
        }
        named = Counter(
            json.dumps(properties.get("LogGroupName"), sort_keys=True)
            for properties in retentions.values()
        )
        problems.extend(
            f"{stack.stack_name}: {count} Custom::LogRetention resources name {name}"
            for name, count in named.items()
            if count > 1
        )
        problems.extend(
            f"{stack.stack_name}/{logical_id}: RetentionInDays is "
            f"{properties.get('RetentionInDays')!r}, cdk.json asks for {retention_days}"
            for logical_id, properties in retentions.items()
            if properties.get("RetentionInDays") != retention_days
        )
        for logical_id, resource in resources.items():
            if resource.get("Type") != "AWS::Lambda::Function":
                continue
            logging_config = (resource.get("Properties") or {}).get("LoggingConfig") or {}
            needs_one = not logging_config.get("LogGroup") and not logical_id.startswith(
                LOG_RETENTION_PROVIDER_ID
            )
            default_group = {"Fn::Join": ["", ["/aws/lambda/", {"Ref": logical_id}]]}
            count = named[json.dumps(default_group, sort_keys=True)]
            location = f"{stack.stack_name}/{logical_id}"
            if needs_one and not count:
                problems.append(f"{location}: no Custom::LogRetention names its default log group")
            elif count and not needs_one:
                problems.append(
                    f"{location}: a Custom::LogRetention names its default log group, "
                    "which needs none"
                )
        cycle = _dependency_cycle(resources)
        if cycle:
            problems.append(f"{stack.stack_name}: circular dependency {' -> '.join(cycle)}")
    return problems


def _lambda_permission_order_problems(assembly: Any) -> list[str]:
    """Every function whose permissions CloudFormation would change in parallel.

    Lambda refuses a second concurrent change to one function's resource
    policy (``ResourceConflictException``), so a stack delete that removes two
    of a function's permissions at once fails. ``LambdaPermissionOrderAspect``
    in ``app.py`` chains them; here each function's permissions must form one
    chain of ``DependsOn``: one waits for none of the others, and each of the
    rest waits for exactly one, which no other waits for.
    """
    problems = []
    for stack in assembly.stacks:
        resources = stack.template.get("Resources") or {}
        by_function: dict[str, list[str]] = {}
        for logical_id, resource in resources.items():
            if resource.get("Type") == "AWS::Lambda::Permission":
                function = json.dumps(
                    (resource.get("Properties") or {}).get("FunctionName"), sort_keys=True
                )
                by_function.setdefault(function, []).append(logical_id)
        for function, members in by_function.items():
            waits_for = {
                member: [
                    name for name in _as_list(resources[member].get("DependsOn")) if name in members
                ]
                for member in members
            }
            heads = [member for member, before in waits_for.items() if not before]
            earlier = Counter(name for before in waits_for.values() for name in before)
            if (
                len(heads) != 1
                or any(len(before) > 1 for before in waits_for.values())
                or any(count > 1 for count in earlier.values())
            ):
                problems.append(
                    f"{stack.stack_name}: the {len(members)} Lambda permissions on {function} "
                    "are not one DependsOn chain, so CloudFormation would change several at once"
                )
    return problems


def _permission(function: str, *depends_on: str) -> dict[str, Any]:
    resource: dict[str, Any] = {
        "Type": "AWS::Lambda::Permission",
        "Properties": {"FunctionName": {"Fn::GetAtt": [function, "Arn"]}},
    }
    if depends_on:
        resource["DependsOn"] = list(depends_on)
    return resource


@pytest.mark.parametrize(
    ("resources", "problem"),
    [
        ({"P1": _permission("Fn")}, None),
        ({"P1": _permission("Fn"), "P2": _permission("Fn", "P1", "FnRole")}, None),
        (
            {
                "P1": _permission("Fn"),
                "P2": _permission("Fn", "P1"),
                "P3": _permission("Fn", "P2"),
                "Q1": _permission("Other"),
                "Q2": _permission("Other", "Q1"),
            },
            None,
        ),
        ({"P1": _permission("Fn"), "P2": _permission("Fn")}, "the 2 Lambda permissions"),
        (
            {"P1": _permission("Fn"), "P2": _permission("Fn", "P1"), "P3": _permission("Fn", "P1")},
            "the 3 Lambda permissions",
        ),
        (
            {
                "P1": _permission("Fn"),
                "P2": _permission("Fn"),
                "P3": _permission("Fn", "P1", "P2"),
            },
            "the 3 Lambda permissions",
        ),
        (
            {"P1": _permission("Fn", "P2"), "P2": _permission("Fn", "P1")},
            "the 2 Lambda permissions",
        ),
    ],
    ids=(
        "lone",
        "chained-with-other-dependency",
        "two-chains-for-two-functions",
        "unchained",
        "two-wait-for-one",
        "one-waits-for-two",
        "circle",
    ),
)
def test_lambda_permission_order_check(resources: dict[str, Any], problem: str | None) -> None:
    """The template check behind ``test_synth_succeeds`` for the permission order."""
    stack = SimpleNamespace(
        stack_name="gco-regional-api-us-east-1", template={"Resources": resources}
    )
    problems = _lambda_permission_order_problems(SimpleNamespace(stacks=[stack]))
    if problem is None:
        assert problems == []
    else:
        assert len(problems) == 1 and problem in problems[0], problems


_PROVIDER = f"{LOG_RETENTION_PROVIDER_ID}FD4BFC8A"


def _lambda(**properties: Any) -> dict[str, Any]:
    return {"Type": "AWS::Lambda::Function", "Properties": properties}


def _retention(function: str, days: int = 30) -> dict[str, Any]:
    return {
        "Type": "Custom::LogRetention",
        "Properties": {
            "ServiceToken": {"Fn::GetAtt": [_PROVIDER, "Arn"]},
            "LogGroupName": {"Fn::Join": ["", ["/aws/lambda/", {"Ref": function}]]},
            "RetentionInDays": days,
        },
    }


def _queue(**extra: Any) -> dict[str, Any]:
    return {"Type": "AWS::SQS::Queue", **extra}


_OWN_GROUP = {"LogGroup": {"Ref": "Group"}}


@pytest.mark.parametrize(
    ("resources", "problem"),
    [
        ({_PROVIDER: _lambda(), "Fn": _lambda(), "FnLogs": _retention("Fn")}, None),
        (
            {
                "Fn": _lambda(LoggingConfig={**_OWN_GROUP, "LogFormat": "JSON"}),
                "Group": {"Type": "AWS::Logs::LogGroup"},
            },
            None,
        ),
        (
            {
                # ${B} is the variable, not the resource B, and ${!B} a literal.
                "A": _queue(Properties={"P": {"Fn::Sub": ["${B}-${AWS::Region}", {"B": "x"}]}}),
                "B": _queue(Properties={"P": {"Fn::Sub": "${A.Arn}${!B}"}}),
            },
            None,
        ),
        (
            {_PROVIDER: _lambda(), "Fn": _lambda(LoggingConfig={"LogFormat": "JSON"})},
            "gco-global/Fn: no Custom::LogRetention names its default log group",
        ),
        (
            {"Fn": _lambda(), "One": _retention("Fn"), "Two": _retention("Fn")},
            "gco-global: 2 Custom::LogRetention resources name",
        ),
        (
            {_PROVIDER: _lambda(), "Own": _retention(_PROVIDER)},
            f"gco-global/{_PROVIDER}: a Custom::LogRetention names its default log group",
        ),
        (
            {"Fn": _lambda(LoggingConfig=_OWN_GROUP), "FnLogs": _retention("Fn")},
            "gco-global/Fn: a Custom::LogRetention names its default log group, which needs none",
        ),
        (
            {"Fn": _lambda(), "FnLogs": _retention("Fn", days=7)},
            "gco-global/FnLogs: RetentionInDays is 7, cdk.json asks for 30",
        ),
        (
            {"A": _queue(DependsOn="B"), "B": _queue(DependsOn=["A"])},
            "gco-global: circular dependency",
        ),
        (
            {
                "A": _queue(Properties={"P": {"Fn::GetAtt": "B.Arn"}}),
                "B": _queue(Properties={"P": [{"Fn::Sub": "${C}"}]}),
                "C": _queue(Properties={"P": {"Fn::Join": ["", [{"Ref": "A"}]]}}),
            },
            "gco-global: circular dependency",
        ),
    ],
    ids=[
        "default-group-retained",
        "own-group",
        "sub-variables-and-pseudo-parameters",
        "default-group-without-retention",
        "two-retentions-for-one-group",
        "provider-group-retained",
        "own-group-retained",
        "other-retention-period",
        "depends-on-circle",
        "reference-circle",
    ],
)
def test_log_retention_check(resources: dict[str, Any], problem: str | None) -> None:
    """The template check behind ``test_synth_succeeds`` accepts each default
    Lambda log group with exactly one retention and rejects every gap,
    duplicate, wrong period and circle, so it cannot pass vacuously."""
    stack = SimpleNamespace(stack_name="gco-global", template={"Resources": resources})
    problems = _log_retention_problems(SimpleNamespace(stacks=[stack]), retention_days=30)
    if problem is None:
        assert problems == []
    else:
        assert len(problems) == 1 and problem in problems[0], problems


@pytest.mark.parametrize(("config_name", "overrides"), CONFIGS, ids=[c[0] for c in CONFIGS])
def test_synth_succeeds(config_name: str, overrides: dict[str, Any]) -> None:
    """Every config in the shared matrix must synthesize without raising; every
    Secrets Manager grant it renders must name exactly one secret, in the Region
    that secret lives in (see ``_secret_grant_problems``); and every alarm must
    read metrics of, and notify a topic in, its own Region
    (see ``_alarm_region_problems``); and every server access log destination
    must be SSE-S3 (see ``_access_log_destination_problems``); and every bucket
    must abort incomplete multipart uploads and delete the noncurrent versions
    its expiry rules leave (see ``_bucket_lifecycle_problems``); and every
    default Lambda log group must get exactly one retention, of the configured
    period, with no resources depending on one another in a circle (see
    ``_log_retention_problems``); and every function's Lambda permissions must
    form one ``DependsOn`` chain (see ``_lambda_permission_order_problems``). Its
    logical IDs
    must match the snapshot when the snapshot records the config, and its
    stateful resources must be recorded under another config otherwise
    (``tests/_cdk_logical_ids.py``)."""
    from gco.config.config_loader import ConfigLoader
    from gco.stacks.constants import api_gateway_auth_secret_name

    app = cdk.App(context=load_context(overrides))
    assembly = synthesize_app(app)

    config = ConfigLoader(app)
    problems = _secret_grant_problems(
        assembly,
        auth_secret=api_gateway_auth_secret_name(config.get_project_name()),
        api_gateway_region=config.get_api_gateway_region(),
    )
    assert not problems, "Secrets Manager grants that IAM would scope wrongly:\n" + "\n".join(
        problems
    )
    # The backend TLS certificate manager, in the API Gateway stack, publishes
    # GCO/BackendTLS from that Region (lambda/tls-certificate-manager/handler.py).
    alarm_problems = _alarm_region_problems(
        assembly, publisher_regions={"GCO/BackendTLS": config.get_api_gateway_region()}
    )
    assert not alarm_problems, "Alarms outside the Region of their data:\n" + "\n".join(
        alarm_problems
    )
    log_problems = _access_log_destination_problems(assembly)
    assert not log_problems, "Access-log destinations S3 cannot deliver to:\n" + "\n".join(
        log_problems
    )
    lifecycle_problems = _bucket_lifecycle_problems(assembly)
    assert not lifecycle_problems, (
        "Buckets that keep abandoned uploads or expired versions:\n" + "\n".join(lifecycle_problems)
    )
    retention_problems = _log_retention_problems(
        assembly, retention_days=config.get_cloudwatch_logs_config()["retention_days"]
    )
    assert not retention_problems, (
        "Log groups without exactly one retention, or circular dependencies:\n"
        + "\n".join(retention_problems)
    )
    permission_problems = _lambda_permission_order_problems(assembly)
    assert not permission_problems, (
        "Lambda permissions CloudFormation would change in parallel:\n"
        + "\n".join(permission_problems)
    )
    ids = logical_ids(assembly)
    if config_name in SNAPSHOT_CONFIGS:
        assert_matches_snapshot(config_name, ids)
    else:
        assert_stateful_resources_recorded(config_name, ids)


def test_every_config_knob_is_matrix_covered() -> None:
    """Every context key the loader reads is varied by the matrix or allowlisted.

    The knob inventory is extracted from ``gco/config/config_loader.py``'s
    AST (every ``try_get_context("...")`` literal — the loader's real read
    surface, not cdk.json's incidental contents), so a new configuration
    block cannot ship without either a synthesis-matrix entry exercising it
    or an explicit justification in ``MATRIX_COVERAGE_ALLOWLIST``. This
    guard exists because the matrix had silently drifted 11-of-22 knobs
    behind the loader: ``global_accelerator``, ``historical``,
    ``vector_store``, ``backend_tls``, and others had never synthesized off
    their defaults.
    """
    import ast

    import gco.config.config_loader as loader_module
    from tests._cdk_config_matrix import MATRIX_COVERAGE_ALLOWLIST

    loader_path = Path(loader_module.__file__)
    tree = ast.parse(loader_path.read_text(encoding="utf-8"))

    def _context_key(argument: ast.expr) -> str | None:
        """Resolve a ``try_get_context`` argument: a literal, or a module-level constant."""
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
            return argument.value
        if isinstance(argument, ast.Name):
            value = getattr(loader_module, argument.id, None)
            if isinstance(value, str):
                return value
        return None

    read_keys = {
        key
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "try_get_context"
        and node.args
        and (key := _context_key(node.args[0])) is not None
    }
    assert read_keys, "no try_get_context reads found; the extraction is broken"
    assert "gco:control-plane-only" in read_keys, "constant-named context keys must resolve"

    covered = {key for _, overrides in CONFIGS for key in overrides}
    allowlisted = set(MATRIX_COVERAGE_ALLOWLIST)

    uncovered = sorted(read_keys - covered - allowlisted)
    assert not uncovered, (
        "ConfigLoader reads these context keys but no synthesis-matrix entry "
        "varies them and they carry no allowlist justification — add a config "
        f"to tests/_cdk_config_matrix.CONFIGS or allowlist with a reason: {uncovered}"
    )

    stale_allowlist = sorted(allowlisted & covered)
    assert not stale_allowlist, (
        "these keys are allowlisted as deliberately-unvaried but a matrix "
        f"entry now covers them — delete the stale allowlist entries: {stale_allowlist}"
    )

    unknown_allowlist = sorted(allowlisted - read_keys)
    assert not unknown_allowlist, (
        f"these allowlist entries name keys the loader no longer reads: {unknown_allowlist}"
    )
