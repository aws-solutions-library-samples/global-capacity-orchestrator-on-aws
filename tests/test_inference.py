"""
Tests for the inference endpoint feature. `InferenceManager` deploy / list /
describe / scale / delete (CLI surface) and `InferenceMonitor` reconciliation
loop (Deployment / internal Service lifecycle, complete classic and Mooncake
teardown, status reporting, leader-election bootstrap).

Covers the EndpointState / RegionSyncState / RegionStatus /
InferenceEndpoint / InferenceEndpointSpec dataclasses and their
to_dict/from_dict round-trips; the InferenceEndpointStore's DynamoDB
serialization helpers and CRUD methods (including Decimal coercion);
the reconciliation monitor that drives regional sync state; and the
CLI manager that calls into the store. Uses moto-backed DynamoDB
fixtures so store tests run against a realistic schema without AWS.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import ANY, MagicMock, patch

import pytest
from kubernetes.client.rest import ApiException

from gco.models.inference_models import (
    EndpointState,
    InferenceEndpoint,
    InferenceEndpointSpec,
    RegionStatus,
    RegionSyncState,
)
from gco.services.inference_monitor import ForeignEndpointResourceError, ResourceCleanupResult
from gco.services.inference_store import (
    InferenceEndpointStore,
    _deserialize_from_dynamo,
    _serialize_for_dynamo,
)


def _not_found(*_args, **_kwargs):
    raise ApiException(status=404)


def _configure_endpoint_cleanup_absent(monitor, hpa_api, custom_api) -> None:
    """Make every endpoint-owned Kubernetes object read/delete as absent."""
    monitor.apps_v1.delete_namespaced_deployment.side_effect = _not_found
    monitor.apps_v1.read_namespaced_deployment.side_effect = _not_found
    monitor.core_v1.delete_namespaced_service.side_effect = _not_found
    monitor.core_v1.read_namespaced_service.side_effect = _not_found
    monitor.core_v1.delete_namespaced_config_map.side_effect = _not_found
    monitor.core_v1.read_namespaced_config_map.side_effect = _not_found
    monitor.core_v1.read_namespaced_secret.side_effect = _not_found
    monitor.networking_v1.delete_namespaced_ingress.side_effect = _not_found
    monitor.networking_v1.read_namespaced_ingress.side_effect = _not_found
    monitor.apps_v1.list_namespaced_replica_set.return_value = MagicMock(items=[])
    monitor.core_v1.list_namespaced_pod.return_value = MagicMock(items=[])
    monitor.core_v1.list_namespaced_endpoints.return_value = MagicMock(items=[])
    monitor.discovery_v1.list_namespaced_endpoint_slice.return_value = MagicMock(items=[])
    hpa_api.delete_namespaced_horizontal_pod_autoscaler.side_effect = _not_found
    hpa_api.read_namespaced_horizontal_pod_autoscaler.side_effect = _not_found
    custom_api.delete_namespaced_custom_object.side_effect = _not_found
    custom_api.get_namespaced_custom_object.side_effect = _not_found


# =============================================================================
# Model Tests — EndpointState & RegionSyncState enums
# =============================================================================


class TestEndpointState:
    """Tests for EndpointState enum."""

    def test_values(self):
        assert EndpointState.DEPLOYING.value == "deploying"
        assert EndpointState.RUNNING.value == "running"
        assert EndpointState.STOPPED.value == "stopped"
        assert EndpointState.DELETED.value == "deleted"

    def test_is_string_enum(self):
        assert isinstance(EndpointState.RUNNING, str)
        assert EndpointState.RUNNING == "running"


class TestRegionSyncState:
    """Tests for RegionSyncState enum."""

    def test_values(self):
        assert RegionSyncState.PENDING.value == "pending"
        assert RegionSyncState.CREATING.value == "creating"
        assert RegionSyncState.RUNNING.value == "running"
        assert RegionSyncState.UPDATING.value == "updating"
        assert RegionSyncState.STOPPING.value == "stopping"
        assert RegionSyncState.STOPPED.value == "stopped"
        assert RegionSyncState.DELETING.value == "deleting"
        assert RegionSyncState.DELETED.value == "deleted"
        assert RegionSyncState.ERROR.value == "error"

    def test_is_string_enum(self):
        assert isinstance(RegionSyncState.RUNNING, str)
        assert RegionSyncState.RUNNING == "running"


# =============================================================================
# Model Tests — InferenceEndpointSpec
# =============================================================================


class TestInferenceEndpointSpec:
    """Tests for InferenceEndpointSpec dataclass."""

    def test_defaults(self):
        spec = InferenceEndpointSpec(image="vllm/vllm:latest")
        assert spec.image == "vllm/vllm:latest"
        assert spec.port == 8000
        assert spec.replicas == 1
        assert spec.gpu_count == 1
        assert spec.gpu_type is None
        assert spec.model_path is None
        assert spec.health_check_path == "/health"
        assert spec.env == {}
        assert spec.resources == {}
        assert spec.command is None
        assert spec.args is None
        assert spec.tolerations is None
        assert spec.node_selector is None

    def test_to_dict_minimal(self):
        spec = InferenceEndpointSpec(image="img:v1")
        d = spec.to_dict()
        assert d == {
            "image": "img:v1",
            "port": 8000,
            "replicas": 1,
            "gpu_count": 1,
            "health_check_path": "/health",
        }
        # Optional fields should be absent
        for key in (
            "gpu_type",
            "model_path",
            "env",
            "resources",
            "command",
            "args",
            "tolerations",
            "node_selector",
        ):
            assert key not in d

    def test_to_dict_all_optional_fields(self):
        spec = InferenceEndpointSpec(
            image="img:v2",
            port=9090,
            replicas=4,
            gpu_count=2,
            gpu_type="g5.xlarge",
            model_path="/models/llama",
            health_check_path="/ready",
            env={"MODEL": "llama"},
            resources={"requests": {"cpu": "2"}},
            command=["python"],
            args=["-m", "serve"],
            tolerations=[{"key": "gpu", "effect": "NoSchedule"}],
            node_selector={"gpu": "true"},
        )
        d = spec.to_dict()
        assert d["gpu_type"] == "g5.xlarge"
        assert d["model_path"] == "/models/llama"
        assert d["env"] == {"MODEL": "llama"}
        assert d["resources"] == {"requests": {"cpu": "2"}}
        assert d["command"] == ["python"]
        assert d["args"] == ["-m", "serve"]
        assert d["tolerations"] == [{"key": "gpu", "effect": "NoSchedule"}]
        assert d["node_selector"] == {"gpu": "true"}

    def test_from_dict_minimal(self):
        spec = InferenceEndpointSpec.from_dict({"image": "img:v1"})
        assert spec.image == "img:v1"
        assert spec.port == 8000
        assert spec.replicas == 1

    def test_from_dict_full(self):
        data = {
            "image": "img:v3",
            "port": 3000,
            "replicas": 8,
            "gpu_count": 4,
            "gpu_type": "p4d.24xlarge",
            "model_path": "/weights",
            "health_check_path": "/healthz",
            "env": {"KEY": "VAL"},
            "resources": {"limits": {"memory": "64Gi"}},
            "command": ["bash"],
            "args": ["-c", "serve"],
            "tolerations": [{"key": "k"}],
            "node_selector": {"zone": "a"},
        }
        spec = InferenceEndpointSpec.from_dict(data)
        assert spec.image == "img:v3"
        assert spec.port == 3000
        assert spec.replicas == 8
        assert spec.gpu_count == 4
        assert spec.gpu_type == "p4d.24xlarge"
        assert spec.model_path == "/weights"
        assert spec.command == ["bash"]
        assert spec.node_selector == {"zone": "a"}

    def test_roundtrip(self):
        original = InferenceEndpointSpec(
            image="test:1",
            port=5000,
            replicas=3,
            gpu_count=2,
            gpu_type="g5.2xlarge",
            model_path="/m",
            env={"A": "B"},
        )
        rebuilt = InferenceEndpointSpec.from_dict(original.to_dict())
        assert rebuilt.image == original.image
        assert rebuilt.port == original.port
        assert rebuilt.replicas == original.replicas
        assert rebuilt.gpu_type == original.gpu_type
        assert rebuilt.env == original.env


# =============================================================================
# Model Tests — RegionStatus
# =============================================================================


class TestRegionStatus:
    """Tests for RegionStatus dataclass."""

    def test_to_dict_required_only(self):
        rs = RegionStatus(region="us-east-1")
        d = rs.to_dict()
        assert d == {
            "region": "us-east-1",
            "state": "pending",
            "replicas_ready": 0,
            "replicas_desired": 0,
        }
        assert "last_sync" not in d
        assert "error" not in d
        assert "endpoint_url" not in d

    def test_to_dict_with_optional_fields(self):
        rs = RegionStatus(
            region="eu-west-1",
            state="running",
            replicas_ready=3,
            replicas_desired=3,
            last_sync="2024-01-01T00:00:00Z",
            error="timeout",
            endpoint_url="https://example.com/inference/my-ep",
        )
        d = rs.to_dict()
        assert d["last_sync"] == "2024-01-01T00:00:00Z"
        assert d["error"] == "timeout"
        assert d["endpoint_url"] == "https://example.com/inference/my-ep"


# =============================================================================
# Model Tests — InferenceEndpoint
# =============================================================================


class TestInferenceEndpoint:
    """Tests for InferenceEndpoint dataclass."""

    def test_auto_generated_ingress_path(self):
        ep = InferenceEndpoint(endpoint_name="my-model")
        assert ep.ingress_path == "/inference/my-model"

    def test_explicit_ingress_path_preserved(self):
        ep = InferenceEndpoint(endpoint_name="my-model", ingress_path="/custom/path")
        assert ep.ingress_path == "/custom/path"

    def test_spec_dict_converted_to_object(self):
        ep = InferenceEndpoint(
            endpoint_name="ep1",
            spec={"image": "img:v1", "port": 9090},
        )
        assert isinstance(ep.spec, InferenceEndpointSpec)
        assert ep.spec.image == "img:v1"
        assert ep.spec.port == 9090

    def test_spec_object_kept(self):
        spec = InferenceEndpointSpec(image="img:v2")
        ep = InferenceEndpoint(endpoint_name="ep2", spec=spec)
        assert ep.spec is spec

    def test_to_dict(self):
        ep = InferenceEndpoint(
            endpoint_name="ep3",
            desired_state="running",
            target_regions=["us-east-1", "us-west-2"],
            spec={"image": "img:v1"},
            labels={"team": "ml"},
        )
        d = ep.to_dict()
        assert d["endpoint_name"] == "ep3"
        assert d["desired_state"] == "running"
        assert d["target_regions"] == ["us-east-1", "us-west-2"]
        assert d["ingress_path"] == "/inference/ep3"
        assert d["labels"] == {"team": "ml"}
        assert isinstance(d["spec"], dict)
        assert d["spec"]["image"] == "img:v1"

    def test_from_dict(self):
        data = {
            "endpoint_name": "ep4",
            "desired_state": "stopped",
            "target_regions": ["eu-west-1"],
            "namespace": "custom-ns",
            "spec": {"image": "img:v3", "replicas": 5},
            "ingress_path": "/custom",
            "created_at": "2024-01-01",
            "updated_at": "2024-01-02",
            "created_by": "user",
            "region_status": {"eu-west-1": {"state": "running"}},
            "labels": {"env": "prod"},
        }
        ep = InferenceEndpoint.from_dict(data)
        assert ep.endpoint_name == "ep4"
        assert ep.desired_state == "stopped"
        assert ep.namespace == "custom-ns"
        assert isinstance(ep.spec, InferenceEndpointSpec)
        assert ep.spec.replicas == 5
        assert ep.ingress_path == "/custom"
        assert ep.created_by == "user"
        assert ep.labels == {"env": "prod"}

    def test_from_dict_defaults(self):
        ep = InferenceEndpoint.from_dict(
            {"endpoint_name": "minimal", "spec": {"image": "placeholder:latest"}}
        )
        assert ep.desired_state == "deploying"
        assert ep.target_regions == []
        assert ep.namespace == "gco-inference"
        assert ep.ingress_path == "/inference/minimal"


# =============================================================================
# Serialization helpers
# =============================================================================


class TestSerializationHelpers:
    """Tests for _serialize_for_dynamo and _deserialize_from_dynamo."""

    def test_serialize_float_to_string(self):
        assert _serialize_for_dynamo(3.14) == "3.14"

    def test_serialize_int_unchanged(self):
        assert _serialize_for_dynamo(42) == 42

    def test_serialize_nested(self):
        result = _serialize_for_dynamo({"a": [1, 2.5], "b": {"c": 0.1}})
        assert result == {"a": [1, "2.5"], "b": {"c": "0.1"}}

    def test_serialize_string_unchanged(self):
        assert _serialize_for_dynamo("hello") == "hello"

    def test_deserialize_decimal_int(self):
        item = {"replicas": Decimal("3"), "name": "ep"}
        result = _deserialize_from_dynamo(item)
        assert result["replicas"] == 3
        assert isinstance(result["replicas"], int)

    def test_deserialize_decimal_float(self):
        item = {"ratio": Decimal("3.14")}
        result = _deserialize_from_dynamo(item)
        assert result["ratio"] == 3.14
        assert isinstance(result["ratio"], float)

    def test_deserialize_nested(self):
        item = {
            "spec": {"replicas": Decimal("2"), "items": [Decimal("1"), Decimal("2.5")]},
        }
        result = _deserialize_from_dynamo(item)
        assert result["spec"]["replicas"] == 2
        assert result["spec"]["items"] == [1, 2.5]


def _serve_only(name, deployment):
    """A ``read_namespaced_deployment`` stand-in: ``deployment`` at ``name``, 404 elsewhere."""

    def read(resource_name, *_args, **_kwargs):
        if resource_name == name:
            return deployment
        raise ApiException(status=404)

    return read


# =============================================================================
# InferenceEndpointStore Tests (moto)
# =============================================================================


class TestInferenceEndpointStore:
    """Tests for InferenceEndpointStore using moto-mocked DynamoDB."""

    @pytest.fixture
    def dynamodb_table(self):
        import boto3
        from moto import mock_aws

        with mock_aws():
            dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
            table = dynamodb.create_table(
                TableName="gco-inference-endpoints",
                KeySchema=[{"AttributeName": "endpoint_name", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "endpoint_name", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            table.wait_until_exists()
            yield table

    @pytest.fixture
    def store(self, dynamodb_table):
        store = InferenceEndpointStore(table_name="gco-inference-endpoints", region="us-east-1")
        store._table = dynamodb_table
        return store

    # -- create_endpoint --

    def test_create_endpoint_success(self, store):
        result = store.create_endpoint(
            endpoint_name="my-ep",
            spec={"image": "img:v1", "replicas": 2},
            target_regions=["us-east-1", "us-west-2"],
            namespace="gco-inference",
            labels={"team": "ml"},
            created_by="tester",
        )
        assert result["endpoint_name"] == "my-ep"
        assert result["desired_state"] == "deploying"
        assert result["target_regions"] == ["us-east-1", "us-west-2"]
        assert result["labels"] == {"team": "ml"}
        assert result["created_by"] == "tester"
        assert result["ingress_path"] == "/inference/my-ep"
        assert "created_at" in result
        assert "updated_at" in result

    def test_create_endpoint_duplicate_raises(self, store):
        store.create_endpoint(
            endpoint_name="dup-ep",
            spec={"image": "img:v1"},
            target_regions=["us-east-1"],
        )
        with pytest.raises(ValueError, match="already exists"):
            store.create_endpoint(
                endpoint_name="dup-ep",
                spec={"image": "img:v2"},
                target_regions=["us-west-2"],
            )

    # -- get_endpoint --

    def test_get_endpoint_found(self, store):
        store.create_endpoint(
            endpoint_name="get-ep",
            spec={"image": "img:v1"},
            target_regions=["us-east-1"],
        )
        result = store.get_endpoint("get-ep")
        assert result is not None
        assert result["endpoint_name"] == "get-ep"

    def test_get_endpoint_not_found(self, store):
        assert store.get_endpoint("nonexistent") is None

    # -- list_endpoints --

    def test_list_endpoints_all(self, store):
        store.create_endpoint("ep-a", {"image": "a"}, ["us-east-1"])
        store.create_endpoint("ep-b", {"image": "b"}, ["us-west-2"])
        result = store.list_endpoints()
        assert len(result) == 2

    def test_list_endpoints_filtered_by_state(self, store):
        created = store.create_endpoint("ep-c", {"image": "c"}, ["us-east-1"])
        store.update_desired_state(
            "ep-c",
            "running",
            expected_lifecycle_id=created["lifecycle_id"],
        )
        store.create_endpoint("ep-d", {"image": "d"}, ["us-east-1"])
        result = store.list_endpoints(desired_state="running")
        assert len(result) == 1
        assert result[0]["endpoint_name"] == "ep-c"

    def test_list_endpoints_filtered_by_region(self, store):
        store.create_endpoint("ep-e", {"image": "e"}, ["us-east-1"])
        store.create_endpoint("ep-f", {"image": "f"}, ["eu-west-1"])
        result = store.list_endpoints(target_region="eu-west-1")
        assert len(result) == 1
        assert result[0]["endpoint_name"] == "ep-f"

    # -- update_desired_state --

    def test_update_desired_state_success(self, store):
        created = store.create_endpoint("state-ep", {"image": "img"}, ["us-east-1"])
        result = store.update_desired_state(
            "state-ep", "running", expected_lifecycle_id=created["lifecycle_id"]
        )
        assert result is not None
        assert result["desired_state"] == "running"

    def test_update_desired_state_not_found(self, store):
        result = store.update_desired_state(
            "ghost", "running", expected_lifecycle_id="missing-life"
        )
        assert result is None

    # -- update_spec --

    def test_update_spec_success(self, store):
        created = store.create_endpoint("spec-ep", {"image": "old"}, ["us-east-1"])
        result = store.update_spec(
            "spec-ep",
            {"image": "new", "replicas": 5},
            expected_lifecycle_id=created["lifecycle_id"],
            expected_updated_at=created["updated_at"],
        )
        assert result is not None
        assert result["desired_state"] == "deploying"  # reset on spec change

    def test_update_spec_leaves_a_stopped_endpoint_stopped(self, store):
        """A spec change is applied on the next start, not by restarting."""
        created = store.create_endpoint("stopped-ep", {"image": "img:v1"}, ["us-east-1"])
        stopped = store.update_desired_state(
            "stopped-ep", "stopped", expected_lifecycle_id=created["lifecycle_id"]
        )

        result = store.update_spec(
            "stopped-ep",
            {"image": "img:v2"},
            expected_lifecycle_id=created["lifecycle_id"],
            expected_updated_at=stopped["updated_at"],
        )

        assert (result["desired_state"], result["spec"]) == ("stopped", {"image": "img:v2"})
        latest = store.get_endpoint("stopped-ep", consistent_read=True)
        assert (latest["desired_state"], latest["spec"]["image"]) == ("stopped", "img:v2")
        started = store.start_endpoint("stopped-ep")
        assert (started["desired_state"], started["spec"]["image"]) == ("running", "img:v2")

    def test_update_spec_of_a_stopped_endpoint_still_needs_a_fresh_snapshot(self, store):
        created = store.create_endpoint("stale-ep", {"image": "img:v1"}, ["us-east-1"])
        store.update_desired_state(
            "stale-ep", "stopped", expected_lifecycle_id=created["lifecycle_id"]
        )

        assert (
            store.update_spec(
                "stale-ep",
                {"image": "img:v2"},
                expected_lifecycle_id=created["lifecycle_id"],
                expected_updated_at=created["updated_at"],
            )
            is None
        )
        latest = store.get_endpoint("stale-ep", consistent_read=True)
        assert (latest["desired_state"], latest["spec"]["image"]) == ("stopped", "img:v1")

    def test_deleted_lifecycle_rejects_ordinary_store_mutations(self, store):
        created = store.create_endpoint(
            "terminal-ep", {"image": "old", "replicas": 1}, ["us-east-1"]
        )
        deleted = store.update_desired_state(
            "terminal-ep",
            "deleted",
            expected_lifecycle_id=created["lifecycle_id"],
        )
        assert deleted and deleted["desired_state"] == "deleted"

        assert (
            store.update_desired_state(
                "terminal-ep",
                "stopped",
                expected_lifecycle_id=created["lifecycle_id"],
            )
            is None
        )
        assert (
            store.update_spec(
                "terminal-ep",
                {"image": "new"},
                expected_lifecycle_id=created["lifecycle_id"],
            )
            is None
        )
        assert (
            store.scale_endpoint("terminal-ep", 3, expected_lifecycle_id=created["lifecycle_id"])
            is None
        )

    def test_repeated_delete_preserves_generation_and_historical_regions(self, store):
        created = store.create_endpoint(
            "repeat-delete",
            {"image": "old"},
            ["us-east-1", "eu-west-1"],
        )
        first = store.update_desired_state(
            "repeat-delete",
            "deleted",
            expected_lifecycle_id=created["lifecycle_id"],
        )
        second = store.update_desired_state(
            "repeat-delete",
            "deleted",
            expected_lifecycle_id=created["lifecycle_id"],
        )

        assert first and second
        assert second["deletion_generation"] == first["deletion_generation"]
        assert second["deletion_regions"] == first["deletion_regions"]
        assert second["cleanup_regions"] == ["us-east-1", "eu-west-1"]

    # -- update_region_status --

    def test_update_region_status_success(self, store):
        store.create_endpoint("rs-ep", {"image": "img"}, ["us-east-1"])
        store.update_region_status(
            "rs-ep", "us-east-1", "running", replicas_ready=2, replicas_desired=2
        )
        ep = store.get_endpoint("rs-ep")
        assert "us-east-1" in ep["region_status"]
        status = ep["region_status"]["us-east-1"]
        assert status["state"] == "running"
        assert status["replicas_ready"] == 2

    def test_update_region_status_with_error(self, store):
        store.create_endpoint("rs-err", {"image": "img"}, ["us-east-1"])
        store.update_region_status("rs-err", "us-east-1", "error", error="OOMKilled")
        ep = store.get_endpoint("rs-err")
        assert ep["region_status"]["us-east-1"]["error"] == "OOMKilled"

    @staticmethod
    def _remove_west_then_delete(store, name):
        """Remove us-west-2 (acknowledged), then delete; return (lifecycle, generation)."""
        ep = store.create_endpoint(name, {"image": "img"}, ["us-east-1", "us-west-2"])
        lifecycle = ep["lifecycle_id"]
        generations = {**ep["region_generations"], "us-west-2": "west-removed"}
        ep = store.update_target_regions(
            name,
            ["us-east-1"],
            ["us-east-1", "us-west-2"],
            generations,
            expected_lifecycle_id=lifecycle,
            expected_updated_at=ep["updated_at"],
        )
        assert ep["cleanup_regions"] == ["us-east-1", "us-west-2"]
        # The removed Region's terminal removal acknowledgement.
        assert store.update_region_status(
            name,
            "us-west-2",
            "deleted",
            extra={"absence_observations": 2},
            expected_lifecycle_id=lifecycle,
            expected_region_generation="west-removed",
        )
        deleted = store.update_desired_state(name, "deleted", expected_lifecycle_id=lifecycle)
        assert "us-west-2" in deleted["deletion_regions"]
        return lifecycle, deleted["deletion_generation"]

    def test_region_removed_before_delete_acknowledges_the_deletion(self, store):
        """A removal acknowledgement does not block the deletion's own writes."""
        lifecycle, generation = self._remove_west_then_delete(store, "rm-ep")

        for observations, state in ((1, "deleting"), (2, "deleted")):
            assert store.update_region_status(
                "rm-ep",
                "us-west-2",
                state,
                extra={"absence_observations": observations},
                expected_lifecycle_id=lifecycle,
                expected_deletion_generation=generation,
            )
        # This generation's own terminal acknowledgement stays final.
        assert not store.update_region_status(
            "rm-ep",
            "us-west-2",
            "error",
            error="stale leader",
            expected_lifecycle_id=lifecycle,
            expected_deletion_generation=generation,
        )
        status = store.get_endpoint("rm-ep", consistent_read=True)["region_status"]["us-west-2"]
        assert (status["state"], status["deletion_generation"]) == ("deleted", generation)
        assert status["absence_observations"] == 2

    def test_endpoint_deleted_after_a_region_removal_is_purged(self, store):
        """End to end: both Regions' monitors acknowledge and the record goes."""
        import asyncio

        from gco.services import inference_monitor as im

        self._remove_west_then_delete(store, "rm-ep")

        def monitor(region):
            with (
                patch.object(im.config, "load_incluster_config"),
                patch.object(im.client, "AppsV1Api"),
                patch.object(im.client, "CoreV1Api"),
                patch.object(im.client, "NetworkingV1Api"),
                patch.object(im.client, "DiscoveryV1Api"),
            ):
                built = im.InferenceMonitor("cluster", region, store)
            # Nothing of the endpoint is left in either cluster.
            built._delete_resources = MagicMock(return_value=im.ResourceCleanupResult())
            return built

        east, west = monitor("us-east-1"), monitor("us-west-2")
        for _ in range(3):
            asyncio.run(east.reconcile())
            asyncio.run(west.reconcile())

        assert store.get_endpoint("rm-ep", consistent_read=True) is None

    # -- delete_endpoint --

    def test_delete_endpoint_success(self, store):
        store.create_endpoint("del-ep", {"image": "img"}, ["us-east-1"])
        assert store.delete_endpoint("del-ep") is True
        assert store.get_endpoint("del-ep") is None

    def test_delete_endpoint_not_found(self, store):
        assert store.delete_endpoint("nope") is False

    # -- scale_endpoint --

    def test_scale_endpoint_success(self, store):
        created = store.create_endpoint("scale-ep", {"image": "img", "replicas": 1}, ["us-east-1"])
        result = store.scale_endpoint("scale-ep", 5, expected_lifecycle_id=created["lifecycle_id"])
        assert result is not None
        # The conditional write returns the new item: replicas moved, the
        # lifecycle fence held, and the rest of the spec survived untouched.
        assert result["spec"]["replicas"] == 5
        assert result["spec"]["image"] == "img"
        assert result["lifecycle_id"] == created["lifecycle_id"]

    def test_scale_endpoint_not_found(self, store):
        result = store.scale_endpoint("missing", 3, expected_lifecycle_id="missing-life")
        assert result is None


