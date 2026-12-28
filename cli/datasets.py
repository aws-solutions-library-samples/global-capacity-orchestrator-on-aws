"""Named copies of an S3 prefix in each Region's persistent bucket (``gco datasets``).

A dataset is the objects under one S3 prefix, its source, copied server-side
to ``datasets/<name>/`` in the persistent bucket of one or more Regions
(``docs/REGIONAL_PERSISTENT_BUCKET.md``). A sync that had no failures writes
the manifest ``datasets/<name>/.gco-dataset.json`` last, so a copy without one
is incomplete, and :func:`dataset_locations` reports only copies that have one.
"""

from __future__ import annotations

import json
import logging
import re
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import boto3
from boto3.s3.transfer import TransferConfig, create_transfer_manager
from botocore.exceptions import ClientError

from gco.aws_client_config import dataset_copy_config

from . import __version__
from .config import GCOConfig, get_config
from .storage import StorageBucketNotFoundError, StorageManager

logger = logging.getLogger(__name__)

#: The prefix every dataset lives under in a persistent bucket.
DATASETS_PREFIX = "datasets/"
#: The manifest's name inside a dataset's prefix.
MANIFEST_NAME = ".gco-dataset.json"
#: ``--workers``: the copy requests a sync runs at once in one Region.
DEFAULT_WORKERS = 8
MIN_WORKERS = 1
MAX_WORKERS = 64
#: An object smaller than this is copied with one ``CopyObject``, any other in
#: parts of this size, which the Region's workers copy in parallel.
COPY_PART_BYTES = 64 * 1024 * 1024
#: Copies carry no object tags: a ``CopyObject`` would copy them and a
#: multipart copy would not, and copying them needs tagging permissions.
_COPY_ARGS = {"TaggingDirective": "REPLACE"}
#: The most keys one ``DeleteObjects`` request takes.
_DELETE_BATCH = 1000
#: Copies queued per worker before a sync waits for the oldest one, so the
#: futures held at once stay few however many objects a dataset has.
_QUEUED_PER_WORKER = 4
#: The error codes S3 answers with for a bucket or key that does not exist.
_NOT_FOUND = frozenset({"404", "NoSuchBucket", "NoSuchKey", "NotFound"})
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")

#: Builds the S3 client of one Region: ``factory(region, workers=None)``.
type S3ClientFactory = Callable[..., Any]


class DatasetError(RuntimeError):
    """A dataset operation that cannot go ahead, saying why."""


class ManifestParseError(DatasetError):
    """A manifest object that is there but cannot be parsed."""


def create_s3_client(region: str, *, workers: int | None = None) -> Any:
    """The S3 client this module uses in ``region``: the one place it builds one.

    ``workers`` sizes the connection pool of a client that copies with that
    many parallel requests (:func:`gco.aws_client_config.dataset_copy_config`).
    """
    if workers is None:
        return boto3.client("s3", region_name=region)
    return boto3.client("s3", region_name=region, config=dataset_copy_config(workers))


def validate_name(name: str) -> str:
    """``name`` if it can name a dataset, else ``ValueError`` saying what a name may hold."""
    if _NAME.fullmatch(name) is None:
        raise ValueError(
            f"{name!r} is not a dataset name: use 1 to 63 lowercase letters, digits, "
            "'.', '_' or '-', starting with a letter or a digit"
        )
    return name


def dataset_prefix(name: str) -> str:
    """The key prefix of dataset ``name`` in a persistent bucket: ``datasets/<name>/``."""
    return f"{DATASETS_PREFIX}{validate_name(name)}/"


