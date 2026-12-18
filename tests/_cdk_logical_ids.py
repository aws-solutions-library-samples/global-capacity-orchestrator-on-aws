"""The CloudFormation logical IDs the CDK app synthesizes, against a snapshot.

CloudFormation identifies each resource of a stack by its logical ID, and CDK
derives that ID from the construct's path. Moving a construct (under a new
parent construct, into another stack, or to a new construct id) gives its
resource a new logical ID even when nothing else about it changed. On the next
deploy CloudFormation creates a resource under the new ID and deletes the one
under the old ID; for a bucket, table, key or file system that deletes the data.

``tests/snapshots/cdk_logical_ids.json`` records every stack's logical IDs and
resource types for each configuration in :data:`SNAPSHOT_CONFIGS`: the shipped
``cdk.json`` (:data:`BASE_CONFIG`) in full, and each other configuration as
what it adds to and removes from that one (:func:`difference`).
``tests/test_cdk_logical_ids.py`` compares the shipped configuration in the
core suite, and ``tests/test_cdk_synthesis_matrix.py`` compares the other
configurations in the synthesis it already runs; it also fails a configuration
the snapshot does not record if it synthesizes a stateful resource no recorded
configuration has. ``scripts/update_cdk_logical_id_snapshot.py`` regenerates
the file.

The snapshot holds nothing account-specific and no asset hash. A few resource
types carry a hash of their own properties in their logical ID
(:data:`CONTENT_HASHED_TYPES`); the hash is replaced by
:data:`CONTENT_HASH_PLACEHOLDER`, since CDK changes those IDs on purpose.
"""

from __future__ import annotations

import difflib
import json
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

import aws_cdk as cdk
import pytest
from aws_cdk import cx_api

from tests._cdk_app_builder import PROJECT_ROOT, load_context, synthesize_app

#: ``{stack name: {logical ID: resource type}}`` for one synthesized app.
StackLogicalIds = dict[str, dict[str, str]]

SNAPSHOT_PATH = PROJECT_ROOT / "tests" / "snapshots" / "cdk_logical_ids.json"
SNAPSHOT_DISPLAY_PATH = "tests/snapshots/cdk_logical_ids.json"
UPDATE_SCRIPT = "scripts/update_cdk_logical_id_snapshot.py"

#: The configuration the snapshot records in full: the shipped ``cdk.json``.
#: Every other one is recorded as what it adds to and removes from this one.
BASE_CONFIG = "default-regions"

#: The configurations of ``tests/_cdk_config_matrix.CONFIGS`` the snapshot
#: records, the base first. When the list was made, these synthesized between
#: them every logical ID of every matrix configuration with the shipped Regions
#: and project name. ``tests/test_cdk_synthesis_matrix.py`` keeps that true for
#: stateful resources: a configuration outside the list fails when it
#: synthesizes one that none of these has.
SNAPSHOT_CONFIGS: tuple[str, ...] = (
    BASE_CONFIG,
    # The global and API Gateway stacks outside the monitoring Region, each
    # with its own alert topic and the alarms on its own metrics.
    "monitoring-region-split",
    # The monitoring stack that gco upgrade and gco stacks destroy-all
    # --keep-control-plane deploy before they delete the regional stacks.
    "control-plane-only-context",
    # Valkey Serverless, FSx for Lustre and Aurora PostgreSQL.
    "all-features-enabled",
    # The managed AWS PCS cluster, its node groups and queues, beside FSx.
    "pcs-managed-with-slinky-and-fsx",
    # The SageMaker HyperPod cluster.
    "hyperpod-enabled",
    # The analytics stack: Studio domain, Cognito user pool, EFS and buckets.
    "analytics-enabled",
    # The traffic-dial controller and its dead-letter queue.
    "ga-traffic-dial-monitor",
    # The supportability collector, its dead-letter queue and retry config.
    "supportability-enabled",
    # The vector store's global table and ingest pipeline.
    "vector-store-enabled",
    # Interface VPC endpoints and their security groups.
    "vpc-interface-endpoints-enforcement-off",
    # The EKS Capabilities (ACK and kro) and their roles.
    "eks-capabilities-enabled",
    # The X-Ray interface endpoint, and no Transaction Search custom resource.
    "tracing-without-transaction-search",
)

