# Documentation

Comprehensive guides for understanding, deploying, operating, and customizing **Global Capacity Orchestrator (GCO)** — *One API. Every Accelerator. Any Region You Choose.*
The AWS Solutions Library publishes GCO as [official AWS Solutions Guidance](https://docs.aws.amazon.com/solutions/eks-automode-clusters-with-global-capacity-orchestrator-on-aws/): an overview of its benefits and reference architecture.

> **💡 Tip:** Connect the [MCP server](../gco_mcp/) to an agent and explore the codebase through conversation.
> Ask things like *"What [CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) stacks does GCO create?"* or *"How does the manifest processor validate jobs?"* — the agent reads the source code and docs to answer.
> See [gco_mcp/README.md](../gco_mcp/README.md) for setup.

## Table of Contents

- [Guides](#guides)
- [Schedulers & Orchestrators](#schedulers--orchestrators)
- [Supplementary](#supplementary)
- [Case Studies](#case-studies)
- [Reading Order](#reading-order)

## Guides

| Document | Audience | Description |
|----------|----------|-------------|
| [Project Tenets](../TENETS.md) | Everyone | Normative north star and prioritized decision guidance for safety, truth, security, accelerator policy, operations, and maintainability |
| [Core Concepts](CONCEPTS.md) | New users | What GCO is, the problems it solves, and how the key components work together |
| [Learning Path](LEARNING_PATH.md) | New users / new to Kubernetes | A hands-on path in five levels, from a free first look to GPU jobs, shared storage and pipelines, with a Kubernetes primer, the cost of each level, and tracks for ML engineers, operators, platform engineers, builders and contributors |
| [Architecture](ARCHITECTURE.md) | Engineers | Deep dive into the multi-region infrastructure, security layers (including verified in-cluster TLS), data flow, and scale characteristics |
| [Quick Start](../QUICKSTART.md) | New users | Get running in under 60 minutes — install, deploy, submit your first job |
| [CLI Reference](CLI.md) | Operators | Complete command reference for all `gco` CLI commands |
| [Dashboard](DASHBOARD.md) | Operators / ML engineers | `gco dashboard`: a local web UI for the whole fleet that runs on your machine with your AWS credentials. Every Region on a map with its health and load, Jobs, the central queue, inference endpoints with a chat playground, capacity and prices, costs, the platform's stacks and policies, and a read-only API console |
| [Autopilot](AUTOPILOT.md) | Everyone | `gco autopilot` — one command to Claude Code by default, `gco autopilot --engine codex` for OpenAI Codex, or `gco autopilot --engine opencode` for OpenCode; every engine uses [Amazon Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/what-is-bedrock.html) with the GCO MCP server and companion MCPs wired in |
| [Inference Guide](INFERENCE.md) | ML engineers | Deploy and manage multi-region GPU inference endpoints ([vLLM](https://docs.vllm.ai/en/latest/), [SGLang](https://docs.sglang.ai/), [Triton](https://docs.nvidia.com/deeplearning/triton-inference-server/user-guide/docs/index.html)) |
| [Distributed Training](DISTRIBUTED_TRAINING.md) | ML engineers | Multi-node training through the [Kubeflow Trainer v2](https://github.com/kubeflow/trainer) `TrainJob` API (on by default): runtimes, validation semantics, GPU variants, Kueue gang scheduling, and Spot guidance |
| [AWS Nitro Sandboxes](NITRO_SANDBOXES.md) | ML engineers / platform teams | Run untrusted code, such as agent-generated code or a tenant's container, with each pod in its own [Nitro Sandbox](https://docs.aws.amazon.com/eks/latest/userguide/sandboxing.html) VM: `--sandbox isolated` on every submit command, the submission checks that reject sandboxed pods that could never start, Kueue queueing, and confidential-mode pass-through (EKS 1.36+) |
| [Keep-Warm GPU Nodes](GPU_KEEP_WARM.md) | ML engineers / platform teams | Keep a GPU node between short Jobs run back to back, such as a hyperparameter search: `--keep-warm` on every submit command, the window an empty node waits for the next Job, and the idle time recorded on each Job |
| [Local Zone Capacity](LOCAL_ZONES.md) | ML engineers / platform teams | Opt-in capacity in AWS Local Zones attached to a Region's cluster: the cdk.json `local_zones` block, the zones EKS Auto Mode can use, `--local-zone` and `--allow-local-zones` on every submit command, Capacity Blocks sold in a Local Zone, and the latency and cost for the work that opts in |
| [AWS Partitions](PARTITIONS.md) | Platform teams | Deploying to the commercial, China, GovCloud and European Sovereign Cloud partitions: what each one lacks and what GCO does about it (turns a default off or refuses a setting, with the AWS page that says so), what the European Sovereign Cloud takes, and the `unit:cdk:partitions` CI job that synthesizes the app for each |
| [API Reference](API.md) | Developers | Every HTTP surface: the control plane (manifests, jobs, queue, templates, webhooks, cost), cross-region aggregation, inference, and health/observability |
| [Customization](CUSTOMIZATION.md) | Platform teams | Add regions, tune nodepools, enable FSx/[Valkey](https://valkey.io/)/EFA, turn on AWS PCS or SageMaker HyperPod, configure queue processor |
| [EKS Capabilities](EKS_CAPABILITIES.md) | Platform teams | Opt-in AWS-managed [ACK](https://aws-controllers-k8s.github.io/docs/) and [kro](https://kro.run/) per regional cluster (off by default): capability IAM roles with exactly the permissions you configure, the tenant RBAC kro composes workloads with, and live status/drift |
| [GitOps with Argo CD](GITOPS.md) | Platform teams | Self-managed [Argo CD](https://argo-cd.readthedocs.io/en/stable/) per regional cluster (off by default): namespaced and fenced to the tenant namespaces, an optional GitOps hand-off to one repository path per cluster, a repo-server autoscaler, and the UI over a private port-forward |
| [Crossplane](CROSSPLANE.md) | Platform teams | Self-managed [Crossplane](https://docs.crossplane.io/) v2 and the Crossview dashboard (off by default): your own Kubernetes APIs whose composite resources compose tenant workloads in `gco-jobs` and `gco-inference` only |
| [Analytics Environment](ANALYTICS.md) | Data scientists / ML engineers | Optional [SageMaker](https://docs.aws.amazon.com/sagemaker/latest/dg/whatis.html) Studio + [EMR Serverless](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/emr-serverless.html) environment for interactive analysis of cluster data |
| [Cluster Observability](MONITORING.md) | Operators | Self-hosted per-cluster [Prometheus](https://prometheus.io/docs/introduction/overview/) + [Grafana](https://grafana.com/docs/grafana/latest/) + Alertmanager (on by default), private port-forward access, the `gco monitoring` CLI, and OpenTelemetry tracing of the API services to AWS X-Ray |
| [Cost Monitoring](COST_MONITORING.md) | Operators, FinOps | Per-cluster [OpenCost](https://opencost.io/) + Grafana cost dashboard (on by default), scheduled [Parquet](https://parquet.apache.org/docs/) cost reports to S3, cross-region [Athena](https://docs.aws.amazon.com/athena/latest/ug/what-is.html) analytics via `gco costs k8s`, ad-hoc reports via `/api/v1/cost/*`, and spot price-aware central-queue scheduling |
| [Mission](MISSION.md) | Operators | GCO's goal-directed iteration loop that runs five-phase iterations against machine-checkable success criteria until a verdict is reached |
| [Swarm](SWARM.md) | Operators | Supervise concurrent child Missions under explicit fleet, concurrency, and pooled iteration budgets |
| [Cluster Shared Bucket](CLUSTER_SHARED_BUCKET.md) | Operators | Always-on cross-region [S3](https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html) bucket shared across all regional clusters and the analytics environment |
| [Regional Shared Bucket](REGIONAL_SHARED_BUCKET.md) | Operators | Always-on per-region [S3](https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html) bucket each cluster's job pods read and write in their own region — no cross-region egress, the right target for checkpoints |
| [Regional Persistent Bucket](REGIONAL_PERSISTENT_BUCKET.md) | Operators | Per-region [S3](https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html) bucket in its own control-plane stack (on in the shipped `cdk.json`), which `gco upgrade` leaves in place: stage a Region's outputs there before an upgrade and read them back after it |
| [Troubleshooting](TROUBLESHOOTING.md) | Operators | Common issues and solutions for deployment, networking, pods, and storage |
| [Operational Runbooks](RUNBOOKS.md) | Operators | Step-by-step incident response procedures for common failure scenarios |
| [Maintenance](MAINTENANCE.md) | Maintainers | Routine upkeep: adding instance types, [EKS](https://docs.aws.amazon.com/eks/latest/userguide/what-is-eks.html) version upgrades, base-image and CVE-suppression refreshes, dependency bumps |
| [Upgrading GCO](UPGRADING.md) | Operators | `gco upgrade`: move the checkout, local install, CLI image and every deployed stack to the latest tagged release — what is destroyed, what to back up to the cluster-shared bucket first, how to restore it afterwards, and release notes for in-place redeploys |
| [Upgrading GCO: Earlier Major Releases](UPGRADING_ARCHIVE.md) | Operators | The release notes for running deployments of GCO's earlier major releases, grouped by release, for a deployment that still runs one of them |
| [Live Release Validation](LIVE_RELEASE_VALIDATION.md) | Maintainers / operators | Run the local deploy-test-destroy harness and post its sanitized summary in a pull request comment; full reports stay local |
| [Example Validation](EXAMPLE_VALIDATION.md) | Maintainers / operators | Validate the complete example gallery statically and through the sequential live examples harness |
| [Upgrade Validation](UPGRADE_VALIDATION.md) | Maintainers / operators | Deploy the previous release with its own `gco`, run its `gco upgrade` to the checked-out commit, verify what the upgrade keeps and recreates, and tear it all down |
| [Floci Testing](FLOCI_TESTING.md) | Contributors / maintainers | The emulated-AWS test layer between in-process mocks and real-account validation: how CI runs it, what it proves, known emulator gaps, and how `gco release validate --emulator-endpoint` rehearses the harness |
| [Image Mirror](IMAGE_MIRROR.md) | Platform teams | Mirror Docker Hub add-on images into project-scoped [ECR](https://docs.aws.amazon.com/AmazonECR/latest/userguide/what-is-ecr.html) repositories with multi-architecture preservation |
| [Forking](FORKING.md) | Anyone running their own copy | Take GCO into your own repository: repoint badges, clone URLs, the Pages site, and the OIDC trust-policy subject with `scripts/migrate_fork.py`, plus the manual follow-ups it cannot decide |

## Schedulers & Orchestrators

| Document | Audience | Description |
|----------|----------|-------------|
| [Schedulers Overview](SCHEDULERS.md) | ML/HPC engineers | Comparison, decision guide, and how the scheduling tools combine |
| [Volcano](VOLCANO.md) | ML/HPC engineers | Gang scheduling and batch job management for distributed training (enabled by default) |
| [Kueue](KUEUE.md) | ML/HPC engineers | Job queueing with resource quotas, fair sharing, and priority (enabled by default) |
| [KubeRay](KUBERAY.md) | ML engineers | Ray distributed computing for training, tuning, and serving (enabled by default) |
| [KEDA](KEDA.md) | Platform teams | Event-driven autoscaling from [SQS](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/welcome.html), Prometheus, [CloudWatch](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/WhatIsCloudWatch.html), and 60+ sources (enabled by default) |
| [Slurm (Slinky)](SLURM_OPERATOR.md) | HPC engineers | HPC-style scheduling with sbatch/srun on Kubernetes (opt-in) |
| [Slurm (AWS PCS)](PCS.md) | HPC engineers | [AWS Parallel Computing Service](https://docs.aws.amazon.com/pcs/latest/userguide/what-is-service.html) as a second Slurm backend behind the same API, CLI and tools: a managed cluster with EC2 node groups, EFA, placement groups and Capacity Blocks, or an existing one (opt-in) |
| [NVIDIA Run:ai capacity](RUNAI.md) | ML platform engineers | Read-only GPU capacity from an [NVIDIA Run:ai](https://run-ai-docs.nvidia.com/) control plane (on premises or on EKS) beside GCO's AWS capacity views: per node pool free and whole GPUs, GPU models matched to EC2 families, project quota headroom, never submitted to and never ranked with AWS Regions |
| [WorkSpaces Applications fleets](WORKSPACES_APPLICATIONS.md) | Platform teams | Read-only capacity of allowlisted [Amazon WorkSpaces Applications](https://docs.aws.amazon.com/appstream2/latest/developerguide/what-is-appstream.html) fleets per fleet type, and short-lived streaming URLs for the caller's own user ID (`gco workspaces`), with no deployed component and no fleet management |
| [SageMaker HyperPod](HYPERPOD.md) | ML platform engineers | [Amazon SageMaker HyperPod](https://docs.aws.amazon.com/sagemaker/latest/dg/sagemaker-hyperpod.html) as resilient GPU capacity for a Region: an EKS-orchestrated HyperPod cluster whose instance groups join the regional EKS cluster as nodes, with deep health checks, automatic node recovery and Training Plans, reached through a Kueue queue or a node selector |
| [YuniKorn](YUNIKORN.md) | Platform teams | App-aware scheduler with hierarchical queues and multi-tenant fair sharing (opt-in) |

## Supplementary

| Directory | Description |
|-----------|-------------|
| [adr/](adr/) | Architecture Decision Records — the append-only log of significant architectural decisions and the *why* behind them |
| [client-examples/](client-examples/) | API client examples in Python, curl, and AWS CLI |
| [openapi/](openapi/) | Generated OpenAPI documents for every HTTP surface — the four services (`scripts/generate_openapi.py`), the two AWS API Gateways read out of the synthesized CDK stacks (`scripts/generate_api_gateway_openapi.py`) and the in-cluster Gateway composed from its HTTPRoute (`scripts/generate_cluster_gateway_openapi.py`); rendered into spec sheets, an interaction diagram and Swagger UI consoles under [`diagrams/api_specs/`](../diagrams/api_specs/README.md) and on the project site |
| [iam-policies/](iam-policies/) | [IAM](https://docs.aws.amazon.com/IAM/latest/UserGuide/introduction.html) policy templates for different access levels |

## Case Studies

| Case study | Description |
|------------|-------------|
| [Manifold Bio accelerates protein design with mBER-2](https://startups.aws.com/learn/manifold-bio-accelerates-protein-design-with-mber-2-using-global-capacity-orchestrator-on-aws) | GCO's first production deployment (AWS Startups). Manifold Bio's protein design campaigns run on GCO through Regatta, a scheduler Manifold's engineers built on GCO's API, and held up to 4,540 GPUs at once across nine AWS Regions. Manifold reports campaigns 10 times larger, finished in about a week instead of a month, at half the compute cost per designed binder. The [README](../README.md#in-production-at-manifold-bio) has the numbers side by side |

## Reading Order

If you're new to GCO:

1. [Project Tenets](../TENETS.md) — understand the north star and how trade-offs are resolved
2. [Learning Path](LEARNING_PATH.md) — learn GCO hands-on, one level at a time, with a Kubernetes primer for newcomers
3. [Core Concepts](CONCEPTS.md) — understand what it does
4. [Quick Start](../QUICKSTART.md) — get it running
5. [CLI Reference](CLI.md) — learn the commands
6. [Inference Guide](INFERENCE.md) — deploy inference endpoints
7. [Schedulers Overview](SCHEDULERS.md) — pick the right scheduler for your workload

If you're customizing or operating:

1. [Project Tenets](../TENETS.md) — apply the project's prioritized decision framework
2. [Architecture](ARCHITECTURE.md) — understand the infrastructure
3. [Customization](CUSTOMIZATION.md) — tune for your needs
4. [EKS Capabilities](EKS_CAPABILITIES.md), [GitOps with Argo CD](GITOPS.md) and [Crossplane](CROSSPLANE.md) — opt into AWS-managed ACK and kro, reconcile tenant workloads from Git, and publish your own platform APIs
5. [Cluster Shared Bucket](CLUSTER_SHARED_BUCKET.md) — the always-on shared storage layer
6. [Analytics Environment](ANALYTICS.md) — optional Studio + EMR for interactive analysis
7. [Mission](MISSION.md) — run goal-directed iteration loops
8. [Schedulers Overview](SCHEDULERS.md) — configure scheduling tools
9. [Slurm (AWS PCS)](PCS.md) and [SageMaker HyperPod](HYPERPOD.md) — attach a managed Slurm cluster or self-healing GPU capacity to a Region
10. [Troubleshooting](TROUBLESHOOTING.md) — fix issues
11. [Operational Runbooks](RUNBOOKS.md) — incident response procedures
12. [Maintenance](MAINTENANCE.md) — keep the accelerator catalog, EKS version, and pinned tooling current
