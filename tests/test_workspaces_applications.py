"""Amazon WorkSpaces Applications (appstream) fleets behind `gco workspaces capacity` and `connect` (`cli/workspaces_applications.py`, `cli/commands/workspaces_cmd.py`): the allowlist file and its validation, capacity rows per fleet type against a fake appstream client (ALWAYS_ON service-reported count, ON_DEMAND start-on-connect, ELASTIC without a pool, multi-session slots, denied, unreadable and stale data as unknown, never zero, no row a reservation), the user ID derived from the caller's STS identity, `connect` refusing a fleet that is not RUNNING, of another type or without the stack association, reporting API refusals without trying another fleet, and never logging the URL; and the ADR 0007 boundary (only the command group imports the module, no Region-ranking backend, nothing under `gco/`).

Every AWS call goes to an in-memory fake; nothing here reaches AWS.
"""

from __future__ import annotations

import ast
import datetime
import json
import logging
import re
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from click.testing import CliRunner

from cli import workspaces_applications as wsa
from cli.capacity.multi_region import BACKENDS
from cli.commands import workspaces_cmd
from cli.main import cli

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime.datetime(2026, 12, 16, 12, 0, tzinfo=datetime.UTC)
CALLER = "arn:aws:sts::111122223333:assumed-role/Engineers/alice@example.com"
URL = "https://appstream2.us-east-1.aws.amazon.com/authenticate?parameters=CANARY-URL-SECRET"


def _client_error(code: str, operation: str = "Op") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "no"}}, operation)


def _fleet(
    mode: str = "ALWAYS_ON",
    *,
    state: str = "RUNNING",
    available: int | None = 2,
    per_instance: int | None = None,
    **status: Any,
) -> dict[str, Any]:
    capacity: dict[str, Any] = {"Desired": 4, "Running": 4, "InUse": 2, **status}
    if available is not None:
        capacity["Available"] = available
    fleet: dict[str, Any] = {
        "Name": "cad",
        "FleetType": mode,
        "State": state,
        "InstanceType": "stream.graphics.g5.xlarge",
        "Platform": "WINDOWS_SERVER_2022",
        "ComputeCapacityStatus": capacity,
    }
    if per_instance is not None:
        fleet["MaxSessionsPerInstance"] = per_instance
    return fleet


class FakeAppStream:
    """The appstream and sts operations the module calls, answered from memory."""

    def __init__(
        self,
        fleet: Mapping[str, Any] | None = None,
        *,
        stacks: list[list[str]] | None = None,
        errors: Mapping[str, Exception] | None = None,
        sessions: list[dict[str, Any]] | None = None,
        caller: str = CALLER,
    ) -> None:
        self.fleet = fleet
        self.stack_pages = stacks if stacks is not None else [["cad-stack"]]
        self.errors = dict(errors or {})
        self.sessions = sessions or []
        self.caller = caller
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _call(self, name: str, kwargs: dict[str, Any]) -> None:
        self.calls.append((name, kwargs))
        if name in self.errors:
            raise self.errors[name]

    def describe_fleets(self, **kwargs: Any) -> dict[str, Any]:
        self._call("describe_fleets", kwargs)
        return {"Fleets": [self.fleet] if self.fleet else []}

    def list_associated_stacks(self, **kwargs: Any) -> dict[str, Any]:
        self._call("list_associated_stacks", kwargs)
        token = kwargs.get("NextToken")
        index = int(token[1:]) if token else 0
        page: dict[str, Any] = {"Names": self.stack_pages[index]}
        if index + 1 < len(self.stack_pages):
            page["NextToken"] = f"t{index + 1}"
        return page

    def describe_sessions(self, **kwargs: Any) -> dict[str, Any]:
        self._call("describe_sessions", kwargs)
        return {"Sessions": self.sessions}

    def create_streaming_url(self, **kwargs: Any) -> dict[str, Any]:
        self._call("create_streaming_url", kwargs)
        return {"StreamingURL": URL, "Expires": NOW + datetime.timedelta(seconds=60)}

    def get_caller_identity(self) -> dict[str, Any]:
        self._call("get_caller_identity", {})
        return {"Arn": self.caller}

    def called(self, name: str) -> list[dict[str, Any]]:
        return [kwargs for call, kwargs in self.calls if call == name]


