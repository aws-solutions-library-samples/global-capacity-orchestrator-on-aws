"""`gco quotas` (cli/commands/quotas_cmd.py) through Click, against an in-memory AWS.

`list` reads the EC2 quotas in each regional Region and each Bedrock model's
quota in the Region its feature calls from, as tables or one JSON document,
and warns about a Region it cannot read. `request` refuses conflicting
options and a prompt nobody can answer before any AWS call, plans each
Region, asks, submits, and exits 1 for a Region it could not request in.
`history` and `search` read and filter.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from click.testing import CliRunner, Result

from cli.commands import quotas_cmd
from cli.main import cli
from cli.quotas import QuotaService
from tests._quotas_fakes import (
    KIMI,
    OPUS,
    TITAN,
    FakeQuotaAws,
    add_bedrock_quotas,
    add_instance_quotas,
)

#: The regional Regions the tests' cdk.json deploys.
REGIONS = ["us-east-1", "us-west-2"]


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> FakeQuotaAws:
    """Every EC2 quota in both Regions, the Bedrock models' quotas in us-east-1."""
    fake = FakeQuotaAws()
    for region in REGIONS:
        add_instance_quotas(fake, region)
    add_bedrock_quotas(fake, "us-east-1")
    monkeypatch.setattr(quotas_cmd, "_quota_service", lambda: QuotaService(fake.factory))
    monkeypatch.setattr(quotas_cmd, "_load_cdk_json", lambda: {"regional": list(REGIONS)})
    monkeypatch.setenv("GCO_DEFAULT_REGION", "us-east-1")
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "GCO_MISSION_BEDROCK_REGION"):
        monkeypatch.delenv(name, raising=False)
    return fake


def _gco(runner: CliRunner, *args: str, input: str | None = None) -> Result:
    return runner.invoke(cli, list(args), input=input)


def _json(result: Result) -> Any:
    return json.loads(result.stdout)


def _requests_sent(aws: FakeQuotaAws) -> list[tuple[str, dict[str, Any]]]:
    return [(c.region, c.params) for c in aws.calls if c.operation == "RequestServiceQuotaIncrease"]


