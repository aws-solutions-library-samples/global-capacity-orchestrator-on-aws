"""Validation of FSx for Lustre data repository associations, shared by the CLI and the loader.

:func:`resolve_data_repository_associations` validates the
``fsx_lustre.data_repository_associations`` list, the file system's links to S3 as
``AWS::FSx::DataRepositoryAssociation`` resources, for ``ConfigLoader`` and for
``gco stacks fsx status``. Its rules come from the FSx for Lustre guide
(https://docs.aws.amazon.com/fsx/latest/LustreGuide/create-dra-linked-data-repo.html)
and the CloudFormation reference for that resource type.

It is a module of its own, not part of :mod:`gco.fsx_lustre_config`, because
``gco upgrade`` runs the previous release's process, which already holds the
previous :mod:`gco.fsx_lustre_config` in memory: names added there would be
missing when the new release's loader imports them during the upgrade.
No AWS CDK import.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

from gco.config_blocks import BlockChecks


class FsxConfigError(ValueError):
    """An FSx for Lustre setting FSx would refuse; the message names its cdk.json path."""


_checks = BlockChecks(FsxConfigError)


# =============================================================================
# Data repository associations
# =============================================================================

#: A file system takes at most this many data repository associations.
FSX_MAX_DATA_REPOSITORY_ASSOCIATIONS = 8

#: The deployment types and Lustre versions that take associations: every
#: type but SCRATCH_1, on Lustre 2.12 or 2.15.
FSX_DRA_DEPLOYMENT_TYPES: tuple[str, ...] = ("SCRATCH_2", "PERSISTENT_1", "PERSISTENT_2")
FSX_DRA_FILE_SYSTEM_TYPE_VERSIONS: tuple[str, ...] = ("2.12", "2.15")

#: The file events automatic import and automatic export act on, in FSx's order.
FSX_DRA_EVENTS: tuple[str, ...] = ("NEW", "CHANGED", "DELETED")

#: ``ImportedFileChunkSize`` bounds in MiB (FSx uses 1024 when it is not set).
FSX_DRA_CHUNK_SIZE_MIB: tuple[int, int] = (1, 512000)

#: The longest ``FileSystemPath`` and ``DataRepositoryPath`` FSx accepts.
FSX_DRA_MAX_FILE_SYSTEM_PATH = 4096
FSX_DRA_MAX_DATA_REPOSITORY_PATH = 4357

#: An association's optional keys and their defaults: automatic import of
#: every event, no automatic export (writing into the bucket is opt-in), a
#: metadata import when the association is created, and FSx's own chunk size.
FSX_DRA_DEFAULTS: dict[str, object] = {
    "auto_import": list(FSX_DRA_EVENTS),
    "auto_export": [],
    "batch_import_metadata_on_create": True,
    "imported_file_chunk_size_mib": None,
}

#: Every key an association takes: the two paths are required.
FSX_DRA_KEYS: frozenset[str] = frozenset(
    {"file_system_path", "data_repository_path", *FSX_DRA_DEFAULTS}
)

#: The characters CloudFormation's path patterns refuse: NUL, NEL, the Unicode
#: line and paragraph separators, CR and LF.
_FORBIDDEN_PATH_CHARACTERS = re.compile(r"[\x00\x85\u2028\u2029\r\n]")

#: ``s3://bucket[/prefix]``.
_S3_URI = re.compile(r"s3://[^/\s]+(?:/.*)?", re.DOTALL)


def resolve_data_repository_associations(value: object, path: str) -> list[dict[str, Any]]:
    """Validate a ``data_repository_associations`` list (at cdk.json ``path``) and normalize it.

    ``None`` means no association. Every entry comes back with all of
    :data:`FSX_DRA_KEYS`, its defaults filled in: ``file_system_path``
    without a trailing slash (``/`` stays ``/``), ``data_repository_path``
    with one (FSx reads ``s3://bucket/prefix`` as ``s3://bucket/prefix/``), so
    writing a path either way gives the same association, and the event lists
    in FSx's order. The checks that need the rest of the block (the
    deployment type, the Lustre version, an ``import_path``) are the
    loader's.

    Raises:
        FsxConfigError: the list or an entry holds something FSx refuses:
            more than 8 entries, an unknown or missing key, a bad value, ``/``
            beside another association, or two directories or two S3 prefixes
            of which one contains the other.
    """
    if value is None:
        return []
    if not isinstance(value, list):
        raise FsxConfigError(
            f"{path} must be a list of objects, got {type(value).__name__}: {value!r}"
        )
    if len(value) > FSX_MAX_DATA_REPOSITORY_ASSOCIATIONS:
        raise FsxConfigError(
            f"{path} lists {len(value)} associations; FSx for Lustre allows at most "
            f"{FSX_MAX_DATA_REPOSITORY_ASSOCIATIONS} on a file system"
        )
    associations = [
        _resolve_association(entry, f"{path}[{index}]") for index, entry in enumerate(value)
    ]
    if len(associations) > 1:
        for index, association in enumerate(associations):
            if association["file_system_path"] == "/":
                raise FsxConfigError(
                    f"{path}[{index}].file_system_path is /, which FSx for Lustre allows only "
                    "for a file system's only association; link directories such as /ns1 "
                    "and /ns2 instead"
                )
    _reject_overlaps(
        associations,
        path,
        "file_system_path",
        lambda directory: directory.rstrip("/") + "/",
        "a directory",
    )
    _reject_overlaps(
        associations, path, "data_repository_path", lambda prefix: prefix, "an S3 prefix"
    )
    return associations


def _resolve_association(entry: object, path: str) -> dict[str, Any]:
    """One entry of the list, at ``path``, validated and with its defaults filled in."""
    if not isinstance(entry, Mapping):
        raise FsxConfigError(f"{path} must be an object, got {type(entry).__name__}: {entry!r}")
    unknown = sorted(
        str(key) for key in entry if key not in FSX_DRA_KEYS and not str(key).startswith("_comment")
    )
    if unknown:
        raise FsxConfigError(
            f"{path} contains unknown key(s): "
            + ", ".join(f"{path}.{key}" for key in unknown)
            + "; allowed keys: "
            + ", ".join(f"{path}.{key}" for key in sorted(FSX_DRA_KEYS))
        )
    for required in ("file_system_path", "data_repository_path"):
        if required not in entry:
            raise FsxConfigError(
                f"{path}.{required} is required: each association links a file system "
                "directory (file_system_path, such as /datasets) to an S3 bucket or prefix "
                "(data_repository_path, such as s3://my-bucket/datasets)"
            )
    merged: dict[str, Any] = {**FSX_DRA_DEFAULTS, **entry}
    chunk_size = merged["imported_file_chunk_size_mib"]
    return {
        "file_system_path": _file_system_path(
            merged["file_system_path"], f"{path}.file_system_path"
        ),
        "data_repository_path": _data_repository_path(
            merged["data_repository_path"], f"{path}.data_repository_path"
        ),
        "auto_import": _events(merged["auto_import"], f"{path}.auto_import"),
        "auto_export": _events(merged["auto_export"], f"{path}.auto_export"),
        "batch_import_metadata_on_create": _checks.require_bool(
            merged["batch_import_metadata_on_create"], f"{path}.batch_import_metadata_on_create"
        ),
        "imported_file_chunk_size_mib": (
            None
            if chunk_size is None
            else _checks.require_int(
                chunk_size, FSX_DRA_CHUNK_SIZE_MIB, f"{path}.imported_file_chunk_size_mib"
            )
        ),
    }


def _file_system_path(value: object, path: str) -> str:
    """An absolute directory of the file system, without its trailing slash."""
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or len(value) > FSX_DRA_MAX_FILE_SYSTEM_PATH
        or _FORBIDDEN_PATH_CHARACTERS.search(value)
    ):
        raise FsxConfigError(
            f"{path} must be an absolute path such as /datasets, at most "
            f"{FSX_DRA_MAX_FILE_SYSTEM_PATH} characters and without line breaks, got {value!r}"
        )
    parts = value[1:].split("/")
    if parts[-1] == "":
        parts.pop()
    if any(part in ("", ".", "..") for part in parts):
        raise FsxConfigError(
            f"{path} must name each directory once, with no empty, '.' or '..' part, got {value!r}"
        )
    return "/" + "/".join(parts)


def _data_repository_path(value: object, path: str) -> str:
    """An ``s3://bucket[/prefix]`` URI, ending in the slash FSx would add."""
    if (
        isinstance(value, str)
        and _S3_URI.fullmatch(value)
        and not _FORBIDDEN_PATH_CHARACTERS.search(value)
    ):
        normalized = value if value.endswith("/") else f"{value}/"
        if len(normalized) <= FSX_DRA_MAX_DATA_REPOSITORY_PATH:
            return normalized
    raise FsxConfigError(
        f"{path} must be an S3 URI (s3://bucket or s3://bucket/prefix) of at most "
        f"{FSX_DRA_MAX_DATA_REPOSITORY_PATH} characters, got {value!r}"
    )


