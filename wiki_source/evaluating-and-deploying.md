# Evaluating & deploying

Want to run it right now? [Get started](get-started.md) is the
command-by-command fast path. This page is for the questions that come before
and after that: what a deployment needs, what it costs, what you can change,
and how it is upgraded and removed. The
[Quick Start Guide](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/QUICKSTART.md)
remains the authoritative walkthrough, and the
[official AWS Solutions Guidance](https://docs.aws.amazon.com/solutions/eks-automode-clusters-with-global-capacity-orchestrator-on-aws/)
is a one-page summary of the benefits and reference architecture to share
while you evaluate.

## What you need

- **Recommended path:** a container runtime (Docker, Finch, Podman, or
  Colima) and AWS credentials. The CLI container ships everything else —
  Python, Node.js, CDK, kubectl, and the AWS CLI at pinned versions — so you
  skip dependency resolution entirely.
- **Host installs are the advanced path.** GCO pins exact versions of many
  Python packages; the Quick Start's
  [host-install section](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/QUICKSTART.md#installing-on-your-host-instead-advanced)
  covers the clean-virtualenv route and its known caveats.
- **An AWS account you can create infrastructure in.** One deployment is one
  AWS partition (`aws`, `aws-cn`, `aws-us-gov`, or `aws-eusc`); one Region or
  any number of them inside it.

## One Region or many

You choose the Regions. The shipped `cdk.json` deploys one workload Region
(`us-east-1`) with the control plane in `us-east-2`; list more under
`deployment_regions.regional` when you want them, or point the control plane
at the workload Region to keep everything in one. GCO runs work only in the
Regions you deploy, a job runs in the Region its submission names, and
placement by capacity (`--auto-region`) happens only when you ask for it.
Work that has to stay in one Region — its data, a Capacity Block or
reservation, a residency rule — runs on a one-Region deployment with the same
API, schedulers and inference serving.
[Choosing Where Work Runs](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/CONCEPTS.md#choosing-where-work-runs)
has the table of how each submission path arrives at its Region, and what to
set for Region-bound work.

## The lifecycle

| Phase | What happens | Command |
| --- | --- | --- |
| **Deploy** | One CDK app stands up the global control plane and every Region in `cdk.json`; CDK bootstrap is automatic. *Billable resources exist from here.* Helm charts converge asynchronously afterwards (10–30+ minutes) and never roll back the cluster. | `gco stacks deploy-all -y` |
| **Operate** | Submit jobs by SQS, REST API, or the global queue to the Region you name (or `--auto-region`, to have GCO pick one by capacity); deploy inference endpoints; watch the fleet. | `gco jobs …`, `gco inference …`, `gco status` |
| **Grow or shrink** | Add or remove workload Regions in `cdk.json` and redeploy — down to zero Regions, which leaves only the control plane running. | `gco stacks regions add <region>` |
| **Upgrade** | Move the checkout, the local install, the CLI image, and every deployed stack to the latest tagged release in one pass. The regional stacks are recreated, so the procedure starts with staging regional data in each Region's persistent bucket or the cluster-shared bucket — read [docs/UPGRADING.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/UPGRADING.md) first. `gco upgrade --in-place` (opt-in) updates the stacks through change sets instead and stops before one that would delete or replace a stateful resource. | `gco upgrade` |
| **Tear down** | Destroy every stack in dependency order with best-effort cleanup of the resources CloudFormation leaves behind. | `gco stacks destroy-all -y` |

Prefer to let an agent drive? `gco autopilot` launches Claude Code by
default; `gco autopilot --engine codex` launches OpenAI Codex and
`gco autopilot --engine opencode` launches OpenCode. All three run on
Amazon Bedrock with the GCO MCP server and recommended companions wired in —
so you can deploy, check capacity, and submit jobs conversationally. See
[docs/AUTOPILOT.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/AUTOPILOT.md).

![Listing deployed CDK stacks via natural language through the GCO MCP server](assets/images/gco_mcp_list_stacks.png)

*What a deployed platform looks like from an agent session: listing the CDK
stacks via the GCO MCP server.*

## What it costs

The README's
[sample cost table](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/README.md#sample-cost-table)
breaks down a single-region deployment with default settings: a fixed
platform cost dominated by the EC2 nodes that run GCO's own services, the
EKS cluster and the NAT gateways, with GPU instances the real driver of
spend. Spot capacity costs less than On-Demand by a margin that differs by
instance type and changes by the hour; `gco capacity spot-prices` shows the
history. Optional services (FSx, Valkey, Aurora, the analytics
environment) add cost only when enabled, and multi-region deployments scale
linearly. The table carries its own pricing date; read the numbers there
rather than here.

## What you can customize

Deployment configuration is a single file: `cdk.json` defines the regions,
features, and thresholds. The
[Customization Guide](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/CUSTOMIZATION.md)
is the reference for all of it — deployment regions (one or many: any
SDK-known region in one partition, no count limit), endpoint access modes, GPU NodePool instance
types and spot preferences, security policy toggles, Helm chart
configuration, and the optional storage and data services. Most optional
features follow the same pattern: off by default, enabled with one toggle,
zero cost until enabled.

## Where to go next

- [QUICKSTART.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/QUICKSTART.md)
  — the full step-by-step walkthrough
- [docs/CUSTOMIZATION.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/CUSTOMIZATION.md)
  — every knob, from regions to NodePools to feature toggles
- [docs/CLI.md](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/blob/main/docs/CLI.md)
  — the complete command reference
- [What you can run](what-you-can-run.md) — the workload catalog this
  platform serves
