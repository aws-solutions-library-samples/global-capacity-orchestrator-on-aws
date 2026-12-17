"""Each bucket descriptor's `reserved_prefixes` (`cli/storage.py`, reported by
`gco storage s3-inventory` and the MCP `s3_inventory` tool) is exactly where the
platform writes in that bucket: every key a writer produces lies under one of the
bucket's reserved prefixes, and every reserved prefix holds some writer's keys.
The keys come from the writers themselves: the CLI's model, populate-kv and
vector-corpus uploads and its dataset copies, the Slurm
accounting backup CronJob, the HyperPod lifecycle script, the cost monitor's
report keys and the Athena results prefix, the MLflow artifact root the regional
stack renders, and the server access logs prefix each stack gives a bucket (read
from the stack sources, no synth). A writer that moves to another prefix fails
here until its descriptor follows.
"""

from __future__ import annotations

import ast
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from cli.models import ModelManager, RegionalBucketManager
from cli.storage import BUCKET_DESCRIPTORS, BucketDescriptor
from cli.vector_store import VectorStoreClient

REPO_ROOT = Path(__file__).resolve().parents[1]
STACKS_DIR = REPO_ROOT / "gco" / "stacks"
MANIFESTS_DIR = REPO_ROOT / "lambda" / "kubectl-applier-simple" / "manifests"

#: A key S3 server access logging writes after the configured prefix
#: (``<prefix>YYYY-mm-DD-HH-MM-SS-<unique string>``).
_LOG_OBJECT_NAME = "2026-12-04-03-00-00-0123456789ABCDEF"

_PRIMARIES = [item for item in BUCKET_DESCRIPTORS if item.role == "primary"]


def _upload_key(s3: MagicMock) -> str:
    """The object key of the one ``upload_file(path, bucket, key)`` call."""
    (call,) = s3.upload_file.call_args_list
    return str(call.args[2])


def _model_upload_key(weights: Path) -> str:
    """``gco models upload`` (and the MCP ``models_upload`` tool)."""
    manager = ModelManager(config=MagicMock())
    manager._bucket_name = "model-weights"
    s3 = MagicMock()
    with patch.object(manager, "_get_s3_client", return_value=s3):
        manager.upload(str(weights), "llama3")
    return _upload_key(s3)


def _populate_kv_key(blocks: Path) -> str:
    """``gco inference populate-kv`` (and the MCP ``populate_kv_cache`` tool)."""
    manager = RegionalBucketManager(config=MagicMock())
    s3 = MagicMock()
    with (
        patch.object(manager, "_get_bucket_name", return_value="regional-shared"),
        patch.object(manager, "_get_s3_client", return_value=s3),
    ):
        manager.populate_kv_cache(str(blocks), "us-east-1", "llama")
    return _upload_key(s3)


def _vector_corpus_key(document: Path) -> str:
    """``gco vector ingest``: the corpus the vector-store ingest Lambda reads.

    The client uploads under the prefix the global stack publishes, which is
    the shipped cdk.json's ``vector_store.corpus_prefix``.
    """
    cdk_json = json.loads((REPO_ROOT / "cdk.json").read_text(encoding="utf-8"))
    published = {
        "/gco/vector-store-table-name": "gco-vector-store",
        "/gco/vector-store-corpus-prefix": cdk_json["context"]["vector_store"]["corpus_prefix"],
    }
    client = VectorStoreClient(bucket_name="cluster-shared")
    client._s3_client = MagicMock()
    with patch(
        "gco.services.aws_ssm.get_ssm_parameter",
        side_effect=lambda name, *, region=None: published[name],
    ):
        (key,) = client.ingest([document])["uploaded"]
    return str(key)


