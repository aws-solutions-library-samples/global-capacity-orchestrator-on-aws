"""`cli/cluster_ui.py`, the plumbing behind `gco gitops` and `gco crossplane`:
cdk.json and charts.yaml reads (missing, invalid, odd shapes), manifest parsing
around bare structural tokens, kubectl `--server` / `--tls-server-name` flags,
the Secret read (list-form argv, validated names, missing kubectl, timeouts,
failures carrying stderr, a missing key never leaking other values), the
background port-forward against a real stand-in kubectl (ready only at
kubectl's own `Forwarding from 127.0.0.1:PORT` line; a port another process
listens on refused before kubectl starts, as are an IPv6-only listener, an exit
before the line with kubectl's error or exit code; the terminate-then-kill
cleanup, also when the body fails), the foreground port-forward (announced only
once a real stand-in kubectl reports its listener; exits before it, deadlines,
Ctrl-C and later failures reported, the process always stopped), the Playwright
capture against a fake `playwright.sync_api` (cookies, full page, browser
closed on failure, install hint), and the shared tunnel options.

Everything here runs without a cluster: kubectl, the port-forward process and
Playwright are replaced by fakes, and the one real socket test binds an
ephemeral loopback port. The argv builders and the Secret read are the
security-relevant seams (list-form argv, validated names, the Secret value
never in an error message), so they are pinned exactly.
"""

from __future__ import annotations

import base64
import json
import socket
import subprocess
import sys
import time
import types
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import click
import pytest
from click.testing import CliRunner

from cli import cluster_ui

# ─── cdk.json and charts.yaml reads ──────────────────────────────────────────


class TestLoadCdkContext:
    def test_reads_the_context_object(self, tmp_path: Path) -> None:
        path = tmp_path / "cdk.json"
        path.write_text(json.dumps({"app": "x", "context": {"project_name": "p"}}))
        assert cluster_ui.load_cdk_context(path) == {"project_name": "p"}

    def test_defaults_to_the_working_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "cdk.json").write_text(json.dumps({"context": {"helm": {}}}))
        monkeypatch.chdir(tmp_path)
        assert cluster_ui.load_cdk_context() == {"helm": {}}

    def test_missing_file_is_named(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError, match=r"cdk\.json not found"):
            cluster_ui.load_cdk_context(tmp_path / "cdk.json")

    def test_invalid_json_is_named(self, tmp_path: Path) -> None:
        path = tmp_path / "cdk.json"
        path.write_text("{not json")
        with pytest.raises(RuntimeError, match="is not valid JSON"):
            cluster_ui.load_cdk_context(path)

    @pytest.mark.parametrize("document", [[], {"context": []}, {"app": "x"}])
    def test_documents_without_a_context_object_read_empty(
        self, tmp_path: Path, document: object
    ) -> None:
        path = tmp_path / "cdk.json"
        path.write_text(json.dumps(document))
        assert cluster_ui.load_cdk_context(path) == {}


class TestRegionalRegions:
    def test_lists_the_regional_entries(self) -> None:
        context = {"deployment_regions": {"regional": ["us-east-1", "us-west-2"]}}
        assert cluster_ui.regional_regions(context) == ["us-east-1", "us-west-2"]

    @pytest.mark.parametrize(
        "context",
        [{}, {"deployment_regions": []}, {"deployment_regions": {"regional": "us-east-1"}}],
    )
    def test_odd_shapes_read_empty(self, context: dict[str, Any]) -> None:
        assert cluster_ui.regional_regions(context) == []


