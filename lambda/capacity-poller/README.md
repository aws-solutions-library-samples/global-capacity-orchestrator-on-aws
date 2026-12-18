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
- [Capacity Block pacing and refusals](#capacity-block-pacing-and-refusals)
- [Capacity Block alerts](#capacity-block-alerts)
- [Launch outcomes](#launch-outcomes)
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
| `capacity_block_long_duration_hours` | `168` | Long Capacity Block probe duration in hours (7 days). Tracks the availability of blocks longer than a day; set `0` to disable the long probe. |
| `spot_score_target_capacities` | `[1, 10, 50]` | Spot Placement Score target capacities snapshotted per instance pool. A subset selector over the supported set in `cli/capacity/history.py`: capacity `1` writes the original `spot_score` field, `N > 1` writes `spot_score_at_N`. |
| `watch_instance_types` | 81 NVIDIA GPU / AWS Neuron types | Instance types to snapshot. Must exactly match `gco/config/accelerator_catalog.json`; offline validation guards both `cdk.json` and the `ConfigLoader` fallback. |
| `enabled_regions` | `[]` (all deployed) | Regions to poll; when set, they replace the deployed Regions. |
| `additional_regions` | `[]` | Regions polled after the ones above, such as Regions with no cluster. Each must be in the global stack's partition. |
| `launch_outcomes` | `true` | Read each polled Region's CloudTrail `CreateFleet` events and record the account's launch failures and launches per watched type (see [Launch outcomes](#launch-outcomes)); `false` skips the read and its permission. |
| `capacity_block_alerts` | `{"enabled": false, "instance_types": []}` | `enabled: true` adds an SNS topic the poller notifies when Capacity Block offerings appear for a watched type; `instance_types` narrows the alerts to some watched types (see [Capacity Block alerts](#capacity-block-alerts)). |

The Lambda reads these via environment variables `CAPACITY_HISTORY_TABLE_NAME`,
`WATCH_INSTANCE_TYPES`, `ENABLED_REGIONS`, `CAPACITY_HISTORY_RETENTION_DAYS`,
`CAPACITY_BLOCK_DURATION_HOURS`, `CAPACITY_BLOCK_LONG_DURATION_HOURS`,
`CAPACITY_POLL_INTERVAL_MINUTES` and `LAUNCH_OUTCOMES_ENABLED` (with the
alerts on, also `CAPACITY_BLOCK_ALERT_TOPIC_ARN` and
`CAPACITY_BLOCK_ALERT_INSTANCE_TYPES`), plus
two values the stack serializes at synth time so their sources of truth stay
single: `SPOT_SCORE_TARGET_CAPACITIES` (the configured capacities paired with
their metric field names from `cli/capacity/history.py`) and `INSTANCE_POOLS`
(the Spot Placement Score pool catalog from `scripts/accelerator_catalog.py`,
in priority order). AWS documents Capacity Block durations in 1-day increments
up to 14 days, then 7-day increments up to 182 days, but the API takes fewer:
in December 2026 it answered 168h for every type us-west-2 offered and refused
every duration of two weeks or more tried. The earlier default, 1512h (63
days), was among them, so no long-tier value was ever recorded with it. A
refused duration is asked again once a day (see
[Capacity Block pacing and refusals](#capacity-block-pacing-and-refusals)).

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

Each run probes every Region at once, each through an EC2 client of its own,
because every Region has its own EC2 API rate limits: four spot price lookups
and one Capacity Block search at a time per Region (see
[Capacity Block pacing and refusals](#capacity-block-pacing-and-refusals)). A
run lasts as long as its slowest Region's Capacity Block searches, about a
minute however many Regions it polls. The first run after a deploy, and one
run a day, ask the recorded refusals again and take about nine minutes, inside
the 14-minute timeout. A run needs little CPU (15 Regions took 6 seconds of it
in a 72-second run), and Lambda scales CPU with memory, so the stack gives the
function 32 MB per polled Region, from 256 MB up to 1,769 MB, the memory
Lambda pairs with one vCPU.

## What it records

Per `(instance_type, region)` per run: one pooled Spot Placement Score field
per configured target capacity (`spot_score` for capacity 1, `spot_score_at_10`
and `spot_score_at_50` by default), the `spot_pool` name those scores were
requested for, `spot_price`, `az_count`,
`capacity_blocks_available` / `capacity_blocks_total` (the short, soonest-available
block tier), and `capacity_blocks_long_available` / `capacity_blocks_long_total`
(the long-duration tier, a 7-day block by default, so history and alerting can
tell whether capacity for longer than a day exists, not just the soonest 1-day
block), and the account's [launch outcomes](#launch-outcomes)
(`launch_failures_on_demand`, `launch_failures_spot`, `launches_on_demand`,
`launches_spot`).
(`queue_depth` is a cluster-level signal this EC2-only poller does not collect;
the store treats a missing metric as absent rather than zero. The long tier is
likewise omitted when `capacity_block_long_duration_hours` is `0`, and the
score fields and `spot_pool` are omitted when no score was obtained — a
refused, throttled, or unpooled snapshot never records a value. The Capacity
Block fields are likewise absent for a pair EC2 refuses, such as a type the
Region does not offer as Capacity Blocks.)

## Capacity Block pacing and refusals

EC2 meters `DescribeCapacityBlockOfferings` with a bucket of its own for each
account and Region: 10 requests, refilled at 0.15 a second, one every 6.7
seconds ([request throttling](https://docs.aws.amazon.com/ec2/latest/devguide/ec2-api-throttling.html)).
Each (instance type, duration) pair takes one request, so 81 watched types at
two durations need 162 in a Region, which that bucket takes 17 minutes to
serve. The poller asks a Region's pairs one at a time, paced under the
bucket, and stops a minute before the function's 14-minute timeout; a pair it
has no time for is asked on the next run. A throttled call, such as one that
met another caller's use of the bucket, empties the poller's copy of the
bucket, and the pair is asked once more after the others.

Most pairs are refused, and a refusal does not change from one run to the
next:

| EC2 answer | Meaning | Refusal recorded for |
|------------|---------|----------------------|
| `InvalidAction` | The Region offers no Capacity Blocks. | The Region |
| `InvalidParameterValue`, "The instance type ... is not supported for Capacity Blocks" | The Region offers no Capacity Blocks of the type. | The type, at every duration |
| `InvalidParameterValue`, "The duration is not valid" | The type has no blocks of that length. | The (type, duration) pair |

The poller keeps each Region's refusals in one item of the history table,
under the partition key `_capacity-block-refusals#<region>`, and skips a
refused pair until a day has passed. It then asks again, so a type or Region
that starts offering Capacity Blocks appears within a day. Pairs with no
refusal on record are asked first, so the day's rechecks cannot take time from
them. The item has no `instance_type` attribute, which keeps it out of the
`by-timestamp` index the history store reads. Throttling and other failures
are not recorded; the pair is absent from that run's snapshot only.

Each run's return payload counts the pass under `capacity_blocks`: `calls`,
`refused`, `skipped_refused` (pairs skipped for a refusal younger than a day),
`throttled`, `deferred` (pairs left for the next run) and `failed`, with the
durations asked and `regions_not_offered`.

In December 2026, polling the 81 default types in 15 commercial Regions from
one account:

- Five Regions answered `InvalidAction`: ap-northeast-3, ap-southeast-1,
  ca-central-1, eu-central-1 and eu-west-1.
- The other ten refused 71 to 80 of the 81 types, and answered at both
  durations for the rest: 46 (type, Region) pairs in all.
- The first run, with no refusals on record, made 870 calls in 555 seconds.
  The next made 92 in 72 seconds, paced by us-west-2, which offers ten of the
  types (20 calls).

## Capacity Block alerts

With `historical.capacity_block_alerts.enabled` set to `true`, the global
stack adds an [SNS](https://docs.aws.amazon.com/sns/latest/dg/welcome.html)
topic, exported as its `CapacityBlockAlertTopicArn` output, and the poller
publishes to it when Capacity Block offerings appear for a watched instance
type. `instance_types` narrows the alerts to some of the watched types; an
empty list means every watched type, and a type the poller does not watch
fails `cdk synth`.

```json
"historical": {
  "enabled": true,
  "capacity_block_alerts": {
    "enabled": true,
    "instance_types": ["p5.48xlarge", "p5en.48xlarge"]
  }
}
```

After the global stack deploys, read the topic's ARN from its outputs and
subscribe an endpoint to it, for example an email address (SNS sends a
confirmation message first):

```bash
gco stacks outputs gco-global -r us-east-2
aws sns subscribe --region us-east-2 --protocol email \
  --notification-endpoint ops@example.com \
  --topic-arn <CapacityBlockAlertTopicArn>
```

The poller keeps each Region's offered (instance type, duration) pairs in one
item of the history table, under the partition key
`_capacity-block-offers#<region>`, with the time each pair was first seen
offered. Like the refusal record, the item has no `instance_type` attribute,
so the history readers never see it. After a Region's Capacity Block pass:

- A pair EC2 answered with at least one instance is offered. A pair the record
  does not hold yet is newly offered.
- A pair EC2 answered with no offering leaves the record, so a later offering
  is announced again.
- A pair EC2 did not answer in the run (refused, throttled, deferred or
  failed) keeps what the record says: unknown is not gone.
- The first run after the alerts are turned on finds no record for the Region.
  It records what is offered as a baseline and sends nothing, so turning the
  alerts on does not announce offerings that were already there. A pair that
  run could not ask, such as one deferred to the next run, is announced when a
  later run first finds it offered.

Each Region gets at most one message a run, listing every newly offered pair
with its block length, offering count and instance count. Its subject reads
like `GCO: Capacity Blocks offered in us-east-1 (2 new)`, and its body ends
with a `gco capacity find-blocks -i <type> -r <region> --duration-hours
<hours>` command for each pair, which shows the offerings with their dates and
prices. Offerings can be bought by other accounts at any time, so look soon.

A failed publish is a warning and leaves the record as it was, so the next run
announces the pairs again; a record that cannot be read skips the Region's
alerts for that run. Neither fails the poll. The record is written every run
while the alerts are on, which keeps it from expiring, and it expires like the
snapshots once they are turned off. The return payload counts the alerts under
`capacity_block_alerts` (`alerts_published`, `pairs_newly_offered`,
`regions_baselined`, `failures`), and the `capacity poll complete` log line
carries `cb_alerts_published` and `cb_pairs_newly_offered`.

## Launch outcomes

EC2 has no public API for On-Demand availability, but the account's own
launches show it. EKS Auto Mode and AWS PCS launch instances through EC2
Fleet's `CreateFleet`, and CloudTrail records each call with its response. A
capacity failure is not the call's `errorCode`: an instant fleet's
`CreateFleet` call succeeds and lists the pools EC2 could not fill in the
response's `errorSet`, and the instances it launched in `fleetInstanceSet`.

With `historical.launch_outcomes` on (the default), each run reads every
polled Region's `CreateFleet` events from CloudTrail's event history
([`LookupEvents`](https://docs.aws.amazon.com/awscloudtrail/latest/APIReference/API_LookupEvents.html))
and records four counts on each watched type's snapshot:

| Attribute | Counts |
|-----------|--------|
| `launch_failures_on_demand` | On-Demand instance type and Availability Zone pools EC2 refused with `InsufficientInstanceCapacity` or `UnfulfillableCapacity` |
| `launch_failures_spot` | The same for Spot |
| `launches_on_demand` | On-Demand instances launched |
| `launches_spot` | Spot instances launched |

- **The window.** A run reads the poll interval that ended 10 minutes
  before it, since CloudTrail makes an event available within minutes: with
  the default 15-minute cadence, the launches 10 to 25 minutes old.
  Consecutive runs read consecutive windows.
- **What counts.** A pool refused several times in the window counts once,
  however often a retry asked for it. Quota and configuration refusals, such
  as `MaxSpotInstanceCountExceeded` and `VcpuLimitExceeded`, are not
  capacity failures: the run's payload counts them in `non_capacity_errors`
  only. Dry runs and refused calls, the events with a top-level `errorCode`,
  are skipped.
- **What is seen.** Only this account's `CreateFleet` calls in the polled
  Regions, and only the watched types get the fields. Launches through
  `RunInstances` are not read, and a fleet of type `maintain` or `request`
  does not report its outcome in the response.
- **Absent or zero.** The fields are written only when the Region's read
  reached its last page. Absent means unknown; zero means the read found
  nothing for the type.
- **The page cap.** `LookupEvents` returns 50 events a page and takes two
  calls a second per account and Region. The poller reads a Region's pages
  on a worker of its own, one call every half second and at most 20 pages
  (1,000 events), within the Capacity Block passes' deadline. It stops at
  the first throttle or error and does not retry. A Region whose read
  failed, or was cut short by the cap or the deadline, records no launch
  outcomes for that run and logs a warning; the run goes on.

The return payload counts the reads under `launch_outcomes`: the window
(`window_start`, `window_end`), `regions_read`, `regions_cut_short`,
`regions_failed`, `pages`, `events`, `skipped_events`, `capacity_failures`
and `launches` (across all instance types, watched or not) and
`non_capacity_errors`. The `capacity poll complete` log line carries the same
counters with an `lo_` prefix. `gco capacity history show`, `stats` and
`patterns --metric launch_failures_on_demand` read the fields, and the
On-Demand estimate of `gco capacity check` uses the last two hours of them
before its market signals
([docs/CLI.md](../../docs/CLI.md#gco-capacity-check)).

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
4. **Per-region metrics.** Spot price and Capacity Block offerings, read
   page by page through botocore's paginators: the AZ count and mean price
   cover AZs whose only entry is on a later page, and every offering is
   counted. A failure on any page omits that metric instead of recording a
   partial one. Capacity Block calls are paced and their refusals recorded
   (see [Capacity Block pacing and refusals](#capacity-block-pacing-and-refusals)).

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

A least-privilege role: [CloudWatch Logs](https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/WhatIsCloudWatchLogs.html) (basic execution), `dynamodb:GetItem` /
`dynamodb:PutItem` / `dynamodb:BatchWriteItem` on the history table only
(`GetItem` reads the Capacity Block refusal records), and the read-only
[EC2](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/concepts.html)
capacity APIs `DescribeSpotPriceHistory`, `GetSpotPlacementScores`,
`DescribeCapacityBlockOfferings`, `DescribeCapacityReservations`,
`DescribeAvailabilityZones`, and `DescribeRegions`. With
[Capacity Block alerts](#capacity-block-alerts) on, it may also call
`sns:Publish` on the alert topic, and on no other topic. With
[launch outcomes](#launch-outcomes) on, it may call
`cloudtrail:LookupEvents`, which has no resource-level permissions.

## Cost model

The poller is intentionally cheap. The dominant inputs are the schedule cadence
and the number of `watch_instance_types` x polled Region pairs each run.

Worked example - default cadence (15 min, ~2,920 runs/month), 81 instance types
x 1 region (the default `regional` deployment) = 81 pairs/run and 236,520
pair snapshots:

| Component | Basis | Est. monthly cost |
|-----------|-------|-------------------|
| Lambda compute | ~2,890 runs x ~60 s, plus ~30 daily recheck runs x ~540 s, at 256 MB ~= 47,400 GB-s | $0 within the 400,000 GB-s free tier (~12% of it); ~$0.79 beyond it |
| Lambda requests | ~2,920 requests | < $0.01 |
| DynamoDB writes | ~236,520 on-demand writes (<= 1 KB), plus a refusal record when it changes | ~$0.30 |
| DynamoDB reads | ~2,920 refusal-record reads (one per Region per run) | < $0.01 |
| DynamoDB storage | ~150 MB steady state (90-day TTL) + PITR | < $0.05 |
| EC2 describe/score APIs | DescribeSpotPriceHistory, GetSpotPlacementScores, etc. | $0 (no per-call charge) |
| CloudTrail event history | up to 20 `LookupEvents` calls per Region per run, beside the Capacity Block pass | $0 (event history carries no charge) |
| EventBridge schedule | scheduled rule on the default bus | $0 |
| [CloudWatch](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/WhatIsCloudWatch.html) Logs | a few MB/month | < $0.05 (mostly free tier) |
| [SQS](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/welcome.html) DLQ | only on delivery failure | ~$0 |
| Capacity Block alerts (off by default) | one offer-record read and write per Region per run, and a message only when offerings appear | < $0.01 per Region for the record; SNS publishes and deliveries are priced per [Amazon SNS pricing](https://aws.amazon.com/sns/pricing/) |

**Total: under $0.50/month while the function stays within the Lambda free
tier, and about $1.20/month beyond it.** DynamoDB cost scales roughly linearly
with `watch_instance_types` x polled Regions, and every cost inversely with
`poll_interval_minutes`. Polled Regions run in parallel and a run stays near a
minute (see [Regions without a cluster](#regions-without-a-cluster)), so
Lambda compute grows only with the function's memory: 32 MB for each Region
beyond the eighth. At 81 types x 15 Regions (480 MB) that is about 105,000
GB-s (about $1.75/month beyond the free tier) and 3.5 million writes (about
$4.43/month).

Figures use us-east-1 on-demand pricing and are estimates; validate against AWS
Pricing / [Cost Explorer](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-what-is.html) for your account and regions.

## Local testing

The handler is self-contained (boto3 + stdlib). Unit tests live in
`tests/test_capacity_poller_handler.py` (mocked EC2 + DynamoDB). To exercise it
against a live table, set the environment variables above and call
`lambda_handler({}, None)`.
