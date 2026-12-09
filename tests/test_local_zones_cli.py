"""Tests for the CLI and MCP side of opt-in Local Zone capacity.

``--local-zone`` and ``--allow-local-zones`` on ``gco jobs submit``,
``submit-direct``, ``submit-sqs``, ``submit-queue`` and ``gco queue submit``
(the Region a zone names, the refusals, among them a zone cdk.json does not
deploy, the placed manifest each transport sends, the policy pre-check), the MCP submit tools' ``local_zone`` and
``allow_local_zones``, the cdk.json helpers ``gco stacks local-zones`` writes
through, Local Zone reservations in ``gco nodepools create-odcr`` and
``create-capacity-block``, and ``gco inference deploy --allow-local-zones``
down to the rendered pod scheduling. The ``gco stacks local-zones`` commands
and their EC2 checks are in tests/test_local_zones_check.py.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml
from click.testing import CliRunner

from gco.local_zones import LOCAL_ZONE_ANY_TOLERATION, LOCAL_ZONE_LABEL, ZONE_LABEL

ZONE = "us-west-2-lax-1a"


def _job() -> dict[str, Any]:
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": "train", "namespace": "gco-jobs"},
        "spec": {"template": {"spec": {"containers": [{"name": "c", "image": "i"}]}}},
    }


def _write(tmp_path: Path, *documents: dict[str, Any]) -> str:
    path = tmp_path / "job.yaml"
    path.write_text(yaml.safe_dump_all(documents), encoding="utf-8")
    return str(path)


def _invoke(*argv: str) -> Any:
    from cli.main import cli

    return CliRunner().invoke(cli, list(argv))


@pytest.fixture
def zone_deployed(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """cdk.json deploys ``ZONE``, as ``--local-zone ZONE`` requires from a checkout."""
    root = tmp_path_factory.mktemp("checkout")
    path = _cdk_json(root, {"enabled": True, "zones": [{"zone": ZONE, "cidr": "10.0.240.0/20"}]})
    with patch("cli.stacks.feature_toggles._find_cdk_json", return_value=path):
        yield


@pytest.mark.usefixtures("zone_deployed")
class TestSubmitOptions:
    @pytest.mark.parametrize(
        ("command", "method", "region_kwarg"),
        [
            ("submit", "submit_job", "target_region"),
            ("submit-direct", "submit_job_direct", "region"),
            ("submit-sqs", "submit_job_sqs", "region"),
        ],
    )
    def test_a_local_zone_names_the_region(
        self, command: str, method: str, region_kwarg: str, tmp_path: Path
    ) -> None:
        extra = ["-r", "us-west-2"] if command == "submit-direct" else []
        with (
            patch("cli.commands.jobs_cmd.get_job_manager") as get_manager,
            patch("cli.commands.jobs_cmd.via_ssm_route") as route,
        ):
            route.return_value.__enter__.return_value = {}
            getattr(get_manager.return_value, method).return_value = {}
            result = _invoke(
                "jobs", command, _write(tmp_path, _job()), "--local-zone", ZONE, *extra
            )
        assert result.exit_code == 0, result.output
        kwargs = getattr(get_manager.return_value, method).call_args.kwargs
        assert kwargs[region_kwarg] == "us-west-2"
        assert kwargs["local_zone"] == ZONE
        assert kwargs["allow_local_zones"] is False

    @pytest.mark.parametrize("command", ["submit", "submit-sqs", "submit-direct"])
    def test_a_zone_of_another_region_is_refused(self, command: str, tmp_path: Path) -> None:
        with patch("cli.commands.jobs_cmd.get_job_manager") as get_manager:
            result = _invoke(
                "jobs", command, _write(tmp_path, _job()), "--local-zone", ZONE, "-r", "us-east-1"
            )
        assert result.exit_code == 2
        assert "is a Local Zone of us-west-2, not of us-east-1" in result.output
        assert get_manager.return_value.mock_calls == []

    def test_auto_region_has_nothing_to_choose_with_a_local_zone(self, tmp_path: Path) -> None:
        with (
            patch("cli.commands.jobs_cmd.get_job_manager") as get_manager,
            patch("cli.capacity.get_capacity_checker") as checker,
        ):
            get_manager.return_value.submit_job_sqs.return_value = {}
            result = _invoke(
                "jobs",
                "submit-sqs",
                _write(tmp_path, _job()),
                "--local-zone",
                ZONE,
                "--auto-region",
            )
        assert result.exit_code == 0, result.output
        checker.assert_not_called()
        assert get_manager.return_value.submit_job_sqs.call_args.kwargs["region"] == "us-west-2"

    def test_allow_local_zones_reaches_the_job_manager(self, tmp_path: Path) -> None:
        with patch("cli.commands.jobs_cmd.get_job_manager") as get_manager:
            get_manager.return_value.submit_job.return_value = {}
            result = _invoke("jobs", "submit", _write(tmp_path, _job()), "--allow-local-zones")
        assert result.exit_code == 0, result.output
        kwargs = get_manager.return_value.submit_job.call_args.kwargs
        assert (kwargs["local_zone"], kwargs["allow_local_zones"]) == (None, True)
        assert kwargs["target_region"] is None

    def test_the_policy_pre_check_judges_the_placed_manifest(self, tmp_path: Path) -> None:
        with (
            patch("cli.commands.jobs_cmd.get_job_manager") as get_manager,
            patch("cli.job_policy.fetch_region_policies", return_value=[]),
            patch("cli.job_policy.region_verdicts", return_value=[]) as verdicts,
        ):
            manager = get_manager.return_value
            manager.load_manifests.return_value = [_job()]
            manager.submit_job.return_value = {}
            result = _invoke(
                "jobs", "submit", _write(tmp_path, _job()), "--check-policy", "--local-zone", ZONE
            )
        assert result.exit_code == 0, result.output
        judged = verdicts.call_args.args[0][0]["spec"]["template"]["spec"]
        assert judged["nodeSelector"] == {ZONE_LABEL: ZONE}


@pytest.mark.usefixtures("zone_deployed")
class TestQueueSubmit:
    @staticmethod
    def _submit(tmp_path: Path, *options: str) -> tuple[Any, MagicMock]:
        with patch("cli.aws_client.get_aws_client") as get_client:
            get_client.return_value.call_api.return_value = {"job": {"job_id": "j-1"}}
            result = _invoke("queue", "submit", _write(tmp_path, _job()), *options)
        return result, get_client.return_value.call_api

    def test_a_local_zone_names_the_region_and_places_the_manifest(self, tmp_path: Path) -> None:
        result, call_api = self._submit(tmp_path, "--local-zone", ZONE)
        assert result.exit_code == 0, result.output
        body = call_api.call_args.kwargs["body"]
        assert body["target_region"] == "us-west-2"
        assert body["manifest"]["spec"]["template"]["spec"]["nodeSelector"] == {ZONE_LABEL: ZONE}

    def test_overflow_is_placed_on_the_posted_manifest(self, tmp_path: Path) -> None:
        result, call_api = self._submit(tmp_path, "-r", "us-west-2", "--allow-local-zones")
        assert result.exit_code == 0, result.output
        spec = call_api.call_args.kwargs["body"]["manifest"]["spec"]["template"]["spec"]
        assert spec["tolerations"] == [LOCAL_ZONE_ANY_TOLERATION]

    def test_a_region_is_still_required_without_a_zone(self, tmp_path: Path) -> None:
        result, call_api = self._submit(tmp_path)
        assert result.exit_code == 2
        assert "Missing option '--region'" in result.output
        call_api.assert_not_called()

    def test_both_options_are_refused_before_any_request(self, tmp_path: Path) -> None:
        result, call_api = self._submit(tmp_path, "--local-zone", ZONE, "--allow-local-zones")
        assert result.exit_code == 1
        assert "use one of them" in result.output
        call_api.assert_not_called()


#: Every submit command with ``--local-zone``, as argv after the manifest.
_ZONE_SUBMITS = [
    ("jobs", "submit"),
    ("jobs", "submit-direct", "-r", "us-west-2"),
    ("jobs", "submit-sqs"),
    ("queue", "submit"),
]


class TestTheZoneMustBeDeployed:
    """From a checkout, ``--local-zone`` names a zone cdk.json deploys, or nothing is sent."""

    @staticmethod
    def _submit(tmp_path: Path, block: Any, command: tuple[str, ...]) -> tuple[Any, list[Any]]:
        path = _cdk_json(tmp_path, block)
        group, name, *extra = command
        with (
            patch("cli.stacks.feature_toggles._find_cdk_json", return_value=path),
            patch("cli.commands.jobs_cmd.get_job_manager") as get_manager,
            patch("cli.aws_client.get_aws_client") as get_client,
        ):
            result = _invoke(group, name, _write(tmp_path, _job()), "--local-zone", ZONE, *extra)
        return result, [*get_manager.return_value.mock_calls, *get_client.return_value.mock_calls]

    @pytest.mark.parametrize("command", _ZONE_SUBMITS, ids=lambda command: " ".join(command[:2]))
    @pytest.mark.parametrize(
        ("block", "state"),
        [
            (None, "is disabled"),
            ({"enabled": False, "zones": [{"zone": ZONE, "cidr": "10.0.240.0/20"}]}, "is disabled"),
            ({"enabled": True, "zones": []}, "lists no zone in us-west-2"),
            (
                {"enabled": True, "zones": [{"zone": "us-west-2-lax-1b", "cidr": "10.0.240.0/20"}]},
                "lists only us-west-2-lax-1b in us-west-2",
            ),
        ],
        ids=["no-block", "disabled", "removed", "another-zone"],
    )
    def test_a_zone_cdk_json_does_not_deploy_is_refused(
        self, tmp_path: Path, block: Any, state: str, command: tuple[str, ...]
    ) -> None:
        result, calls = self._submit(tmp_path, block, command)
        assert result.exit_code == 2, result.output
        assert (
            f"{ZONE} is not one of this deployment's Local Zones (cdk.json local_zones {state})"
            in result.output
        )
        assert f"gco stacks local-zones add {ZONE}" in result.output
        assert calls == []

    def test_an_invalid_block_is_refused_with_its_error(self, tmp_path: Path) -> None:
        result, calls = self._submit(tmp_path, {"enabled": "yes"}, ("jobs", "submit-sqs"))
        assert result.exit_code == 2, result.output
        assert "cdk.json local_zones is invalid: local_zones.enabled must be true or false" in (
            result.output
        )
        assert calls == []

    def test_outside_a_checkout_the_zone_is_not_checked(self, tmp_path: Path) -> None:
        with (
            patch("cli.stacks.feature_toggles._find_cdk_json", return_value=None),
            patch("cli.commands.jobs_cmd.get_job_manager") as get_manager,
        ):
            get_manager.return_value.submit_job_sqs.return_value = {}
            result = _invoke("jobs", "submit-sqs", _write(tmp_path, _job()), "--local-zone", ZONE)
        assert result.exit_code == 0, result.output
        assert get_manager.return_value.submit_job_sqs.call_args.kwargs["local_zone"] == ZONE

    def test_a_name_that_is_no_local_zone_is_explained(self, tmp_path: Path) -> None:
        from cli.stacks import local_zone_configuration_problem

        with patch("cli.stacks.feature_toggles._find_cdk_json", return_value=_cdk_json(tmp_path)):
            assert local_zone_configuration_problem("us-west-2a") == (
                "'us-west-2a' is not a Local Zone name such as us-west-2-lax-1a"
            )
            assert local_zone_configuration_problem(ZONE) is not None


class TestJobManagerPlacement:
    @staticmethod
    def _manager() -> Any:
        from cli.jobs import JobManager

        manager = JobManager.__new__(JobManager)
        manager.config = MagicMock(default_namespace="gco-jobs")
        manager._aws_client = MagicMock()
        return manager

    def test_the_api_transport_sends_the_placed_manifest(self, tmp_path: Path) -> None:
        manager = self._manager()
        manager.submit_job(_write(tmp_path, _job()), local_zone=ZONE)
        sent = manager._aws_client.submit_manifests.call_args.kwargs["manifests"][0]
        assert sent["spec"]["template"]["spec"]["nodeSelector"] == {ZONE_LABEL: ZONE}

    def test_the_sqs_transport_queues_the_placed_manifest(self, tmp_path: Path) -> None:
        manager = self._manager()
        clients: dict[str, MagicMock] = {"cloudformation": MagicMock(), "sqs": MagicMock()}
        clients["cloudformation"].describe_stacks.return_value = {
            "Stacks": [{"Outputs": [{"OutputKey": "JobQueueUrl", "OutputValue": "https://q"}]}]
        }
        clients["sqs"].send_message.return_value = {"MessageId": "m-1"}
        with patch("boto3.client", side_effect=lambda service, **_: clients[service]):
            manager.submit_job_sqs(
                _write(tmp_path, _job()), region="us-west-2", allow_local_zones=True
            )
        body = json.loads(clients["sqs"].send_message.call_args.kwargs["MessageBody"])
        spec = body["manifests"][0]["spec"]["template"]["spec"]
        assert LOCAL_ZONE_ANY_TOLERATION in spec["tolerations"]

    def test_the_direct_transport_refuses_before_kubectl(self, tmp_path: Path) -> None:
        manager = self._manager()
        with pytest.raises(ValueError, match="use one of them"):
            manager.submit_job_direct(
                _write(tmp_path, _job()),
                region="us-west-2",
                local_zone=ZONE,
                allow_local_zones=True,
            )
        assert manager._aws_client.mock_calls == []


class TestMcpTools:
    @pytest.mark.parametrize(
        ("tool", "kwargs", "argv"),
        [
            (
                "submit_job_api",
                {"local_zone": ZONE},
                ["jobs", "submit", "job.yaml", "--local-zone", ZONE],
            ),
            (
                "submit_job_api",
                {"allow_local_zones": True},
                ["jobs", "submit", "job.yaml", "--allow-local-zones"],
            ),
            (
                "submit_job_sqs",
                {"region": "us-west-2", "allow_local_zones": True},
                ["jobs", "submit-sqs", "job.yaml", "-r", "us-west-2", "--allow-local-zones"],
            ),
            (
                "submit_job_sqs",
                {"region": "us-west-2", "local_zone": ZONE},
                ["jobs", "submit-sqs", "job.yaml", "-r", "us-west-2", "--local-zone", ZONE],
            ),
        ],
    )
    def test_the_options_reach_the_cli(
        self, tool: str, kwargs: dict[str, Any], argv: list[str]
    ) -> None:
        from gco_mcp.tools import jobs as tools

        function = getattr(tools, tool)
        function = getattr(function, "fn", function)
        with (
            patch.object(tools.cli_runner, "reject_paths_outside_project_root", return_value=None),
            patch.object(tools.cli_runner, "_run_cli", return_value="ok") as run_cli,
        ):
            assert function("job.yaml", **kwargs) == "ok"
        run_cli.assert_called_once_with(*argv)

    def test_inference_deploy_passes_allow_local_zones(self) -> None:
        from gco_mcp.tools import inference as tools

        function = getattr(tools.deploy_inference, "fn", tools.deploy_inference)
        with patch.object(tools.cli_runner, "_run_cli", return_value="ok") as run_cli:
            assert function("llm", "img", allow_local_zones=True) == "ok"
        assert run_cli.call_args.args[-1] == "--allow-local-zones"
        with patch.object(tools.cli_runner, "_run_cli", return_value="ok") as run_cli:
            function("llm", "img")
        assert "--allow-local-zones" not in run_cli.call_args.args


def _cdk_json(tmp_path: Path, local_zones: Any = None, regional: list[str] | None = None) -> Path:
    context: dict[str, Any] = {
        "deployment_regions": {
            "global": "us-east-2",
            "api_gateway": "us-east-2",
            "monitoring": "us-east-2",
            "regional": regional if regional is not None else ["us-west-2"],
        }
    }
    if local_zones is not None:
        context["local_zones"] = local_zones
    path = tmp_path / "cdk.json"
    path.write_text(json.dumps({"app": "python3 app.py", "context": context}), encoding="utf-8")
    return path


class TestFeatureToggles:
    def test_reads_the_validated_block_and_the_regions(self, tmp_path: Path) -> None:
        from cli.stacks import get_local_zones_config

        path = _cdk_json(
            tmp_path, {"enabled": True, "zones": [{"zone": ZONE, "cidr": "10.0.240.0/20"}]}
        )
        with patch("cli.stacks.feature_toggles._find_cdk_json", return_value=path):
            assert get_local_zones_config() == {
                "enabled": True,
                "zones": [{"zone": ZONE, "cidr": "10.0.240.0/20"}],
                "regional": ["us-west-2"],
            }

    def test_writes_the_block_and_keeps_its_comments(self, tmp_path: Path) -> None:
        from cli.stacks import update_local_zones_config

        path = _cdk_json(tmp_path, {"_comment": "note", "enabled": False, "zones": []})
        with patch("cli.stacks.feature_toggles._find_cdk_json", return_value=path):
            update_local_zones_config(True, [{"zone": ZONE, "cidr": "10.0.240.0/20"}])
        block = json.loads(path.read_text(encoding="utf-8"))["context"]["local_zones"]
        assert block == {
            "_comment": "note",
            "enabled": True,
            "zones": [{"zone": ZONE, "cidr": "10.0.240.0/20"}],
        }

    def test_a_zone_of_an_undeployed_region_is_not_written(self, tmp_path: Path) -> None:
        from cli.stacks import update_local_zones_config
        from gco.local_zones import LocalZonesConfigError

        path = _cdk_json(tmp_path)
        before = path.read_text(encoding="utf-8")
        with (
            patch("cli.stacks.feature_toggles._find_cdk_json", return_value=path),
            pytest.raises(
                LocalZonesConfigError, match=re.escape("not in deployment_regions.regional")
            ),
        ):
            update_local_zones_config(True, [{"zone": "us-east-1-atl-2a", "cidr": "10.0.240.0/20"}])
        assert path.read_text(encoding="utf-8") == before

    def test_no_cdk_json_is_an_error(self) -> None:
        from cli.stacks import get_local_zones_config, update_local_zones_config

        with patch("cli.stacks.feature_toggles._find_cdk_json", return_value=None):
            with pytest.raises(RuntimeError, match=re.escape("cdk.json not found")):
                get_local_zones_config()
            with pytest.raises(RuntimeError, match=re.escape("cdk.json not found")):
                update_local_zones_config(True, [])


class TestReservationsInLocalZones:
    @staticmethod
    def _inputs(**overrides: Any) -> Any:
        from cli.nodepools import AutoModeNodeClassInputs

        values: dict[str, Any] = {
            "role": "node-role",
            "subnet_ids": ("subnet-a", "subnet-b"),
            "security_group_ids": ("sg-1",),
            "local_zone_subnets": ((ZONE, "subnet-lz"),),
        }
        return AutoModeNodeClassInputs(**{**values, **overrides})

    def test_the_cluster_inputs_include_its_local_zone_subnets(self) -> None:
        from cli.nodepools import resolve_auto_mode_node_class_inputs

        eks, ec2 = MagicMock(), MagicMock()
        eks.describe_cluster.return_value = {
            "cluster": {
                "computeConfig": {"enabled": True, "nodeRoleArn": "arn:aws:iam::1:role/node-role"},
                "resourcesVpcConfig": {
                    "subnetIds": ["subnet-a"],
                    "clusterSecurityGroupId": "sg-1",
                    "vpcId": "vpc-1",
                },
            }
        }
        ec2.describe_subnets.return_value = {
            "Subnets": [
                {"AvailabilityZone": "us-west-2-lax-1b", "SubnetId": "subnet-2"},
                {"AvailabilityZone": ZONE, "SubnetId": "subnet-1"},
                {"SubnetId": "subnet-without-zone"},
            ]
        }
        with patch("cli.nodepools.boto3") as boto3:
            boto3.client.side_effect = lambda service, **_: {"eks": eks, "ec2": ec2}[service]
            inputs = resolve_auto_mode_node_class_inputs("gco-us-west-2", "us-west-2")
        assert inputs.local_zone_subnets == ((ZONE, "subnet-1"), ("us-west-2-lax-1b", "subnet-2"))
        assert inputs.local_zone_subnet(ZONE) == "subnet-1"
        assert inputs.local_zone_subnet("us-west-2-den-1a") is None
        filters = ec2.describe_subnets.call_args.kwargs["Filters"]
        assert filters == [
            {"Name": "vpc-id", "Values": ["vpc-1"]},
            {"Name": "tag-key", "Values": [LOCAL_ZONE_LABEL]},
        ]

    def test_no_vpc_id_means_no_local_zone_lookup(self) -> None:
        from cli.nodepools import _local_zone_subnets

        with patch("cli.nodepools.boto3") as boto3:
            assert _local_zone_subnets(None, "us-west-2") == ()
        boto3.client.assert_not_called()

    def test_the_reservation_zone(self) -> None:
        from cli.nodepools import reservation_zone

        with patch("cli.nodepools.boto3") as boto3:
            ec2 = boto3.client.return_value
            ec2.describe_capacity_reservations.return_value = {
                "CapacityReservations": [{"AvailabilityZone": ZONE}]
            }
            assert reservation_zone("cr-1", "us-west-2") == ZONE
            ec2.describe_capacity_reservations.return_value = {"CapacityReservations": []}
            assert reservation_zone("cr-1", "us-west-2") is None

    def test_which_reservations_are_local_zone_reservations(self) -> None:
        from cli.nodepools import reservation_local_zone

        inputs = self._inputs()
        with patch("cli.nodepools.reservation_zone") as zone_of:
            zone_of.return_value = ZONE
            assert reservation_local_zone("cr-1", "us-west-2", inputs) == ZONE
            zone_of.return_value = "us-west-2a"
            assert reservation_local_zone("cr-1", "us-west-2", inputs) is None
            zone_of.return_value = None
            assert reservation_local_zone("cr-1", "us-west-2", inputs) is None
            zone_of.return_value = "us-west-2-lax-1b"
            with pytest.raises(ValueError, match="gco stacks local-zones add us-west-2-lax-1b"):
                reservation_local_zone("cr-1", "us-west-2", inputs)
            zone_of.reset_mock()
            assert (
                reservation_local_zone("cr-1", "us-west-2", self._inputs(local_zone_subnets=()))
                is None
            )
            zone_of.assert_not_called()

    @pytest.mark.parametrize(
        "generator",
        ["generate_odcr_nodepool_manifest", "generate_capacity_block_nodepool_manifest"],
    )
    def test_a_local_zone_reservation_uses_the_zone_subnet_and_taint(self, generator: str) -> None:
        from cli import nodepools

        manifest = getattr(nodepools, generator)(
            name="lz",
            region="us-west-2",
            capacity_reservation_id="cr-1",
            node_class=self._inputs(),
            local_zone=ZONE,
        )
        assert f"# Local Zone: {ZONE}" in manifest
        node_class, pool = [d for d in yaml.safe_load_all(manifest) if d]
        assert node_class["spec"]["subnetSelectorTerms"] == [{"id": "subnet-lz"}]
        template = pool["spec"]["template"]
        assert template["metadata"]["labels"][LOCAL_ZONE_LABEL] == ZONE
        assert {"key": LOCAL_ZONE_LABEL, "value": ZONE, "effect": "NoSchedule"} in template["spec"][
            "taints"
        ]

    def test_an_availability_zone_reservation_is_unchanged(self) -> None:
        from cli import nodepools

        manifest = nodepools.generate_odcr_nodepool_manifest(
            name="az", region="us-west-2", capacity_reservation_id="cr-1", node_class=self._inputs()
        )
        assert "# Local Zone" not in manifest
        node_class, pool = [d for d in yaml.safe_load_all(manifest) if d]
        assert node_class["spec"]["subnetSelectorTerms"] == [{"id": "subnet-a"}, {"id": "subnet-b"}]
        assert LOCAL_ZONE_LABEL not in pool["spec"]["template"]["metadata"]["labels"]

    @pytest.mark.parametrize("command", ["create-odcr", "create-capacity-block"])
    def test_the_commands_look_up_the_reservation_zone(self, command: str) -> None:
        inputs = self._inputs()
        with (
            patch("cli.nodepools.resolve_auto_mode_node_class_inputs", return_value=inputs),
            patch("cli.nodepools.reservation_zone", return_value=ZONE),
        ):
            result = _invoke("nodepools", command, "-n", "lz", "-r", "us-west-2", "-c", "cr-1")
        assert result.exit_code == 0, result.output
        assert "subnet-lz" in result.output and f"# Local Zone: {ZONE}" in result.output


class TestInferenceAllowLocalZones:
    def test_the_deploy_option_reaches_the_manager(self) -> None:
        with patch("cli.inference.get_inference_manager") as get_manager:
            get_manager.return_value.deploy.return_value = {"endpoint_name": "llm"}
            result = _invoke(
                "inference",
                "deploy",
                "llm",
                "-i",
                "vllm/vllm-openai:v0.34.0",
                "--allow-local-zones",
            )
        assert result.exit_code == 0, result.output
        assert get_manager.return_value.deploy.call_args.kwargs["allow_local_zones"] is True

    @pytest.mark.parametrize("allow", [True, False])
    def test_the_manager_records_it_in_the_spec(self, allow: bool) -> None:
        from cli.inference import InferenceManager

        manager = InferenceManager.__new__(InferenceManager)
        manager.config = MagicMock()
        store = MagicMock()
        store.list_endpoints.return_value = []
        store.create_endpoint.return_value = {"endpoint_name": "llm"}
        with patch.object(InferenceManager, "_get_store", return_value=store):
            manager.deploy(
                endpoint_name="llm",
                image="vllm/vllm-openai:v0.34.0",
                target_regions=["us-west-2"],
                rewrite_image=False,
                allow_local_zones=allow,
            )
        spec = store.create_endpoint.call_args.kwargs["spec"]
        assert ("allow_local_zones" in spec) is allow
        if allow:
            assert spec["allow_local_zones"] is True

    def test_the_spec_model_round_trips_it(self) -> None:
        from gco.models.inference_models import InferenceEndpointSpec

        spec = InferenceEndpointSpec(image="i", allow_local_zones=True)
        assert spec.to_dict()["allow_local_zones"] is True
        assert InferenceEndpointSpec.from_dict(spec.to_dict()).allow_local_zones is True
        assert "allow_local_zones" not in InferenceEndpointSpec(image="i").to_dict()
        assert (
            InferenceEndpointSpec.from_dict(
                {"image": "i", "allow_local_zones": "yes"}
            ).allow_local_zones
            is False
        )


class TestInferencePodScheduling:
    @staticmethod
    def _schedule(spec: dict[str, Any]) -> tuple[list[Any], Any, Any]:
        from gco.services.inference_monitor_deployments import _model_pod_scheduling

        return _model_pod_scheduling(spec, "nvidia", 1, "vllm")

    @staticmethod
    def _terms(affinity: Any) -> list[tuple[int, list[tuple[str, str, Any]]]]:
        preferred = affinity.node_affinity.preferred_during_scheduling_ignored_during_execution
        return [
            (
                term.weight,
                [(e.key, e.operator, e.values) for e in term.preference.match_expressions],
            )
            for term in preferred
        ]

    def test_overflow_tolerates_every_zone_and_prefers_the_region(self) -> None:
        tolerations, _, affinity = self._schedule({"allow_local_zones": True})
        assert [(t.key, t.operator, t.effect) for t in tolerations][-1] == (
            LOCAL_ZONE_LABEL,
            "Exists",
            "NoSchedule",
        )
        assert self._terms(affinity) == [(100, [(LOCAL_ZONE_LABEL, "DoesNotExist", None)])]

    def test_a_gpu_type_hint_stays_in_the_region_before_leaving_it(self) -> None:
        _, _, affinity = self._schedule({"allow_local_zones": True, "gpu_type": " g5.xlarge "})
        of_type = ("node.kubernetes.io/instance-type", "In", ["g5.xlarge"])
        outside = (LOCAL_ZONE_LABEL, "DoesNotExist", None)
        assert self._terms(affinity) == [
            (100, [of_type, outside]),
            (99, [outside]),
            (98, [of_type]),
        ]

    def test_without_the_option_nothing_changes(self) -> None:
        tolerations, _, affinity = self._schedule({"gpu_type": "g5.xlarge"})
        assert LOCAL_ZONE_LABEL not in {t.key for t in tolerations}
        assert self._terms(affinity) == [
            (100, [("node.kubernetes.io/instance-type", "In", ["g5.xlarge"])])
        ]
        assert self._schedule({})[2] is None
