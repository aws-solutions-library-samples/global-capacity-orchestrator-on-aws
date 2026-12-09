# Service Images

This directory builds the container images for the Kubernetes services deployed to the [EKS](https://docs.aws.amazon.com/eks/latest/userguide/what-is-eks.html) cluster.

## Table of Contents

- [Files](#files)
- [Services](#services)
- [Building an Image](#building-an-image)
- [Usage](#usage)

## Files

- `Dockerfile.service` - The one Dockerfile for every platform service image: a shared builder stage, a shared `runtime` stage, and one final stage per service
- `build_scratch_rootfs.py` - Stages the distroless root filesystem in the builder stage
- `runtime_smoke.py` - The build-time runtime smoke each final stage runs

`gco/service_images.py` discovers the services from the stages of `Dockerfile.service` built `FROM runtime`, so the regional stack's image assets, the CLI's shipped-image inventory and the CI build/scan matrix all follow from the stages with no list to keep in sync.
Discovery also fails on any other `Dockerfile*` file in this directory, so a service added the way services used to be added (`Dockerfile.<service>`) cannot go unbuilt and unscanned.
The `Dockerfile.` prefix keeps the file recognizable to Dockerfile tooling (`checkov`, `hadolint`, Dependabot) that keys on the name.

`Dockerfile.dashboard` at the repository root is not a service image: it
builds the local web dashboard that `gco dashboard start` runs on a
workstation ([`docs/DASHBOARD.md`](../docs/DASHBOARD.md)) and is never
deployed. It is the same distroless build as the images here, from this
directory's two build scripts, and the same discovery lists it, like
`Dockerfile.cli`, as a root image in the CI build and scan matrix.

## Services

Each service stage is named after its image (the `gco/<name>` ECR repository suffix) and differs from the others only in its entry module, its `EXPOSE`, its `ENV` and whether its smoke passes `--tracing`.

| Stage | Entry module | Port | Tracing | What it does |
|---|---|---|---|---|
| `cost-monitor` | `gco.services.cost_api` | 8080 | yes | Queries the in-cluster [OpenCost](https://opencost.io/) API, writes scheduled and ad-hoc Parquet cost reports to the central cost report bucket, and serves the internal `/api/v1/cost/*` API the manifest processor proxies. A Deployment in `gco-system`. |
| `health-monitor` | `gco.services.health_api` | 8080 | yes | Tracks cluster resource utilization (CPU, memory, GPU) and exposes health status through a REST API. A Deployment in `gco-system`. |
| `inference-monitor` | `gco.services.inference_monitor` | none | no | Reconciliation controller that polls [DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Introduction.html) for the desired inference endpoint state and creates, updates and deletes the Kubernetes resources. Sets `RECONCILE_INTERVAL_SECONDS=15` and `INFERENCE_NAMESPACE=gco-inference`. Its kubelet exec probes use `["python", "-c", ...]`. |
| `inference-proxy` | `gco.services.inference_api` | 8080 | yes | Routes authenticated inference requests to the regional inference endpoints. A Deployment in `gco-system` behind the shared platform ingress. |
| `manifest-processor` | `gco.services.manifest_api` | 8080 | yes | Validates and applies Kubernetes manifests submitted through API Gateway, enforcing namespace restrictions, resource limits and security policies. A Deployment in `gco-system` behind the ALB. |
| `queue-processor` | `gco.services.queue_processor` | none | no | [SQS](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/welcome.html) consumer for manifests submitted with `gco jobs submit-sqs`. A KEDA ScaledJob, one pod per message, with no probes or lifecycle hooks; set `queue_processor.enabled = false` in `cdk.json` to disable it (see [`docs/CUSTOMIZATION.md`](../docs/CUSTOMIZATION.md)). It gains the most from the build-time bytecode compilation: without it, every message paid a full recompile of the tree before any work started. |

## Building an Image

Build one service from the repository root by naming its stage twice:

```bash
docker build -f service_images/Dockerfile.service \
    --target health-monitor --build-arg SERVICE=health-monitor .
```

`--target` picks the service's final stage (its `CMD`, `EXPOSE` and `ENV`), and `SERVICE` picks the `image-<service>` dependency group the shared builder stage installs.
Every consumer passes the pair from one place: the regional stack through `GCORegionalStack._service_image_asset`, the container scans through the `target` and `build_args` fields of `python3 -m gco.service_images --github-matrix`, and the `integration:docker:*` and kind jobs as literal pairs that `tests/test_service_images.py` checks.
A mismatched pair fails the build: each service stage mounts its smoke tooling from `/opt/build/<service>`, which only a builder run with that `SERVICE` creates.
A build without `SERVICE` fails in the builder with a message that says so.

BuildKit (Docker 23 and later, buildx, Finch, and finch-daemon's Docker API) builds only the stages the target needs: the builder, `runtime`, and that one service stage.
So does Podman, through its CLI and through its Docker-compatible API (the `DOCKER_BUILDKIT=0` path `scripts/install-cli-container.sh` sets up), because it skips unused stages by default.
Docker's legacy builder never could build these images: it does not support `RUN --mount`.

## Usage

These images are automatically built by [CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) during deployment.
The images are pushed to [ECR](https://docs.aws.amazon.com/AmazonECR/latest/userguide/what-is-ecr.html) and referenced in the Kubernetes deployments.
All six image assets hash the same inputs, so any edit to `Dockerfile.service`, even to one service's stage or a comment, gives every service image a new asset hash and the next deploy rolls out all six services.

Each image is a two-stage distroless build.
The pinned `python:X.Y.Z-slim` builder stage installs the locked dependency set, applies Debian security patches behind the `APT_SECURITY_EPOCH` cache-buster, and precompiles the app tree;
`build_scratch_rootfs.py` (shared by all six services and `Dockerfile.dashboard`) then stages a minimal root filesystem — interpreter, site-packages, app tree, the exact ELF closure of those binaries, CA trust anchors, zoneinfo, and dpkg `status.d` metadata so [Trivy](https://trivy.dev/) keeps scanning the shipped Debian libraries — which the `FROM scratch` runtime stage copies wholesale.
The `SERVICE` build arg is declared after the security patch and the copy of `pyproject.toml` and `requirements-lock.txt`, so those layers are one cache entry for all six images.
The application trees it stages are its arguments, each a directory directly under `/app` (the images' `PYTHONPATH`): the service images pass none, which stages `/app/gco`, and `Dockerfile.dashboard` passes `/app/gco /app/cli`; `tests/test_distroless_build_scripts.py` requires each Dockerfile to stage exactly the trees its builder copies.
The deployed images contain no shell, package manager, or coreutils, so kubelet `exec` probes and `preStop` hooks in the deployment manifests use `["python", "-c", ...]`, never `/bin/sh`.
Each final stage runs `runtime_smoke.py` as the runtime user, reached through a [BuildKit](https://docs.docker.com/build/buildkit/) bind mount that exists only for that one RUN — the deployed image ships no build tooling (a delete in a later layer would merely hide the bytes; layers are additive, so they are never written in at all).
The smoke imports every stdlib C extension the builder stage could import — the set is derived programmatically by `build_scratch_rootfs.py` into `runtime_smoke_manifest.json`, so there is no hand-maintained module list — plus the service entry module (the script's first argument), and verifies NSS identity, CA trust anchors, and tzdata.
Builder-to-scratch import parity is a stronger completeness proof than the ELF closure alone (it also catches `dlopen`'d libraries `ldd` cannot see), so a dependency whose shared-library needs aren't satisfied fails the build rather than the deployment.

The four traced API images (health-monitor, manifest-processor, inference-proxy, cost-monitor) also pass `--tracing`.
`gco.services.tracing` imports [OpenTelemetry](https://opentelemetry.io/), botocore's SigV4 signer and httpx2 only when `GCO_TRACING_ENABLED=true`, so importing the entry module never loads them and a missing package would otherwise show up only as a runtime warning with tracing off.
With the flag, the smoke parses `gco/services/tracing.py` as the image ships it, performs every import its functions contain the way each statement runs (`from package import name` needs `name`), and checks that httpx2's default trust store (truststore, reading the image's CA bundle) loads CA anchors, the public trust the X-Ray exporter uses.
Like the extension set, the import list is derived rather than kept by hand, so a new deferred import is checked from the build it lands in.
Neither check opens a connection.
`tests/test_distroless_build_scripts.py` keeps the flag and the tracing roots in the `image-*` groups in step with the tracing module.
The inference-monitor and queue-processor images do not trace and ship no OpenTelemetry.

Each production service has one matching `image-*` group under `pyproject.toml`'s `[project.optional-dependencies]`.
During a build, Python 3.14's `tomllib` writes only the direct roots of the group `SERVICE` names to a temporary `requirements-runtime.txt`, with `requirements-lock.txt` as the transitive constraint.
The temporary file is removed in the same image layer.
There are intentionally no per-image requirements files and the Dockerfile does not run `pip install ".[image-*]"`, which would also install the CLI's base dependencies.

To modify a service:

1. Edit the service code in `gco/services/`.
2. Update only its matching `image-*` group in `pyproject.toml` if runtime dependencies changed.
3. Regenerate `requirements-lock.txt` when dependency versions changed.
4. Run `gco stacks deploy-all -y` to rebuild and deploy.

To add a service, add a `FROM runtime AS <service>` stage to `Dockerfile.service`
(its smoke `RUN` mounting `/opt/build/<service>`, then its `EXPOSE` if it serves
a port and its exec-form `CMD`) and its `image-<service>` dependency group, then
build the asset in `gco/stacks/regional/images.py` with
`self._service_image_asset(...)` and add an `integration:docker:<service>` job.
Discovery picks the stage up from there: `tests/test_service_images.py` and the
CI container-scan matrix need no edit.
