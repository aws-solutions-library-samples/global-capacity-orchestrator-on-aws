"""
`cli/_image_mirror.py` + `gco images mirror` (`cli/commands/images_cmd.py`):
The general image-mirror core and its CLI command without Docker or AWS —
`_volcano_source_refs`/`collect_source_refs` read the default components +
pinned tag from a charts.yaml-shaped config (tag-override precedence, error
paths), `parse_source_ref`/`plan_from_sources` produce source/dest refs that
line up with the consumer's `image_registry` override, `resolve_copy_strategy`
prefers buildx then Finch `--all-platforms` then skopeo, the probes and copies
start with `/dev/null` as stdin (only the login is fed the password),
`_copy_commands` shells out to a manifest-list-preserving copy (asserts it is
*not* the arch-dropping pull/tag/push), skopeo reads the ECR login from a
`0600` auth file in a `0700` directory (`registry_authfile`, `--dest-authfile`)
that is removed after the copies or a failed one, never from `--dest-creds` on
its command line, `ensure_repository`/`tag_exists` cover idempotent create +
skip-if-mirrored (a repository it creates gets the project's ECR lifecycle
policy, an existing one only when it has none, and a refused policy is a
logged warning), `read_mirror_config` reads `volcano_image_mirror.enabled`
with the regional stack's `read_block_flag` rules (`"false"`, `1`, `null` and a
non-object block are errors, `"true"` reads as true, the namespace alone never
depends on the flag) and reads a JSON boolean without importing the
aws_cdk-backed config loader, `plan_mirror`/`mirror_status` resolve the
destination registry/repos and per-image ECR presence read-only (no copy), and
`gco images mirror --dry-run` makes no STS/ECR/docker calls.

The mirror copies third-party images into the project's ``gco/*`` ECR so the
cluster pulls them from same-account ECR instead of rate-limited upstreams
(chiefly docker.io / Volcano). These tests cover the pure logic (which images
are collected, source-ref parsing, the copy plan that must line up with the
consumer's ``image_registry`` override) and the side-effect helpers (multi-arch
copy strategy, repo creation, skip-if-already-mirrored), with subprocess and the
ECR client mocked — no Docker daemon or AWS calls.
"""

import base64
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from cli import _image_mirror as mirror
from gco.config.config_loader import ConfigValidationError
from gco.ecr_lifecycle_policy import lifecycle_policy_text
from tests._aws import client_error


def _sample_charts(**basic_overrides):
    """A minimal charts.yaml-shaped config with a volcano chart block."""
    basic = {
        "controller_image_name": "volcanosh/vc-controller-manager",
        "scheduler_image_name": "volcanosh/vc-scheduler",
        "admission_image_name": "volcanosh/vc-webhook-manager",
        "image_tag_version": "v1.15.0",
    }
    basic.update(basic_overrides)
    return {"charts": {"volcano": {"values": {"basic": basic}}}}


class TestVolcanoSourceRefs:
    def test_returns_three_docker_io_refs(self):
        refs = mirror._volcano_source_refs(_sample_charts())
        assert refs == [
            "docker.io/volcanosh/vc-controller-manager:v1.15.0",
            "docker.io/volcanosh/vc-scheduler:v1.15.0",
            "docker.io/volcanosh/vc-webhook-manager:v1.15.0",
        ]

    def test_per_component_tag_override_wins(self):
        refs = mirror._volcano_source_refs(_sample_charts(scheduler_image_tag_version="v1.15.1"))
        assert "docker.io/volcanosh/vc-scheduler:v1.15.1" in refs
        assert "docker.io/volcanosh/vc-controller-manager:v1.15.0" in refs

    def test_missing_tag_raises(self):
        cfg = _sample_charts()
        del cfg["charts"]["volcano"]["values"]["basic"]["image_tag_version"]
        with pytest.raises(ValueError, match="image_tag_version"):
            mirror._volcano_source_refs(cfg)

    def test_no_image_names_raises(self):
        cfg = {"charts": {"volcano": {"values": {"basic": {"image_tag_version": "v1.15.0"}}}}}
        with pytest.raises(ValueError, match="image names"):
            mirror._volcano_source_refs(cfg)


class TestCollectSourceRefs:
    def test_includes_volcano_refs(self):
        refs = mirror.collect_source_refs(_sample_charts())
        assert "docker.io/volcanosh/vc-scheduler:v1.15.0" in refs
        # Currently Volcano is the only registered source (3 images).
        assert len(refs) == 3


class TestParseSourceRef:
    def test_splits_registry_repo_tag(self):
        assert mirror.parse_source_ref("docker.io/volcanosh/vc-scheduler:v1.15.0") == (
            "volcanosh/vc-scheduler",
            "v1.15.0",
        )

    def test_quay_ref(self):
        assert mirror.parse_source_ref("quay.io/org/img:1.2.3") == ("org/img", "1.2.3")

    def test_missing_tag_raises(self):
        with pytest.raises(ValueError, match="tag"):
            mirror.parse_source_ref("docker.io/org/img")

    def test_missing_registry_raises(self):
        with pytest.raises(ValueError, match="registry"):
            mirror.parse_source_ref("img:1.0")


class TestPlanFromSources:
    def test_plan_matches_image_registry_override_layout(self):
        registry_host = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
        refs = ["docker.io/volcanosh/vc-scheduler:v1.15.0"]
        plan = mirror.plan_from_sources(refs, registry_host, "gco/dockerhub")

        assert len(plan) == 1
        item = plan[0]
        assert item.source_ref == "docker.io/volcanosh/vc-scheduler:v1.15.0"
        # Dest repo lives under the gco/* namespace, preserving the upstream path.
        assert item.dest_repo == "gco/dockerhub/volcanosh/vc-scheduler"
        # Dest ref is exactly <image_registry-override>/<repo>:<tag>.
        assert item.dest_ref == (
            "123456789012.dkr.ecr.us-east-1.amazonaws.com"
            "/gco/dockerhub/volcanosh/vc-scheduler:v1.15.0"
        )
        assert item.tag == "v1.15.0"

    def test_namespace_slashes_normalized(self):
        plan = mirror.plan_from_sources(
            ["docker.io/volcanosh/vc-scheduler:v1.15.0"],
            "reg",
            "/gco/dockerhub/",
        )
        assert plan[0].dest_repo == "gco/dockerhub/volcanosh/vc-scheduler"


