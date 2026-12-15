"""The pre-deploy check that API Gateway accepts the APIs' TLS security policy (`cli/stacks/api_tls.py`).

API Gateway offers its enhanced security policies in some Regions only and
says so only when a REST API asks for one. Covered here, against fake
CloudFormation and API Gateway clients: `legacy` and a value the synth refuses
ask nothing; an API whose deployed REST API carries the policy needs no
probe; otherwise a REST API with the policy is created and deleted, once per
Region and policy in a process; a refusal (`BadRequestException`,
`ValidationException`) raises with every refused API, API Gateway's message
and the way out; no permission, throttling past five attempts or another
error warns and lets the deploy go ahead; throttled creations and throttled or
conflicting deletions are waited out; a probe API that cannot be deleted is
named with the command that deletes it; which APIs a deploy of each stack can
touch (the global API edge-optimized only where Global Accelerator exists);
and that `deploy()` and `deploy_orchestrated()` ask before any stack changes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cli.config import GCOConfig
from cli.stacks import ApiTlsPolicyRefusedError, ApiTlsTarget, StackManager, api_tls
from tests._aws import client_error

REGIONAL = "SecurityPolicy_TLS13_1_2_PFS_PQ_2025_09"
EDGE = "SecurityPolicy_TLS12_PFS_2025_EDGE"
REGIONS = {
    "global": "us-east-2",
    "api_gateway": "us-east-2",
    "regional": ["us-east-1", "eu-west-1"],
}
GLOBAL_API = ApiTlsTarget("the global API", "gco-api-gateway", "us-east-2", True)
BRIDGE = ApiTlsTarget(
    "the regional API bridge in us-east-1", "gco-regional-api-us-east-1", "us-east-1", False
)
OTHER_BRIDGE = ApiTlsTarget(
    "the regional API bridge in eu-west-1", "gco-regional-api-eu-west-1", "eu-west-1", False
)


class _StopDeploy(Exception):
    """Ends a deploy at the step after the check."""


class FakeApiGateway:
    """API Gateway in one Region: the REST APIs it has and how it answers a probe."""

    def __init__(self) -> None:
        self.apis: dict[str, dict[str, Any]] = {}
        self.create_errors: list[Exception] = []
        self.delete_errors: list[Exception] = []
        self.created: list[dict[str, Any]] = []
        self.deleted: list[str] = []

    def get_rest_api(self, restApiId: str) -> dict[str, Any]:
        if restApiId not in self.apis:
            raise client_error("NotFoundException", operation="GetRestApi")
        return self.apis[restApiId]

    def create_rest_api(self, **request: Any) -> dict[str, Any]:
        self.created.append(request)
        if self.create_errors:
            raise self.create_errors.pop(0)
        return {"id": f"probe{len(self.created)}"}

    def delete_rest_api(self, restApiId: str) -> None:
        self.deleted.append(restApiId)
        if self.delete_errors:
            raise self.delete_errors.pop(0)


class FakeCloudFormation:
    def __init__(self) -> None:
        self.outputs: dict[str, list[dict[str, str]]] = {}

    def describe_stacks(self, StackName: str) -> dict[str, Any]:
        if StackName not in self.outputs:
            raise client_error(
                "ValidationError",
                message=f"Stack with id {StackName} does not exist",
                operation="DescribeStacks",
            )
        return {"Stacks": [{"StackName": StackName, "Outputs": self.outputs[StackName]}]}


class FakeAws:
    def __init__(self) -> None:
        self.apigateway: dict[str, FakeApiGateway] = {}
        self.cloudformation: dict[str, FakeCloudFormation] = {}
        self.sleeps: list[float] = []

    def client(self, service: str, region: str) -> Any:
        clients: dict[str, Any] = (
            self.apigateway if service == "apigateway" else self.cloudformation
        )
        factory = FakeApiGateway if service == "apigateway" else FakeCloudFormation
        return clients.setdefault(region, factory())

    def api(self, region: str) -> FakeApiGateway:
        client: FakeApiGateway = self.client("apigateway", region)
        return client

    def deploy_api(self, target: ApiTlsTarget, policy: str | None) -> None:
        """Make ``target``'s stack deployed with a REST API that carries ``policy``."""
        api_id = f"api{target.region.replace('-', '')}"
        output = (
            "ApiEndpoint" if target.stack_name.endswith("-api-gateway") else ("RegionalApiEndpoint")
        )
        cloudformation: FakeCloudFormation = self.client("cloudformation", target.region)
        cloudformation.outputs[target.stack_name] = [
            {"OutputKey": "SomethingElse", "OutputValue": "x"},
            {
                "OutputKey": output,
                "OutputValue": f"https://{api_id}.execute-api.{target.region}.amazonaws.com/prod/",
            },
        ]
        self.api(target.region).apis[api_id] = {"id": api_id, "securityPolicy": policy}


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> FakeAws:
    fake = FakeAws()
    monkeypatch.setattr(api_tls, "_client", fake.client)
    monkeypatch.setattr(api_tls.time, "sleep", fake.sleeps.append)
    return fake


