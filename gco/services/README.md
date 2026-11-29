# GCO Services

Runtime services and shared support modules used by the in-cluster GCO control plane. The HTTP applications are `health_api.py`, `manifest_api.py`, `inference_api.py`, and `cost_api.py`; loop-based workers and shared modules are listed alongside them so this file remains the authoritative package inventory.

## Module Inventory

| File | Description |
|------|-------------|
| `__init__.py` | Package marker for the service modules; runtime entry points import concrete modules directly. |
| `api_shared.py` | Shared Pydantic response models, pagination helpers, and API error utilities. |
| `auth_middleware.py` | Validates short-lived HMAC request envelopes, including timestamp, nonce, method, target, and body digest; a signature or digest header that is not 64 lowercase hex characters is a 403 before any comparison. |
| `aws_ssm.py` | Shared required/optional read and existence-check helpers for SSM Parameter Store. |
| `central_queue_worker.py` | Lease-fenced worker that claims global queue records and adopts or creates deterministic Kubernetes Jobs. |
| `cost_api.py` | Internal FastAPI surface and scheduled reporting loop for the cost-monitor Deployment; traced as `cost-monitor`, and its lifespan stops the scheduled reporter and flushes spans at shutdown. |
| `cost_monitor.py` | Queries OpenCost over verified HTTPS (`opencost-tls` Service, internal CA) through a new `httpx2` client per call (internal CA looked up per call, so a rotated CA needs no restart), normalizes report windows, and writes deterministic Parquet reports. |
| `grafana_rotator.py` | Rotates the in-cluster Grafana administrator credential through the Grafana API over verified HTTPS (`grafana-tls` Service, internal CA; fails closed before reading a credential when the CA is missing) and patches the Kubernetes Secret. |
| `health_api.py` | Health-monitor FastAPI app exposing `/`, `/healthz`, `/readyz`, `/api/v1/health`, `/api/v1/metrics`, `/api/v1/status`, and Prometheus `/metrics`; traced as `health-monitor`. |
| `health_monitor.py` | Collects cluster and workload health, resource utilization, and self-healing observations. One refresh is one metrics-server read plus one node list and one pod list, shared by concurrent callers; a failed read serves the last complete reading for up to 60 seconds and then reports unhealthy, never healthy. |
| `inference_api.py` | Dedicated authenticated inference-proxy FastAPI app exposing `/`, `/healthz`, `/readyz`, `/inference/*`, and Prometheus `/metrics`; traced as `inference-proxy`, and its lifespan flushes spans at shutdown. |
| `inference_monitor.py` | Reconciles inference endpoint desired state from DynamoDB with Kubernetes Deployments and Services; gives every managed model pod an `endpoint-tls-proxy` sidecar (the `tls_proxy.py` source from a per-endpoint ConfigMap on a pinned multi-arch Python image) and publishes model Services on 8443 only. |
| `inference_monitor_authority.py` | Ownership checks for every Kubernetes object an inference endpoint owns: the lifecycle, Region generation and leader epoch annotations and the `gco.io/endpoint` label, compare-and-swap claims re-checked against DynamoDB, creates confirmed by a read, and deletes with UID and resourceVersion preconditions, confirmed by a read. |
| `inference_monitor_base.py` | `InferenceMonitorBase`, the instance state every mixin of the inference monitor reads; the logger every monitor module logs through (named `__main__` while the service runs as a module, as the entry module's is); the lifecycle, Region generation and leader epoch annotations stamped on endpoint objects; `ReconcileAuthority`, `ReconcileFencedError`, `ForeignEndpointResourceError` and `ResourceCleanupResult`. |
| `inference_monitor_deployments.py` | Renders the model Deployment of an inference endpoint: the model container and its probes, the `model-sync` init container on the pinned AWS CLI image (`AWS_CLI_IMAGE`, which the dependency scan reads from this file), accelerator requests, scheduling, the TLS sidecar, and for Mooncake roles the mounted transport configuration; and reads, creates, scales and re-images Deployments under the endpoint's ownership checks. |
| `inference_monitor_leadership.py` | The inference monitor's leader election on the pre-created `inference-monitor-leader` Lease: a new epoch per acquisition, stamped on the Lease and on every object the leader writes; holds timed on the monitor's monotonic clock (`LeaseObserver`), never from the holder's `renewTime`; renewal from a separate thread that stops once a pass stops making progress; release at shutdown. |
| `inference_monitor_mooncake_config.py` | How Mooncake role pods are configured, as pure functions: vLLM's `--kv-transfer-config` connector for each worker role, the `mooncake.json` transport configuration and its digest, the per-worker KV-transfer bootstrap ports, and the EFA placement of role pods that transfer over RDMA; also the ports, node labels and environment names the Deployment renderer, the PD proxy and the shared master use. |
| `inference_monitor_status.py` | What the inference monitor writes to an endpoint's DynamoDB record: Region status conditioned on the lifecycle id and the Region or deletion generation the pass read, cleanup acknowledged after two passes in a row found nothing left, `deploying` promoted to `running` once every target Region reports `running` with its rollout complete; and the health watchdog, which warns while an endpoint has no ready replica and once that has lasted `INFERENCE_UNHEALTHY_THRESHOLD_SECONDS`. |
| `inference_monitor_tls.py` | The `endpoint-tls-proxy` sidecar of every managed model pod: renders it (the `tls_proxy.py` source from the endpoint's `{name}-tls-proxy` ConfigMap on a pinned multi-arch Python image, `ENDPOINT_TLS_PROXY_IMAGE`), its volumes and the digest stamped on the pod template; publishes that ConfigMap; and patches the sidecar into an existing Deployment whose stamp does not match. Model Services publish only its port, 8443. |
| `inference_store.py` | DynamoDB-backed persistence for inference endpoint specifications and per-region status. |
| `internal_tls.py` | Trust for GCO's in-cluster HTTPS clients: an `ssl.SSLContext` that trusts only the GCO internal CA (`GCO_INTERNAL_CA_FILE`, default `/var/run/gco/ca/ca.crt`), verifies the host name, requires TLS 1.2+, is cached per CA file identity so a rotated bundle is picked up, and raises `InternalTLSError` instead of falling back to another trust store. |
| `k8s_client.py` | `BoundedApiClient`, the Kubernetes `ApiClient` the manifest and queue processors and the inference monitor build their typed and dynamic clients on (the monitor shares one per process): a request whose call names no `_request_timeout` gets `K8S_API_TIMEOUT` seconds (default 30) per attempt instead of no timeout, and a caller's own value, such as a longer `(connect, read)` pair for a watch, is kept. |
| `keep_warm_recorder.py` | The health monitor's keep-warm idle recorder, elected through the `gco-health-monitor-keep-warm` Lease: on each health loop it lists the `gco.aws/keep-warm` nodes and the pods bound to each, opens an interval on the Job whose pod finished last on a node that is now idle, and closes it as `reused` when the next pod is bound there or `reclaimed` when the node is gone. The intervals go into the Job's `gco.aws/keep-warm-idle` annotation through a JSON merge patch that carries the Job's `resourceVersion` (see [GPU_KEEP_WARM.md](../../docs/GPU_KEEP_WARM.md)). |
| `leader_lease.py` | Kubernetes `coordination.k8s.io` Lease acquisition shared by the health monitor's ALB sync, webhook delivery and keep-warm idle-record leaders. Another replica's hold expires once this replica has seen the Lease record unchanged for the lease duration on its own monotonic clock (the holder's `renewTime` is never compared with the local wall clock), and each attempt reports whether it acquired the Lease or renewed a hold it already had. That rule is `LeaseObserver`, which the inference monitor's own election on `inference-monitor-leader` applies too. |
| `manifest_api.py` | Authenticated control-plane FastAPI app for manifests, jobs, policy, queues, templates, webhooks, costs, and Slurm; traced as `manifest-processor`. |
| `manifest_processor.py` | Validates and applies Kubernetes manifests with namespace, resource, placement, and security policy enforcement. |
| `metrics_publisher.py` | Publishes GCO health and workload metrics to CloudWatch. |
| `mooncake_pd_proxy.py` | Standalone Mooncake prefill/decode proxy mounted into disaggregated inference endpoint pods; binds `PD_PROXY_HOST` (loopback behind the pod's TLS sidecar), dials prefill/decode over HTTPS trusting only `PD_PROXY_CA_FILE` through a new client per call (the CA re-read when the file changes, so a rotated CA needs no restart; keep-alive off), relays header values byte for byte, and uses `httpx2` when the vLLM image has it, else the image's `httpx`; it must parse as Python 3.12. |
| `pcs_backend.py` | The [AWS PCS](https://docs.aws.amazon.com/pcs/latest/userguide/what-is-service.html) Slurm backend: resolves the controller's slurmrestd endpoint and the JWT signing key through `pcs:GetCluster` and Secrets Manager (cached; re-read after a 401 or a connection failure), mints 15-minute HS256 tokens for the configured POSIX identity (`GCO_PCS_IDENTITY`) with the standard library and re-mints at 80% of their life, sends only `X-SLURM-USER-TOKEN` (PCS has no impersonation header), and maps a cluster that is not ACTIVE, has the REST API off or runs a Slurm too old for the pinned plugin version to a 503 with the remedy. |
| `queue_processor.py` | SQS consumer that validates regional job submissions and applies them through Kubernetes. |
| `request_context.py` | Binds server-generated request IDs to responses, generic errors, and correlated log records. |
| `request_size_middleware.py` | Enforces request-body limits before authentication while replaying the exact bytes downstream. |
| `service_metrics.py` | Prometheus request instrumentation and collectors shared by HTTP and loop-based services; `start_metrics_server(..., host=)` lets the inference monitor bind its plaintext listener to loopback behind a TLS sidecar. |
| `slurm_backends.py` | The registry of Slurm backends: `build_backend` constructs `SlinkyBackend` or `PcsBackend` from the API pod's environment and `get_client` / `reset_client` keep one `SlurmRestClient` per enabled backend for the routes. It sits on top of `slurm_client.py` (the `SlurmBackend` contract and the Slinky implementation) and `pcs_backend.py`, and re-exports `BackendDefaults`, `SlurmBackend` and `SlinkyBackend`; the import graph is one-directional, so nothing below it imports it back. |
| `slurm_client.py` | slurmrestd client behind `/api/v1/slurm/*`, one per enabled backend (`GCO_SLURM_BACKENDS`: `slinky`, `pcs` or both; the legacy `GCO_SLURM_ENABLED=true` still means Slinky), plus the `SlurmBackend` contract it talks through (where slurmrestd is, how to authenticate, `BackendDefaults` for partition and working directory, a description for `/api/v1/slurm/backends`) and `SlinkyBackend`, the in-cluster implementation (`slinky-slurm-restapi`, the operator-minted Secret token, `X-SLURM-USER-NAME: slurm`). `resolve_backend` decides which cluster a request means (optional `backend=` with one enabled, required with both: 400; a disabled backend named: 404 with its own remedy); `SecretTokenProvider` reads the slurm-operator-minted JWT from the `slinky-slurm-token-gco-api` Secret in `gco-jobs` (cached, re-read every five minutes and on a 401); the client retries once with a fresh credential on 401, lets the backend re-discover after a connection failure, and maps Slurm's failures to the API's 404/400/502/503 answers. |
| `spot_price_gate.py` | TTL-cached spot-price lookup and per-job dispatch decisions for price-capped central queue records. |
| `structured_logging.py` | JSON logging and safe operational-context formatting for service processes; adds `trace_id`, `span_id`, and `trace_sampled` to lines logged inside a traced request. |
| `template_store.py` | DynamoDB-backed job templates, webhook registrations, and central queue lifecycle records. |
| `tls_proxy.py` | Stdlib-only TLS sidecar proxy (uvloop when present) that terminates pod-facing HTTPS, forwards over loopback, and activates rotated cert-manager leaves in place without rebinding its listener; `TLS_PROXY_KEYPAIR_WAIT_SECONDS` lets chart-pod sidecars wait for a Secret that does not exist yet. Also runs as a plain script in model pods. |
| `tracing.py` | OpenTelemetry tracing for the four API services, exported directly to the AWS X-Ray OTLP endpoint (gzip protobuf, SigV4, no collector); inert unless `GCO_TRACING_ENABLED=true`, imports no OpenTelemetry until configured, and never raises into the service. |
| `uvicorn_runtime.py` | Reports which event loop (uvloop) and HTTP parser (httptools) uvicorn's `auto` selection resolved, for the FastAPI services' startup log line. |
| `webhook_dispatcher.py` | Delivers HMAC-signed job lifecycle notifications with bounded retry behavior over public-trust HTTPS; never traced, because webhook URLs carry credentials, and for the same reason importing it caps the `httpx2` and `httpcore2` loggers at WARNING (`httpx2` logs every request URL at INFO). |

## API Routes

The `api_routes/` package splits the manifest and inference applications into focused routers:

| File | Description |
|------|-------------|
| `cost.py` | Authenticated `/api/v1/cost/*` proxy to the internal cost-monitor service at `https://cost-monitor.gco-system.svc.cluster.local:8443`, verified against the internal CA; an unreachable service or a missing CA answers 503. |
| `inference_proxy.py` | Authenticated, allowlisted streaming reverse proxy for managed inference serving paths, dialling `https://<service>.<namespace>.svc.cluster.local:8443` through a new `httpx2` client per request (internal CA looked up per request, so a rotated CA needs no restart; keep-alive off; only the caller's `Accept-Encoding`), released when its stream ends or fails; header values cross it byte for byte. |
| `jobs.py` | Job listing, status, logs, events, pods, metrics, retry, and deletion. |
| `manifests.py` | Manifest submission and validation. |
| `queue.py` | Idempotent global queue submission, listing, cancellation, pagination, and status polling. |
| `slurm.py` | Authenticated `/api/v1/slurm/*` front for the Slurm backends (the Slinky cluster on the EKS cluster and an AWS PCS cluster in the VPC): `backends` lists what is enabled; status, partitions, nodes, queue, `sbatch` submit, job, `scancel` and `sacct` history are proxied to slurmrestd through `slurm_client`, each taking an optional `backend` query parameter (required when both backends are enabled) and echoing `backend` in the response; submission defaults follow the backend; the caller's identity is stamped into each job's `comment`, and a region without the named backend answers 404 with its enablement remedy. |
| `templates.py` | Reusable template CRUD. |
| `webhooks.py` | Webhook registration, deletion, and delivery testing. |

## HTTP Clients, TLS, and Tracing

- Outbound HTTP uses [`httpx2`](https://pypi.org/project/httpx2/), the maintained successor fork of `httpx` with the same API (Starlette's `TestClient` prefers it). The PD proxy is the one exception: it runs on the upstream vLLM image and falls back to that image's `httpx`.
- In-cluster HTTPS clients take `verify=` from `internal_tls` and set it on the transport (`httpx2.AsyncHTTPTransport` / `HTTPTransport`), because a client given `transport=` ignores its own TLS settings. Only `https` URLs need the CA bundle; an `http://` override for kind or local runs does not.
- The two relaying proxies (inference proxy, PD proxy) remove the client's default `Accept-Encoding`, so only an encoding the caller asked for reaches the model and the bytes they relay are exactly what the caller negotiated.
- The four FastAPI apps call `tracing.configure_tracing("<service>")` and `tracing.instrument_fastapi_app(app)` where the app is built and `tracing.shutdown_tracing()` in their lifespan; in-cluster clients wrap their transport with `tracing.wrap_async_transport` / `wrap_sync_transport`. See [`docs/MONITORING.md`](../../docs/MONITORING.md#distributed-tracing).

## How Services Are Deployed

1. CDK builds the six service images from `dockerfiles/` and publishes them to ECR.
2. The kubectl-applier Lambda applies manifests from `lambda/kubectl-applier-simple/manifests/`.
3. Deployment-time placeholders bind project-specific image URIs, resources, identities, and endpoints.
4. Long-running services run in `gco-system`; workload resources are confined to their documented namespaces.

See [`docs/ARCHITECTURE.md`](../../docs/ARCHITECTURE.md) for request flows and trust boundaries, and [`docs/API.md`](../../docs/API.md) for the public and internal HTTP contracts.

## Adding a Service Module

1. Add the module here and a focused test under `tests/`.
2. For a new process, add its Dockerfile, dependency group, Kubernetes manifest, and CDK image wiring.
3. Add the module to the inventory above; `tests/test_documentation_consistency.py` enforces exact coverage.
4. Update the architecture and API documentation when the runtime or route surface changes.
