#!/usr/bin/env python3
"""Record the GCO live feature demo as an animated GIF.

Live mode runs demo/live_demo.py against an existing deployment through the
repository CLI. It changes Kubernetes jobs and an inference endpoint. Offline
render mode only verifies and re-renders the existing tracked cast.

Live mode copies only the authorized current kubectl context into a mode-0600
kubeconfig inside the private staging directory. Every process the recording
starts inherits that one KUBECONFIG, so CLI refreshes cannot alter the
operator's kubeconfig. The exit handling removes the snapshot, which can hold
credentials, before anything else.

Output files:
  demo/live_demo.cast
  demo/live_demo.gif

Usage:
  GCO_RECORDING_LIVE=1 \\
  GCO_EXPECTED_GIT_SHA=<40-char-sha> \\
  GCO_EXPECTED_ACCOUNT_ID=<12-digit-account> \\
  python3 demo/record_demo.py
  RENDER_EXISTING=1 python3 demo/record_demo.py  # no AWS/Kubernetes calls

Options (environment variables):
  GCO_RECORDING_LIVE=1     Required acknowledgement for live recording
  GCO_EXPECTED_GIT_SHA     Required full reviewed SHA for live recording
  GCO_EXPECTED_ACCOUNT_ID  Required authorized account for live recording
  GCO_DEMO_ENABLE          Run-scoped overrides; the recorded demo enters the
                           sections they name (validated during preflight)
  RENDER_EXISTING=1        Re-render the existing verified cast without AWS
  DEMO_COLS=116            Terminal width (default: 116)
  DEMO_ROWS=36             Terminal height (default: 36)
  DEMO_SPEED=3             GIF playback speed (default: 3)
  DEMO_THEME=monokai       agg colour theme
  DEMO_FONT_FAMILY         agg font chain (default: see lib_demo.py)
  SKIP_GIF=1               Publish only the cast and remove any stale GIF
  SKIP_EMOJI_STRIP=1       Skip known unsupported-glyph substitutions

Publishable recordings are always sanitized and independently verified;
SKIP_SANITIZE is rejected.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess  # nosec B404  # argv lists only
import sys
import tempfile
from pathlib import Path

import lib_demo
from lib_demo import STYLE, DemoExit, Preflight, RecordingSession, err, out

#: The program asciinema records. It changes into the checkout, sets what a
#: guarded recording needs, puts the `gco` shim beside it first on PATH and
#: replaces itself with the live demo. Everything arrives through the
#: environment, so no path is quoted into it.
WRAPPER = '''"""Runs the live demo inside the recording (written by demo/record_demo.py)."""

import os
import sys

repo_root = os.environ["REPO_ROOT"]
os.chdir(repo_root)
os.environ["COLUMNS"] = os.environ["GCO_RECORDING_COLUMNS"]
os.environ["GCO_DEMO_FAST"] = "1"
os.environ["GCO_DEMO_NONINTERACTIVE"] = "1"
os.environ["GCO_DEMO_GUARDED_RECORDING"] = "1"
shims = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")
os.environ["PATH"] = shims + os.pathsep + os.environ.get("PATH", "")
live_demo = os.path.join(repo_root, "demo", "live_demo.py")
os.execv(sys.executable, [sys.executable, live_demo])
'''


def gco_shim(python: str) -> str:
    """The ``gco`` the recorded demo runs: this checkout's CLI on this interpreter."""
    return f'#!/bin/sh\nexec {shlex.quote(python)} -m cli.main "$@"\n'


def snapshot_kubeconfig(session: RecordingSession) -> None:
    """Copy the active kubectl context into the staging directory and export it.

    The copy is created mode 0600 and renamed into place only when complete
    and non-empty. From here on every kubectl and CLI process of the recording
    reads it, never the operator's own kubeconfig.
    """
    partial = f"{session.kubeconfig}.tmp"
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        status = lib_demo.run(
            ["kubectl", "config", "view", "--raw", "--minify", "--flatten"], stdout=descriptor
        )
    finally:
        os.close(descriptor)
    if status != 0:
        err("Unable to snapshot the authorized kubectl context for recording.")
        raise DemoExit(1)
    if os.path.getsize(partial) == 0:
        err("The authorized kubectl context snapshot is empty.")
        raise DemoExit(1)
    os.chmod(partial, 0o600)
    os.replace(partial, session.kubeconfig)
    os.environ["KUBECONFIG"] = session.kubeconfig


