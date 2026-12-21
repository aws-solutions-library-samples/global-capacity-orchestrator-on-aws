"""The backend-aware Region picker. `cli/capacity/backends.py` against real
botocore clients behind `Stubber`: the HyperPod read (the stack publishing no
cluster, unreadable outputs as a missing `cluster` signal rather than absence,
the described cluster's instance groups with their GPU pool from a per-type
lookup an `ml.*` pattern gates, health as `InService` with every group at
target, a denied describe) and the PCS read (two pages of node groups with the
login group skipped by id and by name, each compute group's scaling bounds,
instance types and purchase option (On-Demand when PCS names none) with its
headroom never negative, the launched instances counted per group through PCS's tag
across EC2 pages with untagged and login instances ignored, Slurm's
pending/running jobs and idle nodes from the API's status document, and each
source — cluster, node groups or EC2, Slurm, the PCS client itself — failing on
its own as a named signal). `cli/capacity/placement.py`: a plain manifest as
`eks`, the Kueue queue label and the node selector as HyperPod routing with the
first routed manifest deciding, `nvidia.com/gpu` limits-or-requests summed
across containers with TrainJob `numNodes` weighting and unparsable quantities
as zero, non-mapping documents skipped. `MultiRegionCapacityChecker`: an
unknown backend refused by every entry point, the EKS read attaching nothing,
the HyperPod and PCS reads handed the stack outputs (or `None` when
CloudFormation failed), the session's client factory, the per-Region EC2-twin
GPU lookup (one call per type) and the API's
`/api/v1/slurm/status?backend=pcs` and `/api/v1/slurm/nodes?backend=pcs`;
the PCS headroom and idle rules (only `ACTIVE` node groups add headroom, a
`maxInstanceCount` that cannot be read is unknown headroom and the `nodes`
signal rather than zero, an idle node is `IDLE` with no blocking flag such as
`POWERED_DOWN` or `DRAIN`, an unreadable node list the `slurm` signal once);
the shape-aware PCS ranking (`--instance-type` and `--gpu-count` counting only
matching node groups' headroom, the instances the GPUs need, an unknown GPU
count or maximum, an unrelated group's unknown maximum not penalising the
shape, the type matched case-insensitively, a Region with no matching group
left out, `of unknown` for an inactive group's unknown maximum); the HyperPod
ranking (healthy fitting
clusters with an empty queue first, 1000 per unhealthy cluster / too-small pool
/ unreadable cluster / missing queue signal, ties on pool then nodes then name,
`--instance-type` keeping only matching groups with an unreadable cluster kept,
every reason string, `NoEligibleRegionError` naming each left-out Region and
the sweep errors); the PCS ranking (ACTIVE clusters with room and no pending
Slurm jobs first, the EKS queue ignored, 500 for a cluster at its maximum with
no idle node, 1000 per non-ACTIVE cluster or unreadable source, ties on
headroom then idle nodes then name, every reason string, the refusal; then the
EC2 launch outlook added to the score, a poor one weighing as much as 25 pending
jobs, the reason naming the Region it passed, an unknown one costing nothing,
and no capacity checker built when no Region needs a launch). The
surfaces through `CliRunner`: `recommend-region --backend hyperpod` and
`--backend pcs` with `--verbose` listing each backend's signals (for PCS the
outlook, what it rests on and what was not known) and the ineligible Regions,
`-o json` carrying the outlook, an unknown backend and a refusal, `submit-sqs
--auto-region` following a HyperPod-routed manifest and stopping on a refusal
(in `test_cli_jobs_policy.py`), `gco slurm submit --auto-region` picking a PCS
Region and submitting there with `backend=pcs`, an explicit `--region` winning,
`--backend slinky` refused, a refusal stopping the submit; and the MCP
`recommend_region` tool's `--backend`.

``cli/capacity/backends.py`` reads one Region's HyperPod cluster (SageMaker)
and PCS cluster (PCS, EC2, the regional API's Slurm status) against real
botocore clients behind ``Stubber``; ``cli/capacity/manifest_placement.py``
reads what a manifest asks for; ``MultiRegionCapacityChecker`` ranks the
Regions that run the backend and refuses to pick when none does. The CLI
surfaces (``recommend-region --backend``, ``submit-sqs --auto-region`` on a
HyperPod-routed manifest, ``slurm submit --auto-region``) and the MCP
``recommend_region`` tool are driven through ``CliRunner`` with the checker
faked.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.stub import ANY, Stubber
from click.testing import CliRunner

from cli.aws_client import RegionalStack
from cli.capacity import backends, placement
from cli.capacity.backends import (
    BACKEND_EKS,
    BACKEND_HYPERPOD,
    BACKEND_PCS,
    HyperpodCapacity,
    HyperpodInstanceGroup,
    NoEligibleRegionError,
    PcsCapacity,
    PcsNodeGroup,
    ec2_equivalent,
    hyperpod_capacity,
    ml_instance_type,
    pcs_capacity,
    sum_gpus,
)
from cli.capacity.multi_region import MultiRegionCapacityChecker, RegionCapacity
from cli.config import GCOConfig
from cli.main import cli

_REGION = "us-east-1"
_STACK = "gco-us-east-1"
_HP_CLUSTER = "gco-hyperpod"
_PCS_CLUSTER = "pcs_0123456789abcdef"
_LOGIN_GROUP = "pcs_login00000000"
_CPU_GROUP = "pcs_cpu0000000000"
_GPU_GROUP = "pcs_gpu0000000000"
_NOW = datetime(2026, 10, 1, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Stubbed clients
# ---------------------------------------------------------------------------


class _Clients:
    """Real botocore clients behind Stubber, handed out by a client_factory."""

    def __init__(self, *services: str) -> None:
        kwargs = {
            "region_name": _REGION,
            "aws_access_key_id": "testing",
            "aws_secret_access_key": "testing",  # nosec B106  # fake credentials for stubbed clients
        }
        self.clients = {service: boto3.client(service, **kwargs) for service in services}
        self.stubs = {service: Stubber(client) for service, client in self.clients.items()}
        self.requested: list[str] = []

    def factory(self, service: str, *, region_name: str) -> Any:
        assert region_name == _REGION
        self.requested.append(service)
        return self.clients[service]

    def __getitem__(self, service: str) -> Stubber:
        return self.stubs[service]


def _stubbed(*services: str) -> Iterator[_Clients]:
    stubbed = _Clients(*services)
    for stub in stubbed.stubs.values():
        stub.activate()
    yield stubbed
    for stub in stubbed.stubs.values():
        stub.assert_no_pending_responses()
        stub.deactivate()


@pytest.fixture
def sagemaker_clients() -> Iterator[_Clients]:
    yield from _stubbed("sagemaker")


@pytest.fixture
def pcs_clients() -> Iterator[_Clients]:
    yield from _stubbed("pcs", "ec2")


def _group(
    name: str, instance_type: str, current: int, target: int, status: str = "InService"
) -> dict[str, Any]:
    return {
        "InstanceGroupName": name,
        "InstanceType": instance_type,
        "CurrentCount": current,
        "TargetCount": target,
        "Status": status,
    }


def _describe_cluster(status: str, groups: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "ClusterArn": f"arn:aws:sagemaker:{_REGION}:123456789012:cluster/abc",
        "ClusterName": _HP_CLUSTER,
        "ClusterStatus": status,
        "CreationTime": _NOW,
        "InstanceGroups": groups,
    }


# ---------------------------------------------------------------------------
# Helpers and the HyperPod read
# ---------------------------------------------------------------------------


def test_instance_type_spellings() -> None:
    assert ec2_equivalent("ml.g5.8xlarge") == "g5.8xlarge"
    assert ec2_equivalent("g5.8xlarge") == "g5.8xlarge"
    assert ml_instance_type("g5.8xlarge") == "ml.g5.8xlarge"
    assert ml_instance_type("ml.g5.8xlarge") == "ml.g5.8xlarge"


def test_sum_gpus_is_none_when_any_group_is_unknown() -> None:
    known = HyperpodInstanceGroup("a", "ml.g5.8xlarge", 2, 2, "InService", gpus_per_instance=1)
    bigger = HyperpodInstanceGroup("b", "ml.p5.48xlarge", 1, 1, "InService", gpus_per_instance=8)
    unknown = HyperpodInstanceGroup("c", "ml.trn2.48xlarge", 1, 1, "InService")
    assert known.gpus == 2
    assert unknown.gpus is None
    assert sum_gpus([known, bigger]) == 10
    assert sum_gpus([known, unknown]) is None
    assert sum_gpus([]) == 0


def test_no_eligible_region_error_carries_the_reasons() -> None:
    error = NoEligibleRegionError("none", [{"region": "us-east-1", "reason": "off"}])
    assert str(error) == "none"
    assert error.ineligible == [{"region": "us-east-1", "reason": "off"}]


def test_hyperpod_unreadable_outputs_are_a_missing_signal_not_absence() -> None:
    capacity = hyperpod_capacity(
        _REGION, None, client_factory=MagicMock(), gpus_per_instance=lambda _t: 1
    )
    assert capacity.deployed is False
    assert capacity.unavailable_signals == ["cluster"]
    assert capacity.errors == ["Regional stack outputs could not be read"]


def test_hyperpod_not_published_by_the_stack(sagemaker_clients: _Clients) -> None:
    capacity = hyperpod_capacity(
        _REGION,
        {"JobQueueUrl": "https://sqs/q"},
        client_factory=sagemaker_clients.factory,
        gpus_per_instance=lambda _t: 1,
    )
    assert capacity == HyperpodCapacity(deployed=False)
    assert sagemaker_clients.requested == []


def test_hyperpod_cluster_described_with_gpu_pool(sagemaker_clients: _Clients) -> None:
    sagemaker_clients["sagemaker"].add_response(
        "describe_cluster",
        _describe_cluster(
            "InService",
            [
                _group("accelerated", "ml.g5.8xlarge", 2, 2),
                _group("big", "ml.p5.48xlarge", 1, 1),
                _group("odd", "notatype", 1, 1),
            ],
        ),
        {"ClusterName": _HP_CLUSTER},
    )
    asked: list[str] = []

    def gpus(instance_type: str) -> int | None:
        asked.append(instance_type)
        return {"ml.g5.8xlarge": 1, "ml.p5.48xlarge": 8}.get(instance_type)

    capacity = hyperpod_capacity(
        _REGION,
        {"HyperpodClusterName": _HP_CLUSTER},
        client_factory=sagemaker_clients.factory,
        gpus_per_instance=gpus,
    )
    assert capacity.deployed is True
    assert capacity.cluster_name == _HP_CLUSTER
    assert capacity.status == "InService"
    assert capacity.healthy is True
    assert capacity.nodes_current == 4
    assert capacity.nodes_target == 4
    # The group whose type is not an ``ml.*`` type is never looked up and makes
    # the pool unknown rather than smaller.
    assert asked == ["ml.g5.8xlarge", "ml.p5.48xlarge"]
    assert capacity.gpus_total is None
    assert [group.gpus for group in capacity.instance_groups] == [2, 8, None]
    assert capacity.unavailable_signals == []
    assert capacity.errors == []


def test_hyperpod_instance_type_with_a_trailing_newline_is_never_looked_up(
    sagemaker_clients: _Clients,
) -> None:
    # The type check is a fullmatch: ``$`` alone also matches before a final newline.
    sagemaker_clients["sagemaker"].add_response(
        "describe_cluster",
        _describe_cluster(
            "InService",
            [_group("plain", "ml.g5.8xlarge", 1, 1), _group("newline", "ml.g5.8xlarge\n", 1, 1)],
        ),
        {"ClusterName": _HP_CLUSTER},
    )
    asked: list[str] = []

    def gpus(instance_type: str) -> int | None:
        asked.append(instance_type)
        return 1

    capacity = hyperpod_capacity(
        _REGION,
        {"HyperpodClusterName": _HP_CLUSTER},
        client_factory=sagemaker_clients.factory,
        gpus_per_instance=gpus,
    )
    assert asked == ["ml.g5.8xlarge"]
    assert [group.gpus for group in capacity.instance_groups] == [1, None]


def test_hyperpod_cluster_not_at_target_is_not_healthy(sagemaker_clients: _Clients) -> None:
    sagemaker_clients["sagemaker"].add_response(
        "describe_cluster",
        _describe_cluster("InService", [_group("accelerated", "ml.g5.8xlarge", 1, 2, "Updating")]),
        {"ClusterName": _HP_CLUSTER},
    )
    capacity = hyperpod_capacity(
        _REGION,
        {"HyperpodClusterName": _HP_CLUSTER},
        client_factory=sagemaker_clients.factory,
        gpus_per_instance=lambda _t: 1,
    )
    assert capacity.healthy is False
    assert capacity.gpus_total == 1
    assert (capacity.nodes_current, capacity.nodes_target) == (1, 2)


def test_hyperpod_cluster_status_other_than_in_service(sagemaker_clients: _Clients) -> None:
    sagemaker_clients["sagemaker"].add_response(
        "describe_cluster",
        _describe_cluster("Updating", [_group("accelerated", "ml.g5.8xlarge", 2, 2)]),
        {"ClusterName": _HP_CLUSTER},
    )
    capacity = hyperpod_capacity(
        _REGION,
        {"HyperpodClusterName": _HP_CLUSTER},
        client_factory=sagemaker_clients.factory,
        gpus_per_instance=lambda _t: 1,
    )
    assert capacity.healthy is False
    assert capacity.status == "Updating"


def test_hyperpod_describe_failure_is_the_cluster_signal(sagemaker_clients: _Clients) -> None:
    sagemaker_clients["sagemaker"].add_client_error(
        "describe_cluster",
        "AccessDeniedException",
        "no",
        expected_params={"ClusterName": _HP_CLUSTER},
    )
    capacity = hyperpod_capacity(
        _REGION,
        {"HyperpodClusterName": _HP_CLUSTER},
        client_factory=sagemaker_clients.factory,
        gpus_per_instance=lambda _t: 1,
    )
    assert capacity.deployed is True
    assert capacity.status is None
    assert capacity.healthy is False
    assert capacity.unavailable_signals == ["cluster"]
    assert capacity.errors[0].startswith(f"HyperPod cluster {_HP_CLUSTER} could not be described")


# ---------------------------------------------------------------------------
# The PCS read
# ---------------------------------------------------------------------------

_PCS_OUTPUTS = {
    "PcsClusterId": _PCS_CLUSTER,
    "PcsClusterName": "gco-pcs",
    "PcsMode": "managed",
    "PcsLoginNodeGroupId": _LOGIN_GROUP,
}


def _summary(group_id: str, name: str, status: str = "ACTIVE") -> dict[str, Any]:
    return {
        "id": group_id,
        "name": name,
        "arn": (
            f"arn:aws:pcs:{_REGION}:123456789012:cluster/{_PCS_CLUSTER}/computenodegroup/{group_id}"
        ),
        "clusterId": _PCS_CLUSTER,
        "createdAt": _NOW,
        "modifiedAt": _NOW,
        "status": status,
    }


def _detail(
    group_id: str, name: str, types: list[str], minimum: int, maximum: int
) -> dict[str, Any]:
    return {
        "computeNodeGroup": {
            **_summary(group_id, name),
            "subnetIds": ["subnet-1"],
            "purchaseOption": "ONDEMAND",
            "customLaunchTemplate": {"id": "lt-1", "version": "1"},
            "iamInstanceProfileArn": "arn:aws:iam::123456789012:instance-profile/x",
            "scalingConfiguration": {"minInstanceCount": minimum, "maxInstanceCount": maximum},
            "instanceConfigs": [{"instanceType": t} for t in types],
        }
    }


def _cluster(status: str = "ACTIVE") -> dict[str, Any]:
    return {
        "cluster": {
            "name": "gco-pcs",
            "id": _PCS_CLUSTER,
            "arn": f"arn:aws:pcs:{_REGION}:123456789012:cluster/{_PCS_CLUSTER}",
            "status": status,
            "createdAt": _NOW,
            "modifiedAt": _NOW,
            "scheduler": {"type": "SLURM", "version": "25.11"},
            "size": "SMALL",
            "networking": {"subnetIds": ["subnet-1"], "securityGroupIds": ["sg-1"]},
        }
    }


def _instances(*group_ids: str) -> dict[str, Any]:
    return {
        "Reservations": [
            {
                "Instances": [
                    {
                        "InstanceId": f"i-{index:017x}",
                        "Tags": [
                            {"Key": "Name", "Value": "n"},
                            {"Key": "aws:pcs:compute-node-group-id", "Value": group_id},
                        ],
                    }
                    for index, group_id in enumerate(group_ids)
                ]
                + [{"InstanceId": "i-00000000000000fff"}]  # an untagged instance is ignored
            }
        ]
    }


_SLURM_STATUS = {
    "backend": "pcs",
    "jobs": {"total": 5, "by_state": {"PENDING": 3, "RUNNING": 2}},
    "nodes": {"total": 4, "by_state": {"IDLE": 1, "ALLOCATED": 2}, "scaled_in": 1},
}


def _expect_node_groups(clients: _Clients) -> None:
    """Two pages of node groups, each compute group described as its page is read."""
    pcs = clients["pcs"]
    pcs.add_response(
        "list_compute_node_groups",
        {
            "computeNodeGroups": [_summary(_LOGIN_GROUP, "login"), _summary(_CPU_GROUP, "cpu")],
            "nextToken": "page-2",
        },
        {"clusterIdentifier": _PCS_CLUSTER},
    )
    pcs.add_response(
        "get_compute_node_group",
        _detail(_CPU_GROUP, "cpu", ["c6i.large", "c6i.xlarge"], 0, 8),
        {"clusterIdentifier": _PCS_CLUSTER, "computeNodeGroupIdentifier": _CPU_GROUP},
    )
    pcs.add_response(
        "list_compute_node_groups",
        {
            "computeNodeGroups": [
                _summary(_GPU_GROUP, "gpu"),
                _summary("pcs_other000000000", "login"),  # the login name, another id
                {**_summary("", "nameless")},  # no id: skipped
            ]
        },
        {"clusterIdentifier": _PCS_CLUSTER, "nextToken": "page-2"},
    )
    pcs.add_response(
        "get_compute_node_group",
        _detail(_GPU_GROUP, "gpu", ["p5.48xlarge"], 1, 2),
        {"clusterIdentifier": _PCS_CLUSTER, "computeNodeGroupIdentifier": _GPU_GROUP},
    )


def test_pcs_unreadable_outputs_are_missing_signals_not_absence() -> None:
    capacity = pcs_capacity(_REGION, None, client_factory=MagicMock(), slurm_status=dict)
    assert capacity.deployed is False
    assert capacity.unavailable_signals == ["cluster", "nodes", "slurm"]


def test_pcs_not_published_by_the_stack(pcs_clients: _Clients) -> None:
    capacity = pcs_capacity(
        _REGION, {"JobQueueUrl": "x"}, client_factory=pcs_clients.factory, slurm_status=dict
    )
    assert capacity == PcsCapacity(deployed=False)
    assert pcs_clients.requested == []


def test_pcs_cluster_node_groups_instances_and_slurm(pcs_clients: _Clients) -> None:
    pcs_clients["pcs"].add_response("get_cluster", _cluster(), {"clusterIdentifier": _PCS_CLUSTER})
    _expect_node_groups(pcs_clients)
    pcs_clients["ec2"].add_response(
        "describe_instances",
        {**_instances(_CPU_GROUP, _CPU_GROUP, _GPU_GROUP), "NextToken": "more"},
        {
            "Filters": [
                {"Name": "tag:aws:pcs:compute-node-group-id", "Values": [_CPU_GROUP, _GPU_GROUP]},
                {"Name": "instance-state-name", "Values": ["pending", "running"]},
            ]
        },
    )
    pcs_clients["ec2"].add_response(
        "describe_instances",
        _instances(_GPU_GROUP, _LOGIN_GROUP),  # the login node's tag is not counted
        {"Filters": ANY, "NextToken": "more"},
    )
    reads: list[int] = []

    def slurm_status() -> dict[str, Any]:
        reads.append(1)
        return _SLURM_STATUS

    capacity = pcs_capacity(
        _REGION, _PCS_OUTPUTS, client_factory=pcs_clients.factory, slurm_status=slurm_status
    )
    assert capacity.deployed is True
    assert (capacity.cluster_id, capacity.cluster_name, capacity.mode) == (
        _PCS_CLUSTER,
        "gco-pcs",
        "managed",
    )
    assert capacity.status == "ACTIVE"
    assert capacity.healthy is True
    assert capacity.node_groups == [
        PcsNodeGroup(_CPU_GROUP, "cpu", "ACTIVE", ["c6i.large", "c6i.xlarge"], 0, 8, running=2),
        PcsNodeGroup(_GPU_GROUP, "gpu", "ACTIVE", ["p5.48xlarge"], 1, 2, running=2),
    ]
    assert (capacity.max_nodes, capacity.running_nodes, capacity.headroom) == (10, 4, 6)
    assert (
        capacity.slurm_pending_jobs,
        capacity.slurm_running_jobs,
        capacity.slurm_idle_nodes,
    ) == (3, 2, 1)
    assert capacity.unavailable_signals == []
    assert capacity.errors == []
    assert reads == [1]
    # One PCS client serves both the cluster and the node-group reads.
    assert pcs_clients.requested == ["pcs", "ec2"]


def test_pcs_node_groups_carry_their_purchase_option_and_headroom(pcs_clients: _Clients) -> None:
    spot = _detail(_CPU_GROUP, "cpu", ["c6i.large"], 0, 4)
    spot["computeNodeGroup"]["purchaseOption"] = "SPOT"
    unset = _detail(_GPU_GROUP, "gpu", ["p5.48xlarge"], 0, 2)
    del unset["computeNodeGroup"]["purchaseOption"]
    pcs_clients["pcs"].add_response("get_cluster", _cluster(), {"clusterIdentifier": _PCS_CLUSTER})
    pcs_clients["pcs"].add_response(
        "list_compute_node_groups",
        {"computeNodeGroups": [_summary(_CPU_GROUP, "cpu"), _summary(_GPU_GROUP, "gpu")]},
        {"clusterIdentifier": _PCS_CLUSTER},
    )
    for group_id, detail in ((_CPU_GROUP, spot), (_GPU_GROUP, unset)):
        pcs_clients["pcs"].add_response(
            "get_compute_node_group",
            detail,
            {"clusterIdentifier": _PCS_CLUSTER, "computeNodeGroupIdentifier": group_id},
        )
    pcs_clients["ec2"].add_response("describe_instances", _instances(_CPU_GROUP), {"Filters": ANY})
    capacity = pcs_capacity(
        _REGION, _PCS_OUTPUTS, client_factory=pcs_clients.factory, slurm_status=dict
    )
    # A group that names no purchase option is On-Demand, as PCS makes it.
    assert [(g.name, g.purchase_option, g.headroom) for g in capacity.node_groups] == [
        ("cpu", "SPOT", 3),
        ("gpu", "ONDEMAND", 2),
    ]
    assert capacity.headroom == 5
    # A group running more than a lowered maximum has no headroom, never a negative one.
    assert PcsNodeGroup("x", "x", "ACTIVE", max_nodes=1, running=3).headroom == 0
    # Launched instances EC2 could not count leave the headroom unknown, not the maximum.
    assert PcsNodeGroup("x", "x", "ACTIVE", max_nodes=2, running=None).headroom is None


def test_pcs_cluster_unreadable_still_reads_node_groups_and_slurm(pcs_clients: _Clients) -> None:
    pcs_clients["pcs"].add_client_error(
        "get_cluster",
        "AccessDeniedException",
        "no",
        expected_params={"clusterIdentifier": _PCS_CLUSTER},
    )
    pcs_clients["pcs"].add_response(
        "list_compute_node_groups", {"computeNodeGroups": []}, {"clusterIdentifier": _PCS_CLUSTER}
    )
    capacity = pcs_capacity(
        _REGION,
        {"PcsClusterId": _PCS_CLUSTER},
        client_factory=pcs_clients.factory,
        slurm_status=lambda: {"jobs": {"by_state": {}}, "nodes": {}},
    )
    assert capacity.status is None
    assert capacity.healthy is False
    assert capacity.cluster_name is None
    assert capacity.mode is None
    assert capacity.unavailable_signals == ["cluster"]
    assert capacity.errors[0].startswith(f"PCS cluster {_PCS_CLUSTER} could not be read")
    # No compute node group: nothing launched, no headroom, EC2 never asked.
    assert (capacity.max_nodes, capacity.running_nodes, capacity.headroom) == (0, 0, 0)
    assert (
        capacity.slurm_pending_jobs,
        capacity.slurm_running_jobs,
        capacity.slurm_idle_nodes,
    ) == (
        0,
        0,
        0,
    )
    assert pcs_clients.requested == ["pcs", "ec2"]


def test_pcs_node_groups_unreadable_is_the_nodes_signal(pcs_clients: _Clients) -> None:
    pcs_clients["pcs"].add_response(
        "get_cluster", _cluster("UPDATING"), {"clusterIdentifier": _PCS_CLUSTER}
    )
    pcs_clients["pcs"].add_client_error(
        "list_compute_node_groups",
        "ThrottlingException",
        "slow",
        expected_params={"clusterIdentifier": _PCS_CLUSTER},
    )
    capacity = pcs_capacity(
        _REGION,
        _PCS_OUTPUTS,
        client_factory=pcs_clients.factory,
        slurm_status=lambda: {"jobs": "not a mapping", "nodes": {"by_state": {"IDLE": "2"}}},
    )
    assert capacity.status == "UPDATING"
    assert capacity.healthy is False
    assert capacity.unavailable_signals == ["nodes"]
    assert capacity.errors[0].startswith(
        f"PCS compute node groups of {_PCS_CLUSTER} could not be read"
    )
    assert capacity.node_groups == []
    assert (capacity.max_nodes, capacity.running_nodes, capacity.headroom) == (None, None, None)
    assert (
        capacity.slurm_pending_jobs,
        capacity.slurm_running_jobs,
        capacity.slurm_idle_nodes,
    ) == (
        0,
        0,
        2,
    )


def test_pcs_ec2_failure_is_the_nodes_signal_too(pcs_clients: _Clients) -> None:
    pcs_clients["pcs"].add_response("get_cluster", _cluster(), {"clusterIdentifier": _PCS_CLUSTER})
    pcs_clients["pcs"].add_response(
        "list_compute_node_groups",
        {"computeNodeGroups": [_summary(_CPU_GROUP, "cpu")]},
        {"clusterIdentifier": _PCS_CLUSTER},
    )
    pcs_clients["pcs"].add_response(
        "get_compute_node_group",
        _detail(_CPU_GROUP, "cpu", ["c6i.large"], 0, 4),
        {"clusterIdentifier": _PCS_CLUSTER, "computeNodeGroupIdentifier": _CPU_GROUP},
    )
    pcs_clients["ec2"].add_client_error("describe_instances", "UnauthorizedOperation", "no")
    capacity = pcs_capacity(
        _REGION,
        _PCS_OUTPUTS,
        client_factory=pcs_clients.factory,
        slurm_status=lambda: "garbage",  # type: ignore[arg-type,return-value]
    )
    assert capacity.unavailable_signals == ["nodes"]
    assert capacity.headroom is None
    assert (
        capacity.slurm_pending_jobs,
        capacity.slurm_running_jobs,
        capacity.slurm_idle_nodes,
    ) == (
        0,
        0,
        0,
    )


def test_pcs_slurm_failure_is_the_slurm_signal(pcs_clients: _Clients) -> None:
    pcs_clients["pcs"].add_response("get_cluster", _cluster(), {"clusterIdentifier": _PCS_CLUSTER})
    pcs_clients["pcs"].add_response(
        "list_compute_node_groups", {"computeNodeGroups": []}, {"clusterIdentifier": _PCS_CLUSTER}
    )

    def slurm_status() -> dict[str, Any]:
        raise RuntimeError("API unreachable")

    capacity = pcs_capacity(
        _REGION, _PCS_OUTPUTS, client_factory=pcs_clients.factory, slurm_status=slurm_status
    )
    assert capacity.unavailable_signals == ["slurm"]
    assert capacity.errors == ["Slurm status of the PCS backend could not be read: API unreachable"]
    assert (
        capacity.slurm_pending_jobs,
        capacity.slurm_running_jobs,
        capacity.slurm_idle_nodes,
    ) == (
        None,
        None,
        None,
    )


def test_pcs_client_construction_failure_costs_both_aws_signals() -> None:
    factory = MagicMock(side_effect=RuntimeError("no credentials"))
    capacity = pcs_capacity(
        _REGION, _PCS_OUTPUTS, client_factory=factory, slurm_status=lambda: _SLURM_STATUS
    )
    assert capacity.deployed is True
    assert capacity.unavailable_signals == ["cluster", "nodes"]
    assert [error.split(":")[0] for error in capacity.errors] == [
        f"PCS cluster {_PCS_CLUSTER} could not be read",
        f"PCS compute node groups of {_PCS_CLUSTER} could not be read",
    ]
    assert capacity.slurm_pending_jobs == 3
    # The client was asked for twice (once per read) and never for EC2.
    assert factory.call_args_list == [(("pcs",), {"region_name": _REGION})] * 2


def test_state_count_tolerates_bad_values() -> None:
    assert backends._state_count({"PENDING": "x"}, "PENDING") == 0
    assert backends._state_count({"PENDING": None}, "PENDING") == 0
    assert backends._state_count({"PENDING": 2.0}, "PENDING") == 2
    assert backends._state_count(["PENDING"], "PENDING") == 0


# ---------------------------------------------------------------------------
# What a manifest asks for
# ---------------------------------------------------------------------------


def _job(labels: dict[str, str] | None = None, **pod_spec: Any) -> dict[str, Any]:
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": "j", "labels": labels or {}},
        "spec": {"template": {"spec": pod_spec}},
    }


def test_manifest_placement_defaults_to_eks() -> None:
    hints = placement.manifest_placement([])
    assert hints == placement.PlacementHints(backend=BACKEND_EKS, gpu_count=0, routing=None)
    assert placement.manifest_placement([None, "text", 3, _job()]).backend == BACKEND_EKS


def test_manifest_placement_reads_the_queue_label_and_gpus() -> None:
    manifest = _job(
        {"kueue.x-k8s.io/queue-name": "gco-hyperpod"},
        containers=[
            {"name": "a", "resources": {"limits": {"nvidia.com/gpu": "2"}}},
            {"name": "b", "resources": {"requests": {"nvidia.com/gpu": 1}}},
            {"name": "c", "resources": {"limits": {"nvidia.com/gpu": "1.5"}}},  # unparsable: 0
            {"name": "d"},
            "not a container",
        ],
    )
    hints = placement.manifest_placement([manifest])
    assert hints == placement.PlacementHints(backend=BACKEND_HYPERPOD, gpu_count=3, routing="queue")


def test_manifest_placement_reads_the_node_selector_and_weights_trainjob_nodes() -> None:
    selector = _job(
        containers=[{"name": "a", "resources": {"limits": {"nvidia.com/gpu": "1"}}}],
        nodeSelector={"gco.aws/capacity-provider": "hyperpod"},
    )
    trainjob = {
        "apiVersion": "trainer.kubeflow.org/v1alpha1",
        "kind": "TrainJob",
        "metadata": {"name": "t"},
        "spec": {
            "trainer": {
                "numNodes": 4,
                "image": "img",
                "resourcesPerNode": {"limits": {"nvidia.com/gpu": "8"}},
            }
        },
    }
    # The first routed manifest decides; a later plain one does not undo it.
    hints = placement.manifest_placement([_job(), selector, trainjob])
    assert hints.backend == BACKEND_HYPERPOD
    assert hints.routing == "selector"
    # 1 GPU from the selector Job plus 4 nodes x 8 GPUs from the TrainJob.
    assert hints.gpu_count == 33


def _gpu_job(gpus: int, labels: dict[str, str] | None = None) -> dict[str, Any]:
    return _job(
        labels, containers=[{"name": "t", "resources": {"limits": {"nvidia.com/gpu": str(gpus)}}}]
    )


def test_pipeline_placement_of_no_steps_is_the_eks_default() -> None:
    assert placement.pipeline_placement([]) == placement.PlacementHints(
        backend=BACKEND_EKS, gpu_count=0, routing=None
    )


def test_pipeline_placement_asks_for_the_largest_step_not_the_sum() -> None:
    """Steps run one at a time in one Region, so the Region has to fit the largest."""
    steps = [[_job()], [_gpu_job(2), _gpu_job(1)], [_gpu_job(8)], iter([_gpu_job(4)])]
    assert placement.pipeline_placement(steps) == placement.PlacementHints(
        backend=BACKEND_EKS, gpu_count=8, routing=None
    )


def test_pipeline_placement_follows_a_hyperpod_step_and_sizes_the_pool_for_it() -> None:
    """One HyperPod step limits the Region to HyperPod ones; only such steps size the pool."""
    queue = {"kueue.x-k8s.io/queue-name": "gco-hyperpod"}
    selector = _job(
        containers=[{"name": "a", "resources": {"limits": {"nvidia.com/gpu": "2"}}}],
        nodeSelector={"gco.aws/capacity-provider": "hyperpod"},
    )
    steps = [[_gpu_job(16)], [selector], [_gpu_job(4, queue)], [_job()]]
    # The 16-GPU step runs on the Region's EKS NodePools, so the HyperPod pool
    # is sized for the 4-GPU step; the first routed step names the routing.
    assert placement.pipeline_placement(steps) == placement.PlacementHints(
        backend=BACKEND_HYPERPOD, gpu_count=4, routing="selector"
    )


# ---------------------------------------------------------------------------
# The checker: reading the backend per Region
# ---------------------------------------------------------------------------


def _checker() -> MultiRegionCapacityChecker:
    checker = MultiRegionCapacityChecker(GCOConfig(default_region=_REGION))
    checker._session = MagicMock()
    return checker


def _stack() -> RegionalStack:
    return RegionalStack(
        region=_REGION, stack_name=_STACK, cluster_name=_STACK, status="CREATE_COMPLETE"
    )


def _aws_client(outputs: list[dict[str, str]] | Exception) -> tuple[MagicMock, MagicMock]:
    cfn = MagicMock()
    if isinstance(outputs, Exception):
        cfn.describe_stacks.side_effect = outputs
    else:
        cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": outputs}]}
    sqs = MagicMock()
    sqs.get_queue_attributes.return_value = {
        "Attributes": {
            "ApproximateNumberOfMessages": "1",
            "ApproximateNumberOfMessagesNotVisible": "0",
        }
    }
    cloudwatch = MagicMock()
    cloudwatch.get_metric_statistics.return_value = {"Datapoints": [{"Average": 10.0}]}
    clients = {"cloudformation": cfn, "sqs": sqs, "cloudwatch": cloudwatch}
    aws_client = MagicMock()
    aws_client.get_regional_stack.return_value = _stack()
    return aws_client, MagicMock(side_effect=lambda service, **_k: clients[service])


@pytest.mark.parametrize(
    "call",
    [
        lambda checker: checker.get_region_capacity(_REGION, backend="slurm"),
        lambda checker: checker.get_all_regions_capacity(backend="slurm"),
        lambda checker: checker.recommend_region_for_job(backend="slurm"),
    ],
    ids=["get_region_capacity", "get_all_regions_capacity", "recommend_region_for_job"],
)
def test_checker_rejects_an_unknown_backend(call: Any) -> None:
    checker = _checker()
    with pytest.raises(ValueError, match="backend must be one of eks, hyperpod, pcs, not 'slurm'"):
        call(checker)


def test_eks_read_attaches_no_backend() -> None:
    checker = _checker()
    aws_client, client = _aws_client([{"OutputKey": "JobQueueUrl", "OutputValue": "https://q"}])
    checker._session.client = client
    with patch("cli.aws_client.get_aws_client", return_value=aws_client):
        capacity = checker.get_region_capacity(_REGION)
    assert capacity.hyperpod is None
    assert capacity.pcs is None
    assert capacity.queue_depth == 1


def test_hyperpod_read_gets_the_stack_outputs_and_a_gpu_lookup() -> None:
    checker = _checker()
    aws_client, client = _aws_client(
        [
            {"OutputKey": "JobQueueUrl", "OutputValue": "https://q"},
            {"OutputKey": "HyperpodClusterName", "OutputValue": _HP_CLUSTER},
        ]
    )
    checker._session.client = client
    read = HyperpodCapacity(deployed=True, cluster_name=_HP_CLUSTER)
    lookup = MagicMock(return_value=1)
    with (
        patch("cli.aws_client.get_aws_client", return_value=aws_client),
        patch("cli.capacity.multi_region.hyperpod_capacity", return_value=read) as probe,
        patch.object(checker, "_ml_gpu_lookup", return_value=lookup) as gpu_lookup,
    ):
        capacity = checker.get_region_capacity(_REGION, backend=BACKEND_HYPERPOD)
    assert capacity.hyperpod is read
    assert capacity.pcs is None
    gpu_lookup.assert_called_once_with(_REGION)
    probe.assert_called_once_with(
        _REGION,
        {"JobQueueUrl": "https://q", "HyperpodClusterName": _HP_CLUSTER},
        client_factory=client,
        gpus_per_instance=lookup,
    )


def test_hyperpod_read_passes_none_when_the_stack_cannot_be_described() -> None:
    checker = _checker()
    aws_client, client = _aws_client(RuntimeError("cfn down"))
    checker._session.client = client
    with (
        patch("cli.aws_client.get_aws_client", return_value=aws_client),
        patch("cli.capacity.multi_region.hyperpod_capacity") as probe,
    ):
        capacity = checker.get_region_capacity(_REGION, backend=BACKEND_HYPERPOD)
    assert probe.call_args.args == (_REGION, None)
    assert "queue" in capacity.unavailable_signals


def test_pcs_read_wires_the_slurm_status_call() -> None:
    checker = _checker()
    aws_client, client = _aws_client([{"OutputKey": "PcsClusterId", "OutputValue": _PCS_CLUSTER}])
    aws_client.call_api.return_value = _SLURM_STATUS
    checker._session.client = client
    read = PcsCapacity(deployed=True, cluster_id=_PCS_CLUSTER)
    with (
        patch("cli.aws_client.get_aws_client", return_value=aws_client),
        patch("cli.capacity.multi_region.pcs_capacity", return_value=read) as probe,
    ):
        capacity = checker.get_region_capacity(_REGION, backend=BACKEND_PCS)
    assert capacity.pcs is read
    assert capacity.hyperpod is None
    assert probe.call_args.args == (_REGION, {"PcsClusterId": _PCS_CLUSTER})
    assert probe.call_args.kwargs["client_factory"] is client
    # The Slurm reader is the regional API's status route for the PCS backend.
    assert probe.call_args.kwargs["slurm_status"]() == _SLURM_STATUS
    aws_client.call_api.assert_called_once_with(
        "GET", "/api/v1/slurm/status", region=_REGION, params={"backend": "pcs"}
    )


def test_ml_gpu_lookup_asks_ec2_for_the_twin_once_per_type() -> None:
    checker = _checker()
    capacity_checker = MagicMock()
    capacity_checker.get_instance_info.side_effect = [MagicMock(gpu_count=8), None]
    with patch("cli.capacity.multi_region.CapacityChecker", return_value=capacity_checker):
        lookup = checker._ml_gpu_lookup(_REGION)
        assert lookup("ml.p5.48xlarge") == 8
        assert lookup("ml.p5.48xlarge") == 8
        assert lookup("ml.trn2.48xlarge") is None
        assert lookup("ml.trn2.48xlarge") is None
    assert capacity_checker.get_instance_info.call_args_list == [
        (("p5.48xlarge",), {"region": _REGION}),
        (("trn2.48xlarge",), {"region": _REGION}),
    ]


def test_all_regions_read_passes_the_backend_through() -> None:
    checker = _checker()
    aws_client = MagicMock()
    aws_client.discover_regional_stacks.return_value = {"us-east-1": _stack(), "eu-west-1": None}
    with (
        patch("cli.aws_client.get_aws_client", return_value=aws_client),
        patch.object(
            checker,
            "get_region_capacity",
            side_effect=[RegionCapacity(region="us-east-1"), RuntimeError("boom")],
        ) as read,
    ):
        capacities = checker.get_all_regions_capacity(backend=BACKEND_PCS)
    assert [cap.region for cap in capacities] == ["us-east-1"]
    assert read.call_args_list == [
        (("us-east-1",), {"backend": "pcs"}),
        (("eu-west-1",), {"backend": "pcs"}),
    ]
    assert checker._last_region_errors == ["eu-west-1: boom"]


# ---------------------------------------------------------------------------
# The checker: ranking HyperPod Regions
# ---------------------------------------------------------------------------


def _hp(
    *,
    status: str = "InService",
    groups: list[tuple[str, int, int, int | None]] = (("accelerated", 2, 2, 1),),
    unavailable: list[str] | None = None,
    errors: list[str] | None = None,
) -> HyperpodCapacity:
    instance_groups = [
        HyperpodInstanceGroup(name, f"ml.{name}", current, target, "InService", gpus)
        for name, current, target, gpus in groups
    ]
    capacity = HyperpodCapacity(
        deployed=True,
        cluster_name=_HP_CLUSTER,
        status=status,
        instance_groups=instance_groups,
        nodes_current=sum(g.current for g in instance_groups),
        nodes_target=sum(g.target for g in instance_groups),
        gpus_total=sum_gpus(instance_groups),
        unavailable_signals=list(unavailable or []),
        errors=list(errors or []),
    )
    capacity.healthy = status == "InService" and all(g.current >= g.target for g in instance_groups)
    return capacity


def _region(
    name: str,
    *,
    queue_depth: int = 0,
    running_jobs: int = 0,
    unavailable: list[str] | None = None,
    hyperpod: HyperpodCapacity | None = None,
    pcs: PcsCapacity | None = None,
) -> RegionCapacity:
    return RegionCapacity(
        region=name,
        queue_depth=queue_depth,
        running_jobs=running_jobs,
        gpu_utilization=12.5,
        telemetry_status="partial" if unavailable else "complete",
        unavailable_signals=list(unavailable or []),
        telemetry_errors=["queue telemetry failed"] if unavailable else [],
        hyperpod=hyperpod,
        pcs=pcs,
    )


def _recommend(checker: MultiRegionCapacityChecker, regions: list[RegionCapacity], **kwargs: Any):
    with patch.object(checker, "get_all_regions_capacity", return_value=regions) as sweep:
        result = checker.recommend_region_for_job(**kwargs)
    sweep.assert_called_once_with(backend=kwargs["backend"])
    return result


def test_hyperpod_ranking_prefers_healthy_fitting_clusters_with_an_empty_queue() -> None:
    checker = _checker()
    regions = [
        # Healthy, fits, but a busy queue.
        _region("ap-south-1", queue_depth=3, running_jobs=2, hyperpod=_hp()),
        # Healthy, fits, idle: the winner.
        _region("eu-west-1", hyperpod=_hp(groups=[("g5", 2, 2, 1)])),
        # Healthy but too small for 2 GPUs.
        _region("us-west-2", hyperpod=_hp(groups=[("g5", 1, 1, 1)])),
        # Not healthy (a node short).
        _region("us-east-2", hyperpod=_hp(groups=[("g5", 1, 2, 1)])),
        # No HyperPod at all.
        _region("us-east-1"),
        _region("ca-central-1", hyperpod=HyperpodCapacity(deployed=False)),
    ]
    result = _recommend(checker, regions, gpu_count=2, backend=BACKEND_HYPERPOD)
    assert result["region"] == "eu-west-1"
    assert result["backend"] == "hyperpod"
    assert result["scoring_method"] == "hyperpod"
    assert result["gpus_required"] == 2
    assert result["instance_type"] is None
    assert result["reason"] == (
        "HyperPod cluster InService (2 of 2 nodes, 2 GPUs), fits the 2 GPUs requested, "
        "empty queue, no running jobs"
    )
    assert [r["region"] for r in result["all_regions"]] == [
        "eu-west-1",
        "ap-south-1",
        "us-west-2",
        "us-east-2",
    ]
    # 1000 per: unhealthy cluster, a pool too small for the request. The
    # node-short cluster has one GPU present, so it fails both.
    assert [r["score"] for r in result["all_regions"]] == [0.0, 40.0, 1000.0, 2000.0]
    assert result["all_regions"][2]["fits"] is False
    assert result["all_regions"][3]["healthy"] is False
    assert result["all_regions"][3]["fits"] is False
    assert result["ineligible_regions"] == [
        {"region": "us-east-1", "reason": "SageMaker HyperPod is not deployed"},
        {"region": "ca-central-1", "reason": "SageMaker HyperPod is not deployed"},
    ]
    assert result["hyperpod"]["cluster_name"] == _HP_CLUSTER
    assert result["telemetry_errors"] is None


def test_hyperpod_ranking_breaks_ties_on_pool_then_nodes_then_name() -> None:
    checker = _checker()
    regions = [
        _region("us-west-2", hyperpod=_hp(groups=[("g5", 2, 2, 1)])),
        _region("us-east-1", hyperpod=_hp(groups=[("g5", 2, 2, 1)])),
        _region("eu-west-1", hyperpod=_hp(groups=[("p5", 1, 1, 8)])),
        _region("ap-south-1", hyperpod=_hp(groups=[("g5", 4, 4, None)])),
    ]
    result = _recommend(checker, regions, backend=BACKEND_HYPERPOD)
    # Equal scores: the largest known GPU pool first; the two equal pools by
    # name; the unknown pool counts as none and comes last despite its four
    # nodes (the node count only orders Regions whose pools are equal).
    assert [r["score"] for r in result["all_regions"]] == [0.0, 0.0, 0.0, 0.0]
    assert [r["region"] for r in result["all_regions"]] == [
        "eu-west-1",
        "us-east-1",
        "us-west-2",
        "ap-south-1",
    ]
    assert result["all_regions"][3]["gpus_available"] is None
    assert (
        result["reason"]
        == "HyperPod cluster InService (1 of 1 nodes, 8 GPUs), empty queue, no running jobs"
    )


def test_hyperpod_ranking_penalises_a_missing_queue_signal_and_an_unreadable_cluster() -> None:
    checker = _checker()
    unreadable = HyperpodCapacity(
        deployed=True,
        cluster_name=_HP_CLUSTER,
        unavailable_signals=["cluster"],
        errors=["HyperPod cluster gco-hyperpod could not be described: denied"],
    )
    regions = [
        _region("us-east-1", unavailable=["queue"], hyperpod=_hp()),
        _region("eu-west-1", hyperpod=unreadable),
    ]
    result = _recommend(checker, regions, gpu_count=4, backend=BACKEND_HYPERPOD)
    # us-east-1: the queue signal missing and a pool too small for 4 GPUs.
    # eu-west-1: the cluster signal missing and therefore not healthy; its
    # pool is unknown, so the fit is not judged. Equal scores, and the known
    # pool breaks the tie.
    assert [r["region"] for r in result["all_regions"]] == ["us-east-1", "eu-west-1"]
    assert [r["score"] for r in result["all_regions"]] == [2000.0, 2000.0]
    assert result["all_regions"][0]["fits"] is False
    assert result["all_regions"][1]["fits"] is None
    assert result["all_regions"][1]["telemetry_errors"] == [
        "HyperPod cluster gco-hyperpod could not be described: denied"
    ]
    assert result["reason"] == (
        "HyperPod cluster InService (2 of 2 nodes, 2 GPUs), cannot fit the 4 GPUs requested "
        "(2 on HyperPod nodes), job queue telemetry unavailable, no running jobs"
    )
    assert result["telemetry_errors"] == ["queue telemetry failed"]


def test_hyperpod_ranking_explains_an_unreadable_or_unhealthy_winner() -> None:
    checker = _checker()
    unreadable = HyperpodCapacity(
        deployed=True, cluster_name=_HP_CLUSTER, unavailable_signals=["cluster"]
    )
    result = _recommend(
        checker, [_region("us-east-1", hyperpod=unreadable)], gpu_count=2, backend=BACKEND_HYPERPOD
    )
    assert result["reason"] == (
        "HyperPod cluster could not be described, GPU count of its HyperPod nodes is unknown, "
        "empty queue, no running jobs"
    )
    updating = _hp(status="Updating", groups=[("g5", 1, 2, None)])
    result = _recommend(
        checker,
        [_region("us-east-1", queue_depth=2, running_jobs=3, hyperpod=updating)],
        backend=BACKEND_HYPERPOD,
    )
    assert result["reason"] == (
        "HyperPod cluster Updating (1 of 2 nodes), low queue depth (2), few running jobs (3)"
    )
    unknown_state = _hp(status="", groups=[("g5", 1, 1, 1)])
    result = _recommend(
        checker,
        [_region("us-east-1", queue_depth=9, running_jobs=9, hyperpod=unknown_state)],
        backend=BACKEND_HYPERPOD,
    )
    assert result["reason"] == "HyperPod cluster in an unknown state (1 of 1 nodes)"


def test_hyperpod_ranking_with_an_instance_type_keeps_only_matching_groups() -> None:
    checker = _checker()
    regions = [
        _region(
            "us-east-1", hyperpod=_hp(groups=[("g5.8xlarge", 2, 2, 1), ("p5.48xlarge", 1, 1, 8)])
        ),
        _region("eu-west-1", hyperpod=_hp(groups=[("g5.8xlarge", 4, 4, 1)])),
        _region(
            "ap-south-1",
            hyperpod=HyperpodCapacity(deployed=True, unavailable_signals=["cluster"]),
        ),
    ]
    result = _recommend(
        checker, regions, instance_type="p5.48xlarge", gpu_count=8, backend=BACKEND_HYPERPOD
    )
    assert result["region"] == "us-east-1"
    assert result["instance_type"] == "ml.p5.48xlarge"
    # The pool is the matching group's GPUs, not the whole cluster's.
    assert result["all_regions"][0]["gpus_available"] == 8
    assert result["all_regions"][0]["fits"] is True
    # An unreadable cluster cannot be ruled out by type, so it stays ranked (last).
    assert [r["region"] for r in result["all_regions"]] == ["us-east-1", "ap-south-1"]
    assert result["ineligible_regions"] == [
        {"region": "eu-west-1", "reason": "no HyperPod instance group of ml.p5.48xlarge"}
    ]


def test_hyperpod_ranking_refuses_when_no_region_qualifies() -> None:
    checker = _checker()
    checker._last_region_errors = ["eu-west-1: timed out"]
    regions = [
        _region("us-east-1"),
        _region(
            "us-west-2",
            hyperpod=HyperpodCapacity(
                deployed=False,
                unavailable_signals=["cluster"],
                errors=["Regional stack outputs could not be read"],
            ),
        ),
    ]
    with pytest.raises(NoEligibleRegionError) as excinfo:
        _recommend(checker, regions, backend=BACKEND_HYPERPOD)
    assert str(excinfo.value) == (
        "No deployed Region runs SageMaker HyperPod (us-east-1: SageMaker HyperPod is not "
        "deployed; us-west-2: Regional stack outputs could not be read; eu-west-1: timed out). "
        "Turn on hyperpod in cdk.json for a Region and deploy it, or choose a Region with --region"
    )
    assert excinfo.value.ineligible == [
        {"region": "us-east-1", "reason": "SageMaker HyperPod is not deployed"},
        {"region": "us-west-2", "reason": "Regional stack outputs could not be read"},
    ]


def test_backend_ranking_refuses_when_no_stack_was_found() -> None:
    checker = _checker()
    with pytest.raises(NoEligibleRegionError, match=r"\(no regional stack was found\)"):
        _recommend(checker, [], backend=BACKEND_PCS)


# ---------------------------------------------------------------------------
# The checker: ranking PCS Regions
# ---------------------------------------------------------------------------


def _pcs(
    *,
    status: str = "ACTIVE",
    max_nodes: int | None = 8,
    running: int | None = 2,
    pending: int | None = 0,
    running_jobs: int | None = 0,
    idle: int | None = 1,
    unavailable: list[str] | None = None,
    errors: list[str] | None = None,
    groups: list[PcsNodeGroup] | None = None,
) -> PcsCapacity:
    headroom = None if max_nodes is None or running is None else max(0, max_nodes - running)
    return PcsCapacity(
        deployed=True,
        cluster_id=_PCS_CLUSTER,
        cluster_name="gco-pcs",
        mode="managed",
        status=status or None,
        healthy=status == "ACTIVE",
        node_groups=list(groups or []),
        max_nodes=max_nodes,
        running_nodes=running,
        headroom=headroom,
        slurm_pending_jobs=pending,
        slurm_running_jobs=running_jobs,
        slurm_idle_nodes=idle,
        unavailable_signals=list(unavailable or []),
        errors=list(errors or []),
    )


def test_pcs_ranking_prefers_active_clusters_with_room_and_an_empty_slurm_queue() -> None:
    checker = _checker()
    regions = [
        _region("ap-south-1", pcs=_pcs(pending=3, running_jobs=2)),
        _region("eu-west-1", pcs=_pcs()),
        _region("us-west-2", pcs=_pcs(status="UPDATING")),
        # At its maximum with no idle node: new work would wait.
        _region("us-east-2", pcs=_pcs(max_nodes=4, running=4, idle=0)),
        # The Region's EKS job queue is irrelevant to Slurm work.
        _region("eu-central-1", queue_depth=50, running_jobs=50, pcs=_pcs(max_nodes=16, running=2)),
        _region("us-east-1"),
        _region("ca-central-1", pcs=PcsCapacity(deployed=False)),
    ]
    result = _recommend(checker, regions, backend=BACKEND_PCS)
    assert result["region"] == "eu-central-1"
    assert result["backend"] == "pcs"
    assert result["scoring_method"] == "pcs"
    assert result["reason"] == (
        "PCS cluster ACTIVE, 2 of 16 compute nodes launched, 14 more can launch, "
        "no pending Slurm jobs, 1 idle Slurm nodes"
    )
    assert [r["region"] for r in result["all_regions"]] == [
        "eu-central-1",
        "eu-west-1",
        "ap-south-1",
        "us-east-2",
        "us-west-2",
    ]
    assert [r["score"] for r in result["all_regions"]] == [0.0, 0.0, 40.0, 500.0, 1000.0]
    assert result["all_regions"][3]["exhausted"] is True
    assert result["all_regions"][4]["healthy"] is False
    assert result["ineligible_regions"] == [
        {"region": "us-east-1", "reason": "AWS PCS is not deployed"},
        {"region": "ca-central-1", "reason": "AWS PCS is not deployed"},
    ]
    assert result["pcs"]["cluster_id"] == _PCS_CLUSTER
    assert result["queue_depth"] == 50


def test_pcs_ranking_breaks_ties_on_headroom_then_idle_nodes_then_name() -> None:
    checker = _checker()
    regions = [
        _region("us-west-2", pcs=_pcs(max_nodes=8, running=4, idle=0)),
        _region("us-east-1", pcs=_pcs(max_nodes=8, running=4, idle=0)),
        _region("eu-west-1", pcs=_pcs(max_nodes=8, running=4, idle=2)),
        _region("ap-south-1", pcs=_pcs(max_nodes=8, running=2, idle=0)),
    ]
    result = _recommend(checker, regions, backend=BACKEND_PCS)
    assert [r["region"] for r in result["all_regions"]] == [
        "ap-south-1",
        "eu-west-1",
        "us-east-1",
        "us-west-2",
    ]
    assert result["reason"] == (
        "PCS cluster ACTIVE, 2 of 8 compute nodes launched, 6 more can launch, no pending Slurm jobs"
    )


def test_pcs_ranking_penalises_each_unreadable_source() -> None:
    checker = _checker()
    regions = [
        _region(
            "us-east-1",
            pcs=_pcs(
                status="",
                unavailable=["cluster"],
                errors=["PCS cluster pcs_0123456789abcdef could not be read: denied"],
            ),
        ),
        _region(
            "eu-west-1",
            pcs=_pcs(max_nodes=None, running=None, unavailable=["nodes"], errors=["groups denied"]),
        ),
        _region(
            "ap-south-1",
            pcs=_pcs(
                pending=None,
                running_jobs=None,
                idle=None,
                unavailable=["slurm"],
                errors=["Slurm status of the PCS backend could not be read: 502"],
            ),
        ),
    ]
    result = _recommend(checker, regions, backend=BACKEND_PCS)
    # One missing signal each; the unreadable cluster is also not ACTIVE. The
    # headroom tie-break puts the Region with known room first.
    assert [r["region"] for r in result["all_regions"]] == ["ap-south-1", "eu-west-1", "us-east-1"]
    assert [r["score"] for r in result["all_regions"]] == [1000.0, 1000.0, 2000.0]
    assert result["reason"] == (
        "PCS cluster ACTIVE, 2 of 8 compute nodes launched, 6 more can launch, Slurm status unavailable"
    )
    assert result["telemetry_errors"] == ["Slurm status of the PCS backend could not be read: 502"]
    # The unreadable sources' winners explain themselves too.
    result = _recommend(checker, regions[:1], backend=BACKEND_PCS)
    assert result["reason"] == (
        "PCS cluster could not be read, 2 of 8 compute nodes launched, 6 more can launch, "
        "no pending Slurm jobs, 1 idle Slurm nodes"
    )
    result = _recommend(checker, regions[1:2], backend=BACKEND_PCS)
    assert result["reason"] == (
        "PCS cluster ACTIVE, node groups unreadable, no pending Slurm jobs, 1 idle Slurm nodes"
    )


def test_pcs_ranking_explains_an_unhealthy_exhausted_winner() -> None:
    checker = _checker()
    region = _region(
        "us-east-1", pcs=_pcs(status="CREATING", max_nodes=2, running=2, idle=0, pending=4)
    )
    result = _recommend(checker, [region], backend=BACKEND_PCS)
    assert result["score"] == 1540.0
    assert result["reason"] == (
        "PCS cluster CREATING, 2 of 2 compute nodes launched, 0 more can launch, "
        "4 pending Slurm jobs, at capacity: new work would wait"
    )
    unknown = _region("us-east-1", pcs=_pcs(status="", max_nodes=0, running=0, idle=0))
    assert _recommend(checker, [unknown], backend=BACKEND_PCS)["reason"].startswith(
        "PCS cluster in an unknown state, "
    )


def test_pcs_ranking_refuses_when_no_region_qualifies() -> None:
    checker = _checker()
    with pytest.raises(NoEligibleRegionError, match="No deployed Region runs AWS PCS") as excinfo:
        _recommend(checker, [_region("us-east-1")], backend=BACKEND_PCS)
    assert "Turn on pcs in cdk.json" in str(excinfo.value)


def _spot_gpu_group(max_nodes: int = 4) -> PcsNodeGroup:
    return PcsNodeGroup(
        "pcs_gpu0000000000",
        "gpu",
        "ACTIVE",
        ["g6e.12xlarge"],
        0,
        max_nodes,
        running=0,
        purchase_option="SPOT",
    )


def _launch_checker(scores: dict[str, int]) -> MagicMock:
    """A capacity checker whose one instance pool scores as ``scores`` says in each Region."""
    capacity_checker = MagicMock()
    capacity_checker.instance_pool_for.return_value = ("multi-gpu-4x", ("g6e.12xlarge",))
    capacity_checker.get_spot_placement_score.side_effect = lambda _type, region, **_kw: {
        "regional": scores[region]
    }
    return capacity_checker


def test_pcs_ranking_scores_the_launch_outlook_and_says_when_it_decided() -> None:
    checker = _checker()
    regions = [
        # The most headroom, but EC2 is unlikely to supply the nodes.
        _region("us-west-2", pcs=_pcs(max_nodes=8, running=0, idle=0, groups=[_spot_gpu_group(8)])),
        _region("eu-west-1", pcs=_pcs(max_nodes=4, running=0, idle=0, groups=[_spot_gpu_group()])),
        # An idle node needs no launch, so EC2 is not asked about it.
        _region("ap-south-1", pcs=_pcs(pending=1, groups=[_spot_gpu_group()])),
    ]
    capacity_checker = _launch_checker({"us-west-2": 2, "eu-west-1": 9})
    with patch(
        "cli.capacity.multi_region.CapacityChecker", return_value=capacity_checker
    ) as factory:
        result = _recommend(checker, regions, backend=BACKEND_PCS)
    factory.assert_called_once_with(checker.config)
    # Without the outlook us-west-2 would win the tie on headroom.
    assert [r["region"] for r in result["all_regions"]] == ["eu-west-1", "ap-south-1", "us-west-2"]
    assert [r["score"] for r in result["all_regions"]] == [0.0, 10.0, 250.0]
    assert [r["launch_outlook"]["outlook"] for r in result["all_regions"]] == [
        "good",
        "not_assessed",
        "poor",
    ]
    assert result["reason"] == (
        "PCS cluster ACTIVE, 0 of 4 compute nodes launched, 4 more can launch, "
        "no pending Slurm jobs, EC2 launch outlook good (node group gpu, g6e.12xlarge: "
        "Spot placement score 9 of 10 for pool multi-gpu-4x), ranked ahead of us-west-2, "
        "whose EC2 launch outlook is poor"
    )
    assert result["launch_outlook"] == result["all_regions"][0]["launch_outlook"]
    assert result["launch_outlook"]["groups"][0]["readings"][0]["value"] == 9
    # One Spot placement score request in each Region that needed a launch, for one instance.
    assert [
        (call.args[1], call.kwargs) for call in capacity_checker.get_spot_placement_score.mock_calls
    ] == [("us-west-2", {"target_capacity": 1}), ("eu-west-1", {"target_capacity": 1})]


def test_a_poor_launch_outlook_weighs_as_much_as_25_pending_jobs() -> None:
    checker = _checker()
    regions = [
        _region("us-west-2", pcs=_pcs(idle=0, groups=[_spot_gpu_group()])),
        _region("eu-west-1", pcs=_pcs(pending=24, idle=0, groups=[_spot_gpu_group()])),
        _region("ap-south-1", pcs=_pcs(pending=26, idle=0, groups=[_spot_gpu_group()])),
        # At its maximum: the 500 stands, and no outlook is read.
        _region("us-east-2", pcs=_pcs(max_nodes=4, running=4, idle=0)),
    ]
    capacity_checker = _launch_checker({"us-west-2": 1, "eu-west-1": 10, "ap-south-1": 10})
    with patch("cli.capacity.multi_region.CapacityChecker", return_value=capacity_checker):
        result = _recommend(checker, regions, backend=BACKEND_PCS)
    assert [(r["region"], r["score"]) for r in result["all_regions"]] == [
        ("eu-west-1", 240.0),
        ("us-west-2", 250.0),
        ("ap-south-1", 260.0),
        ("us-east-2", 500.0),
    ]
    assert result["all_regions"][3]["launch_outlook"]["summary"] == (
        "no compute node group can launch more instances"
    )
    assert result["reason"].endswith(
        "24 pending Slurm jobs, EC2 launch outlook good (node group gpu, g6e.12xlarge: "
        "Spot placement score 10 of 10 for pool multi-gpu-4x), ranked ahead of us-west-2, "
        "whose EC2 launch outlook is poor"
    )


def test_pcs_ranking_says_when_the_winners_launch_outlook_is_unknown() -> None:
    checker = _checker()
    capacity_checker = MagicMock()
    capacity_checker.instance_pool_for.return_value = None
    capacity_checker.estimate_on_demand_capacity.side_effect = RuntimeError("denied")
    cpu = PcsNodeGroup("pcs_cpu0000000000", "cpu", "ACTIVE", ["c6i.large"], 0, 4, running=0)
    regions = [_region("us-east-1", pcs=_pcs(idle=0, groups=[cpu]))]
    with patch("cli.capacity.multi_region.CapacityChecker", return_value=capacity_checker):
        result = _recommend(checker, regions, backend=BACKEND_PCS)
    # An outlook that could not be read costs nothing and says so.
    assert result["score"] == 0.0
    assert result["reason"].endswith(", EC2 launch outlook unknown (no signal was read)")
    assert result["launch_outlook"]["not_known"] == [
        "cpu c6i.large On-Demand estimate: the estimate failed: denied"
    ]
    capacity_checker.get_spot_placement_score.assert_not_called()


def test_pcs_ranking_asks_ec2_nothing_when_no_region_needs_a_launch() -> None:
    checker = _checker()
    regions = [
        _region("us-east-1", pcs=_pcs(groups=[_spot_gpu_group()])),
        _region("eu-west-1", pcs=_pcs(max_nodes=2, running=2, idle=0)),
    ]
    with patch("cli.capacity.multi_region.CapacityChecker") as factory:
        result = _recommend(checker, regions, backend=BACKEND_PCS)
    factory.assert_not_called()
    assert [r["launch_outlook"]["outlook"] for r in result["all_regions"]] == [
        "not_assessed",
        "not_assessed",
    ]
    assert "EC2 launch outlook" not in result["reason"]


def test_queue_reasons_cover_every_band() -> None:
    checker = _checker()
    assert checker._queue_reasons(_region("r", unavailable=["queue", "jobs"])) == [
        "job queue telemetry unavailable"
    ]
    # The running-job count is its own signal (the health monitor's ActiveJobs).
    assert checker._queue_reasons(_region("r", unavailable=["queue"])) == [
        "job queue telemetry unavailable",
        "no running jobs",
    ]
    assert checker._queue_reasons(_region("r", unavailable=["jobs"])) == ["empty queue"]
    assert checker._queue_reasons(_region("r")) == ["empty queue", "no running jobs"]
    assert checker._queue_reasons(_region("r", queue_depth=4, running_jobs=4)) == [
        "low queue depth (4)",
        "few running jobs (4)",
    ]
    assert checker._queue_reasons(_region("r", queue_depth=5, running_jobs=5)) == []


# ---------------------------------------------------------------------------
# CLI and MCP surfaces
# ---------------------------------------------------------------------------


def test_recommend_region_backend_hyperpod_verbose_lists_the_hyperpod_signals(
    runner: CliRunner,
) -> None:
    checker = MagicMock()
    checker.recommend_region_for_job.return_value = {
        "region": "eu-west-1",
        "reason": "HyperPod cluster InService (2 of 2 nodes, 2 GPUs)",
        "all_regions": [
            {
                "region": "eu-west-1",
                "score": 0.0,
                "queue_depth": 0,
                "gpus_available": 2,
                "hyperpod": {"status": "InService", "nodes_current": 2, "nodes_target": 2},
            },
            {
                "region": "us-east-1",
                "score": 2000.0,
                "queue_depth": 3,
                "gpus_available": None,
                "hyperpod": {"status": None, "nodes_current": 0, "nodes_target": 0},
            },
        ],
        "ineligible_regions": [
            {"region": "us-west-2", "reason": "SageMaker HyperPod is not deployed"}
        ],
    }
    with patch("cli.capacity.get_multi_region_capacity_checker", return_value=checker):
        result = runner.invoke(
            cli,
            [
                "--verbose",
                "capacity",
                "recommend-region",
                "--backend",
                "hyperpod",
                "--gpu-count",
                "2",
            ],
        )
    assert result.exit_code == 0, result.output
    checker.recommend_region_for_job.assert_called_once_with(
        gpu_required=False, min_gpus=0, instance_type=None, gpu_count=2, backend="hyperpod"
    )
    assert "Recommended region: eu-west-1" in result.output
    assert (
        "  eu-west-1: score=0.0000, hyperpod=InService, nodes=2/2, gpus=2, queue=0" in result.output
    )
    assert (
        "  us-east-1: score=2000.0000, hyperpod=unknown, nodes=0/0, gpus=?, queue=3"
        in result.output
    )
    assert "  us-west-2: not eligible (SageMaker HyperPod is not deployed)" in result.output


def test_recommend_region_backend_pcs_verbose_lists_the_pcs_signals(runner: CliRunner) -> None:
    checker = MagicMock()
    checker.recommend_region_for_job.return_value = {
        "region": "eu-west-1",
        "reason": "PCS cluster ACTIVE",
        "all_regions": [
            {
                "region": "eu-west-1",
                "score": 0.0,
                "headroom": 6,
                "pcs": {"status": "ACTIVE", "slurm_pending_jobs": 0},
                "launch_outlook": {
                    "outlook": "good",
                    "summary": "node group gpu, g6e.12xlarge: Spot placement score 9 of 10",
                    "not_known": ["cpu c6i.large Spot placement score: in no instance pool"],
                },
            },
            {"region": "us-east-1", "score": 3000.0, "headroom": None, "pcs": {}},
        ],
        "ineligible_regions": [],
    }
    with patch("cli.capacity.get_multi_region_capacity_checker", return_value=checker):
        result = runner.invoke(
            cli, ["--verbose", "capacity", "recommend-region", "--backend", "pcs"]
        )
    assert result.exit_code == 0, result.output
    assert (
        "  eu-west-1: score=0.0000, pcs=ACTIVE, pending=0, headroom=6, outlook=good\n"
        "      node group gpu, g6e.12xlarge: Spot placement score 9 of 10\n"
        "      not known: cpu c6i.large Spot placement score: in no instance pool\n"
        "  us-east-1: score=3000.0000, pcs=unknown, pending=?, headroom=?, outlook=?\n"
    ) in result.output


def test_recommend_region_backend_pcs_json_carries_the_launch_outlook(runner: CliRunner) -> None:
    checker = MagicMock()
    outlook = {"outlook": "poor", "penalty": 250.0, "summary": "s", "groups": [], "not_known": []}
    checker.recommend_region_for_job.return_value = {
        "region": "eu-west-1",
        "reason": "PCS cluster ACTIVE",
        "launch_outlook": outlook,
        "all_regions": [{"region": "eu-west-1", "score": 250.0, "launch_outlook": outlook}],
    }
    with patch("cli.capacity.get_multi_region_capacity_checker", return_value=checker):
        result = runner.invoke(
            cli, ["-o", "json", "capacity", "recommend-region", "--backend", "pcs"]
        )
    assert result.exit_code == 0, result.output
    document = json.loads(result.output)
    assert document["launch_outlook"] == outlook
    assert document["all_regions"][0]["launch_outlook"]["penalty"] == 250.0


def test_recommend_region_rejects_an_unknown_backend(runner: CliRunner) -> None:
    result = runner.invoke(cli, ["capacity", "recommend-region", "--backend", "slurm"])
    assert result.exit_code == 2
    assert "Invalid value for '--backend'" in result.output


def test_recommend_region_reports_no_eligible_region(runner: CliRunner) -> None:
    checker = MagicMock()
    checker.recommend_region_for_job.side_effect = NoEligibleRegionError(
        "No deployed Region runs AWS PCS (us-east-1: AWS PCS is not deployed)", []
    )
    with patch("cli.capacity.get_multi_region_capacity_checker", return_value=checker):
        result = runner.invoke(cli, ["capacity", "recommend-region", "--backend", "pcs"])
    assert result.exit_code == 1
    assert "Failed to get recommendation: No deployed Region runs AWS PCS" in result.output


class TestSlurmSubmitAutoRegion:
    @pytest.fixture
    def api(self) -> Iterator[MagicMock]:
        client = MagicMock()
        client.call_api.return_value = {"job_id": 7, "name": "hello", "backend": "pcs"}
        with patch("cli.aws_client.get_aws_client", return_value=client):
            yield client

    @pytest.fixture
    def script(self, tmp_path: Any) -> Any:
        path = tmp_path / "hello.sbatch"
        path.write_text("#!/bin/bash\necho hi\n")
        return path

    def test_picks_a_pcs_region_and_submits_there(self, runner, api, script) -> None:
        checker = MagicMock()
        checker.recommend_region_for_job.return_value = {
            "region": "eu-west-1",
            "reason": "PCS cluster ACTIVE, 6 more can launch",
        }
        with patch("cli.capacity.get_multi_region_capacity_checker", return_value=checker):
            result = runner.invoke(cli, ["slurm", "submit", str(script), "--auto-region"])
        assert result.exit_code == 0, result.output
        checker.recommend_region_for_job.assert_called_once_with(backend="pcs")
        assert "Selected region: eu-west-1 (PCS cluster ACTIVE, 6 more can launch)" in result.output
        request = api.call_api.call_args.kwargs
        assert request["region"] == "eu-west-1"
        assert request["params"] == {"backend": "pcs"}
        assert "to the default partition in eu-west-1 (pcs)" in result.output

    def test_explicit_region_wins(self, runner, api, script) -> None:
        with patch("cli.capacity.get_multi_region_capacity_checker") as factory:
            result = runner.invoke(
                cli, ["slurm", "submit", str(script), "--auto-region", "-r", "us-east-1"]
            )
        assert result.exit_code == 0, result.output
        factory.assert_not_called()
        assert api.call_api.call_args.kwargs["region"] == "us-east-1"
        assert "params" not in api.call_api.call_args.kwargs

    def test_slinky_has_no_recommendation(self, runner, api, script) -> None:
        result = runner.invoke(
            cli, ["slurm", "submit", str(script), "--auto-region", "--backend", "slinky"]
        )
        assert result.exit_code == 2
        assert "cannot be combined with --backend slinky" in result.output
        api.call_api.assert_not_called()

    def test_recommendation_failure_stops_the_submit(self, runner, api, script) -> None:
        checker = MagicMock()
        checker.recommend_region_for_job.side_effect = NoEligibleRegionError(
            "No deployed Region runs AWS PCS (us-east-1: AWS PCS is not deployed)", []
        )
        with patch("cli.capacity.get_multi_region_capacity_checker", return_value=checker):
            result = runner.invoke(cli, ["slurm", "submit", str(script), "--auto-region"])
        assert result.exit_code == 1
        assert "Failed to recommend a Region: No deployed Region runs AWS PCS" in result.output
        api.call_api.assert_not_called()


def test_mcp_recommend_region_passes_the_backend() -> None:
    import gco_mcp.run_mcp as run_mcp

    with patch("gco_mcp.cli_runner.subprocess.run") as run:
        run.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
        run_mcp.recommend_region(backend="hyperpod", gpu_count=8)
        cmd = run.call_args[0][0]
    assert cmd[cmd.index("--backend") : cmd.index("--backend") + 2] == ["--backend", "hyperpod"]
    assert cmd[cmd.index("--gpu-count") : cmd.index("--gpu-count") + 2] == ["--gpu-count", "8"]
    with patch("gco_mcp.cli_runner.subprocess.run") as run:
        run.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
        run_mcp.recommend_region()
        assert "--backend" not in run.call_args[0][0]


# ---------------------------------------------------------------------------
# PCS headroom and idle-node rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("node", "idle"),
    [
        ({"state": ["IDLE"]}, True),
        ({"state": "IDLE"}, True),
        ({"state": ["IDLE", "CLOUD"]}, True),
        # A not-yet-launched PCS node: idle in Slurm, but there is no instance.
        ({"state": ["IDLE", "CLOUD", "POWERED_DOWN"]}, False),
        ({"state": ["IDLE", "POWERING_UP"]}, False),
        ({"state": ["IDLE", "DRAIN"]}, False),
        ({"state": ["idle", "not_responding"]}, False),
        ({"state": ["MIXED"]}, False),
        ({"state": ["IDLE"], "scaled_in": True}, False),
        ({}, False),
        ("cpu-0", False),
    ],
)
def test_slurm_node_is_idle_reads_the_whole_state(node: Any, idle: bool) -> None:
    assert backends.slurm_node_is_idle(node) is idle


def test_whole_number_accepts_only_non_negative_ints() -> None:
    assert backends._whole_number(4) == 4
    assert backends._whole_number(0) == 0
    assert [backends._whole_number(v) for v in (None, -1, True, "4", 4.0)] == [None] * 5


def test_node_group_headroom_is_unknown_without_a_maximum_or_a_count() -> None:
    active = PcsNodeGroup("g", "g", "ACTIVE", ["c6i.large"], 0, 8, running=3)
    assert (active.active, active.headroom) == (True, 5)
    assert PcsNodeGroup("g", "g", "ACTIVE", [], 0, None, running=0).headroom is None
    assert PcsNodeGroup("g", "g", "ACTIVE", [], 0, 8, running=None).headroom is None
    # A group that is not ACTIVE launches nothing, known maximum or not.
    assert PcsNodeGroup("g", "g", "UPDATING", [], 0, None, running=0).headroom == 0


def _group_detail(group_id: str, name: str, status: str, scaling: dict[str, Any]) -> dict[str, Any]:
    detail = _detail(group_id, name, ["c6i.large"], 0, 1)
    detail["computeNodeGroup"]["status"] = status
    detail["computeNodeGroup"]["scalingConfiguration"] = scaling
    return detail


def _expect_groups(clients: _Clients, *details: dict[str, Any]) -> None:
    pcs = clients["pcs"]
    pcs.add_response("get_cluster", _cluster(), {"clusterIdentifier": _PCS_CLUSTER})
    pcs.add_response(
        "list_compute_node_groups",
        {
            "computeNodeGroups": [
                _summary(d["computeNodeGroup"]["id"], d["computeNodeGroup"]["name"])
                for d in details
            ]
        },
        {"clusterIdentifier": _PCS_CLUSTER},
    )
    for detail in details:
        pcs.add_response(
            "get_compute_node_group",
            detail,
            {
                "clusterIdentifier": _PCS_CLUSTER,
                "computeNodeGroupIdentifier": detail["computeNodeGroup"]["id"],
            },
        )
    clients["ec2"].add_response("describe_instances", _instances(_CPU_GROUP), {"Filters": ANY})


def test_pcs_headroom_counts_only_active_groups(pcs_clients: _Clients) -> None:
    _expect_groups(
        pcs_clients,
        _group_detail(_CPU_GROUP, "cpu", "ACTIVE", {"minInstanceCount": 0, "maxInstanceCount": 4}),
        _group_detail(
            _GPU_GROUP, "gpu", "UPDATING", {"minInstanceCount": 0, "maxInstanceCount": 8}
        ),
    )
    capacity = pcs_capacity(
        _REGION, _PCS_OUTPUTS, client_factory=pcs_clients.factory, slurm_status=dict
    )
    # Every group still counts toward the maximum and the launched nodes.
    assert (capacity.max_nodes, capacity.running_nodes, capacity.headroom) == (12, 1, 3)
    assert capacity.inactive_node_groups == ["gpu"]
    assert capacity.unavailable_signals == []


def test_pcs_missing_maximum_is_unknown_headroom_not_zero() -> None:
    # The PCS model requires maxInstanceCount, so botocore's Stubber cannot send
    # a record without one; a plain fake stands in for a partial answer.
    pcs, ec2 = MagicMock(), MagicMock()
    pcs.get_cluster.return_value = _cluster()
    pcs.get_paginator.return_value.paginate.return_value = [
        {"computeNodeGroups": [_summary(_CPU_GROUP, "cpu"), _summary(_GPU_GROUP, "gpu")]}
    ]
    pcs.get_compute_node_group.side_effect = [
        _group_detail(_CPU_GROUP, "cpu", "ACTIVE", {"minInstanceCount": 0}),
        _group_detail(_GPU_GROUP, "gpu", "ACTIVE", {"minInstanceCount": 0, "maxInstanceCount": 2}),
    ]
    ec2.get_paginator.return_value.paginate.return_value = [_instances(_CPU_GROUP)]
    clients = {"pcs": pcs, "ec2": ec2}
    capacity = pcs_capacity(
        _REGION,
        _PCS_OUTPUTS,
        client_factory=lambda service, **_kwargs: clients[service],
        slurm_status=dict,
    )
    assert capacity.node_groups[0].max_nodes is None
    assert (capacity.max_nodes, capacity.running_nodes, capacity.headroom) == (None, 1, None)
    assert capacity.unavailable_signals == ["nodes"]
    assert capacity.errors == [
        "maxInstanceCount of PCS compute node group(s) cpu could not be read; "
        "headroom unknown, not zero"
    ]


def test_pcs_idle_nodes_come_from_the_node_list(pcs_clients: _Clients) -> None:
    pcs_clients["pcs"].add_response("get_cluster", _cluster(), {"clusterIdentifier": _PCS_CLUSTER})
    pcs_clients["pcs"].add_response(
        "list_compute_node_groups", {"computeNodeGroups": []}, {"clusterIdentifier": _PCS_CLUSTER}
    )
    nodes = {
        "nodes": [
            {"name": "cpu-1", "state": ["IDLE"]},
            {"name": "cpu-2", "state": ["IDLE", "CLOUD", "POWERED_DOWN"]},
            {"name": "cpu-3", "state": ["IDLE", "DRAIN"]},
            {"name": "cpu-4", "state": ["ALLOCATED"]},
        ]
    }
    capacity = pcs_capacity(
        _REGION,
        _PCS_OUTPUTS,
        client_factory=pcs_clients.factory,
        # The status document counts IDLE once per flag: 3 here.
        slurm_status=lambda: {**_SLURM_STATUS, "nodes": {"by_state": {"IDLE": 3}}},
        slurm_nodes=lambda: nodes,
    )
    assert capacity.slurm_idle_nodes == 1
    assert capacity.slurm_pending_jobs == 3
    assert capacity.unavailable_signals == []


@pytest.mark.parametrize("status_fails", [False, True])
def test_pcs_unreadable_node_list_is_the_slurm_signal(
    pcs_clients: _Clients, status_fails: bool
) -> None:
    pcs_clients["pcs"].add_response("get_cluster", _cluster(), {"clusterIdentifier": _PCS_CLUSTER})
    pcs_clients["pcs"].add_response(
        "list_compute_node_groups", {"computeNodeGroups": []}, {"clusterIdentifier": _PCS_CLUSTER}
    )

    def slurm_status() -> dict[str, Any]:
        if status_fails:
            raise RuntimeError("502")
        return _SLURM_STATUS

    capacity = pcs_capacity(
        _REGION,
        _PCS_OUTPUTS,
        client_factory=pcs_clients.factory,
        slurm_status=slurm_status,
        slurm_nodes=lambda: {"nodes": "cpu-1"},
    )
    assert capacity.slurm_idle_nodes is None
    # One signal however many Slurm reads failed.
    assert capacity.unavailable_signals == ["slurm"]
    assert capacity.errors[-1] == (
        "Slurm nodes of the PCS backend could not be read: the Slurm nodes answer has no node list"
    )


def test_pcs_read_wires_the_slurm_nodes_call() -> None:
    checker = _checker()
    aws_client, client = _aws_client([{"OutputKey": "PcsClusterId", "OutputValue": _PCS_CLUSTER}])
    aws_client.call_api.return_value = {"nodes": []}
    checker._session.client = client
    read = PcsCapacity(deployed=True, cluster_id=_PCS_CLUSTER)
    with (
        patch("cli.aws_client.get_aws_client", return_value=aws_client),
        patch("cli.capacity.multi_region.pcs_capacity", return_value=read) as probe,
    ):
        checker.get_region_capacity(_REGION, backend=BACKEND_PCS)
    assert probe.call_args.kwargs["slurm_nodes"]() == {"nodes": []}
    aws_client.call_api.assert_called_once_with(
        "GET", "/api/v1/slurm/nodes", region=_REGION, params={"backend": "pcs"}
    )


def _shaped_pcs(*groups: PcsNodeGroup, unavailable: list[str] | None = None) -> PcsCapacity:
    capacity = PcsCapacity(
        deployed=True,
        cluster_id=_PCS_CLUSTER,
        status="ACTIVE",
        healthy=True,
        slurm_pending_jobs=0,
        slurm_running_jobs=0,
        slurm_idle_nodes=3,
    )
    backends._sum_headroom(capacity, list(groups))
    capacity.unavailable_signals.extend(unavailable or [])
    return capacity


def _unread_outlook_checker() -> MagicMock:
    """A capacity checker that reads no EC2 signal, so every launch outlook is unknown."""
    capacity_checker = MagicMock()
    capacity_checker.instance_pool_for.return_value = None
    capacity_checker.estimate_on_demand_capacity.return_value = None
    return capacity_checker


def _recommend_shaped(
    checker: MultiRegionCapacityChecker,
    regions: list[RegionCapacity],
    *,
    capacity_checker: MagicMock | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """The PCS ranking of ``regions``; the launch outlook reads ``capacity_checker``.

    A shape does not let an idle node stand in for a launch, so the outlook is
    read; by default from a checker that reads nothing.
    """
    with (
        patch.object(checker, "get_all_regions_capacity", return_value=regions),
        patch(
            "cli.capacity.multi_region.CapacityChecker",
            return_value=capacity_checker or _unread_outlook_checker(),
        ),
    ):
        return checker.recommend_region_for_job(backend=BACKEND_PCS, **kwargs)


def test_pcs_instance_type_filters_headroom_per_matching_group() -> None:
    checker = _checker()
    cpu = PcsNodeGroup(_CPU_GROUP, "cpu", "ACTIVE", ["c6i.large"], 0, 16, running=0)
    gpu = PcsNodeGroup(_GPU_GROUP, "gpu", "ACTIVE", ["p5.48xlarge"], 0, 2, running=1)
    full = PcsNodeGroup(_GPU_GROUP, "gpu", "ACTIVE", ["p5.48xlarge"], 0, 2, running=2)
    regions = [
        _region("us-east-1", pcs=_shaped_pcs(cpu, gpu)),
        # Most total headroom, but none of it is p5: 500 for the matching groups being full.
        _region("us-west-2", pcs=_shaped_pcs(cpu, cpu, full)),
        _region("eu-west-1", pcs=_shaped_pcs(cpu)),
    ]
    result = _recommend_shaped(checker, regions, instance_type="p5.48xlarge")
    assert [r["region"] for r in result["all_regions"]] == ["us-east-1", "us-west-2"]
    assert [r["score"] for r in result["all_regions"]] == [0.0, 500.0]
    best, full_region = result["all_regions"]
    assert (best["matching_node_groups"], best["matching_headroom"]) == (["gpu"], 1)
    assert best["required_instances"] == 1
    # The unfiltered keys keep their meaning.
    assert (best["headroom"], full_region["headroom"]) == (17, 32)
    assert full_region["exhausted"] is True
    assert result["ineligible_regions"] == [
        {"region": "eu-west-1", "reason": "no PCS compute node group launches p5.48xlarge"}
    ]
    assert result["reason"] == (
        "PCS cluster ACTIVE, 1 of 18 compute nodes launched, 17 more can launch, "
        "1 more instances can launch in gpu (needs 1), no pending Slurm jobs, 3 idle Slurm nodes, "
        "EC2 launch outlook unknown (no signal was read)"
    )
    # Without a shape the same Regions rank on total headroom, as before.
    plain = _recommend_shaped(checker, regions)
    assert [r["region"] for r in plain["all_regions"]] == ["us-west-2", "us-east-1", "eu-west-1"]
    assert "matching_headroom" not in plain["all_regions"][0]


def test_pcs_gpu_count_needs_enough_instances_of_a_gpu_type() -> None:
    checker = _checker()
    gpus = {"c6i.large": 0, "p5.48xlarge": 8, "g6.xlarge": 1, "p6.new": None}
    mixed = PcsNodeGroup(_GPU_GROUP, "gpu", "ACTIVE", ["c6i.large", "p5.48xlarge"], 0, 3, 1)
    regions = [
        _region("us-east-1", pcs=_shaped_pcs(mixed)),
        _region(
            "us-west-2", pcs=_shaped_pcs(PcsNodeGroup("g", "g6", "ACTIVE", ["g6.xlarge"], 0, 4, 0))
        ),
        # A GPU count EC2 could not give: headroom for the shape unknown.
        _region(
            "eu-west-1", pcs=_shaped_pcs(PcsNodeGroup("n", "new", "ACTIVE", ["p6.new"], 0, 4, 0))
        ),
        _region(
            "ap-south-1",
            pcs=_shaped_pcs(PcsNodeGroup("c", "cpu", "ACTIVE", ["c6i.large"], 0, 4, 0)),
        ),
    ]
    with patch.object(checker, "_ml_gpu_lookup", return_value=gpus.get):
        result = _recommend_shaped(checker, regions, gpu_count=16)
    by_region = {r["region"]: r for r in result["all_regions"]}
    # 16 GPUs are two p5 instances; the group can still launch two.
    assert by_region["us-east-1"]["required_instances"] == 2
    assert by_region["us-east-1"]["matching_headroom"] == 2
    assert by_region["us-east-1"]["score"] == 0.0
    # 16 one-GPU instances against room for 4.
    assert by_region["us-west-2"]["required_instances"] == 16
    assert by_region["us-west-2"]["exhausted"] is True
    assert by_region["eu-west-1"]["matching_headroom"] is None
    assert by_region["eu-west-1"]["score"] == 1000.0
    assert result["region"] == "us-east-1"
    assert result["ineligible_regions"] == [
        {
            "region": "ap-south-1",
            "reason": "no PCS compute node group launches an instance type with GPUs",
        }
    ]
    # min_gpus is the same ask under its older name.
    with patch.object(checker, "_ml_gpu_lookup", return_value=gpus.get):
        assert _recommend_shaped(checker, regions, min_gpus=16)["region"] == "us-east-1"


def test_pcs_shape_with_unreadable_groups_keeps_the_region_with_its_penalty() -> None:
    checker = _checker()
    unread = _shaped_pcs(unavailable=["nodes"])
    unread.headroom = unread.max_nodes = None
    unknown_max = _shaped_pcs(PcsNodeGroup("g", "gpu", "ACTIVE", ["p5.48xlarge"], 0, None, 0))
    regions = [_region("us-east-1", pcs=unread), _region("us-west-2", pcs=unknown_max)]
    result = _recommend_shaped(checker, regions, instance_type="p5.48xlarge")
    by_region = {r["region"]: r for r in result["all_regions"]}
    assert "matching_headroom" not in by_region["us-east-1"]
    # The unknown maximum already costs the nodes signal; the shape adds nothing.
    assert by_region["us-west-2"]["matching_headroom"] is None
    assert [by_region[r]["score"] for r in ("us-east-1", "us-west-2")] == [1000.0, 1000.0]
    assert result["region"] == "us-east-1"
    assert result["reason"].startswith("PCS cluster ACTIVE, node groups unreadable, ")
    result = _recommend_shaped(checker, regions[1:], instance_type="p5.48xlarge")
    assert result["reason"] == (
        "PCS cluster ACTIVE, 0 compute nodes launched, headroom unknown, "
        "unknown more instances can launch in gpu (needs 1), no pending Slurm jobs, "
        "3 idle Slurm nodes, EC2 launch outlook unknown (no signal was read)"
    )


def test_pcs_reason_names_inactive_groups() -> None:
    checker = _checker()
    pcs = _shaped_pcs(
        PcsNodeGroup("a", "cpu", "ACTIVE", ["c6i.large"], 0, 2, 0),
        PcsNodeGroup("b", "", "DELETING", ["c6i.large"], 0, 2, 0),
    )
    result = _recommend_shaped(checker, [_region("us-east-1", pcs=pcs)])
    assert result["reason"] == (
        "PCS cluster ACTIVE, 0 of 4 compute nodes launched, 2 more can launch, "
        "node groups not ACTIVE: b, no pending Slurm jobs, 3 idle Slurm nodes"
    )


def test_pcs_shape_ignores_an_unrelated_groups_unknown_maximum() -> None:
    checker = _checker()
    # The CPU group's maximum is unknown (the ``nodes`` signal); the p5 group's is known.
    pcs = _shaped_pcs(
        PcsNodeGroup("c", "cpu", "ACTIVE", ["c6i.large"], 0, None, 0),
        PcsNodeGroup("p", "p5", "ACTIVE", ["p5.48xlarge"], 0, 4, 1),
    )
    assert pcs.unavailable_signals == ["nodes"]
    region = _region("us-east-1", pcs=pcs)
    [entry] = _recommend_shaped(checker, [region], instance_type="p5.48xlarge")["all_regions"]
    assert (entry["matching_headroom"], entry["score"]) == (3, 0.0)
    assert entry["unavailable_scored_signals"] == 0
    # Unshaped, the same unknown maximum still costs the Region the signal.
    [plain] = _recommend_shaped(checker, [region])["all_regions"]
    assert (plain["score"], plain["unavailable_scored_signals"]) == (1000.0, 1)


def test_pcs_shape_matches_the_instance_type_case_insensitively() -> None:
    checker = _checker()
    pcs = _shaped_pcs(PcsNodeGroup("p", "p5", "ACTIVE", ["p5.48xlarge"], 0, 2, 0))
    result = _recommend_shaped(
        checker, [_region("us-east-1", pcs=pcs)], instance_type="P5.48XLarge"
    )
    assert result["all_regions"][0]["matching_node_groups"] == ["p5"]


def test_pcs_reason_says_unknown_for_an_inactive_groups_unknown_maximum() -> None:
    checker = _checker()
    pcs = _shaped_pcs(
        PcsNodeGroup("c", "cpu", "ACTIVE", ["c6i.large"], 0, 4, 1),
        PcsNodeGroup("p", "p5", "UPDATING", ["p5.48xlarge"], 0, None, 0),
    )
    # A group that is not ACTIVE adds no headroom, so the headroom stays known.
    assert (pcs.max_nodes, pcs.headroom, pcs.unavailable_signals) == (None, 3, [])
    result = _recommend_shaped(checker, [_region("us-east-1", pcs=pcs)])
    assert result["reason"].startswith(
        "PCS cluster ACTIVE, 1 of unknown compute nodes launched, 3 more can launch, "
        "node groups not ACTIVE: p5, "
    )


def test_pcs_gpu_count_ignores_full_groups_when_others_have_room() -> None:
    checker = _checker()
    gpus = {"p5.4xlarge": 1, "g7e.2xlarge": 1, "g7e.48xlarge": 8}
    full_p5 = PcsNodeGroup("a", "p5-small", "ACTIVE", ["p5.4xlarge"], 0, 0, 0)
    full_g7e = PcsNodeGroup("b", "g7e-small", "ACTIVE", ["g7e.2xlarge"], 0, 0, 0)
    big = PcsNodeGroup("c", "g7e-big", "ACTIVE", ["g7e.48xlarge"], 0, 6, 0)
    unknown = PcsNodeGroup("d", "unk", "ACTIVE", ["g7e.2xlarge"], 0, None, 0)
    regions = [
        _region("us-east-1", pcs=_shaped_pcs(full_p5, full_g7e, big)),
        # Every matching group is full: the smallest type still sets the size.
        _region("us-west-2", pcs=_shaped_pcs(full_p5, full_g7e)),
        # Unknown headroom may be room, so its 1-GPU type stays in the set.
        _region("eu-west-1", pcs=_shaped_pcs(unknown, big)),
    ]
    with patch.object(checker, "_ml_gpu_lookup", return_value=gpus.get):
        result = _recommend_shaped(checker, regions, gpu_count=8)
    by_region = {r["region"]: r for r in result["all_regions"]}
    assert by_region["us-east-1"]["required_instances"] == 1
    assert by_region["us-east-1"]["exhausted"] is False
    assert by_region["us-west-2"]["required_instances"] == 8
    assert by_region["us-west-2"]["exhausted"] is True
    assert by_region["eu-west-1"]["required_instances"] == 8
    assert result["region"] == "us-east-1"


def test_pcs_gpu_count_leaves_a_full_group_out_when_another_has_unknown_headroom() -> None:
    checker = _checker()
    gpus = {"p5.4xlarge": 1, "g7e.48xlarge": 8}
    full = PcsNodeGroup("a", "full-1gpu", "ACTIVE", ["p5.4xlarge"], 0, 0, 0)
    unknown = PcsNodeGroup("d", "unknown-8gpu", "ACTIVE", ["g7e.48xlarge"], 0, None, 0)
    regions = [_region("us-east-1", pcs=_shaped_pcs(full, unknown))]
    with patch.object(checker, "_ml_gpu_lookup", return_value=gpus.get):
        result = _recommend_shaped(checker, regions, gpu_count=8)
    ranked = result["all_regions"][0]
    assert ranked["matching_node_groups"] == ["full-1gpu", "unknown-8gpu"]
    # The full 1-GPU group is left out; the unknown-headroom 8-GPU type sizes
    # the request as one instance and may yet have room.
    assert ranked["required_instances"] == 1
    assert ranked["matching_headroom"] is None
    assert ranked["exhausted"] is False
    assert ranked["score"] == 1000.0
    assert result["reason"] == (
        "PCS cluster ACTIVE, 0 compute nodes launched, headroom unknown, "
        "unknown more instances can launch in full-1gpu, unknown-8gpu (needs 1), "
        "no pending Slurm jobs, 3 idle Slurm nodes, EC2 launch outlook unknown (no signal was read)"
    )


def test_pcs_shape_reads_the_launch_outlook_of_the_matching_groups_and_type_only() -> None:
    checker = _checker()
    cpu = PcsNodeGroup(_CPU_GROUP, "cpu", "ACTIVE", ["c6i.large"], 0, 16, 0, "SPOT")
    gpu = PcsNodeGroup(
        _GPU_GROUP, "gpu", "ACTIVE", ["g6e.12xlarge", "p5.48xlarge"], 0, 2, 0, "SPOT"
    )
    # Three idle nodes, which need not be p5 nodes, so the outlook is still read.
    regions = [_region("us-east-1", pcs=_shaped_pcs(cpu, gpu))]
    capacity_checker = _launch_checker({"us-east-1": 9})
    result = _recommend_shaped(
        checker, regions, capacity_checker=capacity_checker, instance_type="p5.48xlarge"
    )
    outlook = result["launch_outlook"]
    assert outlook["outlook"] == "good"
    assert [group["name"] for group in outlook["groups"]] == ["gpu"]
    assert [read["instance_type"] for read in outlook["groups"][0]["readings"]] == ["p5.48xlarge"]
    capacity_checker.get_spot_placement_score.assert_called_once_with(
        "p5.48xlarge", "us-east-1", target_capacity=1
    )
    assert result["reason"].endswith(
        ", EC2 launch outlook good (node group gpu, p5.48xlarge: "
        "Spot placement score 9 of 10 for pool multi-gpu-4x)"
    )
    # Without a shape the idle nodes need no launch, and EC2 is not asked.
    plain = _recommend_shaped(checker, regions, capacity_checker=capacity_checker)
    assert plain["launch_outlook"]["outlook"] == "not_assessed"
    assert capacity_checker.get_spot_placement_score.call_count == 1


def test_pcs_shape_error_is_truthful_when_pcs_is_deployed() -> None:
    checker = _checker()
    cpu = PcsNodeGroup("c", "cpu", "ACTIVE", ["c6i.large"], 0, 4, 0)
    regions = [_region("us-east-1", pcs=_shaped_pcs(cpu))]
    with pytest.raises(NoEligibleRegionError) as excinfo:
        _recommend_shaped(checker, regions, instance_type="c7a.4xlarge")
    message = str(excinfo.value)
    assert "No deployed Region" not in message
    assert "Turn on pcs" not in message
    assert "no PCS compute node group launches c7a.4xlarge" in message
    assert "--instance-type" in message
    assert excinfo.value.ineligible == [
        {"region": "us-east-1", "reason": "no PCS compute node group launches c7a.4xlarge"}
    ]


def test_pcs_not_deployed_error_keeps_its_wording_with_a_shape() -> None:
    checker = _checker()
    with pytest.raises(NoEligibleRegionError, match="No deployed Region runs AWS PCS") as excinfo:
        _recommend_shaped(checker, [_region("us-east-1")], instance_type="c7a.4xlarge")
    assert "Turn on pcs in cdk.json" in str(excinfo.value)
