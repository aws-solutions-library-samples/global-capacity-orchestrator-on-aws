# Images

Screenshots and visual assets for Global Capacity Orchestrator (GCO) documentation.
The reference architecture figures here are drawn by [`diagrams/reference_diagrams/`](../diagrams/reference_diagrams/README.md); the generated infrastructure diagrams live under [`diagrams/infra_diagrams/`](../diagrams/infra_diagrams/README.md) and the generated code flowcharts under [`diagrams/code_diagrams/`](../diagrams/code_diagrams/README.md).
Every architecture image in the repository has a generator, which is what keeps it from drifting from the code.

## Table of Contents

- [Project Logo](#project-logo)
- [Reference Architecture Diagrams](#reference-architecture-diagrams)
- [MCP Server Screenshots](#mcp-server-screenshots)
- [Dashboard Screenshots](#dashboard-screenshots)
- [In-Cluster Monitoring Screenshots](#in-cluster-monitoring-screenshots)
- [Platform Add-on Screenshots](#platform-add-on-screenshots)
- [SageMaker Studio Screenshots](#sagemaker-studio-screenshots)
- [Case Study Charts](#case-study-charts)

## Project Logo

The mark is a G whose crossbar doubles as a radar sweep, with an orange C and a dot (the O) nested inside: the project's initials, and the capacity search it runs across regions.

| Image | Use |
|-------|-----|
| [gco-logo.svg](gco-logo.svg) | The mark for light backgrounds; the README header's default image |
| [gco-logo-dark.svg](gco-logo-dark.svg) | The same mark recoloured for dark backgrounds; the README header in GitHub's dark mode |
| [gco-icon.svg](gco-icon.svg) | The mark on a dark rounded tile, which reads on light and dark backgrounds; the wiki's header logo and favicon |

The orange is the wiki theme's deep orange: `#F4511F`, or `#FF6E42` on dark backgrounds.
The ink is `#171B26`, or `#F2F4F7` on dark backgrounds.
Every file is drawn from filled paths and rectangles only, and is listed with a size limit in the SVG content policy, [`.github/scripts/validate_svg_assets.py`](../.github/scripts/validate_svg_assets.py).
Edit the path data directly and keep to the policy's elements and attributes; exports from drawing tools usually add groups, transforms, styles or editor namespaces, which the policy rejects.

## Reference Architecture Diagrams

Three figures tell the platform's story at three levels: every Region, one Region, and the security controls on a request.
[`diagrams/reference_diagrams/`](../diagrams/reference_diagrams/README.md) draws them and is their only source, so change a figure there and never by editing its SVG.
`python diagrams/generate.py --check` compares each file byte for byte with what the generator draws.
The regional figure lists the NodePools and the `gco-system` services it reads from the [Kubernetes manifests](../lambda/kubectl-applier-simple/manifests/README.md), so adding, renaming or removing one makes the committed figure stale.
A badge number in a figure is a step in the numbered list beside that figure in the top-level README, and [`tests/test_reference_diagrams_generator.py`](../tests/test_reference_diagrams_generator.py) holds each figure and its list to the same count.

| Asset | View | Provenance / update path |
|-------|------|--------------------------|
| [gco-architecture-multi-region.svg](gco-architecture-multi-region.svg) | Multi-Region reference architecture | Generated; regenerate with `python diagrams/generate.py --reference-only` |
| [gco-architecture-regional.svg](gco-architecture-regional.svg) | Regional EKS architecture | Generated from the NodePool and platform service manifests; same command |
| [gco-architecture-security.svg](gco-architecture-security.svg) | Security controls and request flow | Generated; same command |
| [`diagrams/infra_diagrams/`](../diagrams/infra_diagrams/README.md) | CDK-derived stack and aggregate topology | Reproducible structure via `python diagrams/generate.py --infra-only` |
| [`diagrams/code_diagrams/`](../diagrams/code_diagrams/README.md) | Per-function control flow | Keyed to the charted code; stale charts regenerate with `python diagrams/generate.py --code-only` |

## MCP Server Screenshots

Screenshots demonstrating the GCO MCP server integration with Kiro.
Tool counts shown inside historical screenshots are illustrative; the live, feature-flag-aware counts are documented in [`gco_mcp/README.md`](../gco_mcp/README.md).

| Image | Description |
|-------|-------------|
| [gco_mcp_kiro.png](gco_mcp_kiro.png) | GCO MCP server connected in Kiro |
| [gco_mcp_list_stacks.png](gco_mcp_list_stacks.png) | Listing deployed [CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) stacks via natural language |
| [gco_mcp_check_capacity.png](gco_mcp_check_capacity.png) | Checking GPU capacity for g5.xlarge in us-east-1 |
| [gco_mcp_calculating_pi.png](gco_mcp_calculating_pi.png) | Using the MCP server to write a PI calculation manifest, run it on available capacity, and print the logs |
| [pi_calculation_manifest.png](pi_calculation_manifest.png) | The PI calculation Kubernetes Job manifest |
| [gco_mcp_ai_recommend.png](gco_mcp_ai_recommend.png) | Using the MCP capacity recommendation tool |
| [gco_mcp_cost_summary.png](gco_mcp_cost_summary.png) | Viewing a cost summary via natural language |

## Dashboard Screenshots

The local web dashboard `gco dashboard` runs ([`docs/DASHBOARD.md`](../docs/DASHBOARD.md)).

| Image | Description |
|-------|-------------|
| [gco_dashboard_fleet.png](gco_dashboard_fleet.png) | The Fleet page in the dark theme: a three-Region deployment's world map with each Region's health and load, the headline numbers and per-Region utilization. Captured from a live deployment with every identifier hidden |

## In-Cluster Monitoring Screenshots

The self-hosted observability UIs, all reached through
`gco monitoring open` (ClusterIP services, no public endpoints — see
[`docs/MONITORING.md`](../docs/MONITORING.md)). The Grafana dashboards and the
OpenCost UI are captured by
[`scripts/capture_monitoring_screenshots.py`](../scripts/capture_monitoring_screenshots.py).

| Image | Description |
|-------|-------------|
| [mlflow-ui.png](mlflow-ui.png) | MLflow tracking server run view — the run logged by [`examples/mlflow-tracking-job.yaml`](../examples/mlflow-tracking-job.yaml), with its metric, parameters, and Finished status |
| [grafana-services.png](grafana-services.png) | GCO Services dashboard — per-service request rate and p95 latency |
| [grafana-schedulers.png](grafana-schedulers.png) | GCO Schedulers and Queues dashboard — pending pods, Kueue workloads, active Jobs |
| [grafana-keda.png](grafana-keda.png) | GCO KEDA Autoscaling dashboard — active scalers and scaler errors |
| [grafana-gpu-dcgm.png](grafana-gpu-dcgm.png) | GCO GPU (DCGM) dashboard — per-GPU utilization, framebuffer, temperature, power |
| [grafana-cost.png](grafana-cost.png) | GCO Cost dashboard — cluster and projected monthly cost, node and namespace splits |
| [opencost-ui.png](opencost-ui.png) | Native OpenCost UI — cost allocation table with per-namespace efficiency |

## Platform Add-on Screenshots

The dashboards of the opt-in platform add-ons, both reached through
`gco gitops open` and `gco crossplane open` (ClusterIP services, no public
endpoints). The kind CI job `integration:kind:platform-addons` captures them
with the code behind `gco gitops screenshot` and `gco crossplane screenshot`,
once the example workloads have run, and uploads them as the
`platform-addon-dashboards` artifact; these copies come from that artifact
(see [`.github/CI.md`](../.github/CI.md#the-platform-add-ons-against-the-real-charts)).

| Image | Description |
|-------|-------------|
| [argocd-ui.png](argocd-ui.png) | Argo CD Applications view — the `gco-gitops-hello` Application from [`examples/argocd-gitops-job.yaml`](../examples/argocd-gitops-job.yaml), repointed at the commit under test, Synced and Healthy in the `gco-tenants` project ([`docs/GITOPS.md`](../docs/GITOPS.md)) |
| [crossview-dashboard.png](crossview-dashboard.png) | Crossview dashboard — the BatchJob API from [`examples/crossplane-batch-api.yaml`](../examples/crossplane-batch-api.yaml) (one XRD, one Composition, the go-templating Function) and the `gco-crossplane-hello` composite resource from [`examples/crossplane-batch-job.yaml`](../examples/crossplane-batch-job.yaml), Synced and Ready ([`docs/CROSSPLANE.md`](../docs/CROSSPLANE.md)) |

## SageMaker Studio Screenshots

Screenshots of the GCO analytics environment running in [SageMaker](https://docs.aws.amazon.com/sagemaker/latest/dg/whatis.html) Studio.

| Image | Description |
|-------|-------------|
| [sagemaker_studio_landing_screen.png](sagemaker_studio_landing_screen.png) | SageMaker Studio landing screen after login via `gco analytics studio login` |
| [sagemaker_studio_jupyterlab_app.png](sagemaker_studio_jupyterlab_app.png) | JupyterLab app running inside a Studio space |
| [sagemaker_studio_jupyterlab_landing_page.png](sagemaker_studio_jupyterlab_landing_page.png) | JupyterLab landing page with file browser and launcher |
| [sagemaker_studio_cloning_gco_in_jupyter.png](sagemaker_studio_cloning_gco_in_jupyter.png) | Cloning the GCO repository from a JupyterLab terminal |
| [sagemaker_studio_emr_serverless.png](sagemaker_studio_emr_serverless.png) | [EMR Serverless](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/emr-serverless.html) application visible from the Studio Data panel |
| [sagemaker_studio_canvas_data_wrangler.png](sagemaker_studio_canvas_data_wrangler.png) | SageMaker Canvas Data Wrangler when the `canvas` sub-toggle is enabled |
| [sagemaker_studio_mlflow.png](sagemaker_studio_mlflow.png) | SageMaker Studio MLflow application visible from the MLflow panel |

## Case Study Charts

Charts from the AWS Startups case study
[Manifold Bio accelerates protein design with mBER-2 using Global Capacity Orchestrator on AWS](https://startups.aws.com/learn/manifold-bio-accelerates-protein-design-with-mber-2-using-global-capacity-orchestrator-on-aws),
reproduced here with attribution and shown in the top-level README's "In
production at Manifold Bio" section and on the wiki's home page. They are the
case study's figures, unchanged: their source is that page, not this
repository, so replace a file only with a newer copy from it.

| Image | Description |
|-------|-------------|
| [manifold-bio-gpus-across-regions.jpg](manifold-bio-gpus-across-regions.jpg) | The 4,540 GPUs Manifold Bio held at one moment across nine AWS Regions, by Region and GPU type |
| [manifold-bio-regatta-scaling.jpg](manifold-bio-regatta-scaling.jpg) | The GPUs Regatta held by Region during one campaign, including 2,018 added in 28.5 minutes |