#: Resource types whose deletion or replacement loses data or running state
#: that a new resource does not bring back.
STATEFUL_TYPES: frozenset[str] = frozenset(
    {
        # Storage, databases, queues and logs: the resource holds the data.
        "AWS::Backup::BackupVault",
        "AWS::DynamoDB::GlobalTable",
        "AWS::DynamoDB::Table",
        "AWS::ECR::Repository",
        "AWS::EFS::FileSystem",
        "AWS::ElastiCache::CacheCluster",
        "AWS::ElastiCache::ReplicationGroup",
        "AWS::ElastiCache::ServerlessCache",
        "AWS::FSx::FileSystem",
        "AWS::Logs::LogGroup",
        "AWS::RDS::DBCluster",
        "AWS::RDS::DBInstance",
        "AWS::S3::Bucket",
        "AWS::SQS::Queue",
        # Keys and secrets: data encrypted under a deleted key cannot be read,
        # and a new secret holds a new value.
        "AWS::KMS::Key",
        "AWS::SecretsManager::Secret",
        # Users, and their Studio profiles and spaces.
        "AWS::Cognito::UserPool",
        "AWS::SageMaker::Domain",
        # Clusters: a new cluster starts without the workloads, nodes and job
        # state of the old one.
        "AWS::EKS::Cluster",
        "AWS::PCS::Cluster",
        "AWS::SageMaker::Cluster",
    }
)

#: Resource types whose logical ID CDK suffixes with an MD5 of the resource's
#: configuration, so that a change creates a new resource on purpose: an API
#: Gateway deployment of the API's current methods, and a Lambda function's
#: ``current_version``.
CONTENT_HASHED_TYPES: frozenset[str] = frozenset(
    {"AWS::ApiGateway::Deployment", "AWS::Lambda::Version"}
)
CONTENT_HASH_PLACEHOLDER = "<content-hash>"
_CONTENT_HASH = re.compile(r"[0-9a-f]{32}$")

#: Not a deployed resource: the version-reporting record CDK adds to a
#: template when version reporting is on.
IGNORED_TYPES: frozenset[str] = frozenset({"AWS::CDK::Metadata"})

_SNAPSHOT_COMMENT = (
    f"Generated by {UPDATE_SCRIPT}; do not edit by hand. CloudFormation deletes "
    "the resource of a logical ID that disappears: see CDK Logical IDs in CONTRIBUTING.md."
)

#: How many added resources of the same type a removal lists as its possible new ID.
_SIMILAR_ADDITIONS = 3


def normalized_logical_id(logical_id: str, resource_type: str) -> str:
    """``logical_id`` with the content hash of a :data:`CONTENT_HASHED_TYPES`
    resource replaced by :data:`CONTENT_HASH_PLACEHOLDER`."""
    if resource_type in CONTENT_HASHED_TYPES:
        return _CONTENT_HASH.sub(CONTENT_HASH_PLACEHOLDER, logical_id)
    return logical_id


def template_logical_ids(template: Mapping[str, Any]) -> dict[str, str]:
    """``{logical ID: resource type}`` for every resource of one template.

    Raises:
        ValueError: two resources normalize to the same logical ID, so the
            snapshot would hold only one of them.
    """
    ids: dict[str, str] = {}
    resources: Mapping[str, Any] = template.get("Resources") or {}
    for logical_id, resource in resources.items():
        resource_type = str(resource["Type"])
        if resource_type in IGNORED_TYPES:
            continue
        key = normalized_logical_id(logical_id, resource_type)
        if key in ids:
            raise ValueError(f"{logical_id} and another resource both record as {key}")
        ids[key] = resource_type
    return ids


