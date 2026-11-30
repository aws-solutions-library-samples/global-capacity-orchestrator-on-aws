"""
Tests for cli/jobs.py — the JobManager surface. `cli/jobs.JobManager` —
`JobInfo` dataclass (`is_complete` derivation across running / succeeded /
failed / pending states, `duration_seconds` math with / without `start_time`
and `completion_time`), manifest loading from files and directories, submission
with namespace fallback and label injection, list / get / logs / delete (an
all-Regions list that cannot read a Region raises `JobsReadError` with the jobs
it did read), `wait_for_job`, and `_extract_image_refs` extraction from the
parsed Job spec.

Covers the JobInfo dataclass (is_complete derivation across
running/succeeded/failed/pending states and duration_seconds math
with/without start_time and completion_time) plus JobManager
initialization and the rest of the job CRUD surface. Targeted
extensions live in test_jobs_dag_extended.py.
"""

import os
import tempfile
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
import yaml


def _trainjob_404():
    """What call_api raises when the manifests endpoint finds no TrainJob."""
    from cli.aws_client import APIRequestError

    return APIRequestError(404, "Resource not found")


class TestJobInfo:
    """Tests for JobInfo dataclass."""

    def test_job_info_creation(self):
        """Test creating JobInfo."""
        from cli.jobs import JobInfo

        job = JobInfo(
            name="test-job",
            namespace="gco-jobs",
            region="us-east-1",
            status="running",
            active_pods=2,
        )

        assert job.name == "test-job"
        assert job.namespace == "gco-jobs"
        assert job.status == "running"
        assert job.is_complete is False

    def test_job_info_completed(self):
        """Test JobInfo for completed job."""
        from cli.jobs import JobInfo

        job = JobInfo(
            name="completed-job",
            namespace="gco-jobs",
            region="us-east-1",
            status="succeeded",
            start_time=datetime(2024, 1, 1, 10, 0, 0, tzinfo=UTC),
            completion_time=datetime(2024, 1, 1, 10, 30, 0, tzinfo=UTC),
            succeeded_pods=1,
        )

        assert job.is_complete is True
        assert job.duration_seconds == 1800  # 30 minutes

    def test_job_info_failed(self):
        """Test JobInfo for failed job."""
        from cli.jobs import JobInfo

        job = JobInfo(
            name="failed-job",
            namespace="gco-jobs",
            region="us-east-1",
            status="failed",
            failed_pods=1,
        )

        assert job.is_complete is True

    def test_job_info_duration_running(self):
        """Test duration calculation for running job."""
        from cli.jobs import JobInfo

        job = JobInfo(
            name="running-job",
            namespace="gco-jobs",
            region="us-east-1",
            status="running",
            start_time=datetime.now(UTC),
        )

        # Duration should be close to 0 for just-started job
        assert job.duration_seconds is not None
        assert job.duration_seconds >= 0

    def test_job_info_duration_no_start(self):
        """Test duration when no start time."""
        from cli.jobs import JobInfo

        job = JobInfo(
            name="pending-job",
            namespace="gco-jobs",
            region="us-east-1",
            status="pending",
        )

        assert job.duration_seconds is None


class TestJobManager:
    """Tests for JobManager class."""

    def test_job_manager_initialization(self):
        """Test JobManager initialization."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock(default_region="us-east-1")
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()
                manager = JobManager()
                assert manager.config is mock_config.return_value
                # The AWS client is built for the resolved config, not a fresh lookup.
                mock_aws.assert_called_once_with(mock_config.return_value)
                assert manager._aws_client is mock_aws.return_value


class TestJobManagerManifestLoading:
    """Tests for manifest loading functionality."""

    def test_load_manifests_single_file(self):
        """Test loading manifests from a single YAML file."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()
                manager = JobManager()

                with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
                    yaml.dump(
                        {
                            "apiVersion": "batch/v1",
                            "kind": "Job",
                            "metadata": {"name": "test-job"},
                        },
                        f,
                    )
                    f.flush()

                    manifests = manager.load_manifests(f.name)
                    assert len(manifests) == 1
                    assert manifests[0]["kind"] == "Job"

                    os.unlink(f.name)

    def test_load_manifests_multi_document(self):
        """Test loading multi-document YAML file."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()
                manager = JobManager()

                with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
                    f.write("apiVersion: v1\nkind: Namespace\nmetadata:\n  name: test\n")
                    f.write("---\n")
                    f.write("apiVersion: batch/v1\nkind: Job\nmetadata:\n  name: test-job\n")
                    f.flush()

                    manifests = manager.load_manifests(f.name)
                    assert len(manifests) == 2
                    assert manifests[0]["kind"] == "Namespace"
                    assert manifests[1]["kind"] == "Job"

                    os.unlink(f.name)

    def test_load_manifests_directory(self):
        """Test loading manifests from a directory."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()
                manager = JobManager()

                with tempfile.TemporaryDirectory() as tmpdir:
                    # Create two YAML files
                    with open(
                        os.path.join(tmpdir, "01-namespace.yaml"), "w", encoding="utf-8"
                    ) as f:
                        yaml.dump(
                            {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "test"}},
                            f,
                        )

                    with open(os.path.join(tmpdir, "02-job.yaml"), "w", encoding="utf-8") as f:
                        yaml.dump(
                            {
                                "apiVersion": "batch/v1",
                                "kind": "Job",
                                "metadata": {"name": "test-job"},
                            },
                            f,
                        )

                    manifests = manager.load_manifests(tmpdir)
                    assert len(manifests) == 2

    def test_load_manifests_file_not_found(self):
        """Test loading manifests from non-existent path."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()
                manager = JobManager()

                with pytest.raises(FileNotFoundError):
                    manager.load_manifests("/nonexistent/path")


class TestJobManagerOperations:
    """Tests for job operations."""

    def test_submit_job(self):
        """Test submitting a job."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock(default_namespace="gco-jobs")
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws_client = MagicMock()
                mock_aws_client.submit_manifests.return_value = {"status": "submitted"}
                mock_aws.return_value = mock_aws_client

                manager = JobManager()

                with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
                    yaml.dump(
                        {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "test-job"}},
                        f,
                    )
                    f.flush()

                    result = manager.submit_job(f.name)
                    assert result["status"] == "submitted"

                    os.unlink(f.name)

    def test_submit_job_with_namespace_override(self):
        """Test submitting a job with namespace override."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws_client = MagicMock()
                mock_aws_client.submit_manifests.return_value = {"status": "submitted"}
                mock_aws.return_value = mock_aws_client

                manager = JobManager()

                manifests = [
                    {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "test-job"}}
                ]
                manager.submit_job(manifests, namespace="custom-namespace")

                # Verify namespace was set
                call_args = mock_aws_client.submit_manifests.call_args
                submitted_manifests = call_args[1]["manifests"]
                assert submitted_manifests[0]["metadata"]["namespace"] == "custom-namespace"

    def test_submit_job_preserves_manifest_namespace(self):
        """A manifest that declares its own namespace must reach the API
        untouched even when the caller passes a ``namespace`` argument —
        the argument is a fallback for manifests that don't declare one,
        not an override. Regression for the silent-rewrite bug where the
        CLI's default_namespace was overriding ``metadata.namespace``."""
        from cli.jobs import JobManager

        with (
            patch("cli.jobs.get_config") as mock_config,
            patch("cli.jobs.get_aws_client") as mock_aws,
        ):
            mock_config.return_value = MagicMock()
            mock_aws_client = MagicMock()
            mock_aws_client.submit_manifests.return_value = {"status": "submitted"}
            mock_aws.return_value = mock_aws_client

            manager = JobManager()

            manifests = [
                {
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "metadata": {"name": "test-job", "namespace": "gco-inference"},
                }
            ]
            manager.submit_job(manifests, namespace="gco-jobs")

            submitted = mock_aws_client.submit_manifests.call_args[1]["manifests"]
            assert submitted[0]["metadata"]["namespace"] == "gco-inference"

    def test_submit_job_with_labels(self):
        """Test submitting a job with additional labels."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws_client = MagicMock()
                mock_aws_client.submit_manifests.return_value = {"status": "submitted"}
                mock_aws.return_value = mock_aws_client

                manager = JobManager()

                manifests = [
                    {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "test-job"}}
                ]
                manager.submit_job(manifests, labels={"team": "ml", "env": "prod"})

                call_args = mock_aws_client.submit_manifests.call_args
                submitted_manifests = call_args[1]["manifests"]
                assert submitted_manifests[0]["metadata"]["labels"]["team"] == "ml"
                assert submitted_manifests[0]["metadata"]["labels"]["env"] == "prod"

    def test_list_jobs(self):
        """Test listing jobs."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock(default_region="us-east-1")
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws_client = MagicMock()
                mock_aws_client.get_jobs.return_value = {
                    "jobs": [
                        {
                            "metadata": {"name": "job1", "namespace": "default"},
                            "status": {"active": 1},
                            "spec": {},
                        }
                    ]
                }
                mock_aws.return_value = mock_aws_client

                manager = JobManager()
                jobs = manager.list_jobs()

                assert len(jobs) == 1
                assert jobs[0].name == "job1"

    def test_get_job(self):
        """Test getting a specific job."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock(default_region="us-east-1")
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws_client = MagicMock()
                mock_aws_client.get_job_details.return_value = {
                    "metadata": {"name": "test-job", "namespace": "gco-jobs"},
                    "status": {"active": 1},
                    "spec": {},
                }
                mock_aws.return_value = mock_aws_client

                manager = JobManager()
                job = manager.get_job("test-job", "gco-jobs")

                assert job is not None
                assert job.name == "test-job"

    def test_get_job_not_found(self):
        """Test getting a job the API confirms does not exist (HTTP 404)."""
        import requests

        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock(default_region="us-east-1")
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws_client = MagicMock()
                mock_aws_client.get_job_details.side_effect = requests.exceptions.HTTPError(
                    response=MagicMock(status_code=404)
                )
                mock_aws_client.call_api.side_effect = _trainjob_404()
                mock_aws.return_value = mock_aws_client

                manager = JobManager()
                job = manager.get_job("nonexistent-job", "gco-jobs")

                assert job is None

    def test_get_job_transport_failure_propagates(self):
        """A failure to reach the API must not be reported as "not found".

        Regression test for issue #258: with the regional API bridge not
        deployed, get_job_details raises RuntimeError; get_job used to
        swallow it and return None, which the CLI rendered as
        "Job <name> not found" even though the job was running.
        """
        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock(default_region="us-east-1")
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws_client = MagicMock()
                mock_aws_client.get_job_details.side_effect = RuntimeError(
                    "Regional API endpoint is not deployed in us-east-1; "
                    "exact region routing requires the regional API bridge"
                )
                mock_aws.return_value = mock_aws_client

                manager = JobManager()
                with pytest.raises(RuntimeError, match="Regional API endpoint is not deployed"):
                    manager.get_job("gpu-test-job", "gco-jobs")
                # The TrainJob fallback must not run for transport failures.
                mock_aws_client.call_api.assert_not_called()

    def test_get_job_logs(self):
        """Test getting job logs."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock(default_region="us-east-1")
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws_client = MagicMock()
                mock_aws_client.get_job_logs.return_value = "Log line 1\nLog line 2"
                mock_aws.return_value = mock_aws_client

                manager = JobManager()
                logs = manager.get_job_logs("test-job", "gco-jobs")

                assert "Log line 1" in logs

    def test_get_job_logs_follow_not_implemented(self):
        """Test that log following raises NotImplementedError."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                manager = JobManager()

                with pytest.raises(NotImplementedError):
                    manager.get_job_logs("test-job", "gco-jobs", follow=True)

    def test_delete_job(self):
        """Test deleting a job."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock(default_region="us-east-1")
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws_client = MagicMock()
                mock_aws_client.delete_job.return_value = {"status": "deleted"}
                mock_aws.return_value = mock_aws_client

                manager = JobManager()
                result = manager.delete_job(
                    "test-job",
                    "gco-jobs",
                    expected_uid="uid-123",
                )

                assert result["status"] == "deleted"
                mock_aws_client.delete_job.assert_called_once_with(
                    job_name="test-job",
                    namespace="gco-jobs",
                    region="us-east-1",
                    expected_uid="uid-123",
                )


