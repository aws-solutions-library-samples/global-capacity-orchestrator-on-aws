# Live Release Validation Harness

This package is the end-to-end test for GCO. It deploys the checked-in
topology into a disposable AWS account, exercises the real job paths, tears
everything down, and proves the account came back clean.

`docs/LIVE_RELEASE_VALIDATION.md` is the operator runbook: when validation is
required, the safety model, and how to run it. **This** file is the developer
guide: how the code is organized and where a new check belongs.

## Table of Contents

- [Layout](#layout)
- [How a run executes](#how-a-run-executes)
- [Adding a check: decide the scope first](#adding-a-check-decide-the-scope-first)
- [Extending an existing action](#extending-an-existing-action)
- [Adding a new action](#adding-a-new-action)
- [Adding a new owned resource type](#adding-a-new-owned-resource-type)
- [Layering rules](#layering-rules)
- [Testing your change](#testing-your-change)

## Layout

| Path | Responsibility |
|---|---|
| `registry.py` | The ordered action registry: names, descriptions, dependencies, handlers. Single source of truth for `--actions`. |
| `runner.py` | Executes selected actions, checkpoints after each, and guarantees cleanup + reporting once runtime construction succeeds; bootstrap failures report cleanup blocked with an exact recovery command (`write_startup_failure_report`, which the example and upgrade entry points use too). |
| `models.py` | Main `RunSettings`, `RunCheckpoint`, `RunContext`, `ActionResult`, and `ValidationReport` types. |
| `artifact_io.py` | Owner-only report/checkpoint directory validation (the reports, the checkpoint, the isolated `kubeconfig`, `console-after-hangup.log`, and the run's own `model-repositories/` directory are the only entries a resume accepts), atomic text writes, and the owner-only append the console log uses. |
| `console.py` | `RunConsole`: moves the run's standard output and standard error to `console-after-hangup.log` in the report directory once its terminal is gone (see [How a run executes](#how-a-run-executes)). |
| `inference_contract.py` | Strict vLLM/SGLang/Triton request, structured-decision (`/v1/systemone`), Decisions API (`/v1/decisions`), probe, endpoint, and resume-identity helpers used by main `RunSettings`. |
| [`actions/`](actions/README.md) | One module per action. This is the "test case" layer. |
| [`checks/`](checks/README.md) | Reusable validation helpers (polling, waiting, payload validation) shared by actions. |
| [`ownership/`](ownership/README.md) | Durable proof of what this run created and may therefore destroy. |
| [`cleanup/`](cleanup/README.md) | Deletion of exactly those proven-owned resources, plus `cleanup/local_images.py`: the best-effort prune of the local CDK asset images (`cdkasset-<hash>` and the bootstrap ECR repository tags) every `deploy` leaves in the host's container store, so successive runs cannot fill the disk. It removes those tags, never an image ID, so an image that also carries a tag of the operator's stays. |
| `protected.py` | The ownership boundary: identity matching that keeps pre-existing account resources untouchable. |
| `context.py` | Run identity helpers: git SHA/branch, topology profile, Region selection. |
| `constants.py` | Tags, labels, and tuning constants shared across modules. |
| `json_utils.py` | Dependency-free strict JSON decoding for security-sensitive checkpoint and response evidence. |
| [`inventory/`](inventory/README.md) | Read-only AWS inventory collection and baseline comparison, split per concern (`stacks`, `ecr`, `scanners`, `project`). |
| [`manifests/`](manifests/README.md) | The Kubernetes Job manifests the job-path actions submit. |

Each directory in the table has a README of its own that lists its files.
The file tables of the Python packages are generated from the module docstrings (`python scripts/generate_doc_indexes.py --write file-index`).

Every action module maps to exactly one registry entry, so the module name
matches the action name printed in the run log. The one deliberate exception is
`actions/jobs.py`, which holds both `api` and `sqs`: they are the same Job
lifecycle over two different transports, and splitting them would duplicate the
lifecycle rather than clarify it.

The first-class `inference` action lives in `actions/inference.py`; its lifecycle coordinator lives in `checks/inference.py`, with the scenario plan and every argv-only `gco` command plus response parsing in `checks/inference_commands.py`,
the model-registry upload/removal and Mooncake store reconfigure phases in `checks/inference_scenarios.py`, Kubernetes inventory/stable absence in `checks/inference_inventory.py`,
the probe pod that proves the Triton leg's model cache on EFS present while it serves and gone once it is deleted in `checks/inference_model_cache.py`, and endpoint plus shared-proxy readiness/HPA checks in `checks/inference_runtime.py`.
`inference_contract.py` defines a required fixed-order vLLM/SGLang/Triton runtime matrix with separate digest-pinned images, immutable model identities, official ports/launcher inputs, request/response schemas, and model-info probes (vLLM through its OpenAI-compatible surface plus, on the baseline scenario, the structured decisions API `/v1/systemone`
and then OpenAI's Decisions API `/v1/decisions` with the same questions, with `--logprobs-mode raw_logprobs` and a Qwen3-family or LiquidAI d1 model,
SGLang through its native `/generate` and `/server_info` so the two adapters cannot collapse into one, Triton through KServe v2 `/v2/models/<model>/infer` and `/v2/models/stats` with a harness-generated identity model repository uploaded to the model registry and served through `--model-source`).
vLLM also runs as a Mooncake shared KV-cache store (`--mooncake-mode store`, TCP): the leg requires the monitor to report the master Ready, then reconfigures the store and requires the role pods to roll onto the re-rendered `mooncake.json` (the `gco.io/mooncake-config-digest` pod-template annotation) and answer again.
Those inputs and the checked-in TLS-sidecar CPU/HPA expectations are part of the main `RunSettings` checkpoint identity.
There is no sibling CLI, settings type, report, or registry.
The main registry, report, isolated kubeconfig, and teardown path are authoritative.
The lifecycle checkpoints a random owner nonce before creation, runs vLLM baseline/HPA then SGLang baseline/HPA with peak concurrency one, and proves stable full absence after every scenario.
A cleaned pre-invocation resume archives the closed lifecycle and rotates the incarnation only after fresh absence proof; invoked scenarios are never recreated, and a resumed invoked scenario finishes its remaining steps after the invocation on the same endpoint or fails closed.
`execute` fails unless every counter in its summary covers the whole matrix (`_contract_shortfalls`).

The `schedulers` action (`actions/schedulers.py`, enablement resolution in
`checks/schedulers.py`) runs one scheduling-gated probe Job per enabled batch
scheduler through the shared API-transport lifecycle in `checks/jobs.py`
(`_run_api_transport_lifecycle`, also the body of the `api` action). The probe
manifests live in `manifests/*-smoke-job.yaml`; each completes only if its
scheduler actually scheduled it (foreign `schedulerName`, Kueue queue
admission, or a real slurmrestd round trip). Off-by-default schedulers are
skipped with their configuration source unless the run passes
`--optional-schedulers` — which the runner threads to every CDK invocation as
the `helm_enabled_overrides` context so the deployed chart set, the applier's
gated manifests, and the probes all resolve enablement identically.

The lifecycle's checkpointed record moves `registered → prepared → submitting
→ submitted → appeared → deleted`. A submission the manifest API refuses with
proof it created nothing (`ManifestSubmissionError.nothing_created()`: a 4xx
whose every reported resource failed, or that reports none) goes to
`not_submitted` with the answer kept as `submission_rejection`, so teardown
confirms the absence with one lookup and a resume refuses to replay the
immutable envelope; any other failed POST stays `submitting` for the
fail-closed reconciliation that ends in `blocked`.

The same action proves the AWS PCS Slurm backend (`checks/pcs.py`), which
every release run deploys in managed mode with its metrics scrape on through
the `pcs_overrides` CDK context (`pcs_overrides_json()`, deep-merged over the
`pcs` block by the config loader, part of the resume identity like
`tracing_overrides`): the API's `/api/v1/slurm/backends` listing, a batch job
submitted with `backend=pcs` that must reach `COMPLETED` on a node PCS
launches from zero (journaled under `state.pcs_probe` before the POST and with
its job ID, so a resume waits for that job, or finds it by its run-scoped name
in the queue and in accounting, instead of submitting another), its slurmdbd
record with the caller attribution, and the
output file read back from the managed login node by the real
`gco slurm output --backend pcs` (an argv-only subprocess). `preflight` runs
`cli.pcs_preflight` for the same merged block before `deploy`
(`_pcs_preflight`), and `cleanup/pcs_nodes.py` waits after teardown for the
instances PCS launched to leave `shutting-down` and for their tagged root
volumes to start deleting, which the inventory would otherwise count as
present. The wait, the cluster-volume scanner and the tagged-volume strip
(`ownership/ebs_volumes.py`) share one set of volume states that count as
gone, `deleting` and `deleted` (`inventory/_shared.py`). The inventory's `pcs` scanner (`inventory/scanners.py`)
claims clusters by project name or `gco:project` tag and everything PCS keeps
under them. It runs in every enabled Region PCS is offered in: botocore lists
no Region for PCS (the service ships only an endpoint ruleset), so
`inventory/project.py` reads the list from AWS's public parameters under
`/aws/service/global-infrastructure/services/pcs/regions` and fails the
collection when neither source names one, rather than scanning nowhere and
calling the scanner complete.

The `hyperpod` action (`actions/hyperpod.py`, checks in `checks/hyperpod.py`)
proves the SageMaker HyperPod capacity every release run deploys through the
`hyperpod_overrides` CDK context (`hyperpod_overrides_json()`: an
`ml.g4dn.xlarge` and an `ml.m5.xlarge` instance group of one instance each,
deep health checks off, part of the resume identity like the other fixed
overrides): SageMaker must describe the stack's cluster `InService` with
every instance group at its target count and every instance `Running`; through
the tunnelled kubectl, every HyperPod node must carry the
`gco.aws/accelerator` label its instance type gets from the accelerator
catalog and run exactly the one health-monitoring agent pod whose DaemonSet in
`51-hyperpod-health-monitoring-agent.yaml` selects its labels
(`check_health_agents`, which evaluates each DaemonSet's node affinity from the
manifest against the node's labels), `Ready` on the pinned tag without
restarts; the
`manifests/hyperpod-smoke-job.yaml` probe, labelled for the `gco-hyperpod`
Kueue queue and requesting one GPU, must complete through the shared
API-transport lifecycle; and the lifecycle's `scheduling` evidence (the API's
placement report, recorded for every probe) must put the pod on a `hyperpod`
node. `preflight` runs `cli.hyperpod_preflight` for the merged block before
`deploy` (`_hyperpod_preflight`), and the inventory's `hyperpod` scanner
claims HyperPod clusters by project name or `gco:project` tag so one left
behind is residue. The SDK lists SageMaker in more Regions than HyperPod
serves; where `ListClusters` answers `UnknownOperationException` ("not
supported in the called region") the scanner reads the Region as one without
the service and the coverage record names it under
`regions_without_service.hyperpod` instead of counting it as scanned — any
other error still fails the collection. HyperPod publishes its node AMI per EKS minor, after the
minor ships, and cdk.json ships the newest minor, so a release run passes
`--kubernetes-version <minor>`: `__main__.py` threads it to every CDK
invocation as the `kubernetes_version` context (`RunSettings.kubernetes_version_override`,
part of the resume identity through `extra_cdk_context()`), the preflight
checks HyperPod's AMI tree for that minor, and `topology` compares the
deployed clusters against it (`context.effective_kubernetes_version`).

The `analytics` action (`actions/analytics.py`, the probe in
`checks/analytics.py`) proves the analytics environment every release run
deploys through the `analytics_environment_overrides` CDK context
(`analytics_overrides_json()`). It runs the real `gco analytics` commands
from the checkout, as the other probes run `gco`, with passwords in the
CLI's `GCO_STUDIO_PASSWORD` and `GCO_STUDIO_NEW_PASSWORD` variables, never
argv, and records each command with every password and presigned token
replaced. Names carry the project prefix and a run token, and the spaces,
apps and lifecycle configuration it creates the `gco:project` tag, so the
Tagging API scanner owns anything left over. It leaves the first user's
profile, space and running app for the stack's cleanup custom resource. The
lifecycle configuration is account-level and attached to that profile, so
its name is checkpointed (`analytics_lifecycle_configs`) before it exists
and `cleanup/analytics.py` deletes it in a phase of the retained-resource
cleanup, which every teardown path runs once the stacks are absent. The
same phase requires the domain's SageMaker-managed home EFS (no project
tag, recorded as `analytics_domain`) to be gone.

The `sandboxes` action (`actions/sandboxes.py`) runs
`manifests/nitro-sandbox-smoke-job.yaml` through the same API-transport
lifecycle: an `isolated-sandbox` Job queued to `gco-default`, whose pod prints
the marker only when its disks are virtio-blk devices, so completion proves the
API's sandbox admission, the ClusterQueue's coverage of the
`eks.amazonaws.com/nitro-sandbox` slot, Auto Mode's sandbox node and the
sandbox itself (see [NITRO_SANDBOXES.md](../../docs/NITRO_SANDBOXES.md)). It
reads the same `effective_kubernetes_version` and skips below 1.36, the first
minor with Nitro Sandboxes; a 1.36+ run in a Region without them fails with
the API's missing-RuntimeClass rejection, since that run cannot validate them.

The `keep-warm` action (`actions/keep_warm.py`, the probe in
`checks/keep_warm.py`) submits `manifests/keep-warm-smoke-job.yaml` twice,
`__KEEP_WARM_STEP__` set to `first` and then `second`, through the same
API-transport lifecycle with `delete=False`, because the idle record it checks
lives on each Job. Inside one tunnelled kubectl session it compares the
`gpu-keep-warm-pool` NodeClaims before and after the second Job, polls Get
Job's `keep_warm` block for the first Job's `reused` interval, waits for the
node to go, and polls for the second Job's `reclaimed` interval against the
cdk.json window (see [GPU_KEEP_WARM.md](../../docs/GPU_KEEP_WARM.md)). It
deletes both Jobs once every check passes; a failed check leaves them to the
teardown.

The `pod-terminations` action (`actions/pod_terminations.py`, the probe in
`checks/pod_terminations.py`) submits
`manifests/pod-terminations-oom-smoke-job.yaml` and
`manifests/pod-terminations-evict-smoke-job.yaml` with
`_submit_api_transport_job`, the submission half of the API-transport
lifecycle, since neither Job is meant to succeed. Once the first Job fails it
polls Get Job's `pod_terminations` block for the `OOMKilled` record, deletes
the pod through the tunnelled kubectl session (`kubectl delete --raw` with a
UID precondition), and requires the same record from Get Job and Get Job Pods
once the pod is gone. It evicts the second Job's running pod the same way
(`kubectl create --raw .../eviction`) and requires `EvictionByEvictionAPI` in
that pod's record (see [API.md](../../docs/API.md#get-job)). A Job an
interrupted earlier attempt left is deleted and submitted again, because its
pod may be gone already. It deletes both Jobs once every check passes; a
failed check leaves them to the teardown.

The two cluster-facing actions share their kubectl plumbing in
`checks/cluster.py` (the same access-entry-plus-SSM-tunnel session and isolated
kubeconfig the `inference` action uses, and a fail-closed JSON read that
distinguishes "absent" from "the read broke"). That session keeps its tunnel
carrying traffic: a watchdog reopens a stalled or exited SSM session on the
same port through the same bastion, and a kubectl call the tunnel broke is
repeated once it is back (see
[Keeping the tunnel up](../example_job_validation/README.md#keeping-the-tunnel-up)). `platform-workloads`
(`actions/platform_workloads.py`, snapshot logic in
`checks/platform_workloads.py`) polls every Region's `gco-system` Deployments,
PodDisruptionBudgets, HPAs, and the Auto Mode network-policy switch against the
Platform Workload Contract in `lambda/kubectl-applier-simple/manifests/README.md`,
failing immediately on anything waiting cannot heal (a missing object, a
restarted container, a wrong budget or autoscaler shape). `network-posture`
(`actions/network_posture.py`, probe matrix in `checks/network_posture.py`)
starts the two `manifests/netpol-target-job.yaml` listeners and dials them —
plus the live inference-monitor's metrics port and an AWS-hosted HTTPS
endpoint — from `manifests/netpol-probe-job.yaml` clients whose exit code
(`0` answered, `42` nothing answered, `43` the answer never settled) is the
verdict. A client samples until one answer has held for 30 seconds (and at
least 45 seconds have passed) rather than dialing once: the VPC CNI attaches a
new pod's policies in parallel with its start and admits everything until they
are in place, so a first dial can read that window instead of the policy. The
changes of answer are kept as `samples` evidence, with `attach_window_observed`
set when the first answer differed from the steady state. A disruption is
never a verdict: probe and listener pods carry `karpenter.sh/do-not-disrupt`
and prefer on-demand capacity, a probe whose pod an interruption evicted (its
Job failed with no pod left, or its pod carries `DisruptionTarget` without a
verdict exit code) is read at once and re-run once from a fresh Job, and a
listener or inference-monitor pod that did not last the matrix fails the action
by name, since the verdicts dialed against it are void. Every Job is
run-labelled, deleted before the action returns, and self-expiring should the
harness die first. Both run after the workload actions on purpose: a zero
restart count and an intact posture mean more once the services have carried
real traffic.

`eks-capabilities` (`actions/eks_capabilities.py`, logic in
`checks/eks_capabilities.py`) proves the opt-in AWS-managed ACK / kro
capabilities (`docs/EKS_CAPABILITIES.md`). Because the shipped `cdk.json`
leaves every type off and preflight requires a clean worktree, the run enables
them the way it enables optional schedulers: `__main__.py` turns
`--eks-capabilities` into the static `eks_capabilities_overrides` CDK context
(`build_eks_capabilities_overrides`, part of the resume identity), and the
action resolves the same merged block to know what to prove. For every Region
with an enabled type the EKS API must report each capability attached to the
Region's cluster and `ACTIVE` with no drift, judged by
`cli.eks_capabilities.build_status` — the merge behind `gco stacks
capabilities status` — so the harness and the CLI cannot disagree about
drift. The action is AWS API only: what each capability does in the cluster
(a kro `ResourceGraphDefinition` composing a Job, an ACK SQS queue) is proved
by the [example harness](../example_job_validation/README.md)
(`examples/kro-batch-job.yaml`, `examples/ack-sqs-queue.yaml`), as are the
self-managed Argo CD and Crossplane add-ons. With nothing enabled the action
passes with a note.

`tracing` (`actions/tracing.py`, logic in `checks/tracing.py`) proves the API
services' OpenTelemetry spans reach CloudWatch Transaction Search: per Region
it requires the X-Ray trace segment destination `CloudWatchLogs`/`ACTIVE`,
drives authenticated traffic at health-monitor, manifest-processor, and
`/api/v1/cost/status`, then polls Logs Insights on `aws/spans` for every
expected `service.name` and for one trace joining a cost-monitor span to the
manifest-processor trace that called it (counts only). `__main__.py` sets the
run-scoped `tracing_overrides` context `{"sample_ratio":1.0}` on every run
(`RunSettings.tracing_overrides_json`, part of the resume identity) so each
request is sampled. Transaction Search itself is account-level state no stack
owns, so it follows the owned-resource pattern without a creation tag:
`ownership/transaction_search.py` records each regional Region's destination,
GCO resource policy, and span log groups at `baseline` (in checkpoint state,
beside the pure protected baseline), `cleanup/transaction_search.py` restores
exactly what the run changed as a retained-resource phase once every target
stack is absent, and `final-inventory` compares the account with the record
again. `platform-workloads` also reads the internal PKI in the same session
(`checks/internal_pki.py`: the `gco-internal-ca` ClusterIssuer, its CA
Certificate, and every GCO leaf), and `network-posture` dials the TLS-sidecar
ports, the loopback-bound plaintext ports, a stand-in model pod
(`manifests/netpol-model-target-job.yaml`), and the same stand-in started
without its `gco.io/type: inference` label, which `gco-inference`'s default
deny must keep unreachable from another namespace. The labelled stand-in
answering a labelled peer (`model-from-inference`) is the positive control for
both.

## How a run executes

Before anything else, `__main__.py` (and the upgrade and example harnesses' entry points) points standard input at `/dev/null` with `cli_args.redirect_stdin_to_devnull`.
Nothing a run does may read standard input: every command it starts inherits it, and a terminal there is revoked when it closes, after which no Python child can start.
A command that needs input gets it through a pipe (`subprocess.run(..., input=...)`).

`runner.py` installs its `SIGTERM` and `SIGHUP` handlers for `run()` only, and leaves a signal that was ignored at startup ignored (`nohup` ignores `SIGHUP`).
The first `SIGHUP` makes the harness ignore `SIGHUP` from then on, it and the commands it starts, because a closing terminal sends two and the second must not stop the teardown the first started; one that arrives once the cleanup has begun does not interrupt it.
`console.py`'s `RunConsole` watches file descriptors 1 and 2 for the run: on `SIGHUP` it points those that were a terminal at `console-after-hangup.log` in the report directory with `dup2` (opened with `artifact_io.open_private_append`, mode 0600), and at any time it moves an output that a write fails on with `EIO`, `ENXIO`, `EBADF` or `EPIPE`, or a pipe that `poll` finds without a reader.
It replaces `sys.stdout` and `sys.stderr`, when they are the interpreter's own, with streams whose failed write moves the descriptor and is made again in the log, so the runner's and the stack manager's prints never raise inside the cleanup, and every command started afterwards inherits the log.
The runner checks both outputs before the cleanup and before the report, and records the move in the report's `cleanup.console_log`.

`runner.py` resolves the requested actions (expanding dependencies), then for
each one in registry order:

1. Skips it if the checkpoint already records a pass (except `preflight`, which
   always re-verifies identity before anything destructive is permitted).
2. Calls the handler with the shared `RunContext`.
3. Persists the checkpoint and rewrites both reports — pass or fail.

Once runtime construction succeeds, if a deploy was ever attempted the runner runs guaranteed cleanup (`destroy_deployment`) and `final-inventory`, so an interrupted action still tears down and reports.
That post-run inventory is the last look at the account, so it runs even when the `final-inventory` action already passed; in that case the action keeps its own row and duration, the re-check is recorded under `cleanup.final_inventory_recheck` (status, timestamps, duration, and whether it had to stand in for a missing action result), and its scan is the report's `final_inventory`.
A failed re-check replaces any passed result — the account is not clean, whatever the action saw earlier — and is recorded under `cleanup.final_inventory_recheck` with its error; when the scan itself failed, the report carries no final inventory rather than the earlier, superseded scan.
If construction itself fails after loading a deployed checkpoint, no unverified client is allowed to delete: the failure report marks cleanup blocked and prints the exact `--resume` recovery command instead of claiming destruction.

An action handler is just:

```python
def action_my_check(ctx: RunContext) -> dict[str, Any]:
    """One sentence describing the contract this action enforces."""
    ...
    return {"evidence": ...}  # JSON-able; lands in the checkpoint and reports
```

Raise on failure. Return the evidence you want a reviewer to be able to read
six months later. Never `print` a decision that belongs in the returned
evidence.

## Adding a check: decide the scope first

Use the narrowest option that fits.

| Situation | Where it goes |
|---|---|
| A new assertion about infrastructure an existing action already inspects | Extend that action (or a `checks/` helper it calls) |
| A behavior that needs no AWS account — config, template, or pure logic | **Not here.** Add a normal unit test under `tests/`; ordinary CI must stay offline |
| A new independently selectable phase of the run, with its own dependencies and its own pass/fail meaning | A new action |
| A new AWS resource type this run creates and must delete | `ownership/` proof + `cleanup/` deletion (see below) |

The bar for a new action is real: every action lengthens a validation run that
already costs real money and roughly two hours of wall clock. If your check
only makes sense once `topology` has passed and shares its evidence, it
probably belongs inside `topology`.

## Extending an existing action

1. Put reusable polling/validation logic in `checks/` — not inline in the
   action — if anything else could plausibly need it.
2. Add the new evidence to the dict the action returns. Keep keys stable;
   report readers and the structure tests treat them as an interface.
3. Cover the new logic in `tests/test_live_release_validation.py` with mocked
   clients. Patch helpers with `patch_live_validation_helper` (see
   [Testing your change](#testing-your-change)).

## Adding a new action

Four steps, all mechanical:

1. **Create `actions/<name>.py`** with one `action_<name>` handler and a module
   docstring naming the action.
2. **Export it** from `actions/__init__.py` (`__all__` is alphabetized).
3. **Register it** in `registry.py` with its dependencies. Order in the tuple
   is execution order; dependencies must appear earlier.
4. **Document it** in the contract table in `docs/LIVE_RELEASE_VALIDATION.md`,
   with the same name and the same dependency.

`tests/test_live_release_validation_structure.py` fails if you skip step 2, 3,
or 4, so a half-registered action cannot merge.

If the action creates AWS resources, it must also checkpoint ownership before
creating them and register teardown — otherwise `final-inventory` will
correctly fail the run for leaving residue.

## Adding a new owned resource type

This is the safety-critical path. The rule the whole harness is built around:
**a matching resource name is never proof of ownership.**

1. **Prove creation** in `ownership/`: checkpoint the resource's immutable
   identity (ARN, creation time, UID, or generation) *plus* the run tag, before
   or as it is created. Read `ownership/ecr.py` for the simplest complete
   example.
2. **Re-validate at delete time** in `cleanup/`: re-read the live resource and
   confirm the checkpointed identity still matches before issuing any delete.
   Where AWS supports it, make the delete itself conditional on the run's tags
   (`ownership/cleanup_role.py` does this for log groups via a scoped session
   policy) so a race cannot destroy a foreign resource.
3. **Account for it** in `actions/final_inventory.py`, either as "must be
   absent" or as an explicitly accepted retained resource.
4. **Keep it out of the protected baseline** by teaching `protected.py` the
   resource's identity shape, so a pre-existing account resource of the same
   type can never be matched as run-owned.

Stacks have two creation proofs. This harness uses *prepared-change-set*
authority: it prepared the change set and checkpointed its identity before
CloudFormation executed it. The [upgrade harness](../upgrade_validation/README.md),
whose stacks a `gco` subprocess deploys, uses *run-tag adoption*
(`adopt_run_tagged_stacks` in `ownership/stacks.py`): the exact run tag plus a
creation time after the phase began, with each generation an upgrade replaced
kept in `replaced_generations`. Only settings with the
`allows_run_tag_adoption` class attribute can record or honor it. A validator
that ties a retained resource to its stack must accept every ID
`_owned_stack_ids` returns, not only the current one, as `ownership/kms.py`
and `ownership/log_groups.py` do.

## Layering rules

Imports flow one way:

```text
actions/   ->  checks/, cleanup/, ownership/, protected, context, constants
cleanup/   ->  checks/, ownership/, protected, context, constants
checks/    ->  ownership/, protected, context, constants
ownership/ ->  protected, context, constants
inventory/ ->  inventory/ only (read-only, no harness state)
registry   ->  actions/
```

`cleanup/` may import `checks/` because deleting a workload reuses the same
Job primitives the checks use; nothing in `checks/` imports `cleanup/`, which is
what keeps that edge acyclic.

`ownership/`, `checks/`, and `cleanup/` must never import from `actions/`, and
nothing except `runner.py` and `__main__.py` imports `registry`. The structure
tests enforce both directions, which is what keeps the import graph acyclic as
the harness grows.

## Testing your change

The harness has two layers of test, and both run in ordinary offline CI:

- **`tests/test_live_release_validation.py`** — behavior, with mocked AWS
  clients. This is where a new check earns its coverage.
- **`tests/test_live_release_validation_structure.py`** — architecture:
  registry/docs consistency, module-to-action mapping, layering, module size
  ceiling, and docstring presence. These fail fast on a structural mistake so
  a reviewer never has to catch it by eye.

When a test needs to replace a harness helper, use the shared patcher rather
than `patch.object` on a specific module:

```python
from tests._live_validation_patching import patch_live_validation_helper

with patch_live_validation_helper("_register_job", return_value=record) as mock:
    ...
```

It installs one shared mock into every module that binds the name, so moving a
helper between modules stays a pure refactor and a stale patch target fails
loudly instead of silently running production code against a real account.

Run them together:

```bash
pytest tests/test_live_release_validation.py \
       tests/test_live_release_validation_structure.py
```

Ordinary CI must never invoke the live harness. `runner.require_local_execution`
refuses to run under `GITHUB_ACTIONS`, and that guard is itself tested.
