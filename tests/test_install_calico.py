"""`.github/scripts/install_calico.py`: the pinned Calico release in a kind cluster.

Covered here, with curl and kubectl replaced by a fake that records each
command: the pinned manifest is downloaded with curl's retries, checked against
`CALICO_SHA256`, applied and waited for; a rollout that is ready on a later
attempt passes after a re-apply and a pause; one that never becomes ready fails
after every diagnostic; a manifest that does not match its checksum, or a
failed download, never reaches kubectl; missing pins are refused before
anything is downloaded; and the manifest lands in RUNNER_TEMP, else TMPDIR,
else /tmp.
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests._ci_scripts import load_ci_script

calico = load_ci_script("install_calico")
MANIFEST = b"kind: DaemonSet\n"
CHECKSUM = hashlib.sha256(MANIFEST).hexdigest()


class FakeCluster:
    """curl and kubectl: what each command answers, and every command run."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.ready_on_attempt = 1
        self.download_fails = False
        self.body = MANIFEST
        self.rollouts = 0

    def run(self, command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.commands.append(list(command))
        if command[0] == "curl":
            if self.download_fails:
                return subprocess.CompletedProcess(command, 22)
            Path(command[command.index("--output") + 1]).write_bytes(self.body)
            return subprocess.CompletedProcess(command, 0)
        if command[3:5] == ["rollout", "status"]:
            if command[5] == "daemonset/calico-node":
                self.rollouts += 1
            return subprocess.CompletedProcess(
                command, 0 if self.rollouts >= self.ready_on_attempt else 1
            )
        if command[3:5] == ["get", "events"]:
            return subprocess.CompletedProcess(
                command, 0, "".join(f"event {n}\n" for n in range(60)), ""
            )
        return subprocess.CompletedProcess(command, 0, "", "")


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch) -> FakeCluster:
    fake = FakeCluster()
    monkeypatch.setattr(calico.subprocess, "run", fake.run)
    monkeypatch.setattr(calico.time, "sleep", lambda _seconds: None)
    return fake


def _environment(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {
        "CALICO_VERSION": "v3.33.1",
        "CALICO_SHA256": CHECKSUM,
        "RUNNER_TEMP": str(tmp_path),
        "CALICO_RETRY_DELAY_SECONDS": "0",
        **extra,
    }


def _kubectl(cluster: FakeCluster) -> list[list[str]]:
    return [command for command in cluster.commands if command[0] == "kubectl"]


def test_the_pinned_manifest_is_downloaded_verified_applied_and_waited_for(
    tmp_path: Path, cluster: FakeCluster, capsys: pytest.CaptureFixture[str]
) -> None:
    assert calico.main(_environment(tmp_path)) == 0
    curl = cluster.commands[0]
    assert curl[0] == "curl" and "--retry-all-errors" in curl and "--remove-on-error" in curl
    assert curl[-1] == (
        "https://raw.githubusercontent.com/projectcalico/calico/v3.33.1/manifests/calico.yaml"
    )
    manifest = str(tmp_path / "calico.yaml")
    assert _kubectl(cluster) == [
        ["kubectl", "apply", "-f", manifest],
        ["kubectl", "apply", "-f", manifest],
        [
            "kubectl",
            "-n",
            "kube-system",
            "rollout",
            "status",
            "daemonset/calico-node",
            "--timeout=4m",
        ],
        [
            "kubectl",
            "-n",
            "kube-system",
            "rollout",
            "status",
            "deployment/calico-kube-controllers",
            "--timeout=2m",
        ],
    ]
    output = capsys.readouterr().out
    assert f"{manifest}: OK" in output and "Calico is ready." in output


def test_a_rollout_ready_on_a_later_attempt_passes_after_a_re_apply(
    tmp_path: Path, cluster: FakeCluster, capsys: pytest.CaptureFixture[str]
) -> None:
    cluster.ready_on_attempt = 2
    assert calico.main(_environment(tmp_path)) == 0
    applies = [command for command in _kubectl(cluster) if command[1] == "apply"]
    assert len(applies) == 3
    output = capsys.readouterr().out
    assert "Calico not ready on attempt 1/3." in output and "Retrying in 0s..." in output


def test_a_rollout_that_never_becomes_ready_fails_with_every_diagnostic(
    tmp_path: Path, cluster: FakeCluster, capsys: pytest.CaptureFixture[str]
) -> None:
    cluster.ready_on_attempt = 99
    assert calico.main(_environment(tmp_path, CALICO_ROLLOUT_ATTEMPTS="2")) == 1
    output = capsys.readouterr().out
    assert "::error::Calico did not become ready after 2 attempts." in output
    assert ["kubectl", "-n", "kube-system", "get", "pods", "-o", "wide"] in cluster.commands
    assert ["kubectl", "-n", "kube-system", "describe", "daemonset/calico-node"] in cluster.commands
    assert "event 59" in output and "event 9\n" not in output
    assert output.count("Retrying in") == 1


@pytest.mark.parametrize("failure", ["checksum", "download"])
def test_a_manifest_that_cannot_be_trusted_never_reaches_kubectl(
    tmp_path: Path, cluster: FakeCluster, failure: str
) -> None:
    if failure == "checksum":
        cluster.body = b"tampered\n"
    else:
        cluster.download_fails = True
    with pytest.raises(SystemExit, match=r"does not match|could not download"):
        calico.main(_environment(tmp_path))
    assert _kubectl(cluster) == []


def test_a_failed_first_apply_fails_the_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeCluster()

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = fake.run(command, **kwargs)
        return subprocess.CompletedProcess(command, 1) if command[1:2] == ["apply"] else result

    monkeypatch.setattr(calico.subprocess, "run", run)
    assert calico.main(_environment(tmp_path)) == 1


@pytest.mark.parametrize("missing", ["CALICO_VERSION", "CALICO_SHA256"])
def test_missing_pins_are_refused_before_anything_is_downloaded(
    tmp_path: Path, cluster: FakeCluster, missing: str
) -> None:
    environment = _environment(tmp_path)
    del environment[missing]
    with pytest.raises(SystemExit, match=missing):
        calico.main(environment)
    assert cluster.commands == []


@pytest.mark.parametrize(
    ("variables", "directory"),
    [({"RUNNER_TEMP": ""}, "tmpdir"), ({"RUNNER_TEMP": "", "TMPDIR": ""}, None)],
    ids=("tmpdir", "slash-tmp"),
)
def test_without_runner_temp_the_manifest_lands_in_tmpdir_then_tmp(
    tmp_path: Path, cluster: FakeCluster, variables: dict[str, str], directory: str | None
) -> None:
    environment = {**_environment(tmp_path), "TMPDIR": str(tmp_path / "tmpdir"), **variables}
    (tmp_path / "tmpdir").mkdir()
    calico.main(environment)
    output = cluster.commands[0][cluster.commands[0].index("--output") + 1]
    assert output == (str(tmp_path / "tmpdir" / "calico.yaml") if directory else "/tmp/calico.yaml")


def test_the_environment_defaults_to_the_process_environment(
    tmp_path: Path, cluster: FakeCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in _environment(tmp_path).items():
        monkeypatch.setenv(name, value)
    assert calico.main() == 0
