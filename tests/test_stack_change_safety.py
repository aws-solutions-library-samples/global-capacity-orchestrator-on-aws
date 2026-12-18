"""The change-set safety check behind `gco upgrade --in-place` (cli/stacks/change_safety.py).

Table tests of :func:`cli.stacks.change_safety.classify_change_set` on
hand-built ``DescribeChangeSet`` changes: which actions and replacements block
for stateful and other resource types (``Conditional`` and unknown values
block), custom resources, the properties named as the cause, a ``Conditional``
only through another resource's ``Ref`` or ARN that the change set keeps
(in place, through a chain, or unlisted) against the ways such a resource can
still change, nested stacks
with and without their own change sets, changes the check cannot read, the
summary and the JSON form, and that the production list of stateful types
holds every type the CDK logical-ID snapshot guards.
"""

from __future__ import annotations

import dataclasses
import json
import re
from typing import Any

import pytest

from cli.stacks import change_safety
from cli.stacks.change_safety import (
    STATEFUL_RESOURCE_TYPES,
    BlockingChange,
    ChangeSetVerdict,
    ReplacementCause,
    classify_change_set,
    is_stateful_type,
)


def _change(
    action: str | None,
    resource_type: str | None,
    *,
    replacement: str | None = None,
    logical_id: str = "Resource",
    details: Any = None,
    policy: str | None = None,
    physical_id: str | None = None,
    change_set_id: str | None = None,
) -> dict[str, Any]:
    """One ``Changes`` entry as ``DescribeChangeSet`` returns it."""
    resource: dict[str, Any] = {"LogicalResourceId": logical_id}
    optional = {
        "Action": action,
        "ResourceType": resource_type,
        "Replacement": replacement,
        "Details": details,
        "PolicyAction": policy,
        "PhysicalResourceId": physical_id,
        "ChangeSetId": change_set_id,
    }
    resource.update({key: value for key, value in optional.items() if value is not None})
    return {"Type": "Resource", "ResourceChange": resource}


def _detail(
    name: str | None = "Prop",
    requires: str | None = "Always",
    *,
    entity: str | None = None,
    path: str | None = None,
    attribute: str | None = "Properties",
) -> dict[str, Any]:
    target = {
        key: value
        for key, value in {
            "Name": name,
            "Path": path,
            "Attribute": attribute,
            "RequiresRecreation": requires,
        }.items()
        if value is not None
    }
    detail: dict[str, Any] = {"Target": target, "Evaluation": "Static"}
    if entity is not None:
        detail["CausingEntity"] = entity
        detail["ChangeSource"] = "ResourceAttribute"
    return detail


# ---------------------------------------------------------------------------
# The stateful types
# ---------------------------------------------------------------------------


def test_every_type_the_logical_id_snapshot_guards_is_stateful_here() -> None:
    """The snapshot guard (tests/_cdk_logical_ids.py) and this check cannot drift apart."""
    from tests._cdk_logical_ids import STATEFUL_TYPES

    assert STATEFUL_TYPES <= STATEFUL_RESOURCE_TYPES, sorted(
        STATEFUL_TYPES - STATEFUL_RESOURCE_TYPES
    )


def test_the_stateful_types_are_spelled_like_cloudformation_types() -> None:
    malformed = sorted(
        name
        for name in STATEFUL_RESOURCE_TYPES
        if not re.fullmatch(r"AWS::[A-Za-z0-9]+::[A-Za-z0-9]+", name)
    )
    assert malformed == []


@pytest.mark.parametrize(
    ("resource_type", "expected"),
    [
        ("AWS::S3::Bucket", True),
        ("AWS::EKS::Cluster", True),
        ("AWS::EC2::EIP", True),
        ("AWS::CloudFormation::CustomResource", True),
        ("Custom::S3AutoDeleteObjects", True),
        ("Custom::AWS", True),
        ("", True),
        ("AWS::Lambda::Function", False),
        ("AWS::IAM::Role", False),
        ("AWS::CloudFormation::Stack", False),
    ],
)
def test_is_stateful_type(resource_type: str, expected: bool) -> None:
    assert is_stateful_type(resource_type) is expected


