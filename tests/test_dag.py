"""
Tests for the job-DAG pipeline feature in cli/dag.py.

Covers DagStep/DagDefinition construction, validate() across its
failure modes (duplicate step names, unknown dependencies, cycle
detection, missing manifest files), get_ready_steps topological
walk, load_dag YAML parsing, and the DagRunner execution loop that
submits jobs, polls for completion, and handles failures. Uses
tmp_path-backed YAML manifests so the filesystem paths resolve
during validation.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
import yaml
from click.testing import CliRunner

from cli.dag import DagDefinition, DagRunner, DagStep, load_dag

# =============================================================================
# DagStep Tests
# =============================================================================


class TestDagStep:
    def test_defaults(self):
        step = DagStep(name="train", manifest="train.yaml")
        assert step.status == "pending"
        assert step.depends_on == []
        assert step.job_name is None

    def test_with_dependencies(self):
        step = DagStep(name="train", manifest="train.yaml", depends_on=["preprocess"])
        assert step.depends_on == ["preprocess"]


# =============================================================================
# DagDefinition Tests
# =============================================================================


class TestDagDefinition:
    def _make_dag(self, steps):
        return DagDefinition(name="test", steps=steps)

    def test_simple_valid_dag(self, tmp_path):
        (tmp_path / "a.yaml").write_text("kind: Job")
        (tmp_path / "b.yaml").write_text("kind: Job")
        dag = self._make_dag(
            [
                DagStep(name="a", manifest=str(tmp_path / "a.yaml")),
                DagStep(name="b", manifest=str(tmp_path / "b.yaml"), depends_on=["a"]),
            ]
        )
        assert dag.validate() == []

    def test_duplicate_step_names(self, tmp_path):
        (tmp_path / "a.yaml").write_text("kind: Job")
        dag = self._make_dag(
            [
                DagStep(name="a", manifest=str(tmp_path / "a.yaml")),
                DagStep(name="a", manifest=str(tmp_path / "a.yaml")),
            ]
        )
        errors = dag.validate()
        assert any("Duplicate" in e for e in errors)

    def test_unknown_dependency(self, tmp_path):
        (tmp_path / "a.yaml").write_text("kind: Job")
        dag = self._make_dag(
            [
                DagStep(name="a", manifest=str(tmp_path / "a.yaml"), depends_on=["nonexistent"]),
            ]
        )
        errors = dag.validate()
        assert any("unknown step" in e for e in errors)

    def test_cycle_detection(self, tmp_path):
        (tmp_path / "a.yaml").write_text("kind: Job")
        (tmp_path / "b.yaml").write_text("kind: Job")
        dag = self._make_dag(
            [
                DagStep(name="a", manifest=str(tmp_path / "a.yaml"), depends_on=["b"]),
                DagStep(name="b", manifest=str(tmp_path / "b.yaml"), depends_on=["a"]),
            ]
        )
        errors = dag.validate()
        assert any("Cycle" in e for e in errors)

    def test_missing_manifest(self):
        dag = self._make_dag(
            [
                DagStep(name="a", manifest="/nonexistent/path.yaml"),
            ]
        )
        errors = dag.validate()
        assert any("not found" in e for e in errors)

    def test_get_ready_steps_no_deps(self):
        dag = self._make_dag(
            [
                DagStep(name="a", manifest="a.yaml"),
                DagStep(name="b", manifest="b.yaml"),
            ]
        )
        ready = dag.get_ready_steps()
        assert len(ready) == 2

    def test_get_ready_steps_with_deps(self):
        dag = self._make_dag(
            [
                DagStep(name="a", manifest="a.yaml", status="succeeded"),
                DagStep(name="b", manifest="b.yaml", depends_on=["a"]),
                DagStep(name="c", manifest="c.yaml", depends_on=["b"]),
            ]
        )
        ready = dag.get_ready_steps()
        assert len(ready) == 1
        assert ready[0].name == "b"

    def test_get_ready_steps_blocked(self):
        dag = self._make_dag(
            [
                DagStep(name="a", manifest="a.yaml", status="running"),
                DagStep(name="b", manifest="b.yaml", depends_on=["a"]),
            ]
        )
        ready = dag.get_ready_steps()
        assert len(ready) == 0

    def test_is_complete(self):
        dag = self._make_dag(
            [
                DagStep(name="a", manifest="a.yaml", status="succeeded"),
                DagStep(name="b", manifest="b.yaml", status="failed"),
            ]
        )
        assert dag.is_complete()

    def test_is_not_complete(self):
        dag = self._make_dag(
            [
                DagStep(name="a", manifest="a.yaml", status="succeeded"),
                DagStep(name="b", manifest="b.yaml", status="pending"),
            ]
        )
        assert not dag.is_complete()

    def test_has_failures(self):
        dag = self._make_dag(
            [
                DagStep(name="a", manifest="a.yaml", status="succeeded"),
                DagStep(name="b", manifest="b.yaml", status="failed"),
            ]
        )
        assert dag.has_failures()

    def test_no_failures(self):
        dag = self._make_dag(
            [
                DagStep(name="a", manifest="a.yaml", status="succeeded"),
                DagStep(name="b", manifest="b.yaml", status="succeeded"),
            ]
        )
        assert not dag.has_failures()

    def test_skipped_counts_as_complete(self):
        dag = self._make_dag(
            [
                DagStep(name="a", manifest="a.yaml", status="failed"),
                DagStep(name="b", manifest="b.yaml", status="skipped"),
            ]
        )
        assert dag.is_complete()


# =============================================================================
# load_dag Tests
# =============================================================================


class TestLoadDag:
    def test_load_valid_dag(self, tmp_path):
        dag_yaml = {
            "name": "my-pipeline",
            "region": "us-east-1",
            "namespace": "gco-jobs",
            "steps": [
                {"name": "step1", "manifest": "a.yaml"},
                {"name": "step2", "manifest": "b.yaml", "depends_on": ["step1"]},
            ],
        }
        dag_file = tmp_path / "dag.yaml"
        dag_file.write_text(yaml.dump(dag_yaml))

        dag = load_dag(str(dag_file))
        assert dag.name == "my-pipeline"
        assert dag.region == "us-east-1"
        assert len(dag.steps) == 2
        assert dag.steps[1].depends_on == ["step1"]

    def test_load_minimal_dag(self, tmp_path):
        dag_yaml = {
            "steps": [{"name": "only", "manifest": "job.yaml"}],
        }
        dag_file = tmp_path / "dag.yaml"
        dag_file.write_text(yaml.dump(dag_yaml))

        dag = load_dag(str(dag_file))
        assert dag.name == "dag"  # defaults to filename stem
        assert dag.namespace == "gco-jobs"
        assert dag.region is None

    def test_load_example_dag(self):
        dag = load_dag("examples/pipeline-dag.yaml")
        assert dag.name == "example-pipeline"
        assert len(dag.steps) == 2
        assert dag.steps[1].depends_on == ["preprocess"]


# =============================================================================
# DagRunner Tests
# =============================================================================


class TestDagRunner:
    @patch("cli.dag.get_job_manager")
    def test_run_simple_dag(self, mock_jm_factory):
        mock_jm = MagicMock()
        mock_jm_factory.return_value = mock_jm
        mock_jm._aws_client.discover_regional_stacks.return_value = {"us-east-1": {}}
        mock_jm.load_manifests.return_value = [{"metadata": {"name": "test-job"}}]

        # Mock wait_for_job to return a completed job
        mock_job = MagicMock()
        mock_job.status = "succeeded"
        mock_job.is_complete = True
        mock_jm.wait_for_job.return_value = mock_job

        dag = DagDefinition(
            name="test",
            steps=[DagStep(name="a", manifest="examples/simple-job.yaml")],
            region="us-east-1",
        )

        runner = DagRunner(job_manager=mock_jm)
        result = runner.run(dag)

        assert result.steps[0].status == "succeeded"
        assert not result.has_failures()

    @patch("cli.dag.get_job_manager")
    def test_run_dag_with_failure_skips_downstream(self, mock_jm_factory):
        mock_jm = MagicMock()
        mock_jm_factory.return_value = mock_jm
        mock_jm._aws_client.discover_regional_stacks.return_value = {"us-east-1": {}}
        mock_jm.load_manifests.return_value = [{"metadata": {"name": "test-job"}}]

        # First job fails
        mock_jm.submit_job.side_effect = Exception("Submit failed")

        dag = DagDefinition(
            name="test",
            steps=[
                DagStep(name="a", manifest="examples/simple-job.yaml"),
                DagStep(name="b", manifest="examples/simple-job.yaml", depends_on=["a"]),
            ],
            region="us-east-1",
        )

        runner = DagRunner(job_manager=mock_jm)
        result = runner.run(dag)

        assert result.steps[0].status == "failed"
        assert result.steps[1].status == "skipped"
        assert result.has_failures()

    @patch("cli.dag.get_job_manager")
    def test_run_dag_failure_skips_transitive_dependents(self, mock_jm_factory):
        mock_jm = MagicMock()
        mock_jm_factory.return_value = mock_jm
        mock_jm.submit_job.side_effect = RuntimeError("submit failed")
        mock_jm.load_manifests.return_value = [{"kind": "Job", "metadata": {"name": "a"}}]

        dag = DagDefinition(
            name="transitive-failure",
            steps=[
                DagStep(name="a", manifest="examples/simple-job.yaml"),
                DagStep(name="b", manifest="examples/simple-job.yaml", depends_on=["a"]),
                DagStep(name="c", manifest="examples/simple-job.yaml", depends_on=["b"]),
            ],
            region="us-east-1",
        )

        result = DagRunner(job_manager=mock_jm).run(dag)

        assert [step.status for step in result.steps] == ["failed", "skipped", "skipped"]
        mock_jm.submit_job.assert_called_once()

    @patch("cli.dag.get_job_manager")
    def test_run_waits_for_returned_job_identity(self, mock_jm_factory):
        mock_jm = MagicMock()
        mock_jm_factory.return_value = mock_jm
        mock_jm.load_manifests.return_value = [
            {"kind": "Job", "metadata": {"name": "requested", "namespace": "requested-ns"}}
        ]
        mock_jm.submit_job.return_value = {
            "resources": [{"kind": "Job", "name": "generated-abc", "namespace": "actual-ns"}]
        }
        mock_jm.wait_for_job.return_value = MagicMock(status="succeeded")
        dag = DagDefinition(
            name="generated-name",
            steps=[DagStep(name="a", manifest="examples/simple-job.yaml")],
            region="us-east-1",
        )

        result = DagRunner(job_manager=mock_jm).run(dag)

        assert result.steps[0].job_name == "generated-abc"
        mock_jm.wait_for_job.assert_called_once_with(
            job_name="generated-abc",
            namespace="actual-ns",
            region="us-east-1",
            timeout_seconds=3600,
            poll_interval=10,
        )

    @patch("cli.dag.get_job_manager")
    def test_run_dag_no_regions(self, mock_jm_factory):
        mock_jm = MagicMock()
        mock_jm_factory.return_value = mock_jm
        mock_jm._aws_client.discover_regional_stacks.return_value = {}

        dag = DagDefinition(
            name="test",
            steps=[DagStep(name="a", manifest="a.yaml")],
        )

        runner = DagRunner(job_manager=mock_jm)
        with pytest.raises(ValueError, match="No deployed regions"):
            runner.run(dag)


# =============================================================================
# CLI Tests
# =============================================================================


class TestDagCLI:
    def test_dag_help(self):
        from cli.main import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["dag", "--help"])
        assert result.exit_code == 0
        assert "run" in result.output
        assert "validate" in result.output

    def test_dag_validate_example(self):
        from cli.main import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["dag", "validate", "examples/pipeline-dag.yaml"])
        assert result.exit_code == 0
        assert "valid" in result.output

    def test_dag_dry_run_example(self):
        from cli.main import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["dag", "run", "examples/pipeline-dag.yaml", "--dry-run"])
        assert result.exit_code == 0
        assert "Execution order" in result.output
        assert "preprocess" in result.output
        assert "train" in result.output

    def test_dag_validate_invalid(self, tmp_path):
        from cli.main import cli

        dag_yaml = {
            "steps": [
                {"name": "a", "manifest": "/nonexistent.yaml", "depends_on": ["b"]},
            ],
        }
        dag_file = tmp_path / "bad.yaml"
        dag_file.write_text(yaml.dump(dag_yaml))

        runner = CliRunner()
        result = runner.invoke(cli, ["dag", "validate", str(dag_file)])
        assert result.exit_code == 1
        assert "unknown step" in result.output


# =============================================================================
# Extended DAG Tests
# =============================================================================


class TestDagDefinitionExtended:
    """Extended tests for DagDefinition."""

    def test_three_level_chain(self):
        dag = DagDefinition(
            name="chain",
            steps=[
                DagStep(name="a", manifest="a.yaml", status="succeeded"),
                DagStep(name="b", manifest="b.yaml", depends_on=["a"], status="succeeded"),
                DagStep(name="c", manifest="c.yaml", depends_on=["b"]),
            ],
        )
        ready = dag.get_ready_steps()
        assert len(ready) == 1
        assert ready[0].name == "c"

    def test_parallel_steps(self):
        dag = DagDefinition(
            name="parallel",
            steps=[
                DagStep(name="a", manifest="a.yaml"),
                DagStep(name="b", manifest="b.yaml"),
                DagStep(name="c", manifest="c.yaml"),
            ],
        )
        ready = dag.get_ready_steps()
        assert len(ready) == 3

    def test_diamond_dependency(self):
        dag = DagDefinition(
            name="diamond",
            steps=[
                DagStep(name="a", manifest="a.yaml", status="succeeded"),
                DagStep(name="b", manifest="b.yaml", depends_on=["a"], status="succeeded"),
                DagStep(name="c", manifest="c.yaml", depends_on=["a"], status="succeeded"),
                DagStep(name="d", manifest="d.yaml", depends_on=["b", "c"]),
            ],
        )
        ready = dag.get_ready_steps()
        assert len(ready) == 1
        assert ready[0].name == "d"

    def test_diamond_blocked(self):
        dag = DagDefinition(
            name="diamond",
            steps=[
                DagStep(name="a", manifest="a.yaml", status="succeeded"),
                DagStep(name="b", manifest="b.yaml", depends_on=["a"], status="succeeded"),
                DagStep(name="c", manifest="c.yaml", depends_on=["a"], status="running"),
                DagStep(name="d", manifest="d.yaml", depends_on=["b", "c"]),
            ],
        )
        ready = dag.get_ready_steps()
        assert len(ready) == 0  # d blocked because c is still running

    def test_validate_self_dependency(self, tmp_path):
        (tmp_path / "a.yaml").write_text("kind: Job")
        dag = DagDefinition(
            name="self",
            steps=[DagStep(name="a", manifest=str(tmp_path / "a.yaml"), depends_on=["a"])],
        )
        errors = dag.validate()
        assert any("Cycle" in e for e in errors)


class TestDagRunnerExtended:
    """Extended DagRunner tests."""

    @patch("cli.dag.get_job_manager")
    def test_run_with_timeout(self, mock_jm_factory):
        mock_jm = MagicMock()
        mock_jm_factory.return_value = mock_jm
        mock_jm._aws_client.discover_regional_stacks.return_value = {"us-east-1": {}}
        mock_jm.load_manifests.return_value = [{"metadata": {"name": "test"}}]
        mock_jm.wait_for_job.side_effect = TimeoutError("Timed out")

        dag = DagDefinition(
            name="timeout",
            steps=[
                DagStep(name="slow", manifest="examples/simple-job.yaml"),
                DagStep(name="after", manifest="examples/simple-job.yaml", depends_on=["slow"]),
            ],
            region="us-east-1",
        )

        runner = DagRunner(job_manager=mock_jm)
        result = runner.run(dag)

        assert result.steps[0].status == "failed"
        assert "Timed" in (result.steps[0].error or "")
        assert result.steps[1].status == "skipped"

    @patch("cli.dag.get_job_manager")
    def test_run_with_progress_callback(self, mock_jm_factory):
        mock_jm = MagicMock()
        mock_jm_factory.return_value = mock_jm
        mock_jm._aws_client.discover_regional_stacks.return_value = {"us-east-1": {}}
        mock_jm.load_manifests.return_value = [{"metadata": {"name": "test"}}]

        mock_job = MagicMock()
        mock_job.status = "succeeded"
        mock_job.is_complete = True
        mock_jm.wait_for_job.return_value = mock_job

        events = []

        def callback(step_name, status, msg):
            events.append((step_name, status))

        dag = DagDefinition(
            name="cb",
            steps=[DagStep(name="a", manifest="examples/simple-job.yaml")],
            region="us-east-1",
        )

        runner = DagRunner(job_manager=mock_jm)
        runner.run(dag, progress_callback=callback)

        statuses = [s for _, s in events]
        assert "started" in statuses
        assert "running" in statuses
        assert "succeeded" in statuses


# ============================================================================
# DAG CLI command coverage — run and validate error paths
# ============================================================================


class TestDagCmdRunCoverage:
    """Cover dag run command error and dry-run paths."""

    def test_validation_errors_exit_1(self, tmp_path):
        from cli.main import cli

        dag_yaml = {
            "name": "bad",
            "steps": [
                {"name": "a", "manifest": "/nonexistent.yaml", "depends_on": ["missing"]},
            ],
        }
        dag_file = tmp_path / "bad.yaml"
        dag_file.write_text(yaml.dump(dag_yaml))

        runner = CliRunner()
        result = runner.invoke(cli, ["dag", "run", str(dag_file)])
        assert result.exit_code == 1

    def test_dry_run_topological_order(self, tmp_path):
        from cli.main import cli

        m_a = tmp_path / "a.yaml"
        m_b = tmp_path / "b.yaml"
        m_a.write_text("kind: Job\napiVersion: batch/v1")
        m_b.write_text("kind: Job\napiVersion: batch/v1")

        dag_yaml = {
            "name": "test-dag",
            "steps": [
                {"name": "preprocess", "manifest": str(m_a)},
                {"name": "train", "manifest": str(m_b), "depends_on": ["preprocess"]},
            ],
        }
        dag_file = tmp_path / "dag.yaml"
        dag_file.write_text(yaml.dump(dag_yaml))

        runner = CliRunner()
        result = runner.invoke(cli, ["dag", "run", str(dag_file), "--dry-run"])
        assert result.exit_code == 0
        assert "Execution order" in result.output
        assert "preprocess" in result.output
        assert "train" in result.output

    @patch("cli.dag.get_dag_runner")
    def test_failure_exits_1(self, mock_runner_fn, tmp_path):
        from cli.dag import DagDefinition, DagStep
        from cli.main import cli

        m = tmp_path / "job.yaml"
        m.write_text("kind: Job\napiVersion: batch/v1")
        dag_yaml = {"name": "fail", "steps": [{"name": "s1", "manifest": str(m)}]}
        dag_file = tmp_path / "dag.yaml"
        dag_file.write_text(yaml.dump(dag_yaml))

        mock_runner = MagicMock()
        mock_runner.run.return_value = DagDefinition(
            name="fail",
            steps=[DagStep(name="s1", manifest=str(m), status="failed")],
        )
        mock_runner_fn.return_value = mock_runner

        runner = CliRunner()
        result = runner.invoke(cli, ["dag", "run", str(dag_file)])
        assert result.exit_code == 1

    @patch("cli.dag.load_dag")
    def test_exception_during_load(self, mock_load, tmp_path):
        from cli.main import cli

        dag_file = tmp_path / "dag.yaml"
        dag_file.write_text("name: test\nsteps: []")
        mock_load.side_effect = RuntimeError("parse error")

        runner = CliRunner()
        result = runner.invoke(cli, ["dag", "run", str(dag_file)])
        assert result.exit_code == 1
        assert "DAG execution failed" in result.output


class TestDagCmdValidateCoverage:
    """Cover dag validate error path."""

    @patch("cli.dag.load_dag")
    def test_load_error(self, mock_load, tmp_path):
        from cli.main import cli

        dag_file = tmp_path / "dag.yaml"
        dag_file.write_text("name: test\nsteps: []")
        mock_load.side_effect = RuntimeError("bad yaml")

        runner = CliRunner()
        result = runner.invoke(cli, ["dag", "validate", str(dag_file)])
        assert result.exit_code == 1
        assert "Failed to load DAG" in result.output


class TestDagRunProgressCallback:
    """Drive every branch of ``dag_cmd.dag_run.on_progress``.

    The callback fires per-step from inside ``DagRunner.run`` with one
    of six status values — ``started``, ``running``, ``succeeded``,
    ``failed``, ``skipped``, or anything containing ``completed``.
    Each branch routes to a different formatter call. The existing
    happy-path test stubs ``runner.run`` with a return value but never
    invokes the callback, leaving lines 74-86 of ``cli/commands/dag_cmd.py``
    untested.
    """

    @patch("cli.dag.get_dag_runner")
    def test_every_status_branch(self, mock_runner_fn, tmp_path):
        from cli.dag import DagDefinition, DagStep
        from cli.main import cli

        m = tmp_path / "job.yaml"
        m.write_text("kind: Job\napiVersion: batch/v1")
        dag_yaml = {
            "name": "demo",
            "steps": [
                {"name": "s1", "manifest": str(m)},
                {"name": "s2", "manifest": str(m), "depends_on": ["s1"]},
            ],
        }
        dag_file = tmp_path / "dag.yaml"
        dag_file.write_text(yaml.dump(dag_yaml))

        # Stub runner that drives the progress_callback through every
        # branch before returning a successful DagDefinition.
        def fake_run(_dag_def, *, region, timeout_per_step, progress_callback):
            progress_callback("s1", "started", "Starting s1")
            progress_callback("s1", "running", "kubectl apply...")
            progress_callback("s1", "succeeded", "ok")
            progress_callback("s2", "skipped", "dep failed")
            progress_callback("s2", "failed", "boom")
            progress_callback("", "completed in 1s", "DAG done")
            return DagDefinition(
                name="demo",
                steps=[
                    DagStep(name="s1", manifest=str(m), status="succeeded"),
                    DagStep(name="s2", manifest=str(m), status="failed"),
                ],
            )

        mock_runner = MagicMock()
        mock_runner.run.side_effect = fake_run
        mock_runner_fn.return_value = mock_runner

        runner = CliRunner()
        result = runner.invoke(cli, ["dag", "run", str(dag_file)])

        # Failures in the returned DagDefinition propagate as exit 1.
        assert result.exit_code == 1
        # And every status branch surfaced its expected formatter call.
        assert "Starting s1" in result.output
        assert "kubectl apply" in result.output
        assert "Completed" in result.output  # succeeded branch
        assert "dep failed" in result.output  # skipped branch
        assert "boom" in result.output  # failed branch
        assert "DAG done" in result.output  # "completed" branch


class TestDagMachineOutput:
    """``dag run`` / ``dag validate`` print exactly one document with -o json/yaml."""

    @staticmethod
    def _dag(tmp_path, steps=None):
        a = tmp_path / "a.yaml"
        b = tmp_path / "b.yaml"
        a.write_text("kind: Job\napiVersion: batch/v1")
        b.write_text("kind: Job\napiVersion: batch/v1")
        definition = {
            "name": "pipe",
            "region": "us-east-1",
            "steps": steps
            or [
                {"name": "prep", "manifest": str(a)},
                {"name": "train", "manifest": str(b), "depends_on": ["prep"]},
            ],
        }
        path = tmp_path / "dag.yaml"
        path.write_text(yaml.dump(definition))
        return str(path), str(a), str(b)

    @pytest.mark.parametrize("command", [["dag", "validate"], ["dag", "run", "--dry-run"]])
    @pytest.mark.parametrize("output_format", ["json", "yaml"])
    def test_valid_definition_is_one_document(self, tmp_path, command, output_format):
        from cli.main import cli

        path, a, b = self._dag(tmp_path)

        result = CliRunner().invoke(cli, ["-o", output_format, *command, path])

        assert result.exit_code == 0, result.output
        document = yaml.safe_load(result.stdout)
        assert document == {
            "name": "pipe",
            "valid": True,
            "errors": [],
            "region": "us-east-1",
            "namespace": "gco-jobs",
            "steps": [
                {"name": "prep", "manifest": a, "depends_on": []},
                {"name": "train", "manifest": b, "depends_on": ["prep"]},
            ],
            "execution_order": ["prep", "train"],
        }
        if output_format == "json":
            assert json.loads(result.stdout) == document

    @pytest.mark.parametrize("command", [["dag", "validate"], ["dag", "run"]])
    def test_invalid_definition_is_one_document_and_exit_1(self, tmp_path, command):
        from cli.main import cli

        path, _, _ = self._dag(
            tmp_path, steps=[{"name": "a", "manifest": "/nonexistent.yaml", "depends_on": ["x"]}]
        )

        result = CliRunner().invoke(cli, ["-o", "json", *command, path])

        assert result.exit_code == 1
        document = json.loads(result.stdout)
        assert document["valid"] is False
        assert "Step 'a' depends on unknown step 'x'" in document["errors"]
        assert "execution_order" not in document

    @pytest.mark.parametrize("failed", [False, True])
    @patch("cli.dag.get_dag_runner")
    def test_run_is_one_document_with_step_statuses(self, mock_runner_fn, tmp_path, failed):
        from cli.dag import DagDefinition, DagStep
        from cli.main import cli

        path, a, b = self._dag(tmp_path)

        def run(dag_def, region=None, timeout_per_step=None, progress_callback=None):
            progress_callback("pipe", "started", "Running DAG 'pipe' with 2 steps")
            progress_callback("prep", "succeeded", "done")
            summary = "completed with failures" if failed else "completed"
            progress_callback("pipe", summary, "DAG 'pipe': summary")
            return DagDefinition(
                name="pipe",
                region="us-east-1",
                steps=[
                    DagStep(name="prep", manifest=a, status="succeeded", job_name="prep-x"),
                    DagStep(
                        name="train",
                        manifest=b,
                        depends_on=["prep"],
                        status="failed" if failed else "succeeded",
                        error="boom" if failed else None,
                    ),
                ],
            )

        mock_runner_fn.return_value.run.side_effect = run

        result = CliRunner().invoke(cli, ["-o", "json", "dag", "run", path])

        assert result.exit_code == (1 if failed else 0), result.output
        document = json.loads(result.stdout)
        assert document["status"] == ("failed" if failed else "succeeded")
        assert [(s["name"], s["status"]) for s in document["steps"]] == [
            ("prep", "succeeded"),
            ("train", "failed" if failed else "succeeded"),
        ]
        assert document["steps"][0]["job_name"] == "prep-x"


# =============================================================================
# The Region a DAG runs in
# =============================================================================


class TestDagRunnerRecordsItsRegion:
    """The returned definition names the Region the steps ran in, not the file's."""

    @staticmethod
    def _manager(stacks=None):
        manager = MagicMock()
        manager._aws_client.discover_regional_stacks.return_value = stacks or {}
        manager.load_manifests.return_value = [{"kind": "Job", "metadata": {"name": "a"}}]
        manager.submit_job.return_value = {}
        manager.wait_for_job.return_value = MagicMock(status="succeeded")
        return manager

    @staticmethod
    def _dag(region=None):
        return DagDefinition(
            name="pipe", steps=[DagStep(name="a", manifest="a.yaml")], region=region
        )

    def test_an_override_replaces_the_dag_files_region(self):
        manager = self._manager()

        result = DagRunner(job_manager=manager).run(self._dag("us-east-1"), region="eu-west-1")

        assert result.region == "eu-west-1"
        assert manager.submit_job.call_args.kwargs["target_region"] == "eu-west-1"
        assert manager.wait_for_job.call_args.kwargs["region"] == "eu-west-1"

    def test_the_dag_files_region_is_kept_without_an_override(self):
        result = DagRunner(job_manager=self._manager()).run(self._dag("us-east-1"))

        assert result.region == "us-east-1"

    def test_the_first_deployed_region_is_recorded_when_none_is_named(self):
        manager = self._manager({"us-west-2": {}, "us-east-1": {}})

        result = DagRunner(job_manager=manager).run(self._dag())

        assert result.region == "us-west-2"
        assert manager.submit_job.call_args.kwargs["target_region"] == "us-west-2"

    def test_the_start_notice_names_the_region(self):
        """In table mode this line is how a run without --region says where it went."""
        notices = []

        DagRunner(job_manager=self._manager({"us-west-2": {}})).run(
            self._dag(), progress_callback=lambda *notice: notices.append(notice)
        )

        assert notices[0] == ("pipe", "started", "Running DAG 'pipe' with 1 steps in us-west-2")


