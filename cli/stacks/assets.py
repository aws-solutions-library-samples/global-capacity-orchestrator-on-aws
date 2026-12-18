"""The generated Lambda assets: what proves a build current, and how one is published.

The CDK app packages four directories the CLI builds under ``lambda/``:
``kubectl-applier-simple-build``, ``helm-installer-build``,
``inference-streaming-proxy-build`` and ``capacity-supportability-build``
(:data:`CDK_ASSET_SPECS`). A build is current while its completion manifest
(``.gco-build-manifest.json``) matches the digest of its sources and of the
finished tree. A build is staged beside its final directory, given modes every
user can read, and published with an atomic rename under a per-asset
interprocess lock, so CDK never reads a half-built tree. How each asset is
built is in :mod:`cli.stacks.asset_builds`.

During ``gco upgrade`` the previous release's CLI runs this checkout's CDK app,
and both read and write these directories. The manifest format, the digests
and the lock and staging names here must stay readable by that release; see
``_CdkAssetSpec.copied_files`` and ``_AssetInputDigests``.

The mode rules for what CDK packages straight from the checkout are here too:
``check_asset_sources_readable`` refuses a checkout whose deployable sources
are owner-only, and ``normalize_staged_asset_modes`` corrects the copies CDK
stages in a cloud assembly.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import local
from typing import Any, NamedTuple

from .file_locks import _acquire_file_lock, _release_file_lock, _try_shared_file_lock

_INFERENCE_STREAMING_PACKAGE_FILES = ("index.mjs", "package.json", "package-lock.json")
_KUBECTL_PACKAGE_INPUTS = ("handler.py", "requirements.txt", "manifests")
#: Files the kubectl-applier-simple package also copies unchanged from its
#: source directory (see ``_CdkAssetSpec.copied_files``): the handler's copy of
#: gco/eks_bearer_token.py (``gco.lambda_shared_sources``).
_KUBECTL_PACKAGE_COPIES = ("eks_bearer_token.py",)
#: The lock of the complete Python dependency graph, at the project root. The
#: kubectl-applier-simple and helm-installer builds install their
#: requirements.txt constrained by it, as the service images do, so it is an
#: input of both and a change to it rebuilds them.
_REQUIREMENTS_LOCK = "requirements-lock.txt"
_LAMBDA_BUILD_MANIFEST = ".gco-build-manifest.json"
_LAMBDA_BUILD_MANIFEST_VERSION = 1

_LAMBDA_SOURCE_IGNORED_DIRECTORIES = frozenset({"__pycache__", ".mypy_cache", ".pytest_cache"})
_LAMBDA_SOURCE_IGNORED_FILES = frozenset({".DS_Store"})

#: How often a publisher waiting for the exclusive asset lock checks whether
#: another process published the asset meanwhile. The check digests the source
#: and build trees, so it runs far less often than the lock retries.
_ASSET_PUBLISHED_RECHECK_SECONDS = 2.0


@dataclass(frozen=True)
class _CdkAssetSpec:
    """One canonical generated asset consumed by the CDK application."""

    name: str
    source_directory: str
    build_directory: str
    source_inputs: tuple[str, ...] | None
    #: Files outside the source directory, relative to the project root, that
    #: the build also reads. They are part of the source digest.
    project_inputs: tuple[str, ...] = ()
    #: Files of the source directory, outside ``source_inputs``, that the build
    #: copies unchanged. A build is current only while its copy of each one
    #: matches the source, so they need no digest. Adding a file to
    #: ``source_inputs`` instead would change ``source_digest``, which an
    #: earlier release's CLI recomputes from its own selection during
    #: ``gco upgrade``: it would find every build of this release stale, and
    #: the two would rebuild each other's builds on every CDK command.
    copied_files: tuple[str, ...] = ()

    def paths(self, project_root: Path) -> tuple[Path, Path]:
        lambda_dir = project_root / "lambda"
        return lambda_dir / self.source_directory, lambda_dir / self.build_directory


_KUBECTL_CDK_ASSET = _CdkAssetSpec(
    name="kubectl-applier-simple",
    source_directory="kubectl-applier-simple",
    build_directory="kubectl-applier-simple-build",
    source_inputs=_KUBECTL_PACKAGE_INPUTS,
    project_inputs=(_REQUIREMENTS_LOCK,),
    copied_files=_KUBECTL_PACKAGE_COPIES,
)
_HELM_CDK_ASSET = _CdkAssetSpec(
    name="helm-installer",
    source_directory="helm-installer",
    build_directory="helm-installer-build",
    source_inputs=None,
    project_inputs=(_REQUIREMENTS_LOCK,),
)
_INFERENCE_STREAMING_CDK_ASSET = _CdkAssetSpec(
    name="inference-streaming-proxy",
    source_directory="inference-streaming-proxy",
    build_directory="inference-streaming-proxy-build",
    source_inputs=_INFERENCE_STREAMING_PACKAGE_FILES,
)
_SUPPORTABILITY_CDK_ASSET = _CdkAssetSpec(
    name="capacity-supportability",
    source_directory="capacity-supportability",
    build_directory="capacity-supportability-build",
    source_inputs=("handler.py", "requirements.txt"),
    project_inputs=(_REQUIREMENTS_LOCK,),
)
CDK_ASSET_SPECS = (
    _KUBECTL_CDK_ASSET,
    _HELM_CDK_ASSET,
    _INFERENCE_STREAMING_CDK_ASSET,
    _SUPPORTABILITY_CDK_ASSET,
)


class _AssetThreadState(local):
    """Per-thread nesting state; each OS lock still spans the full process."""

    def __init__(self) -> None:
        self.held: dict[str, tuple[bool, int]] = {}
        self.active_consumers: dict[str, int] = {}


_asset_thread_state = _AssetThreadState()


def _asset_tree_paths(root: Path, source_inputs: tuple[str, ...] | None) -> Iterator[Path]:
    """Yield deterministic source or build-tree entries below ``root``."""
    selected: set[Path] = set()
    if source_inputs is None:
        selected.update(root.rglob("*"))
    else:
        for relative_name in source_inputs:
            path = root / relative_name
            if not path.exists() and not path.is_symlink():
                raise FileNotFoundError(path)
            selected.add(path)
            if path.is_dir() and not path.is_symlink():
                selected.update(path.rglob("*"))
    yield from sorted(selected, key=lambda path: path.relative_to(root).as_posix())


def _asset_tree_digest(
    root: Path,
    *,
    source_inputs: tuple[str, ...] | None = None,
) -> str | None:
    """Hash every deployable entry in a source selection or complete build tree.

    The completion manifest and local cache files are excluded. Regular-file
    content, paths, modes, directory entries, and symlink targets are included
    so removing any installed transitive dependency invalidates the build.
    """
    if not root.is_dir():
        return None
    digest = hashlib.sha256()
    try:
        for path in _asset_tree_paths(root, source_inputs):
            relative = path.relative_to(root)
            if any(part in _LAMBDA_SOURCE_IGNORED_DIRECTORIES for part in relative.parts):
                continue
            if (
                path.name in _LAMBDA_SOURCE_IGNORED_FILES
                or path.name == _LAMBDA_BUILD_MANIFEST
                or path.suffix in {".pyc", ".pyo"}
            ):
                continue

            metadata = path.lstat()
            relative_bytes = relative.as_posix().encode("utf-8")
            digest.update(len(relative_bytes).to_bytes(8, "big"))
            digest.update(relative_bytes)
            digest.update(stat.S_IMODE(metadata.st_mode).to_bytes(4, "big"))

            if path.is_symlink():
                target = os.readlink(path).encode("utf-8")
                digest.update(b"L")
                digest.update(len(target).to_bytes(8, "big"))
                digest.update(target)
            elif path.is_dir():
                digest.update(b"D")
            elif path.is_file():
                file_digest = hashlib.sha256()
                with path.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        file_digest.update(chunk)
                digest.update(b"F")
                digest.update(file_digest.digest())
            else:
                return None
    except OSError, UnicodeError:
        return None
    return digest.hexdigest()


class _AssetInputDigests(NamedTuple):
    """What one asset build was made from, as its completion manifest records it.

    ``source`` digests the asset's own source selection and is recorded as
    ``source_digest``, exactly as earlier releases record and compare it.
    ``project`` digests the files outside the source directory that the build
    also reads (``_CdkAssetSpec.project_inputs``) and is recorded as
    ``project_digest``; it is None for an asset that reads none.

    Keeping the two apart keeps a build this release publishes current for an
    earlier release's CLI, which reads only ``source_digest``. ``gco upgrade``
    needs that: the earlier release's CLI prepares the packages before each CDK
    command, then this release's app prepares them again while it synthesizes.
    Had the two disagreed about which build is current, each would rebuild the
    other's build on every command.
    """

    source: str
    project: str | None


def _asset_input_digests(
    source_dir: Path,
    *,
    source_inputs: tuple[str, ...] | None,
    project_inputs: tuple[str, ...] = (),
) -> _AssetInputDigests | None:
    """Hash everything one asset is built from: its source selection and project inputs.

    ``source_dir`` is ``<project root>/lambda/<name>`` (``_CdkAssetSpec.paths``),
    and ``project_inputs`` are relative to that project root. A missing or
    unreadable input gives ``None``, like a missing source file.
    """
    source_digest = _asset_tree_digest(source_dir, source_inputs=source_inputs)
    if source_digest is None:
        return None
    if not project_inputs:
        return _AssetInputDigests(source_digest, None)
    project_digest = _asset_tree_digest(source_dir.parent.parent, source_inputs=project_inputs)
    if project_digest is None:
        return None
    return _AssetInputDigests(source_digest, project_digest)


def _read_build_manifest(build_dir: Path) -> dict[str, Any] | None:
    try:
        value = json.loads((build_dir / _LAMBDA_BUILD_MANIFEST).read_text(encoding="utf-8"))
    except OSError, UnicodeError, json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


#: The modes every published asset entry carries. Lambda reads a zip entry as
#: an unprivileged user, and a Dockerfile COPY keeps the build context's modes
#: in an image whose later steps run as a non-root user, so an entry that only
#: the deploying user can read deploys cleanly and fails at run time. Git
#: records exactly these two file modes, so a build made under the default
#: umask already has them and its digest (which hashes modes) does not change.
_PUBLISHED_DIRECTORY_MODE = 0o755
_PUBLISHED_EXECUTABLE_MODE = 0o755
_PUBLISHED_FILE_MODE = 0o644


def _modes_gate_reads() -> bool:
    """Whether POSIX mode bits decide who may read a file (they do not on Windows)."""
    return os.name != "nt"


def _published_mode(metadata: os.stat_result) -> int | None:
    """Return the mode a published entry must have, or ``None`` to keep its own.

    Symlinks keep theirs: nothing reads a link's own mode, and ``os.chmod``
    would follow the link to its target.
    """
    if stat.S_ISDIR(metadata.st_mode):
        return _PUBLISHED_DIRECTORY_MODE
    if stat.S_ISREG(metadata.st_mode):
        return _PUBLISHED_EXECUTABLE_MODE if metadata.st_mode & 0o111 else _PUBLISHED_FILE_MODE
    return None


def _hidden_from_other_users(metadata: os.stat_result) -> bool:
    """A file others cannot read, or a directory others cannot list and enter."""
    if stat.S_ISDIR(metadata.st_mode):
        return metadata.st_mode & 0o005 != 0o005
    if stat.S_ISREG(metadata.st_mode):
        return not metadata.st_mode & 0o004
    return False


def _publish_mode(path: Path) -> bool:
    """Give one asset entry its published mode; return whether it had to change."""
    metadata = path.lstat()
    wanted = _published_mode(metadata)
    if wanted is None or stat.S_IMODE(metadata.st_mode) == wanted:
        return False
    # World-readable on purpose: the Lambda runtime and an image's non-root
    # user must read every file and list and enter every directory.
    # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
    os.chmod(path, wanted)
    return True


def _normalize_asset_modes(root: Path) -> bool:
    """Give a staged asset tree its publishable modes, whatever the umask was.

    ``pip install -t`` and ``npm ci`` create files under the process umask, and
    ``shutil.copy2`` / ``copytree`` copy the checkout's own modes, so a build
    made under ``umask 077`` (or from a checkout made under it) would publish
    owner-only files. CDK's asset hash ignores modes, so such a zip would also
    be reused from the bootstrap bucket by later deploys. This runs before the
    completion manifest is written, so the build digest records the final
    modes. ``root`` may also be a single file; a symlink is left as it is.
    Windows modes do not gate reads, so it is a no-op there.

    Returns:
        Whether any entry's mode had to change.
    """
    if not _modes_gate_reads():
        return False
    changed = _publish_mode(root)
    if root.is_symlink() or not root.is_dir():
        return changed
    for directory, directories, files in os.walk(root):
        for name in (*directories, *files):
            changed = _publish_mode(Path(directory, name)) or changed
    return changed


def _asset_tree_is_world_readable(root: Path) -> bool:
    """Whether every entry below ``root`` is readable (and searchable) by every user.

    A build published before modes were normalized can hold owner-only
    entries that its own manifest still matches; failing freshness on it makes
    the next deploy rebuild (and so re-upload) it. ``root`` itself is not
    judged: no asset carries its mode, and the staging directory it was
    renamed from was created owner-only by ``tempfile.mkdtemp``.
    """
    if not _modes_gate_reads():
        return True
    try:
        for directory, directories, files in os.walk(root):
            for name in (*directories, *files):
                if _hidden_from_other_users(Path(directory, name).lstat()):
                    return False
    except OSError:
        return False
    return True


#: Where cdk-assets keeps the zip it packages from a staged directory, as
#: ``<asset manifest directory>/.cache/<asset id>.zip``. It publishes that zip,
#: without reading the staged copy again, whenever the bootstrap bucket lacks
#: the object.
_CDK_ASSET_ZIP_CACHE = ".cache"


def _cloud_assembly_asset_manifests(assembly: Path) -> list[Path]:
    """Every asset manifest a cloud assembly lists, its nested assemblies' included."""
    manifests: list[Path] = []
    pending = [assembly]
    while pending:
        directory = pending.pop()
        try:
            document = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        except OSError, ValueError:
            continue
        for artifact in (document.get("artifacts") or {}).values():
            properties = artifact.get("properties") or {}
            if artifact.get("type") == "cdk:asset-manifest" and properties.get("file"):
                manifests.append(directory / properties["file"])
            elif artifact.get("type") == "cdk:cloud-assembly" and properties.get("directoryName"):
                pending.append(directory / properties["directoryName"])
    return manifests


