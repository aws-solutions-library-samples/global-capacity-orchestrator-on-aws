"""One stack's in-place update through a change set (cli/stacks/in_place.py).

`StackManager`'s in-place methods with CDK, boto3 and the deploy helpers
faked: the stack-status read, the deterministic change-set name, preparing a
change set (the deploy checks a real run makes and a preview skips, the exact
`cdk deploy --exclusively --method prepare-change-set` command, the earlier
run's same-name change set deleted first, CDK failures and timeouts, a ready
change set CDK did not finish, cancellation, a new stack's change set that
shows up late or never),
describing it (missing change sets, every page, nested stacks' change sets),
executing it (the wait that does not trust a stack that reads settled before
its change set does, the lifecycle policies after success, the failure
diagnostics), deleting it, and the deploy-all order the upgrade follows, which
must match what `deploy_orchestrated` deploys.
"""

from __future__ import annotations

import subprocess
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

from cli.stacks import StackManager, get_deploy_all_order, in_place
from cli.stacks.in_place import PreparedChangeSet
from tests._aws import client_error

_STACK_ID = "arn:aws:cloudformation:us-east-1:123456789012:stack/gco-us-east-1/1"
_CHANGE_SET_ID = "arn:aws:cloudformation:us-east-1:123456789012:changeSet/gco-in-place/1"
_NESTED_ID = "arn:aws:cloudformation:us-east-1:123456789012:changeSet/nested/2"
_INNER_ID = "arn:aws:cloudformation:us-east-1:123456789012:changeSet/inner/3"
_EMPTY_REASON = (
    "The submitted information didn't contain changes. Submit different information to "
    "create a change set."
)


def _manager() -> StackManager:
    config = MagicMock()
    config.project_name = "gco"
    return StackManager(config)


def _prepared(**overrides: Any) -> PreparedChangeSet:
    values: dict[str, Any] = {
        "stack_name": "gco-us-east-1",
        "region": "us-east-1",
        "change_set_name": "gco-in-place-v9-12-0-abc",
        "change_set_id": _CHANGE_SET_ID,
        "stack_id": _STACK_ID,
        "status": "CREATE_COMPLETE",
        "execution_status": "AVAILABLE",
    }
    values.update(overrides)
    return PreparedChangeSet(**values)


def _described(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "ChangeSetId": _CHANGE_SET_ID,
        "ChangeSetName": "gco-in-place-v9-12-0-abc",
        "StackId": _STACK_ID,
        "Status": "CREATE_COMPLETE",
        "ExecutionStatus": "AVAILABLE",
        "Changes": [{"Type": "Resource", "ResourceChange": {"Action": "Add"}}],
    }
    document.update(overrides)
    return document


def _stack_change(change_set_id: str | None, resource_type: str = "AWS::CloudFormation::Stack"):
    resource: dict[str, Any] = {"Action": "Modify", "ResourceType": resource_type}
    if change_set_id is not None:
        resource["ChangeSetId"] = change_set_id
    return {"Type": "Resource", "ResourceChange": resource}


# ---------------------------------------------------------------------------
# The prepared change set
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "empty", "failure"),
    [
        pytest.param({"change_set_id": ""}, True, None, id="no-change-set"),
        pytest.param(
            {"status": "FAILED", "status_reason": _EMPTY_REASON}, True, None, id="empty-reason"
        ),
        pytest.param(
            {"status": "FAILED", "status_reason": "No updates are to be performed."},
            True,
            None,
            id="no-updates-reason",
        ),
        pytest.param({}, False, None, id="executable"),
        pytest.param(
            {"status": "FAILED", "status_reason": "No export named  X  found"},
            False,
            "CloudFormation could not prepare the change set: it is FAILED/AVAILABLE "
            "(No export named X found)",
            id="failed-with-a-reason",
        ),
        pytest.param(
            {"status": "", "execution_status": ""},
            False,
            "CloudFormation could not prepare the change set: it is unknown/unknown",
            id="no-status",
        ),
        pytest.param(
            {"execution_status": "EXECUTE_COMPLETE"},
            False,
            "CloudFormation could not prepare the change set: it is "
            "CREATE_COMPLETE/EXECUTE_COMPLETE",
            id="already-executed",
        ),
        pytest.param({"status": "DELETE_COMPLETE"}, True, None, id="deleted"),
        pytest.param({"status": "DELETE_IN_PROGRESS"}, True, None, id="being-deleted"),
        pytest.param(
            {"prepared_by_cdk": False},
            False,
            "CDK stopped before it finished preparing the change set (it is "
            "CREATE_COMPLETE/AVAILABLE)",
            id="ready-but-cdk-did-not-finish",
        ),
    ],
)
def test_a_prepared_change_set_says_whether_it_is_empty_or_cannot_run(
    overrides: dict[str, Any], empty: bool, failure: str | None
) -> None:
    prepared = _prepared(**overrides)
    assert prepared.empty is empty
    assert prepared.failure == failure