def _write_cdk_json(path: Path, api_gateway: dict[str, Any] | None) -> None:
    context: dict[str, Any] = {"deployment_regions": REGIONS}
    if api_gateway is not None:
        context["api_gateway"] = api_gateway
    path.write_text(json.dumps({"context": context}), encoding="utf-8")


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StackManager:
    cdk_json = tmp_path / "cdk.json"
    _write_cdk_json(cdk_json, None)
    monkeypatch.setattr(api_tls, "_find_cdk_json", lambda: cdk_json)
    monkeypatch.setattr("cli.config._load_cdk_json", lambda: dict(REGIONS))
    return StackManager(GCOConfig(project_name="gco"), project_root=tmp_path)


def _setting(manager: StackManager, api_gateway: dict[str, Any] | None) -> None:
    _write_cdk_json(manager.project_root / "cdk.json", api_gateway)


def _check(manager: StackManager, targets: list[ApiTlsTarget] | None = None) -> list[str]:
    log: list[str] = []
    manager.check_api_tls_policies(targets, log=log.append)
    return log


class TestWhatIsAsked:
    @pytest.mark.parametrize(
        "api_gateway",
        [{"tls_security_policy": "legacy"}, {"tls_security_policy": "tls13"}],
        ids=("legacy", "a-value-the-synth-refuses"),
    )
    def test_nothing_is_asked(self, manager: StackManager, api_gateway: dict[str, Any]) -> None:
        _setting(manager, api_gateway)
        with patch.object(api_tls, "_client", side_effect=AssertionError("no AWS call")):
            assert _check(manager) == []

    def test_no_cdk_json_means_the_default(
        self, manager: StackManager, aws: FakeAws, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(api_tls, "_find_cdk_json", lambda: None)
        _check(manager, [BRIDGE])
        assert aws.api("us-east-1").created[0]["securityPolicy"] == REGIONAL

    def test_an_api_that_carries_the_policy_needs_no_probe(
        self, manager: StackManager, aws: FakeAws
    ) -> None:
        aws.deploy_api(GLOBAL_API, EDGE)
        aws.deploy_api(BRIDGE, REGIONAL)
        aws.deploy_api(OTHER_BRIDGE, REGIONAL)
        assert _check(manager) == []
        assert all(not client.created for client in aws.apigateway.values())

    def test_a_probe_creates_the_policy_on_the_endpoint_type_and_deletes_it(
        self, manager: StackManager, aws: FakeAws
    ) -> None:
        aws.deploy_api(BRIDGE, "TLS_1_0")
        log = _check(manager, [GLOBAL_API, BRIDGE])
        (edge,) = aws.api("us-east-2").created
        assert edge["name"] == "gco-tls-policy-check"
        assert edge["endpointConfiguration"] == {"types": ["EDGE"]}
        assert (edge["securityPolicy"], edge["endpointAccessMode"]) == (EDGE, "BASIC")
        (regional,) = aws.api("us-east-1").created
        assert regional["endpointConfiguration"] == {"types": ["REGIONAL"]}
        assert regional["securityPolicy"] == REGIONAL
        assert aws.api("us-east-2").deleted == ["probe1"]
        assert aws.api("us-east-1").deleted == ["probe1"]
        assert log == [
            f"  Checking that API Gateway in us-east-2 accepts {EDGE} for the global API...",
            f"  Checking that API Gateway in us-east-1 accepts {REGIONAL} for the regional "
            "API bridge in us-east-1...",
        ]

    def test_a_region_is_asked_once_per_process(self, manager: StackManager, aws: FakeAws) -> None:
        same_region = ApiTlsTarget("the global API", "gco-api-gateway", "us-east-1", False)
        _check(manager, [BRIDGE, same_region])
        _check(manager, [BRIDGE])
        assert len(aws.api("us-east-1").created) == 1

    def test_a_deployed_api_answers_for_its_region(
        self, manager: StackManager, aws: FakeAws
    ) -> None:
        aws.deploy_api(BRIDGE, REGIONAL)
        regional_global_api = ApiTlsTarget("the global API", "gco-api-gateway", "us-east-1", False)
        _check(manager, [BRIDGE, regional_global_api])
        assert aws.api("us-east-1").created == []


class TestRefusal:
    def test_a_refusal_stops_the_deploy_with_api_gateways_message(
        self, manager: StackManager, aws: FakeAws
    ) -> None:
        aws.api("us-east-1").create_errors.append(
            client_error(
                "BadRequestException",
                message="Specified security policy is not supported",
                operation="CreateRestApi",
            )
        )
        with pytest.raises(ApiTlsPolicyRefusedError) as raised:
            _check(manager, [GLOBAL_API, BRIDGE])
        message = str(raised.value)
        assert message.startswith(
            "API Gateway refused the TLS security policy that api_gateway.tls_security_policy "
            '("post-quantum") names, so the deploy stopped before changing any stack.\n'
        )
        assert (
            f"  the regional API bridge in us-east-1: asked for a Regional REST API with "
            f"{REGIONAL} in us-east-1, API Gateway answered: Specified security policy is "
            "not supported (BadRequestException)\n"
        ) in message
        assert '"tls_security_policy": "legacy"' in message
        assert "us-east-2" not in message
        assert aws.api("us-east-1").deleted == []

    def test_every_refused_api_is_named(self, manager: StackManager, aws: FakeAws) -> None:
        aws.api("us-east-2").create_errors.append(
            client_error("ValidationException", message="enum", operation="CreateRestApi")
        )
        aws.api("eu-west-1").create_errors.append(
            client_error("BadRequestException", message="no", operation="CreateRestApi")
        )
        with pytest.raises(ApiTlsPolicyRefusedError) as raised:
            _check(manager)
        message = str(raised.value)
        assert "the global API: asked for an edge-optimized REST API with " in message
        assert "API Gateway answered: enum (ValidationException)" in message
        assert "the regional API bridge in eu-west-1: asked for a Regional" in message
        assert "the regional API bridge in us-east-1" not in message

    def test_a_refused_region_stays_refused_in_the_process(
        self, manager: StackManager, aws: FakeAws
    ) -> None:
        aws.api("us-east-1").create_errors.append(
            client_error("BadRequestException", message="no", operation="CreateRestApi")
        )
        for _ in range(2):
            with pytest.raises(ApiTlsPolicyRefusedError):
                _check(manager, [BRIDGE])
        assert len(aws.api("us-east-1").created) == 1


class TestCannotAsk:
    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            (
                client_error("AccessDeniedException", message="denied", operation="CreateRestApi"),
                "AccessDeniedException: denied",
            ),
            (
                client_error("LimitExceededException", message="full", operation="CreateRestApi"),
                "LimitExceededException: full",
            ),
            (RuntimeError("no route"), "RuntimeError: no route"),
        ],
        ids=("no-permission", "another-error", "not-a-client-error"),
    )
    def test_a_probe_that_cannot_ask_warns_and_goes_ahead(
        self, manager: StackManager, aws: FakeAws, error: Exception, reason: str
    ) -> None:
        aws.api("us-east-1").create_errors.append(error)
        log = _check(manager, [BRIDGE])
        assert log[-1] == (
            f"  Warning: could not check that API Gateway in us-east-1 accepts {REGIONAL} "
            f"({reason}). The deploy goes ahead; if API Gateway refuses the policy, "
            "CloudFormation reports it."
        )
        # Not asked again: the answer is unknown for the rest of the process.
        _check(manager, [BRIDGE])
        assert len(aws.api("us-east-1").created) == 1

    def test_a_creation_throttled_throughout_gives_up(
        self, manager: StackManager, aws: FakeAws
    ) -> None:
        throttled = client_error("TooManyRequestsException", message="slow down")
        aws.api("us-east-1").create_errors.extend([throttled] * 5)
        log = _check(manager, [BRIDGE])
        assert aws.sleeps == [31, 31, 31, 31]
        assert "(TooManyRequestsException after 5 attempts: slow down)" in log[-1]


