"""The CDK logical-ID snapshot: a guard against CloudFormation deleting resources.

CloudFormation deletes the resource of a logical ID that disappears from a
template, and CDK derives logical IDs from construct paths, so a refactor that
moves a construct deletes and recreates its resource; for a bucket, table, key
or file system that loses the data. ``tests/snapshots/cdk_logical_ids.json``
records every stack's logical IDs and resource types for the configurations in
``tests/_cdk_logical_ids.SNAPSHOT_CONFIGS``. This module synthesizes the shipped
``cdk.json`` configuration and compares it with the snapshot;
``tests/test_cdk_synthesis_matrix.py`` compares the other configurations in the
synthesis it already runs.

The other tests read the committed file or hand-built templates: the file's own
contract (exactly the configured entries, the layout the update script writes,
no nested stack, and a control-plane-only monitoring stack that keeps every
stateful resource, since ``gco upgrade`` deploys it before deleting the regional
stacks), the base-plus-differences layout, the normalization of content-hashed
IDs, the report that lists stateful resources first, the stateful-resource
guard the matrix applies to the configurations the snapshot does not record,
and ``scripts/update_cdk_logical_id_snapshot.py`` with the synthesis stubbed.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import update_cdk_logical_id_snapshot as update_script
from tests import _cdk_logical_ids as snapshot
from tests._cdk_config_matrix import CONFIGS

_DEPLOYMENT_HASH = "a5405d89c03ec788c5fe72934645947f"


# ---------------------------------------------------------------------------
# The shipped configuration, synthesized for real
# ---------------------------------------------------------------------------


def test_shipped_configuration_matches_snapshot() -> None:
    """The shipped ``cdk.json`` synthesizes exactly the recorded logical IDs.

    A failure lists stateful resources whose logical ID disappeared or whose
    type changed first, then everything else, and names the update command.
    """
    actual = snapshot.synthesize_logical_ids(dict(CONFIGS)["default-regions"])
    snapshot.assert_matches_snapshot("default-regions", actual)


# ---------------------------------------------------------------------------
# The snapshot file
# ---------------------------------------------------------------------------


def test_snapshot_configs_are_matrix_configs_led_by_the_shipped_one() -> None:
    """Each name is an entry of the synthesis matrix (which compares it), once;
    the first is ``default-regions``, which overrides nothing in ``cdk.json``."""
    matrix = dict(CONFIGS)
    assert snapshot.SNAPSHOT_CONFIGS[0] == snapshot.BASE_CONFIG == "default-regions"
    assert matrix["default-regions"] == {}
    assert len(set(snapshot.SNAPSHOT_CONFIGS)) == len(snapshot.SNAPSHOT_CONFIGS)
    unknown = [name for name in snapshot.SNAPSHOT_CONFIGS if name not in matrix]
    assert not unknown, f"not configurations of tests/_cdk_config_matrix.py: {unknown}"


def test_snapshot_records_exactly_the_snapshot_configs() -> None:
    recorded = set(snapshot.load_snapshot())
    expected = set(snapshot.SNAPSHOT_CONFIGS)
    assert recorded == expected, (
        f"{snapshot.SNAPSHOT_DISPLAY_PATH} is out of step with SNAPSHOT_CONFIGS: "
        f"missing={sorted(expected - recorded)}, stale={sorted(recorded - expected)}. "
        f"Regenerate it with: python {snapshot.UPDATE_SCRIPT}"
    )


def test_snapshot_file_is_what_the_update_script_writes() -> None:
    """Sorted, one resource per line, ending in a newline: a hand edit that
    breaks the layout would make the next regeneration's diff noisy."""
    text = snapshot.SNAPSHOT_PATH.read_text(encoding="utf-8")
    assert text == snapshot.render_snapshot(snapshot.load_snapshot()), (
        f"{snapshot.SNAPSHOT_DISPLAY_PATH} is not in the layout "
        f"{snapshot.UPDATE_SCRIPT} writes; regenerate it instead of editing it"
    )


def test_snapshot_holds_no_nested_stack() -> None:
    """``logical_ids`` reads top-level templates only. A nested stack's
    resources would be missing from the snapshot, so one must not be recorded
    until ``logical_ids`` also reads nested templates."""
    nested = [
        f"{config_name}: {stack}: {logical_id}"
        for config_name, stacks in snapshot.load_snapshot().items()
        for stack, ids in stacks.items()
        for logical_id, resource_type in ids.items()
        if resource_type == "AWS::CloudFormation::Stack"
    ]
    assert not nested, f"nested stacks, whose resources the snapshot would miss: {nested}"