def logical_ids(assembly: cx_api.CloudAssembly) -> StackLogicalIds:
    """Every stack's logical IDs in a synthesized cloud assembly, by stack name."""
    return {stack.stack_name: template_logical_ids(stack.template) for stack in assembly.stacks}


def synthesize_logical_ids(overrides: Mapping[str, Any]) -> StackLogicalIds:
    """Synthesize the whole app with ``overrides`` merged over ``cdk.json`` and
    return its logical IDs.

    The synthesis is the one ``tests/test_cdk_synthesis_matrix.py`` runs
    (``tests/_cdk_app_builder.synthesize_app``), into a temporary directory that
    is removed once the templates are read.
    """
    with tempfile.TemporaryDirectory(prefix="cdk-logical-ids-") as outdir:
        app = cdk.App(context=load_context(overrides), outdir=outdir)
        return logical_ids(synthesize_app(app))


class Difference(TypedDict):
    """How one configuration's logical IDs differ from the base configuration's.

    ``removed`` and ``added`` hold the logical IDs, with their types, that the
    configuration lacks or adds per stack; a logical ID whose type differs is in
    both. ``removed_stacks`` names the base's stacks the configuration does not
    synthesize at all.
    """

    added: StackLogicalIds
    removed: StackLogicalIds
    removed_stacks: list[str]


def difference(base: StackLogicalIds, variant: StackLogicalIds) -> Difference:
    """What turns the ``base`` logical IDs into the ``variant`` ones (see :func:`apply`)."""
    added: StackLogicalIds = {}
    removed: StackLogicalIds = {}
    for stack, ids in variant.items():
        if stack not in base:
            added[stack] = dict(ids)
            continue
        new = {key: kind for key, kind in ids.items() if base[stack].get(key) != kind}
        old = {key: kind for key, kind in base[stack].items() if ids.get(key) != kind}
        if new:
            added[stack] = new
        if old:
            removed[stack] = old
    return {
        "added": added,
        "removed": removed,
        "removed_stacks": sorted(base.keys() - variant.keys()),
    }


def apply(base: StackLogicalIds, change: Difference) -> StackLogicalIds:
    """The logical IDs :func:`difference` was given as ``variant``."""
    stacks = {
        stack: dict(ids) for stack, ids in base.items() if stack not in change["removed_stacks"]
    }
    for stack, ids in change["removed"].items():
        for logical_id in ids:
            del stacks[stack][logical_id]
    for stack, ids in change["added"].items():
        stacks.setdefault(stack, {}).update(ids)
    return stacks


def load_snapshot(path: Path = SNAPSHOT_PATH) -> dict[str, StackLogicalIds]:
    """The recorded logical IDs of every configuration, by configuration name."""
    document = json.loads(path.read_text(encoding="utf-8"))
    base_stacks: StackLogicalIds = document["base"]["stacks"]
    configurations = {str(document["base"]["configuration"]): base_stacks}
    variants: dict[str, Difference] = document["variants"]
    for name, change in variants.items():
        configurations[name] = apply(base_stacks, change)
    return configurations


def render_snapshot(configurations: Mapping[str, StackLogicalIds], base: str = BASE_CONFIG) -> str:
    """The snapshot file's text.

    The ``base`` configuration is recorded in full and every other one as its
    :func:`difference` from the base, so a change to resources that every
    configuration synthesizes alters one entry, not one per configuration.
    Keys are sorted and each resource has a line of its own, so a regenerated
    file differs from the old one only where logical IDs do.
    """
    base_stacks = configurations[base]
    document = {
        "_comment": _SNAPSHOT_COMMENT,
        "base": {"configuration": base, "stacks": base_stacks},
        "variants": {
            name: difference(base_stacks, stacks)
            for name, stacks in configurations.items()
            if name != base
        },
    }
    return json.dumps(document, indent=2, sort_keys=True) + "\n"


