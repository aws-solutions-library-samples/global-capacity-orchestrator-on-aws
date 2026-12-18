# Lambda Functions

[AWS Lambda](https://docs.aws.amazon.com/lambda/latest/dg/welcome.html) functions that power GCO's infrastructure layer.
These are deployed as part of the [CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) stacks and handle cluster operations, API routing, security, and cross-region coordination.

## Table of Contents

- [Contents](#contents)
- [Build](#build)
- [Architecture](#architecture)
- [Control-Flow Diagrams](#control-flow-diagrams)

## Contents

| Directory | Description |
|-----------|-------------|
| `analytics-cleanup/` | CloudFormation deletion custom resource that drains SageMaker Studio apps, spaces, profiles, and EFS access points before analytics teardown. |
| `analytics-presigned-url/` | Exchanges a Cognito-authorized request for a short-lived SageMaker Studio URL, lazily provisioning the user's profile and EFS access point. |
| `api-gateway-proxy/` | Proxies IAM-authenticated global requests through [Global Accelerator](https://docs.aws.amazon.com/global-accelerator/latest/dg/what-is-global-accelerator.html) using request-bound HMAC and strict private-root TLS. |
| `capacity-poller/` | Scheduled read-only EC2 capacity snapshotter for the DynamoDB historical-capacity surface. |
| `capacity-supportability/` | Scheduled read-only EC2 Capacity Manager supportability collector, built with its own bundled boto3/botocore for the display-only `gco capacity supportability` command. |
| `cross-region-aggregator/` | Discovers regional API Gateway bridges and aggregates their AWS-TLS, SigV4-authenticated responses. |
| `drift-detection/` | Scheduled CloudFormation drift detection and SNS notification handler. |
| `ga-registration/` | Registers verified regional ALB endpoints with Global Accelerator during deployment. |
| `helm-installer/` | Per-chart Helm installation task Lambda used by the deployment Step Functions state machine. |
| `helm-orchestrator/` | Async [CloudFormation](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/Welcome.html) custom-resource provider that starts and polls the Helm-install state machine. |
| `image-lookup/` | Adopts or creates retained `gco/<name>` [ECR](https://docs.aws.amazon.com/AmazonECR/latest/userguide/what-is-ecr.html) repositories without same-name deployment failures. |
| `inference-streaming-proxy/` | Node.js 26 response-streaming proxy used by global and regional `/inference/*` [API Gateway](https://docs.aws.amazon.com/apigateway/latest/developerguide/welcome.html) integrations. |
| `kubectl-applier-simple/` | Applies Kubernetes manifests to [EKS](https://docs.aws.amazon.com/eks/latest/userguide/what-is-eks.html) clusters during CDK deployment. |
| `pcs-lookup/` | Regional-stack custom resources for a managed [AWS PCS](https://docs.aws.amazon.com/pcs/latest/userguide/what-is-service.html) cluster: `Custom::PcsAmiLookup` resolves the newest PCS sample AMI or PCS-ready DLAMI for a compute node group's architecture and Slurm version; `Custom::PcsControllerLookup` resolves the controller's `SLURMCTLD` endpoint (`ip:6817`) by type for the Prometheus scrape of its Slurm metrics; `Custom::PcsSubnetLookup` narrows a node group's candidate subnets to the Availability Zones that offer every one of its instance types. |
| `proxy-shared/` | Shared request signing, header sanitization, URL, timeout, and retry utilities for API proxy Lambdas. |
| `regional-api-proxy/` | [VPC](https://docs.aws.amazon.com/vpc/latest/userguide/what-is-amazon-vpc.html) proxy behind each regional aggregation bridge; verifies the internal ALB and uses HMAC plus private-root TLS. |
| `secret-rotation/` | Daily overlap-safe rotation of the backend HMAC key in [Secrets Manager](https://docs.aws.amazon.com/secretsmanager/latest/userguide/intro.html). |
| `tls-certificate-manager/` | Bootstraps the encrypted private root, rotates regional ACM leaves, publishes trust, and manages staged root rollover. |
| `tls-shared/` | Canonical strict private-root TLS and SNI client shared by backend proxy packages, and the `openssl.cnf` that gives the request-path Python Lambdas post-quantum key exchange. |
| `traffic-dial-controller/` | Scheduled, health-driven Global Accelerator traffic-dial convergence with manual overrides and last-healthy-region protection. |
| `transaction-search/` | Regional-stack custom resource that switches on [CloudWatch Transaction Search](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch-Transaction-Search.html) for the API services' X-Ray span export when it is not already on; Delete is a no-op because the setting is account-level and shared. |
| `vector-ingest/` | S3-triggered chunking and Bedrock embedding pipeline for the optional DynamoDB global vector store. |

## Build

Most directories are zipped as they are, through `lambda_source_code` in
`gco/stacks/lambda_assets.py`. It leaves out the caches a local test or
type-check run writes next to the code (`__pycache__/`, `*.pyc`, `*.pyo`,
`.mypy_cache/`, `.pytest_cache/`, `.DS_Store`), so a working checkout publishes
the same zip as a clean clone. Package a new source directory with it rather
than `lambda_.Code.from_asset`; `tests/test_asset_permissions.py` enforces
this. Only the generated `*-build` directories below use `from_asset`
directly.

A zipped source directory installs nothing: its `requirements.txt` is not
installed, so its handler can import only its own files, the standard library and
the SDK the Lambda Python runtime provides (boto3 and the packages it requires).
The runtime's other modules (pip, and the runtime interface client with its
dependencies) belong to the runtime, not to handler code. A handler that needs
anything else must ship it, as `kubectl-applier-simple` does through the build
step below and the two container images (`helm-installer`,
`tls-certificate-manager`) do by installing their `requirements.txt` in the
Dockerfile. `integration:lambda:imports`
(`.github/scripts/verify_lambda_imports.py`) imports every zipped handler in
exactly that environment, inside the Lambda Python base image those two
Dockerfiles build FROM, so a missing package fails CI rather than the first
invocation in AWS; the image Lambdas' `integration:docker:*` jobs import their
handlers inside the built images. To run it locally you need Docker or Finch:
`CDK_DOCKER=finch python3 .github/scripts/verify_lambda_imports.py`.

A handler cannot import code from another Lambda's directory, so a module
that several handlers import is checked in next to each of them. Each copy is
byte-identical to its canonical file (`lambda/proxy-shared/proxy_utils.py`,
`lambda/tls-shared/backend_tls.py` or `gco/eks_bearer_token.py`; likewise
`lambda/tls-shared/openssl.cnf`, which three functions read through
`OPENSSL_CONF`), and
`LAMBDA_SHARED_SOURCE_TARGETS` in `gco/lambda_shared_sources.py` lists the
copies of each. Edit the canonical file, then run
`python -m gco.lambda_shared_sources --write`.
`tests/test_lambda_shared_sources.py` fails while a copy differs, and
`gco stacks deploy` refreshes the copies before it packages the Lambdas. To
share a new module, follow
[Shared Lambda Sources](../CONTRIBUTING.md#shared-lambda-sources) in
CONTRIBUTING.md.

The CLI-built `kubectl-applier-simple` and `capacity-supportability` packages
and the two container images (`helm-installer`, `tls-certificate-manager`)
install their `requirements.txt` with the repository's
`requirements-lock.txt` as a constraints file, as the service images do:
`requirements.txt` pins a Lambda's direct dependencies and the lock pins every
indirect one, so what deploys is the graph the lock records and its scans cover.
Every package a `requirements.txt` pins must therefore be in the lock at the
same version (`tests/test_dependency_pin_consistency.py`); after regenerating
the lock, `python scripts/sync_lambda_requirements.py --write` copies the
versions into every `lambda/*/requirements.txt`. The lock is an input of all
four builds, and a change to it rebuilds them:

- `kubectl-applier-simple`: pip reads the lock from the repository root (it is
  not copied into the package), and the CLI's build manifest records the
  lock's digest (`project_digest`) beside the package's own inputs
  (`source_digest`). Keeping them apart keeps a build current for an earlier
  release's CLI, which reads only `source_digest`: during `gco upgrade` that
  CLI and this release's CDK app both prepare the packages, and they must
  agree on which build is current. For the same reason the package's copy of
  `eks_bearer_token.py` is not in `source_digest`: the build is stale while
  that copy differs from the one in `lambda/kubectl-applier-simple/`
  (`_CdkAssetSpec.copied_files` in `cli/stacks/assets.py`).
- `capacity-supportability`: pip reads the lock from the repository root and
  installs the exact boto3/botocore pin into the artifact, so the collector
  does not depend on the Lambda Python runtime's managed SDK version. The
  handler also checks the runtime capability at startup and records
  `sdk_too_old` rather than calling an absent operation.
- `helm-installer`: the CLI copies the lock into `helm-installer-build`, the
  Docker context the regional stack builds the image from.
- `tls-certificate-manager`: the image builds from the repository root, like
  the service images, with an exclude list
  (`gco/stacks/api_gateway_global_stack.py`) that keeps only its `Dockerfile`,
  `handler.py` and `requirements.txt` and the lock, so no other edit changes
  its asset hash.

The `kubectl-applier-simple` Lambda requires a build step to package dependencies.
`gco stacks deploy` runs it automatically (`StackManager._build_kubectl_lambda`
in `cli/stacks/asset_builds.py`); this is the equivalent by hand, pinned by the package's
`requirements.txt` and the lock, and built for the Lambda platform rather than
your laptop's:

```bash
rm -rf lambda/kubectl-applier-simple-build
mkdir -p lambda/kubectl-applier-simple-build
cp lambda/kubectl-applier-simple/handler.py lambda/kubectl-applier-simple/eks_bearer_token.py \
  lambda/kubectl-applier-simple/requirements.txt lambda/kubectl-applier-simple-build/
cp -r lambda/kubectl-applier-simple/manifests lambda/kubectl-applier-simple-build/
python3 -m pip install -r lambda/kubectl-applier-simple/requirements.txt \
  -c requirements-lock.txt \
  -t lambda/kubectl-applier-simple-build/ --upgrade \
  --platform manylinux2014_x86_64 --only-binary=:all:
```

The `capacity-supportability` Lambda needs the same build step for its bundled
SDK. `gco stacks deploy` runs it automatically
(`StackManager._build_supportability_lambda`):

```bash
rm -rf lambda/capacity-supportability-build
mkdir -p lambda/capacity-supportability-build
cp lambda/capacity-supportability/handler.py \
  lambda/capacity-supportability/requirements.txt lambda/capacity-supportability-build/
python3 -m pip install -r lambda/capacity-supportability/requirements.txt \
  -c requirements-lock.txt \
  -t lambda/capacity-supportability-build/ --upgrade \
  --platform manylinux2014_x86_64 --only-binary=:all:
```

Lambda rejects a .zip package whose contents unzip to more than 250 MiB
(262,144,000 bytes, layers included; this function has none), and only when
CloudFormation creates or updates the function. The CLI's build therefore
measures the installed tree before publishing it: it fails, naming the size,
the quota and the largest directories, when the package is over the quota, and
prints a warning above 90% of it. `kubernetes` is most of the package, so a
`kubernetes` bump in `requirements.txt` is the change to watch.

The CLI stops a pip or npm install for these builds after 10 minutes, because
the install holds the lock that other deploys and synths wait on; set
`GCO_ASSET_BUILD_TIMEOUT_SECONDS` to allow longer. A failed or stopped install
reports the end of the installer's error output, where pip and npm print the
error.

The inference streaming proxy has a separate production npm graph. CI and CDK staging install it from its committed lockfile with lifecycle scripts disabled:

```bash
npm ci --prefix lambda/inference-streaming-proxy --omit=dev --ignore-scripts --no-audit --no-fund
```

Do not install the root CDK/diagram/markdown packages into this directory; keeping the deployable graph isolated prevents development tooling from entering the Lambda asset.

## Architecture

```text
API Gateway → api-gateway-proxy (HMAC) → Global Accelerator (TCP/443 pass-through)
  → regional ALB (private-root TLS) → EKS pod (re-encrypted HTTPS)
                                      ↓
                         AuthenticationMiddleware
                         (validates exact request)

API Gateway → inference-streaming-proxy (HMAC, Node.js 26 response stream)
  → Global Accelerator or regional ALB (private-root TLS)
  → inference-proxy Service → model endpoint Service (HTTPS 8443, internal CA)
  → streamed response

Global API → cross-region-aggregator → regional API (AWS TLS + SigV4)
  → regional-api-proxy (HMAC) → regional ALB (private-root TLS) → EKS pod

CDK Deploy → kubectl-applier-simple → EKS (applies manifests)
           → helm-orchestrator → Step Functions → helm-installer → EKS (installs Helm charts)
           → ga-registration → Global Accelerator (registers endpoints)
           → transaction-search → X-Ray trace segment destination (CloudWatch Logs)

Scheduled → secret-rotation → HMAC secret
          → tls-certificate-manager → stable regional ACM certificate ARNs
          → capacity-poller → DynamoDB capacity history
                         (optional capacity-supportability → same table, display-only)
          → traffic-dial-controller → Global Accelerator endpoint-group dials
          → drift-detection → CloudFormation drift status + SNS

S3 ObjectCreated → vector-ingest → Bedrock embeddings → DynamoDB global table
Cognito API request → analytics-presigned-url → SageMaker Studio session URL
Analytics stack delete → analytics-cleanup → Studio + EFS dependency drain
```

## Control-Flow Diagrams

Auto-generated flowcharts for each handler live under
`diagrams/code_diagrams/lambda/`. The generated
[flowchart index](../diagrams/code_diagrams/README.md#lambda) lists every
charted handler; this README deliberately does not repeat it. Open the
interactive HTML pages for pan/zoom/SVG export; the PNGs are static snapshots
for GitHub's web viewer where JavaScript can't run.

Regenerate with `python diagrams/generate.py --code-only` after editing a
charted handler (see the [quick reference](../diagrams/README.md#quick-reference)).