class TestCopyStrategy:
    def test_prefers_buildx_when_available(self):
        with patch.object(mirror, "_runtime_has_buildx", return_value=True):
            assert mirror.resolve_copy_strategy("docker") == "buildx"

    def test_falls_back_to_all_platforms(self):
        with (
            patch.object(mirror, "_runtime_has_buildx", return_value=False),
            patch.object(mirror, "_runtime_supports_all_platforms", return_value=True),
        ):
            assert mirror.resolve_copy_strategy("finch") == "all-platforms"

    def test_falls_back_to_skopeo(self):
        with (
            patch.object(mirror, "_runtime_has_buildx", return_value=False),
            patch.object(mirror, "_runtime_supports_all_platforms", return_value=False),
            patch.object(mirror.shutil, "which", return_value="/usr/bin/skopeo"),
        ):
            assert mirror.resolve_copy_strategy("podman") == "skopeo"

    def test_raises_when_nothing_available(self):
        with (
            patch.object(mirror, "_runtime_has_buildx", return_value=False),
            patch.object(mirror, "_runtime_supports_all_platforms", return_value=False),
            patch.object(mirror.shutil, "which", return_value=None),
            pytest.raises(RuntimeError, match="multi-arch image-copy"),
        ):
            mirror.resolve_copy_strategy("docker")

    def _item(self):
        return mirror.MirrorItem(
            source_ref="docker.io/volcanosh/vc-scheduler:v1.15.0",
            dest_repo="gco/dockerhub/volcanosh/vc-scheduler",
            dest_ref="reg/gco/dockerhub/volcanosh/vc-scheduler:v1.15.0",
        )

    def test_all_platforms_commands_preserve_arch(self):
        cmds = mirror._copy_commands(self._item(), "finch", "all-platforms")
        assert cmds == [
            ["finch", "pull", "--all-platforms", "docker.io/volcanosh/vc-scheduler:v1.15.0"],
            [
                "finch",
                "tag",
                "docker.io/volcanosh/vc-scheduler:v1.15.0",
                "reg/gco/dockerhub/volcanosh/vc-scheduler:v1.15.0",
            ],
            [
                "finch",
                "push",
                "--all-platforms",
                "reg/gco/dockerhub/volcanosh/vc-scheduler:v1.15.0",
            ],
        ]

    def test_skopeo_command_reads_the_login_from_the_auth_file(self):
        """The ECR token never goes on skopeo's command line, which any
        local user can read while the copy runs."""
        cmds = mirror._copy_commands(
            self._item(), "docker", "skopeo", authfile="/private/auth.json"
        )
        assert cmds == [
            [
                "skopeo",
                "copy",
                "--all",
                "--dest-authfile",
                "/private/auth.json",
                "docker://docker.io/volcanosh/vc-scheduler:v1.15.0",
                "docker://reg/gco/dockerhub/volcanosh/vc-scheduler:v1.15.0",
            ]
        ]

    def test_skopeo_without_an_auth_file_uses_its_own_credential_lookup(self):
        (argv,) = mirror._copy_commands(self._item(), "docker", "skopeo")
        assert argv[:3] == ["skopeo", "copy", "--all"]
        assert not any(arg.startswith("--dest-") for arg in argv)

    def test_buildx_command_uses_imagetools_create(self):
        cmds = mirror._copy_commands(self._item(), "docker", "buildx")
        assert cmds[0][:4] == ["docker", "buildx", "imagetools", "create"]


