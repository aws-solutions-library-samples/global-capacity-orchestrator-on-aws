"""`.github/scripts/functional_container_test.py` and `rie_smoke_test.py`: CI's container contracts.

Both drive `docker` and HTTP, which are faked here. For the functional test:
a healthy service passes every stage under the pod-equivalent constraints
(read-only root, tmpfs /tmp, uid 1000, no capabilities, no-new-privileges,
loopback port, env pairs, the kubeconfig mount); a service that exits during
startup or never serves fails with its logs; `--wait-path` picks the polled
endpoint; a probe with the wrong status or body fails and shows the body; a
failing exec command, a service that dies or degrades within `--min-uptime`,
and a shutdown status other than `--expect-stop-exit` fail; the container is
removed however the run ends; and bad arguments exit 2. For the RIE smoke
test: the designed error envelope passes; env pairs reach `docker run` and
the endpoint is polled until it answers; a container that exits first, an
endpoint that never answers and any other reply fail with the logs.
"""

from __future__ import annotations

import subprocess
from collections import deque
from typing import Any

import pytest

from tests._ci_scripts import load_ci_script

functional = load_ci_script("functional_container_test")
rie = load_ci_script("rie_smoke_test")


class FakeDocker:
    """The docker CLI: what each subcommand answers, and every command it was given."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.running: deque[bool] = deque()
        self.exec_status = 0
        self.stop_exit = "0"
        self.run_status = 0
        self.listed = "abc123\n"

    def run(self, command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert command[0] == "docker"
        self.commands.append(command[1:])
        verb = command[1]
        if verb == "inspect" and command[3] == "{{.State.Running}}":
            state = self.running.popleft() if len(self.running) > 1 else (self.running or [True])[0]
            return subprocess.CompletedProcess(command, 0, "true\n" if state else "false\n", "")
        if verb == "inspect":
            return subprocess.CompletedProcess(command, 0, f"{self.stop_exit}\n", "")
        if verb == "exec":
            return subprocess.CompletedProcess(command, self.exec_status, "", "")
        if verb == "run":
            return subprocess.CompletedProcess(command, self.run_status, "cid\n", "no such image")
        if verb == "ps":
            return subprocess.CompletedProcess(command, 0, self.listed, "")
        if verb == "logs":
            print("container log line")
        return subprocess.CompletedProcess(command, 0, "", "")

    def verbs(self) -> list[str]:
        return [command[0] for command in self.commands]


class Clock:
    """Monotonic time that advances by each sleep."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    fake = FakeDocker()
    monkeypatch.setattr(functional.subprocess, "run", fake.run)
    return fake


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    for module in (functional, rie):
        monkeypatch.setattr(module.time, "monotonic", fake.monotonic)
        monkeypatch.setattr(module.time, "sleep", fake.sleep)
    return fake


class FakeService:
    """The service's HTTP answers: path -> a queue of (status, body), the last one repeating."""

    def __init__(self) -> None:
        self.answers: dict[str, deque[tuple[int, str]]] = {"/healthz": deque([(200, "ok")])}
        self.gets: list[str] = []

    def get(self, url: str) -> tuple[int, str]:
        path = url.removeprefix("http://127.0.0.1:18080")
        self.gets.append(path)
        queue = self.answers.get(path, deque([(404, "not found")]))
        return queue.popleft() if len(queue) > 1 else queue[0]


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> FakeService:
    fake = FakeService()
    monkeypatch.setattr(functional, "http_get", fake.get)
    return fake


BASE = ["--image", "svc:ci", "--name", "svc-fn", "--host-port", "18080"]