class TestChartEntry:
    def test_reads_the_shipped_pins(self) -> None:
        entry = cluster_ui.chart_entry("argocd")
        assert entry is not None
        assert entry["name"] == "argocd"
        assert entry["chart"] == "argo-cd"
        assert entry["namespace"] == "argocd"
        assert entry["repo_url"] == "https://argoproj.github.io/argo-helm"
        assert entry["version"]

    def test_missing_fields_fall_back(self, tmp_path: Path) -> None:
        path = tmp_path / "charts.yaml"
        path.write_text("charts:\n  bare: {}\n")
        assert cluster_ui.chart_entry("bare", path) == {
            "name": "bare",
            "chart": "bare",
            "version": "",
            "namespace": "",
            "repo_url": "",
        }

    @pytest.mark.parametrize(
        "text", ["", "charts: []\n", "charts:\n  other: {}\n", "charts:\n  x: 3\n"]
    )
    def test_absent_entries_read_none(self, tmp_path: Path, text: str) -> None:
        path = tmp_path / "charts.yaml"
        path.write_text(text)
        assert cluster_ui.chart_entry("x", path) is None

    def test_unreadable_or_invalid_files_read_none(self, tmp_path: Path) -> None:
        assert cluster_ui.chart_entry("x", tmp_path / "missing.yaml") is None
        bad = tmp_path / "bad.yaml"
        bad.write_text("charts: [unclosed\n")
        assert cluster_ui.chart_entry("x", bad) is None


class TestManifestDocuments:
    def test_structural_tokens_parse_and_quoted_tokens_stay(self, tmp_path: Path) -> None:
        (tmp_path / "m.yaml").write_text(
            "---\n"
            "kind: AppProject\n"
            "metadata:\n"
            '  labels: {enabled: "{{ARGOCD_ENABLED}}"}\n'
            "spec:\n"
            "  sourceRepos: {{ARGOCD_SOURCE_REPOS}}\n"
            "---\n"
            "# a comment-only document\n"
            "---\n"
            "- not-a-mapping\n"
        )
        documents = cluster_ui.manifest_documents("m.yaml", tmp_path)
        assert documents == [
            {
                "kind": "AppProject",
                "metadata": {"labels": {"enabled": "{{ARGOCD_ENABLED}}"}},
                "spec": {"sourceRepos": None},
            }
        ]

    def test_missing_manifest_reads_empty(self, tmp_path: Path) -> None:
        assert cluster_ui.manifest_documents("absent.yaml", tmp_path) == []

    def test_shipped_manifests_parse(self) -> None:
        kinds = {
            doc["kind"] for doc in cluster_ui.manifest_documents("post-helm-argocd-access.yaml")
        }
        assert kinds == {"Role", "RoleBinding", "AppProject"}


# ─── kubectl ─────────────────────────────────────────────────────────────────


class TestKubectlServerFlags:
    def test_no_tunnel_means_no_flags(self) -> None:
        assert cluster_ui.kubectl_server_flags(None, None) == []

    def test_tunnel_flags(self) -> None:
        assert cluster_ui.kubectl_server_flags(
            "https://127.0.0.1:8443", "abc.gr7.us-east-1.eks.amazonaws.com"
        ) == [
            "--server",
            "https://127.0.0.1:8443",
            "--tls-server-name",
            "abc.gr7.us-east-1.eks.amazonaws.com",
        ]

    def test_rejects_a_non_https_server(self) -> None:
        with pytest.raises(ValueError, match="must start with https://"):
            cluster_ui.kubectl_server_flags("http://127.0.0.1:8443", None)

    @pytest.mark.parametrize("name", ["evil host;rm", "abc.eks.amazonaws.com\n", "", "a" * 256])
    def test_rejects_an_odd_tls_server_name(self, name: str) -> None:
        with pytest.raises(ValueError, match="Invalid --tls-server-name"):
            cluster_ui.kubectl_server_flags(None, name)