def _factory(client: FakeAppStream) -> wsa.ClientFactory:
    return lambda service, region: client


def _entry(mode: str = "ALWAYS_ON", **overrides: Any) -> dict[str, Any]:
    return {
        "region": "us-east-1",
        "fleet": "cad",
        "stack": "cad-stack",
        "application": "cad",
        "fleet_mode": mode,
        **overrides,
    }


def _config(*entries: dict[str, Any], **top: Any) -> dict[str, Any]:
    return wsa.validate_config({"fleets": list(entries) or [_entry()], **top})


def _row(client: FakeAppStream, mode: str = "ALWAYS_ON") -> dict[str, Any]:
    return wsa.read_fleet(client, _entry(mode), now=NOW, ttl_seconds=60)


# ---------------------------------------------------------------------------
# The allowlist
# ---------------------------------------------------------------------------


class TestConfig:
    def test_defaults_are_filled_in_and_comments_skipped(self) -> None:
        config = wsa.validate_config(
            {"_comment": "x", "fleets": [{"_comment": "y", **_entry(application_id="Desktop")}]}
        )
        assert config["streaming_url_validity_seconds"] == 60
        assert config["capacity_ttl_seconds"] == 60
        assert config["fleets"] == [_entry(application_id="Desktop")]

    def test_application_id_defaults_to_none(self) -> None:
        assert _config()["fleets"][0]["application_id"] is None

    @pytest.mark.parametrize(
        ("document", "message"),
        [
            ([], "must be a JSON object"),
            ({"fleets": [_entry()], "password": "x"}, "unknown key"),
            ({"fleets": []}, "fleets must be a list of 1 to"),
            ({"fleets": "cad"}, "fleets must be a list"),
            ({"fleets": [_entry()], "streaming_url_validity_seconds": 3600}, "between 10 and 300"),
            ({"fleets": [_entry()], "streaming_url_validity_seconds": True}, "between 10 and 300"),
            ({"fleets": [_entry()], "capacity_ttl_seconds": 1}, "between 5 and 900"),
            ({"fleets": ["cad"]}, r"fleets\[0\] must be an object"),
            ({"fleets": [{**_entry(), "user_id": "bob"}]}, "unknown key"),
            ({"fleets": [_entry(region="moon-1")]}, "AWS Region name"),
            ({"fleets": [_entry(fleet="bad name")]}, "a fleet name"),
            ({"fleets": [_entry(stack="")]}, "a stack name"),
            ({"fleets": [_entry(application="CAD")]}, "lowercase name"),
            ({"fleets": [_entry(application_id="")]}, "application_id"),
            ({"fleets": [_entry(fleet_mode="SPOT")]}, "ALWAYS_ON, ON_DEMAND, ELASTIC"),
            ({"fleets": [_entry(), _entry()]}, "more than once"),
        ],
    )
    def test_invalid_documents_are_refused(self, document: Any, message: str) -> None:
        with pytest.raises(wsa.WorkspacesApplicationsError, match=message):
            wsa.validate_config(document)

    def test_load_from_a_path_or_the_environment(self, tmp_path: Path) -> None:
        path = tmp_path / "fleets.json"
        path.write_text(json.dumps({"fleets": [_entry()]}), encoding="utf-8")
        assert wsa.load_config(str(path), {})["fleets"][0]["fleet"] == "cad"
        assert wsa.load_config(None, {wsa.CONFIG_ENV: str(path)})["fleets"][0]["fleet"] == "cad"

    def test_load_reports_a_missing_setting_file_or_bad_json(self, tmp_path: Path) -> None:
        with pytest.raises(wsa.WorkspacesApplicationsError, match="not configured"):
            wsa.load_config(None, {wsa.CONFIG_ENV: "  "})
        with pytest.raises(wsa.WorkspacesApplicationsError, match="cannot read"):
            wsa.load_config(str(tmp_path / "absent.json"), {})
        bad = tmp_path / "bad.json"
        bad.write_text("{", encoding="utf-8")
        with pytest.raises(wsa.WorkspacesApplicationsError, match="not valid JSON"):
            wsa.load_config(str(bad), {})

    def test_load_defaults_to_the_process_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(wsa.CONFIG_ENV, raising=False)
        with pytest.raises(wsa.WorkspacesApplicationsError, match="not configured"):
            wsa.load_config(None)

    def test_select_fleets_applies_every_filter(self) -> None:
        config = _config(
            _entry(), _entry(region="eu-west-1"), _entry(stack="other", application="x")
        )
        assert len(wsa.select_fleets(config)) == 3
        assert len(wsa.select_fleets(config, region="us-east-1")) == 2
        assert len(wsa.select_fleets(config, application="x")) == 1
        assert wsa.select_fleets(config, fleet="cad", stack="other")[0]["application"] == "x"
        assert wsa.select_fleets(config, fleet="nope") == []


