# Kubectl Applier Simple

Applies Kubernetes manifests to [EKS](https://docs.aws.amazon.com/eks/latest/userguide/what-is-eks.html) clusters during [CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) deployment.
Pure Python implementation using the `kubernetes` client library — no Docker or kubectl binary required.

## Table of Contents

- [Trigger](#trigger)
- [How It Works](#how-it-works)
- [Supported Resource Kinds](#supported-resource-kinds)
- [CloudFormation Properties](#cloudformation-properties)
- [Environment Variables](#environment-variables)
- [IAM Permissions](#iam-permissions)
- [Dependencies](#dependencies)
- [Build](#build)

## Trigger

[CloudFormation](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/Welcome.html) Custom Resource — runs on stack Create, Update, and Delete.

## How It Works

### Create/Update

1. Configures a Kubernetes client with EKS token authentication. Every API
   call that sets no `_request_timeout` of its own gets a 10-second connect and
   30-second read timeout (`_K8S_REQUEST_TIMEOUT_SECONDS`), so a stalled
   API-server connection fails the call instead of holding the invocation
2. Reads all YAML files from the `manifests/` directory (sorted by filename)
3. Replaces placeholders (e.g., image URIs) with values from CloudFormation properties
4. Applies each resource with create-or-patch idempotency. Deployment creates
   retain their manifest `spec.replicas` seed; deployments carrying the
   `gco.aws/hpa-controls-replicas: "true"` ownership annotation omit that field
   from update patches so the HPA's scale-subresource decision is not reset.
   When the API server rejects a strategic merge with `422` because the live
   object and the manifest set mutually exclusive fields (a probe that moved
   between `httpGet`, `exec` and `tcpSocket`; a PodDisruptionBudget that moved
   from `minAvailable` to `maxUnavailable`), Deployments, StatefulSets,
   DaemonSets and PodDisruptionBudgets are replaced with the manifest at the
   live `resourceVersion` instead. The log line for any rejected resource
   carries the server's own Status message, not just the HTTP phrase.
   An existing cert-manager `Certificate` whose key never rotates
   (`privateKey.rotationPolicy: Never`, which is the internal CA) is patched
   with the key algorithm and size the live object has, not the manifest's:
   cert-manager cannot give such a Certificate a different key and would
   leave it not Ready, and a new CA key would orphan every leaf the old one
   signed. A new cluster gets the manifest's key.
5. Restarts key deployments in `gco-system` to pick up new images

### Delete

Always returns SUCCESS to prevent stuck stacks. Optionally skips resource deletion via `SkipDeletionOnStackDelete`.

## Supported Resource Kinds

The handler's `_SUPPORTED_MANIFEST_KINDS` is the authoritative list:

- **Core and apps:** Namespace, ServiceAccount, ConfigMap, Secret, Service, Pod, Deployment, StatefulSet, DaemonSet, Job, CronJob, HorizontalPodAutoscaler (`autoscaling/v2`), PodDisruptionBudget, PriorityClass, ResourceQuota, LimitRange, Lease, StorageClass, PersistentVolume, PersistentVolumeClaim, NetworkPolicy, APIService, CustomResourceDefinition, DeviceClass
- **RBAC:** ClusterRole, ClusterRoleBinding, Role, RoleBinding
- **Gateway API and AWS Load Balancer Controller:** GatewayClass, Gateway, HTTPRoute, LoadBalancerConfiguration, TargetGroupConfiguration
- **Karpenter:** NodePool (the shipped pools reference EKS Auto Mode's built-in `default` NodeClass) and self-managed Karpenter's EC2NodeClass, which GCO's Auto Mode clusters don't serve
- **cert-manager:** ClusterIssuer (cluster-scoped), Issuer, Certificate — GCO's internal CA chain and its TLS leaves
- **Admission policy:** ValidatingAdmissionPolicy, ValidatingAdmissionPolicyBinding (both cluster-scoped) — the per-container GPU cap on `gco-jobs` pods (`04-resource-quotas.yaml`), the issuance fence on the internal CA (`08-internal-ca-issuance.yaml`) and the tenant write fence (`09-tenant-write-fence.yaml`)
- **Prometheus Operator:** ServiceMonitor, PodMonitor
- **KEDA:** ScaledJob, ScaledObject
- **Kueue:** ClusterQueue, LocalQueue, ResourceFlavor
- **Kubeflow Trainer:** ClusterTrainingRuntime
- **Argo CD and Crossplane:** AppProject, Application, Function

## CloudFormation Properties

| Property | Required | Description |
|----------|----------|-------------|
| `ClusterName` | Yes | EKS cluster name |
| `Region` | Yes | AWS region |
| `ImageReplacements` | No | Dict of placeholder → value mappings |
| `SkipDeletionOnStackDelete` | No | If `"true"`, skip resource deletion on stack delete |

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `CLUSTER_NAME` | Yes | EKS cluster name |
| `REGION` | Yes | AWS region |

## IAM Permissions

- `eks:DescribeCluster` on the EKS cluster
- `sts:GetCallerIdentity` (a presigned URL for the EKS token; needs no IAM permission)
- `ssm:PutParameter` on `/<project>/addons/*` (per-phase apply status for `gco stacks addons status`)
- Kubernetes RBAC: cluster-admin or equivalent for manifest application

## Dependencies

- `boto3`, `kubernetes`, `PyYAML`, `urllib3` (see `requirements.txt`)

## Build

Requires a build step to package dependencies into `kubectl-applier-simple-build/`.
`gco stacks deploy` runs it automatically (`StackManager._build_kubectl_lambda`
in `cli/stacks/asset_builds.py`). By hand, install from the pinned `requirements.txt` for the
Lambda platform rather than your laptop's:

```bash
rm -rf lambda/kubectl-applier-simple-build
mkdir -p lambda/kubectl-applier-simple-build
cp lambda/kubectl-applier-simple/handler.py lambda/kubectl-applier-simple/eks_bearer_token.py \
  lambda/kubectl-applier-simple/requirements.txt lambda/kubectl-applier-simple-build/
cp -r lambda/kubectl-applier-simple/manifests lambda/kubectl-applier-simple-build/
python3 -m pip install -r lambda/kubectl-applier-simple/requirements.txt \
  -c requirements-lock.txt \
  -t lambda/kubectl-applier-simple-build/ --upgrade \
  --platform manylinux2014_x86_64 --only-binary=:all:
```
