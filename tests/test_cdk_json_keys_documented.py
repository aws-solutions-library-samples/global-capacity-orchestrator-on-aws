"""Every cdk.json key the configuration loader accepts is documented in `docs/CUSTOMIZATION.md`.

The accepted keys come from the loader's own registries, so a key added to the
loader without documentation fails here:

- every top-level key: the blocks of ``BLOCK_KEYS``, ``OTHER_CONTEXT_KEYS``,
  the deprecated blocks and ``gco:control-plane-only``;
- every key of a block the loader itself validates: each ``BLOCK_KEYS``
  sub-key, and the keys of ``fsx_lustre``, ``valkey``, ``aurora_pgvector``,
  ``tracing``, ``gateway_health_check``, ``inference_proxy``,
  ``vpc_endpoints``, ``gpu_keep_warm``, ``resource_quota``,
  ``manifest_processor.autoscaling``, ``cluster_observability.mlflow`` and
  ``job_validation_policy.manifest_security_policy``.

A key counts as documented when the guide names its full path in a code span
(``context.`` may lead), or shows it in a JSON example of its block. The
blocks with a guide of their own (``pcs``, ``hyperpod``, ``helm.slurm``,
``helm.argocd``, ``eks_capabilities``) document their sub-keys there; the
customization guide must link to that guide.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from gco.config import config_loader
from gco.config.config_loader import (
    BLOCK_KEYS,
    DEPRECATED_BLOCK_KEYS,
    DEPRECATED_CONTEXT_KEYS,
    OTHER_CONTEXT_KEYS,
    ConfigLoader,
)
from gco.gateway_health_check_config import GATEWAY_HEALTH_CHECK_DEFAULTS
from gco.keep_warm import KEEP_WARM_DEFAULTS
from gco.manifest_security_policy import MANIFEST_SECURITY_POLICY_DEFAULTS
from gco.resource_governance import DEFAULT_RESOURCE_QUOTA
from gco.stacks.constants import CONTROL_PLANE_ONLY_CONTEXT_KEY

ROOT = Path(__file__).resolve().parent.parent
GUIDE = ROOT / "docs" / "CUSTOMIZATION.md"
SHIPPED_CONTEXT: dict[str, Any] = json.loads((ROOT / "cdk.json").read_text(encoding="utf-8"))[
    "context"
]

#: Blocks whose sub-keys are documented in a guide of their own.
OWN_GUIDES: dict[str, str] = {
    "pcs": "PCS.md",
    "hyperpod": "HYPERPOD.md",
    "helm.slurm": "SLURM_OPERATOR.md",
    "helm.argocd": "GITOPS.md",
    "eks_capabilities": "EKS_CAPABILITIES.md",
}


def accepted_top_level_keys() -> set[str]:
    """Every top-level key the loader reads or tolerates."""
    return (
        {path for path in BLOCK_KEYS if "." not in path}
        | set(OTHER_CONTEXT_KEYS)
        | set(DEPRECATED_CONTEXT_KEYS)
        | {CONTROL_PLANE_ONLY_CONTEXT_KEY}
    )


def accepted_block_keys() -> set[str]:
    """The full path of every key of the blocks the loader validates itself."""
    shipped = ConfigLoader.from_context(SHIPPED_CONTEXT)
    blocks: dict[str, Any] = {
        "fsx_lustre": ConfigLoader.FSX_LUSTRE_KEYS,
        "valkey": config_loader._VALKEY_DEFAULTS,
        "aurora_pgvector": config_loader._AURORA_PGVECTOR_DEFAULTS,
        "tracing": config_loader.TRACING_DEFAULTS,
        "gateway_health_check": GATEWAY_HEALTH_CHECK_DEFAULTS,
        # The getter merges over a defaults table it keeps to itself.
        "inference_proxy": shipped.get_inference_proxy_config(),
        "vpc_endpoints": config_loader._VPC_ENDPOINTS_DEFAULTS,
        "gpu_keep_warm": KEEP_WARM_DEFAULTS,
        "resource_quota": DEFAULT_RESOURCE_QUOTA,
        "manifest_processor.autoscaling": config_loader._MANIFEST_PROCESSOR_AUTOSCALING_DEFAULTS,
        "cluster_observability.mlflow": ("enabled", "persistence_size"),
        "job_validation_policy.manifest_security_policy": MANIFEST_SECURITY_POLICY_DEFAULTS,
    }
    keys = {f"{path}.{key}" for path, allowed in BLOCK_KEYS.items() for key in allowed}
    keys |= {f"{path}.{key}" for path, allowed in blocks.items() for key in allowed}
    return keys | set(DEPRECATED_BLOCK_KEYS)


_JSON_FENCE = re.compile(r"^```json[^\n]*\n(.*?)^```", re.S | re.M)
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
#: One part of a dotted path; a colon joins words (``gco:control-plane-only``)
#: but does not end a part, so ``historical.enabled: true`` names
#: ``historical.enabled``.
_PATH_PART = r"[\w@<>{}*-]+(?::[\w@<>{}*-]+)*"
#: A dotted cdk.json path at the start of a code span.
_SPAN_PATH = re.compile(rf"(?:context\.)?({_PATH_PART}(?:\.{_PATH_PART})*)")


def _parse_example(body: str) -> object:
    """A JSON example, whole or as the members of an object (``"block": {...}``)."""
    for candidate in (body, "{" + body.strip().rstrip(",") + "}"):
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    return None


def _key_paths(node: object, prefix: str = "") -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            yield path
            yield from _key_paths(value, path)
    elif isinstance(node, list):
        for item in node:
            yield from _key_paths(item, prefix)


def documented_paths(text: str) -> set[str]:
    """The cdk.json paths a Markdown text names in code spans or shows in JSON examples."""
    paths: set[str] = set()
    for body in _JSON_FENCE.findall(text):
        example = _parse_example(body)
        if isinstance(example, dict) and isinstance(example.get("context"), dict):
            example = example["context"]
        paths.update(_key_paths(example))
    for span in _CODE_SPAN.findall(text):
        match = _SPAN_PATH.match(span.strip())
        if match is None:
            continue
        parts = match.group(1).split(".")
        paths.update(".".join(parts[:count]) for count in range(1, len(parts) + 1))
    return paths


@pytest.fixture(scope="module")
def documented() -> set[str]:
    return documented_paths(GUIDE.read_text(encoding="utf-8"))


def test_every_top_level_key_is_documented(documented: set[str]) -> None:
    missing = sorted(accepted_top_level_keys() - documented)
    assert not missing, (
        "docs/CUSTOMIZATION.md does not mention these top-level cdk.json keys the loader "
        "accepts; document each (a code span with its name, or a JSON example):\n  "
        + "\n  ".join(missing)
    )


def test_every_key_of_the_loaders_own_blocks_is_documented(documented: set[str]) -> None:
    missing = sorted(accepted_block_keys() - documented)
    assert not missing, (
        "docs/CUSTOMIZATION.md does not document these cdk.json keys the loader accepts; "
        "name each full path in a code span or show it in a JSON example of its block:\n  "
        + "\n  ".join(missing)
    )


@pytest.mark.parametrize(("block", "guide"), sorted(OWN_GUIDES.items()))
def test_a_block_with_a_guide_of_its_own_links_it(block: str, guide: str) -> None:
    assert (ROOT / "docs" / guide).is_file()
    assert f"]({guide}" in GUIDE.read_text(encoding="utf-8"), (
        f"docs/CUSTOMIZATION.md documents {block} in {guide} and must link to it"
    )


def test_the_inventory_reaches_every_kind_of_key() -> None:
    """The registries above still hold what this test is meant to cover."""
    assert {"project_name", "pcs", "alb_config", "gco:control-plane-only"} <= (
        accepted_top_level_keys()
    )
    assert {
        "backend_tls.root_generation",
        "helm.slurm",
        "tracing.sample_ratio",
        "inference_proxy.min_replicas",
        "manifest_processor.image",
    } <= accepted_block_keys()


def test_documented_paths_reads_code_spans_and_json_examples() -> None:
    text = (
        "Set `context.backend_tls.root_generation` or `historical.enabled: true`, "
        "not `gco stacks deploy` or `/api/v1/health`.\n\n"
        '```json\n"valkey": {\n  "enabled": true\n}\n```\n\n'
        '```json\n{"context": {"tags": {"Team": "ml"}, '
        '"eks_cluster": {"developer_access": [{"scope": "cluster"}]}}}\n```\n\n'
        "```json\nnot json\n```\n"
    )
    paths = documented_paths(text)
    assert {
        "backend_tls",
        "backend_tls.root_generation",
        "historical.enabled",
        "valkey.enabled",
        "tags.Team",
        "eks_cluster.developer_access.scope",
    } <= paths
    assert "stacks" not in paths
    assert not any(path.startswith("/") for path in paths)
