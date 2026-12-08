"""Tests for ``gco stacks local-zones`` and the EC2 checks behind it (cli/local_zones.py).

Covers the EC2 helpers (a Region's Local Zones, the instance types a zone
offers, ``DescribeInstanceTypes`` in batches of 100 with the one-type-a-call
fallback, the gp3 dry run, the opt-in, and the wait for EC2 to answer after
it), every finding ``check_local_zone`` makes and the verdict they add up to,
and the four commands: ``list`` (the gp3 column, the disabled-block warning),
``check`` (table and JSON output, exit codes, ``--cidr`` for one zone only),
``add`` (each refusal before and after the opt-in, the confirmation, a failed
opt-in, EC2 not caught up yet, the cdk.json write) and ``remove``.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from cli.local_zones import (
    FAIL,
    OK,
    UNKNOWN,
    WARN,
    ZoneCheck,
    check_local_zone,
    describe_instance_types,
    describe_local_zones,
    instance_families,
    offered_instance_types,
    opt_in_zone_group,
    wait_for_opt_in,
    zone_supports_gp3,
    zone_verdict,
)
from tests._aws import client_error

REGION = "us-west-2"
ZONE = "us-west-2-lax-1a"
OTHER = "us-west-2-lax-1b"
GROUP = "us-west-2-lax-1"
CPU_POOL = f"local-zone-{ZONE}-cpu"
GPU_POOL = f"local-zone-{ZONE}-gpu"


def _zone(name: str = ZONE, status: str = "opted-in", zone_type: str = "local-zone") -> dict:
    return {"zone": name, "group": name[:-1], "opt_in_status": status, "type": zone_type}


def _record(name: str, architectures: tuple[str, ...] = ("x86_64",), gpu: str = "") -> dict:
    """An ``ec2:DescribeInstanceTypes`` record with the fields the NodePools are judged by."""
    record: dict[str, Any] = {
        "InstanceType": name,
        "ProcessorInfo": {"SupportedArchitectures": list(architectures)},
    }
    if gpu:
        record["GpuInfo"] = {"Gpus": [{"Manufacturer": gpu, "Count": 1}]}
    return record


RECORDS = {
    "c5.large": _record("c5.large"),
    "m5.large": _record("m5.large"),
    "g5.4xlarge": _record("g5.4xlarge", gpu="NVIDIA"),
    "t3.medium": _record("t3.medium"),
    "i3en.large": _record("i3en.large"),
}


def _cdk_json(tmp_path: Path, local_zones: Any = None, regional: list[str] | None = None) -> Path:
    context: dict[str, Any] = {
        "deployment_regions": {
            "global": "us-east-2",
            "api_gateway": "us-east-2",
            "monitoring": "us-east-2",
            "regional": regional if regional is not None else [REGION],
        }
    }
    if local_zones is not None:
        context["local_zones"] = local_zones
    path = tmp_path / "cdk.json"
    path.write_text(json.dumps({"app": "python3 app.py", "context": context}), encoding="utf-8")
    return path


def _block(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))["context"].get("local_zones")


def _invoke(*argv: str, input: str | None = None) -> Any:
    from cli.main import cli

    return CliRunner().invoke(cli, list(argv), input=input)


class TestEc2Helpers:
    def test_describe_lists_a_regions_local_zones_by_name(self) -> None:
        with patch("cli.local_zones.boto3") as boto3:
            ec2 = boto3.client.return_value
            ec2.describe_availability_zones.return_value = {
                "AvailabilityZones": [
                    {
                        "ZoneName": OTHER,
                        "GroupName": GROUP,
                        "OptInStatus": "opted-in",
                        "ZoneType": "local-zone",
                    },
                    {"ZoneName": ZONE},
                    {"GroupName": "nameless"},
                ]
            }
            zones = describe_local_zones(REGION)
            describe_local_zones(REGION, [ZONE])
        assert zones == [
            {"zone": ZONE, "group": "", "opt_in_status": "", "type": ""},
            {"zone": OTHER, "group": GROUP, "opt_in_status": "opted-in", "type": "local-zone"},
        ]
        boto3.client.assert_called_with("ec2", region_name=REGION)
        filters = [c.kwargs["Filters"] for c in ec2.describe_availability_zones.call_args_list]
        assert filters == [
            [{"Name": "zone-type", "Values": ["local-zone"]}],
            [{"Name": "zone-name", "Values": [ZONE]}],
        ]
        for call in ec2.describe_availability_zones.call_args_list:
            assert call.kwargs["AllAvailabilityZones"] is True

    def test_the_offered_instance_types_and_their_families(self) -> None:
        with patch("cli.local_zones.boto3") as boto3:
            ec2 = boto3.client.return_value
            ec2.get_paginator.return_value.paginate.return_value = [
                {
                    "InstanceTypeOfferings": [
                        {"InstanceType": "g5.xlarge"},
                        {"InstanceType": "c5.large"},
                        {"InstanceType": ""},
                    ]
                },
                {"InstanceTypeOfferings": [{"InstanceType": "g5.2xlarge"}, {}]},
                {"InstanceTypeOfferings": [{"InstanceType": "odd"}]},
                {},
            ]
            assert offered_instance_types(REGION, ZONE) == [
                "c5.large",
                "g5.2xlarge",
                "g5.xlarge",
                "odd",
            ]
            assert instance_families(REGION, ZONE) == ["c5", "g5"]
        ec2.get_paginator.assert_called_with("describe_instance_type_offerings")
        ec2.get_paginator.return_value.paginate.assert_called_with(
            LocationType="availability-zone",
            Filters=[{"Name": "location", "Values": [ZONE]}],
        )

    def test_instance_types_are_described_100_a_call(self) -> None:
        names = [f"m5.{index}xlarge" for index in range(150)]
        with patch("cli.local_zones.boto3") as boto3:
            ec2 = boto3.client.return_value
            ec2.describe_instance_types.side_effect = lambda InstanceTypes: {
                "InstanceTypes": [{"InstanceType": name} for name in InstanceTypes]
            }
            records = describe_instance_types(REGION, [*names, names[0]])
        assert sorted(records) == sorted(names)
        batches = [c.kwargs["InstanceTypes"] for c in ec2.describe_instance_types.call_args_list]
        assert [len(batch) for batch in batches] == [100, 50]
        assert batches[0] + batches[1] == sorted(names)

    def test_a_batch_ec2_refuses_is_asked_again_one_type_at_a_time(self) -> None:
        def describe(InstanceTypes: list[str]) -> dict[str, Any]:
            if "nope.large" in InstanceTypes:
                raise client_error("InvalidInstanceType", operation="DescribeInstanceTypes")
            return {"InstanceTypes": [RECORDS[name] for name in InstanceTypes]}

        with patch("cli.local_zones.boto3") as boto3:
            ec2 = boto3.client.return_value
            ec2.describe_instance_types.side_effect = describe
            records = describe_instance_types(REGION, ["nope.large", "c5.large", "g5.4xlarge"])
            alone = describe_instance_types(REGION, ["nope.large"])
        assert records == {"c5.large": RECORDS["c5.large"], "g5.4xlarge": RECORDS["g5.4xlarge"]}
        assert alone == {}
        batches = [c.kwargs["InstanceTypes"] for c in ec2.describe_instance_types.call_args_list]
        assert batches == [
            ["c5.large", "g5.4xlarge", "nope.large"],
            ["c5.large"],
            ["g5.4xlarge"],
            ["nope.large"],
            ["nope.large"],
        ]

    @pytest.mark.parametrize(
        "error",
        [client_error("UnauthorizedOperation", operation="DescribeInstanceTypes"), OSError("down")],
    )
    def test_any_other_describe_error_propagates(self, error: Exception) -> None:
        with patch("cli.local_zones.boto3") as boto3:
            boto3.client.return_value.describe_instance_types.side_effect = error
            with pytest.raises(type(error)):
                describe_instance_types(REGION, ["c5.large"])

    def test_the_gp3_dry_run_and_the_opt_in(self) -> None:
        with patch("cli.local_zones.boto3") as boto3:
            ec2 = boto3.client.return_value
            ec2.create_volume.side_effect = client_error(
                "DryRunOperation", operation="CreateVolume"
            )
            assert zone_supports_gp3(REGION, ZONE) is True
            ec2.create_volume.side_effect = client_error(
                "VolumeTypeNotAvailableInZone", operation="CreateVolume"
            )
            assert zone_supports_gp3(REGION, ZONE) is False
            opt_in_zone_group(REGION, GROUP)
        boto3.client.assert_called_with("ec2", region_name=REGION)
        ec2.create_volume.assert_called_with(
            AvailabilityZone=ZONE, VolumeType="gp3", Size=1, DryRun=True
        )
        ec2.modify_availability_zone_group.assert_called_once_with(
            GroupName=GROUP, OptInStatus="opted-in"
        )


class _Clock:
    """A ``time`` stand-in whose ``sleep`` moves ``monotonic`` on."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class TestWaitForOptIn:
    def test_waits_until_the_zone_is_opted_in_answers_gp3_and_offers_a_type(self) -> None:
        clock = _Clock()
        opted_in = [_zone()]
        with (
            patch("cli.local_zones.time", clock),
            patch(
                "cli.local_zones.describe_local_zones",
                side_effect=[[], [_zone(status="opting-in")], opted_in, opted_in, opted_in],
            ) as describe,
            patch("cli.local_zones.zone_supports_gp3", side_effect=[None, True, True]) as gp3,
            patch("cli.local_zones.offered_instance_types", side_effect=[[], ["c5.large"]]),
        ):
            assert wait_for_opt_in(REGION, ZONE) is True
        assert clock.sleeps == [15, 15, 15, 15]
        assert describe.call_args.args == (REGION, [ZONE])
        assert gp3.call_args.args == (REGION, ZONE)

    def test_gives_up_at_the_deadline(self) -> None:
        clock = _Clock()
        with (
            patch("cli.local_zones.time", clock),
            patch(
                "cli.local_zones.describe_local_zones",
                return_value=[_zone(status="not-opted-in")],
            ),
            patch("cli.local_zones.zone_supports_gp3", side_effect=AssertionError("not asked")),
        ):
            assert wait_for_opt_in(REGION, ZONE, timeout_seconds=40, poll_seconds=15) is False
        assert clock.sleeps == [15, 15, 15]


