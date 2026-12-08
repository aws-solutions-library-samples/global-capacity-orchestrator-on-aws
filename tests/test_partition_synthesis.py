"""Synthesizes the app once per AWS partition GCO deploys to (``gco/partitions.py``).

The ``unit:cdk:partitions`` CI job runs this module, and ``scripts/split_tests.py``
keeps it out of the core shards. Each partition in ``PARTITIONS`` gets two
configurations: the shipped cdk.json deployed to the partition's Regions, and the
same with every opt-in feature the partition offers turned on (FSx for Lustre,
Valkey, Aurora pgvector, the vector store and the analytics environment, each
left off or adjusted where a gap of the partition refuses it). Each is built
through ``tests/_cdk_app_builder.py`` with the five cdk-nag packs, and must
synthesize with no unacknowledged cdk-nag finding. Its templates must also:

* name no other partition in an ARN, and no other partition's DNS suffix in a
  Regional endpoint hostname (``kms:ViaService`` values aside: KMS writes them
  with ``.amazonaws.com`` in every partition);
* hold nothing a gap of the partition rules out: Global Accelerator, a DynamoDB
  global table, an Active Lambda tracing mode, the Transaction Search custom
  resource or a ``"true"`` tracing replacement, and the mission-memory vector
  index;
* pass cfn-lint, at the version the job's ``CFN_LINT_VERSION`` pins, with no
  error for the partition's Regions. Its resource type check (E3006) compares
  every resource type with the Region's CloudFormation registry, which cfn-lint
  bundles; for eusc-de-east-1 the bundled registry is a copy of us-east-1's, so
  there the gap checks above are what stands in for it.

A green run shows that the app synthesizes for each partition with what the
partition offers; it deploys nothing, so it cannot show that an AWS service
behaves there as its documentation says.
"""

from __future__ import annotations

import importlib.metadata
import json
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import aws_cdk as cdk
import botocore.loaders
import pytest
import yaml

from gco.partitions import PARTITIONS, gaps_of
from gco.stacks.nag_suppressions import nag_validation_plugins
from tests._cdk_app_builder import STAND_IN_IMAGE_URI, load_context, synthesize_app

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "unit-tests.yml"
JOB = "unit-cdk-partitions"

_ARN = re.compile(r"\barn:(aws(?:-[a-z]+)*):")
_REGIONAL_HOST = re.compile(
    r"\b(?:[a-z0-9-]+\.)+[a-z]{2}(?:-[a-z]+)+-\d\.(?P<suffix>amazonaws\.com\.cn|amazonaws\.com"
    r"|amazonaws\.eu)\b"
)


def opt_in_overrides(partition: str) -> dict[str, Any]:
    """cdk.json overrides turning on every opt-in feature ``partition`` offers.

    Read from the partition's gaps, so a gap added to ``gco/partitions.py``
    changes the configuration with it.
    """
    lacks = {gap.feature for gap in gaps_of(partition)}
    overrides: dict[str, Any] = {
        "fsx_lustre": {
            "enabled": True,
            "deployment_type": "PERSISTENT_2" if "fsx_lustre_scratch" in lacks else "SCRATCH_2",
        },
        "aurora_pgvector": {
            "enabled": True,
            "min_acu": 0.5 if "aurora_scale_to_zero" in lacks else 0,
        },
        "eks_cluster": {"endpoint_access": "PUBLIC_AND_PRIVATE"},
    }
    if "elasticache_valkey_9" not in lacks:
        overrides["valkey"] = {"enabled": True}
    if not lacks & {"dynamodb_vector_index", "dynamodb_global_tables", "bedrock"}:
        overrides["vector_store"] = {"enabled": True}
    if not lacks & {"cognito_user_pools", "ecr_privatelink"}:
        overrides["analytics_environment"] = {"enabled": True}
    return overrides


