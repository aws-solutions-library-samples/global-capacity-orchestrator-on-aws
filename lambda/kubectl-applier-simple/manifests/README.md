# GCO Kubernetes Manifests

Applied to each regional [EKS](https://docs.aws.amazon.com/eks/latest/userguide/what-is-eks.html) cluster by the `kubectl-applier` [Lambda](https://docs.aws.amazon.com/lambda/latest/dg/welcome.html)
(`../handler.py`) during [CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) deployment. The handler globs this directory and
applies files in **sorted filename order**, so the numeric prefix controls
sequencing — there is no hardcoded file list, so adding a manifest never
requires a handler change.

## Table of Contents

- [How Manifests Are Applied](#how-manifests-are-applied)
- [Naming Convention](#naming-convention)
- [File Groups](#file-groups)
- [Files](#files)
- [Platform Workload Contract](#platform-workload-contract)
- [Template Variables](#template-variables)
- [Adding New Manifests](#adding-new-manifests)

## How Manifests Are Applied

Two passes, driven by the convergence pipeline:

1. **Main pass** — every `NN-*.yaml` file, applied before the Helm charts
   install. Runs in sorted filename order.
2. **Post-Helm pass** — every `post-helm-*.yaml` file, applied *after* Helm
   installs the CRDs those resources depend on (KEDA, Prometheus Operator,
   Kueue, etc.).

Two behaviors are worth knowing:

- **Feature convergence by placeholder.** Every `{{VARIABLE}}` is substituted
  at deploy time (see [Template Variables](#template-variables)). If a file still
  contains an `UPPER_SNAKE` placeholder *after* substitution, the handler skips
  applying that file and deletes only the exact resources inventoried for that
  disabled feature. [FSx](https://docs.aws.amazon.com/fsx/latest/LustreGuide/what-is.html) convergence removes the three managed PVCs, PVs, and
  StorageClass; Valkey and [Aurora](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/CHAP_AuroraOverview.html) convergence removes their namespaced
  ConfigMaps; observability convergence removes its managed storage, exporters,
  dashboards, monitors, rotation job, service account, and bindings; queue
  convergence removes its managed `ScaledJob`. Missing resources are no-ops,
  while any other deletion error fails the deployment rather than leaving stale
  resources silently active. Disabling FSx detaches the managed Kubernetes
  storage objects and can disrupt workloads that still reference those claims;
  it does not erase the external FSx file system itself. The TLS objects of an
  optional feature go with it: observability convergence also removes the
  `grafana-tls` Service and the `grafana-tls` / `gco-monitoring-trust`
  Certificates, cost-monitoring convergence the `opencost-tls` Service and the
  `opencost-tls` / `cost-monitor-tls` Certificates, each Certificate before its
  Secret because cert-manager leaves the Secret (and its key) behind.
- **Numbers order files, they don't identify them.** The prefix only sets apply
  order within a pass. Gaps between decade blocks are intentional headroom for
  future inserts; a missing number has no effect.

## Naming Convention

```text
NN-group-name.yaml          # main pass (applied before Helm)
post-helm-name.yaml         # post-Helm pass (applied after Helm installs CRDs)
```

The `post-helm-` prefix is the only signal the handler needs — no handler
change is required to add a new CRD-dependent resource, just use the prefix.

## File Groups

| Range | Group | Description |
|-------|-------|-------------|
| `00-19` | Foundation & networking | Namespaces, service accounts, RBAC, network policies, resource quotas, priority classes, the kro capability's tenant RBAC, the internal CA's issuance fence, the tenant write fence, SageMaker HyperPod's namespace and RBAC |
| `20-29` | Storage | [EFS](https://docs.aws.amazon.com/efs/latest/ug/whatisefs.html), FSx Lustre, cluster-shared bucket, Valkey, Aurora pgvector, observability gp3 |
| `30-39` | System services | health-monitor, manifest-processor, inference-monitor, inference-proxy, cost-monitor — every Deployment follows the [platform workload contract](#platform-workload-contract) |
| `40-49` | NodePools | GPU (x86, ARM, keep-warm), inference, [EFA](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/efa.html) (training + mooncake), Neuron, CPU |
| `50-59` | GPU observability and node health | DCGM exporter, the SageMaker HyperPod health-monitoring agent |
| `post-helm-*` | Post-Helm | Resources needing Helm CRDs: the cert-manager internal CA and in-cluster TLS certificates, Gateway API entrypoint, KEDA ScaledJob, Prometheus monitors, Grafana dashboards/rotation, Kueue metrics RBAC, the self-managed Argo CD fence and root Application, the Crossplane composition function and RBAC |

## Files

### Foundation & Networking (00–19)

| File | Contents |
|------|----------|
| `00-namespaces.yaml` | `gco-system`, `gco-jobs`, `gco-inference` namespaces |
| `01-serviceaccounts.yaml` | `gco-service-account` in `gco-jobs` and `gco-inference` ([IRSA](https://docs.aws.amazon.com/eks/latest/userguide/iam-roles-for-service-accounts.html) role-ARN annotation; token automount disabled) |
| `02-rbac.yaml` | Per-service `ClusterRole`/`Role` + platform-service `ServiceAccount`s + bindings (least-privilege); the four pre-created health-monitor election `Lease`s (`gco-health-monitor-alb-sync`, `gco-health-monitor-webhooks`, `gco-health-monitor-keep-warm`, `gco-health-monitor-pod-terminations`) and the inference monitor's `inference-monitor-leader` in `gco-inference`, so each Role grants `get`/`update` on named objects instead of `create` on every Lease; `gco-health-monitor-keep-warm-records`, the health monitor's `get`/`patch` on Jobs in `gco-jobs` for the keep-warm idle and pod termination records; `gco-mcp-server-read`, bound to the `gco:mcp-server-read` group of the MCP server role's EKS access entry, reads nodes and NodePools (the entry's AmazonEKSViewPolicy covers the rest) |
| `03-network-policies.yaml` | The network posture of all three namespaces: default-deny ingress in `gco-system` (each platform Deployment admitted on the one TLS port its sidecar serves — 8443 for the [ALB](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/introduction.html)-targeted API sidecars, 9443 for the inference monitor's metrics sidecar — while every plaintext listener stays on pod loopback) and in `gco-jobs` (with everything allowed between job pods), DNS + HTTPS egress, egress to the node's EKS Pod Identity Agent (`169.254.170.23:80`, the credentials behind every Pod Identity association), in-VPC egress for jobs from `vpc_endpoint_cidrs`, and default-deny ingress in `gco-inference`, where the inference proxy reaches model pods on their TLS sidecar port 8443 only, model pods reach each other and the Mooncake master, and any other pod accepts nothing |
| `04-resource-quotas.yaml` | `ResourceQuota` + `LimitRange` for `gco-jobs` (namespace CPU/memory/GPU/pod caps; per-container CPU/memory defaults and caps) and the per-container GPU cap: `ValidatingAdmissionPolicy` + binding `gco-jobs-container-gpu-limit` (Deny, fail closed) on pod creates, holding each container and init container to `resource_quota.container_max_gpu` GPUs in its limits and requests. The `LimitRange` names no GPU: any GPU entry, even `0`, makes the ExtendedResourceToleration admission plugin give every pod a toleration of the GPU node taint, so CPU-only pods land on, and provision, GPU nodes. The policy's `gco.io/container-max-gpu` annotation is the cap `GET /api/v1/policy` reports |
| `05-priority-classes.yaml` | `gco-platform-critical` `PriorityClass` (value 1000000) — referenced by every platform-service pod spec (30–34 + the post-Helm SQS consumer) so control-plane pods preempt default-priority user workloads under node pressure instead of being starved by them |
| `06-network-policy-controller.yaml` | The `kube-system/amazon-vpc-cni` ConfigMap that switches the EKS Auto Mode network policy controller on (rendered from `cdk.json` `eks_cluster.network_policy_enforcement`, default `true`) — without it every NetworkPolicy above is stored and enforced by nothing; inert on kind, where Calico enforces |
| `07-kro-tenant-access.yaml` | [kro EKS Capability](../../../docs/EKS_CAPABILITIES.md) tenant RBAC, bound to the Kubernetes user the capability acts as (`{{KRO_CAPABILITY_USERNAME}}`, `arn:<partition>:sts::<account>:assumed-role/<role>/KRO`): ClusterRole/Binding `gco-kro-read` (get/list/watch on the tenant workload kinds cluster-wide, never Secrets) and Role/RoleBinding `gco-kro-compose` in `gco-jobs` and `gco-inference` (the apply/prune verbs on the same kinds). No `ResourceQuota`, `LimitRange`, `NetworkPolicy`, `Role` or `RoleBinding` — **skipped and pruned when kro is disabled** |
| `08-internal-ca-issuance.yaml` | The issuance fence on GCO's internal CA: `ValidatingAdmissionPolicy` + binding `gco-internal-ca-issuance` (Deny, fail closed). `gco-internal-ca` signs only the listed GCO leaves, each with exactly its own DNS names and never as a CA; `gco-internal-ca-bootstrap` signs only the CA; only cert-manager's controller may create or complete a `CertificateRequest` for either, and only for one of those Certificates. A tenant's own `Issuer` is untouched. Base pass, so it is enforced before cert-manager or the CA exist; a new leaf needs an entry in its `internalLeaves` ([ARCHITECTURE.md](../../../docs/ARCHITECTURE.md#in-cluster-tls)) |
| `09-tenant-write-fence.yaml` | The write fence on GCO's objects in the tenant namespaces: `ValidatingAdmissionPolicy` + binding `gco-tenant-write-fence` (Deny, fail closed) on creates and updates of ConfigMaps, Secrets, Services, Deployments and StatefulSets in `gco-inference` and `gco-jobs`. In `gco-inference` only the inference monitor creates objects labelled `gco.io/type: inference` (and the shared `mooncake-master`), adds or removes that label, changes what they run or carry, creates the `<name>-tls-proxy` / `-pd-proxy` / `-mooncake` ConfigMaps its pods mount, sets, changes or removes the `gco.io/endpoint` label on what it manages, or touches its provenance annotations; only cert-manager writes `gco-inference/gco-inference-tls`; only trust-manager writes `gco-jobs/gco-internal-ca`. No requester is exempt; DELETE and subresources are not matched. Base pass, so it is enforced before cert-manager issues the endpoint keypair ([ARCHITECTURE.md](../../../docs/ARCHITECTURE.md#tenant-write-fence)) |
| `10-hyperpod-rbac.yaml` | [SageMaker HyperPod](../../../docs/HYPERPOD.md) prerequisites on the EKS cluster: the fixed-name `aws-hyperpod` `Namespace` and the three identities the service expects — `health-monitoring-agent` (ServiceAccount, ClusterRole, ClusterRoleBinding: read nodes, patch node conditions, emit events), `deep-health-check-service-account` (list nodes, patch pods) and `job-auto-restart` (bound to the Kubernetes user `hyperpod-service-linked-role`, HyperPod's own access entry, to restart PyTorchJobs on a replaced node). Rendered from HyperPod's own Helm chart as raw manifests so they converge and prune with the add-on layer — **skipped and pruned when HyperPod is disabled** |

### Storage (20–29)

| File | Contents |
|------|----------|
| `20-storage-efs.yaml` | EFS `StorageClass` + PVCs in all namespaces (dynamic provisioning) |
| `21-storage-fsx.yaml` | FSx Lustre `StorageClass` + PVs + PVCs — **pruned when FSx is disabled** |
| `22-storage-cluster-shared-bucket.yaml` | `gco-cluster-shared-bucket` `ConfigMap` (name/ARN/region) in all namespaces — always present |
| `23-storage-valkey.yaml` | Valkey endpoint `ConfigMap` in `gco-jobs`, the one namespace whose egress reaches it (copies earlier releases put in `gco-system`/`gco-inference` are swept) — **pruned when Valkey is disabled** |
| `24-storage-aurora-pgvector.yaml` | `gco-aurora-pgvector` `ConfigMap` (endpoint/port/secret/db) in `gco-jobs`, the one namespace whose egress reaches it (copies earlier releases put in `gco-system`/`gco-inference` are swept) — **pruned when Aurora pgvector is disabled** |
| `25-storage-observability-gp3.yaml` | `gco-observability-gp3` `StorageClass` backing Prometheus/Grafana/Alertmanager PVCs — **pruned when observability is disabled** |
| `26-storage-vector-store.yaml` | `gco-vector-store` `ConfigMap` (table/index/embedding-model/region) in all namespaces, pointing pods at their local global-table replica — **pruned when the vector store is disabled** |
| `27-storage-regional-persistent-bucket.yaml` | `gco-regional-persistent-bucket` `ConfigMap` (name/ARN/region) in `gco-jobs`, pointing jobs at their Region's persistent bucket, which `gco upgrade` leaves standing — **skipped and pruned when `regional_persistent_bucket.enabled` is false** |
| `27-storage-regional-shared-bucket.yaml` | `gco-regional-shared-bucket` `ConfigMap` (name/ARN/region) in all namespaces, pointing pods at their own region's always-on general-purpose bucket — always present |
| `28-storage-slurm-gp3.yaml` | `gco-slurm-gp3` gp3 `StorageClass` for the Slurm controller's state claim (created by the Slinky chart from `helm.slurm.controller.state_storage_size`) and the in-cluster accounting database — **skipped and pruned when Slurm is disabled** |
| `29-slurm-accounting-db.yaml` | The Slurm accounting database: `Secret` `slinky-slurm-mariadb` (its two keys generated in-cluster by the applier via `gco.io/generate-keys`, never shipped), `Service` and single-replica `StatefulSet` `slinky-slurm-mariadb` (MariaDB 11.8 on a `gco-slurm-gp3` claim it deletes with itself, on-demand nodes, do-not-disrupt, platform priority) that slurmdbd (the Slinky `Accounting` CR) connects to; applied before the Slinky chart so slurmctld's first boot finds its dbd — **skipped and pruned when Slurm is disabled or accounting uses an external database** |

### System Services (30–39)

| File | Contents |
|------|----------|
| `30-health-monitor.yaml` | `Deployment` + `PodDisruptionBudget` + TLS-only `Service`; the application binds pod loopback and a same-image sidecar (`gco.services.tls_proxy`) hot-reloads the cert-manager leaf in place on port 8443 without rebinding its listener; the application carries the tracing switches (`GCO_TRACING_ENABLED`, `GCO_TRACING_SAMPLE_RATIO`) |
| `31-manifest-processor.yaml` | `Deployment` + `PodDisruptionBudget` + TLS-only `Service`; the application binds pod loopback and a same-image sidecar (`gco.services.tls_proxy`) hot-reloads the cert-manager leaf in place on port 8443 without rebinding its listener. The application carries the tracing switches and a separate `ca.crt`-only projection of its own leaf Secret at `/var/run/gco/ca` for its verified cost-monitor client. Replica count and application-container limits come from `cdk.json` `manifest_processor.replicas` / `resource_limits`; `gco.aws/hpa-controls-replicas` follows `manifest_processor.autoscaling.enabled` |
| `32-inference-monitor.yaml` | Leader-elected reconciler `Deployment` (two replicas: leader + hot standby) + `PodDisruptionBudget`; its Prometheus endpoint binds `127.0.0.1:9090` (exec probes) and a same-image `metrics-tls-proxy` sidecar serves it on 9443 with the `inference-monitor-tls` leaf |
| `33-inference-proxy.yaml` | Dedicated inference `Deployment` with a hot-reloading TLS proxy sidecar that activates rotated leaves in place without rebinding its listener (created at the HPA floor; HPA owns updates) + per-container application CPU/memory and TLS CPU `HorizontalPodAutoscaler` signals (bounds and TLS defaults from `cdk.json` `inference_proxy`: 3–10 replicas, `100m` request, 70% target) + one-disruption-at-a-time `PodDisruptionBudget` + 15-minute stream-drain lifecycle + TLS-only `Service`; the application carries the tracing switches and a `ca.crt`-only CA mount for its verified model-endpoint client |
| `34-cost-monitor.yaml` | Cost monitor `ServiceAccount` + single-replica `Recreate` `Deployment` (application on pod loopback with the tracing switches and a `ca.crt`-only CA mount for its OpenCost client, `api-tls-proxy` sidecar on 8443 with the `cost-monitor-tls` leaf, loopback exec probes) + TLS-only `Service` on 8443 + three `NetworkPolicy` rules (manifest-processor ingress/egress on 8443, egress to the [OpenCost](https://opencost.io/) TLS front door on 9443) — **skipped and pruned when cost monitoring is disabled** |
| `35-manifest-processor-hpa.yaml` | Opt-in CPU `HorizontalPodAutoscaler` for the manifest processor (`cdk.json` `manifest_processor.autoscaling`: floor = `replicas`, ceiling = `max_replicas`, target = `cpu_target_utilization_percentage`; slow scale-down so queue workers holding DynamoDB leases are not churned) — **skipped and pruned when autoscaling is disabled (the default)** |

### NodePools (40–49)

The family lists below are scheduling *policy*; whether a family can launch on
a given day is decided by the
[EKS Auto Mode supported instance list](https://docs.aws.amazon.com/eks/latest/userguide/automode-learn-instances.html#auto-supported-instances).
Newer families (for example `g7`/`g7e`) are listed ahead of Auto Mode support
on purpose, so existing deployments start using them the moment AWS adds
support — no GCO update required. Until then those families simply contribute
no candidate instance types (see
[Which instance types can actually launch](../../../docs/CUSTOMIZATION.md#which-instance-types-can-actually-launch)).

| File | Contents |
|------|----------|
| `40-nodepool-gpu-x86.yaml` | x86_64 GPU pool (g4dn, g5, g6, g6e, g6f, gr6, gr6f, g7, g7e) — on-demand + spot; deprecated V100 p3/p3dn families are observation-only and excluded from new scheduling |
| `41-nodepool-gpu-arm.yaml` | ARM64 GPU pool (g5g) — on-demand + spot |
| `42-nodepool-inference.yaml` | Inference GPU pool (g4dn, g5, g6, g6e, g6f, gr6, gr6f, g7, g7e) — on-demand + spot, WhenEmpty consolidation |
| `43-nodepool-efa.yaml` | EFA pool (p4d, p4de, p5/p5e/p5en, p6-b200/p6-b300, p7-rubin) — high-performance distributed training (keeps p4d); the arm64 UltraServer families (p6e-gb200, p7-verarubin) run on reservation NodePools instead |
| `44-nodepool-neuron.yaml` | Neuron pool (trn1, trn1n, trn2, trn3, inf1, inf2) — AWS Trainium/Inferentia |
| `45-nodepool-cpu-general.yaml` | General CPU pool (c/m/r families) — spot-preferred, no GPUs |
| `46-nodepool-mooncake-efa.yaml` | Mooncake EFA pool (p5/p5e/p5en, p6-b200/p6-b300, p7-rubin) — disaggregated/store/both inference over RoCE; excludes A100-40GB p4d |
| `47-nodepool-gpu-keep-warm.yaml` | Keep-warm GPU pool (`gpu-x86-pool`'s families) for `--keep-warm` Jobs: its own `gco.aws/keep-warm` taint and label, and an empty node kept for `{{GPU_KEEP_WARM_WINDOW}}` (cdk.json `gpu_keep_warm.window`) instead of 30 seconds, with every node past its window reclaimed at once ([GPU_KEEP_WARM.md](../../../docs/GPU_KEEP_WARM.md)) |
| `48-nodepool-local-zones.yaml` | Local Zone pools (cdk.json `local_zones`): `{{LOCAL_ZONE_NODE_POOLS}}` renders, per zone of the Region, an Auto Mode NodeClass on the zone's subnet and a CPU and an NVIDIA GPU NodePool on it, every node tainted and labelled `gco.aws/local-zone=<zone>` for `--local-zone` and `--allow-local-zones` work; skipped in a Region without a zone ([LOCAL_ZONES.md](../../../docs/LOCAL_ZONES.md)) |

Every pool states `spec.disruption.consolidationPolicy: WhenEmpty` explicitly,
and `tests/test_k8s_manifest_validation.py` fails if one leaves it out. On EKS
Auto Mode a NodePool created without the field gets the platform default, and
from Kubernetes 1.37 that default is `Balanced` (the built-in `system` and
`general-purpose` pools use it too, and cannot be changed): nodes are
consolidated whenever the hourly saving outweighs the disruption cost, which
would evict running Jobs and model servers for a cheaper bin-packing. GCO's
pools stay `WhenEmpty` on purpose — a GPU, Neuron, EFA or CPU node is only
reclaimed once nothing runs on it — so the policy must be visible in Git rather
than inherited from whatever the platform defaults to at recreate time.

### GPU Observability (50–59)

| File | Contents |
|------|----------|
| `50-dcgm-exporter.yaml` | DCGM exporter `DaemonSet` on every NVIDIA GPU node (`eks.amazonaws.com/instance-gpu-manufacturer: nvidia`, tolerating the `nvidia.com/gpu`, `vpc.amazonaws.com/efa` and `gco.aws/keep-warm` taints) + `ConfigMap` with the exporter's `config.yaml` and its device-only counter file (GPU metrics for Prometheus, under DCGM 4.7 field names) — **pruned when observability is disabled** |
| `51-hyperpod-health-monitoring-agent.yaml` | The [SageMaker HyperPod](../../../docs/HYPERPOD.md) health-monitoring agent: three `DaemonSet`s in `aws-hyperpod` bound to `gco.aws/capacity-provider=hyperpod` nodes and selected by GCO's `gco.aws/accelerator` node label (`nvidia`; `neuron`, with the NVIDIA hooks disabled; and every other node, CPU-only groups and nodes without the label included), which each instance group gets from its type's family in `gco/config/accelerator_catalog.json`, so no instance-type list is kept. They tolerate every taint and run the Region's `{{HYPERPOD_HMA_IMAGE}}` non-root with no capabilities and a read-only root; the host `/var/log`, `/dev/kmsg` and `/etc/localtime` mounts and the host network and PID namespaces are the agent's contract (it reads the kernel ring buffer, system logs and the host's network and processes to label faulty nodes for `NodeRecovery`) — **skipped and pruned when HyperPod is disabled** |

There is deliberately no NVIDIA device plugin manifest: EKS Auto Mode ships
the device plugin built into the node (it is not visible as a DaemonSet) and
advertises `nvidia.com/gpu` natively. A community device plugin cannot
initialize NVML on Auto Mode nodes (the runtime never injects the NVIDIA
driver libraries for it) and crash-loops, permanently failing convergence —
the applier's legacy sweep instead deletes the DaemonSet GCO used to ship
here from upgraded clusters.

### Post-Helm (applied after Helm installs CRDs)

| File | Contents |
|------|----------|
| `post-helm-api-workload-certificates.yaml` | GCO's internal PKI: the selfSigned `gco-internal-ca-bootstrap` `ClusterIssuer`, the `gco-internal-ca` CA `Certificate` in the `cert-manager` namespace (ECDSA P-384, 10 years, renewed a year early, key kept across renewals; a cluster whose CA an earlier release created keeps that CA's P-256 key, because the applier does not send a new key algorithm or size to a `Certificate` whose key never rotates) and the `gco-internal-ca` `ClusterIssuer` that signs every leaf; plus the always-on rotating ECDSA P-384 leaves (90 days, renewed 30 days early): health-monitor, manifest-processor, inference-proxy, inference-monitor, and the `gco-inference-tls` wildcard for model endpoints. Only TLS sidecars mount a leaf; clients project its `ca.crt` alone. What these issuers will sign is fenced by `08-internal-ca-issuance.yaml`, which a new leaf must be added to |
| `post-helm-argocd-access.yaml` | Self-managed [Argo CD](../../../docs/GITOPS.md) tenant RBAC and fence: Role/RoleBinding `gco-argocd-read` (read everything in `gco-jobs` and `gco-inference`, for the application controller and the API server) and `gco-argocd-deploy` (the tenant workload allow-list, controller only, no guardrail kinds), and the `AppProject` `gco-tenants` (sources `{{ARGOCD_SOURCE_REPOS}}`, the two tenant namespaces as the only destinations, nothing cluster-scoped, quotas, limits, NetworkPolicies and RBAC blacklisted) — **skipped and pruned when Argo CD is disabled** |
| `post-helm-argocd-gitops.yaml` | The GitOps hand-off: `Application` `gco-gitops-root` in project `gco-tenants`, syncing `{{ARGOCD_GITOPS_REPO_URL}}` @ revision / path into `gco-jobs` with the configured sync policy and no resources finalizer — **skipped and pruned unless `helm.argocd.gitops.repo_url` is set** |
| `post-helm-cost-monitoring-tls.yaml` | The cost pipeline's TLS: the `cost-monitor-tls` leaf (the cost monitor's sidecar, and its trust anchor for OpenCost), the `opencost-tls` leaf, and the `opencost-tls` `Service` (9443 → the `opencost-tls-proxy` sidecar the regional stack adds to the OpenCost chart pod) — **skipped and pruned when cost monitoring is disabled** |
| `post-helm-crossplane.yaml` | Self-managed [Crossplane](../../../docs/CROSSPLANE.md): the `crossplane-contrib-function-go-templating` `Function`, ClusterRole `gco-crossplane-read` (aggregated into Crossplane's role; read on the tenant kinds), Role/RoleBinding `gco-crossplane-compose` in `gco-jobs` and `gco-inference` (writes, no guardrail kinds) and Crossview's read-only bindings — **skipped and pruned when Crossplane is disabled** |
| `post-helm-gateway.yaml` | Gateway API entrypoint: `GatewayClass`; default `TargetGroupConfiguration` (`/healthz` HTTPS checks whose interval, timeout and thresholds come from cdk.json `gateway_health_check` through the `{{GATEWAY_*}}` tokens + 900-second drain) plus one service-level configuration tagging each AWS target group as health-monitor, manifest-processor, or inference-proxy; `LoadBalancerConfiguration` (internal HTTPS ALB, `gco.aws/gateway` ownership tag, TLS certificate, and the listener's security policy `ELBSecurityPolicy-TLS13-1-3-PQ-2025-09`: TLS 1.3 only, preferring hybrid post-quantum key exchange); `Gateway` `gco-system/gco-gateway`; and the shared `HTTPRoute` routing `/api/v1/health` + `/api/v1/metrics` + `/healthz` to health-monitor, `/inference` to inference-proxy, and everything else to manifest-processor via the `/` catch-all — the ALB re-encrypts traffic to each pod's TLS-only proxy sidecar. Every prefix must name a Service that actually serves it; `tests/test_gateway_route_coverage.py` fails otherwise |
| `post-helm-grafana-cost-dashboard.yaml` | The *GCO Cost (OpenCost)* Grafana dashboard `ConfigMap` (sidecar-imported) — **skipped and pruned when cost monitoring is disabled** |
| `post-helm-grafana-credential-rotation.yaml` | `CronJob` (+ `ServiceAccount`/`Role`/`RoleBinding`) that rotates the Grafana admin password over verified HTTPS to the `grafana-tls` Service, trusting only the `ca.crt` of `gco-monitoring-trust` — **skipped when observability disabled** |
| `post-helm-grafana-dashboards.yaml` | Curated GCO Grafana dashboard `ConfigMap`s (GPU/DCGM, schedulers, KEDA, services) — **skipped when observability disabled** |
| `post-helm-kubeflow-trainer-runtimes.yaml` | Kubeflow Trainer `ClusterTrainingRuntime` blueprints (`torch-distributed`), shipped here instead of the chart's kubectl-download hook Job so the bytes are pinned and reviewable; the `node` pods get no service-account token, NoNewPrivs and a `kubernetes.io/arch: amd64` selector (the image is amd64-only) — **skipped and pruned when the trainer chart is disabled** (`{{KUBEFLOW_TRAINER_ENABLED}}`) |
| `post-helm-kueue-default-queues.yaml` | Default Kueue topology for `gco-jobs`: `ResourceFlavor` `gco-default-flavor`, `ClusterQueue` `gco-cluster-queue` (quota from the namespace `ResourceQuota` values; Neuron devices share the GPU quota and EFA interfaces get five per unit of it) and `LocalQueue` `gco-default`, so a Job labelled `kueue.x-k8s.io/queue-name: gco-default` is admitted without hand-applied queue objects — **skipped and pruned when Kueue is disabled** |
| `post-helm-kueue-hyperpod-queue.yaml` | Kueue topology for the [SageMaker HyperPod](../../../docs/HYPERPOD.md) nodes: `ResourceFlavor` `gco-hyperpod-flavor` (`nodeLabels` `gco.aws/capacity-provider=hyperpod` plus the `gco.aws/hyperpod` toleration Kueue injects into every admitted workload), `ClusterQueue` `gco-hyperpod-queue` with the `cdk.json` `hyperpod.queue` nominal quotas (Neuron and EFA sized from `max_gpu` as in the default queue), and `LocalQueue` `gco-hyperpod` in `gco-jobs` — a Job reaches HyperPod capacity with `kueue.x-k8s.io/queue-name: gco-hyperpod` alone. Gated on both `{{KUEUE_ENABLED}}` and `{{HYPERPOD_ENABLED}}` — **skipped and pruned when either is disabled** |
| `post-helm-mlflow-network.yaml` | `NetworkPolicy` pair: the tracking server's own posture (ingress on 5000 and the TLS sidecar's 5443 from in-cluster pods and the VPC CIDRs, which covers the kubelet's probes) and the egress that lets pods labelled `gco.io/mlflow-client` in `gco-jobs` reach its HTTPS port (5443) through the namespace's default-deny posture — **skipped and pruned when MLflow is disabled** |
| `post-helm-mlflow-tls.yaml` | MLflow's TLS: the `mlflow-tls` leaf + `Service` (5443 → the `mlflow-tls-proxy` sidecar the regional stack adds to the MLflow pod), the `gco-internal-ca-source` leaf in the `trust-manager` namespace (nothing serves it; its `ca.crt` is the internal CA), and the trust-manager `Bundle` `gco-internal-ca` that publishes that certificate as the ConfigMap `gco-jobs/gco-internal-ca` for MLflow's clients — **skipped and pruned when MLflow is disabled** (the prune also removes the leaves' Secrets and the ConfigMap) |
| `post-helm-monitoring-kueue-rbac.yaml` | `ClusterRoleBinding` letting Prometheus scrape Kueue's authenticated metrics endpoint — **skipped when observability disabled** |
| `post-helm-monitoring-servicemonitors.yaml` | `ServiceMonitor`s (schedulers/operators, slurmctld's OpenMetrics endpoints on the controller Service, DCGM) and `PodMonitor`s for health-monitor, manifest-processor, inference-proxy, and inference-monitor, each scraped over HTTPS verified against the `gco-monitoring-trust` CA with the Service name as `serverName` — **skipped when observability disabled** |
| `post-helm-monitoring-tls.yaml` | The monitoring namespace's TLS: `gco-monitoring-trust` (a leaf nothing serves, whose `ca.crt` delivers the internal CA to Prometheus and the Grafana rotator) and the `grafana-tls` leaf + `Service` (3443 → the `grafana-tls-proxy` sidecar the regional stack adds to the Grafana pod) — **skipped and pruned when observability is disabled** |
| `post-helm-pcs-network.yaml` | `NetworkPolicy` `allow-manifest-processor-to-pcs-restapi` (gco-system): the GCO API's egress to the [AWS PCS](https://docs.aws.amazon.com/pcs/latest/userguide/what-is-service.html) controller's slurmrestd on tcp/6820, an `ipBlock` for the regional VPC CIDR (or `pcs.endpoint_cidr`) because the controller is a PCS-managed ENI, not a pod; the PCS security group admits that port only from the EKS cluster security group — **skipped and pruned when PCS is disabled** (`{{PCS_ENABLED}}`) |
| `post-helm-pcs-observability.yaml` | The managed [AWS PCS](../../../docs/PCS.md) cluster's metrics: `ScrapeConfig` `gco-pcs-slurm-controller` (monitoring) scrapes slurmctld's four OpenMetrics endpoints on the controller's static address (`{{PCS_CONTROLLER_ADDRESS}}`, resolved by the regional stack's controller lookup) under the `pcs-slurm-controller` job, the *GCO Slurm (AWS PCS)* Grafana dashboard `ConfigMap` (pending/running jobs and largest pending job per partition, node states, allocated CPUs/GPUs, scheduler cycle times, controller status) and the `PrometheusRule` `gco-pcs-alerts` (controller not scraped, DOWN nodes, stalled queue), every expression scoped to that job so the Slinky cluster's identically named series stay apart — **skipped and pruned when the managed cluster's metrics, PCS or observability are disabled** (`{{PCS_METRICS_ENABLED}}`) |
| `post-helm-slurm-accounting-backup.yaml` | `CronJob` `slinky-slurm-accounting-backup` (gco-jobs): on `helm.slurm.accounting.backup.schedule` an init container `mariadb-dump`s `slurm_acct_db` and the main container uploads the gzip to the regional shared bucket under `slurm/accounting-backups/<cluster>/`, as `gco-service-account` (Pod Identity); retention is the regional stack's lifecycle rule on that prefix — **skipped and pruned when Slurm, the in-cluster database or backups are disabled** |
| `post-helm-slurm-api-access.yaml` | Slurm credentials minted by the slurm-operator, so nothing but the chart ever reads the signing key: `Token` `slinky-slurm-token-gco-api` (gco-jobs) mints a 1-hour `auth/jwt` token for the `slurm` user into the Secret of the same name and refreshes it at 80% of its lifetime, with the `Role`/`RoleBinding` `gco-manifest-processor-slurm-token` granting `gco-system/gco-manifest-processor-sa` `get` on exactly that Secret (the GCO API's credential); `Token` `slinky-slurm-token-client` mints the same kind of token into `slinky-slurm-client-token` for in-cluster client pods labeled `gco.aws/slurm-client` (the Slurm example) — **skipped and pruned when Slurm is disabled** (the prune also removes both minted Secrets, which the chart's JWT key Secret owns rather than the Tokens) |
| `post-helm-slurm-network.yaml` | `NetworkPolicy` rules for the Slinky Slurm cluster: the Slurm pods' own pod-to-pod allowances by label, client pods to the REST API, the Slinky operator's namespace to the REST API (it reconciles NodeSets through slurmrestd), Prometheus to slurmctld's OpenMetrics port (6817), and the manifest-processor to slurmrestd (6820) on both the `gco-jobs` ingress and `gco-system` egress side for the GCO API's `/api/v1/slurm` routes — **skipped and pruned when Slurm is disabled** |
| `post-helm-slurm-observability.yaml` | The *GCO Slurm* Grafana dashboard `ConfigMap` (pending/running jobs and largest pending job per partition, node states, worker pods per NodeSet, allocated CPUs/GPUs, scheduler cycle times, control-plane status) and the `PrometheusRule` `gco-slurm-alerts` (controller not scraped, no slurmrestd replica, accounting not ready, DOWN nodes, stalled queue, state volume filling) — **skipped and pruned when Slurm or observability is disabled** |
| `post-helm-sqs-consumer.yaml` | KEDA `ScaledJob` for the [SQS](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/welcome.html) queue processor, with separate projected AWS STS and Kubernetes API service-account tokens — **skipped when queue_processor disabled** |

There is no Ingress manifest. Releases up to v4.1.0 published the API through
`10-ingressclass.yaml` and `11-ingress.yaml`: an internet-facing EKS Auto Mode
ALB built from the Ingress `gco-system/gco-ingress`, the IngressClass `alb` and
the IngressClassParams `alb`. `post-helm-gateway.yaml` replaced them in v5.0.0.
The applier's legacy sweep deletes those three objects from clusters updated in
place, the Ingress first, and EKS Auto Mode then deletes the old load balancer.

## Platform Workload Contract

The five `gco-system` Deployments (`30`–`34`) and the queue-processor
`ScaledJob` share one pod shape, pinned by
`tests/test_platform_workload_contract.py` so a new service or an edit to an
old one cannot quietly drop part of it:

| Property | Contract | Why |
|----------|----------|-----|
| Replicas | Fixed per service (`replicas`), except the inference proxy whose HPA owns the count after creation (`gco.aws/hpa-controls-replicas: "true"`, bounds from `cdk.json` `inference_proxy.min_replicas` / `max_replicas`); the manifest-processor count comes from `cdk.json` `manifest_processor.replicas` and its optional HPA (`35-`) is off by default | Control loops gain availability, not throughput, from replicas; only request-path services autoscale |
| Rollout | `RollingUpdate` with `maxUnavailable: 0`, `maxSurge: 1`; `minReadySeconds: 10`; `revisionHistoryLimit: 3`; `gco.aws/deployment-timestamp` on the pod template so every deploy rolls exactly once (cost-monitor: `Recreate`, one replica, single writer by design, `karpenter.sh/do-not-disrupt`) | Zero-unavailability rollouts without a second back-to-back revision; a pod that passes readiness and then crashes cannot retire a healthy old one |
| Disruption | `PodDisruptionBudget` with `maxUnavailable: 1` for every multi-replica Deployment | One eviction at a time whatever the replica count; `minAvailable: 2` on a 10-replica HPA target would have allowed eight |
| Placement | Soft `topologySpreadConstraints` (zone, hostname) plus preferred `podAntiAffinity` for every multi-replica Deployment | Spread across nodes and AZs without blocking scheduling on a small cluster |
| Architecture | `nodeSelector: kubernetes.io/arch: amd64` on every pod that runs a GCO service image: the five Deployments, the queue-processor `ScaledJob`, and the Grafana credential rotator `CronJob` (the Helm charts that carry a GCO TLS sidecar, OpenCost, Grafana and MLflow, set the same selector in their values) | The service images are single-platform `linux/amd64` CDK assets, and the untainted `cpu-general` pool also provisions Graviton nodes, where such a pod crash-loops with `exec format error` |
| Images | `imagePullPolicy: IfNotPresent` — CDK publishes each image under a content-hash tag | A cached layer is always the right layer, and a restart never depends on the registry |
| Probes | `startupProbe` (≥120 s budget), `livenessProbe`, `readinessProbe` on every container; API containers probe their loopback listener through a lean `python -I -S -c` bare-socket request (no site-packages scan, no `urllib`), with 10 s timeouts and a liveness restart only after a minute of continuous failure (4 × 15 s); the TLS sidecars through `tcpSocket`/HTTPS (the cost-monitor's, whose 8443 admits only manifest-processor, through the same loopback exec shape), the inference-monitor through an exec request to its loopback :9090 metrics endpoint | Every container has an honest liveness signal; readiness stays shallow (process up, background task alive) so a dependency blip never turns the whole tier unready behind the ALB. An exec probe is a process competing with the server for the container's CPU quota: a live run saw `urllib`-importing probes time out 190 times in 25 minutes on a contended node and restart a health-monitor that was answering every request, so the probe is cheap and the restart budget is wide |
| Resources | `requests` and `limits` (CPU + memory) on every container; every `/tmp` emptyDir carries a `sizeLimit` | No unbounded pod can starve a node |
| Security | `runAsNonRoot` uid/gid 1000, `RuntimeDefault` seccomp, `readOnlyRootFilesystem`, `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`, `automountServiceAccountToken: false` with an explicit projected token for RBAC-bound accounts, `enableServiceLinks: false` | Least privilege, and no Service env-var injection into unrelated pods |
| Identity | Dedicated ServiceAccount with IRSA annotation plus a Pod Identity association; `AWS_ROLE_ARN` / `AWS_WEB_IDENTITY_TOKEN_FILE` on the credentialed container only (`eks.amazonaws.com/skip-containers` excludes exactly the pod's TLS sidecars, `api-tls-proxy` or `metrics-tls-proxy`) | A sidecar never holds AWS credentials it does not use |
| Shutdown | `terminationGracePeriodSeconds` > preStop sleep + `GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS`; every FastAPI service passes that budget to uvicorn | In-flight requests and streams drain before the kubelet kills the pod |
| Network | Default-deny ingress in `gco-system`; each workload is admitted on exactly the TLS port its sidecar serves (`03-network-policies.yaml`, `34-cost-monitor.yaml`) and binds its plaintext listener to pod loopback. Rules on network-probed ports name no source; workloads whose rule names a source (cost-monitor: manifest-processor only) probe over loopback instead | A workload no rule admits is unreachable, and the kubelet probes from the node's host network, which no pod selector can name |

## Template Variables

All `{{VARIABLE}}` placeholders are replaced by the kubectl-applier Lambda at
deploy time using values from the CDK stack
(`gco/stacks/regional_stack.py`). Files with unreplaced `UPPER_SNAKE`
placeholders are automatically skipped — the mechanism that conditionally
enables FSx, Valkey, Aurora pgvector, cluster observability, and the queue
processor. Typed tokens must keep their shape in the YAML: quantity tokens are
quoted (`{{INFERENCE_PROXY_TLS_CPU_REQUEST}}`, `{{MP_CPU_LIMIT}}`,
`{{MP_MEMORY_LIMIT}}`; `{{SLURM_ACCOUNTING_DB_STORAGE_SIZE}}` sits bare in a
`volumeClaimTemplate`) and integer tokens are unquoted
(`{{INFERENCE_PROXY_TLS_CPU_TARGET_UTILIZATION}}`,
`{{INFERENCE_PROXY_MIN_REPLICAS}}`, `{{INFERENCE_PROXY_MAX_REPLICAS}}`,
`{{MP_REPLICAS}}`, `{{MP_HPA_MAX_REPLICAS}}`,
`{{MP_HPA_CPU_TARGET_UTILIZATION}}`), so `replicas`, `minReplicas`,
`maxReplicas` and `averageUtilization` land as Kubernetes integers. The regional
stack always supplies the required ones from `cdk.json` defaults or overrides;
the `MP_HPA_*` tokens are resolved only when
`manifest_processor.autoscaling.enabled` is true, which is what gates
`35-manifest-processor-hpa.yaml`. Both lists live in
`.github/scripts/validate_k8s_manifests.py` (`_INTEGER_PLACEHOLDER_TOKENS`,
`_QUANTITY_PLACEHOLDER_TOKENS`) so kubeconform renders them with the right
type.

`{{TRACING_ENABLED}}` and `{{TRACING_SAMPLE_RATIO}}` (from `cdk.json`
`tracing`) sit in the four traced Deployments (`30`, `31`, `33`, `34`) and are
**always** substituted — `"false"` when tracing is off, the ratio as a plain
decimal — because a placeholder left in one of those files would make the
applier skip a core service.

Two tokens are *structural* rather than scalar: `{{ARGOCD_SOURCE_REPOS}}`
(the `AppProject` `sourceRepos` list in `post-helm-argocd-access.yaml`) and
`{{ARGOCD_GITOPS_SYNC_POLICY}}` (the `Application` `syncPolicy` object in
`post-helm-argocd-gitops.yaml`). `gco.argocd_config.compute_argocd_replacements`,
which the regional stack calls, renders each as single-line JSON, which YAML
reads as a flow collection, so they sit unquoted in the manifests and
`_STRUCTURAL_STUBS` in `validate_k8s_manifests.py` renders them with the same
shape (the `{{VPC_ENDPOINT_CIDR_BLOCKS}}` sequence in `03-network-policies.yaml`
is the other structural token).

Lower- or mixed-case double-brace tokens (e.g. Grafana dashboard legends like
`{{gpu}}` or `{{Hostname}}`) are **not** placeholders — the handler's skip
check matches only `UPPER_SNAKE`, so those are applied verbatim.

## Adding New Manifests

- **Standard resource**: add a file with the appropriate `NN-` prefix for its
  group. Pick any free number in the group's decade — order is all that
  matters.
- **Requires a Helm CRD** (KEDA, Prometheus Operator, Kueue, KubeRay, …): use
  the `post-helm-` prefix.
- **Optional feature**: gate it with a template variable that is left
  unreplaced (and therefore skips the file) when the feature is disabled.
- **Generated credential**: a `Secret` annotated
  `gco.io/generate-keys: "key1,key2"` ships no data for those keys; the
  applier fills each with a fresh random value when it creates the Secret and
  never overwrites an existing one (a later apply only adds keys the Secret
  lacks). The value exists only inside the cluster — never in this repository,
  the Step Functions input or a log. `29-slurm-accounting-db.yaml` is
  the precedent.
