# Live Demo Script

Automated feature demonstration for **Global Capacity Orchestrator (GCO)** — *One API. Every Accelerator. Any Region.*
Run `live_demo.sh` in a terminal during presentations to showcase the platform's capabilities in real time.

---

## Table of Contents

- [What It Does](#what-it-does)
- [Prerequisites](#prerequisites)
- [Running the Demo](#running-the-demo)
- [Recording the Demo](#recording-the-demo)
- [What the Script Covers](#what-the-script-covers)
- [Customization](#customization)
- [Maintenance Guide](#maintenance-guide)
- [Troubleshooting](#troubleshooting)

---

## What It Does

`live_demo.sh` is a single script designed to be run in a visible terminal during a live presentation.
It walks through GCO's core capabilities automatically, with clear narration, pauses, and visually formatted output so the audience can follow along.

The script detects which optional features are enabled (schedulers, FSx, Valkey, Aurora pgvector, the vector store) and adapts its flow accordingly — it only demos what's actually deployed.
See [Feature detection](#feature-detection) for how that decision is made.

---

## Prerequisites

- GCO CLI installed (`gco --version`)
- Infrastructure deployed (`gco stacks deploy-all -y`)
- EKS endpoint set to `PUBLIC_AND_PRIVATE` (for kubectl access during demo)
- Cluster access configured (`./scripts/setup-cluster-access.sh`)
- `kubectl` working (`kubectl get nodes`)
- `jq` installed (`brew install jq` / `apt install jq`)
- Terminal with at least 120 columns and color support

---

## Running the Demo

```bash
# From the repo root:
bash demo/live_demo.sh

# Or with a specific region override:
GCO_DEMO_REGION=us-west-2 bash demo/live_demo.sh
```

The script pauses between sections. Press Enter to advance.

---

## Recording the Demo

`record_demo.sh` captures a non-interactive run of `live_demo.sh` as an animated GIF for embedding in READMEs and documentation.

### Recording Prerequisites

Everything needed for `live_demo.sh` (see [Prerequisites](#prerequisites) above), plus:

- `asciinema` — records the terminal session as a `.cast` file

  ```bash
  brew install asciinema     # macOS
  pip install asciinema      # pip
  apt install asciinema      # Debian/Ubuntu
  ```

- `agg` — converts `.cast` to animated GIF; required for offline
  `RENDER_EXISTING=1` and normal GIF publication

  ```bash
  brew install agg           # macOS
  cargo install agg          # Rust/cargo
  ```

### Recording

```bash
# Live recording from one reviewed commit/account (mutates jobs and inference)
GCO_RECORDING_LIVE=1 \
GCO_EXPECTED_GIT_SHA="<40-character CI-green SHA>" \
GCO_EXPECTED_ACCOUNT_ID="<12-digit authorized account>" \
bash demo/record_demo.sh

# Re-render the verified tracked cast without AWS or Kubernetes calls
RENDER_EXISTING=1 bash demo/record_demo.sh

# Custom dimensions and speed
RENDER_EXISTING=1 DEMO_COLS=116 DEMO_ROWS=36 DEMO_SPEED=3 \
  bash demo/record_demo.sh
```

Live mode is fail-closed: it requires explicit mutation consent, an exact clean
Git SHA (apart from the six legacy recording outputs), and an STS-verified
account. The authorized EKS target is derived from the configured project and
region, with `GCO_DEMO_REGION` taking precedence. The recorder copies only the
active context into a mode-`0600` kubeconfig inside its private staging
directory, exports that disposable file to the repository CLI and every
`kubectl` child, and verifies its endpoint before recording. CLI context
refreshes therefore cannot rewrite the operator's kubeconfig. Guarded child
execution cannot auto-configure access or force past a failed preflight and
revalidates the isolated endpoint immediately before namespace-wide cleanup.
The staged kubeconfig may contain raw credentials and is unlinked before
publication rollback begins on every handled exit. If rollback itself fails,
noncredential staging may be preserved for recovery, but the kubeconfig is not.

The recorder stages both output assets, propagates the child exit status,
sanitizes and independently verifies the cast, renders before publication, and
rolls the pair back on ordinary failures or handled signals.

Output files:

| File | Description |
|---|---|
| `demo/live_demo.cast` | Asciinema recording (JSON text, replayable with `asciinema play`) |
| `demo/live_demo.gif` | Animated GIF for embedding in READMEs |

### Re-recording After Changes

After editing `live_demo.sh` or `lib_demo.sh`, commit the recorder changes, wait
for CI, then record from that exact green SHA with the live guards above. Use
`RENDER_EXISTING=1` for subsequent visual tuning without repeating cloud
mutations.

### Replay Without Re-recording

```bash
asciinema play demo/live_demo.cast
```

---

## What the Script Covers

Sections are numbered in the order the script runs them. Each optional section
is entered when its `cdk.json` flag is `true` **or** when `GCO_DEMO_ENABLE` names
it for this run (see [Feature detection](#feature-detection)).

| Section | Feature | Condition |
|---|---|---|
| 1 | Fleet overview — stacks, queue/jobs, capacity, inference, cost, and CLI policy agreement | Always |
| 2 | Capacity discovery — GPU availability, region recommendation, auto-region SQS | Always |
| 3 | Volcano scheduler — gang scheduling example | `helm.volcano.enabled` or `GCO_DEMO_ENABLE=volcano` |
| 4 | Kueue scheduler — quota-based job queueing | `helm.kueue.enabled` or `GCO_DEMO_ENABLE=kueue` |
| 5 | YuniKorn scheduler — app-aware fair scheduling | `helm.yunikorn.enabled` or `GCO_DEMO_ENABLE=yunikorn` |
| 6 | Slurm operator — HPC batch scheduling | `helm.slurm.enabled` or `GCO_DEMO_ENABLE=slurm` |
| 7 | FSx for Lustre — high-performance scratch storage | `fsx_lustre.enabled` or `GCO_DEMO_ENABLE=fsx_lustre` |
| 8 | Valkey cache — serverless K/V caching | `valkey.enabled` or `GCO_DEMO_ENABLE=valkey` |
| 9 | Aurora pgvector — serverless vector database | `aurora_pgvector.enabled` or `GCO_DEMO_ENABLE=aurora_pgvector` |
| 10 | Vector store — globally replicated semantic search (`gco vector status` / `ingest --demo` / `search`) | `vector_store.enabled` or `GCO_DEMO_ENABLE=vector_store` |
| 11 | EFS shared storage — persistent job outputs | Always |
| 12 | Inference endpoint — deploy, invoke, and teardown | Always (skip with `SKIP_INFERENCE=1`) |

Section 10 ingests the checkout's `docs/*.md` with `gco vector ingest --demo --wait`,
then runs a semantic query against both the global table and the regional replica.
Its success claim requires the ingest *and* the search to succeed, so an empty or
still-building index fails the recording instead of printing an unearned tick.
The vector index takes several minutes to become `ACTIVE` after a first deploy —
`gco vector status` reports that state, and searches fail until it is.

Sections 3-6 are additionally skipped as a block by `SKIP_SCHEDULERS=1`.

The MCP `fleet_status` tool exposes the base fleet document. Policy comparison
in the demonstrated fleet overview is currently CLI-only.

Kubernetes pod readiness is only the first inference gate. The script then
performs a bounded real completion through the global authenticated route before
displaying the audience prompt. Deployment, visible generation, and deletion
must all succeed; otherwise endpoint cleanup is attempted and the recorder exits
nonzero without publishing the failed take.

---

## Customization

- **Skip sections:** Set environment variables to skip specific parts:

  ```bash
  SKIP_COSTS=1 bash demo/live_demo.sh         # Skip fleet/cost overview
  SKIP_CAPACITY=1 bash demo/live_demo.sh      # Skip capacity section
  SKIP_SCHEDULERS=1 bash demo/live_demo.sh    # Skip all scheduler demos
  ```

- **Region:** Override the auto-detected region:

  ```bash
  GCO_DEMO_REGION=eu-west-1 bash demo/live_demo.sh
  ```

- **Speed:** Adjust the typing delay and pause duration:

  ```bash
  GCO_DEMO_FAST=1 bash demo/live_demo.sh      # Shorter pauses
  ```

### Feature detection

`detect_features` in `lib_demo.sh` reads each optional feature's `enabled` flag
out of `cdk.json` with `jq`, then applies `GCO_DEMO_ENABLE` on top:

```bash
GCO_DEMO_ENABLE=fsx_lustre,valkey,aurora_pgvector,vector_store,slurm,yunikorn bash demo/live_demo.sh
```

`GCO_DEMO_ENABLE` takes the same names as
[`gco stacks deploy-all --enable`](../docs/CUSTOMIZATION.md#run-scoped-enablement-overrides),
and that is the point: GCO ships every optional add-on disabled because each one
bills continuously, so demonstrating the full topology means enabling features
for one run rather than committing a config change. Driving the deploy and the
demo from one variable is what keeps them honest — the recorder passes it to
`gco stacks deploy-all --enable` and exports it for this script, so the narration
cannot claim a feature the deploy never provisioned.

Two properties follow from that:

- **Enable only.** A feature disabled in `cdk.json` and not named stays skipped;
  a feature enabled in `cdk.json` is never turned off by this variable.
- **Names must be exact.** Matching is on whole comma-separated names, so
  `valkey_extra` does not enable `valkey`. The recorders validate the value
  against the canonical name sets during preflight and refuse to start on a typo.

---

## Maintenance Guide

This script depends on the example manifests in `examples/` and the `gco` CLI. When updating GCO, check the following:

1. **New schedulers or features added to cdk.json** — Add a detection block and demo section in `live_demo.sh`. Follow the pattern of existing scheduler sections.
2. **Example manifest names changed** — Update the corresponding `submit` commands in the script. The manifest filenames are referenced directly.
3. **CLI command changes** — If `gco` subcommands change syntax, update the commands in the script.
   The recorded overview uses `gco status --with-costs --with-policy`; later sections call `gco capacity`, `gco jobs`, `gco files`, and `gco inference`.
4. **New example jobs** — If a new example is added that showcases a feature worth demoing, add a section.
   Use the `section_header`, `narrate`, and `run_cmd` helper functions for consistent formatting.
5. **cdk.json schema changes** — The script parses `cdk.json` with `jq`. If the config structure changes (e.g., `helm.volcano.enabled` moves), update the `jq` queries.

### Testing Changes

After editing the script, do a dry run:

```bash
# Check syntax
bash -n demo/live_demo.sh

# Run with a quick pass (shorter pauses)
GCO_DEMO_FAST=1 bash demo/live_demo.sh
```

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `jq: command not found` | Install jq: `brew install jq` or `apt install jq` |
| `gco: command not found` | Install the GCO CLI. The recommended path is the [CLI container](../QUICKSTART.md#step-1-clone-and-build-the-cli-container); a host install (`pipx install -e .` from the repo root) is the advanced, non-recommended path. |
| Jobs stuck in Pending | Check node provisioning: `kubectl get nodes -w` — GPU nodes take 60-90s |
| Script skips a scheduler you enabled | Re-run `gco stacks deploy-all -y` after changing cdk.json |
| Colors not rendering | Ensure your terminal supports ANSI colors. Try `TERM=xterm-256color` |
| FSx / Valkey / Aurora section skipped | Set that feature's `enabled` to `true` in cdk.json, or name it in `GCO_DEMO_ENABLE` for a one-run demo |
| A section runs but its commands fail | The feature is enabled for detection but was never deployed. Deploy with the matching `gco stacks deploy-all --enable <name>` (or set the cdk.json flag and redeploy) |

> **Installing the GCO CLI on your host?**
> GCO pins exact versions of many Python packages, so host installs frequently fail with `ResolutionImpossible` / dependency-resolver errors.
> Prefer the [CLI container](../QUICKSTART.md#step-1-clone-and-build-the-cli-container) — it ships every dependency at the exact versions CI uses.
> See [Common Issues](../QUICKSTART.md#pip-install-fails-with-resolutionimpossible-or-dependency-conflicts) for the resolver-error fix.
