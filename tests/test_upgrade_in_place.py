"""The in-place stack cycle of `gco upgrade --in-place` (cli/upgrade.py).

`run_in_place_cycle` with a mocked `StackManager` and real change-set
judgments: the checks before the first stack (sources, cdk.json, the TLS
policy; a preview skips the TLS probe), deploy-all order, one change set per
stack that runs only when it is safe, the stop at the first unsafe change set,
unupdatable stack status, failed preparation or execution (nothing after it
is touched, and nothing is torn down), stacks that are created, the preview
that judges and deletes every deployed stack's change set and carries on, the
warnings of a change set that could not be deleted, and the JSON document.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from cli import upgrade as engine
from cli.stacks.in_place import PreparedChangeSet
from cli.upgrade import (
    ConfigurationCheck,
    InPlaceCycleResult,
    InPlaceStackResult,
    ReleaseTag,
    UpgradeError,
)

_STACKS = ["gco-us-east-1", "gco-monitoring", "gco-global", "gco-api-gateway"]
_ORDER = ["gco-global", "gco-api-gateway", "gco-us-east-1", "gco-monitoring"]


@pytest.fixture(autouse=True)
def accepted_configuration(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The managers here are mocks: their cdk.json is accepted, warning-free."""
    calls: list[Any] = []

    def accept(root: Path, overrides: Any = None) -> ConfigurationCheck:
        calls.append((root, overrides))
        return ConfigurationCheck()

    monkeypatch.setattr(engine, "check_preserved_configuration", accept)
    return calls


def _change(action: str, resource_type: str, replacement: str | None = None) -> dict[str, Any]:
    resource: dict[str, Any] = {
        "Action": action,
        "ResourceType": resource_type,
        "LogicalResourceId": "Resource",
    }
    if replacement is not None:
        resource["Replacement"] = replacement
    return {"Type": "Resource", "ResourceChange": resource}


_SAFE = [_change("Modify", "AWS::Lambda::Function", "True"), _change("Add", "AWS::S3::Bucket")]
_UNSAFE = [_change("Modify", "AWS::EFS::FileSystem", "True")]


def _prepared(stack: str, changes: list[Any] | None = None, **overrides: Any) -> PreparedChangeSet:
    values: dict[str, Any] = {
        "stack_name": stack,
        "region": "us-east-1",
        "change_set_name": f"name-{stack}",
        "change_set_id": f"id-{stack}",
        "stack_id": f"stack-{stack}",
        "status": "CREATE_COMPLETE",
        "execution_status": "AVAILABLE",
        "changes": list(_SAFE if changes is None else changes),
    }
    values.update(overrides)
    return PreparedChangeSet(**values)


def _manager(
    *,
    statuses: dict[str, str | None] | None = None,
    prepared: dict[str, Any] | None = None,
    settled: dict[str, str | None] | None = None,
    discard_warning: str | None = None,
) -> MagicMock:
    """A manager whose stacks are all UPDATE_COMPLETE with safe change sets unless told otherwise."""
    manager = MagicMock()
    manager.project_root = Path("/checkout")
    manager.config.project_name = "gco"
    manager.list_stacks.return_value = list(_STACKS)
    status_of = dict.fromkeys(_STACKS, "UPDATE_COMPLETE") | (statuses or {})
    manager.in_place_stack_status.side_effect = lambda stack: status_of[stack]
    manager.in_place_change_set_name.side_effect = lambda stack, token: f"{token}:{stack}"
    prepared_of = prepared or {}

    def prepare(stack: str, **_kwargs: Any) -> PreparedChangeSet:
        value = prepared_of.get(stack, _prepared(stack))
        if isinstance(value, Exception):
            raise value
        return value  # type: ignore[no-any-return]

    manager.prepare_in_place_change_set.side_effect = prepare
    settled_of = settled or {}
    manager.execute_in_place_change_set.side_effect = lambda change_set: settled_of.get(
        change_set.stack_name, "UPDATE_COMPLETE"
    )
    manager.discard_in_place_change_set.return_value = discard_warning
    return manager


