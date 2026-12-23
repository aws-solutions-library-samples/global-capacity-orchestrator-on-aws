# Architecture Documentation

## Table of Contents

- [Overview](#overview)
- [Components](#components)
  - [Global Layer](#1-global-layer)
  - [Regional Layer](#2-regional-layer)
  - [Global API Gateway Layer](#3-global-api-gateway-layer)
  - [Kubernetes Layer](#4-kubernetes-layer)
  - [Lambda Layer](#5-lambda-layer)
- [Data Flow](#data-flow)
  - [Manifest Submission](#manifest-submission-aws-partition-global-path)
  - [Authentication Flow](#authentication-flow)
  - [Node Provisioning](#node-provisioning-eks-auto-mode)
- [Security Architecture](#security-architecture)
  - [Network Security](#network-security)
  - [Transport encryption](#transport-encryption)
  - [In-cluster TLS](#in-cluster-tls)
  - [Tenant write fence](#tenant-write-fence)
  - [IAM Security](#iam-security)
  - [Data Security](#data-security)
- [Scalability](#scalability)
  - [Horizontal Scaling](#horizontal-scaling)
  - [Vertical Scaling](#vertical-scaling)
  - [Regional Scaling](#regional-scaling)
- [High Availability](#high-availability)
  - [Regional HA](#regional-ha)
  - [Application HA](#application-ha)
  - [Global HA](#global-ha)
- [Cost Optimization](#cost-optimization)
- [Disaster Recovery](#disaster-recovery)
- [Shared Storage (EFS)](#shared-storage-efs)
- [Scale Potential](#scale-potential-capacity-envelope)

## Overview

Global Capacity Orchestrator (GCO) is a multi-region Kubernetes platform built on AWS [EKS Auto Mode](https://docs.aws.amazon.com/eks/latest/userguide/automode.html), designed for AI/ML workload orchestration with GPU support; a Region can attach an [AWS PCS](PCS.md) Slurm cluster and a [SageMaker HyperPod](HYPERPOD.md) cluster whose instance groups join its EKS cluster as nodes.
The AWS Solutions Library publishes it as [official AWS Solutions Guidance](https://docs.aws.amazon.com/solutions/eks-automode-clusters-with-global-capacity-orchestrator-on-aws/), with an overview of its benefits and a summary of the reference architecture; this document is the detailed description of the system as it is built.

> **Looking for the *why*?**
> This document describes *what* the architecture is.
> The reasoning behind significant decisions — the trade-offs, the alternatives, and the context that forced each choice — is recorded in the [Architecture Decision Records](adr/README.md).

## Components

### 1. Global Layer

**AWS [Global Accelerator](https://docs.aws.amazon.com/global-accelerator/latest/dg/what-is-global-accelerator.html)** (commercial `aws` partition only)

- Private acceleration plane behind the IAM-authenticated global API
- Registers each region's internal platform ALB as an endpoint
- Exposes only a TCP/443 listener; it is a Layer 4 pass-through and never terminates TLS
- Automatic health-based regional routing and failover
- DDoS protection via AWS Shield
- Carries proxy-signed HTTPS requests over the AWS network to the ALB TLS listener

Other AWS partitions omit the accelerator, listener, endpoint groups, and
registration resources. Their global stack retains shared state and registries,
while workload traffic uses the IAM-authenticated regional API bridges.

### 2. Regional Layer

Each region contains:

**VPC Configuration**

- Spans every supported Availability Zone in the region (one public + one private subnet per AZ)
- Public subnets host NAT gateways; the platform ALB is not internet-facing
- Private subnets host EKS nodes, VPC Lambdas, and the internal platform ALB
- 2 NAT Gateways for high availability
- VPC endpoints for AWS services
- VPC Flow Logs enabled (CloudWatch Logs, 30-day retention)

**EKS Auto Mode Cluster**

- Kubernetes 1.37
- Managed control plane
- Private API endpoint by default; public API access is disabled by the stock configuration
- Control plane logging enabled (API, Audit, Authenticator, Controller Manager, Scheduler)
- Auto-scaling compute via built-in and custom NodePools:
  - `system`, `general-purpose`: EKS Auto Mode built-ins
  - `gpu-x86-pool`: NVIDIA x86 GPU workloads
  - `gpu-keep-warm-pool`: the `gpu-x86-pool` instances for Jobs submitted with
    `--keep-warm`, whose empty nodes stay for `gpu_keep_warm.window` so the next
    such Job reuses them ([GPU_KEEP_WARM.md](GPU_KEEP_WARM.md))
  - `gpu-arm-pool`: NVIDIA ARM64 GPU workloads
  - `gpu-inference-pool`: long-running inference workloads
  - `gpu-efa-pool`: EFA-enabled distributed GPU workloads
  - `mooncake-efa-pool`: EFA-enabled disaggregated inference
  - `neuron-pool`: AWS [Inferentia](https://aws.amazon.com/ai/machine-learning/inferentia/) and [Trainium](https://aws.amazon.com/ai/machine-learning/trainium/) workloads
  - `cpu-general-pool`: general CPU workloads with project-specific limits, on
    x86_64 and Graviton (arm64) instances; GCO's amd64-only platform pods pin
    `kubernetes.io/arch: amd64` so they never land on the Graviton nodes
  - `local-zone-<zone>-cpu` and `local-zone-<zone>-gpu`: opt-in capacity in
    each AWS Local Zone of cdk.json `local_zones`, on the zone's own subnet
    and tainted `gco.aws/local-zone`, so only work submitted with
    `--local-zone` or `--allow-local-zones` lands there
    ([LOCAL_ZONES.md](LOCAL_ZONES.md))
- Consolidation: the built-in `system` and `general-purpose` pools use Auto
  Mode's `Balanced` policy from Kubernetes 1.37 (fewer evictions than the
  earlier `WhenEmptyOrUnderutilized`, and not overridable). Every GCO pool sets
  `consolidationPolicy: WhenEmpty` explicitly, so a node running a Job or a
  model server is never consolidated away mid-run; a guard test keeps the
  field present in every shipped NodePool manifest

**Application Load Balancer**

- One internal application ALB per region, provisioned by the AWS Load Balancer Controller from the `gco-system/gco-gateway` Gateway API resources (`GatewayClass`, `LoadBalancerConfiguration`, `TargetGroupConfiguration`, `Gateway`, `HTTPRoute`)
- HTTPS/443 listener with a short-lived regional ACM leaf (ECDSA P-384) issued by the deployment-local private root, under the `ELBSecurityPolicy-TLS13-1-3-PQ-2025-09` security policy: TLS 1.3 only, preferring hybrid post-quantum key exchange ([Transport encryption](#transport-encryption))
- Leaf identity is `backend.<project>.gco.internal`; backend clients send and verify it through explicit SNI while connecting to dynamic accelerator or ALB DNS names
- Registered with Global Accelerator when the deployment partition is `aws`, and recorded in the global-region SSM registry in every partition
- Routes `/api/v1/*` and `/inference/*` through authenticated platform services via the shared `HTTPRoute`
- Ownership is verified by account, region, load-balancer type/scheme, EKS cluster tags, and the exact `gco.aws/gateway` ownership tag before a regional proxy forwards traffic
- Terminates private-root TLS, then re-encrypts target traffic to TLS-only proxy sidecars on pod port 8443 with HTTPS `/healthz` target-group checks.
  Each sidecar (`gco.services.tls_proxy`, the same image as its application, running on uvloop) hot-reloads its projected leaf in place — the listener is bound once and every handshake is routed to the currently active keypair, so rotation never refuses a connection or drops a stream — and forwards only over pod loopback.
  The leaves come from the cluster's [internal CA](#in-cluster-tls), but ALB does not validate target certificates.
  HMAC proves trusted-proxy key possession and request integrity on protected paths, while API Gateway IAM authenticates the original caller.

**Regional API Gateway Bridge** (separate stack)

- Created in every workload region because the centralized aggregator cannot join arbitrary regional VPCs
- Regional REST API uses AWS-managed TLS and IAM authentication ([SigV4](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv.html))
- Its resource policy names only the exact aggregator role, for the routes it fans out to
- Region-pinned calls by other principals of the deployment account use the bridge directly; each caller needs an identity-based policy that allows `execute-api:Invoke` on it, because no statement admits the account as a whole
- In other partitions this bridge is also the supported workload ingress, because Global Accelerator is absent
- The buffered Python VPC Lambda resolves and verifies the internal ALB from `/<project>/alb-hostname-<region>` for `/api/v1/*`
- A separate Node.js 26 VPC Lambda applies the same HMAC, private-root TLS, and ALB-ownership controls while streaming `/inference/*` responses
- Neither path requires a VPC Link or Network Load Balancer

**Amazon EFS (Elastic File System)**

- Shared storage accessible by all pods in the cluster
- Encrypted at rest (AWS KMS) and in transit (TLS)
- Dynamic provisioning via EFS CSI Driver with `basePath: "/dynamic"`
- Each PVC automatically gets its own access point (UID/GID: 1000, permissions: 755)
- EFS CSI Driver add-on with [IRSA](https://docs.aws.amazon.com/eks/latest/userguide/iam-roles-for-service-accounts.html) for secure access
- PersistentVolumeClaim `gco-shared-storage` available in `default`, `gco-jobs`, and `gco-system` namespaces

**Amazon [FSx for Lustre](https://docs.aws.amazon.com/fsx/latest/LustreGuide/what-is.html)** (Optional)

- High-performance parallel file system for ML training workloads
- Encrypted at rest by default (AWS-managed keys)
- Enable via: `gco stacks fsx enable`
- Static provisioning with pre-created PersistentVolumes bound to each namespace
- PersistentVolumeClaim `gco-fsx-storage` available in `default`, `gco-jobs`, and `gco-system` namespaces when enabled
- Supports S3 data repository integration for seamless data import/export

### 3. Global API Gateway Layer

The routes both API Gateways expose, the Lambda behind each one and the hops to
the Service that answers are generated from the CDK stacks into
[`docs/openapi/api-gateway-global.json`](openapi/api-gateway-global.json) and
[`docs/openapi/api-gateway-regional.json`](openapi/api-gateway-regional.json),
rendered as spec sheets and as the interaction diagram in
[`diagrams/api_specs/`](../diagrams/api_specs/README.md#how-the-surfaces-fit-together).

**Global API Gateway** (gco-api-gateway stack)

- Single authenticated aggregation entry point in every partition
- IAM authentication (SigV4) required for all requests
- In the commercial `aws` partition, an edge-optimized API adds buffered `/api/v1/*` and streaming `/inference/*` proxy paths through Global Accelerator
- In other partitions, a regional API exposes only `/api/v1/global/*` aggregation routes; callers use each workload region's IAM API for control-plane and inference traffic

**Lambda Proxy**

- Retrieves the backend HMAC signing key from [Secrets Manager](https://docs.aws.amazon.com/secretsmanager/latest/userguide/intro.html) through a bounded cache
- Reads only the public private-root trust bundle from project-scoped SSM
- Allowlists supported end-to-end headers
- Signs the version, timestamp, nonce, method, exact path/query, and body digest
- Never transmits the reusable signing key
- Uses strict private-root TLS through Global Accelerator with explicit SNI/hostname assertion when the deployment partition is `aws`
- Is not created outside `aws`; regional VPC proxies provide the equivalent HMAC and private-root TLS hop
- Retries only safe read-only methods, plus one proven-safe case for mutating methods: the ALB's own 503 page, which the load balancer serves before selecting a target

**Cross-Region Aggregator**

- Discovers deterministic `<project>-regional-api-<region>` CloudFormation stacks and their `RegionalApiEndpoint` outputs
- Validates each endpoint as that region's AWS `execute-api` HTTPS `/prod` URL
- Signs every regional request with SigV4 and uses the AWS-managed API Gateway TLS chain
- Fails closed when any required bridge cannot be discovered; bounded stale discovery is allowed only within the configured process cache window
- Never reads the HMAC secret, ALB-hostname registry, public private-root trust bundle, or root secret; each regional VPC proxy owns the HMAC/private-root ALB hop

### 4. Kubernetes Layer

**Namespaces:**

- `gco-system`: Platform services (health monitor, manifest processor, inference monitor, inference proxy, and cost monitor)
- `gco-jobs`: User batch and training workloads submitted through the control API
- `gco-inference`: Managed model-serving workloads reconciled by the inference monitor

**Health Monitor Service**

- 2 replicas for high availability
- Pod anti-affinity spreads replicas across nodes/AZs
- PodDisruptionBudget ensures at least 1 replica during disruptions
- Monitors cluster and workload health
- Exposes `/healthz` and `/readyz` endpoints
- Reports metrics to CloudWatch

**Manifest Processor Service**

- 3 replicas for high throughput
- Pod anti-affinity spreads replicas across nodes/AZs
- PodDisruptionBudget ensures at least 2 replicas during disruptions
- Validates and processes manifest submissions
- Queues manifests for application
- Tracks manifest lifecycle

**Inference Proxy Service**

- 3 replicas and a PodDisruptionBudget with at least 2 available
- Own image, ServiceAccount, IAM role, NetworkPolicies, and ClusterIP Service
- Validates the HMAC envelope and serving-path allowlist
- Reads only the exact endpoint record from DynamoDB and streams model responses from the endpoint's Service over HTTPS on 8443, verified against the internal CA
- Has no Kubernetes RoleBinding and shares no worker lifecycle with the manifest processor

**Cost Monitor Service** (when cost monitoring is enabled — the default)

- Single-replica `Recreate` Deployment: the scheduled reporter is a singleton writer with deterministic per-window report keys, so restarts and rollouts converge instead of double-counting
- Queries the in-cluster [OpenCost](https://opencost.io/) allocation API and writes interval-aligned [Parquet](https://parquet.apache.org/docs/) reports to the central cost report bucket in the monitoring region
- Serves report listing and ad-hoc generation through the manifest API's authenticated `/api/v1/cost/*` proxy
- Binds pod loopback behind an `api-tls-proxy` sidecar on 8443 and reaches OpenCost through the `opencost-tls` Service on 9443, both hops verified against the internal CA
- IRSA role scoped to the deterministic cost report bucket ARN plus `kms:ViaService`-conditioned key use; no Kubernetes RBAC binding
- Default-deny ingress with an explicit allow from the manifest processor only, on 8443

**Service Accounts & RBAC**

- `gco-health-monitor-sa`: Lists and reads nodes, lists and watches pods (pod termination records), lists node metrics, lists and watches Jobs (lifecycle webhooks), reads and patches Jobs in `gco-jobs` (keep-warm idle and pod termination records), plus the named `gco-gateway` Gateway and its four election Leases (ALB sync, webhook delivery, keep-warm idle recording, pod termination recording)
- `gco-manifest-processor-sa`: Job-namespace Kubernetes writes and control-plane table access
- `gco-inference-monitor-sa`: Inference-namespace reconciliation permissions, `get` and `update` on its one pre-created election Lease (`inference-monitor-leader`, no `create`), and its own IAM role: read, update and delete on the inference endpoints table (no create; the CLI creates endpoints), and nothing else
- `gco-inference-proxy-sa`: Exact AWS secret/endpoint-read access and no Kubernetes RBAC binding
- `gco-cost-monitor-sa`: Cost report bucket write access only; no Kubernetes RBAC binding
- `gco-service-account`: General job and inference workload identity in `gco-jobs` and `gco-inference`.
  Its role has no access to the jobs or inference endpoints tables, so a submitted pod cannot rewrite queue or endpoint state

### 5. Lambda Layer

**kubectl Applier Lambda**

- Python 3.14 runtime
- Runs in VPC private subnets
- Security group allows access to EKS cluster
- IAM role with EKS cluster admin access
- Applies Kubernetes manifests during stack deployment

**Helm Installer (Step Functions)**

- State machine with one task per Helm chart in `charts.yaml` order
- Each chart task invokes a Docker-based Lambda (kubectl + helm + awscli)
- Per-chart retry (4 attempts, 30-second initial interval, exponential
  backoff, 5-min max delay)
- 16-minute timeout per chart task; 2-hour execution timeout overall
- The custom-resource provider is fire-and-forget: its `on_event` handler
  starts the execution and returns, so CloudFormation never waits on Helm.
  Stack deletion is the exception — a delete-only provider waits on a
  reverse-order teardown state machine so releases that own webhooks and
  load balancers are gone before the cluster is
- Eliminates the old single-Lambda 15-minute ceiling — slow charts
  (cold image pulls) retry independently without failing the deploy
- Charts installed in dependency order (`lambda/helm-installer/charts.yaml`
  is the source of truth; the toggles live under `helm.<chart>.enabled` in
  `cdk.json`):
  - AWS Load Balancer Controller (creates the shared ALB from the Gateway API resources)
  - [KEDA](https://keda.sh/) (mandatory)
  - AWS [EFA](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/efa.html) and Neuron device plugins
  - [Volcano](https://volcano.sh/) and KubeRay
  - [cert-manager](https://cert-manager.io/docs/)
  - [trust-manager](https://cert-manager.io/docs/trust/trust-manager/) when MLflow deploys (it publishes the internal CA to MLflow's clients)
  - Slurm/Slinky and [YuniKorn](https://yunikorn.apache.org/) only when their opt-in flags are enabled
  - outside Kubernetes, an [AWS PCS](PCS.md) Slurm cluster the regional stack creates (or connects to) when `pcs.enabled` is on: the API pod reaches its controller's slurmrestd over the regional VPC, and the managed cluster's compute nodes mount the regional EFS and FSx file systems
  - a [SageMaker HyperPod](HYPERPOD.md) cluster the regional stack creates when `hyperpod.enabled` is on, orchestrated by the EKS cluster itself:
    its instance groups join as nodes (labelled `gco.aws/capacity-provider=hyperpod`, tainted so only work that asks for them lands there, fronted by the `gco-hyperpod` Kueue queue), with HyperPod's health-monitoring agent on every node and the NVIDIA device plugin pinned to them
  - kube-prometheus-stack when cluster observability is enabled
  - OpenCost when cost monitoring is enabled (after kube-prometheus-stack,
    whose [Prometheus](https://prometheus.io/docs/introduction/overview/) Operator CRDs its ServiceMonitor needs)
  - MLflow when cluster observability is enabled and `cluster_observability.mlflow.enabled` is left on
  - Kubeflow Trainer
  - [Kueue](https://kueue.sigs.k8s.io/) last, after its dependencies

**Function Flow:**

1. CloudFormation triggers Lambda via Custom Resource
2. Lambda generates EKS authentication token
3. Connects to EKS private endpoint
4. Applies manifests from embedded directory
5. Reports success/failure to CloudFormation

## Data Flow

### Manifest Submission (`aws` partition global path)

```text
User → API Gateway (IAM Auth, AWS-managed TLS) → Lambda Proxy
  → Global Accelerator (TCP/443 pass-through) → Internal Regional ALB (private-root TLS)
  → Gateway API HTTPRoute → Manifest Processor pod (HTTPS target group, TLS sidecar on 8443)
  → Kubernetes API → Workload Scheduled → Node Provisioned
```

### Inference Invocation (`aws` partition global path)

```text
User → API Gateway (IAM Auth, AWS-managed TLS) → Streaming Inference Lambda
  → Global Accelerator (TCP/443 pass-through) → Internal Regional ALB (private-root TLS)
  → Gateway API HTTPRoute → Dedicated Inference Proxy pod (HTTPS target group, TLS sidecar on 8443)
  → Endpoint ClusterIP Service on 8443 (HTTPS, internal CA) → model pod TLS sidecar
  → model server (pod loopback) → streamed response
```

Outside the commercial `aws` partition, control-plane and inference requests use
the selected regional API Gateway directly; its VPC Lambda performs the same
HMAC-signed, private-root-TLS hop to the internal ALB.

### Authentication Flow

```text
User Request (SigV4 signed) → API Gateway (AWS-managed TLS + IAM Auth)
  → Lambda Proxy retrieves the HMAC signing key and public root bundle
  → Lambda signs the exact backend request with a short-lived envelope
  → Private-root TLS traverses Global Accelerator unchanged to the ALB (`aws` partition)
  → or the regional API's VPC Lambda connects directly to the ALB (other partitions)
  → Backend middleware validates freshness, integrity, body digest, and nonce replay
  → Manifest Processor handles `/api/v1/*`; Inference Proxy handles `/inference/*`
```

For `/api/v1/global/*`, the API invokes the aggregator instead. The aggregator
uses AWS-managed TLS and SigV4 to each regional API Gateway; that bridge's VPC
Lambda then performs the HMAC-signed, private-root-TLS hop to its internal ALB.

### Node Provisioning (EKS Auto Mode)

```text
Pod Pending → Karpenter detects unschedulable pod
  → Evaluates nodepool requirements
  → Provisions EC2 instance matching requirements
  → Joins instance to cluster
  → Pod scheduled on new node
```

## Security Architecture

### Compliance Frameworks

GCO synthesizes five [cdk-nag](https://github.com/cdklabs/cdk-nag) policy-validation rule packs:

- **AWS Solutions**: Best practices for AWS architectures
- **HIPAA Security**: Healthcare compliance requirements
- **NIST 800-53 Rev 5**: Federal security controls
- **PCI DSS 3.2.1**: Payment card industry standards
- **Serverless**: Best practices for serverless architectures

The rule packs run during `cdk synth` and deployment.
They are automated control checks, not certifications.
Acknowledgments are documented in `gco/stacks/nag_suppressions.py` with a scoped reason for each accepted finding.

### Network Security

**Layers of Defense:**

1. API Gateway IAM authorization (each caller's identity-based `execute-api:Invoke` permission; no resource-policy statement admits the account as a whole), WAF, and throttling
2. Request-bound HMAC authentication between trusted proxies and backend services
3. Internal ALB and private-subnet isolation
4. Security groups, Kubernetes NetworkPolicies, and RBAC

**EKS Cluster Security:**

- Private endpoint enabled
- Public endpoint disabled by default
- Cluster security group admits the Kubernetes API (443) only from itself (nodes, the `--via-ssm auto` bastion), from the security groups of the kubectl-applier, Helm installer and GA registration Lambdas, and with HyperPod on from its node security group; no rule admits the VPC CIDR
- Pod security controls and admission-time workload validation enforced

Every client inside the regional VPC that calls the private Kubernetes API, and the rule that lets it reach 443 on the control plane's network interfaces (they carry the EKS cluster security group):

| Client | Its security group | Rule that admits it |
|--------|--------------------|---------------------|
| EKS Auto Mode nodes: the built-in pools and every GCO NodePool (all use the `default` NodeClass), and the NodeClasses `gco nodepools create-odcr` / `create-capacity-block` generate | The cluster security group | The cluster security group's own all-traffic rule from itself, which EKS creates |
| The `--via-ssm auto` ephemeral bastion (`cli/ephemeral_bastion.py`) | The cluster security group, read from `eks:DescribeCluster` | The same self rule |
| kubectl-applier Lambda | `KubectlLambdaSG` | 443 from that group |
| Helm installer Lambda | `HelmInstallerLambdaSG` | 443 from that group |
| GA registration Lambda | The security group CDK creates for the function | 443 from that group |
| HyperPod nodes (`hyperpod.enabled`) | `<project>-hyperpod-sg-<region>` | All traffic from that group (`gco/stacks/hyperpod_cluster.py`) |
| An instance you name with `--via-ssm <instance-id>`, a Client VPN endpoint, a VPC-attached CI runner | Yours | None until you add one: attach the cluster security group (`ClusterSecurityGroupId` stack output) or add your group as a 443 ingress source on it |

The other compute GCO runs in or beside the VPC does not call the Kubernetes API: the GA deregistration and drift-detection Lambdas run outside the VPC and call AWS APIs only; the regional API proxy and inference streaming proxy Lambdas call the internal ALB, whose security groups the AWS Load Balancer Controller manages;
the ALB reaches the API pods on 8443 through the controller's backend security group rules; AWS PCS nodes run Slurm (the API pods reach `slurmrestd` instead); SageMaker Studio and EMR Serverless run in the analytics stack's own VPC.
No stack creates CodeBuild projects.

**In-cluster network isolation** (`lambda/kubectl-applier-simple/manifests/03-network-policies.yaml`, enforced on EKS Auto Mode by the network policy controller that `06-network-policy-controller.yaml` switches on — `cdk.json` `eks_cluster.network_policy_enforcement`, default `true` — and by Calico in the kind CI job):

| Namespace | Ingress | Egress |
|-----------|---------|--------|
| `gco-system` | Default deny. Each platform Deployment is admitted on exactly the TLS port its sidecar serves, while every plaintext application listener binds pod loopback: 8443 (TLS proxy sidecars, targeted by the ALB) for health-monitor, manifest-processor, inference-proxy; 9443 (the metrics TLS sidecar) for inference-monitor; 8443 from the manifest processor only for cost-monitor | DNS, HTTPS (AWS APIs, Kubernetes API), the node's EKS Pod Identity Agent, the inference proxy's path to `gco-inference` model pods (8443), the cost monitor's path to OpenCost's TLS front door (9443) |
| `gco-jobs` | Default deny from other namespaces; every pod in the namespace may reach every other pod on any port (distributed training, Ray, Volcano, Slurm, Kubeflow choose their own ports). Two operators are admitted from their own namespaces on one port each, because they drive their workloads through an in-pod API rather than the Kubernetes API: KubeRay to Ray head pods on the dashboard port (8265, RayJob status and RayService health) and, with Slurm enabled, Slinky to slurmrestd (6820, NodeSet reconciliation) | DNS, HTTPS to any destination (S3, DynamoDB, ECR, CloudWatch, Bedrock, model hubs, package indexes — GCO's own tables and shared bucket live in the global region, so a VPC-only rule could never carry the platform's traffic), the node's EKS Pod Identity Agent (`169.254.170.23:80`, where a `gco-service-account` pod obtains its AWS credentials), the in-VPC ranges from `vpc_endpoint_cidrs` on any port (Valkey, Aurora, EFS/FSx, VPC endpoints), plus the opt-in MLflow and Slurm client rules |
| `gco-inference` | Default deny. Model pods (`gco.io/type: inference`) accept traffic only from the authenticated inference proxy, on their TLS sidecar's 8443, and from each other (Mooncake KV-transfer, PD proxy); the shared Mooncake master accepts model pods on its RPC and metadata ports. Any other pod in the namespace, such as a tenant Deployment whose pods do not carry `gco.io/type: inference`, accepts nothing until a NetworkPolicy admits its clients | Every pod in the namespace: DNS, HTTPS (model pulls, AWS APIs) and the node's EKS Pod Identity Agent; model pods also reach each other and the Mooncake master ports. Frameworks whose pods talk to each other on their own ports, such as Ray (RayService included), therefore belong in `gco-jobs` |

Rules on probed ports name the port but no source: the ALB is not a pod and the kubelet probes from the node's host network, which no selector can express.
DNS rules likewise allow port 53 to any destination because Auto Mode answers cluster DNS from a per-node service rather than CoreDNS pods.
NetworkPolicies are additive, so an operator who needs a path GCO does not ship adds a policy rather than switching enforcement off.

One VPC CNI property shapes how egress rules and Services are written.
The agent evaluates a pod's egress before kube-proxy translates a ClusterIP to a pod address, so an egress rule whose peers are pods admits the pods' addresses but not the ClusterIP in front of them; the network policy controller adds a Service's ClusterIP only when that Service's `spec.selector` matches the rule's `podSelector` (headless Services resolve to pod addresses and need nothing).
Every ClusterIP Service GCO's inference monitor creates therefore carries `gco.io/type: inference` in its selector — the label the `allow-inference-proxy-to-inference` and `allow-inference-internal` peers select on — and a new egress rule that must reach a Service through its ClusterIP has to name a `podSelector` the Service's own selector satisfies (or admit the address range).
Endpoints created before this label existed keep their old selector; re-deploying the endpoint refreshes it.
The first live run with enforcement on found this the hard way: a healthy model pod answered the kubelet while the inference proxy's requests to its Service timed out.

A second property concerns timing.
The VPC CNI attaches a new pod's policies in parallel with the pod's start and admits all of its traffic until they are in place (the agent's standard mode), so a pod's very first connections can go through paths its policies deny a moment later; the window is normally a few seconds.
Auto Mode's NodeClass `networkPolicy: DefaultDeny` is the strict alternative, in which a new pod is denied everything until its policies attach, and it requires a policy for every pod the node runs — GCO does not set it.
The live release validation's `network-posture` probes read their verdicts from the steady state rather than the first dial for this reason, and record the window when they see it.

**VPC endpoints** (`cdk.json` `vpc_endpoints`): each regional VPC gets free S3 and DynamoDB gateway endpoints by default, so the platform's largest data path (models, datasets, checkpoints, MLflow artifacts, cost reports) stays inside the VPC and off the NAT gateways' per-GB metering.
Interface (PrivateLink) endpoints for STS, ECR, CloudWatch, SQS, SSM, Secrets Manager, KMS, EKS, EFS, Bedrock, and X-Ray (span export) are opt-in because they bill per AZ-hour.
Cross-region calls to the global region's tables, buckets, and parameters still leave through the NAT gateways.

### Transport encryption

The certificates GCO issues carry ECDSA P-384 keys, and every TLS hop GCO
controls prefers hybrid post-quantum key exchange on TLS 1.3.
X25519MLKEM768 combines X25519 with ML-KEM-768 (FIPS 203), so traffic recorded
today stays private from an attacker who later has a quantum computer.

| Hop | Client | Server and certificate | Protocol | Key exchange |
|-----|--------|------------------------|----------|--------------|
| Caller → global API or regional API bridge | The GCO CLI, the MCP server, SDKs, the cross-region aggregator | API Gateway, AWS-managed certificate | TLS 1.3, or TLS 1.2 with ECDHE ([`api_gateway.tls_security_policy`](CUSTOMIZATION.md#api-gateway-tls-security-policy)) | X25519MLKEM768 when the caller offers it |
| Proxy Lambdas → internal ALB, through Global Accelerator in `aws` | The API proxies (`backend_tls.py`) and the streaming proxy | The HTTPS listener (`ELBSecurityPolicy-TLS13-1-3-PQ-2025-09`), the Region's P-384 leaf from the deployment's private root | TLS 1.3 only | X25519MLKEM768 |
| ALB → TLS sidecars | The ALB, which under a post-quantum listener policy uses `ELBSecurityPolicy-TLS13-1-0-PQ-2025-09` for its targets | `tls_proxy.py`, a P-384 leaf from the cluster's internal CA (the ALB does not validate it) | TLS 1.3 | X25519MLKEM768 |
| GCO services → TLS sidecars | The `internal_tls.py` clients (inference proxy, manifest processor, cost monitor) and the Mooncake PD proxy | `tls_proxy.py`, a P-384 leaf from the internal CA | TLS 1.3 only | X25519MLKEM768 |
| Prometheus, the Grafana credential rotator and MLflow clients → TLS sidecars | Clients with their own TLS settings | `tls_proxy.py`, a P-384 leaf from the internal CA | TLS 1.2 or 1.3 | X25519MLKEM768 when the client offers it |

The Python code on these hops names no key exchange groups, because Python
gains that API only in 3.15; it relies on OpenSSL 3.5 and later, which offer
X25519MLKEM768 first. The service images and the model pods' sidecar image run
Debian's OpenSSL 3.5. The Lambda Python runtime applies Amazon Linux's crypto
policy, whose group list is classical only, so the three Python Lambdas on the
request path ship an `openssl.cnf` that puts the hybrid group first
([`lambda/tls-shared/README.md`](../lambda/tls-shared/README.md#key-exchange)).
The Node.js streaming proxy names the same list in code.

CI checks the pieces it can run: `integration:lambda:imports` reads the
ClientHello of each request-path Lambda in the Lambda base image,
`integration:docker:inference-proxy` reads the service runtime's, and the kind
job connects to a live sidecar with a client limited to X25519MLKEM768. No test
observes the ALB's own handshakes; its listener and target policies are as the
[ELB documentation](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/describe-ssl-policies.html)
describes them, and the live release validation checks the listener's policy.

What stays classical:

- **Signatures.** The certificates are ECDSA. ACM imports only RSA and ECDSA
  keys, and cert-manager issues ML-DSA keys only behind its alpha
  `MLDSAPrivateKeys` feature gate, which GCO leaves off, so neither carries
  ML-DSA. A signature protects only the handshake it is made in, so
  recorded traffic gives a future quantum computer nothing to forge; the risk
  that recording creates is in the key exchange.
- **TLS 1.2 connections** use ECDHE, because TLS 1.2 has no hybrid groups. Only
  the API Gateway endpoints and the sidecars still accept TLS 1.2, for clients
  GCO does not build.
- **Global Accelerator** passes the TLS connection through at Layer 4 and does
  not terminate it.
- **AWS API calls** use whatever the service endpoint and the caller's OpenSSL
  agree on. GCO sets nothing for them beyond the request-path Lambdas'
  `openssl.cnf`, which applies to every TLS client in those functions.
- **Keys an earlier release created.** A cluster keeps its P-256 internal CA
  key ([In-cluster TLS](#in-cluster-tls)), and a deployment keeps its P-256
  backend root and in-use leaves until they are replaced
  ([Key Algorithms](../lambda/tls-certificate-manager/README.md#key-algorithms)).

### In-cluster TLS

Every in-cluster hop GCO owns is HTTPS, and every client of one of those hops
verifies the server's certificate against one private CA, the GCO internal CA,
that cert-manager runs inside each regional cluster. The manifests are
`post-helm-api-workload-certificates.yaml` (the chain and the always-on
leaves), `post-helm-cost-monitoring-tls.yaml`, `post-helm-monitoring-tls.yaml`
and `post-helm-mlflow-tls.yaml` (leaves gated like the features they serve).

**The CA chain.** A selfSigned ClusterIssuer, `gco-internal-ca-bootstrap`,
signs exactly one certificate: the `gco-internal-ca` CA (ECDSA P-384, 10 years,
renewed one year before expiry). Its Secret lives in the `cert-manager`
namespace, cert-manager's cluster resource namespace and the only place a
ClusterIssuer reads a CA Secret from. The CA keeps its private key across
renewals (`rotationPolicy: Never`), so a renewed CA certificate still verifies
every leaf the previous one signed, and every 90-day leaf is re-issued inside
the one-year overlap. The ClusterIssuer `gco-internal-ca` then signs every leaf.
A cluster that an earlier release created keeps its P-256 CA key: cert-manager
cannot re-key a certificate whose key never rotates, so the applier leaves a
live CA's key algorithm and size as they are, and only the leaves move to P-384.

**Leaves.** Each is ECDSA P-384 with a fresh key per issuance, valid 90 days and
renewed 30 days before expiry, for server authentication only, and names the
four DNS forms of its Service (`name`, `name.ns`, `name.ns.svc`,
`name.ns.svc.cluster.local`):

| Leaf Secret | Namespace | Served by | Its `ca.crt` is read by |
|-------------|-----------|-----------|--------------------------|
| `health-monitor-tls` | `gco-system` | health-monitor `api-tls-proxy` (8443) | — |
| `manifest-processor-tls` | `gco-system` | manifest-processor `api-tls-proxy` (8443) | the manifest processor (cost-monitor client) |
| `inference-proxy-tls` | `gco-system` | inference-proxy `api-tls-proxy` (8443) | the inference proxy (model-endpoint client) |
| `inference-monitor-tls` | `gco-system` | inference-monitor `metrics-tls-proxy` (9443) | — |
| `cost-monitor-tls` (cost monitoring) | `gco-system` | cost-monitor `api-tls-proxy` (8443) | the cost monitor (OpenCost client) |
| `gco-inference-tls` (wildcard `*.gco-inference.svc`, `*.gco-inference.svc.cluster.local`) | `gco-inference` | every managed model pod's `endpoint-tls-proxy` (8443) | the Mooncake PD proxy (prefill/decode client) |
| `opencost-tls` (cost monitoring) | `monitoring` | the OpenCost pod's `opencost-tls-proxy` (9443) | — |
| `grafana-tls` (cluster observability) | `monitoring` | the Grafana pod's `grafana-tls-proxy` (3443) | — |
| `gco-monitoring-trust` (cluster observability) | `monitoring` | nothing | Prometheus (GCO PodMonitors) and the Grafana credential rotator |
| `mlflow-tls` (MLflow) | `monitoring` | the MLflow pod's `mlflow-tls-proxy` (5443) | — |
| `gco-internal-ca-source` (MLflow) | `trust-manager` | nothing | trust-manager (the `gco-internal-ca` Bundle) |

**Clients trust only the internal CA.** cert-manager writes the issuing CA's
certificate into every leaf Secret as `ca.crt`, so a client projects just that
key, from a Secret in its own namespace, as a separate read-only volume at
`/var/run/gco/ca/ca.crt` (`GCO_INTERNAL_CA_FILE`); a client container never
mounts a private key, and `gco-monitoring-trust` exists only to deliver the CA
into the `monitoring` namespace. MLflow's clients are job pods in `gco-jobs`, a
namespace every job can read, so they get the CA without a Secret at all:
trust-manager publishes it there as the ConfigMap `gco-internal-ca` (the CA
bundle in `gco-jobs`, below). `gco/services/internal_tls.py` builds a context
that trusts that file and nothing else (no public anchors), requires TLS 1.3,
and verifies that the certificate names the exact Service host dialled.
A missing or unusable bundle fails the call closed (503 on the cost routes, 502
on inference) instead of falling back to another trust store. Contexts are cached
per file identity, so a rotated `ca.crt` is picked up by the next new context,
and the inference proxy and the cost monitor's OpenCost client build a client
per call, so they trust a rotated CA from the next call without a restart. The
PD proxy trusts `PD_PROXY_CA_FILE` the same way, with its own per-call clients
and file-identity cache, the Grafana rotator hands the bundle path to
`requests`, as MLflow's client does (`MLFLOW_TRACKING_SERVER_CERT_PATH`), and
Prometheus uses each PodMonitor's `tlsConfig.ca` with a `serverName`, because
it dials pod IPs.

**Servers terminate TLS in a sidecar.** `gco/services/tls_proxy.py` mounts its
leaf at `/var/run/gco/tls`, binds its listener once, activates a rotated keypair
in place for new handshakes, and forwards the decrypted bytes to the
application on pod loopback; the application itself binds `127.0.0.1`, so the
only listener on the pod network is TLS. The sidecar never holds AWS
credentials: pods with an AWS identity exclude it from credential injection
(`eks.amazonaws.com/skip-containers`), and the chart pods have none. It runs in
three shapes:

- **`gco-system` pods** run it from their own service image, with the Secret at
  mode 0440 and the pod's fsGroup. Every GCO service image is built for amd64
  only, and the untainted `cpu-general` pool also provisions Graviton nodes, so
  every pod that runs one (the five platform Deployments, the queue-processor
  ScaledJob, and the Grafana credential rotator) carries a
  `kubernetes.io/arch: amd64` node selector.
- **The OpenCost, Grafana and MLflow chart pods** get it through Helm values the
  regional stack builds, running from the cost-monitor image (OpenCost) and the
  manifest-processor image (Grafana and MLflow). Those images are amd64-only, so
  the three pods carry an amd64 node selector. The same values pin Grafana,
  Prometheus and MLflow to instances with more than 4 GiB of memory (a
  required node affinity on the Auto Mode label
  `eks.amazonaws.com/instance-memory`): the built-in general-purpose pool
  bin-packs by requests and otherwise lands them on 2 vCPU / 4 GiB nodes,
  which cannot carry one of these pods next to the ~1 GiB Bottlerocket host
  footprint; live EKS 1.37 validation saw such nodes thrash on memory reclaim
  until every probe on them timed out. The chart pods start before the
  post-Helm Certificates exist, so the
  Secret volume is `optional` (mode 0444, because GCO does not own the chart
  pods' users), the sidecar waits up to 30 minutes for the keypair
  (`TLS_PROXY_KEYPAIR_WAIT_SECONDS=1800`), and it has no readiness probe, so the
  chart pod turns Ready on its own container.
- **Managed model pods** get an `endpoint-tls-proxy` from the inference monitor
  (see [INFERENCE.md](INFERENCE.md#model-endpoint-tls)). It runs the same stdlib-only
  `tls_proxy.py`, shipped in a ConfigMap, on a pinned multi-arch official Python
  image, because model pods also land on arm64 (Graviton GPU) nodes.

**Verified hops.** The ALB → API pod hop is encrypted as well, but the ALB does
not validate target certificates; HMAC authenticates the proxy on that hop. The
hops below verify the server's certificate:

| Client → server | Address the client dials | Server TLS | Client's CA source |
|-----------------|--------------------------|------------|--------------------|
| manifest-processor → cost-monitor (`/api/v1/cost/*`) | `https://cost-monitor.gco-system.svc.cluster.local:8443` | `api-tls-proxy`, `cost-monitor-tls` | `manifest-processor-tls` |
| cost-monitor → OpenCost | `https://opencost-tls.monitoring.svc.cluster.local:9443` | `opencost-tls-proxy`, `opencost-tls` | `cost-monitor-tls` |
| Prometheus → health-monitor, manifest-processor, inference-proxy `/metrics` | pod IP, port `https` (8443), `serverName: <app>.gco-system.svc` | `api-tls-proxy`, the app's leaf | `gco-monitoring-trust` |
| Prometheus → inference-monitor `/metrics` | pod IP, port `https-metrics` (9443), `serverName: inference-monitor.gco-system.svc` | `metrics-tls-proxy`, `inference-monitor-tls` | `gco-monitoring-trust` |
| Grafana credential rotator → Grafana admin API | `https://grafana-tls.monitoring.svc.cluster.local:3443` | `grafana-tls-proxy`, `grafana-tls` | `gco-monitoring-trust` |
| inference-proxy → model endpoints (`<endpoint>`, `<endpoint>-canary`, `<endpoint>-proxy`) | `https://<service>.gco-inference.svc.cluster.local:8443/<path>` | `endpoint-tls-proxy`, `gco-inference-tls` | `inference-proxy-tls` |
| Mooncake PD proxy → prefill and decode | `https://<endpoint>-prefill.gco-inference.svc.cluster.local:8443`, `https://<endpoint>-decode.gco-inference.svc.cluster.local:8443` | `endpoint-tls-proxy`, `gco-inference-tls` | `gco-inference-tls` (`PD_PROXY_CA_FILE`) |
| MLflow clients (`gco-jobs` pods labelled `gco.io/mlflow-client`) → MLflow tracking server | `https://mlflow-tls.monitoring.svc.cluster.local:5443` | `mlflow-tls-proxy`, `mlflow-tls` | the `gco-internal-ca` ConfigMap trust-manager publishes in `gco-jobs` |

The NetworkPolicies on these paths name only the TLS ports. The plaintext
ports behind them are either bound to pod loopback (inference-monitor 9090,
cost-monitor 8080, the PD proxy's 8000) or not admitted from these clients
(OpenCost's 9003 for the cost monitor, the model servers' own ports for the
inference proxy). MLflow's own port is the exception, listed below.

**The CA bundle in `gco-jobs`.** A leaf in `gco-jobs` would deliver the CA the
way `gco-monitoring-trust` does in `monitoring`, but its Secret would put a
private key where every job can read it. So while MLflow deploys, the regional
stack also installs trust-manager, the cert-manager project's trust bundle
controller, and `post-helm-mlflow-tls.yaml` gives it one `Bundle`,
`gco-internal-ca`. trust-manager writes that Bundle's source into the ConfigMap
`gco-jobs/gco-internal-ca` (key `ca.crt`) and keeps it current as the CA renews;
clients mount it at `/var/run/gco/ca`.

trust-manager may read every Secret in its trust namespace, so that is a
namespace of its own, `trust-manager`, where it also runs. The Bundle's only
source is the `ca.crt` of `gco-internal-ca-source`, a leaf that exists only to
carry the CA certificate there, not the CA Secret in `cert-manager`: trust-manager
never has read access to the CA's private key. It may write ConfigMaps only in
`gco-jobs` and its own namespace (the chart's `targetNamespaces`), its public CA
package and Secret targets are off, and the tenant write fence lets nobody else
write `gco-jobs/gco-internal-ca`.

**What stays plaintext, and why:**

- **Sidecar → application**, over pod loopback inside the pod's network
  namespace.
- **Prometheus scrapes of third-party components**: KEDA, Volcano, KubeRay,
  YuniKorn, and the DCGM exporter on their plain HTTP metrics ports, OpenCost's
  metrics through its chart Service, and kube-prometheus-stack's own targets
  with the chart's settings. Kueue is scraped over HTTPS with its own
  certificate, unverified. These are upstream components serving their own
  listeners; metrics carry no credentials.
- **OpenCost → Prometheus** queries inside the `monitoring` namespace.
- **UIs reached through `kubectl port-forward`**: Grafana (3000), Prometheus,
  Alertmanager, the OpenCost UI and API, and the Argo CD UI (`server.insecure`).
  The forward rides the authenticated TLS connection to the private EKS API
  server, and the node opens the last connection inside the pod, so the
  plaintext never crosses the pod network.
- **MLflow's own port** (5000), where the chart's probes, the ServiceMonitor
  scrape and `gco monitoring open --service mlflow` reach the server. GCO's
  clients use the HTTPS front door, and the client NetworkPolicy
  (`allow-mlflow-clients`) admits only 5443. A pod that dials 5000 directly can
  still reach it: the kubelet probes the port from the node, and with the VPC
  CNI pods take their IPs from the same subnets as the nodes, so the server's
  policy cannot admit the probes and refuse the pods.
- **Slurm REST** (slurmrestd, 6820) and the **Ray dashboard** (8265), which
  their upstream operators and clients drive over plain HTTP inside
  `gco-jobs`, fenced by NetworkPolicy. The [AWS PCS](PCS.md) controller's
  slurmrestd is the same protocol on an ENI in the regional VPC: the API pod's
  egress to it is fenced to `pcs.endpoint_cidr` (the VPC by default) on 6820,
  the PCS security group admits only the EKS cluster security group, and the
  API authenticates with a JWT it mints from the cluster's signing key.
- **Mooncake** inside `gco-inference`: the master's metadata server (8080) and
  RPC port, the KV-cache transfer between role pods, and the model servers' own
  ports that those side channels and the kubelet's probes use.
- **The node-local EKS Pod Identity Agent** (`http://169.254.170.23`), which AWS
  serves over link-local HTTP on each node.

**Who can obtain a trusted certificate.** cert-manager approves and signs any
`Certificate` or `CertificateRequest` that references a ClusterIssuer, from any
namespace, and GCO's clients trust whatever the internal CA signs. Job
submissions cannot create either kind (the submission kind allowlist has no
cert-manager kinds), and no GCO service account can. But the tenant roles of
the optional Argo CD, Crossplane, and kro integrations can create and patch
`Certificate` objects in `gco-jobs` and `gco-inference`, and cert-manager's
ingress-shim creates one for any Ingress annotated with a cluster issuer. The
ValidatingAdmissionPolicy `gco-internal-ca-issuance`
(`08-internal-ca-issuance.yaml`) therefore fences the two GCO ClusterIssuers.
It fences only those: a tenant's own `Issuer` is untouched.

- `gco-internal-ca` signs only the leaves in the table above, matched by
  namespace and name, each with exactly its own DNS names: no other name, no
  `commonName`, subject, IP, URI, email or other name, and never a CA. The names
  are pinned because `gco-inference-tls` lives in a namespace tenants can write.
- `gco-internal-ca-bootstrap` signs only the CA, `cert-manager/gco-internal-ca`.
- A `CertificateRequest` for either can be created, or completed through its
  status (where cert-manager writes the signed certificate), only by
  cert-manager's controller (`system:serviceaccount:cert-manager:cert-manager`),
  and only for one of those Certificates. The Certificate rules exempt no
  requester, which is what fences the ingress-shim.

The base pass applies the policy before Helm installs cert-manager. That order
matters: a new policy is enforced a moment after it is stored, and cert-manager
can turn the CA Ready faster than that. Applying the two together would let a
request filed earlier be signed in the gap. The policy needs Kubernetes 1.30 or
later; `cdk.json` `kubernetes_version` defaults to 1.37.

What the fence does not cover:

- A pod created in `gco-inference` can mount the `gco-inference-tls` Secret, as
  any pod can mount a Secret in its own namespace, and so present the wildcard
  for any model Service name. A tenant who can create such pods can already
  join a model Service through its labels.
- Admission cannot revoke a certificate the CA has already signed. The fence
  re-checks an object that predates it only when the object changes. Its
  request rule still stops the CA from completing an older request for any
  Certificate off the allowlist.
- cert-manager can also sign Kubernetes `CertificateSigningRequest` objects,
  but only through an experimental controller that GCO does not enable.

**Lifecycle.** Certificates are post-Helm objects, because cert-manager's CRDs
come from its chart. On a fresh cluster, `gco-system` pods that mount a leaf wait
in `ContainerCreating` until cert-manager issues it; model pods wait the same way
for `gco-inference-tls`, and an MLflow client pod for the `gco-internal-ca`
ConfigMap, which trust-manager writes once the Bundle's source is issued. The
applier treats the Bundle as ready when trust-manager reports it `Synced` for
its current spec. Disabling MLflow uninstalls trust-manager and prunes the
Bundle, the ConfigMap and both leaves with their Secrets. The applier's legacy sweep deletes the
`gco-api-selfsigned` Issuer that used to sign the three API leaves as their own
roots. [Live release validation](LIVE_RELEASE_VALIDATION.md) requires the
ClusterIssuer and every leaf the configuration deploys to be `Ready` and issued
by `gco-internal-ca`, and probes that only the TLS ports answer; the kind CI jobs
exercise the chain and the verified hops as well
([CI.md](../.github/CI.md#in-cluster-tls-in-the-kind-jobs)).

### Tenant write fence

The tenant roles of the optional Argo CD, Crossplane and kro integrations may
write ConfigMaps, Secrets, Services, Deployments and StatefulSets in `gco-jobs`
and `gco-inference` ([GITOPS.md](GITOPS.md), [CROSSPLANE.md](CROSSPLANE.md),
[EKS_CAPABILITIES.md](EKS_CAPABILITIES.md)). RBAC cannot tell a tenant's object
in those namespaces from one GCO put there, so the ValidatingAdmissionPolicy
`gco-tenant-write-fence` (`09-tenant-write-fence.yaml`, base pass, fail closed)
keeps GCO's objects to their owners. It exempts no other requester, the kubectl
applier and cluster administrators included:

- In `gco-inference`, only the inference monitor
  (`system:serviceaccount:gco-system:gco-inference-monitor-sa`) may create an
  object labelled `gco.io/type: inference` or the shared `mooncake-master`
  StatefulSet or Service, add or remove that label, or change what such an
  object runs, serves or carries: a ConfigMap's or Secret's data, `binaryData`
  and `immutable`, and any other kind's `spec`. The ConfigMaps an endpoint's
  pods mount by name are the monitor's to create even without the label:
  `<name>-tls-proxy`, the program the model pods' TLS sidecar runs with the
  wildcard key, `<name>-pd-proxy` and `<name>-mooncake`. Deleting one and
  recreating it unlabelled therefore cannot change what the pods run. Only the
  monitor sets, changes or removes its provenance annotations
  (`gco.io/lifecycle-id`, `gco.io/region-generation`, `gco.io/leader-epoch`), so
  it cannot be made to adopt an object it never created, and the
  `gco.io/endpoint` label on the objects it manages, so none of them can be
  relabelled for another endpoint, which the monitor would then neither repair
  nor delete with its own endpoint. The same holds for their `project` label:
  with `gco.io/type: inference` it is the provenance label the monitor checks
  before it deletes a stale object of an earlier lifecycle of the endpoint, so
  stripping it would leave the old object running and keep the new lifecycle
  from taking over its name.
- Only cert-manager's controller may create or update
  `gco-inference/gco-inference-tls`. Nobody can plant that Secret, with a
  `ca.crt` every PD proxy would trust, before cert-manager first issues it.
- Only trust-manager (`system:serviceaccount:trust-manager:trust-manager`) may
  create or update `gco-jobs/gco-internal-ca`, the CA bundle MLflow's clients
  trust.

DELETE and subresources are never matched. Namespace deletion and garbage
collection work as before, controllers still write status, and a tenant can
still scale or delete a managed object (the monitor recreates what is deleted).
Other annotations and labels stay writable.

What the fence does not cover:

- The tenant roles can read every Secret in `gco-inference`, `gco-inference-tls`
  included, and run pods of their own there. A pod carrying a model Service's
  selector labels receives a share of that Service's traffic. Grant those roles
  only to identities you trust with the model endpoints' traffic.
- HorizontalPodAutoscalers and ScaledObjects (KEDA copies a ScaledObject's
  labels onto its HPA), and the scale subresource: a tenant can change how far a
  managed endpoint scales, not what it runs.
- Jobs, the monitor's one Job included: `<name>-rmcache` removes a deleted
  endpoint's model cache from the `efs-claim` volume. A tenant that deletes,
  suspends or takes the name of that Job only leaves the cache in place, and
  pods of its own can already mount the volume.
- An object created before the fence existed is checked only when it changes.

### IAM Security

**Principle of Least Privilege:**

- Lambda Role: EKS describe + cluster admin access entry
- Service Account: Kubernetes RBAC-controlled
- API Gateway: IAM authentication required
- Users: Explicit access entries required

**Access Entry Model:**

- No aws-auth ConfigMap
- IAM principals explicitly granted access
- Policy-based permissions (AmazonEKSClusterAdminPolicy)
- Audit trail via CloudTrail

### Data Security

- **At Rest**: EBS volumes and EFS encrypted with AWS KMS
- **Client and AWS API Transit**: AWS-managed TLS protects API Gateway and AWS service API connections; aggregator-to-regional-API calls also require SigV4. [Transport encryption](#transport-encryption) lists each hop's protocol and key exchange
- **Private Backend Transit**: In `aws`, global proxy → Global Accelerator → ALB uses deployment-local private-root TLS; in every partition, regional VPC proxy → ALB uses the same trust and explicit `backend.<project>.gco.internal` SNI/hostname verification.
  Global Accelerator is Layer 4 and does not terminate TLS.
- **Workload Target Transit**: The ALB terminates its private-root client connection and re-encrypts every target hop to cert-manager-backed HTTPS listeners on health-monitor, manifest-processor, and inference-proxy.
  ALB target TLS encrypts traffic but does not validate target certificates and is not mTLS.
- **In-cluster Transit**: Every in-cluster hop GCO owns (to the cost monitor, OpenCost, model endpoints, prefill/decode, Grafana's admin API, the MLflow tracking server, and the GCO metrics scrapes) is HTTPS verified against the cluster's internal CA; see [In-cluster TLS](#in-cluster-tls) for the hops and for what stays plaintext.
- **Private-Key Boundary**: Only the certificate-manager role can read the customer-managed-KMS-encrypted root secret; backend clients read public SSM trust only
- **Request Authentication**: HMAC adds integrity, freshness, and replay defense, not encryption
- **EFS Transit**: TLS-enabled mounts
- **Secrets**: Kubernetes secrets encrypted in etcd
- **Logs**: CloudWatch Logs encrypted

## Scalability

### Horizontal Scaling

**Application Layer:**

- Health Monitor: fixed 2 replicas (webhook delivery and ALB sync are
  leader-elected through Kubernetes Leases, so the second pod is a hot standby);
  Inference Monitor: 2 (leader + standby); Cost Monitor: 1 — no HPAs, these are
  control loops, not request-serving tiers
- Manifest Processor: `cdk.json` `manifest_processor.replicas` (default 3),
  with an opt-in CPU HorizontalPodAutoscaler (`manifest_processor.autoscaling`,
  off by default because the API tier is I/O-bound and every replica also runs
  the central queue worker)
- Inference Proxy: `inference_proxy.min_replicas`–`max_replicas` (default 3–10)
  via the `inference-proxy-hpa` HorizontalPodAutoscaler on application CPU and
  memory plus TLS-sidecar CPU
- User workload scale is bounded by configured NodePool limits, Kubernetes quotas, AWS service quotas, and available EC2 capacity

**Compute Layer:**

- EKS Auto Mode automatically provisions nodes
- nodepool limits configurable per instance type
- Supports 1000s of pods per cluster

### Vertical Scaling

**Cluster Limits:**

- Control plane: Fully managed by AWS
- Nodes: Up to 100,000 per cluster (EKS limit)
- Pods: 110 per node (default)

### Regional Scaling

- Add configured regional stacks independently after the global control-plane stacks exist
- In `aws`, Global Accelerator registration plus the global-region SSM registry connect each regional backend to the shared API path
- In other partitions, the SSM registry and regional IAM APIs connect clients and the aggregator without Global Accelerator
- A regional compute failure does not require another regional cluster to remain healthy

## High Availability

### Regional HA

- **Multi-AZ networking**: The VPC spans every supported AZ; EKS and the internal ALB use multi-AZ infrastructure
- **NAT Gateways**: 2 for redundancy
- **ALB**: Multi-AZ by default
- **EKS Control Plane**: Multi-AZ managed by AWS

### Application HA

- **Multiple Replicas**: Every request-path or reconciliation service runs 2+ replicas; the cost monitor is the one single-replica service (a periodic reporter whose restart loses nothing)
- **Pod Anti-Affinity**: Spreads pods across nodes (preferred scheduling)
- **Topology Spread Constraints**: Distributes every multi-replica platform service (health monitor, manifest processor, inference monitor, inference proxy) across availability zones and nodes
- **Pod Disruption Budgets**: `maxUnavailable: 1` on every multi-replica platform Deployment, so one voluntary disruption at a time whatever the replica count (a `minAvailable` budget on an autoscaled Deployment would widen as the HPA scales up); the single-replica cost monitor carries `karpenter.sh/do-not-disrupt` instead
- **Health Checks**: Startup, liveness, and readiness probes on every container
- **Graceful Shutdown**: preStop hooks plus a uvicorn drain budget (`GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS`) inside `terminationGracePeriodSeconds` let in-flight requests and streams complete
- **Server Runtime**: The four FastAPI services run uvicorn on uvloop with the httptools parser (both shipped in their images and picked by uvicorn's `auto` selection); each service logs the resolved `loop=`/`http=` implementations at startup and the image CI jobs assert the same resolution
- **Rolling Updates**: Zero-downtime deployments with maxUnavailable=0, one surge pod, and three retained revisions
- **Auto-Healing**: Kubernetes restarts failed pods

### Global HA

- **Multi-Region**: Deploy to 2+ regions
- **Commercial `aws` partition**: Global Accelerator provides health-based routing and failover
- **Other partitions**: The aggregate API can query every required regional bridge, but direct regional callers select a region explicitly; no accelerator-based automatic failover is claimed

## Cost Optimization

### Compute Costs

- **EKS Auto Mode**: Pay only for provisioned nodes
- **[Karpenter](https://karpenter.sh/)**: Efficient bin-packing
- **Spot Instances**: Supported for fault-tolerant workloads
- **ARM Instances**: 20% cost savings for compatible workloads

### Network Costs

- **VPC Endpoints**: Reduce NAT Gateway costs
- **Private Subnets**: Minimize data transfer
- **Regional Deployment**: Keep traffic within region

### Storage Costs

- **EBS**: gp3 volumes (cost-effective)
- **EFS**: Pay-per-use elastic storage (no pre-provisioning)
- **ECR**: Project repositories, and their replicas in the regional Regions, keep their 20 newest tagged images and expire untagged ones after 7 days ([Image lifecycle policy](CUSTOMIZATION.md#image-lifecycle-policy))
- **S3**: Lifecycle rules expire the access logs and cost reports, and delete the noncurrent version each expiry leaves in these versioned buckets one day later; every bucket aborts multipart uploads that have not completed after 7 days. The buckets that hold your data keep objects and versions until someone deletes them ([MAINTENANCE.md → Logs and rotation](MAINTENANCE.md#logs-and-rotation))
- **Logs**: A retention on every GCO log group: one week or one month for the
  stacks' own, `cloudwatch_logs.retention_days` (default 30 days) for those AWS
  services create ([CloudWatch Logs Retention](CUSTOMIZATION.md#cloudwatch-logs-retention));
  the shared `aws/spans` and `/aws/application-signals/data` groups keep the
  account's setting

### Observability Costs

- **Cluster observability is on by default** — each regional cluster runs
  `kube-prometheus-stack`, whose standing cost is the gp3 EBS volumes backing
  Prometheus (default `50Gi`), [Grafana](https://grafana.com/docs/grafana/latest/) (`10Gi`), and Alertmanager (`5Gi`).
- **Retention-bounded**: Prometheus deletes its oldest data once it is older
  than `cluster_observability.prometheus.retention` (default `15d`) or passes
  80% of the TSDB volume, whichever comes first; persistence sizes are
  configurable per component.
- **No load balancer**: Grafana is private (`ClusterIP`, no ALB), so there are no
  load-balancer hours — access is via `gco monitoring open` port-forward.
- **Opt out** with `gco monitoring disable` to remove the stack and its volumes.
  See [`docs/MONITORING.md`](MONITORING.md#cost) for the full breakdown.
- **Tracing is on by default** at a 5% sample: span ingestion into the
  `aws/spans` log group is billed at CloudWatch Logs pricing and scales with
  request volume times `tracing.sample_ratio`. Enabling Transaction Search
  moves every X-Ray trace in the account and Region to that pricing. See
  [`docs/MONITORING.md`](MONITORING.md#tracing-cost) for the details.

### Cost Monitoring & Cost-Aware Scheduling

- **Per-cluster allocation**: OpenCost (one pod per region) allocates node and
  volume list prices to namespaces from Prometheus usage data, rendered in the
  *GCO Cost (OpenCost)* Grafana dashboard.
- **Durable analytics**: the per-region cost-monitor service writes
  interval-aligned Parquet reports to a central, lifecycle-managed S3 bucket;
  a Glue table with partition projection plus an [Athena](https://docs.aws.amazon.com/athena/latest/ug/what-is.html) workgroup make them
  queryable across regions (`gco costs k8s …`) with no dashboard server or
  crawler.
- **Spot price gating**: central-queue jobs may carry a max spot price for an
  instance type; the regional worker defers dispatch until the market clears
  the cap — without blocking other queued work.
- On by default alongside cluster observability; see
  [`docs/COST_MONITORING.md`](COST_MONITORING.md).

## Disaster Recovery

### Backup Strategy

- **EKS**: Control plane backed up by AWS
- **Manifests**: Stored in Lambda package (version controlled)
- **Application State**: User responsibility

### Recovery Procedures

**Regional Failure:**

1. In `aws`, Global Accelerator routes new backend requests to another healthy registered region; elsewhere callers select another healthy regional API endpoint
2. Operators investigate and restore the failed regional stack
3. Actual recovery time depends on health-check convergence or client failover, workload state, and replacement capacity; no fixed sub-minute RTO is guaranteed

**Cluster Failure:**

1. Redeploy the regional stack: `gco stacks deploy gco-REGION -y`
2. Manifests automatically reapplied
3. RTO: under 1 hour

**Complete Failure:**

1. Deploy to new region
2. Update Global Accelerator
3. RTO: under 1 hour

## Shared Storage (EFS)

### Overview

Amazon EFS provides shared, persistent storage for all pods in the cluster. This enables:

- Job outputs that persist after pod termination
- Data sharing between pods and jobs
- Checkpoint storage for ML training workloads

### Architecture

```text
┌─────────────────────────────────────────────────────────┐
│                    EFS File System                      │
│                  (Encrypted at rest)                    │
│  ┌─────────────────────────────────────────────────┐    │
│  │  Access Point: /gco-jobs                        │    │
│  │  - UID/GID: 1000                                │    │
│  │  - Permissions: 755                             │    │
│  └─────────────────────────────────────────────────┘    │
└────────────────────┬────────────────────────────────────┘
                     │ TLS (encryption in transit)
                     │
┌────────────────────▼────────────────────────────────────┐
│              EFS CSI Driver (IRSA)                      │
│  - Runs in kube-system namespace                        │
│  - Uses IAM role for secure access                      │
└────────────────────┬────────────────────────────────────┘
                     │
┌────────────────────▼────────────────────────────────────┐
│           PersistentVolumeClaim                         │
│  - Name: gco-shared-storage                             │
│  - Available in: default, gco-jobs, gco-system          │
│  - Access Mode: ReadWriteMany                           │
└────────────────────┬────────────────────────────────────┘
                     │
┌────────────────────▼────────────────────────────────────┐
│                    Pods                                 │
│  - Mount at /outputs or custom path                     │
│  - Read/write access for all pods                       │
└─────────────────────────────────────────────────────────┘
```

### Usage

Jobs can mount the shared storage to persist outputs:

```yaml
spec:
  containers:
  - name: worker
    volumeMounts:
    - name: shared-storage
      mountPath: /outputs
  volumes:
  - name: shared-storage
    persistentVolumeClaim:
      claimName: gco-shared-storage
```

See `examples/efs-output-job.yaml` for a complete example.

### Security

- **Encryption at Rest**: AWS KMS managed key
- **Encryption in Transit**: TLS via EFS CSI driver
- **Access Control**: File system policy restricts to VPC
- **IRSA**: EFS CSI driver uses IAM role (no static credentials)

## Scale Potential: Capacity Envelope

GCO scales by adding regional EKS stacks, but there is no defensible fixed
"regions × EKS maximum" job count. A deployable capacity estimate must use the
regions actually configured and the lowest applicable limit at each layer.

### Request Path

The stock global API stage is configured for 1,000 requests/second with a
2,000-request burst (both configurable in `cdk.json`). That is one shared API
Gateway stage limit; it is **not multiplied by the number of backend regions**.
The WAF per-source-IP rate rule, Lambda concurrency, accelerator health (in
`aws`), regional API capacity, ALB target capacity, manifest-processor replicas,
and Kubernetes API throughput can impose lower limits.

### Compute Path

For each configured region, usable workload capacity is bounded by all of:

- Custom NodePool CPU, memory, architecture, accelerator, and instance-family limits
- EC2 On-Demand/Spot quotas and real-time capacity for the requested instance types
- EKS and Kubernetes service quotas
- Namespace/resource quotas and GCO manifest-validation policy
- Storage, network, and scheduler throughput
- Budget and organizational controls

The safe planning formula is therefore:

```text
regional usable capacity = min(NodePool limits, service quotas, available EC2 capacity,
                               workload-policy limits, operational budget)
global usable capacity   = sum(regional usable capacity for configured healthy regions)
```

Use `gco capacity`, AWS Service Quotas, and the deployed NodePool manifests to
measure those inputs. Request quota increases and validate load incrementally;
do not treat an AWS theoretical cluster maximum or the current count of AWS
regions as deployable capacity.