def parse_s3_uri(uri: str) -> tuple[str, str]:
    """Split ``s3://bucket/prefix`` into the bucket and the prefix, read as a folder.

    The prefix comes back empty (the whole bucket) or ending in ``/``, so
    ``s3://bucket/train`` names the objects under ``train/`` and not those of
    a ``train-old/`` next to it.
    """
    if not uri.startswith("s3://"):
        raise ValueError(f"{uri!r} is not an S3 URI: write it as s3://BUCKET/PREFIX")
    bucket, _, prefix = uri.removeprefix("s3://").partition("/")
    if not bucket:
        raise ValueError(f"{uri!r} names no bucket: write it as s3://BUCKET/PREFIX")
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return bucket, prefix


def _error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _bucket_region_of(response: Mapping[str, Any]) -> str | None:
    headers = response.get("ResponseMetadata", {}).get("HTTPHeaders", {})
    region = headers.get("x-amz-bucket-region") or response.get("BucketRegion")
    return str(region) if region else None


def bucket_region(client: Any, bucket: str) -> str:
    """The Region of ``bucket``, from the ``x-amz-bucket-region`` header of ``HeadBucket``.

    S3 sends the header with a refusal too (a 403 for a caller that may not
    list the bucket), so only a bucket that does not exist, or an answer
    without the header, ends in an error here.
    """
    try:
        response = client.head_bucket(Bucket=bucket)
    except ClientError as exc:
        region = _bucket_region_of(exc.response)
        if region:
            return region
        if _error_code(exc) in _NOT_FOUND:
            raise DatasetError(f"Source bucket '{bucket}' does not exist") from exc
        raise
    region = _bucket_region_of(response)
    if not region:
        raise DatasetError(f"S3 did not say which Region bucket '{bucket}' is in")
    return region


@dataclass(frozen=True)
class ListedObject:
    """One object of a ``ListObjectsV2`` listing."""

    key: str
    size: int
    modified: datetime
    etag: str


def list_objects(client: Any, bucket: str, prefix: str) -> Iterator[ListedObject]:
    """Every object under ``prefix``, page by page (botocore URL-decodes the keys)."""
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            key = str(item["Key"])
            modified = item.get("LastModified")
            if not isinstance(modified, datetime):
                raise DatasetError(f"S3 listed s3://{bucket}/{key} without a LastModified time")
            yield ListedObject(key, int(item.get("Size", 0)), modified, str(item.get("ETag", "")))


def _contents(client: Any, bucket: str, prefix: str) -> tuple[dict[str, ListedObject], bool]:
    """The objects under ``prefix`` by relative key, and whether its top holds a manifest.

    Neither the manifest nor the key of the prefix itself (a zero-byte folder
    marker) is among the objects: a sync never copies, compares or deletes them.
    """
    objects: dict[str, ListedObject] = {}
    has_manifest = False
    for item in list_objects(client, bucket, prefix):
        relative = item.key.removeprefix(prefix)
        if relative == MANIFEST_NAME:
            has_manifest = True
        elif relative:
            objects[relative] = item
    return objects, has_manifest


@dataclass(frozen=True)
class PlannedCopy:
    """One object a sync copies, and why: ``missing``, ``size`` (the sizes differ) or ``newer``."""

    relative: str
    size: int
    etag: str
    reason: str


@dataclass(frozen=True)
class SyncPlan:
    """What a sync does in one Region: its copies, what it skips and what it deletes."""

    copies: tuple[PlannedCopy, ...]
    skipped_objects: int
    skipped_bytes: int
    deletes: tuple[tuple[str, int], ...]


def _copy_reason(source: ListedObject, existing: ListedObject | None) -> str | None:
    if existing is None:
        return "missing"
    if existing.size != source.size:
        return "size"
    if source.modified > existing.modified:
        return "newer"
    return None


