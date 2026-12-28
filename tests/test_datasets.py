"""Behavioral tests for the dataset copies behind `gco datasets` (`cli/datasets.py`): server-side copies of an S3 prefix into each Region's persistent bucket through boto3's real transfer manager, the incremental plan, `--delete`, the manifest written last, `list`, `status`, `delete` and `dataset_locations`. S3 is an in-memory fake shared by the clients of every Region; no AWS calls.

The fake refuses a call on a bucket from a client of another Region, so the
tests also prove which client each request goes through: listings and writes
go to the bucket's own Region and the source's ``HeadObject`` to the source
Region. One test drives real botocore clients whose requests are answered
locally, for the request shapes of keys with special characters and of a
multipart copy.
"""

from __future__ import annotations

import io
import json
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import quote, quote_plus

import boto3
import pytest
from botocore.awsrequest import AWSResponse

from cli import __version__
from cli import datasets as datasets_module
from cli.config import GCOConfig
from cli.datasets import (
    COPY_PART_BYTES,
    DatasetError,
    DatasetManager,
    ListedObject,
    ManifestParseError,
    bucket_region,
    create_s3_client,
    dataset_locations,
    dataset_prefix,
    expiration_warning,
    get_dataset_manager,
    list_objects,
    parse_s3_uri,
    plan_sync,
    read_manifest,
    validate_name,
)
from cli.storage import StorageBucketNotFoundError, StorageManager
from tests._aws import client_error

NOW = datetime(2026, 12, 4, 3, 0, tzinfo=UTC)
SOURCE = "s3://source-data/train"
EAST = "us-east-1"
WEST = "us-west-2"
BUCKETS = {EAST: "persistent-east", WEST: "persistent-west"}
MANIFEST = "datasets/imagenet/.gco-dataset.json"


@dataclass
class FakeObject:
    size: int
    modified: datetime
    etag: str
    body: bytes = b""
    metadata: dict[str, str] = field(default_factory=dict)
    content_type: str = "binary/octet-stream"
    origin: str = ""


class World:
    """Every bucket the fake clients see, shared by the clients of all Regions."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.buckets: dict[str, dict[str, FakeObject]] = {}
        self.regions: dict[str, str] = {}
        self.lifecycle: dict[str, list[dict[str, Any]]] = {}
        self.errors: dict[tuple[str, str, str | None], Exception] = {}
        self.refused_deletes: set[str] = set()
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.uploads: dict[str, dict[str, Any]] = {}
        self.clock = NOW

    def add_bucket(self, name: str, region: str) -> None:
        self.buckets[name] = {}
        self.regions[name] = region

    def tick(self) -> datetime:
        self.clock += timedelta(seconds=1)
        return self.clock

    def put(
        self,
        bucket: str,
        key: str,
        size: int,
        *,
        modified: datetime | None = None,
        etag: str | None = None,
        body: bytes = b"",
        **extra: Any,
    ) -> None:
        self.buckets[bucket][key] = FakeObject(
            size,
            modified or self.tick(),
            f'"{key}-{size}"' if etag is None else etag,
            body,
            **extra,
        )

    def operations(self, name: str) -> list[dict[str, Any]]:
        return [params for _, operation, params in self.calls if operation == name]

    def names(self) -> list[str]:
        return [operation for _, operation, _ in self.calls]


class _Paginator:
    def __init__(self, client: FakeS3) -> None:
        self.client = client

    def paginate(self, *, Bucket: str, Prefix: str, Delimiter: str | None = None) -> Any:
        self.client.call("ListObjectsV2", Bucket=Bucket, Prefix=Prefix, Delimiter=Delimiter)
        keys = sorted(key for key in self.client.world.buckets[Bucket] if key.startswith(Prefix))
        entries: list[dict[str, Any]] = []
        folders: list[str] = []
        for key in keys:
            rest = key.removeprefix(Prefix)
            if Delimiter and Delimiter in rest:
                folder = Prefix + rest.split(Delimiter, 1)[0] + Delimiter
                if folder not in folders:
                    folders.append(folder)
                continue
            item = self.client.world.buckets[Bucket][key]
            entries.append(
                {"Key": key, "Size": item.size, "LastModified": item.modified, "ETag": item.etag}
            )
        pages = [
            {
                "Contents": entries[offset : offset + 2],
                "CommonPrefixes": [{"Prefix": value} for value in folders[offset : offset + 2]],
            }
            for offset in range(0, max(len(entries), len(folders)), 2)
        ]
        yield from pages or [{}]


class FakeS3:
    """One Region's S3 client: the calls `cli/datasets.py` and s3transfer make."""

    def __init__(self, world: World, region: str, workers: int | None = None) -> None:
        self.world = world
        self.region = region
        self.workers = workers
        # s3transfer registers its progress handlers here.
        self.meta = SimpleNamespace(events=MagicMock(), region_name=region)

    def call(self, operation: str, **params: Any) -> None:
        """Record a call, refuse it from the wrong Region, raise an injected error."""
        bucket = params.get("Bucket")
        assert operation == "HeadBucket" or self.world.regions[bucket] == self.region, (
            f"{operation} on {bucket} sent from a client in {self.region}"
        )
        with self.world.lock:
            self.world.calls.append((self.region, operation, params))
            error = self.world.errors.get((operation, str(bucket), params.get("Key")))
        if error is not None:
            raise error

    def head_bucket(self, *, Bucket: str) -> dict[str, Any]:
        self.call("HeadBucket", Bucket=Bucket)
        if Bucket not in self.world.regions:
            raise client_error("404", message="Not Found", operation="HeadBucket", http_status=404)
        region = self.world.regions[Bucket]
        return {"ResponseMetadata": {"HTTPHeaders": {"x-amz-bucket-region": region}}}

    def get_paginator(self, name: str) -> _Paginator:
        assert name == "list_objects_v2"
        return _Paginator(self)

    def list_objects_v2(self, *, Bucket: str, Prefix: str, MaxKeys: int) -> dict[str, Any]:
        self.call("ListObjectsV2", Bucket=Bucket, Prefix=Prefix, MaxKeys=MaxKeys)
        keys = sorted(key for key in self.world.buckets[Bucket] if key.startswith(Prefix))
        return {"Contents": [{"Key": key} for key in keys[:MaxKeys]]} if keys else {"KeyCount": 0}

    def _source(self, copy_source: dict[str, str]) -> FakeObject:
        return self.world.buckets[copy_source["Bucket"]][copy_source["Key"]]

    def copy_object(
        self, *, CopySource: dict[str, str], Bucket: str, Key: str, TaggingDirective: str
    ) -> dict[str, Any]:
        # The copy carries no tags, whatever the source has.
        assert TaggingDirective == "REPLACE"
        self.call("CopyObject", CopySource=CopySource, Bucket=Bucket, Key=Key)
        source = self._source(CopySource)
        with self.world.lock:
            self.world.buckets[Bucket][Key] = FakeObject(
                source.size,
                self.world.tick(),
                f'"copy-of-{source.etag}"',
                metadata=dict(source.metadata),
                content_type=source.content_type,
                origin=f"{CopySource['Bucket']}/{CopySource['Key']}",
            )
        return {"CopyObjectResult": {"ETag": '"copied"'}}

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.call("HeadObject", Bucket=Bucket, Key=Key)
        item = self.world.buckets[Bucket][Key]
        return {
            "ContentLength": item.size,
            "ETag": item.etag,
            "ContentType": item.content_type,
            "Metadata": dict(item.metadata),
        }

    def create_multipart_upload(self, *, Bucket: str, Key: str, **extra: Any) -> dict[str, Any]:
        self.call("CreateMultipartUpload", Bucket=Bucket, Key=Key, **extra)
        with self.world.lock:
            upload_id = f"upload-{len(self.world.uploads) + 1}"
            self.world.uploads[upload_id] = {"extra": extra, "parts": {}, "origin": ""}
        return {"UploadId": upload_id}

    def upload_part_copy(self, **params: Any) -> dict[str, Any]:
        self.call("UploadPartCopy", **params)
        source = self._source(params["CopySource"])
        if params.get("CopySourceIfMatch") != source.etag:
            raise client_error("PreconditionFailed", operation="UploadPartCopy")
        first, last = params["CopySourceRange"].removeprefix("bytes=").split("-")
        with self.world.lock:
            upload = self.world.uploads[params["UploadId"]]
            upload["parts"][params["PartNumber"]] = int(last) - int(first) + 1
            upload["origin"] = f"{params['CopySource']['Bucket']}/{params['CopySource']['Key']}"
        return {"CopyPartResult": {"ETag": f'"part-{params["PartNumber"]}"'}}

    def complete_multipart_upload(self, **params: Any) -> dict[str, Any]:
        self.call("CompleteMultipartUpload", **params)
        with self.world.lock:
            upload = self.world.uploads.pop(params["UploadId"])
            self.world.buckets[params["Bucket"]][params["Key"]] = FakeObject(
                sum(upload["parts"].values()),
                self.world.tick(),
                '"multipart"',
                metadata=dict(upload["extra"].get("Metadata", {})),
                content_type=upload["extra"].get("ContentType", ""),
                origin=upload["origin"],
            )
        return {"ETag": '"multipart"'}

    def abort_multipart_upload(self, **params: Any) -> dict[str, Any]:
        self.call("AbortMultipartUpload", **params)
        return {}

    def delete_objects(self, *, Bucket: str, Delete: dict[str, Any]) -> dict[str, Any]:
        self.call("DeleteObjects", Bucket=Bucket, Delete=Delete)
        errors = []
        for entry in Delete["Objects"]:
            if entry["Key"] in self.world.refused_deletes:
                errors.append({"Key": entry["Key"], "Code": "AccessDenied", "Message": "Denied"})
            else:
                self.world.buckets[Bucket].pop(entry["Key"], None)
        return {"Errors": errors} if errors else {}

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.call("DeleteObject", Bucket=Bucket, Key=Key)
        self.world.buckets[Bucket].pop(Key, None)
        return {}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> dict[str, Any]:
        self.call("PutObject", Bucket=Bucket, Key=Key, ContentType=ContentType)
        self.world.put(Bucket, Key, len(Body), body=Body, content_type=ContentType)
        return {}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.call("GetObject", Bucket=Bucket, Key=Key)
        if Key not in self.world.buckets[Bucket]:
            raise client_error("NoSuchKey", operation="GetObject", http_status=404)
        return {"Body": io.BytesIO(self.world.buckets[Bucket][Key].body)}

    def get_bucket_lifecycle_configuration(self, *, Bucket: str) -> dict[str, Any]:
        self.call("GetBucketLifecycleConfiguration", Bucket=Bucket)
        if Bucket not in self.world.lifecycle:
            raise client_error("NoSuchLifecycleConfiguration", operation="GetLifecycle")
        return {"Rules": self.world.lifecycle[Bucket]}