def test_detaching_monitoring_from_the_regions_keeps_its_stateful_resources() -> None:
    """``gco upgrade`` and ``gco stacks destroy-all --keep-control-plane`` first
    update the monitoring stack in place with ``--context
    gco:control-plane-only=true`` (``StackManager.detach_monitoring_from_regions``)
    so the regional stacks can be deleted. A stateful resource that only the
    full topology synthesizes there, such as the cost-report bucket, would be
    deleted by that update."""
    recorded = snapshot.load_snapshot()
    full = recorded["default-regions"]["gco-monitoring"]
    detached = recorded["control-plane-only-context"]["gco-monitoring"]
    stateful = {
        logical_id: resource_type
        for logical_id, resource_type in full.items()
        if resource_type in snapshot.STATEFUL_TYPES
    }
    assert stateful, "sanity floor: the monitoring stack records no stateful resource"
    lost = sorted(
        f"{logical_id} ({resource_type})"
        for logical_id, resource_type in stateful.items()
        if detached.get(logical_id) != resource_type
    )
    assert not lost, (
        "the control-plane-only monitoring stack lacks these stateful resources, so "
        f"detaching it from the regions would delete them: {lost}"
    )


def test_stateful_types_are_well_formed_and_found_in_the_shipped_configuration() -> None:
    """Every entry is spelled like a CloudFormation type, and the shipped
    configuration records the common ones, so the report's stateful section
    cannot go quiet through a misspelled type."""
    malformed = sorted(
        name
        for name in snapshot.STATEFUL_TYPES
        if not re.fullmatch(r"AWS::[A-Za-z0-9]+::[A-Za-z0-9]+", name)
    )
    assert not malformed
    shipped = {
        resource_type
        for ids in snapshot.load_snapshot()["default-regions"].values()
        for resource_type in ids.values()
    }
    assert {
        "AWS::Backup::BackupVault",
        "AWS::DynamoDB::Table",
        "AWS::EFS::FileSystem",
        "AWS::EKS::Cluster",
        "AWS::KMS::Key",
        "AWS::Logs::LogGroup",
        "AWS::S3::Bucket",
        "AWS::SQS::Queue",
        "AWS::SecretsManager::Secret",
    } <= shipped & snapshot.STATEFUL_TYPES


# ---------------------------------------------------------------------------
# Reading logical IDs from templates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("logical_id", "resource_type", "expected"),
    [
        (
            f"GCOGlobalApiDeployment308C6B11{_DEPLOYMENT_HASH}",
            "AWS::ApiGateway::Deployment",
            "GCOGlobalApiDeployment308C6B11<content-hash>",
        ),
        (
            f"HandlerCurrentVersion8C2F5D4B{_DEPLOYMENT_HASH}",
            "AWS::Lambda::Version",
            "HandlerCurrentVersion8C2F5D4B<content-hash>",
        ),
        ("ApiDeployment1234ABCD", "AWS::ApiGateway::Deployment", "ApiDeployment1234ABCD"),
        (
            f"Bucket83908E77{_DEPLOYMENT_HASH}",
            "AWS::S3::Bucket",
            f"Bucket83908E77{_DEPLOYMENT_HASH}",
        ),
    ],
    ids=["deployment", "lambda-version", "deployment-without-hash", "other-type-kept"],
)
def test_normalized_logical_id(logical_id: str, resource_type: str, expected: str) -> None:
    assert snapshot.normalized_logical_id(logical_id, resource_type) == expected


def _template(**resources: str) -> dict[str, Any]:
    return {
        "Resources": {
            logical_id: {"Type": resource_type, "Properties": {"Ignored": True}}
            for logical_id, resource_type in resources.items()
        }
    }


def test_template_logical_ids_keeps_types_and_drops_cdk_metadata() -> None:
    template = _template(
        Bucket83908E77="AWS::S3::Bucket",
        CDKMetadata="AWS::CDK::Metadata",
        **{f"ApiDeployment1234ABCD{_DEPLOYMENT_HASH}": "AWS::ApiGateway::Deployment"},
    )
    assert snapshot.template_logical_ids(template) == {
        "Bucket83908E77": "AWS::S3::Bucket",
        "ApiDeployment1234ABCD<content-hash>": "AWS::ApiGateway::Deployment",
    }
    assert snapshot.template_logical_ids({"Outputs": {}}) == {}