# ---------------------------------------------------------------------------
# Single changes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(_change("Add", "AWS::S3::Bucket"), id="add-stateful"),
        pytest.param(_change("Import", "AWS::DynamoDB::Table"), id="import-stateful"),
        pytest.param(
            _change(
                "Modify",
                "AWS::EKS::Cluster",
                replacement="False",
                details=[_detail("Version", "Never")],
            ),
            id="in-place-modify-stateful",
        ),
        pytest.param(
            _change("Modify", "AWS::EFS::FileSystem", replacement="False"),
            id="in-place-modify-without-details",
        ),
        pytest.param(_change("Remove", "AWS::Lambda::Function"), id="remove-stateless"),
        pytest.param(
            _change("Modify", "AWS::IAM::Role", replacement="True"), id="replace-stateless"
        ),
        pytest.param(
            _change("Modify", "AWS::EC2::LaunchTemplate", replacement="Conditional"),
            id="conditional-stateless",
        ),
        pytest.param(_change("Dynamic", "AWS::SSM::Parameter"), id="dynamic-stateless"),
        pytest.param(_change(None, "AWS::Lambda::Permission"), id="no-action-stateless"),
        pytest.param(_change("Add", "Custom::AWS"), id="add-custom-resource"),
        pytest.param(
            _change("Modify", "AWS::CloudFormation::CustomResource", replacement="False"),
            id="in-place-custom-resource",
        ),
        pytest.param(_change("Add", None), id="add-without-a-type"),
    ],
)
def test_changes_that_leave_stateful_resources_alone_are_safe(change: dict[str, Any]) -> None:
    verdict = classify_change_set([change])
    assert verdict.safe is True
    assert verdict.blocking == ()
    assert verdict.changes == 1


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        pytest.param(
            _change("Remove", "AWS::S3::Bucket", policy="Delete"),
            "CloudFormation deletes it",
            id="remove",
        ),
        pytest.param(
            _change("Remove", "AWS::S3::Bucket"),
            "CloudFormation deletes it",
            id="remove-without-a-policy",
        ),
        pytest.param(
            _change("Remove", "AWS::KMS::Key", policy="Retain"),
            "CloudFormation drops it from the stack: the resource is kept, but the stack "
            "no longer manages it",
            id="remove-retained",
        ),
        pytest.param(
            _change("Remove", "AWS::RDS::DBCluster", policy="Snapshot"),
            "CloudFormation deletes it, after a final snapshot",
            id="remove-snapshot",
        ),
        pytest.param(
            _change("Modify", "AWS::EKS::Cluster", replacement="True", policy="ReplaceAndDelete"),
            "CloudFormation replaces it with a new resource and deletes the old one",
            id="replace",
        ),
        pytest.param(
            _change(
                "Modify", "AWS::EFS::FileSystem", replacement="True", policy="ReplaceAndRetain"
            ),
            "CloudFormation replaces it with a new resource and keeps the old one outside "
            "the stack",
            id="replace-retained",
        ),
        pytest.param(
            _change(
                "Modify", "AWS::RDS::DBInstance", replacement="True", policy="ReplaceAndSnapshot"
            ),
            "CloudFormation replaces it with a new resource and deletes the old one after a "
            "final snapshot",
            id="replace-snapshot",
        ),
        pytest.param(
            _change("Modify", "AWS::FSx::FileSystem", replacement="Conditional"),
            "CloudFormation replaces it if a value it learns only while the change set runs "
            "requires that, so a replacement cannot be ruled out",
            id="conditional",
        ),
        pytest.param(
            _change("Modify", "AWS::DynamoDB::Table"),
            "CloudFormation does not say whether it replaces it (Replacement not given)",
            id="modify-without-replacement",
        ),
        pytest.param(
            _change("Modify", "AWS::DynamoDB::Table", replacement="Maybe"),
            "CloudFormation does not say whether it replaces it (Replacement Maybe)",
            id="modify-with-an-unknown-replacement",
        ),
        pytest.param(
            _change(
                "Modify",
                "AWS::S3::Bucket",
                replacement="False",
                details=[_detail("BucketName", "Always")],
            ),
            "a changed property can recreate it, although CloudFormation reports no replacement",
            id="no-replacement-but-a-recreating-property",
        ),
        pytest.param(
            _change("Dynamic", "AWS::SQS::Queue"),
            "CloudFormation cannot tell what it does to this resource until the change set runs",
            id="dynamic",
        ),
        pytest.param(
            _change("SyncWithActual", "AWS::Logs::LogGroup"),
            "CloudFormation reports the action SyncWithActual, which this check cannot show "
            "to leave the resource in place",
            id="unknown-action",
        ),
        pytest.param(
            _change(None, "AWS::SecretsManager::Secret"),
            "CloudFormation reports the action none, which this check cannot show to leave "
            "the resource in place",
            id="no-action",
        ),
        pytest.param(
            _change("Remove", "Custom::S3AutoDeleteObjects"),
            "CloudFormation deletes it",
            id="remove-custom-resource",
        ),
        pytest.param(
            _change("Modify", "AWS::CloudFormation::CustomResource", replacement="True"),
            "CloudFormation replaces it with a new resource and deletes the old one",
            id="replace-custom-resource",
        ),
        pytest.param(
            _change("Remove", "AWS::GlobalAccelerator::Accelerator"),
            "CloudFormation deletes it",
            id="remove-identity",
        ),
        pytest.param(
            _change("Remove", None), "CloudFormation deletes it", id="remove-without-a-type"
        ),
    ],
)
def test_changes_that_can_delete_or_replace_a_stateful_resource_block(
    change: dict[str, Any], reason: str
) -> None:
    verdict = classify_change_set([change])
    assert verdict.safe is False
    (blocking,) = verdict.blocking
    assert blocking.reason == reason
    resource = change["ResourceChange"]
    assert blocking.logical_id == "Resource"
    assert blocking.resource_type == resource.get("ResourceType", "unknown")
    assert blocking.action == resource.get("Action", "unknown")
    assert blocking.replacement == resource.get("Replacement", "")
    assert blocking.policy_action == resource.get("PolicyAction", "")