class FakeStorage:
    """The two `StorageManager` calls the dataset manager makes."""

    def __init__(self, buckets: dict[str, str], regions: list[str]) -> None:
        self.buckets = buckets
        self.regions = regions

    def _configured_regional_regions(self) -> list[str]:
        return list(self.regions)

    def resolve_bucket(self, alias: str, region: str) -> dict[str, str]:
        assert alias == "regional-persistent"
        if region not in self.buckets:
            raise StorageBucketNotFoundError(
                f"Persistent bucket not found in region '{region}'. Set "
                "regional_persistent_bucket.enabled to true in cdk.json"
            )
        return {"bucket": self.buckets[region], "region": region}


def _world() -> World:
    world = World()
    world.add_bucket("source-data", WEST)
    for region, bucket in BUCKETS.items():
        world.add_bucket(bucket, region)
    world.put("source-data", "train/a.bin", 10, content_type="image/png", metadata={"k": "v"})
    world.put("source-data", "train/b.bin", 20)
    world.put("source-data", "train/sub/c.bin", 30)
    world.put("source-data", "train-old/d.bin", 40)
    return world


@pytest.fixture
def world() -> World:
    return _world()


def _manager(
    world: World,
    *,
    buckets: dict[str, str] | None = None,
    regions: list[str] | None = None,
) -> DatasetManager:
    storage = FakeStorage(BUCKETS if buckets is None else buckets, regions or [EAST, WEST])

    def factory(region: str, *, workers: int | None = None) -> FakeS3:
        return FakeS3(world, region, workers)

    return DatasetManager(
        GCOConfig(project_name="gco", default_region=EAST),
        storage=storage,  # type: ignore[arg-type]
        client_factory=factory,
    )


def _sync(world: World, *regions: str, **options: Any) -> dict[str, Any]:
    with patch.object(datasets_module, "_utc_now", return_value=NOW):
        return _manager(world).sync("imagenet", SOURCE, regions or (EAST, WEST), **options)


def _manifest(world: World, bucket: str) -> dict[str, Any]:
    document = json.loads(world.buckets[bucket][MANIFEST].body)
    assert isinstance(document, dict)
    return document


def _copy_keys(world: World, bucket: str) -> list[str]:
    prefix = "datasets/imagenet/"
    return sorted(key for key in world.buckets[bucket] if key.startswith(prefix))


