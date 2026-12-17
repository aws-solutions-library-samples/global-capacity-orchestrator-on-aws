"""`gco datasets` (`cli/commands/datasets_cmd.py`) through Click with the dataset manager faked: the Region options of `sync` and their usage errors, the table and JSON reports of a sync, a dry run and a sync with failures (non-zero exit), `list`, `status`, `uri`, `delete` with its confirmation, and the name and URI checks that refuse bad arguments."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from cli.commands.datasets_cmd import _size
from cli.config import GCOConfig
from cli.datasets import DatasetError, DeletePlan
from cli.main import cli

SOURCE = "s3://my-datasets/imagenet/"
GIB = 1024**3


@pytest.fixture
def config() -> GCOConfig:
    return GCOConfig(output_format="table")


@pytest.fixture(autouse=True)
def use_config(config: GCOConfig) -> Iterator[None]:
    with patch("cli.main.get_config", return_value=config):
        yield


@pytest.fixture
def manager() -> Iterator[MagicMock]:
    value = MagicMock()
    value.regions.return_value = ["us-east-1", "us-west-2"]
    with patch("cli.datasets.get_dataset_manager", return_value=value):
        yield value


def _record(region: str, **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "region": region,
        "bucket": f"persistent-{region}",
        "s3_uri": f"s3://persistent-{region}/datasets/imagenet/",
        "copied": {"objects": 3, "bytes": 3 * GIB},
        "skipped": {"objects": 1, "bytes": 512},
        "deleted": {"objects": 0, "bytes": 0},
        "failed": {"objects": 0, "bytes": 0},
        "failures": [],
        "manifest_written": True,
        "expiration_warning": None,
        "error": None,
        "ok": True,
    }
    record.update(overrides)
    return record


def _result(*records: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "name": "imagenet",
        "source": SOURCE,
        "source_region": "us-west-2",
        "source_objects": 4,
        "source_bytes": 3 * GIB + 512,
        "dry_run": False,
        "delete": False,
        "workers": 8,
        "regions": list(records),
        "failed_regions": [record["region"] for record in records if not record["ok"]],
    }
    result.update(overrides)
    return result


def _sync(runner: CliRunner, *args: str) -> Any:
    return runner.invoke(cli, ["datasets", "sync", "imagenet", SOURCE, *args])


@pytest.mark.parametrize(
    ("count", "text"),
    [
        (0, "0 B"),
        (1023, "1023 B"),
        (1024, "1.0 KiB"),
        (1536, "1.5 KiB"),
        (3 * GIB, "3.0 GiB"),
        (1024**6, "1024.0 PiB"),
    ],
)
def test_sizes(count: int, text: str) -> None:
    assert _size(count) == text


class TestSync:
    def test_the_named_regions_and_options_reach_the_sync(
        self, runner: CliRunner, manager: MagicMock
    ) -> None:
        manager.sync.return_value = _result(_record("us-east-1"), _record("us-west-2"))
        result = _sync(runner, "-r", "us-east-1", "-r", "us-west-2", "--delete", "--workers", "16")

        assert result.exit_code == 0, result.output
        manager.sync.assert_called_once_with(
            "imagenet",
            SOURCE,
            ["us-east-1", "us-west-2"],
            delete=True,
            dry_run=False,
            workers=16,
        )
        assert "Syncing dataset 'imagenet' in us-east-1, us-west-2..." in result.stdout
        assert f"Source {SOURCE} (us-west-2): 4 object(s), 3.0 GiB" in result.stdout
        assert (
            "✓ us-east-1 s3://persistent-us-east-1/datasets/imagenet/: copied 3 (3.0 GiB), "
            "skipped 1 (512 B), deleted 0 (0 B)"
        ) in result.stdout
        assert result.stderr == ""

    def test_all_regions_are_the_configured_regions(
        self, runner: CliRunner, manager: MagicMock
    ) -> None:
        manager.sync.return_value = _result(_record("us-east-1"), _record("us-west-2"))
        result = _sync(runner, "--all-regions")
        assert result.exit_code == 0, result.output
        assert manager.sync.call_args.args[2] == ["us-east-1", "us-west-2"]
        assert manager.sync.call_args.kwargs["workers"] == 8

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (["-r", "us-east-1", "--all-regions"], "Use -r/--region or --all-regions, not both"),
            ([], "Name a Region with -r/--region (repeatable), or use --all-regions"),
        ],
    )
    def test_the_regions_are_named_one_way(
        self, runner: CliRunner, manager: MagicMock, args: list[str], message: str
    ) -> None:
        result = _sync(runner, *args)
        assert result.exit_code == 2
        assert message in result.stderr
        manager.sync.assert_not_called()

    @pytest.mark.parametrize(
        ("argv", "message"),
        [
            (["Bad_Name", SOURCE], "'Bad_Name' is not a dataset name"),
            (["imagenet", "/data/imagenet"], "is not an S3 URI"),
        ],
    )
    def test_bad_arguments_are_usage_errors(
        self, runner: CliRunner, manager: MagicMock, argv: list[str], message: str
    ) -> None:
        result = runner.invoke(cli, ["datasets", "sync", *argv, "-r", "us-east-1"])
        assert result.exit_code == 2
        assert message in result.stderr
        manager.sync.assert_not_called()

    def test_workers_are_bounded(self, runner: CliRunner, manager: MagicMock) -> None:
        result = _sync(runner, "-r", "us-east-1", "--workers", "65")
        assert result.exit_code == 2
        manager.sync.assert_not_called()

    def test_json_is_the_whole_result(
        self, runner: CliRunner, manager: MagicMock, config: GCOConfig
    ) -> None:
        warning = (
            "The persistent bucket in us-east-1 expires objects 14 days after they are written"
        )
        expected = _result(_record("us-east-1", expiration_warning=warning))
        manager.sync.return_value = expected
        result = runner.invoke(
            cli, ["-o", "json", "datasets", "sync", "imagenet", SOURCE, "-r", "us-east-1"]
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == expected
        assert f"⚠ {warning}" in result.stderr

    def test_a_dry_run_shows_the_plan(self, runner: CliRunner, manager: MagicMock) -> None:
        copies = [
            {"key": f"part-{index:02d}.bin", "bytes": 1024, "reason": "missing"}
            for index in range(25)
        ]
        record = _record(
            "us-east-1",
            copied={"objects": 25, "bytes": 25 * 1024},
            deleted={"objects": 1, "bytes": 7},
            manifest_written=False,
            planned_copies=copies,
            planned_deletes=[{"key": "stale.bin", "bytes": 7}],
        )
        manager.sync.return_value = _result(record, dry_run=True)
        result = _sync(runner, "-r", "us-east-1", "--dry-run", "--delete")

        assert result.exit_code == 0, result.output
        assert manager.sync.call_args.kwargs["dry_run"] is True
        output = result.stdout
        assert "Planning dataset 'imagenet' in us-east-1..." in output
        assert "Dry run: nothing was copied, deleted or written" in output
        assert (
            "us-east-1 s3://persistent-us-east-1/datasets/imagenet/: would copy 25 (25.0 KiB), "
            "skip 1 (512 B), delete 1 (7 B)"
        ) in output
        assert "    copy part-00.bin (1.0 KiB, missing)" in output
        assert "    copy part-19.bin (1.0 KiB, missing)" in output
        assert "part-20.bin" not in output
        assert "    ... and 5 more (gco -o json lists them all)" in output
        assert "    delete stale.bin (7 B)" in output

    def test_failures_are_listed_and_exit_non_zero(
        self, runner: CliRunner, manager: MagicMock
    ) -> None:
        failed = _record(
            "us-west-2",
            copied={"objects": 1, "bytes": 33},
            failed={"objects": 1, "bytes": 22},
            failures=[
                {"key": "b.bin", "action": "copy", "bytes": 22, "error": "AccessDenied"},
                {"key": ".gco-dataset.json", "action": "manifest", "bytes": 0, "error": "Denied"},
            ],
            manifest_written=False,
            ok=False,
        )
        broken = _record("eu-west-1", error="AccessDenied on ListObjectsV2", ok=False)
        manager.sync.return_value = _result(_record("us-east-1"), failed, broken)
        result = _sync(runner, "-r", "us-east-1", "-r", "us-west-2", "-r", "eu-west-1")

        assert result.exit_code == 1
        assert "✓ us-east-1" in result.stdout
        errors = result.stderr
        assert (
            "✗ us-west-2 s3://persistent-us-west-2/datasets/imagenet/: copied 1 (33 B), "
            "skipped 1 (512 B), deleted 0 (0 B), failed 1 (22 B); no manifest written"
        ) in errors
        assert "    failed copy b.bin: AccessDenied" in errors
        assert "    failed manifest .gco-dataset.json: Denied" in errors
        assert (
            "✗ eu-west-1 s3://persistent-eu-west-1/datasets/imagenet/: "
            "AccessDenied on ListObjectsV2"
        ) in errors
        assert (
            "✗ Dataset 'imagenet' did not sync in us-west-2, eu-west-1; "
            "run the same command again to retry what failed"
        ) in errors

    def test_json_keeps_the_document_when_a_region_failed(
        self, runner: CliRunner, manager: MagicMock
    ) -> None:
        expected = _result(_record("us-east-1", error="boom", ok=False))
        manager.sync.return_value = expected
        result = runner.invoke(
            cli, ["-o", "json", "datasets", "sync", "imagenet", SOURCE, "-r", "us-east-1"]
        )
        assert result.exit_code == 1
        assert json.loads(result.stdout) == expected
        assert "did not sync in us-east-1" in result.stderr

    def test_a_sync_that_cannot_start(self, runner: CliRunner, manager: MagicMock) -> None:
        manager.sync.side_effect = DatasetError(f"{SOURCE} holds no objects to copy")
        result = _sync(runner, "-r", "us-east-1")
        assert result.exit_code == 1
        assert f"✗ Failed to sync dataset 'imagenet': {SOURCE} holds no objects" in result.stderr


def _row(region: str, name: str, state: str, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "region": region,
        "name": name,
        "state": state,
        "objects": 3 if state == "complete" else None,
        "bytes": 2048 if state == "complete" else None,
        "synced_at": "2026-12-04T03:00:00Z" if state == "complete" else None,
        "source": SOURCE if state == "complete" else None,
        "s3_uri": f"s3://persistent-{region}/datasets/{name}/",
    }
    row.update(overrides)
    return row


class TestList:
    def test_a_table_of_copies_and_a_warning_per_region_without_a_bucket(
        self, runner: CliRunner, manager: MagicMock
    ) -> None:
        manager.list_datasets.return_value = (
            [_row("us-east-1", "imagenet", "complete"), _row("us-west-2", "coco", "incomplete")],
            {"eu-west-1": "Persistent bucket not found in region 'eu-west-1'."},
        )
        result = runner.invoke(cli, ["datasets", "list"])

        assert result.exit_code == 0, result.output
        manager.list_datasets.assert_called_once_with(None)
        header, _, first, second = result.stdout.splitlines()
        assert header.split() == [
            "REGION",
            "NAME",
            "STATE",
            "OBJECTS",
            "SIZE",
            "SYNCED_AT",
            "SOURCE",
        ]
        assert first.split() == [
            "us-east-1",
            "imagenet",
            "complete",
            "3",
            "2.0",
            "KiB",
            "2026-12-04T03:00:00Z",
            SOURCE,
        ]
        assert second.split() == ["us-west-2", "coco", "incomplete", "-", "-", "-", "-"]
        assert "⚠ Persistent bucket not found in region 'eu-west-1'." in result.stderr

    def test_no_datasets(self, runner: CliRunner, manager: MagicMock) -> None:
        manager.list_datasets.return_value = ([], {})
        result = runner.invoke(cli, ["datasets", "list", "-r", "us-east-1"])
        assert result.exit_code == 0
        manager.list_datasets.assert_called_once_with("us-east-1")
        assert "No datasets found. Copy one with 'gco datasets sync'" in result.stdout

    def test_json(self, runner: CliRunner, manager: MagicMock) -> None:
        rows = [_row("us-east-1", "imagenet", "complete")]
        manager.list_datasets.return_value = (rows, {})
        result = runner.invoke(cli, ["-o", "json", "datasets", "list"])
        assert result.exit_code == 0
        assert json.loads(result.stdout) == rows

    def test_an_error(self, runner: CliRunner, manager: MagicMock) -> None:
        manager.list_datasets.side_effect = RuntimeError("denied")
        result = runner.invoke(cli, ["datasets", "list"])
        assert result.exit_code == 1
        assert "✗ Failed to list datasets: denied" in result.stderr


class TestStatus:
    def _status(self, rows: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
        status: dict[str, Any] = {
            "name": "imagenet",
            "regions": rows,
            "regions_without_bucket": {},
            "notes": [],
        }
        status.update(overrides)
        return status

    def test_a_table_and_the_notes(self, runner: CliRunner, manager: MagicMock) -> None:
        manager.status.return_value = self._status(
            [_row("us-east-1", "imagenet", "complete"), _row("us-west-2", "imagenet", "absent")],
            regions_without_bucket={
                "eu-west-1": "Persistent bucket not found in region 'eu-west-1'."
            },
            notes=["No manifest in ap-south-1: the last sync there failed"],
        )
        result = runner.invoke(cli, ["datasets", "status", "imagenet"])

        assert result.exit_code == 0, result.output
        manager.status.assert_called_once_with("imagenet")
        header, _, first, second = result.stdout.splitlines()
        assert header.split() == ["REGION", "STATE", "OBJECTS", "SIZE", "SYNCED_AT", "SOURCE"]
        assert first.split()[:3] == ["us-east-1", "complete", "3"]
        assert second.split() == ["us-west-2", "absent", "-", "-", "-", "-"]
        assert "⚠ Persistent bucket not found in region 'eu-west-1'." in result.stderr
        assert "⚠ No manifest in ap-south-1: the last sync there failed" in result.stderr

    def test_no_region_with_a_bucket(self, runner: CliRunner, manager: MagicMock) -> None:
        manager.status.return_value = self._status([], notes=["No Region has a copy"])
        result = runner.invoke(cli, ["datasets", "status", "imagenet"])
        assert result.exit_code == 0
        assert result.stdout == ""
        assert "⚠ No Region has a copy" in result.stderr

    def test_json(self, runner: CliRunner, manager: MagicMock) -> None:
        expected = self._status([_row("us-east-1", "imagenet", "complete")], notes=["note"])
        manager.status.return_value = expected
        result = runner.invoke(cli, ["-o", "json", "datasets", "status", "imagenet"])
        assert result.exit_code == 0
        assert json.loads(result.stdout) == expected
        assert "note" not in result.stderr

    def test_an_error_and_a_bad_name(self, runner: CliRunner, manager: MagicMock) -> None:
        manager.status.side_effect = RuntimeError("throttled")
        result = runner.invoke(cli, ["datasets", "status", "imagenet"])
        assert result.exit_code == 1
        assert "✗ Failed to read dataset 'imagenet': throttled" in result.stderr
        result = runner.invoke(cli, ["datasets", "status", "-x"])
        assert result.exit_code == 2


class TestUri:
    def test_the_uri_alone(self, runner: CliRunner, manager: MagicMock) -> None:
        manager.uri.return_value = "s3://persistent-us-east-1/datasets/imagenet/"
        result = runner.invoke(cli, ["datasets", "uri", "imagenet", "-r", "us-east-1"])
        assert result.exit_code == 0
        assert result.stdout == "s3://persistent-us-east-1/datasets/imagenet/\n"
        manager.uri.assert_called_once_with("imagenet", "us-east-1")

    def test_json(self, runner: CliRunner, manager: MagicMock) -> None:
        manager.uri.return_value = "s3://persistent-us-east-1/datasets/imagenet/"
        result = runner.invoke(
            cli, ["-o", "json", "datasets", "uri", "imagenet", "-r", "us-east-1"]
        )
        assert json.loads(result.stdout) == {
            "name": "imagenet",
            "region": "us-east-1",
            "s3_uri": "s3://persistent-us-east-1/datasets/imagenet/",
        }

    def test_a_region_is_required_and_errors_are_reported(
        self, runner: CliRunner, manager: MagicMock
    ) -> None:
        assert runner.invoke(cli, ["datasets", "uri", "imagenet"]).exit_code == 2
        manager.uri.side_effect = RuntimeError("Persistent bucket not found")
        result = runner.invoke(cli, ["datasets", "uri", "imagenet", "-r", "us-east-1"])
        assert result.exit_code == 1
        assert (
            "✗ Failed to find the copy of dataset 'imagenet' in us-east-1: Persistent bucket"
        ) in result.stderr


def _plan(*objects: tuple[str, int], manifest: bool = True) -> DeletePlan:
    return DeletePlan(
        "imagenet",
        "us-west-2",
        "persistent-us-west-2",
        objects,
        ((".gco-dataset.json", 200),) if manifest else (),
    )


def _deleted(count: int, size: int, failures: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "name": "imagenet",
        "region": "us-west-2",
        "bucket": "persistent-us-west-2",
        "s3_uri": "s3://persistent-us-west-2/datasets/imagenet/",
        "objects_deleted": count,
        "bytes_deleted": size,
        "failures": failures or [],
    }


class TestDelete:
    def _delete(self, runner: CliRunner, *args: str, **kwargs: Any) -> Any:
        return runner.invoke(
            cli, ["datasets", "delete", "imagenet", "-r", "us-west-2", *args], **kwargs
        )

    def test_the_confirmation_states_the_count(self, runner: CliRunner, manager: MagicMock) -> None:
        plan = _plan(("a.bin", 1024), ("b.bin", 824))
        manager.plan_delete.return_value = plan
        manager.delete.return_value = _deleted(3, 2048)
        result = self._delete(runner, input="y\n")

        assert result.exit_code == 0, result.output
        assert (
            "Delete the copy of dataset 'imagenet' in us-west-2: 3 object(s), 2.0 KiB?"
            in result.output
        )
        manager.plan_delete.assert_called_once_with("imagenet", "us-west-2")
        manager.delete.assert_called_once_with(plan)
        assert "✓ Deleted 3 object(s) (2.0 KiB) of dataset 'imagenet' in us-west-2" in result.stdout

    def test_declining_deletes_nothing(self, runner: CliRunner, manager: MagicMock) -> None:
        manager.plan_delete.return_value = _plan(("a.bin", 1))
        result = self._delete(runner, input="n\n")
        assert result.exit_code == 1
        assert "Aborted" in result.output
        manager.delete.assert_not_called()

    def test_yes_skips_the_confirmation(self, runner: CliRunner, manager: MagicMock) -> None:
        manager.plan_delete.return_value = _plan(("a.bin", 1))
        manager.delete.return_value = _deleted(2, 201)
        result = self._delete(runner, "-y")
        assert result.exit_code == 0
        assert "Delete the copy" not in result.output
        manager.delete.assert_called_once()

    def test_no_copy_to_delete(self, runner: CliRunner, manager: MagicMock) -> None:
        manager.plan_delete.return_value = _plan(manifest=False)
        manager.delete.return_value = _deleted(0, 0)
        result = runner.invoke(
            cli, ["-o", "json", "datasets", "delete", "imagenet", "-r", "us-west-2"]
        )
        assert result.exit_code == 0
        assert json.loads(result.stdout) == _deleted(0, 0)
        assert "⚠ No copy of dataset 'imagenet' in us-west-2" in result.stderr

    def test_no_copy_in_a_table(self, runner: CliRunner, manager: MagicMock) -> None:
        manager.plan_delete.return_value = _plan(manifest=False)
        manager.delete.return_value = _deleted(0, 0)
        result = self._delete(runner)
        assert result.exit_code == 0
        assert result.stdout == ""
        assert "⚠ No copy of dataset 'imagenet' in us-west-2" in result.stderr

    def test_json_prompts_on_stderr(self, runner: CliRunner, manager: MagicMock) -> None:
        manager.plan_delete.return_value = _plan(("a.bin", 1))
        manager.delete.return_value = _deleted(2, 201)
        result = runner.invoke(
            cli,
            ["-o", "json", "datasets", "delete", "imagenet", "-r", "us-west-2"],
            input="y\n",
        )
        assert result.exit_code == 0
        assert json.loads(result.stdout) == _deleted(2, 201)
        assert "Delete the copy of dataset" in result.stderr

    def test_failed_deletes_exit_non_zero(self, runner: CliRunner, manager: MagicMock) -> None:
        manager.plan_delete.return_value = _plan(("a.bin", 1))
        failures = [
            {"key": ".gco-dataset.json", "action": "delete", "bytes": 200, "error": "Denied"}
        ]
        manager.delete.return_value = _deleted(0, 0, failures)
        result = self._delete(runner, "-y")
        assert result.exit_code == 1
        assert "✓ Deleted" not in result.stdout
        assert "    failed .gco-dataset.json: Denied" in result.stderr
        assert (
            "✗ 1 object(s) of dataset 'imagenet' in us-west-2 were not deleted; "
            "run the same command again"
        ) in result.stderr

    def test_a_plan_that_cannot_be_made(self, runner: CliRunner, manager: MagicMock) -> None:
        manager.plan_delete.side_effect = RuntimeError("Persistent bucket not found")
        result = self._delete(runner, "-y")
        assert result.exit_code == 1
        assert (
            "✗ Failed to delete dataset 'imagenet' in us-west-2: Persistent bucket not found"
        ) in result.stderr