def _published_asset_copies(assembly: Path) -> dict[Path, set[Path]]:
    """Map each staged copy a cloud assembly publishes to the zips cached from it.

    CDK stages every asset at the top of the assembly as ``asset.<hash>``
    (a directory, or a file for a single-file asset), nested assemblies
    included; the stack templates are file assets too, but nothing stages
    them. Only the copies the assembly's asset manifests name are returned:
    CDK never removes a copy that a later synth stops using.
    """
    top = Path(os.path.normpath(assembly))
    copies: dict[Path, set[Path]] = {}
    for manifest_path in _cloud_assembly_asset_manifests(assembly):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            continue
        work_dir = manifest_path.parent
        # (path relative to the manifest, id of the zip cdk-assets caches from it)
        sources: list[tuple[Any, str | None]] = []
        for asset_id, asset in (manifest.get("files") or {}).items():
            source = asset.get("source") or {}
            zipped = source.get("packaging") == "zip"
            sources.append((source.get("path"), asset_id if zipped else None))
        for asset in (manifest.get("dockerImages") or {}).values():
            sources.append(((asset.get("source") or {}).get("directory"), None))
        for relative, zip_id in sources:
            if not isinstance(relative, str):
                continue
            copy = Path(os.path.normpath(work_dir / relative))
            if copy.parent != top or not copy.name.startswith("asset."):
                continue
            zips = copies.setdefault(copy, set())
            if zip_id is not None:
                zips.add(work_dir / _CDK_ASSET_ZIP_CACHE / f"{zip_id}.zip")
    return copies