def test_a_blocking_change_keeps_the_physical_id() -> None:
    verdict = classify_change_set(
        [_change("Remove", "AWS::S3::Bucket", logical_id="Shared", physical_id="gco-shared-abc")]
    )
    assert verdict.blocking[0].physical_id == "gco-shared-abc"
    assert verdict.blocking[0].logical_id == "Shared"


# ---------------------------------------------------------------------------
# The properties named as the cause
# ---------------------------------------------------------------------------


def test_the_causes_are_the_properties_that_can_recreate_the_resource() -> None:
    change = _change(
        "Modify",
        "AWS::EKS::Cluster",
        replacement="Conditional",
        details=[
            _detail("Version", "Never"),
            _detail("ResourcesVpcConfig", "Conditionally", entity="GCOVpcSubnet1.SubnetId"),
            _detail("Name", "Always"),
            _detail("Name", "Always"),
            _detail(None, "Always", path="/Properties/RoleArn"),
            _detail(None, "Always", attribute="Properties"),
            _detail(None, "Always", attribute=None),
            {"Target": "not a mapping"},
            "not a mapping",
            {"Evaluation": "Static"},
        ],
    )
    (blocking,) = classify_change_set([change]).blocking
    assert blocking.causes == (
        ReplacementCause("ResourcesVpcConfig", "Conditionally", "GCOVpcSubnet1.SubnetId"),
        ReplacementCause("Name", "Always"),
        ReplacementCause("/Properties/RoleArn", "Always"),
        ReplacementCause("Properties", "Always"),
        ReplacementCause("unnamed", "Always"),
    )
    assert blocking.describe() == (
        "Resource (AWS::EKS::Cluster): CloudFormation replaces it if a value it learns only "
        "while the change set runs requires that, so a replacement cannot be ruled out; "
        "caused by ResourcesVpcConfig (conditionally) via GCOVpcSubnet1.SubnetId, Name, "
        "/Properties/RoleArn, Properties, unnamed"
    )


