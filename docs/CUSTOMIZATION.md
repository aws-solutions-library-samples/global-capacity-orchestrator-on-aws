# Customization Guide

This guide shows you how to customize Global Capacity Orchestrator (GCO) for your specific needs.

## Table of Contents

- [Deployment Regions](#deployment-regions)
  - [Understanding Stack Regions](#understanding-stack-regions)
  - [Configuring Deployment Regions](#configuring-deployment-regions)
  - [Scaling to zero workload Regions](#scaling-to-zero-workload-regions)
  - [Environment Variables](#environment-variables)
- [Running Multiple Deployments in One Account and Region](#running-multiple-deployments-in-one-account-and-region)
  - [What project_name scopes](#what-project_name-scopes)
  - [project_name format](#project_name-format)
  - [Backward compatibility](#backward-compatibility)
- [Adding Regions](#adding-regions)
  - [1. Update CDK Configuration](#1-update-cdk-configuration)
  - [2. Deploy to New Region](#2-deploy-to-new-region)
  - [3. Verify Regional Routing](#3-verify-regional-routing)
  - [4. Run Existing Inference Endpoints in the New Region](#4-run-existing-inference-endpoints-in-the-new-region)
- [Removing a Region](#removing-a-region)
- [EKS Cluster Configuration](#eks-cluster-configuration)
  - [Endpoint Access Modes](#endpoint-access-modes)
  - [Configuring Endpoint Access](#configuring-endpoint-access)
  - [Developer Access Entries](#developer-access-entries)
  - [Job Submission with Private Endpoints](#job-submission-with-private-endpoints)
  - [Network Policy Enforcement](#network-policy-enforcement)
  - [VPC Endpoints](#vpc-endpoints)
  - [EKS Capabilities](#eks-capabilities)
- [Configuring GPU Nodepools](#configuring-gpu-nodepools)
  - [Which instance types can actually launch](#which-instance-types-can-actually-launch)
  - [Modify Instance Types](#modify-instance-types)
  - [Adjust GPU Limits](#adjust-gpu-limits)
  - [Configure Spot Instances](#configure-spot-instances)
  - [Add Taints for GPU Nodes](#add-taints-for-gpu-nodes)
  - [Fractional / Shared GPUs](#fractional--shared-gpus)
  - [Keep GPU Nodes Between Short Jobs](#keep-gpu-nodes-between-short-jobs)
- [Customizing Services](#customizing-services)
  - [Health Monitor](#health-monitor)
  - [Manifest Processor](#manifest-processor)
  - [Adjust Replica Counts](#adjust-replica-counts)
- [Security Policy Configuration](#security-policy-configuration)
  - [Security Policy Toggles](#security-policy-toggles)
  - [Image Sources and Accelerator Tolerations](#image-sources-and-accelerator-tolerations)
  - [Allowed Resource Kinds](#allowed-resource-kinds)
- [Adding Kubernetes Manifests](#adding-kubernetes-manifests)
  - [1. Create Your Manifest](#1-create-your-manifest)
  - [2. Add Image to CDK Stack](#2-add-image-to-cdk-stack)
  - [3. Rebuild Lambda Package](#3-rebuild-lambda-package)
  - [4. Deploy](#4-deploy)
- [Modifying Network Configuration](#modifying-network-configuration)
  - [Availability Zone coverage](#availability-zone-coverage)
  - [Change VPC CIDR](#change-vpc-cidr)
  - [Local Zone capacity](#local-zone-capacity)
  - [Add VPC Endpoints](#add-vpc-endpoints)
  - [Modify Security Groups](#modify-security-groups)
- [Adjusting Resource Limits](#adjusting-resource-limits)
  - [Pod Resource Requests/Limits](#pod-resource-requestslimits)
  - [nodepool Limits](#nodepool-limits)
  - [Lambda Configuration](#lambda-configuration)
- [Workload CloudWatch Metrics](#workload-cloudwatch-metrics)
- [CloudWatch Logs Retention](#cloudwatch-logs-retention)
- [Data Movement Check](#data-movement-check)
- [Helm Chart Configuration](#helm-chart-configuration)
  - [Get Volcano's docker.io images off the rate-limited path (ECR mirror)](#get-volcanos-dockerio-images-off-the-rate-limited-path-ecr-mirror)
- [ECR Image Replication](#ecr-image-replication)
  - [Image lifecycle policy](#image-lifecycle-policy)
- [Enabling Additional Features](#enabling-additional-features)
  - [Enable EKS Logging](#enable-eks-logging)
  - [Add CloudWatch Container Insights](#add-cloudwatch-container-insights)
  - [Load Balancer Configuration](#load-balancer-configuration)
  - [Add Prometheus Monitoring](#add-prometheus-monitoring)
  - [Historical Capacity Surface](#historical-capacity-surface)
  - [CloudFormation Drift Detection](#cloudformation-drift-detection)
  - [MCP Server Role](#mcp-server-role)
- [Cost Tracking Setup](#cost-tracking-setup)
- [Distributed Tracing](#distributed-tracing)
  - [Run-scoped tracing overrides](#run-scoped-tracing-overrides)
- [Run-scoped Enablement Overrides](#run-scoped-enablement-overrides)
  - [Run-scoped block overrides](#run-scoped-block-overrides)
- [S3 Buckets](#s3-buckets)
- [FSx for Lustre Configuration](#fsx-for-lustre-configuration)
  - [Lustre Version Compatibility](#lustre-version-compatibility)
  - [Enable FSx](#enable-fsx)
  - [Configure FSx Storage](#configure-fsx-storage)
  - [Link FSx to S3 with Data Repository Associations](#link-fsx-to-s3-with-data-repository-associations)
  - [Using FSx in Jobs](#using-fsx-in-jobs)
- [Configure Valkey Cache](#configure-valkey-cache)
  - [Using Valkey in Jobs](#using-valkey-in-jobs)
- [Configure Aurora pgvector](#configure-aurora-pgvector)
  - [Using Aurora pgvector in Jobs](#using-aurora-pgvector-in-jobs)
- [Configure AWS PCS](#configure-aws-pcs)
- [Configure SageMaker HyperPod](#configure-sagemaker-hyperpod)
- [Configure the Analytics Environment](#configure-the-analytics-environment)
- [Configure the Vector Store](#configure-the-vector-store)
  - [Vector store or Aurora pgvector?](#vector-store-or-aurora-pgvector)
  - [Using the Vector Store in Jobs](#using-the-vector-store-in-jobs)
  - [Corpus lifecycle and limits](#corpus-lifecycle-and-limits)
- [Configure Mission Memory](#configure-mission-memory)
- [Configure Mission Session Retention](#configure-mission-session-retention)
- [Infrastructure Version Constants](#infrastructure-version-constants)
- [Bedrock Model Selection](#bedrock-model-selection)
  - [Accepting the Anthropic first-time-use form](#accepting-the-anthropic-first-time-use-form)
  - [Choosing a different model](#choosing-a-different-model)
  - [What to check when choosing a model](#what-to-check-when-choosing-a-model)
  - [Staying current](#staying-current)
- [CDK-nag Compliance](#cdk-nag-compliance)
  - [Enabled Frameworks](#enabled-frameworks)
  - [Customizing Suppressions](#customizing-suppressions)
  - [Adding New Suppressions](#adding-new-suppressions)
  - [Disabling Compliance Checks](#disabling-compliance-checks)
- [How cdk.json Is Validated](#how-cdkjson-is-validated)
  - [Blocks and keys](#blocks-and-keys)
  - [Value checks](#value-checks)
  - [Boolean flags](#boolean-flags)
- [Configuration Best Practices](#configuration-best-practices)
  - [1. Use Configuration Files](#1-use-configuration-files)
  - [2. Environment-Specific Configuration](#2-environment-specific-configuration)
  - [3. Version Control](#3-version-control)
  - [4. Test in Development First](#4-test-in-development-first)
- [EFA (Elastic Fabric Adapter) Configuration](#efa-elastic-fabric-adapter-configuration)
  - [Disable EFA](#disable-efa)
  - [Mooncake Protocol and Device Selection](#mooncake-protocol-and-device-selection)
  - [Using EFA in Jobs](#using-efa-in-jobs)
  - [Supported Instance Types](#supported-instance-types)
  - [NIXL Support](#nixl-support)
- [AWS Trainium and Inferentia Configuration](#aws-trainium-and-inferentia-configuration)
  - [How It Works](#how-it-works)
  - [Supported Instance Types](#supported-instance-types-1)
  - [Using Neuron in Jobs](#using-neuron-in-jobs)
- [Troubleshooting Customizations](#troubleshooting-customizations)
  - [Changes Not Applied](#changes-not-applied)
  - [Image Build Failures](#image-build-failures)
  - [Manifest Application Failures](#manifest-application-failures)
- [Regional API Gateway (Aggregation Bridge and Direct Regional Access)](#regional-api-gateway-aggregation-bridge-and-direct-regional-access)
  - [Who May Call a Bridge](#who-may-call-a-bridge)
  - [How It Works](#how-it-works-1)
  - [Using Regional APIs](#using-regional-apis)
  - [Security Considerations](#security-considerations)
- [Backend TLS Certificates](#backend-tls-certificates)
- [API Gateway IP Address Type](#api-gateway-ip-address-type)
- [API Gateway TLS Security Policy](#api-gateway-tls-security-policy)
- [Queue Processor (SQS Consumer)](#queue-processor-sqs-consumer)
  - [Queue Processor Configuration](#configuration)
  - [Disabling the Built-In Consumer](#disabling-the-built-in-consumer)
  - [How It Works](#how-it-works-2)
  - [Security Parity with the REST Path](#security-parity-with-the-rest-path)
- [Cost Optimization](#cost-optimization)
  - [Spot vs On-Demand](#spot-vs-on-demand)
  - [Storage Costs](#storage-costs)
  - [Scale-to-Zero Savings](#scale-to-zero-savings)
  - [Sample Monthly Costs](#sample-monthly-costs)

## Deployment Regions

GCO deploys multiple stacks to configurable AWS Regions.
Every configured Region must expose CloudFormation in the installed AWS SDK, and all Regions in one deployment must belong to the same AWS partition.
There is no project-specific Region allowlist or count limit.

### Understanding Stack Regions

| Stack | Default Region | Purpose |
|-------|---------------|---------|
| `gco-global` | us-east-2 | Partition-wide state and SSM coordination; [Global Accelerator](https://docs.aws.amazon.com/global-accelerator/latest/dg/what-is-global-accelerator.html) in commercial `aws` only |
| `gco-api-gateway` | us-east-2 | Edge-optimized workload + aggregate API in `aws`; regional aggregate-only API elsewhere |
| `gco-regional-api-{region}` | workload Region | Aggregator bridge and region-pinned access; required workload ingress outside `aws` |
| `gco-monitoring` | us-east-2 | Cross-region CloudWatch dashboard and the control-plane alarms whose metrics are in its Region (each regional stack has its own, and so does a global or API Gateway stack in another Region) |
| `gco-analytics` | API Gateway region | Optional SageMaker Studio and [EMR Serverless](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/emr-serverless.html) environment |
| `gco-{region}` | (configurable) | Regional EKS clusters, internal ALBs, and workload infrastructure |

**Why separate regions?**

- Partition-wide API and state resources are kept separate from workload Regions
- Prevents resource conflicts and simplifies management
- In commercial `aws`, Global Accelerator and the edge-optimized API provide the global workload path; other partitions use regional IAM-authenticated workload APIs
- Allows workload regions to be added/removed without affecting global infrastructure

### Configuring Deployment Regions

Edit `cdk.json` to customize where each stack type deploys:

```json
{
  "context": {
    "deployment_regions": {
      "global": "us-east-2",
      "api_gateway": "us-east-2",
      "monitoring": "us-east-2",
      "regional": [
        "us-east-1",
        "us-west-2",
        "eu-west-1"
      ]
    }
  }
}
```

**Configuration Options:**

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `global` | string | `us-east-2` | Region for partition-wide state and SSM parameters; also homes Global Accelerator in `aws` |
| `api_gateway` | string | `us-east-2` | Region for API Gateway stack |
| `monitoring` | string | `us-east-2` | Region for Monitoring stack |
| `regional` | array | `["us-east-1"]` | Regions for EKS cluster deployment. May be empty (`[]`) for a control-plane-only deployment — see [Scaling to zero workload Regions](#scaling-to-zero-workload-regions) |

**Example: Deploy everything to us-west-2:**

```json
{
  "context": {
    "deployment_regions": {
      "global": "us-west-2",
      "api_gateway": "us-west-2",
      "monitoring": "us-west-2",
      "regional": ["us-west-2"]
    }
  }
}
```

**Example: Multi-region with EU compliance:**

```json
{
  "context": {
    "deployment_regions": {
      "global": "eu-west-1",
      "api_gateway": "eu-west-1",
      "monitoring": "eu-west-1",
      "regional": [
        "eu-west-1",
        "eu-central-1"
      ]
    }
  }
}
```

### Scaling to zero workload Regions

`regional` may be an empty list.
That is a **control-plane-only** topology: `gco stacks deploy-all` stands up (or leaves standing) only the global, API Gateway, and monitoring stacks, and every per-Region surface degrades cleanly —
the API Gateway's aggregator answers with empty results, the backend-TLS manager keeps the private root CA but issues no leaf certificates, ECR replication has no destinations, Global Accelerator has a listener with no endpoint groups, and the monitoring dashboard replaces its per-Region sections with a note.
Use it to park a deployment without paying for clusters, to hold the shared state (DynamoDB tables, the model and cluster-shared buckets, the image registry) while every workload Region is rebuilt, or as the intermediate state `gco upgrade` passes through (see [UPGRADING.md](UPGRADING.md)).

```bash
gco stacks destroy-all --keep-control-plane -y   # detach monitoring, destroy the regional API bridges and regional stacks
gco stacks regions remove us-east-1 -y           # config edits never destroy stacks; cdk.json now has "regional": []
gco stacks deploy-all -y                         # updates the three control-plane stacks in place for the empty topology

gco stacks regions add us-east-1 -y              # scale back up
gco stacks deploy-all -y                         # recreates gco-us-east-1 and its regional API bridge
```

Destroy before you edit the configuration: a base regional stack that is no longer in `cdk.json` is also no longer in the CDK app, so `gco stacks destroy gco-<region>` cannot find it (only orphaned regional API bridges are deleted directly).
`destroy-all --keep-control-plane` handles the order for you — it first updates the monitoring stack in place so it stops referencing the regional stacks (`--context gco:control-plane-only=true`, the run-scoped equivalent of an empty list),
then tears down the workload tier and leaves `<project>-global`, `<project>-api-gateway` and `<project>-monitoring` standing, skipping the sweeps that only make sense for a full teardown (backup-vault purge, traffic-dial parameter purge, bastion IAM retirement).

Two things do not survive a scale-to-zero: the data inside the destroyed regional stacks (EFS and FSx file systems, Valkey and Aurora instances, in-cluster volumes, the regional-shared bucket unless its removal policy is `retain`) and the "first workload Region" default that Region-scoped commands infer from `cdk.json` —
`gco stacks access` refuses to guess and says so, while `gco cluster …`, `gco storage sync regional-shared …` and similar commands fall back to the configured default Region (`--region` / `GCO_DEFAULT_REGION`), where nothing is deployed.
Back up regional data to the cluster-shared bucket first (`gco storage sync cluster-shared ./data --direction upload`); the control-plane stacks and everything in them are untouched.

### Environment Variables

The CLI also supports environment variables for region configuration:

```bash
# Override API Gateway region
export GCO_API_GATEWAY_REGION=us-west-2

# Override default region for CLI commands
export GCO_DEFAULT_REGION=us-west-2

# Override global region
export GCO_GLOBAL_REGION=us-west-2

# Override monitoring region
export GCO_MONITORING_REGION=us-west-2
```

**Configuration precedence (highest to lowest):**

1. Environment variables (`GCO_*`)
2. User config file (`~/.gco/config.yaml`)
3. Project config (`cdk.json`)
4. Default values

## Running Multiple Deployments in One Account and Region

`project_name` (in `cdk.json`) is the deployment's unique identifier. Every
physical resource name that must be unique per account+region — or globally —
is derived from it, so **changing `project_name` alone yields a fully isolated
deployment**. This lets you run two GCO deployments (for example `prod` and
`staging`, a blue/green pair, or per-team sandboxes) in the **same AWS account
and the same region(s)** without collisions.

```jsonc
// cdk.json — deployment A (the default)
{ "context": { "project_name": "gco", "deployment_regions": { "global": "us-east-2", "regional": ["us-east-1"] } } }

// cdk.json — deployment B, same account + same regions, no collision
{ "context": { "project_name": "gco-staging", "deployment_regions": { "global": "us-east-2", "regional": ["us-east-1"] } } }
```

Deploy each the usual way (`gco stacks deploy-all` or `cdk deploy --all`); the
two produce disjoint resource names and tear down independently
(`destroy-all` on one leaves the other intact).

> **One same-region caveat — ECR image replication.** Every *named* resource is
> project-scoped and coexists cleanly, but the ECR image-replication
> configuration created by the global stack is a per-account, per-region
> **singleton**: AWS allows only one `AWS::ECR::ReplicationConfiguration` per
> registry per region, and that resource owns every rule in it. Its create fails
> when the registry already has a rule, and an update writes GCO's rule over all
> of them. So `gco stacks deploy` refuses, with instructions, to deploy a global
> stack that would create the configuration over replication rules GCO did not
> create (another deployment's or your own), or change GCO's rule while such
> rules exist. Resolution: set `images.replication.enabled: false` on all but
> one same-region deployment (the others still get their own project-scoped
> `<project>/*` ECR repos — they just don't own that region's cross-region
> replication, and you can add a `<project>/` rule to the registry yourself),
> **or** give each deployment a different global region. Deployments in
> different regions never conflict: each region has its own replication
> configuration with a project-scoped `<project>/` filter. The configuration is
> retained when the global stack is deleted; `gco stacks destroy` and
> `destroy-all` then remove only this project's rule and keep every other rule.
> A plain `cdk deploy` skips these checks.

### What `project_name` scopes

Changing `project_name` re-scopes all of the following (shown for
`project_name = "acme"`):

| Resource | Name |
|---|---|
| CloudFormation stacks | `acme-global`, `acme-api-gateway`, `acme-<region>`, `acme-monitoring` |
| DynamoDB tables | `acme-jobs`, `acme-job-templates`, `acme-webhooks`, `acme-inference-endpoints`, … |
| Cluster-shared bucket SSM identity | `/acme/cluster-shared-bucket/*` (the bucket's own name is CloudFormation-generated, e.g. `acme-global-clustersharedbucket…`; see [ADR-0005](adr/0005-cloudformation-generated-s3-bucket-names.md)) |
| Regional-shared bucket SSM identity | `/acme/regional-shared-bucket/*` (bucket name CloudFormation-generated, `acme-<region>-regionalsharedbucket…`) |
| Cost report bucket SSM identity | `/acme/cost-report-bucket/*` (bucket name CloudFormation-generated, `acme-monitoring-costreportbucket…`) |
| SSM registry | `/acme/jobs-table-name`, `/acme/model-bucket-name`, `/acme/alb-hostname-<region>`, … |
| API Gateway auth secret | `acme/api-gateway-auth-token` |
| WAF WebACL + log groups | `acme-api-gateway-waf`, `/aws/apigateway/acme-global`, `aws-waf-logs-acme-api-gateway` |
| CloudFormation exports | `acme-global-api-endpoint`, `acme-auth-secret-arn`, `acme-waf-webacl-arn`, … |
| ECR image namespace | repos under `acme/*` (e.g. `acme/dockerhub/…`), ECR replication filter `acme/`, `gco images` / mirror namespace |
| Global Accelerator (`aws` only) | `acme-accelerator` (defaults to `<project>-accelerator` when `global_accelerator.name` is unset in `cdk.json`; a set name must be 1–64 letters, digits, periods or hyphens, not starting or ending with a period or hyphen) |
| API Gateway names | REST API `acme-global-api`, Studio Cognito authorizer `acme-studio-cognito-authorizer`, request validator `acme-studio-request-validator` |
| [Valkey](https://valkey.io/) cache (opt-in) | ElastiCache serverless cache `acme-<region>` |
| Analytics (opt-in) | Studio bucket `acme-analytics-studioonlybucket…` (CloudFormation-generated), SageMaker role `AmazonSageMaker-acme-analytics-exec-<region>`, Studio domain `acme-studio-<region>`, EMR app `acme-spark-<region>`, Cognito domain `acme-studio-<account>` |

The only names intentionally **not** re-scoped are in-cluster Kubernetes object
names (namespaces such as `gco-jobs` / `gco-system`, service accounts,
ConfigMaps): each deployment gets its own EKS cluster, so those live in
separate Kubernetes API servers and never collide across deployments.

Cost Explorer attribution is not scoped by `project_name` either:
`gco costs summary|regions|trend|forecast` filter on the `Project` tag from
`context.tags` (`GCO` in the committed `cdk.json`), so deployments that keep
the same value report each other's spend. Give each deployment its own
value, for example `"tags": {"Project": "GCO-staging"}`.

### `project_name` format

Because the value flows into S3 bucket names, the Cognito domain prefix and
the ECR repository namespace (all lowercase-only, length-limited), it is
validated at synth time and must match:

```text
^(?=.{2,31}$)[a-z][a-z0-9]*(?:-[a-z0-9]+)*$
```

That is: 2–31 characters, starting with a lowercase letter, then lowercase
letters and digits with single hyphens between them (e.g. `gco`, `gco-staging`,
`acme`, `team-b-prod`). Uppercase, underscores, dots, a leading digit, a
trailing hyphen, or two hyphens in a row are rejected up front with a clear
error rather than failing mid-deploy. Earlier releases accepted a trailing
hyphen and two hyphens in a row, but ECR refuses them in a repository path
(`gco-/...`, `a--b/...`): the global stack's `<project_name>/` image
replication rule, which exists whenever a workload Region differs from the
global Region, failed to deploy, and so did `gco images` and the Volcano image
mirror.

Leaving `project_name` out of `cdk.json` selects the default `gco`; the rest of
the file is validated the same way either way. An explicit value, including an
empty string, must match the pattern.

### Backward compatibility

The default `project_name` is `gco`, and every derived name renders
**byte-for-byte identical** to earlier releases for that default. Upgrading an
existing `gco` deployment therefore renames (and replaces) no resource — verify
with `cdk diff` before deploying. The per-`project_name` no-collision guarantee
and the `gco` backward-compat guarantee are both enforced in CI by
`tests/test_project_name_scoping.py` (see the `unit:cdk:project-name-scoping`
job).

> Tracking: this scoping was completed in
> [issue #139](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/issues/139).

## Adding Regions

### 1. Update CDK Configuration

Run `gco stacks regions add <region> -y`, which validates the Region and edits `cdk.json` for you, or edit `cdk.json` directly to add new regional deployments:

```json
{
  "context": {
    "deployment_regions": {
      "global": "us-east-2",
      "api_gateway": "us-east-2",
      "monitoring": "us-east-2",
      "regional": [
        "us-east-1",
        "us-west-2",
        "eu-west-1",
        "ap-southeast-1"
      ]
    }
  }
}
```

### 2. Deploy to New Region

CDK bootstrap runs automatically during deploy if the new region hasn't been bootstrapped yet. Just deploy:

```bash
gco stacks deploy-all -y
```

`deploy-all` creates the Region's regional stack and its regional API bridge, and updates the global stack (the Global Accelerator endpoint group), the API Gateway stack and the monitoring stack.
Deploying only `gco-<region>` skips the bridge and the monitoring update.
Expect 30–45 minutes for the EKS cluster, then 10–30 minutes while its add-ons converge (`gco stacks addons status -r <region>`).
Check the new Region's EC2 vCPU quotas for the instance families you plan to run there before you deploy.

If you prefer to bootstrap manually first:

```bash
gco stacks bootstrap -r ap-southeast-1
```

### 3. Verify Regional Routing

In the commercial `aws` partition, the new Region is automatically added to Global Accelerator and can be verified with:

```bash
aws globalaccelerator list-endpoint-groups \
  --listener-arn $(aws cloudformation describe-stacks \
    --stack-name gco-global \
    --query 'Stacks[0].Outputs[?OutputKey==`GlobalAcceleratorListenerArn`].OutputValue' \
    --output text)
```

In every other partition, no accelerator resources or outputs are created.
Verify the new `<project>-regional-api-<region>` stack and its `RegionalApiEndpoint` output instead; that IAM-authenticated bridge is the supported workload ingress.

`gco capacity traffic-dial show` also lists every Region's endpoint group with its endpoint health, so a healthy new Region shows `1/1 healthy`.

### 4. Run Existing Inference Endpoints in the New Region

An inference endpoint keeps the Region list it was deployed with, so the new Region does not run the endpoints you already have. Add it to each endpoint that should serve from there:

```bash
gco inference add-region my-llm ap-southeast-1
```

Endpoints you deploy from now on without `-r` target every deployed Region, the new one included.
See [Adding or Removing a Region on an Endpoint](INFERENCE.md#adding-or-removing-a-region-on-an-endpoint).

## Removing a Region

A workload Region cannot yet be retired on its own while the others keep running.
The monitoring stack and the Region's API bridge import values that the regional stack exports, so CloudFormation refuses to delete `<project>-<region>` while they still reference it, and once the Region leaves `cdk.json` the stack is no longer part of the CDK app, where `gco stacks destroy` cannot reach it.
Inference endpoints add a second constraint: an endpoint keeps every Region it ran in as cleanup history, and deleting it waits until each of those Regions confirms its resources are gone, so an endpoint that ran in a Region that no longer exists can never finish deleting.

Retire a Region through the [scale-to-zero](#scaling-to-zero-workload-regions) teardown, which rebuilds the Regions you keep:

1. Delete every inference endpoint that has run in the Region you are retiring, and wait until `gco inference list` no longer shows it.
2. Back up the data that lives in the regional stacks (EFS and FSx file systems, Valkey, Aurora, the regional-shared buckets), as described in [Scaling to zero workload Regions](#scaling-to-zero-workload-regions).
   The teardown removes it in every Region, not only the retired one.
   The retired Region's [persistent bucket](REGIONAL_PERSISTENT_BUCKET.md) survives the teardown, so copy out what you need from it and delete its stack before the Region leaves `cdk.json`: `gco stacks destroy <project>-<region>-persistent -y`.
3. Tear down the workload tier, remove the Region, and rebuild the rest:

```bash
gco stacks destroy-all --keep-control-plane -y
gco stacks regions remove us-west-2 -y
gco stacks deploy-all -y   # recreates the remaining Regions; restore their data and endpoints afterwards
```

If you already removed a deployed Region from `cdk.json`, add it back first (`gco stacks regions add <region> -y`) so the teardown can find its stacks.

## EKS Cluster Configuration

### Endpoint Access Modes

GCO supports two EKS API endpoint access modes:

| Mode | Security | kubectl Access | Job Submission |
|------|----------|----------------|----------------|
| `PRIVATE` (default) | Most secure | Requires VPN/bastion/SSM | Via API Gateway or SQS |
| `PUBLIC_AND_PRIVATE` | Less secure | Direct from allowlisted IPs, or SSM with `--via-ssm` | All methods |

On a `PUBLIC_AND_PRIVATE` cluster an explicit `--via-ssm <instance-id>` or
`--via-ssm auto` still tunnels to the private endpoint, so a network whose
egress IPs rotate outside `public_access_cidrs` does not need a wider allowlist.
See [Route selection](CLI.md#route-selection).

**Recommendation:** Use `PRIVATE` for production environments. Job submission works seamlessly via the API Gateway or SQS queues, which are the recommended patterns anyway.

### Configuring Endpoint Access

Edit `cdk.json` to change the endpoint access mode:

```json
{
  "context": {
    "eks_cluster": {
      "endpoint_access": "PRIVATE"
    }
  }
}
```

**Configuration Options:**

| Value | Description |
|-------|-------------|
| `PRIVATE` | EKS API only accessible from within VPC (default, most secure) |
| `PUBLIC_AND_PRIVATE` | EKS API accessible from internet and VPC |

**Example: Enable public access for development:**

```json
{
  "context": {
    "eks_cluster": {
      "endpoint_access": "PUBLIC_AND_PRIVATE",
      "public_access_cidrs": ["203.0.113.7/32"]
    }
  }
}
```

`public_access_cidrs` restricts who can reach the public endpoint. It is a
list of IPv4 CIDRs with an explicit prefix (`203.0.113.7/32`), even for one
entry; anything else fails `cdk synth`, and EKS takes no IPv6 entries on the
IPv4 clusters GCO creates. Leaving it
empty means `0.0.0.0/0` — synthesis prints a loud warning naming that exposure
rather than choosing it silently. Prefer the CLI, which refuses to widen
access without an explicit allowlist and records the change atomically:

```bash
gco stacks eks endpoint set PUBLIC_AND_PRIVATE --cidr 203.0.113.7/32
gco stacks eks endpoint set PRIVATE -y     # back to the production posture
```

After changing, redeploy the regional stacks:

```bash
gco stacks deploy gco-us-east-1 -y
```

Until the deploy, `gco stacks status gco-us-east-1 -r us-east-1` reports the
configured-vs-live endpoint as config drift.

### Developer Access Entries

Reachability is only one of **three independent layers** — the cluster
authenticates through [EKS access entries](https://docs.aws.amazon.com/eks/latest/userguide/access-entries.html),
and by default only the platform Lambda roles have one. A public endpoint or
an SSM tunnel without an access entry still fails with `Unauthorized`.

Two ways to grant a human principal access:

**One-shot, after deploy** (creates an access entry + associates the
cluster-admin policy for the caller):

```bash
gco stacks access -r us-east-1
```

**Declared at deploy time** in `cdk.json`, for grants that should survive
redeploys and be reviewable in config:

```json
{
  "context": {
    "eks_cluster": {
      "developer_access": [
        {"principal_arn": "arn:aws:iam::111122223333:role/DeveloperRole"},
        {
          "principal_arn": "arn:aws:iam::111122223333:user/alice",
          "scope": "namespace",
          "namespaces": ["gco-jobs", "gco-inference"]
        },
        {"principal_arn": "arn:aws:iam::111122223333:role/PlatformAdmin", "scope": "cluster"}
      ]
    }
  }
}
```

- The default (`scope: namespace`, `namespaces: ["gco-jobs"]`) grants
  `AmazonEKSEditPolicy` scoped to the job namespace — enough to submit and
  inspect jobs, deliberately not cluster-admin.
- `scope: cluster` grants `AmazonEKSClusterAdminPolicy` explicitly.
- An absent or empty list changes nothing; invalid entries fail synthesis
  loudly instead of silently granting nothing.

Diagnose which layer is actually failing (reachability, authentication,
authorization, or a stale kubeconfig context) with:

```bash
gco cluster doctor --region us-east-1
```

### Job Submission with Private Endpoints

With `PRIVATE` endpoint access (the default), you have several secure options for submitting jobs:

**1. SQS Submission (Recommended)**

Submit jobs to a regional SQS queue - the most reliable method for region targeting:

```bash
# Submit to specific region
gco jobs submit-sqs examples/simple-job.yaml --region us-east-1

# Auto-select optimal region based on capacity
gco jobs submit-sqs examples/simple-job.yaml --auto-region
```

**2. API Gateway Submission**

Submit via the IAM-authenticated API Gateway:

```bash
gco jobs submit examples/simple-job.yaml
```

**3. Direct kubectl Access (requires network access to VPC)**

For direct kubectl access with private endpoints, you need network connectivity to the VPC:

- **AWS SSM Session Manager**: Connect to a bastion host or directly to nodes
- **VPN**: Site-to-site or client VPN to the VPC
- **Bastion Host**: EC2 instance in the VPC with kubectl configured
- **AWS Cloud9**: IDE in the VPC with kubectl access

Being in the VPC is not enough on its own: the EKS cluster security group admits
HTTPS to the private endpoint only from itself, from GCO's own Lambdas and, with
HyperPod on, from its nodes; no rule admits the VPC CIDR. Attach the cluster
security group (the regional stack's `ClusterSecurityGroupId` output) to a bastion
or Cloud9 instance, or add the security group of your instance or Client VPN
endpoint to the cluster security group as an ingress source on 443. See
[ARCHITECTURE.md → Network Security](ARCHITECTURE.md#network-security) for every
client GCO itself runs.

The `gco cluster tunnel` command automates the SSM path end-to-end — it opens an
`AWS-StartPortForwardingSessionToRemoteHost` tunnel to the private API endpoint
and prints the `kubectl` flags to use with it. `--via-ssm auto` even provisions a
self-terminating ephemeral bastion for the session (no new security group, no
inbound ports) and tears it down on exit:

```bash
# Auto-provision an ephemeral bastion, tunnel to the private API, and hold it open:
gco cluster tunnel --region us-east-1 --via-ssm auto

# In another shell, kubectl through the tunnel:
kubectl --server https://127.0.0.1:8443 --tls-server-name <endpoint-host> apply -f job.yaml

# Prefer to run it yourself? Print the exact commands (no changes made):
gco cluster tunnel --region us-east-1 --print
```

Or do it manually against your own SSM-managed instance:

```bash
# Example: Using SSM to port-forward to the cluster
aws ssm start-session --target i-bastion-instance-id

# Then on the bastion:
aws eks update-kubeconfig --name gco-us-east-1 --region us-east-1
kubectl apply -f job.yaml
```

See [`docs/CLI.md`](CLI.md#gco-cluster-tunnel) for the full `gco cluster tunnel`
reference.

### Network Policy Enforcement

GCO ships Kubernetes NetworkPolicies for every namespace it owns (default-deny
ingress in `gco-system`, `gco-jobs` and `gco-inference`, per-service allow
rules, DNS + HTTPS egress; see
[Network Security](ARCHITECTURE.md#network-security)). On EKS Auto Mode those
objects are only enforced once the cluster's network policy
controller is switched on, which the regional stack does through the
`kube-system/amazon-vpc-cni` ConfigMap it applies
(`06-network-policy-controller.yaml`):

```json
"eks_cluster": {
  "network_policy_enforcement": true
}
```

| Setting | Default | Description |
|---|---|---|
| `network_policy_enforcement` | `true` | Literal JSON boolean. `false` keeps every NetworkPolicy object in place but stops enforcing them — an escape hatch, not a tuning knob: if a workload needs a path GCO does not ship, add a NetworkPolicy (they are additive) instead |

When you add an egress rule that must reach a Kubernetes Service through its
ClusterIP, remember how the VPC CNI enforces egress: the rule's `podSelector`
admits the selected pods' addresses, and the Service's ClusterIP is admitted
only when the Service's own `spec.selector` matches that `podSelector` (see
[Network Security](ARCHITECTURE.md#network-security)). Either select on a
label the Service selector carries, or admit the address range with an
`ipBlock`; a rule that names only the pods leaves connections to the Service
timing out while the pods themselves are healthy.

What the defaults allow is spelled out in the manifest header of
`lambda/kubectl-applier-simple/manifests/03-network-policies.yaml`. Job pods
in `gco-jobs` may reach each other on any port, resolve DNS, use HTTPS to any
destination, and reach the in-VPC ranges listed under `vpc_endpoint_cidrs` on
any port; nothing from another namespace may reach them. The kind CI job
enforces the same rules with Calico and probes both the allowed and the denied
paths, and the live release validation repeats those probes on a real cluster.

### VPC Endpoints

Each regional VPC gets the two free gateway endpoints by default; PrivateLink
interface endpoints are opt-in because they bill per AZ-hour:

```json
"vpc_endpoints": {
  "gateway": ["s3", "dynamodb"],
  "interface": []
}
```

| Setting | Default | Description |
|---|---|---|
| `gateway` | `["s3", "dynamodb"]` | Route-table endpoints attached to every subnet. S3 takes model, dataset, checkpoint, MLflow-artifact and cost-report traffic off the NAT gateways' per-GB metering and keeps it inside the VPC; DynamoDB helps single-region topologies. Free |
| `interface` | `[]` | PrivateLink endpoints, one ENI per AZ each, with private DNS and a security group admitting HTTPS from the VPC. Supported: `sts`, `ecr.api`, `ecr.dkr`, `logs`, `monitoring`, `sqs`, `ssm`, `secretsmanager`, `kms`, `eks`, `elasticfilesystem`, `bedrock-runtime`, `xray` (the API services' span export, see [Distributed Tracing](#distributed-tracing)). Unknown or duplicate names fail synthesis |

Endpoints change routing, not policy: NetworkPolicy egress rules allow HTTPS by
port, so job pods keep working whether S3 is reached through the gateway
endpoint or the NAT gateways. Calls to the global region (the job tables, the
cluster-shared bucket, the SSM registry) are cross-region and always leave
through the NAT gateways.

### EKS Capabilities

The AWS-managed [ACK](https://aws-controllers-k8s.github.io/docs/) and
[kro](https://kro.run/) installations EKS can attach to a cluster are two
opt-in knobs under `eks_capabilities`, both off by default because each bills
per capability-hour:

```json
"eks_capabilities": {
  "ack": {
    "enabled": true,
    "iam_policy_arns": ["arn:aws:iam::aws:policy/AmazonSQSFullAccess"]
  },
  "kro": {"enabled": true}
}
```

Each enabled type synthesizes one capability IAM role and one
`AWS::EKS::Capability` per selected regional cluster (`regions: []` means all
of them). The ACK role holds only the managed policies in `iam_policy_arns`
and may assume only the roles in `assume_role_arns` (ACK's IAM Role
Selectors); with both empty ACK can call no AWS API. kro needs no AWS
permissions; GCO grants it the RBAC to compose the tenant workload kinds in
`gco-jobs` and `gco-inference`. `gco stacks capabilities status` reports
configured-versus-live state. Every knob, the IAM grants and the operating
notes are in [EKS Capabilities](EKS_CAPABILITIES.md). Argo CD and Crossplane
are self-managed Helm charts instead; see
[Helm Chart Configuration](#helm-chart-configuration).

## Configuring GPU Nodepools

### Which instance types can actually launch

GCO's NodePools select by `eks.amazonaws.com/instance-family`, and the node
provisioning itself is done by EKS Auto Mode. Two consequences follow:

- **At any one time, only the instance types on the
  [EKS Auto Mode supported instance list](https://docs.aws.amazon.com/eks/latest/userguide/automode-learn-instances.html#auto-supported-instances)
  can launch.** A family that appears in a NodePool but is not yet supported by
  Auto Mode contributes no candidate instance types, so Karpenter picks from the
  supported families in the same pool. A workload that pins itself to an
  unsupported family (through a node selector or affinity on
  `eks.amazonaws.com/instance-family`) stays `Pending` until support arrives.
  `gco capacity check` tells you whether EC2 has the capacity; the Auto Mode
  list tells you whether Auto Mode will provision it.
- **GCO lists reviewed families ahead of Auto Mode support on purpose.** The
  shipped pools already name the newest generations (for example `g7` and
  `g7e` in the GPU and inference pools, `p7-rubin` in the EFA pools and `trn3`
  in the Neuron pool). The moment AWS adds one of them to the supported list, existing
  deployments start scheduling onto it — no GCO release, redeploy, or NodePool
  edit is needed. See [Adding a new instance type or family](MAINTENANCE.md#adding-a-new-instance-type-or-family)
  for how a family is reviewed into the catalog.

### Modify Instance Types

Edit `lambda/kubectl-applier-simple/manifests/40-nodepool-gpu-x86.yaml`:

```yaml
apiVersion: karpenter.sh/v1
kind: NodePool
metadata:
  name: gpu-x86-pool
spec:
  template:
    spec:
      requirements:
        - key: eks.amazonaws.com/instance-family
          operator: In
          values:
            - g5      # NVIDIA A10G GPUs
            - g4dn    # NVIDIA T4 GPUs
            - p3      # NVIDIA V100 GPUs (add this)
            - p4d     # NVIDIA A100 GPUs (add this)
        
        - key: eks.amazonaws.com/instance-size
          operator: In
          values:
            - xlarge
            - 2xlarge
            - 4xlarge  # Add larger sizes
```

### Adjust GPU Limits

```yaml
spec:
  limits:
    cpu: "1000"
    memory: 1000Gi
    nvidia.com/gpu: "50"  # Increase GPU limit
```

### Configure Spot Instances

```yaml
spec:
  disruption:
    consolidationPolicy: WhenEmptyOrUnderutilized
    consolidateAfter: 30s
  
  template:
    spec:
      requirements:
        - key: karpenter.sh/capacity-type
          operator: In
          values:
            - spot        # Enable spot instances
            - on-demand   # Keep on-demand as fallback
```

### Add Taints for GPU Nodes

```yaml
spec:
  template:
    spec:
      taints:
        - key: nvidia.com/gpu
          value: "true"
          effect: NoSchedule
```

Then use tolerations in your workloads:

```yaml
apiVersion: v1
kind: Pod
spec:
  tolerations:
    - key: nvidia.com/gpu
      operator: Equal
      value: "true"
      effect: NoSchedule
  nodeSelector:
    eks.amazonaws.com/instance-family: g5
```

### Fractional / Shared GPUs

GCO runs on [EKS Auto Mode](https://docs.aws.amazon.com/eks/latest/userguide/automode.html), which ships the NVIDIA driver **and** device plugin built into the node (the plugin is not visible as a DaemonSet).
GPU sharing via the device plugin's time-slicing ConfigMap is therefore not available: there is no cluster-managed device plugin to configure, and installing the community plugin alongside the built-in one does not work (it cannot initialize NVML on Auto Mode nodes and crash-loops).
For workloads that don't need a full dedicated GPU, use the fractional-GPU instance sizes already present in the default `gpu-x86-pool` (`g6f` / `gr6f` expose a slice of an L4 as a whole `nvidia.com/gpu` unit), or right-size onto the smallest suitable family (e.g. `g4dn.xlarge`).
Constrain placement with `eks.amazonaws.com/instance-family` node selectors as shown above.

### Keep GPU Nodes Between Short Jobs

`gpu-keep-warm-pool` offers the `gpu-x86-pool` families to Jobs submitted with
`--keep-warm`, and keeps each empty node for `gpu_keep_warm.window` (default
`10m`) so the next such Job reuses it without a new node or image pull:

```json
"gpu_keep_warm": {
  "window": "10m"
}
```

The window is a duration from `30s` to `24h`. When you change the pool's
instance families, keep them equal to `gpu-x86-pool`'s and to
`KEEP_WARM_INSTANCE_FAMILIES` in `gco/keep_warm.py`, which admission checks
node selectors against (tests hold the three together). See
[GPU_KEEP_WARM.md](GPU_KEEP_WARM.md) for the opt-in, the idle records on each
Job, and the cost of a waiting node.

## Customizing Services

### Health Monitor

#### Resource Thresholds

The health monitor compares cluster utilization against configurable thresholds in `cdk.json`. When any threshold is exceeded, the cluster reports as `unhealthy`.

```json
"resource_thresholds": {
  "cpu_threshold": 80,
  "memory_threshold": 80,
  "gpu_threshold": -1,
  "pending_pods_threshold": 10,
  "pending_requested_cpu_vcpus": 100,
  "pending_requested_memory_gb": 200,
  "pending_requested_gpus": -1
}
```

| Threshold | Shipped value | If omitted | Description |
|-----------|---------------|------------|-------------|
| `cpu_threshold` | 80 | required | CPU utilization % (0-100, or -1 to disable) |
| `memory_threshold` | 80 | required | Memory utilization % (0-100, or -1 to disable) |
| `gpu_threshold` | -1 | required | GPU utilization % (0-100, or -1 to disable) |
| `pending_pods_threshold` | 10 | 10 | Max pending pods before unhealthy (-1 to disable) |
| `pending_requested_cpu_vcpus` | 100 | 100 | Max vCPUs requested by pending pods (-1 to disable) |
| `pending_requested_memory_gb` | 200 | 200 | Max GB memory requested by pending pods (-1 to disable) |
| `pending_requested_gpus` | -1 | 8 | Max GPUs requested by pending pods (-1 to disable) |

The shipped value is what the committed `cdk.json` sets. A file that leaves a
`pending_*` key out gets the value in the "If omitted" column, which is also
what the health monitor uses without its environment variable; keep
`pending_requested_gpus` at `-1` to leave the pending-GPU check off.

Set a threshold to `-1` to disable that check entirely. GPU thresholds are disabled by default because inference endpoints naturally saturate GPU resources and should not trigger unhealthy status.

Utilization is measured against what the nodes report as allocatable, so it can
read above 100%: CPU and memory usage include the system-reserved share that
allocatable leaves out, and running pods can briefly hold more GPUs than the
nodes report while a device plugin restarts. A value above 100% is compared with
the threshold like any other. Active jobs are the Jobs in the job namespaces
(`allowed_namespaces`) with at least one pending or running pod.
Each reading lists the nodes and the pods that have not finished (phase neither `Succeeded` nor `Failed`), 500 at a time; no figure counts a finished pod.
Between pages it keeps only running totals and the UID of each active Job, so a reading holds one page of nodes or pods at a time, however large the cluster.

If a read fails (metrics-server, or any page of the node list or the pod list), the health
monitor keeps judging the last complete reading for up to 60 seconds and says so
in the status message. After that it reports the cluster unhealthy, naming the
read that failed; a failed read is never reported as healthy.

After changing thresholds, redeploy the regional stack:

```bash
gco stacks deploy gco-us-east-1 -y
```

#### Custom Health Checks

Edit `gco/services/health_monitor.py`:

```python
# Add custom health checks
@app.get("/healthz/custom")
async def custom_health_check():
    # Your custom logic
    return {"status": "healthy", "custom_metric": 42}
```

Rebuild and redeploy:

```bash
# Rebuild and deploy
gco stacks deploy-all -y
```

#### Global Accelerator Health Check

Global Accelerator uses HTTP health checks to determine if a region is healthy. The health check path is configured in `cdk.json`:

```json
"global_accelerator": {
  "health_check_path": "/api/v1/health",
  "health_check_interval": 30,
  "health_check_threshold": 3,
  "client_affinity": "NONE"
}
```

| Setting | Default | Description |
|---|---|---|
| `health_check_path` | `/api/v1/health` | HTTPS path GA uses to check ALB health. Must be one of the paths the services answer without authentication (`UNAUTHENTICATED_PATHS` in `gco/unauthenticated_paths.py`: `/api/v1/health`, `/healthz`, `/readyz`, `/metrics`), optionally with a query string; any other path fails at synth |
| `health_check_interval` | `30` | Seconds between health checks. The Global Accelerator API accepts only `10` or `30`; anything else fails at synth |
| `health_check_threshold` | `3` | Consecutive health checks (1-10) before an endpoint flips healthy/unhealthy |
| `client_affinity` | `NONE` | Listener client affinity. `NONE` spreads connections across endpoints for even load distribution; `SOURCE_IP` pins each client IP to the same endpoint for session stickiness |

The block merges over the shipped defaults, so a partial block keeps every
unspecified default. The legacy `health_check_grace_period` and
`health_check_timeout` keys are ignored, with a deprecation warning at synth:
Global Accelerator endpoint groups have no such settings (the keys were never
consumed). Remove them from existing configs.

The `/api/v1/health` endpoint returns 200 when the cluster is within resource thresholds and 503 when overloaded.
This enables intelligent routing — GA automatically routes traffic away from overloaded regions.

The health check path must be listed in `UNAUTHENTICATED_PATHS` in `gco/unauthenticated_paths.py` (which the auth middleware in `gco/services/auth_middleware.py` applies) so Global Accelerator can probe it without a per-request HMAC envelope.
Every other path answers the probe with an authentication error, which would mark every Region unhealthy, so the synth rejects it.
A CI test (`tests/test_health_check_coverage.py`) also checks the ALB target-group paths.

#### Client Affinity

Global Accelerator listeners support two client-affinity modes, controlled by the `client_affinity` knob under `global_accelerator` in `cdk.json`:

- `NONE` (default): GA may route each new connection to any healthy endpoint. This maximizes even load distribution across regions and is the right choice for stateless request/response traffic.
- `SOURCE_IP`: GA pins connections from the same source IP to the same endpoint group for as long as it stays healthy.
  Use this when a workload keeps per-client state on a single region (for example, sticky sessions).
  Note that affinity is broken when an endpoint becomes unhealthy or the endpoint set changes.

The value is validated at synth time — anything other than `NONE` or `SOURCE_IP` raises a `ConfigValidationError`.
See the [AWS Global Accelerator client affinity docs](https://docs.aws.amazon.com/global-accelerator/latest/dg/about-listeners.html#about-listeners-client-affinity) for details.

#### Traffic Dial Controller

Each regional endpoint group has a `TrafficDialPercentage` — the share of new
connections Global Accelerator admits to that region relative to optimal
routing, with the remainder redirected to the next-closest region. The
optional traffic-dial controller (an EventBridge-scheduled Lambda in the
global stack, commercial `aws` partition only) converges each region's dial
toward its cluster's `ClusterHealthy` signal, so a region whose GPU pools are
degraded sheds new traffic gradually instead of waiting for a binary
health-check failover:

```json
"global_accelerator": {
  "traffic_dial": {
    "enabled": false,
    "mode": "monitor",
    "interval_minutes": 5,
    "lookback_minutes": 15,
    "min_dial_percentage": 10,
    "max_step_percentage": 20,
    "full_health_percentage": 95
  }
}
```

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Deploy the controller (opt-in) |
| `mode` | `monitor` | `monitor` computes and publishes decisions (CloudWatch `GCO/TrafficDial` metrics plus the `/{project}/traffic-dial/state` SSM parameter) without touching Global Accelerator; `enforce` additionally applies them via `UpdateEndpointGroup`. Only `enforce` mode is granted that IAM action |
| `interval_minutes` | `5` | Controller run cadence (1-1440) |
| `lookback_minutes` | `15` | Health window averaged per region (1-1440) |
| `min_dial_percentage` | `10` | Floor a degraded region can be dialed down to (0-100) |
| `max_step_percentage` | `20` | Largest dial change one run may apply, in either direction (1-100) |
| `full_health_percentage` | `95` | Healthy percent at or above which a region is restored toward 100 (1-100) |

Safety rails: missing telemetry holds the current dial (an absent signal is
neither health nor degradation), a last-healthy-region guard never leaves
every endpoint group dialed below 100, cycles are skipped while the
accelerator is mid-deployment, and per-region manual overrides
(`gco capacity traffic-dial set` / `clear`) always win. Run the controller in
`monitor` mode first and watch the `GCO/TrafficDial` metrics before promoting
to `enforce`. Existing connections are never terminated by a dial change —
only new connections are steered.

The controller state and any manual overrides live as runtime SSM parameters
under `/{project}/traffic-dial` (written outside CloudFormation). A fully
successful `gco stacks destroy-all` purges that tree so a stale override
cannot silently pin a region's dial in the account's next deployment.

#### Inference Health Watchdog

The inference monitor tracks how long each endpoint has zero ready replicas.
Inference traffic uses the shared Gateway API route but terminates at the dedicated authenticated inference-proxy service, so an individual model does not own an ALB target group and the watchdog never changes shared ALB rules.

Configure in `cdk.json`:

```json
"inference_monitor": {
  "reconcile_interval": 15,
  "unhealthy_threshold_seconds": 300
}
```

| Setting | Default | Description |
|---|---|---|
| `reconcile_interval` | `15` | Seconds between reconciliation cycles |
| `unhealthy_threshold_seconds` | `300` | Seconds at zero ready replicas before the monitor emits an explicit degraded-state warning |

Before the threshold, the monitor records the start of the outage.
After the threshold, it logs that the authenticated inference proxy will return 503 until the model recovers.
When a replica becomes ready, the timer is cleared.
Reconciliation never creates endpoint-specific public routes.

#### Inference Proxy Autoscaling

Configure the shared inference data plane's HPA replica bounds and the
`api-tls-proxy` CPU request and HPA target in `cdk.json`:

```json
"inference_proxy": {
  "min_replicas": 3,
  "max_replicas": 10,
  "tls_proxy_cpu_request_millicores": 100,
  "tls_proxy_cpu_target_utilization_percentage": 70
}
```

| Setting | Default | Description |
|---|---|---|
| `min_replicas` | `3` | Exact integer from 1 through 50. HPA floor and the Deployment's create-time replica count; three keeps one pod per AZ in a three-AZ region |
| `max_replicas` | `10` | Exact integer from 1 through 100, at least `min_replicas`. HPA ceiling |
| `tls_proxy_cpu_request_millicores` | `100` | Exact integer from 1 through 250. CDK renders it as a Kubernetes CPU quantity such as `100m`; this request is the TLS sidecar HPA utilization denominator |
| `tls_proxy_cpu_target_utilization_percentage` | `70` | Exact integer from 1 through 100 used only by the `api-tls-proxy` CPU `ContainerResource` HPA signal |

The section is optional. Omission and JSON `null` use every default because AWS
CDK normalizes top-level `null` context values to omission; partial objects retain
the other defaults. Unknown keys, non-object non-null sections, booleans, floats,
strings, out-of-range values, and `max_replicas` below `min_replicas` fail
configuration validation. Redeploy the regional stack after changing a value.
This tuning does not change the inference application CPU or memory, the TLS
proxy CPU limit or memory profile, HPA scaling behavior, the
PodDisruptionBudget (always `maxUnavailable: 1`), or stream-drain settings.

#### ALB Architecture

GCO uses one internal application ALB per region, created by the AWS Load Balancer Controller from the `gco-system/gco-gateway` Gateway API resources.
The shared `HTTPRoute` sends health and control-plane traffic to their platform services and `/inference/*` to the dedicated inference proxy.
The proxy authenticates and validates an inference route before streaming from the selected endpoint's ClusterIP Service, so endpoint Deployments and Services do not create public or endpoint-specific routes.

The GA registration Lambda resolves the ALB from the Gateway status address (with an exact `gco.aws/gateway` + cluster ownership-tag fallback) and verifies its type (`application`) and scheme (`internal`) before publishing its hostname and registering it.
It also removes stale Global Accelerator endpoint attachments so only the current verified platform ALB remains registered.

### Manifest Processor

Edit `gco/services/manifest_processor.py`:

```python
# Add custom validation
def validate_manifest(manifest: dict) -> bool:
    # Your custom validation logic
    if "custom_field" not in manifest:
        raise ValueError("Missing custom_field")
    return True
```

#### Request Size and Central Queue Worker

The `manifest_processor` block also caps request bodies and tunes the worker
that starts Jobs from the global job queue (`gco queue submit`):

```json
"manifest_processor": {
  "max_request_body_bytes": 1048576,
  "central_queue_worker_enabled": true,
  "central_queue_poll_interval_seconds": 10,
  "central_queue_batch_size": 5,
  "central_queue_reconcile_limit": 100,
  "central_queue_lease_seconds": 300,
  "central_queue_lease_renewal_seconds": 60,
  "central_queue_record_retention_days": 90
}
```

| Setting | Default | Description |
|---|---|---|
| `max_request_body_bytes` | `1048576` (1 MiB) | Integer from 1 through 10485760 (10 MiB). The largest request body the manifest processor, the inference proxy and the inference streaming proxy Lambdas accept; a larger one is refused with HTTP 413 |
| `central_queue_worker_enabled` | `true` | JSON boolean. Every manifest-processor replica runs the worker, which claims the Region's queued Jobs and creates them in the cluster. `false` turns it off, so the Region no longer starts queued Jobs by itself |
| `central_queue_poll_interval_seconds` | `10` | 1-300. Seconds between worker passes |
| `central_queue_batch_size` | `5` | 1-20. Most queued Jobs one pass claims and creates |
| `central_queue_reconcile_limit` | `100` | 1-500. Most expired claims one pass returns to the queue, and most pending or running Jobs it checks to update their status |
| `central_queue_lease_seconds` | `300` | 30-3600. How long a claim lasts. A claim that is not renewed in time goes back to the queue for another replica |
| `central_queue_lease_renewal_seconds` | `60` | 1-300, and at most half of `central_queue_lease_seconds`. How often the worker renews its claim while it creates a Job |
| `central_queue_record_retention_days` | `90` | 1-3650. Days a finished job's queue record (succeeded, failed or cancelled) stays in the `<project>-jobs` table before DynamoDB's [time to live](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/TTL.html) deletes it. Queued and running records never expire. The record is also the job's idempotency record, so once it is gone the same `Idempotency-Key` submits a new job ([API](API.md#submit-to-queue)) |

A value outside these ranges fails `cdk synth`. Apply a change with
`gco stacks deploy-all -y`: the body cap also reaches the inference streaming
proxy Lambdas in the API Gateway stack and the regional API stacks.

Each finished queue record gets its expiry, the `ttl` attribute, when it finishes: its finish time plus `central_queue_record_retention_days` at the time.
A change applies to records that finish after the regional stacks are deployed; records that already have an expiry keep it.
Records that finished before a release that wrote expiries have none.
Each Region's queue worker gives its Region's records one, a bounded slice per pass (it reads at most 100 records and writes only those without an expiry): their finish time plus the retention, but never less than 7 days after the worker writes it, so an upgrade never deletes old history at once.
A Region with `central_queue_worker_enabled` set to `false` runs no worker, so its old records keep no expiry.
DynamoDB deletes an expired record within a few days of its expiry, and the record stays readable until then.

### Adjust Replica Counts

The two request-path services are sized from `cdk.json`; redeploy the regional
stack after changing a value.

Manifest processor — fixed replica count, application-container limits, and an
opt-in CPU autoscaler:

```json
"manifest_processor": {
  "replicas": 3,
  "resource_limits": {"cpu": "1000m", "memory": "2Gi"},
  "autoscaling": {
    "enabled": false,
    "max_replicas": 6,
    "cpu_target_utilization_percentage": 70
  }
}
```

| Setting | Default | Description |
|---|---|---|
| `replicas` | `3` | Positive integer. Deployment replica count, and the HPA floor when autoscaling is enabled |
| `resource_limits.cpu` / `.memory` | `1000m` / `2Gi` | Kubernetes quantities rendered verbatim into the `manifest-processor` container's `limits` (requests stay at the manifest's `500m` / `1Gi`, so limits below them are rejected by Kubernetes at apply time) |
| `autoscaling.enabled` | `false` | Installs `35-manifest-processor-hpa.yaml` and flips the Deployment's `gco.aws/hpa-controls-replicas` annotation to `"true"` so re-applies stop resetting the HPA's scale value. Turning it back off prunes the HPA |
| `autoscaling.max_replicas` | `6` | Exact integer from 1 through 100, at least `replicas` |
| `autoscaling.cpu_target_utilization_percentage` | `70` | Exact integer from 1 through 100, `ContainerResource` CPU utilization of the `manifest-processor` container |

Autoscaling is off by default on purpose: the API tier's handlers are dominated
by Kubernetes and DynamoDB round trips, so CPU tracks saturation only loosely,
and every replica also runs the central queue worker (safe, because job claims
are conditional DynamoDB writes, but scale-down churns in-flight leases). Turn it
on when measurements show the application container CPU-bound. The HPA scales up
by at most two pods per minute and down by one pod per two minutes after a
ten-minute stabilization window.

Inference proxy — HPA bounds live under `inference_proxy.min_replicas` /
`max_replicas`; see [Inference Proxy Autoscaling](#inference-proxy-autoscaling).

Health monitor, inference monitor, and cost monitor are control loops: extra
replicas buy availability (a hot standby behind a Kubernetes `Lease`, or a
second pod behind the ALB), not throughput, so their counts are fixed in the
manifests (`30-`, `32-`, `34-`) and there is no HPA for them by design.

## Security Policy Configuration

The shared `job_validation_policy` section in `cdk.json` includes a `manifest_security_policy` object, an `allowed_namespaces` list, and an `allowed_kinds` list that control which Kubernetes manifest patterns are accepted or rejected.
The stock namespace allowlist is only `gco-jobs`, matching the deployed namespace-scoped write Role; adding another namespace also requires an intentionally scoped Role/RoleBinding there.

This policy is enforced on **both** submission paths:

- the REST manifest processor (`POST /api/v1/manifests`)
- the SQS queue processor (`gco jobs submit-sqs`)

CDK wires the same configuration values into both services at deploy time, and both run the same admission code (`admit_manifest` in [`gco/job_admission.py`](../gco/job_admission.py)), so a single policy change applies uniformly and a manifest gets the same verdict and the same message on either path.
An attacker holding `sqs:SendMessage` on the job queue cannot use the SQS path to bypass the checks enforced by the REST path.

> **To read what a region actually enforces, don't read this file — ask the cluster.**
> `gco jobs policy --region <region>` (or `GET /api/v1/policy`) returns the deployed policy, plus the per-container ceilings (the namespace `LimitRange` for CPU and memory, the GPU cap admission policy for GPUs) and the namespace `ResourceQuota` that form the second and third admission layers.
> `cdk.json` is the *input* to a deploy: it drifts the moment a stack is deployed from a different checkout, and CDK adds the project's own ECR registries to `trusted_registries` at synth time, so the effective allowlist is always larger than what you see here.
> See [Reading the deployed validation policy](API.md#reading-the-deployed-validation-policy).

Policy values in `cdk.json` must be literal JSON booleans (`true` or `false`).
Nulls, strings, numbers, unknown policy fields, and malformed `require_accelerator_toleration` values are rejected before synthesis rather than being converted by truthiness.
At runtime, the generated `BLOCK_*`, `REQUIRE_ACCELERATOR_TOLERATION`, and `VALIDATION_ENABLED` variables accept explicit `true`/`false`, `1`/`0`, `yes`/`no`, or `on`/`off` spellings (case-insensitive); unset or blank variables retain their documented defaults.
Any other non-empty value, including a typo or unresolved placeholder, fails service startup instead of disabling a control.

### Security Policy Toggles

Each toggle controls a specific security check. Set a toggle to `false` to allow the corresponding pattern, or `true` to block it.

```json
"job_validation_policy": {
  "manifest_security_policy": {
    "block_privileged": true,
    "block_privilege_escalation": true,
    "block_host_network": true,
    "block_host_pid": true,
    "block_host_ipc": true,
    "block_host_path": true,
    "block_added_capabilities": true,
    "block_run_as_root": false
  }
}
```

| Toggle | Default | What It Controls |
|--------|---------|-----------------|
| `block_privileged` | `true` | Rejects containers with `securityContext.privileged: true` |
| `block_privilege_escalation` | `true` | Rejects containers with `allowPrivilegeEscalation: true` |
| `block_host_network` | `true` | Rejects pods with `hostNetwork: true` |
| `block_host_pid` | `true` | Rejects pods with `hostPID: true` |
| `block_host_ipc` | `true` | Rejects pods with `hostIPC: true` |
| `block_host_path` | `true` | Rejects pods with `hostPath` volumes |
| `block_added_capabilities` | `true` | Rejects containers with `capabilities.add` entries |
| `block_run_as_root` | `false` | Rejects containers or pods with `runAsUser: 0` |

`block_run_as_root` defaults to `false` because many GPU and ML container images require root. Enable it if your security posture requires non-root execution.

**Example: Allow runAsUser: 0**

Many GPU containers (NVIDIA CUDA, PyTorch) run as root by default. The default configuration already allows this (`block_run_as_root: false`). If you previously enabled it and need to revert:

```json
"manifest_security_policy": {
  "block_run_as_root": false
}
```

### Image Sources and Accelerator Tolerations

Three more `job_validation_policy` keys decide which images a manifest may run
and whether an accelerator request must tolerate its node taint:

```json
"job_validation_policy": {
  "trusted_registries": ["docker.io", "gcr.io", "quay.io", "registry.k8s.io", "k8s.gcr.io", "public.ecr.aws", "nvcr.io"],
  "trusted_dockerhub_orgs": ["nvidia", "pytorch", "rayproject", "tensorflow", "huggingface", "amazon", "bitnami", "vllm", "lmsysorg", "gco"],
  "require_accelerator_toleration": true
}
```

| Key | Default | What It Controls |
|-----|---------|-----------------|
| `trusted_registries` | the seven registries above | Registries whose images are accepted. An image whose first path segment has a dot or a colon (`nvcr.io/nvidia/pytorch`) must name one of them, or start with an entry that includes a path, such as `ghcr.io/my-org`. CDK adds the project's own ECR registry in the global Region and in every workload Region. Leaving the key out starts from the same seven (`DEFAULT_TRUSTED_REGISTRIES` in `gco/job_admission.py`); an empty list trusts only the project's ECR |
| `trusted_dockerhub_orgs` | the ten organizations above | Docker Hub organizations whose images (`pytorch/pytorch`) are accepted. An image without a `/`, an official Docker Hub image such as `python`, is always accepted. An absent or empty list means the default list, `DEFAULT_TRUSTED_DOCKERHUB_ORGS` in `gco/job_admission.py` |
| `require_accelerator_toleration` | `true` | Rejects a pod that requests `nvidia.com/gpu`, `aws.amazon.com/neuron` or `vpc.amazonaws.com/efa` without tolerating the matching node taint, because it would stay `Pending`. A Job routed to SageMaker HyperPod is held to the `gco.aws/hyperpod` taint instead ([HYPERPOD.md](HYPERPOD.md)). `false` skips the check |

`gco jobs policy --region <region>` shows the lists a Region enforces,
including the ECR registries CDK added.

### Allowed Resource Kinds

The `allowed_kinds` list controls which Kubernetes resource kinds can be submitted through the manifest processor. Manifests with a `kind` not in this list are rejected.

```json
"job_validation_policy": {
  "allowed_kinds": ["Job", "CronJob", "Deployment", "StatefulSet", "DaemonSet", "Service", "ConfigMap", "Pod", "TrainJob"]
}
```

The default list covers the most common workload and service types, plus the Kubeflow Trainer v2 `TrainJob` (pinned to `trainer.kubeflow.org/v1alpha1`; requires the `kubeflow_trainer` Helm chart, enabled by default).
Modify it to match your needs.

**Example: Restrict to only Jobs**

If your platform only runs batch workloads:

```json
"allowed_kinds": ["Job"]
```

All other kinds (Deployment, Service, etc.) will be rejected.

**Example: Add a custom kind like NetworkPolicy**

If you need users to submit NetworkPolicy resources:

```json
"allowed_kinds": ["Job", "CronJob", "Deployment", "StatefulSet", "DaemonSet", "Service", "ConfigMap", "Pod", "TrainJob", "NetworkPolicy"]
```

The list only decides what the processors accept. Creating the object also
needs a Kubernetes grant: `gco-manifest-processor-sa` holds create, get,
patch and delete in `gco-jobs` for the default kinds only
(`gco-manifest-processor-role` in
`lambda/kubectl-applier-simple/manifests/02-rbac.yaml`). For an added kind,
bind it to a Role of your own in each allowed namespace, for example one
granting `networking.k8s.io` `networkpolicies` the same verbs; without it the
create is refused with 403.

After changing any security policy or allowed_kinds settings, redeploy the regional stack:

> **Note:** These settings apply to the **manifest processor** and **queue processor** validation layers.
> They do not affect containers or resources created outside the job submission APIs (e.g., by platform operators via kubectl directly or by Helm charts).

```bash
gco stacks deploy gco-us-east-1 -y
```

## Adding Kubernetes Manifests

Manifests are applied in sorted filename order. The naming convention encodes both
the deployment phase and the resource group:

```text
NN-group-name.yaml      # Main pass (applied before Helm)
post-helm-name.yaml     # Post-Helm pass (applied after Helm installs CRDs)
```

**Number ranges:**

- `00-19` — Foundation & networking (namespaces, service accounts, RBAC, network policies)
- `20-29` — Storage (EFS, FSx, Valkey)
- `30-39` — System services (health-monitor, manifest-processor, inference-monitor)
- `40-49` — NodePools (GPU, [EFA](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/efa.html), Neuron, CPU)
- `50-59` — GPU observability and node health (DCGM exporter, the SageMaker HyperPod health-monitoring agent). No manifest installs an NVIDIA device plugin: EKS Auto Mode nodes ship one
- `post-helm-*` — Resources requiring Helm CRDs (Gateway API entrypoint, [KEDA](https://keda.sh/) ScaledJob, etc.)

**Optional features:** Files with unresolved uppercase `{{PLACEHOLDER}}` feature gates are skipped.
For shipped optional features, the applier also prunes an exact, audited list of resources previously owned by that feature.
It does not use broad label deletion, so unrelated resources are left untouched.
When adding a new optional platform feature, add its exact owned-resource inventory to the applier so disable-time convergence is explicit.

See `lambda/kubectl-applier-simple/manifests/README.md` for the full file listing.

### 1. Create Your Manifest

Create a new manifest named 33-my-service.yaml in the existing `lambda/kubectl-applier-simple/manifests/` directory:

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: my-service
  namespace: gco-system
spec:
  replicas: 3
  selector:
    matchLabels:
      app: my-service
  template:
    metadata:
      labels:
        app: my-service
    spec:
      serviceAccountName: gco-service-account
      containers:
        - name: my-service
          image: {{MY_SERVICE_IMAGE}}  # Placeholder for CDK
          ports:
            - containerPort: 8080
---
apiVersion: v1
kind: Service
metadata:
  name: my-service
  namespace: gco-system
spec:
  selector:
    app: my-service
  ports:
    - port: 80
      targetPort: 8080
```

### 2. Add Image to CDK Stack

Add the build recipe as a `FROM runtime AS my-service` stage of
`service_images/Dockerfile.service`, with a matching `image-my-service` dependency
group in `pyproject.toml` (see [`service_images/README.md`](../service_images/README.md)).
The stages are the catalog, so `gco/service_images.py` discovers it and the CI
container-scan matrix picks it up with no list to edit. Then build the image in
`gco/stacks/regional/images.py`, declare `my_service_image` with the other images on
`RegionalStackBase` (`gco/stacks/regional/base.py`), and add its placeholder in
`gco/stacks/regional/manifests.py`:

```python
# In _create_container_images (images.py). The helper builds the my-service stage
# of service_images/Dockerfile.service (--target my-service --build-arg
# SERVICE=my-service) from the repository root, and excludes the inputs no
# service image copies so an unrelated edit does not churn its asset hash.
self.my_service_image = self._service_image_asset("MyServiceImage", "my-service")

# In _apply_kubernetes_manifests (manifests.py), add to image_replacements
image_replacements = {
    "{{HEALTH_MONITOR_IMAGE}}": self.health_monitor_image.image_uri,
    "{{MANIFEST_PROCESSOR_IMAGE}}": self.manifest_processor_image.image_uri,
    "{{MY_SERVICE_IMAGE}}": self.my_service_image.image_uri,  # Add this
    ...
}
```

### 3. Rebuild Lambda Package

```bash
rm -rf lambda/kubectl-applier-simple-build
mkdir -p lambda/kubectl-applier-simple-build
cp lambda/kubectl-applier-simple/handler.py lambda/kubectl-applier-simple/eks_bearer_token.py \
  lambda/kubectl-applier-simple-build/
cp -r lambda/kubectl-applier-simple/manifests lambda/kubectl-applier-simple-build/
pip3 install kubernetes pyyaml urllib3 -t lambda/kubectl-applier-simple-build/
```

### 4. Deploy

```bash
gco stacks deploy-all -y
```

## Modifying Network Configuration

### Availability Zone coverage

Each regional VPC spans **every** Availability Zone in its region:
`gco/stacks/regional_stack.py` builds it from CDK's zone lookup for the account
and region, and each AZ gets one public and one private subnet (so a 6-AZ region
such as `us-east-1` yields 12 subnets). CDK can only enumerate a region's real AZ
list when the stack is environment-specific, so `app.py` sets each stack's
account from `CDK_DEFAULT_ACCOUNT` — which the CDK CLI populates automatically
from your active credentials at `gco stacks` / `cdk` time. The lookup also lists
the Local Zones and Wavelength Zones the account is opted in to;
`regular_availability_zones` (`gco/local_zones.py`) leaves them out, so opting in
never changes the VPC, and a Local Zone joins through [`local_zones`](#local-zone-capacity)
instead. To pin a fixed number of AZs, slice that list (for example `[:3]`).

### Change VPC CIDR

Edit `gco/stacks/regional_stack.py`:

```python
self.vpc = ec2.Vpc(
    self,
    "GCOVpc",
    vpc_name=f"{config.get_project_name()}-vpc-{region}",
    # every AZ in the region (slice the list to cap the AZ count)
    availability_zones=regular_availability_zones(self.availability_zones, region),
    ip_addresses=ec2.IpAddresses.cidr("10.1.0.0/16"),  # Custom CIDR
    nat_gateways=2,
    subnet_configuration=[
        ec2.SubnetConfiguration(
            name="PublicSubnet", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24
        ),
        ec2.SubnetConfiguration(
            name="PrivateSubnet",
            subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS,
            cidr_mask=22,  # Larger subnets for more IPs
        ),
    ],
)
```

### Local Zone capacity

`local_zones` adds opt-in capacity in AWS Local Zones to a Region's cluster
(off by default). Each zone needs its Region in `deployment_regions.regional`
and a CIDR for its subnet, a /17 to /28 inside `10.0.128.0/17`, the half of the
VPC's `10.0.0.0/16` its Availability Zone subnets never use:

```json
"local_zones": {
  "enabled": true,
  "zones": [
    {"zone": "us-west-2-lax-1a", "cidr": "10.0.240.0/20"}
  ]
}
```

Each zone gets a private subnet routed through the Region's NAT gateway, an
EKS Auto Mode NodeClass, and a CPU and an NVIDIA GPU NodePool whose nodes carry
the `gco.aws/local-zone=<zone>:NoSchedule` taint, so only work submitted with
`--local-zone` or `--allow-local-zones` runs there. The account must be opted in
to each zone's group, and Auto Mode only launches nodes in zones with gp3 EBS
volumes. `gco stacks local-zones check <zone>` asks EC2 whether a zone will
work, and `gco stacks local-zones add <zone>` runs the same checks, opts the
account in and writes the entry. With a custom VPC CIDR (above), keep each zone's CIDR inside it and move
`LOCAL_ZONE_SUBNET_RANGE` in `gco/local_zones.py` with it. See
[LOCAL_ZONES.md](LOCAL_ZONES.md) for the zones that work, the options, the
latency and the cost.

### Add VPC Endpoints

```python
# Add S3 endpoint
self.vpc.add_gateway_endpoint("S3Endpoint", service=ec2.GatewayVpcEndpointAwsService.S3)

# Add ECR endpoints
self.vpc.add_interface_endpoint("EcrEndpoint", service=ec2.InterfaceVpcEndpointAwsService.ECR)
```

### Modify Security Groups

The platform ALB and its security group are created by the AWS Load Balancer Controller from the `gco-system/gco-gateway` Gateway API resources; there is no `alb_security_group` CDK construct to edit in the regional stack.
Keep the platform Gateway internal (`LoadBalancerConfiguration.spec.scheme: internal`) and make network changes through the Gateway API configuration in `post-helm-gateway.yaml`, VPC routing, and Kubernetes NetworkPolicies.
After any change, verify that Global Accelerator health checks can still reach `/api/v1/health` and that direct unsigned backend requests remain rejected.

## Adjusting Resource Limits

### Pod Resource Requests/Limits

Edit deployment manifests:

```yaml
spec:
  containers:
    - name: health-monitor
      resources:
        requests:
          cpu: "500m"      # Increase from 100m
          memory: "512Mi"  # Increase from 128Mi
        limits:
          cpu: "2000m"     # Increase from 500m
          memory: "2Gi"    # Increase from 512Mi
```

### nodepool Limits

Edit nodepool manifests:

```yaml
spec:
  limits:
    cpu: "2000"      # Total CPUs across all nodes
    memory: 2000Gi   # Total memory
```

### Lambda Configuration

The kubectl-applier Lambda (`KubectlApplierFunction` in
`gco/stacks/regional/manifests.py`) already runs with Lambda's maximum timeout of
15 minutes, so its timeout cannot be raised. Its memory (512 MB) can, which also
gives it more CPU:

```python
self.kubectl_lambda = lambda_.Function(
    self,
    "KubectlApplierFunction",
    ...
    timeout=Duration.minutes(15),  # already Lambda's maximum
    memory_size=1024,              # raised from 512
    ...
)
```

## Workload CloudWatch Metrics

Job and inference pods run as `gco-service-account` (the shared Pod Identity
role — the only identity with read/write on the regional shared bucket and
its KMS key). That role may publish CloudWatch metrics with
`cloudwatch:PutMetricData`, scoped by an IAM condition to exactly one
namespace:

```json
{
  "workload_metrics": {
    "cloudwatch_namespace": "GCO/Workloads"
  }
}
```

- The default is the GCO-owned `GCO/Workloads` namespace. Point it at your
  own namespace if your training code already emits somewhere specific
  (for example `Acme/Training`).
- The grant is namespace-conditioned, not resource-scoped —
  `PutMetricData` does not support resource-level permissions, so the
  `cloudwatch:namespace` condition carries the whole restriction. Pods
  cannot write to any other namespace, including the `GCO/*` platform
  namespaces used by the health monitor and manifest processor.
- Apply with `gco stacks deploy <project>-<region> -y` per regional stack.

From a training pod, publishing works with the standard SDK call:

```python
import boto3

boto3.client("cloudwatch").put_metric_data(
    Namespace="GCO/Workloads",
    MetricData=[{"MetricName": "loss", "Value": 0.42}],
)
```

## CloudWatch Logs Retention

AWS services create some CloudWatch Logs log groups for GCO's resources on their own, outside CloudFormation, and with no retention policy, so CloudWatch would keep their events forever.
The `cloudwatch_logs` block sets the retention every stack gives these groups:

```json
{
  "cloudwatch_logs": {
    "retention_days": 30
  }
}
```

| Key | Default | Description |
|-----|---------|-------------|
| `cloudwatch_logs.retention_days` | `30`, also when the block is absent | Days CloudWatch Logs keeps the events of the groups below. One of the periods CloudWatch Logs accepts: 1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288 or 3653. Any other value fails the synth |

| Log group | Created by | Stack |
|-----------|------------|-------|
| `/aws/lambda/<function>` | Lambda, for each function that does not log to a group of its own, including the functions aws-cdk-lib creates for custom resources | Every stack |
| `/aws/eks/<project>-<region>/cluster` | EKS, for the control-plane logs | Regional |
| `/aws/containerinsights/<project>-<region>/application`, `dataplane`, `host` and `performance` | The CloudWatch Observability add-on | Regional |
| `API-Gateway-Execution-Logs_<api id>/prod` | API Gateway, for the execution logs of the global API and of each regional API bridge | API Gateway and regional API |
| `/aws/sagemaker/Clusters/<name>/<cluster id>` | SageMaker HyperPod, when [`hyperpod`](#configure-sagemaker-hyperpod) is on | Regional |

Each group gets a `Custom::LogRetention` resource (aws-cdk-lib's `aws_logs.LogRetention`).
It creates the group when the group does not exist yet and puts the retention policy on it.
It also sets the policy on a group that already exists, so the groups of a deployment made with an earlier release get the retention on its first deploy with this one.
CloudWatch Logs then deletes the events older than the retention period.
The EKS cluster, the CloudWatch Observability add-on and each API stage depend on their groups' resources, so a group exists before the service writes to it and is deleted after the service is gone.
Deleting a stack deletes its groups, except the group of a retained HyperPod cluster (`hyperpod.removal_policy` set to `retain`), which the stack keeps with the cluster.
A function or service can still write to a group in the minutes a stack deletion takes after the group is gone, and Lambda or the service then creates the group again without a retention; `gco stacks destroy` and `gco stacks destroy-all` delete those groups once the stack is gone (see [`gco stacks destroy-all`](CLI.md#gco-stacks-destroy-all)), and with them the group of a retained HyperPod cluster.
A stack deleted another way, from the CloudFormation console or with `cdk destroy`, can leave such a group behind.

aws-cdk-lib backs the `Custom::LogRetention` resources of a stack with one Lambda function of its own.
That function gives its own log group a retention of one day each time it creates a `Custom::LogRetention`.
Deleting the stack does not delete that group; `gco stacks destroy` and `gco stacks destroy-all` do.
The log groups the stacks define themselves keep the retention their stacks set, one week or one month.
Two account-level log groups are not GCO's and keep the retention the account sets: `aws/spans`, where CloudWatch Transaction Search stores the spans of every span producer in the Region, and `/aws/application-signals/data`, where CloudWatch Application Signals keeps the data of its metrics as Embedded Metric Format log events.
The Transaction Search resource policy GCO writes lets X-Ray write to both (see [Distributed Tracing](#distributed-tracing)), and Application Signals instrumentation, such as a Lambda function with Application Signals turned on, writes to the second.
GCO neither creates nor deletes these groups and sets no retention on them, and CloudWatch Logs keeps the events of a group without a retention forever.
To give them one, for example the period of `cloudwatch_logs.retention_days`, run this in each regional Region once the groups exist:

```bash
aws logs put-retention-policy --region <region> --log-group-name aws/spans --retention-in-days 30
aws logs put-retention-policy --region <region> --log-group-name /aws/application-signals/data --retention-in-days 30
```

## Data Movement Check

`data_movement_check` in cdk.json makes `gco capacity` say, for a job with `--data` or `--dataset` inputs, which Regions the data may move to. Use it to narrow the capacity ranking to Regions you could move the data to.

**It is a check that advises. It does not prevent data movement.** Enforcement lives elsewhere ([below](#what-can-enforce-it)); GCO neither creates nor reads those mechanisms, so keep this block in step with them yourself. It is off by default.

```json
"data_movement_check": {
  "enabled": true,
  "tag_key": "gco:classification",
  "classifications": {
    "open":    {"allowed_regions": ["us-east-1", "eu-west-1", "eu-central-1"]},
    "eu-only": {"allowed_regions": ["eu-west-1", "eu-central-1"]},
    "us-only": {"allowed_regions": ["us-east-1", "us-west-2"]}
  }
}
```

- `tag_key`: the S3 **bucket** tag that classifies the data in the bucket; `gco:classification` by default. Set it to the tag your enforcement policy keys on.
- `classifications`: your tag values, each with the Regions that data may move to. Values match exactly, case included. There is no wildcard and no built-in list: a Region code prefix is not a jurisdiction (`eu-west-2` is in the United Kingdom, `eu-central-2` in Switzerland).
  A label can be as narrow as one Region, for data that must stay in one country. Take each label's Region list from what the data's own approval names, which can be one Region or Regions in several countries.

Each Region gets one of three answers:

| Answer | When | Ranking |
|--------|------|---------|
| `viable` | The input is already in the Region, or its classification allows the move | Ranked |
| `may not move` | The classification was read, is listed, and does not allow the Region | Left out, with the reason |
| `unknown` | No tag, an unreadable tag, a value the block does not list, or a `--dataset` whose copy manifests cannot be read or parsed, record no S3 source or disagree | Ranked, labelled with the reason |

With several inputs a Region is `may not move` if any input says so, else `unknown` if any input is unknown, else `viable`. The command fails only when every candidate Region is `may not move`; if the capacity of other Regions could not be read, the error says so too.

With a cdk.json that parses and has no block and no key close to its name, or a well-formed block with `enabled: false` and no such key, output is what it is without the check.
These are errors, whatever `enabled` says: a malformed block, a block outside `context`, a block name close to the real one (such as `data_movement`), and a cdk.json that cannot be parsed.
An unrelated name cannot be recognised and reads as no block.

A dataset manifest that is there but is not a JSON object naming an `s3://` source (not JSON, truncated, or another shape) makes the dataset `unknown`, even when the other copies are good.
A Region whose own copy has a well-formed manifest still reads `viable`, since nothing moves there; the other Regions, the Region of the faulty copy included, read `unknown`.
A Region with no manifest object has no complete copy and is skipped; with no manifest in any Region the dataset is `unknown`.

A `--data` input is in its bucket's Region. A `--dataset` input is in the Regions holding a complete copy whose manifest names its S3 source, and takes the classification of the bucket it was copied from (the `source` each copy's manifest records), not of the persistent buckets holding the copies. Object tags and prefixes are not read: the bucket's tag speaks for every object in it.

### Where it applies

`gco capacity recommend-region` (all three backends), `--auto-region` with `--data` or `--dataset` on `jobs submit-sqs`, `dag run` and `templates run`, and `gco capacity stay-or-move`.

It does not apply, and the Region is not checked, when:

- no `--data` or `--dataset` is named (the output says so), including `gco slurm submit --auto-region` and the dashboard;
- you name the Region (`--region`), or the request goes to the default Region or through Global Accelerator;
- the Region comes from `gco capacity status` or `ai-recommend`, which name no input data (both say so);
- the CLI runs where it finds no cdk.json, so it sees no block;
- work is submitted with `kubectl` or the APIs.

Its limits:

- It answers which Regions, not who. A rule about who may access the data, such as by citizenship, is outside it.
- It answers which Regions, not which services. An approval that covers only some AWS services in a Region is outside it.
- It looks at where the input data sits, not at where GCO sends or keeps things about the job. In a multi-Region deployment, API requests on the global route, manifests included, pass through the API Gateway Region and an edge location (regional API mode avoids both),
  and the global job queue stores the manifest of each job submitted to it in the global Region ([Workloads That Must Stay in One Region](CONCEPTS.md#workloads-that-must-stay-in-one-region)).
- The check and the job run on the caller's credentials, which belong to one [partition](PARTITIONS.md).
  Neither can read a bucket in another one, such as AWS GovCloud (US) or the AWS European Sovereign Cloud (which [needs its own account](https://www.aws.eu/faq/)), so `recommend-region` and `--auto-region` answer `unknown` for such an input, and `stay-or-move` refuses it, as it does any bucket whose Region it cannot read.
  In AWS GovCloud (US), [bucket names are also separate and S3 cannot copy directly across](https://docs.aws.amazon.com/govcloud-us/latest/UserGuide/govcloud-s3.html).
- It decides by Region. A rule narrower than a Region, such as data that must stay in one country served by a Local Zone, is outside it.
- Only inputs are checked, not where a job writes results, although derived data usually carries the same restriction as its input.
- Tags and bucket names are metadata, and the [GovCloud S3 page](https://docs.aws.amazon.com/govcloud-us/latest/UserGuide/govcloud-s3.html) lists both as places that must not hold export-controlled data. Use a label as the tag value, never the sensitive content.

### Permissions

The caller needs `s3:GetBucketTagging` on the bucket that classifies each input: a `--data` input's own bucket, or the bucket a dataset was copied from.
`--dataset` also needs:

- `ssm:GetParameter` on `/<project>/regional-persistent-bucket/*` in each Region of `deployment_regions.regional`, where the persistent bucket's name is published;
- `s3:GetObject` on each persistent bucket, for `datasets/<name>/.gco-dataset.json`;
- `s3:ListBucket` on each persistent bucket: without it S3 answers 403 for a manifest that is not there, so a Region without a copy makes the dataset `unknown`;
- `kms:Decrypt` on each persistent bucket's KMS key, which encrypts the manifest.

`HeadBucket` is also sent to a `--data` bucket and to a dataset's source bucket to learn its Region. It needs no grant, since S3 names the Region on a 403 too.
A bucket in another account also needs its bucket policy to allow the read.
Without permission the answer is `unknown`.
The [MCP server role](#mcp-server-role) has no `s3:GetBucketTagging` on your data buckets, so under it every Region the data is not already in reads `unknown`; no role GCO deploys is given more access for this check.

### What can enforce it

Choose and operate these yourself. They work differently, and several are needed to cover both API calls and reads from another Region.

The usual pattern puts restricted data in dedicated accounts in one organizational unit under a Region deny,
which Control Tower ships for the [landing zone](https://docs.aws.amazon.com/controltower/latest/userguide/region-deny.html) and for one [OU (`CT.MULTISERVICE.PV.1`)](https://docs.aws.amazon.com/controltower/latest/controlreference/ou-region-deny.html), whose `AllowedRegions` is the same kind of list as `allowed_regions`.
That restriction belongs to the account, so a bucket there carries no tag for it: tag those buckets, or the check answers `unknown`.
Such OU controls fit the accounts that hold the data, not the one a multi-Region GCO deploys into: [disallowing cross-region networking](https://docs.aws.amazon.com/controltower/latest/controlreference/data-residency-preventive-controls.html) denies creating or updating a Global Accelerator, which GCO's global stack does, and VPC and transit gateway peering even within one Region.

| Mechanism | What it does |
|-----------|--------------|
| Region-deny [service control policy](https://docs.aws.amazon.com/organizations/latest/userguide/orgs_manage_policies_scps.html) on [`aws:RequestedRegion`](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_examples_aws_deny-requested-region.html), or [Control Tower data residency controls](https://docs.aws.amazon.com/controltower/latest/controlreference/data-residency-controls.html) | Denies your principals' requests to other Regions' endpoints. It [controls the endpoint called, not the effect](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_condition-keys.html#condition-keys-requestedregion): replication set up in an allowed Region still reaches others, so deny `s3:PutReplicationConfiguration` too, and limit bucket creation with `s3:LocationConstraint`. A read is a request to the bucket's Region, wherever the caller runs |
| SCP or [resource control policy](https://docs.aws.amazon.com/organizations/latest/userguide/orgs_manage_policies_rcps.html) keyed on the bucket's tag with [`aws:ResourceTag/<key>`](https://docs.aws.amazon.com/AmazonS3/latest/userguide/buckets-tagging.html) | Applies a rule to every bucket carrying the classification. S3 evaluates the tag only on buckets with [ABAC enabled](https://docs.aws.amazon.com/AmazonS3/latest/userguide/buckets-tagging-enable-abac.html); there `TagResource` and `UntagResource` replace `PutBucketTagging` and `DeleteBucketTagging`; `GetBucketTagging`, which this check calls, keeps working |
| Bucket policy or RCP on [`aws:SourceVpcArn`](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_condition-keys.html#condition-keys-sourcevpcarn) or [`aws:SourceVpce`](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_condition-keys.html#condition-keys-sourcevpce) | The [data perimeter](https://docs.aws.amazon.com/IAM/latest/UserGuide/access_policies_data-perimeters.html) objective "your resources can only be accessed from expected networks" (a bucket policy where RCPs do not reach). With only allowed-Region VPCs expected, this is what stops compute in another Region reading the bucket, which a Region deny on the data's account does not |
| [Organizations tag policy](https://docs.aws.amazon.com/organizations/latest/userguide/orgs_manage_policies_tag-policies.html) | Standardizes tag keys and values, which matters because the check matches values exactly, case included. It does not evaluate untagged resources |
| [KMS key policy](https://docs.aws.amazon.com/kms/latest/developerguide/key-policies.html) | Limits who can decrypt SSE-KMS objects |
| [Control Tower detective controls](https://docs.aws.amazon.com/controltower/latest/controlreference/data-residency-detective-controls.html) | **Detection only:** reports public access and internet exposure, such as EBS snapshots any account can restore or instances with public IP addresses; prevents nothing and does not check which Region data is in |

## Helm Chart Configuration

GCO installs add-ons in dependency order through the Helm installer.
KEDA is a mandatory platform component because it backs the built-in SQS consumer and external-metrics path.
The remaining scheduler and device-plugin charts are controlled under `helm`; in-cluster observability is controlled separately by `cluster_observability.enabled`.

```json
{
  "context": {
    "cluster_observability": { "enabled": true },
    "helm": {
      "aws_efa_device_plugin": { "enabled": true },
      "aws_neuron_device_plugin": { "enabled": true },
      "volcano": { "enabled": true },
      "kuberay": { "enabled": true },
      "cert_manager": { "enabled": true },
      "slurm": { "enabled": false },
      "yunikorn": { "enabled": false },
      "kubeflow_trainer": { "enabled": true },
      "argocd": { "enabled": false },
      "crossplane": { "enabled": false },
      "kueue": { "enabled": true }
    }
  }
}
```

| Chart | Default | Description |
|-------|---------|-------------|
| KEDA | Mandatory | Event-driven autoscaling and the external-metrics bridge; always installed |
| AWS EFA device plugin | Enabled | EFA device management for high-performance networking |
| AWS Neuron device plugin | Enabled | [Trainium](https://aws.amazon.com/ai/machine-learning/trainium/)/Inferentia device management |
| [Volcano](https://volcano.sh/) | Enabled | Gang scheduling for distributed training |
| [KubeRay](https://docs.ray.io/en/latest/cluster/kubernetes/index.html) | Enabled | Ray distributed computing operator |
| [cert-manager](https://cert-manager.io/docs/) | Enabled | Certificate management for cluster webhooks |
| [Kubeflow Trainer](https://github.com/kubeflow/trainer) | Enabled | Trainer v2 controller + JobSet for `TrainJob` distributed training — see the [Distributed Training Guide](DISTRIBUTED_TRAINING.md) |
| kube-prometheus-stack | Enabled | [Prometheus](https://prometheus.io/docs/introduction/overview/), Alertmanager, and [Grafana](https://grafana.com/docs/grafana/latest/) when `cluster_observability.enabled` is true |
| [MLflow](https://mlflow.org/) | Enabled | Experiment tracking server when `cluster_observability.enabled` AND `cluster_observability.mlflow.enabled` are true — see [MONITORING.md](MONITORING.md#mlflow-experiment-tracking) |
| [trust-manager](https://cert-manager.io/docs/trust/trust-manager/) | With MLflow | No toggle of its own: installed whenever MLflow is, in its own `trust-manager` namespace, to publish the internal CA to MLflow's clients in `gco-jobs` — see [In-cluster TLS](ARCHITECTURE.md#in-cluster-tls) |
| [Slurm](SLURM_OPERATOR.md) (Slinky) | Disabled | Slurm operator plus a cluster configured from one `helm.slurm` block: autoscaled CPU/GPU partitions on GCO's node pools, accounting with S3 backups, a login pod, metrics and alerts, and the `/api/v1/slurm` routes behind `gco slurm` — see the [configuration reference](SLURM_OPERATOR.md#configuration-reference) |
| [YuniKorn](https://yunikorn.apache.org/) | Disabled | App-aware scheduler with hierarchical queues |
| [AWS PCS](PCS.md) (`pcs` block, not a chart) | Disabled | AWS Parallel Computing Service as a second Slurm backend behind the same `/api/v1/slurm` routes, `gco slurm` CLI and tools: a managed cluster with EC2 node groups (EFA, placement groups, Spot, Capacity Blocks), queues, a login node and EFS/FSx storage, or an existing cluster you run — see the [configuration reference](PCS.md#configuration-reference) |
| [SageMaker HyperPod](HYPERPOD.md) (`hyperpod` block, not a chart) | Disabled | Amazon SageMaker HyperPod as EKS-orchestrated GPU capacity: an `AWS::SageMaker::Cluster` whose instance groups join the regional EKS cluster as tainted, labelled nodes with deep health checks and automatic node recovery; a Kueue `gco-hyperpod` queue and `--capacity-type hyperpod` route work to them; Training Plans reserve the capacity. `gco stacks hyperpod enable` or `--enable hyperpod`. |
| [Argo CD](https://argo-cd.readthedocs.io/en/stable/) | Disabled | Self-managed GitOps controller in namespaced mode, fenced to `gco-jobs` and `gco-inference`, with an optional root Application per cluster and a repo-server autoscaler (`helm.argocd.gitops`, `helm.argocd.repo_server`) — see [GitOps with Argo CD](GITOPS.md) |
| [Crossplane](https://docs.crossplane.io/) + Crossview | Disabled | Crossplane v2 and its dashboard under one toggle; composite resources compose tenant workloads in the tenant namespaces only — see [Crossplane](CROSSPLANE.md) |
| [Kueue](https://kueue.sigs.k8s.io/) | Enabled | Job queueing with quotas and fair sharing; installed last |

Disabling `helm.kubeflow_trainer` uninstalls the trainer on the next deploy, prunes the shipped `torch-distributed` runtime, and makes `TrainJob` submissions fail with an actionable enable-the-addon message (the kind stays in the [allowed-kinds policy](#allowed-resource-kinds); the addon gate is what rejects it).
Disabling `cluster_observability.mlflow` removes the tracking server and trust-manager, deletes the run-metadata volume, and prunes the HTTPS front door and the `gco-jobs/gco-internal-ca` CA bundle; artifacts in S3 survive.

Disable optional charts you do not use to reduce system-node overhead and deployment time. KEDA cannot be disabled without replacing platform features that depend on it.

> **⚠️ Helm charts install asynchronously — give them time to finish.**
>
> Chart installation is **deliberately decoupled from the CloudFormation deploy**.
> When `gco stacks deploy-all` reports the regional stack as `CREATE_COMPLETE`, that means the install has been *kicked off* — not that every chart is ready.
> The charts are then installed one at a time by a Step Functions state machine in the background, and full convergence can take **10–30+ minutes** depending on how many charts are enabled and how fast their images pull (some third-party images come from `docker.io` and can be slow, e.g. Volcano).
>
> After post-Helm apply, exhaustive manifest validation is read-only and retries snapshots on a bounded 1/2/3-minute backoff schedule through roughly 21 minutes.
> This gives cold cert-manager Secret issuance, EKS Auto Mode node provisioning, PDBs, and EndpointSlices time to converge without replaying any Kubernetes mutations.
> Persistent readiness, schema, or access failures still fail the exact background execution with object-level evidence.
>
> This is intentional: a slow or failing chart must **never** roll back and destroy the freshly-created EKS cluster.
> Each chart installs independently — one slow or broken chart does not block the rest.
>
> Monitor convergence and inspect per-chart results at any time:
>
> ```bash
> # Per-chart status (reads the status each chart task records in SSM)
> gco stacks addons status -r <region>
> gco stacks addons status --all-regions
> ```
>
> If a chart shows as failed (for example, a transient image-pull timeout), re-converge the add-on layer without touching the cluster:
>
> ```bash
> gco stacks addons install -r <region>
> gco stacks addons install --all-regions
> ```
>
> Workloads that depend on a specific scheduler/operator (Volcano, Kueue, KubeRay, etc.) should wait until that chart shows `installed` before they are submitted.

See [Schedulers & Orchestrators](SCHEDULERS.md) for detailed guidance on each tool.

### Get Volcano's docker.io images off the rate-limited path (ECR mirror)

Volcano's images live on Docker Hub, whose anonymous pull limit can fail a cold
cluster's chart install. The regional stack can mirror them into the project's
ECR and point the chart at the copy. It is on by default, mirroring into
`<project_name>/dockerhub` (`gco/dockerhub` for the stock project):

```json
{
  "context": {
    "volcano_image_mirror": {
      "enabled": true
    }
  }
}
```

`gco stacks deploy <stack>` / `deploy-all` mirrors the pinned images into ECR
in each region before the Helm install; a mirror that cannot complete aborts
the deploy before CloudFormation runs. If Volcano had previously failed,
re-converge without touching the cluster:

```bash
gco stacks addons install -r <region>
gco stacks addons status -r <region>
```

`volcano_image_mirror.ecr_namespace` names the ECR namespace the copies go to
(default `<project_name>/dockerhub`). A namespace of your own must start with
`<project_name>/`, so the copies inherit the project's node-pull access, ECR
replication and trusted-registry allow-list, and must be a valid ECR repository
path; while the mirror is on, any other value fails `cdk synth`. For why a
mirror rather than a pull-through cache, manual `gco images mirror` runs, the
multi-arch copy strategy, the MCP tools and troubleshooting, see
[Image Mirror](IMAGE_MIRROR.md).

## ECR Image Replication

The project's images live in ECR repositories under `<project_name>/`, which
the gco CLI creates (`gco images init`, `build`, `push` and `mirror`). The
global stack writes one ECR replication rule in its Region that copies those
repositories to other Regions. `images.replication` sets it:

```json
"images": {
  "replication": {
    "enabled": true,
    "destinations": "all_deployed_regions"
  }
}
```

| Key | Default | Description |
|-----|---------|-------------|
| `enabled` | `true` | JSON boolean. `false` writes no rule. Set it on all but one of the deployments whose global stacks share a Region (see the [same-Region caveat](#running-multiple-deployments-in-one-account-and-region)) |
| `destinations` | `"all_deployed_regions"` | The string `"all_deployed_regions"`, meaning every Region in `deployment_regions.regional`, or a list of Region names. The global Region is left out, and when no Region is left the stack writes no rule |

A change takes effect when the global stack is next deployed.
`gco images replication get` shows the registry's rules.

### Image lifecycle policy

Every `<project_name>/*` repository that GCO creates, or that ECR replication copies into a regional Region, gets one lifecycle policy: it keeps the 20 most recently pushed tagged images and expires an untagged image 7 days after its push.
ECR does not expire an image that a manifest list still references, so the per-architecture images of a tagged multi-arch image stay as long as its tag.
The policy is defined once, in `gco/ecr_lifecycle_policy.py`, and reaches the repositories this way:

- `gco images init` puts it on the repository it creates, and on an existing repository that has no policy; `gco images build` and `push` run `init` first.
- The image mirror puts it on each repository it creates, and on an existing mirror repository that has no policy.
- ECR replication copies neither lifecycle policies nor, with GCO's rule, image deletions, so the copies in a destination Region need a policy of their own.
  ECR creates a missing repository there without one unless a [repository creation template](https://docs.aws.amazon.com/AmazonECR/latest/userguide/repository-creation-templates.html) matches the name.
  The regional stack of each Region the rule copies to therefore has an `AWS::ECR::RepositoryCreationTemplate` for `REPLICATION` with the prefix `<project_name>`, which ECR reads as `<project_name>/`.
  It gives each new copy the policy, mutable tags and AES-256 encryption, the settings replication uses without a template, and sets no tags or KMS key, so it needs no IAM role of its own.
- A template applies only to repositories ECR creates after it exists, so every successful `gco stacks deploy` of a regional stack also checks each `<project_name>/*` repository in that Region and puts the policy on the ones that have none.
  The check runs after the stack is deployed, when the template exists, so a copy is either there to be checked or created later with the policy; a deploy that fails or is cancelled skips it, and the next successful deploy checks again.
  The check needs `ecr:DescribeRepositories`, `ecr:GetLifecyclePolicy` and `ecr:PutLifecyclePolicy` in the Region; an error is printed as a warning and does not change the deploy's result.

A policy that a repository already has is never replaced by `gco images init`, `build` or `push`, a deploy, the mirror or the template, so a policy you set with `gco images lifecycle set` stays until you set another.
A registry holds one template per prefix, so a template with the prefix `<project_name>` that you created yourself in a regional Region makes the regional stack's deploy fail; delete it, and the stack creates its own.
A Region that an explicit `destinations` list names but `deployment_regions.regional` does not has no regional stack, so neither the template nor the deploy check reaches the copies there: give them a policy with `aws ecr put-lifecycle-policy`, or create a template in that Region yourself.
With `images.replication.enabled` set to `false` no regional stack has a template, so copies that a replication rule of your own creates get the policy at the next successful deploy of their Region.

## Enabling Additional Features

### Enable EKS Logging

EKS control-plane logging is already on. The regional stack creates every
cluster with all five log types (API server, audit, authenticator, controller
manager and scheduler; `cluster_logging` in `gco/stacks/regional/eks.py`), so
there is nothing to enable. EKS writes them to the CloudWatch Logs group
`/aws/eks/<project>-<region>/cluster`, which keeps its events for
`cloudwatch_logs.retention_days` (see [CloudWatch Logs Retention](#cloudwatch-logs-retention)).

### Add CloudWatch Container Insights

Container Insights is already on as well. Each regional stack installs the
`amazon-cloudwatch-observability` EKS add-on, which publishes the Container
Insights metrics and sends container logs to
`/aws/containerinsights/<project>-<region>/application`. Its groups keep their
events for `cloudwatch_logs.retention_days` (see
[CloudWatch Logs Retention](#cloudwatch-logs-retention)). Do not also apply the
standalone Container Insights DaemonSet: it would run a second agent that
collects the same data.

### Load Balancer Configuration

GCO installs the AWS Load Balancer Controller with Gateway API support and intentionally creates one internal ALB from the `gco-system/gco-gateway` Gateway (see `lambda/kubectl-applier-simple/manifests/post-helm-gateway.yaml`).

#### Platform ALB health check

The ALB probes `/healthz` over HTTPS on every target of the health-monitor, manifest-processor and inference-proxy target groups.
The probe's timing comes from the `gateway_health_check` block in `cdk.json`:

```json
"gateway_health_check": {
  "interval_seconds": 15,
  "timeout_seconds": 5,
  "healthy_threshold": 2,
  "unhealthy_threshold": 2
}
```

| Key | Default | Range | Meaning |
|-----|---------|-------|---------|
| `interval_seconds` | `15` | 5-300 | Seconds between probes of one target |
| `timeout_seconds` | `5` | 2-120, less than `interval_seconds` | Seconds without an answer that fail a probe |
| `healthy_threshold` | `2` | 2-10 | Consecutive passing probes that mark a target healthy |
| `unhealthy_threshold` | `2` | 2-10 | Consecutive failing probes that mark a target unhealthy |

The ranges are the ones Elastic Load Balancing accepts for an Application Load Balancer target group ([Health checks for Application Load Balancer target groups](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/target-group-health-checks.html)); a value outside them, a non-integer, or an unknown key fails `cdk synth`.
Every key is optional and an omitted one keeps its default.
The regional stack renders the values into the default `TargetGroupConfiguration` of `post-helm-gateway.yaml`; redeploy the regional stacks to apply a change.

#### Rollouts wait for healthy targets

The `gco-system` namespace carries the label `elbv2.k8s.aws/pod-readiness-gate-inject: enabled`, so the AWS Load Balancer Controller adds a [pod readiness gate](https://kubernetes-sigs.github.io/aws-load-balancer-controller/latest/deploy/pod_readiness_gate/) to every health-monitor, manifest-processor and inference-proxy pod.
A new pod becomes Ready only once the ALB reports its target healthy, and the three Deployments roll with `maxUnavailable: 0`, so an old pod keeps serving until its successor can take traffic.
Each pod of a rollout waits about `interval_seconds` × `healthy_threshold` (30 seconds with the defaults above) longer than it would without the gate.

The controller's settings in `lambda/helm-installer/charts.yaml` support this: `keepTLSSecret: true` keeps the controller's webhook certificate across chart upgrades, `targetgroupbindingMaxExponentialBackoffDelay: 60s` retries a failed target registration at least once a minute, and the pod webhook's `failurePolicy: Ignore` lets pods start without the gate while the controller is unavailable.

`gateway_health_check` replaces the `alb_config` block of earlier releases.
`alb_config` was required and validated, but nothing read it, and its 30-second interval was never what ran.
A `cdk.json` that still has `alb_config` synthesizes with a deprecation warning and its values have no effect; delete the block and set `gateway_health_check` if you want a different probe.

#### Additional Gateways

If you add another operator-owned Gateway, keep its exposure explicit and do not create endpoint-specific inference routes that bypass the authenticated proxy:

```yaml
apiVersion: gateway.k8s.aws/v1
kind: LoadBalancerConfiguration
metadata:
  name: my-gateway-load-balancer
  namespace: my-namespace
spec:
  scheme: internal
```

### Add Prometheus Monitoring

GCO already runs Prometheus. With `cluster_observability.enabled` (the
default), every regional cluster gets kube-prometheus-stack, with Prometheus,
Alertmanager and Grafana, in the `monitoring` namespace; see
[MONITORING.md](MONITORING.md). Do not `helm install` a second copy: it would
add a second Prometheus Operator over the same CRDs.

That Prometheus discovers `ServiceMonitor` and `PodMonitor` objects in every
namespace, so to scrape a workload of your own, create one next to it. Pods in
`gco-jobs` and `gco-inference` accept connections only from the sources their
NetworkPolicies name, so also add a NetworkPolicy that admits the Prometheus
pods of the `monitoring` namespace on the metrics port. Browse the result with
`gco monitoring open --service prometheus` or `--service grafana`.

The `cluster_observability` block sizes the stack. Each sub-block merges over
its defaults, so a partial one keeps the rest:

```json
"cluster_observability": {
  "enabled": true,
  "grafana": {
    "persistence_size": "10Gi",
    "admin_password_rotation_schedule": "0 4 1 * *"
  },
  "prometheus": {"persistence_size": "50Gi", "retention": "15d"},
  "alertmanager": {"enabled": true, "persistence_size": "5Gi"},
  "mlflow": {"enabled": true, "persistence_size": "10Gi"}
}
```

| Key | Default | Description |
|-----|---------|-------------|
| `enabled` | `true` | JSON boolean. Installs kube-prometheus-stack on every regional cluster. `false` also turns off OpenCost, the cost reports and MLflow. `gco monitoring enable` and `disable` set it |
| `grafana.persistence_size` | `10Gi` | Grafana's EBS volume, which holds its user database and dashboards |
| `grafana.admin_password_rotation_schedule` | `0 4 1 * *` | Five-field cron of the CronJob that rotates Grafana's generated admin password (see [Admin credential rotation](MONITORING.md#admin-credential-rotation)) |
| `grafana.admin_user` | — | Retired: `cdk synth` warns and ignores it. Nothing ever passed it to Grafana, which creates its admin account only on its first start. The admin account is `admin`, as the chart creates it, and `gco monitoring users list`, which reads the Grafana Secret, shows the real users |
| `prometheus.persistence_size` | `50Gi` | The Prometheus TSDB's EBS volume. Prometheus also caps its data at 80% of it (`retentionSize`, 40 GiB for `50Gi`) and deletes the oldest blocks past that, so a larger volume keeps more history. On a running cluster a larger value does not grow the existing claim; expand the claim too (see [Cost](MONITORING.md#cost)) |
| `prometheus.retention` | `15d` | How long Prometheus keeps samples, a non-empty duration string. Whichever of this and the size limit is reached first applies |
| `alertmanager.enabled` | `true` | JSON boolean. Deploys Alertmanager |
| `alertmanager.persistence_size` | `5Gi` | Alertmanager's EBS volume |
| `mlflow.enabled` | `true` | JSON boolean. Installs the MLflow tracking server (see [MLflow experiment tracking](MONITORING.md#mlflow-experiment-tracking)) |
| `mlflow.persistence_size` | `10Gi` | MLflow's run-metadata volume; run artifacts go to the cluster-shared bucket |

Each size is a positive Kubernetes quantity string such as `"10Gi"`;
`cdk synth` rejects `"10GB"`. Redeploy the regional stacks to apply a change.

### Historical Capacity Surface

The global stack can keep a capacity history: a Lambda on an EventBridge
schedule snapshots Spot placement scores, Spot prices, Availability Zone
coverage and Capacity Block availability for a list of instance types into the
`{project}-capacity-history` DynamoDB table. `gco capacity history`,
`gco capacity predict` and the capacity advisor read it. The `historical` block
controls it:

| Key | Default | Description |
|-----|---------|-------------|
| `historical.enabled` | `true` in the shipped `cdk.json`, `false` when absent | JSON boolean. Adds the table, the poller and its schedule |
| `historical.retention_days` | `90` | Positive integer. Days until DynamoDB expires a snapshot |
| `historical.poll_interval_minutes` | `15` | Positive integer. Minutes between polls |
| `historical.capacity_block_duration_hours` | `24` | Positive integer. Length, in hours, of the soonest-available Capacity Block offerings the poller looks up |
| `historical.capacity_block_long_duration_hours` | `168` | Integer of at least 0. Length of a second, long Capacity Block lookup (168 hours is 7 days; EC2 refused every duration of two weeks or more tried in December 2026); `0` skips it |
| `historical.spot_score_target_capacities` | `[1, 10, 50]` | Non-empty subset of `1`, `10` and `50`: the target capacities each Spot placement score is requested for |
| `historical.watch_instance_types` | 81 NVIDIA GPU and AWS Neuron types | The instance types to snapshot |
| `historical.enabled_regions` | `[]` | AWS Regions to poll; empty means every Region in `deployment_regions.regional` |
| `historical.additional_regions` | `[]` | AWS Regions to poll as well, such as Regions with no cluster. Each must be in the global Region's partition |
| `historical.launch_outcomes` | `true` | JSON boolean. Reads each polled Region's CloudTrail `CreateFleet` events every run and records, per watched instance type, the On-Demand and Spot pools EC2 refused for lack of capacity and the instances it launched; `false` skips the read and its `cloudtrail:LookupEvents` permission |
| `historical.capacity_block_alerts.enabled` | `false` | JSON boolean. Adds an SNS topic that gets a message when Capacity Block offerings appear for a watched instance type |
| `historical.capacity_block_alerts.instance_types` | `[]` | The watched instance types the alerts cover; empty means every one in `historical.watch_instance_types` |

The poller runs in the global stack, so a Region needs no cluster to get a
history. List the Regions you have not deployed to, for example to compare
them before you add one, in `historical.additional_regions` and redeploy the
global stack with `gco stacks deploy <project>-global -y`. A control-plane-only
deployment, with no `regional` Regions, can keep a history this way too.

With `historical.capacity_block_alerts.enabled` set to `true`, the global
stack exports the alert topic as its `CapacityBlockAlertTopicArn` output;
subscribe an endpoint, such as an email address, to it. Each polled Region
gets at most one message a run, listing the watched instance types and block
lengths whose Capacity Block offerings appeared since the poller last asked,
with a `gco capacity find-blocks` command for each. The first run after the
alerts are turned on records what is already offered and sends nothing.
`historical.capacity_block_alerts.instance_types` may list only types in
`historical.watch_instance_types`; `cdk synth` refuses any other.

The launch outcomes are this account's own launches, by EKS Auto Mode, AWS
PCS or anything else that calls `CreateFleet`; EC2 has no On-Demand
availability API, and `gco capacity check` uses the last two hours of them
in its On-Demand estimate.

What a snapshot holds, the poller's permissions and its cost are in
[`lambda/capacity-poller/README.md`](../lambda/capacity-poller/README.md).

### CloudFormation Drift Detection

Each regional stack checks itself for drift: an EventBridge schedule runs a
Lambda that starts CloudFormation drift detection on the stack and publishes
to an SNS topic when the stack has drifted or the check fails. Subscribe an
endpoint to the topic named by the stack's `DriftDetectionTopicArn` output.

```json
"drift_detection": {
  "enabled": true,
  "schedule_hours": 24
}
```

`drift_detection.schedule_hours` is the number of hours between checks.
`drift_detection.enabled` is a [JSON boolean](#boolean-flags), `true` when
absent; `false` removes the Lambda, its schedule, and the topic with its
subscriptions. What to do about a finding is in
[RUNBOOKS.md](RUNBOOKS.md#cloudformation-drift-detected-or-drift-scan-failed).

### MCP Server Role

Each regional stack creates `McpServerRole`, a least-privilege IAM role for the
[MCP server](../gco_mcp/README.md), and exports its ARN as the
`McpServerRoleArn` output. With `GCO_MCP_ROLE_ARN` set to that ARN, the server
and every `gco` and `kubectl` process it starts run as the role instead of with
the credentials that launched the server; see
[IAM role (`GCO_MCP_ROLE_ARN`)](../gco_mcp/README.md#iam-role-gco_mcp_role_arn)
for what it grants. `mcp_server.enabled` is a [JSON boolean](#boolean-flags),
`true` when absent; `false` leaves the role out.

## Cost Tracking Setup

Two cost surfaces ship with GCO and are configured in two places:

- **Billing-side attribution** (`gco costs summary`, `regions`, `trend`,
  `forecast`) reads Cost Explorer filtered by the `Project` tag. Cost Explorer
  only honours tags that have been activated once per payer account:
  `gco costs allocation activate` (or the Billing console), then allow ~24
  hours for data to appear. Details, Organization caveats and the CUR split-cost
  option: [COST_MONITORING.md → Billing-side attribution](COST_MONITORING.md#billing-side-attribution-tags-and-the-cur).
- **Kubernetes cost allocation** (`gco costs k8s ...`, `report`, `dashboard`)
  comes from OpenCost, scheduled Parquet reports on a central bucket and Athena.
  It is on by default (`cost_monitoring.enabled`), and disabling
  `cluster_observability` turns it off with it. The `cost_monitoring` block
  also sets the report cadence (`cost_monitoring.reports.interval_minutes`,
  default 60), how many days reports are kept and when they move to S3
  Standard-IA (`cost_monitoring.reports.retention_days`, default 365, and
  `cost_monitoring.reports.transition_to_infrequent_access_days`, default 90),
  and how many days Athena query results are kept
  (`cost_monitoring.athena.query_results_retention_days`, default 30). The
  full option table lives in [COST_MONITORING.md → Configuration](COST_MONITORING.md#configuration).

Redeploy after changing the block (`gco stacks deploy-all`). Every command is
listed in the [CLI Reference](CLI.md#costs-commands).

## Distributed Tracing

The health-monitor, manifest-processor, inference-proxy, and cost-monitor
services export OpenTelemetry spans to AWS X-Ray, sampled at 5% by default.
The `tracing` block in `cdk.json` controls it:

```json
"tracing": {
  "enabled": true,
  "sample_ratio": 0.05,
  "enable_transaction_search": true
}
```

| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | boolean | `true` | Renders `GCO_TRACING_ENABLED: "true"` into the four traced Deployments and grants their roles `xray:PutTraceSegments` and `xray:PutSpans`. `false` renders `"false"` (the SDK stays inert and exports nothing), removes the grants, and drops the Transaction Search resource |
| `sample_ratio` | number from 0 to 1 | `0.05` | Head-sampling probability of a new trace, rendered as `GCO_TRACING_SAMPLE_RATIO`. Every GCO hop makes the same decision from the trace ID, and a caller's sampled flag is ignored. `0` exports nothing but keeps trace ids on log lines |
| `enable_transaction_search` | boolean | `true` | Used only while `enabled` is true: each regional stack switches CloudWatch Transaction Search on in its Region (the X-Ray OTLP endpoint requires it) and never switches it off. Set `false` when your organization manages Transaction Search itself |

The block is optional; an absent block, or absent keys, mean the defaults above.
In AWS GovCloud (US) and the AWS European Sovereign Cloud, which do not offer Transaction Search, both flags read `false` and the synth warns ([AWS Partitions](PARTITIONS.md)).
It is validated at synthesis (`ConfigValidationError`): unknown keys are
rejected with the list of allowed ones, the two flags must be JSON booleans (a
quoted `"false"` is an error, not "off"), and `sample_ratio` must be a finite
number from 0 to 1 inclusive (booleans are rejected). Redeploy the regional
stacks after a change.

Transaction Search is an account-level setting, configured per Region and
shared with every other workload that sends traces to X-Ray there; turning it on
moves all X-Ray span ingestion in that Region to CloudWatch Logs pricing. What
the services trace, how spans are exported, the IAM grants, cost, querying, and
turning Transaction Search back off are in
[MONITORING.md → Distributed tracing](MONITORING.md#distributed-tracing). Span
export uses the public X-Ray endpoint through the NAT gateways unless you add
`xray` to [`vpc_endpoints.interface`](#vpc-endpoints).

### Run-scoped tracing overrides

For one deploy without editing `cdk.json`, pass a JSON object as the
`tracing_overrides` CDK context. It is deep-merged over the `tracing` block and
the merged result is validated exactly like the file, so partial objects work
and malformed JSON fails synthesis:

```bash
cdk deploy gco-us-east-1 --context 'tracing_overrides={"sample_ratio": 1.0}'
```

The [live release validation](LIVE_RELEASE_VALIDATION.md#tracing-and-transaction-search)
passes `{"sample_ratio":1.0}` on every CDK invocation of a run so each request it
drives is sampled. As with the other run-scoped overrides, the next deploy
without the context returns to the `cdk.json` values.

## Run-scoped Enablement Overrides

Every optional add-on ships **disabled** in `cdk.json` because each one bills continuously once provisioned — FSx for Lustre has a 1.2 TiB provisioned floor, Aurora Serverless v2 keeps a writer and a reader, and Valkey Serverless charges for storage and ECPUs.
Turning one on is therefore a deliberate, cost-bearing decision, and the committed defaults stay off so cloning this repository and deploying never surprises you with a bill.

Sometimes you want a feature on for **one run** without changing that shipped posture: trying a scheduler before committing to a config change, validating an example that needs optional infrastructure, or recording a demo of the full topology.
`--enable` does exactly that.
It threads the request through CDK context instead of rewriting `cdk.json`, so the file stays clean (which also keeps clean-worktree preflights in the validation harnesses intact).

```bash
# One run with every optional feature on; cdk.json is not modified.
gco stacks deploy-all -y --enable fsx_lustre,valkey,aurora_pgvector,vector_store,slurm,yunikorn,pcs,hyperpod
```

Names are validated before any AWS call, so a typo fails immediately rather than deploying without the feature you asked for.
Repeated and comma-joined forms are equivalent (`--enable valkey --enable slurm` = `--enable valkey,slurm`).

| Category | Valid names | CDK context key |
|----------|-------------|-----------------|
| Infrastructure features | `aurora_pgvector`, `valkey`, `fsx_lustre`, `vector_store`, `pcs`, `hyperpod` | `feature_enabled_overrides` |
| Helm charts | `argocd`, `aws_efa_device_plugin`, `aws_load_balancer_controller`, `aws_neuron_device_plugin`, `cert_manager`, `crossplane`, `keda`, `kubeflow_trainer`, `kuberay`, `kueue`, `slurm`, `volcano`, `yunikorn` | `helm_enabled_overrides` |

Two properties matter:

- **Overrides only enable.** A feature you deliberately turned off in `cdk.json` stays off unless you name it explicitly. There is no `--disable`.
- **Every name applies per region.**
  The override is applied after the per-region merge, so `--enable fsx_lustre` provisions one filesystem in each configured region, not one in total.
  Size the cost accordingly.

> **The next plain deploy removes what you forced on.**
> This is the one sharp edge.
> `--enable` is scoped to the invocation that carries it, so a later `gco stacks deploy` or `deploy-all` *without* the same names synthesizes a template that no longer declares those resources, and CloudFormation deletes them as a routine stack update.
> FSx filesystems and the Aurora cluster (`RemovalPolicy.DESTROY`, `deletion_protection: false` by default) go with it, along with their data.
> If you want a feature to survive arbitrary future deploys, set its `enabled` flag in `cdk.json` instead of using `--enable`.

Teardown does **not** need the flag for correctness: `cdk destroy` issues a CloudFormation `DeleteStack`, which removes whatever the deployed template contains, and none of these names gates a whole stack.
Passing it anyway keeps `destroy` evaluating the same app as the `deploy` that created the resources, which is why the demo recorders do:

```bash
gco stacks destroy-all -y --enable fsx_lustre,valkey,aurora_pgvector,vector_store,slurm,yunikorn
```

`--enable` is most meaningful on the `-all` commands.
On a single-stack `gco stacks deploy`, the context reaches only that stack, and none of the feature names is confined to one stack — `vector_store` creates its table in the global stack while regional stacks grant access to it, and `fsx_lustre`, `valkey`, and `aurora_pgvector` add dashboard widgets to the monitoring stack.
A single-stack override therefore synthesizes and deploys a half-wired topology without complaining.

To make a feature permanent instead, set its `enabled` flag in `cdk.json` and redeploy, as described in the per-feature sections below.
The demo recorders drive the same mechanism from a single `GCO_DEMO_ENABLE` variable — see [demo/README.md](../demo/README.md).

### Run-scoped block overrides

`--enable` can only turn a feature on. Five CDK context keys carry a JSON
object instead, which is deep-merged over one `cdk.json` block for a single
CDK invocation, so one run can change any key of that block without editing
the file. Malformed JSON, or JSON that is not an object, fails the synth.

| Context key | Merged over | Notes |
|-------------|-------------|-------|
| `tracing_overrides` | `tracing` | See [Run-scoped tracing overrides](#run-scoped-tracing-overrides) |
| `eks_capabilities_overrides` | `eks_capabilities` | See [EKS Capabilities → Run-scoped overrides](EKS_CAPABILITIES.md#run-scoped-overrides) |
| `pcs_overrides` | `pcs` | Merged after the Region's `pcs_regions` entry, so it wins over that entry |
| `hyperpod_overrides` | `hyperpod` | Merged after the Region's `hyperpod_regions` entry, so it wins over that entry |
| `analytics_environment_overrides` | `analytics_environment` | It can add the whole `<project>-analytics` stack, so every CDK command of the run must carry it: a `cdk list` or `cdk destroy` without it does not see that stack |

Pass them to the CDK CLI, for example:

```bash
cdk deploy gco-us-east-1 --context 'pcs_overrides={"enabled": true, "managed": {"metrics": {"enabled": true}}}'
```

The [live release validation](LIVE_RELEASE_VALIDATION.md) deploys AWS PCS,
SageMaker HyperPod and the analytics environment this way on every run. As
with `--enable`, the next deploy without the context returns to the `cdk.json`
values.

## S3 Buckets

Three blocks configure the two regional buckets and the access logs of every
GCO bucket:

```json
"regional_shared_bucket": {
  "removal_policy": "destroy"
},
"regional_persistent_bucket": {
  "enabled": true,
  "expiration_days": null
},
"s3_access_logs": {
  "retention_days": 90
}
```

| Key | Default | Description |
|-----|---------|-------------|
| `regional_shared_bucket.removal_policy` | `destroy` | What destroying a regional stack does with the Region's shared bucket, its access-logs bucket and its KMS key: `destroy` deletes them with every object; `retain` leaves all three behind, no longer managed by CloudFormation and still billing. See [Removal policy](REGIONAL_SHARED_BUCKET.md#removal-policy) |
| `regional_persistent_bucket.enabled` | `true` in the shipped `cdk.json`, `false` when absent | JSON boolean. Adds a `<project>-<region>-persistent` stack with a bucket for every workload Region, which `gco upgrade` and `gco stacks destroy-all --keep-control-plane` leave standing. See [Regional Persistent Bucket](REGIONAL_PERSISTENT_BUCKET.md) |
| `regional_persistent_bucket.expiration_days` | `null` | `null` keeps objects until someone deletes them; a positive whole number of days expires each object that long after it was written ([Expiry](REGIONAL_PERSISTENT_BUCKET.md#expiry)) |
| `s3_access_logs.retention_days` | `90` | Days S3 keeps the server access logs of the model, cluster-shared, cost-report, regional-shared, persistent and analytics Studio buckets before a lifecycle rule expires them. The log buckets are versioned, and S3 deletes each expired log's noncurrent version one day later |

Every GCO bucket also aborts a multipart upload that has not completed 7 days after it started, which deletes the upload's parts and leaves completed objects alone.

## FSx for Lustre Configuration

[FSx for Lustre](https://docs.aws.amazon.com/fsx/latest/LustreGuide/what-is.html) provides high-performance parallel file system storage ideal for ML training workloads that require high throughput and low latency.

### Lustre Version Compatibility

GCO uses Lustre 2.15 which is compatible with EKS Auto Mode's Bottlerocket nodes (kernel 6.x).

| Lustre Version | Kernel 5.x (AL2) | Kernel 6.x (AL2023/Bottlerocket) |
|----------------|------------------|----------------------------------|
| 2.10           | ✅ Yes           | ❌ No                            |
| 2.12           | ✅ Yes           | ✅ Yes                           |
| 2.15           | ✅ Yes           | ✅ Yes                           |

See [AWS Lustre Client Compatibility Matrix](https://docs.aws.amazon.com/fsx/latest/LustreGuide/lustre-client-matrix.html) for details.

### Enable FSx

```bash
# Enable FSx for Lustre
gco stacks fsx enable -y

# Redeploy the stack
gco stacks deploy gco-us-east-1 -y
```

### Configure FSx Storage

Edit `cdk.json` to customize FSx storage settings:

```json
{
  "context": {
    "fsx_lustre": {
      "enabled": true,
      "storage_capacity_gib": 1200,
      "deployment_type": "SCRATCH_2",
      "file_system_type_version": "2.15",
      "data_compression_type": "LZ4",
      "import_path": null,
      "export_path": null,
      "auto_import_policy": "NEW_CHANGED_DELETED"
    }
  }
}
```

Every key is optional, an omitted key keeps its default, and every value is
validated at synth, so a value FSx for Lustre would reject fails `cdk synth`
with the key's full path instead of failing the deploy.

| Key | Default | Accepted values |
|-----|---------|-----------------|
| `enabled` | `false` | `true` / `false` ([JSON booleans](#boolean-flags)) |
| `storage_capacity_gib` | `1200` | 1200, 2400, then multiples of 2400 GiB (multiples of 3600 for `SCRATCH_1`) |
| `deployment_type` | `SCRATCH_2` | `SCRATCH_1`, `SCRATCH_2`, `PERSISTENT_1`, `PERSISTENT_2` |
| `file_system_type_version` | `2.15` | `2.10`, `2.12`, `2.15` (`PERSISTENT_2` does not support `2.10`) |
| `per_unit_storage_throughput` | `200` for `PERSISTENT_1`, `250` for `PERSISTENT_2` | `PERSISTENT_1`: 50, 100, 200; `PERSISTENT_2`: 125, 250, 500, 1000 (MB/s per TiB). The `SCRATCH` types take no throughput setting; a value set for them is ignored |
| `data_compression_type` | `LZ4` | `LZ4`, `NONE` |
| `import_path` / `export_path` | `null` | `s3://bucket[/prefix]`; an export path needs an import path in the same bucket. Not with `PERSISTENT_2` (see below) |
| `auto_import_policy` | `NEW_CHANGED_DELETED` | `NONE`, `NEW`, `NEW_CHANGED`, `NEW_CHANGED_DELETED` (used only with an import path) |
| `data_repository_associations` | none | Up to 8 links from a directory of the file system to an S3 bucket or prefix; see [Link FSx to S3 with Data Repository Associations](#link-fsx-to-s3-with-data-repository-associations). Not with `import_path`, `SCRATCH_1` or `2.10` |

The values follow the [`AWS::FSx::FileSystem` `LustreConfiguration` reference](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-fsx-filesystem-lustreconfiguration.html) for the SSD storage GCO creates.

`import_path`, `export_path` and `auto_import_policy` are the file system's own link to S3, the one FSx for Lustre calls [linking with older deployment types](https://docs.aws.amazon.com/fsx/latest/LustreGuide/older-deployment-types.html).
`SCRATCH_1`, `SCRATCH_2` and `PERSISTENT_1` take it; `PERSISTENT_2` does not, because FSx links that type to S3 only through data repository associations, so synth refuses an `import_path` on it.
Link a `PERSISTENT_2` file system with `data_repository_associations` instead ([Link FSx to S3 with Data Repository Associations](#link-fsx-to-s3-with-data-repository-associations)).
Automatic import needs the bucket in the file system's own Region, so link each Region's file system to a bucket in that Region.

**Deployment Types:**

- `SCRATCH_1`: Temporary storage, no replication (cheapest)
- `SCRATCH_2`: Temporary storage with better burst performance (recommended for most workloads)
- `PERSISTENT_1`: Persistent storage with data replication
- `PERSISTENT_2`: Latest persistent storage with higher throughput

**Example: a persistent file system with more throughput per TiB:**

```json
"fsx_lustre": {
  "enabled": true,
  "deployment_type": "PERSISTENT_2",
  "per_unit_storage_throughput": 500
}
```

**Per-Region settings:** `fsx_lustre_regions` holds an object per Region whose
keys override the global block for that Region only, for example
`"fsx_lustre_regions": {"us-west-2": {"enabled": true}}`. `gco stacks fsx enable
-r <region>` writes such an entry. `gco stacks fsx enable` writes the settings
it shows and removes the ones you leave out (an earlier import path, export
path or throughput, and the deprecated `node_group`) from the block it writes.
It keeps `file_system_type_version` and `data_repository_associations`, which it
has no options for, as they are.

**Removed setting:** earlier releases documented an `fsx_lustre.node_group`
block, but nothing ever read it: FSx workloads run on the EKS Auto Mode node
pools. A `node_group` key still validates, with a deprecation warning, and has
no effect; delete it (`gco stacks fsx enable` removes it).

### Link FSx to S3 with Data Repository Associations

A [data repository association](https://docs.aws.amazon.com/fsx/latest/LustreGuide/create-dra-linked-data-repo.html) links one directory of the file system to an S3 bucket or prefix.
FSx can [import](https://docs.aws.amazon.com/fsx/latest/LustreGuide/autoimport-data-repo-dra.html) the objects added to, changed in or deleted from the bucket, and [export](https://docs.aws.amazon.com/fsx/latest/LustreGuide/autoexport-data-repo-dra.html) the files written to the directory, without a data repository task.
Associations are the only way to link a `PERSISTENT_2` file system to S3, and `SCRATCH_2` and `PERSISTENT_1` file systems take them too.
List them in `fsx_lustre.data_repository_associations`, and the regional stack creates one [`AWS::FSx::DataRepositoryAssociation`](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-fsx-datarepositoryassociation.html) per entry on the Region's file system.
The shipped `cdk.json` has no such key, which means no association.

**Example: a `PERSISTENT_2` file system with two associations.**
The first imports a training data set; the second imports nothing and exports every file a job writes under `/results`:

```json
"fsx_lustre": {
  "enabled": true,
  "storage_capacity_gib": 2400,
  "deployment_type": "PERSISTENT_2",
  "data_repository_associations": [
    {
      "file_system_path": "/datasets",
      "data_repository_path": "s3://my-datasets-bucket/training"
    },
    {
      "file_system_path": "/results",
      "data_repository_path": "s3://my-results-bucket/runs",
      "auto_import": [],
      "auto_export": ["NEW", "CHANGED", "DELETED"],
      "batch_import_metadata_on_create": false
    }
  ]
}
```

| Key | Default | Accepted values |
|-----|---------|-----------------|
| `file_system_path` | required | A directory of the file system, such as `/datasets`: an absolute path of up to 4096 characters, without empty, `.` or `..` parts; a trailing slash makes no difference. `/` links the whole file system and must then be the only association. Two directories may not overlap: `/ns1` and `/ns1/sub` do, `/ns1` and `/ns10` do not |
| `data_repository_path` | required | `s3://bucket` or `s3://bucket/prefix`, read with a trailing slash as FSx does. Two may not overlap: in one bucket, no prefix may contain another |
| `auto_import` | `["NEW", "CHANGED", "DELETED"]` | The bucket events FSx imports automatically, any of `NEW`, `CHANGED` and `DELETED`; `[]` turns automatic import off |
| `auto_export` | `[]` | The file system events FSx exports to the bucket automatically, from the same three; off unless you list them, because export writes into the bucket |
| `batch_import_metadata_on_create` | `true` | Whether FSx imports the metadata of the objects already under the prefix when it creates the association |
| `imported_file_chunk_size_mib` | FSx's own, 1024 | 1 to 512000: how many MiB of an imported file FSx stores on one disk before it stripes the file onto the next |

Synth refuses, with the key's full path:

- more than 8 associations, which is the FSx limit for one file system;
- associations together with `import_path` or `export_path`: a file system links to S3 through its own paths or through associations, not both;
- associations on `SCRATCH_1` or with `file_system_type_version` `2.10`: FSx creates them on `SCRATCH_2`, `PERSISTENT_1` and `PERSISTENT_2` file systems running Lustre 2.12 or 2.15.

The checks apply whether or not `fsx_lustre` is enabled.
In a Region's `fsx_lustre_regions` entry the list replaces the global one, so `"data_repository_associations": []` there links nothing in that Region.

Rules synth cannot check:

- **Regions.** Automatic import needs the bucket in the file system's own Region; automatic export may write to a bucket in another Region.
  The global list applies to every Region's file system, so give each Region its own list, with buckets in that Region, in its `fsx_lustre_regions` entry (for example `"fsx_lustre_regions": {"us-west-2": {"data_repository_associations": [...]}}`).
  Synth cannot see a bucket's Region, but it warns when the file systems of two Regions would import automatically from the same bucket, which can work in one of them at most.
- **Encryption.** FSx works with buckets encrypted with S3-managed keys (SSE-S3) as they are.
  For a bucket encrypted with a customer managed KMS key (SSE-KMS), the key policy must allow the file system's FSx service-linked role to use the key; [Working with server-side encrypted Amazon S3 buckets](https://docs.aws.amazon.com/fsx/latest/LustreGuide/s3-server-side-encryption-support.html) has the policy statement.
- **Permissions.** FSx reaches the bucket through a service-linked role it creates for each file system, and for automatic import it adds an event notification named `FSx` to the bucket, which must stay as it is.
  The role that deploys the regional stack, the CDK bootstrap's CloudFormation execution role, needs `iam:CreateServiceLinkedRole`, `iam:AttachRolePolicy` and `iam:PutRolePolicy` on `arn:aws:iam::*:role/aws-service-role/s3.data-source.lustre.fsx.amazonaws.com/*`.
  [Adding permissions to use data repositories in Amazon S3](https://docs.aws.amazon.com/fsx/latest/LustreGuide/setting-up.html#fsx-adding-permissions-s3) lists them.
  The default CDK bootstrap gives that role `AdministratorAccess`, which includes them; a bootstrap with narrower execution policies must add them.

**Changing an association.**
Each association's CloudFormation logical ID comes from its `file_system_path`, so reordering the list changes nothing.
`auto_import`, `auto_export` and `imported_file_chunk_size_mib` change in place.
A change to `file_system_path`, `data_repository_path` or `batch_import_metadata_on_create` replaces the association, and CloudFormation creates the replacement before it deletes the original, which FSx refuses while the original still holds the directory or the prefix.
Make such a change in two deploys: remove the entry and deploy, then add the changed entry and deploy.
Removing an association, or the file system, drops the changes automatic export has not written yet; wait for the association's `AgeOfOldestQueuedMessage` metric to reach zero first ([monitoring automatic export](https://docs.aws.amazon.com/fsx/latest/LustreGuide/autoexport-data-repo-dra.html#monitoring-autoexport)).

**Where the files appear.**
The `gco-fsx-storage` claims mount the whole file system, so a job that mounts one at `/scratch`, as in [Using FSx in Jobs](#using-fsx-in-jobs), sees `/datasets` at `/scratch/datasets`.
A managed [AWS PCS](PCS.md) cluster in the Region mounts the same file system at `/scratch` too (with the default `storage.scratch: auto`), so its nodes see `/datasets` at `/scratch/datasets` as well.
`gco stacks fsx status` lists the associations with their defaults filled in, and `gco stacks fsx enable` keeps the list as it is.
FSx creates each association's directory owned by `root` with mode `0755`, so a job that runs as another user can read an imported directory but cannot write into an export directory until a directory there is made writable for it.
An init container that runs as `root` with every capability dropped can make one, since `root` owns the directory: `mkdir -p /scratch/results/<job> && chmod 1777 /scratch/results/<job>`, after which the job's own containers write there and FSx exports what they write.
`gco jobs submit` accepts such an init container (`job_validation_policy.manifest_security_policy.block_run_as_root` is `false` by default), but refuses one that adds capabilities, such as the `CHOWN` the init container of `examples/fsx-lustre-job.yaml` adds for `gco jobs submit-direct`.

### Using FSx in Jobs

Jobs can mount FSx storage using the pre-created PVC:

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: fsx-training-job
  namespace: gco-jobs
spec:
  template:
    spec:
      containers:
      - name: training
        image: your-training-image
        volumeMounts:
        - name: fsx-scratch
          mountPath: /scratch
        resources:
          requests:
            cpu: "4"
            memory: "16Gi"
      
      volumes:
      - name: fsx-scratch
        persistentVolumeClaim:
          claimName: gco-fsx-storage
      
      restartPolicy: Never
```

**Available PVCs:**

- `gco-fsx-storage` in `default` namespace
- `gco-fsx-storage` in `gco-jobs` namespace
- `gco-fsx-storage` in `gco-system` namespace

See `examples/fsx-lustre-job.yaml` for a complete example.

## Configure Valkey Cache

GCO can deploy an ElastiCache Serverless Valkey cache in each regional stack for low-latency key-value storage.
Use cases include prompt caching for inference, session state, feature stores, and shared state across pods.

The cache runs Valkey 9, the major version `VALKEY_MAJOR_ENGINE_VERSION` in `gco/stacks/constants.py` pins; ElastiCache Serverless applies minor and patch releases itself.

Enable via CLI:

```bash
# Enable Valkey
gco stacks valkey enable -y

# Enable with custom settings
gco stacks valkey enable --max-storage 10 --max-ecpu 10000 -y

# Check current status
gco stacks valkey status

# Disable
gco stacks valkey disable -y

# Redeploy to apply
gco stacks deploy-all -y
```

Or edit `cdk.json` directly:

```json
{
  "context": {
    "valkey": {
      "enabled": true,
      "max_data_storage_gb": 5,
      "max_ecpu_per_second": 5000,
      "snapshot_retention_limit": 1
    }
  }
}
```

| Setting | Default | Description |
|---------|---------|-------------|
| `enabled` | `false` | Enable/disable Valkey cache (`true` / `false`, [JSON booleans](#boolean-flags)) |
| `max_data_storage_gb` | 5 | Maximum data storage in GB, an integer of at least 1 (auto-scales from 1 GB) |
| `max_ecpu_per_second` | 5000 | Maximum ElastiCache Processing Units per second, an integer of at least 1000 (the cache's floor) |
| `snapshot_retention_limit` | 1 | Number of daily snapshots to retain, an integer of at least 0 |

Values of the wrong type, below their floor, and unknown keys fail `cdk synth`
with the key's full path.

After enabling, redeploy the regional stack:

```bash
gco stacks deploy gco-us-east-1 -y
```

### Using Valkey in Jobs

When Valkey is enabled, GCO creates a `gco-valkey` ConfigMap in `gco-jobs` with the endpoint and port. Reference it in your pod spec — no need to look up or hardcode endpoint URLs:

```yaml
env:
- name: VALKEY_ENDPOINT
  valueFrom:
    configMapKeyRef:
      name: gco-valkey
      key: endpoint
- name: VALKEY_PORT
  valueFrom:
    configMapKeyRef:
      name: gco-valkey
      key: port
```

The same manifest works in any region — the ConfigMap resolves to the local Valkey endpoint automatically.
The ConfigMap lives in `gco-jobs` only because that namespace's in-VPC egress rule (`allow-vpc-egress`) is the one path to the cache: `gco-system` and `gco-inference` pods can reach DNS, HTTPS and the Pod Identity Agent and nothing else (see [Network Security](ARCHITECTURE.md#network-security)).
To use Valkey from `gco-inference`, add a NetworkPolicy that admits egress to the cache's port and create your own ConfigMap there.

For use outside the cluster (scripts, Lambda functions), the endpoint is also stored in SSM at `/{project}/valkey-endpoint-{region}`.

See `examples/valkey-cache-job.yaml` for a complete working example.

## Configure Aurora pgvector

GCO can deploy an Aurora Serverless v2 PostgreSQL cluster with the [pgvector](https://github.com/pgvector/pgvector) extension in each regional stack for vector similarity search.
Use cases include RAG (retrieval-augmented generation), semantic search, embedding storage, and similarity queries for AI/ML workloads.

Aurora Serverless v2 supports scaling to 0 ACU — the cluster automatically pauses after a period of inactivity and resumes in ~15 seconds on the first connection.
You pay only for storage while paused.
This is ideal for dev/test environments and workloads that can tolerate a brief cold start.

Enable via CLI:

```bash
# Enable Aurora pgvector
gco stacks aurora enable -y

# Enable with custom settings
gco stacks aurora enable --min-acu 2 --max-acu 32 --deletion-protection -y

# Check current status
gco stacks aurora status

# Disable
gco stacks aurora disable -y

# Redeploy to apply
gco stacks deploy-all -y
```

Or edit `cdk.json` directly:

```json
{
  "context": {
    "aurora_pgvector": {
      "enabled": true,
      "min_acu": 0,
      "max_acu": 16,
      "backup_retention_days": 7,
      "deletion_protection": false
    }
  }
}
```

| Setting | Default | Description |
|---------|---------|-------------|
| `enabled` | `false` | Enable/disable Aurora pgvector (`true` / `false`, [JSON booleans](#boolean-flags)) |
| `min_acu` | 0 | Minimum Aurora Capacity Units, 0-256 in steps of 0.5 (0 = scale to zero / auto-pause) |
| `max_acu` | 16 | Maximum Aurora Capacity Units, 1-256 in steps of 0.5 and at least `min_acu` |
| `backup_retention_days` | 7 | Number of days to retain automated backups, 1-35 |
| `deletion_protection` | `false` | Enable deletion protection (recommended for production; `true` / `false`, [JSON booleans](#boolean-flags)) |

Values outside these ranges, of the wrong type, and unknown keys fail `cdk
synth` with the key's full path.

Set `min_acu` to `0.5` or higher to disable auto-pause and keep the cluster always warm.

After enabling, redeploy the regional stack:

```bash
gco stacks deploy gco-us-east-1 -y
```

### Using Aurora pgvector in Jobs

When Aurora pgvector is enabled, GCO creates a `gco-aurora-pgvector` ConfigMap in `gco-jobs` with the endpoint, port, secret ARN, and database name (only there, for the same reason as `gco-valkey`: `gco-jobs` is the one namespace whose egress reaches in-VPC endpoints).
Reference it in your pod spec:

```yaml
env:
- name: AURORA_ENDPOINT
  valueFrom:
    configMapKeyRef:
      name: gco-aurora-pgvector
      key: endpoint
- name: AURORA_PORT
  valueFrom:
    configMapKeyRef:
      name: gco-aurora-pgvector
      key: port
- name: AURORA_SECRET_ARN
  valueFrom:
    configMapKeyRef:
      name: gco-aurora-pgvector
      key: secret_arn
- name: AURORA_DATABASE
  valueFrom:
    configMapKeyRef:
      name: gco-aurora-pgvector
      key: database
```

Credentials are stored in AWS [Secrets Manager](https://docs.aws.amazon.com/secretsmanager/latest/userguide/intro.html).
Pods retrieve them using the ServiceAccountRole's [IRSA](https://docs.aws.amazon.com/eks/latest/userguide/iam-roles-for-service-accounts.html) permissions — no static credentials needed.
The same manifest works in any region because the ConfigMap resolves to the local Aurora endpoint automatically.

The cluster includes both a writer and a reader instance for high availability.
The reader auto-scales with the writer.
Use the `reader_endpoint` for read-heavy workloads (similarity searches, embedding lookups) and the `endpoint` for writes (inserts, DDL).

For use outside the cluster (scripts, Lambda functions), the endpoint is also stored in SSM at `/{project}/aurora-pgvector-endpoint-{region}`.

See `examples/aurora-pgvector-job.yaml` for a complete working example that creates the pgvector extension, an embeddings table with an HNSW index, and runs a similarity search.

## Configure AWS PCS

[AWS Parallel Computing Service](https://docs.aws.amazon.com/pcs/latest/userguide/what-is-service.html) is a second Slurm backend next to the in-cluster Slinky cluster: the same `/api/v1/slurm/*` routes, `gco slurm` commands and `slurm_*` MCP tools address it with `backend=pcs`, and both backends may be on in one Region.
The `pcs` block (with per-Region `pcs_regions` overlays, like `fsx_lustre_regions`) is validated at synth by `gco/pcs_config.py`; every key is documented in [PCS.md](PCS.md#configuration-reference).

```json
{
  "context": {
    "pcs": {
      "enabled": true,
      "mode": "managed",
      "managed": {
        "node_groups": [
          { "name": "gco-compute", "instance_types": ["c6i.large"], "max_nodes": 8 },
          { "name": "gpu", "instance_types": ["p5.48xlarge"], "ami": "dlami", "efa": true, "efa_interfaces": 32, "availability_zones": ["us-east-1a"], "max_nodes": 2 }
        ],
        "queues": [
          { "name": "gco", "node_groups": ["gco-compute"], "default": true },
          { "name": "gpu", "node_groups": ["gpu"] }
        ],
        "metrics": { "enabled": true }
      }
    }
  }
}
```

`gco stacks pcs enable|disable` edit the block (globally or as a `pcs_regions` overlay), `gco stacks pcs status` shows what is configured and deployed, and `gco stacks pcs preflight` checks the account before a deploy (`gco stacks deploy` runs it too).
`mode: existing` with `cluster_id` points the API at a cluster you already run instead.
The managed cluster mounts the regional EFS at `/home` and FSx for Lustre at `/scratch` where the Region has it, and `metrics.enabled` scrapes its Slurm metrics into the in-cluster Prometheus next to Slinky's.

## Configure SageMaker HyperPod

[Amazon SageMaker HyperPod](https://docs.aws.amazon.com/sagemaker/latest/dg/sagemaker-hyperpod.html) adds resilient GPU capacity to a regional cluster: the regional stack creates an EKS-orchestrated HyperPod cluster whose instance groups join the regional EKS cluster as nodes, with HyperPod's health monitoring and automatic node replacement behind them.
Work reaches the nodes through the `gco-hyperpod` Kueue queue or `gco inference deploy --capacity-type hyperpod`.
See [HYPERPOD.md](HYPERPOD.md) for the full reference.

```json
{
  "context": {
    "hyperpod": {
      "enabled": true,
      "availability_zone": "us-east-1b",
      "instance_groups": [
        { "name": "p5", "instance_type": "ml.p5.48xlarge", "instance_count": 4 }
      ]
    }
  }
}
```

`gco stacks hyperpod enable|disable` edit the block (globally or as a `hyperpod_regions` overlay), `gco stacks hyperpod status` shows what is configured and deployed, and `gco stacks hyperpod preflight` checks the account before a deploy (`gco stacks deploy` runs it too; `--skip-hyperpod-preflight` bypasses it).
`gco capacity find-training-plans` searches the SageMaker Training Plans an instance group can launch into (`instance_groups[].training_plan_arn`).

## Configure the Analytics Environment

The optional `<project>-analytics` stack, in the API Gateway Region, adds a
SageMaker Studio domain with Cognito sign-in, a Studio EFS file system for the
users' home directories, and an EMR Serverless application.
`gco analytics enable` turns it on and `gco stacks deploy gco-analytics`
deploys it; [ANALYTICS.md](ANALYTICS.md) covers what it provisions, its cost
and its users. The block, as shipped:

```json
"analytics_environment": {
  "enabled": false,
  "hyperpod": {"enabled": false},
  "canvas": {"enabled": false},
  "cognito": {"domain_prefix": null, "removal_policy": "destroy"},
  "efs": {"removal_policy": "destroy"}
}
```

| Key | Default | Description |
|-----|---------|-------------|
| `enabled` | `false` | JSON boolean. Adds the `<project>-analytics` stack to the app |
| `canvas.enabled` | `false` | JSON boolean. Attaches `AmazonSageMakerCanvasFullAccess` to the Studio execution role, which shows SageMaker Canvas in Studio (`gco analytics enable --canvas` sets it) |
| `cognito.domain_prefix` | `null` | Prefix of the Cognito hosted-UI domain; `null` uses `<project_name>-studio-<account>` |
| `cognito.removal_policy` | `destroy` | `destroy` deletes the Cognito user pool with the stack; `retain` keeps it |
| `efs.removal_policy` | `destroy` | `destroy` deletes the Studio EFS file system, with every home directory on it, when the stack is deleted; `retain` keeps it (see [Studio_EFS](ANALYTICS.md#k-studio_efs-and-the-studio-home-directory)) |
| `hyperpod.enabled` | `false` | Deprecated and ignored: the Studio execution role can already start SageMaker training jobs, and HyperPod capacity is the top-level `hyperpod` block |

The sub-blocks merge over their defaults, so
`"cognito": {"removal_policy": "retain"}` keeps the default domain prefix.

## Configure the Vector Store

GCO can provision a **globally replicated vector store**: a
`{project}-vector-store` [DynamoDB global table](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/GlobalTables.html)
with a native vector index over an S3-ingested document corpus. Drop
`.txt`/`.md`/`.jsonl` files under the corpus prefix of the always-on
cluster-shared bucket (or run `gco vector ingest`), and an S3-triggered
Lambda chunks each document, embeds it with the configured
[Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/what-is-bedrock.html)
text-embedding model, and writes the vectors once — global-table
replication then fans the corpus (and its index) out to every deployment
region, so workloads and `gco vector search` read from their own region.

The feature is **off by default** and enabled in `cdk.json`:

```json
{
  "context": {
    "vector_store": {
      "enabled": true,
      "dimensions": 1024,
      "distance_function": "COSINE",
      "embedding_model_id": "amazon.titan-embed-text-v2:0",
      "replica_regions": [],
      "corpus_prefix": "vector-corpus/"
    }
  }
}
```

Then deploy the global stack (`gco stacks deploy gco-global -y`) and the
regional stacks (`gco stacks deploy-all -y`) to roll out the ConfigMaps and
workload IAM grants. After the first enabled deploy the vector index takes
several minutes to build; `gco vector status` shows where things stand, and
searches answer a "still building" hint until it is ACTIVE.

| Key | Default | Description |
|-----|---------|-------------|
| `enabled` | `false` | Provision the table, index, ingest pipeline, and regional wiring |
| `dimensions` | `1024` | Embedding width the ingest Lambda and `gco vector search` embed at. **One-way door**: immutable after index creation and must match the embedding model's output width |
| `distance_function` | `COSINE` | Similarity metric (`COSINE`, `DOT_PRODUCT` or `EUCLIDEAN`); immutable after index creation |
| `embedding_model_id` | `amazon.titan-embed-text-v2:0` | Bedrock embedding model for ingest and queries (the ingest Lambda, `gco vector search` and the pods' `gco-vector-store` ConfigMap), as a foundation-model id (`provider.model[:version]`; the stacks grant `bedrock:InvokeModel` on `foundation-model/<id>`). Deliberately independent of mission memory's `bedrock.embedding_model_id` |
| `replica_regions` | `[]` | Regions to replicate into. Empty means "follow `deployment_regions.regional`", minus the global region (the primary) |
| `corpus_prefix` | `vector-corpus/` | S3 key prefix on the cluster-shared bucket watched by the ingest Lambda, and where `gco vector ingest` uploads |

The global stack publishes `corpus_prefix`, `embedding_model_id` and `dimensions` as SSM parameters next to the table and index names (see [Using the Vector Store in Jobs](#using-the-vector-store-in-jobs)), from the same deploy that configures the ingest Lambda.
`gco vector` reads them there, not from your checkout's `cdk.json`, so a change reaches the CLI when the global stack is deployed.

Ingest limits, per object (constants in `lambda/vector-ingest/handler.py`;
none of them is configurable):

| Limit | Value | What happens past it |
|-------|-------|----------------------|
| Object size (`MAX_OBJECT_BYTES`) | 4 MiB (4,194,304 bytes) | Refused as `too_large` before its body is read |
| Chunks (`MAX_CHUNKS_PER_OBJECT`) | 500 | Refused as `too_large` before any Bedrock call |
| Chunk size (`MAX_CHUNK_CHARS`) | 2,000 characters | `.txt`/`.md` paragraphs are packed up to it and longer ones split at it; a `.jsonl` record longer than it fails the object |
| Time left before a chunk (`TIME_RESERVE_MS`) | 30 s of the 5-minute invocation | The object stops as `out_of_time`; its retry starts again from chunk 0 |

500 chunks of up to 2,000 characters is about 1 MB of text, so the chunk
limit is the one a long document meets first: split it into several
objects. A refused object writes nothing; the Lambda logs the reason in its
one-line JSON summary, and after Lambda's own retries the S3 event lands in
the ingest dead-letter queue (14 days) for replay.

Cost model: the table is on-demand, so a mostly idle corpus costs storage
plus per-request reads — but **every write is replicated**, so ingesting a
corpus pays one write per chunk per region (plus one Bedrock embedding call
per chunk, paid once). Storage is billed per region. Adding
`replica_regions` multiplies the write and storage sides accordingly; the
read side is what you are buying — local-latency similarity search with no
per-region infrastructure to run.

### Vector store or Aurora pgvector?

GCO ships two vector-search options because they sit at opposite ends of
the operational spectrum:

| | Vector store (`vector_store`) | Aurora pgvector (`aurora_pgvector`) |
|---|---|---|
| Data model | Document corpus: chunks + vectors, one index, similarity + inline source filter | Full PostgreSQL: SQL, joins, HNSW/IVF indexes, transactions, any schema |
| Scope | One global table, replicated to every deployment region | One cluster per regional stack, VPC-local |
| Ingestion | Managed: S3 drop → Lambda chunks/embeds/writes | Yours: jobs create tables, embed, and insert |
| Access | IAM only (DynamoDB + Bedrock APIs), from pods, the CLI, or anything with credentials | In-VPC network access + Secrets Manager credentials |
| Idle cost | Storage + on-demand requests (serverless) | Aurora Serverless v2 ACU floor per region |
| Fits | Shared reference corpus (runbooks, docs, procedures) read everywhere | Workload-owned embeddings with relational needs and heavy in-region write traffic |

Rule of thumb: if the question is "let every region search these
documents", use the vector store; if it is "my workload needs a real
database that also does vectors", use Aurora pgvector.

### Using the Vector Store in Jobs

When enabled, GCO creates a `gco-vector-store` ConfigMap in each workload
namespace carrying the table name, index name, embedding-model contract,
and the cluster's own region (pods query their local replica):

```yaml
env:
- name: VECTOR_TABLE
  valueFrom:
    configMapKeyRef:
      name: gco-vector-store
      key: table_name
- name: VECTOR_INDEX
  valueFrom:
    configMapKeyRef:
      name: gco-vector-store
      key: index_name
- name: VECTOR_EMBEDDING_MODEL
  valueFrom:
    configMapKeyRef:
      name: gco-vector-store
      key: embedding_model_id
- name: VECTOR_REGION
  valueFrom:
    configMapKeyRef:
      name: gco-vector-store
      key: region
```

The shared workload role carries read-only grants (`dynamodb:SearchVectors`,
`GetItem`, `Query` on the local replica, plus `bedrock:InvokeModel` on the
embedding model so pods can embed their own query text). Writes belong
exclusively to the ingest Lambda — a compromised workload cannot poison the
corpus. Query vectors must come from the ConfigMap's `embedding_model_id`
at the ConfigMap's `dimensions`; vectors from any other model or width are
not comparable to the stored corpus.

For use outside the cluster, the names and settings are also in SSM in
the global region: `/{project}/vector-store-table-name`,
`/{project}/vector-store-index-name`,
`/{project}/vector-store-corpus-prefix`,
`/{project}/vector-store-embedding-model-id` and
`/{project}/vector-store-dimensions`. `gco vector search` wraps the whole
path.

### Corpus lifecycle and limits

- **Re-uploading a document overwrites its chunks in place** — chunk ids
  are deterministic, so S3's at-least-once event delivery and repeated
  ingests are safe.
- **Deleting an S3 object does not delete its items.** The store is
  additive; remove stale content by re-creating the corpus (empty the
  prefix, re-upload, re-ingest) or by deleting items directly.
- **A shrinking document leaves tail chunks behind** until the corpus is
  re-ingested.
- **Embedding-model drift means re-ingesting.** Vectors are only
  comparable to vectors from the model that wrote them; every item records
  its `embedding_model_id` for exactly this audit. The monthly dependency
  scan tracks `vector_store.embedding_model_id` and repeats this caveat
  when it flags a newer same-family model.
- `dimensions` and `distance_function` are immutable after index creation;
  changing either means destroying and re-creating the store (and
  re-ingesting).

## Configure Mission Memory

[Mission memory](MISSION.md#mission-memory) gives the Mission engine recall
across sessions: the global stack creates a `{project}-mission-memory` DynamoDB
table with a vector index over embedded mission directives, and every mission
that ends with a verdict writes one item to it. Memories are shared by everyone
who runs missions against the deployment. It is on by default:

```json
"mission_memory": {
  "enabled": true,
  "retention_days": 365,
  "distance_function": "COSINE",
  "top_k": 3
}
```

| Key | Default | Description |
|-----|---------|-------------|
| `enabled` | `true` | JSON boolean. `false` removes the table and its index from the global stack, and CloudFormation deletes the table with the memories in it |
| `distance_function` | `COSINE` | `COSINE`, `DOT_PRODUCT` or `EUCLIDEAN`: the index's similarity metric, fixed when the index is created |
| `retention_days` | `365` | Positive integer. The DynamoDB TTL, in days, of each memory item Mission writes; items already written keep theirs |
| `top_k` | `3` | Integer from 1 to 100. How many similar past missions a search returns when it does not ask for a count: the engine's sampling prompt, `gco mission memory search` without `--top-k`, and the `mission_memory_search` tool without `top_k`. DynamoDB returns at most 100 results per vector search (a [`SearchVectors` quota](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ServiceQuotas.html#limits-vector-indexes) that cannot be raised), so a larger value fails validation |
| `dimensions` | — | Retired: `cdk synth` warns and ignores it. The index is 1024 dimensions wide, the width Mission embeds directives and queries at, whatever this says |

The global stack publishes `top_k` and `retention_days` as SSM parameters, and Mission reads them there, so a change takes effect when you deploy the global stack; see [Mission memory](MISSION.md#mission-memory).
Changing `distance_function` after the index exists means deleting and recreating the index.
The embedding model is `bedrock.embedding_model_id`; see [Bedrock Model Selection](#bedrock-model-selection).

## Configure Mission Session Retention

With `GCO_MISSION_STATE_BACKEND=dynamodb`, Mission keeps its sessions in the global stack's `{project}-missions` DynamoDB table ([Session Lifecycle and Backends](MISSION.md#session-lifecycle-and-backends)).
A finished session expires on its own:

```json
"mission_state": {
  "retention_days": 90
}
```

| Key | Default | Description |
|-----|---------|-------------|
| `retention_days` | `90` | Integer from 1 to 3650. Days a finished session (`completed`, `terminated` or `failed`) stays in the table, counted from its `ended_at`, before DynamoDB's TTL deletes it. Pending, running and paused sessions never expire |

The global stack publishes the value as the SSM parameter `/<project>/mission-state-retention-days`.
Mission reads it the first time a process saves a finished session, so a change takes effect for sessions saved after you deploy the global stack (`gco stacks deploy <project>-global`); a running MCP server keeps the value it read until it restarts.
The filesystem backend keeps every session until you delete it.

## Infrastructure Version Constants

All pinned infrastructure versions — EKS add-on versions, Lambda runtime, Aurora PostgreSQL engine version, ElastiCache Valkey major engine version — are centralised in `gco/stacks/constants.py`.
This is the single source of truth for version-pinned components.

When updating a version:

1. Edit the constant in `gco/stacks/constants.py`
2. Run `pytest tests/test_regional_stack.py` to verify synthesis
3. Run `pytest tests/test_nag_compliance.py` to verify compliance
4. Redeploy with `gco stacks deploy-all -y`

The monthly `deps-scan` workflow (`.github/scripts/dependency_scan.py`) checks these constants against the latest available versions and opens a GitHub issue when updates are available.

## Bedrock Model Selection

GCO uses an Amazon Bedrock model for three optional, **advisory** features:

- **Mission sampling** — the goal-directed Mission engine can ask a model for strategy-revision rationales and final-report lessons (`gco mission ...`).
- **Capacity advisor** — `gco capacity ai-recommend` and `gco capacity predict` send capacity data to a model for a placement/timing recommendation, and the `ai_recommend` MCP tool does the same.
- **Mission memory embedding** — [mission memory](MISSION.md#mission-memory) embeds directives with a separate text-embedding model (`context.bedrock.embedding_model_id`, stock value `amazon.titan-embed-text-v2:0`) to write and query the mission-memory vector index.

Both default to **Anthropic Claude Opus 5.6** through its system-defined global
cross-Region inference profile (`global.anthropic.claude-opus-5-6`). It is the
default because:

- The global profile maximizes throughput by allowing Bedrock to route across
  supported worldwide Regions. Choose a geography-scoped profile instead when
  your workload has data-residency constraints.
- It is Anthropic's most capable Opus model for long-running agentic work,
  which is what both features ask of it — placement reasoning over live
  capacity data, and Mission strategy revision.
- The stock `cdk.json` configuration runs Claude
  [adaptive thinking](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-messages-adaptive-thinking.html)
  at `high` effort, where Claude decides per request how much to think (on
  Opus 5.6 adaptive thinking is always on; the effort level is the only
  reasoning control, and the model's own default is `medium`). GCO translates
  that setting to Converse `thinking` + `output_config` fields and skips the
  leading `reasoningContent` block when reading the final answer.

> **One-time setup:** Anthropic models require a **first-time-use (FTU) case
> form** per AWS account before the first invocation. See
> [Accepting the Anthropic first-time-use form](#accepting-the-anthropic-first-time-use-form)
> below — this is a prerequisite for the stock default.
>
> **Cost and latency:** reasoning tokens are billed as output tokens. High
> effort can materially increase latency and token usage. Claude removed
> `temperature`, `top_p`, and `top_k` starting with Opus 4.7, so GCO omits
> those controls for the canonical default. GCO also sets no `maxTokens` cap
> on any of its Bedrock requests: the Converse default — the model's own
> maximum output length — applies, so reasoning plus the final answer are
> never cut off by a GCO-imposed limit. A cap is opt-in for code that calls
> the shared helpers directly, and a response that still hits the model's own
> ceiling surfaces as an explicit truncation error rather than a confusing
> JSON-parse failure.
>
> These Bedrock features are advisory and degrade gracefully.
> When no model is reachable (no credentials, model not enabled, or access denied) the Mission engine falls back to its deterministic templates and the capacity advisor surfaces a clear error.
> Core orchestration never depends on Bedrock.
> The one exception is the Anthropic FTU form: because it is a permanent account-setup gap rather than a transient fault, it is reported as an error instead of being absorbed by a fallback.

### Accepting the Anthropic first-time-use form

Anthropic asks every AWS account (or organization) to submit a one-time
**use case details** form before it may invoke any Anthropic model, including
the stock default. It is required **once per account or organization** across
all commercial Regions — opt-in Regions require it again — and it does not
apply to Anthropic models reached through the `bedrock-mantle` endpoint. Until
it is submitted, Bedrock rejects every Anthropic invocation with error code
[`FTUFormNotFilled`](https://docs.aws.amazon.com/bedrock/latest/userguide/troubleshooting-api-error-codes.html)
(HTTP 404).

GCO treats that specific code as a **hard error, never a silent fallback**.
Every other Bedrock failure is potentially transient, so the advisory features
degrade gracefully; a missing FTU form is a permanent, account-scoped
misconfiguration that would fail identically on every retry, so degrading
quietly would hide a one-line fix. Instead:

- `gco capacity ai-recommend` and `gco capacity predict` print the remediation
  and exit non-zero.
- `gco mission scaffold-criteria --use-sampling` reports it rather than
  scaffolding deterministic criteria.
- A Mission run fails on the iteration that first samples, rather than
  completing on deterministic templates as though sampling had been optional.
- `scripts/capture_scaffold_fixtures.py` stops on the first occurrence instead
  of repeating the same failure for every Anthropic model.

**Option 1 — console (usual route).** In the
[Amazon Bedrock console](https://console.aws.amazon.com/bedrock/), open
**Model access**, request access to the Anthropic model, and complete the use
case details form.

**Option 2 — CLI/API (for automation).** Submit the form with
[`PutUseCaseForModelAccess`](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_PutUseCaseForModelAccess.html).
The CLI takes the same JSON, base64-encoded, and needs AWS CLI v2.27.42 or
later:

```bash
aws bedrock put-use-case-for-model-access \
  --form-data "$(printf '%s' '{
    "companyName": "Example Corp",
    "companyWebsite": "https://example.com",
    "intendedUsers": "0",
    "industryOption": "Software",
    "otherIndustryOption": "",
    "useCases": "Internal GPU capacity placement advice and agent evaluation."
  }' | base64)"
```

`intendedUsers` is `0` (internal), `1` (external), or `2` (both). Confirm
access afterwards — `AVAILABLE` means the model is usable:

```bash
aws bedrock get-foundation-model-availability --model-id anthropic.claude-opus-5-6
```

The full field reference (including length limits) is in the AWS guide on
[model access](https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html).

**Prefer to skip the form entirely?** Point GCO at a first-party Amazon model,
which needs no FTU form, using any of the override paths below — for example
`--model global.amazon.nova-2-lite-v1:0`, or by changing
`context.bedrock.mission_default_model_id` and
`context.bedrock.capacity_advisor_default_model_id` in `cdk.json`. GCO keeps
the Nova `reasoningConfig` translation, so those defaults remain fully
supported.

### Choosing a different model

You may need a specific model for **regulatory, data-residency, model-governance, or cost** reasons — for example an approved-model allowlist, a mandated Region, or a required provider.
You can override the default without changing code, at three levels (highest precedence first):

**1. Per command (CLI / MCP)**

```bash
# Capacity advisor — pass any model or inference-profile id enabled in your account
gco capacity ai-recommend -w "Fine-tune a 13B model" --model us.anthropic.claude-sonnet-4-6
gco capacity predict -i p5.48xlarge -r us-east-1 --model us.amazon.nova-pro-v1:0

# Mission engine (the mission commands need GCO_ENABLE_MISSION=true)
gco mission run --directive "Find documentation about inference endpoints." \
  --tool-allowlist find_docs --bedrock-model-id us.meta.llama3-3-70b-instruct-v1:0
```

The capacity advisor calls Bedrock in `ai-recommend --bedrock-region`, else
`AWS_REGION`, else `AWS_DEFAULT_REGION`, else the CLI's default Region (`gco -r`),
not in the Region `-r` names after the subcommand, so a geography-scoped profile
such as `eu.amazon.nova-pro-v1:0` needs a `--bedrock-region` (or, for `predict`,
an `AWS_REGION`) in that geography.

The `ai_recommend` MCP tool takes the same overrides as `model="..."` and
`bedrock_region="..."` arguments; omit them to use the defaults.

**2. Per environment (env vars)** — the first two apply to Mission; the
remaining controls select an Autopilot engine/model for one environment:

```bash
export GCO_MISSION_BEDROCK_MODEL_ID="us.anthropic.claude-sonnet-4-6"
export GCO_MISSION_BEDROCK_REGION="eu-west-1"                    # default: us-east-1
export GCO_AUTOPILOT_MODEL="us.anthropic.claude-sonnet-4-6"      # shared/Claude model
export GCO_AUTOPILOT_ENGINE="codex"                              # or "opencode"
export GCO_AUTOPILOT_CODEX_MODEL="global.openai.gpt-6.2-sol"     # Codex-specific
export GCO_AUTOPILOT_OPENCODE_MODEL="global.moonshotai.kimi-k3"  # OpenCode-specific
```

**3. Change the defaults for everyone** — from a writable checkout, use the managed-config commands for every generation/session default:

```bash
gco stacks bedrock set-mission-model global.anthropic.claude-opus-5-6 -y
gco stacks bedrock set-capacity-advisor-model global.anthropic.claude-opus-5-6 -y
gco stacks bedrock set-claude-code-model us.anthropic.claude-sonnet-4-6 -y
gco stacks bedrock set-codex-model global.openai.gpt-6.2-sol -y
gco stacks bedrock set-codex-reasoning-effort xhigh -y
gco stacks bedrock set-opencode-model global.moonshotai.kimi-k3 -y
```

| File | Keys |
|------|------|
| `cdk.json` | `context.bedrock.mission_default_model_id` (Mission sampling) and `context.bedrock.capacity_advisor_default_model_id` (capacity advisor), sharing `context.bedrock.generation_reasoning.effort` |
| `cdk.json` | `context.bedrock.claude_code_default_model_id` (the model `gco autopilot` hands to Claude Code) |
| `cdk.json` | `context.bedrock.codex_default_model_id` and `context.bedrock.codex.reasoning_effort` (the reviewed Codex model/effort pair) |
| `cdk.json` | `context.bedrock.opencode_default_model_id` (the model `gco autopilot --engine opencode` hands to OpenCode; the shipped Kimi K3 profile reasons on its own, so there is no effort sibling) |
| `cdk.json` | `context.bedrock.embedding_model_id` (the text-embedding model [mission memory](MISSION.md#mission-memory) uses for its vector index) |

Each consumer has its own key, deliberately independent, so repointing one
feature never silently repoints another. The six managed setters above are
validated, atomic, idempotent, and audited; each changes only its target leaf
and preserves every sibling. In particular, the Codex model and reasoning
effort are separate managed edits so neither replaces the other—review the pair
together when changing model families. An explicit Codex model override bypasses
the canonical pair and omits its effort. Edit `generation_reasoning` and the
one-way-door embedding key directly only when changing those broader contracts.
The same `cdk.json` is shipped as package data so installed CLI and MCP entry
points retain the defaults outside a source checkout; managed writes
intentionally require a writable checkout or an explicit writable
`--config-path`.

Two keys are retired. `context.bedrock.default_model_id`, the pre-v6 key that
set both the Mission and the capacity-advisor model, is now
`mission_default_model_id` plus `capacity_advisor_default_model_id`;
`context.bedrock.thinking` is now `generation_reasoning`, with the same
`effort` value. `cdk synth` accepts both keys, but while either is in the
file, Mission sampling and the capacity advisor stop with these rename
instructions when they read their defaults, instead of ignoring the key.

The embedding key carries a **one-way-door coupling**: Mission asks the model for 1024-dimension vectors (Titan Text Embeddings V2's default width), the mission-memory vector index is created at that width, which is immutable after index creation, and query vectors must come from the same model as the stored ones or similarity results are meaningless.
A replacement model must therefore support 1024-dimension output, and changing the model means recreating the index and re-embedding stored items (`gco mission memory backfill`), so think once before repointing it.
`tests/test_default_bedrock_model_consistency.py` guards the resolver,
per-consumer accessors, package-data declaration, inference-profile shape,
reasoning translation, and captured fixture.

The canonical generation-reasoning setting applies only when the selected model id is one
of the configured generation defaults, and it is translated into whichever reasoning dialect
that model speaks — Claude adaptive `thinking` + `output_config` for Opus 4.6+,
Sonnet 4.6, and the Mythos/Fable lines, or Nova 2 `reasoningConfig` for Nova 2
profiles. A per-call or environment override, or a default in neither dialect
(including pre-4.6 Claude models, which require the legacy
`thinking.type: "enabled"` form), keeps that caller's normal inference controls
and receives no reasoning fields.

Resolution order (Mission sampling): `--bedrock-model-id` flag → `GCO_MISSION_BEDROCK_MODEL_ID` → `cdk.json` `context.bedrock.mission_default_model_id`.
Resolution order (capacity advisor): `--model` flag / MCP `model=` → `cdk.json` `context.bedrock.capacity_advisor_default_model_id`.

Resolution order (Claude Code Autopilot): `--model` / `-m` →
`GCO_AUTOPILOT_MODEL` → `context.bedrock.claude_code_default_model_id`.
Resolution order (Codex Autopilot): `--model` / `-m` →
`GCO_AUTOPILOT_CODEX_MODEL` → `GCO_AUTOPILOT_MODEL` →
`context.bedrock.codex_default_model_id`; the canonical
`context.bedrock.codex.reasoning_effort` is omitted whenever a model override
wins. Resolution order (OpenCode Autopilot): `--model` / `-m` →
`GCO_AUTOPILOT_OPENCODE_MODEL` → `GCO_AUTOPILOT_MODEL` →
`context.bedrock.opencode_default_model_id`; OpenCode addresses the result as
`amazon-bedrock/<model-id>` and declares it in the generated config so a model
newer than OpenCode's catalog still launches. See
[Autopilot → Choosing a Model](AUTOPILOT.md#choosing-a-model-and-reasoning).

### What to check when choosing a model

- **Access** — the model (or its cross-Region inference profile) must be enabled in your account and reachable from the configured Region.
  Third-party models may require AWS Marketplace subscription permissions and, for Anthropic, the [FTU form](#accepting-the-anthropic-first-time-use-form).
  See the AWS guide on [model access](https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html).
- **Reasoning dialect** — GCO translates `context.bedrock.generation_reasoning.effort` for Claude adaptive-thinking models and Nova 2 profiles.
  Another family still works; it simply receives no reasoning fields, so set an effort the model actually supports or accept its default.
- **Inference profile vs base id** — GCO pins a system-defined **global
  inference profile** id (`global.`) for maximum throughput. Global profiles
  may route worldwide; use a geography-scoped profile (`us.`, `eu.`, `jp.`,
  etc.) where a residency boundary is required. Prefer a profile id over a
  bare model id where one exists.
- **Converse API support** — GCO calls the Bedrock **Converse** API, so the model must support it (the defaults and every entry in the curated set in `scripts/capture_scaffold_fixtures.py` do).
  Some lines reject individual sampling controls — OpenAI GPT, xAI Grok, and Moonshot AI Kimi K3 refuse `temperature`, and Amazon Ergo 1.0 refuses `temperature`, `topP` and `stopSequences` — and the shared request builder in `gco/bedrock.py` drops those fields for the verified lines so Mission and the capacity advisor keep working with them.

### Staying current

The monthly **deps-scan** workflow compares the pinned default against the
newest system-defined inference profile in the *same scope and model family*
(for example, a newer global Anthropic Claude Opus release) and opens a GitHub
issue when one is available. It will not cross-suggest a geographic profile, another
tier, or another provider. It uses read-only Bedrock list permissions on the CI
OIDC role; see [CI documentation](../.github/CI.md#dependency-scan-script) and
`.github/scripts/dependency_scan.py`.

## CDK-nag Compliance

GCO runs five [cdk-nag](https://github.com/cdklabs/cdk-nag) v3 rule packs through CDK's policy-validation framework.
These are automated infrastructure checks, not certifications; passing them does not by itself establish regulatory compliance.

### Enabled Frameworks

The following rule packs are returned by `nag_validation_plugins()` in `gco/stacks/nag_suppressions.py` and registered in `app.py` with `cdk.Validations.of(app).add_plugins(...)`:

| Rule pack | Focus |
|-----------|-------|
| AWS Solutions | AWS architecture best practices |
| HIPAA Security | Findings mapped to HIPAA Security Rule controls |
| NIST 800-53 Rev 5 | Findings mapped to NIST controls |
| PCI DSS 3.2.1 | Findings mapped to PCI DSS controls |
| Serverless | Serverless architecture best practices |

### Customizing Suppressions

Finding acknowledgments are centralized in `gco/stacks/nag_suppressions.py`.
The removed cdk-nag v2 `NagSuppressions` and `NagPackSuppression` APIs are not available.
GCO uses `acknowledge_nag_findings()`, which records cdk-nag v3 acknowledgment metadata on the narrowest relevant construct.

Each acknowledgment must include a rule ID and a specific justification.
Array-style findings such as `AwsSolutions-IAM5[Resource::*]` also require every exact finding detail in `appliesTo`; cdk-nag v3 does not apply regex or bare-ID fallback matching to those details.

### Adding New Suppressions

Place the acknowledgment next to the construct that owns the intentional finding, or add a focused helper in `nag_suppressions.py`:

```python
from gco.stacks.nag_suppressions import acknowledge_nag_findings

acknowledge_nag_findings(
    my_role,
    [
        {
            "id": "AwsSolutions-IAM5",
            "reason": (
                "The service's read-only Describe API does not support "
                "resource-level permissions; this role uses it only for ..."
            ),
            "appliesTo": ["Resource::*"],
        }
    ],
)
```

Scope acknowledgments to the resource or role whenever possible. An acknowledgment on a stack applies to all descendants and can hide unrelated findings.

### Disabling Compliance Checks

Disabling rule packs weakens the policy-validation gate and is not recommended.
If a deployment intentionally excludes one, edit the list returned by `nag_validation_plugins()` rather than using the removed `cdk.Aspects` registration pattern:

```python
def nag_validation_plugins(scope, *, verbose=True):
    return [
        AwsSolutionsChecks(scope, verbose=verbose),
        HIPAASecurityChecks(scope, verbose=verbose),
        NIST80053R5Checks(scope, verbose=verbose),
        PCIDSS321Checks(scope, verbose=verbose),
        # ServerlessChecks(scope, verbose=verbose),  # intentionally excluded
    ]
```

`app.py` should continue registering the resulting plugins with:

```python
cdk.Validations.of(app).add_plugins(*nag_validation_plugins(app, verbose=True))
```

## How cdk.json Is Validated

`cdk synth`, and every `gco stacks` command that synthesizes, validates the
whole `context` block before it builds a stack, so a value AWS would reject
fails with the key's full path (`fsx_lustre_regions.us-west-2.enabled`)
instead of failing halfway through a deploy.

### Blocks and keys

- A block such as `cluster_observability` must be a JSON object. Earlier
  releases read a scalar such as `"cluster_observability": false` as a
  missing block, so its defaults applied and observability stayed on; now the
  synth fails. Write `{"enabled": false}` instead.
- A key that a block does not define fails the synth with its full path and
  the keys the block accepts, so a typo such as
  `cost_monitoring.reports.interval` is caught instead of silently keeping the
  default. `_comment*` keys are allowed in every block.
- A key that no longer takes effect still validates, with a warning that
  names it and says what to do; nothing reads its value. These are
  `alb_config` (`gateway_health_check` configures the platform ALB),
  `fsx_lustre.node_group` (`gco stacks fsx enable` removes it),
  `manifest_processor.image` (the stack builds that image itself),
  `global_accelerator.health_check_grace_period`,
  `global_accelerator.health_check_timeout`, and `images.removal_policy`,
  `images.empty_on_delete` and `images.lifecycle` (no stack creates or
  deletes the `<project_name>/*` ECR repositories: the gco CLI creates them,
  they survive a destroy, and `gco images init` applies its own lifecycle
  policy; `gco images delete-repo <name> --force -y` deletes a repository and
  `gco images lifecycle set` changes its policy),
  `api_gateway.regional_api_enabled` (callers reach the global
  API and every regional bridge with their own `execute-api:Invoke`
  permission), `analytics_environment.studio.user_profile_name_prefix`
  (never applied; each Studio user profile is named after its Cognito
  username), `mission_memory.dimensions` (Mission embeds at 1024 dimensions
  and the index is created at that width, whatever it says), and
  `cluster_observability.grafana.admin_user` (never passed to Grafana; the
  admin account is `admin`). A deprecated key set to `null` draws no warning,
  since CDK drops `null` context values.
- The per-Region overlays (`fsx_lustre_regions`, `pcs_regions`,
  `hyperpod_regions`) are keyed by Region name. A name that is not an AWS
  Region fails; a real Region that is not in `deployment_regions.regional`
  draws a warning, because no stack reads it until the Region is added (which
  is how a Region is staged).
- A top-level key in GCO's `snake_case` style that GCO does not read draws a
  warning, because it is most likely a misspelt block. Keys of the CDK itself
  (`@aws-cdk/...`, `aws:cdk:...`) are not checked.
- Numbers must be numbers: `true` is not accepted where an integer belongs.
  `tags` values must be strings, and `kubernetes_version` is a quoted
  `"<major>.<minor>"` string such as `"1.37"` (a JSON number `1.30` would read
  as `1.3`).

### Value checks

A value that AWS or the stacks would refuse fails the synth with the key's path and what the key accepts, before any stack changes:

| What fails | Fix |
|---|---|
| `global_accelerator.name` outside the CreateAccelerator rule (1-64 letters, digits, periods and hyphens, not starting or ending with a period or hyphen) | Fix the name, or leave it out for `<project_name>-accelerator` |
| `global_accelerator.health_check_path` other than `/api/v1/health`, `/healthz`, `/readyz` or `/metrics` (a query string is allowed); every other path needs authentication, so every probe failed | Use `/api/v1/health`, the default |
| `eks_cluster.public_access_cidrs` as a string (it was split into characters) or with an entry that is not an IPv4 CIDR | Write a list: `["203.0.113.7/32"]` |
| An `fsx_lustre` value FSx rejects: deployment type, storage capacity (1200, 2400, then multiples of 2400, or 3600 for `SCRATCH_1`), Lustre version, `per_unit_storage_throughput` outside the type's values (`PERSISTENT_1` 50/100/200, `PERSISTENT_2` 125/250/500/1000), a non-`s3://` path, an `export_path` without an `import_path` in the same bucket | Use a value the message lists. `PERSISTENT_2` without a throughput now gets 250, its own default, instead of 200, which FSx rejects |
| `valkey` limits below their minimums (`max_data_storage_gb` 1, `max_ecpu_per_second` 1000, `snapshot_retention_limit` 0) or `aurora_pgvector` capacity outside 0-256 (`max_acu` from 1) in steps of 0.5, `max_acu` below `min_acu`, or `backup_retention_days` outside 1-35 | Use a value in range |
| A `cluster_observability` `persistence_size` (Grafana, Prometheus, Alertmanager or MLflow) that is not a positive Kubernetes quantity, such as `"10GB"` | Write a quantity: `"10Gi"`, `"500Mi"` |
| A `helm.slurm` partition larger than `resource_quota` after its defaults are merged in | Shrink the partition or raise `resource_quota` |
| `vector_store.embedding_model_id` that is not a Bedrock foundation-model id (`provider.model[:version]`) | Use the model id, for example `amazon.titan-embed-text-v2:0`; surrounding spaces are removed |
| `helm.argocd.gitops.repo_url` that does not start with `https://`, `ssh://` or `git@` (such as `http://host/repo.git`) | Use an `https://` or `ssh://` URL |
| A `gateway_health_check` value the load balancer rejects: interval 5-300 seconds, timeout 2-120 and below the interval, thresholds 2-10 | Use a value in range, or leave the block out for 15 / 5 / 2 / 2 |

### Boolean flags

Write flags such as `enabled` as JSON booleans, `true` or `false`, without
quotes. Earlier releases read the `enabled` flags of `fsx_lustre` (and its
`fsx_lustre_regions` overlays), `valkey`, `aurora_pgvector`,
`cluster_observability.mlflow`, `queue_processor`, `drift_detection`,
`mcp_server`, `volcano_image_mirror`, `images.replication` and the `helm`
charts by truthiness, so a quoted `"false"`, like every non-empty string,
turned the feature on. So that an upgrade never turns off a feature that has
been running:

- `"true"` in any case still reads as `true`, with a deprecation warning.
- Any other string there, `"false"` included, fails validation with a message
  that says how earlier releases read it. Write `true` to keep the feature, or
  `false` to remove it. For the storage features `false` deletes the
  resource and its data (the file system, the cache, the database cluster,
  the MLflow run-metadata volume), so back up first (see
  [UPGRADING.md](UPGRADING.md#2-stage-regional-data-where-it-survives)).
  For a `helm` chart `false` uninstalls it, and for Kueue and Crossplane the
  uninstall first deletes their custom resources across the cluster (Kueue's
  queues and workload objects; Crossplane's composite resources and what they
  composed). For `drift_detection` it deletes the alert topic and its
  subscriptions.
- Numbers, `null` and other types fail validation.

`aurora_pgvector.deletion_protection` follows the same rule; a string there
always failed the synth, so nothing has been running on one.
`helm.argocd.enabled` and `helm.slurm.enabled` take only JSON booleans, as
they always did. `helm.keda.enabled` and
`helm.aws_load_balancer_controller.enabled`, the toggles of the two mandatory
charts, are not read: both charts always install. Top-level keys that the CLI
or the release harnesses pass as `cdk --context key=value` strings accept both
`"true"` and `"false"`. They are `gco:control-plane-only` (see
[Scaling to zero workload Regions](#scaling-to-zero-workload-regions)) and two
keys only the release harnesses set:
`gco_live_validation_disable_efs_automatic_backups` turns off the automatic
backups of the EFS file systems a validation run creates, and
`gco_live_validation_retain_provider_log_groups` gives the regional stack's
custom-resource provider log groups CloudFormation `Retain` semantics, so the
harness can delete them itself after the teardown (see
[Live Release Validation](LIVE_RELEASE_VALIDATION.md#cleanup-retained-resources-and-recovery)).

## Configuration Best Practices

### 1. Use Configuration Files

Store configuration in `cdk.json` context:

```json
{
  "context": {
    "project_name": "gco",
    "deployment_regions": {
      "global": "us-east-2",
      "api_gateway": "us-east-2",
      "monitoring": "us-east-2",
      "regional": ["us-east-1"]
    },
    "cluster_observability": {"enabled": true},
    "fsx_lustre": {"enabled": false},
    "tags": {"Project": "gco", "Environment": "dev"}
  }
}
```

Every block is checked at synth, so a misspelt key fails or warns instead of
being ignored; see [How cdk.json Is Validated](#how-cdkjson-is-validated).

### 2. Environment-Specific Configuration

GCO's stacks read no `environment` setting, and a top-level key they do not
read only draws a warning (`environment is not a GCO cdk.json key and is
ignored`), so per-environment settings live in separate `cdk.json` files: one
checkout per environment, each with its own `cdk.json`. Give each a different
`project_name`, which names every stack and resource, if two environments
share an account, or deploy each to its own account with its own credentials,
as in step 4. For a single run, `gco stacks deploy-all --enable fsx_lustre`
turns a feature on without editing `cdk.json`.

### 3. Version Control

- Commit all configuration changes
- Tag releases
- Use feature branches for major changes

### 4. Test in Development First

```bash
# Deploy to dev account
export AWS_PROFILE=dev
gco stacks deploy-all -y

# Test thoroughly
kubectl apply -f test-workload.yaml

# Then deploy to prod
export AWS_PROFILE=prod
gco stacks deploy-all -y
```

## EFA (Elastic Fabric Adapter) Configuration

EFA enables high-performance inter-node communication for distributed training and high-performance LLM inference.
GCO installs the EFA device plugin by default, and creates an EFA-optimized nodepool for instances like `p4d.24xlarge`, `p5.48xlarge`, `p6` (B200/B300) and `p7-rubin.48xlarge` (Rubin).
On EKS Auto Mode the GPU AMI already ships the EFA and NVIDIA kernel drivers, so no separate networking operator is required.

### Disable EFA

EFA is enabled by default. To disable it, edit the `helm` section in `cdk.json`:

```json
{
  "context": {
    "helm": {
      "aws_efa_device_plugin": { "enabled": false }
    }
  }
}
```

Then redeploy:

```bash
gco stacks deploy-all -y
```

When enabled, this provides:

- AWS EFA Kubernetes Device Plugin (advertises `vpc.amazonaws.com/efa` resources)
- EFA-optimized nodepool (`gpu-efa-pool`) for distributed training on p4d/p5/p6/p7-rubin instances
- Dedicated Mooncake EFA nodepool (`mooncake-efa-pool`) for disaggregated/store
  inference. It is curated to GPUs with >=80GB of memory and FP8 support
  (p5/p5e/p5en, p6-b200/p6-b300, p7-rubin) and deliberately excludes the
  A100-40GB `p4d` family, which OOMs on many models and cannot run FP8 KV-cache
  configs. Mooncake role pods select its `mooncake-efa=true` label automatically,
  so they never land on `p4d`. See [docs/INFERENCE.md](INFERENCE.md).

### Mooncake Protocol and Device Selection

Mooncake has two related transport settings that use different vocabularies:

- The endpoint spec and mounted `mooncake.json` use `protocol: rdma|tcp`, as
  required by the Mooncake store configuration.
- [vLLM](https://docs.vllm.ai/en/latest/)'s point-to-point `MooncakeConnector` separately reads
  `kv_connector_extra_config.mooncake_protocol`. On AWS, GCO translates the
  default `rdma` intent to `mooncake_protocol: efa` and pins the pod to the
  dedicated EFA nodepool. This avoids silently using vLLM's generic `rdma`
  default on an EFA deployment.

| CLI selection | Point-to-point connector | Pod placement |
|---------------|---------------------------|---------------|
| Omitted (default) or `--mooncake-protocol rdma` | `mooncake_protocol: efa` | Dedicated `mooncake-efa-pool`; requests an EFA device |
| `--mooncake-protocol tcp` | `mooncake_protocol: tcp` | No EFA selector, toleration, or device request |

Use `--mooncake-device-name` only when the Mooncake/libfabric runtime must bind
to a specific provider-visible interface. GCO forwards the value to both the
vLLM connector and `mooncake.json`; when omitted (or explicitly empty),
Mooncake auto-detects the device. Device names are image and instance dependent,
so do not assume that a host interface name is valid inside the pod.

```bash
gco inference deploy my-llm \
  --mooncake-mode disaggregated \
  --mooncake-protocol rdma \
  --mooncake-device-name <DEVICE_NAME>

# Portable fallback when EFA is unavailable
gco inference deploy my-llm \
  --mooncake-mode disaggregated \
  --mooncake-protocol tcp
```

Both override flags require `--mooncake-mode`. The default EFA path also
requires `helm.aws_efa_device_plugin.enabled = true`; select TCP if the target
cluster intentionally has no EFA device plugin. See vLLM's
[MooncakeConnector API](https://docs.vllm.ai/en/stable/api/vllm/distributed/kv_transfer/kv_connector/v1/mooncake/mooncake_connector/)
and [Mooncake store configuration](https://docs.vllm.ai/en/stable/features/mooncake_store_connector_usage/)
for the two upstream configuration surfaces.

### Using EFA in Jobs

Request EFA devices in your pod spec:

```yaml
resources:
  requests:
    nvidia.com/gpu: "8"
    vpc.amazonaws.com/efa: "4"
  limits:
    nvidia.com/gpu: "8"
    vpc.amazonaws.com/efa: "4"
```

Set environment variables for NCCL to use EFA:

```yaml
env:
- name: FI_PROVIDER
  value: "efa"
- name: NCCL_SOCKET_IFNAME
  value: "eth0"
- name: FI_EFA_USE_DEVICE_RDMA
  value: "1"
```

See `examples/efa-distributed-training.yaml` for a complete example.

### Supported Instance Types

| Instance Type | EFA Networking | GPUs (Total GPU Memory) | Use Case |
|--------------|---------------|------------------------|----------|
| `p4d.24xlarge` | 400 Gbps (4x EFA) | 8x A100 (320 GB HBM2e) | Distributed training, fine-tuning |
| `p4de.24xlarge` | 400 Gbps (4x EFA) | 8x A100 (640 GB HBM2e) | Distributed training, fine-tuning |
| `p5.48xlarge` | 3,200 Gbps (32x EFA) | 8x H100 (640 GB HBM3) | Large-scale training, high-performance inference |
| `p5e.48xlarge` | 3,200 Gbps (32x EFA) | 8x H200 (1,128 GB HBM3e) | Large-scale training, high-performance inference |
| `p5en.48xlarge` | 3,200 Gbps (32x EFA) | 8x H200 (1,128 GB HBM3e) | Large-scale training, high-performance inference |
| `p6-b200.48xlarge` | 3.2 Tbps (8x EFAv4) | 8x B200 (1,432 GB HBM3e) | Large-scale training and inference |
| `p6-b300.48xlarge` | 6.4 Tbps EFAv4 | 8x B300 Ultra (2,144 GB HBM3e) | Large-scale training and inference |
| `p7-rubin.48xlarge` | 6.4 Tbps (18x EFA) | 8x Rubin (2,016 GB) | Large-scale training and inference |
| `p6e-gb200` | 28.8 Tbps (EFAv4 UltraServer) | GB200 NVL72 | Largest-scale training and inference |
| `p7-verarubin` | 115.2 Tbps (EFAv5 UltraServer) | Vera Rubin NVL72 (72x Rubin) | Largest-scale training and inference |

The `p6e-gb200`, `p7-verarubin` and `p7n-verarubin` UltraServers run on arm64 NVIDIA Grace and Vera CPUs, and EC2 sells them only as UltraServer Capacity Blocks.
They are not in `gpu-efa-pool`, whose nodes are amd64 on-demand or Spot.
Buy the UltraServer Capacity Block in the EC2 console or with `aws ec2 purchase-capacity-block`, then generate a NodePool for its reservation with `gco nodepools create-capacity-block --efa`, which pins the reservation's instance type.

### NIXL Support

With EFA enabled, GCO supports NVIDIA Inference Xfer Library (NIXL) for high-performance LLM inference.
NIXL enables high-throughput, low-latency KV-cache transfer between nodes.
It integrates with vLLM, [SGLang](https://docs.sglang.ai/), and NVIDIA Dynamo.
Requires EFA installer v1.47.0+ which is included in EKS-optimized AMIs — EKS Auto Mode automatically uses these AMIs, so no manual AMI configuration is needed.

## AWS Trainium and Inferentia Configuration

GCO includes built-in support for AWS Trainium and [Inferentia](https://aws.amazon.com/ai/machine-learning/inferentia/) accelerators.
These are purpose-built ML chips designed by AWS that use the Neuron SDK instead of CUDA.
GCO installs the Neuron device plugin by default and creates a dedicated Neuron nodepool for trn1, trn1n, trn2, trn3, and inf2 instances.
EC2 offers `trn3.48xlarge` as a standalone instance as well as in Trn3 UltraServers, which are reserved through Capacity Blocks.

### How It Works

- The Neuron device plugin (installed via Helm chart) advertises `aws.amazon.com/neuron` resources on Neuron-capable nodes
- The Neuron nodepool (`lambda/kubectl-applier-simple/manifests/44-nodepool-neuron.yaml`) provisions trn1, trn1n, trn2, trn3, and inf2 instances
- A `aws.amazon.com/neuron` taint prevents non-Neuron workloads from scheduling on these nodes
- Pods must explicitly tolerate the taint and request `aws.amazon.com/neuron` resources

### Supported Instance Types

| Instance Type | Neuron Devices (Chips) | NeuronCores | Accelerator Memory | Use Case |
|--------------|----------------------|-------------|-------------------|----------|
| `inf2.xlarge` | 1 (Inferentia2) | 2 | 32 GB | Single-model inference |
| `inf2.24xlarge` | 6 (Inferentia2) | 12 | 192 GB | Multi-model inference |
| `inf2.48xlarge` | 12 (Inferentia2) | 24 | 384 GB | Large model inference |
| `trn1.2xlarge` | 1 (Trainium) | 2 | 32 GB | Small-scale training |
| `trn1.32xlarge` | 16 (Trainium) | 32 | 512 GB | Distributed training (1,600 Gbps EFA) |
| `trn2.3xlarge` | 1 (Trainium2) | 8 | 96 GB | Medium-scale training |
| `trn2.48xlarge` | 16 (Trainium2) | 128 | 1.5 TB | Large-scale training (3.2 Tbps EFA) |
| `trn3.48xlarge` | 16 (Trainium3) | Not reported by EC2 | 2,304 GiB | Large-scale training (3.2 Tbps EFA) |

### Using Neuron in Jobs

Request Neuron devices in your pod spec:

```yaml
resources:
  requests:
    aws.amazon.com/neuron: 1
  limits:
    aws.amazon.com/neuron: 1
tolerations:
- key: aws.amazon.com/neuron
  operator: Equal
  value: "true"
  effect: NoSchedule
```

Container images must include the Neuron runtime — use images from `public.ecr.aws/neuron/`.

See `examples/trainium-job.yaml` and `examples/inferentia-job.yaml` for complete examples.

## Troubleshooting Customizations

### Changes Not Applied

1. Rebuild Lambda package if you modified manifests
2. Force update: `gco stacks deploy-all -y`
3. Check CloudFormation events for errors

### Image Build Failures

1. Ensure Finch/Docker is running
2. Check Dockerfile syntax
3. Verify base image availability

### Manifest Application Failures

1. Resolve the generated log-group name from CloudFormation (physical names are not fixed):

   ```bash
   aws cloudformation list-stack-resources \
     --stack-name gco-REGION --region REGION \
     --query "StackResourceSummaries[?ResourceType=='AWS::Logs::LogGroup'].{Logical:LogicalResourceId,Physical:PhysicalResourceId}"
   aws logs tail <EXACT_LOG_GROUP_NAME> --region REGION --since 30m
   ```

2. Validate YAML syntax.
3. Ensure image placeholders match CDK configuration.

## Regional API Gateway (Aggregation Bridge and Direct Regional Access)

A regional API bridge is always deployed in every workload region. The
centralized aggregator is not VPC-attached and uses these reachable API Gateway
endpoints to fan out to each region. Region-pinned CLI commands and SDK calls
invoke a bridge directly, and in every AWS partition other than `aws`, where
Global Accelerator is omitted, the bridges are the supported workload ingress.

### Who May Call a Bridge

The bridge's resource policy names only the aggregator role. Every other
caller in the deployment account is authorized by its own identity-based
policy, which must allow `execute-api:Invoke` on the bridge (see
[CLI.md → Regional API Mode](CLI.md#regional-api-mode) and
[docs/iam-policies](iam-policies/README.md)); callers in other accounts are
refused. `api_gateway.regional_api_enabled` is deprecated and no longer changes
this (the synth warns about it and ignores it; remove it from `cdk.json`): it
used to add a statement admitting every principal of the account, including
principals with no `execute-api:Invoke` permission.

### How It Works

Each bridge uses an IAM-authorized API Gateway and a Lambda in the workload
VPC. The global aggregator reaches it over AWS-managed TLS with [SigV4](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv.html); a
direct caller follows the same first hop:

```text
Aggregator or authorized direct user
  → Regional API Gateway (AWS-managed TLS + IAM SigV4)
  → VPC Lambda (request-bound HMAC)
  → Internal ALB (private-root TLS) → EKS pod (re-encrypted HTTPS)
```

The Lambda resolves the current ALB from
`/<project>/alb-hostname-<region>` in the global-region SSM registry and verifies
that it is this account and region's internal application ALB for the exact GCO
EKS cluster and platform Gateway. It reads the public root bundle from SSM,
connects with explicit `backend.<project>.gco.internal` SNI/hostname assertion,
and never receives the root private key. This path bypasses Global Accelerator,
not a public ALB.

### Using Regional APIs

```bash
# Use --regional-api with an explicit deployed region
gco --regional-api jobs list --region us-east-1
gco --regional-api jobs submit job.yaml --region us-east-1

# Or select regional mode for subsequent commands
export GCO_REGIONAL_API=true
gco jobs list --region us-east-1
```

**When to use:**

- A caller needs an explicitly region-pinned request path
- An operation should bypass Global Accelerator health/latency routing
- The deployment is outside the commercial `aws` partition, where regional APIs are the required workload ingress
- An organizational control requires use of the regional API endpoint

### Security Considerations

Regional APIs preserve the backend authentication model used by the global path:

- AWS-managed TLS and IAM authentication (SigV4) at API Gateway
- Exact-request HMAC signing by the VPC Lambda with a rotating key that is never forwarded
- Deployment-local private-root TLS to the ALB with explicit SNI and hostname verification
- Backend freshness, integrity, body-digest, and nonce-replay validation; HMAC is not encryption
- Runtime verification of the SSM-registered internal ALB
- Public SSM trust only; the root private key remains in the certificate-manager's KMS-encrypted secret
- No public exposure of the ALB or EKS API

## Backend TLS Certificates

The proxy Lambdas reach each Region's internal ALB over HTTPS that they verify
against a private root certificate authority of the deployment's own. A
certificate manager Lambda in the API Gateway stack creates the root, keeps its
private key in a KMS-encrypted Secrets Manager secret, publishes the public
root in SSM, and issues one leaf certificate per workload Region into ACM,
where the ALB listener uses it. An EventBridge schedule runs the manager, which
renews leaves before they expire and replaces the root in stages: it publishes
the new root next to the current one, waits long enough for every proxy's
cached copy of the roots to include it, then signs leaves with it. Every key
the manager generates is ECDSA P-384, and each certificate is signed with the
digest of its signer's curve. A deployment that an earlier release created
keeps its P-256 root until the next rollover and moves its leaves as
[Key Algorithms](../lambda/tls-certificate-manager/README.md#key-algorithms)
describes. The
`backend_tls` block sets the lifetimes and timings:

```json
"backend_tls": {
  "root_generation": 1,
  "root_validity_days": 3650,
  "root_rotate_before_days": 180,
  "root_activation_delay_hours": 24,
  "root_overlap_days": 45,
  "leaf_validity_days": 30,
  "leaf_rotate_before_days": 10,
  "rotation_schedule_hours": 12,
  "trust_cache_ttl_seconds": 300,
  "trust_cache_max_stale_seconds": 3600
}
```

| Key | Default | Range | Meaning |
|-----|---------|-------|---------|
| `root_generation` | `1` | 1-1000000 | Raising it starts a staged root rollover on the next deploy |
| `root_validity_days` | `3650` | 365-36500, more than `leaf_validity_days` | Lifetime of a root certificate |
| `root_rotate_before_days` | `180` | 30-3650, less than `root_validity_days` | Days before the root expires that the manager stages its replacement |
| `root_activation_delay_hours` | `24` | 1-168, and more than `trust_cache_max_stale_seconds` once converted to seconds | Hours between publishing a new root and signing leaves with it |
| `root_overlap_days` | `45` | 2-365, more than `leaf_validity_days` | Days the previous root stays trusted after the new one takes over |
| `leaf_validity_days` | `30` | 2-397 | Lifetime of a Region's leaf certificate |
| `leaf_rotate_before_days` | `10` | 1-90, less than `leaf_validity_days` | Days before a leaf expires that the manager renews it |
| `rotation_schedule_hours` | `12` | 1-24 | Hours between scheduled runs of the manager |
| `trust_cache_ttl_seconds` | `300` | 1-3600 | How long a proxy Lambda uses the root bundle it read from SSM before it reads it again |
| `trust_cache_max_stale_seconds` | `3600` | 1-86400, at least `trust_cache_ttl_seconds` | How long a proxy keeps using its last bundle while SSM cannot be read |

Every key is optional and keeps its default when left out. `cdk synth` fails on
an unknown key, a value that is not an integer, a value outside its range, or
two values that break a relation in the Range column. Apply a change with
`gco stacks deploy-all -y`, which updates the manager in the API Gateway stack
and the proxies in the API Gateway and regional API stacks. When rotation
fails, follow
[RUNBOOKS.md → Backend Certificate Rotation Fails](RUNBOOKS.md#backend-certificate-rotation-fails);
the manager itself is described in
[`lambda/tls-certificate-manager/README.md`](../lambda/tls-certificate-manager/README.md).

## API Gateway IP Address Type

The global API and every regional API bridge are dual-stack by default: API
Gateway answers each API's `execute-api` host name with IPv6 (AAAA) records as
well as IPv4 (A) records, so clients on IPv6-only or IPv6-preferring networks
reach GCO directly, and IPv4 clients reach it as before.
`api_gateway.ip_address_type` in `cdk.json` sets it:

```json
"api_gateway": {
  "throttle_rate_limit": 1000,
  "throttle_burst_limit": 2000,
  "log_level": "INFO",
  "metrics_enabled": true,
  "tracing_enabled": true,
  "ip_address_type": "dualstack"
}
```

`ipv4` answers with A records only. A change takes effect when the next
`gco stacks deploy-all -y` has updated the API stacks, and the endpoint URLs
stay the same either way. Both endpoint types GCO creates take either value:
the edge-optimized global API in the `aws` partition and the Regional APIs
everywhere else.

Consider these before you keep the default:

- **`aws:SourceIp` conditions.** A caller whose identity-based policy or a
  service control policy limits `execute-api:Invoke` to IPv4 ranges with
  `aws:SourceIp` is refused once it connects over IPv6. Add the caller's IPv6
  ranges, or set `ipv4`. GCO's own resource policies have no such condition.
- **The WAF rate limit.** The rate-based rule behind `waf.per_ip_rate_limit`
  counts requests per source address. A client usually holds a whole IPv6
  prefix and can send from many of its addresses, each with its own budget,
  so the rule limits an IPv6 client less than an IPv4 one.
- **Clients on networks that drop IPv6.** A client with an IPv6 address tries
  the IPv6 records first. The GCO CLI and MCP server alternate between IPv6
  and IPv4 addresses and give each address but the last two seconds to
  connect, so a network that hands out IPv6 addresses but drops IPv6 traffic
  costs them about two seconds per new connection. Browsers and curl race the
  two families. Other HTTP clients may wait out their whole connect timeout
  on each IPv6 address first.

To check the result, look up the host's AAAA records, for example
`dig AAAA <api-id>.execute-api.us-east-2.amazonaws.com`. The host names are
in the `ApiEndpoint` output of the `gco-api-gateway` stack and the
`RegionalApiEndpoint` output of each `gco-regional-api-REGION` stack.

The setting covers only the API Gateway endpoints that clients call. GCO's
VPCs, EKS clusters, internal ALBs and Global Accelerator stay IPv4, and so do
the proxy Lambdas' connections to them.

## API Gateway TLS Security Policy

`api_gateway.tls_security_policy` in `cdk.json` sets the TLS versions and
ciphers that the global API and every regional API bridge accept:

```json
"api_gateway": {
  "ip_address_type": "dualstack",
  "tls_security_policy": "post-quantum"
}
```

| Value | Regional API | Edge-optimized API |
|-------|--------------|--------------------|
| `post-quantum` (default) | `SecurityPolicy_TLS13_1_2_PFS_PQ_2025_09`: TLS 1.3, and TLS 1.2 with ECDHE and AES-GCM; hybrid post-quantum key exchange on TLS 1.3 | `SecurityPolicy_TLS12_PFS_2025_EDGE`: TLS 1.3, and TLS 1.2 with ECDHE and AES-GCM or ChaCha20-Poly1305; hybrid post-quantum key exchange on TLS 1.3 |
| `legacy` | API Gateway's default, `TLS_1_0`: TLS 1.0 to 1.3, RSA key exchange and CBC ciphers included; classical key exchange only | API Gateway's default, `TLS_1_0`: TLS 1.0 to 1.3, RSA key exchange and CBC ciphers included; hybrid post-quantum key exchange on TLS 1.3 |

The global API is edge-optimized in the `aws` partition and Regional in the
others; the regional API bridges are Regional everywhere. API Gateway lists
each policy's ciphers in
[Supported security policies](https://docs.aws.amazon.com/apigateway/latest/developerguide/apigateway-security-policies-list.html).

Hybrid post-quantum key exchange (X25519MLKEM768) combines X25519 with
ML-KEM-768, so traffic recorded today stays private from an attacker who later
has a quantum computer. A client gets it when its TLS library offers the group
on TLS 1.3: OpenSSL 3.5 and later (the GCO dev container's Python included),
Go 1.24 and later, and current browsers do by default. Other clients fall back
to X25519 or another classical group.

A client that `post-quantum` refuses fails its TLS handshake before it sends a
request: a client limited to TLS 1.0 or 1.1, or a TLS 1.2 client that offers
only RSA key exchange or CBC ciphers. The GCO CLI and MCP server, the AWS SDKs
and CLI, curl and current browsers all negotiate TLS 1.3 or ECDHE with AES-GCM.
Set `legacy` while a client of yours still needs the older protocols.

An enhanced policy also needs an endpoint access mode. GCO sets `BASIC`, which
adds no check beyond the policy's; `STRICT` would also refuse a request whose
TLS server name and `Host` header differ.

API Gateway does not offer the enhanced policies in every Region, and it
publishes no list of the Regions that have them. So before `gco stacks deploy`,
`gco stacks deploy-all` or `gco upgrade` changes any stack, the CLI asks
API Gateway about each API that does not carry its policy yet: it creates a
REST API with the policy in that Region, named `<project>-tls-policy-check`,
and deletes it again. An API that already carries its policy is not asked
about, so a deployment that has the policies pays nothing. When API Gateway
refuses, the command stops before any stack changes and prints API Gateway's
answer for each Region it refused, for example:

```text
API Gateway refused the TLS security policy that api_gateway.tls_security_policy ("post-quantum") names, so the deploy stopped before changing any stack.
  the regional API bridge in <region>: asked for a Regional REST API with SecurityPolicy_TLS13_1_2_PFS_PQ_2025_09 in <region>, API Gateway answered: <API Gateway's message>
```

Set `legacy` to deploy there with API Gateway's default policy. API Gateway
allows one REST API deletion every 30 seconds per account, so the first deploy
into new Regions waits about 30 seconds for each Region after the first. The
identity that runs the command needs `apigateway:POST` on
`arn:<partition>:apigateway:<region>::/restapis` and `apigateway:DELETE` on
`arn:<partition>:apigateway:<region>::/restapis/*` for the check; without them the command
prints a warning and deploys, and CloudFormation reports a refusal when it
reaches the API's stack.

A change takes effect when the next `gco stacks deploy-all -y` has updated the
API stacks. API Gateway applies a new policy to the running endpoint within
about two minutes, and the endpoint keeps answering meanwhile. Moving back to
`legacy` removes the policy, which returns the APIs to `TLS_1_0`.

To check an API, read its policy and make a TLS 1.3 handshake that offers only
the hybrid group:

```bash
aws apigateway get-rest-api --region <region> --rest-api-id <api-id> \
  --query '[securityPolicy, endpointAccessMode]'
openssl s_client -connect <api-id>.execute-api.<region>.amazonaws.com:443 \
  -tls1_3 -groups X25519MLKEM768 -brief </dev/null
```

With OpenSSL 3.5 or later, the handshake prints
`Negotiated TLS1.3 group: X25519MLKEM768`. The API IDs are the first label of
the host names in the `ApiEndpoint` output of the `gco-api-gateway` stack and
the `RegionalApiEndpoint` output of each `gco-regional-api-REGION` stack.

The setting covers only the connections clients make to API Gateway. The proxy
Lambdas' connections to the internal ALBs are TLS 1.3 with the same key
exchange whatever its value; see
[ARCHITECTURE.md → Transport encryption](ARCHITECTURE.md#transport-encryption).

---

## Queue Processor (SQS Consumer)

GCO ships with a built-in queue processor that automatically consumes manifests submitted via `gco jobs submit-sqs`.
It uses a KEDA ScaledJob that scales consumer pods based on SQS queue depth — zero pods when the queue is empty, up to `max_concurrent_jobs` when messages are waiting.

### Configuration

Queue-processor-specific settings live in `cdk.json` under `queue_processor`.
Validation policy (namespace allowlist, resource caps, image registry allowlist, security toggles) lives under `job_validation_policy` because the REST manifest processor reads the same values — see [Security Policy Configuration](#security-policy-configuration) for that section.

```json
"queue_processor": {
  "enabled": true,
  "polling_interval": 10,
  "max_concurrent_jobs": 10,
  "messages_per_job": 1,
  "successful_jobs_history": 20,
  "failed_jobs_history": 10
}
```

| Setting | Default | Description |
|---------|---------|-------------|
| `enabled` | `true` | Set to `false` to disable the built-in consumer entirely ([JSON boolean](#boolean-flags)) |
| `polling_interval` | `10` | How often KEDA checks the SQS queue for new messages (seconds) |
| `max_concurrent_jobs` | `10` | Maximum consumer pods running in parallel |
| `messages_per_job` | `1` | KEDA target queue messages per active consumer Job (`queueLength`); each built-in worker still receives one message |
| `successful_jobs_history` | `20` | How many completed consumer jobs to keep in history |
| `failed_jobs_history` | `10` | How many failed consumer jobs to keep in history |

For namespace allowlisting, resource caps, and security toggles (shared between both services):

```json
"job_validation_policy": {
  "allowed_namespaces": ["gco-jobs"],
  "resource_quotas": {
    "max_cpu_per_manifest": "384",
    "max_memory_per_manifest": "4096Gi",
    "max_gpu_per_manifest": 16
  }
}
```

The caps limit what a single submitted manifest may request in total (summed
across all containers). They sit between two other enforcement layers, and
synth validates the ordering so the three always tell one story:

- `resource_quota.container_max_*` caps each container: CPU and memory
  through the gco-jobs `LimitRange`, GPUs through the
  `gco-jobs-container-gpu-limit` admission policy. A manifest cap below it
  would reject manifests whose single container the cluster admits.
- `resource_quota.max_*` (the gco-jobs `ResourceQuota`) caps the namespace
  aggregate; a manifest cap above it would accept manifests whose pods can
  never all run.

The defaults size a per-manifest budget of two full accelerator nodes
(2 × p5.48xlarge: 384 vCPUs, 16 GPUs) so the shipped distributed-training
examples pass the front door unchanged.

The per-container and namespace layers live under the top-level
`resource_quota` context (substituted into the gco-jobs `ResourceQuota`,
`LimitRange` and GPU cap policy at deploy time), with defaults sized for one
full accelerator node per container and two nodes plus headroom per namespace:

```json
"resource_quota": {
  "max_cpu": "400",
  "max_memory": "4096Gi",
  "max_gpu": "32",
  "max_pods": "50",
  "container_max_cpu": "192",
  "container_max_memory": "2048Gi",
  "container_max_gpu": "8"
}
```

Overrides are validated at synth: unknown keys, unparseable quantities, a
`container_max_gpu` that is not a whole number from 0 to 999, a container
ceiling above its namespace ceiling, or a manifest cap outside the
`container_max_* <= *_per_manifest <= max_*` ordering all fail the deploy
with a message naming the offending value.

The GPU cap is an admission policy, not a `LimitRange` entry, because any
`nvidia.com/gpu` entry in a `LimitRange`, even `0`, is written into every
container that sets no GPU, and EKS's ExtendedResourceToleration admission
plugin then gives each such pod a toleration of the GPU node taint: CPU-only
jobs would land on GPU nodes, and EKS Auto Mode would provision GPU instances
for them. The policy refuses a pod whose container or init
container asks for more GPUs than `container_max_gpu`, in its limits or its
requests, and names the container in the error. It reads each count as the
API server stores it, which is plain digits for any count below 1000, and
refuses any other form (such as `1k`).

With Kueue enabled, the same values size the default `gco-cluster-queue`:
`max_cpu`, `max_memory` and `max_gpu` are its CPU, memory and GPU quotas,
`max_gpu` is also its `aws.amazon.com/neuron` quota and, times five, its
`vpc.amazonaws.com/efa` quota, and `max_pods` bounds Nitro Sandbox slots
(see [KUEUE.md → Submitting Jobs](KUEUE.md#submitting-jobs)).

### Disabling the Built-In Consumer

If you want to implement your own SQS consumer (e.g., with custom validation logic, different scaling behavior, or a different processing pipeline), set `enabled` to `false`:

```json
"queue_processor": {
  "enabled": false
}
```

Then redeploy.
The post-Helm applier treats the absent queue-processor image gate as a disabled feature and deletes the exact managed `gco-system/sqs-queue-processor` ScaledJob if it exists; unrelated ScaledJobs are untouched.

The shipped `examples/keda-scaled-job.yaml` is a safe **non-consuming scaling demonstration**, not a custom consumer implementation.
It uses an explicit disposable-queue placeholder, has no AWS credentials, and never receives or deletes messages.
Do not point it at the GCO `JobQueueUrl`.
For a real custom consumer, implement validation and processing first, and acknowledge a message only after processing succeeds.
The KEDA operator will also need metric-read permission for the custom queue.

### How It Works

1. User runs `gco jobs submit-sqs manifest.yaml --region us-east-1`
2. CLI sends the manifest(s) as a JSON message to the regional SQS queue
3. KEDA detects the message and spins up a queue-processor pod
4. The pod reads the message, validates the manifest(s), and applies them via the Kubernetes API
5. On success, the message is deleted from SQS
6. On failure, the message returns to the queue after the visibility timeout (5 min) and eventually moves to the DLQ after 3 failed attempts

### Security Parity with the REST Path

The queue processor runs the REST manifest processor's admission code, `admit_manifest` in [`gco/job_admission.py`](../gco/job_admission.py): the same checks, in the same order, refusing with the same messages.
Both paths read the same `job_validation_policy` section in `cdk.json`, so a single toggle flip (for example setting `block_run_as_root: true`) applies to both submission paths at the next deploy.
The one setting only the REST service reads is `manifest_processor.validation_enabled`: the queue processor always validates.

The checks enforced on both paths are:

- Manifest structure (`apiVersion`, `kind`, `metadata.name`), and a pod spec for every workload kind (Job, CronJob, Deployment, StatefulSet, DaemonSet, ReplicaSet, Pod)
- Namespace allowlist
- Resource kind allowlist (`allowed_kinds`)
- Privileged pods and containers (`block_privileged`)
- Privilege escalation (`block_privilege_escalation`)
- Host namespace access — `hostNetwork`, `hostPID`, `hostIPC`
- `hostPath` volumes (`block_host_path`)
- Added Linux capabilities (`block_added_capabilities`)
- `runAsUser: 0` (`block_run_as_root`, off by default)
- Image registry allowlist (`trusted_registries`, `trusted_dockerhub_orgs`)
- Resource caps (CPU, memory, GPU summed across all container kinds)
- Accelerator tolerations (`require_accelerator_toleration`)
- AWS Nitro Sandbox constraints and the sandbox RuntimeClass ([NITRO_SANDBOXES.md](NITRO_SANDBOXES.md))
- Keep-warm GPU pool selection ([GPU_KEEP_WARM.md](GPU_KEEP_WARM.md))
- Manifest nesting depth (`manifest_processor.yaml_max_depth`, default 50; the queue processor receives the REST Deployment's value)

See [Security Policy Configuration](#security-policy-configuration) for the full reference and JSON examples.

---

## Cost Optimization

### Spot vs On-Demand

Spot instances can save 60-70% over on-demand for GPU workloads. GCO's nodepools support both:

```yaml
# In nodepool manifests
- key: "karpenter.sh/capacity-type"
  operator: In
  values: ["spot", "on-demand"]  # Spot preferred, on-demand fallback
```

Use spot for fault-tolerant workloads and for everything else use on-demand.

### Storage Costs

| Storage | Pricing Model | Best For | Rough Cost |
|---------|--------------|----------|------------|
| EFS | Per GB stored + throughput | General purpose, small datasets | ~$0.30/GB/month |
| FSx Lustre | Per GB provisioned | HPC, large datasets, high throughput | ~$0.14/GB/month (SCRATCH_2) |

FSx is cheaper per GB but you pay for provisioned capacity (minimum 1.2 TB). EFS scales to zero cost when empty.

### Scale-to-Zero Savings

Endpoint autoscaling does not scale to zero: `--min-replicas` is at least 1,
and nothing starts a pod when a request arrives for an endpoint with none, so
an idle endpoint keeps at least one GPU node. Stop it instead when nobody needs
it, for example from a scheduled job at the start and end of off-peak hours:

```bash
gco inference stop my-llm -y   # every Deployment of the endpoint scales to zero; the configuration is kept
gco inference start my-llm     # back on the same spec; the pods need a free GPU node and a model load
```

A single `g5.xlarge` (1x A10G GPU) costs ~$1.00/hour on-demand. Stopping an endpoint for 12 hours of off-peak a day saves ~$360/month per endpoint, once EKS Auto Mode has removed the idle node.

### Sample Monthly Costs

A deployment's monthly cost has two parts:

- **The platform**, a fixed cost for each Region before any workload runs.
  The README's [Sample Cost Table](../README.md#sample-cost-table) itemizes it, with its pricing date, and is the one estimate the project keeps current.
  Multiply its subtotal by the number of Regions you deploy.
- **GPU compute**, which dominates and scales with the instances and the hours they run: instances × hours × the hourly price, plus the EKS Auto Mode management fee for each instance-hour.
  The same table works one example through, a `g5.xlarge` on demand and on Spot.

Spot prices change hourly and differ between Availability Zones, so price your own instance types when you plan:

```bash
gco capacity spot-prices -i g5.xlarge -r us-east-1   # current, average, minimum and maximum price in each zone
```

Storage and data transfer are additional.
Use `gco costs summary` and `gco costs forecast` to track what a deployment actually spends.

---

**Need Help?** Check [TROUBLESHOOTING.md](TROUBLESHOOTING.md) or open a [GitHub issue](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/issues).