def authorized_cluster(cdk: str) -> tuple[str, str]:
    """The EKS cluster a guarded recording may touch: ``<project>-<region>`` and the region."""
    region = lib_demo.detect_region(cdk)
    return f"{lib_demo.project_name(cdk)}-{region}", region


def main() -> int:
    return lib_demo.run_recorder(record)


def record(session: RecordingSession) -> int:
    repo_root = lib_demo.recording_repo_root(__file__)
    demo_dir = f"{repo_root}/demo"
    cdk = f"{repo_root}/cdk.json"
    lib_demo.setup_colors()
    cast_file = f"{demo_dir}/live_demo.cast"
    gif_file = f"{demo_dir}/live_demo.gif"
    cols = lib_demo.env_or("DEMO_COLS", "116")
    rows = lib_demo.env_or("DEMO_ROWS", "36")
    speed = lib_demo.env_or("DEMO_SPEED", "3")
    theme = lib_demo.env_or("DEMO_THEME", "monokai")
    render_existing = lib_demo.env_or("RENDER_EXISTING", "0")
    skip_gif = os.environ.get("SKIP_GIF") == "1"

    preflight = Preflight()
    out("=== GCO Live Demo Recorder ===")
    out()
    out(f"  {STYLE.bold}Preflight Check{STYLE.reset}")
    out()
    if not skip_gif:
        if shutil.which("agg"):
            version = lib_demo.capture(["agg", "--version"], stderr=subprocess.STDOUT)[1]
            preflight.ok(f"agg installed ({lib_demo.first_line(version)})")
        elif render_existing == "1":
            preflight.fail(
                "agg is required for RENDER_EXISTING=1",
                "Install agg; the existing live-demo GIF will be preserved",
            )
        else:
            preflight.warn(
                "agg not installed — will produce .cast only",
                "brew install agg (macOS) or cargo install agg",
            )
            skip_gif = True
    if os.environ.get("SKIP_SANITIZE") == "1":
        preflight.fail(
            "SKIP_SANITIZE is not allowed for publishable recordings",
            "Unset SKIP_SANITIZE so verification remains fail-closed",
        )
    if render_existing == "0":
        live_preflight(preflight, repo_root, demo_dir, cdk)
    elif render_existing == "1":
        if os.path.isfile(cast_file):
            preflight.ok("Existing live-demo cast found for offline rendering")
        else:
            preflight.fail(
                "Existing live-demo cast not found",
                "Record once with guarded live mode before using RENDER_EXISTING=1",
            )
    else:
        preflight.fail(
            "RENDER_EXISTING must be 0 or 1",
            "Use RENDER_EXISTING=1 only for offline re-rendering",
        )
    lib_demo.check_disk_space(preflight, demo_dir, "Free up space before rendering")
    lib_demo.print_preflight_verdict(preflight)

    if session.lock.acquire(repo_root) != 0:
        return 1
    # mkdtemp creates the directory 0700, so the kubeconfig snapshot and the
    # raw cast inside it stay private to this user.
    session.tmp_dir = tempfile.mkdtemp(prefix=".live-demo-recording.", dir=demo_dir)
    raw_cast = f"{session.tmp_dir}/live_demo.cast"
    raw_gif = f"{session.tmp_dir}/live_demo.gif"
    wrapper = f"{session.tmp_dir}/run.py"
    session.kubeconfig = f"{session.tmp_dir}/kubeconfig"

    if render_existing == "1":
        out(f"Re-rendering verified live-demo cast ({cols}x{rows}, speed={speed}x)...")
        shutil.copy2(cast_file, raw_cast)
    else:
        snapshot_kubeconfig(session)
        cluster, region = authorized_cluster(cdk)
        if lib_demo.verify_recording_kube_context(cluster, region) != 0:
            err("The isolated kubeconfig does not match the authorized cluster.")
            return 1
        if lib_demo.quiet(["kubectl", "get", "nodes", "--request-timeout=5s"]) != 0:
            err("The isolated kubeconfig cannot reach the authorized cluster.")
            return 1
        out("✓ Private kubeconfig snapshot verified; operator kubeconfig remains untouched")

        Path(wrapper).write_text(WRAPPER, encoding="utf-8")
        shims = Path(session.tmp_dir, "bin")
        shims.mkdir()
        (shims / "gco").write_text(gco_shim(sys.executable), encoding="utf-8")
        (shims / "gco").chmod(0o755)

        out(f"Recording live demo ({cols}x{rows})...")
        out(f"Output: {cast_file}")
        # The recorded demo detects exactly the features the paired deploy
        # recording provisioned with the same value.
        environment = {
            **os.environ,
            "REPO_ROOT": repo_root,
            "GCO_DEMO_ENABLE": os.environ.get("GCO_DEMO_ENABLE", ""),
            "GCO_RECORDING_COLUMNS": cols,
            "GCO_RECORDING_WRAPPER": wrapper,
        }
        rec = ["asciinema", "rec", "--return", "--cols", cols, "--rows", rows, "--overwrite"]
        status = lib_demo.run(
            [*rec, "--command", lib_demo.recorded_command(), raw_cast], env=environment
        )
        if status != 0:
            return status
        out("✓ Raw recording complete; sanitizing before publication")

    lib_demo.check_cast_passes(
        raw_cast,
        "✓ Cast sanitized and independently verified",
        "✓ Unsupported glyphs normalized for agg",
    )
    if not skip_gif:
        out(f"Converting to GIF (speed={speed}x, theme={theme})...")
        status = lib_demo.render_gif(raw_cast, raw_gif, speed, theme, cols, rows)
        if status != 0:
            return status
    lib_demo.publish_pair(session, raw_cast, "" if skip_gif else raw_gif, cast_file, gif_file)

    out()
    out("=== Done ===")
    out(f"To replay:       asciinema play {cast_file}")
    out(f"To re-render:    RENDER_EXISTING=1 DEMO_SPEED={speed} python3 {sys.argv[0]}")
    out("Embed in README: ![GCO Live Demo](demo/live_demo.gif)")
    return 0