@pytest.mark.parametrize("details", [None, "not a list", {"Target": {}}])
def test_details_that_are_not_a_list_name_no_cause(details: Any) -> None:
    change = _change("Modify", "AWS::S3::Bucket", replacement="True", details=details)
    (blocking,) = classify_change_set([change]).blocking
    assert blocking.causes == ()
    assert blocking.describe() == (
        "Resource (AWS::S3::Bucket): CloudFormation replaces it with a new resource and "
        "deletes the old one"
    )


# ---------------------------------------------------------------------------
# Changes the check cannot read
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        pytest.param("not a mapping", id="not-a-mapping"),
        pytest.param({"Type": "Resource"}, id="no-resource-change"),
        pytest.param({"Type": "Resource", "ResourceChange": "text"}, id="resource-not-a-mapping"),
        pytest.param(
            {"Type": "Hook", "ResourceChange": {"Action": "Add"}}, id="another-change-type"
        ),
    ],
)
def test_a_change_the_check_cannot_read_blocks(change: Any) -> None:
    verdict = classify_change_set([_change("Add", "AWS::S3::Bucket"), change])
    assert verdict.changes == 2
    (blocking,) = verdict.blocking
    assert blocking.logical_id == "unknown"
    assert blocking.resource_type == "unknown"
    assert blocking.reason == (
        "this change is not a resource change it can read, so it cannot be shown to leave "
        "stateful resources alone"
    )


def test_a_change_without_a_type_is_read_as_a_resource_change() -> None:
    change = _change("Remove", "AWS::S3::Bucket")
    del change["Type"]
    assert classify_change_set([change]).blocking[0].reason == "CloudFormation deletes it"


@pytest.mark.parametrize("changes", [None, "text", {"Changes": []}])
def test_changes_that_are_not_a_list_block(changes: Any) -> None:
    verdict = classify_change_set(changes)
    assert verdict.safe is False
    assert verdict.changes == 1
    assert verdict.blocking[0].reason == (
        "the change set's list of changes could not be read, so it cannot be shown to leave "
        "stateful resources alone"
    )


def test_a_change_without_a_logical_id_is_named_unnamed() -> None:
    change = _change("Remove", "AWS::S3::Bucket")
    del change["ResourceChange"]["LogicalResourceId"]
    assert classify_change_set([change]).blocking[0].logical_id == "unnamed"


# ---------------------------------------------------------------------------
# Conditional only through another resource's ID or ARN
# ---------------------------------------------------------------------------


def _reference(
    entity: str,
    *,
    name: str = "ServiceToken",
    source: str = "ResourceAttribute",
    evaluation: str = "Dynamic",
    requires: str = "Conditionally",
) -> dict[str, Any]:
    """A property CloudFormation re-evaluates from another resource while the change set runs."""
    return {
        "Target": {"Attribute": "Properties", "Name": name, "RequiresRecreation": requires},
        "Evaluation": evaluation,
        "ChangeSource": source,
        "CausingEntity": entity,
    }


_TAGS = {"Target": {"Attribute": "Tags", "RequiresRecreation": "Never"}, "Evaluation": "Static"}
_CODE = {
    "Target": {"Attribute": "Properties", "Name": "Code", "RequiresRecreation": "Never"},
    "Evaluation": "Static",
    "ChangeSource": "DirectModification",
}


