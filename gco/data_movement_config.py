"""Dependency-light settings for the advisory data movement check.

The cdk.json ``data_movement_check`` block says, for each classification an S3
bucket may be tagged with, which Regions data with that classification may move
to. The ``gco`` capacity ranking reads it to advise on the Regions for a job's
input data (``cli/capacity/data_movement.py``). It enforces nothing: no API,
admission or IAM control reads it
(docs/adr/0009-advisory-data-movement-check.md).

This module holds the default and the validation without importing AWS CDK,
so ``ConfigLoader``, the CLI and the tests share one source.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from gco.aws_names import is_aws_region_name

#: cdk.json context key of the block.
DATA_MOVEMENT_CONTEXT_KEY = "data_movement_check"

#: The bucket tag key read when the block names none.
DEFAULT_TAG_KEY = "gco:classification"


class DataMovementConfigError(ValueError):
    """Raised when the ``data_movement_check`` block is invalid."""


@dataclass(frozen=True)
class DataMovementSettings:
    """The validated block; ``classifications`` maps a tag value to its allowed Regions."""

    enabled: bool = False
    tag_key: str = DEFAULT_TAG_KEY
    classifications: Mapping[str, frozenset[str]] = field(default_factory=dict)


def _settings(raw: Mapping[object, object], path: str, known: set[str]) -> dict[str, object]:
    """``raw`` without its ``_comment*`` keys, refusing any key outside ``known``."""
    settings = {
        str(name): value for name, value in raw.items() if not str(name).startswith("_comment")
    }
    unknown = sorted(set(settings) - known)
    if unknown:
        raise DataMovementConfigError(
            f"{path} has unknown key(s) {', '.join(unknown)}; "
            f"the known keys are {', '.join(sorted(known))}"
        )
    return settings


def _regions(raw: object, path: str) -> frozenset[str]:
    if not isinstance(raw, Mapping):
        raise DataMovementConfigError(f"{path} must be an object, got {raw!r}")
    regions = _settings(raw, path, {"allowed_regions"}).get("allowed_regions")
    if not isinstance(regions, list) or not all(
        isinstance(region, str) and is_aws_region_name(region) for region in regions
    ):
        raise DataMovementConfigError(
            f"{path}.allowed_regions must be a list of AWS Region names, got {regions!r}"
        )
    return frozenset(regions)


def validate_data_movement_config(raw: object) -> DataMovementSettings:
    """Return the settings of the block; ``None`` (absent) means the check is off.

    A present block must say ``enabled`` (a JSON boolean). Keys starting with
    ``_comment`` are documentation and are skipped.

    Raises:
        DataMovementConfigError: The block is not an object, names an
            unknown key, or holds a value of the wrong kind.
    """
    key = DATA_MOVEMENT_CONTEXT_KEY
    if raw is None:
        return DataMovementSettings()
    if not isinstance(raw, Mapping):
        raise DataMovementConfigError(f"{key} must be an object, got {type(raw).__name__}: {raw!r}")
    settings = _settings(raw, key, {"enabled", "tag_key", "classifications"})
    enabled = settings.get("enabled")
    if not isinstance(enabled, bool):
        raise DataMovementConfigError(f"{key}.enabled must be true or false, got {enabled!r}")
    tag_key = settings.get("tag_key", DEFAULT_TAG_KEY)
    if not isinstance(tag_key, str) or not tag_key or len(tag_key) > 128:
        raise DataMovementConfigError(
            f"{key}.tag_key must be an S3 tag key of 1 to 128 characters, got {tag_key!r}"
        )
    classifications = settings.get("classifications", {})
    if not isinstance(classifications, Mapping):
        raise DataMovementConfigError(
            f"{key}.classifications must be an object, got {classifications!r}"
        )
    return DataMovementSettings(
        enabled=enabled,
        tag_key=tag_key,
        classifications={
            str(name): _regions(value, f"{key}.classifications.{name}")
            for name, value in classifications.items()
            if not str(name).startswith("_comment")
        },
    )