@dataclass(frozen=True)
class Change:
    """A logical ID whose resource type differs between the snapshot and a synthesis.

    ``before`` is the type the snapshot records and ``after`` the type
    synthesized now; ``None`` means the logical ID is absent on that side.
    """

    stack: str
    logical_id: str
    before: str | None
    after: str | None

    @property
    def stateful(self) -> bool:
        """Whether the snapshot records a :data:`STATEFUL_TYPES` resource here."""
        return self.before in STATEFUL_TYPES

    def describe(self) -> str:
        """One line: ``[-]`` removed, ``[~]`` type changed, ``[+]`` added."""
        if self.before is None:
            return f"[+] {self.stack}: {self.logical_id} ({self.after})"
        if self.after is None:
            return f"[-] {self.stack}: {self.logical_id} ({self.before})"
        return f"[~] {self.stack}: {self.logical_id} ({self.before}, now {self.after})"


def changes(expected: StackLogicalIds, actual: StackLogicalIds) -> list[Change]:
    """Every logical ID ``actual`` adds, removes or gives another type, sorted
    by stack and logical ID."""
    found: list[Change] = []
    for stack in sorted(expected.keys() | actual.keys()):
        before = expected.get(stack, {})
        after = actual.get(stack, {})
        for logical_id in sorted(before.keys() | after.keys()):
            old, new = before.get(logical_id), after.get(logical_id)
            if old != new:
                found.append(Change(stack, logical_id, old, new))
    return found


def _similar_additions(removed: Change, added: Sequence[Change]) -> list[Change]:
    """Added resources of the removed one's type, likeliest new ID first: the
    same stack before other stacks, then by how much of the old ID they keep."""

    def rank(candidate: Change) -> tuple[bool, float, str, str]:
        matcher = difflib.SequenceMatcher(None, removed.logical_id, candidate.logical_id)
        return (
            candidate.stack != removed.stack,
            -matcher.ratio(),
            candidate.stack,
            candidate.logical_id,
        )

    same_type = [change for change in added if change.after == removed.before]
    return sorted(same_type, key=rank)[:_SIMILAR_ADDITIONS]


def _section(title: str, entries: Sequence[str]) -> list[str]:
    """A titled, counted block of report lines; nothing when there are no entries."""
    return ["", f"{title} ({len(entries)}):", *entries] if entries else []


def _stack_summary(stack: str, ids: Mapping[str, str]) -> str:
    return f"  {stack} ({len(ids)} resource{'' if len(ids) == 1 else 's'})"


def diff_report(
    config_name: str,
    expected: StackLogicalIds,
    actual: StackLogicalIds,
    *,
    advice: bool = True,
) -> str | None:
    """How ``actual`` differs from the snapshot's ``expected``, or ``None`` when
    it does not.

    Stateful resources (:data:`STATEFUL_TYPES`) whose logical ID disappeared or
    whose type changed come first, each followed by the added resources of its
    type it may have become. A stack that is new or no longer synthesized is
    summarized rather than listed, apart from its stateful resources.
    ``advice`` appends how to update the snapshot.
    """
    found = changes(expected, actual)
    gone_stacks = expected.keys() - actual.keys()
    new_stacks = actual.keys() - expected.keys()
    if not found and not gone_stacks and not new_stacks:
        return None
    added = [change for change in found if change.before is None]
    removed = [change for change in found if change.before is not None]

    lines = [
        f"The logical IDs synthesized for configuration {config_name!r} differ from "
        f"{SNAPSHOT_DISPLAY_PATH}.",
        "CloudFormation deletes the resource of a logical ID that disappears, and "
        "rejects an update that changes the resource type of a logical ID.",
    ]
    stateful = [change for change in removed if change.stateful]
    if stateful:
        lines += ["", f"Stateful resources removed or retyped ({len(stateful)}):"]
        for change in stateful:
            lines.append(f"  {change.describe()}")
            similar = _similar_additions(change, added)
            if similar:
                names = ", ".join(f"{other.stack}: {other.logical_id}" for other in similar)
                lines.append(f"      same type added: {names}")
    lines += _section(
        "Other resources removed or retyped",
        [
            f"  {change.describe()}"
            for change in removed
            if not change.stateful and change.stack not in gone_stacks
        ],
    )
    lines += _section(
        "Resources added",
        [f"  {change.describe()}" for change in added if change.stack not in new_stacks],
    )
    lines += _section(
        "Stacks no longer synthesized",
        [_stack_summary(stack, expected[stack]) for stack in sorted(gone_stacks)],
    )
    lines += _section(
        "New stacks", [_stack_summary(stack, actual[stack]) for stack in sorted(new_stacks)]
    )
    if not removed:
        lines += ["", "Only additions: a deploy would create resources and delete none."]
    if advice:
        lines += [
            "",
            "If the change is intended, regenerate the snapshot and commit it with the change:",
            f"    python {UPDATE_SCRIPT} --config {config_name}",
            "A stateful resource's logical ID must not change without a migration plan: "
            "see CDK Logical IDs in CONTRIBUTING.md.",
        ]
    return "\n".join(lines)


