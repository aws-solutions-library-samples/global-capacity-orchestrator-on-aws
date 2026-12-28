<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/gco-logo-dark.svg">
  <img src="images/gco-logo.svg" alt="Global Capacity Orchestrator logo" width="112">
</picture>

<h1>Global Capacity Orchestrator</h1>

<p><a href="https://docs.aws.amazon.com/solutions/eks-automode-clusters-with-global-capacity-orchestrator-on-aws/"><b>Guidance for EKS AutoMode Clusters with<br>Global Capacity Orchestrator on AWS</b><br><sub>Official AWS Solutions Guidance</sub></a></p>

<p><b><i>One API. Every Accelerator. Any Region You Choose.</i></b></p>

<!-- BEGIN BADGE TABLE -->
<p>
  <a href="https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/"><img src="https://img.shields.io/badge/docs-wiki-blue" alt="Wiki"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT--0-blue" alt="License: MIT-0"></a>
  <a href="https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/releases/latest"><img src="https://img.shields.io/github/v/release/aws-solutions-library-samples/global-capacity-orchestrator-on-aws?sort=semver&display_name=tag" alt="Latest Release"></a>
</p>
<p>
  <a href="https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/actions/workflows/integration-tests.yml"><img src="https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/actions/workflows/integration-tests.yml/badge.svg?branch=main" alt="Integration Tests"></a>
  <a href="https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/actions/workflows/lint.yml"><img src="https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/actions/workflows/lint.yml/badge.svg?branch=main" alt="Linting"></a>
  <a href="https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/actions/workflows/security.yml"><img src="https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/actions/workflows/security.yml/badge.svg?branch=main" alt="Security"></a>
  <a href="https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/actions/workflows/unit-tests.yml"><img src="https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/actions/workflows/unit-tests.yml/badge.svg?branch=main" alt="Unit Tests"></a>
</p>
<p>
  <a href="https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/build-and-test/#the-coverage-gate"><img src="https://img.shields.io/endpoint?url=https%3A%2F%2Faws-solutions-library-samples.github.io%2Fglobal-capacity-orchestrator-on-aws%2Faverage-coverage-badge.json" alt="Average coverage"></a>
  <a href="https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/bash-coverage/"><img src="https://img.shields.io/endpoint?url=https%3A%2F%2Faws-solutions-library-samples.github.io%2Fglobal-capacity-orchestrator-on-aws%2Fbash-coverage-badge.json" alt="Bash coverage"></a>
  <a href="https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/nodejs-coverage/"><img src="https://img.shields.io/endpoint?url=https%3A%2F%2Faws-solutions-library-samples.github.io%2Fglobal-capacity-orchestrator-on-aws%2Fnodejs-coverage-badge.json" alt="Node.js coverage"></a>
  <a href="https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/python-coverage/"><img src="https://img.shields.io/endpoint?url=https%3A%2F%2Faws-solutions-library-samples.github.io%2Fglobal-capacity-orchestrator-on-aws%2Fpython-coverage-badge.json" alt="Python coverage"></a>
</p>
<!-- END BADGE TABLE -->

<p>
  <a href="docs/API.md"><b>API</b></a> ·
  <a href="docs/CLI.md"><b>CLI</b></a> ·
  <a href="CONTRIBUTING.md"><b>Contributing</b></a> ·
  <a href="docs/README.md"><b>Documentation</b></a> ·
  <a href="examples/README.md"><b>Examples</b></a> ·
  <a href="docs/LEARNING_PATH.md"><b>Learning Path</b></a> ·
  <a href="gco_mcp/README.md"><b>MCP</b></a> ·
  <a href="QUICKSTART.md"><b>Quick Start</b></a> ·
  <a href="https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/"><b>Wiki</b></a>
</p>

</div>

