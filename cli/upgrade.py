"""Whole-deployment upgrade orchestration behind ``gco upgrade``.

An upgrade moves a GCO installation — the checked-out source, the locally
installed CLI and toolchain, the ``gco-dev`` container image, and the deployed
CloudFormation stacks — to a tagged release in one pass:

1. **Resolve the release.** Fetch the tags of the configured git remote and pick
   the highest ``vMAJOR.MINOR.PATCH`` (or the tag named with ``--ref``).
2. **Move the checkout.** ``git checkout --detach <tag>`` with ``cdk.json``
   preserved byte-for-byte: the deployment's configuration is the operator's,
   not the release's, so it is snapshotted (and copied to
   ``cdk.json.pre-upgrade-<UTC time>``) before the checkout and written back
   afterwards, also when the checkout fails. The copy is kept only when
   something fails.
3. **Refresh the local install.** ``pip install -e '.[cdk,...]'`` (``cdk`` plus
   every extra already installed) when the running CLI is
   the editable install of this checkout, ``npm ci`` when the checkout carries
   its own CDK toolchain, and a rebuild of the ``gco-dev`` image when a
   container runtime and the image are both present.
4. **Cycle the stacks.** Check that the checkout's deployable sources are
   readable by every user (the redeploy would refuse them otherwise, after the
   teardown) and that the checked-out release's configuration loader accepts
   the preserved ``cdk.json`` (printing its warnings), then scale the workload
   tier to zero
   (:meth:`cli.stacks.StackManager.destroy_orchestrated` with
   ``keep_control_plane=True`` — the monitoring stack is first updated in place
   so it stops referencing the regional stacks), then run the ordinary
   deploy-all: the global, API Gateway and (when enabled) analytics stacks are
   updated in place and the regional stacks, their API bridges and the
   monitoring stack are recreated from the new release.

Step 4 deletes every regional stack, and with it the data those stacks own
(EFS and FSx file systems, Valkey, Aurora, in-cluster volumes, the
regional-shared bucket unless retained). ``docs/UPGRADING.md`` describes the
back-up-to-the-cluster-shared-bucket / upgrade / restore procedure; the
command's confirmation prompt repeats the essentials.

``gco upgrade --in-place`` replaces step 4 with :func:`run_in_place_cycle`:
no teardown, and each stack, in deploy-all order, is updated through a change
set that is judged (:mod:`cli.stacks.change_safety`) before it runs. The first
change set that can delete or replace a stateful resource is deleted unrun and
stops the upgrade; nothing falls back to the teardown. ``--check --in-place``
runs the same cycle as a preview that judges and deletes every change set.

The functions here take plain arguments and return dataclasses so the Click
layer (:mod:`cli.commands.upgrade_cmd`) stays a thin veneer and every branch
can be exercised without git, pip, or AWS.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess  # fixed argv only, never a shell string
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any

from gco.cdk_json_paths import enclosing_checkout_root, is_checkout_root, run_from_checkout_root

from . import __version__
from ._container_runtime import container_runtime_error_message, detect_container_runtime

if TYPE_CHECKING:
    from .stacks.change_safety import ChangeSetVerdict

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``run_stack_cycle`` -> ``diagrams/code_diagrams/cli/upgrade.run_stack_cycle.html``
#     (PNG: ``diagrams/code_diagrams/cli/upgrade.run_stack_cycle.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


#: Release tags are the immutable ``vMAJOR.MINOR.PATCH`` tags release-publish.yml creates.
RELEASE_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")

#: The git remote whose tags define "the latest release" unless ``--remote`` says otherwise.
DEFAULT_REMOTE = "origin"

#: The CLI container image ``scripts/install-cli-container.sh`` builds and the shell function runs.
DEFAULT_DEV_IMAGE = "gco-dev"

#: The image's Dockerfile and the script that builds it: their current names,
#: then the names they had up to v9.7.1.
DEV_IMAGE_SOURCES: tuple[tuple[str, str], ...] = (
    ("Dockerfile.cli", "install-cli-container.sh"),
    ("Dockerfile.dev", "setup-dev-alias.sh"),
)

#: Files that belong to the deployment rather than the release and survive the checkout.
PRESERVED_FILES: tuple[str, ...] = ("cdk.json",)

#: The distribution the editable install registers (``[project] name``).
DISTRIBUTION = "gco-cli"

#: Extras the stack cycle needs whatever else is installed: the deploy synthesizes the CDK app.
REQUIRED_EXTRAS: tuple[str, ...] = ("cdk",)

_EXTRA_MARKER_RE = re.compile(r"""extra\s*==\s*["']([^"']+)["']""")
_REQUIREMENT_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")

#: Wall-clock cap for one git/pip/npm/image-build subprocess.
_TOOL_TIMEOUT_SECONDS = 1800.0

#: Wall-clock cap for the configuration check (it imports the CDK library).
CONFIGURATION_CHECK_TIMEOUT_SECONDS = 300.0

#: Prefix of the one line of the configuration check's output that is its result.
_CONFIGURATION_CHECK_MARKER = "gco-configuration-check: "

#: Run by a fresh interpreter from the checkout root, so ``gco`` is the
#: checked-out release's package (``-c`` puts the working directory first on
#: the module path) whatever release the running CLI is. It reads the CDK
#: context (cdk.json's, with the run's ``--context`` overrides) from stdin,
#: loads it the way that release's CDK app does, and prints the loader's
#: warnings, including those it logged before an error stopped it, and the
#: error.
_CONFIGURATION_CHECK = """
import json
import logging
import sys