# =============================================================================
# InferenceMonitor Tests
# =============================================================================


class TestInferenceMonitor:
    """Tests for InferenceMonitor reconciliation controller."""

    @pytest.fixture
    def mock_store(self):
        return MagicMock()

    @pytest.fixture
    def monitor(self, mock_store):
        with (
            patch("gco.services.inference_monitor.config.load_incluster_config"),
            patch("gco.services.inference_monitor.client.AppsV1Api") as mock_apps,
            patch("gco.services.inference_monitor.client.CoreV1Api") as mock_core,
            patch("gco.services.inference_monitor.client.NetworkingV1Api") as mock_net,
            patch("gco.services.inference_monitor.client.DiscoveryV1Api") as mock_discovery,
            patch("gco.services.inference_monitor.client.AutoscalingV2Api") as mock_hpa,
            patch("gco.services.inference_monitor.client.CustomObjectsApi") as mock_custom,
        ):
            from gco.services.inference_monitor import InferenceMonitor

            m = InferenceMonitor(
                cluster_id="test-cluster",
                region="us-east-1",
                store=mock_store,
                namespace="gco-inference",
                reconcile_interval=5,
            )
            # Replace k8s clients with the mocks
            m.apps_v1 = mock_apps.return_value
            m.core_v1 = mock_core.return_value
            m.networking_v1 = mock_net.return_value
            m.discovery_v1 = mock_discovery.return_value
            mock_hpa.return_value.delete_namespaced_horizontal_pod_autoscaler.side_effect = (
                _not_found
            )
            mock_hpa.return_value.read_namespaced_horizontal_pod_autoscaler.side_effect = _not_found
            mock_custom.return_value.delete_namespaced_custom_object.side_effect = _not_found
            mock_custom.return_value.get_namespaced_custom_object.side_effect = _not_found
            m.networking_v1.delete_namespaced_ingress.side_effect = _not_found
            m.networking_v1.read_namespaced_ingress.side_effect = _not_found
            m.discovery_v1.list_namespaced_endpoint_slice.return_value = MagicMock(items=[])
            yield m

    # -- _deployment_exists --

    def test_deployment_exists_true(self, monitor):
        monitor.apps_v1.read_namespaced_deployment.return_value = MagicMock()
        assert monitor._deployment_exists("ep", "ns") is True

    def test_deployment_exists_false(self, monitor):
        from kubernetes.client.rest import ApiException

        monitor.apps_v1.read_namespaced_deployment.side_effect = ApiException(status=404)
        assert monitor._deployment_exists("ep", "ns") is False

    # -- _delete_resources --

    def test_delete_resources_handles_404(self, monitor):
        with (
            patch("gco.services.inference_monitor.client.AutoscalingV2Api") as mock_hpa_api,
            patch("gco.services.inference_monitor.client.CustomObjectsApi") as mock_custom_api,
        ):
            _configure_endpoint_cleanup_absent(
                monitor,
                mock_hpa_api.return_value,
                mock_custom_api.return_value,
            )
            result = monitor._delete_resources("ep", "ns")

        assert result.complete is True
        assert result.pending == ()
        assert result.errors == ()

    def test_delete_resources_calls_all(self, monitor):
        observed_ingresses: set[str] = set()

        def read_ingress(name, _namespace, **_kwargs):
            if name in observed_ingresses:
                raise ApiException(status=404)
            observed_ingresses.add(name)
            return MagicMock()

        monitor.networking_v1.read_namespaced_ingress.side_effect = read_ingress
        monitor.networking_v1.delete_namespaced_ingress.side_effect = None
        with (
            patch("gco.services.inference_monitor.client.AutoscalingV2Api"),
            patch("gco.services.inference_monitor.client.CustomObjectsApi"),
        ):
            monitor._delete_resources("ep", "ns")
        # Primary deployment delete (canary cleanup also calls delete for ep-canary)
        monitor.apps_v1.delete_namespaced_deployment.assert_any_call(
            "ep", "ns", body=ANY, _request_timeout=30
        )
        monitor.core_v1.delete_namespaced_service.assert_any_call(
            "ep", "ns", body=ANY, _request_timeout=30
        )
        # The Ingresses releases up to v4.1.0 created are removed during terminal
        # proof; the shared platform route has a different fixed name and is untouched.
        for ingress_name in ("inference-ep", "inference-ep-proxy"):
            monitor.networking_v1.delete_namespaced_ingress.assert_any_call(
                ingress_name, "ns", body=ANY, _request_timeout=30
            )
        assert observed_ingresses == {"inference-ep", "inference-ep-proxy"}
        monitor.networking_v1.create_namespaced_ingress.assert_not_called()

    def test_delete_resources_tears_down_mooncake_topology(self, monitor):
        """A disaggregated endpoint's role/proxy resources are all torn down.

        Regression: _reconcile_deleted/_delete_resources originally only deleted
        part of the split topology. Deletion must remove the prefill/decode/proxy
        Deployments and Services, the proxy program and transport ConfigMaps,
        native or KEDA per-role autoscalers, and an auto-managed admin Secret.
        The shared regional mooncake-master and a user-named admin Secret must
        NOT be deleted.
        """
        managed_secret = MagicMock()
        managed_secret.metadata.labels = {
            "app": "ep-admin",
            "project": "gco",
            "gco.io/type": "inference",
        }
        managed_secret.metadata.annotations = {"gco.io/lifecycle-id": "life-1"}
        managed_secret.metadata.uid = "owned-secret-uid"
        managed_secret.metadata.resource_version = "23"
        managed_secret.type = "Opaque"
        managed_secret.string_data = {"ADMIN_API_KEY": "stable-key"}
        managed_secret.data = None
        monitor.core_v1.read_namespaced_secret.side_effect = [
            managed_secret,
            ApiException(status=404),
        ]
        with (
            patch("gco.services.inference_monitor.client.AutoscalingV2Api") as mock_hpa_api,
            patch("gco.services.inference_monitor.client.CustomObjectsApi") as mock_custom_api,
        ):
            hpa = mock_hpa_api.return_value
            custom = mock_custom_api.return_value
            monitor._delete_resources(
                "ep",
                "ns",
                {"mooncake": {"mode": "disaggregated", "proxy": {}}},
                expected_lifecycle_id="life-1",
            )

        deleted_deploys = {
            c.args[0] for c in monitor.apps_v1.delete_namespaced_deployment.call_args_list
        }
        assert {"ep", "ep-prefill", "ep-decode", "ep-proxy"}.issubset(deleted_deploys)
        # The shared master is region-wide and must survive endpoint deletion.
        assert "mooncake-master" not in deleted_deploys

        deleted_svcs = {c.args[0] for c in monitor.core_v1.delete_namespaced_service.call_args_list}
        assert {"ep", "ep-prefill", "ep-decode", "ep-proxy"}.issubset(deleted_svcs)

        deleted_cms = {
            c.args[0] for c in monitor.core_v1.delete_namespaced_config_map.call_args_list
        }
        assert {"ep-mooncake", "ep-pd-proxy"}.issubset(deleted_cms)

        deleted_hpas = {
            c.args[0] for c in hpa.delete_namespaced_horizontal_pod_autoscaler.call_args_list
        }
        assert {"ep", "ep-prefill", "ep-decode"}.issubset(deleted_hpas)

        deleted_scaled_objects = {
            c.kwargs["name"] for c in custom.delete_namespaced_custom_object.call_args_list
        }
        assert {"ep", "ep-prefill", "ep-decode"}.issubset(deleted_scaled_objects)

        monitor.core_v1.delete_namespaced_secret.assert_called_once_with(
            "ep-admin", "ns", body=ANY, _request_timeout=30
        )
        delete_options = monitor.core_v1.delete_namespaced_secret.call_args.kwargs["body"]
        assert delete_options.preconditions.uid == "owned-secret-uid"

    def test_delete_resources_migrates_exact_legacy_generated_secret(self, monitor):
        legacy = MagicMock()
        legacy.metadata.labels = {
            "app": "ep-admin",
            "project": "gco",
            "gco.io/type": "inference",
        }
        legacy.metadata.annotations = {}
        legacy.metadata.resource_version = "31"
        legacy.metadata.uid = "legacy-secret-uid"
        legacy.type = "Opaque"
        legacy.string_data = {"ADMIN_API_KEY": "legacy-key"}
        legacy.data = None
        adopted = MagicMock()
        adopted.metadata.labels = dict(legacy.metadata.labels)
        adopted.metadata.annotations = {"gco.io/lifecycle-id": "life-1"}
        adopted.metadata.resource_version = "32"
        adopted.metadata.uid = "legacy-secret-uid"
        adopted.type = "Opaque"
        adopted.string_data = {"ADMIN_API_KEY": "legacy-key"}
        adopted.data = None
        monitor.core_v1.read_namespaced_secret.side_effect = [
            legacy,
            adopted,
            ApiException(status=404),
        ]

        with (
            patch("gco.services.inference_monitor.client.AutoscalingV2Api"),
            patch("gco.services.inference_monitor.client.CustomObjectsApi"),
        ):
            monitor._delete_resources(
                "ep",
                "ns",
                {"mooncake": {"mode": "disaggregated", "proxy": {}}},
                expected_lifecycle_id="life-1",
            )

        monitor.core_v1.patch_namespaced_secret.assert_called_once_with(
            "ep-admin",
            "ns",
            body={
                "metadata": {
                    "resourceVersion": "31",
                    "annotations": {"gco.io/lifecycle-id": "life-1"},
                }
            },
            _request_timeout=30,
        )
        monitor.core_v1.delete_namespaced_secret.assert_called_once_with(
            "ep-admin", "ns", body=ANY, _request_timeout=30
        )
        delete_options = monitor.core_v1.delete_namespaced_secret.call_args.kwargs["body"]
        assert delete_options.preconditions.uid == "legacy-secret-uid"

    def test_delete_resources_uid_precondition_blocks_secret_replacement(self, monitor):
        owned = MagicMock()
        owned.metadata.labels = {
            "app": "ep-admin",
            "project": "gco",
            "gco.io/type": "inference",
        }
        owned.metadata.annotations = {"gco.io/lifecycle-id": "life-1"}
        owned.metadata.uid = "owned-uid"
        owned.type = "Opaque"
        owned.string_data = {"ADMIN_API_KEY": "stable-key"}
        owned.data = None
        replacement = MagicMock()
        replacement.metadata.uid = "replacement-uid"
        replacement.metadata.labels = {}
        replacement.metadata.annotations = {}
        monitor.core_v1.read_namespaced_secret.side_effect = [owned, replacement]
        monitor.core_v1.delete_namespaced_secret.side_effect = ApiException(status=409)

        with (
            patch("gco.services.inference_monitor.client.AutoscalingV2Api") as hpa_api,
            patch("gco.services.inference_monitor.client.CustomObjectsApi") as custom_api,
        ):
            _configure_endpoint_cleanup_absent(
                monitor,
                hpa_api.return_value,
                custom_api.return_value,
            )
            monitor.core_v1.read_namespaced_secret.side_effect = [owned, replacement]
            monitor.core_v1.delete_namespaced_secret.side_effect = ApiException(status=409)
            result = monitor._delete_resources(
                "ep",
                "ns",
                {"mooncake": {"mode": "disaggregated", "proxy": {}}},
                expected_lifecycle_id="life-1",
            )

        delete_options = monitor.core_v1.delete_namespaced_secret.call_args.kwargs["body"]
        assert delete_options.preconditions.uid == "owned-uid"
        assert "secret/ep-admin:replacement" in result.pending
        assert any("delete secret ep-admin failed" in error for error in result.errors)

    def test_delete_resources_preserves_user_managed_named_secret(self, monitor):
        """Even the conventional generated name survives when explicitly user-managed."""
        with (
            patch("gco.services.inference_monitor.client.AutoscalingV2Api") as mock_hpa_api,
            patch("gco.services.inference_monitor.client.CustomObjectsApi") as mock_custom_api,
        ):
            _configure_endpoint_cleanup_absent(
                monitor,
                mock_hpa_api.return_value,
                mock_custom_api.return_value,
            )
            monitor._delete_resources(
                "ep",
                "ns",
                {
                    "mooncake": {
                        "mode": "disaggregated",
                        "proxy": {"admin_api_key_secret": "ep-admin"},
                    }
                },
            )

        monitor.core_v1.read_namespaced_secret.assert_not_called()
        monitor.core_v1.delete_namespaced_secret.assert_not_called()

    def test_delete_resources_blocks_on_ambiguous_generated_secret(self, monitor):
        ambiguous = MagicMock()
        ambiguous.metadata.labels = {"app": "ep-admin", "project": "gco"}
        ambiguous.metadata.annotations = {}
        with (
            patch("gco.services.inference_monitor.client.AutoscalingV2Api") as mock_hpa_api,
            patch("gco.services.inference_monitor.client.CustomObjectsApi") as mock_custom_api,
        ):
            _configure_endpoint_cleanup_absent(
                monitor,
                mock_hpa_api.return_value,
                mock_custom_api.return_value,
            )
            monitor.core_v1.read_namespaced_secret.side_effect = None
            monitor.core_v1.read_namespaced_secret.return_value = ambiguous
            result = monitor._delete_resources(
                "ep",
                "ns",
                {"mooncake": {"mode": "disaggregated", "proxy": {}}},
                expected_lifecycle_id="life-1",
            )

        assert result.complete is False
        assert result.pending == ()
        assert result.errors == ("ambiguous secret ep-admin is not owned by lifecycle life-1",)
        monitor.core_v1.delete_namespaced_secret.assert_not_called()

    def test_reconcile_deleted_attempts_cleanup_without_any_deployment(self, monitor, mock_store):
        """A missing primary/role Deployment never gates exhaustive cleanup."""
        with (
            patch("gco.services.inference_monitor.client.AutoscalingV2Api") as mock_hpa_api,
            patch("gco.services.inference_monitor.client.CustomObjectsApi") as mock_custom_api,
        ):
            _configure_endpoint_cleanup_absent(
                monitor,
                mock_hpa_api.return_value,
                mock_custom_api.return_value,
            )
            mock_store.update_region_status.return_value = True
            result = monitor._reconcile_deleted(
                {
                    "endpoint_name": "disagg-ep",
                    "lifecycle_id": "life-1",
                    "desired_state": "deleted",
                    "deletion_generation": "delete-1",
                    "region_status": {
                        monitor.region: {
                            "state": "deleting",
                            "lifecycle_id": "life-1",
                            "deletion_generation": "delete-1",
                            "absence_observations": 1,
                        }
                    },
                },
                "gco-inference",
            )

        assert result == {
            "action": "delete",
            "endpoint": "disagg-ep",
            "cleanup_complete": True,
        }
        assert monitor.apps_v1.delete_namespaced_deployment.call_count == 0
        inspected = {c.args[0] for c in monitor.apps_v1.read_namespaced_deployment.call_args_list}
        assert {
            "disagg-ep",
            "disagg-ep-canary",
            "disagg-ep-prefill",
            "disagg-ep-decode",
            "disagg-ep-proxy",
        } <= inspected
        mock_store.update_region_status.assert_called_once_with(
            "disagg-ep",
            monitor.region,
            "deleted",
            extra={"absence_observations": 2},
            expected_lifecycle_id="life-1",
            expected_deletion_generation="delete-1",
        )

    # -- _reconcile_endpoint: create --

    @pytest.mark.asyncio
    async def test_reconcile_creates_when_no_deployment(self, monitor, mock_store):
        from kubernetes.client.rest import ApiException

        monitor.apps_v1.read_namespaced_deployment.side_effect = ApiException(status=404)
        endpoint = {
            "endpoint_name": "new-ep",
            "desired_state": "deploying",
            "target_regions": ["us-east-1"],
            "spec": {"image": "img:v1", "replicas": 2},
            "namespace": "gco-inference",
        }
        with patch("gco.services.inference_monitor.client.CustomObjectsApi") as custom_api:
            custom_api.return_value.delete_namespaced_custom_object.side_effect = _not_found
            custom_api.return_value.get_namespaced_custom_object.side_effect = _not_found
            result = await monitor._reconcile_endpoint(endpoint)
        assert result is not None
        assert result["action"] == "create"
        monitor.apps_v1.create_namespaced_deployment.assert_called_once()

        # Endpoint reconciliation creates only an internal ClusterIP Service.
        monitor.core_v1.create_namespaced_service.assert_called_once()
        service = monitor.core_v1.create_namespaced_service.call_args.args[1]
        assert service.spec.type == "ClusterIP"

        # The shared gco-system/gco-gateway HTTPRoute owns /inference; the
        # endpoint controller creates no Ingress, Gateway, or HTTPRoute.
        monitor.networking_v1.create_namespaced_ingress.assert_not_called()
        monitor.networking_v1.patch_namespaced_ingress.assert_not_called()
        custom_api.return_value.create_namespaced_custom_object.assert_not_called()
        mock_store.update_region_status.assert_called()

    @pytest.mark.asyncio
    async def test_missing_deployment_waits_for_obsolete_autoscaler_before_recreate(
        self, monitor, mock_store
    ):
        from gco.services.inference_monitor import ResourceCleanupResult

        monitor.apps_v1.read_namespaced_deployment.side_effect = ApiException(status=404)
        endpoint = {
            "endpoint_name": "handoff-ep",
            "lifecycle_id": "life-handoff",
            "desired_state": "running",
            "target_regions": ["us-east-1"],
            "cleanup_regions": ["us-east-1"],
            "region_generations": {"us-east-1": "region-handoff"},
            "spec": {
                "image": "img:v1",
                "autoscaling": {
                    "enabled": True,
                    "metrics": [{"type": "cpu", "target": 70}],
                },
            },
        }
        pending = ResourceCleanupResult(
            pending=("scaledobject/handoff-ep",),
            resources_found=True,
        )

        with patch.object(
            monitor,
            "_reconcile_classic_autoscaler",
            return_value=pending,
        ) as handoff:
            result = await monitor._reconcile_endpoint(endpoint)

        handoff.assert_called_once_with(
            "handoff-ep",
            "gco-inference",
            endpoint["spec"],
            apply_desired=False,
        )
        monitor.apps_v1.create_namespaced_deployment.assert_not_called()
        assert result == {
            "action": "reconcile_autoscaler",
            "endpoint": "handoff-ep",
            "cleanup_complete": False,
        }
        mock_store.update_region_status.assert_called_once_with(
            "handoff-ep",
            "us-east-1",
            "updating",
            replicas_ready=0,
            replicas_desired=0,
            expected_lifecycle_id="life-handoff",
            expected_region_generation="region-handoff",
        )

    @pytest.mark.asyncio
    async def test_reconcile_rejects_persisted_mooncake_canary_spec(self, monitor, mock_store):
        endpoint = {
            "endpoint_name": "invalid-ep",
            "lifecycle_id": "life-invalid",
            "desired_state": "running",
            "target_regions": ["us-east-1"],
            "spec": {
                "image": "img:v1",
                "mooncake": {"mode": "store"},
                "canary": {"image": "img:v2", "weight": 10},
            },
            "namespace": "gco-inference",
        }

        result = await monitor._reconcile_endpoint(endpoint)

        assert result == {
            "action": "reject",
            "endpoint": "invalid-ep",
            "reason": "invalid_spec",
        }
        mock_store.update_region_status.assert_called_once_with(
            "invalid-ep",
            "us-east-1",
            "failed",
            error="endpoint spec cannot combine 'mooncake' and 'canary' blocks",
            expected_lifecycle_id="life-invalid",
        )
        monitor.apps_v1.create_namespaced_deployment.assert_not_called()

    # -- _reconcile_endpoint: scale --

    @pytest.mark.asyncio
    async def test_reconcile_scales_when_replicas_differ(self, monitor, mock_store):
        from gco.services.inference_monitor import (
            ENDPOINT_TLS_PROXY_CONTAINER,
            ENDPOINT_TLS_PROXY_DIGEST_ANNOTATION,
            build_endpoint_tls_proxy,
        )

        deployment = MagicMock()
        deployment.spec.replicas = 1
        deployment.status.ready_replicas = 1
        # Already carries the current TLS sidecar, so scaling is the only patch.
        sidecar = MagicMock()
        sidecar.name = ENDPOINT_TLS_PROXY_CONTAINER
        deployment.spec.template.spec.containers = [MagicMock(image="img:v1"), sidecar]
        deployment.spec.template.metadata.annotations = {
            ENDPOINT_TLS_PROXY_DIGEST_ANNOTATION: build_endpoint_tls_proxy(
                8000, "scale-ep-tls-proxy"
            ).digest
        }
        monitor.apps_v1.read_namespaced_deployment.return_value = deployment

        endpoint = {
            "endpoint_name": "scale-ep",
            "desired_state": "running",
            "target_regions": ["us-east-1"],
            "spec": {"image": "img:v1", "replicas": 4},
            "namespace": "gco-inference",
        }
        result = await monitor._reconcile_endpoint(endpoint)
        assert result is not None
        assert result["action"] == "scale"
        assert result["replicas"] == 4
        monitor.apps_v1.patch_namespaced_deployment.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("ready_replicas", "expected_state"), [(2, "running"), (1, "creating")]
    )
    async def test_existing_autoscaled_deployment_replica_drift_is_hpa_owned(
        self,
        monitor,
        mock_store,
        ready_replicas,
        expected_state,
    ):
        """Reconcile the autoscaler without overwriting its live replica target."""
        from gco.services.inference_monitor import ResourceCleanupResult

        deployment = MagicMock()
        deployment.spec.replicas = 5
        deployment.status.ready_replicas = ready_replicas
        deployment.spec.template.spec.containers = [MagicMock(image="img:v1")]
        monitor.apps_v1.read_namespaced_deployment.return_value = deployment
        endpoint = {
            "endpoint_name": "autoscaled-ep",
            "desired_state": "running",
            "target_regions": ["us-east-1"],
            "spec": {
                "image": "img:v1",
                "replicas": 1,
                "autoscaling": {
                    "enabled": True,
                    "min_replicas": 2,
                    "max_replicas": 8,
                    "metrics": [{"type": "cpu", "target": 70}],
                },
            },
            "namespace": "gco-inference",
        }

        with (
            patch.object(
                monitor,
                "_reconcile_classic_autoscaler",
                return_value=ResourceCleanupResult(),
            ) as reconcile_autoscaler,
            patch.object(monitor, "_scale_deployment") as scale_deployment,
            patch.object(monitor, "_check_health_watchdog") as watchdog,
        ):
            result = await monitor._reconcile_endpoint(endpoint)

        assert result is None
        reconcile_autoscaler.assert_called_once_with(
            "autoscaled-ep", "gco-inference", endpoint["spec"]
        )
        scale_deployment.assert_not_called()
        watchdog.assert_called_once_with(
            "autoscaled-ep",
            "gco-inference",
            ready_replicas,
            5,
            endpoint["spec"],
            endpoint,
        )
        mock_store.update_region_status.assert_called_once_with(
            "autoscaled-ep",
            "us-east-1",
            expected_state,
            replicas_ready=ready_replicas,
            replicas_desired=5,
            extra=None,
        )

    @pytest.mark.asyncio
    async def test_disabling_autoscaling_waits_for_old_owner_before_static_scale(
        self, monitor, mock_store
    ):
        from gco.services.inference_monitor import ResourceCleanupResult

        deployment = MagicMock()
        deployment.spec.replicas = 4
        deployment.status.ready_replicas = 2
        deployment.spec.template.spec.containers = [MagicMock(image="img:v1")]
        monitor.apps_v1.read_namespaced_deployment.return_value = deployment
        endpoint = {
            "endpoint_name": "disabled-ep",
            "desired_state": "running",
            "target_regions": ["us-east-1"],
            "spec": {
                "image": "img:v1",
                "replicas": 2,
                "autoscaling": {"enabled": False},
            },
        }
        pending = ResourceCleanupResult(
            pending=("hpa/disabled-ep",),
            resources_found=True,
        )

        with (
            patch.object(monitor, "_delete_autoscalers", return_value=pending) as cleanup,
            patch.object(monitor, "_scale_deployment") as scale_deployment,
        ):
            result = await monitor._reconcile_endpoint(endpoint)

        cleanup.assert_called_once_with(
            ("disabled-ep",),
            ("disabled-ep", "keda-hpa-disabled-ep"),
            "gco-inference",
        )
        scale_deployment.assert_not_called()
        assert result == {
            "action": "reconcile_autoscaler",
            "endpoint": "disabled-ep",
            "cleanup_complete": False,
        }
        mock_store.update_region_status.assert_called_once_with(
            "disabled-ep",
            "us-east-1",
            "updating",
            replicas_ready=2,
            replicas_desired=4,
        )

    # -- _reconcile_endpoint: update image --

    @pytest.mark.asyncio
    async def test_reconcile_updates_image_when_changed(self, monitor, mock_store):
        deployment = MagicMock()
        deployment.spec.replicas = 2
        deployment.status.ready_replicas = 2
        deployment.spec.template.spec.containers = [MagicMock(image="img:old")]
        monitor.apps_v1.read_namespaced_deployment.return_value = deployment

        endpoint = {
            "endpoint_name": "img-ep",
            "desired_state": "running",
            "target_regions": ["us-east-1"],
            "spec": {"image": "img:new", "replicas": 2},
            "namespace": "gco-inference",
        }
        result = await monitor._reconcile_endpoint(endpoint)
        assert result is not None
        assert result["action"] == "update_image"
        assert result["image"] == "img:new"

    # -- _reconcile_endpoint: cleanup when region removed --

    @pytest.mark.asyncio
    async def test_region_removal_retries_service_and_hpa_only_orphans_until_absent(
        self, monitor, mock_store
    ):
        """Region removal uses the same exhaustive asynchronous cleanup state machine."""
        present = {"value": True}

        def _delete_service(resource_name, *_args, **_kwargs):
            if resource_name == "removed-ep" and present["value"]:
                return MagicMock()
            raise ApiException(status=404)

        def _read_service(resource_name, *_args, **_kwargs):
            if resource_name == "removed-ep" and present["value"]:
                return MagicMock()
            raise ApiException(status=404)

        def _delete_hpa(resource_name, *_args, **_kwargs):
            if resource_name == "removed-ep" and present["value"]:
                return MagicMock()
            raise ApiException(status=404)

        def _read_hpa(resource_name, *_args, **_kwargs):
            if resource_name == "removed-ep" and present["value"]:
                return MagicMock()
            raise ApiException(status=404)

        endpoint = {
            "endpoint_name": "removed-ep",
            "lifecycle_id": "life-removed",
            "desired_state": "running",
            "target_regions": ["eu-west-1"],
            "cleanup_regions": ["us-east-1", "eu-west-1"],
            "region_generations": {
                "us-east-1": "remove-generation",
                "eu-west-1": "target-generation",
            },
            "region_status": {"us-east-1": {"state": "running"}},
            "spec": {"image": "img:v1"},
            "namespace": "gco-inference",
        }
        with (
            patch("gco.services.inference_monitor.client.AutoscalingV2Api") as mock_hpa_api,
            patch("gco.services.inference_monitor.client.CustomObjectsApi") as mock_custom_api,
        ):
            hpa = mock_hpa_api.return_value
            custom = mock_custom_api.return_value
            _configure_endpoint_cleanup_absent(monitor, hpa, custom)
            monitor.core_v1.delete_namespaced_service.side_effect = _delete_service
            monitor.core_v1.read_namespaced_service.side_effect = _read_service
            hpa.delete_namespaced_horizontal_pod_autoscaler.side_effect = _delete_hpa
            hpa.read_namespaced_horizontal_pod_autoscaler.side_effect = _read_hpa

            mock_store.update_region_status.return_value = True
            first = await monitor._reconcile_endpoint(endpoint)
            assert first == {
                "action": "cleanup",
                "endpoint": "removed-ep",
                "reason": "region_removed",
                "cleanup_complete": False,
            }
            mock_store.update_region_status.assert_called_once_with(
                "removed-ep",
                "us-east-1",
                "deleting",
                extra={"absence_observations": 0},
                expected_lifecycle_id="life-removed",
                expected_region_generation="remove-generation",
            )

            present["value"] = False
            endpoint["region_status"]["us-east-1"] = {
                "state": "deleting",
                "lifecycle_id": "life-removed",
                "region_generation": "remove-generation",
                "absence_observations": 0,
            }
            mock_store.reset_mock()
            mock_store.update_region_status.return_value = True
            second = await monitor._reconcile_endpoint(endpoint)
            assert second["cleanup_complete"] is False
            mock_store.update_region_status.assert_called_once_with(
                "removed-ep",
                "us-east-1",
                "deleting",
                extra={"absence_observations": 1},
                expected_lifecycle_id="life-removed",
                expected_region_generation="remove-generation",
            )

            endpoint["region_status"]["us-east-1"]["absence_observations"] = 1
            mock_store.reset_mock()
            mock_store.update_region_status.return_value = True
            third = await monitor._reconcile_endpoint(endpoint)

        assert third == {
            "action": "cleanup",
            "endpoint": "removed-ep",
            "reason": "region_removed",
            "cleanup_complete": True,
        }
        mock_store.update_region_status.assert_called_once_with(
            "removed-ep",
            "us-east-1",
            "deleted",
            extra={"absence_observations": 2},
            expected_lifecycle_id="life-removed",
            expected_region_generation="remove-generation",
        )
        monitor.apps_v1.delete_namespaced_deployment.assert_not_called()
        monitor.core_v1.delete_namespaced_service.assert_any_call(
            "removed-ep", "gco-inference", body=ANY, _request_timeout=30
        )
        hpa.delete_namespaced_horizontal_pod_autoscaler.assert_any_call(
            "removed-ep", "gco-inference", body=ANY, _request_timeout=30
        )

    # -- _reconcile_endpoint: stopped --

    @pytest.mark.asyncio
    async def test_reconcile_stops_autoscaled_endpoint_after_removing_autoscaler(
        self, monitor, mock_store
    ):
        deployment = MagicMock()
        deployment.spec.replicas = 2
        deployment.status.ready_replicas = 2
        monitor.apps_v1.read_namespaced_deployment.side_effect = _serve_only("stop-ep", deployment)
        endpoint = {
            "endpoint_name": "stop-ep",
            "desired_state": "stopped",
            "target_regions": ["us-east-1"],
            "spec": {
                "image": "img:v1",
                "autoscaling": {"enabled": True, "min_replicas": 1},
            },
            "namespace": "gco-inference",
        }
        events = []
        custom = MagicMock()
        hpa = MagicMock()
        custom.delete_namespaced_custom_object.side_effect = lambda **_kwargs: events.append(
            "scaledobject"
        )
        custom_reads: dict[str, int] = {}

        def read_scaled_object(**kwargs):
            name = kwargs["name"]
            custom_reads[name] = custom_reads.get(name, 0) + 1
            if custom_reads[name] == 1:
                return {"metadata": {"uid": f"uid-{name}", "resourceVersion": "1"}}
            raise ApiException(status=404)

        hpa_reads: dict[str, int] = {}

        def read_hpa(resource_name, *_args, **_kwargs):
            hpa_reads[resource_name] = hpa_reads.get(resource_name, 0) + 1
            if hpa_reads[resource_name] == 1:
                observed = MagicMock()
                observed.metadata.uid = f"uid-{resource_name}"
                observed.metadata.resource_version = "1"
                return observed
            raise ApiException(status=404)

        custom.get_namespaced_custom_object.side_effect = read_scaled_object
        hpa.delete_namespaced_horizontal_pod_autoscaler.side_effect = (
            lambda resource_name, *_args, **_kwargs: events.append(f"hpa:{resource_name}")
        )
        hpa.read_namespaced_horizontal_pod_autoscaler.side_effect = read_hpa
        monitor.apps_v1.patch_namespaced_deployment.side_effect = lambda *_args, **_kwargs: (
            events.append("scale")
        )

        with (
            patch("gco.services.inference_monitor.client.CustomObjectsApi", return_value=custom),
            patch("gco.services.inference_monitor.client.AutoscalingV2Api", return_value=hpa),
        ):
            result = await monitor._reconcile_endpoint(endpoint)

        assert result == {
            "action": "stop",
            "endpoint": "stop-ep",
            "cleanup_complete": True,
        }
        assert events == [
            "scaledobject",
            "scaledobject",
            "scaledobject",
            "hpa:stop-ep",
            "hpa:stop-ep-prefill",
            "hpa:stop-ep-decode",
            "hpa:keda-hpa-stop-ep",
            "hpa:keda-hpa-stop-ep-prefill",
            "hpa:keda-hpa-stop-ep-decode",
            "scale",
        ]
        monitor.apps_v1.patch_namespaced_deployment.assert_called_once_with(
            "stop-ep",
            "gco-inference",
            body={"spec": {"replicas": 0}},
            _request_timeout=30,
        )
        mock_store.update_region_status.assert_called_once_with(
            "stop-ep",
            "us-east-1",
            "stopped",
            replicas_ready=0,
            replicas_desired=0,
        )

    @pytest.mark.asyncio
    async def test_stop_waits_for_keda_generated_hpa_to_disappear(self, monitor, mock_store):
        deployment = MagicMock()
        deployment.spec.replicas = 2
        deployment.status.ready_replicas = 2
        monitor.apps_v1.read_namespaced_deployment.side_effect = _serve_only("stop-ep", deployment)
        endpoint = {
            "endpoint_name": "stop-ep",
            "desired_state": "stopped",
            "target_regions": ["us-east-1"],
            "spec": {"autoscaling": {"enabled": True}},
        }
        custom = MagicMock()
        hpa = MagicMock()
        custom.delete_namespaced_custom_object.side_effect = ApiException(status=404)
        custom.get_namespaced_custom_object.side_effect = ApiException(status=404)
        hpa.delete_namespaced_horizontal_pod_autoscaler.side_effect = ApiException(status=404)

        def _read_hpa(resource_name, *_args, **_kwargs):
            if resource_name == "keda-hpa-stop-ep":
                return MagicMock()
            raise ApiException(status=404)

        hpa.read_namespaced_horizontal_pod_autoscaler.side_effect = _read_hpa
        with (
            patch("gco.services.inference_monitor.client.CustomObjectsApi", return_value=custom),
            patch("gco.services.inference_monitor.client.AutoscalingV2Api", return_value=hpa),
        ):
            result = await monitor._reconcile_endpoint(endpoint)

        assert result == {
            "action": "stop",
            "endpoint": "stop-ep",
            "cleanup_complete": False,
        }
        monitor.apps_v1.patch_namespaced_deployment.assert_not_called()
        mock_store.update_region_status.assert_called_once_with(
            "stop-ep",
            "us-east-1",
            "stopping",
            replicas_ready=2,
            replicas_desired=2,
        )

    @pytest.mark.asyncio
    async def test_stop_surfaces_autoscaler_delete_failure_without_scaling(
        self, monitor, mock_store
    ):
        deployment = MagicMock()
        deployment.spec.replicas = 2
        deployment.status.ready_replicas = 1
        monitor.apps_v1.read_namespaced_deployment.side_effect = _serve_only("stop-ep", deployment)
        endpoint = {
            "endpoint_name": "stop-ep",
            "desired_state": "stopped",
            "target_regions": ["us-east-1"],
            "spec": {"autoscaling": {"enabled": True}},
        }
        custom = MagicMock()
        hpa = MagicMock()

        def _delete_scaled_object(**kwargs):
            if kwargs["name"] == "stop-ep":
                raise ApiException(status=500, reason="sensitive transport detail")
            raise ApiException(status=404)

        def _read_scaled_object(**kwargs):
            if kwargs["name"] == "stop-ep":
                return {"metadata": {"uid": "uid-stop", "resourceVersion": "1"}}
            raise ApiException(status=404)

        custom.delete_namespaced_custom_object.side_effect = _delete_scaled_object
        custom.get_namespaced_custom_object.side_effect = _read_scaled_object
        hpa.delete_namespaced_horizontal_pod_autoscaler.side_effect = ApiException(status=404)
        hpa.read_namespaced_horizontal_pod_autoscaler.side_effect = ApiException(status=404)

        with (
            patch("gco.services.inference_monitor.client.CustomObjectsApi", return_value=custom),
            patch("gco.services.inference_monitor.client.AutoscalingV2Api", return_value=hpa),
        ):
            result = await monitor._reconcile_endpoint(endpoint)

        assert result == {
            "action": "stop",
            "endpoint": "stop-ep",
            "cleanup_complete": False,
        }
        monitor.apps_v1.patch_namespaced_deployment.assert_not_called()
        status_call = mock_store.update_region_status.call_args
        assert status_call.args == ("stop-ep", "us-east-1", "stopping")
        assert status_call.kwargs["replicas_ready"] == 1
        assert status_call.kwargs["replicas_desired"] == 2
        assert status_call.kwargs["error"] == (
            "Endpoint cleanup could not be completed: "
            "delete scaledobject stop-ep failed (status 500)"
        )
        assert "sensitive" not in status_call.kwargs["error"]

    @staticmethod
    def _absent_autoscalers():
        custom = MagicMock()
        hpa = MagicMock()
        custom.get_namespaced_custom_object.side_effect = ApiException(status=404)
        hpa.read_namespaced_horizontal_pod_autoscaler.side_effect = ApiException(status=404)
        return (
            patch("gco.services.inference_monitor.client.CustomObjectsApi", return_value=custom),
            patch("gco.services.inference_monitor.client.AutoscalingV2Api", return_value=hpa),
        )

    @pytest.mark.asyncio
    async def test_stop_scales_the_canary_with_its_endpoint(self, monitor, mock_store):
        """A stopped classic endpoint's canary releases its GPUs too."""
        deployments = {}
        for deployment_name, replicas, ready in (("ep", 2, 2), ("ep-canary", 1, 1)):
            deployment = MagicMock()
            deployment.spec.replicas = replicas
            deployment.status.ready_replicas = ready
            deployments[deployment_name] = deployment

        def read_deployment(resource_name, *_args, **_kwargs):
            if resource_name in deployments:
                return deployments[resource_name]
            raise ApiException(status=404)

        monitor.apps_v1.read_namespaced_deployment.side_effect = read_deployment
        endpoint = {
            "endpoint_name": "ep",
            "desired_state": "stopped",
            "target_regions": ["us-east-1"],
            "spec": {"image": "img:v1", "canary": {"image": "img:v2", "weight": 10}},
        }
        custom_patch, hpa_patch = self._absent_autoscalers()

        with custom_patch, hpa_patch:
            result = await monitor._reconcile_endpoint(endpoint)

        assert result == {"action": "stop", "endpoint": "ep", "cleanup_complete": True}
        assert [
            (call_args.args[0], call_args.kwargs["body"])
            for call_args in monitor.apps_v1.patch_namespaced_deployment.call_args_list
        ] == [("ep", {"spec": {"replicas": 0}}), ("ep-canary", {"spec": {"replicas": 0}})]
        mock_store.update_region_status.assert_called_once_with(
            "ep", "us-east-1", "stopped", replicas_ready=0, replicas_desired=0
        )

    @pytest.mark.asyncio
    async def test_stopping_status_counts_the_canary_replicas(self, monitor, mock_store):
        deployments = {}
        for deployment_name, replicas, ready in (("ep", 2, 2), ("ep-canary", 1, 1)):
            deployment = MagicMock()
            deployment.spec.replicas = replicas
            deployment.status.ready_replicas = ready
            deployments[deployment_name] = deployment
        monitor.apps_v1.read_namespaced_deployment.side_effect = (
            lambda resource_name, *_args, **_kwargs: deployments[resource_name]
        )
        monitor._delete_autoscalers = MagicMock(
            return_value=ResourceCleanupResult(pending=("hpa/ep",))
        )

        await monitor._reconcile_endpoint(
            {
                "endpoint_name": "ep",
                "desired_state": "stopped",
                "target_regions": ["us-east-1"],
                "spec": {"image": "img:v1"},
            }
        )

        mock_store.update_region_status.assert_called_once_with(
            "ep", "us-east-1", "stopping", replicas_ready=3, replicas_desired=3
        )

    @pytest.mark.asyncio
    async def test_stop_leaves_another_endpoint_named_like_the_canary_alone(
        self, monitor, mock_store
    ):
        primary = MagicMock()
        primary.spec.replicas = 1
        primary.status.ready_replicas = 1

        def get_deployment(resource_name, _namespace):
            if resource_name == "ep-canary":
                raise ForeignEndpointResourceError("belongs to endpoint ep-canary")
            return primary

        monitor._get_deployment = MagicMock(side_effect=get_deployment)
        custom_patch, hpa_patch = self._absent_autoscalers()

        with custom_patch, hpa_patch:
            await monitor._reconcile_endpoint(
                {
                    "endpoint_name": "ep",
                    "desired_state": "stopped",
                    "target_regions": ["us-east-1"],
                    "spec": {"image": "img:v1"},
                }
            )

        assert [
            call_args.args[0]
            for call_args in monitor.apps_v1.patch_namespaced_deployment.call_args_list
        ] == ["ep"]

    # -- _reconcile_endpoint: deleted --

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "spec",
        [{}, {"autoscaling": {"enabled": False}}],
        ids=("removed-block", "disabled-block"),
    )
    async def test_stop_removes_stale_owners_when_autoscaling_is_not_enabled(
        self, monitor, mock_store, spec
    ):
        deployment = MagicMock()
        deployment.spec.replicas = 2
        deployment.status.ready_replicas = 1
        monitor.apps_v1.read_namespaced_deployment.side_effect = _serve_only(
            "stale-owner", deployment
        )
        endpoint = {
            "endpoint_name": "stale-owner",
            "desired_state": "stopped",
            "target_regions": ["us-east-1"],
            "spec": spec,
        }
        custom = MagicMock()
        hpa = MagicMock()
        custom.delete_namespaced_custom_object.side_effect = ApiException(status=404)
        custom.get_namespaced_custom_object.side_effect = ApiException(status=404)
        hpa.delete_namespaced_horizontal_pod_autoscaler.side_effect = ApiException(status=404)
        hpa.read_namespaced_horizontal_pod_autoscaler.side_effect = ApiException(status=404)

        with (
            patch("gco.services.inference_monitor.client.CustomObjectsApi", return_value=custom),
            patch("gco.services.inference_monitor.client.AutoscalingV2Api", return_value=hpa),
        ):
            result = await monitor._reconcile_endpoint(endpoint)

        assert result == {
            "action": "stop",
            "endpoint": "stale-owner",
            "cleanup_complete": True,
        }
        assert len(custom.get_namespaced_custom_object.call_args_list) == 3
        assert len(hpa.read_namespaced_horizontal_pod_autoscaler.call_args_list) == 6
        assert custom.delete_namespaced_custom_object.call_args_list == []
        assert hpa.delete_namespaced_horizontal_pod_autoscaler.call_args_list == []
        monitor.apps_v1.patch_namespaced_deployment.assert_called_once()

    @pytest.mark.asyncio
    async def test_stop_scales_every_mooncake_role_only_after_owner_absence(
        self, monitor, mock_store
    ):
        deployments = {}
        for role_name, replicas in (
            ("split-prefill", 2),
            ("split-decode", 3),
            ("split-proxy", 1),
        ):
            deployment = MagicMock()
            deployment.spec.replicas = replicas
            deployment.status.ready_replicas = replicas
            deployments[role_name] = deployment

        def read_deployment(resource_name, *_args, **_kwargs):
            if resource_name in deployments:
                return deployments[resource_name]
            raise ApiException(status=404)

        monitor.apps_v1.read_namespaced_deployment.side_effect = read_deployment
        endpoint = {
            "endpoint_name": "split",
            "desired_state": "stopped",
            "target_regions": ["us-east-1"],
            "spec": {
                "mooncake": {
                    "mode": "disaggregated",
                    "autoscaling": {"enabled": False},
                }
            },
        }
        custom = MagicMock()
        hpa = MagicMock()
        custom.delete_namespaced_custom_object.side_effect = ApiException(status=404)
        custom.get_namespaced_custom_object.side_effect = ApiException(status=404)
        hpa.delete_namespaced_horizontal_pod_autoscaler.side_effect = ApiException(status=404)
        hpa.read_namespaced_horizontal_pod_autoscaler.side_effect = ApiException(status=404)

        with (
            patch("gco.services.inference_monitor.client.CustomObjectsApi", return_value=custom),
            patch("gco.services.inference_monitor.client.AutoscalingV2Api", return_value=hpa),
        ):
            result = await monitor._reconcile_endpoint(endpoint)

        assert result and result["cleanup_complete"] is True
        scaled = {
            call_args.args[0]
            for call_args in monitor.apps_v1.patch_namespaced_deployment.call_args_list
        }
        assert scaled == {"split-prefill", "split-decode", "split-proxy"}

    @pytest.mark.asyncio
    async def test_reconcile_deletes_endpoint(self, monitor, mock_store):
        monitor.apps_v1.read_namespaced_deployment.return_value = MagicMock()
        endpoint = {
            "endpoint_name": "del-ep",
            "lifecycle_id": "life-del",
            "desired_state": "deleted",
            "target_regions": ["us-east-1"],
            "cleanup_regions": ["us-east-1"],
            "deletion_regions": ["us-east-1"],
            "deletion_generation": "delete-del",
            "region_status": {},
            "spec": {"image": "img:v1"},
            "namespace": "gco-inference",
        }
        with (
            patch("gco.services.inference_monitor.client.AutoscalingV2Api"),
            patch("gco.services.inference_monitor.client.CustomObjectsApi"),
        ):
            result = await monitor._reconcile_endpoint(endpoint)
        assert result is not None
        assert result["action"] == "delete"

    # -- reconcile: processes multiple endpoints --

    @pytest.mark.asyncio
    async def test_reconcile_processes_multiple_endpoints(self, monitor, mock_store):
        from kubernetes.client.rest import ApiException

        mock_store.list_endpoints.return_value = [
            {
                "endpoint_name": "ep-1",
                "desired_state": "deploying",
                "target_regions": ["us-east-1"],
                "spec": {"image": "img:v1"},
                "namespace": "gco-inference",
            },
            {
                "endpoint_name": "ep-2",
                "desired_state": "deploying",
                "target_regions": ["us-east-1"],
                "spec": {"image": "img:v2"},
                "namespace": "gco-inference",
            },
        ]
        monitor.apps_v1.read_namespaced_deployment.side_effect = ApiException(status=404)

        actions = await monitor.reconcile()
        assert len(actions) == 2
        assert all(a["action"] == "create" for a in actions)

    # -- reconcile: handles per-endpoint errors --

    @pytest.mark.asyncio
    async def test_reconcile_handles_per_endpoint_error(self, monitor, mock_store):
        mock_store.list_endpoints.return_value = [
            {
                "endpoint_name": "bad-ep",
                "desired_state": "deploying",
                "target_regions": ["us-east-1"],
                "spec": {},  # missing image will cause error
                "namespace": "gco-inference",
            },
        ]
        from kubernetes.client.rest import ApiException

        monitor.apps_v1.read_namespaced_deployment.side_effect = ApiException(status=404)
        monitor.apps_v1.create_namespaced_deployment.side_effect = Exception("boom")

        actions = await monitor.reconcile()
        # Error is caught, not propagated
        assert actions == []
        mock_store.update_region_status.assert_called()

    # -- get_metrics --

    def test_get_metrics(self, monitor):
        metrics = monitor.get_metrics()
        assert metrics["cluster_id"] == "test-cluster"
        assert metrics["region"] == "us-east-1"
        assert metrics["running"] is False
        assert metrics["reconcile_count"] == 0
        assert metrics["errors_count"] == 0

    # -- create_inference_monitor_from_env --

    def test_create_inference_monitor_from_env(self):
        with (
            patch.dict(
                "os.environ",
                {
                    "CLUSTER_NAME": "env-cluster",
                    "REGION": "ap-southeast-1",
                    "INFERENCE_NAMESPACE": "custom-ns",
                    "RECONCILE_INTERVAL_SECONDS": "30",
                },
            ),
            patch("gco.services.inference_monitor.config.load_incluster_config"),
            patch("gco.services.inference_monitor.client.AppsV1Api"),
            patch("gco.services.inference_monitor.client.CoreV1Api"),
            patch("gco.services.inference_monitor.client.NetworkingV1Api"),
            patch("gco.services.inference_monitor.InferenceEndpointStore"),
        ):
            from gco.services.inference_monitor import create_inference_monitor_from_env

            m = create_inference_monitor_from_env()
            assert m.cluster_id == "env-cluster"
            assert m.region == "ap-southeast-1"
            assert m.namespace == "custom-ns"
            assert m.reconcile_interval == 30

    # -- accelerator support --

    @pytest.mark.asyncio
    async def test_reconcile_neuron_accelerator_creates_neuron_resources(self, monitor, mock_store):
        """Test that accelerator=neuron uses aws.amazon.com/neuron resources."""
        from kubernetes.client.rest import ApiException

        monitor.apps_v1.read_namespaced_deployment.side_effect = ApiException(status=404)
        endpoint = {
            "endpoint_name": "neuron-ep",
            "desired_state": "deploying",
            "target_regions": ["us-east-1"],
            "spec": {
                "image": "public.ecr.aws/neuron/my-model:latest",
                "replicas": 1,
                "gpu_count": 1,
                "accelerator": "neuron",
            },
            "namespace": "gco-inference",
        }
        result = await monitor._reconcile_endpoint(endpoint)
        assert result is not None
        assert result["action"] == "create"

        # Verify the deployment was created with Neuron resources
        call_args = monitor.apps_v1.create_namespaced_deployment.call_args
        deployment = call_args.args[1] if call_args.args else call_args.kwargs.get("body")
        pod_spec = deployment.spec.template.spec

        # Check tolerations include Neuron taint
        taint_keys = [t.key for t in pod_spec.tolerations]
        assert "aws.amazon.com/neuron" in taint_keys
        assert "nvidia.com/gpu" not in taint_keys

        # Check container resources use Neuron device
        container = pod_spec.containers[0]
        assert "aws.amazon.com/neuron" in container.resources.limits
        assert "nvidia.com/gpu" not in container.resources.limits

    @pytest.mark.asyncio
    async def test_reconcile_default_accelerator_uses_nvidia(self, monitor, mock_store):
        """Test that default (no accelerator field) uses nvidia.com/gpu resources."""
        from kubernetes.client.rest import ApiException

        monitor.apps_v1.read_namespaced_deployment.side_effect = ApiException(status=404)
        endpoint = {
            "endpoint_name": "gpu-ep",
            "desired_state": "deploying",
            "target_regions": ["us-east-1"],
            "spec": {
                "image": "vllm/vllm-openai:v0.22.0",
                "replicas": 1,
                "gpu_count": 1,
            },
            "namespace": "gco-inference",
        }
        result = await monitor._reconcile_endpoint(endpoint)
        assert result is not None
        assert result["action"] == "create"

        call_args = monitor.apps_v1.create_namespaced_deployment.call_args
        deployment = call_args.args[1] if call_args.args else call_args.kwargs.get("body")
        pod_spec = deployment.spec.template.spec

        # Check tolerations include NVIDIA taint
        taint_keys = [t.key for t in pod_spec.tolerations]
        assert "nvidia.com/gpu" in taint_keys
        assert "aws.amazon.com/neuron" not in taint_keys

        # Check container resources use NVIDIA GPU
        container = pod_spec.containers[0]
        assert "nvidia.com/gpu" in container.resources.limits
        assert "aws.amazon.com/neuron" not in container.resources.limits


