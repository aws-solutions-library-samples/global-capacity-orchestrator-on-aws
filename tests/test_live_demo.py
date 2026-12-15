"""`demo/live_demo.py`, the narrated live demo, run end to end against scripted `gco`, `kubectl` and `aws`.

Each run calls ``main()`` in process from a fixture checkout whose cdk.json
enables every optional feature or none, with the three tools faked on an
isolated PATH (no real gco, kubectl or aws is reachable) and steered through
environment variables: which gco commands fail, whether the cluster answers,
how many stale pods linger, how the inference pod comes up. Covered: the full
topology (every section, the scheduler count, the downloaded EFS result, the
inference lifecycle and the exact deploy argv), the bare and SKIP_* walks, a
live presentation that degrades unproven features to warnings, a guarded
recording that refuses each one, the vector store's ingest-and-search rule,
every inference failure (never accepted, never ready, no global route,
undeletable, interrupted) with the exit fallback, the preflight (force,
decline, end of input, guarded refusal, cluster auto-setup, a private or empty
cluster, narrow terminals, colour, missing cdk.json, gco or kubectl), the
cleanup prompt, and that a command the demo cannot do without ends it with
its status. One run goes through a real pseudo-terminal, as a presenter's
terminal would.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from tests._demo_scripts import (
    DEMO_DIR,
    REPO_ROOT,
    demo_results_lock,
    isolated_path,
    load_demo_script,
    no_sleep_site,
    write_program,
)

lib = load_demo_script("lib_demo")
live = load_demo_script("live_demo")

#: gco: logs every call to $GCO_CALLS; FAKE_GCO_FAIL lists ';'-separated argv
#: prefixes that fail; FAKE_GCO_SIGNAL is a prefix on which it sends SIGTERM
#: to the demo (DEMO_PID: the demo runs its commands through /bin/sh, and
#: dash, Ubuntu's sh, does not always exec them, so the parent can be the
#: shell) once the endpoint was deployed; FAKE_GCO_VERSION_STATUS fails
#: --version; FAKE_GCO_STACKS and
#: FAKE_GCO_STATUS_REPLY and FAKE_GCO_DEPLOY_REPLY replace three answers.
#: Everything else answers like a healthy fleet.
FAKE_GCO = r"""
import os, signal, sys
args = sys.argv[1:]
line = " ".join(args)
with open(os.environ["GCO_CALLS"], "a", encoding="utf-8") as calls:
    calls.write(line + "\n")
trigger = os.environ.get("FAKE_GCO_SIGNAL")
logged = open(os.environ["GCO_CALLS"], encoding="utf-8").read().splitlines()
deployed = any(call.startswith("inference deploy") for call in logged)
if trigger and line.startswith(trigger) and deployed:
    os.kill(int(os.environ["DEMO_PID"]), signal.SIGTERM)
for prefix in os.environ.get("FAKE_GCO_FAIL", "").split(";"):
    if prefix and line.startswith(prefix):
        sys.stderr.write(f"fake gco: '{line}' failed as scripted\n")
        sys.exit(1)
key = " ".join((args + ["", ""])[:2])
if key == "--version ":
    print("gco 7.6.4")
    sys.exit(int(os.environ.get("FAKE_GCO_VERSION_STATUS", "0")))
elif key == "stacks list":
    print(os.environ.get("FAKE_GCO_STACKS", "gco-us-east-1 CREATE_COMPLETE"))
elif key == "inference deploy":
    sys.stdout.write(os.environ.get("FAKE_GCO_DEPLOY_REPLY", "endpoint demo-llm registered\n"))
elif key == "inference status":
    sys.stdout.write(os.environ.get("FAKE_GCO_STATUS_REPLY", "demo-llm: Pending (GPU node provisioning)\n"))
elif key == "inference invoke":
    print("1) elastic capacity 2) one API")
elif key == "inference delete":
    print("endpoint demo-llm deleted")
elif key == "files download":
    os.makedirs(args[3], exist_ok=True)
    with open(os.path.join(args[3], "results.json"), "w", encoding="utf-8") as results:
        results.write('{"status": "ok"}\n')
else:
    print(f"ok: {line}")
"""

#: kubectl: logs every call to $KUBECTL_CALLS. FAKE_NODES is ready, empty,
#: fail or after-setup (fails until the fixture's setup script has run);
#: FAKE_LEFTOVER_ROUNDS and FAKE_OLD_PODS_ROUNDS count how often a stale job
#: pod and an old inference pod (FAKE_OLD_POD_LINE, Terminating by default)
#: are still there; FAKE_INFERENCE_POD
#: lists comma-separated readiness polls (none, pending, ready, gone,
#: terminating), the last repeating; FAKE_KUBECTL_VERSION replaces the client
#: version document ("fail" fails).
FAKE_KUBECTL = r"""
import os, sys
line = " ".join(sys.argv[1:])
calls_path = os.environ["KUBECTL_CALLS"]
with open(calls_path, "a", encoding="utf-8") as calls:
    calls.write(line + "\n")
