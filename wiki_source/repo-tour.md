# Repo tour

Every top-level directory carries its own README — this page tells you which
door to open. Descriptions below are the packages' own words, condensed.

## The deployable platform

- [`gco/`](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/gco/README.md)
  — CDK infrastructure stacks, the Kubernetes services that run inside the
  EKS clusters, data models, and configuration. `gco/stacks/` defines the
  cloud infrastructure; `gco/services/` holds the in-cluster microservices
  (health monitor, manifest processor, queue processor, inference monitor,
  inference proxy, cost monitor).
- [`lambda/`](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/lambda/README.md)
  — AWS Lambda functions powering the infrastructure layer: cluster
  operations, API routing, security, and cross-region coordination. Deployed
  by the CDK stacks.
- [`service_images/`](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/service_images/README.md)
  — `Dockerfile.service`, the one Dockerfile behind all six Kubernetes
  service images: a shared builder stage, a shared distroless `runtime` stage
  built on a scratch root filesystem, and one final stage per service. The
  services are discovered from its stages, so an image cannot go unbuilt or
  unscanned. (`Dockerfile.dashboard` at the repository root is the same build
  for the local dashboard, never deployed.)
- `app.py` and `cdk.json` — the CDK app entry point and the deployment
  configuration (regions, features, thresholds).

## The interfaces

- [`cli/`](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/cli/README.md)
  — the `gco` command-line interface for managing infrastructure, jobs,
  inference endpoints, and operations. Reference:
  [docs/CLI.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/CLI.md).
- [`cli/dashboard/`](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/tree/main/cli/dashboard)
  — the local web dashboard `gco dashboard` serves, a Streamlit app on the
  same managers and API client as the CLI. Guide:
  [docs/DASHBOARD.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/DASHBOARD.md).
- [`gco_mcp/`](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/gco_mcp/README.md)
  — an MCP server exposing the CLI and the whole project (docs, examples,
  source, manifests) as tools for LLM interaction. Some tool groups are
  gated behind opt-in feature flags.

![Using the MCP server to write a PI calculation manifest, run it on available capacity, and print the logs](assets/images/gco_mcp_calculating_pi.png)

*The MCP server end to end: writing a manifest, running it on available
capacity, and pulling the logs — without leaving the editor.*

## The material you'll use daily

- [`examples/`](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/README.md)
  — self-contained, ready-to-submit Kubernetes manifests for every workload
  category: GPU jobs, TrainJobs, gang scheduling, Ray, Slurm, KEDA, storage,
  inference servers, DAG pipelines, and more.
- [`docs/`](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/README.md)
  — the guide corpus: concepts, architecture, CLI and API references,
  customization, per-scheduler guides, runbooks, and maintenance. Its README
  is the index with suggested reading orders.
- [`images/`](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/images/README.md)
  — screenshots and visual assets (this wiki serves them too).
- [`demo/`](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/demo/README.md)
  — the demo starter kit: recorded CLI demos (GIFs with their asciinema
  sources), the walkthroughs behind them, and the scripts that re-record
  them.

## The engineering scaffolding

- [`tests/`](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/tests/README.md)
  — the pytest + BATS suite, organized by component; every test module is
  registered and described in its README.
- [`scripts/`](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/scripts/README.md)
  — utility scripts for development, testing, and operations (CI-only
  scripts live under `.github/scripts/`).
- [`.github/`](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/.github/CI.md)
  — workflows, composite actions, scanner configs, and templates, all
  documented in `.github/CI.md` (see
  [How we build & test](build-and-test.md)).
- [`wiki_source/`](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/wiki_source/README.md)
  — the source of this site. Its README describes every page and the whole
  pipeline behind it: the staging step that assembles the pages, the images
  and the API spec sheets into one source tree, the strict Zensical build, the
  gate on every PR, and the GitHub Pages deploy that merges in the coverage
  reports after each `main` run.
- [`diagrams/`](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/tree/main/diagrams)
  — auto-generated architecture diagrams, code flowcharts, and the API spec
  sheets, regenerated from the CDK app, the source, the HTTPRoute manifest
  and the FastAPI applications so they track reality. The spec sheets — the
  two API Gateways, the in-cluster Gateway and the four services — are this
  wiki's [API reference](api/README.md), whose index embeds a diagram of how
  those surfaces fit together; the interactive Swagger UI consoles live at
  [/swagger/](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/swagger/).

## Suggested first hour

1. Skim the
   [README](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/README.md)
   top-to-bottom — it is the project's front page for a reason.
2. Read
   [docs/CONCEPTS.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/CONCEPTS.md)
   for the mental model, then browse
   [examples/](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/examples/README.md)
   to see the workload surface.
3. Open the package README closest to what you want to change — each one
   orients you locally before you read code.