def _run(manager: MagicMock, **kwargs: Any) -> InPlaceCycleResult:
    return engine.run_in_place_cycle(manager, token="in-place-v9.12.0", **kwargs)


def _executed(manager: MagicMock) -> list[str]:
    return [c.args[0].stack_name for c in manager.execute_in_place_change_set.call_args_list]


def _discarded(manager: MagicMock) -> list[str]:
    return [c.args[0].stack_name for c in manager.discard_in_place_change_set.call_args_list]


# ---------------------------------------------------------------------------
# Before the first stack
# ---------------------------------------------------------------------------


def test_the_checks_run_before_the_stacks_are_listed(accepted_configuration: list[Any]) -> None:
    manager = _manager()
    log: list[str] = []
    _run(manager, log=log.append, cdk_context={"feature_enabled_overrides": "fsx_lustre"})
    names = [entry[0] for entry in manager.mock_calls]
    assert names[:3] == [
        "ensure_asset_sources_readable",
        "check_api_tls_policies",
        "list_stacks",
    ]
    assert accepted_configuration == [
        (Path("/checkout"), {"feature_enabled_overrides": "fsx_lustre"})
    ]
    assert manager.check_api_tls_policies.call_args.kwargs == {"log": log.append}
    assert log == ["Checking cdk.json with the checked-out release's configuration loader..."]


def test_a_preview_does_not_probe_the_tls_policy() -> None:
    manager = _manager()
    _run(manager, preview=True)
    manager.check_api_tls_policies.assert_not_called()


def test_a_cdk_json_the_release_rejects_stops_before_the_first_stack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        engine,
        "check_preserved_configuration",
        lambda root, overrides=None: ConfigurationCheck(
            warnings=("w",), error="kubernetes_version must be a string."
        ),
    )
    manager = _manager()
    warnings: list[str] = []
    with pytest.raises(UpgradeError) as raised:
        _run(manager, warn=warnings.append)
    assert str(raised.value) == (
        "Stopped before the first stack update: kubernetes_version must be a string. No stack "
        "was changed. Fix cdk.json (the upgrade kept it byte for byte), then run 'gco upgrade "
        "--in-place --skip-checkout' to update the stacks on this checkout."
    )
    assert warnings == ["cdk.json: w"]
    manager.list_stacks.assert_not_called()


def test_a_refused_tls_policy_stops_before_the_first_stack() -> None:
    from cli.stacks import ApiTlsPolicyRefusedError

    manager = _manager()
    manager.check_api_tls_policies.side_effect = ApiTlsPolicyRefusedError("Refused. Set legacy.")
    with pytest.raises(UpgradeError) as raised:
        _run(manager)
    assert str(raised.value) == (
        "Stopped before the first stack update: Refused. Set legacy. The upgrade kept cdk.json "
        "byte for byte; after the change, run 'gco upgrade --in-place --skip-checkout' to "
        "update the stacks on this checkout."
    )
    manager.prepare_in_place_change_set.assert_not_called()


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def test_every_stack_is_updated_in_deploy_all_order() -> None:
    manager = _manager(
        statuses={"gco-us-east-1": None},
        prepared={"gco-api-gateway": _prepared("gco-api-gateway", change_set_id="")},
    )
    started: list[str] = []
    results: list[InPlaceStackResult] = []

    result = _run(manager, on_stack_start=started.append, on_stack_result=results.append)

    assert result.ok is True and result.stopped_at is None and result.not_reached == []
    assert result.order == _ORDER and started == _ORDER
    assert [(r.stack, r.outcome) for r in results] == [
        ("gco-global", "updated"),
        ("gco-api-gateway", "unchanged"),
        ("gco-us-east-1", "created"),
        ("gco-monitoring", "updated"),
    ]
    assert results == result.stacks
    assert _executed(manager) == ["gco-global", "gco-us-east-1", "gco-monitoring"]
    assert _discarded(manager) == ["gco-api-gateway"]
    names = [
        (c.args[0], c.kwargs["change_set_name"], c.kwargs["preview"], c.kwargs["creates_stack"])
        for c in manager.prepare_in_place_change_set.call_args_list
    ]
    assert names == [
        ("gco-global", "in-place-v9.12.0:gco-global", False, False),
        ("gco-api-gateway", "in-place-v9.12.0:gco-api-gateway", False, False),
        ("gco-us-east-1", "in-place-v9.12.0:gco-us-east-1", False, True),
        ("gco-monitoring", "in-place-v9.12.0:gco-monitoring", False, False),
    ]
    updated = result.stacks[0]
    assert updated.status_before == "UPDATE_COMPLETE"
    assert updated.verdict is not None and updated.verdict.safe is True
    assert updated.detail == "2 resource changes; none deletes or replaces a stateful resource."
    assert result.stacks[2].status_before is None


