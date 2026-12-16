"""Where EC2 ``DescribeInstanceTypes`` puts an instance type's accelerators.

EC2 reports NVIDIA and AMD GPUs under ``GpuInfo`` and AWS's Trainium and
Inferentia devices under ``NeuronInfo``, with one exception so far: trn3
reports its 16 Trainium3 devices under ``GpuInfo``, as GPUs made by
"Annapurna" (December 2026), and has no ``NeuronInfo``. Read naively, a
trn3.48xlarge has 16 GPUs and no Neuron devices. The helpers here count a
``GpuInfo`` entry made by AWS's chip maker as a Neuron device instead.

``scripts/accelerator_catalog.py`` runs without this package and keeps the
same manufacturer set; ``tests/test_ec2_accelerators.py`` checks the two agree.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: The ``GpuInfo.Gpus[].Manufacturer`` values, case-folded, that mark one of
#: AWS's own accelerators rather than a GPU.
AWS_ACCELERATOR_MANUFACTURERS = frozenset({"annapurna", "aws"})


def is_aws_accelerator(device: object) -> bool:
    """Whether a ``GpuInfo.Gpus[]`` entry is one of AWS's accelerators, not a GPU."""
    manufacturer = device.get("Manufacturer") if isinstance(device, Mapping) else None
    return (
        isinstance(manufacturer, str) and manufacturer.casefold() in AWS_ACCELERATOR_MANUFACTURERS
    )


def gpu_entries(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The ``GpuInfo.Gpus[]`` entries of one record that are GPUs."""
    gpu_info = record.get("GpuInfo")
    entries = gpu_info.get("Gpus") if isinstance(gpu_info, Mapping) else None
    return [
        entry
        for entry in (entries if isinstance(entries, list) else [])
        if isinstance(entry, Mapping) and not is_aws_accelerator(entry)
    ]


def neuron_entries_in_gpu_info(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The ``GpuInfo.Gpus[]`` entries of one record that are Neuron devices (trn3's)."""
    gpu_info = record.get("GpuInfo")
    entries = gpu_info.get("Gpus") if isinstance(gpu_info, Mapping) else None
    return [
        entry
        for entry in (entries if isinstance(entries, list) else [])
        if isinstance(entry, Mapping) and is_aws_accelerator(entry)
    ]
