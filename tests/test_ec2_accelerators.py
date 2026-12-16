"""EC2 accelerator classification: a `GpuInfo` entry made by AWS (trn3's
Trainium3 devices, made by "Annapurna") is a Neuron device, not a GPU, and the
standalone accelerator catalog script names the same manufacturers.

Tests for gco/ec2_accelerators.py. EC2 reported trn3.48xlarge's 16 Trainium3
devices under `GpuInfo` with no `NeuronInfo` in December 2026, where earlier
Trainium and Inferentia types use `NeuronInfo`. The capacity models, the
instance-type check and the reservation NodePool generator split a record's
`GpuInfo` with these helpers; their own suites cover those callers.
"""

from __future__ import annotations

import pytest

from gco import ec2_accelerators
from gco.ec2_accelerators import (
    AWS_ACCELERATOR_MANUFACTURERS,
    gpu_entries,
    is_aws_accelerator,
    neuron_entries_in_gpu_info,
)
from scripts import accelerator_catalog

TRAINIUM3 = {"Name": "Trainium3", "Manufacturer": "Annapurna", "Count": 16}
H100 = {"Name": "H100", "Manufacturer": "NVIDIA", "Count": 8}
RADEON = {"Name": "Radeon Pro V520", "Manufacturer": "AMD", "Count": 1}


@pytest.mark.parametrize(
    ("device", "expected"),
    [
        (TRAINIUM3, True),
        ({"Manufacturer": "annapurna"}, True),
        ({"Manufacturer": "AWS"}, True),
        (H100, False),
        (RADEON, False),
        ({"Manufacturer": 7}, False),
        ({}, False),
        ("Annapurna", False),
        (None, False),
    ],
)
def test_only_aws_made_entries_are_aws_accelerators(device: object, expected: bool) -> None:
    assert is_aws_accelerator(device) is expected


def test_a_trn3_record_has_neuron_devices_and_no_gpus() -> None:
    record = {"GpuInfo": {"Gpus": [TRAINIUM3]}}

    assert gpu_entries(record) == []
    assert neuron_entries_in_gpu_info(record) == [TRAINIUM3]


def test_gpus_stay_gpus_beside_an_aws_device() -> None:
    record = {"GpuInfo": {"Gpus": [H100, TRAINIUM3, RADEON]}}

    assert gpu_entries(record) == [H100, RADEON]
    assert neuron_entries_in_gpu_info(record) == [TRAINIUM3]


@pytest.mark.parametrize(
    "record",
    [
        {},
        {"GpuInfo": None},
        {"GpuInfo": "x"},
        {"GpuInfo": {}},
        {"GpuInfo": {"Gpus": "x"}},
        {"GpuInfo": {"Gpus": ["x", 7, None]}},
    ],
)
def test_a_missing_or_malformed_gpu_info_has_no_entries(record: dict[str, object]) -> None:
    assert gpu_entries(record) == []
    assert neuron_entries_in_gpu_info(record) == []


def test_the_catalog_script_names_the_same_manufacturers() -> None:
    # scripts/accelerator_catalog.py runs without the gco package, so it keeps
    # its own copy of the set.
    assert accelerator_catalog.AWS_ACCELERATOR_MANUFACTURERS == AWS_ACCELERATOR_MANUFACTURERS
    assert ec2_accelerators.__doc__ is not None
    assert "scripts/accelerator_catalog.py" in ec2_accelerators.__doc__
