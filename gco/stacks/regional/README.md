# Regional Stack Parts

`GCORegionalStack` ([`regional_stack.py`](../regional_stack.py)) is built from the mixins in this package, one module per concern of the regional stack.
Every mixin derives from `RegionalStackBase` in `base.py`, which is an `aws_cdk.Stack`.
`regional_stack.py` keeps the constructor, which creates the VPC and the job queues and calls the parts in order, and the stack outputs.

## Table of Contents

- [Files](#files)
- [How the Parts Fit Together](#how-the-parts-fit-together)
- [Adding to the Regional Stack](#adding-to-the-regional-stack)

## Files

| File | Description |
|------|-------------|
| `__init__.py` | Package docstring only; import each part from its module |
| `base.py` | `RegionalStackBase`: the attributes one part sets and another reads, the configuration readers several parts use (`_tracing_config`, `_pcs_config`, `_cost_monitoring_active` and the rest), `_create_irsa_role`, and, under `TYPE_CHECKING`, the methods one part calls on another |
| `bucket_identities.py` | `SharedBucketIdentity` and `PersistentBucketIdentity`, the buckets other stacks own and this stack reads back from SSM; a leaf module so `base.py` can name them without importing `buckets.py` |
| `buckets.py` | `BucketsMixin`: the regional shared bucket with its KMS key and access-logs bucket, the Cluster_Shared_Bucket and persistent-bucket identities read from SSM, the job-pod role's grants on those buckets and on the model bucket, the MLflow artifact role, and the replacements for the three bucket ConfigMaps |
| `custom_resources.py` | `CustomResourceRoleMixin`: the role every `cr.AwsCustomResource` runs as, its per-parameter SSM read grants, and the read of this Region's backend TLS certificate ARN |
| `databases.py` | `DatabasesMixin`: the optional ElastiCache Serverless Valkey cache and Aurora Serverless v2 PostgreSQL cluster with pgvector |
| `eks.py` | `EksClusterMixin`: the EKS Auto Mode cluster with its secrets key, control-plane subnets and OIDC provider, the developer access entries, and the EKS Capabilities |
| `eks_addons.py` | `EksAddonsMixin`: the Pod Identity Agent, Metrics Server, EFS CSI driver, CloudWatch Observability and FSx CSI driver add-ons, their IRSA roles, and the custom resources that attach those roles |
| `file_systems.py` | `FileSystemsMixin`: EFS and the optional FSx for Lustre file system, with their security groups, and the file system's data repository associations (its links to S3) |
| `global_accelerator.py` | `GlobalAcceleratorMixin`: the registration Lambda, which publishes the Gateway ALB (and registers it with Global Accelerator in the `aws` partition), and the deregistration guard |
| `helm_installer.py` | `HelmInstallerMixin`: the Helm installer Lambda, the convergence state machine, and the Helm teardown that runs when the stack is deleted |
| `helm_values.py` | `HelmValuesMixin`: which Helm charts are enabled, the Volcano image mirror, and the deploy-time values for MLflow, OpenCost and kube-prometheus-stack, with their TLS sidecars |
| `hpc.py` | `HpcMixin`: the optional AWS PCS and SageMaker HyperPod clusters |
| `images.py` | `ServiceImagesMixin`: one Docker image asset per platform service, built from `service_images/Dockerfile.service`, the image URI outputs, and, in a Region the global stack's ECR replication rule copies to, the repository creation template that gives the copies the image lifecycle policy |
| `local_zones.py` | `LocalZonesMixin`: a private subnet per Local Zone in cdk.json `local_zones` (outside the VPC's subnet groups, routed through the Region's NAT gateway), a drain resource per zone that removes its NodePools before the subnet goes, and the `{{LOCAL_ZONE_NODE_POOLS}}` replacement ([docs/LOCAL_ZONES.md](../../../docs/LOCAL_ZONES.md)) |
| `manifests.py` | `KubernetesManifestsMixin`: the kubectl-applier Lambda, the `{{PLACEHOLDER}}` replacements of the applier manifests, and `HelmInstallCharts`, the custom resource that starts the convergence |
| `mcp_role.py` | `McpRoleMixin`: the role the MCP server runs as (`GCO_MCP_ROLE_ARN`), its EKS access entry, and its ARN output |
| `monitoring.py` | `MonitoringMixin`: the CloudWatch Transaction Search custom resource and the daily CloudFormation drift detection |
| `network.py` | `NetworkMixin`: VPC Flow Logs and the gateway and interface VPC endpoints that `vpc_endpoints` selects |
| `service_roles.py` | `ServiceRolesMixin`: the IAM roles of the cluster's service accounts (job pods, platform services, AWS Load Balancer Controller, KEDA), their Pod Identity associations, and their grants |

## How the Parts Fit Together

- Every part creates its constructs on `self`, the stack, so a construct's path, and with it the resource's CloudFormation logical ID, does not depend on the module that defines it.
  A construct moved under a new parent gets a new logical ID, and CloudFormation replaces the resource (see [CDK Logical IDs](../../../CONTRIBUTING.md#cdk-logical-ids)).
- `GCORegionalStack.__init__` decides the order the parts run in. An attribute that one part sets and another reads is declared, with its type, on `RegionalStackBase`.
- The names that other modules and tests import from `gco.stacks.regional_stack` are re-exported there (its `__all__`).
  A test that patches a module-level name, such as a constant or a helper function, patches it in the module whose code looks the name up.

## Adding to the Regional Stack

1. Put the code in the part it belongs to. A new concern gets a new module with a mixin on `RegionalStackBase`, added to the bases of `GCORegionalStack` and to the table above.
2. Declare on `RegionalStackBase` each attribute that another part reads, and in its `TYPE_CHECKING` block each method that another part calls.
3. Call the new step from `GCORegionalStack.__init__`, or from the part whose step it extends, once its inputs exist.
4. Keep the logical IDs of a change that should not touch deployed resources: `tests/test_cdk_logical_ids.py` and `tests/test_cdk_synthesis_matrix.py` fail on any difference.