def test_a_review_stack_without_resources_is_created() -> None:
    manager = _manager(statuses={"gco-us-east-1": "REVIEW_IN_PROGRESS"})
    result = _run(manager)
    assert result.stacks[2].outcome == "created"
    assert manager.prepare_in_place_change_set.call_args_list[2].kwargs["creates_stack"] is True


def test_an_unsafe_change_set_is_deleted_unrun_and_stops_the_upgrade() -> None:
    manager = _manager(prepared={"gco-us-east-1": _prepared("gco-us-east-1", _UNSAFE)})
    results: list[InPlaceStackResult] = []

    result = _run(manager, on_stack_result=results.append)

    assert result.ok is False
    assert result.stopped_at == "gco-us-east-1"
    assert result.not_reached == ["gco-monitoring"]
    assert _executed(manager) == ["gco-global", "gco-api-gateway"]
    assert _discarded(manager) == ["gco-us-east-1"]
    blocked = result.stopping
    assert blocked is not None and blocked is results[-1]
    assert blocked.outcome == "unsafe" and blocked.stops is True
    assert blocked.verdict is not None
    assert [change.logical_id for change in blocked.verdict.blocking] == ["Resource"]
    assert blocked.detail == blocked.verdict.summary
    assert result.stacks_with("updated", "created") == ["gco-global", "gco-api-gateway"]
    calls = [c[0] for c in manager.mock_calls]
    assert "destroy_orchestrated" not in calls and "deploy_orchestrated" not in calls


@pytest.mark.parametrize(
    "status", ["UPDATE_ROLLBACK_FAILED", "UPDATE_IN_PROGRESS", "DELETE_FAILED"]
)
def test_a_stack_cloudformation_cannot_update_stops_the_upgrade(status: str) -> None:
    manager = _manager(statuses={"gco-api-gateway": status})
    result = _run(manager)
    assert result.stopped_at == "gco-api-gateway"
    assert result.not_reached == ["gco-us-east-1", "gco-monitoring"]
    stopped = result.stacks[-1]
    assert stopped.outcome == "not-updatable" and stopped.status_before == status
    assert stopped.detail == (
        f"the stack is {status}, and CloudFormation updates a stack only from a completed "
        "operation; the in-place upgrade deletes no stack, so bring it back to one first"
    )
    assert [c.args[0] for c in manager.prepare_in_place_change_set.call_args_list] == ["gco-global"]


def test_a_change_set_cloudformation_could_not_prepare_stops_the_upgrade() -> None:
    failed = _prepared("gco-global", status="FAILED", status_reason="No export named X")
    manager = _manager(prepared={"gco-global": failed})
    result = _run(manager)
    assert result.stopped_at == "gco-global"
    assert result.stacks[0].outcome == "failed"
    assert result.stacks[0].detail == failed.failure
    assert _discarded(manager) == ["gco-global"]
    manager.execute_in_place_change_set.assert_not_called()