class TestList:
    def test_the_tables_show_each_region_s_ec2_quotas_and_each_model_s_quota(
        self, runner: CliRunner, aws: FakeQuotaAws
    ) -> None:
        aws.add_request("us-east-1", "ec2", "L-DB2E81BA", 1024, "PENDING")
        result = _gco(runner, "quotas", "list")
        assert result.exit_code == 0, result.output
        lines = result.stdout.splitlines()
        assert "  EC2 instance quotas, in vCPUs" in lines
        g_rows = [line.split() for line in lines if line.split()[1:2] == ["g"]]
        assert [row[:5] for row in g_rows] == [
            ["us-east-1", "g", "64", "0", "-"],
            ["us-west-2", "g", "64", "0", "-"],
        ]
        assert "1,024 (PENDING)" in next(line for line in lines if " g " in line)
        assert "  Bedrock tokens-per-minute quotas, for the models GCO's features call" in lines
        opus = next(line for line in lines if OPUS in line)
        assert opus.split()[:4] == ["us-east-1", OPUS, "30,000,000", "30,000,000"]
        assert opus.endswith("Mission, capacity advisor, autopilot (Claude Code)")
        assert f"{TITAN} (not adjustable)" in result.stdout
        assert (
            "Raise one with: gco quotas request <ALIAS or MODEL> --value N -r REGION"
            in result.stdout
        )
        assert result.stderr == ""

    def test_json_is_one_document_with_every_row(
        self, runner: CliRunner, aws: FakeQuotaAws
    ) -> None:
        result = _gco(runner, "--output", "json", "quotas", "list")
        assert result.exit_code == 0, result.output
        document = _json(result)
        assert document["errors"] == []
        rows = document["quotas"]
        assert len(rows) == 2 * 10 + 4
        kimi = next(row for row in rows if row["alias"] == KIMI)
        assert (kimi["region"], kimi["value"], kimi["used_by"]) == (
            "us-east-1",
            10_000_000.0,
            ["autopilot (OpenCode)"],
        )

    def test_service_reads_one_service_only(self, runner: CliRunner, aws: FakeQuotaAws) -> None:
        result = _gco(runner, "--output", "json", "quotas", "list", "--service", "ec2")
        assert {row["service_code"] for row in _json(result)["quotas"]} == {"ec2"}
        assert "GetFoundationModel" not in aws.operations()
        aws.calls.clear()
        result = _gco(runner, "--output", "json", "quotas", "list", "--service", "bedrock")
        assert {row["service_code"] for row in _json(result)["quotas"]} == {"bedrock"}
        assert "GetServiceQuota" not in aws.operations()

    def test_regions_read_both_services_there(self, runner: CliRunner, aws: FakeQuotaAws) -> None:
        result = _gco(
            runner, "--output", "json", "quotas", "list", "-r", "US-WEST-2", "-r", "us-west-2"
        )
        assert result.exit_code == 0, result.output
        rows = _json(result)["quotas"]
        assert {row["region"] for row in rows} == {"us-west-2"}
        # No Bedrock quotas there: each model's row says so, and so does stderr.
        bedrock = [row for row in rows if row["service_code"] == "bedrock"]
        assert len(bedrock) == 4
        assert all(row["error"] for row in bedrock)
        assert f"{OPUS} in us-west-2: Service Quotas has no" in result.stderr

    def test_each_model_is_read_where_its_feature_calls_it(
        self, runner: CliRunner, aws: FakeQuotaAws, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GCO_MISSION_BEDROCK_REGION", "us-west-2")
        add_bedrock_quotas(aws, "us-west-2")
        result = _gco(runner, "--output", "json", "quotas", "list", "--service", "bedrock")
        placed = {(row["region"], row["alias"]): row["used_by"] for row in _json(result)["quotas"]}
        assert placed[("us-west-2", OPUS)] == ["Mission"]
        assert placed[("us-east-1", OPUS)] == ["capacity advisor", "autopilot (Claude Code)"]

    def test_a_region_it_cannot_read_is_a_warning(
        self, runner: CliRunner, aws: FakeQuotaAws
    ) -> None:
        aws.fail(
            "ListRequestedServiceQuotaChangeHistory", "AccessDeniedException", region="us-west-2"
        )
        result = _gco(runner, "quotas", "list", "--service", "ec2")
        assert result.exit_code == 0, result.output
        assert "us-west-2" not in result.stdout
        assert (
            "Could not read the ec2 quotas in us-west-2: AccessDeniedException: AccessDeniedException"
            in result.stderr
        )

    def test_no_region_it_can_read_exits_1_after_the_document(
        self, runner: CliRunner, aws: FakeQuotaAws
    ) -> None:
        aws.fail("ListRequestedServiceQuotaChangeHistory", "AccessDeniedException")
        result = _gco(runner, "--output", "json", "quotas", "list")
        assert result.exit_code == 1
        document = _json(result)
        assert document["quotas"] == []
        assert len(document["errors"]) == 3
        assert "✗ Could not read the quotas in any Region" in result.stderr

    @pytest.mark.parametrize("cdk_regions", [{}, {"regional": "us-west-2"}, {"regional": [""]}])
    def test_without_regional_regions_the_default_region_is_read(
        self,
        runner: CliRunner,
        aws: FakeQuotaAws,
        monkeypatch: pytest.MonkeyPatch,
        cdk_regions: dict[str, Any],
    ) -> None:
        monkeypatch.setattr(quotas_cmd, "_load_cdk_json", lambda: cdk_regions)
        result = _gco(runner, "--output", "json", "quotas", "list", "--service", "ec2")
        assert {row["region"] for row in _json(result)["quotas"]} == {"us-east-1"}

    def test_only_bedrock_shows_only_its_table(self, runner: CliRunner, aws: FakeQuotaAws) -> None:
        result = _gco(runner, "quotas", "list", "--service", "bedrock")
        assert result.exit_code == 0, result.output
        assert "EC2 instance quotas" not in result.stdout
        assert "Bedrock tokens-per-minute quotas" in result.stdout

    def test_a_name_that_is_not_a_region_is_refused(
        self, runner: CliRunner, aws: FakeQuotaAws
    ) -> None:
        result = _gco(runner, "quotas", "list", "-r", "nowhere")
        assert result.exit_code == 2
        assert "'nowhere' is not an AWS Region name" in result.output
        assert aws.calls == []


class TestRequest:
    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (["g"], "Pass the quota's new value with --value (or --instances)"),
            (
                ["g", "--value", "5", "--instances", "2", "-i", "p5"],
                "Pass --value or --instances, not both",
            ),
            (["--instances", "2"], "--instances goes with --instance-type"),
            (["foo", "--value", "3"], "'foo' is not a quota GCO knows"),
            (["g", "--spot", "--value", "3"], "--spot goes with --instance-type"),
            (
                ["-i", "x2idn.16xlarge", "--value", "3"],
                "is not in an instance class GCO's NodePools launch",
            ),
        ],
    )
    def test_a_request_it_cannot_make_is_refused_before_any_call(
        self, runner: CliRunner, aws: FakeQuotaAws, args: list[str], message: str
    ) -> None:
        result = _gco(runner, "quotas", "request", *args, "-y")
        assert result.exit_code == 2
        assert message in result.stderr
        assert aws.calls == []

    def test_without_a_terminal_it_needs_yes_or_dry_run(
        self, runner: CliRunner, aws: FakeQuotaAws
    ) -> None:
        result = _gco(runner, "quotas", "request", "g", "--value", "1024")
        assert result.exit_code == 2
        assert "stdin is not a terminal, so it cannot be confirmed; pass --yes" in result.stderr
        assert aws.calls == []

    def test_a_dry_run_plans_every_regional_region_and_sends_nothing(
        self, runner: CliRunner, aws: FakeQuotaAws
    ) -> None:
        aws.applied[("us-west-2", "ec2", "L-DB2E81BA")]["Value"] = 2048
        result = _gco(runner, "quotas", "request", "g", "--value", "1024", "--dry-run")
        assert result.exit_code == 0, result.output
        rows = [
            line.split() for line in result.stdout.splitlines() if "Running On-Demand G" in line
        ]
        assert [(row[0], row[-5], row[-4], row[-2:]) for row in rows] == [
            ("us-east-1", "64", "1,024", ["would", "request"]),
            ("us-west-2", "2,048", "1,024", ["already", "enough"]),
        ]
        assert "us-west-2: the quota is already 2,048" in result.stdout
        assert "Dry run: nothing was requested" in result.stdout
        assert _requests_sent(aws) == []

    def test_a_dry_run_in_json_is_one_document(self, runner: CliRunner, aws: FakeQuotaAws) -> None:
        result = _gco(
            runner, "--output", "json", "quotas", "request", "trn", "--value", "512", "--dry-run"
        )
        assert result.exit_code == 0, result.output
        document = _json(result)
        assert document["dry_run"] is True
        assert [(r["region"], r["quota_code"], r["outcome"]) for r in document["requests"]] == [
            ("us-east-1", "L-2C3B7624", "ready"),
            ("us-west-2", "L-2C3B7624", "ready"),
        ]

    def test_yes_requests_each_ready_region(self, runner: CliRunner, aws: FakeQuotaAws) -> None:
        aws.applied[("us-west-2", "ec2", "L-DB2E81BA")]["Value"] = 2048
        result = _gco(runner, "quotas", "request", "g", "--value", "1024", "-y")
        assert result.exit_code == 0, result.output
        assert _requests_sent(aws) == [
            ("us-east-1", {"ServiceCode": "ec2", "QuotaCode": "L-DB2E81BA", "DesiredValue": 1024.0})
        ]
        request_id = aws.requests["us-east-1"][-1]["Id"]
        assert "requested (PENDING)" in result.stdout
        assert f"us-east-1: request {request_id}" in result.stdout
        assert "Follow the requests with: gco quotas history -r us-east-1" in result.stdout

    def test_a_quota_already_that_high_everywhere_needs_no_request(
        self, runner: CliRunner, aws: FakeQuotaAws
    ) -> None:
        result = _gco(runner, "quotas", "request", "g", "--value", "32", "-y")
        assert result.exit_code == 0, result.output
        assert result.stdout.count("already enough") == 2
        assert "Follow the requests" not in result.stdout
        assert _requests_sent(aws) == []

    def test_the_prompt_shows_the_plan_and_yes_sends_it(
        self, runner: CliRunner, aws: FakeQuotaAws, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(quotas_cmd, "_stdin_is_interactive", lambda: True)
        result = _gco(runner, "quotas", "request", "g", "--value", "1024", input="y\n")
        assert result.exit_code == 0, result.output
        before, prompt, after = result.stdout.partition(
            "Request 1,024 vCPUs for Running On-Demand G and VT instances in us-east-1, "
            "us-west-2? [y/N]: "
        )
        assert prompt
        assert before.count("will request") == 2
        assert after.count("requested (PENDING)") == 2
        assert len(_requests_sent(aws)) == 2

    def test_a_declined_prompt_sends_nothing(
        self, runner: CliRunner, aws: FakeQuotaAws, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(quotas_cmd, "_stdin_is_interactive", lambda: True)
        result = _gco(runner, "quotas", "request", "g", "--value", "1024", input="n\n")
        assert result.exit_code == 1
        assert "Aborted!" in result.output
        assert _requests_sent(aws) == []

    def test_with_json_output_the_plan_and_prompt_go_to_stderr(
        self, runner: CliRunner, aws: FakeQuotaAws, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(quotas_cmd, "_stdin_is_interactive", lambda: True)
        result = _gco(
            runner,
            "--output",
            "json",
            "quotas",
            "request",
            "g",
            "--value",
            "1024",
            "-r",
            "us-east-1",
            input="y\n",
        )
        assert result.exit_code == 0, result.output
        assert [r["outcome"] for r in _json(result)["requests"]] == ["submitted"]
        assert "will request" in result.stderr
        assert (
            "Request 1,024 vCPUs for Running On-Demand G and VT instances in us-east-1?"
            in result.stderr
        )

    def test_instances_make_room_for_that_many_of_the_type(
        self, runner: CliRunner, aws: FakeQuotaAws
    ) -> None:
        aws.vcpus[("us-east-1", "p5.48xlarge")] = 192
        result = _gco(
            runner,
            "--output",
            "json",
            "quotas",
            "request",
            "-i",
            "p5",
            "--instances",
            "2",
            "-r",
            "us-east-1",
            "--dry-run",
        )
        assert result.exit_code == 0, result.output
        [plan] = _json(result)["requests"]
        assert (plan["quota_code"], plan["desired_value"], plan["outcome"]) == (
            "L-417A185B",
            384.0,
            "ready",
        )

    def test_a_spot_instance_type_raises_its_spot_quota(
        self, runner: CliRunner, aws: FakeQuotaAws
    ) -> None:
        result = _gco(
            runner,
            "--output",
            "json",
            "quotas",
            "request",
            "-i",
            "g6e.12xlarge",
            "--spot",
            "--value",
            "512",
            "-r",
            "us-east-1",
            "--dry-run",
        )
        assert _json(result)["requests"][0]["quota_code"] == "L-3819A6DF"

    def test_an_instance_type_ec2_does_not_offer_exits_1(
        self, runner: CliRunner, aws: FakeQuotaAws
    ) -> None:
        result = _gco(runner, "quotas", "request", "-i", "p9.48xlarge", "--instances", "1", "-y")
        assert result.exit_code == 1
        assert (
            "Could not read the vCPUs of p9.48xlarge: EC2 offers no p9.48xlarge in us-east-1, "
            "us-west-2" in result.stderr
        )

    def test_more_vcpus_than_service_quotas_takes_is_refused(
        self, runner: CliRunner, aws: FakeQuotaAws
    ) -> None:
        aws.vcpus[("us-east-1", "p5.48xlarge")] = 10**9
        result = _gco(runner, "quotas", "request", "-i", "p5.48xlarge", "--instances", "11", "-y")
        assert result.exit_code == 2
        assert "11 x 1000000000 vCPUs is more than Service Quotas accepts" in result.stderr

    def test_a_region_it_could_not_request_in_exits_1(
        self, runner: CliRunner, aws: FakeQuotaAws
    ) -> None:
        result = _gco(runner, "quotas", "request", TITAN, "--value", "600000", "-y")
        assert result.exit_code == 1
        assert "us-east-1: AWS does not take increase requests for this quota" in result.stdout
        assert "✗ Could not request the increase in us-east-1; see why above" in result.stderr

    def test_a_refused_submission_exits_1_with_the_advice(
        self, runner: CliRunner, aws: FakeQuotaAws
    ) -> None:
        aws.fail("RequestServiceQuotaIncrease", "AccessDeniedException", message="denied")
        result = _gco(runner, "quotas", "request", "g", "--value", "1024", "-r", "us-east-1", "-y")
        assert result.exit_code == 1
        assert "iam:CreateServiceLinkedRole" in result.stdout
        assert "Could not request the increase in us-east-1" in result.stderr

    @pytest.mark.parametrize(
        ("model", "environment", "regions"),
        [
            (KIMI, {}, ["us-east-1"]),
            (OPUS, {"GCO_MISSION_BEDROCK_REGION": "us-west-2"}, ["us-west-2", "us-east-1"]),
            (KIMI, {"AWS_REGION": "eu-west-1"}, ["eu-west-1"]),
            ("us.acme.model-1", {"AWS_DEFAULT_REGION": "ap-south-1"}, ["ap-south-1"]),
        ],
    )
    def test_a_bedrock_model_is_requested_where_gco_calls_it(
        self,
        runner: CliRunner,
        aws: FakeQuotaAws,
        monkeypatch: pytest.MonkeyPatch,
        model: str,
        environment: dict[str, str],
        regions: list[str],
    ) -> None:
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        result = _gco(
            runner, "--output", "json", "quotas", "request", model, "--value", "2e7", "--dry-run"
        )
        assert [r["region"] for r in _json(result)["requests"]] == regions

    def test_a_quota_code_with_its_service(self, runner: CliRunner, aws: FakeQuotaAws) -> None:
        aws.add_quota("us-east-1", "ec2", "L-0263D0A3", "EC2-VPC Elastic IPs", 5, default=5)
        result = _gco(
            runner,
            "--output",
            "json",
            "quotas",
            "request",
            "L-0263D0A3",
            "--service-code",
            "ec2",
            "--value",
            "20",
            "-r",
            "us-east-1",
            "--dry-run",
        )
        [plan] = _json(result)["requests"]
        assert (plan["quota_name"], plan["current_value"], plan["unit"], plan["outcome"]) == (
            "EC2-VPC Elastic IPs",
            5.0,
            "",
            "ready",
        )


class TestHistory:
    @pytest.fixture
    def requests(self, aws: FakeQuotaAws) -> dict[str, str]:
        return {
            "approved": aws.add_request(
                "us-east-1", "ec2", "L-DB2E81BA", 128, "APPROVED", hours_ago=9, name="G"
            ),
            "case": aws.add_request(
                "us-west-2", "bedrock", "L-KIMI", 1e7, "CASE_OPENED", hours_ago=1, case_id="99"
            ),
            "pending": aws.add_request(
                "us-east-1", "ec2", "L-417A185B", 384, "PENDING", hours_ago=3
            ),
            "denied": aws.add_request(
                "us-west-2", "ec2", "L-417A185B", 9999, "DENIED", hours_ago=5
            ),
        }

    def test_the_table_is_newest_first_across_regions(
        self, runner: CliRunner, requests: dict[str, str]
    ) -> None:
        result = _gco(runner, "quotas", "history")
        assert result.exit_code == 0, result.output
        rows = [line.split() for line in result.stdout.splitlines() if "req-" in line]
        assert [row[-1] for row in rows] == [
            requests["case"],
            requests["pending"],
            requests["denied"],
            requests["approved"],
        ]
        assert rows[0][:3] == ["2026-12-01", "11:00", "us-west-2"]
        assert rows[0][-4:-1] == ["10,000,000", "CASE_OPENED", "99"]

    def test_open_status_and_service_filters(
        self, runner: CliRunner, requests: dict[str, str]
    ) -> None:
        def ids(*args: str) -> list[str]:
            result = _gco(runner, "--output", "json", "quotas", "history", *args)
            assert result.exit_code == 0, result.output
            return [r["request_id"] for r in _json(result)["requests"]]

        assert ids("--open") == [requests["case"], requests["pending"]]
        assert ids("--status", "denied", "--status", "APPROVED") == [
            requests["denied"],
            requests["approved"],
        ]
        assert ids("--open", "--service-code", "ec2", "-r", "us-east-1") == [requests["pending"]]

    def test_the_regions_gco_calls_bedrock_from_are_read_too(
        self, runner: CliRunner, aws: FakeQuotaAws, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GCO_MISSION_BEDROCK_REGION", "eu-west-1")
        result = _gco(runner, "quotas", "history")
        assert result.exit_code == 0, result.output
        assert "No quota increase requests in us-east-1, us-west-2, eu-west-1" in result.stdout
        read = {
            c.region for c in aws.calls if c.operation == "ListRequestedServiceQuotaChangeHistory"
        }
        assert read == {"us-east-1", "us-west-2", "eu-west-1"}

    def test_a_region_it_cannot_read_is_a_warning(
        self, runner: CliRunner, aws: FakeQuotaAws, requests: dict[str, str]
    ) -> None:
        aws.fail(
            "ListRequestedServiceQuotaChangeHistory", "AccessDeniedException", region="us-west-2"
        )
        result = _gco(runner, "--output", "json", "quotas", "history")
        assert result.exit_code == 0, result.output
        document = _json(result)
        assert {r["region"] for r in document["requests"]} == {"us-east-1"}
        assert document["errors"] == [
            {"region": "us-west-2", "error": "AccessDeniedException: AccessDeniedException"}
        ]
        assert "Could not read the requests in us-west-2" in result.stderr

    def test_no_region_it_can_read_exits_1(self, runner: CliRunner, aws: FakeQuotaAws) -> None:
        aws.fail("ListRequestedServiceQuotaChangeHistory", "AccessDeniedException")
        result = _gco(runner, "quotas", "history", "-r", "us-east-1")
        assert result.exit_code == 1
        assert "✗ Could not read the requests in any Region" in result.stderr


class TestSearch:
    def test_the_table_has_the_codes_to_request(self, runner: CliRunner, aws: FakeQuotaAws) -> None:
        aws.add_quota("us-east-1", "ec2", "L-0263D0A3", "EC2-VPC Elastic IPs", 5, default=5)
        result = _gco(runner, "quotas", "search", "ec2", "elastic ip")
        assert result.exit_code == 0, result.output
        [row] = [
            line.split()
            for line in result.stdout.splitlines()
            if "L-0263D0A3" in line and "Elastic" in line
        ]
        assert row == ["L-0263D0A3", "5", "5", "yes", "EC2-VPC", "Elastic", "IPs"]
        assert (
            "Raise one with: gco quotas request <CODE> --service-code ec2 --value N -r us-east-1"
            in result.stdout
        )

    def test_json_and_another_region(self, runner: CliRunner, aws: FakeQuotaAws) -> None:
        result = _gco(
            runner, "--output", "json", "quotas", "search", "ec2", "spot", "-r", "us-west-2"
        )
        assert result.exit_code == 0, result.output
        rows = _json(result)["quotas"]
        assert {row["region"] for row in rows} == {"us-west-2"}
        assert len(rows) == 5

    def test_nothing_found(self, runner: CliRunner, aws: FakeQuotaAws) -> None:
        result = _gco(runner, "quotas", "search", "ec2", "no such quota")
        assert result.exit_code == 0, result.output
        assert "No ec2 quota in us-east-1 has 'no such quota' in its name" in result.stdout

    def test_a_service_it_cannot_list_exits_1(self, runner: CliRunner, aws: FakeQuotaAws) -> None:
        aws.fail(
            "ListAWSDefaultServiceQuotas", "NoSuchResourceException", message="no such service"
        )
        result = _gco(runner, "quotas", "search", "nope", "x")
        assert result.exit_code == 1
        assert (
            "Could not list the nope quotas in us-east-1: NoSuchResourceException: no such service"
            in result.stderr
        )


@pytest.mark.parametrize(
    ("value", "text"),
    [(datetime(2026, 12, 1, 9, 30, tzinfo=UTC), "2026-12-01 09:30"), (None, "-"), ("soon", "soon")],
)
def test_times_read_as_minutes(value: Any, text: str) -> None:
    assert quotas_cmd._when(value) == text


def test_the_commands_read_through_a_default_quota_service() -> None:
    assert isinstance(quotas_cmd._quota_service(), QuotaService)