class TestFunctionalContainerTest:
    def test_a_healthy_service_passes_every_stage_under_the_pod_constraints(
        self,
        docker: FakeDocker,
        service: FakeService,
        clock: Clock,
        tmp_path: Any,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        service.answers["/readyz"] = deque([(200, "ready")])
        service.answers["/inference/v1/models"] = deque([(503, "authentication not configured")])
        kubeconfig = tmp_path / "kubeconfig"
        code = functional.main(
            [
                *BASE,
                "--env",
                "A=1",
                "--kubeconfig",
                str(kubeconfig),
                "--probe",
                "/readyz=200",
                "--probe",
                "/inference/v1/models=503=authentication not configured",
                "--exec-python",
                "import time; time.sleep(0)",
                "--min-uptime",
                "5",
            ]
        )
        assert code == 0
        run = docker.commands[0]
        for flag in ("--read-only", "--cap-drop", "ALL", "no-new-privileges", "1000:1000"):
            assert flag in run, flag
        assert "/tmp:rw,size=64m,mode=1777" in run
        assert run[run.index("-p") + 1] == "127.0.0.1:18080:8080"
        assert run[run.index("-e") : run.index("-e") + 2] == ["-e", "A=1"]
        assert f"{kubeconfig}:/kubeconfig:ro" in run and "KUBECONFIG=/kubeconfig" in run
        assert run[-1] == "svc:ci"
        assert ["exec", "svc-fn", "python", "-c", "import time; time.sleep(0)"] in docker.commands
        assert ["stop", "-t", "30", "svc-fn"] in docker.commands
        assert docker.commands[-1] == ["rm", "-f", "svc-fn"]
        assert clock.sleeps == [5]
        output = capsys.readouterr().out
        assert (
            '/inference/v1/models -> 503 (body matches "authentication not configured") OK'
            in output
        )
        assert output.rstrip().endswith("svc-fn: functional container test PASSED")

    def test_a_service_that_exits_during_startup_fails_with_its_logs(
        self,
        docker: FakeDocker,
        service: FakeService,
        clock: Clock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        service.answers["/healthz"] = deque([(0, "")])
        docker.running = deque([False])
        assert functional.main(BASE) == 1
        output = capsys.readouterr().out
        assert "::error::svc-fn: container exited during startup (last /healthz code: 0)" in output
        assert "container log line" in output
        assert docker.commands[-1] == ["rm", "-f", "svc-fn"]

    def test_a_service_that_never_serves_within_the_boot_timeout_fails(
        self,
        docker: FakeDocker,
        service: FakeService,
        clock: Clock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        service.answers["/healthz"] = deque([(503, "starting")])
        assert functional.main([*BASE, "--boot-timeout", "6"]) == 1
        assert "/healthz never returned 200 within 6s (last: 503)" in capsys.readouterr().out
        assert clock.sleeps == [2.0, 2.0, 2.0]

    def test_the_wait_path_chooses_the_polled_endpoint(
        self, docker: FakeDocker, service: FakeService, clock: Clock
    ) -> None:
        service.answers["/livez"] = deque([(200, "")])
        assert functional.main([*BASE, "--wait-path", "/livez", "--container-port", "9000"]) == 0
        assert service.gets == ["/livez"]
        assert "127.0.0.1:18080:9000" in docker.commands[0]

    @pytest.mark.parametrize(
        ("probe", "message"),
        [
            ("/readyz=200", "GET /readyz: expected HTTP 200, got 503"),
            ("/readyz=503=ready", "GET /readyz: body does not contain 'ready'"),
        ],
        ids=("status", "body"),
    )
    def test_a_probe_with_the_wrong_status_or_body_fails_and_shows_the_body(
        self,
        docker: FakeDocker,
        service: FakeService,
        clock: Clock,
        probe: str,
        message: str,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        service.answers["/readyz"] = deque([(503, "warming up")])
        assert functional.main([*BASE, "--probe", probe]) == 1
        output = capsys.readouterr().out
        assert message in output and "response body: warming up" in output

    def test_an_exec_command_that_fails_in_the_container_fails_the_test(
        self,
        docker: FakeDocker,
        service: FakeService,
        clock: Clock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        docker.exec_status = 1
        assert functional.main([*BASE, "--exec-python", "raise SystemExit(1)"]) == 1
        assert "exec command failed in live container" in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("running", "health", "message"),
        [
            ([False], [(200, "")], "container died within 5s of becoming healthy"),
            ([True], [(200, ""), (503, "")], "/healthz degraded to 503 after 5s"),
        ],
        ids=("dies", "degrades"),
    )
    def test_a_service_that_dies_or_degrades_within_min_uptime_fails(
        self,
        docker: FakeDocker,
        service: FakeService,
        clock: Clock,
        running: list[bool],
        health: list[tuple[int, str]],
        message: str,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        docker.running = deque(running)
        service.answers["/healthz"] = deque(health)
        assert functional.main([*BASE, "--min-uptime", "5"]) == 1
        assert message in capsys.readouterr().out

    def test_the_shutdown_status_must_match_expect_stop_exit(
        self,
        docker: FakeDocker,
        service: FakeService,
        clock: Clock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        docker.stop_exit = "137"
        assert functional.main([*BASE, "--stop-timeout", "3"]) == 1
        assert "SIGTERM shutdown: expected exit 0, got 137" in capsys.readouterr().out
        assert ["stop", "-t", "3", "svc-fn"] in docker.commands
        docker.stop_exit = "143"
        assert functional.main([*BASE, "--expect-stop-exit", "143"]) == 0

    def test_a_failed_docker_run_fails_the_test(
        self,
        docker: FakeDocker,
        service: FakeService,
        clock: Clock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        docker.run_status = 125
        assert functional.main(BASE) == 1
        assert "docker run svc:ci failed" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "arguments",
        [
            ["--image", "x"],
            [*BASE, "--bogus", "1"],
            [*BASE, "--probe", "/healthz"],
            [*BASE, "--probe", "/x=abc"],
        ],
        ids=("missing-required", "unknown", "probe-without-status", "probe-status-not-a-number"),
    )
    def test_bad_arguments_exit_2_before_docker_runs(
        self, docker: FakeDocker, arguments: list[str]
    ) -> None:
        with pytest.raises(SystemExit) as raised:
            functional.main(arguments)
        assert raised.value.code == 2
        assert docker.commands == []


def test_http_get_reports_the_status_and_body_of_any_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import urllib.error

    class Response(io.BytesIO):
        status = 200

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *_exc: object) -> None:
            self.close()

    answers: deque[Any] = deque(
        [
            Response(b"ok"),
            urllib.error.HTTPError("u", 503, "x", {}, io.BytesIO(b"down")),  # type: ignore[arg-type]
            urllib.error.URLError("refused"),
        ]
    )

    def urlopen(*_args: Any, **_kwargs: Any) -> Any:
        answer = answers.popleft()
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(functional.urllib.request, "urlopen", urlopen)
    assert functional.http_get("http://127.0.0.1:1/") == (200, "ok")
    assert functional.http_get("http://127.0.0.1:1/") == (503, "down")
    assert functional.http_get("http://127.0.0.1:1/") == (0, "")


ENVELOPE = '{"errorType": "ValueError", "errorMessage": "Unsupported certificate manager event"}'
RIE_ARGS = [
    "--image",
    "lambda-img:ci",
    "--name",
    "lambda-rie",
    "--host-port",
    "19000",
    "--event",
    '{"RequestType": "CiSmoke"}',
    "--expect-error-type",
    "ValueError",
    "--expect-message-substring",
    "Unsupported certificate manager event",
]


class TestRieSmokeTest:
    @pytest.fixture
    def emulator(self, monkeypatch: pytest.MonkeyPatch, docker: FakeDocker) -> deque[str]:
        monkeypatch.setattr(rie.subprocess, "run", docker.run)
        replies: deque[str] = deque([ENVELOPE])

        def invoke(url: str, event: str) -> str:
            assert url == "http://127.0.0.1:19000/2015-03-31/functions/function/invocations"
            assert event == '{"RequestType": "CiSmoke"}'
            return replies.popleft() if len(replies) > 1 else replies[0]

        monkeypatch.setattr(rie, "invoke", invoke)
        return replies

    def test_the_designed_error_passes_and_the_container_is_removed(
        self,
        docker: FakeDocker,
        emulator: deque[str],
        clock: Clock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert rie.main(RIE_ARGS) == 0
        assert docker.verbs() == ["rm", "run", "rm"]
        run = docker.commands[1]
        assert run[run.index("--tmpfs") + 1] == "/tmp" and "--read-only" in run
        assert run[run.index("-p") + 1] == "19000:8080" and run[-1] == "lambda-img:ci"
        output = capsys.readouterr().out
        assert (
            "handler raised ValueError as designed: Unsupported certificate manager event" in output
        )

    def test_env_pairs_reach_docker_run_and_the_endpoint_is_polled_until_it_answers(
        self, docker: FakeDocker, emulator: deque[str], clock: Clock
    ) -> None:
        emulator.extendleft(["", ""])
        assert rie.main([*RIE_ARGS, "--env", "A=1", "--env", "B=2"]) == 0
        run = docker.commands[1]
        assert run[run.index("--env") : run.index("--env") + 4] == ["--env", "A=1", "--env", "B=2"]
        assert clock.sleeps == [2.0, 2.0]

    def test_a_container_that_exits_before_serving_fails_with_its_logs(
        self,
        docker: FakeDocker,
        emulator: deque[str],
        clock: Clock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        emulator[0] = ""
        docker.listed = ""
        assert rie.main(RIE_ARGS) == 1
        captured = capsys.readouterr()
        assert "container lambda-rie exited before serving an invocation" in captured.err
        assert "container log line" in captured.out
        assert docker.verbs()[-2:] == ["logs", "rm"]

    def test_an_endpoint_that_never_answers_fails_after_the_boot_timeout(
        self,
        docker: FakeDocker,
        emulator: deque[str],
        clock: Clock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        emulator[0] = ""
        assert rie.main([*RIE_ARGS, "--boot-timeout", "4"]) == 1
        assert "did not answer within 4s" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("reply", "message"),
        [
            ("not json", "RIE reply is not JSON"),
            ("[1]", "RIE reply is not an error envelope"),
            ('{"errorType": "KeyError", "errorMessage": "x"}', "expected errorType 'ValueError'"),
            (
                '{"errorType": "ValueError", "errorMessage": "other"}',
                "expected errorMessage to contain",
            ),
        ],
        ids=("not-json", "not-an-object", "another-error", "another-message"),
    )
    def test_any_other_reply_fails_with_the_logs(
        self,
        docker: FakeDocker,
        emulator: deque[str],
        clock: Clock,
        reply: str,
        message: str,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        emulator[0] = reply
        assert rie.main(RIE_ARGS) == 1
        assert message in capsys.readouterr().err
        assert "logs" in docker.verbs()

    def test_a_failed_docker_run_fails_the_smoke_test(
        self,
        docker: FakeDocker,
        emulator: deque[str],
        clock: Clock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        docker.run_status = 125
        assert rie.main(RIE_ARGS) == 1
        assert "docker run lambda-img:ci failed: no such image" in capsys.readouterr().err

    @pytest.mark.parametrize("missing", ["--event", "--expect-error-type", "--image"])
    def test_every_required_argument_is_checked(
        self, docker: FakeDocker, emulator: deque[str], missing: str
    ) -> None:
        arguments = list(RIE_ARGS)
        index = arguments.index(missing)
        del arguments[index : index + 2]
        with pytest.raises(SystemExit) as raised:
            rie.main(arguments)
        assert raised.value.code == 2
        assert docker.commands == []


def test_invoke_returns_any_answer_and_nothing_when_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import urllib.error

    class Response(io.BytesIO):
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *_exc: object) -> None:
            self.close()

    answers: deque[Any] = deque(
        [
            Response(b"{}"),
            urllib.error.HTTPError("u", 502, "x", {}, io.BytesIO(b"bad gateway")),  # type: ignore[arg-type]
            ConnectionResetError("reset"),
        ]
    )

    def urlopen(request: Any, **_kwargs: Any) -> Any:
        assert request.get_method() == "POST" and request.data == b"{}"
        answer = answers.popleft()
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(rie.urllib.request, "urlopen", urlopen)
    assert rie.invoke("http://127.0.0.1:1/", "{}") == "{}"
    assert rie.invoke("http://127.0.0.1:1/", "{}") == "bad gateway"
    assert rie.invoke("http://127.0.0.1:1/", "{}") == ""