def _provider(replacement: str = "False", *, details: Any = None) -> dict[str, Any]:
    """The provider function of a custom resource, modified in place by default (its tags)."""
    return _change(
        "Modify",
        "AWS::Lambda::Function",
        replacement=replacement,
        logical_id="Provider",
        details=[_TAGS] if details is None else details,
    )


def _custom(*details: dict[str, Any], logical_id: str = "AutoDelete") -> dict[str, Any]:
    return _change(
        "Modify",
        "Custom::S3AutoDeleteObjects",
        replacement="Conditional",
        logical_id=logical_id,
        details=list(details),
    )


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param([_provider(), _custom(_reference("Provider.Arn"))], id="provider-in-place"),
        pytest.param(
            [_custom(_reference("Provider.Arn")), _provider()], id="provider-listed-after"
        ),
        pytest.param(
            [_provider(), _custom(_reference("Provider", source="ResourceReference"))], id="ref"
        ),
        pytest.param([_custom(_reference("Unchanged.Arn"))], id="unchanged-resource"),
        pytest.param(
            [
                _change("Modify", "AWS::IAM::Role", replacement="False", logical_id="Role"),
                _provider("Conditional", details=[_reference("Role.Arn", name="Role")]),
                _custom(_reference("Provider.Arn")),
            ],
            id="through-a-chain",
        ),
        pytest.param(
            [
                _provider(),
                _change(
                    "Modify",
                    "AWS::S3::Bucket",
                    replacement="False",
                    logical_id="Bucket",
                    details=[_reference("Provider.Arn", name="NotificationConfiguration")],
                ),
            ],
            id="no-replacement-reported",
        ),
        pytest.param(
            [_provider(), _custom(_reference("Provider.Arn", requires="Always"))],
            id="always-recreating-but-dynamic",
        ),
        pytest.param(
            [
                _change(
                    "Modify",
                    "AWS::KMS::Key",
                    replacement="False",
                    logical_id="Key",
                    details=[_TAGS],
                ),
                _change(
                    "Modify",
                    "AWS::IAM::Role",
                    replacement="False",
                    logical_id="Role",
                    details=[_TAGS],
                ),
                _change(
                    "Modify",
                    "AWS::EKS::Cluster",
                    replacement="Conditional",
                    logical_id="Cluster",
                    details=[
                        _TAGS,
                        _reference("Key.Arn", name="EncryptionConfig", requires="Always"),
                        _reference("Role.Arn", name="RoleArn", requires="Always"),
                    ],
                ),
                _custom(
                    _reference("Provider.Arn"),
                    _reference("Cluster.OpenIdConnectIssuerUrl", name="Value"),
                    logical_id="OidcConditions",
                ),
                _provider(),
            ],
            id="cluster-tags-and-its-issuer",
        ),
        pytest.param(
            [
                _change(
                    "Modify",
                    "AWS::EC2::SecurityGroup",
                    replacement="False",
                    logical_id="Group",
                    details=[_TAGS],
                ),
                _change(
                    "Modify",
                    "AWS::FSx::FileSystem",
                    replacement="Conditional",
                    logical_id="Files",
                    details=[_TAGS, _reference("Group.GroupId", name="SecurityGroupIds")],
                ),
            ],
            id="any-attribute-of-a-tags-only-change",
        ),
        pytest.param(
            [
                _provider(),
                _custom(_reference("Provider.Arn"), logical_id="ReadParameter"),
                _custom(
                    _reference("Provider.Arn"),
                    _reference("ReadParameter.Parameter.Value", name="Charts"),
                    logical_id="Charts",
                ),
            ],
            id="an-attribute-of-a-custom-resource-that-is-not-run",
        ),
    ],
)
def test_a_conditional_only_through_ids_and_arns_that_stay_is_in_place(
    changes: list[dict[str, Any]],
) -> None:
    verdict = classify_change_set(changes)
    assert verdict.safe is True
    assert verdict.changes == len(changes)


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param(
            [_provider("True"), _custom(_reference("Provider.Arn"))], id="provider-replaced"
        ),
        pytest.param(
            [
                _change("Dynamic", "AWS::Lambda::Function", logical_id="Provider"),
                _custom(_reference("Provider.Arn")),
            ],
            id="provider-dynamic",
        ),
        pytest.param(
            [
                _provider("Conditional", details=[_detail("Code", "Conditionally")]),
                _custom(_reference("Provider.Arn")),
            ],
            id="provider-may-be-replaced",
        ),
        pytest.param(
            [_provider(details=[_TAGS, _CODE]), _custom(_reference("Provider.RoleId"))],
            id="other-attribute-of-a-changed-resource",
        ),
        pytest.param(
            [
                _change(
                    "Modify", "AWS::EC2::SecurityGroup", replacement="False", logical_id="Group"
                ),
                _custom(_reference("Group.GroupId")),
            ],
            id="other-attribute-of-a-change-without-details",
        ),
        pytest.param(
            [_provider(), _custom(_reference("Provider.Arn", evaluation="Static"))], id="static"
        ),
        pytest.param(
            [_provider(), _custom(_reference("Provider.Arn", source="DirectModification"))],
            id="direct-modification",
        ),
        pytest.param([_provider(), _custom(_reference(""))], id="no-entity"),
        pytest.param(
            [
                _provider(),
                _custom(_reference("Provider.Arn"), _detail("BucketName", "Conditionally")),
            ],
            id="another-cause",
        ),
        pytest.param([_provider(), _custom()], id="no-cause-given"),
    ],
)
def test_a_conditional_that_another_change_can_carry_out_blocks(
    changes: list[dict[str, Any]],
) -> None:
    verdict = classify_change_set(changes)
    assert [change.logical_id for change in verdict.blocking] == ["AutoDelete"]
    assert verdict.blocking[0].replacement == "Conditional"