warnings = []


class Collect(logging.Handler):
    def emit(self, record):
        message = record.getMessage()
        if message not in warnings:
            warnings.append(message)


loader_log = logging.getLogger("gco.config.config_loader")
loader_log.addHandler(Collect(logging.WARNING))
loader_log.propagate = False
context = json.load(sys.stdin)

import aws_cdk
from gco.config.config_loader import ConfigLoader, ConfigValidationError

try:
    ConfigLoader(aws_cdk.App(context=context))
    error = None
except ConfigValidationError as exc:
    error = str(exc)
print(MARKER + json.dumps({"error": error, "warnings": warnings}))
""".replace("MARKER", repr(_CONFIGURATION_CHECK_MARKER))

Logger = Callable[[str], None]


class UpgradeError(RuntimeError):
    """A precondition or step of the upgrade failed; the message is operator-facing."""


def _quiet(_message: str) -> None:
    """Default progress sink."""


# =============================================================================
# Release tags
# =============================================================================


@dataclass(frozen=True, order=True)
class ReleaseTag:
    """One ``vMAJOR.MINOR.PATCH`` tag, ordered by version."""

    version: tuple[int, int, int]
    name: str

    @classmethod
    def parse(cls, name: str) -> ReleaseTag | None:
        """Return the tag when ``name`` has the release shape, else ``None``."""
        match = RELEASE_TAG_RE.fullmatch(name.strip())
        if match is None:
            return None
        major, minor, patch = (int(part) for part in match.groups())
        return cls(version=(major, minor, patch), name=name.strip())

    @property
    def dotted(self) -> str:
        """The version without its ``v`` prefix, as ``VERSION`` and ``gco --version`` print it."""
        return ".".join(str(part) for part in self.version)


def parse_release_tags(names: Iterable[str]) -> list[ReleaseTag]:
    """Keep only release-shaped tags, sorted ascending by version."""
    tags = [tag for tag in (ReleaseTag.parse(name) for name in names) if tag is not None]
    return sorted(set(tags))


def latest_release(tags: Sequence[ReleaseTag]) -> ReleaseTag:
    """Return the highest release tag or explain that there is none."""
    if not tags:
        raise UpgradeError(
            "No release tags (vMAJOR.MINOR.PATCH) were found on the remote. Check that the "
            "remote is the GCO repository (or a fork that carries its tags) and that "
            "'git fetch --tags' succeeds."
        )
    return tags[-1]


def resolve_target(tags: Sequence[ReleaseTag], ref: str | None) -> ReleaseTag:
    """Pick the upgrade target: the latest release, or the explicitly named one."""
    if ref is None:
        return latest_release(tags)
    wanted = ReleaseTag.parse(ref)
    if wanted is None:
        raise UpgradeError(
            f"--ref must name a release tag such as v8.1.0 (got {ref!r}); gco upgrade only "
            "moves between tagged releases."
        )
    for tag in tags:
        if tag == wanted:
            return tag
    known = ", ".join(tag.name for tag in tags[-5:]) or "none"
    raise UpgradeError(f"Release tag {wanted.name} does not exist on the remote (latest: {known}).")


# =============================================================================
# The checkout
# =============================================================================


@dataclass
class CheckoutState:
    """What ``git`` says about the checkout before anything is changed."""

    root: Path
    head: str
    ref: str
    version_file: str | None
    dirty_paths: list[str] = field(default_factory=list)
    preserved_modified: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["root"] = str(self.root)
        return data


def _run(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout: float = _TOOL_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Run a fixed-argv tool, translating a missing binary or a timeout into UpgradeError."""
    try:
        return subprocess.run(  # fixed argv, no shell
            list(argv),
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise UpgradeError(f"{argv[0]} is not installed or not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise UpgradeError(f"{' '.join(argv)} did not finish within {timeout:.0f}s") from exc


def run_git(root: Path, *args: str) -> str:
    """Run ``git -C <root> <args>`` and return stdout, raising UpgradeError on failure."""
    result = _run(["git", "-C", str(root), *args])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip() or f"exit status {result.returncode}"
        raise UpgradeError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout


def find_checkout_root(start: Path | None = None) -> Path:
    """The GCO checkout to upgrade: ``start`` (default: the working directory), its root.

    The root holds ``.git`` beside the files that mark a GCO checkout's root
    (``cdk.json``, ``app.py`` and the ``gco`` package,
    :func:`gco.cdk_json_paths.is_checkout_root`): deploying needs the CDK app
    and moving between releases needs git history. Below a checkout's root
    the error names the root to run from, as every ``gco`` command's does; an
    installed-only CLI (``uv tool``, ``pipx`` from a git URL) running outside
    a clone is refused with the fix spelled out.
    """
    current = (start or Path.cwd()).resolve()
    if is_checkout_root(current) and (current / ".git").exists():
        return current
    enclosing = enclosing_checkout_root(current)
    if enclosing is not None:
        raise UpgradeError(run_from_checkout_root(current, enclosing))
    raise UpgradeError(
        "gco upgrade must run from the root of a git checkout of the GCO repository (the "
        "directory holding cdk.json, app.py, the gco package and .git). Clone the repository, "
        "cd into it, and run the command again; the CLI you are running does not need to come "
        "from that checkout."
    )


def inspect_checkout(root: Path) -> CheckoutState:
    """Record HEAD, the symbolic ref, the VERSION file, and every local modification."""
    head = run_git(root, "rev-parse", "--short", "HEAD").strip()
    ref = run_git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    if ref == "HEAD":
        exact = _run(["git", "-C", str(root), "describe", "--tags", "--exact-match", "HEAD"])
        ref = exact.stdout.strip() if exact.returncode == 0 and exact.stdout.strip() else head
    version_path = root / "VERSION"
    version_file = (
        version_path.read_text(encoding="utf-8").strip() if version_path.is_file() else None
    )

    dirty: list[str] = []
    preserved: list[str] = []
    for line in run_git(root, "status", "--porcelain", "--untracked-files=no").splitlines():
        # Porcelain v1: two status letters, a space, then the path (renames as
        # ``old -> new``; the new name is the one that is modified).
        path = line[3:].split(" -> ")[-1].strip()
        if path in PRESERVED_FILES:
            preserved.append(path)
        else:
            dirty.append(path)
    return CheckoutState(
        root=root,
        head=head,
        ref=ref,
        version_file=version_file,
        dirty_paths=sorted(dirty),
        preserved_modified=sorted(preserved),
    )


def fetch_release_tags(root: Path, remote: str) -> list[ReleaseTag]:
    """Fetch the remote's tags and return the release-shaped ones, ascending."""
    run_git(root, "fetch", "--tags", "--quiet", remote)
    listed = run_git(root, "tag", "--list", "v*")
    return parse_release_tags(listed.splitlines())


def checkout_is_at(root: Path, tag: ReleaseTag) -> bool:
    """Return whether HEAD already is the commit the release tag points at."""
    head = run_git(root, "rev-parse", "HEAD").strip()
    target = run_git(root, "rev-parse", f"{tag.name}^{{commit}}").strip()
    return head == target


def _back_up_preserved_files(root: Path, snapshots: Mapping[str, bytes]) -> dict[str, Path]:
    """Write each snapshot next to its file before git touches anything.

    The in-memory snapshot dies with the process, so a crash, or a restore
    that cannot write, would otherwise lose the deployment's configuration.
    Each copy gets a new name (``cdk.json.pre-upgrade-<UTC time>``), so an
    older one an earlier failed run left behind is never overwritten.
    """
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backups: dict[str, Path] = {}
    for name, data in snapshots.items():
        backup = root / f"{name}.pre-upgrade-{stamp}"
        try:
            with backup.open("xb") as handle:
                handle.write(data)
        except OSError as exc:
            raise UpgradeError(
                f"Could not write the backup {backup} before the checkout ({exc}); "
                "nothing was changed."
            ) from exc
        backups[name] = backup
    return backups


def _restore_preserved_files(
    root: Path, snapshots: Mapping[str, bytes], backups: Mapping[str, Path]
) -> list[str]:
    """Write back every snapshot whose file no longer holds its bytes; return their names."""
    restored: list[str] = []
    for name, data in snapshots.items():
        path = root / name
        try:
            if path.is_file() and path.read_bytes() == data:
                continue
            path.write_bytes(data)
        except OSError as exc:
            raise UpgradeError(
                f"Could not restore {name} after git checkout ({exc}). Your version is "
                f"saved in {backups[name]}; copy it over {path} before running gco again."
            ) from exc
        restored.append(name)
    return restored


def checkout_release(root: Path, tag: ReleaseTag, *, log: Logger = _quiet) -> dict[str, Any]:
    """Detach the checkout onto ``tag`` while preserving the deployment's own files.

    ``cdk.json`` is tracked, but its contents (project name, Regions, feature
    toggles) describe this deployment rather than the release, so its exact
    bytes are captured first, copied to ``cdk.json.pre-upgrade-<UTC time>``,
    reset so git will switch branches, and written back once the checkout
    finishes, also when git fails (an untracked file the release adds makes
    the checkout fail, and ``--untracked-files=no`` cannot see it coming).
    The copy is deleted once the bytes are back, and kept, and named in the
    error, when anything fails. Any other local modification aborts before the
    checkout — the operator decides what to do with real work.
    """
    state = inspect_checkout(root)
    if state.dirty_paths:
        raise UpgradeError(
            "The checkout has local modifications that gco upgrade will not touch: "
            + ", ".join(state.dirty_paths)
            + ". Commit or stash them (cdk.json is preserved automatically) and run again."
        )

    snapshots: dict[str, bytes] = {}
    for name in PRESERVED_FILES:
        path = root / name
        if path.is_file():
            snapshots[name] = path.read_bytes()
    backups = _back_up_preserved_files(root, snapshots)

    try:
        if state.preserved_modified:
            # git refuses to switch when a modified tracked file differs between
            # the two commits; the bytes are safe in ``snapshots`` and come back
            # in ``finally``.
            run_git(root, "checkout", "--quiet", "--", *state.preserved_modified)

        log(f"Checking out {tag.name} (was {state.ref} at {state.head})...")
        run_git(root, "checkout", "--quiet", "--detach", tag.name)
    except UpgradeError as exc:
        # ``finally`` writes the bytes back before this propagates; a restore
        # that fails raises its own error, naming the copy, in its place.
        kept = "".join(
            f"\n{name} is written back as it was; a copy is kept at {backups[name]}"
            for name in sorted(backups)
        )
        raise UpgradeError(f"{exc}{kept}") from exc
    finally:
        restored = _restore_preserved_files(root, snapshots, backups)
    for backup in backups.values():
        backup.unlink(missing_ok=True)
    return {
        "previous_ref": state.ref,
        "previous_head": state.head,
        "checked_out": tag.name,
        "preserved": sorted(snapshots),
        "restored": restored,
    }


# =============================================================================
# The local install (CLI, CDK toolchain, CLI container)
# =============================================================================


@dataclass
class InstallProbe:
    """How the running CLI and its toolchain relate to the checkout."""

    cli_version: str
    cli_path: str
    cli_editable_from_checkout: bool
    python: str
    node_toolchain: bool
    container_runtime: str | None
    dev_image: str
    dev_image_present: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _cli_source_root() -> Path:
    """The directory the running ``cli`` package is imported from."""
    return Path(__file__).resolve().parent.parent


def image_exists(runtime: str, image: str) -> bool:
    """Return whether ``image`` is present in the runtime's local image store."""
    result = _run([runtime, "image", "inspect", image], timeout=60)
    return result.returncode == 0


def probe_install(root: Path, *, image: str = DEFAULT_DEV_IMAGE) -> InstallProbe:
    """Describe the running CLI, the checkout's toolchain, and the CLI image."""
    runtime = detect_container_runtime()
    return InstallProbe(
        cli_version=__version__,
        cli_path=str(_cli_source_root()),
        cli_editable_from_checkout=_cli_source_root() == root.resolve(),
        python=sys.executable,
        node_toolchain=(root / "node_modules" / ".bin" / "cdk").exists(),
        container_runtime=runtime,
        dev_image=image,
        dev_image_present=bool(runtime) and image_exists(str(runtime), image),
    )


def _installed(name: str) -> bool:
    try:
        metadata.distribution(name)
    except metadata.PackageNotFoundError:
        return False
    return True


def installed_extras(distribution: str = DISTRIBUTION) -> list[str]:
    """The optional-dependency groups to reinstall: the ones already installed, plus ``cdk``.

    ``pip install -e .`` alone never touches an extra, so a release that moves
    the ``cdk`` pins (aws-cdk-lib, cdk-nag, constructs) would otherwise be
    deployed with the previous release's CDK library. An editable install
    keeps the metadata it was installed with, so this reads the groups the
    operator had before the checkout moved: every extra whose requirements are
    all installed is asked for again, which only re-pins packages already
    present. ``cdk`` is always included because the stack cycle synthesizes
    the CDK app.
    """
    extras = set(REQUIRED_EXTRAS)
    try:
        requirements = metadata.distribution(distribution).requires or []
    except metadata.PackageNotFoundError:
        return sorted(extras)
    self_name = _canonical_name(distribution)
    by_extra: dict[str, list[str]] = {}
    for requirement in requirements:
        extra = _EXTRA_MARKER_RE.search(requirement)
        name = _REQUIREMENT_NAME_RE.match(requirement)
        if extra is None or name is None:
            continue
        names = by_extra.setdefault(extra.group(1), [])
        if _canonical_name(name.group(1)) != self_name:
            names.append(name.group(1))
    for extra_name, names in by_extra.items():
        if all(_installed(name) for name in names):
            extras.add(extra_name)
    return sorted(extras)


def _canonical_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def refresh_python_install(root: Path, *, log: Logger = _quiet) -> dict[str, Any]:
    """Reinstall the checkout into the running interpreter so new pins take effect.

    The reinstall asks for the extras :func:`installed_extras` returns, so the
    CDK toolchain and any other installed group follow the release's pins.
    ``python -m pip`` is tried first; interpreters created by ``uv`` ship
    without pip, so ``uv pip`` is the fallback when ``uv`` is on PATH.
    """
    extras = installed_extras()
    target = f"{root}[{','.join(extras)}]"
    pip_argv = [sys.executable, "-m", "pip", "install", "--quiet", "--no-input", "-e", target]
    log(f"Refreshing the editable CLI install with its extras ({', '.join(extras)})...")
    result = _run(pip_argv, cwd=root)
    if result.returncode == 0:
        return {"tool": "pip", "argv": pip_argv, "extras": extras, "status": "ok"}

    uv = shutil.which("uv")
    if uv is not None:
        uv_argv = [uv, "pip", "install", "--quiet", "--python", sys.executable, "-e", target]
        log("pip is unavailable in this interpreter; retrying with uv pip...")
        uv_result = _run(uv_argv, cwd=root)
        if uv_result.returncode == 0:
            return {"tool": "uv", "argv": uv_argv, "extras": extras, "status": "ok"}
        result = uv_result
    detail = (result.stderr or result.stdout).strip()[-800:]
    raise UpgradeError(
        "Could not refresh the editable CLI install after checking out the release; the "
        "deploy would run the new app against old dependencies. Run "
        f"\"{sys.executable} -m pip install -e '{target}'\" (or uv pip install) yourself, "
        f"then rerun 'gco upgrade --skip-checkout'. Installer output:\n{detail}"
    )


def refresh_node_toolchain(root: Path, *, log: Logger = _quiet) -> dict[str, Any]:
    """Reinstall the checkout-local CDK toolchain from the release's lockfile (best effort)."""
    npm = shutil.which("npm")
    if npm is None:
        return {"status": "skipped", "reason": "npm is not on PATH"}
    argv = [npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund"]
    log("Refreshing the checkout's CDK toolchain (npm ci)...")
    result = _run(argv, cwd=root)
    if result.returncode == 0:
        return {"status": "ok", "argv": argv}
    detail = (result.stderr or result.stdout).strip()[-400:]
    return {
        "status": "warning",
        "argv": argv,
        "message": (
            "npm ci failed; the previously installed CDK CLI stays in place. If 'cdk' "
            f"versions now mismatch, run 'npm ci' in {root} by hand. Output:\n{detail}"
        ),
    }


def rebuild_dev_image(
    root: Path,
    *,
    runtime: str,
    image: str = DEFAULT_DEV_IMAGE,
    log: Logger = _quiet,
) -> dict[str, Any]:
    """Rebuild the CLI container image from the release's Dockerfile.cli (best effort).

    Mirrors ``scripts/install-cli-container.sh``'s build step. A failure is reported
    rather than fatal: the stack cycle does not depend on the image, and the
    setup script can be rerun to retry with its own registry retries. A release
    from before the rename (``--ref`` can name one) has ``Dockerfile.dev`` and
    ``scripts/setup-dev-alias.sh`` instead, so those are used there.
    """
    found = [(name, script) for name, script in DEV_IMAGE_SOURCES if (root / name).is_file()]
    if not found:
        return {"status": "skipped", "reason": "Dockerfile.cli is not part of this release"}
    dockerfile_name, setup_script = found[0]
    dockerfile = root / dockerfile_name
    argv = [runtime, "build", "-f", str(dockerfile), "-t", image, str(root)]
    log(f"Rebuilding the {image} container image with {runtime} (this can take a few minutes)...")
    result = _run(argv, cwd=root, timeout=3600)
    if result.returncode == 0:
        return {"status": "ok", "image": image, "runtime": runtime}
    detail = (result.stderr or result.stdout).strip()[-400:]
    return {
        "status": "warning",
        "image": image,
        "runtime": runtime,
        "message": (
            f"{runtime} could not rebuild {image}; the current image keeps running the "
            f"previous release until you rerun './scripts/{setup_script}'. "
            f"Output:\n{detail}"
        ),
    }


# =============================================================================
# The plan and the stack cycle
# =============================================================================


@dataclass
class UpgradePlan:
    """Everything the confirmation prompt shows and the JSON document reports."""

    current_version: str
    target: ReleaseTag
    latest: ReleaseTag
    checkout: CheckoutState
    install: InstallProbe
    already_at_target: bool
    control_plane_stacks: list[str]
    workload_stacks: list[str]
    remote: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_version": self.current_version,
            "checkout_version": self.checkout.version_file,
            "target": self.target.name,
            "latest": self.latest.name,
            "remote": self.remote,
            "already_at_target": self.already_at_target,
            "checkout": self.checkout.to_dict(),
            "install": self.install.to_dict(),
            "control_plane_stacks": list(self.control_plane_stacks),
            "workload_stacks": list(self.workload_stacks),
        }


def split_stacks(stacks: Sequence[str], project_name: str) -> tuple[list[str], list[str]]:
    """Return ``(control_plane, workload)`` in the order the upgrade touches them."""
    from .stacks import get_stack_destroy_order

    workload = get_stack_destroy_order(
        list(stacks), project_name=project_name, keep_control_plane=True
    )
    control_plane = [stack for stack in stacks if stack not in set(workload)]
    return control_plane, workload


def build_plan(
    root: Path,
    *,
    project_name: str,
    stacks: Sequence[str],
    remote: str = DEFAULT_REMOTE,
    ref: str | None = None,
    image: str = DEFAULT_DEV_IMAGE,
    skip_fetch: bool = False,
) -> UpgradePlan:
    """Inspect the checkout, fetch the release tags, and lay out the upgrade."""
    checkout = inspect_checkout(root)
    if skip_fetch:
        tags = parse_release_tags(run_git(root, "tag", "--list", "v*").splitlines())
    else:
        tags = fetch_release_tags(root, remote)
    target = resolve_target(tags, ref)
    latest = latest_release(tags)
    control_plane, workload = split_stacks(stacks, project_name)
    return UpgradePlan(
        current_version=__version__,
        target=target,
        latest=latest,
        checkout=checkout,
        install=probe_install(root, image=image),
        already_at_target=checkout_is_at(root, target),
        control_plane_stacks=control_plane,
        workload_stacks=workload,
        remote=remote,
    )


def require_container_runtime() -> str:
    """Deploys build Lambda assets and mirror images; refuse early when nothing can."""
    runtime = detect_container_runtime()
    if not runtime:
        raise UpgradeError(container_runtime_error_message())
    return runtime


@dataclass(frozen=True)
class ConfigurationCheck:
    """What the checked-out release's configuration loader made of cdk.json."""

    #: The loader's warnings: deprecated keys, keys that take no effect, each
    #: saying what to do instead.
    warnings: tuple[str, ...] = ()
    #: Why this cdk.json cannot be deployed with the checked-out release, or
    #: ``None`` when it can.
    error: str | None = None


def check_preserved_configuration(
    root: Path, overrides: Mapping[str, str] | None = None
) -> ConfigurationCheck:
    """Load ``root``'s cdk.json with the checked-out release's ``ConfigLoader``.

    The upgrade keeps cdk.json byte for byte, so a value the new release
    validates more strictly, or a key it no longer reads, is only found by its
    own loader. The CDK app runs that loader on every synth, but the first
    synth is inside the teardown. This runs it before: in a fresh interpreter
    from the checkout (:data:`_CONFIGURATION_CHECK`), on cdk.json's context
    plus ``overrides`` (the run's ``--context`` pairs, as the CLI passes them).
    A cdk.json that is not JSON, a check that cannot run, and the loader's
    error all come back as ``error``.
    """
    try:
        document = json.loads((root / "cdk.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return ConfigurationCheck(error=f"cdk.json could not be read as JSON: {exc}")
    context = document.get("context") if isinstance(document, dict) else None
    merged = {**(context if isinstance(context, dict) else {}), **dict(overrides or {})}
    release = "the checked-out release's configuration check"
    try:
        result = subprocess.run(  # fixed argv, no shell
            [sys.executable, "-c", _CONFIGURATION_CHECK],
            cwd=str(root),
            input=json.dumps(merged),
            capture_output=True,
            text=True,
            timeout=CONFIGURATION_CHECK_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ConfigurationCheck(
            error=f"{release} did not finish within {CONFIGURATION_CHECK_TIMEOUT_SECONDS:.0f}s"
        )
    for line in reversed(result.stdout.splitlines()):
        if line.startswith(_CONFIGURATION_CHECK_MARKER):
            report = json.loads(line.removeprefix(_CONFIGURATION_CHECK_MARKER))
            warnings = tuple(str(warning) for warning in report["warnings"])
            if report["error"] is None:
                return ConfigurationCheck(warnings=warnings)
            return ConfigurationCheck(
                warnings=warnings,
                error=f"the checked-out release rejects cdk.json: {report['error']}",
            )
    lines = (result.stderr or result.stdout).strip().splitlines()
    detail = lines[-1] if lines else "no output"
    return ConfigurationCheck(
        error=f"{release} could not run (exit status {result.returncode}): {detail}"
    )


def _check_before_the_stacks(
    manager: Any,
    *,
    cdk_context: Mapping[str, str] | None,
    log: Logger,
    warn: Logger | None,
    stopped: str,
    rerun: str,
    check_tls: bool = True,
) -> None:
    """The checks before the first stack changes: sources, cdk.json, and the APIs' TLS policy.

    The checkout's deployable sources must be readable by every user
    (:meth:`cli.stacks.StackManager.ensure_asset_sources_readable`), the
    checked-out release's configuration loader must accept the preserved
    cdk.json (:func:`check_preserved_configuration`, with the run's
    ``cdk_context``; each warning goes to ``warn``, ``log`` when not given),
    and, with ``check_tls``, API Gateway must accept each API's TLS security
    policy (:meth:`cli.stacks.StackManager.check_api_tls_policies`). A failed
    check raises :class:`UpgradeError` whose message starts with ``stopped``
    and names ``rerun`` (the command, and what it does) as the way to go on.

    Raises:
        cli.stacks.AssetPermissionError: a deployable source is owner-only.
        UpgradeError: cdk.json is rejected, or a TLS security policy refused.
    """
    manager.ensure_asset_sources_readable()

    log("Checking cdk.json with the checked-out release's configuration loader...")
    configuration = check_preserved_configuration(Path(manager.project_root), cdk_context)
    for warning in configuration.warnings:
        (warn or log)(f"cdk.json: {warning}")
    if configuration.error is not None:
        raise UpgradeError(
            f"{stopped}: {configuration.error.rstrip('.')}. No stack was "
            "changed. Fix cdk.json (the upgrade kept it byte for byte), then run "
            f"{rerun} on this checkout."
        )
    if not check_tls:
        return
    from cli.stacks import ApiTlsPolicyRefusedError

    try:
        manager.check_api_tls_policies(log=log)
    except ApiTlsPolicyRefusedError as exc:
        raise UpgradeError(
            f"{stopped}: {exc} The upgrade kept cdk.json byte for byte; "
            f"after the change, run {rerun} on this checkout."
        ) from exc


@dataclass
class StackCycleResult:
    """Outcome of the teardown/redeploy half of the upgrade."""

    destroyed: list[str] = field(default_factory=list)
    deployed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    teardown_attempts: int = 0
    phase_failed: str | None = None

    @property
    def ok(self) -> bool:
        return self.phase_failed is None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["ok"] = self.ok
        return data


def run_stack_cycle(
    manager: Any,
    *,
    parallel: bool = False,
    max_workers: int = 4,
    on_stack_start: Callable[[str], None] | None = None,
    on_stack_complete: Callable[[str, bool], None] | None = None,
    log: Logger = _quiet,
    warn: Logger | None = None,
    cdk_context: Mapping[str, str] | None = None,
    sleep: Callable[[float], None] | None = None,
    max_attempts: int = 3,
    retry_wait_seconds: float = 30.0,
) -> StackCycleResult:
    """Scale the workload tier to zero, then deploy-all from the new release.

    The checkout's deployable sources are checked first
    (:meth:`cli.stacks.StackManager.ensure_asset_sources_readable`): the
    redeploy refuses owner-only sources, so a checkout it could not deploy —
    for example one whose files the upgrade's own ``git checkout`` wrote under
    a restrictive umask — must stop the upgrade before the teardown, not
    after it. The teardown's monitoring detach would catch it too, but only
    when the monitoring stack is deployed.

    Then the preserved cdk.json is loaded with the checked-out release's
    configuration loader (:func:`check_preserved_configuration`, with the
    run's ``cdk_context`` overrides): each warning goes to ``warn`` (``log``
    when not given), and a cdk.json that release rejects stops the upgrade
    before the teardown, with the loader's message, instead of failing the
    teardown's first synth. Then API Gateway is asked whether it accepts each
    API's TLS security policy (:meth:`cli.stacks.StackManager.check_api_tls_policies`),
    and a refusal stops the upgrade before the teardown too.

    The teardown uses the same retry loop as ``gco stacks destroy-all``: a
    failed attempt clears the orphaned network interfaces that typically block
    VPC deletion, waits, and tries again. The redeploy is a single
    ``deploy_orchestrated`` pass — global, API Gateway and analytics stacks
    update in place, regional stacks and their bridges are recreated,
    monitoring is updated back to the full topology.

    Raises:
        cli.stacks.AssetPermissionError: before any stack is touched, when a
            deployable source is owner-only.
        UpgradeError: before any stack is touched, when the checked-out
            release cannot deploy the preserved cdk.json, or API Gateway refuses
            the APIs' TLS security policy in one of its Regions.
    """
    import time

    wait = sleep or time.sleep
    result = StackCycleResult()

    # The redeploy names each API's TLS security policy; a Region whose API
    # Gateway refuses it must stop the upgrade here, not after the teardown.
    _check_before_the_stacks(
        manager,
        cdk_context=cdk_context,
        log=log,
        warn=warn,
        stopped="Stopped before the teardown",
        rerun="'gco upgrade --skip-checkout' to cycle the stacks",
    )

    log("Phase 1/2: scaling the workload tier to zero (control plane stays)...")
    ok = False
    failed: list[str] = []
    for attempt in range(1, max_attempts + 1):
        result.teardown_attempts = attempt
        if attempt > 1:
            log("Clearing orphaned network interfaces that can block VPC deletion...")
            manager.cleanup_orphaned_network_interfaces(keep_control_plane=True)
            log(f"Teardown attempt {attempt}/{max_attempts} in {retry_wait_seconds:.0f}s...")
            wait(retry_wait_seconds)
        ok, destroyed, failed = manager.destroy_orchestrated(
            force=True,
            keep_control_plane=True,
            parallel=parallel,
            max_workers=max_workers,
            on_stack_start=on_stack_start,
            on_stack_complete=on_stack_complete,
        )
        for stack in destroyed:
            if stack not in result.destroyed:
                result.destroyed.append(stack)
        if ok:
            break
    if not ok:
        result.failed = list(failed)
        result.phase_failed = "teardown"
        return result

    log("Phase 2/2: updating the control plane in place and recreating the regional stacks...")
    ok, deployed, failed = manager.deploy_orchestrated(
        require_approval=False,
        parallel=parallel,
        max_workers=max_workers,
        on_stack_start=on_stack_start,
        on_stack_complete=on_stack_complete,
    )
    result.deployed = list(deployed)
    if not ok:
        result.failed = list(failed)
        result.phase_failed = "deploy"
    return result


# =============================================================================
# The in-place stack cycle (--in-place)
# =============================================================================

#: The outcomes that stop an in-place run: the stack is left as it was (or, for
#: ``failed`` after an execution, as CloudFormation's rollback left it).
_IN_PLACE_STOPPING_OUTCOMES = frozenset({"unsafe", "not-updatable", "failed"})

#: Stack statuses after an executed change set succeeded.
_IN_PLACE_EXECUTED_STATUSES = frozenset({"CREATE_COMPLETE", "UPDATE_COMPLETE"})


@dataclass
class InPlaceStackResult:
    """What the in-place cycle did with, or found for, one stack.

    ``outcome`` is one of: ``updated`` and ``created`` (its change set ran),
    ``unchanged`` (nothing to change), ``safe`` (a preview's change set that
    could run), ``unsafe`` (a change set that can delete or replace a stateful
    resource; it was deleted unrun), ``not-updatable`` (CloudFormation cannot
    update the stack from its status), ``not-deployed`` (a preview's stack
    the upgrade would create) and ``failed`` (the change set could not be
    prepared, or did not complete).
    """

    stack: str
    outcome: str
    #: The stack's status before the cycle reached it; ``None`` when it did not exist.
    status_before: str | None = None
    detail: str = ""
    verdict: ChangeSetVerdict | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def stops(self) -> bool:
        """Whether this outcome stops an in-place run (a preview carries on)."""
        return self.outcome in _IN_PLACE_STOPPING_OUTCOMES

    def to_dict(self) -> dict[str, Any]:
        return {
            "stack": self.stack,
            "outcome": self.outcome,
            "status_before": self.status_before,
            "detail": self.detail,
            "verdict": None if self.verdict is None else self.verdict.to_dict(),
            "warnings": list(self.warnings),
        }


@dataclass
class InPlaceCycleResult:
    """Outcome of an in-place run, or of its preview, stack by stack."""

    preview: bool = False
    #: Every stack, in the deploy-all order the cycle goes through them.
    order: list[str] = field(default_factory=list)
    stacks: list[InPlaceStackResult] = field(default_factory=list)
    #: The stack an in-place run stopped at, and the ones after it.
    stopped_at: str | None = None
    not_reached: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """A run that reached every stack, or a preview in which no stack would stop one."""
        return not any(stack.stops for stack in self.stacks)

    def stacks_with(self, *outcomes: str) -> list[str]:
        """The stacks whose outcome is one of ``outcomes``, in order."""
        return [stack.stack for stack in self.stacks if stack.outcome in outcomes]

    @property
    def stopping(self) -> InPlaceStackResult | None:
        """The result of the stack the run stopped at."""
        return next((stack for stack in self.stacks if stack.stack == self.stopped_at), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": "in-place",
            "preview": self.preview,
            "ok": self.ok,
            "order": list(self.order),
            "updated": self.stacks_with("updated", "created"),
            "unchanged": self.stacks_with("unchanged"),
            "stopped_at": self.stopped_at,
            "not_reached": list(self.not_reached),
            "stacks": [stack.to_dict() for stack in self.stacks],
        }


def in_place_change_set_token(target: ReleaseTag) -> str:
    """The run token in every in-place change-set name: the same for each run toward ``target``."""
    return f"in-place-{target.name}"


def run_in_place_cycle(
    manager: Any,
    *,
    token: str,
    preview: bool = False,
    on_stack_start: Callable[[str], None] | None = None,
    on_stack_result: Callable[[InPlaceStackResult], None] | None = None,
    log: Logger = _quiet,
    warn: Logger | None = None,
    cdk_context: Mapping[str, str] | None = None,
) -> InPlaceCycleResult:
    """Update every stack in place, one change set at a time, in deploy-all order.

    First the checks :func:`run_stack_cycle` makes before its teardown
    (:func:`_check_before_the_stacks`; a preview skips the TLS policy probe).
    Then, for each stack of :func:`cli.stacks.get_deploy_all_order`, CDK
    prepares a change set named after ``token``, which is judged with
    :func:`cli.stacks.classify_change_set` and executed only when it is safe
    (:func:`_in_place_stack`). A stack with nothing to change is skipped. The
    first stack whose outcome stops the run (an unsafe change set, a status
    CloudFormation cannot update from, a change set that failed) ends it:
    its change set is deleted unrun, and the stacks after it are reported as
    not reached. Nothing is torn down, whatever happens.

    ``preview`` judges every deployed stack's change set and deletes it; a
    stack that is not deployed is reported, not prepared, and no outcome
    stops the preview. Each stack's change set is judged against the stacks
    as they are now, before the earlier ones are updated, so a preview is
    indicative only.

    An error while one stack is prepared, judged or executed is that stack's
    ``failed`` outcome (``on_stack_result`` sees it, and the run stops), not
    an exception.

    Raises:
        cli.stacks.AssetPermissionError: before any stack is touched, when a
            deployable source is owner-only.
        UpgradeError: before any stack is touched, when the checked-out
            release cannot deploy the preserved cdk.json, or API Gateway refuses
            an API's TLS security policy.
    """
    from cli.stacks import get_deploy_all_order

    _check_before_the_stacks(
        manager,
        cdk_context=cdk_context,
        log=log,
        warn=warn,
        stopped="Stopped before the first stack update",
        rerun="'gco upgrade --in-place --skip-checkout' to update the stacks",
        check_tls=not preview,
    )
    order = get_deploy_all_order(manager.list_stacks(), project_name=manager.config.project_name)
    result = InPlaceCycleResult(preview=preview, order=list(order))
    for index, stack in enumerate(order):
        if on_stack_start is not None:
            on_stack_start(stack)
        try:
            outcome = _in_place_stack(manager, stack, token=token, preview=preview)
        except Exception as exc:  # reported as the stack's outcome; see the docstring
            outcome = InPlaceStackResult(
                stack, "failed", detail=str(exc).strip() or type(exc).__name__
            )
        for warning in outcome.warnings:
            (warn or log)(warning)
        result.stacks.append(outcome)
        if on_stack_result is not None:
            on_stack_result(outcome)
        if outcome.stops and not preview:
            result.stopped_at = stack
            result.not_reached = list(order[index + 1 :])
            break
    return result


def _in_place_stack(manager: Any, stack: str, *, token: str, preview: bool) -> InPlaceStackResult:
    """Prepare, judge, and execute or delete one stack's change set."""
    from cli.stacks import (
        IN_PLACE_CREATABLE_STATUSES,
        IN_PLACE_UPDATABLE_STATUSES,
        classify_change_set,
    )

    status = manager.in_place_stack_status(stack)
    creating = status is None or status in IN_PLACE_CREATABLE_STATUSES
    if not creating and status not in IN_PLACE_UPDATABLE_STATUSES:
        return InPlaceStackResult(
            stack,
            "not-updatable",
            status_before=status,
            detail=(
                f"the stack is {status}, and CloudFormation updates a stack only from a "
                "completed operation; the in-place upgrade deletes no stack, so bring it back "
                "to one first"
            ),
        )
    if creating and preview:
        return InPlaceStackResult(
            stack,
            "not-deployed",
            status_before=status,
            detail="not deployed: the upgrade creates it, which deletes and replaces nothing",
        )
    prepared = manager.prepare_in_place_change_set(
        stack,
        change_set_name=manager.in_place_change_set_name(stack, token),
        preview=preview,
        creates_stack=creating,
    )
    warnings: list[str] = []

    def discard() -> None:
        warning = manager.discard_in_place_change_set(prepared)
        if warning:
            warnings.append(warning)

    if prepared.empty:
        discard()
        return InPlaceStackResult(
            stack, "unchanged", status_before=status, detail="no changes", warnings=warnings
        )
    failure = prepared.failure
    if failure is not None:
        discard()
        return InPlaceStackResult(
            stack, "failed", status_before=status, detail=failure, warnings=warnings
        )
    verdict = classify_change_set(prepared.changes, nested=prepared.nested)
    if preview or not verdict.safe:
        discard()
        return InPlaceStackResult(
            stack,
            "safe" if verdict.safe else "unsafe",
            status_before=status,
            detail=verdict.summary,
            verdict=verdict,
            warnings=warnings,
        )
    settled = manager.execute_in_place_change_set(prepared)
    if settled not in _IN_PLACE_EXECUTED_STATUSES:
        return InPlaceStackResult(
            stack,
            "failed",
            status_before=status,
            detail=(
                "the change set ran and CloudFormation left the stack "
                f"{settled or 'in a status it could not read'}; the events above say why"
            ),
            verdict=verdict,
        )
    return InPlaceStackResult(
        stack,
        "created" if creating else "updated",
        status_before=status,
        detail=verdict.summary,
        verdict=verdict,
    )
