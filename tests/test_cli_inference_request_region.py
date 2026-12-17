"""Tests for the Region ``gco inference invoke`` and ``health`` send a request to.

An endpoint runs only in its ``target_regions``. When the caller names no
Region and the unpinned path could reach a Region without the endpoint, the
commands send the request to the regional API of a Region that runs it
(``cli.inference.choose_request_region``, driven here as a table), say so in
one line on stderr and leave stdout as it was. An explicit ``-r`` or
``--global-api``, and any failure to read what the choice needs, keep the
path the request took before.
"""

from __future__ import annotations

from typing import Any

import pytest

from cli.inference import choose_request_region, endpoint_target_regions

RUNNING = {"state": "running", "replicas_ready": 2, "replicas_desired": 2}
CREATING = {"state": "creating", "replicas_ready": 0, "replicas_desired": 2}
THREE_REGIONS = frozenset({"us-east-1", "us-west-2", "eu-west-1"})


def _record(targets: Any, status: Any = None) -> dict[str, Any]:
    """An endpoint record with these ``target_regions`` and ``region_status``."""
    record: dict[str, Any] = {
        "endpoint_name": "my-llm",
        "ingress_path": "/inference/my-llm",
        "target_regions": targets,
        "spec": {
            "image": "vllm/vllm-openai:v0.34.0",
            "framework": "vllm",
            "args": ["--served-model-name", "served"],
        },
    }
    if status is not None:
        record["region_status"] = status
    return record


def _subset(status: dict[str, Any] | None = None) -> dict[str, Any]:
    """An endpoint in two of the three deployed Regions; by default us-east-1 is ready."""
    if status is None:
        status = {"us-west-2": CREATING, "us-east-1": RUNNING}
    return _record(["us-west-2", "us-east-1"], status)


# =============================================================================
# The choice
# =============================================================================


@pytest.mark.parametrize(
    ("record", "deployed", "options", "expected"),
    [
        pytest.param(
            _record(["us-east-1", "us-west-2", "eu-west-1"]),
            THREE_REGIONS,
            {},
            None,
            id="targets-cover-every-deployed-region",
        ),
        pytest.param(
            _record(["us-east-1", "us-west-2"]),
            {"us-east-1"},
            {},
            None,
            id="targets-cover-more-than-is-deployed",
        ),
        pytest.param(_record(["us-east-1"]), set(), {}, None, id="no-deployed-region-known"),
        pytest.param(_subset(), THREE_REGIONS, {}, "us-east-1", id="subset-first-ready-region"),
        pytest.param(
            _subset({"us-west-2": RUNNING, "us-east-1": RUNNING}),
            THREE_REGIONS,
            {},
            "us-west-2",
            id="subset-ready-regions-in-record-order",
        ),
        pytest.param(
            _subset({"us-west-2": CREATING, "us-east-1": CREATING}),
            THREE_REGIONS,
            {},
            "us-west-2",
            id="subset-none-ready-first-target",
        ),
        pytest.param(
            _record(["us-west-2"]), THREE_REGIONS, {}, "us-west-2", id="subset-no-status-yet"
        ),
        pytest.param(
            _record(["us-west-2", "us-east-1"], ["not", "a", "mapping"]),
            THREE_REGIONS,
            {},
            "us-west-2",
            id="status-not-a-mapping",
        ),
        pytest.param(
            _subset({"us-west-2": "running", "us-east-1": {"state": "running"}}),
            THREE_REGIONS,
            {},
            "us-west-2",
            id="status-entries-without-ready-replicas",
        ),
        pytest.param(
            _subset(
                {
                    "us-west-2": {"state": "running", "replicas_ready": True},
                    "us-east-1": {"state": "running", "replicas_ready": "2"},
                }
            ),
            THREE_REGIONS,
            {},
            "us-west-2",
            id="ready-count-must-be-a-number",
        ),
        pytest.param(
            _record(["us-west-2", "us-west-2", "", 7, "us-east-1"], {"us-east-1": RUNNING}),
            THREE_REGIONS,
            {},
            "us-east-1",
            id="junk-and-repeated-targets-skipped",
        ),
        pytest.param(_record("us-west-2"), THREE_REGIONS, {}, None, id="targets-not-a-list"),
        pytest.param(_record([None, ""]), THREE_REGIONS, {}, None, id="no-usable-target-names"),
        pytest.param({"endpoint_name": "my-llm"}, THREE_REGIONS, {}, None, id="no-targets-field"),
        pytest.param(
            _subset(),
            (),
            {"current_region": "us-west-2"},
            None,
            id="regional-mode-default-region-runs-it",
        ),
        pytest.param(
            _subset(),
            (),
            {"current_region": "eu-west-1"},
            "us-east-1",
            id="regional-mode-default-region-does-not",
        ),
        pytest.param(
            _record(["us-east-1"]),
            {"us-east-1"},
            {"current_region": "eu-west-1"},
            "us-east-1",
            id="regional-mode-ignores-coverage",
        ),
        pytest.param(
            _record(["cn-north-1", "cn-northwest-1"], {"cn-northwest-1": RUNNING}),
            {"cn-north-1", "cn-northwest-1"},
            {"global_route": False},
            "cn-northwest-1",
            id="no-global-route-chooses-even-with-full-coverage",
        ),
    ],
)
def test_choose_request_region(
    record: dict[str, Any], deployed: Any, options: dict[str, Any], expected: str | None
) -> None:
    assert choose_request_region(record, deployed, **options) == expected


def test_endpoint_target_regions_keeps_record_order_and_drops_junk() -> None:
    record = _record(["us-west-2", "us-east-1", "us-west-2", "", None])
    assert endpoint_target_regions(record) == ["us-west-2", "us-east-1"]
    assert endpoint_target_regions(_record("us-west-2")) == []
    assert endpoint_target_regions({}) == []
