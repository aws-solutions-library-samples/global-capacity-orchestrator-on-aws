# Regional Shared Bucket

Reference for the always-on `Regional_Shared_Bucket` — the per-region S3
bucket each regional GCO cluster's job pods can read and write in their
own region, with no cross-region egress.

## Table of Contents

- [Overview](#overview)
- [Choosing between the two shared buckets](#choosing-between-the-two-shared-buckets)
- [Architecture](#architecture)
- [SSM Parameters](#ssm-parameters)
- [ConfigMap schema](#configmap-schema)
- [Consuming from job manifests](#consuming-from-job-manifests)
- [IAM grants](#iam-grants)
- [Reserved key prefixes](#reserved-key-prefixes)
- [Removal policy](#removal-policy)
- [Migration note for first deploy](#migration-note-for-first-deploy)

## Overview

`Regional_Shared_Bucket` is a customer-managed, KMS-encrypted S3 bucket
created once per region by `GCORegionalStack`. It is **always on** — there
is no `cdk.json` toggle and no feature flag that can suppress it, so every
region that has been deployed has exactly one. The bucket, its access-logs
bucket, and the `Regional_Shared_KMS_Key` that encrypts it are all owned by
the region's own `GCORegionalStack`; no other stack creates, destroys, or
mutates them.

Bucket name: CloudFormation-generated (`gco-<region>-regionalsharedbucket<hash>-<suffix>`).
S3 bucket names are a global namespace and a deleted name is not reliably reusable — a fixed name would also make the `retain` removal policy below collide with the next deployment — so the name is never reconstructed; resolve it from the SSM parameters or ConfigMap below ([ADR-0005](adr/0005-cloudformation-generated-s3-bucket-names.md)).

Every regional cluster automatically:

1. Provisions the bucket, its KMS key, and its access-logs bucket in the
   region being deployed.
2. Publishes the bucket's identity (name, ARN, home region) as three SSM
   parameters in that same region's parameter store.
3. Applies the `gco-regional-shared-bucket` ConfigMap into `gco-jobs`,
   `gco-system`, and `gco-inference`, exposing those values to pods.
4. Attaches an unconditional read/write IAM policy to the regional job-pod
   role so any Batch Job in `gco-jobs` can issue S3 API calls against the
   bucket without extra credentials.

The bucket is general purpose: any in-region workload may use it. The
platform writes under three prefixes of it, for the uploads of the
deprecated `gco inference populate-kv`, the Slurm accounting backups and the
HyperPod node lifecycle script; see
[Reserved key prefixes](#reserved-key-prefixes).

## Choosing between the two shared buckets

GCO ships two always-on buckets that job pods can write to. They differ
only in where they live, and that difference is the whole decision:

| | `Regional_Shared_Bucket` | `Cluster_Shared_Bucket` |
|---|---|---|
| Name | CloudFormation-generated, published at `/gco/regional-shared-bucket/name` | CloudFormation-generated, published at `/gco/cluster-shared-bucket/name` |
| Owning stack | `GCORegionalStack` (one per region) | `GCOGlobalStack` (exactly one) |
| Location | the cluster's **own** region | the global region (default `us-east-2`) |
| Region crossing | never | every call, unless the cluster happens to run in the global region |
| Reachable from other regions | no (one bucket per region) | yes — single central bucket |
| ConfigMap | `gco-regional-shared-bucket` | `gco-cluster-shared-bucket` |
| ConfigMap keys | `regionalBucketName` / `regionalBucketArn` / `regionalBucketRegion` | `sharedBucketName` / `sharedBucketArn` / `sharedBucketRegion` |
| Job-pod role access | RW, always | RW, always |

Rules of thumb:

- **Large, write-heavy, or latency-sensitive** — training checkpoints,
  model artifacts, intermediate shards: use `Regional_Shared_Bucket`. The
  writes stay in-region, so there is no per-GB transfer charge and no
  extra round-trip latency.
- **Needs to be readable from another region, or by SageMaker Studio** —
  control-plane handoffs, dataset manifests, analytics snapshots: use
  `Cluster_Shared_Bucket`. See
  [`docs/CLUSTER_SHARED_BUCKET.md`](CLUSTER_SHARED_BUCKET.md).
- **Both at once** is supported and is the reason the ConfigMap keys are
  named differently. A pod can `envFrom` both ConfigMaps and neither set of
  env vars clobbers the other, which gives you the common read-central,
  write-local shape.

Note that neither bucket is a data store of record — see
[Removal policy](#removal-policy).

## Architecture

```mermaid
graph TD
    subgraph Regional["regional region (e.g. us-east-1)"]
        RegionalStack["GCORegionalStack<br/>creates Regional_Shared_Bucket<br/>+ access-logs bucket<br/>+ Regional_Shared_KMS_Key<br/>attaches RW policy to job-pod role"]
        SSM["SSM parameters (same region)<br/>/gco/regional-shared-bucket/name<br/>/gco/regional-shared-bucket/arn<br/>/gco/regional-shared-bucket/region"]
        Bucket[("Regional_Shared_Bucket<br/>CloudFormation-generated name")]
        CM["ConfigMap<br/>gco-regional-shared-bucket<br/>in gco-jobs, gco-system, gco-inference"]
        Pod["Job pod in gco-jobs<br/>reads envFrom → regionalBucket* env vars<br/>issues S3 API calls in-region"]
        CLI["gco CLI (operator credentials)<br/>resolves the name from SSM"]

        RegionalStack --> Bucket
        RegionalStack --> SSM
        RegionalStack --> CM
        CM --> Pod
        Pod -. "S3 API (same region)" .-> Bucket
        SSM -. getParameter .-> CLI
        CLI -. "uploads, sync, inventory" .-> Bucket
    end

    subgraph OtherRegion["another regional region (e.g. us-west-2)"]
        OtherBucket[("its own<br/>Regional_Shared_Bucket")]
    end
```

Key points:

- Each region's `GCORegionalStack` is the sole owner of its own bucket.
  There is no cross-region reference and no shared ownership, so a region
  can be deployed or destroyed without touching another region's bucket.
- Unlike the cluster-shared bucket, the regional stack needs **no
  cross-region SSM read** to wire this up: the bucket is a local construct,
  so its name and ARN are ordinary CloudFormation references resolved at
  deploy time.
- There is no single "regional shared bucket" across the fleet. `N`
  deployed regions means `N` independent buckets with the same name shape.

## SSM Parameters

Three `ssm.StringParameter`s are published by each `GCORegionalStack` **in
its own region** under the `/gco/regional-shared-bucket/` namespace:

| Name | Type | Value |
|------|------|-------|
| `/gco/regional-shared-bucket/name` | `String` | Bucket name (CloudFormation-generated, e.g. `gco-us-east-1-regionalsharedbucket3ff19783-a1b2c3d4e5f6`) |
| `/gco/regional-shared-bucket/arn` | `String` | Bucket ARN (`arn:aws:s3:::<bucket name>`) |
| `/gco/regional-shared-bucket/region` | `String` | The bucket's home region (equal to the deploying region) |

These parameters are:

- **Published by** `GCORegionalStack._create_regional_shared_bucket`.
- **Read by** the `gco` CLI, with the operator's credentials:
  `gco models upload-regional`, `gco inference populate-kv` and the
  `gco storage` commands.
- Created once per region. Because the bucket is unconditional, they are
  always present once that region's stack is deployed.

The namespace comes from
`constants.regional_shared_ssm_parameter_prefix(project_name)`, which is
the single source of truth.

Read each parameter manually to confirm the plumbing is in place:

```bash
aws ssm get-parameter --name /gco/regional-shared-bucket/name   --region us-east-1
aws ssm get-parameter --name /gco/regional-shared-bucket/arn    --region us-east-1
aws ssm get-parameter --name /gco/regional-shared-bucket/region --region us-east-1
```

Pods do **not** need these parameters, and no in-cluster role carries an
`ssm:GetParameter` grant on them: pods read the ConfigMap instead.

## ConfigMap schema

Every regional cluster gets a `gco-regional-shared-bucket` ConfigMap
applied into three namespaces — `gco-jobs`, `gco-system`, and
`gco-inference` — by the `kubectl-applier-simple` Lambda during regional
deploy. The manifest source is
`lambda/kubectl-applier-simple/manifests/27-storage-regional-shared-bucket.yaml`;
the `{{REGIONAL_SHARED_BUCKET*}}` placeholders are resolved from the
stack's own constructs at deploy time.

Schema (copy from `kubectl get cm gco-regional-shared-bucket -n gco-jobs -oyaml`):

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: gco-regional-shared-bucket
  namespace: gco-jobs
data:
  regionalBucketName: "gco-us-east-1-regionalsharedbucket3ff19783-a1b2c3d4e5f6"
  regionalBucketArn: "arn:aws:s3:::gco-us-east-1-regionalsharedbucket3ff19783-a1b2c3d4e5f6"
  regionalBucketRegion: "us-east-1"
```

The **same ConfigMap is also applied** to `gco-system` (so GCO services
that need to read/write the bucket can do so using the same env-var
contract) and to `gco-inference` (so inference endpoints can access
regional artifacts using the same pattern). Only the `namespace` field
differs across the three copies; the three `data` keys are identical in
every namespace.

Exactly three keys, always:

| Key | Meaning |
|-----|---------|
| `regionalBucketName` | The bucket's `Name` for `boto3.client('s3').put_object(Bucket=..., Key=...)`. |
| `regionalBucketArn` | The bucket's ARN — useful for logging or building ARN-scoped IAM conditions. |
| `regionalBucketRegion` | The bucket's home region — always equal to the cluster's own region. |

Because the placeholders always resolve, this file is never gated out of
the applier. The applier skips manifests that still contain an unresolved
`{{UPPER_SNAKE}}` token after substitution, which is how optional features
(FSx, Valkey, Aurora) are pruned; this ConfigMap is never in that category.

## Consuming from job manifests

The standard way to consume the ConfigMap is `envFrom.configMapRef`,
which binds all three keys as env vars in the container:

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: my-checkpointer
  namespace: gco-jobs
spec:
  template:
    spec:
      serviceAccountName: gco-service-account
      automountServiceAccountToken: true
      containers:
      - name: trainer
        image: python:3.14.10-slim
        command: ["python", "-c", "import os; print(os.environ['regionalBucketName'])"]
        envFrom:
        - configMapRef:
            name: gco-regional-shared-bucket
      restartPolicy: Never
```

With `envFrom`, the pod's process sees `regionalBucketName`,
`regionalBucketArn`, and `regionalBucketRegion` as environment variables
with the exact ConfigMap key names (Kubernetes does not uppercase the
keys). Use `valueFrom.configMapKeyRef` if you need to rename them.

To read from the central bucket and write locally in the same pod, list
both ConfigMaps:

```yaml
        envFrom:
        - configMapRef:
            name: gco-cluster-shared-bucket   # sharedBucket*  — central, cross-region
        - configMapRef:
            name: gco-regional-shared-bucket  # regionalBucket* — local, same-region
```

The worked example that ships with the repo:

| Example | What it does |
|---------|--------------|
| [`examples/regional-shared-bucket-upload-job.yaml`](../examples/regional-shared-bucket-upload-job.yaml) | Minimal Batch Job that uploads a JSON blob to `s3://$regionalBucketName/uploads/<timestamp>.json`. No prerequisites. |

Submit it with:

```bash
gco jobs submit-direct examples/regional-shared-bucket-upload-job.yaml -r us-east-1
```

### Credentials

The pod needs no credential wiring beyond naming the service account.
`gco-service-account` in `gco-jobs` is annotated with
`eks.amazonaws.com/role-arn` for IRSA and additionally has an EKS Pod
Identity Association, so the AWS SDK finds credentials for the regional
job-pod role either way. The example sets
`automountServiceAccountToken: true` explicitly because the ServiceAccount
object itself defaults it to `false`.

## IAM grants

### Regional job-pod role — unconditional RW

Every `GCORegionalStack` attaches an inline IAM policy to the regional
job-pod role (the role used by `gco-service-account` in `gco-jobs` and
`gco-inference`) via
`_grant_regional_shared_bucket_to_service_account`. The policy has two
statements, both **always present** — the grant runs unconditionally as
part of provisioning the always-on bucket:

Statement 1 — S3 object access:

- `Action`: `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject`,
  `s3:ListBucket`, `s3:GetBucketLocation`.
- `Resource`: the `Regional_Shared_Bucket` ARN and `<arn>/*`.

Statement 2 — KMS access:

- `Action`: `kms:Decrypt`, `kms:Encrypt`, `kms:GenerateDataKey`,
  `kms:DescribeKey`.
- `Resource`: the literal `Regional_Shared_KMS_Key` ARN.

Because both resources are local constructs in the same stack, each ARN is
a concrete CloudFormation reference rather than a wildcard, so the role
gains access to precisely this bucket and this key. The only wildcard is
the `<arn>/*` object-key suffix within the single bucket. This is tighter
than the equivalent cluster-shared grant, which needs `Resource: "*"` on
its KMS statement (constrained by `kms:ViaService`) because the global key
ARN is not exported to the regional stack.

### The job-pod role's other buckets

The job-pod role reaches exactly three buckets: this region's
`Regional_Shared_Bucket` (above), the
[`Cluster_Shared_Bucket`](CLUSTER_SHARED_BUCKET.md#iam-grants) (read and
write), and the model weights bucket, read-only (`s3:GetObject`,
`s3:ListBucket`, and `kms:Decrypt` through S3 for that bucket alone), which
inference init containers pull weights from. The model bucket's
CloudFormation-generated name is read from `/<project>/model-bucket-name` in
the global region at deploy time. No statement names a bucket by prefix, so
the access-log, cost-report and analytics Studio buckets (and any bucket of
your own whose name starts with the project name) are out of the pods'
reach.

### HyperPod roles — the lifecycle script (HyperPod only)

When `hyperpod.enabled=true`, the regional stack's HyperPod cluster puts its
node lifecycle script under `hyperpod/lifecycle/` and grants two roles access:

- The cluster's execution role, which every HyperPod node runs as, may
  `s3:GetObject` under `<arn>/hyperpod/lifecycle/*`, `s3:ListBucket` on the
  bucket (without a prefix condition: HyperPod's own access check lists the
  bucket in a form such a condition denies), and `kms:Decrypt` on
  `Regional_Shared_KMS_Key`.
- The stack's shared custom-resource role, which writes the script on create
  and on every update and removes it on delete, may `s3:PutObject` and
  `s3:DeleteObject` on that one object key, and `kms:GenerateDataKey` and
  `kms:Decrypt` on the key.

### Bucket policy

The grants are **role-side**. `Regional_Shared_Bucket`'s bucket policy
contains no `Principal: "*"` Allow statement. It always holds an explicit
`Deny` on `aws:SecureTransport=false` under the SID `DenyInsecureTransport`
(belt-and-braces alongside `enforce_ssl=True`). With the default
`regional_shared_bucket.removal_policy` (`destroy`), CDK's
`auto_delete_objects` adds one Allow statement: the role of its
`Custom::S3AutoDeleteObjects` provider Lambda may `s3:List*`,
`s3:GetBucket*`, `s3:DeleteObject*` and `s3:PutBucketPolicy` on the bucket
and its objects, and the Lambda runs only when CloudFormation deletes the
bucket, to empty it first. With `retain` there is no such statement.

| Principal | Access | Gated on |
|-----------|--------|----------|
| Regional job-pod role (`gco-service-account` in `gco-jobs` and `gco-inference`) | RW on this region's bucket | Always |
| HyperPod execution role | Read under `hyperpod/lifecycle/`, list the bucket | `hyperpod.enabled=true` |
| The regional stack's custom-resource role | Writes and deletes the HyperPod lifecycle script | `hyperpod.enabled=true` |
| CDK's auto-delete-objects provider role | Lists and deletes every object and version when CloudFormation deletes the bucket | `regional_shared_bucket.removal_policy` is `destroy` (the default) |
| Other principals in the account | What their own IAM policies allow, as for the operator credentials `gco storage` and `aws s3` run with; the stacks grant them nothing | — |
| Principals in other accounts | None: neither the bucket policy nor the key policy names another account | — |

## Reserved key prefixes

The bucket is general purpose, but the platform writes under three prefixes.
Avoid them for your own objects:

| Prefix | Written by | Purpose | How long objects stay |
|--------|------------|---------|-----------------------|
| `mooncake-kv/<endpoint>/` | The deprecated `gco inference populate-kv` and MCP `populate_kv_cache` tool | Files uploaded for an inference endpoint's Mooncake cold tier, which is deprecated: nothing reads them, because the Mooncake store in the role pods has no S3 tier. The prefix constant is `MOONCAKE_COLD_TIER_KEY_PREFIX`. | No lifecycle rule expires them, and they stay after the endpoint is deleted, noncurrent versions included, until you delete them ([INFERENCE.md → Mooncake Cold Tier (Deprecated)](INFERENCE.md#mooncake-cold-tier-deprecated) has the commands). |
| `slurm/accounting-backups/<cluster>/` | The `slinky-slurm-accounting-backup` CronJob in `gco-jobs`, while [Slurm](SLURM_OPERATOR.md#accounting) runs its in-cluster accounting database with backups on | One compressed `mariadb-dump` of the accounting database per run. | The `ExpireSlurmAccountingBackups` lifecycle rule expires a dump after `helm.slurm.accounting.backup.retention_days` (30 by default) and deletes its noncurrent version one day later. The rule exists only while backups are on, so dumps written before they were turned off stay. |
| `hyperpod/lifecycle/` | The regional stack's custom resource for the Region's [HyperPod](HYPERPOD.md) cluster, while HyperPod is enabled there | `on_create.sh`, the node lifecycle script HyperPod copies onto every node. | Written again when the script changes, and deleted (a delete marker) when HyperPod is turned off or the stack is deleted; its earlier versions stay as noncurrent versions until someone deletes them. |

`gco storage s3-inventory` reports these prefixes as the bucket's
`reserved_prefixes`. `gco models upload-regional` and the MCP
`upload_to_regional_bucket` tool write under `uploads/` unless given another
prefix, and the example job writes there too, but nothing in the platform
reads `uploads/`: it holds your data and is not reserved.

## Removal policy

Teardown behavior is configurable through
`cdk.json::regional_shared_bucket.removal_policy`, covering
`Regional_Shared_Bucket`, its access-logs bucket, and
`Regional_Shared_KMS_Key` together (a retained bucket whose key was
scheduled for deletion would be undecryptable, so the three always share a
fate):

```json
{
  "regional_shared_bucket": {
    "removal_policy": "destroy"
  }
}
```

**`destroy` (the default).** `gco stacks destroy gco-<region>` empties and
deletes the bucket:

- `RemovalPolicy.DESTROY`
- `auto_delete_objects=True` (on the two S3 buckets)
- `pending_window=Duration.days(7)` (on the KMS key)

The KMS key enters a 7-day pending-delete window (the AWS minimum) and can
be recovered with `aws kms cancel-key-deletion` if the destroy was
accidental, but the bucket's own `RemovalPolicy.DESTROY` provides no grace
period — deleted objects are gone. This matches the posture of
`Cluster_Shared_Bucket` and stays the default so existing deployments'
teardown behavior (including deploy/destroy validation cycles) does not
change underneath them.

**`retain`.** The bucket, its access-logs bucket, and the KMS key all
survive `gco stacks destroy gco-<region>`:

- artifacts a job just produced outlive the region;
- all three resources become unmanaged by CloudFormation — they keep
  billing and must be deleted manually when genuinely done
  (`aws s3 rb --force`, `aws kms schedule-key-deletion`);
- a subsequent redeploy of the same region creates a **new, empty bucket**
  under a new CloudFormation-generated name; the SSM parameters and the
  ConfigMap then point at it, and the retained bucket stays under its old
  name until you copy its objects across and delete it. To keep data across
  `gco upgrade` without that step, use the Region's
  [persistent bucket](REGIONAL_PERSISTENT_BUCKET.md), which the upgrade
  leaves in place.

Apply a change with `gco stacks deploy gco-<region> -y` per region. An
invalid value fails synthesis; `gco storage s3-inventory` reports the
policy the next deploy will apply in its `removal_policy` field.

Practical consequences under `destroy`:

- **Do not treat this bucket as the durable home for a deliverable.** If a
  training run's checkpoints are the output you care about, copy them out
  before tearing the region down:

  ```bash
  gco storage sync regional-shared:<region> ./checkpoints --prefix <prefix>
  ```

  or flip the region to `retain` and redeploy before the destroy.
- The access-logs bucket carries lifecycle rules that expire logs after
  `s3_access_logs.retention_days` (default 90) and delete each expired log's
  noncurrent version one day later. It uses SSE-S3 rather than the KMS key,
  because S3 server access logging requires an SSE-S3 destination bucket.
- Versioning is enabled, which protects against accidental overwrite
  *within* the bucket's life, not against stack deletion. No lifecycle rule
  expires your objects or their noncurrent versions. The bucket's lifecycle
  aborts multipart uploads that have not completed 7 days after they started,
  and, while Slurm backs up an in-cluster accounting database, expires the
  dumps under `slurm/accounting-backups/`.

Nothing about a region's bucket is affected by destroying a different
region's stack.

## Migration note for first deploy

On first deploy of the ConfigMap on an existing cluster, the following
changes land. All are **additive** — no existing behavior changes, no data
migration is required, and no running jobs are affected.

Regional stacks:

- The `gco-regional-shared-bucket` ConfigMap is applied into `gco-jobs`,
  `gco-system`, and `gco-inference`. Existing ConfigMaps in those
  namespaces are unaffected.
- Three new `{{REGIONAL_SHARED_BUCKET*}}` entries appear in the
  kubectl-applier `ImageReplacements` property.

Unchanged by this addition:

- The bucket, its KMS key, its access-logs bucket, and the three SSM
  parameters already existed — they are provisioned unconditionally by
  `GCORegionalStack` and are not new.
- The job-pod role's RW grant already existed. **No IAM change is part of
  this addition**; pods could already write to the bucket, they just had no
  in-cluster way to learn its name.

Running jobs:

- Unaffected. Pods that do not reference `gco-regional-shared-bucket` via
  `envFrom` or `configMapKeyRef` see no change at all.

Data migration:

- **None required.**

Deploy order:

1. `gco stacks deploy gco-<region>` for each regional region — creates (or
   confirms) the bucket and applies the ConfigMap.

There is no dependency on `gco-global` for this bucket, unlike
`Cluster_Shared_Bucket`.
