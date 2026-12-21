# How it works

GCO is one CDK application that deploys a **global control plane** plus **one
regional stack per target region**, all in a single AWS partition. You list
the regions, one or many, and workloads run only in them. This page is the
high-level story; the authoritative deep dive is
[docs/ARCHITECTURE.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/ARCHITECTURE.md),
with the conceptual model in
[docs/CONCEPTS.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/CONCEPTS.md).

## The multi-region platform

![GCO multi-region reference architecture — global control plane and workload entry](assets/images/gco-architecture-multi-region.svg)

*Part 1 — the multi-region reference architecture: global control plane and workload entry.*

Platform engineers configure everything in `cdk.json` and drive deployment
from the `gco` CLI. The global side provides partition-wide state (SSM
parameters, DynamoDB tables, an S3 model bucket) and — in commercial `aws`
only — a Global Accelerator that gives workload traffic a single anycast
entry point with health-based cross-region routing and automatic failover.
API Gateway enforces IAM (SigV4) authentication on every exposed method, and
Lambda proxies wrap workload requests in a short-lived HMAC envelope before
they travel to a region. Other partitions (`aws-cn`, `aws-us-gov`,
`aws-eusc`) skip the accelerator and route through IAM-authenticated
regional APIs instead.

## Inside a region

![GCO regional reference architecture — EKS Auto Mode data plane and regional services](assets/images/gco-architecture-regional.svg)

*Part 2 — the regional EKS Auto Mode data plane and platform services.*

Each regional stack is a VPC with an **EKS Auto Mode cluster** (private API
endpoint by default), an internal ALB provisioned from shared Gateway API
resources, Amazon EFS for persistent job outputs, and optional FSx for
Lustre. Capacity comes from NodePools provisioned on demand: the built-in
`system` and `general-purpose` pools plus project-managed GPU x86, GPU
keep-warm (an empty node waits a short window for the next back-to-back GPU
Job), GPU ARM, inference, EFA, Mooncake EFA, Neuron, and CPU pools, and,
opt-in, a CPU and a GPU pool in each AWS Local Zone the deployment names,
which only work submitted with `--local-zone` or `--allow-local-zones` uses.

Platform services run in the `gco-system` namespace — a health monitor,
manifest processor, queue processor, inference monitor, inference proxy, and
the cost monitor when cost monitoring is on (the default) — while user
workloads land in `gco-jobs` and `gco-inference`. Scheduler and
operator Helm charts (KEDA, Volcano, KubeRay, cert-manager, Kueue, and
opt-ins) are installed asynchronously by a Step Functions state machine with
per-chart retry, so a slow chart never rolls back the cluster.

## How a job flows

Manifests arrive by one of four submission paths — an SQS queue (recommended
for production), the IAM-authenticated REST API, a centralized DynamoDB job
queue with priority and audit trail, or direct kubectl. On the SQS path, a
KEDA-scaled queue processor consumes messages (zero pods when the queue is
empty), and the manifest processor validates each manifest against the
security policy before applying it. EKS Auto Mode then provisions a matching
node, the job runs, and outputs can persist to EFS or FSx after the pod
terminates. The step-by-step walk-through lives in
[Core Concepts — How Components Work Together](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/CONCEPTS.md#how-components-work-together).

The region is yours to choose: every submission path takes `--region`, and
the job runs and stays there. Capacity decisions stay explicit too:
`gco capacity` exposes spot placement scores, spot price history, capacity
reservations, and Capacity Blocks, and `--auto-region` uses those signals to
pick one of your regions when you ask it to, printing which and why. Routing
is transparent; placement is deliberate.
[Choosing Where Work Runs](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/CONCEPTS.md#choosing-where-work-runs)
lists how each path arrives at its region.

## The security posture

![GCO security model — the six controls and the authenticated request flow](assets/images/gco-architecture-security.svg)

*Part 3 — security controls and the authenticated request flow.*

Six complementary controls protect every backend request: IAM authentication
at API Gateway, TLS trust separation (AWS-managed TLS at the edge, a
deployment-local private root behind it, and a cluster-local CA that every
in-cluster client verifies), a request-bound rotating HMAC,
private backend exposure (internal ALBs, private EKS endpoints),
freshness/integrity validation in backend middleware, and IRSA / EKS Pod
Identity for pod-level AWS access without static credentials. The README's
[Security Model](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/README.md#security-model)
section shows the exact request flow per partition.

## Keep reading

- [docs/ARCHITECTURE.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/ARCHITECTURE.md)
  — layers, data flows, and scale characteristics
- [docs/CONCEPTS.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/CONCEPTS.md)
  — the mental model behind the components
- [README — Architecture Overview](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/README.md#architecture-overview)
  — the generated CDK diagram and per-stack workflows
- [Official AWS Solutions Guidance](https://docs.aws.amazon.com/solutions/eks-automode-clusters-with-global-capacity-orchestrator-on-aws/)
  — the benefits and reference architecture as the AWS Solutions Library publishes them