# ---------------------------------------------------------------------------
# Capacity rows
# ---------------------------------------------------------------------------


class TestCapacity:
    def test_always_on_with_idle_instances_is_available_now_and_not_reserved(self) -> None:
        row = _row(FakeAppStream(_fleet()))
        assert row["status"] == "ok" and row["session_fit"] == wsa.FIT_AVAILABLE_NOW
        assert row["available_sessions"] == 2 and row["available_sessions_unit"] == "instances"
        assert row["capacity_reserved"] is False
        assert row["instances"] == {"desired": 4, "running": 4, "in_use": 2, "available": 2}
        assert "service-reported" in row["notes"][0] and "overstate" in row["notes"][0]
        assert row["observed_at"] == "2026-12-16T12:00:00Z"
        assert row["valid_until"] == "2026-12-16T12:01:00Z"

    def test_always_on_with_no_idle_instance_is_none(self) -> None:
        assert _row(FakeAppStream(_fleet(available=0)))["session_fit"] == wsa.FIT_NONE

    def test_on_demand_available_is_start_on_connect_not_compute(self) -> None:
        row = _row(FakeAppStream(_fleet("ON_DEMAND", available=3)), "ON_DEMAND")
        assert row["session_fit"] == wsa.FIT_START_ON_CONNECT
        assert row["capacity_reserved"] is False
        assert "not running compute" in row["notes"][0]

    def test_elastic_has_no_instance_pool(self) -> None:
        row = _row(FakeAppStream(_fleet("ELASTIC", available=None)), "ELASTIC")
        assert row["status"] == "ok" and row["session_fit"] == wsa.FIT_UNKNOWN
        assert row["available_sessions"] is None and row["available_sessions_unit"] is None
        assert "no instance pool" in row["notes"][0]

    def test_a_multi_session_fleet_is_counted_in_session_slots(self) -> None:
        fleet = _fleet(per_instance=4, available=1, AvailableUserSessions=7, ActiveUserSessions=9)
        row = _row(FakeAppStream(fleet))
        assert row["available_sessions"] == 7
        assert row["available_sessions_unit"] == "session_slots"
        assert row["user_sessions"]["active"] == 9
        assert any("multi-session" in note for note in row["notes"])

    def test_a_multi_session_fleet_without_slot_counts_is_unknown(self) -> None:
        row = _row(FakeAppStream(_fleet(per_instance=4)))
        assert row["session_fit"] == wsa.FIT_UNKNOWN and row["status"] == "unknown"
        assert row["available_sessions"] is None

    def test_a_missing_or_malformed_count_is_null_never_zero(self) -> None:
        row = _row(FakeAppStream(_fleet(available=None, InUse=True, Running=-1)))
        assert row["instances"] == {
            "desired": 4,
            "running": None,
            "in_use": None,
            "available": None,
        }
        assert row["session_fit"] == wsa.FIT_UNKNOWN and row["status"] == "unknown"

    @pytest.mark.parametrize("state", ["STOPPED", "STARTING", "STOPPING"])
    def test_a_fleet_that_is_not_running_has_no_fit(self, state: str) -> None:
        row = _row(FakeAppStream(_fleet(state=state)))
        assert row["session_fit"] == wsa.FIT_NONE
        assert f"the fleet is {state}, not RUNNING" in row["notes"]

    def test_a_stack_not_associated_with_the_fleet_has_no_fit(self) -> None:
        row = _row(FakeAppStream(_fleet(), stacks=[["other"]]))
        assert row["stack_associated"] is False and row["session_fit"] == wsa.FIT_NONE

    def test_the_association_is_read_across_pages(self) -> None:
        client = FakeAppStream(_fleet(), stacks=[["a"], ["b"], ["cad-stack"]])
        assert _row(client)["stack_associated"] is True
        tokens = [kwargs.get("NextToken") for kwargs in client.called("list_associated_stacks")]
        assert tokens == [None, "t1", "t2"]

    def test_a_fleet_of_another_type_is_unknown(self) -> None:
        row = _row(FakeAppStream(_fleet("ON_DEMAND")), "ALWAYS_ON")
        assert row["status"] == "unknown" and row["session_fit"] == wsa.FIT_UNKNOWN
        assert "reports type ON_DEMAND" in row["notes"][-1]

    def test_fleet_errors_are_reported(self) -> None:
        fleet = {**_fleet(), "FleetErrors": [{"ErrorCode": "IAM_SERVICE_ROLE_IS_MISSING"}, {}]}
        assert _row(FakeAppStream(fleet))["fleet_errors"] == ["IAM_SERVICE_ROLE_IS_MISSING"]

    def test_a_denied_describe_is_unknown_never_zero(self) -> None:
        client = FakeAppStream(
            _fleet(), errors={"describe_fleets": _client_error("AccessDeniedException")}
        )
        row = _row(client)
        assert row["status"] == "unknown" and row["error"] == "AccessDeniedException"
        assert row["session_fit"] == wsa.FIT_UNKNOWN
        assert row["available_sessions"] is None and row["instances"]["available"] is None
        assert "denied" in row["notes"][-1] and "not zero" in row["notes"][-1]

    def test_an_unreachable_endpoint_is_unknown(self) -> None:
        error = EndpointConnectionError(endpoint_url="https://appstream2.us-east-1.amazonaws.com")
        row = _row(FakeAppStream(errors={"describe_fleets": error}))
        assert row["error"] == "EndpointConnectionError" and "failed" in row["notes"][-1]

    def test_an_error_without_a_code_is_named_by_its_class(self) -> None:
        row = _row(FakeAppStream(errors={"describe_fleets": ClientError({"Error": {}}, "Op")}))
        assert row["error"] == "ClientError"

    def test_a_fleet_the_api_does_not_return_is_unknown(self) -> None:
        row = _row(FakeAppStream(None))
        assert row["status"] == "unknown" and row["error"] == "FleetNotFound"

    def test_a_denied_association_read_keeps_the_counts_but_is_unknown(self) -> None:
        client = FakeAppStream(
            _fleet(), errors={"list_associated_stacks": _client_error("AccessDenied")}
        )
        row = _row(client)
        assert row["status"] == "unknown" and row["session_fit"] == wsa.FIT_UNKNOWN
        assert row["instances"]["available"] == 2 and row["stack_associated"] is None

    def test_a_row_past_valid_until_is_unknown(self) -> None:
        row = _row(FakeAppStream(_fleet()))
        assert wsa.current_fit(row, NOW) == wsa.FIT_AVAILABLE_NOW
        assert wsa.current_fit(row, NOW + datetime.timedelta(seconds=60)) == wsa.FIT_UNKNOWN

    def test_read_capacity_builds_one_client_per_region(self) -> None:
        client = FakeAppStream(_fleet())
        built: list[tuple[str, str]] = []

        def factory(service: str, region: str) -> Any:
            built.append((service, region))
            return client

        config = _config(_entry(), _entry(stack="s2"), _entry(region="eu-west-1"))
        report = wsa.read_capacity(config, config["fleets"], factory, now=NOW)
        assert built == [("appstream", "us-east-1"), ("appstream", "eu-west-1")]
        assert len(report["fleets"]) == 3 and report["capacity_reserved"] is False
        assert report["valid_until"] == "2026-12-16T12:01:00Z"

    def test_read_capacity_reports_a_client_that_cannot_be_built(self) -> None:
        def factory(service: str, region: str) -> Any:
            raise _client_error("UnrecognizedClientException")

        config = _config()
        row = wsa.read_capacity(config, config["fleets"], factory)["fleets"][0]
        assert row["status"] == "unknown" and row["error"] == "UnrecognizedClientException"
        assert row["session_fit"] == wsa.FIT_UNKNOWN and "denied" in row["notes"][-1]

    def test_render_table_shows_types_slots_and_staleness(self) -> None:
        config = _config(_entry(), _entry("ON_DEMAND", stack="od"))
        report = {
            "observed_at": "2026-12-16T12:00:00Z",
            "valid_until": "2026-12-16T12:01:00Z",
            "fleets": [
                _row(FakeAppStream(_fleet(per_instance=2, AvailableUserSessions=3))),
                wsa.read_fleet(
                    FakeAppStream(_fleet(available=None), errors={}),
                    config["fleets"][1],
                    now=NOW,
                    ttl_seconds=60,
                ),
            ],
        }
        text = wsa.render_table(report, now=NOW)
        assert "nothing is reserved" in text and "3 slots" in text and "available_now" in text
        assert "service-reported" in text and "not running compute" in text
        stale = wsa.render_table(report, now=NOW + datetime.timedelta(minutes=5))
        assert "available_now" not in stale and "unknown" in stale
        # Without ``now`` the table is judged against the clock, which is past NOW.
        assert "available_now" not in wsa.render_table(report)


