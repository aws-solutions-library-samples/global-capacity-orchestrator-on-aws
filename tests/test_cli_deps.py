"""Tests for ``gco deps scan`` (cli/commands/deps_cmd.py). `gco deps scan` —
the wrapper around the repository dependency scanner. Every subprocess is
faked: the full-scan path pins the `$GITHUB_OUTPUT` plumbing (private temp
file, `GITHUB_STEP_SUMMARY` stripped, `has_drift`/`scan_complete`/`report_path`
parsing), drift/clean/incomplete report handling (a clean report names the
held and cooling-down counts of the findings), the `-o json` envelope the
MCP tool passes through, `--report` file output, missing-tool warnings, and
scanner-failure surfacing; the `--nodepools-only` path covers offline
pass/findings counting, the credential-gated online check (current, drift, and
STS-skip), and operational-error mapping; plus the checkout guard: the
scanner runs in the working directory, which must be a GCO checkout's root
holding the scanner, even inside another git repository.

The scanner itself is a Python script with an end-to-end suite of its own
(tests/test_dependency_scan_driver.py); these tests pin the *wrapper*
contract: GITHUB_OUTPUT plumbing and parsing, report handling for drift /
clean / incomplete scans, the JSON envelope shape the MCP tool passes
through, the nodepools-only fast path (offline + online + credential skip),
and operational-failure surfacing. Every subprocess is faked — no network,
no scan.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import click
import pytest
import yaml
from click.testing import CliRunner

from cli.commands import deps_cmd
from cli.commands.deps_cmd import deps
from gco.cdk_json_paths import CHECKOUT_ROOT_FILES

REPO_ROOT = Path(__file__).resolve().parents[1]

#: The lookup itself; the autouse fixture below replaces it for every other test.
_REAL_REPO_ROOT = deps_cmd._repo_root

#: What a checkout's root must hold for the scan: its root files and the scanner.
_ROOT_FILES = (*CHECKOUT_ROOT_FILES, ".github/scripts/dependency_scan.py")


@pytest.fixture(autouse=True)
def _pin_repo_root(monkeypatch):
    """Scan this repository wherever a test runs; TestRepoRootGuard checks the real lookup."""
    monkeypatch.setattr(deps_cmd, "_repo_root", lambda: REPO_ROOT)


def _invoke(args, output_format: str = "table"):
    runner = CliRunner()
    return runner.invoke(
        deps,
        args,
        obj=SimpleNamespace(output_format=output_format),
        catch_exceptions=False,
    )


class _FakeScan:
    """Stand-in for ``subprocess.run`` that emulates the scanner script."""

    def __init__(
        self,
        *,
        has_drift: bool = True,
        scan_complete: bool = True,
        returncode: int = 0,
        report_body: str = "# Dependency Update Report\n\nfake drift\n",
        findings: str | None = '{"schema": "gco.dependency-scan.findings/1", "surfaces": []}',
    ) -> None:
        self.has_drift = has_drift
        self.scan_complete = scan_complete
        self.returncode = returncode
        self.report_body = report_body
        self.findings = findings
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        env = kwargs.get("env") or {}
        self.envs.append(env)
        if self.returncode != 0:
            return subprocess.CompletedProcess(argv, self.returncode, "", "boom")
        output_path = Path(env["GITHUB_OUTPUT"])
        lines = [
            f"has_drift={'true' if self.has_drift else 'false'}",
            f"scan_complete={'true' if self.scan_complete else 'false'}",
        ]
        if self.has_drift:
            report_path = output_path.parent / "report.md"
            report_path.write_text(self.report_body, encoding="utf-8")
            lines.append(f"report_path={report_path}")
        if self.findings is not None:
            findings_path = output_path.parent / "findings.json"
            findings_path.write_text(self.findings, encoding="utf-8")
            lines.append(f"findings_path={findings_path}")
        output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "scan log line\n", "")


class TestFullScan:
    def test_drift_report_reaches_stdout(self, monkeypatch):
        fake = _FakeScan(has_drift=True)
        monkeypatch.setattr(deps_cmd.subprocess, "run", fake)
        result = _invoke(["scan"])
        assert result.exit_code == 0
        assert "fake drift" in result.output
        # The scanner ran under this interpreter against the checked-in script.
        assert fake.calls[0][0] == sys.executable
        assert fake.calls[0][1].endswith("dependency_scan.py")

    def test_github_output_env_is_private_and_step_summary_stripped(self, monkeypatch):
        fake = _FakeScan()
        monkeypatch.setattr(deps_cmd.subprocess, "run", fake)
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", "/tmp/should-not-be-used")
        _invoke(["scan"])
        env = fake.envs[0]
        assert "GITHUB_OUTPUT" in env
        assert env["GITHUB_OUTPUT"] != "/tmp/should-not-be-used"
        assert "GITHUB_STEP_SUMMARY" not in env

    def test_clean_scan_synthesizes_up_to_date_report(self, monkeypatch):
        monkeypatch.setattr(deps_cmd.subprocess, "run", _FakeScan(has_drift=False))
        result = _invoke(["scan"])
        assert result.exit_code == 0
        assert "All dependencies are up to date." in result.output

    @pytest.mark.parametrize(
        ("surfaces", "scan_complete", "expected"),
        [
            (
                [
                    {"surface": "Python Packages", "held": [{"name": "a"}], "cooling_down": [{"name": "b"}, {"name": "c"}]},
                    {"surface": "Docker Images", "held": [{"image": "d"}]},
                ],
                True,
                "All dependencies are up to date, apart from 2 held update(s) and 2 release(s)"
                " cooling down. `gco -o json deps scan` lists them under each surface's `held`"
                " and `cooling_down`.",
            ),
            (
                [{"surface": "npm Packages", "held": [], "cooling_down": [{"package": "e"}]}],
                True,
                "All dependencies are up to date, apart from 1 release(s) cooling down.",
            ),
            (
                [{"surface": "Helm Charts", "held": [{"chart": "f"}]}],
                False,
                "See the scan log for skipped checks. Not counted as drift: 1 held update(s).",
            ),
            # What the document cannot say counts as nothing set aside.
            ([{"surface": "Helm Charts", "held": "f"}, "record"], True, "All dependencies are up to date.\n"),
            ("surfaces", True, "All dependencies are up to date.\n"),
        ],
        ids=["held and cooling down", "cooling down", "incomplete and held", "malformed rows", "malformed surfaces"],
    )  # fmt: skip
    def test_a_clean_scan_names_what_it_held_back_from_its_findings(
        self, monkeypatch, surfaces, scan_complete, expected
    ):
        """A scan with no drift can still hold rows back (the hold registry) or let
        releases cool down (the 7-day cooldown); it said only "All dependencies are
        up to date." until it named both counts, read from the findings document."""
        findings = json.dumps({"schema": "gco.dependency-scan.findings/1", "surfaces": surfaces})
        fake = _FakeScan(has_drift=False, scan_complete=scan_complete, findings=findings)
        monkeypatch.setattr(deps_cmd.subprocess, "run", fake)
        result = _invoke(["scan"])
        assert result.exit_code == 0
        assert expected in result.output
        payload = json.loads(_invoke(["scan"], output_format="json").stdout)
        assert expected in payload["report_markdown"]

    def test_incomplete_clean_scan_is_flagged_provisional(self, monkeypatch):
        monkeypatch.setattr(
            deps_cmd.subprocess,
            "run",
            _FakeScan(has_drift=False, scan_complete=False),
        )
        result = _invoke(["scan"])
        assert "provisional" in result.output

    def test_json_envelope_shape(self, monkeypatch):
        monkeypatch.setattr(deps_cmd.subprocess, "run", _FakeScan(has_drift=True))
        result = _invoke(["scan"], output_format="json")
        # Click's test Result.output mixes stderr warnings into stdout under
        # newer Click releases; the real CLI streams remain separate.
        payload = json.loads(result.stdout)
        assert payload["has_drift"] is True
        assert payload["scan_complete"] is True
        assert "fake drift" in payload["report_markdown"]
        # The scanner's findings document rides along, parsed.
        assert payload["findings"] == {
            "schema": "gco.dependency-scan.findings/1",
            "surfaces": [],
        }
        # JSON mode captures the log instead of streaming it.
        assert payload["log_tail"] == ["scan log line"]

    @pytest.mark.parametrize(
        "findings",
        [None, "not json at all"],
        ids=["no findings_path", "unreadable findings"],
    )
    def test_missing_or_malformed_findings_are_null_not_an_error(self, monkeypatch, findings):
        monkeypatch.setattr(deps_cmd.subprocess, "run", _FakeScan(findings=findings))
        result = _invoke(["scan"], output_format="json")
        assert result.exit_code == 0
        assert json.loads(result.stdout)["findings"] is None

    def test_report_option_writes_file(self, monkeypatch, tmp_path):
        monkeypatch.setattr(deps_cmd.subprocess, "run", _FakeScan(has_drift=True))
        target = tmp_path / "report.md"
        result = _invoke(["scan", "--report", str(target)])
        assert result.exit_code == 0
        assert "fake drift" in target.read_text(encoding="utf-8")
        assert "fake drift" not in result.output

    @pytest.mark.parametrize("output_format", ["json", "yaml"])
    def test_report_option_writes_file_in_machine_modes(self, monkeypatch, tmp_path, output_format):
        """--report was ignored with -o json: the envelope went to stdout and
        no file was written."""
        monkeypatch.setattr(deps_cmd.subprocess, "run", _FakeScan(has_drift=True))
        target = tmp_path / "report.md"

        result = _invoke(["scan", "--report", str(target)], output_format=output_format)

        assert result.exit_code == 0, result.output
        assert target.read_text(encoding="utf-8") == "# Dependency Update Report\n\nfake drift\n"
        assert f"report:        {target}" in result.stderr
        loader = json.loads if output_format == "json" else yaml.safe_load
        assert loader(result.stdout)["has_drift"] is True

    def test_yaml_is_a_machine_mode(self, monkeypatch):
        """-o yaml streamed the scanner log and printed the bare Markdown, which
        the root wrapped as {status: ok, output: ...}; it now gets the same
        envelope as -o json, rendered as YAML."""
        from cli.main import cli

        fake = _FakeScan(has_drift=True)
        captured: list[bool] = []

        def run(argv, **kwargs):
            captured.append(bool(kwargs.get("capture_output")))
            return fake(argv, **kwargs)

        monkeypatch.setattr(deps_cmd.subprocess, "run", run)

        result = CliRunner().invoke(cli, ["-o", "yaml", "deps", "scan"])

        assert result.exit_code == 0, result.output
        document = yaml.safe_load(result.stdout)
        assert set(document) == {
            "has_drift",
            "scan_complete",
            "report_markdown",
            "findings",
            "log_tail",
        }
        assert document["log_tail"] == ["scan log line"]
        assert captured == [True]

    def test_nodepools_only_yaml_envelope(self, monkeypatch):
        monkeypatch.setattr(deps_cmd, "_sts_identity_available", lambda: False)
        monkeypatch.setattr(deps_cmd.subprocess, "run", _FakeCatalogRuns())

        result = _invoke(["scan", "--nodepools-only"], output_format="yaml")

        assert result.exit_code == 0, result.output
        document = yaml.safe_load(result.stdout)
        assert document["nodepools_only"] is True
        assert document["online"]["status"] == "skipped"

    def test_scanner_failure_is_an_error(self, monkeypatch):
        monkeypatch.setattr(deps_cmd.subprocess, "run", _FakeScan(returncode=3))
        runner = CliRunner()
        result = runner.invoke(deps, ["scan"], obj=SimpleNamespace(output_format="table"))
        assert result.exit_code != 0
        assert "exited with status 3" in result.output

    def test_missing_tools_warn_but_do_not_fail(self, monkeypatch):
        monkeypatch.setattr(deps_cmd.subprocess, "run", _FakeScan(has_drift=False))
        monkeypatch.setattr(deps_cmd.shutil, "which", lambda tool: None)
        result = _invoke(["scan"])
        assert result.exit_code == 0
        assert "warning: missing tools" in result.stderr
        # The scanner reads JSON itself; jq is not one of its tools.
        assert "jq" not in result.stderr


