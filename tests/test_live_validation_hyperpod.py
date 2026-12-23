"""`scripts/live_release_validation/{checks/hyperpod.py,actions/hyperpod.py,actions/preflight.py,inventory/scanners.py}`:
The SageMaker HyperPod pieces of the live release validation harness.
`checks/hyperpod.py`: the canonical `hyperpod_overrides` the release run
carries (an `ml.g4dn.xlarge` and an `ml.m5.xlarge` instance group), the merged
block (cdk.json, its `hyperpod_regions` overlay, then the override; an invalid
block named), the enablement and its source, and the probe against a scripted
SageMaker client, a scripted kubectl and a patched `_run_api_transport_lifecycle`
(the cluster described `InService` with every group at its target count and
every node `Running`, each unhealthy state named before any Job runs; every
HyperPod node carrying the `gco.aws/accelerator` value of its instance type and
running exactly the health-monitoring agent the shipped manifest's node
affinity selects for its labels (In, NotIn, Exists and DoesNotExist evaluated
as Kubernetes does, terms ORed and expressions ANDed, what the check cannot
evaluate refused), `Ready` on the pinned tag without restarts, each other
agent state named; the probe Job's argv, a Job placed on a Spot or
unknown node or without a placement report refused). `actions/hyperpod.py`:
validated with the override, skipped with the source without it, a probe
failure propagated. `actions/preflight.py::_hyperpod_preflight`: every Region
with HyperPod on checked with the merged block, Regions without it recorded, a
failing check named, and the HyperPod preflight bound under its own name so a
patch cannot catch the PCS one.
`inventory/scanners.py::_list_project_hyperpod_resources`: clusters owned by
project name (no tag lookup) or `gco:project` tag, a foreign one excluded, a
cluster without identity refused, none at all.

``checks/hyperpod.py``: the release override, the merged block, the
enablement and its source, and the probe (SageMaker's view of the cluster,
the probe Job through the shared lifecycle, the placement report).
``actions/hyperpod.py``: validated or skipped with the source.
``actions/preflight.py::_hyperpod_preflight``: every Region with HyperPod on
checked with the merged block. ``inventory/scanners.py``: HyperPod clusters
owned by name or tag.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

from cli.hyperpod_preflight import FAIL, PASS, WARN, Check, HyperpodPreflightReport
from gco.hyperpod_accelerators import AGENT_DAEMONSETS, accelerator_class
from gco.hyperpod_config import HEALTH_MONITORING_AGENT_TAG
from scripts.live_release_validation.actions import hyperpod as actions_hyperpod
from scripts.live_release_validation.actions import preflight as actions_preflight
from scripts.live_release_validation.checks import hyperpod as checks_hyperpod
from scripts.live_release_validation.inventory import scanners as inventory_scanners
from tests._live_validation_patching import patch_live_validation_helper

_REGION = "us-east-1"
_ACCOUNT = "123456789012"
_PROJECT = "gco-live"
_CLUSTER = f"{_PROJECT}-hyperpod"
_ARN = f"arn:aws:sagemaker:{_REGION}:{_ACCOUNT}:cluster/abc123"
_OVERRIDES = checks_hyperpod.hyperpod_overrides_json()
_REPO_ROOT = Path(__file__).resolve().parents[1]
_GPU_AGENT = "health-monitoring-agent"
_CPU_AGENT = "health-monitoring-agent-non-accelerated"


def _ctx(
    *,
    cdk_context: dict[str, Any] | None = None,
    overrides: str = _OVERRIDES,
    regions: tuple[str, ...] = (_REGION,),
) -> SimpleNamespace:
    return SimpleNamespace(
        settings=SimpleNamespace(
            run_id="run-123",
            hyperpod_overrides_json=overrides,
            kubernetes_version_override="",
            repo_root=_REPO_ROOT,
            poll_interval_seconds=0,
        ),
        cdk_context={
            "api_gateway": {"regional_api_enabled": True},
            "kubernetes_version": "1.37",
            **(cdk_context or {}),
        },
        deployment_regions=regions,
        config=SimpleNamespace(project_name=_PROJECT, global_region=_REGION),
        session=MagicMock(),
        aws_client=MagicMock(),
        checkpoint=SimpleNamespace(state={}),
        persist=MagicMock(),
    )


def _cluster(**overrides: Any) -> dict[str, Any]:
    cluster: dict[str, Any] = {
        "ClusterArn": _ARN,
        "ClusterName": _CLUSTER,
        "ClusterStatus": "InService",
        "NodeRecovery": "Automatic",
        "InstanceGroups": [
            {
                "InstanceGroupName": "gco-hyperpod",
                "InstanceType": "ml.g4dn.xlarge",
                "CurrentCount": 1,
                "TargetCount": 1,
                "Status": "InService",
            },
            {
                "InstanceGroupName": "gco-hyperpod-cpu",
                "InstanceType": "ml.m5.xlarge",
                "CurrentCount": 1,
                "TargetCount": 1,
                "Status": "InService",
            },
        ],
    }
    cluster.update(overrides)
    return cluster


def _node(status: str = "Running", **overrides: Any) -> dict[str, Any]:
    node: dict[str, Any] = {
        "InstanceId": "i-0abc",
        "InstanceGroupName": "gco-hyperpod",
        "InstanceType": "ml.g4dn.xlarge",
        "InstanceStatus": {"Status": status},
    }
    node.update(overrides)
    return node


def _cpu_node(status: str = "Running") -> dict[str, Any]:
    return _node(
        status,
        InstanceId="i-0def",
        InstanceGroupName="gco-hyperpod-cpu",
        InstanceType="ml.m5.xlarge",
    )


def _nodes() -> list[dict[str, Any]]:
    """SageMaker's view of the two healthy release-run instances."""
    return [_node(), _cpu_node()]


