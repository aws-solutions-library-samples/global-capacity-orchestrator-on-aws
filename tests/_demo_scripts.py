"""Loading the demo scripts under ``demo/`` in tests, and the fake tools they run against.

The scripts are not a package: each runs as ``python3 demo/<name>.py`` and
imports ``lib_demo`` from its own directory. ``load_demo_script`` imports one by
path and registers it in ``sys.modules`` under its file name, with ``demo/`` on
``sys.path``, so ``import lib_demo`` inside another script finds the same module
object and ``monkeypatch.setattr(module, ...)`` patches what the scripts use.

The scripts call real tools (gco, kubectl, aws, asciinema, agg, ...) by name
from PATH. ``isolated_path`` builds a PATH that holds only the fakes a test
writes and a short list of harmless real tools, so a missing fake can never
reach a real gco, kubectl or aws with the machine's credentials.
"""

from __future__ import annotations

import fcntl
import importlib.util
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parent.parent
DEMO_DIR = REPO_ROOT / "demo"

#: Real tools the scripts (and the shell commands they run) may use in tests.
SAFE_TOOLS = ("bash", "cat", "du", "env", "git", "tput")

#: Child Python processes started by a test load this from PYTHONPATH, so a
#: demo running inside a recording does not really sleep.
NO_SLEEP_SITECUSTOMIZE = "import time\ntime.sleep = lambda seconds: None\n"