def normalize_staged_asset_modes(assembly_directory: str | Path) -> list[str]:
    """Give every asset copy a cloud assembly publishes git's modes.

    CDK copies each asset into the cloud assembly before the CDK CLI zips,
    builds or uploads it. The copy's files keep the checkout's modes, but CDK
    creates its directories under the process umask, and an image's ``COPY``
    keeps them: from a shell running ``umask 077``, the service images could
    not import their own entry modules as their non-root users and failed the
    distroless runtime smoke. CDK also reuses a staged copy for every later
    synth of the same content (the hash ignores modes), so an owner-only copy
    outlives the umask that made it, and so does any zip cdk-assets packaged
    from it. ``app.py`` runs this as soon as synthesis finishes, so the copies
    the CLI then publishes have git's modes however and whenever they were
    staged, even by a ``cdk`` command run directly; a cached zip of a copy this
    had to correct is removed so the next publish packages the corrected copy.
    Templates and manifests keep the caller's modes, since no asset carries
    them. Windows modes do not gate reads, so it is a no-op there.

    Returns:
        The names of the staged copies whose modes were corrected, sorted.
    """
    if not _modes_gate_reads():
        return []
    corrected: list[str] = []
    for copy, zips in sorted(_published_asset_copies(Path(assembly_directory)).items()):
        if not (copy.exists() or copy.is_symlink()):
            continue
        if _normalize_asset_modes(copy):
            corrected.append(copy.name)
            for packaged in zips:
                packaged.unlink(missing_ok=True)
    return corrected