def _region(result: dict[str, Any], region: str) -> dict[str, Any]:
    (record,) = [item for item in result["regions"] if item["region"] == region]
    return record


def _listed(key: str, size: int, minute: int, etag: str = '"e"') -> ListedObject:
    return ListedObject(key, size, NOW + timedelta(minutes=minute), etag)


class TestNamesAndUris:
    @pytest.mark.parametrize("name", ["a", "imagenet", "v1.2_x-y", "0data", "a" * 63])
    def test_valid_names(self, name: str) -> None:
        assert validate_name(name) == name
        assert dataset_prefix(name) == f"datasets/{name}/"

    @pytest.mark.parametrize("name", ["", "A", "Images", "-x", ".x", "_x", "a b", "a/b", "a" * 64])
    def test_invalid_names_say_what_a_name_may_hold(self, name: str) -> None:
        with pytest.raises(ValueError, match="1 to 63 lowercase letters"):
            validate_name(name)

    @pytest.mark.parametrize(
        ("uri", "expected"),
        [
            ("s3://bucket/train", ("bucket", "train/")),
            ("s3://bucket/train/", ("bucket", "train/")),
            ("s3://bucket/a/b c", ("bucket", "a/b c/")),
            ("s3://bucket", ("bucket", "")),
            ("s3://bucket/", ("bucket", "")),
        ],
    )
    def test_a_source_prefix_is_read_as_a_folder(self, uri: str, expected: tuple[str, str]) -> None:
        assert parse_s3_uri(uri) == expected

    @pytest.mark.parametrize(
        ("uri", "message"),
        [
            ("bucket/train", "is not an S3 URI"),
            ("https://bucket/train", "is not an S3 URI"),
            ("s3:///train", "names no bucket"),
        ],
    )
    def test_malformed_sources(self, uri: str, message: str) -> None:
        with pytest.raises(ValueError, match=message):
            parse_s3_uri(uri)


class TestBucketRegion:
    def test_the_header_names_the_region(self) -> None:
        client = MagicMock()
        client.head_bucket.return_value = {
            "ResponseMetadata": {"HTTPHeaders": {"x-amz-bucket-region": "eu-west-1"}}
        }
        assert bucket_region(client, "data") == "eu-west-1"
        client.head_bucket.assert_called_once_with(Bucket="data")

    def test_the_parsed_bucket_region_is_the_fallback(self) -> None:
        client = MagicMock()
        client.head_bucket.return_value = {"BucketRegion": "ap-south-1"}
        assert bucket_region(client, "data") == "ap-south-1"

    def test_an_answer_without_a_region_is_an_error(self) -> None:
        client = MagicMock()
        client.head_bucket.return_value = {"ResponseMetadata": {"HTTPHeaders": {}}}
        with pytest.raises(DatasetError, match="did not say which Region"):
            bucket_region(client, "data")

    def test_a_refusal_still_carries_the_region(self) -> None:
        error = client_error("403", message="Forbidden", operation="HeadBucket", http_status=403)
        error.response["ResponseMetadata"]["HTTPHeaders"] = {"x-amz-bucket-region": "us-west-1"}
        client = MagicMock()
        client.head_bucket.side_effect = error
        assert bucket_region(client, "data") == "us-west-1"

    def test_a_missing_bucket(self) -> None:
        client = MagicMock()
        client.head_bucket.side_effect = client_error("404", http_status=404)
        with pytest.raises(DatasetError, match="Source bucket 'data' does not exist"):
            bucket_region(client, "data")

    def test_other_errors_propagate(self) -> None:
        error = client_error("403", message="Forbidden", operation="HeadBucket")
        client = MagicMock()
        client.head_bucket.side_effect = error
        with pytest.raises(type(error)) as raised:
            bucket_region(client, "data")
        assert raised.value is error


class TestClientFactory:
    def test_a_plain_client_and_a_copy_client(self) -> None:
        with patch("cli.datasets.boto3.client") as factory:
            create_s3_client(EAST)
            create_s3_client(WEST, workers=32)
        plain, copier = factory.call_args_list
        assert plain.args == ("s3",)
        assert plain.kwargs == {"region_name": EAST}
        assert copier.kwargs["region_name"] == WEST
        assert copier.kwargs["config"].max_pool_connections == 32

    def test_clients_are_built_once_per_region_and_pool(self, world: World) -> None:
        built: list[tuple[str, int | None]] = []

        def factory(region: str, *, workers: int | None = None) -> FakeS3:
            built.append((region, workers))
            return FakeS3(world, region, workers)

        manager = DatasetManager(
            GCOConfig(),
            storage=FakeStorage(BUCKETS, [EAST]),
            client_factory=factory,  # type: ignore[arg-type]
        )
        with patch.object(datasets_module, "_utc_now", return_value=NOW):
            manager.sync("imagenet", SOURCE, [EAST], workers=3)
            manager.sync("imagenet", SOURCE, [EAST], workers=3)
        assert built == [(EAST, None), (WEST, None), (EAST, 3)]

    def test_the_default_manager_uses_the_real_factory_and_storage(self) -> None:
        config = GCOConfig(project_name="gco")
        manager = get_dataset_manager(config)
        assert manager.config is config
        assert manager._client_factory is create_s3_client
        assert isinstance(manager._storage, StorageManager)


class TestPlan:
    def test_missing_resized_and_newer_objects_are_copied(self) -> None:
        source = {
            "same": _listed("s/same", 5, 0),
            "new": _listed("s/new", 5, 0),
            "resized": _listed("s/resized", 6, 0),
            "newer": _listed("s/newer", 7, 10),
            "older": _listed("s/older", 8, 0),
        }
        existing = {
            "same": _listed("d/same", 5, 5, etag='"other"'),
            "resized": _listed("d/resized", 5, 5),
            "newer": _listed("d/newer", 7, 5),
            "older": _listed("d/older", 8, 5),
            "stale": _listed("d/stale", 9, 5),
        }
        plan = plan_sync(source, existing, delete=False)
        assert [(item.relative, item.reason) for item in plan.copies] == [
            ("new", "missing"),
            ("newer", "newer"),
            ("resized", "size"),
        ]
        # The ETags differ, and the copy of "same" is still current.
        assert (plan.skipped_objects, plan.skipped_bytes) == (2, 13)
        assert plan.deletes == ()

    def test_delete_takes_what_the_source_no_longer_has(self) -> None:
        source = {"keep": _listed("s/keep", 1, 0)}
        existing = {
            "keep": _listed("d/keep", 1, 1),
            "z-gone": _listed("d/z-gone", 2, 1),
            "a-gone": _listed("d/a-gone", 3, 1),
        }
        plan = plan_sync(source, existing, delete=True)
        assert plan.deletes == (("a-gone", 3), ("z-gone", 2))
        assert plan.copies == ()