def _events(value: object, path: str) -> list[str]:
    """A list of distinct :data:`FSX_DRA_EVENTS`, returned in FSx's order."""
    if (
        not isinstance(value, list)
        or any(event not in FSX_DRA_EVENTS for event in value)
        or len(set(value)) != len(value)
    ):
        raise FsxConfigError(
            f"{path} must be a list of distinct events from {', '.join(FSX_DRA_EVENTS)} "
            f"([] for none), got {value!r}"
        )
    return [event for event in FSX_DRA_EVENTS if event in value]


def _reject_overlaps(
    associations: list[dict[str, Any]],
    path: str,
    key: str,
    comparable: Callable[[str], str],
    what: str,
) -> None:
    """Refuse two associations whose ``key`` values are equal or one contains the other.

    ``comparable`` turns a value into a string that ends in ``/``, so one
    value contains another exactly when its comparable form is a prefix of
    the other's (``/ns1/`` of ``/ns1/sub/``, but not of ``/ns10/``).
    """
    for index, association in enumerate(associations):
        mine = comparable(association[key])
        for earlier in range(index):
            theirs = comparable(associations[earlier][key])
            if mine.startswith(theirs) or theirs.startswith(mine):
                raise FsxConfigError(
                    f"{path}[{index}].{key} {association[key]!r} overlaps "
                    f"{path}[{earlier}].{key} {associations[earlier][key]!r}: each association "
                    f"needs {what} of its own, and neither may contain the other"
                )