def _write_build_manifest(
    build_dir: Path, source_digest: str, project_digest: str | None = None
) -> None:
    """Write the completion marker only after the staged build is complete.

    ``project_digest`` is written only for an asset with project inputs (see
    :class:`_AssetInputDigests`).
    """
    build_digest = _asset_tree_digest(build_dir)
    if build_digest is None:
        raise RuntimeError(f"Unable to hash completed Lambda asset {build_dir.name}")
    manifest = {
        "schema_version": _LAMBDA_BUILD_MANIFEST_VERSION,
        "source_digest": source_digest,
        "build_digest": build_digest,
    }
    if project_digest is not None:
        manifest["project_digest"] = project_digest
    manifest_path = build_dir / _LAMBDA_BUILD_MANIFEST
    with manifest_path.open("x", encoding="utf-8") as handle:
        json.dump(manifest, handle, sort_keys=True, separators=(",", ":"))
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    # The manifest ships inside the asset too and is created under the umask.
    # It is not part of the build digest, so its mode can be set afterwards.
    if _modes_gate_reads():
        os.chmod(manifest_path, _PUBLISHED_FILE_MODE)


def _copied_files_match(source_dir: Path, build_dir: Path, copied_files: tuple[str, ...]) -> bool:
    """Return whether the build's copy of each ``copied_files`` entry equals its source."""
    try:
        return all(
            (build_dir / name).read_bytes() == (source_dir / name).read_bytes()
            for name in copied_files
        )
    except OSError:
        return False