# ---------------------------------------------------------------------------
# The user ID
# ---------------------------------------------------------------------------


class TestUserId:
    @pytest.mark.parametrize(
        ("arn", "expected"),
        [
            ("arn:aws:sts::111122223333:assumed-role/Eng/alice@example.com", "alice@example.com"),
            ("arn:aws:iam::111122223333:user/team/bob", "bob"),
            ("arn:aws-us-gov:iam::111122223333:user/carol", "carol"),
        ],
    )
    def test_a_name_that_fits_is_used_as_is(self, arn: str, expected: str) -> None:
        assert wsa.user_id_for_caller(arn) == expected

    def test_a_long_or_unusual_name_is_sanitized_with_a_hash(self) -> None:
        long_name = "a.very.long.session.name.for.someone@example.com"
        user = wsa.user_id_for_caller(f"arn:aws:sts::111122223333:assumed-role/R/{long_name}")
        assert len(user) == wsa.USER_ID_MAX and user.startswith(long_name[:23] + "-")
        spaced = wsa.user_id_for_caller("arn:aws:iam::111122223333:user/a b")
        underscored = wsa.user_id_for_caller("arn:aws:iam::111122223333:user/a_b")
        assert spaced.startswith("a_b-") and underscored == "a_b" and spaced != underscored
        assert wsa.user_id_for_caller("arn:aws:iam::111122223333:user/x").startswith("x-")

    @pytest.mark.parametrize(
        "arn",
        [
            "arn:aws:iam::111122223333:root",
            "arn:aws:sts::111122223333:federated-user/dave",
            "",
        ],
    )
    def test_other_principals_are_refused(self, arn: str) -> None:
        with pytest.raises(wsa.WorkspacesApplicationsError, match="derive a WorkSpaces"):
            wsa.user_id_for_caller(arn)


