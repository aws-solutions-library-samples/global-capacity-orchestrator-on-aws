"""The image catalog is the service Dockerfile's stages, and every consumer reads it from there.

``gco.service_images`` replaced three hand-kept inventories (the CLI's shipped
image list, the regional stack's asset-hash excludes, the CI container-scan
matrix) that could — and did — drift: the CLI's copy was missing cost-monitor
entirely. Every service image is now a ``FROM runtime AS <service>`` stage of
``service_images/Dockerfile.service``, built with ``--target <service>`` and
``--build-arg SERVICE=<service>``. These tests pin both halves of that
arrangement.

The first half is the discovery itself, exercised against synthetic trees under
``tmp_path``: the stage convention, sorted deterministic output, the three
image families (platform services, container Lambdas, root images), the
directories and staging copies it must ignore, the loud failures for a stage
name that cannot become an image name, a repeated or missing stage, and a
``Dockerfile.<service>`` written the way services used to be added, and the
module's ``--github-matrix`` CLI.

The second half is the wiring, checked against the real repository, so a
consumer cannot quietly go back to a literal list or build the wrong stage: the
CLI inventory and the stack's known services must equal discovery, every
discovered service must actually be built by ``_create_container_images`` with
its own target and build arg (a stage nobody builds is dead weight; an unknown
service fails at synth), the security workflow must derive its scan matrix by
running this module and pass every field it emits, the shared build action
must hand the target and build args to every attempt, and every service image
must be built by some job in ``integration-tests.yml`` with a matching target
and build arg. Service names are compared against the shipped set as well, so
a rename has to be deliberate.
"""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from gco.service_images import (
    REPO_ROOT,
    SERVICE_BUILD_ARG,
    SERVICE_DOCKERFILE,
    ImageBuild,
    discover_image_builds,
    discover_services,
    main,
    service_build_args,
)

#: The service images this release ships. Discovery is authoritative at
#: runtime; this literal exists so a rename or an accidental deletion shows up
#: as a failing assertion rather than as silently smaller inventories
#: everywhere at once.
SHIPPED_SERVICES = {
    "cost-monitor",
    "health-monitor",
    "inference-monitor",
    "inference-proxy",
    "manifest-processor",
    "queue-processor",
}

#: A service Dockerfile reduced to the shape discovery reads: the builder and
#: runtime stages, and two service stages declared out of order.
_SERVICE_DOCKERFILE_TEXT = """\
# FROM runtime AS commented-out
FROM python:3.14.9-slim AS builder
ARG SERVICE
FROM scratch AS runtime
COPY --from=builder /rootfs/ /
FROM runtime AS zeta-service
CMD ["python", "-m", "zeta"]
FROM runtime AS alpha-service
CMD ["python", "-m", "alpha"]
"""