class TestJobManagerWait:
    """Tests for job waiting functionality."""

    def test_wait_for_job_completes(self):
        """Test waiting for a job that completes."""
        from cli.jobs import JobInfo, JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock(default_region="us-east-1")
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                manager = JobManager()

                # Mock get_job to return completed job
                with patch.object(manager, "get_job") as mock_get:
                    mock_get.return_value = JobInfo(
                        name="test-job",
                        namespace="gco-jobs",
                        region="us-east-1",
                        status="succeeded",
                    )

                    result = manager.wait_for_job("test-job", "gco-jobs", timeout_seconds=10)
                    assert result.status == "succeeded"

    def test_wait_for_job_not_found(self):
        """Test waiting for a job that doesn't exist."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock(default_region="us-east-1")
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                manager = JobManager()

                with patch.object(manager, "get_job") as mock_get:
                    mock_get.return_value = None

                    with pytest.raises(ValueError, match="not found"):
                        manager.wait_for_job("nonexistent-job", "gco-jobs", timeout_seconds=1)


class TestGetJobManager:
    """Tests for get_job_manager factory function."""

    def test_get_job_manager(self):
        """Test factory function returns JobManager."""
        from cli.jobs import JobManager, get_job_manager

        with patch("cli.jobs.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            with patch("cli.jobs.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()
                manager = get_job_manager()
                assert isinstance(manager, JobManager)

    def test_get_job_manager_with_config(self):
        """Test factory function with custom config."""
        from cli.jobs import JobManager, get_job_manager

        with patch("cli.jobs.get_aws_client") as mock_aws:
            mock_aws.return_value = MagicMock()
            custom_config = MagicMock()
            manager = get_job_manager(custom_config)
            assert isinstance(manager, JobManager)
            assert manager.config == custom_config


class TestJobManagerListJobs:
    """Tests for JobManager.list_jobs method."""

    def test_list_jobs_default_region(self):
        """Test list_jobs with default region."""
        from unittest.mock import MagicMock

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_jobs.return_value = {"jobs": []}

        result = manager.list_jobs()
        assert result == []
        manager._aws_client.get_jobs.assert_called_once()

    def test_list_jobs_specific_region(self):
        """Test list_jobs with specific region."""
        from unittest.mock import MagicMock

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_jobs.return_value = {"jobs": []}

        result = manager.list_jobs(region="eu-west-1")
        assert result == []
        manager._aws_client.get_jobs.assert_called_with(
            region="eu-west-1", namespace=None, status=None, limit=1000, offset=0
        )

    def test_list_jobs_all_regions(self):
        """Test list_jobs with all_regions=True."""
        from unittest.mock import MagicMock

        from cli.aws_client import RegionalStack
        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.discover_regional_stacks.return_value = {
            "us-east-1": RegionalStack(
                region="us-east-1",
                stack_name="test",
                cluster_name="test",
                status="CREATE_COMPLETE",
            ),
        }
        manager._aws_client.get_jobs.return_value = {"jobs": []}

        result = manager.list_jobs(all_regions=True)
        assert result == []


class TestJobManagerGetJob:
    """Tests for JobManager.get_job method."""

    def test_get_job_found(self):
        """Test get_job when job is found."""
        from unittest.mock import MagicMock

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_job_details.return_value = {
            "metadata": {
                "name": "test-job",
                "namespace": "default",
                "creationTimestamp": "2024-01-01T00:00:00Z",
            },
            "spec": {"parallelism": 1, "completions": 1},
            "status": {"active": 1, "succeeded": 0, "failed": 0},
        }

        result = manager.get_job("test-job", "default", "us-east-1")
        assert result is not None
        assert result.name == "test-job"
        assert result.namespace == "default"

    def test_get_job_not_found(self):
        """Test get_job when the API confirms the job does not exist."""
        from unittest.mock import MagicMock

        import requests

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_job_details.side_effect = requests.exceptions.HTTPError(
            response=MagicMock(status_code=404)
        )
        manager._aws_client.call_api.side_effect = _trainjob_404()

        result = manager.get_job("nonexistent", "default", "us-east-1")
        assert result is None


class TestJobManagerGetJobLogs:
    """Tests for JobManager.get_job_logs method."""

    def test_get_job_logs_success(self):
        """Test get_job_logs returns logs."""
        from unittest.mock import MagicMock

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_job_logs.return_value = "Log line 1\nLog line 2"

        result = manager.get_job_logs("test-job", "default", "us-east-1")
        assert "Log line 1" in result

    def test_get_job_logs_follow_not_implemented(self):
        """Test get_job_logs raises error for follow=True."""
        from cli.jobs import JobManager

        manager = JobManager()

        with pytest.raises(NotImplementedError, match="Log streaming not yet implemented"):
            manager.get_job_logs("test-job", "default", follow=True)


class TestJobManagerDeleteJob:
    """Tests for JobManager.delete_job method."""

    def test_delete_job_success(self):
        """Test delete_job returns result."""
        from unittest.mock import MagicMock

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.delete_job.return_value = {"success": True}

        result = manager.delete_job("test-job", "default", "us-east-1")
        assert result["success"] is True


class TestJobManagerSubmitJob:
    """Tests for JobManager.submit_job method."""

    def test_submit_job_with_manifests_list(self):
        """Test submit_job with manifest list."""
        from unittest.mock import MagicMock

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.submit_manifests.return_value = {"success": True}

        manifests = [
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": "test-job"},
                "spec": {},
            }
        ]

        manager.submit_job(manifests, namespace="default")
        assert manager._aws_client.submit_manifests.called

    def test_submit_job_with_namespace_override(self):
        """Test submit_job applies namespace override."""
        from unittest.mock import MagicMock

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.submit_manifests.return_value = {"success": True}

        manifests = [
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": "test-job"},
                "spec": {},
            }
        ]

        manager.submit_job(manifests, namespace="custom-ns")

        # Check that namespace was applied
        call_args = manager._aws_client.submit_manifests.call_args
        submitted_manifests = call_args.kwargs.get("manifests") or call_args[1].get("manifests")
        assert submitted_manifests[0]["metadata"]["namespace"] == "custom-ns"

    def test_submit_job_with_labels(self):
        """Test submit_job applies additional labels."""
        from unittest.mock import MagicMock

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.submit_manifests.return_value = {"success": True}

        manifests = [
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": "test-job"},
                "spec": {},
            }
        ]

        manager.submit_job(manifests, labels={"team": "platform"})

        call_args = manager._aws_client.submit_manifests.call_args
        submitted_manifests = call_args.kwargs.get("manifests") or call_args[1].get("manifests")
        assert submitted_manifests[0]["metadata"]["labels"]["team"] == "platform"


class TestJobManagerWaitForJob:
    """Tests for JobManager.wait_for_job method."""

    def test_wait_for_job_already_complete(self):
        """Test wait_for_job when job is already complete."""
        from unittest.mock import MagicMock

        from cli.jobs import JobInfo, JobManager

        manager = JobManager()
        mock_job = JobInfo(
            name="test-job",
            namespace="default",
            region="us-east-1",
            status="succeeded",
        )
        manager.get_job = MagicMock(return_value=mock_job)

        result = manager.wait_for_job("test-job", "default", "us-east-1")
        assert result.status == "succeeded"

    def test_wait_for_job_not_found(self):
        """Test wait_for_job raises error when job not found."""
        from unittest.mock import MagicMock

        from cli.jobs import JobManager

        manager = JobManager()
        manager.get_job = MagicMock(return_value=None)

        with pytest.raises(ValueError, match="Job test-job not found"):
            manager.wait_for_job("test-job", "default", "us-east-1", timeout_seconds=1)


class TestJobInfoProperties:
    """Tests for JobInfo properties."""

    def test_job_info_is_complete_succeeded(self):
        """Test is_complete for succeeded job."""
        from cli.jobs import JobInfo

        job = JobInfo(
            name="test-job",
            namespace="default",
            region="us-east-1",
            status="succeeded",
        )
        assert job.is_complete is True

    def test_job_info_is_complete_failed(self):
        """Test is_complete for failed job."""
        from cli.jobs import JobInfo

        job = JobInfo(
            name="test-job",
            namespace="default",
            region="us-east-1",
            status="failed",
        )
        assert job.is_complete is True

    def test_job_info_is_complete_running(self):
        """Test is_complete for running job."""
        from cli.jobs import JobInfo

        job = JobInfo(
            name="test-job",
            namespace="default",
            region="us-east-1",
            status="running",
        )
        assert job.is_complete is False

    def test_job_info_duration_completed(self):
        """Test duration_seconds for completed job."""
        from datetime import datetime

        from cli.jobs import JobInfo

        start = datetime(2024, 1, 1, 0, 0, 0, tzinfo=UTC)
        end = datetime(2024, 1, 1, 0, 5, 0, tzinfo=UTC)  # 5 minutes later

        job = JobInfo(
            name="test-job",
            namespace="default",
            region="us-east-1",
            status="succeeded",
            start_time=start,
            completion_time=end,
        )
        assert job.duration_seconds == 300  # 5 minutes

    def test_job_info_duration_no_start(self):
        """Test duration_seconds when no start time."""
        from cli.jobs import JobInfo

        job = JobInfo(
            name="test-job",
            namespace="default",
            region="us-east-1",
            status="pending",
        )
        assert job.duration_seconds is None


class TestJobManagerSubmitJobDirect:
    """Tests for JobManager.submit_job_direct method."""

    def _make_manager(self):
        """Create a JobManager with mocked AWS client."""
        from cli.aws_client import RegionalStack
        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_regional_stack.return_value = RegionalStack(
            region="us-east-1",
            stack_name="gco-us-east-1",
            cluster_name="gco-us-east-1",
            status="CREATE_COMPLETE",
        )
        return manager

    @patch("cli.kubectl_helpers.update_kubeconfig")
    def test_submit_job_direct_success(self, mock_kubeconfig):
        """Test submit_job_direct with no existing job (new submission)."""
        manager = self._make_manager()
        manifests = [
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": "test-job"},
                "spec": {},
            }
        ]

        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = [
                # _get_kubectl_job_status: job doesn't exist
                MagicMock(returncode=1, stdout="", stderr="not found"),
                # kubectl apply
                MagicMock(returncode=0, stdout="job/test-job created", stderr=""),
            ]

            result = manager.submit_job_direct(manifests, region="us-east-1")

            assert result["status"] == "success"
            assert result["method"] == "kubectl"
            assert result["region"] == "us-east-1"
            assert result["namespace"] == "gco-jobs"
            assert manifests[0]["metadata"]["namespace"] == "gco-jobs"
            assert "warnings" not in result

    def test_submit_job_direct_no_stack(self):
        """Test submit_job_direct when no stack found."""
        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_regional_stack.return_value = None

        manifests = [{"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "test-job"}}]

        with pytest.raises(ValueError, match="No GCO stack found"):
            manager.submit_job_direct(manifests, region="us-east-1")

    @patch("cli.kubectl_helpers.update_kubeconfig")
    def test_submit_job_direct_kubeconfig_failure(self, mock_kubeconfig):
        """Test submit_job_direct when kubeconfig update fails."""
        manager = self._make_manager()
        mock_kubeconfig.side_effect = RuntimeError("Failed to update kubeconfig")

        manifests = [{"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "test-job"}}]

        with pytest.raises(RuntimeError, match="Failed to update kubeconfig"):
            manager.submit_job_direct(manifests, region="us-east-1")

    @patch("cli.kubectl_helpers.update_kubeconfig")
    def test_submit_job_direct_kubectl_failure(self, mock_kubeconfig):
        """Test submit_job_direct when kubectl apply fails."""
        manager = self._make_manager()
        manifests = [{"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "test-job"}}]

        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = [
                # _get_kubectl_job_status: job doesn't exist
                MagicMock(returncode=1, stdout="", stderr="not found"),
                # kubectl apply fails
                MagicMock(returncode=1, stdout="", stderr="error: resource not found"),
            ]

            with pytest.raises(RuntimeError, match="kubectl apply failed"):
                manager.submit_job_direct(manifests, region="us-east-1")

    @patch("cli.kubectl_helpers.update_kubeconfig")
    def test_submit_job_direct_with_dry_run(self, mock_kubeconfig):
        """Test submit_job_direct with dry_run=True skips duplicate check."""
        manager = self._make_manager()
        manifests = [{"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "test-job"}}]

        with patch("subprocess.run") as mock_run:
            # dry_run skips the _get_kubectl_job_status call entirely
            mock_run.return_value = MagicMock(
                returncode=0, stdout="job/test-job created (dry run)", stderr=""
            )

            result = manager.submit_job_direct(
                manifests, region="us-east-1", namespace="default", dry_run=True
            )

            assert result["dry_run"] is True
            # Only one subprocess call (kubectl apply), no status check
            assert mock_run.call_count == 1
            kubectl_call = mock_run.call_args_list[0]
            assert "--dry-run=client" in kubectl_call[0][0]

    @patch("cli.kubectl_helpers.update_kubeconfig")
    def test_submit_job_direct_with_labels(self, mock_kubeconfig):
        """Test submit_job_direct applies labels."""
        manager = self._make_manager()
        manifests = [{"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "test-job"}}]

        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = [
                MagicMock(returncode=1, stdout="", stderr="not found"),
                MagicMock(returncode=0, stdout="job/test-job created", stderr=""),
            ]

            result = manager.submit_job_direct(manifests, region="us-east-1", labels={"team": "ml"})

            assert result["status"] == "success"

    @patch("cli.kubectl_helpers.update_kubeconfig")
    def test_submit_job_direct_from_file(self, mock_kubeconfig):
        """Test submit_job_direct loading from file path."""
        import tempfile

        import yaml

        from cli.aws_client import RegionalStack
        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_regional_stack.return_value = RegionalStack(
            region="us-east-1",
            stack_name="gco-us-east-1",
            cluster_name="gco-us-east-1",
            status="CREATE_COMPLETE",
        )

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(
                {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "test-job"}}, f
            )
            f.flush()

            with patch("subprocess.run") as mock_run:
                mock_run.side_effect = [
                    MagicMock(returncode=1, stdout="", stderr="not found"),
                    MagicMock(returncode=0, stdout="job/test-job created", stderr=""),
                ]

                result = manager.submit_job_direct(f.name, region="us-east-1")

                assert result["status"] == "success"

            import os

            os.unlink(f.name)

    @patch("cli.kubectl_helpers.update_kubeconfig")
    def test_submit_job_direct_replaces_completed_job(self, mock_kubeconfig):
        """Test that a completed job is deleted and replaced."""
        import json

        manager = self._make_manager()
        manifests = [
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": "test-job", "namespace": "default"},
                "spec": {},
            }
        ]

        completed_job_json = json.dumps(
            {
                "status": {
                    "conditions": [{"type": "Complete", "status": "True"}],
                }
            }
        )

        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = [
                # _get_kubectl_job_status: job exists and is complete
                MagicMock(returncode=0, stdout=completed_job_json, stderr=""),
                # kubectl delete job
                MagicMock(returncode=0, stdout="job deleted", stderr=""),
                # kubectl apply
                MagicMock(returncode=0, stdout="job/test-job created", stderr=""),
            ]

            result = manager.submit_job_direct(manifests, region="us-east-1")

            assert result["status"] == "success"
            assert result["job_name"] == "test-job"
            assert "warnings" not in result
            # Verify delete was called
            delete_call = mock_run.call_args_list[1]
            assert "delete" in delete_call[0][0]
            assert "test-job" in delete_call[0][0]

    @patch("cli.kubectl_helpers.update_kubeconfig")
    def test_submit_job_direct_replaces_failed_job(self, mock_kubeconfig):
        """Test that a failed job is deleted and replaced."""
        import json

        manager = self._make_manager()
        manifests = [
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": "test-job", "namespace": "default"},
                "spec": {},
            }
        ]

        failed_job_json = json.dumps(
            {
                "status": {
                    "conditions": [{"type": "Failed", "status": "True"}],
                }
            }
        )

        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = [
                MagicMock(returncode=0, stdout=failed_job_json, stderr=""),
                MagicMock(returncode=0, stdout="job deleted", stderr=""),
                MagicMock(returncode=0, stdout="job/test-job created", stderr=""),
            ]

            result = manager.submit_job_direct(manifests, region="us-east-1")

            assert result["status"] == "success"
            assert "warnings" not in result

    @patch("cli.kubectl_helpers.update_kubeconfig")
    def test_submit_job_direct_renames_active_job(self, mock_kubeconfig):
        """Test that an active job triggers auto-rename with warning."""
        import json

        manager = self._make_manager()
        manifests = [
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": "test-job", "namespace": "default"},
                "spec": {},
            }
        ]

        active_job_json = json.dumps(
            {
                "status": {
                    "conditions": [],
                }
            }
        )

        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = [
                # _get_kubectl_job_status: job exists and is active
                MagicMock(returncode=0, stdout=active_job_json, stderr=""),
                # kubectl apply (no delete — job is active)
                MagicMock(returncode=0, stdout="job/test-job-abc12 created", stderr=""),
            ]

            result = manager.submit_job_direct(manifests, region="us-east-1")

            assert result["status"] == "success"
            # Job name should have been renamed with a suffix
            assert result["job_name"] != "test-job"
            assert result["job_name"].startswith("test-job-")
            assert len(result["job_name"]) == len("test-job-") + 5
            # Warnings should be present
            assert "warnings" in result
            assert len(result["warnings"]) == 1
            assert "still running" in result["warnings"][0]
            assert "test-job" in result["warnings"][0]

    def test_every_kubectl_call_targets_the_context_update_kubeconfig_returned(self):
        """With a tunnel-pinned entry the current context can name another
        cluster, so the status read, the delete and the apply all carry the
        cluster's own context."""
        import json

        manager = self._make_manager()
        manifests = [{"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "test-job"}}]
        context = "arn:aws:eks:us-east-1:123456789012:cluster/gco-us-east-1"
        complete = json.dumps({"status": {"conditions": [{"type": "Complete", "status": "True"}]}})
        with (
            patch("cli.kubectl_helpers.update_kubeconfig", return_value=context) as update,
            patch("subprocess.run") as mock_run,
        ):
            mock_run.side_effect = [
                MagicMock(returncode=0, stdout=complete, stderr=""),
                MagicMock(returncode=0, stdout="", stderr=""),
                MagicMock(returncode=0, stdout="job/test-job created", stderr=""),
            ]
            manager.submit_job_direct(manifests, region="us-east-1")

        update.assert_called_once_with("gco-us-east-1", "us-east-1")
        commands = [call.args[0] for call in mock_run.call_args_list]
        assert [command[:3] for command in commands] == [
            ["kubectl", f"--context={context}", "get"],
            ["kubectl", f"--context={context}", "delete"],
            ["kubectl", f"--context={context}", "apply"],
        ]


class TestGetKubectlJobStatus:
    """Tests for JobManager._get_kubectl_job_status helper."""

    def test_returns_none_when_job_not_found(self):
        """Job doesn't exist — returncode != 0."""
        from cli.jobs import JobManager

        manager = JobManager()

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="not found")
            assert manager._get_kubectl_job_status("no-job", "default") is None

    def test_returns_complete(self):
        """Job has Complete condition."""
        import json

        from cli.jobs import JobManager

        manager = JobManager()
        job_json = json.dumps({"status": {"conditions": [{"type": "Complete", "status": "True"}]}})

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=job_json, stderr="")
            assert manager._get_kubectl_job_status("my-job", "default") == "complete"

    def test_returns_failed(self):
        """Job has Failed condition."""
        import json

        from cli.jobs import JobManager

        manager = JobManager()
        job_json = json.dumps({"status": {"conditions": [{"type": "Failed", "status": "True"}]}})

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=job_json, stderr="")
            assert manager._get_kubectl_job_status("my-job", "default") == "failed"

    def test_returns_active_no_conditions(self):
        """Job exists but has no terminal conditions."""
        import json

        from cli.jobs import JobManager

        manager = JobManager()
        job_json = json.dumps({"status": {"conditions": []}})

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=job_json, stderr="")
            assert manager._get_kubectl_job_status("my-job", "default") == "active"

    def test_returns_active_with_non_terminal_condition(self):
        """Job has conditions but none are Complete or Failed."""
        import json

        from cli.jobs import JobManager

        manager = JobManager()
        job_json = json.dumps({"status": {"conditions": [{"type": "Suspended", "status": "True"}]}})

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=job_json, stderr="")
            assert manager._get_kubectl_job_status("my-job", "default") == "active"

    def test_returns_none_on_invalid_json(self):
        """kubectl returns success but stdout is not valid JSON."""
        from cli.jobs import JobManager

        manager = JobManager()

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="not-json-at-all", stderr="")
            assert manager._get_kubectl_job_status("my-job", "default") is None