class _FakeCatalogRuns:
    """Route the nodepools-only subprocess calls to canned answers."""

    def __init__(
        self,
        *,
        offline_rc: int = 0,
        offline_out: str = "## Accelerator catalog and NodePool policy\n\n**Status: PASS**\n",
        online_rc: int = 0,
        online_summary: dict | None = None,
        online_report: str = "## Online EC2 accelerator catalog drift\n\ncurrent\n",
    ) -> None:
        self.offline_rc = offline_rc
        self.offline_out = offline_out
        self.online_rc = online_rc
        self.online_summary = online_summary or {
            "status": "current",
            "drift_count": 0,
            "regions_checked": 17,
        }
        self.online_report = online_report
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if "validate" in argv:
            return subprocess.CompletedProcess(argv, self.offline_rc, self.offline_out, "")
        assert "check-online" in argv
        report_index = argv.index("--report") + 1
        Path(argv[report_index]).write_text(self.online_report, encoding="utf-8")
        return subprocess.CompletedProcess(
            argv, self.online_rc, json.dumps(self.online_summary), ""
        )


class TestNodepoolsOnly:
    def test_offline_pass_online_current(self, monkeypatch):
        fake = _FakeCatalogRuns()
        monkeypatch.setattr(deps_cmd.subprocess, "run", fake)
        monkeypatch.setattr(deps_cmd, "_sts_identity_available", lambda: True)
        result = _invoke(["scan", "--nodepools-only"], output_format="json")
        payload = json.loads(result.output)
        assert payload["nodepools_only"] is True
        assert payload["offline"]["status"] == "pass"
        assert payload["online"]["status"] == "current"
        assert payload["has_drift"] is False
        assert payload["scan_complete"] is True
        # Both invocations went through this interpreter, not bash.
        assert all(argv[0] == sys.executable for argv in fake.calls)

    def test_offline_findings_counted(self, monkeypatch):
        fake = _FakeCatalogRuns(
            offline_rc=1,
            offline_out=(
                "## Accelerator catalog and NodePool policy\n\n"
                "**Status: ACTION REQUIRED**\n\n"
                "### deprecated-family\n\ndetail\n\n### unknown-family\n\ndetail\n"
            ),
        )
        monkeypatch.setattr(deps_cmd.subprocess, "run", fake)
        monkeypatch.setattr(deps_cmd, "_sts_identity_available", lambda: False)
        result = _invoke(["scan", "--nodepools-only"], output_format="json")
        payload = json.loads(result.output)
        assert payload["offline"]["status"] == "findings"
        assert payload["offline"]["finding_count"] == 2
        assert payload["has_drift"] is True

    def test_missing_credentials_skip_online(self, monkeypatch):
        monkeypatch.setattr(deps_cmd.subprocess, "run", _FakeCatalogRuns())
        monkeypatch.setattr(deps_cmd, "_sts_identity_available", lambda: False)
        result = _invoke(["scan", "--nodepools-only"], output_format="json")
        payload = json.loads(result.output)
        assert payload["online"]["status"] == "skipped"
        assert "credentials" in payload["online"]["skip_reason"]
        assert payload["scan_complete"] is False

    def test_online_drift_sets_has_drift(self, monkeypatch):
        fake = _FakeCatalogRuns(
            online_rc=1,
            online_summary={"status": "drift", "drift_count": 3, "regions_checked": 17},
        )
        monkeypatch.setattr(deps_cmd.subprocess, "run", fake)
        monkeypatch.setattr(deps_cmd, "_sts_identity_available", lambda: True)
        result = _invoke(["scan", "--nodepools-only"], output_format="json")
        payload = json.loads(result.output)
        assert payload["online"]["status"] == "drift"
        assert payload["has_drift"] is True

    def test_operational_failure_is_an_error(self, monkeypatch):
        monkeypatch.setattr(deps_cmd.subprocess, "run", _FakeCatalogRuns(offline_rc=2))
        runner = CliRunner()
        result = runner.invoke(
            deps, ["scan", "--nodepools-only"], obj=SimpleNamespace(output_format="table")
        )
        assert result.exit_code != 0
        assert "failed operationally" in result.output