def _check(
    zone: str = ZONE,
    *,
    found: list[dict[str, str]] | None = None,
    gp3: bool | None = True,
    offered: tuple[str, ...] = ("c5.large", "g5.4xlarge", "t3.medium"),
    regional: tuple[str, ...] = (REGION,),
    configured: dict[str, str] | None = None,
    cidr: str | None = None,
    instance_types: tuple[str, ...] = (),
) -> tuple[list[ZoneCheck], SimpleNamespace]:
    """``check_local_zone`` against canned EC2 answers, with the EC2 helper mocks."""
    with (
        patch(
            "cli.local_zones.describe_local_zones",
            return_value=[_zone(zone)] if found is None else found,
        ),
        patch("cli.local_zones.zone_supports_gp3", return_value=gp3) as probe,
        patch("cli.local_zones.offered_instance_types", return_value=list(offered)),
        patch(
            "cli.local_zones.describe_instance_types",
            side_effect=lambda region, names: {n: RECORDS[n] for n in names if n in RECORDS},
        ) as describe_types,
    ):
        checks = check_local_zone(
            zone,
            regional=list(regional),
            configured=configured or {},
            cidr=cidr,
            instance_types=list(instance_types),
        )
    return checks, SimpleNamespace(gp3=probe, describe_types=describe_types)


