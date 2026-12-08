"""The Local Zone template (48-nodepool-local-zones.yaml) rendered for one sample zone.

The template holds only its gated ``{{LOCAL_ZONE_NODE_POOLS}}`` placeholder
until the regional stack replaces it with each zone's NodeClass and NodePools,
so manifest tests that read every shipped file render it with this sample and
judge the documents it produces. ``.github/scripts/validate_k8s_manifests.py``
renders the same sample for kubeconform; tests/test_local_zones.py keeps the
two equal.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from gco.local_zones import (
    LOCAL_ZONE_NODE_POOLS_PLACEHOLDER,
    LocalZoneNodeClass,
    render_local_zone_manifests,
)

LOCAL_ZONE_TEMPLATE = "48-nodepool-local-zones.yaml"

SAMPLE = LocalZoneNodeClass(
    zone="us-west-2-lax-1a",
    role="gco-auto-mode-node-role",
    subnet_id="subnet-0123456789abcdef0",
    security_group_id="sg-0123456789abcdef0",
)


def render_local_zone_template(text: str) -> str:
    """``text`` with the Local Zone placeholder replaced by the sample's documents."""
    return text.replace(LOCAL_ZONE_NODE_POOLS_PLACEHOLDER, render_local_zone_manifests([SAMPLE]))


def rendered_documents(path: Path) -> list[dict[str, Any]]:
    """The documents of a manifest file, with the Local Zone template rendered."""
    text = render_local_zone_template(path.read_text(encoding="utf-8"))
    return [document for document in yaml.safe_load_all(text) if document]