def _asset_build_is_fresh_unlocked(
    source_dir: Path,
    build_dir: Path,
    *,
    source_inputs: tuple[str, ...] | None,
    project_inputs: tuple[str, ...] = (),
    copied_files: tuple[str, ...] = (),
) -> bool:
    manifest = _read_build_manifest(build_dir)
    if manifest is None or manifest.get("schema_version") != _LAMBDA_BUILD_MANIFEST_VERSION:
        return False
    inputs = _asset_input_digests(
        source_dir, source_inputs=source_inputs, project_inputs=project_inputs
    )
    build_digest = _asset_tree_digest(build_dir)
    # A manifest without project_digest (an earlier release's build of an
    # asset that now has project inputs) is stale; one for an asset without
    # project inputs has none and needs none. An earlier release's build
    # lacks a file this release copies, so it is stale too.
    return (
        inputs is not None
        and build_digest is not None
        and manifest.get("source_digest") == inputs.source
        and manifest.get("project_digest") == inputs.project
        and manifest.get("build_digest") == build_digest
        and _copied_files_match(source_dir, build_dir, copied_files)
        and _asset_tree_is_world_readable(build_dir)
    )


def _thread_asset_locks() -> dict[str, tuple[bool, int]]:
    """Return locks held by the current thread for safe nested consumers."""
    return _asset_thread_state.held


def _asset_lock_path(build_dir: Path) -> Path:
    """The lock file that guards ``build_dir``; it outlives every publish."""
    return build_dir.with_name(f".{build_dir.name}.lock")


@contextmanager
def _lambda_asset_lock(
    build_dir: Path,
    *,
    exclusive: bool,
    stop_waiting: Callable[[], bool] | None = None,
) -> Iterator[bool]:
    """Serialize publishers and keep freshness reads off rename windows.

    Yields True while the lock is held. With ``stop_waiting`` a contended wait
    can end early (see ``_acquire_file_lock``); the block then receives False
    and runs with nothing locked, so a caller that passes it must check.
    """
    build_dir.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _asset_lock_path(build_dir)
    lock_key = os.path.normcase(os.path.abspath(lock_path))
    held = _thread_asset_locks()
    existing = held.get(lock_key)
    if existing is not None:
        held_exclusive, depth = existing
        if exclusive and not held_exclusive:
            raise RuntimeError(f"Cannot upgrade shared asset lock to exclusive: {lock_path}")
        held[lock_key] = (held_exclusive, depth + 1)
        try:
            yield True
        finally:
            held[lock_key] = (held_exclusive, depth)
        return

    with lock_path.open("a+b") as lock_file:
        if not _acquire_file_lock(
            lock_file,
            exclusive=exclusive,
            purpose="asset",
            stop_waiting=stop_waiting,
        ):
            yield False
            return
        held[lock_key] = (exclusive, 1)
        try:
            yield True
        finally:
            held.pop(lock_key, None)
            _release_file_lock(lock_file)


