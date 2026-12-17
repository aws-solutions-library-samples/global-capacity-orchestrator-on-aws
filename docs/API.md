# GCO API Reference

GCO's HTTP surface is served by four in-cluster services behind one or two API
Gateways. This document covers all of it:

- the **control-plane API** — manifests, jobs, the global job queue, templates,
  webhooks, and cost reporting, served by the manifest processor;
- the **global aggregation API** — cross-region fan-out served by a Lambda at
  the global API Gateway, not by a cluster service;
- the **inference API** — authenticated proxying to deployed model endpoints,
  served by the inference proxy;
- the **health, readiness, and observability** endpoints, served by the health
  monitor and by each service's own probe routes.

Surfaces that are deliberately unreachable from outside the VPC are documented
under [Cluster-Internal Surfaces](#cluster-internal-surfaces) rather than
omitted, so operators know they exist and why a request from outside cannot
reach them.

Start with [API Surface at a Glance](#api-surface-at-a-glance): it maps every
path prefix to the service that answers it, whether the global or regional API
Gateway exposes it, and which authentication applies.

The `gco` CLI, and the MCP server through it, submit work as SigV4-signed
requests to this API, and tools of your own can do the same. Manifold Bio's
Regatta scheduler submits its protein design runs through this API in
production (see the
[case study](https://startups.aws.com/learn/manifold-bio-accelerates-protein-design-with-mber-2-using-global-capacity-orchestrator-on-aws)).

> **Generated inventory.** The endpoint tables in this document are checked
> against the running applications by
> [`tests/test_api_docs_coverage.py`](../tests/test_api_docs_coverage.py), which
> fails if a route is added, removed, or renamed without updating this file.
> Machine-readable OpenAPI documents live in [`docs/openapi/`](openapi/) for
> every surface — the four services (exported by the applications), the two
> API Gateways (read out of the synthesized CDK stacks) and the in-cluster
> Gateway (composed from its HTTPRoute) — and the same documents are rendered
> into **spec sheets** — every operation's parameters, request body, responses
> and schemas, plus each gateway route's backend and hops — under
> [`diagrams/api_specs/`](../diagrams/api_specs/README.md):
> [api-gateway-global](../diagrams/api_specs/api-gateway-global.md),
> [api-gateway-regional](../diagrams/api_specs/api-gateway-regional.md),
> [cluster-gateway](../diagrams/api_specs/cluster-gateway.md),
> [manifest-processor](../diagrams/api_specs/manifest-processor.md),
> [inference-proxy](../diagrams/api_specs/inference-proxy.md),
> [health-monitor](../diagrams/api_specs/health-monitor.md),
> [cost-monitor](../diagrams/api_specs/cost-monitor.md). A Swagger UI console
> for each document is published on the project site at
> [`/swagger/`](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/swagger/).

## Table of Contents

- [How the Surfaces Fit Together](#how-the-surfaces-fit-together)
- [API Surface at a Glance](#api-surface-at-a-glance)
- [Base URLs](#base-urls)
- [Authentication](#authentication)
- [Transport Security](#transport-security)
- [CLI Quick Reference](#cli-quick-reference)
- [API Endpoints](#api-endpoints)
  - [Health & Status](#health--status)
  - [Global Aggregation (Cross-Region)](#global-aggregation-cross-region)
  - [Manifest Operations](#manifest-operations)
  - [Job Operations](#job-operations)
  - [Job Queue (Global)](#job-queue-global)
  - [Job Templates](#job-templates)
  - [Webhooks](#webhooks)
  - [Cost Reporting (Per Region)](#cost-reporting-per-region)
  - [Slurm (Per Region)](#slurm-per-region)
  - [Inference](#inference)
- [Detailed Endpoint Documentation](#detailed-endpoint-documentation)
  - [Global Jobs List](#global-jobs-list)
  - [Global Health Status](#global-health-status)
  - [Global Bulk Delete](#global-bulk-delete)
  - [List Jobs](#list-jobs)
  - [Get Job Logs](#get-job-logs)
  - [Get Job Events](#get-job-events)
  - [Get Job Pods](#get-job-pods)
  - [Get Job Metrics](#get-job-metrics)
  - [Bulk Delete Jobs](#bulk-delete-jobs)
  - [Retry Job](#retry-job)
- [Job Queue (DynamoDB-backed)](#job-queue-dynamodb-backed)
  - [Submit to Queue](#submit-to-queue)
  - [List Queued Jobs](#list-queued-jobs)
  - [Get Queued Job](#get-queued-job)
  - [Cancel Queued Job](#cancel-queued-job)
  - [Queue Statistics](#queue-statistics)
  - [Queue Record Retention](#queue-record-retention)
- [Slurm](#slurm)
  - [Slurm Backends](#slurm-backends)
  - [Slurm Status](#slurm-status)
  - [Submit a Batch Job](#submit-a-batch-job)
  - [Queue, Job and Cancel](#queue-job-and-cancel)
  - [Accounting History](#accounting-history)
- [Job Templates](#job-templates-1)
  - [Create Template](#create-template)
  - [Create Job from Template](#create-job-from-template)
- [Webhooks](#webhooks-1)
  - [Register Webhook](#register-webhook)
- [Inference API](#inference-api)
  - [Invoking an Endpoint](#invoking-an-endpoint)
  - [Allowed Upstream Paths](#allowed-upstream-paths)
  - [Streaming, Timeouts, and Failure Codes](#streaming-timeouts-and-failure-codes)
  - [Canary and Disaggregated Routing](#canary-and-disaggregated-routing)
- [Health, Readiness, and Observability](#health-readiness-and-observability)
- [Cluster-Internal Surfaces](#cluster-internal-surfaces)
- [Error Responses](#error-responses)
- [Examples](#examples)

---

## How the Surfaces Fit Together

![How the API Gateways, the cluster Gateway and the services interact](../diagrams/api_specs/api-topology.svg)

A client signs a request with AWS SigV4 to one of the two API Gateways. A
Lambda proxy adds the request-bound HMAC envelope and forwards it — over Global
Accelerator from the global API, inside the VPC from the regional bridge — to
the region's internal ALB: the Kubernetes Gateway `gco-system/gco-gateway`,
whose HTTPRoute picks the Service by longest path prefix. `/api/v1/global/*` is
answered by the cross-region aggregator, which fans out to every regional API
Gateway with SigV4 instead. Dashed arrows are indirect or dynamic paths; `†`
marks routes that exist only under a deployment condition (Global Accelerator
in the commercial `aws` partition, the analytics environment).

The diagram is generated from the OpenAPI documents by
`python diagrams/generate.py --api-only` and verified by `--check`, so it
cannot drift from the stacks and manifests it describes. Every box has a spec
sheet, a machine-readable document and a Swagger console:

| Surface | Spec sheet | OpenAPI document | Swagger UI |
|---------|------------|------------------|------------|
| Global API Gateway (`<project>-global-api`, stack `<project>-api-gateway`) | [api-gateway-global](../diagrams/api_specs/api-gateway-global.md) | [`api-gateway-global.json`](openapi/api-gateway-global.json) | [console](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/swagger/api-gateway-global/) |
| Regional API Gateway (`<project>-regional-api-<region>`) | [api-gateway-regional](../diagrams/api_specs/api-gateway-regional.md) | [`api-gateway-regional.json`](openapi/api-gateway-regional.json) | [console](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/swagger/api-gateway-regional/) |
| Cluster Gateway — the internal ALB, Kubernetes Gateway `gco-system/gco-gateway` and HTTPRoute `gco-routes` | [cluster-gateway](../diagrams/api_specs/cluster-gateway.md) | [`cluster-gateway.json`](openapi/cluster-gateway.json) | [console](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/swagger/cluster-gateway/) |
| `manifest-processor` — the control plane | [manifest-processor](../diagrams/api_specs/manifest-processor.md) | [`manifest-processor.json`](openapi/manifest-processor.json) | [console](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/swagger/manifest-processor/) |
| `health-monitor` — cluster health, metrics and status | [health-monitor](../diagrams/api_specs/health-monitor.md) | [`health-monitor.json`](openapi/health-monitor.json) | [console](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/swagger/health-monitor/) |
| `inference-proxy` — streaming access to model endpoints | [inference-proxy](../diagrams/api_specs/inference-proxy.md) | [`inference-proxy.json`](openapi/inference-proxy.json) | [console](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/swagger/inference-proxy/) |
| `cost-monitor` — behind the manifest processor, not on the ALB | [cost-monitor](../diagrams/api_specs/cost-monitor.md) | [`cost-monitor.json`](openapi/cost-monitor.json) | [console](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/swagger/cost-monitor/) |

## API Surface at a Glance

Two things determine whether a request succeeds: whether an API Gateway exposes
the path at all, and which in-cluster service the ALB routes it to.

**What each API Gateway exposes.** The gateways forward only these prefixes;
anything else returns a gateway-level error regardless of what the cluster
services implement.

| Path prefix | Global API Gateway | Regional API Gateway | Handled by |
|-------------|--------------------|----------------------|------------|
| `/api/v1/global/*` | Yes (IAM) | No | Cross-region aggregator Lambda |
| `/api/v1/*` | Yes (IAM) | Yes (IAM) | Forwarded to the regional ALB |
| `/inference/*` | Yes (IAM, response streaming) | Yes (IAM, response streaming) | Forwarded to the regional ALB |
| `/studio/login`, `/studio/callback` | Only when the analytics stack is enabled (Cognito) | No | Presigned SageMaker Studio Lambda |

In the commercial `aws` partition the global API Gateway is the workload entry
point and reaches regions over Global Accelerator. In every other partition the
global API is aggregate-only and workload traffic uses each region's IAM
authenticated bridge. See [Base URLs](#base-urls).

**What the ALB routes to which service.** Inside a region, the shared Gateway
API `HTTPRoute` (`gco-system/gco-routes`) matches on path prefix, longest prefix
first:

| Path prefix | Service | Notes |
|-------------|---------|-------|
| `/api/v1/health` | `health-monitor` | Cluster health; used for Global Accelerator health checks |
| `/api/v1/metrics` | `health-monitor` | Cluster resource utilization |
| `/api/v1/manifests` | `manifest-processor` | |
| `/inference` | `inference-proxy` | |
| `/healthz` | `health-monitor` | |
| `/` (catch-all) | `manifest-processor` | Every other `/api/v1/*` path lands here |

All three ALB-facing Services expose only port 443 and route to a TLS proxy
sidecar on pod port 8443. The sidecar hot-reloads its cert-manager-projected
leaf and forwards decrypted traffic only to the application process over pod
loopback. The ALB re-encrypts each target connection and uses HTTPS
`/healthz` checks. The leaves are issued by the cluster's internal CA, but ALB
does not validate target certificates, so this hop provides confidentiality
rather than mTLS.
Request-bound HMAC proves trusted-proxy key possession and request integrity on
protected paths; API Gateway IAM remains responsible for original caller
identity. The exact HMAC exemptions are `/healthz`, `/readyz`, `/metrics`,
and `/api/v1/health`; `/api/v1/metrics` remains protected.

`/api/v1/status` is the one path both the health monitor and the manifest
processor implement, and a path prefix cannot be split between two Services. The
catch-all resolves it to the **manifest processor**, which is the response with
external consumers: the cross-region aggregator's `/api/v1/global/status` fans
out to this path and reads `templates_count`, `webhooks_count`,
`resource_limits`, and `allowed_namespaces` from it. The health monitor's own
`/api/v1/status` is therefore in-cluster only, reached by addressing the
`health-monitor` Service directly. See
[Cluster-Internal Surfaces](#cluster-internal-surfaces).

## Base URLs

Every path in this document is relative to one of two hosts.

**Global API Gateway** — the `ApiEndpoint` CloudFormation output of the
`gco-api-gateway` stack (`gco stacks outputs gco-api-gateway -r us-east-2`, with the
`deployment_regions.api_gateway` Region, `us-east-2` by default). Use it for cross-region aggregation, and for
workload traffic in the commercial `aws` partition:

```http
https://<API_GATEWAY_ENDPOINT>/api/v1
```

**Regional API Gateway** — the `RegionalApiEndpoint` output of a
`<project>-regional-api-<region>` stack. Use it to pin a request to one region,
and for all workload traffic outside the commercial `aws` partition:

```http
https://<REGIONAL_API_ENDPOINT>/api/v1
```

Both accept `/inference/*` as well as `/api/v1/*`. The `gco` CLI resolves these
hosts for you and selects the regional endpoint automatically whenever an
operation carries an exact target Region.

## Authentication

All API requests are authenticated using AWS IAM Signature Version 4 ([SigV4](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv.html))
at the API Gateway level. API Gateway validates the caller's AWS credentials;
the proxy then allowlists supported headers and signs the exact backend request
with a short-lived HMAC envelope. The envelope binds a timestamp, nonce, method,
path/query, and body digest, so the reusable [Secrets Manager](https://docs.aws.amazon.com/secretsmanager/latest/userguide/intro.html) signing key is never
sent to the cluster. Backend middleware rejects stale, tampered, or process-local
replayed envelopes.

**Important:** Clients provide only SigV4 authentication. Do not set any
`X-GCO-Signature-*`, `X-GCO-Timestamp`, `X-GCO-Nonce`, or
`X-GCO-Content-SHA256` headers; the proxy strips caller-supplied internal headers
and creates its own envelope after IAM authentication. In the commercial `aws`
partition, the global workload endpoint also rejects `X-GCO-Target-Region`;
select an authorized regional API endpoint for explicit region pinning. The GCO
CLI does this automatically whenever an API operation carries an exact transport
target Region. Outside `aws`, workload control and inference use those regional
IAM endpoints because the global API is aggregate-only.

Four paths are exempt from the HMAC envelope so load balancers, Global
Accelerator, and the cluster's Prometheus can reach them without credentials:
`/healthz`, `/readyz`, `/metrics`, and `/api/v1/health`. Of those, only
`/api/v1/health` is exposed through an API Gateway, and reaching it there still
requires IAM SigV4 at the edge. Every other path is rejected with `403` unless it
carries a valid envelope, and with `503` if the service cannot load its signing
key at all.

## Transport Security

GCO has three explicit TLS trust domains:

1. Clients and the centralized aggregator use AWS-managed TLS to API Gateway.
   Aggregator fan-out additionally uses SigV4 with its execution-role
   credentials to each deterministic regional API bridge.
2. Trusted proxy Lambdas use the deployment-local private root for the backend
   ALB hop. In commercial `aws`, the global path is proxy → [Global Accelerator](https://docs.aws.amazon.com/global-accelerator/latest/dg/what-is-global-accelerator.html)
   → ALB; a regional bridge uses VPC proxy → ALB in every partition. Global
   Accelerator forwards TCP/443 at Layer 4 and does not terminate TLS. Outside
   `aws`, accelerator-backed workload routes are omitted and callers use the
   regional bridge path directly.
3. Inside each cluster, the hops GCO owns behind the ALB (manifest processor →
   cost monitor, cost monitor → OpenCost, inference proxy → model endpoints,
   PD proxy → prefill/decode, and the GCO metrics scrapes) use certificates
   from a cluster-local cert-manager CA, and every client verifies them against
   that CA alone. See
   [ARCHITECTURE.md → In-cluster TLS](ARCHITECTURE.md#in-cluster-tls).

Every regional ACM leaf represents `backend.<project>.gco.internal`. Backend
clients connect to dynamic accelerator or ALB DNS names but explicitly send
that identity with SNI and assert it during certificate verification. ALBs
terminate that connection and open a new HTTPS connection to a TLS-only proxy
sidecar on each selected pod. The sidecar hot-reloads its projected workload
certificate and forwards decrypted traffic only to the application listener on
pod loopback. ALB target TLS provides confidentiality but does not validate the
workload certificate and is not mTLS.

The root private key exists only in a customer-managed-KMS-encrypted Secrets
Manager secret readable by the certificate-manager role. Proxy roles read only
the public SSM trust bundle. The HMAC envelope is complementary: it provides
application integrity, freshness, and replay defense, not encryption.

### Using AWS CLI with SigV4

Set `API_GATEWAY_ENDPOINT` to your API Gateway host and `API_REGION` to the
Region in that host name, then reuse both in each request. Replace the
`<API_GATEWAY_ENDPOINT>` placeholder with the host from the `ApiEndpoint`
CloudFormation output (for example
`abc123.execute-api.us-east-2.amazonaws.com`). The global API lives in the
`deployment_regions.api_gateway` Region from `cdk.json` (`us-east-2` by
default), not in a workload Region, and SigV4 rejects a signature made for any
other Region. A regional API's host names its own Region.

```bash
export API_GATEWAY_ENDPOINT=<API_GATEWAY_ENDPOINT>
export API_REGION=us-east-2   # the Region in API_GATEWAY_ENDPOINT

# Using awscurl (recommended)
pip install awscurl

awscurl --service execute-api \
  --region "$API_REGION" \
  "https://$API_GATEWAY_ENDPOINT/api/v1/jobs"

# Or using curl with AWS credentials
curl "https://$API_GATEWAY_ENDPOINT/api/v1/jobs" \
  --aws-sigv4 "aws:amz:$API_REGION:execute-api" \
  --user "$AWS_ACCESS_KEY_ID:$AWS_SECRET_ACCESS_KEY"
```

With temporary credentials (an assumed role or IAM Identity Center), `curl`
also needs `-H "x-amz-security-token: $AWS_SESSION_TOKEN"`; `awscurl` reads the
session token itself.

### Using Python with boto3

```python
import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
import boto3

session = boto3.Session()
credentials = session.get_credentials()

request = AWSRequest(method="GET", url="https://<API_GATEWAY_ENDPOINT>/api/v1/jobs")
# Sign for the Region in the endpoint's host name (us-east-2 by default).
SigV4Auth(credentials, "execute-api", "us-east-2").add_auth(request)

response = requests.get(request.url, headers=dict(request.headers))
```

See [Client Examples](client-examples/README.md) for more detailed examples.

## CLI Quick Reference

The `gco` CLI is the recommended way to interact with the API. Install it with:

```bash
pip install -e .
```

Common commands (replace `<JOB_ID>` with a queue job ID from `gco queue list`
and `<WEBHOOK_ID>` with a webhook ID from `gco webhooks list`):

```bash
# Job management
gco jobs submit job.yaml --region us-east-1
gco jobs list --region us-east-1
gco jobs list --all-regions
gco jobs get my-job --region us-east-1
gco jobs logs my-job --region us-east-1
gco jobs delete my-job --region us-east-1

# Global job queue (DynamoDB-backed)
gco queue submit job.yaml --region us-east-1
gco queue list --status queued
gco queue get <JOB_ID>
gco queue cancel <JOB_ID>
gco queue stats

# Templates
gco templates list
gco templates create job.yaml --name my-template
gco templates run my-template --name my-job --region us-east-1

# Webhooks
gco webhooks list
gco webhooks create --url https://example.com/hook -e job.completed
gco webhooks delete <WEBHOOK_ID>
```

## API Endpoints

### Health & Status

`/api/v1/health` is the only one of these reachable through an API Gateway; it
requires no HMAC envelope so Global Accelerator can health-check it. The probe
routes exist on all three request-serving services and are reached in-cluster.
Full detail, including response shapes, is in
[Health, Readiness, and Observability](#health-readiness-and-observability).

| Method | Endpoint | Answered by | Reachable via gateway | Description |
|--------|----------|-------------|-----------------------|-------------|
| GET | `/api/v1/health` | `health-monitor` | Yes | Cluster health; `200` healthy, `503` unhealthy |
| GET | `/api/v1/status` | `manifest-processor` | Yes | Service status, resource limits, queue-worker state |
| GET | `/api/v1/policy` | `manifest-processor` | Yes | The region's effective job validation policy plus live namespace ResourceQuota / LimitRange ceilings and the per-container GPU cap |
| GET | `/healthz` | each service | No | Liveness probe |
| GET | `/readyz` | each service | No | Readiness probe |
| GET | `/metrics` | each service | No | Prometheus exposition |

### Global Aggregation (Cross-Region)

These endpoints query all required regions in parallel and return aggregated
results. The aggregator discovers each `<project>-regional-api-<region>` stack
through CloudFormation, validates its `RegionalApiEndpoint`, and calls it over
AWS-managed TLS with SigV4. The regional VPC proxy then performs the
HMAC-signed, private-root-TLS hop to the internal ALB. Discovery fails closed if
a required bridge is unavailable.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/v1/global/jobs` | List jobs across all regions |
| DELETE | `/api/v1/global/jobs` | Bulk delete jobs across all regions |
| GET | `/api/v1/global/health` | Health status across all regions |
| GET | `/api/v1/global/status` | Cluster status across all regions |

### Manifest Operations

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/v1/manifests` | Submit manifests for processing |
| POST | `/api/v1/manifests/validate` | Validate manifests without applying |
| GET | `/api/v1/manifests/{ns}/{name}` | Get resource status |
| DELETE | `/api/v1/manifests/{ns}/{name}` | Delete a resource |

### Job Operations

| Method | Endpoint | Description | CLI Command |
|--------|----------|-------------|-------------|
| GET | `/api/v1/jobs` | List jobs with pagination | `gco jobs list -r REGION` |
| GET | `/api/v1/jobs/{ns}/{name}` | Get job details, including node placement | `gco jobs get NAME -r REGION` |
| GET | `/api/v1/jobs/{ns}/{name}/logs` | Get job logs | `gco jobs logs NAME -r REGION` |
| GET | `/api/v1/jobs/{ns}/{name}/events` | Get job events | `gco jobs events NAME -r REGION` |
| GET | `/api/v1/jobs/{ns}/{name}/pods` | Get job pods | `gco jobs pods NAME -r REGION` |
| GET | `/api/v1/jobs/{ns}/{name}/pods/{pod}/logs` | Get specific pod logs | `gco jobs pod-logs NAME POD -r REGION` |
| GET | `/api/v1/jobs/{ns}/{name}/metrics` | Get job resource metrics | `gco jobs metrics NAME -r REGION` |
| DELETE | `/api/v1/jobs/{ns}/{name}` | Delete a job | `gco jobs delete NAME -r REGION` |
| DELETE | `/api/v1/jobs` | Bulk delete jobs | `gco jobs bulk-delete -r REGION` |
| POST | `/api/v1/jobs/{ns}/{name}/retry` | Retry a failed job | `gco jobs retry NAME -r REGION` |

### Job Queue (Global)

The job queue provides centralized job submission with region targeting via DynamoDB.

| Method | Endpoint | Description | CLI Command |
|--------|----------|-------------|-------------|
| POST | `/api/v1/queue/jobs` | Submit job to global queue | `gco queue submit FILE -r REGION` |
| GET | `/api/v1/queue/jobs` | List queued jobs | `gco queue list` |
| GET | `/api/v1/queue/jobs/{id}` | Get queued job details | `gco queue get ID` |
| DELETE | `/api/v1/queue/jobs/{id}` | Cancel a queued job | `gco queue cancel ID` |
| GET | `/api/v1/queue/stats` | Queue statistics | `gco queue stats` |
| POST | `/api/v1/queue/poll` | Poll and process jobs (internal) | - |

### Job Templates

| Method | Endpoint | Description | CLI Command |
|--------|----------|-------------|-------------|
| GET | `/api/v1/templates` | List job templates | `gco templates list` |
| POST | `/api/v1/templates` | Create a job template | `gco templates create FILE -n NAME` |
| GET | `/api/v1/templates/{name}` | Get a template | `gco templates get NAME` |
| DELETE | `/api/v1/templates/{name}` | Delete a template | `gco templates delete NAME` |
| POST | `/api/v1/jobs/from-template/{name}` | Create job from template | `gco templates run NAME -n JOB -r REGION` |

### Webhooks

| Method | Endpoint | Description | CLI Command |
|--------|----------|-------------|-------------|
| GET | `/api/v1/webhooks` | List webhooks | `gco webhooks list` |
| POST | `/api/v1/webhooks` | Register a webhook | `gco webhooks create -u URL -e EVENT` |
| DELETE | `/api/v1/webhooks/{id}` | Delete a webhook | `gco webhooks delete ID` |

### Cost Reporting (Per Region)

Available when `cost_monitoring.enabled` is on (the default). Each region's manifest API proxies these to its in-cluster cost-monitor service; see [COST_MONITORING.md](COST_MONITORING.md).

| Method | Endpoint | Description | CLI Command |
|--------|----------|-------------|-------------|
| GET | `/api/v1/cost/status` | Cost monitoring + OpenCost health | `gco costs report status` |
| GET | `/api/v1/cost/reports` | List recent report objects | `gco costs report list` |
| POST | `/api/v1/cost/reports` | Generate an ad-hoc cost report | `gco costs report generate` |

### Slurm (Per Region)

Available when `helm.slurm.enabled` (the [Slinky](SLURM_OPERATOR.md) cluster) or `pcs.enabled` ([AWS PCS](PCS.md)) is on.
Each region's manifest API proxies these to the backend's slurmrestd with a credential it holds; callers never hold a Slurm credential.
Every route but `/backends` takes `?backend=slinky|pcs`, optional with one backend on and required (`400`) with both.
Disabled regions answer `404` with the enablement remedy.

| Method | Endpoint | Description | CLI Command |
|--------|----------|-------------|-------------|
| GET | `/api/v1/slurm/backends` | The Slurm backends enabled in the region and what each one is | `gco slurm backends -r REGION` |
| GET | `/api/v1/slurm/status` | Controller reachability, partitions, node and job counts | `gco slurm status -r REGION` |
| GET | `/api/v1/slurm/partitions` | Partitions with state, time limit and node counts | `gco slurm partitions -r REGION` |
| GET | `/api/v1/slurm/nodes` | Slurm nodes (slurmd worker pods) with state and resources | `gco slurm nodes -r REGION` |
| GET | `/api/v1/slurm/jobs` | The live queue (filter by state, partition, name) | `gco slurm queue -r REGION` |
| POST | `/api/v1/slurm/jobs` | Submit a batch script (`sbatch`) | `gco slurm submit SCRIPT -r REGION` |
| GET | `/api/v1/slurm/jobs/{job_id}` | One job as slurmctld sees it | `gco slurm job ID -r REGION` |
| DELETE | `/api/v1/slurm/jobs/{job_id}` | Cancel a job (`scancel`) | `gco slurm cancel ID -r REGION` |
| GET | `/api/v1/slurm/accounting/jobs` | Job history from slurmdbd (`sacct`) | `gco slurm accounting -r REGION` |

### Inference

Requests are proxied to a deployed endpoint's in-cluster Service. `GET`, `HEAD`,
and `POST` are the only accepted methods, and `{upstream_path}` must match the
allowlist in [Allowed Upstream Paths](#allowed-upstream-paths). Full detail is in
[Inference API](#inference-api).

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET, HEAD, POST | `/inference/{endpoint_name}` | Proxy to the endpoint root |
| GET, HEAD, POST | `/inference/{endpoint_name}/{upstream_path}` | Proxy to an allowlisted sub-path, e.g. `v1/chat/completions` |

---

## Detailed Endpoint Documentation

Timestamps are ISO 8601 in UTC, in three forms. A response's own `timestamp`,
when the service answered, has microseconds and a `+00:00` offset
(`2024-01-15T10:30:00.512834+00:00`). Kubernetes times (`creationTimestamp`,
`startTime`, event and container times) are whole seconds with `+00:00`, the
same instants `kubectl` prints with a `Z` suffix. The records of the global
queue, templates and webhooks (`submitted_at`, `claimed_at`,
`status_history`, `created_at`) keep the store's fixed-width form, six
fractional digits and `Z` (`2024-01-15T10:00:00.274913Z`), so that they sort
as text in time order; the webhook payload's `timestamp` also ends in `Z`.

### Global Jobs List

```http
GET /api/v1/global/jobs
```

List jobs across ALL regional clusters. This endpoint queries all regional ALBs in parallel and aggregates the results.

**CLI:**

```bash
gco jobs list --all-regions
gco jobs list -a --namespace gco-jobs --status running
```

**Query Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `namespace` | string | - | Filter by namespace |
| `status` | string | - | Filter by status: `pending`, `running`, `completed` or `failed` (`succeeded` is an alias of `completed`) |
| `limit` | int | 50 | Maximum jobs to return (1-1000; anything else is a `400`) |

**Response:**

```json
{
  "total": 150,
  "count": 50,
  "limit": 50,
  "regions_queried": 3,
  "regions_successful": 3,
  "region_summaries": [
    {"region": "us-east-1", "count": 25, "total": 80},
    {"region": "us-west-2", "count": 15, "total": 45},
    {"region": "eu-west-1", "count": 10, "total": 25}
  ],
  "jobs": [
    {
      "metadata": {"name": "job-1", "namespace": "gco-jobs"},
      "_source_region": "us-east-1",
      "computed_status": "running"
    }
  ],
  "errors": null
}
```

### Global Health Status

```http
GET /api/v1/global/health
```

Get health status across all regional clusters.

**CLI:**

```bash
gco jobs health --all-regions
```

**Response:**

```json
{
  "overall_status": "healthy",
  "healthy_regions": 3,
  "total_regions": 3,
  "regions": [
    {
      "region": "us-east-1",
      "status": "healthy",
      "cluster_id": "gco-us-east-1"
    },
    {
      "region": "us-west-2",
      "status": "healthy",
      "cluster_id": "gco-us-west-2"
    }
  ]
}
```

### Global Bulk Delete

```http
DELETE /api/v1/global/jobs
```

Bulk delete jobs across all regional clusters.

**CLI:**

```bash
gco jobs bulk-delete --all-regions --status failed --older-than-days 30 --execute
```

**Request Body:**

```json
{
  "namespace": "gco-jobs",
  "status": "completed",
  "older_than_days": 7,
  "dry_run": true
}
```

**Response:**

```json
{
  "dry_run": false,
  "total_matched": 25,
  "total_deleted": 25,
  "regions_queried": 3,
  "region_results": [
    {"region": "us-east-1", "matched": 15, "deleted": 15, "failed": 0},
    {"region": "us-west-2", "matched": 10, "deleted": 10, "failed": 0}
  ],
  "errors": null
}
```

### List Jobs

```http
GET /api/v1/jobs
```

List Kubernetes Jobs with pagination and filtering.

**CLI:**

```bash
# List jobs in a specific region
gco jobs list --region us-east-1

# List jobs across all regions
gco jobs list --all-regions

# Filter by namespace and status
gco jobs list -r us-west-2 -n gco-jobs --status running

# Limit results
gco jobs list -r us-east-1 --limit 10
```

**Query Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `namespace` | string | - | Filter by namespace |
| `status` | string | - | Filter by status: `pending`, `running`, `completed` or `failed`. `succeeded`, what the responses call a finished Job, is an alias of `completed` |
| `limit` | int | 50 | Maximum jobs to return (1-1000) |
| `offset` | int | 0 | Number of jobs to skip |
| `sort` | string | createdAt:desc | Sort field and order (field:asc\|desc) |
| `label_selector` | string | - | Kubernetes label selector (e.g., app=test) |

**Response:**

```json
{
  "cluster_id": "gco-cluster",
  "region": "us-east-1",
  "timestamp": "2024-01-15T10:30:00.512834+00:00",
  "total": 100,
  "limit": 50,
  "offset": 0,
  "has_more": true,
  "count": 50,
  "jobs": [
    {
      "metadata": {
        "name": "training-job-001",
        "namespace": "gco-jobs",
        "creationTimestamp": "2024-01-15T10:00:00+00:00",
        "labels": {"app": "ml-training"},
        "uid": "abc123"
      },
      "spec": {
        "parallelism": 1,
        "completions": 1,
        "backoffLimit": 6
      },
      "status": {
        "active": 1,
        "succeeded": 0,
        "failed": 0,
        "startTime": "2024-01-15T10:00:05+00:00",
        "completionTime": null,
        "conditions": []
      },
      "computed_status": "running"
    }
  ]
}
```

The list endpoint deliberately omits the `scheduling` block described under
[Get Job](#get-job): resolving it costs a Node read per job per region.

### Get Job

```http
GET /api/v1/jobs/{namespace}/{name}
```

Get details of a single Job, plus a `scheduling` block reporting which node
each of its pods landed on, what hardware that node is, and — for pods that
have no node yet — why the scheduler is holding them.

**CLI:**

```bash
gco jobs get my-job --region us-east-1
gco jobs get training-job -r us-west-2 -n ml-jobs
```

**Response:**

```json
{
  "cluster_id": "gco-cluster",
  "region": "us-east-1",
  "timestamp": "2024-01-15T10:30:00.512834+00:00",
  "metadata": {
    "name": "training-job-001",
    "namespace": "gco-jobs",
    "creationTimestamp": "2024-01-15T10:00:00+00:00",
    "labels": {"app": "ml-training"},
    "annotations": {},
    "uid": "abc123"
  },
  "spec": {
    "parallelism": 1,
    "completions": 1,
    "backoffLimit": 6,
    "template": {"spec": {"containers": [{"name": "main", "image": "pytorch/pytorch:2.15.0-cuda13.4-cudnn9-runtime"}], "initContainers": []}}
  },
  "status": {
    "active": 1,
    "succeeded": 0,
    "failed": 0,
    "startTime": "2024-01-15T10:00:05+00:00",
    "completionTime": null,
    "conditions": []
  },
  "computed_status": "running",
  "keep_warm": null,
  "pod_terminations": null,
  "scheduling": {
    "node_name": "ip-10-0-1-100.ec2.internal",
    "node_instance_type": "g5.2xlarge",
    "node_capacity_type": "spot",
    "node_labels": {
      "node.kubernetes.io/instance-type": "g5.2xlarge",
      "karpenter.sh/capacity-type": "spot",
      "topology.kubernetes.io/zone": "us-east-1a",
      "topology.kubernetes.io/region": "us-east-1",
      "kubernetes.io/arch": "amd64",
      "karpenter.sh/nodepool": "gco-gpu"
    },
    "nodes": [
      {
        "name": "ip-10-0-1-100.ec2.internal",
        "instance_type": "g5.2xlarge",
        "capacity_type": "spot",
        "labels": {"node.kubernetes.io/instance-type": "g5.2xlarge", "karpenter.sh/capacity-type": "spot"},
        "pods": [{"name": "training-job-001-abc123", "phase": "Running"}]
      }
    ],
    "pod_phase": "Running",
    "pod_phases": {"Running": 1},
    "scheduled_pods": 1,
    "unscheduled_pods": 0,
    "unscheduled": [],
    "node_lookup_error": null
  }
}
```

**The `scheduling` block:**

| Field | Description |
|-------|-------------|
| `node_name` | Node the earliest-created scheduled pod landed on, from the pod's `spec.nodeName` |
| `node_instance_type` | That node's `node.kubernetes.io/instance-type` label |
| `node_capacity_type` | That node's `karpenter.sh/capacity-type` label — `spot` or `on-demand`; `hyperpod` for a [SageMaker HyperPod](HYPERPOD.md) node (labelled `gco.aws/capacity-provider=hyperpod`, no Karpenter label) |
| `node_labels` | That node's placement labels: instance type, capacity type, zone, region, arch, NodePool |
| `nodes` | Every node the job's pods landed on, with the pods on each. A job that was retried onto a different instance type shows both |
| `pod_phase` | The phase every pod shares (`Pending`, `Running`, `Succeeded`, `Failed`, `Unknown`). `null` as soon as the pods disagree, so it never summarizes a `Pending` pod away behind a `Running` one; read `pod_phases` then |
| `pod_phases` | Pod count per phase, e.g. `{"Running": 3, "Pending": 1}`. A pod whose phase is not populated yet counts under `Unknown` |
| `scheduled_pods` | Pods that have a `nodeName` |
| `unscheduled_pods` | Pods that exist but have no `nodeName` yet |
| `unscheduled` | One entry per unscheduled pod: its `name`, `phase`, and the `PodScheduled` condition's `reason`, `message` and `since` (the condition's `lastTransitionTime`). All three are `null` unless that condition is `False`; the scheduler has not stated a diagnosis otherwise |
| `node_lookup_error` | Why a node's labels are missing, when they are — RBAC refusal, or a node already reclaimed |

A job constrained to a *set* of interchangeable instance types (a
`nodeAffinity` `In: [...]` requirement) is placed by [Karpenter](https://karpenter.sh/)
within that set, so the submitted manifest records only what the job was
*authorized* to run on. `node_instance_type` records what it actually ran on,
which is what reconciling observed cost against an estimate needs.

`computed_status` is the *Job's* verdict: it reads `running` as long as
`status.active` is non-zero, and a Job whose only pod cannot be scheduled
still counts as active. The pod fields are what tell "the container is
training" from "a Job object exists and nothing is placed". A job waiting on
GPU capacity looks like this — same `computed_status`, no node, and the
scheduler's own explanation on the pod:

```json
{
  "computed_status": "running",
  "status": {"active": 1, "succeeded": 0, "failed": 0},
  "scheduling": {
    "node_name": null,
    "node_instance_type": null,
    "node_capacity_type": null,
    "node_labels": {},
    "nodes": [],
    "pod_phase": "Pending",
    "pod_phases": {"Pending": 1},
    "scheduled_pods": 0,
    "unscheduled_pods": 1,
    "unscheduled": [
      {
        "name": "training-job-001-abc123",
        "phase": "Pending",
        "reason": "Unschedulable",
        "message": "0/6 nodes are available: 6 Insufficient nvidia.com/gpu. preemption: 0/6 nodes are available: 6 No preemption victims found for incoming pod.",
        "since": "2024-01-15T10:00:05+00:00"
      }
    ],
    "node_lookup_error": null
  }
}
```

`reason` and `message` are the `PodScheduled` condition verbatim — the same
text `kubectl describe pod` shows — so the caller does not need a second
[Get Job Events](#get-job-events) call to learn why the pod is waiting. A pod
that Karpenter is still provisioning capacity for typically carries
`Unschedulable` with a `nodes are available` message until the new node
registers; a taint no toleration matches, or a `nodeAffinity` no NodePool can
satisfy, are stated the same way.

Placement fields are `null` — never inferred from the manifest — when nothing
is scheduled yet, when the pods have been garbage-collected
(`ttlSecondsAfterFinished`), or when the Node read fails. In the last case
`node_lookup_error` says why. Resolving placement never fails the job read.
A regional bridge that predates the pod fields simply omits them; the CLI and
MCP tool report the counts as unknown (`null`) rather than as `0`.

Reading node labels requires the `nodes` `get` permission on the
`gco-manifest-processor-cluster-read` ClusterRole; without it the node name is
still reported and the labels come back `null`.

**The `keep_warm` block:** a Job whose pods ran on the
[keep-warm GPU pool](GPU_KEEP_WARM.md) reports the idle time those nodes sat
through after its pods finished, as the health monitor recorded it on the
Job's `gco.aws/keep-warm-idle` annotation. It is `null` for every other Job.

```json
"keep_warm": {
  "idle": [
    {
      "node": "ip-10-0-1-100.ec2.internal",
      "instance_type": "g6.xlarge",
      "capacity_type": "on-demand",
      "pod": "trial-007-x2k8f",
      "since": "2024-01-15T10:12:40Z",
      "until": "2024-01-15T10:13:50Z",
      "seconds": 70,
      "ended_by": "reused",
      "window_seconds": 600
    }
  ],
  "idle_seconds": 70,
  "open": false
}
```

| Field | Description |
|-------|-------------|
| `idle` | One interval per keep-warm node this Job's pod left idle: the `node`, its `instance_type` and `capacity_type`, the `pod` that finished last there, and `since`, the time that pod finished |
| `idle[].until`, `seconds`, `ended_by` | Set when the interval closed: `reused` when the next pod was bound to the node (`until` is when), `reclaimed` when the node was gone (`until` is when the health monitor found it gone, at most one 30-second loop after the instance stopped). Absent while the node is still waiting |
| `idle[].window_seconds` | The pool's `gpu_keep_warm.window` when the interval opened |
| `idle_seconds` | The closed intervals' `seconds`, summed |
| `open` | Whether an interval is still open |

**The `pod_terminations` block:** how each of the Job's pods ended, unless it
simply succeeded, as the health monitor recorded it on the Job's
`gco.aws/pod-terminations` annotation. The records last as long as the Job,
so they are still there after the pods, their nodes and their events are
gone. On EKS Auto Mode a pod is deleted with its node a few minutes after it
ends, and the API server keeps events for about an hour.

```json
"pod_terminations": {
  "pods": [
    {
      "name": "trial-007-x2k8f",
      "uid": "pod-uid-1",
      "phase": "Failed",
      "reason": null,
      "message": null,
      "node": "ip-10-0-1-100.ec2.internal",
      "instance_id": "i-1234567890abcdef0",
      "instance_type": "g6e.xlarge",
      "capacity_type": "spot",
      "zone": "us-east-1a",
      "start_time": "2024-01-15T10:00:05Z",
      "ended_at": "2024-01-15T10:04:12Z",
      "deleted_at": null,
      "disruption_target": null,
      "containers": [
        {
          "name": "main",
          "state": "terminated",
          "reason": "OOMKilled",
          "exitCode": 137,
          "signal": null,
          "startedAt": "2024-01-15T10:00:09Z",
          "finishedAt": "2024-01-15T10:04:12Z",
          "restartCount": 0,
          "lastState": null
        }
      ],
      "init_containers": [],
      "observed_at": "2024-01-15T10:04:13Z"
    },
    {
      "name": "trial-007-m7z2q",
      "uid": "pod-uid-2",
      "phase": "Failed",
      "reason": null,
      "message": null,
      "node": "ip-10-0-2-17.ec2.internal",
      "instance_id": "i-1234567890abcdef1",
      "instance_type": "g6e.xlarge",
      "capacity_type": "spot",
      "zone": "us-east-1b",
      "start_time": "2024-01-15T10:04:20Z",
      "ended_at": "2024-01-15T10:21:15Z",
      "deleted_at": "2024-01-15T10:21:44Z",
      "disruption_target": {
        "reason": "EvictionByEvictionAPI",
        "message": "Eviction API: evicting",
        "since": "2024-01-15T10:21:14Z"
      },
      "containers": [
        {
          "name": "main",
          "state": "terminated",
          "reason": "Error",
          "exitCode": 143,
          "signal": null,
          "startedAt": "2024-01-15T10:04:31Z",
          "finishedAt": "2024-01-15T10:21:15Z",
          "restartCount": 0,
          "lastState": null
        }
      ],
      "init_containers": [],
      "observed_at": "2024-01-15T10:21:17Z"
    }
  ],
  "omitted": 0
}
```

The first pod was killed at its memory limit. The second was evicted when
its Spot node was reclaimed: EKS Auto Mode drained the node through the
Eviction API, and the container exited on the SIGTERM.

| Field | Description |
|-------|-------------|
| `pods` | One record per pod that ended in phase `Failed`, was deleted or disrupted (`DisruptionTarget`) before it succeeded, or had a container the kubelet restarted in place. Oldest `ended_at` first |
| `pods[].name`, `uid` | The pod |
| `pods[].phase` | The last phase the health monitor saw: `Failed` for most, `Succeeded` for a pod that succeeded after a restart or under a disruption, `Pending` or `Running` for one deleted before it reached either |
| `pods[].reason`, `message` | The pod's own `status.reason` and `status.message`, such as `Evicted` and the kubelet's explanation for a node-pressure eviction, or `DeadlineExceeded` |
| `pods[].node` | The node the pod ran on (`spec.nodeName`); `null` for a pod that was never scheduled |
| `pods[].instance_id` | That node's EC2 instance ID, from the node's `spec.providerID` or, when the node could not be read, from its name (EKS Auto Mode names nodes after their instances, SageMaker HyperPod `hyperpod-i-…`) |
| `pods[].instance_type`, `capacity_type`, `zone` | That node's labels as the health monitor read them while the node existed. `capacity_type` is `spot`, `on-demand` or `hyperpod` |
| `pods[].start_time` | When the kubelet accepted the pod (`status.startTime`) |
| `pods[].ended_at` | The last `finishedAt` of its containers; for a pod none of whose containers finished, when its disruption began, else its `deleted_at`, else `observed_at` |
| `pods[].deleted_at` | The pod's `metadata.deletionTimestamp`, set when something deleted it: the end of the grace period the deletion gave it. A deletion that carried none is dated when the health monitor saw it |
| `pods[].disruption_target` | The pod's `DisruptionTarget` condition while it was `True`: `reason`, `message` and `since`. `EvictionByEvictionAPI` is a drain (a Spot reclaim, a consolidation, an expired node); the others are `PreemptionByScheduler`, `DeletionByTaintManager`, `DeletionByPodGC` and `TerminationByKubelet` |
| `pods[].containers`, `init_containers` | Each container's `name`, `state`, `reason`, `exitCode`, `signal`, `startedAt`, `finishedAt`, `restartCount` and `lastState`, as [Get Job Pods](#get-job-pods) reports them while the pod exists, without the termination `message` |
| `pods[].observed_at` | When the health monitor first saw the latest of these facts |
| `omitted` | Records dropped to keep each Job within 100 records and 64 KiB; the pods that ended first are dropped first |

A pod that simply succeeded (phase `Succeeded`, no restart, no disruption) is
not recorded: `status.succeeded` counts it. Messages are kept to 512
characters, and times are UTC with a `Z` suffix, as in the `keep_warm` block.
`metadata.annotations` leaves the raw `gco.aws/pod-terminations` annotation
out.

`pod_terminations` is `null` for a Job with no record. That includes a Job
whose pods all ended before its Region ran a release with the recorder, a
Job outside `gco-jobs` in a namespace where the health monitor has no Role
([TROUBLESHOOTING.md](TROUBLESHOOTING.md#a-failed-jobs-pods-are-gone)), a
Job whose other annotations leave no room for the records (Kubernetes allows
256 KiB of annotations per object), and every Job on a regional bridge that
predates the field. A pod that ended and
was deleted while no health-monitor replica held the recorder's Lease is not
recorded; that gap lasts up to the Lease's 90 seconds after a replica stops
without releasing it. Deleting the Job, by hand or through
`ttlSecondsAfterFinished`, deletes its records.

The records are stored with the Job in the cluster's database (etcd). A
record takes about 0.6 KB (1.2 KB with a long eviction message), and a Job
keeps at most 100 records and 64 KiB. A cluster that keeps many finished
Jobs keeps their records too, so `ttlSecondsAfterFinished` or
`gco jobs bulk-delete` bounds both. The services that read every Job (List
Jobs, and the health monitor's webhook dispatcher when it starts or its watch
expires) read them 500 at a time.

### Get Job Logs

```http
GET /api/v1/jobs/{namespace}/{name}/logs
```

Get logs from a Job's pods with multi-container support.

**CLI:**

```bash
# Get logs from a job
gco jobs logs my-job --region us-east-1

# Get more lines
gco jobs logs training-job -r us-west-2 -n ml-jobs --tail 500

# Get logs from specific container
gco jobs logs multi-container-job -r us-east-1 --container sidecar
```

**Query Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `container` | string | - | Container name (for multi-container pods) |
| `tail` | int | 100 | Number of lines from the end (1-10000) |
| `previous` | bool | false | Get logs from previous terminated container |
| `since_seconds` | int | - | Only return logs newer than N seconds |
| `timestamps` | bool | false | Include timestamps in log lines |

**Response:**

```json
{
  "cluster_id": "gco-cluster",
  "region": "us-east-1",
  "timestamp": "2024-01-15T10:30:00.512834+00:00",
  "job_name": "training-job-001",
  "namespace": "gco-jobs",
  "pod_name": "training-job-001-abc123",
  "container": "main",
  "available_containers": ["main", "sidecar"],
  "init_containers": ["init-data"],
  "previous": false,
  "tail_lines": 100,
  "logs": "2024-01-15 10:00:05 Starting training...\n2024-01-15 10:00:10 Epoch 1/10..."
}
```

The API server reads a pod's log from the kubelet of the node the pod ran on.
EKS Auto Mode removes a node once it has been empty for its NodePool's
`consolidateAfter` (30 seconds for the GPU and CPU pools), and a finished pod
stays bound to the removed node until the Job's `ttlSecondsAfterFinished`
deletes it, so the API checks the node first:

| Status | Meaning |
|--------|---------|
| `404` | No such Job, or the Job has no pods left |
| `404` | The pod's node has been removed, is being removed or is not Ready (the detail says `no longer on its node`), or the log has not arrived within 20 seconds (`could not read the pod's log from its node`) |
| `409` | The pod is still Pending, so it has no log yet |

The two node answers are 404s because the proxy Lambdas and the CLI replay a
`502`, `503` or `504` to a GET, and a replay would wait on the same node
again. The container's output is still in CloudWatch Logs, and
`gco jobs logs` reads it from there when it gets either answer.

### Get Job Events

```http
GET /api/v1/jobs/{namespace}/{name}/events
```

Get the Kubernetes events related to a Job: the Job's own, those of every pod
it has had, and those of the Node and Karpenter NodeClaim each pod ran on.

The pod-level view alone cannot explain an interrupted run. When Karpenter or
EKS Auto Mode takes a node away, the cause is published on the Node and the
NodeClaim (`SpotInterrupted`, `InstanceTerminating`,
`TerminatingOnInterruption`, `InstanceUnhealthy`, `DisruptionTerminating` with
"Disrupting Node: Underutilized" or "Drifted" for consolidation and drift);
the pod itself only gets `Evicted` with "Evicted pod: Forceful Termination".
And since the eviction deletes the pod, a read limited to pods that still
exist loses even that. This endpoint therefore reads:

- the Job's events;
- the events of every pod the Job has had within the cluster's event TTL (one
  hour by default): its current pods, the pods its own `SuccessfulCreate` /
  `SuccessfulDelete` events name, and any pod carrying the Job controller's
  name shape for this Job (`<job>-<5 characters>`, plus
  `<job>-<index>-<5 characters>` when the Job is `completionMode: Indexed`);
- the events of every node those pods ran on, resolved from the live pods'
  `spec.nodeName` and, for deleted pods, from the scheduler's `Scheduled`
  record, the kubelet's `source.host`, and Karpenter's `Nominated` record;
- the events of the NodeClaims behind those nodes, resolved from the live
  NodeClaims' `status.nodeName` and from `Nominated` records (which still
  name a NodeClaim that has since been deleted).

A pod's events do not name its Job, so the service reads every pod event in the Job's namespace to find those of its pods.
It reads them 500 at a time and keeps only the Job's pods' events from each page, so a namespace with tens of thousands of events does not make the request hold them all.

Each event carries its `involvedObject.kind` (`Job`, `Pod`, `Node`,
`NodeClaim`) and name. The `scope` block says what the read covered, so an
empty node section can be told apart from a node that could not be resolved:
`pods` and `deleted_pods` (the pods whose events are included and the subset
that no longer exists), `nodes`, `nodeclaims`, and `errors`, one entry per
lookup that failed. The Job's events, the pod listing, and the namespace's pod
events are required; the Job read, the NodeClaim listing, and each Node /
NodeClaim event read are best-effort and reported in `errors`, so a cluster
without Karpenter still answers with the Job and pod events. Each entry names
the lookup and carries the Kubernetes API's HTTP status with its standard
phrase (`NodeClaims: (404) Not Found`, `Node i-0abc… events: (403)
Forbidden`) or, for a failure that is not an API refusal, the exception's
class name (`Node i-0abc… events: MaxRetryError`). Exception text itself never
leaves the service; the full error is in the manifest-processor's log.

The read is by name, as the Job's own event lookup always was: a Job deleted
and recreated under the same name within the event TTL also sees its
predecessor's pods (they carry the same name shape), which then appear in
`deleted_pods`.

Events are newest first. `involvedObject.namespace` is `null` for the
cluster-scoped Node and NodeClaim. `eventTime` carries the timestamp of an
event recorded through the `events.k8s.io/v1` API when it has no
`firstTimestamp` / `lastTimestamp`.

**CLI:**

```bash
gco jobs events my-job --region us-east-1
gco jobs events training-job -n ml-jobs -r us-west-2
```

**Response:**

```json
{
  "cluster_id": "gco-cluster",
  "region": "us-east-1",
  "timestamp": "2026-11-15T10:30:00.512834+00:00",
  "job_name": "training-job-001",
  "namespace": "gco-jobs",
  "count": 4,
  "events": [
    {
      "type": "Normal",
      "reason": "Evicted",
      "message": "Evicted pod: Forceful Termination",
      "count": 1,
      "firstTimestamp": "2026-11-15T10:00:05+00:00",
      "lastTimestamp": "2026-11-15T10:00:05+00:00",
      "eventTime": null,
      "source": {"component": "karpenter", "host": null},
      "involvedObject": {
        "kind": "Pod",
        "name": "training-job-001-abc12",
        "namespace": "gco-jobs"
      }
    },
    {
      "type": "Warning",
      "reason": "SpotInterrupted",
      "message": "Spot interruption warning was triggered",
      "count": 1,
      "firstTimestamp": "2026-11-15T10:00:00+00:00",
      "lastTimestamp": "2026-11-15T10:00:00+00:00",
      "eventTime": null,
      "source": {"component": "karpenter", "host": null},
      "involvedObject": {
        "kind": "Node",
        "name": "i-0a1b2c3d4e5f60789",
        "namespace": null
      }
    },
    {
      "type": "Warning",
      "reason": "SpotInterrupted",
      "message": "Spot interruption warning was triggered",
      "count": 1,
      "firstTimestamp": "2026-11-15T10:00:00+00:00",
      "lastTimestamp": "2026-11-15T10:00:00+00:00",
      "eventTime": null,
      "source": {"component": "karpenter", "host": null},
      "involvedObject": {
        "kind": "NodeClaim",
        "name": "gpu-spot-x7k2m",
        "namespace": null
      }
    },
    {
      "type": "Normal",
      "reason": "SuccessfulCreate",
      "message": "Created pod: training-job-001-abc12",
      "count": 1,
      "firstTimestamp": "2026-11-15T09:00:00+00:00",
      "lastTimestamp": "2026-11-15T09:00:00+00:00",
      "eventTime": null,
      "source": {"component": "job-controller", "host": null},
      "involvedObject": {
        "kind": "Job",
        "name": "training-job-001",
        "namespace": "gco-jobs"
      }
    }
  ],
  "scope": {
    "pods": ["training-job-001-abc12", "training-job-001-def34"],
    "deleted_pods": ["training-job-001-abc12"],
    "nodes": ["i-0a1b2c3d4e5f60789", "i-0fedcba9876543210"],
    "nodeclaims": ["gpu-spot-p9q4r", "gpu-spot-x7k2m"],
    "errors": []
  }
}
```

A pod that is still being evicted (its grace period running) is not yet in
`deleted_pods`; [Get Job Pods](#get-job-pods) reports it with
`metadata.deletionTimestamp` and `status.disruptionTarget`.

### Get Job Pods

```http
GET /api/v1/jobs/{namespace}/{name}/pods
```

Get detailed information about all pods created by a Job, including the
hardware each pod landed on.

**CLI:**

```bash
gco jobs pods my-job -r us-east-1
gco jobs pods training-job -n ml-jobs -r us-west-2
```

**Response:**

```json
{
  "cluster_id": "gco-cluster",
  "region": "us-east-1",
  "timestamp": "2024-01-15T10:30:00.512834+00:00",
  "job_name": "training-job-001",
  "namespace": "gco-jobs",
  "count": 1,
  "pods": [
    {
      "metadata": {
        "name": "training-job-001-abc123",
        "namespace": "gco-jobs",
        "creationTimestamp": "2024-01-15T10:00:00+00:00",
        "deletionTimestamp": null,
        "labels": {"job-name": "training-job-001"},
        "uid": "pod-uid-123"
      },
      "spec": {
        "nodeName": "ip-10-0-1-100.ec2.internal",
        "containers": [{"name": "main", "image": "pytorch/pytorch:2.15.0-cuda13.4-cudnn9-runtime"}],
        "initContainers": []
      },
      "status": {
        "phase": "Running",
        "hostIP": "10.0.1.100",
        "podIP": "10.0.2.50",
        "startTime": "2024-01-15T10:00:05+00:00",
        "containerStatuses": [
          {
            "name": "main",
            "ready": true,
            "restartCount": 0,
            "image": "pytorch/pytorch:2.15.0-cuda13.4-cudnn9-runtime",
            "state": "running",
            "startedAt": "2024-01-15T10:00:10+00:00",
            "lastState": null
          }
        ],
        "initContainerStatuses": [],
        "disruptionTarget": null
      },
      "node": {
        "name": "ip-10-0-1-100.ec2.internal",
        "instance_type": "g5.2xlarge",
        "capacity_type": "spot",
        "labels": {
          "node.kubernetes.io/instance-type": "g5.2xlarge",
          "karpenter.sh/capacity-type": "spot"
        }
      }
    }
  ],
  "scheduling": {
    "node_name": "ip-10-0-1-100.ec2.internal",
    "node_instance_type": "g5.2xlarge",
    "node_capacity_type": "spot",
    "node_labels": {"node.kubernetes.io/instance-type": "g5.2xlarge"},
    "nodes": [
      {
        "name": "ip-10-0-1-100.ec2.internal",
        "instance_type": "g5.2xlarge",
        "capacity_type": "spot",
        "labels": {"node.kubernetes.io/instance-type": "g5.2xlarge"},
        "pods": [{"name": "training-job-001-abc123", "phase": "Running"}]
      }
    ],
    "pod_phase": "Running",
    "pod_phases": {"Running": 1},
    "scheduled_pods": 1,
    "unscheduled_pods": 0,
    "unscheduled": [],
    "node_lookup_error": null
  },
  "pod_terminations": null,
  "pod_terminations_error": null
}
```

Each pod's `node` block is the same node record the `scheduling` block carries,
denormalized so a caller iterating pods does not have to join. It is `null` for
a pod that has not been scheduled; that pod then appears in
`scheduling.unscheduled` with the scheduler's reason. `scheduling` has the same
shape and meaning as on [Get Job](#get-job).

`pods` lists the pods that still exist. `pod_terminations` is the Job's
record of how each pod that did not simply succeed ended, including the pods
`pods` no longer lists, in the shape [Get Job](#get-job) describes. It is
`null` when the Job has no record or no longer exists. When the Job could not
be read, `pod_terminations_error` says why (for example
`Job read failed: 403 Forbidden`) and the pods are still listed.

Each entry of `status.containerStatuses` and `status.initContainerStatuses`
carries `name`, `ready`, `restartCount` and `image`, the container's current
`state` with that state's fields, and `lastState`:

| `state` | Fields |
|---------|--------|
| `running` | `startedAt` |
| `waiting` | `reason` (`ContainerCreating`, `ImagePullBackOff`, `CrashLoopBackOff`, …) and `message` |
| `terminated` | `exitCode`, `reason` (`Completed`, `Error`, `OOMKilled`, …), `signal`, `message`, `startedAt` and `finishedAt` |

`startedAt` and `finishedAt` are the container's own start and exit times,
read from the pod status (`state.terminated.startedAt` and
`state.terminated.finishedAt` in `kubectl get pod -o json`). The container
runtime sets both and Kubernetes keeps them to the second, so a short
container can show the same instant twice, and a container in an
[AWS Nitro Sandbox](NITRO_SANDBOXES.md) can show a `finishedAt` before its
`startedAt`. Use `finishedAt`
to order the container's exit against the Node and NodeClaim events on
[Get Job Events](#get-job-events): an event later than `finishedAt` happened
after the container exited, so it did not cause the exit. `signal` is the
signal number that ended the container when the runtime reports one, which is
rare (a SIGKILL usually shows only as `exitCode` 137). `message` is the
termination message: the contents of the container's `terminationMessagePath`
file, or the end of its log under `terminationMessagePolicy:
FallbackToLogsOnError`. The kubelet truncates it to 4096 bytes. Fields
Kubernetes did not set are `null`.

`lastState` is the container's previous termination, in the same shape as a
`terminated` state, when the kubelet has restarted it in place
(`restartCount` above 0, which a Job's pod reaches under `restartPolicy:
OnFailure`). It is `null` when the container has not restarted. A waiting
container reports neither `startedAt` nor `finishedAt`.

```json
{
  "name": "main",
  "ready": false,
  "restartCount": 0,
  "image": "pytorch/pytorch:2.15.0-cuda13.4-cudnn9-runtime",
  "state": "terminated",
  "exitCode": 1,
  "reason": "Error",
  "signal": null,
  "message": null,
  "startedAt": "2026-11-17T20:21:02+00:00",
  "finishedAt": "2026-11-17T20:25:46+00:00",
  "lastState": null
}
```

Timestamps are ISO 8601 with an explicit UTC offset (`+00:00`). They are the
same instants `kubectl` prints with a `Z` suffix.

A pod in the middle of an eviction is still listed while its grace period
runs, with `metadata.deletionTimestamp` set and, when a disruption is what is
deleting it, `status.disruptionTarget` carrying the Kubernetes
`DisruptionTarget` condition's `reason`, `message`, and `since`:

```json
"metadata": {"name": "training-job-001-abc123", "deletionTimestamp": "2026-11-15T10:00:05+00:00", "...": "..."},
"status": {
  "phase": "Running",
  "disruptionTarget": {
    "reason": "EvictionByEvictionAPI",
    "message": "Eviction API: evicting",
    "since": "2026-11-15T10:00:05+00:00"
  },
  "...": "..."
}
```

`EvictionByEvictionAPI` is how a Karpenter / EKS Auto Mode drain shows up
(other reasons: `PreemptionByScheduler`, `DeletionByTaintManager`,
`TerminationByKubelet`). The condition names the mechanism, not the cause
behind the node's departure; for that, read the Node and NodeClaim events on
[Get Job Events](#get-job-events). `disruptionTarget` is `null` when the
condition is absent or not `True`.

### Get Job Metrics

```http
GET /api/v1/jobs/{namespace}/{name}/metrics
```

Get resource usage metrics for a Job's pods (requires metrics-server).

**CLI:**

```bash
gco jobs metrics my-job --region us-east-1
gco jobs metrics training-job -n ml-jobs -r us-west-2
```

**Response:**

```json
{
  "cluster_id": "gco-cluster",
  "region": "us-east-1",
  "timestamp": "2024-01-15T10:30:00.512834+00:00",
  "job_name": "training-job-001",
  "namespace": "gco-jobs",
  "summary": {
    "total_cpu_millicores": 2500,
    "total_memory_bytes": 4294967296,
    "total_memory_mib": 4096.0,
    "pod_count": 1
  },
  "pods": [
    {
      "pod_name": "training-job-001-abc123",
      "containers": [
        {
          "name": "main",
          "cpu_millicores": 2500,
          "memory_bytes": 4294967296,
          "memory_mib": 4096.0
        }
      ]
    }
  ]
}
```

### Bulk Delete Jobs

```http
DELETE /api/v1/jobs
```

Bulk delete jobs based on filters.

**CLI:**

```bash
# Dry run (preview what would be deleted)
gco jobs bulk-delete --region us-east-1 --status completed --older-than-days 7

# Actually delete (use --execute)
gco jobs bulk-delete -r us-west-2 -n gco-jobs -s failed --execute -y

# Delete across all regions
gco jobs bulk-delete --all-regions --status failed --older-than-days 30 --execute
```

**Request Body:**

```json
{
  "namespace": "gco-jobs",
  "status": "completed",
  "older_than_days": 7,
  "label_selector": "app=test",
  "dry_run": true
}
```

| Field | Type | Description |
|-------|------|-------------|
| `namespace` | string | Filter by namespace |
| `status` | string | Filter by status: `pending`, `running`, `completed` or `failed` (`succeeded` is an alias of `completed`) |
| `older_than_days` | int | Delete jobs older than N days (1-365) |
| `label_selector` | string | Kubernetes label selector |
| `dry_run` | bool | If true, only return what would be deleted |

**Response:**

```json
{
  "cluster_id": "gco-cluster",
  "region": "us-east-1",
  "timestamp": "2024-01-15T10:30:00.512834+00:00",
  "dry_run": false,
  "total_matched": 5,
  "deleted_count": 5,
  "failed_count": 0,
  "jobs": [
    {"name": "old-job-1", "namespace": "gco-jobs"},
    {"name": "old-job-2", "namespace": "gco-jobs"}
  ],
  "failed": null
}
```

### Retry Job

```http
POST /api/v1/jobs/{namespace}/{name}/retry
```

Retry a failed job by creating a new job from its spec.
The new Job is named `<name>-retry-<UTC timestamp>`, with the original name shortened as needed to stay within Kubernetes' 63-character limit for Job names.
It copies the original's spec, labels and annotations and adds `gco.io/retry-of` and `gco.io/original-job`.
It leaves out the `suspend` flag, the `kubectl.kubernetes.io/last-applied-configuration` annotation, and the selector and `controller-uid`/`job-name` labels Kubernetes generated for the original Job (a Job with `manualSelector: true` keeps its own selector and labels).
It also leaves out the records the health monitor keeps about the original's pods: the `gco.aws/keep-warm-idle` annotation and `gco.aws/keep-warm-idle-open` label ([`keep_warm`](#get-job)) and the `gco.aws/pod-terminations` annotation ([`pod_terminations`](#get-job)), so the new Job starts with none.
It goes through the same manifest validation as a submission.

**CLI:**

```bash
gco jobs retry failed-job --region us-east-1
gco jobs retry training-job -n ml-jobs -r us-west-2 -y
```

**Response:**

```json
{
  "cluster_id": "gco-cluster",
  "region": "us-east-1",
  "timestamp": "2024-01-15T10:30:00.512834+00:00",
  "original_job": "failed-job-001",
  "new_job": "failed-job-001-retry-20240115103000",
  "namespace": "gco-jobs",
  "success": true,
  "message": "Job retry created successfully",
  "errors": []
}
```

---

## Job Queue (DynamoDB-backed)

The job queue provides centralized job submission with region targeting. Jobs are stored in DynamoDB and picked up by regional manifest processors, enabling:

- Global job submission from any region
- Centralized job tracking and status updates
- Priority-based job scheduling
- Job history and audit trail, kept for a set time after each job finishes ([Queue Record Retention](#queue-record-retention))

### Submit to Queue

```http
POST /api/v1/queue/jobs
```

Submit a job to the global queue for regional pickup.

**CLI:**

```bash
# Submit job targeting us-east-1
gco queue submit job.yaml --region us-east-1

# Submit with priority
gco queue submit job.yaml -r us-west-2 --priority 50

# Submit with labels
gco queue submit job.yaml -r us-east-1 -l team=ml -l project=training

# Submit with a spot price gate (dispatch only at or below $0.50/hour)
gco queue submit job.yaml -r us-east-1 --max-spot-price 0.50 --spot-instance-type g5.xlarge
```

**Request Body:**

```json
{
  "manifest": {
    "apiVersion": "batch/v1",
    "kind": "Job",
    "metadata": {"name": "my-training-job"},
    "spec": {
      "template": {
        "spec": {
          "containers": [{"name": "train", "image": "pytorch/pytorch:2.15.0-cuda13.4-cudnn9-runtime"}],
          "restartPolicy": "Never"
        }
      }
    }
  },
  "target_region": "us-east-1",
  "namespace": "gco-jobs",
  "priority": 10,
  "labels": {"team": "ml"},
  "max_spot_price": 0.5,
  "spot_instance_type": "g5.xlarge"
}
```

`max_spot_price` (USD/hour) and `spot_instance_type` are optional and must be provided together.
When set, the target region's queue worker holds the job in `queued` until the instance type's lowest current spot price across the region's Availability Zones drops to or below the cap; the job record then carries `spot_gate_checked_at` / `spot_gate_observed_price` so `GET /api/v1/queue/jobs/{job_id}` shows why a gated job is waiting.
Gated jobs wait indefinitely (cancel with `DELETE /api/v1/queue/jobs/{job_id}`) and never block other queued work.
See [COST_MONITORING.md](COST_MONITORING.md#spot-price-aware-scheduling).

**Idempotency:** an optional `Idempotency-Key` header (1-128 characters from `A-Z`, `a-z`, `0-9` and `._~:/+=-`) makes the request safe to repeat.
The job ID derives from the key, so repeating an identical request answers `200` with the existing job and the message `Idempotent job replay`, and a different request with the same key answers `409`.
The key holds only while the job's queue record exists: a finished job's record expires `manifest_processor.central_queue_record_retention_days` (90 by default) after the job finishes, and the same key then submits a new job.
See [Queue Record Retention](#queue-record-retention).

**Response:**

```json
{
  "timestamp": "2024-01-15T10:30:00.512834+00:00",
  "message": "Job queued successfully",
  "job": {
    "job_id": "abc123-def456-ghi789",
    "job_name": "my-training-job",
    "target_region": "us-east-1",
    "namespace": "gco-jobs",
    "status": "queued",
    "priority": 10,
    "submitted_at": "2024-01-15T10:30:00.498211Z"
  }
}
```

### List Queued Jobs

```http
GET /api/v1/queue/jobs
```

List one page of jobs in the global queue, with optional filters.

Jobs come in no particular order: DynamoDB scan order, which is neither
newest first nor by priority, and is not sorted within a page either. To read
every match, repeat the request with `cursor` set to the previous page's
`next_cursor` until it is `null`, then sort the collected jobs if you need an
order.

**CLI:**

```bash
# List all queued jobs
gco queue list

# Filter by region and status
gco queue list --region us-east-1 --status queued

# Filter by status only
gco queue list -s running
# Read the next page with the cursor the previous page printed
gco queue list -s running --cursor CURSOR_FROM_THE_PREVIOUS_PAGE
```

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `target_region` | string | Filter by target region |
| `status` | string | Filter by status (queued, claimed, applying, pending, running, succeeded, failed, cancelled) |
| `namespace` | string | Filter by namespace |
| `limit` | int | Maximum results, 1-1000 (default: 100) |
| `cursor` | string | The previous page's `next_cursor`. It is bound to the filters it was issued with; another combination answers `422` |

**Response:**

```json
{
  "timestamp": "2024-01-15T10:30:00.512834+00:00",
  "count": 5,
  "jobs": [
    {
      "job_id": "abc123-def456",
      "job_name": "training-job-1",
      "target_region": "us-east-1",
      "namespace": "gco-jobs",
      "status": "queued",
      "priority": 10,
      "submitted_at": "2024-01-15T10:00:00.274913Z"
    }
  ],
  "next_cursor": null,
  "partial": false
}
```

`next_cursor` is `null` on the last page. `partial` is `true` when this page's
scan used up its 20,000-item evaluation budget with more of the table still
unread, so the page can hold fewer than `limit` jobs; `next_cursor` then
continues the listing.

### Get Queued Job

```http
GET /api/v1/queue/jobs/{job_id}
```

Get details of a specific queued job including full status history.

**CLI:**

```bash
gco queue get abc123-def456
gco queue get abc123-def456 --region us-east-1
```

**Response:**

```json
{
  "timestamp": "2024-01-15T10:30:00.512834+00:00",
  "job": {
    "job_id": "abc123-def456",
    "job_name": "training-job-1",
    "target_region": "us-east-1",
    "namespace": "gco-jobs",
    "status": "running",
    "priority": 10,
    "manifest": {"apiVersion": "batch/v1", "...": "..."},
    "labels": {"team": "ml"},
    "submitted_at": "2024-01-15T10:00:00.274913Z",
    "claimed_by": "us-east-1/0b6c2f9e-4d1a-4e7b-9a3c-5f8e2d1b7c40/8f14e45fceea4c1f9d6a2b7e3c5d9a01",
    "claimed_at": "2024-01-15T10:00:05.103842Z",
    "k8s_job_uid": "k8s-uid-123",
    "status_history": [
      {"status": "queued", "timestamp": "2024-01-15T10:00:00.274913Z", "message": "Job submitted"},
      {"status": "claimed", "timestamp": "2024-01-15T10:00:05.103842Z", "message": "Claimed by us-east-1/0b6c2f9e-4d1a-4e7b-9a3c-5f8e2d1b7c40/8f14e45fceea4c1f9d6a2b7e3c5d9a01"},
      {"status": "applying", "timestamp": "2024-01-15T10:00:06.007531Z"},
      {"status": "pending", "timestamp": "2024-01-15T10:00:07.315629Z"},
      {"status": "running", "timestamp": "2024-01-15T10:00:10.861004Z"}
    ]
  }
}
```

### Cancel Queued Job

```http
DELETE /api/v1/queue/jobs/{job_id}
```

Cancel a queued job. Only a job still in `queued` status can be cancelled; once a
region has claimed it (`claimed`, `applying`, `pending`, `running`, or a final
status) the call answers `409`, as it does for an unknown job ID.

**CLI:**

```bash
gco queue cancel abc123-def456
gco queue cancel abc123-def456 --reason "No longer needed"
```

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `reason` | string | Optional cancellation reason |

**Response:**

```json
{
  "timestamp": "2024-01-15T10:30:00.512834+00:00",
  "message": "Job 'abc123-def456' cancelled successfully"
}
```

### Queue Statistics

```http
GET /api/v1/queue/stats
```

Get job queue statistics grouped by region and status.

**CLI:**

```bash
gco queue stats
```

**Response:**

```json
{
  "timestamp": "2024-01-15T10:30:00.512834+00:00",
  "summary": {
    "total_jobs": 150,
    "total_queued": 10,
    "total_running": 25
  },
  "by_region": {
    "us-east-1": {
      "queued": 5,
      "running": 15,
      "succeeded": 50,
      "failed": 3
    },
    "us-west-2": {
      "queued": 5,
      "running": 10,
      "succeeded": 40,
      "failed": 2
    }
  }
}
```

Finished jobs count here only until their records expire ([Queue Record Retention](#queue-record-retention)).

### Queue Record Retention

A queue record keeps the job's manifest and status history in the `<project>-jobs` DynamoDB table.
Queued, claimed, applying, pending and running records never expire.
When a job finishes (`succeeded`, `failed` or `cancelled`), the write that finishes its record also sets the record's `ttl`, its expiry: the finish time plus `manifest_processor.central_queue_record_retention_days` in `cdk.json` (90 days by default, from 1 to 3650; see [CUSTOMIZATION.md](CUSTOMIZATION.md#request-size-and-central-queue-worker)).
DynamoDB's [time to live](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/TTL.html) deletes the record within a few days after that, and until then it still appears in `GET /api/v1/queue/jobs`, `GET /api/v1/queue/jobs/{job_id}` and `GET /api/v1/queue/stats`.
Once it is deleted, `GET /api/v1/queue/jobs/{job_id}` answers `404`, and the job's `Idempotency-Key` submits a new job.
Records that finished before this expiry existed get one from each Region's queue worker: their finish time plus the retention, but never less than 7 days after the worker writes it.

---

## Cost Reporting

Region-scoped cost reporting backed by [OpenCost](https://opencost.io/) and the central cost report bucket.
Each region's manifest API answers for its own cluster, so pin the request to a region (`gco costs report ... --region REGION` uses the regional API bridge) or accept the nearest healthy region through the global API — the response names the region that answered.
Cross-region aggregation lives in [Athena](https://docs.aws.amazon.com/athena/latest/ug/what-is.html) via `gco costs k8s`; see [COST_MONITORING.md](COST_MONITORING.md).

### Cost Monitoring Status

```http
GET /api/v1/cost/status
```

**CLI:**

```bash
gco costs report status -r us-east-1
```

**Response:**

```json
{
  "service": "cost-monitor",
  "region": "us-east-1",
  "cluster": "gco-us-east-1",
  "bucket": "gco-monitoring-costreportbucketea8cce7a-1a2b3c4d5e6f",
  "report_interval_minutes": 60,
  "opencost_healthy": true,
  "opencost_returning_data": true,
  "allocation_names": ["__idle__", "gco-jobs", "gco-system", "monitoring"],
  "last_scheduled_report": {
    "s3_key": "reports/region=us-east-1/date=2026-07-26/allocation-20260726T090000Z-20260726T100000Z.parquet",
    "row_count": 9,
    "total_cost": 1.4137,
    "window_start": "2026-07-26T09:00:00+00:00",
    "window_end": "2026-07-26T10:00:00+00:00"
  },
  "last_error": null,
  "timestamp": "2026-07-26T10:42:00.512834+00:00"
}
```

`opencost_returning_data` performs a live allocation probe — release validation gates on it, so a healthy-but-empty OpenCost (for example, a broken [Prometheus](https://prometheus.io/docs/introduction/overview/) scrape) is surfaced here rather than silently producing empty reports.

### List Cost Reports

```http
GET /api/v1/cost/reports?adhoc=false&limit=50
```

List this region's most recent report objects, newest first. `adhoc=true` lists user-requested reports instead of the scheduled ones.

**CLI:**

```bash
gco costs report list -r us-east-1 --limit 50
```

**Response:**

```json
{
  "timestamp": "2026-07-26T10:42:00.512834+00:00",
  "region": "us-east-1",
  "bucket": "gco-monitoring-costreportbucketea8cce7a-1a2b3c4d5e6f",
  "count": 1,
  "reports": [
    {
      "key": "reports/region=us-east-1/date=2026-07-26/allocation-20260726T090000Z-20260726T100000Z.parquet",
      "size_bytes": 6212,
      "last_modified": "2026-07-26T10:00:04+00:00"
    }
  ]
}
```

### Generate Ad-hoc Cost Report

```http
POST /api/v1/cost/reports
```

Generate one allocation report for the trailing window now.
Ad-hoc reports land under the `adhoc/` prefix — deliberately outside the scheduled `reports/` prefix Athena aggregates, so an overlapping window can never double-count.

**CLI:**

```bash
gco costs report generate -r us-east-1 --window-hours 48
```

**Request Body:**

```json
{
  "window_hours": 24,
  "include_rows": false
}
```

**Response (201):**

```json
{
  "timestamp": "2026-07-26T10:42:05.512834+00:00",
  "region": "us-east-1",
  "bucket": "gco-monitoring-costreportbucketea8cce7a-1a2b3c4d5e6f",
  "report": {
    "s3_key": "adhoc/region=us-east-1/date=2026-07-26/allocation-20260725T104200Z-20260726T104200Z-1a2b3c4d.parquet",
    "row_count": 9,
    "total_cost": 33.92,
    "window_start": "2026-07-25T10:42:00+00:00",
    "window_end": "2026-07-26T10:42:00+00:00"
  }
}
```

With `"include_rows": true` the response also carries the normalized per-namespace allocation rows.
Errors map cleanly: `503` when OpenCost is unreachable (or cost monitoring is disabled in this region), `502` when the S3 write fails, `422` for an invalid window.

---

## Slurm

Region-scoped access to a region's Slurm cluster(s): the [Slinky](https://slinky.schedmd.com/) cluster deployed on the EKS cluster when `helm.slurm.enabled` is on ([SLURM_OPERATOR.md](SLURM_OPERATOR.md)), the [AWS PCS](https://docs.aws.amazon.com/pcs/latest/userguide/what-is-service.html) cluster GCO manages or connects to when `pcs.enabled` is on ([PCS.md](PCS.md)), or both.
Each region's manifest API proxies these routes to the backend's slurmrestd with a credential it holds and callers never see: for Slinky, a JWT the slurm-operator mints into a Kubernetes Secret and rotates (`post-helm-slurm-api-access.yaml`), sent as Slurm's own user;
for PCS, a short-lived JWT the API mints from the cluster's signing key in Secrets Manager for the fixed `pcs.identity` (PCS does not impersonate users).
The submitting caller's identity is stamped into every job's `comment` as `gco:<caller>` so accounting can attribute it: the API Gateway proxies forward the SigV4 principal's ARN (`requestContext.identity.userArn`) as `x-gco-caller`, a header callers cannot set themselves (the proxy's allowlist drops it), and `gco-api` is recorded when no principal is known.
Pin requests to a region (`-r REGION` on the CLI); a region deployed without Slurm answers every route with `404` and the enablement remedy, an unreachable slurmrestd or a missing credential with `503`.
Cluster design, partitions, autoscaling and the interactive `gco slurm shell` are covered in [SLURM_OPERATOR.md](SLURM_OPERATOR.md) and [PCS.md](PCS.md).

### Slurm Backends

```http
GET /api/v1/slurm/backends
```

**CLI:**

```bash
gco slurm backends -r us-east-1
```

**Response:**

```json
{
  "timestamp": "2026-10-27T23:40:00.512834+00:00",
  "backends": [
    {
      "name": "slinky",
      "kind": "slinky",
      "description": "Slinky slurm-operator cluster on the regional EKS cluster",
      "endpoint": "http://slinky-slurm-restapi.gco-jobs.svc.cluster.local:6820",
      "restapi_service": "slinky-slurm-restapi.gco-jobs",
      "login": {"kind": "pod", "namespace": "gco-jobs", "deployment": "slinky-slurm-login-gco"},
      "default_partition": null,
      "working_directory": "/home/slurm"
    },
    {
      "name": "pcs",
      "kind": "pcs",
      "description": "AWS Parallel Computing Service cluster in the regional VPC",
      "cluster_id": "pcs_0123456789abcdef",
      "cluster_name": "gco-pcs",
      "cluster_arn": "arn:aws:pcs:us-east-1:123456789012:cluster/pcs_0123456789abcdef",
      "status": "ACTIVE",
      "size": "SMALL",
      "slurm_version": "26.05",
      "rest_mode": "STANDARD",
      "accounting_mode": "STANDARD",
      "controller": "10.0.1.5:6817",
      "endpoint": "http://10.0.1.5:6820",
      "identity": {"name": "ec2-user", "uid": 1000, "gid": 1000},
      "login": {"kind": "ssm", "cluster_id": "pcs_0123456789abcdef"},
      "default_partition": "gco",
      "working_directory": "/home/ec2-user"
    }
  ],
  "default": null,
  "selection_required": true
}
```

Answers `200` with an empty `backends` list when no Slurm backend is deployed in the region, so a client can tell "Slurm is off here" from "the API is down" without parsing a `404`.
`default` names the one backend when exactly one is enabled (then every other route may leave `backend` out) and `selection_required` is `true` when both are, in which case every other route without `?backend=` answers `400`; an unknown value answers `400` too, and a backend that is not enabled in the region `404` with the remedy.
Each entry's facts are best-effort: a backend whose discovery fails still appears, with the failure in `error` instead of its facts, so one broken backend never hides the other.
Responses from the other routes carry `"backend": "<name>"` next to `timestamp` so a caller can see which cluster answered.

### Slurm Status

```http
GET /api/v1/slurm/status
```

**CLI:**

```bash
gco slurm status -r us-east-1
```

**Response:**

```json
{
  "timestamp": "2026-10-27T23:40:00.512834+00:00",
  "enabled": true,
  "controller": [
    {"hostname": "slinky-slurm-controller-0", "responding": true, "latency_us": 412, "mode": "primary"}
  ],
  "partitions": [
    {"name": "cpu", "state": ["UP", "DEFAULT"], "default": true, "total_nodes": 2, "node_names": "cpu-[0-1]", "max_time_minutes": 1440, "total_cpus": 8},
    {"name": "gpu", "state": ["UP"], "default": false, "total_nodes": 0, "node_names": "", "max_time_minutes": 1440, "total_cpus": 0}
  ],
  "nodes": {"total": 3, "by_state": {"IDLE": 2}, "scaled_in": 1},
  "jobs": {"total": 1, "by_state": {"RUNNING": 1}},
  "api_version": "v0.0.44"
}
```

`GET /api/v1/slurm/partitions` and `GET /api/v1/slurm/nodes` return the same partition and node summaries on their own (`nodes` accepts `?partition=NAME`).
A GPU partition with `total_nodes: 0` is normal when it autoscales from zero: the first pending job makes KEDA scale the NodeSet up.
A worker whose pod was scaled away keeps its record in slurmctld as `DOWN+DRAIN` with the operator's reason until the next scale-up re-registers it; such nodes carry `"scaled_in": true`, are counted separately in `status`, and are not a fault (the `SlurmNodesDown` alert ignores them).

### Submit a Batch Job

```http
POST /api/v1/slurm/jobs
```

The `sbatch` equivalent.
The script must start with an interpreter line and stay under 64 KiB; anything larger belongs in a container image or on the shared filesystem (`/home` is the cluster's EFS claim, `/scratch` the FSx for Lustre claim when enabled).

**CLI:**

```bash
gco slurm submit train.sbatch -r us-east-1 --partition gpu --nodes 2 --gpus-per-node 8 --time 04:00:00
```

**Request Body:**

```json
{
  "script": "#!/bin/bash\n#SBATCH --job-name=train\nsrun python train.py\n",
  "name": "train",
  "partition": "gpu",
  "nodes": 2,
  "tasks": 16,
  "cpus_per_task": 6,
  "gpus_per_node": 8,
  "memory_mb": 1048576,
  "time_limit": "04:00:00",
  "working_directory": "/home/slurm/train",
  "environment": {"OMP_NUM_THREADS": "6"},
  "comment": "nightly run",
  "exclusive": true
}
```

Only `script` is required; `name` defaults to `gco-job`, `nodes`/`tasks`/`cpus_per_task` to 1, `working_directory` to `/tmp`.
`time_limit` takes Slurm's forms (`90`, `HH:MM:SS`, `D-HH:MM:SS`, `UNLIMITED`), `gpus_per_node` becomes `--gpus-per-node` (`gres/gpu:N`), `exclusive` requests whole nodes.

**Response (201):**

```json
{
  "timestamp": "2026-10-27T23:41:00.512834+00:00",
  "job_id": 42,
  "step_id": "batch",
  "name": "train",
  "partition": "gpu",
  "submitted_by": "arn:aws:sts::123456789012:assumed-role/Admin/alice",
  "message": ""
}
```

Slurm's own rejections (an unknown partition, a request a partition's limits refuse) come back as `400` with slurmrestd's description; `422` is the API's own validation.

### Queue, Job and Cancel

```http
GET /api/v1/slurm/jobs?state=PENDING&partition=gpu&name=train&limit=200
GET /api/v1/slurm/jobs/{job_id}
DELETE /api/v1/slurm/jobs/{job_id}?signal=SIGTERM
```

The queue is slurmctld's live view: pending and running jobs plus jobs finished within `MinJobAge` (anything older is in [accounting](#accounting-history)).
Each job summary carries `job_id`, `name`, `user`, `account`, `partition`, `state` (a list, as Slurm reports flags such as `["PENDING", "COMPLETING"]`), `state_reason`, `nodes`, `node_count`, `cpus`, `tres_requested`/`tres_allocated`, epoch `submit_time`/`start_time`/`end_time`, `time_limit_minutes`, `exit_code`, `comment`, `working_directory`, `standard_output` and `standard_error`.
`GET /api/v1/slurm/jobs/{job_id}` returns one job under `job` with `source: slurmctld`; once slurmctld has forgotten a finished job (`MinJobAge`, ten minutes) the same summary comes from the accounting record with `source: slurmdbd` and the expanded output paths, so `gco slurm job` and `gco slurm output` keep working for finished jobs; `404` only when neither daemon knows the id.
On a cluster without accounting slurmctld is the only record, so a job it has forgotten is a `404` whose detail says the cluster runs without accounting.
`DELETE` cancels (`scancel`), optionally with a named signal, and answers `{"job_id": 42, "cancelled": true}`.

**CLI:**

```bash
gco slurm queue -r us-east-1 --state PENDING
gco slurm job 42 -r us-east-1
gco slurm cancel 42 -r us-east-1
```

### Accounting History

```http
GET /api/v1/slurm/accounting/jobs?start=2026-10-01T00:00:00&end=now&user=slurm&partition=gpu&state=COMPLETED,FAILED&job_name=train&limit=200
```

The `sacct` equivalent, answered by slurmdbd (enabled by default with `helm.slurm.accounting`).
It returns only the records slurmdbd still keeps: by default, jobs that ended in the last 12 months on the Slinky cluster (`PurgeJobAfter`, see [Accounting](SLURM_OPERATOR.md#accounting)) and in the last 30 days on the AWS PCS backend (`pcs.managed.accounting.purge_days`).
Every filter is optional; `start`/`end` take Slurm's time forms.
Each row carries `job_id`, `name`, `user`, `account`, `partition`, `cluster`, `state`, `state_reason`, `nodes`, epoch `submit_time`/`start_time`/`end_time`, `elapsed_seconds`, `time_limit_minutes`, `exit_code`, `tres_allocated` and the `comment` the submit stamped (`gco:<caller> ...`).
With accounting disabled slurmrestd serves no `/slurmdb/` paths (the Slinky operator starts it with only `openapi/slurmctld`), and the route answers `404` with a detail that names the setting to turn on (`helm.slurm.accounting.enabled` or `pcs.managed.accounting.enabled`).
With accounting on but slurmdbd unreachable, slurmrestd's "unable to contact slurmdbd" surfaces as `502`.

**CLI:**

```bash
gco slurm accounting -r us-east-1 --since 7d --state COMPLETED
```

---

## Job Templates

Templates allow you to define reusable job configurations with parameter substitution.

A parameter replaces each `{{name}}` placeholder inside a string of the
manifest (a value or a mapping key) as plain text, in one pass: quotes and
backslashes in the value stay as written, a placeholder inside a value is not
expanded, and a value cannot add structure to the manifest. Placeholders go
inside strings (`"image": "{{image}}"`, `["python", "-c", "{{code}}"]`), and the
result is always a string, which Kubernetes accepts for quantities such as
`"{{gpu_count}}"`. A placeholder with no parameter is left as written.

### List Templates

```http
GET /api/v1/templates
```

**CLI:**

```bash
gco templates list
```

### Create Template

```http
POST /api/v1/templates
```

**CLI:**

```bash
# Create from manifest file
gco templates create job.yaml --name gpu-training-template -d "GPU training template"

# With default parameters
gco templates create job.yaml -n my-template -p image=pytorch/pytorch:2.15.0-cuda13.4-cudnn9-runtime -p gpus=4
```

**Request Body:**

```json
{
  "name": "gpu-training-template",
  "description": "Template for GPU training jobs",
  "manifest": {
    "apiVersion": "batch/v1",
    "kind": "Job",
    "metadata": {"name": "{{name}}"},
    "spec": {
      "template": {
        "spec": {
          "containers": [{
            "name": "train",
            "image": "{{image}}",
            "resources": {
              "limits": {"nvidia.com/gpu": "{{gpu_count}}"}
            }
          }],
          "restartPolicy": "Never"
        }
      }
    }
  },
  "parameters": {
    "image": "pytorch/pytorch:2.15.0-cuda13.4-cudnn9-runtime",
    "gpu_count": "1"
  }
}
```

### Create Job from Template

```http
POST /api/v1/jobs/from-template/{name}
```

**CLI:**

```bash
# Create job from template
gco templates run gpu-training-template --name my-job --region us-east-1

# With parameter overrides
gco templates run gpu-template -n my-job -r us-east-1 -p image=custom:v1 -p gpus=8
```

**Request Body:**

```json
{
  "name": "my-training-job",
  "namespace": "gco-jobs",
  "parameters": {
    "image": "my-custom-image:v1",
    "gpu_count": "4"
  }
}
```

**Response:**

```json
{
  "cluster_id": "gco-cluster",
  "region": "us-east-1",
  "timestamp": "2024-01-15T10:30:00.512834+00:00",
  "template": "gpu-training-template",
  "job_name": "my-training-job",
  "namespace": "gco-jobs",
  "success": true,
  "parameters_applied": {
    "name": "my-training-job",
    "image": "my-custom-image:v1",
    "gpu_count": "4"
  },
  "errors": []
}
```

---

## Webhooks

Webhooks allow you to receive notifications when job events occur. The webhook dispatcher monitors Kubernetes jobs for status changes and sends HTTP POST requests to registered webhook endpoints.

### Webhook Delivery

When a job event occurs (started, completed, or failed), the webhook dispatcher:

1. Detects the job status transition
2. Queries matching webhooks from DynamoDB based on event type and namespace
3. Sends HTTP POST requests to all matching webhook URLs
4. Retries a delivery that failed with a 5xx status, a timeout, or a connection
   error, with exponential backoff, for at most 3 attempts in total (see
   [Retry Behavior](#retry-behavior))

Each attempt has 30 seconds to connect, send the payload, and receive the
response status line and headers. Only the status code counts: the dispatcher
never reads the response body, so a receiver should not rely on the
dispatcher reading anything it sends back.

The URL must use HTTPS, and every address its host resolves to must be
globally routable unicast; registration and delivery both check this. Each
attempt then connects to one of those addresses, in turn, using only the
addresses the cluster has a route to. GCO's clusters are IPv4, so a host's
IPv6 (AAAA) addresses are skipped, and a host that resolves only to IPv6
addresses is refused with that reason.

The dispatcher runs inside the health-monitor, which has two replicas for
availability. Only one of them delivers at a time: the replicas elect a
deliverer through the pre-created `gco-health-monitor-webhooks` Lease in
`gco-system`, the standby re-checks the Lease every few seconds, and a replica
that wins it re-seeds its view of current job states before delivering. Each
transition is therefore delivered at most once; during a failover (bounded by
the 90-second lease duration) transitions may be dropped, never duplicated, so
webhook consumers see one POST per event, not one per replica. A deliverer
that shuts down cleanly (a rollout or scale-down) hands the Lease back, so the
standby takes over on its next check; after a crash the standby takes over
once the Lease has gone unrenewed for the 90-second lease duration.

The deliverer lists the Jobs once and then watches for changes from that
point, resuming each watch request where the previous one stopped. Nothing is
delivered until that first list succeeds; a failed list or watch is retried
with backoff (1 second, doubling to at most 60 seconds). If the API server no
longer holds the watch history (HTTP 410 Gone), the dispatcher lists the Jobs
again and sends the transitions that happened in the gap, such as a Job that
completed while the watch was down.

### Webhook Payload Format

All webhook deliveries use the following JSON payload format:

```json
{
  "event": "job.completed",
  "timestamp": "2024-01-15T12:00:00.381502Z",
  "cluster_id": "gco-cluster-us-east-1",
  "region": "us-east-1",
  "job": {
    "name": "my-training-job",
    "namespace": "gco-jobs",
    "uid": "abc-123-def-456",
    "labels": {"app": "ml-training", "team": "data-science"},
    "status": "succeeded",
    "start_time": "2024-01-15T11:55:00+00:00",
    "completion_time": "2024-01-15T12:00:00+00:00",
    "active": 0,
    "succeeded": 1,
    "failed": 0
  }
}
```

### Webhook Headers

Each webhook request includes the following headers:

| Header | Description |
|--------|-------------|
| `Content-Type` | `application/json` |
| `User-Agent` | `GCO-Webhook/<cluster-id>` |
| `X-GCO-Event` | Event type (e.g., `job.completed`) |
| `X-GCO-Cluster` | Cluster ID |
| `X-GCO-Region` | AWS region |
| `X-GCO-Signature` | HMAC-SHA256 signature (if secret configured) |

### HMAC Signature Verification

When a webhook has a secret configured, the payload is signed using HMAC-SHA256. The signature is included in the `X-GCO-Signature` header as `sha256=<hex_digest>`.

To verify the signature in your webhook handler:

```python
import hmac
import hashlib


def verify_signature(payload: bytes, signature: str, secret: str) -> bool:
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={expected}", signature)
```

### Retry Behavior

Each webhook gets at most 3 delivery attempts: the first request and up to 2
retries.

- **2xx**: Delivered; no further attempts.
- **5xx errors, timeouts, and connection errors**: Retried after 5 seconds,
  then after 10 seconds. A delivery whose third attempt fails is given up.
- **Other statuses (3xx, 4xx)**: Not retried. Redirects are not followed.
- **Timeouts**: Each attempt has 30 seconds, from connecting to receiving the
  response status and headers.

### List Webhooks

```http
GET /api/v1/webhooks
```

**CLI:**

```bash
gco webhooks list
gco webhooks list --namespace gco-jobs
```

### Register Webhook

```http
POST /api/v1/webhooks
```

**CLI:**

```bash
# Register webhook for job events
gco webhooks create --url https://example.com/webhook -e job.completed -e job.failed

# Filter by namespace
gco webhooks create -u https://slack.com/webhook -e job.failed -n gco-jobs

# With HMAC secret for signature verification
gco webhooks create -u https://example.com/webhook -e job.completed --secret my-secret-key
```

**Request Body:**

```json
{
  "url": "https://example.com/webhook",
  "events": ["job.completed", "job.failed", "job.started"],
  "namespace": "gco-jobs",
  "secret": "optional-hmac-secret"
}
```

**Available Events:**

- `job.started` - Job started running (transitioned from pending to running)
- `job.completed` - Job completed successfully
- `job.failed` - Job failed (Kubernetes set the Job's `Failed` condition, for example after `backoffLimit` pod failures; a failed pod that the Job retries does not fire it)

**Response:**

```json
{
  "timestamp": "2024-01-15T10:30:00.512834+00:00",
  "message": "Webhook registered successfully",
  "webhook": {
    "id": "abc12345",
    "url": "https://example.com/webhook",
    "events": ["job.completed", "job.failed"],
    "namespace": "gco-jobs",
    "created_at": "2024-01-15T10:30:00.498211Z"
  }
}
```

### Delete Webhook

```http
DELETE /api/v1/webhooks/{id}
```

**CLI:**

```bash
gco webhooks delete abc12345
gco webhooks delete abc12345 -y  # Skip confirmation
```

---

## Inference API

The inference proxy sits in front of every endpoint deployed by
`gco inference deploy`. It exists so callers reach models through the same
IAM-authenticated edge as the control plane: the proxy resolves the endpoint
name against the DynamoDB endpoint store, then forwards the request to that
endpoint's in-cluster Service. Callers never address a pod, Service, or model
container directly, and cannot supply an upstream host.

For deploying and managing endpoints, see the
[Inference Guide](INFERENCE.md); this section covers only the request surface.

### Invoking an Endpoint

```http
GET|HEAD|POST /inference/{endpoint_name}
GET|HEAD|POST /inference/{endpoint_name}/{upstream_path}
```

`{endpoint_name}` must be a valid Kubernetes DNS label; anything else returns
`404`. Because most model servers expose an OpenAI-compatible surface, the
common call is a `POST` to `v1/chat/completions`:

```bash
export API_GATEWAY_ENDPOINT=<API_GATEWAY_ENDPOINT>
export API_REGION=us-east-2   # the Region in API_GATEWAY_ENDPOINT

awscurl --service execute-api --region "$API_REGION" \
  -X POST \
  -H "Content-Type: application/json" \
  -d '{
        "model": "Qwen/Qwen2.5-1.5B-Instruct",
        "messages": [{"role": "user", "content": "Hello"}]
      }' \
  "https://$API_GATEWAY_ENDPOINT/inference/my-llm/v1/chat/completions"
```

`model` is the name the server answers to, which is the model it serves (for
example the endpoint's `MODEL`) rather than the endpoint name; `v1/models`
lists it. List the models a running endpoint serves:

```bash
awscurl --service execute-api --region "$API_REGION" \
  "https://$API_GATEWAY_ENDPOINT/inference/my-llm/v1/models"
```

Only `Accept`, `Accept-Encoding`, `Cache-Control`, `Content-Encoding`,
`Content-Type`, `Idempotency-Key`, `If-Match`, `If-None-Match`, `Prefer`,
`Range`, `User-Agent`, and `X-Request-Id` are forwarded upstream. Hop-by-hop
headers and anything else a caller sends are dropped, so a model server never
sees caller-supplied auth or routing headers. The proxy adds no
`Accept-Encoding` of its own: it relays the model's bytes unchanged, so only an
encoding the caller asked for can shape the response. While
[tracing](MONITORING.md#distributed-tracing) is enabled it adds one header, its
own W3C `traceparent`.

The proxy reaches the endpoint's Service at
`https://<service>.gco-inference.svc.cluster.local:8443`, the model pod's TLS
sidecar, and verifies its certificate against the cluster's internal CA; see
[Model Endpoint TLS](INFERENCE.md#model-endpoint-tls).

### Allowed Upstream Paths

`{upstream_path}` is matched against an allowlist rather than passed through, so
a caller cannot reach a model server's administrative surface. Requests outside
the allowlist are rejected before any upstream connection is made.

| Pattern | Examples |
|---------|----------|
| `v1/models` and `v1/models/{model}` | `v1/models`, `v1/models/my-llm` |
| `v1/chat/completions`, `v1/completions`, `v1/embeddings`, `v1/responses` | OpenAI-compatible generation calls |
| `v1/systemone` (`POST`) | vLLM's structured decisions API (v0.32.0+); see [INFERENCE.md → Structured decisions](INFERENCE.md#structured-decisions-v1systemone) |
| `v1/decisions` (`POST`) | vLLM's implementation of OpenAI's Decisions API (v0.33.0+); see [INFERENCE.md → The OpenAI Decisions API](INFERENCE.md#the-openai-decisions-api-v1decisions) |
| `generate` (`POST`) | SGLang's native generation API; streaming is the `stream` body flag on the same path |
| `server_info` (`GET`/`HEAD`) | SGLang's read-only identity document — the launcher arguments the running server resolved, which is how `gco inference models` reads the exact `model_path` and `revision` |
| `v2/models/...` with optional `config`, `infer`, `ready`, `stats` | `v2/models/my-llm/infer` (Triton) |
| The endpoint's own configured health path | as recorded on the endpoint |

The path segments `admin`, `debug`, `docs`, `instances`, `metrics`, and
`openapi.json` are rejected outright, as are `.` and `..` segments. A request to
an unlisted path returns `404`.

### Streaming, Timeouts, and Failure Codes

Responses stream back to the caller unbuffered, so server-sent-event token
streams work end to end. At the edge this is why `/inference/*` is served by a
response-streaming Lambda rather than the buffered proxy used for `/api/v1/*`,
and why the WAF body-size limit that applies elsewhere is not applied to
`/inference/*`.

Upstream timeouts are bounded and configurable through environment variables on
the inference-proxy deployment:

| Setting | Default | Bounds |
|---------|---------|--------|
| `INFERENCE_PROXY_CONNECT_TIMEOUT_SECONDS` | 5 | 0.1–30 |
| `INFERENCE_PROXY_READ_TIMEOUT_SECONDS` | 300 | 1–900 |
| `INFERENCE_PROXY_WRITE_TIMEOUT_SECONDS` | 30 | 1–300 |
| `INFERENCE_PROXY_POOL_TIMEOUT_SECONDS` | 5 | 0.1–30 |

| Status | Meaning |
|--------|---------|
| `404` | Unknown endpoint name, invalid DNS label, a path outside the allowlist, or an endpoint that does not run in this Region (the detail names the Regions that run it; see [Requests That Name No Region](INFERENCE.md#requests-that-name-no-region)) |
| `400` | Path contained `.` or `..` segments |
| `502` | The upstream endpoint could not be reached, its certificate did not verify against the internal CA, or the proxy's CA bundle is missing |
| `503` | The endpoint record exists but its spec is unusable |
| `504` | The upstream endpoint exceeded the read timeout |

Any other status is the model server's own response, passed through unmodified.

### Canary and Disaggregated Routing

The target Service is always derived from the stored endpoint record, never from
the request:

- **Plain endpoints** resolve to the `{endpoint_name}` Service.
- **Canary deployments** send a cryptographically unbiased sample of requests to
  `{endpoint_name}-canary`, matching the endpoint's configured canary weight. A
  caller cannot select the canary explicitly.
- **Mooncake disaggregated endpoints** (`mode: disaggregated` or `both`) resolve
  to the reconciled `{endpoint_name}-proxy` Service, which performs
  prefill/decode dispatch internally.

## Health, Readiness, and Observability

Three services answer probe traffic. `/api/v1/health` and `/api/v1/metrics` are
exposed through an API Gateway; the rest are in-cluster, reached by addressing a
Service directly or scraped by the cluster's Prometheus.

| Endpoint | Service | Auth | Purpose |
|----------|---------|------|---------|
| `GET /api/v1/health` | `health-monitor` | None | `200` when the cluster is healthy, `503` otherwise. Global Accelerator health check target |
| `GET /api/v1/metrics` | `health-monitor` | HMAC envelope | CPU / memory / GPU utilization (percent of allocatable; can exceed 100 when the cluster is over-committed) and the GPU counts behind the GPU percentage (see below), configured thresholds, active job count (Jobs in the job namespaces with a pending or running pod), threshold violations |
| `GET /api/v1/status` | `health-monitor` | HMAC envelope | Monitor initialization, background task state, webhook dispatcher counters |
| `GET /api/v1/status` | `manifest-processor` | HMAC envelope | Resource limits, allowed namespaces, template/webhook counts, central queue worker health |
| `GET /api/v1/policy` | `manifest-processor` | HMAC envelope | The effective job validation policy this region enforces — per-manifest cpu/memory/gpu caps, `allowed_namespaces`, `allowed_kinds`, `allowed_api_versions`, `trusted_registries`, `trusted_dockerhub_orgs`, `require_accelerator_toleration`, `yaml_max_depth`, the eight `manifest_security_policy.block_*` flags, and each allowed namespace's live ResourceQuota / LimitRange ceilings and per-container GPU cap. `503` until the processor is initialized |
| `GET /healthz` | all three | None | Liveness. Always `200` when the process is up |
| `GET /readyz` | all three | None | Readiness. `503` until dependencies are initialized; the manifest processor also reports `503` if its central queue worker has stopped |
| `GET /metrics` | all three | None | Prometheus exposition for the in-cluster scrape |

`/healthz`, `/readyz`, `/metrics`, and `/api/v1/health` are the only paths that
bypass the HMAC envelope; see [Authentication](#authentication).

The `resource_utilization` object of `/api/v1/metrics`:

```json
"resource_utilization": {
  "cpu_percent": 6.21,
  "memory_percent": 40.5,
  "gpu_percent": 100.0,
  "gpu_allocatable": 1,
  "gpu_requested": 1
}
```

`gpu_percent` is the GPUs running pods request as a percentage of the GPUs the
nodes report as allocatable, so it is `0` both for a cluster with no GPU nodes
and for one whose GPUs are all free. `gpu_allocatable` and `gpu_requested` are
those two counts, which tell the cases apart: `0` and `0` without GPU nodes,
`4` and `0` for four idle GPUs. Health monitors deployed before the counts
existed leave both out.

A status that holds no cluster reading, the `unhealthy` status reported when a
read fails and no recent reading can stand in (see below), has no utilization:
every `resource_utilization` value and `active_jobs` are `null`,
`threshold_violations` is empty, and `message` names the failed read. A zero
there would describe an idle cluster nobody measured.

The health monitor also publishes resource utilization and health status to
CloudWatch every 30 seconds independently of these endpoints, which is how
dashboards and alarms are fed: `ClusterCpuUtilization`,
`ClusterMemoryUtilization`, `ClusterGpuUtilization`, `ActiveJobs`, the GPU
counts `ClusterGpuAllocatable` and `ClusterGpuRequested`, `ClusterHealthy` and
`ThresholdViolations` (namespace `GCO/HealthMonitor`, dimensions `ClusterName`
and `Region`). A status without a cluster reading publishes only the last two,
so the utilization series have a gap rather than zeros, and once its last
datapoints are five minutes old `gco capacity` reads the Region's running
jobs (and its GPU allocation, where Container Insights has no GPU series) as
unavailable instead of idle. See the
[Monitoring Guide](MONITORING.md).

Each refresh reads metrics-server once and lists the nodes and pods once;
requests that arrive while a refresh runs share it. If one of those reads
fails, the monitor serves the last complete reading for up to 60 seconds (the
`message` field says which read failed and how old the reading is) and then
reports `unhealthy` with the failed read named in `message`, so a failed read
never makes `/api/v1/health` answer `200`.

> **Which `/api/v1/status` you get.** As described in
> [API Surface at a Glance](#api-surface-at-a-glance), the ALB resolves
> `/api/v1/status` to the manifest processor, because a path prefix cannot be
> split across two Services and that is the response the cross-region
> aggregator consumes. The health monitor's `/api/v1/status` row above describes
> its in-cluster response; through either API Gateway, `/api/v1/status` returns
> the manifest processor's. The health monitor's `/api/v1/metrics` has its own
> route and is reachable through the gateway.

### Reading the deployed validation policy

`GET /api/v1/policy` answers one question: **will this cluster admit the job I
am about to submit?** Ask it before submission and a policy conflict surfaces
at plan time instead of after a region has been provisioned and billed.

```bash
gco jobs policy --region us-east-1
gco -o json jobs policy --region us-east-1 | jq '.policy.trusted_registries'
```

The response reads the live `ManifestProcessor` instance, so it reflects what
that region enforces right now. **A local `cdk.json` is not a substitute.** It
is the input to a deploy, not the state of one, and it diverges from the
deployed policy for two independent reasons:

- The cluster may have been deployed from a different checkout than the one you
  are reading.
- CDK augments `trusted_registries` with the project's own ECR registry
  hostnames at synth time, so the effective allowlist is always strictly larger
  than the configured one. A policy without `trusted_registries` starts from
  the services' default list (`gco/job_admission.py`
  `DEFAULT_TRUSTED_REGISTRIES`) rather than from ECR alone.

The SQS queue processor reads the same environment variables into the same
policy and judges a manifest with the same admission code
(`gco.job_admission.admit_manifest`), so this endpoint describes both
submission paths and neither is a bypass of the other. The exception is
`validation_enabled`: only the REST service reads it, and the queue processor
always validates.

Three layers govern admission, and the response reports all three:

| Layer | Where it comes from | Response key |
|-------|--------------------|--------------|
| Front-door policy — per-manifest caps, namespace/kind/registry allowlists, pod-security flags | `cdk.json::job_validation_policy`, baked into the service's container env at deploy | `policy` |
| Per-container ceilings | CPU and memory: the namespace's `LimitRange`. GPUs: the `gco-jobs-container-gpu-limit` ValidatingAdmissionPolicy, which covers `gco-jobs` | `cluster_enforcement.<ns>.limit_ranges`, `cluster_enforcement.<ns>.admission_policies` |
| Aggregate ceilings | the namespace's `ResourceQuota` | `cluster_enforcement.<ns>.resource_quotas` |

A manifest must clear all three. Reporting only the first would be misleading:
a job can pass the front-door cap and still be rejected by a per-container
ceiling. Layers 2 and 3 are read live from the Kubernetes API and degrade to
`{"status": "unavailable", "reason": "..."}` per namespace rather than failing
the whole response, so a missing layer is always explicit rather than inferred
from an absent key.

The GPU cap is an admission policy because a `LimitRange` GPU entry, even
`nvidia.com/gpu: 0`, gives every pod in the namespace a toleration of the GPU
node taint (the ExtendedResourceToleration admission plugin), so CPU-only jobs
would land on GPU nodes. The policy carries its cap in the
`gco.io/container-max-gpu` annotation, and the response reports it as:

```json
"admission_policies": {
  "gco-jobs-container-gpu-limit": {"container_max": {"nvidia.com/gpu": "8"}}
}
```

`admission_policies` is empty in a namespace the policy does not cover, or
when the policy does not exist.

Caps appear in the units the validator actually compares in
(`max_cpu_millicores`, `max_memory_bytes`, `max_gpu_count`) alongside the raw
configured strings under `manifest_caps.configured`, because `"384"` vCPU and
`384000` millicores are the same cap and a caller doing a local pre-check needs
to know which one it is holding.

`gco jobs submit --dry-run` (`POST /api/v1/manifests` with `"dry_run": true`)
checks the manifests against the first layer, the front-door policy of the
region that receives them, and applies nothing. It is not a full admission
preview: the manifests never reach the Kubernetes API server, so the
per-container and `ResourceQuota` layers are not evaluated. `gco jobs
submit-direct --dry-run` is a client-side `kubectl --dry-run=client` parse
that consults none of the three.

## Cluster-Internal Surfaces

These exist in running deployments but are not exposed by any API Gateway. They
are documented so operators recognize them in logs, network policies, and
port-forward sessions.

### Cost Monitor

The cost-monitor service is reachable only from the manifest processor, enforced
by a Kubernetes NetworkPolicy, and runs no authentication middleware of its own.
It listens at `https://cost-monitor.gco-system.svc.cluster.local:8443`, a TLS
sidecar in front of the application (which binds pod loopback), and the manifest
processor verifies its certificate against the cluster's internal CA; an
unreachable service or a missing CA bundle turns the cost routes into `503`.
The manifest processor's `/api/v1/cost/*` routes are the authenticated front for
these:

| Endpoint | Description |
|----------|-------------|
| `GET /internal/status` | Cost monitoring configuration and OpenCost health |
| `GET /internal/reports` | Recent report objects. Query: `adhoc` (default `false`), `limit` (1–1000, default 50) |
| `POST /internal/reports` | Generate an ad-hoc report; `201` on success. Body: `window_hours` (1–168, default 24), `include_rows` (default `false`) |

### Mooncake Prefill/Decode Proxy

Deployed only for endpoints using Mooncake disaggregation, as the
`{endpoint_name}-proxy` Service on port 8443: the pod's TLS sidecar in front of
the proxy, which binds `127.0.0.1:8000`. The proxy itself calls the prefill and
decode Services over HTTPS on 8443, trusting only the internal CA:

| Endpoint | Description |
|----------|-------------|
| `GET /health`, `GET /healthz` | Liveness for the proxy pod |
| `POST /instances/add` | Register a prefill or decode instance. Requires the `ADMIN_API_KEY` shared secret via `x-admin-api-key` or `Authorization: Bearer`; `403` otherwise. Never exposed through an Ingress |
| `POST /{path}` | Disaggregation dispatch for serving paths; non-serving POSTs pass through to decode. Bodies must be JSON objects (`400` otherwise). Prefill is primed with a one-token, non-streamed copy of the request without `stream_options`, `min_tokens` or `min_completion_tokens`; decode receives the request as sent. `503` (`no_decode_backend`) when no decode backend is Ready (connection refused or not accepted within 5 s), `504` (`decode_timeout`) when the decode call times out otherwise, `502` (`decode_unavailable`) for any other transport failure |
| `GET /{path}` | Pass through to decode, including OpenAI-compatible model discovery such as `GET /v1/models`; path and query are preserved |

The Mooncake hop forwards the inference proxy's approved end-to-end request
headers (excluding request `content-encoding`, because JSON is re-serialized)
and relays response metadata after removing hop-by-hop framing and
`content-length`.

The inference proxy's allowlist blocks the `instances` path segment, so
`/instances/add` cannot be reached through `/inference/{endpoint_name}/...`.

### Service Descriptors

Each request-serving application answers its own root path with a small
descriptor: service name, version, running status, and an index of the routes it
implements. No API Gateway forwards `/`, so these are in-cluster only. They are
useful when port-forwarding to confirm which service a pod is actually running.

| Endpoint | Service | Returns |
|----------|---------|---------|
| `GET /` | `manifest-processor` | Name, version, cluster ID, region, and an index of every `/api/v1` route group |
| `GET /` | `health-monitor` | Name, version, and its three `/api/v1` endpoints |
| `GET /` | `inference-proxy` | Name, version, and proxy status |

### Interactive API Documentation

Each FastAPI service serves `/docs` (Swagger UI), `/redoc`, and `/openapi.json`.
No API Gateway forwards these prefixes, so they are in-cluster only. For a local
copy of the same schemas, see the committed documents in
[`docs/openapi/`](openapi/) or regenerate them with
[`scripts/generate_openapi.py`](../scripts/generate_openapi.py).

---

## Error Responses

The services answer an error with FastAPI's `detail` field:

```json
{
  "detail": "Job 'training-job-001' not found in namespace 'gco-jobs'"
}
```

A request whose parameters or body fail validation (`422`) carries the failed
checks as a list instead:

```json
{
  "detail": [
    {
      "type": "greater_than_equal",
      "loc": ["query", "limit"],
      "msg": "Input should be greater than or equal to 1",
      "input": "0",
      "ctx": {"ge": 1}
    }
  ]
}
```

An exception that no route handles answers `500` with
`"error": "Internal server error"`; the manifest processor adds `detail`,
`request_id` and `timestamp`, and the health monitor `detail`:

```json
{
  "error": "Internal server error",
  "detail": "An unexpected error occurred",
  "request_id": "3f2a…",
  "timestamp": "2024-01-15T10:30:00.512834+00:00"
}
```

Errors that the API Gateway proxy Lambdas return themselves, such as the `400`
for a path with a dot segment or a `503` or `504` when the backend cannot be
reached, carry `{"error": "..."}`. API Gateway's own refusals, such as the
`403` for a caller without `execute-api:Invoke`, carry `{"message": "..."}`.

**Common HTTP Status Codes:**

| Code | Description |
|------|-------------|
| 200 | Success |
| 201 | Created |
| 400 | Bad Request - Invalid input, or a request path with a `.` or `..` segment (literal or percent-encoded), which the API Gateway proxies refuse before forwarding |
| 403 | Forbidden - Namespace not allowed |
| 404 | Not Found - Resource doesn't exist |
| 409 | Conflict - Resource already exists |
| 422 | Unprocessable Entity - A parameter or body field failed validation |
| 500 | Internal Server Error |
| 503 | Service Unavailable - Processor not ready |

**Kubernetes API timeouts:**

Every Kubernetes API request the manifest processor makes is bounded:
`K8S_API_TIMEOUT` seconds per attempt (default 30), with a read that times out
retried up to three times. An API server that does not answer in time fails
the request with the route's usual error status (for most routes the generic
500 below) instead of holding the connection open, and it delays only that
request: the client calls run in worker threads, not on the event loop.

**Request correlation:**

Every response carries an `X-Request-ID` header with a server-generated
correlation id (32 hex characters). Unexpected failures return a generic
500 detail that embeds the same id instead of exception text:

```json
{
  "detail": "Internal server error (request-id: 3f2a…)"
}
```

Report that id when filing an issue — operators grep the manifest-processor
service logs for it and land directly on the logged exception. Ids are
always generated server-side; an inbound `X-Request-ID` header is ignored.

---

## Examples

### Using the CLI (Recommended)

The `gco` CLI handles authentication automatically using your AWS credentials.

```bash
# Submit a job
gco jobs submit job.yaml --region us-east-1

# Submit to global queue (DynamoDB-backed)
gco queue submit job.yaml --region us-east-1 --priority 10

# List jobs across all regions
gco jobs list --all-regions

# Get job logs
gco jobs logs my-job --region us-east-1 --tail 500

# Create and use a template
gco templates create job.yaml --name gpu-template -d "GPU training"
gco templates run gpu-template --name my-job --region us-east-1

# Register a webhook
gco webhooks create --url https://example.com/hook -e job.completed -e job.failed

# Check queue statistics
gco queue stats

# Bulk delete old completed jobs
gco jobs bulk-delete --all-regions --status completed --older-than-days 7 --execute
```

### Using awscurl (Direct API Access)

All examples below use `awscurl` for SigV4 authentication. Install with `pip install awscurl`.

Set `API_GATEWAY_ENDPOINT` and `API_REGION` once and reuse them in every
request. Replace the `<API_GATEWAY_ENDPOINT>` placeholder with the host from the
`ApiEndpoint` CloudFormation output (for example
`abc123.execute-api.us-east-2.amazonaws.com`), and set `API_REGION` to the
Region in that host name (see [Using AWS CLI with SigV4](#using-aws-cli-with-sigv4)):

```bash
export API_GATEWAY_ENDPOINT=<API_GATEWAY_ENDPOINT>
export API_REGION=us-east-2
```

### Submit a Job

```bash
awscurl --service execute-api --region "$API_REGION" \
  -X POST "https://$API_GATEWAY_ENDPOINT/api/v1/manifests" \
  -H "Content-Type: application/json" \
  -d '{
    "manifests": [{
      "apiVersion": "batch/v1",
      "kind": "Job",
      "metadata": {
        "name": "my-job",
        "namespace": "gco-jobs"
      },
      "spec": {
        "template": {
          "spec": {
            "containers": [{
              "name": "main",
              "image": "python:3.14.10-slim",
              "command": ["python", "-c", "print(\"Hello World\")"]
            }],
            "restartPolicy": "Never"
          }
        }
      }
    }]
  }'
```

### List Jobs with Pagination

```bash
awscurl --service execute-api --region "$API_REGION" \
  "https://$API_GATEWAY_ENDPOINT/api/v1/jobs?namespace=gco-jobs&limit=10&offset=0&status=running"
```

### Get Job Logs with Container Selection

```bash
awscurl --service execute-api --region "$API_REGION" \
  "https://$API_GATEWAY_ENDPOINT/api/v1/jobs/gco-jobs/my-job/logs?container=main&tail=500&timestamps=true"
```

### Bulk Delete Old Completed Jobs

```bash
awscurl --service execute-api --region "$API_REGION" \
  -X DELETE "https://$API_GATEWAY_ENDPOINT/api/v1/jobs" \
  -H "Content-Type: application/json" \
  -d '{
    "namespace": "gco-jobs",
    "status": "completed",
    "older_than_days": 7,
    "dry_run": false
  }'
```

### Create and Use a Template

```bash
# Create template
awscurl --service execute-api --region "$API_REGION" \
  -X POST "https://$API_GATEWAY_ENDPOINT/api/v1/templates" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "python-job",
    "manifest": {
      "apiVersion": "batch/v1",
      "kind": "Job",
      "metadata": {"name": "{{name}}"},
      "spec": {
        "template": {
          "spec": {
            "containers": [{"name": "main", "image": "{{image}}", "command": ["python", "-c", "{{code}}"]}],
            "restartPolicy": "Never"
          }
        }
      }
    },
    "parameters": {"image": "python:3.14.10-slim"}
  }'

# Create job from template
awscurl --service execute-api --region "$API_REGION" \
  -X POST "https://$API_GATEWAY_ENDPOINT/api/v1/jobs/from-template/python-job" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "my-python-job",
    "namespace": "gco-jobs",
    "parameters": {"code": "print(1+1)"}
  }'
```