class TestReads:
    def test_a_listing_without_last_modified_is_refused(self) -> None:
        client = MagicMock()
        client.get_paginator.return_value.paginate.return_value = [
            {"Contents": [{"Key": "x", "Size": 1}]}
        ]
        with pytest.raises(DatasetError, match="without a LastModified"):
            list(list_objects(client, "bucket", ""))

    def test_a_listing_defaults_size_and_etag(self) -> None:
        client = MagicMock()
        client.get_paginator.return_value.paginate.return_value = [
            {"Contents": [{"Key": "x", "LastModified": NOW}]}
        ]
        assert list(list_objects(client, "bucket", "")) == [ListedObject("x", 0, NOW, "")]

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            (b'{"source": "s3://a/"}', {"source": "s3://a/"}),
            (b"[1, 2]", None),
            (b"{not json", None),
        ],
    )
    def test_manifest_bodies(self, body: bytes, expected: dict[str, str] | None) -> None:
        client = MagicMock()
        client.get_object.return_value = {"Body": io.BytesIO(body)}
        assert read_manifest(client, "bucket", "key") == expected

    @pytest.mark.parametrize("body", [b"[1, 2]", b"{not json"])
    def test_a_strict_read_refuses_what_is_not_an_object(self, body: bytes) -> None:
        client = MagicMock()
        client.get_object.return_value = {"Body": io.BytesIO(body)}
        with pytest.raises(ManifestParseError, match="s3://bucket/key is not a JSON object"):
            read_manifest(client, "bucket", "key", strict=True)
        client.get_object.side_effect = client_error("NoSuchKey")
        assert read_manifest(client, "bucket", "key", strict=True) is None

    def test_a_missing_manifest_is_none_and_other_errors_propagate(self) -> None:
        client = MagicMock()
        client.get_object.side_effect = client_error("NoSuchKey")
        assert read_manifest(client, "bucket", "key") is None
        client.get_object.side_effect = client_error("AccessDenied")
        with pytest.raises(Exception, match="AccessDenied"):
            read_manifest(client, "bucket", "key")


class TestExpirationWarning:
    @pytest.mark.parametrize(
        ("rules", "expected"),
        [
            ([{"Status": "Enabled", "Expiration": {"Days": 14}}], "14 days after they are written"),
            (
                [{"Status": "Enabled", "Expiration": {"Date": datetime(2027, 1, 31, tzinfo=UTC)}}],
                "on 2027-01-31",
            ),
            (
                [
                    {"Status": "Disabled", "Expiration": {"Days": 3}},
                    {"Status": "Enabled", "Expiration": {"ExpiredObjectDeleteMarker": True}},
                    {"Status": "Enabled", "NoncurrentVersionExpiration": {"NoncurrentDays": 30}},
                    {"Status": "Enabled", "Expiration": {"Days": 7}},
                ],
                "7 days after they are written",
            ),
            ([{"Status": "Enabled", "AbortIncompleteMultipartUpload": {}}], None),
            ([], None),
        ],
    )
    def test_rules(self, rules: list[dict[str, Any]], expected: str | None) -> None:
        client = MagicMock()
        client.get_bucket_lifecycle_configuration.return_value = {"Rules": rules}
        warning = expiration_warning(client, "bucket", EAST)
        if expected is None:
            assert warning is None
        else:
            assert warning is not None
            assert f"The persistent bucket in {EAST} expires objects {expected}" in warning
            assert "REGIONAL_PERSISTENT_BUCKET.md#datasets" in warning

    def test_an_unreadable_configuration_is_silent(self) -> None:
        client = MagicMock()
        client.get_bucket_lifecycle_configuration.side_effect = client_error("AccessDenied")
        assert expiration_warning(client, "bucket", EAST) is None


class TestFirstSync:
    def test_every_region_gets_a_server_side_copy_and_a_manifest(self, world: World) -> None:
        result = _sync(world)

        assert result["source"] == "s3://source-data/train/"
        assert result["source_region"] == WEST
        assert (result["source_objects"], result["source_bytes"]) == (3, 60)
        assert result["failed_regions"] == []
        for region, bucket in BUCKETS.items():
            record = _region(result, region)
            assert record["ok"] is True
            assert record["manifest_written"] is True
            assert record["copied"] == {"objects": 3, "bytes": 60}
            assert record["s3_uri"] == f"s3://{bucket}/datasets/imagenet/"
            # The copies come from the source bucket itself, never from this machine.
            copies = {key: world.buckets[bucket][key].origin for key in _copy_keys(world, bucket)}
            assert copies == {
                "datasets/imagenet/a.bin": "source-data/train/a.bin",
                "datasets/imagenet/b.bin": "source-data/train/b.bin",
                "datasets/imagenet/sub/c.bin": "source-data/train/sub/c.bin",
                MANIFEST: "",
            }
            assert _manifest(world, bucket) == {
                "source": "s3://source-data/train/",
                "source_region": WEST,
                "object_count": 3,
                "total_bytes": 60,
                "synced_at": "2026-12-04T03:00:00Z",
                "gco_version": __version__,
            }
        # train-old/ is beside the source folder, not in it.
        assert "datasets/imagenet/d.bin" not in world.buckets["persistent-east"]

    def test_small_copies_skip_head_object_and_keep_metadata(self, world: World) -> None:
        _sync(world, EAST)
        assert world.operations("HeadObject") == []
        copied = world.buckets["persistent-east"]["datasets/imagenet/a.bin"]
        assert (copied.content_type, copied.metadata) == ("image/png", {"k": "v"})
        (put,) = world.operations("PutObject")
        assert put == {
            "Bucket": "persistent-east",
            "Key": MANIFEST,
            "ContentType": "application/json",
        }
        # Nothing chooses the encryption: the bucket's default key applies.
        assert all(
            "ServerSideEncryption" not in params and "SSEKMSKeyId" not in params
            for _, _, params in world.calls
        )

    def test_a_large_object_is_copied_in_parts(self, world: World) -> None:
        size = 2 * COPY_PART_BYTES + 5
        world.put(
            "source-data",
            "train/big.tar",
            size,
            etag='"big"',
            content_type="application/x-tar",
            metadata={"shard": "1"},
        )
        result = _sync(world, EAST)

        assert _region(result, EAST)["copied"] == {"objects": 4, "bytes": 60 + size}
        # The source client, in the source Region, answers the one HeadObject.
        assert [
            (region, params["Key"]) for region, name, params in world.calls if name == "HeadObject"
        ] == [(WEST, "train/big.tar")]
        (created,) = world.operations("CreateMultipartUpload")
        assert created["ContentType"] == "application/x-tar"
        assert created["Metadata"] == {"shard": "1"}
        parts = world.operations("UploadPartCopy")
        assert sorted(part["PartNumber"] for part in parts) == [1, 2, 3]
        assert {part["CopySourceIfMatch"] for part in parts} == {'"big"'}
        copied = world.buckets["persistent-east"]["datasets/imagenet/big.tar"]
        assert (copied.size, copied.origin) == (size, "source-data/train/big.tar")
        assert copied.metadata == {"shard": "1"}

    def test_an_object_listed_without_an_etag_is_sized_by_head_object(self, world: World) -> None:
        world.put("source-data", "train/plain.bin", 4, etag="")
        result = _sync(world, EAST)
        assert _region(result, EAST)["copied"]["objects"] == 4
        assert [params["Key"] for params in world.operations("HeadObject")] == ["train/plain.bin"]

    def test_many_copies_on_one_worker(self, world: World) -> None:
        for index in range(9):
            world.put("source-data", f"train/many/{index}.bin", 1)
        result = _sync(world, EAST, workers=1)
        assert _region(result, EAST)["copied"] == {"objects": 12, "bytes": 69}

    def test_the_source_manifest_and_folder_marker_are_not_copied(self, world: World) -> None:
        world.put("source-data", "train/", 0)
        world.put("source-data", "train/.gco-dataset.json", 9, body=b"{}")
        world.put("source-data", "train/sub/.gco-dataset.json", 2)
        result = _sync(world, EAST)
        assert result["source_objects"] == 4
        assert "datasets/imagenet/" not in world.buckets["persistent-east"]
        assert world.buckets["persistent-east"]["datasets/imagenet/sub/.gco-dataset.json"].size == 2
        assert _manifest(world, "persistent-east")["object_count"] == 4

    def test_regions_are_synced_once_each_in_order(self, world: World) -> None:
        result = _sync(world, WEST, EAST, WEST)
        assert [record["region"] for record in result["regions"]] == [WEST, EAST]