def test_template_logical_ids_refuses_two_resources_with_one_record() -> None:
    template = _template(
        **{
            f"ApiDeployment1234ABCD{_DEPLOYMENT_HASH}": "AWS::ApiGateway::Deployment",
            f"ApiDeployment1234ABCD{'0' * 32}": "AWS::ApiGateway::Deployment",
        }
    )
    with pytest.raises(ValueError, match="both record as ApiDeployment1234ABCD<content-hash>"):
        snapshot.template_logical_ids(template)


def test_logical_ids_reads_every_stack_by_name() -> None:
    assembly = SimpleNamespace(
        stacks=[
            SimpleNamespace(
                stack_name="gco-global", template=_template(Table1="AWS::DynamoDB::Table")
            ),
            SimpleNamespace(stack_name="gco-empty", template={}),
        ]
    )
    assert snapshot.logical_ids(assembly) == {
        "gco-global": {"Table1": "AWS::DynamoDB::Table"},
        "gco-empty": {},
    }


_BASE = {
    "gco-global": {"Table1": "AWS::DynamoDB::Table", "Role1": "AWS::IAM::Role"},
    "gco-us-east-1": {"Cluster1": "AWS::EKS::Cluster", "Queue1": "AWS::SQS::Queue"},
    "gco-us-east-1-persistent": {"Bucket1": "AWS::S3::Bucket"},
}
_VARIANT = {
    "gco-global": {"Table1": "AWS::DynamoDB::Table", "Role1": "AWS::IAM::Role"},
    # One resource added, one gone, one whose type changed.
    "gco-us-east-1": {
        "Cluster1": "AWS::EKS::Cluster",
        "Queue1": "AWS::SNS::Topic",
        "Fsx1": "AWS::FSx::FileSystem",
    },
    "gco-analytics": {"Pool1": "AWS::Cognito::UserPool"},
    "gco-empty": {},
}


def test_difference_records_what_a_variant_adds_and_removes() -> None:
    assert snapshot.difference(_BASE, _VARIANT) == {
        "added": {
            "gco-us-east-1": {"Queue1": "AWS::SNS::Topic", "Fsx1": "AWS::FSx::FileSystem"},
            "gco-analytics": {"Pool1": "AWS::Cognito::UserPool"},
            "gco-empty": {},
        },
        "removed": {"gco-us-east-1": {"Queue1": "AWS::SQS::Queue"}},
        "removed_stacks": ["gco-us-east-1-persistent"],
    }
    assert snapshot.difference(_BASE, _BASE) == {"added": {}, "removed": {}, "removed_stacks": []}


@pytest.mark.parametrize("variant", [_VARIANT, _BASE, {}], ids=["variant", "same", "nothing"])
def test_apply_rebuilds_the_variant_from_its_difference(variant: dict[str, Any]) -> None:
    rebuilt = snapshot.apply(_BASE, snapshot.difference(_BASE, variant))
    assert rebuilt == variant
    # The base is left as it was.
    assert _BASE["gco-us-east-1"] == {"Cluster1": "AWS::EKS::Cluster", "Queue1": "AWS::SQS::Queue"}


def test_snapshot_round_trips_through_its_rendering(tmp_path: Path) -> None:
    configurations = {"variant": _VARIANT, "base": _BASE, "same": _BASE}
    path = tmp_path / "snapshot.json"
    path.write_text(snapshot.render_snapshot(configurations, "base"), encoding="utf-8")

    assert snapshot.load_snapshot(path) == configurations
    text = path.read_text(encoding="utf-8")
    document = json.loads(text)
    assert list(document) == ["_comment", "base", "variants"]
    assert snapshot.UPDATE_SCRIPT in document["_comment"]
    assert document["base"] == {"configuration": "base", "stacks": _BASE}
    assert document["variants"] == {
        "same": {"added": {}, "removed": {}, "removed_stacks": []},
        "variant": snapshot.difference(_BASE, _VARIANT),
    }
    # Sorted, one resource per line, and a final newline.
    assert '        "Cluster1": "AWS::EKS::Cluster",\n        "Queue1": "AWS::SQS::Queue"\n' in text
    assert text.endswith("}\n")
    assert snapshot.render_snapshot(snapshot.load_snapshot(path), "base") == text