def _k8s_node(name: str, instance_type: str, accelerator: str | None) -> dict[str, Any]:
    """A HyperPod node as kubectl reports it; ``accelerator=None`` leaves the label off."""
    labels = {
        "gco.aws/capacity-provider": "hyperpod",
        "node.kubernetes.io/instance-type": instance_type,
    }
    if accelerator is not None:
        labels["gco.aws/accelerator"] = accelerator
    return {"metadata": {"name": name, "labels": labels}}


def _agent_pod(
    node: str,
    app: str,
    *,
    ready: bool = True,
    restarts: int = 0,
    tag: str = HEALTH_MONITORING_AGENT_TAG,
    name: str = "",
) -> dict[str, Any]:
    return {
        "metadata": {"name": name or f"{app}-{node[-4:]}", "labels": {"app": app}},
        "spec": {
            "nodeName": node,
            "containers": [{"image": f"111122223333.dkr.ecr.{_REGION}.amazonaws.com/hma:{tag}"}],
        },
        "status": {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            "containerStatuses": [{"restartCount": restarts}],
        },
    }


_GPU_K8S = _k8s_node("hyperpod-i-0abc", "ml.g4dn.xlarge", "nvidia")
_CPU_K8S = _k8s_node("hyperpod-i-0def", "ml.m5.xlarge", "none")


class _FakeKubectl:
    """``kubectl get nodes|pods ... --output json`` over scripted item lists, one answer per poll."""

    def __init__(self, *answers: tuple[list[dict[str, Any]], list[dict[str, Any]]]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *argv: str, timeout: float, **_: Any) -> tuple[int, str, str]:
        self.calls.append(argv)
        nodes, pods = self.answers[0]
        if argv[1] == "pods" and len(self.answers) > 1:
            self.answers.pop(0)
        return 0, json.dumps({"items": nodes if argv[1] == "nodes" else pods}), ""


def _healthy_agents() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    return (
        [_GPU_K8S, _CPU_K8S],
        [_agent_pod("hyperpod-i-0abc", _GPU_AGENT), _agent_pod("hyperpod-i-0def", _CPU_AGENT)],
    )


@pytest.fixture
def agents_kubectl(monkeypatch: pytest.MonkeyPatch) -> _FakeKubectl:
    """Every probe's tunnelled kubectl, answering with two healthy agents."""
    fake = _FakeKubectl(_healthy_agents())

    @contextmanager
    def session(_ctx: Any, region: str) -> Iterator[_FakeKubectl]:
        assert region == _REGION
        yield fake

    monkeypatch.setattr(checks_hyperpod, "cluster_kubectl", session)
    return fake


def _sagemaker(
    ctx: SimpleNamespace, cluster: dict[str, Any], nodes: list[dict[str, Any]]
) -> MagicMock:
    client = MagicMock()
    client.describe_cluster.return_value = cluster
    client.get_paginator.return_value.paginate.return_value = [{"ClusterNodeSummaries": nodes}]
    ctx.session.client.return_value = client
    return client


def _lifecycle(capacity_type: str | None = "hyperpod") -> dict[str, Any]:
    return {
        "name": "gco-live-hyperpod-run-123",
        "status": "succeeded",
        "scheduling": {
            "node_name": "hyperpod-i-0abc",
            "node_capacity_type": capacity_type,
            "node_labels": {"gco.aws/capacity-provider": "hyperpod"},
        },
    }


# ---------------------------------------------------------------------------
# The run's override and the merged block
# ---------------------------------------------------------------------------


class TestOverridesAndConfig:
    def test_the_release_override_is_canonical_json(self) -> None:
        # Deep health checks are off by name, not by the block's default:
        # SageMaker refuses InstanceConnectivity for ml.g4dn.xlarge (the second
        # #502 release attempt failed CreateCluster on it) and the checks would
        # hold the run's nodes for about two hours. The CPU-only group proves the
        # agent DaemonSet for every type that is neither NVIDIA nor Neuron.
        assert _OVERRIDES == (
            '{"enabled":true,"instance_groups":[{"deep_health_checks":[],"instance_count":1,'
            '"instance_type":"ml.g4dn.xlarge","name":"gco-hyperpod"},{"deep_health_checks":[],'
            '"instance_count":1,"instance_type":"ml.m5.xlarge","name":"gco-hyperpod-cpu"}]}'
        )
        assert json.loads(_OVERRIDES) == checks_hyperpod.RELEASE_HYPERPOD_OVERRIDES

    def test_effective_config_merges_cdk_json_its_overlay_and_the_override(self) -> None:
        ctx = _ctx(
            cdk_context={
                "hyperpod": {"enabled": False, "node_recovery": "None"},
                "hyperpod_regions": {_REGION: {"availability_zone": "us-east-1b"}},
            }
        )
        config = checks_hyperpod.effective_hyperpod_config(ctx, _REGION)
        assert config["enabled"] is True
        assert config["node_recovery"] == "None"
        assert config["availability_zone"] == "us-east-1b"
        # The override replaces the instance groups wholesale.
        assert [
            (g["name"], g["instance_type"], g["instance_count"]) for g in config["instance_groups"]
        ] == [("gco-hyperpod", "ml.g4dn.xlarge", 1), ("gco-hyperpod-cpu", "ml.m5.xlarge", 1)]
        other = checks_hyperpod.effective_hyperpod_config(ctx, "eu-west-1")
        assert other["availability_zone"] is None

    def test_without_an_override_cdk_json_decides(self) -> None:
        ctx = _ctx(cdk_context={}, overrides="")
        assert checks_hyperpod.effective_hyperpod_config(ctx, _REGION)["enabled"] is False
        assert checks_hyperpod.effective_hyperpod_enablement(ctx) == {
            "enabled": False,
            "source": "cdk.json hyperpod",
            "region": _REGION,
            "cluster_name": _CLUSTER,
            "instance_groups": [
                {"name": "accelerated", "instance_type": "ml.g5.8xlarge", "instance_count": 1}
            ],
        }
        ctx = _ctx(cdk_context={"hyperpod": {"enabled": True, "cluster_name": "hp"}}, overrides="")
        state = checks_hyperpod.effective_hyperpod_enablement(ctx)
        assert (state["enabled"], state["source"], state["cluster_name"]) == (
            True,
            "cdk.json hyperpod",
            "hp",
        )
        assert checks_hyperpod.effective_hyperpod_enablement(_ctx())["source"] == (
            "run-override (hyperpod_overrides)"
        )

    def test_an_invalid_block_is_named(self) -> None:
        ctx = _ctx(cdk_context={"hyperpod": {"node_recovery": "Sometimes"}})
        with pytest.raises(
            checks_hyperpod.HyperpodValidationError, match="us-east-1: the hyperpod block"
        ):
            checks_hyperpod.effective_hyperpod_config(ctx, _REGION)


