# MCP Tools

MCP tool definitions — one file per domain. Each module registers tools against the shared FastMCP server instance via `@mcp.tool()` decorators.

## Table of Contents

- [Files](#files)
- [Tool Reference](#tool-reference)
- [How Tools Work](#how-tools-work)
- [Adding a New Tool](#adding-a-new-tool)

## Files

Counts are tools registered per module; tools gated behind a feature flag only
appear when that flag (or the umbrella `GCO_ENABLE_ALL_TOOLS`) is set. At
default registration the server exposes 159 tools; with every flag enabled the
ceiling is 221. See [Feature Flags](../README.md#feature-flags) for the
flag-to-tool mapping. These numbers, the Tools column below and the counts the
top-level README, the quick start and the server README quote are written by
`python scripts/generate_doc_indexes.py --write mcp-counts`; the rest of the
table is hand-written.

| File | Tools | Description |
|------|-------|-------------|
| `analytics.py` | 8 | `analytics_doctor`, `analytics_status`, `analytics_login_url`, `analytics_users_list`, `enable_analytics`, `disable_analytics`, `analytics_user_add`, `analytics_user_remove` (gated) |
| `capacity.py` | 22 | `check_capacity`, `instance_info`, `recommend_capacity`, `capacity_status`, `recommend_region`, `stay_or_move`, `spot_prices`, `ai_recommend`, `list_reservations`, `reservation_check`, `find_capacity_blocks`, `find_capacity_reservations`, `find_training_plans`, `list_training_plans`, `capacity_history_show`, `capacity_history_stats`, `capacity_history_patterns`, `capacity_predict`, `reserve_capacity` (gated), `create_reservation` (gated), `cancel_reservation` (gated), `runai_capacity` (gated) |
| `cluster.py` | 1 | `cluster_tunnel_command` |
| `config.py` | 1 | `config_get` |
| `costs.py` | 14 | `cost_summary`, `cost_by_region`, `cost_trend`, `cost_forecast`, `cost_workloads`, `cost_allocation_status`, `cost_allocation_activate`, `cost_k8s_namespaces`, `cost_k8s_regions`, `cost_k8s_trend`, `cost_k8s_top`, `cost_report_status`, `cost_report_list`, `cost_report_generate` |
| `crossplane.py` | 1 | `crossplane_status` (the self-managed Crossplane + Crossview, read-only) |
| `dag.py` | 2 | `dag_validate`, `dag_run` |
| `deps.py` | 1 | `deps_scan` (dependency update scan + NodePool registry freshness) |
| `docs.py` | 1 | `find_docs` (documentation discovery) |
| `examples.py` | 1 | `find_examples` (example-manifest discovery) |
| `gitops.py` | 1 | `gitops_status` (the self-managed Argo CD, read-only) |
| `images.py` | 20 | `images_list`, `images_tags`, `images_describe`, `images_uri`, `images_replication_get`, `images_replication_status`, `images_orphans`, `images_mirror_plan`, `images_mirror_status`, `images_init`, `images_lifecycle_get`, `images_lifecycle_set`, `images_replication_sync`, `images_build` (gated), `images_push` (gated), `images_mirror` (gated), `images_delete_tag` (gated), `images_delete_repo` (gated), `images_cleanup` (gated), `images_prune` (gated) |
| `inference.py` | 22 | `deploy_inference`, `list_inference_endpoints`, `inference_status`, `scale_inference`, `update_inference_image`, `stop_inference`, `start_inference`, `add_inference_region`, `remove_inference_region`, `delete_inference` (gated), `canary_deploy`, `promote_canary`, `rollback_canary`, `invoke_inference`, `chat_inference`, `inference_health`, `list_endpoint_models`, `deploy_disaggregated_inference`, `set_mooncake_topology`, `configure_mooncake_store`, `mooncake_topology_status`, `populate_kv_cache` (gated by `GCO_ENABLE_MODEL_UPLOAD`) |
| `jobs.py` | 15 | `list_jobs`, `submit_job_sqs`, `submit_job_api`, `get_job`, `get_job_logs`, `get_job_events`, `get_job_pods`, `get_pod_logs`, `get_job_metrics`, `retry_job`, `delete_job` (gated), `cluster_health`, `queue_status`, `get_job_validation_policy`, `check_job_policy` |
| `metrics.py` | 4 | `metrics_cloudwatch_get`, `metrics_from_job_logs`, `metrics_from_shared_storage_file` (default-on); `metrics_from_local_file` (gated by `GCO_ENABLE_LOCAL_METRICS`, default-off) — all `safe` |
| `mission.py` | 10 | `mission_start`, `mission_status`, `mission_iterate`, `mission_checkpoint`, `mission_complete`, `mission_abort`, `mission_resume`, `mission_history`, `mission_list`, `mission_memory_search` — all gated by `GCO_ENABLE_MISSION` |
| `models.py` | 4 | `list_models`, `get_model_uri`, `models_upload` (gated), `delete_model` (gated) |
| `monitoring.py` | 6 | `monitoring_status`, `monitoring_users_list`, `enable_monitoring`, `disable_monitoring`, `monitoring_user_add`, `monitoring_user_remove` (gated) |
| `nodepools.py` | 5 | `nodepools_list`, `nodepools_describe`, `nodepools_create_odcr`, `nodepools_create_capacity_block`, `delete_nodepool` (gated) |
| `queue.py` | 5 | `queue_list`, `queue_get`, `queue_stats`, `queue_submit`, `cancel_queue_job` (gated) |
| `quotas.py` | 4 | `quotas_list`, `quotas_search`, `quotas_history` (Service Quotas reads), `request_quota_increase` (gated by `GCO_ENABLE_QUOTA_REQUESTS`) |
| `semantic_progress.py` | 1 | `metrics_semantic_progress` (gated by `GCO_ENABLE_SEMANTIC_PROGRESS`, default-off) — `safe` LLM-as-judge progress score |
| `slurm.py` | 9 | `slurm_backends`, `slurm_status`, `slurm_partitions`, `slurm_nodes`, `slurm_queue`, `slurm_job`, `slurm_accounting`, `slurm_submit`, `slurm_cancel` (gated) |
| `stacks.py` | 36 | `list_stacks`, `stack_status`, `setup_cluster_access`, `fsx_status`, `stack_diff`, `stack_outputs`, `stack_synth`, `addons_status`, `valkey_status`, `aurora_status`, `eks_capabilities_status`, `hyperpod_status`, `hyperpod_preflight`, `enable_fsx`, `disable_fsx`, `enable_valkey`, `disable_valkey`, `enable_aurora`, `disable_aurora`, `addons_install` (gated), `deploy_stack` (gated), `deploy_all` (gated), `bootstrap_cdk` (gated), `destroy_stack` (gated), `destroy_all` (gated), `list_deployment_regions` (gated), `add_deployment_region` (gated), `remove_deployment_region` (gated), `set_deployment_region` (gated), `set_eks_endpoint_access` (gated), `set_mission_default_model` (gated), `set_capacity_advisor_default_model` (gated), `set_claude_code_default_model` (gated), `set_codex_default_model` (gated), `set_codex_reasoning_effort` (gated), `set_opencode_default_model` (gated) |
| `status.py` | 1 | `fleet_status` |
| `storage.py` | 8 | `list_storage_contents`, `list_file_systems`, `list_storage_buckets`, `s3_inventory`, `files_get`, `files_access_points`, `upload_to_regional_bucket` (gated by `GCO_ENABLE_MODEL_UPLOAD`), `sync_storage_bucket` (gated by `GCO_ENABLE_LOCAL_STORAGE_SYNC`) |
| `swarm.py` | 6 | `swarm_start`, `swarm_iterate`, `swarm_status`, `swarm_abort`, `swarm_list`, `swarm_plan` — all gated by `GCO_ENABLE_SWARM`; the in-process supervisor tools (`mission_spawn`, `children_status`, `child_abort`) are deliberately not MCP tools |
| `tasks.py` | 3 | `task_status`, `task_tail` (read-only observability), `task_prune` (gated local cleanup) |
| `templates.py` | 5 | `templates_list`, `templates_get`, `templates_create`, `templates_run`, `delete_template` (gated) |
| `webhooks.py` | 4 | `webhooks_list`, `webhooks_get`, `webhooks_create`, `delete_webhook` (gated) |

## Tool Reference

Every registered MCP tool, grouped by module, with a one-line description from the tool docstring.
Tools marked `(gated)` in the [Files](#files) table register only when their feature flag (or the umbrella `GCO_ENABLE_ALL_TOOLS`) is set; this reference lists the full set.
`tests/test_docs_coverage.py` fails if a registered tool is missing from this section.

### `analytics.py`

| Tool | Description |
|------|-------------|
| `analytics_doctor` | `gco analytics doctor` — run analytics environment health checks. |
| `analytics_login_url` | `gco analytics studio login` — get a [SageMaker](https://docs.aws.amazon.com/sagemaker/latest/dg/whatis.html) Studio presigned login URL. |
| `analytics_status` | `gco analytics status` — show the analytics environment configuration. |
| `analytics_user_add` | `gco analytics users add` — create a [Cognito](https://docs.aws.amazon.com/cognito/latest/developerguide/what-is-amazon-cognito.html) user in the analytics pool. |
| `analytics_user_remove` | `gco analytics users remove` — delete a Cognito user from the analytics user pool. |
| `analytics_users_list` | `gco analytics users list` — list Cognito users in the analytics user pool. |
| `disable_analytics` | `gco analytics disable` — flip the analytics environment off in cdk.json. |
| `enable_analytics` | `gco analytics enable` — flip the analytics environment on in cdk.json. |

### `capacity.py`

| Tool | Description |
|------|-------------|
| `ai_recommend` | Get AI-powered capacity recommendation using Amazon Bedrock. |
| `cancel_reservation` | Cancel an [On-Demand Capacity Reservation](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-capacity-reservations.html), releasing its capacity (gated by `GCO_ENABLE_DESTRUCTIVE_OPERATIONS`). |
| `capacity_history_patterns` | Show a day-of-week by hour heatmap of average spot placement scores. |
| `capacity_history_show` | Show the recorded capacity time-series for an instance type in a region. |
| `capacity_history_stats` | Show p25/p50/p75/min/max/stddev per capacity metric over a time window. |
| `capacity_predict` | Predict the best time to acquire capacity from historical patterns ([Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/what-is-bedrock.html)). |
| `capacity_status` | View capacity status across all deployed regions. |
| `capacity_supportability` | Read exact-amount EC2 Capacity Manager supportability from the optional collector's local snapshot (read-only, never calls Capacity Manager; gated by `GCO_ENABLE_SUPPORTABILITY` because AWS restricts third-party sharing of scores). |
| `check_capacity` | Check spot and on-demand capacity for a specific instance type. |
| `create_reservation` | Create a new On-Demand Capacity Reservation (ODCR) (gated by `GCO_ENABLE_CAPACITY_PURCHASE`). |
| `find_capacity_blocks` | Find [EC2](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/concepts.html) [Capacity Blocks](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-capacity-blocks.html) across regions x durations x a start-date window in one consolidated, ranked, de-duplicated report. |
| `find_capacity_reservations` | Find existing ODCRs across regions in one parallel, ranked, priced report. |
| `find_training_plans` | `gco capacity find-training-plans` — find [SageMaker Training Plan](https://docs.aws.amazon.com/sagemaker/latest/dg/reserve-capacity-with-training-plans.html) offerings (the reserved capacity a [HyperPod](../../docs/HYPERPOD.md) instance group launches into) across regions, ranked cheapest per instance-hour first; never purchases. |
| `instance_info` | Describe an EC2 instance type's compute characteristics, resolved live from `ec2:DescribeInstanceTypes` on every call (no checked-in specification table): vCPUs/cores/threads, memory, every accelerator class with per-model counts and memory, EFA and network limits, local NVMe and EBS, purchase options, platform capabilities. Carries no pricing. |
| `list_reservations` | List On-Demand Capacity Reservations (ODCRs) across regions. |
| `list_training_plans` | `gco capacity training-plans` — the SageMaker Training Plans the account holds, with their reserved capacity, windows and ARNs. |
| `recommend_capacity` | Recommend spot or on-demand capacity for a workload. |
| `recommend_region` | Get optimal region recommendation based on capacity; `backend` (`eks`, `hyperpod`, `pcs`) ranks only the Regions running that backend on its own capacity; `data` (S3 URIs), `datasets` and `data_size_gb` add what each Region would pay to pull the job's input data. |
| `reservation_check` | Check ODCR and Capacity Block availability (multi-region, date-window, duration in hours or days). |
| `reserve_capacity` | Purchase a Capacity Block offering by its ID. |
| `runai_capacity` | Read GPU capacity from the NVIDIA Run:ai control plane configured on the MCP host (read-only, outside the AWS Region ranking; gated by `GCO_ENABLE_RUNAI_CAPACITY`, no URL or credential argument). |
| `spot_prices` | Get current spot prices and their history for an instance type, per zone. |
| `stay_or_move` | `gco capacity stay-or-move` — compare waiting for capacity where a job's data is with moving the data: each Region's moving, compute and waiting cost, the break-even wait, and `stay` or `move` when the wait is known; read-only. |

### `cluster.py`

| Tool | Description |
|------|-------------|
| `cluster_tunnel_command` | `gco cluster tunnel --print` — return the connection plan (the `aws ssm start-session` tunnel command + `kubectl` flags) for reaching a cluster's private EKS API endpoint. Read-only; does not open a tunnel. |

### `config.py`

| Tool | Description |
|------|-------------|
| `config_get` | `gco config-cmd get` — read a CLI configuration value. |

### `costs.py`

| Tool | Description |
|------|-------------|
| `cost_allocation_activate` | `gco costs allocation activate` — activate cost allocation tag keys (reversible billing toggle). |
| `cost_allocation_status` | `gco costs allocation status` — activation status of GCO's cost allocation tag keys. |
| `cost_by_region` | Get cost breakdown by AWS region. |
| `cost_forecast` | Forecast GCO costs for the next N days. |
| `cost_k8s_namespaces` | `gco costs k8s namespaces` — Kubernetes cost by namespace across regions (Athena/OpenCost). |
| `cost_k8s_regions` | `gco costs k8s regions` — Kubernetes allocation cost by deployment region. |
| `cost_k8s_top` | `gco costs k8s top` — top-N Kubernetes spenders by namespace, region, or cluster. |
| `cost_k8s_trend` | `gco costs k8s trend` — Kubernetes cost over time (daily or hourly buckets). |
| `cost_report_generate` | `gco costs report generate` — generate an ad-hoc OpenCost allocation report. |
| `cost_report_list` | `gco costs report list` — list recent cost report objects in the report bucket. |
| `cost_report_status` | `gco costs report status` — cost monitoring health, including OpenCost status. |
| `cost_summary` | Get total GCO spend broken down by AWS service. |
| `cost_trend` | Get daily cost trend. |
| `cost_workloads` | Estimate accumulated and hourly cost for running workloads. |

### `crossplane.py`

| Tool | Description |
|------|-------------|
| `crossplane_status` | `gco crossplane status` — the self-managed [Crossplane](../../docs/CROSSPLANE.md) configured in cdk.json (`helm.crossplane`): the toggle, the pinned crossplane and crossview charts, the composition functions GCO installs, and how to open the Crossview dashboard. Reads the checkout only. |

### `dag.py`

| Tool | Description |
|------|-------------|
| `dag_run` | `gco dag run` — execute a DAG manifest end-to-end. long-running: the CLI waits for each step, so a run goes through `_run_long_task` (progress, task status, `task_tail`, background-task mode) and returns the task status; `dry_run` returns the CLI's validation document. Every step runs in `region`, or with `auto_region` in the deployed Region that ranks highest on capacity for the steps; a run with neither answers `region_required`. |
| `dag_validate` | `gco dag validate` — statically validate a DAG manifest. |

### `deps.py`

| Tool | Description |
|------|-------------|
| `deps_scan` | `gco deps scan` — generate the monthly dependency-update report on demand; `nodepools_only=true` runs just the accelerator-catalog / NodePool freshness check. The full scan pip-installs the project's extras into the server's environment, so the tool is tagged `low-risk`, not `safe`. |

### `docs.py`

| Tool | Description |
|------|-------------|
| `find_docs` | `find_docs` — search the docs catalog by topic and free-text query. |

### `examples.py`

| Tool | Description |
|------|-------------|
| `find_examples` | `find_examples` — search the example-manifest catalog by keyword and filters. |

### `gitops.py`

| Tool | Description |
|------|-------------|
| `gitops_status` | `gco gitops status` — the self-managed [Argo CD](../../docs/GITOPS.md) configured in cdk.json (`helm.argocd`): the toggle, the pinned argo-cd chart, the `gco-tenants` fence, the GitOps hand-off with its path rendered per region, the repo-server size or autoscaler, and how to reach the UI. Reads the checkout only. |

### `images.py`

| Tool | Description |
|------|-------------|
| `images_build` | long-running, data-upload. |
| `images_cleanup` | `gco images cleanup` — remove every untagged image across one or all project repos. |
| `images_delete_repo` | `gco images delete-repo` — delete a whole repository. |
| `images_delete_tag` | `gco images delete-tag` — delete a single tag from a repository. |
| `images_describe` | `gco images describe` — full [ECR](https://docs.aws.amazon.com/AmazonECR/latest/userguide/what-is-ecr.html) details for a single image tag. |
| `images_init` | `gco images init` — create the project ECR repo idempotently; keep a lifecycle policy it has. A new repository, or one without a policy, gets the default lifecycle policy; the result's `lifecycle_policy` is `put`, `kept` or `failed`. |
| `images_lifecycle_get` | `gco images lifecycle get` — print the lifecycle policy on a repository. |
| `images_lifecycle_set` | `gco images lifecycle set` — replace the lifecycle policy on a repository. |
| `images_list` | `gco images list` — list every gco/* repository in ECR. |
| `images_mirror` | image-upload. |
| `images_mirror_plan` | Image mirror — show which third-party images would be mirrored into ECR. |
| `images_mirror_status` | Image mirror — report which managed images are already present in ECR. |
| `images_orphans` | `gco images orphans` — list gco/* tags older than ``threshold_days`` with no references. |
| `images_prune` | `gco images prune` — remove untagged images older than 30 days. |
| `images_push` | long-running, data-upload. |
| `images_replication_get` | `gco images replication get` — current ECR replication configuration. |
| `images_replication_status` | `gco images replication status` — per-image replication status across project repos. |
| `images_replication_sync` | `gco images replication sync` — apply the standard gco/* replication rule. |
| `images_tags` | `gco images tags` — list tags within a repository. |
| `images_uri` | `gco images uri` — return the registry URI for an image. |

### `inference.py`

| Tool | Description |
|------|-------------|
| `add_inference_region` | Add a Region to an existing inference endpoint. |
| `canary_deploy` | Start a canary deployment (A/B test a new image version). |
| `chat_inference` | Send a buffered multi-turn chat conversation to an inference endpoint. |
| `configure_mooncake_store` | Update a Mooncake endpoint's shared KV-cache store configuration. |
| `delete_inference` | Delete an inference endpoint. |
| `deploy_disaggregated_inference` | Deploy a split prefill/decode (XpYd) inference endpoint. |
| `deploy_inference` | Deploy an inference endpoint across regions. |
| `inference_health` | Check if an inference endpoint is healthy and ready to serve requests. |
| `inference_status` | Get detailed status of an inference endpoint including per-region breakdown. |
| `invoke_inference` | Send a prompt to an inference endpoint and return the buffered generated text. |
| `list_endpoint_models` | List models loaded on an inference endpoint. |
| `list_inference_endpoints` | List all inference endpoints. |
| `mooncake_topology_status` | Show a disaggregated endpoint's per-role topology status. |
| `populate_kv_cache` | Deprecated `gco inference populate-kv` — upload a descriptor-backed snapshot of a source confined beneath `GCO_STORAGE_LOCAL_ROOT` under an endpoint's `mooncake-kv/` prefix, which nothing reads; the result's `warnings` says so (gated by `GCO_ENABLE_MODEL_UPLOAD`; links, special files, and filesystem crossings fail closed). |
| `promote_canary` | Promote canary to primary (100% traffic to new version). |
| `remove_inference_region` | Remove a Region from an inference endpoint. |
| `rollback_canary` | Rollback canary (remove canary, 100% traffic to primary). |
| `scale_inference` | Scale an inference endpoint. |
| `set_mooncake_topology` | Resize a disaggregated endpoint's prefill/decode topology. |
| `start_inference` | Start a stopped inference endpoint. |
| `stop_inference` | Stop an inference endpoint (scales to zero, keeps config). |
| `update_inference_image` | Rolling update of an inference endpoint's container image. |

### `jobs.py`

| Tool | Description |
|------|-------------|
| `check_job_policy` | Check which regions would admit a manifest and whether the regions still agree on policy. Evaluates the manifest against each region's deployed policy using the manifest processor's own checks; any field differing across regions means a region was deployed from a different `cdk.json` checkout. `offline=True` reads `cdk.json` with no AWS calls, reporting the configured rather than deployed policy. Advisory. |
| `cluster_health` | Get health status of GCO clusters. |
| `delete_job` | Delete a job. |
| `get_job` | Get details of a specific job, including the node its pods landed on and that node's instance type and spot/on-demand capacity type, plus the pods' own state: `pod_phase` / `pod_phases`, `scheduled_pods` / `unscheduled_pods`, and `unscheduled` — each pod without a node, with the `PodScheduled` condition's `reason` and `message` — so a Job that is waiting on capacity (its `status` still reads `running`) is told apart from one that is training without a `get_job_events` call; and `pod_terminations`, how each pod that did not simply succeed ended (its node and EC2 instance, its containers' reason and exit code, its `DisruptionTarget` condition), which the health monitor keeps on the Job after the pods, their nodes and their events are gone; and `terminal_condition`, why Kubernetes ended the Job (the `Failed` or `Complete` condition's `reason`, such as `BackoffLimitExceeded`, `PodFailurePolicy` or `DeadlineExceeded`, its `message` and `lastTransitionTime`), with `backoff_limit` next to `failed_pods`. |
| `get_job_events` | Get Kubernetes events for a job (useful for debugging). |
| `get_job_logs` | Get logs from a job. |
| `get_job_metrics` | Get CPU and memory usage for all pods in a job. |
| `get_job_pods` | Get pod details, placement, and container status for a job. Each pod carries the instance type and capacity type of the node it landed on; each exited container carries its exit code and its `startedAt` and `finishedAt` times. `pod_terminations` adds how each pod that did not simply succeed ended, including the pods that no longer exist. |
| `get_job_validation_policy` | Get the job validation policy a region actually enforces, as deployed — per-manifest caps, namespace/kind/registry allowlists, pod-security flags, and the live `LimitRange` / `ResourceQuota` ceilings and per-container GPU cap. Reads the cluster, not a local `cdk.json`. |
| `get_pod_logs` | Get a bounded log tail from one specific pod belonging to a job. |
| `list_jobs` | List jobs across GCO clusters. |
| `queue_status` | View [SQS](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/welcome.html) queue status (pending, in-flight, DLQ counts). |
| `retry_job` | Retry a failed job by creating a new Job while preserving the original. |
| `submit_job_api` | Submit a job via the authenticated [API Gateway](https://docs.aws.amazon.com/apigateway/latest/developerguide/welcome.html) ([SigV4](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv.html)); `region` names the Region that runs it, and without one the global API sends it to the nearest healthy Region. |
| `submit_job_sqs` | Submit a job via SQS queue (recommended for production), in `region` or, with `auto_region`, the deployed Region that ranks highest on capacity for the manifest. |

### `metrics.py`

| Tool | Description |
|------|-------------|
| `metrics_cloudwatch_get` | Read one [CloudWatch](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/WhatIsCloudWatch.html) datapoint as a canonical metric. |
| `metrics_from_job_logs` | Extract a scalar from the tail of a job's logs. |
| `metrics_from_local_file` | Read a named field from a LOCAL metrics file. |
| `metrics_from_shared_storage_file` | Read a named field from a metrics file on the cluster's shared EFS file system (`gco files download` through a helper pod; needs kubectl access; does not read S3). |

### `mission.py`

| Tool | Description |
|------|-------------|
| `mission_abort` | Pause or terminate a Mission session. |
| `mission_checkpoint` | Re-run the verdict cascade on the latest iteration. |
| `mission_complete` | Force a Mission session into completed status. |
| `mission_history` | Get iteration history for a Mission session. |
| `mission_iterate` | Run iteration(s) on a Mission session. |
| `mission_list` | List Mission sessions. |
| `mission_memory_search` | Search mission memory for similar past missions by directive. |
| `mission_resume` | Resume a paused Mission session. |
| `mission_start` | Start a new Mission session. |
| `mission_status` | Get the full state of a Mission session. |

### `models.py`

| Tool | Description |
|------|-------------|
| `delete_model` | `gco models delete` — delete a model from the central S3 bucket. |
| `get_model_uri` | Get the S3 URI for a model (for use with --model-source). |
| `list_models` | List all uploaded model weights in the S3 bucket. |
| `models_upload` | Upload a descriptor-backed snapshot of a source confined beneath `GCO_STORAGE_LOCAL_ROOT` to the central model bucket (gated by `GCO_ENABLE_MODEL_UPLOAD`; links, special files, and filesystem crossings fail closed). |

### `monitoring.py`

| Tool | Description |
|------|-------------|
| `disable_monitoring` | `gco monitoring disable` — flip cluster observability off in cdk.json. |
| `enable_monitoring` | `gco monitoring enable` — flip cluster observability on in cdk.json. |
| `monitoring_status` | `gco monitoring status` — show the cluster observability toggle + config. |
| `monitoring_user_add` | `gco monitoring users add` — create a Grafana user via the admin API. `region` and `via_ssm` (an SSM-managed instance id) pick the cluster whose Grafana Secret it reads; `via_ssm="auto"` is refused. |
| `monitoring_user_remove` | `gco monitoring users remove` — delete a Grafana user (gated). Takes `region` and `via_ssm` like `monitoring_user_add`. |
| `monitoring_users_list` | `gco monitoring users list` — list Grafana users via the admin API. Takes `region` and `via_ssm` like `monitoring_user_add`. |

### `nodepools.py`

| Tool | Description |
|------|-------------|
| `delete_nodepool` | `gco nodepools delete` — delete a Karpenter NodePool. |
| `nodepools_create_capacity_block` | `gco nodepools create-capacity-block` — generate the Auto Mode NodeClass and NodePool manifest for a purchased Capacity Block (nothing is applied). |
| `nodepools_create_odcr` | `gco nodepools create-odcr` — generate the Auto Mode NodeClass and NodePool manifest for an ODCR (nothing is applied). |
| `nodepools_describe` | `gco nodepools describe` — describe a single NodePool. |
| `nodepools_list` | `gco nodepools list` — list Karpenter NodePools in a cluster. |

### `queue.py`

| Tool | Description |
|------|-------------|
| `cancel_queue_job` | `gco queue cancel` — cancel a job that is still queued, before a region claims it. |
| `queue_get` | `gco queue get` — fetch a single job from the global queue. |
| `queue_list` | `gco queue list` — list one page of jobs in the global queue. |
| `queue_stats` | `gco queue stats` — show aggregate stats for the global queue. |
| `queue_submit` | `gco queue submit` — submit a job manifest to the global queue. |

### `quotas.py`

| Tool | Description |
|------|-------------|
| `quotas_history` | `gco quotas history` — show the account's quota increase requests and what AWS decided. |
| `quotas_list` | `gco quotas list` — show the EC2 vCPU quotas GCO's NodePools use and the Bedrock tokens-per-minute quotas of the models its features call, with any open increase request. |
| `quotas_search` | `gco quotas search` — find a service's quotas by name, with their codes and values. |
| `request_quota_increase` | `gco quotas request` — ask AWS to raise an EC2 or Bedrock quota in one or more Regions (gated by `GCO_ENABLE_QUOTA_REQUESTS`). |

### `semantic_progress.py`

| Tool | Description |
|------|-------------|
| `metrics_semantic_progress` | Score Mission progress. |

### `slurm.py`

| Tool | Description |
|------|-------------|
| `slurm_accounting` | `gco slurm accounting` — job history from slurmdbd (`sacct`) over a window (`since` such as `7d`, or Slurm `start`/`end` times), filtered by user, partition, state or name; each row carries the submitting caller in its comment. |
| `slurm_backends` | `gco slurm backends` — the Slurm backends enabled in a region (`slinky`, the cluster on the EKS cluster; `pcs`, the AWS PCS cluster) with their facts, the `default` the other tools use when one is on, and `selection_required` when both are (then every other tool needs `backend`). |
| `slurm_cancel` | `gco slurm cancel -y` — cancel a Slurm job (`scancel`), optionally with a named signal (gated by `GCO_ENABLE_DESTRUCTIVE_OPERATIONS`). |
| `slurm_job` | `gco slurm job` — one job in full: state and reason, requested and allocated TRES, times, exit code, comment and the stdout/stderr paths. |
| `slurm_nodes` | `gco slurm nodes` — the Slurm nodes (slurmd worker pods on Slinky, EC2 instances on PCS) with state, allocated/total CPUs and memory, gres in use and partitions. |
| `slurm_partitions` | `gco slurm partitions` — partitions with state, node and CPU totals and maximum wall time (`sinfo`); an idle autoscaled partition reads zero nodes. |
| `slurm_queue` | `gco slurm queue` — the live queue (`squeue`): pending, running and recently finished jobs, filterable by state, partition and name. |
| `slurm_status` | `gco slurm status` — controller reachability, every partition, and node and job counts by state for one region's Slurm cluster. |
| `slurm_submit` | `gco slurm submit` — submit a local batch script (`sbatch`); its `#SBATCH` directives apply first and the arguments override them. Allocates compute: an idle autoscaled partition scales up for the job. |

### `stacks.py`

| Tool | Description |
|------|-------------|
| `add_deployment_region` | `gco stacks regions add` — add a workload Region to cdk.json `deployment_regions.regional`, validated and config-only (gated by `GCO_ENABLE_CONFIG_MANAGEMENT`). |
| `addons_install` | `gco stacks addons install` — start an idempotent Helm add-on re-convergence (gated by `GCO_ENABLE_INFRASTRUCTURE_DEPLOY`). |
| `addons_status` | `gco stacks addons status` — show per-chart Helm add-on status from SSM. |
| `aurora_status` | `gco stacks aurora status` — show [Aurora](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/CHAP_AuroraOverview.html) database stack status. |
| `bootstrap_cdk` | `gco stacks bootstrap` — bootstrap [CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) in an AWS account/region. |
| `deploy_all` | `gco stacks deploy-all` — deploy every CDK stack in dependency order. |
| `deploy_stack` | `gco stacks deploy` — deploy a single CDK stack to AWS. |
| `destroy_all` | `gco stacks destroy-all` — destroy every CDK stack in reverse dependency order, or with `keep_control_plane=True` only the workload tier (scale to zero Regions). |
| `destroy_stack` | `gco stacks destroy` — destroy a single CDK stack. |
| `disable_aurora` | `gco stacks aurora disable` — flip Aurora pgvector off in cdk.json. |
| `disable_fsx` | `gco stacks fsx disable` — flip [FSx](https://docs.aws.amazon.com/fsx/latest/LustreGuide/what-is.html) Lustre off in cdk.json. |
| `disable_valkey` | `gco stacks valkey disable` — flip Valkey Serverless off in cdk.json. |
| `eks_capabilities_status` | `gco stacks capabilities status` — configured vs. live [EKS Capabilities](../../docs/EKS_CAPABILITIES.md) (AWS-managed ACK and kro) per region: cdk.json intent, attachment, status/version, and any drift. |
| `enable_aurora` | `gco stacks aurora enable` — flip Aurora pgvector on in cdk.json. |
| `enable_fsx` | `gco stacks fsx enable` — flip FSx Lustre on in cdk.json. |
| `enable_valkey` | `gco stacks valkey enable` — flip Valkey Serverless on in cdk.json. |
| `fsx_status` | Check FSx for Lustre configuration status. |
| `hyperpod_preflight` | `gco stacks hyperpod preflight` — read-only account checks before a deploy with [SageMaker HyperPod](../../docs/HYPERPOD.md) on (agent image, `for cluster usage` quotas, training plans, zone, EKS access entries, cluster name). |
| `hyperpod_status` | `gco stacks hyperpod status` — the configured `hyperpod` block and, once deployed, the cluster SageMaker describes with every instance group's current and target counts. |
| `list_deployment_regions` | `gco stacks regions list` — show the cdk.json deployment-region topology and its resolved partition (gated by `GCO_ENABLE_CONFIG_MANAGEMENT`). |
| `list_stacks` | List all GCO CDK stacks. |
| `remove_deployment_region` | `gco stacks regions remove` — remove a workload Region from cdk.json `deployment_regions.regional`; never destroys stacks (gated by `GCO_ENABLE_CONFIG_MANAGEMENT`). |
| `set_capacity_advisor_default_model` | `gco stacks bedrock set-capacity-advisor-model` — set cdk.json `bedrock.capacity_advisor_default_model_id`, the capacity advisor's model default (gated by `GCO_ENABLE_CONFIG_MANAGEMENT`). |
| `set_claude_code_default_model` | `gco stacks bedrock set-claude-code-model` — set cdk.json `bedrock.claude_code_default_model_id`, the session model `gco autopilot` hands to Claude Code (gated by `GCO_ENABLE_CONFIG_MANAGEMENT`). |
| `set_codex_default_model` | `gco stacks bedrock set-codex-model` — set cdk.json `bedrock.codex_default_model_id` while preserving the canonical reasoning effort (gated by `GCO_ENABLE_CONFIG_MANAGEMENT`). |
| `set_codex_reasoning_effort` | `gco stacks bedrock set-codex-reasoning-effort` — set cdk.json `bedrock.codex.reasoning_effort` while preserving the canonical Codex model (gated by `GCO_ENABLE_CONFIG_MANAGEMENT`). |
| `set_deployment_region` | `gco stacks regions set` — set a control-plane Region scalar (global/api_gateway/monitoring) in cdk.json (gated by `GCO_ENABLE_CONFIG_MANAGEMENT`). |
| `set_eks_endpoint_access` | `gco stacks eks endpoint set` — set the EKS API endpoint access mode in cdk.json; PUBLIC_AND_PRIVATE requires an explicit CIDR allowlist (gated by `GCO_ENABLE_CONFIG_MANAGEMENT`). |
| `set_mission_default_model` | `gco stacks bedrock set-mission-model` — set cdk.json `bedrock.mission_default_model_id`, Mission sampling's model default (gated by `GCO_ENABLE_CONFIG_MANAGEMENT`). |
| `set_opencode_default_model` | `gco stacks bedrock set-opencode-model` — set cdk.json `bedrock.opencode_default_model_id`, the session model `gco autopilot --engine opencode` hands to OpenCode (gated by `GCO_ENABLE_CONFIG_MANAGEMENT`). |
| `setup_cluster_access` | Configure kubectl access to a GCO [EKS](https://docs.aws.amazon.com/eks/latest/userguide/what-is-eks.html) cluster. |
| `stack_diff` | `gco stacks diff` — show [CloudFormation](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/Welcome.html) diff for a stack. |
| `stack_outputs` | `gco stacks outputs` — fetch CloudFormation outputs for a stack. |
| `stack_status` | Get detailed status of a CloudFormation stack. |
| `stack_synth` | `gco stacks synth` — synthesize CloudFormation templates from CDK. |
| `valkey_status` | `gco stacks valkey status` — show Valkey cache stack status. |

### `status.py`

| Tool | Description |
|------|-------------|
| `fleet_status` | `gco status` — whole-fleet deployment status as one document. |

### `storage.py`

| Tool | Description |
|------|-------------|
| `files_access_points` | `gco files access-points FILE_SYSTEM_ID --region REGION` — list the access points of one [EFS](https://docs.aws.amazon.com/efs/latest/ug/whatisefs.html) file system. |
| `files_get` | `gco files get` — get file system details for a region (EFS/FSx). |
| `list_file_systems` | List EFS and FSx file systems. |
| `list_storage_buckets` | List deployed GCO [S3](https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html) buckets and their human-friendly aliases. |
| `list_storage_contents` | List contents of shared EFS storage. |
| `s3_inventory` | Describe every S3 bucket the deployment creates — central and per-region shared buckets, model weights, cost reports, the optional analytics bucket, and every access-log sink — with owning stack, purpose, reserved prefixes, pod read/write access and how pods discover it, removal policy, and deployed status. `summary.pod_writable` answers "where can a job write?". |
| `sync_storage_bucket` | Sync between a GCO S3 bucket and a confined local path using explicit `download` (default) or `upload` direction; neither direction deletes destination-only data (gated by `GCO_ENABLE_LOCAL_STORAGE_SYNC` and confined to `GCO_STORAGE_LOCAL_ROOT`). |
| `upload_to_regional_bucket` | `gco models upload-regional` — upload a descriptor-backed snapshot of a source confined beneath `GCO_STORAGE_LOCAL_ROOT` to a regional bucket (gated by `GCO_ENABLE_MODEL_UPLOAD`; links, special files, and filesystem crossings fail closed). |

### `swarm.py`

| Tool | Description |
|------|-------------|
| `swarm_abort` | Terminate a swarm and abort every non-terminal child, settling pool reservations. |
| `swarm_iterate` | Drive (or resume) a swarm's fleet; optionally detach after N orchestrator iterations. |
| `swarm_list` | List swarm (orchestrator) sessions. |
| `swarm_plan` | Draft an admission-validated swarm plan from a directive (sampled, deterministic fallback). |
| `swarm_start` | Start a new swarm (orchestrator) session with fleet criteria and swarm rails. |
| `swarm_status` | One-call fleet rollup: rails, pool balance, child table, runner heartbeat, findings. |

### `tasks.py`

| Tool | Description |
|------|-------------|
| `task_prune` | Delete old local task records while retaining the newest N (gated by `GCO_ENABLE_DESTRUCTIVE_OPERATIONS`). |
| `task_status` | Return live status of long-running tools. |
| `task_tail` | Return the last N lines of a long-running task's raw output log. |

### `templates.py`

| Tool | Description |
|------|-------------|
| `delete_template` | `gco templates delete` — delete a job template. |
| `templates_create` | `gco templates create` — register a new job template from a manifest. |
| `templates_get` | `gco templates get` — fetch a single job template by name. |
| `templates_list` | `gco templates list` — list job templates. |
| `templates_run` | `gco templates run` — instantiate a job from a stored template, in `region` or, with `auto_region`, the deployed Region that ranks highest on capacity for the rendered template. |

### `webhooks.py`

| Tool | Description |
|------|-------------|
| `delete_webhook` | `gco webhooks delete` — delete a webhook subscription. |
| `webhooks_create` | `gco webhooks create` — register a new webhook subscription. |
| `webhooks_get` | `gco webhooks get` — fetch a single webhook by name. |
| `webhooks_list` | `gco webhooks list` — list configured webhooks. |

## How Tools Work

Every tool follows the same pattern:

1. Decorated with `@mcp.tool()` (registers with FastMCP) and `@audit_logged` (structured audit logging)
2. Checks its path arguments (see below) and builds a CLI argument list from the tool's parameters
3. Calls `cli_runner._run_cli(*args)` which shells out to `gco --output json ...`
4. Returns the JSON string result to the LLM

The runners pass every argument to the CLI unchanged, so each tool checks the
arguments that are paths before it calls them:

- A local file or directory the CLI opens (`manifest_path`, `script_path`,
  `context`, `outputs_file`) goes through
  `cli_runner.reject_paths_outside_project_root(...)`. The path is resolved
  against the project root the CLI runs from, symlinks included, and must stay
  inside it (`code: path_outside_project_root`). A file that names other files
  gets the same check for each of them: `dag_validate` and `dag_run` read the
  DAG file and check every `steps[].manifest`, reported as
  `parameter: steps[<i>].manifest`.
- A name or ID the CLI puts into an API request path (job, pod and namespace
  names, template names, webhook and queue job IDs, `invoke_inference`'s
  `api_path`) goes through `cli_runner.reject_traversal_segments(...)`, which
  refuses a `..` segment (`code: path_traversal_segment`). The HTTP client
  removes dot segments before sending, so such a value would reach another
  API route.

Prompts, chat messages, JSON bodies, descriptions, and other free text are not
checked.

A secret never goes on the CLI's command line, which every local user can read
through `ps`. Pass it with `cli_runner._run_cli(*args, env={...})` in a variable
the CLI option also reads (Click's `envvar=`): `GCO_STUDIO_PASSWORD`,
`GCO_STUDIO_NEW_PASSWORD`, `GCO_GRAFANA_USER_PASSWORD`, `GCO_WEBHOOK_URL`,
`GCO_WEBHOOK_SECRET`. The
variables reach the child only and are never logged. `@audit_logged` redacts
arguments whose names contain `password`, `secret`, `token` or `key`, and logs a
`url` / `*_url` argument as its scheme and host only.

Every child process (the `gco` runners, `_run_long_task`, and the kubectl calls
behind the `gco://` resources) gets `/dev/null` as stdin. Under the stdio
transport the server's own stdin is the client's message stream, so an
inherited one would let a CLI prompt read the client's messages. A prompt now
reads end-of-file and the CLI exits at once (`Aborted!`). A tool must not rely
on a prompt: pass `-y` or an environment variable instead, or refuse before
calling the CLI, as `analytics_login_url` does without a password. No tool
provisions an SSM bastion: a `via_ssm` argument names an existing
SSM-managed instance, and the monitoring user tools refuse `auto`
(`code: bastion_not_provisioned`).

Every child process also gets its environment from `iam.child_environment(env)`:
the server's own environment plus a tool's `env`, unless `GCO_MCP_ROLE_ARN` is
set. Then the child gets the MCP role instead of the server's ambient
credentials: the server's credential variables are left out, and the child
reads the role from a container credentials endpoint on `127.0.0.1` with
private AWS config files that carry no credentials. A new spawn site must pass
`env=child_environment(...)` and `stdin=DEVNULL` like the existing ones.

`_run_cli` and `_run_cli_async` stop the CLI after two minutes. A command that
takes longer needs a different path: the tools that copy local data to or from
S3 (`models_upload`, `upload_to_regional_bucket`, `populate_kv_cache`,
`sync_storage_bucket`) pass `timeout_seconds=cli_runner.TRANSFER_TIMEOUT_SECONDS`
(one hour), and commands that wait on cloud work (`deploy_*`, `destroy_*`,
`bootstrap_cdk`, `images_build`, `images_push`, `dag_run`) run through
`_run_long_task`, which has no timeout, streams progress, records task status
for `task_status` / `task_tail`, and stops the CLI when the call is cancelled.

Most tools follow this `_run_cli` shell-out pattern. A few domains — notably the
image-registry and image-mirror tools in `images.py` — instead wrap their CLI
manager/core directly via `asyncio.to_thread(...)` (e.g. `cli.images.ImageManager`,
`cli._image_mirror`), so the MCP layer never re-implements the underlying
ECR/runtime logic. They still carry `@mcp.tool()` + `@audit_logged` and return a
JSON string. The image-mirror tools (`images_mirror_plan`, `images_mirror_status`,
`images_mirror`) are documented in [Image Mirror](../../docs/IMAGE_MIRROR.md#mcp-tools).

## Adding a New Tool

1. Add the function to the appropriate domain file (or create a new one)
2. Decorate with `@mcp.tool()` and `@audit_logged`
3. Check local path and request-path arguments as described in [How Tools Work](#how-tools-work)
4. Call `cli_runner._run_cli(...)` with the correct CLI arguments
5. Register the module in `tools/__init__.py` if it's a new file
6. Add tests in `tests/test_mcp_server.py` and `tests/test_mcp_integration.py`
