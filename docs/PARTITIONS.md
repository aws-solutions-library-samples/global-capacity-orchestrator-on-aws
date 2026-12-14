# AWS Partitions

An AWS partition is a group of Regions with its own accounts, IAM and endpoints.
GCO deploys to four of them:

| Partition | Regions | How its services differ |
|-----------|---------|-------------------------|
| `aws` | The commercial Regions | Not applicable |
| `aws-cn` | China (Beijing) `cn-north-1` and China (Ningxia) `cn-northwest-1` | [Services in AWS China](https://docs.amazonaws.cn/en_us/aws/latest/userguide/services.html) |
| `aws-us-gov` | AWS GovCloud (US-West) `us-gov-west-1` and (US-East) `us-gov-east-1` | [Services in AWS GovCloud (US)](https://docs.aws.amazon.com/govcloud-us/latest/UserGuide/using-services.html) |
| `aws-eusc` | AWS European Sovereign Cloud (Germany) `eusc-de-east-1` | [Services in the AWS European Sovereign Cloud](https://docs.aws.eu/esc/latest/userguide/services.html) |

One deployment lives in one partition: every Region in `deployment_regions` must belong to it, and the synth refuses a mix.
Deploying to two partitions takes two accounts and two deployments, one per partition.

## Table of Contents

- [What changes outside the commercial partition](#what-changes-outside-the-commercial-partition)
- [Gaps by partition](#gaps-by-partition)
- [Deploying to the European Sovereign Cloud](#deploying-to-the-european-sovereign-cloud)
- [How CI checks each partition](#how-ci-checks-each-partition)
- [Adding a gap](#adding-a-gap)

## What changes outside the commercial partition

Every ARN GCO writes takes its partition from CloudFormation's `AWS::Partition`, and every endpoint its DNS suffix from `AWS::URLSuffix` or the AWS SDK (`amazonaws.com.cn` in China, `amazonaws.eu` in the European Sovereign Cloud).

Beyond that, each partition lacks some features GCO uses.
[`gco/partitions.py`](../gco/partitions.py) records each gap with the AWS page that states it, and the synth applies them:

- A feature that is on by default is turned off, and the synth warns.
  Set it to `false` in `cdk.json` to silence the warning.
- A feature that `cdk.json` turns on is refused, and the error names the setting, what the partition lacks and the AWS page that says so.

The synth applies the gaps whatever the account can do, so a feature that AWS has since launched in a partition stays off or refused until its gap is removed from `gco/partitions.py`.

## Gaps by partition

| Gap | Partitions | What is missing | What GCO does |
|-----|------------|-----------------|---------------|
| `global_accelerator` | `aws-cn`, `aws-us-gov`, `aws-eusc` | AWS Global Accelerator ([China](https://docs.amazonaws.cn/en_us/aws/latest/userguide/services.html), [GovCloud](https://docs.aws.amazon.com/govcloud-us/latest/UserGuide/using-services.html), [EU sovereign](https://docs.aws.eu/esc/latest/userguide/services.html)) | Requests enter through each Region's IAM-authenticated API Gateway bridge instead. |
| `transaction_search` | `aws-us-gov`, `aws-eusc` | CloudWatch Transaction Search, without which X-Ray drops the spans sent to its OTLP endpoint ([GovCloud](https://docs.aws.amazon.com/govcloud-us/latest/UserGuide/govcloud-cw.html), [EU sovereign](https://docs.aws.eu/esc/latest/userguide/xray.html)) | Tracing is turned off: the services export no spans and no Region turns on Transaction Search. |
| `lambda_xray` | `aws-eusc` | X-Ray tracing of Lambda functions ([EU sovereign](https://docs.aws.eu/esc/latest/userguide/lambda.html)) | Lambda functions run with PassThrough tracing instead of Active. |
| `dynamodb_vector_index` | `aws-eusc` | DynamoDB vector indexes, offered in the commercial, GovCloud and China Regions only ([DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/VectorSearch.Requirements.html)) | `mission_memory` is turned off and `vector_store` is refused. |
| `dynamodb_global_tables` | `aws-eusc` | DynamoDB global tables ([EU sovereign](https://docs.aws.eu/esc/latest/userguide/dynamodb.html)) | `vector_store`, a global table, is refused. |
| `bedrock` | `aws-cn` | Amazon Bedrock ([China](https://docs.amazonaws.cn/en_us/aws/latest/userguide/services.html)) | `mission_memory` is turned off, and `vector_store` and the `bedrock-runtime` VPC endpoint are refused. Mission, Swarm, autopilot and the capacity advisor cannot run. |
| `bedrock_privatelink` | `aws-eusc` | PrivateLink endpoints for Amazon Bedrock ([EU sovereign](https://docs.aws.eu/esc/latest/userguide/bedrock.html)) | The `bedrock-runtime` VPC endpoint is refused. |
| `ecr_privatelink` | `aws-eusc` | PrivateLink endpoints for Amazon ECR ([EU sovereign](https://docs.aws.eu/esc/latest/userguide/ecr.html)) | The `ecr.api` and `ecr.dkr` VPC endpoints are refused, and so is `analytics_environment`, whose VPC reaches ECR only through them. |
| `sqs_privatelink` | `aws-eusc` | PrivateLink endpoints for Amazon SQS ([EU sovereign](https://docs.aws.eu/esc/latest/userguide/sqs.html)) | The `sqs` VPC endpoint is refused. |
| `cognito_user_pools` | `aws-cn` | Amazon Cognito user pools ([China](https://docs.amazonaws.cn/en_us/aws/latest/userguide/cognito.html)) | `analytics_environment`, whose Studio sign-in is a user pool, is refused. |
| `elasticache_valkey_9` | `aws-eusc` | Valkey 9 on ElastiCache, which offers Valkey 7.2.6, 8.0 and 8.1 there ([EU sovereign](https://docs.aws.eu/esc/latest/userguide/elasticache.html)) | `valkey`, a Valkey 9 serverless cache, is refused. |
| `fsx_lustre_scratch` | `aws-cn`, `aws-eusc` | The FSx for Lustre scratch deployment types ([China](https://docs.amazonaws.cn/en_us/aws/latest/userguide/fsx.html), [EU sovereign](https://docs.aws.eu/esc/latest/userguide/fsx.html)) | `fsx_lustre` with a `SCRATCH_1` or `SCRATCH_2` `deployment_type` is refused; `PERSISTENT_1` and `PERSISTENT_2` deploy. |
| `aurora_scale_to_zero` | `aws-us-gov` | Aurora Serverless v2 scaling to 0 ACUs ([GovCloud](https://docs.aws.amazon.com/govcloud-us/latest/UserGuide/govcloud-aurora.html)) | `aurora_pgvector` with a `min_acu` of 0 is refused. |
| `pcs` | `aws-cn`, `aws-eusc` | AWS Parallel Computing Service ([PCS Regions](https://docs.aws.amazon.com/pcs/latest/userguide/service-endpoints-quotas.html)) | `pcs` is refused. |
| `session_manager` | `aws-eusc` | Systems Manager Session Manager ([EU sovereign](https://docs.aws.eu/esc/latest/userguide/systems-manager.html)) | `gco` refuses `--via-ssm`, and the synth warns when `eks_cluster.endpoint_access` is `PRIVATE`. |
| `capacity_blocks` | `aws-eusc` | EC2 Capacity Blocks for ML ([EU sovereign](https://docs.aws.eu/esc/latest/userguide/ec2.html)) | Nothing changes in the deployment; `gco capacity` finds no Capacity Blocks to reserve. |

API Gateway may not offer its enhanced TLS security policies in these partitions.
`api_gateway.tls_security_policy` defaults to `post-quantum` in every partition, and before a deploy the CLI asks API Gateway whether each Region accepts the policy.
A refusal stops the deploy before any stack changes, and `legacy` deploys there with API Gateway's default policy, which also accepts TLS 1.0 and 1.1 ([CUSTOMIZATION.md → API Gateway TLS Security Policy](CUSTOMIZATION.md#api-gateway-tls-security-policy)).

SageMaker HyperPod (`hyperpod`) deploys only to the commercial Regions where SageMaker publishes the HyperPod health-monitoring agent ([`gco/hyperpod_config.py`](../gco/hyperpod_config.py)), so the synth refuses it in the other three partitions.

The GPU instance families differ too.
The European Sovereign Cloud offers one, G6 ([instance types by Region](https://docs.aws.amazon.com/ec2/latest/instancetypes/ec2-instance-regions.html)), so the GPU NodePools that ask for P, G5, G6e or G7e instances never get a node there.
`gco capacity recommend-region --gpu` shows what a Region offers.

## Deploying to the European Sovereign Cloud

The European Sovereign Cloud needs its own account, created through its own sign-up, and credentials for it ([Getting started](https://docs.aws.eu/esc/latest/userguide/getting-started.html)).
Set every `deployment_regions` entry to `eusc-de-east-1`, its one Region:

```json
"deployment_regions": {
  "global": "eusc-de-east-1",
  "api_gateway": "eusc-de-east-1",
  "monitoring": "eusc-de-east-1",
  "regional": ["eusc-de-east-1"]
}
```

With the rest of the shipped `cdk.json`, the synth warns three times and deploys without tracing or mission memory.
Then:

- **Reach the EKS API another way.**
  The cluster's API endpoint is private by default, and `gco --via-ssm` reaches it through Session Manager, which the partition lacks.
  Connect over a VPN or AWS Direct Connect, or set `eks_cluster.endpoint_access` to `PUBLIC_AND_PRIVATE` with your networks in `eks_cluster.public_access_cidrs`.
  Only the commands that talk to the Kubernetes API need it, the ones with a `--via-ssm` option such as `gco jobs submit-direct`, `gco files ls` and `gco monitoring open`; `gco jobs submit` and `gco jobs submit-sqs` go through the API Gateway and SQS and do not.
- **Pick Bedrock models the partition offers.**
  Most `bedrock` model defaults in `cdk.json` are `global.` cross-Region inference profiles, which route to Regions outside the partition.
  Set them to models from the partition's [model list](https://docs.aws.amazon.com/bedrock/latest/userguide/models-regions.html) before using Mission, Swarm, autopilot or the capacity advisor.

No GCO deployment has run in the European Sovereign Cloud yet.
The gaps above come from its service-difference pages, and [How CI checks each partition](#how-ci-checks-each-partition) lists what CI proves without an account there.

## How CI checks each partition

The `unit:cdk:partitions` job ([`tests/test_partition_synthesis.py`](../tests/test_partition_synthesis.py)) synthesizes the app for each partition twice: with the shipped `cdk.json`, and with every opt-in feature the partition offers turned on.
Each synthesis must:

- pass the five cdk-nag rule packs with no unacknowledged finding;
- name no other partition in an ARN, and no other partition's DNS suffix in an endpoint hostname;
- hold nothing a gap rules out, such as a Global Accelerator outside `aws` or an Active Lambda tracing mode in `aws-eusc`;
- pass [cfn-lint](https://github.com/aws-cloudformation/cfn-lint) with no error for the partition's Regions.
  Its resource type check compares every resource type with the Region's CloudFormation registry, which cfn-lint bundles.
  For `eusc-de-east-1` the bundled registry is a copy of `us-east-1`'s, so there the gap checks are what stands in for it.

The job deploys nothing.
A green run shows that GCO synthesizes with what each partition offers, not that each AWS service behaves there as its documentation says.

## Adding a gap

When GCO starts to use a feature, or a partition's service-difference page lists a new difference:

1. Add a `Gap` to `GAPS` in `gco/partitions.py`, with the AWS page that states it for each partition.
2. Apply it where the feature is configured: a refusal or a turned-off default in `ConfigLoader._validate_partition_gaps` (`gco/config/config_loader.py`).
3. Add a check to `gap_findings` in `tests/test_partition_synthesis.py` if the templates can show the feature.
4. Add a row to the table above; `tests/test_partitions.py` holds the table to `GAPS`.

When AWS launches a feature in a partition, remove its partition from the gap and the row.
