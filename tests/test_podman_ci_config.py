"""`.github/scripts/podman_ci_config.py`: the two rootless podman configurations CI tries.

Covered here: a missing or unknown runtime is refused (exit 2) and writes
nothing; `crun` writes the cgroupfs manager, the file events logger and
`cgroups = "disabled"` under `$HOME/.config/containers`, creating the
directory, and pins no runtime; `runc` pins `runtime = "runc"` and never
disables cgroups, which podman rejects with runc; `runc` fails clearly when
runc is not installed; a second call replaces the first configuration; and the
script prints what it wrote and the runtime's version.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests._ci_scripts import load_ci_script

podman = load_ci_script("podman_ci_config")


@pytest.fixture
def runtimes(monkeypatch: pytest.MonkeyPatch) -> dict[str, str | None]:
    """Which runtimes are on PATH, and the version line each reports."""
    installed: dict[str, str | None] = {"crun": "crun version 1.23", "runc": "runc version 1.3.0"}
    monkeypatch.setattr(
        podman.shutil, "which", lambda name: f"/usr/bin/{name}" if installed.get(name) else None
    )

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        name = Path(command[0]).name
        return subprocess.CompletedProcess(command, 0, f"{installed[name]}\nmore\n", "")

    monkeypatch.setattr(podman.subprocess, "run", run)
    return installed


def _config(home: Path) -> Path:
    return home / ".config" / "containers" / "containers.conf"


@pytest.mark.parametrize(
    ("arguments", "code", "message"),
    [([], 2, "usage: podman_ci_config.py <crun|runc>"), (["kata"], 2, "unknown runtime 'kata'")],
)
def test_a_missing_or_unknown_runtime_is_refused_and_writes_nothing(
    tmp_path: Path,
    runtimes: dict[str, str | None],
    arguments: list[str],
    code: int,
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert podman.main(arguments, home=tmp_path) == code
    assert message in capsys.readouterr().err
    assert not _config(tmp_path).exists()


def test_crun_disables_cgroups_and_pins_no_runtime(
    tmp_path: Path, runtimes: dict[str, str | None], capsys: pytest.CaptureFixture[str]
) -> None:
    assert podman.main(["crun"], home=tmp_path) == 0
    assert _config(tmp_path).read_text(encoding="utf-8") == (
        '[engine]\ncgroup_manager = "cgroupfs"\nevents_logger = "file"\n\n'
        '[containers]\ncgroups = "disabled"\n'
    )
    output = capsys.readouterr().out
    assert output.startswith("--- containers.conf (crun) ---\n")
    assert output.endswith("crun version 1.23\n")


def test_runc_pins_runc_and_keeps_cgroups(
    tmp_path: Path, runtimes: dict[str, str | None], capsys: pytest.CaptureFixture[str]
) -> None:
    assert podman.main(["runc"], home=tmp_path) == 0
    written = _config(tmp_path).read_text(encoding="utf-8")
    assert 'runtime = "runc"' in written and "cgroups" not in written.split("[containers]")[1]
    assert 'cgroup_manager = "cgroupfs"' in written
    assert capsys.readouterr().out.endswith("runc version 1.3.0\n")


def test_runc_fails_clearly_when_it_is_not_installed(
    tmp_path: Path, runtimes: dict[str, str | None], capsys: pytest.CaptureFixture[str]
) -> None:
    runtimes["runc"] = None
    assert podman.main(["runc"], home=tmp_path) == 1
    assert "runc is not installed" in capsys.readouterr().err
    assert not _config(tmp_path).exists()


def test_crun_without_crun_on_path_still_writes_its_configuration(
    tmp_path: Path, runtimes: dict[str, str | None], capsys: pytest.CaptureFixture[str]
) -> None:
    runtimes["crun"] = None
    assert podman.main(["crun"], home=tmp_path) == 0
    assert capsys.readouterr().out.endswith('cgroups = "disabled"\n')


def test_a_second_call_replaces_the_first_configuration(
    tmp_path: Path, runtimes: dict[str, str | None]
) -> None:
    podman.main(["crun"], home=tmp_path)
    podman.main(["runc"], home=tmp_path)
    assert 'cgroups = "disabled"' not in _config(tmp_path).read_text(encoding="utf-8")


def test_the_defaults_are_the_command_line_and_the_home_directory(
    tmp_path: Path, runtimes: dict[str, str | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["podman_ci_config.py", "crun"])
    monkeypatch.setattr(podman.Path, "home", staticmethod(lambda: tmp_path))
    assert podman.main() == 0
    assert _config(tmp_path).is_file()
