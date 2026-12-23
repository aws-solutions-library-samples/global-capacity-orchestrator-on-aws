"""The ``gco.aws/accelerator`` label on SageMaker HyperPod nodes, valued from the accelerator catalog.

HyperPod's health-monitoring agent runs as three DaemonSets
(``lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml``):
one for nodes with NVIDIA GPUs, one for nodes with AWS Neuron devices
(Trainium, Inferentia) and one for every other node. HyperPod's own chart
tells the nodes apart by ``node.kubernetes.io/instance-type`` lists, because
Kubernetes node affinity has no prefix match, and a copy of those lists would
need keeping in step with every new instance type. GCO sets the labels of
every HyperPod node itself (each instance group's ``KubernetesConfig.Labels``,
:func:`gco.hyperpod_config.node_labels`), so it adds :data:`ACCELERATOR_LABEL`
to them and the DaemonSets select on that label instead.

The value comes from the family of the group's instance type in
``gco/config/accelerator_catalog.json`` (``families``: family to ``nvidia`` or
``neuron``), the list GCO already maintains: the monthly dependency scan
checks it against EC2 in every commercial Region, and checks the instance
types HyperPod's chart lists against it. A family the catalog does not name
is ``none``, so its nodes run the agent for nodes without accelerators.

The module imports neither the CDK nor another GCO module: the regional
stack, the HyperPod preflight and the live release validation share it.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

#: The node label, and the values it takes.
ACCELERATOR_LABEL = "gco.aws/accelerator"
ACCELERATOR_NVIDIA = "nvidia"
ACCELERATOR_NEURON = "neuron"
ACCELERATOR_NONE = "none"
ACCELERATOR_VALUES: tuple[str, ...] = (ACCELERATOR_NVIDIA, ACCELERATOR_NEURON, ACCELERATOR_NONE)

#: The health-monitoring agent DaemonSet that selects each value of the label
#: (tests/test_kubectl_applier.py holds this map and the manifest together).
AGENT_DAEMONSETS: Mapping[str, str] = MappingProxyType(
    {
        ACCELERATOR_NVIDIA: "health-monitoring-agent",
        ACCELERATOR_NEURON: "health-monitoring-agent-non-nvidia",
        ACCELERATOR_NONE: "health-monitoring-agent-non-accelerated",
    }
)

#: The reviewed accelerator catalog: package data of ``gco.config``, located
#: next to this module rather than imported through ``gco.config``, whose
#: ``__init__`` imports the CDK (an optional extra of the CLI).
ACCELERATOR_CATALOG_PATH = Path(__file__).resolve().parent / "config" / "accelerator_catalog.json"

#: The SageMaker API shape that lists the instance types a HyperPod instance
#: group accepts (``CreateCluster``'s ``InstanceGroups[].InstanceType``).
CLUSTER_INSTANCE_TYPE_SHAPE = "ClusterInstanceType"


class AcceleratorCatalogError(RuntimeError):
    """The catalog cannot be read, or names an accelerator the label has no value for."""


@functools.cache
def catalog_families() -> Mapping[str, str]:
    """``family -> nvidia | neuron`` from the accelerator catalog, read once.

    There is no fallback: a catalog that cannot be read, or that names another
    accelerator, raises :class:`AcceleratorCatalogError`, because labelling a
    GPU node ``none`` would run the agent without its GPU checks.
    """
    name = ACCELERATOR_CATALOG_PATH.name
    try:
        document = json.loads(ACCELERATOR_CATALOG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AcceleratorCatalogError(f"cannot read {name}: {exc}") from exc
    families = document.get("families") if isinstance(document, dict) else None
    if not isinstance(families, dict) or not families:
        raise AcceleratorCatalogError(f"{name} has no families")
    accelerators: dict[str, str] = {}
    for family, policy in families.items():
        accelerator = policy.get("accelerator") if isinstance(policy, dict) else None
        if accelerator not in (ACCELERATOR_NVIDIA, ACCELERATOR_NEURON):
            raise AcceleratorCatalogError(
                f"{name}: family {family!r} has accelerator {accelerator!r}; "
                f"{ACCELERATOR_LABEL} takes {ACCELERATOR_NVIDIA} or {ACCELERATOR_NEURON}"
            )
        accelerators[str(family)] = str(accelerator)
    return MappingProxyType(accelerators)


def instance_family(instance_type: str) -> str:
    """The family of an instance type: ``ml.p6-b200.48xlarge`` is ``p6-b200``.

    Everything before the first ``.`` once the ``ml.`` prefix SageMaker adds is
    dropped, so the EC2 name of a type gives the same family.
    """
    return instance_type.removeprefix("ml.").partition(".")[0]


def accelerator_class(instance_type: str) -> str:
    """The :data:`ACCELERATOR_LABEL` value for an instance type.

    Its family's accelerator in the catalog, or ``none`` for a family the
    catalog does not name (CPU-only types such as ``ml.m5.xlarge``).
    """
    return catalog_families().get(instance_family(instance_type), ACCELERATOR_NONE)


@functools.cache
def hyperpod_instance_types() -> frozenset[str]:
    """The instance types the installed botocore's SageMaker model accepts for HyperPod.

    The values of :data:`CLUSTER_INSTANCE_TYPE_SHAPE`, so as current as the
    installed botocore: a type the service added since that release is
    missing. botocore's own errors (no SageMaker model, no such shape)
    propagate, and so does a shape without values.
    """
    import botocore.session  # only the preflight and the tests read the model

    model = botocore.session.get_session().get_service_model("sagemaker")
    values = getattr(model.shape_for(CLUSTER_INSTANCE_TYPE_SHAPE), "enum", None)
    if not values:
        raise ValueError(
            f"botocore's SageMaker model lists no {CLUSTER_INSTANCE_TYPE_SHAPE} values"
        )
    return frozenset(str(value) for value in values)