def missing_report(config_name: str) -> str:
    """The failure for a configuration :data:`SNAPSHOT_CONFIGS` names but the
    snapshot does not record."""
    return (
        f"{SNAPSHOT_DISPLAY_PATH} records no configuration {config_name!r}. Record it with:\n"
        f"    python {UPDATE_SCRIPT} --config {config_name}"
    )


def assert_matches_snapshot(
    config_name: str,
    actual: StackLogicalIds,
    snapshot: Mapping[str, StackLogicalIds] | None = None,
) -> None:
    """Fail the calling test with :func:`diff_report` unless ``actual`` is what
    the snapshot (by default the committed file) records for ``config_name``."""
    recorded = load_snapshot() if snapshot is None else snapshot
    if config_name not in recorded:
        pytest.fail(missing_report(config_name), pytrace=False)
    report = diff_report(config_name, recorded[config_name], actual)
    if report is not None:
        pytest.fail(report, pytrace=False)


def unrecorded_stateful_resources(
    actual: StackLogicalIds, snapshot: Mapping[str, StackLogicalIds]
) -> list[str]:
    """The stateful resources of ``actual`` that no recorded configuration has.

    Only stacks the snapshot records are compared: a configuration with other
    Regions or another project name synthesizes the same constructs under other
    stack names, and its own stacks are left out.
    """
    recorded = {
        (stack, logical_id, resource_type)
        for stacks in snapshot.values()
        for stack, ids in stacks.items()
        for logical_id, resource_type in ids.items()
    }
    recorded_stacks = {stack for stacks in snapshot.values() for stack in stacks}
    return [
        f"  {stack}: {logical_id} ({resource_type})"
        for stack, ids in sorted(actual.items())
        if stack in recorded_stacks
        for logical_id, resource_type in sorted(ids.items())
        if resource_type in STATEFUL_TYPES and (stack, logical_id, resource_type) not in recorded
    ]


def assert_stateful_resources_recorded(
    config_name: str,
    actual: StackLogicalIds,
    snapshot: Mapping[str, StackLogicalIds] | None = None,
) -> None:
    """Fail the calling test if ``actual``, the logical IDs of a configuration
    the snapshot does not record, has a stateful resource that no recorded
    configuration has.

    Without this, a feature that adds a stateful resource under a configuration
    of its own would leave that resource's logical ID unguarded.
    """
    unrecorded = unrecorded_stateful_resources(
        actual, load_snapshot() if snapshot is None else snapshot
    )
    if unrecorded:
        pytest.fail(
            "\n".join(
                [
                    f"Configuration {config_name!r} synthesizes stateful resources that no "
                    f"configuration in {SNAPSHOT_DISPLAY_PATH} records, so nothing would "
                    "notice a change to their logical IDs:",
                    *unrecorded,
                    "",
                    f"Add {config_name!r}, or another configuration that creates them, to "
                    "SNAPSHOT_CONFIGS in tests/_cdk_logical_ids.py and record it:",
                    f"    python {UPDATE_SCRIPT} --config {config_name}",
                ]
            ),
            pytrace=False,
        )