def plan_sync(
    source: Mapping[str, ListedObject],
    existing: Mapping[str, ListedObject],
    *,
    delete: bool,
) -> SyncPlan:
    """Compare a source with a Region's copy, both keyed by relative key.

    An object is copied when the copy lacks it, its size differs, or the
    source's ``LastModified`` is newer than the copy's. ETags are never
    compared: a multipart or SSE-KMS copy gets an ETag of its own. With
    ``delete``, the objects of the copy that the source no longer has are
    deleted.
    """
    copies: list[PlannedCopy] = []
    skipped_objects = skipped_bytes = 0
    for relative, item in sorted(source.items()):
        reason = _copy_reason(item, existing.get(relative))
        if reason is None:
            skipped_objects += 1
            skipped_bytes += item.size
        else:
            copies.append(PlannedCopy(relative, item.size, item.etag, reason))
    deletes: tuple[tuple[str, int], ...] = ()
    if delete:
        deletes = tuple(
            sorted(
                (relative, item.size)
                for relative, item in existing.items()
                if relative not in source
            )
        )
    return SyncPlan(tuple(copies), skipped_objects, skipped_bytes, deletes)


def read_manifest(
    client: Any, bucket: str, key: str, *, strict: bool = False
) -> dict[str, Any] | None:
    """The manifest at ``key``, or ``None`` when there is none or it is not a JSON object.

    With ``strict``, an object that is there but is not a JSON object raises
    :class:`ManifestParseError`, so ``None`` only means there is none.
    """
    try:
        response = client.get_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if _error_code(exc) in _NOT_FOUND:
            return None
        raise
    try:
        document = json.loads(response["Body"].read())
    except ValueError:
        document = None
    if isinstance(document, dict):
        return document
    if strict:
        raise ManifestParseError(f"s3://{bucket}/{key} is not a JSON object")
    return None


def expiration_warning(client: Any, bucket: str, region: str) -> str | None:
    """A warning when the bucket's lifecycle rules expire current objects, dataset copies included.

    A configuration that cannot be read (a bucket without rules, or a caller
    that may not read them) gives no warning.
    """
    try:
        rules = client.get_bucket_lifecycle_configuration(Bucket=bucket).get("Rules", [])
    except Exception:  # the warning is a courtesy; the sync goes on without it
        return None
    for rule in rules:
        expiration = rule.get("Expiration", {}) if rule.get("Status") == "Enabled" else {}
        if expiration.get("Days"):
            when = f"{expiration['Days']} days after they are written"
        elif expiration.get("Date"):
            when = f"on {str(expiration['Date'])[:10]}"
        else:
            continue
        return (
            f"The persistent bucket in {region} expires objects {when}, and dataset copies "
            "with them (docs/REGIONAL_PERSISTENT_BUCKET.md#datasets)"
        )
    return None


@dataclass
class _Outcome:
    """What a sync or a delete did in one Region, object by object."""

    copied_objects: int = 0
    copied_bytes: int = 0
    deleted_objects: int = 0
    deleted_bytes: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)

    def copied(self, size: int) -> None:
        self.copied_objects += 1
        self.copied_bytes += size

    def deleted(self, size: int) -> None:
        self.deleted_objects += 1
        self.deleted_bytes += size

    def fail(self, relative: str, action: str, error: str, size: int) -> None:
        self.failures.append({"key": relative, "action": action, "bytes": size, "error": error})

    def failed_totals(self) -> dict[str, int]:
        """The objects that failed and their bytes; a failed manifest write is not an object."""
        objects = [item for item in self.failures if item["action"] != "manifest"]
        return {"objects": len(objects), "bytes": sum(item["bytes"] for item in objects)}


class _ListedSource:
    """An s3transfer subscriber that hands a copy the size and ETag its listing returned.

    With both known, s3transfer skips the ``HeadObject`` it would send the
    source and goes straight to ``CopyObject``, which copies the object's
    metadata itself. Only copies below the multipart threshold get one: a
    multipart copy needs that ``HeadObject`` to carry the content type and
    user metadata over and to pin its parts to the source's ETag.
    """

    def __init__(self, size: int, etag: str) -> None:
        self._size = size
        self._etag = etag

    def on_queued(self, future: Any, **kwargs: Any) -> None:
        future.meta.provide_transfer_size(self._size)
        future.meta.provide_object_etag(self._etag)