class TestDagRunAutoRegion:
    """``gco dag run --auto-region`` ranks the deployed Regions for the DAG's steps."""

    QUEUE_LABEL = {"kueue.x-k8s.io/queue-name": "gco-hyperpod"}

    @staticmethod
    def _job(gpus=0, labels=None):
        container = {"name": "t", "image": "img"}
        if gpus:
            container["resources"] = {"limits": {"nvidia.com/gpu": str(gpus)}}
        return {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": "j", "labels": labels or {}},
            "spec": {"template": {"spec": {"containers": [container]}}},
        }

    def _dag(self, tmp_path, *, region="us-east-1", steps=None):
        """A two-step DAG file (no GPUs, then 2 GPUs) and its path."""
        manifests = steps or [self._job(), self._job(gpus=2)]
        definition = {"name": "pipe", "steps": []}
        if region:
            definition["region"] = region
        for index, manifest in enumerate(manifests):
            path = tmp_path / f"step-{index}.yaml"
            path.write_text(yaml.dump(manifest))
            step = {"name": f"s{index}", "manifest": str(path)}
            if index:
                step["depends_on"] = [f"s{index - 1}"]
            definition["steps"].append(step)
        dag_file = tmp_path / "dag.yaml"
        dag_file.write_text(yaml.dump(definition))
        return str(dag_file)

    @staticmethod
    def _invoke(args, recommendation=None, *, raises=None, inputs=None):
        """Run ``gco dag run`` with a stub runner, capacity checker and data resolver."""
        from cli.main import cli

        def load(path):
            with open(path, encoding="utf-8") as handle:
                return list(yaml.safe_load_all(handle))

        def run(dag_def, region=None, timeout_per_step=None, progress_callback=None):
            return DagDefinition(
                name=dag_def.name,
                region=region or dag_def.region,
                steps=[
                    DagStep(name=s.name, manifest=s.manifest, status="succeeded")
                    for s in dag_def.steps
                ],
            )

        runner = MagicMock()
        runner.job_manager.load_manifests.side_effect = load
        runner.run.side_effect = run
        checker = MagicMock()
        if raises is not None:
            checker.recommend_region_for_job.side_effect = raises
        else:
            checker.recommend_region_for_job.return_value = recommendation or {
                "region": "eu-west-1",
                "reason": "lowest queue",
            }
        with (
            patch("cli.dag.get_dag_runner", return_value=runner),
            patch("cli.capacity.get_capacity_checker", return_value=checker),
            patch(
                "cli.commands.capacity_cmd.resolve_data_inputs", return_value=inputs or []
            ) as resolve,
        ):
            result = CliRunner().invoke(cli, args)
        return result, runner, checker, resolve

    def test_the_ranking_reads_every_step_and_the_dag_runs_in_its_pick(self, tmp_path):
        path = self._dag(tmp_path)

        result, runner, checker, resolve = self._invoke(["dag", "run", path, "--auto-region"])

        assert result.exit_code == 0, result.output
        # Both step manifests were read: the pipeline asks for its largest step.
        assert runner.job_manager.load_manifests.call_count == 2
        checker.recommend_region_for_job.assert_called_once_with(
            gpu_required=True, gpu_count=2, backend="eks"
        )
        resolve.assert_not_called()
        assert runner.run.call_args.kwargs["region"] == "eu-west-1"
        assert "--auto-region replaces the DAG file's region (us-east-1)" in result.output
        assert "Selected region: eu-west-1 (lowest queue)" in result.output

    def test_a_dag_file_without_a_region_has_nothing_to_replace(self, tmp_path):
        path = self._dag(tmp_path, region=None)

        result, runner, _, _ = self._invoke(["dag", "run", path, "--auto-region"])

        assert result.exit_code == 0, result.output
        assert runner.run.call_args.kwargs["region"] == "eu-west-1"
        assert "replaces the DAG file's region" not in result.output

    def test_a_named_region_wins_and_nothing_is_ranked(self, tmp_path):
        path = self._dag(tmp_path)

        result, runner, checker, _ = self._invoke(
            ["dag", "run", path, "--auto-region", "--region", "ap-southeast-2"]
        )

        assert result.exit_code == 0, result.output
        checker.recommend_region_for_job.assert_not_called()
        runner.job_manager.load_manifests.assert_not_called()
        assert runner.run.call_args.kwargs["region"] == "ap-southeast-2"
        assert "Selected region" not in result.output

    def test_without_the_flag_the_runner_resolves_the_region(self, tmp_path):
        path = self._dag(tmp_path)

        result, runner, checker, _ = self._invoke(["dag", "run", path])

        assert result.exit_code == 0, result.output
        checker.recommend_region_for_job.assert_not_called()
        assert runner.run.call_args.kwargs["region"] is None

    def test_a_step_routed_to_hyperpod_limits_the_ranking_to_hyperpod_regions(self, tmp_path):
        path = self._dag(
            tmp_path, steps=[self._job(gpus=8), self._job(gpus=4, labels=self.QUEUE_LABEL)]
        )

        result, runner, checker, _ = self._invoke(
            ["dag", "run", path, "--auto-region"],
            {"region": "us-west-2", "reason": "HyperPod cluster InService, fits the 4 GPUs"},
        )

        assert result.exit_code == 0, result.output
        # The pool is sized for the HyperPod step; the 8-GPU step runs on EKS.
        checker.recommend_region_for_job.assert_called_once_with(
            gpu_required=True, gpu_count=4, backend="hyperpod"
        )
        assert runner.run.call_args.kwargs["region"] == "us-west-2"
        assert (
            "A step of the DAG is routed to SageMaker HyperPod (by queue); "
            "ranking the Regions where HyperPod is deployed..."
        ) in result.output

    def test_no_eligible_region_stops_before_any_step_is_submitted(self, tmp_path):
        from cli.capacity import NoEligibleRegionError

        path = self._dag(tmp_path, steps=[self._job(gpus=1, labels=self.QUEUE_LABEL)])

        result, runner, _, _ = self._invoke(
            ["dag", "run", path, "--auto-region"],
            raises=NoEligibleRegionError("No deployed Region runs SageMaker HyperPod", []),
        )

        assert result.exit_code == 1
        runner.run.assert_not_called()
        assert "DAG execution failed: No deployed Region runs SageMaker HyperPod" in result.output

    def test_the_input_data_is_weighed_and_what_could_not_be_read_is_reported(self, tmp_path):
        path = self._dag(tmp_path)
        located = [MagicMock(name="input")]

        result, runner, checker, resolve = self._invoke(
            [
                "dag",
                "run",
                path,
                "--auto-region",
                "--data",
                "s3://train-data/set/",
                "--dataset",
                "imagenet",
            ],
            {
                "region": "us-east-1",
                "reason": "120 GB of input is in us-east-1",
                "data_locality": {"notes": ["s3://train-data/set/: size unknown"]},
            },
            inputs=located,
        )

        assert result.exit_code == 0, result.output
        assert resolve.call_args.args == (("s3://train-data/set/",), ("imagenet",))
        checker.recommend_region_for_job.assert_called_once_with(
            gpu_required=True, gpu_count=2, backend="eks", data=located
        )
        assert runner.run.call_args.kwargs["region"] == "us-east-1"
        assert "Input data: s3://train-data/set/: size unknown" in result.output

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (["--data", "s3://train-data"], "add --auto-region"),
            (["--dataset", "imagenet", "-r", "us-east-1"], "add --auto-region"),
            (["--data-size-gb", "5"], "add --auto-region"),
            (["--auto-region", "--data-size-gb", "5"], "--data-size-gb is the size of"),
        ],
    )
    def test_data_that_would_not_be_weighed_is_refused(self, tmp_path, args, message):
        path = self._dag(tmp_path)

        result, runner, checker, _ = self._invoke(["dag", "run", path, *args])

        assert result.exit_code == 2, result.output
        assert message in result.output
        checker.recommend_region_for_job.assert_not_called()
        runner.run.assert_not_called()

    def test_a_dry_run_chooses_no_region(self, tmp_path):
        path = self._dag(tmp_path)

        result, runner, checker, _ = self._invoke(
            ["dag", "run", path, "--auto-region", "--dry-run"]
        )

        assert result.exit_code == 0, result.output
        assert "Execution order" in result.output
        checker.recommend_region_for_job.assert_not_called()
        runner.run.assert_not_called()

    def test_the_json_document_names_the_region_the_dag_ran_in(self, tmp_path):
        """With -o json the info lines are not printed, so the document carries the Region."""
        from cli.main import cli

        path = self._dag(tmp_path)
        manager = MagicMock()
        manager.load_manifests.return_value = [self._job(gpus=2)]
        manager.submit_job.return_value = {}
        manager.wait_for_job.return_value = MagicMock(status="succeeded")
        checker = MagicMock()
        checker.recommend_region_for_job.return_value = {"region": "eu-west-1", "reason": "idle"}
        with (
            patch("cli.dag.get_job_manager", return_value=manager),
            patch("cli.capacity.get_capacity_checker", return_value=checker),
        ):
            result = CliRunner().invoke(cli, ["-o", "json", "dag", "run", path, "--auto-region"])

        assert result.exit_code == 0, result.output
        document = json.loads(result.stdout)
        assert document["region"] == "eu-west-1"
        assert document["status"] == "succeeded"
        assert {call.kwargs["target_region"] for call in manager.submit_job.call_args_list} == {
            "eu-west-1"
        }