def load_demo_script(name: str) -> ModuleType:
    """Import ``demo/<name>.py`` once and return the module."""
    if name in sys.modules:
        return sys.modules[name]
    if str(DEMO_DIR) not in sys.path:
        sys.path.insert(0, str(DEMO_DIR))
    spec = importlib.util.spec_from_file_location(name, DEMO_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def write_program(path: Path, source: str) -> Path:
    """An executable Python program; -S skips site-packages, which the fakes never need."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable} -S\n{source}", encoding="utf-8")
    path.chmod(0o755)
    return path


def isolated_path(fakes: Path, tools: Path, *, hide: tuple[str, ...] = ()) -> str:
    """A PATH of ``fakes`` then ``tools``, holding links to ``SAFE_TOOLS`` except ``hide``."""
    fakes.mkdir(parents=True, exist_ok=True)
    tools.mkdir(parents=True, exist_ok=True)
    for tool in SAFE_TOOLS:
        real = shutil.which(tool, path="/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin")
        link = tools / tool
        if tool not in hide and real and not link.exists():
            link.symlink_to(real)
    return f"{fakes}:{tools}"


def no_sleep_site(directory: Path) -> Path:
    """A directory whose ``sitecustomize`` makes ``time.sleep`` a no-op in child processes."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "sitecustomize.py").write_text(NO_SLEEP_SITECUSTOMIZE, encoding="utf-8")
    return directory


#: Where the live demo downloads the EFS example's results. A demo running in
#: a child process (inside a recording, or under a pseudo-terminal) uses this
#: fixed path, so the tests that start one take ``demo_results_lock`` first.
DEMO_RESULTS_DIR = Path("/tmp/gco-demo-results")  # nosec B108 - the demo's own fixed path


@contextmanager
def demo_results_lock() -> Iterator[Path]:
    """Hold the results directory for one test: across xdist workers, and never a real download."""
    with open(f"{DEMO_RESULTS_DIR}.pytest-lock", "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if DEMO_RESULTS_DIR.exists():
                raise RuntimeError(
                    f"refusing to run: {DEMO_RESULTS_DIR} exists (a real demo download?)"
                )
            yield DEMO_RESULTS_DIR
        finally:
            shutil.rmtree(DEMO_RESULTS_DIR, ignore_errors=True)
            fcntl.flock(lock, fcntl.LOCK_UN)


# ── Fakes for the recorders ──────────────────────────────────────────────────

#: asciinema: `--version` answers; `rec` logs its argv to $ASCIINEMA_ARGV and
#: the KUBECONFIG it inherited (path and mode) to $ASCIINEMA_KUBECONFIG,
#: touches $ASCIINEMA_MARKER, runs the --command through sh as asciinema does
#: (its output discarded unless FAKE_ASCIINEMA_SHOW=1), then writes a cast to
#: the output path whose stream carries an account ID, an access-key ID and a
#: glyph agg cannot render, and exits with the command's status (the recorders
#: pass --return).
FAKE_ASCIINEMA = r"""
import json, os, subprocess, sys
args = sys.argv[1:]
if args[:1] == ["--version"]:
    print("asciinema 2.4.0")
    sys.exit(0)
with open(os.environ["ASCIINEMA_ARGV"], "w", encoding="utf-8") as argv:
    argv.write("\n".join(args) + "\n")
open(os.environ["ASCIINEMA_MARKER"], "w").close()
kubeconfig = os.environ.get("KUBECONFIG", "")
with open(os.environ.get("ASCIINEMA_KUBECONFIG", os.devnull), "w", encoding="utf-8") as seen:
    mode = oct(os.stat(kubeconfig).st_mode & 0o777) if os.path.isfile(kubeconfig) else "-"
    seen.write(kubeconfig + "\n" + mode + "\n")
command, output, index = "", "", 1
while index < len(args):
    if args[index] == "--command":
        command = args[index + 1]
        index += 2
    elif args[index] in ("--cols", "--rows", "--idle-time-limit"):
        index += 2
    elif args[index] in ("--return", "--overwrite"):
        index += 1
    else:
        output = args[index]
        index += 1
shown = os.environ.get("FAKE_ASCIINEMA_SHOW") == "1"
quiet = None if shown else subprocess.DEVNULL
child = subprocess.run(["/bin/sh", "-c", command], stdout=quiet, stderr=quiet)
key = "AKIA" + "IOSFODNN7EXAMPLE"
with open(output, "w", encoding="utf-8") as cast:
    cast.write(json.dumps({"version": 2, "width": 116, "height": 36}) + "\n")
    cast.write(json.dumps([0.5, "o", f"account 123456789012 key {key} \u2705 done"], ensure_ascii=False) + "\n")
sys.exit(child.returncode)
"""

#: agg: `--version` answers; a render writes a marker GIF to the last argument.
FAKE_AGG = r"""
import sys
if sys.argv[1:2] == ["--version"]:
    print("agg 1.5.0")
    sys.exit(0)
with open(sys.argv[-1], "w", encoding="utf-8") as gif:
    gif.write("rendered gif\n")
"""

#: aws: logs "<KUBECONFIG>|<argv>" to $AWS_CALLS; STS answers 123456789012 and
#: EKS the expected endpoint.
FAKE_RECORDING_AWS = r"""
import os, sys
with open(os.environ["AWS_CALLS"], "a", encoding="utf-8") as calls:
    calls.write(os.environ.get("KUBECONFIG", "<unset>") + "|" + " ".join(sys.argv[1:]) + "\n")
if sys.argv[1:2] == ["sts"]:
    print("123456789012")
elif sys.argv[1:2] == ["eks"]:
    print("https://expected.eks.example")
else:
    sys.exit(97)
"""

#: kubectl for the live-demo recorder: logs "<KUBECONFIG>|<argv>" to
#: $KUBECTL_CALLS. FAKE_KUBECONFIG_SNAPSHOT is ok, fail or empty;
#: FAKE_ISOLATED_CONTEXT=drifts points the isolated copy elsewhere;
#: FAKE_CONTEXT_DRIFT_AFTER=N points every context lookup after the Nth
#: elsewhere; FAKE_NODES=fail and FAKE_ISOLATED_NODES=fail fail `get nodes`.
FAKE_RECORDING_KUBECTL = r"""
import os, sys
args = sys.argv[1:]
line = " ".join(args)
kubeconfig = os.environ.get("KUBECONFIG", "<unset>")
with open(os.environ["KUBECTL_CALLS"], "a", encoding="utf-8") as calls:
    calls.write(kubeconfig + "|" + line + "\n")
isolated = "/.live-demo-recording." in kubeconfig and kubeconfig.endswith("/kubeconfig")
if line == "config view --raw --minify --flatten":
    mode = os.environ.get("FAKE_KUBECONFIG_SNAPSHOT", "ok")
    if mode == "fail":
        sys.exit(1)
    if mode == "ok":
        print("apiVersion: v1\ncurrent-context: authorized\nusers:\n- name: authorized\n  user:\n    token: test-token")
    sys.exit(0)
if args[:2] == ["config", "view"]:
    logged = open(os.environ["KUBECTL_CALLS"], encoding="utf-8").read().splitlines()
    lookups = sum("|config view --minify" in entry for entry in logged)
    drift_after = int(os.environ.get("FAKE_CONTEXT_DRIFT_AFTER", "0"))
    drifted = (isolated and os.environ.get("FAKE_ISOLATED_CONTEXT") == "drifts") or (drift_after and lookups > drift_after)
    print("https://changed.eks.example" if drifted else "https://expected.eks.example")
elif args[:2] == ["version", "--client"]:
    print('{"clientVersion":{"gitVersion":"v1.35.0"}}')
elif args[:2] == ["get", "nodes"]:
    if os.environ.get("FAKE_NODES") == "fail" or (isolated and os.environ.get("FAKE_ISOLATED_NODES") == "fail"):
        sys.exit(1)
    print("NAME STATUS\nnode-1 Ready")
elif args[:2] == ["get", "pods"] and "gco-inference" in args:
    print("demo-llm-7c9d 1/1 Running 0 4m")
"""

#: The checkout's repository CLI (`python3 -m cli.main`): logs
#: "<KUBECONFIG>|<cwd>|<argv>" to $CLI_CALLS and answers like a healthy fleet;
#: FAKE_CLI_STATUS is the exit status of `stacks deploy-all|destroy-all`.
FAKE_CLI_MAIN = r"""
import os
import sys


def main():
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    with open(os.environ["CLI_CALLS"], "a", encoding="utf-8") as calls:
        calls.write(os.environ.get("KUBECONFIG", "<unset>") + "|" + os.getcwd() + "|" + "\x1f".join(args) + "\n")
    if args[:1] == ["--version"]:
        print("gco 7.6.4")
    elif args[:2] == ["stacks", "list"]:
        print("gco-us-east-1 CREATE_COMPLETE")
    elif args[:2] in (["stacks", "deploy-all"], ["stacks", "destroy-all"]):
        print("stacks " + args[1] + " ran")
        sys.exit(int(os.environ.get("FAKE_CLI_STATUS", "0")))
    elif args[:2] == ["inference", "deploy"]:
        print("endpoint registered")
    elif args[:2] == ["files", "download"]:
        os.makedirs(args[3], exist_ok=True)
        with open(os.path.join(args[3], "results.json"), "w", encoding="utf-8") as results:
            results.write('{"status": "ok"}\n')
"""


def git_commit_all(checkout: Path) -> str:
    """Commit everything in ``checkout`` as a fresh repository; the HEAD SHA."""
    import subprocess

    def git(*arguments: str) -> str:
        return subprocess.run(
            ["git", "-C", str(checkout), *arguments], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q")
    git("add", "-A", ".")
    git(
        "-c", "user.name=CI", "-c", "user.email=ci@example.invalid", "commit", "-q", "-m", "fixture"
    )
    return git("rev-parse", "HEAD")


def fake_cli_package(checkout: Path, main_source: str = FAKE_CLI_MAIN) -> None:
    """A ``cli`` package in ``checkout`` that shadows the installed CLI for child interpreters.

    The checkout also gets the repository's ``__pycache__/`` ignore rule, since
    importing the package writes bytecode beside it and a guarded recording
    refuses any untracked path.
    """
    (checkout / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    package = checkout / "cli"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "main.py").write_text(main_source, encoding="utf-8")