# ---------------------------------------------------------------------------
# The probe
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("agents_kubectl")
class TestProbe:
    def test_a_healthy_cluster_and_a_hyperpod_placed_job_pass(
        self, agents_kubectl: _FakeKubectl
    ) -> None:
        ctx = _ctx()
        client = _sagemaker(ctx, _cluster(), _nodes())
        lifecycle = _lifecycle()
        with patch_live_validation_helper(
            "_run_api_transport_lifecycle", return_value=lifecycle
        ) as run:
            evidence = checks_hyperpod.probe_hyperpod(ctx)
        ctx.session.client.assert_called_once_with("sagemaker", region_name=_REGION)
        client.describe_cluster.assert_called_once_with(ClusterName=_CLUSTER)
        client.get_paginator.assert_called_once_with("list_cluster_nodes")
        client.get_paginator.return_value.paginate.assert_called_once_with(ClusterName=_CLUSTER)
        assert run.call_args.args == (ctx,)
        assert run.call_args.kwargs == {
            "manifest_filename": "hyperpod-smoke-job.yaml",
            "path": "hyperpod",
            "marker_prefix": "HYPERPOD",
        }
        assert evidence == {
            "region": _REGION,
            "cluster": {
                "name": _CLUSTER,
                "arn": _ARN,
                "status": "InService",
                "node_recovery": "Automatic",
                "instance_groups": [
                    {
                        "name": "gco-hyperpod",
                        "instance_type": "ml.g4dn.xlarge",
                        "current": 1,
                        "target": 1,
                        "status": "InService",
                    },
                    {
                        "name": "gco-hyperpod-cpu",
                        "instance_type": "ml.m5.xlarge",
                        "current": 1,
                        "target": 1,
                        "status": "InService",
                    },
                ],
                "nodes": [
                    {
                        "instance_id": "i-0abc",
                        "instance_group": "gco-hyperpod",
                        "instance_type": "ml.g4dn.xlarge",
                        "status": "Running",
                    },
                    {
                        "instance_id": "i-0def",
                        "instance_group": "gco-hyperpod-cpu",
                        "instance_type": "ml.m5.xlarge",
                        "status": "Running",
                    },
                ],
            },
            "agents": [
                {
                    "node": "hyperpod-i-0abc",
                    "instance_type": "ml.g4dn.xlarge",
                    "accelerator": "nvidia",
                    "daemonset": _GPU_AGENT,
                    "pod": f"{_GPU_AGENT}-0abc",
                    "ready": True,
                    "restarts": 0,
                    "image_tag": HEALTH_MONITORING_AGENT_TAG,
                    "labels": {
                        "gco.aws/capacity-provider": "hyperpod",
                        "node.kubernetes.io/instance-type": "ml.g4dn.xlarge",
                        "gco.aws/accelerator": "nvidia",
                    },
                },
                {
                    "node": "hyperpod-i-0def",
                    "instance_type": "ml.m5.xlarge",
                    "accelerator": "none",
                    "daemonset": _CPU_AGENT,
                    "pod": f"{_CPU_AGENT}-0def",
                    "ready": True,
                    "restarts": 0,
                    "image_tag": HEALTH_MONITORING_AGENT_TAG,
                    "labels": {
                        "gco.aws/capacity-provider": "hyperpod",
                        "node.kubernetes.io/instance-type": "ml.m5.xlarge",
                        "gco.aws/accelerator": "none",
                    },
                },
            ],
            "job": lifecycle,
        }
        assert agents_kubectl.calls == [
            (
                "get",
                "nodes",
                "--selector",
                "gco.aws/capacity-provider=hyperpod",
                "--output",
                "json",
            ),
            (
                "get",
                "pods",
                "--namespace",
                "aws-hyperpod",
                "--selector",
                f"app in ({_GPU_AGENT},{_CPU_AGENT},health-monitoring-agent-non-nvidia)",
                "--output",
                "json",
            ),
        ]

    @pytest.mark.parametrize(
        ("cluster", "nodes", "fragment"),
        [
            (
                _cluster(ClusterStatus="Failed", FailureMessage="capacity"),
                _nodes(),
                f"cluster {_CLUSTER} is Failed, not InService (capacity)",
            ),
            (_cluster(ClusterStatus=""), _nodes(), "is unknown, not InService"),
            (
                _cluster(
                    InstanceGroups=[
                        {"InstanceGroupName": "gco-hyperpod", "CurrentCount": 0, "TargetCount": 1},
                        {
                            "InstanceGroupName": "gco-hyperpod-cpu",
                            "CurrentCount": 1,
                            "TargetCount": 1,
                        },
                    ]
                ),
                [_cpu_node()],
                "instance group gco-hyperpod has 0 of 1 instances, the block asks for 1",
            ),
            (
                _cluster(
                    InstanceGroups=[
                        {"InstanceGroupName": "other", "CurrentCount": 1, "TargetCount": 1}
                    ]
                ),
                _nodes(),
                "instance group other is not in the block; instance group gco-hyperpod is missing",
            ),
            (
                _cluster(),
                [_node("Pending"), _cpu_node()],
                "instance i-0abc in gco-hyperpod is Pending, not Running",
            ),
            (_cluster(), [_node(InstanceStatus={}), _cpu_node()], "is unknown, not Running"),
            (
                _cluster(),
                [*_nodes(), _node(InstanceId="i-1")],
                "SageMaker lists 3 instance(s), the block asks for 2",
            ),
        ],
    )
    def test_an_unhealthy_cluster_fails_before_any_job(
        self, cluster: dict[str, Any], nodes: list[dict[str, Any]], fragment: str
    ) -> None:
        ctx = _ctx()
        _sagemaker(ctx, cluster, nodes)
        with (
            patch_live_validation_helper("_run_api_transport_lifecycle") as run,
            pytest.raises(checks_hyperpod.HyperpodValidationError) as excinfo,
        ):
            checks_hyperpod.probe_hyperpod(ctx)
        assert fragment in str(excinfo.value)
        assert str(excinfo.value).startswith(f"{_REGION}: ")
        run.assert_not_called()

    @pytest.mark.parametrize(
        ("capacity_type", "fragment"),
        [
            ("spot", "ran on a spot node (hyperpod-i-0abc), not a HyperPod node"),
            (None, "ran on a unknown node (hyperpod-i-0abc), not a HyperPod node"),
        ],
    )
    def test_a_job_placed_elsewhere_fails(self, capacity_type: str | None, fragment: str) -> None:
        ctx = _ctx()
        _sagemaker(ctx, _cluster(), _nodes())
        with (
            patch_live_validation_helper(
                "_run_api_transport_lifecycle", return_value=_lifecycle(capacity_type)
            ),
            pytest.raises(checks_hyperpod.HyperpodValidationError) as excinfo,
        ):
            checks_hyperpod.probe_hyperpod(ctx)
        assert fragment in str(excinfo.value)

    def test_a_lifecycle_without_scheduling_fails(self) -> None:
        ctx = _ctx()
        _sagemaker(ctx, _cluster(), _nodes())
        with (
            patch_live_validation_helper(
                "_run_api_transport_lifecycle", return_value={"status": "succeeded"}
            ),
            pytest.raises(checks_hyperpod.HyperpodValidationError, match="no node reported"),
        ):
            checks_hyperpod.probe_hyperpod(ctx)