class TestJobManagerParseJobInfo:
    """Tests for JobManager._parse_job_info method."""

    def test_parse_job_info_running(self):
        """Test parsing running job info."""
        from cli.jobs import JobManager

        manager = JobManager()

        job_data = {
            "metadata": {
                "name": "test-job",
                "namespace": "default",
                "creationTimestamp": "2024-01-01T00:00:00Z",
                "labels": {"app": "test"},
            },
            "spec": {"parallelism": 2, "completions": 4},
            "status": {
                "active": 2,
                "succeeded": 0,
                "failed": 0,
                "startTime": "2024-01-01T00:00:01Z",
            },
        }

        result = manager._parse_job_info(job_data, "us-east-1")

        assert result.name == "test-job"
        assert result.namespace == "default"
        assert result.status == "running"
        assert result.active_pods == 2
        assert result.parallelism == 2
        assert result.completions == 4

    def test_parse_job_info_succeeded(self):
        """Test parsing succeeded job info."""
        from cli.jobs import JobManager

        manager = JobManager()

        job_data = {
            "metadata": {
                "name": "test-job",
                "namespace": "default",
                "creationTimestamp": "2024-01-01T00:00:00Z",
            },
            "spec": {"parallelism": 1, "completions": 1},
            "status": {
                "active": 0,
                "succeeded": 1,
                "failed": 0,
                "startTime": "2024-01-01T00:00:01Z",
                "completionTime": "2024-01-01T00:05:00Z",
                "conditions": [{"type": "Complete", "status": "True"}],
            },
        }

        result = manager._parse_job_info(job_data, "us-east-1")

        assert result.status == "succeeded"
        assert result.succeeded_pods == 1

    def test_parse_job_info_failed(self):
        """Test parsing failed job info."""
        from cli.jobs import JobManager

        manager = JobManager()

        job_data = {
            "metadata": {
                "name": "test-job",
                "namespace": "default",
                "creationTimestamp": "2024-01-01T00:00:00Z",
            },
            "spec": {},
            "status": {
                "active": 0,
                "succeeded": 0,
                "failed": 1,
                "conditions": [{"type": "Failed", "status": "True"}],
            },
        }

        result = manager._parse_job_info(job_data, "us-east-1")

        assert result.status == "failed"
        assert result.failed_pods == 1

    def test_parse_job_info_extracts_image_refs(self):
        """The pod template's containers + initContainers carry the
        image URIs that the orphan-image cross-reference depends on."""
        from cli.jobs import JobManager

        manager = JobManager()

        job_data = {
            "metadata": {
                "name": "with-images",
                "namespace": "gco-jobs",
                "creationTimestamp": "2024-01-01T00:00:00Z",
            },
            "spec": {
                "parallelism": 1,
                "completions": 1,
                "template": {
                    "spec": {
                        "containers": [
                            {"name": "trainer", "image": "registry/train:v1"},
                            {"name": "sidecar", "image": "registry/aux:v2"},
                        ],
                        "initContainers": [
                            {"name": "data-prep", "image": "registry/init:v3"},
                        ],
                    },
                },
            },
            "status": {"active": 1},
        }

        result = manager._parse_job_info(job_data, "us-east-1")

        # Sorted, deduplicated.
        assert result.image_refs == [
            "registry/aux:v2",
            "registry/init:v3",
            "registry/train:v1",
        ]

    def test_parse_job_info_image_refs_empty_when_template_missing(self):
        """A historical Job manifest without a template (or recorded
        without one in DynamoDB) still parses cleanly with an empty
        ``image_refs`` rather than raising."""
        from cli.jobs import JobManager

        manager = JobManager()

        job_data = {
            "metadata": {
                "name": "no-template",
                "namespace": "default",
                "creationTimestamp": "2024-01-01T00:00:00Z",
            },
            "spec": {"parallelism": 1, "completions": 1},
            "status": {"active": 1},
        }

        result = manager._parse_job_info(job_data, "us-east-1")
        assert result.image_refs == []

    def test_parse_job_info_image_refs_dedupes_repeated_refs(self):
        """Multi-container jobs that share an image (common for sidecar
        patterns) collapse to a single entry."""
        from cli.jobs import JobManager

        manager = JobManager()

        job_data = {
            "metadata": {"name": "shared", "creationTimestamp": "2024-01-01T00:00:00Z"},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {"name": "a", "image": "shared/img:v1"},
                            {"name": "b", "image": "shared/img:v1"},
                        ],
                        "initContainers": [
                            {"name": "init", "image": "shared/img:v1"},
                        ],
                    },
                },
            },
            "status": {"active": 1},
        }

        result = manager._parse_job_info(job_data, "us-east-1")
        assert result.image_refs == ["shared/img:v1"]

    def test_parse_job_info_image_refs_skips_invalid_entries(self):
        """Entries without an ``image`` key, with empty image, or with
        non-string image values are filtered rather than poisoning the
        ref set."""
        from cli.jobs import JobManager

        manager = JobManager()

        job_data = {
            "metadata": {"name": "messy", "creationTimestamp": "2024-01-01T00:00:00Z"},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {"name": "real", "image": "good/img:v1"},
                            {"name": "no-image"},
                            {"name": "empty-image", "image": ""},
                            {"name": "non-string", "image": 42},
                            "not-even-a-dict",
                        ],
                    },
                },
            },
            "status": {"active": 1},
        }

        result = manager._parse_job_info(job_data, "us-east-1")
        assert result.image_refs == ["good/img:v1"]