class TestResync:
    def test_a_current_copy_is_skipped_and_its_manifest_rewritten(self, world: World) -> None:
        _sync(world, EAST)
        world.calls.clear()
        later = NOW + timedelta(hours=1)
        with patch.object(datasets_module, "_utc_now", return_value=later):
            result = _manager(world).sync("imagenet", SOURCE, [EAST])
        record = _region(result, EAST)
        assert record["copied"] == {"objects": 0, "bytes": 0}
        assert record["skipped"] == {"objects": 3, "bytes": 60}
        assert "CopyObject" not in world.names()
        # Nothing changed, so the manifest was never taken away.
        assert "DeleteObject" not in world.names()
        assert _manifest(world, "persistent-east")["synced_at"] == "2026-12-04T04:00:00Z"

    def test_changes_take_the_manifest_away_first_and_put_it_back_last(self, world: World) -> None:
        _sync(world, EAST)
        world.put("source-data", "train/b.bin", 21)
        world.put("source-data", "train/sub/c.bin", 30)
        world.put("source-data", "train/new.bin", 5)
        del world.buckets["source-data"]["train/a.bin"]
        world.calls.clear()
        result = _sync(world, EAST, delete=True)

        record = _region(result, EAST)
        assert record["copied"] == {"objects": 3, "bytes": 56}
        assert record["deleted"] == {"objects": 1, "bytes": 10}
        names = world.names()
        assert names.index("DeleteObject") < names.index("CopyObject")
        assert names[-1] == "PutObject"
        assert world.operations("DeleteObject") == [{"Bucket": "persistent-east", "Key": MANIFEST}]
        (batch,) = world.operations("DeleteObjects")
        assert batch["Delete"] == {"Objects": [{"Key": "datasets/imagenet/a.bin"}], "Quiet": True}
        assert _copy_keys(world, "persistent-east") == [
            "datasets/imagenet/.gco-dataset.json",
            "datasets/imagenet/b.bin",
            "datasets/imagenet/new.bin",
            "datasets/imagenet/sub/c.bin",
        ]
        assert _manifest(world, "persistent-east")["object_count"] == 3

    def test_without_delete_objects_the_source_dropped_stay(self, world: World) -> None:
        _sync(world, EAST)
        del world.buckets["source-data"]["train/a.bin"]
        result = _sync(world, EAST)
        assert _region(result, EAST)["deleted"] == {"objects": 0, "bytes": 0}
        assert "datasets/imagenet/a.bin" in world.buckets["persistent-east"]
        assert "DeleteObjects" not in world.names()
        assert _manifest(world, "persistent-east")["object_count"] == 2

    def test_deletes_go_in_batches(self, world: World) -> None:
        for index in range(5):
            world.put("persistent-east", f"datasets/imagenet/old/{index}", 1)
        with patch.object(datasets_module, "_DELETE_BATCH", 2):
            result = _sync(world, EAST, delete=True)
        assert _region(result, EAST)["deleted"] == {"objects": 5, "bytes": 5}
        assert [len(batch["Delete"]["Objects"]) for batch in world.operations("DeleteObjects")] == [
            2,
            2,
            1,
        ]


class TestDryRun:
    def test_a_dry_run_writes_nothing_and_lists_the_plan(self, world: World) -> None:
        world.put(
            "persistent-east", "datasets/imagenet/a.bin", 10, modified=NOW - timedelta(days=1)
        )
        world.put("persistent-east", "datasets/imagenet/stale.bin", 7)
        world.put("persistent-east", MANIFEST, 2, body=b"{}")
        world.lifecycle["persistent-east"] = [{"Status": "Enabled", "Expiration": {"Days": 14}}]
        result = _sync(world, EAST, dry_run=True, delete=True)

        record = _region(result, EAST)
        assert result["dry_run"] is True
        assert record["planned_copies"] == [
            {"key": "a.bin", "bytes": 10, "reason": "newer"},
            {"key": "b.bin", "bytes": 20, "reason": "missing"},
            {"key": "sub/c.bin", "bytes": 30, "reason": "missing"},
        ]
        assert record["planned_deletes"] == [{"key": "stale.bin", "bytes": 7}]
        assert record["copied"] == {"objects": 3, "bytes": 60}
        assert record["deleted"] == {"objects": 1, "bytes": 7}
        assert record["manifest_written"] is False
        assert "14 days after they are written" in record["expiration_warning"]
        writes = {"CopyObject", "PutObject", "DeleteObject", "DeleteObjects"}
        assert not writes & set(world.names())