# ---------------------------------------------------------------------------
# The health-monitoring agents on the HyperPod nodes
# ---------------------------------------------------------------------------


def _pod_spec(
    *terms: list[dict[str, Any]], node_selector: dict[str, str] | None = None
) -> dict[str, Any]:
    """A DaemonSet's pod spec with these required-affinity terms and node selector."""
    spec: dict[str, Any] = {}
    if node_selector is not None:
        spec["nodeSelector"] = node_selector
    if terms:
        spec["affinity"] = {
            "nodeAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": {
                    "nodeSelectorTerms": [{"matchExpressions": list(term)} for term in terms]
                }
            }
        }
    return spec


def _write_agent_manifest(root: Path, *daemonsets: tuple[str, dict[str, Any]]) -> None:
    """An agent manifest under ``root`` with these DaemonSets and one other object."""
    manifest = root / checks_hyperpod.AGENT_MANIFEST
    manifest.parent.mkdir(parents=True, exist_ok=True)
    documents: list[dict[str, Any]] = [{"kind": "ServiceAccount", "metadata": {"name": "x"}}]
    documents += [
        {
            "kind": "DaemonSet",
            "metadata": {"name": name},
            "spec": {"template": {"spec": spec}},
        }
        for name, spec in daemonsets
    ]
    manifest.write_text(yaml.safe_dump_all(documents), encoding="utf-8")