class TestJobManagerQueryJobsInRegion:
    """Tests for JobManager._query_jobs_in_region method."""

    def test_query_jobs_in_region_success(self):
        """Test querying jobs in a region."""
        from unittest.mock import MagicMock

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_jobs.return_value = {
            "jobs": [
                {
                    "metadata": {"name": "job1", "namespace": "default"},
                    "spec": {},
                    "status": {"active": 1},
                }
            ]
        }

        result = manager._query_jobs_in_region("us-east-1", None, None)

        assert len(result) == 1
        assert result[0].name == "job1"

    def test_query_jobs_in_region_error_propagates(self):
        """A failed regional read raises instead of reading as "no jobs"."""
        from unittest.mock import MagicMock

        import pytest

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_jobs.side_effect = RuntimeError("403 Forbidden")

        with pytest.raises(RuntimeError, match="403 Forbidden"):
            manager._query_jobs_in_region("us-east-1", None, None)
        with pytest.raises(RuntimeError, match="403 Forbidden"):
            manager.list_jobs(region="us-east-1")

    def test_list_jobs_all_regions_reports_a_failed_region(self):
        """The fan-out reads every region, then names the one that failed.

        It used to log the failure and return the other regions' jobs, so a
        caller could not tell a region it never read from one with no jobs.
        """
        from unittest.mock import MagicMock

        from cli.jobs import JobManager, JobsReadError

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.discover_regional_stacks.return_value = {
            "us-east-1": object(),
            "us-west-2": object(),
        }

        def get_jobs(region=None, namespace=None, status=None, limit=None, offset=0):
            if region == "us-east-1":
                raise RuntimeError("403 Forbidden")
            return {"jobs": [{"metadata": {"name": "j", "namespace": "gco-jobs"}, "status": {}}]}

        manager._aws_client.get_jobs.side_effect = get_jobs

        with pytest.raises(JobsReadError, match=r"^us-east-1: 403 Forbidden$") as excinfo:
            manager.list_jobs(all_regions=True)

        assert [(job.name, job.region) for job in excinfo.value.jobs] == [("j", "us-west-2")]
        assert excinfo.value.errors == [{"region": "us-east-1", "error": "403 Forbidden"}]

    def test_query_jobs_in_region_envelope_without_jobs_key(self):
        """An envelope that carries no ``jobs`` key (an empty page) yields no jobs."""
        from unittest.mock import MagicMock

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_jobs.return_value = {"total": 0, "count": 0}

        result = manager._query_jobs_in_region("us-east-1", None, None)

        assert result == []


