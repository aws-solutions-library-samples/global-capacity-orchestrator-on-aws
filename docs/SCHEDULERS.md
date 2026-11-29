# Supported Schedulers & Orchestrators

GCO ships with seven scheduling and orchestration tools, each designed for different workload patterns.
[Volcano](https://volcano.sh/), [Kueue](https://kueue.sigs.k8s.io/), [KubeRay](https://docs.ray.io/en/latest/cluster/kubernetes/index.html), [KEDA](https://keda.sh/) and [Kubeflow Trainer](https://github.com/kubeflow/trainer) are enabled by default; Slurm (Slinky) and [YuniKorn](https://yunikorn.apache.org/) are opt-in.
([cert-manager](https://cert-manager.io/docs/) is installed alongside them for the schedulers' webhooks and the platform's API TLS, but it is not a scheduler.)
This page is the one place that describes how they coexist; each tool's own guide covers using it.

## Table of Contents

- [Quick Comparison](#quick-comparison)
- [How They Relate](#how-they-relate)
- [Choosing the Right Tool](#choosing-the-right-tool)
- [Combining Tools](#combining-tools)
- [Scheduler Coexistence](#scheduler-coexistence)
- [Configuration](#configuration)
- [Limitations](#limitations)

## Quick Comparison

| Tool | Type | Enabled | Best For |
|------|------|---------|----------|
| [Volcano](VOLCANO.md) | Batch scheduler | Yes | Gang scheduling, distributed training |
| [Kueue](KUEUE.md) | Job queue manager | Yes | Resource quotas, fair sharing, priority admission |
| [KubeRay](KUBERAY.md) | Ray operator | Yes | Distributed computing, hyperparameter tuning, Ray Serve |
| [KEDA](KEDA.md) | Event-driven autoscaler | Yes (mandatory) | Scale-to-zero, SQS triggers, metric-based scaling |
| [Kubeflow Trainer](DISTRIBUTED_TRAINING.md) | Training operator | Yes | Multi-node PyTorch `TrainJob`s against platform-shipped runtimes |
| [Slurm (Slinky)](SLURM_OPERATOR.md) | HPC scheduler | Opt-in | sbatch/srun/sacct workflows, HPC migration, whole-node GPU jobs, accounting; autoscaled partitions from zero |
| [Slurm (AWS PCS)](PCS.md) | Managed HPC scheduler | Opt-in | The same Slurm workflows on AWS Parallel Computing Service: EC2 node groups with native EFA, placement groups and Capacity Blocks, behind the same API and CLI as Slinky (`--backend pcs`) |
| [YuniKorn](YUNIKORN.md) | App-aware scheduler | Opt-in | Multi-tenant queues, hierarchical quotas, fair sharing |

> **Warning:** If you enable multiple schedulers with GPU quotas (Kueue ClusterQueues, Volcano Queues, YuniKorn queues, Slurm GPU NodeSets), ensure the total doesn't exceed your physical GPU count.
> See [GPU Quota Coordination](#gpu-quota-coordination) below — misconfiguration can deadlock your cluster.

## How They Relate

These tools operate at different layers and can be combined:

```text
                    ┌─────────────────────────────────┐
                    │         Job Submission          │
                    │  kubectl / gco CLI / REST API   │
                    └──────────────┬──────────────────┘
                                   │
              ┌────────────────────┼────────────────────┐
              │                    │                    │
     ┌────────▼────────┐   ┌───────▼───────┐  ┌─────────▼────────┐
     │   Kueue         │   │   KEDA        │  │   Slurm (Slinky) │
     │   Admission &   │   │   Event-driven│  │   HPC scheduler  │
     │   quota control │   │   autoscaling │  │   sbatch/srun    │
     └────────┬────────┘   └───────┬───────┘  └─────────┬────────┘
              │                    │                    │
     ┌────────▼────────────────────▼────────────────────▼─────────┐
     │                    Pod Scheduling                          │
     │         kube-scheduler  /  Volcano  /  YuniKorn            │
     └────────────────────────────┬───────────────────────────────┘
                                  │
     ┌────────────────────────────▼───────────────────────────────┐
     │                    Node Provisioning                       │
     │                    Karpenter (EKS Auto Mode)               │
     └────────────────────────────────────────────────────────────┘
```

- **Kueue** controls *admission* — decides when a job is allowed to start based on quota
- **KEDA** controls *scaling* — creates jobs/replicas in response to external events
- **Volcano** and **YuniKorn** control *pod scheduling* — decide which node a pod runs on
- **Slurm** is a separate scheduling layer — manages its own job queue and worker allocation
- **KubeRay** manages Ray clusters — handles distributed computing lifecycle
- **Kubeflow Trainer** runs multi-node training as `TrainJob`s — its pods go through whichever pod scheduler applies, and Kueue can gang-admit them
- **[Karpenter](https://karpenter.sh/)** provisions nodes — all schedulers benefit from automatic node scaling

## Choosing the Right Tool

### "I need to run a simple batch job"

Use a standard Kubernetes Job. No special scheduler needed.
→ `examples/simple-job.yaml`

### "I need all pods to start together (gang scheduling)"

Use **Volcano** or **YuniKorn**. Both support gang scheduling where all pods in a group must be schedulable before any start.
→ `examples/volcano-gang-job.yaml` or `examples/yunikorn-job.yaml`

### "I need resource quotas per team"

Use **Kueue** for Kubernetes-native quota management, or **YuniKorn** for hierarchical queue-based quotas.
→ `examples/kueue-job.yaml`

### "I need to scale workloads based on SQS/Kafka/metrics"

Use **KEDA**. It scales Deployments and Jobs from zero based on 60+ event sources.
→ `examples/keda-scaled-job.yaml`

### "I need distributed training with Ray"

Use **KubeRay**. It manages Ray clusters with autoscaling worker groups.
→ `examples/ray-cluster.yaml`

### "My team uses Slurm and I want to keep sbatch/srun"

Use **Slurm (Slinky)**.
Enable it (`helm.slurm.enabled` in `cdk.json`) and GCO deploys a production Slurm cluster: autoscaled CPU and GPU partitions, accounting with backups, a login pod, metrics and alerts, and `sbatch`/`squeue`/`sacct` through the GCO API (`gco slurm ...`).
→ `examples/slurm-cluster-job.yaml`, [SLURM_OPERATOR.md](SLURM_OPERATOR.md)

For Slurm's control plane run by AWS and whole EC2 instances as nodes (native EFA on every network card, cluster placement groups, Capacity Blocks), turn on the **AWS PCS** backend instead of, or next to, Slinky (`pcs.enabled`): the same `gco slurm` commands and `/api/v1/slurm` routes address it with `--backend pcs`. → [PCS.md](PCS.md)

### "I need multi-tenant fair sharing with a web UI"

Use **YuniKorn**. It provides hierarchical queues, DRF fair sharing, and a built-in web dashboard.
→ `examples/yunikorn-job.yaml`

## Combining Tools

Common combinations:

| Combination | Use Case |
|-------------|----------|
| Kueue + Volcano | Quota-controlled gang-scheduled training jobs |
| KEDA + Kueue | Event-triggered jobs with quota admission control |
| KubeRay + Kueue | Ray clusters with resource quota management |
| Slurm + KEDA | Slurm worker NodeSets that autoscale from zero on slurmctld's pending-job metrics (shipped) |
| Volcano + KEDA | Gang-scheduled jobs triggered by external events |

## Scheduler Coexistence

All of these tools can run on one cluster at the same time — the defaults plus whichever you opt into.
This works because they operate at different layers, but you need to understand how they interact to avoid resource conflicts.

### How Pod Routing Works

Each pod is handled by exactly one scheduler, determined by `schedulerName`:

| `schedulerName` | Set By | Scheduler |
|-----------------|--------|-----------|
| `yunikorn` | User (explicit in pod spec) | YuniKorn |
| `volcano` | User (explicit in Volcano Job spec) | Volcano |
| `default-scheduler` | Kubernetes default (or omitted) | kube-scheduler |

YuniKorn's admission controller is disabled in GCO. Pods must explicitly set `schedulerName: yunikorn` to use YuniKorn. This means:

- Standard Kubernetes Jobs → default kube-scheduler
- Jobs with `schedulerName: yunikorn` → YuniKorn
- Volcano Jobs → Volcano (explicit `schedulerName: volcano`)
- Slurm worker pods → default kube-scheduler
- System pods (KEDA, Kueue, cert-manager) → default kube-scheduler (no interference)

### GPU Quota Coordination

This is the most important thing to get right. GPU quotas are defined independently in multiple systems:

| System | Quota Mechanism | Scope |
|--------|----------------|-------|
| YuniKorn | Queue `max` resources | Pods scheduled by YuniKorn |
| Kueue | ClusterQueue `nominalQuota` | Jobs admitted by Kueue |
| Volcano | Queue `capability` | Volcano Jobs only |
| Slurm | `helm.slurm.partitions.<name>.max_nodes` × `gpus` per worker (checked against `resource_quota` at synth) | Slurm jobs only |

**The quotas don't talk to each other.**
If you configure 8 GPUs in YuniKorn queues, 8 in Kueue ClusterQueues, 4 in Volcano Queues, and 2 in Slurm GPU workers, you've promised 22 GPUs across systems — but you might only have 8 physical GPUs.

**Recommended approach:** Partition GPU capacity across the systems you actually use:

```text
Example: 8 physical GPUs
├── Slurm gpu partition: 0–4 workers × 1 GPU, held only while Slurm has GPU work (min_nodes 0)
├── Volcano Queue cap: 4 GPUs (for gang-scheduled training)
├── Kueue ClusterQueue: 4 GPUs (for standard batch jobs)
└── YuniKorn queue max: 8 GPUs (YuniKorn sees all pods, so set to total)
```

Since Kueue controls admission and YuniKorn controls scheduling, a Kueue-admitted job's pods flow through YuniKorn.
Set YuniKorn's queue max to total cluster capacity, and use Kueue's quotas for the actual per-team limits.

### What to Disable If You Don't Need It

Not every team needs all of these tools. Disable what you don't use to reduce complexity:

| If you only need... | Keep enabled | Disable |
|---------------------|-------------|---------|
| Simple batch jobs with quotas | Kueue, YuniKorn | Volcano, Slurm |
| Gang-scheduled distributed training | Volcano, Kueue | Slurm, YuniKorn |
| Slurm workflows (sbatch/srun) | Slurm, cert-manager | Volcano, YuniKorn |
| Ray distributed computing | KubeRay, Kueue | Volcano, Slurm |
| Multi-node PyTorch training | Kubeflow Trainer, Kueue | Volcano, Slurm, YuniKorn |
| Event-driven scaling only | KEDA | Volcano, Slurm, YuniKorn |

KEDA, KubeRay and Kubeflow Trainer are lightweight operators that don't conflict with anything — safe to leave enabled regardless (KEDA cannot be disabled at all; it backs the SQS queue processor).

## Configuration

A useful subset of schedulers is enabled by default, but every cluster is different.
Experiment to find which tools best suit your workloads and disable the ones you don't need — each enabled chart runs controller pods that consume CPU and memory on your system nodes.
Fewer charts means less overhead and faster deploys.

Every optional scheduler is toggled via the `helm` section in `cdk.json` — not by editing `lambda/helm-installer/charts.yaml`, whose `enabled` values are only defaults that cdk.json overrides.
KEDA has no toggle (it is always installed):

```json
{
  "context": {
    "helm": {
      "volcano": { "enabled": true },
      "kuberay": { "enabled": true },
      "kubeflow_trainer": { "enabled": true },
      "kueue": { "enabled": true },
      "cert_manager": { "enabled": true },
      "slurm": { "enabled": false },
      "yunikorn": { "enabled": false }
    }
  }
}
```

Then redeploy: `gco stacks deploy-all -y`.
To try a scheduler for one run without editing `cdk.json`, pass `--enable slurm,yunikorn` — see [Run-scoped Enablement Overrides](CUSTOMIZATION.md#run-scoped-enablement-overrides).
Chart versions and values live in [`lambda/helm-installer/charts.yaml`](../lambda/helm-installer/charts.yaml); the full chart table is in the [Customization Guide](CUSTOMIZATION.md#helm-chart-configuration).

## Limitations

- **Enabling all schedulers adds resource overhead.**
  Each scheduler runs controller pods that consume CPU and memory.
  If scheduler pods are stuck Pending, Karpenter needs to provision more system nodes — check `kubectl get nodes` and `kubectl get pods -A --field-selector=status.phase=Pending`.
- **No cross-scheduler quota enforcement.** GPU quotas in Kueue, Volcano, YuniKorn, and Slurm are independent. You must manually coordinate them to avoid overcommitting physical resources.
- **Gang scheduling deadlocks.**
  Both Volcano and YuniKorn support gang scheduling, but competing gang-scheduled jobs can deadlock if cluster capacity is insufficient.
  Monitor pending jobs and set appropriate `minAvailable`/`minMember` values.
- **Helm upgrade ordering.**
  Kueue's mutating webhook intercepts all Job and Deployment mutations.
  If Kueue's pod is down during a deploy, other chart upgrades can fail.
  GCO mitigates this by installing Kueue last and retrying with stale webhook cleanup.
