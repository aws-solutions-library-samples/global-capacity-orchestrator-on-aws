#!/usr/bin/env python3
"""GCO live feature demonstration.

Run in a visible terminal during a live presentation, this walks through
GCO's core capabilities automatically, with narrated output and pauses between
sections so the audience can follow along.

It reads cdk.json to detect which optional features (schedulers, FSx, Valkey,
Aurora pgvector, the vector store) are enabled, adds the ones GCO_DEMO_ENABLE
names, and only demonstrates those.

Usage (from the repository root):
  python3 demo/live_demo.py                            # Standard run
  GCO_DEMO_REGION=us-west-2 python3 demo/live_demo.py  # Override region
  GCO_DEMO_FAST=1 python3 demo/live_demo.py            # Shorter pauses
  SKIP_COSTS=1 python3 demo/live_demo.py               # Skip the fleet/cost overview
  SKIP_CAPACITY=1 python3 demo/live_demo.py            # Skip capacity discovery
  SKIP_SCHEDULERS=1 python3 demo/live_demo.py          # Skip scheduler demos
  SKIP_INFERENCE=1 python3 demo/live_demo.py           # Skip the inference endpoint

demo/record_demo.py runs it with GCO_DEMO_NONINTERACTIVE=1 (no waiting for
Enter) and GCO_DEMO_GUARDED_RECORDING=1 (no forcing past a failed preflight, no
cluster auto-setup, and a failed feature section fails the run).

See demo/LIVE_DEMO.md for the full documentation and maintenance guide.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess  # nosec B404  # argv lists, plus the demo's own fixed command strings
import sys

import lib_demo
from lib_demo import STYLE, DemoExit, Features, Preflight, out

CDK_JSON = "cdk.json"
#: The vLLM image the demo deploys: the pin in gco/stacks/default_images.json,
#: which scripts/sync_image_refs.py keeps this copy on.
INFERENCE_IMAGE = "vllm/vllm-openai:v0.34.0"
INFERENCE_NAME = "demo-llm"
#: The EFS example's results are downloaded here; the narration shows the path.
RESULTS_DIR = "/tmp/gco-demo-results"  # nosec B108  # a fixed demo path shown on screen
REPOSITORY_URL = (
    "https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws"
)

#: `gco stacks list` output that shows a deployment.
DEPLOYED_STACKS = re.compile(
    r"gco-.*east|gco-.*west|gco-.*eu|deployed|CREATE_COMPLETE|UPDATE_COMPLETE", re.IGNORECASE
)
#: `kubectl get nodes` output that shows a reachable cluster.
NODE_LISTING = re.compile(r"NAME|Ready|STATUS", re.IGNORECASE)
NODE_LISTING_AFTER_SETUP = re.compile(r"NAME|Ready|no resources found", re.IGNORECASE)
#: What `gco inference deploy` prints when the endpoint was accepted.
DEPLOY_ACCEPTED = re.compile(r"registered|success", re.IGNORECASE)
POD_READY = re.compile(r"1/1.*Running")
#: Pods in gco-jobs that belong to the platform, not to a leftover demo job.
PLATFORM_POD = re.compile(r"^(gco-|slinky-)")

#: The jobs the closing cleanup deletes by name (they may lack the project label).
DEMO_JOBS = (
    "efs-output-example",
    "valkey-cache-example",
    "aurora-pgvector-example",
    "kueue-sample-job",
    "kueue-gpu-job",
    "yunikorn-sample-job",
    "yunikorn-gpu-job",
    "yunikorn-gang-job",
    "slurm-test",
)


def lines_matching(pattern: re.Pattern[str], text: str) -> bool:
    """``echo "$text" | grep -q pattern``."""
    return any(pattern.search(line) for line in text.split("\n"))


def kubectl_client_version() -> str:
    """The kubectl client's gitVersion, or ``unknown``."""
    status, text = lib_demo.capture(["kubectl", "version", "--client", "-o", "json"])
    if status != 0:
        return "unknown"
    try:
        document = json.loads(text)
    except ValueError:
        return "unknown"
    return lib_demo.jq_text(lib_demo.lookup(document, ("clientVersion", "gitVersion")), "unknown")


def remove_results() -> None:
    """``rm -rf`` the downloaded EFS results, ignoring any error."""
    if os.path.islink(RESULTS_DIR):
        os.unlink(RESULTS_DIR)
    else:
        shutil.rmtree(RESULTS_DIR, ignore_errors=True)


def guarded() -> bool:
    return os.environ.get("GCO_DEMO_GUARDED_RECORDING") == "1"


def interactive() -> bool:
    return os.environ.get("GCO_DEMO_NONINTERACTIVE") != "1"


def skipped(section: str) -> bool:
    """True when ``SKIP_<section>=1``."""
    return os.environ.get(f"SKIP_{section}") == "1"