def _published_while_waiting(
    source_dir: Path,
    build_dir: Path,
    *,
    source_inputs: tuple[str, ...] | None,
    project_inputs: tuple[str, ...] = (),
    copied_files: tuple[str, ...] = (),
) -> Callable[[], bool]:
    """Return a check that another process published a fresh ``build_dir``.

    For a publisher waiting for the exclusive asset lock. Once the asset is
    fresh, every pytest worker that sees it so holds a shared lock on it for
    its whole session, so a publisher that queued behind another one's rebuild
    would wait out GCO_ASSET_LOCK_TIMEOUT_SECONDS for a lock it no longer
    needs. The check digests both trees, so it runs at most every
    ``_ASSET_PUBLISHED_RECHECK_SECONDS``, under a non-blocking shared lock on
    its own descriptor of the lock file; a held exclusive lock (a publish in
    progress) counts as not published yet.
    """
    next_check = time.monotonic() + _ASSET_PUBLISHED_RECHECK_SECONDS

    def published() -> bool:
        nonlocal next_check
        now = time.monotonic()
        if now < next_check:
            return False
        next_check = now + _ASSET_PUBLISHED_RECHECK_SECONDS
        with _asset_lock_path(build_dir).open("a+b") as probe_file:
            if not _try_shared_file_lock(probe_file):
                return False
            try:
                return _asset_build_is_fresh_unlocked(
                    source_dir,
                    build_dir,
                    source_inputs=source_inputs,
                    project_inputs=project_inputs,
                    copied_files=copied_files,
                )
            finally:
                _release_file_lock(probe_file)

    return published


def _asset_build_is_fresh(
    source_dir: Path,
    build_dir: Path,
    *,
    source_inputs: tuple[str, ...] | None,
    project_inputs: tuple[str, ...] = (),
    copied_files: tuple[str, ...] = (),
) -> bool:
    with _lambda_asset_lock(build_dir, exclusive=False):
        return _asset_build_is_fresh_unlocked(
            source_dir,
            build_dir,
            source_inputs=source_inputs,
            project_inputs=project_inputs,
            copied_files=copied_files,
        )


def _remove_asset_tree(path: Path) -> None:
    if path.exists() or path.is_symlink():
        _safe_rmtree(path)


def _recover_interrupted_asset_publish(build_dir: Path) -> None:
    """Restore a prior final tree and discard abandoned staging directories."""
    staging_dirs = list(build_dir.parent.glob(f".{build_dir.name}.staging-*"))
    backup_dirs = list(build_dir.parent.glob(f".{build_dir.name}.backup-*"))

    if not build_dir.exists() and backup_dirs:
        try:
            newest_backup = max(backup_dirs, key=lambda path: path.stat().st_mtime_ns)
        except OSError:
            newest_backup = backup_dirs[0]
        os.replace(newest_backup, build_dir)

    for path in [*staging_dirs, *backup_dirs]:
        _remove_asset_tree(path)


def _publish_staged_asset(staging_dir: Path, build_dir: Path) -> None:
    """Publish one complete staged tree with rollback to the previous final."""
    backup_dir = build_dir.with_name(f".{build_dir.name}.backup-{uuid.uuid4().hex}")
    had_previous = build_dir.exists()
    if had_previous:
        os.replace(build_dir, backup_dir)
    try:
        os.replace(staging_dir, build_dir)
    except Exception:
        if had_previous and backup_dir.exists() and not build_dir.exists():
            os.replace(backup_dir, build_dir)
        raise
    if backup_dir.exists():
        _remove_asset_tree(backup_dir)