# ---------------------------------------------------------------------------
# Comparing and reporting
# ---------------------------------------------------------------------------


def test_changes_lists_additions_removals_and_type_changes_in_order() -> None:
    expected = {
        "gco-b": {
            "Kept": "AWS::IAM::Role",
            "Gone": "AWS::S3::Bucket",
            "Retyped": "AWS::SQS::Queue",
        },
        "gco-a": {"Old": "AWS::IAM::Role"},
    }
    actual = {
        "gco-b": {"Kept": "AWS::IAM::Role", "New": "AWS::S3::Bucket", "Retyped": "AWS::SNS::Topic"},
        "gco-c": {"Fresh": "AWS::IAM::Role"},
    }
    Change = snapshot.Change
    assert snapshot.changes(expected, actual) == [
        Change("gco-a", "Old", "AWS::IAM::Role", None),
        Change("gco-b", "Gone", "AWS::S3::Bucket", None),
        Change("gco-b", "New", None, "AWS::S3::Bucket"),
        Change("gco-b", "Retyped", "AWS::SQS::Queue", "AWS::SNS::Topic"),
        Change("gco-c", "Fresh", None, "AWS::IAM::Role"),
    ]
    assert snapshot.changes(expected, expected) == []


def test_change_describes_itself_and_knows_what_is_stateful() -> None:
    added = snapshot.Change("gco-a", "New", None, "AWS::S3::Bucket")
    removed = snapshot.Change("gco-a", "Old", "AWS::S3::Bucket", None)
    retyped = snapshot.Change("gco-a", "Queue", "AWS::SQS::Queue", "AWS::SNS::Topic")
    role = snapshot.Change("gco-a", "Role", "AWS::IAM::Role", None)

    assert added.describe() == "[+] gco-a: New (AWS::S3::Bucket)"
    assert removed.describe() == "[-] gco-a: Old (AWS::S3::Bucket)"
    assert retyped.describe() == "[~] gco-a: Queue (AWS::SQS::Queue, now AWS::SNS::Topic)"
    assert [change.stateful for change in (added, removed, retyped, role)] == [
        False,
        True,
        True,
        False,
    ]


def test_diff_report_is_none_for_equal_logical_ids() -> None:
    ids = {"gco-global": {"Table1": "AWS::DynamoDB::Table"}}
    assert snapshot.diff_report("default-regions", ids, json.loads(json.dumps(ids))) is None


def test_diff_report_leads_with_stateful_resources_and_names_their_possible_new_ids() -> None:
    expected = {
        "gco-us-east-1": {
            "RegionalBucket1A2B3C4D": "AWS::S3::Bucket",
            "JobQueue5E6F7A8B": "AWS::SQS::Queue",
            "ApplierRole1111AAAA": "AWS::IAM::Role",
            "Unchanged": "AWS::IAM::Role",
        },
        "gco-old": {"OldKey12345678": "AWS::KMS::Key", "OldRole12345678": "AWS::IAM::Role"},
    }
    actual = {
        "gco-us-east-1": {
            "StorageRegionalBucket9F8E7D6C": "AWS::S3::Bucket",
            "UnrelatedLogs0000AAAA": "AWS::S3::Bucket",
            "JobQueue5E6F7A8B": "AWS::SNS::Topic",
            "Unchanged": "AWS::IAM::Role",
        },
        "gco-new": {"RegionalBucketCopy00000000": "AWS::S3::Bucket", "NewRole": "AWS::IAM::Role"},
    }
    report = snapshot.diff_report("default-regions", expected, actual)
    assert report is not None
    lines = report.splitlines()

    assert lines[0] == (
        "The logical IDs synthesized for configuration 'default-regions' differ from "
        "tests/snapshots/cdk_logical_ids.json."
    )
    stateful = lines.index("Stateful resources removed or retyped (3):")
    assert lines[stateful + 1 : stateful + 6] == [
        # The key's stack is gone, but a stateful resource is still listed.
        "  [-] gco-old: OldKey12345678 (AWS::KMS::Key)",
        "  [~] gco-us-east-1: JobQueue5E6F7A8B (AWS::SQS::Queue, now AWS::SNS::Topic)",
        "  [-] gco-us-east-1: RegionalBucket1A2B3C4D (AWS::S3::Bucket)",
        # Same stack first, then the ID that keeps most of the old one.
        "      same type added: gco-us-east-1: StorageRegionalBucket9F8E7D6C, "
        "gco-us-east-1: UnrelatedLogs0000AAAA, gco-new: RegionalBucketCopy00000000",
        "",
    ]
    other = lines.index("Other resources removed or retyped (1):")
    assert other > stateful
    assert lines[other + 1] == "  [-] gco-us-east-1: ApplierRole1111AAAA (AWS::IAM::Role)"
    added = lines.index("Resources added (2):")
    assert lines[added + 1 : added + 3] == [
        "  [+] gco-us-east-1: StorageRegionalBucket9F8E7D6C (AWS::S3::Bucket)",
        "  [+] gco-us-east-1: UnrelatedLogs0000AAAA (AWS::S3::Bucket)",
    ]
    assert lines[lines.index("Stacks no longer synthesized (1):") + 1] == "  gco-old (2 resources)"
    assert lines[lines.index("New stacks (1):") + 1] == "  gco-new (2 resources)"
    # The gone stack's role and the new stack's resources are summarized, not listed.
    assert "OldRole12345678" not in report and "NewRole" not in report
    assert "Only additions" not in report
    assert lines[-4:] == [
        "",
        "If the change is intended, regenerate the snapshot and commit it with the change:",
        "    python scripts/update_cdk_logical_id_snapshot.py --config default-regions",
        "A stateful resource's logical ID must not change without a migration plan: "
        "see CDK Logical IDs in CONTRIBUTING.md.",
    ]


