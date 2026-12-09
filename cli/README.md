# CLI

The `gco` command-line interface for managing GCO infrastructure, jobs, inference endpoints, and operations.

## Table of Contents

- [Structure](#structure)
- [Installation](#installation)
- [Reference](#reference)

## Structure

| File | Description |
|------|-------------|
| `main.py` | CLI entry point and top-level command group registration |
| `autopilot.py` | Autopilot launch-plan logic: per-engine Bedrock model resolution, session MCP config generation (Claude Code JSON, Codex TOML, OpenCode JSON), pinned [Claude Code](https://code.claude.com/docs/en/overview) / [Codex](https://developers.openai.com/codex/cli) / [OpenCode](https://opencode.ai/docs/) installs ([docs](../docs/AUTOPILOT.md)) |
| `aws_client.py` | AWS SDK client wrapper with region discovery and credential handling |
| `config.py` | CLI configuration loader (cdk.json, env vars, user config) |
| `output.py` | Output formatting (table, JSON, YAML) |
| `errors.py` | `GCOError`, the exception a command raises for an expected failure: Click prints it as `✗ <message>` on stderr and exits 1; its subclass `GCOUsageError` exits 2, for a command that cannot run as it was invoked |
| `jobs.py` | Job submission, listing, logs, and lifecycle management |
| `inference.py` | Inference endpoint deployment, scaling, canary, and invocation |
| `models.py` | Model weight upload, listing, and [S3](https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html) URI management |
| `storage.py` | Human-friendly GCO S3 bucket discovery (including each Region's persistent bucket) and incremental download/upload sync |
| `ecr_replication.py` | Guard around the global stack's ECR replication configuration: refuses deploys and destroys that would delete or overwrite replication rules GCO did not create, and removes only GCO's rule after the global stack is destroyed |
| `ecr_lifecycle.py` | Puts the project's ECR lifecycle policy (`gco/ecr_lifecycle_policy.py`) on repositories that have none, never replacing one: the repository `gco images init` (and `build`/`push`) finds, the image mirror's repositories and, after every successful regional `gco stacks deploy`, each `<project>/*` repository of the Region |
| `status.py` | Fleet-wide status document assembly: independent section gathers, findings, degradation model |
| `costs.py` | Cost tracking via AWS [Cost Explorer](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-what-is.html) |
| `dag.py` | DAG pipeline execution with dependency ordering |
| `files.py` | EFS/FSx file listing and download |
| `local_zones.py` | EC2 lookups, the readiness check and the account opt-in behind `gco stacks local-zones` (Local Zones of a Region, their opt-in status, gp3 support and instance families; whether a zone will work with GCO) |
| `nodepools.py` | Nodepool inspection and management |
| `quotas.py` | The AWS quotas behind `gco quotas` and the MCP quota tools: aliases for the EC2 vCPU quotas GCO's NodePools use and the instance class of an instance type, each Bedrock model's tokens-per-minute quota (found by name, in the Region each feature calls it from), the [Service Quotas](https://docs.aws.amazon.com/servicequotas/latest/userguide/intro.html) reads (applied value, AWS's default, usage, open requests), and an increase's plan and submission |
| `kubectl_helpers.py` | kubectl command wrappers for direct cluster access |
| `images.py` | Container image registry management (`gco images`): repositories, tags, lifecycle, replication |
| `job_policy.py` | Reads the deployed job-validation policy (`GET /api/v1/policy`) and judges manifests against it |
| `managed_config.py` | Managed deployment-config engine: validated, atomic, audited `cdk.json` edits behind `gco stacks regions/bedrock/eks` |
| `upgrade.py` | Whole-deployment upgrade engine behind `gco upgrade`: release-tag resolution, `cdk.json`-preserving checkout, local install and dev-image refresh, and the scale-to-zero / deploy-all stack cycle |
| `cost_analytics.py` | Athena-backed Kubernetes cost analytics (`gco costs k8s ...`) |
| `vector_store.py` | Operator client for the vector store (`gco vector`) |
| `cluster_tunnel.py` | Shared helpers for reaching a possibly-private EKS API endpoint (`gco cluster tunnel`) |
| `cluster_doctor.py` | Diagnosis of the three layers of cluster access: reachability, authentication, authorization (`gco cluster doctor`) |
| `eks_capabilities.py` | Configured-vs-live view of the [EKS Capabilities](../docs/EKS_CAPABILITIES.md) (AWS-managed ACK and kro) on a regional cluster: cdk.json intent merged with `ListCapabilities`/`DescribeCapability`, drift sentences, unmanaged capabilities (`gco stacks capabilities status`) |
| `gitops.py` | The self-managed [Argo CD](../docs/GITOPS.md) behind `gco gitops`: the status document (validated `helm.argocd`, chart pin, fence, per-Region GitOps paths, repo-server scaling), the generated admin password, and the API login + session-cookie screenshot of the Applications view |
| `crossplane.py` | The self-managed [Crossplane](../docs/CROSSPLANE.md) behind `gco crossplane`: the status document (toggle, chart pins, shipped composition functions) and the Crossview dashboard screenshot |
| `cluster_ui.py` | Shared plumbing for the in-cluster web UIs reached through kubectl: cdk.json and charts.yaml reads, Secret-key reads, background port-forwards, headless Playwright captures, the shared tunnel options |
| `pcs_login.py` | The AWS PCS login node behind `gco slurm shell` / `output --backend pcs`: found from the regional stack's outputs and PCS's instance tag, reached over SSM (an interactive session for the shell and `--follow`, `SendCommand` for a one-shot read) |
| `pcs_preflight.py` | The AWS PCS preflight behind `gco stacks pcs preflight` and the `gco stacks deploy` hook: the validated `pcs` block read out of cdk.json (with its `pcs_regions` overlay), the existing-mode checks (cluster state and Slurm version, REST API and endpoint, JWT key secret, VPC and security-group reachability from the EKS cluster) and the managed-mode checks (PCS in the Region, instance types with their architecture, EFA and zone offerings, capacity reservations, the Spot service-linked role), AWS errors as warnings, and the terminal / JSON renderings |
| `ssm_tunnel.py` | SSM Session Manager tunnel helpers for private EKS endpoints |
| `ephemeral_bastion.py` | Ephemeral SSM bastion lifecycle (`--via-ssm auto`) |
| `analytics_user_mgmt.py` | Cognito user management and Studio login for the analytics environment |
| `monitoring_user_mgmt.py` | Grafana user management over the admin HTTP API (`gco monitoring users`) |
| `_container_runtime.py` | Container runtime detection (Docker, Finch, Podman) shared by image builds and mirroring |
| `_dual_stack_http.py` | HTTPS requests to the GCO APIs that alternate IPv6 and IPv4 addresses and bound each connect attempt, so a network that drops IPv6 does not stall the CLI |
| `_image_mirror.py` | Shared core that mirrors third-party images into the project ECR (`gco images mirror`, deploy-time auto-mirror, MCP tools) |
| `_image_reference.py` | Linear-time validation of immutable container image references |
| `_image_uri.py` | ECR image URI helpers backed by local AWS partition metadata |

### commands/

Click command definitions that wire CLI flags to the business logic above.

| File | Commands |
|------|----------|
| `analytics_cmd.py` | `gco analytics ...` |
| `autopilot_cmd.py` | `gco autopilot` |
| `capacity_cmd.py` | `gco capacity ...` |
| `cluster_cmd.py` | `gco cluster ...` |
| `config_cmd.py` | `gco config-cmd init`, `show`, `get` |
| `costs_cmd.py` | `gco costs ...` |
| `crossplane_cmd.py` | `gco crossplane status`, `open`, `screenshot` |
| `dag_cmd.py` | `gco dag ...` |
| `dashboard_cmd.py` | `gco dashboard start`, `serve`, `status`, `open`, `logs`, `stop` |
| `deps_cmd.py` | `gco deps scan` |
| `examples_cmd.py` | `gco examples ...` |
| `files_cmd.py` | `gco files ...` |
| `gitops_cmd.py` | `gco gitops status`, `open`, `password`, `screenshot` |
| `images_cmd.py` | `gco images ...` |
| `inference_cmd.py` | `gco inference ...` |
| `jobs_cmd.py` | `gco jobs ...` |
| `mission_cmd.py` | `gco mission ...` |
| `models_cmd.py` | `gco models ...` |
| `monitoring_cmd.py` | `gco monitoring ...` |
| `nodepools_cmd.py` | `gco nodepools ...` |
| `queue_cmd.py` | `gco queue ...` |
| `quotas_cmd.py` | `gco quotas list`, `request`, `history`, `search` |
| `release_cmd.py` | `gco release ...` |
| `slurm_cmd.py` | `gco slurm ...` |
| `stacks_cmd.py` | `gco stacks ...` |
| `status_cmd.py` | `gco status` |
| `storage_cmd.py` | `gco storage ...` |
| `swarm_cmd.py` | `gco swarm ...` |
| `tasks_cmd.py` | `gco tasks ...` |
| `templates_cmd.py` | `gco templates ...` |
| `upgrade_cmd.py` | `gco upgrade` |
| `vector_cmd.py` | `gco vector ...` |
| `webhooks_cmd.py` | `gco webhooks ...` |

### capacity/

GPU capacity checking, region recommendation, and AI-powered advisory.

| File | Description |
|------|-------------|
| `checker.py` | Spot placement scores, pricing, and availability checks |
| `advisor.py` | AI-powered capacity recommendations via Amazon [Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/what-is-bedrock.html) |
| `backends.py` | Per-Region SageMaker HyperPod and AWS PCS capacity (cluster health, HyperPod GPU pool, PCS node-group headroom and Slurm queue) behind `recommend-region --backend` |
| `blocks.py` | Capacity Block search primitives: duration math, instance-type normalization, offering pricing, de-dup and sort helpers |
| `history.py` | DynamoDB-backed time-series store behind `gco capacity history` |
| `models.py` | Data models for capacity responses |
| `multi_region.py` | Cross-region capacity aggregation and comparison, including the HyperPod- and PCS-only rankings |
| `placement.py` | What a manifest asks of a Region (HyperPod routing, GPUs requested), read by `gco jobs submit-sqs --auto-region` |
| `runai.py` | Read-only GPU capacity from an NVIDIA Run:ai control plane (`gco capacity runai`): node pools' free and whole GPUs, GPU models matched to EC2 families, project quota headroom |
| `traffic_dial.py` | Manual Global Accelerator traffic-dial controls (`gco capacity traffic-dial show`, `set`, `clear`) |
| `training_plans.py` | SageMaker Training Plan offering search and account listing (`gco capacity find-training-plans`, `training-plans`): the reserved capacity HyperPod instance groups launch into |

### dashboard/

The local web dashboard behind `gco dashboard` ([guide](../docs/DASHBOARD.md)): a Streamlit app that reaches the fleet through the same managers and API client as the commands.
Streamlit, Altair, pydeck and pandas come from the optional `dashboard` extra; no module imports Streamlit at package import, so `gco` loads `server.py` and `container.py` without it.

| File | Description |
|------|-------------|
| `app.py` | Streamlit entrypoint: page set-up, the access-token check, the sidebar and the navigation |
| `app_pages/` | One two-line script per page, which renders its view (Streamlit runs these by path) |
| `views/` | One module per page (`overview`, `jobs`, `queue`, `inference`, `capacity`, `costs`, `platform`, `console`), each with a `render()` |
| `data.py` | `FleetData`, the dashboard's only path to AWS and the GCO API; no Streamlit |
| `ui.py` | Cached `load_*` readers, error cards, confirmations, toasts, the sidebar, the access-token gate and shared widgets |
| `frames.py` | API answers to pandas DataFrames |
| `charts.py` | DataFrames to Altair charts, the pydeck world map and the topology diagram |
| `submit.py` | The job submission dialog the Jobs and Queue pages share |
| `server.py` | Starts Streamlit with locked-down settings (`gco dashboard serve` and the image's `CMD`) and probes its health |
| `container.py` | The dashboard container (`gco dashboard start`, `stop`, `status`, `logs`): builds `Dockerfile.dashboard`, runs it locked down, and keeps the state file `~/.gco/dashboard.json` |
| `brand.py`, `regions.py` | Colours and the icon; Region names and map coordinates |
| `assets/`, `.streamlit/` | The offline world map, derived from the public-domain 1:110m land polygons of [Natural Earth](https://www.naturalearthdata.com/), and the light and dark themes |

### stacks/

[CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) stack deployment, destruction, and status: `StackManager`, which runs the `gco stacks` lifecycle, and the functions around it.
`from cli.stacks import ...` works for every name other code uses.

| File | Description |
|------|-------------|
| `__init__.py` | `StackManager`, assembled from the mixins below, `get_stack_manager`, and the re-exports |
| `base.py` | `StackManagerBase`: the manager's configuration, project root and run-scoped CDK settings; the strict-mode callback types; the package logger |
| `file_locks.py` | Interprocess file locks (`flock` on POSIX, `msvcrt` on Windows) with an announced, bounded wait |
| `assets.py` | The generated Lambda assets: their build manifest and digests, published file modes, per-asset locks and atomic publication; the checkout readability preflight |
| `asset_builds.py` | Building each generated Lambda asset (pip, a Docker context, `npm ci`) and syncing the shared Lambda sources; `prepare_cdk_assets` and `cdk_asset_consumer` |
| `cdk_json.py` | The cdk.json transaction lock, `serialize_cdk_json` and atomic writes |
| `feature_toggles.py` | `get_*_config` and `update_*_config` for the cdk.json feature blocks (FSx, PCS, HyperPod, EKS endpoint, Valkey, Aurora, analytics, cluster observability) |
| `ordering.py` | Stack classification by name, `get_stack_deployment_order`, `get_stack_destroy_order` and the destroy phases |
| `addons.py` | Add-on status records read from SSM (`read_addon_status`) |
| `regions.py` | The Region each stack is deployed to and destroyed in; orphaned regional API bridges |
| `cdk_cli.py` | Finding, running and stopping the CDK CLI; `list_stacks`, `synth` and `diff`; the CDK version-mismatch hint |
| `cloudformation.py` | Stack state reads, settle and delete waits, deletion by stack ID, `StackInfo` |
| `deploy_diagnostics.py` | The stuck-stack pre-check and the report of a failed deploy |
| `bootstrap.py` | CDK bootstrap: the `CDKToolkit` stack of each Region |
| `change_sets.py` | Strict deployments through prepared, checkpointed change sets |
| `ecr.py` | ECR replication-rule fences, the pre-deploy image mirror, and the lifecycle policy of each regional Region's project repositories |
| `deploy.py` | Deploying one stack, reconciled with CloudFormation |
| `destroy.py` | Destroying one stack, the analytics stack included |
| `cleanup_backup.py` | Teardown: the recovery points in the global stack's backup vault |
| `cleanup_iam.py` | Teardown: the bastion IAM role and profile, and stack roles held in instance profiles |
| `cleanup_logs.py` | Teardown: the log groups services create outside CloudFormation |
| `cleanup_network.py` | Teardown: bastions, orphaned network interfaces and EKS security groups |
| `cleanup_parameters.py` | Teardown: the SSM parameters no stack owns (traffic dial, add-on bookkeeping) |
| `cleanup_volumes.py` | Teardown: the EBS volumes a destroyed cluster left behind |
| `orchestrated_deploy.py` | `gco stacks deploy-all`: every stack in dependency order |
| `orchestrated_destroy.py` | `gco stacks destroy-all` and the teardown of `gco upgrade`: every stack in reverse order, with the cleanup sweeps |

## Installation

```bash
pip install -e .        # Development (editable)
pipx install -e .       # CLI-only usage
```

## Reference

See [CLI Reference](../docs/CLI.md) for the full command documentation.

## Control-Flow Diagrams

Auto-generated flowcharts for the most branchy CLI entry points (job
submission, inference deploys, orchestrated stack deploy/destroy, image
build/push/mirror, Studio login) live under `diagrams/code_diagrams/cli/`.
The generated [flowchart index](../diagrams/code_diagrams/README.md#cli) is
the complete, always-current list; this README deliberately does not
repeat it.

Regenerate with `python diagrams/generate.py --code-only` after editing a
charted function (see the [quick reference](../diagrams/README.md#quick-reference)).