def _by_check(checks: list[ZoneCheck]) -> dict[str, ZoneCheck]:
    return {finding.check: finding for finding in checks}


class TestCheckLocalZone:
    def test_a_name_that_is_not_a_local_zone_asks_ec2_nothing(self) -> None:
        with patch("cli.local_zones.describe_local_zones", side_effect=AssertionError("no call")):
            checks = check_local_zone("us-west-2a", regional=[REGION], configured={})
        assert checks == [
            ZoneCheck(
                "us-west-2a", "name", FAIL, "not a Local Zone name (such as us-west-2-lax-1a)"
            )
        ]
        assert zone_verdict(checks) == "not-ready"

    def test_a_ready_zone(self) -> None:
        checks, mocks = _check(offered=("c5.large", "g5.4xlarge", "t3.medium", "x9.new"))
        findings = _by_check(checks)
        assert [finding.check for finding in checks] == [
            "region",
            "zone",
            "opt_in",
            "gp3",
            "node_pools",
        ]
        assert {finding.status for finding in checks} == {OK}
        assert findings["zone"].detail == f"a Local Zone of {REGION} in zone group {GROUP}"
        assert findings["node_pools"].detail == f"{CPU_POOL}: c5; {GPU_POOL}: g5"
        assert mocks.describe_types.call_args.args == (
            REGION,
            ["c5.large", "g5.4xlarge", "t3.medium", "x9.new"],
        )
        assert zone_verdict(checks) == "ready"

    def test_an_undeployed_region_only_warns(self) -> None:
        checks, _ = _check(regional=("us-east-1",))
        region = _by_check(checks)["region"]
        assert region.status == WARN
        assert f"add it with 'gco stacks regions add {REGION}'" in region.detail
        assert zone_verdict(checks) == "ready"

    @pytest.mark.parametrize(
        ("found", "detail"),
        [
            ([], f"no zone of {REGION} has this name"),
            (
                [_zone(zone_type="wavelength-zone")],
                f"a wavelength-zone of {REGION}, not a Local Zone",
            ),
        ],
    )
    def test_a_missing_zone_or_another_kind_of_zone_fails(self, found: list, detail: str) -> None:
        checks, _ = _check(found=found)
        assert [(c.check, c.status) for c in checks] == [("region", OK), ("zone", FAIL)]
        assert checks[-1].detail == detail
        assert zone_verdict(checks) == "not-ready"

    @pytest.mark.parametrize(
        ("configured", "cidr", "status", "detail"),
        [
            ({ZONE: "10.0.240.0/20"}, None, OK, "10.0.240.0/20 fits the VPC and overlaps no"),
            ({ZONE: "10.0.240.0/20"}, "10.0.224.0/20", OK, "10.0.224.0/20 fits the VPC"),
            ({}, "10.0.4.0/24", FAIL, "must sit inside 10.0.128.0/17"),
            (
                {OTHER: "10.0.240.0/20"},
                "10.0.240.0/21",
                FAIL,
                f"overlaps 10.0.240.0/20 of {OTHER}",
            ),
        ],
    )
    def test_the_cidr_is_checked_with_the_other_zones(
        self, configured: dict[str, str], cidr: str | None, status: str, detail: str
    ) -> None:
        checks, _ = _check(configured=configured, cidr=cidr)
        finding = _by_check(checks)["cidr"]
        assert finding.status == status
        assert detail in finding.detail

    def test_without_a_cidr_there_is_no_cidr_finding(self) -> None:
        checks, _ = _check(configured={OTHER: "10.0.240.0/20"})
        assert "cidr" not in _by_check(checks)

    def test_without_the_opt_in_the_ec2_checks_are_unknown(self) -> None:
        checks, mocks = _check(found=[_zone(status="not-opted-in")], instance_types=("g5.4xlarge",))
        findings = _by_check(checks)
        assert findings["opt_in"].status == UNKNOWN
        assert f"not opted in to {GROUP}" in findings["opt_in"].detail
        for name in ("gp3", "node_pools", "instance_type:g5.4xlarge"):
            assert findings[name] == ZoneCheck(ZONE, name, UNKNOWN, "needs the opt-in")
        mocks.gp3.assert_not_called()
        mocks.describe_types.assert_not_called()
        assert zone_verdict(checks) == "unconfirmed"

    @pytest.mark.parametrize(
        ("gp3", "status", "detail", "verdict"),
        [
            (True, OK, "EC2 offers gp3 EBS volumes here", "ready"),
            (False, FAIL, "the zone offers no gp3 EBS volumes", "not-ready"),
            (None, UNKNOWN, "it needs ec2:CreateVolume", "unconfirmed"),
        ],
    )
    def test_gp3(self, gp3: bool | None, status: str, detail: str, verdict: str) -> None:
        checks, mocks = _check(gp3=gp3)
        finding = _by_check(checks)["gp3"]
        assert finding.status == status
        assert detail in finding.detail
        mocks.gp3.assert_called_once_with(REGION, ZONE)
        assert zone_verdict(checks) == verdict

    @pytest.mark.parametrize(
        ("offered", "status", "detail", "verdict"),
        [
            (("c5.large", "m5.large"), WARN, f"{CPU_POOL}: c5, m5; {GPU_POOL}: none", "ready"),
            (("g5.4xlarge",), WARN, f"{CPU_POOL}: none; {GPU_POOL}: g5", "ready"),
            (("t3.medium", "i3en.large"), FAIL, "offers no instance type either", "not-ready"),
            ((), FAIL, "c, m or r instances; NVIDIA GPU instances on x86", "not-ready"),
        ],
    )
    def test_the_node_pools(
        self, offered: tuple[str, ...], status: str, detail: str, verdict: str
    ) -> None:
        checks, _ = _check(offered=offered)
        finding = _by_check(checks)["node_pools"]
        assert finding.status == status
        assert detail in finding.detail
        assert zone_verdict(checks) == verdict

    def test_each_instance_type_asked_about(self) -> None:
        asked = ("g5.4xlarge", "nope.large", "m5.large", "t3.medium")
        checks, mocks = _check(instance_types=asked)
        findings = _by_check(checks)
        assert findings["instance_type:g5.4xlarge"] == ZoneCheck(
            ZONE, "instance_type:g5.4xlarge", OK, f"offered here and launched by {GPU_POOL}"
        )
        assert findings["instance_type:nope.large"].detail == "EC2 knows no such instance type"
        assert findings["instance_type:m5.large"].detail == "not offered in this zone"
        assert "neither Local Zone NodePool launches it" in (
            findings["instance_type:t3.medium"].detail
        )
        assert [findings[f"instance_type:{name}"].status for name in asked] == [
            OK,
            FAIL,
            FAIL,
            FAIL,
        ]
        assert mocks.describe_types.call_args.args == (
            REGION,
            ["c5.large", "g5.4xlarge", "t3.medium", *asked],
        )
        assert zone_verdict(checks) == "not-ready"

    @pytest.mark.parametrize(
        ("statuses", "verdict"),
        [
            ({}, "unconfirmed"),
            ({"zone": OK, "opt_in": OK, "gp3": OK, "node_pools": OK}, "ready"),
            ({"zone": OK, "opt_in": OK, "gp3": OK, "node_pools": WARN, "region": WARN}, "ready"),
            ({"zone": OK, "opt_in": OK, "gp3": UNKNOWN, "node_pools": OK}, "unconfirmed"),
            ({"zone": OK, "opt_in": OK, "gp3": OK}, "unconfirmed"),
            ({"zone": OK, "opt_in": OK, "gp3": OK, "node_pools": OK, "cidr": FAIL}, "not-ready"),
        ],
    )
    def test_the_verdict(self, statuses: dict[str, str], verdict: str) -> None:
        checks = [ZoneCheck(ZONE, name, status, "") for name, status in statuses.items()]
        assert zone_verdict(checks) == verdict

    def test_a_finding_is_a_row(self) -> None:
        assert ZoneCheck(ZONE, "gp3", OK, "fine").as_row() == {
            "zone": ZONE,
            "check": "gp3",
            "status": OK,
            "detail": "fine",
        }