# ---------------------------------------------------------------------------
# connect
# ---------------------------------------------------------------------------


class TestConnect:
    def test_a_url_is_issued_for_the_callers_own_user_with_a_short_validity(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        client = FakeAppStream(_fleet())
        config = _config(_entry(application_id="Desktop"), streaming_url_validity_seconds=30)
        result = wsa.connect(config, config["fleets"][0], _factory(client), now=NOW)
        assert client.called("create_streaming_url") == [
            {
                "StackName": "cad-stack",
                "FleetName": "cad",
                "UserId": "alice@example.com",
                "Validity": 30,
                "ApplicationId": "Desktop",
            }
        ]
        assert result["streaming_url"] == URL and result["capacity_reserved"] is False
        assert result["expires_at"] == "2026-12-16T12:01:00Z"
        assert result["existing_session"] is False
        assert result["notes"][0].startswith("URL issued; capacity not reserved.")
        assert "guarantees nothing" in result["notes"][0]
        assert "CANARY-URL-SECRET" not in caplog.text

    def test_an_existing_session_is_reported_as_a_reconnect(self) -> None:
        client = FakeAppStream(_fleet("ON_DEMAND"), sessions=[{"Id": "s-1"}])
        config = _config(_entry("ON_DEMAND"))
        result = wsa.connect(config, config["fleets"][0], _factory(client))
        assert result["existing_session"] is True and "reconnects" in result["notes"][-1]
        assert "ApplicationId" not in client.called("create_streaming_url")[0]
        assert client.called("describe_sessions")[0]["AuthenticationType"] == "API"

    def test_an_unreadable_session_list_is_unknown_and_does_not_block(self) -> None:
        client = FakeAppStream(
            _fleet(), errors={"describe_sessions": _client_error("AccessDenied")}
        )
        config = _config()
        assert (
            wsa.connect(config, config["fleets"][0], _factory(client))["existing_session"] is None
        )

    def test_a_missing_expiry_is_left_null(self) -> None:
        class NoExpiry(FakeAppStream):
            def create_streaming_url(self, **kwargs: Any) -> dict[str, Any]:
                return {"StreamingURL": URL}

        config = _config()
        result = wsa.connect(config, config["fleets"][0], _factory(NoExpiry(_fleet())))
        assert result["expires_at"] is None
        assert "in 60 seconds" in wsa.render_connect(result)

    @pytest.mark.parametrize(
        ("client", "message"),
        [
            (FakeAppStream(_fleet(state="STOPPED")), "not RUNNING"),
            (FakeAppStream(_fleet(), stacks=[["other"]]), "is not associated"),
            (FakeAppStream(_fleet("ELASTIC")), "reports type ELASTIC"),
            (
                FakeAppStream(_fleet(), errors={"describe_fleets": _client_error("AccessDenied")}),
                "cannot confirm fleet cad is usable",
            ),
            (FakeAppStream(None), "cannot confirm"),
        ],
    )
    def test_an_unusable_fleet_is_refused_before_any_url(
        self, client: FakeAppStream, message: str
    ) -> None:
        config = _config()
        with pytest.raises(wsa.WorkspacesApplicationsError, match=message):
            wsa.connect(config, config["fleets"][0], _factory(client))
        assert client.called("create_streaming_url") == []

    @pytest.mark.parametrize(
        ("code", "hint"),
        [
            ("ResourceNotAvailableException", True),
            ("InsufficientCapacityError", True),
            ("OperationNotPermittedException", False),
        ],
    )
    def test_an_api_refusal_is_reported_and_no_other_fleet_is_tried(
        self, code: str, hint: bool
    ) -> None:
        client = FakeAppStream(_fleet(), errors={"create_streaming_url": _client_error(code)})
        config = _config(_entry(), _entry(stack="backup"))
        with pytest.raises(wsa.WorkspacesApplicationsError, match=code) as excinfo:
            wsa.connect(config, config["fleets"][0], _factory(client))
        assert ("does not try another fleet" in str(excinfo.value)) is hint
        assert len(client.called("create_streaming_url")) == 1

    def test_a_client_or_sts_failure_is_reported(self) -> None:
        config = _config()

        def broken(service: str, region: str) -> Any:
            raise EndpointConnectionError(endpoint_url="https://sts.us-east-1.amazonaws.com")

        with pytest.raises(wsa.WorkspacesApplicationsError, match="cannot reach"):
            wsa.connect(config, config["fleets"][0], broken)
        sts_down = FakeAppStream(
            _fleet(), errors={"get_caller_identity": _client_error("ExpiredToken")}
        )
        with pytest.raises(wsa.WorkspacesApplicationsError, match="ExpiredToken"):
            wsa.connect(config, config["fleets"][0], _factory(sts_down))

    def test_a_caller_without_a_derivable_user_id_is_refused(self) -> None:
        client = FakeAppStream(_fleet(), caller="arn:aws:iam::111122223333:root")
        config = _config()
        with pytest.raises(wsa.WorkspacesApplicationsError, match="derive"):
            wsa.connect(config, config["fleets"][0], _factory(client))
        assert client.called("create_streaming_url") == []

    def test_render_connect_puts_the_url_on_its_own_line(self) -> None:
        config = _config()
        result = wsa.connect(config, config["fleets"][0], _factory(FakeAppStream(_fleet())))
        lines = wsa.render_connect(result).splitlines()
        assert lines[0] == "URL issued; capacity not reserved."
        assert URL in lines and "bearer link" in lines[2]
        assert result["session_fit_at_issue"] == wsa.FIT_AVAILABLE_NOW
        assert wsa.NO_CAPACITY_AT_ISSUE not in "\n".join(lines)

    def test_render_connect_warns_when_no_capacity_showed_at_issue(self) -> None:
        config = _config()
        client = FakeAppStream(_fleet(available=0))
        result = wsa.connect(config, config["fleets"][0], _factory(client))
        assert result["session_fit_at_issue"] == wsa.FIT_NONE
        lines = wsa.render_connect(result).splitlines()
        assert lines[0] == "URL issued; capacity not reserved."
        assert lines[lines.index(URL) + 1] == "  - " + wsa.NO_CAPACITY_AT_ISSUE

    def test_render_connect_does_not_warn_on_a_reconnect_at_capacity(self) -> None:
        config = _config()
        client = FakeAppStream(_fleet(available=0), sessions=[{"Id": "s-1"}])
        result = wsa.connect(config, config["fleets"][0], _factory(client))
        assert result["session_fit_at_issue"] == wsa.FIT_NONE
        assert result["existing_session"] is True
        text = wsa.render_connect(result)
        assert wsa.NO_CAPACITY_AT_ISSUE not in text and "reconnects to it" in text


# ---------------------------------------------------------------------------
# The command group
# ---------------------------------------------------------------------------


class TestCommands:
    @pytest.fixture
    def allowlist(self, tmp_path: Path) -> str:
        path = tmp_path / "fleets.json"
        path.write_text(
            json.dumps({"fleets": [_entry(), _entry(stack="two"), _entry(region="eu-west-1")]}),
            encoding="utf-8",
        )
        return str(path)

    @pytest.fixture
    def client(self, monkeypatch: pytest.MonkeyPatch) -> FakeAppStream:
        fake = FakeAppStream(_fleet(), stacks=[["cad-stack", "two"]])
        monkeypatch.setattr(workspaces_cmd, "_client_factory", _factory(fake))
        return fake

    def test_capacity_table_and_json(self, allowlist: str, client: FakeAppStream) -> None:
        result = CliRunner().invoke(cli, ["workspaces", "capacity", "--config", allowlist])
        assert result.exit_code == 0, result.output
        assert "WorkSpaces Applications capacity" in result.output
        result = CliRunner().invoke(
            cli, ["-o", "json", "workspaces", "capacity", "--config", allowlist, "-r", "us-east-1"]
        )
        assert result.exit_code == 0, result.output
        document = json.loads(result.output)
        assert len(document["fleets"]) == 2 and document["capacity_reserved"] is False

    def test_capacity_with_no_match_or_no_config_fails(
        self, allowlist: str, client: FakeAppStream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result = CliRunner().invoke(
            cli, ["workspaces", "capacity", "--config", allowlist, "-a", "nope"]
        )
        assert result.exit_code == 1 and "no allowlisted fleet" in result.output
        monkeypatch.delenv(wsa.CONFIG_ENV, raising=False)
        result = CliRunner().invoke(cli, ["workspaces", "capacity"])
        assert result.exit_code == 1 and "not configured" in result.output

    def test_connect_prints_the_url_on_stdout(self, allowlist: str, client: FakeAppStream) -> None:
        args = ["workspaces", "connect", "--config", allowlist, "-f", "cad", "-s", "cad-stack"]
        result = CliRunner().invoke(cli, [*args, "-r", "us-east-1"])
        assert result.exit_code == 0, result.output
        assert "URL issued; capacity not reserved." in result.output and URL in result.output
        result = CliRunner().invoke(cli, ["-o", "json", *args, "-r", "us-east-1"])
        assert json.loads(result.output)["streaming_url"] == URL

    def test_connect_needs_exactly_one_allowlisted_fleet(
        self, allowlist: str, client: FakeAppStream
    ) -> None:
        base = ["workspaces", "connect", "--config", allowlist]
        result = CliRunner().invoke(cli, [*base, "-f", "other"])
        assert result.exit_code == 1 and "is not allowlisted" in result.output
        result = CliRunner().invoke(cli, [*base, "-f", "cad"])
        assert result.exit_code == 1 and "allowlisted 3 times" in result.output
        assert client.called("create_streaming_url") == []

    def test_connect_reports_a_refusal(self, allowlist: str, client: FakeAppStream) -> None:
        client.errors["create_streaming_url"] = _client_error("ResourceNotAvailableException")
        result = CliRunner().invoke(
            cli,
            [
                "workspaces",
                "connect",
                "--config",
                allowlist,
                "-f",
                "cad",
                "-s",
                "two",
                "-r",
                "us-east-1",
            ],
        )
        assert result.exit_code == 1 and "ResourceNotAvailableException" in result.output

    def test_connect_help_says_iam_cannot_restrict_the_user_id(self) -> None:
        result = CliRunner().invoke(cli, ["workspaces", "connect", "--help"])
        assert result.exit_code == 0
        assert "IAM cannot restrict the user ID" in " ".join(result.output.split())

    def test_every_help_example_parses(self) -> None:
        for command in (workspaces_cmd.workspaces_capacity, workspaces_cmd.workspaces_connect):
            for line in (command.help or "").splitlines():
                if line.strip().startswith("gco "):
                    result = CliRunner().invoke(cli, [*shlex.split(line.strip())[1:], "--help"])
                    assert result.exit_code == 0, (line, result.output)

    def test_the_client_factory_is_boto3(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[tuple[str, str]] = []
        monkeypatch.setattr("boto3.client", lambda s, region_name: seen.append((s, region_name)))
        workspaces_cmd._client_factory("appstream", "us-east-1")
        assert seen == [("appstream", "us-east-1")]


# ---------------------------------------------------------------------------
# Scope boundaries (docs/adr/0007-workspaces-applications-cli-only.md)
# ---------------------------------------------------------------------------


def _imports_module(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names = {alias.name for alias in node.names}
            if (node.module or "").endswith("workspaces_applications") or (
                "workspaces_applications" in names
            ):
                return True
        if isinstance(node, ast.Import) and any(
            alias.name.endswith("workspaces_applications") for alias in node.names
        ):
            return True
    return False


def test_only_the_command_group_imports_the_module() -> None:
    importers = sorted(
        str(path.relative_to(ROOT))
        for top in ("cli", "gco", "gco_mcp", "lambda", "scripts")
        for path in (ROOT / top).rglob("*.py")
        if "-build" not in str(path) and _imports_module(path)
    )
    assert importers == ["cli/commands/workspaces_cmd.py"]


#: An appstream client built anywhere (``boto3.client("appstream", ...)``, a
#: session's ``.client("appstream")``, a factory called with the service name).
_APPSTREAM_CLIENT = re.compile(r"""\(\s*["']appstream["']""")


def test_no_region_ranking_backend_and_no_deployed_code() -> None:
    assert "workspaces" not in BACKENDS and "appstream" not in BACKENDS
    deployed = [
        str(path.relative_to(ROOT))
        for top in ("gco", "gco_mcp", "lambda")
        for path in (ROOT / top).rglob("*.py")
        if "-build" not in str(path) and _APPSTREAM_CLIENT.search(path.read_text(encoding="utf-8"))
    ]
    assert deployed == []
    # The pattern does find the CLI module's clients, so the check above is not vacuous.
    assert _APPSTREAM_CLIENT.search((ROOT / "cli" / "workspaces_applications.py").read_text())