def _strings(node: object, path: str = "") -> Iterator[tuple[str, str]]:
    """Every string in a template, with its JSON path."""
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(value, f"{path}/{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _strings(value, f"{path}[{index}]")


def _mappings(node: object) -> Iterator[Mapping[str, Any]]:
    """Every object in a template, at any depth."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _mappings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _mappings(value)


def dns_suffix(partition: str) -> str:
    """The DNS suffix of ``partition``'s endpoints, from the installed SDK's data."""
    endpoints = botocore.loaders.create_loader().load_data("endpoints")
    return next(
        str(entry["dnsSuffix"])
        for entry in endpoints["partitions"]
        if entry["partition"] == partition
    )


def partition_literal_findings(templates: Mapping[str, Any], partition: str) -> list[str]:
    """ARNs of another partition, and Regional hostnames with another DNS suffix."""
    suffix = dns_suffix(partition)
    findings = []
    for name, template in templates.items():
        for path, text in _strings(template):
            if STAND_IN_IMAGE_URI in text:
                continue  # the offline image stand-in, not a template value
            for match in _ARN.finditer(text):
                if match.group(1) != partition:
                    findings.append(f"{name}{path}: an {match.group(1)} ARN: {text[:160]}")
            if "kms:ViaService" in path:
                continue  # KMS writes these with .amazonaws.com in every partition
            for match in _REGIONAL_HOST.finditer(text):
                if match.group("suffix") != suffix:
                    findings.append(f"{name}{path}: {match.group(0)} does not end in {suffix}")
    return findings


def gap_findings(templates: Mapping[str, Any], partition: str) -> list[str]:
    """Resources and settings that a gap of ``partition`` rules out."""
    lacks = {gap.feature for gap in gaps_of(partition)}
    findings = []
    traced: list[str] = []
    for name, template in templates.items():
        for logical_id, resource in (template.get("Resources") or {}).items():
            kind = str(resource.get("Type", ""))
            properties = resource.get("Properties") or {}
            where = f"{name}: {logical_id}"
            if "global_accelerator" in lacks and kind.startswith("AWS::GlobalAccelerator::"):
                findings.append(f"{where} is a {kind}")
            if "dynamodb_global_tables" in lacks and kind == "AWS::DynamoDB::GlobalTable":
                findings.append(f"{where} is a DynamoDB global table")
            if kind == "AWS::Lambda::Function":
                mode = (properties.get("TracingConfig") or {}).get("Mode")
                traced.append(str(mode))
                if "lambda_xray" in lacks and mode == "Active":
                    findings.append(f"{where} traces with X-Ray (Mode Active)")
            if "transaction_search" in lacks and logical_id == "TransactionSearch":
                findings.append(f"{where} turns on Transaction Search")
            if lacks & {"dynamodb_vector_index", "bedrock"} and logical_id.startswith(
                "MissionMemoryVectorIndex"
            ):
                findings.append(f"{where} creates the mission-memory vector index")
        if "transaction_search" in lacks:
            for mapping in _mappings(template):
                if mapping.get("{{TRACING_ENABLED}}") == "true":
                    findings.append(f"{name}: the services are rendered GCO_TRACING_ENABLED true")
    if "lambda_xray" in lacks and "PassThrough" not in traced:
        findings.append("no Lambda function was found with PassThrough tracing to check")
    return findings


def cfn_lint_pin() -> str:
    """The cfn-lint version ``unit:cdk:partitions`` installs (its ``CFN_LINT_VERSION``)."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return str(workflow["jobs"][JOB]["env"]["CFN_LINT_VERSION"])


def cfn_lint_errors(outdir: Path, regions: list[str]) -> list[str]:
    """Every cfn-lint error in the cloud assembly's templates, for ``regions``."""
    try:
        from cfnlint.api import lint
    except ImportError:  # pragma: no cover - the job installs it
        pytest.fail(
            "cfn-lint is not installed; install the version unit:cdk:partitions pins: "
            f'pip install -c requirements-lock.txt "cfn-lint=={cfn_lint_pin()}"'
        )
    errors = []
    for path in sorted(outdir.glob("*.template.json")):
        for match in lint(path.read_text(encoding="utf-8"), regions=regions):
            if match.rule.id.startswith("E"):
                errors.append(f"{path.name}:{match.linenumber}: {match.rule.id} {match.message}")
    return errors


def nag_findings(outdir: Path) -> list[str]:
    """Every unacknowledged cdk-nag finding in the cloud assembly's validation report."""
    report = outdir / "validation-report.json"
    if not report.exists():
        return []
    findings = []
    for plugin in json.loads(report.read_text(encoding="utf-8")).get("pluginReports", []):
        for violation in plugin.get("violations", []):
            for construct in violation.get("violatingConstructs") or [{}]:
                findings.append(
                    f"[{plugin.get('pluginName')}] {violation.get('ruleName')} at "
                    f"{construct.get('constructPath', '?')}"
                )
    return sorted(set(findings))


CASES = [
    pytest.param(name, variant, id=f"{name}-{variant}")
    for name in PARTITIONS
    for variant in ("defaults", "opt-ins")
]


@pytest.mark.parametrize(("partition", "variant"), CASES)
def test_the_app_synthesizes_for_the_partition(partition: str, variant: str) -> None:
    overrides: dict[str, Any] = {"deployment_regions": PARTITIONS[partition].deployment_regions()}
    if variant == "opt-ins":
        overrides.update(opt_in_overrides(partition))
    app = cdk.App(context=load_context(overrides))
    cdk.Validations.of(app).add_plugins(*nag_validation_plugins(app, verbose=True))
    synthesize_app(app)
    outdir = Path(app.outdir)
    templates = {
        path.name: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(outdir.glob("*.template.json"))
    }
    assert templates, f"the synth wrote no templates to {outdir}"
    problems = {
        "cdk-nag": nag_findings(outdir),
        "partition literals": partition_literal_findings(templates, partition),
        "partition gaps": gap_findings(templates, partition),
        "cfn-lint": cfn_lint_errors(outdir, list(PARTITIONS[partition].regions)),
    }
    report = "\n".join(
        f"{check}:\n" + "\n".join(f"  {line}" for line in lines)
        for check, lines in problems.items()
        if lines
    )
    assert not report, f"{partition} ({variant}) fails:\n{report}"


def test_the_job_runs_the_pinned_cfn_lint() -> None:
    """The cfn-lint this module runs is the one CFN_LINT_VERSION pins."""
    assert re.fullmatch(r"\d+\.\d+\.\d+", cfn_lint_pin())
    assert importlib.metadata.version("cfn-lint") == cfn_lint_pin()


def test_the_opt_in_configuration_follows_the_gaps() -> None:
    """Where a gap refuses a feature, the opt-in configuration leaves it off."""
    assert set(opt_in_overrides("aws")) == {
        "fsx_lustre",
        "aurora_pgvector",
        "eks_cluster",
        "valkey",
        "vector_store",
        "analytics_environment",
    }
    eusc = opt_in_overrides("aws-eusc")
    assert eusc["fsx_lustre"]["deployment_type"] == "PERSISTENT_2"
    assert not {"valkey", "vector_store", "analytics_environment"} & set(eusc)
    assert opt_in_overrides("aws-us-gov")["aurora_pgvector"]["min_acu"] == 0.5
    assert "analytics_environment" not in opt_in_overrides("aws-cn")


def test_each_check_finds_what_it_looks_for(tmp_path: Path) -> None:
    """A template holding one of everything the checks rule out fails each check."""
    template = {
        "Resources": {
            "Accelerator": {
                "Type": "AWS::GlobalAccelerator::Accelerator",
                "Properties": {"Name": "gco"},
            },
            "Store": {"Type": "AWS::DynamoDB::GlobalTable", "Properties": {}},
            "Fn": {
                "Type": "AWS::Lambda::Function",
                "Properties": {"TracingConfig": {"Mode": "Active"}},
            },
            "TransactionSearch": {"Type": "AWS::CloudFormation::CustomResource"},
            "MissionMemoryVectorIndex184CFC7E": {"Type": "Custom::AWS"},
            "Trigger": {
                "Type": "Custom::Converge",
                "Properties": {
                    "ImageReplacements": {"{{TRACING_ENABLED}}": "true"},
                    "Bucket": "arn:aws:s3:::gco-bucket",
                    "Endpoint": "https://s3.cn-north-1.amazonaws.com/gco",
                    "Image": STAND_IN_IMAGE_URI,
                    "Condition": {
                        "StringEquals": {"kms:ViaService": "sqs.cn-north-1.amazonaws.com"}
                    },
                },
            },
        }
    }
    (tmp_path / "planted.template.json").write_text(json.dumps(template), encoding="utf-8")
    assert any(" E3006 " in error for error in cfn_lint_errors(tmp_path, ["us-gov-west-1"]))
    literals = partition_literal_findings({"planted": template}, "aws-cn")
    assert [line.split(": ", 1)[1].split(":")[0] for line in literals] == [
        "an aws ARN",
        "s3.cn-north-1.amazonaws.com does not end in amazonaws.com.cn",
    ]
    gaps = gap_findings({"planted": template}, "aws-eusc")
    assert len(gaps) == 7, gaps
    assert gaps[-1] == "no Lambda function was found with PassThrough tracing to check"
    assert gap_findings({"planted": template}, "aws") == []