@dataclass(frozen=True)
class _Source:
    """The source of a sync, listed once before any Region is written."""

    uri: str
    bucket: str
    prefix: str
    region: str
    client: Any
    objects: Mapping[str, ListedObject]
    listed_at: str

    @property
    def total_bytes(self) -> int:
        return sum(item.size for item in self.objects.values())


def _settle(item: PlannedCopy, future: Any, outcome: _Outcome) -> None:
    try:
        future.result()
    except Exception as exc:  # every failed copy is reported, and the others go on
        outcome.fail(item.relative, "copy", str(exc), item.size)
    else:
        outcome.copied(item.size)


def _copy_objects(
    client: Any,
    bucket: str,
    prefix: str,
    source: _Source,
    copies: tuple[PlannedCopy, ...],
    workers: int,
    outcome: _Outcome,
) -> None:
    """Copy each planned object server-side, ``workers`` requests at a time.

    One boto3 transfer manager per Region runs every copy and every part of a
    multipart copy on its pool of ``workers`` threads. Its requests go to the
    destination Region; ``source.client``, in the source bucket's Region,
    answers the ``HeadObject`` of a multipart copy.
    """
    if not copies:
        return
    config = TransferConfig(
        multipart_threshold=COPY_PART_BYTES,
        multipart_chunksize=COPY_PART_BYTES,
        max_concurrency=workers,
        preferred_transfer_client="classic",
    )
    queued: deque[tuple[PlannedCopy, Any]] = deque()
    with create_transfer_manager(client, config) as manager:
        for item in copies:
            listed = item.size < COPY_PART_BYTES and item.etag
            future = manager.copy(
                copy_source={"Bucket": source.bucket, "Key": source.prefix + item.relative},
                bucket=bucket,
                key=prefix + item.relative,
                extra_args=dict(_COPY_ARGS),
                subscribers=[_ListedSource(item.size, item.etag)] if listed else [],
                source_client=source.client,
            )
            queued.append((item, future))
            if len(queued) >= workers * _QUEUED_PER_WORKER:
                _settle(*queued.popleft(), outcome)
        while queued:
            _settle(*queued.popleft(), outcome)


def _delete_keys(
    client: Any,
    bucket: str,
    prefix: str,
    items: Iterable[tuple[str, int]],
    outcome: _Outcome,
) -> None:
    """Delete ``prefix + relative`` for each ``(relative, size)``, without version IDs.

    The bucket is versioned, so each key gets a delete marker and S3 keeps the
    object as a noncurrent version until the bucket's lifecycle rules expire it.
    """
    pending = list(items)
    for start in range(0, len(pending), _DELETE_BATCH):
        batch = pending[start : start + _DELETE_BATCH]
        try:
            response = client.delete_objects(
                Bucket=bucket,
                Delete={
                    "Objects": [{"Key": prefix + relative} for relative, _ in batch],
                    "Quiet": True,
                },
            )
        except Exception as exc:  # the batch is reported, and the next one goes on
            for relative, size in batch:
                outcome.fail(relative, "delete", str(exc), size)
            continue
        errors = {str(error.get("Key")): error for error in response.get("Errors", [])}
        for relative, size in batch:
            error = errors.get(prefix + relative)
            if error is None:
                outcome.deleted(size)
            else:
                message = f"{error.get('Code')}: {error.get('Message')}"
                outcome.fail(relative, "delete", message, size)


def _remove_manifest(client: Any, bucket: str, prefix: str, outcome: _Outcome) -> bool:
    try:
        client.delete_object(Bucket=bucket, Key=prefix + MANIFEST_NAME)
    except Exception as exc:  # reported; the copy is then left as it is
        outcome.fail(MANIFEST_NAME, "manifest", str(exc), 0)
        return False
    return True


