"""The advisory data movement check of the capacity ranking.

With the cdk.json ``data_movement_check`` block enabled, ``gco capacity`` says
for each Region whether the inputs of ``--data`` and ``--dataset`` could be
used there, going by one tag on the S3 bucket each input comes from. There are
three answers:

- ``viable``: the input is already in the Region, or its classification allows
  the move.
- ``may not move``: the classification was read, the policy lists it, and it
  does not allow the Region. Only this answer leaves a Region out.
- ``unknown``: the classification cannot be told (no tag, an unreadable tag, a
  value the policy does not list, a dataset without a trustworthy manifest).
  The Region stays in the ranking, labelled.

With several inputs, one ``may not move`` decides, then one ``unknown``.

It is a check that advises. Enforcement lives elsewhere: GCO neither creates
nor reads the SCP, RCP, bucket or key policy that keeps data where it is, so
the operator keeps this policy in step with those, and ``--region``, the APIs
and ``kubectl`` are not limited by it
(docs/adr/0009-advisory-data-movement-check.md).

A ``--data`` input is in its bucket's Region. A ``--dataset`` input is in the
Regions holding a complete copy whose manifest names its S3 source, and is
classified by the bucket it was copied from, which each copy's manifest
records; the tags of the persistent buckets
holding the copies say nothing about the data.
"""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError

from cli.config import GCOConfig, project_cdk_json
from gco.data_movement_config import (
    DATA_MOVEMENT_CONTEXT_KEY,
    DataMovementConfigError,
    DataMovementSettings,
    validate_data_movement_config,
)

from .backends import NoEligibleRegionError
from .data_locality import DataInput, bucket_region, parse_s3_uri

#: A cdk.json key this close to the block's name is taken for a misspelling of it,
#: as is one that starts like it (``data_movement``, ``data_movement_policy``).
_MISSPELLING_RATIO = 0.85
_MISSPELLING_PREFIX = "datamovement"

#: The three answers for a Region.
VIABLE = "viable"
MAY_NOT_MOVE = "may not move"
UNKNOWN = "unknown"

#: How the ``reason`` of a Region left out of a ranking starts.
REFUSAL_PREFIX = "data movement check: "

#: Builds the S3 client of one Region.
type ClientFactory = Callable[[str], Any]


def _s3_client(region: str) -> Any:
    return boto3.client("s3", region_name=region)


def _squashed(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _refuse_misspellings(keys: Iterable[str], path: Path) -> None:
    wanted = _squashed(DATA_MOVEMENT_CONTEXT_KEY)
    for key in keys:
        if key == DATA_MOVEMENT_CONTEXT_KEY or key.startswith("_comment"):
            continue
        squashed = _squashed(key)
        close = difflib.SequenceMatcher(None, squashed, wanted).ratio() >= _MISSPELLING_RATIO
        if close or squashed.startswith(_MISSPELLING_PREFIX):
            raise DataMovementConfigError(
                f"{path} has the key {key!r}: did you mean context.{DATA_MOVEMENT_CONTEXT_KEY}?"
            )


@dataclass(frozen=True)
class InputClassification:
    """One input's classification, or why it has none, and the Regions it is already in."""

    uri: str
    classification: str | None = None
    problem: str | None = None
    locations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "locations": list(self.locations),
            "classification": self.classification,
            "problem": self.problem,
        }


@dataclass(frozen=True)
class RegionAnswer:
    """Whether the inputs could be used in one Region, and why not or why not known."""

    region: str
    answer: str
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"region": self.region, "answer": self.answer, "reason": self.reason}


