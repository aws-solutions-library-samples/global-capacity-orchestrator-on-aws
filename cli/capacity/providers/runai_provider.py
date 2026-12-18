"""The built-in ``runai`` capacity provider: ``gco capacity runai`` behind the provider interface.

``gco capacity provider runai`` reads the same NVIDIA Run:ai control plane as
``gco capacity runai``, configured the same way (the ``GCO_RUNAI_*``
environment variables only; docs/RUNAI.md) and through the same reader,
``cli/capacity/runai.py``, so its numbers are the same. This module only turns
options into the reader's request and the reader's report into a
:class:`~cli.capacity.providers.base.ProviderReport`. Its options are that
command's flags: ``cluster``, ``node-pool``, ``gpu-count``, ``project`` and
``page-size``. Like the command it takes no URL or credential.

Each row is a report row made flat: the GPU types become one string
(``Tesla-T4(T4)``, the EC2 GPU model in parentheses), their EC2 families a
comma-separated list, and the per-project quota list is left out (``project``
still adds that project's headroom), so ``gco --output json capacity runai``
stays the complete view. The report's notes become the warnings.
"""

from __future__ import annotations

import datetime
from collections.abc import Mapping
from typing import Any

from .. import runai
from .base import ProviderError, ProviderReport, Scalar

NAME = "runai"
DESCRIPTION = "GPU capacity of the node pools of an NVIDIA Run:ai control plane"
#: The options :meth:`RunAIProvider.read` takes: the ``gco capacity runai``
#: flags of the same names.
OPTIONS = ("cluster", "node-pool", "gpu-count", "project", "page-size")
#: The table's columns, before the ones ``gpu-count`` and ``project`` add.
COLUMNS = (
    "cluster",
    "node_pool",
    "gpu_types",
    "total_gpus",
    "allocated_gpus",
    "free_gpus",
    "whole_gpus_upper_bound",
)
#: Row fields the reader adds only for a ``gpu-count`` or ``project`` request.
_REQUESTED_FIELDS = ("fits_gpu_count", "project_headroom_gpus", "within_project_quota")


def _whole_number(options: Mapping[str, str], key: str, low: int, high: int | None) -> int | None:
    raw = options.get(key)
    if raw is None:
        return None
    try:
        value: int | None = int(raw)
    except ValueError:
        value = None
    if value is None or value < low or (high is not None and value > high):
        bound = f"from {low} to {high}" if high is not None else f"of at least {low}"
        raise ProviderError(f"option {key} must be a whole number {bound}, got {raw!r}")
    return value


def parse_options(options: Mapping[str, str]) -> tuple[runai.Request, int]:
    """The reader's request and page size for ``options``; a bad option is a :class:`ProviderError`."""
    unknown = sorted(set(options) - set(OPTIONS))
    if unknown:
        raise ProviderError(
            f"the runai provider does not take {', '.join(unknown)}; its options are "
            f"{', '.join(OPTIONS)}"
        )
    empty = [key for key in OPTIONS if options.get(key) == ""]
    if empty:
        raise ProviderError(f"give a value to {', '.join(empty)}")
    page_size = _whole_number(options, "page-size", 1, runai.MAX_PAGE_SIZE)
    request = runai.Request(
        cluster=options.get("cluster"),
        node_pool=options.get("node-pool"),
        gpu_count=_whole_number(options, "gpu-count", 1, None),
        project=options.get("project"),
    )
    return request, runai.MAX_PAGE_SIZE if page_size is None else page_size


def flat_row(row: Mapping[str, Any], control_plane: str) -> dict[str, Scalar]:
    """One row of the reader's report as a flat provider row."""
    gpu_types = row["gpu_types"]
    flat: dict[str, Scalar] = {
        "source": row["source"],
        "submit_compatible": row["submit_compatible"],
        "control_plane": control_plane,
        "cluster": row["cluster"],
        "cluster_id": row["cluster_id"],
        "node_pool": row["node_pool"],
        "node_pool_id": row["node_pool_id"],
        "phase": row["phase"],
        "is_default": row["is_default"],
        "gpu_types": ",".join(
            entry["gpu_type"] + (f"({entry['ec2_gpu_model']})" if entry["ec2_gpu_model"] else "")
            for entry in gpu_types
        ),
        "ec2_families": ",".join(
            sorted({family for entry in gpu_types for family in entry["ec2_families"]})
        ),
        "total_gpus": row["total_gpus"],
        "allocated_gpus": row["allocated_gpus"],
        "free_gpus": row["free_gpus"],
        "whole_gpus_upper_bound": row["whole_gpus_upper_bound"],
    }
    flat.update({key: row[key] for key in _REQUESTED_FIELDS if key in row})
    flat["observed_at"] = row["observed_at"]
    flat["valid_until"] = row["valid_until"]
    return flat


def to_provider_report(
    report: Mapping[str, Any], generated_at: datetime.datetime
) -> ProviderReport:
    """The reader's report (:func:`cli.capacity.runai.build_report`) as a provider report."""
    request = report["request"]
    columns = list(COLUMNS)
    if request["gpu_count"] is not None:
        columns.append("fits_gpu_count")
    if request["project"] is not None:
        columns.append("project_headroom_gpus")
    rows = report["rows"]
    return ProviderReport(
        provider=NAME,
        rows=[flat_row(row, report["control_plane"]) for row in rows],
        columns=columns,
        warnings=[
            *report["notes"],
            *(
                f"{row['cluster']}/{row['node_pool']}: {note}"
                for row in rows
                for note in row["notes"]
            ),
        ],
        generated_at=generated_at,
    )


class RunAIProvider:
    """``runai``: the node pools an NVIDIA Run:ai access key can see, read once."""

    name = NAME
    description = DESCRIPTION

    def read(self, options: Mapping[str, str]) -> ProviderReport:
        """Read the control plane ``GCO_RUNAI_URL`` names; a reader error is a :class:`ProviderError`."""
        request, page_size = parse_options(options)
        try:
            settings = runai.RunAISettings.from_env()
            report = runai.read_capacity(settings, request, page_size=page_size)
        except runai.RunAIError as exc:
            raise ProviderError(str(exc)) from exc
        return to_provider_report(report, datetime.datetime.now(datetime.UTC))