def _write_manifest(
    client: Any, bucket: str, prefix: str, source: _Source, outcome: _Outcome
) -> bool:
    document = {
        "source": source.uri,
        "source_region": source.region,
        "object_count": len(source.objects),
        "total_bytes": source.total_bytes,
        "synced_at": source.listed_at,
        "gco_version": __version__,
    }
    try:
        client.put_object(
            Bucket=bucket,
            Key=prefix + MANIFEST_NAME,
            Body=json.dumps(document, indent=2).encode("utf-8"),
            ContentType="application/json",
        )
    except Exception as exc:  # reported like a failed copy
        outcome.fail(MANIFEST_NAME, "manifest", str(exc), 0)
        return False
    return True


def _region_record(
    region: str,
    bucket: str,
    prefix: str,
    *,
    plan: SyncPlan | None = None,
    outcome: _Outcome | None = None,
    warning: str | None = None,
    manifest_written: bool = False,
    error: str | None = None,
) -> dict[str, Any]:
    """One Region's part of a sync result."""
    plan = plan or SyncPlan((), 0, 0, ())
    outcome = outcome or _Outcome()
    return {
        "region": region,
        "bucket": bucket,
        "s3_uri": f"s3://{bucket}/{prefix}",
        "copied": {"objects": outcome.copied_objects, "bytes": outcome.copied_bytes},
        "skipped": {"objects": plan.skipped_objects, "bytes": plan.skipped_bytes},
        "deleted": {"objects": outcome.deleted_objects, "bytes": outcome.deleted_bytes},
        "failed": outcome.failed_totals(),
        "failures": outcome.failures,
        "manifest_written": manifest_written,
        "expiration_warning": warning,
        "error": error,
        "ok": error is None and not outcome.failures,
    }


def _dry_run_record(
    region: str, bucket: str, prefix: str, plan: SyncPlan, warning: str | None
) -> dict[str, Any]:
    """A Region's plan: what a sync would copy and delete, counted as if it had."""
    outcome = _Outcome()
    for item in plan.copies:
        outcome.copied(item.size)
    for _, size in plan.deletes:
        outcome.deleted(size)
    record = _region_record(region, bucket, prefix, plan=plan, outcome=outcome, warning=warning)
    record["planned_copies"] = [
        {"key": item.relative, "bytes": item.size, "reason": item.reason} for item in plan.copies
    ]
    record["planned_deletes"] = [{"key": key, "bytes": size} for key, size in plan.deletes]
    return record


def _count(value: Any) -> int | None:
    return value if type(value) is int else None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _copy_row(
    region: str, bucket: str, prefix: str, manifest: dict[str, Any] | None, state: str
) -> dict[str, Any]:
    """One Region's copy of one dataset, as ``list`` and ``status`` report it."""
    document = manifest or {}
    return {
        "region": region,
        "name": prefix.removeprefix(DATASETS_PREFIX).removesuffix("/"),
        "state": state,
        "objects": _count(document.get("object_count")),
        "bytes": _count(document.get("total_bytes")),
        "synced_at": _text(document.get("synced_at")),
        "source": _text(document.get("source")),
        "s3_uri": f"s3://{bucket}/{prefix}",
    }


def _dataset_names(client: Any, bucket: str) -> list[str]:
    """The folders under ``datasets/``, one per dataset, complete or not."""
    names: list[str] = []
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=DATASETS_PREFIX, Delimiter="/"):
        for entry in page.get("CommonPrefixes", []):
            name = str(entry.get("Prefix", "")).removeprefix(DATASETS_PREFIX).removesuffix("/")
            if name:
                names.append(name)
    return sorted(names)


def _holds_objects(client: Any, bucket: str, prefix: str) -> bool:
    return bool(client.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1).get("Contents"))