def _convergence_trigger(
    action: str = "Modify",
    replacement: str = "Conditional",
    *,
    logical_id: str = "HelmInstallCharts",
    resource_type: str = "AWS::CloudFormation::CustomResource",
) -> dict[str, Any]:
    return _change(
        action,
        resource_type,
        replacement=replacement,
        logical_id=logical_id,
        details=[_detail("DeploymentTimestamp", "Conditionally"), _reference("Provider.Arn")],
    )


def test_the_convergence_trigger_updated_on_every_deploy_is_in_place() -> None:
    assert classify_change_set([_provider(), _convergence_trigger()]).safe is True
    assert classify_change_set([_convergence_trigger(replacement="False")]).safe is True


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(_convergence_trigger("Remove"), id="removed"),
        pytest.param(_convergence_trigger(replacement="True"), id="replaced"),
        pytest.param(_convergence_trigger(logical_id="OtherCharts"), id="another-custom-resource"),
        pytest.param(_convergence_trigger(resource_type="Custom::Helm"), id="another-type"),
    ],
)
def test_only_the_convergence_trigger_updated_in_place_is_exempt(change: dict[str, Any]) -> None:
    assert classify_change_set([_provider(), change]).safe is False


def test_the_in_place_custom_resources_are_what_the_regional_stack_creates() -> None:
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "gco/stacks/regional/manifests.py").read_text()
    for logical_id in change_safety.IN_PLACE_CUSTOM_RESOURCES:
        assert f'"{logical_id}"' in source


def test_resources_that_refer_to_each_other_keep_nothing() -> None:
    changes = [
        _custom(_reference("Second.Arn"), logical_id="First"),
        _custom(_reference("First.Arn"), logical_id="Second"),
    ]
    verdict = classify_change_set(changes)
    assert [change.logical_id for change in verdict.blocking] == ["First", "Second"]


