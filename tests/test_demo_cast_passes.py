"""The demo recordings' cast passes still match, case for case, the Bash implementation they replaced, and every committed recording stays sanitized.

``sanitize_cast``, ``verify_cast_sanitized`` and ``strip_emoji_from_cast``
(demo/lib_demo.py) and the Autopilot recorder's ``strip_tui_artifacts`` and
``live_recording_contract_holds`` (demo/record_autopilot.py) decide what a
recording published by this public repository may contain. They replaced the
python3 heredocs of the earlier Bash demo library and Autopilot recorder, and
tests/fixtures/demo_cast_passes.json holds what that Bash implementation
produced for crafted casts: account IDs (in ARNs, ECR hosts, headers, input and
marker events, split across events, adjacent to other output, eleven, thirteen
and twenty-four digits), AKIA/ASIA access-key IDs (short, long, lower-case,
with and without neighbours, split, overlapping an account ID), the recording
user's home directory (siblings, separators, splits, a relative, root, empty or
metacharacter home), the emoji agg cannot render, terminal query/response
artifacts and TUI glyphs, the banner retiming of asciicast v2 and v3, the live
answer, tool and credential contract, and malformed casts. Each case is
replayed in process and must produce the same bytes, status and message. The
cases named ``*_not_covered`` record what the passes deliberately or
historically leave alone (hyphenated account IDs, an access key glued to a
digit or capital, hosts and e-mail addresses); they pin the behaviour, so
changing it means changing the fixture on purpose.
"""

from __future__ import annotations

import json
import shutil
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests._demo_scripts import DEMO_DIR, REPO_ROOT, load_demo_script

lib = load_demo_script("lib_demo")
autopilot = load_demo_script("record_autopilot")

FIXTURE = json.loads(
    (REPO_ROOT / "tests" / "fixtures" / "demo_cast_passes.json").read_text(encoding="utf-8")
)
CREDENTIAL_VARIABLES = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
)


def cast_runs() -> list[Any]:
    """One parameter per (case, HOME) pair, labelled by both."""
    parameters = []
    for case in FIXTURE["cast_passes"]:
        for run in case["runs"]:
            for home in run["homes"]:
                label = "unset" if home is None else (home or "empty")
                parameters.append(
                    pytest.param(case, home, run["expected"], id=f"{case['name']}-{label}")
                )
    return parameters


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch) -> Callable[[str | None, dict[str, str]], None]:
    """Set HOME (None: unset) and a case's variables, starting from none of the skip switches."""
    for name in ("SKIP_SANITIZE", "SKIP_EMOJI_STRIP", *CREDENTIAL_VARIABLES):
        monkeypatch.delenv(name, raising=False)

    def apply(home: str | None, variables: dict[str, str]) -> None:
        if home is None:
            monkeypatch.delenv("HOME", raising=False)
        else:
            monkeypatch.setenv("HOME", home)
        for name, value in variables.items():
            monkeypatch.setenv(name, value)

    return apply


def run_pass(
    function: Callable[[str], object], path: Path, capfd: pytest.CaptureFixture[str]
) -> dict[str, Any]:
    """A pass's status and message, the way the Bash function reported them.

    An exception was a python3 traceback and exit status 1, so its final line
    is the message.
    """
    capfd.readouterr()
    try:
        result = function(str(path))
    except Exception as exc:  # the Bash function exited 1 with a traceback
        return {"status": 1, "stderr": traceback.format_exception_only(exc)[-1].strip()}
    stderr = capfd.readouterr().err
    outcome: dict[str, Any] = {"status": result if isinstance(result, int) else 0}
    if stderr:
        outcome["stderr"] = stderr
    return outcome


@pytest.mark.parametrize(("case", "home", "expected"), cast_runs())
def test_each_cast_pass_matches_the_bash_implementation(
    case: dict[str, Any],
    home: str | None,
    expected: dict[str, Any],
    tmp_path: Path,
    environment: Callable[[str | None, dict[str, str]], None],
    capfd: pytest.CaptureFixture[str],
) -> None:
    environment(home, case["env"])
    passes = {
        "sanitize": lib.sanitize_cast,
        "verify_raw": lib.verify_cast_sanitized,
        "strip": lib.strip_emoji_from_cast,
    }
    for key, function in passes.items():
        path = tmp_path / f"{key}.cast"
        path.write_text(case["input"], encoding="utf-8")
        outcome = run_pass(function, path, capfd)
        if "output" in expected[key]:
            outcome["output"] = path.read_text(encoding="utf-8")
        assert outcome == expected[key], key

    # The recorders' order: sanitize, verify, strip, stopping at a failure.
    path = tmp_path / "pipeline.cast"
    path.write_text(case["input"], encoding="utf-8")
    statuses = []
    outcome = {}
    for function in passes.values():
        outcome = run_pass(function, path, capfd)
        statuses.append(outcome["status"])
        if outcome["status"] != 0:
            break
    pipeline = {
        "statuses": statuses,
        **({"stderr": outcome["stderr"]} if "stderr" in outcome else {}),
    }
    pipeline["output"] = path.read_text(encoding="utf-8")
    assert pipeline == expected["pipeline"]


@pytest.mark.parametrize("case", FIXTURE["tui_artifacts"], ids=lambda case: case["name"])
def test_the_tui_artifact_pass_matches_the_bash_implementation(
    case: dict[str, Any], tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "autopilot.cast"
    path.write_text(case["input"], encoding="utf-8")
    outcome = run_pass(autopilot.strip_tui_artifacts, path, capfd)
    assert outcome["status"] == case["status"]
    assert outcome.get("stderr") == case.get("error")
    assert path.read_text(encoding="utf-8") == case["output"]


@pytest.mark.parametrize("case", FIXTURE["live_contract"], ids=lambda case: case["name"])
def test_the_live_contract_gives_the_bash_implementations_verdict(
    case: dict[str, Any],
    tmp_path: Path,
    environment: Callable[[str | None, dict[str, str]], None],
) -> None:
    environment("/home/recording-user", case["env"])
    path = tmp_path / "autopilot.cast"
    path.write_text(case["input"], encoding="utf-8")
    assert autopilot.live_recording_contract_holds(str(path), case["engine"]) is case["verdict"]


COMMITTED_CASTS = sorted(DEMO_DIR.glob("*.cast"))


def test_every_demo_recording_is_checked() -> None:
    assert {cast.name for cast in COMMITTED_CASTS} >= {
        "deploy.cast",
        "destroy.cast",
        "live_demo.cast",
        "autopilot-claude-code.cast",
        "autopilot-codex.cast",
        "autopilot-opencode.cast",
    }


@pytest.mark.parametrize("cast", COMMITTED_CASTS, ids=lambda cast: cast.name)
@pytest.mark.parametrize("home", [None, "/home/runner", "/home/recording-user"])
def test_a_committed_recording_is_already_sanitized_and_normalized(
    cast: Path,
    home: str | None,
    tmp_path: Path,
    environment: Callable[[str | None, dict[str, str]], None],
) -> None:
    """Re-running the passes changes nothing, so the published file is what they produce."""
    environment(home, {})
    assert lib.verify_cast_sanitized(cast) == 0
    copy = tmp_path / cast.name
    shutil.copyfile(cast, copy)
    lib.sanitize_cast(copy)
    lib.strip_emoji_from_cast(copy)
    assert copy.read_bytes() == cast.read_bytes()