@dataclass
class MovementCheck:
    """The check of one run's inputs against the policy."""

    settings: DataMovementSettings
    source: Path
    inputs: tuple[InputClassification, ...] = ()
    #: The answer for each Region asked about so far.
    answers: dict[str, RegionAnswer] = field(default_factory=dict)

    @property
    def applied(self) -> bool:
        """Whether there are inputs to check; without any, no Region is left out."""
        return bool(self.inputs)

    def answer(self, region: str) -> RegionAnswer:
        """The answer for ``region``, recorded in :attr:`answers`."""
        refused: list[str] = []
        unknown: list[str] = []
        for item in self.inputs:
            if region in item.locations:
                continue  # already there: nothing moves
            allowed = self.settings.classifications.get(item.classification or "")
            if item.problem is not None:
                unknown.append(f"{item.uri}: {item.problem}")
            elif allowed is None:
                unknown.append(
                    f"{item.uri}: classification {item.classification!r} is not listed in the policy"
                )
            elif region not in allowed:
                refused.append(
                    f"{item.uri} may not move to {region}: "
                    f"classification {item.classification!r} does not allow it"
                )
        if refused:
            found = RegionAnswer(region, MAY_NOT_MOVE, "; ".join(refused))
        elif unknown:
            found = RegionAnswer(region, UNKNOWN, "; ".join(unknown))
        else:
            found = RegionAnswer(region, VIABLE)
        self.answers[region] = found
        return found

    def candidates(self, regions: Sequence[str]) -> list[str]:
        """``regions`` without those the data may not move to.

        Raises:
            NoEligibleRegionError: ``regions`` is not empty and the data may
                move to none of them.
        """
        kept = [region for region in regions if self.answer(region).answer != MAY_NOT_MOVE]
        if regions and not kept:
            raise NoEligibleRegionError(
                f"The data movement check ({self.source}) finds that the data may not move to "
                f"any candidate Region: {self.describe_refused()}",
                self.refused(),
            )
        return kept

    def _refusals(self) -> list[RegionAnswer]:
        return [item for _, item in sorted(self.answers.items()) if item.answer == MAY_NOT_MOVE]

    def refused(self) -> list[dict[str, str]]:
        """The Regions the data may not move to, as ``ineligible_regions`` entries."""
        return [
            {"region": item.region, "reason": f"{REFUSAL_PREFIX}{item.reason}"}
            for item in self._refusals()
        ]

    def describe_refused(self) -> str:
        return ". ".join(str(item.reason) for item in self._refusals())

    def summary(self) -> str:
        """The one line that says what the check did."""
        if not self.applied:
            return (
                f"advisory data movement check ({self.source}) not applied: "
                "no --data or --dataset named"
            )
        return f"advisory data movement check ({self.source}) applied"

    def to_dict(self) -> dict[str, Any]:
        return {
            "advisory": True,
            "applied": self.applied,
            "config": str(self.source),
            "tag_key": self.settings.tag_key,
            "inputs": [item.to_dict() for item in self.inputs],
            "regions": (
                [item.to_dict() for _, item in sorted(self.answers.items())] if self.applied else []
            ),
        }


@dataclass(frozen=True)
class MovementPolicy:
    """The enabled policy and the cdk.json it was read from."""

    settings: DataMovementSettings
    source: Path

    def check(
        self,
        inputs: Sequence[DataInput] | None,
        *,
        config: GCOConfig,
        client_factory: ClientFactory | None = None,
    ) -> MovementCheck:
        """Classify ``inputs``; a read that fails is recorded on its input, never raised."""
        factory = client_factory or _s3_client
        classified = tuple(self._classify(item, config, factory) for item in inputs or ())
        return MovementCheck(self.settings, self.source, classified)

    def _classify(
        self, item: DataInput, config: GCOConfig, factory: ClientFactory
    ) -> InputClassification:
        #: Regions whose own dataset manifest does not show a copy there.
        unverified: set[str] = set()
        try:
            if item.dataset is None:
                bucket, _ = parse_s3_uri(item.uri)
                region = item.locations[0] if item.locations else None
            else:
                bucket, why_not = _dataset_source_bucket(item.dataset, config, unverified)
                region = None
                if why_not is None:
                    region, _ = bucket_region(factory(config.default_region), bucket)
            if item.dataset is not None and why_not is not None:
                found = InputClassification(item.uri, problem=why_not)
            elif region is None:
                found = InputClassification(
                    item.uri, problem=f"the Region of bucket {bucket!r} is unknown"
                )
            else:
                found = self._read_tag(item.uri, bucket, factory(region))
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "unknown error")
            found = InputClassification(
                item.uri, problem=f"its classification could not be read ({code})"
            )
        except Exception as exc:  # whatever went wrong, the answer is unknown
            found = InputClassification(
                item.uri, problem=f"its classification could not be read ({type(exc).__name__})"
            )
        return replace(found, locations=tuple(at for at in item.locations if at not in unverified))

    def _read_tag(self, uri: str, bucket: str, client: Any) -> InputClassification:
        try:
            tags = client.get_bucket_tagging(Bucket=bucket).get("TagSet", [])
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "NoSuchTagSet":
                raise
            tags = []
        for tag in tags:
            if tag.get("Key") == self.settings.tag_key:
                return InputClassification(uri, classification=str(tag.get("Value", "")))
        return InputClassification(
            uri, problem=f"bucket {bucket!r} has no {self.settings.tag_key!r} tag"
        )


