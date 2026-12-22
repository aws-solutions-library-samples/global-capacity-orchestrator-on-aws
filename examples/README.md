# Kubernetes Manifest Examples

This directory contains example Kubernetes manifests you can use with Global Capacity Orchestrator (GCO). Each example is self-contained and ready to submit.

> **New to GCO?** The [Learning Path](../docs/LEARNING_PATH.md) runs these examples in order, from a first CPU job to GPU jobs, shared storage and pipelines.

## Table of Contents

- [Quick Reference](#quick-reference)
- [Examples](#examples)
  - [ACK SQS Queue](#ack-sqs-queue)
  - [Analytics Database Export Job](#analytics-database-export-job)
  - [Analytics S3 Upload Job](#analytics-s3-upload-job)
  - [Argo CD GitOps Job](#argo-cd-gitops-job)
  - [Aurora pgvector Job](#aurora-pgvector-job)
  - [Cluster Shared Bucket Upload Job](#cluster-shared-bucket-upload-job)
  - [Regional Shared Bucket Upload Job](#regional-shared-bucket-upload-job)
  - [Crossplane BatchJob](#crossplane-batchjob)
  - [DAG Pipeline](#dag-pipeline)
  - [EFA Distributed Training](#efa-distributed-training)
  - [EFS Output Job](#efs-output-job)
  - [FSx for Lustre Job](#fsx-for-lustre-job)
  - [GPU Job](#gpu-job)
  - [Inference Frameworks](#inference-frameworks)
  - [Inferentia Job](#inferentia-job)
  - [KEDA Autoscaled Job](#keda-autoscaled-job)
  - [kro BatchJob](#kro-batchjob)
  - [Kubeflow TrainJob](#kubeflow-trainjob)
  - [Kueue Job Queueing](#kueue-job-queueing)
  - [Mission Semantic-Progress Judge](#mission-semantic-progress-judge)
  - [Mission Training-Loss Observation](#mission-training-loss-observation)
  - [MLflow Tracking Job](#mlflow-tracking-job)
  - [Model Download Job](#model-download-job)
  - [Multi-GPU Distributed Training](#multi-gpu-distributed-training)
  - [Nitro Sandbox Job](#nitro-sandbox-job)
  - [Ray Cluster](#ray-cluster)
  - [Simple Job](#simple-job)
  - [Slurm Cluster Job](#slurm-cluster-job)
  - [SQS Job Submission](#sqs-job-submission)
  - [Trainium Job](#trainium-job)
  - [Valkey Cache Job](#valkey-cache-job)
  - [Vector Store Search Job](#vector-store-search-job)
  - [Volcano Gang Scheduling](#volcano-gang-scheduling)
  - [YuniKorn Hierarchical Queues](#yunikorn-hierarchical-queues)
- [Customizing Examples](#customizing-examples)
- [Best Practices](#best-practices)
- [Troubleshooting](#troubleshooting)
- [Testing Your Manifests](#testing-your-manifests)
- [Cleaning Up](#cleaning-up)
- [Additional Resources](#additional-resources)

## Quick Reference

| Example | File | Category | GPU | Opt-in |
|---------|------|----------|-----|--------|
| [ACK SQS Queue](#ack-sqs-queue) | `ack-sqs-queue.yaml` | Platform add-ons | — | [ACK EKS Capability](../docs/EKS_CAPABILITIES.md) |
| [Analytics Database Export](#analytics-database-export-job) | `analytics-database-export-job.yaml` | Analytics | — | [Aurora](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/CHAP_AuroraOverview.html), Analytics |
| [Analytics S3 Upload](#analytics-s3-upload-job) | `analytics-s3-upload-job.yaml` | Analytics | — | Analytics |
| [Argo CD GitOps](#argo-cd-gitops-job) | `argocd-gitops-job.yaml` | Platform add-ons | — | [Argo CD](../docs/GITOPS.md) |
| [Aurora pgvector](#aurora-pgvector-job) | `aurora-pgvector-job.yaml` | Database | — | Aurora |
| [Cluster Shared Bucket Upload](#cluster-shared-bucket-upload-job) | `cluster-shared-bucket-upload-job.yaml` | Storage | — | — |
| [Crossplane BatchJob](#crossplane-batchjob) | `crossplane-batch-job.yaml` | Platform add-ons | — | [Crossplane](../docs/CROSSPLANE.md) |
| [Crossplane BatchJob API](#crossplane-batchjob) | `crossplane-batch-api.yaml` | Platform add-ons | — | [Crossplane](../docs/CROSSPLANE.md) |
| [DAG Preprocess](#dag-pipeline) | `dag-step-preprocess.yaml` | Pipeline | — | — |
| [DAG Train](#dag-pipeline) | `dag-step-train.yaml` | Pipeline | — | — |
| [EFA Training](#efa-distributed-training) | `efa-distributed-training.yaml` | Jobs | ✅ | — |
| [EFS Output](#efs-output-job) | `efs-output-job.yaml` | Storage | — | — |
| [FSx Lustre](#fsx-for-lustre-job) | `fsx-lustre-job.yaml` | Storage | — | [FSx](https://docs.aws.amazon.com/fsx/latest/LustreGuide/what-is.html) |
| [GPU Job](#gpu-job) | `gpu-job.yaml` | Jobs | ✅ | — |
| [Inferentia](#inferentia-job) | `inferentia-job.yaml` | Accelerator | [Inferentia](https://aws.amazon.com/ai/machine-learning/inferentia/) | — |
| [SGLang](#inference-frameworks) | `inference-sglang.yaml` | Inference | ✅ | — |
| [Triton](#inference-frameworks) | `inference-triton.yaml` | Inference | ✅ | — |
| [vLLM](#inference-frameworks) | `inference-vllm.yaml` | Inference | ✅ | — |
| [Gemma 4 on G7e Spot](#inference-frameworks) | `inference-vllm-gemma4.yaml` | Inference | ✅ | G7e Spot supply |
| [KEDA Scaled](#keda-autoscaled-job) | `keda-scaled-job.yaml` | Scheduler | — | — |
| [kro BatchJob](#kro-batchjob) | `kro-batch-job.yaml` | Platform add-ons | — | [kro EKS Capability](../docs/EKS_CAPABILITIES.md) |
| [kro BatchJob API](#kro-batchjob) | `kro-batch-api.yaml` | Platform add-ons | — | [kro EKS Capability](../docs/EKS_CAPABILITIES.md) |
| [Kubeflow TrainJob](#kubeflow-trainjob) | `kubeflow-trainjob.yaml` | Jobs | Optional | — |
| [Kueue](#kueue-job-queueing) | `kueue-job.yaml` | Scheduler | Optional | — |
| [Mission Semantic-Progress](#mission-semantic-progress-judge) | `mission-semantic-progress-criteria.json` | Mission | — | Mission, Semantic-Progress |
| [Mission Training-Loss](#mission-training-loss-observation) | `mission-training-loss-criteria.json`, `megatrain-trainer-state.json` | Mission | — | Mission |
| [MLflow Tracking](#mlflow-tracking-job) | `mlflow-tracking-job.yaml` | Jobs | — | — |
| [Model Download](#model-download-job) | `model-download-job.yaml` | Jobs | — | — |
| [Multi-GPU Training](#multi-gpu-distributed-training) | `multi-gpu-training.yaml` | Jobs | ✅ | — |
| [Nitro Sandbox](#nitro-sandbox-job) | `nitro-sandbox-job.yaml` | Jobs | — | EKS 1.36+ |
| [Pipeline DAG](#dag-pipeline) | `pipeline-dag.yaml` | Pipeline | — | — |
| [Ray Cluster](#ray-cluster) | `ray-cluster.yaml` | Distributed | — | — |
| [Regional Shared Bucket Upload](#regional-shared-bucket-upload-job) | `regional-shared-bucket-upload-job.yaml` | Storage | — | — |
| [Simple Job](#simple-job) | `simple-job.yaml` | Jobs | — | — |
| [Slurm](#slurm-cluster-job) | `slurm-cluster-job.yaml` | Scheduler | — | Slurm |
| [SQS Submission](#sqs-job-submission) | `sqs-job-submission.yaml` | Jobs | Optional | — |
| [Trainium](#trainium-job) | `trainium-job.yaml` | Accelerator | [Trainium](https://aws.amazon.com/ai/machine-learning/trainium/) | — |
| [Valkey Cache](#valkey-cache-job) | `valkey-cache-job.yaml` | Caching | — | Valkey |
| [Vector Store Search](#vector-store-search-job) | `vector-store-search-job.yaml` | Database | — | Vector store |
| [Volcano Gang](#volcano-gang-scheduling) | `volcano-gang-job.yaml` | Scheduler | — | — |
| [YuniKorn](#yunikorn-hierarchical-queues) | `yunikorn-job.yaml` | Scheduler | — | YuniKorn |

**Legend:** GPU = requires GPU/accelerator nodes. Opt-in = requires enabling a feature in `cdk.json` before deploying.

---

## Examples

### ACK SQS Queue

**File:** `ack-sqs-queue.yaml`

An Amazon SQS queue declared as a Kubernetes object.
The AWS-managed [ACK EKS Capability](../docs/EKS_CAPABILITIES.md) creates the queue, reports its ARN and URL in the object's status, and deletes the queue when the object is deleted.

**Usage:**

```bash
kubectl apply -f examples/ack-sqs-queue.yaml
kubectl get queue.sqs.services.k8s.aws gco-ack-example -n gco-jobs -o jsonpath='{.status.queueURL}'
kubectl delete -f examples/ack-sqs-queue.yaml   # ACK deletes the queue
```

**Requirements:** `eks_capabilities.ack` enabled, with SQS permissions for the capability role: `iam_policy_arns: ["arn:aws:iam::aws:policy/AmazonSQSFullAccess"]` is the simple setup; a customer managed policy scoped to your queues, or per-service `assume_role_arns`, is the production one.

**When to use:** Creating the AWS resources a workload needs from the same place the workload is defined, reviewed and deleted.

---

### Analytics Database Export Job

**File:** `analytics-database-export-job.yaml`

Exports rows from the regional Aurora Serverless v2 PostgreSQL cluster (pgvector) to the always-on `Cluster_Shared_Bucket` as CSV, so a [SageMaker](https://docs.aws.amazon.com/sagemaker/latest/dg/whatis.html) Studio notebook can analyse the export without direct database credentials.
An init container checks for the `gco-aurora-pgvector` ConfigMap and exits 0 when Aurora is not deployed, making the job a safe no-op on clusters without Aurora.

**Prerequisites:**

- `aurora_pgvector.enabled = true` in `cdk.json`, then `gco stacks deploy gco-us-east-1`
- Optional (for the notebook reader): `gco analytics enable` and `gco stacks deploy gco-analytics`

**Usage:**

```bash
gco jobs submit-direct examples/analytics-database-export-job.yaml -r us-east-1
```

**When to use:** Moving database snapshots to [S3](https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html) for notebook-side analysis, decoupling notebooks from direct database connections, building RAG/pgvector export pipelines.

---

### Analytics S3 Upload Job

**File:** `analytics-s3-upload-job.yaml`

Publishes a small dataset snapshot (CSV plus a JSON schema manifest) to the always-on `Cluster_Shared_Bucket` under the `analytics-data/` prefix.
A SageMaker Studio notebook running under the analytics execution role can then read it with a short `boto3 + pandas` snippet — printed at the end of the job.

**Prerequisites:**

- `gco analytics enable` — sets `analytics_environment.enabled = true` in `cdk.json`
- `gco stacks deploy gco-analytics` — provisions the Studio domain, [Cognito](https://docs.aws.amazon.com/cognito/latest/developerguide/what-is-amazon-cognito.html) user pool, and the execution role that can read the shared bucket
- `gco analytics users add --username <USERNAME>` — creates a Cognito user and Studio user profile (substitute `<USERNAME>` with the username to create)

**Usage:**

```bash
gco jobs submit-direct examples/analytics-s3-upload-job.yaml -r us-east-1
```

**When to use:** Handing off cluster-side artifacts to Studio notebooks, publishing dataset snapshots for exploratory analysis, wiring up the analytics end-to-end demo.

---

### Argo CD GitOps Job

**File:** `argocd-gitops-job.yaml` (syncs [`gitops/hello-job/`](gitops/hello-job/))

An Argo CD `Application` for the self-managed [Argo CD](../docs/GITOPS.md).
Argo CD pulls `examples/gitops/hello-job` from this repository and applies the Job it finds into `gco-jobs` through the fenced `gco-tenants` project, then keeps it in sync (self-heal on, prune off).
Deleting the Application deletes the Job, because the Application carries Argo CD's resources finalizer.

**Usage:**

```bash
kubectl apply -f examples/argocd-gitops-job.yaml
kubectl get application gco-gitops-hello -n argocd   # SYNC STATUS Synced, HEALTH STATUS Healthy
kubectl logs job/gco-gitops-hello -n gco-jobs
gco gitops open                                      # the Argo CD UI; gco gitops password prints the login
kubectl delete -f examples/argocd-gitops-job.yaml
```

**Requirements:** `helm.argocd.enabled: true` in `cdk.json` (or one deploy with `--enable argocd`). On a fork, point `repoURL` at the fork.

**When to use:** Delivering tenant workloads from Git instead of submitting them, or as the template for your own Application.
For one repository per cluster, set `helm.argocd.gitops` instead and GCO creates the root Application for you.

---

### Aurora pgvector Job

**File:** `aurora-pgvector-job.yaml`

Connects to the regional Aurora Serverless v2 PostgreSQL cluster with pgvector for vector similarity search (RAG, semantic search).
Credentials are injected automatically via the `gco-aurora-pgvector` ConfigMap and AWS Secrets Manager.

**Prerequisites:** Enable Aurora in `cdk.json`: `"aurora_pgvector": { "enabled": true }` and redeploy.

**Usage:**

```bash
gco jobs submit-direct examples/aurora-pgvector-job.yaml -r us-east-1
```

**Demonstrates:** pgvector extension setup, HNSW index creation, vector similarity search, embedding storage and retrieval.

**When to use:** RAG applications, semantic search, vector similarity workloads, storing and querying embeddings.

---

### Cluster Shared Bucket Upload Job

**File:** `cluster-shared-bucket-upload-job.yaml`

Writes a small JSON artifact to the always-on `Cluster_Shared_Bucket` using `envFrom` against the `gco-cluster-shared-bucket` ConfigMap.
The bucket's name, ARN, and region are exposed directly as env vars (`sharedBucketName`, `sharedBucketArn`, `sharedBucketRegion`) — no hardcoded bucket names.
Works regardless of whether the analytics environment is enabled: the shared bucket is always on.

**Cross-region caveat:** the shared bucket lives in the global region (default `us-east-2`) where `GCOGlobalStack` is deployed, not the regional cluster's own region.
The boto3 client in the example is pointed at `sharedBucketRegion` so requests go to the bucket's home region.
Expect small cross-region egress charges on large uploads.

**Prerequisites:** none — `Cluster_Shared_Bucket` is always provisioned with `gco stacks deploy gco-global`.

**Usage:**

```bash
gco jobs submit-direct examples/cluster-shared-bucket-upload-job.yaml -r us-east-1
```

**When to use:** Any cluster job that needs one project-wide artifact store reachable from every region — ETL outputs, cron dumps, hand-off to downstream analytics.
For large or chatty writes such as training checkpoints, prefer the same-region `Regional_Shared_Bucket` below.

---

### Regional Shared Bucket Upload Job

**File:** `regional-shared-bucket-upload-job.yaml`

Writes a small JSON artifact to the always-on `Regional_Shared_Bucket` using `envFrom` against the `gco-regional-shared-bucket` ConfigMap.
The bucket's name, ARN, and region are exposed directly as env vars (`regionalBucketName`, `regionalBucketArn`, `regionalBucketRegion`) — no hardcoded bucket names.

**Same-region by construction:** this bucket lives in the same region as the cluster running the job, so S3 calls never cross a region boundary — no cross-region egress charge and no added latency.
That is the difference from `Cluster_Shared_Bucket` above, which is central but remote.

Because the two ConfigMaps use different key names (`regionalBucket*` vs `sharedBucket*`), a job can `envFrom` both and read central inputs while writing local outputs.

**Teardown caveat:** the bucket is `RemovalPolicy.DESTROY` with `auto_delete_objects=True`, so `gco stacks destroy gco-<region>` deletes its contents.
Copy anything you need to keep before tearing a region down.

**Prerequisites:** none — `Regional_Shared_Bucket` is always provisioned with `gco stacks deploy gco-<region>`.

**Usage:**

```bash
gco jobs submit-direct examples/regional-shared-bucket-upload-job.yaml -r us-east-1
```

**When to use:** Training checkpoints, model artifacts, intermediate shards — anything large, write-heavy, or latency-sensitive that does not need to be reachable from other regions.

---

### Crossplane BatchJob

**Files:** `crossplane-batch-api.yaml` (the API), `crossplane-batch-job.yaml` (an instance)

A platform API built with the self-managed [Crossplane](../docs/CROSSPLANE.md).
The CompositeResourceDefinition serves a namespaced `BatchJob` kind (`examples.gco.io/v1alpha1`) and its Composition renders one Job per composite resource with the go-templating function GCO installs.
The XRD limits the message to plain characters, and the Job reads it from an environment variable.

**Usage:**

```bash
kubectl apply -f examples/crossplane-batch-api.yaml
kubectl get xrd batchjobs.examples.gco.io                 # ESTABLISHED True
kubectl apply -f examples/crossplane-batch-job.yaml
kubectl logs job/gco-crossplane-hello -n gco-jobs
gco crossplane open                                       # the XR and its Job in Crossview
kubectl delete -f examples/crossplane-batch-job.yaml      # deletes the composed Job too
kubectl delete -f examples/crossplane-batch-api.yaml
```

**Requirements:** `helm.crossplane.enabled: true` in `cdk.json` (or one deploy with `--enable crossplane`).

**When to use:** Offering teams a small, validated API in place of raw manifests. The same pattern composes any kind Crossplane may write in the tenant namespaces.

---

### DAG Pipeline

**Files:** `pipeline-dag.yaml`, `dag-step-preprocess.yaml`, `dag-step-train.yaml`

A multi-step pipeline with dependency ordering.
The preprocess step generates training data on shared [EFS](https://docs.aws.amazon.com/efs/latest/ug/whatisefs.html), then the train step reads it and produces model artifacts.
Steps only run after their dependencies complete successfully.
Each step allows no retries (`backoffLimit: 0`) but ignores disruptions, so a step whose pod is preempted gets a new pod instead of failing the pipeline (see [Troubleshooting](../docs/TROUBLESHOOTING.md#job-fails-after-its-pod-was-preempted)).

**Usage:**

```bash
# Validate the DAG
gco dag validate examples/pipeline-dag.yaml

# Dry run (shows execution plan without running)
gco dag run examples/pipeline-dag.yaml --dry-run

# Run the pipeline
gco dag run examples/pipeline-dag.yaml -r us-east-1
```

**When to use:** Multi-step ML pipelines, data processing workflows with dependencies, any workload where steps must execute in order.

---

### EFA Distributed Training

**File:** `efa-distributed-training.yaml`

Uses [Elastic Fabric Adapter](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/efa.html) (EFA) for high-bandwidth inter-node communication — up to 3.2 Tbps on P5/Trn2 instances and up to 28.8 Tbps on P6e-GB200 UltraServers.
Critical for large-scale distributed training.

**Usage:**

```bash
gco jobs submit-direct examples/efa-distributed-training.yaml -r us-east-1
```

**Requirements:** EFA-capable instances (p4d.24xlarge, p5.48xlarge, p5e.48xlarge, p6-b200.48xlarge, p6-b300.48xlarge, p7-rubin.48xlarge, trn1.32xlarge, trn2.48xlarge, trn3.48xlarge).
EFA is enabled by default via the AWS EFA Kubernetes device plugin.

**When to use:** Large-scale distributed training requiring high inter-node bandwidth, NCCL-based multi-node GPU communication.

---

### EFS Output Job

**File:** `efs-output-job.yaml`

Writes output to shared EFS storage, demonstrating how to persist job results that survive pod termination.

**Usage:**

```bash
gco jobs submit-direct examples/efs-output-job.yaml --region us-east-1 -n gco-jobs
gco files ls -r us-east-1
gco files download efs-output-example ./efs-results -r us-east-1
cat ./efs-results/results.json
```

These commands run kubectl: run `gco stacks access -r us-east-1` once for an EKS access entry, and from outside the VPC add `--via-ssm auto` to each of them to reach the private API endpoint.

**Features:** Mounts shared EFS at `/outputs`, creates output directory using job name, results persist after job completion, other pods can read the outputs.

**When to use:** ML training with checkpoint saving, data processing pipelines, sharing data between jobs.

---

### FSx for Lustre Job

**File:** `fsx-lustre-job.yaml`

Uses FSx for Lustre high-performance parallel storage for I/O-intensive workloads.

**Prerequisites:**

```bash
gco stacks fsx enable -y
gco stacks deploy gco-us-east-1 -y
```

**Usage:**

```bash
gco jobs submit-direct examples/fsx-lustre-job.yaml --region us-east-1 -n gco-jobs
gco files download fsx-lustre-example ./fsx-results -r us-east-1 -t fsx
```

**FSx vs EFS:**

| Feature | EFS | FSx for Lustre |
|---------|-----|----------------|
| Throughput | Up to 10 GB/s | Up to 1000+ GB/s |
| Latency | ~1-3ms | ~sub-ms |
| Cost | Pay per GB stored | Pay per GB provisioned |
| Best for | General purpose | HPC, ML training |

**When to use:** Large-scale ML training with big datasets, HPC workloads, jobs requiring high I/O throughput, checkpoint/restart for long-running jobs.

---

### GPU Job

**File:** `gpu-job.yaml`

A job that requests GPU resources and runs on GPU-enabled nodes.

**Usage:**

```bash
gco jobs submit-sqs examples/gpu-job.yaml --region us-east-1
kubectl logs job/gpu-test-job
```

**Requirements:** GPU nodepools (included by default).
Nothing to install for the GPU itself: EKS Auto Mode nodes ship the NVIDIA driver and device plugin, which advertises `nvidia.com/gpu`.
GCO installs its own `nvidia-device-plugin` chart only for [SageMaker HyperPod](../docs/HYPERPOD.md) nodes, which run outside Auto Mode.

**When to use:** ML model training, GPU-accelerated workloads, testing GPU availability.

---

### Inference Frameworks

GCO includes example manifests for multiple inference frameworks. Each creates a Deployment and Service in the `gco-inference` namespace.

| Example | Framework | Description | Docs |
|---------|-----------|-------------|------|
| `inference-sglang.yaml` | SGLang | High-throughput serving with RadixAttention | [Inference Guide](../docs/INFERENCE.md) |
| `inference-triton.yaml` | Triton | NVIDIA multi-framework serving (PyTorch, TensorFlow, ONNX) | [Inference Guide](../docs/INFERENCE.md) |
| `inference-vllm.yaml` | vLLM | OpenAI-compatible LLM serving with PagedAttention | [Inference Guide](../docs/INFERENCE.md) |
| `inference-vllm-gemma4.yaml` | vLLM | Gemma 4 31B BF16 on G7e Spot, with an EFS model cache | [Inference Guide](../docs/INFERENCE.md) |

Hugging Face's Text Generation Inference (TGI) is no longer offered as a
`gco inference deploy --framework` choice: the project entered maintenance
mode on 2025-12-11 and its repository was archived on 2026-03-21, and its
adapter was removed. Use SGLang or vLLM instead; an endpoint still running
TGI has to be redeployed. The TorchServe example was retired for the same
reason: the PyTorch project notice states TorchServe is no longer actively
maintained, with no planned updates, bug fixes, or security patches.

**Deploy via CLI (recommended for multi-region):** each example's header carries the full command, Triton's included.

```bash
gco inference deploy my-llm -i vllm/vllm-openai:v0.35.0 --gpu-count 1 \
  -e MODEL=Qwen/Qwen2.5-1.5B-Instruct
gco inference deploy my-sglang -i lmsysorg/sglang:v1.0.1 --framework sglang \
  --port 30000 --gpu-count 1 -e MODEL=Qwen/Qwen2.5-1.5B-Instruct
```

**Deploy a manifest directly (single region):**

```bash
gco jobs submit-direct examples/inference-vllm.yaml -r us-east-1
```

A directly applied manifest isn't registered with the inference monitor, so `gco inference` doesn't manage it and the authenticated `/inference/` route doesn't reach it; each header shows how to test it with `kubectl port-forward` through the cluster tunnel.

**Gemma 4 31B on G7e Spot:**

```bash
gco cluster tunnel --region us-west-2 --via-ssm auto
# In another shell, add the kubectl connection flags printed by the tunnel:
kubectl apply -f examples/inference-vllm-gemma4.yaml
kubectl rollout status -n gco-inference deployment/vllm-gemma4 --timeout=60m
kubectl port-forward --address 127.0.0.1 -n gco-inference svc/vllm-gemma4 8000:80
```

This variant adapts `inference-vllm.yaml` for `google/gemma-4-31B-it`, with one
96 GB Blackwell GPU, BF16 weights, an 8,192-token context and four concurrent
sequences. It requires the existing `gpu-inference-pool` and
`gco-inference/efs-claim`. Its 80 GiB host-memory request makes `g7e.4xlarge`
the smallest eligible instance, with `g7e.8xlarge`, `g7e.12xlarge` and
`g7e.24xlarge` also eligible for Spot availability. The server requests one
GPU on every eligible size, including the larger multi-GPU hosts. The G/VT
Spot quota must cover the chosen instance; `g7e.24xlarge` needs 96 vCPUs.
The model is ungated and needs no Hugging Face token. The EFS
cache preserves downloads across Spot replacements; the one-hour startup
probe allows for the first download and load. Both G7e and Spot are required
by node selectors, so the pod stays Pending if that capacity is unavailable.
The single replica is unavailable while an interrupted node is replaced.
The manifest header includes a chat completion smoke test and cleanup.

See the [Inference Guide](../docs/INFERENCE.md) for canary deployments, scaling, health checks, and multi-region routing.

---

### Inferentia Job

**File:** `inferentia-job.yaml`

Runs on an AWS Inferentia2 instance using the Neuron SDK. Inferentia is optimized for low-cost, high-throughput inference.

**Usage:**

```bash
gco jobs submit examples/inferentia-job.yaml --region us-east-1
gco jobs logs inferentia-test -r us-east-1
```

**Requirements:** Neuron device plugin (installed by default), Neuron nodepool (applied by default), container images built with the Neuron SDK (not CUDA).

**When to use:** Cost-optimized inference serving, high-throughput batch inference, deploying Neuron-compiled models.

---

### KEDA Autoscaled Job

**File:** `keda-scaled-job.yaml`

A safe, non-consuming [SQS](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/welcome.html) scaling demonstration using KEDA.
It scales credentialless observer Jobs from a **disposable demo queue's** depth, but the Jobs never call `ReceiveMessage` or `DeleteMessage`.
GCO ships a separate built-in consumer for real manifest submissions.

**Usage:**

```bash
# Replace the explicit disposable demo queue URL/region, then:
kubectl apply -f examples/keda-scaled-job.yaml
```

**Safety:** Do not point this demonstration at GCO's `JobQueueUrl`; because it intentionally never drains messages, real submissions would repeatedly trigger observer Jobs.

**Requirements:** KEDA (enabled by default), a disposable demo queue, and read-only KEDA metric access to that queue. See [KEDA docs](../docs/KEDA.md).

**When to use:** Learning how SQS queue depth maps to KEDA Jobs. Use the built-in queue processor—or a fully implemented custom consumer—for actual message processing.

---

### kro BatchJob

**Files:** `kro-batch-api.yaml` (the API), `kro-batch-job.yaml` (an instance)

The same `BatchJob` idea with the AWS-managed [kro EKS Capability](../docs/EKS_CAPABILITIES.md).
The ResourceGraphDefinition becomes a namespaced `BatchJob` kind (`kro.run/v1alpha1`); kro composes a Job with the instance's name in the instance's namespace.
GCO lets the capability write the tenant workload kinds in `gco-jobs` and `gco-inference` only.

**Usage:**

```bash
kubectl apply -f examples/kro-batch-api.yaml
kubectl get resourcegraphdefinition gco-batch-job    # STATE Active
kubectl apply -f examples/kro-batch-job.yaml
kubectl get batchjob.kro.run gco-kro-hello -n gco-jobs
kubectl logs job/gco-kro-hello -n gco-jobs
kubectl delete -f examples/kro-batch-job.yaml        # kro deletes the Job
kubectl delete -f examples/kro-batch-api.yaml
```

**Requirements:** `eks_capabilities.kro.enabled: true` in `cdk.json`.

**When to use:** Defining a custom API without running a controller yourself.

---

### Kubeflow TrainJob

**File:** `kubeflow-trainjob.yaml`

Runs a 2-node distributed PyTorch all-reduce through the Kubeflow Trainer v2 `TrainJob` API against the platform-shipped `torch-distributed` runtime.
The runtime supplies the pod template and torchrun rendezvous wiring; the manifest only declares what to run (`spec.trainer`) and how wide (`numNodes`).
Trainer v2 supersedes the legacy training-operator (PyTorchJob/TFJob/MPIJob) with one `TrainJob` kind plus runtime blueprints.
Deliberately CPU-sized so the distributed plumbing is provable without accelerator quota — the manifest documents the GPU variant (per-node GPU resources plus a toleration delivered via `runtimePatches`).
The shipped runtime pins the pods to amd64 nodes (`kubernetes.io/arch: amd64`), and a runtime patch in the manifest repeats the pin: the runtime's `pytorch/pytorch` image is linux/amd64 only, and the CPU and GPU pools also launch arm64 nodes.
Every runtime patch needs a `manager` (any non-empty string), which the TrainJob CRD requires.

The trainer controller compiles the TrainJob into a JobSet whose child Job `<name>-node-0` runs `numNodes` indexed pods (completion index = node rank).
The `gco jobs` commands resolve TrainJobs automatically: `gco jobs get`, `gco jobs delete`, and `gco jobs logs` (rank 0 by default, `--node N` for another rank) all work unchanged.

**Prerequisites:** the Kubeflow Trainer addon, enabled by default (`"kubeflow_trainer": { "enabled": true }` under `helm` in `cdk.json`).

**Usage:**

```bash
gco jobs submit-sqs examples/kubeflow-trainjob.yaml --region us-east-1
gco jobs logs kubeflow-trainjob-example -r us-east-1          # rank 0
gco jobs logs kubeflow-trainjob-example -r us-east-1 --node 1 # rank 1
```

**Gang scheduling (optional):** add the label `kueue.x-k8s.io/queue-name: gco-default` to admit the whole gang through the platform's Kueue queue at once; unlabeled TrainJobs run immediately.

**Demonstrates:** TrainJob API, runtime blueprints, torchrun rendezvous via injected `PET_*` env, verified multi-node all-reduce, TrainJob-aware CLI lifecycle.

**When to use:** Multi-node training without hand-writing JobSets or per-framework CRDs; the on-ramp to distributed PyTorch on GCO.

---

### Kueue Job Queueing

**File:** `kueue-job.yaml`

Demonstrates job queueing with resource quotas and fair-sharing.
Creates ClusterQueue, LocalQueue, ResourceFlavors, and sample CPU + GPU jobs.
Jobs are queued and scheduled based on available cluster resources.

**Usage:**

```bash
kubectl apply -f examples/kueue-job.yaml
kubectl get clusterqueue
kubectl get localqueue -n gco-jobs
kubectl get workloads -n gco-jobs
```

**Requirements:** Kueue (enabled by default). See [Kueue docs](../docs/KUEUE.md).

**When to use:** Multi-tenant clusters with resource quotas, fair-sharing between teams, priority-based job scheduling.

---

### Mission Semantic-Progress Judge

**File:** `mission-semantic-progress-criteria.json`

Drives a [Mission](../docs/MISSION.md) with an **LLM-as-judge** progress signal instead of a metric scraped from a file.
The read-only `metrics_semantic_progress` tool scores how close a session is to satisfying its directive against a fixed, versioned rubric, then emits that score in the canonical `{"metrics": {"progress_score": <number>}}` shape Mission's Observe phase merges.
A plain `metric_threshold` criterion then reads `metrics.progress_score` by dot-path with no special handling — the comparison is byte-for-byte the same one the engine performs on any numeric metric.

The score is a finite float in the closed range `[0.0, 1.0]` (`0.0` = no progress toward the directive, `1.0` = directive fully satisfied).
All non-determinism is confined to the single LLM call inside the tool — exactly like a [CloudWatch](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/WhatIsCloudWatch.html) read varying between calls — while the criterion comparison over the score stays fully deterministic.

- `mission-semantic-progress-criteria.json` is a one-criterion [Criteria File](../docs/MISSION.md#criteria-file-schema) asserting `metrics.progress_score >= 0.8`.

**Prerequisites:**

- `GCO_ENABLE_SEMANTIC_PROGRESS=true` (or the umbrella `GCO_ENABLE_ALL_TOOLS=true`) — the judge tool is **gated default-off** because each invocation incurs an LLM call (a [Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/what-is-bedrock.html) cost on the CLI path), so it only appears once an operator deliberately opts in.
- `GCO_ENABLE_MISSION=true` (or the umbrella `GCO_ENABLE_ALL_TOOLS=true`) to run any Mission CLI subcommand.

**Usage:**

```bash
export GCO_ENABLE_MISSION=true
export GCO_ENABLE_SEMANTIC_PROGRESS=true

# Drive a Mission whose completion is judged semantically against the directive.
gco mission start --run \
  --directive "Stand up a healthy vLLM inference endpoint serving opt-125m." \
  --criteria-file examples/mission-semantic-progress-criteria.json \
  --max-iterations 10 --max-wall-clock 3600 \
  --tool-allowlist metrics_semantic_progress
```

The Mission loop calls `metrics_semantic_progress` each iteration with these arguments:

```json
{
  "directive": "Stand up a healthy vLLM inference endpoint serving opt-125m.",
  "recent_context": "Iteration 3: deployment created; 1/1 replicas ready; /health returns 200."
}
```

`recent_context` is optional — when omitted the judge scores from the directive alone.
Pass a `metric_trend` criterion on the same `metrics.progress_score` dot-path instead to require the score to climb across iterations rather than clear a fixed bar.

**When to use:** Goal-directed runs where "done" is a semantic judgement of the directive rather than a single number a tool can scrape — provisioning workflows, multi-step setups, or any objective where progress is easier to describe than to measure directly.

---

### Mission Training-Loss Observation

**Files:** `mission-training-loss-criteria.json`, `megatrain-trainer-state.json`

Ties a training job to a [Mission](../docs/MISSION.md) `metric_threshold` criterion so the goal-directed loop can watch training loss fall without any scripting.
Hugging Face `Trainer`-based jobs (including anything built on `transformers.Trainer`) write a `trainer_state.json` under their checkpoint output directory on shared EFS; its `log_history` is a list of per-step records carrying `loss`, `eval_loss`, `step`, and `epoch`.
The read-only `metrics_from_shared_storage_file` tool reads that file with `format=hf_trainer_state`, collects the `loss` field across every `log_history` entry, and reduces the sequence to a single number via an aggregation mode — `min` for "best loss so far", or `last` for "current loss".
The result lands in the canonical `{"metrics": {"loss": <number>}}` shape that Mission's Observe phase merges, so the `metrics.loss` dot-path in the criterion resolves directly.

- `megatrain-trainer-state.json` is a small representative sample of the standard Hugging Face `trainer_state.json` artifact (five training steps plus one eval record) so you can try the reader against a concrete file.
- `mission-training-loss-criteria.json` is a one-criterion [Criteria File](../docs/MISSION.md#criteria-file-schema) asserting `metrics.loss <= 1.5`.

**Prerequisites:** `GCO_ENABLE_MISSION=true` (or the umbrella `GCO_ENABLE_ALL_TOOLS=true`).
A training job built on the Hugging Face `Trainer` must have run and written its `trainer_state.json` to shared storage (any of the training examples above adapted to save checkpoints under `/mnt/gco/<your-job>/checkpoints` works).

**Usage:**

```bash
export GCO_ENABLE_MISSION=true

# Drive a Mission that observes the best training loss so far.
gco mission start --run \
  --directive "Drive SFT training loss to 1.5 or below." \
  --criteria-file examples/mission-training-loss-criteria.json \
  --max-iterations 10 --max-wall-clock 3600 \
  --tool-allowlist metrics_from_shared_storage_file
```

The Mission loop calls `metrics_from_shared_storage_file` each iteration with these arguments (adjust `path` to your job's checkpoint directory):

```json
{
  "path": "/mnt/gco/your-training-job/checkpoints/trainer_state.json",
  "region": "us-east-1",
  "field": "loss",
  "format": "hf_trainer_state",
  "aggregation": "min"
}
```

Switch `aggregation` to `last` to track the current step's loss instead of the best-so-far. To observe the held-out metric instead, set `field` to `eval_loss`.

**When to use:** Goal-directed training runs where a `metric_threshold` criterion should observe a metric a HF Trainer persisted (loss, eval loss, perplexity) without writing a custom log-scraping tool.

---

### MLflow Tracking Job

**File:** `mlflow-tracking-job.yaml`

Logs a tiny training run (params plus a loss curve) to the in-cluster MLflow tracking server over verified HTTPS (`https://mlflow-tls.monitoring.svc.cluster.local:5443`), then reads the run back through the API and asserts every logged value round-tripped — proving the tracking pipeline end to end rather than trusting acknowledged writes.
The client verifies the server against the cluster's internal CA, which it mounts from the `gco-internal-ca` ConfigMap that trust-manager publishes in `gco-jobs` (`MLFLOW_TRACKING_SERVER_CERT_PATH`).
The pod opts into egress to the tracking server's HTTPS port with the `gco.io/mlflow-client: "true"` label (the `gco-jobs` namespace is otherwise egress-isolated).

The tracking server ships with the observability bundle: run metadata persists on its gp3 volume, and run artifacts land in the cluster-shared S3 bucket under `mlflow-artifacts/<region>/` via the server's own IAM role.
This example logs metrics and params only, so the client needs no AWS credentials.

**Prerequisites:** `cluster_observability.enabled` and `cluster_observability.mlflow.enabled` in `cdk.json` — both are the defaults.

**Usage:**

```bash
gco jobs submit-direct examples/mlflow-tracking-job.yaml -r us-east-1
gco monitoring open --service mlflow   # browse the logged run at http://localhost:5000
```

**Demonstrates:** MLflow client-to-server tracking over verified in-cluster HTTPS, the published CA bundle, params/metrics logging, read-back verification, opt-in NetworkPolicy egress labels.

**When to use:** Track experiments from any training job on the cluster; verify the tracking stack before wiring real training code to it.

---

### Model Download Job

**File:** `model-download-job.yaml`

Pre-downloads model weights from Hugging Face to the `gco-jobs` shared EFS volume (`gco-shared-storage`, mounted at `/mnt/gco`), where every job that mounts it can read them.
Downloads `Qwen/Qwen2.5-0.5B-Instruct` by default (safetensors only) — change the `MODEL_ID` env var for other models.
For gated models (Llama, Mistral), uncomment the `HF_TOKEN` env var.

**Usage:**

```bash
kubectl apply -f examples/model-download-job.yaml
# After completion, jobs in gco-jobs read the weights from /mnt/gco/models/Qwen2.5-0.5B-Instruct
```

Inference endpoints don't see this volume: `gco-inference` has its own EFS volume, because each PVC gets its own access point.
To serve weights from an endpoint, upload them to the model registry and let each Region's init container sync them:

```bash
gco models upload ./Qwen2.5-0.5B-Instruct --name qwen-0-5b
gco inference deploy my-model -i vllm/vllm-openai:v0.35.0 \
  --model-source $(gco models uri qwen-0-5b) -e MODEL=/models/my-model
```

**When to use:** Pre-caching model weights for training and batch jobs, so each pod doesn't download them again.

---

### Multi-GPU Distributed Training

**File:** `multi-gpu-training.yaml`

Distributed training across multiple GPUs using PyTorch DistributedDataParallel (DDP).
Creates indexed pods with a headless service for DNS-based peer discovery.
The pods select one-GPU amd64 nodes (`kubernetes.io/arch: amd64`): the `pytorch/pytorch` CUDA image is linux/amd64 only, and a one-GPU selector alone also matches the arm64 g5g pool.

**Usage:**

```bash
kubectl apply -f examples/multi-gpu-training.yaml
kubectl get pods -n gco-jobs -l job-name=pytorch-ddp-training
kubectl logs -f job/pytorch-ddp-training -n gco-jobs
```

**Requirements:** GPU nodes available. EKS Auto Mode nodes ship the NVIDIA driver and device plugin, so there is nothing to install for the GPUs.

**When to use:** Multi-node distributed training, PyTorch DDP workloads, scaling training across GPUs.

---

### Nitro Sandbox Job

**File:** `nitro-sandbox-job.yaml`

A CPU Job whose pod runs inside its own [AWS Nitro Sandbox](../docs/NITRO_SANDBOXES.md), a lightweight VM with its own kernel, isolated from the node and from other pods.
The pod prints its machine, kernel and disks, and fails unless its disks are virtio-blk devices, which a pod sees only inside a sandbox.
It is queued through the `gco-default` Kueue queue.

**Usage:**

```bash
gco jobs submit examples/nitro-sandbox-job.yaml --region us-east-1
gco jobs logs nitro-sandbox-job -r us-east-1
# Any CPU manifest, unedited:
gco jobs submit examples/simple-job.yaml --region us-east-1 --sandbox isolated
```

**Requirements:** EKS 1.36 or later (`cdk.json` `kubernetes_version`) in a Region where EKS offers Nitro Sandboxes. CPU only: GCO rejects a sandboxed pod that requests a GPU, Neuron device or EFA.

**When to use:** Running untrusted code, such as code an AI agent wrote or a tenant's container, where a container escape must not reach the node.

---

### Ray Cluster

**File:** `ray-cluster.yaml`

Creates a Ray cluster for distributed computing — training, hyperparameter tuning, and model serving. Includes a head node and auto-scaling CPU worker group (1–5 replicas).

**Usage:**

```bash
kubectl apply -f examples/ray-cluster.yaml
kubectl get raycluster -n gco-jobs
# Port-forward to Ray dashboard:
kubectl port-forward svc/ray-cluster-head-svc 8265:8265 -n gco-jobs
# Submit a Ray job (a Ray 2.61 or newer client must match the cluster's disabled auth mode):
RAY_AUTH_MODE=disabled ray job submit --address http://localhost:8265 -- python -c "import ray; ray.init(); print(ray.cluster_resources())"
```

**Requirements:** KubeRay operator (enabled by default). See [KubeRay docs](../docs/KUBERAY.md).

**When to use:** Distributed training, hyperparameter tuning, Ray Serve for model serving, any workload using the Ray framework.

---

### Simple Job

**File:** `simple-job.yaml`

A basic Kubernetes Job that runs a simple command and completes. Start here to verify your cluster is working.

**Usage:**

```bash
gco jobs submit-sqs examples/simple-job.yaml --region us-east-1
# or directly:
kubectl apply -f examples/simple-job.yaml
kubectl logs job/hello-gco
```

**When to use:** Testing cluster connectivity, running one-off tasks, batch processing.

---

### Slurm Cluster Job

**File:** `slurm-cluster-job.yaml`

A self-contained Kubernetes Job that submits a batch job to the Slurm cluster through slurmrestd (authenticating with the operator-minted client token), waits for it to complete on an autoscaled worker, and checks its accounting record; it exits non-zero on any failed step.
From outside the cluster use `gco slurm submit SCRIPT -r REGION` instead.

**Usage:**

```bash
kubectl apply -f examples/slurm-cluster-job.yaml
kubectl logs job/slurm-test -n gco-jobs -f
```

**Requirements:** Slurm enabled (`cdk.json`: `"helm": { "slurm": { "enabled": true } }`, or `gco stacks deploy-all --enable slurm`); the default `cpu` partition scales from zero, so the first job waits two to four minutes for a worker.
See [Slurm docs](../docs/SLURM_OPERATOR.md).

**When to use:** HPC workloads needing Slurm's deterministic scheduling, teams migrating from on-premises Slurm clusters.

---

### SQS Job Submission

**File:** `sqs-job-submission.yaml`

Demonstrates the recommended SQS-based submission path.
Contains two example jobs (CPU and GPU) that you submit via the SQS queue.
The built-in KEDA consumer automatically picks up messages and applies manifests to the cluster.

**Usage:**

```bash
gco jobs submit-sqs examples/sqs-job-submission.yaml --region us-east-1
gco jobs submit-sqs examples/sqs-job-submission.yaml --auto-region
gco jobs submit-sqs examples/sqs-job-submission.yaml --priority 10
```

**Why SQS:** Decoupled (returns immediately), fault-tolerant (DLQ after 3 retries), auto-scaling (KEDA scales consumers based on queue depth), priority support.

---

### Trainium Job

**File:** `trainium-job.yaml`

Runs on an AWS Trainium instance using the Neuron SDK. Trainium is a purpose-built ML accelerator designed by AWS, offering lower cost than GPU instances for training workloads.

**Usage:**

```bash
gco jobs submit examples/trainium-job.yaml --region us-east-1
gco jobs logs trainium-test -r us-east-1
```

**Requirements:** Neuron device plugin (installed by default), Neuron nodepool (applied by default), container images built with the Neuron SDK (not CUDA).

**When to use:** Cost-optimized model training, distributed training with EFA on trn1.32xlarge, trn2.48xlarge or trn3.48xlarge.

---

### Valkey Cache Job

**File:** `valkey-cache-job.yaml`

Connects to the regional Valkey Serverless cache for K/V caching, session state, or feature stores.
The Valkey endpoint is injected automatically via the `gco-valkey` ConfigMap — the same manifest works in any region.

**Prerequisites:** Enable Valkey in `cdk.json`: `"valkey": { "enabled": true }` and redeploy.

**Usage:**

```bash
gco jobs submit-direct examples/valkey-cache-job.yaml -r us-east-1
```

**Demonstrates:** Prompt caching, feature embedding storage, session state management, TTL-based expiry.

**When to use:** LLM prompt caching, feature stores, session state, any workload needing low-latency key-value access.

---

### Vector Store Search Job

**File:** `vector-store-search-job.yaml`

Read-only semantic search against the built-in DynamoDB vector store: embeds a query with the same Bedrock model and width the corpus was built with (both read from the `gco-vector-store` ConfigMap — vectors from any other model or width are not comparable), calls the DynamoDB `SearchVectors` API against the cluster's local global-table replica, and asserts at least one hit.
The job never writes: ingest is an operator action.

**Prerequisites:** enable the vector store in `cdk.json` (`"vector_store": { "enabled": true }`), redeploy, and ingest a corpus — `gco vector ingest --demo --wait` loads the bundled demo corpus and blocks until the index answers queries.

**Usage:**

```bash
gco vector ingest --demo --wait   # once, to have something to find
gco jobs submit-direct examples/vector-store-search-job.yaml -r us-east-1
```

**Demonstrates:** ConfigMap-driven embedding contract, Bedrock query embedding, `SearchVectors` against the local replica, IRSA credentials, self-asserting search results.

**When to use:** RAG retrieval or semantic search from workloads, anywhere in any deployment region, without running your own vector database.

---

### Volcano Gang Scheduling

**File:** `volcano-gang-job.yaml`

Demonstrates gang scheduling for distributed training — all pods must be scheduled together or none at all. Creates a master + 2 workers with automatic restart policies.

**Usage:**

```bash
kubectl apply -f examples/volcano-gang-job.yaml
kubectl get vcjob -n gco-jobs
kubectl get pods -n gco-jobs -l volcano.sh/job-name=distributed-training
```

**Requirements:** Volcano (enabled by default). See [Volcano docs](../docs/VOLCANO.md).

**When to use:** Distributed training requiring all workers to start simultaneously, jobs with master-worker topology.

---

### YuniKorn Hierarchical Queues

**File:** `yunikorn-job.yaml`

Demonstrates Apache YuniKorn's app-aware scheduling with hierarchical queues, gang scheduling, and GPU queue placement.

**Usage:**

```bash
kubectl apply -f examples/yunikorn-job.yaml
kubectl get pods -n gco-jobs -l app=yunikorn-demo -w
# Access the YuniKorn web UI:
kubectl port-forward svc/yunikorn-service -n yunikorn 9889:9889
```

**Requirements:** YuniKorn (opt-in — enable in `cdk.json`: `"helm": { "yunikorn": { "enabled": true } }`). See [YuniKorn docs](../docs/YUNIKORN.md).

**When to use:** Multi-tenant clusters with competing teams, hierarchical resource quota management, fair-sharing with preemption.

For a detailed comparison of all schedulers, see the [Schedulers Overview](../docs/SCHEDULERS.md).

---

## Customizing Examples

### Changing Resource Requests/Limits

Edit the `resources` section:

```yaml
resources:
  requests:
    cpu: "500m"      # Increase CPU request
    memory: "256Mi"  # Increase memory request
  limits:
    cpu: "1000m"     # Increase CPU limit
    memory: "1Gi"    # Increase memory limit
```

### Changing Replica Count

Edit the `replicas` field in Deployments:

```yaml
spec:
  replicas: 5  # Increase from 3 to 5
```

### Adding Environment Variables

Add to the container spec:

```yaml
containers:
- name: my-app
  image: my-image
  env:
  - name: MY_VAR
    value: "my-value"
  - name: CLUSTER_NAME
    value: "gco-us-east-1"
```

### Using ConfigMaps and Secrets

```yaml
# Create ConfigMap
apiVersion: v1
kind: ConfigMap
metadata:
  name: app-config
data:
  config.json: |
    {"key": "value"}

---
# Use in Pod
containers:
- name: my-app
  volumeMounts:
  - name: config
    mountPath: /etc/config
volumes:
- name: config
  configMap:
    name: app-config
```

## Best Practices

### 1. Always Set Resource Limits

```yaml
resources:
  requests:
    cpu: "100m"
    memory: "128Mi"
  limits:
    cpu: "500m"
    memory: "512Mi"
```

This helps Kubernetes schedule pods efficiently and prevents resource exhaustion.

### 2. Use Security Contexts

```yaml
securityContext:
  allowPrivilegeEscalation: false
  runAsNonRoot: true
  runAsUser: 1000
  capabilities:
    drop: ["ALL"]
```

This follows security best practices and reduces attack surface.

### 3. Add Labels

```yaml
metadata:
  labels:
    app: my-app
    version: v1.0
    environment: production
```

Labels help with organization, selection, and monitoring.

### 4. Use Namespaces

```yaml
metadata:
  namespace: my-namespace
```

Namespaces provide isolation and organization.

### 5. Set Restart Policies

For Jobs:

```yaml
spec:
  template:
    spec:
      restartPolicy: Never  # or OnFailure
```

For Deployments:

```yaml
spec:
  template:
    spec:
      restartPolicy: Always  # default
```

### 6. Prevent Node Consolidation for Long-Running Jobs

[EKS Auto Mode](https://docs.aws.amazon.com/eks/latest/userguide/automode.html) (Karpenter) may consolidate underutilized nodes, which evicts running pods.
For training jobs or other long-running workloads that should not be interrupted, add the `karpenter.sh/do-not-disrupt` annotation to the pod template:

```yaml
spec:
  template:
    metadata:
      annotations:
        karpenter.sh/do-not-disrupt: "true"
```

This tells the autoscaler to leave the node alone until the pod completes. Remove the annotation or omit it for short-lived jobs where eviction and retry is acceptable.

## Troubleshooting

### "Resource limits exceed maximum allowed values"

The GCO API checks the total resource requests of each submitted manifest against `job_validation_policy.resource_quotas`: by default 384 vCPU, 4096Gi of memory and 16 GPUs, two full accelerator nodes.
`gco jobs policy -r <region>` shows what a Region enforces.
If your job needs more, raise the caps in `cdk.json`.
A cap may not exceed the `gco-jobs` namespace ResourceQuota (`resource_quota.max_cpu`, `max_memory` and `max_gpu`, by default 400, 4096Gi and 32) or fall below the per-container limit (`resource_quota.container_max_*`, by default 192, 2048Gi and 8), and the synth stops on a value that breaks either rule, so raise `resource_quota` with them:

```json
{
  "job_validation_policy": {
    "resource_quotas": {
      "max_cpu_per_manifest": "768",
      "max_memory_per_manifest": "8192Gi",
      "max_gpu_per_manifest": 32
    }
  },
  "resource_quota": {
    "max_cpu": "800",
    "max_memory": "8192Gi",
    "max_gpu": "32"
  }
}
```

Keys you leave out keep their defaults. Then redeploy: `gco stacks deploy-all -y`

`job_validation_policy` is authoritative for both submission paths: the REST manifest processor and SQS queue processor enforce the same limits, namespace/kind allowlists, image policy, and security controls.

## Testing Your Manifests

### Changing an example in this directory?

Every example here is covered by [example-job validation](../docs/EXAMPLE_VALIDATION.md):

```bash
# Minimum bar for ANY change (seconds, offline; CI runs the same checks):
gco examples validate --static-only

# Required when you changed an example's BEHAVIOR — live-run just that example:
gco examples validate --examples <name> \
  --expected-account <ACCOUNT_ID> \
  --i-understand-this-deploys-and-destroys-infrastructure \
  --confirm-kms-key-deletion
```

Adding or removing an example also requires a spec entry in
`scripts/example_job_validation/specs.py` and a catalog entry in
`gco_mcp/resources/docs.py` — CI enforces three-way symmetry between this
directory, the spec registry, and the catalog.

### Dry Run

Test without actually creating resources:

```bash
kubectl apply -f <MANIFEST_FILE> --dry-run=client
```

### Validate

Check for syntax errors:

```bash
kubectl apply -f <MANIFEST_FILE> --validate=true --dry-run=server
```

Replace `<MANIFEST_FILE>` with the path to the manifest you want to test (for example `examples/simple-job.yaml`).

### Check Status

After applying:

```bash
# Check pods
kubectl get pods -w

# Check events
kubectl get events --sort-by='.lastTimestamp'

# Describe resource
kubectl describe pod <POD_NAME>
```

Replace `<POD_NAME>` with the name of the pod to inspect (from `kubectl get pods`).

## Cleaning Up

Delete resources created by examples:

```bash
# Delete specific resource
kubectl delete -f examples/simple-job.yaml

# Delete all jobs
kubectl delete jobs --all

# Delete all resources in a namespace
kubectl delete all --all -n default
```

## Additional Resources

- [GCO Documentation](../docs/README.md) — Full documentation index
- [Inference Serving Guide](../docs/INFERENCE.md) — Deploy and manage inference endpoints
- [Schedulers Overview](../docs/SCHEDULERS.md) — Compare all supported schedulers
- [Customization Guide](../docs/CUSTOMIZATION.md) — Enable features like FSx, Valkey, Aurora
- [CLI Reference](../docs/CLI.md) — Complete `gco` command reference
- [Troubleshooting Guide](../docs/TROUBLESHOOTING.md) — Common issues and solutions
- [Kubernetes Documentation](https://kubernetes.io/docs/)

---

**Need help?** Check the [Troubleshooting Guide](../docs/TROUBLESHOOTING.md) or connect the [MCP server](../gco_mcp/) to your IDE and ask in natural language.
