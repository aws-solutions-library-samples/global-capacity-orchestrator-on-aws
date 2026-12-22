# Upgrading GCO

`gco upgrade` moves a whole GCO deployment to the latest tagged release in one
command: the checked-out source, the locally installed CLI and toolchain, the
`gco-dev` container image, and every deployed CloudFormation stack. This guide
is the procedure around that command — what it does, what it destroys, what to
back up before you run it, and how to put the data back afterwards.

**Read the "What is destroyed" section before the first run.** The upgrade
recreates every regional stack, and the data inside those stacks goes with them.
`gco upgrade --in-place` updates the stacks instead, and stops before any change that would delete or replace a stateful resource ([In place, without a teardown](#in-place-without-a-teardown)).

## Table of Contents

- [How an upgrade works](#how-an-upgrade-works)
- [What is destroyed, what survives](#what-is-destroyed-what-survives)
- [The procedure](#the-procedure)
  - [1. Check](#1-check)
  - [2. Stage regional data where it survives](#2-stage-regional-data-where-it-survives)
  - [3. Run the upgrade](#3-run-the-upgrade)
  - [4. Restore the data you staged](#4-restore-the-data-you-staged)
- [If it stops halfway](#if-it-stops-halfway)
- [Variations](#variations)
  - [In place, without a teardown](#in-place-without-a-teardown)
- [Rolling back](#rolling-back)
- [What the command does not do](#what-the-command-does-not-do)
- [How the upgrade path is tested](#how-the-upgrade-path-is-tested)
- [Release notes for running deployments](#release-notes-for-running-deployments)
  - [In-cluster TLS and tracing](#in-cluster-tls-and-tracing)
  - [Tenant write fence and MLflow over HTTPS](#tenant-write-fence-and-mlflow-over-https)
  - [Clusters first deployed with v4.1.0 or earlier](#clusters-first-deployed-with-v410-or-earlier)
  - [vLLM endpoints deployed with MODEL](#vllm-endpoints-deployed-with-model)
  - [Default inference images and the endpoint sidecars](#default-inference-images-and-the-endpoint-sidecars)
  - [Stricter cdk.json validation](#stricter-cdkjson-validation)
  - [Mission reads `mission_memory.top_k` and `retention_days`](#mission-reads-mission_memorytop_k-and-retention_days)
  - [`mission_memory.dimensions` is retired](#mission_memorydimensions-is-retired)
  - [`cluster_observability.grafana.admin_user` is retired](#cluster_observabilitygrafanaadmin_user-is-retired)
  - [API calls need an IAM permission](#api-calls-need-an-iam-permission)
  - [The APIs answer over IPv6 too](#the-apis-answer-over-ipv6-too)
  - [A persistent bucket in each Region](#a-persistent-bucket-in-each-region)
  - [Workload pods reach fewer AWS resources](#workload-pods-reach-fewer-aws-resources)
  - [In-VPC hosts need the cluster security group](#in-vpc-hosts-need-the-cluster-security-group)
  - [MCP server role and its access entry](#mcp-server-role-and-its-access-entry)
  - [Workload alarms move to their Regions](#workload-alarms-move-to-their-regions)
  - [ECR replication rules of your own are kept](#ecr-replication-rules-of-your-own-are-kept)
  - [Default-deny ingress in `gco-inference`](#default-deny-ingress-in-gco-inference)
  - [Valkey and Aurora ConfigMaps only in `gco-jobs`](#valkey-and-aurora-configmaps-only-in-gco-jobs)
  - [Valkey 9 for the optional cache](#valkey-9-for-the-optional-cache)
  - [Narrower platform service-account RBAC](#narrower-platform-service-account-rbac)
  - [Endpoint and project labels on the monitor's objects](#endpoint-and-project-labels-on-the-monitors-objects)
  - [Training job admission](#training-job-admission)
  - [One admission for the REST and SQS paths](#one-admission-for-the-rest-and-sqs-paths)
  - [The inference monitor's leader Lease](#the-inference-monitors-leader-lease)
  - [Lambda dependencies follow the lock file](#lambda-dependencies-follow-the-lock-file)
  - [The streaming Lambda runs on Node.js 26](#the-streaming-lambda-runs-on-nodejs-26)
  - [The per-container GPU cap is an admission policy](#the-per-container-gpu-cap-is-an-admission-policy)
  - [Stopped inference endpoints stay stopped](#stopped-inference-endpoints-stay-stopped)
  - [Health readings and the `active_jobs` metric](#health-readings-and-the-active_jobs-metric)
  - [Job status filter and request paths](#job-status-filter-and-request-paths)
  - [Access-logs buckets use SSE-S3](#access-logs-buckets-use-sse-s3)
  - [Analytics roles act on their own domain](#analytics-roles-act-on-their-own-domain)
  - [Studio login takes an access token](#studio-login-takes-an-access-token)
  - [Studio users: first sign-in and removal](#studio-users-first-sign-in-and-removal)
  - [Studio spaces can attach Studio_EFS](#studio-spaces-can-attach-studio_efs)
  - [`Project` tag on PCS instances](#project-tag-on-pcs-instances)
  - [Add-on replay input in parts](#add-on-replay-input-in-parts)
  - [Volcano Jobs get their pods](#volcano-jobs-get-their-pods)
  - [Kueue's controller is not preempted](#kueues-controller-is-not-preempted)
  - [The keep-warm GPU pool](#the-keep-warm-gpu-pool)
  - [Pod terminations are kept on the Job](#pod-terminations-are-kept-on-the-job)
  - [The health monitor reads unfinished pods a page at a time](#the-health-monitor-reads-unfinished-pods-a-page-at-a-time)
  - [Prometheus is bounded by size as well as time](#prometheus-is-bounded-by-size-as-well-as-time)
  - [Slurm accounting deletes old records](#slurm-accounting-deletes-old-records)
  - [Versioned buckets delete expired versions](#versioned-buckets-delete-expired-versions)
  - [ECR repositories get a lifecycle policy](#ecr-repositories-get-a-lifecycle-policy)
  - [Deleting an endpoint removes its model cache](#deleting-an-endpoint-removes-its-model-cache)
  - [Finished queue records and Mission sessions expire](#finished-queue-records-and-mission-sessions-expire)
  - [Every log group has a retention](#every-log-group-has-a-retention)
  - [`gco vector` uses the deployed vector store settings](#gco-vector-uses-the-deployed-vector-store-settings)
  - [The Mooncake cold tier is deprecated](#the-mooncake-cold-tier-is-deprecated)
  - [Log groups earlier upgrades left behind](#log-groups-earlier-upgrades-left-behind)
  - [CLI exit codes, output and prompts](#cli-exit-codes-output-and-prompts)
  - [`gco` runs from the checkout's root](#gco-runs-from-the-checkouts-root)
  - [The CLI container's Dockerfile, its script and `dockerfiles/` are renamed](#the-cli-containers-dockerfile-its-script-and-dockerfiles-are-renamed)
  - [Submitting to a Local Zone the deployment does not have is refused](#submitting-to-a-local-zone-the-deployment-does-not-have-is-refused)
  - [The MCP server role reads quotas](#the-mcp-server-role-reads-quotas)
  - [Post-quantum key exchange and P-384 certificates](#post-quantum-key-exchange-and-p-384-certificates)
  - [The APIs refuse TLS 1.0 and 1.1](#the-apis-refuse-tls-10-and-11)
  - [A stuck stack's log groups are deleted with it](#a-stuck-stacks-log-groups-are-deleted-with-it)
  - [`scripts/setup-cluster-access.sh` is removed](#scriptssetup-cluster-accesssh-is-removed)
  - [`gco upgrade` to v9.10.0 or v9.10.1 stops after the teardown](#gco-upgrade-to-v9100-or-v9101-stops-after-the-teardown)
  - [A regional API stack's first delete no longer fails](#a-regional-api-stacks-first-delete-no-longer-fails)
  - [The capacity poller paces its Capacity Block calls and asks for 7-day blocks](#the-capacity-poller-paces-its-capacity-block-calls-and-asks-for-7-day-blocks)
  - [p7-rubin and trn3 join the catalog, the watch list and the NodePools](#p7-rubin-and-trn3-join-the-catalog-the-watch-list-and-the-nodepools)
  - [`gco capacity find-blocks` stops a Region at its first refused duration](#gco-capacity-find-blocks-stops-a-region-at-its-first-refused-duration)
  - [`fsx_lustre` with `PERSISTENT_2` and an S3 import path fails at synth](#fsx_lustre-with-persistent_2-and-an-s3-import-path-fails-at-synth)
  - [`fsx_lustre.data_repository_associations` links FSx directories to S3](#fsx_lustredata_repository_associations-links-fsx-directories-to-s3)
  - [The capacity poller records launch outcomes from CloudTrail, and can alert on new Capacity Blocks](#the-capacity-poller-records-launch-outcomes-from-cloudtrail-and-can-alert-on-new-capacity-blocks)
  - [`gco datasets` keeps copies of a dataset under `datasets/` in the persistent buckets](#gco-datasets-keeps-copies-of-a-dataset-under-datasets-in-the-persistent-buckets)
  - [`gco capacity recommend-region` weighs where a job's input data is](#gco-capacity-recommend-region-weighs-where-a-jobs-input-data-is)
  - [`gco capacity stay-or-move` prices waiting for capacity against moving the data](#gco-capacity-stay-or-move-prices-waiting-for-capacity-against-moving-the-data)
  - [The AWS PCS Region ranking reads an EC2 launch outlook](#the-aws-pcs-region-ranking-reads-an-ec2-launch-outlook)
  - [`gco inference invoke` and `health` send a request to a Region that runs the endpoint](#gco-inference-invoke-and-health-send-a-request-to-a-region-that-runs-the-endpoint)
  - [`gco upgrade --in-place` updates the stacks without a teardown](#gco-upgrade---in-place-updates-the-stacks-without-a-teardown)
  - [`gco upgrade --in-place` no longer stops at custom resources whose provider updates in place](#gco-upgrade---in-place-no-longer-stops-at-custom-resources-whose-provider-updates-in-place)
  - [`gco -o json upgrade` prints only its document on stdout](#gco--o-json-upgrade-prints-only-its-document-on-stdout)
  - [`gco dag run` and `gco templates run` take `--auto-region`](#gco-dag-run-and-gco-templates-run-take---auto-region)
  - [The MCP submission tools take a Region or `auto_region`, and `stay_or_move` is new](#the-mcp-submission-tools-take-a-region-or-auto_region-and-stay_or_move-is-new)
  - [SageMaker HyperPod health-monitoring agent 1.0.3557.0](#sagemaker-hyperpod-health-monitoring-agent-1035570)
  - [EKS add-ons: EFS CSI driver 4, FSx CSI driver 1.12, metrics-server 0.9.2](#eks-add-ons-efs-csi-driver-4-fsx-csi-driver-112-metrics-server-092)
  - [The Bedrock defaults move to Claude Opus 5.6](#the-bedrock-defaults-move-to-claude-opus-56)
  - [AWS Load Balancer Controller 3.8.0](#aws-load-balancer-controller-380)
  - [cert-manager 1.22](#cert-manager-122)
  - [kube-prometheus-stack 96 and the Prometheus Operator v0.96.0 CRDs](#kube-prometheus-stack-96-and-the-prometheus-operator-v0960-crds)
  - [MLflow 3.19.0 and its database migration](#mlflow-3190-and-its-database-migration)
  - [Slurm 26.11.1 on the Slinky cluster](#slurm-26111-on-the-slinky-cluster)
  - [KEDA 2.21.2, Argo CD 3.6.7, OpenCost 1.122.0, Kueue 0.21.2 and the device plugins](#keda-2212-argo-cd-367-opencost-11220-kueue-0212-and-the-device-plugins)
  - [Default inference images and the endpoint sidecars: vLLM v0.35.0 and SGLang 1.0](#default-inference-images-and-the-endpoint-sidecars-vllm-v0350-and-sglang-10)
  - [`gco autopilot --engine opencode` starts again with Kimi K3](#gco-autopilot---engine-opencode-starts-again-with-kimi-k3)
  - [`gco stacks synth --no-quiet`](#gco-stacks-synth---no-quiet)
  - [`gco tasks`, `gco mission` and `gco swarm` error lines](#gco-tasks-gco-mission-and-gco-swarm-error-lines)
  - [AWS calls that give up sooner on an unreachable endpoint](#aws-calls-that-give-up-sooner-on-an-unreachable-endpoint)
  - [Errors the CLI's Python modules raise](#errors-the-clis-python-modules-raise)
  - [MCP server tools](#mcp-server-tools)
  - [Pre-commit hook for contributors](#pre-commit-hook-for-contributors)
  - [Service access logs show the path as sent](#service-access-logs-show-the-path-as-sent)
  - [AWS calls without settings of their own retry in standard mode](#aws-calls-without-settings-of-their-own-retry-in-standard-mode)
  - [CloudWatch Observability add-on 8](#cloudwatch-observability-add-on-8)
  - [DCGM exporter 4.10 and the GPU dashboard](#dcgm-exporter-410-and-the-gpu-dashboard)
  - [VPC CNI 1.23.3 on the HyperPod nodes](#vpc-cni-1233-on-the-hyperpod-nodes)
  - [Slurm 26.11 on the Slinky cluster](#slurm-2611-on-the-slinky-cluster)
  - [PCS clusters default to Slurm 26.05](#pcs-clusters-default-to-slurm-2605)
  - [EMR Serverless `emr-spark-8.2.0`](#emr-serverless-emr-spark-820)
  - [Autopilot's DeepWiki companion is the official remote server](#autopilots-deepwiki-companion-is-the-official-remote-server)
  - [kube-prometheus-stack 94 and the Prometheus Operator CRDs](#kube-prometheus-stack-94-and-the-prometheus-operator-crds)
  - [Kueue 0.21.0 and its stored-version check](#kueue-0210-and-its-stored-version-check)
  - [Kubeflow Trainer 2.4.0](#kubeflow-trainer-240)
  - [AWS Load Balancer Controller 3.7.0](#aws-load-balancer-controller-370)
  - [MLflow 3.18.0 and its database migration](#mlflow-3180-and-its-database-migration)
  - [Argo CD 3.6](#argo-cd-36)
  - [KubeRay 1.8.0](#kuberay-180)
  - [Crossplane 2.5](#crossplane-25)

## How an upgrade works

GCO has two tiers of stacks. The **control plane** — `<project>-global`,
`<project>-api-gateway`, `<project>-monitoring`, each Region's
`<project>-<region>-persistent` when `regional_persistent_bucket.enabled` is
true and, when the analytics environment is enabled, `<project>-analytics` —
holds the shared state: DynamoDB tables, the model and cluster-shared S3
buckets, the persistent buckets, the image registry, the backup vault, the
cost-report bucket, the auth secret, the private TLS root, and the SageMaker
Studio domain with its home directories and Cognito users.
The **workload tier** — one `<project>-<region>` stack and one
`<project>-regional-api-<region>` bridge per entry in
`deployment_regions.regional` — holds the EKS clusters and everything that runs
in them.

A release can change the workload tier in ways CloudFormation cannot apply in
place (cluster configuration, add-on wiring, storage layout), so the upgrade
does not try. It scales the workload tier to zero and builds it again on the new
release, while the control plane is updated in place and keeps its state
(`--in-place` tries instead, and stops at the first change it cannot make without deleting or replacing a stateful resource; see [In place, without a teardown](#in-place-without-a-teardown)):

1. **Resolve the release.** Fetch the tags of the git remote and pick the highest
   `vMAJOR.MINOR.PATCH` (or the tag named with `--ref`).
2. **Move the checkout.** `git checkout --detach <tag>`. `cdk.json` is the
   deployment's configuration, not the release's, so its exact bytes are
   snapshotted first, copied to `cdk.json.pre-upgrade-<UTC time>`, and written
   back afterwards — your project name, Regions and feature toggles are what
   deploys, not the release's defaults. The bytes are written back even when
   the checkout fails; the copy is deleted once they are back and kept when
   anything fails.
3. **Refresh the local install.** `pip install -e '.[cdk,...]'` when the running
   `gco` is the editable install of this checkout: the `cdk` extra plus every
   extra that was already installed, so the CDK library the redeploy synthesizes
   with follows the release's pins. Then `npm ci` when the checkout has its own
   CDK toolchain, and a rebuild of the `gco-dev` image when a container runtime
   and the image are present.
4. **Scale the workload tier to zero.** First the checkout's deployable sources
   are checked: the redeploy refuses files other users cannot read, so the
   command stops here, with no stack touched, rather than after the teardown
   (see [If it stops halfway](#if-it-stops-halfway)). Then the new release's
   configuration loader reads the preserved `cdk.json`, with any `--enable`
   overrides: each warning it has (a deprecated key, a key that no longer takes
   effect) is printed with what to do instead, and a `cdk.json` it rejects stops
   the command here too, with the loader's message. Upgrades from v8.23.0 or
   earlier skip this check; their teardown's first synth stops on the same
   error before deleting anything. Then API Gateway is asked whether it
   accepts each API's TLS security policy (see
   [CUSTOMIZATION.md → API Gateway TLS Security Policy](CUSTOMIZATION.md#api-gateway-tls-security-policy)),
   and a refusal stops the command here too. Upgrades from v9.9.0 or earlier
   skip this check. The monitoring stack is
   then updated in place with `--context gco:control-plane-only=true` so it
   stops referencing the regional stacks, and every regional API bridge and
   regional stack is destroyed — the same teardown as
   `gco stacks destroy-all --keep-control-plane`, with its retry loop and its
   sweeps of orphaned bastions, implicit log groups and dynamically provisioned
   EBS volumes. Any of the regional stack's roles that something outside the
   stack put into an instance profile are removed from it first, so the role
   delete cannot leave the stack in `DELETE_FAILED`. The teardown is the one in
   the release you upgrade from (see [Run the upgrade](#3-run-the-upgrade)), so upgrades from v8.14.0 or
   earlier do not get this sweep; see [If it stops halfway](#if-it-stops-halfway).
5. **Deploy-all on the new release.** `<project>-global`,
   `<project>-api-gateway` and (when enabled) `<project>-analytics` are updated
   in place, the regional stacks and their bridges are recreated from
   `cdk.json`, and the monitoring stack is updated back to the full topology.

Expect 45–90 minutes for a single Region (EKS cluster deletion and creation
dominate); `--parallel` overlaps the regional work when there are several.

## What is destroyed, what survives

| Resource | Where it lives | During `gco upgrade` |
|----------|----------------|----------------------|
| EFS file system (`gco-shared-storage` and its access points) | regional stack | **Destroyed.** Recovery points in the backup vault survive (the vault is in the global stack and is not purged), but the file system itself is recreated empty |
| FSx for Lustre | regional stack | **Destroyed.** `SCRATCH_2` deployments are ephemeral by design; anything not exported to S3 is gone |
| Valkey Serverless, Aurora Serverless v2 (pgvector) | regional stack | **Destroyed** (Aurora automated backups follow the cluster's retention setting; a manual snapshot survives) |
| In-cluster PersistentVolumes — Prometheus, Grafana, Alertmanager, MLflow, the Slurm controller state and accounting database | EBS volumes the cluster's CSI driver provisioned | **Deleted** once the cluster is confirmed gone, exactly as `destroy-all` does. Pass nothing to keep them — take EBS snapshots first if you want the history. Slurm's nightly accounting dumps are in the regional-shared bucket (`slurm/accounting-backups/`), so they follow that bucket's row |
| Regional-shared bucket (`regional-shared:<region>`) | regional stack | **Destroyed** unless `regional_shared_bucket.removal_policy` is `retain` ([REGIONAL_SHARED_BUCKET.md](REGIONAL_SHARED_BUCKET.md#removal-policy)) |
| Regional persistent bucket (`regional-persistent:<region>`) | `<project>-<region>-persistent`, when `regional_persistent_bucket.enabled` is true | Survives — the upgrade keeps this stack with the control plane ([REGIONAL_PERSISTENT_BUCKET.md](REGIONAL_PERSISTENT_BUCKET.md)) |
| Running jobs, inference endpoints, queued work on a cluster | regional stack | **Gone.** Drain the clusters first: let jobs finish or resubmit them afterwards; inference endpoints have to be recreated |
| KMS key for the cluster's Kubernetes Secrets (`EksSecretsEncryptionKey`) | regional stack | **Kept, and replaced.** CloudFormation retains the old key, which stays enabled and billed, and the recreated stack gets a new one; [schedule the old key's deletion](CLI.md#the-eks-secrets-key-a-regional-stack-retains) once the upgrade has finished |
| Cluster-shared bucket, model bucket, DynamoDB tables (jobs, templates, webhooks, vector store), ECR image registry | global stack | Survive — updated in place |
| Auth secret, private TLS root CA, API Gateway, WAF, aggregator | API Gateway stack | Survive — updated in place |
| Cost-report bucket, Glue/Athena, alarms, dashboard | monitoring stack | Survive — updated in place (the dashboard briefly shows only its control-plane sections while the workload tier is down) |
| SageMaker Studio domain, Studio home directories (EFS), Cognito users, analytics buckets | analytics stack, when enabled | Survive — updated in place |
| Global Accelerator, endpoint groups, traffic-dial state | global stack | Survive; the regional ALBs re-register as the regional stacks come back |
| CDK bootstrap stacks, IAM roles outside GCO | account | Untouched |

Everything in the first six rows is what step 2 of the procedure is for.

## The procedure

### 1. Check

```bash
cd global-capacity-orchestrator-on-aws   # your checkout
gco upgrade --check
```

`--check` fetches the tags, synthesizes the stack list, and prints the plan —
the release you are on and the one you would move to, what happens to the
checkout and the local install, and exactly which stacks will be destroyed —
without changing anything. `gco -o json upgrade --check` gives the same as one
document (`up_to_date`, `plan.target`, `plan.workload_stacks`, …).

If the checkout has local modifications other than `cdk.json`, commit or stash
them now; the upgrade refuses to move a dirty checkout.

### 2. Stage regional data where it survives

Two kinds of storage survive the upgrade: each Region's
[persistent bucket](REGIONAL_PERSISTENT_BUCKET.md) and the cluster-shared
bucket. Stage everything from the first six rows of the table above that you
want to keep in one of them:

- **The persistent bucket**, `regional-persistent:<region>`, is in the same
  Region as the data, so copies stay in-Region, and a Job in `gco-jobs` can
  write to it directly. It exists when `regional_persistent_bucket.enabled` is
  true. A deployment first created with v9.1.0 or earlier has no persistent
  bucket until you turn it on after an upgrade
  ([A persistent bucket in each Region](#a-persistent-bucket-in-each-region)).
- **The cluster-shared bucket**, `cluster-shared`, lives in the global stack and
  is reachable from every Region. Use it when the persistent bucket is not
  deployed, or when another Region or SageMaker Studio must read the data.

Typical steps, adapt to what you actually use:

```bash
# Let running work finish (or record what to resubmit).
gco jobs list --all-regions
gco inference list

# EFS / FSx contents: pull them through a helper pod, then push them up.
# (A Job can also copy them straight into the persistent bucket; see
# REGIONAL_PERSISTENT_BUCKET.md → Staging data before an upgrade.)
gco files download outputs/ ./staged/efs-outputs -r us-east-1 -t efs
gco files download checkpoints/ ./staged/fsx-checkpoints -r us-east-1 -t fsx
gco storage sync regional-persistent:us-east-1 ./staged --direction upload --prefix upgrade/$(date +%F)/
# Without a persistent bucket:
#   gco storage sync cluster-shared ./staged --direction upload --prefix upgrade/$(date +%F)/

# Regional-shared bucket: copy it into the persistent bucket (or flip it to
# retain and redeploy before upgrading — see REGIONAL_SHARED_BUCKET.md).
gco storage sync regional-shared:us-east-1 ./staged/regional-shared
gco storage sync regional-persistent:us-east-1 ./staged/regional-shared --direction upload --prefix upgrade/$(date +%F)/regional-shared/

# Aurora pgvector: take a manual snapshot (survives the cluster) or dump with pg_dump.
# Valkey: export a snapshot if the data matters; it is a cache for most deployments.
# Prometheus / Grafana / MLflow history: EBS snapshots of the PVs if you want it back.
```

`gco storage sync` never deletes destination-side objects and `--dry-run` shows
the transfer plan first. Keep the local `./staged` copy until step 4 has finished.

### 3. Run the upgrade

```bash
gco upgrade
```

The command prints the plan again, names every stack it will destroy, and asks
you to type the project name. `-y` skips the prompt for unattended runs;
`--parallel` overlaps the regional destroys and deploys. Progress is printed per
stack; the redeploy half is the same output `gco stacks deploy-all` produces.

When it finishes, open a new shell: the process that ran the upgrade was still
executing the previous release's CLI code, and the CLI container shell function
starts a fresh container from the rebuilt image. `gco --version` should now
report the new release, and `gco stacks status <project>-<region> -r <region>`
should show `CREATE_COMPLETE`.

### 4. Restore the data you staged

The new regional stacks start empty. Put back what the workloads need:

```bash
gco stacks access -r us-east-1                                                         # kubectl access to the new cluster
gco storage sync regional-persistent:us-east-1 ./staged --prefix upgrade/$(date +%F)/  # or straight from S3 in a job
gco storage sync regional-shared:us-east-1 ./staged/regional-shared --direction upload
gco models list                                                                        # model weights were never touched
gco inference deploy ...                                                               # recreate endpoints
gco jobs submit ...                                                                    # resubmit work
```

Jobs that read their inputs from the persistent, cluster-shared or model
buckets need nothing restored; only data that lived inside a regional stack
does. Delete the staged objects from the persistent bucket once you no longer
need them, or let `regional_persistent_bucket.expiration_days` expire them.

## If it stops halfway

Every step reports what it did, and the command tells you where it stopped.

- **Before the checkout** (dirty tree, no release tags, no container runtime):
  nothing has changed. Fix the cause and rerun.
- **At the checkout** (`git checkout --quiet --detach <tag> failed`, for
  example because an untracked file is in the way of one the release adds):
  `cdk.json` is written back as it was, and the message names the
  `cdk.json.pre-upgrade-<UTC time>` copy it kept. Move the named file aside,
  delete the copy, and rerun. If the message says `cdk.json` itself could not
  be restored, copy that file over `cdk.json` before running anything else.
- **After the checkout, during the install refresh**: the checkout is on the new
  release; the message names the `pip`/`uv` command to run by hand, then
  `gco upgrade --skip-checkout` finishes the stack cycle.
- **At the source check, before the teardown** (`N deployable path(s) in the
  checkout are not readable by every user`): the checkout and local install are
  on the new release and no stack has changed. Make the named sources
  readable — `chmod -R a+rX lambda gco service_images pyproject.toml
  requirements-lock.txt` from the repository root; see
  [TROUBLESHOOTING.md → Deploy Refuses Owner-Only Sources](TROUBLESHOOTING.md#deploy-refuses-owner-only-sources-restrictive-umask)
  — then `gco upgrade --skip-checkout`.
- **At the configuration check, before the teardown** (`Stopped before the
  teardown: the checked-out release rejects cdk.json: ...`): the checkout and
  local install are on the new release and no stack has changed. The message
  is the new release's validation error and names the key to change; the
  warnings printed above it name every deprecated or ignored key. Edit
  `cdk.json`, then run `gco upgrade --skip-checkout`. The loader stops at the
  first error, so a
  second problem shows on the next run. The same check also stops the command
  when it cannot run at all, for example when the CDK library is missing
  (`... configuration check could not run`).
- **At the first stack step, with `npm X is required to package the inference
  streaming Lambda; found Y`**: the new release pins a different npm (the
  `packageManager` field of its `package.json`), and the CDK app packages the
  streaming Lambda only with that exact version. Packaging runs before the
  first CloudFormation call, so no stack has changed, even though the message
  arrives as `Upgrade failed during the stack cycle`; the checkout and local
  install are on the new release. Run the `npm install --global npm@X` the
  message names, then `gco upgrade --skip-checkout`. If you run `gco` through
  the CLI container, the message names the image rebuild instead: the npm it
  checks comes from the `gco-dev` image the failing run started in, and
  rebuilding the image during the upgrade does not change a container that is
  already running. Run `./scripts/install-cli-container.sh` on the host, then
  `gco upgrade --skip-checkout`.
- **During the stack cycle**: the checkout and local install are on the new
  release. The failing stack is named; `gco stacks status <stack> -r <region>`
  and the CloudFormation console show why. An error that interrupts the cycle
  itself (credentials that expired, a dropped network) is reported as
  `Upgrade failed during the stack cycle`. Either way, once fixed, rerun
  `gco upgrade --skip-checkout` — the teardown half is idempotent (already
  deleted stacks are skipped) and the deploy half is the ordinary deploy-all.
- **A regional stack in `DELETE_FAILED` on an `AWS::IAM::Role` with "must
  remove roles from instance profile first"**: something outside the stack put
  that role into an instance profile. The process running the upgrade still
  executes the previous release's CLI, so an upgrade from v8.14.0 or earlier
  does not detach it. Find the profile and remove the role from it (the
  profile itself is not GCO's to delete), then rerun
  `gco upgrade --skip-checkout`, which now runs the new release's teardown:

  ```bash
  aws iam list-instance-profiles-for-role --role-name <role-physical-id>
  aws iam remove-role-from-instance-profile --instance-profile-name <profile> --role-name <role-physical-id>
  ```

- **Container image rebuild or `npm ci` failures** are warnings, not stops: the
  stack cycle runs regardless, and `./scripts/install-cli-container.sh` or `npm ci`
  can be rerun afterwards.

## Variations

- **A specific release**: `gco upgrade --ref v8.1.0`. Only tagged releases are
  accepted; the command does not move between arbitrary commits.
- **A fork**: if your fork tracks upstream as a remote, `--remote upstream`
  resolves the release from there. If you merge upstream releases into your own
  branch instead, merge first and run `gco upgrade --skip-checkout` to cycle the
  stacks on what you merged.
- **Already on the latest release** (for example after a manual `git checkout`):
  `gco upgrade` says so and exits; `--force` runs the stack cycle anyway.
- **Run-scoped feature overrides**: if you deployed with
  `gco stacks deploy-all --enable fsx_lustre,valkey`, pass the same `--enable`
  to `gco upgrade` so the teardown evaluates the same app and the redeploy keeps
  the features on. Committing the toggles to `cdk.json` avoids the need.
- **Scaling to zero without upgrading**: `gco stacks destroy-all
  --keep-control-plane` is the teardown half on its own; see
  [Scaling to zero workload Regions](CUSTOMIZATION.md#scaling-to-zero-workload-regions).

### In place, without a teardown

`gco upgrade --in-place` resolves the release, moves the checkout and refreshes the local install as the default upgrade does, and then updates every stack in place instead of destroying and recreating the regional stacks.
It takes the stacks one at a time, in the order `gco stacks deploy-all` deploys them: the global tier, each Region's stack, the regional API bridges, then the monitoring stack.
For each stack, CDK prepares a change set without running it, and the command reads every change in it (every page, and the change sets of nested stacks) before it decides.
A safe change set runs, and a stack with nothing to change is skipped.

A change set is unsafe when one of its changes can delete or replace a stateful resource: a `Remove`, a `Modify` whose `Replacement` is `True` or `Conditional`, or any action other than `Add` and `Import`.
`Conditional` counts because CloudFormation decides it only while the change set runs, so a replacement cannot be ruled out beforehand.
One kind of `Conditional` does not count: CloudFormation also reports it for a property that takes its value from another resource (`Ref` or `Fn::GetAtt`) whenever that resource changes, even in place.
A Lambda function whose code, environment or tags change keeps its ARN, so a custom resource whose `ServiceToken` is that ARN keeps its value and is not replaced.
Such a property is judged to keep its value when it refers to the `Ref` or ARN of a resource that is updated in place, or to any attribute of a resource that is not changed or whose update changes only its tags and properties of this same kind.
The regional stack's `HelmInstallCharts` custom resource, which starts the add-on convergence and changes on every deploy, is judged updated in place as well: its provider answers every update with the same physical ID, so CloudFormation never replaces it (`IN_PLACE_CUSTOM_RESOURCES`).
Stateful means a resource that holds data, or an identity a new one does not bring back: file systems, buckets, tables, databases, caches, queues, log groups, keys, secrets, the Cognito user pool, the Studio domain, and the EKS, PCS and HyperPod clusters.
The REST APIs (their invoke URLs), Elastic IPs, the accelerator and SNS topics (their subscriptions) count too, and so does every custom resource, whose deletion runs code that can remove what it created, such as Helm releases or a bucket's objects.
`STATEFUL_RESOURCE_TYPES` in [`cli/stacks/change_safety.py`](../cli/stacks/change_safety.py) is the list.
A change the check cannot read, and a nested stack whose own change set it was not given, are unsafe as well.

What stops the upgrade (nothing is torn down, and nothing falls back to the default upgrade):

- **An unsafe change set.** It is deleted without running. The command prints each blocking resource with the reason and the properties CloudFormation names as the cause, then the stacks it updated and the ones it did not reach, and exits 1.
  To finish, stage the data of the listed resources ([The procedure](#the-procedure), steps 2 to 4) and run `gco upgrade --skip-checkout`: it recreates the regional stacks and updates the others in place, so it makes the same change.
- **A stack CloudFormation cannot update from its status**, such as `UPDATE_ROLLBACK_FAILED`, a failed delete, or an operation in progress. The in-place upgrade deletes no stack: bring the stack back to a completed state, then run `gco upgrade --in-place --skip-checkout`.
- **A change set CloudFormation could not create, or one that ran and rolled back.** The stack's failure events are printed. Fix the cause and run `gco upgrade --in-place --skip-checkout`; the stacks it already updated then have no changes.

What it guarantees, and what it cannot know:

- No change set that can delete or replace a stateful resource runs, so the data the default upgrade asks you to stage stays where it is.
- Nodes, add-ons and pods can still restart while their stack updates, and an EKS version change takes as long as it does in any update.
- The check judges CloudFormation resources only. A change inside a cluster that a stack update triggers, such as a Helm chart upgrade, is not one, and neither is the data inside a resource that an update changes in place, such as a database engine upgrade.
- A custom resource's provider decides while it runs whether an update replaces the resource. The change set cannot show that, so a custom resource blocks only when CloudFormation reports it removed or replaced.

`gco upgrade --check --in-place` previews the cycle: it prepares the change set of every deployed stack, judges it, deletes it, and prints the verdict for each stack without changing any (CDK still builds and uploads the release's assets, as for a deploy).
It judges the templates of the release the checkout holds, so it runs with `--skip-checkout` or when the checkout is already at the target, and otherwise says why it did not.
Each change set is judged against the stacks as they are, before the ones ahead of it update, so the preview is indicative: the upgrade judges every change set again before it runs it.
`gco -o json upgrade --check --in-place` reports the preview as `in_place.preview`, and an in-place run reports every stack's outcome and verdict under `steps.stacks`, also when it stops.

The default upgrade stays the teardown: `--in-place` is opt-in, and it does not combine with `--parallel`.
The stack cycle runs in the process that started the upgrade, which still runs the release you upgrade from ([Run the upgrade](#3-run-the-upgrade)), so `--in-place` is there only when you upgrade from a release that has it.
From an earlier release, move the checkout yourself, keeping your `cdk.json`, refresh the install as step 3 of [How an upgrade works](#how-an-upgrade-works) describes, and run the new release's in-place cycle from a new shell:

```bash
cp cdk.json ../cdk.json.mine && git checkout -- cdk.json
git fetch --tags origin && git checkout --detach v<new>
cp ../cdk.json.mine cdk.json
pip install -e '.[cdk]'
gco upgrade --in-place --skip-checkout
```

## Rolling back

There is no one-step rollback for an upgrade that completed: the regional
stacks were recreated. To go back, run the same procedure toward the previous
release — `gco upgrade --ref v<previous>` — after staging data again.
`gco upgrade` treats any tagged release as a valid target, so a downgrade is the
same command with an older tag. Release notes on the GitHub Releases page say
when a release changes shared-state schemas in a way that makes going back
unsafe.
After an in-place upgrade, `gco upgrade --in-place --ref v<previous>` can go back in place too; like any in-place run, it stops at a change set that is not safe.

## What the command does not do

- It does not run outside a git checkout of the repository: the CDK app and the
  release history both live there. The CLI you run it with may be installed from
  anywhere; if it is not the editable install of the checkout, the command says
  so and leaves reinstalling it to you.
- It does not edit `cdk.json`, and it does not add or remove Regions; that is
  `gco stacks regions`.
- It does not back up or restore data. Steps 2 and 4 are yours.
- It is not exposed as an MCP tool: it replaces the checkout the MCP server
  itself runs from.

## How the upgrade path is tested

Releases whose changes can affect this path are validated live with
`gco release validate-upgrade` ([UPGRADE_VALIDATION.md](UPGRADE_VALIDATION.md)).
It deploys the previous release with that release's own `gco`, runs its
`gco upgrade` to the new commit, and requires what this guide promises: the
control-plane stacks updated in place, the regional stacks recreated, a job
template written before the upgrade still there afterwards, cdk.json
unchanged, and a healthy deployment. It then tears everything down and checks
that nothing was left behind.

## Release notes for running deployments

`gco upgrade` rebuilds the regional stacks, so a cluster it creates starts in
the new release's state. The notes below describe what an operator sees when a
running deployment is instead updated in place with `gco stacks deploy-all` on
a newer checkout, plus any account-level effect that applies either way.

Each note opens with the release it first shipped in.
When you update a deployment, the notes that apply are the ones from releases after the release it runs.

### In-cluster TLS and tracing

Since v8.7.0.

The release that moves every in-cluster hop to verified HTTPS
([ARCHITECTURE.md → In-cluster TLS](ARCHITECTURE.md#in-cluster-tls)) and adds
OpenTelemetry tracing ([MONITORING.md → Distributed tracing](MONITORING.md#distributed-tracing))
changes running clusters in these ways during an in-place redeploy:

- **The cost API is unavailable until its certificate exists.** The single
  cost-monitor pod (`Recreate`) now mounts the `cost-monitor-tls` Secret, which
  cert-manager issues in the post-Helm pass, and the updated manifest processor
  dials the cost monitor on 8443. Until the new pod is running, the
  `/api/v1/cost/*` routes answer 503.
- **Model endpoints re-roll once.** The inference monitor adds the
  `endpoint-tls-proxy` sidecar to every existing endpoint and moves its Service
  to port 8443 in place. The updated monitor itself starts only once the
  post-Helm pass has issued its `inference-monitor-tls` certificate, while the
  updated inference proxy dials 8443 from the base pass on, so each endpoint is
  unavailable through the inference proxy until its first TLS-capable pod is
  Ready, which also needs a free GPU and a model load; see
  [INFERENCE.md → Model Endpoint TLS](INFERENCE.md#model-endpoint-tls).
  Workloads of your own that call model Services directly must switch to
  `https://<service>.gco-inference.svc.cluster.local:8443` and trust the
  internal CA.
- **Grafana restarts once.** Its Deployment switches to the `Recreate` strategy
  and its pod gains the `grafana-tls-proxy` sidecar and an amd64 node selector.
  The OpenCost pod rolls once for the same sidecar and node selector.
- **The API certificates move to the internal CA.** The base pass deletes the
  old `gco-api-selfsigned` Issuer; the post-Helm pass re-points the
  health-monitor, manifest-processor, and inference-proxy Certificates at the
  `gco-internal-ca` ClusterIssuer, and their sidecars load the re-issued leaves
  in place. Prometheus's verified scrapes of those pods fail until then. The
  inference proxy builds its model-endpoint client per request from the CA
  bundle on disk, so once the kubelet has refreshed its re-issued `ca.crt` it
  trusts the internal CA from the next request on, without a restart.
- **CloudWatch Transaction Search is switched on and left on.** Each regional
  stack turns Transaction Search on in its Region unless it already is. The
  setting is account-wide in that Region, moves every X-Ray trace there to
  CloudWatch Logs pricing, and is not turned off by any later destroy or
  upgrade. Set `tracing.enable_transaction_search` to `false` before deploying
  if your organization manages it, or `tracing.enabled` to `false` for no
  tracing at all.

### Tenant write fence and MLflow over HTTPS

Since v8.8.0.

The release that fences the monitor's objects in the tenant namespaces
([ARCHITECTURE.md → Tenant write fence](ARCHITECTURE.md#tenant-write-fence))
and moves MLflow's clients to verified HTTPS changes running clusters in these
ways during an in-place redeploy:

- **Only the inference monitor changes what it manages in `gco-inference`.**
  The new base-pass policy `gco-tenant-write-fence` applies to every other
  identity, cluster administrators and the kubectl applier included. A
  `kubectl edit`, `kubectl set image` or `kubectl rollout restart` of a
  monitor-managed Deployment, or an edit of a ConfigMap or Secret it manages,
  is refused; change an endpoint through `gco inference` (`update-image`,
  `scale`, `canary`, `stop`/`start`) instead. Annotations, scaling and deletes
  stay allowed. Only cert-manager may write
  `gco-inference/gco-inference-tls`, and only trust-manager
  `gco-jobs/gco-internal-ca`.
- **Tenant objects must not carry the monitor's label on their own metadata.**
  Manifests that Argo CD, Crossplane or kro apply to `gco-inference` may keep
  `gco.io/type: inference` on pod templates, not on the Deployment, Service or
  other object itself (the examples no longer do). An object created with it
  before this release can no longer be changed by its tool, not even to drop
  the label: delete it, and the tool recreates it without the label.
- **Platform pods roll once.** The five platform Deployments, new
  queue-processor Jobs and the Grafana credential rotator gain a
  `kubernetes.io/arch: amd64` node selector, because the service images are
  built for amd64 only and the `cpu-general` pool also provisions Graviton
  nodes.
- **MLflow restarts once, and its clients move to HTTPS.** The tracking server
  pod (`Recreate`) gains the `mlflow-tls-proxy` sidecar and the amd64 node
  selector, and trust-manager is installed with it (namespace
  `trust-manager`) to publish the internal CA as the ConfigMap
  `gco-jobs/gco-internal-ca`. The `gco.io/mlflow-client` label now admits the
  HTTPS port (5443) only. Point jobs at
  `https://mlflow-tls.monitoring.svc.cluster.local:5443`, mount that ConfigMap
  and set `MLFLOW_TRACKING_SERVER_CERT_PATH` to its `ca.crt`, as
  [`examples/mlflow-tracking-job.yaml`](../examples/mlflow-tracking-job.yaml)
  does. A job that still dials `http://mlflow.monitoring:5000` reaches the
  server only through `allow-vpc-egress`, where `vpc_endpoint_cidrs` covers
  the pod subnets (the default). `gco monitoring open --service mlflow` is
  unchanged. Disabling MLflow removes trust-manager too; its `Bundle` CRD
  stays.
- **CA renewals need no restarts.** The cost monitor's OpenCost client and the
  Mooncake PD proxy now build their TLS clients per call from the CA bundle on
  disk, like the inference proxy.
- **Header bytes outside Latin-1 no longer turn into a 500.** The inference
  proxy and the PD proxy relay request and response header bytes as they were
  sent, and an HMAC signature or content hash that is not 64 lowercase hex
  characters is refused with 403.
- **`gco stacks deploy` checks that the deployable sources are readable.** A
  checkout made under a restrictive umask (such as 077) left owner-only files
  that the packaged Lambdas and service images could not read at runtime. The
  deploy, the orchestrated deploy and the release harness now refuse to start
  and name the files (fix them with `chmod -R a+rX` or re-clone under umask
  022), and the CLI's own Lambda builds set their file modes explicitly.
  `gco upgrade` runs the same check after its checkout and before its teardown,
  so an upgrade the redeploy would refuse stops with every stack intact; this
  takes effect from the upgrade after this release, because an upgrade runs the
  CLI it started with. Code
  an older CLI already uploaded owner-only stays in the bootstrap bucket until
  its object is deleted once; see
  [TROUBLESHOOTING.md → Deploy Refuses Owner-Only Sources](TROUBLESHOOTING.md#deploy-refuses-owner-only-sources-restrictive-umask).

### Clusters first deployed with v4.1.0 or earlier

Since v9.0.0.

Releases up to v4.1.0 published the API through an internet-facing ALB that
EKS Auto Mode built from the Ingress `gco-system/gco-ingress`, the IngressClass
`alb` and the IngressClassParams `alb`. v5.0.0 moved the API to the internal
Gateway ALB but left those objects, and with them the old load balancer, on
clusters updated in place; it routes to a Service port that no longer exists.

- **The old load balancer is deleted.** The base pass now deletes the Ingress,
  then the IngressClass and the IngressClassParams, and EKS Auto Mode removes
  the load balancer it built for them.
- **Ingresses of your own on the `alb` class lose their load balancer too.**
  The `alb` class was the cluster's default IngressClass. Before redeploying,
  create an IngressClass and IngressClassParams of your own under another name
  and point those Ingresses at it with `spec.ingressClassName`.

### vLLM endpoints deployed with MODEL

Since v8.13.1.

From v8.12.0 the inference monitor starts vLLM with `--model $(MODEL)` when an
endpoint names its model only through `-e MODEL=...`. Earlier releases did not,
so those endpoints serve vLLM's built-in default model (`Qwen/Qwen3-0.6B` for
v0.31.0 and v0.32.0) and `gco inference invoke` gets a 404 for the model it asks for.

- **Running endpoints keep their arguments.** The monitor renders a
  Deployment's arguments only when it creates it, so an in-place
  `gco stacks deploy-all` leaves an affected endpoint serving the default
  model. Recreate it once its Regions run the new release; `gco upgrade`
  recreates every endpoint anyway. See
  [TROUBLESHOOTING.md → Invoke Says the Model Does Not Exist](TROUBLESHOOTING.md#invoke-says-the-model-does-not-exist).
- **`gco inference models <endpoint>` shows what an endpoint serves.** From
  the release after v8.13.0, `invoke` also names the served model when vLLM
  rejects the requested one.

### Default inference images and the endpoint sidecars

Since v9.6.0.

The default vLLM image moves from `vllm/vllm-openai:v0.32.0` to `v0.34.0`, and the default Triton image from `nvcr.io/nvidia/tritonserver:26.09-py3` to `26.11-py3`.
They are the images GCO picks when you do not: the Mooncake modes of `gco inference deploy` without `-i`, the per-Region Mooncake master, the dashboard presets and the examples.
An in-place `gco stacks deploy-all` changes running endpoints in these ways:

- **Running endpoints keep their model images.** The image is part of an endpoint's spec, so an in-place deploy does not change it.
  Move an endpoint with `gco inference update-image <name> -i vllm/vllm-openai:v0.34.0`, or try it first with `gco inference canary`.
- **A running Mooncake master keeps its image.** The monitor creates the per-Region `mooncake-master` StatefulSet only when it is absent, so a master created before the update stays on v0.32.0 while new store endpoints default to v0.34.0.
  Delete the StatefulSet once no store endpoint uses it, and the monitor recreates it on the new image for the next one.
- **vLLM v0.34.0 sizes the KV cache differently.** An endpoint moved to v0.34.0 gets `--block-size 64` (was 16) and the extensible KV cache with `gpu_memory_utilization` 1.0, unless its arguments set them; pass `--extra-args=--block-size --extra-args 16` or `--extra-args=--gpu-memory-utilization --extra-args 0.9` to keep the v0.32.0 behavior.
  `VLLM_USE_V2_MODEL_RUNNER=0` now fails at startup, because Model Runner V1 is gone.
- **Endpoints roll once for the TLS sidecar.** The sidecar image moves to `python:3.14.10-slim` (by digest, from the ECR Public mirror), and the updated monitor patches it into every endpoint Deployment stamped with the old one.
  The old pod serves until its replacement is Ready, which needs a free GPU (or a new node) and a model load.
  The patch changes only the sidecar, so the replacement keeps the `model-sync` init container its Deployment was created with; endpoints created after the update run `model-sync` on AWS CLI 2.42.7 (was 2.39.3), where `aws s3 sync` behaves as before and the CLI's standard retry mode backs off sooner since 2.40.0.
- **The Slurm accounting backup uploads with AWS CLI 2.42.7** from its next scheduled run.
- **The inference API forwards `POST /v1/decisions`.**
  vLLM's implementation of OpenAI's Decisions API (since v0.33.0) now reaches a vLLM endpoint through `/inference/<name>/v1/decisions`, beside `/v1/systemone`; it answers only on an endpoint whose image is v0.33.0 or newer and whose model has a generating read strategy ([INFERENCE.md → The OpenAI Decisions API](INFERENCE.md#the-openai-decisions-api-v1decisions)).

### Stricter cdk.json validation

Since v9.0.0.

This release validates every block of `cdk.json` when the app synthesizes,
before any stack changes. `gco upgrade` keeps your `cdk.json` byte for byte,
and the `cdk.json` files earlier releases shipped (v8.23.0 included) still
pass, with the deprecation warnings below. A file you edited can fail: each
error names the full key path (for example `cost_monitoring.reports.interval`)
and what the key accepts, and `gco stacks synth` shows it without deploying.

**A rejected `cdk.json` stops the upgrade before any stack changes.**
`gco upgrade` runs the CLI it was started with. An upgrade started from
v8.23.0 or earlier has no configuration check of its own, so the new
release's loader first runs in the teardown's opening `cdk list`, which fails
before any stack is touched. The message reads `Upgrade failed during the
stack cycle: Failed to list stacks: ...`, followed by the CDK output that
holds the validation error; its "Stacks may be partly torn down" does not
apply. Upgrades started from this release on check the file before the
teardown and print each warning ([step 4](#how-an-upgrade-works)). Either
way, fix `cdk.json` and run `gco upgrade --skip-checkout`
(see [If it stops halfway](#if-it-stops-halfway)).

**String flags are never read differently on upgrade.** Earlier releases read
the `enabled` flags of `fsx_lustre` (and `fsx_lustre_regions`), `valkey`,
`aurora_pgvector`, `cluster_observability.mlflow`, `queue_processor`,
`drift_detection`, `mcp_server`, `volcano_image_mirror`, `images.replication`
and the `helm` charts by truthiness, so a quoted `"false"`, like every
non-empty string, turned the feature on. Reading it as off now would delete a
running file system, cache, database cluster or MLflow volume, or uninstall a
chart, on the next deploy. So `"true"` (any case) still reads as on, with a
warning, and any other string fails with a message saying how the setting has
been running. Write `true` to keep the feature, or `false` to remove it, which
for the storage features deletes the resource and its data: back up first
([step 2](#2-stage-regional-data-where-it-survives)).

Errors (the synth fails):

| What fails | Fix |
|---|---|
| A block written as a scalar, such as `"cluster_observability": false`; earlier releases read it as an absent block and applied its defaults | Write the object: `{"enabled": false}` |
| A key a block does not define (a typo such as `cost_monitoring.reports.interval`) | Use a key from the allowed list in the message; `_comment*` keys stay allowed everywhere |
| `true` or `false` where an integer belongs (`manifest_processor.replicas`, the thresholds and limits) | Write the number |
| An `enabled` flag written as a string other than `"true"` (the flags listed above) | Write the JSON boolean `true` to keep the feature or `false` to remove it |
| `project_name` that is not 2-31 characters of lowercase letters and digits in runs joined by single hyphens, starting with a letter (`gco-` and `a--b` were accepted and then failed at deploy) | Pick a valid name; renaming means a new deployment |
| `global_accelerator.name` outside the CreateAccelerator rule (1-64 letters, digits, periods and hyphens, not starting or ending with a period or hyphen) | Fix the name, or leave it out for `<project_name>-accelerator` |
| `global_accelerator.health_check_path` other than `/api/v1/health`, `/healthz`, `/readyz` or `/metrics` (a query string is allowed); every other path needs authentication, so every probe failed | Use `/api/v1/health`, the default |
| `kubernetes_version` as a JSON number (`1.30` read as `1.3`) | Quote it: `"1.30"` |
| `eks_cluster.public_access_cidrs` as a string (it was split into characters) or with an entry that is not an IPv4 CIDR | Write a list: `["203.0.113.7/32"]` |
| A `fsx_lustre_regions`, `pcs_regions` or `hyperpod_regions` key that is not an AWS Region | Fix the Region name |
| An `fsx_lustre` value FSx rejects: deployment type, storage capacity (1200, 2400, then multiples of 2400, or 3600 for `SCRATCH_1`), Lustre version, `per_unit_storage_throughput` outside the type's values (`PERSISTENT_1` 50/100/200, `PERSISTENT_2` 125/250/500/1000), a non-`s3://` path, an `export_path` without an `import_path` in the same bucket | Use a value the message lists. `PERSISTENT_2` without a throughput now gets 250, its own default, instead of 200, which FSx rejects |
| `valkey` limits below their minimums (`max_data_storage_gb` 1, `max_ecpu_per_second` 1000, `snapshot_retention_limit` 0) or `aurora_pgvector` capacity outside 0-256 (`max_acu` from 1) in steps of 0.5, `max_acu` below `min_acu`, or `backup_retention_days` outside 1-35 | Use a value in range |
| A `cluster_observability` `persistence_size` (Grafana, Prometheus, Alertmanager or MLflow) that is not a positive Kubernetes quantity, such as `"10GB"` | Write a quantity: `"10Gi"`, `"500Mi"` |
| A `helm.slurm` partition larger than `resource_quota` after its defaults are merged in | Shrink the partition or raise `resource_quota` |
| `vector_store.embedding_model_id` that is not a Bedrock foundation-model id (`provider.model[:version]`) | Use the model id, for example `amazon.titan-embed-text-v2:0`; surrounding spaces are removed |
| `helm.argocd.gitops.repo_url` that does not start with `https://`, `ssh://` or `git@` (such as `http://host/repo.git`) | Use an `https://` or `ssh://` URL |
| A `gateway_health_check` value the load balancer rejects: interval 5-300 seconds, timeout 2-120 and below the interval, thresholds 2-10 | Use a value in range, or leave the block out for 15 / 5 / 2 / 2 |
| A `tags` value that is not a string | Quote it |

A `cdk.json` without `project_name` is now validated too (it used to skip
every check); the name defaults to `gco`.

Warnings (the synth continues; the key is ignored, so remove it):

| Key | Why |
|---|---|
| `alb_config` | It never configured the platform ALB; `gateway_health_check` does, with the 15-second interval, 5-second timeout and thresholds of 2 that have always been deployed |
| `manifest_processor.image` | The regional stack builds that image itself |
| `global_accelerator.health_check_grace_period`, `global_accelerator.health_check_timeout` | Global Accelerator endpoint groups have no such settings |
| `fsx_lustre.node_group` (also in `fsx_lustre_regions`) | FSx workloads run on the EKS Auto Mode node pools; `gco stacks fsx enable` removes it |
| `images.removal_policy`, `images.empty_on_delete`, `images.lifecycle` | No stack creates or deletes the `<project_name>/*` ECR repositories (the gco CLI creates them), so they survive a destroy whatever these say, and `gco images init` applies its own lifecycle policy. Delete a repository with `gco images delete-repo <name> --force -y`; change a policy with `gco images lifecycle set` |
| `api_gateway.regional_api_enabled` | The API resource policies no longer admit the account as a whole, so callers reach the global API and the regional bridges with their own `execute-api:Invoke` permission whatever it says (see [API calls need an IAM permission](#api-calls-need-an-iam-permission)) |
| `analytics_environment.studio.user_profile_name_prefix` (a value other than `null`) | It was never applied: each SageMaker Studio user profile is named after its Cognito username. Remove the `studio` block |
| An `enabled` flag written as `"true"` | Write the JSON boolean `true` |
| A top-level key in GCO's `snake_case` style that GCO does not read | Most likely a misspelt block, whose settings would not apply |
| A `*_regions` overlay for a Region that is not in `deployment_regions.regional` | Nothing reads it until the Region is added |

Command changes that go with it:

- `gco stacks destroy` and `destroy-all` no longer refuse to destroy the
  global stack, or ask to delete the image repositories, because of
  `images.removal_policy` / `images.empty_on_delete`: nothing ever deleted
  the repositories.
- `gco stacks fsx enable` writes the configuration its summary shows and
  removes the options you leave out, so an import path, export path or
  throughput from an earlier run no longer carries over.
- The committed `cdk.json` is stored exactly as the CLI writes it, so the
  first `gco stacks ... enable` changes only the keys it touches.

### Mission reads `mission_memory.top_k` and `retention_days`

Since v9.5.0.

Earlier releases validated `mission_memory.top_k` and `mission_memory.retention_days` but never read them: Mission searched for 3 similar past missions and gave every memory item a 365-day TTL, whatever `cdk.json` said.
The global stack now publishes both as SSM parameters, `/<project>/mission-memory-top-k` and `/<project>/mission-memory-retention-days`, next to the table and index names, and Mission reads them there.

- `top_k` is the count of every search that does not ask for one: the engine's retrieval into the sampling prompt, `gco mission memory search` without `--top-k`, and the `mission_memory_search` MCP tool without `top_k`.
  An explicit count still wins.
- `retention_days` is the DynamoDB TTL of the items Mission writes from then on, including those `gco mission memory backfill` writes.
  Items already in the table keep the expiry they were written with.

With the shipped values, 3 and 365, nothing changes.
Other values take effect once the global stack is deployed with this release (`gco stacks deploy <project>-global`, `gco stacks deploy-all` or `gco upgrade`).
Until then Mission finds neither parameter and uses 3 and 365.
Mission reads the parameters with the caller's credentials, as it reads the table and index names.
A caller whose IAM policy grants `ssm:GetParameter` on the table and index names alone is not allowed to read the new parameters, so Mission uses 3 and 365 for it and logs a warning that names each parameter; its searches and writes keep working.
Grant the two new names as well for the configured values to take effect.
The MCP server role's `/<project>/*` grant already covers them.

`top_k` must be from 1 to 100.
DynamoDB returns at most 100 results per vector search (a [`SearchVectors` quota](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ServiceQuotas.html#limits-vector-indexes) that cannot be raised) and rejects a search that asks for more, so a larger `top_k` would make every search that names no count fail, and Mission would report memory as unavailable.
Earlier releases accepted a larger value and ignored it; a `cdk.json` with `top_k` above 100 now fails validation (`gco stacks synth` and `deploy`, and `gco upgrade`'s configuration check, which stops the upgrade before any stack changes) with this message:

```text
mission_memory.top_k must be at most 100, got 200. DynamoDB's SearchVectors returns at most 100 results per request, a service quota that cannot be raised.
```

Set it to 100 or less.
A count a search asks for has the same range: for a count outside 1 to 100, `gco mission memory search --top-k` and `gco vector search --top-k` exit 2 with a usage error, and the `mission_memory_search` tool returns `invalid_argument`, before any AWS call.
Up to v9.4.0 a count above 100 was sent, and the rejection read as mission memory or the vector store being unavailable; a count below 1 exited 1, or returned `mission_memory_search_failed` from the tool.

### `mission_memory.dimensions` is retired

Since v9.5.0.

Mission embeds directives, and the queries it searches with, at 1024 dimensions, and a vector index cannot change width after it is created, so `mission_memory.dimensions` had one working value.
The global stack now creates the mission-memory index at 1024 whatever the key says, and a `cdk.json` that still has the key, as the one v9.4.0 shipped does, validates with this warning:

```text
mission_memory.dimensions is deprecated and ignored: Mission embeds directives and queries at 1024 dimensions, and the global stack creates the vector index at that width, whatever this says. Remove it from cdk.json. An index created at another width never fit Mission's vectors; docs/UPGRADING.md (mission_memory.dimensions is retired) says how to recreate it.
```

Remove the key from `cdk.json`.
At 1024, the shipped value, the deployed stacks do not change.
If your `cdk.json` set another width, the index was created at that width and Mission got no memory from it, and deploying this release leaves the index as it is: the custom resource that creates the index makes no call on an update.
To get memory working, recreate the table:

1. Set `mission_memory.enabled` to `false` and deploy the global stack (`gco stacks deploy <project>-global`).
   CloudFormation deletes the `<project>-mission-memory` table and every item in it.
2. Set `mission_memory.enabled` back to `true` and deploy the global stack again; the new index is 1024 wide.
3. Run `gco mission memory backfill` to write memory again from the Final_Reports under `~/.gco/missions`.

### `cluster_observability.grafana.admin_user` is retired

Since v9.5.0.

Nothing passed `cluster_observability.grafana.admin_user` to Grafana, and Grafana creates its admin account only on its first start, when its database on the persistent volume is empty, so the key never changed the real admin.
A `cdk.json` that still has the key, as the one v9.4.0 shipped does, validates with this warning:

```text
cluster_observability.grafana.admin_user is deprecated and ignored: it was never applied: nothing passes it to Grafana, which creates its admin account from the chart's Secret (user admin) the first time it starts on an empty database. Remove it from cdk.json; 'gco monitoring users list' shows the real Grafana users.
```

Remove the key from `cdk.json`; the deployed stacks do not change.
The admin account is `admin`, as the chart creates it, and `gco monitoring users list`, which reads the Grafana Secret, shows the real users.
`gco monitoring status` prints the block as `cdk.json` has it, so it shows the key until you remove it; the defaults it prints for a `cdk.json` without the block, and the block `gco monitoring enable` writes into one, no longer carry it.
They carry the `mlflow` sub-block now (`enabled: true`, `persistence_size: 10Gi`), which they lacked although the deployment installs MLflow by default.
The `--admin-user` option of `gco monitoring users list`, `add` and `remove` is unchanged.

### API calls need an IAM permission

Since v9.0.0.

Earlier releases put a statement in the global API's resource policy that
admitted every principal of the deployment account, and the regional bridges
had the same statement when `api_gateway.regional_api_enabled` was `true` (and
always outside the `aws` partition). For a caller in the same account, API
Gateway allows a request that either the caller's identity policy or the
resource policy allows, so any role or user in the account could call every
IAM-authorized route without an `execute-api:Invoke` permission of its own.

- **BREAKING: callers without `execute-api:Invoke` are refused (403).** After
  the redeploy, a caller in the account needs an identity-based policy that
  allows `execute-api:Invoke` on the route. Administrator credentials already
  have it. Before redeploying, grant it to every other role or user that calls
  the global API or a regional bridge (CI pipelines, notebooks outside the
  analytics stack, scripts); see
  [CLI.md → Regional API Mode](CLI.md#regional-api-mode) for a policy that
  covers the CLI and [docs/iam-policies](iam-policies/README.md) for narrower
  ones.
- **`api_gateway.regional_api_enabled` no longer has an effect.** Region-pinned
  calls reach the bridges with the permission above whatever its value. The
  key is deprecated: the synth warns about it and ignores it, and the shipped
  `cdk.json` no longer has it, so remove it from yours.
- **The analytics `/studio/*` pages keep working.** Their requests carry no IAM
  identity, so the resource policy still admits `GET /studio/*`; the Cognito
  authorizer decides who signs in.

### The APIs answer over IPv6 too

Since v9.2.0.

The global API and every regional API bridge are now dual-stack by default
(`api_gateway.ip_address_type`, see
[CUSTOMIZATION.md → API Gateway IP Address Type](CUSTOMIZATION.md#api-gateway-ip-address-type)).
The redeploy updates both APIs in place: their endpoint URLs stay the same,
and their host names start answering with IPv6 (AAAA) records next to the
IPv4 ones, so callers with IPv6 connectivity start connecting over IPv6.

- **Callers limited to IPv4 source ranges are refused (403) over IPv6.** If an
  identity-based policy or a service control policy limits `execute-api:Invoke`
  with IPv4-only `aws:SourceIp` ranges, add the caller's IPv6 ranges before
  redeploying, or set `"ip_address_type": "ipv4"` in the `api_gateway` block of
  your `cdk.json` to keep the APIs IPv4-only.
- **IPv6 clients get a separate WAF budget per address.** The per-IP rate rule
  counts each IPv6 address on its own.
- **Older CLIs on networks that drop IPv6 can stall.** This release's CLI and
  MCP server alternate between IPv6 and IPv4 addresses, so such a network costs
  them about two seconds per new connection. Upgrade every machine that runs
  `gco` against the deployment.

### A persistent bucket in each Region

Since v9.2.0.

This release adds an optional stack per workload Region,
`<project>-<region>-persistent`, holding an S3 bucket that `gco upgrade` and
`gco stacks destroy-all --keep-control-plane` leave standing
([REGIONAL_PERSISTENT_BUCKET.md](REGIONAL_PERSISTENT_BUCKET.md)). The shipped
`cdk.json` turns it on; a `cdk.json` without the `regional_persistent_bucket`
block, such as yours from an earlier release, leaves it off.

- **Upgrading into this release with `gco upgrade`:** keep the block out of
  `cdk.json` until the upgrade has finished. The previous release's `gco` runs
  that upgrade's stack cycle and cannot deploy the new stack type, so stage
  data in the cluster-shared bucket as before.
- **Turning it on afterwards:** add
  `"regional_persistent_bucket": {"enabled": true, "expiration_days": null}` to
  `cdk.json` and run `gco stacks deploy-all -y`. The persistent stacks deploy
  with the global stacks, and the regional stacks update in place to grant the
  job-pod role access and create the `gco-regional-persistent-bucket`
  ConfigMap. Later upgrades can stage data there.
- **A full `gco stacks destroy-all` deletes the persistent buckets and their
  objects**, like every other GCO bucket.

### Workload pods reach fewer AWS resources

Since v9.0.0.

Every job and model pod runs as `gco-service-account` in `gco-jobs` or
`gco-inference`, which assumes the regional stack's `ServiceAccountRole`.
Earlier releases ran the inference monitor as that role too, so the role held
read and write on the inference endpoints table and the Parameter Store read
of `/<project>/regional-shared-bucket/name` that only the monitor uses. It
also read every bucket whose name starts with the project name and could
decrypt through S3 with any key in the account.

- **The inference monitor runs as its own role.** The redeploy creates
  `InferenceMonitorRole`, trusted only by
  `gco-system/gco-inference-monitor-sa`, and the monitor pods restart onto it
  during the same deploy. Nothing to do.
- **BREAKING: job and model pods lose the inference endpoints table and the
  bucket-name parameter.** A pod that read or wrote the table, or read
  `/<project>/regional-shared-bucket/name`, gets `AccessDenied`. Change
  endpoints through `gco inference`, and read the bucket name from the
  `gco-regional-shared-bucket` ConfigMap
  ([REGIONAL_SHARED_BUCKET.md → ConfigMap schema](REGIONAL_SHARED_BUCKET.md#configmap-schema)).
- **BREAKING: pods read three buckets.** The role keeps read and write on the
  cluster-shared and regional-shared buckets and read on the model bucket,
  each named exactly; the `<project>-*` statement and its account-wide key
  grant are gone. GCO's access-log, cost-report and analytics Studio buckets,
  and any bucket of your own named `<project>-...`, are out of the pods' reach
  ([REGIONAL_SHARED_BUCKET.md → The job-pod role's other buckets](REGIONAL_SHARED_BUCKET.md#the-job-pod-roles-other-buckets)).
  A model endpoint whose `--model-source` points at another bucket fails in
  its `model-sync` init container with `AccessDenied` the next time one of its
  pods starts. Upload the weights with `gco models upload` and deploy the
  endpoint again with `--model-source $(gco models uri <name>)`, or attach a
  policy to `ServiceAccountRole` in each `<project>-<region>` stack that
  allows `s3:GetObject` and `s3:ListBucket` on the other bucket and, when that
  bucket uses SSE-KMS, `kms:Decrypt` on its key. Do the same for jobs that
  read such a bucket.

### In-VPC hosts need the cluster security group

Since v9.0.0.

Earlier releases let the EKS cluster security group admit HTTPS (443) from the
whole VPC CIDR, a rule meant for the GA registration Lambda. Through it, any
host in the regional VPC could reach the cluster's private Kubernetes API
endpoint.

- **BREAKING: a host of your own in the VPC needs a rule of its own.** The
  redeploy replaces the CIDR rule with one from the Lambda's own security
  group. GCO's own clients are covered: Auto Mode nodes and the
  `--via-ssm auto` bastion carry the cluster security group, the
  kubectl-applier, Helm installer and GA registration Lambdas have 443 rules
  from their security groups, and HyperPod nodes have a rule from theirs. An
  instance you name with `--via-ssm <instance-id>`, a bastion or Cloud9
  instance, a Client VPN endpoint or a VPC-attached CI runner that reached
  the endpoint only through the CIDR rule now times out. Before redeploying,
  attach the cluster security group (the regional stack's
  `ClusterSecurityGroupId` output) to it, or admit its own security group on
  443:

  ```bash
  aws ec2 authorize-security-group-ingress --region <region> \
    --group-id <ClusterSecurityGroupId> \
    --protocol tcp --port 443 --source-group <your-security-group-id>
  ```

  `gco upgrade` creates a new cluster and with it a new cluster security
  group, so after an upgrade do this with the new `ClusterSecurityGroupId`.
  [ARCHITECTURE.md → Network Security](ARCHITECTURE.md#network-security)
  lists every client GCO runs and the rule that admits it.

### MCP server role and its access entry

Since v9.0.0.

Each regional stack creates `McpServerRole`, exported as `McpServerRoleArn`,
for the MCP server's `GCO_MCP_ROLE_ARN` setting. In earlier releases the role
applied only to the server's own AWS calls: the `gco` and `kubectl` processes
behind most tools ran with the credentials of whoever started the server, and
the role had no EKS access entry.

- **BREAKING (servers with `GCO_MCP_ROLE_ARN` set): the tools' `gco` and
  `kubectl` processes run as the role.** The role now grants what the tools
  registered without a `GCO_ENABLE_*` flag call: `execute-api:Invoke` on the
  GCO APIs, CloudFormation, SSM, EKS, ECR, Logs and DynamoDB reads scoped to
  the project (the inference endpoint reads included), job submission to the
  regional queues, and read-only Kubernetes access to its own Region's
  cluster through an access entry. It grants nothing broader, so twenty-nine
  default tools (among them the thirteen inference tools that create or
  change an endpoint's record, such as `deploy_inference`, `scale_inference`
  and `canary_deploy`), and every gated tool that deploys, destroys, builds,
  pushes, uploads, deletes or buys capacity, fail under it with
  `AccessDenied` or `Forbidden`;
  [gco_mcp/README.md → IAM role](../gco_mcp/README.md#iam-role-gco_mcp_role_arn)
  lists them. Unset `GCO_MCP_ROLE_ARN` for those tools, or extend the role.
- **BREAKING: delete an access entry you created for the role.** The stack
  now creates the role's access entry itself (`McpServerAccessEntry`). If you
  created one for `McpServerRole` by hand, the in-place redeploy fails on it
  with `ResourceInUseException` and rolls back. Before running
  `gco stacks deploy-all`, look for one in each workload Region and delete
  it:

  ```bash
  aws eks describe-access-entry --region <region> \
    --cluster-name <project>-<region> --principal-arn <McpServerRoleArn>
  aws eks delete-access-entry --region <region> \
    --cluster-name <project>-<region> --principal-arn <McpServerRoleArn>
  ```

  `describe-access-entry` answers `ResourceNotFoundException` when there is
  none. `gco upgrade` needs no such step: it recreates each cluster, and with
  it the role, which gets a new ARN, so set `GCO_MCP_ROLE_ARN` to the new
  `McpServerRoleArn` afterwards.

### Workload alarms move to their Regions

Since v9.0.0.

Earlier releases created every workload Region's SQS, EKS node and
manifest-processor alarms in the monitoring stack. CloudWatch evaluates an
alarm only against metrics in its own Region, so in any Region other than the
monitoring Region those alarms never left `OK`.

- **The alarms are recreated in each regional stack.** A redeploy adds them,
  with the same metrics and thresholds, to every `<project>-<region>` stack and
  then deletes the old copies from `<project>-monitoring`. Their names change
  (CloudFormation generates them from the new stack), so update anything that
  looks an alarm up by name.
- **Each Region gets its own alert topic.** The new alarms notify an SNS topic
  in the same Region, exported as the regional stack's `RegionalAlertTopicArn`
  output. **Subscribe your on-call channel to it in every Region**; the
  monitoring stack's `AlertTopicArn` keeps the API Gateway, Lambda and
  DynamoDB alarms whose metrics are in its Region.
- **A global or API Gateway stack outside the monitoring Region gets its own
  alarms.** The jobs table's alarms read metrics of `deployment_regions.global`
  and the API Gateway and Lambda alarms metrics of
  `deployment_regions.api_gateway`. When either Region is not the monitoring
  Region, a redeploy creates that group of alarms, with new names, in
  `<project>-global` or `<project>-api-gateway`, with an alert topic exported as
  `GlobalAlertTopicArn` or `ApiGatewayAlertTopicArn`, and deletes the copies
  from `<project>-monitoring`, which never saw data (and a global Region other
  than the monitoring Region used to fail `cdk synth`). **Subscribe your
  on-call channel to the new topic.** With the default `deployment_regions`,
  where the three are one Region, these alarms stay where they are.

### ECR replication rules of your own are kept

Since v9.0.0.

The global stack's `AWS::ECR::ReplicationConfiguration` is the registry's whole
replication configuration in the global Region. Earlier releases did not retain
it, so changing GCO's rule rewrote every rule in the registry and deleting the
stack, or turning `images.replication` off, deleted all of them.

- **The configuration is retained from this release on.** The first redeploy
  only marks it retained (`DeletionPolicy` and `UpdateReplacePolicy`); it does
  not touch the registry.
- **BREAKING: `gco stacks deploy` and `destroy` can refuse.** When the registry
  has replication rules this deployment did not create, a deploy that would
  create GCO's configuration, change GCO's rule, or remove a configuration an
  earlier release deployed is refused with instructions, and so is destroying
  a global stack an earlier release deployed. Redeploy with this release first;
  to keep rules of your own, set `images.replication.enabled` to `false` and
  manage the registry's replication yourself. A plain `cdk deploy` skips the
  check.
- **Destroy removes only GCO's rule.** After the global stack is deleted, the
  CLI removes this project's `<project>/` rule and keeps every other rule.

### Default-deny ingress in `gco-inference`

Since v9.0.0.

Earlier releases isolated only the pods the inference monitor labels
(`gco.io/type: inference`) and the shared Mooncake master. Any other pod in
`gco-inference`, such as a Deployment of your own whose pods lack that label,
accepted connections from every namespace on every port.

- **BREAKING: unlabelled pods in `gco-inference` accept no connections.** The
  base pass adds `gco-inference/default-deny-ingress`. Managed endpoints and the
  inference example manifests are unaffected: their pods carry
  `gco.io/type: inference`. Before redeploying, give such a workload's pod
  template that label (its pods then get the model pods' rules: the inference
  proxy on 8443 and the other model pods), or add a NetworkPolicy that admits
  its clients. The kubelet's probes and `kubectl port-forward` keep working.

### Valkey and Aurora ConfigMaps only in `gco-jobs`

Since v9.0.0.

Earlier releases published the `gco-valkey` and `gco-aurora-pgvector`
ConfigMaps in `gco-system`, `gco-jobs` and `gco-inference`, but only
`gco-jobs` has an egress rule that reaches the cache and the database.

- **BREAKING: the `gco-system` and `gco-inference` copies are deleted.** The
  base pass sweeps them. A pod there that references either ConfigMap without
  `optional: true` no longer starts. Run such a workload in `gco-jobs`, or give
  it a NetworkPolicy that admits egress to the endpoint's port and a
  ConfigMap of your own.

### Valkey 9 for the optional cache

Since v9.3.0.

With `valkey.enabled`, the regional stacks now create their ElastiCache
Serverless caches with Valkey 9 instead of Valkey 8.

- **A running cache is upgraded in place on the next deploy.** ElastiCache
  Serverless upgrades the major version without downtime, and the endpoint,
  the `gco-valkey` ConfigMap and the cached data stay. A cache cannot go back
  to Valkey 8 afterwards.
- **Check your own clients first.** AWS lists the behavior that changes from
  Valkey 8 in
  [Major version behavior and compatibility differences for Valkey](https://docs.aws.amazon.com/AmazonElastiCache/latest/dg/VersionManagementConsiderations-valkey.html):
  unauthenticated clients get an authentication error before an unknown-command
  error, a few error messages are worded differently, and in 9.1
  `CLUSTER SHARDS` and `CLUSTER SLOTS` answer with an availability-zone field
  that strict parsers, such as older go-redis releases, may reject.

### Narrower platform service-account RBAC

Since v9.0.0.

The health monitor's and the manifest processor's Kubernetes roles now grant
exactly the calls those services make.

- **The health monitor** lists nodes, pods and node metrics and lists and
  watches Jobs; it lost get and watch on pods and nodes and every grant on
  services, events, deployments and pod metrics.
- **The manifest processor** lost its read grants on every Kueue, KubeRay and
  Volcano object (nothing in GCO read them), the unused second verb on
  namespaces, nodes, events, NodeClaims and pod metrics, and every grant on
  PersistentVolumeClaims in `gco-jobs`.
- **The inference monitor** lost its grant on HTTPRoutes in `gco-inference`;
  no release created per-endpoint HTTPRoutes.
- **BREAKING: a kind you added to `job_validation_policy.allowed_kinds` needs
  its own grant.** `gco-manifest-processor-sa` can create only the default
  kinds; for PersistentVolumeClaim (or NetworkPolicy, as before), bind it to a
  Role of your own in each allowed namespace, or the create is refused with
  403. Tooling that borrowed either service account's token for other reads
  needs a role of its own too.

### Endpoint and project labels on the monitor's objects

Since v9.0.0.

The tenant write fence
([Tenant write fence and MLflow over HTTPS](#tenant-write-fence-and-mlflow-over-https))
kept the inference monitor's `gco.io/type` label and provenance annotations
to the monitor. The monitor now also labels every object it creates with
`gco.io/endpoint: <name>` and leaves alone an object labelled for another
endpoint, and the fence covers that label and the `project` label, which the
monitor checks before it deletes a stale object
([ARCHITECTURE.md → Tenant write fence](ARCHITECTURE.md#tenant-write-fence)).

- **BREAKING (Argo CD, Crossplane and kro tenant tools): only the inference
  monitor sets, changes or removes `gco.io/endpoint` or `project` on the
  objects it manages in `gco-inference`**: those labelled
  `gco.io/type: inference`, the shared `mooncake-master`, and the ConfigMaps
  its pods mount by name. Every other identity, cluster administrators and
  the kubectl applier included, is refused. Remove both labels from the
  manifests your tools apply to those objects. Objects of your own are not
  affected.

### Training job admission

Since v9.0.0.

- **BREAKING: TrainJob runtime patches without containers are validated.**
  A Kubeflow TrainJob runtime patch may set pod-level fields alone, and the
  REST and SQS paths now check such a patch as a pod spec. With
  `job_validation_policy.manifest_security_policy.block_host_path` on (as
  shipped), a patch that adds a hostPath volume is refused even when another
  patch's container mounts it; with `block_run_as_root` on, a patch that sets
  the pod's `securityContext.runAsUser: 0` is refused. Earlier releases
  admitted both. Move the volume to a supported volume type, or set a
  non-root user.
- **BREAKING: a TrainJob whose runtime patches select HyperPod nodes needs
  the HyperPod toleration.** The job API now merges a TrainJob's runtime
  patches per pod template, as Kubeflow Trainer does, and a TrainJob whose
  every patched pod template selects `gco.aws/capacity-provider: hyperpod`
  is held to the HyperPod rule: it must tolerate `gco.aws/hyperpod`, in the
  same patch or another one (the next item says which list counts), or carry
  the `kueue.x-k8s.io/queue-name: gco-hyperpod` label. Earlier releases judged
  each patch on its own, so they asked such a TrainJob for an
  `nvidia.com/gpu` toleration when it requested GPUs, although HyperPod
  nodes have no such taint, and admitted one without the HyperPod
  toleration, whose pods then stayed Pending. Add the toleration to a
  runtime patch
  ([HYPERPOD.md → How work reaches HyperPod nodes](HYPERPOD.md#how-work-reaches-hyperpod-nodes)).
  `gco jobs submit-sqs --auto-region` now also ranks only the Regions with
  HyperPod for such a TrainJob.
- **BREAKING: a TrainJob is judged on the tolerations Trainer applies.**
  Trainer applies `spec.runtimePatches` in order, and a patch that sets
  `tolerations` for a replicated job replaces the list an earlier patch set
  for it; an empty list sets nothing. The REST and SQS paths and
  `gco jobs check-policy` now match the GPU and HyperPod taints against the
  list each replicated job ends up with, so a toleration in a list that a
  later patch replaces, or anywhere outside the runtime patches, no longer
  counts. Earlier releases matched the tolerations of every patch together
  and admitted such a TrainJob, whose pods then stayed Pending. Put every
  toleration a replicated job needs in the last patch that sets tolerations
  for it.
- **BREAKING: the `torch-distributed` runtime schedules on amd64 nodes only.**
  Its image is published for amd64 only, so the shipped ClusterTrainingRuntime
  now selects `kubernetes.io/arch: amd64`. A TrainJob that runs an image of
  its own with an arm64 build on Graviton nodes must set the node selector in
  a runtime patch.
- **BREAKING: queued manifests are held to
  `manifest_processor.yaml_max_depth`.** The SQS path (`gco jobs submit-sqs`)
  refuses a manifest nested deeper than the limit (default 50), as the REST
  path already did.

### One admission for the REST and SQS paths

Since v9.4.0.

- **The SQS queue consumer judges manifests with the REST service's
  admission code.** It ran its own copy of every check, and a copy that
  drifts on that path admits a manifest the REST path refuses. Both now run
  `gco.job_admission.admit_manifest`: the same checks in the same order, with
  the same policy read from the same environment variables, so a manifest
  sent straight to a Region's job queue is held to exactly what
  `POST /api/v1/manifests` enforces.
- **BREAKING (scripts that match the queue consumer's errors): its refusals
  use the REST wording.** The error it records for a refused manifest reads
  as the REST response does, for example
  `Namespace 'team-a' not allowed. Allowed namespaces: ['gco-jobs']` instead of
  `namespace 'team-a' not in allowed list [...]`, and a security refusal is
  prefixed `Security context validation failed:`.
- **Both paths refuse a workload without a pod spec.** A Job, CronJob,
  Deployment, StatefulSet, DaemonSet, ReplicaSet or Pod whose pod spec cannot
  be found is refused with `<kind> manifest must contain a valid pod spec`,
  because no check could read its pods. The REST path admitted it and left
  the API server to refuse the apply. Its namespace refusal also lists the
  allowed namespaces sorted.

### The inference monitor's leader Lease

Since v9.4.0.

- **The manifests create the Lease, and the monitor's RBAC shrinks.** The
  `inference-monitor-leader` Lease in `gco-inference` is created by
  `02-rbac.yaml` (45 seconds, the 15-second reconcile interval times three),
  and `gco-inference-monitor-role` grants only `get` and `update` on it. It
  granted `create, get, list, watch, patch, update, delete` on every Lease in
  the namespace, because the monitor created its Lease when it found none. On
  an in-place update the applier adds labels to the existing Lease and keeps
  its holder; the label patch can make one in-flight renewal conflict, which
  ends one reconcile pass early, and the next pass renews.
- **A replica whose clock runs ahead no longer takes the Lease.** A standby
  takes the Lease only after seeing it unchanged for the lease duration on its
  own monotonic clock, as the health monitor's elections and client-go do, and
  the leader stops mutating one lease duration after its last successful
  renewal. The holder's `renewTime` was compared with the standby's wall
  clock, so clock skew could put two replicas in charge until the first
  noticed.
- If the Lease is deleted, no replica reconciles, and each logs that the
  manifests create it, until a redeploy restores it.

### Lambda dependencies follow the lock file

Since v9.4.0.

The kubectl-applier Lambda package and the helm installer and TLS certificate
manager images now install their dependencies constrained by
`requirements-lock.txt`, as the service images do, so their indirect
dependencies are the locked versions instead of the newest ones PyPI served
when they were built. The first deploy after upgrading rebuilds all three and
updates those functions; after that, a change to `requirements-lock.txt`
rebuilds them. The TLS certificate manager image now builds from the
repository root (its asset keeps only its own files and the lock). No
configuration changes.

### The streaming Lambda runs on Node.js 26

Since v9.6.0.

The inference response-streaming Lambda (`inference-streaming-proxy`, behind the global and regional `/inference/*` routes) moves from the `nodejs24.x` Lambda runtime to `nodejs26.x`, and its bundled AWS SDK clients move to 3.1181.0.
The first deploy after upgrading updates the function in the global API stack and the one in each regional API stack in place.
Requests already streaming finish on the old version, and later ones run on Node.js 26.
Its handler code and the rest of its configuration do not change.

Building and deploying from a checkout now expects Node.js 26 (`.nvmrc` and both `package.json` `engines`) with npm 12.2.3 (`packageManager`).
The CDK app packages the streaming Lambda only with that exact npm (see [If it stops halfway](#if-it-stops-halfway)), and npm warns `EBADENGINE` under another Node.js major.
Node.js 26 ships an older npm, so after installing it run `npm install --global npm@12.2.3`, or rebuild the CLI container (`./scripts/install-cli-container.sh`), which ships both.

### The per-container GPU cap is an admission policy

Since v9.4.0.

The gco-jobs `LimitRange` capped each container's GPUs and wrote
`nvidia.com/gpu: 0` into every container that asked for none. EKS runs the
ExtendedResourceToleration admission plugin, which gives a pod that names an
extended resource, at any quantity, a toleration of that resource's taint, so
CPU-only Jobs in `gco-jobs` tolerated the GPU node taint, ran on GPU nodes,
and EKS Auto Mode launched GPU instances for them. An in-place redeploy
changes this:

- **CPU-only pods in `gco-jobs` no longer tolerate the GPU taint.** The
  `LimitRange` now names CPU and memory only, so a pod created after the
  redeploy carries no GPU entry it did not ask for, and a CPU-only one
  schedules on CPU nodes. Pods already running keep their nodes until they
  finish.
- **The cap is the `gco-jobs-container-gpu-limit` ValidatingAdmissionPolicy.**
  Each container and init container of a pod created in `gco-jobs` may ask
  for at most `resource_quota.container_max_gpu` GPUs (default 8) in its
  limits and its requests, and a pod over the cap is refused with a message
  naming the container, its count and the cap. The base pass creates the
  policy and its binding, and the manifest processor's
  `gco-manifest-processor-cluster-read` ClusterRole gains `get` on that one
  policy.
- **BREAKING (tooling that read the GPU cap from the `LimitRange`): read
  `admission_policies`.** `GET /api/v1/policy` (and `gco jobs policy`) no
  longer reports `nvidia.com/gpu` in `cluster_enforcement.gco-jobs.limit_ranges`.
  The cap is
  `cluster_enforcement.gco-jobs.admission_policies["gco-jobs-container-gpu-limit"].container_max["nvidia.com/gpu"]`,
  a string such as `"8"` that the policy carries in its
  `gco.io/container-max-gpu` annotation
  ([API.md → Reading the deployed validation policy](API.md#reading-the-deployed-validation-policy)).
  Other namespaces report an empty `admission_policies`, and a Region that
  has not been redeployed yet still reports its `LimitRange` GPU maximum.
- **BREAKING (only if you set it): `resource_quota.container_max_gpu` must be
  a whole number from 0 to 999 in plain digits.** The policy's CEL compares
  each container's GPU count with it as an integer, so synth refuses values
  such as `1k` or `8.0`.

### Stopped inference endpoints stay stopped

Since v9.0.0.

- **BREAKING: changing a stopped endpoint no longer starts it.**
  `gco inference update-image`, `set-topology`, `configure-store`, `canary`,
  `promote` and `rollback` moved a stopped endpoint back to `deploying`, and
  the monitors scaled it up again. They now store the change and the endpoint
  stays stopped; run `gco inference start <name>` to bring it up on the new
  spec. Scripts that relied on the restart need that extra command.
- **BREAKING (only if you set it): `K8S_API_TIMEOUT` must be a positive whole
  number of seconds.** No manifest sets it; the default is 30. If you added it
  to the inference monitor's or the manifest processor's environment, `0`
  (which the Kubernetes client reads as no timeout) or a negative value now
  stops the service at start-up with
  `K8S_API_TIMEOUT must be a positive number of seconds`. Remove it or set a
  positive whole number.

### Health readings and the `active_jobs` metric

Since v9.0.0.

- **BREAKING (dashboards and alarms): `active_jobs` counts Jobs.** The
  `active_jobs` field of `GET /api/v1/metrics` and the health monitor's
  CloudWatch metric `ActiveJobs` (namespace `GCO/HealthMonitor`) now count the
  Jobs in the job namespaces that have a pending or running pod. They counted
  every running pod outside `kube-system`, `kube-public` and
  `kube-node-lease`, platform and model pods included, so the values drop.
  Re-baseline dashboards and alarms built on them.
- **A failed cluster read is no longer healthy.** When the metrics-server,
  node or pod read fails, the health monitor keeps its last complete reading
  for up to 60 seconds, then reports the cluster unhealthy and names the read
  that failed; earlier releases reported a healthy, idle cluster.
  `GET /api/v1/health` answers 503 while it is unhealthy. Utilization above
  100% is reported as it is instead of failing the reading.
- **BREAKING (API contract): `GET /api/v1/metrics` answers 503 until the
  health monitor has started.** It answered 500 with the 503's text, and other
  failures now answer 500 with `Failed to get metrics` and no exception text.
  Messages from `GET /api/v1/health` name the read that failed instead of
  carrying the exception text. Clients that matched on either text need the
  new one.
- **BREAKING (API contract and dashboards): an unhealthy status with no
  cluster reading reports no utilization.** Once that 60-second window ran
  out, `GET /api/v1/metrics` answered `0` for `cpu_percent`, `memory_percent`,
  `gpu_percent` and `active_jobs`, and the monitor published the zeros to
  `ClusterCpuUtilization`, `ClusterMemoryUtilization`,
  `ClusterGpuUtilization` and `ActiveJobs`, so the cluster charted as idle
  and `gco capacity` ranked the Region as the emptiest. The response now
  carries `null` for every `resource_utilization` value and for
  `active_jobs`, `threshold_violations` is empty, and `message` names the
  failed read. Nothing is published to those four metrics until a read
  succeeds (`ClusterHealthy` still reports 0), so `gco capacity` reads the
  Region's running jobs, and its GPU allocation where Container Insights has
  no GPU series, as unavailable and ranks it after the Regions it can read.
  Clients that sum or average the fields need to skip nulls, and alarms on
  those metrics should treat missing data as breaching or as missing, not as
  zero.
- **New metrics: `ClusterGpuAllocatable` and `ClusterGpuRequested`.** The
  health monitor publishes the GPU counts behind `ClusterGpuUtilization`
  (unit `Count`, same namespace and dimensions), which is `0` both without
  GPU nodes and with idle GPUs. `gco capacity status`, `gco capacity
  recommend-region`, `gco status`, the capacity advisor and the dashboard
  read them: a Region without GPU nodes shows `none` instead of `0%`, and
  its recommendation reason says `no GPU nodes running (Auto Mode launches
  them on demand)` instead of `100% GPU available`. Placement scoring is
  unchanged. `RegionCapacity.total_gpus` and `available_gpus`, always `0`
  before, carry the counts, or `None` until the redeployed monitor has
  published them; the `capacity` section of the `gco status` document and
  the recommendation's `all_regions` entries carry them too.

### Job status filter and request paths

Since v9.0.0.

- **BREAKING (scripts that filter on `succeeded`): `succeeded` matches
  finished jobs.** The job responses call a finished Job `succeeded`, but the
  `status` filter of `GET /api/v1/jobs` and `GET /api/v1/global/jobs`, and of
  the bulk deletes `DELETE /api/v1/jobs` and `DELETE /api/v1/global/jobs`,
  compared it with the manifest processor's name, `completed`, so `succeeded`
  matched nothing. The API now reads `succeeded` as `completed`, and
  `gco jobs list --status succeeded` and `gco jobs bulk-delete --status
  succeeded` send `completed`. A scheduled bulk delete filtered on
  `succeeded` that deleted nothing now deletes the finished jobs it matches:
  run it once with `"dry_run": true` (or `gco jobs bulk-delete` without
  `--execute`) to see what it would delete.
- **Request paths with a dot segment answer 400.** Both API Gateway proxies,
  behind the global API and the regional bridges, refuse a path with a `.` or
  `..` segment, literal or percent-encoded (`%2E%2E`), before forwarding it:
  the HTTP client they forward with removes such segments, so the request
  would reach a route other than the one API Gateway authorized. No GCO route
  has one, and the CLI already refused such names; a client that builds
  paths from unchecked names gets 400 for them.

### Access-logs buckets use SSE-S3

Since v9.0.0.

Earlier releases encrypted the server access logs of the cluster-shared,
regional-shared and cost report buckets with each bucket's KMS key. S3 server
access logging requires the destination bucket to use SSE-S3; with SSE-KMS,
log objects might be delivered encrypted with a key the account cannot use.

- **The three access-logs buckets switch to SSE-S3 in place.** The redeploy
  changes only their default encryption and drops the key-policy statement
  for `logging.s3.amazonaws.com`; no bucket is replaced and no object is
  touched. Log objects delivered earlier keep their KMS encryption and stay
  readable to principals with `kms:Decrypt` on the key, which is unchanged.
- **BREAKING (only for reports you added): the cluster-shared and cost
  report keys no longer name the `s3.amazonaws.com` service principal, and
  the cluster-shared key no longer names CloudWatch Logs.** Nothing GCO
  deploys used those statements: S3 encrypts objects with the permissions of
  whoever reads or writes them, and no log group uses either key. If you
  configured S3 Inventory reports or storage class analysis exports that S3
  writes into the cluster-shared or cost report bucket, add a key-policy
  statement for `s3.amazonaws.com` (`kms:GenerateDataKey`) to that key
  before redeploying, or point them at another bucket.

### Analytics roles act on their own domain

Since v9.0.0.

With `analytics_environment.enabled`, the analytics stack's roles were scoped
to what they use.

- **BREAKING (narrow): the SageMaker execution role's Studio actions name
  this stack's domain.** Creating, updating or deleting spaces and apps,
  tagging, and describing profiles through the role's own statement now
  covers `<project>-studio-<region>` only, not every domain in the Region; a
  notebook that managed another domain's spaces or apps with the execution
  role needs a role of its own for that. `AmazonSageMakerFullAccess` stays
  attached, unchanged.
- **The role reads exactly the three cluster-shared parameters**
  (`/<project>/cluster-shared-bucket/{name,arn,region}`) and uses the
  cluster-shared key only through S3 for that bucket
  (`kms:EncryptionContext:aws:s3:arn`), as the regional job role does.
- **BREAKING (narrow): notebooks can no longer send to the job dead-letter
  queues.** The role's `sqs:SendMessage` names each workload Region's job
  queue (`<project>-jobs-<region>`); its `<project>-jobs-*` pattern also
  matched the dead-letter queues (`<project>-jobs-dlq-<region>`). Submit jobs
  to the job queues; a notebook that wrote to a dead-letter queue needs a
  role of its own for that.
- **The stack-deletion cleanup Lambda** holds exactly the API calls it makes,
  scoped to the domain, `Studio_EFS`, the Region's access points and file
  systems, and security groups in the analytics VPC.

### Studio login takes an access token

Since v9.3.0.

With `analytics_environment.enabled`, `GET /studio/login` on
`<project>-api-gateway` requires the Cognito scope
`aws.cognito.signin.user.admin`. A Cognito authorizer reads the token as an
access token when the method requires a scope, and an ID token carries no
scope, so the route accepts only access tokens. API Gateway recommends
requiring scopes because nothing else tells the two token types apart.
`gco analytics studio login` sends the access token from this release on.

- **BREAKING (narrow): an older CLI cannot sign in to an upgraded API.** It
  sends the ID token and gets `HTTP 401`. Upgrade the CLI with the stacks;
  `gco upgrade` does both.
- **This release's CLI cannot sign in to an API that was not redeployed.**
  An API deployed by an earlier release accepts only an ID token, so it
  refuses the access token with `HTTP 401`, and the CLI says to run
  `gco stacks deploy <project>-api-gateway`.
- **Your own clients** that call `/studio/login` must send the
  `AccessToken` from `AdminInitiateAuth` or `InitiateAuth` instead of the
  `IdToken`. The Lambda reads the username from the access token's
  `username` claim (an ID token names it `cognito:username`) and the
  `sub` claim, which both tokens carry.
- **The route documents its `403`.** `UserProfileOwnedByAnotherUser` (a
  profile of that name belongs to another Cognito user) is now one of the
  method's declared responses, so it is in
  `docs/openapi/api-gateway-global.json`.

### Studio users: first sign-in and removal

Since v9.3.0.

- **A new user can sign in with the temporary password.**
  `gco analytics users add` now generates the temporary password, prints
  it once and, with `--email`, has Cognito email it in its invitation (the
  invitation used to go by SMS, which these users have no number for, and
  Cognito never returns a password it generates, so nobody received one).
  `gco analytics studio login` answers the `NEW_PASSWORD_REQUIRED`
  challenge with `--new-password` (or `$GCO_STUDIO_NEW_PASSWORD`, or a
  prompt on a terminal), which needs
  `cognito-idp:AdminRespondToAuthChallenge`; it used to fail with "no
  AccessToken returned". With `--password` or `--generate-password`,
  `users add` sends no invitation.
- **`users add` JSON for a temporary password changed.** It now has
  `password_state: "temporary"`, `password_generated: true`,
  `password_source: "generated"`, `password_permanent: false`, the
  `password` and `invitation_emailed`; the `not_returned` / `unavailable`
  values are gone.
- **BREAKING (narrow): `gco analytics users remove` also deletes the
  Studio profile.** It deletes the user's SageMaker Studio profile, the
  spaces it owns and their apps, then the Cognito user, and needs the
  SageMaker permissions listed in
  [CLI.md](CLI.md#gco-analytics-users-remove). A profile tagged for another
  Cognito user is left in place. When the profile cannot be deleted the
  command exits `1` and keeps the Cognito user; pass
  `--keep-studio-profile` for the old behavior. The `<project>-analytics`
  stack publishes the domain id as `StudioDomainId` (an older stack is
  found by its domain name) and the EMR Serverless application id as
  `EmrServerlessApplicationId`.
- **`gco jobs logs` reads a finished job from Studio too.** The Studio
  execution role may run the CloudWatch Logs Insights query the command
  falls back to once a job's pods are gone (`logs:StartQuery` on each
  workload Region's Container Insights application log group, and
  `logs:GetQueryResults`).
- **No more per-user EFS access points.** The presigned-URL Lambda no
  longer creates an access point at `/home/<username>` at every login, and
  its role loses `elasticfilesystem:DescribeAccessPoints`,
  `CreateAccessPoint` and `TagResource`. Nothing mounted through them (a
  profile's `EFSFileSystemConfig` takes no access point), so Studio behaves
  the same. The ones already created stay until the stack is destroyed,
  whose cleanup deletes them, or until you delete them with
  `aws efs delete-access-point`.

### Studio spaces can attach Studio_EFS

Since v9.3.0.

In earlier releases the analytics environment's `Studio_EFS` could not be
used, and new users could not sign in:

- A user's first `gco analytics studio login` created a Studio profile that
  went to `Failed` ("You don't have permission to describe the mount
  targets for the following file system"): `CreateUserProfile` checks the
  profile's custom file system with the caller's identity, and the
  presigned-URL Lambda lacked `elasticfilesystem:DescribeMountTargets`. The
  Lambda replaced the profile at every poll, and the command gave up with
  `User profile did not become ready within 120s`.
- A JupyterLab or Code Editor space with `Studio_EFS` attached failed to
  start with "SageMaker is unable to mount the file system. Check your file
  system policy": the file system policy granted the mount actions to the
  execution role, and Studio mounts without IAM authorization.
- With that fixed, the space would still fail ("Check your file system path
  input to ensure that the path provided exists"): nothing created
  `/home/<username>`.

The redeploy of `<project>-analytics` fixes all three
([ANALYTICS.md → Studio_EFS](ANALYTICS.md#k-studio_efs-and-the-studio-home-directory)):

- **The presigned-URL Lambda moves into the analytics VPC** and mounts
  `Studio_EFS`'s `/home` through a new access point, `StudioHomeAccessPoint`.
  Its role gains `elasticfilesystem:DescribeMountTargets`,
  `elasticfilesystem:ClientRootAccess` through that access point, and the
  `AWSLambdaVPCAccessExecutionRole` managed policy. Its SageMaker calls go
  through the VPC's SageMaker API endpoint.
- **The file system policy lets any client mount `Studio_EFS`**, write and
  act as root, only through a mount target in the analytics VPC.
- **Each user's directory is created at the next `studio login`**, with
  `/home/sagemaker-user` for profiles created outside the Lambda. A profile
  an earlier release left `Failed` is replaced at that login too.
- **Destroying `<project>-analytics` takes about 20 minutes longer**:
  CloudFormation deletes a VPC-attached Lambda function only once Lambda
  has released its network interfaces.

### `Project` tag on PCS instances

Since v9.0.0.

The cost reports filter Cost Explorer on the `Project` tag that `cdk.json`
`context.tags` puts on the whole app (`GCO` as shipped). In `pcs` managed
mode, the EC2 instances and EBS volumes AWS PCS launches take their tags from
the node groups' launch templates, which set `Project` to `project_name`
(`gco` as shipped), as did the PCS lifecycle log group, so PCS compute spend
fell outside the reports.

- **BREAKING (narrow, PCS managed mode): PCS resources carry
  `Project=<context.tags.Project>`.** `project_name` stands in when
  `context.tags` sets no `Project`. The redeploy updates the launch templates
  and the log group in place; the node groups move to the new launch template
  version, and running nodes keep the old tag until PCS replaces them. A
  tag-based IAM condition, cost filter or script that finds PCS instances by
  `Project=<project_name>` should match the `gco:project` tag, which keeps the
  project name, or the new value.

### Add-on replay input in parts

Since v9.0.0.

A regional deployment whose Helm convergence input encoded to more than 8 KiB
failed and rolled back with
`Encoded convergence replay input is <n> bytes; SSM Parameter Store supports at most 8192 bytes`.
The default charts plus Slurm and YuniKorn, with PCS managed mode, HyperPod
and EKS capabilities enabled, are one configuration that reaches that size.

- **Such a deployment now succeeds.** The input's limit is now Step
  Functions' 256 KiB execution-input limit. Its replay copy for `gco stacks addons install`,
  `/<project>/addons/<region>/_input`, stays one value while its encoding fits
  in 8 KiB, as in earlier releases. A larger encoding is written to
  `_input.<digest>.1` to `_input.<digest>.<n>`, and `_input` holds a header
  that names the parts. `gco stacks addons status` does not list the parts,
  `destroy-all` deletes them with the other add-on parameters, and reading
  them takes the same `ssm:GetParameter` permission as `_input`.
- **Replay a split input with this release's CLI.** An older
  `gco stacks addons install` cannot read the header and exits 1 with
  `Could not read /<project>/addons/<region>/_input`. Only an input too large
  for the earlier releases to deploy is split.

### Volcano Jobs get their pods

Since v9.0.0.

Releases from v8.18.1 to v8.23.0 install the Volcano 1.16.0 chart with
v1.15.2 images. The chart registers the PodGroup validating webhook for
updates as well as creations, and the v1.15.2 webhook manager rejects every
update; the `volcano-scheduler` log repeats
`admission webhook "validatepodgroup.volcano.sh" denied the request: unsupported operation UPDATE`.
The scheduler cannot move a PodGroup to `Inqueue`, so a Volcano Job
(`batch.volcano.sh/v1alpha1`) stays `Pending` with no pods. Kubernetes Jobs
whose pods set `schedulerName: volcano` are still scheduled.

- **Volcano runs its 1.16.0 images.** The redeploy rolls the Volcano
  controller, scheduler and admission deployments once. With
  `volcano_image_mirror` enabled, the deploy mirrors the `v1.16.0` images
  into ECR first, as for any tag change.
- **Pending Volcano Jobs can start.** A Volcano Job left pending by the old
  images can get its pods once the new scheduler runs. Delete any you no
  longer want before you redeploy.

### Kueue's controller is not preempted

Since v9.0.0.

Earlier releases ran the Kueue controller at the default priority (0). Its
Job and Pod webhooks reject creates in every namespace but `kube-system` and
`kueue-system` while it is down (`failurePolicy: Fail`), and on full nodes
GCO's own `gco-platform-critical` pods, such as the SQS queue processor,
preempted it. Until its replacement started, Job submissions failed with
`failed calling webhook "mjob.kb.io": ... no endpoints available for service "kueue-webhook-service"`.

- **The controller runs at `system-cluster-critical`**, like the AWS Load
  Balancer Controller and Volcano's admission webhook. The redeploy rolls it
  once.

### The keep-warm GPU pool

Since v9.1.0.

The release adds `gpu-keep-warm-pool`, which keeps an empty GPU node for a
window so that short GPU Jobs run back to back reuse it
([GPU_KEEP_WARM.md](GPU_KEEP_WARM.md)).

- **The pool launches nothing by itself.** Its nodes take only pods that
  select `gco.aws/keep-warm` and tolerate its taint, so running Jobs stay
  where they are. Without a `gpu_keep_warm` block in `cdk.json` the window is
  10 minutes, so an earlier release's `cdk.json` deploys unchanged.
- **The health monitor rolls once.** It gets a third pre-created election
  Lease, `gco-health-monitor-keep-warm`, and the Role
  `gco-health-monitor-keep-warm-records`, which lets it read and patch Jobs in
  `gco-jobs` to write their idle records.
- **Node agents tolerate one more taint.** The CloudWatch Observability, EFS
  CSI, FSx CSI and Pod Identity Agent add-ons, node-exporter, the DCGM
  exporter and the EFA device plugin tolerate `gco.aws/keep-warm`. The
  redeploy updates those add-ons' configuration and rolls their DaemonSets
  once.
- **Admission judges manifests that select the pool.** A manifest that
  selects `gco.aws/keep-warm` but could never run on the pool is refused on
  every submission path. Manifests that don't select it are judged as before.
- **Admission reads the required node affinity of pods that select the
  pool.** A manifest that selects `gco.aws/keep-warm` but whose
  `requiredDuringSchedulingIgnoredDuringExecution` node affinity no keep-warm
  node satisfies, such as `node.kubernetes.io/instance-type In [p4d.24xlarge]`,
  is refused on every submission path, by the policy pre-check and by
  `--keep-warm`, naming what no keep-warm node carries. Terms are judged as
  the scheduler reads them (ORed, their expressions ANDed), so one term a
  keep-warm node can meet is enough; preferred terms and labels the pool does
  not fix are not judged. Such a manifest used to be admitted, and its pods
  stayed Pending. A pod whose required node affinity requires
  `gco.aws/keep-warm` in every term now counts as selecting the pool, so it
  needs the toleration and an `nvidia.com/gpu` request, and it may not be a
  Deployment or StatefulSet.

### Pod terminations are kept on the Job

Since v9.7.0.

The health monitor records on each Job how its pods ended, unless they simply
succeeded: each pod's phase, node and EC2 instance, its containers' reason,
exit code, signal, start and finish, and its `DisruptionTarget` condition.
Get Job and Get Job Pods report the records as `pod_terminations`
([API.md](API.md#get-job)), and `gco jobs get` and `gco jobs pods` print them,
after the pods, their nodes and their events are gone.

- **The health monitor rolls once.** It gets a fourth pre-created election
  Lease, `gco-health-monitor-pod-terminations`. Its ClusterRole
  `gco-health-monitor-role` gains `get` on nodes and `watch` on pods and stays
  read-only. It writes the records with the Role
  `gco-health-monitor-keep-warm-records`, which already lets it read and patch
  Jobs in `gco-jobs`.
- **Another job namespace needs that Role too.** A namespace you added to
  `job_validation_policy.allowed_namespaces` and bound the Role in for the
  keep-warm idle records is covered. Elsewhere the health monitor logs once
  per namespace that it may not read or patch Jobs there, and those Jobs get
  no records.
  [TROUBLESHOOTING.md](TROUBLESHOOTING.md#a-failed-jobs-pods-are-gone) has
  the Role and RoleBinding.
- **The records are stored with the Job.** A record takes about 0.6 KB in
  the cluster's database (etcd), and a Job keeps at most 100 records and
  64 KiB, so a cluster that keeps many finished Jobs keeps their records too;
  `ttlSecondsAfterFinished` and `gco jobs bulk-delete` remove both. List Jobs
  and the health monitor's webhook dispatcher now read Jobs 500 at a time
  instead of in one list, so neither holds every Job's annotations at once.
- **Pods that ended before the upgrade have no records.** When the health
  monitor starts, it records the pods that still exist; the pods already
  deleted are not recorded.
- **Get Job's `metadata.annotations` leaves out
  `gco.aws/pod-terminations`.** The `pod_terminations` block reports it
  parsed. `kubectl get job -o yaml` still shows the annotation.
- **A retry starts with no records.** `gco jobs retry` (the Retry Job route)
  no longer copies the original's `gco.aws/pod-terminations` and
  `gco.aws/keep-warm-idle` annotations or its `gco.aws/keep-warm-idle-open`
  label onto the new Job. Before, a retry reported the original's keep-warm
  idle intervals as its own, and an interval still open on the original was
  closed on both Jobs.

### The health monitor reads unfinished pods a page at a time

Since v9.7.0.

Every 30 seconds the health monitor lists the cluster's nodes and pods to
compute its figures. It now lists only the pods that have not finished, 500
objects a page, and reduces each page to running totals before it reads the
next, so its memory no longer grows with the number of pods and nodes.

- **Finished pods are no longer listed.** The pod list asks only for pods
  whose phase is neither `Succeeded` nor `Failed`
  (`status.phase!=Succeeded,status.phase!=Failed`). No figure ever counted a
  finished pod, and Kubernetes keeps finished pods until their Job is deleted
  or, by default, until there are more than 12,500 of them.
- **A reading holds one page at a time.** Each page of nodes or pods is
  reduced to the totals the figures need (allocatable CPU, memory and GPUs;
  the GPUs running pods request; the pending pods and what they request; the
  active Jobs) before the next page is read. Reading 5,000 running pods used
  to peak at about 213 MiB of the container's 512 MiB limit; it now peaks at
  about 29 MiB, as for 500 pods.
- **No figure changes, and a failed page fails the reading.** Every figure is
  computed as before. If any page fails (an expired continue token answers 410
  Gone), the reading fails like any other failed read: the last complete
  reading stands in for up to 60 seconds, then the cluster is reported
  unhealthy, naming the list. A reading never reports figures from part of a
  list.
- **Get Job Events holds only the Job's pod events.**
  `GET /api/v1/jobs/{namespace}/{name}/events` reads the namespace's pod
  events 500 a page and keeps only those about the Job's pods from each page.
  The response is unchanged.
- **More, smaller list requests.** A list of more than 500 objects takes one
  request per 500 objects instead of one request, and `K8S_API_TIMEOUT`
  applies to each request. No RBAC or configuration change; nothing to do.

### Prometheus is bounded by size as well as time

Since v9.7.0.

Prometheus deleted its oldest data only once it was older than `retention`
(`15d`), so a cluster that writes many series could fill the Prometheus volume
first.

- **Prometheus has a size limit too.** The regional stack sets `retentionSize`
  on the Prometheus resource to 80% of
  `cluster_observability.prometheus.persistence_size`, in whole MiB
  (`40960MiB` for the default `50Gi`), next to `retention`. Prometheus deletes
  its oldest blocks at whichever limit it reaches first. There is no new
  `cdk.json` key: to keep more history, raise `persistence_size`.
- **The first deploy may delete old blocks.** If a cluster's Prometheus data
  is already above 80% of its volume, Prometheus deletes its oldest blocks
  down to the limit after the deploy. The Prometheus Operator writes the limit
  into the configuration file and reloads it, so the pod is not restarted.
- **Keep `persistence_size` equal to the real claim.** The limit is computed
  from `persistence_size`, not from the live claim. If you expanded the claim
  by hand, set `persistence_size` to the new size, or the limit stays at 80%
  of the old size. To raise `persistence_size`, expand the existing claim with
  `kubectl` first: the Prometheus Operator does not grow an existing claim,
  and a limit larger than the volume lets the volume fill again.

### Slurm accounting deletes old records

Since v9.7.0.

With `helm.slurm` enabled, slurmdbd kept every job, step and usage record
forever, so the accounting database's claim could only grow.

- **slurmdbd purges old records by default.** slurmdbd.conf gets SchedMD's
  sample purge periods unless `helm.slurm.slurmdbd_conf` sets the same key:
  `PurgeJobAfter=12month`, `PurgeUsageAfter=24month`, `PurgeTXNAfter=12month`,
  and `1month` for `PurgeEventAfter`, `PurgeResvAfter`, `PurgeStepAfter` and
  `PurgeSuspendAfter`. This applies to the in-cluster database and to an
  external one (`accounting.external`).
- **Older records stop being reported.** At the start of the month after the
  deploy, slurmdbd deletes the records older than these periods, and `sacct`,
  `gco slurm accounting` and `/api/v1/slurm/accounting/jobs` stop returning
  them. The only copies left are in the nightly dumps, which expire after
  `accounting.backup.retention_days` (30 by default); an external database has
  no GCO dumps. To keep a record type forever, set its key to `"never"` in
  `helm.slurm.slurmdbd_conf` before you deploy, for example
  `"PurgeJobAfter": "never"`. A JSON `null` does not work: the CDK drops
  `null` members from its context, so the default stays.
- **slurmdbd restarts once.** The Slinky operator stamps a hash of
  slurmdbd.conf on the accounting pod, so the new keys roll the slurmdbd pod;
  slurmctld buffers accounting records while it restarts.
- **New `cdk synth` errors in `helm.slurm.slurm_conf` and
  `helm.slurm.slurmdbd_conf`.** Slurm reads parameter names case-insensitively
  and uses the last line that sets one, and the Slinky chart writes these
  blocks after the slurm-operator's own lines. The synth now refuses an
  operator-owned key in another letter case (`storagehost`, `slurmctldhost`),
  which used to replace the operator's value; a key GCO sets in another letter
  case (a purge key, or a slurm.conf default such as `selecttype`, `minjobage`
  or `grestypes`), which used to sit next to GCO's line; two spellings of one
  key in one block (`MaxJobCount` and `maxjobcount`); and `"never"` on any key
  other than the seven purge keys, or inside a list. A `cdk.json` that
  synthesized on v9.6.3 with any of these fails until you correct the key as
  the error says.
- **The alert `SlurmControllerStateVolumeFilling` is renamed
  `SlurmVolumeFilling`.** It now also fires when the accounting database's
  claim (`data-slinky-slurm-mariadb-0`) is over 90% full, and its summary
  names the claim. Update Alertmanager routes, silences and inhibit rules that
  match the old name.
- **Slurm volume sizes apply only when a claim is created.**
  `helm.slurm.controller.state_storage_size` and
  `helm.slurm.accounting.storage_size` size the controller's state claim and
  the accounting database's claim when they are created, because Kubernetes
  refuses a change to a StatefulSet's claim templates. If you raised
  `controller.state_storage_size` on a running cluster, the claim kept its old
  size; changing `accounting.storage_size` on a running cluster makes the
  deploy fail. To grow either claim, patch it with `kubectl` (the
  `gco-slurm-gp3` StorageClass allows expansion), for example
  `kubectl patch pvc data-slinky-slurm-mariadb-0 -n gco-jobs -p '{"spec":{"resources":{"requests":{"storage":"40Gi"}}}}'`,
  and leave the key as it was
  ([SLURM_OPERATOR.md](SLURM_OPERATOR.md#operations)). InnoDB does not shrink
  its files after a purge, so a full database claim stays full until it is
  grown.

### Versioned buckets delete expired versions

Since v9.7.0.

GCO's buckets are versioned, and in a versioned bucket an S3 `Expiration` rule
only adds a delete marker, so every log and report that the access-logs and
cost-report buckets expired stayed in the bucket as a noncurrent version,
billed without end.

- **Access-logs buckets delete expired logs.** The next deploy adds two
  lifecycle rules to each of the six server access logs buckets (model
  weights, cluster-shared, regional-shared, persistent, cost-report and
  analytics Studio logs). A log that expires after
  `s3_access_logs.retention_days` is deleted one day after it expired,
  together with its delete marker. S3 applies new rules to existing objects,
  so the logs that expired under earlier releases are deleted in the days
  after the deploy. If you need them, copy them out first
  (`aws s3api list-object-versions` lists them).
- **The analytics Studio access logs follow `s3_access_logs.retention_days`.**
  They kept 90 days whatever the setting. With the default, 90, nothing
  changes; with another value, the next deploy of the analytics stack changes
  their expiry to it.
- **The cost-report bucket deletes expired reports.** Reports and Athena query
  results that expire under the `cost_monitoring` retention settings are
  deleted one day later, and so are the ones that expired under earlier
  releases. An overwritten or deleted object in this bucket is also gone for
  good after one day.
- **Every bucket aborts abandoned multipart uploads.** The model weights,
  cluster-shared, regional-shared and analytics Studio buckets, and the
  access-logs and cost-report buckets, abort a multipart upload that has not
  completed 7 days after it started, which deletes its parts and leaves
  completed objects alone. The persistent bucket already did this.
- **Nothing else changes for your data.** Objects and their noncurrent
  versions in the model weights, cluster-shared, regional-shared and Studio
  buckets stay until someone deletes them, as before, and the persistent
  bucket keeps its 30-day noncurrent retention. No bucket is replaced. A
  regional-shared bucket that an earlier destroy left behind under
  `regional_shared_bucket.removal_policy: retain` is no longer managed by
  CloudFormation and does not get the new rules.
- **`gco storage s3-inventory` lists every prefix the platform writes.** The
  `reserved_prefixes` of the regional-shared bucket now list
  `slurm/accounting-backups/` and `hyperpod/lifecycle/` next to
  `mooncake-kv/`, the model weights bucket lists `models/`, each access-logs
  bucket lists the prefix its logs land under, and the cluster-shared bucket
  no longer lists `analytics-data/`, which only the example jobs write.
  Scripts and agents that read the field (also through the MCP `s3_inventory`
  tool) see the new lists.

### ECR repositories get a lifecycle policy

Since v9.7.0.

Only `gco images init` put GCO's image lifecycle policy (keep the 20 most
recently pushed tagged images, expire an untagged image 7 days after its push)
on a repository. ECR replication created the copies of the project's
repositories in the regional Regions without a policy, and the image mirror
created its `<project_name>/dockerhub/*` repositories without one, so their
old images never expired.

- **Replicas get the policy when ECR creates them.** Each regional stack in a
  Region that the global stack's replication rule copies to (by default every
  Region in `deployment_regions.regional` except the global Region) now holds
  an `AWS::ECR::RepositoryCreationTemplate`, `ImageReplicaRepositoryTemplate`,
  with the prefix `<project_name>`, applied for `REPLICATION`. Every
  repository that replication creates there from now on gets the policy, with
  mutable tags and AES-256 encryption, the settings replication used before.
  The stack update only adds this resource.
- **Existing repositories get the policy after the next regional deploy.**
  Once a regional stack's deploy has succeeded,
  `gco stacks deploy <project>-<region>` and `gco stacks deploy-all` put the
  policy on every `<project_name>/*` repository of the Region that has none,
  the replicas made before the template included. A repository that has a
  policy keeps it. A deploy that fails or is cancelled skips this step, and an
  ECR error in it is printed as a warning. `gco upgrade` runs the deploy code
  of the release it upgrades from, which has no such step, so run
  `gco stacks deploy <project>-<region>` for each regional Region (or
  `gco stacks deploy-all`) once after the upgrade.
- **Old images in those repositories start to expire.** Within about 24 hours
  of a repository getting the policy, ECR expires its tagged images beyond the
  20 most recently pushed and its untagged images pushed more than 7 days ago,
  including an untagged digest that a workload still pulls by digest. ECR does
  not expire an image that a manifest list references while the list exists,
  so a tagged multi-arch image keeps its per-architecture images. To keep
  more, put your own policy on the repository first: neither the deploy nor
  the image mirror replaces a policy.
- **Mirrored Volcano repositories keep their 20 newest tags.** The image
  mirror puts the policy on each `<project_name>/dockerhub/*` repository it
  creates or finds without one.
- **`gco images init`, `build` and `push` keep a repository's own policy.** On
  an existing repository they put the default only when it has none; a
  repository they create still gets it. Before, they put the default on every
  call, so a policy set with `gco images lifecycle set` lasted only until the
  next `init`, `build` or `push`. To put the default back on a repository,
  delete its policy (`aws ecr delete-lifecycle-policy`) and run
  `gco images init <name>`. The JSON and YAML output of `gco images init` (and
  the MCP `images_init` tool) gains a `lifecycle_policy` field, `put`, `kept`
  or `failed`, and a refused policy is reported under `warnings` instead of in
  a debug log.
- **Permissions.** The principal that runs `gco stacks deploy` needs
  `ecr:DescribeRepositories`, `ecr:GetLifecyclePolicy` and
  `ecr:PutLifecyclePolicy` in each regional Region, and `gco images init`,
  `build` and `push` need `ecr:GetLifecyclePolicy` on existing repositories;
  without them the commands print a warning, put nothing and carry on.
  CloudFormation creates the template with the CDK bootstrap execution role,
  which the default (AdministratorAccess) covers. A custom
  `cdk bootstrap --cloudformation-execution-policies` needs
  `ecr:CreateRepositoryCreationTemplate`,
  `ecr:DescribeRepositoryCreationTemplates`,
  `ecr:UpdateRepositoryCreationTemplate`,
  `ecr:DeleteRepositoryCreationTemplate`, `ecr:PutLifecyclePolicy`,
  `ecr:SetRepositoryPolicy`, `ecr:CreateRepository`,
  `iam:CreateServiceLinkedRole` and `iam:PassRole`. ECR creates the
  `AWSServiceRoleForECRTemplate` service-linked role the first time.
- **A template of your own with the same prefix.** A registry holds one
  repository creation template per prefix. If you created one with the prefix
  `<project_name>` in a regional Region, delete it before you deploy, or the
  regional stack update fails and rolls back.
- **Destination Regions without a regional stack.** If
  `images.replication.destinations` lists a Region that is not in
  `deployment_regions.regional`, nothing gives the replicas there a policy.
  Give them one with `aws ecr put-lifecycle-policy`, or create a template
  there yourself.

### Deleting an endpoint removes its model cache

Since v9.7.0.

An inference endpoint deployed with `--model-source` syncs its weights onto
the shared `efs-claim` volume under `/models/<endpoint name>` (and
`/models/<endpoint name>-canary` for its canary). Deleting the endpoint left
both directories on the volume, so EFS kept every deleted endpoint's weights.

- **Deleting an endpoint frees its weights on EFS.** For an endpoint deployed
  with `--model-source`, `gco inference delete` now also removes
  `/models/<endpoint name>` and `/models/<endpoint name>-canary` from
  `efs-claim` in every Region the endpoint ran in. The inference monitor does
  it with a short-lived Job, `<endpoint name>-rmcache`, in `gco-inference`,
  once the endpoint's Kubernetes objects are gone. Such a deletion takes one
  to two minutes longer, because each Region acknowledges it only after the
  Job ran and was deleted.
- **Move your own files out of an endpoint's directories before deleting it.**
  The Job removes those two directories whatever they hold. Endpoints deployed
  with only `--model-path` are not touched, and neither is a directory that
  another endpoint syncs into.
- **Caches of endpoints deleted earlier stay.** `gco upgrade` recreates the
  file system empty, but on a cluster updated in place only deletions that the
  upgraded monitor acknowledges remove the cache. To reclaim the space, list
  `/models` from a pod that mounts `efs-claim` in `gco-inference`, compare the
  directory names with `gco inference list`, and remove the directories of
  endpoints that no longer exist (and that are not your own data).
- **The inference monitor may create, read and delete Jobs in
  `gco-inference`.** `gco-inference-monitor-role` in `02-rbac.yaml` gains
  `create`, `get` and `delete` on `batch/jobs`. The applier updates the Role
  before it rolls the monitor, so nothing needs doing.
- **Removing a Region keeps the weights there.** `gco inference remove-region`
  leaves the endpoint's cache in that Region until the endpoint is deleted, so
  adding the Region back syncs only what changed.
- **A failed removal does not block the deletion.** When the Job fails (three
  attempts within 10 minutes), has not finished 15 minutes after it was
  created, or the cluster refuses to create it, the monitor logs a warning
  naming the directories left on the volume, the Region status records
  `model_cache_cleanup: failed`, and the deletion carries on. A cluster that
  set Kueue's `manageJobsWithoutQueueName` to true holds the unlabelled Job
  suspended, so its deletions take the full 15 minutes and leave the cache.

### Finished queue records and Mission sessions expire

Since v9.7.0.

The `<project>-jobs` table has DynamoDB TTL enabled on its `ttl` attribute,
but nothing wrote `ttl`, so every job queued through the global queue, with
its manifest and status history, stayed in the table and its indexes forever.

- **Finished central queue records expire.** Every write that finishes a
  record (succeeded, failed, cancelled, and the SQS consumer's failure
  records) sets `ttl` to the finish time plus
  `manifest_processor.central_queue_record_retention_days` (default 90, from 1
  to 3650). DynamoDB deletes the record within a few days after that. Queued,
  claimed, applying, pending and running records never expire.
- **Records that finished before the upgrade expire too, no sooner than 7 days
  later.** Once a Region's stack is upgraded, its queue worker gives that
  Region's older finished records an expiry, at most 100 records a pass for
  each manifest-processor replica: the finish time plus the retention, but
  never less than 7 days after the write. With the default, everything that
  finished more than 83 days before the upgrade is deleted about a week after
  it. If you need that history, export it first (for example
  `gco queue list --status succeeded`, page by page), or set a larger
  `central_queue_record_retention_days` before upgrading. Point-in-time
  recovery on the table covers deleted records for its 35-day window.
- **Records no worker sweeps keep no expiry.** Each worker sweeps only its own
  Region, so a record that finished before the upgrade and targets a Region
  that is no longer deployed, or one that runs with
  `central_queue_worker_enabled: false`, keeps no expiry. Delete such records
  yourself if you want the space back
  (`aws dynamodb delete-item --region <global region> --table-name <project>-jobs --key '{"job_id": {"S": "<job id>"}}'`).
- **An `Idempotency-Key` holds only while its record exists.** The queue API
  derives the job ID from the key. After a finished job's record expires, the
  same key submits a new job instead of answering `200` (replay) or `409`
  (conflict). A client that reuses keys over longer periods than the retention
  should make them unique per job.
- **Mission sessions in the DynamoDB backend expire.** With
  `GCO_MISSION_STATE_BACKEND=dynamodb`, the global stack enables TTL on
  `<project>-missions` (an in-place update) and publishes the SSM parameter
  `/<project>/mission-state-retention-days`. A session saved as completed,
  terminated or failed carries `ttl`, its `ended_at` plus
  `mission_state.retention_days` (default 90, from 1 to 3650), and DynamoDB
  then deletes it, Final_Report included. Sessions that finished before the
  upgrade have no `ttl` and stay until you delete their items. A caller whose
  IAM policy does not allow `ssm:GetParameter` on the new parameter gets 90
  days, with a warning, and a long-running MCP server reads the value once, so
  restart it after a change. The filesystem backend is unchanged.
- **New optional `cdk.json` keys.**
  `manifest_processor.central_queue_record_retention_days` and
  `mission_state.retention_days` default to 90 when absent, so an existing
  `cdk.json` needs no edit. A value that is not an integer from 1 to 3650
  fails `cdk synth`.
- **Both tiers carry part of it.** The global stack carries the missions TTL
  and the new parameter, and the regional stacks carry
  `CENTRAL_QUEUE_RECORD_RETENTION_DAYS` for the manifest processor and the SQS
  consumer; `gco upgrade` deploys both. While a Region still runs the previous
  release, its workers finish records without `ttl`; an upgraded worker sweeps
  its Region's records again 24 hours after each completed sweep, and on every
  restart, so those get an expiry too.

### Every log group has a retention

Since v9.7.0.

Lambda, EKS, API Gateway, the CloudWatch Observability add-on and SageMaker
HyperPod each create a log group for a resource GCO deploys, outside
CloudFormation and with no retention policy, so CloudWatch kept their events
forever: each Lambda function's `/aws/lambda/<function>`, the EKS control
plane's `/aws/eks/<project>-<region>/cluster`, Container Insights'
`/aws/containerinsights/<project>-<region>/application`, `dataplane`, `host`
and `performance`, each REST API's `API-Gateway-Execution-Logs_<api id>/prod`,
and a HyperPod cluster's `/aws/sagemaker/Clusters/<name>/<cluster id>`.

- **These groups get a 30-day retention on the first deploy.** The stacks give
  each group the new `cloudwatch_logs.retention_days` through a
  `Custom::LogRetention` resource, which creates the group if it does not
  exist yet and puts the retention on it if it does. CloudWatch Logs then
  deletes the events older than the period. Export what you must keep first
  (for example with `aws logs create-export-task` to S3), or set a longer
  `cloudwatch_logs.retention_days` before upgrading.
- **No `cdk.json` change needed.** A `cdk.json` without the new
  `cloudwatch_logs` block gets 30 days. To choose another period, add
  `"cloudwatch_logs": {"retention_days": <days>}` with one of the periods
  CloudWatch Logs accepts (1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365,
  400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288 or 3653); any other value
  fails the synth. The log groups the stacks define themselves keep their
  one-week or one-month retention.
- **New resources, none replaced.** Each stack gains one
  `Custom::LogRetention` resource and one `AWS::IAM::Policy` per group, plus
  aws-cdk-lib's LogRetention function with its role and default policy; the
  function gives its own log group a one-day retention. The EKS cluster, the
  CloudWatch Observability add-on and the API Gateway stages gain a
  `DependsOn` on their groups' resources, which CloudFormation applies without
  updating them.
- **Deleting a stack deletes these groups.** In v9.6.3 they outlived the
  stack; `gco stacks destroy` and `destroy-all` removed the Lambda, EKS,
  Container Insights and HyperPod groups afterwards, and the API Gateway
  execution-log groups stayed. Now the stack deletes them itself. A writer
  that runs again during the deletion (a custom resource's handler after its
  group's resource is gone, Fluent Bit flushing, a request logged late) makes
  the service create its group again with no retention; `gco stacks destroy`
  and `destroy-all` delete those afterwards, now including the API Gateway
  execution-log groups and the LogRetention function's own group, but a stack
  deleted from the CloudFormation console or with `cdk destroy` can leave them
  behind. A HyperPod cluster with `hyperpod.removal_policy: retain` keeps its
  group, with the retention, when its stack is deleted; `gco stacks destroy`
  then deletes the group, as v9.6.3 did.
- **Permissions.** The LogRetention function calls `logs:CreateLogGroup`,
  `logs:PutRetentionPolicy` and, when its stack is deleted,
  `logs:DeleteLogGroup`. A service control policy or permissions boundary that
  denies these to Lambda execution roles fails the `Custom::LogRetention`
  resources and with them the deploy. aws-cdk-lib grants its role
  `logs:PutRetentionPolicy` and `logs:DeleteRetentionPolicy` on `*`; GCO
  grants `logs:DeleteLogGroup` on each named group only.
- **Delete the execution-log groups that earlier releases left.** Every
  `gco stacks destroy`, `destroy-all` and `gco upgrade` with v9.6.3 or earlier
  left `API-Gateway-Execution-Logs_<api id>/prod` behind for each REST API it
  deleted, with no retention, and `gco upgrade` from v9.6.3 runs v9.6.3's
  teardown, which leaves the groups of the regional APIs it destroys. List the
  groups with
  `aws logs describe-log-groups --region <region> --log-group-name-prefix API-Gateway-Execution-Logs_`,
  compare their ids with
  `aws apigateway get-rest-apis --region <region> --query 'items[].id'`, and
  delete the groups of ids that no longer exist with
  `aws logs delete-log-group --region <region> --log-group-name <name>` (or
  give them a retention with `aws logs put-retention-policy`).
- **Set a retention on the account-level span groups yourself.** GCO's
  Transaction Search enablement lets X-Ray write to `aws/spans` and
  `/aws/application-signals/data`. Both are shared with every workload in the
  Region, GCO sets no retention on them, and a group without one keeps its
  events forever. In each regional Region, once the groups exist, run
  `aws logs put-retention-policy --region <region> --log-group-name aws/spans --retention-in-days <days>`
  and the same for `/aws/application-signals/data`.

### `gco vector` uses the deployed vector store settings

Since v9.7.0.

`gco vector ingest` always uploaded under `vector-corpus/`, and
`gco vector search` always embedded queries with Titan Text Embeddings V2 at
1024 dimensions, whatever `vector_store` set. With another `corpus_prefix` the
ingest Lambda never saw the uploads, and with another `embedding_model_id` or
`dimensions` searches returned unrelated chunks or failed. With the defaults
nothing changes.

- **The global stack publishes the settings.** The next deploy of the global
  stack publishes `vector_store.corpus_prefix`, `embedding_model_id` and
  `dimensions` as the SSM parameters `/<project>/vector-store-corpus-prefix`,
  `/<project>/vector-store-embedding-model-id` and
  `/<project>/vector-store-dimensions`, next to the table and index names
  (three new `AWS::SSM::Parameter` resources, only with
  `vector_store.enabled`). From then on `gco vector ingest` uploads under the
  prefix the ingest Lambda watches, and `gco vector search` embeds the query
  with the corpus's model at the index width.
- **Until then, the defaults with a warning.** Before the global stack is
  deployed with this release, `gco vector` uses the defaults as before and
  prints a warning naming each missing parameter; it does the same for a
  parameter your credentials may not read, so a policy that allows
  `ssm:GetParameter` only on the table and index names needs the three new
  names.
- **With another `corpus_prefix`, ingest again what `gco vector ingest` put
  under `vector-corpus/`.** Those files were never ingested. List them with
  `aws s3 ls s3://<cluster-shared bucket>/vector-corpus/` (the bucket name is
  in `/<project>/cluster-shared-bucket/name` in the global Region), run
  `gco vector ingest` on your copies after the global stack deploy, and delete
  the objects under `vector-corpus/`, their noncurrent versions too if you
  want the storage back (the bucket is versioned).
- **`gco vector ingest` refuses to upload without a vector store.** With
  `vector_store.enabled` off, it used to upload the files where nothing reads
  them and exit 0 unless `--wait` was given. It now uploads nothing and exits
  1 with `vector_store_unavailable` and the same hint as `gco vector status`.

### The Mooncake cold tier is deprecated

Since v9.7.0.

With the default vLLM image (v0.34.0, which bundles Mooncake 0.3.14),
Mooncake's store has no S3 tier and is set up without offload, so
`--mooncake-cold-tier`, `configure-store --cold-tier` and `--offload`, and
`populate-kv` never changed what the pods did: no KV ever went to S3 or came
back from it ([INFERENCE.md](INFERENCE.md)).

- **The flags are deprecated.** `gco inference deploy --mooncake-cold-tier`,
  `gco inference configure-store --cold-tier`/`--no-cold-tier` and
  `--offload`, and `gco inference populate-kv` still parse and still record
  their setting in the endpoint spec, so scripts and stored specs keep
  working. Each prints a deprecation warning on stderr; JSON and YAML output
  on stdout stays parseable. They will be removed in the next major release,
  so drop them from your scripts. The MCP tools `configure_mooncake_store`
  (when given `cold_tier` or `offload`) and `populate_kv_cache` return the
  same deprecation in a new `warnings` list.
- **`store.cold_tier` reports `enabled: false`.** For an endpoint whose spec
  still has `store.cold_tier_enabled: true`, `gco -o json inference status`
  shows `store.cold_tier: {"enabled": false, "s3_uri": null, "error": "..."}`
  in each Region. Anything that gated on `enabled: true` must stop doing so.
  `gco inference configure-store <name> --no-cold-tier` clears the setting.
- **Store endpoints keep their KV apart.** Before, two `store` or `both`
  endpoints in one Region whose models end in the same name (two revisions of
  one repository, or two fine-tunes with the same name) could load KV that the
  other endpoint's weights computed, because they share the Region's Mooncake
  master. The monitor now gives each endpoint's store connector its own key
  namespace, `"cache_prefix": "endpoint-<name>"` in `--kv-transfer-config`,
  shared by its prefill, decode and store pods.
- **Store and `both` endpoints roll their role pods once.** The upgraded
  monitor patches the new `--kv-transfer-config` into each existing role
  Deployment, and drops `cold_tier_s3_uri` from `mooncake.json`, in a single
  change, so every `store` and `both` endpoint rolls its role pods once when
  the new monitor starts; `disaggregated` endpoints are not touched. The role
  Deployments use the default rolling update, so a one-replica role needs room
  for a second GPU pod during the roll, and the old pod serves until the new
  one is Ready. The shared prefix cache starts empty.
- **The inference monitor's role loses its SSM read.** The regional stack
  update removes the `ssm:GetParameter` statement on
  `/<project>/regional-shared-bucket/name` from the inference monitor's role;
  only the cold tier used it.
- **Delete what `populate-kv` uploaded.** Nothing ever read the objects under
  `mooncake-kv/<endpoint>/` in each Region's regional-shared bucket, no
  lifecycle rule expires them, and the bucket is versioned, so they cost
  storage until every version and delete marker is gone.
  [INFERENCE.md](INFERENCE.md#mooncake-cold-tier-deprecated) has an AWS CLI
  loop that deletes them.

### Log groups earlier upgrades left behind

Since v9.3.0.

Each `gco upgrade` and `gco stacks destroy-all --keep-control-plane` run with
v9.2.0 or earlier left one CloudWatch log group in the monitoring Region when a
workload Region was not the monitoring Region:
`/aws/lambda/<project>-monitoring-CustomCrossRegionExportReaderCustom-<suffix>`.
The monitoring stack reads the regional stacks' values through that Lambda
function. The update that stops it referencing them deletes the function, but
CloudFormation never owned the log group Lambda created for it, and the group
never expires.

- **This release's teardown deletes the group.** It lists the monitoring
  stack's functions before the update and deletes the log groups of the ones
  the update removed ([CLI.md → Keeping the control plane](CLI.md#keeping-the-control-plane---keep-control-plane)).
  `gco upgrade` runs the teardown of the release it upgrades from, so an
  upgrade from v9.2.0 or earlier still leaves one.
- **Delete the groups already there.** Each run left a group with its own
  suffix. List the monitoring stack's functions and the groups, then delete
  every group that is not `/aws/lambda/<function>` for a function in the first
  list (all of them, once the monitoring stack is deleted):

  ```bash
  aws cloudformation describe-stack-resources --region <monitoring-region> \
    --stack-name <project>-monitoring \
    --query "StackResources[?ResourceType=='AWS::Lambda::Function'].PhysicalResourceId"
  aws logs describe-log-groups --region <monitoring-region> \
    --log-group-name-prefix /aws/lambda/<project>-monitoring-CustomCrossRegionExportReaderCustom- \
    --query 'logGroups[].logGroupName'
  aws logs delete-log-group --region <monitoring-region> --log-group-name <group>
  ```

### CLI exit codes, output and prompts

Since v9.0.0.

Scripts that check `gco`'s exit status, parse its `-o json` or `-o yaml`
output, or run it without a terminal see the changes below. Exit status 1
still means the command failed, and 2 that Click refused its options.

Exit status and options:

| Command | Change | What to do |
|---|---|---|
| `gco jobs submit --wait`, `gco jobs submit-direct --wait` | **BREAKING:** exit 3 when the job fails and 4 when `--timeout` expires; a failed job exited 0 and a timeout 1, which now means the job was not submitted or its status could not be read. `--wait` also follows a Kubeflow TrainJob, with the same codes ([CLI.md → `gco jobs submit`](CLI.md#gco-jobs-submit)) | Treat 3 as "ran and failed" and 4 as "still running"; do not resubmit on either |
| `gco jobs list --region` | Exits 1 when the Region's API read fails (it printed no jobs); `--limit` is honoured across API pages and must be at least 1 | Handle the failure |
| `gco jobs list --all-regions` | **BREAKING:** exits 1 when the global API reports a Region it could not read; it exited 0. The other Regions' jobs are still printed, and each unread Region is listed under `errors` as `{"region", "error"}` (named on stderr in table mode) | Check the exit status; `errors` names the Regions that are missing |
| `gco jobs list --all-regions --limit` | A `--limit` above 1000, the global API's page size, is refused before any request (still exit 1) with a message saying so; the request used to reach the API, which refused it, and the command printed `400 Client Error: Bad Request`. Any listing the global API refuses now prints the API's reason | Keep `--limit` at 1000 or less, or list one Region with `--region`, which reads as many pages as `--limit` needs |
| `gco jobs queue-status --all-regions` | **BREAKING:** exits 1 when a Region's queue cannot be read; it exited 0 and left the Region out. The other Regions are still printed (in `-o json` and `-o yaml` too), and each unread Region is named on stderr | Check the exit status |
| `gco jobs delete` | **BREAKING:** exits 1 with the API's 404 for a name that is neither a Job nor a TrainJob (with the TrainJob CRD installed it printed "deleted"); a TrainJob delete the cluster refuses is reported instead of "not found" | Check the name |
| `gco inference promote`, `gco inference rollback`, `gco capacity traffic-dial set` | **BREAKING:** a declined confirmation exits 1 (it exited 0 with "Cancelled") | Pass `-y` where the change is intended |
| `gco inference configure-store` | **BREAKING:** with no option, exits 1 and changes nothing; with a store block it used to restart the rollout | Pass at least one setting |
| `gco inference deploy` | **BREAKING:** exits 2 for `-e`, `-l` or `--node-selector` without `KEY=VALUE`, an `--autoscale-metric` other than `TYPE[:TARGET]` (`cpu`, `memory`, `gpu` or `gpu_memory`, target a whole number of at least 1), `--min-replicas` or `--max-replicas` below 1 or a maximum below the minimum, and replica bounds without `--autoscale-metric`, which were ignored | Fix the value; use `--replicas` for a fixed count |
| `gco capacity reserve`, `gco capacity create-reservation` | **BREAKING:** ask for confirmation before spending money; without a terminal on stdin, exit 2 unless `--yes` or `--dry-run` is given | Add `--yes` to unattended runs |
| `gco capacity cancel-reservation` | **BREAKING:** without a terminal on stdin, exits 2 unless `--yes` or `--dry-run` is given; a piped answer no longer works | Add `--yes` |
| `gco capacity ai-recommend` | **BREAKING (narrow):** exits 2 for an `-i` that is not an EC2 instance type once aliases are expanded (an `ml.` HyperPod type, `gb200`), an `-r` or `--bedrock-region` that is not a Region name, a `--max-cost` of 0 or less, and a negative `--min-gpus` or `--min-memory-gb`. `--min-memory-gb` is the workload's total GPU memory and `--min-gpus` and `--max-cost` are totals across its instances; the model used to get a bare "Minimum Memory" | Fix the value; give totals |
| `gco capacity reserve`, `create-reservation`, `cancel-reservation` with `-o json` or `-o yaml` | Exit 1 when the request fails (they exited 0); the result document is still printed | Check the exit status |
| `gco costs forecast` | **BREAKING:** exits 1 when Cost Explorer cannot forecast (it exited 0 with an `error` field) | Handle the failure |
| `gco costs workloads` | **BREAKING:** exits 1 when a Region's cluster cannot be read; the workloads it read are still printed | Run it where each cluster's API endpoint is reachable |
| `gco costs` commands with `--days` | **BREAKING:** `--days` must be at least 1 (exit 2) | |
| `gco queue list` | `--limit` must be 1-1000, the API's range (exit 2); `--cursor` reads the next page | |
| `gco stacks access` | Exits 1 when the access entry, the policy association or kubectl is refused (it said the entry "may already exist" and exited 0) | Fix the permission the message names |
| `gco stacks addons status` | Exits 1 when a Region cannot be read or an add-on is not healthy | |
| `gco stacks deploy`, `deploy-all`, `destroy`, `destroy-all`, `list`, `gco upgrade` | The Lambda package build progress (`Building ... Lambda package...`, `... built successfully`) and the package-size warning go to stderr; they went to stdout, where the CDK app printed them too and `cdk list` read them as stack names. A `cdk list` line that is not a CloudFormation stack name now stops the command with exit 1 before anything is deployed or destroyed | Read the progress from stderr |
| `gco images orphans` | **BREAKING:** exits 1, naming the source, when the inference endpoints or a Region's jobs cannot be read; it treated an unreadable source as using no image, so it listed tags in use. It also counts more images as in use: every image an endpoint record names and the images of every unfinished job whatever its age, by tag or by digest, through any Region's replica | Fix the read the message names before deleting anything |
| `gco images describe` | **BREAKING:** exits 1, with `Tag '<tag>' not found in <name>` on stderr, for a tag the repository does not have; it exited 0 | Treat exit 1 as "no such image" |
| `gco files access-points` | **BREAKING:** exits 1, with the error on stderr, when the access points cannot be read: access denied, throttling, a malformed ID or a service error. It printed "No access points found" (`[]`) and exited 0. A file system that does not exist still gives `[]` | Fix the permission or ID the message names |
| `gco vector ingest` | **BREAKING:** exits 1 (`vector_ingest_failed`) before uploading anything when a file is over 4 MiB or makes more than 500 chunks, the ingest Lambda's limits, or when two files have the same file name, which upload to the same key | Split large files; rename one of two files with the same name |
| `gco slurm submit` | **BREAKING:** refuses `--mem=0`, also as an `#SBATCH` directive, which it sent as a 1 MiB limit | Give a size |
| Commands that look up the regional stacks (`gco jobs submit-direct`, `submit-sqs`, `queue-status` and the fleet-wide commands) | **BREAKING:** a throttled, denied or failed `DescribeStacks` fails the command; it read as "No GCO stack found" or dropped the Region | Fix the credentials or permission the message names |
| Commands that put a name or ID into an API path | **BREAKING:** an empty value, `.`, `..`, or a value with such a path segment is refused before any request (exit 1); `gco inference invoke --path` must start with `/` | |

JSON and YAML output. **BREAKING** for scripts that parsed the old output:
these commands printed `{"status": "ok"}` or their text wrapped in
`{"status": "ok", "output": "..."}`, and now print one document with their
data.

| Command | Prints |
|---|---|
| `gco inference scale`, `stop`, `start`, `delete`, `update-image`, `canary`, `promote`, `rollback` | The updated endpoint record |
| `gco jobs queue-status --all-regions` | A list of the per-Region documents `queue-status -r` prints |
| `gco tasks list` | `{"tasks": [...]}` |
| `gco dag run` | The DAG with each step's `status`, `job_name`, times and `error`, and a top-level `status` of `succeeded` or `failed` |
| `gco dag validate` | `name`, `valid`, `errors`, `region`, `namespace`, `steps` and, when valid, `execution_order` |
| `gco stacks addons status` | A list of `{region, name, status, message}` rows |
| `gco stacks access` | `cluster`, `region`, `principal_arn`, `api_server_reachable`, `node_count`, `kubectl_error`, `warning` |
| `gco analytics doctor` | `{"passed": ..., "checks": [{"name", "ok", "remediation"}]}`, also when it exits 1 |
| `gco capacity ai-recommend` | The recommendation's fields, now with `instance_count`, `reservation_advice`, `validation_warnings` (GCO's checks of the answer, a failed one lowering `confidence` to `low`), `model_id`, `bedrock_region`, `data_collected_at`, `regions_analyzed`, `instance_types_analyzed`, `data_gaps`, `usage`, `latency_ms` and `disclaimer`. `recommended_capacity_type` is `unknown` when the model names no type it recognizes; it read `spot` |
| `gco capacity check --enrich-historical` | `{"estimates": [...], "historical": {...}}` |
| `gco capacity spot-prices`, `gco files list`, `gco files access-points`, `gco images replication status` and `gco nodepools list` with nothing to list | `[]` |
| `gco images replication get` with no replication rules | `{"registryId": ..., "policy": {"rules": []}}`, the document it prints when there are rules |
| `gco models delete` | `{"model_name": ..., "files_deleted": N}`, `N` being `0` for a model without files |
| `gco -o yaml deps scan` | The same envelope as `-o json`; `--report` now writes its file in every mode |
| `gco jobs submit --check-policy` | The submission document; the policy findings go to stderr |
| Every command | Datetimes in ISO 8601 at any depth (`2026-01-15T10:30:00+00:00`); those inside job, stack and file records printed as `2026-01-15 10:30:00+00:00` |

The fleet status document (`gco status`):

- **BREAKING (scripts that read `stacks`): a stack `gco status` cannot read
  is `unknown`.** A `DescribeStacks` call that was denied, throttled or failed
  on the network read as `not-deployed`, the health of a stack CloudFormation
  says does not exist. Such a stack is now listed with `health: unknown` and
  `status: null` and named in the section's `errors`; the `stacks` section is
  `partial`, or `error` when no stack could be read, so `degraded` names it.
  The expected-stack finding says `<stack> could not be read in <region>`,
  and `<stack> is not deployed in <region>` only for a stack that does not
  exist; both used to say `absent or not readable`. Treat `unknown` as "no
  answer", not "missing".
- **New `addons` section.** Each Region's add-on convergence, read from the
  same SSM records as `gco stacks addons status`: a failed phase or Helm
  chart (for example `base-manifests failed in us-east-1: ...`) is now an
  error finding, so `overall` is `degraded` and `--fail-on-findings` exits 1
  where the report used to say nothing looks wrong. A finished gateway
  teardown (`deleted`) counts as healthy, in `gco stacks addons status` too.

Prompts, namespaces, Regions and permissions:

- **A value with a trailing newline is refused.** The CLI's checks of Region
  names, cluster names, instance, VPC, subnet, security group and AMI IDs,
  instance types, image references and similar single values matched with a
  pattern whose `$` also accepts one trailing newline, so `"us-east-1\n"`
  passed and reached an AWS CLI or kubectl argument. They now match the whole
  value. Values typed on a command line are unaffected; values read from files
  or other programs' output with their newline kept are refused, so strip
  them.

- **BREAKING: `gco jobs submit-queue` is `gco queue submit` under a second
  name.** It goes through the global API (a Region's bridge only with
  `--regional-api`), checks `--priority` in 0-100 and has the spot price
  gate, and `gco queue submit` gains `--sandbox`. Both send the manifest's
  own namespace, else `--namespace`, else `GCO_DEFAULT_NAMESPACE` (default
  `gco-jobs`); they used to send `gco-jobs` and get a 422 for a manifest in
  another namespace. A `--namespace` that contradicts the manifest fails
  before any AWS call: drop one of them.
- **BREAKING: `gco jobs submit-sqs` applies `GCO_DEFAULT_NAMESPACE`** to a
  manifest without a namespace, as `gco jobs submit` does; the queue
  processor used to put it in `gco-jobs`. Set the namespace in the manifest
  to pin it.
- **`--status succeeded` matches succeeded jobs**; see
  [Job status filter and request paths](#job-status-filter-and-request-paths).
- **BREAKING: `gco webhooks create` asks for the secret on a terminal** when
  neither `--secret` nor `GCO_WEBHOOK_SECRET` is set. Pass `--secret ''` to
  register without one; without a terminal nothing changes.
- **BREAKING: `gco config-cmd init` no longer writes `project_name` or the
  Regions.** A `~/.gco/config.yaml` an earlier `init` wrote still pins them,
  and a key in that file overrides every checkout's `cdk.json`, so a second
  deployment's checkout can drive the first one's stacks. Rerun
  `gco config-cmd init --force`.
- **BREAKING: cluster-access commands follow the CLI's Region.**
  `gco cluster tunnel`, `cluster doctor`, `monitoring open`,
  `costs dashboard`, `gitops`, `crossplane` and `slurm` take `--region`, else
  the default Region (`gco -r`, `GCO_DEFAULT_REGION` or the config file),
  else the first `deployment_regions.regional` entry. They used to skip
  straight from `--region` to that entry. Pass `--region` where a script
  depends on the Region.
- **BREAKING: `gco monitoring users add`, `list` and `remove` read the
  Grafana Secret on the CLI's Region.** Without `--admin-password` (or
  `GCO_GRAFANA_ADMIN_PASSWORD`) they read the `kube-prometheus-stack-grafana`
  Secret on the `--region` cluster, else the default Region's, through that
  cluster's kubeconfig context, and give kubectl 60 seconds. They used to read
  it through the current kubeconfig context, whichever cluster that named,
  and outside the VPC waited for a private endpoint (the default) until TCP
  gave up. Pass `--region` where a script depends on the cluster, and outside
  the VPC `--via-ssm INSTANCE_ID|auto` (`-y` skips the `auto` bastion
  prompt): the read opens an SSM tunnel of its own, next to the one
  `gco monitoring open` holds. The `monitoring_users_list`,
  `monitoring_user_add` and `monitoring_user_remove` MCP tools take optional
  `region` and `via_ssm` arguments and pass them on; `via_ssm` names an
  SSM-managed instance, and `auto` is refused
  (`code: bastion_not_provisioned`) because the tools never launch a
  bastion. Without `via_ssm`, run the server where the Region's API endpoint
  is reachable, or set `GCO_GRAFANA_ADMIN_PASSWORD` in its environment.
- **BREAKING: `gco vector status`, `search` and `ingest` read the CLI's
  deployment.** They take the project and the global Region from the CLI
  configuration (`project_name` and `deployment_regions.global` in
  `cdk.json`, the config file, `GCO_PROJECT_NAME`, `GCO_GLOBAL_REGION`) and
  read the store's SSM parameters in that Region, where the global stack
  publishes them. They used to take `GCO_PROJECT_NAME` (default `gco`) and
  `AWS_REGION` or the profile Region, so they called a deployed store
  unavailable from another Region and read the `gco` project's store from
  another project's checkout. `DYNAMODB_REGION` and `GLOBAL_REGION` still
  come first. Where `AWS_REGION` chose the Region, set `GCO_GLOBAL_REGION`;
  outside a checkout the CLI's global Region defaults to `us-east-2`.
- **BREAKING (projects not named `gco`): `gco inference` reads the CLI's
  deployment.** Every `gco inference` command, the endpoint scan of
  `gco images orphans`, the MCP inference tools and the
  `gco://inference/{endpoint_name}` resource use the
  `<project_name>-inference-endpoints` table in the CLI's global Region
  (`project_name` and `deployment_regions.global` in `cdk.json`, the config
  file, `GCO_PROJECT_NAME`, `GCO_GLOBAL_REGION`). They used to read
  `gco-inference-endpoints` whatever the project, so in another project they
  failed with `ResourceNotFoundException`, or read and changed the endpoints
  of a `gco` deployment in the same account. `INFERENCE_ENDPOINTS_TABLE_NAME`
  still names the table when it is set; unset it unless you mean to read
  another table.
- **BREAKING (automation that selects image repositories by tag):
  `gco images init` tags a new repository with the stacks' `Project` value**,
  `context.tags.Project` in `cdk.json` (`GCO` in the shipped file and when
  none is set), the value `gco costs` filters on. It used to tag
  `Project=<project_name>` (`gco`), so the repositories' storage was missing
  from the cost reports. A repository created earlier keeps its tag; re-tag
  it to have it counted:

  ```bash
  aws ecr tag-resource --resource-arn <repository-arn> --tags Key=Project,Value=<value>
  ```

  In tag-based IAM conditions or scripts, select on the
  `context.tags.Project` value (or set that value to the project name).
- **BREAKING (skopeo older than 0.1.41 only): the image mirror's skopeo
  copies pass the ECR login in a file.** When neither Docker Buildx nor
  Finch/nerdctl can copy multi-arch images, the deploy's Volcano mirror,
  `gco images mirror` and the `images_mirror` MCP tool run `skopeo copy`,
  which now reads the login from an auth file only you can read
  (`--dest-authfile`) instead of `--dest-creds` on its command line, where
  every local user could see the token. skopeo 0.1.41 and later have the
  option; upgrade an older one.
- **BREAKING: kubectl calls name the cluster's context.** A kubeconfig
  cluster entry pinned to a local tunnel that no context uses now fails
  instead of falling back to the current context, which could be another
  cluster's. Add a context for it
  (`kubectl config set-context <name> --cluster <entry> --user <user>`), or
  remove the entry and rerun the command to refresh it. An SSM tunnel refuses
  a local port that already accepts connections: stop the other listener or
  pick another port.
- **BREAKING: some commands call AWS somewhere else.**
  `gco stacks addons install` reads its state machine from the
  `<project>-<region>` stack, so it needs `cloudformation:ListStackResources`
  there. `gco costs k8s` runs its Athena queries in the CLI's monitoring
  Region: `GCO_MONITORING_REGION`, else `monitoring_region` in the config
  file, else `deployment_regions.monitoring`, else `us-east-2`. Outside a
  checkout it used the default workload Region, and the first two were
  ignored whenever a `cdk.json` was present. `gco capacity ai-recommend` and
  `gco capacity predict` call Bedrock in `AWS_REGION`, else
  `AWS_DEFAULT_REGION`, else the default Region, instead of `us-east-1`; set
  `AWS_REGION` when that Region does not offer the model.
- **BREAKING: the PCS preflight fails a `capacity_reservation.id` that does
  not exist**, so `gco stacks deploy` stops on it instead of warning. Fix the
  ID in `cdk.json`.
- **BREAKING: `gco release validate` refuses an account that still has a
  parameter under `/<project>/`.** Teardowns from earlier releases left the
  add-on and traffic-dial parameters behind; confirm nothing deployed reads
  them and delete them with `aws ssm delete-parameters`
  ([LIVE_RELEASE_VALIDATION.md](LIVE_RELEASE_VALIDATION.md)).
- **`gco upgrade` checks the preserved `cdk.json` before its teardown** from
  the next upgrade on, and stops when the check cannot run
  ([step 4](#how-an-upgrade-works)).

### `gco` runs from the checkout's root

Since v9.5.0.

- **BREAKING (scripts that ran `gco` from a subdirectory of a checkout): every command refuses there.**
  In a directory below a GCO checkout's root (where `cdk.json` sits beside `app.py` and the `gco/` package) that has no `cdk.json` of its own, `gco` now exits 1 before doing any work and prints `✗ <dir> is inside the GCO checkout at <root>; run gco from <root>, where its cdk.json is.`
  Up to v9.4.0, the stack commands (`gco stacks deploy`, `destroy`, the feature toggles) and the `cdk.json` edits (`gco stacks regions`, `gco stacks bedrock`) walked up to the root's `cdk.json` there.
  The CLI configuration (project name, Regions, tags), the PCS and HyperPod preflights and the status commands read only the working directory, so they used the defaults or skipped their checks.
  Run such scripts from the checkout's root, with the paths they pass to `gco` relative to it.
  Help still answers there: `gco --help`, `gco --version` and a command's `--help` before any `--` (`gco stacks deploy --help`).
  Outside any checkout, the stack commands and the `cdk.json` edits now read only the working directory's `cdk.json` too.
  Up to v9.4.0 they walked up to the nearest parent directory's `cdk.json` there as well, so below another project's `cdk.json` they read that project's file, and the commands that edit `cdk.json` wrote to it; the rest of the CLI already read only the working directory.
- **The CLI container `gco` function runs only from a checkout's root, and says so anywhere else.**
  It mounts the working directory over the checkout the `gco-dev` image installed the CLI from, so mounted from anywhere else the container cannot import the CLI: there a function installed earlier fails with `ModuleNotFoundError: No module named 'cli'`, for `gco --help` and `gco --version` too.
  The function now refuses there before it starts the container and exits 1: below a checkout's root with `gco`'s line naming the root, and elsewhere with `✗ <dir> is not a GCO checkout's root; the CLI container runs the CLI from the checkout it mounts, so run gco from a checkout's root.`
  Rerun `./scripts/install-cli-container.sh` to install it.
- **`gco upgrade`, the release harnesses and `gco deps scan` run from the root too.**
  `gco upgrade` no longer walks up to the checkout, and `gco release validate`, `validate-upgrade`, `gco examples validate` and `gco deps scan` take the working directory as the checkout instead of git's top level.
  The harnesses (`python -m scripts.live_release_validation`, `scripts.upgrade_validation` and `scripts.example_job_validation`) default `--repo-root` to the working directory and name the root to run from when it is below one.
  Each requires `cdk.json`, `app.py` and the `gco` package in the checkout's root, and `.git` beside them, except `gco deps scan`, which requires its scanner (`.github/scripts/dependency_scan.py`) instead.
  A copy of the checkout inside another git repository now scans itself, where `gco deps scan` used to look for the scanner in the other repository and fail.
- **`--config-path` defaults to the working directory's `cdk.json`** for `gco stacks regions` and `gco stacks bedrock`.
  An explicit path is used as given, and the "not found" message no longer says "or any parent".
- **The MCP server runs `gco` from the checkout's root when `GCO_PROJECT_ROOT` names a directory below it.**
  A `GCO_PROJECT_ROOT` that names a directory below a GCO checkout's root with no `cdk.json` of its own, such as the checkout's `gco_mcp/`, means the checkout's root, and the server prints a warning at startup that names both directories.
  Up to v9.4.0 the server used that directory as given: its `gco` children ran there, where only the stack commands and the `cdk.json` edits found the root's `cdk.json`, and its resources (`docs://`, `source://` and the others) and in-process tools read that directory instead of the checkout.
  Path arguments are now confined to the checkout's root, and a relative one resolves against it, as with `GCO_PROJECT_ROOT` set to the root.
  Any other value is used as given.

### The CLI container's Dockerfile, its script and `dockerfiles/` are renamed

Since v9.8.0.

- **`Dockerfile.dev` is now `Dockerfile.cli`, and `scripts/setup-dev-alias.sh` is now `scripts/install-cli-container.sh`.**
  The image keeps its `gco-dev` name, so a `gco` function installed earlier keeps working.
  Run `./scripts/install-cli-container.sh` from the checkout's root to rebuild the image; it replaces the installed function in place.
- **`gco upgrade` from v9.7.1 or earlier does not rebuild the image.**
  That release's upgrade looks for `Dockerfile.dev`, finds none, and reports the container step as skipped with `Dockerfile.dev is not part of this release`.
  Run `./scripts/install-cli-container.sh` on the host after the upgrade.
- **`dockerfiles/` is now `service_images/`.**
  The paths are part of each service image's asset hash, so the next deploy rebuilds the six service images and the Helm installer image once and rolls them out, with the same contents.
  The MCP resource `infra://gco/dockerfiles/{filename}` keeps its URI and reads from `service_images/`; `source://gco/config/Dockerfile.dev` is now `source://gco/config/Dockerfile.cli`.

### Submitting to a Local Zone the deployment does not have is refused

Since v9.8.2.

From a checkout, `--local-zone` on `gco jobs submit`, `submit-direct`, `submit-sqs` and `gco queue submit`, and the MCP submit tools' `local_zone`, now refuse a zone that `cdk.json` `local_zones` does not deploy, before anything is sent, with exit status 2.
Up to v9.8.1 such a submission was accepted and its pods stayed Pending (`didn't match Pod's node affinity/selector`), because the cluster has no NodePool in the zone, for example after `gco stacks local-zones remove` and a deploy.
Add the zone with `gco stacks local-zones add <zone>` and deploy, or submit without `--local-zone`.
Outside a checkout there is no `cdk.json` to check, and the zone is not checked.

### The MCP server role reads quotas

Since v9.9.0.

The new `quotas_list`, `quotas_search` and `quotas_history` MCP tools read Service Quotas, the EC2 vCPU usage CloudWatch records and Bedrock's model names, and `McpServerRole` now grants those reads.
A server with `GCO_MCP_ROLE_ARN` set gets `AccessDenied` from them until `gco stacks deploy-all` or `gco upgrade` updates the regional stacks.
`request_quota_increase` registers only with `GCO_ENABLE_QUOTA_REQUESTS` and, like the other gated tools, is outside the role: run it with your own credentials.

### Post-quantum key exchange and P-384 certificates

Since v9.10.0.

The release moves both private certificate authorities to ECDSA P-384 and
makes every TLS hop GCO controls prefer hybrid post-quantum key exchange
([ARCHITECTURE.md → Transport encryption](ARCHITECTURE.md#transport-encryption)).
An in-place redeploy changes running deployments in these ways:

- **The internal ALB listener accepts only TLS 1.3.** Its security policy moves
  from `ELBSecurityPolicy-TLS13-1-2-2021-06` to
  `ELBSecurityPolicy-TLS13-1-3-PQ-2025-09`, which the AWS Load Balancer
  Controller applies to the running listener. GCO's proxy Lambdas connect with
  TLS 1.3 in every release; a client of your own that calls the internal ALB
  directly needs TLS 1.3 too.
- **The in-cluster leaves are re-issued as P-384, and the CA keeps its key.**
  The post-Helm pass sets every leaf Certificate's key to P-384, cert-manager
  re-issues each leaf within seconds, and the TLS sidecars load the new leaves
  without a restart. The `gco-internal-ca` CA keeps its P-256 key: cert-manager
  cannot re-key a certificate whose key never rotates, and a new key would leave
  every leaf it signed unverifiable. A cluster that `gco upgrade` creates starts
  with a P-384 CA.
- **The load balancer certificates move to P-384 with `gco upgrade`.** The
  backend root keeps its P-256 key until the next rollover, which stages a
  P-384 root; raise `backend_tls.root_generation` by one to roll it sooner. The
  ACM leaf a listener uses is renewed in place on P-256, because ACM refuses a
  reimport that changes the key type. `gco upgrade` destroys the regional
  stacks before it deploys the API Gateway stack, so the certificate manager
  then replaces each Region's leaf with a P-384 one
  ([Key Algorithms](../lambda/tls-certificate-manager/README.md#key-algorithms)).
  In v9.10.0 and v9.10.1 that replacement fails and stops the upgrade; see
  [`gco upgrade` to v9.10.0 or v9.10.1 stops after the teardown](#gco-upgrade-to-v9100-or-v9101-stops-after-the-teardown).
- **GCO's in-cluster clients require TLS 1.3.** The clients built on
  `gco/services/internal_tls.py` (the inference proxy, the manifest processor's
  cost client and the cost monitor's OpenCost client) and the Mooncake PD proxy
  refuse TLS 1.2. Every server they call is a GCO TLS sidecar, which accepts
  TLS 1.3, so these calls are unaffected. The sidecars still accept TLS 1.2
  from clients GCO does not build, such as Prometheus.
- **Three Lambdas set `OPENSSL_CONF`.** The API Gateway proxy, the regional API
  proxy and the cross-region aggregator now start with
  `OPENSSL_CONF=/var/task/openssl.cnf`, which puts the hybrid group first for
  every TLS client in those functions, the AWS SDK's included.

### The APIs refuse TLS 1.0 and 1.1

Since v9.10.0.

The global API and every regional API bridge now name an enhanced API Gateway
security policy (`api_gateway.tls_security_policy`, default `post-quantum`; see
[CUSTOMIZATION.md → API Gateway TLS Security Policy](CUSTOMIZATION.md#api-gateway-tls-security-policy)),
where earlier releases left them on API Gateway's default, `TLS_1_0`. The
redeploy updates both APIs in place; API Gateway applies the policy within
about two minutes, and the endpoints keep answering meanwhile.

- **BREAKING: clients limited to TLS 1.0 or 1.1 are refused,** and so are TLS
  1.2 clients that offer only RSA key exchange or CBC ciphers. Their handshake
  fails before any request is sent, so the API's access logs do not show them.
  The GCO CLI and MCP server, the AWS SDKs and CLI, curl and current browsers
  are unaffected. To keep the default, set `"tls_security_policy": "legacy"`
  in the `api_gateway` block of your `cdk.json` before redeploying.
- **The regional API bridges offer post-quantum key exchange.** A TLS 1.3
  caller that offers X25519MLKEM768 now gets it from them; the edge-optimized
  global API already offered it.
- **A Region whose API Gateway refuses the policy stops the deploy.** API
  Gateway does not offer the enhanced policies everywhere, so `gco stacks
  deploy`, `gco stacks deploy-all` and `gco upgrade` first ask it about each
  API that does not carry its policy yet, by creating and deleting a REST API
  with the policy (`<project>-tls-policy-check`). A refusal stops the command
  before any stack changes, with API Gateway's answer; set `legacy` to deploy
  there. See
  [CUSTOMIZATION.md → API Gateway TLS Security Policy](CUSTOMIZATION.md#api-gateway-tls-security-policy).
- **`gco upgrade` from v9.9.0 or earlier does not ask.** It runs the stack
  cycle of the release it upgrades from, so a refusal surfaces only when the
  redeploy reaches the API's stack, after the teardown. If a Region of yours
  may lack the enhanced policies (GovCloud, China, the European Sovereign
  Cloud, or a commercial Region launched recently), check out the new release
  and run `gco upgrade --skip-checkout` from a fresh shell, which runs the new
  release's stack cycle and its check, or set `legacy` first.

### A stuck stack's log groups are deleted with it

Since v9.10.0.

When `gco stacks deploy` or `gco stacks deploy-all` finds a stack that
CloudFormation cannot update, such as one left in `ROLLBACK_COMPLETE` by a
failed first deploy, it deletes the stack and creates it again. It now also
deletes the CloudWatch log groups that stack left outside CloudFormation: the
`/aws/lambda/<function>` group of each of its functions, its cluster's
control-plane and Container Insights groups, and a log group of its own that
Lambda created again after the rollback deleted it
([CLI.md → `gco stacks deploy`](CLI.md#gco-stacks-deploy)). Those groups hold
the failed attempt's logs, so read what you need before you deploy again.
Groups the stack retains are kept.

### `scripts/setup-cluster-access.sh` is removed

Since v9.10.1.

Run `gco stacks access` instead: `./scripts/setup-cluster-access.sh gco-<region> <region>` becomes `gco stacks access -r <region>`, and `-c <cluster>` names a cluster other than `<project_name>-<region>`.
The command takes the same steps the script did: it updates the kubeconfig, creates an EKS access entry for the caller, associates `AmazonEKSClusterAdminPolicy` and checks with `kubectl get nodes`.
Unlike the script, it takes the cluster name from the project name (`project_name` in `cdk.json`), builds an assumed role's IAM role ARN in the deployment's partition, and exits non-zero when a step fails.
The MCP tool `setup_cluster_access` already ran it, and the live demo's preflight now does too.

### `gco upgrade` to v9.10.0 or v9.10.1 stops after the teardown

Since v9.10.2.

- **What happened.** On a deployment first created before v9.10.0, whose load balancer certificates are still P-256, `gco upgrade` to v9.10.0 or v9.10.1 destroyed the regional stacks and then failed to update `gco-api-gateway`:
  `Backend TLS reconciliation failed in 1 of 1 region(s): <region>: An error occurred (ResourceNotFoundException) when calling the ListTagsForCertificate operation`.
  The stack rolled back, and the upgrade stopped before it recreated the regional stacks, so the deployment has no clusters until the next successful deploy.
  A `gco stacks deploy-all` of v9.10.0 or v9.10.1 while the regional stacks are absent fails the same way. An in-place deploy over running regional stacks is unaffected.
- **Why.** With no listener on the P-256 leaf, the certificate manager deletes it and imports a P-384 one under a new ARN.
  Before the import it lists the Region's certificates to adopt an orphan, and ACM's listing, which is eventually consistent, still named the certificate it had just deleted.
  The tag lookup for that certificate failed the reconciliation.
  The manager now skips a listed certificate that ACM no longer has.
- **If an upgrade stopped this way,** run `gco upgrade` again once this release is out: the checkout is already on v9.10.0 or v9.10.1, and the upgrade moves it to this release and cycles the stacks.
  The rollback registered a new leaf, and this release replaces it if it is P-256.
  A retry on v9.10.0 or v9.10.1 itself (`gco upgrade --skip-checkout`, or `gco stacks deploy-all`) is likely to meet the same failure.
- **If you have not upgraded yet,** upgrade from v9.9.0 or earlier straight to this release.

### A regional API stack's first delete no longer fails

Since v9.11.0.

- **What happened.** From mid-December 2026 the first delete of every `<project>-regional-api-<region>` stack failed.
  CloudFormation deleted the regional proxy function's 14 Lambda permissions in parallel, and Lambda refused the concurrent changes to the function's resource policy with `ResourceConflictException` ("The function could not be updated due to a concurrent update operation").
  `gco upgrade` retries a failed delete, so its teardown went on; `gco stacks destroy-all` stopped, and running it again finished the job.
- **What changed.** In every stack, each function's Lambda permissions now depend on one another in a chain, so CloudFormation creates them, and deletes them, one at a time.
  Nothing is replaced: on a running deployment, `gco stacks deploy-all` adds only the dependencies.
- **When it applies.** To stacks deployed with this release.
  The first `gco upgrade` to it deletes stacks the previous release deployed, so that teardown can still meet the failure and retry, and a `gco stacks destroy-all` of a deployment not yet updated may still need a second run.

### The capacity poller paces its Capacity Block calls and asks for 7-day blocks

Since v9.11.1.

- **What happened.** The capacity poller asked EC2 for the Capacity Block offerings of every watched type at both durations on every run: 158 calls in a Region for the 79 default types.
  EC2 serves that API at 10 calls at once and one every 6.7 seconds after that, and most of the calls were refused anyway: five of the fifteen Regions probed in December 2026 offer no Capacity Blocks, and the others offer them for at most nine of the types.
  A run took about seven minutes for one Region, and the long tier asked for 63-day blocks (1512 hours), a duration the API refuses: no `capacity_blocks_long_*` value was ever recorded.
- **What changed.**
  - The long tier's default is 168 hours (7 days), which the API answered for every type it offered in the Regions measured.
  - A Region's Capacity Block calls go one at a time, paced under EC2's rate, and stop a minute before the function's timeout; a pair left over is asked on the next run.
  - EC2's refusals are kept in the history table, one item per Region under the partition key `_capacity-block-refusals#<region>`, and asked again after a day. The poller's role gains `dynamodb:GetItem` to read them.
  - Spot price lookups run four at a time per Region.
  - A run takes about a minute however many Regions it polls. The first run after a deploy, and one run a day, ask the refusals again and take about nine minutes.
  - The function gets 32 MB of memory per polled Region, from 256 MB to 1,769 MB, in place of 128 MB per Region.
  - Each run's return payload counts the Capacity Block calls under `capacity_blocks`.
- **What to do.** Deploy the global stack (`gco stacks deploy <project>-global -y`, or let `gco upgrade` do it).
  `gco upgrade` keeps your `cdk.json` as it is, so a deployment whose `historical.capacity_block_long_duration_hours` is `1512` keeps asking for a duration the API refuses: set it to `168` first.
  The refusal items have no `instance_type` attribute, so `gco capacity history`, which reads by instance type, never returns them; a tool of your own that scans the table sees them.

### p7-rubin and trn3 join the catalog, the watch list and the NodePools

Since v9.11.1.

- **What changed.**
  - `p7-rubin.48xlarge` (8 NVIDIA Rubin GPUs, generally available since re:Invent 2026) and `trn3.48xlarge` (16 Trainium3 devices) are in the accelerator catalog, the shipped capacity-history watch list (81 types), and the Spot placement score pools `hpc-8x-training` and `trainium`.
  - `p7-rubin` is in `gpu-efa-pool` and `mooncake-efa-pool`, and `trn3` in `neuron-pool`. EKS Auto Mode does not launch either family yet; pods that need one stay `Pending` until it does, as for the other families listed ahead of Auto Mode support.
  - `p6e-gb200` leaves `gpu-efa-pool` and `mooncake-efa-pool`. Its instances run on arm64 Grace CPUs and are sold only as UltraServer Capacity Blocks, so those amd64 on-demand and Spot pools could never launch them. The catalog now records it, and the new `p7-verarubin` and `p7n-verarubin` UltraServer families, as arm64 and reservation-only.
  - EC2 lists trn3's Trainium3 devices under `GpuInfo`, made by "Annapurna", rather than under `NeuronInfo`, so the monthly catalog scan missed trn3. The scan, `gco capacity instance-info` and the capacity checks now count them as Neuron devices, not GPUs, and a reservation NodePool for trn3 gets the Neuron taint.
  - Without `--instance-type`, `gco nodepools create-odcr` and `create-capacity-block` pin the reservation's own instance type, read from EC2, so an arm64 reservation gets a pool that can launch it and the taint for its accelerator. When EC2 cannot be read, the pool admits any amd64 type, as before.
- **What to do.** To record history for the new types, add `p7-rubin.48xlarge` and `trn3.48xlarge` to `historical.watch_instance_types` in your `cdk.json` (`gco upgrade` leaves the file as it is) and deploy the global stack.
  The two pools' placement scores now describe fleets that include the new types. Their six new score configurations count against the account's budget of distinct configurations, so `config_limit_refusals` can count refusals for up to 24 hours after the deploy (see the [capacity poller README](../lambda/capacity-poller/README.md#history-discontinuity)).
  For p6e-gb200, p7-verarubin and p7n-verarubin capacity, generate a NodePool for the UltraServer Capacity Block's reservation with `gco nodepools create-capacity-block --efa`.

### `gco capacity find-blocks` stops a Region at its first refused duration

Since v9.11.1.

- **What happened.** `gco capacity find-blocks` and the `find_capacity_blocks` MCP tool asked for every duration of the requested range in every Region at once: a 1-to-63-day range is 21 durations a Region.
  EC2 serves that API at 10 calls a Region and then one every 6.7 seconds, and in December 2026 it refused every duration over 7 days, so most of the calls were refused, each refusal was listed in the report, and with that many at once the rest were throttled and retried.
- **What changed.** Regions are still searched at once, but each asks its durations shortest first, one call at a time, and once EC2 refuses a duration, the Region's longer durations are not asked.
  The table names them, and the JSON report lists them under a new `skipped_probes` key. A throttled or failed call does not stop the Region's sweep.
- **What to do.** Nothing. A script that reads `rejected_probes` now sees one refusal per Region where it saw one per refused duration; `skipped_probes` names the durations that were not asked.

### `fsx_lustre` with `PERSISTENT_2` and an S3 import path fails at synth

Since v9.12.0.

- **What happened.** `cdk.json` accepted an `fsx_lustre` block or an `fsx_lustre_regions` entry that sets `deployment_type` to `PERSISTENT_2` together with an `import_path` (and an `export_path`), and `gco stacks fsx enable -d PERSISTENT_2 --import-path ...` wrote one.
  FSx for Lustre links a `PERSISTENT_2` file system to S3 only through data repository associations, so it refused that file system at creation ("Linking a Persistent 2 file system to an S3 bucket using the LustreConfiguration is not supported") and the regional stack failed to deploy.
- **What changed.** Synth refuses the combination, names the path of both values and points to `data_repository_associations`, and `gco stacks fsx enable` refuses `--import-path` or `--export-path` with `-d PERSISTENT_2`.
  As with every `fsx_lustre` value, the check applies whether or not the block is enabled.
- **What to do.** Nothing for a running deployment, which cannot have a file system created that way.
  To link a `PERSISTENT_2` file system to S3, remove `import_path` and `export_path` and list the links in `fsx_lustre.data_repository_associations` (or in the Region's `fsx_lustre_regions` entry), as [Link FSx to S3 with Data Repository Associations](CUSTOMIZATION.md#link-fsx-to-s3-with-data-repository-associations) describes.
  To keep the file system's own import path instead, set `deployment_type` to `PERSISTENT_1` or `SCRATCH_2`.

### `fsx_lustre.data_repository_associations` links FSx directories to S3

Since v9.12.0.

- **What happened.** GCO linked a Region's FSx for Lustre file system to S3 only through the file system's own `import_path` and `export_path`, which FSx refuses on `PERSISTENT_2`, so a `PERSISTENT_2` file system could not be linked to S3 at all.
- **What changed.** `fsx_lustre.data_repository_associations`, and the same key in a Region's `fsx_lustre_regions` entry (whose list replaces the global one), lists up to 8 data repository associations, and the regional stack creates one `AWS::FSx::DataRepositoryAssociation` per entry on the Region's file system.
  Each entry links a `file_system_path` to a `data_repository_path` (`s3://bucket[/prefix]`), with automatic import of new, changed and deleted objects by default and automatic export only when `auto_export` lists events.
  Synth validates every entry and refuses associations together with `import_path` or `export_path`, on `SCRATCH_1` and on Lustre `2.10`.
  It warns when the file systems of two Regions would import automatically from the same bucket, since automatic import needs the bucket in the file system's own Region.
  `gco stacks fsx status` shows the list (a `data_repository_associations` key in its JSON output, `[]` when there is none), and `gco stacks fsx enable` keeps it; into a `cdk.json` without an `fsx_lustre` block, `enable` now also writes `"data_repository_associations": []`.
  In a stack with associations, the drift detection role can also call `fsx:DescribeDataRepositoryAssociations`.
- **What to do.** Nothing: the shipped `cdk.json` has no such key, and a `cdk.json` without it deploys what it did.
  To link a file system to S3 this way, follow [Link FSx to S3 with Data Repository Associations](CUSTOMIZATION.md#link-fsx-to-s3-with-data-repository-associations); check the bucket's Region, its KMS key policy and the deploy role's permissions there first.

### The capacity poller records launch outcomes from CloudTrail, and can alert on new Capacity Blocks

Since v9.12.0.

- **What happened.** EC2 has no public API for On-Demand availability, so `gco capacity check` inferred it from Spot signals only, and nothing told an operator when Capacity Block offerings appeared for an instance type the capacity history watches.
- **What changed.** With `historical.launch_outcomes` (on by default, shipped `true`), the capacity poller reads each polled Region's CloudTrail `CreateFleet` events every run and writes `launch_failures_on_demand`, `launch_failures_spot`, `launches_on_demand` and `launches_spot` on each watched type's snapshot.
  The global stack's poller role gains `cloudtrail:LookupEvents`, and the function two environment variables (`CAPACITY_POLL_INTERVAL_MINUTES`, `LAUNCH_OUTCOMES_ENABLED`).
  `gco capacity history` shows the four fields and accepts them as `--metric` values, and the On-Demand estimate of `gco capacity check` and `gco capacity recommend` uses the last two hours of them before its market signals, naming the source in `details.availability_source`.
  `historical.capacity_block_alerts` (off by default) adds an SNS topic, the global stack's `CapacityBlockAlertTopicArn` output, that gets one message per Region and run listing the watched (instance type, duration) pairs newly offered as Capacity Blocks.
- **What to do.** Nothing is required.
  The launch outcomes start with the next deploy of the global stack (`gco stacks deploy <project>-global -y`, or `gco stacks deploy-all`); snapshots written before carry no launch fields, and the On-Demand estimate keeps to its market signals until such snapshots exist.
  To leave the CloudTrail read and its permission out, set `historical.launch_outcomes` to `false` before that deploy.
  For Capacity Block alerts, set `historical.capacity_block_alerts.enabled` to `true` (and `instance_types` to narrow them), redeploy the global stack and subscribe an endpoint to the `CapacityBlockAlertTopicArn` topic; the first run after that records what is already offered and sends nothing.

### `gco datasets` keeps copies of a dataset under `datasets/` in the persistent buckets

Since v9.12.0.

- **What happened.** GCO moved no data between Regions: to give jobs in several Regions the same large dataset, you copied it into a bucket in each Region yourself.
- **What changed.** `gco datasets sync NAME s3://BUCKET/PREFIX -r REGION ...` (or `--all-regions`) copies the objects under the prefix server-side into `datasets/NAME/` of each Region's [persistent bucket](REGIONAL_PERSISTENT_BUCKET.md#datasets), incrementally, and writes the manifest `datasets/NAME/.gco-dataset.json` last in each Region whose sync had no failures.
  `gco datasets list`, `status`, `uri` and `delete` find, compare and remove the copies.
  `gco storage s3-inventory` and the MCP `s3_inventory` tool now report `datasets/` among the persistent bucket's `reserved_prefixes`.
  No stack, IAM policy or `cdk.json` key changes; the commands need a persistent bucket (`regional_persistent_bucket.enabled`), and the principal that runs them needs the permissions [CLI.md → `gco datasets sync`](CLI.md#gco-datasets-sync) lists.
- **What to do.** Nothing, unless you keep objects of your own under `datasets/` in a persistent bucket.
  `gco datasets list` shows each folder there as an incomplete dataset, and `gco datasets sync NAME ... --delete` or `gco datasets delete NAME` deletes objects in the folder of that name.
  Move such objects under another prefix (for example with `gco storage sync`) before you use `gco datasets`.

### `gco capacity recommend-region` weighs where a job's input data is

Since v9.12.0.

- **What happened.** The Region recommendation ranked Regions on capacity signals only, so `gco capacity recommend-region` and `gco jobs submit-sqs --auto-region` could place a job in a Region that has to pull hundreds of GB of input across Regions, billed per GB and slow, when a Region next to the data would do.
- **What changed.** `--data s3://BUCKET/PREFIX` and `--dataset NAME` (both repeatable) name the input a job reads, `--data-size-gb` gives its total size and `--data-weight` (default 0.25) sets how much it counts; `gco jobs submit-sqs` takes the first three with `--auto-region`, and the MCP `recommend_region` tool takes `data`, `datasets` and `data_size_gb`.
  The EKS ranking then adds what moving the inputs into each Region would cost, relative to the costliest Region, priced with the AWS Price List; every Region's numbers are under `data_locality` in the JSON, and the reason says when the data changed the pick.
  The HyperPod and PCS rankings report the numbers without reordering.
  Without any data option, every command and the MCP tool return what they did before.
- **What to do.** Nothing for a running deployment: the options are opt-in, nothing is deployed, and the MCP server role's permissions are unchanged.
  For sizes, whoever runs the command needs `s3:ListBucket` on the input bucket (or passes `--data-size-gb`); for prices, `pricing:GetProducts`.
  Without them the ranking compares the GB or the number of inputs each Region would move and says so in `data_locality.notes` ([CLI.md → recommend-region](CLI.md#gco-capacity-recommend-region)).

### `gco capacity stay-or-move` prices waiting for capacity against moving the data

Since v9.12.0.

- **What happened.** `gco capacity recommend-region --data` weighs moving a job's input among Regions that have capacity now, but nothing priced the other choice: waiting for capacity in the Region holding the data, such as a Capacity Block or a future-dated On-Demand Capacity Reservation that starts in some days.
- **What changed.** `gco capacity stay-or-move --data s3://BUCKET/PREFIX` (or `--dataset NAME`) prices running the job in the Region holding its data, after the wait, against copying the data to each other Region compared and running there.
  Each option's total is the transfer and the copy's S3 Standard storage, the On-Demand price of `--instance-count` instances of `-i` for `--hours`, and the days until the job starts at `--delay-cost-per-day`, plus, with `--after-job archive` or `delete`, the S3 Standard storage each day of waiting holds.
  For each other Region it prints the break-even wait, how long capacity where the data is can take before moving costs less, and with the wait (`--wait-days`, or `--capacity-blocks` for each Region's earliest Capacity Block) the cheaper option; `-o json` carries every figure.
- **What to do.** Nothing: the command is new and read-only, and nothing is deployed.
  Whoever runs it needs `pricing:GetProducts` for the prices, `s3:ListBucket` on the input bucket for its size (or passes `--data-size-gb`), and for `--capacity-blocks` `ec2:DescribeCapacityBlockOfferings` and `ec2:DescribeInstanceTypes` ([CLI.md → stay-or-move](CLI.md#gco-capacity-stay-or-move)).

### The AWS PCS Region ranking reads an EC2 launch outlook

Since v9.12.0.

- **What happened.** `gco slurm submit --auto-region` and `gco capacity recommend-region --backend pcs` ranked PCS Regions on the cluster's health, the node groups' headroom and the Slurm queue only.
  They read no EC2 capacity signal, so they kept choosing a Region whose nodes EC2 could not supply until jobs were already pending there.
- **What changed.** For a Region with no idle Slurm node, the ranking now reads how likely EC2 is to launch the nodes, for each compute node group that can still launch: the Spot placement score of the instance pool of a `SPOT` group's types, and the On-Demand estimate of `gco capacity check` (the account's launch outcomes first) for an `ONDEMAND` group.
  A poor outlook adds 250 to the Region's score and a fair one 100, as much as 25 and 10 pending Slurm jobs; a good or unreadable one adds nothing, and `CAPACITY_BLOCK` and `INTERRUPTIBLE_CAPACITY_RESERVATION` groups are not assessed.
  With `--instance-type` or `--gpu-count`, which make the ranking count only the node groups that launch that shape, the outlook reads only those groups and that type, and an idle Slurm node does not spare the read; a node group whose maximum cannot be read is read too, since it may still launch.
  Each ranked entry and the result gain `launch_outlook` (the outlook, its penalty, the node groups and readings it came from, and `not_known`), and the reason names the winner's outlook and the Region it passed when the outlook changed the pick.
- **What to do.** Nothing is required: the change is in the CLI, and no stack changes.
  The outlook makes the read-only calls of `gco capacity check` with your credentials (`ec2:GetSpotPlacementScores`, `ec2:DescribeSpotPriceHistory`, `ec2:DescribeInstanceTypes`, `ec2:DescribeInstanceTypeOfferings`, `ec2:DescribeAvailabilityZones`, `pricing:GetProducts`, and `dynamodb:Query` on the capacity history table); a refused call leaves that signal unknown, and an unknown outlook ranks as before.
  Scripts that read the `-o json` output see the new `launch_outlook` key, and the `score` of a Region with no idle Slurm node can be up to 250 higher than before.

### `gco inference invoke` and `health` send a request to a Region that runs the endpoint

Since v9.12.0.

- **What happened.** Without `-r`, `gco inference invoke` and `gco inference health` sent the request to the global API, where Global Accelerator picks a healthy Region without knowing which Regions run the endpoint.
  For an endpoint deployed to some Regions with `-r`, or deployed before a Region was added to the deployment, the request could land in a Region without it and get `404` "Inference endpoint is not deployed in this region".
  Outside the commercial `aws` partition, where the global API has no inference route, the commands failed without `-r`, and in regional API mode the request went to the default Region whether or not it ran the endpoint.
- **What changed.** When the request could reach a Region without the endpoint, the two commands send it to the regional API of one of the endpoint's Regions, the path `-r` takes: the first, in the endpoint's Region order, that is running with ready replicas, or the first when none is.
  One line on stderr names the Region and the reason; stdout, `-o json` output and the shape of the MCP inference tools' replies are unchanged.
  An endpoint deployed to every Region, an explicit `-r` and `--global-api` keep the old path.
  In `aws`, the deployed Regions are the Regions `cdk.json` lists that have a regional stack, so a CLI run outside a checkout keeps the old path too.
  The inference proxy's 404 now names this Region and the Regions that run the endpoint, for example `Inference endpoint 'my-llm' is not deployed in eu-west-1; it runs in us-east-1, us-west-2`; a running deployment serves it once `gco stacks deploy-all -y` has rolled out the new service images.
- **What to do.** Nothing for endpoints deployed to every Region.
  For the others, the CLI's credentials need `execute-api:Invoke` on the chosen Region's regional API bridge, as `-r` already required; administrator credentials and GCO's MCP server and SageMaker Studio roles have it.
  To keep the global path for one command, pass `--global-api` (`gco --global-api inference invoke my-llm -p "Hello"`).
  A script that matched the old 404 text must match the new detail.
  See [Requests That Name No Region](INFERENCE.md#requests-that-name-no-region).

### `gco upgrade --in-place` updates the stacks without a teardown

Since v9.12.0.

- **What happened.** `gco upgrade` deletes every regional stack and recreates it, which takes 45 to 90 minutes per Region and deletes the data those stacks own, even when a release changes nothing that needs a rebuild.
- **What changed.** `gco upgrade --in-place` is a new, opt-in way to run the stack half of the upgrade: no teardown, and every stack, in deploy-all order, is updated through a change set that runs only when none of its changes can delete or replace a stateful resource.
  The first change set that can is deleted without running, and the command stops with exit status 1, naming the blocking resources, the stacks it updated and the ones it did not reach; it never falls back to the teardown.
  `gco upgrade --check --in-place` previews the verdict for every deployed stack when the checkout already holds the release.
  Plain `gco upgrade` is unchanged, and stays the default.
  [In place, without a teardown](#in-place-without-a-teardown) has the rule and what it cannot know.
- **What to do.** Nothing, unless you want the in-place path.
  The stack cycle runs in the CLI that starts the upgrade, so the upgrade to this release itself cannot use `--in-place`: run it the usual way, or move the checkout and install yourself and run `gco upgrade --in-place --skip-checkout` from a new shell, as that section shows.
  From this release on, `gco upgrade --in-place` moves to later releases directly.

### `gco upgrade --in-place` no longer stops at custom resources whose provider updates in place

Since v9.12.1.

- **What happened.** `gco upgrade --in-place` and `gco upgrade --check --in-place` judged a custom resource unsafe whenever CloudFormation reported its replacement as `Conditional`.
  CloudFormation does that for every custom resource whose provider Lambda function changes at all, because the `ServiceToken` refers to the function's ARN, and nearly every release changes a provider function's code; a stack deployed with `gco stacks deploy -t` tags changes every resource's tags too, since the upgrade passes no tags.
  So the in-place path stopped at the first stack of almost every upgrade, naming custom resources such as `Custom::LogRetention` and `Custom::S3AutoDeleteObjects`, and at every regional stack on `HelmInstallCharts`, which changes on every deploy.
- **What changed.** A `Conditional` replacement caused only by properties that take their values from other resources is judged in place when those values stay: the `Ref` or ARN of a resource updated in place, or any attribute of a resource whose update changes only its tags and such properties, or that does not change.
  The regional stack's `HelmInstallCharts`, whose `DeploymentTimestamp` changes on every deploy, is judged updated in place, since its provider never replaces it.
  Any other `Conditional`, a replacement, a removal and an unreadable change still stop the upgrade, as [In place, without a teardown](#in-place-without-a-teardown) describes.
- **What to do.** Nothing. The change is in the CLI's check, so it applies from the CLI that runs the upgrade: `gco upgrade --in-place` from this release on, or from an earlier release by moving the checkout first, as that section shows.
  Tags given to `gco stacks deploy -t` are not carried over by `gco upgrade`; an in-place upgrade removes them, which updates every resource in place.

### `gco -o json upgrade` prints only its document on stdout

Since v9.12.1.

- **What happened.** In JSON and YAML modes, what the stack work printed went to stdout along with the document: the stack ARN CDK prints for each stack it deploys or prepares a change set for, and the stack manager's progress lines, such as the image mirror's.
  So `gco -o json upgrade`, `gco -o json upgrade --in-place` and `gco -o json upgrade --check --in-place` printed `{"status": "ok", "output": "..."}`, with those lines and the document in one string, and an in-place run that stopped printed the lines followed by the document, which does not parse as one JSON document.
- **What changed.** That output goes to stderr in JSON and YAML modes, so stdout holds only the document ([CLI.md → Upgrade Command](CLI.md#upgrade-command)), also when the command exits 1.
  Table mode is unchanged.
- **What to do.** Nothing, unless a script read the report out of the `output` string: read the document's keys (`plan`, `steps`, `in_place`) directly.
  The change is in the CLI that runs the upgrade.

### `gco dag run` and `gco templates run` take `--auto-region`

Since v9.13.0.

- **What happened.** Only `gco jobs submit-sqs` and `gco slurm submit` could place work by capacity.
  A pipeline ran in the Region its command or its DAG file named, else in the first deployed Region, and a template run needed `--region`.
  The `gco dag run` document also reported the DAG file's `region`, which is not where the steps ran when `--region` replaced it or the file named none.
- **What changed.** `gco dag run --auto-region` and `gco templates run --auto-region` rank the deployed Regions on capacity, as `gco jobs submit-sqs --auto-region` does, and take `--data`, `--dataset` and `--data-size-gb` beside it.
  A DAG is ranked for the step that requests the most GPUs, since its steps run one at a time, and a template for the manifest it renders to with its default parameters and the `--param` overrides; work routed to SageMaker HyperPod is ranked only among the Regions running HyperPod.
  `--region` wins over `--auto-region`, which replaces the DAG file's `region` and says so.
  `gco templates run` now needs `--region` or `--auto-region`, where `--region` was required.
  `gco dag run` names the Region in its first line, and the `region` of its `-o json` document is the Region the steps ran in ([CLI.md → `gco dag run`](CLI.md#gco-dag-run), [`gco templates run`](CLI.md#gco-templates-run)).
- **What to do.** Nothing: both flags are opt-in, and a command that names its Region does what it did.
  A script that read `region` from the `gco -o json dag run` document as the DAG file's value now reads the Region the run used; `gco -o json dag validate` still reports the file's.
  The change is in the CLI, so no deployed component behaves differently.

### The MCP submission tools take a Region or `auto_region`, and `stay_or_move` is new

Since v9.13.0.

- **What happened.** An agent could not price waiting for capacity against moving a job's data, since `gco capacity stay-or-move` had no tool; `submit_job_api` could not name the Region its job runs in; and no submission tool could ask for placement by capacity.
- **What changed.** `stay_or_move` is a new default tool and read-only.
  `submit_job_api` takes `region`; without one the request still goes to the global API, where Global Accelerator picks the nearest healthy Region.
  `submit_job_sqs`, `dag_run` and `templates_run` take `auto_region`, which has the CLI rank the deployed Regions as `--auto-region` does.
  Their schemas no longer require `region`: a call with neither `region` nor `auto_region` (nor, for `submit_job_sqs`, a `local_zone`, which names its Region) returns `code: region_required` without calling the CLI, and `dag_run` with `dry_run` needs neither ([gco_mcp/README.md → Available Tools](../gco_mcp/README.md#available-tools)).
- **What to do.** Nothing for a client that passes `region`.
  The MCP server role's permissions are unchanged.
  Under `GCO_MCP_ROLE_ARN`, give `stay_or_move` its `data` with `data_size_gb`: the role lists no data bucket and reads no dataset manifest, so a size or a dataset it would have to read is reported as unknown.

### SageMaker HyperPod health-monitoring agent 1.0.3557.0

Since the release after v9.13.0.
With `hyperpod.enabled`, the health-monitoring agent moves from `1.0.2710.0_1.0.501.0` to `1.0.3557.0_1.0.529.0` (aws/sagemaker-hyperpod-cli [#490](https://github.com/aws/sagemaker-hyperpod-cli/pull/490)), and the next deploy rolls its DaemonSets in `aws-hyperpod` one node at a time.

- **CPU-only HyperPod nodes are monitored too.**
  A third DaemonSet, `health-monitoring-agent-non-accelerated`, runs the agent on HyperPod nodes whose instance type is neither an NVIDIA nor a Neuron type; until now those nodes ran no agent.
  It excludes both other lists, so no node runs two agents.
- **The agent shares each node's network and PID namespaces.**
  Its new node checker reads the host's network interfaces and the VPC CNI's introspection endpoint and looks for the `aws-k8s-agent` process, so all three DaemonSets now set `hostNetwork` and `hostPID`, as HyperPod's own chart does.
  The rest of GCO's hardening stays: non-root, no capabilities, no privilege escalation, `RuntimeDefault` seccomp and a read-only root filesystem.
- **New checks run in shadow mode.**
  The node checker (network, VPC CNI, kernel, storage, container runtime) and the continuous health checks (kernel health, NVMe I/O, NVLink trends, NCCL stalls) only log and emit metrics by default; they do not change a node.
- **Some GPU faults lead to different actions.**
  NVLink 5 Xids 144 to 150 follow NVIDIA's decode table instead of always rebooting the node, Xid 63 alone is a warning with no action, and Xid 172 replaces the node only when the GPU's SRAM error threshold is exceeded.
  Trainium nodes on Neuron driver 2.31 or newer are no longer reported unhealthy by mistake.
  The [release commit](https://github.com/aws/sagemaker-hyperpod-cli/commit/8ff696ccc1) lists the settings that bring back the old behavior.

### EKS add-ons: EFS CSI driver 4, FSx CSI driver 1.12, metrics-server 0.9.2

Since the release after v9.13.0.
The next deploy moves these EKS add-ons, and EKS updates each in place:

- **`aws-efs-csi-driver` v3.6.0-eksbuild.1 → v4.0.1-eksbuild.1.**
  The 4.x line adds a node `updateStrategy` option, a liveness probe for the node-driver-registrar and mounts through an endpoint or a file system ARN, and removes nothing GCO configures; its configuration schema still takes the node tolerations GCO sets, and its role keeps the AWS managed `AmazonEFSCSIDriverPolicy`.
  The `efs-csi-node` DaemonSet and the controller roll once; mounted volumes stay mounted.
- **`aws-fsx-csi-driver` v1.11.0-eksbuild.1 → v1.12.0-eksbuild.2**, a dependency and sidecar update; its pods roll once.
- **`metrics-server` v0.9.1-eksbuild.2 → v0.9.2-eksbuild.1.** It still serves only `metrics.k8s.io/v1beta1`.
- **With `hyperpod.enabled`:** `vpc-cni` v1.23.3-eksbuild.2 → v1.23.4-eksbuild.3 and `coredns` v1.14.7-eksbuild.35 → v1.14.7-eksbuild.48, and `kube-proxy` moves to the newer build for the cluster's minor (v1.37.0-eksbuild.49, v1.36.0-eksbuild.75 or v1.35.3-eksbuild.79); the `aws-node` and `kube-proxy` DaemonSets on the HyperPod nodes roll once.

### The Bedrock defaults move to Claude Opus 5.6

Since the release after v9.13.0.
`cdk.json` `context.bedrock.mission_default_model_id`, `capacity_advisor_default_model_id` and `claude_code_default_model_id` move from `global.anthropic.claude-opus-5-5` to `global.anthropic.claude-opus-5-6`.

- **A deployment keeps the models its `cdk.json` names.**
  `gco upgrade` keeps your `cdk.json` as it is, so Mission sampling, the capacity advisor and Claude Code sessions stay on Opus 5.5 until you set the new values, for example `gco stacks bedrock set-mission-model global.anthropic.claude-opus-5-6 -y`, and `set-capacity-advisor-model` and `set-claude-code-model` the same way.
  A new checkout's `cdk.json` already names Opus 5.6.
- **The account needs access to Opus 5.6:** the Anthropic first-time-use form, which an account submits once for every Claude model, and a tokens-per-minute quota above 0 for the model's global cross-Region inference profile ([CUSTOMIZATION.md → Bedrock Model Selection](CUSTOMIZATION.md#bedrock-model-selection)).
- **The request shape does not change.** Opus 5.6 thinks adaptively at the configured effort and, like 5.5, rejects `temperature` and `topP`, which GCO drops for it.
- **The OpenCode default stays on Kimi K3** (`global.moonshotai.kimi-k3`) for now ([MAINTENANCE.md → Refreshing the Bedrock default model](MAINTENANCE.md#refreshing-the-bedrock-default-model)).

### AWS Load Balancer Controller 3.8.0

Since the release after v9.13.0.
The `aws-load-balancer-controller` chart moves from 3.7.0 to 3.8.0, and the next deploy rolls the controller once onto `public.ecr.aws/eks/aws-load-balancer-controller:v3.8.0`.

- **The controller's IAM policy gains `secretsmanager:CreateSecret`.**
  The new statement allows only `arn:<partition>:secretsmanager:*:*:secret:elasticloadbalancing-nlb*`, the secret a Network Load Balancer creates for QUIC connection ID encryption ([#5006](https://github.com/kubernetes-sigs/aws-load-balancer-controller/pull/5006)).
  GCO's `AwsLoadBalancerControllerPolicy` is upstream's v3.8.0 `iam_policy.json`, which differs from v3.7.0's only by that statement, and the deploy updates the inline policy in place.
  GCO creates no Network Load Balancers, so nothing in a GCO cluster uses it.
- **The CRDs move to v3.8.0 before the controller.**
  The helm installer applies the controller's `gateway-crds.yaml` and the chart's `crds.yaml` from the v3.8.0 tag before it upgrades the chart.
  Both add only the QUIC connection ID encryption fields, and every CRD keeps its served and storage versions.
  The Gateway API standard CRDs stay at v1.6.0, which v3.8.0 is still built against.
  Release validation now fails while a live CRD's versions or schema differ from the 3.8.0 files.
- **ALB listeners with mutual TLS reconcile again.**
  v3.8.0 carries the [v3.7.1](https://github.com/kubernetes-sigs/aws-load-balancer-controller/releases/tag/v3.7.1) fix for mTLS listeners under enhanced default behavior ([#4981](https://github.com/kubernetes-sigs/aws-load-balancer-controller/pull/4981)), so the hold the 3.7.0 note asks for ends with this release.
- **A `LoadBalancerConfiguration` of your own that sets only `securityGroupPrefixes` loses its open rules.**
  From v3.8.0 the controller adds the `0.0.0.0/0` and `::/0` rules to a managed security group only when neither `sourceRanges` nor `securityGroupPrefixes` is set, and revokes them on the next reconcile otherwise ([#5003](https://github.com/kubernetes-sigs/aws-load-balancer-controller/pull/5003)).
  GCO's sets neither, so the Gateway ALB's security group does not change.
  To keep public access next to prefix lists, set `sourceRanges` to `[0.0.0.0/0, ::/0]` explicitly.

### cert-manager 1.22

Since the release after v9.13.0.
The `cert-manager` chart moves from v1.21.3 to v1.22.0, and its controller, webhook and cainjector roll once.

- **GCO's certificates are not re-issued.**
  1.22 changes two defaults: an ECDSA key without `privateKey.size` is now P-384 instead of P-256, and an ECDSA or Ed25519 Certificate without `spec.usages` no longer requests key encipherment ([upgrading from v1.21 to v1.22](https://cert-manager.io/docs/releases/upgrading/upgrading-1.21-1.22/)).
  Every Certificate GCO ships sets its algorithm, an explicit size and explicit usages, so neither default reaches them, and the internal CA keeps its key as before.
  The webhook Certificates of the Slinky operator, trust-manager and JobSet charts set no algorithm and stay RSA.
- **Certificates of your own can move to P-384 at their next issuance.**
  One with `algorithm: ECDSA` and no `size` keeps its P-256 key until it is next issued; with `rotationPolicy: Always` (the default) it then gets a P-384 key, and with `rotationPolicy: Never` it keeps reusing the P-256 key and records a `ReusedLegacyKey` event.
  Set `size: 256` to stay on P-256.
- **The webhook validates more strictly.**
  It rejects duplicate `dnsNames` or `ipAddresses`, an effective `renewBefore` shorter than 5 minutes, invalid CIDRs in `nameConstraints`, a renewal `windowDuration` that is not positive, and a `literalSubject` that is not RFC 4514.
  GCO's Certificates pass; check manifests of your own, and the `literalSubject` of existing Certificates, which fail to renew once it no longer parses.
- **Rolling back to v9.13.0 or earlier.**
  Those releases pin cert-manager v1.21.3, older than v1.21.4, the first that accepts a P-384 key on a Certificate without `size`.
  After such a rollback, a Certificate of your own that moved to P-384 under 1.22 is re-issued with a new P-256 key (`rotationPolicy: Always`) or stays not Ready with `CannotRegenerateKey` (`rotationPolicy: Never`).
  Set `size: 384` on those Certificates before you roll back; GCO's own set their size and are unaffected.

### kube-prometheus-stack 96 and the Prometheus Operator v0.96.0 CRDs

Since the release after v9.13.0.
With `cluster_observability.enabled` (the default), the `kube-prometheus-stack` chart moves from 94.3.0 to 96.9.3, and the next deploy upgrades the release in place in the `monitoring` namespace.

- **The helm installer moves the Prometheus Operator CRDs to v0.96.0 first.**
  It applies the ten CRD files of Operator v0.96.0, the chart's appVersion, from the Operator's `v0.96.0` tag before the chart's Helm step, and release validation now requires `operator.prometheus.io/version: 0.96.0` and `Established=True` on all ten.
  Every CRD keeps its served and storage version, so stored objects are read as before.
- **Component versions.**
  Prometheus Operator and its config reloader v0.95.2 → v0.96.0, Prometheus v3.16.0 → v3.17.0, Grafana 13.3.2 → 13.4.0 (dashboard sidecar 2.14.3 → 2.18.0), kube-state-metrics v2.20.0 → v2.21.0 and kube-webhook-certgen 1.11.1 → 1.11.3.
  Alertmanager stays on v0.35.1 but now runs its `-distroless` image (chart 96.0.0); node-exporter is unchanged.
- **Pods that restart once.**
  The operator and kube-state-metrics Deployments, and the Prometheus and Alertmanager StatefulSets (the operator rolls them and keeps their volumes).
  Grafana restarts with the `Recreate` strategy GCO sets; its database and dashboards stay on its volume.
- **The Grafana sidecars no longer receive the admin credentials.**
  Grafana chart 15.0.0 ([GHSA-w924-56xw-8jfv](https://github.com/grafana-community/helm-charts/security/advisories/GHSA-w924-56xw-8jfv)) reloads Grafana through a script mounted from the new `kube-prometheus-stack-grafana-sidecar-reload` ConfigMap, which alone gets the credentials, as `GRAFANA_API_USERNAME` and `GRAFANA_API_PASSWORD`.
  If you added `REQ_USERNAME`, `REQ_PASSWORD` or their `_FILE` variants to a sidecar's environment in `charts.yaml`, remove them: the chart now refuses to render with them.
  GCO sets none, and its dashboard sidecar watches only the `monitoring` namespace.
- **The operator writes status on your monitors.**
  v0.96.0 turns `StatusForConfigurationResources` on: ServiceMonitors, PodMonitors, Probes, ScrapeConfigs and PrometheusRules now carry `status.bindings` with an `Accepted` condition per Prometheus, so a monitor the operator rejects shows `Accepted=False` there.
  Its rule validation also moves to Prometheus v3.16's PromQL parser, which accepts duration expressions and smoothed and anchored range selectors.
- **If another tool manages these CRDs,** keep it on v0.96.0 or leave the CRDs to GCO; the installer's forced apply takes their fields back to v0.96.0 on every deploy.

### MLflow 3.19.0 and its database migration

Since the release after v9.13.0.
With `cluster_observability.mlflow` on (the default), the MLflow chart and server move from 3.18.0 to 3.19.0 (`ghcr.io/mlflow/mlflow:v3.19.0-full`).
The tracking server restarts once, with the chart's `Recreate` strategy, so the UI and the API are unavailable until the new pod is ready.

- **The database is migrated before the server starts, and 3.18.0 cannot open it afterwards.**
  3.19.0 adds two schema revisions, and the `mlflow-db-upgrade` init container runs `mlflow db upgrade` with the 3.19.0 image before the server starts.
  Experiments, runs and their S3 artifacts are kept.
  A 3.18.0 server refuses the migrated database ("Detected out-of-date database schema"), so going back to v9.13.0 needs the database from before the migration: snapshot the `mlflow` volume in `monitoring` first if you might roll back.
- **Client code of your own may need changes.**
  The `mlflow`, `mlflow-skinny` and `mlflow-tracing` 3.19.0 packages need Python 3.11 or newer, and requests to protobuf-backed endpoints must be valid JSON ([release notes](https://github.com/mlflow/mlflow/releases/tag/v3.19.0)).

### Slurm 26.11.1 on the Slinky cluster

Since the release after v9.13.0.
With `helm.slurm` on, the next deploy moves the Slinky operator and `slurm` charts from 1.3.0 to 1.3.1 and every Slurm image from `26.11.0-ubuntu26.04` to `26.11.1-ubuntu26.04`, a maintenance release of the same 26.11 line.

- **Back up as for any Slurm upgrade.**
  SchedMD recommends the same procedure for maintenance releases as for major ones, backups included ([upgrade guide](https://slurm.schedmd.com/upgrades.html)): run `kubectl create job --from=cronjob/slinky-slurm-accounting-backup slurm-acct-pre-26111 -n gco-jobs` and wait for it to finish.
- **The components roll as in the 26.11 upgrade.**
  The operator replaces slurmdbd, slurmctld, slurmrestd and the login pods, and rolls NodeSet workers 25% at a time, each after its running jobs finish.
- **A terminating worker is marked DOWN, no longer DRAIN.**
  The operator's default preStop now only marks the Slurm node down and keeps a reason that is already set; GCO renders no preStop of its own.
- **The sidecars move to Alpine 3.25.1.**
  The controller's and the workers' `logfile` sidecars and the login pod's `initconf` and `home-init` containers move from `alpine:3.24.4` to `3.25.1` (from the ECR Public mirror) in the same roll.
- **slurmrestd is started with `[::]:6820`.**
  Without `CommunicationParameters=EnableIPv6`, which GCO's `slurm.conf` does not set, it still listens on IPv4 only, and the operator's headless Services ask for `PreferDualStack`, which stays single-stack on an IPv4 cluster.

### KEDA 2.21.2, Argo CD 3.6.7, OpenCost 1.122.0, Kueue 0.21.2 and the device plugins

Since the release after v9.13.0.
Patch releases; each component rolls once on the next deploy.

- **KEDA 2.21.2** is a security release.
  A MySQL trigger whose `connectionString` sets `allowAllFiles=true` is now rejected; with `KEDA_RESTRICT_SECRET_ACCESS` on, only `ClusterTriggerAuthentication` objects and TriggerAuthentications in the `keda` namespace can read Secrets; and custom KEDA certificates must carry their issuing CA in `ca.crt`.
  GCO uses none of these; ScaledObjects or ScaledJobs of your own might ([release notes](https://github.com/kedacore/keda/releases/tag/v2.21.2)).
- **Argo CD v3.6.7** (with `helm.argocd` on) carries the 2026-12-15 security fixes.
  Its repo server now runs Helm 4.3.3, which refuses `http://`, `https://` and `file://` `$ref` entries in a chart's `values.schema.json`, so an Application that syncs such a chart fails to render.
- **OpenCost 1.122.0** rejects allocation windows that are not valid RFC3339 timestamps; GCO's cost monitor sends valid ones, so this only matters for direct calls of your own to OpenCost's API.
- **Kueue 0.21.2** serves the same `v1beta2` CRDs as 0.21.0, so no stored-version migration runs.
- **The EFA device plugin** moves to `v0.5.23-eksbuild.4` and **the Neuron device plugin** to `2.34.0.0` (Neuron SDK 2.34).

### Default inference images and the endpoint sidecars: vLLM v0.35.0 and SGLang 1.0

Since the release after v9.13.0.

The default vLLM image moves from `vllm/vllm-openai:v0.34.0` to `v0.35.0`, and the default SGLang image from `lmsysorg/sglang:v0.5.23` to `v1.0.1`.
The vLLM image is the one GCO picks when you do not: the Mooncake modes of `gco inference deploy` without `-i`, the per-Region Mooncake master, the dashboard preset and the example; the SGLang image is the SGLang dashboard preset's and example's.
An in-place `gco stacks deploy-all` changes running deployments in these ways:

- **Running endpoints keep their model images.** The image is part of an endpoint's spec, so an in-place deploy does not change it.
  Move an endpoint with `gco inference update-image <name> -i vllm/vllm-openai:v0.35.0` (or `lmsysorg/sglang:v1.0.1`), or try it first with `gco inference canary`.
- **A running Mooncake master keeps its image.** The monitor creates the per-Region `mooncake-master` StatefulSet only when it is absent, so a master created before the update stays on v0.34.0 while new store endpoints default to v0.35.0.
  Both bundle Mooncake 0.3.14.
  Delete the StatefulSet once no store endpoint uses it, and the monitor recreates it on the new image for the next one.
- **vLLM v0.35.0 drops flags and models.** An endpoint moved to v0.35.0 fails at startup if its `--extra-args` pass `--mamba-cache-mode`, `--log-config-file` or `--disable-cascade-attn`, and no longer serves Mamba1 models (`MambaForCausalLM`, `FalconMambaForCausalLM`, `JambaForCausalLM`), DBRX, TeleChat2 or TeleChat3.
  The image runs Python 3.14 (was 3.12) and CUDA 13.2.1 (was 13.0.3).
- **SGLang 1.0 stops at startup on removed options.** The flags, choice values and environment variables SGLang deprecated in 0.5 are gone, and a launch that still uses one fails with an error naming the replacement: for example `--disable-cuda-graph` is now `--disable-decode-cuda-graph --disable-prefill-cuda-graph`.
  An invalid value in an SGLang environment variable also stops startup instead of falling back to the default.
  Check an endpoint's `--extra-args` and environment before `update-image`; GCO's own rendering uses none of them.
  Admin routes (weight updates, LoRA load and unload, profiling) now answer 403 without `--admin-api-key`; GCO's inference API forwards none of them.
- **Endpoints roll once for the TLS sidecar.** The sidecar image moves to `python:3.14.11-slim` (by digest, from the ECR Public mirror), and the updated monitor patches it into every endpoint Deployment stamped with the old one.
  The old pod serves until its replacement is Ready, which needs a free GPU (or a new node) and a model load.
  The patch changes only the sidecar, so the replacement keeps the `model-sync` init container its Deployment was created with.
  Endpoints and canaries created after the update run `model-sync` on AWS CLI 2.44.6 (was 2.42.7); `aws s3 sync` behaves as before.
- **The Slurm accounting backup uploads with AWS CLI 2.44.6** from its next scheduled run.
  An upload that fails now fails the Job: AWS CLI 2.44.5 fixed `aws s3 cp` exiting 0 after some failed uploads.
- **A Ray 2.61 client needs `RAY_AUTH_MODE=disabled` for the example cluster.** The RayCluster example moves to `rayproject/ray:2.61.0`, and Ray 2.61 turns token authentication on by default; the KubeRay 1.8.0 operator turns it off on a RayCluster without `spec.authOptions`, such as the example, so run `ray job submit` against it with `RAY_AUTH_MODE=disabled` ([KUBERAY.md](KUBERAY.md)).
  A RayCluster you already run keeps its image.

### `gco autopilot --engine opencode` starts again with Kimi K3

Since the release after v9.13.0.

- **What happened.** On 2026-12-22 OpenCode's models.dev catalog marked the Bedrock Kimi K3 profiles deprecated, while Bedrock still served them.
  OpenCode drops a model its catalog marks deprecated, so every `gco autopilot --engine opencode` session on the shipped default, `global.moonshotai.kimi-k3`, failed at its first turn with `ProviderModelNotFoundError: Model not found`.
- **What changed.** The generated `opencode.json` now declares every selected model with `status: active`, so OpenCode keeps a model the session chose explicitly.
  Nothing else in the catalog's card changes: limits, prices and capabilities still come from models.dev.
  A model Bedrock itself has retired fails at Bedrock, with Bedrock's error.
- **What to do.** Nothing. To keep using an earlier release, pass a model the catalog still lists as active, for example `gco autopilot --engine opencode --model global.moonshotai.kimi-k3.1`, if the account has tokens-per-minute quota for it.

### `gco stacks synth --no-quiet`

Since v9.5.0.

`gco stacks synth` always ran `cdk synth --quiet`: its `--quiet` (`-q`) was on by default and had no off switch, so passing it changed nothing.
It is now the flag pair `--quiet/--no-quiet`, still on by default, and `-q` keeps working.
`--no-quiet` runs `cdk synth` without `--quiet` and prints what cdk writes, such as the named stack's template.
The `stack_synth` MCP tool passes `--no-quiet` for `quiet=False`, so that call now returns this output too; it used to run the same quiet synth as `quiet=True`.

### `gco tasks`, `gco mission` and `gco swarm` error lines

Since v9.5.0.

These errors went to stderr without the `✗` prefix that starts every other `gco` error line, and now start with it.
The message, the stream and the exit status are as before.

- `gco tasks show` for a task it has no record of prints `✗ Task not found: <task id>`, and `gco tasks tail` for a task without a log, or with a log it cannot read, prints `✗ No log for task: <task id>` or `✗ Failed to read log: <error>`; both exit 1.
- Every `gco mission` subcommand while `GCO_ENABLE_MISSION` (or `GCO_ENABLE_ALL_TOOLS`) is unset prints `✗ Mission tools are gated. Set GCO_ENABLE_MISSION=true (or GCO_ENABLE_ALL_TOOLS=true) to enable.`, and `gco swarm` prints the same line for Swarm and `GCO_ENABLE_SWARM`; both exit 2.

A script that compares the whole line needs the prefix; one that looks for the message in the line does not.

### AWS calls that give up sooner on an unreachable endpoint

Since v9.5.0.

These calls used botocore's defaults, 60-second connect and read timeouts and up to ten attempts, so against an unreachable AWS endpoint each could hold its caller for 5 to 10 minutes.
They now use bounded settings from `gco/aws_client_config.py`, with standard retries:

- `gco inference` commands read and write the inference endpoints table with 3-second connect and 10-second read timeouts and four attempts, so a call to an unreachable DynamoDB fails after about 16 to 44 seconds instead of about ten minutes.
  These settings take the place of the retry mode and attempt count that `AWS_RETRY_MODE`, `AWS_MAX_ATTEMPTS` or the shared AWS config file set, for these calls only.
- In the cluster, the inference monitor's endpoint store does the same.
  The API services' signing-key lookup in Secrets Manager and the inference monitor's Mooncake bucket lookup in SSM give up after three attempts.
  The queue processor's SQS calls (a 15-second read timeout, above its 5-second long poll) now finish inside its Job's 300-second deadline, which the default retries could exceed.

Nothing needs to change in a deployment or a script, unless one relied on such a call waiting minutes for an endpoint to come back.

### Errors the CLI's Python modules raise

Since v9.4.0.

For code that imports the CLI's modules instead of running `gco`:

- **`APIRequestError` is also a `requests.HTTPError`, and carries the API's
  message.** Every `cli.aws_client.GCOAWSClient` method that reads a JSON
  answer raises it for a non-2xx response. Apart from `call_api`, they raised
  the `requests.HTTPError` of `raise_for_status()`, whose message
  (`403 Client Error: Forbidden for url: ...`) ignored the body. The message
  is now `API request failed: <message>`, the message being the body's
  `error`, `message`, `detail` or API Gateway's `Message`, without the request
  material API Gateway quotes. `response` and `request` are set, so
  `except requests.HTTPError` and `e.response.status_code` keep working.
  `ManifestSubmissionError` reads the same keys.
- **BREAKING (narrow): an `except requests.HTTPError` clause now catches
  `call_api`'s errors too**, as does `except OSError`, the base class of
  `requests` exceptions. Where such a clause comes before
  `except APIRequestError`, move the `APIRequestError` clause first.
- **BREAKING: `StackManager.get_stack_status` raises unless the stack does not
  exist.** It returned `None` for every failed read (access denied,
  throttling, missing credentials, the network). `None` now means
  CloudFormation reported that the stack does not exist; catch
  `botocore.exceptions.ClientError` and `BotoCoreError` where you handled a
  read that failed.

### MCP server tools

Since v9.0.0.

These change what a client of the MCP server (`gco-mcp`) sees;
[gco_mcp/README.md → Breaking Changes in This Version](../gco_mcp/README.md#breaking-changes-in-this-version)
has the details.

- **BREAKING: `populate_kv_cache` is gated and confined.** It registers only
  with `GCO_ENABLE_MODEL_UPLOAD=true` and uploads only a source under
  `GCO_STORAGE_LOCAL_ROOT`, like `upload_to_regional_bucket`. Set both for a
  client that uses it.
- **BREAKING: local path arguments must be inside the project root.**
  `manifest_path`, `slurm_submit`'s `script_path`, `images_build`'s
  `context`, the `deploy_*` tools' `outputs_file`, and every step manifest a
  DAG file names must resolve under `GCO_PROJECT_ROOT` (else the checkout,
  else the server's working directory), or the tool returns
  `code: path_outside_project_root`. Move the files under the project, or
  point `GCO_PROJECT_ROOT` at a directory that holds them. Free text that
  contains `..` is no longer refused.
- **BREAKING: `GCO_MCP_ROLE_ARN` applies to the tools' processes**; see
  [MCP server role and its access entry](#mcp-server-role-and-its-access-entry).
- **BREAKING (Mission): scripts and allowlists are held to their limits.**
  `GCO_MCP_CODE_MODE_MAX_DURATION_SECS` now counts the time a scripted
  strategy spends in tool calls, so a script that loops on tool calls stops
  at the cap, and a stopped script ends the iteration with
  `script_time_limit`, `script_memory_limit` or `script_error` instead of
  `max_wall_clock`. An explicit allowlist (`tool_allowlist`, or
  `gco mission start --tool-allowlist`) that names a `mission_*` control
  tool or a `swarm_*` tool is rejected with `control_tool_not_allowed`;
  `mission_memory_search` stays allowed. `predicate` criteria are
  size-bounded ([MISSION.md → Size bounds](MISSION.md#size-bounds)):
  `mission_start` and `swarm_start` reject a larger one with
  `validation_error`, and a session saved before the upgrade reports it as
  `inconclusive` (`predicate_rejected_post_load`). Rewrite such a predicate
  with subscripts (`obs["events"]`) and `int()` or `float()` around the
  operands (`int(obs["step"]) % 10 == 0`).
- **`dag_run` runs as a long task.** Its result is the task status with a
  `task_id`, not the CLI's step document; read the steps with `task_tail`.
- **Failed status tools return their document.** `addons_status`,
  `eks_capabilities_status`, `hyperpod_status`, `hyperpod_preflight` and
  `analytics_doctor` return the CLI's JSON document under `output`, next to
  `error` and `exit_code`.
- **Child processes get `/dev/null` as stdin.** `destroy_stack` and
  `destroy_all` with `yes=False` stop before destroying anything, and
  `analytics_login_url` without a password (argument or
  `GCO_STUDIO_PASSWORD`) returns `code: password_required`.
- **`images_orphans` fails instead of guessing, and `images_describe`
  answers `{}` for a missing tag.** `images_orphans` returns an error when
  the inference endpoints or a Region's jobs cannot be read, as
  `gco images orphans` exits 1, instead of listing tags that may be in use.
  `images_describe` returns `{}` for a tag the repository does not have,
  where ECR's `ImageNotFoundException` used to come back as an error.
- **`deps_scan` is tagged `low-risk`** instead of `safe`: its full scan
  pip-installs into the server's environment.
- **The analytics user tools follow the CLI.** `analytics_user_remove`
  (gated) deletes the user's Studio profile too, waiting up to 20 minutes,
  unless `keep_studio_profile=True`. `analytics_login_url` takes a
  `new_password` for a user's first sign-in, handed to the CLI as
  `$GCO_STUDIO_NEW_PASSWORD`. `analytics_user_add` returns the temporary
  password once under `password`.
- **`ai_recommend` runs asynchronously, for up to 10 minutes.** Cancelling
  the call stops its CLI process; the two-minute limit used to cut the gather
  and the model off. It takes a list (or a comma-separated string) of
  instance types and Regions, `bedrock_region` and `data_only`, and
  `workload` is optional. `fault_tolerance` now defaults to `medium` and is
  always passed on; the old default `low` was never sent, so such calls ran at
  `medium` anyway, and an explicit `low` now reaches the CLI.
- **Audit records are written.** The server writes one JSON line per record
  to stderr, or appends them to the file `GCO_MCP_AUDIT_LOG` names;
  `GCO_MCP_AUDIT_LOG_LEVEL` filters them. Earlier releases wrote none.

For code that imports the server's modules instead of running `gco-mcp`:

- **BREAKING: import them as `gco_mcp.<module>`.** `gco_mcp` is now a regular
  package whose modules import each other relatively, so
  `import gco_mcp.run_mcp` and `from gco_mcp.mission import state` need
  nothing added to `sys.path`. Remove any `sys.path` entry for `gco_mcp/`
  itself: with it, a bare `import server` (or `audit`, `cli_runner`) fails
  with `ImportError: attempted relative import with no known parent package`,
  and the modules that still import by a bare name (`run_mcp`, `tools`,
  `feature_flags`, `mission.*`) load as second copies, with their own state,
  next to the `gco_mcp.*` modules the server uses. `run_mcp` no longer
  defines `PROJECT_ROOT` and `MCP_DIR`, the two directories it used to add.
  `python gco_mcp/run_mcp.py` from a checkout works as before.
- **The Mission modules log as `gco_mcp.mission.*`** (for example
  `gco_mcp.mission.state`) instead of `mission.*`. Update logging
  configuration that names them.
- **`cli.commands.mission_cmd.ensure_mcp_package_importable` is gone.** The
  `gco mission` and `gco swarm` commands import `gco_mcp.mission` and leave
  `sys.path` alone.

### Pre-commit hook for contributors

Since v9.0.0.

- **The linter hook's id is `ruff-check`.** `.pre-commit-config.yaml` uses
  ruff-pre-commit's current id instead of its legacy alias `ruff`, so
  `SKIP=ruff` no longer skips the linter: skip it for one commit with
  `SKIP=ruff-check git commit ...`, and run it alone with
  `pre-commit run ruff-check`. CI runs ruff directly and is unaffected.

### Service access logs show the path as sent

Since v9.6.0.

- **The access-log line of each request shows its path as the client sent it.**
  The health monitor, manifest processor, cost monitor and inference proxy APIs run on uvicorn 0.55.0, which logs the raw request target: `GET /one%2Ftwo` is logged as `/one%2Ftwo`, where earlier releases logged `/one/two`.
  A log query or metric filter that matches a decoded path in those services' logs needs the encoded form.
  The requests themselves are handled exactly as before.

### AWS calls without settings of their own retry in standard mode

Since v9.6.0.

GCO now runs on boto3 and botocore 1.44, which retry in `standard` mode when nothing sets a retry mode, where earlier releases retried in `legacy` mode.
This reaches every AWS call without settings in `gco/aws_client_config.py`: most of the CLI's and the MCP server's calls, the service images' other calls, and the Lambda functions that package their own boto3.

- **Fewer attempts.**
  Such a call makes three attempts in all (four for DynamoDB) instead of five (ten for DynamoDB).
  With botocore's 60-second timeouts, a call to an unreachable endpoint gives up after about three minutes instead of about five.
- **More errors are retried, with a cap on the wait.**
  Standard mode also retries throttling errors such as `TooManyRequestsException`, `RequestLimitExceeded` and `SlowDown`, waits at most 20 seconds between attempts, and stops retrying for a while once a client's retries keep failing; the [Boto3 retries guide](https://docs.aws.amazon.com/boto3/latest/guide/retries.html) lists the errors.
- **The calls in `gco/aws_client_config.py` keep their attempt counts.**
  The two that leave the mode to the environment, the teardown's volume price lookup and the credentialed synth's Availability Zone lookup, now retry in standard mode as well.

`AWS_RETRY_MODE` and `AWS_MAX_ATTEMPTS`, or `retry_mode` and `max_attempts` in the shared AWS config file, still set the mode and attempt count of these calls.
To keep the earlier retries, set `AWS_RETRY_MODE=legacy` where you run `gco`.

### CloudWatch Observability add-on 8

Since v9.6.0.

The regional stacks move the `amazon-cloudwatch-observability` EKS add-on from v7.0.0-eksbuild.1 to v8.0.1-eksbuild.1, and EKS updates it in place on the next deploy.
Nothing GCO configures on the add-on moved: the v8.0.1 configuration schema keeps every key the stack writes and only adds new ones.
The add-on's [upgrade guide](https://github.com/aws-observability/helm-charts/blob/main/charts/amazon-cloudwatch-observability/UPGRADING.md#upgrading-to-800) lists what changes on a running cluster:

- **The node agent serves OTLP on every node.**
  The `cloudwatch-agent` DaemonSet now listens on host ports 4317 (gRPC) and 4318 (HTTP), with profiles and span metrics on, so a pod can send metrics, traces, logs and profiles to CloudWatch through the agent's role.
  GCO's services do not use it; they export spans straight to X-Ray ([MONITORING.md → How spans reach X-Ray](MONITORING.md#how-spans-reach-x-ray)).
  A collector of your own that holds either host port leaves its pod or the agent's Pending.
  To turn the endpoint off, add `"otlp": {"enabled": False}` to the add-on's `configuration_values` in `gco/stacks/regional/eks_addons.py`.
- **Target Allocator selectors are label selectors.**
  This affects only `AmazonCloudWatchAgent` resources you create yourself with `serviceMonitorSelector` or `podMonitorSelector`; GCO creates none.
  Move their labels under `matchLabels` right after the upgrade, as the guide describes.
- **No CRD update Job.**
  The chart's new pre-upgrade hook Job, which pulls `registry.k8s.io/kubectl`, runs only for Helm installs; the EKS add-on applies its CRDs itself.

### DCGM exporter 4.10 and the GPU dashboard

Since v9.6.0.

With `cluster_observability.enabled`, GCO runs its own DCGM exporter on every NVIDIA GPU node for the in-cluster Prometheus and the **GCO GPU (DCGM)** Grafana dashboard.
The next deploy moves it from `nvcr.io/nvidia/k8s/dcgm-exporter` 4.8.4 to 4.10.0 and rolls the DaemonSet once.
Exporter 4.9.0 renamed the fields DCGM 4.7 deprecated, and six of GCO's eight now carry a different unit:

| Before | After | Unit |
|---|---|---|
| `DCGM_FI_DEV_GPU_UTIL` | `DCGM_FI_DEV_GPU_UTIL_RATIO` | percent to a 0-1 ratio |
| `DCGM_FI_DEV_MEM_COPY_UTIL` | `DCGM_FI_DEV_MEMORY_UTIL_RATIO` | percent to a 0-1 ratio |
| `DCGM_FI_DEV_FB_USED` | `DCGM_FI_DEV_FB_USED_BYTES` | MiB to bytes |
| `DCGM_FI_DEV_FB_FREE` | `DCGM_FI_DEV_FB_FREE_BYTES` | MiB to bytes |
| `DCGM_FI_DEV_GPU_TEMP` | `DCGM_FI_DEV_GPU_TEMP_CELSIUS` | unchanged (°C) |
| `DCGM_FI_DEV_POWER_USAGE` | `DCGM_FI_DEV_BOARD_POWER_WATTS` | unchanged (W) |
| `DCGM_FI_DEV_SM_CLOCK` | `DCGM_FI_DEV_SM_CLOCK_HERTZ` | MHz to hertz |
| `DCGM_FI_DEV_MEM_CLOCK` | `DCGM_FI_DEV_MEMORY_CLOCK_HERTZ` | MHz to hertz |

- **The old series stop.**
  Once a node's exporter pod rolls, its GPUs report only under the new names.
  Prometheus keeps the old series until its retention drops them, and nothing converts them, so a graph across the deploy shows one series ending and another starting.
- **The GCO GPU (DCGM) dashboard moves with them.**
  Its panels query the new names and convert back to the units their titles name (`DCGM_FI_DEV_GPU_UTIL_RATIO * 100`, `DCGM_FI_DEV_FB_USED_BYTES / 1048576`), so they show the same values as before.
  Their legends now name the node: the exporter's label has been `hostname` (lowercase) since 4.8.3, which the legends missed, and the pods now set `NODE_NAME`, without which the label held the pod name.
- **Queries and alerts of your own need the new names and units.**
  For example, `DCGM_FI_DEV_GPU_UTIL > 90` becomes `DCGM_FI_DEV_GPU_UTIL_RATIO > 0.9`, MiB of framebuffer is `DCGM_FI_DEV_FB_USED_BYTES / 1048576`, and an SM clock in MHz is `DCGM_FI_DEV_SM_CLOCK_HERTZ / 1e6`.
  Group or filter by host on the `hostname` label.
- **The exporter reads GCO's configuration file.**
  The `dcgm-device-counters` ConfigMap gains a `config.yaml`, and `DCGM_EXPORTER_CONFIG_FILE` points the exporter at it instead of the image's new default, `/etc/dcgm-exporter/config.yaml`, whose stock counter file enables profiling fields.
  It names the same device-only counter file, so the fields collected and the listen port (9400) are as before.
  The `DCGM_EXPORTER_LISTEN` and `DCGM_EXPORTER_COLLECTORS` variables stay and restate the file, because variables override it.
  A fork that adds rows to `device-counters.csv` needs the DCGM 4.7 names, and `dcgm-exporter config validate` checks both files offline.
- **Pod labels stay off.**
  The pods set `DCGM_EXPORTER_KUBERNETES=true`, but GCO never mounted the kubelet pod-resources socket, so no series carried pod labels.
  The variable now says `false`, and the new file turns the source off, because a label source set to `true` there stops the exporter from starting when its socket is missing.
- **GPU autoscaling is unaffected.**
  `--autoscale-metric gpu` and `gpu_memory`, the CloudWatch GPU widgets and `gco capacity` read Container Insights metrics, which the CloudWatch Observability add-on's own exporter produces.

### VPC CNI 1.23.3 on the HyperPod nodes

Since v9.6.0.

With `hyperpod.enabled`, the `vpc-cni` add-on moves from v1.23.2-eksbuild.8 to v1.23.3-eksbuild.2, and its `aws-node` DaemonSet on the HyperPod nodes rolls once.

- **More pods per HyperPod node.**
  v1.23.3 with an updated HyperPod AMI turns on [dynamic ENI attachment](https://docs.aws.amazon.com/sagemaker/latest/dg/sagemaker-hyperpod-eks-dynamic-eni-attachment.html), which raises the pods a node can hold (51 on `ml.p5.48xlarge`, for example); a node on an older AMI keeps the one-ENI limit.
- **A known issue for pods with fixed names.**
  On a node that ran pods before the upgrade, a pod that reuses an earlier pod's name (a StatefulSet pod, for example) can fail sandbox creation with `hostVeth ... already exists and its peer is not in netns ..., refusing to delete it` ([aws/amazon-vpc-cni-k8s#3990](https://github.com/aws/amazon-vpc-cni-k8s/issues/3990), open on 2026-12-01; the fix is merged upstream and not yet released).
  The pods GCO runs on the HyperPod nodes have generated names.
  If a pod of your own stays in `ContainerCreating` with that event, reboot or replace its HyperPod node; a node that starts on v1.23.3 is not affected.

### Slurm 26.11 on the Slinky cluster

Since v9.6.0.

With `helm.slurm` on, the next deploy moves the Slinky operator and `slurm` charts from 1.2.4 to 1.3.0, every Slurm image from `26.05.5-ubuntu24.04` to `26.11.0-ubuntu26.04` (an Ubuntu 26.04 base), and the accounting database from MariaDB 11.8.9 to 11.8.10.
A PCS backend is separate: its cluster runs `pcs.managed.slurm_version`, whose default moves to 26.05 ([PCS clusters default to Slurm 26.05](#pcs-clusters-default-to-slurm-2605)).

- **Back up first.**
  Run the accounting backup once and wait for it to finish: `kubectl create job --from=cronjob/slinky-slurm-accounting-backup slurm-acct-pre-2611 -n gco-jobs` writes a dump under `slurm/accounting-backups/<cluster>/` in the regional shared bucket.
  Snapshot the controller's state volume too if you want to be able to go back.
- **slurmdbd converts the accounting database on its first 26.11 start, and that cannot be rolled back.**
  Slurm 26.11 changes the schema, so the conversion can take longer than usual: on a large database slurmdbd can stay unresponsive for tens of minutes.
  Until it finishes, `gco slurm accounting` and the accounting fallback of `gco slurm job` fail, and slurmctld holds accounting messages in its queue.
  Going back to 26.05 means restoring the dump and the state volume, and loses everything after the backup.
- **The operator replaces the components together.**
  Slinky 1.3.0 reconciles slurmdbd, slurmctld, slurmrestd and the login pods independently, with no ordering between them, and replaces each one by stopping the old pod first.
  NodeSet worker pods roll 25% at a time: the operator drains each worker's Slurm node and waits for its running jobs to finish before it replaces the pod, so a long job keeps its worker on 26.05 until it ends.
- **Jobs survive.**
  slurmctld 26.11 reads the 26.05 state on its volume (26.11 upgrades directly from 26.05).
  While slurmctld restarts, submissions are refused and pending jobs wait; running jobs keep running.
  To finish the rollout sooner, stop new work first with `scontrol update PartitionName=<name> State=DRAIN` in the controller pod, and set `State=UP` after the deploy.
- **Node memory metrics are in bytes.**
  Slurm 26.11's OpenMetrics endpoint reports node memory in bytes instead of MiB.
  GCO's Slurm dashboards and alerts do not read those series; a query or alert of your own does.
- **Nothing to change in `cdk.json`.**
  The chart keys Slinky 1.3.0 deprecates (`scalingMode`, `ordinalPadding`, `pinToNode`, `extraSshdConfig`, `sssd`) are keys GCO does not render, and the GCO API's Slurm API version is still served (the 26.11 slurmrestd ships `data_parser` v0.0.43 through v0.0.46).
  The `slurm.conf` options 26.11 removes (`SlurmctldParameters=enable_async_reply`, `CommunicationParameters=block_null_hash` and `block_zero_hash`) are not in GCO's rendering; remove them from `helm.slurm.slurm_conf` if you added them.
- **A cluster without accounting answers clearly.**
  With `helm.slurm.accounting.enabled` false, `GET /api/v1/slurm/accounting/jobs` answers 404 naming that setting, and `GET /api/v1/slurm/jobs/{id}` answers 404 for a job slurmctld has forgotten; both answered 502 before.

### PCS clusters default to Slurm 26.05

Since v9.6.0.

The default `pcs.managed.slurm_version` moves from 25.11 to 26.05, the newest Slurm version AWS PCS offers: PCS supports 26.05 until 2027-11-30 and 25.11 until 2027-05-31 ([Slurm versions in AWS PCS](https://docs.aws.amazon.com/pcs/latest/userguide/slurm-versions.html)).
Both serve the Slurm REST API version GCO speaks, and new managed clusters are created on 26.05.
A cluster in `existing` mode, or one whose `pcs` block sets `slurm_version`, is not affected.

- **A running managed cluster on the default moves to 26.05 on the next deploy.**
  CloudFormation updates the cluster's scheduler version in place through PCS `UpdateCluster`, which supports 25.11 to 26.05 directly; the cluster is not replaced and keeps its accounting data ([Updating the scheduler version of a cluster in AWS PCS](https://docs.aws.amazon.com/pcs/latest/userguide/working-with_clusters_version_update.html)).
  The update typically takes 5 to 15 minutes.
  While it runs, running jobs keep running, but submissions and scheduler commands fail, the Slurm REST API is down (so `gco slurm` and the Slurm API fail for the PCS backend), and PCS does not scale.
- **Nodes move as they are replaced.**
  The deploy looks up each node group's AMI again for 26.05; the PCS sample AMI and the PCS-ready DLAMI both list 25.05, 25.11 and 26.05, and PCS starts the Slurm version the controller runs.
  When the lookup returns a newer AMI, PCS drains the group's nodes, lets their jobs finish and replaces them.
  A node it does not replace keeps running 25.11's `slurmd`, which the 26.05 controller accepts, until it scales down; a node group with `min_nodes` above 0 and the login node never do.
  After the deploy, `sinfo -N -o "%N %T %v"` in `gco slurm shell` lists each node's version, and `scontrol update NodeName=<node> State=POWER_DOWN_ASAP Reason="Slurm version update"` replaces a node still on 25.11 once its jobs finish.
- **A node group on an AMI of your own** (`ami: ami-...`) needs an AMI that carries Slurm 26.05: point `ami` at one in the same deploy or before it.
  An AMI that carries both 25.11 and 26.05 with AWS PCS agent 1.5.1-1 or later lets the nodes move without stopping jobs, as PCS's rolling update describes.
- **Do not add 26.05-only settings yet.**
  Keep the cluster's and node groups' Slurm custom settings to options 25.11 also accepts until no node runs 25.11: PCS sends the configuration to every node.
- **To stay on 25.11**, set `"slurm_version": "25.11"` under `pcs.managed` (or in `pcs_regions.<region>.managed`) in `cdk.json` before you deploy.

### EMR Serverless `emr-spark-8.2.0`

Since v9.6.0.

With `analytics_environment.enabled`, the EMR Serverless application moves from `emr-spark-8.1.0` to `emr-spark-8.2.0` (Spark 4.1.1 to 4.1.3; Iceberg, Delta and Hudi unchanged).

- **Updated in place.**
  CloudFormation updates `ReleaseLabel` with some interruption rather than a replacement, so the application keeps its ID and its name, `<project>-spark-<region>`, and Studio and `start_job_run` callers keep finding it.
  EMR Serverless updates an application only while it is `CREATED` or `STOPPED`, so deploy while no job run or session is active; the application stops by itself 15 minutes after its last job.
  If the update fails because the application is started, stop it (`aws emr-serverless stop-application --application-id <id>`) and deploy again.
- **Jobs add executors more slowly by default.**
  On `emr-spark-8.2.0` a job or session that does not set `spark.emr-serverless.scalingProfile` runs with the [`balanced` profile](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/scaling-profiles.html) instead of Spark's dynamic-allocation defaults: it waits longer between executor requests and aims for half the executors, so it can run longer and cost less.
  To keep the earlier behavior, set `spark.emr-serverless.scalingProfile=performance-optimized` for the job (`--conf` in `sparkSubmitParameters`, or `%%configure` in a notebook).

### Autopilot's DeepWiki companion is the official remote server

Since v9.6.0.

- **New `gco autopilot` sessions connect to `https://mcp.deepwiki.com/mcp`.**
  The `deepwiki` companion no longer launches the unofficial `mcp-deepwiki` npm package, which its author deprecated with no further security updates.
  It is DeepWiki's official server, reached over Streamable HTTP with no authentication, so the session's DeepWiki questions and repository names go to DeepWiki's service and nothing is installed with `npx`.
  The generated configs carry it as `"type": "http"` (Claude Code), `url =` (Codex) and `"type": "remote"` (OpenCode), and the companion keeps its `deepwiki` name, so sessions see the same server name.
- **Nothing to do for the session configs Autopilot writes.**
  They are regenerated on every launch, so the next session picks up the change; a resumed session also gets the new entry.
- **Your own MCP configs keep what you put in them.**
  If you copied the old `npx -y mcp-deepwiki@latest` entry into `~/.kiro/settings/mcp.json` or another client, replace it with the URL from [gco_mcp/README.md](../gco_mcp/README.md#recommended-companion-mcp-servers).
  A host without outbound HTTPS to `mcp.deepwiki.com` sees the companion fail to connect; the rest of the session is unaffected, and `--no-companions` leaves every companion out.

### kube-prometheus-stack 94 and the Prometheus Operator CRDs

Since v9.6.0.

With `cluster_observability.enabled` (the default), the `kube-prometheus-stack` chart moves from 92.17.0 to 94.3.0, and the next deploy upgrades the release in place in the `monitoring` namespace.

- **The helm installer upgrades the Prometheus Operator CRDs before the chart.**
  Helm installs a chart's `crds/` directory only on a first install, so until now a running deployment kept the CRDs of the chart it was first deployed with through every later chart bump.
  The installer now applies the ten CRD files of Prometheus Operator v0.95.2, the Operator release chart 94.3.0 ships, from the Operator's `v0.95.2` tag (the files the chart's upgrade notes apply), and checks each file's size, SHA-256 and `operator.prometheus.io/version` annotation.
  It applies them server-side with the `gco-helm-installer` field manager and `--force-conflicts`, taking over the fields Helm set on the first install, and waits until they report `Established`.
  Only then does it run `helm upgrade --install --skip-crds`, so Helm no longer touches the chart's `crds/`, and a new cluster gets its CRDs the same way.
  The files are part of the installer's image: the host that builds the image during the deploy downloads and checks them, from `github.com`, its release-asset storage and `raw.githubusercontent.com`, and the installer no longer downloads any CRD file at run time, neither these nor the Gateway API, load balancer controller, JobSet and Ray CRDs it applies.
  It still pulls each chart from its repository, and several of those are on GitHub.
  If a check or the apply fails, the chart's task fails before Helm runs and the state machine retries it; the release keeps running its earlier version meanwhile.
  Release validation now also requires `operator.prometheus.io/version: 0.95.2` and `Established=True` on all ten live CRDs.
- **Component versions.**
  Prometheus Operator and its config reloader v0.94.2 → v0.95.2, Prometheus v3.15.1 → v3.16.0, Alertmanager v0.34.2 → v0.35.1, Grafana 13.3.0 → 13.3.2 (dashboard sidecar 2.14.1 → 2.14.3), node-exporter 1.12.1 → 1.13.1 and kube-webhook-certgen 1.11.0 → 1.11.1; kube-state-metrics stays on 2.20.0, so the dashboards' `kube_*` series do not change.
- **Pods that restart once.**
  The operator Deployment, the Prometheus and Alertmanager StatefulSets (the operator rolls them onto the new images and keeps their volumes) and the node-exporter DaemonSet roll.
  Grafana restarts with the `Recreate` strategy GCO sets, so the UI is unavailable for the restart; its database and dashboards stay on its volume, and the chart keeps the admin password the `kube-prometheus-stack-grafana` Secret holds.
  node-exporter now runs with the chart's restrictive container security context (no privilege escalation, all capabilities dropped, `RuntimeDefault` seccomp) and 5-second probe timeouts; its host mounts and collectors are unchanged.
  Alertmanager no longer mounts a service account token: neither it nor its config reloader calls the Kubernetes API, and GCO adds no containers to its pods.
  The standalone admission webhook Deployment, the other component that drops its token, is not enabled in GCO.
- **Your own PrometheusRules, ServiceMonitors, PodMonitors, Probes and ScrapeConfigs need no change.**
  Every CRD keeps the same served and storage version (`v1`, and `v1alpha1` for AlertmanagerConfig, PrometheusAgent and ScrapeConfig), so stored objects are read as before.
  The v0.95 CRDs add fields (for example `extraScrapeMetrics`), and the Operator now rejects some AlertmanagerConfig objects it used to accept: PagerDuty keys that resolve to empty strings, duplicate time interval names, MS Teams v2 receivers without a webhook URL and Webex receivers without credentials ([v0.95.0 changes](https://github.com/prometheus-operator/prometheus-operator/releases/tag/v0.95.0)).
  If you create AlertmanagerConfig objects, check the operator's log after the deploy for rejected ones.
  The operator's ClusterRole gains `alertmanagerconfigs/status` and no longer grants `delete` on pods.
- **If another tool manages these CRDs,** for example a separate `prometheus-operator-crds` release or an Argo CD application, the installer's forced apply takes their fields back to v0.95.2 on every deploy; keep that tool on v0.95.2 or leave the CRDs to GCO.
- **Turning cluster observability off still leaves the CRDs in place.**
  `helm uninstall` removes the release and its Prometheus, Alertmanager and monitor objects, and the CRDs, with any custom resources of your own, stay as before.

### Kueue 0.21.0 and its stored-version check

Since v9.6.0.

The Kueue chart moves from 0.20.4 to 0.21.0, which removes the `v1beta1` API from Kueue's CRDs.
GCO's manifests and examples use `v1beta2` only, the manager configuration the chart renders with GCO's values is the same as 0.20.4's (`config.kueue.x-k8s.io/v1beta2`), and GCO sets none of the feature gates 0.21.0 removes.

- **The deploy checks the Kueue CRDs before it upgrades the chart.**
  The chart ships its CRDs as templates, so the upgrade updates them, and the API server rejects a CRD update while the CRD's `status.storedVersions` still lists a version the update leaves out.
  Before the upgrade, the helm installer reads `status.storedVersions` of every `kueue.x-k8s.io` CRD on the cluster, in one kubectl call.
  `v1beta2` has been Kueue's storage version since 0.16.0, and GCO has shipped Kueue 0.17.1 or later since its first public release, so on a cluster whose Kueue CRDs GCO created they list only `v1beta2` and nothing else happens.
- **CRDs that still list `v1beta1` are migrated first.**
  That is a cluster whose Kueue CRDs were created by Kueue 0.15 or earlier.
  For each such CRD the installer writes every object back unchanged through `v1beta2`, which makes the API server store it at `v1beta2`, and then sets `status.storedVersions` to `["v1beta2"]`.
  This is what Kueue's release notes ask for before the upgrade: upstream's `hack/migrate-to-v1beta2.sh` with `--patch-type=apiVersion`, then removing `v1beta1` from `storedVersions`.
  The objects' content does not change, and an object already stored at `v1beta2` is not written again.
  The running 0.20.4 controller converts the old objects, so it must be up; the deploy log names each CRD it migrates.
- **How long it takes.**
  kubectl sends one request per object, in calls of up to 100 objects of one namespace, and the step stops after 90 seconds so the chart upgrade keeps its full time in the same Lambda invocation.
  A CRD it finished keeps its trimmed `storedVersions`; a CRD it did not finish keeps `v1beta1` listed and is started over on the state machine's next attempt (up to four more).
  Workloads are usually the only large set; a cluster with more of them than one attempt gets through (several thousand) needs the manual migration below.
- **If the migration fails, the chart is not upgraded.**
  The deploy fails with `kueue stored-version migration did not finish, so the upgrade was not attempted`, naming each CRD and up to five object errors, and Kueue keeps running 0.20.4.
  An object the conversion webhook or a validating webhook rejects has to be fixed or deleted (`kubectl delete workload <name> -n <namespace>` for a finished Workload); then deploy again, and the step finishes what is left.
  To migrate by hand instead, run upstream's script from the 0.21.0 tag with `--kubectl-get-api-version=v1beta2` (0.20.x no longer serves `v1beta1`), check that it reports no failures, and remove `v1beta1` from each CRD it migrated: `kubectl patch crd <name> --subresource=status --type=merge -p '{"status":{"storedVersions":["v1beta2"]}}'`.
  `kubectl get crd -o custom-columns=NAME:.metadata.name,STORED:.status.storedVersions | grep kueue` shows what is left.

### Kubeflow Trainer 2.4.0

Since v9.6.0.

The `kubeflow-trainer` chart moves from 2.3.0 to 2.4.0, with the trainer controller on v2.4.0 and its bundled JobSet controller on v0.13.0 (was v0.12.0).
The next deploy upgrades the release in place and both controllers roll once.
The [v2.4.0 release notes](https://github.com/kubeflow/trainer/releases/tag/v2.4.0) list these changes for a running cluster:

- **Suspended MPI TrainJobs do not resume.**
  A TrainJob that uses the MPI plugin (DeepSpeed or MLX, for example), was created before the upgrade and is suspended at the time of it fails to resume, because v2.4.0 adds `PRTE_MCA_*` variables that cannot be applied to its existing JobSet.
  GCO ships only the `torch-distributed` runtime, which does not use MPI, so the TrainJobs GCO creates are not affected.
  If you added an MPI runtime of your own, let its TrainJobs finish before you deploy, or delete and recreate the suspended ones afterwards.
- **New TrainJobs on `torch-distributed` run PyTorch 2.15.0.**
  The runtime's image moves from `pytorch/pytorch:2.13.0-cuda13.0-cudnn9-runtime` to `2.15.0-cuda13.4-cudnn9-runtime`, the image the 2.4.0 runtime ships; a TrainJob that sets its own image keeps it.
- **Disabling the trainer still deletes its CRDs.**
  Upstream 2.4.0 keeps its CRDs on `helm uninstall` by default (`crds.keep`); GCO sets `crds.keep: false`, so turning `helm.kubeflow_trainer` off deletes the TrainJob, TrainingRuntime, ClusterTrainingRuntime and OptimizationJob CRDs, and every object of those kinds, as it did with 2.3.0.
- **The installer updates the JobSet CRD to v0.13.0.**
  The JobSet CRD ships in the subchart's `crds/` directory, which `helm upgrade` never updates, so a cluster first deployed with Trainer 2.3.0 still has the v0.12.0 CRD.
  Before the chart's Helm step, the next deploy applies the v0.13.0 CRD server-side, as the installer does for the Prometheus Operator CRDs, waits until it is Established, and then runs Helm with `--skip-crds`.
  The CRD keeps its one version, `v1alpha2`, so existing JobSets are not rewritten and need no migration.
  It adds the fields of three alpha features whose controller feature gates are off by default (`spec.scheduling`, `spec.activeDeadlineSeconds` with `status.startTime`, and `status.executionAttempts`) and the pod-template fields of newer Kubernetes releases; until the update, the API server silently dropped them from any JobSet that set them.
  It also rejects a negative `replicatedJobs[].replicas`, and its new CEL rules apply only to `spec.scheduling`.
  Release validation now fails while the live CRD's versions or schema differ from the v0.13.0 file's.
  Disabling the trainer still leaves the JobSet CRD in place, as before: `helm uninstall` removes the JobSet controller, and the JobSets of the deleted TrainJobs go with them.
  If your cluster runs its own JobSet and you set `jobset.install: false` for the chart, the installer leaves the JobSet CRD alone.

### AWS Load Balancer Controller 3.7.0

Since v9.6.0.

The `aws-load-balancer-controller` chart moves from 3.6.2 to 3.7.0, and the next deploy rolls the controller once onto `public.ecr.aws/eks/aws-load-balancer-controller:v3.7.0`.

- **The controller's IAM policy gains `ec2:ValidateSecurityGroupQuotasForInterface`.**
  Elastic Load Balancing now checks security group quotas while it creates a load balancer, and the [v3.7.0 release notes](https://github.com/kubernetes-sigs/aws-load-balancer-controller/releases/tag/v3.7.0) add the action to the controller's policy for load balancer creation and security group changes ([#4953](https://github.com/kubernetes-sigs/aws-load-balancer-controller/pull/4953)).
  GCO's `AwsLoadBalancerControllerPolicy` was still upstream's v3.4.2 `iam_policy.json` and is now v3.7.0's, which differs from it only by that action.
  The deploy updates the inline policy in place.
- **The Gateway CRDs move to v3.7.0 before the controller.**
  The helm installer applies the controller's `gateway-crds.yaml` from the v3.7.0 tag before it upgrades the chart; the only schema change is the NLB-only `clientCertificateIdentityFilters` field.
  The Gateway API standard CRDs stay at v1.6.0, which v3.7.0 is still built against.
- **The installer now updates the chart's TargetGroupBinding, IngressClassParams, ALBTargetControlConfig and GlobalAccelerator CRDs.**
  They ship in the chart's `crds/crds.yaml`, which Helm installs only once, so a running cluster still has the file of the chart its first deploy installed.
  Before the chart's Helm step, the next deploy applies chart 3.7.0's file server-side together with the Gateway CRDs, waits until its CRDs are Established, and runs Helm with `--skip-crds`; a new cluster gets them the same way.
  The apply updates each CRD in place and creates any that is missing; every chart GCO has pinned (3.4.2 onward) ships all four with the same versions, so none is missing and nothing is migrated.
  The update adds `GENEVE` to the TargetGroupBinding protocols and, where the chart was first installed at 3.5.0 or earlier (GCO releases before v8.11.0), the TargetGroupBinding field `spec.registerTargetsWithPodAvailabilityZone`; nothing GCO creates uses either.
  You no longer need to apply `crds.yaml` by hand.
  Release validation now fails while a live CRD's versions or schema differ from the 3.7.0 file's.
  Controller v3.7.0 runs its GlobalAccelerator controller and ALBTargetControlConfig agent only behind the `GlobalAcceleratorController` and `ALBTargetControlAgent` feature gates, which are off by default and GCO does not set.
- **ALB listeners with mutual TLS fail to reconcile on v3.7.0.**
  The controller fails to create or update an ALB mTLS listener when its enhanced default behavior is on, which it is by default for Gateway API load balancers; [v3.7.1](https://github.com/kubernetes-sigs/aws-load-balancer-controller/releases/tag/v3.7.1) fixes it ([#4981](https://github.com/kubernetes-sigs/aws-load-balancer-controller/pull/4981)).
  GCO's Gateway ALB uses no mutual TLS, so it is not affected.
  If you added an ALB listener with mutual authentication of your own, through a Gateway or through an Ingress with `EnhancedDefaultBehavior` on, stay on the earlier release until GCO pins chart 3.7.1; on 2026-12-01 the newest chart in the repository is 3.7.0. Chart 3.8.0 carries the fix ([AWS Load Balancer Controller 3.8.0](#aws-load-balancer-controller-380)).

### MLflow 3.18.0 and its database migration

Since v9.6.0.

With `cluster_observability.mlflow` on (the default), the MLflow chart and server move from 3.17.2 to 3.18.0 (`ghcr.io/mlflow/mlflow:v3.18.0-full`).
The tracking server restarts once, with the chart's `Recreate` strategy, so the UI and the API are unavailable until the new pod is ready.

- **The database is migrated on the first start, and 3.17.2 cannot open it afterwards.**
  3.18.0 adds three schema revisions, and its [release notes](https://github.com/mlflow/mlflow/releases/tag/v3.18.0) ask for `mlflow db upgrade` before the new server starts.
  The pod now runs that step first, in a new `mlflow-db-upgrade` init container, on the SQLite database in its `mlflow` claim; on a new claim it does nothing, and the server creates the database.
  Experiments, runs and their S3 artifacts are kept.
  Going back to 3.17.2 needs the database from before the migration, so snapshot the `mlflow` volume in `monitoring` first if you might roll back.
- **Client code of your own may need changes.**
  3.18.0's breaking changes reach the client: `search_logged_models` filters and sorts on a metric's highest step, then its latest timestamp, and `models:/` downloads no longer include `registered_model_meta`.

### Argo CD 3.6

Since v9.6.0.

With `helm.argocd` on, the `argo-cd` chart moves from 10.11.6 to 10.20.2, which runs Argo CD v3.6.3 instead of v3.5.6, and every Argo CD workload rolls once.
GCO sets none of the variables and options the [3.5 to 3.6 upgrade guide](https://argo-cd.readthedocs.io/en/stable/operator-manual/upgrading/3.5-3.6/) renames or changes, so its `charts.yaml` values keep their meaning.

- **The repo server and Redis run without a service account token.**
  Chart 10.20.0 sets `automountServiceAccountToken: false` on both pods and on the repo server's ServiceAccount, because neither calls the Kubernetes API ([argo-helm#4249](https://github.com/argoproj/argo-helm/pull/4249)).
  GCO adds nothing to them that does; a config management plugin sidecar of your own that calls the API needs `repoServer.automountServiceAccountToken: true` in the chart's values in `charts.yaml`.
- **The application controller gains a headless `argocd-application-controller` Service** for its StatefulSet, and mounts `argocd-tls-certs-cm` for an OTLP collector's CA ([argo-helm#4195](https://github.com/argoproj/argo-helm/pull/4195)).
- **Applications that sync with `ServerSideApply=true` now diff with Server-Side Diff,** a dry-run apply against the API server.
  Validating admission, GCO's own policies included, then runs at diff time, so a resource it rejects shows as a diff error before any sync.
  GCO's root Application does not set the option; to keep the earlier diff for an Application of your own, annotate it `argocd.argoproj.io/compare-options: ServerSideDiff=false`.
- **The repo server reads `ARGOCD_REPO_SERVER_OTLP_HEADERS`.**
  If you added `ARGOCD_REPO_OTLP_HEADERS` to it yourself, rename it; 3.6 no longer reads the old name.
  GCO configures no Argo CD tracing.

### KubeRay 1.8.0

Since v9.6.0.

The `kuberay-operator` chart and the operator move from 1.7.1 to 1.8.0, and the next deploy rolls the operator once.
The [v1.8.0 release notes](https://github.com/ray-project/kuberay/releases/tag/v1.8.0) list these changes for a running cluster:

- **The installer updates the Ray CRDs to 1.8.0.**
  The chart ships the RayCluster, RayJob, RayService and RayCronJob CRDs in its `crds/` directory, which `helm upgrade` does not update, so a running cluster still has the CRDs of the chart its first deploy installed.
  Before the chart's Helm step, the next deploy applies chart 1.8.0's four CRDs server-side, waits until they are Established, and runs Helm with `--skip-crds`; a new cluster gets them the same way.
  The apply updates each CRD in place and creates any that is missing; every chart GCO has pinned (1.6.1 onward) ships all four, each serving the same versions (`v1`, the storage version, and `v1alpha1` except for RayCronJob), so none is missing, existing objects are not rewritten and nothing is migrated.
  The update adds the fields 1.8.0 introduces, such as a RayCluster's `idleSuspend`, `idleTerminationOptions`, `labelRefs` and `scaleStrategy.scaleGate`; under the older CRDs `kubectl apply` rejected them as unknown fields and other clients' objects were stored without them.
  RayCronJob's `jobTemplate` now holds `metadata` and `spec` instead of a bare RayJob spec; the operator's RayCronJob controller stays off, because GCO does not turn on its `RayCronJob` feature gate.
  You no longer need to apply the CRDs by hand.
  Release validation now fails while a live Ray CRD's versions or schema differ from the 1.8.0 file's.
  Disabling KubeRay still leaves the CRDs and every Ray object in place, without an operator, as before.
- **A RayJob in `HTTPMode` fails when its job disappears from the head,** for example after the head pod is recreated, where 1.7 submitted it again.
  Set `backoffLimit` above zero to retry; the default `K8sJobMode` is unchanged.
- **Ray pods without `spec.authOptions.mode` get `RAY_AUTH_MODE=disabled`,** so clusters keep working on Ray 2.61, which turns token authentication on by default.
  A `RAY_AUTH_MODE` you set is kept.
- **The examples move to Ray 2.60.1** (`examples/ray-cluster.yaml` and [KUBERAY.md](KUBERAY.md), from 2.59.0); a running RayCluster keeps the image its spec names.

### Crossplane 2.5

Since v9.6.0.

With `helm.crossplane` on, Crossplane moves from v2.4.3 to v2.5.0, and the go-templating composition function from v0.13.2 to v0.13.3, which carries only Go and dependency security updates.
The deploy rolls Crossplane and the function once.
Crossplane migrates its stored CRD versions one minor release at a time, so update from a release that runs Crossplane 2.4, as v9.5.0 does.
The [v2.5.0 release notes](https://github.com/crossplane/crossplane/releases/tag/v2.5.0) list these changes for a running control plane:

- **`status.crossplane` is reserved on XRs.**
  Crossplane now records its own state there and replaces any `status.crossplane` that an XRD's schema declares.
  GCO's example XRD (`examples/crossplane-batch-api.yaml`) declares no status; move the status fields of XRDs of your own out of `status.crossplane` before you deploy.
- **A namespaced XR can no longer compose a cluster-scoped resource** by having its function set `metadata.namespace` on it ([#8050](https://github.com/crossplane/crossplane/pull/8050)).