def _dataset_keys() -> list[str]:
    """``gco datasets sync``: an object it copies and the manifest it writes after it."""
    from cli.datasets import DatasetManager

    listed = {
        "Key": "train/shard-0.tar",
        "Size": 1,
        "LastModified": datetime(2026, 12, 4, tzinfo=UTC),
        "ETag": '"e"',
    }
    client = MagicMock()
    client.head_bucket.return_value = {"BucketRegion": "us-east-1"}
    client.get_paginator.return_value.paginate.side_effect = lambda **kwargs: (
        [{"Contents": [listed]}] if kwargs["Bucket"] == "source" else [{}]
    )
    storage = MagicMock()
    storage.resolve_bucket.return_value = {"bucket": "persistent", "region": "us-east-1"}
    manager = DatasetManager(
        MagicMock(), storage=storage, client_factory=lambda region, workers=None: client
    )
    with patch("cli.datasets.create_transfer_manager") as transfer:
        manager.sync("imagenet", "s3://source/train", ["us-east-1"])
    copier = transfer.return_value.__enter__.return_value
    copied = [call.kwargs["key"] for call in copier.copy.call_args_list]
    (manifest,) = [call.kwargs["Key"] for call in client.put_object.call_args_list]
    return [*copied, manifest]


def _slurm_backup_key() -> str:
    """The key the accounting backup CronJob's upload container writes."""
    script = (MANIFESTS_DIR / "post-helm-slurm-accounting-backup.yaml").read_text(encoding="utf-8")
    (template,) = re.findall(r'^\s*key="([^"]+)"$', script, re.MULTILINE)
    return template.replace("${SLURM_CLUSTER_NAME}", "gco-slurm").replace(
        "${stamp}", "20261204T030000Z"
    )


def _hyperpod_lifecycle_key() -> str:
    """The object the HyperPod cluster's custom resource puts (and HyperPod copies)."""
    from gco.stacks.hyperpod_cluster import LIFECYCLE_PREFIX, LIFECYCLE_SCRIPT_NAME

    return f"{LIFECYCLE_PREFIX}/{LIFECYCLE_SCRIPT_NAME}"


def _mlflow_artifact_key() -> str:
    """A key under the artifact root the regional stack gives each MLflow server."""
    from gco.stacks.regional.helm_values import HelmValuesMixin

    stack = SimpleNamespace(
        cluster_shared_identity=SimpleNamespace(name="cluster-shared"),
        deployment_region="us-east-1",
        node=SimpleNamespace(try_get_context=lambda key: None),
        manifest_processor_image=SimpleNamespace(image_uri="registry.example/manifest-processor"),
        mlflow_role=SimpleNamespace(role_arn="mlflow-artifact-role"),
        config=SimpleNamespace(
            get_cluster_observability_config=lambda: {"mlflow": {"persistence_size": "10Gi"}}
        ),
    )
    values = HelmValuesMixin._mlflow_chart_values(stack)
    destination = values["values"]["mlflow"]["artifactsDestination"]
    return f"{destination.removeprefix('s3://cluster-shared/')}/1/run/artifacts/model.pkl"


def _cost_report_keys() -> list[str]:
    """The cost monitor's scheduled and ad-hoc reports, and an Athena result."""
    from gco.services.cost_monitor import adhoc_report_key, scheduled_report_key
    from gco.stacks.constants import COST_ATHENA_RESULTS_PREFIX

    start = datetime(2026, 12, 4, 9, tzinfo=UTC)
    end = start + timedelta(hours=1)
    return [
        scheduled_report_key("us-east-1", start, end),
        adhoc_report_key("us-east-1", start, end),
        # Athena writes <OutputLocation><query execution id>.csv; the
        # monitoring stack's workgroup output location is this prefix.
        f"{COST_ATHENA_RESULTS_PREFIX}/0f9e8d7c-query.csv",
    ]