def _write(path: Path, text: str = "FROM scratch\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A synthetic repository with one of every discoverable shape."""
    _write(tmp_path / SERVICE_DOCKERFILE, _SERVICE_DOCKERFILE_TEXT)
    _write(tmp_path / "service_images" / "README.md", "# not a Dockerfile\n")
    _write(tmp_path / "service_images" / "build_scratch_rootfs.py", "")
    _write(tmp_path / "lambda" / "some-lambda" / "Dockerfile")
    _write(tmp_path / "lambda" / "some-lambda-build" / "Dockerfile")
    _write(tmp_path / "lambda" / "zip-packaged-lambda" / "handler.py", "")
    _write(tmp_path / "Dockerfile.cli")
    return tmp_path


def _service_build(service: str) -> ImageBuild:
    return ImageBuild(service, SERVICE_DOCKERFILE, ".", service, f"SERVICE={service}")


class TestDiscovery:
    def test_the_build_arg_names_the_service(self) -> None:
        assert service_build_args("health-monitor") == {"SERVICE": "health-monitor"}
        assert SERVICE_BUILD_ARG == "SERVICE"

    def test_services_are_the_stages_built_from_runtime_sorted(self, tree: Path) -> None:
        """The builder, runtime and commented-out stages are not services."""
        assert discover_services(tree) == ["alpha-service", "zeta-service"]

    def test_keywords_are_case_insensitive_and_from_flags_are_skipped(self, tree: Path) -> None:
        dockerfile = tree / SERVICE_DOCKERFILE
        dockerfile.write_text(
            dockerfile.read_text(encoding="utf-8")
            + "  from --platform=linux/amd64 RUNTIME as gamma-service\n",
            encoding="utf-8",
        )
        assert discover_services(tree) == ["alpha-service", "gamma-service", "zeta-service"]

    def test_a_stage_built_from_another_base_is_not_a_service(self, tree: Path) -> None:
        dockerfile = tree / SERVICE_DOCKERFILE
        dockerfile.write_text(
            dockerfile.read_text(encoding="utf-8")
            + "FROM alpha-service AS debug\nFROM python:3.14.9-slim\n",
            encoding="utf-8",
        )
        assert discover_services(tree) == ["alpha-service", "zeta-service"]

    def test_a_tree_without_the_service_dockerfile_has_no_services(self, tmp_path: Path) -> None:
        assert discover_services(tmp_path) == []
        _write(tmp_path / "service_images" / "README.md", "# no Dockerfile yet\n")
        assert discover_services(tmp_path) == []

    @pytest.mark.parametrize(
        "name", ["Dockerfile.health-monitor", "Dockerfile.service.bak", "Dockerfile"]
    )
    def test_a_dockerfile_of_its_own_in_service_images_fails_loudly(
        self, tree: Path, name: str
    ) -> None:
        """A service added the old way (or a stray backup) must not go unbuilt and unscanned."""
        _write(tree / "service_images" / name)
        with pytest.raises(ValueError, match=r"holds a single Dockerfile, Dockerfile\.service"):
            discover_services(tree)

    def test_the_guard_also_fires_without_a_service_dockerfile(self, tmp_path: Path) -> None:
        _write(tmp_path / "service_images" / "Dockerfile.health-monitor")
        with pytest.raises(ValueError, match=r"Add a service as a stage of it"):
            discover_services(tmp_path)

    def test_a_directory_named_like_a_dockerfile_is_not_a_stray_file(self, tree: Path) -> None:
        (tree / "service_images" / "Dockerfile.d").mkdir()
        assert discover_services(tree) == ["alpha-service", "zeta-service"]

    @pytest.mark.parametrize("name", ["trailing-", "double--hyphen", "x" * 64, "Upper"])
    def test_stage_names_ecr_would_refuse_fail_loudly(self, tree: Path, name: str) -> None:
        """ECR rejects a repository path segment ending in a hyphen or holding two."""
        dockerfile = tree / SERVICE_DOCKERFILE
        dockerfile.write_text(
            dockerfile.read_text(encoding="utf-8") + f"FROM runtime AS {name}\n", encoding="utf-8"
        )
        with pytest.raises(ValueError, match=r"is not a valid image name"):
            discover_services(tree)

    def test_a_stage_declared_twice_fails_loudly(self, tree: Path) -> None:
        dockerfile = tree / SERVICE_DOCKERFILE
        dockerfile.write_text(
            dockerfile.read_text(encoding="utf-8") + "FROM runtime AS zeta-service\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match=r"stage 'zeta-service' is declared more than once"):
            discover_services(tree)

    def test_a_service_dockerfile_without_service_stages_fails_loudly(self, tmp_path: Path) -> None:
        _write(tmp_path / SERVICE_DOCKERFILE, "FROM scratch AS runtime\n")
        with pytest.raises(ValueError, match=r"no service stage found"):
            discover_services(tmp_path)

    def test_builds_cover_the_three_families_with_their_contexts(self, tree: Path) -> None:
        assert discover_image_builds(tree) == [
            _service_build("alpha-service"),
            _service_build("zeta-service"),
            ImageBuild("some-lambda", "lambda/some-lambda/Dockerfile", "lambda/some-lambda"),
            ImageBuild("cli", "Dockerfile.cli", "."),
        ]

    def test_only_service_builds_carry_a_target_and_build_args(self, tree: Path) -> None:
        for build in discover_image_builds(tree):
            if build.dockerfile == SERVICE_DOCKERFILE:
                assert build.target == build.image
                assert build.build_args == f"{SERVICE_BUILD_ARG}={build.image}"
            else:
                assert (build.target, build.build_args) == ("", "")

    def test_generated_lambda_staging_copies_are_skipped(self, tree: Path) -> None:
        """``lambda/<name>-build/`` is build output, not a source image."""
        images = [build.image for build in discover_image_builds(tree)]
        assert "some-lambda-build" not in images

    def test_a_root_directory_named_like_a_dockerfile_is_not_an_image(self, tree: Path) -> None:
        (tree / "Dockerfile.d").mkdir()
        assert [b.image for b in discover_image_builds(tree)][-1] == "cli"

    def test_an_unusable_lambda_directory_name_fails_loudly(self, tree: Path) -> None:
        _write(tree / "lambda" / "Bad Name" / "Dockerfile")
        with pytest.raises(ValueError, match=r"is not a valid image name"):
            discover_image_builds(tree)


class TestCli:
    def test_github_matrix_emits_one_compact_object_per_image(
        self, tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(["--github-matrix", "--repo-root", str(tree)]) == 0
        stdout = capsys.readouterr().out
        assert "\n" not in stdout.strip(), "matrix output must be a single line for $GITHUB_OUTPUT"
        assert json.loads(stdout) == [
            {
                "image": b.image,
                "dockerfile": b.dockerfile,
                "context": b.context,
                "target": b.target,
                "build_args": b.build_args,
            }
            for b in discover_image_builds(tree)
        ]

    def test_human_output_is_indented(self, tree: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert main(["--repo-root", str(tree)]) == 0
        stdout = capsys.readouterr().out
        assert '\n  {\n    "image"' in stdout
        assert len(json.loads(stdout)) == 4

    def test_an_empty_tree_is_an_error_not_an_empty_matrix(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An empty matrix would silently scan nothing, so discovery must fail."""
        assert main(["--github-matrix", "--repo-root", str(tmp_path)]) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "no Dockerfiles discovered" in captured.err

    def test_the_default_repo_root_is_this_checkout(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(["--github-matrix"]) == 0
        images = {row["image"] for row in json.loads(capsys.readouterr().out)}
        assert images >= SHIPPED_SERVICES


class TestShippedRepository:
    def test_discovery_finds_exactly_the_shipped_services(self) -> None:
        assert set(discover_services()) == SHIPPED_SERVICES

    def test_the_service_dockerfile_is_the_only_one_in_its_directory(self) -> None:
        assert (REPO_ROOT / SERVICE_DOCKERFILE).is_file()
        assert sorted(p.name for p in (REPO_ROOT / "service_images").glob("Dockerfile*")) == [
            "Dockerfile.service"
        ]

    def test_the_cli_inventory_is_discovery(self) -> None:
        """``gco images`` must not carry its own copy of the catalog (it drifted)."""
        from cli import images

        assert tuple(discover_services()) == images._MAINTAINED_IMAGES

    def test_the_stacks_known_services_are_discovery(self) -> None:
        from gco.stacks import regional_stack

        assert set(discover_services()) == regional_stack._SERVICE_IMAGES

    def test_every_discovered_service_is_built_by_the_regional_stack(self) -> None:
        """A stage with no asset is dead weight; an asset with no stage fails synth."""
        source = (REPO_ROOT / "gco" / "stacks" / "regional" / "images.py").read_text(
            encoding="utf-8"
        )
        built = set(re.findall(r'_service_image_asset\(\s*"\w+",\s*"([a-z0-9-]+)"', source))
        assert built == set(discover_services())

    @pytest.mark.parametrize("service", sorted(SHIPPED_SERVICES))
    def test_each_service_asset_builds_its_own_stage_with_its_build_arg(self, service: str) -> None:
        from gco.stacks import regional_stack

        with patch("gco.stacks.regional.images.ecr_assets.DockerImageAsset") as image_asset:
            asset = regional_stack.GCORegionalStack._service_image_asset(
                object(),  # type: ignore[arg-type]  # the stand-in asset needs no real scope
                "ServiceImage",
                service,
            )
        assert asset is image_asset.return_value
        kwargs = image_asset.call_args.kwargs
        assert kwargs["directory"] == "."
        assert kwargs["file"] == SERVICE_DOCKERFILE
        assert kwargs["target"] == service
        assert kwargs["build_args"] == {"SERVICE": service}
        assert kwargs["exclude"] == list(regional_stack._SERVICE_IMAGE_COMMON_EXCLUDES)
        assert kwargs["platform"].platform == "linux/amd64"

    def test_an_unknown_service_fails_at_synth_not_at_the_image_build(self) -> None:
        from gco.stacks import regional_stack

        with (
            patch("gco.stacks.regional.images.ecr_assets.DockerImageAsset") as image_asset,
            pytest.raises(ValueError, match=r"has no service stage 'no-such-service'"),
        ):
            regional_stack.GCORegionalStack._service_image_asset(
                object(),  # type: ignore[arg-type]
                "ServiceImage",
                "no-such-service",
            )
        image_asset.assert_not_called()


#: Workflows that build images through the shared build action.
_IMAGE_BUILD_WORKFLOWS = ("integration-tests.yml", "security.yml", "cve-scan.yml")


class TestWorkflowWiring:
    @staticmethod
    def _workflow(name: str) -> dict:
        return yaml.safe_load((REPO_ROOT / ".github" / "workflows" / name).read_text())

    @classmethod
    def _build_steps(cls, name: str) -> list[dict]:
        return [
            step
            for job in cls._workflow(name)["jobs"].values()
            for step in job.get("steps") or []
            if (step.get("with") or {}).get("file")
        ]

    def test_the_container_scan_matrix_is_discovered_not_listed(self) -> None:
        workflow = self._workflow("security.yml")
        discover = workflow["jobs"]["security-discover-images"]
        commands = " ".join(step.get("run", "") for step in discover["steps"])
        assert "gco.service_images --github-matrix" in commands
        assert discover["outputs"]["matrix"] == "${{ steps.discover.outputs.matrix }}"

        scan = workflow["jobs"]["security-trivy-container-scan"]
        needs = scan["needs"]
        assert "security-discover-images" in ([needs] if isinstance(needs, str) else needs)
        assert scan["strategy"]["matrix"] == (
            "${{ fromJSON(needs.security-discover-images.outputs.matrix) }}"
        )

    @pytest.mark.parametrize(
        ("workflow", "job"),
        [("security.yml", "security-trivy-container-scan"), ("cve-scan.yml", "container-scan")],
    )
    def test_the_container_scans_consume_every_discovered_field(
        self, workflow: str, job: str
    ) -> None:
        """The build step must read every key the matrix rows carry."""
        scan = self._workflow(workflow)["jobs"][job]
        build = next(step for step in scan["steps"] if step.get("name") == "Build image")
        assert build["with"]["context"] == "${{ matrix.context }}"
        assert build["with"]["file"] == "${{ matrix.dockerfile }}"
        assert build["with"]["target"] == "${{ matrix.target }}"
        assert build["with"]["build-args"] == "${{ matrix.build_args }}"
        assert build["with"]["tags"] == "${{ matrix.image }}:scan"
        # The keys read above are every field a matrix row carries.
        assert {field.name for field in dataclasses.fields(ImageBuild)} == {
            "image",
            "dockerfile",
            "context",
            "target",
            "build_args",
        }

    def test_the_build_action_hands_target_and_build_args_to_every_attempt(self) -> None:
        action = yaml.safe_load(
            (
                REPO_ROOT / ".github" / "actions" / "build-image-with-retry" / "action.yml"
            ).read_text()
        )
        assert action["inputs"]["target"]["default"] == ""
        assert action["inputs"]["build-args"]["default"] == ""
        attempts = [
            step
            for step in action["runs"]["steps"]
            if str(step.get("uses", "")).startswith("docker/build-push-action@")
        ]
        assert len(attempts) == 3
        for attempt in attempts:
            assert attempt["with"]["target"] == "${{ inputs.target }}"
            assert attempt["with"]["build-args"] == "${{ inputs.build-args }}"

    def test_every_service_image_is_built_by_an_integration_job(self) -> None:
        """Building an image in CI is how its runtime contract gets exercised."""
        built = {
            step["with"].get("target")
            for step in self._build_steps("integration-tests.yml")
            if step["with"]["file"] == SERVICE_DOCKERFILE
        }
        missing = set(discover_services()) - built
        assert not missing, f"service images built by no integration job: {sorted(missing)}"

    @pytest.mark.parametrize("workflow", _IMAGE_BUILD_WORKFLOWS)
    def test_every_service_build_passes_its_target_as_the_service_build_arg(
        self, workflow: str
    ) -> None:
        """A target with another service's build arg would ship mismatched dependencies."""
        services = set(discover_services())
        for step in self._build_steps(workflow):
            arguments = step["with"]
            if arguments["file"] != SERVICE_DOCKERFILE:
                continue
            target = arguments.get("target")
            assert target in services, f"{workflow}: {step['name']}: target {target!r}"
            assert arguments.get("build-args") == f"{SERVICE_BUILD_ARG}={target}", step["name"]
            assert arguments["tags"].split(":")[0] == target, step["name"]

    def test_every_workflow_image_build_names_a_real_dockerfile(self) -> None:
        for name in _IMAGE_BUILD_WORKFLOWS:
            for step in self._build_steps(name):
                referenced = step["with"]["file"]
                if "${{" not in referenced:
                    assert (REPO_ROOT / referenced).is_file(), f"{name}: {referenced}"


@pytest.mark.parametrize(
    ("dockerfile", "context"),
    [
        pytest.param("FROM scratch\nCOPY handler.py .\n", "lambda/demo", id="own-directory"),
        pytest.param(
            "FROM scratch\nCOPY lambda/demo/handler.py requirements-lock.txt ./\n",
            ".",
            id="repository-paths",
        ),
        pytest.param(
            "FROM scratch\ncopy --chown=1000:1000 --chmod=0644 lambda/demo/handler.py .\n",
            ".",
            id="flags-and-lowercase",
        ),
        pytest.param("FROM scratch\nADD lambda/demo/data.tar /opt/\n", ".", id="add"),
        # Only a source counts: a destination under lambda/ is no repository path.
        pytest.param("FROM scratch\nCOPY handler.py lambda/demo/\n", "lambda/demo", id="dest"),
        pytest.param("FROM scratch\nRUN echo lambda/demo\n", "lambda/demo", id="not-a-copy"),
    ],
)
def test_a_container_lambda_builds_from_the_root_only_when_it_copies_repository_paths(
    tmp_path: Path, dockerfile: str, context: str
) -> None:
    """The context is read from the Dockerfile, so CI builds each image as its asset does."""
    _write(tmp_path / "lambda" / "demo" / "Dockerfile", dockerfile)

    (build,) = [b for b in discover_image_builds(tmp_path) if b.image == "demo"]

    assert (build.dockerfile, build.context) == ("lambda/demo/Dockerfile", context)


def test_the_tls_certificate_manager_builds_from_the_root_and_the_helm_installer_does_not() -> None:
    """The two container Lambdas the lock constrains, built where their CDK assets build them."""
    builds = {b.image: b.context for b in discover_image_builds()}

    assert builds["tls-certificate-manager"] == "."
    assert builds["helm-installer"] == "lambda/helm-installer"
