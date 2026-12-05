"""Reading pod terminations back: Get Job's `pod_terminations` block from the
annotation (the raw annotation kept out of `metadata.annotations`, `null`
without a record), Get Job Pods reporting the records of pods that no longer
exist (a gone Job is `null` with no error, a refused read is `null` with the
reason, and its log line cannot be forged), the CLI's `JobInfo` and the
TrainJob path carrying the block, and the `gco jobs get` and `gco jobs pods`
tables (each pod with its instance, type, phase and how its containers ended,
the disruption and pod reason notes, the omitted count) next to `-o json`
carrying the block unchanged.

The health monitor writes how each pod that did not simply succeed ended
into the Job's ``gco.aws/pod-terminations`` annotation; these tests read it
back through every surface a caller uses after the pods and their nodes are
gone.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from kubernetes.client import (
    V1Container,
    V1Job,
    V1JobSpec,
    V1JobStatus,
    V1ObjectMeta,
    V1PodSpec,
    V1PodTemplateSpec,
)
from kubernetes.client.exceptions import ApiException

from gco.pod_terminations import POD_TERMINATIONS_ANNOTATION, dump_records

JOB_UID = "job-uid-1"
INSTANCE = "i-0123456789abcdef0"

OOM = {
    "name": "trial-1-abcde",
    "uid": "pod-uid-1",
    "phase": "Failed",
    "node": INSTANCE,
    "instance_id": INSTANCE,
    "instance_type": "g6e.xlarge",
    "capacity_type": "spot",
    "zone": "us-east-1b",
    "start_time": "2026-01-15T10:19:58Z",
    "ended_at": "2026-01-15T10:24:12Z",
    "containers": [
        {
            "name": "main",
            "state": "terminated",
            "reason": "OOMKilled",
            "exitCode": 137,
            "startedAt": "2026-01-15T10:20:01Z",
            "finishedAt": "2026-01-15T10:24:12Z",
            "restartCount": 0,
        }
    ],
    "observed_at": "2026-01-15T10:24:14Z",
}
DRAINED = {
    "name": "trial-1-fghij",
    "uid": "pod-uid-2",
    "phase": "Failed",
    "node": "ip-10-0-1-7.us-east-1.compute.internal",
    "ended_at": "2026-01-15T11:02:40Z",
    "deleted_at": "2026-01-15T11:02:10Z",
    "reason": "Terminated",
    "disruption_target": {
        "reason": "EvictionByEvictionAPI",
        "message": "Eviction API: evicting",
        "since": "2026-01-15T11:02:10Z",
    },
    "containers": [{"name": "main", "state": "running", "startedAt": "2026-01-15T10:30:00Z"}],
    "observed_at": "2026-01-15T11:02:41Z",
}


def _annotations(records: list[dict[str, Any]], omitted: int = 0) -> dict[str, str]:
    return {"team": "ml", POD_TERMINATIONS_ANNOTATION: dump_records(JOB_UID, records, omitted)}


def _v1_job(annotations: dict[str, str] | None) -> V1Job:
    return V1Job(
        metadata=V1ObjectMeta(
            name="trial-1", namespace="gco-jobs", uid=JOB_UID, annotations=annotations
        ),
        spec=V1JobSpec(
            template=V1PodTemplateSpec(
                spec=V1PodSpec(containers=[V1Container(name="main", image="trainer:1")])
            )
        ),
        status=V1JobStatus(failed=2),
    )


class TestGetJob:
    def test_reports_the_records_and_keeps_the_raw_annotation_out(self) -> None:
        from gco.services.api_shared import _parse_job_to_dict

        job = _parse_job_to_dict(_v1_job(_annotations([OOM, DRAINED], omitted=1)))
        summary = job["pod_terminations"]
        assert summary["omitted"] == 1
        assert [pod["name"] for pod in summary["pods"]] == ["trial-1-abcde", "trial-1-fghij"]
        assert summary["pods"][0]["containers"][0]["reason"] == "OOMKilled"
        assert summary["pods"][0]["containers"][0]["exitCode"] == 137
        assert summary["pods"][1]["disruption_target"]["reason"] == "EvictionByEvictionAPI"
        assert job["metadata"]["annotations"] == {"team": "ml"}

    @pytest.mark.parametrize(
        "annotations", [None, {"other": "x"}, {POD_TERMINATIONS_ANNOTATION: "garbage"}]
    )
    def test_is_null_without_a_readable_record(self, annotations: Any) -> None:
        from gco.services.api_shared import _parse_job_to_dict

        assert _parse_job_to_dict(_v1_job(annotations))["pod_terminations"] is None


def _client(processor: MagicMock) -> Any:
    from fastapi.testclient import TestClient

    from gco.services.manifest_api import app

    return patch(
        "gco.services.manifest_api.create_manifest_processor_from_env",
        return_value=processor,
    ), TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def _bypass_authentication() -> Any:
    """Route behavior only; the HMAC verifier has its own tests."""
    from tests._auth import bypass_backend_auth

    with bypass_backend_auth():
        yield


@pytest.fixture
def processor(_bypass_authentication: Any) -> MagicMock:
    proc = MagicMock()
    proc.cluster_id = "test-cluster"
    proc.region = "us-east-1"
    proc.allowed_namespaces = {"default", "gco-jobs"}
    proc.validation_enabled = True
    pods = MagicMock()
    pods.items = []
    proc.core_v1.list_namespaced_pod.return_value = pods
    return proc


class TestGetJobPods:
    @staticmethod
    def _get(processor: MagicMock) -> dict[str, Any]:
        patcher, client = _client(processor)
        with patcher, client as c:
            response = c.get("/api/v1/jobs/gco-jobs/trial-1/pods", headers={})
            assert response.status_code == 200, response.text
            payload: dict[str, Any] = response.json()
            return payload

    def test_reports_the_pods_that_no_longer_exist(self, processor: MagicMock) -> None:
        processor.batch_v1.read_namespaced_job.return_value = _v1_job(_annotations([OOM]))
        data = self._get(processor)
        assert data["count"] == 0 and data["pods"] == []
        (pod,) = data["pod_terminations"]["pods"]
        assert pod["name"] == "trial-1-abcde"
        assert pod["instance_id"] == INSTANCE
        assert data["pod_terminations_error"] is None
        processor.batch_v1.read_namespaced_job.assert_called_once_with(
            name="trial-1", namespace="gco-jobs"
        )

    def test_a_job_that_is_gone_has_no_records_and_no_error(self, processor: MagicMock) -> None:
        processor.batch_v1.read_namespaced_job.side_effect = ApiException(
            status=404, reason="Not Found"
        )
        data = self._get(processor)
        assert data["pod_terminations"] is None
        assert data["pod_terminations_error"] is None

    @pytest.mark.parametrize(
        ("error", "message"),
        [
            (ApiException(status=403, reason="Forbidden"), "Job read failed: 403 Forbidden"),
            (RuntimeError("boom\nERROR:root:forged entry"), "Job read failed: RuntimeError"),
        ],
    )
    def test_a_refused_read_is_reported_not_raised(
        self, processor: MagicMock, error: Exception, message: str
    ) -> None:
        from gco.services.api_routes import jobs as jobs_routes

        processor.batch_v1.read_namespaced_job.side_effect = error
        with patch.object(jobs_routes.logger, "warning") as warning:
            data = self._get(processor)
        assert data["pod_terminations"] is None
        assert data["pod_terminations_error"] == message
        for call in warning.call_args_list:
            for argument in call.args[1:]:
                assert "\n" not in str(argument)


class TestCliJobInfo:
    @staticmethod
    def _info(pod_terminations: Any) -> Any:
        from cli.jobs import JobManager

        manager = JobManager.__new__(JobManager)
        payload = {
            "metadata": {"name": "trial-1", "namespace": "gco-jobs"},
            "status": {},
            "spec": {},
            "pod_terminations": pod_terminations,
        }
        return manager._parse_job_info(payload, "us-east-1")

    def test_the_block_is_carried_through(self) -> None:
        summary = {"pods": [OOM], "omitted": 0}
        assert self._info(summary).pod_terminations == summary

    @pytest.mark.parametrize("value", [None, "not a mapping", ["x"]])
    def test_anything_but_a_mapping_is_none(self, value: Any) -> None:
        assert self._info(value).pod_terminations is None

    @pytest.mark.parametrize(
        ("response", "expected"),
        [
            ({"pod_terminations": {"pods": [OOM], "omitted": 0}}, {"pods": [OOM], "omitted": 0}),
            ({"pod_terminations": None}, None),
            ("not a mapping", None),
        ],
    )
    def test_a_trainjob_takes_its_child_jobs_records(self, response: Any, expected: Any) -> None:
        from cli.jobs import JobInfo, JobManager

        manager = JobManager.__new__(JobManager)
        manager._aws_client = MagicMock()
        manager._aws_client.get_job_pods.return_value = response
        info = JobInfo(name="trainer", namespace="gco-jobs", region="us-east-1", status="failed")
        manager._attach_trainjob_scheduling(info, "trainer", "gco-jobs", "us-east-1")
        assert info.pod_terminations == expected
        manager._aws_client.get_job_pods.assert_called_once_with(
            "trainer-node-0", "gco-jobs", "us-east-1"
        )


def _invoke(args: list[str], *, job: Any = None, pods: Any = None) -> str:
    from cli.main import cli

    with patch("cli.commands.jobs_cmd.get_job_manager") as get_manager:
        get_manager.return_value.get_job.return_value = job
        get_manager.return_value.get_job_pods.return_value = pods
        result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    return result.output


def _job(pod_terminations: Any) -> Any:
    from cli.jobs import JobInfo

    return JobInfo(
        name="trial-1",
        namespace="gco-jobs",
        region="us-east-1",
        status="failed",
        failed_pods=2,
        pod_terminations=pod_terminations,
    )


class TestJobsGetTable:
    def test_prints_each_pod_and_its_notes(self) -> None:
        output = _invoke(
            ["jobs", "get", "trial-1", "-r", "us-east-1"],
            job=_job({"pods": [OOM, DRAINED], "omitted": 3}),
        )
        assert "How pods ended (kept on the Job)" in output
        assert INSTANCE in output and "g6e.xlarge" in output
        assert "OOMKilled (137)" in output
        assert "2026-01-15T10:24:12Z" in output
        # A node name that is not an instance stands in for it.
        assert "ip-10-0-1-7.us-east" in output
        assert "trial-1-fghij: disrupted, EvictionByEvictionAPI (Eviction API: evicting)" in output
        assert "trial-1-fghij: Terminated (no message)" in output
        assert "3 earlier pod(s) are not listed" in output

    def test_prints_nothing_without_records(self) -> None:
        output = _invoke(["jobs", "get", "trial-1", "-r", "us-east-1"], job=_job(None))
        assert "How pods ended" not in output

    def test_omitted_records_alone_still_print_the_note(self) -> None:
        output = _invoke(
            ["jobs", "get", "trial-1", "-r", "us-east-1"], job=_job({"pods": [], "omitted": 5})
        )
        assert "5 earlier pod(s) are not listed" in output

    def test_json_carries_the_block_unchanged(self) -> None:
        summary = {"pods": [OOM], "omitted": 0}
        output = _invoke(
            ["-o", "json", "jobs", "get", "trial-1", "-r", "us-east-1"], job=_job(summary)
        )
        document = json.loads(output)
        assert document["pod_terminations"] == summary
        assert "How pods ended" not in output


class TestJobsPodsTable:
    @staticmethod
    def _pods(pods: list[dict[str, Any]], terminations: Any) -> dict[str, Any]:
        return {
            "count": len(pods),
            "pods": pods,
            "pod_terminations": terminations,
            "pod_terminations_error": None,
        }

    def test_a_job_whose_pods_are_gone_still_says_how_they_ended(self) -> None:
        output = _invoke(
            ["jobs", "pods", "trial-1", "-r", "us-east-1"],
            pods=self._pods([], {"pods": [OOM], "omitted": 0}),
        )
        assert "No pods found for this job" in output
        assert "How pods ended (kept on the Job)" in output
        assert "OOMKilled (137)" in output

    def test_live_pods_and_the_records_print_together(self) -> None:
        live = {
            "metadata": {"name": "trial-1-xyz"},
            "spec": {"nodeName": INSTANCE},
            "status": {"phase": "Running", "containerStatuses": []},
            "node": {"instance_type": "g6e.xlarge"},
        }
        output = _invoke(
            ["jobs", "pods", "trial-1", "-r", "us-east-1"],
            pods=self._pods([live], {"pods": [DRAINED], "omitted": 0}),
        )
        assert "trial-1-xyz" in output
        assert "How pods ended (kept on the Job)" in output
        assert "running" in output

    def test_a_bridge_without_records_prints_the_pods_only(self) -> None:
        output = _invoke(
            ["jobs", "pods", "trial-1", "-r", "us-east-1"], pods={"count": 0, "pods": []}
        )
        assert "No pods found for this job" in output
        assert "How pods ended" not in output


class TestContainerEnding:
    @pytest.mark.parametrize(
        ("containers", "expected"),
        [
            (
                [
                    {"state": "terminated", "reason": "Completed", "exitCode": 0},
                    {"state": "terminated", "reason": "OOMKilled", "exitCode": 137},
                ],
                "OOMKilled (137)",
            ),
            ([{"state": "terminated", "signal": 9}], "exited"),
            ([{"state": "terminated", "reason": "Error", "exitCode": None}], "Error"),
            ([{"state": "waiting", "reason": "ContainerCreating"}], "waiting: ContainerCreating"),
            ([{"state": "waiting"}], "waiting: ?"),
            ([{"state": "running"}], "running"),
            ([], "-"),
            (["junk"], "-"),
        ],
    )
    def test_one_cell_per_pod(self, containers: list[Any], expected: str) -> None:
        from cli.commands.jobs_cmd import _container_ending

        assert _container_ending({"containers": containers}) == expected


def test_the_records_survive_a_json_round_trip_of_get_job() -> None:
    """The served block is JSON as it is: datetimes are already strings."""
    from gco.services.api_shared import _parse_job_to_dict

    job = _parse_job_to_dict(_v1_job(_annotations([OOM])))
    assert json.loads(json.dumps(job["pod_terminations"])) == job["pod_terminations"]
    assert datetime.fromisoformat(job["pod_terminations"]["pods"][0]["ended_at"]).tzinfo == UTC
