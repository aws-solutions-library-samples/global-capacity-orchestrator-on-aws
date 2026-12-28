"""The advisory data movement check: the cdk.json `data_movement_check` block, the bucket tag that classifies each `--data` and `--dataset` input, and the answer for each Region (viable, may not move or unknown) in `gco capacity recommend-region`, `--auto-region` and `gco capacity stay-or-move`.

S3, the capacity reads and the Price List are fakes; nothing reaches AWS. Only
"may not move" leaves a Region out, and no fallback names such a Region; what
cannot be told is ranked and labelled unknown. With a cdk.json that parses and
holds no block or a well-formed disabled one (and no misnamed block key), every
result is what it was.
"""

from __future__ import annotations

import io
import json
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from cli.capacity import data_movement as module
from cli.capacity.backends import NoEligibleRegionError
from cli.capacity.data_locality import DataInput, resolve_data_inputs
from cli.capacity.data_movement import MAY_NOT_MOVE, UNKNOWN, VIABLE, load_movement_policy
from cli.capacity.multi_region import MultiRegionCapacityChecker, RegionCapacity
from cli.commands.capacity_cmd import capacity, movement_lines
from cli.commands.jobs_cmd import select_region_by_capacity
from cli.config import GCOConfig
from cli.datasets import read_manifest
from cli.storage import StorageBucketNotFoundError
from gco.config.config_loader import ConfigLoader, ConfigValidationError
from gco.data_movement_config import (
    DataMovementConfigError,
    validate_data_movement_config,
)
from tests._aws import client_error

EAST = "us-east-1"
WEST = "us-west-2"
IRELAND = "eu-west-1"
TAG = "gco:classification"

BLOCK = {
    "_comment": "skipped",
    "enabled": True,
    "classifications": {
        "_comment": "skipped",
        "open": {"allowed_regions": [EAST, WEST, IRELAND]},
        "eu-only": {"allowed_regions": [IRELAND]},
        "us-only": {"allowed_regions": [EAST, WEST]},
    },
}
OPEN = DataInput("s3://open-data/set/", (EAST,), 10.0)
EUROPE = DataInput("s3://eu-data/", (IRELAND,), 10.0)


class _S3:
    """A ``get_bucket_tagging`` fake: a tag value, a tag list or an error per bucket."""

    def __init__(self, **buckets: Any) -> None:
        self.buckets = {name.replace("_", "-"): value for name, value in buckets.items()}

    def get_bucket_tagging(self, Bucket: str) -> dict[str, Any]:
        value = self.buckets[Bucket]
        if isinstance(value, Exception):
            raise value
        if isinstance(value, str):
            value = [{"Key": "team", "Value": "a"}, {"Key": TAG, "Value": value}]
        return {"TagSet": value}

    def head_bucket(self, Bucket: str) -> dict[str, Any]:
        return {"BucketRegion": IRELAND}