class TestThrottling:
    def test_a_throttled_creation_is_waited_out(self, manager: StackManager, aws: FakeAws) -> None:
        throttled = client_error("TooManyRequestsException", message="Too Many Requests")
        aws.api("us-east-1").create_errors.extend([throttled, throttled])
        log = _check(manager, [BRIDGE])
        assert aws.sleeps == [31, 31]
        assert len(aws.api("us-east-1").created) == 3
        assert aws.api("us-east-1").deleted == ["probe3"]
        waits = [line for line in log if "every 30 seconds per account" in line]
        assert len(waits) == 1

    def test_a_throttled_or_conflicting_deletion_is_waited_out(
        self, manager: StackManager, aws: FakeAws
    ) -> None:
        aws.api("us-east-1").delete_errors.extend(
            [client_error("TooManyRequestsException"), client_error("ConflictException")]
        )
        log = _check(manager, [BRIDGE])
        assert aws.api("us-east-1").deleted == ["probe1"] * 3
        assert aws.sleeps == [31, 31]
        assert not any("Warning" in line for line in log)


class TestProbeCleanup:
    def test_a_probe_api_that_cannot_be_deleted_is_named(
        self, manager: StackManager, aws: FakeAws
    ) -> None:
        aws.api("us-east-1").delete_errors.append(
            client_error("AccessDeniedException", message="denied", operation="DeleteRestApi")
        )
        log = _check(manager, [BRIDGE])
        assert log[-1] == (
            "  Warning: could not delete the REST API probe1 (gco-tls-policy-check) that "
            "checked the TLS security policy in us-east-1 (AccessDeniedException: denied). "
            "Delete it with: aws apigateway delete-rest-api --region us-east-1 "
            "--rest-api-id probe1"
        )

    def test_a_probe_api_already_gone_is_fine(self, manager: StackManager, aws: FakeAws) -> None:
        aws.api("us-east-1").delete_errors.append(client_error("NotFoundException"))
        assert not any("Warning" in line for line in _check(manager, [BRIDGE]))