def test_a_nested_stack_conditional_through_an_arn_is_judged_through_its_change_set() -> None:
    stack = _change(
        "Modify",
        "AWS::CloudFormation::Stack",
        replacement="Conditional",
        logical_id="Storage",
        change_set_id=_NESTED_ID,
        details=[_reference("Provider.Arn", name="Parameters")],
    )
    nested = {_NESTED_ID: [_change("Remove", "AWS::EFS::FileSystem", logical_id="Files")]}
    verdict = classify_change_set([_provider(), stack], nested=nested)
    assert [change.logical_id for change in verdict.blocking] == ["Storage/Files"]


# ---------------------------------------------------------------------------
# Nested stacks
# ---------------------------------------------------------------------------

_NESTED_ID = "arn:aws:cloudformation:us-east-1:123456789012:changeSet/nested/1"
_INNER_ID = "arn:aws:cloudformation:us-east-1:123456789012:changeSet/inner/2"


def _nested_stack(
    action: str = "Modify", replacement: str | None = "False", change_set_id: str | None = None
) -> dict[str, Any]:
    return _change(
        action,
        "AWS::CloudFormation::Stack",
        replacement=replacement,
        logical_id="Storage",
        change_set_id=change_set_id,
    )


@pytest.mark.parametrize(
    "stack",
    [
        pytest.param(_nested_stack(), id="modified"),
        pytest.param(_nested_stack("Add", None), id="added"),
        pytest.param(_nested_stack(change_set_id=_NESTED_ID), id="nested-change-set-not-given"),
    ],
)
def test_a_nested_stack_without_its_change_set_blocks(stack: dict[str, Any]) -> None:
    verdict = classify_change_set([stack])
    (blocking,) = verdict.blocking
    assert blocking.logical_id == "Storage"
    assert blocking.resource_type == "AWS::CloudFormation::Stack"
    assert blocking.reason == (
        "a nested stack's resource changes are not in its parent's change set, so they "
        "cannot be judged from it"
    )


@pytest.mark.parametrize(
    ("stack", "reason"),
    [
        pytest.param(
            _nested_stack("Remove", None, _NESTED_ID),
            "CloudFormation deletes this nested stack, and every resource in it",
            id="removed",
        ),
        pytest.param(
            _nested_stack("Modify", "True", _NESTED_ID),
            "CloudFormation can replace this nested stack, deleting every resource in it",
            id="replaced",
        ),
        pytest.param(
            _nested_stack("Modify", "Conditional", _NESTED_ID),
            "CloudFormation can replace this nested stack, deleting every resource in it",
            id="conditionally-replaced",
        ),
    ],
)
def test_a_nested_stack_that_can_be_deleted_blocks_whatever_its_change_set_says(
    stack: dict[str, Any], reason: str
) -> None:
    verdict = classify_change_set([stack], nested={_NESTED_ID: []})
    assert [change.reason for change in verdict.blocking] == [reason]


def test_a_nested_change_set_is_judged_with_its_parents_path() -> None:
    nested = {
        _NESTED_ID: [
            _change("Modify", "AWS::Lambda::Function", replacement="True", logical_id="Fn"),
            _nested_stack(change_set_id=_INNER_ID),
        ],
        _INNER_ID: [_change("Remove", "AWS::EFS::FileSystem", logical_id="Files")],
    }
    verdict = classify_change_set([_nested_stack(change_set_id=_NESTED_ID)], nested=nested)
    assert verdict.changes == 4
    (blocking,) = verdict.blocking
    assert blocking.logical_id == "Storage/Storage/Files"
    assert blocking.reason == "CloudFormation deletes it"


def test_a_nested_change_set_with_safe_changes_is_safe() -> None:
    nested = {_NESTED_ID: [_change("Add", "AWS::S3::Bucket", logical_id="Bucket")]}
    verdict = classify_change_set([_nested_stack("Add", None, _NESTED_ID)], nested=nested)
    assert verdict.safe is True
    assert verdict.changes == 2