# ---------------------------------------------------------------------------
# The stack's status and the change-set name
# ---------------------------------------------------------------------------


def test_the_stack_status_is_read_in_its_deploy_region() -> None:
    manager = _manager()
    with (
        patch.object(manager, "_get_deploy_region", return_value="us-east-1"),
        patch.object(
            manager, "get_stack_status", return_value=SimpleNamespace(status="UPDATE_COMPLETE")
        ) as read,
    ):
        assert manager.in_place_stack_status("gco-us-east-1") == "UPDATE_COMPLETE"
    read.assert_called_once_with("gco-us-east-1", "us-east-1")


def test_an_absent_stack_has_no_status() -> None:
    manager = _manager()
    with (
        patch.object(manager, "_get_deploy_region", return_value="us-east-1"),
        patch.object(manager, "get_stack_status", return_value=None),
    ):
        assert manager.in_place_stack_status("gco-us-east-1") is None


def test_a_stack_without_a_region_raises() -> None:
    manager = _manager()
    with (
        patch.object(manager, "_get_deploy_region", return_value=None),
        pytest.raises(RuntimeError, match="Could not resolve deploy Region for gco-x"),
    ):
        manager.in_place_stack_status("gco-x")


def test_the_change_set_name_is_deterministic_and_valid() -> None:
    manager = _manager()
    name = manager.in_place_change_set_name("gco-us-east-1", "in-place-v9.12.0")
    assert name == manager.in_place_change_set_name("gco-us-east-1", "in-place-v9.12.0")
    assert name != manager.in_place_change_set_name("gco-us-west-2", "in-place-v9.12.0")
    assert name.startswith("gco-in-place-v9-12-0-")
    assert len(name) <= 128 and name.replace("-", "").isalnum()