class TestDeployedApiPolicy:
    def test_an_absent_stack_or_api_or_policy_reads_as_none(
        self, manager: StackManager, aws: FakeAws
    ) -> None:
        assert manager._deployed_api_policy(BRIDGE) is None
        aws.deploy_api(BRIDGE, None)
        assert manager._deployed_api_policy(BRIDGE) is None
        aws.api("us-east-1").apis.clear()
        assert manager._deployed_api_policy(BRIDGE) is None

    def test_a_stack_without_an_endpoint_output_reads_as_none(
        self, manager: StackManager, aws: FakeAws
    ) -> None:
        cloudformation: FakeCloudFormation = aws.client("cloudformation", "us-east-1")
        cloudformation.outputs[BRIDGE.stack_name] = [
            {"OutputKey": "RegionalApiEndpoint", "OutputValue": "https://example.com/prod"}
        ]
        assert manager._deployed_api_policy(BRIDGE) is None

    @pytest.mark.parametrize(
        ("url", "api_id"),
        [
            ("https://abc123.execute-api.us-east-1.amazonaws.com/prod/", "abc123"),
            ("https://abc123.execute-api.cn-north-1.amazonaws.com.cn/prod", "abc123"),
            ("https://example.com/prod", None),
            ("not a url", None),
            (None, None),
        ],
    )
    def test_the_api_id_is_the_first_label_of_an_execute_api_host(
        self, url: object, api_id: str | None
    ) -> None:
        assert api_tls._api_id(url) == api_id


