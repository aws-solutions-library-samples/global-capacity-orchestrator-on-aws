# Capacity

GPU capacity checking, region recommendation, and AI-powered advisory. This package provides the intelligence behind `gco capacity` commands.

## Table of Contents

- [Architecture](#architecture)
- [Files](#files)
- [How Region Recommendation Works](#how-region-recommendation-works)
- [Capacity Providers](#capacity-providers)
- [Adding a New Signal](#adding-a-new-signal)

## Architecture

Three layers, each building on the previous:

```text
CapacityChecker (single-region AWS queries)
    ↓
MultiRegionCapacityChecker (cross-region aggregation + weighted scoring)
    ↓
BedrockCapacityAdvisor (AI-powered natural language recommendations)
```

## Files

| File | Description |
|------|-------------|
| `checker.py` | Single-region capacity checker. Queries [EC2](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/concepts.html) spot placement scores, spot price history, on-demand availability, instance type specs, and Capacity Block offerings. Also manages reserved capacity end to end: On-Demand Capacity Reservations (list/find/create/cancel, with parallel multi-region search and On-Demand pricing) and [Capacity Blocks](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-capacity-blocks.html) (search/purchase). |
| `blocks.py` | Pure primitives shared by the reserved-capacity flows: Capacity Block duration math, instance-type alias normalization, per-hour / per-GPU-hour pricing (offerings and ODCRs), and offering/reservation de-dup, sort, and rank helpers. |
| `training_plans.py` | [SageMaker Training Plan](https://docs.aws.amazon.com/sagemaker/latest/dg/reserve-capacity-with-training-plans.html) lookups behind `gco capacity find-training-plans` and `training-plans`: `search_offerings()` fans `SearchTrainingPlanOfferings` out across Regions and ranks the offerings cheapest per instance-hour first; `list_plans()` pages `ListTrainingPlans` with the account's reserved capacity. Instance types take the Capacity Block aliases and gain the `ml.` prefix; one Region's error is recorded while the others answer, and only when every Region refuses does the lookup raise. Read-only: purchasing a plan stays a console or `aws sagemaker create-training-plan` action. |
| `multi_region.py` | Cross-region aggregation. Queries each deployed region in turn, computes weighted scores (spot placement, spot-to-on-demand price ratio, queue depth, GPU utilization, running jobs, Capacity Block trend), and ranks regions. With `backend="hyperpod"` or `"pcs"` it ranks only the Regions running that backend, on the backend's own capacity (below), and raises `NoEligibleRegionError` when none does. |
| `backends.py` | Per-Region [SageMaker HyperPod](https://docs.aws.amazon.com/sagemaker/latest/dg/sagemaker-hyperpod.html) and [AWS PCS](https://docs.aws.amazon.com/pcs/latest/userguide/what-is-service.html) capacity as the operator's credentials can see it, without a node inventory: for HyperPod the cluster the stack's `HyperpodClusterName` output names (`DescribeCluster`: status, each instance group's type and current/target counts) with the GPU count of each `ml.*` type taken from EC2's description of its EC2 twin; for PCS the cluster behind `PcsClusterId` (`GetCluster`), its compute node groups' scaling bounds and purchase options (`ListComputeNodeGroups`/`GetComputeNodeGroup`, the login group excluded), the instances PCS has launched for them (the `aws:pcs:compute-node-group-id` tag) and Slurm's pending/running jobs and idle nodes through the regional API's `/api/v1/slurm/status?backend=pcs`. Each source fails on its own as a named missing signal. |
| `launch_outlook.py` | The EC2 launch outlook the PCS ranking adds to each Region's score: for every compute node group that can still launch, the signal its purchase option matches (the Spot placement score of the instance pool its types belong to for `SPOT`, `CapacityChecker.estimate_on_demand_capacity` for `ONDEMAND`, none for a group that launches into its own reservation), the best group deciding. Each pool's score is asked once per Region and ranking; a signal that cannot be read is listed in `not_known` and never counts as poor; a group whose maximum is unknown is read, since it may still launch; a Region with an idle Slurm node is not read, unless the ranking is shape-aware (`--instance-type`, `--gpu-count`), which reads only the matching groups and type. |
| `placement.py` | What a job manifest asks of a Region before `--auto-region` picks one: whether it is routed to HyperPod (`gco.job_admission.hyperpod_routing`, the same definition the manifest processor uses) and the `nvidia.com/gpu` it requests across its pod specs, replicas weighted. `gco jobs submit-sqs` reads its manifest, `gco templates run` the rendered template, and `gco dag run` every step (`pipeline_placement`: the largest step, since steps run one at a time). |
| `data_locality.py` | Where a job's input data is and what moving it costs, behind `--data` and `--dataset`: a bucket's Region from the `x-amz-bucket-region` header of `HeadBucket` (sent with a 403 too), a prefix's size from a listing bounded to 10 pages, a `gco datasets` dataset's complete copies (`cli.datasets.dataset_locations`) and manifest size, and the standard inter-Region price per GB from the [AWS Price List](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-price-list-query-api.html) (`AWSDataTransfer`, cached per Region pair). It turns them into per-Region transfer costs (each input from its cheapest copy), the basis they are compared on and the reason phrases; a read that fails leaves that fact unknown, with a note, and never fails the ranking. |
| `data_movement.py` | The advisory check behind the cdk.json `data_movement_check` block: each input's classification from one tag on its S3 bucket (a dataset's from the bucket it was copied from), and `viable`, `may not move` or `unknown` for each Region. Only `may not move` leaves a Region out of the ranking and of `stay-or-move`. It enforces nothing (ADR 0009). |
| `stay_or_move.py` | Whether to wait for capacity where a job's data is or move the data, behind `gco capacity stay-or-move`: per Region, the transfer and the copy's S3 Standard storage (`data_locality.py`), the instances' On-Demand price or the upfront fee of the earliest Capacity Block, and the wait at the caller's daily delay cost plus, when the data would be archived or deleted after the job, the S3 Standard storage it holds (S3 and S3 Glacier Deep Archive prices from the AWS Price List, cached per Region). It adds each move's break-even wait against staying and the cheapest option once the wait is known; an unknown price leaves what needs it unknown. |
| `runai.py` | Read-only GPU capacity from an [NVIDIA Run:ai](https://run-ai-docs.nvidia.com/api) control plane behind `gco capacity runai`: one OAuth 2.0 token exchange and GET requests on the routes declared in `gco/config/runai_api_contract.json` (clusters, node pools, nodes, project quotas, `TOTAL_GPUS`/`ALLOCATED_GPUS`/`FREE_GPUS` telemetry), paged 500 at a time. One row per cluster and node pool with `whole_gpus_upper_bound`, the GPU models matched to EC2 families through the accelerator catalog's `gpu_model`, project quota headroom, and `observed_at`/`valid_until`; an unreported value is `null`, never 0, and a 403 is an error. Configured from `GCO_RUNAI_*` environment variables only; no GCO job path imports it, and its rows never enter the Region ranking (see `docs/RUNAI.md`, ADR 0006). |
| [`providers/`](providers/README.md) | The capacity provider interface behind `gco capacity providers` and `gco capacity provider NAME`: the contract of a read-only capacity source, the registry of GCO's own providers and those installed packages register in the `gco.capacity_providers` entry-point group, and the built-in `runai` provider over `runai.py`. |
| `advisor.py` | AI-powered recommendations via Amazon Bedrock. Gathers capacity data from all regions and sends it to an LLM for analysis with workload-specific context. |
| `models.py` | Data models — `CapacityEstimate`, `SpotPriceInfo`, `InstanceTypeInfo`, and `instance_type_info_from_ec2()` which maps a `DescribeInstanceTypes` record onto it. No checked-in instance specification table: characteristics are always resolved live. |
| `__init__.py` | Package exports and `compute_weighted_score()` utility. |

## How Region Recommendation Works

When you run `gco capacity recommend-region -i g5.xlarge`:

1. `MultiRegionCapacityChecker` discovers the deployed regional stacks and reads each region's cluster telemetry, one region after another: queue depth and running jobs from the job queue (SQS), GPU utilization from Container Insights
2. For the requested instance type it then asks `CapacityChecker`, region by region, for the spot placement score, the spot-to-on-demand price ratio, and the Capacity Block offering trend
3. Each signal is normalized to 0–1 (0 = best) and multiplied by a weight
4. Regions are ranked by composite score (lower = better); regions missing queue or GPU telemetry rank behind regions that report it
5. The top region is returned with a breakdown of why it scored best

`--backend hyperpod` and `--backend pcs` replace steps 2–4 with the backend's own ranking (`backends.py` reads the signals; `multi_region.py` scores them, lower is better):

- **HyperPod**: only Regions whose stack publishes a HyperPod cluster qualify (with `--instance-type`, only those with an instance group of that type).
  1000 points for each of: a cluster that is not `InService` with every group at its target count, a GPU pool known to be smaller than `--gpu-count`, a cluster SageMaker could not describe, a missing job-queue signal; then `queue depth × 10 + running jobs × 5` for the Region's shared job queue.
  Ties go to the larger GPU pool, then more nodes, then the Region name.
  Busy GPUs on HyperPod nodes are not visible from outside the cluster (the CloudWatch agent does not run on them and Kueue's usage has no API route), so the pool size and the Region's queue stand in for load.
- **PCS**: only Regions whose stack publishes a PCS cluster qualify.
  1000 points for a cluster that is not `ACTIVE` and for each source that could not be read, 500 when the compute node groups are at their maximum with no idle Slurm node, then `pending Slurm jobs × 10 + running Slurm jobs × 5`.
  A Region with no idle Slurm node then adds its EC2 launch outlook (`launch_outlook.py`): 250 when poor and 100 when fair, as much as 25 and 10 pending jobs; a good or unknown outlook adds nothing.
  Ties go to the larger headroom (instances the `ACTIVE` node groups may still launch), then more idle nodes, then the Region name.
  With `--instance-type` or `--gpu-count` only the node groups that launch that shape count, for the headroom, the 500 and the launch outlook, and an idle node does not spare the outlook read.
  The Region's EKS job queue plays no part.

`gco jobs submit-sqs --auto-region`, `gco templates run --auto-region` and `gco dag run --auto-region` read the work first (`placement.py`) and use the HyperPod ranking for work routed to HyperPod; `gco slurm submit --auto-region` uses the PCS ranking.
All of them fail when no Region runs the backend rather than queueing work where it could never start.

**Input data** (`--data`, `--dataset`) is a signal of its own, read by `data_locality.py` and added after the capacity score in both EKS rankings (`_weigh_data` in `multi_region.py`):

- Each Region's term is `data_weight` (default 0.25) times its transfer cost relative to the costliest Region ranked: 0 for a Region that holds every input, the whole weight for the costliest.
- The cost is the estimated USD when every size and price is known, else the GB to move, else the number of inputs to move; an input whose Region is unknown adds nothing.
- The weighted score runs 0 to 1, so the term is added as it is; the simple ranking's load points get it converted at the GPU-utilization rate both rankings share (`SIMPLE_POINTS_PER_WEIGHT`: 100 points for 0.15), about 167 points at the default weight.
- The re-rank is a stable sort on the missing-signal count and the new score, so incomplete telemetry still ranks last and ties keep the capacity order.
- The HyperPod and PCS rankings are not reordered: `_attach_data` reports the same numbers on them.

`gco capacity stay-or-move` (`stay_or_move.py`) asks the question the ranking does not: whether to wait for capacity in the Region holding the data rather than move the data at all.
It prices each option as moving + compute + days until the job starts × the cost of a day's wait, and a move's break-even wait is its start plus its extra cost over that daily cost.
When only storage prices the wait, the data's size cancels out of the break-even; a fixed delay cost makes it grow with the data.

The On-Demand estimate of `gco capacity check` and `gco capacity recommend` (`CapacityChecker._estimate_on_demand_capacity`) has no On-Demand availability API to ask.
It looks first at the account's own launches: the [launch outcomes](../../lambda/capacity-poller/README.md#launch-outcomes) the capacity poller records from CloudTrail `CreateFleet` events.
When the last two hours of the type's history in the Region hold On-Demand capacity failures and no On-Demand launch, the estimate is `low`; launches and no failure make it `high`.
Anything else, including no history, leaves the market signals to decide (`_assess_on_demand_availability`: Spot placement score, Spot-to-On-Demand price ratio, price stability, Availability Zone coverage), and `details.availability_source` names which one did.
`CapacityChecker.estimate_on_demand_capacity` is the same estimate for a caller that already holds the type's pool scores: the PCS launch outlook passes the scores it asked for once per Region and pool, and the estimate asks for none of its own.

## Capacity Providers

A capacity source that GCO does not schedule (a partner's scheduler, an on-premises cluster, another cloud) can be read through [`providers/`](providers/README.md) without a change to GCO: a Python package registers a provider in the `gco.capacity_providers` entry-point group, `gco capacity providers` lists it and `gco capacity provider NAME` runs it.
Run:ai is the built-in provider `runai`.
A provider's rows are observations only, like Run:ai's: only `cli/commands/capacity_cmd.py` imports `providers/`, so no ranking code reads them and they never enter the Region ranking above ([ADR 0008](../../docs/adr/0008-capacity-provider-interface.md)).

## Adding a New Signal

1. Add the data collection to `checker.py` (e.g. a new AWS API call)
2. Include it in the `CapacityEstimate` model in `models.py`
3. Add normalization and weighting in `multi_region.py`'s `compute_weighted_score()`
4. Update the [Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/what-is-bedrock.html) prompt in `advisor.py` if the signal should influence AI recommendations