# ---------------------------------------------------------------------------
# Preparing a change set
# ---------------------------------------------------------------------------


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A manager whose deploy checks, CDK run and CloudFormation client are all faked."""
    monkeypatch.delenv("CDK_DOCKER", raising=False)
    monkeypatch.delenv("GCO_CDK_DEPLOY_TIMEOUT_SECONDS", raising=False)
    manager = _manager()
    order: list[str] = []
    fakes: dict[str, MagicMock] = {}

    def fake(name: str, **kwargs: Any) -> MagicMock:
        mock = MagicMock(**kwargs)
        mock.side_effect = kwargs.pop("side_effect", None) or (
            lambda *args, _name=name, _mock=mock, **kw: order.append(_name) or _mock.return_value
        )
        fakes[name] = mock
        monkeypatch.setattr(manager, name, mock)
        return mock

    fake("ensure_asset_sources_readable")
    fake("_ecr_replication_deploy_preflight", return_value=None)
    fake("api_tls_targets", return_value=["targets"])
    fake("check_api_tls_policies")
    fake("_sync_lambda_sources")
    fake("_ensure_lambda_build")
    fake("_get_deploy_region", return_value="us-east-1")
    fake("ensure_bootstrapped", return_value=True)
    fake("_mirror_images_if_enabled")
    fake("_run_cdk", return_value=subprocess.CompletedProcess(["cdk"], 0))
    runtime = MagicMock(return_value="docker")
    monkeypatch.setattr("cli.stacks.deploy._detect_container_runtime", runtime)
    cfn = MagicMock()
    cfn.describe_change_set.return_value = _described()
    client = MagicMock(return_value=cfn)
    monkeypatch.setattr("boto3.client", client)
    monkeypatch.setattr(
        in_place, "time", SimpleNamespace(monotonic=time.monotonic, sleep=MagicMock())
    )
    return SimpleNamespace(
        manager=manager, fakes=fakes, order=order, cfn=cfn, client=client, runtime=runtime
    )


def _prepare(harness: Any, stack: str = "gco-us-east-1", **kwargs: Any) -> PreparedChangeSet:
    return harness.manager.prepare_in_place_change_set(
        stack, change_set_name="gco-in-place-v9-12-0-abc", **kwargs
    )


def test_a_real_run_makes_the_deploy_checks_then_has_cdk_prepare_the_change_set(
    harness: Any,
) -> None:
    prepared = _prepare(harness, "gco-global")

    assert harness.order == [
        "ensure_asset_sources_readable",
        "_ecr_replication_deploy_preflight",
        "api_tls_targets",
        "check_api_tls_policies",
        "_sync_lambda_sources",
        "_ensure_lambda_build",
        "_get_deploy_region",
        "ensure_bootstrapped",
        "_mirror_images_if_enabled",
        "_run_cdk",
    ]
    fakes = harness.fakes
    fakes["api_tls_targets"].assert_called_once_with(
        "gco-global", all_stacks=False, exclusively=True
    )
    fakes["check_api_tls_policies"].assert_called_once_with(["targets"])
    fakes["ensure_bootstrapped"].assert_called_once_with("us-east-1")
    fakes["_mirror_images_if_enabled"].assert_called_once_with(
        stack_name="gco-global", all_stacks=False
    )
    command = fakes["_run_cdk"].call_args.args[0]
    assert command == [
        "deploy",
        "gco-global",
        "--exclusively",
        "--require-approval",
        "never",
        "--progress",
        "events",
        "--method",
        "prepare-change-set",
        "--change-set-name",
        "gco-in-place-v9-12-0-abc",
    ]
    assert fakes["_run_cdk"].call_args.kwargs == {
        "env": {"CDK_DOCKER": "docker"},
        "timeout": 3600.0,
        "prepare_assets": False,
    }
    harness.client.assert_called_once_with("cloudformation", region_name="us-east-1")
    harness.cfn.describe_change_set.assert_called_once_with(
        ChangeSetName="gco-in-place-v9-12-0-abc", StackName="gco-global"
    )
    assert prepared.change_set_id == _CHANGE_SET_ID
    assert prepared.stack_id == _STACK_ID
    assert (prepared.status, prepared.execution_status) == ("CREATE_COMPLETE", "AVAILABLE")
    assert prepared.region == "us-east-1"
    assert prepared.changes == _described()["Changes"]
    assert prepared.failure is None and prepared.empty is False


def test_only_the_global_stack_meets_the_ecr_replication_fence(harness: Any) -> None:
    _prepare(harness, "gco-us-east-1")
    harness.fakes["_ecr_replication_deploy_preflight"].assert_not_called()
    harness.fakes["check_api_tls_policies"].assert_called_once()


def test_a_replication_refusal_stops_the_global_stack_before_cdk(harness: Any) -> None:
    from cli.ecr_replication import ReplicationConflictError

    harness.fakes["_ecr_replication_deploy_preflight"].side_effect = None
    harness.fakes["_ecr_replication_deploy_preflight"].return_value = "a rule GCO did not create"
    with pytest.raises(ReplicationConflictError, match="a rule GCO did not create"):
        _prepare(harness, "gco-global")
    harness.fakes["_run_cdk"].assert_not_called()


def test_a_preview_skips_what_changes_something_outside_the_change_set(harness: Any) -> None:
    _prepare(harness, "gco-global", preview=True)
    assert harness.order == [
        "ensure_asset_sources_readable",
        "_sync_lambda_sources",
        "_ensure_lambda_build",
        "_get_deploy_region",
        "_run_cdk",
    ]


def test_cdk_docker_and_the_deploy_timeout_come_from_the_environment(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CDK_DOCKER", "finch")
    monkeypatch.setenv("GCO_CDK_DEPLOY_TIMEOUT_SECONDS", "120")
    _prepare(harness)
    kwargs = harness.fakes["_run_cdk"].call_args.kwargs
    assert kwargs["env"] is None and kwargs["timeout"] == 120.0


def test_a_stack_without_a_region_stops_before_cdk(harness: Any) -> None:
    harness.fakes["_get_deploy_region"].side_effect = None
    harness.fakes["_get_deploy_region"].return_value = None
    with pytest.raises(RuntimeError, match="Could not resolve deploy Region for gco-us-east-1"):
        _prepare(harness)
    harness.fakes["_run_cdk"].assert_not_called()


def test_a_region_that_cannot_be_bootstrapped_stops_before_cdk(harness: Any) -> None:
    harness.fakes["ensure_bootstrapped"].side_effect = None
    harness.fakes["ensure_bootstrapped"].return_value = False
    with pytest.raises(RuntimeError, match="Region us-east-1 could not be bootstrapped"):
        _prepare(harness)
    harness.fakes["_run_cdk"].assert_not_called()


def test_no_container_runtime_stops_before_cdk(harness: Any) -> None:
    harness.runtime.return_value = None
    with pytest.raises(RuntimeError, match="container runtime"):
        _prepare(harness)
    harness.fakes["_run_cdk"].assert_not_called()


@pytest.mark.parametrize(
    "cdk",
    [
        pytest.param({"return_value": subprocess.CompletedProcess(["cdk"], 1)}, id="exit-1"),
        pytest.param({"side_effect": subprocess.TimeoutExpired(["cdk"], 1)}, id="timeout"),
    ],
)
def test_a_cdk_failure_with_no_change_set_raises(harness: Any, cdk: dict[str, Any]) -> None:
    harness.fakes["_run_cdk"].side_effect = cdk.get("side_effect")
    harness.fakes["_run_cdk"].return_value = cdk.get("return_value")
    harness.cfn.describe_change_set.side_effect = client_error(
        "ChangeSetNotFound", operation="DescribeChangeSet"
    )
    with pytest.raises(RuntimeError, match="CDK could not prepare a change set for gco-us-east-1"):
        _prepare(harness)


def test_a_cdk_failure_that_left_a_failed_change_set_returns_it(harness: Any) -> None:
    harness.fakes["_run_cdk"].side_effect = None
    harness.fakes["_run_cdk"].return_value = subprocess.CompletedProcess(["cdk"], 1)
    harness.cfn.describe_change_set.return_value = _described(
        Status="FAILED", StatusReason="Template error", ExecutionStatus="UNAVAILABLE"
    )
    prepared = _prepare(harness)
    assert prepared.failure == (
        "CloudFormation could not prepare the change set: it is FAILED/UNAVAILABLE (Template error)"
    )


def test_a_cancelled_run_raises_after_cdk_returns(harness: Any) -> None:
    harness.fakes["_run_cdk"].side_effect = lambda *a, **k: (
        harness.manager._cdk_cancel_event.set() or subprocess.CompletedProcess(["cdk"], 0)
    )
    with pytest.raises(RuntimeError, match="Cancelled while preparing the change set"):
        _prepare(harness)
    harness.cfn.describe_change_set.assert_not_called()


def test_nothing_to_change_for_an_existing_stack_is_an_empty_change_set(harness: Any) -> None:
    harness.cfn.describe_change_set.side_effect = client_error(
        "ChangeSetNotFound", operation="DescribeChangeSet"
    )
    prepared = _prepare(harness)
    assert prepared.empty is True and prepared.change_set_id == ""
    assert harness.cfn.describe_change_set.call_count == 1
    in_place.time.sleep.assert_not_called()


def test_a_new_stacks_change_set_is_read_again_until_it_shows(harness: Any) -> None:
    missing = client_error("ValidationError", message="Stack [gco-us-east-1] does not exist")
    harness.cfn.describe_change_set.side_effect = [missing, missing, _described()]
    prepared = _prepare(harness, creates_stack=True)
    assert prepared.change_set_id == _CHANGE_SET_ID
    assert harness.cfn.describe_change_set.call_count == 3
    assert in_place.time.sleep.call_args_list == [call(2.0), call(2.0)]


def test_a_new_stacks_change_set_that_never_shows_raises(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(in_place, "_CREATE_VISIBILITY_ATTEMPTS", 2)
    harness.cfn.describe_change_set.side_effect = client_error(
        "ChangeSetNotFound", operation="DescribeChangeSet"
    )
    with pytest.raises(RuntimeError, match="CloudFormation does not show gco-in-place"):
        _prepare(harness, creates_stack=True)
    assert harness.cfn.describe_change_set.call_count == 3


def test_a_new_stacks_change_set_that_shows_at_once_is_not_read_again(harness: Any) -> None:
    _prepare(harness, creates_stack=True)
    assert harness.cfn.describe_change_set.call_count == 1
    in_place.time.sleep.assert_not_called()


# ---------------------------------------------------------------------------
# Describing a change set
# ---------------------------------------------------------------------------


def _describe(cfn: Any) -> PreparedChangeSet:
    return _manager()._describe_in_place_change_set(
        cfn, "gco-us-east-1", "us-east-1", "gco-in-place-v9-12-0-abc"
    )


def test_an_error_other_than_a_missing_change_set_propagates() -> None:
    cfn = MagicMock()
    cfn.describe_change_set.side_effect = client_error("AccessDenied", operation="Describe")
    with pytest.raises(Exception, match="AccessDenied"):
        _describe(cfn)


def test_every_page_of_changes_is_read() -> None:
    cfn = MagicMock()
    first = _described(Changes=[{"n": 1}], NextToken="page-2")
    cfn.describe_change_set.side_effect = [
        first,
        {"Changes": [{"n": 2}], "NextToken": "page-3"},
        {"NextToken": None},
    ]
    prepared = _describe(cfn)
    assert prepared.changes == [{"n": 1}, {"n": 2}]
    assert cfn.describe_change_set.call_args_list[1:] == [
        call(ChangeSetName=_CHANGE_SET_ID, NextToken="page-2"),
        call(ChangeSetName=_CHANGE_SET_ID, NextToken="page-3"),
    ]


def test_a_described_change_set_without_changes_has_none() -> None:
    cfn = MagicMock()
    cfn.describe_change_set.return_value = {"ChangeSetId": _CHANGE_SET_ID}
    prepared = _describe(cfn)
    assert prepared.changes == [] and prepared.nested == {}
    assert prepared.status == prepared.execution_status == prepared.stack_id == ""


def test_nested_stacks_change_sets_are_described_once_each() -> None:
    cfn = MagicMock()
    top = [
        _stack_change(_NESTED_ID),
        _stack_change(_NESTED_ID),
        _stack_change(None),
        _stack_change(_INNER_ID, resource_type="AWS::Lambda::Function"),
        {"Type": "Resource", "ResourceChange": "not a mapping"},
        "not a mapping",
    ]
    by_id = {
        _NESTED_ID: {"Changes": [_stack_change(_INNER_ID)], "NextToken": "more"},
        _INNER_ID: {"Changes": [{"inner": True}, _stack_change(_NESTED_ID)]},
    }

    def describe(**kwargs: Any) -> dict[str, Any]:
        if kwargs.get("NextToken") == "more":
            return {"Changes": [{"nested-page": 2}]}
        if "StackName" in kwargs:
            return _described(Changes=top)
        return by_id[kwargs["ChangeSetName"]]

    cfn.describe_change_set.side_effect = describe
    prepared = _describe(cfn)
    assert prepared.nested == {
        _NESTED_ID: [_stack_change(_INNER_ID), {"nested-page": 2}],
        _INNER_ID: [{"inner": True}, _stack_change(_NESTED_ID)],
    }
    described = [
        kwargs.get("ChangeSetName") for _, kwargs in cfn.describe_change_set.call_args_list
    ]
    assert described.count(_INNER_ID) == 1


# ---------------------------------------------------------------------------
# Executing, waiting, and deleting a change set
# ---------------------------------------------------------------------------


@pytest.fixture
def executing(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.delenv("GCO_CDK_DEPLOY_TIMEOUT_SECONDS", raising=False)
    manager = _manager()
    cfn = MagicMock()
    cfn.describe_change_set.return_value = {"ExecutionStatus": "EXECUTE_COMPLETE"}
    monkeypatch.setattr("boto3.client", MagicMock(return_value=cfn))
    settle = MagicMock(return_value="UPDATE_COMPLETE")
    monkeypatch.setattr(manager, "_wait_for_stack_settle", settle)
    lifecycle = MagicMock()
    monkeypatch.setattr(manager, "_put_missing_lifecycle_policies", lifecycle)
    diagnose = MagicMock()
    monkeypatch.setattr(manager, "_diagnose_deploy_failure", diagnose)
    sleep = MagicMock()
    monkeypatch.setattr(in_place, "time", SimpleNamespace(monotonic=time.monotonic, sleep=sleep))
    return SimpleNamespace(
        manager=manager, cfn=cfn, settle=settle, lifecycle=lifecycle, diagnose=diagnose, sleep=sleep
    )


def test_an_executed_change_set_that_completes_gets_the_lifecycle_policies(executing: Any) -> None:
    assert executing.manager.execute_in_place_change_set(_prepared()) == "UPDATE_COMPLETE"
    executing.cfn.execute_change_set.assert_called_once_with(ChangeSetName=_CHANGE_SET_ID)
    kwargs = executing.settle.call_args.kwargs
    assert kwargs["stack_identifier"] == _STACK_ID and 0 < kwargs["timeout"] <= 3600
    executing.lifecycle.assert_called_once_with("gco-us-east-1", False)
    executing.diagnose.assert_not_called()


@pytest.mark.parametrize("settled", ["UPDATE_ROLLBACK_COMPLETE", None])
def test_an_executed_change_set_that_fails_is_diagnosed(executing: Any, settled: Any) -> None:
    executing.settle.return_value = settled
    assert executing.manager.execute_in_place_change_set(_prepared(stack_id="")) == settled
    assert executing.settle.call_args.kwargs["stack_identifier"] is None
    executing.diagnose.assert_called_once_with("gco-us-east-1")
    executing.lifecycle.assert_not_called()
    executing.cfn.describe_change_set.assert_not_called()


def test_a_cancelled_run_does_not_execute(executing: Any) -> None:
    executing.manager._cdk_cancel_event.set()
    with pytest.raises(RuntimeError, match="Cancelled before executing the change set"):
        executing.manager.execute_in_place_change_set(_prepared())
    executing.cfn.execute_change_set.assert_not_called()


def test_a_stack_that_reads_settled_before_its_change_set_ran_is_waited_on(executing: Any) -> None:
    executing.cfn.describe_change_set.side_effect = [
        {"ExecutionStatus": "AVAILABLE"},
        {"ExecutionStatus": "EXECUTE_IN_PROGRESS"},
        {"ExecutionStatus": "EXECUTE_COMPLETE"},
    ]
    assert executing.manager.execute_in_place_change_set(_prepared()) == "UPDATE_COMPLETE"
    assert executing.settle.call_count == 3
    assert executing.sleep.call_args_list == [call(10.0), call(10.0)]


def test_an_execution_that_never_finishes_reading_times_out(
    executing: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GCO_CDK_DEPLOY_TIMEOUT_SECONDS", "5")
    readings = [0.0, 1.0, 9.0]
    monkeypatch.setattr(
        in_place.time, "monotonic", lambda: readings.pop(0) if len(readings) > 1 else readings[0]
    )
    executing.cfn.describe_change_set.return_value = {"ExecutionStatus": "EXECUTE_IN_PROGRESS"}
    assert executing.manager.execute_in_place_change_set(_prepared()) is None
    executing.diagnose.assert_called_once_with("gco-us-east-1")
    executing.sleep.assert_not_called()


def test_a_cancelled_wait_stops_reading(executing: Any) -> None:
    def pending(**_kwargs: Any) -> dict[str, str]:
        executing.manager._cdk_cancel_event.set()
        return {"ExecutionStatus": "EXECUTE_IN_PROGRESS"}

    executing.cfn.describe_change_set.side_effect = pending
    assert executing.manager.execute_in_place_change_set(_prepared()) is None
    executing.sleep.assert_not_called()


def test_a_change_set_that_cannot_be_read_leaves_the_stacks_status_standing(
    executing: Any,
) -> None:
    executing.cfn.describe_change_set.side_effect = client_error("Throttling")
    assert executing.manager.execute_in_place_change_set(_prepared()) == "UPDATE_COMPLETE"
    assert executing.settle.call_count == 1


def test_no_change_set_has_nothing_to_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock()
    monkeypatch.setattr("boto3.client", client)
    assert _manager().discard_in_place_change_set(_prepared(change_set_id="")) is None
    client.assert_not_called()


def test_a_discarded_change_set_is_deleted_by_its_id(monkeypatch: pytest.MonkeyPatch) -> None:
    cfn = MagicMock()
    monkeypatch.setattr("boto3.client", MagicMock(return_value=cfn))
    assert _manager().discard_in_place_change_set(_prepared()) is None
    cfn.delete_change_set.assert_called_once_with(ChangeSetName=_CHANGE_SET_ID)


def test_a_change_set_that_cannot_be_deleted_is_a_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    cfn = MagicMock()
    cfn.delete_change_set.side_effect = client_error("AccessDenied", operation="DeleteChangeSet")
    monkeypatch.setattr("boto3.client", MagicMock(return_value=cfn))
    warning = _manager().discard_in_place_change_set(_prepared())
    assert warning is not None
    assert warning.startswith(
        "Could not delete the change set gco-in-place-v9-12-0-abc of gco-us-east-1 ("
    )
    assert warning.endswith("you can delete it in the CloudFormation console.")


# ---------------------------------------------------------------------------
# The deploy-all order
# ---------------------------------------------------------------------------

_STACKS = [
    "gco-us-west-2",
    "gco-monitoring",
    "gco-regional-api-us-west-2",
    "gco-us-east-1",
    "gco-api-gateway",
    "gco-us-east-1-persistent",
    "gco-regional-api-us-east-1",
    "gco-analytics",
    "gco-global",
]


def test_the_deploy_all_order_puts_monitoring_last() -> None:
    assert get_deploy_all_order(_STACKS, project_name="gco") == [
        "gco-global",
        "gco-analytics",
        "gco-api-gateway",
        "gco-us-east-1-persistent",
        "gco-us-east-1",
        "gco-us-west-2",
        "gco-regional-api-us-east-1",
        "gco-regional-api-us-west-2",
        "gco-monitoring",
    ]


@pytest.mark.parametrize("project", ["gco", "acme"])
def test_the_deploy_all_order_is_the_order_deploy_orchestrated_deploys_in(project: str) -> None:
    """The in-place upgrade and deploy-all must not drift apart."""
    stacks = [stack.replace("gco-", f"{project}-", 1) for stack in _STACKS]
    config = MagicMock()
    config.project_name = project
    manager = StackManager(config)
    deployed: list[str] = []
    with (
        patch.object(manager, "ensure_asset_sources_readable"),
        patch.object(manager, "list_stacks", return_value=list(stacks)),
        patch.object(manager, "api_tls_targets", return_value=[]),
        patch.object(manager, "check_api_tls_policies"),
        patch.object(
            manager,
            "deploy",
            side_effect=lambda stack_name, **_kw: deployed.append(stack_name) or True,
        ),
    ):
        ok, _successful, _failed = manager.deploy_orchestrated(require_approval=False)
    assert ok is True
    assert deployed == get_deploy_all_order(stacks, project_name=project)


def test_an_earlier_change_set_of_the_same_name_is_deleted_before_cdk_runs(harness: Any) -> None:
    harness.cfn.delete_change_set.side_effect = lambda **_kw: harness.order.append("delete")
    _prepare(harness)
    harness.cfn.delete_change_set.assert_called_once_with(
        ChangeSetName="gco-in-place-v9-12-0-abc", StackName="gco-us-east-1"
    )
    assert harness.order[-2:] == ["delete", "_run_cdk"]


@pytest.mark.parametrize(
    "error",
    [
        client_error("ChangeSetNotFound", operation="DeleteChangeSet"),
        client_error("ValidationError", message="Stack [gco-us-east-1] does not exist"),
    ],
)
def test_no_earlier_change_set_is_fine(harness: Any, error: Exception) -> None:
    harness.cfn.delete_change_set.side_effect = error
    assert _prepare(harness).change_set_id == _CHANGE_SET_ID


def test_an_earlier_change_set_that_cannot_be_deleted_stops_before_cdk(harness: Any) -> None:
    harness.cfn.delete_change_set.side_effect = client_error(
        "AccessDenied", operation="DeleteChangeSet"
    )
    with pytest.raises(RuntimeError, match="Could not delete the change set gco-in-place"):
        _prepare(harness)
    harness.fakes["_run_cdk"].assert_not_called()


def test_a_ready_change_set_cdk_did_not_finish_preparing_is_not_executable(harness: Any) -> None:
    harness.fakes["_run_cdk"].side_effect = subprocess.TimeoutExpired(["cdk"], 1)
    prepared = _prepare(harness)
    assert prepared.prepared_by_cdk is False
    assert prepared.failure is not None
    assert prepared.failure.startswith("CDK stopped before it finished preparing")


def test_a_new_stacks_change_set_still_being_deleted_is_read_again(harness: Any) -> None:
    harness.cfn.describe_change_set.side_effect = [
        _described(Status="DELETE_IN_PROGRESS"),
        _described(),
    ]
    prepared = _prepare(harness, creates_stack=True)
    assert prepared.status == "CREATE_COMPLETE" and prepared.prepared_by_cdk is True
    assert harness.cfn.describe_change_set.call_count == 2