def test_diff_report_lists_at_most_three_possible_new_ids() -> None:
    expected = {"gco-a": {"Logs": "AWS::Logs::LogGroup"}}
    actual = {"gco-a": {f"Logs{index}": "AWS::Logs::LogGroup" for index in range(5)}}
    report = snapshot.diff_report("x", expected, actual)
    assert report is not None
    (hint,) = [line for line in report.splitlines() if "same type added" in line]
    assert hint == "      same type added: gco-a: Logs0, gco-a: Logs1, gco-a: Logs2"


def test_diff_report_for_additions_only_says_nothing_is_deleted() -> None:
    expected = {"gco-a": {"Role": "AWS::IAM::Role"}}
    actual = {
        "gco-a": {"Role": "AWS::IAM::Role", "Bucket": "AWS::S3::Bucket"},
        "gco-b": {"Topic": "AWS::SNS::Topic"},
    }
    report = snapshot.diff_report("x", expected, actual, advice=False)
    assert report is not None
    assert "removed or retyped" not in report
    assert "  [+] gco-a: Bucket (AWS::S3::Bucket)" in report
    assert "  gco-b (1 resource)" in report
    assert report.splitlines()[-1] == (
        "Only additions: a deploy would create resources and delete none."
    )
    assert snapshot.UPDATE_SCRIPT not in report


def test_diff_report_notices_a_stack_without_resources() -> None:
    """A stack added or dropped with no resources still differs."""
    report = snapshot.diff_report("x", {"gco-a": {}}, {"gco-b": {}}, advice=False)
    assert report is not None
    assert "Stacks no longer synthesized (1):\n  gco-a (0 resources)" in report
    assert "New stacks (1):\n  gco-b (0 resources)" in report


def test_diff_report_without_a_same_type_addition_gives_no_hint() -> None:
    report = snapshot.diff_report("x", {"gco-a": {"Key": "AWS::KMS::Key"}}, {"gco-a": {}})
    assert report is not None
    assert "  [-] gco-a: Key (AWS::KMS::Key)" in report
    assert "same type added" not in report


def test_assert_matches_snapshot_passes_on_equal_logical_ids() -> None:
    recorded = {"x": {"gco-a": {"Key": "AWS::KMS::Key"}}}
    snapshot.assert_matches_snapshot("x", {"gco-a": {"Key": "AWS::KMS::Key"}}, recorded)


def test_assert_matches_snapshot_fails_with_the_report() -> None:
    recorded = {"x": {"gco-a": {"Key": "AWS::KMS::Key"}}}
    with pytest.raises(pytest.fail.Exception) as failure:
        snapshot.assert_matches_snapshot("x", {"gco-a": {}}, recorded)
    assert "Stateful resources removed or retyped (1):" in str(failure.value)
    assert not failure.value.pytrace