def _server_access_log_prefixes() -> dict[str, str]:
    """Construct id of every bucket a stack logs -> its server access logs prefix."""
    prefixes: dict[str, str] = {}
    for path in sorted(STACKS_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            keywords = {keyword.arg: keyword.value for keyword in node.keywords}
            prefix = keywords.get("server_access_logs_prefix")
            if prefix is None:
                continue
            construct_id = node.args[1] if len(node.args) > 1 else None
            where = f"{path.relative_to(REPO_ROOT)}:{node.lineno}"
            assert isinstance(prefix, ast.Constant) and isinstance(prefix.value, str), where
            assert isinstance(construct_id, ast.Constant), where
            prefixes[str(construct_id.value)] = prefix.value
    return prefixes


@pytest.fixture(scope="module")
def written(tmp_path_factory: pytest.TempPathFactory) -> dict[str, list[str]]:
    """Descriptor id -> a key each of that bucket's writers produces."""
    files = tmp_path_factory.mktemp("uploads")
    weights = files / "model.safetensors"
    weights.write_bytes(b"weights")
    blocks = files / "blocks.bin"
    blocks.write_bytes(b"kv")
    document = files / "RUNBOOKS.md"
    document.write_text("# Runbooks\n", encoding="utf-8")

    keys: dict[str, list[str]] = {item.id: [] for item in BUCKET_DESCRIPTORS}
    keys["cluster-shared"] += [_mlflow_artifact_key(), _vector_corpus_key(document)]
    keys["model-weights"] += [_model_upload_key(weights)]
    keys["regional-shared"] += [
        _populate_kv_key(blocks),
        _slurm_backup_key(),
        _hyperpod_lifecycle_key(),
    ]
    keys["regional-persistent"] += _dataset_keys()
    keys["cost-reports"] += _cost_report_keys()
    # Nothing but Studio and the operator writes in the analytics Studio
    # bucket, so it reserves no prefix.
    log_prefixes = _server_access_log_prefixes()
    for primary in _PRIMARIES:
        keys[f"{primary.id}-access-logs"].append(
            f"{log_prefixes[primary.logical_id_prefix]}{_LOG_OBJECT_NAME}"
        )
    return keys


@pytest.mark.parametrize("descriptor", BUCKET_DESCRIPTORS, ids=lambda item: item.id)
def test_every_key_the_platform_writes_is_reserved(
    descriptor: BucketDescriptor, written: dict[str, list[str]]
) -> None:
    unreserved = [
        key
        for key in written[descriptor.id]
        if not any(key.startswith(prefix) for prefix in descriptor.reserved_prefixes)
    ]
    assert unreserved == [], (
        f"{descriptor.id}: the platform writes {unreserved}, outside its reserved prefixes "
        f"{descriptor.reserved_prefixes}; add the writer's prefix to the descriptor"
    )


@pytest.mark.parametrize("descriptor", BUCKET_DESCRIPTORS, ids=lambda item: item.id)
def test_every_reserved_prefix_has_a_writer(
    descriptor: BucketDescriptor, written: dict[str, list[str]]
) -> None:
    unused = [
        prefix
        for prefix in descriptor.reserved_prefixes
        if not any(key.startswith(prefix) for key in written[descriptor.id])
    ]
    assert unused == [], f"{descriptor.id}: nothing in the platform writes under {unused}"


@pytest.mark.parametrize("descriptor", BUCKET_DESCRIPTORS, ids=lambda item: item.id)
def test_reserved_prefixes_end_at_a_slash(descriptor: BucketDescriptor) -> None:
    """So ``models/`` cannot also claim a ``models-archive/`` an operator writes."""
    for prefix in descriptor.reserved_prefixes:
        assert prefix.endswith("/") and not prefix.startswith("/"), (descriptor.id, prefix)


def test_every_logged_bucket_has_a_descriptor() -> None:
    """Each server access logs prefix a stack sets belongs to a primary descriptor,
    whose ``-access-logs`` sibling then reserves it."""
    assert set(_server_access_log_prefixes()) == {item.logical_id_prefix for item in _PRIMARIES}
