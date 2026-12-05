"""The ECR lifecycle policy of the project's repositories and everything that
puts it: one policy document (keep the 20 newest tagged images, expire
untagged ones 7 days after their push) whose JSON text ECR and CloudFormation
take; `cli/ecr_lifecycle.py` reads a repository's policy, puts it only on a
repository without one, and checks every `<project>/` repository of a registry
page by page, recording a failed repository and going on; `gco stacks deploy`
checks the regional Regions the image mirror runs in once the stack's deploy
has succeeded (the plain and the strict change-set path, never after a failed
or cancelled deploy), stops at a cancellation, and prints every error as a
warning without changing the deploy's result; the regional stack gives the
copies ECR replication creates the same policy through a repository creation
template, only in the Regions the global stack's rule copies to.

Every caller shares :mod:`gco.ecr_lifecycle_policy`, so the CLI's repositories,
the image mirror's, and the copies ECR replication creates all expire images
the same way. Nothing here replaces a policy a repository already has: the
deploy-time check and the mirror put the policy only where
``GetLifecyclePolicy`` answers ``LifecyclePolicyNotFoundException``. The
StackManager tests run the hook itself, which ``tests/conftest.py`` stubs out
for every other test class, against a fake registry; the stack tests
synthesize only the regional stack's images part.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import aws_cdk as cdk
import pytest
from aws_cdk import assertions
from botocore.exceptions import ClientError, EndpointConnectionError

from cli import ecr_lifecycle
from gco.ecr_lifecycle_policy import (
    EXPIRE_UNTAGGED_AFTER_DAYS,
    KEEP_TAGGED_IMAGES,
    lifecycle_policy,
    lifecycle_policy_text,
)
from tests._aws import client_error

POLICY_TEXT = lifecycle_policy_text()
TEMPLATE_TYPE = "AWS::ECR::RepositoryCreationTemplate"


class FakeRegistry:
    """An ECR client over ``{repository name: lifecycle policy text or None}``.

    ``pages`` splits the names into ``DescribeRepositories`` pages (one page
    of every name by default). ``errors`` maps a name to the ``ClientError``
    its policy read raises, and ``list_error`` is raised by the listing.
    """

    def __init__(
        self,
        policies: dict[str, str | None],
        *,
        pages: list[list[str]] | None = None,
        errors: dict[str, ClientError] | None = None,
        list_error: Exception | None = None,
    ) -> None:
        self.policies = dict(policies)
        self.pages = pages if pages is not None else [list(policies)]
        self.errors = errors or {}
        self.list_error = list_error
        self.puts: list[tuple[str, str]] = []

    def get_paginator(self, operation: str) -> FakeRegistry:
        assert operation == "describe_repositories"
        return self

    def paginate(self) -> Iterator[dict[str, Any]]:
        if self.list_error is not None:
            raise self.list_error
        for names in self.pages:
            yield {"repositories": [{"repositoryName": name} for name in names]}

    def get_lifecycle_policy(self, *, repositoryName: str) -> dict[str, Any]:
        if repositoryName in self.errors:
            raise self.errors[repositoryName]
        policy = self.policies[repositoryName]
        if policy is None:
            raise client_error("LifecyclePolicyNotFoundException", operation="GetLifecyclePolicy")
        return {"repositoryName": repositoryName, "lifecyclePolicyText": policy}

    def put_lifecycle_policy(self, *, repositoryName: str, lifecyclePolicyText: str) -> None:
        self.puts.append((repositoryName, lifecyclePolicyText))
        self.policies[repositoryName] = lifecyclePolicyText


# ─── the policy ──────────────────────────────────────────────────────────────


def test_the_policy_keeps_20_tagged_images_and_expires_untagged_ones_after_7_days() -> None:
    assert (KEEP_TAGGED_IMAGES, EXPIRE_UNTAGGED_AFTER_DAYS) == (20, 7)
    assert lifecycle_policy() == {
        "rules": [
            {
                "rulePriority": 1,
                "description": "Keep last 20 tagged images",
                "selection": {
                    "tagStatus": "tagged",
                    "countType": "imageCountMoreThan",
                    "countNumber": 20,
                    "tagPatternList": ["*"],
                },
                "action": {"type": "expire"},
            },
            {
                "rulePriority": 2,
                "description": "Expire untagged after 7 days",
                "selection": {
                    "tagStatus": "untagged",
                    "countType": "sinceImagePushed",
                    "countUnit": "days",
                    "countNumber": 7,
                },
                "action": {"type": "expire"},
            },
        ]
    }


def test_the_text_is_the_document_within_the_cloudformation_length_limits() -> None:
    """AWS::ECR::RepositoryCreationTemplate takes a LifecyclePolicy of 100 to 30,720 characters."""
    assert json.loads(POLICY_TEXT) == lifecycle_policy()
    assert 100 <= len(POLICY_TEXT) <= 30_720


def test_each_call_returns_a_new_document() -> None:
    lifecycle_policy()["rules"].clear()
    assert len(lifecycle_policy()["rules"]) == 2


# ─── reading and putting one repository's policy ────────────────────────────


def test_a_policy_read_tells_a_missing_policy_from_an_error() -> None:
    registry = FakeRegistry(
        {"gco/kept": "{}", "gco/bare": None, "gco/denied": None},
        errors={"gco/denied": client_error("AccessDeniedException")},
    )
    assert ecr_lifecycle.has_lifecycle_policy(registry, "gco/kept") is True
    assert ecr_lifecycle.has_lifecycle_policy(registry, "gco/bare") is False
    with pytest.raises(ClientError, match="AccessDeniedException"):
        ecr_lifecycle.has_lifecycle_policy(registry, "gco/denied")


def test_the_policy_is_put_only_on_a_repository_without_one() -> None:
    registry = FakeRegistry({"gco/kept": '{"rules": []}', "gco/bare": None})

    assert ecr_lifecycle.put_lifecycle_policy_if_absent(registry, "gco/kept") is False
    assert ecr_lifecycle.put_lifecycle_policy_if_absent(registry, "gco/bare") is True

    assert registry.puts == [("gco/bare", POLICY_TEXT)]
    assert registry.policies["gco/kept"] == '{"rules": []}'


def test_put_lifecycle_policy_writes_the_project_policy() -> None:
    registry = FakeRegistry({"gco/app": '{"rules": []}'})
    ecr_lifecycle.put_lifecycle_policy(registry, "gco/app")
    assert registry.puts == [("gco/app", POLICY_TEXT)]


# ─── the registry-wide check ─────────────────────────────────────────────────


def test_every_page_is_read_and_only_the_project_prefix_is_touched() -> None:
    registry = FakeRegistry(
        {
            "gco/app": None,
            "gco/dockerhub/volcanosh/vc-scheduler": None,
            "gco/kept": '{"rules": []}',
            "gco-ml/app": None,
            "team-a/app": None,
        },
        pages=[
            ["gco/app", "gco-ml/app"],
            ["team-a/app", "gco/kept"],
            [],
            ["gco/dockerhub/volcanosh/vc-scheduler"],
        ],
    )

    backfill = ecr_lifecycle.put_missing_lifecycle_policies(registry, "gco/")

    assert backfill.put == ["gco/app", "gco/dockerhub/volcanosh/vc-scheduler"]
    assert backfill.failed == []
    assert [name for name, _text in registry.puts] == backfill.put
    assert registry.policies["gco/kept"] == '{"rules": []}'
    assert registry.policies["gco-ml/app"] is None
    assert registry.policies["team-a/app"] is None


def test_a_failed_repository_is_recorded_and_the_others_still_checked() -> None:
    registry = FakeRegistry(
        {"gco/denied": None, "gco/app": None},
        errors={
            "gco/denied": client_error("AccessDeniedException", operation="GetLifecyclePolicy")
        },
    )

    backfill = ecr_lifecycle.put_missing_lifecycle_policies(registry, "gco/")

    assert backfill.put == ["gco/app"]
    ((name, error),) = backfill.failed
    assert name == "gco/denied"
    assert "AccessDeniedException" in error


def test_a_listing_failure_raises() -> None:
    registry = FakeRegistry({}, list_error=client_error("AccessDeniedException"))
    with pytest.raises(ClientError):
        ecr_lifecycle.put_missing_lifecycle_policies(registry, "gco/")


# ─── gco stacks deploy ───────────────────────────────────────────────────────


@pytest.fixture
def manager() -> Any:
    from cli.stacks import StackManager

    config = MagicMock()
    config.project_name = "gco"
    return StackManager(config)


def _ecr_clients(registries: dict[str, Any]) -> Any:
    def client(service: str, region_name: str) -> Any:
        assert service == "ecr"
        return registries[region_name]

    return patch("boto3.client", side_effect=client)


class TestLifecyclePoliciesOnDeploy:
    """``StackManager._put_missing_lifecycle_policies``, which ``tests/conftest.py`` leaves real here."""

    def test_a_regional_deploy_puts_the_policy_on_its_regions_repositories(
        self, manager: Any, capsys: pytest.CaptureFixture[str]
    ) -> None:
        registry = FakeRegistry({"gco/app": None, "gco/kept": '{"rules": []}'})
        with _ecr_clients({"us-east-1": registry}):
            manager._put_missing_lifecycle_policies("gco-us-east-1", False)

        assert registry.puts == [("gco/app", POLICY_TEXT)]
        assert (
            "Put the ECR lifecycle policy on the repositories in us-east-1 that had none: gco/app"
            in capsys.readouterr().out
        )

    def test_a_deploy_with_nothing_to_put_prints_nothing(
        self, manager: Any, capsys: pytest.CaptureFixture[str]
    ) -> None:
        registry = FakeRegistry({"gco/kept": '{"rules": []}'})
        with _ecr_clients({"us-east-1": registry}):
            manager._put_missing_lifecycle_policies("gco-us-east-1", False)
        assert registry.puts == []
        assert capsys.readouterr().out == ""

    def test_all_stacks_checks_every_regional_region(self, manager: Any) -> None:
        registries = {
            "us-east-1": FakeRegistry({"gco/app": None}),
            "us-west-2": FakeRegistry({"gco/app": None}),
        }
        with (
            _ecr_clients(registries),
            patch(
                "cli.config._load_cdk_json", return_value={"regional": ["us-east-1", "us-west-2"]}
            ),
        ):
            manager._put_missing_lifecycle_policies(None, True)
        assert [registry.puts for registry in registries.values()] == [
            [("gco/app", POLICY_TEXT)],
            [("gco/app", POLICY_TEXT)],
        ]

    @pytest.mark.parametrize(
        "stack_name",
        [
            "gco-global",
            "gco-api-gateway",
            "gco-monitoring",
            "gco-analytics",
            "gco-regional-api-us-east-1",
        ],
    )
    def test_a_stack_without_a_regional_region_checks_nothing(
        self, manager: Any, stack_name: str
    ) -> None:
        with patch("boto3.client") as client:
            manager._put_missing_lifecycle_policies(stack_name, False)
        client.assert_not_called()

    def test_the_project_prefix_follows_the_project_name(self, manager: Any) -> None:
        manager.config.project_name = "acme"
        registry = FakeRegistry({"acme/app": None, "gco/app": None})
        with _ecr_clients({"us-east-1": registry}):
            manager._put_missing_lifecycle_policies("acme-us-east-1", False)
        assert registry.puts == [("acme/app", POLICY_TEXT)]

    def test_ecr_errors_are_warnings_and_every_region_is_still_checked(
        self, manager: Any, capsys: pytest.CaptureFixture[str]
    ) -> None:
        registries = {
            "us-east-1": FakeRegistry(
                {}, list_error=EndpointConnectionError(endpoint_url="https://ecr.example")
            ),
            "us-west-2": FakeRegistry(
                {"gco/denied": None, "gco/app": None},
                errors={"gco/denied": client_error("AccessDeniedException")},
            ),
        }
        with (
            _ecr_clients(registries),
            patch(
                "cli.config._load_cdk_json", return_value={"regional": ["us-east-1", "us-west-2"]}
            ),
        ):
            manager._put_missing_lifecycle_policies(None, True)

        out = capsys.readouterr().out
        assert (
            "Warning: could not check the lifecycle policies of the ECR repositories in "
            "us-east-1 (non-fatal)" in out
        )
        assert (
            "Warning: could not put the ECR lifecycle policy on gco/denied in us-west-2 "
            "(non-fatal)" in out
        )
        assert registries["us-west-2"].puts == [("gco/app", POLICY_TEXT)]

    def test_an_unexpected_error_is_a_warning_too(
        self, manager: Any, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The stack is deployed when the check runs, so nothing it raises may escape."""
        registries = {"us-west-2": FakeRegistry({"gco/app": None})}

        def client(service: str, region_name: str) -> Any:
            if region_name == "us-east-1":
                raise KeyError("credential_provider")
            return registries[region_name]

        with (
            patch("boto3.client", side_effect=client),
            patch(
                "cli.config._load_cdk_json", return_value={"regional": ["us-east-1", "us-west-2"]}
            ),
        ):
            manager._put_missing_lifecycle_policies(None, True)

        assert (
            "Warning: could not check the lifecycle policies of the ECR repositories in "
            "us-east-1 (non-fatal): 'credential_provider'" in capsys.readouterr().out
        )
        assert registries["us-west-2"].puts == [("gco/app", POLICY_TEXT)]

    def test_a_cancellation_stops_the_check_before_the_next_region(self, manager: Any) -> None:
        class CancelledAfterAPut(FakeRegistry):
            def put_lifecycle_policy(self, **kwargs: Any) -> None:
                super().put_lifecycle_policy(**kwargs)
                manager._cdk_cancel_event.set()

        first = CancelledAfterAPut({"gco/app": None})
        second = FakeRegistry({"gco/app": None})
        with (
            _ecr_clients({"us-east-1": first, "us-west-2": second}),
            patch(
                "cli.config._load_cdk_json", return_value={"regional": ["us-east-1", "us-west-2"]}
            ),
        ):
            manager._put_missing_lifecycle_policies(None, True)

        assert first.puts == [("gco/app", POLICY_TEXT)]
        assert second.puts == []

    def test_the_check_never_changes_the_deploys_result(
        self, manager: Any, deploy_steps: list[Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The real check after a successful deploy, with ECR failing in an unexpected way."""
        del manager._put_missing_lifecycle_policies  # the class's own, real here
        with patch("boto3.client", side_effect=RuntimeError("no ECR today")):
            assert manager.deploy(stack_name="gco-us-east-1") is True
        assert deploy_steps == ["mirror", "cdk"]
        assert (
            "Warning: could not check the lifecycle policies of the ECR repositories in "
            "us-east-1 (non-fatal): no ECR today" in capsys.readouterr().out
        )


def _cdk_exits(steps: list[Any], returncode: int) -> Any:
    """A ``_run_cdk`` stand-in that records ``"cdk"`` and exits with ``returncode``."""

    def run_cdk(*_args: Any, **_kwargs: Any) -> Any:
        steps.append("cdk")
        return SimpleNamespace(returncode=returncode)

    return run_cdk


@pytest.fixture
def deploy_steps(manager: Any) -> Iterator[list[Any]]:
    """Make ``manager.deploy`` run offline; yields the list its steps are recorded in.

    CDK exits 0 and CloudFormation reports ``UPDATE_COMPLETE`` unless a test
    says otherwise. The lifecycle check is recorded as
    ``("policies", (stack_name, all_stacks))``.
    """
    steps: list[Any] = []
    manager.ensure_asset_sources_readable = MagicMock()
    manager._ecr_replication_deploy_preflight = MagicMock(return_value=None)
    manager._sync_lambda_sources = MagicMock()
    manager._ensure_lambda_build = MagicMock()
    manager._get_deploy_region = MagicMock(return_value="us-east-1")
    manager.ensure_bootstrapped = MagicMock(return_value=True)
    manager._validate_bootstrap_stack = MagicMock()
    manager._check_and_fix_stuck_stack = MagicMock()
    manager._describe_stack_target = MagicMock(return_value=None)
    manager._preflight_strict_change_set = MagicMock()
    manager._mirror_images_if_enabled = MagicMock(side_effect=lambda **_: steps.append("mirror"))
    manager._run_cdk = MagicMock(side_effect=_cdk_exits(steps, 0))
    manager._get_stack_status = MagicMock(return_value="UPDATE_COMPLETE")
    manager._get_stack_last_update_time = MagicMock(return_value=None)
    manager._diagnose_deploy_failure = MagicMock(side_effect=lambda _name: steps.append("diagnose"))
    manager._put_missing_lifecycle_policies = MagicMock(
        side_effect=lambda *args: steps.append(("policies", args))
    )
    with patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"):
        yield steps


def _strict(stack_name: str = "gco-us-east-1") -> dict[str, Any]:
    """The arguments of a strict (live-validation) deploy of ``stack_name``."""
    return {
        "stack_name": stack_name,
        "require_approval": False,
        "allow_bootstrap": False,
        "bootstrap_stacks": {"us-east-1": {"stack_id": "toolkit", "status": "ok"}},
        "expected_stack_ids": {stack_name: None},
        "prepared_change_sets": {stack_name: {}},
        "authorize_stack": MagicMock(),
        "strict_deployment_token": "run",
        "on_change_set_prepared": MagicMock(),
    }


class TestWhenDeployChecksThePolicies:
    """``deploy`` runs the check once the stack's deploy has succeeded, and only then."""

    def test_a_deploy_checks_them_after_cdk_and_cloudformation_succeeded(
        self, manager: Any, deploy_steps: list[Any]
    ) -> None:
        assert manager.deploy(stack_name="gco-us-east-1") is True
        assert deploy_steps == ["mirror", "cdk", ("policies", ("gco-us-east-1", False))]

    def test_a_deploy_of_every_stack_checks_them_for_every_regional_region(
        self, manager: Any, deploy_steps: list[Any]
    ) -> None:
        assert manager.deploy(all_stacks=True) is True
        assert deploy_steps == ["mirror", "cdk", ("policies", (None, True))]

    def test_a_cdk_failure_cloudformation_shows_completed_checks_them(
        self, manager: Any, deploy_steps: list[Any]
    ) -> None:
        """CDK's polling gave up after CloudFormation finished: a success, once reconciled."""
        manager._run_cdk.side_effect = _cdk_exits(deploy_steps, 1)
        manager._reconcile_failed_deploy = MagicMock(return_value=True)
        assert manager.deploy(stack_name="gco-us-east-1") is True
        assert deploy_steps == ["mirror", "cdk", ("policies", ("gco-us-east-1", False))]

    @pytest.mark.parametrize(
        ("returncode", "status"),
        [(1, "UPDATE_ROLLBACK_COMPLETE"), (0, "UPDATE_ROLLBACK_COMPLETE"), (1, "UPDATE_COMPLETE")],
        ids=["cdk-and-cloudformation-failed", "rolled-back-after-cdk-success", "stale-complete"],
    )
    def test_a_failed_deploy_does_not_check_them(
        self, manager: Any, deploy_steps: list[Any], returncode: int, status: str
    ) -> None:
        manager._run_cdk.side_effect = _cdk_exits(deploy_steps, returncode)
        manager._get_stack_status.return_value = status
        assert manager.deploy(stack_name="gco-us-east-1") is False
        assert deploy_steps == ["mirror", "cdk", "diagnose"]

    def test_a_cancelled_deploy_does_not_check_them(
        self, manager: Any, deploy_steps: list[Any]
    ) -> None:
        def cancelled(*_args: Any, **_kwargs: Any) -> Any:
            manager._cdk_cancel_event.set()
            return SimpleNamespace(returncode=0)

        manager._run_cdk.side_effect = cancelled
        with pytest.raises(RuntimeError, match="cancelled before AWS-side reconciliation"):
            manager.deploy(stack_name="gco-us-east-1")
        assert deploy_steps == ["mirror"]

    def test_a_strict_deploy_checks_them_after_its_change_set_ran(
        self, manager: Any, deploy_steps: list[Any]
    ) -> None:
        def change_set_ran(**_kwargs: Any) -> bool:
            deploy_steps.append("change set")
            return True

        manager._execute_prepared_change_set = MagicMock(side_effect=change_set_ran)
        assert manager.deploy(**_strict()) is True
        assert deploy_steps == [
            "mirror",
            "cdk",
            "change set",
            ("policies", ("gco-us-east-1", False)),
        ]

    def test_a_strict_deploy_whose_change_set_failed_does_not_check_them(
        self, manager: Any, deploy_steps: list[Any]
    ) -> None:
        manager._execute_prepared_change_set = MagicMock(return_value=False)
        assert manager.deploy(**_strict()) is False
        manager._execute_prepared_change_set.side_effect = RuntimeError("change set failed")
        with pytest.raises(RuntimeError, match="change set failed"):
            manager.deploy(**_strict())
        assert deploy_steps == ["mirror", "cdk", "diagnose"] * 2

    @pytest.mark.parametrize("strict", [False, True], ids=["plain", "strict"])
    def test_the_analytics_route_refresh_checks_after_each_deploy(
        self, manager: Any, deploy_steps: list[Any], strict: bool
    ) -> None:
        """Neither stack has a regional Region, so each check finds nothing to do."""
        manager._execute_prepared_change_set = MagicMock(return_value=True)
        kwargs: dict[str, Any] = {"stack_name": "gco-analytics"}
        if strict:
            kwargs = _strict("gco-analytics")
            kwargs["expected_stack_ids"]["gco-api-gateway"] = None
            kwargs["prepared_change_sets"]["gco-api-gateway"] = {}
        assert manager.deploy(**kwargs) is True
        assert [step for step in deploy_steps if isinstance(step, tuple)] == [
            ("policies", ("gco-analytics", False)),
            ("policies", ("gco-api-gateway", False)),
        ]


# ─── the regional stack's repository creation template ──────────────────────


def _images_part(
    region: str,
    *,
    context: dict[str, Any] | None = None,
    regional: tuple[str, ...] = ("us-east-1", "us-west-2"),
    global_region: str = "us-east-2",
    project_name: str = "gco",
) -> Any:
    """The regional stack's images part on its own, with the configuration it reads."""
    from gco.stacks.regional.images import ServiceImagesMixin

    stack = ServiceImagesMixin(
        cdk.App(context=context or {}),
        f"{project_name}-{region}",
        env=cdk.Environment(region=region),
    )
    stack.config = SimpleNamespace(
        get_regions=lambda: list(regional),
        get_global_region=lambda: global_region,
        get_project_name=lambda: project_name,
        get_cost_monitoring_enabled=lambda: False,
    )
    stack.deployment_region = region
    return stack


def _templates(stack: Any) -> dict[str, Any]:
    return assertions.Template.from_stack(stack).find_resources(TEMPLATE_TYPE)


def test_a_destination_region_gives_new_copies_the_policy_and_replications_settings() -> None:
    stack = _images_part("us-east-1")
    stack._create_replica_repository_template()

    ((logical_id, resource),) = _templates(stack).items()
    assert logical_id == "ImageReplicaRepositoryTemplate"
    assert resource["Properties"] == {
        "Prefix": "gco",
        "AppliedFor": ["REPLICATION"],
        "Description": (
            "Settings for the gco/* repositories that ECR replication creates in this "
            "Region: the GCO image lifecycle policy"
        ),
        "ImageTagMutability": "MUTABLE",
        "EncryptionConfiguration": {"EncryptionType": "AES256"},
        "LifecyclePolicy": POLICY_TEXT,
    }
    # No tags and no KMS key, so ECR's service-linked role creates the copies.
    assert "CustomRoleArn" not in resource["Properties"]
    assert "ResourceTags" not in resource["Properties"]


def test_the_prefix_is_the_project_name() -> None:
    stack = _images_part("us-east-1", project_name="acme")
    stack._create_replica_repository_template()
    (resource,) = _templates(stack).values()
    assert resource["Properties"]["Prefix"] == "acme"


@pytest.mark.parametrize(
    ("region", "context", "expected"),
    [
        # The global stack's own Region is the source, never a destination.
        ("us-east-2", None, 0),
        ("us-west-2", None, 1),
        ("us-east-1", {"images": {"replication": {"enabled": False}}}, 0),
        ("us-east-1", {"images": {"replication": {"destinations": ["us-west-2"]}}}, 0),
        ("us-west-2", {"images": {"replication": {"destinations": ["us-west-2"]}}}, 1),
    ],
)
def test_only_the_regions_the_rule_copies_to_get_a_template(
    region: str, context: dict[str, Any] | None, expected: int
) -> None:
    stack = _images_part(region, context=context, regional=("us-east-1", "us-east-2", "us-west-2"))
    stack._create_replica_repository_template()
    assert len(_templates(stack)) == expected


def test_the_images_part_creates_the_template_with_the_service_images() -> None:
    stack = _images_part("us-east-1")
    asset = SimpleNamespace(image_uri="registry.example/assets:tag")
    with patch.object(stack, "_service_image_asset", return_value=asset):
        stack._create_container_images()
    assert len(_templates(stack)) == 1
