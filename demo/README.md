# Demo Starter Kit

Everything you need to demo **Global Capacity Orchestrator (GCO)** — *One API. Every Accelerator. Any Region.*

<details>
<summary>🎬 Live demo recording (click to expand)</summary>

![GCO Live Demo](live_demo.gif)

> Automated demo showing fleet status, cost and policy agreement, capacity-aware placement,
> 4 schedulers running simultaneously (Volcano, Kueue, YuniKorn, Slurm),
> high-performance storage ([FSx](https://docs.aws.amazon.com/fsx/latest/LustreGuide/what-is.html), Valkey, [EFS](https://docs.aws.amazon.com/efs/latest/ug/whatisefs.html)),
> an [Aurora Serverless v2 pgvector](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2.html) vector database,
> a globally replicated vector store answering a real semantic query over GCO's
> own docs (`gco vector ingest --demo` then `gco vector search`), and live
> LLM inference — all on one platform. See the guarded live and offline
> re-render commands in [LIVE_DEMO.md](LIVE_DEMO.md#recording-the-demo).

</details>

<details>
<summary>📦 Deploy recording (click to expand)</summary>

![GCO Deploy](deploy.gif)

*Fresh `gco stacks deploy-all -y --enable fsx_lustre,valkey,aurora_pgvector,vector_store,slurm,yunikorn`
from a clean account, provisioning the full optional topology the live demo then
exercises ([re-record](record_deploy.py)). The six add-ons ship disabled in
`cdk.json` because each bills continuously, so the recording enables them for one
run through [run-scoped overrides](../docs/CUSTOMIZATION.md#run-scoped-enablement-overrides)
rather than changing the committed defaults.*

</details>

<details>
<summary>🗑️ Destroy recording (click to expand)</summary>

![GCO Destroy](destroy.gif)

*Full teardown with `gco stacks destroy-all -y --enable fsx_lustre,valkey,aurora_pgvector,vector_store,slurm,yunikorn`
([re-record](record_destroy.py)). The teardown repeats the deploy's overrides so it
evaluates the same app; deletion itself does not depend on them, since
`DeleteStack` removes whatever the deployed template contains.*

</details>

<details>
<summary>Claude Code Autopilot recording (click to expand)</summary>

![GCO Autopilot with Claude Code](autopilot-claude-code.gif)

*A real `gco autopilot` session: Claude Code on Amazon Bedrock answering a GCO question grounded by the GCO MCP server ([docs](../docs/AUTOPILOT.md) · [re-record](record_autopilot.py), `DEMO_MODE=plan` for a credential-free plan-only recording)*

</details>

<details>
<summary>Codex Autopilot recording (click to expand)</summary>

![GCO Autopilot with Codex](autopilot-codex.gif)

*A real `gco autopilot --engine codex --no-companions` session on Amazon Bedrock, recorded with a least-privilege profile: required GCO MCP, only `find_docs`/`read_resource`, no built-in shell, and no trust/approval prompts ([docs](../docs/AUTOPILOT.md) · [re-record](record_autopilot.py), `DEMO_ENGINE=codex DEMO_MODE=live`).*

</details>

<details>
<summary>OpenCode Autopilot recording (click to expand)</summary>

![GCO Autopilot with OpenCode](autopilot-opencode.gif)

*A real `gco autopilot --engine opencode --no-companions` session on Amazon Bedrock (Moonshot AI's Kimi K3), recorded with a least-privilege profile:
only the GCO MCP `find_docs`/`read_resource` tools, every built-in OpenCode tool denied through OpenCode's own `OPENCODE_CONFIG_CONTENT` permission override, and any permission prompt fails the recording ([docs](../docs/AUTOPILOT.md) · [re-record](record_autopilot.py), `DEMO_ENGINE=opencode DEMO_MODE=live`).*

</details>

## Table of Contents

- [What's Included](#whats-included)
- [Recording Deployment Lifecycles](#recording-deployment-lifecycles)
- [Quick Start](#quick-start)
- [Which Resource to Use](#which-resource-to-use)
- [Pre-Demo Checklist](#pre-demo-checklist)

## What's Included

| File | Description |
|---|---|
| `DEMO_WALKTHROUGH.md` | Step-by-step demo script covering infrastructure, jobs, health, and API |
| `INFERENCE_WALKTHROUGH.md` | End-to-end inference demo: deploy, invoke, scale, autoscale, stop/start, model weights, Valkey cache |
| `live_demo.py` | Automated live demo script — runs through fleet status/cost/policy, schedulers, storage, inference, and EFS |
| `lib_demo.py` | Shared function library imported by `live_demo.py` and the recorders |
| `LIVE_DEMO.md` | Documentation for the live demo script: usage, customization, and maintenance |
| `record_demo.py` | Records `live_demo.py` as an animated GIF using asciinema + agg |
| `record_deploy.py` | Records `gco stacks deploy-all -y` as an animated GIF (for fresh deploy demos) |
| `record_destroy.py` | Records `gco stacks destroy-all -y` as an animated GIF (for teardown demos) |
| `record_autopilot.py` | Records the `gco autopilot` demo as an animated GIF for any engine (`DEMO_ENGINE=claude-code`, `codex`, or `opencode`) — a real Bedrock-backed answer by default (`DEMO_MODE=live`), or a credential-free launch-plan recording (`DEMO_MODE=plan`) |
| `gif_to_mp4.py` | Converts any of the committed demo GIFs into a widely-compatible H.264 MP4 for embedding outside GitHub (social networks, chat tools, blogs). MP4s are intentionally gitignored — the GIFs stay the tracked source of truth |
| `live_demo.cast` | Asciinema recording (generated by `record_demo.py`) |
| `live_demo.gif` | Animated GIF of the demo (generated by `record_demo.py`, embedded above) |
| `deploy.cast` | Asciinema recording of a fresh deploy (generated by `record_deploy.py`) |
| `deploy.gif` | Animated GIF of the deploy (generated by `record_deploy.py`) |
| `destroy.cast` | Asciinema recording of teardown (generated by `record_destroy.py`) |
| `destroy.gif` | Animated GIF of teardown (generated by `record_destroy.py`) |
| `autopilot-claude-code.cast` | Asciinema recording of the Claude Code Autopilot demo (generated by `record_autopilot.py`) |
| `autopilot-claude-code.gif` | Animated GIF of the Claude Code Autopilot demo (generated by `record_autopilot.py`, embedded above) |
| `autopilot-codex.cast` | Asciinema recording of the Codex Autopilot demo (generated with `DEMO_ENGINE=codex`) |
| `autopilot-codex.gif` | Animated GIF of the Codex Autopilot demo (generated with `DEMO_ENGINE=codex`, embedded above) |
| `autopilot-opencode.cast` | Asciinema recording of the OpenCode Autopilot demo (generated with `DEMO_ENGINE=opencode`) |
| `autopilot-opencode.gif` | Animated GIF of the OpenCode Autopilot demo (generated with `DEMO_ENGINE=opencode`, embedded above) |

## Recording Deployment Lifecycles

For an auditable deploy/live-demo/destroy recording, start from a CI-green
40-character commit SHA, select an explicitly authorized account, and opt in to
live mutation:

```bash
export GCO_RECORDING_LIVE=1
export GCO_EXPECTED_GIT_SHA="<40-character CI-green commit SHA>"
export GCO_EXPECTED_ACCOUNT_ID="<12-digit authorized AWS account ID>"
export GCO_DEMO_ENABLE="fsx_lustre,valkey,aurora_pgvector,vector_store,slurm,yunikorn"
python3 demo/record_deploy.py
python3 demo/record_demo.py
python3 demo/record_destroy.py
```

`GCO_DEMO_ENABLE` is the single knob for the optional topology. `record_deploy.py`
and `record_destroy.py` pass it to `gco stacks deploy-all|destroy-all --enable`,
while `record_demo.py` exports it so `detect_features` enters the matching demo
sections. It takes the same names as
[`--enable`](../docs/CUSTOMIZATION.md#run-scoped-enablement-overrides); each
recorder validates the value during preflight and refuses to start on a typo.
Omit it to record the shipped `cdk.json` defaults, in which case the optional
sections are skipped.

**Export it once and keep it exported for all three recorders.** One variable
driving both the deploy and the demo is a convention, not an enforced invariant:
these are three separate script runs, and `detect_features` reads the variable
rather than interrogating the cluster. Naming *fewer* features on the demo than
the deploy simply skips sections. Naming *more* means a section runs against
infrastructure that was never created — its commands fail visibly in the cast, and
`live_demo.py` exits non-zero rather than publishing the take, but the cheap
protection is to set the value once and not touch it between the three runs.

Because these features are enabled per run rather than in `cdk.json`, the
committed opt-in defaults stay off and the recorders' clean-worktree guard still
holds. Note the cost while a full-topology recording is live: FSx for Lustre
provisions 1.2 TiB **per configured region**, and Aurora Serverless v2 and Valkey
Serverless bill until the destroy completes.

The three live recorders share one fail-closed guard set — exact `HEAD`
match with a clean tree (only the six recording outputs may be dirty), an STS
account check, a private mode-`0600` kubeconfig snapshot for the live demo, and
cast sanitization with an independent verification pass. Those mechanics, the
`RENDER_EXISTING=1` offline re-render and the output files are documented once in
[LIVE_DEMO.md → Recording the Demo](LIVE_DEMO.md#recording-the-demo);
`record_deploy.py` and `record_destroy.py` apply the same guards to their own
casts.

The security workflow fully decodes the six tracked GIFs and enforces reviewed
size, canvas, and frame-count ceilings. If a deliberate re-recording exceeds a
ceiling, review the new asset before updating
`.github/scripts/validate_demo_gifs.py`; do not raise limits merely to clear CI.

## Quick Start

1. Choose `DEMO_WALKTHROUGH.md` or `INFERENCE_WALKTHROUGH.md` for your audience.
2. Review the prerequisites and replace placeholder names before presenting.
3. Follow the Markdown walkthrough directly alongside the live environment.

## Which Resource to Use

**DEMO_WALKTHROUGH** covers the core platform: deploying stacks, submitting jobs, health monitoring, the authenticated API, and multi-region routing. Good for a general technical audience.

**INFERENCE_WALKTHROUGH** focuses on the inference serving feature: deploying vLLM endpoints, invoking through [API Gateway](https://docs.aws.amazon.com/apigateway/latest/developerguide/welcome.html), scaling, autoscaling with HPA, rolling image updates, stop/start, model weight management, and Valkey caching.
Best for ML/AI-focused audiences.

**live_demo.py** is an automated terminal script for live presentations.
It detects which features are enabled in `cdk.json` and runs through costs, schedulers, storage, and caching with narrated output.
See [LIVE_DEMO.md](LIVE_DEMO.md) for full docs.

All walkthroughs can be run independently. The inference walkthrough assumes infrastructure is already deployed.

## Pre-Demo Checklist

- [ ] Infrastructure deployed (`gco stacks deploy-all -y`)
- [ ] [EKS](https://docs.aws.amazon.com/eks/latest/userguide/what-is-eks.html) endpoint set to `PUBLIC_AND_PRIVATE` for local kubectl access
- [ ] Cluster access configured (`./scripts/setup-cluster-access.sh`)
- [ ] `kubectl get nodes` works
- [ ] GPU quota available in your demo region
- [ ] Valkey enabled in `cdk.json` if demoing the cache walkthrough
- [ ] Walkthrough personalized with your name