logged = open(calls_path, encoding="utf-8").read().splitlines()
def count(text):
    return sum(text in entry for entry in logged)
old_rounds = int(os.environ.get("FAKE_OLD_PODS_ROUNDS", "0"))
if line == "version --client -o json":
    reply = os.environ.get("FAKE_KUBECTL_VERSION", '{"clientVersion":{"gitVersion":"v1.35.0"}}')
    if reply == "fail":
        sys.exit(1)
    print(reply)
elif line == "get nodes --request-timeout=5s":
    mode = os.environ.get("FAKE_NODES", "ready")
    marker = os.path.join(os.environ["SCENARIO_DIR"], "setup-cluster-access.ran")
    if mode == "ready" or (mode == "after-setup" and os.path.exists(marker)):
        print("NAME STATUS\nnode-1 Ready")
    elif mode == "empty":
        print("No resources found")
    else:
        sys.stderr.write("Unable to connect to the server\n")
        sys.exit(1)
elif line == "config view --minify -o jsonpath={.clusters[0].cluster.server}":
    print(os.environ.get("FAKE_SERVER", "https://expected.eks.example"))
elif line == "get pods -n gco-jobs --no-headers":
    if count("get pods -n gco-jobs --no-headers") <= int(os.environ.get("FAKE_LEFTOVER_ROUNDS", "0")):
        print("gco-platform-pod 1/1 Running 0 9d")
        print("stale-job-x7k2 0/1 Terminating 0 9m")
    else:
        print("slinky-controller 1/1 Running 0 9d")
elif line == "get pods -n gco-inference -l app=demo-llm --no-headers":
    gco_calls = open(os.environ["GCO_CALLS"], encoding="utf-8").read().splitlines()
    if not any(call.startswith("inference deploy") for call in gco_calls):
        if count("get pods -n gco-inference") <= old_rounds:
            print(os.environ.get("FAKE_OLD_POD_LINE", "demo-llm-old 0/1 Terminating 0 12m"))
        sys.exit(0)
    polls = os.environ.get("FAKE_INFERENCE_POD", "ready").split(",")
    poll = count("get pods -n gco-inference") - old_rounds - 2
    state = polls[min(max(poll, 0), len(polls) - 1)]
    if state == "ready":
        print("demo-llm-7c9d 1/1 Running 0 4m")
    elif state == "pending":
        print("demo-llm-7c9d 0/1 Pending 0 1m\ndemo-llm-old 0/1 Terminating 0 12m\n")
    elif state == "terminating":
        print("demo-llm-old 0/1 Terminating 0 12m")
elif line.startswith("get pods"):
    print("example-pod-1 1/1 Running 0 1m")
elif line.startswith(("get vcjob", "get clusterqueue", "get localqueue", "get workloads")):
    print("demo-resource Ready")
elif line.startswith("logs"):
    print("fake log line")
elif line.startswith("delete job -n gco-jobs"):
    print("job deleted")