def test_a_nested_change_set_that_refers_back_to_itself_blocks() -> None:
    nested = {_NESTED_ID: [_nested_stack(change_set_id=_NESTED_ID)]}
    verdict = classify_change_set([_nested_stack(change_set_id=_NESTED_ID)], nested=nested)
    (blocking,) = verdict.blocking
    assert blocking.logical_id == "Storage/Storage"
    assert (
        blocking.reason == "its nested change set refers back to one that is already being judged"
    )


def test_an_unreadable_nested_change_set_blocks_under_the_nested_stacks_name() -> None:
    verdict = classify_change_set(
        [_nested_stack(change_set_id=_NESTED_ID)], nested={_NESTED_ID: None}
    )
    (blocking,) = verdict.blocking
    assert blocking.logical_id == "Storage"
    assert blocking.reason.startswith("the change set's list of changes could not be read")


# ---------------------------------------------------------------------------
# The verdict
# ---------------------------------------------------------------------------


def test_no_changes_is_safe() -> None:
    verdict = classify_change_set([])
    assert verdict.safe is True
    assert verdict.summary == "No resource changes."
    assert verdict.to_dict() == {
        "safe": True,
        "summary": "No resource changes.",
        "changes": 0,
        "blocking": [],
    }


@pytest.mark.parametrize(
    ("count", "summary"),
    [
        (1, "1 resource change; none deletes or replaces a stateful resource."),
        (3, "3 resource changes; none deletes or replaces a stateful resource."),
    ],
)
def test_a_safe_summary_counts_the_changes(count: int, summary: str) -> None:
    changes = [_change("Add", "AWS::S3::Bucket", logical_id=f"B{n}") for n in range(count)]
    assert classify_change_set(changes).summary == summary


def test_an_unsafe_summary_names_the_first_blocking_resources() -> None:
    changes = [_change("Remove", "AWS::S3::Bucket", logical_id=f"B{n}") for n in range(7)]
    changes.append(_change("Add", "AWS::Lambda::Function"))
    verdict = classify_change_set(changes)
    assert verdict.summary == (
        "7 of 8 resource changes can delete or replace a stateful resource: "
        "B0 (AWS::S3::Bucket), B1 (AWS::S3::Bucket), B2 (AWS::S3::Bucket), "
        "B3 (AWS::S3::Bucket), B4 (AWS::S3::Bucket), 2 more."
    )


def test_an_unsafe_summary_with_few_blocking_resources_names_them_all() -> None:
    verdict = classify_change_set([_change("Remove", "AWS::SQS::Queue", logical_id="Q")])
    assert verdict.summary == (
        "1 of 1 resource change can delete or replace a stateful resource: Q (AWS::SQS::Queue)."
    )


def test_the_verdict_is_json_serializable() -> None:
    change = _change(
        "Modify",
        "AWS::EKS::Cluster",
        replacement="True",
        logical_id="Cluster",
        physical_id="gco-us-east-1",
        policy="ReplaceAndDelete",
        details=[_detail("Name", "Always", entity="ClusterName")],
    )
    document = json.loads(json.dumps(classify_change_set([change]).to_dict()))
    assert document["safe"] is False
    assert document["changes"] == 1
    assert document["blocking"] == [
        {
            "logical_id": "Cluster",
            "resource_type": "AWS::EKS::Cluster",
            "action": "Modify",
            "replacement": "True",
            "reason": "CloudFormation replaces it with a new resource and deletes the old one",
            "physical_id": "gco-us-east-1",
            "policy_action": "ReplaceAndDelete",
            "causes": [
                {
                    "property": "Name",
                    "requires_recreation": "Always",
                    "causing_entity": "ClusterName",
                }
            ],
        }
    ]


def test_the_verdict_types_are_plain_frozen_dataclasses() -> None:
    verdict = ChangeSetVerdict(changes=2, blocking=(BlockingChange("A", "T", "Remove", "", "r"),))
    assert verdict.safe is False
    with pytest.raises(dataclasses.FrozenInstanceError):
        verdict.changes = 3  # type: ignore[misc]
    assert change_safety.NESTED_STACK_TYPE == "AWS::CloudFormation::Stack"