def test_assert_matches_snapshot_fails_for_an_unrecorded_configuration() -> None:
    with pytest.raises(pytest.fail.Exception) as failure:
        snapshot.assert_matches_snapshot("new-config", {}, {})
    assert str(failure.value) == snapshot.missing_report("new-config")
    assert "scripts/update_cdk_logical_id_snapshot.py --config new-config" in str(failure.value)


_RECORDED = {
    "default-regions": {
        "gco-global": {"Table1": "AWS::DynamoDB::Table", "Role1": "AWS::IAM::Role"}
    },
    "fsx-enabled": {"gco-us-east-1": {"Fsx1": "AWS::FSx::FileSystem"}},
}


def test_unrecorded_stateful_resources_checks_the_union_of_recorded_configurations() -> None:
    actual = {
        "gco-global": {
            "Table1": "AWS::DynamoDB::Table",
            "Table2": "AWS::DynamoDB::Table",
            "Role2": "AWS::IAM::Role",
        },
        "gco-us-east-1": {"Fsx1": "AWS::FSx::FileSystem", "Fsx2": "AWS::FSx::FileSystem"},
        # Another Region's stack holds the same constructs under another name.
        "gco-us-west-2": {"Fsx3": "AWS::FSx::FileSystem"},
    }
    assert snapshot.unrecorded_stateful_resources(actual, _RECORDED) == [
        "  gco-global: Table2 (AWS::DynamoDB::Table)",
        "  gco-us-east-1: Fsx2 (AWS::FSx::FileSystem)",
    ]
    # A recorded logical ID with another type is not the same resource.
    retyped = {"gco-global": {"Role1": "AWS::S3::Bucket"}}
    assert snapshot.unrecorded_stateful_resources(retyped, _RECORDED) == [
        "  gco-global: Role1 (AWS::S3::Bucket)"
    ]


def test_assert_stateful_resources_recorded_names_the_configuration_to_record() -> None:
    covered = {"gco-us-east-1": {"Fsx1": "AWS::FSx::FileSystem", "Role": "AWS::IAM::Role"}}
    snapshot.assert_stateful_resources_recorded("fsx-tuned", covered, _RECORDED)

    with pytest.raises(pytest.fail.Exception) as failure:
        snapshot.assert_stateful_resources_recorded(
            "fsx-tuned", {"gco-us-east-1": {"Fsx9": "AWS::FSx::FileSystem"}}, _RECORDED
        )
    message = str(failure.value)
    assert message.splitlines()[1] == "  gco-us-east-1: Fsx9 (AWS::FSx::FileSystem)"
    assert "to SNAPSHOT_CONFIGS in tests/_cdk_logical_ids.py" in message
    assert message.endswith("python scripts/update_cdk_logical_id_snapshot.py --config fsx-tuned")
    assert not failure.value.pytrace


# ---------------------------------------------------------------------------
# scripts/update_cdk_logical_id_snapshot.py
# ---------------------------------------------------------------------------

_FAKE_IDS = {
    "first": {"gco-global": {"Table1": "AWS::DynamoDB::Table"}},
    "second": {"gco-global": {"Table1": "AWS::DynamoDB::Table", "Queue1": "AWS::SQS::Queue"}},
}