BUCKETS = _S3(open_data="open", eu_data="eu-only")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project directory the CLI reads cdk.json from; its check is enabled."""
    monkeypatch.chdir(tmp_path)
    _write(tmp_path, BLOCK)
    return tmp_path


def _write(directory: Path, block: Any) -> Path:
    path = directory / "cdk.json"
    context = {"deployment_regions": {"regional": [EAST, WEST, IRELAND]}}
    if block is not None:
        context["data_movement_check"] = block
    path.write_text(json.dumps({"context": context}), encoding="utf-8")
    return path


def _checker(
    regions: Sequence[str] = (EAST, WEST, IRELAND), s3: Any = BUCKETS
) -> MultiRegionCapacityChecker:
    checker = object.__new__(MultiRegionCapacityChecker)
    checker.config = SimpleNamespace(default_region=EAST)
    checker._last_region_errors = []
    checker._session = MagicMock()
    prices = MagicMock()
    prices.get_products.return_value = {"PriceList": []}
    checker._session.client.side_effect = lambda service, **_: {"s3": s3, "pricing": prices}[
        service
    ]
    # Queue depth grows along ``regions``, so they rank in that order.
    checker.get_all_regions_capacity = MagicMock(
        return_value=[
            RegionCapacity(
                region=region,
                queue_depth=index,
                recommendation_score=index * 10,
                telemetry_status="complete",
            )
            for index, region in enumerate(regions)
        ]
    )
    return checker


def _check(inputs: Sequence[DataInput], s3: Any = BUCKETS) -> module.MovementCheck:
    found = load_movement_policy()
    assert found is not None
    return found.check(inputs, config=GCOConfig(default_region=EAST), client_factory=lambda _: s3)


# ---------------------------------------------------------------------------
# The cdk.json block
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("block", "message"),
    [
        ([], "must be an object"),
        ({"enabled": True, "classification": {}}, "unknown key"),
        ({"classifications": {}}, "enabled must be true or false"),
        ({"enabled": "true"}, "enabled must be true or false"),
        ({"enabled": True, "tag_key": ""}, "tag_key"),
        ({"enabled": True, "classifications": []}, "classifications must be an object"),
        ({"enabled": True, "classifications": {"a": [EAST]}}, "must be an object"),
        ({"enabled": True, "classifications": {"a": {"regions": [EAST]}}}, "unknown key"),
        ({"enabled": True, "classifications": {"a": {}}}, "list of AWS Region names"),
        (
            {"enabled": True, "classifications": {"a": {"allowed_regions": ["*"]}}},
            "list of AWS Region names",
        ),
    ],
)
def test_a_malformed_block_is_refused(block: Any, message: str) -> None:
    with pytest.raises(DataMovementConfigError, match=message):
        validate_data_movement_config(block)


def test_the_block_is_off_when_absent_and_read_when_present() -> None:
    assert not validate_data_movement_config(None).enabled
    settings = validate_data_movement_config(BLOCK)
    assert settings.tag_key == TAG
    assert settings.classifications["eu-only"] == {IRELAND}
    assert set(settings.classifications) == {"open", "eu-only", "us-only"}


def test_a_region_of_any_partition_may_be_allowed() -> None:
    regions = ["us-gov-west-1", "eusc-de-east-1", "cn-north-1"]
    settings = validate_data_movement_config(
        {"enabled": True, "classifications": {"a": {"allowed_regions": regions}}}
    )
    assert settings.classifications["a"] == set(regions)

    for malformed in ("us_east_1", "us-east", "us-east-1\n"):
        with pytest.raises(DataMovementConfigError, match="list of AWS Region names"):
            validate_data_movement_config(
                {"enabled": True, "classifications": {"a": {"allowed_regions": [malformed]}}}
            )


def test_synthesis_validates_the_block() -> None:
    context = json.loads((Path(__file__).resolve().parents[1] / "cdk.json").read_text("utf-8"))
    context = context["context"]
    assert ConfigLoader.from_context(context).get_data_movement_check_config().enabled is False
    context["data_movement_check"] = {"enabled": 1}
    with pytest.raises(ConfigValidationError, match="enabled must be true or false"):
        ConfigLoader.from_context(context)


@pytest.mark.parametrize("block", [None, {"enabled": False}])
def test_without_an_enabled_block_there_is_no_check(project: Path, block: Any) -> None:
    _write(project, block)
    assert load_movement_policy() is None


def test_without_a_cdk_json_there_is_no_check(tmp_path: Path) -> None:
    assert load_movement_policy(tmp_path / "cdk.json") is None


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("{", "cannot be read"),
        ("[]", "no 'context' object"),
        ('{"context": []}', "no 'context' object"),
        ('{"data_movement_check": {}, "context": {}}', "under 'context'"),
        ('{"context": {"data_movment_check": {}}}', "did you mean"),
        ('{"context": {"data-movement-check": {}}}', "did you mean"),
        ('{"context": {"data_movement": {}}}', "did you mean"),
        ('{"context": {"data_movement_policy": {}}}', "did you mean"),
        ('{"context": {"data_movement_filter": {}}}', "did you mean"),
    ],
)
def test_a_broken_or_misspelled_policy_never_reads_as_none(
    tmp_path: Path, text: str, message: str
) -> None:
    path = tmp_path / "cdk.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(DataMovementConfigError, match=message):
        load_movement_policy(path)


def test_the_real_key_and_unrelated_keys_are_not_taken_for_misspellings(project: Path) -> None:
    path = project / "cdk.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["context"].update(
        {"_comment_data_movement": "x", "data_retention": {}, "movement": {}, "database": {}}
    )
    path.write_text(json.dumps(document), encoding="utf-8")

    assert load_movement_policy(path) is not None


def test_the_repository_cdk_json_ships_the_check_off() -> None:
    path = Path(__file__).resolve().parents[1] / "cdk.json"
    assert load_movement_policy(path) is None
    block = json.loads(path.read_text(encoding="utf-8"))["context"]["data_movement_check"]
    assert block == {"enabled": False, "tag_key": TAG, "classifications": {}}


# ---------------------------------------------------------------------------
# The three answers
# ---------------------------------------------------------------------------


def _answers(check: module.MovementCheck, *regions: str) -> list[str]:
    return [check.answer(region).answer for region in regions or (EAST, WEST, IRELAND)]


def test_a_listed_classification_decides_where_the_data_may_move(project: Path) -> None:
    check = _check([DataInput("s3://eu-data/", (EAST,), 1.0)])

    # It is in us-east-1 already, so that Region moves nothing.
    assert _answers(check) == [VIABLE, MAY_NOT_MOVE, VIABLE]
    assert check.answer(WEST).reason == (
        "s3://eu-data/ may not move to us-west-2: classification 'eu-only' does not allow it"
    )


@pytest.mark.parametrize(
    ("tags", "problem"),
    [
        (
            client_error("AccessDenied", operation="GetBucketTagging"),
            "could not be read (AccessDenied)",
        ),
        (
            client_error("NoSuchTagSet", operation="GetBucketTagging"),
            "has no 'gco:classification' tag",
        ),
        ([{"Key": "GCO:Classification", "Value": "open"}], "has no 'gco:classification' tag"),
        (RuntimeError("boom"), "could not be read (RuntimeError)"),
    ],
)
def test_a_bucket_that_cannot_be_classified_is_unknown(
    project: Path, tags: Any, problem: str
) -> None:
    check = _check([OPEN], _S3(open_data=tags))

    assert problem in check.inputs[0].problem
    assert _answers(check) == [VIABLE, UNKNOWN, UNKNOWN]
    assert check.candidates([EAST, WEST, IRELAND]) == [EAST, WEST, IRELAND]


@pytest.mark.parametrize("value", ["secret", "Open", ""])
def test_a_value_the_policy_does_not_list_is_unknown(project: Path, value: str) -> None:
    check = _check([OPEN], _S3(open_data=value))

    assert check.answer(WEST).answer == UNKNOWN
    assert check.answer(WEST).reason == (
        f"{OPEN.uri}: classification {value!r} is not listed in the policy"
    )


def test_a_bucket_of_unknown_region_is_unknown_everywhere(project: Path) -> None:
    check = _check([DataInput("s3://gone/")])

    assert check.inputs[0].problem == "the Region of bucket 'gone' is unknown"
    assert _answers(check) == [UNKNOWN, UNKNOWN, UNKNOWN]


def test_with_several_inputs_may_not_move_beats_unknown_beats_viable(project: Path) -> None:
    mystery = DataInput("s3://mystery/", (IRELAND,), 1.0)
    check = _check([mystery, EUROPE], _S3(mystery=[], eu_data="eu-only"))

    assert _answers(check) == [MAY_NOT_MOVE, MAY_NOT_MOVE, VIABLE]
    both = _check([mystery, OPEN], _S3(mystery=[], open_data="open"))
    assert _answers(both) == [UNKNOWN, UNKNOWN, VIABLE]


def test_the_operator_names_the_tag_and_its_values(project: Path) -> None:
    _write(
        project,
        {
            "enabled": True,
            "tag_key": "data-residency",
            "classifications": {"EMEA": {"allowed_regions": [IRELAND]}},
        },
    )

    check = _check([OPEN], _S3(open_data=[{"Key": "data-residency", "Value": "EMEA"}]))

    assert _answers(check) == [VIABLE, MAY_NOT_MOVE, VIABLE]


# ---------------------------------------------------------------------------
# --dataset: classified by the bucket the copies came from
# ---------------------------------------------------------------------------


def _manifests(monkeypatch: pytest.MonkeyPatch, **manifests: Any) -> None:
    """A persistent bucket per Region keyword; ``None`` means the Region has no bucket."""
    found = {name.replace("_", "-"): value for name, value in manifests.items()}

    class _Manager:
        def __init__(self, config: Any) -> None:
            pass

        def regions(self) -> list[str]:
            return list(found)

        def bucket(self, region: str) -> str:
            if found[region] is None:
                raise StorageBucketNotFoundError(region)
            return f"persistent-{region}"

    def read(client: Any, bucket: str, key: str, *, strict: bool = False) -> Any:
        assert key == "datasets/images/.gco-dataset.json"
        value = found[bucket.removeprefix("persistent-")]
        if isinstance(value, Exception):
            raise value
        return value or None

    monkeypatch.setattr("cli.datasets.DatasetManager", _Manager)
    monkeypatch.setattr("cli.datasets.read_manifest", read)
    monkeypatch.setattr("cli.datasets.create_s3_client", lambda region: None)


IMAGES = DataInput("dataset:images", (EAST, WEST), 10.0, dataset="images")
FROM_EUROPE = {"source": "s3://eu-data/images/"}


def test_a_dataset_takes_the_classification_of_its_source(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _manifests(monkeypatch, us_east_1=FROM_EUROPE, us_west_2=None, eu_west_1={})

    check = _check([IMAGES])

    assert check.inputs[0].classification == "eu-only"
    # The copies are in us-east-1 and us-west-2 already; Ireland is where it may move.
    assert _answers(check, EAST, WEST, IRELAND, "ap-south-1") == [
        VIABLE,
        VIABLE,
        VIABLE,
        MAY_NOT_MOVE,
    ]


@pytest.mark.parametrize(
    ("west", "problem"),
    [
        ({"source": "s3://open-data/images/"}, "record different sources"),
        ({"total_bytes": 1}, "records no S3 source"),
        ({"source": "/tmp/images"}, "records no S3 source"),
        (client_error("AccessDenied", operation="GetObject"), "could not be read (AccessDenied)"),
    ],
)
def test_a_copy_that_cannot_be_trusted_makes_the_dataset_unknown(
    project: Path, monkeypatch: pytest.MonkeyPatch, west: Any, problem: str
) -> None:
    _manifests(monkeypatch, us_east_1=FROM_EUROPE, us_west_2=west)

    check = _check([IMAGES])

    assert problem in check.inputs[0].problem
    assert _answers(check, EAST, IRELAND) == [VIABLE, UNKNOWN]


def test_a_dataset_without_a_copy_is_unknown(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _manifests(monkeypatch, us_east_1={})

    assert "no readable copy manifest" in _check([IMAGES]).inputs[0].problem


def _manifest_objects(monkeypatch: pytest.MonkeyPatch, **bodies: bytes | None) -> None:
    """Manifest objects for the real reader; ``None`` means the Region has no object."""
    _manifests(monkeypatch, **dict.fromkeys(bodies, FROM_EUROPE))
    monkeypatch.setattr("cli.datasets.read_manifest", read_manifest)

    def client(region: str) -> Any:
        body = bodies[region.replace("-", "_")]
        found = MagicMock()
        if body is None:
            found.get_object.side_effect = client_error("NoSuchKey", operation="GetObject")
        else:
            found.get_object.return_value = {"Body": io.BytesIO(body)}
        return found

    monkeypatch.setattr("cli.datasets.create_s3_client", client)


GOOD = json.dumps(FROM_EUROPE).encode()
NOT_AN_OBJECT = "could not be parsed: it is not a JSON object"
NO_SOURCE = "could not be parsed: it records no S3 source"


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        (b"not json", NOT_AN_OBJECT),
        (GOOD[:-4], NOT_AN_OBJECT),
        (b"\xff\xfe\x00", NOT_AN_OBJECT),
        (b"", NOT_AN_OBJECT),
        (b"[1, 2]", NOT_AN_OBJECT),
        (b"null", NOT_AN_OBJECT),
        (b'{"total_bytes": 1}', NO_SOURCE),
        (b'{"source": "s3:///images/"}', NO_SOURCE),
    ],
    ids=["not-json", "truncated", "not-text", "empty", "array", "null", "no-source", "no-bucket"],
)
@pytest.mark.parametrize("others", [{}, {"us_east_1": GOOD, "eu_west_1": GOOD}])
def test_an_unparsable_manifest_makes_the_dataset_unknown(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    problem: str,
    others: dict[str, bytes],
) -> None:
    _manifest_objects(monkeypatch, us_west_2=body, **others)

    check = _check([IMAGES])

    assert check.inputs[0].problem == f"the manifest of its copy in {WEST} {problem}"
    assert check.inputs[0].classification is None
    assert _answers(check, "ap-south-1") == [UNKNOWN]


def test_a_region_without_a_manifest_object_holds_no_copy(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _manifest_objects(monkeypatch, us_east_1=GOOD, us_west_2=None)
    assert _check([IMAGES]).inputs[0].classification == "eu-only"

    _manifest_objects(monkeypatch, us_east_1=None, us_west_2=None)
    assert _check([IMAGES]).inputs[0].problem == (
        "no readable copy manifest records where it came from"
    )


def _copies(monkeypatch: pytest.MonkeyPatch, **bodies: bytes | Exception) -> DataInput:
    """Manifest objects behind the real reader and the real dataset lookup.

    Returns the ``--dataset`` input as data locality resolves it.
    """

    def client(region: str, **_: Any) -> Any:
        body = bodies[region.replace("-", "_")]
        found = MagicMock()
        if isinstance(body, Exception):
            found.get_object.side_effect = body
        else:
            found.get_object.side_effect = lambda **_: {"Body": io.BytesIO(body)}
        return found

    regions = [name.replace("_", "-") for name in bodies]
    monkeypatch.setattr("cli.datasets.DatasetManager.regions", lambda self: regions)
    monkeypatch.setattr("cli.datasets.DatasetManager.bucket", lambda self, region: f"b-{region}")
    monkeypatch.setattr("cli.datasets.create_s3_client", client)
    (found,) = resolve_data_inputs(
        datasets=["images"], probe_region=EAST, config=GCOConfig(default_region=EAST)
    )
    return found


@pytest.mark.parametrize("body", [b"{}", b'{"total_bytes": 1}'])
@pytest.mark.parametrize("good", [{"us_east_1": GOOD}, {}], ids=["beside-a-good-copy", "alone"])
def test_a_copy_whose_manifest_names_no_source_is_not_already_there(
    project: Path, monkeypatch: pytest.MonkeyPatch, body: bytes, good: dict[str, bytes]
) -> None:
    images = _copies(monkeypatch, us_west_2=body, **good)
    held = (EAST, WEST) if good else (WEST,)
    assert images.locations == held  # data locality still counts any JSON object

    check = _check([images])

    assert check.inputs[0].locations == ((EAST,) if good else ())
    assert _answers(check, EAST, WEST, "ap-south-1") == [
        VIABLE if good else UNKNOWN,
        UNKNOWN,
        UNKNOWN,
    ]
    assert images.locations == held


def test_every_copy_is_judged_after_one_cannot_be_read(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    denied = client_error("AccessDenied", operation="GetObject")
    images = _copies(monkeypatch, eu_west_1=denied, us_west_2=b"{}", us_east_1=GOOD)

    check = _check([images])

    assert "could not be read (AccessDenied)" in str(check.inputs[0].problem)
    assert _answers(check, EAST, WEST) == [VIABLE, UNKNOWN]


def test_the_default_client_is_an_s3_client_of_the_region() -> None:
    assert module._s3_client(IRELAND).meta.region_name == IRELAND


# ---------------------------------------------------------------------------
# The ranking
# ---------------------------------------------------------------------------


def test_regions_the_data_may_not_move_to_are_left_out_and_say_why(project: Path) -> None:
    result = _checker().recommend_region_for_job(data=[EUROPE])

    assert result["region"] == IRELAND
    assert [entry["region"] for entry in result["all_regions"]] == [IRELAND]
    assert [entry["region"] for entry in result["ineligible_regions"]] == [EAST, WEST]
    assert result["ineligible_regions"][0]["reason"] == (
        "data movement check: s3://eu-data/ may not move to us-east-1: "
        "classification 'eu-only' does not allow it"
    )
    assert result["reason"].endswith(f"data movement check ({project / 'cdk.json'}) applied")
    assert result["data_movement"]["applied"] is True
    answers = {item["region"]: item["answer"] for item in result["data_movement"]["regions"]}
    assert answers == {EAST: MAY_NOT_MOVE, WEST: MAY_NOT_MOVE, IRELAND: VIABLE}
    assert result["data_movement"]["inputs"] == [
        {
            "uri": "s3://eu-data/",
            "locations": [IRELAND],
            "classification": "eu-only",
            "problem": None,
        }
    ]


@pytest.mark.parametrize("instance_type", [None, "g5.xlarge"])
def test_unknown_regions_are_ranked_and_labelled(project: Path, instance_type: str | None) -> None:
    mystery = DataInput("s3://mystery/", (IRELAND,), 1.0)
    checker = _checker(s3=_S3(mystery=client_error("AccessDenied", operation="GetBucketTagging")))
    with patch("cli.capacity.multi_region.CapacityChecker") as capacity_checker:
        capacity_checker.return_value.check_instance_available_in_region.return_value = True
        capacity_checker.return_value.gpus_per_instance.return_value = 1
        capacity_checker.return_value.get_spot_placement_score.return_value = {}
        capacity_checker.return_value.get_spot_price_history.return_value = []
        capacity_checker.return_value.get_capacity_block_trend.return_value = 0.0
        result = checker.recommend_region_for_job(data=[mystery], instance_type=instance_type)

    labels = {entry["region"]: entry["data_movement"]["answer"] for entry in result["all_regions"]}
    assert labels == {EAST: UNKNOWN, WEST: UNKNOWN, IRELAND: VIABLE}
    assert result.get("ineligible_regions", []) == []
    said = f"whether the data may move to {result['region']} is unknown" in result["reason"]
    assert said == (labels[result["region"]] == UNKNOWN)


def test_without_data_no_region_is_left_out_and_the_result_says_so(project: Path) -> None:
    result = _checker().recommend_region_for_job()

    assert result["region"] == EAST
    assert result["reason"].endswith("not applied: no --data or --dataset named")
    assert result["data_movement"]["applied"] is False
    assert result["data_movement"]["regions"] == []
    assert "ineligible_regions" not in result


def test_with_the_check_off_the_result_is_unchanged(project: Path) -> None:
    _write(project, {"enabled": False, "classifications": {}})

    result = _checker().recommend_region_for_job(data=[EUROPE])

    assert result["region"] == IRELAND  # the data is weighed as before
    assert len(result["all_regions"]) == 3
    assert "data_movement" not in result
    assert "data_movement" not in result["all_regions"][0]
    assert "movement" not in result["reason"]


def test_when_the_data_may_move_to_no_candidate_the_ranking_fails(project: Path) -> None:
    checker = _checker(regions=(EAST, WEST))

    with pytest.raises(NoEligibleRegionError, match="may not move to any candidate") as failure:
        checker.recommend_region_for_job(data=[EUROPE])

    assert [entry["region"] for entry in failure.value.ineligible] == [EAST, WEST]


def _with_read_errors(
    checker: MultiRegionCapacityChecker, errors: Sequence[str]
) -> MultiRegionCapacityChecker:
    """``checker`` whose capacity sweep also failed to read ``errors``."""
    checker._last_region_errors = list(errors)
    return checker


UNREAD = ["eu-central-1: throttled", "ap-south-1: no credentials"]
SAID = "Capacity could not be read: eu-central-1: throttled; ap-south-1: no credentials"


@pytest.mark.parametrize(
    ("regions", "arguments"),
    [
        ((EAST, WEST), {}),
        ((), {}),  # no capacity read at all: the default-Region fallback
        ((EAST, WEST, IRELAND), {"backend": "pcs"}),  # refused and ineligible
    ],
)
def test_a_refusal_also_says_which_capacity_reads_failed(
    project: Path, regions: tuple[str, ...], arguments: dict[str, Any]
) -> None:
    errors: dict[str, NoEligibleRegionError] = {}
    for name, unread in (("read", []), ("unread", UNREAD)):
        with pytest.raises(NoEligibleRegionError) as failure:
            _with_read_errors(_checker(regions), unread).recommend_region_for_job(
                data=[EUROPE], **arguments
            )
        errors[name] = failure.value

    assert errors["read"].read_errors == []
    assert "Capacity could not be read" not in str(errors["read"])
    assert errors["unread"].read_errors == UNREAD
    assert errors["unread"].ineligible == errors["read"].ineligible
    if arguments:  # the backend's own message already lists the failed reads
        assert [str(errors["unread"]).count(error) for error in UNREAD] == [1, 1]
    else:
        assert str(errors["unread"]) == f"{errors['read']}. {SAID}"


@pytest.mark.parametrize("output", ["table", "json", "yaml"])
@pytest.mark.parametrize("unread", [[], UNREAD])
def test_recommend_region_shows_failed_reads_with_a_refusal(
    project: Path, output: str, unread: list[str]
) -> None:
    checker = _with_read_errors(_checker((EAST, WEST)), unread)
    config = GCOConfig(default_region=EAST, output_format=output)
    with (
        patch("cli.capacity.get_multi_region_capacity_checker", return_value=checker),
        patch("cli.commands.capacity_cmd.data_inputs", return_value=[EUROPE]),
    ):
        result = CliRunner().invoke(
            capacity, ["recommend-region", "--data", EUROPE.uri], obj=config
        )

    assert result.exit_code == 1
    assert "the data may not move to any candidate Region" in result.output
    assert (SAID in result.output) == bool(unread)
    assert ("Capacity could not be read" in result.output) == bool(unread)


def test_the_default_region_fallback_never_names_a_may_not_move_region(project: Path) -> None:
    with pytest.raises(NoEligibleRegionError, match="us-east-1"):
        _checker(regions=()).recommend_region_for_job(data=[EUROPE])

    viable = _checker(regions=()).recommend_region_for_job(data=[OPEN])
    unknown = _checker(regions=(), s3=_S3(mystery=[])).recommend_region_for_job(
        data=[DataInput("s3://mystery/", (IRELAND,), 1.0)]
    )

    assert viable["region"] == unknown["region"] == EAST
    assert "whether the data may move to us-east-1 is unknown" in unknown["reason"]


@pytest.mark.parametrize("backend", ["hyperpod", "pcs"])
def test_a_backend_ranking_is_checked_too(project: Path, backend: str) -> None:
    with pytest.raises(NoEligibleRegionError) as failure:
        _checker().recommend_region_for_job(backend=backend, data=[EUROPE])

    # Ireland is viable but runs no such cluster; the other refusals are still named.
    assert "Left out by the data movement check" in str(failure.value)
    assert [entry["region"] for entry in failure.value.ineligible] == [IRELAND, EAST, WEST]


def test_a_backend_failure_with_nothing_left_out_is_as_it_was(project: Path) -> None:
    with pytest.raises(NoEligibleRegionError) as failure:
        _checker().recommend_region_for_job(backend="pcs", data=[OPEN])

    assert "data movement" not in str(failure.value)


# ---------------------------------------------------------------------------
# The commands
# ---------------------------------------------------------------------------


def _recommend(*arguments: str, inputs: list[DataInput], output: str = "table") -> Any:
    config = GCOConfig(default_region=EAST, output_format=output, verbose=True)
    with (
        patch("cli.capacity.get_multi_region_capacity_checker", return_value=_checker()),
        patch("cli.commands.capacity_cmd.data_inputs", return_value=inputs),
    ):
        return CliRunner().invoke(capacity, ["recommend-region", *arguments], obj=config)


def test_recommend_region_shows_what_was_read_and_answered(project: Path) -> None:
    result = _recommend("--data", EUROPE.uri, inputs=[EUROPE])

    assert result.exit_code == 0, result.output
    assert f"Recommended region: {IRELAND}" in result.output
    assert f"Data movement check (advisory, from {project / 'cdk.json'})" in result.output
    assert "s3://eu-data/: classification 'eu-only'" in result.output
    assert "viable: eu-west-1" in result.output
    assert result.output.count("us-east-1: may not move") == 1
    assert "us-east-1: not eligible" not in result.output


def test_recommend_region_labels_unknown_in_text_and_json(project: Path) -> None:
    mystery = DataInput("s3://mystery/", (IRELAND,), 1.0)
    with patch.object(BUCKETS, "buckets", {"mystery": []}):
        text = _recommend("--data", mystery.uri, inputs=[mystery])
        document = json.loads(_recommend(inputs=[mystery], output="json").stdout)

    assert "us-west-2: unknown (s3://mystery/: bucket 'mystery' has no" in text.output
    assert document["data_movement"]["advisory"] is True
    assert {item["region"]: item["answer"] for item in document["data_movement"]["regions"]} == {
        EAST: UNKNOWN,
        WEST: UNKNOWN,
        IRELAND: VIABLE,
    }


def test_the_check_lines_name_no_viable_region_when_there_is_none() -> None:
    lines = movement_lines(
        {"data_movement": {"applied": True, "config": "cdk.json", "inputs": [], "regions": []}}
    )

    assert lines == ["Data movement check (advisory, from cdk.json)"]


def test_recommend_region_without_data_says_the_check_did_not_apply(project: Path) -> None:
    result = _recommend(inputs=[])

    assert "not applied: no --data or --dataset named" in result.output
    assert "Data movement check (advisory" not in result.output


def test_a_malformed_policy_fails_the_command(project: Path) -> None:
    _write(project, {"enabled": "yes"})

    result = _recommend(inputs=[])

    assert result.exit_code == 1
    assert "enabled must be true or false" in result.output


def test_auto_region_names_the_regions_left_out(project: Path) -> None:
    formatter = MagicMock()
    hints = SimpleNamespace(backend="eks", gpu_count=0)
    with (
        patch("cli.capacity.get_capacity_checker", return_value=_checker()),
        patch("cli.commands.jobs_cmd.data_inputs", return_value=[EUROPE]),
    ):
        region = select_region_by_capacity(
            GCOConfig(default_region=EAST), formatter, hints, data_uris=(EUROPE.uri,)
        )

    assert region == IRELAND
    warnings = [call.args[0] for call in formatter.print_warning.call_args_list]
    assert any(line.startswith("Data movement, us-west-2: may not move") for line in warnings)


def _stay_or_move(inputs: list[DataInput], *arguments: str, output: str = "table") -> Any:
    config = GCOConfig(default_region=EAST, output_format=output)
    transfers = MagicMock(notes=[])
    transfers.per_gb.return_value = 0.02
    with (
        patch("cli.commands.capacity_cmd.data_inputs", return_value=inputs),
        patch("cli.capacity.data_movement._s3_client", return_value=BUCKETS),
        patch("cli.capacity.data_locality.TransferPriceList", return_value=transfers),
    ):
        return CliRunner().invoke(
            capacity,
            ["stay-or-move", "--data", inputs[0].uri, "-r", EAST, "-r", IRELAND, *arguments],
            obj=config,
        )


def test_stay_or_move_does_not_compare_a_move_the_data_may_not_make(project: Path) -> None:
    # The data sits in us-east-1: staying is viable, moving to us-west-2 is not.
    home = DataInput("s3://eu-data/", (EAST,), 10.0)
    arguments = ("-r", WEST, "--wait-days", "1")

    result = _stay_or_move([home], *arguments)

    assert result.exit_code == 0, result.output
    assert f"Not compared: {WEST} (data movement check: s3://eu-data/ may not move" in (
        result.output
    )
    assert "data movement check" in result.output.splitlines()[-1]

    document = json.loads(_stay_or_move([home], *arguments, output="json").stdout)
    assert [option["region"] for option in document["options"]] == [EAST, IRELAND]
    assert document["options"][1]["data_movement"]["answer"] == VIABLE
    assert document["ineligible_regions"][0]["region"] == WEST
    assert document["data_movement"]["applied"] is True


def test_stay_or_move_compares_and_labels_an_unknown_region(project: Path) -> None:
    home = DataInput("s3://mystery/", (EAST,), 10.0)
    with patch.object(BUCKETS, "buckets", {"mystery": []}):
        text = _stay_or_move([home])
        document = json.loads(_stay_or_move([home], output="json").stdout)

    assert text.exit_code == 0, text.output
    assert f"Data movement to {IRELAND}: unknown (s3://mystery/" in text.output
    assert [option["data_movement"]["answer"] for option in document["options"]] == [
        VIABLE,
        UNKNOWN,
    ]
    assert "ineligible_regions" not in document


def test_stay_or_move_fails_when_the_policy_cannot_be_read(project: Path) -> None:
    _write(project, {"enabled": "yes"})

    result = _stay_or_move([EUROPE])

    assert result.exit_code == 1
    assert "enabled must be true or false" in result.output


def test_stay_or_move_without_the_check_is_unchanged(project: Path) -> None:
    _write(project, None)

    result = _stay_or_move([EUROPE], output="json")

    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert "ineligible_regions" not in document
    assert "data_movement" not in document


def _status(output: str) -> Any:
    checker = _checker()
    checker.get_all_regions_capacity.return_value = [RegionCapacity(region=EAST)]
    config = GCOConfig(default_region=EAST, output_format=output)
    with patch("cli.capacity.get_multi_region_capacity_checker", return_value=checker):
        return CliRunner().invoke(capacity, ["status"], obj=config)


@pytest.mark.parametrize("output", ["table", "json"])
def test_status_says_it_is_not_checked(project: Path, output: str) -> None:
    checked = _status(output)
    _write(project, None)
    plain = _status(output)

    assert checked.exit_code == 0, checked.output
    assert "not applied: this command names no input data" in checked.stderr
    assert "data movement" not in plain.output
    assert checked.stdout == plain.stdout  # the note is on stderr only


@pytest.mark.parametrize("output", ["table", "json"])
@pytest.mark.parametrize(
    "context",
    [{"data_movement_check": {"enabled": "yes"}}, {"data_movement_policy": {}}],
)
def test_status_fails_before_printing_when_the_block_is_broken(
    project: Path, output: str, context: dict[str, Any]
) -> None:
    (project / "cdk.json").write_text(json.dumps({"context": context}), encoding="utf-8")

    result = _status(output)

    assert result.exit_code == 1
    assert result.stdout == ""
    assert "data_movement" in result.stderr


def test_ai_recommend_says_it_is_not_checked(project: Path) -> None:
    with patch("cli.capacity.get_bedrock_capacity_advisor", side_effect=RuntimeError("stop")):
        result = CliRunner().invoke(capacity, ["ai-recommend", "-w", "train"], obj=GCOConfig())

    assert "not applied: this command names no input data" in result.stderr