def _prepare_lambda_asset(
    source_dir: Path,
    build_dir: Path,
    *,
    source_inputs: tuple[str, ...] | None,
    display_name: str,
    builder: Callable[[Path], None],
    project_inputs: tuple[str, ...] = (),
    copied_files: tuple[str, ...] = (),
) -> bool:
    """Build and atomically publish an asset when its completion proof is stale.

    Freshness is checked under a *shared* lock first, so the common case —
    the asset is already source-current — never contends: concurrent pytest
    workers validate in parallel instead of serialising behind one writer,
    and a deploy/destroy against fresh assets never blocks on a pytest
    session's session-long shared locks. Only a genuinely stale asset
    escalates to the exclusive publisher lock, which re-checks freshness
    after acquisition (another publisher may have finished the same rebuild
    while this one waited). While it waits, it also stops waiting as soon as
    another publisher's build is fresh: the pytest sessions that then hold
    shared locks for their whole run would otherwise keep the exclusive lock
    from it until the timeout.

    ``project_inputs`` are the files outside ``source_dir``, relative to the
    project root, that ``builder`` also reads (``_CdkAssetSpec.project_inputs``).
    The completion manifest records them with the source selection, so a
    change to one makes the build stale. ``copied_files`` are the files of
    ``source_dir`` that ``builder`` copies unchanged
    (``_CdkAssetSpec.copied_files``); a build whose copy differs is stale.
    """
    if _asset_build_is_fresh(
        source_dir,
        build_dir,
        source_inputs=source_inputs,
        project_inputs=project_inputs,
        copied_files=copied_files,
    ):
        return False
    with _lambda_asset_lock(
        build_dir,
        exclusive=True,
        stop_waiting=_published_while_waiting(
            source_dir,
            build_dir,
            source_inputs=source_inputs,
            project_inputs=project_inputs,
            copied_files=copied_files,
        ),
    ) as locked:
        if not locked:
            return False
        _recover_interrupted_asset_publish(build_dir)
        inputs = _asset_input_digests(
            source_dir, source_inputs=source_inputs, project_inputs=project_inputs
        )
        if inputs is None or not all((source_dir / name).is_file() for name in copied_files):
            raise RuntimeError(f"{display_name} source inputs are incomplete or unreadable")
        if _asset_build_is_fresh_unlocked(
            source_dir,
            build_dir,
            source_inputs=source_inputs,
            project_inputs=project_inputs,
            copied_files=copied_files,
        ):
            return False

        # Progress goes to stderr: this runs inside the CDK app too, whose
        # stdout `cdk list` reports as one stack name per line.
        print(f"  Building {display_name}...", file=sys.stderr)
        staging_dir = Path(
            tempfile.mkdtemp(prefix=f".{build_dir.name}.staging-", dir=build_dir.parent)
        )
        try:
            builder(staging_dir)
            _normalize_asset_modes(staging_dir)
            if (
                _asset_input_digests(
                    source_dir, source_inputs=source_inputs, project_inputs=project_inputs
                )
                != inputs
            ):
                raise RuntimeError(f"{display_name} sources changed while packaging")
            _write_build_manifest(staging_dir, inputs.source, inputs.project)
            if not _asset_build_is_fresh_unlocked(
                source_dir,
                staging_dir,
                source_inputs=source_inputs,
                project_inputs=project_inputs,
                copied_files=copied_files,
            ):
                raise RuntimeError(f"{display_name} completion manifest verification failed")
            _publish_staged_asset(staging_dir, build_dir)
        finally:
            _remove_asset_tree(staging_dir)
        print(f"  {display_name} built successfully", file=sys.stderr)
        return True


class AssetPermissionError(RuntimeError):
    """Deployable sources in the checkout are not readable by every user."""


#: The checkout paths CDK packages exactly as they sit on disk, relative to
#: the project root: every plain Lambda directory under ``lambda/`` (zipped as
#: is, or a Docker build context) and the service images' build context,
#: which the root ``.dockerignore`` narrows to ``gco/``, ``cli/``,
#: ``service_images/``, ``pyproject.toml`` and ``requirements-lock.txt`` and the
#: image assets narrow further (the regional stack excludes ``cli/**``,
#: ``gco/stacks/**`` and ``service_images/README.md``).
_ASSET_SOURCE_ROOTS = ("lambda", "gco", "service_images", "pyproject.toml", "requirements-lock.txt")
#: Paths below those roots that never reach an asset as they are.
_ASSET_SOURCE_EXCLUDED = frozenset({"gco/stacks", "service_images/README.md"})
#: Lambda sources CDK never packages directly: only their generated builds
#: are assets, and ``_normalize_asset_modes`` gives those their modes.
_CLI_BUILT_LAMBDA_SOURCES = frozenset(
    {"kubectl-applier-simple", "inference-streaming-proxy", "capacity-supportability"}
)
_ASSET_SOURCE_IGNORED_DIRECTORIES = _LAMBDA_SOURCE_IGNORED_DIRECTORIES | {"node_modules"}
_ASSET_SOURCE_REPORT_LIMIT = 10


def _skip_asset_source_directory(parent: str, name: str) -> bool:
    if name in _ASSET_SOURCE_IGNORED_DIRECTORIES or f"{parent}/{name}" in _ASSET_SOURCE_EXCLUDED:
        return True
    # Generated builds with their lock, staging and backup siblings, and the
    # CLI-built sources: the CLI normalizes what it publishes from them.
    return parent == "lambda" and (
        name.startswith(".") or name.endswith("-build") or name in _CLI_BUILT_LAMBDA_SOURCES
    )