# =============================================================================
# InferenceManager Tests (CLI)
# =============================================================================


class TestInferenceManager:
    """Tests for InferenceManager CLI layer."""

    @pytest.fixture
    def mock_config(self):
        config = MagicMock()
        config.global_region = "us-east-2"
        return config

    @pytest.fixture
    def mock_aws_client(self):
        return MagicMock()

    @pytest.fixture
    def mock_store_instance(self):
        store = MagicMock()
        store.ensure_lifecycle_metadata.side_effect = lambda endpoint: {
            **endpoint,
            "lifecycle_id": endpoint.get("lifecycle_id", "life-test"),
            "updated_at": endpoint.get("updated_at", "snapshot"),
        }
        return store

    @pytest.fixture
    def manager(self, mock_config, mock_aws_client, mock_store_instance):
        with (
            patch("cli.inference.get_aws_client", return_value=mock_aws_client),
            patch("cli.inference.get_config", return_value=mock_config),
        ):
            from cli.inference import InferenceManager

            mgr = InferenceManager(config=mock_config)
            mgr._aws_client = mock_aws_client
        # Patch _get_store to return our mock
        mgr._get_store = MagicMock(return_value=mock_store_instance)
        return mgr

    # -- deploy --

    def test_deploy_with_explicit_regions(self, manager, mock_store_instance):
        mock_store_instance.create_endpoint.return_value = {"endpoint_name": "ep1"}
        result = manager.deploy(
            endpoint_name="ep1",
            image="img:v1",
            target_regions=["us-east-1", "us-west-2"],
        )
        assert result["endpoint_name"] == "ep1"
        mock_store_instance.create_endpoint.assert_called_once()
        call_kwargs = mock_store_instance.create_endpoint.call_args
        assert call_kwargs.kwargs["target_regions"] == ["us-east-1", "us-west-2"]

    def test_deploy_auto_discovers_regions(self, manager, mock_aws_client, mock_store_instance):
        mock_aws_client.discover_regional_stacks.return_value = {
            "us-east-1": {},
            "eu-west-1": {},
        }
        mock_store_instance.create_endpoint.return_value = {"endpoint_name": "ep2"}
        result = manager.deploy(endpoint_name="ep2", image="img:v1")
        assert result["endpoint_name"] == "ep2"
        call_kwargs = mock_store_instance.create_endpoint.call_args
        regions = call_kwargs.kwargs["target_regions"]
        assert set(regions) == {"us-east-1", "eu-west-1"}

    def test_deploy_no_regions_raises(self, manager, mock_aws_client):
        mock_aws_client.discover_regional_stacks.return_value = {}
        with pytest.raises(ValueError, match="No deployed regions"):
            manager.deploy(endpoint_name="ep3", image="img:v1")

    # -- list_endpoints --

    def test_list_endpoints(self, manager, mock_store_instance):
        mock_store_instance.list_endpoints.return_value = [{"endpoint_name": "a"}]
        result = manager.list_endpoints(desired_state="running", region="us-east-1")
        assert len(result) == 1
        mock_store_instance.list_endpoints.assert_called_once_with(
            desired_state="running", target_region="us-east-1"
        )

    # -- get_endpoint --

    def test_get_endpoint_found(self, manager, mock_store_instance):
        mock_store_instance.get_endpoint.return_value = {"endpoint_name": "ep"}
        assert manager.get_endpoint("ep") == {"endpoint_name": "ep"}
        mock_store_instance.get_endpoint.assert_called_once_with("ep")

    def test_get_endpoint_not_found(self, manager, mock_store_instance):
        mock_store_instance.get_endpoint.return_value = None
        assert manager.get_endpoint("nope") is None

    # -- scale --

    def test_scale_success(self, manager, mock_store_instance):
        mock_store_instance.get_endpoint.return_value = {
            "endpoint_name": "ep",
            "lifecycle_id": "life-scale",
            "spec": {"replicas": 1},
        }
        mock_store_instance.scale_endpoint.return_value = {"endpoint_name": "ep"}
        result = manager.scale("ep", 5)
        assert result is not None
        mock_store_instance.scale_endpoint.assert_called_once_with(
            "ep", 5, expected_lifecycle_id="life-scale"
        )

    def test_scale_not_found(self, manager, mock_store_instance):
        mock_store_instance.get_endpoint.return_value = None
        assert manager.scale("ghost", 3) is None
        mock_store_instance.scale_endpoint.assert_not_called()

    def test_scale_rejects_autoscaled_endpoint(self, manager, mock_store_instance):
        mock_store_instance.get_endpoint.return_value = {
            "endpoint_name": "ep",
            "lifecycle_id": "life-scale",
            "spec": {"autoscaling": {"enabled": True}},
        }
        with pytest.raises(ValueError, match=r"autoscaled.*min/max"):
            manager.scale("ep", 5)
        mock_store_instance.scale_endpoint.assert_not_called()

    @pytest.mark.parametrize("mooncake", [{}, {"mode": "store"}])
    def test_scale_rejects_every_mooncake_spec(self, manager, mock_store_instance, mooncake):
        mock_store_instance.get_endpoint.return_value = {
            "endpoint_name": "ep",
            "lifecycle_id": "life-scale",
            "desired_state": "running",
            "spec": {"mooncake": mooncake},
        }
        with pytest.raises(ValueError, match="gco inference set-topology"):
            manager.scale("ep", 5)
        mock_store_instance.scale_endpoint.assert_not_called()

    def test_scale_rejects_deleted_endpoint(self, manager, mock_store_instance):
        mock_store_instance.get_endpoint.return_value = {
            "endpoint_name": "ep",
            "lifecycle_id": "life-scale",
            "desired_state": "deleted",
            "spec": {"replicas": 1},
        }
        with pytest.raises(ValueError, match=r"deleted.*redeploy"):
            manager.scale("ep", 5)
        mock_store_instance.scale_endpoint.assert_not_called()

    # -- stop --

    def test_stop_success(self, manager, mock_store_instance):
        mock_store_instance.get_endpoint.return_value = {
            "endpoint_name": "ep",
            "desired_state": "running",
            "lifecycle_id": "life-stop",
        }
        mock_store_instance.update_desired_state.return_value = {"desired_state": "stopped"}
        result = manager.stop("ep")
        assert result is not None
        mock_store_instance.update_desired_state.assert_called_once_with(
            "ep", "stopped", expected_lifecycle_id="life-stop"
        )

    def test_stop_not_found(self, manager, mock_store_instance):
        mock_store_instance.get_endpoint.return_value = None
        assert manager.stop("ghost") is None

    def test_stop_rejects_deleted_endpoint(self, manager, mock_store_instance):
        mock_store_instance.get_endpoint.return_value = {
            "endpoint_name": "ep",
            "lifecycle_id": "life-stop",
            "desired_state": "deleted",
        }
        with pytest.raises(ValueError, match=r"deleted.*redeploy"):
            manager.stop("ep")
        mock_store_instance.update_desired_state.assert_not_called()

    # -- start --

    def test_start_success(self, manager, mock_store_instance):
        mock_store_instance.start_endpoint.return_value = {"desired_state": "running"}
        result = manager.start("ep")
        assert result is not None
        mock_store_instance.start_endpoint.assert_called_once_with("ep")

    def test_start_not_found(self, manager, mock_store_instance):
        mock_store_instance.start_endpoint.return_value = None
        assert manager.start("ghost") is None

    # -- delete --

    def test_delete_success(self, manager, mock_store_instance):
        endpoint = {
            "endpoint_name": "ep",
            "lifecycle_id": "life-1",
            "target_regions": ["us-east-1"],
            "cleanup_regions": ["us-east-1"],
            "region_generations": {"us-east-1": "region-1"},
            "updated_at": "before",
        }
        mock_store_instance.get_endpoint.return_value = endpoint
        mock_store_instance.ensure_lifecycle_metadata.return_value = endpoint
        mock_store_instance.update_desired_state.return_value = {"desired_state": "deleted"}
        result = manager.delete("ep")
        assert result is not None
        mock_store_instance.update_desired_state.assert_called_once_with(
            "ep", "deleted", expected_lifecycle_id="life-1"
        )

    def test_delete_not_found(self, manager, mock_store_instance):
        mock_store_instance.get_endpoint.return_value = None
        assert manager.delete("ghost") is None

    # -- update_image --

    def test_update_image_success(self, manager, mock_store_instance):
        original_spec = {
            "image": "old:v1",
            "replicas": 2,
            "region_image_uris": {"us-east-1": "regional-old:v1"},
            "env": {"MODEL_REVISION": "stable"},
        }
        mock_store_instance.get_endpoint.return_value = {"spec": original_spec}
        mock_store_instance.update_spec.return_value = {"endpoint_name": "ep"}

        result = manager.update_image("ep", " new:v2 ")

        assert result is not None
        submitted_spec = mock_store_instance.update_spec.call_args.args[1]
        assert submitted_spec["image"] == "new:v2"
        assert "region_image_uris" not in submitted_spec
        assert submitted_spec is not original_spec
        assert submitted_spec["env"] is not original_spec["env"]
        assert original_spec["image"] == "old:v1"
        assert "region_image_uris" in original_spec

    @pytest.mark.parametrize("image", [None, "", "   ", 123])
    def test_update_image_rejects_invalid_image(self, manager, mock_store_instance, image):
        with pytest.raises(ValueError, match="Image must be a non-empty string"):
            manager.update_image("ep", image)

        mock_store_instance.get_endpoint.assert_not_called()
        mock_store_instance.update_spec.assert_not_called()

    def test_update_image_not_found(self, manager, mock_store_instance):
        mock_store_instance.get_endpoint.return_value = None
        assert manager.update_image("ghost", "img:v1") is None

    def test_update_image_rejects_deleted_endpoint(self, manager, mock_store_instance):
        mock_store_instance.get_endpoint.return_value = {
            "endpoint_name": "ep",
            "lifecycle_id": "life-update",
            "desired_state": "deleted",
            "spec": {"image": "old:v1"},
        }
        with pytest.raises(ValueError, match=r"deleted.*redeploy"):
            manager.update_image("ep", "new:v2")
        mock_store_instance.update_spec.assert_not_called()

    def test_deploy_with_extra_args(self, manager, mock_store_instance):
        mock_store_instance.create_endpoint.return_value = {"endpoint_name": "ep1"}
        result = manager.deploy(
            endpoint_name="ep1",
            image="vllm/vllm-openai:v0.22.0",
            target_regions=["us-east-1"],
            extra_args=["--kv-transfer-config", '{"kv_connector":"P2pNcclConnector"}'],
        )
        assert result["endpoint_name"] == "ep1"
        call_kwargs = mock_store_instance.create_endpoint.call_args.kwargs
        assert call_kwargs["spec"]["args"] == [
            "--kv-transfer-config",
            '{"kv_connector":"P2pNcclConnector"}',
        ]

    def test_deploy_without_extra_args_has_no_args_key(self, manager, mock_store_instance):
        mock_store_instance.create_endpoint.return_value = {"endpoint_name": "ep1"}
        manager.deploy(
            endpoint_name="ep1",
            image="vllm/vllm-openai:v0.22.0",
            target_regions=["us-east-1"],
        )
        call_kwargs = mock_store_instance.create_endpoint.call_args.kwargs
        assert "args" not in call_kwargs["spec"]

    def test_deploy_with_neuron_accelerator(self, manager, mock_store_instance):
        """Test that --accelerator neuron sets the accelerator field in the spec."""
        mock_store_instance.create_endpoint.return_value = {"endpoint_name": "ep1"}
        result = manager.deploy(
            endpoint_name="ep1",
            image="public.ecr.aws/neuron/my-model:latest",
            target_regions=["us-east-1"],
            accelerator="neuron",
        )
        assert result["endpoint_name"] == "ep1"
        call_kwargs = mock_store_instance.create_endpoint.call_args.kwargs
        assert call_kwargs["spec"]["accelerator"] == "neuron"

    def test_deploy_with_nvidia_accelerator_omits_field(self, manager, mock_store_instance):
        """Test that --accelerator nvidia (default) does not set the accelerator field."""
        mock_store_instance.create_endpoint.return_value = {"endpoint_name": "ep1"}
        manager.deploy(
            endpoint_name="ep1",
            image="vllm/vllm-openai:v0.22.0",
            target_regions=["us-east-1"],
            accelerator="nvidia",
        )
        call_kwargs = mock_store_instance.create_endpoint.call_args.kwargs
        assert "accelerator" not in call_kwargs["spec"]

    def test_deploy_default_accelerator_is_nvidia(self, manager, mock_store_instance):
        """Test that the default accelerator is nvidia (no accelerator field in spec)."""
        mock_store_instance.create_endpoint.return_value = {"endpoint_name": "ep1"}
        manager.deploy(
            endpoint_name="ep1",
            image="vllm/vllm-openai:v0.22.0",
            target_regions=["us-east-1"],
        )
        call_kwargs = mock_store_instance.create_endpoint.call_args.kwargs
        assert "accelerator" not in call_kwargs["spec"]

    def test_deploy_with_node_selector(self, manager, mock_store_instance):
        """Test that --node-selector passes through to the spec."""
        mock_store_instance.create_endpoint.return_value = {"endpoint_name": "ep1"}
        result = manager.deploy(
            endpoint_name="ep1",
            image="vllm/vllm-openai:v0.22.0",
            target_regions=["us-east-1"],
            node_selector={"eks.amazonaws.com/instance-family": "inf2"},
        )
        assert result["endpoint_name"] == "ep1"
        call_kwargs = mock_store_instance.create_endpoint.call_args.kwargs
        assert call_kwargs["spec"]["node_selector"] == {"eks.amazonaws.com/instance-family": "inf2"}

    def test_deploy_without_node_selector_omits_field(self, manager, mock_store_instance):
        """Test that no --node-selector omits the field from spec."""
        mock_store_instance.create_endpoint.return_value = {"endpoint_name": "ep1"}
        manager.deploy(
            endpoint_name="ep1",
            image="vllm/vllm-openai:v0.22.0",
            target_regions=["us-east-1"],
        )
        call_kwargs = mock_store_instance.create_endpoint.call_args.kwargs
        assert "node_selector" not in call_kwargs["spec"]

    # -- per-region image URI rewrite --

    def test_inference_deploy_rewrites_ecr_uri_to_local_region(self, manager, mock_store_instance):
        """ECR URIs are rewritten per-target-region into a region_image_uris map."""
        mock_store_instance.create_endpoint.return_value = {"endpoint_name": "ep1"}
        src = "123456789012.dkr.ecr.us-east-1.amazonaws.com/gco/foo:v1"
        manager.deploy(
            endpoint_name="ep1",
            image=src,
            target_regions=["us-west-2", "eu-west-1"],
        )
        call_kwargs = mock_store_instance.create_endpoint.call_args.kwargs
        spec = call_kwargs["spec"]
        # The flat ``image`` field is preserved as-is (the source URI).
        assert spec["image"] == src
        # And the per-region map gets each region's local replica URI.
        region_map = spec["region_image_uris"]
        assert region_map["us-west-2"] == "123456789012.dkr.ecr.us-west-2.amazonaws.com/gco/foo:v1"
        assert region_map["eu-west-1"] == "123456789012.dkr.ecr.eu-west-1.amazonaws.com/gco/foo:v1"

    def test_inference_deploy_no_rewrite_flag_keeps_original_uri(
        self, manager, mock_store_instance
    ):
        """``rewrite_image=False`` writes the URI verbatim to every region."""
        mock_store_instance.create_endpoint.return_value = {"endpoint_name": "ep1"}
        src = "123456789012.dkr.ecr.us-east-1.amazonaws.com/gco/foo:v1"
        manager.deploy(
            endpoint_name="ep1",
            image=src,
            target_regions=["us-west-2"],
            rewrite_image=False,
        )
        call_kwargs = mock_store_instance.create_endpoint.call_args.kwargs
        spec = call_kwargs["spec"]
        assert spec["image"] == src
        # No per-region map when rewrite is disabled.
        assert "region_image_uris" not in spec

    def test_inference_deploy_no_rewrite_for_non_ecr_uri(self, manager, mock_store_instance):
        """Non-ECR refs (Docker Hub, GHCR, etc.) never produce a region map."""
        mock_store_instance.create_endpoint.return_value = {"endpoint_name": "ep1"}
        manager.deploy(
            endpoint_name="ep1",
            image="vllm/vllm-openai:v0.8.0",
            target_regions=["us-west-2", "eu-west-1"],
        )
        call_kwargs = mock_store_instance.create_endpoint.call_args.kwargs
        spec = call_kwargs["spec"]
        assert spec["image"] == "vllm/vllm-openai:v0.8.0"
        # The rewrite helper is identity for non-ECR refs, so the map
        # would be all-equal-to-image and the deploy() helper drops it.
        assert "region_image_uris" not in spec