class TestFailures:
    def test_a_failed_copy_keeps_that_region_without_a_manifest(self, world: World) -> None:
        _sync(world)
        world.put("source-data", "train/b.bin", 22)
        world.put("source-data", "train/sub/c.bin", 33)
        world.errors[("CopyObject", "persistent-west", "datasets/imagenet/b.bin")] = client_error(
            "AccessDenied", message="Access Denied", operation="CopyObject"
        )
        result = _sync(world)

        assert result["failed_regions"] == [WEST]
        east, west = _region(result, EAST), _region(result, WEST)
        assert east["ok"] is True
        assert MANIFEST in world.buckets["persistent-east"]
        assert west["ok"] is False
        assert west["manifest_written"] is False
        assert west["copied"] == {"objects": 1, "bytes": 33}
        assert west["failed"] == {"objects": 1, "bytes": 22}
        (failure,) = west["failures"]
        assert failure["key"] == "b.bin"
        assert failure["action"] == "copy"
        assert "AccessDenied" in failure["error"]
        # The old manifest went first, so the half-updated copy reads as incomplete.
        assert MANIFEST not in world.buckets["persistent-west"]

    def test_a_manifest_that_cannot_be_removed_stops_the_region(self, world: World) -> None:
        _sync(world, EAST)
        world.put("source-data", "train/b.bin", 22)
        world.errors[("DeleteObject", "persistent-east", MANIFEST)] = client_error("AccessDenied")
        world.calls.clear()
        result = _sync(world, EAST)

        record = _region(result, EAST)
        assert record["ok"] is False
        assert record["failed"] == {"objects": 0, "bytes": 0}
        assert record["failures"][0]["action"] == "manifest"
        assert "CopyObject" not in world.names()

    def test_a_failed_manifest_write(self, world: World) -> None:
        world.errors[("PutObject", "persistent-east", MANIFEST)] = client_error("KMS.Disabled")
        result = _sync(world, EAST)
        record = _region(result, EAST)
        assert record["ok"] is False
        assert record["manifest_written"] is False
        assert record["copied"]["objects"] == 3
        assert [item["action"] for item in record["failures"]] == ["manifest"]

    def test_refused_and_failed_deletes(self, world: World) -> None:
        for index in range(4):
            world.put("persistent-east", f"datasets/imagenet/old/{index}", 1)
        world.refused_deletes.add("datasets/imagenet/old/0")
        error = client_error("SlowDown", operation="DeleteObjects")
        calls = 0
        real = FakeS3.delete_objects

        def flaky(self: FakeS3, **params: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise error
            return real(self, **params)

        with (
            patch.object(datasets_module, "_DELETE_BATCH", 2),
            patch.object(FakeS3, "delete_objects", flaky),
        ):
            result = _sync(world, EAST, delete=True)
        record = _region(result, EAST)
        assert record["deleted"] == {"objects": 1, "bytes": 1}
        assert sorted((item["key"], item["error"]) for item in record["failures"]) == [
            ("old/0", "AccessDenied: Denied"),
            ("old/2", str(error)),
            ("old/3", str(error)),
        ]
        assert record["failed"] == {"objects": 3, "bytes": 3}
        assert MANIFEST not in world.buckets["persistent-east"]

    def test_a_region_that_fails_outright_does_not_stop_the_next(self, world: World) -> None:
        world.errors[("ListObjectsV2", "persistent-east", None)] = client_error("AccessDenied")
        result = _sync(world)
        east = _region(result, EAST)
        assert east["ok"] is False
        assert "AccessDenied" in east["error"]
        assert east["copied"] == {"objects": 0, "bytes": 0}
        assert _region(result, WEST)["ok"] is True
        assert result["failed_regions"] == [EAST]


class TestRefusals:
    def test_every_region_needs_a_persistent_bucket_before_anything_runs(
        self, world: World
    ) -> None:
        manager = _manager(world, buckets={EAST: "persistent-east"})
        with pytest.raises(StorageBucketNotFoundError, match=f"region '{WEST}'"):
            manager.sync("imagenet", SOURCE, [EAST, WEST])
        assert world.calls == []

    def test_the_missing_bucket_error_says_how_to_turn_it_on(self) -> None:
        config = GCOConfig(project_name="gco", default_region=EAST)
        manager = DatasetManager(config, client_factory=MagicMock())
        with (
            patch("gco.services.aws_ssm.get_ssm_parameter_optional", return_value=None),
            pytest.raises(StorageBucketNotFoundError) as raised,
        ):
            manager.uri("imagenet", EAST)
        message = str(raised.value)
        assert "regional_persistent_bucket.enabled" in message
        assert "gco stacks deploy-all -y" in message
        assert "docs/REGIONAL_PERSISTENT_BUCKET.md" in message

    @pytest.mark.parametrize(
        "source",
        [
            "s3://persistent-east/datasets/imagenet",
            "s3://persistent-east/datasets/imagenet/sub/",
            "s3://persistent-east/datasets/",
            "s3://persistent-east",
        ],
    )
    def test_a_source_that_overlaps_the_copy(self, world: World, source: str) -> None:
        with pytest.raises(DatasetError, match=f"overlaps datasets/imagenet/.*{EAST}"):
            _manager(world).sync("imagenet", source, [WEST, EAST])
        assert world.calls == []

    def test_another_dataset_in_the_same_bucket_is_a_valid_source(self, world: World) -> None:
        world.put("persistent-east", "datasets/imagenet-v1/x.bin", 3)
        world.put("persistent-east", "datasets/imagenet-v1/.gco-dataset.json", 2, body=b"{}")
        with patch.object(datasets_module, "_utc_now", return_value=NOW):
            result = _manager(world).sync(
                "imagenet", "s3://persistent-east/datasets/imagenet-v1", [EAST]
            )
        assert result["source_region"] == EAST
        assert _region(result, EAST)["copied"] == {"objects": 1, "bytes": 3}

    def test_an_empty_source(self, world: World) -> None:
        with pytest.raises(DatasetError, match="s3://source-data/nothing/ holds no objects"):
            _manager(world).sync("imagenet", "s3://source-data/nothing", [EAST])

    def test_a_source_bucket_that_does_not_exist(self, world: World) -> None:
        with pytest.raises(DatasetError, match="'missing' does not exist"):
            _manager(world).sync("imagenet", "s3://missing/x", [EAST])

    @pytest.mark.parametrize(
        ("arguments", "message"),
        [
            ({"name": "Bad Name"}, "not a dataset name"),
            ({"source_uri": "/local/path"}, "not an S3 URI"),
            ({"regions": []}, "at least one Region"),
            ({"workers": 0}, "workers must be 1 to 64"),
            ({"workers": 65}, "workers must be 1 to 64"),
        ],
    )
    def test_invalid_arguments(self, world: World, arguments: dict[str, Any], message: str) -> None:
        call: dict[str, Any] = {"name": "imagenet", "source_uri": SOURCE, "regions": [EAST]}
        call.update(arguments)
        with pytest.raises(ValueError, match=message):
            _manager(world).sync(**call)
        assert world.calls == []


def _incomplete(world: World, bucket: str, name: str) -> None:
    world.put(bucket, f"datasets/{name}/part-0", 5)


class TestListAndStatus:
    def test_list_reads_each_regions_datasets(self, world: World) -> None:
        _sync(world)
        _incomplete(world, "persistent-west", "coco")
        for name in ("a-set", "b-set", "c-set"):
            world.put("persistent-west", f"datasets/{name}/.gco-dataset.json", 1, body=b"[]")
        world.put("persistent-west", "datasets/loose-object", 1)
        # A key with an empty folder name is no dataset.
        world.put("persistent-west", "datasets//stray", 1)
        rows, missing = _manager(world).list_datasets()

        assert missing == {}
        assert [(row["region"], row["name"], row["state"]) for row in rows] == [
            (EAST, "imagenet", "complete"),
            (WEST, "a-set", "incomplete"),
            (WEST, "b-set", "incomplete"),
            (WEST, "c-set", "incomplete"),
            (WEST, "coco", "incomplete"),
            (WEST, "imagenet", "complete"),
        ]
        assert rows[0] == {
            "region": EAST,
            "name": "imagenet",
            "state": "complete",
            "objects": 3,
            "bytes": 60,
            "synced_at": "2026-12-04T03:00:00Z",
            "source": "s3://source-data/train/",
            "s3_uri": "s3://persistent-east/datasets/imagenet/",
        }
        assert rows[1]["objects"] is None
        assert rows[1]["source"] is None

    def test_list_names_the_regions_without_a_bucket(self, world: World) -> None:
        rows, missing = _manager(world, buckets={WEST: "persistent-west"}).list_datasets()
        assert rows == []
        assert list(missing) == [EAST]
        assert "regional_persistent_bucket.enabled" in missing[EAST]

    def test_list_one_region(self, world: World) -> None:
        _sync(world)
        rows, missing = _manager(world).list_datasets(WEST)
        assert [(row["region"], row["name"]) for row in rows] == [(WEST, "imagenet")]
        assert missing == {}
        with pytest.raises(StorageBucketNotFoundError):
            _manager(world, buckets={WEST: "persistent-west"}).list_datasets(EAST)

    def test_manifest_values_of_the_wrong_type_are_left_out(self, world: World) -> None:
        document = {"object_count": "3", "total_bytes": True, "synced_at": 5, "source": None}
        world.put("persistent-east", MANIFEST, 1, body=json.dumps(document).encode())
        rows, _ = _manager(world, regions=[EAST]).list_datasets()
        assert rows[0]["state"] == "complete"
        assert [rows[0][key] for key in ("objects", "bytes", "synced_at", "source")] == [None] * 4

    def test_status_of_matching_copies(self, world: World) -> None:
        _sync(world)
        result = _manager(world, regions=[EAST, WEST, "eu-west-1"]).status("imagenet")
        assert [(row["region"], row["state"]) for row in result["regions"]] == [
            (EAST, "complete"),
            (WEST, "complete"),
        ]
        assert list(result["regions_without_bucket"]) == ["eu-west-1"]
        assert result["notes"] == []

    def test_status_says_how_the_copies_disagree(self, world: World) -> None:
        _sync(world, EAST)
        world.put("source-data", "other/x.bin", 1)
        with patch.object(datasets_module, "_utc_now", return_value=NOW):
            _manager(world).sync("imagenet", "s3://source-data/other", [WEST])
        _incomplete(world, BUCKETS[EAST], "imagenet")
        world.add_bucket("persistent-eu", "eu-west-1")
        world.add_bucket("persistent-ap", "ap-south-1")
        _incomplete(world, "persistent-ap", "imagenet")
        buckets = {**BUCKETS, "eu-west-1": "persistent-eu", "ap-south-1": "persistent-ap"}
        result = _manager(world, buckets=buckets, regions=list(buckets)).status("imagenet")

        assert [(row["region"], row["state"]) for row in result["regions"]] == [
            (EAST, "complete"),
            (WEST, "complete"),
            ("eu-west-1", "absent"),
            ("ap-south-1", "incomplete"),
        ]
        sources, counts, incomplete = result["notes"]
        assert sources == (
            "The copies come from different sources: "
            f"{EAST} from s3://source-data/train/; {WEST} from s3://source-data/other/"
        )
        assert counts == (
            "The copies differ in object count or size: "
            f"{EAST} 3 objects, 60 bytes; {WEST} 1 objects, 1 bytes"
        )
        assert incomplete.startswith("No manifest in ap-south-1: the last sync there failed")

    def test_status_when_no_region_has_a_copy(self, world: World) -> None:
        result = _manager(world).status("imagenet")
        assert [row["state"] for row in result["regions"]] == ["absent", "absent"]
        assert result["notes"] == ["No Region has a copy of dataset 'imagenet'"]


class TestUriAndLocations:
    def test_uri(self, world: World) -> None:
        assert _manager(world).uri("imagenet", WEST) == "s3://persistent-west/datasets/imagenet/"

    def test_locations_are_the_complete_copies(self, world: World) -> None:
        _sync(world, EAST)
        _incomplete(world, "persistent-west", "imagenet")
        world.add_bucket("persistent-eu", "eu-west-1")
        world.errors[("GetObject", "persistent-eu", MANIFEST)] = client_error("AccessDenied")
        manager = _manager(world, buckets={**BUCKETS, "eu-west-1": "persistent-eu"})
        assert manager.locations("imagenet", [EAST, WEST, "eu-west-1", "ap-south-1"]) == {
            EAST: "s3://persistent-east/datasets/imagenet/"
        }

    def test_dataset_locations_defaults_to_the_configured_regions(self, world: World) -> None:
        _sync(world, WEST)

        def factory(region: str, *, workers: int | None = None) -> FakeS3:
            return FakeS3(world, region, workers)

        with patch.object(
            datasets_module, "StorageManager", return_value=FakeStorage(BUCKETS, [EAST, WEST])
        ):
            found = dataset_locations("imagenet", config=GCOConfig(), client_factory=factory)
        assert found == {WEST: "s3://persistent-west/datasets/imagenet/"}


class TestDelete:
    def test_the_manifest_goes_first_then_every_object(self, world: World) -> None:
        _sync(world, EAST)
        world.put("persistent-east", "datasets/imagenet/", 0)
        world.put("persistent-east", "datasets/imagenet-v2/x", 1)
        manager = _manager(world)
        plan = manager.plan_delete("imagenet", EAST)
        assert (plan.object_count, plan.total_bytes) == (
            5,
            60 + world.buckets[BUCKETS[EAST]][MANIFEST].size,
        )
        assert [key for key, _ in plan.manifest] == [".gco-dataset.json"]
        world.calls.clear()
        result = manager.delete(plan)

        first, second = world.operations("DeleteObjects")
        assert first["Delete"]["Objects"] == [{"Key": MANIFEST}]
        assert [entry["Key"] for entry in second["Delete"]["Objects"]] == [
            "datasets/imagenet/",
            "datasets/imagenet/a.bin",
            "datasets/imagenet/b.bin",
            "datasets/imagenet/sub/c.bin",
        ]
        assert result["objects_deleted"] == 5
        assert result["failures"] == []
        assert result["s3_uri"] == "s3://persistent-east/datasets/imagenet/"
        assert _copy_keys(world, "persistent-east") == []
        assert "datasets/imagenet-v2/x" in world.buckets["persistent-east"]

    def test_a_manifest_that_cannot_be_deleted_keeps_the_rest(self, world: World) -> None:
        _sync(world, EAST)
        world.refused_deletes.add(MANIFEST)
        manager = _manager(world)
        result = manager.delete(manager.plan_delete("imagenet", EAST))
        assert result["objects_deleted"] == 0
        assert [item["key"] for item in result["failures"]] == [".gco-dataset.json"]
        assert len(_copy_keys(world, "persistent-east")) == 4

    def test_nothing_to_delete(self, world: World) -> None:
        plan = _manager(world).plan_delete("imagenet", EAST)
        assert (plan.object_count, plan.total_bytes) == (0, 0)


class _AnsweredS3:
    """A real boto3 S3 client whose requests are answered here, and recorded.

    botocore still builds every request, so the test sees what S3 would get:
    the URL-decoded keys of a listing, the quoted ``x-amz-copy-source`` header
    and the part ranges of a multipart copy.
    """

    SMALL = "train/a b+c%✓.bin"
    BIG = "train/big.tar"
    BIG_SIZE = COPY_PART_BYTES + 1

    def __init__(self, region: str, calls: list[tuple[str, str, dict[str, Any]]]) -> None:
        self.region = region
        self.calls = calls
        self.client = boto3.client(
            "s3",
            region_name=region,
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        self.client.meta.events.register("before-call.s3", self._answer)

    def _answer(
        self, model: Any, params: dict[str, Any], **_kwargs: Any
    ) -> tuple[AWSResponse, dict[str, Any]]:
        self.calls.append((self.region, model.name, params))
        status, parsed = 200, self._parsed(model.name)
        if "Error" in parsed:
            status = 404
        parsed["ResponseMetadata"] = {
            "HTTPStatusCode": status,
            "HTTPHeaders": {"x-amz-bucket-region": WEST},
        }
        return AWSResponse("https://s3.example.com", status, {}, None), parsed

    def _parsed(self, operation: str) -> dict[str, Any]:
        if operation == "ListObjectsV2" and self.region == WEST:
            # S3 URL-encodes the keys of a listing botocore asks for that way.
            return {
                "EncodingType": "url",
                "IsTruncated": False,
                "Contents": [
                    {
                        "Key": quote_plus(key, safe="/"),
                        "Size": size,
                        "LastModified": NOW,
                        "ETag": etag,
                    }
                    for key, size, etag in [
                        (self.SMALL, 10, '"small"'),
                        (self.BIG, self.BIG_SIZE, '"big"'),
                    ]
                ],
            }
        answers: dict[str, dict[str, Any]] = {
            "HeadBucket": {},
            "ListObjectsV2": {"IsTruncated": False},
            "GetBucketLifecycleConfiguration": {
                "Error": {"Code": "NoSuchLifecycleConfiguration", "Message": "none"}
            },
            "CopyObject": {"CopyObjectResult": {"ETag": '"copied"'}},
            "HeadObject": {
                "ContentLength": self.BIG_SIZE,
                "ETag": '"big"',
                "ContentType": "application/x-tar",
            },
            "CreateMultipartUpload": {"UploadId": "upload-1"},
            "UploadPartCopy": {"CopyPartResult": {"ETag": '"part"'}},
            "CompleteMultipartUpload": {"ETag": '"done"'},
            "PutObject": {"ETag": '"manifest"'},
        }
        return dict(answers[operation])


def test_real_clients_send_server_side_copies_with_quoted_keys() -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def factory(region: str, *, workers: int | None = None) -> Any:
        return _AnsweredS3(region, calls).client

    manager = DatasetManager(
        GCOConfig(),
        storage=FakeStorage(BUCKETS, [EAST]),
        client_factory=factory,  # type: ignore[arg-type]
    )
    with patch.object(datasets_module, "_utc_now", return_value=NOW):
        result = manager.sync("imagenet", SOURCE, [EAST])

    record = _region(result, EAST)
    assert record["ok"] is True
    assert record["copied"] == {"objects": 2, "bytes": 10 + _AnsweredS3.BIG_SIZE}
    by_operation: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for region, operation, params in calls:
        by_operation.setdefault(operation, []).append((region, params))
    # Only the large object needs a HeadObject, and the source Region answers it.
    assert [region for region, _ in by_operation["HeadObject"]] == [WEST]
    ((copy_region, copy),) = by_operation["CopyObject"]
    assert copy_region == EAST
    assert copy["headers"]["x-amz-tagging-directive"] == "REPLACE"
    assert copy["headers"]["x-amz-copy-source"] == quote(
        f"source-data/{_AnsweredS3.SMALL}", safe="/"
    )
    ranges = sorted(
        params["headers"]["x-amz-copy-source-range"] for _, params in by_operation["UploadPartCopy"]
    )
    assert ranges == [
        f"bytes=0-{COPY_PART_BYTES - 1}",
        f"bytes={COPY_PART_BYTES}-{COPY_PART_BYTES}",
    ]
    assert {
        params["headers"]["x-amz-copy-source-if-match"]
        for _, params in by_operation["UploadPartCopy"]
    } == {'"big"'}
    ((_, put),) = by_operation["PutObject"]
    # botocore hands the body on as a buffer it can rewind for a retry.
    manifest = json.loads(put["body"].getvalue())
    assert manifest["object_count"] == 2
    assert "x-amz-server-side-encryption" not in put["headers"]
