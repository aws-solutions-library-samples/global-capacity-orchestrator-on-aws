# What you can run

GCO runs accelerated and CPU workloads of most shapes: batch jobs,
gang-scheduled distributed training, Ray clusters, Slurm workloads,
inference endpoints in one region or several, and multi-step DAG pipelines.
Every category below ships with a ready-to-submit manifest in
[examples/](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/README.md)
— once the platform is [deployed](get-started.md), each one runs as-is; the
examples README's quick-reference table names the category, whether it needs
a GPU, and whether it depends on an opt-in feature.

## Schedulers for every workload pattern

GCO ships seven scheduling and orchestration tools — Volcano, Kueue, KubeRay,
KEDA and Kubeflow Trainer enabled by default; Slurm (Slinky, or AWS PCS as the
managed alternative) and YuniKorn opt-in:

- **Volcano** — gang scheduling for distributed training
  ([example](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/volcano-gang-job.yaml))
- **Kueue** — resource quotas, fair sharing, priority admission
  ([example](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/kueue-job.yaml))
- **KubeRay** — Ray clusters for distributed computing and hyperparameter tuning
  ([example](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/ray-cluster.yaml))
- **KEDA** — event-driven autoscaling and scale-to-zero (SQS and 60+ sources)
  ([example](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/keda-scaled-job.yaml))
- **Kubeflow Trainer** — multi-node PyTorch `TrainJob`s against the
  platform's shipped runtimes (covered next)
  ([example](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/kubeflow-trainjob.yaml))
- **Slurm (Slinky)** — sbatch/srun/sacct workflows and HPC migration: autoscaled CPU and GPU partitions, accounting, a login shell and the `gco slurm` CLI; the same CLI and API also drive **AWS PCS**, AWS's managed Slurm, with `--backend pcs` ([PCS guide](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/PCS.md))
  ([example](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/slurm-cluster-job.yaml))
- **YuniKorn** — multi-tenant queues and hierarchical quotas
  ([example](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/yunikorn-job.yaml))
- **SageMaker HyperPod capacity** — not a scheduler but resilient GPU nodes for any of the schedulers above: an EKS-orchestrated HyperPod cluster joins the Region's cluster with deep health checks, a health-monitoring agent and automatic node recovery, and Training Plans reserve the capacity ahead of time;
  a Job reaches it with the `gco-hyperpod` Kueue queue, an endpoint with `--capacity-type hyperpod` ([docs](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/HYPERPOD.md)).

They operate at different layers (admission, scaling, pod scheduling, node
provisioning) and can be combined — the
[Schedulers Overview](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/SCHEDULERS.md)
has the comparison table, the decision guide, and the GPU-quota coordination
warning you should read before enabling several at once. cert-manager is
installed alongside them for the schedulers' webhooks and the platform's API
TLS, but it is not a scheduler.

![GCO Schedulers and Queues dashboard — pending pods, Kueue workloads, active Jobs](assets/images/grafana-schedulers.png)

*The shipped Grafana Schedulers and Queues dashboard: pending pods, Kueue
workloads, and active Jobs.*

## Distributed training

Kubeflow Trainer v2 is included and enabled by default: you submit a
`TrainJob` ([example](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/kubeflow-trainjob.yaml)), and the trainer
compiles it into a JobSet with the correct `torchrun` rendezvous wiring,
indexed pods, and restart semantics. TrainJobs pass the same security
validation pipeline as every other submission. Plain Kubernetes Jobs,
hand-rolled indexed Jobs ([example](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/multi-gpu-training.yaml)),
and EFA-enabled multi-node training
([example](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/efa-distributed-training.yaml)) are all supported
alternatives — see
[docs/DISTRIBUTED_TRAINING.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/DISTRIBUTED_TRAINING.md).
AWS Trainium and Inferentia workloads have their own manifests too
([Trainium](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/trainium-job.yaml),
[Inferentia](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/inferentia-job.yaml)).

## Inference serving

Deploy endpoints to one or more regions with a single command:
[vLLM](https://docs.vllm.ai/en/latest/) ([example](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/inference-vllm.yaml)),
[SGLang](https://docs.sglang.ai/) ([example](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/inference-sglang.yaml)),
and [Triton](https://docs.nvidia.com/deeplearning/triton-inference-server/user-guide/docs/index.html) ([example](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/inference-triton.yaml))
work out of the box, with model weights synced automatically from S3 to each
region. Desired state lives in
DynamoDB with continuous reconciliation, so rolling updates, scaling, and
stop/start never lose configuration. Disaggregated prefill/decode serving
(Mooncake), streaming responses, canary deployments, and spot GPUs are all
covered in
[docs/INFERENCE.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/INFERENCE.md).

## Observability, cost, and experiment tracking

Per-cluster Prometheus + Grafana ships on by default (reached privately via
`gco monitoring open`), with dashboards for services, schedulers, KEDA,
GPU/DCGM telemetry, and cost:

![GCO GPU (DCGM) dashboard — per-GPU utilization, framebuffer, temperature, power](assets/images/grafana-gpu-dcgm.png)

*The GPU (DCGM) dashboard: per-GPU utilization, framebuffer memory,
temperature, and power draw.*

Cost monitoring pairs per-cluster OpenCost with scheduled Parquet reports
and cross-region Athena analytics:

![GCO Cost dashboard — cluster and projected monthly cost, node and namespace splits](assets/images/grafana-cost.png)

*The cost dashboard: cluster and projected monthly cost with node and
namespace splits.*

The four API services also export OpenTelemetry traces to AWS X-Ray, sampled
at 5% by default and searchable in CloudWatch Transaction Search, with the trace
id repeated on every service log line.

MLflow experiment tracking is on by default with observability:

![MLflow tracking server run view with metric, parameters, and Finished status](assets/images/mlflow-ui.png)

*The MLflow tracking server showing a finished run — this exact run is
produced by one of the shipped example manifests.*

See
[docs/MONITORING.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/MONITORING.md)
and
[docs/COST_MONITORING.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/COST_MONITORING.md).

## Interactive analytics (optional)

An opt-in analytics environment bolts a SageMaker Studio domain, EMR
Serverless, and Cognito-authenticated presigned sessions onto an existing
deployment — off by default and zero cost until enabled:

![SageMaker Studio landing screen after login](assets/images/sagemaker_studio_landing_screen.png)

*The SageMaker Studio landing screen after logging in through the
`gco analytics` CLI.*

Details, the Canvas sub-toggle, managed MLflow, and cleanup
behavior are in
[docs/ANALYTICS.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/ANALYTICS.md).

## And a goal-directed loop

Mission is GCO's opt-in iteration loop: five-phase iterations
(propose → execute → observe → evaluate → decide) against machine-checkable
success criteria, under iteration and wall-clock caps, until a deterministic
verdict is reached. An Amazon Bedrock model of your choosing can shape each
iteration's strategy, but never the verdict — see
[docs/MISSION.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/MISSION.md).
Swarm supervises fleets of Missions: one orchestrator session spawns and
drives concurrent child sessions under a fleet cap and a pooled iteration
budget — see
[docs/SWARM.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/SWARM.md).