"""

FAKE_AWS = r"""
import sys
print("https://expected.eks.example" if sys.argv[1:2] == ["eks"] else "123456789012")
"""

#: Every variable the demo or the fakes read, cleared before each run.
VARIABLES = (
    "GCO_DEMO_ENABLE",
    "GCO_DEMO_GUARDED_RECORDING",
    "GCO_DEMO_NONINTERACTIVE",
    "GCO_DEMO_FAST",
    "GCO_DEMO_REGION",
    "SKIP_COSTS",
    "SKIP_CAPACITY",
    "SKIP_SCHEDULERS",
    "SKIP_INFERENCE",
    "COLUMNS",
)


def cdk_json(enabled: bool, endpoint: str = "PUBLIC") -> str:
    return json.dumps(
        {
            "context": {
                "project_name": "gco",
                "deployment_regions": {"regional": ["us-east-1"]},
                "eks_cluster": {"endpoint_access": endpoint},
                "helm": {
                    name: {"enabled": enabled} for name in ("volcano", "kueue", "yunikorn", "slurm")
                },
                "fsx_lustre": {"enabled": enabled},
                "valkey": {"enabled": enabled},
                "aurora_pgvector": {"enabled": enabled},
                "vector_store": {"enabled": enabled},
            }
        }
    )


@dataclass
class Run:
    status: int
    output: str
    gco_calls: list[str]
    kubectl_calls: list[str]


@dataclass
class Demo:
    root: Path
    checkout: Path
    fakes: Path
    results: Path
    monkeypatch: pytest.MonkeyPatch
    capfd: pytest.CaptureFixture[str]

    def topology(self, enabled: bool, endpoint: str = "PUBLIC") -> Demo:
        (self.checkout / "cdk.json").write_text(cdk_json(enabled, endpoint), encoding="utf-8")
        return self

    def setup_script(self, source: str) -> None:
        script = self.checkout / "scripts" / "setup-cluster-access.sh"
        script.parent.mkdir(exist_ok=True)
        script.write_text(source, encoding="utf-8")
        script.chmod(0o755)

    def run(self, stdin: str = "", **steer: str) -> Run:
        for name, value in steer.items():
            self.monkeypatch.setenv(name, value)
        self.monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        for log in ("gco-calls", "kubectl-calls"):
            (self.root / log).write_text("", encoding="utf-8")
        self.capfd.readouterr()
        status = live.main()
        captured = self.capfd.readouterr()
        return Run(
            status,
            captured.out + captured.err,
            (self.root / "gco-calls").read_text(encoding="utf-8").splitlines(),
            (self.root / "kubectl-calls").read_text(encoding="utf-8").splitlines(),
        )


@pytest.fixture
def demo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> Demo:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    fakes = tmp_path / "fakes"
    for name, source in (
        ("gco", FAKE_GCO),
        ("kubectl", FAKE_KUBECTL),
        ("aws", FAKE_AWS),
        ("clear", ""),
    ):
        write_program(fakes / name, source)
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", isolated_path(fakes, tmp_path / "tools"))
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("COLUMNS", "140")
    monkeypatch.setenv("GCO_DEMO_FAST", "1")
    monkeypatch.setenv("GCO_DEMO_NONINTERACTIVE", "1")
    monkeypatch.setenv("GCO_CALLS", str(tmp_path / "gco-calls"))
    monkeypatch.setenv("KUBECTL_CALLS", str(tmp_path / "kubectl-calls"))
    monkeypatch.setenv("SCENARIO_DIR", str(tmp_path))
    # The demo runs in this process.
    monkeypatch.setenv("DEMO_PID", str(os.getpid()))
    monkeypatch.chdir(checkout)
    monkeypatch.setattr(lib, "sleep", lambda seconds: None)
    monkeypatch.setattr(lib, "STYLE", lib.Style())
    results = tmp_path / "gco-demo-results"
    monkeypatch.setattr(live, "RESULTS_DIR", str(results))
    return Demo(tmp_path, checkout, fakes, results, monkeypatch, capfd).topology(False)


def pinned_vllm_image() -> str:
    pins = json.loads(
        (REPO_ROOT / "gco" / "stacks" / "default_images.json").read_text(encoding="utf-8")
    )
    return f"{pins['images']['vllm']['repository']}:{pins['images']['vllm']['tag']}"


SECTIONS = (
    "FLEET OVERVIEW",
    "CAPACITY DISCOVERY",
    "VOLCANO",
    "KUEUE",
    "YUNIKORN",
    "SLURM",
    "FSx FOR LUSTRE",
    "VALKEY",
    "AURORA PGVECTOR",
    "VECTOR STORE",
    "EFS",
    "INFERENCE",
)
OPTIONAL_SECTIONS = (
    "VOLCANO",
    "KUEUE",
    "YUNIKORN",
    "SLURM",
    "FSx FOR LUSTRE",
    "VALKEY",
    "AURORA PGVECTOR",
    "VECTOR STORE",
)


class TestWholeRuns:
    def test_a_full_topology_run_demonstrates_every_feature_and_the_lifecycle(
        self, demo: Demo
    ) -> None:
        demo.topology(True)
        run = demo.run(
            FAKE_LEFTOVER_ROUNDS="1",
            FAKE_OLD_PODS_ROUNDS="1",
            FAKE_INFERENCE_POD="none,pending,ready",
        )
        assert run.status == 0, run.output
        for expected in (
            "Infrastructure deployed (stacks detected)",
            "kubectl connected to cluster (1 node(s) ready)",
            "kubectl installed (v1.35.0)",
            "GCO CLI installed (gco 7.6.4)",
            "Terminal width: 140 columns",
            "Terminal may not support colors",
            "Cleanup complete.",
            "Inference endpoint queued for deployment.",
            "Demonstrated 4 scheduler(s)",
            "FSx for Lustre: sub-millisecond latency",
            "Serverless Valkey: zero management",
            "Serverless Aurora pgvector",
            "Globally replicated vector search",
            '{"status": "ok"}',
            # Absent, then Pending (the Terminating pod hidden), then Running.
            "demo-llm: Pending (GPU node provisioning)",
            "  demo-llm-7c9d 0/1 Pending 0 1m\n",
            "Waiting for pod to be ready (attempt 2/50)",
            "Endpoint deployed, invoked, and torn down — full lifecycle.",
            "Demo Complete",
            "Skipping cleanup.",
        ):
            assert expected in run.output, expected
        for section in SECTIONS:
            assert f"{section} —" in run.output, section
        for numbered in range(1, 13):
            assert f"  [{numbered}]  " in run.output
        # Leftovers were force-deleted before the deploy, never after.
        force = "delete pods -n gco-inference -l app=demo-llm --force --grace-period=0"
        assert run.kubectl_calls.count(force) == 1
        deploy = [call for call in run.gco_calls if call.startswith("inference deploy")]
        assert deploy == [
            f"inference deploy demo-llm -i {pinned_vllm_image()} --gpu-count 1 --replicas 1 -r us-east-1 "
            "--extra-args --model --extra-args facebook/opt-125m"
        ]
        assert run.gco_calls.count("inference delete demo-llm -y") == 2
        assert (
            "vector search how does capacity history work? --top-k 3 --region us-east-1 --output table"
            in run.gco_calls
        )
        assert demo.results.joinpath("results.json").exists()

    def test_the_fleet_overview_uses_the_aggregate_status_and_states_the_mcp_boundary(
        self, demo: Demo
    ) -> None:
        run = demo.run()
        assert "$ gco status --with-costs --with-policy" in run.output
        assert "The base fleet document is also available through the MCP server." in run.output
        assert "Policy comparison is CLI-only" in run.output
        assert not re.search(r"The same document.*MCP server", run.output)

    def test_a_bare_deployment_skips_every_optional_section(self, demo: Demo) -> None:
        run = demo.run()
        assert run.status == 0
        for section in OPTIONAL_SECTIONS:
            assert f"{section} —" not in run.output
        assert "scheduler(s)" not in run.output
        assert "EFS — Persistent Shared Storage" in run.output
        assert "Demo Complete" in run.output

    def test_the_skip_switches_remove_their_sections_from_the_walk_and_the_recap(
        self, demo: Demo
    ) -> None:
        demo.topology(True)
        run = demo.run(SKIP_COSTS="1", SKIP_CAPACITY="1", SKIP_SCHEDULERS="1", SKIP_INFERENCE="1")
        assert run.status == 0
        for absent in (
            "FLEET OVERVIEW",
            "CAPACITY DISCOVERY",
            "VOLCANO",
            "INFERENCE —",
            "Capacity discovery and auto-region job placement",
            "Inference endpoint deploy, invoke, and teardown",
            "Volcano gang scheduling",
        ):
            assert absent not in run.output
        assert "FSx for Lustre high-performance storage" in run.output
        # The pre-demo sweep still clears a stale endpoint; nothing is deployed.
        assert not any(call.startswith("inference deploy") for call in run.gco_calls)
        assert run.gco_calls.count("inference delete demo-llm -y") == 1

    def test_a_live_presentation_degrades_unproven_features_to_warnings(self, demo: Demo) -> None:
        demo.topology(True)
        run = demo.run(FAKE_GCO_FAIL="jobs submit-direct;vector ingest")
        assert run.status == 0
        for label in (
            "YuniKorn",
            "Slurm",
            "FSx for Lustre",
            "Valkey",
            "Aurora pgvector",
            "Vector store",
        ):
            assert f"{label} did not run: its workload could not be submitted." in run.output
        assert "Refusing to publish" not in run.output
        # No corpus, so no semantic query was attempted.
        assert not any(call.startswith("vector search") for call in run.gco_calls)
        assert "Demo Complete" in run.output

    @pytest.mark.parametrize(
        ("manifest", "label"),
        [
            ("yunikorn-job.yaml", "YuniKorn"),
            ("slurm-cluster-job.yaml", "Slurm"),
            ("fsx-lustre-job.yaml", "FSx for Lustre"),
            ("valkey-cache-job.yaml", "Valkey"),
            ("aurora-pgvector-job.yaml", "Aurora pgvector"),
        ],
    )
    def test_a_guarded_recording_refuses_a_feature_whose_workload_never_ran(
        self, manifest: str, label: str, demo: Demo
    ) -> None:
        demo.topology(True)
        run = demo.run(
            GCO_DEMO_GUARDED_RECORDING="1", FAKE_GCO_FAIL=f"jobs submit-direct examples/{manifest}"
        )
        assert run.status == 1
        assert f"{label} did not run: its workload could not be submitted." in run.output
        assert "Refusing to publish a recording that claims an unproven feature." in run.output
        assert "Demo Complete" not in run.output
        # The armed exit fallback removed the inference endpoint on the way out.
        assert run.gco_calls.count("inference delete demo-llm -y") == 2

    def test_a_guarded_recording_needs_the_vector_store_to_ingest_and_answer(
        self, demo: Demo
    ) -> None:
        demo.topology(True)
        run = demo.run(GCO_DEMO_GUARDED_RECORDING="1", FAKE_GCO_FAIL="vector ingest")
        assert run.status == 1
        assert "Vector store did not run" in run.output
        assert not any(call.startswith("vector search") for call in run.gco_calls)
        run = demo.run(GCO_DEMO_GUARDED_RECORDING="1", FAKE_GCO_FAIL="vector search")
        assert run.status == 1
        assert "Vector store did not run" in run.output
        assert any(call.startswith("vector ingest --demo --wait") for call in run.gco_calls)
        assert any(call.startswith("vector search") for call in run.gco_calls)

    def test_a_guarded_recording_re_checks_the_cluster_before_the_namespace_wide_cleanup(
        self, demo: Demo
    ) -> None:
        run = demo.run(GCO_DEMO_GUARDED_RECORDING="1", FAKE_SERVER="https://changed.eks.example")
        assert run.status == 1
        assert "Active kubectl context does not match the authorized GCO EKS cluster." in run.output
        assert not any(call.startswith("delete jobs") for call in run.kubectl_calls)
        assert not any(call.startswith("inference") for call in run.gco_calls)


class TestInferenceFailures:
    def test_a_deployment_that_is_never_accepted_ends_the_demo_after_five_attempts(
        self, demo: Demo
    ) -> None:
        run = demo.run(FAKE_GCO_FAIL="inference deploy")
        assert run.status == 1
        assert sum(call.startswith("inference deploy") for call in run.gco_calls) == 5
        assert "  fake gco: 'inference deploy" in run.output
        assert "Inference deployment was not accepted after 5 attempts." in run.output
        assert "FLEET OVERVIEW" not in run.output
        # The fallback delete ran once; the exit fallback was never armed.
        assert run.gco_calls.count("inference delete demo-llm -y") == 2

    def test_an_endpoint_that_never_becomes_ready_fails_after_the_bounded_wait(
        self, demo: Demo
    ) -> None:
        run = demo.run(FAKE_INFERENCE_POD="pending")
        assert run.status == 1
        assert "Waiting for pod to be ready (attempt 49/50)" in run.output
        assert "attempt 50/50" not in run.output
        assert "Endpoint did not become Kubernetes-ready within the bounded wait." in run.output
        assert (
            "Inference generation failed; refusing to publish a false-success recording."
            in run.output
        )
        assert not any(call.startswith("inference invoke") for call in run.gco_calls)
        assert "inference delete demo-llm -y" in run.gco_calls

    def test_only_terminating_pods_count_as_no_pod_and_show_the_endpoint_status(
        self, demo: Demo
    ) -> None:
        run = demo.run(FAKE_INFERENCE_POD="terminating,ready", FAKE_GCO_STATUS_REPLY="")
        assert run.status == 0
        # An empty status answer still prints one indented line, as echo did.
        assert "\n  \n" in run.output

    def test_a_ready_pod_whose_global_route_never_answers_is_reported_not_celebrated(
        self, demo: Demo
    ) -> None:
        run = demo.run(FAKE_GCO_FAIL="inference invoke")
        assert run.status == 1
        assert "Inference pod is Kubernetes-ready." in run.output
        assert "The end-to-end inference route did not become ready after 4 attempts." in run.output
        assert "Inference generation failed" in run.output
        warmups = "inference invoke demo-llm -p Reply with ready. --max-tokens 1"
        assert run.gco_calls.count(warmups) == 4

    def test_a_visible_completion_that_fails_is_not_celebrated(self, demo: Demo) -> None:
        run = demo.run(FAKE_GCO_FAIL="inference invoke demo-llm -p The benefits")
        assert run.status == 1
        assert "End-to-end global inference route is ready." in run.output
        assert "Live LLM response" not in run.output
        assert "Inference generation failed" in run.output

    def test_an_endpoint_that_cannot_be_deleted_fails_and_the_exit_fallback_warns(
        self, demo: Demo
    ) -> None:
        run = demo.run(FAKE_GCO_FAIL="inference delete")
        assert run.status == 1
        assert "Live LLM response from a GPU that didn't exist minutes ago." in run.output
        assert (
            "Inference cleanup failed; refusing to publish an incomplete lifecycle recording."
            in run.output
        )
        assert "WARNING: inference endpoint 'demo-llm' may still be running." in run.output
        assert "Run: gco inference delete demo-llm -y" in run.output

    def test_an_interrupted_demo_deletes_the_endpoint_on_the_way_out(self, demo: Demo) -> None:
        run = demo.run(FAKE_GCO_SIGNAL="capacity check")
        assert run.status == 143
        assert "CAPACITY DISCOVERY" in run.output
        assert "Demo Complete" not in run.output
        assert run.gco_calls[-1] == "inference delete demo-llm -y"

    def test_an_interruption_during_the_fallback_still_ends_with_its_status(
        self, demo: Demo
    ) -> None:
        run = demo.run(FAKE_GCO_FAIL="status", FAKE_GCO_SIGNAL="inference delete demo-llm -y")
        assert run.status == 143
        assert run.gco_calls[-1] == "inference delete demo-llm -y"

    def test_a_command_the_demo_cannot_do_without_ends_it_with_its_status(self, demo: Demo) -> None:
        run = demo.run(FAKE_GCO_FAIL="status")
        assert run.status == 1
        # Like `set -e` inside the old run_cmd: no closing rule, no warning.
        assert run.output.rstrip().endswith(
            "fake gco: 'status --with-costs --with-policy' failed as scripted"
        )
        assert "Command exited with code" not in run.output
        assert run.gco_calls[-1] == "inference delete demo-llm -y"
        run = demo.run(FAKE_GCO_FAIL="files download")
        assert run.status == 1
        assert "Persistent storage that survives pod termination." not in run.output


class TestPreflight:
    def test_failures_can_be_forced_past_interactively_and_the_cleanup_prompt_honoured(
        self, demo: Demo
    ) -> None:
        demo.results.mkdir()
        run = demo.run(
            "force\n\n\ny\n",
            GCO_DEMO_NONINTERACTIVE="",
            FAKE_GCO_STACKS="",
            SKIP_COSTS="1",
            SKIP_CAPACITY="1",
            SKIP_SCHEDULERS="1",
            SKIP_INFERENCE="1",
        )
        assert run.status == 0, run.output
        for expected in (
            "No deployed stacks detected",
            "1 check(s) failed. Fix the issues above before demoing.",
            "Press Enter to exit, or type 'force' to continue anyway:",
            "Continuing despite failures",
            "Press Enter to continue...",
            "Demo jobs cleaned up.",
            "\njob deleted\n",
        ):
            assert expected in run.output, expected
        assert "delete job -n gco-jobs -l project=gco --ignore-not-found=true" in run.kubectl_calls
        for job in live.DEMO_JOBS:
            assert f"delete job -n gco-jobs {job} --ignore-not-found=true" in run.kubectl_calls
        assert (
            "delete vcjob -n gco-jobs distributed-training --ignore-not-found=true"
            in run.kubectl_calls
        )
        assert not demo.results.exists()

    def test_the_cleanup_removes_a_results_link_without_following_it(
        self, demo: Demo, tmp_path: Path
    ) -> None:
        target = tmp_path / "elsewhere"
        target.mkdir()
        demo.results.symlink_to(target)
        run = demo.run(
            "\n\ny\n",
            GCO_DEMO_NONINTERACTIVE="",
            SKIP_COSTS="1",
            SKIP_CAPACITY="1",
            SKIP_SCHEDULERS="1",
            SKIP_INFERENCE="1",
        )
        assert run.status == 0, run.output
        assert not demo.results.is_symlink()
        assert target.is_dir()

    @pytest.mark.parametrize("answer", ["\n", "no\n", "force"])
    def test_declining_to_force_past_a_failure_or_ending_the_input_exits(
        self, answer: str, demo: Demo
    ) -> None:
        run = demo.run(answer, GCO_DEMO_NONINTERACTIVE="", FAKE_GCO_STACKS="")
        assert run.status == 1
        assert "Press Enter to exit, or type 'force' to continue anyway:" in run.output
        assert "Continuing despite failures" not in run.output
        assert not any(call.startswith("inference") for call in run.gco_calls)

    def test_end_of_input_at_a_pause_or_at_the_cleanup_prompt_ends_the_demo(
        self, demo: Demo
    ) -> None:
        run = demo.run("", GCO_DEMO_NONINTERACTIVE="")
        assert run.status == 1
        assert "Press Enter to continue..." in run.output
        assert "Cleaning up any leftover jobs" not in run.output
        run = demo.run(
            "\n\n",
            GCO_DEMO_NONINTERACTIVE="",
            SKIP_COSTS="1",
            SKIP_CAPACITY="1",
            SKIP_SCHEDULERS="1",
            SKIP_INFERENCE="1",
        )
        assert run.status == 1
        assert "Clean up demo jobs?" in run.output
        assert "Thanks for watching." not in run.output

    def test_a_guarded_recording_never_force_continues_a_preflight_failure(
        self, demo: Demo
    ) -> None:
        run = demo.run(GCO_DEMO_GUARDED_RECORDING="1", FAKE_NODES="fail")
        assert run.status == 1
        assert "kubectl cannot reach the pre-authorized cluster" in run.output
        assert "auto-setup is disabled" in run.output
        assert "Guarded recording mode never force-continues preflight failures." in run.output
        assert not any(call.startswith("inference") for call in run.gco_calls)

    def test_an_unreachable_cluster_is_auto_configured_through_the_setup_script(
        self, demo: Demo
    ) -> None:
        demo.setup_script(
            '#!/usr/bin/env bash\nprintf \'%s\\n\' "$*" > "$SCENARIO_DIR/setup-cluster-access.ran"\necho configured\n'
        )
        run = demo.run(FAKE_NODES="after-setup")
        assert run.status == 0, run.output
        assert "    Attempting to configure cluster access..." in run.output
        assert "configured\n" in run.output
        assert "kubectl connected (auto-configured via setup-cluster-access.sh)" in run.output
        assert (demo.root / "setup-cluster-access.ran").read_text(
            encoding="utf-8"
        ) == "gco-us-east-1 us-east-1\n"

    def test_an_unreachable_cluster_the_setup_script_cannot_fix_is_a_preflight_failure(
        self, demo: Demo
    ) -> None:
        demo.setup_script("#!/usr/bin/env bash\nexit 0\n")
        run = demo.run(FAKE_NODES="fail")
        # Non-interactive runs force past the failure, so the run completes.
        assert run.status == 0
        assert "Attempting to configure cluster access..." in run.output
        assert "Fix: ./scripts/setup-cluster-access.sh gco-us-east-1 us-east-1" in run.output
        assert "Continuing despite failures" in run.output

    def test_an_unreachable_cluster_without_the_setup_script_names_the_fix(
        self, demo: Demo
    ) -> None:
        run = demo.run(FAKE_NODES="fail")
        assert run.status == 0
        assert "Attempting to configure cluster access..." not in run.output
        assert "✗ kubectl cannot reach the cluster" in run.output
        assert "Fix: ./scripts/setup-cluster-access.sh gco-us-east-1 us-east-1" in run.output

    def test_a_scaled_to_zero_cluster_and_a_private_endpoint_are_reported_not_fatal(
        self, demo: Demo
    ) -> None:
        demo.topology(False, "PRIVATE")
        run = demo.run(FAKE_NODES="empty")
        assert run.status == 0
        assert "! EKS endpoint access is PRIVATE" in run.output
        assert "kubectl connected to cluster (0 nodes — will scale on demand)" in run.output

    @pytest.mark.parametrize(
        ("columns", "hint"),
        [
            ("100", "Widen your terminal for best presentation appearance."),
            ("60", "Output may wrap and look messy. Widen your terminal window."),
            ("wide", "Output may wrap and look messy. Widen your terminal window."),
        ],
    )
    def test_a_terminal_narrower_than_120_columns_is_a_graded_warning(
        self, columns: str, hint: str, demo: Demo
    ) -> None:
        run = demo.run(COLUMNS=columns)
        assert run.status == 0
        assert f"! Terminal width: {columns} columns (120+ recommended)\n    {hint}" in run.output

    def test_without_columns_the_width_comes_from_tput(self, demo: Demo) -> None:
        write_program(
            demo.fakes / "tput", "import sys\nprint('132' if sys.argv[1:] == ['cols'] else '')\n"
        )
        demo.monkeypatch.delenv("COLUMNS")
        run = demo.run()
        assert "✓ Terminal width: 132 columns" in run.output

    def test_an_unusable_kubectl_version_reads_as_unknown(self, demo: Demo) -> None:
        for reply in ("fail", "not json", '{"clientVersion": null}'):
            run = demo.run(FAKE_KUBECTL_VERSION=reply)
            assert "✓ kubectl installed (unknown)" in run.output, reply

    def test_a_gco_that_cannot_report_its_version_ends_the_demo(self, demo: Demo) -> None:
        run = demo.run(FAKE_GCO_VERSION_STATUS="3")
        assert run.status == 3
        assert "GCO CLI installed" not in run.output

    def test_a_colour_terminal_passes_the_colour_check(self, demo: Demo) -> None:
        demo.monkeypatch.setattr(lib.os, "isatty", lambda fd: True)
        write_program(
            demo.fakes / "tput",
            "import sys\nsys.stdout.write('80' if sys.argv[1:] == ['cols'] else '<' + sys.argv[1] + '>')\n",
        )
        run = demo.run()
        assert run.status == 0
        assert "<setaf>" in run.output
        assert "Terminal supports colors" in run.output

    def test_the_demo_refuses_to_start_outside_a_checkout(self, demo: Demo) -> None:
        (demo.checkout / "cdk.json").unlink()
        run = demo.run()
        assert run.status == 1
        assert "cdk.json not found" in run.output
        assert "Cannot continue without cdk.json. Exiting." in run.output
        assert run.gco_calls == []

    @pytest.mark.parametrize(("missing", "message"), [("gco", "GCO CLI"), ("kubectl", "kubectl")])
    def test_the_demo_refuses_to_start_without_gco_or_kubectl(
        self, missing: str, message: str, demo: Demo
    ) -> None:
        (demo.fakes / missing).unlink()
        run = demo.run()
        assert run.status == 1
        assert f"{message} not installed" in run.output
        assert "Cannot continue without" in run.output

    def test_a_failing_clear_ends_the_demo_before_it_starts(self, demo: Demo) -> None:
        write_program(demo.fakes / "clear", "import sys\nsys.exit(4)\n")
        run = demo.run()
        assert run.status == 4
        assert run.gco_calls == []


PTY_SPAWN = "import os, pty, sys; sys.exit(os.waitstatus_to_exitcode(pty.spawn(sys.argv[1:])))"


def test_a_presenters_terminal_gets_colours_through_a_real_pseudo_terminal(demo: Demo) -> None:
    """``[ -t 1 ]`` and tput for real: the script runs under a pseudo-terminal."""
    site = no_sleep_site(demo.root / "site")
    environment = {**os.environ, "PYTHONPATH": str(site)}
    for log in ("gco-calls", "kubectl-calls"):
        (demo.root / log).write_text("", encoding="utf-8")
    with demo_results_lock():
        completed = subprocess.run(
            [sys.executable, "-c", PTY_SPAWN, sys.executable, str(DEMO_DIR / "live_demo.py")],
            cwd=demo.checkout,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=300,
        )
    output = completed.stdout.decode("utf-8", "replace")
    assert completed.returncode == 0, output
    assert "Terminal supports colors" in output
    assert "\x1b[" in output
    assert "Demo Complete" in output


class TestScriptContract:
    def test_the_script_is_an_executable_python_program(self) -> None:
        script = DEMO_DIR / "live_demo.py"
        assert os.access(script, os.X_OK)
        assert script.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3\n")

    def test_the_inference_demo_uses_the_pinned_vllm_image_and_no_other(self) -> None:
        assert pinned_vllm_image() == live.INFERENCE_IMAGE
        tags = set(
            re.findall(
                r"vllm/vllm-openai:[A-Za-z0-9._-]+",
                (DEMO_DIR / "live_demo.py").read_text(encoding="utf-8"),
            )
        )
        assert tags == {pinned_vllm_image()}

    @pytest.mark.parametrize(
        "manifest",
        [
            "volcano-gang-job.yaml",
            "kueue-job.yaml",
            "yunikorn-job.yaml",
            "slurm-cluster-job.yaml",
            "fsx-lustre-job.yaml",
            "valkey-cache-job.yaml",
            "aurora-pgvector-job.yaml",
            "efs-output-job.yaml",
            "simple-job.yaml",
        ],
    )
    def test_every_example_manifest_the_demo_submits_parses_and_targets_gco_jobs(
        self, manifest: str
    ) -> None:
        path = REPO_ROOT / "examples" / manifest
        assert manifest in (DEMO_DIR / "live_demo.py").read_text(encoding="utf-8")
        documents = [
            document
            for document in yaml.safe_load_all(path.read_text(encoding="utf-8"))
            if document
        ]
        assert documents
        if manifest != "simple-job.yaml":
            assert "namespace: gco-jobs" in path.read_text(encoding="utf-8")


class TestBoundedWaits:
    def test_the_leftover_and_old_pod_waits_give_up_after_their_rounds(self, demo: Demo) -> None:
        run = demo.run(FAKE_LEFTOVER_ROUNDS="99", FAKE_OLD_PODS_ROUNDS="99")
        assert run.status == 0, run.output
        assert run.kubectl_calls.count("get pods -n gco-jobs --no-headers") == 30
        force = "delete pods -n gco-inference -l app=demo-llm --force --grace-period=0"
        assert run.kubectl_calls.count(force) == 20

    def test_an_old_pod_that_is_not_terminating_is_waited_for_not_force_deleted(
        self, demo: Demo
    ) -> None:
        run = demo.run(FAKE_OLD_PODS_ROUNDS="2", FAKE_OLD_POD_LINE="demo-llm-old 1/1 Running 0 12m")
        assert run.status == 0, run.output
        assert not any("--force" in call for call in run.kubectl_calls)

    def test_a_silent_refusal_to_deploy_prints_no_empty_output_block(self, demo: Demo) -> None:
        run = demo.run(FAKE_GCO_DEPLOY_REPLY="")
        assert run.status == 1
        assert sum(call.startswith("inference deploy") for call in run.gco_calls) == 5
        assert (
            "Pre-deploying inference endpoint (GPU will provision in background)...\n  ⚠ Inference"
            in run.output
        )
