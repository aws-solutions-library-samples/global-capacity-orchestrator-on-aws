"""`.github/scripts/use_pinned_npm.py` and `use_pinned_uv.py`: the npm and uv releases CI installs.

`use_pinned_npm.py` reads the exact `npm@X.Y.Z` a package.json declares in
`packageManager`, keeps an npm that already reports it, installs it globally
otherwise, and fails when the npm left behind reports another release.
`use_pinned_uv.py` reads `ARG UV_VERSION` from Dockerfile.cli, installs that
uv with the running interpreter's pip and fails unless `uv --version` reports
it. Covered here: each path through both, the default file names, refusals
before anything is installed, and that the committed files pin exactly.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests._ci_scripts import REPO_ROOT, load_ci_script

npm = load_ci_script("use_pinned_npm")
uv = load_ci_script("use_pinned_uv")


class FakeTool:
    """``npm`` or ``uv`` on PATH: the version it reports and the commands it was given."""

    def __init__(self, name: str, version: str | None) -> None:
        self.name = name
        self.version = version
        self.after_install: str | None = None
        self.commands: list[list[str]] = []

    def run(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.commands.append(list(command))
        if command[-1] == "--version" and command[0] == self.name:
            if self.version is None:
                raise FileNotFoundError(self.name)
            stdout = f"{self.version}\n" if self.name == "npm" else f"uv {self.version} (x)\n"
            return subprocess.CompletedProcess(command, 0, stdout, "")
        assert kwargs.get("check") is True
        self.version = self.after_install
        return subprocess.CompletedProcess(command, 0, "", "")


def _manifest(path: Path, package_manager: object) -> Path:
    path.write_text(json.dumps({"name": "x", "packageManager": package_manager}), encoding="utf-8")
    return path


class TestUsePinnedNpm:
    @pytest.fixture
    def tool(self, monkeypatch: pytest.MonkeyPatch) -> FakeTool:
        fake = FakeTool("npm", "12.2.3")
        monkeypatch.setattr(npm.subprocess, "run", fake.run)
        return fake

    def test_an_npm_that_already_matches_is_used_as_is(
        self, tmp_path: Path, tool: FakeTool, capsys: pytest.CaptureFixture[str]
    ) -> None:
        manifest = _manifest(tmp_path / "package.json", "npm@12.2.3")
        assert npm.main([str(manifest)]) == 0
        assert tool.commands == [["npm", "--version"], ["npm", "--version"]]
        assert capsys.readouterr().out == f"Using npm 12.2.3 declared by {manifest}\n"

    @pytest.mark.parametrize("before", ["11.0.0", None], ids=("another-npm", "no-npm"))
    def test_another_or_missing_npm_is_replaced_and_then_verified(
        self, tmp_path: Path, tool: FakeTool, before: str | None
    ) -> None:
        tool.version = before
        tool.after_install = "12.2.3"
        manifest = _manifest(tmp_path / "package.json", "npm@12.2.3")
        assert npm.main([str(manifest)]) == 0
        assert tool.commands[1] == [
            "npm",
            "install",
            "--global",
            "npm@12.2.3",
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
        ]

    def test_an_install_that_leaves_another_npm_is_a_failure(
        self, tmp_path: Path, tool: FakeTool, capsys: pytest.CaptureFixture[str]
    ) -> None:
        tool.version, tool.after_install = "11.0.0", "11.0.0"
        assert npm.main([str(_manifest(tmp_path / "package.json", "npm@12.2.3"))]) == 1
        assert "expected 12.2.3, found 11.0.0" in capsys.readouterr().err

    def test_an_npm_that_fails_to_report_counts_as_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, 1 if command[-1] == "--version" else 0)

        monkeypatch.setattr(npm.subprocess, "run", run)
        assert npm.main([str(_manifest(tmp_path / "package.json", "npm@12.2.3"))]) == 1
        assert "found nothing" in capsys.readouterr().err

    def test_the_manifest_defaults_to_package_json_here(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: FakeTool
    ) -> None:
        _manifest(tmp_path / "package.json", "npm@12.2.3")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(sys, "argv", ["use_pinned_npm.py"])
        assert npm.main() == 0

    def test_a_missing_manifest_is_refused(
        self, tmp_path: Path, tool: FakeTool, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert npm.main([str(tmp_path / "package.json")]) == 1
        assert "npm manifest not found" in capsys.readouterr().err
        assert tool.commands == []

    @pytest.mark.parametrize("declared", ["npm@^12.2.3", "npm@12", "pnpm@9.0.0", None, 12])
    def test_a_manifest_without_an_exact_npm_pin_is_refused(
        self,
        tmp_path: Path,
        tool: FakeTool,
        declared: object,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert npm.main([str(_manifest(tmp_path / "package.json", declared))]) == 1
        assert "must declare an exact npm version" in capsys.readouterr().err
        assert tool.commands == []

    def test_a_manifest_that_is_not_an_object_is_refused(self, tmp_path: Path) -> None:
        manifest = tmp_path / "package.json"
        manifest.write_text("[]", encoding="utf-8")
        with pytest.raises(ValueError, match="exact npm version"):
            npm.declared_npm(manifest)

    def test_every_committed_manifest_pins_npm_exactly(self) -> None:
        for manifest in (
            REPO_ROOT / "package.json",
            REPO_ROOT / "lambda/inference-streaming-proxy/package.json",
        ):
            assert npm.declared_npm(manifest)


class TestUsePinnedUv:
    @pytest.fixture
    def tool(self, monkeypatch: pytest.MonkeyPatch) -> FakeTool:
        fake = FakeTool("uv", None)
        fake.after_install = "0.9.3"
        monkeypatch.setattr(uv.subprocess, "run", fake.run)
        return fake

    def _dockerfile(self, path: Path, line: str = "ARG UV_VERSION=0.9.3") -> Path:
        path.write_text(f"FROM x\n{line}\nARG UV_VERSION=9.9.9\n", encoding="utf-8")
        return path

    def test_the_pinned_release_is_installed_then_verified(
        self, tmp_path: Path, tool: FakeTool, capsys: pytest.CaptureFixture[str]
    ) -> None:
        dockerfile = self._dockerfile(tmp_path / "Dockerfile.cli")
        assert uv.main([str(dockerfile)]) == 0
        assert tool.commands[0] == [sys.executable, "-m", "pip", "install", "uv==0.9.3"]
        assert capsys.readouterr().out == f"Using uv 0.9.3 pinned by {dockerfile}\n"

    @pytest.mark.parametrize("left_behind", ["0.8.0", None], ids=("another-uv", "no-uv"))
    def test_an_install_that_leaves_the_wrong_uv_is_a_failure(
        self,
        tmp_path: Path,
        tool: FakeTool,
        left_behind: str | None,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        tool.after_install = left_behind
        assert uv.main([str(self._dockerfile(tmp_path / "Dockerfile.cli"))]) == 1
        assert f"found {left_behind or 'nothing'}" in capsys.readouterr().err

    def test_a_uv_that_fails_to_report_counts_as_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, 2, "", "")

        monkeypatch.setattr(uv.subprocess, "run", run)
        assert uv.main([str(self._dockerfile(tmp_path / "Dockerfile.cli"))]) == 1
        assert "found nothing" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "line",
        ["ARG UV_VERSION=latest", "ARG UV_VERSION=", "ARG OTHER=1"],
        ids=("tag", "empty", "none"),
    )
    def test_a_dockerfile_without_an_exact_pin_is_refused_before_pip(
        self, tmp_path: Path, tool: FakeTool, line: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        dockerfile = tmp_path / "Dockerfile.cli"
        dockerfile.write_text(f"FROM x\n{line}\n", encoding="utf-8")
        assert uv.main([str(dockerfile)]) == 1
        assert "must pin an exact uv release" in capsys.readouterr().err
        assert tool.commands == []

    def test_the_first_pin_line_decides(self, tmp_path: Path) -> None:
        dockerfile = tmp_path / "Dockerfile.cli"
        dockerfile.write_text("ARG UV_VERSION=latest\nARG UV_VERSION=0.9.3\n", encoding="utf-8")
        with pytest.raises(ValueError, match="exact uv release"):
            uv.pinned_uv(dockerfile)

    def test_a_missing_dockerfile_is_refused(
        self, tmp_path: Path, tool: FakeTool, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert uv.main([str(tmp_path / "Dockerfile.cli")]) == 1
        assert "Dockerfile not found" in capsys.readouterr().err

    def test_the_dockerfile_defaults_to_dockerfile_cli_here_and_the_committed_one_pins_exactly(
        self, monkeypatch: pytest.MonkeyPatch, tool: FakeTool
    ) -> None:
        tool.after_install = uv.pinned_uv(REPO_ROOT / "Dockerfile.cli")
        monkeypatch.chdir(REPO_ROOT)
        monkeypatch.setattr(sys, "argv", ["use_pinned_uv.py"])
        assert uv.main() == 0