def _disagreements(name: str, rows: list[dict[str, Any]]) -> list[str]:
    """What ``status`` says about copies that are missing, incomplete or differ."""
    notes: list[str] = []
    complete = [row for row in rows if row["state"] == "complete"]
    if all(row["state"] == "absent" for row in rows):
        notes.append(f"No Region has a copy of dataset '{name}'")
    if len({row["source"] for row in complete}) > 1:
        sources = "; ".join(f"{row['region']} from {row['source']}" for row in complete)
        notes.append(f"The copies come from different sources: {sources}")
    if len({(row["objects"], row["bytes"]) for row in complete}) > 1:
        counts = "; ".join(
            f"{row['region']} {row['objects']} objects, {row['bytes']} bytes" for row in complete
        )
        notes.append(f"The copies differ in object count or size: {counts}")
    incomplete = [row["region"] for row in rows if row["state"] == "incomplete"]
    if incomplete:
        notes.append(
            f"No manifest in {', '.join(incomplete)}: the last sync there failed or is still "
            "running; run gco datasets sync again"
        )
    return notes


@dataclass(frozen=True)
class DeletePlan:
    """The objects ``gco datasets delete`` removes from one Region's copy."""

    name: str
    region: str
    bucket: str
    objects: tuple[tuple[str, int], ...]
    manifest: tuple[tuple[str, int], ...]

    @property
    def object_count(self) -> int:
        return len(self.objects) + len(self.manifest)

    @property
    def total_bytes(self) -> int:
        return sum(size for _, size in (*self.objects, *self.manifest))


def _utc_now() -> datetime:
    return datetime.now(UTC)


