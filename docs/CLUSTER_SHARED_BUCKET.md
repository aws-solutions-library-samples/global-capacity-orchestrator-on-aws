# Cluster Shared Bucket

Reference for the always-on `Cluster_Shared_Bucket` — the S3 bucket every
regional GCO cluster can read and write by default, regardless of whether
the analytics environment is enabled.

## Table of Contents

- [Overview](#overview)
- [Architecture](#architecture)
- [SSM Parameters](#ssm-parameters)
- [ConfigMap schema](#configmap-schema)
- [Consuming from job manifests](#consuming-from-job-manifests)
- [IAM grants](#iam-grants)
- [Reserved key prefixes](#reserved-key-prefixes)
- [Cross-region egress](#cross-region-egress)
- [Removal policy](#removal-policy)
- [Migration note for first deploy](#migration-note-for-first-deploy)

## Overview

`Cluster_Shared_Bucket` is a customer-managed, KMS-encrypted S3 bucket that
every regional GCO cluster's job-pod role can read and write. It is
**always on** — the bucket is not gated by any `cdk.json` toggle and is
present on every deploy of `gco-global`, regardless of whether the
analytics environment is enabled. The bucket, its access-logs bucket, and
the `Cluster_Shared_KMS_Key` that encrypts it are all owned by
`GCOGlobalStack`; no other stack creates, destroys, or mutates them. The
access-logs bucket uses SSE-S3 rather than the key, because S3 server access
logging requires an SSE-S3 destination bucket.

Objects and their noncurrent versions stay until someone deletes them: the
bucket's one lifecycle rule aborts multipart uploads that have not completed 7
days after they started. The access-logs bucket expires logs after
`s3_access_logs.retention_days` (default 90) and deletes each expired log's
noncurrent version one day later.

Bucket name: CloudFormation-generated (`gco-global-clustersharedbucket<hash>-<suffix>`).
S3 bucket names are a global namespace and a deleted name is not reliably reusable, so the name is never reconstructed — resolve it from the SSM parameters or ConfigMap below ([ADR-0005](adr/0005-cloudformation-generated-s3-bucket-names.md)).
Default global region: `us-east-2` (from `cdk.json::deployment_regions.global`).

Every regional cluster automatically:

1. Reads the bucket's identity (name, ARN, home region) from three SSM
   parameters published by `GCOGlobalStack` in the global region.
2. Applies the `gco-cluster-shared-bucket` ConfigMap into `gco-jobs`,
   `gco-system`, and `gco-inference`, exposing those values to pods.
3. Attaches an unconditional RW IAM policy to the regional job-pod role
   so any Batch Job in `gco-jobs` can issue S3 API calls against the
   bucket without extra credentials.

When `analytics_environment.enabled=true`, `GCOAnalyticsStack` additionally
grants the `SageMaker_Execution_Role` RW on the same bucket so Studio
notebook users can read cluster-produced artifacts directly. See
[`docs/ANALYTICS.md`](ANALYTICS.md) for the analytics-side consumer.

## Architecture

```mermaid
graph TD
    subgraph GlobalRegion["global region (default us-east-2)"]
        Global["GCOGlobalStack<br/>creates Cluster_Shared_Bucket<br/>+ access-logs bucket<br/>+ Cluster_Shared_KMS_Key"]
        SSM["SSM parameters<br/>/gco/cluster-shared-bucket/name<br/>/gco/cluster-shared-bucket/arn<br/>/gco/cluster-shared-bucket/region"]
        Bucket[("Cluster_Shared_Bucket<br/>gco-cluster-shared-&lt;acct&gt;-&lt;global-region&gt;")]
        Global --> SSM
        Global --> Bucket
    end

    subgraph Regional["regional region (e.g. us-east-1)"]
        RegionalStack["GCORegionalStack<br/>cr.AwsCustomResource reads SSM<br/>attaches RW policy to job-pod role"]
        CM["ConfigMap<br/>gco-cluster-shared-bucket<br/>in gco-jobs, gco-system, gco-inference"]
        Pod["Job pod in gco-jobs<br/>reads envFrom → sharedBucket* env vars<br/>issues S3 API calls to Cluster_Shared_Bucket"]
        RegionalStack --> CM
        CM --> Pod
    end

    subgraph AnalyticsRegion["api-gateway region (default us-east-2)"]
        Analytics["GCOAnalyticsStack (optional)<br/>cr.AwsCustomResource reads SSM<br/>grants SageMaker_Execution_Role RW"]
        Studio["SageMaker Studio notebook<br/>boto3 reads and writes Cluster_Shared_Bucket"]
        Analytics --> Studio
    end

    SSM -. cross-region getParameter .-> RegionalStack
    SSM -. cross-region getParameter<br/>only when analytics enabled .-> Analytics
    Pod -. S3 API<br/>may cross regions .-> Bucket
    Studio -. S3 API<br/>same region as bucket .-> Bucket
```

Key points:

- `GCOGlobalStack` is the sole owner. `Cluster_Shared_Bucket`,
  `Cluster_Shared_KMS_Key`, and the three SSM parameters are created
  unconditionally in `gco-global` and survive analytics toggle flips.
- Regional stacks consume the bucket via the SSM namespace
  (`cr.AwsCustomResource` with `service="SSM"`, `action="getParameter"`,
  `region=<global-region>`). This matches the cross-region SSM pattern
  already used for the [Global Accelerator](https://docs.aws.amazon.com/global-accelerator/latest/dg/what-is-global-accelerator.html) endpoint-group parameters.
- The analytics stack consumes the same SSM namespace only when
  enabled; the regional plumbing is unaffected by the toggle.

## SSM Parameters

Three `ssm.StringParameter`s are published by `GCOGlobalStack` in the
global region under the `/gco/cluster-shared-bucket/` namespace:

| Name | Type | Value |
|------|------|-------|
| `/gco/cluster-shared-bucket/name` | `String` | Bucket name (CloudFormation-generated, e.g. `gco-global-clustersharedbucket1a2b3c4d-x1y2z3w4v5u6`) |
| `/gco/cluster-shared-bucket/arn` | `String` | Bucket ARN (`arn:aws:s3:::<bucket name>`) |
| `/gco/cluster-shared-bucket/region` | `String` | The bucket's home region (same as `deployment_regions.global`, default `us-east-2`) |

These parameters are:

- **Published by** `GCOGlobalStack._publish_cluster_shared_bucket_ssm_params`.
- **Read by** every `GCORegionalStack` (unconditional) and
  `GCOAnalyticsStack` (when enabled) via `cr.AwsCustomResource`.
- Created exactly once in the global region — there are no regional
  copies. Regional stacks always issue a cross-region `GetParameter`
  targeting `deployment_regions.global`.

Read each parameter manually to confirm the plumbing is in place:

```bash
aws ssm get-parameter --name /gco/cluster-shared-bucket/name   --region us-east-2
aws ssm get-parameter --name /gco/cluster-shared-bucket/arn    --region us-east-2
aws ssm get-parameter --name /gco/cluster-shared-bucket/region --region us-east-2
```

`GCOGlobalStack` also emits four CloudFormation outputs for the same
values: `ClusterSharedBucketName`, `ClusterSharedBucketArn`,
`ClusterSharedBucketRegion`, and `ClusterSharedKmsKeyArn`.

## ConfigMap schema

Every regional cluster gets a `gco-cluster-shared-bucket` ConfigMap
applied into three namespaces — `gco-jobs`, `gco-system`, and
`gco-inference` — by the `kubectl-applier-simple` Lambda during regional
deploy. The manifest source is
`lambda/kubectl-applier-simple/manifests/22-storage-cluster-shared-bucket.yaml`;
the `{{CLUSTER_SHARED_BUCKET*}}` placeholders are resolved from SSM at
deploy time.

Schema (copy from `kubectl get cm gco-cluster-shared-bucket -n gco-jobs -oyaml`):

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: gco-cluster-shared-bucket
  namespace: gco-jobs
data:
  sharedBucketName: "gco-global-clustersharedbucket1a2b3c4d-x1y2z3w4v5u6"
  sharedBucketArn: "arn:aws:s3:::gco-global-clustersharedbucket1a2b3c4d-x1y2z3w4v5u6"
  sharedBucketRegion: "us-east-2"
```

The **same ConfigMap is also applied** to `gco-system` (so a GCO service
there finds the bucket through the same env-var contract; no `gco-system`
role has a grant on it today, see [IAM grants](#iam-grants)) and to
`gco-inference` (so inference endpoints can access shared artifacts using
the same pattern). Only the `namespace` field
differs across the three copies; the three `data` keys are identical in
every namespace.

Exactly three keys, always:

| Key | Meaning |
|-----|---------|
| `sharedBucketName` | The bucket's `Name` for `boto3.client('s3').get_object(Bucket=..., Key=...)`. |
| `sharedBucketArn` | The bucket's ARN — useful for logging or building ARN-scoped IAM conditions. |
| `sharedBucketRegion` | The bucket's home region — always equal to `deployment_regions.global`. |

## Consuming from job manifests

The standard way to consume the ConfigMap is `envFrom.configMapRef`,
which binds all three keys as env vars in the container:

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: my-uploader
  namespace: gco-jobs
spec:
  template:
    spec:
      serviceAccountName: gco-service-account
      containers:
      - name: uploader
        image: python:3.14.10-slim
        command: ["python", "-c", "import os; print(os.environ['sharedBucketName'])"]
        envFrom:
        - configMapRef:
            name: gco-cluster-shared-bucket
      restartPolicy: Never
```

With `envFrom`, the pod's process sees `sharedBucketName`,
`sharedBucketArn`, and `sharedBucketRegion` as environment variables
with the exact ConfigMap key names (Kubernetes does not uppercase the
keys). Use `valueFrom.configMapKeyRef` if you need to rename them.

Three worked examples ship with the repo:

| Example | What it does |
|---------|--------------|
| [`examples/cluster-shared-bucket-upload-job.yaml`](../examples/cluster-shared-bucket-upload-job.yaml) | Minimal Batch Job that uploads a JSON blob to `s3://$sharedBucketName/uploads/<timestamp>.json`. Works with `analytics_environment.enabled=false`. |
| [`examples/analytics-s3-upload-job.yaml`](../examples/analytics-s3-upload-job.yaml) | Publishes a CSV snapshot + schema manifest under `analytics-data/` so a SageMaker Studio notebook can read it. Identical ConfigMap wiring — differs only in intent. |
| [`examples/analytics-database-export-job.yaml`](../examples/analytics-database-export-job.yaml) | Exports Aurora [pgvector](https://github.com/pgvector/pgvector) rows to `s3://$sharedBucketName/analytics-data/vectors-export.csv`. Combines `envFrom` for the shared bucket with `configMapKeyRef` for the optional Aurora ConfigMap. |

Submit any of them with:

```bash
gco jobs submit-direct examples/cluster-shared-bucket-upload-job.yaml -r us-east-1
gco jobs submit-direct examples/analytics-s3-upload-job.yaml          -r us-east-1
gco jobs submit-direct examples/analytics-database-export-job.yaml    -r us-east-1
```

## IAM grants

The stacks grant access to the bucket in role policies.
The bucket policy denies every request that does not use TLS, and its only Allow statement is the one CDK adds for the role that empties the bucket when CloudFormation deletes it ([below](#removal-cdks-auto-delete-role)); it has no `Principal: "*"` Allow.
The key policy is CDK's default: it lets IAM policies in the account grant use of `Cluster_Shared_KMS_Key`, and names no service principal and no other account.
[Summary](#summary-of-grants) lists every principal.

### Regional job-pod role — unconditional RW

Every `GCORegionalStack` attaches an inline IAM policy to the regional
job-pod role (the role `gco-service-account` assumes in `gco-jobs` and
`gco-inference`, through IRSA or EKS Pod Identity).
The policy has two statements, both **always present** regardless of
`analytics_environment.enabled`:

Statement 1 — S3 object access:

- `Action`: `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject`,
  `s3:ListBucket`, `s3:GetBucketLocation`.
- `Resource`: the `Cluster_Shared_Bucket` ARN (from SSM) and
  `<arn>/*`.

Statement 2 — KMS access, scoped to S3:

- `Action`: `kms:Decrypt`, `kms:GenerateDataKey`.
- `Resource`: `"*"` — the key lives in the global region and this stack
  never learns its ARN, so the statement cannot name it.
- `Condition`: `StringEquals: { kms:ViaService:
  s3.<global-region>.amazonaws.com }` and `StringLike: {
  kms:EncryptionContext:aws:s3:arn: [<bucket arn>, <bucket arn>/*] }` —
  this is what actually scopes the grant: the key can be exercised only
  through S3 in the global region, never directly, and only for this
  bucket's objects (S3 sends the bucket ARN as the encryption context when
  the bucket uses an S3 Bucket Key, the object ARN otherwise).

The grant is **role-side**: both statements are in the role's policy,
not the bucket's.

### SageMaker execution role — conditional RW (analytics only)

When `analytics_environment.enabled=true`, `GCOAnalyticsStack` runs
`_grant_sagemaker_role_on_cluster_shared_bucket`, which resolves
`/gco/cluster-shared-bucket/arn` via `cr.AwsCustomResource` in the
global region, then attaches an inline policy to
`SageMaker_Execution_Role` with the **same two statements** as the
regional role's grant, including both KMS conditions (`kms:ViaService`
and `kms:EncryptionContext:aws:s3:arn`). This is a role-side grant; the
bucket policy is not modified.

When `analytics_environment.enabled=false`, the SageMaker role does
not exist and no grant is attached. The regional job-pod grants are
unaffected.

### MLflow artifact role — the artifact prefix (MLflow only)

When the [MLflow](MONITORING.md#mlflow-experiment-tracking) tracking server deploys on a regional cluster (`cluster_observability.mlflow.enabled` and `cluster_observability.enabled`, both on by default), `GCORegionalStack._create_mlflow_artifact_role` creates `MlflowArtifactRole`.
Only the `mlflow` service account in the `monitoring` namespace can assume it (IRSA, without EKS Pod Identity).
Its policy:

- `s3:GetObject`, `s3:PutObject` and `s3:DeleteObject` on `<arn>/mlflow-artifacts/*`: the artifacts of every Region's server, although each one writes under its own `mlflow-artifacts/<region>/`.
- `s3:ListBucket` on the bucket with the condition `StringLike: { s3:prefix: mlflow-artifacts/* }`, and `s3:GetBucketLocation` on the bucket.
- `kms:Decrypt` and `kms:GenerateDataKey` on `"*"` with the one condition `StringEquals: { kms:ViaService: s3.<global-region>.amazonaws.com }`. Unlike the job-pod role's, it has no `kms:EncryptionContext:aws:s3:arn` condition: what keeps it to this bucket is that the role's only S3 access is the artifact prefix.

### Vector-store ingest Lambda — corpus reads (vector store only)

When `vector_store.enabled=true`, `GCOGlobalStack._create_vector_ingest` gives the [ingest Lambda](../lambda/vector-ingest/README.md)'s execution role `s3:GetObject` on `<arn>/<vector_store.corpus_prefix>*` and `kms:Decrypt` on `Cluster_Shared_KMS_Key` (the role is in the key's own stack, so the statement names the key).
It cannot list, write or delete objects.

The same toggle adds CDK's bucket-notifications handler, a Lambda whose role may `s3:PutBucketNotification` on the bucket: it writes the event notification that invokes the ingest Lambda, and reads no object.

### Removal: CDK's auto-delete role

`auto_delete_objects=True` ([Removal policy](#removal-policy)) makes CDK add the bucket policy's Allow statement: the role of its `Custom::S3AutoDeleteObjects` provider Lambda may `s3:List*`, `s3:GetBucket*`, `s3:DeleteObject*` and `s3:PutBucketPolicy` on the bucket and its objects.
The Lambda runs when CloudFormation deletes the bucket, and deletes every object and object version first.

### Summary of grants

| Principal | Access | Gated on |
|-----------|--------|----------|
| Regional job-pod role (`gco-service-account` in `gco-jobs` and `gco-inference`) | RW on every object | Always |
| `SageMaker_Execution_Role` | RW on every object | `analytics_environment.enabled=true` |
| MLflow artifact role (`mlflow` in `monitoring`, one per Region) | RW under `mlflow-artifacts/` | MLflow on (`cluster_observability.mlflow.enabled` and `cluster_observability.enabled`, the default) |
| Vector-store ingest Lambda role | Read under `vector_store.corpus_prefix` | `vector_store.enabled=true` |
| CDK's bucket-notifications handler role | Writes the bucket's event notifications; no object access | `vector_store.enabled=true` |
| CDK's auto-delete-objects provider role | Lists and deletes every object and version when CloudFormation deletes the bucket | Always |
| Other principals in the account | What their own IAM policies allow, as for the operator credentials `gco vector ingest`, `gco storage` and `aws s3` run with; the stacks grant them nothing | — |
| Principals in other accounts | None: neither the bucket policy nor the key policy names another account | — |

No role of the GCO services in `gco-system` has a grant, although the ConfigMap is applied there too.

## Reserved key prefixes

The bucket is general purpose, but the platform writes under two prefixes.
Avoid them for your own objects:

| Prefix | Written by | Purpose | How long objects stay |
|--------|------------|---------|-----------------------|
| `mlflow-artifacts/<region>/` | Each Region's [MLflow](MONITORING.md#mlflow-experiment-tracking) tracking server, while `cluster_observability.mlflow.enabled` is on | Run artifacts the server stores for its clients. | No lifecycle rule expires them: they stay until someone deletes them, also after MLflow is turned off. |
| `vector-corpus/` | [`gco vector ingest`](CLI.md#vector-commands), while `vector_store.enabled` is on | Documents the vector-store ingest Lambda chunks and embeds. This is the default `vector_store.corpus_prefix`: with another value the Lambda watches, and `gco vector ingest` uploads under, that prefix instead, while `gco storage s3-inventory` still reports `vector-corpus/`. | No lifecycle rule expires them: they stay until someone deletes them. |

`gco storage s3-inventory` reports these prefixes as the bucket's
`reserved_prefixes`. The example jobs above write under `uploads/` and
`analytics-data/`, but nothing in the platform reads either prefix: they hold
your data and are not reserved.

## Cross-region egress

`Cluster_Shared_Bucket` lives in the **global region**
(`deployment_regions.global`, default `us-east-2`). Jobs run in the
region where you submit them — typically one of
`deployment_regions.regional` (default `us-east-1`). Unless the regional
region happens to equal the global region, **every S3 API call crosses
an AWS region boundary**.

What this means in practice:

- Object data that crosses the boundary is billed as inter-region
  data transfer, per GB, in both directions: a `GET`'s object on its
  way to the pod and a `PUT`'s object on its way to the bucket. `HEAD`
  and `LIST` move little data. AWS charges for inter-region transfer
  are small but non-zero; see
  [Amazon S3 pricing](https://aws.amazon.com/s3/pricing/) for the
  rates.
- API-call count, not bytes, drives most of the marginal cost for
  metadata-heavy workloads (many small files). Batch into fewer
  larger objects.
- Latency is higher than same-region S3 — typically tens of
  milliseconds extra per call.

Recommendations:

- **Small artifacts** (metadata, manifests, JSON summaries, notebook
  inputs): use `Cluster_Shared_Bucket`. The cross-region cost is
  negligible at single-digit MB per day.
- **Large regional data** (training checkpoints, shards, model
  weights staged for training jobs): keep it in-region. Either the
  always-on `Regional_Shared_Bucket` — same-region S3, exposed to pods
  by the `gco-regional-shared-bucket` ConfigMap, see
  [`docs/REGIONAL_SHARED_BUCKET.md`](REGIONAL_SHARED_BUCKET.md) — or
  each region's local EFS/FSx. Neither crosses the boundary.
- **Bulk uploads**: batch many small objects into one tarball or
  [Parquet](https://parquet.apache.org/docs/) file before uploading — one cross-region `PUT` is cheaper
  than thousands.
- **Choosing where a job runs**: `gco capacity recommend-region --data s3://BUCKET/PREFIX` (and `gco jobs submit-sqs --auto-region --data ...`) weighs what each Region would pay to pull that data, priced with the AWS Price List, against its capacity ([CLI.md → recommend-region](CLI.md#gco-capacity-recommend-region)).
  When the Region holding the data has no capacity yet, `gco capacity stay-or-move --data s3://BUCKET/PREFIX` prices waiting there against copying the data out, with the break-even wait ([CLI.md → stay-or-move](CLI.md#gco-capacity-stay-or-move)).
- **Multi-region read patterns**: if every region needs the same
  large dataset, copy it into each region's
  [persistent bucket](REGIONAL_PERSISTENT_BUCKET.md#datasets) with
  `gco datasets sync`, and keep `Cluster_Shared_Bucket` as the
  control-plane handoff. The sync copies server-side and
  incrementally, the copies survive `gco upgrade`, and a job finds
  its region's copy under `datasets/<name>/`
  ([CLI.md → Datasets Commands](CLI.md#datasets-commands)). It copies
  when you run it: for continuous copies, set up S3 Cross-Region
  Replication or a scheduled copy job, and point it at the persistent
  bucket too. The upgrade recreates the regional stack, and with it
  `Regional_Shared_Bucket` under a new name, so a replication rule or
  copy job that writes to that bucket has to be pointed at the new one
  after every upgrade.

The example manifests print `sharedBucketRegion` at startup so operators
can confirm the region-crossing behavior in practice.

## Removal policy

`Cluster_Shared_Bucket`, the `Cluster_Shared_Bucket` access-logs bucket,
and `Cluster_Shared_KMS_Key` all use:

- `RemovalPolicy.DESTROY`
- `auto_delete_objects=True` (on the two S3 buckets)
- `pending_window=Duration.days(7)` (on the KMS key)

This matches the iteration-loop posture of the rest of the analytics
feature — `cdk destroy gco-global` empties and deletes the buckets, and
the KMS key enters a 7-day pending-delete window (the AWS minimum).
During those 7 days the key can be cancelled with
`aws kms cancel-key-deletion` if a destroy was accidental, providing
the recovery grace period. The bucket's own `RemovalPolicy.DESTROY`
provides no grace period — deleted buckets are immediately unavailable.

This is the intended behavior per:

- "`Cluster_Shared_KMS_Key` uses `RemovalPolicy.DESTROY`
  with `pending_window=Duration.days(7)` and `enable_key_rotation=True`."
- "`Cluster_Shared_Bucket` uses `RemovalPolicy.DESTROY`
  with `auto_delete_objects=True`, `block_public_access=BLOCK_ALL`,
  `enforce_ssl=True`, `versioned=True`, and a dedicated access-logs
  bucket."

If you need to preserve bucket contents across `cdk destroy`, copy the
data out before destroying — there is no `retain` opt-in for the shared
bucket (unlike the per-user Studio EFS, which accepts
`analytics_environment.efs.removal_policy = "retain"`). Keeping the
posture uniform is deliberate: the bucket is a deployment artifact, not
a data store of record.

## Migration note for first deploy

On first deploy of this feature on an existing cluster, the following
changes land. All are **additive** — no existing behavior changes, no
data migration is required, and no running jobs are affected.

`gco-global`:

- A new `Cluster_Shared_Bucket` appears (CloudFormation-generated name, published at `/gco/cluster-shared-bucket/name`).
- A new access-logs bucket appears (also CloudFormation-generated,
  `gco-global-clustersharedaccesslogsbucket…`).
- A new `Cluster_Shared_KMS_Key` is created with rotation enabled.
- Three new SSM parameters are published under
  `/gco/cluster-shared-bucket/`.
- Four new CloudFormation outputs are emitted
  (`ClusterSharedBucketName`, `ClusterSharedBucketArn`,
  `ClusterSharedBucketRegion`, `ClusterSharedKmsKeyArn`).

Regional stacks:

- The `gco-cluster-shared-bucket` ConfigMap is applied into
  `gco-jobs`, `gco-system`, and `gco-inference`. Existing
  ConfigMaps in those namespaces are unaffected.
- A new inline IAM policy is attached to the regional job-pod role
  with the RW grant described in [IAM grants](#iam-grants). The
  existing [IRSA](https://docs.aws.amazon.com/eks/latest/userguide/iam-roles-for-service-accounts.html)/pod-identity setup is unchanged.
- A new cross-region `cr.AwsCustomResource` is created to read the
  three SSM parameters at deploy time; this adds a few seconds to
  `cdk deploy gco-<region>` but no runtime dependency.

Running jobs:

- Unaffected. The ConfigMap and IAM grant are new additions; they do
  not rename, remove, or rewrite any existing resources.
- Pods that do not reference `gco-cluster-shared-bucket` via
  `envFrom` or `configMapKeyRef` see no change at all.

Data migration:

- **None required.** The bucket is empty on first deploy. Operators
  do not need to copy, rename, or backfill anything.

Deploy order:

1. `gco stacks deploy gco-global` — provisions the bucket, KMS key,
   and SSM parameters.
2. `gco stacks deploy gco-<region>` for each regional region —
   attaches the ConfigMap and RW grant. The regional deploy will
   fail fast (before any kubectl apply) if step 1 was skipped,
   because the SSM `GetParameter` call returns `ParameterNotFound`.

No migration guide exists in this repo — no migration is required.
If you find yourself needing migration steps, something unexpected
happened; open an issue with the deploy logs attached.