class _Completed:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class TestReadSecretKey:
    @staticmethod
    def _secret(**data: str) -> str:
        return json.dumps(
            {
                "data": {
                    key: base64.b64encode(value.encode()).decode() for key, value in data.items()
                }
            }
        )

    def test_decodes_the_key_with_a_list_form_argv(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs: Any) -> _Completed:
            calls.append(cmd)
            assert kwargs["check"] is False and kwargs["timeout"] == 60
            return _Completed(stdout=self._secret(password="s3cret"))

        monkeypatch.setattr(cluster_ui.subprocess, "run", fake_run)
        value = cluster_ui.read_secret_key(
            "argocd",
            "argocd-initial-admin-secret",
            "password",
            server="https://127.0.0.1:8443",
            tls_server_name="abc.eks.amazonaws.com",
            context="arn:aws:eks:us-east-1:123456789012:cluster/gco-us-east-1",
        )
        assert value == "s3cret"
        assert calls == [
            [
                "kubectl",
                "get",
                "secret",
                "argocd-initial-admin-secret",
                "-n",
                "argocd",
                "-o",
                "json",
                "--server",
                "https://127.0.0.1:8443",
                "--tls-server-name",
                "abc.eks.amazonaws.com",
                "--context=arn:aws:eks:us-east-1:123456789012:cluster/gco-us-east-1",
            ]
        ]

    @pytest.mark.parametrize(
        ("namespace", "name", "label"),
        [
            ("Bad_NS", "ok", "namespace"),
            ("ok", "a;b", "Secret name"),
            # ``$`` also matches before a final newline; the check is a fullmatch.
            ("argocd\n", "ok", "namespace"),
            ("ok", "argocd-initial-admin-secret\n", "Secret name"),
        ],
    )
    def test_rejects_invalid_names(self, namespace: str, name: str, label: str) -> None:
        with pytest.raises(ValueError, match=f"Invalid {label}"):
            cluster_ui.read_secret_key(namespace, name, "k")

    def test_missing_kubectl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_run(*_a: Any, **_k: Any) -> _Completed:
            raise FileNotFoundError("kubectl")

        monkeypatch.setattr(cluster_ui.subprocess, "run", fake_run)
        with pytest.raises(RuntimeError, match="kubectl not found"):
            cluster_ui.read_secret_key("argocd", "s", "k")

    def test_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_run(*_a: Any, **_k: Any) -> _Completed:
            raise subprocess.TimeoutExpired("kubectl", 60)

        monkeypatch.setattr(cluster_ui.subprocess, "run", fake_run)
        with pytest.raises(RuntimeError, match="Timed out reading Secret argocd/s"):
            cluster_ui.read_secret_key("argocd", "s", "k")

    def test_kubectl_failure_carries_stderr(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            cluster_ui.subprocess,
            "run",
            lambda *_a, **_k: _Completed(
                returncode=1, stderr='Error from server (NotFound): secrets "s" not found\n'
            ),
        )
        with pytest.raises(RuntimeError, match=r"Failed to read Secret argocd/s: .*\(NotFound\)"):
            cluster_ui.read_secret_key("argocd", "s", "k")

    def test_kubectl_failure_without_stderr(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            cluster_ui.subprocess, "run", lambda *_a, **_k: _Completed(returncode=1, stderr=None)
        )
        with pytest.raises(RuntimeError, match=r"Failed to read Secret argocd/s: $"):
            cluster_ui.read_secret_key("argocd", "s", "k")

    @pytest.mark.parametrize("stdout", ["", "{}", '{"data": null}', '{"data": {"other": "eA=="}}'])
    def test_missing_key_never_leaks_other_values(
        self, monkeypatch: pytest.MonkeyPatch, stdout: str
    ) -> None:
        monkeypatch.setattr(
            cluster_ui.subprocess, "run", lambda *_a, **_k: _Completed(stdout=stdout)
        )
        with pytest.raises(RuntimeError, match="has no 'password' key") as excinfo:
            cluster_ui.read_secret_key("argocd", "s", "password")
        assert "eA==" not in str(excinfo.value)


