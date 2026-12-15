# CDK Stacks

[AWS CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) stack definitions that create the GCO cloud infrastructure.
Each stack is a self-contained unit that can be deployed independently (respecting dependency order).

## Table of Contents

- [Overview](#overview)
- [Stack Dependency Order](#stack-dependency-order)
- [Files](#files)
- [Deployment](#deployment)
- [Adding a New Stack](#adding-a-new-stack)
- [Control-Flow Diagrams](#control-flow-diagrams)

## Overview

GCO has seven stack types: global state plus optional commercial-partition routing, the global API and backend PKI, per-region workload infrastructure, always-deployed per-region aggregation bridges, optional per-region persistent buckets that `gco upgrade` leaves standing, cross-region monitoring, and an optional analytics environment.
Direct regional access is optional in `aws` and required elsewhere.
Dependencies—not construction order in `app.py`—determine deployment sequencing.
Each regional stack creates one [VPC](https://docs.aws.amazon.com/vpc/latest/userguide/what-is-amazon-vpc.html), [EKS Auto Mode](https://docs.aws.amazon.com/eks/latest/userguide/automode.html) cluster, internal application load balancer, storage layer, [Lambda](https://docs.aws.amazon.com/lambda/latest/dg/welcome.html) functions, and platform images.

## Stack Dependency Order

```text
1. GCOGlobalStack
   ├─ Shared DynamoDB/S3/ECR/SSM resources in every partition
   ├─ Global Accelerator only in the commercial `aws` partition
   └─ prerequisite for all global/control-plane features
2. GCOAnalyticsStack (optional)
   └─ depends on Global; when enabled, the global API depends on its Studio integration
3. GCOApiGatewayGlobalStack
   ├─ depends on Global (and Analytics when enabled)
   └─ owns the HMAC secret, private-root certificate manager, and aggregator role
4. GCORegionalStack (×N)
   └─ depends on Global + Global API; resolves its stable regional ACM leaf ARN
5. GCORegionalApiGatewayStack (×N, always deployed)
   └─ each instance depends on its matching Regional stack; direct callers are optional in `aws` and required elsewhere
6. GCOMonitoringStack
   └─ depends on every Regional stack
```

## Files

| File | Description |
|------|-------------|
| `__init__.py` | Package exports |
| `analytics_stack.py` | Optional [SageMaker](https://docs.aws.amazon.com/sagemaker/latest/dg/whatis.html) Studio, [EMR Serverless](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/emr-serverless.html), [Cognito](https://docs.aws.amazon.com/cognito/latest/developerguide/what-is-amazon-cognito.html), and presigned-URL integration |
| `api_gateway_global_stack.py` | Edge-optimized [API Gateway](https://docs.aws.amazon.com/apigateway/latest/developerguide/welcome.html) with [IAM](https://docs.aws.amazon.com/IAM/latest/UserGuide/introduction.html) auth, HMAC proxy, [SigV4](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv.html) regional aggregator, KMS-encrypted deployment root, scheduled TLS certificate manager, stable regional ACM leaves, [WAF](https://docs.aws.amazon.com/waf/latest/developerguide/what-is-aws-waf.html), logging, backend TLS alarms, and, outside the monitoring Region, the API and Lambda alarms with their alert topic |
| `api_ip_address_type.py` | The CDK endpoint value of `api_gateway.ip_address_type` (`ipv4` or `dualstack`) for the global API and every regional API bridge |
| `api_security_policy.py` | Puts the security policy `api_gateway.tls_security_policy` asks for (`post-quantum` or `legacy`) on the global API and every regional API bridge, with the endpoint access mode an enhanced policy requires; the values and policies are in `gco/api_gateway_tls.py`, and whether a Region accepts them is asked before a deploy (`cli/stacks/api_tls.py`) |
| `aws_load_balancer_controller_policy.py` | Exact upstream AWS Load Balancer Controller v3.7.0 IAM policy, with partition substitution only at synthesis time |
| `bucket_lifecycle.py` | The S3 lifecycle rules GCO's buckets share: aborting multipart uploads still incomplete after 7 days (every bucket), deleting noncurrent versions and lone delete markers (one day after an expiry in the access-log and cost-report buckets, after 30 days in the persistent bucket), and the access-log buckets' rule set |
| `constants.py` | Pinned versions for EKS addons, Lambda runtimes, [Aurora](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/CHAP_AuroraOverview.html) engine, Helm charts; the caches left out of Lambda source assets |
| `control_plane_alarms.py` | The [CloudWatch](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/WhatIsCloudWatch.html) alarms on the control plane's metrics (API Gateway 5XX and latency, the proxy and secret-rotation Lambdas, their composite, the jobs table's throttling and system errors) and the alert topic for a stack that owns them: the monitoring stack creates each group while its metrics are in the monitoring Region, otherwise the global or API Gateway stack does, in the Region of its metrics |
| `default_images.py` | The default container images that code, examples, manifests and docs name (the vLLM, SGLang and Triton serving images, the vLLM one also the Mooncake default; the example Jobs' Python, BusyBox, CUDA and Neuron monitor images; the PyTorch image of the shipped Kubeflow Trainer runtime and the training examples; the Ray image of the RayCluster example; and the MariaDB image of the Slurm accounting database), loaded and validated from `default_images.json` beside it, package data that stays out of the service images. `scripts/sync_image_refs.py` keeps the copies on the pinned tags. |
| `drift_read_permissions.py` | The read permissions CloudFormation drift detection needs per resource type the regional stack can create (each type's registry read handler, minus secret values, KMS decrypt and role passing), which the drift-detection role is granted for the types the stack contains |
| `global_stack.py` | Partition-wide shared state plus [Global Accelerator](https://docs.aws.amazon.com/global-accelerator/latest/dg/what-is-global-accelerator.html) and endpoint groups in `aws` only; outside the monitoring Region, the jobs table's alarms and their alert topic |
| `hyperpod_cluster.py` | [Amazon SageMaker HyperPod](https://docs.aws.amazon.com/sagemaker/latest/dg/sagemaker-hyperpod.html) for a Region (`hyperpod` block): the EKS-orchestrated `AWS::SageMaker::Cluster` whose instance groups join the regional EKS cluster as labelled, tainted nodes (deep health checks, automatic node recovery, an optional Training Plan per group), its execution role (the AWS-managed cluster-instance policy plus the documented ENI/ECR/Pod Identity actions and the lifecycle-script grants), the `HYPERPOD_LINUX` access entry the nodes join with, the node security group and its reciprocal EKS rule, the lifecycle script put into the regional shared bucket by a custom resource, and the exact-key outputs `gco stacks hyperpod status` reads |
| `lambda_assets.py` | `lambda_source_code`, which zips a `lambda/<name>` source directory without the caches a local test run leaves in it, so a working checkout publishes the same code as a clean clone |
| `log_retention.py` | `retain_log_group`, the `aws_logs.LogRetention` that gives a log group an AWS service creates for a GCO resource (a Lambda function's default group, the EKS control-plane, Container Insights, API Gateway execution and HyperPod groups) the cdk.json `cloudwatch_logs` retention and deletes it with the stack, with its own `logs:DeleteLogGroup` policy and cdk-nag acknowledgments; the group-name helpers |
| `mcp_role_permissions.py` | The IAM statements of `McpServerRole`, the role the MCP server and its `gco` and `kubectl` children run as under `GCO_MCP_ROLE_ARN`: what the default (ungated) MCP tools call, scoped to the project's stacks, parameters, queues, APIs and model bucket, with no role assumption, PassRole or stack, image, model, bucket or inference endpoint writes; `DEFAULT_TOOLS_OUTSIDE_ROLE` lists the default tools that need the operator's own credentials |
| `monitoring_stack.py` | Cross-region [CloudWatch](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/WhatIsCloudWatch.html) dashboard (GA, API Gateway, Lambda, [SQS](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/welcome.html), [DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Introduction.html), EKS, ALB widgets), [SNS](https://docs.aws.amazon.com/sns/latest/dg/welcome.html) alerting, and the API Gateway, Lambda and DynamoDB alarms while their metrics are in the monitoring Region |
| `nag_suppressions.py` | cdk-nag v3 finding acknowledgments and five policy-validation rule-pack registrations |
| `pcs_cluster.py` | [AWS PCS](https://docs.aws.amazon.com/pcs/latest/userguide/what-is-service.html) for a Region (`pcs` block): the `GetCluster` facts custom resource and the API pod's two exact grants in both modes; in managed mode the cluster, its security group, the node role under `/aws-pcs/`, one launch template and compute node group per declared group (EFA, placement groups, ODCR / Capacity Block / interruptible targeting, Spot), the lookup provider (`lambda/pcs-lookup`: the AMIs and, with `metrics.enabled`, the controller's address for the Prometheus `ScrapeConfig`, plus the tcp/6817 rule and the `MetricsType` / `enable_http` Slurm settings), queues, the login node, the EFS home access point and the node lifecycle actions that mount storage |
| `regional/` | The parts `GCORegionalStack` is built from, one mixin per concern on a shared base class: the VPC endpoints and flow logs, the service images, the EKS cluster and its add-ons, the service-account roles, the buckets, file systems and databases, PCS and HyperPod, the Helm chart values and the Helm installer, the Kubernetes manifests, the ALB publication, Transaction Search and drift detection, and the MCP server role ([regional/README.md](regional/README.md)) |
| `regional_alarms.py` | `RegionalAlarms`, created by `regional_stack.py`: the Region's [CloudWatch](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/WhatIsCloudWatch.html) alarms (SQS message age and dead-letter messages, EKS node CPU/memory, manifest failures, a CPU-and-memory composite) and the SNS topic they notify, kept in the Region of their metrics |
| `regional_api_gateway_stack.py` | Always-deployed aggregation bridge with IAM auth and VPC Lambdas that resolve/verify the internal ALB and connect with HMAC plus private-root TLS; the resource policy names only the aggregator role, and region-pinned callers need their own `execute-api:Invoke` permission |
| `regional_persistent_stack.py` | Optional per-region `<project>-<region>-persistent` stack: a versioned, KMS-encrypted bucket, its access-logs bucket and key, lifecycle rules for `regional_persistent_bucket.expiration_days`, and the SSM parameters the regional stack reads to grant the job-pod role access; in the control-plane tier, so `gco upgrade` keeps it ([REGIONAL_PERSISTENT_BUCKET.md](../../docs/REGIONAL_PERSISTENT_BUCKET.md)) |
| `regional_stack.py` | `GCORegionalStack`: per-region VPC (spans all AZs in the region), [EKS](https://docs.aws.amazon.com/eks/latest/userguide/what-is-eks.html) Auto Mode cluster, [ALB](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/introduction.html), EFS/FSx storage, [ECR](https://docs.aws.amazon.com/AmazonECR/latest/userguide/what-is-ecr.html) images, Lambda functions (kubectl-applier, helm-installer, GA registration, [Transaction Search](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch-Transaction-Search.html)), [IRSA](https://docs.aws.amazon.com/eks/latest/userguide/iam-roles-for-service-accounts.html) roles; the `tracing` wiring (always-substituted `{{TRACING_*}}` tokens, the X-Ray export grant on the four traced service roles, the CloudWatch Observability add-on's Application Signals exclusions) and the OpenCost/Grafana chart TLS sidecars. The file holds the constructor, which creates the VPC and the job queues and calls the parts in `regional/` in order, and the outputs |

[`assets/`](assets/README.md) holds the shell scripts `hyperpod_cluster.py` and `pcs_cluster.py` hand to their services.
It is not a Python package, so it has no row above.

## Deployment

```bash
gco stacks deploy-all -y          # Deploy all stacks in dependency order
gco stacks deploy gco-us-east-1   # Deploy a single regional stack
gco stacks destroy-all -y         # Tear down everything
```

## Adding a New Stack

1. Create a new file in this directory (for example, `my_stack.py`).
2. Subclass `aws_cdk.Stack`.
3. Wire it into `app.py` with explicit dependencies.
4. Add narrowly scoped cdk-nag v3 acknowledgments in `nag_suppressions.py` when a finding is intentional.
5. Add the stack to `tests/_cdk_config_matrix.py` so CI covers synthesis and policy validation.

## Control-Flow Diagrams

Every stack constructor is auto-charted — the diagrams show the
wiring sequence (create [KMS](https://docs.aws.amazon.com/kms/latest/developerguide/overview.html) key → create VPC → create role → …)
and, where they exist, the real branches (sub-toggle gates inside
the analytics stack, feature flags inside the regional stack).

| Stack | Constructor | Helpers with branching logic |
|-------|-------------|------------------------------|
| `GCOGlobalStack` | [HTML](../../diagrams/code_diagrams/gco/stacks/global_stack.GCOGlobalStack___init__.html) · [PNG](../../diagrams/code_diagrams/gco/stacks/global_stack.GCOGlobalStack___init__.png) | — |
| `GCOApiGatewayGlobalStack` | [HTML](../../diagrams/code_diagrams/gco/stacks/api_gateway_global_stack.GCOApiGatewayGlobalStack___init__.html) · [PNG](../../diagrams/code_diagrams/gco/stacks/api_gateway_global_stack.GCOApiGatewayGlobalStack___init__.png) | — |
| `GCORegionalStack` | [HTML](../../diagrams/code_diagrams/gco/stacks/regional_stack.GCORegionalStack___init__.html) · [PNG](../../diagrams/code_diagrams/gco/stacks/regional_stack.GCORegionalStack___init__.png) | — |
| `GCORegionalApiGatewayStack` | [HTML](../../diagrams/code_diagrams/gco/stacks/regional_api_gateway_stack.GCORegionalApiGatewayStack___init__.html) · [PNG](../../diagrams/code_diagrams/gco/stacks/regional_api_gateway_stack.GCORegionalApiGatewayStack___init__.png) | — |
| `GCOMonitoringStack` | [HTML](../../diagrams/code_diagrams/gco/stacks/monitoring_stack.GCOMonitoringStack___init__.html) · [PNG](../../diagrams/code_diagrams/gco/stacks/monitoring_stack.GCOMonitoringStack___init__.png) | — |
| `GCOAnalyticsStack` | [HTML](../../diagrams/code_diagrams/gco/stacks/analytics_stack.GCOAnalyticsStack___init__.html) · [PNG](../../diagrams/code_diagrams/gco/stacks/analytics_stack.GCOAnalyticsStack___init__.png) | `_create_execution_role_and_grants` ([HTML](../../diagrams/code_diagrams/gco/stacks/analytics_stack.GCOAnalyticsStack__create_execution_role_and_grants.html) · [PNG](../../diagrams/code_diagrams/gco/stacks/analytics_stack.GCOAnalyticsStack__create_execution_role_and_grants.png)), `_create_studio_domain` ([HTML](../../diagrams/code_diagrams/gco/stacks/analytics_stack.GCOAnalyticsStack__create_studio_domain.html) · [PNG](../../diagrams/code_diagrams/gco/stacks/analytics_stack.GCOAnalyticsStack__create_studio_domain.png)) |

`app.py::main` wires these stacks together — the
[app.py flowchart](../../diagrams/code_diagrams/app.main.html)
shows the overall dependency order and the analytics sub-toggle
gate. Regenerate with `python diagrams/generate.py --code-only` after editing a
charted constructor or helper (see the
[quick reference](../../diagrams/README.md#quick-reference)).
