"""What the regional figure reads from the repository: the NodePools, the
``gco-system`` platform services and the storage manifests the regional stack applies.

A NodePool or a platform service added under
``lambda/kubectl-applier-simple/manifests/`` therefore appears in the figure
the next time it is generated, and ``python diagrams/generate.py --check``
reports the committed figure stale until then.

The manifests are read with the standard library alone, like the rest of that
contract, so this reader understands only the shapes the figure needs: a
document's ``kind``, its ``metadata.name`` and ``metadata.namespace``, and the
inline ``values`` list of a NodePool requirement.
``tests/test_reference_diagrams_generator.py`` holds it to what PyYAML reads
from the same files.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

MANIFESTS = Path("lambda") / "kubectl-applier-simple" / "manifests"

#: The namespace of GCO's own services; workloads run in other namespaces.
PLATFORM_NAMESPACE = "gco-system"

#: The kinds that run a platform service: a Deployment, or the KEDA ScaledJob
#: that starts the queue processor.
SERVICE_KINDS = frozenset({"Deployment", "ScaledJob"})

FAMILY_KEY = "eks.amazonaws.com/instance-family"
CATEGORY_KEY = "eks.amazonaws.com/instance-category"

_METADATA_FIELD = re.compile(r"  (\w+): (.+)")
_VALUES = re.compile(r"\s*values: \[(.*)\]")


class InventoryError(ValueError):
    """The manifests do not have the shape the figure is drawn from."""


@dataclass(frozen=True)
class NodePool:
    """A NodePool manifest: its name and the instances it may launch."""

    name: str
    #: Instance families, or instance categories when ``by_category`` is true.
    instances: tuple[str, ...]
    by_category: bool


@dataclass(frozen=True)
class Inventory:
    """Everything the regional figure draws from the manifests."""

    node_pools: tuple[NodePool, ...]
    #: NodePool manifests that hold no NodePool until the regional stack renders them.
    templated_pool_manifests: tuple[str, ...]
    #: Names of the Deployments and ScaledJobs in :data:`PLATFORM_NAMESPACE`.
    platform_services: tuple[str, ...]
    storage_manifests: tuple[str, ...]


def _documents(text: str) -> list[list[str]]:
    """The lines of each YAML document in ``text``."""
    documents: list[list[str]] = [[]]
    for line in text.splitlines():
        if line.rstrip() == "---":
            documents.append([])
        else:
            documents[-1].append(line.rstrip())
    return documents


def _scalar(value: str) -> str:
    return value.strip().strip("\"'")


def _kind(lines: list[str]) -> str:
    """The document's top-level ``kind``, or an empty string."""
    return next((_scalar(line[5:]) for line in lines if line.startswith("kind:")), "")


def _metadata(lines: list[str]) -> dict[str, str]:
    """The scalar fields directly under the document's top-level ``metadata``."""
    fields: dict[str, str] = {}
    if "metadata:" not in lines:
        return fields
    for line in lines[lines.index("metadata:") + 1 :]:
        if not line.startswith(" "):
            break
        match = _METADATA_FIELD.fullmatch(line)
        if match:
            fields[match[1]] = _scalar(match[2])
    return fields


def _requirement(lines: list[str], key: str) -> tuple[str, ...]:
    """The ``values`` of the NodePool requirement on ``key``; empty when it has none."""
    wanted = re.compile(rf'\s*- key: "?{re.escape(key)}"?')
    for index, line in enumerate(lines):
        if not wanted.fullmatch(line):
            continue
        for following in lines[index + 1 :]:
            if following.lstrip().startswith("- "):
                break
            match = _VALUES.fullmatch(following)
            if match:
                return tuple(_scalar(value) for value in match[1].split(","))
    return ()


def _node_pools(directory: Path) -> tuple[list[NodePool], list[str]]:
    pools: list[NodePool] = []
    templated: list[str] = []
    for path in sorted(directory.glob("*-nodepool-*.yaml")):
        found = 0
        for lines in _documents(path.read_text(encoding="utf-8")):
            if _kind(lines) != "NodePool":
                continue
            found += 1
            name = _metadata(lines).get("name")
            families = _requirement(lines, FAMILY_KEY)
            instances = families or _requirement(lines, CATEGORY_KEY)
            if name is None or not instances:
                raise InventoryError(
                    f"{path.name}: a NodePool needs a metadata.name and an inline values list "
                    f"for {FAMILY_KEY} or {CATEGORY_KEY} to be drawn"
                )
            pools.append(NodePool(name, instances, by_category=not families))
        if not found:
            templated.append(path.name)
    return pools, templated


def _platform_services(directory: Path) -> list[str]:
    services: list[str] = []
    for path in sorted(directory.glob("*.yaml")):
        for lines in _documents(path.read_text(encoding="utf-8")):
            metadata = _metadata(lines)
            if _kind(lines) not in SERVICE_KINDS or metadata.get("namespace") != PLATFORM_NAMESPACE:
                continue
            if "name" not in metadata:
                raise InventoryError(f"{path.name}: a {_kind(lines)} without a metadata.name")
            services.append(metadata["name"])
    return services


def read_inventory(project_root: Path) -> Inventory:
    """Read the manifests under ``project_root``; fail when there is nothing to draw."""
    directory = project_root / MANIFESTS
    pools, templated = _node_pools(directory)
    services = _platform_services(directory)
    if not pools or not services:
        raise InventoryError(
            f"{MANIFESTS.as_posix()} holds {len(pools)} NodePools and {len(services)} "
            f"{PLATFORM_NAMESPACE} services; the regional figure needs at least one of each"
        )
    storage = sorted(path.name for path in directory.glob("*-storage-*.yaml"))
    return Inventory(tuple(pools), tuple(templated), tuple(services), tuple(storage))
