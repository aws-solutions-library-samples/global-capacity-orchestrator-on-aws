# Core Concepts

This guide explains the fundamental concepts behind Global Capacity Orchestrator (GCO). Read this before diving into the technical documentation.

## Table of Contents

- [What is GCO?](#what-is-gco)
- [The Problem It Solves](#the-problem-it-solves)
- [Key Concepts](#key-concepts)
  - [Multi-Region Architecture](#multi-region-architecture)
  - [EKS Auto Mode](#eks-auto-mode)
  - [Nodepools](#nodepools)
  - [Manifest Submission](#manifest-submission)
  - [Global Routing](#global-routing)
  - [Choosing Where Work Runs](#choosing-where-work-runs)
- [Inference Serving](#inference-serving)
  - [How Inference Works](#how-inference-works)
  - [Supported Frameworks](#supported-frameworks)
- [Storage Options](#storage-options)
  - [EFS (Elastic File System)](#efs-elastic-file-system)
  - [FSx for Lustre](#fsx-for-lustre)
- [Security Model](#security-model)
- [API Access Modes](#api-access-modes)
  - [Global API (Default)](#global-api-default)
  - [Regional API Bridge and Direct Access](#regional-api-bridge-and-direct-access)
- [How Components Work Together](#how-components-work-together)
- [Common Workflows](#common-workflows)

## What is GCO?

GCO is a **Kubernetes platform for one AWS Region or many**, built on AWS EKS Auto Mode and designed specifically for AI/ML workloads that need GPU compute.
You choose the Regions it deploys to and the Region each workload runs in ([Choosing Where Work Runs](#choosing-where-work-runs)). It provides:

- In commercial `aws`, one IAM-authenticated workload API with health-based regional failover; in other partitions, IAM-authenticated regional workload APIs
- Capacity-aware CLI and queue workflows that select a target region when you ask them to (`--auto-region`)
- Automatic GPU node provisioning through EKS Auto Mode and purpose-built NodePools
- Inference endpoint management in the regions you name with a single command
- Shared storage for job outputs that persists after pods terminate
- Slurm through [Slinky](SLURM_OPERATOR.md) on the cluster or a managed [AWS PCS](PCS.md) cluster, and [SageMaker HyperPod](HYPERPOD.md) instance groups as self-healing GPU nodes, all behind the same API
- Production-ready security with IAM authentication

Think of it as a GPU workload platform: you submit a Kubernetes manifest, and GCO validates it, provisions matching nodes, runs it, and can persist outputs when the workload mounts shared storage.
You name the Region, or capacity-aware CLI/queue workflows choose one when asked.
In commercial `aws`, the global workload API routes by network health and latency rather than inspecting GPU inventory; other partitions use explicitly selected regional workload APIs.
For inference, GCO reconciles long-running endpoints across selected Regions and, in `aws`, provides health-based global failover.

## The Problem It Solves

Running GPU workloads at scale on Kubernetes is hard:

| Challenge | Without GCO | With GCO |
|-----------|-----------------|--------------|
| GPU availability | Manually check each region | Capacity tools and auto-region workflows compare configured regions |
| Node provisioning | Pre-provision or wait for scaling | EKS Auto Mode provisions on-demand |
| Multi-region | Manage multiple clusters separately | One platform across unlimited SDK-known Regions in one partition |
| Authentication | Configure per-cluster access | IAM-based, works with existing AWS credentials |
| Job outputs | Lost unless persisted | EFS/FSx and per-region S3 available to every job that mounts or writes them |
| Inference serving | Deploy and manage per-region | Deploy once across selected Regions; global failover in `aws` |
| Failover | Manual intervention | Automatic via Global Accelerator in `aws`; explicit regional selection elsewhere |

## Key Concepts

### Multi-Region Architecture

GCO deploys identical infrastructure to multiple AWS Regions in one AWS partition. In the commercial `aws` partition, workload traffic can use this global topology:

```text
                    ┌─────────────────────┐
                    │   Global Endpoint   │
                    │  (API Gateway +     │
                    │  Global Accelerator)│
                    └──────────┬──────────┘
                               │
           ┌───────────────────┼───────────────────┐
           │                   │                   │
    ┌──────▼──────┐     ┌──────▼──────┐     ┌──────▼──────┐
    │  us-east-1  │     │  us-west-2  │     │  eu-west-1  │
    │  EKS + ALB  │     │  EKS + ALB  │     │  EKS + ALB  │
    └─────────────┘     └─────────────┘     └─────────────┘
```

Other AWS partitions omit Global Accelerator and its workload proxy routes.
Their global API remains available for aggregate operations, while callers use each selected Region's IAM-authenticated API bridge for control-plane and inference traffic.

Each Region is independent. In `aws`, Global Accelerator routes new requests away from unhealthy registered Regions; elsewhere, clients select another healthy regional endpoint.

### EKS Auto Mode

[EKS Auto Mode](https://docs.aws.amazon.com/eks/latest/userguide/automode.html) is AWS's fully managed Kubernetes compute. Unlike traditional EKS where you manage node groups, Auto Mode:

- **Automatically provisions nodes** when pods are pending
- **Scales workload capacity down** when demand disappears, subject to NodePool and system-workload constraints
- **Handles node updates** and security patches
- **Supports GPU instances** via nodepools

You don't manage EC2 instances directly - you define what you need (CPU, memory, GPU), and EKS Auto Mode handles the rest.

### Nodepools

Nodepools define what types of nodes can be provisioned. GCO creates several:

| NodePool | Purpose | Typical constraints |
|----------|---------|---------------------|
| `system` | EKS Auto Mode system components | AWS-managed built-in |
| `general-purpose` | Standard workloads | AWS-managed built-in |
| `gpu-x86-pool` | NVIDIA x86 GPU workloads | g4dn/g5 and configured GPU families |
| `gpu-keep-warm-pool` | Short GPU Jobs run back to back (`--keep-warm`) | the `gpu-x86-pool` families; an empty node waits `gpu_keep_warm.window` for the next Job ([GPU_KEEP_WARM.md](GPU_KEEP_WARM.md)) |
| `gpu-arm-pool` | NVIDIA ARM64 GPU workloads | g5g |
| `gpu-inference-pool` | Long-running inference endpoints | conservative disruption/consolidation |
| `gpu-efa-pool` | Distributed GPU workloads | EFA-capable GPU families |
| `mooncake-efa-pool` | Disaggregated Mooncake inference | [EFA](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/efa.html)/RDMA placement |
| `neuron-pool` | [Inferentia](https://aws.amazon.com/ai/machine-learning/inferentia/) and [Trainium](https://aws.amazon.com/ai/machine-learning/trainium/) workloads | AWS Neuron devices |
| `cpu-general-pool` | Project-scoped CPU workloads | configured CPU families and limits |
| `local-zone-<zone>-cpu`, `local-zone-<zone>-gpu` | Work that opts in to an AWS Local Zone (`--local-zone`, `--allow-local-zones`) | one pair per zone in cdk.json `local_zones`; tainted `gco.aws/local-zone` ([LOCAL_ZONES.md](LOCAL_ZONES.md)) |

When you submit a job requesting a GPU, EKS Auto Mode finds the right nodepool and provisions an appropriate instance.

### Manifest Submission

A "manifest" is a Kubernetes YAML file describing your workload. GCO accepts manifests via:

1. **SQS Queue** (recommended for production) - Reliable, region-targeted submission
2. **API Gateway** - IAM-authenticated REST APIs: a global workload path in `aws`, aggregate-only globally plus regional workload bridges elsewhere
3. **DynamoDB Job Queue** - Centralized global queue with priority, status tracking, and audit trail
4. **Direct kubectl** - Requires cluster access, good for development

Example manifest:

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: my-training-job
  namespace: gco-jobs
spec:
  template:
    spec:
      containers:
      - name: trainer
        image: my-training-image:v1.0.0
        resources:
          limits:
            nvidia.com/gpu: 1
      restartPolicy: Never
```

### Global Routing

[AWS Global Accelerator](https://docs.aws.amazon.com/global-accelerator/latest/dg/what-is-global-accelerator.html) is the backend regional-routing layer behind the global workload API in the commercial `aws` partition:

1. A user sends a SigV4-signed request to the global API Gateway
2. The proxy Lambda adds a request-bound HMAC envelope
3. Global Accelerator evaluates registered internal ALBs using health, endpoint weights, and network proximity
4. If an endpoint is unhealthy, it routes new requests to another healthy registered region

This routing is transparent to the client, but it is not a GPU-capacity scheduler.
Use `gco capacity` and auto-region queue/CLI workflows when placement must consider available accelerator capacity: `gco jobs submit-sqs --auto-region` places a manifest routed to [SageMaker HyperPod](HYPERPOD.md#how-work-reaches-hyperpod-nodes) only in a Region running HyperPod,
ranked on that cluster's health and GPU pool, and `gco slurm submit --auto-region` picks among the Regions running [AWS PCS](PCS.md#using-the-cluster) on node-group headroom, the Slurm queue and,
where no Slurm node is idle, how likely EC2 is to launch the nodes, read from the Spot placement score or the On-Demand estimate by how each node group buys its instances (`gco capacity recommend-region --backend hyperpod|pcs` shows either ranking).
Placement can also weigh where the job's input data is: with `--data s3://BUCKET/PREFIX` or `--dataset NAME`, `gco capacity recommend-region` and `--auto-region` (on `gco jobs submit-sqs`, `gco dag run` and `gco templates run`) add to each Region's score what pulling the data into it would cost.
The EKS ranking then prefers a Region that holds the data unless another has clearly more capacity ([CLI.md → recommend-region](CLI.md#gco-capacity-recommend-region)).
The Global Accelerator path itself knows nothing of either backend.
Outside `aws`, these accelerator resources and workload routes are omitted; clients call an authorized regional bridge and choose failover explicitly.

### Choosing Where Work Runs

You choose the Regions, and GCO runs workloads only in them.
`deployment_regions.regional` in `cdk.json` lists the Regions that get a cluster, one or many, and a job or an inference endpoint runs only in a Region that has one.
Within those Regions, this is how each way of submitting work arrives at its Region:

| You run | The work runs in |
|---------|------------------|
| `gco jobs submit-sqs job.yaml --region R` | Region `R` |
| `gco jobs submit-sqs job.yaml` | The default Region: `gco -r`, `GCO_DEFAULT_REGION` or the config file, else the first Region listed in `cdk.json` |
| `gco jobs submit-sqs job.yaml --auto-region` | The deployed Region that ranks highest on capacity for the manifest, and on where the input data is with `--data` or `--dataset` |
| `gco queue submit job.yaml --region R` (also `gco jobs submit-queue`) | Region `R`; the option is required |
| `gco jobs submit-direct job.yaml --region R` | Region `R`; the option is required |
| `gco jobs submit job.yaml --region R` | Region `R`, through that Region's API |
| `gco jobs submit job.yaml` | In `aws`, the Region [Global Accelerator](#global-routing) sends the request to: the nearest healthy one, by network health and proximity and not by capacity. In [regional API mode](#regional-api-bridge-and-direct-access), the default Region. Other partitions have no global route for it, so name the Region or use that mode |
| `gco dag run dag.yaml --region R` | Region `R` for every step; without it the `region` of the DAG file, else the first deployed Region; `--auto-region` ranks the Regions for the steps instead |
| `gco templates run NAME -n JOB --region R` | Region `R`; `--region` or `--auto-region`, which ranks the Regions for the rendered template, is required |
| `gco slurm submit job.sbatch --region R` | Region `R`'s Slurm cluster, the default Region's without `--region`; `--auto-region` ranks the Regions running AWS PCS |
| `gco inference deploy NAME -r R1 -r R2 ...` | The Regions named; every deployed Region when none is named |

A named Region always wins: `--region` is never overridden, and `--auto-region` is ignored beside it.
`--local-zone ZONE` pins the pods to one AWS Local Zone and so names its Region.
`--auto-region` is opt-in on every command that has it.
On `gco jobs submit-sqs`, `gco templates run` and `gco dag run` it reads the work first (the manifest, the rendered template, every step of the DAG), so work routed to [SageMaker HyperPod](HYPERPOD.md#how-work-reaches-hyperpod-nodes) is ranked only among the Regions running HyperPod and fails when none does; when no Region's capacity can be read it falls back to the default Region and says so.
Each command reports where the work went: with `--auto-region` it prints the Region and the ranking's reason before it submits, and every command's output names the Region.

Once submitted, work stays put.
GCO does not move a queued or running job to another Region, and an inference endpoint runs in its target Regions until you change them with `gco inference add-region` or `gco inference remove-region`.
What [Global Accelerator](#global-routing) chooses a Region for is a request that names none: the unpinned REST submission above, and a call to an inference endpoint through the global API.

#### Workloads That Must Stay in One Region

Data that may not leave a Region, a Capacity Block or a reservation bought in one, a dataset too large to move: GCO does not need a second Region to be useful.
The API, the queues, the schedulers, the NodePools, shared storage and inference serving are the same on one Region as on nine.

- **Deploy only that Region.**
  With one entry in `deployment_regions.regional`, every row of the table above runs there, the unpinned and the `--auto-region` ones included, because there is nowhere else to run.
  To keep the control plane beside the work (the API Gateway, the DynamoDB tables for the job queue and the inference endpoints, the model bucket, monitoring), set `global`, `api_gateway` and `monitoring` to the same Region ([Deployment Regions](CUSTOMIZATION.md#deployment-regions)).
- **Give Region-bound work its own deployment.**
  A team that also runs a multi-Region fleet can keep the two apart: a second deployment under another `project_name` lists only the one Region and has its own API, queues and clusters ([Running Multiple Deployments](CUSTOMIZATION.md#running-multiple-deployments-in-one-account-and-region)).
  That separation holds whatever a caller types.
- **On a shared multi-Region deployment, name the Region.**
  `--region` on a job and `-r` on an endpoint keep the work there.
  `gco --regional-api`, or `GCO_REGIONAL_API=true`, sends every API call to the Region you name, or to the default Region when you name none, and never uses the global route; it calls each Region's own regional API endpoint, where the global API in `aws` is edge-optimized.
  This is a convention each caller follows, not a boundary: the global job queue accepts a job for any target Region through any Region's API.
- **Reserve capacity where the work is.**
  `gco capacity find-blocks -r R` finds a Capacity Block in the Region, `gco capacity reserve` buys it, and `gco nodepools create-capacity-block` generates the NodePool that launches into it ([Nodepools Commands](CLI.md#nodepools-commands)).
- **Price a move before you make it.**
  When capacity is short where the data is, `gco capacity stay-or-move` compares waiting there with copying the data to a Region that has capacity now, and gives the break-even wait ([CLI.md](CLI.md#gco-capacity-stay-or-move)).

Two parts of a deployment are not confined to the workload Region.
In `aws`, the global API is edge-optimized and Global Accelerator is a global service, so a request on the global route enters AWS at an edge location before it reaches your Region; regional API mode is the path that avoids both.
The optional Bedrock-backed features (the capacity advisor, Autopilot, Mission) call the model profile in `cdk.json`, a global cross-Region inference profile by default; choose a geography-scoped profile where a residency boundary applies ([Bedrock Model Selection](CUSTOMIZATION.md#bedrock-model-selection)).

## Inference Serving

Beyond batch GPU jobs, GCO supports long-running inference endpoints — deploy a model once and serve it globally across regions.
The platform handles reconciliation, model weight syncing, routing, and scaling.

### How Inference Works

Inference serving uses a reconciliation pattern similar to Kubernetes controllers:

1. You run `gco inference deploy my-llm -i vllm/vllm-openai:v0.34.0 --gpu-count 1`
2. The CLI writes the endpoint spec to a DynamoDB table (desired state)
3. An `inference_monitor` service running in each target region polls the table
4. The monitor creates Kubernetes Deployments, Services, scaling objects, and supporting configuration to match the desired state
5. The shared Gateway API `HTTPRoute` sends authenticated `/inference/*` traffic to the dedicated inference proxy, which validates the route and streams from the endpoint Service; per-endpoint public routes are not created
6. If anything drifts (pod deleted, resource missing), the monitor self-heals by recreating it
7. In `aws`, Global Accelerator routes proxy-signed requests to a healthy Region; elsewhere, callers invoke the selected regional API

```text
Control plane:
  gco inference deploy → DynamoDB desired state
                              │
                              ├─→ us-east-1 monitor → Deployment + Service
                              └─→ eu-west-1 monitor → Deployment + Service

Request path in commercial `aws`:
  Client → API Gateway streaming Lambda → Global Accelerator → Internal ALB
                                                   │
                                                   ▼
                                      Authenticated inference proxy
                                                   │
                                                   ▼
                                        Endpoint Service → model pods

Request path in other partitions:
  Client → Regional API Gateway → streaming VPC Lambda → Internal ALB
```

All inference endpoints share the same ALB as the main GCO services—one ALB per Region and cost-efficient.
In `aws`, that ALB is registered with Global Accelerator; in other partitions it is reached by the regional VPC proxies.

Key capabilities:

- Deploy to one or all regions with a single command
- Rolling updates, canary deployments (A/B testing), stop/start
- Automatic model weight sync from S3 via init containers
- Autoscaling via HPA (CPU/memory metrics)
- Spot instance support for significant cost savings

### Supported Frameworks

GCO works with any containerized inference server. These have example manifests in `examples/`:

| Framework | Use Case | Example |
|-----------|----------|---------|
| [vLLM](https://docs.vllm.ai/en/latest/) | OpenAI-compatible LLM serving | [`examples/inference-vllm.yaml`](../examples/inference-vllm.yaml) |
| [SGLang](https://docs.sglang.ai/) | High-throughput serving with RadixAttention | [`examples/inference-sglang.yaml`](../examples/inference-sglang.yaml) |
| [Triton](https://docs.nvidia.com/deeplearning/triton-inference-server/user-guide/docs/index.html) | Multi-framework model serving | [`examples/inference-triton.yaml`](../examples/inference-triton.yaml) |

See [Inference Guide](INFERENCE.md) for the full deep dive including model weight management, canary deployments, and production EFA setup.

## Storage Options

### EFS (Elastic File System)

EFS is a shared file system accessible by all pods in a cluster. Use it for:

- Job outputs that need to persist after pod termination
- Sharing data between pods
- Checkpoint storage for training jobs

```yaml
volumes:
- name: shared-storage
  persistentVolumeClaim:
    claimName: gco-shared-storage
```

**Characteristics:**

- Elastic (grows/shrinks automatically)
- Lower throughput than FSx
- Pay only for what you use
- Good for general-purpose storage

### FSx for Lustre

[FSx for Lustre](https://docs.aws.amazon.com/fsx/latest/LustreGuide/what-is.html) is a high-performance parallel file system. Use it for:

- Large dataset training (high throughput needed)
- Distributed training across multiple nodes
- Workloads with heavy I/O requirements

```yaml
volumes:
- name: fsx-storage
  persistentVolumeClaim:
    claimName: gco-fsx-storage
```

**Characteristics:**

- Very high throughput (hundreds of GB/s possible)
- Fixed capacity (must pre-provision)
- Higher cost than EFS
- Best for ML training workloads

**When to use which:**

| Use Case | Recommended |
|----------|-------------|
| Job logs and small outputs | EFS |
| Training checkpoints and model artifacts | the per-region [Regional Shared Bucket](REGIONAL_SHARED_BUCKET.md) (S3, no cross-region egress); EFS for small, frequently rewritten checkpoints |
| Large dataset training | FSx for Lustre |
| Distributed training | FSx for Lustre |
| Cost-sensitive workloads | EFS |

Beyond the two file systems, every deployment also has two always-on S3 buckets — the per-region [Regional Shared Bucket](REGIONAL_SHARED_BUCKET.md) and the cross-region [Cluster Shared Bucket](CLUSTER_SHARED_BUCKET.md) — a per-region [persistent bucket](REGIONAL_PERSISTENT_BUCKET.md) that `gco upgrade` leaves in place (on in the shipped `cdk.json`), and three optional data services:
a [Valkey](CUSTOMIZATION.md#configure-valkey-cache) cache, an [Aurora Serverless v2 pgvector](CUSTOMIZATION.md#configure-aurora-pgvector) database, and the globally replicated [vector store](CUSTOMIZATION.md#configure-the-vector-store) (`gco vector`).
The [Customization Guide](CUSTOMIZATION.md) covers enabling and sizing each.

## Security Model

GCO uses multiple security layers.
This diagram follows a request from the caller to the pod; the README's [Security Model](../README.md#security-model) enumerates the same design as six controls, adding the two that sit outside the request path — [IRSA / EKS Pod Identity](https://docs.aws.amazon.com/eks/latest/userguide/pod-identities.html) for workload credentials and the backend middleware's freshness and integrity validation:

```text
┌─────────────────────────────────────────────────────────┐
│ Layer 1: IAM Authentication                             │
│ - API Gateway validates AWS credentials (SigV4)         │
│ - Users need execute-api:Invoke permission              │
└─────────────────────────────────────────────────────────┘
                          │
┌─────────────────────────▼───────────────────────────────┐
│ Layer 2: Request-Bound HMAC                             │
│ - Lambda signs method, target, timestamp, nonce, body   │
│ - Rotating key remains in trusted components            │
└─────────────────────────────────────────────────────────┘
                          │
┌─────────────────────────▼───────────────────────────────┐
│ Layer 3: Authenticated Backend TLS                      │
│ - Private-root TLS with explicit SNI/hostname checks    │
│ - Global Accelerator passes TCP/443 in `aws`; regional  │
│   VPC proxies connect directly in other partitions      │
└─────────────────────────────────────────────────────────┘
                          │
┌─────────────────────────▼───────────────────────────────┐
│ Layer 4: Network Isolation                              │
│ - Regional platform ALBs are internal                   │
│ - EKS nodes and service endpoints use private subnets   │
└─────────────────────────────────────────────────────────┘
                          │
┌─────────────────────────▼───────────────────────────────┐
│ Layer 5: Kubernetes RBAC                                │
│ - Service accounts with least-privilege                 │
│ - Namespace isolation for user jobs                     │
└─────────────────────────────────────────────────────────┘
```

**Key points:**

- All public requests must be signed with AWS credentials
- Backend TLS clients trust only the deployment's public root bundle and assert `backend.<project>.gco.internal`
- The root private key remains in a customer-managed-KMS-encrypted secret readable only by the certificate manager
- Backend requests must carry a fresh, integrity-bound HMAC envelope; HMAC is not encryption
- Reused nonces, stale timestamps, body changes, and target changes are rejected
- Jobs run in the isolated `gco-jobs` namespace
- Platform services run in `gco-system` namespace

## API Access Modes

GCO supports two API access modes:

### Global API (Default)

In the commercial `aws` partition, the default workload mode routes requests
through the edge-optimized global API Gateway and Global Accelerator to an
internal ALB. AWS-managed TLS protects the client hop; the proxy then uses
deployment-local private-root TLS through the Layer 4 accelerator to the ALB:

```text
User → Global API Gateway → HMAC-signing Lambda → Global Accelerator (TCP/443)
  → Internal Regional ALB (private-root TLS) → EKS pod (re-encrypted HTTPS)
```

Outside `aws`, this global workload route is not created; the global API is regional and aggregate-only, and workload traffic uses the regional mode below.

**Pros in `aws`:**

- Single IAM-authenticated endpoint
- Health-based failover between registered regions
- AWS-managed edge termination and network acceleration (dynamic API responses are not CloudFront-cached)
- No public ALB exposure

**Cons:**

- One shared API Gateway stage throttle and proxy hop
- Global Accelerator selects by health checks and traffic dials, not GPU
  inventory directly — though the optional traffic-dial controller
  (`global_accelerator.traffic_dial`) feeds each cluster's health signal,
  which includes its GPU thresholds, into the per-region dials

### Regional API Bridge and Direct Access

Every region has a regional API Gateway bridge so the centralized aggregator
can reach its private ALB. Aggregator fan-out uses AWS-managed TLS and [SigV4](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv.html):

```text
Aggregator → Regional API Gateway → HMAC-signing VPC Lambda
  → Internal Regional ALB (private-root TLS) → EKS pod (re-encrypted HTTPS)
```

The bridge resource policy names only the exact aggregator role. Other
principals of the deployment account invoke the region-pinned endpoint directly
when their identity-based policy allows `execute-api:Invoke` on it; no
statement admits the account as a whole. In other partitions this is the
supported workload ingress because Global Accelerator is omitted:

```text
User (region-pinned in `aws`; required ingress elsewhere) → Regional API Gateway → HMAC-signing VPC Lambda
  → Internal Regional ALB (private-root TLS) → EKS pod (re-encrypted HTTPS)
```

**Pros:**

- Direct, explicitly selected regional route
- Same IAM and request-bound HMAC model as the global path
- Useful for deterministic regional operations

**Cons:**

- Separate endpoint per region
- No automatic cross-region failover on a directly invoked endpoint
- Each direct caller needs `execute-api:Invoke` on the bridge in its own IAM policy

`api_gateway.regional_api_enabled` is deprecated and no longer changes the
bridge (the synth warns about it and ignores it); it used to add a
resource-policy statement that let every principal of the account call it
without that permission.

**Use Regional APIs:**

```bash
# CLI flag
gco --regional-api jobs list --region us-east-1

# Or environment variable
export GCO_REGIONAL_API=true
gco jobs list --region us-east-1
```

## How Components Work Together

Here's what happens when you submit a job:

```text
1. You run: gco jobs submit my-job.yaml

2. CLI signs request with your AWS credentials (SigV4)
   └─► API Gateway validates your IAM permissions

3. Lambda proxy signs the exact backend request
   └─► Binds timestamp, nonce, method, target, and body digest without sending the key

4. In `aws`, private-root TLS traverses Global Accelerator to a healthy regional ALB; elsewhere, a regional VPC proxy connects directly
   └─► Global Accelerator forwards TCP/443 without termination when present

5. The ALB terminates the private-root connection and re-encrypts the target hop to a TLS-only proxy sidecar on pod port 8443
   └─► The sidecar hot-reloads its projected leaf, forwards only over pod loopback, and backend HMAC verifies trusted-proxy key possession, freshness, request integrity, and nonce replay

6. Manifest Processor pod processes the job
   └─► Validates YAML, applies to Kubernetes

7. Kubernetes scheduler sees pending pod
   └─► Finds appropriate nodepool

8. EKS Auto Mode provisions node (if needed)
   └─► Launches EC2 instance matching requirements

9. Pod runs on provisioned node
   └─► Your job executes

10. Job completes, outputs saved to EFS/FSx
    └─► Data persists after pod terminates
```

## Common Workflows

### Submit a Simple Job

```bash
# Check what regions are available
gco capacity status

# Submit to the region you choose
gco jobs submit-sqs my-job.yaml --region us-east-1

# Or ask GCO to pick the deployed region that ranks highest on capacity
gco jobs submit-sqs my-job.yaml --auto-region

# Check job status
gco jobs list --all-regions

# Get logs
gco jobs logs my-job -n gco-jobs -r us-east-1
```

### Run a GPU Training Job

```bash
# Check GPU capacity
gco capacity check --instance-type g5.xlarge --region us-east-1

# Submit GPU job
gco jobs submit-sqs examples/gpu-job.yaml --region us-east-1

# Monitor
gco jobs list -r us-east-1 -n gco-jobs
```

### Save Job Outputs

```bash
# Submit a job that writes efs-output-example/results.json to EFS
gco jobs submit-direct examples/efs-output-job.yaml -r us-east-1

# Wait for completion
gco jobs list -r us-east-1 -n gco-jobs

# Download outputs (works even after the pod is deleted)
gco files download efs-output-example ./efs-results -r us-east-1
```

Both commands run kubectl, so they need an EKS access entry (`gco stacks access -r us-east-1`).
The API endpoint is private by default: from outside the VPC, add `--via-ssm auto` to each of
them to reach it through a self-terminating SSM bastion.

### Submit via Global Job Queue

Use the DynamoDB-backed queue when you need centralized tracking and status
history. A finished job's record and its history stay for 90 days after it
finishes by default (`manifest_processor.central_queue_record_retention_days`;
see [Queue Record Retention](API.md#queue-record-retention)). Replace
`<JOB_ID>` with a queue job ID from `gco queue list`:

```bash
# Submit to queue targeting a region
gco queue submit my-job.yaml --region us-east-1

# Track status
gco queue list --status running
gco queue get <JOB_ID>

# View queue statistics
gco queue stats
```

### Deploy an Inference Endpoint

GCO supports long-running inference endpoints across regions with automatic reconciliation:

```bash
# Deploy a vLLM endpoint
gco inference deploy my-llm -i vllm/vllm-openai:v0.34.0 --gpu-count 1

# Check status
gco inference status my-llm

# Send a prompt
gco inference invoke my-llm -p "Hello, world"
```

See [Inference Guide](INFERENCE.md) for the full guide including model weight management and canary deployments.

---

**Next Steps:**

- [Learning Path](LEARNING_PATH.md) - Learn GCO hands-on, one level at a time, starting with a level that costs nothing
- [Quick Start Guide](../QUICKSTART.md) - Get running in under 60 minutes
- [Architecture Details](ARCHITECTURE.md) - Deep dive into the system
- [CLI Reference](CLI.md) - Complete command documentation
