# Inference Serving Guide

Deploy and manage multi-region GPU inference endpoints with Global Capacity Orchestrator (GCO).

## Table of Contents

- [Overview](#overview)
- [Architecture](#architecture)
- [Model Weight Management](#model-weight-management)
- [Deploying Inference Endpoints](#deploying-inference-endpoints)
- [Supported Frameworks](#supported-frameworks)
- [Disaggregated Inference (Mooncake)](#disaggregated-inference-mooncake)
- [Managing Endpoints](#managing-endpoints)
- [Invoking Endpoints](#invoking-endpoints)
- [Multi-Region Deployment](#multi-region-deployment)
- [Monitoring Endpoint Status](#monitoring-endpoint-status)
- [Example Workflows](#example-workflows)

## Overview

GCO's inference serving extends the platform beyond batch GPU jobs to support long-running inference endpoints.
You define an endpoint once, and GCO deploys it across your target regions with automatic reconciliation, model weight syncing, and [Global Accelerator](https://docs.aws.amazon.com/global-accelerator/latest/dg/what-is-global-accelerator.html) routing.

Key capabilities:

- Deploy inference endpoints to one or more regions with a single command
- Automatic model weight sync from S3 to each region via init containers
- DynamoDB-backed desired state with continuous reconciliation
- Rolling updates, scaling, stop/start without losing configuration
- Global Accelerator routing to a healthy region (see [Multi-Region Deployment](#multi-region-deployment) for which one)
- Support for [vLLM](https://docs.vllm.ai/en/latest/), [SGLang](https://docs.sglang.ai/), and [Triton](https://docs.nvidia.com/deeplearning/triton-inference-server/user-guide/docs/index.html) out of the box

## Architecture

Inference serving has a DynamoDB-backed control plane and an authenticated
request plane. Endpoint workloads never receive direct public ALB rules.

```text
Control plane
─────────────
User / automation → gco inference deploy → DynamoDB desired state
                                                │
                              regional inference_monitor polls
                                                │
                 ┌──────────────────────────────┴──────────────────────────────┐
                 ▼                                                             ▼
        us-east-1 EKS                                                eu-west-1 EKS
   Deployment + ClusterIP Service                               Deployment + ClusterIP Service
   optional HPA/KEDA + model sync                               optional HPA/KEDA + model sync

Authenticated request plane
───────────────────────────
Client (SigV4)
      │
      ▼
edge-optimized API Gateway (AWS-managed TLS + SigV4)
      │
      ▼
global inference-streaming Lambda (request-bound HMAC) → Global Accelerator (TCP/443)
                                                │
                                                ▼
                                  internal regional ALB (private-root TLS)
                                                │ re-encrypted HTTPS to the proxy's TLS sidecar
                                                ▼
                                      authenticated inference proxy
                                                │ HTTPS :8443, verified against the internal CA
                                                ▼
                  endpoint ClusterIP Service → model pod TLS sidecar → model server
```

### How It Works

1. `gco inference deploy` writes the endpoint spec to the
   `<project_name>-inference-endpoints` DynamoDB table in the global Region
   (`gco-inference-endpoints` for the default project). Every `gco inference`
   command reads the table of the project and global Region the CLI
   configuration names (cdk.json `project_name` and
   `deployment_regions.global`, or `GCO_PROJECT_NAME` and
   `GCO_GLOBAL_REGION`).
2. The `inference_monitor` in each target region polls the table every 15
   seconds and reconciles the local workload.
3. For a plain endpoint, the monitor creates or updates a Deployment and
   ClusterIP Service, plus an HPA or [KEDA](https://keda.sh/) ScaledObject when requested. Mooncake
   endpoints add role workloads, internal Services, and a PD proxy. Every
   model pod carries a TLS sidecar, and every model Service publishes only its
   port 8443 (see [Model Endpoint TLS](#model-endpoint-tls)).
4. The shared `/inference` rule on the `gco-system/gco-routes` HTTPRoute
   (attached to the `gco-gateway` Gateway) is the only ALB route for inference
   traffic; the monitor never creates endpoint-specific routes.
5. API Gateway authenticates the client with IAM over AWS-managed TLS. The
   inference-only Node.js Lambda binds the method, target, body digest,
   timestamp, and nonce into a short-lived HMAC envelope, then uses strict
   private-root TLS through Global Accelerator to a healthy regional ALB.
   Global Accelerator forwards TCP/443 and never terminates TLS; the ALB
   terminates that private-root connection and re-encrypts the target hop to
   the dedicated inference proxy pod's TLS-only sidecar. The sidecar
   hot-reloads its projected leaf and forwards the stream over pod loopback.
6. The inference proxy validates that envelope, checks endpoint state and an
   allowlist of serving paths, then streams the response from a strictly derived
   in-cluster Service name over HTTPS on port 8443, verifying the endpoint's
   certificate against the GCO internal CA. Mooncake admin, metrics, debug, and
   documentation paths are never forwarded.

### Shared Internal ALB

Each region has one internal ALB managed by the AWS Load Balancer Controller
from the shared `gco-system/gco-gateway` Gateway API resources, registered with
Global Accelerator, and configured with a short-lived regional ACM leaf for
`backend.<project>.gco.internal`. The proxy sends and verifies that identity
through explicit SNI while connecting to the accelerator DNS name. This keeps
the public boundary narrow:

- The ALB exposes the shared platform Gateway, not one route per model.
- `/inference/*` first reaches the dedicated authenticated inference proxy.
- Plain endpoints resolve to `https://<name>.gco-inference.svc.cluster.local:8443`;
  split Mooncake endpoints resolve to `<name>-proxy` in the same namespace, on
  the same port.
- No ExternalName bridge, endpoint-specific target group, direct Global
  Accelerator URL, or public model Service is required.

### Model Endpoint TLS

The hop from the inference proxy to a model is HTTPS, verified against the GCO
internal CA (the chain is described in
[ARCHITECTURE.md → In-cluster TLS](ARCHITECTURE.md#in-cluster-tls)):

- **A TLS sidecar in every managed model pod.** The inference monitor adds an
  `endpoint-tls-proxy` container to every pod it renders (plain, canary,
  prefill, decode, store, and the Mooncake PD proxy). It serves the
  `gco-inference-tls` wildcard certificate (`*.gco-inference.svc`,
  `*.gco-inference.svc.cluster.local`) on port 8443 and relays the decrypted
  bytes to the model server on `127.0.0.1:<port>`. The model server keeps its
  own bind address, port, and probes, which the kubelet and the Mooncake side
  channels use.
- **A multi-arch image.** GCO's service images are built for linux/amd64 only,
  but model pods also land on arm64 (Graviton GPU) nodes, so the sidecar does
  not reuse a service image. It runs the stdlib-only `gco/services/tls_proxy.py`
  source, which the monitor publishes in a per-endpoint `<name>-tls-proxy`
  ConfigMap, on the official Python 3.14 slim image from Amazon ECR Public
  (`public.ecr.aws/docker/library/python`), pinned by tag and OCI index digest
  in `ENDPOINT_TLS_PROXY_IMAGE` (`gco/services/inference_monitor_tls.py`; override
  it with that variable on the inference monitor). It runs as UID 65532
  with a read-only root filesystem, no capabilities, no AWS credentials, and
  socket probes against its own listener only, so a slow model never restarts
  the sidecar. It requests 50m CPU and 64Mi of memory, is memory-limited but not
  CPU-limited (throttling never delays streamed tokens), and drains accepted
  streams for 25 seconds of the pod's 30-second termination grace.
- **Services publish 8443 only.** Every model Service (`<name>`,
  `<name>-canary`, `<name>-proxy`, `<name>-prefill`, `<name>-decode`) exposes a
  single port, 8443 (`https`, target port `https`), and the `gco-inference`
  NetworkPolicies admit the inference proxy on that port only. Because the
  sidecar owns 8443 in the pod, an endpoint whose `port` is 8443 is refused at
  reconcile; its region status reports the error.
- **The inference proxy** opens a new HTTPS client for every request, trusting
  only the internal CA and checking that the certificate names the Service it
  dialled. Keep-alive is off on purpose, so kube-proxy balances each request
  across the Ready replicas, and only an `Accept-Encoding` the caller sent
  reaches the model. Because the trust is looked up per request, a rotated CA
  bundle takes effect on the next request without restarting the proxy.
- **The Mooncake PD proxy** binds `127.0.0.1:8000` behind its pod's sidecar and
  dials `https://<name>-prefill.gco-inference.svc.cluster.local:8443` and
  `https://<name>-decode.gco-inference.svc.cluster.local:8443`, trusting only
  the internal CA (`PD_PROXY_CA_FILE=/var/run/gco/ca/ca.crt`, the `ca.crt` key
  of `gco-inference-tls` projected on its own). Like the inference proxy it
  opens a new client for every prefill and decode call with keep-alive off,
  so kube-proxy spreads the calls across the Ready role pods, and it re-reads
  the CA bundle when the file changes, so a rotated CA takes effect on the
  next call without restarting the pod. While the bundle is unusable, or no
  decode pod accepts the connection, the proxy answers 503
  (`no_decode_backend`); a decode call that times out otherwise answers 504
  and any other transport failure 502, as the inference proxy maps them. Its
  probes are exec checks against its loopback `/healthz`.

**Calling a model from inside the cluster.** Model Services no longer answer
plain HTTP. A workload of your own that calls one directly must use
`https://<service>.gco-inference.svc.cluster.local:8443`, trust the internal CA
(the `ca.crt` key of any GCO certificate Secret, for example
`gco-inference-tls`), and be admitted by a NetworkPolicy: the shipped
`gco-inference` policies admit only the inference proxy from outside the
namespace. The authenticated `/inference/<name>/...` path through the API is the
supported way in.

**The monitor's objects are its own.** In `gco-inference`, the admission policy
`gco-tenant-write-fence` lets only the inference monitor create an object
labelled `gco.io/type: inference`, change what one of its objects runs or
carries, write the `<name>-tls-proxy`, `<name>-pd-proxy` and `<name>-mooncake`
ConfigMaps its pods mount, or set its provenance annotations; only cert-manager
writes `gco-inference-tls`. That covers cluster administrators too, so change an
endpoint through `gco inference` (or the API), not `kubectl edit`. A manifest
you apply yourself (the `examples/inference-*.yaml` Deployments, say) keeps the
label on its pod template, which joins the model pods' network rules, and off
the Deployment and Service themselves. See
[ARCHITECTURE.md → Tenant write fence](ARCHITECTURE.md#tenant-write-fence).

**Upgrading existing endpoints.** On an in-place redeploy, the monitor adds the
sidecar to each existing endpoint Deployment (a digest annotation,
`gco.io/endpoint-tls-proxy-digest`, detects a missing or outdated sidecar) and
moves each existing Service to 8443 in place, keeping its ClusterIP and DNS
name. Every endpoint re-rolls once, and is unavailable through the inference
proxy from the moment the upgraded proxy dials 8443 until the endpoint's first
TLS-capable pod is Ready; the new pod needs a free GPU and a model load, so
plan the upgrade like an image update. A later change to the sidecar program
alone reaches running sidecars at their next restart and does not roll GPU
pods. The digest hashes the sidecar as the API server receives it, unset
fields omitted, so a Kubernetes client upgrade that adds model fields does not
change it either; the stamps v8.22.x and v8.23.0 wrote (their digest followed
the client's model schema) are recognized and left in place, so upgrading from
either rolls no pod whose sidecar is unchanged.
See [UPGRADING_ARCHIVE.md](UPGRADING_ARCHIVE.md#in-cluster-tls-and-tracing).

### Self-Healing

The inference monitor recreates missing endpoint Deployments and Services,
reconciles images and replica counts, and reports per-region readiness or
errors to DynamoDB. When `model_source` is set, the Deployment includes an init
container that syncs model weights from S3 to regional EFS.

One monitor pod per Region reconciles at a time, holding the
`inference-monitor-leader` Lease (three reconcile intervals long, renewed every
interval while a pass runs); the other replica stands by. The manifests create
that Lease (`02-rbac.yaml`), and the monitor may only read and update it; while
it is missing, no replica reconciles and both log a warning. The standby takes
the Lease only after seeing its record unchanged for a full Lease duration, and
the leader stops mutating one Lease duration after its last successful renewal.
Both are timed on the pod's own monotonic clock, never by comparing the
record's `renewTime` with the pod's wall clock, so a pod whose clock runs ahead
cannot take a Lease that is still being renewed. Every Kubernetes call
the monitor makes is bounded by `K8S_API_TIMEOUT` (default 30 seconds per
attempt), and a pass that finishes no endpoint for ten reconcile intervals
(150 seconds at the default 15) stops renewing the Lease, so a wedged leader
hands over to the standby within one more Lease duration instead of holding
leadership for as long as it hangs. When the leader pod is stopped (a rollout
or a node drain sends SIGTERM), a pass in progress finishes the endpoint it is
reconciling and starts no other, and the monitor then releases the Lease, so
the standby takes over on its next attempt (within one reconcile interval)
instead of waiting for the Lease to expire. The monitor's liveness probe fails
once its loop has shown no progress (a finished iteration, leader or standby,
or a step of a running pass) for the stall deadline plus one Lease duration
(195 seconds at the default interval), so the kubelet restarts a wedged
leader after the standby has taken over; a healthy standby stays live. The
monitor exports both numbers as the `seconds_since_last_progress` and
`liveness_window_seconds` gauges.

Separately, the health monitor verifies that the ALB hostname stored in SSM
matches the `gco-system/gco-gateway` Gateway status address. If cluster
recreation changes the ALB, SSM is refreshed so the regional VPC proxy and
Global Accelerator registration use the current internal endpoint. The global aggregator discovers
regional API Gateway outputs through CloudFormation and never reads this ALB
registry. Endpoint state transitions
(`deploying` → `running` → `stopped` → `deleted`) remain driven by the CLI and
regional reconciliation.

### Inference-Optimized nodepool

Inference workloads use a [Karpenter](https://karpenter.sh/) nodepool with `WhenEmpty` consolidation policy.
Unlike batch job nodepools that aggressively consolidate underutilized nodes, inference nodes are only removed when completely empty.
This prevents disruption to long-running serving pods.

## Model Weight Management

GCO provides a central S3 bucket (KMS-encrypted) for storing model weights. Models uploaded here are automatically available to inference endpoints across all regions.

### Upload Model Weights

```bash
# Upload a directory of model files
gco models upload ./my-model-weights/ --name llama3-8b

# Upload a single file
gco models upload ./weights.safetensors --name my-model
```

### List Models

```bash
gco models list
```

Output:

```text
  Models (2 found)
  ----------------------------------------------------------------------
  NAME                      FILES  SIZE (GB) S3 URI
  ----------------------------------------------------------------------
  llama3-8b                    12      14.96 s3://gco-models-xxx/models/llama3-8b
  my-model                      1       0.50 s3://gco-models-xxx/models/my-model
```

### Get Model URI

```bash
# Get the S3 URI for use with --model-source
gco models uri llama3-8b
# Output: s3://gco-models-xxx/models/llama3-8b
```

### Delete a Model

```bash
gco models delete llama3-8b -y
```

### How Model Sync Works

When you deploy an endpoint with `--model-source`, the inference_monitor adds an init container to the Deployment that:

1. Runs before the inference container starts
2. Uses `aws s3 sync` to copy the weights from S3 to `/models/<endpoint name>` on the inference namespace's EFS volume (the `efs-claim` PVC in `gco-inference`)
3. Shares that volume with the inference container, mounted at `/models`, so `-e MODEL=/models/<endpoint name>` (or the server's own model flag) points at the weights

This happens automatically in every target region, so model weights are always local to the cluster.
The init container runs as `gco-service-account`, whose role reads the model bucket and the two shared buckets ([Cluster Shared Bucket](CLUSTER_SHARED_BUCKET.md), [Regional Shared Bucket](REGIONAL_SHARED_BUCKET.md)) and no other bucket, so upload weights with `gco models upload` rather than pointing `--model-source` at a bucket of your own (or grant that role read access to it).
The inference volume is separate from the `gco-shared-storage` volume that jobs mount in `gco-jobs` (each PVC gets its own EFS access point), so weights a job writes there aren't visible to an endpoint.
`--model-path` mounts the same `/models` volume without syncing anything.

Deleting the endpoint removes the synced weights again.
Once the endpoint's Kubernetes objects are gone from a Region, the inference monitor runs a Job, `<endpoint name>-rmcache`, that deletes `/models/<endpoint name>` and `/models/<endpoint name>-canary` (where a [canary](#canary-deployments-ab-testing) synced its copy) from that Region's volume.
The Job removes those directories whatever they hold, so keep files of your own elsewhere on the volume; a directory another endpoint syncs into is left alone.
An endpoint deployed without `--model-source` has nothing removed.
Removing a Region from an endpoint keeps its weights in that Region until the endpoint is deleted, so adding the Region back syncs only what changed.

## Deploying Inference Endpoints

### Basic Deployment

```bash
# Deploy vLLM serving a model (downloads from Hugging Face at startup)
gco inference deploy my-llm \
  -i vllm/vllm-openai:v0.35.0 \
  --gpu-count 1 \
  -e MODEL=Qwen/Qwen2.5-1.5B-Instruct
```

`MODEL` names the model to serve: a Hugging Face model ID, or a path such as
`/models/<endpoint>` for weights synced from S3. vLLM doesn't read the variable
itself, so for a vLLM endpoint the renderer starts the server with
`--model $(MODEL)` (the kubelet expands it at container start) unless the
`--extra-args` already name the model with `--model`, a positional model tag,
or `--config`. Releases before v8.12.0 did not, and the monitor renders the
arguments only when it creates the Deployment, so an endpoint created on an
older release keeps serving vLLM's default model until it is recreated; see
[Invoke Says the Model Does Not Exist](TROUBLESHOOTING.md#invoke-says-the-model-does-not-exist). Other vLLM settings are server flags too: pass each token as one
`--extra-args` value, for example `--extra-args=--max-model-len --extra-args
4096`. An environment variable such as `MAX_MODEL_LEN` has no effect.

The examples on this page use ungated models. A gated model such as
`meta-llama/Llama-3.1-8B-Instruct` needs a Hugging Face token to download, and
values passed with `-e` are stored in plain text in the endpoint record and the
Deployment. Download gated weights with your own token instead, upload them
with `gco models upload`, and deploy them with `--model-source` as shown next.

### Deployment with S3 Model Weights

```bash
# Upload weights first
gco models upload ./llama3-weights/ --name llama3-8b

# Deploy with model sync from S3
gco inference deploy my-llm \
  -i vllm/vllm-openai:v0.35.0 \
  --gpu-count 1 \
  --model-source $(gco models uri llama3-8b) \
  -e MODEL=/models/my-llm
```

### Full Options

```bash
gco inference deploy ENDPOINT_NAME \
  --image IMAGE                    # Container image (required)
  --region REGION                  # Target region(s), repeatable (default: all)
  --replicas N                     # Replicas per region (default: 1)
  --gpu-count N                    # GPUs per replica (default: 1)
  --gpu-type TYPE                  # Preferred instance type (e.g. g5.xlarge); a hint, not a requirement
  --framework vllm|sglang          # Strict runtime adapter (see Supported Frameworks)
  --extra-args TOKEN               # One server argument per value, repeatable
  --port PORT                      # Container port (default: 8000; not 8443, the TLS sidecar's)
  --model-path PATH                # Mount the inference EFS volume at /models (no sync)
  --model-source S3_URI            # Model-bucket URI ($(gco models uri NAME)), synced by an init container
  --health-path PATH               # Health check endpoint (default: /health)
  --env KEY=VALUE                  # Environment variable, repeatable
  --namespace NS                   # K8s namespace (default: gco-inference)
  --label KEY=VALUE                # Label, repeatable
```

### What Gets Created

For each target region, the inference monitor creates:

- **Deployment** — Runs the inference container with GPU resources and an
  optional init container for S3 model sync.
- **ClusterIP Service** — Gives the authenticated platform proxy a stable,
  in-cluster destination on port 8443 only.
- **TLS sidecar and its ConfigMap** — The `endpoint-tls-proxy` container in
  every pod and the `<name>-tls-proxy` ConfigMap it runs from (see
  [Model Endpoint TLS](#model-endpoint-tls)).
- **Optional autoscaler** — A native HPA for CPU/memory metrics or KEDA
  ScaledObject when GPU metrics are requested.

Every object is named after the endpoint: `<name>` plus `-canary`, `-prefill`,
`-decode`, `-proxy`, `-admin`, `-mooncake`, `-pd-proxy` or `-tls-proxy`, and
KEDA's `keda-hpa-<name>[-prefill|-decode]`. An endpoint name is therefore a
DNS-1035 label of at most 55 characters (`<name>-prefill` must fit 63), and
`gco inference deploy` refuses a name whose derived object names overlap
another endpoint's, in either direction: `llama-canary` beside `llama`, or
`foo-proxy` beside a Mooncake `foo`. The monitor also labels each object it
creates with `gco.io/endpoint: <name>` (object metadata only, never a pod
template) and never patches, claims or deletes an object labelled for another
endpoint. Objects created before the label existed get it on their next
metadata claim; until then, one of another lifecycle whose name another
endpoint also derives is left untouched rather than cleaned up as stale. The
[tenant write fence](ARCHITECTURE.md#tenant-write-fence) lets only the monitor
set, change or remove the label on the objects it manages.

This endpoint autoscaler is separate from the shared `inference-proxy` data
plane. Each regional stack installs the managed EKS Metrics Server add-on that
feeds per-container resource metrics to the proxy's `autoscaling/v2` HPA. The
shared Deployment preserves a high-availability floor of
`inference_proxy.min_replicas` pods (3 by default, one per AZ) and scales to
`inference_proxy.max_replicas` (10 by default) when the application reaches 70%
CPU or 80% memory, or when its TLS sidecar reaches the configurable CPU target
(70% by default) against its configurable request (`100m` by default). Set the
exact-integer `inference_proxy.min_replicas` (1-50), `max_replicas` (1-100, at
least the floor), `tls_proxy_cpu_request_millicores` (1-250) and
`tls_proxy_cpu_target_utilization_percentage` (1-100) values in `cdk.json`; the
request is rendered as a Kubernetes millicore quantity and is the utilization
denominator. Kubernetes evaluates each `ContainerResource` signal independently
and uses the largest desired replica count, so TLS pressure cannot hide
application pressure. TLS memory is not a scale signal because established
streams remain on their original pod and retained Python RSS may not fall when
new replicas start. Application resources and signals, proxy memory and CPU
limit, HPA behavior, the `maxUnavailable: 1` disruption budget, and drain
settings remain fixed. Scale-down retains a 15-minute stabilization window. The
Deployment's `replicas` (the same floor value) seeds only initial creation;
kubectl-applier update patches omit that HPA-owned field so reconciliation
cannot reset a live scale decision.

Stream shutdown is protected end to end: the ALB target group drains for 900
seconds, `preStop` removes a terminating pod from readiness before shutdown,
Uvicorn gets a 900-second graceful-shutdown timeout, and Kubernetes allows 930
seconds before forcing termination. The kind CI job installs pinned Metrics
Server and requires the HPA to report `ScalingActive=True`, rather than merely
checking that the API server admitted the object.

The shared `gco-system/gco-routes` HTTPRoute already owns `/inference/*`; no
endpoint-specific route, public Service, or ALB target group is created.

## Supported Frameworks

GCO works with any containerized inference server. These frameworks have example manifests in `examples/`:

| Framework | Image Example | Default Port | Health Path | Use Case |
|-----------|--------------|-------------|-------------|----------|
| [vLLM](https://docs.vllm.ai/en/latest/) ([example](../examples/inference-vllm.yaml)) | `vllm/vllm-openai:v0.35.0` | 8000 | `/health` | OpenAI-compatible LLM serving |
| [SGLang](https://docs.sglang.ai/) ([example](../examples/inference-sglang.yaml)) | `lmsysorg/sglang:v1.0.1` | 30000 | `/health` | High-throughput LLM serving with RadixAttention |
| [Triton](https://docs.nvidia.com/deeplearning/triton-inference-server/user-guide/docs/index.html) ([example](../examples/inference-triton.yaml)) | `nvcr.io/nvidia/tritonserver:26.11-py3` | 8000 | `/v2/health/ready` | Multi-framework model serving |

`gco inference deploy --framework` accepts `vllm` and `sglang`. These two are
the runtimes with a strict adapter contract: the persisted framework selects
the renderer arguments and probes, the request body `gco inference invoke`
builds, and the model-identity document `gco inference models` reads. Triton
and any other server deploy without `--framework`. The CLI recognises a Triton
image and speaks its KServe v2 API (see [Triton Example](#triton-example));
anything else gets OpenAI-compatible requests.

Every model container gets a startup probe on its health path that holds
liveness off for up to 20 minutes (15-second period, 80 attempts). A model
server answers its health path only once the weights are downloaded and
loaded, which for a multi-gigabyte checkpoint takes longer than the liveness
budget; without the startup probe the kubelet would restart the container
mid-download, and every restart starts the download again.

PyTorch's TorchServe is not listed any more either: its project notice states
it is no longer actively maintained, with no planned updates, bug fixes, new
features, or security patches, so GCO no longer ships an example for it.

Hugging Face's Text Generation Inference (TGI) was the second strict runtime
until it entered maintenance mode on 2025-12-11 and its repository was
archived read-only on 2026-03-21; SGLang replaced it and the TGI adapter was
removed outright. `--framework tgi` is no longer a choice, the renderer,
`gco inference invoke`, and `gco inference models` no longer recognise a
record persisted as `tgi`, and the authenticated proxy no longer exposes TGI's
`/info` and `/generate_stream` paths. An endpoint that is still running TGI
has to be redeployed with `--framework sglang` or `vllm`.

### vLLM Example

```bash
gco inference deploy vllm-qwen \
  -i vllm/vllm-openai:v0.35.0 \
  --gpu-count 1 \
  -e MODEL=Qwen/Qwen2.5-1.5B-Instruct \
  --extra-args=--max-model-len --extra-args 4096
```

The renderer starts vLLM with `--model $(MODEL)` (see
[Basic Deployment](#basic-deployment)). `gco inference invoke` sends the model
name the server answers to: `--served-model-name` when the arguments set it,
otherwise the model the arguments or `MODEL` name, otherwise the first entry of
`/v1/models`.

### Structured decisions (`/v1/systemone`)

vLLM v0.32.0 adds `POST /v1/systemone`, which answers typed questions about a
state from the model's label probabilities instead of generating free text.
Each question is a `choice` (pick one named option), a `noul` (yes or no), or a
`score` (a position on an ordered scale), and every answer comes back with its
probabilities and a `diagnostics` entry whose `label_mass` says how much of the
model's probability went to the labels at all. The authenticated inference
proxy forwards `POST` on this path (see
[API.md → Allowed Upstream Paths](API.md#allowed-upstream-paths)).
vLLM v0.33.0 added a second route over the same read strategies, `POST /v1/decisions`, in the shape of OpenAI's Decisions API; the proxy forwards it too (see [The OpenAI Decisions API](#the-openai-decisions-api-v1decisions)).
Since v0.34.0, `/v1/systemone` refuses a request that supplies its own chat template unless the server runs with `--trust-request-chat-template`.

vLLM serves the endpoint only for architectures with a registered read
strategy (in v0.35.0: `LiquidAI/d1-3B`, `Cloudflare/clef-omni`, ClefFlash,
D3, DiffusionGemma, Gemma 4, and the Qwen3 / Qwen3.5 families), and generation models need
`--logprobs-mode raw_logprobs` or `processed_logprobs`. Without either, the
server starts normally but `/v1/systemone` answers that the model does not
support it. `LiquidAI/d1-3B` is a 3B vision-language decision model (about
6.3 GB of weights, under its own `lfm1.0` license) that fits a single 24 GB
GPU:

```bash
gco inference deploy d1-decisions \
  -i vllm/vllm-openai:v0.35.0 \
  --gpu-count 1 \
  -e MODEL=LiquidAI/d1-3B \
  --extra-args=--logprobs-mode --extra-args raw_logprobs \
  --extra-args=--max-model-len --extra-args 8192

gco inference invoke d1-decisions --path /v1/systemone -d '{
  "state": "Order 1182: 3 items, paid by card, shipped 9 days after the promised date. The customer asked for a refund twice.",
  "questions": {
    "topic":  {"type": "choice", "instructions": "What is this mainly about?",
               "criteria": {"shipping": "Delivery or delays", "billing": "Payments or refunds", "product": "Item quality"}},
    "late":   {"type": "noul", "instructions": "Did the order ship late?"},
    "urgency": {"type": "score", "instructions": "How urgent is a reply?",
               "criteria": ["low", "medium", "high"]}
  }
}'
```

`criteria` maps option names to descriptions for `choice`, is an optional
`{"true": ..., "false": ...}` object for `noul`, and is an ordered list of at
least two levels for `score`. A request carries at most 64 questions. The
`state` can be text or any JSON value; `images` takes image URLs or data URLs
for models that see, and `model` can be omitted because the endpoint serves one
model. Each answer carries its `probabilities` and a `confidence` (the chosen
label's probability times `label_mass`), plus one type-specific field: `choice`
is the most likely option's name, `noul` is the probability of yes, and `score`
is the expected level index (0-based, with a `legend` mapping indexes to the
level names):

```json
{
  "object": "structured_decision",
  "model": "LiquidAI/d1-3B",
  "answers": {
    "topic":   {"type": "choice", "choice": "shipping", "confidence": 0.86,
                "probabilities": {"shipping": 0.87, "billing": 0.12, "product": 0.01}},
    "late":    {"type": "noul", "noul": 0.97, "confidence": 0.96,
                "probabilities": {"yes": 0.97, "no": 0.03}},
    "urgency": {"type": "score", "score": 1.62, "confidence": 0.61,
                "legend": {"0": "low", "1": "medium", "2": "high"},
                "probabilities": {"0": 0.03, "1": 0.32, "2": 0.65}}
  },
  "usage": {"input_tokens": 412, "output_tokens": 0},
  "diagnostics": {"topic": {"label_mass": 0.99, "argmax_is_label": true}}
}
```

(abridged: `diagnostics` has one entry per question.) On a
[disaggregated (Mooncake)](#disaggregated-inference-mooncake) endpoint the
prefill/decode proxy sends `/v1/systemone` and `/v1/decisions` straight to a
decode pod with the body unchanged, like any other non-completion request.

#### The OpenAI Decisions API (`/v1/decisions`)

`POST /v1/decisions` is vLLM's text-only implementation of OpenAI's [Decisions API](https://developers.openai.com/api/docs/guides/decisions), over the same read strategies as `/v1/systemone`.
The inference proxy forwards it the same way, and its request and response are the shapes the OpenAI Python SDK's `client.decisions.create` (3.26.0 or newer) sends and reads.
It serves only the read strategies that generate: `LiquidAI/d1-3B`, DiffusionGemma, Gemma 4 and the Qwen3 / Qwen3.5 families.
`Cloudflare/clef-omni`, ClefFlash and D3 answer `/v1/systemone` only, and `/v1/decisions` answers them with 501.
The request names the model, takes a text `input` (a string, or a list of user messages) and lists `predicate`, `choice` and `score` questions.
vLLM accepts 1 to 64 questions, 2 to 26 choices and 2 to 10 score levels, and rejects fields it does not know:

```bash
gco inference invoke d1-decisions --path /v1/decisions -d '{
  "model": "LiquidAI/d1-3B",
  "input": "Order 1182: 3 items, paid by card, shipped 9 days after the promised date. The customer asked for a refund twice.",
  "questions": [
    {"type": "choice", "name": "topic", "instructions": "What is this mainly about?",
     "choices": [{"value": "shipping"}, {"value": "billing"}, {"value": "product"}]},
    {"type": "predicate", "name": "late", "instructions": "Did the order ship late?"},
    {"type": "score", "name": "urgency", "instructions": "How urgent is a reply?",
     "levels": [{"label": "low"}, {"label": "medium"}, {"label": "high"}]}
  ]
}'
```

The answers keep the questions' order and echo each `name`.
A `predicate` answer carries the `probability` of yes; a `choice` answer its `choice`, the `probabilities` of the supplied values and a `confidence`; a `score` answer its `score` (the probability-weighted average of the zero-based level indices), the `probabilities` of the levels and a `confidence`.
Probabilities are normalized over the supplied options, and `confidence` is the winning label's probability over the whole vocabulary:

```json
{
  "model": "LiquidAI/d1-3B",
  "answers": [
    {"type": "choice", "name": "topic", "choice": "shipping", "confidence": 0.86,
     "probabilities": [{"value": "shipping", "probability": 0.87},
                       {"value": "billing", "probability": 0.12},
                       {"value": "product", "probability": 0.01}]},
    {"type": "predicate", "name": "late", "probability": 0.97},
    {"type": "score", "name": "urgency", "score": 1.62, "confidence": 0.61,
     "probabilities": [{"value": 0, "label": "low", "probability": 0.03},
                       {"value": 1, "label": "medium", "probability": 0.32},
                       {"value": 2, "label": "high", "probability": 0.65}]}
  ],
  "usage": {"input_tokens": 412, "output_tokens": 3, "total_tokens": 415}
}
```

(abridged: `usage` also carries its token details.)

### SGLang Example

```bash
gco inference deploy sglang-qwen \
  -i lmsysorg/sglang:v1.0.1 \
  --framework sglang \
  --port 30000 \
  --gpu-count 1 \
  -e MODEL=Qwen/Qwen2.5-1.5B-Instruct
```

With `--framework sglang` the renderer supplies the official launcher itself
(the `lmsysorg/sglang` image has no entrypoint): the container runs
`python3 -m sglang.launch_server --host 0.0.0.0 --port <--port> --model-path
$(MODEL)`, where `MODEL` is the same environment convention the vLLM renderer
uses. Each `--extra-args` value is one launcher token, so pin an exact model
revision with `--extra-args=--model-path --extra-args <id>
--extra-args=--revision --extra-args <40-hex-commit>`; a `--host`, `--port`,
or `--model-path` you pass this way is never duplicated. A deploy that names
no model either way is refused before anything is persisted, because the pod
could only crash-loop on the launcher's missing `--model-path`. SGLang answers
`/health` with 503 until the model is loaded, so the renderer adds a startup
probe that holds liveness off for up to 20 minutes while the checkpoint
downloads. Once serving, SGLang's `/health` is a real check rather than a
ping: it generates one token and polls for the result at one-second steps, so
a healthy server answers in just over a second and never faster. The
Kubernetes default probe timeout of 1 s therefore fails every probe —
readiness flaps and liveness kills a healthy container every few minutes —
so every probe the renderer places on an inference container states
`timeoutSeconds: 5` (vLLM's included, so the silent kubelet default can never
return): wide enough for the one-second floor and a busy CPU while still
failing a hung engine, whose check runs to SGLang's own 20 s limit and
returns 503. `tests/test_workload_probe_timing_contract.py` holds the
rendered probes to the same rules as the platform manifests.

SGLang's prebuilt kernels (`sgl-kernel`, FlashInfer) target NVIDIA compute
capability 8.0 and newer: A10G (g5), L4 (g6/g6f/gr6), L40S (g6e), A100 (p4d),
H100 (p5). On an older GPU the server crash-loops at startup with `no kernel
image is available for execution on the device` — and the shipped inference
NodePool's cheapest fit is exactly such a GPU, the T4 (g4dn). So the renderer
adds a required node affinity that keeps `--framework sglang` pods off T4,
V100, M60 and K80 nodes (read from the `eks.amazonaws.com/instance-gpu-name`
label; nodes without the label are unaffected), and `gco inference deploy`
refuses a `--node-selector` that pins one of those GPUs or families
(`g4dn`, `p3`, `p2`, `g3`) with the reason. vLLM has no such constraint: it
ships kernels down to compute capability 7.0, so a T4 remains a valid, cheaper
placement for `--framework vllm`.

Not every model runs on SGLang's default kernels either. On v0.5.21,
`microsoft/Phi-3.5-mini-instruct` (head dimension 96) fails during CUDA graph
capture, in the JIT KV-cache kernel with an illegal memory access and in the
FlashInfer backend with `Unsupported head_dim: 96`, on A10G and L40S alike.
Serve such a model with `--extra-args=--attention-backend --extra-args triton
--extra-args=--disable-decode-cuda-graph --extra-args=--disable-prefill-cuda-graph`;
the examples use Qwen2.5-1.5B-Instruct, which runs on the defaults.
SGLang 1.0 removed the flags it deprecated in 0.5, `--disable-cuda-graph` among them, and a removed flag stops the server at startup with the name of its replacement.

### Triton Example

```bash
# Upload a Triton model repository (one directory per model, each with a
# config.pbtxt and numbered version directories)
gco models upload ./triton-repo --name triton-repo

gco inference deploy triton-models \
  -i nvcr.io/nvidia/tritonserver:26.11-py3 \
  --port 8000 \
  --health-path /v2/health/ready \
  --gpu-count 1 \
  --model-source $(gco models uri triton-repo) \
  --extra-args tritonserver \
  --extra-args=--model-repository=/models/triton-models
```

The Triton image doesn't start the server on its own, so the `--extra-args`
run `tritonserver` and point it at the repository the init container synced to
`/models/<endpoint name>`. Triton serves models by name and takes input
tensors rather than a prompt, so `gco inference invoke` needs the model's path
and a KServe v2 inference request (see Triton's
[HTTP/REST and GRPC Protocol](https://docs.nvidia.com/deeplearning/triton-inference-server/user-guide/docs/protocol/README.html)),
and refuses a prompt with that hint:

```bash
gco inference models triton-models   # the loaded models, from /v2/models/stats
gco inference invoke triton-models --path /v2/models/<model>/infer \
  -d '{"inputs": [{"name": "INPUT0", "shape": [3], "datatype": "FP32", "data": [1, 2, 3]}]}'
```

## Disaggregated Inference (Mooncake)

GCO supports Mooncake disaggregated serving, which splits inference into separate prefill and decode roles.
This architecture enables independent scaling of compute-bound prefill and memory-bound decode workloads — prefill nodes can saturate GPU compute filling the KV cache while decode nodes stream tokens at lower utilization.

### Deploy a Disaggregated Endpoint

```bash
gco inference deploy my-llm \
  --mooncake-mode disaggregated \
  --gpu-count 1 \
  --prefill-replicas 2 \
  --decode-replicas 4 \
  -e MODEL=Qwen/Qwen2.5-1.5B-Instruct
```

When `--mooncake-mode disaggregated` is set:

- The inference monitor creates separate Deployments for each role (`{name}-prefill` and `{name}-decode`), fronted by a `{name}-proxy` Deployment and Service
- A shared Mooncake transfer engine enables zero-copy KV cache transfer between roles.
  The default `rdma` intent is rendered to vLLM's EFA-specific point-to-point connector protocol and schedules the role pods on [EFA](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/efa.html); `--mooncake-protocol tcp` selects the non-EFA fallback
- `--mooncake-device-name` optionally binds Mooncake to a specific provider-visible interface; omission leaves device selection to Mooncake/libfabric auto-detection
- The `--image` flag is optional; when omitted, the upstream `vllm/vllm-openai` image (which bundles the Mooncake transfer engine) is used by default.
  The PD proxy defaults to that same image — override it with `--mooncake-proxy-image`.
  The proxy needs `httpx2` in its image, which `vllm/vllm-openai` images include from v0.30.0 on; on an image without it the proxy stops at start with a message naming the package
- `--prefill-replicas` and `--decode-replicas` set the initial replica count for each role (both default to 1)
- The shared authenticated `/inference/{name}/...` route forwards allowlisted
  serving requests to the proxy's ClusterIP Service. No endpoint-specific
  public route is created, and the proxy's `/instances/add` admin path is
  blocked by the platform inference proxy.

#### EFA protocol and device overrides

The default and `--mooncake-protocol rdma` both express GCO's portable RDMA
intent. For role-to-role transfer, GCO writes
`kv_connector_extra_config.mooncake_protocol: efa` into every vLLM
`MooncakeConnector` and schedules those pods on `mooncake-efa-pool`. The mounted
store configuration still uses `protocol: rdma`, which is a separate upstream
Mooncake store setting; this distinction matters in `both` mode, where the
point-to-point and store connectors run together.

Use TCP when EFA is unavailable, or bind a known provider-visible device when
auto-detection is insufficient:

```bash
# No EFA placement or EFA device request
gco inference deploy my-llm \
  --mooncake-mode disaggregated \
  --mooncake-protocol tcp

# EFA path with an explicit device (omit the device flag to auto-detect)
gco inference deploy my-llm \
  --mooncake-mode disaggregated \
  --mooncake-protocol rdma \
  --mooncake-device-name <DEVICE_NAME>
```

Both flags require `--mooncake-mode`. Device names vary by image and instance;
use the name visible to Mooncake/libfabric inside the role pod rather than
assuming a host interface name.

#### Proxy admin key

The PD proxy guards a privileged admin path with an `ADMIN_API_KEY`.
By default you don't manage it: each region's monitor auto-provisions a `{name}-admin` Kubernetes Secret with a generated key and wires it into the proxy by reference (the key never appears in the endpoint spec, a CLI argument, or logs).

To bring your own key instead, create the Secret up front and name it with `--mooncake-admin-key-secret`:

```bash
kubectl create secret generic my-llm-admin \
  --from-literal=ADMIN_API_KEY="$(openssl rand -hex 32)" \
  -n gco-inference

gco inference deploy my-llm --mooncake-mode disaggregated \
  --mooncake-admin-key-secret my-llm-admin
```

A Secret named with `--mooncake-admin-key-secret` must already exist and carry a non-empty `ADMIN_API_KEY`, or the deployment is rejected (so a typo fails fast).
A key is generated for you only when you name no Secret.
Auto-managed Secrets carry the endpoint's immutable lifecycle provenance; an existing conventional `{name}-admin` Secret without matching provenance is treated as an ownership collision and blocks both proxy creation and terminal cleanup rather than being adopted or deleted.
Any explicitly user-named external Secret survives endpoint deletion.

### Per-Role Autoscaling

Each role can autoscale independently based on its own metrics:

```bash
gco inference deploy my-llm \
  --mooncake-mode disaggregated \
  --gpu-count 1 \
  --prefill-replicas 2 --decode-replicas 4 \
  --mooncake-autoscale prefill:1:8:gpu:70 \
  --mooncake-autoscale decode:2:16:cpu:60:gpu:50
```

The `--mooncake-autoscale` format is `ROLE:MIN:MAX[:METRIC:TARGET...]`:

- `ROLE` — `prefill` or `decode`
- `MIN:MAX` — replica bounds for that role
- `METRIC:TARGET` pairs (optional, repeatable) — scaling signals (`cpu`, `memory`, `gpu`, `gpu_memory`)

Each role gets its own KEDA ScaledObject (for GPU metrics) or HPA (for CPU/memory only), targeting just that role's Deployment.
Role ownership uses the same read-confirmed handoff barrier as classic endpoints: recreate, CPU↔KEDA handoff, disabled or removed autoscaling, stop, and start all remove obsolete native/KEDA owners before a Deployment is created or a static replica count is applied.

### Resize Topology

Change the prefill/decode replica counts on a running disaggregated endpoint:

```bash
gco inference set-topology my-llm --prefill 3 --decode 6
```

### Mooncake Modes

| Mode | Description |
|------|-------------|
| `disaggregated` | Separate prefill and decode Deployments with RDMA KV cache transfer between them |
| `store` | Shared per-region KV-cache store: a single `mooncake-master` per region (built-in HTTP metadata server, no etcd) backing hash-based prefix caching |
| `both` | Disaggregated prefill/decode roles plus the shared store (KV is transferred between roles *and* cached for reuse) |

The `store` and `both` modes enable the shared KV-cache store automatically — there is no separate flag to turn it on.
See [Shared KV-Cache Store](#shared-kv-cache-store) for how it is wired.

### Architecture

```text
API Gateway (AWS TLS + SigV4) → streaming HMAC proxy → Global Accelerator (TCP/443)
  → internal ALB (private-root TLS) → pod TLS proxy (re-encrypted HTTPS)
  → authenticated inference proxy (pod-loopback HTTP)
                                                          │ HTTPS :8443 (internal CA)
                                                          ▼
                                                {name}-proxy Service
                                                          │
                                   PD proxy Deployment (TLS sidecar → router on 127.0.0.1:8000)
                                                          │ HTTPS :8443 (internal CA)
                                             ┌────────────┴────────────┐
                                             ▼                         ▼
                                 {name}-prefill Service     {name}-decode Service
                                             │                         │
                                             ▼                         ▼
                                      Prefill Pods                Decode Pods
                                   (compute-bound)              (memory-bound)
                                             └────────────┬────────────┘
                                                          │
                                              Mooncake transfer engine
                                                 (RDMA/TCP KV transfer)
```

### Shared KV-Cache Store

The `store` and `both` modes add a shared Mooncake KV-cache store.
The monitor maintains exactly one `mooncake-master` StatefulSet **per region** (not per endpoint), running the master daemon with its built-in HTTP metadata server — RPC on port 50051 and the metadata endpoint on port 8080.
There is no etcd dependency.
Every vLLM pod in the region reaches this one master, so cached KV blocks are shared across an endpoint's instances through hash-based prefix caching.
Each endpoint's store connector gets its own key namespace, `"cache_prefix": "endpoint-<name>"` in its `kv_connector_extra_config`: without it vLLM keys a store entry only by the last path component of the model name, the parallel layout and the block hash, so two endpoints whose models end in the same name could load KV the other computed.
The prefill, decode and store pods of one endpoint share the prefix and reuse each other's entries; no other endpoint in the Region reads them.

The store is enabled automatically for `store` and `both` modes. To tune a running endpoint's pool sizes (bytes):

```bash
gco inference configure-store my-llm --local-buffer-size 2147483648
gco inference configure-store my-llm --global-segment-size 8589934592
```

`configure-store` merges onto the endpoint's existing store settings and re-triggers reconciliation, so changing one field leaves the others intact.
Because the Mooncake connectors read `mooncake.json` once at start-up, the monitor stamps a digest of the rendered file on each role pod template and rolls the role pods whenever it changes; a `configure-store` call that turns the store on or off or changes a pool size therefore costs one rolling restart per region.

### Mooncake Cold Tier (Deprecated)

`--mooncake-cold-tier`, `configure-store --cold-tier`/`--no-cold-tier`, `configure-store --offload` and `gco inference populate-kv` are deprecated and will be removed in the next major release.
They still parse, print a warning on stderr and record their setting in the spec (`store.cold_tier_enabled`, `store.offload`), so scripts and stored specs keep working, but none of them changes what the pods do.
The Mooncake store in the default vLLM image (vLLM v0.35.0 with Mooncake 0.3.14) runs inside each role pod, and vLLM sets it up without offload and reads no S3 setting from `mooncake.json`; Mooncake also loads only objects it wrote itself, whose metadata its master holds, so an uploaded object is never a cache entry.
The monitor renders neither setting, and a Region whose endpoint still has `store.cold_tier_enabled: true` reports `store.cold_tier.enabled: false` with the reason (see [Endpoint States](#endpoint-states)).
`--cold-tier` still turns the store on, as `--enable-store` does.

`populate-kv`, and the MCP `populate_kv_cache` tool (registered only with `GCO_ENABLE_MODEL_UPLOAD=true`; it says the same in its result's `warnings`), still upload to `mooncake-kv/<endpoint>/` in the Region's general-purpose bucket, and nothing reads those objects.
No lifecycle rule expires them and the bucket is versioned, so they cost storage, also after the endpoint is deleted, until every version is deleted.
To delete everything under `mooncake-kv/` in one Region, versions and delete markers included (use `--prefix mooncake-kv/<endpoint>/` for one endpoint, and `/<project>/` instead of `/gco/` for another project name):

```bash
REGION=us-east-1
BUCKET=$(aws ssm get-parameter --region "$REGION" --name /gco/regional-shared-bucket/name \
  --query Parameter.Value --output text)
# One list call returns at most 1,000 versions and delete markers, the most one
# delete call takes, so repeat until none is left.
while :; do
  aws s3api list-object-versions --region "$REGION" --bucket "$BUCKET" --prefix mooncake-kv/ --no-paginate \
    --query '{Objects: [Versions, DeleteMarkers][].{Key: Key, VersionId: VersionId}, Quiet: `true`}' \
    --output json > mooncake-kv-page.json
  grep -q '"Key"' mooncake-kv-page.json || break
  aws s3api delete-objects --region "$REGION" --bucket "$BUCKET" --delete file://mooncake-kv-page.json
done
rm -f mooncake-kv-page.json
```

### How Workloads Access the KV Cache

Each role pod (prefill, decode, or the single store instance) reaches the KV cache without any application changes — the monitor wires it up declaratively:

- The monitor renders a per-endpoint `mooncake.json` into a ConfigMap and mounts it at `/etc/mooncake/mooncake.json`, pointing the connector at it through the `MOONCAKE_CONFIG_PATH` environment variable.
  That file carries the metadata-server address, the transport (`rdma`/`tcp`) and device, and — when the store is enabled — the `mooncake-master` address and the pool sizes (`global_segment_size`, `local_buffer_size`).
- vLLM is launched with a `--kv-transfer-config` selecting the right connector for the role: `MooncakeConnector` for `disaggregated` (RDMA transfer of freshly computed KV from prefill to decode), `MooncakeStoreConnector` for `store` (read/write of the shared, hash-keyed prefix cache, namespaced by the endpoint's `cache_prefix`), and a `MultiConnector` chaining both for `both`.
  The connectors read it once at start-up, so when the rendered value changes the monitor patches it into each role Deployment, together with a changed `mooncake.json` digest, and the role rolls once.
- Prefill and decode share freshly computed KV directly over RDMA/RoCE on the EFA fabric (intra-region only).
  The shared store additionally lets any instance reuse a previously cached prefix.
- The PD proxy does not consult the store itself: it sends every request to a prefill pod first and then streams the answer from a decode pod, and the connectors on those pods reuse whatever KV the store already holds.

No client-side wiring is needed to read the cache — workloads simply serve from the role pods, which the connectors back automatically.
Clients invoke the endpoint exactly as any other GCO endpoint (see [Invoking Endpoints](#invoking-endpoints)): requests reach a Region through Global Accelerator (see [Multi-Region Deployment](#multi-region-deployment)) and are routed to the PD proxy at `/inference/{name}/v1/...`.

### GPU Placement for EFA Role Pods

The default RDMA intent is translated to vLLM's explicit EFA point-to-point
protocol.
Those role pods require EFA-enabled GPU nodes, and not every EFA-capable instance is a good fit for serving.
When the transfer protocol is `rdma` (the default), the monitor pins each role pod to a dedicated EFA nodepool, `mooncake-efa-pool` (`46-nodepool-mooncake-efa.yaml`), by adding both an `efa=true` and a `mooncake-efa=true` node selector plus the EFA toleration and a `vpc.amazonaws.com/efa` device request.

That pool is curated to instance families with at least 80GB of GPU memory and FP8-capable Hopper, Blackwell or Rubin GPUs — `p5`/`p5e`/`p5en` (H100/H200), `p6-b200`/`p6-b300` (B200/B300) and `p7-rubin` (Rubin).
It deliberately excludes `p4d` (8× A100 40GB, Ampere): a model plus its KV cache that fits comfortably on an 80GB+ GPU can run out of memory on a 40GB A100, and FP8 KV-cache and quantized configurations do not run on Ampere at all.
The shared training EFA pool (`43-nodepool-efa.yaml`) keeps `p4d` for distributed training, where 40GB A100s are a legitimate, cheaper option; the `mooncake-efa=true` label is unique to the inference pool, so serving pods never land on `p4d`.

## Managing Endpoints

### List Endpoints

```bash
# List all endpoints
gco inference list

# Filter by state
gco inference list --state running

# Filter by region
gco inference list -r us-east-1
```

### Scale

```bash
# Scale a static endpoint to 4 replicas (applied across all target regions)
gco inference scale my-llm --replicas 4
```

`gco inference scale` rejects an autoscaled endpoint instead of reporting a successful no-op.
HPA or KEDA owns `Deployment.spec.replicas`; change its min/max bounds through endpoint configuration, or disable autoscaling and wait for the monitor to remove every old HPA/ScaledObject before using static scale.

### Autoscaling (HPA)

Inference endpoints support automatic scaling based on resource utilization.
When autoscaling is enabled, the inference_monitor creates a Kubernetes Horizontal Pod Autoscaler (HPA) alongside the Deployment.
GPU-based scaling is handled through KEDA instead (see below), since GPU utilization is not a native HPA resource metric.

```bash
# Deploy with autoscaling enabled
gco inference deploy my-llm \
  -i vllm/vllm-openai:v0.35.0 \
  --replicas 2 --gpu-count 1 \
  --min-replicas 1 --max-replicas 8 \
  --autoscale-metric cpu:70 --autoscale-metric memory:80

# Scale on GPU utilization (routed through KEDA + CloudWatch)
gco inference deploy my-llm \
  -i vllm/vllm-openai:v0.35.0 \
  --replicas 2 --gpu-count 1 \
  --min-replicas 1 --max-replicas 8 \
  --autoscale-metric gpu:60
```

**Supported metrics:**

| Metric | Description | Example | Backend |
|--------|-------------|---------|---------|
| `cpu` | CPU utilization percentage | `cpu:70` (scale at 70% CPU) | Native HPA |
| `memory` | Memory utilization percentage | `memory:80` (scale at 80% memory) | Native HPA |
| `gpu` | GPU utilization percentage | `gpu:60` (scale at 60% GPU) | KEDA + CloudWatch |
| `gpu_memory` | GPU memory utilization percentage | `gpu_memory:80` | KEDA + CloudWatch |

The `--autoscale-metric` flag is repeatable — you can combine multiple metrics.
The format is `type:target`, where `type` is `cpu`, `memory`, `gpu` or `gpu_memory` and `target` is the utilization percentage threshold as a whole number (`cpu:70`, not `cpu:70%`).
If no target is specified, it defaults to 70%.

The HPA respects `--min-replicas` (default: 1) and `--max-replicas` (default: 10) bounds.
They bound autoscaling only, so `gco inference deploy` refuses them without an `--autoscale-metric`; use `--replicas` for a fixed replica count.
The `--replicas` flag sets the initial replica count before the HPA takes over.
On every path—existing or recreated Deployment, CPU↔KEDA handoff, disable, stop, and start—the monitor removes and read-confirms obsolete owners before applying the next owner or a static count.
Autoscaled readiness is truthful against the minimum serving floor while status reports the live HPA-owned desired count; during disable handoff it continues reporting that observed target until static ownership actually takes control.

**GPU autoscaling.**
GPU utilization cannot be read by a native HPA (Kubernetes Resource metrics are limited to CPU and memory).
When any `--autoscale-metric gpu:...` (or `gpu_memory:...`) is requested, the endpoint is materialized as a KEDA `ScaledObject` with an `aws-cloudwatch` trigger that reads the `ContainerInsights` per-pod GPU metric (`pod_gpu_utilization` / `pod_gpu_memory_utilization`) for the Deployment.
CPU/memory targets supplied alongside a GPU metric ride on the same `ScaledObject` as native KEDA triggers.
KEDA is a mandatory cluster component, and the KEDA operator's IAM role is granted read-only CloudWatch access (`GetMetricData`, `GetMetricStatistics`, `ListMetrics`) for this purpose.

### Update Image (Rolling Update)

```bash
# Triggers a rolling update in all target regions
gco inference update-image my-llm -i vllm/vllm-openai:v0.35.0
```

### Stop and Start

```bash
# Stop (removes any HPA/KEDA owner, then scales the endpoint and its canary to zero)
gco inference stop my-llm -y

# Start (restores static/HPA ownership from the saved configuration)
gco inference start my-llm
```

Spec changes made while an endpoint is stopped (`update-image`, `set-topology`, `configure-store`, `canary`, `promote`, `rollback`) are stored without starting it; `start` then brings it up on the changed spec.
Starting a stopped endpoint preserves its lifecycle identity.
Deletion is terminal for that lifecycle: wait for the record to be purged, then deploy the same name again to create a fresh lifecycle.
A deleted record cannot be restarted in place.

### Add or Remove a Region

```bash
# Serve an existing endpoint from a Region added to the deployment after it was deployed
gco inference add-region my-llm us-west-2

# Stop serving it from one Region; the other Regions keep serving
gco inference remove-region my-llm us-west-2 -y
```

See [Adding or Removing a Region on an Endpoint](#adding-or-removing-a-region-on-an-endpoint).

### Delete

```bash
# Mark for deletion — inference_monitor cleans up K8s resources in each region
gco inference delete my-llm -y
```

The first delete request creates an immutable deletion generation and snapshots the endpoint lifecycle's append-only historical cleanup-region set; repeated requests are idempotent for that generation.
Adding or removing a Region also rotates that Region's membership generation, so a terminal acknowledgement from an earlier remove→re-add cycle can never suppress current cleanup.
Every authoritative region writes fresh generation-scoped `deleting` and then `deleted` acknowledgements only after two complete absence observations.
Terminal proof includes Deployments, ReplicaSets, Pods, Services, Endpoints, EndpointSlices, native and `keda-hpa-*` HPAs, KEDA ScaledObjects, ConfigMaps, the lifecycle-owned generated Secret, and the `inference-<name>` and `inference-<name>-proxy` Ingresses that releases up to v4.1.0 created for an endpoint (no release created a per-endpoint HTTPRoute).
For an endpoint deployed with `--model-source`, it also includes the Job `<name>-rmcache` that removes the synced weights ([How Model Sync Works](#how-model-sync-works)).
The monitor creates that Job once every object above is absent, records how it ended in the Region's status (`model_cache_cleanup`: `succeeded` or `failed`), then deletes it, and the Region acknowledges only after the Job and its pods are gone.
The Job tries the removal up to three times within 10 minutes.
A Job that fails, that has not finished 15 minutes after it was created, or that the cluster refuses to create does not hold the deletion up: the monitor logs a warning naming the directories left on the volume, and the deletion carries on.
DynamoDB purge requires the full current-generation quorum and is conditioned on lifecycle, generation, and the verified snapshot, so late writers cannot recreate a purged record.

If deletion remains in `deleting`, do not remove the DynamoDB record or retry with a new endpoint of the same name.
Inspect the named endpoint resources plus ReplicaSets, Pods, Endpoints, EndpointSlices, and the `<name>-rmcache` Job and its pods in `gco-inference`; a retained child or Kubernetes finalizer intentionally blocks purge.
Remove a finalizer only after verifying the object's owner references and endpoint lifecycle, then let the monitor obtain two fresh absent observations.
A conventional `{name}-admin` Secret with missing or mismatched lifecycle provenance is an ownership collision: repair its provenance only from authoritative records or rename/preserve it as an external Secret; never force-delete it by name alone.

### Canary Deployments (A/B Testing)

Canary deployments let you test a new model version with a percentage of traffic before fully rolling it out.
The primary deployment continues serving most traffic while the canary receives a configurable slice.

```bash
# Start a canary: 10% traffic to the candidate image; 90% stays on the current primary
gco inference canary my-llm -i vllm/vllm-openai:v0.35.0 --weight 10

# Increase canary traffic to 25%
gco inference canary my-llm -i vllm/vllm-openai:v0.35.0 --weight 25

# Happy with the canary? Promote it to primary (100% traffic)
gco inference promote my-llm -y

# Something wrong? Roll back (removes canary, 100% to primary)
gco inference rollback my-llm -y
```

How it works:

- `canary` stores the canary config (image, weight, replicas) in the endpoint spec in DynamoDB
- The inference_monitor creates a second deployment (`{name}-canary`) and service in each target region
- The authenticated inference proxy samples the configured weight
  only after the local canary status reports the expected image and every
  desired canary replica Ready; otherwise all requests stay on the primary
  Service.
- `promote` swaps the primary image to the canary image and removes the canary
- `rollback` removes the canary deployment and restores 100% traffic to the primary

### Spot Instances for Inference

Use spot instances to reduce inference serving costs. Spot GPU instances can be significantly cheaper than on-demand but can be interrupted with 2 minutes notice.

```bash
# Unpinned (the default): Spot when available, On-Demand otherwise
gco inference deploy my-llm -i vllm/vllm-openai:v0.35.0 --gpu-count 1

# Pin to spot (no fallback)
gco inference deploy my-llm -i vllm/vllm-openai:v0.35.0 --gpu-count 1 --capacity-type spot

# Pin to on-demand (guaranteed availability)
gco inference deploy my-llm -i vllm/vllm-openai:v0.35.0 --gpu-count 1 --capacity-type on-demand

# Pin to the Region's SageMaker HyperPod nodes (cdk.json hyperpod)
gco inference deploy my-llm -i vllm/vllm-openai:v0.35.0 --gpu-count 1 --capacity-type hyperpod
```

`--capacity-type` is a hard pin: the inference monitor turns `spot` / `on-demand` into a `karpenter.sh/capacity-type` node selector on the endpoint's Deployment, and `hyperpod` into a `gco.aws/capacity-provider=hyperpod` selector plus the toleration for the taint every [SageMaker HyperPod](HYPERPOD.md) node carries; the pods schedule only on nodes of that type.

- **Unset (the default):** no selector is added.
  The GPU NodePools allow both capacity types, so when Karpenter launches a node for the pod it tries Spot first and falls back to On-Demand (the [NodePool capacity type ordering](https://karpenter.sh/docs/concepts/nodepools/)).
  That ordering only applies to new nodes: a pod can land on any existing node with room, whatever its capacity type, and because the GPU pools consolidate `WhenEmpty`, a pod that landed on On-Demand is not moved to Spot later.
- **`spot`:** Spot only, no fallback. Pods stay Pending while Spot is unavailable.
- **`on-demand`:** On-Demand only. Recommended for production and for single-replica endpoints, which cannot tolerate a Spot interruption.
- **`hyperpod`:** the Region's SageMaker HyperPod instance groups only (`cdk.json` `hyperpod`), with HyperPod's health monitoring and node recovery behind the endpoint.
  Pods stay Pending until a HyperPod node has room; the default GPU node selector is dropped because HyperPod nodes carry none of the EKS GPU labels.

When to pin to spot:

- Development and testing environments
- Non-critical inference endpoints with multiple replicas (if one gets interrupted, others continue serving)
- Cost-sensitive workloads where occasional brief interruptions are acceptable, and where waiting for Spot capacity is acceptable too

When to pin to on-demand:

- Production inference endpoints requiring high availability
- Single-replica deployments where interruption means downtime

### Deploy on AWS Trainium or Inferentia

Use `--accelerator neuron` to deploy inference on AWS [Trainium](https://aws.amazon.com/ai/machine-learning/trainium/) or [Inferentia](https://aws.amazon.com/ai/machine-learning/inferentia/) instances instead of NVIDIA GPUs.
This uses `aws.amazon.com/neuron` resources and schedules on the Neuron nodepool.

```bash
# Deploy on Trainium or Inferentia
gco inference deploy my-model \
  -i public.ecr.aws/neuron/your-neuron-image:latest \
  --gpu-count 1 --accelerator neuron
```

To target a specific instance family (e.g., Inferentia only), add `--node-selector`:

```bash
gco inference deploy my-model \
  -i public.ecr.aws/neuron/your-neuron-image:latest \
  --gpu-count 1 --accelerator neuron \
  --node-selector eks.amazonaws.com/instance-family=inf2
```

Container images must include the Neuron runtime. Use images from `public.ecr.aws/neuron/` or build your own with the Neuron SDK.

## Invoking Endpoints

Once an endpoint is running, you can send prompts and chat conversations directly from the CLI or via MCP tools.
Without `-r`, a request for an endpoint that runs in only some Regions goes to one of those Regions ([Requests That Name No Region](#requests-that-name-no-region)).

### Single-Turn Completions

```bash
# Simple prompt (auto-detects framework from container image)
gco inference invoke my-llm -p "What is GPU orchestration?"

# With max tokens
gco inference invoke my-llm -p "Explain Kubernetes" --max-tokens 200

# Explicit API path
gco inference invoke my-llm -p "Hello" --path /v1/completions

# Raw JSON body for full control
gco inference invoke my-llm -d '{"model": "Qwen/Qwen2.5-1.5B-Instruct", "prompt": "Hello", "max_tokens": 50}'

# Stream chunks to stdout as the model emits them
gco inference invoke my-llm -p "Explain Kubernetes" --stream

# Raw OpenAI-compatible JSON opts in automatically when no flag overrides it
gco inference invoke my-llm -d '{"prompt": "Hello", "stream": true}'
```

The CLI resolves the serving framework from the persisted `--framework` (falling back to the container image for older records) and builds the appropriate request body:

- **vLLM** → `/v1/completions` (OpenAI-compatible; `--stream` sets `"stream": true`)
- **SGLang** → `/generate` (native API: `{"text": ..., "sampling_params": {"max_new_tokens": ...}}`; `--stream` sets `"stream": true` on the same path)
- **Triton** → no default: pass `--path /v2/models/<model>/infer` and `--data` with a KServe v2 inference request (see [Triton Example](#triton-example)); a prompt is refused

`--no-stream` explicitly forces buffered output, including when raw JSON contains
`"stream": true`. Response streaming can continue for up to the 15-minute
Lambda/API Gateway integration limit while data is flowing. The edge/global
path has a 30-second idle timeout and direct regional APIs have a 5-minute idle
timeout. API Gateway does not stream request bodies.

The API Gateway WAF rate-limits each source IP to `waf.per_ip_rate_limit`
requests per 5-minute window (`cdk.json`, default 100). A client that exceeds it
receives `HTTP 403` with the body `{"message":"Forbidden"}` for the rest of the
window, from API Gateway rather than from the endpoint, so nothing appears in the inference-proxy or
model-server logs. Raise the limit before running load tests or tight
`gco inference invoke` loops from one machine.

### Chat Conversations

For multi-turn conversations with chat models, use the `/v1/chat/completions` path:

```bash
# Chat-style request via raw JSON
gco inference invoke my-llm \
  -d '{"messages": [{"role": "user", "content": "What is Kubernetes?"}], "max_tokens": 256}' \
  --path /v1/chat/completions
```

The MCP server exposes a dedicated `chat_inference` tool that accepts a messages array directly, making it easy for AI agents to have multi-turn conversations with your endpoints.

### Health Checks

Verify an endpoint is ready before sending requests:

```bash
# Check health (global endpoint, or a Region that runs the endpoint)
gco inference health my-llm

# Check a specific region (requires authorized direct regional API access)
gco --regional-api inference health my-llm -r us-east-1
```

Returns HTTP status and round-trip latency in milliseconds.
Without `-r`, `health` checks the Region `invoke` would send the request to ([Requests That Name No Region](#requests-that-name-no-region)).

### Model Introspection

Query which models are loaded on an endpoint:

```bash
gco inference models my-llm
```

vLLM and other OpenAI-compatible servers return their `/v1/models` response
(model IDs, context lengths and metadata), SGLang reports its launcher's model
identity, and Triton returns `/v2/models/stats` for every loaded model.

### MCP Tools for AI Agents

The MCP server exposes four inference interaction tools so AI agents can use your endpoints programmatically:

| Tool | Description |
|------|-------------|
| `invoke_inference` | Single-turn text completion with auto framework detection |
| `chat_inference` | Multi-turn chat with OpenAI-compatible messages format |
| `inference_health` | Health check with latency reporting |
| `list_endpoint_models` | Discover loaded models (`/v1/models`; SGLang's model identity; Triton's `/v2/models/stats`) |

Both `invoke_inference` and `chat_inference` currently return buffered
strings because the MCP runner does not expose an incremental output channel.
The underlying API route does support end-to-end response streaming; use
`gco inference invoke --stream` when incremental output is required.

## Valkey K/V Cache

Each regional stack can include a [Valkey](https://valkey.io/) Serverless cache for microsecond-latency key-value storage. Common inference use cases:

- Prompt caching (avoid re-computing identical prompts)
- Session state for multi-turn conversations
- Feature stores for real-time model inputs
- Rate limiting and request deduplication

Enable in `cdk.json`:

```json
"valkey": {
  "enabled": true,
  "max_data_storage_gb": 5,
  "max_ecpu_per_second": 5000
}
```

The endpoint is discoverable via SSM parameter `/{project}/valkey-endpoint-{region}`, and jobs in `gco-jobs` read it from the `gco-valkey` ConfigMap.
Model pods in `gco-inference` cannot reach the cache (their egress is DNS, HTTPS and the Pod Identity Agent), so the cache sits with the client or a job in front of the endpoint, as in the RAG flow below.
See [Customization Guide](CUSTOMIZATION.md#configure-valkey-cache) for full configuration options and `examples/valkey-cache-job.yaml` for a working example.

## RAG Patterns

GCO's inference endpoints pair well with Retrieval-Augmented Generation (RAG) workflows. Here's how the components fit together:

### Semantic Caching with Valkey

Use the Valkey cache to avoid redundant inference calls for semantically similar prompts.

```python
import hashlib
import json
import boto3
import valkey

# Connect to Valkey and Bedrock
cache = valkey.Valkey(host="VALKEY_ENDPOINT", port=6379, ssl=True)
bedrock = boto3.client("bedrock-runtime")


def get_embedding(text):
    """Get embedding from Amazon Bedrock."""
    response = bedrock.invoke_model(
        modelId="amazon.titan-embed-text-v2:0",
        body=json.dumps({"inputText": text}),
    )
    return json.loads(response["body"].read())["embedding"]


def cached_inference(prompt, inference_fn):
    """Check cache before calling inference."""
    cache_key = f"prompt:{hashlib.sha256(prompt.encode()).hexdigest()}"
    cached = cache.get(cache_key)
    if cached:
        return json.loads(cached)

    result = inference_fn(prompt)
    cache.setex(cache_key, 3600, json.dumps(result))  # cache 1 hour
    return result
```

### Vector Store Options

For the retrieval component of RAG, GCO doesn't include a built-in vector database — this is intentional to avoid being opinionated about a rapidly evolving space. Recommended options:

| Option | Best For | Managed |
|--------|----------|---------|
| Amazon OpenSearch Serverless | Production RAG with full-text + vector search | Yes |
| Amazon Bedrock Knowledge Bases | Fully managed RAG with zero infrastructure | Yes |
| [pgvector](https://github.com/pgvector/pgvector) on Amazon RDS | Teams already using PostgreSQL | Yes |
| ElastiCache Valkey 8.2 (node-based) | Microsecond-latency vector search at scale | Yes |
| ChromaDB / Qdrant on EKS | Self-hosted, full control | No |

A typical RAG flow with GCO:

```text
User query
    → Valkey cache check (semantic cache hit?)
    → If miss: embed query (Bedrock Titan)
    → Vector search (OpenSearch / Bedrock KB / pgvector)
    → Augment prompt with retrieved context
    → Inference endpoint (gco inference invoke)
    → Cache result in Valkey
    → Return to user
```

See `examples/valkey-cache-job.yaml` for a working Valkey caching example.

## Multi-Region Deployment

By default, `gco inference deploy` targets all deployed Regions.
This keeps endpoint availability consistent everywhere.
In the commercial `aws` partition, a global request reaches Global Accelerator from the inference-streaming Lambda in the `deployment_regions.api_gateway` Region.
Global Accelerator sends it to the healthy registered Region nearest that Lambda, or to another one where [traffic dials](CUSTOMIZATION.md#traffic-dial-controller) move part of the traffic, and it does not know which Regions run the endpoint ([Global Routing](CONCEPTS.md#global-routing)).
A Region where the endpoint is absent answers `404` with a detail that names that Region and the Regions that run the endpoint, for example `Inference endpoint 'my-llm' is not deployed in eu-west-1; it runs in us-east-1, us-west-2`.
In other partitions, callers choose an IAM-authenticated regional API directly and must choose a Region where the endpoint is deployed.
`gco inference invoke` and `gco inference health` without `-r` choose such a Region themselves ([Requests That Name No Region](#requests-that-name-no-region)).

```bash
# Deploy to all Regions (recommended — ensures consistent availability)
gco inference deploy my-llm \
  -i vllm/vllm-openai:v0.35.0

# Deploy to specific regions (use with caution — see note below)
gco inference deploy my-llm \
  -i vllm/vllm-openai:v0.35.0 \
  -r us-east-1 -r eu-west-1
```

> **Routing caveat:** In `aws`, Global Accelerator may route a global request to a Region where a subset deployment does not exist; `deploy -r`, `add-region` and `remove-region` warn about this.
> `gco inference invoke` and `health` send their requests to a Region that runs the endpoint instead ([Requests That Name No Region](#requests-that-name-no-region)).
> Outside `aws`, other callers must select a deployed regional endpoint.
> For production inference, deploy to every configured Region or ensure clients use only Regions where the endpoint exists.
> A subset that includes the Region nearest the `api_gateway` Region answers global requests while that Region is healthy, and `gco inference invoke my-llm -r us-east-1` calls one Region's API directly.

### Requests That Name No Region

`gco inference invoke` and `gco inference health` without `-r` check where the request would go before they send it.
When it could reach a Region that does not run the endpoint, they send it to the regional API of a Region that does, the path `-r` takes:

| Without a choice, the request goes to | The CLI sends it to |
|---------------------------------------|---------------------|
| The global API in `aws`, for an endpoint in every deployed Region | The global API, as before |
| The global API in `aws`, for an endpoint in only some deployed Regions | One of the endpoint's Regions |
| The global API in another partition, which has no inference route | One of the endpoint's Regions |
| The default Region in [regional API mode](CLI.md#regional-api-mode), which runs the endpoint | The default Region, as before |
| The default Region in regional API mode, which does not run the endpoint | One of the endpoint's Regions |

The Region is the first of the endpoint's `target_regions`, in the order the endpoint lists them, whose status is `running` with ready replicas, or the first of them when none is (`gco -o json inference status my-llm` shows both).
A line on stderr names the Region and the reason:

```text
ℹ my-llm runs in 2 of 3 Regions; sending the request to us-east-1 (pass --global-api to use the global endpoint)
```

stdout is unchanged, so `-o json` and piped output stay the same.
In `aws`, the deployed Regions are the Regions of `cdk.json`'s `deployment_regions.regional` that have a regional stack, so a CLI run outside a checkout keeps the global endpoint rather than scan every AWS Region before each request.
The request then needs `execute-api:Invoke` on that Region's regional API bridge, as `-r` does ([Regional API Mode](CLI.md#regional-api-mode)).
`gco --global-api inference invoke ...` keeps the global endpoint, and so does a choice the CLI cannot make, when it cannot list the deployed Regions or find the chosen Region's regional API bridge.
The choice follows the status each Region records, not Global Accelerator's health checks, so a Region that stops serving without its monitor reporting it keeps receiving these requests; pass `-r` to choose another one.
The MCP inference tools run these commands and choose the same way.

Other HTTP clients choose the Region themselves.
Send the request to the `RegionalApiEndpoint` output of the `<project>-regional-api-<region>` stack of a Region that runs the endpoint (`gco stacks outputs gco-regional-api-us-east-1 -r us-east-1` prints it), or deploy the endpoint to every Region.

### Adding or Removing a Region on an Endpoint

An endpoint keeps the Region list it was deployed with.
`gco inference deploy` without `-r` targets the Regions deployed at that moment, so a Region you add to the deployment later ([Adding Regions](CUSTOMIZATION.md#adding-regions)) does not run the endpoints you already have.
Add the Region to an endpoint, or take one away, without redeploying it:

```bash
gco inference add-region my-llm us-west-2        # the us-west-2 monitor creates the endpoint from its stored spec
gco inference status my-llm                      # one row per Region once us-west-2 syncs
gco inference remove-region my-llm us-west-2 -y  # the us-west-2 monitor deletes it there; other Regions keep serving
```

`add-region` requires a deployed GCO regional stack in the Region.
Both commands warn when the endpoint still leaves out a deployed Region, for the routing reason above.
`remove-region` refuses to remove an endpoint's last Region; use `stop` or `delete` for that.
`remove-region` keeps the Region in the endpoint's cleanup history: deleting an endpoint waits until every Region it ever ran in confirms its resources are gone, so delete the endpoints that ran in a Region before you retire that Region ([Removing a Region](CUSTOMIZATION.md#removing-a-region)).

For an ECR image, `deploy` records an in-Region replica URI for each Region it deploys to.
`add-region` does not record one, so the added Region pulls the image URI the endpoint was deployed with, from the Region that URI names.

### Authenticated Global Routing

Use the API Gateway stack's `ApiEndpoint` output as the endpoint base URL:

```text
<ApiEndpoint>/inference/<endpoint-name>/
```

In the commercial `aws` partition, API Gateway is the public workload entry
point and requires AWS IAM ([SigV4](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv.html)) authentication. After authentication, the
global proxy sends a request-bound HMAC envelope through Global Accelerator,
which selects a healthy regional internal ALB. Global Accelerator and the ALB
are routing layers behind the API; their addresses are not supported client
entry points. Outside `aws`, the global API exposes aggregate routes only;
inference clients use the selected Region's IAM-authenticated
`RegionalApiEndpoint` instead.

### Per-Region Status

Each region independently reconciles and reports its status:

```bash
gco inference status my-llm
```

```text
  Endpoint: my-llm
  ------------------------------------------------------------
  State:     running
  Image:     vllm/vllm-openai:v0.35.0
  Replicas:  2
  GPUs:      1
  Port:      8000
  Path:      /inference/my-llm
  Namespace: gco-inference
  Created:   2025-01-15T10:30:00+00:00

  Region Status:
  REGION             STATE        READY DESIRED LAST SYNC
  -----------------------------------------------------------------
  us-east-1          running          2       2 2025-01-15T10:35:00
  eu-west-1          running          2       2 2025-01-15T10:35:12
```

## Monitoring Endpoint Status

### CLI Status Check

```bash
# Detailed status with per-region breakdown
gco inference status my-llm

# Quick list of all endpoints
gco inference list
```

### kubectl Inspection

```bash
# Check pods
kubectl get pods -n gco-inference --context arn:aws:eks:us-east-1:ACCOUNT:cluster/gco-us-east-1

# Check deployment rollout
kubectl rollout status deployment/my-llm -n gco-inference

# View logs (the model server container is named inference)
kubectl logs -n gco-inference deployment/my-llm -c inference

# TLS sidecar logs (certificate loading and rotation)
kubectl logs -n gco-inference deployment/my-llm -c endpoint-tls-proxy
```

### Endpoint States

| State | Description |
|-------|-------------|
| `deploying` | Endpoint registered, waiting for inference_monitor to create resources |
| `running` | All target regions have healthy replicas |
| `stopped` | Scaled to zero, configuration preserved |
| `deleted` | Marked for deletion, inference_monitor cleaning up resources |

The endpoint-wide state is a summary: `deploying` lasts until every target region reports `running`, and every spec change on a live endpoint through `update-image`, `set-topology`, `configure-store`,
`canary`, `promote` or `rollback` re-enters it until the monitor has observed all regions running again (`scale` changes only the replica count and leaves the state alone; a stopped endpoint stays stopped).
During a rolling update a region keeps serving from pods of the previous template and stays `running`, with `rollout_complete: false` in its status until pods of the current template meet the readiness floor (the configured replicas, or the autoscaling minimum) in every Deployment:
a classic endpoint's, or each Mooncake role's and the PD proxy's; the endpoint leaves `deploying` only once no region reports that flag.
A canary counts only pods of its current template, so traffic is sampled onto a new canary image only once that image is Ready.
Classic and Mooncake (disaggregated/store) endpoints promote the same way.
Readiness for traffic is decided per region: the inference proxy forwards requests in a region as soon as that region's own status is `running`, even while the endpoint-wide state is still `deploying`, and answers `HTTP 503: Inference endpoint is not ready in this region` while the local region is `creating`/`updating` or the endpoint is `stopped`/`deleted`.

`gco -o json inference status <name>` exposes the per-region detail the table hides.
Mooncake endpoints add a `roles` map (prefill/decode ready and desired counts); split endpoints (`disaggregated`, `both`) also add a `proxy` entry with the same counts for the prefill-decode proxy, and report `running` only once the proxy has its configured replicas Ready, because requests reach the roles only through it.
When the store is enabled, a `store` sub-status carries the master's readiness and address.
When the spec still asks for the deprecated cold tier (`store.cold_tier_enabled: true`), `store.cold_tier` reports `enabled: false`, `s3_uri: null` and an `error` saying the tier has no effect ([Mooncake Cold Tier (Deprecated)](#mooncake-cold-tier-deprecated)).

## Example Workflows

### End-to-End: Deploy a vLLM Endpoint

```bash
# 1. Check GPU capacity
gco capacity check -i g5.xlarge -r us-east-1

# 2. Upload model weights (optional — vLLM can download from HuggingFace)
gco models upload ./llama3-weights/ --name llama3-8b

# 3. Deploy the endpoint
gco inference deploy vllm-llama3 \
  -i vllm/vllm-openai:v0.35.0 \
  --gpu-count 1 \
  --model-source $(gco models uri llama3-8b) \
  -e MODEL=/models/vllm-llama3 \
  -r us-east-1

# 4. Monitor deployment
gco inference status vllm-llama3

# 5. Test the endpoint through the authenticated API path
gco inference invoke vllm-llama3 \
  -p "Hello" --max-tokens 50

# 6. Scale up for production
gco inference scale vllm-llama3 --replicas 3

# 7. Update to a new version
gco inference update-image vllm-llama3 -i vllm/vllm-openai:v0.35.0

# 8. Clean up
gco inference delete vllm-llama3 -y
```

### Quick Single-Region Test with Example Manifests

For development or quick testing, you can apply example manifests directly:

```bash
# Apply a vLLM example manifest directly
gco jobs submit-direct examples/inference-vllm.yaml -r us-east-1

# Other available examples:
# examples/inference-sglang.yaml
# examples/inference-triton.yaml
# examples/model-download-job.yaml
```

Note: Direct manifest submission creates resources in a single region only. For multi-region production deployments, use `gco inference deploy`.

---

**Related documentation:**

- [CLI Reference](CLI.md) — Full command reference for `inference` and `models` commands
- [Architecture Details](ARCHITECTURE.md) — Infrastructure deep dive
- [Quick Start Guide](../QUICKSTART.md) — Get running in under 60 minutes