class TestExecPortForward:
    """The foreground forward announces nothing until kubectl's listener is up.

    The stand-in kubectl is this interpreter running a script, so the pipe,
    the output relay and process cleanup are all real.
    """

    PORT = 18080

    @staticmethod
    def _stand_in(script: str) -> list[str]:
        return [sys.executable, "-c", script]

    @staticmethod
    def _record_popen(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen[bytes]]:
        started: list[subprocess.Popen[bytes]] = []
        real_popen = subprocess.Popen

        def popen(cmd: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
            process = real_popen(cmd, **kwargs)
            started.append(process)
            return process

        monkeypatch.setattr(cluster_ui.subprocess, "Popen", popen)
        return started

    def test_announces_once_kubectl_reports_the_listener(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        script = (
            "import time\n"
            f"print('Forwarding from 127.0.0.1:{self.PORT} -> 80', flush=True)\n"
            f"print('Forwarding from [::1]:{self.PORT} -> 80', flush=True)\n"
            "time.sleep(0.2)\n"
            f"print('Handling connection for {self.PORT}', flush=True)\n"
        )
        ready: list[str] = []
        cluster_ui.exec_port_forward(
            self._stand_in(script), self.PORT, on_ready=lambda: ready.append("ready")
        )
        assert ready == ["ready"]
        out = capsys.readouterr().out
        # kubectl's own lines still reach the terminal.
        assert f"Forwarding from 127.0.0.1:{self.PORT} -> 80" in out
        assert f"Handling connection for {self.PORT}" in out

    def test_an_exit_before_the_listener_fails_without_announcing(self) -> None:
        script = "import sys\nsys.stderr.write('dial tcp: i/o timeout\\n')\nsys.exit(1)\n"
        ready: list[str] = []
        with pytest.raises(
            RuntimeError, match=rf"exited with code 1 before localhost:{self.PORT} was listening"
        ):
            cluster_ui.exec_port_forward(
                self._stand_in(script), self.PORT, on_ready=lambda: ready.append("ready")
            )
        assert ready == []

    def test_a_listener_on_another_port_does_not_count(self) -> None:
        script = "print('Forwarding from 127.0.0.1:9999 -> 80', flush=True)\n"
        with pytest.raises(RuntimeError, match="exited with code 0 before"):
            cluster_ui.exec_port_forward(self._stand_in(script), self.PORT)

    def test_a_failure_after_the_listener_is_reported(self) -> None:
        script = (
            "import sys, time\n"
            f"print('Forwarding from 127.0.0.1:{self.PORT} -> 80', flush=True)\n"
            "time.sleep(0.3)\n"
            "sys.exit(3)\n"
        )
        ready: list[str] = []
        with pytest.raises(RuntimeError, match=r"exited with code 3\."):
            cluster_ui.exec_port_forward(
                self._stand_in(script), self.PORT, on_ready=lambda: ready.append("ready")
            )
        assert ready == ["ready"]

    def test_the_deadline_stops_a_silent_kubectl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        started = self._record_popen(monkeypatch)
        with pytest.raises(RuntimeError, match=rf"did not open localhost:{self.PORT} within 0.3s"):
            cluster_ui.exec_port_forward(
                self._stand_in("import time\ntime.sleep(30)\n"), self.PORT, ready_timeout=0.3
            )
        assert started[0].poll() is not None

    def test_ctrl_c_stops_kubectl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        started = self._record_popen(monkeypatch)
        script = (
            "import time\n"
            f"print('Forwarding from 127.0.0.1:{self.PORT} -> 80', flush=True)\n"
            "time.sleep(30)\n"
        )

        def interrupt() -> None:
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            cluster_ui.exec_port_forward(self._stand_in(script), self.PORT, on_ready=interrupt)
        assert started[0].poll() is not None

    def test_a_listener_line_still_in_the_pipe_at_exit_counts(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """kubectl's exit is seen first; the relay then delivers its listener line."""

        def delayed_output() -> Iterator[bytes]:
            time.sleep(0.3)
            yield f"Forwarding from 127.0.0.1:{self.PORT} -> 80\r\n".encode()

        process = _FakeProcess(exited=0)
        process.stdout = delayed_output()  # type: ignore[attr-defined]
        monkeypatch.setattr(cluster_ui, "_READY_POLL_SECONDS", 0.01)
        monkeypatch.setattr(cluster_ui.subprocess, "Popen", lambda cmd, **kw: process)
        cluster_ui.exec_port_forward(["kubectl", "port-forward"], self.PORT)
        assert process.events == ["wait:None"]
        assert capsys.readouterr().out == f"Forwarding from 127.0.0.1:{self.PORT} -> 80\n"


# ─── Port readiness and the background port-forward ──────────────────────────


class _FakeProcess:
    def __init__(
        self,
        *,
        exited: int | None = None,
        stderr: bytes | None = b"",
        hang_on_wait: bool = False,
    ) -> None:
        self.returncode = exited
        self.stderr = None if stderr is None else types.SimpleNamespace(read=lambda: stderr)
        self._hang = hang_on_wait
        self.events: list[str] = []

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.events.append("terminate")

    def kill(self) -> None:
        self.events.append("kill")
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        self.events.append(f"wait:{timeout}")
        if self._hang and "kill" not in self.events:
            raise subprocess.TimeoutExpired("kubectl", timeout or 0)
        self.returncode = self.returncode if self.returncode is not None else -15
        return self.returncode


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class TestBackgroundPortForward:
    """The background forward trusts only kubectl's own IPv4 listener line.

    The stand-in kubectl is this interpreter running a script, as above, so the
    pipe, the reader and process cleanup are real.
    """

    @staticmethod
    def _stand_in(script: str) -> list[str]:
        return [sys.executable, "-c", script]

    def test_yields_once_kubectl_reports_its_ipv4_listener(self) -> None:
        port = _free_port()
        script = (
            "import time\n"
            f"print('Forwarding from 127.0.0.1:{port} -> 8080', flush=True)\n"
            f"print('Forwarding from [::1]:{port} -> 8080', flush=True)\n"
            "time.sleep(30)\n"
        )
        with cluster_ui.background_port_forward(self._stand_in(script), port) as process:
            assert process.poll() is None
        assert process.poll() is not None

    def test_a_port_another_process_listens_on_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The screenshot command would POST the Argo CD admin password to it."""

        def popen(*_a: Any, **_k: Any) -> None:
            raise AssertionError("kubectl must not start on a port another process holds")

        monkeypatch.setattr(cluster_ui.subprocess, "Popen", popen)
        with socket.socket() as foreign:
            foreign.bind(("127.0.0.1", 0))
            foreign.listen()
            port = foreign.getsockname()[1]
            with (
                pytest.raises(RuntimeError, match=rf"already listens on 127\.0\.0\.1:{port}"),
                cluster_ui.background_port_forward(["kubectl"], port),
            ):
                pytest.fail("body must not run")  # pragma: no cover

    def test_a_listener_kubectl_reports_only_on_ipv6_does_not_count(self) -> None:
        port = _free_port()
        script = (
            "import time\n"
            f"print('Forwarding from [::1]:{port} -> 8080', flush=True)\n"
            "time.sleep(30)\n"
        )
        with (
            pytest.raises(RuntimeError, match=rf"did not report a listener on 127\.0\.0\.1:{port}"),
            cluster_ui.background_port_forward(self._stand_in(script), port, timeout=0.5),
        ):
            pytest.fail("body must not run")  # pragma: no cover

    def test_an_exit_before_the_listener_carries_kubectls_error(self) -> None:
        port = _free_port()
        script = "import sys\nsys.stderr.write('error: unable to forward port\\n')\nsys.exit(1)\n"
        with (
            pytest.raises(RuntimeError, match="was ready: error: unable to forward port"),
            cluster_ui.background_port_forward(self._stand_in(script), port),
        ):
            pytest.fail("body must not run")  # pragma: no cover

    def test_a_silent_exit_reports_the_code(self) -> None:
        port = _free_port()
        with (
            pytest.raises(RuntimeError, match="was ready: exit code 3"),
            cluster_ui.background_port_forward(self._stand_in("raise SystemExit(3)"), port),
        ):
            pytest.fail("body must not run")  # pragma: no cover

    def test_a_listener_line_still_in_the_pipe_at_exit_counts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        port = _free_port()

        def delayed_output() -> Iterator[bytes]:
            time.sleep(0.3)
            yield f"Forwarding from 127.0.0.1:{port} -> 8080\n".encode()

        process = _FakeProcess(exited=0)
        process.stdout = delayed_output()  # type: ignore[attr-defined]
        monkeypatch.setattr(cluster_ui, "_READY_POLL_SECONDS", 0.01)
        monkeypatch.setattr(cluster_ui.subprocess, "Popen", lambda cmd, **kw: process)
        with cluster_ui.background_port_forward(["kubectl", "port-forward"], port) as proc:
            assert proc is process
        assert process.events == []

    def test_kills_a_process_that_ignores_terminate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        port = _free_port()
        process = _FakeProcess(hang_on_wait=True)
        process.stdout = iter([f"Forwarding from 127.0.0.1:{port} -> 8080\n".encode()])  # type: ignore[attr-defined]
        launched: list[tuple[list[str], dict[str, Any]]] = []

        def popen(cmd: list[str], **kwargs: Any) -> _FakeProcess:
            launched.append((cmd, kwargs))
            return process

        monkeypatch.setattr(cluster_ui.subprocess, "Popen", popen)
        with cluster_ui.background_port_forward(("kubectl", "port-forward"), port, timeout=3):
            pass
        assert launched == [
            (
                ["kubectl", "port-forward"],
                {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT},
            )
        ]
        assert process.events == ["terminate", "wait:5", "kill", "wait:5"]

    def test_a_failing_body_still_stops_kubectl(self) -> None:
        port = _free_port()
        script = (
            "import time\n"
            f"print('Forwarding from 127.0.0.1:{port} -> 8080', flush=True)\n"
            "time.sleep(30)\n"
        )
        with (
            pytest.raises(RuntimeError, match="capture failed"),
            cluster_ui.background_port_forward(self._stand_in(script), port) as process,
        ):
            raise RuntimeError("capture failed")
        assert process.poll() is not None


# ─── Playwright capture ──────────────────────────────────────────────────────


@dataclass
class _Browser:
    calls: list[tuple[Any, ...]] = field(default_factory=list)


class _FakePage:
    def __init__(self, session: _Browser) -> None:
        self._session = session

    def goto(self, url: str, wait_until: str | None = None) -> None:
        self._session.calls.append(("goto", url, wait_until))

    def wait_for_timeout(self, timeout_ms: int) -> None:
        self._session.calls.append(("wait_for_timeout", timeout_ms))

    def screenshot(self, path: str, full_page: bool = False) -> None:
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\n")
        self._session.calls.append(("screenshot", path, full_page))


class _FakeContext:
    def __init__(self, session: _Browser) -> None:
        self._session = session

    def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
        self._session.calls.append(("add_cookies", cookies))

    def new_page(self) -> _FakePage:
        self._session.calls.append(("new_page",))
        return _FakePage(self._session)


class _FakeBrowserHandle:
    def __init__(self, session: _Browser) -> None:
        self._session = session

    def new_context(self, **kwargs: Any) -> _FakeContext:
        self._session.calls.append(("new_context", kwargs))
        return _FakeContext(self._session)

    def close(self) -> None:
        self._session.calls.append(("close",))


class _FakeChromium:
    def __init__(self, session: _Browser) -> None:
        self._session = session

    def launch(self, headless: bool = True) -> _FakeBrowserHandle:
        self._session.calls.append(("launch", headless))
        return _FakeBrowserHandle(self._session)


@pytest.fixture
def browser(monkeypatch: pytest.MonkeyPatch) -> _Browser:
    session = _Browser()

    @contextmanager
    def sync_playwright() -> Any:
        yield types.SimpleNamespace(chromium=_FakeChromium(session))

    module = types.ModuleType("playwright.sync_api")
    module.__dict__["sync_playwright"] = sync_playwright
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
    return session


class TestCapturePage:
    def test_captures_a_full_page_with_cookies(self, browser: _Browser, tmp_path: Path) -> None:
        output = tmp_path / "nested" / "shot.png"
        cookie = {"name": "argocd.token", "value": "t", "url": "http://localhost:8080"}
        written = cluster_ui.capture_page(
            "http://localhost:8080/applications",
            output,
            cookies=[cookie],
            headless=False,
            render_wait_ms=10,
        )
        assert written == output and output.read_bytes().startswith(b"\x89PNG")
        assert browser.calls == [
            ("launch", False),
            (
                "new_context",
                {
                    "viewport": {
                        "width": cluster_ui.VIEWPORT_WIDTH,
                        "height": cluster_ui.VIEWPORT_HEIGHT,
                    }
                },
            ),
            ("add_cookies", [cookie]),
            ("new_page",),
            ("goto", "http://localhost:8080/applications", "load"),
            ("wait_for_timeout", 10),
            ("screenshot", str(output), True),
            ("close",),
        ]

    def test_without_cookies_none_are_added(self, browser: _Browser, tmp_path: Path) -> None:
        cluster_ui.capture_page("http://localhost:3001/", tmp_path / "x.png")
        names = [call[0] for call in browser.calls]
        assert "add_cookies" not in names
        assert ("launch", True) in browser.calls
        assert ("wait_for_timeout", cluster_ui.RENDER_WAIT_MS) in browser.calls

    def test_the_browser_closes_when_the_capture_fails(
        self, browser: _Browser, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(self: _FakePage, url: str, wait_until: str | None = None) -> None:
            raise RuntimeError("net::ERR_CONNECTION_REFUSED")

        monkeypatch.setattr(_FakePage, "goto", boom)
        with pytest.raises(RuntimeError, match="ERR_CONNECTION_REFUSED"):
            cluster_ui.capture_page("http://localhost:1/", tmp_path / "x.png")
        assert browser.calls[-1] == ("close",)

    def test_without_playwright_the_install_hint_is_raised(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
        with pytest.raises(RuntimeError, match=r"pip install 'gco\[diagrams\]'"):
            cluster_ui.capture_page("http://localhost:1/", tmp_path / "x.png")


# ─── Shared click options ────────────────────────────────────────────────────


def test_tunnel_options_register_the_shared_flags() -> None:
    @click.command()
    @cluster_ui.tunnel_options
    def command(
        region: str | None, via_ssm: str | None, bastion_ttl_minutes: int, assume_yes: bool
    ) -> None:
        click.echo(json.dumps([region, via_ssm, bastion_ttl_minutes, assume_yes]))

    runner = CliRunner()
    defaults = runner.invoke(command, [])
    assert defaults.exit_code == 0, defaults.output
    assert json.loads(defaults.output) == [
        None,
        None,
        cluster_ui.DEFAULT_BASTION_TTL_MINUTES,
        False,
    ]
    given = runner.invoke(
        command, ["-r", "us-west-2", "--via-ssm", "auto", "--bastion-ttl-minutes", "30", "-y"]
    )
    assert json.loads(given.output) == ["us-west-2", "auto", 30, True]


def test_bastion_ttl_default_matches_the_ephemeral_bastion() -> None:
    from cli import ephemeral_bastion

    assert cluster_ui.DEFAULT_BASTION_TTL_MINUTES == ephemeral_bastion.DEFAULT_TTL_MINUTES
