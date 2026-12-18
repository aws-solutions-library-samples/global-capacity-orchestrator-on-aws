"""Building the generated Lambda assets, and the entry points that prepare them.

``AssetBuildsMixin`` holds the :class:`cli.stacks.StackManager` methods that
build each asset (a pip install for kubectl-applier-simple, a Docker build
context for helm-installer, ``npm ci`` for the inference streaming proxy) and
copy the shared Lambda sources into place before a deploy.
:func:`prepare_cdk_assets` is the build-only entry point (the
``build-lambda-package`` CI action); :func:`cdk_asset_consumer` is what
``app.py`` and the other CDK callers hold while they synthesize, so the builds
cannot change under them. The build manifest and publication protocol is in
:mod:`cli.stacks.assets`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from gco.lambda_shared_sources import LAMBDA_SHARED_SOURCE_TARGETS
from gco.stacks.constants import LAMBDA_SOURCE_ASSET_EXCLUDE

from .assets import (
    _HELM_CDK_ASSET,
    _INFERENCE_STREAMING_CDK_ASSET,
    _KUBECTL_CDK_ASSET,
    _REQUIREMENTS_LOCK,
    _SUPPORTABILITY_CDK_ASSET,
    CDK_ASSET_SPECS,
    _asset_build_is_fresh,
    _asset_build_is_fresh_unlocked,
    _asset_thread_state,
    _lambda_asset_lock,
    _prepare_lambda_asset,
    check_asset_sources_readable,
)
from .base import StackManagerBase
from .file_locks import _env_timeout_seconds

#: The caches the stacks leave out of every zipped Lambda source directory,
#: left out of the CLI's own builds the same way.
_LAMBDA_SOURCE_COPY_IGNORE_PATTERNS = LAMBDA_SOURCE_ASSET_EXCLUDE
#: Lambda's quota on the unzipped contents of a .zip deployment package,
#: layers included: 250 MB, where Lambda's MB is 1,024 KB. The kubectl-applier
#: function uses no layers, so its build tree is the whole package.
_LAMBDA_ZIP_UNZIPPED_LIMIT_BYTES = 250 * 1024 * 1024
#: Above this share of the quota a build still publishes, with a warning.
_LAMBDA_ZIP_WARN_FRACTION = 0.9
#: How many of a package's largest top-level directories a size report names.
_LAMBDA_ZIP_SIZE_REPORT_DIRECTORIES = 5

# 10 minutes for one pip or npm install of a Lambda asset: well above a cold
# install, and below the asset-lock wait (file_locks). The install runs under the
# exclusive asset lock, so without a bound a hung download would block every
# other deploy, synth and pytest session behind it.
_ASSET_BUILD_TIMEOUT_SECONDS_DEFAULT = 600.0
#: How much of a failed install's stderr an error quotes: the end, where pip
#: and npm print the error after any warnings.
_ASSET_BUILD_STDERR_TAIL_CHARS = 2000

_CDK_ASSET_CONSUMER_MAX_ATTEMPTS = 3


def _asset_build_timeout_seconds() -> float:
    """Return how long one pip or npm install of a Lambda asset may run."""
    return _env_timeout_seconds(
        "GCO_ASSET_BUILD_TIMEOUT_SECONDS", _ASSET_BUILD_TIMEOUT_SECONDS_DEFAULT
    )


def _lambda_zip_unzipped_size(root: Path) -> tuple[int, list[tuple[str, int]]]:
    """Return the bytes a zip asset tree unpacks to and its largest top-level directories.

    cdk-assets zips every file below the staged copy, following symlinks, so a
    symlinked file counts at its target's size and a dangling one adds
    nothing. The CLI's builds contain no symlinks: wheels cannot carry them
    and the builders' copies dereference them.

    Returns:
        The total size in bytes and up to ``_LAMBDA_ZIP_SIZE_REPORT_DIRECTORIES``
        ``(directory name, bytes)`` pairs, largest first.
    """
    total = 0
    directories: dict[str, int] = {}
    for directory, _subdirectories, files in os.walk(root):
        for name in files:
            path = Path(directory, name)
            if not path.is_file():
                continue
            size = path.stat().st_size
            total += size
            parts = path.relative_to(root).parts
            if len(parts) > 1:
                directories[parts[0]] = directories.get(parts[0], 0) + size
    largest = sorted(directories.items(), key=lambda item: (-item[1], item[0]))
    return total, largest[:_LAMBDA_ZIP_SIZE_REPORT_DIRECTORIES]


def _mebibytes(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MiB"


def _check_lambda_zip_size(root: Path, *, display_name: str, remedy: str) -> None:
    """Fail a zip Lambda build that Lambda would reject; warn when it nears the quota.

    Lambda enforces the unzipped-size quota only when CloudFormation creates or
    updates the function, after the deploy's earlier stacks have gone through.
    Measuring the staged tree fails the build before anything is deployed and
    names what takes the space.

    Raises:
        RuntimeError: when the tree is larger than the quota.
    """
    total, largest = _lambda_zip_unzipped_size(root)
    limit = _LAMBDA_ZIP_UNZIPPED_LIMIT_BYTES
    if total <= limit * _LAMBDA_ZIP_WARN_FRACTION:
        return
    breakdown = ", ".join(f"{name}/ {_mebibytes(size)}" for name, size in largest)
    measurement = (
        f"{display_name} unzips to {_mebibytes(total)} ({total:,} bytes), "
        f"{total / limit:.0%} of Lambda's {limit // (1024 * 1024)} MiB ({limit:,} bytes) "
        f"limit for a .zip deployment package. Largest directories: {breakdown or 'none'}."
    )
    if total > limit:
        raise RuntimeError(f"{measurement} Lambda rejects a larger package: {remedy}.")
    # stderr, like the build progress: this runs inside the CDK app too.
    print(f"  Warning: {measurement}", file=sys.stderr)


def _stderr_tail(stderr: str | bytes | None) -> str:
    """Return the end of an install's stderr, where pip and npm print the error.

    ``subprocess.TimeoutExpired`` carries the partial output as bytes even
    when the command ran with ``text=True``.
    """
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    text = (stderr or "").strip()
    if len(text) > _ASSET_BUILD_STDERR_TAIL_CHARS:
        return "..." + text[-_ASSET_BUILD_STDERR_TAIL_CHARS:]
    return text


def _asset_build_timed_out(
    what: str, timeout: float, exc: subprocess.TimeoutExpired
) -> RuntimeError:
    """Describe an install ``subprocess.run`` stopped after ``timeout`` seconds."""
    message = (
        f"{what} did not finish within {timeout:.0f}s and was stopped. Check that it can "
        "reach its package registry and retry, or raise GCO_ASSET_BUILD_TIMEOUT_SECONDS "
        "to wait longer."
    )
    tail = _stderr_tail(exc.stderr)
    if tail:
        message += f" Last output:\n{tail}"
    return RuntimeError(message)


def _atomic_copy_file(source: Path, target: Path) -> None:
    """Replace one checked-in Lambda source copy without exposing partial bytes."""
    temporary = target.with_name(f".{target.name}.tmp-{uuid.uuid4().hex}")
    try:
        shutil.copy2(source, temporary)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


#: Environment marker ``Dockerfile.cli`` sets in the ``gco-dev`` image that
#: ``scripts/install-cli-container.sh`` builds and its ``gco`` shell function runs.
DEV_CONTAINER_ENV_VAR = "GCO_DEV_CONTAINER"

#: Runtime npm prefix the image's Dockerfile has set since v5.4.0. It identifies a
#: ``gco-dev`` image built before :data:`DEV_CONTAINER_ENV_VAR` existed, which
#: is exactly the stale image a toolchain-pin error is most likely to come from.
DEV_CONTAINER_NPM_PREFIX = "/root/.npm-global"


def _running_in_dev_container() -> bool:
    """Return whether this CLI runs inside the ``gco-dev`` container.

    The shell function from ``scripts/install-cli-container.sh`` runs the CLI in the
    ``gco-dev`` image, so the toolchain a pin check sees (npm, the CDK CLI,
    kubectl) is the image's rather than the host's. Installing a tool on the
    host never changes it; rebuilding the image does.
    """
    if os.environ.get(DEV_CONTAINER_ENV_VAR) == "1":
        return True
    return os.environ.get("NPM_CONFIG_PREFIX") == DEV_CONTAINER_NPM_PREFIX


def _npm_pin_remedy(required_npm: str) -> str:
    """Return how to get the npm the inference streaming Lambda pins."""
    if _running_in_dev_container():
        return (
            "This command runs in the CLI container, whose npm comes from the image, "
            "so installing npm on the host does not change it. The image was built from a "
            "different release than this checkout: rebuild it by running "
            "./scripts/install-cli-container.sh from the repository root on the host, then rerun "
            "the command."
        )
    return f"Run: npm install --global npm@{required_npm}"


def prepare_cdk_assets(project_root: str | Path) -> None:
    """Prepare every ignored Lambda asset consumed by the CDK application.

    This is the shared entry point for build-only callers. CDK consumers must
    use :func:`cdk_asset_consumer` so the resulting paths remain immutable
    until app construction and synthesis finish.
    """
    # The assembled class, so a builder patched or stubbed on StackManager applies.
    from . import StackManager

    manager = StackManager.__new__(StackManager)
    manager.project_root = Path(project_root)
    manager._ensure_lambda_build()


def _thread_asset_consumers() -> dict[str, int]:
    return _asset_thread_state.active_consumers


@contextmanager
def cdk_asset_consumer(project_root: str | Path) -> Iterator[None]:
    """Hold source-current generated assets stable through CDK synthesis.

    Preparation runs before any shared locks are acquired. The complete set of
    canonical paths is then locked in deterministic order and every completion
    manifest is revalidated while publishers are excluded. A stale observation
    releases all locks and retries preparation; repeated source churn fails
    closed instead of exposing CDK to a missing or mixed-version tree.
    """
    root = Path(project_root)
    root_key = os.path.normcase(os.path.abspath(root))
    active = _thread_asset_consumers()
    if root_key in active:
        active[root_key] += 1
        try:
            yield
        finally:
            active[root_key] -= 1
        return

    stale_assets: list[str] = []
    # Attempt 0 validates under shared locks without preparing anything: when
    # every asset is already source-current (always true in CI, where the
    # composite build action runs first, and true locally on any second run)
    # the consumer takes no exclusive lock and does one hash pass. Concurrent
    # consumers — xdist workers — therefore proceed in parallel instead of
    # serialising behind the publisher lock. Later attempts keep the original
    # prepare-then-revalidate budget for genuinely stale trees.
    for attempt in range(_CDK_ASSET_CONSUMER_MAX_ATTEMPTS + 1):
        if attempt:
            prepare_cdk_assets(root)
        resolved_assets = []
        for spec in CDK_ASSET_SPECS:
            source_dir, build_dir = spec.paths(root)
            # Include a source-backed path even during the publisher's
            # final-to-backup rename gap, when the canonical build is absent.
            if source_dir.exists() or build_dir.exists():
                resolved_assets.append((spec, source_dir, build_dir))

        with ExitStack() as locks:
            for _spec, _source_dir, build_dir in sorted(
                resolved_assets,
                key=lambda item: str(item[2]),
            ):
                locks.enter_context(_lambda_asset_lock(build_dir, exclusive=False))

            stale_assets = [
                spec.name
                for spec, source_dir, build_dir in resolved_assets
                if not _asset_build_is_fresh_unlocked(
                    source_dir,
                    build_dir,
                    source_inputs=spec.source_inputs,
                    project_inputs=spec.project_inputs,
                    copied_files=spec.copied_files,
                )
            ]
            if stale_assets:
                continue

            active[root_key] = 1
            try:
                yield
            finally:
                active.pop(root_key, None)
            return

    names = ", ".join(stale_assets) or "unknown assets"
    raise RuntimeError(
        "Generated CDK assets changed repeatedly while acquiring consumer locks: "
        f"{names}. Stop concurrent source edits and retry."
    )


class AssetBuildsMixin(StackManagerBase):
    """Build the generated Lambda assets and sync the shared Lambda sources."""

    @staticmethod
    def _kubectl_build_is_fresh(source_dir: Path, build_dir: Path) -> bool:
        """Return whether the kubectl build has a valid full-tree completion proof."""
        return _asset_build_is_fresh(
            source_dir,
            build_dir,
            source_inputs=_KUBECTL_CDK_ASSET.source_inputs,
            project_inputs=_KUBECTL_CDK_ASSET.project_inputs,
            copied_files=_KUBECTL_CDK_ASSET.copied_files,
        )

    @staticmethod
    def _helm_build_is_fresh(source_dir: Path, build_dir: Path) -> bool:
        """Return whether the Helm build has a valid full-tree completion proof."""
        return _asset_build_is_fresh(
            source_dir,
            build_dir,
            source_inputs=_HELM_CDK_ASSET.source_inputs,
            project_inputs=_HELM_CDK_ASSET.project_inputs,
        )

    @staticmethod
    def _inference_streaming_build_is_fresh(source_dir: Path, build_dir: Path) -> bool:
        """Return whether the Node build has a valid full-tree completion proof."""
        return _asset_build_is_fresh(
            source_dir,
            build_dir,
            source_inputs=_INFERENCE_STREAMING_CDK_ASSET.source_inputs,
        )

    @staticmethod
    def _supportability_build_is_fresh(source_dir: Path, build_dir: Path) -> bool:
        """Return whether the supportability build has a full-tree proof."""
        return _asset_build_is_fresh(
            source_dir,
            build_dir,
            source_inputs=_SUPPORTABILITY_CDK_ASSET.source_inputs,
            project_inputs=_SUPPORTABILITY_CDK_ASSET.project_inputs,
        )

    def _ensure_lambda_build(self) -> None:
        """Atomically prepare every generated Lambda asset when source-stale.

        Every builder takes its per-asset interprocess lock, repairs an
        interrupted publish, and rechecks freshness before doing installation
        work. Concurrent app evaluations therefore either reuse one complete
        final tree or publish another complete tree; they never share a
        directory while pip/npm/copy operations are mutating it.
        """
        for spec, builder in (
            (_KUBECTL_CDK_ASSET, self._build_kubectl_lambda),
            (_HELM_CDK_ASSET, self._build_helm_installer_lambda),
            (_INFERENCE_STREAMING_CDK_ASSET, self._build_inference_streaming_proxy_lambda),
            (_SUPPORTABILITY_CDK_ASSET, self._build_supportability_lambda),
        ):
            source_dir, _build_dir = spec.paths(self.project_root)
            if source_dir.exists():
                builder()

            # Best effort — don't fail the deploy further

    def ensure_asset_sources_readable(self) -> None:
        """Run :func:`check_asset_sources_readable` once per manager.

        A multi-stack deploy calls ``deploy`` once per stack; the checkout's
        modes are only walked on the first call. ``gco upgrade`` calls it before
        its teardown, so a checkout that could not be redeployed stops the
        upgrade before any stack is touched.

        Raises:
            AssetPermissionError: when a deployable source is owner-only.
        """
        if getattr(self, "_asset_sources_checked", False):
            return
        check_asset_sources_readable(self.project_root)
        self._asset_sources_checked = True

    def _sync_lambda_sources(self) -> None:
        """Atomically synchronize canonical shared files before asset ensures.

        Checked-in copies keep raw CDK evaluation deterministic. Deploy updates
        those copies before generated assets are checked, and never mutates a
        generated final build tree in place. The source->targets mapping lives
        in ``gco.lambda_shared_sources`` so deploy packaging, diagram
        reconciliation, and commit-time identity tests consume one
        dependency-light inventory.
        """
        if getattr(self, "_lambda_sources_synced", False):
            return

        for source_rel, target_rels in LAMBDA_SHARED_SOURCE_TARGETS.items():
            shared_source = self.project_root / source_rel
            if not shared_source.exists():
                continue
            for target_rel in target_rels:
                target = self.project_root / target_rel
                if target.parent.exists():
                    _atomic_copy_file(shared_source, target)
        self._lambda_sources_synced = True

    def _rebuild_lambda_packages(self) -> None:
        """Compatibility wrapper for a source-current atomic asset ensure."""
        if getattr(self, "_lambda_packages_rebuilt", False):
            return
        self._ensure_lambda_build()
        self._lambda_packages_rebuilt = True

    def _build_lambda_packages(self) -> None:
        """Source-check and atomically publish all generated Lambda packages."""
        self._build_kubectl_lambda()
        self._build_helm_installer_lambda()
        self._build_inference_streaming_proxy_lambda()
        self._build_supportability_lambda()

    def _build_kubectl_lambda(self) -> None:
        """Build the kubectl-applier-simple Lambda package.

        pip installs ``requirements.txt`` constrained by the project's
        ``requirements-lock.txt``, so the indirect dependencies are the locked
        ones too. The lock is read where it is and not copied into the package.
        """
        source_dir, build_dir = _KUBECTL_CDK_ASSET.paths(self.project_root)
        requirements = source_dir / "requirements.txt"
        if not source_dir.is_dir() or not requirements.is_file():
            return
        display_name = "kubectl-applier-simple Lambda package"

        def build(staging_dir: Path) -> None:
            shutil.copy2(source_dir / "handler.py", staging_dir / "handler.py")
            for name in _KUBECTL_CDK_ASSET.copied_files:
                shutil.copy2(source_dir / name, staging_dir / name)
            shutil.copy2(requirements, staging_dir / "requirements.txt")
            shutil.copytree(source_dir / "manifests", staging_dir / "manifests")
            timeout = _asset_build_timeout_seconds()
            try:
                result = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - static pip arguments and project-owned paths
                    [
                        sys.executable,
                        "-m",
                        "pip",
                        "install",
                        "-r",
                        str(requirements),
                        "-c",
                        str(self.project_root / _REQUIREMENTS_LOCK),
                        "-t",
                        str(staging_dir),
                        "--upgrade",
                        "--platform",
                        "manylinux2014_x86_64",
                        "--only-binary=:all:",
                        "--quiet",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise _asset_build_timed_out(
                    "pip install of the kubectl-applier-simple Lambda dependencies", timeout, exc
                ) from exc
            if result.returncode != 0:
                raise RuntimeError(
                    "kubectl Lambda dependency installation failed: " + _stderr_tail(result.stderr)
                )
            _check_lambda_zip_size(
                staging_dir,
                display_name=display_name,
                remedy=(
                    "pin smaller versions in lambda/kubectl-applier-simple/requirements.txt "
                    "or drop the dependencies handler.py does not import"
                ),
            )

        _prepare_lambda_asset(
            source_dir,
            build_dir,
            source_inputs=_KUBECTL_CDK_ASSET.source_inputs,
            display_name=display_name,
            builder=build,
            project_inputs=_KUBECTL_CDK_ASSET.project_inputs,
            copied_files=_KUBECTL_CDK_ASSET.copied_files,
        )

    def _build_supportability_lambda(self) -> None:
        """Build the capacity-supportability Lambda with its bundled SDK.

        The Lambda runtime's managed boto3/botocore is not a supported API
        floor for Capacity Manager supportability, so the build installs the
        locked SDK into the artifact and fails before deploy if it is too big.
        """
        source_dir, build_dir = _SUPPORTABILITY_CDK_ASSET.paths(self.project_root)
        requirements = source_dir / "requirements.txt"
        if not source_dir.is_dir() or not requirements.is_file():
            return
        display_name = "capacity-supportability Lambda package"

        def build(staging_dir: Path) -> None:
            shutil.copy2(source_dir / "handler.py", staging_dir / "handler.py")
            shutil.copy2(requirements, staging_dir / "requirements.txt")
            timeout = _asset_build_timeout_seconds()
            try:
                result = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - static pip arguments and project-owned paths
                    [
                        sys.executable,
                        "-m",
                        "pip",
                        "install",
                        "-r",
                        str(requirements),
                        "-c",
                        str(self.project_root / _REQUIREMENTS_LOCK),
                        "-t",
                        str(staging_dir),
                        "--upgrade",
                        "--platform",
                        "manylinux2014_x86_64",
                        "--only-binary=:all:",
                        "--quiet",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise _asset_build_timed_out(
                    "pip install of the capacity-supportability Lambda dependencies",
                    timeout,
                    exc,
                ) from exc
            if result.returncode != 0:
                raise RuntimeError(
                    "capacity-supportability Lambda dependency installation failed: "
                    + _stderr_tail(result.stderr)
                )
            _check_lambda_zip_size(
                staging_dir,
                display_name=display_name,
                remedy=(
                    "keep boto3/botocore at the locked versions or remove unused "
                    "dependencies from the capacity-supportability handler"
                ),
            )

        _prepare_lambda_asset(
            source_dir,
            build_dir,
            source_inputs=_SUPPORTABILITY_CDK_ASSET.source_inputs,
            display_name=display_name,
            builder=build,
            project_inputs=_SUPPORTABILITY_CDK_ASSET.project_inputs,
        )

    def _build_helm_installer_lambda(self) -> None:
        """Build the complete helm-installer Lambda Docker context.

        The context is the source directory plus a copy of the project's
        ``requirements-lock.txt``, which the Dockerfile's pip install is
        constrained by.
        """
        source_dir, build_dir = _HELM_CDK_ASSET.paths(self.project_root)
        if not source_dir.is_dir():
            return

        def build(staging_dir: Path) -> None:
            shutil.copytree(
                source_dir,
                staging_dir,
                ignore=shutil.ignore_patterns(*_LAMBDA_SOURCE_COPY_IGNORE_PATTERNS),
                dirs_exist_ok=True,
            )
            shutil.copy2(self.project_root / _REQUIREMENTS_LOCK, staging_dir / _REQUIREMENTS_LOCK)

        _prepare_lambda_asset(
            source_dir,
            build_dir,
            source_inputs=_HELM_CDK_ASSET.source_inputs,
            display_name="helm-installer Lambda package",
            builder=build,
            project_inputs=_HELM_CDK_ASSET.project_inputs,
        )

    def _build_inference_streaming_proxy_lambda(self) -> None:
        """Build the Node.js streaming Lambda with its pinned AWS SDK clients."""
        source_dir, build_dir = _INFERENCE_STREAMING_CDK_ASSET.paths(self.project_root)
        if not source_dir.is_dir():
            return

        package_files = _INFERENCE_STREAMING_CDK_ASSET.source_inputs
        assert package_files is not None
        missing = [name for name in package_files if not (source_dir / name).is_file()]
        if missing:
            raise RuntimeError(
                "Inference streaming Lambda package is incomplete; missing: " + ", ".join(missing)
            )
        try:
            package_manager = str(
                json.loads((source_dir / "package.json").read_text(encoding="utf-8")).get(
                    "packageManager", ""
                )
            )
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Unable to read the inference streaming Lambda npm pin") from exc
        required_npm = package_manager.removeprefix("npm@")
        version_parts = required_npm.split(".")
        if (
            not package_manager.startswith("npm@")
            or len(version_parts) != 3
            or any(not part.isdigit() for part in version_parts)
        ):
            raise RuntimeError(
                "Inference streaming Lambda packageManager must pin an exact npm version"
            )

        def build(staging_dir: Path) -> None:
            npm = shutil.which("npm")
            if npm is None:
                raise RuntimeError(
                    f"npm {required_npm} is required to package the inference streaming Lambda; "
                    "install the Node.js version pinned in .nvmrc, or run gco from the dev "
                    "container (see QUICKSTART.md), which ships the pinned npm"
                )
            try:
                version_result = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - resolved executable and project-owned cwd
                    [npm, "--version"],
                    cwd=source_dir,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise RuntimeError("Unable to verify the npm packaging version") from exc
            actual_npm = version_result.stdout.strip()
            if version_result.returncode != 0 or actual_npm != required_npm:
                found = actual_npm or "unavailable"
                raise RuntimeError(
                    f"npm {required_npm} is required to package the inference streaming Lambda; "
                    f"found {found}. {_npm_pin_remedy(required_npm)}"
                )

            for name in package_files:
                shutil.copy2(source_dir / name, staging_dir / name)
            timeout = _asset_build_timeout_seconds()
            try:
                result = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - resolved npm path, static arguments, and project-owned cwd
                    [
                        npm,
                        "ci",
                        "--omit=dev",
                        "--ignore-scripts",
                        "--no-audit",
                        "--no-fund",
                    ],
                    cwd=staging_dir,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise _asset_build_timed_out(
                    "npm ci for the inference streaming Lambda", timeout, exc
                ) from exc
            if result.returncode != 0:
                raise RuntimeError(
                    "Failed to install pinned inference streaming Lambda dependencies: "
                    + _stderr_tail(result.stderr)
                )

        _prepare_lambda_asset(
            source_dir,
            build_dir,
            source_inputs=package_files,
            display_name="inference-streaming-proxy Lambda package",
            builder=build,
        )
