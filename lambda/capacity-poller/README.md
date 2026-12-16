# Capacity Poller Lambda

The capacity poller is the data-collection half of the **Historical Capacity
Surface** - an **optional add-on to the GCO global stack** (not a separate
stack). The shipped `cdk.json` turns it on (`historical.enabled: true`); set
that flag to `false` to opt out. A `cdk.json` without a `historical` block, or
whose block leaves out `enabled`, deploys without it.

On a fixed [EventBridge](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-what-is.html) schedule (every 15 minutes by default) it snapshots
capacity signals for a watched set of instance types across the polled Regions
(the deployed ones, or `enabled_regions`, plus any `additional_regions`, which
need no cluster)
and writes them to the `{project}-capacity-history` [DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Introduction.html) table, which the
`gco capacity history` / `gco capacity predict` commands and the [Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/what-is-bedrock.html) advisor
read back.

## Table of Contents

- [How it fits in](#how-it-fits-in)
- [Configuration](#configuration)
- [Regions without a cluster](#regions-without-a-cluster)
- [What it records](#what-it-records)
- [Spot Placement Score collection](#spot-placement-score-collection)
- [History discontinuity](#history-discontinuity)
- [IAM permissions](#iam-permissions)
- [Cost model](#cost-model)
- [Local testing](#local-testing)

## How it fits in

This [Lambda](https://docs.aws.amazon.com/lambda/latest/dg/welcome.html), its DynamoDB table, the EventBridge schedule, and a dead-letter
queue are created by `GCOGlobalStack._create_capacity_poller()` (in
`gco/stacks/global_stack.py`) when `historical.enabled` is true. Folding it into
the global stack rather than a standalone stack lets it reuse the global stack's
DynamoDB encryption / point-in-time-recovery conventions and keeps the
deployment surface small. The handler itself is self-contained (boto3 + stdlib
only) and is packaged via `Code.from_asset("lambda/capacity-poller")`.

## Configuration

All knobs live under the `historical` block in `cdk.json`:

| Key | Default | Description |
|-----|---------|-------------|
| `enabled` | `true` in the shipped `cdk.json`, `false` when omitted | Deploy the add-on (table + poller + schedule). |
| `retention_days` | `90` | DynamoDB TTL window for snapshots. |
| `poll_interval_minutes` | `15` | EventBridge schedule cadence. |
| `capacity_block_duration_hours` | `24` | Short [Capacity Block](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-capacity-blocks.html) probe duration (soonest-available, 1-day block). |
| `capacity_block_long_duration_hours` | `1512` | Long Capacity Block probe duration in hours (63 days). Tracks extended-term block availability; set `0` to disable the long probe. |
| `spot_score_target_capacities` | `[1, 10, 50]` | Spot Placement Score target capacities snapshotted per instance pool. A subset selector over the supported set in `cli/capacity/history.py`: capacity `1` writes the original `spot_score` field, `N > 1` writes `spot_score_at_N`. |
| `watch_instance_types` | 79 NVIDIA GPU / AWS Neuron types | Instance types to snapshot. Must exactly match `gco/config/accelerator_catalog.json`; offline validation guards both `cdk.json` and the `ConfigLoader` fallback. |
| `enabled_regions` | `[]` (all deployed) | Regions to poll; when set, they replace the deployed Regions. |
| `additional_regions` | `[]` | Regions polled after the ones above, such as Regions with no cluster. Each must be in the global stack's partition. |

The Lambda reads these via environment variables `CAPACITY_HISTORY_TABLE_NAME`,
`WATCH_INSTANCE_TYPES`, `ENABLED_REGIONS`, `CAPACITY_HISTORY_RETENTION_DAYS`,
`CAPACITY_BLOCK_DURATION_HOURS`, and `CAPACITY_BLOCK_LONG_DURATION_HOURS`, plus
two values the stack serializes at synth time so their sources of truth stay
single: `SPOT_SCORE_TARGET_CAPACITIES` (the configured capacities paired with
their metric field names from `cli/capacity/history.py`) and `INSTANCE_POOLS`
(the Spot Placement Score pool catalog from `scripts/accelerator_catalog.py`,
in priority order). AWS accepts Capacity Block durations in 1-day increments up
to 14 days, then 7-day increments up to 182 days, so the long duration default
of 1512h (63 days = 9 weeks) is a valid block length.

## Regions without a cluster

The poller needs no cluster in a Region: it runs in the global stack and calls
each Region's EC2 API from there. To keep a history for Regions you have not
deployed to, for example to compare them before you add one, or for a
control-plane-only deployment with no `regional` Regions at all, list them in
`historical.additional_regions` and redeploy the global stack
(`gco stacks deploy <project>-global -y`):

```json
"historical": {
  "enabled": true,
  "additional_regions": ["eu-west-1", "ap-northeast-1"]
}
```

The poller covers the deployed Regions (or `enabled_regions`) first, then each
additional Region not already listed; `cdk synth` warns about a duplicate and
refuses a Region of another partition, which the poller could not reach.
A Region the account has not opted in to is skipped at run time and counted in
the run's summary. `gco capacity history`, `gco capacity predict --all-regions`
and the advisor read these Regions like any other.

Each run probes up to 16 Regions at once (`REGION_WORKERS` in `handler.py`),
each with its own EC2 client, because every Region has its own EC2 API rate
limits. CPU for request signing and parsing is about half of a Region's two
minutes at 256 MB, and Lambda scales CPU with memory, so the stack gives the
function 128 MB per polled Region (256 MB for one or two). A run then takes
a few minutes even when it polls every Region of the partition, well inside
its 14-minute timeout.

## What it records

Per `(instance_type, region)` per run: one pooled Spot Placement Score field
per configured target capacity (`spot_score` for capacity 1, `spot_score_at_10`
and `spot_score_at_50` by default), the `spot_pool` name those scores were
requested for, `spot_price`, `az_count`,
`capacity_blocks_available` / `capacity_blocks_total` (the short, soonest-available
block tier), and `capacity_blocks_long_available` / `capacity_blocks_long_total`
(the long-duration tier — e.g. a 63-day block — so history and alerting can tell
whether *extended-term* capacity exists, not just the soonest 1-day block).
(`queue_depth` is a cluster-level signal this EC2-only poller does not collect;
the store treats a missing metric as absent rather than zero. The long tier is
likewise omitted when `capacity_block_long_duration_hours` is `0`, and the
score fields and `spot_pool` are omitted when no score was obtained — a
refused, throttled, or unpooled snapshot never records a value.)

## Spot Placement Score collection

AWS documents that `GetSpotPlacementScores` needs **at least three instance
types** (or an `InstanceRequirements` shape) to return meaningful scores; a
single-type request returns misleadingly low values. The poller therefore
scores *instance pools* — reviewed sets of plausibly interchangeable types
(comparable accelerator class, per-instance accelerator memory, and CPU
architecture) declared as `INSTANCE_POOLS` in `scripts/accelerator_catalog.py`
and validated in CI alongside the watch lists. A snapshot records the score of
the first pool in catalog order containing its instance type, under the
`spot_pool` attribute. A pool score describes the fleet, not a per-type
guarantee — which is why the pool name and target capacity ride along with
every score. Watched types that belong to no pool (see
`UNPOOLED_INSTANCE_TYPES` in the catalog) still get price and Capacity Block
snapshots but deliberately no score.

Collection runs in phases:

1. **Region enablement.** Each configured region is probed with a
   single-region `describe_regions` call; a region not enabled for the
   account is logged, counted in `regions_skipped_not_enabled`, and written
   no snapshots.
2. **Scores.** One request per (pool, target capacity) with regions batched
   at most 10 per request — the API returns the top 10 scored regions, so a
   larger batch could silently drop one — issued from a single EC2 client.
3. **Completeness.** Expected (pool, region, capacity) combinations are
   diffed against those received; only the gaps are re-requested, bounded to
   three total passes.
4. **Per-region metrics.** Spot price and Capacity Block collection is
   unchanged from the pre-pool poller, except that both read every page
   through botocore's paginators: the AZ count and mean price cover AZs
   whose only entry is on a later page, and every offering is counted. A
   failure on any page omits that metric instead of recording a partial one.

The API also enforces an account-level limit on **distinct score
configurations** in a rolling 24-hour window, refused with
`MaxConfigLimitExceeded` (the request-rate quota is likewise not adjustable
through Service Quotas). Pooling is what keeps GCO under that budget: 13 pools
x 3 target capacities is ~39 distinct configurations per cycle instead of one
per watched type per region. A refusal appears as:

- a `WARNING` log line naming the pool, target capacity, and region batch,
- an incremented `config_limit_refusals` counter in the invocation's return
  payload (alongside `requests_issued`, `combinations_expected`,
  `combinations_received`, and `combinations_missing_after_retry`),
- and **absent** score fields in the affected snapshots — never a zero.

## History discontinuity

Snapshots written before the pooled collector measure something different:
they were single-type requests, which AWS documents as returning artificially
depressed scores (observed live: types scoring 1 single-type while their pool
scores healthy). Pre-pool and post-pool `spot_score` values are therefore
**not comparable**, and no migration or backfill is attempted — the field name
is stable for schema continuity only, and old rows age out with the 90-day
TTL. Statistics and patterns that span the cutover blend both regimes until
then; read them accordingly.

One operational consequence of the same limit: score *configurations* used
within the last 24 hours stay retryable while **new** configurations are
refused. Immediately after deploying the pooled poller into an account whose
budget the single-type poller exhausted, the new pool configurations may be
refused (visible in `config_limit_refusals`) until the old single-type
configurations age out of the rolling window — expect up to 24 hours before
scores flow.

## IAM permissions

A least-privilege role: [CloudWatch Logs](https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/WhatIsCloudWatchLogs.html) (basic execution), `dynamodb:PutItem` /
`dynamodb:BatchWriteItem` on the history table only, and the read-only [EC2](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/concepts.html)
capacity APIs `DescribeSpotPriceHistory`, `GetSpotPlacementScores`,
`DescribeCapacityBlockOfferings`, `DescribeCapacityReservations`, and
`DescribeAvailabilityZones`.

## Cost model

The poller is intentionally cheap. The dominant inputs are the schedule cadence
and the number of `watch_instance_types` x polled Region pairs each run.

Worked example - default cadence (15 min, ~2,920 runs/month), 79 instance types
x 1 region (the default `regional` deployment) = 79 pairs/run and 230,680
pair snapshots:

| Component | Basis | Est. monthly cost |
|-----------|-------|-------------------|
| Lambda compute | ~2,920 runs x ~125 s x 256 MB ~= 91,000 GB-s | $0 within the 400,000 GB-s free tier (~23% of it); ~$1.52 beyond it |
| Lambda requests | ~2,920 requests | < $0.01 |
| DynamoDB writes | ~230,680 on-demand writes (<= 1 KB) | ~$0.29 |
| DynamoDB storage | ~150 MB steady state (90-day TTL) + PITR | < $0.05 |
| EC2 describe/score APIs | DescribeSpotPriceHistory, GetSpotPlacementScores, etc. | $0 (no per-call charge) |
| EventBridge schedule | scheduled rule on the default bus | $0 |
| [CloudWatch](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/WhatIsCloudWatch.html) Logs | a few MB/month | < $0.05 (mostly free tier) |
| [SQS](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/welcome.html) DLQ | only on delivery failure | ~$0 |

**Total: effectively $0/month within free-tier allowances, and well under
$1/month otherwise.** Cost scales roughly linearly with `watch_instance_types`
x polled Regions and inversely with `poll_interval_minutes`. Polled Regions run
in parallel, each on 128 MB of the function's memory (see
[Regions without a cluster](#regions-without-a-cluster)), so a run stays near
two minutes and each Region beyond the second adds about 46,000 GB-s of Lambda
compute a month, plus 230,680 DynamoDB writes (about $0.29). At 79 types x 10
Regions that is about 456,000 GB-s (about $1/month beyond the free tier) and
2.3 million writes (about $2.90/month).

Figures use us-east-1 on-demand pricing and are estimates; validate against AWS
Pricing / [Cost Explorer](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-what-is.html) for your account and regions.

## Local testing

The handler is self-contained (boto3 + stdlib). Unit tests live in
`tests/test_capacity_poller_handler.py` (mocked EC2 + DynamoDB). To exercise it
against a live table, set the environment variables above and call
`lambda_handler({}, None)`.