class DatasetManager:
    """Sync, list, inspect and delete the dataset copies in the persistent buckets."""

    def __init__(
        self,
        config: GCOConfig | None = None,
        *,
        storage: StorageManager | None = None,
        client_factory: S3ClientFactory | None = None,
    ) -> None:
        self.config = config or get_config()
        self._storage = storage or StorageManager(self.config)
        self._client_factory = client_factory or create_s3_client
        self._clients: dict[tuple[str, int | None], Any] = {}

    def _client(self, region: str, *, workers: int | None = None) -> Any:
        key = (region, workers)
        if key not in self._clients:
            self._clients[key] = self._client_factory(region, workers=workers)
        return self._clients[key]

    def regions(self) -> list[str]:
        """The Regions of ``deployment_regions.regional`` in cdk.json, each with its own bucket."""
        return self._storage._configured_regional_regions()

    def bucket(self, region: str) -> str:
        """The persistent bucket of ``region``.

        Raises :class:`cli.storage.StorageBucketNotFoundError`, saying how to
        turn the bucket on, when the Region has none.
        """
        return self._storage.resolve_bucket("regional-persistent", region=region)["bucket"]

    def uri(self, name: str, region: str) -> str:
        """``s3://<bucket>/datasets/<name>/`` in ``region``, whether or not a copy is there."""
        return f"s3://{self.bucket(region)}/{dataset_prefix(name)}"

    def sync(
        self,
        name: str,
        source_uri: str,
        regions: Iterable[str],
        *,
        delete: bool = False,
        dry_run: bool = False,
        workers: int = DEFAULT_WORKERS,
    ) -> dict[str, Any]:
        """Copy the objects under ``source_uri`` to ``datasets/<name>/`` in each Region.

        Every Region must have a persistent bucket, and the source may not
        overlap the copy it would write. The source is listed once, then each
        Region is planned and copied in turn. A Region's failures are
        collected, not raised, and only a Region without any gets a manifest.
        """
        prefix = dataset_prefix(name)
        if not MIN_WORKERS <= workers <= MAX_WORKERS:
            raise ValueError(f"workers must be {MIN_WORKERS} to {MAX_WORKERS}, not {workers}")
        source_bucket, source_prefix = parse_s3_uri(source_uri)
        targets = list(dict.fromkeys(regions))
        if not targets:
            raise ValueError("Name at least one Region to copy the dataset into")
        buckets = {region: self.bucket(region) for region in targets}
        for region, bucket in buckets.items():
            if bucket == source_bucket and (
                source_prefix.startswith(prefix) or prefix.startswith(source_prefix)
            ):
                raise DatasetError(
                    f"s3://{source_bucket}/{source_prefix} overlaps {prefix}, the copy this sync "
                    f"writes in {region}: name a source outside it"
                )
        source = self._list_source(source_bucket, source_prefix, targets[0])
        records: list[dict[str, Any]] = []
        for region in targets:
            try:
                record = self._sync_region(
                    prefix,
                    region,
                    buckets[region],
                    source,
                    delete=delete,
                    dry_run=dry_run,
                    workers=workers,
                )
            except Exception as exc:  # one Region's failure does not stop the others
                record = _region_record(region, buckets[region], prefix, error=str(exc))
            records.append(record)
        return {
            "name": name,
            "source": source.uri,
            "source_region": source.region,
            "source_objects": len(source.objects),
            "source_bytes": source.total_bytes,
            "dry_run": dry_run,
            "delete": delete,
            "workers": workers,
            "regions": records,
            "failed_regions": [record["region"] for record in records if not record["ok"]],
        }

    def _list_source(self, bucket: str, prefix: str, probe_region: str) -> _Source:
        """List the source once, from a client in the source bucket's own Region."""
        uri = f"s3://{bucket}/{prefix}"
        region = bucket_region(self._client(probe_region), bucket)
        client = self._client(region)
        listed_at = _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
        objects, _ = _contents(client, bucket, prefix)
        if not objects:
            raise DatasetError(f"{uri} holds no objects to copy")
        return _Source(uri, bucket, prefix, region, client, objects, listed_at)

    def _sync_region(
        self,
        prefix: str,
        region: str,
        bucket: str,
        source: _Source,
        *,
        delete: bool,
        dry_run: bool,
        workers: int,
    ) -> dict[str, Any]:
        client = self._client(region, workers=workers)
        warning = expiration_warning(client, bucket, region)
        existing, has_manifest = _contents(client, bucket, prefix)
        plan = plan_sync(source.objects, existing, delete=delete)
        if dry_run:
            return _dry_run_record(region, bucket, prefix, plan, warning)
        outcome = _Outcome()
        # The manifest says the copy matches its source. It goes before the
        # copy changes, so a sync that stops halfway leaves the copy incomplete.
        if (
            has_manifest
            and (plan.copies or plan.deletes)
            and not _remove_manifest(client, bucket, prefix, outcome)
        ):
            return _region_record(
                region, bucket, prefix, plan=plan, outcome=outcome, warning=warning
            )
        _copy_objects(client, bucket, prefix, source, plan.copies, workers, outcome)
        _delete_keys(client, bucket, prefix, plan.deletes, outcome)
        written = not outcome.failures and _write_manifest(client, bucket, prefix, source, outcome)
        return _region_record(
            region,
            bucket,
            prefix,
            plan=plan,
            outcome=outcome,
            warning=warning,
            manifest_written=written,
        )

    def list_datasets(
        self, region: str | None = None
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """Every dataset copy, and each Region without a persistent bucket with the reason.

        ``region`` limits the listing to that Region, which then must have a
        persistent bucket. A copy without a manifest is ``incomplete``.
        """
        rows: list[dict[str, Any]] = []
        missing: dict[str, str] = {}
        for item in [region] if region else self.regions():
            try:
                bucket = self.bucket(item)
            except StorageBucketNotFoundError as exc:
                if region:
                    raise
                missing[item] = str(exc)
                continue
            client = self._client(item)
            for name in _dataset_names(client, bucket):
                prefix = f"{DATASETS_PREFIX}{name}/"
                manifest = read_manifest(client, bucket, prefix + MANIFEST_NAME)
                state = "incomplete" if manifest is None else "complete"
                rows.append(_copy_row(item, bucket, prefix, manifest, state))
        return rows, missing

    def status(self, name: str) -> dict[str, Any]:
        """The copy of ``name`` in every Region that has a persistent bucket.

        A copy is ``complete`` (it has a manifest), ``incomplete`` (objects
        without one) or ``absent``. ``notes`` says when the complete copies
        disagree on their source or their counts.
        """
        prefix = dataset_prefix(name)
        rows: list[dict[str, Any]] = []
        missing: dict[str, str] = {}
        for region in self.regions():
            try:
                bucket = self.bucket(region)
            except StorageBucketNotFoundError as exc:
                missing[region] = str(exc)
                continue
            client = self._client(region)
            manifest = read_manifest(client, bucket, prefix + MANIFEST_NAME)
            if manifest is not None:
                state = "complete"
            elif _holds_objects(client, bucket, prefix):
                state = "incomplete"
            else:
                state = "absent"
            rows.append(_copy_row(region, bucket, prefix, manifest, state))
        return {
            "name": name,
            "regions": rows,
            "regions_without_bucket": missing,
            "notes": _disagreements(name, rows),
        }

    def plan_delete(self, name: str, region: str) -> DeletePlan:
        """List what deleting the copy of ``name`` in ``region`` removes."""
        prefix = dataset_prefix(name)
        bucket = self.bucket(region)
        manifest: list[tuple[str, int]] = []
        objects: list[tuple[str, int]] = []
        for item in list_objects(self._client(region), bucket, prefix):
            relative = item.key.removeprefix(prefix)
            (manifest if relative == MANIFEST_NAME else objects).append((relative, item.size))
        return DeletePlan(name, region, bucket, tuple(objects), tuple(manifest))

    def delete(self, plan: DeletePlan) -> dict[str, Any]:
        """Delete a planned copy: the manifest first, then every other object.

        Without its manifest the copy reads as incomplete at once, so nothing
        uses a half-deleted copy, and a rerun finds what a failure left.
        """
        prefix = dataset_prefix(plan.name)
        client = self._client(plan.region)
        outcome = _Outcome()
        _delete_keys(client, plan.bucket, prefix, plan.manifest, outcome)
        if not outcome.failures:
            _delete_keys(client, plan.bucket, prefix, plan.objects, outcome)
        return {
            "name": plan.name,
            "region": plan.region,
            "bucket": plan.bucket,
            "s3_uri": f"s3://{plan.bucket}/{prefix}",
            "objects_deleted": outcome.deleted_objects,
            "bytes_deleted": outcome.deleted_bytes,
            "failures": outcome.failures,
        }

    def locations(self, name: str, regions: Iterable[str] | None = None) -> dict[str, str]:
        """Region -> URI of each complete copy of ``name`` (see :func:`dataset_locations`)."""
        prefix = dataset_prefix(name)
        found: dict[str, str] = {}
        for region in self.regions() if regions is None else regions:
            try:
                bucket = self.bucket(region)
                manifest = read_manifest(self._client(region), bucket, prefix + MANIFEST_NAME)
            except Exception as exc:  # a Region that cannot be read has no usable copy
                logger.info("No location for dataset %s in %s: %s", name, region, exc)
                continue
            if manifest is not None:
                found[region] = f"s3://{bucket}/{prefix}"
        return found


def dataset_locations(
    name: str,
    *,
    regions: Iterable[str] | None = None,
    config: GCOConfig | None = None,
    client_factory: S3ClientFactory | None = None,
) -> dict[str, str]:
    """Region -> ``s3://<bucket>/datasets/<name>/`` for every Region with a complete copy.

    A copy is complete when it has a manifest. ``regions`` defaults to every
    Region of ``deployment_regions.regional``; a Region without a persistent
    bucket, without a complete copy, or whose bucket cannot be read is left
    out, so a caller choosing where to run a job can prefer the Regions this
    returns and fall back to the others.
    """
    return DatasetManager(config, client_factory=client_factory).locations(name, regions)


def get_dataset_manager(config: GCOConfig | None = None) -> DatasetManager:
    """A dataset manager using the merged CLI configuration."""
    return DatasetManager(config)