class TestAgentSelection:
    """``daemonset_selects``: a DaemonSet's node selection against a node's labels."""

    @pytest.mark.parametrize(
        ("expression", "labels", "selected"),
        [
            ({"key": "a", "operator": "In", "values": ["x", "y"]}, {"a": "y"}, True),
            ({"key": "a", "operator": "In", "values": ["x"]}, {"a": "z"}, False),
            ({"key": "a", "operator": "In", "values": ["x"]}, {}, False),
            ({"key": "a", "operator": "NotIn", "values": ["x", "y"]}, {"a": "z"}, True),
            ({"key": "a", "operator": "NotIn", "values": ["x"]}, {"a": "x"}, False),
            # NotIn matches a node without the label: the non-accelerated agent
            # covers a node HyperPod has not labelled yet.
            ({"key": "a", "operator": "NotIn", "values": ["x"]}, {}, True),
            ({"key": "a", "operator": "Exists"}, {"a": ""}, True),
            ({"key": "a", "operator": "Exists"}, {"b": "x"}, False),
            ({"key": "a", "operator": "DoesNotExist"}, {"b": "x"}, True),
            ({"key": "a", "operator": "DoesNotExist"}, {"a": "x"}, False),
        ],
    )
    def test_each_operator_reads_the_labels_as_kubernetes_does(
        self, expression: dict[str, Any], labels: dict[str, str], selected: bool
    ) -> None:
        assert checks_hyperpod.daemonset_selects("ds", _pod_spec([expression]), labels) is selected

    def test_terms_are_ored_and_the_expressions_of_a_term_anded(self) -> None:
        gpu = {"key": "kind", "operator": "In", "values": ["gpu"]}
        big = {"key": "size", "operator": "In", "values": ["big"]}
        spec = _pod_spec([gpu, big], [{"key": "pinned", "operator": "Exists"}])
        assert checks_hyperpod.daemonset_selects("ds", spec, {"kind": "gpu", "size": "big"})
        assert not checks_hyperpod.daemonset_selects("ds", spec, {"kind": "gpu", "size": "small"})
        assert checks_hyperpod.daemonset_selects("ds", spec, {"pinned": "yes"})

    def test_a_term_without_expressions_selects_no_node(self) -> None:
        assert not checks_hyperpod.daemonset_selects("ds", _pod_spec([]), {"a": "x"})
        empty_terms = {
            "affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {}}}
        }
        assert not checks_hyperpod.daemonset_selects("ds", empty_terms, {"a": "x"})

    def test_the_node_selector_must_match_as_well(self) -> None:
        spec = _pod_spec([{"key": "a", "operator": "Exists"}], node_selector={"pool": "hyperpod"})
        assert checks_hyperpod.daemonset_selects("ds", spec, {"a": "1", "pool": "hyperpod"})
        assert not checks_hyperpod.daemonset_selects("ds", spec, {"a": "1", "pool": "auto"})
        # Without a required affinity the node selector alone decides, and
        # without either every node is selected.
        selector_only = _pod_spec(node_selector={"pool": "hyperpod"})
        assert checks_hyperpod.daemonset_selects("ds", selector_only, {"pool": "hyperpod"})
        assert not checks_hyperpod.daemonset_selects("ds", selector_only, {})
        assert checks_hyperpod.daemonset_selects("ds", {}, {})

    @pytest.mark.parametrize(
        ("term", "fragment"),
        [
            (
                {"matchExpressions": [{"key": "gpus", "operator": "Gt", "values": ["1"]}]},
                "ds selects nodes with operator Gt on gpus, which the check does not evaluate",
            ),
            (
                {"matchExpressions": [{"key": "gpus"}]},
                "ds selects nodes with operator none on gpus",
            ),
            (
                {"matchFields": [{"key": "metadata.name", "operator": "In", "values": ["n"]}]},
                "ds selects nodes by matchFields, which the check does not evaluate",
            ),
        ],
    )
    def test_what_the_check_cannot_evaluate_fails_it_by_name(
        self, term: dict[str, Any], fragment: str
    ) -> None:
        # The unknown term comes after one that already matches: every
        # expression is evaluated, so it cannot hide behind the match.
        spec = {
            "affinity": {
                "nodeAffinity": {
                    "requiredDuringSchedulingIgnoredDuringExecution": {
                        "nodeSelectorTerms": [
                            {"matchExpressions": [{"key": "a", "operator": "Exists"}]},
                            term,
                        ]
                    }
                }
            }
        }
        with pytest.raises(checks_hyperpod.HyperpodValidationError) as excinfo:
            checks_hyperpod.daemonset_selects("ds", spec, {"a": "x"})
        assert str(excinfo.value).startswith(f"{checks_hyperpod.AGENT_MANIFEST}: {fragment}")