def live_preflight(preflight: Preflight, repo_root: str, demo_dir: str, cdk: str) -> None:
    """The checks a live recording adds: tools, the checkout, authorization, the cluster."""
    if shutil.which("asciinema"):
        version = lib_demo.capture(["asciinema", "--version"], stderr=subprocess.STDOUT)[1]
        preflight.ok(f"asciinema installed ({lib_demo.first_line(version)})")
    else:
        preflight.fail(
            "asciinema not installed",
            "brew install asciinema (macOS) or pip install asciinema",
        )
    for required_file in ("live_demo.py", "lib_demo.py"):
        if os.path.isfile(f"{demo_dir}/{required_file}"):
            preflight.ok(f"{required_file} found")
        else:
            preflight.fail(f"{required_file} not found", f"Restore demo/{required_file}")
    if os.path.isfile(cdk):
        preflight.ok("cdk.json found")
    else:
        preflight.fail("cdk.json not found", "Run from a GCO checkout")
    lib_demo.check_enablement_overrides(
        preflight,
        repo_root,
        "Use names from gco/enablement_overrides.py (see gco stacks deploy-all --help)",
    )
    kubectl = shutil.which("kubectl") is not None
    if kubectl:
        preflight.ok("kubectl installed")
    else:
        preflight.fail("kubectl not installed", "Install kubectl before recording")
    if lib_demo.cli_importable(repo_root):
        preflight.ok("Repository GCO CLI module importable")
    else:
        preflight.fail(
            "Repository GCO CLI module is not importable",
            "Install this checkout's Python dependencies",
        )
    authorized = lib_demo.verify_legacy_live_recording_authorization(repo_root) == 0
    if authorized:
        preflight.ok("Live consent, Git SHA, and AWS account guards verified")
    else:
        preflight.fail(
            "Live recording authorization failed",
            "Set GCO_RECORDING_LIVE, GCO_EXPECTED_GIT_SHA, and GCO_EXPECTED_ACCOUNT_ID",
        )
    if not (authorized and kubectl and os.path.isfile(cdk)):
        return
    cluster, region = authorized_cluster(cdk)
    if lib_demo.verify_recording_kube_context(cluster, region) != 0:
        preflight.fail(
            "kubectl context does not match the authorized cluster",
            f"Select {cluster} before recording",
        )
        return
    preflight.ok("kubectl context matches the authorized GCO EKS cluster")
    if lib_demo.quiet(["kubectl", "get", "nodes", "--request-timeout=5s"]) == 0:
        preflight.ok("kubectl connected to cluster")
    else:
        preflight.fail(
            "kubectl cannot reach the cluster",
            "Run scripts/setup-cluster-access.sh before recording",
        )


if __name__ == "__main__":
    sys.exit(main())