class LiveDemo:
    """One run of the demo: its preflight, detected features and inference cleanup state."""

    def __init__(self) -> None:
        self.pauses = lib_demo.setup_pauses()
        # Pods need real time to pull images and complete whatever the
        # presentation speed, so the fast mode only halves this wait.
        self.wait_for_pod = 15 if os.environ.get("GCO_DEMO_FAST") else 30
        self.preflight = Preflight()
        self.section = 0
        self.region = ""
        self.endpoint_access = ""
        self.features = Features(*[False] * 8)
        # Once an inference deployment is accepted, the exit handling deletes the
        # endpoint until the normal delete succeeds, so a later failure or an
        # interruption cannot silently leave a GPU running.
        self.inference_name = ""
        self.inference_cleanup_pending = False

    # ── Helpers ──────────────────────────────────────────────────────────────

    def quoted_region(self) -> str:
        return shlex.quote(self.region)

    def next_section(self, title: str, color: str) -> None:
        self.section += 1
        lib_demo.section_header(self.section, title, color)

    def pause(self) -> None:
        """Wait for the presenter; end of input ends the demo, as it did under ``set -e``."""
        if lib_demo.pause_for_audience() != 0:
            raise DemoExit(1)

    @staticmethod
    def required(status: int) -> None:
        """A command the demo cannot do without: its failure ends the run with its status."""
        if status != 0:
            raise DemoExit(status)

    @staticmethod
    def kubectl_quietly(*arguments: str) -> None:
        """Best-effort kubectl with its output discarded."""
        lib_demo.quiet(["kubectl", *arguments])

    def cannot_continue(self, what: str) -> None:
        out()
        out(f"  {STYLE.red}Cannot continue without {what}. Exiting.{STYLE.reset}")
        raise DemoExit(1)

    def cleanup_on_exit(self) -> None:
        """The exit fallback: delete an endpoint whose normal delete never succeeded."""
        if self.inference_cleanup_pending and self.inference_name:
            self.inference_cleanup_pending = False
            lib_demo.cleanup_inference_endpoint(self.inference_name)

    # ── The run ──────────────────────────────────────────────────────────────

    def run(self) -> int:
        lib_demo.setup_colors()
        self.run_preflight()
        self.feature_summary()
        self.pre_demo_cleanup()
        if not skipped("INFERENCE"):
            self.pre_deploy_inference()
        if not skipped("COSTS"):
            self.fleet_overview()
        if not skipped("CAPACITY"):
            self.capacity_discovery()
        if not skipped("SCHEDULERS"):
            self.schedulers()
        if self.features.fsx_lustre:
            self.fsx_lustre()
        if self.features.valkey:
            self.valkey()
        if self.features.aurora_pgvector:
            self.aurora_pgvector()
        if self.features.vector_store:
            self.vector_store()
        self.efs()
        if not skipped("INFERENCE"):
            self.inference()
        self.wrap_up()
        return 0

    # ── Preflight ────────────────────────────────────────────────────────────
    # Every prerequisite is checked before the demo starts, so nothing fails
    # embarrassingly mid-presentation. A failure can be forced past with
    # "force" unless the run is a guarded recording.

    def run_preflight(self) -> None:
        preflight = self.preflight
        lib_demo.run_required(["clear"])
        lib_demo.banner("GCO — Global Capacity Orchestrator on AWS")
        out(f"  {STYLE.bold}Preflight Check{STYLE.reset}")
        lib_demo.narrate("Validating environment before starting the demo...")
        lib_demo.spacer()

        # cdk.json is the project configuration: without it this is not the
        # repository root and nothing else works.
        if os.path.isfile(CDK_JSON):
            preflight.ok("cdk.json found")
        else:
            preflight.fail("cdk.json not found", "Run this script from the repo root")
            self.cannot_continue("cdk.json")

        if shutil.which("gco"):
            status, version = lib_demo.capture(["gco", "--version"], stderr=subprocess.STDOUT)
            self.required(status)
            preflight.ok(f"GCO CLI installed ({lib_demo.first_line(version)})")
        else:
            preflight.fail("GCO CLI not installed", "pipx install -e .  (from repo root)")
            self.cannot_continue("gco CLI")

        # kubectl watches pods, reads logs and talks to the cluster during the
        # scheduler and storage sections.
        if shutil.which("kubectl"):
            preflight.ok(f"kubectl installed ({kubectl_client_version()})")
        else:
            preflight.fail("kubectl not installed", "https://kubernetes.io/docs/tasks/tools/")
            self.cannot_continue("kubectl")

        self.region = lib_demo.detect_region(CDK_JSON)
        self.endpoint_access = lib_demo.detect_endpoint_access(CDK_JSON)

        _, stacks = lib_demo.capture(["gco", "stacks", "list"], stderr=subprocess.STDOUT)
        if lines_matching(DEPLOYED_STACKS, stacks):
            preflight.ok("Infrastructure deployed (stacks detected)")
        else:
            preflight.fail("No deployed stacks detected", "gco stacks deploy-all -y")

        # kubectl reaches the EKS API from the presenter's laptop only with a
        # public endpoint; PRIVATE works from inside the VPC alone.
        if self.endpoint_access in ("PUBLIC_AND_PRIVATE", "PUBLIC"):
            preflight.ok(f"EKS endpoint access: {self.endpoint_access}")
        else:
            preflight.warn(
                f"EKS endpoint access is {self.endpoint_access}",
                "kubectl may not work from this machine. "
                "Set to PUBLIC_AND_PRIVATE in cdk.json and redeploy.",
            )

        self.check_cluster_access()
        self.check_terminal()

        self.features = lib_demo.detect_features(CDK_JSON)
        self.region = lib_demo.detect_region(CDK_JSON)

        lib_demo.spacer()
        preflight.print_results()
        if preflight.failed > 0:
            self.handle_preflight_failures()

    def check_cluster_access(self) -> None:
        """Talk to the cluster; outside a guarded recording, try to configure access."""
        preflight = self.preflight
        nodes_command = ["kubectl", "get", "nodes", "--request-timeout=5s"]
        _, nodes = lib_demo.capture(nodes_command, stderr=subprocess.STDOUT)
        if lines_matching(NODE_LISTING, nodes):
            ready = sum("Ready" in line for line in nodes.split("\n"))
            preflight.ok(f"kubectl connected to cluster ({ready} node(s) ready)")
            return
        if any("no resources found" in line.lower() for line in nodes.split("\n")):
            # The cluster answered with no nodes: normal when it scales to zero.
            preflight.ok("kubectl connected to cluster (0 nodes — will scale on demand)")
            return
        setup_fix = f"./scripts/setup-cluster-access.sh gco-{self.region} {self.region}"
        # A guarded recording validated its private kubeconfig snapshot before
        # it started and never reconfigures access; an interactive demo keeps
        # the convenience of the setup script.
        if guarded():
            preflight.fail(
                "kubectl cannot reach the pre-authorized cluster",
                "Restore the validated context before recording; auto-setup is disabled",
            )
        elif os.path.isfile("./scripts/setup-cluster-access.sh"):
            lib_demo.narrate("  Attempting to configure cluster access...")
            lib_demo.run(
                ["bash", "./scripts/setup-cluster-access.sh", f"gco-{self.region}", self.region],
                stderr=subprocess.STDOUT,
            )
            _, retry = lib_demo.capture(nodes_command, stderr=subprocess.STDOUT)
            if lines_matching(NODE_LISTING_AFTER_SETUP, retry):
                preflight.ok("kubectl connected (auto-configured via setup-cluster-access.sh)")
            else:
                preflight.fail("kubectl cannot reach the cluster", setup_fix)
        else:
            preflight.fail("kubectl cannot reach the cluster", setup_fix)

    def check_terminal(self) -> None:
        """The output reads best at 120+ columns and in colour."""
        preflight = self.preflight
        # COLUMNS first (asciinema and the recorders set it), then tput.
        columns = os.environ.get("COLUMNS") or str(lib_demo.tput_columns(80))
        try:
            width: int | None = int(columns)
        except ValueError:
            width = None
        if width is not None and width >= 120:
            preflight.ok(f"Terminal width: {columns} columns")
        elif width is not None and width >= 90:
            preflight.warn(
                f"Terminal width: {columns} columns (120+ recommended)",
                "Widen your terminal for best presentation appearance.",
            )
        else:
            preflight.warn(
                f"Terminal width: {columns} columns (120+ recommended)",
                "Output may wrap and look messy. Widen your terminal window.",
            )
        if os.isatty(1) and lib_demo.terminal_type() != "dumb":
            preflight.ok("Terminal supports colors")
        else:
            preflight.warn(
                "Terminal may not support colors",
                "Try: TERM=xterm-256color python3 demo/live_demo.py",
            )

    def handle_preflight_failures(self) -> None:
        """Stop, or let the presenter type ``force``; a guarded recording always stops."""
        lib_demo.spacer()
        out(
            f"  {STYLE.red}{STYLE.bold}{self.preflight.failed} check(s) failed. "
            f"Fix the issues above before demoing.{STYLE.reset}"
        )
        if guarded():
            out(
                f"  {STYLE.red}Guarded recording mode never force-continues preflight failures.{STYLE.reset}"
            )
            raise DemoExit(1)
        lib_demo.spacer()
        out(f"  {STYLE.dim}Press Enter to exit, or type 'force' to continue anyway:{STYLE.reset}")
        if interactive():
            answer, complete = lib_demo.read_line()
            if not complete:
                raise DemoExit(1)
        else:
            answer = "force"
        if answer != "force":
            raise DemoExit(1)
        lib_demo.warn("Continuing despite failures — some demo sections may break.")

    def feature_summary(self) -> None:
        """Tell the audience which features to expect."""
        lib_demo.spacer()
        out(f"  {STYLE.bold}One API. Every Accelerator. Any Region.{STYLE.reset}")
        lib_demo.spacer()
        lib_demo.narrate("This live demonstration walks through GCO's core capabilities.")
        lib_demo.narrate("The script auto-detects which features are enabled in your deployment.")
        lib_demo.spacer()
        out(f"  {STYLE.bold}Region:{STYLE.reset}          {self.region}")
        features = self.features
        for label, enabled in (
            ("Volcano:", features.volcano),
            ("Kueue:", features.kueue),
            ("YuniKorn:", features.yunikorn),
            ("Slurm:", features.slurm),
            ("FSx Lustre:", features.fsx_lustre),
            ("Valkey:", features.valkey),
            ("Aurora pgvector:", features.aurora_pgvector),
            ("Vector store:", features.vector_store),
        ):
            padding = " " * (17 - len(label))
            out(f"  {STYLE.bold}{label}{STYLE.reset}{padding}{lib_demo.feature_status(enabled)}")
        lib_demo.spacer()
        self.pause()

    # ── Before the demo ──────────────────────────────────────────────────────

    def pre_demo_cleanup(self) -> None:
        """Delete leftover jobs from earlier runs and wait for their pods to go.

        Volcano's webhook rejects updates to existing jobs, so the demo needs a
        clean slate, and pods still Terminating count against the GPU/memory
        resource quota: without the wait the next Kueue or Volcano submit fails
        with "exceeded quota". A guarded recording first re-checks that kubectl
        still points at the authorized cluster, because this cleanup is
        namespace-wide.
        """
        lib_demo.narrate("Cleaning up any leftover jobs from previous runs...")
        if guarded():
            project = lib_demo.project_name(CDK_JSON)
            region = lib_demo.detect_region(CDK_JSON)
            if lib_demo.verify_recording_kube_context(f"{project}-{region}", region) != 0:
                raise DemoExit(1)
        self.kubectl_quietly("delete", "jobs", "--all", "-n", "gco-jobs", "--ignore-not-found=true")
        self.kubectl_quietly(
            "delete", "vcjob", "--all", "-n", "gco-jobs", "--ignore-not-found=true"
        )
        lib_demo.quiet(["gco", "inference", "delete", INFERENCE_NAME, "-y"])
        for _ in range(30):
            _, pods = lib_demo.capture(
                ["kubectl", "get", "pods", "-n", "gco-jobs", "--no-headers"], strip=False
            )
            leftover = [
                line for line in lib_demo.output_lines(pods) if not PLATFORM_POD.match(line)
            ]
            if not leftover:
                break
            lib_demo.sleep(1)
        lib_demo.success("Cleanup complete.")
        lib_demo.spacer()

    def inference_pods(self) -> list[str]:
        return [
            "kubectl",
            "get",
            "pods",
            "-n",
            "gco-inference",
            "-l",
            f"app={self.inference_name}",
            "--no-headers",
        ]

    def pre_deploy_inference(self) -> None:
        """Deploy the inference endpoint now, so its GPU node provisions during the demo.

        By the time the inference section comes, the model should be loaded.
        """
        self.inference_name = INFERENCE_NAME
        lib_demo.narrate("Waiting for previous inference pods to terminate...")
        for _ in range(20):
            _, old_pods = lib_demo.capture(self.inference_pods())
            if not old_pods:
                break
            if "Terminating" in old_pods:
                # Pods stuck Terminating are force-deleted.
                self.kubectl_quietly(
                    "delete",
                    "pods",
                    "-n",
                    "gco-inference",
                    "-l",
                    f"app={self.inference_name}",
                    "--force",
                    "--grace-period=0",
                )
            lib_demo.sleep(3)
        lib_demo.narrate("Pre-deploying inference endpoint (GPU will provision in background)...")
        # Retried in case the previous endpoint is not fully cleaned up yet.
        deploy = [
            "gco",
            "inference",
            "deploy",
            self.inference_name,
            "-i",
            INFERENCE_IMAGE,
            "--gpu-count",
            "1",
            "--replicas",
            "1",
            "-r",
            self.region,
            "--extra-args",
            "--model",
            "--extra-args",
            "facebook/opt-125m",
        ]
        output = ""
        deployed = False
        for attempt in range(1, 6):
            status, output = lib_demo.capture(deploy, stderr=subprocess.STDOUT)
            if status == 0 and lines_matching(DEPLOY_ACCEPTED, output):
                deployed = True
                break
            if attempt < 5:
                lib_demo.sleep(5)
        if not deployed:
            if output:
                out("  " + output.replace("\n", "\n  "))
            lib_demo.warn("Inference deployment was not accepted after 5 attempts.")
            lib_demo.cleanup_inference_endpoint(self.inference_name)
            raise DemoExit(1)
        self.inference_cleanup_pending = True
        lib_demo.success("Inference endpoint queued for deployment.")
        lib_demo.spacer()

    # ── Fleet overview ───────────────────────────────────────────────────────
    # One aggregate document replaces separate cost and status calls: stack
    # state, queue/jobs, capacity, inference, policy agreement, and the
    # optional 30-day Cost Explorer view.

    def fleet_overview(self) -> None:
        self.next_section("FLEET OVERVIEW — Status, Cost, and Policy", STYLE.green)
        lib_demo.narrate("Start with one fleet-wide answer: what is deployed, what is queued,")
        lib_demo.narrate("where capacity exists, whether policy agrees, and what it costs.")
        lib_demo.spacer()
        lib_demo.highlight("Aggregate status across every configured region")
        lib_demo.run_cmd("gco status --with-costs --with-policy", exit_on_failure=True)
        lib_demo.sleep(self.pauses.short)
        lib_demo.success("One command joins the control plane without hiding unavailable sections.")
        lib_demo.narrate("The base fleet document is also available through the MCP server.")
        lib_demo.narrate("Policy comparison is CLI-only; the CLI can also emit strict JSON.")
        self.pause()

    # ── Capacity discovery ───────────────────────────────────────────────────
    # How GCO finds GPU capacity across regions and routes jobs to where the
    # resources are.

    def capacity_discovery(self) -> None:
        region = self.quoted_region()
        self.next_section("CAPACITY DISCOVERY — Find GPUs Across Regions", STYLE.green)
        lib_demo.narrate("GPU availability varies by region and changes constantly.")
        lib_demo.narrate("GCO checks Spot Placement Scores and instance availability")
        lib_demo.narrate("across all configured regions to find where GPUs are right now.")
        lib_demo.spacer()
        lib_demo.highlight("Check GPU availability in a specific region")
        lib_demo.run_cmd(f"gco capacity check --instance-type g4dn.xlarge --region {region}")
        lib_demo.sleep(self.pauses.short)
        lib_demo.highlight("Find the best region for GPU workloads")
        lib_demo.run_cmd("gco capacity recommend-region --gpu")
        lib_demo.sleep(self.pauses.short)
        lib_demo.highlight("Submit a job with automatic region selection")
        lib_demo.narrate("The CLI analyzes capacity across all regions, picks the best one,")
        lib_demo.narrate("and places the job on that region's SQS queue automatically.")
        lib_demo.run_cmd("gco jobs submit-sqs examples/simple-job.yaml --auto-region")
        lib_demo.sleep(self.pauses.short)
        lib_demo.highlight("Check the SQS queue status across all regions")
        lib_demo.run_cmd("gco jobs queue-status --all-regions")
        lib_demo.sleep(self.pauses.short)
        lib_demo.success("Capacity-aware job placement without manual region selection.")
        self.pause()

    def submit(self, manifest: str) -> int:
        """``gco jobs submit-direct examples/<manifest>`` into gco-jobs; 1 if it succeeded."""
        command = (
            f"gco jobs submit-direct examples/{manifest} -r {self.quoted_region()} -n gco-jobs"
        )
        return 1 if lib_demo.run_cmd(command) == 0 else 0

    def report(self, submitted: int, label: str, claim: str) -> None:
        """A section's claim; an unproven one ends a guarded recording."""
        if lib_demo.report_feature_result(submitted, label, claim) != 0:
            raise DemoExit(1)

    # ── Schedulers ───────────────────────────────────────────────────────────
    # GCO runs several Kubernetes schedulers side by side, each opt-in through
    # cdk.json; only the enabled ones are demonstrated.

    def schedulers(self) -> None:
        demonstrated = 0
        if self.features.volcano:
            self.volcano()
            demonstrated += 1
        if self.features.kueue:
            self.kueue()
            demonstrated += 1
        if self.features.yunikorn:
            self.yunikorn()
            demonstrated += 1
        if self.features.slurm:
            self.slurm()
            demonstrated += 1
        if demonstrated > 0:
            lib_demo.spacer()
            out(
                f"  {STYLE.green}{STYLE.bold}Demonstrated {demonstrated} scheduler(s) — "
                f"plus KEDA running the SQS queue processor.{STYLE.reset}"
            )
            lib_demo.narrate("GCO supports 5 schedulers simultaneously — pick the right")
            lib_demo.narrate("tool for each workload type, all on the same cluster.")
            lib_demo.spacer()

    def volcano(self) -> None:
        """Gang scheduling: every pod of a distributed training job starts together, or none."""
        self.next_section("VOLCANO — Gang Scheduling for Distributed Training", STYLE.magenta)
        lib_demo.narrate("Volcano is a Kubernetes-native batch scheduler built for AI/ML.")
        lib_demo.narrate("Its killer feature: gang scheduling — all pods in a distributed")
        lib_demo.narrate("training job start together, or none of them start at all.")
        lib_demo.narrate("This prevents deadlocks where half the workers are waiting forever.")
        lib_demo.spacer()
        lib_demo.highlight("Submitting a Volcano gang-scheduled job (1 master + 2 workers)")
        lib_demo.run_cmd(
            f"gco jobs submit-direct examples/volcano-gang-job.yaml -r {self.quoted_region()} -n gco-jobs"
        )
        lib_demo.sleep(self.pauses.short)
        lib_demo.narrate("Volcano ensures all 3 pods are co-scheduled atomically.")
        lib_demo.narrate("Let's watch them come up together...")
        lib_demo.spacer()
        lib_demo.highlight("Checking job status")
        lib_demo.countdown("Waiting for pods to schedule", self.wait_for_pod)
        lib_demo.run_cmd(
            "kubectl get pods -n gco-jobs -l volcano.sh/job-name=distributed-training "
            "--no-headers 2>/dev/null || echo '  (pods not yet visible — node provisioning "
            "in progress)'",
            exit_on_failure=True,
        )
        lib_demo.highlight("Volcano job status")
        lib_demo.run_cmd(
            "kubectl get vcjob -n gco-jobs --no-headers 2>/dev/null || "
            "echo '  (checking Volcano job status...)'",
            exit_on_failure=True,
        )
        lib_demo.success("Gang scheduling ensures distributed training jobs don't deadlock.")
        # Release the quota this job's pods hold, so the next section's submit
        # does not hit "exceeded quota".
        self.kubectl_quietly(
            "delete", "vcjob", "distributed-training", "-n", "gco-jobs", "--ignore-not-found=true"
        )
        self.pause()

    def kueue(self) -> None:
        """Quota-based queueing: jobs wait until the cluster has resources for them."""
        self.next_section("KUEUE — Quota-Based Job Queueing", STYLE.magenta)
        lib_demo.narrate("Kueue is the Kubernetes-native job queueing system.")
        lib_demo.narrate("It manages resource quotas, fair-sharing between teams, and")
        lib_demo.narrate("holds jobs in a queue until cluster resources are available.")
        lib_demo.narrate("Think of it as a resource-aware admission controller for batch jobs.")
        lib_demo.spacer()
        lib_demo.highlight("Submitting a Kueue-managed job")
        lib_demo.run_cmd(
            f"gco jobs submit-direct examples/kueue-job.yaml -r {self.quoted_region()} -n gco-jobs"
        )
        lib_demo.sleep(self.pauses.short)
        lib_demo.highlight("Checking Kueue queue status")
        lib_demo.run_cmd(
            "kubectl get clusterqueue --no-headers 2>/dev/null || echo '  (ClusterQueue not "
            "yet created — will be created by the manifest)'",
            exit_on_failure=True,
        )
        lib_demo.run_cmd(
            "kubectl get localqueue -n gco-jobs --no-headers 2>/dev/null || "
            "echo '  (LocalQueue not yet created)'",
            exit_on_failure=True,
        )
        lib_demo.countdown("Waiting for workload admission", self.pauses.short)
        lib_demo.highlight("Kueue workloads (jobs waiting or admitted)")
        lib_demo.run_cmd(
            "kubectl get workloads -n gco-jobs --no-headers 2>/dev/null || "
            "echo '  (no workloads yet)'",
            exit_on_failure=True,
        )
        lib_demo.success("Kueue prevents resource overcommit and enforces team quotas.")
        self.kubectl_quietly(
            "delete",
            "job",
            "kueue-sample-job",
            "kueue-gpu-job",
            "-n",
            "gco-jobs",
            "--ignore-not-found=true",
        )
        self.pause()

    def yunikorn(self) -> None:
        """Hierarchical queues and fair sharing for multi-tenant clusters."""
        self.next_section("YUNIKORN — App-Aware Fair Scheduling", STYLE.magenta)
        lib_demo.narrate("Apache YuniKorn brings hierarchical queues and fair-sharing")
        lib_demo.narrate("to Kubernetes. It's designed for multi-tenant clusters where")
        lib_demo.narrate("multiple teams compete for GPU resources.")
        lib_demo.narrate("YuniKorn also supports gang scheduling and preemption.")
        lib_demo.spacer()
        lib_demo.highlight("Submitting a YuniKorn-scheduled job")
        submitted = self.submit("yunikorn-job.yaml")
        lib_demo.sleep(self.pauses.short)
        lib_demo.highlight("Checking YuniKorn pod scheduling")
        lib_demo.countdown("Waiting for YuniKorn to place pods", self.pauses.short)
        lib_demo.run_cmd(
            "kubectl get pods -n gco-jobs -l app=yunikorn-demo --no-headers 2>/dev/null || "
            "echo '  (pods scheduling...)'",
            exit_on_failure=True,
        )
        self.report(
            submitted, "YuniKorn", "YuniKorn provides enterprise-grade multi-tenant scheduling."
        )
        self.kubectl_quietly(
            "delete",
            "job",
            "yunikorn-sample-job",
            "yunikorn-gpu-job",
            "yunikorn-gang-job",
            "-n",
            "gco-jobs",
            "--ignore-not-found=true",
        )
        self.pause()

    def slurm(self) -> None:
        """The Slinky Slurm Operator: existing sbatch workflows on Kubernetes, unchanged."""
        self.next_section("SLURM — HPC Batch Scheduling on Kubernetes", STYLE.magenta)
        lib_demo.narrate("For teams coming from traditional HPC, GCO includes the Slinky")
        lib_demo.narrate("Slurm Operator. It runs a full Slurm cluster inside Kubernetes,")
        lib_demo.narrate("so existing sbatch scripts and workflows work unchanged.")
        lib_demo.narrate("This bridges the gap between HPC and cloud-native.")
        lib_demo.spacer()
        lib_demo.highlight("Submitting a Slurm batch job via Kubernetes")
        submitted = self.submit("slurm-cluster-job.yaml")
        lib_demo.sleep(self.pauses.short)
        lib_demo.highlight("Checking Slurm job pod")
        lib_demo.wait_for_job("slurm-test", "gco-jobs")
        lib_demo.run_cmd(
            "kubectl get pods -n gco-jobs -l job-name=slurm-test --no-headers 2>/dev/null || "
            "echo '  (Slurm job pod starting...)'",
            exit_on_failure=True,
        )
        lib_demo.highlight("Tailing Slurm job logs")
        lib_demo.run_cmd(
            "kubectl logs job/slurm-test -n gco-jobs --all-containers=true --tail=20 "
            "2>/dev/null || kubectl logs -n gco-jobs -l job-name=slurm-test "
            "--all-containers=true --tail=20 2>/dev/null || echo '  (no logs yet)'",
            exit_on_failure=True,
        )
        self.report(
            submitted, "Slurm", "Existing HPC workflows run on Kubernetes without modification."
        )
        # Release the quota before the storage sections.
        self.kubectl_quietly(
            "delete", "job", "slurm-test", "-n", "gco-jobs", "--ignore-not-found=true"
        )
        self.pause()

    # ── Optional storage and data features ───────────────────────────────────

    def watch_job(self, job: str, selector: str, tail: int, logs_title: str | None = None) -> None:
        """Wait for a job, list its pods and show its logs (each read always succeeds)."""
        lib_demo.wait_for_job(job, "gco-jobs")
        lib_demo.run_cmd(
            f"kubectl get pods -n gco-jobs -l {selector} --no-headers 2>/dev/null || "
            "echo '  (pod scheduling...)'",
            exit_on_failure=True,
        )
        if logs_title is not None:
            lib_demo.highlight(logs_title)
            self.show_logs(job, selector, tail)

    def show_logs(self, job: str, selector: str, tail: int) -> None:
        lib_demo.run_cmd(
            f"kubectl logs job/{job} -n gco-jobs --all-containers=true --tail={tail} "
            f"2>/dev/null || kubectl logs -n gco-jobs -l {selector} --all-containers=true "
            f"--tail={tail} 2>/dev/null || echo '  (no logs yet)'",
            exit_on_failure=True,
        )

    def fsx_lustre(self) -> None:
        """A parallel file system with hundreds of GB/s for training on large datasets."""
        self.next_section("FSx FOR LUSTRE — High-Performance Scratch Storage", STYLE.blue)
        lib_demo.narrate("ML training on large datasets needs serious I/O throughput.")
        lib_demo.narrate("FSx for Lustre provides hundreds of GB/s of throughput with")
        lib_demo.narrate("sub-millisecond latency — purpose-built for HPC and ML.")
        lib_demo.narrate("GCO provisions it automatically and mounts it into every cluster.")
        lib_demo.spacer()
        lib_demo.highlight("Submitting a job that exercises FSx Lustre storage")
        submitted = self.submit("fsx-lustre-job.yaml")
        lib_demo.highlight("Watching the FSx job")
        self.watch_job("fsx-lustre-example", "example=fsx-lustre", 30)
        lib_demo.spacer()
        lib_demo.narrate("The job writes 10 MB of simulated training data, saves a checkpoint,")
        lib_demo.narrate("reads it all back, and reports throughput numbers.")
        lib_demo.spacer()
        lib_demo.highlight("Checking job logs for I/O performance")
        self.show_logs("fsx-lustre-example", "example=fsx-lustre", 30)
        self.report(
            submitted,
            "FSx for Lustre",
            "FSx for Lustre: sub-millisecond latency, hundreds of GB/s throughput.",
        )
        self.kubectl_quietly(
            "delete", "job", "fsx-lustre-example", "-n", "gco-jobs", "--ignore-not-found=true"
        )
        lib_demo.narrate("Compare: EFS tops out around 10 GB/s. For large-scale training,")
        lib_demo.narrate("FSx is the difference between hours and minutes.")
        self.pause()

    def valkey(self) -> None:
        """A serverless cache per region (the open-source successor to Redis)."""
        self.next_section("VALKEY — Serverless In-Memory Cache", STYLE.blue)
        lib_demo.narrate("Valkey (the open-source Redis successor) runs as a serverless")
        lib_demo.narrate("cache in each region. Use it for prompt caching, feature stores,")
        lib_demo.narrate("session state, or any low-latency K/V access from your jobs.")
        lib_demo.narrate("The endpoint is injected automatically — no config needed in manifests.")
        lib_demo.spacer()
        lib_demo.highlight("Submitting a job that exercises the Valkey cache")
        submitted = self.submit("valkey-cache-job.yaml")
        lib_demo.highlight("Watching the Valkey job")
        self.watch_job("valkey-cache-example", "app=valkey-cache-example", 20, "Valkey job output")
        self.report(
            submitted, "Valkey", "Serverless Valkey: zero management, auto-scaling, per-region."
        )
        self.kubectl_quietly(
            "delete", "job", "valkey-cache-example", "-n", "gco-jobs", "--ignore-not-found=true"
        )
        lib_demo.narrate("Prompt caching alone can cut inference costs by 30-50%.")
        self.pause()

    def aurora_pgvector(self) -> None:
        """Aurora Serverless v2 with pgvector: a managed vector database for RAG."""
        self.next_section("AURORA PGVECTOR — Serverless Vector Database", STYLE.blue)
        lib_demo.narrate("For RAG, semantic search, and embedding storage, GCO can deploy")
        lib_demo.narrate("Aurora Serverless v2 with pgvector in each region. It auto-scales")
        lib_demo.narrate("capacity and requires no instance management.")
        lib_demo.narrate("Credentials are in Secrets Manager — pods discover them via ConfigMap.")
        lib_demo.spacer()
        lib_demo.highlight("Submitting a job that exercises Aurora pgvector")
        submitted = self.submit("aurora-pgvector-job.yaml")
        lib_demo.highlight("Watching the Aurora pgvector job")
        self.watch_job(
            "aurora-pgvector-example",
            "app=aurora-pgvector-example",
            20,
            "Aurora pgvector job output",
        )
        self.report(
            submitted,
            "Aurora pgvector",
            "Serverless Aurora pgvector: vector search with zero management.",
        )
        self.kubectl_quietly(
            "delete", "job", "aurora-pgvector-example", "-n", "gco-jobs", "--ignore-not-found=true"
        )
        lib_demo.narrate("pgvector supports HNSW and IVFFlat indexes for fast similarity search.")
        self.pause()

    def vector_store(self) -> None:
        """A DynamoDB global table whose vector index and data replicate to every region.

        The complement to Aurora pgvector rather than a competitor: pgvector
        brings SQL (joins, range predicates, transactions), this brings a local
        replica in every deployment region. Ingestion is S3-triggered: a
        document dropped on the cluster-shared bucket is chunked, embedded and
        written by a Lambda. The claim is "globally replicated semantic search",
        so both halves must hold: a corpus that ingested and a query that
        returned matches.
        """
        self.next_section("VECTOR STORE — Globally Replicated Semantic Search", STYLE.blue)
        lib_demo.narrate("RAG workloads need their corpus close to the accelerators using it.")
        lib_demo.narrate("GCO can provision a DynamoDB global table with a vector index whose")
        lib_demo.narrate("definition AND data replicate to every deployment region, so a job")
        lib_demo.narrate("in any region searches a local replica — no cross-region hop.")
        lib_demo.spacer()
        lib_demo.highlight("Vector store, replicas, and index state")
        lib_demo.run_cmd("gco vector status --output table")
        lib_demo.spacer()
        lib_demo.narrate("Ingestion is just an upload: the S3 event invokes a Lambda that")
        lib_demo.narrate("chunks each document, embeds it with Amazon Bedrock Titan, and")
        lib_demo.narrate("writes the vectors. Let's seed it with GCO's own documentation.")
        lib_demo.spacer()
        lib_demo.highlight("Ingesting the checkout's docs/*.md as a demo corpus")
        ingested = lib_demo.run_cmd("gco vector ingest --demo --wait --output table") == 0
        searched = False
        if ingested:
            lib_demo.spacer()
            lib_demo.narrate("Now a semantic query — not a keyword grep. The store returns the")
            lib_demo.narrate("passages closest in embedding space, with their similarity scores.")
            lib_demo.spacer()
            lib_demo.highlight('Semantic search: "how does capacity history work?"')
            query = "gco vector search 'how does capacity history work?'"
            searched = lib_demo.run_cmd(f"{query} --top-k 5 --output table") == 0
            lib_demo.highlight(f"The same query against the {self.region} replica (local read)")
            lib_demo.run_cmd(f"{query} --top-k 3 --region {self.quoted_region()} --output table")
        self.report(
            1 if ingested and searched else 0,
            "Vector store",
            "Globally replicated vector search — ingest once, query in every region.",
        )
        lib_demo.narrate("Complementary to Aurora pgvector, not a replacement: pgvector brings")
        lib_demo.narrate("SQL joins and transactions, this brings managed global replication.")
        self.pause()

    def efs(self) -> None:
        """Shared storage that outlives pods (always deployed, so always shown)."""
        region = self.quoted_region()
        self.next_section("EFS — Persistent Shared Storage", STYLE.blue)
        lib_demo.narrate("When a Kubernetes pod terminates, its local data vanishes.")
        lib_demo.narrate("GCO mounts Amazon EFS into every cluster so job outputs,")
        lib_demo.narrate("model checkpoints, and training artifacts persist beyond pod lifetime.")
        lib_demo.narrate("You can download results even after the job is long gone.")
        lib_demo.spacer()
        lib_demo.highlight("Submitting a job that writes results to shared EFS storage")
        lib_demo.run_cmd(
            f"gco jobs submit-direct examples/efs-output-job.yaml -r {region} -n gco-jobs"
        )
        lib_demo.highlight("Watching the EFS job")
        self.watch_job(
            "efs-output-example",
            "example=efs-output",
            15,
            "Job logs — results written to /outputs on EFS",
        )
        lib_demo.spacer()
        lib_demo.narrate("The pod is gone, but the data lives on. Let's prove it.")
        lib_demo.spacer()
        lib_demo.highlight("Listing files on shared EFS storage")
        lib_demo.run_cmd(f"gco files ls -r {region}")
        lib_demo.highlight("Downloading results to local machine")
        lib_demo.run_cmd(
            f"gco files download efs-output-example {RESULTS_DIR} -r {region} && "
            f"cat {RESULTS_DIR}/results.json",
            exit_on_failure=True,
        )
        lib_demo.success("Persistent storage that survives pod termination.")
        lib_demo.narrate("Critical for ML checkpoints, training artifacts, and audit trails.")
        self.pause()

    # ── Inference ────────────────────────────────────────────────────────────
    # The endpoint was deployed before the fleet overview so its GPU node could
    # provision in the background; this section waits for it, invokes it and
    # deletes it. It comes last to give the node the most time.

    def inference(self) -> None:
        name = self.inference_name
        self.next_section("INFERENCE — Live LLM on GCO", STYLE.cyan)
        lib_demo.narrate("GCO isn't just for batch jobs — it also manages multi-region")
        lib_demo.narrate("inference endpoints. We deployed a vLLM endpoint at the start")
        lib_demo.narrate("of this demo so the GPU could provision while we covered other")
        lib_demo.narrate("features. Let's see if it's ready.")
        lib_demo.spacer()
        lib_demo.highlight("Checking if the inference endpoint is ready")
        lib_demo.narrate("The endpoint was deployed with a single command at the start.")
        lib_demo.narrate("EKS Auto Mode provisioned a GPU node, pulled the vLLM image,")
        lib_demo.narrate("and loaded the facebook/opt-125m model — all automatically.")

        # Poll in case it is not quite ready; Terminating pods from earlier
        # runs do not count.
        ready = False
        for attempt in range(1, 51):
            _, pods = lib_demo.capture(self.inference_pods(), strip=False)
            current = [line for line in lib_demo.output_lines(pods) if "Terminating" not in line]
            pod_status = "\n".join(current).rstrip("\n")
            if lines_matching(POD_READY, pod_status):
                ready = True
                break
            if pod_status:
                out(f"  {STYLE.dim}{pod_status}{STYLE.reset}")
            else:
                _, status_output = lib_demo.capture(
                    ["gco", "inference", "status", name], stderr=subprocess.STDOUT
                )
                for line in status_output.split("\n")[:5]:
                    out(f"  {line}")
            if attempt < 50:
                lib_demo.countdown(f"Waiting for pod to be ready (attempt {attempt}/50)", 15)

        invoke_ok = 0
        if ready:
            lib_demo.success("Inference pod is Kubernetes-ready.")
            lib_demo.narrate(
                "Kubernetes readiness is local; validating one real generation through the global route."
            )
            if lib_demo.wait_for_inference_generation(name, 4, 10) == 0:
                lib_demo.success("End-to-end global inference route is ready.")
                lib_demo.spacer()
                lib_demo.highlight("Sending a prompt to the endpoint")
                lib_demo.narrate(
                    "The shared inference route is already registered on the internal ALB."
                )
                lib_demo.narrate(
                    "Requests traverse API Gateway → Global Accelerator → ALB → authenticated proxy → vLLM."
                )
                lib_demo.narrate(
                    "API Gateway validates SigV4; the private backend hop uses private-root TLS "
                    "plus a request-bound HMAC."
                )
                prompt = "'The benefits of GPU orchestration for ML workloads are: 1)'"
                if (
                    lib_demo.run_cmd(f"gco inference invoke {name} -p {prompt} --max-tokens 80")
                    == 0
                ):
                    invoke_ok = 1
                    lib_demo.sleep(self.pauses.long)
                    lib_demo.success("Live LLM response from a GPU that didn't exist minutes ago.")
            else:
                lib_demo.warn(
                    "The end-to-end inference route did not become ready after 4 attempts."
                )
        else:
            lib_demo.warn("Endpoint did not become Kubernetes-ready within the bounded wait.")

        lib_demo.spacer()
        lib_demo.highlight("Cleaning up the inference endpoint")
        lib_demo.narrate("This deletes the endpoint Deployment and internal Service. The GPU node")
        lib_demo.narrate("scales back to zero automatically once the pod is gone.")
        delete_ok = 0
        if lib_demo.run_cmd(f"gco inference delete {name} -y") == 0:
            delete_ok = 1
            self.inference_cleanup_pending = False
        if lib_demo.report_inference_lifecycle_result(invoke_ok, delete_ok) != 0:
            raise DemoExit(1)
        self.pause()

    # ── Wrap-up ──────────────────────────────────────────────────────────────

    def wrap_up(self) -> None:
        """What was covered, then an offer to delete the demo jobs."""
        features = self.features
        tick = f"  {STYLE.green}✓{STYLE.reset}"
        lib_demo.banner("Demo Complete")
        out(f"  {STYLE.bold}What we covered:{STYLE.reset}")
        lib_demo.spacer()
        out(f"{tick} Fleet status, cost visibility, and policy agreement")
        if not skipped("CAPACITY"):
            out(f"{tick} Capacity discovery and auto-region job placement")
        if not skipped("SCHEDULERS"):
            for enabled, line in (
                (features.volcano, "Volcano gang scheduling for distributed training"),
                (features.kueue, "Kueue quota-based job queueing"),
                (features.yunikorn, "YuniKorn app-aware fair scheduling"),
                (features.slurm, "Slurm HPC batch scheduling on Kubernetes"),
            ):
                if enabled:
                    out(f"{tick} {line}")
        for enabled, line in (
            (features.fsx_lustre, "FSx for Lustre high-performance storage"),
            (features.valkey, "Valkey serverless in-memory cache"),
            (features.aurora_pgvector, "Aurora pgvector serverless vector database"),
            (features.vector_store, "Globally replicated vector store with semantic search"),
        ):
            if enabled:
                out(f"{tick} {line}")
        out(f"{tick} EFS persistent shared storage")
        if not skipped("INFERENCE"):
            out(f"{tick} Inference endpoint deploy, invoke, and teardown")
        lib_demo.spacer()
        out(
            f"  {STYLE.bold}All of this runs on a single platform, deployed with one command:{STYLE.reset}"
        )
        out(f"  {STYLE.cyan}gco stacks deploy-all -y{STYLE.reset}")
        lib_demo.spacer()
        out(f"  {STYLE.dim}Repository: {REPOSITORY_URL}{STYLE.reset}")
        lib_demo.spacer()

        # Deleting the demo jobs keeps the cluster clean for the next run.
        out(
            f"  {STYLE.yellow}{STYLE.bold}Clean up demo jobs?{STYLE.reset} {STYLE.dim}(y/N){STYLE.reset}"
        )
        if interactive():
            answer, complete = lib_demo.read_line()
            if not complete:
                raise DemoExit(1)
        else:
            answer = "n"
        if answer in ("y", "Y"):
            lib_demo.narrate("Cleaning up demo jobs...")
            delete = ["kubectl", "delete", "job", "-n", "gco-jobs"]
            # By label first (Volcano, FSx and EFS jobs carry project=gco), then
            # by name for the jobs that may lack the label.
            lib_demo.run(
                [*delete, "-l", "project=gco", "--ignore-not-found=true"], stderr=subprocess.DEVNULL
            )
            for job in DEMO_JOBS:
                lib_demo.run([*delete, job, "--ignore-not-found=true"], stderr=subprocess.DEVNULL)
            # Volcano's job is a custom resource (vcjob), not a batch Job.
            lib_demo.run(
                [
                    "kubectl",
                    "delete",
                    "vcjob",
                    "-n",
                    "gco-jobs",
                    "distributed-training",
                    "--ignore-not-found=true",
                ],
                stderr=subprocess.DEVNULL,
            )
            remove_results()
            lib_demo.success("Demo jobs cleaned up.")
        else:
            lib_demo.narrate("Skipping cleanup. Remove jobs manually with:")
            out(f"  {STYLE.cyan}kubectl delete jobs --all -n gco-jobs{STYLE.reset}")
        lib_demo.spacer()
        out(f"  {STYLE.dim}Thanks for watching.{STYLE.reset}")
        lib_demo.spacer()


def main() -> int:
    """Run the demo; the inference endpoint is cleaned up on every way out."""
    demo = LiveDemo()
    status = 1
    with lib_demo.signal_exits():
        try:
            status = demo.run()
        except DemoExit as stop:
            status = stop.code
        finally:
            try:
                demo.cleanup_on_exit()
            except DemoExit as stop:
                status = stop.code
    return status


if __name__ == "__main__":
    sys.exit(main())