class TestHealthAgents:
    def test_the_shipped_manifest_selects_exactly_the_agent_of_each_nodes_class(self) -> None:
        selectors = checks_hyperpod.agent_selectors(_REPO_ROOT)
        assert list(selectors) == list(AGENT_DAEMONSETS.values())
        for instance_type in (
            "ml.g4dn.xlarge",
            "ml.p5.48xlarge",
            "ml.trn1n.32xlarge",
            "ml.trn2.48xlarge",
            "ml.m5.xlarge",
            "ml.c5.large",
        ):
            accelerator = accelerator_class(instance_type)
            labels = _k8s_node("n", instance_type, accelerator)["metadata"]["labels"]
            selecting = [
                name
                for name, spec in selectors.items()
                if checks_hyperpod.daemonset_selects(name, spec, labels)
            ]
            assert selecting == [AGENT_DAEMONSETS[accelerator]], instance_type
        # A node that is not a HyperPod node runs none of them.
        auto_mode = {"node.kubernetes.io/instance-type": "ml.g4dn.xlarge"}
        assert not any(
            checks_hyperpod.daemonset_selects(name, spec, auto_mode)
            for name, spec in selectors.items()
        )

    def test_a_manifest_without_a_daemonset_is_refused(self, tmp_path: Path) -> None:
        _write_agent_manifest(tmp_path)
        with pytest.raises(
            checks_hyperpod.HyperpodValidationError, match="names no agent DaemonSet"
        ):
            checks_hyperpod.agent_selectors(tmp_path)

    def test_a_node_no_daemonset_or_two_daemonsets_select_is_named(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(checks_hyperpod, "_AGENT_TIMEOUT_SECONDS", 0)
        _write_agent_manifest(
            tmp_path,
            (
                "gpu",
                _pod_spec([{"key": "gco.aws/accelerator", "operator": "In", "values": ["nvidia"]}]),
            ),
            (
                "g4dn",
                _pod_spec(
                    [
                        {
                            "key": "node.kubernetes.io/instance-type",
                            "operator": "In",
                            "values": ["ml.g4dn.xlarge"],
                        }
                    ]
                ),
            ),
        )
        ctx = _ctx()
        ctx.settings.repo_root = tmp_path
        kubectl = _FakeKubectl(([_GPU_K8S, _CPU_K8S], [_agent_pod("hyperpod-i-0abc", "gpu")]))
        with pytest.raises(checks_hyperpod.HyperpodValidationError) as excinfo:
            checks_hyperpod.check_health_agents(ctx, _REGION, kubectl, expected_nodes=2)
        assert str(excinfo.value) == (
            f"{_REGION}: node hyperpod-i-0abc (ml.g4dn.xlarge) is selected by 2 agent "
            "DaemonSet(s) (gpu, g4dn), expected exactly one; node hyperpod-i-0def "
            "(ml.m5.xlarge) is selected by 0 agent DaemonSet(s) (none), expected exactly one"
        )
        assert kubectl.calls[1][5] == "app in (g4dn,gpu)"

    def test_a_gpu_node_without_the_label_runs_the_cpu_agent_and_fails_by_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A node HyperPod has not given the instance group's labels yet (an
        # in-place deploy, before UpdateCluster reaches it) runs the
        # non-accelerated agent; the check names the missing label and nothing
        # else, so that agent is the one the manifest selects.
        monkeypatch.setattr(checks_hyperpod, "_AGENT_TIMEOUT_SECONDS", 0)
        unlabelled = _k8s_node("hyperpod-i-0abc", "ml.g4dn.xlarge", None)
        pods = [_agent_pod("hyperpod-i-0abc", _CPU_AGENT), _healthy_agents()[1][1]]
        kubectl = _FakeKubectl(([unlabelled, _CPU_K8S], pods))
        with pytest.raises(checks_hyperpod.HyperpodValidationError) as excinfo:
            checks_hyperpod.check_health_agents(_ctx(), _REGION, kubectl, expected_nodes=2)
        assert str(excinfo.value) == (
            f"{_REGION}: node hyperpod-i-0abc (ml.g4dn.xlarge) has no gco.aws/accelerator "
            "label, expected nvidia: HyperPod has not applied the instance group's labels"
        )

    def test_a_node_without_the_label_runs_the_cpu_agent_and_fails_by_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(checks_hyperpod, "_AGENT_TIMEOUT_SECONDS", 0)
        unlabelled = _k8s_node("hyperpod-i-0def", "ml.m5.xlarge", None)
        kubectl = _FakeKubectl(([_GPU_K8S, unlabelled], _healthy_agents()[1]))
        with pytest.raises(checks_hyperpod.HyperpodValidationError) as excinfo:
            checks_hyperpod.check_health_agents(_ctx(), _REGION, kubectl, expected_nodes=2)
        # The one problem: the CPU agent that runs there is the one selected.
        assert str(excinfo.value) == (
            f"{_REGION}: node hyperpod-i-0def (ml.m5.xlarge) has no gco.aws/accelerator label, "
            "expected none: HyperPod has not applied the instance group's labels"
        )

    @pytest.mark.parametrize(
        ("nodes", "pods", "fragment"),
        [
            (
                [_GPU_K8S],
                _healthy_agents()[1][:1],
                "1 node(s) carry gco.aws/capacity-provider=hyperpod, SageMaker lists 2",
            ),
            (
                [_GPU_K8S, _CPU_K8S],
                _healthy_agents()[1][:1],
                f"node hyperpod-i-0def (ml.m5.xlarge) runs 0 agent pod(s), expected one of {_CPU_AGENT}",
            ),
            (
                [_GPU_K8S, _CPU_K8S],
                [*_healthy_agents()[1], _agent_pod("hyperpod-i-0abc", _CPU_AGENT, name="extra")],
                "node hyperpod-i-0abc (ml.g4dn.xlarge) runs 2 agent pod(s)",
            ),
            (
                [_GPU_K8S, _CPU_K8S],
                [_agent_pod("hyperpod-i-0abc", _CPU_AGENT), _healthy_agents()[1][1]],
                f"node hyperpod-i-0abc (ml.g4dn.xlarge) runs {_CPU_AGENT}, expected {_GPU_AGENT}",
            ),
            (
                [_GPU_K8S, _CPU_K8S],
                [_agent_pod("hyperpod-i-0abc", _GPU_AGENT, ready=False), _healthy_agents()[1][1]],
                f"agent pod {_GPU_AGENT}-0abc on hyperpod-i-0abc is not Ready (Running)",
            ),
            (
                [_GPU_K8S, _CPU_K8S],
                [_agent_pod("hyperpod-i-0abc", _GPU_AGENT, restarts=2), _healthy_agents()[1][1]],
                f"agent pod {_GPU_AGENT}-0abc on hyperpod-i-0abc restarted 2 time(s)",
            ),
            (
                [_GPU_K8S, _CPU_K8S],
                [
                    _agent_pod("hyperpod-i-0abc", _GPU_AGENT, tag="1.0.1.0_1.0.1.0"),
                    _healthy_agents()[1][1],
                ],
                f"does not run tag {HEALTH_MONITORING_AGENT_TAG}",
            ),
            (
                [_GPU_K8S, _CPU_K8S],
                [*_healthy_agents()[1], _agent_pod("i-auto-mode", _CPU_AGENT, name="stray")],
                "agent pod stray runs on i-auto-mode, which is not a HyperPod node",
            ),
            (
                [_k8s_node("hyperpod-i-0abc", "ml.g4dn.xlarge", "none"), _CPU_K8S],
                _healthy_agents()[1],
                "node hyperpod-i-0abc (ml.g4dn.xlarge) has gco.aws/accelerator=none, expected "
                "nvidia: HyperPod has not applied the instance group's labels",
            ),
        ],
    )
    def test_each_unhealthy_agent_state_is_named(
        self,
        nodes: list[dict[str, Any]],
        pods: list[dict[str, Any]],
        fragment: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(checks_hyperpod, "_AGENT_TIMEOUT_SECONDS", 0)
        kubectl = _FakeKubectl((nodes, pods))
        with pytest.raises(checks_hyperpod.HyperpodValidationError) as excinfo:
            checks_hyperpod.check_health_agents(_ctx(), _REGION, kubectl, expected_nodes=2)
        assert str(excinfo.value).startswith(f"{_REGION}: ")
        assert fragment in str(excinfo.value)

    def test_pods_of_other_apps_are_not_counted(self) -> None:
        nodes, pods = _healthy_agents()
        kubectl = _FakeKubectl((nodes, [*pods, _agent_pod("hyperpod-i-0abc", "other-app")]))
        evidence = checks_hyperpod.check_health_agents(_ctx(), _REGION, kubectl, expected_nodes=2)
        assert [agent["daemonset"] for agent in evidence] == [_GPU_AGENT, _CPU_AGENT]

    def test_pods_that_are_still_starting_are_waited_for(self) -> None:
        starting = ([_GPU_K8S, _CPU_K8S], [_agent_pod("hyperpod-i-0abc", _GPU_AGENT, ready=False)])
        kubectl = _FakeKubectl(starting, _healthy_agents())
        evidence = checks_hyperpod.check_health_agents(_ctx(), _REGION, kubectl, expected_nodes=2)
        assert [agent["daemonset"] for agent in evidence] == [_GPU_AGENT, _CPU_AGENT]
        assert len(kubectl.calls) == 4

    def test_an_agent_failure_stops_the_probe_before_any_job(
        self, agents_kubectl: _FakeKubectl, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(checks_hyperpod, "_AGENT_TIMEOUT_SECONDS", 0)
        agents_kubectl.answers = [([_GPU_K8S, _CPU_K8S], [])]
        ctx = _ctx()
        _sagemaker(ctx, _cluster(), _nodes())
        with (
            patch_live_validation_helper("_run_api_transport_lifecycle") as run,
            pytest.raises(checks_hyperpod.HyperpodValidationError, match="runs 0 agent pod"),
        ):
            checks_hyperpod.probe_hyperpod(ctx)
        run.assert_not_called()


# ---------------------------------------------------------------------------
# The action
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("agents_kubectl")
class TestAction:
    def test_validated_with_the_override(self) -> None:
        ctx = _ctx()
        _sagemaker(ctx, _cluster(), _nodes())
        with patch_live_validation_helper(
            "_run_api_transport_lifecycle", return_value=_lifecycle()
        ):
            evidence = actions_hyperpod.action_hyperpod(ctx)
        assert evidence["enablement"]["enabled"] is True
        assert evidence["hyperpod"]["status"] == "validated"
        assert evidence["hyperpod"]["source"] == "run-override (hyperpod_overrides)"
        assert evidence["hyperpod"]["cluster"]["status"] == "InService"
        assert [agent["daemonset"] for agent in evidence["hyperpod"]["agents"]] == [
            _GPU_AGENT,
            _CPU_AGENT,
        ]
        assert evidence["hyperpod"]["job"]["scheduling"]["node_capacity_type"] == "hyperpod"
        assert ctx.checkpoint.state["hyperpod_validation"] is evidence
        ctx.persist.assert_called_once_with()

    def test_skipped_without_the_override(self) -> None:
        ctx = _ctx(overrides="")
        with patch_live_validation_helper("_run_api_transport_lifecycle") as run:
            evidence = actions_hyperpod.action_hyperpod(ctx)
        run.assert_not_called()
        ctx.session.client.assert_not_called()
        assert evidence["hyperpod"] == {
            "status": "skipped",
            "reason": (
                "Disabled by cdk.json hyperpod; a release run turns SageMaker HyperPod on "
                "through the hyperpod_overrides CDK context"
            ),
        }

    def test_a_probe_failure_fails_the_action(self) -> None:
        ctx = _ctx()
        _sagemaker(ctx, _cluster(ClusterStatus="Creating"), [])
        with pytest.raises(checks_hyperpod.HyperpodValidationError, match="is Creating"):
            actions_hyperpod.action_hyperpod(ctx)
        assert "hyperpod_validation" not in ctx.checkpoint.state


# ---------------------------------------------------------------------------
# The account preflight before deploy
# ---------------------------------------------------------------------------


def _report(region: str, *checks: tuple[str, str, str]) -> HyperpodPreflightReport:
    return HyperpodPreflightReport(
        region=region,
        enabled=True,
        cluster=_CLUSTER,
        checks=[Check(*check) for check in checks],
    )


class TestPreflightStep:
    def test_every_region_with_hyperpod_on_is_checked_with_the_merged_block(self) -> None:
        ctx = _ctx(
            regions=(_REGION, "eu-west-1"),
            cdk_context={"hyperpod_regions": {"eu-west-1": {"enabled": False}}},
        )
        reports = {
            _REGION: _report(_REGION, ("agent-image", PASS, "ok"), ("cluster-name", WARN, "?")),
            "eu-west-1": _report("eu-west-1", ("agent-image", PASS, "ok")),
        }
        calls: list[tuple[str, Mapping[str, Any], str, Any]] = []

        def fake_run_preflight(region, config, *, project, kubernetes_version, client_factory):
            calls.append((region, config, project, kubernetes_version, client_factory))
            return reports[region]

        with patch_live_validation_helper("run_hyperpod_preflight", side_effect=fake_run_preflight):
            summary = actions_preflight._hyperpod_preflight(ctx)
        # The override turns HyperPod on everywhere, the overlay notwithstanding.
        assert [call[0] for call in calls] == [_REGION, "eu-west-1"]
        assert all(call[1]["enabled"] is True for call in calls)
        assert all(
            call[1]["instance_groups"][0]["instance_type"] == "ml.g4dn.xlarge" for call in calls
        )
        assert all(call[2] == _PROJECT for call in calls)
        # The minor the checks are made for is cdk.json's unless the run overrides it.
        assert all(call[3] == "1.37" for call in calls)
        assert all(call[4] is ctx.session.client for call in calls)
        assert summary["ok"] is True
        assert summary["kubernetes_version"] == "1.37"
        assert [r["region"] for r in summary["regions"]] == [_REGION, "eu-west-1"]
        assert summary["regions_without_hyperpod"] == []

    def test_the_runs_kubernetes_version_override_is_what_the_checks_see(self) -> None:
        """``--kubernetes-version`` is the minor the deploy carries, so HyperPod's AMI check uses it."""
        ctx = _ctx()
        ctx.settings.kubernetes_version_override = " 1.36 "
        with patch_live_validation_helper(
            "run_hyperpod_preflight", return_value=_report(_REGION, ("agent-image", PASS, "ok"))
        ) as run:
            summary = actions_preflight._hyperpod_preflight(ctx)
        assert run.call_args.kwargs["kubernetes_version"] == "1.36"
        assert summary["kubernetes_version"] == "1.36"

    def test_a_cdk_json_without_the_minor_fails_before_any_check(self) -> None:
        ctx = _ctx()
        del ctx.cdk_context["kubernetes_version"]
        with (
            patch_live_validation_helper("run_hyperpod_preflight") as run,
            pytest.raises(RuntimeError, match="kubernetes_version is missing or not a string"),
        ):
            actions_preflight._hyperpod_preflight(ctx)
        run.assert_not_called()

    def test_regions_without_hyperpod_are_recorded_and_not_checked(self) -> None:
        ctx = _ctx(regions=(_REGION, "eu-west-1"), overrides="")
        ctx.cdk_context["hyperpod_regions"] = {_REGION: {"enabled": True}}
        with patch_live_validation_helper(
            "run_hyperpod_preflight", return_value=_report(_REGION, ("agent-image", PASS, "ok"))
        ) as run:
            summary = actions_preflight._hyperpod_preflight(ctx)
        assert run.call_count == 1
        assert summary["regions_without_hyperpod"] == ["eu-west-1"]
        ctx = _ctx(overrides="")
        with patch_live_validation_helper("run_hyperpod_preflight") as run:
            assert actions_preflight._hyperpod_preflight(ctx) == {
                "ok": True,
                "regions": [],
                "regions_without_hyperpod": [_REGION],
            }
        run.assert_not_called()

    def test_a_failure_names_the_check_and_stops_the_run(self) -> None:
        ctx = _ctx()
        report = _report(
            _REGION,
            ("agent-image", PASS, "ok"),
            ("instance-types", FAIL, "ml.g4dn.xlarge: instance groups ask for 1, the quota is 0"),
        )
        with (
            patch_live_validation_helper("run_hyperpod_preflight", return_value=report),
            pytest.raises(
                RuntimeError, match=r"(?s)HyperPod preflight failed.*instance-types: ml.g4dn.xlarge"
            ),
        ):
            actions_preflight._hyperpod_preflight(ctx)

    def test_the_pcs_preflight_is_untouched_by_the_hyperpod_patch(self) -> None:
        # The two CLI modules both export run_preflight; the harness binds the
        # HyperPod one under its own name so a test patching one cannot catch
        # the other.
        assert actions_preflight.run_preflight is not actions_preflight.run_hyperpod_preflight
        assert actions_preflight.summarize is not actions_preflight.summarize_hyperpod


# ---------------------------------------------------------------------------
# The inventory scanner
# ---------------------------------------------------------------------------


class TestHyperpodScanner:
    _OWNED = f"arn:aws:sagemaker:{_REGION}:{_ACCOUNT}:cluster/owned0000"
    _TAGGED = f"arn:aws:sagemaker:{_REGION}:{_ACCOUNT}:cluster/tagged000"
    _FOREIGN = f"arn:aws:sagemaker:{_REGION}:{_ACCOUNT}:cluster/foreign00"

    def _session(self, summaries: list[dict[str, Any]]) -> tuple[MagicMock, MagicMock]:
        client = MagicMock()
        client.get_paginator.return_value.paginate.return_value = [{"ClusterSummaries": summaries}]
        tags = {
            self._TAGGED: {"Tags": [{"Key": "gco:project", "Value": _PROJECT}]},
            self._FOREIGN: {"Tags": [{"Key": "Project", "Value": "someone-else"}]},
        }
        client.list_tags.side_effect = lambda ResourceArn: tags[ResourceArn]
        session = MagicMock()
        session.client.return_value = client
        return session, client

    def test_clusters_are_owned_by_name_or_tag(self) -> None:
        session, client = self._session(
            [
                {"ClusterName": _CLUSTER, "ClusterArn": self._OWNED},
                {"ClusterName": "research", "ClusterArn": self._TAGGED},
                {"ClusterName": "theirs", "ClusterArn": self._FOREIGN},
            ]
        )
        result = inventory_scanners._list_project_hyperpod_resources(session, _REGION, _PROJECT)
        assert result == {"hyperpod_clusters": sorted([self._OWNED, self._TAGGED])}
        session.client.assert_called_once_with("sagemaker", region_name=_REGION)
        client.get_paginator.assert_called_once_with("list_clusters")
        # The project-named cluster needs no tag lookup; the other two are read.
        assert sorted(
            call.kwargs["ResourceArn"] for call in client.list_tags.call_args_list
        ) == sorted([self._TAGGED, self._FOREIGN])

    def test_a_cluster_without_identity_fails_closed(self) -> None:
        session, _client = self._session([{"ClusterName": "", "ClusterArn": self._OWNED}])
        with pytest.raises(RuntimeError, match="HyperPod cluster without identity"):
            inventory_scanners._list_project_hyperpod_resources(session, _REGION, _PROJECT)

    def test_no_clusters(self) -> None:
        session, _client = self._session([])
        assert inventory_scanners._list_project_hyperpod_resources(session, _REGION, _PROJECT) == {
            "hyperpod_clusters": []
        }

    def test_a_region_without_hyperpod_reads_as_none_and_other_errors_raise(self) -> None:
        """SageMaker Regions without HyperPod answer ListClusters with UnknownOperationException.

        That is the service saying nothing can exist there (eu-west-3 and
        ap-northeast-3 did so in the first live baseline of PR #502); a
        denied call is still a failure, never an empty scan.
        """
        from botocore.exceptions import ClientError

        def refused(code: str) -> MagicMock:
            session = MagicMock()
            paginator = session.client.return_value.get_paginator.return_value
            paginator.paginate.side_effect = ClientError(
                {"Error": {"Code": code, "Message": "no"}}, "ListClusters"
            )
            return session

        assert (
            inventory_scanners._list_project_hyperpod_resources(
                refused("UnknownOperationException"), "eu-west-3", _PROJECT
            )
            is None
        )
        with pytest.raises(ClientError, match="AccessDeniedException"):
            inventory_scanners._list_project_hyperpod_resources(
                refused("AccessDeniedException"), _REGION, _PROJECT
            )