# =============================================================================
# Additional coverage tests for cli/jobs.py
# =============================================================================


class TestJobManagerSubmitDirectExtended:
    """Extended tests for direct job submission."""

    def test_submit_job_direct_no_stack(self):
        """Test submit_job_direct raises error when no stack found."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_aws_client") as mock_get_client:
            mock_client = MagicMock()
            mock_get_client.return_value = mock_client
            mock_client.get_regional_stack.return_value = None

            manager = JobManager()

            with pytest.raises(ValueError, match="No GCO stack found"):
                manager.submit_job_direct(
                    manifests=[{"kind": "Job", "metadata": {"name": "test"}}],
                    region="us-east-1",
                )

    def test_load_manifests_directory(self, tmp_path):
        """Test loading manifests from directory."""
        from cli.jobs import JobManager

        (tmp_path / "job1.yaml").write_text("kind: Job\nmetadata:\n  name: job1")
        (tmp_path / "job2.yml").write_text("kind: Job\nmetadata:\n  name: job2")

        with patch("cli.jobs.get_aws_client"):
            manager = JobManager()
            manifests = manager.load_manifests(str(tmp_path))

            assert len(manifests) == 2

    def test_load_manifests_file_not_found(self):
        """Test load_manifests raises error for non-existent path."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_aws_client"):
            manager = JobManager()

            with pytest.raises(FileNotFoundError):
                manager.load_manifests("/nonexistent/path")


class TestJobManagerSQSExtended:
    """Extended tests for SQS job submission."""

    def test_submit_job_sqs_no_stack(self):
        """Test submit_job_sqs raises error when no stack found."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_aws_client") as mock_get_client:
            mock_client = MagicMock()
            mock_get_client.return_value = mock_client
            mock_client.get_regional_stack.return_value = None

            manager = JobManager()

            with pytest.raises(ValueError, match="No GCO stack found"):
                manager.submit_job_sqs(
                    manifests=[{"kind": "Job", "metadata": {"name": "test"}}],
                    region="us-east-1",
                )

    def test_get_queue_status_no_stack(self):
        """Test get_queue_status raises error when no stack found."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_aws_client") as mock_get_client:
            mock_client = MagicMock()
            mock_get_client.return_value = mock_client
            mock_client.get_regional_stack.return_value = None

            manager = JobManager()

            with pytest.raises(ValueError, match="No GCO stack found"):
                manager.get_queue_status("us-east-1")