@pytest.mark.parametrize(
    ("settled", "shown"),
    [("UPDATE_ROLLBACK_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"), (None, "in a status it could")],
)
def test_a_change_set_that_did_not_complete_stops_the_upgrade(
    settled: str | None, shown: str
) -> None:
    manager = _manager(settled={"gco-api-gateway": settled})
    result = _run(manager)
    assert result.stopped_at == "gco-api-gateway"
    stopped = result.stacks[-1]
    assert stopped.outcome == "failed"
    assert stopped.detail.startswith(
        "the change set ran and CloudFormation left the stack " + shown
    )
    assert stopped.detail.endswith("the events above say why")
    assert stopped.verdict is not None and stopped.verdict.safe is True


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (RuntimeError("CDK could not prepare a change set "), "CDK could not prepare a change set"),
        (KeyError(), "KeyError"),
    ],
)
def test_an_error_on_one_stack_is_its_failed_outcome(error: Exception, detail: str) -> None:
    manager = _manager(prepared={"gco-api-gateway": error})
    result = _run(manager)
    assert result.stopped_at == "gco-api-gateway"
    assert (result.stacks[-1].outcome, result.stacks[-1].detail) == ("failed", detail)


def test_a_change_set_that_cannot_be_deleted_is_warned_about() -> None:
    manager = _manager(
        prepared={"gco-global": _prepared("gco-global", change_set_id="", status="")},
        discard_warning="Could not delete the change set",
    )
    warnings: list[str] = []
    log: list[str] = []
    result = _run(manager, warn=warnings.append, log=log.append)
    assert warnings == ["Could not delete the change set"]
    assert result.stacks[0].warnings == ["Could not delete the change set"]

    log.clear()
    _run(
        _manager(prepared={"gco-global": _prepared("gco-global", _UNSAFE)}, discard_warning="kept"),
        log=log.append,
    )
    assert "kept" in log


# ---------------------------------------------------------------------------
# The preview
# ---------------------------------------------------------------------------


def test_a_preview_judges_and_deletes_every_deployed_stacks_change_set() -> None:
    manager = _manager(
        statuses={"gco-monitoring": None, "gco-api-gateway": "UPDATE_ROLLBACK_FAILED"},
        prepared={"gco-global": _prepared("gco-global", _UNSAFE)},
    )
    result = _run(manager, preview=True)

    assert result.preview is True and result.ok is False
    assert result.stopped_at is None and result.not_reached == []
    assert [(r.stack, r.outcome) for r in result.stacks] == [
        ("gco-global", "unsafe"),
        ("gco-api-gateway", "not-updatable"),
        ("gco-us-east-1", "safe"),
        ("gco-monitoring", "not-deployed"),
    ]
    assert result.stacks[-1].detail == (
        "not deployed: the upgrade creates it, which deletes and replaces nothing"
    )
    manager.execute_in_place_change_set.assert_not_called()
    assert _discarded(manager) == ["gco-global", "gco-us-east-1"]
    assert all(
        c.kwargs["preview"] is True for c in manager.prepare_in_place_change_set.call_args_list
    )


def test_a_preview_in_which_every_stack_is_safe_is_ok() -> None:
    result = _run(_manager(), preview=True)
    assert result.ok is True
    assert {r.outcome for r in result.stacks} == {"safe"}


# ---------------------------------------------------------------------------
# The result
# ---------------------------------------------------------------------------


def test_the_change_set_token_names_the_target_release() -> None:
    assert engine.in_place_change_set_token(ReleaseTag((9, 12, 0), "v9.12.0")) == (
        "in-place-v9.12.0"
    )


def test_the_result_is_one_json_document() -> None:
    manager = _manager(prepared={"gco-us-east-1": _prepared("gco-us-east-1", _UNSAFE)})
    document = json.loads(json.dumps(_run(manager).to_dict()))
    assert document["mode"] == "in-place" and document["preview"] is False
    assert document["ok"] is False
    assert document["order"] == _ORDER
    assert document["updated"] == ["gco-global", "gco-api-gateway"]
    assert document["unchanged"] == []
    assert document["stopped_at"] == "gco-us-east-1"
    assert document["not_reached"] == ["gco-monitoring"]
    blocked = document["stacks"][-1]
    assert blocked["outcome"] == "unsafe" and blocked["status_before"] == "UPDATE_COMPLETE"
    assert blocked["verdict"]["blocking"][0]["resource_type"] == "AWS::EFS::FileSystem"
    assert blocked["warnings"] == []


def test_a_stack_result_without_a_verdict_says_so() -> None:
    assert InPlaceStackResult("gco-global", "unchanged").to_dict()["verdict"] is None
    assert InPlaceCycleResult().stopping is None
