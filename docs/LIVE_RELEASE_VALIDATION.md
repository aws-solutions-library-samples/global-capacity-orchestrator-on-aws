# Live Release Validation

Live release validation is a local operator process:

1. A developer checks out the exact commit locally.
2. They run `python -m scripts.live_release_validation` against a dedicated, disposable AWS validation account.
   The account is operator-supplied, not fixed: any empty, CDK-bootstrapped account you control qualifies, and `--expected-account` pins the run to it.
3. The harness deploys, validates, destroys, and writes local JSON and Markdown reports.
4. The developer reviews the result locally and posts a sanitized summary comment (run ID, exact SHA, overall status, per-action results) on the pull request.
   The full reports never leave the operator's machine.

There is deliberately no GitHub Actions workflow for this process. Ordinary CI runs only mocked/offline contracts and must never invoke the live harness.

This document is the operator runbook. If you are changing the harness itself —
adding a check, adding an action, or teaching it about a new owned resource
type — read [`scripts/live_release_validation/README.md`](../scripts/live_release_validation/README.md),
which covers the package layout, the layering rules, and where each kind of
change belongs.

## Table of Contents

- [When Live Validation Is Required](#when-live-validation-is-required)
- [Safety Model](#safety-model)
- [What `--actions all` Executes](#what---actions-all-executes)
- [Local Prerequisites](#local-prerequisites)
- [Run the Script Locally](#run-the-script-locally)
- [Tracing and Transaction Search](#tracing-and-transaction-search)
- [Reports and Pull Request Evidence](#reports-and-pull-request-evidence)
- [KMS Deletion Acknowledgment](#kms-deletion-acknowledgment)
- [Exact Local Resume](#exact-local-resume)
- [Cleanup, Retained Resources, and Recovery](#cleanup-retained-resources-and-recovery)

## When Live Validation Is Required

Use live validation when a change can affect deployed infrastructure or cross-service runtime behavior that mocked and offline CI cannot establish.
Apply the highest-risk row to mixed pull requests; a maintainer may also require a run when impact is uncertain.

| Decision | Typical changes |
|---|---|
| **Required** | CDK topology, CloudFormation resource lifecycle, deploy/destroy orchestration, retained-resource cleanup, IAM, networking, regional routing, EKS or Kubernetes runtime wiring, or deployed service/Lambda behavior whose correctness depends on real AWS integration |
| **Usually not required** | Isolated CLI behavior that fast mocked/offline tests fully validate; CI, workflow, or test-tooling-only changes; routine dependency bumps with no deployed runtime or infrastructure effect; documentation-only or test-only changes; and refactors with no behavior change |

The exemptions are risk-based, not filename-based.
A CLI change that deploys, destroys, or mutates live AWS resources still requires validation.
A dependency bump that changes a deployed image, AWS SDK behavior, CDK output, or runtime integration may require it.
Document the decision in the pull request using the template.
A pull request that changes a deployed path (`gco/`, `lambda/`, `service_images/`, the CDK app and context, the Python lock, the root npm graph or `cli/stacks/`) gets the `live-validation-required` label from the `pr:live-validation-label` job, and Dependabot's monthly `runtime` batch arrives with it; the label is a prompt to make the decision, not the decision.
If validation is required, follow this complete runbook locally; ordinary CI must never substitute for or launch it.

A change that can affect upgrading a running deployment from the previous release (stack names or what they retain, how the control plane stores its state, the teardown and deploy orchestration, the upgrade engine) also needs [upgrade validation](UPGRADE_VALIDATION.md), which deploys that release and runs its `gco upgrade` to the change.

## Safety Model

The harness creates and destroys paid AWS infrastructure.
Run it only with explicit authorization for the target account and only in a dedicated, disposable validation account.
"Dedicated" describes the account's condition, not its identity: any account you control with no other workloads and no pre-existing project resources qualifies, including a personal development account, and different operators may validate in different accounts.

- If the validation account is shared, acquire your team's exclusive lock for it first. Never run two validations concurrently against the same account.
- Use a clean, committed checkout of the exact branch and SHA under review.
- Use short-lived local AWS credentials whose account ID is known in advance.
- Never target a shared development, staging, or production account.
- A fresh run refuses pre-existing project CloudFormation stacks because it cannot prove ownership.
- Exact account, SHA, branch, absolute repository path, profile, action set, protected stacks, run ID, and KMS acknowledgment become checkpoint identity.
- Destructive cleanup requires persisted creation authority and exact live identity revalidation. A matching resource name is never ownership proof.
- Keep the local process running after a validation failure so guaranteed cleanup and final inventory can finish.

The harness never bootstraps an account. Every target Region must already contain a healthy, separately managed `CDKToolkit` stack.

## What `--actions all` Executes

Actions run in registry order. Selecting an individual action automatically includes its declared dependencies.

| Action | Depends on | Contract |
|---|---|---|
| `preflight` | None | Verify the clean Git checkout, local prerequisites (Session Manager plugin, free disk space), exact AWS account, topology profile, enabled Regions, bootstrap stacks, and project ownership boundary; before a `deploy`, run the [AWS PCS](PCS.md) account preflight (`gco stacks pcs preflight`'s checks: PCS offered in the Region, instance types and zones available, the cluster name free) for the block the run deploys and the [SageMaker HyperPod](HYPERPOD.md) one (`gco stacks hyperpod preflight`'s checks: the health-monitoring agent image published in the Region, the `for cluster usage` quotas, the EKS access-entry mode, the cluster name) |
| `baseline` | `preflight` | Capture protected CloudFormation and ECR state (ECR in the topology's Regions and in any other Region that already holds a project repository; see [Cleanup, Retained Resources, and Recovery](#cleanup-retained-resources-and-recovery)), plus every regional Region's [Transaction Search](#tracing-and-transaction-search) state: the X-Ray trace segment destination, the `gco-transaction-search-xray-access` CloudWatch Logs resource policy, and the `aws/spans` and `/aws/application-signals/data` log groups |
| `deploy` | `baseline` | Deploy the checked-in GCO topology, then prune the local CDK asset images it built |
| `topology` | `deploy` | Verify stacks, EKS, the global API and every regional API bridge, queues, and DynamoDB; require the owned internal ALB to materialize exactly one tagged HTTPS/IP target group for health-monitor, manifest-processor, and inference-proxy, each with HTTPS `/healthz` checks and only port-8443 traffic/health registrations (stale wrong-port draining targets must disappear), recording bounded ELBv2 convergence samples; require that ALB's HTTPS listener to use the `ELBSecurityPolicy-TLS13-1-3-PQ-2025-09` security policy (TLS 1.3 only, hybrid post-quantum key exchange preferred) and the Region's ACM leaf, whose key must be ECDSA P-384; require the global API and every regional bridge to carry the security policy `api_gateway.tls_security_policy` asks for, with endpoint access mode `BASIC` (under `legacy`, which leaves the APIs on API Gateway's default, they are recorded and not judged); and require `/api/v1/metrics` through the global API and every regional bridge to answer with the deployed health monitor's cluster reading, GPU counts included, with `gpu_percent` the share those counts give |
| `inference` | `topology` | Verify the deployed `api-tls-proxy` CPU request and active `ContainerResource` HPA target, then sequentially run six endpoints from separate digest-pinned images: vLLM baseline/HPA/Mooncake store, SGLang baseline/HPA, and Triton baseline. Require exact framework request/response schemas (vLLM's OpenAI `/v1/completions`, SGLang's native `/generate`, Triton's KServe v2 `/v2/models/identity/infer` echoing its input tensor), authenticated health and model identity (`/v1/models`, `/server_info` or `/v2/models/stats`), HPA ownership/stability, the store's Ready master plus a `configure-store` that rolls its pods, the Triton repository's upload to and removal from the model registry, its model cache on the `efs-claim` volume while it serves and gone once it is deleted, and two strong DynamoDB/full-Kubernetes absence observations for every incarnation. |
| `policy` | `topology` | `GET /api/v1/policy` reports all three admission layers per Region: the front-door caps, the per-container ceilings (the `LimitRange` for CPU and memory, the `gco-jobs-container-gpu-limit` admission policy for GPUs), and the namespace `ResourceQuota`. Asserted on the response body, because a Kubernetes read failure degrades to HTTP 200 with a per-namespace `status` and is invisible to a transport-level check. Also requires the project's own ECR hostnames in `trusted_registries`, which CDK appends at synth time. |
| `api` | `topology` | Run an authenticated API Job through its complete lifecycle. Once it completes, `GET /api/v1/jobs/{namespace}/{name}/pods` must report every container of each `Succeeded` pod the Job's UID owns as `terminated` with exit code 0 and ISO 8601 `startedAt` and `finishedAt` (kept as the lifecycle's `pods` evidence; their order is the container runtime's, and an [AWS Nitro Sandbox](NITRO_SANDBOXES.md) container has reported its exit before its start); `sqs`, `central-queue` and the scheduler probes end the same way |
| `sqs` | `topology` | Run a direct regional SQS Job through its complete lifecycle |
| `central-queue` | `topology` | Run the idempotent DynamoDB-backed queue lifecycle, bind the worker-persisted Kubernetes identity, and verify/delete that exact workload |
| `schedulers` | `topology` | Prove every enabled batch scheduler with a scheduling-gated workload: [Volcano](https://volcano.sh/) and [YuniKorn](https://yunikorn.apache.org/) probes complete only if the named scheduler binds their pods, the [Kueue](https://kueue.sigs.k8s.io/) probe only after admission through the deployed `gco-default` queue, and the Slurm probe submits a real batch job through [slurmrestd](https://slurm.schedmd.com/rest.html) with the operator-minted client token, requires `COMPLETED` on an autoscaled worker (the default partition starts at zero), and then requires the slurmdbd accounting record with its comment intact. The [AWS PCS](PCS.md) backend, deployed by every release run (see below), is proved through the GCO API alone: `GET /api/v1/slurm/backends` must list it `ACTIVE` with the REST API on under the configured name and Slurm version (and require a backend choice exactly when the Slinky cluster is on too), a batch job submitted with `backend=pcs` must reach `COMPLETED` on a node PCS launches from zero (the submission is checkpointed before the POST and with its job ID, so a resumed run waits for the job an interrupted attempt submitted, found by its run-scoped name when the answer was not saved, instead of submitting another), slurmdbd must record it with the caller attribution the API stamps into the comment, and `gco slurm output --backend pcs` must read the job's output file from the managed login node over SSM. Schedulers disabled in cdk.json are recorded as skipped with their configuration source unless force-enabled with `--optional-schedulers`; each `helm.<scheduler>.enabled` is read the way the stacks read it (a JSON boolean, or the deprecated string `"true"`; any other value fails the action, as it fails the synth); KEDA (proved end to end by `sqs`) and KubeRay (chart-level, its workloads are CRDs outside the manifest gateway) carry derived evidence |
| `hyperpod` | `topology` | Prove the [SageMaker HyperPod](HYPERPOD.md) capacity every release run deploys (see below): SageMaker must describe the stack's cluster `InService` with its instance group at the target count and its instance `Running`; a Job labelled for the `gco-hyperpod` Kueue queue and requesting one GPU must complete through the GCO API, which proves the queue admitted it onto the HyperPod flavor and the device plugin pinned to those nodes advertised the GPU; and the API's placement report must put the pod on a `hyperpod` node |
| `sandboxes` | `topology` | Prove [AWS Nitro Sandboxes](NITRO_SANDBOXES.md) through the GCO API: a Job with `runtimeClassName: isolated-sandbox`, queued to the deployed `gco-default` Kueue queue, must complete, which needs the API's sandbox admission (including its check for the cluster's `isolated-sandbox` RuntimeClass), `gco-cluster-queue` admitting a workload that carries the `eks.amazonaws.com/nitro-sandbox` slot, and EKS Auto Mode provisioning a sandbox-capable node. The pod prints its marker only when its disks are virtio-blk devices, which a container on a Nitro instance sees only inside a sandbox. Skipped with the minor below EKS 1.36; in a Region without Nitro Sandboxes the API refuses the Job and names the missing RuntimeClass, and the action fails |
| `keep-warm` | `topology` | Prove the [keep-warm GPU pool](GPU_KEEP_WARM.md) in the first Region: two one-GPU Jobs selecting `gco.aws/keep-warm` and pinned to one on-demand instance type run back to back through the GCO API, and the second must run on the node the first left idle, on `gpu-keep-warm-pool`, while the pool's NodeClaims (read through the tunnelled kubectl session) gain none. Get Job must then report the first Job's idle interval on that node closed as `reused` within the window, and once the node is gone the second Job's closed as `reclaimed` after about one cdk.json `gpu_keep_warm.window` (no less than the window less 30 seconds and no more than 15 minutes over it), carrying the deployed window. Both Jobs are deleted when the records check out; a failed check leaves them to the run's teardown |
| `pod-terminations` | `topology` | Prove the health monitor keeps how each Job pod ended on its Job ([API.md](API.md#get-job), `pod_terminations`) in the first Region: one Job, submitted through the GCO API, runs a container the kernel kills at its 16 MiB memory limit, and Get Job must record its pod as `OOMKilled` with exit code 137 on an EC2 instance, with the instance type, capacity type and zone the pods route placed it on. The tunnelled kubectl session then deletes the pod, as the pod garbage collector does once a node is gone, and once Get Job Pods lists it no more, Get Job and Get Job Pods must report the same record with the deletion. A second Job's running pod is evicted through the Eviction API, as an EKS Auto Mode drain of a reclaimed Spot node evicts it, and once it is gone its record must carry the `DisruptionTarget` reason `EvictionByEvictionAPI` and exit code 143. The deletion and the eviction carry the pod's UID as a precondition. Both Jobs are deleted when the records check out; a failed check leaves them to the run's teardown |
| `opencost` | `topology` | Require every Region's [OpenCost](https://opencost.io/) to be healthy and returning allocation data, then generate an ad-hoc cost report and confirm its [Parquet](https://parquet.apache.org/docs/) object in the cost report bucket (passes with a note when cost monitoring is disabled in cdk.json) |
| `convergence` | `topology` | Require stable SQS, DLQ, and DynamoDB convergence |
| `tracing` | `topology` | Prove the API services' OpenTelemetry spans reach [Transaction Search](#tracing-and-transaction-search) in every Region: the X-Ray trace segment destination must be `CloudWatchLogs` and `ACTIVE`; authenticated API traffic then reaches health-monitor (`/api/v1/metrics`), manifest-processor (`/api/v1/policy`), and, with cost monitoring on, `/api/v1/cost/status`; and a bounded (15-minute) CloudWatch Logs Insights poll of the `aws/spans` log group must find spans for each expected `service.name` and at least one trace in which a cost-monitor span joins the manifest-processor trace that called it. inference-proxy spans are required in the `inference` action's Region, from that action's start, and skipped with the reason elsewhere; every other service's spans count only from this action's own traffic, so spans the actions in between left cannot stand in for it. Evidence is counts only. Passes with a note when `tracing.enabled` is false |
| `analytics` | `topology` | Prove the [analytics environment](ANALYTICS.md) every release run deploys (see below) through the real `gco analytics` commands: `doctor` passes; `users add` refuses a name SageMaker cannot use as a profile name, and the presigned-URL Lambda refuses one Cognito accepts with HTTP 400 `UnsupportedUsername`; a user added with a temporary password chooses a new one at the first `studio login` and signs in with it again, each time getting a presigned Studio URL for the domain, and the profile the Lambda created is `InService`, tagged with the user's Cognito `sub` and given `/home/<username>` on `Studio_EFS`; a private JupyterLab space on that profile with `Studio_EFS` attached starts an app whose lifecycle configuration lists and writes that directory as the notebook user and reports what it saw to the Studio-only bucket; after `users remove --keep-studio-profile` the same name, added again, is refused with HTTP 403 `UserProfileOwnedByAnotherUser`, and `users remove` leaves that profile in place; `users remove` deletes a second user's profile with its space; and `iam:SimulatePrincipalPolicy` allows the Studio execution role Logs Insights queries on each Region's Container Insights application log group, the job queues, the Studio-only bucket and the Studio EFS, and denies a query on another log group. The first user's profile, space and running app are left for `destroy`. Passwords reach the CLI through its environment variables, and no password or presigned token is recorded |
| `platform-workloads` | `topology` | Through the tunnelled kubectl session, require every Region's `gco-system` services to meet the [Platform Workload Contract](../lambda/kubectl-applier-simple/manifests/README.md): health-monitor, manifest-processor, inference-monitor, inference-proxy (and cost-monitor when cost monitoring is configured) converged at their current generation with every live container at zero restarts after the whole run's traffic; each multi-replica service's PodDisruptionBudget at `maxUnavailable: 1` and currently allowing a disruption; the inference-proxy HPA present, targeting its Deployment, and able to scale, and the manifest-processor HPA present exactly when `manifest_processor.autoscaling.enabled`; and `kube-system/amazon-vpc-cni` carrying the value rendered from `eks_cluster.network_policy_enforcement`. In the same session the internal PKI must be sound: the `gco-internal-ca` ClusterIssuer and its `cert-manager/gco-internal-ca` CA Certificate `Ready`, every GCO leaf Certificate the configuration deploys (`health-monitor-tls`, `manifest-processor-tls`, `inference-proxy-tls`, `inference-monitor-tls`, `gco-inference-tls`, plus `cost-monitor-tls` and `opencost-tls` with cost monitoring, `grafana-tls` and `gco-monitoring-trust` with cluster observability, and `mlflow-tls` and `trust-manager/gco-internal-ca-source` with MLflow) `Ready` with `spec.issuerRef` naming the `gco-internal-ca` ClusterIssuer, the CA and every one of those leaves asking for an ECDSA P-384 key, and the retired `gco-api-selfsigned` Issuer gone |
| `network-posture` | `topology` | Prove the shipped NetworkPolicies decide traffic on the live cluster: from run-labelled, digest-pinned probe Jobs, same-namespace `gco-jobs` traffic, the inference-monitor's TLS metrics port (`https://…:9443/metrics`), HTTPS egress from `gco-jobs`, the node's EKS Pod Identity Agent (`http://169.254.170.23/v1/credentials`, the credential path behind `gco-service-account`) from `gco-jobs`, and a stand-in model pod's `:8443` in `gco-inference` from a peer there carrying `gco.io/type: inference` (the positive control that makes that pod's blocked verdicts below the policies' answer) must be reachable, while cross-namespace ingress into `gco-jobs` and `gco-system`, the cost-monitor's `:8443` from anything but manifest-processor, a stand-in model pod's `:8443` in `gco-inference` from `default` and `gco-jobs`, the same stand-in started without its `gco.io/type: inference` label from `default` (no allow rule selects such a pod, so the namespace's default deny answers; the same positive control shows that pod shape serving), and port-80 egress from `gco-jobs` to the internet must be blocked. The loopback-bound plaintext ports (inference-monitor `:9090`, cost-monitor `:8080`) must not answer on the pod network, and `GET /api/v1/cost/status` must answer 200, which manifest-processor only does after reaching cost-monitor on `:8443` over verified TLS; inference-proxy's own leg to the model pods is proved by the `inference` action's served requests. Each probe reports the steady state of its connection (one answer held for 30 seconds, after at least 45 seconds), because the VPC CNI admits a new pod's traffic until its policies attach; the changes of answer it saw are kept as evidence. A probe an interruption evicted is re-run once, and a listener that did not last the matrix fails the action by name. Deny verdicts are recorded as skipped when cdk.json sets `eks_cluster.network_policy_enforcement: false`, and the cost-monitor probes when cost monitoring is disabled; every probe and listener is deleted before the action returns |
| `eks-capabilities` | `topology` | Prove the opt-in [EKS Capabilities](EKS_CAPABILITIES.md) the run deployed with: every enabled AWS-managed capability (ACK, kro) attached to each Region's cluster and `ACTIVE` with no drift from the configuration, judged by the same merge `gco stacks capabilities status` prints. AWS API only; what the capabilities do inside the cluster, and the self-managed Argo CD and Crossplane add-ons, are proved by the [example harness](EXAMPLE_VALIDATION.md). Passes with a note when no type is enabled |
| `destroy` | `deploy` | Remove all exactly run-owned infrastructure in dependency order, then wait for the EC2 instances AWS PCS launched to finish terminating and for their tagged root volumes to start deleting (EC2 shows the instances as `shutting-down` after their node groups are gone, and EBS deletes a `DeleteOnTermination` volume only once its instance is `terminated`; the final inventory counts a `shutting-down` instance and an `in-use` or `available` volume as present, and accepts a volume EBS already reports `deleting` or `deleted`). The teardown's sweeps (the EBS volumes the CSI driver left, the add-on and traffic-dial parameters GCO writes under `/<project>/` at runtime, and the IAM role and instance profile every `--via-ssm auto` bastion of the project shares) are part of it: a sweep that reports an error fails that teardown attempt, which is retried, and a resumed run that finds the stacks already gone runs the sweeps itself before the retained-resource cleanup. The retained-resource cleanup then deletes the Studio lifecycle configuration the `analytics` action created, which stays attached to the profile that action left until the analytics stack's teardown deletes the profile, and requires the Studio domain's SageMaker-managed home EFS, which carries no project tag, to be gone |
| `final-inventory` | `destroy` | Prove target-stack absence, accepted retained resources, exact protected-baseline preservation, no project resource left (Parameter Store included: every parameter under `/<project>/`, tagged or not; and every API Gateway execution-log group of a REST API the run owned, see [Cleanup, Retained Resources, and Recovery](#cleanup-retained-resources-and-recovery)), and a Transaction Search state matching the baseline |

Every GCO API call the harness makes waits out the global API's per-IP AWS WAF rate rule (`waf.per_ip_rate_limit` requests per five minutes, 100 by default).
A busy action can cross it from the one machine the harness runs on, and API Gateway then answers `403` with `{"message":"Forbidden"}` before anything reaches GCO.
The harness sends such a request again every 30 seconds for up to seven minutes, which outlasts the rule's window, and fails as before when the block lasts longer.
Any other `403` is returned at once.

The `opencost` action keeps production mutating requests single-attempt.
In the exclusive disposable validation account only, it retries once after 15 seconds when—and only when—the bridge returns the exact ambiguous `504 Gateway timeout` shape produced after one upstream attempt.
Before each non-idempotent POST, the checkpoint records a `started` intent; immediately after every HTTP response, it records bounded outcome metadata, and a validated successful report is then persisted separately.
Checkpoint loading rejects duplicate JSON keys and non-object state, and every existing regional report journal is validated before any new report request.
Fresh and cached report evidence must identify the expected source Region, deterministic project/account/monitoring-Region bucket, and canonical Region-qualified ad-hoc key.
Resume fails closed without another POST for corrupt state, an unresolved `started` intent, or a successful HTTP outcome whose report was not durably validated.
A qualifying timeout makes `duplicate_possible=true` permanently sticky because the first backend operation may finish after the bridge deadline and create one additional ad-hoc object; teardown and final inventory still have to account for the run completely.

The smoke Jobs behind `api`, `sqs`, `central-queue`, `schedulers`, `hyperpod`, `sandboxes`, `keep-warm` and `pod-terminations` (`scripts/live_release_validation/manifests/*-smoke-job.yaml`) run with `backoffLimit: 0`, so a workload that exits non-zero fails its action on the spot, plus a `podFailurePolicy` that ignores a pod carrying the `DisruptionTarget` condition.
That condition is what an Eviction API drain leaves behind, and EKS Auto Mode consolidates nodes while the run is in progress —
the inference matrix leaves spare capacity behind it, and one run lost `central-queue` to a busybox pod that was bound to a node two seconds before Auto Mode began draining it, evicted while running, and counted as the Job's single allowed failure even though its container had already exited 0.
With the policy the Job replaces a disrupted pod instead.
The `pod-terminations` Jobs keep both settings, but their pods are meant to end badly: the OOM Job's failure is what the action checks, and the eviction the action makes is a disruption the policy ignores, so that Job replaces the evicted pod and keeps running until the action deletes it.
The network-posture probe and listener Jobs carry no such policy, because their verdicts depend on one pod's uninterrupted connection and a quietly replaced pod would hide the disruption.
They carry `karpenter.sh/do-not-disrupt` and prefer on-demand capacity instead, and the action handles what still gets through: a later run lost the HTTPS egress probe to an Auto Mode interruption 46 seconds into its sampling and then waited out the full pod timeout on a pod that no longer existed.
Now a probe whose Job failed with no pod left, or whose pod carries `DisruptionTarget` without a verdict exit code, is read at once and re-run once from a fresh Job, and a second disruption is reported as one.
A listener or inference-monitor pod that did not last the matrix fails the action by name, since every verdict dialed against it is void.

The `configured` profile accepts the number of regional Regions already in `cdk.json`.
`single-region` requires exactly one regional Region.
`multi-region` requires at least two.
A multi-Region run reaches each Job through its own Region's regional API bridge, which every deployment has, so each observation is attributable to one Region; a single-Region run in the `aws` partition drives the global API, the path an unpinned `gco` call takes, and other partitions use the bridge.
The `topology` action checks the health of every regional bridge.
`api_gateway.regional_api_enabled` no longer changes the bridges, and the harness accepts a `cdk.json` with or without it.

## Local Prerequisites

Use macOS or Linux with:

- Python 3.14;
- Node 26 and the exact npm version declared in `package.json`;
- Docker available to CDK asset bundling;
- at least 20 GiB free on the checkout, the report directory, and the home volume (where Docker Desktop and Podman keep their image stores) — `deploy` builds every service image locally and the checkpoint grows to tens of megabytes; `--min-free-disk-gib` adjusts the floor and `0` disables it.
  Under Finch the image store is the VM's own data disk, which the floor does not measure: check and reclaim it as [TROUBLESHOOTING.md → Image Builds Run Out of Space or Memory in the Finch VM](TROUBLESHOOTING.md#image-builds-run-out-of-space-or-memory-in-the-finch-vm) shows.
  The run points every CDK CLI invocation (its `TMPDIR`, and only its) at the run's own `gco-live-<run-id>-*` scratch directory under the system temporary directory and removes it when the run ends, so the `cdk.out*` cloud assemblies the CDK CLI keeps after each successful `list`, `destroy` and single-stack `deploy` (over a hundred megabytes each, some seventy per run) never outlive the run;
  after a hard kill, that directory is the first thing to delete;
- a checkout made under the default `umask 022`, so its deployable sources (`lambda/`, `gco/`, `service_images/`, `pyproject.toml`, `requirements-lock.txt`) are readable by every user — see [Deploy Refuses Owner-Only Sources](TROUBLESHOOTING.md#deploy-refuses-owner-only-sources-restrictive-umask);
- AWS CLI plus the Session Manager plugin on `PATH` whenever a cluster-facing action — `inference`, `platform-workloads`, or `network-posture` (so also `--actions all`) — is selected;
- the repository's pinned CDK CLI and Python CDK dependencies;
- short-lived AWS credentials for the isolated validation account; and
- healthy CDK bootstrap stacks in every Region targeted by `cdk.json`.

From the clean repository root, install the pinned toolchain:

```bash
python3 .github/scripts/use_pinned_npm.py package.json
npm ci --ignore-scripts --no-audit --no-fund
export PATH="$PWD/node_modules/.bin:$PATH"
python -m pip install ".[cdk]"
session-manager-plugin --version
```

The main `preflight` action performs the same plugin lookup before `deploy` whenever a cluster-facing action is selected, so a missing local tunnel prerequisite cannot strand a newly deployed topology before cluster validation begins.
It also measures free disk space at the same point: a host that fills up mid-deploy fails an image build and then the checkpoint write, and that second failure aborts the guaranteed cleanup, so the floor is enforced before anything is created.
When `deploy` is selected it then refuses a checkout whose deployable sources other users cannot read (the same check `gco stacks deploy` runs), naming the paths and the `chmod` that fixes them, before the first AWS call.
After each `deploy` the harness removes the local `cdkasset-*` tags (and their bootstrap ECR repository tags) of the images it just published, plus dangling build layers, and records what it removed in the deploy evidence;
it removes them by tag, never by image ID, so images an operator keeps in the local store for other purposes are never touched, including a CDK asset image the operator also gave a tag of their own.

A cluster-facing action's session keeps its tunnel carrying traffic.
A Session Manager port-forward can stall with its local listener still accepting connections, so a watchdog completes a TLS handshake through the tunnel every 30 seconds and reopens a stalled or exited session on the same local port through the same bastion,
and a kubectl call the tunnel broke, or that timed out on it, is repeated once the tunnel is back (see [Keeping the tunnel up](../scripts/example_job_validation/README.md#keeping-the-tunnel-up)).

Select local credentials and verify their identity before authorizing a run:

```bash
export AWS_PROFILE="gco-live-validation"
aws sts get-caller-identity
```

Confirm that the returned account is the dedicated validation account, that the configured Regions are enabled, and that no project stacks from another run remain.
Credential permissions should be scoped to the validation account and the current CDK templates and harness operations rather than using a general production administrator identity.

## Run the Script Locally

Choose a durable report directory outside the checkout.
The harness writes its checkpoint before preflight, so placing an unignored report directory inside the repository would make the worktree dirty and correctly fail validation.

```bash
export EXPECTED_ACCOUNT="123456789012"
export EXPECTED_SHA="$(git rev-parse HEAD)"
export EXPECTED_BRANCH="$(git symbolic-ref --short HEAD)"
export RUN_ID="local-$(date -u +%Y%m%dT%H%M%SZ)-${EXPECTED_SHA:0:12}"
export REPORT_DIR="$HOME/gco-live-release-validation-reports/$RUN_ID"
# Operator-verified immutable runtime inputs. Both adapters are mandatory;
# each model revision is the full 40-hex Hugging Face commit, not a branch/tag.
# The vLLM model must serve /v1/systemone and /v1/decisions (a Qwen3 model such as Qwen/Qwen3-0.6B).
export INFERENCE_REGION="us-east-1"
export INFERENCE_VLLM_IMAGE="registry.example/vllm@sha256:<64-lowercase-hex-digest>"
export INFERENCE_VLLM_MODEL_ID="publisher/qwen3-vllm-model"
export INFERENCE_VLLM_MODEL_REVISION="<40-lowercase-hex-model-commit>"
export INFERENCE_SGLANG_IMAGE="registry.example/sglang@sha256:<64-lowercase-hex-digest>"
export INFERENCE_SGLANG_MODEL_ID="publisher/sglang-model"
export INFERENCE_SGLANG_MODEL_REVISION="<40-lowercase-hex-model-commit>"
export INFERENCE_TRITON_IMAGE="nvcr.io/nvidia/tritonserver@sha256:<64-lowercase-hex-digest>"

python -m scripts.live_release_validation \
  --repo-root "$PWD" \
  --expected-account "$EXPECTED_ACCOUNT" \
  --expected-sha "$EXPECTED_SHA" \
  --expected-branch "$EXPECTED_BRANCH" \
  --profile configured \
  --actions all \
  --inference-region "$INFERENCE_REGION" \
  --inference-vllm-image "$INFERENCE_VLLM_IMAGE" \
  --inference-vllm-model-id "$INFERENCE_VLLM_MODEL_ID" \
  --inference-vllm-model-revision "$INFERENCE_VLLM_MODEL_REVISION" \
  --inference-sglang-image "$INFERENCE_SGLANG_IMAGE" \
  --inference-sglang-model-id "$INFERENCE_SGLANG_MODEL_ID" \
  --inference-sglang-model-revision "$INFERENCE_SGLANG_MODEL_REVISION" \
  --inference-triton-image "$INFERENCE_TRITON_IMAGE" \
  --confirm-inference-deployment \
  --run-id "$RUN_ID" \
  --report-dir "$REPORT_DIR" \
  --checkpoint "$REPORT_DIR/checkpoint.json" \
  --confirm-kms-key-deletion
```

This command performs real AWS deployment and deletion. Reading this runbook or copying the command is not authorization to execute it.

The `inference` action has no mutable image or model defaults.
Supply separately verified vLLM, SGLang and Triton image digests plus the vLLM and SGLang model IDs and full model commits; Triton's model is a Python-backend identity model the harness generates itself, so its identity is the repository's content digest rather than an upstream commit.
Each replica requests one GPU (`--inference-gpu-count`, minimum 1): the matrix's runtimes are GPU servers, and a replica that requests no `nvidia.com/gpu` never has the device mounted even on a GPU node, so vLLM crash-loops with `Failed to infer device type` until the readiness wait times out; settings validation refuses `0` before anything deploys.
The fixed adapter matrix, exact request bodies and response schemas, official runtime ports, health/model-info probes, endpoint/HPA shape, the Mooncake store contract, shared TLS-sidecar CPU/HPA expectations from checked-in `cdk.json`, timeouts, and consent all belong to the main `RunSettings` identity.
The action checkpoints a cryptographically random owner nonce before creation, verifies the deployed `gco-system/inference-proxy` sidecar request and active TLS `ContainerResource` metric, then runs six endpoints with peak concurrency one: vLLM baseline, vLLM CPU-HPA, vLLM Mooncake store, SGLang baseline, SGLang CPU-HPA, and Triton baseline.
vLLM must expose the configured model through `/v1/models`; SGLang `/server_info` must report both the exact `model_path` and the immutable `revision` the launcher was started with; Triton `/v2/models/stats` must list the generated model at its single version.
Each generation response must match only its selected framework schema: vLLM is driven through its OpenAI-compatible `/v1/completions`, SGLang through its native `/generate`, and Triton through KServe v2 `/v2/models/identity/infer`, whose output tensor must echo the request tensor exactly, so a response that only satisfies one shape cannot pass for another.
Every vLLM scenario starts the server with `--logprobs-mode raw_logprobs`, and after its completion the vLLM baseline also calls the structured decisions API (`gco inference invoke --path /v1/systemone`, vLLM v0.32.0+) with one `choice`, one `noul` and one `score` question over a fixed state:
each answer must carry its type, an in-range value, label probabilities over exactly the asked labels that sum to one, a confidence and a `label_mass` diagnostic, and the unambiguous `choice` and `noul` answers must be the expected ones.
Right after it, the same leg asks the same three questions about the same state through vLLM's implementation of OpenAI's Decisions API (`gco inference invoke --path /v1/decisions`, vLLM v0.33.0+), as one `choice`, one `predicate` and one `score` question.
That response is `model`, `answers` and `usage`, with no `object` field: it must name the requested model and answer in question order with each question's name and type.
The predicate must carry a probability; the choice and the score must carry probabilities over exactly the supplied values or levels that sum to one and a confidence, with the choice among its values and the score on its scale; the usage block must count the reads' tokens; and the `choice` and `predicate` answers must again be the expected ones.
That proves the authenticated inference proxy forwards both paths and the pinned image serves them, so the vLLM model must be one both APIs serve (a Qwen3 or Qwen3.5 model such as `Qwen/Qwen3-0.6B`, or `LiquidAI/d1-*`); settings validation refuses any other model id before anything deploys.
`Cloudflare/clef-omni` is refused too: it answers `/v1/systemone`, but vLLM serves `/v1/decisions` only for models it generates with, and Clef-Omni is a token classification model.
The evidence is the endpoint's `structured_decision` and `decisions` records and the action's `structured_decisions` and `decisions` counters.
The store scenario deploys the vLLM image with `--mooncake-mode store --mooncake-protocol tcp`: its `running` state additionally requires the monitor to report the shared `mooncake-master` Ready,
and after the first invocation the leg runs `configure-store --local-buffer-size` and requires the role Deployment to roll onto a new `gco.io/mooncake-config-digest` with the rollout complete, the endpoint promoted back to `running`, and a second invocation answered by the rolled pod.
The Triton scenario first uploads its generated repository with `gco models upload` under a run-owned name, resolves the registry URI with `gco models uri`, deploys with `--model-source`,
`--health-path /v2/health/ready` and the `tritonserver --model-repository=/models/<endpoint>` command, and after the endpoint is proven absent removes the model with `gco models delete` and requires `gco models list` to no longer name it.
Its model cache is checked on EFS, because the inference monitor never holds a deletion up for it: when the `<endpoint>-rmcache` Job that removes a deleted endpoint's cache fails, the monitor records `model_cache_cleanup: failed` in the Region status and the record is purged all the same.
After the invocation a short-lived pod in `gco-inference`, `<endpoint>-cache-probe`, lists the `efs-claim` volume (`ls -1A /models`, mounted read-only, on the AWS CLI image `model-sync` uses, as uid and gid 1000, with no service account token) and `/models/<endpoint>` must be there.
Once the endpoint is proven absent, so its record is purged and the cleanup Job has ended, the same probe must find neither `/models/<endpoint>` nor `/models/<endpoint>-canary`.
A cache left behind fails the leg's cleanup with a message naming the Region, the endpoint, the directories still there and the `model_cache_cleanup` the absence proof last read before the purge.
The verdict is kept in the checkpoint (`model_cache`), so every later cleanup attempt of that incarnation, a resumed run's included, fails the same way instead of probing again.
The verdict is the volume rather than `model_cache_cleanup`, which exists only between the Job's end and the purge, so whether a read lands in that window is a matter of timing.
Each probe pod is recorded in the checkpoint before it is created and deleted, until it is gone, once read; a probe pod an interrupted attempt left is deleted before the absence proof, which counts it, and only if it carries this run's labels.
Cleanup binds both the nonce and immutable endpoint lifecycle, inventories Deployments, ReplicaSets, Pods, Services, Endpoints, EndpointSlices, native and KEDA HPAs, ScaledObjects, ConfigMaps, the owned generated Secret, and the Ingresses releases up to v4.1.0 created,
as well as the model cache cleanup Job (by the labels the monitor gives it) with its pods and the model cache probe pod, and requires two complete absent sweeps separated by a monitor interval.
A cleaned pre-invocation resume re-proves absence, archives that closed lifecycle, and rotates to a new incarnation before redeploying.
Invocation intent and outcome are checkpointed as a non-replay journal: a durable success is parsed into evidence without another request, while a started/ambiguous/failed outcome fails closed and proceeds to cleanup.
An invoked incarnation is never recreated or reinvoked.
A run resumed after an invocation still owes the leg's later steps (the two decision requests, the store reconfiguration, the restart audit):
it runs the ones not yet proven on the endpoint that served the invocation, and fails the leg instead when that endpoint is gone or its cleanup has started, when a step after the invocation had failed, or when the store reconfiguration stopped part-way, because its rollout proof needs the digest observed before the change.
All six endpoint cleanups are attempted before an error returns.
The action then passes only if every counter it reports covers the whole matrix: each endpoint validated, invoked, probed for its model and restart-audited clean;
every structured decision and Decisions API answer, registry upload and removal, model cache presence and removal, and store reconfiguration proven; the shared proxy's autoscaling verified; and every endpoint proven absent.
A shortfall is named in the error and kept as `contract_shortfalls` in the checkpoint.
While an endpoint waits for its DDB `running` state, Kubernetes readiness, or a healthy backend, the checkpoint records what its pods are doing: every five minutes and again when the wait times out, a bounded workload snapshot (`workload_diagnostics`, last eight) captures each pod's phase, scheduling conditions, per-container state and restart count,
the last 40 lines of a restarting or unready container's current and previous output, the endpoint's recent events, and the node's instance type, GPU name and family, and the timeout error itself ends with a one-line summary of that snapshot — so a crash-looping server is named in the private log and checkpoint instead of surfacing only as a 30-minute timeout.
The monitor's own regional status is kept alongside as `last_ddb_observation`.
After a successful invocation the leg ends with a restart audit (`restart_audit`): one more snapshot in which every container of every pod must report zero restarts, or the leg fails naming the restarted containers and carrying the previous attempt's output and the pod events.
Readiness, HPA stability and the invocation can all be satisfied *between* restarts — an SGLang container whose probes timed out was killed by liveness every three minutes while readiness flapped true often enough to pass — and a container that crashed or was probe-killed on its way to serving is a defect the release must not carry.
The audit fails closed when it cannot list the pods, after three tries ten seconds apart, so one slow read does not decide the leg.

Every release run deploys the [AWS PCS](PCS.md) Slurm backend in managed mode with its metrics scrape on, whatever the checkout's `cdk.json` says, through the run-scoped `pcs_overrides` CDK context (`{"enabled":true,"managed":{"metrics":{"enabled":true}}}`, deep-merged over the `pcs` block the way `tracing_overrides` is over `tracing`).
PCS is a second Slurm backend behind the same API, CLI and tools as the Slinky cluster, so a release proves it every time rather than on request; the `preflight` action checks the account for it before `deploy`, the `schedulers` action proves it end to end, and the override is part of the checkpoint identity like the others.
A Region where PCS is not offered fails the preflight in seconds with the reason.

Every release run also deploys a [SageMaker HyperPod](HYPERPOD.md) cluster with an `ml.g4dn.xlarge` and an `ml.m5.xlarge` (CPU-only) instance group, one instance each, joined to the regional EKS cluster, through the run-scoped `hyperpod_overrides` CDK context, deep-merged over the `hyperpod` block:
`{"enabled":true,"instance_groups":[{"deep_health_checks":[],"instance_count":1,"instance_type":"ml.g4dn.xlarge","name":"gco-hyperpod"},{"deep_health_checks":[],"instance_count":1,"instance_type":"ml.m5.xlarge","name":"gco-hyperpod-cpu"}]}`.
Deep health checks are off explicitly, because SageMaker refuses `InstanceConnectivity` for `ml.g4dn.xlarge` and the checks would hold the nodes for about two hours.
The `hyperpod` action proves the cluster, including that each node carries the `gco.aws/accelerator` label its instance type gets from the accelerator catalog and runs the one health-monitoring agent DaemonSet whose node affinity selects its labels, and the override is part of the checkpoint identity.
The `preflight` action runs `gco stacks hyperpod preflight`'s checks first (the health-monitoring agent image published in the Region, a HyperPod node AMI for the EKS minor the run deploys, the `ml.g4dn.xlarge` and `ml.m5.xlarge for cluster usage` quotas, the EKS access-entry mode, the cluster name), so a Region or account that cannot host the cluster fails in seconds.

Every release run also deploys the [analytics environment](ANALYTICS.md) (`<project>-analytics`: the SageMaker Studio domain, the Cognito user pool, `Studio_EFS` and the EMR Serverless application) through the run-scoped `analytics_environment_overrides` CDK context (`{"enabled":true}`, deep-merged over the `analytics_environment` block), and the `analytics` action proves it.
Unlike the other overrides it adds a whole stack, so it rides every CDK invocation of the run, the preflight `cdk list` and the teardown included, and is part of the checkpoint identity like the others.

Because `cdk.json` ships the newest EKS minor and HyperPod publishes its node AMI per minor some weeks later, a release run normally passes `--kubernetes-version <minor>` with the newest minor the AMI tree carries (`aws ssm get-parameters-by-path --path /aws/service/sagemaker-hyperpod/ami/x86_64 --recursive`), and no newer than `HYPERPOD_CREATE_CLUSTER_NEWEST_K8S` in `cli/hyperpod_preflight.py`:
the tree listed `eks-1.37` while HyperPod's `CreateCluster` still refused 1.37, and the `preflight` action fails a minor above the pin.
A run that raises the pin on a branch is how a newer minor gets confirmed.
The HyperPod docs are not that test either: on 2026-12-01 the [EKS prerequisites](https://docs.aws.amazon.com/sagemaker/latest/dg/sagemaker-hyperpod-eks-prerequisites.html) page listed 1.31 through 1.37, and a run with the pin raised to 1.37 failed at `CreateCluster` ("Supported versions are 1.29, ..., 1.36"), so the pin stayed at 1.36.
On 2026-12-23 a run at `--kubernetes-version 1.37` created the HyperPod cluster, so the pin is 1.37, the minor `cdk.json` ships, and a run needs the flag again only once `cdk.json` moves past what HyperPod accepts.
The runner threads it to every CDK invocation as the `kubernetes_version` context — the same key a deployment sets in `cdk.json`, never an edit to it — so the regional clusters deploy at that minor; the `preflight` action checks HyperPod's AMI for it, the `topology` action verifies each cluster runs it, and it is part of the checkpoint identity, so a `--resume` must repeat it exactly.
Without the flag the run deploys `cdk.json`'s minor, and the preflight fails in seconds when HyperPod has no AMI for it.
The pinned kubectl and the `kubernetes` Python client must stay within their skew rules for the minor chosen (`docs/MAINTENANCE.md`, "Version-skew rules").

Add `--optional-schedulers all` (or a comma list of `yunikorn`, `slurm`) when the release touches scheduler charts, the helm installer, or scheduler-adjacent manifests: the run then force-enables the off-by-default schedulers through a run-scoped CDK context override (`helm_enabled_overrides`) — never by editing `cdk.json` — so the `schedulers` action proves them too.
The override becomes part of the checkpoint identity, so a `--resume` must repeat it exactly.
Without the flag, off-by-default schedulers are reported as skipped with their configuration source, which is valid evidence for releases that do not touch them.

Add `--eks-capabilities all` (or a comma list of `ack`, `kro`) when the release touches the [EKS Capabilities](EKS_CAPABILITIES.md) surface — the regional stack's capability roles and their managed-policy attachments, the `AWS::EKS::Capability` resources, the kro tenant RBAC in `07-kro-tenant-access.yaml`, or `gco stacks capabilities`.
The run then enables the named types through the run-scoped `eks_capabilities_overrides` CDK context (a JSON object deep-merged over the `cdk.json` block, never an edit to it) so the `eks-capabilities` action proves them; nothing has to exist in the account beforehand.
The override becomes part of the checkpoint identity, so a `--resume` must repeat it exactly.
Argo CD and Crossplane are Helm charts now, not capabilities: prove them with the [example harness](EXAMPLE_VALIDATION.md) (`examples/argocd-gitops-job.yaml`, `examples/crossplane-batch-job.yaml`), which enables each chart for its own run.

Do not close the terminal merely because a validation action fails.
The runner records the failure, then continues through its same-process cleanup path and writes the final report.
`SIGTERM`, `SIGHUP`, and keyboard interruption also route through controlled cleanup when the process is still able to run: the first one tears down what the run deployed and writes the report, and a second Ctrl-C or `SIGTERM` stops the teardown but still writes the report.
A `SIGHUP` never stops the teardown: a closing terminal sends it twice, once from its shell and once from the system, so after the first one the harness ignores `SIGHUP`, and so does every command it starts from then on, and a `SIGHUP` that arrives once the cleanup has begun leaves it running.
A signal that was ignored when the harness started stays ignored: under `nohup`, `SIGHUP` leaves the run going, while `SIGTERM` and Ctrl-C still start the controlled cleanup.

`gco release validate` runs the harness in its own session and passes each Ctrl-C, `SIGTERM` or `SIGHUP` it receives on to the harness exactly once, then waits for the cleanup.
It used to let the terminal interrupt both processes and then kill the harness 0.25 seconds into its cleanup, which left the deployment up and wrote no report.
The wait is bounded: 6 hours after the first interrupt the command interrupts the harness again (with `SIGTERM` when the first interrupt was `SIGHUP`), which stops the teardown and writes the report, and 5 minutes after that it kills the harness and prints the `--resume` command that finishes the teardown.
The command exits with the harness's status, 130 after Ctrl-C (128 plus the signal number).
A signal that was ignored when the command started, such as `SIGHUP` under `nohup`, stays ignored.

The harness reads nothing from standard input, so it points standard input at `/dev/null` before it starts anything, and `gco release validate` starts it with `/dev/null` there too.
Every command the harness runs inherits its standard input, and a terminal there broke the cleanup this section promises: when a terminal's session ends, macOS revokes the terminal, and a Python program started with a revoked terminal as its standard input stops before it runs (`Fatal Python error: init_sys_streams: can't initialize sys standard streams`).
A run whose terminal closed during `destroy` lost every AWS CLI call its cleanup made afterwards, those that remove the bastion's IAM role and instance profile included.

A full run takes hours, so start it with both output streams redirected to a file outside the checkout (the preflight requires a clean worktree), for example `gco release validate ... > "$REPORT_DIR.log" 2>&1`.
Output left on a terminal goes with it: once the terminal is closed, writing to it fails with `EIO`, and on macOS no Python program can start with it as its output.
The harness's own `[fail]` line and the stack manager's progress lines then raised inside the cleanup, which recorded the cleanup as failed or stopped it, and the deployment stayed up.
So when the harness receives `SIGHUP`, it points standard output and standard error (file descriptors 1 and 2) that were a terminal at `console-after-hangup.log` in the report directory, appended to with mode 0600 like the other report files, and carries on.
It does the same at any time for an output that a write fails on as on a closed terminal or a pipe without a reader (`EIO`, `ENXIO`, `EBADF` or `EPIPE`), and checks both outputs before the cleanup starts and before the report is written.
What the harness and every command it starts afterwards print goes to the log, and the report's `cleanup.console_log` names the file and, for each output it took over, when and why.
A command already running when the terminal closed keeps the terminal it started with.
Standard input needs no redirection.
To keep `gco release validate` running after its terminal closes, start it under `nohup`; otherwise the terminal's `SIGHUP` reaches the harness and starts the controlled cleanup above.

## Tracing and Transaction Search

The health-monitor, manifest-processor, inference-proxy, and cost-monitor services export OpenTelemetry spans to their Region's X-Ray OTLP endpoint,
and the regional stack turns on [CloudWatch Transaction Search](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch-Transaction-Search.html) so X-Ray stores them in the `aws/spans` log group (unless `tracing.enable_transaction_search` is false in `cdk.json`).

Every CDK invocation of a release run (deploy, destroy, and the preflight `cdk list`) carries the run-scoped `tracing_overrides` context `{"sample_ratio":1.0}`, a canonical JSON object deep-merged over the `cdk.json` `tracing` block, never an edit to it, so every request the `tracing` action drives is sampled.
The override is part of the checkpoint identity like the scheduler and EKS Capabilities overrides; a `--resume` repeats it automatically because the entry point always sets it.

Transaction Search is account-level, per-Region state that no CloudFormation stack owns: the enabler's Delete is deliberately a no-op because other workloads in an account may depend on it.
The harness therefore restores it itself:

1. **Baseline.**
   Before anything deploys, `baseline` records for every regional Region the trace segment destination and its status (`GetTraceSegmentDestination`), whether the `gco-transaction-search-xray-access` resource policy exists (`DescribeResourcePolicies`; only a SHA-256 of its document is kept),
   and whether `aws/spans` and `/aws/application-signals/data` exist (their creation time is kept so a later same-name generation is never mistaken for the original).
   The record is persisted in the checkpoint with the protected baseline and appears in the `baseline` action result; a resume never re-captures it.
2. **Restore.**
   After every exact target stack is proven absent, retained-resource cleanup puts each Region back:
   a destination that was `XRay` at baseline and is now `CloudWatchLogs` is switched back with `UpdateTraceSegmentDestination(Destination="XRay")` (after a bounded wait for a still-`PENDING` switch) and must then read `ACTIVE` on `XRay` within 10 minutes before anything else in that Region is touched, because a `PENDING` switch may still deliver spans;
   the GCO resource policy is deleted only when it did not exist at baseline, still has the X-Ray span-delivery shape, and was last written during this run; each span log group is deleted only when it did not exist at baseline, the destination is back on `XRay`, and the live generation was created during this run and carries no other owner's markers, followed by stable-absence reads.
   Anything that existed at baseline is never modified or deleted.
   A destination that was already `CloudWatchLogs` at baseline is left alone, and a span log group that appeared under it is retained, because every span producer in the account writes there.
   A destination switch that fails or does not settle stops that Region before its policy and log groups are touched; resuming `destroy` retries it.
   The before/after state and every action taken appear under `retained_cleanup.transaction_search` in the cleanup evidence.
3. **Verify.**
   `final-inventory` re-observes every regional Region and fails on any difference from the baseline (destination, policy presence or document hash, log-group presence or generation), reporting the one accepted retention above under `transaction_search.regions.<region>.accepted_retained`.

The operator's credentials therefore also need `xray:GetTraceSegmentDestination`, `xray:UpdateTraceSegmentDestination`, `logs:DescribeResourcePolicies`, `logs:DeleteResourcePolicy`, `logs:DescribeLogGroups`, `logs:ListTagsForResource`, `logs:DeleteLogGroup`, `logs:StartQuery`, `logs:GetQueryResults`, and `logs:StopQuery` in the regional Regions.
If the process dies after deploy, resume the run exactly: the checkpointed baseline is the only record of what the account looked like, and a fresh run cannot tell a Transaction Search it enabled from one that was already on.

## Reports and Pull Request Evidence

Every initialized run writes these local files under `$REPORT_DIR`:

- `live-release-validation.md` — human-reviewable identity, action results, cleanup, final inventory, and failures;
- `live-release-validation.json` — the same evidence in structured form;
- `checkpoint.json` — resumable destructive authority for this exact local run;
- `kubeconfig` — mode-`0600` isolated cluster access used by the `inference`, `platform-workloads`, and `network-posture` actions (never `~/.kube/config`); and
- `model-repositories/` — the mode-`0700` directory holding the generated Triton model repository the `inference` action uploads (one subdirectory per Triton leg), written the first time that action runs.

On POSIX systems, the harness creates the dedicated report/checkpoint directory with mode `0700` and every JSON, Markdown, and temporary output with mode `0600`.
It never changes permissions on a pre-existing directory: an existing output directory must already be owner-only, owned by the current operator, contain only this harness's checkpoint/report files, the optional isolated `kubeconfig`, and the run's own owner-only `model-repositories/` directory, and not contain symlinks or special files.
A custom `--checkpoint` must be a direct child of `--report-dir` and must not use either fixed report filename (`live-release-validation.json` or `live-release-validation.md`); use a new empty private directory for a fresh run.

Both reports are account reconnaissance material, not just review evidence.
One run's Markdown report names the 12-digit validation account ID hundreds of times and enumerates CloudWatch Logs, CloudFormation, IAM, and KMS ARNs (including keys inside their live seven-day deletion window), API endpoint URLs, and the account's complete resource-naming inventory.
Keep both reports local, and share a full report only through a private maintainer channel when one is explicitly requested for debugging.

**Never upload `checkpoint.json`** to a pull request, artifact service, shared drive, chat, or issue.
Never commit it.
Keep it local with restrictive filesystem permissions until cleanup and any recovery work are complete.

After the process exits:

1. Open `live-release-validation.md` locally.
2. Verify the exact account, full commit SHA, branch, profile, action statuses, cleanup result, and final inventory.
3. Require report status `PASSED` from a complete `--actions all` run.
   A successful diagnostic subset exits zero with status `PARTIAL` and lists its selected action scope; it is not release-validation evidence.
   A missing report, identity mismatch, incomplete cleanup, or failed final inventory is a failed validation.
4. Open the pull request for the same full SHA.
5. Add a comment containing a sanitized summary only: state that live validation ran locally, then give the run ID, the full commit SHA, the overall report status, and the per-action status table (action names, pass/fail, durations).
   Never post the full report, and never include account IDs, ARNs, endpoint URLs, or resource names in the comment.
6. Submit the comment. There is no bot, workflow, automatic comment, or automatic upload.

The report is tied to the exact commit. If the pull request SHA changes, run the process again for the new SHA before claiming live validation.

## KMS Deletion Acknowledgment

EKS encryption keys are retained by CloudFormation. Complete teardown schedules only keys that the checkpoint recorded and whose exact ARN, run tag, and CloudFormation stack ID still match live state.

Passing `--confirm-kms-key-deletion` authorizes those keys to enter **`PendingDeletion` with a seven-day window**.
This is a real destructive operation.
AWS permits cancellation during that window, but after the deletion date the key material and data encrypted solely by it are unrecoverable.

If scheduling was accidental, an authorized operator must immediately identify the exact key ARN from the local report, call KMS `CancelKeyDeletion` during the pending window, and explicitly re-enable the key if it is still needed.
Never cancel or alter a key based only on a friendly alias or name.

## Exact Local Resume

Resume is only for an interrupted local run whose original `checkpoint.json` remains securely available.
Use the same checkout at the same absolute path and repeat the original command with `--resume`.
These values must remain byte-for-byte equivalent to checkpoint identity:

- run ID and absolute repository path;
- account, full SHA, and branch;
- profile and requested action list;
- every inference matrix contract (Region, both image digests, both model IDs and immutable revisions, fixed framework paths/schemas/ports, namespace, replicas/HPA bounds, shared TLS proxy expectations, pacing, and consent) when selected;
- the run-scoped CDK context overrides (`--optional-schedulers`, `--eks-capabilities`, `--kubernetes-version`, and the fixed `tracing_overrides`, `pcs_overrides`, `hyperpod_overrides` and `analytics_environment_overrides`);
- default and additional protected-stack names; and
- KMS deletion confirmation.

Do not edit the checkpoint, move it to another checkout or machine, or use it to adopt infrastructure from another invocation.
A checkpoint that lacks a field the harness writes, or holds one of the wrong type (a `deployment_attempted` that is not `true` or `false`, a completed action without a passed result), is refused as corrupt instead of being read with defaults, because a default could skip the teardown of what the run deployed.
A new command without `--resume` is a fresh run and intentionally refuses pre-existing project stacks.

## Cleanup, Retained Resources, and Recovery

After exact preflight identity succeeds, normal action failures and handled signals route through same-process cleanup.
Workload cleanup runs before stack cleanup; unresolved Job or central-queue evidence blocks stack teardown rather than guessing that deletion is safe.
A Job submission the manifest API answered with proof that it created nothing — a 4xx whose every reported resource is `failed`, or that reports none, such as an admission rejection — is not unresolved evidence:
the record becomes `not_submitted` with the API's status, message, and per-resource outcomes kept as `submission_rejection`, teardown confirms the absence with one lookup instead of waiting out the reconciliation window, and a resumed action refuses to replay the immutable envelope and names the recorded rejection.
A 5xx, a 4xx that reports an applied resource, or a transport failure still leaves the record in `submitting` for the fail-closed reconciliation.
Final inventory independently rechecks stack absence and protected baselines, and runs once more after the guaranteed teardown as the last look at the account: the `final-inventory` action's row keeps its own duration, the post-run re-check appears under `cleanup.final_inventory_recheck` in the report, and the re-check's scan is the `final_inventory` the report carries.
A re-check that fails is the verdict: it replaces a passed `final-inventory` row, carries its error under `cleanup.final_inventory_recheck`, and, when its scan could not complete, leaves the report without a final inventory rather than showing the earlier scan as current.
If runner construction fails after loading an identity-matched checkpoint that records deployment attempted, the failure report explicitly marks cleanup blocked and includes the exact identity-preserving `--resume` recovery command; it never claims guaranteed destruction when runtime clients could not be initialized.
A deployed checkpoint whose identity does not match the invocation is also reported as cleanup-blocked, but no misleading recovery command is generated from the mismatched inputs.

The central-queue action deliberately keeps two identities separate.
The requested Job name, namespace, body, and idempotency key remain immutable replay identity.
After a successful terminal DynamoDB record is read consistently, the harness separately binds the worker-persisted `k8s_job_name`, `k8s_job_namespace`, and `k8s_job_uid`.
Every Kubernetes lookup, log read, deletion, and absence check then uses that actual identity and requires the deterministic queue-derived name, queue ID/original-name annotations, managed-by/queue-key labels, validation run/path labels, and exact UID.
Cleanup performs the same reconciliation even after an interrupted or already-complete central action; it never guesses the requested name.
Both checkpoint records are validated before either is mutated, and a central workload is eligible for deletion only when terminal DynamoDB reconciliation succeeded in that cleanup attempt.
A terminal failed record may omit Kubernetes identity only when the regional worker atomically persisted `workload_not_created=true` after an explicit preflight rejection and while every Kubernetes identity attribute was absent; ambiguous lookup/create failures never produce that proof.

A complete pre-destroy workload cleanup is persisted with a digest of every requested and actual workload identity after converting DynamoDB values to canonical JSON primitives.
Once exact target-stack absence is observed, that barrier and the absence proof allow a later resume to continue retained-resource cleanup without rereading the now-deleted DynamoDB table.
Already-destroyed checkpoints must still validate the same barrier and record fresh stack-absence proof.
A legacy checkpoint with no workload records may create an explicit empty barrier; any workload-bearing missing barrier, changed workload identity, or reappearing stack fails closed.

Strict live-validation deploys pass a private CDK context that gives the explicit custom-resource provider log groups (including the Transaction Search enabler's) CloudFormation `Retain` semantics.
Ordinary synths and deployments keep `Delete` semantics, so routine destroy/redeploy cycles do not accumulate orphaned groups.
In live validation, retention prevents a provider's final delete-event invocation from recreating a same-name generation after CloudFormation deletes the original.
Before teardown, the harness checkpoints and tags each exact group ARN and creation time.
A deploy that failed reports failure the moment its stack enters `ROLLBACK_IN_PROGRESS`, so the checkpoint first waits for the rollback to settle (polling every 15 s, up to 90 minutes — CloudFormation accepts `DeleteStack` during a rollback, so the wait costs the rollback's remainder and buys the authority) and only then reads the stack's resources:
the groups a rollback leaves behind — retained provider groups, Lambda default groups, the EKS control-plane and Container Insights groups, a SageMaker HyperPod cluster's node-log group (`/aws/sagemaker/Clusters/<name>/<id>`, named through `DescribeCluster` while the cluster exists and found by the cluster id once a rollback has removed it) —
are identifiable only from the terminal `DELETE_SKIPPED` / `DELETE_COMPLETE` tombstones, and the first #502 release attempt, which derived authority 24 minutes into a 28-minute rollback, left 21 of them for the final inventory to report.
A rollback that outlasts the budget fails the checkpoint closed; the run resumes once the stack has settled.
Only after every exact target stack is absent does the restricted cleanup role delete that same retained generation under atomic run/token tag conditions.
A changed generation remains a hard failure rather than being adopted by name.

API Gateway writes a REST API stage's execution logs to `API-Gateway-Execution-Logs_<api id>/<stage>`, a group whose name holds no project name and which carries no tags, so the inventory's name and tag rules never see it.
The checkpoint derives these groups from each run-owned stack's `AWS::ApiGateway::RestApi` (its physical id is the API id) and those of the stack's `AWS::ApiGateway::Stage` resources that API Gateway lists on that API (`GetStages`), and records the stage's identity with each group; when a rolled-back create has already deleted the API, each stage of the stack gets a `DELETED` tombstone instead.
A group that does not exist yet is created under the run's tags, as for a Lambda function that has not logged yet, so the run owns whatever API Gateway writes there later.
The API stacks delete their group with the stack, so the cleanup usually confirms it absent; when a request logged during the deletion makes API Gateway create the group again, the cleanup adopts and deletes that generation like a Lambda function's regenerated group.
`final-inventory` lists every remaining group named `API-Gateway-Execution-Logs_<api id>/<any stage>` of a REST API the run checkpointed groups of, and fails while one is left.
Groups of other APIs are never derived, listed or touched, and the cleanup role cannot delete a group without the run's tags.
The log-group cleanup reports `deleted_after_teardown` in its details: each group that was still there once every target stack was gone and that a cleanup of the run deleted.
Each entry names the group's stack, its `stack_generation` (`current`, or `replaced` for a stack generation an upgrade replaced; see [UPGRADE_VALIDATION.md](UPGRADE_VALIDATION.md#safety-model)), and whether a late write had created the group again (`adopted`).
The list is built from what each record keeps (its delete request and confirmed deletion), so a resumed cleanup still lists the groups an earlier attempt deleted.

The baseline records every ECR repository in the topology's Regions, and in
any other enabled Region that already holds a project repository (one named
`<project>`, `<project>-*` or `<project>/*`, or carrying the project's tags).
`gco stacks destroy-all` leaves the image mirror's repositories
(`<project>/dockerhub/...`, see [IMAGE_MIRROR.md](IMAGE_MIRROR.md)) in place
because `gco images mirror` creates them outside CloudFormation, so an account
that ran a fleet in other Regions keeps them there. Recording those Regions
accepts the repositories the way a topology Region's are accepted:
`final-inventory` requires every baselined repository unchanged, apart from
the classes below.

Two ECR residual classes are accepted and reported after exact identity revalidation:

- repositories created by the run; and
- new mutable tags or digests in baseline repositories.

They are retained because ECR has no conditional repository or tag deletion primitive.
Deleting after a separate read would create a time-of-check/time-of-use race and could remove content another principal changed.
Review and remove accepted ECR residuals manually only under the account's normal ownership and retention procedure.

One change to a baselined repository is accepted as well and reported as `accepted_ecr_lifecycle_policies` (Region and repository): a `<project>/` repository that had no lifecycle policy at baseline and has GCO's default [image lifecycle policy](CUSTOMIZATION.md#image-lifecycle-policy) at `final-inventory`.
The run's regional deploys and image mirror put that policy on every project repository of a regional Region that has none, the retained mirror repositories included, so the first run against such an account changes them on purpose.
Any other change still fails the comparison: another policy, a policy changed or removed, the same change on a repository outside `<project>/`, and any change to the repository's other fields or tagged images.
ECR can apply a new policy at any time within about 24 hours, so a repository that holds more than 20 tagged images can lose the oldest of them during the run that gave it the policy; the comparison reports those tags as changed.

Parameter Store needs a scanner of its own.
GCO writes every parameter under `/<project>/`, and the ones its Lambdas and `gco capacity traffic-dial` write at runtime (the add-on bookkeeping under `/<project>/addons/<region>/`, the traffic dial's state and overrides under `/<project>/traffic-dial/`) are untagged, so the Tagging API cannot see them.
The inventory therefore lists every parameter under `/<project>/` in every enabled Region: `baseline` refuses an account that still holds one (teardowns from releases before the add-on purge left them behind; confirm nothing deployed reads them, then delete them with `aws ssm delete-parameters`), and `final-inventory` fails while one remains.

One further residual class is accepted with evidence in both `baseline` and `final-inventory`: DynamoDB streams of deleted tables.
Deleting a table leaves its stream readable (`DISABLED`) for roughly 24 hours, there is no delete API for it, and the Resource Groups Tagging API keeps returning its ARN, so a prior run's correctly destroyed `gco-*` table would otherwise block the next run's clean-account gate.
A tagged stream ARN is stripped only after DynamoDB itself confirms the parent table absent (`DescribeTable` → `ResourceNotFoundException`); a live table keeps its stream entry as genuine residue.
Every acceptance is reported as `accepted_expired_dynamodb_streams` with the table check and observed stream status.

The same treatment applies to VPC endpoints.
The Resource Groups Tagging API is an index that lags deletion by minutes: the regional stack's S3 and DynamoDB gateway endpoints are removed with their stack, yet the index kept returning both ARNs — stack tags intact — when `final-inventory` ran seconds later, while EC2 already reported them not found.
A tagged `vpc-endpoint/…` ARN in the expected account and Region is stripped only after `DescribeVpcEndpoints` confirms the endpoint absent or already `deleting`/`deleted`; an endpoint EC2 still reports as `available` (or any other live state) stays as genuine residue.
Every acceptance is reported as `accepted_deleted_vpc_endpoints` with the EC2 state observed.

The nodes' root volumes of a managed AWS PCS cluster get the same treatment.
The launch templates tag them with the project's ownership tags, EBS deletes a `DeleteOnTermination` volume only after its instance is `terminated`, and the Tagging API index kept the login node's volume for more than an hour after `DescribeVolumes` answered `InvalidVolume.NotFound`.
A tagged `volume/…` ARN in the expected account and Region is stripped only after `DescribeVolumes` confirms the volume absent or already `deleting`/`deleted`; a volume EC2 still reports as `available` or `in-use` stays as genuine residue.
Every acceptance is reported as `accepted_deleted_volumes` with the EC2 state observed, in the baseline and in the final inventory alike.

A deleted SageMaker HyperPod cluster gets the same treatment, and a narrower one.
The regional stack tags its `AWS::SageMaker::Cluster`, deleting the cluster takes the service most of an hour, and the Tagging API index kept the `sagemaker:…:cluster/<id>` ARN — stack tags intact — after `DescribeCluster` already answered `ResourceNotFound` and the `hyperpod` scanner, which asks the service, listed nothing (the fourth #502 release attempt).
A tagged cluster ARN in the expected account and Region is stripped only after `DescribeCluster` confirms the cluster absent; a cluster the service still describes, `Deleting` included, stays as residue in flight.
Every acceptance is reported as `accepted_deleted_hyperpod_clusters` with the authority consulted.

The analytics stack's Cognito user pool and EMR Serverless application get the same treatment.
Both carry the stack's tags, and the Tagging API index keeps both for hours after the stack deletes them: a baseline taken nearly four hours after a test deployment's teardown still listed them while `DescribeUserPool` answered `ResourceNotFoundException` and `GetApplication` reported the application `TERMINATED`, the state EMR Serverless keeps a deleted application in.
A tagged user pool ARN in the expected account and Region is stripped only after Cognito confirms the pool absent, and an application ARN only after EMR Serverless reports it `TERMINATED` or absent; any other answer stays as residue.
Every acceptance is reported as `accepted_deleted_analytics_resources` with the authority consulted, in the baseline and in the final inventory alike.

If the local process is killed before cleanup finishes:

1. Do not start a fresh run to adopt or delete the remaining stacks.
2. Preserve the local checkpoint and reports; record the exact account, branch, SHA, run ID, stack ARNs, change-set ARNs, and KMS key ARNs.
3. Restore the same checkout and credentials, then use exact local resume when it is safe to do so.
4. If exact resume is impossible, inspect the validation account read-only and compare live identities with the checkpoint, report, and CloudTrail.
5. Escalate to an authorized account operator for evidence-based recovery. Never delete by project prefix or stack name alone.
6. Record manual cleanup and final-inventory evidence in the pull request comment.

Transaction Search is restored as a retained-resource cleanup phase and verified by `final-inventory`; see [Tracing and Transaction Search](#tracing-and-transaction-search) for exactly what the harness changes back and what it never touches.

A run is successful release-validation evidence only when a complete `--actions all` report has status `PASSED`, every action passed, cleanup completed, target stacks are absent, expected `PendingDeletion` keys and accepted ECR retention are explicitly reported, and the protected baseline and every regional Region's Transaction Search state match exactly.
A `PARTIAL` report is diagnostic evidence only.