class TestTargets:
    def test_every_api_of_the_deployment(self, manager: StackManager) -> None:
        assert manager.api_tls_targets() == [GLOBAL_API, BRIDGE, OTHER_BRIDGE]

    @pytest.mark.parametrize(
        ("region", "edge"),
        [("us-east-2", True), ("us-gov-west-1", False), ("cn-north-1", False)],
    )
    def test_the_global_api_is_edge_optimized_where_global_accelerator_exists(
        self, manager: StackManager, monkeypatch: pytest.MonkeyPatch, region: str, edge: bool
    ) -> None:
        monkeypatch.setattr(
            "cli.config._load_cdk_json", lambda: {"api_gateway": region, "regional": []}
        )
        (global_api,) = manager.api_tls_targets()
        assert (global_api.region, global_api.edge_optimized) == (region, edge)

    def test_a_region_the_sdk_does_not_know_is_regional(
        self, manager: StackManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("gco.partitions.partition_of", lambda _region: None)
        assert manager.api_tls_targets()[0].edge_optimized is False

    @pytest.mark.parametrize(
        ("stack", "exclusively", "expected"),
        [
            ("gco-regional-api-us-east-1", False, [GLOBAL_API, BRIDGE]),
            ("gco-regional-api-us-east-1", True, [BRIDGE]),
            ("gco-api-gateway", False, [GLOBAL_API]),
            ("gco-api-gateway", True, [GLOBAL_API]),
            ("gco-us-east-1", False, [GLOBAL_API]),
            ("gco-us-east-1", True, []),
            ("gco-monitoring", False, [GLOBAL_API]),
            ("gco-global", False, []),
            ("gco-analytics", False, []),
            ("gco-us-east-1-persistent", False, []),
        ],
    )
    def test_a_single_stack_touches_its_api_and_the_global_api_it_depends_on(
        self,
        manager: StackManager,
        stack: str,
        exclusively: bool,
        expected: list[ApiTlsTarget],
    ) -> None:
        targets = manager.api_tls_targets(stack, all_stacks=False, exclusively=exclusively)
        assert targets == expected


class TestDeployAsksFirst:
    def test_a_single_stack_deploy_asks_about_its_apis_before_anything_else(
        self, manager: StackManager
    ) -> None:
        order: list[Any] = []

        def check(targets: list[ApiTlsTarget], **_kwargs: Any) -> None:
            order.append(("check", list(targets)))

        def sync() -> None:
            order.append("sync")
            raise _StopDeploy

        with (
            patch.object(manager, "ensure_asset_sources_readable"),
            patch.object(manager, "_ecr_replication_deploy_preflight", return_value=None),
            patch.object(manager, "check_api_tls_policies", side_effect=check),
            patch.object(manager, "_sync_lambda_sources", side_effect=sync),
            pytest.raises(_StopDeploy),
        ):
            manager.deploy(stack_name="gco-regional-api-us-east-1")
        assert order == [("check", [GLOBAL_API, BRIDGE]), "sync"]

    def test_a_refusal_stops_a_single_stack_deploy(self, manager: StackManager) -> None:
        with (
            patch.object(manager, "ensure_asset_sources_readable"),
            patch.object(manager, "_ecr_replication_deploy_preflight", return_value=None),
            patch.object(
                manager, "check_api_tls_policies", side_effect=ApiTlsPolicyRefusedError("no")
            ),
            patch.object(manager, "_sync_lambda_sources") as sync,
            pytest.raises(ApiTlsPolicyRefusedError, match="no"),
        ):
            manager.deploy(stack_name="gco-api-gateway")
        sync.assert_not_called()

    def test_deploy_all_asks_once_about_the_apis_it_deploys(self, manager: StackManager) -> None:
        stacks = ["gco-global", "gco-api-gateway", "gco-us-east-1", "gco-regional-api-us-east-1"]
        with (
            patch.object(manager, "ensure_asset_sources_readable"),
            patch.object(manager, "list_stacks", return_value=stacks),
            patch.object(manager, "check_api_tls_policies") as check,
            patch.object(manager, "_deploy_phase", return_value=True) as phase,
        ):
            assert manager.deploy_orchestrated(require_approval=False)[0] is True
        check.assert_called_once_with([GLOBAL_API, BRIDGE])
        assert phase.call_count == 4

    def test_a_refusal_stops_deploy_all_before_the_first_phase(self, manager: StackManager) -> None:
        with (
            patch.object(manager, "ensure_asset_sources_readable"),
            patch.object(manager, "list_stacks", return_value=["gco-global", "gco-api-gateway"]),
            patch.object(
                manager, "check_api_tls_policies", side_effect=ApiTlsPolicyRefusedError("no")
            ),
            patch.object(manager, "_deploy_phase") as phase,
            pytest.raises(ApiTlsPolicyRefusedError),
        ):
            manager.deploy_orchestrated(require_approval=False)
        phase.assert_not_called()
