# Floci Emulated-AWS Testing

[Floci](https://github.com/floci-io/floci) is an open-source local AWS
emulator: one HTTP endpoint speaking the real AWS wire protocol, no account,
no credentials, MIT-licensed. GCO uses it as a dedicated integration layer —
production code issuing genuine SDK requests against emulated services —
sitting between the in-process mocks and a real AWS account.

## Table of Contents

- [The three testing layers](#the-three-testing-layers)
- [How it runs](#how-it-runs)
- [Real-AWS safety](#real-aws-safety)
- [AWS services exercised](#aws-services-exercised)
- [Known emulator gaps](#known-emulator-gaps)
- [Where the E2E stops, and why](#where-the-e2e-stops-and-why)
- [Updating the Floci version](#updating-the-floci-version)

## The three testing layers

This is deliberately **not** equivalent to testing against AWS. The three
layers, and what each one proves:

| Layer | What runs | What it proves | What it cannot prove |
|---|---|---|---|
| Unit mocks (moto in-process, patched clients) | Store/CLI/stack logic against fabricated responses | Code logic, branching, error handling | Nothing about real serialization, signing, server-side semantics |
| **Floci layer (this document)** | Unmodified production classes over real HTTP against emulated AWS state | Wire-level contracts: request signing/serialization, server-enforced conditional writes, pagination cursors, redrive policies, CloudFormation materialization, the harness's inventory/identity gates | Emulator fidelity limits (below); EKS data plane, IAM enforcement, real capacity/latency behavior |
| Live release validation (`gco release validate`, real account) | The complete deploy → validate → destroy lifecycle | Actual AWS behavior end to end | — |

## How it runs

**CI (primary):** `.github/workflows/floci-tests.yml` starts the pinned Floci
image as a service container and runs two jobs — `floci:integration` (the
`tests/test_floci_*.py` modules minus the E2E) and
`floci:e2e:release-validate` (the real live-validation harness through
`gco release validate --emulator-endpoint`, preflight + baseline subset).
No AWS credentials exist anywhere in the workflow.

Neither job names its modules: each discovers them by glob, so a new Floci
test runs without a workflow edit and cannot silently go uncollected. The
split is a filename convention — name a module `tests/test_floci_*_e2e.py`
to place it in `floci:e2e:release-validate` (which provides Node, npm, and
the CDK CLI); any other `tests/test_floci_*.py` lands in `floci:integration`.
The globs are complements, so their union is always the whole layer.

**Locally (optional):**

```bash
docker run --rm -p 4566:4566 -e FLOCI_STORAGE_MODE=memory \
  -e FLOCI_SERVICES_EKS_MOCK=true -e FLOCI_SERVICES_EC2_MOCK=true \
  floci/floci:2.7.0    # finch/podman work identically
GCO_FLOCI_ENDPOINT=http://127.0.0.1:4566 pytest tests/test_floci_*.py -v
```

`FLOCI_SERVICES_EKS_MOCK=true` matches CI: EKS stays metadata-only. In
Floci's default real mode a `CreateCluster` starts a k3s container and
answers only once it is ready (about 90 seconds), past botocore's 60-second
read timeout, so the client's retry collides with the first create.
`FLOCI_SERVICES_EC2_MOCK=true` matches CI as well: EC2 instances are
metadata-only and jump to their final state. In real mode, with a Docker
socket available, every `RunInstances` starts a container and
`StopInstances` runs `docker stop`, which the PCS login-node tests saw take
longer than two minutes to reach `stopped`; without a socket (a Finch host)
Floci retries the daemon for about fifteen seconds per instance operation
before falling back, so mock mode is also what makes a local run quick.

The E2E module additionally needs the Node CDK toolchain on `PATH`
(`npm ci`, then `export PATH="$PWD/node_modules/.bin:$PATH"`) and a clean
worktree — the harness's own preflight enforces that.

Without `GCO_FLOCI_ENDPOINT`, every Floci module skips at collection time
(the same opt-in-env pattern as the `mooncake_image` and `helm_online`
markers), so ordinary `pytest tests/` runs are unaffected.

## Real-AWS safety

Aiming this layer at real AWS must be impossible by accident, so the guards
prove emulator behavior rather than trusting configuration, and they FAIL
(never skip) on violation:

1. the endpoint must be plain `http://` on an allow-listed local hostname —
   every real AWS endpoint is HTTPS on `*.amazonaws.com`;
2. each test session fabricates a random 12-digit `AWS_ACCESS_KEY_ID` and
   requires STS to echo it back as the caller account (Floci's documented
   multi-account routing). Real AWS can never pass this probe: a fabricated
   key id fails signature validation outright.

The same two proofs gate the harness's CI exception
(`scripts/live_release_validation/emulator.py`): `require_local_execution`
still refuses GitHub Actions unless `GCO_LIVE_VALIDATION_EMULATOR` names an
endpoint that passes both. The fabricated account id also gives per-session
isolation against a shared, long-lived local emulator.

## AWS services exercised

Verified empirically against Floci 2.7.0 (every row is exercised by the
committed tests, not inferred from Floci's docs):

| Service | GCO path under test | Depth |
|---|---|---|
| DynamoDB | `TemplateStore`/`WebhookStore`/`JobStore`/`InferenceEndpointStore`; `central_queue_worker` dispatch passes (worker-index discovery, fenced claims, transitions, gated deferrals, failure persistence); `capacity-poller` snapshot writes; the vector store (the stack's exact vector-index `UpdateTable`, `vector-ingest` writes, `SearchVectors` ranking, `INCLUDE` projection and inline `source` filter through `VectorStoreClient`, and the backfilling-index `ValidationException` the client maps to "still building") | Meaningful behavior: conditional writes, GSIs, vector indexes, pagination, waiters |
| SQS | `JobManager.submit_job_sqs` producer path (CloudFormation-discovered queue, envelope schema) and the `queue_processor` consume path, queue+DLQ redrive pair — including the produce→consume contract over one real queue | Meaningful behavior incl. server-side redrive to the DLQ |
| S3 | `CostMonitor` Parquet reports; presigned URLs | Meaningful behavior incl. `head_object` idempotency |
| Secrets Manager | `auth_middleware` token load + rotation stages; `secret-rotation` Lambda four-step protocol; the backend TLS root CA state `tls-certificate-manager` keeps; the PCS Slurm backend's version-pinned JWT signing-key read (`PcsBackend`: base64 and binary keys, a rotation moving the pin, a version the secret no longer has) | Meaningful behavior (staging labels, promotion, per-token idempotency) |
| CloudFormation | `GCOAWSClient` discovery; harness fingerprints; `cross-region-aggregator` bridge discovery; E2E CDKToolkit/`cdk list` | Stack materialization, outputs, waiters, tags, fail-closed + bounded-stale discovery (see gaps) |
| STS | preflight/emulator identity verification | Control plane (identity echo) |
| EC2 | enabled-region discovery; VPC/subnet scaffolding for ALB fixtures; `capacity-poller` partial-signal path (only `DescribeSpotPriceHistory` answers) | Control plane (see AZ-id and capacity-API gaps) |
| SSM | `aws_ssm` helpers; CFN-provisioned parameters; the backend TLS certificate registry and trust bundle; `cli.pcs_login.read_file`'s `SendCommand` + `GetCommandInvocation` poll against a command the emulator registers but never runs | Meaningful behavior; a registered command stays `Pending`, which is the read's deadline path (gap 5 for the public parameters) |
| Step Functions | `helm-orchestrator` provider (start/adopt/fence), `helm-installer` teardown provider (ordered delete, drain, `is_complete`) | Meaningful behavior: named executions, `ExecutionAlreadyExists` adoption, stop confirmation, Fail-state error/cause |
| ELBv2 | `regional-api-proxy` ownership validation; `ga-registration` tag/hostname ALB discovery | Meaningful behavior: real internal ALBs, tags, fail-closed rejections |
| ECR | `image-lookup` adopt-or-create custom resource | Meaningful behavior in CI (create/adopt/delete); local Finch hosts skip (gap 2) |
| ACM | `tls-certificate-manager` across `gco upgrade` (`test_floci_backend_tls_upgrade.py`): released managers read from their git tags and this commit's create, upgrade, roll back, renew and delete each Region's leaf, with the root in Secrets Manager and the registry and trust bundle in SSM | Meaningful behavior: tagged imports, key-type filters, reimports into one ARN, deletes; the listing lag, the fixed key type and the in-use refusal are modeled (gap 8) |
| EKS / Lambda / Logs / IAM / KMS / API Gateway / Tagging API | Harness inventory scanners; the baseline's Transaction Search record (Logs resource policies and the span log groups; its X-Ray read is shimmed, gap 1); the HyperPod preflight's EKS access-mode check against mock-mode clusters created in `API` and `CONFIG_MAP` mode | Control-plane list/describe only |
| AWS PCS | `cli.pcs_login` (`stack_outputs`, `find_login_node`: the regional stack's `Pcs*` outputs, the running instance tagged `aws:pcs:compute-node-group-id`, every undeployed shape's remedy); the harness inventory's `pcs` scanner placed by the public Region parameters | The PCS API is absent (gap 6): the login-node path never calls it, the scanner's `ListClusters` is shimmed to the empty page, and `cli.pcs_preflight` / the backend's `GetCluster` stay in the unit suite |
| SageMaker | `cli.hyperpod_preflight.run_preflight` (agent-image table, the node-AMI tree for the EKS minor, Service Quotas, zone, EKS access mode, the shimmed cluster-name check) and `cli.hyperpod_status` (`Hyperpod*` outputs, a published cluster SageMaker refuses to describe) | HyperPod and training-plan operations are not modeled (gap 4): every refusal lands on the documented path — a `could not check` warning in the preflight, a `HyperpodStatusError` naming stack, cluster and SageMaker's answer in the status. The emulator's SSM carries none of AWS's public parameters, so the `kubernetes-version` check reads an empty AMI tree and warns rather than passing |
| Service Quotas | The HyperPod preflight's `<type> for cluster usage` quota listing | A real `sagemaker` quota page without those quotas, which the preflight must read as "not a HyperPod instance type here", not as a pass |
| CloudWatch | `metrics_publisher`; `traffic-dial-controller` decision metrics and its no-datapoints `GetMetricData` hold | Accepts writes (no query assertions); an empty query answer drives the controller's fail-safe hold for real |

Still mocked (unit layer only): Kubernetes API interactions (kind E2E owns
live-cluster behavior), Bedrock advisors, Cost Explorer analytics, Cognito
analytics users, SageMaker/EFS/FSx cleanup paths (`analytics-cleanup`,
`analytics-presigned-url`), CloudFormation drift detection
(`drift-detection`; `DetectStackDrift` is absent from the emulator), the
Global Accelerator and EKS halves of `ga-registration`, the Global
Accelerator half of `traffic-dial-controller` (its SSM and CloudWatch halves
run here; see `test_floci_traffic_dial.py`), the PCS API (`cli.pcs_preflight`,
`PcsBackend`'s `GetCluster`, the `pcs-lookup` custom resource; gap 6), the
HyperPod and training-plan halves of SageMaker (`cli.capacity.training_plans`,
the `hyperpod` live-validation check; gap 4), and every
kubeconfig-dependent Lambda path (`kubectl-applier-simple`, the
`helm-installer` worker): the layer runs EKS in
Floci's metadata-only mock mode, which has no Kubernetes API server, so
in-cluster behavior cannot be exercised honestly.

## Known emulator gaps

Each gap below was probed empirically, last against Floci 2.7.0 on 2026-12-22.
Gaps 1, 4, 5 and 6 have narrow, documented answers in `tests/_floci_gap_shims.py`: a botocore `before-send` handler per read-only operation, with production code untouched, which harness subprocesses receive through `tests/_floci_sitecustomize/`.

Three gaps this list used to carry are closed:

- **Availability Zone ids** (Floci 2.4.0): `DescribeAvailabilityZones` reports the canonical ids (`use1-az3`, not `us-east-1-az3`) and honors the `zone-id` filter, so the regional stack's fail-closed resolution runs against the emulator unshimmed.
- **CloudFormation `GetStackPolicy`** (Floci 2.6.0): its responses carry the `GetStackPolicyResult` wrapper botocore parses, an empty result for a stack without a policy and the body after `SetStackPolicy`.
  Floci 2.4.0 omitted the wrapper, so botocore's parser raised `KeyError`; the harness inventory's stack scanner now reads the policy unshimmed.
- **Step Functions `ListExecutions` under `statusFilter=RUNNING`** (Floci 2.6.0): a stopped execution reports `ABORTED` and leaves the `RUNNING` list, where 2.4.0 kept listing it.
  `test_floci_lambda_orchestration.py` now proves the teardown drain's eventually-reports-zero contract over the wire: a second drain stops nothing.

1. **X-Ray `GetTraceSegmentDestination`** is not modeled: it answers `UnknownOperationException`.
   Floci 2.5.0 added X-Ray traces, trace summaries, the service graph and sampling rules (`GetSamplingRules` and `GetTraceSummaries` answer), but not the Transaction Search destination.
   The harness's baseline records each Region's trace segment destination before anything deploys, so the Transaction Search state a run changes can be restored.
   The shim answers `GetTraceSegmentDestination` with what a fresh account returns (`XRay`, `ACTIVE`: Transaction Search never enabled, which a fabricated emulator account cannot have done); the restore logic keeps its coverage in patched-client unit tests.
   CloudWatch Logs `DescribeResourcePolicies`, the baseline's other Transaction Search read, is modeled by Floci and needs no shim.
   Global Accelerator, absent through Floci 2.0.1, is modeled since 2.2.0, so the harness's GA scanner runs against the emulator unshimmed.
2. **ECR image operations** are proxied to a `registry:2` container Floci starts through a Docker socket in the emulator container.
   The `floci:integration` job mounts the runner's socket so the `image-lookup` paths run for real in CI.
   Under Finch/containerd-only local setups (no socket to mount) Floci 2.7.0 still records `CreateRepository` but answers `ServerException` on `DescribeImages` ("no Docker daemon is reachable from Floci") and `DeleteRepository` ("Backing registry unreachable"); before 2.4.0 the create itself failed with `InternalFailure`.
   Those tests skip themselves with that reason, probing from a throwaway emulator account so the undeletable canary repository never lands in the session's account, where the harness inventory tests describe every repository's images.
3. **EC2 capacity APIs**: `GetSpotPlacementScores` and `DescribeCapacityBlockOfferings` reject with `UnsupportedOperation`, while `DescribeSpotPriceHistory` answers an empty history (Floci 2.2.0 through 2.7.0; earlier releases rejected all three).
   No shim: the capacity poller recording that one authoritative signal, and nothing for the probes that failed, is the production behavior under test; the all-probes-fail path stays in the unit suite.
4. **SageMaker HyperPod and training plans** are not among the SageMaker actions Floci 2.7.0 models: `ListClusters`, `DescribeCluster`, `ListClusterNodes`, `CreateCluster`, `ListTrainingPlans`, `DescribeTrainingPlan` and `SearchTrainingPlanOfferings` all answer `ValidationException: Action <name> is not supported`.
   The harness inventory lists every Region's HyperPod clusters to prove the project's absent, so the shim answers `ListClusters` with the empty page real AWS returns for an account with no HyperPod clusters, which an emulator account is, since `CreateCluster` is not modeled either.
   Nothing else is shimmed: `test_floci_hyperpod_preflight.py` proves each refusal lands on the documented path (a warning in the preflight, a named `HyperpodStatusError` in the status), and the scanner's ownership matching, the `hyperpod` live-validation check and the training-plan commands keep their coverage in patched-client unit tests.
5. **The public global-infrastructure parameters** are not served: `GetParametersByPath` under `/aws/service/global-infrastructure/` answers an empty page.
   botocore names no Region for AWS PCS (the service ships only an endpoint ruleset), so the harness inventory reads PCS's Regions from `…/services/pcs/regions` and fails the collection closed when nothing names one, the fix for live runs that had scanned PCS in zero Regions while reporting the scanner complete.
   The shim answers that one path with a fixture list (the Regions the emulator enables, deliberately not a copy of AWS's: production reads the live parameters, so there is no list to keep in sync) and lets every other parameter read reach the emulator.
6. **AWS PCS** is absent from the catalog entirely: `ListClusters`, `GetCluster` and `CreateCluster` answer `UnknownOperationException`.
   The shim answers `ListClusters` with the empty page so the inventory's `pcs` scanner runs in the Regions gap 5 names.
   `cli.pcs_preflight`, `PcsBackend`'s `GetCluster` and the `pcs-lookup` custom resource keep their coverage in patched-client unit tests, while the parts of the PCS feature that never call the PCS API (the login-node finder over CloudFormation, EC2 and SSM, and the backend's Secrets Manager key read) run here for real (`test_floci_pcs_login.py`, `test_floci_pcs_backend.py`).
7. **PCS's system tag cannot be fabricated.** PCS stamps `aws:pcs:compute-node-group-id` on every compute node group instance, and the login-node finder filters on it.
   Floci models no PCS to do the stamping, and since 2.3 it refuses caller-set `aws:` keys the way EC2 does (`InvalidParameterValue: Tag keys starting with 'aws:' are reserved for internal use`, on `RunInstances` and `CreateTags` alike).
   No shim: `test_floci_pcs_login.py` launches its instances under a stand-in key and points the finder's filter at it, so the filter, state and newest-first logic run for real while the production key's spelling stays pinned in the unit suite (`test_pcs_login.py`).
8. **ACM is strongly consistent, and lenient where real ACM is not.** A deleted certificate leaves `ListCertificates` at once, where real ACM went on listing one after its delete returned, which is what failed `gco upgrade` from v9.9.0 to v9.10.0 and v9.10.1.
   A reimport into an existing ARN may change the key type, which real ACM refuses.
   Floci does refuse a certificate that is not valid yet, as ACM does, and answers `ResourceNotFoundException` for every call on a deleted certificate.
   It also tracks which load balancers use a certificate: while an ALB HTTPS listener uses one, `InUseBy` names the load balancer and `DeleteCertificate` answers `ResourceInUseException`; once the listener is deleted, `InUseBy` is empty and the delete succeeds.
   `test_floci_backend_tls_upgrade.py` models the listing lag and the key-type refusal with botocore event handlers on the managers' session: the listing names each deleted certificate for 30 more seconds, and a key-type change is refused.
   A third handler refuses the delete of a certificate the test marks as in use, which stands in for the regional ALB listeners the test does not create.
   Its first test proves the model reproduces the v9.10.1 failure, so the upgrades that pass after it mean something.
9. **API Gateway security policies** are not modeled: `CreateRestApi` accepts any `securityPolicy` and `endpointAccessMode` and returns neither.
   The deploy's TLS policy check (`cli/stacks/api_tls.py`) creates and deletes a REST API with the stacks' policies to learn whether a Region offers them, so against the emulator it would pass whatever it asked for.
   It keeps its coverage in fake-client unit tests (`tests/test_api_tls_policy_check.py`).

## Where the E2E stops, and why

`floci:e2e:release-validate` runs the complete preflight → baseline path of
the real harness: git identity pinning, STS account verification, region
discovery, a full `cdk list` (which synthesizes the entire five-stack app),
per-region CDKToolkit health checks, refusal of pre-existing project stacks,
protected-baseline and Transaction Search baseline capture, report/checkpoint
writing, and PARTIAL-status semantics — plus the negative proof that an
account mismatch fails the run.
The run is started with `--eks-capabilities all`, so that synth also proves
the [EKS Capabilities](EKS_CAPABILITIES.md) leg's pre-deploy shape: the
run-scoped ACK and kro overrides ride in the CDK context of the real
`cdk list`, and the static identity records them.

The `deploy` action and everything behind it (topology, job lifecycles,
destroy of a deployed topology) is not run against the emulator. Reasons,
by category:

- **Fundamental:** the deployment's core is an EKS cluster with GPU
  nodepools, Karpenter, ALB Gateway routing, and IRSA; no emulator
  meaningfully reproduces that, and pretending otherwise would test the
  emulator, not GCO. The kind E2E (`integration:kind:cluster-e2e`) owns
  live-Kubernetes behavior; the real harness owns AWS behavior.
- **Floci limits:** CDK asset publishing needs ECR + Docker-in-Docker depth
  and CloudFormation coverage for several dozen resource types (EKS custom
  resources, WAF, Aurora, FSx) that are untested territory; each would need
  its own verification before we could trust a green result.
- **CI budget:** one full synth already costs ~5 minutes; a six-stack
  deploy attempt with container builds would multiply that for coverage of
  uncertain value.

## Updating the Floci version

1. Pick the new tag and resolve its digest:
   `docker manifest inspect floci/floci:<tag>`.
2. Update the two `image:` pins in `.github/workflows/floci-tests.yml` and
   the version references in this document.
3. Re-probe the documented gaps: run the Floci suite locally; if a shimmed
   operation now parses/exists upstream, delete the corresponding shim in
   `tests/_floci_gap_shims.py` (and this document's row). The E2E fails
   loudly if a new gap appears.
4. There is no automatic bump: Dependabot's docker ecosystem watches only the
   Dockerfile directories (`/`, `/service_images` and the two container
   Lambdas), not this workflow, so this pin moves deliberately, with the
   re-probe.
