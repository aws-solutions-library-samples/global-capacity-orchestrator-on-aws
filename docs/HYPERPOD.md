# Amazon SageMaker HyperPod

GCO can attach an [Amazon SageMaker HyperPod](https://docs.aws.amazon.com/sagemaker/latest/dg/sagemaker-hyperpod.html)
cluster to a Region's EKS cluster. HyperPod's instance groups join `gco-<region>`
as nodes, so every scheduler GCO already runs (Kueue, Volcano, Slinky, the
Kubeflow Trainer) can place work on them, while HyperPod supplies what the
Karpenter node pools do not: deep health checks before a node takes work, a
health-monitoring agent that catches GPU, Neuron, kernel and network faults
while it runs, automatic reboot or replacement of a faulty node, and
[Training Plans](#training-plans) for GPU capacity reserved ahead of time.

HyperPod is **off by default** (`"hyperpod": {"enabled": false}` in
`cdk.json`). Nothing changes for a deployment until it is turned on.

## Table of Contents

- [What gets deployed](#what-gets-deployed)
- [How work reaches HyperPod nodes](#how-work-reaches-hyperpod-nodes)
- [Enabling it](#enabling-it)
- [Configuration reference](#configuration-reference)
- [Training Plans](#training-plans)
- [Preflight and status](#preflight-and-status)
- [Security](#security)
- [Live release validation](#live-release-validation)
- [Limitations](#limitations)

## What gets deployed

When `hyperpod.enabled` is true for a Region, the regional stack
(`gco/stacks/hyperpod_cluster.py`) adds:

| Resource | Purpose |
|----------|---------|
| `AWS::SageMaker::Cluster` `<project>-hyperpod` | The HyperPod cluster, with `Orchestrator.Eks` pointing at the regional EKS cluster and `NodeRecovery` from the block (`Automatic` by default). One instance group per `hyperpod.instance_groups` entry. HyperPod also creates the CloudWatch log group `/aws/sagemaker/Clusters/<cluster name>/<cluster id>` for the nodes' logs and never deletes it. The stack gives the group the retention of `cloudwatch_logs.retention_days` ([CloudWatch Logs Retention](CUSTOMIZATION.md#cloudwatch-logs-retention)) and deletes it with the stack, unless `removal_policy` is `retain`, which keeps the group with the cluster. After the stack is gone, `gco stacks destroy` deletes the group with the stack's other service-created log groups, also that of a retained cluster, and the live-validation harness owns it like the EKS control-plane group. |
| Execution role | Trusted by `sagemaker.amazonaws.com`; carries the AWS-managed `AmazonSageMakerClusterInstanceRolePolicy` plus the ENI, ECR and Pod Identity actions HyperPod documents for EKS orchestration, and read access to the lifecycle script. |
| `AWS::EKS::AccessEntry` of type `HYPERPOD_LINUX` | How the nodes authenticate to the cluster. The EKS cluster is access-entries only; this entry takes no access policies. |
| Security group `<project>-hyperpod-sg-<region>` | All traffic within the group (training traffic, EFA) and all traffic to and from the EKS cluster security group (kubelet and control plane, both ways). |
| Lifecycle script | `on_create.sh` (a logging no-op; EKS orchestration bootstraps the kubelet itself) placed under `hyperpod/lifecycle/` in the regional shared bucket by a custom resource, because `SourceS3Uri` is a prefix HyperPod copies whole onto every node. |
| `vpc-cni`, `kube-proxy` and `coredns` EKS add-ons | What makes self-managed nodes work on an EKS Auto Mode cluster. Auto Mode provides pod networking, kube-proxy and cluster DNS only for the nodes it manages, and AWS documents that a cluster mixing Auto Mode with other compute still needs these add-ons ([EKS add-ons, Considerations for Amazon EKS Auto Mode](https://docs.aws.amazon.com/eks/latest/userguide/eks-add-ons.html)). The two DaemonSets are anti-affine to Auto Mode nodes and land only on the HyperPod nodes; CoreDNS runs on the Auto Mode nodes and publishes the `kube-dns` Service that kube-proxy on the HyperPod nodes routes to (Auto Mode's own DNS has no Service for them to reach). The CNI's network policy agent follows `eks_cluster.network_policy_enforcement`, so the HyperPod nodes enforce the shipped NetworkPolicies like the Auto Mode nodes do. Builds are pinned in `gco/stacks/constants.py` (`EKS_ADDON_VPC_CNI`, `EKS_ADDON_COREDNS`, `EKS_ADDON_KUBE_PROXY_BY_MINOR` keyed by EKS minor); a Region without HyperPod gets none of them. |
| Kubernetes objects (via the kubectl-applier) | The fixed-name `aws-hyperpod` namespace, the three health-monitoring agent `DaemonSet`s (selected by each node's `gco.aws/accelerator` label, below) and the `deep-health-check` and `job-auto-restart` RBAC the service expects (`10-hyperpod-rbac.yaml`, `51-hyperpod-health-monitoring-agent.yaml`), and a Kueue `ResourceFlavor` / `ClusterQueue` / `LocalQueue` for the nodes (`post-helm-kueue-hyperpod-queue.yaml`). |
| `nvidia-device-plugin` Helm chart | Advertises the GPUs on HyperPod nodes; EKS Auto Mode's built-in plugin covers only Auto Mode nodes. Pinned to the HyperPod nodes by label. |

Every instance group's nodes carry the labels
`gco.aws/capacity-provider=hyperpod`,
`gco.aws/hyperpod-instance-group=<name>` and `gco.aws/accelerator`, and the
taint `gco.aws/hyperpod=true:NoSchedule`. The taint is what keeps platform
pods and ordinary jobs on the Karpenter node pools: only work that asks for
HyperPod lands on HyperPod.

`gco.aws/accelerator` is `nvidia`, `neuron` or `none`, by the family of the
group's instance type in
[`gco/config/accelerator_catalog.json`](../gco/config/accelerator_catalog.json)
(`ml.g5.8xlarge` is `nvidia`, `ml.trn1.32xlarge` is `neuron`, and a family the
catalog does not name, such as `m5`, is `none`). It decides which
health-monitoring agent `DaemonSet` runs on the node:
`health-monitoring-agent` on `nvidia`, `health-monitoring-agent-non-nvidia`
(NVIDIA hooks disabled) on `neuron`, and `health-monitoring-agent-non-accelerated`
on every other HyperPod node, including one that does not carry the label
yet. HyperPod's own chart tells the nodes apart by instance-type lists; GCO's
copy selects on the label, so there is no list to keep in step, and a new GPU
or Neuron family needs only its catalog entry, which the monthly dependency
scan asks for when HyperPod's chart lists a type of it.

The cluster is created after the regional add-on convergence starts, so the
namespace, agent and RBAC are applying before the first node boots, and it is
deleted before the add-on layer unwinds on stack deletion. It also depends on
the execution role's policy, not just the role: HyperPod deletes the nodes'
network interfaces as that role while the cluster is being deleted, so the
role's statements have to outlive the cluster.

## How work reaches HyperPod nodes

**Kueue (recommended).** The gated manifest ships a `LocalQueue` `gco-hyperpod`
in `gco-jobs` whose `ClusterQueue` admits onto the `gco-hyperpod-flavor`
`ResourceFlavor`. The flavor carries the node label as `nodeLabels` and the
HyperPod taint as a toleration, and Kueue injects both into every admitted
workload. A Job needs nothing but the queue name:

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: train-on-hyperpod
  namespace: gco-jobs
  labels:
    kueue.x-k8s.io/queue-name: gco-hyperpod
spec:
  suspend: true
  template:
    spec:
      restartPolicy: Never
      containers:
        - name: train
          image: public.ecr.aws/docker/library/python:3.14.11-slim
          command: ["python", "-c", "print('hello from hyperpod')"]
          resources:
            limits:
              nvidia.com/gpu: 1
```

The `ClusterQueue`'s nominal quotas come from `hyperpod.queue`; they are
admission caps, the instance groups are the real limit. It also covers
`aws.amazon.com/neuron` (the `max_gpu` quota) and `vpc.amazonaws.com/efa`
(five interfaces per unit of `max_gpu`), so Neuron and EFA Jobs are admitted;
see [KUEUE.md → Submitting Jobs](KUEUE.md#submitting-jobs).

The job API's toleration rule (`require_accelerator_toleration`, which
otherwise rejects a GPU request that does not tolerate `nvidia.com/gpu`) knows
this routing: HyperPod nodes carry no accelerator taint, only
`gco.aws/hyperpod=true:NoSchedule`, so a Job labelled for `gco-hyperpod` is
accepted without any toleration, and a Job that selects the nodes itself (the
next section) is accepted when it tolerates `gco.aws/hyperpod` and rejected,
with that taint named, when it does not.

**Any other scheduler.** Set the node selector and toleration yourself:

```yaml
nodeSelector:
  gco.aws/capacity-provider: hyperpod
tolerations:
  - key: gco.aws/hyperpod
    operator: Equal
    value: "true"
    effect: NoSchedule
```

A `TrainJob` sets them in a runtime patch on its `node` pod template
(`spec.trainer` has no scheduling fields; see
[`examples/kubeflow-trainjob.yaml`](../examples/kubeflow-trainjob.yaml)).
Trainer merges every patch that names the same replicated job into one pod
template, and the job API judges the merged template, so the selector and the
toleration may sit in different patches. Every pod template the patches set
must select HyperPod. Tolerations do not merge: a later patch that sets
tolerations for the same replicated job replaces the earlier list, so the
last such patch must carry the HyperPod toleration.

**Inference.** `gco inference deploy --capacity-type hyperpod` (and the MCP
`deploy_inference` tool) pins an endpoint's model pods to HyperPod nodes the
same way.

The jobs API reports where a job's pods landed (`GET /api/v1/jobs/{name}`,
`gco jobs get`): `node_capacity_type` is `hyperpod` for a HyperPod node, and
the node's HyperPod labels (`sagemaker.amazonaws.com/node-health-status`,
`sagemaker.amazonaws.com/deep-health-check-status`, the instance group) are
included in `node_labels`.

**Across Regions.** The global workload API routes through Global Accelerator
by endpoint health and network proximity, never by GPU inventory
([Global Routing](CONCEPTS.md#global-routing)); HyperPod changes nothing
there. The CLI's Region picker does know HyperPod. `gco jobs submit-sqs
--auto-region` reads the manifest first: one routed to HyperPod (either form
above) is placed only in a Region whose regional stack runs a HyperPod
cluster, and the command fails when no Region does rather than queueing the
Job where it could never start. `gco templates run --auto-region` reads the
rendered template the same way, and `gco dag run --auto-region` every step of
the pipeline, so one step routed to HyperPod limits the whole run to those
Regions. `gco capacity recommend-region --backend
hyperpod` (the MCP `recommend_region` tool's `backend`) is the same ranking
on its own. Those Regions are ranked on what SageMaker reports for the
cluster the stack's `HyperpodClusterName` output names: a cluster that is
`InService` with every instance group at its target count ranks ahead of one
that is not; a GPU pool known to be smaller than the GPUs the manifest
requests (or `--gpu-count`) ranks behind every pool that fits;
`--instance-type` keeps only Regions with an instance group of that type.
The pool is each group's node count times the GPU count of its `ml.*` type,
read from EC2's description of the type's EC2 twin (`ml.g5.8xlarge` →
`g5.8xlarge`); the read uses your credentials (`sagemaker:DescribeCluster`,
`ec2:DescribeInstanceTypes`), as `gco stacks hyperpod status` does. Among
equals, the Region's job queue decides (HyperPod work waits in the same queue
as everything else), then the larger pool. What the
picker cannot see is how many of those GPUs are busy: the CloudWatch agent
does not run on HyperPod nodes (it tolerates only the accelerator taints, not
`gco.aws/hyperpod`), so Container Insights GPU utilization excludes them, and
Kueue's `gco-hyperpod-queue` usage has no API route. A manifest not routed to
HyperPod is placed as before, on queue depth, Container Insights GPU
utilization and, for a named instance type, EC2 spot placement and pricing.
Training Plan discovery (`gco capacity find-training-plans`) is a read-only
search and feeds neither path.

## Enabling it

**The EKS minor comes first.** HyperPod picks each node's AMI from the EKS
cluster's Kubernetes version at `CreateCluster`, and it publishes that AMI per
minor, some weeks after EKS ships the minor (the public SSM tree
`/aws/service/sagemaker-hyperpod/ami/x86_64/eks-<minor>-amazon-linux-2023/latest/ami-id`
lists what exists; the
[AMI release notes](https://docs.aws.amazon.com/sagemaker/latest/dg/sagemaker-hyperpod-release-ami-eks.html)
follow it). `cdk.json` ships the newest EKS minor, which HyperPod usually does
not support yet, so a deployment that enables HyperPod sets
`kubernetes_version` to the newest minor the tree carries *before its first
deploy*: EKS cannot downgrade a running cluster, and a cluster already on an
unsupported minor has to wait for HyperPod to add it. The preflight's
`kubernetes-version` check reads the tree and fails on a minor without an AMI.
**The tree can list a minor before `CreateCluster` accepts it.** On
2026-11-23 it carried `eks-1.37` while `CreateCluster` refused 1.37 an hour
into a deploy ("Specified EKS cluster version is not supported. Supported
versions are 1.29, ..., 1.36"). The docs can too: on 2026-12-01 the
[EKS prerequisites](https://docs.aws.amazon.com/sagemaker/latest/dg/sagemaker-hyperpod-eks-prerequisites.html)
page listed 1.31 through 1.37, and `CreateCluster` in us-east-1 refused 1.37
the same way. No API lists the minors `CreateCluster`
accepts and it has no dry run, so the check also fails a minor above
`HYPERPOD_CREATE_CLUSTER_NEWEST_K8S` in `cli/hyperpod_preflight.py` (1.37),
the newest minor a release run has created a HyperPod cluster at: on
2026-12-23 one created a cluster at EKS 1.37 in us-east-1. The monthly
dependency scan reports when the tree reaches past it; the pin moves after a
release run at the newer minor succeeds. A deploy that fails this way anyway
prints the fix under `Likely cause:`.
It judges the minor the cluster will run when HyperPod is created: cdk.json's
before the first deploy, and once the cluster exists the version the cluster
itself reports, so a cluster upgraded outside the deploy is caught. A cdk.json
minor below the running one fails (the deploy would try to downgrade), and so
does one more than a minor above it (EKS upgrades one minor at a time).

```bash
# Turn it on in cdk.json; the instance-group options rewrite the block's first
# instance group (edit cdk.json directly for several groups)
gco stacks hyperpod enable --instance-type ml.g5.8xlarge --instance-count 1
gco stacks hyperpod enable --region us-east-1 --availability-zone us-east-1b --training-plan-arn arn:aws:sagemaker:us-east-1:123456789012:training-plan/p5
gco stacks deploy-all -y

# Or for one deploy only, without touching cdk.json
gco stacks deploy-all -y --enable hyperpod
```

`gco stacks deploy` and `deploy-all` run the HyperPod preflight first (see
below) when the Region has HyperPod on; `--skip-hyperpod-preflight` bypasses
it. Turning HyperPod off (`gco stacks hyperpod disable` and a redeploy)
deletes the cluster and its instances; `removal_policy: retain` keeps the
cluster, the execution role and the security group when the stack is deleted.

A per-Region overlay, `hyperpod_regions`, deep-merges over the global block:

```json
"hyperpod": {"enabled": false, "node_recovery": "Automatic"},
"hyperpod_regions": {
  "us-east-1": {
    "enabled": true,
    "availability_zone": "us-east-1b",
    "instance_groups": [{"name": "p5", "instance_type": "ml.p5.48xlarge", "instance_count": 4}]
  }
}
```

## Configuration reference

All keys live under `hyperpod` in `cdk.json` (and under `hyperpod_regions.<region>`
for a per-Region overlay). Every key is validated at synth time by
`gco/hyperpod_config.py`; unknown keys fail by name.

| Key | Default | Meaning |
|-----|---------|---------|
| `enabled` | `false` | Deploy the HyperPod cluster in this Region. |
| `cluster_name` | `null` (`<project>-hyperpod`) | `ClusterName`; 1–63 letters, digits and hyphens. |
| `node_recovery` | `"Automatic"` | `Automatic` reboots or replaces a node the health checks fail; `None` only labels it. |
| `availability_zone` | `null` (first EKS-supported private subnet) | The zone the instance groups launch into. HyperPod clusters are zonal; set this to match a Training Plan or Capacity Block. |
| `instance_groups[]` | one group `accelerated`, `ml.g5.8xlarge`, count 1 | The instance groups; names must be unique, an enabled block needs at least one. |
| `instance_groups[].name` | `accelerated` | `InstanceGroupName`. |
| `instance_groups[].instance_type` | `ml.g5.8xlarge` | A HyperPod (`ml.*`) instance type. |
| `instance_groups[].instance_count` | `1` | Instances in the group (0–10000; 0 keeps the group defined but empty). |
| `instance_groups[].threads_per_core` | `1` | 1 disables hyperthreading, 2 keeps it. |
| `instance_groups[].deep_health_checks` | `[]` | `OnStartDeepHealthChecks` SageMaker runs when an instance is created or replaced: `InstanceStress` (hardware, DCGM and EFA tests on the instance), `InstanceConnectivity` (NCCL tests across the group). Off by default because they hold each new instance for about two hours, and because SageMaker accepts `InstanceConnectivity` only for instance families with multi-node GPU networking (`CreateCluster` named G5 and G6 from 8xlarge up, P4, P5, P6 and Trn on 2026-10-31; it refuses `ml.g4dn.xlarge`). Turn them on per group for production training capacity. |
| `instance_groups[].training_plan_arn` | `null` | A SageMaker Training Plan whose reserved capacity this group launches into (see below). |
| `instance_groups[].data_volume_size_gb` | `null` | Size of an additional EBS volume SageMaker attaches to every instance in the group and mounts at `/opt/sagemaker` (1–16384 GB); `null` attaches none. The root volume is sized by SageMaker and cannot be set here: the API accepts `RootVolume: true` only to encrypt the root volume with your own KMS key, and rejects a size with it. |
| `queue.max_cpu` / `max_memory` / `max_gpu` | `"1000"` / `"4Ti"` / `"64"` | Nominal quotas of the `gco-hyperpod-queue` Kueue ClusterQueue (Kubernetes quantities). `max_gpu` also sets the `aws.amazon.com/neuron` quota and, times five, the `vpc.amazonaws.com/efa` quota. |
| `removal_policy` | `"destroy"` | `retain` keeps the cluster, execution role and security group on stack deletion. |

The run-scoped CDK context `hyperpod_overrides` (a JSON object) deep-merges
over the block for one deploy; the live release validation uses it to turn
HyperPod on without editing `cdk.json`.

## Training Plans

A [SageMaker Training Plan](https://docs.aws.amazon.com/sagemaker/latest/dg/reserve-capacity-with-training-plans.html)
reserves GPU capacity for a fixed window, the SageMaker counterpart of an EC2
Capacity Block. `gco capacity` searches and lists them next to the Capacity
Block commands:

```bash
# Offerings for 4x ml.p5.48xlarge for a week, starting on or after a date, usable by a HyperPod cluster
gco capacity find-training-plans -i ml.p5.48xlarge -c 4 -r us-east-1 --duration-hours 168 --start-after 2026-11-10

# Plans the account already holds
gco capacity training-plans -r us-east-1
```

To launch an instance group into a plan, put its ARN in
`instance_groups[].training_plan_arn` (the group's `instance_type` and
`availability_zone` must match the plan). Purchasing a plan is an account
commitment and stays a console or `aws sagemaker create-training-plan`
action; GCO reports the offerings and never buys one.

## Preflight and status

```bash
gco stacks hyperpod preflight -r us-east-1   # or --all-regions
gco stacks hyperpod status -r us-east-1
```

The preflight checks, per Region, what would make the deploy fail or the
nodes never join: the Region publishes a health-monitoring agent image,
HyperPod publishes a node AMI for the EKS minor the cluster runs (cdk.json
`kubernetes_version`; see [Enabling it](#enabling-it)), the
account's `<instance type> for cluster usage` Service Quotas cover every
instance group's count (the applied value, or AWS's default for a quota the
account never had changed; a type with neither is not a HyperPod type in the
Region), each instance group's type is one the installed botocore's SageMaker
model offers HyperPod (`ClusterInstanceType`; a typo, or a type HyperPod does
not offer such as `ml.inf2.*`, is a warning, because a botocore older than the
service can lag a new type; the check also names the `gco.aws/accelerator`
value and agent the group's nodes get), each `training_plan_arn` exists, is
`Active` or `Scheduled`,
targets HyperPod clusters, reserves the group's instance type and sits in the
configured zone, the configured Availability Zone exists, the EKS cluster
(once deployed) is `ACTIVE` and authenticates with access entries, and no
HyperPod cluster of the same name that this project does not own exists. An
AWS error while checking is a warning; only a fact that would break the
deploy fails it. `status` shows the block as configured (cluster name, node
recovery, zone, instance groups, Kueue quotas, removal policy) and, when the
stack is deployed, the cluster SageMaker describes under the published name:
its `ClusterStatus`, any failure message, and every instance group's current
and target counts. The MCP server exposes both as `hyperpod_status` and
`hyperpod_preflight`; the jobs API reports the node health labels of the
nodes that ran a job (see [How work reaches HyperPod nodes](#how-work-reaches-hyperpod-nodes)).

## Security

- The nodes authenticate with the `HYPERPOD_LINUX` access entry of their
  execution role only; no `aws-auth` ConfigMap, no cluster-admin grants.
- The execution role holds the AWS-managed cluster-instance policy, the
  documented EKS-node actions (the VPC CNI's `AmazonEKS_CNI_Policy` actions,
  because `aws-node` on a HyperPod node runs with the node's credentials, plus
  image pulls and Pod Identity; `ec2:CreateTags` is scoped to network
  interfaces), `s3:GetObject` under the lifecycle prefix and `s3:ListBucket` on
  the regional shared bucket (HyperPod validates the role's access to
  `SourceS3Uri` from its control plane before a node launches, and that check
  lists the bucket in a form a prefix condition denies — the node then sits in
  `Pending` with "Execution role provided does not have permissions to access
  the bucket"); the nodes can read object keys of the bucket but no object
  outside the lifecycle prefix.
- The security group admits security-group sources only (itself and the EKS
  cluster group), never a CIDR.
- The health-monitoring agent runs non-root with every capability dropped,
  a read-only root filesystem and `RuntimeDefault` seccomp; its host `/var/log`,
  `/dev/kmsg` and `/etc/localtime` mounts are the agent's contract, and so are
  the node's network and PID namespaces, which its node checker uses (since
  agent 1.0.3557.0) to read the host's network interfaces and the VPC CNI's
  introspection endpoint and to find the `aws-k8s-agent` process.
- Three agent DaemonSets cover every HyperPod node once, selected by its
  `gco.aws/accelerator` label: one for `nvidia`, one for `neuron`, and one for
  every other node (CPU-only instance groups, and a node that does not carry
  the label yet). All three select only nodes labelled
  `gco.aws/capacity-provider=hyperpod`, so none runs on the Auto Mode nodes.
- The `aws-hyperpod` namespace is labelled for the `privileged` Pod Security
  level because of those mounts; nothing else runs there.
- The agent manifest is a copy of the HyperPod team's chart
  ([aws/sagemaker-hyperpod-cli](https://github.com/aws/sagemaker-hyperpod-cli),
  `helm_chart/HyperPodHelmChart/charts/health-monitoring-agent`), which the
  helm-installer cannot consume because no chart index is published. The
  monthly `deps-scan` workflow's **HyperPod Health Monitoring Agent** surface
  compares the DaemonSets, the pinned image tag and the Region map against the
  chart, checks that every instance type the chart's NVIDIA and Neuron agents
  select has its family in the accelerator catalog with the same accelerator,
  and names what to add, remove or bump (see `docs/MAINTENANCE.md`).

## Live release validation

Every release run deploys HyperPod through the run-scoped `hyperpod_overrides`
context (an `ml.g4dn.xlarge` and an `ml.m5.xlarge` instance group of one instance each, deep health checks off) and the `hyperpod` action proves
it end to end: SageMaker describes the cluster `InService` with every instance
group at its target count and every instance `Running`, each node carries the
`gco.aws/accelerator` value of its instance type and runs the one
health-monitoring agent DaemonSet whose node affinity selects its labels (the
NVIDIA DaemonSet on the GPU node, the non-accelerated one on the CPU node),
`Ready` with no restarts,
a Job submitted through
the GCO API to the `gco-hyperpod` queue and requesting one GPU completes, and
the jobs API's placement report puts its pod on a `hyperpod` node. The account
preflight runs first, and the final inventory counts HyperPod clusters as a
residual category so one left behind fails the run. Because `cdk.json` ships
the newest EKS minor and HyperPod's node AMI trails it, the run passes
`gco release validate --kubernetes-version <minor>` with the newest minor the
AMI tree carries: the clusters deploy at that minor (the same `kubernetes_version`
CDK context a deployment sets in `cdk.json`), the preflight checks it, the
`topology` action verifies it, and it is part of the resume identity. See
[LIVE_RELEASE_VALIDATION.md](LIVE_RELEASE_VALIDATION.md).

The preflight and status commands also run against the
[Floci emulator](FLOCI_TESTING.md) in CI for the halves it models (EKS access
mode, the zone, a real Service Quotas page, CloudFormation outputs); SageMaker's
HyperPod and training-plan operations are not modeled there, so those tests
prove each refusal lands on the documented path and the cluster-facing checks
stay in the unit suite.

## Limitations

- EKS orchestration only. HyperPod's Slurm orchestration is not a GCO Slurm
  backend; [AWS PCS](PCS.md) and [Slinky](SLURM_OPERATOR.md) are.
- The EKS minor is bounded by HyperPod's node AMIs, which trail new EKS
  minors; a Region with HyperPod on runs the newest minor the AMI tree
  carries, not necessarily the one `cdk.json` ships (see
  [Enabling it](#enabling-it)). Pods on HyperPod nodes resolve DNS through
  the `coredns` add-on's pods on the Auto Mode nodes, so a HyperPod node
  depends on the Auto Mode node pools for DNS.
- One Availability Zone per cluster, as HyperPod requires.
- The EFA and Neuron device plugins GCO installs target EC2 instance types;
  EFA on HyperPod `ml.p*`/`ml.trn*` nodes needs their node affinities
  extended (tracked as a follow-up).
- HyperPod's job auto-restart integrates with the Kubeflow Training
  Operator's `PyTorchJob` (v1); GCO ships the Kubeflow Trainer v2
  (`TrainJob`), so auto-restart applies to `PyTorchJob`s you install the
  operator for yourself.
- HyperPod task governance (HyperPod's own Kueue install) is not installed;
  GCO's Kueue is the single queueing layer.
- Region selection sees HyperPod's size, not its load. `--auto-region` and
  `recommend-region --backend hyperpod` know which Regions run HyperPod, the
  cluster's health and its GPU pool, but not how many of those GPUs are busy:
  the CloudWatch agent does not run on HyperPod nodes and Kueue's queue usage
  is not exposed by the API, so the Region's shared job queue stands in for
  load. The global API's health-based routing stays unaware of HyperPod (see
  [How work reaches HyperPod nodes](#how-work-reaches-hyperpod-nodes)).