def _dataset_source_bucket(
    name: str, config: GCOConfig, unverified: set[str]
) -> tuple[str, str | None]:
    """The bucket dataset ``name`` was copied from, or why it cannot be told.

    Every deployed Region's manifest is read, so a copy that cannot be read or
    parsed makes the answer unknown instead of being left out of the
    comparison. Only a Region with no manifest object is skipped: it has no
    complete copy. A Region whose manifest cannot be read, or is not a JSON
    object naming an ``s3://`` source, is added to ``unverified``: it does not
    count as already holding the dataset.
    """
    from cli.datasets import (
        MANIFEST_NAME,
        DatasetManager,
        ManifestParseError,
        dataset_prefix,
        read_manifest,
    )
    from cli.datasets import create_s3_client as create_dataset_client
    from cli.storage import StorageBucketNotFoundError

    manager = DatasetManager(config)
    key = dataset_prefix(name) + MANIFEST_NAME
    sources: set[str] = set()
    failures: list[str | Exception] = []  # in Region order; the first one is reported
    for region in manager.regions():
        unparsed = f"the manifest of its copy in {region} could not be parsed"
        try:
            try:
                bucket = manager.bucket(region)
            except StorageBucketNotFoundError:
                continue  # no persistent bucket, so no copy
            manifest = read_manifest(create_dataset_client(region), bucket, key, strict=True)
        except ManifestParseError:
            failures.append(f"{unparsed}: it is not a JSON object")
        except Exception as exc:  # go on: every Region's own manifest is judged
            failures.append(exc)
        else:
            if manifest is None:
                continue
            source = manifest.get("source")
            if isinstance(source, str) and re.match("s3://[^/]", source):
                sources.add(source)
                continue
            failures.append(f"{unparsed}: it records no S3 source")
        unverified.add(region)
    if failures:
        if isinstance(failures[0], Exception):
            raise failures[0]
        return "", failures[0]
    if not sources:
        return "", "no readable copy manifest records where it came from"
    if len(sources) > 1:
        return "", f"its copies record different sources ({', '.join(sorted(sources))})"
    bucket, _ = parse_s3_uri(sources.pop())
    return bucket, None


def load_movement_policy(path: Path | None = None) -> MovementPolicy | None:
    """The policy of the project's cdk.json, or ``None`` when it configures none.

    ``path`` defaults to :func:`cli.config.project_cdk_json`. A missing file,
    a file without the block and a well-formed block with ``enabled: false``
    all mean no check, unless the file raises below.

    Raises:
        DataMovementConfigError: cdk.json cannot be read or parsed, has a
            ``context`` that is not an object, or holds a malformed block
            (disabled or not), one outside ``context`` or a key close to the
            block's name. None of these reads as "no policy"; an unrelated name
            cannot be recognised and does.
    """
    path = path or project_cdk_json()
    if not path.exists():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DataMovementConfigError(
            f"{path} cannot be read, so whether a data movement check applies is unknown: {exc}"
        ) from exc
    context = document.get("context", {}) if isinstance(document, dict) else None
    if not isinstance(context, dict):
        raise DataMovementConfigError(f"{path} has no 'context' object")
    if DATA_MOVEMENT_CONTEXT_KEY in document:
        raise DataMovementConfigError(f"{path}: move {DATA_MOVEMENT_CONTEXT_KEY} under 'context'")
    _refuse_misspellings([*document, *context], path)
    settings = validate_data_movement_config(context.get(DATA_MOVEMENT_CONTEXT_KEY))
    return MovementPolicy(settings, path.resolve()) if settings.enabled else None