@pytest.fixture
def fake_script(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """The script against two stand-in configurations, a snapshot under
    ``tmp_path`` and a synthesis that records what it was asked for."""
    synthesized: list[dict[str, Any]] = []

    def synthesize(overrides: dict[str, Any]) -> snapshot.StackLogicalIds:
        synthesized.append(overrides)
        return json.loads(json.dumps(_FAKE_IDS[overrides["name"]]))

    path = tmp_path / "snapshots" / "cdk_logical_ids.json"
    monkeypatch.setattr(update_script, "SNAPSHOT_PATH", path)
    monkeypatch.setattr(update_script, "BASE_CONFIG", "first")
    monkeypatch.setattr(update_script, "SNAPSHOT_CONFIGS", ("first", "second"))
    monkeypatch.setattr(
        update_script,
        "CONFIGS",
        [("first", {"name": "first"}), ("unrelated", {}), ("second", {"name": "second"})],
    )
    monkeypatch.setattr(update_script, "synthesize_logical_ids", synthesize)
    monkeypatch.setenv("CDK_DEFAULT_ACCOUNT", "deploy-account")
    return SimpleNamespace(path=path, synthesized=synthesized)


def test_update_script_writes_every_configuration(
    fake_script: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    assert update_script.main([]) == 0

    assert snapshot.load_snapshot(fake_script.path) == _FAKE_IDS
    text = fake_script.path.read_text(encoding="utf-8")
    assert text == snapshot.render_snapshot(_FAKE_IDS, "first")
    assert json.loads(text)["base"]["configuration"] == "first"
    assert fake_script.synthesized == [{"name": "first"}, {"name": "second"}]
    out = capsys.readouterr().out
    assert "first: not recorded yet" in out and "second: not recorded yet" in out
    assert out.rstrip().endswith("tests/snapshots/cdk_logical_ids.json: written")
    # An exported deploy account would send the regional stack to EC2.
    assert "CDK_DEFAULT_ACCOUNT" not in update_script.os.environ

    assert update_script.main([]) == 0
    assert capsys.readouterr().out.rstrip().endswith(": unchanged")


def test_update_script_regenerates_only_the_named_configuration(
    fake_script: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_script.path.parent.mkdir(parents=True)
    fake_script.path.write_text(
        snapshot.render_snapshot(
            {
                "first": {"gco-global": {"Kept": "AWS::S3::Bucket"}},
                "second": {"gco-global": {"Table1": "AWS::DynamoDB::Table"}},
                "retired": {},
            },
            "first",
        ),
        encoding="utf-8",
    )

    assert update_script.main(["--config", "second", "--config", "second"]) == 0

    assert fake_script.synthesized == [{"name": "second"}]
    assert snapshot.load_snapshot(fake_script.path) == {
        "first": {"gco-global": {"Kept": "AWS::S3::Bucket"}},
        "second": _FAKE_IDS["second"],
    }
    out = capsys.readouterr().out
    assert "  [+] gco-global: Queue1 (AWS::SQS::Queue)" in out
    # The script is the update path, so it does not tell the reader to run itself.
    assert "--config second" not in out


def test_update_script_check_reports_a_stale_or_missing_snapshot(
    fake_script: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    assert update_script.main(["--check"]) == 1
    assert not fake_script.path.exists()
    assert "is out of date" in capsys.readouterr().err

    stale_first = {"gco-global": {}}
    fake_script.path.parent.mkdir(parents=True)
    fake_script.path.write_text(
        snapshot.render_snapshot({**_FAKE_IDS, "first": stale_first}, "first"), encoding="utf-8"
    )
    assert update_script.main(["--check", "--config", "second"]) == 0
    assert "is up to date" in capsys.readouterr().out
    assert update_script.main(["--check"]) == 1
    captured = capsys.readouterr()
    assert "  [+] gco-global: Table1 (AWS::DynamoDB::Table)" in captured.out
    assert "regenerate it with: python scripts/update_cdk_logical_id_snapshot.py" in captured.err
    assert snapshot.load_snapshot(fake_script.path)["first"] == stale_first


def test_update_script_records_the_base_with_the_first_other_configuration(
    fake_script: SimpleNamespace,
) -> None:
    """Every other configuration is stored as its difference from the base, so
    a first ``--config`` run records the base as well."""
    assert update_script.main(["--config", "second"]) == 0
    assert fake_script.synthesized == [{"name": "first"}, {"name": "second"}]
    assert snapshot.load_snapshot(fake_script.path) == _FAKE_IDS


def test_update_script_rejects_an_unknown_configuration(
    fake_script: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        update_script.main(["--config", "unrelated"])
    assert exit_info.value.code == 2
    assert "invalid choice: 'unrelated'" in capsys.readouterr().err
    assert fake_script.synthesized == []


def test_update_script_inserts_repo_root_when_it_is_missing_from_sys_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run as ``python scripts/update_cdk_logical_id_snapshot.py``, the script
    puts the repository root on ``sys.path`` itself, so ``tests.*`` imports."""
    repo_root = str(Path(__file__).resolve().parent.parent)
    monkeypatch.setattr(sys, "path", [entry for entry in sys.path if entry != repo_root])
    spec = importlib.util.spec_from_file_location(
        "update_cdk_logical_id_snapshot_reexec", update_script.__file__
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert sys.path[0] == repo_root
    assert sys.path.count(repo_root) == 1
    assert module.SNAPSHOT_CONFIGS is snapshot.SNAPSHOT_CONFIGS