**Global Capacity Orchestrator (GCO)** is an open-source platform for AI and HPC workloads that you deploy in your own AWS account.
LLM training and inference, batch ML and HPC run on [EKS Auto Mode](https://docs.aws.amazon.com/eks/latest/userguide/automode.html) clusters in the AWS Regions you choose, one or many, behind one [IAM](https://aws.amazon.com/iam/)-authenticated [API](docs/API.md), [CLI](docs/CLI.md) and [MCP server](gco_mcp/README.md).
You decide where work runs: name a Region and the job or inference endpoint stays there.
When you would rather go where the capacity is, `gco capacity` shows where NVIDIA GPU, [Trainium](https://aws.amazon.com/ai/machine-learning/trainium/), [Inferentia](https://aws.amazon.com/ai/machine-learning/inferentia/) and CPU capacity is, and `--auto-region` places a job in whichever of your Regions ranks highest ([Choosing where work runs](docs/CONCEPTS.md#choosing-where-work-runs)).
Inference endpoints run in the Regions you name, with automatic cross-Region failover.
[AWS Parallel Computing Service](docs/PCS.md) (Slurm) and [Amazon SageMaker HyperPod](docs/HYPERPOD.md) are available as optional additional compute backends.
Run it as it ships, or build your own scheduler or platform on its API.

**In production:** Manifold Bio built its own scheduler on GCO's API and held **4,540 GPUs at once across nine AWS Regions**, and its protein design campaigns now finish in about a week instead of a month.
[See the numbers](#in-production-at-manifold-bio).

![The GCO dashboard's Fleet page: every workload Region on a world map with its health and load, the fleet's headline numbers, and each Region's GPU, CPU and memory utilization](images/gco_dashboard_fleet.png)

<sub>The [GCO dashboard](docs/DASHBOARD.md) (`gco dashboard start`) on a live three-Region deployment: the whole fleet on one map, with pages for Jobs, the central queue, inference endpoints and a chat playground, capacity and prices, costs and the platform.
It runs on your machine with your AWS credentials.
The live demo and the other terminal recordings are under [See it running](#see-it-running).</sub>

## Table of Contents

- [In production at Manifold Bio](#in-production-at-manifold-bio)
- [Why GCO?](#why-gco)
- [Get started](#get-started)
- [See it running](#see-it-running)
- [Install the MCP server](#install-the-mcp-server)
- [Architecture Overview](#architecture-overview)
- [Key Features](#key-features)
- [AWS Services in this Guidance](#aws-services-in-this-guidance)
- [Sample Cost Table](#sample-cost-table)
- [Supported AWS Regions](#supported-aws-regions)
- [Documentation](#documentation)
- [Project Tenets](#project-tenets)
- [Project Structure](#project-structure)
- [Contributing](#contributing)
- [Support](#support)
- [Security](#security)
- [License](#license)

## In production at Manifold Bio

[Manifold Bio](https://manifold.bio/) designs protein therapeutics with AI and tests them at a scale where one experiment covered a million designs, so the GPUs that design candidates set the pace of its research.
Its engineers built Regatta, a scheduler that sends each design run to GCO's API, and GCO places the work in a Region where accelerators are available.
That system is GCO's first production deployment.
The [AWS Startups case study](https://startups.aws.com/learn/manifold-bio-accelerates-protein-design-with-mber-2-using-global-capacity-orchestrator-on-aws) tells the story, and the numbers below are Manifold's.

<p align="center">
  <img src="images/manifold-bio-gpus-across-regions.jpg" alt="World map of the 4,540 GPUs Manifold Bio held at one moment across nine AWS Regions: Oregon 407, Ohio 852, Virginia 460, London 457, Frankfurt 834, Stockholm 281, Mumbai 398, Seoul 145 and Tokyo 706. By GPU type: T4 54%, RTX PRO 6000 20%, L40S 16%, A10G 6% and A100 4%." width="49%">
  <img src="images/manifold-bio-regatta-scaling.jpg" alt="Stacked area chart of the GPUs Regatta held by Region during one campaign of about five hours, adding 2,018 GPUs in 28.5 minutes on the way to a peak of 4,540: Americas 1,719, Europe 1,572 and Asia Pacific 1,249." width="49%">
</p>

<sub>Left: the GPUs Manifold held at one moment, by Region and GPU type.
Right: the GPUs held during one campaign, by Region.
Charts from the AWS Startups case study [Manifold Bio accelerates protein design with mBER-2 using Global Capacity Orchestrator on AWS](https://startups.aws.com/learn/manifold-bio-accelerates-protein-design-with-mber-2-using-global-capacity-orchestrator-on-aws), reproduced with attribution.</sub>

| | Before GCO and Regatta | With GCO and Regatta |
|---|---|---|
| GPUs for a campaign | About 256, in one Region | Up to **4,540** at once, across nine Regions |
| Campaign size | About 10 million designs | Approaching **100 million** designs |
| Time to finish a campaign | About a month | About **a week** |
| One iteration cycle | About a week | **Two days** |
| Compute cost per designed binder | Baseline | **Half**, with price-aware Spot use across 10 Regions |
| Designs in the best hour¹ | 10,441 | **826,691** |
| Designs in the best 24 hours¹ | 212,330 | **4.6 million** |

One campaign added **2,018 GPUs in 28.5 minutes** on its way to that peak, and a production campaign reached **1.8 million new designs an hour**, counted without length adjustment.
One scientist or engineer can now launch a multi-Region run on hundreds of GPUs in minutes, and increasingly hands that launch to an agent working under their direction.

> "We needed a clean engineering solution that could enable tens of millions of protein designs in a week."
>
> — Erik Swanson, AI/ML Team Lead, Manifold Bio

<sub>¹ Length-adjusted (384-residue equivalents) and counted only on runs comparable with the earlier baseline.
These two gains also include a newer mBER protocol that saves more designs per design task.</sub>

## Why GCO?

Running accelerated workloads, in one Region or across many, means finding capacity, standing up clusters, wiring authentication, handling failover, and keeping job outputs after the pods exit.
GCO packages all of it as one platform you deploy with a single command:

- **Your Regions, your call.**
  GCO runs workloads only in the Regions you list in `cdk.json`, one or many, and every way to submit work takes `--region`.
  Placement by capacity is opt-in: `--auto-region` on `gco jobs submit-sqs`, `gco dag run`, `gco templates run` and `gco slurm submit` ranks your Regions and prints the one it picked and why.
  Leave the Region off a REST submission (`gco jobs submit`) and the global API routes it to the nearest healthy Region, by network health and not by capacity.
  Work tied to one Region by its data, a reservation or a residency rule runs on a one-Region deployment with the same API, schedulers and inference serving ([Choosing where work runs](docs/CONCEPTS.md#choosing-where-work-runs)).
- **Capacity-aware placement, when you ask for it.**
  `gco capacity` reads spot placement scores, spot price history, On-Demand Capacity Reservations, Capacity Blocks for ML and SageMaker Training Plans, and `--auto-region` builds on them.
  For guaranteed capacity it buys a Capacity Block or creates an ODCR, and `gco nodepools` generates the NodePool that runs your pods on it; for GPU capacity with health monitoring and automatic node replacement, a [SageMaker HyperPod](docs/HYPERPOD.md) instance group joins the cluster as nodes.
  It can also weigh where the job's data is: `--data s3://...` or `--dataset NAME`, on `gco capacity recommend-region` and beside `--auto-region`, adds what pulling the input into each Region would cost, priced with the AWS Price List, so the job runs next to its data unless another Region has clearly more capacity ([CLI.md](docs/CLI.md#gco-capacity-recommend-region)).
  When capacity is not there yet, `gco capacity stay-or-move` prices waiting for it against moving the data (transfer, compute and a day's delay) and gives the break-even wait ([CLI.md](docs/CLI.md#gco-capacity-stay-or-move)).
- **One authenticated front door.**
  A SigV4 [API](docs/API.md), the `gco` [CLI](docs/CLI.md) and an [MCP server](gco_mcp/README.md) reach every Region with the AWS credentials you already have, with no kubeconfig distribution.
- **Accelerators on demand.** EKS Auto Mode NodePools for NVIDIA GPU (x86 and Arm), EFA, Trainium, Inferentia and CPU launch nodes only when a workload needs them.
- **Inference in the Regions you name.**
  One command deploys [vLLM](https://docs.vllm.ai/en/latest/), [SGLang](https://docs.sglang.ai/) or [Triton](https://docs.nvidia.com/deeplearning/triton-inference-server/user-guide/docs/index.html) endpoints to the Regions you list, every deployed Region by default.
  In the commercial `aws` partition, [Global Accelerator](https://docs.aws.amazon.com/global-accelerator/latest/dg/what-is-global-accelerator.html) fails requests over between them automatically.
- **A curated ecosystem.**
  KEDA, Volcano, Kueue, KubeRay and Kubeflow Trainer are on by default and Slurm (on the EKS cluster with Slinky, or on AWS PCS), SageMaker HyperPod capacity, YuniKorn, Argo CD and Crossplane are opt-in; EFS ships with every cluster, and FSx for Lustre, Valkey and Aurora pgvector are a toggle away; Prometheus, Grafana, OpenCost and MLflow are on by default for observability and cost tracking.
- **Agent-ready.** `gco autopilot` opens Claude Code, OpenAI Codex or OpenCode on Amazon Bedrock with the GCO MCP server already wired in.
- **A base to build on.**
  The job, queue, template, inference and cost operations are an IAM-authenticated REST API with [OpenAPI documents](docs/openapi/README.md) and [client examples](docs/client-examples/README.md).
  `cdk.json` turns the schedulers, storage backends and optional services on or off, and the [fork guide](docs/FORKING.md) moves a copy into your own repository.
  Manifold Bio's Regatta scheduler is built on that API ([put your own scheduler on top](docs/LEARNING_PATH.md#builder-put-your-own-scheduler-on-top)).

<details>
<summary><b>How GCO compares with running the clusters yourself</b></summary>

| Challenge | Traditional Approach | With GCO |
|-----------|---------------------|--------------|
| GPU availability | Manually check each region | Capacity tools and auto-region workflows compare configured regions |
| Node provisioning | Pre-provision or wait for scaling | EKS Auto Mode provisions on-demand; a Region can add an AWS PCS Slurm cluster or SageMaker HyperPod instance groups with their own health monitoring and node replacement |
| Multi-region ops | Manage clusters separately | One platform across unlimited SDK-known Regions in one partition |
| Authentication | Configure per-cluster access | IAM-based, uses existing AWS credentials |
| Job outputs | Lost unless persisted | EFS/FSx and per-region S3 available to every job that mounts or writes them |
| Inference serving | Deploy and manage per-region | Deploy once across selected Regions; global failover in `aws` |
| Failover | Manual intervention required | Automatic via [Global Accelerator](https://docs.aws.amazon.com/global-accelerator/latest/dg/what-is-global-accelerator.html) in `aws`; explicit regional selection elsewhere |

**When to use GCO:**

- You need to run GPU workloads (training, inference, batch processing)
- Your work has to stay in one Region (its data, a Capacity Block or reservation, a residency rule) and you want the same API, queues, schedulers and inference serving there ([Workloads that must stay in one Region](docs/CONCEPTS.md#workloads-that-must-stay-in-one-region))
- You run bursts of GPU work that outgrow one Region's capacity, like [Manifold Bio's protein design campaigns](#in-production-at-manifold-bio)
- You want to deploy inference endpoints across multiple regions with a single command
- You want multi-region redundancy without managing multiple clusters
- You prefer [IAM](https://docs.aws.amazon.com/IAM/latest/UserGuide/introduction.html) authentication over kubeconfig management
- You need job outputs to persist after completion
- You run Slurm workloads and want AWS to run the controller ([AWS PCS](docs/PCS.md)), or you want GPU nodes that are health-checked and replaced for you ([SageMaker HyperPod](docs/HYPERPOD.md)), behind the same API

**What it does.**
Spins up [EKS Auto Mode](docs/CONCEPTS.md#eks-auto-mode) clusters across any number of SDK-known [CloudFormation](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/Welcome.html) Regions in one [AWS partition](https://docs.aws.amazon.com/whitepapers/latest/aws-fault-isolation-boundaries/partitions.html).
In commercial `aws`, [Global Accelerator](docs/CONCEPTS.md#global-routing) provides latency-aware [anycast routing](https://www.cloudflare.com/learning/cdn/glossary/anycast-network/) and automatic failover behind the global workload API; other partitions (`aws-cn`, `aws-us-gov` and `aws-eusc`) use IAM-authenticated regional workload APIs while retaining the aggregate global API.
You name the target Region or `--auto-region` selects it from capacity signals, EKS Auto Mode provisions matching nodes from the built-in `system` and `general-purpose` [NodePools](https://karpenter.sh/docs/concepts/nodepools/) plus project-managed GPU x86, GPU ARM,
inference, [EFA](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/efa.html), [Mooncake](https://kvcache-ai.github.io/Mooncake/) EFA, [Neuron](https://awsdocs-neuron.readthedocs-hosted.com/en/latest/), and CPU NodePools, and shared storage persists workload outputs.
Network routing never substitutes for live GPU-capacity placement.

A Region can also attach an [AWS PCS](docs/PCS.md) cluster — Slurm's controller run by AWS, EC2 node groups launched from zero, reached through the same `gco slurm` surface as Slinky — and a [SageMaker HyperPod](docs/HYPERPOD.md) cluster whose instance groups join the EKS cluster as nodes with HyperPod's deep health checks and automatic node replacement.

**Why it's different.**
Capacity-aware placement tools and auto-region workflows, partition-aware authenticated routing, full-stack observability ([CloudWatch](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/WhatIsCloudWatch.html) dashboards, alarms, [SNS](https://docs.aws.amazon.com/sns/latest/dg/welcome.html)),
and a [CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) app validated across the full curated configuration matrix in CI.
Read [Core Concepts](docs/CONCEPTS.md) for the ideas behind it, and follow the [Learning Path](docs/LEARNING_PATH.md) to learn it hands-on, Kubernetes included.

</details>

## Get started

The steps below are the fast path.
To learn GCO one idea at a time instead, follow the [Learning Path](docs/LEARNING_PATH.md): it starts with a level that costs nothing, then takes you through a first job, a GPU job, shared storage and pipelines, and on to tracks for ML engineers, operators, platform engineers and builders.

### Prerequisites

- An AWS account you can create infrastructure in, with credentials the AWS CLI can use.
  The commands that call the GCO API also need an IAM policy that allows `execute-api:Invoke` on it; administrator credentials have it ([Regional API Mode](docs/CLI.md#regional-api-mode))
- Git and a container runtime: [Docker](https://docs.docker.com/reference/), [Finch](https://runfinch.com/) or [Podman](https://podman.io/docs) ([Colima](https://github.com/abiosoft/colima) also works)

The CLI container brings everything else — Python 3.14, Node.js 26, CDK, [kubectl](https://kubernetes.io/docs/reference/kubectl/), the [AWS CLI](https://aws.amazon.com/cli/) with the Session Manager plugin, and Docker CLI + [Buildx](https://github.com/docker/buildx) — at pinned versions.
A host install is possible but advanced; see *More ways to run GCO* below.

### Deploy

```bash
git clone https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws.git
cd global-capacity-orchestrator-on-aws
./scripts/install-cli-container.sh   # builds the CLI container and installs the `gco` shell function
source ~/.zshrc                      # or ~/.bashrc — the script prints which file it updated
gco stacks deploy-all -y             # stands up every Region in cdk.json; billing starts here
```

`deploy-all` bootstraps CDK where needed, deploys the global control plane and one regional stack per Region, and then installs the cluster add-ons in the background.

### Run your first workload

```bash
gco capacity check --instance-type g4dn.xlarge --region us-east-1   # where is capacity right now?
gco jobs submit-sqs examples/simple-job.yaml --region us-east-1     # submit a job over SQS
gco jobs list --all-regions                                         # watch it run
gco jobs logs hello-gco -n gco-jobs -r us-east-1                    # read its output
```

Serve a model from every Region with one command:

```bash
gco inference deploy my-llm -i vllm/vllm-openai:v0.35.0 --gpu-count 1 -e MODEL=Qwen/Qwen2.5-1.5B-Instruct
gco inference status my-llm                # rollout state in every Region
gco inference invoke my-llm -p "Hello"     # an OpenAI-compatible completion
gco inference scale my-llm --replicas 3    # scale it out
```

### Let an agent drive

```bash
gco autopilot                     # default Claude Code session
gco autopilot --engine codex      # or an OpenAI Codex session
gco autopilot --engine opencode   # or an OpenCode session (Kimi K3)
```

Every engine runs on [Amazon Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/what-is-bedrock.html) with your AWS credentials and the [GCO MCP server](gco_mcp/README.md) plus the [recommended companion MCP servers](gco_mcp/README.md#recommended-companion-mcp-servers) wired in, so you can simply ask: *"deploy everything"*, *"where is p5 capacity cheapest right now?"*
The [Autopilot Guide](docs/AUTOPILOT.md) covers sessions, opt-in tool groups and dry runs.

### Clean up

```bash
gco stacks destroy-all -y   # destroys every stack, then sweeps known leftovers
```

Teardown is not an account-wide emptiness guarantee: retained ECR repositories, resources configured for retention, and unexpected resources can remain.
Each regional stack also keeps the KMS key that encrypted its cluster's Secrets, which is billed until you [schedule its deletion](docs/CLI.md#the-eks-secrets-key-a-regional-stack-retains).
See [`gco stacks destroy-all`](docs/CLI.md#gco-stacks-destroy-all) for the exact cleanup scope.

<details>
<summary><b>More ways to run GCO</b>: the CLI container in depth, an interactive shell, or a host install</summary>

**The CLI container.**
GCO pins exact versions of a lot of Python packages ([CDK](https://docs.aws.amazon.com/cdk/v2/guide/work-with-cdk-python.html), [AWS SDKs](https://pypi.org/project/boto3/), [FastAPI](https://fastapi.tiangolo.com/), [mypy](https://mypy-lang.org/), [Ruff](https://docs.astral.sh/ruff/), etc.),
and installing them on top of an existing Python environment is the most common source of "it doesn't install" reports.
The CLI container ships a fully resolved environment so you skip the whole problem, and [`scripts/install-cli-container.sh`](./scripts/install-cli-container.sh) means you never hand-write a `docker run …` or live inside an interactive container shell:

```bash
./scripts/install-cli-container.sh   # builds gco-dev from Dockerfile.cli + installs the `gco` shell function
source ~/.zshrc                      # or ~/.bashrc — the script prints which file it updated
gco --help                           # every command now runs inside the container, against your checkout
```

The script detects your container runtime, builds the `gco-dev` image from [Dockerfile.cli](./Dockerfile.cli) (re-running rebuilds it, so a stale image is refreshed automatically — pass `--no-build` to skip),
wires up the correct socket pass-through, and installs an idempotent `gco` shell *function* (not a bare alias, so arguments and pipes forward correctly and a TTY is attached only when one is present) into your profile.
Re-run it whenever you switch runtimes, or use `--print` to preview the function, `--runtime <name>` to force one, and `--rc <path>` to target a specific profile.
To move an existing deployment to a newer release later, [`gco upgrade`](docs/UPGRADING.md) checks out the release tag, rebuilds this image, and cycles the stacks in one pass.

The function shares your container runtime's Docker-compatible socket with every `gco` call because `gco stacks deploy-all` needs it: through your host daemon it builds and bundles the [Lambda](https://docs.aws.amazon.com/lambda/latest/dg/welcome.html) function assets (as `linux/amd64`, cross-built via Buildx so this works on Apple Silicon / arm64) and —
when the [Volcano](https://volcano.sh/) image mirror is enabled in [cdk.json](./cdk.json) — mirrors third-party images from Docker Hub into your [ECR](https://docs.aws.amazon.com/AmazonECR/latest/userguide/what-is-ecr.html) before the Helm install runs.
The same socket backs `gco images build` / `push`.
This is host-socket pass-through, not Docker-in-Docker: anyone with access to the container has root-equivalent access to the host Docker daemon, so keep the container on a trusted host.
The setup script finds that socket for Docker (including rootless Docker and Docker contexts), Podman and Finch by running the CLI image with each likely path mounted, and prints which one it shares; `--socket PATH` names it yourself and `--no-socket` shares none.
For Podman and Finch's finch-daemon, which have no BuildKit API, the function also sets `DOCKER_BUILDKIT=0`.

**An interactive container shell.**
Build the image yourself and drop into it, running `gco` from inside — handy for ad-hoc tools and exploration.
The `-v /var/run/docker.sock:/var/run/docker.sock` mount gives the container's [Docker CLI](https://www.docker.com/products/cli/) access to your host daemon for the asset builds and image mirroring described above (Colima users: see the header of `Dockerfile.cli` for the socket path):

```bash
docker build -f Dockerfile.cli -t gco-dev .
docker run -it --rm \
  -v ~/.aws:/root/.aws:ro \
  -v $(pwd):/workspace \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -w /workspace \
  gco-dev
```

**A host install (advanced).**
Host installs are the advanced, non-recommended path: GCO's exact pins frequently fail to resolve on top of an existing Python environment (`ResolutionImpossible`).
If you still want one, use a clean virtual environment or pipx — the [Quick Start](QUICKSTART.md) has both recipes:

```bash
pipx install -e .
```

A host install additionally needs:

- Python 3.14+ and Node.js 26 (use `.nvmrc`)
- npm 12.2.3 and the repository's locked tooling graph: run `npm ci --ignore-scripts --no-audit --no-fund` at the repository root; `gco` prefers its local `node_modules/.bin/cdk` over a global CLI
- A **clean** Python virtual environment or pipx — GCO pins exact versions of many packages, so installing into an existing environment commonly fails with dependency-resolver errors.
  If you hit `ResolutionImpossible`, switch to the CLI container instead of debugging your local environment.

</details>

<details>
<summary><b>After you deploy</b>: add-ons converge in the background, <code>gco status</code> shows the whole fleet, and kubectl is optional</summary>

> **Heads up — Helm charts finish installing in the background.**
> When `deploy-all` reports the cluster `CREATE_COMPLETE`, the scheduler/operator Helm charts (KEDA, Volcano, KubeRay, cert-manager, Kueue, …) have only been *kicked off*; they converge asynchronously and can take **10–30+ minutes** to all become ready.
> This is intentional — a slow chart never rolls back the cluster.
> Track progress with `gco stacks addons status -r <region>` and re-converge any failures with `gco stacks addons install -r <region>`.
> See [docs/CUSTOMIZATION.md](docs/CUSTOMIZATION.md#helm-chart-configuration).

<!-- -->

> **The whole fleet in one view.**
> `gco status` gathers the stacks, add-on convergence, queue depth, jobs, capacity and inference endpoints of every Region into one report.
> Each section reports its own status, so one failed read doesn't hide the rest.
> Add `--watch 10` to keep it refreshing, or `--fail-on-findings` to make it exit non-zero when it finds an error.
> See [Status Commands](docs/CLI.md#status-commands).

<!-- -->

> **Optional: kubectl access.**
> The EKS API endpoint is `PRIVATE` by default and most users never need kubectl — submit jobs through [SQS](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/welcome.html) or [API Gateway](https://docs.aws.amazon.com/apigateway/latest/developerguide/welcome.html) instead.
> When you do, `gco cluster tunnel --via-ssm auto` reaches the private endpoint from your laptop over SSM and `gco stacks access -r <region>` grants your IAM principal an EKS access entry; `gco cluster doctor` checks both.
> See [docs/CUSTOMIZATION.md](docs/CUSTOMIZATION.md#eks-cluster-configuration).

</details>

<details>
<summary><b>Every way to submit a job</b>: SQS, the global queue, the REST API, or kubectl, plus templates, pipelines and webhooks</summary>

Submit a job using whichever path fits your setup — via SQS (recommended), via the global [DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Introduction.html) queue, via API Gateway, or directly through kubectl:

```bash
gco jobs submit-sqs examples/simple-job.yaml --region us-east-1
gco queue submit examples/simple-job.yaml --region us-east-1
gco jobs submit examples/simple-job.yaml --region us-east-1
gco jobs submit-direct examples/simple-job.yaml -r us-east-1   # kubectl; add --via-ssm auto from outside the VPC
```

For work you repeat, save a manifest with `{{parameter}}` placeholders as a template and run jobs from it, chain dependent jobs into a pipeline, and get a call when a job finishes:

```bash
gco templates create job.yaml -n train -p epochs=3                # store the manifest and its default values
gco templates run train -n train-0001 -r us-east-1 -p epochs=10   # a job from it, with one value overridden
gco dag run examples/pipeline-dag.yaml -r us-east-1               # steps in dependency order; a failed step skips its dependents
gco webhooks create -u https://example.com/hook -e job.failed     # job events posted to your endpoint (-s signs them with HMAC)
```

See [Templates](docs/CLI.md#templates-commands), [DAG](docs/CLI.md#dag-commands) and [Webhooks](docs/CLI.md#webhooks-commands) in the CLI Reference.

</details>

<details>
<summary><b>Every way to host inference</b>: a managed endpoint in every Region, Mooncake prefill/decode, a canary, an agent, a manifest in one Region, or a batch job</summary>

`gco inference deploy` is the main path.
It records the endpoint in a global DynamoDB table, and the inference monitor in each target Region creates the Deployment, Service and optional autoscaler, keeps them reconciled, and reports their state.
[vLLM](https://docs.vllm.ai/en/latest/) and [SGLang](https://docs.sglang.ai/) get a strict adapter through `--framework`; [Triton](https://docs.nvidia.com/deeplearning/triton-inference-server/user-guide/docs/index.html) and any other containerized server deploy without one.
The Triton image doesn't start the server on its own, so its `--extra-args` run `tritonserver` against the model repository uploaded to the model registry:

```bash
gco inference deploy vllm-qwen -i vllm/vllm-openai:v0.35.0 --gpu-count 1 -e MODEL=Qwen/Qwen2.5-1.5B-Instruct
gco inference deploy sglang-qwen -i lmsysorg/sglang:v1.0.1 --framework sglang --port 30000 --gpu-count 1 -e MODEL=Qwen/Qwen2.5-1.5B-Instruct
gco models upload ./triton-repo --name triton-repo
gco inference deploy triton-models -i nvcr.io/nvidia/tritonserver:26.11-py3 --health-path /v2/health/ready --gpu-count 1 \
  --model-source $(gco models uri triton-repo) --extra-args tritonserver --extra-args=--model-repository=/models/triton-models
```

- **Placement and scaling**: every deployed Region by default, or the ones you name with `-r`.
  `--gpu-type g5.xlarge` prefers an instance type, `--accelerator neuron` targets Trainium and Inferentia, `--capacity-type spot` runs on Spot capacity, and `--min-replicas`, `--max-replicas` and `--autoscale-metric` scale on CPU or memory through the HPA, or on GPU utilization through [KEDA](https://keda.sh/).
- **Model weights**: downloaded from Hugging Face at startup (`-e MODEL=<model id>`, which vLLM receives as `--model`), or synced to every Region from the S3 model registry (`gco models upload ./weights --name qwen`, then `--model-source $(gco models uri qwen) -e MODEL=/models/<endpoint name>`).
  These examples use ungated models; for a gated one, upload the weights rather than passing a Hugging Face token with `-e`, which is stored in plain text.
  Other server flags go in `--extra-args`, one token each (`--extra-args=--max-model-len --extra-args 4096`).
- **Mooncake**: `--mooncake-mode disaggregated` splits prefill and decode into separately sized roles (`--prefill-replicas`, `--decode-replicas`, and later `gco inference set-topology`).
  `store` adds a shared KV-cache store in each Region, each endpoint keeping its own entries in it, and `both` combines the two.
  See [Disaggregated Inference](docs/INFERENCE.md#disaggregated-inference-mooncake).
- **New versions**: `gco inference canary <name> -i <image> --weight 10` sends 10% of requests to the new image until you `promote` or `rollback` it, and `update-image` replaces the image outright.
- **From an agent**: the [GCO MCP server](gco_mcp/README.md#inference-endpoints) has tools to deploy (Mooncake included), scale, canary and call endpoints, and `gco autopilot` drives them from a prompt.
- **One Region, by hand**: `gco jobs submit-direct examples/inference-vllm.yaml -r us-east-1` (or `inference-sglang.yaml`, `inference-triton.yaml`) applies a plain Deployment and Service for a quick test.
  Each manifest uses the same name as the matching command above, so try one or the other in a Region.
  Nothing registers it with the inference monitor, so `gco inference` does not manage it and the `/inference/` route does not reach it; each example's header shows how to reach it with `kubectl port-forward` through the cluster tunnel.
- **Batch inference**: an offline run over a dataset is an ordinary job, so submit it through any path in the block above.
  Its pods request `nvidia.com/gpu` or `aws.amazon.com/neuron` the way [`examples/gpu-job.yaml`](examples/gpu-job.yaml) and [`examples/inferentia-job.yaml`](examples/inferentia-job.yaml) do.

Call a managed endpoint with `gco inference invoke vllm-qwen -p "Hello"` (add `--stream` to stream the reply), or send SigV4-signed requests to `<ApiEndpoint>/inference/vllm-qwen/v1/chat/completions`, signed for the Region in the `ApiEndpoint` host (see the [API reference](docs/API.md#invoking-an-endpoint)).
Triton takes tensors rather than a prompt: `gco inference invoke triton-models --path /v2/models/<model>/infer -d '<KServe v2 request>'`.
Outside the commercial `aws` partition, call the Region's regional API instead.
The [Inference Guide](docs/INFERENCE.md) has the details for each path.

</details>

The [Quick Start Guide](QUICKSTART.md) walks through every step with the output to expect, and the [CLI Reference](docs/CLI.md) lists every command.

## See it running

Real terminal recordings, not mock-ups. Each one is reproducible from the script linked beneath it.

<details>
<summary>🎬 Live demo recording — fleet status, capacity discovery, four schedulers, shared storage, vector search and live LLM inference</summary>

![A recorded gco session: fleet status, capacity discovery, four schedulers, shared storage, a vector search and live LLM inference](demo/live_demo.gif)

*A real `gco` session, reproducible from [`demo/live_demo.py`](demo/live_demo.py): fleet status, capacity discovery, four schedulers plus KEDA, shared storage, a globally replicated vector store and live LLM inference ([walkthrough](demo/LIVE_DEMO.md) · [re-record](demo/record_demo.py))*

</details>

<details>
<summary>📦 Deploy recording</summary>

![GCO Deploy](demo/deploy.gif)

*Fresh `gco stacks deploy-all -y --enable fsx_lustre,valkey,aurora_pgvector,vector_store,slurm,yunikorn` from a clean account — the six add-ons ship disabled in `cdk.json` because each bills continuously, so the recording enables them for one run through [run-scoped overrides](docs/CUSTOMIZATION.md#run-scoped-enablement-overrides) ([re-record](demo/record_deploy.py))*

</details>

<details>
<summary>🗑️ Destroy recording</summary>

![GCO Destroy](demo/destroy.gif)

*Full teardown with `gco stacks destroy-all -y --enable fsx_lustre,valkey,aurora_pgvector,vector_store,slurm,yunikorn`, repeating the deploy's overrides so it evaluates the same app ([re-record](demo/record_destroy.py))*

</details>

<details>
<summary>🤖 <a href="https://code.claude.com/docs/en/overview">Claude Code</a> Autopilot recording — the default engine, ready in one command</summary>

![GCO Autopilot with Claude Code](demo/autopilot-claude-code.gif)

*A real session: `gco autopilot` launches [Claude Code](https://code.claude.com/docs/en/overview) on [Amazon Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/what-is-bedrock.html) (GCO's default Claude Opus profile) with the [GCO MCP server](gco_mcp/README.md) + [companion MCPs](gco_mcp/README.md#recommended-companion-mcp-servers) wired in,
and it answers from the project's own MCP tools ([docs](docs/AUTOPILOT.md) · [re-record](demo/record_autopilot.py)).*

</details>

<details>
<summary>🤖 <a href="https://developers.openai.com/codex/cli">OpenAI Codex</a> Autopilot recording — the Codex engine, ready in one command</summary>

![GCO Autopilot with OpenAI Codex](demo/autopilot-codex.gif)

*A real Bedrock-backed `gco autopilot --engine codex --no-companions` session using a least-privilege recording profile: required GCO MCP, only `find_docs`/`read_resource`, no built-in shell, and no trust or approval prompts.
A normal `gco autopilot --engine codex` launch includes the recommended companions ([docs](docs/AUTOPILOT.md) · [re-record](demo/record_autopilot.py) with `DEMO_ENGINE=codex DEMO_MODE=live`).*

</details>

<details>
<summary>🤖 <a href="https://opencode.ai/docs/">OpenCode</a> Autopilot recording — the OpenCode engine on Kimi K3, ready in one command</summary>

![GCO Autopilot with OpenCode](demo/autopilot-opencode.gif)

*A real Bedrock-backed `gco autopilot --engine opencode --no-companions` session (Moonshot AI's Kimi K3) using a least-privilege recording profile: only the GCO MCP `find_docs`/`read_resource` tools, every built-in OpenCode tool denied, and no permission prompts.
A normal `gco autopilot --engine opencode` launch includes the recommended companions and OpenCode's ordinary tool set behind an ask-first permission floor ([docs](docs/AUTOPILOT.md) · [re-record](demo/record_autopilot.py) with `DEMO_ENGINE=opencode DEMO_MODE=live`).*

</details>

## Install the MCP server

GCO ships with the **GCO MCP server** — an [MCP server](gco_mcp/) exposing 159 tools by default (up to 221 with feature flags) that index the whole project: docs, examples, source code, K8s manifests, and scripts.
Connect it to an AI-powered IDE with [MCP](https://modelcontextprotocol.io/) support and explore GCO conversationally — *"How does region recommendation work?"*, *"Walk me through the inference deployment flow"* — or let it drive real operations.
One click adds it (pinned to the latest release, no clone needed) to your client; [`uv`](https://docs.astral.sh/uv/getting-started/installation/) and AWS credentials are the only prerequisites.
Other clients and options: [setup guide](gco_mcp/README.md#setup).

<!-- markdownlint-disable MD013 -->
<!-- BEGIN MCP INSTALL TABLE (generated by scripts/bump_version.py; edit there) -->
<table>
  <tr>
    <th><a href="https://kiro.dev/docs/mcp/">Kiro</a></th>
    <th><a href="https://docs.grok.com/build/agents-window/mcp">Grok Build</a></th>
    <th><a href="https://code.visualstudio.com/docs/copilot/chat/mcp-servers">VS Code</a></th>
  </tr>
  <tr>
    <td><a href="https://kiro.dev/launch/mcp/add?name=gco&config=%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22--python%22%2C%223.14%22%2C%22--from%22%2C%22git%2Bhttps%3A%2F%2Fgithub.com%2Faws-solutions-library-samples%2Fglobal-capacity-orchestrator-on-aws.git%40v9.14.0%22%2C%22gco-mcp%22%5D%7D"><img src="https://kiro.dev/images/add-to-kiro.svg" alt="Add to Kiro"></a></td>
    <td><a href="https://cursor.com/install-mcp?name=gco&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyItLXB5dGhvbiIsIjMuMTQiLCItLWZyb20iLCJnaXQraHR0cHM6Ly9naXRodWIuY29tL2F3cy1zb2x1dGlvbnMtbGlicmFyeS1zYW1wbGVzL2dsb2JhbC1jYXBhY2l0eS1vcmNoZXN0cmF0b3Itb24tYXdzLmdpdEB2OS4xNC4wIiwiZ2NvLW1jcCJdfQ%3D%3D"><img src="https://img.shields.io/badge/Add_to-Grok_Build-FF9900?style=flat-square" alt="Add to Grok Build" height="28"></a></td>
    <td><a href="https://insiders.vscode.dev/redirect/mcp/install?name=gco&config=%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22--python%22%2C%223.14%22%2C%22--from%22%2C%22git%2Bhttps%3A%2F%2Fgithub.com%2Faws-solutions-library-samples%2Fglobal-capacity-orchestrator-on-aws.git%40v9.14.0%22%2C%22gco-mcp%22%5D%7D"><img src="https://img.shields.io/badge/Install_on-VS_Code-FF9900?style=flat-square" alt="Install on VS Code" height="28"></a></td>
  </tr>
</table>
<!-- END MCP INSTALL TABLE -->
<!-- markdownlint-enable MD013 -->

## Architecture Overview

<a href="images/gco-architecture-multi-region.svg"><img src="images/gco-architecture-multi-region.svg" alt="GCO multi-region reference architecture" width="100%"></a>

*Figure 1: GCO multi-region reference architecture — global control plane and workload entry*

One CDK app deploys a **global control plane** (the API Gateway entry point, Global Accelerator in `aws`, shared DynamoDB state, the model bucket and monitoring) and **one regional stack per Region**: an EKS Auto Mode cluster with GCO's platform services, NodePools, storage and job queue.
[Architecture Details](docs/ARCHITECTURE.md) is the full deep dive, and the [AWS Solutions Guidance](https://docs.aws.amazon.com/solutions/eks-automode-clusters-with-global-capacity-orchestrator-on-aws/) presents the reference architecture in the AWS Solutions Library.

<details>
<summary><b>The multi-Region workflow</b>, step by step</summary>

The generated reference architecture shows the commercial `aws` workload path.
Other partitions retain the global aggregate API but route workload control and inference through each Region's IAM-authenticated bridge.

1. **DevOps / Platform engineers** own the deployment. They configure the platform through [cdk.json](./cdk.json) and drive everything from the `gco` CLI.
2. The **[AWS CDK app](./app.py)** synthesises and deploys the GCO stacks with a single `gco stacks deploy-all`, provisioning the global control plane and one regional stack per target region.
3. **Users** submit jobs and inference requests through the `gco` [CLI](./cli/), which signs every call with **AWS [SigV4](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv.html)** credentials.
4. In commercial `aws`, **Amazon [API Gateway](https://aws.amazon.com/api-gateway/)** is edge-optimized and is the global workload and aggregate entry point.
   In other partitions it is regional and aggregate-only.
   Every exposed method enforces **IAM (SigV4) authentication** before integration.
5. In `aws`, route-specific **[AWS Lambda proxies](./lambda/api-gateway-proxy/)** sign workload requests with a short-lived [HMAC](https://www.okta.com/identity-101/hmac/) envelope derived from a rotating **AWS [Secrets Manager](https://docs.aws.amazon.com/secretsmanager/latest/userguide/intro.html)** key; `/api/v1/*` stays buffered while `/inference/*` streams.
   Other partitions omit these global workload proxies and use equivalent [VPC](https://docs.aws.amazon.com/vpc/latest/userguide/what-is-amazon-vpc.html) [proxies](./lambda/regional-api-proxy/) behind the regional APIs.
6. In `aws`, **AWS Global Accelerator** routes workload requests over the AWS backbone to a healthy registered Region. Other partitions create no accelerator resources.
7. A regional internal **AWS [Application Load Balancer](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/introduction.html)** terminates deployment-local private-root TLS from either Global Accelerator (`aws`) or the regional VPC proxy, then re-encrypts to TLS-only proxy sidecars on the platform API pods.
   Each sidecar hot-reloads its projected certificate and forwards decrypted traffic only over pod loopback.
8. Each region runs an **Amazon EKS Auto Mode cluster** with built-in `system` and `general-purpose` NodePools plus project-managed GPU, inference, EFA, Mooncake EFA, Neuron, and CPU NodePools.
   Platform services include the Cost Monitor, Health Monitor, Manifest Processor, Queue Processor, Inference Monitor, and dedicated Inference Proxy, each built from its own stage of [`service_images/Dockerfile.service`](./service_images/Dockerfile.service).
9. **Shared state** sits outside the Regions, in the global and monitoring stacks: [DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Introduction.html) tables for the job queue, inference endpoints and capacity history, and the model-weights and cluster-shared S3 buckets.
   The [capacity poller](./lambda/capacity-poller/README.md), a scheduled Lambda, records Spot placement scores, Capacity Block offerings and launch outcomes for `gco capacity` to read, and the monitoring stack holds the CloudWatch dashboard, control-plane alarms and their alert topic.

</details>

<details>
<summary><b>The regional architecture</b>: one Region's EKS Auto Mode data plane, step by step</summary>

<a href="images/gco-architecture-regional.svg"><img src="images/gco-architecture-regional.svg" alt="GCO regional EKS reference architecture" width="100%"></a>

*Figure 2: GCO regional reference architecture — EKS Auto Mode data plane and regional services*

1. An internal **Application Load Balancer** created from the shared `gco-system/gco-gateway` Gateway API resources accepts only HTTPS/443 with a rotating regional ACM leaf, then re-encrypts target traffic to cert-manager-backed HTTPS listeners on the cluster API services.
   ALB target TLS provides confidentiality; HMAC proves trusted-proxy key possession and request integrity on protected paths, while API Gateway IAM authenticates the original caller.
2. The **Amazon EKS Auto Mode cluster** is the heart of the regional stack, hosting platform services and user workloads with a private API endpoint by default.
3. **NodePools** provision capacity on demand: built-in `system` and `general-purpose`, plus [`gpu-x86-pool`](./lambda/kubectl-applier-simple/manifests/40-nodepool-gpu-x86.yaml), [`gpu-keep-warm-pool`](./lambda/kubectl-applier-simple/manifests/47-nodepool-gpu-keep-warm.yaml),
   [`gpu-arm-pool`](./lambda/kubectl-applier-simple/manifests/41-nodepool-gpu-arm.yaml), [`gpu-inference-pool`](./lambda/kubectl-applier-simple/manifests/42-nodepool-inference.yaml), [`gpu-efa-pool`](./lambda/kubectl-applier-simple/manifests/43-nodepool-efa.yaml),
   [`mooncake-efa-pool`](./lambda/kubectl-applier-simple/manifests/46-nodepool-mooncake-efa.yaml), [`neuron-pool`](./lambda/kubectl-applier-simple/manifests/44-nodepool-neuron.yaml), and [`cpu-general-pool`](./lambda/kubectl-applier-simple/manifests/45-nodepool-cpu-general.yaml).
   Opt-in [Local Zone pools](./lambda/kubectl-applier-simple/manifests/48-nodepool-local-zones.yaml) add a CPU and a GPU pool for each AWS Local Zone in cdk.json `local_zones`, used only by work submitted with `--local-zone` or `--allow-local-zones` ([LOCAL_ZONES.md](docs/LOCAL_ZONES.md)).
4. **Workloads and platform services** run across [namespaces](./lambda/kubectl-applier-simple/manifests/00-namespaces.yaml): `gco-system` ([Health Monitor](./gco/services/health_monitor.py), [Manifest Processor](./gco/services/manifest_processor.py), [Queue Processor](./gco/services/queue_processor.py),
   [Inference Monitor](./gco/services/inference_monitor.py), [Inference Proxy](./gco/services/inference_api.py), and the [Cost Monitor](./gco/services/cost_monitor.py) when cost monitoring is on, as it is by default) and `gco-jobs` / `gco-inference` (training and batch jobs, inference endpoints, and job DAG pipelines).
5. **Storage and data services** back workloads: Amazon EFS, optional FSx for Lustre (whose directories can [link to S3 prefixes](docs/CUSTOMIZATION.md#link-fsx-to-s3-with-data-repository-associations)), optional Valkey, optional [Aurora](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/CHAP_AuroraOverview.html) [pgvector](https://github.com/pgvector/pgvector),
   and [KMS](https://aws.amazon.com/kms/)-encrypted [Amazon S3](https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html) buckets: the Region's own regional-shared bucket, its [persistent bucket](docs/REGIONAL_PERSISTENT_BUCKET.md), which `gco upgrade` keeps and where datasets are copied, plus the cluster-shared and model-weights buckets the global stack owns.
6. An always-deployed **Regional API Gateway bridge** gives the aggregator a SigV4-authenticated path to the VPC Lambda and internal ALB.
   Region-pinned commands use it too, and it is the required workload ingress outside `aws`; every caller needs `execute-api:Invoke` in its own IAM policy.
7. The bridge's **[regional API proxy Lambda](./lambda/regional-api-proxy/)** runs in the VPC's private subnets and forwards each authenticated call to the internal ALB.
8. **Regional AWS services** complete the stack: [Amazon SQS](https://aws.amazon.com/sqs/) for job ingestion, the shared [DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Introduction.html) tables, which live in the global Region,
   and [Amazon CloudWatch](https://docs.aws.amazon.com/cloudwatch/) [metrics](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/working_with_metrics.html) and [logs](https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/WhatIsCloudWatchLogs.html).
9. **Opt-in capacity backends** sit beside the NodePools: with the `pcs` block the regional stack creates an [AWS PCS](docs/PCS.md) Slurm cluster or connects to one you run, and with the `hyperpod` block [SageMaker HyperPod](docs/HYPERPOD.md) instance groups join the EKS cluster as GPU nodes.

</details>

<details>
<summary><b>The generated CDK diagram</b> of every deployed resource, and how the figures and diagrams are built</summary>

![Generated GCO infrastructure architecture](diagrams/infra_diagrams/full-architecture.png)

*Figure 3: Generated CDK architecture for the global control plane and regional EKS data planes*

Regenerate the full architecture and every per-stack view with [`python diagrams/infra_diagrams/generate.py`](./diagrams/infra_diagrams/generate.py).
The generator synthesizes the current CDK app through [cdk-dia](https://github.com/pistazie/cdk-dia) so the committed diagrams track the deployed resource graph.
See [`diagrams/infra_diagrams/README.md`](diagrams/infra_diagrams/README.md) for per-stack flags (`--stack global|api-gateway|regional|regional-api|monitoring|analytics|all`).

Figures 1, 2 and 4 are drawn by [`diagrams/reference_diagrams/`](diagrams/reference_diagrams/README.md), which is their only source.
Figure 2 reads its NodePools and platform services from the [Kubernetes manifests](./lambda/kubectl-applier-simple/manifests/README.md), so `python diagrams/generate.py --check` fails when one is added, renamed or removed and the figure was not regenerated; regenerate all three with `python diagrams/generate.py --reference-only`.

Flowcharts of Lambda handlers, CLI commands, stack constructors, and MCP control paths live under [`diagrams/code_diagrams/`](diagrams/code_diagrams/README.md).
After changing a charted function, regenerate its charts with `python diagrams/generate.py --code-only` and commit them with the change; edits elsewhere in a charted file need no regeneration ([how freshness works](diagrams/code_diagrams/README.md#freshness)).
Add newly charted functions to [`diagrams/code_diagrams/_targets.py`](./diagrams/code_diagrams/_targets.py).

The HTTP API surface has its own catalogue: [`diagrams/api_specs/`](diagrams/api_specs/README.md) holds one spec sheet per surface — the two AWS API Gateways, the in-cluster Gateway (the internal ALB) and the four FastAPI services —
with endpoint tables, parameters, request bodies, responses, component schemas and, for the gateways, each route's Lambda backend and the hops to the Service that answers; all rendered from generated OpenAPI documents ([`docs/openapi/`](docs/openapi/README.md): the services' own exports, the API Gateway stacks read at CDK synthesis, and the HTTPRoute composed with the service documents).
The catalogue index embeds an [interaction diagram](diagrams/api_specs/README.md#how-the-surfaces-fit-together) of how the gateways, the Lambda proxies and the services fit together, drawn from the same documents.
The sheets are also the wiki's [API reference](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/api/), and a Swagger UI console for each document is published at [`/swagger/`](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/swagger/).
Regenerate with `python diagrams/generate.py --api-only` after refreshing the documents (`python scripts/generate_openapi.py`, `python scripts/generate_api_gateway_openapi.py`, `python scripts/generate_cluster_gateway_openapi.py`); `python diagrams/generate.py --check` fails when a route, rule or model changed without the sheets.

</details>

### Security Model

Six complementary controls protect every backend request: IAM authentication at API Gateway, TLS trust separation, a request-bound HMAC, private backend exposure, freshness and integrity validation in the backend middleware, and IRSA / EKS Pod Identity for pod-level AWS access.

<details>
<summary><b>The six controls</b> in detail</summary>

Six complementary controls protect backend requests:

1. **IAM authentication** — API Gateway validates AWS credentials with SigV4.
2. **TLS trust separation** — API Gateway uses AWS-managed TLS; proxy-to-ALB traffic uses a deployment-local private root and explicit `backend.<project>.gco.internal` SNI/hostname verification;
   the in-cluster hops behind the ALB (cost monitor, OpenCost, model endpoints, metrics scrapes) use a cluster-local cert-manager CA that every client verifies against ([In-cluster TLS](docs/ARCHITECTURE.md#in-cluster-tls)).
3. **Request-bound HMAC** — a trusted Lambda signs the version, timestamp, nonce, method, exact target, and body digest with a rotating key that is never transmitted.
   HMAC provides integrity/freshness/replay defense, not encryption.
4. **Private backend exposure** — regional ALBs are internal and the EKS API endpoint is private by default.
5. **Freshness and integrity validation** — backend [middleware](./gco/services/auth_middleware.py) rejects stale, altered, or replayed envelopes.
6. **[IRSA](https://docs.aws.amazon.com/eks/latest/userguide/iam-roles-for-service-accounts.html) / [EKS Pod Identity](https://docs.aws.amazon.com/eks/latest/userguide/pod-identities.html)** — pods receive scoped AWS permissions without static workload credentials.

</details>

<details>
<summary><b>The authenticated request flow</b>, per partition</summary>

<a href="images/gco-architecture-security.svg"><img src="images/gco-architecture-security.svg" alt="GCO security controls and request flow" width="100%"></a>

*Figure 4: GCO security model — the six controls and the hops of a request where each one acts*

```text
Commercial `aws` request flow:
User → API Gateway (AWS TLS + SigV4) → Lambda (HMAC)
  → Global Accelerator (TCP/443 pass-through) → internal ALB (private-root TLS)
  → pod TLS proxy (re-encrypted HTTPS) → AuthenticationMiddleware (pod loopback)

Other partitions:
User → Regional API Gateway (AWS TLS + SigV4) → VPC Lambda (HMAC)
  → internal ALB (private-root TLS)
  → pod TLS proxy (re-encrypted HTTPS) → AuthenticationMiddleware (pod loopback)
```

Every Region's API bridge is required for aggregator fan-out, and
[region-pinned calls](docs/CUSTOMIZATION.md#regional-api-gateway-aggregation-bridge-and-direct-regional-access)
use it directly. Neither API's resource policy admits the account as a whole:
a caller needs an IAM policy of its own that allows `execute-api:Invoke`
([examples](docs/iam-policies/README.md)).

</details>

## Key Features

Everything GCO does, grouped by area; expand one for the details and its guide.

<details>
<summary><b>Compute and orchestration</b>: NodePools for every accelerator, Slurm on AWS PCS, SageMaker HyperPod capacity, four submission paths, distributed training, pipelines and Helm-managed schedulers</summary>

- **EKS Auto Mode** with automatic node provisioning — no pre-scaling needed
- **GPU and accelerator support** through [`gpu-x86-pool`](./lambda/kubectl-applier-simple/manifests/40-nodepool-gpu-x86.yaml), [`gpu-keep-warm-pool`](./lambda/kubectl-applier-simple/manifests/47-nodepool-gpu-keep-warm.yaml) (keeps a GPU node between short Jobs submitted with `--keep-warm`; see [GPU_KEEP_WARM.md](docs/GPU_KEEP_WARM.md)),
  [`gpu-arm-pool`](./lambda/kubectl-applier-simple/manifests/41-nodepool-gpu-arm.yaml), [`gpu-inference-pool`](./lambda/kubectl-applier-simple/manifests/42-nodepool-inference.yaml), [`gpu-efa-pool`](./lambda/kubectl-applier-simple/manifests/43-nodepool-efa.yaml),
  [`mooncake-efa-pool`](./lambda/kubectl-applier-simple/manifests/46-nodepool-mooncake-efa.yaml), and [`neuron-pool`](./lambda/kubectl-applier-simple/manifests/44-nodepool-neuron.yaml), plus built-in and [project-scoped CPU pools](./lambda/kubectl-applier-simple/manifests/45-nodepool-cpu-general.yaml).
- **Opt-in Local Zone capacity**: CPU and GPU pools in the AWS Local Zones named in cdk.json `local_zones`, for instances and Capacity Blocks a Region's Availability Zones do not have; only work submitted with `--local-zone` or `--allow-local-zones` runs there ([LOCAL_ZONES.md](docs/LOCAL_ZONES.md)).
  Only families on the [EKS Auto Mode supported instance list](https://docs.aws.amazon.com/eks/latest/userguide/automode-learn-instances.html#auto-supported-instances) can launch at any one time;
  the pools deliberately list newer families (such as `g7`/`g7e`) ahead of that support so they come online without a GCO release — see [which instance types can actually launch](docs/CUSTOMIZATION.md#which-instance-types-can-actually-launch)
- **Reserved capacity**: `gco capacity find-blocks` ranks Capacity Block offerings across Regions and `gco capacity reserve` buys one; `gco capacity create-reservation` creates an On-Demand Capacity Reservation;
  `gco capacity find-training-plans` ranks SageMaker Training Plan offerings (the reserved capacity a [HyperPod](docs/HYPERPOD.md) instance group launches into) and `gco capacity training-plans` lists the plans you hold.
  `gco nodepools create-capacity-block` and `gco nodepools create-odcr` then generate an EKS Auto Mode NodeClass bound to the reservation and a NodePool that launches into it, for you to apply with kubectl; pods reach it with the `karpenter.sh/nodepool: <name>` node selector — see [Nodepools Commands](docs/CLI.md#nodepools-commands)
- **On-Demand launch outcomes**: the capacity poller reads this account's CloudTrail `CreateFleet` events (EKS Auto Mode, AWS PCS) in every polled Region and records, per watched instance type, the On-Demand and Spot pools EC2 refused for lack of capacity and the instances it launched.
  `gco capacity check` uses the last two hours of them in its On-Demand estimate, a signal no EC2 API gives ([launch outcomes](lambda/capacity-poller/README.md#launch-outcomes))
- **Capacity Block alerts**: with `historical.capacity_block_alerts` on, the poller publishes to an SNS topic (the global stack's `CapacityBlockAlertTopicArn` output) when Capacity Block offerings appear for a watched instance type.
  Each message covers one Region and gives the `gco capacity find-blocks` command for each new offer ([Capacity Block alerts](lambda/capacity-poller/README.md#capacity-block-alerts))
- **Capacity providers**: `gco capacity providers` lists the read-only capacity sources GCO can read and `gco capacity provider NAME` reads one: the built-in `runai` (an [NVIDIA Run:ai](docs/RUNAI.md) control plane) or any provider an installed Python package registers in the `gco.capacity_providers` entry-point group.
  Their rows are observations, never submitted to and never ranked with AWS Regions ([how to write one](cli/capacity/providers/README.md), [ADR 0008](docs/adr/0008-capacity-provider-interface.md))
- **Slurm on AWS PCS**: the `pcs` block has the regional stack create a managed [AWS Parallel Computing Service](docs/PCS.md) cluster (node groups with EFA, placement groups, Spot and Capacity Blocks, queues, a login node over SSM, shared EFS home) or connect to one you run;
  `gco slurm <command> --backend pcs`, the `/api/v1/slurm/*` routes and the `slurm_*` MCP tools work against it exactly as against Slinky
- **Capacity-aware Slurm placement**: `gco slurm submit --auto-region` and `gco capacity recommend-region --backend pcs` rank the Regions running AWS PCS on cluster health, node-group headroom and the Slurm queue, and, where no Slurm node is idle, on how likely EC2 is to launch the nodes.
  They read the Spot placement score for a Spot node group and the On-Demand estimate (this account's own launch outcomes first) for an On-Demand one; a signal that cannot be read is listed and never counts against a Region ([Across Regions](docs/PCS.md#using-the-cluster))
- **SageMaker HyperPod capacity**: the `hyperpod` block has the regional stack create an EKS-orchestrated [HyperPod](docs/HYPERPOD.md) cluster whose instance groups join the cluster as labelled, tainted GPU nodes with deep health checks, a health-monitoring agent and automatic node replacement;
  work reaches them through the `gco-hyperpod` Kueue queue or `gco inference deploy --capacity-type hyperpod`, and `gco capacity find-training-plans` finds the reserved capacity they can launch into
- **Multiple submission methods**: API Gateway, SQS queues, DynamoDB job queue, or direct kubectl, each to the Region you name;
  `--auto-region` on `gco jobs submit-sqs`, `gco dag run` and `gco templates run` picks the deployed Region that ranks highest on capacity for the work instead ([Choosing where work runs](docs/CONCEPTS.md#choosing-where-work-runs))
- **Distributed training** via [Kubeflow Trainer v2](https://github.com/kubeflow/trainer) (on by default): multi-node PyTorch through the `TrainJob` API against platform-shipped runtimes, validated end to end by the same security pipeline as every other submission, with optional Kueue gang admission — see the [Distributed Training Guide](docs/DISTRIBUTED_TRAINING.md)
- **Job pipelines (DAGs)**: Multi-step ML pipelines with dependency ordering and failure handling
- **Helm-managed ecosystem**: mandatory KEDA; [EFA](https://docs.aws.amazon.com/eks/latest/userguide/device-management-efa.html) and [Neuron](https://docs.aws.amazon.com/eks/latest/userguide/device-management-neuron.html) device plugins; Volcano, [KubeRay](https://docs.ray.io/en/latest/cluster/kubernetes/index.html), [Kubeflow Trainer](https://github.com/kubeflow/trainer),
  [cert-manager](https://cert-manager.io/docs/), [kube-prometheus-stack](https://github.com/prometheus-community/helm-charts/tree/main/charts/kube-prometheus-stack) (on by default with cluster observability), and Kueue; opt-in Slurm/Slinky, YuniKorn, [Argo CD](docs/GITOPS.md), [Crossplane](docs/CROSSPLANE.md) with its Crossview dashboard, and the NVIDIA device plugin that comes with HyperPod

</details>

<details>
<summary><b>Inference serving</b>: multi-Region vLLM, SGLang and Triton endpoints, canaries, model weights, Spot and autoscaling</summary>

- **Multi-region inference**: Deploy endpoints across regions with a single command.
  Each supported framework has an example whose header carries the `gco inference deploy` command, plus a single-Region manifest for a quick test:
  [vLLM](https://docs.vllm.ai/en/latest/) ([example](examples/inference-vllm.yaml)), [SGLang](https://docs.sglang.ai/) ([example](examples/inference-sglang.yaml)), and [Triton](https://docs.nvidia.com/deeplearning/triton-inference-server/user-guide/docs/index.html) ([example](examples/inference-triton.yaml))
- **Requests reach a Region that runs the endpoint**: for an endpoint deployed to only some Regions, `gco inference invoke` and `gco inference health` send the request to the regional API of one of those Regions instead of letting Global Accelerator pick one without it.
  A Region that does not run an endpoint answers with a 404 that names the Regions that do ([Requests That Name No Region](docs/INFERENCE.md#requests-that-name-no-region))
- **Canary deployments**: A/B test new model versions with weighted traffic routing
- **Model weight management**: [Central S3 bucket](docs/INFERENCE.md#model-weight-management) with [KMS](https://docs.aws.amazon.com/kms/latest/developerguide/overview.html) encryption, automatic sync to each region
- **Spot instance support**: Run inference on spot GPUs for significant cost savings
- **Autoscaling**: the HPA scales on CPU and memory, and [KEDA](https://keda.sh/) on GPU utilization

</details>

<details>
<summary><b>Networking and security</b>: Global Accelerator, SigV4, cdk-nag policy packs, NetworkPolicies, verified in-cluster HTTPS and EFA</summary>

- **Global Accelerator**: Single anycast endpoint with automatic failover
- **IAM authentication**: SigV4 at the API Gateway — no kubeconfig distribution
- **Infrastructure policy validation**: [cdk-nag](https://github.com/cdklabs/cdk-nag) v3 rule packs for AWS Solutions, HIPAA, NIST 800-53, PCI DSS, and Serverless findings (these checks are not certifications)
- **Network policies**: Default-deny with explicit allow rules for all service communication
- **Verified in-cluster HTTPS**: every hop GCO owns inside a cluster (cost monitor, OpenCost, model endpoints, prefill/decode, Grafana's admin API, metrics scrapes) is TLS from a sidecar with a cert-manager leaf, verified by the client against one cluster-local CA — see [In-cluster TLS](docs/ARCHITECTURE.md#in-cluster-tls)
- **EFA support**: Optional Elastic Fabric Adapter for high-bandwidth distributed training and [NIXL](https://github.com/ai-dynamo/nixl)-based inference (toggle on/off)

</details>

<details>
<summary><b>Storage and data</b>: EFS, two shared S3 buckets, a persistent bucket per Region, FSx for Lustre, Valkey, Aurora pgvector and a globally replicated vector store</summary>

- **EFS**: Shared elastic storage for job outputs that persist after pod termination
- **Shared S3 buckets**: two always-on, KMS-encrypted buckets that every job pod can read and write.
  The [Regional Shared Bucket](docs/REGIONAL_SHARED_BUCKET.md) lives in each cluster's own Region, so checkpoints and other large writes never cross a Region.
  The single [Cluster Shared Bucket](docs/CLUSTER_SHARED_BUCKET.md) is reachable from every Region and from SageMaker Studio.
  `gco storage list` shows each bucket's alias, and `gco storage sync regional-shared:us-east-1 ./data --direction upload` copies files in
- **[Regional Persistent Bucket](docs/REGIONAL_PERSISTENT_BUCKET.md)**: an S3 bucket in each Region that `gco upgrade` leaves in place, for outputs that must outlive the upgrade's rebuild of the regional stack; on in the shipped `cdk.json`
- **[Datasets in every Region](docs/REGIONAL_PERSISTENT_BUCKET.md#datasets)**: `gco datasets sync imagenet s3://my-datasets/imagenet/ --all-regions` copies an S3 prefix server-side into `datasets/imagenet/` of each Region's persistent bucket, copying only missing, resized or newer objects, and writes a manifest once a Region's copy is complete.
  Jobs read their own Region's copy, which survives `gco upgrade`, and `gco datasets status` shows which Regions hold a copy and whether the copies agree ([commands](docs/CLI.md#datasets-commands))
- **FSx for Lustre**: Optional high-performance parallel file system for ML training (toggle on/off), linked to S3 through its own [import and export paths](docs/CUSTOMIZATION.md#configure-fsx-storage) or through up to 8 [data repository associations](docs/CUSTOMIZATION.md#link-fsx-to-s3-with-data-repository-associations).
  Each association is a directory that imports from an S3 prefix automatically and, if you ask, exports to it; associations are the only S3 link a `PERSISTENT_2` file system takes
- **Valkey cache**: Optional serverless key-value cache for prompt caching and session state
- **Aurora pgvector**: Optional serverless vector database for RAG, semantic search, and embedding storage
- **Vector store**: Optional globally replicated DynamoDB vector index over an S3-ingested document corpus — drop files in, search from every region (`gco vector`)

</details>

<details>
<summary><b>Operations</b>: Autopilot, cost visibility and analytics, Spot-aware scheduling, MLflow, monitoring, tracing, GitOps, Crossplane and EKS Capabilities</summary>

- **In-place upgrades** (opt-in): `gco upgrade --in-place` moves a deployment to a new release without destroying the regional stacks.
  It updates each stack through a change set that runs only when it neither deletes nor replaces a stateful resource, and stops before the first one that would; see [In place, without a teardown](docs/UPGRADING.md#in-place-without-a-teardown)
- **[Multi-engine Autopilot](docs/AUTOPILOT.md)**: launch Claude Code by default with `gco autopilot`, OpenAI Codex with `gco autopilot --engine codex`, or OpenCode with `gco autopilot --engine opencode`; every engine uses Amazon Bedrock with the GCO MCP server and recommended companion MCPs preconfigured
- **Cost visibility**: Track spend by service, region, and workload via [Cost Explorer](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-what-is.html) integration
- **Cost monitoring & analytics** (on by default): per-cluster [OpenCost](https://opencost.io/) with a [Grafana](https://grafana.com/docs/grafana/latest/) cost dashboard, scheduled [Parquet](https://parquet.apache.org/docs/) cost reports to a central S3 bucket, and cross-region [Athena](https://docs.aws.amazon.com/athena/latest/ug/what-is.html) analytics via `gco costs k8s` —
  see [Cost Monitoring Guide](docs/COST_MONITORING.md)
- **Spot price-aware scheduling**: central-queue jobs can set a max spot price per instance type and dispatch only when the market clears it
- **MLflow experiment tracking** (on by default with observability): an in-cluster [MLflow](https://mlflow.org/) tracking server per region — run artifacts to S3 via a prefix-scoped IAM role, metadata on EBS, reached with `gco monitoring open --service mlflow` — see [MONITORING.md](docs/MONITORING.md#mlflow-experiment-tracking)
- **Auto-bootstrap**: CDK bootstrap runs automatically for new regions during deploy
- **Multi-region monitoring**: the `gco-monitoring` stack's cross-region CloudWatch dashboard, CloudWatch alarms with SNS alerts in every Region that has them, complemented by per-cluster Prometheus/Grafana [cluster observability](./docs/MONITORING.md)
- **Distributed tracing** (on by default, 5% sampled): the four API services export OpenTelemetry spans straight to [AWS X-Ray](https://docs.aws.amazon.com/xray/latest/devguide/aws-xray.html) with no collector, searchable in CloudWatch Transaction Search, and every service log line carries the matching trace id — see [Distributed tracing](docs/MONITORING.md#distributed-tracing)
  It is off in the [partitions without CloudWatch Transaction Search](docs/PARTITIONS.md#gaps-by-partition).
- **GitOps with Argo CD** (off by default): a self-managed [Argo CD](https://argo-cd.readthedocs.io/en/stable/) per regional cluster, installed from the upstream chart in namespaced mode and fenced to the job namespaces by a `gco-tenants` `AppProject` and matching RBAC;
  point it at a repository path per cluster from `cdk.json`, let the repo server autoscale, and open the UI over the private endpoint with `gco gitops open` — see [GitOps with Argo CD](docs/GITOPS.md)
- **Crossplane** (off by default): a self-managed [Crossplane](https://docs.crossplane.io/) v2 and the Crossview dashboard, whose namespaced composite resources compose tenant workloads in the job namespaces only (`gco crossplane open`) — see [Crossplane](docs/CROSSPLANE.md)
- **EKS Capabilities** (off by default): attach the AWS-managed [ACK](https://aws-controllers-k8s.github.io/docs/) and [kro](https://kro.run/) capabilities per regional cluster from `cdk.json`, with IAM roles that carry only the permissions you configure and the tenant RBAC kro composes with; `gco stacks capabilities status` reports drift — see [EKS Capabilities](docs/EKS_CAPABILITIES.md)

</details>

<details>
<summary><b>ML and analytics environment</b>: SageMaker Studio, EMR Serverless and Cognito for notebook analytics</summary>

- **ML & Analytics Environment**: Optional [SageMaker](https://docs.aws.amazon.com/sagemaker/latest/dg/whatis.html) Studio domain + [EMR Serverless](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/emr-serverless.html) + [Cognito](https://docs.aws.amazon.com/cognito/latest/developerguide/what-is-amazon-cognito.html) user pool for interactive notebook analytics,
  with an always-on `Cluster_Shared_Bucket` that all cluster jobs can read and write.
  Off by default — enable with `gco analytics enable`.
  See [Analytics Guide](docs/ANALYTICS.md).

</details>

<details>
<summary><b>Mission and Swarm</b>: goal-directed iteration loops, and supervised fleets of them, with deterministic verdicts and budget caps</summary>

Goal-directed iteration loop for orchestrated workflows.
The operator declares a natural-language directive plus machine-checkable success criteria, a tool allowlist, and a budget; Mission runs five-phase iterations (propose → execute → observe → evaluate → decide) until a verdict is reached.
Off by default — enable with `GCO_ENABLE_MISSION=true`.
See [Mission Guide](docs/MISSION.md).

- **Deterministic verdict cascade** with optional advisory LLM sampling (MCP host or Amazon [Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/what-is-bedrock.html)).
  Sampling shapes only the next strategy; it never moves the verdict.
- **Budget caps** on iterations and wall clock — the engine terminates cleanly when any cap fires. Cost guardrails live out-of-band via AWS Budgets and Cost Anomaly Detection at the account level.
- **Scripted strategies** opt-in: an AST-validated Python sandbox with bounded duration and memory limits.
- **CLI + MCP surface**: the `gco mission` command group (including the chained `gco mission run` that scaffolds criteria and drives a session to completion in one call, and `gco mission memory` for the session-memory index) with matching MCP tools, plus three `mission://sessions/{id}` resource templates.

**Swarm** runs a supervised fleet of Missions.
One orchestrator session spawns concurrent child Missions and finishes when its own criteria, evaluated over the children's results, reach a verdict.
Off by default — enable with `GCO_ENABLE_SWARM=true`.
See [Swarm Guide](docs/SWARM.md).

- **Hard limits on the fleet**: a cap on live children (`--max-children`, default 3), a shared pool of child iterations (`--child-iteration-pool`, default 15), a bound on how many advance at once, and a finite iteration and wall-clock budget for every child.
  Children can't spawn children, and two live children can't share a tool that changes state unless you allow it.
- **The same deterministic verdicts**: orchestrator and child verdicts come from the unchanged Mission cascade.
  Sampling is advisory: it suggests which children to propose and how to reword a failed child's directive, and every spawn still passes the full admission checks.
- **Review, then run**: `gco swarm scaffold-plan` drafts a validated plan without starting anything, `gco swarm run --directive "..."` scaffolds, starts and drives the fleet in one call, and `gco swarm status` and `gco swarm abort` follow or stop it.
  The six `swarm_*` MCP tools mirror these.
  The [quickstart](docs/SWARM.md#quickstart-no-aws-required) completes a whole fleet with no AWS credentials.

</details>

## AWS Services in this Guidance

GCO is published in the AWS Solutions Library as the [Guidance for EKS AutoMode Clusters with Global Capacity Orchestrator on AWS](https://docs.aws.amazon.com/solutions/eks-automode-clusters-with-global-capacity-orchestrator-on-aws/).
It is built from 32 AWS services.

<details>
<summary><b>Every AWS service GCO uses, and what for</b></summary>

| AWS Service | Usage |
|-------------|-------|
| [Amazon API Gateway](https://aws.amazon.com/api-gateway/) | IAM-authenticated (SigV4) REST entry point for job submission and inference |
| [Amazon Athena](https://aws.amazon.com/athena/) | Cross-region cost analytics — a KMS-enforced workgroup queried by `gco costs k8s` |
| [Amazon Aurora](https://aws.amazon.com/rds/aurora/) | Optional Serverless v2 PostgreSQL with pgvector for RAG and semantic search |
| [Amazon Bedrock](https://aws.amazon.com/bedrock/) | Multi-engine Autopilot (`gco autopilot` for Claude Code, `--engine codex` for OpenAI Codex, or `--engine opencode` for OpenCode), the optional AI capacity advisor (`gco capacity ai-recommend` / `predict`), and Mission strategy sampling |
| [Amazon CloudWatch](https://aws.amazon.com/cloudwatch/) | Metrics, logs, alarms, dashboards, Container Insights for GPU utilization, and Transaction Search for the API services' trace spans |
| [Amazon Cognito](https://aws.amazon.com/cognito/) | Optional user pool authenticating analytics users to presigned Studio sessions |
| [Amazon DynamoDB](https://aws.amazon.com/dynamodb/) | Inference endpoint desired-state store, job queue state, and template storage |
| [Amazon EC2](https://aws.amazon.com/ec2/) | Accelerated instance fleet (EKS Auto Mode nodes and the launch templates a managed PCS cluster's node groups launch from) plus the capacity APIs behind `gco capacity` — spot placement scores, spot price history, On-Demand Capacity Reservations, and Capacity Blocks for ML |
| [Amazon ECR](https://aws.amazon.com/ecr/) | Container image registry with cross-region replication for platform and user images |
| [Amazon EFS](https://aws.amazon.com/efs/) | Shared elastic storage for job outputs, model weights, and inter-pod data sharing |
| [Amazon EKS](https://aws.amazon.com/eks/) | Kubernetes control plane and Auto Mode compute (GPU, [Trainium](https://aws.amazon.com/ai/machine-learning/trainium/), [Inferentia](https://aws.amazon.com/ai/machine-learning/inferentia/), CPU nodepools); optional [EKS Capabilities](https://docs.aws.amazon.com/eks/latest/userguide/capabilities.html) — the AWS-managed ACK and kro — attached per cluster |
| [Amazon ElastiCache (Valkey)](https://aws.amazon.com/elasticache/) | Optional serverless key-value cache for prompt caching and session state |
| [Amazon EMR Serverless](https://aws.amazon.com/emr/serverless/) | Optional Spark application paired with the Studio domain for large-scale notebook analytics |
| [Amazon FSx for Lustre](https://aws.amazon.com/fsx/lustre/) | Optional high-performance parallel file system for ML training workloads |
| [Amazon S3](https://aws.amazon.com/s3/) | Model weight storage (KMS-encrypted), cluster shared bucket, CDK asset staging |
| [Amazon SageMaker AI](https://aws.amazon.com/sagemaker/) | Optional Studio domain for interactive notebook analytics (`gco analytics enable`); optional [HyperPod](docs/HYPERPOD.md) clusters orchestrated by the regional EKS cluster (`hyperpod` block), and the Training Plan offerings `gco capacity find-training-plans` searches |
| [Amazon SNS](https://aws.amazon.com/sns/) | Alert notifications for drift detection, health issues, and capacity events |
| [Amazon SQS](https://aws.amazon.com/sqs/) | Regional job ingestion queue with dead-letter queue and KEDA-driven scale-to-zero consumer |
| [Amazon VPC](https://aws.amazon.com/vpc/) | Network isolation with public/private subnets, NAT Gateways, and VPC endpoints |
| [AWS CDK](https://aws.amazon.com/cdk/) | Infrastructure as code — synthesizes, validates ([cdk-nag](https://github.com/cdklabs/cdk-nag)), and deploys all stacks |
| [AWS Certificate Manager](https://aws.amazon.com/certificate-manager/) | Stable regional certificate ARNs; rotating deployment-local ALB leaf certificates are reimported into them |
| [AWS Cost Explorer](https://aws.amazon.com/aws-cost-management/aws-cost-explorer/) | Cost tracking by service, region, and workload via the `gco costs` commands |
| [AWS Global Accelerator](https://aws.amazon.com/global-accelerator/) | Anycast endpoint with health-based cross-region routing and automatic failover |
| [AWS Glue](https://aws.amazon.com/glue/) | Data Catalog database and table (partition projection) over the Parquet cost reports — no crawlers or scheduled repair jobs |
| [AWS IAM](https://aws.amazon.com/iam/) | IRSA roles for pod-level AWS access, service roles, the per-type roles the optional EKS Capabilities assume, and SigV4 authentication |
| [AWS KMS](https://aws.amazon.com/kms/) | Encryption keys for S3 model buckets, EFS, application secrets, and the backend TLS root secret |
| [AWS Lambda](https://aws.amazon.com/lambda/) | HMAC-signing proxy functions, Global Accelerator registration, manifest application, and Helm chart installation orchestration |
| [AWS Parallel Computing Service](https://aws.amazon.com/pcs/) | Optional managed Slurm cluster per Region (`pcs` block): the controller, `slurmrestd` and accounting run by AWS, EC2 compute node groups and queues created by the regional stack, reached through `gco slurm <command> --backend pcs` |
| [AWS Secrets Manager](https://aws.amazon.com/secrets-manager/) | Rotating HMAC signing key plus the KMS-encrypted deployment-local TLS root state |
| [AWS Step Functions](https://aws.amazon.com/step-functions/) | Orchestrates Helm chart installs — one state per chart with per-chart retry and backoff |
| [AWS X-Ray](https://aws.amazon.com/xray/) | OpenTelemetry traces of the four API services (OTLP endpoint, stored through CloudWatch Transaction Search) and active tracing for the Lambda functions |
| [Elastic Load Balancing](https://aws.amazon.com/elasticloadbalancing/) | Internal Application Load Balancers provisioned from the shared Gateway API resources; terminate deployment-local private-root TLS |

</details>

## Sample Cost Table

A single-Region deployment with default settings costs roughly **$565 a month** (about $0.77 an hour) before any workload runs.
About $210 of that is managed services, mainly the EKS control plane, two NAT gateways, the internal ALB and Global Accelerator.
The rest is the EC2 capacity that runs GCO's own services, schedulers and observability stack: their pods request about 7 vCPU and 12 GiB, which EKS Auto Mode places on about five `c6a.large` nodes.
GPU instances dominate real spend and scale with the hours they run (one On-Demand `g5.xlarge` around the clock is about $792 a month in `us-east-1`, with its EKS Auto Mode fee), and multi-Region deployments scale linearly.
`gco costs summary` tracks what you actually spend.

<details>
<summary><b>Itemized monthly estimate</b>, US East (N. Virginia) pricing</summary>

The following estimates are for a single-region deployment with default settings. Multi-region deployments scale linearly. Costs vary by region, instance type, and utilization.

| Resource | Configuration | Estimated Monthly Cost (USD) |
|----------|--------------|------------------------------|
| EKS cluster | 1 cluster (Auto Mode) | ~$73 |
| Platform nodes | ~5 `c6a.large` in the Auto Mode `general-purpose` NodePool for GCO's services, schedulers and observability stack: $0.0765/hr each plus $0.0092/hr Auto Mode management | ~$313 |
| EBS volumes | An 80 GiB gp3 root volume per platform node, plus 75 GiB of gp3 for Prometheus, Grafana, MLflow and Alertmanager | ~$38 |
| NAT Gateways | 2 (high availability) | ~$66 |
| Application Load Balancer | 1 (shared by all services) | ~$22 |
| Global Accelerator | 1 accelerator + data transfer | ~$18 + transfer |
| Lambda functions | 17 functions, minimal invocations | < $1 (often $0 within free tier) |
| [Step Functions](https://docs.aws.amazon.com/step-functions/latest/dg/welcome.html) | ~10 state transitions per deploy | < $1 |
| DynamoDB | On-demand, low throughput | ~$5 |
| SQS | Standard queue, low message volume | < $1 |
| S3 | Model storage (varies with model size) | ~$2 (10 GB + API requests) |
| EFS | Elastic storage (varies with usage) | ~$3 (10 GB stored) |
| CloudWatch | Logs, metrics, Container Insights | ~$15 |
| ECR | Image storage + replication | ~$5 |
| Secrets Manager | 2 secrets with managed lifecycle (HMAC key and backend TLS root) | < $2 |
| **Subtotal (platform, no GPU workloads)** | | **~$565/month** |
| GPU instances (example) | 1× g5.xlarge On-Demand, 24/7 (us-east-1), with Auto Mode management | ~$792 |
| GPU instances (Spot) | 1× g5.xlarge Spot, 24/7 (us-east-1), with Auto Mode management | ~$550–$710 |

**Notes:**

- The platform subtotal (~$565/month) is what an idle deployment costs. It grows only a little with load, when the API services scale out.
- The platform node count follows from the resource requests of the default services and add-ons.
  Optional schedulers and features add nodes: a deployment with every optional scheduler enabled ran eight.
- GPU costs dominate and scale with the number of instances and hours run. Use `gco costs summary` to track actual spend.
- GPU estimates assume a g5.xlarge in us-east-1: $1.006/hr On-Demand, $0.68 to $0.89/hr on Spot depending on the Availability Zone (Spot prices change hourly), plus $0.0785/hr of EKS Auto Mode management, over 730 hours.
- Optional services (FSx, Valkey, Aurora, EKS Capabilities — billed per capability-hour) add additional cost depending on configuration.
- The cost table above uses US East (N. Virginia) prices from the AWS Price List API and Spot price history as of November 2026.

</details>

## Supported AWS Regions

GCO deploys to any AWS Region in the `aws`, `aws-cn`, [GovCloud](https://aws.amazon.com/govcloud-us/) (`aws-us-gov`) or [European Sovereign Cloud](https://aws.eu/) (`aws-eusc`) partitions, as many as you list in `cdk.json` under `deployment_regions.regional`, all from one partition.
Each partition lacks some features GCO uses; [AWS Partitions](docs/PARTITIONS.md) lists them and what the synth does about each.
GPU availability varies by Region, so `gco capacity recommend-region --gpu` is a good first stop.

<details>
<summary><b>Adding a Region</b></summary>

```json
// cdk.json
{
  "context": {
    "deployment_regions": {
      "regional": ["us-east-1", "eu-west-1", "ap-northeast-1"]
    }
  }
}
```

Then redeploy: `gco stacks deploy-all -y` (or run `gco stacks regions add <region> -y` first instead of editing the file).
CDK bootstrap runs automatically for new regions.
Inference endpoints you already deployed keep their Region lists; `gco inference add-region <name> <region>` serves one from the new Region too.
Retiring a Region is covered in [Removing a Region](docs/CUSTOMIZATION.md#removing-a-region).

GPU instance availability varies by region.
Use `gco capacity check -i <instance-type> -r <region>` or `gco capacity recommend-region --gpu` to find regions with available GPU capacity before deploying workloads.

[AWS PCS](docs/PCS.md) and [SageMaker HyperPod](docs/HYPERPOD.md) are offered in a subset of Regions; `gco stacks pcs preflight` and `gco stacks hyperpod preflight` (which `gco stacks deploy` runs for a Region with either on) report a Region that cannot host them before anything is created.

> A regional stack can be deployed to any CloudFormation Region known to the installed AWS SDK.
> Add or remove Regions in `deployment_regions.regional`; all configured Regions must belong to one AWS partition, and GCO imposes no count limit.

</details>

## Documentation

| Your Goal | Read This |
|-----------|-----------|
| Deploy GCO and run a first job | [Quick Start Guide](QUICKSTART.md) |
| Learn GCO step by step, from a free first look to GPU jobs, shared storage and inference | [Learning Path](docs/LEARNING_PATH.md) |
| Understand what GCO does and the ideas behind it | [Core Concepts](docs/CONCEPTS.md) |
| See how the system fits together | [Architecture Details](docs/ARCHITECTURE.md) |
| Read the official AWS Solutions Library overview and reference architecture | [AWS Solutions Guidance](https://docs.aws.amazon.com/solutions/eks-automode-clusters-with-global-capacity-orchestrator-on-aws/) |
| Let Claude Code, OpenAI Codex, or OpenCode drive GCO from your terminal | [Autopilot Guide](docs/AUTOPILOT.md) |
| Understand the project's north star and decision priorities | [Project Tenets](TENETS.md) |
| Browse every guide in one place | [Documentation Index](docs/README.md) |

**Prefer a website?** The [project wiki](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/)
is a short orientation site — what GCO is, how it works, what you can run, and
where to go deeper — published from this repository with the live coverage
reports for
[Python](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/python-coverage/),
[Bash](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/bash-coverage/) and
[Node.js](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/nodejs-coverage/)
embedded.

<details>
<summary><b>Day-to-day operations</b></summary>

| Your Goal | Read This |
|-----------|-----------|
| CLI commands and usage | [CLI Reference](docs/CLI.md) |
| Deploy inference endpoints | [Inference Guide](docs/INFERENCE.md) |
| Run multi-node distributed training | [Distributed Training Guide](docs/DISTRIBUTED_TRAINING.md) |
| Use the REST API directly | [API Reference](docs/API.md) |
| Fix issues | [Troubleshooting](docs/TROUBLESHOOTING.md) |
| Respond to incidents | [Operational Runbooks](docs/RUNBOOKS.md) |
| Track and analyze workload cost | [Cost Monitoring Guide](docs/COST_MONITORING.md) |
| Run interactive notebook analytics | [Analytics Guide](docs/ANALYTICS.md) |
| Drive a goal-directed iteration loop | [Mission Guide](docs/MISSION.md) |
| Supervise a fleet of Missions | [Swarm Guide](docs/SWARM.md) |
| Perform routine maintenance & upgrades | [Maintenance Guide](docs/MAINTENANCE.md) |

</details>

<details>
<summary><b>Customization and development</b></summary>

| Your Goal | Read This |
|-----------|-----------|
| Add regions, tune nodepools, enable FSx | [Customization Guide](docs/CUSTOMIZATION.md) |
| Run Slurm on a managed AWS PCS cluster | [Slurm on AWS PCS](docs/PCS.md) |
| Add SageMaker HyperPod GPU capacity to a Region | [SageMaker HyperPod](docs/HYPERPOD.md) |
| Reconcile tenant workloads from Git with Argo CD | [GitOps with Argo CD](docs/GITOPS.md) |
| Publish your own platform APIs with Crossplane | [Crossplane](docs/CROSSPLANE.md) |
| Attach AWS-managed ACK or kro | [EKS Capabilities](docs/EKS_CAPABILITIES.md) |
| Choose a scheduler for your workload | [Schedulers & Orchestrators](docs/SCHEDULERS.md) |
| Mirror Docker Hub images into ECR (Volcano) | [Image Mirror](docs/IMAGE_MIRROR.md) |
| Configure the SQS queue processor | [Queue Processor Config](docs/CUSTOMIZATION.md#queue-processor-sqs-consumer) |
| Contribute to the project | [Contributing](CONTRIBUTING.md) |
| Take GCO into your own repository | [Forking Guide](docs/FORKING.md) |
| API client examples (Python, curl, AWS CLI) | [Client Examples](docs/client-examples/README.md) |
| IAM policy templates | [IAM Policies](docs/iam-policies/README.md) |
| Demo walkthroughs, recordings, and re-record scripts | [Demo Starter Kit](demo/README.md) |

</details>

## Project Tenets

GCO is guided by the prioritized [project tenets](TENETS.md), beginning with workload,
data, and account safety and anchored by the north star **One API. Every Accelerator.
Any Region You Choose.** The tenets define how the project resolves trade-offs across truthful
state, security, regional behavior, accelerator policy, automation, recovery,
operations, cost, and maintainability. Earlier tenets outrank later ones; durable
exceptions require an [Architecture Decision Record](docs/adr/README.md).

## Project Structure

<details>
<summary><b>Repository layout</b></summary>

```text
.
├── app.py                               # CDK app entry point
├── TENETS.md                            # Prioritized project principles and north-star guidance
├── cdk.json                             # CDK configuration (regions, features, thresholds)
├── pyproject.toml                       # Project metadata, dependencies, and CLI installation
│
├── .github/                             # CI workflows, composite actions, CI-only scripts and scanner configs (AUTOMATION.md maps it)
├── cli/                                 # GCO CLI (jobs, stacks, capacity, inference, costs, DAGs)
├── demo/                                # Recorded CLI demos (GIFs + asciinema sources) with walkthroughs and re-record scripts
├── diagrams/                            # Auto-generated architecture diagrams (infra_diagrams/), code flowcharts (code_diagrams/), API spec sheets (api_specs/)
├── docs/                                # Documentation (architecture, CLI, API, inference, customization, analytics)
├── examples/                            # Example manifests (jobs, inference, Ray, Volcano, Kueue, Slurm, YuniKorn)
├── gco/
│   ├── config/                          # Configuration loader with validation
│   ├── models/                          # Data models for k8s clusters, health monitor, inference monitor and manifest processor
│   ├── services/                        # K8s services (health/inference monitors, inference proxy, manifest/queue processors)
│   └── stacks/                          # CDK stacks (global, API gateway, regional with its PCS and HyperPod constructs, regional API gateway, monitoring, analytics)
│       └── constants.py                 # Pinned versions: EKS addons, Lambda runtime, Aurora and Valkey engines
│
├── lambda/                              # Lambda functions
│   ├── analytics-cleanup/               # Custom resource that deletes Studio user profiles + EFS access points on stack destroy
│   ├── analytics-presigned-url/         # Generates presigned SageMaker Studio URLs for Cognito-authenticated users
│   ├── api-gateway-proxy/               # API Gateway → Global Accelerator proxy
│   ├── capacity-poller/                 # Scheduled EC2 capacity snapshots for the historical-capacity surface
│   ├── capacity-supportability/         # Scheduled EC2 Capacity Manager supportability snapshots (display-only, gated by historical.supportability.enabled)
│   ├── cross-region-aggregator/         # Cross-region job/health aggregation
│   ├── drift-detection/                 # Scheduled drift checks against deployed CDK stacks
│   ├── ga-registration/                 # Global Accelerator endpoint registration
│   ├── helm-installer/                  # Installs Helm charts (schedulers, cert-manager)
│   │   └── charts.yaml                  # Helm chart configuration (schedulers, cert-manager)
│   ├── helm-orchestrator/               # Custom-resource provider that starts and polls the Helm-install state machine
│   ├── image-lookup/                    # Adopt-or-create custom resource for the project's gco/* ECR repositories
│   ├── inference-streaming-proxy/       # Node.js response-streaming proxy for global and regional inference routes
│   ├── kubectl-applier-simple/          # Applies K8s manifests during deployment
│   │   └── manifests/                   # Kubernetes manifests (nodepools, RBAC, services, storage)
│   ├── pcs-lookup/                      # AWS PCS custom resources: node AMI, controller endpoint and subnet lookups
│   ├── proxy-shared/                    # Shared utilities for proxy Lambdas
│   ├── regional-api-proxy/              # Regional API Gateway → internal ALB proxy
│   ├── secret-rotation/                 # Daily secret rotation
│   ├── tls-certificate-manager/         # Private TLS root, regional ACM leaves, and trust publication
│   ├── tls-shared/                      # Strict private-root TLS client shared by the proxy Lambdas
│   ├── traffic-dial-controller/         # Health-driven Global Accelerator traffic dials
│   ├── transaction-search/              # Custom resource that turns on CloudWatch Transaction Search for span export
│   └── vector-ingest/                   # S3-triggered chunking + Bedrock embeddings for the vector store
│
├── gco_mcp/                             # MCP server for LLM interaction (159 tools default, up to 221 with feature flags)
├── images/                              # Screenshots and visual assets for docs and the wiki
├── scripts/                             # Utility scripts (version bump, cluster access setup)
├── service_images/                      # Distroless container images for the in-cluster GCO services
├── tests/                               # PyTest + BATS test suites
├── wiki_source/                         # Orientation wiki sources, built with Zensical and published to GitHub Pages (wiki_source/README.md explains how)
└── zensical.toml                        # Zensical configuration for the GitHub Pages wiki (sources in wiki_source/, staged by scripts/build_wiki.py)
```

</details>

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, testing, the GitHub Actions CI/CD layout, the release process, and dependency scanning schedules.
The whole test-suite runs from the same CLI container [`scripts/install-cli-container.sh`](scripts/install-cli-container.sh) builds:

```bash
docker run --rm -v $(pwd):/workspace -w /workspace gco-dev pytest tests/ -v
```

## Support

- Check [Troubleshooting](docs/TROUBLESHOOTING.md) for common issues
- Review CloudWatch logs for Lambda and EKS errors
- Open an issue on [GitHub](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/issues)

## Security

GCO implements defense in depth across the six controls of its [Security Model](#security-model), checks its infrastructure against five cdk-nag rule packs, and scans container images and dependencies in CI.

**Reporting a vulnerability:** do not open a public GitHub issue; follow the responsible disclosure process in [`.github/SECURITY.md`](.github/SECURITY.md).

<details>
<summary><b>Security controls in depth</b></summary>

**Authentication and Authorization:**

- All API requests require AWS IAM (SigV4) authentication at the API Gateway
- The trusted proxy Lambda adds a request-bound HMAC envelope using a rotating Secrets Manager key; the reusable key is never sent downstream
- IRSA (IAM Roles for Service Accounts) provides pod-level AWS access with no static credentials
- EKS access entries with explicit policy bindings (no aws-auth [ConfigMap](https://kubernetes.io/docs/concepts/configuration/configmap/))

**Network Security:**

- Regional platform ALBs are internal; the EKS API endpoint defaults to `PRIVATE`
- EKS clusters run in private subnets with configurable endpoint access (PRIVATE or PUBLIC_AND_PRIVATE)
- VPC gateway endpoints for S3 and DynamoDB keep that traffic off the public internet by default; opt-in interface endpoints (`vpc_endpoints.interface` in `cdk.json`) do the same for ECR, [STS](https://docs.aws.amazon.com/STS/latest/APIReference/), [SSM](https://docs.aws.amazon.com/systems-manager/latest/userguide/what-is-systems-manager.html), CloudWatch, and SQS
- VPC Flow Logs (30-day retention) capture all network traffic for audit
- Kubernetes Network Policies enforce default-deny with explicit allow rules

**Encryption:**

- Data at rest: S3 (KMS), EFS (KMS), EBS (KMS), DynamoDB (AWS-managed), and Secrets Manager (KMS)
- Client-to-global/regional API traffic uses AWS-managed TLS and IAM SigV4. Cross-region aggregation also uses AWS-managed TLS plus SigV4 from the aggregator to each regional API bridge.
- The normal global proxy → Global Accelerator → ALB path and each regional VPC proxy → ALB path use authenticated private-root TLS on TCP/HTTPS 443.
  Global Accelerator is a Layer 4 pass-through and does not terminate TLS.
- Every ALB leaf is issued for `backend.<project>.gco.internal`; clients send that identity through SNI and assert it while connecting to dynamic accelerator or ALB DNS names.
  The ALB then re-encrypts to TLS-only pod proxy sidecars on port 8443; decrypted bytes travel only over pod loopback to the application process.
- The root private key exists only in a customer-managed-KMS-encrypted Secrets Manager secret readable by the certificate-manager role.
  Proxy roles read only the public SSM trust bundle; rotating leaves are reimported into stable regional ACM ARNs.
- The request-bound HMAC envelope adds integrity, freshness, and replay defense; it is not encryption and is independent of TLS confidentiality and server authentication.
- EFS mount encryption in transit is enabled by the deployed storage configuration.
- Kubernetes secrets are encrypted in etcd (EKS-managed encryption).

**Infrastructure Policy Validation:**

- Five cdk-nag v3 rule packs run during CDK policy validation:
  - [AWS Solutions best practices](https://github.com/cdklabs/cdk-nag/blob/main/RULES.md#awssolutions)
  - [HIPAA Security Rule mappings](https://github.com/cdklabs/cdk-nag/blob/main/RULES.md#hipaa-security)
  - [NIST 800-53 Rev 5 mappings](https://github.com/cdklabs/cdk-nag/blob/main/RULES.md#nist-800-53-rev-5)
  - [PCI DSS 3.2.1 mappings](https://github.com/cdklabs/cdk-nag/blob/main/RULES.md#pci-dss-321)
  - [Serverless best practices](https://github.com/cdklabs/cdk-nag/blob/main/RULES.md#serverless)
- Findings are either fixed or explicitly acknowledged with justification in [`gco/stacks/nag_suppressions.py`](./gco/stacks/nag_suppressions.py).
- These automated checks are not certifications and do not by themselves establish compliance.

**Supply Chain Security:**

- Container images scanned with [Trivy](https://trivy.dev/) on every push (CVE detection)
- Python dependencies audited with [pip-audit](https://github.com/pypa/pip-audit) (GHSA/CVE detection)
- Both repository-owned npm graphs are exact-pinned with committed lockfiles (see [package.json](./package.json) and [package-lock.json](./package-lock.json)), [audited](https://docs.npmjs.com/cli/v8/commands/npm-audit) on every PR, and updated by [Dependabot](https://docs.github.com/en/code-security/dependabot)
- Production JavaScript is scanned by [CodeQL](https://codeql.github.com/docs/) and [Semgrep](https://semgrep.dev/docs/); the inference-streaming Lambda has a separate Node.js 26 test workflow with exact 100% line/function/branch gates (see [./tests/inference-streaming-proxy/](./tests/inference-streaming-proxy/))
- Every Python dependency, direct and transitive, pinned to an exact version in `requirements-lock.txt` (see [requirements-lock.txt](./requirements-lock.txt)); CI fails when the lock drifts from `pyproject.toml`
- Dependabot and CodeQL enabled for automated vulnerability alerts
- Strict [KICS](https://www.kics.io/index.html) and [Checkov](https://www.checkov.io/) infrastructure scans
- [SBOM](https://www.cisa.gov/topics/information-communications-technology-supply-chain-security/sbom) generation via [Trivy](https://trivy.dev/) for all container images

</details>

## License

See the [LICENSE](LICENSE) file for details.