def _list_row(zone: str, gp3: str, cidr: str = "", families: str = "", **extra: str) -> dict:
    row = {"region": REGION, "zone": zone, "group": zone[:-1], "opt_in_status": "opted-in"}
    return {**row, "gp3": gp3, "cidr": cidr, "instance_families": families, **extra}


class TestListCommand:
    @staticmethod
    def _run(path: Path, *argv: str, zones: Any, gp3: Any = (), families: Any = ()) -> Any:
        with (
            patch("cli.stacks.feature_toggles._find_cdk_json", return_value=path),
            patch("cli.local_zones.describe_local_zones", side_effect=zones) as describe,
            patch("cli.local_zones.zone_supports_gp3", side_effect=gp3) as probe,
            patch("cli.local_zones.instance_families", side_effect=families),
        ):
            result = _invoke(*argv)
        result.describe = describe
        result.probe = probe
        return result

    def test_each_zone_with_its_gp3_cidr_and_families(self, tmp_path: Path) -> None:
        path = _cdk_json(
            tmp_path, {"enabled": False, "zones": [{"zone": ZONE, "cidr": "10.0.240.0/20"}]}
        )
        listed = [_zone(), _zone(OTHER, "not-opted-in"), _zone("us-west-2-den-1a")]
        result = self._run(
            path,
            *("-o", "json", "stacks", "local-zones", "list"),
            zones=[listed],
            gp3=[True, False],
            families=[["c5", "g5"], ["t3"]],
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == [
            _list_row(ZONE, "yes", "10.0.240.0/20", "c5, g5"),
            _list_row(OTHER, "unknown", opt_in_status="not-opted-in"),
            _list_row("us-west-2-den-1a", "no", families="t3"),
        ]
        assert "local_zones.enabled is false" in result.output
        assert [c.args for c in result.probe.call_args_list] == [
            (REGION, ZONE),
            (REGION, "us-west-2-den-1a"),
        ]
        assert result.describe.call_args.args == (REGION,)

    def test_no_configured_zone_means_no_warning(self, tmp_path: Path) -> None:
        result = self._run(
            _cdk_json(tmp_path),
            *("stacks", "local-zones", "list"),
            zones=[[_zone(status="not-opted-in")]],
        )
        assert result.exit_code == 0, result.output
        assert "enabled is false" not in result.output
        assert ZONE in result.output

    def test_regions_named_and_a_failed_lookup(self, tmp_path: Path) -> None:
        result = self._run(
            _cdk_json(tmp_path),
            *("stacks", "local-zones", "list", "-r", "us-east-1"),
            zones=RuntimeError("denied"),
        )
        assert result.exit_code == 1
        assert "Failed to list Local Zones: denied" in result.output
        assert result.describe.call_args.args == ("us-east-1",)


def _findings(zone: str, *statuses: tuple[str, str]) -> list[ZoneCheck]:
    return [ZoneCheck(zone, check, status, f"{check} detail") for check, status in statuses]


READY = (("zone", OK), ("opt_in", OK), ("gp3", OK), ("node_pools", WARN))
UNCONFIRMED = (("zone", OK), ("opt_in", UNKNOWN), ("gp3", UNKNOWN), ("node_pools", UNKNOWN))
NOT_READY = (("zone", OK), ("opt_in", OK), ("gp3", FAIL), ("node_pools", OK))


class TestCheckCommand:
    @staticmethod
    def _run(path: Path, *argv: str, verdicts: dict[str, tuple[tuple[str, str], ...]]) -> Any:
        def check(zone: str, **_: Any) -> list[ZoneCheck]:
            return _findings(zone, *verdicts[zone])

        with (
            patch("cli.stacks.feature_toggles._find_cdk_json", return_value=path),
            patch("cli.local_zones.check_local_zone", side_effect=check) as check_zone,
        ):
            result = _invoke(*argv)
        result.check_zone = check_zone
        return result

    def test_ready_zones_exit_0_with_the_configured_cidrs(self, tmp_path: Path) -> None:
        path = _cdk_json(
            tmp_path, {"enabled": True, "zones": [{"zone": ZONE, "cidr": "10.0.240.0/20"}]}
        )
        result = self._run(
            path,
            *("stacks", "local-zones", "check", ZONE, OTHER, "-i", "g5.4xlarge", "-i", "c5.large"),
            verdicts={ZONE: READY, OTHER: READY},
        )
        assert result.exit_code == 0, result.output
        assert f"{ZONE}: ready for GCO" in result.output
        assert f"{OTHER}: ready for GCO" in result.output
        assert "node_pools detail" in result.output
        assert [c.args for c in result.check_zone.call_args_list] == [(ZONE,), (OTHER,)]
        assert result.check_zone.call_args.kwargs == {
            "regional": [REGION],
            "configured": {ZONE: "10.0.240.0/20"},
            "cidr": None,
            "instance_types": ["g5.4xlarge", "c5.large"],
        }

    def test_json_output_carries_each_verdict(self, tmp_path: Path) -> None:
        result = self._run(
            _cdk_json(tmp_path),
            *("-o", "json", "stacks", "local-zones", "check", ZONE, OTHER),
            verdicts={ZONE: READY, OTHER: UNCONFIRMED},
        )
        assert result.exit_code == 1
        assert json.loads(result.stdout) == [
            {
                "zone": ZONE,
                "verdict": "ready",
                "checks": [f.as_row() for f in _findings(ZONE, *READY)],
            },
            {
                "zone": OTHER,
                "verdict": "unconfirmed",
                "checks": [f.as_row() for f in _findings(OTHER, *UNCONFIRMED)],
            },
        ]
        assert f"{OTHER}: not confirmed; see the unknown checks" in result.output

    def test_a_failed_check_exits_1(self, tmp_path: Path) -> None:
        result = self._run(
            _cdk_json(tmp_path),
            *("stacks", "local-zones", "check", ZONE, "--cidr", "10.0.224.0/20"),
            verdicts={ZONE: NOT_READY},
        )
        assert result.exit_code == 1
        assert f"{ZONE}: will not work as checked; see the failed checks" in result.output
        assert result.check_zone.call_args.kwargs["cidr"] == "10.0.224.0/20"

    def test_a_cidr_checks_one_zone_only(self, tmp_path: Path) -> None:
        result = self._run(
            _cdk_json(tmp_path),
            *("stacks", "local-zones", "check", ZONE, OTHER, "--cidr", "10.0.224.0/20"),
            verdicts={},
        )
        assert result.exit_code == 2
        assert "--cidr checks one zone" in result.output
        result.check_zone.assert_not_called()

    def test_a_failed_lookup_is_reported(self, tmp_path: Path) -> None:
        with (
            patch("cli.stacks.feature_toggles._find_cdk_json", return_value=_cdk_json(tmp_path)),
            patch("cli.local_zones.check_local_zone", side_effect=RuntimeError("throttled")),
        ):
            result = _invoke("stacks", "local-zones", "check", ZONE)
        assert result.exit_code == 1
        assert "Failed to check Local Zones: throttled" in result.output

    def test_the_table_names_each_zone_once(self) -> None:
        from cli.commands.stacks_cmd import _local_zone_rows

        rows = _local_zone_rows([*_findings(ZONE, *READY[:2]), *_findings(OTHER, *READY[:1])])
        assert [row["zone"] for row in rows] == [ZONE, "", OTHER]
        assert [row["check"] for row in rows] == ["zone", "opt_in", "zone"]


def _add_run(
    path: Path,
    *argv: str,
    found: Any = None,
    checks: Any = None,
    settled: Any = True,
    opt_in: Any = None,
    input: str | None = None,
) -> Any:
    """``gco stacks local-zones add`` with EC2 mocked: ``checks`` are the successive findings."""
    with (
        patch("cli.stacks.feature_toggles._find_cdk_json", return_value=path),
        patch(
            "cli.local_zones.describe_local_zones",
            **(
                {"side_effect": found}
                if isinstance(found, Exception)
                else {"return_value": [_zone()] if found is None else found}
            ),
        ) as describe,
        patch(
            "cli.local_zones.check_local_zone",
            side_effect=checks if checks is not None else [_findings(ZONE, *READY)],
        ) as check_zone,
        patch("cli.local_zones.opt_in_zone_group", side_effect=opt_in) as opt_in_group,
        patch(
            "cli.local_zones.wait_for_opt_in",
            **(
                {"side_effect": settled}
                if isinstance(settled, Exception)
                else {"return_value": settled}
            ),
        ) as wait,
    ):
        result = _invoke("stacks", "local-zones", "add", *argv, input=input)
    result.describe = describe
    result.check_zone = check_zone
    result.opt_in = opt_in_group
    result.wait = wait
    return result


ENABLED = {"enabled": True, "zones": [{"zone": ZONE, "cidr": "10.0.240.0/20"}]}
NOT_OPTED_IN = [_zone(status="not-opted-in")]


class TestAddCommand:
    @pytest.mark.parametrize(
        ("argv", "local_zones", "message"),
        [
            (("us-west-2a",), None, "is not a Local Zone name"),
            (("us-east-1-atl-2a",), None, "gco stacks regions add us-east-1"),
            (
                (ZONE, "--cidr", "10.0.128.0/24"),
                ENABLED,
                "already in cdk.json local_zones with 10.0.240.0/20",
            ),
            (
                (ZONE, "-y"),
                {"enabled": True, "zones": [{"zone": OTHER, "cidr": "10.0.128.0/17"}]},
                "no free /20",
            ),
        ],
    )
    def test_refusals_before_ec2(
        self, tmp_path: Path, argv: tuple[str, ...], local_zones: Any, message: str
    ) -> None:
        path = _cdk_json(tmp_path, local_zones)
        before = path.read_text(encoding="utf-8")
        result = _add_run(path, *argv)
        assert result.exit_code == 1, result.output
        assert message in result.output
        result.describe.assert_not_called()
        result.check_zone.assert_not_called()
        assert path.read_text(encoding="utf-8") == before

    def test_a_listed_zone_is_a_no_op_while_the_block_is_on(self, tmp_path: Path) -> None:
        result = _add_run(_cdk_json(tmp_path, ENABLED), ZONE)
        assert result.exit_code == 0, result.output
        assert f"{ZONE} is already in cdk.json local_zones" in result.output
        result.check_zone.assert_not_called()

    def test_a_listed_zone_of_a_disabled_block_is_checked_then_enabled(
        self, tmp_path: Path
    ) -> None:
        path = _cdk_json(tmp_path, {**ENABLED, "enabled": False})
        result = _add_run(path, ZONE)
        assert result.exit_code == 0, result.output
        assert _block(path) == ENABLED
        result.check_zone.assert_called_once()
        result.opt_in.assert_not_called()

    def test_an_opted_in_zone_is_written_with_its_warnings(self, tmp_path: Path) -> None:
        path = _cdk_json(tmp_path)
        result = _add_run(path, ZONE, "--cidr", "10.0.128.0/24")
        assert result.exit_code == 0, result.output
        assert "node_pools: node_pools detail" in result.output
        assert f"Added {ZONE} (10.0.128.0/24) to cdk.json local_zones" in result.output
        assert "Config only: run 'gco stacks deploy-all'" in result.output
        assert _block(path) == {"enabled": True, "zones": [{"zone": ZONE, "cidr": "10.0.128.0/24"}]}
        assert result.check_zone.call_args.args == (ZONE,)
        assert result.check_zone.call_args.kwargs == {
            "regional": [REGION],
            "configured": {ZONE: "10.0.128.0/24"},
            "cidr": "10.0.128.0/24",
        }
        result.opt_in.assert_not_called()
        result.wait.assert_not_called()

    @pytest.mark.parametrize(
        ("found", "checks", "message"),
        [
            (
                [_zone(zone_type="wavelength-zone")],
                [_findings(ZONE, ("zone", FAIL))],
                f"{ZONE} will not work with GCO (zone: zone detail)",
            ),
            (RuntimeError("denied"), None, f"Failed to check {ZONE}: denied"),
            (None, RuntimeError("throttled"), f"Failed to check {ZONE}: throttled"),
        ],
    )
    def test_a_zone_refused_or_unchecked_before_the_opt_in(
        self, tmp_path: Path, found: Any, checks: Any, message: str
    ) -> None:
        path = _cdk_json(tmp_path)
        result = _add_run(path, ZONE, "-y", found=found, checks=checks)
        assert result.exit_code == 1, result.output
        assert message in result.output
        result.opt_in.assert_not_called()
        assert _block(path) is None

    def test_the_opt_in_is_confirmed_first(self, tmp_path: Path) -> None:
        path = _cdk_json(tmp_path)
        result = _add_run(path, ZONE, found=NOT_OPTED_IN, input="n\n")
        assert result.exit_code == 1
        assert "Opting in applies to the whole account" in result.output
        assert f"Opt the account in to {GROUP}?" in result.output
        result.opt_in.assert_not_called()
        assert _block(path) is None

    @pytest.mark.parametrize("answer", [("-y",), ()])
    def test_after_the_opt_in_the_zone_is_checked_again(
        self, tmp_path: Path, answer: tuple[str, ...]
    ) -> None:
        path = _cdk_json(tmp_path)
        result = _add_run(
            path,
            ZONE,
            *answer,
            found=NOT_OPTED_IN,
            checks=[_findings(ZONE, *UNCONFIRMED), _findings(ZONE, *READY)],
            input=None if answer else "y\n",
        )
        assert result.exit_code == 0, result.output
        result.opt_in.assert_called_once_with(REGION, GROUP)
        result.wait.assert_called_once_with(REGION, ZONE)
        assert result.check_zone.call_count == 2
        assert f"Opted the account in to {GROUP}" in result.output
        assert "EC2 has not caught up" not in result.output
        assert _block(path) == {"enabled": True, "zones": [{"zone": ZONE, "cidr": "10.0.240.0/20"}]}

    def test_a_failed_opt_in_is_reported(self, tmp_path: Path) -> None:
        path = _cdk_json(tmp_path)
        result = _add_run(path, ZONE, "-y", found=NOT_OPTED_IN, opt_in=RuntimeError("denied"))
        assert result.exit_code == 1
        assert f"Failed to opt in to {GROUP}: denied" in result.output
        result.wait.assert_not_called()
        assert _block(path) is None

    def test_ec2_not_caught_up_yet_warns_and_still_writes(self, tmp_path: Path) -> None:
        path = _cdk_json(tmp_path)
        result = _add_run(
            path,
            ZONE,
            "-y",
            found=NOT_OPTED_IN,
            checks=[_findings(ZONE, *UNCONFIRMED), _findings(ZONE, ("zone", OK), ("gp3", UNKNOWN))],
            settled=False,
        )
        assert result.exit_code == 0, result.output
        assert f"run 'gco stacks local-zones check {ZONE}' in a few minutes" in result.output
        assert "gp3: gp3 detail" in result.output
        assert _block(path)["zones"] == [{"zone": ZONE, "cidr": "10.0.240.0/20"}]

    def test_a_zone_without_gp3_is_refused_after_the_opt_in(self, tmp_path: Path) -> None:
        path = _cdk_json(tmp_path)
        result = _add_run(
            path,
            ZONE,
            "-y",
            found=NOT_OPTED_IN,
            checks=[_findings(ZONE, *UNCONFIRMED), _findings(ZONE, *NOT_READY)],
        )
        assert result.exit_code == 1
        assert (
            f"{ZONE} will not work with GCO (gp3: gp3 detail); "
            f"the account stays opted in to {GROUP}"
        ) in result.output
        result.opt_in.assert_called_once()
        assert _block(path) is None

    def test_a_failed_check_after_the_opt_in_is_reported(self, tmp_path: Path) -> None:
        path = _cdk_json(tmp_path)
        result = _add_run(
            path,
            ZONE,
            "-y",
            found=NOT_OPTED_IN,
            checks=[_findings(ZONE, *UNCONFIRMED)],
            settled=RuntimeError("throttled"),
        )
        assert result.exit_code == 1
        assert f"Failed to check {ZONE} after the opt-in: throttled" in result.output
        assert _block(path) is None

    @pytest.mark.parametrize(("answer", "exit_code"), [("y\n", 0), ("n\n", 1)])
    def test_enabling_a_block_with_other_zones_asks(
        self, tmp_path: Path, answer: str, exit_code: int
    ) -> None:
        other = {"enabled": False, "zones": [{"zone": OTHER, "cidr": "10.0.240.0/20"}]}
        path = _cdk_json(tmp_path, other)
        result = _add_run(path, ZONE, input=answer)
        assert result.exit_code == exit_code, result.output
        assert "deploying every zone it lists" in result.output
        if exit_code == 0:
            assert _block(path)["zones"] == [
                {"zone": OTHER, "cidr": "10.0.240.0/20"},
                {"zone": ZONE, "cidr": "10.0.224.0/20"},
            ]
        else:
            assert _block(path) == other


class TestRemoveAndFailures:
    def test_remove_drops_the_zone_after_asking(self, tmp_path: Path) -> None:
        listed = {
            "enabled": True,
            "zones": [
                {"zone": ZONE, "cidr": "10.0.240.0/20"},
                {"zone": OTHER, "cidr": "10.0.224.0/20"},
            ],
        }
        path = _cdk_json(tmp_path, listed)
        with patch("cli.stacks.feature_toggles._find_cdk_json", return_value=path):
            result = _invoke("stacks", "local-zones", "remove", ZONE, input="y\n")
            absent = _invoke("stacks", "local-zones", "remove", ZONE)
        assert result.exit_code == 0, result.output
        assert "ending every pod running there" in result.output
        assert f"Removed {ZONE} from cdk.json local_zones" in result.output
        assert _block(path) == {
            "enabled": True,
            "zones": [{"zone": OTHER, "cidr": "10.0.224.0/20"}],
        }
        assert absent.exit_code == 0
        assert f"{ZONE} is not in cdk.json local_zones" in absent.output

    def test_remove_can_be_declined(self, tmp_path: Path) -> None:
        path = _cdk_json(tmp_path, ENABLED)
        with patch("cli.stacks.feature_toggles._find_cdk_json", return_value=path):
            result = _invoke("stacks", "local-zones", "remove", ZONE, input="n\n")
        assert result.exit_code == 1
        assert _block(path) == ENABLED

    @pytest.mark.parametrize("command", ["add", "remove"])
    def test_an_unreadable_block_is_reported(self, tmp_path: Path, command: str) -> None:
        path = _cdk_json(tmp_path, {"zones": "x"})
        with patch("cli.stacks.feature_toggles._find_cdk_json", return_value=path):
            result = _invoke("stacks", "local-zones", command, ZONE)
        assert result.exit_code == 1
        assert "Failed to read cdk.json local_zones" in result.output

    def test_write_failures_are_reported(self, tmp_path: Path) -> None:
        with patch("cli.stacks.update_local_zones_config", side_effect=RuntimeError("read-only")):
            added = _add_run(_cdk_json(tmp_path), ZONE, "-y")
            with patch(
                "cli.stacks.feature_toggles._find_cdk_json",
                return_value=_cdk_json(tmp_path, ENABLED),
            ):
                removed = _invoke("stacks", "local-zones", "remove", ZONE, "-y")
        for result in (added, removed):
            assert result.exit_code == 1
            assert "Failed to update cdk.json: read-only" in result.output