def _skip_asset_source_file(parent: str, name: str) -> bool:
    if name in _LAMBDA_SOURCE_IGNORED_FILES or name.endswith((".pyc", ".pyo")):
        return True
    # Files directly under lambda/ (its README and the asset locks) are in no asset.
    return parent == "lambda" or f"{parent}/{name}" in _ASSET_SOURCE_EXCLUDED


def unreadable_asset_sources(project_root: str | Path) -> list[str]:
    """Return the deployable checkout paths other users cannot read, sorted.

    Covers :data:`_ASSET_SOURCE_ROOTS`: files must be world-readable and
    directories world-readable and searchable. Symlinks are not judged by
    their own mode. Paths are relative to ``project_root``, POSIX-style.
    """
    root = Path(project_root)
    offenders: list[str] = []

    def check(path: Path) -> None:
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            return  # removed while walking (an editor's scratch file): nothing to package
        except OSError:
            offenders.append(path.relative_to(root).as_posix())
            return
        if _hidden_from_other_users(metadata):
            offenders.append(path.relative_to(root).as_posix())

    for name in _ASSET_SOURCE_ROOTS:
        top = root / name
        if not top.exists():
            continue
        check(top)
        if top.is_symlink() or not top.is_dir():
            continue
        for directory, directories, files in os.walk(top):
            current = Path(directory)
            parent = current.relative_to(root).as_posix()
            directories[:] = sorted(
                entry for entry in directories if not _skip_asset_source_directory(parent, entry)
            )
            for entry in directories:
                check(current / entry)
            for entry in sorted(files):
                if not _skip_asset_source_file(parent, entry):
                    check(current / entry)
    return sorted(offenders)


def check_asset_sources_readable(project_root: str | Path) -> None:
    """Refuse to deploy from a checkout whose deployable sources are owner-only.

    CDK zips plain Lambda directories and builds the service images from the
    checkout exactly as it is on disk, and its asset hash ignores file modes.
    A checkout made under a restrictive umask therefore uploads Lambda code
    the Lambda runtime cannot read (the function deploys and then fails when
    invoked), fails the service image builds once they run as their non-root
    user, and leaves those unreadable zips in the bootstrap bucket for later
    deploys to reuse. Runs before anything is packaged. Windows modes do not
    gate reads, so there is nothing to check there.

    Raises:
        AssetPermissionError: naming the offending paths and the fix.
    """
    if not _modes_gate_reads():
        return
    offenders = unreadable_asset_sources(project_root)
    if not offenders:
        return
    shown = ", ".join(offenders[:_ASSET_SOURCE_REPORT_LIMIT])
    if len(offenders) > _ASSET_SOURCE_REPORT_LIMIT:
        shown += f" (and {len(offenders) - _ASSET_SOURCE_REPORT_LIMIT} more)"
    raise AssetPermissionError(
        f"{len(offenders)} deployable path(s) in the checkout are not readable by every "
        f"user: {shown}. CDK packages them as they are, so Lambda could not read the "
        "uploaded code and the service image builds would fail; a checkout made under a "
        "restrictive umask (such as 077) does this. Make files world-readable and "
        "directories world-searchable from the repository root, then deploy again: "
        f"chmod -R a+rX {' '.join(_ASSET_SOURCE_ROOTS)}"
    )


def _safe_rmtree(path: Path) -> None:
    """Remove a directory tree, handling broken symlinks on macOS.

    shutil.rmtree can fail with ``OSError: [Errno 66] Directory not empty``
    on macOS when pip-installed packages (e.g. botocore) contain broken
    symlinks or extended-attribute resource forks.

    Falls back to ``rm -rf`` via subprocess, but only after validating the
    path is a real directory under the project tree to avoid accidents.
    """
    resolved = path.resolve()

    # Safety: refuse to remove anything that isn't clearly a final, staging,
    # or rollback Lambda build artifact inside the project tree.
    artifact_name = resolved.name
    is_final = artifact_name.endswith("-build")
    is_ephemeral = artifact_name.startswith(".") and (
        ".staging-" in artifact_name or ".backup-" in artifact_name
    )
    if "lambda" not in resolved.parts or not (is_final or is_ephemeral):
        raise ValueError(f"Refusing to remove unexpected path: {resolved}")

    try:
        shutil.rmtree(str(resolved))
    except OSError:
        subprocess.run(["rm", "-rf", "--", str(resolved)], check=True)