class TestCopyImage:
    def _item(self):
        return mirror.MirrorItem(
            source_ref="docker.io/volcanosh/vc-scheduler:v1.15.0",
            dest_repo="gco/dockerhub/volcanosh/vc-scheduler",
            dest_ref="reg/gco/dockerhub/volcanosh/vc-scheduler:v1.15.0",
        )

    def test_buildx_invocation(self):
        with patch.object(mirror.subprocess, "run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            mirror.copy_image(self._item(), runtime="docker", strategy="buildx")
        argv = mock_run.call_args[0][0]
        assert argv[:4] == ["docker", "buildx", "imagetools", "create"]
        assert "pull" not in argv and "push" not in argv

    def test_failure_raises(self):
        with patch.object(mirror.subprocess, "run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="manifest unknown")
            with pytest.raises(RuntimeError, match="image copy failed"):
                mirror.copy_image(self._item(), runtime="docker", strategy="buildx")


class _FakeEcr:
    """MagicMock ECR client with the exception classes the code branches on."""

    def __init__(self):
        self.client = MagicMock()

        class RepositoryAlreadyExistsException(Exception):
            pass

        class ImageNotFoundException(Exception):
            pass

        class RepositoryNotFoundException(Exception):
            pass

        self.client.exceptions.RepositoryAlreadyExistsException = RepositoryAlreadyExistsException
        self.client.exceptions.ImageNotFoundException = ImageNotFoundException
        self.client.exceptions.RepositoryNotFoundException = RepositoryNotFoundException


class TestEnsureRepository:
    _REPOSITORY = "gco/dockerhub/volcanosh/vc-scheduler"
    _RUN_TAGS = {
        "GcoLiveValidationRun": "run-123",
        "gco:project": "gco-live",
    }

    def test_creates_and_tags_atomically_when_missing(self):
        ecr = _FakeEcr().client

        created = mirror.ensure_repository(
            ecr,
            self._REPOSITORY,
            repository_tags=self._RUN_TAGS,
        )

        assert created is True
        ecr.create_repository.assert_called_once_with(
            repositoryName=self._REPOSITORY,
            tags=[
                {"Key": "GcoLiveValidationRun", "Value": "run-123"},
                {"Key": "gco:project", "Value": "gco-live"},
            ],
        )
        ecr.tag_resource.assert_not_called()

    def test_creation_callback_receives_exact_acknowledgement_synchronously(self):
        ecr = _FakeEcr().client
        repository = {
            "repositoryName": self._REPOSITORY,
            "repositoryArn": ("arn:aws:ecr:us-east-1:123456789012:repository/" + self._REPOSITORY),
            "registryId": "123456789012",
            "createdAt": "2026-07-17T00:00:00+00:00",
        }
        ecr.create_repository.return_value = {"repository": repository}
        observed = []

        assert (
            mirror.ensure_repository(
                ecr,
                self._REPOSITORY,
                repository_tags=self._RUN_TAGS,
                on_created=lambda acknowledgement: observed.append(acknowledgement),
            )
            is True
        )

        assert observed == [repository]

    def test_creation_callback_fails_closed_without_acknowledgement(self):
        ecr = _FakeEcr().client
        ecr.create_repository.return_value = {}

        with pytest.raises(RuntimeError, match="omitted its acknowledgement"):
            mirror.ensure_repository(
                ecr,
                self._REPOSITORY,
                repository_tags=self._RUN_TAGS,
                on_created=MagicMock(),
            )

    def test_existing_repository_is_never_tagged_or_adopted(self):
        ecr = _FakeEcr().client
        ecr.create_repository.side_effect = ecr.exceptions.RepositoryAlreadyExistsException()

        created = mirror.ensure_repository(
            ecr,
            self._REPOSITORY,
            repository_tags=self._RUN_TAGS,
        )

        assert created is False
        ecr.create_repository.assert_called_once_with(
            repositoryName=self._REPOSITORY,
            tags=[
                {"Key": "GcoLiveValidationRun", "Value": "run-123"},
                {"Key": "gco:project", "Value": "gco-live"},
            ],
        )
        ecr.tag_resource.assert_not_called()

    def test_a_created_repository_gets_the_lifecycle_policy_without_a_read(self):
        ecr = _FakeEcr().client
        logs: list[str] = []

        assert mirror.ensure_repository(ecr, self._REPOSITORY, log=logs.append) is True

        ecr.get_lifecycle_policy.assert_not_called()
        ecr.put_lifecycle_policy.assert_called_once_with(
            repositoryName=self._REPOSITORY, lifecyclePolicyText=lifecycle_policy_text()
        )
        assert logs == [
            f"  created ECR repository {self._REPOSITORY}",
            f"  put the ECR lifecycle policy on {self._REPOSITORY}",
        ]

    def test_an_existing_repository_without_a_policy_gets_it(self):
        ecr = _FakeEcr().client
        ecr.create_repository.side_effect = ecr.exceptions.RepositoryAlreadyExistsException()
        ecr.get_lifecycle_policy.side_effect = client_error("LifecyclePolicyNotFoundException")

        assert mirror.ensure_repository(ecr, self._REPOSITORY, log=lambda _line: None) is False

        ecr.get_lifecycle_policy.assert_called_once_with(repositoryName=self._REPOSITORY)
        ecr.put_lifecycle_policy.assert_called_once_with(
            repositoryName=self._REPOSITORY, lifecyclePolicyText=lifecycle_policy_text()
        )

    def test_an_existing_policy_is_never_replaced(self):
        ecr = _FakeEcr().client
        ecr.create_repository.side_effect = ecr.exceptions.RepositoryAlreadyExistsException()
        ecr.get_lifecycle_policy.return_value = {"lifecyclePolicyText": '{"rules": []}'}
        logs: list[str] = []

        assert mirror.ensure_repository(ecr, self._REPOSITORY, log=logs.append) is False

        ecr.put_lifecycle_policy.assert_not_called()
        assert logs == [f"  ECR repository {self._REPOSITORY} already exists"]

    @pytest.mark.parametrize("created", [True, False])
    def test_a_refused_policy_is_a_warning_and_the_mirror_goes_on(self, created):
        ecr = _FakeEcr().client
        if not created:
            ecr.create_repository.side_effect = ecr.exceptions.RepositoryAlreadyExistsException()
            ecr.get_lifecycle_policy.side_effect = client_error("LifecyclePolicyNotFoundException")
        ecr.put_lifecycle_policy.side_effect = client_error("AccessDeniedException")
        logs: list[str] = []

        assert mirror.ensure_repository(ecr, self._REPOSITORY, log=logs.append) is created

        assert logs[-1].startswith(
            f"  Warning: could not put the ECR lifecycle policy on {self._REPOSITORY}: "
        )
        assert "AccessDeniedException" in logs[-1]


class TestTagExists:
    def test_true_when_image_present(self):
        ecr = _FakeEcr().client
        ecr.describe_images.return_value = {"imageDetails": [{"imageTag": "v1.15.0"}]}
        assert mirror.tag_exists(ecr, "gco/dockerhub/volcanosh/vc-scheduler", "v1.15.0") is True

    def test_false_when_image_missing(self):
        ecr = _FakeEcr().client
        ecr.describe_images.side_effect = ecr.exceptions.ImageNotFoundException()
        assert mirror.tag_exists(ecr, "gco/dockerhub/volcanosh/vc-scheduler", "v1.15.0") is False

    def test_false_when_repo_missing(self):
        ecr = _FakeEcr().client
        ecr.describe_images.side_effect = ecr.exceptions.RepositoryNotFoundException()
        assert mirror.tag_exists(ecr, "gco/dockerhub/volcanosh/vc-scheduler", "v1.15.0") is False


class TestMirrorCliDryRun:
    def test_dry_run_makes_no_aws_or_docker_calls(self):
        """`gco images mirror --dry-run` prints the plan with no side effects."""
        from click.testing import CliRunner

        from cli.commands.images_cmd import images

        with (
            patch.object(mirror, "_account_id") as mock_acct,
            patch.object(mirror.subprocess, "run") as mock_run,
            patch.object(mirror.boto3, "client") as mock_client,
        ):
            result = CliRunner().invoke(images, ["mirror", "--region", "us-east-1", "--dry-run"])
        assert result.exit_code == 0, result.output
        mock_acct.assert_not_called()
        mock_run.assert_not_called()
        mock_client.assert_not_called()


class TestPlanMirror:
    """plan_mirror resolves the destination registry/repos without side effects."""

    def test_resolves_registry_and_images(self):
        with (
            patch.object(mirror, "_account_id", return_value="123456789012"),
            patch.object(
                mirror,
                "collect_source_refs",
                return_value=["docker.io/volcanosh/vc-scheduler:v1.15.0"],
            ),
        ):
            plan = mirror.plan_mirror("us-east-1", "gco/dockerhub")
        assert plan["region"] == "us-east-1"
        assert plan["registry"] == "123456789012.dkr.ecr.us-east-1.amazonaws.com/gco/dockerhub"
        assert plan["ecr_namespace"] == "gco/dockerhub"
        assert plan["images"] == [
            {
                "source_ref": "docker.io/volcanosh/vc-scheduler:v1.15.0",
                "dest_repo": "gco/dockerhub/volcanosh/vc-scheduler",
                "dest_ref": (
                    "123456789012.dkr.ecr.us-east-1.amazonaws.com"
                    "/gco/dockerhub/volcanosh/vc-scheduler:v1.15.0"
                ),
                "tag": "v1.15.0",
            }
        ]

    def test_defaults_namespace_from_cdk(self):
        with (
            patch.object(mirror, "_account_id", return_value="123456789012"),
            patch.object(mirror, "cdk_default_namespace", return_value="gco/dockerhub"),
            patch.object(
                mirror,
                "collect_source_refs",
                return_value=["docker.io/volcanosh/vc-scheduler:v1.15.0"],
            ),
        ):
            plan = mirror.plan_mirror("us-east-1")
        assert plan["ecr_namespace"] == "gco/dockerhub"
        assert plan["images"][0]["dest_repo"] == "gco/dockerhub/volcanosh/vc-scheduler"

    def test_makes_no_ecr_or_copy_calls(self):
        """plan_mirror resolves the account (STS) but never touches ECR or a runtime."""
        with (
            patch.object(mirror, "_account_id", return_value="123456789012"),
            patch.object(
                mirror,
                "collect_source_refs",
                return_value=["docker.io/volcanosh/vc-scheduler:v1.15.0"],
            ),
            patch.object(mirror.boto3, "client") as mock_client,
            patch.object(mirror.subprocess, "run") as mock_run,
        ):
            mirror.plan_mirror("us-east-1", "gco/dockerhub")
        mock_client.assert_not_called()
        mock_run.assert_not_called()


class TestMirrorStatus:
    """mirror_status reports per-image presence via ECR describe (read-only)."""

    def test_reports_mirrored_and_missing(self):
        refs = [
            "docker.io/volcanosh/vc-scheduler:v1.15.0",
            "docker.io/volcanosh/vc-controller-manager:v1.15.0",
        ]
        fake = _FakeEcr()

        def _describe(repositoryName, imageIds):
            if "vc-scheduler" in repositoryName:
                return {"imageDetails": [{"imageTag": "v1.15.0"}]}
            raise fake.client.exceptions.ImageNotFoundException()

        fake.client.describe_images.side_effect = _describe
        with (
            patch.object(mirror, "_account_id", return_value="123456789012"),
            patch.object(mirror.boto3, "client", return_value=fake.client),
        ):
            status = mirror.mirror_status("us-east-1", "gco/dockerhub", source_refs=refs)

        by_repo = {img["dest_repo"]: img["mirrored"] for img in status["images"]}
        assert by_repo["gco/dockerhub/volcanosh/vc-scheduler"] is True
        assert by_repo["gco/dockerhub/volcanosh/vc-controller-manager"] is False
        assert status["all_mirrored"] is False
        assert status["missing"] == [
            "123456789012.dkr.ecr.us-east-1.amazonaws.com"
            "/gco/dockerhub/volcanosh/vc-controller-manager:v1.15.0"
        ]

    def test_all_mirrored_true_when_every_tag_present(self):
        refs = ["docker.io/volcanosh/vc-scheduler:v1.15.0"]
        fake = _FakeEcr()
        fake.client.describe_images.return_value = {"imageDetails": [{"imageTag": "v1.15.0"}]}
        with (
            patch.object(mirror, "_account_id", return_value="123456789012"),
            patch.object(mirror.boto3, "client", return_value=fake.client),
        ):
            status = mirror.mirror_status("us-east-1", "gco/dockerhub", source_refs=refs)
        assert status["all_mirrored"] is True
        assert status["missing"] == []


class TestConfigurationInputs:
    def test_collect_source_refs_loads_default_charts_config(self):
        charts = _sample_charts()
        with patch.object(mirror, "load_charts_config", return_value=charts) as load:
            refs = mirror.collect_source_refs()

        load.assert_called_once_with()
        assert refs == [
            "docker.io/volcanosh/vc-controller-manager:v1.15.0",
            "docker.io/volcanosh/vc-scheduler:v1.15.0",
            "docker.io/volcanosh/vc-webhook-manager:v1.15.0",
        ]

    def test_load_charts_config_treats_empty_document_as_empty_mapping(self, tmp_path: Path):
        charts_path = tmp_path / "charts.yaml"
        charts_path.write_text("", encoding="utf-8")

        assert mirror.load_charts_config(charts_path) == {}

    def test_load_charts_config_rejects_nonmapping_document(self, tmp_path: Path):
        charts_path = tmp_path / "charts.yaml"
        charts_path.write_text("- volcano\n", encoding="utf-8")

        with pytest.raises(ValueError, match="did not parse to a mapping"):
            mirror.load_charts_config(charts_path)

    @pytest.mark.parametrize(
        "source_ref",
        ["docker.io/:v1.0", "docker.io/example/image:"],
    )
    def test_parse_source_ref_rejects_empty_repository_or_tag(self, source_ref: str):
        with pytest.raises(ValueError, match="could not parse source ref"):
            mirror.parse_source_ref(source_ref)

    def test_read_mirror_config_fails_closed_when_file_is_missing(self, tmp_path: Path):
        config = mirror.read_mirror_config(tmp_path / "missing.json")

        assert config == {"enabled": False, "ecr_namespace": "gco/dockerhub"}

    def test_read_mirror_config_fails_closed_for_invalid_json(self, tmp_path: Path):
        config_path = tmp_path / "cdk.json"
        config_path.write_text("{not-json", encoding="utf-8")

        assert mirror.read_mirror_config(config_path) == {
            "enabled": False,
            "ecr_namespace": "gco/dockerhub",
        }

    def test_read_mirror_config_defaults_to_project_namespace(self, tmp_path: Path):
        config_path = tmp_path / "cdk.json"
        config_path.write_text(
            json.dumps({"context": {"project_name": "research"}}),
            encoding="utf-8",
        )

        assert mirror.read_mirror_config(config_path) == {
            "enabled": False,
            "ecr_namespace": "research/dockerhub",
        }
        assert mirror.cdk_default_namespace(config_path) == "research/dockerhub"

    def test_read_mirror_config_defaults_to_stock_namespace_without_context(self, tmp_path: Path):
        config_path = tmp_path / "cdk.json"
        config_path.write_text(json.dumps({"context": None}), encoding="utf-8")

        assert mirror.read_mirror_config(config_path) == {
            "enabled": False,
            "ecr_namespace": "gco/dockerhub",
        }

    def test_read_mirror_config_normalizes_configured_namespace(self, tmp_path: Path):
        config_path = tmp_path / "cdk.json"
        config_path.write_text(
            json.dumps(
                {
                    "context": {
                        "project_name": "research",
                        "volcano_image_mirror": {
                            "enabled": True,
                            "ecr_namespace": "/shared/upstream/",
                        },
                    }
                }
            ),
            encoding="utf-8",
        )

        assert mirror.read_mirror_config(config_path) == {
            "enabled": True,
            "ecr_namespace": "shared/upstream",
        }

    def test_read_mirror_config_uses_project_namespace_when_override_is_empty(self, tmp_path: Path):
        config_path = tmp_path / "cdk.json"
        config_path.write_text(
            json.dumps(
                {
                    "context": {
                        "project_name": "research",
                        "volcano_image_mirror": {"ecr_namespace": "///"},
                    }
                }
            ),
            encoding="utf-8",
        )

        assert mirror.read_mirror_config(config_path) == {
            "enabled": False,
            "ecr_namespace": "research/dockerhub",
        }

    @staticmethod
    def _cdk_json(tmp_path: Path, block: object) -> Path:
        config_path = tmp_path / "cdk.json"
        config_path.write_text(
            json.dumps({"context": {"project_name": "research", "volcano_image_mirror": block}}),
            encoding="utf-8",
        )
        return config_path

    @pytest.mark.parametrize("value", ["false", "off", 1, None])
    def test_an_enabled_value_the_synth_rejects_is_an_error_not_truthiness(
        self, tmp_path: Path, value: object
    ):
        """MIRROR-FLAG: ``bool("false")`` is True, so the deploy path mirrored
        images for a cdk.json whose synth then fails; the flag now follows the
        regional stack's read_block_flag."""
        config_path = self._cdk_json(tmp_path, {"enabled": value})

        with pytest.raises(ConfigValidationError, match=r"volcano_image_mirror\.enabled must be"):
            mirror.read_mirror_config(config_path)
        # The namespace alone does not depend on the flag.
        assert mirror.cdk_default_namespace(config_path) == "research/dockerhub"

    def test_the_string_true_still_reads_as_true(self, tmp_path: Path):
        config_path = self._cdk_json(tmp_path, {"enabled": "TRUE"})

        assert mirror.read_mirror_config(config_path) == {
            "enabled": True,
            "ecr_namespace": "research/dockerhub",
        }

    def test_a_block_that_is_not_an_object_is_an_error(self, tmp_path: Path):
        config_path = self._cdk_json(tmp_path, "enabled")

        with pytest.raises(ConfigValidationError, match="volcano_image_mirror must be an object"):
            mirror.read_mirror_config(config_path)
        assert mirror.cdk_default_namespace(config_path) == "research/dockerhub"

    def test_a_json_boolean_is_read_without_importing_aws_cdk(self, tmp_path: Path):
        """A base install has no aws_cdk (the ``cdk`` extra); the common case
        must not import the config loader that needs it."""
        config_path = self._cdk_json(tmp_path, {"enabled": True})
        snippet = (
            "import sys\n"
            "from pathlib import Path\n"
            "from cli import _image_mirror\n"
            f"config = _image_mirror.read_mirror_config(Path({str(config_path)!r}))\n"
            "assert config['enabled'] is True, config\n"
            "assert 'gco.config.config_loader' not in sys.modules, 'config loader imported'\n"
            "assert 'aws_cdk' not in sys.modules, 'aws_cdk imported'\n"
            "print('ok')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", snippet],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "ok"

    def test_the_project_directorys_cdk_json_is_read_by_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Regression: the default was the cdk.json next to ``cli/``. An installed
        CLI has none there, so it mirrored into gco/dockerhub whatever the
        project's name, and the MCP server, whose in-process tools read the
        GCO_PROJECT_ROOT checkout, reported the toggle of a different file."""
        from cli import config as cli_config

        project = tmp_path / "project"
        project.mkdir()
        self._cdk_json(project, {"enabled": False})
        # What the MCP server's set_project_root(PROJECT_ROOT) does.
        monkeypatch.setattr(cli_config, "_project_root", project)
        assert mirror.read_mirror_config() == {
            "enabled": False,
            "ecr_namespace": "research/dockerhub",
        }
        assert mirror.cdk_default_namespace() == "research/dockerhub"

    def test_the_working_directorys_cdk_json_is_read_by_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from cli import config as cli_config

        self._cdk_json(tmp_path, {"enabled": False, "ecr_namespace": "research/mirror"})
        monkeypatch.setattr(cli_config, "_project_root", None)
        monkeypatch.chdir(tmp_path)
        assert mirror.read_mirror_config() == {
            "enabled": False,
            "ecr_namespace": "research/mirror",
        }

    def test_without_a_project_cdk_json_the_one_next_to_the_code_is_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A subdirectory of a checkout has no cdk.json; the checkout's still applies."""
        from cli import config as cli_config

        monkeypatch.setattr(cli_config, "_project_root", None)
        monkeypatch.chdir(tmp_path)
        assert mirror.read_mirror_config() == mirror.read_mirror_config(mirror._CDK_JSON)
        assert mirror.cdk_default_namespace() == mirror.cdk_default_namespace(mirror._CDK_JSON)

    def test_a_string_flag_is_read_on_an_install_without_aws_cdk(self, tmp_path: Path):
        """Regression: a flag that needs parsing imports the config loader, which
        imported aws_cdk at module level, so an install without the ``cdk`` extra
        (the ``images_mirror_plan`` MCP tool's) failed with ModuleNotFoundError
        instead of reading ``"true"`` or rejecting ``"false"``."""
        (tmp_path / "true").mkdir()
        (tmp_path / "false").mkdir()
        true_path = self._cdk_json(tmp_path / "true", {"enabled": "true"})
        false_path = self._cdk_json(tmp_path / "false", {"enabled": "false"})
        snippet = (
            "import importlib.abc, sys\n"
            "from pathlib import Path\n"
            "class NoCdk(importlib.abc.MetaPathFinder):\n"
            "    def find_spec(self, name, path, target=None):\n"
            "        if name.split('.')[0] in ('aws_cdk', 'jsii'):\n"
            "            raise ModuleNotFoundError(f'No module named {name!r}')\n"
            "sys.meta_path.insert(0, NoCdk())\n"
            "from cli import _image_mirror\n"
            "from gco.config.config_loader import ConfigValidationError\n"
            f"config = _image_mirror.read_mirror_config(Path({str(true_path)!r}))\n"
            "assert config['enabled'] is True, config\n"
            "try:\n"
            f"    _image_mirror.read_mirror_config(Path({str(false_path)!r}))\n"
            "except ConfigValidationError as exc:\n"
            "    assert 'must be true or false' in str(exc), exc\n"
            "else:\n"
            "    raise AssertionError('the string false was not rejected')\n"
            "print('ok')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", snippet],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "ok"


class TestRuntimeCapabilities:
    @pytest.mark.parametrize(
        ("available", "expected"),
        [
            ({"docker": "/usr/bin/docker", "finch": "/usr/bin/finch"}, "docker"),
            ({"finch": "/usr/bin/finch", "podman": "/usr/bin/podman"}, "finch"),
            ({"podman": "/usr/bin/podman"}, "podman"),
        ],
    )
    def test_detect_runtime_uses_supported_preference_order(self, available, expected):
        with patch.object(mirror.shutil, "which", side_effect=available.get):
            assert mirror.detect_runtime() == expected

    def test_detect_runtime_errors_when_no_supported_cli_exists(self):
        with (
            patch.object(mirror.shutil, "which", return_value=None),
            pytest.raises(RuntimeError, match="No container CLI found"),
        ):
            mirror.detect_runtime()

    @pytest.mark.parametrize(("returncode", "expected"), [(0, True), (1, False)])
    def test_buildx_probe_reflects_command_result(self, returncode: int, expected: bool):
        result = MagicMock(returncode=returncode)
        with patch.object(mirror.subprocess, "run", return_value=result) as run:
            assert mirror._runtime_has_buildx("docker") is expected

        run.assert_called_once_with(
            ["docker", "buildx", "version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
            check=False,
        )

    @pytest.mark.parametrize(
        "error",
        [OSError("runtime unavailable"), mirror.subprocess.TimeoutExpired("docker", 15)],
    )
    def test_buildx_probe_treats_runtime_errors_as_unsupported(self, error: Exception):
        with patch.object(mirror.subprocess, "run", side_effect=error):
            assert mirror._runtime_has_buildx("docker") is False

    @pytest.mark.parametrize(
        ("stdout", "stderr", "expected"),
        [
            ("usage: pull --all-platforms", "", True),
            ("", "options: --all-platforms", True),
            ("usage: pull --platform", "", False),
        ],
    )
    def test_all_platforms_probe_reads_stdout_and_stderr(
        self, stdout: str, stderr: str, expected: bool
    ):
        result = MagicMock(stdout=stdout, stderr=stderr)
        with patch.object(mirror.subprocess, "run", return_value=result) as run:
            assert mirror._runtime_supports_all_platforms("finch") is expected

        run.assert_called_once_with(
            ["finch", "pull", "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    @pytest.mark.parametrize(
        "error",
        [OSError("runtime unavailable"), mirror.subprocess.TimeoutExpired("finch", 15)],
    )
    def test_all_platforms_probe_treats_runtime_errors_as_unsupported(self, error: Exception):
        with patch.object(mirror.subprocess, "run", side_effect=error):
            assert mirror._runtime_supports_all_platforms("finch") is False


class TestAuthentication:
    def test_ecr_auth_decodes_credentials_from_requested_region(self):
        ecr = MagicMock()
        token = base64.b64encode(b"AWS:secret-token").decode()
        ecr.get_authorization_token.return_value = {
            "authorizationData": [{"authorizationToken": token}]
        }

        with patch.object(mirror.boto3, "client", return_value=ecr) as client:
            assert mirror.ecr_auth("eu-west-1") == ("AWS", "secret-token")

        client.assert_called_once_with("ecr", region_name="eu-west-1")
        ecr.get_authorization_token.assert_called_once_with()

    def test_runtime_login_streams_password_and_logs_success(self):
        logs = []
        result = MagicMock(returncode=0, stderr=b"")
        with patch.object(mirror.subprocess, "run", return_value=result) as run:
            mirror.runtime_login(
                "docker",
                "registry.example",
                "AWS",
                "secret-token",
                log=logs.append,
            )

        run.assert_called_once_with(
            [
                "docker",
                "login",
                "--username",
                "AWS",
                "--password-stdin",
                "registry.example",
            ],
            input=b"secret-token",
            capture_output=True,
            check=False,
        )
        assert logs == ["  authenticated docker to registry.example"]

    def test_runtime_login_surfaces_runtime_error_without_logging_success(self):
        logs = []
        result = MagicMock(returncode=1, stderr=b"credentials rejected")
        with (
            patch.object(mirror.subprocess, "run", return_value=result),
            pytest.raises(RuntimeError, match="credentials rejected"),
        ):
            mirror.runtime_login(
                "podman",
                "registry.example",
                "AWS",
                "secret-token",
                log=logs.append,
            )

        assert logs == []


class TestCopyExecution:
    def _item(self):
        return mirror.MirrorItem(
            source_ref="docker.io/example/image:v1",
            dest_repo="gco/dockerhub/example/image",
            dest_ref="registry.example/gco/dockerhub/example/image:v1",
        )

    def test_unknown_copy_strategy_is_rejected(self):
        with pytest.raises(ValueError, match="unknown copy strategy"):
            mirror._copy_commands(self._item(), "docker", "single-platform")

    def test_all_platform_commands_run_in_pull_tag_push_order(self):
        item = self._item()
        expected = mirror._copy_commands(item, "finch", "all-platforms")
        successful = [MagicMock(returncode=0, stdout="", stderr="") for _ in expected]

        with patch.object(mirror.subprocess, "run", side_effect=successful) as run:
            mirror.copy_image(item, runtime="finch", strategy="all-platforms")

        assert [invocation.args[0] for invocation in run.call_args_list] == expected

    def test_copy_stops_at_first_failed_command_and_uses_stdout_detail(self):
        item = self._item()
        results = [
            MagicMock(returncode=0, stdout="", stderr=""),
            MagicMock(returncode=1, stdout="tag rejected", stderr=""),
        ]

        with (
            patch.object(mirror.subprocess, "run", side_effect=results) as run,
            pytest.raises(RuntimeError, match="tag rejected"),
        ):
            mirror.copy_image(item, runtime="finch", strategy="all-platforms")

        assert run.call_count == 2
        assert run.call_args_list[-1].args[0][:2] == ["finch", "tag"]


class TestChildStdin:
    def test_children_never_read_the_callers_stdin(self):
        """MIRROR-STDIN: the MCP server runs the mirror in-process, where its
        stdin is the client's JSON-RPC stream. Every child gets /dev/null,
        except the login, which is fed the password."""
        item = mirror.MirrorItem(
            source_ref="docker.io/example/image:v1",
            dest_repo="gco/dockerhub/example/image",
            dest_ref="registry.example.com/gco/dockerhub/example/image:v1",
        )
        calls: list[tuple[list[str], dict[str, object]]] = []

        def run(cmd, **kwargs):
            calls.append((list(cmd), kwargs))
            return MagicMock(returncode=0, stdout="--all-platforms", stderr="")

        with patch.object(mirror.subprocess, "run", side_effect=run):
            mirror._runtime_has_buildx("docker")
            mirror._runtime_supports_all_platforms("finch")
            mirror.copy_image(item, runtime="docker", strategy="buildx", log=lambda _m: None)
            mirror.runtime_login("docker", "registry.example.com", "AWS", "token", log=print)

        assert [cmd[:2] for cmd, _ in calls] == [
            ["docker", "buildx"],
            ["finch", "pull"],
            ["docker", "buildx"],
            ["docker", "login"],
        ]
        for cmd, kwargs in calls:
            if cmd[1] == "login":
                assert kwargs["input"] == b"token" and "stdin" not in kwargs
            else:
                assert kwargs["stdin"] is subprocess.DEVNULL, cmd


class TestRegistryAuthfile:
    def test_holds_one_login_readable_only_by_its_owner(self):
        with mirror.registry_authfile("registry.example.com", "AWS", "secret-token") as path:
            authfile = Path(path)
            assert authfile.stat().st_mode & 0o777 == 0o600
            assert authfile.parent.stat().st_mode & 0o777 == 0o700
            document = json.loads(authfile.read_text(encoding="utf-8"))
        assert document == {
            "auths": {
                "registry.example.com": {
                    "auth": base64.b64encode(b"AWS:secret-token").decode(),
                }
            }
        }
        assert not authfile.exists()
        assert not authfile.parent.exists()

    def test_is_removed_when_a_copy_fails(self):
        seen: list[Path] = []

        def copy_that_fails() -> None:
            with mirror.registry_authfile("registry.example.com", "AWS", "secret-token") as path:
                seen.append(Path(path))
                raise RuntimeError("image copy failed")

        with pytest.raises(RuntimeError, match="image copy failed"):
            copy_that_fails()
        (authfile,) = seen
        assert not authfile.exists()
        assert not authfile.parent.exists()


class TestMirrorImages:
    def test_full_flow_creates_copies_skips_and_binds_creation_callback(self):
        fake = _FakeEcr()
        ecr = fake.client
        created_acknowledgements = {}

        def _create_repository(repositoryName, **_kwargs):
            if repositoryName.endswith("existing-image"):
                raise ecr.exceptions.RepositoryAlreadyExistsException()
            acknowledgement = {
                "repositoryName": repositoryName,
                "repositoryArn": f"arn:aws:ecr:us-west-2:123456789012:repository/{repositoryName}",
            }
            created_acknowledgements[repositoryName] = acknowledgement
            return {"repository": acknowledgement}

        def _describe_images(repositoryName, imageIds):
            if repositoryName.endswith("existing-image"):
                return {"imageDetails": [{"imageTags": [imageIds[0]["imageTag"]]}]}
            raise ecr.exceptions.ImageNotFoundException()

        ecr.create_repository.side_effect = _create_repository
        ecr.describe_images.side_effect = _describe_images
        refs = [
            "docker.io/example/new-image:v1",
            "docker.io/example/existing-image:v2",
        ]
        repository_tags = {"gco:project": "research", "owner": "tests"}
        on_created = MagicMock()
        logs = []

        with (
            patch.object(mirror, "_account_id", return_value="123456789012"),
            patch.object(mirror, "detect_runtime", return_value="docker"),
            patch.object(mirror, "resolve_copy_strategy", return_value="buildx"),
            patch.object(mirror, "ecr_auth", return_value=("AWS", "secret-token")),
            patch.object(mirror, "runtime_login") as runtime_login,
            patch.object(mirror, "copy_image") as copy_image,
            patch.object(mirror.boto3, "client", return_value=ecr),
        ):
            result = mirror.mirror_images(
                "us-west-2",
                "research/dockerhub",
                source_refs=refs,
                log=logs.append,
                repository_tags=repository_tags,
                on_repository_created=on_created,
            )

        registry_host = "123456789012.dkr.ecr.us-west-2.amazonaws.com"
        new_repo = "research/dockerhub/example/new-image"
        new_ref = f"{registry_host}/{new_repo}:v1"
        existing_ref = f"{registry_host}/research/dockerhub/example/existing-image:v2"
        assert result == {
            "registry": f"{registry_host}/research/dockerhub",
            "strategy": "buildx",
            "mirrored": [new_ref],
            "skipped": [existing_ref],
            "created_repositories": [new_repo],
        }
        on_created.assert_called_once_with(
            "us-west-2",
            created_acknowledgements[new_repo],
        )
        assert ecr.create_repository.call_count == 2
        assert all(
            invocation.kwargs["tags"]
            == [
                {"Key": "gco:project", "Value": "research"},
                {"Key": "owner", "Value": "tests"},
            ]
            for invocation in ecr.create_repository.call_args_list
        )
        runtime_login.assert_called_once()
        assert runtime_login.call_args.args == (
            "docker",
            registry_host,
            "AWS",
            "secret-token",
        )
        copy_image.assert_called_once()
        copied_item = copy_image.call_args.args[0]
        assert copied_item.source_ref == refs[0]
        assert copied_item.dest_ref == new_ref
        assert copy_image.call_args.kwargs["strategy"] == "buildx"
        assert any("skip (already mirrored)" in message for message in logs)
        # The new repository gets the lifecycle policy; the existing one has a
        # policy (the mock answers GetLifecyclePolicy), which is kept.
        ecr.put_lifecycle_policy.assert_called_once_with(
            repositoryName=new_repo, lifecyclePolicyText=lifecycle_policy_text()
        )
        ecr.get_lifecycle_policy.assert_called_once_with(
            repositoryName="research/dockerhub/example/existing-image"
        )

    def test_skopeo_force_copy_does_not_use_runtime_login_or_presence_probe(self):
        """skopeo gets the ECR login from a private auth file that exists only
        while the copies run, never from its command line."""
        source_ref = "docker.io/example/image:v1"
        registry_host = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
        copies: list[dict[str, object]] = []

        def run(argv, **_kwargs):
            authfile = Path(argv[argv.index("--dest-authfile") + 1])
            copies.append(
                {
                    "argv": argv,
                    "authfile": authfile,
                    "file_mode": authfile.stat().st_mode & 0o777,
                    "dir_mode": authfile.parent.stat().st_mode & 0o777,
                    "auths": json.loads(authfile.read_text(encoding="utf-8"))["auths"],
                }
            )
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch.object(mirror, "_account_id", return_value="123456789012"),
            patch.object(mirror, "detect_runtime", return_value="docker"),
            patch.object(mirror, "resolve_copy_strategy", return_value="skopeo"),
            patch.object(mirror, "ecr_auth", return_value=("AWS", "secret-token")),
            patch.object(mirror, "runtime_login") as runtime_login,
            patch.object(mirror, "ensure_repository", return_value=False),
            patch.object(mirror, "tag_exists") as tag_exists,
            patch.object(mirror.subprocess, "run", side_effect=run),
            patch.object(mirror.boto3, "client", return_value=MagicMock()),
        ):
            result = mirror.mirror_images(
                "us-east-1",
                "gco/dockerhub",
                source_refs=[source_ref],
                skip_existing=False,
            )

        runtime_login.assert_not_called()
        tag_exists.assert_not_called()
        (copy,) = copies
        argv = copy["argv"]
        assert argv[:3] == ["skopeo", "copy", "--all"]
        assert not any("secret-token" in arg for arg in argv)
        assert "--dest-creds" not in argv
        assert copy["file_mode"] == 0o600
        assert copy["dir_mode"] == 0o700
        assert copy["auths"] == {
            registry_host: {"auth": base64.b64encode(b"AWS:secret-token").decode()}
        }
        # Removed, with its directory, once the copies are done.
        assert not copy["authfile"].exists()
        assert not copy["authfile"].parent.exists()
        assert result["mirrored"] == [f"{registry_host}/gco/dockerhub/example/image:v1"]
        assert result["skipped"] == []
        assert result["created_repositories"] == []

    def test_defaults_namespace_and_sources_from_project_configuration(self, tmp_path: Path):
        charts_path = tmp_path / "charts.yaml"
        charts = _sample_charts()
        source_ref = "docker.io/example/image:v3"

        with (
            patch.object(
                mirror, "cdk_default_namespace", return_value="/research/dockerhub/"
            ) as ns,
            patch.object(mirror, "load_charts_config", return_value=charts) as load,
            patch.object(mirror, "collect_source_refs", return_value=[source_ref]) as collect,
            patch.object(mirror, "_account_id", return_value="123456789012"),
            patch.object(mirror, "detect_runtime", return_value="docker"),
            patch.object(mirror, "resolve_copy_strategy", return_value="buildx"),
            patch.object(mirror, "ecr_auth", return_value=("AWS", "secret-token")),
            patch.object(mirror, "runtime_login"),
            patch.object(mirror, "ensure_repository", return_value=False),
            patch.object(mirror, "tag_exists", return_value=False),
            patch.object(mirror, "copy_image") as copy_image,
            patch.object(mirror.boto3, "client", return_value=MagicMock()),
        ):
            result = mirror.mirror_images("us-east-2", charts_path=charts_path)

        ns.assert_called_once_with()
        load.assert_called_once_with(charts_path)
        collect.assert_called_once_with(charts)
        assert result["registry"].endswith("/research/dockerhub")
        assert copy_image.call_args.args[0].dest_repo == "research/dockerhub/example/image"

    def test_default_source_collection_uses_canonical_charts(self):
        expected_sources = mirror.collect_source_refs()
        registry_host = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
        expected_destinations = [
            item.dest_ref
            for item in mirror.plan_from_sources(
                expected_sources,
                registry_host,
                "gco/dockerhub",
            )
        ]

        with (
            patch.object(mirror, "cdk_default_namespace", return_value="gco/dockerhub"),
            patch.object(
                mirror,
                "load_charts_config",
                wraps=mirror.load_charts_config,
            ) as load_charts,
            patch.object(mirror, "_account_id", return_value="123456789012"),
            patch.object(mirror, "detect_runtime", return_value="docker"),
            patch.object(mirror, "resolve_copy_strategy", return_value="buildx"),
            patch.object(mirror, "ecr_auth", return_value=("AWS", "secret-token")),
            patch.object(mirror, "runtime_login"),
            patch.object(mirror, "ensure_repository", return_value=False) as ensure_repository,
            patch.object(mirror, "tag_exists", return_value=True),
            patch.object(mirror, "copy_image") as copy_image,
            patch.object(mirror.boto3, "client", return_value=MagicMock()),
        ):
            result = mirror.mirror_images("us-east-1")

        load_charts.assert_called_once_with()
        assert ensure_repository.call_count == len(expected_sources)
        copy_image.assert_not_called()
        assert result["mirrored"] == []
        assert result["skipped"] == expected_destinations


class TestRepositoryAcknowledgement:
    def test_creation_callback_rejects_acknowledgement_for_different_repository(self):
        ecr = _FakeEcr().client
        ecr.create_repository.return_value = {
            "repository": {"repositoryName": "gco/dockerhub/example/other"}
        }
        callback = MagicMock()

        with pytest.raises(RuntimeError, match="acknowledged a different repository"):
            mirror.ensure_repository(
                ecr,
                "gco/dockerhub/example/image",
                on_created=callback,
            )

        callback.assert_not_called()
