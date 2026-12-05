"""The ECR lifecycle policy of the project's repositories and everything that
puts it: one policy document (keep the 20 newest tagged images, expire
untagged ones 7 days after their push) whose JSON text ECR and CloudFormation
take; `cli/ecr_lifecycle.py` reads a repository's policy, puts it only on a
repository without one, and checks every `<project>/` repository of a registry
page by page, recording a failed repository and going on; `gco stacks deploy`
checks the regional Regions the image mirror runs in, after the mirror and
before CDK, and prints ECR errors as warnings; the regional stack gives the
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
        ["gco-global", "gco-api-gateway", "gco-monitoring", "gco-regional-api-us-east-1"],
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
            "Warning: could not list the ECR repositories in us-east-1 to check their "
            "lifecycle policies (non-fatal)" in out
        )
        assert (
            "Warning: could not put the ECR lifecycle policy on gco/denied in us-west-2 "
            "(non-fatal)" in out
        )
        assert registries["us-west-2"].puts == [("gco/app", POLICY_TEXT)]

    def test_deploy_checks_the_policies_after_the_mirror_and_before_cdk(self, manager: Any) -> None:
        steps: list[Any] = []
        with (
            patch.object(manager, "ensure_asset_sources_readable"),
            patch.object(manager, "_ecr_replication_deploy_preflight", return_value=None),
            patch.object(manager, "_sync_lambda_sources"),
            patch.object(manager, "_ensure_lambda_build"),
            patch.object(manager, "_get_deploy_region", return_value="us-east-1"),
            patch.object(manager, "ensure_bootstrapped", return_value=True),
            patch.object(manager, "_check_and_fix_stuck_stack"),
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(
                manager, "_mirror_images_if_enabled", side_effect=lambda **_: steps.append("mirror")
            ),
            patch.object(
                manager,
                "_put_missing_lifecycle_policies",
                side_effect=lambda *args: steps.append(("policies", args)),
            ),
            patch.object(manager, "_run_cdk", side_effect=RuntimeError("stop at cdk")),
            pytest.raises(RuntimeError, match="stop at cdk"),
        ):
            manager.deploy(stack_name="gco-us-east-1")

        assert steps == ["mirror", ("policies", ("gco-us-east-1", False))]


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