class TestJobManagerWaitExtended:
    """Extended tests for job wait functionality."""

    def test_wait_for_job_not_found(self):
        """Test wait_for_job raises error when the job is confirmed absent."""
        import requests

        from cli.jobs import JobManager

        with patch("cli.jobs.get_aws_client") as mock_get_client:
            mock_client = MagicMock()
            mock_get_client.return_value = mock_client
            mock_client.get_job_details.side_effect = requests.exceptions.HTTPError(
                response=MagicMock(status_code=404)
            )
            mock_client.call_api.side_effect = _trainjob_404()

            manager = JobManager()

            with pytest.raises(ValueError, match="not found"):
                manager.wait_for_job("nonexistent-job", "default", timeout_seconds=1)

    def test_wait_for_job_transport_failure_is_not_reported_as_not_found(self):
        """Issue #258: an unreachable bridge aborts the wait with the real reason."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_aws_client") as mock_get_client:
            mock_client = MagicMock()
            mock_get_client.return_value = mock_client
            mock_client.get_job_details.side_effect = RuntimeError(
                "Regional API endpoint is not deployed in us-east-1; "
                "exact region routing requires the regional API bridge"
            )

            manager = JobManager()

            with pytest.raises(RuntimeError, match="Regional API endpoint is not deployed"):
                manager.wait_for_job("gpu-test-job", "default", timeout_seconds=1)


class TestJobManagerLogsExtended:
    """Extended tests for job logs functionality."""

    def test_get_job_logs_follow_not_implemented(self):
        """Test get_job_logs raises NotImplementedError for follow mode."""
        from cli.jobs import JobManager

        with patch("cli.jobs.get_aws_client"):
            manager = JobManager()

            with pytest.raises(NotImplementedError, match="streaming"):
                manager.get_job_logs("test-job", "default", follow=True)


# =============================================================================
# Additional coverage tests for uncovered lines in cli/jobs.py
# =============================================================================


class TestJobManagerSubmitJobWithMetadataCreation:
    """Tests for submit_job when metadata needs to be created."""

    def test_submit_job_creates_metadata_for_namespace(self):
        """Test submit_job creates metadata dict when missing for namespace override."""
        from unittest.mock import MagicMock

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.submit_manifests.return_value = {"status": "submitted"}

        # Manifest without metadata
        manifests = [{"apiVersion": "batch/v1", "kind": "Job"}]

        manager.submit_job(manifests, namespace="custom-ns")

        call_args = manager._aws_client.submit_manifests.call_args
        submitted = call_args.kwargs.get("manifests") or call_args[1].get("manifests")
        assert submitted[0]["metadata"]["namespace"] == "custom-ns"

    def test_submit_job_creates_metadata_for_labels(self):
        """Test submit_job creates metadata dict when missing for labels."""
        from unittest.mock import MagicMock

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.submit_manifests.return_value = {"status": "submitted"}

        # Manifest without metadata
        manifests = [{"apiVersion": "batch/v1", "kind": "Job"}]

        manager.submit_job(manifests, labels={"team": "ml"})

        call_args = manager._aws_client.submit_manifests.call_args
        submitted = call_args.kwargs.get("manifests") or call_args[1].get("manifests")
        assert submitted[0]["metadata"]["labels"]["team"] == "ml"

    def test_submit_job_creates_labels_dict_when_missing(self):
        """Test submit_job creates labels dict when metadata exists but labels don't."""
        from unittest.mock import MagicMock

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.submit_manifests.return_value = {"status": "submitted"}

        # Manifest with metadata but no labels
        manifests = [{"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "test"}}]

        manager.submit_job(manifests, labels={"team": "ml"})

        call_args = manager._aws_client.submit_manifests.call_args
        submitted = call_args.kwargs.get("manifests") or call_args[1].get("manifests")
        assert submitted[0]["metadata"]["labels"]["team"] == "ml"


class TestJobManagerSubmitDirectMetadataCreation:
    """Tests for submit_job_direct when metadata needs to be created."""

    @patch("cli.kubectl_helpers.update_kubeconfig")
    def test_submit_job_direct_creates_metadata_for_namespace(self, mock_kubeconfig):
        """Test submit_job_direct creates metadata dict when missing for namespace."""
        from unittest.mock import MagicMock, patch

        from cli.aws_client import RegionalStack
        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_regional_stack.return_value = RegionalStack(
            region="us-east-1",
            stack_name="gco-us-east-1",
            cluster_name="gco-us-east-1",
            status="CREATE_COMPLETE",
        )

        # Manifest without metadata — kind is Job but no name, so status check is skipped
        manifests = [{"apiVersion": "batch/v1", "kind": "Job"}]

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="job created", stderr="")

            result = manager.submit_job_direct(manifests, region="us-east-1", namespace="custom-ns")

            assert result["status"] == "success"

    @patch("cli.kubectl_helpers.update_kubeconfig")
    def test_submit_job_direct_creates_metadata_for_labels(self, mock_kubeconfig):
        """Test submit_job_direct creates metadata dict when missing for labels."""
        from unittest.mock import MagicMock, patch

        from cli.aws_client import RegionalStack
        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_regional_stack.return_value = RegionalStack(
            region="us-east-1",
            stack_name="gco-us-east-1",
            cluster_name="gco-us-east-1",
            status="CREATE_COMPLETE",
        )

        # Manifest without metadata
        manifests = [{"apiVersion": "batch/v1", "kind": "Job"}]

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="job created", stderr="")

            result = manager.submit_job_direct(manifests, region="us-east-1", labels={"team": "ml"})

            assert result["status"] == "success"

    @patch("cli.kubectl_helpers.update_kubeconfig")
    def test_submit_job_direct_creates_labels_dict_when_missing(self, mock_kubeconfig):
        """Test submit_job_direct creates labels dict when metadata exists but labels don't."""
        from unittest.mock import MagicMock, patch

        from cli.aws_client import RegionalStack
        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_regional_stack.return_value = RegionalStack(
            region="us-east-1",
            stack_name="gco-us-east-1",
            cluster_name="gco-us-east-1",
            status="CREATE_COMPLETE",
        )

        # Manifest with metadata but no labels
        manifests = [{"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "test"}}]

        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = [
                # _get_kubectl_job_status: job doesn't exist
                MagicMock(returncode=1, stdout="", stderr="not found"),
                # kubectl apply
                MagicMock(returncode=0, stdout="job created", stderr=""),
            ]

            result = manager.submit_job_direct(manifests, region="us-east-1", labels={"team": "ml"})

            assert result["status"] == "success"


class TestJobManagerListJobsAllRegions:
    """Tests for list_jobs with all_regions=True."""

    def test_list_jobs_all_regions_with_errors(self):
        """list_jobs reads the other regions when one fails, then raises with both."""
        from unittest.mock import MagicMock

        from cli.aws_client import RegionalStack
        from cli.jobs import JobManager, JobsReadError

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.discover_regional_stacks.return_value = {
            "us-east-1": RegionalStack(
                region="us-east-1",
                stack_name="test",
                cluster_name="test",
                status="CREATE_COMPLETE",
            ),
            "us-west-2": RegionalStack(
                region="us-west-2",
                stack_name="test",
                cluster_name="test",
                status="CREATE_COMPLETE",
            ),
        }

        # First region succeeds, second fails
        def get_jobs_side_effect(region, namespace, status, limit=None, offset=0):
            if region == "us-east-1":
                return {
                    "jobs": [
                        {
                            "metadata": {"name": "job1", "namespace": "default"},
                            "spec": {},
                            "status": {},
                        }
                    ]
                }
            else:
                raise Exception("API error")

        manager._aws_client.get_jobs.side_effect = get_jobs_side_effect

        with pytest.raises(JobsReadError) as excinfo:
            manager.list_jobs(all_regions=True)

        # The job from us-east-1 is kept; us-west-2's failure is reported.
        assert [job.name for job in excinfo.value.jobs] == ["job1"]
        assert excinfo.value.errors == [{"region": "us-west-2", "error": "API error"}]


class TestJobManagerSQSSubmitSuccess:
    """Tests for successful SQS job submission."""

    def test_submit_job_sqs_success(self):
        """Test successful SQS job submission."""
        from unittest.mock import MagicMock, patch

        from cli.aws_client import RegionalStack
        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_regional_stack.return_value = RegionalStack(
            region="us-east-1",
            stack_name="gco-us-east-1",
            cluster_name="gco-us-east-1",
            status="CREATE_COMPLETE",
        )

        manifests = [{"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "test-job"}}]

        with patch("boto3.client") as mock_boto:
            mock_cfn = MagicMock()
            mock_sqs = MagicMock()

            def client_factory(service, region_name=None):
                if service == "cloudformation":
                    return mock_cfn
                return mock_sqs

            mock_boto.side_effect = client_factory

            mock_cfn.describe_stacks.return_value = {
                "Stacks": [
                    {
                        "Outputs": [
                            {
                                "OutputKey": "JobQueueUrl",
                                "OutputValue": "https://sqs.us-east-1.amazonaws.com/123/queue",
                            }
                        ]
                    }
                ]
            }
            mock_sqs.send_message.return_value = {"MessageId": "msg-123"}

            result = manager.submit_job_sqs(manifests, region="us-east-1")

            assert result["status"] == "queued"
            assert result["method"] == "sqs"
            assert result["message_id"] == "msg-123"

    def test_submit_job_sqs_no_queue_url(self):
        """Test submit_job_sqs raises error when queue URL not found."""
        from unittest.mock import MagicMock, patch

        from cli.aws_client import RegionalStack
        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_regional_stack.return_value = RegionalStack(
            region="us-east-1",
            stack_name="gco-us-east-1",
            cluster_name="gco-us-east-1",
            status="CREATE_COMPLETE",
        )

        manifests = [{"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "test-job"}}]

        with patch("boto3.client") as mock_boto:
            mock_cfn = MagicMock()
            mock_boto.return_value = mock_cfn

            mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": []}]}  # No JobQueueUrl

            with pytest.raises(ValueError, match="Job queue not found"):
                manager.submit_job_sqs(manifests, region="us-east-1")

    def test_submit_job_sqs_with_labels_and_namespace(self):
        """Test submit_job_sqs applies labels and namespace."""
        from unittest.mock import MagicMock, patch

        from cli.aws_client import RegionalStack
        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_regional_stack.return_value = RegionalStack(
            region="us-east-1",
            stack_name="gco-us-east-1",
            cluster_name="gco-us-east-1",
            status="CREATE_COMPLETE",
        )

        # Manifest without metadata
        manifests = [{"apiVersion": "batch/v1", "kind": "Job"}]

        with patch("boto3.client") as mock_boto:
            mock_cfn = MagicMock()
            mock_sqs = MagicMock()

            def client_factory(service, region_name=None):
                if service == "cloudformation":
                    return mock_cfn
                return mock_sqs

            mock_boto.side_effect = client_factory

            mock_cfn.describe_stacks.return_value = {
                "Stacks": [
                    {
                        "Outputs": [
                            {
                                "OutputKey": "JobQueueUrl",
                                "OutputValue": "https://sqs.us-east-1.amazonaws.com/123/queue",
                            }
                        ]
                    }
                ]
            }
            mock_sqs.send_message.return_value = {"MessageId": "msg-123"}

            result = manager.submit_job_sqs(
                manifests, region="us-east-1", namespace="custom-ns", labels={"team": "ml"}
            )

            assert result["status"] == "queued"
            assert result["namespace"] == "custom-ns"


class TestJobManagerGetQueueStatusSuccess:
    """Tests for successful queue status retrieval."""

    def test_get_queue_status_success(self):
        """Test successful queue status retrieval."""
        from unittest.mock import MagicMock, patch

        from cli.aws_client import RegionalStack
        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_regional_stack.return_value = RegionalStack(
            region="us-east-1",
            stack_name="gco-us-east-1",
            cluster_name="gco-us-east-1",
            status="CREATE_COMPLETE",
        )

        with patch("boto3.client") as mock_boto:
            mock_cfn = MagicMock()
            mock_sqs = MagicMock()

            def client_factory(service, region_name=None):
                if service == "cloudformation":
                    return mock_cfn
                return mock_sqs

            mock_boto.side_effect = client_factory

            mock_cfn.describe_stacks.return_value = {
                "Stacks": [
                    {
                        "Outputs": [
                            {
                                "OutputKey": "JobQueueUrl",
                                "OutputValue": "https://sqs.us-east-1.amazonaws.com/123/queue",
                            },
                            {
                                "OutputKey": "JobDlqUrl",
                                "OutputValue": "https://sqs.us-east-1.amazonaws.com/123/dlq",
                            },
                        ]
                    }
                ]
            }
            mock_sqs.get_queue_attributes.side_effect = [
                {
                    "Attributes": {
                        "ApproximateNumberOfMessages": "5",
                        "ApproximateNumberOfMessagesNotVisible": "2",
                        "ApproximateNumberOfMessagesDelayed": "1",
                    }
                },
                {"Attributes": {"ApproximateNumberOfMessages": "3"}},
            ]

            result = manager.get_queue_status("us-east-1")

            assert result["messages_available"] == 5
            assert result["messages_in_flight"] == 2
            assert result["messages_delayed"] == 1
            assert result["dlq_messages"] == 3

    def test_get_queue_status_no_queue_url(self):
        """Test get_queue_status raises error when queue URL not found."""
        from unittest.mock import MagicMock, patch

        from cli.aws_client import RegionalStack
        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_regional_stack.return_value = RegionalStack(
            region="us-east-1",
            stack_name="gco-us-east-1",
            cluster_name="gco-us-east-1",
            status="CREATE_COMPLETE",
        )

        with patch("boto3.client") as mock_boto:
            mock_cfn = MagicMock()
            mock_boto.return_value = mock_cfn

            mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": []}]}  # No JobQueueUrl

            with pytest.raises(ValueError, match="Job queue not found"):
                manager.get_queue_status("us-east-1")


class TestTrainJobLifecycleFallbacks:
    """A name the batch Job endpoints do not know is retried as a TrainJob.

    The generic /api/v1/manifests endpoints (gated on the pinned
    trainer.kubeflow.org/v1alpha1 GVK) back get/delete; logs resolve the
    torch runtime's single child Job ``<name>-node-0`` and pick the rank
    pod by completion index. A non-404 failure must never trigger the
    fallback, and a fallback miss must surface the original outcome.
    """

    @staticmethod
    def _manager():
        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        return manager

    @staticmethod
    def _http_404():
        import requests

        return requests.exceptions.HTTPError(response=MagicMock(status_code=404))

    @staticmethod
    def _trainjob_resource(**status_overrides):
        status = {
            "conditions": [],
            "jobsStatus": [{"name": "node", "active": 2, "succeeded": 0, "failed": 0, "ready": 2}],
        }
        status.update(status_overrides)
        return {
            "api_version": "trainer.kubeflow.org/v1alpha1",
            "kind": "TrainJob",
            "name": "train-demo",
            "namespace": "gco-jobs",
            "exists": True,
            "metadata": {
                "name": "train-demo",
                "namespace": "gco-jobs",
                "creationTimestamp": "2026-08-13T00:00:00Z",
                "labels": {"app": "demo"},
            },
            "spec": {
                "runtimeRef": {"name": "torch-distributed"},
                "trainer": {"image": "pytorch/pytorch:2.13.0", "numNodes": 2},
            },
            "status": status,
        }

    def test_get_job_falls_back_to_trainjob_on_404(self):
        manager = self._manager()
        manager._aws_client.get_job_details.side_effect = self._http_404()
        manager._aws_client.call_api.return_value = {"resource": self._trainjob_resource()}

        job = manager.get_job("train-demo", "gco-jobs", "us-east-1")

        assert job is not None
        assert job.name == "train-demo"
        assert job.status == "running"
        assert job.active_pods == 2
        assert job.parallelism == 2  # numNodes
        assert job.image_refs == ["pytorch/pytorch:2.13.0"]

        method, path = manager._aws_client.call_api.call_args.args[:2]
        params = manager._aws_client.call_api.call_args.kwargs["params"]
        assert (method, path) == ("GET", "/api/v1/manifests/gco-jobs/train-demo")
        assert params == {
            "api_version": "trainer.kubeflow.org/v1alpha1",
            "kind": "TrainJob",
        }

    def test_get_job_returns_none_when_trainjob_also_missing(self):
        manager = self._manager()
        manager._aws_client.get_job_details.side_effect = self._http_404()
        manager._aws_client.call_api.side_effect = _trainjob_404()

        assert manager.get_job("nope", "gco-jobs", "us-east-1") is None

    def test_get_job_non_404_never_probes_the_manifests_endpoint(self):
        import requests

        manager = self._manager()
        manager._aws_client.get_job_details.side_effect = requests.exceptions.HTTPError(
            response=MagicMock(status_code=503)
        )

        # A 503 is not "absent": it propagates (issue #258) and must not
        # trigger the TrainJob fallback.
        with pytest.raises(requests.exceptions.HTTPError):
            manager.get_job("train-demo", "gco-jobs", "us-east-1")
        manager._aws_client.call_api.assert_not_called()

    def test_trainjob_terminal_conditions_map_to_job_states(self):
        manager = self._manager()
        completed = self._trainjob_resource(
            conditions=[
                {
                    "type": "Complete",
                    "status": "True",
                    "lastTransitionTime": "2026-08-13T01:30:00Z",
                }
            ],
            jobsStatus=[{"name": "node", "active": 0, "succeeded": 2, "failed": 0}],
        )
        job = manager._parse_trainjob_info(completed, "us-east-1")
        assert job.status == "succeeded"
        assert job.succeeded_pods == 2
        assert job.completion_time is not None
        assert job.completion_time.isoformat() == "2026-08-13T01:30:00+00:00"

        failed = self._trainjob_resource(
            conditions=[{"type": "Failed", "status": "True"}],
            jobsStatus=[{"name": "node", "active": 0, "succeeded": 0, "failed": 2}],
        )
        assert manager._parse_trainjob_info(failed, "us-east-1").status == "failed"

    def test_false_terminal_condition_is_not_terminal(self):
        manager = self._manager()
        resource = self._trainjob_resource(
            conditions=[{"type": "Failed", "status": "False"}],
        )
        assert manager._parse_trainjob_info(resource, "us-east-1").status == "running"

    @staticmethod
    def _manifest_delete_response(status, message):
        """The DELETE /api/v1/manifests/{ns}/{name} body (200 for these statuses)."""
        return {
            "success": True,
            "cluster_id": "gco-us-east-1",
            "region": "us-east-1",
            "resource": {
                "api_version": "trainer.kubeflow.org/v1alpha1",
                "kind": "TrainJob",
                "name": "train-demo",
                "namespace": "gco-jobs",
                "status": status,
                "message": message,
            },
        }

    def test_delete_job_falls_back_to_trainjob_delete_on_404(self):
        manager = self._manager()
        manager._aws_client.delete_job.side_effect = self._http_404()
        manager._aws_client.call_api.return_value = self._manifest_delete_response(
            "deleted", "Resource deleted successfully"
        )

        result = manager.delete_job("train-demo", "gco-jobs", "us-east-1")

        assert result["resource"]["status"] == "deleted"
        method, path = manager._aws_client.call_api.call_args.args[:2]
        assert (method, path) == ("DELETE", "/api/v1/manifests/gco-jobs/train-demo")

    def test_delete_job_reports_no_trainjob_as_the_batch_404(self):
        """The route answers 200 "unchanged" for a missing TrainJob (TRAINJOB-DELETE).

        That is not a deletion: a typo'd name must surface the batch Job's
        404 instead of "Job deleted".
        """
        import requests

        manager = self._manager()
        manager._aws_client.delete_job.side_effect = self._http_404()
        manager._aws_client.call_api.return_value = self._manifest_delete_response(
            "unchanged", "Resource not found (already deleted)"
        )

        with pytest.raises(requests.exceptions.HTTPError) as raised:
            manager.delete_job("typo-name", "gco-jobs", "us-east-1")
        assert raised.value.response.status_code == 404

    @pytest.mark.parametrize("status_code", [403, 404])
    def test_delete_job_reraises_the_batch_404_when_no_trainjob_can_exist(self, status_code):
        """403 (TrainJob kind not admitted) and 404 mean there is no TrainJob."""
        import requests

        from cli.aws_client import APIRequestError

        manager = self._manager()
        manager._aws_client.delete_job.side_effect = self._http_404()
        manager._aws_client.call_api.side_effect = APIRequestError(status_code, "no TrainJob")

        with pytest.raises(requests.exceptions.HTTPError):
            manager.delete_job("typo-name", "gco-jobs", "us-east-1")

    @pytest.mark.parametrize(
        "error",
        [(400, "Delete failed: Forbidden"), (500, "Internal server error"), (502, "Bad Gateway")],
    )
    def test_delete_job_surfaces_a_trainjob_delete_that_failed(self, error):
        """A TrainJob that exists but could not be deleted is not "not found"."""
        from cli.aws_client import APIRequestError

        manager = self._manager()
        manager._aws_client.delete_job.side_effect = self._http_404()
        manager._aws_client.call_api.side_effect = APIRequestError(*error)

        with pytest.raises(APIRequestError) as raised:
            manager.delete_job("train-demo", "gco-jobs", "us-east-1")
        assert raised.value.status_code == error[0]
        assert error[1] in str(raised.value)

    def test_delete_job_non_404_never_probes_the_manifests_endpoint(self):
        import requests

        manager = self._manager()
        manager._aws_client.delete_job.side_effect = requests.exceptions.HTTPError(
            response=MagicMock(status_code=500)
        )

        with pytest.raises(requests.exceptions.HTTPError):
            manager.delete_job("train-demo", "gco-jobs", "us-east-1")
        manager._aws_client.call_api.assert_not_called()

    @staticmethod
    def _rank_pods():
        return {
            "pods": [
                {
                    "metadata": {
                        "name": "train-demo-node-0-1-abcde",
                        "labels": {"batch.kubernetes.io/job-completion-index": "1"},
                    }
                },
                {
                    "metadata": {
                        "name": "train-demo-node-0-0-fghij",
                        "labels": {"batch.kubernetes.io/job-completion-index": "0"},
                    }
                },
            ]
        }

    def test_logs_fall_back_to_the_rank0_pod_of_the_child_job(self):
        manager = self._manager()
        manager._aws_client.get_job_logs.side_effect = RuntimeError(
            "Job 'train-demo' not found in namespace 'gco-jobs'"
        )
        manager._aws_client.get_job_pods.return_value = self._rank_pods()
        manager._aws_client.get_pod_logs.return_value = {"logs": "rank0 output"}

        logs = manager.get_job_logs("train-demo", "gco-jobs", "us-east-1")

        assert logs == "rank0 output"
        pods_args = manager._aws_client.get_job_pods.call_args.args
        assert pods_args[0] == "train-demo-node-0"
        kwargs = manager._aws_client.get_pod_logs.call_args.kwargs
        assert kwargs["job_name"] == "train-demo-node-0"
        assert kwargs["pod_name"] == "train-demo-node-0-0-fghij"

    def test_logs_container_reaches_the_api_and_the_trainjob_pod(self):
        manager = self._manager()
        manager._aws_client.get_job_logs.return_value = "sidecar output"

        assert (
            manager.get_job_logs("train-demo", "gco-jobs", "us-east-1", container="sidecar")
            == "sidecar output"
        )
        assert manager._aws_client.get_job_logs.call_args.kwargs["container"] == "sidecar"

        manager._aws_client.get_job_logs.side_effect = RuntimeError(
            "Job 'train-demo' not found in namespace 'gco-jobs'"
        )
        manager._aws_client.get_job_pods.return_value = self._rank_pods()
        manager._aws_client.get_pod_logs.return_value = {"logs": "rank0 sidecar"}

        logs = manager.get_job_logs("train-demo", "gco-jobs", "us-east-1", container="sidecar")

        assert logs == "rank0 sidecar"
        assert manager._aws_client.get_pod_logs.call_args.kwargs["container"] == "sidecar"

    def test_logs_node_flag_selects_the_matching_rank_pod(self):
        manager = self._manager()
        manager._aws_client.get_job_logs.side_effect = RuntimeError(
            "Job 'train-demo' not found in namespace 'gco-jobs'"
        )
        manager._aws_client.get_job_pods.return_value = self._rank_pods()
        manager._aws_client.get_pod_logs.return_value = {"logs": "rank1 output"}

        logs = manager.get_job_logs("train-demo", "gco-jobs", "us-east-1", node=1)

        assert logs == "rank1 output"
        kwargs = manager._aws_client.get_pod_logs.call_args.kwargs
        assert kwargs["pod_name"] == "train-demo-node-0-1-abcde"

    def test_logs_rank_selection_survives_missing_index_labels(self):
        # Older control planes may omit the completion-index label; the
        # deterministic indexed-pod name prefix still resolves the rank.
        manager = self._manager()
        manager._aws_client.get_job_logs.side_effect = RuntimeError(
            "Job 'train-demo' not found in namespace 'gco-jobs'"
        )
        manager._aws_client.get_job_pods.return_value = {
            "pods": [
                {"metadata": {"name": "train-demo-node-0-0-fghij", "labels": {}}},
                {"metadata": {"name": "train-demo-node-0-1-abcde", "labels": {}}},
            ]
        }
        manager._aws_client.get_pod_logs.return_value = {"logs": "prefix-matched"}

        logs = manager.get_job_logs("train-demo", "gco-jobs", "us-east-1", node=1)

        assert logs == "prefix-matched"
        kwargs = manager._aws_client.get_pod_logs.call_args.kwargs
        assert kwargs["pod_name"] == "train-demo-node-0-1-abcde"

    def test_logs_fall_through_to_cloudwatch_when_no_child_job_exists(self):
        manager = self._manager()
        manager._aws_client.get_job_logs.side_effect = RuntimeError(
            "Job 'plain-job' not found in namespace 'gco-jobs'"
        )
        manager._aws_client.get_job_pods.side_effect = Exception("404 no child job")

        with patch.object(
            manager, "_get_cloudwatch_logs", return_value="[CloudWatch Logs]"
        ) as mock_cw:
            logs = manager.get_job_logs("plain-job", "gco-jobs", "us-east-1")

        assert logs == "[CloudWatch Logs]"
        mock_cw.assert_called_once()


class TestJobsListRegionErrors:
    """``gco jobs list --region`` reports a failed read instead of "No results"."""

    @pytest.mark.parametrize("output_args", [[], ["-o", "json"], ["-o", "yaml"]])
    def test_failed_regional_read_exits_nonzero_in_every_output_mode(self, output_args):
        from click.testing import CliRunner

        from cli.main import cli

        client = MagicMock()
        client.get_jobs.side_effect = RuntimeError("403 Forbidden")
        with patch("cli.jobs.get_aws_client", return_value=client):
            result = CliRunner().invoke(cli, [*output_args, "jobs", "list", "-r", "us-east-1"])

        assert result.exit_code == 1
        assert "403 Forbidden" in result.stderr
        assert "No results" not in result.output
        # Nothing reaches stdout, so a pipeline never mistakes the failure
        # for an empty listing.
        assert result.stdout.strip() == ""


class TestJobsListPagination:
    """``list_jobs`` follows ``GET /api/v1/jobs`` pages up to the limit."""

    @staticmethod
    def _paged_client(total):
        """A client serving *total* jobs in pages, recording each request."""
        calls = []

        def get_jobs(region=None, namespace=None, status=None, limit=None, offset=0):
            calls.append({"limit": limit, "offset": offset})
            size = min(limit or 50, 1000)
            names = range(offset, min(offset + size, total))
            return {
                "jobs": [
                    {"metadata": {"name": f"j{i}", "namespace": "gco-jobs"}, "status": {}}
                    for i in names
                ],
                "total": total,
                "has_more": offset + size < total,
            }

        client = MagicMock()
        client.get_jobs.side_effect = get_jobs
        return client, calls

    def _manager(self, client):
        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = client
        return manager

    def test_small_limit_requests_only_that_many(self):
        client, calls = self._paged_client(120)

        jobs = self._manager(client).list_jobs(region="us-east-1", limit=5)

        assert [job.name for job in jobs] == ["j0", "j1", "j2", "j3", "j4"]
        assert calls == [{"limit": 5, "offset": 0}]

    def test_large_limit_follows_pages_of_at_most_1000(self):
        client, calls = self._paged_client(5000)

        jobs = self._manager(client).list_jobs(region="us-east-1", limit=2500)

        assert len(jobs) == 2500
        assert jobs[-1].name == "j2499"
        assert calls == [
            {"limit": 1000, "offset": 0},
            {"limit": 1000, "offset": 1000},
            {"limit": 500, "offset": 2000},
        ]

    def test_stops_when_the_api_has_no_more(self):
        client, calls = self._paged_client(1200)

        jobs = self._manager(client).list_jobs(region="us-east-1", limit=5000)

        assert len(jobs) == 1200
        assert calls == [{"limit": 1000, "offset": 0}, {"limit": 1000, "offset": 1000}]

    def test_no_limit_reads_every_page(self):
        client, calls = self._paged_client(2001)

        jobs = self._manager(client).list_jobs(region="us-east-1")

        assert len(jobs) == 2001
        assert [call["offset"] for call in calls] == [0, 1000, 2000]

    def test_empty_page_or_offset_past_total_stops_a_misbehaving_server(self):
        client = MagicMock()
        # A server that ignores ``offset`` keeps answering has_more=True.
        client.get_jobs.return_value = {
            "jobs": [{"metadata": {"name": "same", "namespace": "gco-jobs"}, "status": {}}],
            "total": 2,
            "has_more": True,
        }
        assert len(self._manager(client).list_jobs(region="us-east-1")) == 2

        client.get_jobs.return_value = {"jobs": [], "has_more": True}
        assert self._manager(client).list_jobs(region="us-east-1") == []
        assert client.get_jobs.call_count == 3

    def test_get_jobs_sends_limit_offset_and_encoded_filters(self):
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config, patch("boto3.Session"):
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)
            client = GCOAWSClient()
        response = MagicMock()
        response.json.return_value = {"jobs": []}
        client.make_authenticated_request = MagicMock(return_value=response)

        client.get_jobs("us-east-1", namespace="ml jobs", status="running", limit=5, offset=10)
        path = client.make_authenticated_request.call_args.kwargs["path"]
        assert path == "/api/v1/jobs?namespace=ml%20jobs&status=running&limit=5&offset=10"

        client.get_jobs("us-east-1")
        assert client.make_authenticated_request.call_args.kwargs["path"] == "/api/v1/jobs"

    def test_cli_limit_is_honoured_and_validated(self):
        import json

        from click.testing import CliRunner

        from cli.main import cli

        client, calls = self._paged_client(120)
        with patch("cli.jobs.get_aws_client", return_value=client):
            result = CliRunner().invoke(
                cli, ["-o", "json", "jobs", "list", "-r", "us-east-1", "--limit", "70"]
            )
            assert result.exit_code == 0, result.output
            assert len(json.loads(result.stdout)) == 70
            assert calls == [{"limit": 70, "offset": 0}]

            result = CliRunner().invoke(cli, ["jobs", "list", "-r", "us-east-1", "--limit", "0"])
        assert result.exit_code == 2
        assert "--limit" in result.output


class TestSubmitJobSqsNamespace:
    """``submit_job_sqs`` applies the same namespace fallback as ``submit_job``."""

    @staticmethod
    def _submit(manifests, default_namespace="team-a", namespace=None):
        import json
        from types import SimpleNamespace

        from cli.jobs import JobManager

        manager = object.__new__(JobManager)
        manager.config = SimpleNamespace(default_namespace=default_namespace)
        manager._aws_client = MagicMock()
        manager._aws_client.get_regional_stack.return_value = SimpleNamespace(stack_name="s")
        fake_boto = MagicMock()
        fake_boto.client.return_value.describe_stacks.return_value = {
            "Stacks": [{"Outputs": [{"OutputKey": "JobQueueUrl", "OutputValue": "https://q"}]}]
        }
        fake_boto.client.return_value.send_message.return_value = {"MessageId": "m"}
        with patch.dict("sys.modules", {"boto3": fake_boto}):
            result = manager.submit_job_sqs(manifests, region="us-east-1", namespace=namespace)
        body = json.loads(
            fake_boto.client.return_value.send_message.call_args.kwargs["MessageBody"]
        )
        return result, body

    def test_configured_default_namespace_fills_a_manifest_without_one(self):
        manifests = [{"kind": "Job", "metadata": {"name": "a"}}]

        result, body = self._submit(manifests)

        assert body["manifests"][0]["metadata"]["namespace"] == "team-a"
        assert body["namespace"] == result["namespace"] == "team-a"

    def test_a_declared_namespace_wins_over_the_default(self):
        manifests = [{"kind": "Job", "metadata": {"name": "a", "namespace": "ml-jobs"}}]

        result, body = self._submit(manifests)

        assert body["manifests"][0]["metadata"]["namespace"] == "ml-jobs"
        assert body["namespace"] == result["namespace"] == "ml-jobs"

    def test_an_explicit_namespace_is_the_fallback_over_the_config(self):
        manifests = [{"kind": "Job"}]

        result, body = self._submit(manifests, namespace="research")

        assert body["manifests"][0]["metadata"] == {"namespace": "research"}
        assert result["namespace"] == "research"


class TestGetJobTrainJobLookupErrors:
    """A failed TrainJob lookup is an error, not "not found"."""

    @staticmethod
    def _manager(trainjob_error):
        import requests

        from cli.jobs import JobManager

        manager = JobManager()
        manager._aws_client = MagicMock()
        manager._aws_client.get_job_details.side_effect = requests.exceptions.HTTPError(
            response=MagicMock(status_code=404)
        )
        manager._aws_client.call_api.side_effect = trainjob_error
        return manager

    @pytest.mark.parametrize("status", [429, 500, 502, 503])
    def test_server_errors_propagate(self, status):
        from cli.aws_client import APIRequestError

        manager = self._manager(APIRequestError(status, "Service Unavailable"))

        with pytest.raises(APIRequestError) as error:
            manager.get_job("train", "gco-jobs", "us-east-1")
        assert error.value.status_code == status

    def test_an_unreachable_bridge_propagates(self):
        manager = self._manager(RuntimeError("Regional API endpoint is not deployed in us-east-1"))

        with pytest.raises(RuntimeError, match="not deployed"):
            manager.get_job("train", "gco-jobs", "us-east-1")

    @pytest.mark.parametrize("status", [403, 404])
    def test_definitive_answers_mean_not_found(self, status):
        from cli.aws_client import APIRequestError

        manager = self._manager(APIRequestError(status, "no TrainJob"))

        assert manager.get_job("train", "gco-jobs", "us-east-1") is None

    def test_cli_reports_the_failure_instead_of_not_found(self):
        from click.testing import CliRunner

        from cli.aws_client import APIRequestError
        from cli.main import cli

        manager = self._manager(APIRequestError(503, "Service Unavailable"))
        with patch("cli.commands.jobs_cmd.get_job_manager", return_value=manager):
            result = CliRunner().invoke(cli, ["jobs", "get", "train", "-r", "us-east-1"])

        assert result.exit_code == 1
        assert "Failed to get job: API request failed: Service Unavailable" in result.stderr
        assert "not found" not in result.stderr