def _make_checkout(root: Path) -> Path:
    """Make ``root`` a GCO checkout's root as the scan needs it, each file empty."""
    for name in _ROOT_FILES:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("", encoding="utf-8")
    return root


class TestRepoRootGuard:
    """The scan runs in the working directory, a GCO checkout's root, as the release commands do."""

    def test_a_checkout_inside_another_git_repository_scans_itself(self, tmp_path, monkeypatch):
        """git's top level would be the other repository; the scanner runs no git either."""
        (tmp_path / ".git").mkdir()
        checkout = _make_checkout(tmp_path / "vendor" / "gco")
        monkeypatch.chdir(checkout)
        monkeypatch.setattr(deps_cmd, "_repo_root", _REAL_REPO_ROOT)
        scan = _FakeScan(has_drift=False)
        directories = []

        def run(argv, **kwargs):
            directories.append(kwargs["cwd"])
            return scan(argv, **kwargs)

        monkeypatch.setattr(deps_cmd.subprocess, "run", run)
        result = _invoke(["scan"])
        assert result.exit_code == 0, result.output
        assert scan.calls == [[sys.executable, ".github/scripts/dependency_scan.py"]]
        assert directories == [checkout.resolve()]

    @pytest.mark.parametrize("missing", _ROOT_FILES)
    def test_each_file_is_needed_and_named(self, missing, tmp_path, monkeypatch):
        checkout = _make_checkout(tmp_path)
        (checkout / missing).unlink()
        monkeypatch.chdir(checkout)
        with pytest.raises(click.ClickException) as raised:
            _REAL_REPO_ROOT()
        assert raised.value.message == (
            f"{checkout.resolve()} is not the root of a GCO checkout (it has no {missing}); "
            "run gco deps scan from the checkout's root"
        )

    def test_a_cdk_app_of_its_own_inside_a_checkout_is_not_the_checkout(
        self, tmp_path, monkeypatch
    ):
        """Like .github/oidc_provider, whose git top level is the checkout around it."""
        checkout = _make_checkout(tmp_path)
        (checkout / ".git").mkdir()
        app = checkout / ".github" / "oidc_provider"
        app.mkdir()
        (app / "cdk.json").write_text("{}", encoding="utf-8")
        (app / "app.py").write_text("", encoding="utf-8")
        monkeypatch.chdir(app)
        with pytest.raises(click.ClickException) as raised:
            _REAL_REPO_ROOT()
        assert "(it has no gco/__init__.py and .github/scripts/dependency_scan.py)" in (
            raised.value.message
        )

    def test_outside_a_checkout_the_scan_fails_naming_every_file(self, tmp_path, monkeypatch):
        def run(argv, **kwargs):
            raise AssertionError(f"ran {argv}")

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(deps_cmd, "_repo_root", _REAL_REPO_ROOT)
        monkeypatch.setattr(deps_cmd.subprocess, "run", run)
        runner = CliRunner()
        result = runner.invoke(deps, ["scan"], obj=SimpleNamespace(output_format="table"))
        assert result.exit_code == 1
        assert result.output == (
            f"Error: {tmp_path.resolve()} is not the root of a GCO checkout (it has no "
            "cdk.json, app.py, gco/__init__.py and .github/scripts/dependency_scan.py); "
            "run gco deps scan from the checkout's root\n"
        )
