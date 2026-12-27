# capacity-supportability

Optional scheduled collector for EC2 Capacity Manager On-Demand supportability scores.
It is disabled unless both `historical.enabled` and `historical.supportability.enabled` are true in `cdk.json`.

The collector is deliberately separate from `capacity-poller`: it has its own execution role, bundled SDK, hourly EventBridge rule, encrypted DLQ, and failure domain.
Readers never call Capacity Manager.

## Table of Contents

- [What it collects](#what-it-collects)
- [Access and sharing prerequisites](#access-and-sharing-prerequisites)
- [Configuration](#configuration)
- [Storage and read model](#storage-and-read-model)
- [States and failure handling](#states-and-failure-handling)
- [Cost model at the pinned scope](#cost-model-at-the-pinned-scope)
- [Operations](#operations)

## What it collects

For each configured amount and Region, the collector discovers standard available Availability Zone IDs and requests every entry in `historical.supportability.instance_types` in stable sorted batches.
The shipped default is 77 types; this list is separate from the history poller's 81-type `historical.watch_instance_types`:

- market `on-demand`, unit `instances`, exact configured amounts (default `[1, 4]`);
- at most 10 AZ IDs, 50 instance types, and 100 type/AZ combinations per call;
- no offerings-based pruning and no rotation.
  `unsupported` is stored as a service statement; an unknown future enum value is preserved as `unknown_service_value`; an omitted combination gets `missing_from_response`;
- no Spot Capacity Manager scores.
  Direct Spot Placement Score remains the Spot signal.
  The response `AggregateScore` is not stored because it describes the submitted batch, not a workload or Region.

The response is point-in-time and amount-specific.
A `low` score means less than the requested amount, not zero capacity or a launch failure.
Scores do not reserve capacity and do not guarantee a launch.

## Access and sharing prerequisites

Capacity Manager supportability requires the AWS account to be enabled for Capacity Manager and to have the required Unified Operations access.
GCO does not call `EnableCapacityManager`; enable it yourself in the home Region.
The collector records `OrganizationsAccess` but makes no organization-wide pool or quota claim.

AWS documentation says supportability results cannot be shared with third parties.
The local CLI and the customer's own DynamoDB table are the intended surface.

Public documentation:

- [GetCapacityManagerSupportabilityScores](https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_GetCapacityManagerSupportabilityScores.html)
- [Check supportability](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-manager-supportability.html)
- [How to check capacity](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-manager-check-capacity.html)
- [What the scores mean](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-manager-score-meaning.html)
- [Supportability quotas](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-manager-check-quotas.html)
- [Relationship to Spot placement score](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-manager-sps.html)

## Configuration

```jsonc
"historical": {
  "enabled": true,
  "supportability": {
    "enabled": false,
    "home_region": null,
    "poll_interval_minutes": 60,
    "amounts": [1, 4],
    // Explicit example; the shipped cdk.json carries the 77-entry default.
    "instance_types": ["g5.xlarge"],
    "max_calls_per_hour": 40,
    "retention_days": 7
  }
}
```

| Key | Meaning |
|---|---|
| `enabled` | Requires `historical.enabled=true`. False or absent creates no collector resources. |
| `home_region` | Capacity Manager API endpoint. `null` means `deployment_regions.global`; it must name the Region where Capacity Manager is enabled. A wrong Region produces `not_enabled` without scoring. |
| `poll_interval_minutes` | Integer >= 30. Default 60. |
| `amounts` | One to four unique positive integer instance counts. Exact misses are explicit. |
| `instance_types` | Non-empty list of unique, non-empty instance type strings. Default is the literal 77-entry list shipped in `cdk.json`. An explicit list replaces the whole default, including the full 81-type opt-in below. It is not required to be a subset of `watch_instance_types`. Empty, `null`, non-list, non-string, empty-string, and duplicate entries are rejected. |
| `max_calls_per_hour` | Trailing-60-minute attempted-call ceiling, 1-100. Default 40. It is a ceiling, not a target, and the ledger cannot see console users, other tools, or other GCO deployments. |
| `retention_days` | TTL for candidates and observations, 1-90. Default 7. Status has no TTL. |

The 77-type default is the 81-type history watch list minus only these four Inf1 entries: `inf1.24xlarge`, `inf1.2xlarge`, `inf1.6xlarge`, and `inf1.xlarge`.
`p3dn.24xlarge` remains in the default.
The history poller continues to receive all 81 `historical.watch_instance_types`; changing that watch list does not change the supportability default.
Supportability and the poller share only their Region selection.

### Full 81-type opt-in

Add this `instance_types` array to the existing `historical.supportability` block.
It is the same set as the shipped `historical.watch_instance_types`, so the omitted four Inf1 types are collected again:

```json
"instance_types": [
  "g4dn.12xlarge",
  "g4dn.16xlarge",
  "g4dn.2xlarge",
  "g4dn.4xlarge",
  "g4dn.8xlarge",
  "g4dn.metal",
  "g4dn.xlarge",
  "g5.12xlarge",
  "g5.16xlarge",
  "g5.24xlarge",
  "g5.2xlarge",
  "g5.48xlarge",
  "g5.4xlarge",
  "g5.8xlarge",
  "g5.xlarge",
  "g5g.16xlarge",
  "g5g.2xlarge",
  "g5g.4xlarge",
  "g5g.8xlarge",
  "g5g.metal",
  "g5g.xlarge",
  "g6.12xlarge",
  "g6.16xlarge",
  "g6.24xlarge",
  "g6.2xlarge",
  "g6.48xlarge",
  "g6.4xlarge",
  "g6.8xlarge",
  "g6.xlarge",
  "g6e.12xlarge",
  "g6e.16xlarge",
  "g6e.24xlarge",
  "g6e.2xlarge",
  "g6e.48xlarge",
  "g6e.4xlarge",
  "g6e.8xlarge",
  "g6e.xlarge",
  "g6f.2xlarge",
  "g6f.4xlarge",
  "g6f.large",
  "g6f.xlarge",
  "g7.12xlarge",
  "g7.24xlarge",
  "g7.2xlarge",
  "g7.48xlarge",
  "g7.4xlarge",
  "g7.8xlarge",
  "g7.metal",
  "g7e.12xlarge",
  "g7e.24xlarge",
  "g7e.2xlarge",
  "g7e.48xlarge",
  "g7e.4xlarge",
  "g7e.8xlarge",
  "gr6.4xlarge",
  "gr6.8xlarge",
  "gr6f.4xlarge",
  "inf1.24xlarge",
  "inf1.2xlarge",
  "inf1.6xlarge",
  "inf1.xlarge",
  "inf2.24xlarge",
  "inf2.48xlarge",
  "inf2.8xlarge",
  "inf2.xlarge",
  "p3dn.24xlarge",
  "p4d.24xlarge",
  "p4de.24xlarge",
  "p5.48xlarge",
  "p5.4xlarge",
  "p5e.48xlarge",
  "p5en.48xlarge",
  "p6-b200.48xlarge",
  "p6-b300.48xlarge",
  "p7-rubin.48xlarge",
  "trn1.2xlarge",
  "trn1.32xlarge",
  "trn1n.32xlarge",
  "trn2.3xlarge",
  "trn2.48xlarge",
  "trn3.48xlarge"
]
```

Collection Regions reuse the poller's resolved `historical.enabled_regions or get_regions()`, then `additional_regions`.
With the shipped `deployment_regions.regional = ["us-east-1"]` and empty historical Region lists, that is **us-east-1 only**.
The global Region us-east-2 is the default home-Region endpoint but is not implicitly collected.
Configure `enabled_regions` or `additional_regions` to collect elsewhere.

The shipped `[1,4]` default is two advisory points, not coverage of every real job.
Amount 1 is not represented as a normal multi-instance launch answer.

### Cadence and budget behavior

The collector writes an attempted-call timestamp before every Capacity Manager call, including attributes.
Every status write refreshes `max_calls_per_hour`, `calls_made` (this run) and `calls_last_hour` (read from the current ledger at the write): zero-call exits record zero, attributes-only exits record one, and recovery probes include their own attempts.
It refuses a plan whose calls would exceed the trailing-hour cap before making any call, including attributes.
There is no SDK, EventBridge target, or Lambda async retry.
Each ledger entry carries the time of its own call, so attempts expire individually after one hour.
A duplicate invocation sees the conditional active-run lock, exits without calls, and records only a separate `duplicate_delivery` item; it never rewrites the winner's status, complete-snapshot pointer, or dormancy.
All `GetCapacityManagerSupportabilityScores` calls go to the home-Region endpoint; regional clients are used only for Region and AZ discovery.

The cap is a trailing-hour ledger across every collection Region, so it counts earlier runs still inside the last 60 minutes as well as the new plan, and a plan that does not fit makes no calls.
Planned calls per run are `1 + Regions x amounts x ceil(types / min(50, floor(100 / AZs)))`, where `AZs` is the number of Availability Zones per Region (at most 10).
With the default 77 types, amounts `[1,4]`, and six-AZ Regions, one Region plans 11 calls, three plan 31, and four plan 41.
To succeed on every run, an hourly schedule needs a cap of about twice the planned calls, because the previous run can still be inside the trailing hour, and a 30-minute schedule needs about three times.
One such Region therefore needs 22 hourly, two need 42, and four need 82.
The default cap of 40 covers one Region hourly; the maximum of 100 covers four, not more.
Raise `max_calls_per_hour`, or collect fewer Regions, amounts, or types; a plan over the remaining budget is recorded as `scope_exceeds_budget`.

For one Region, at the 77-type default x 6 AZs = 462 pairs and 5 scoring calls per amount:

| Amounts | Calls per successful run | Hourly schedule | 30-minute schedule |
|---|---:|---|---|
| `[1]` | 6 | Every run | Every run (at most 12 prior + 6 planned = 18 <= 40) |
| `[1,4]` | 11 | Every run (11 prior + 11 planned = 22 <= 40) | Every run (22 prior + 11 planned = 33 <= 40) |
| `[1,2,4,8]` at cap 50 | 21 | Every run (21 prior + 21 planned = 42 <= 50) | Does not fit: 42 prior + 21 planned = 63 > 50 |
| `[1,2,4,8]` at cap 40 | 21 | Refused while a prior successful run remains in the trailing hour | Success only after enough prior attempts age out |

At cap 40, a successful four-amount run writes 21 ledger entries.
The next run within the hour is refused with zero Capacity Manager calls.
A later run can succeed once enough entries pass the 60-minute cutoff.
Configuration validation does not compare the poll interval with the cap.

For a 30-minute four-amount schedule at cap 40, successful runs are about 90 minutes apart.
That leaves a 60-minute freshness window (`valid_until = observed_at + 2 * poll_interval_minutes`) and therefore a roughly 30-minute stale interval.
At a 60-minute schedule the success interval and the 120-minute freshness window are both 120 minutes, leaving no scheduling-jitter margin.
Cap 50 does not make the four-amount case safe at 30 minutes: 42 prior + 21 planned = 63 > 50.

The 81-type opt-in uses 6 scoring calls per amount: `[1]` is 7 calls, `[1,4]` is 13, and four amounts are 25.
The cost table below includes it.

## Collection examples

These examples use the full 81-type list and `amounts: [1,4]`. Each run makes one Capacity Manager attributes call in addition to its scoring calls.

For a Region with `AZs` Availability Zones, one scoring request can contain:

`min(50, floor(100 / AZs))` instance types

The limit is 100 type/AZ combinations per request, with a separate maximum of 50 types.

A scoring request is a cross-product: every instance type in the request is scored in every selected AZ of the Region. A request therefore fits 33 types with 3 AZs, 25 types with 4 AZs and 16 types with 6 AZs. More AZs do not require a smaller configured list. The collector splits the list into more scoring requests, so an unchanged list costs more calls in a Region with more AZs. The full 81-type list needs 3 scoring calls per amount in `us-east-2`, 4 in `us-west-2` and 6 in `us-east-1`. With `[1,4]` and the attributes call, a run that collects only one of these Regions makes 7, 9 or 13 calls respectively.

For several Regions, add their scoring calls together and add one attributes call per run:

`calls per run = 1 + sum over Regions of (number_of_amounts x ceil(types / types_per_request))`

For the budget examples below, an hourly schedule counts the previous run plus the current run. A 30-minute schedule conservatively counts two previous runs plus the current run. The cap applies across all collection Regions combined.

| Configuration | Availability Zones | Scoring batches per amount | Calls per run | Two hourly runs | Three 30-minute runs |
|---|---:|---:|---:|---:|---:|
| `us-east-2` (CMH) | 3 | 3 | 7 | 14 | 21 |
| `us-east-2` + `us-west-2` (CMH + PDX) | 3 + 4 | 3 + 4 | 15 | 30 | 45 |
| `us-east-1` | 6 | 6 | 13 | 26 | 39 |

At the default `max_calls_per_hour: 40`:

- CMH fits hourly or 30-minute collection.
- CMH + PDX fits hourly collection, but not 30-minute collection: 45 calls exceed the cap.
- `us-east-1` fits hourly or 30-minute collection for one Region.

To collect more often or across more Regions, raise the cap, reduce the number of Regions or amounts, or reduce `instance_types`. A plan that does not fit the remaining trailing-hour budget makes no Capacity Manager calls and records `scope_exceeds_budget`.

### Reducing the instance-type list

Reducing the list helps only when it crosses a scoring-batch boundary. Starting from 81 types:

| Region shape | Types needed to save one scoring call per amount |
|---|---:|
| 3 AZs, 33 types per request | 66 types |
| 4 AZs, 25 types per request | 75 types |
| 6 AZs, 16 types per request | 80 types |

For example, three `us-east-1`-shaped Regions at 30-minute intervals with a cap of 100 need:

- **81 types:** 37 calls per run; 111 across three runs, so the plan does not fit.
- **80 types:** 31 calls per run; 93 across three runs, so it fits.

The 81st type adds a scoring batch: 80 types fit exactly 5 batches of 16, while 81 need 6.

The same reduction from 81 to 80 types saves nothing at CMH or PDX, because both counts remain within the same scoring batches there.

Region examples use AWS's published Region-level AZ counts. The collector uses the standard AZs actually available to the account; Local Zones and Wavelength Zones are not included.

## Storage and read model

All items live in the existing `{project}-capacity-history` table.
No item has a top-level `instance_type` attribute, so the `by-timestamp` GSI and existing history readers do not see them.
The scored type is `scored_instance_type`.
Readers use `Query`, never `GetItem`, matching the reader role's permissions.

| Family | Key shape | Purpose |
|---|---|---|
| Candidate | `pk=_supportability#<market>#<type>#<region>`, `sk=snap#<snapshot_id>#<amount:06d>` | Versioned complete-snapshot candidate. |
| Observation | `pk=_supportability-obs#<market>#<type>#<region>`, `sk=at#<observed_at>#<amount:06d>` | Every successful response, including repeated identical requests and transitions. |
| Status/pointer | `pk=_supportability-status`, `sk=latest` | Collector state and `latest_complete_snapshot_id`. No TTL. |
| Ledger | `pk=_supportability-ledger`, `sk=current` | Attempted-call timestamps for the trailing hour. |
| Lock | `pk=_supportability-lock`, `sk=active` | Conditional six-minute logical lease. TTL is one-day cleanup only. |

A run advances the complete pointer only after every collection Region was discovered, every planned call returned, and all candidate/observation writes succeeded.
A failed discovery or call, throttle, budget stop, or malformed response leaves the prior complete snapshot readable with its own age.
`ttl` is retention only; `valid_until` is freshness.
Readers mark old snapshots `stale` even if DynamoDB has not deleted them.

Per-AZ rows are the primary answer.
A Region summary includes eligible, observed, and fresh AZ IDs; counts by state; and one `best_observed_az` for display only.
It is not a Region capacity promise.

## States and failure handling

`observed` (high/medium/low), `unsupported`, `unknown_service_value`, `missing_from_response`, `partial`, `not_collected`, `stale`, `amount_not_collected`, `disabled`, `not_enabled`, `sdk_too_old`, `iam_access_denied`, `denied_or_not_entitled`, `throttled`, `over_budget`, `scope_exceeds_budget`, `duplicate_delivery`, and `failed` are distinct.
No state becomes a numeric ranking value, zero, or an availability replacement.

The reader reports one top-level state by this precedence: `disabled`, the collector status above, exact amount availability, the snapshot pointer, then freshness.
A collector refusal shows its reason, any Regions whose discovery failed, planned calls, cap and trailing-hour count and keeps any prior snapshot's scores readable.
`partial` has no stored status of its own: response omissions are the per-pair `missing_from_response` markers plus `response_partial_count`, and a failed call or write leaves the prior complete snapshot in place under the failing status.
`read_unavailable` is what `gco capacity check --enrich-supportability` reports for a failed AWS read, with the error on stderr; `gco capacity supportability` exits 1 with the error instead.
`read_unavailable` does not claim the feature is disabled.
Its `enabled` value stays `true` when `cdk.json` is absent or unreadable because the deployment state is then unknown, and an unknown state must not be presented as disabled.

- `not_enabled`, durable denial, and `sdk_too_old` set a 24-hour dormant period.
  Scheduled runs inside it make no calls and leave the status unchanged.
  The first run after it sends a recovery probe: attributes only for `not_enabled`, no call for `sdk_too_old`, and attributes plus one scores DryRun for durable denial.
  A durable denial is cleared only by that DryRun when the plan still has scoring calls and a home-Region probe pair exists; if no pair can be built while the plan has calls, the denial is kept for another 24 hours.
  A collector redeployed with a newer SDK recovers on its next run.
  To collect at once after fixing the cause, invoke the function with `{"force": true}`.
- Throttling of a Capacity Manager call stops the run immediately and is not capacity evidence.
- An AWS or endpoint error while discovering one Region's Availability Zones does not stop the other Regions.
  The run writes their observations, records `failed` with reason `region_discovery_failed` and the `discovery_errors` per Region, and does not advance the pointer or go dormant.
  The function does not raise, so look in its logs rather than the dead-letter queue.
  A Region that keeps failing freezes the current snapshot for every Region: fix it or remove it from the collection Regions.
  If no Region yields anything to score and at least one failed, no Capacity Manager call is made.
  A discovery failure during a recovery probe is reported the same way, and the next scheduled run is a normal run.
- A Region with more than 10 standard available Availability Zones is not supported: planning raises, and the whole run fails.
- A scoring failure is not split by Region: it stops the whole run.
- Unexpected exceptions raise for DLQ visibility and do not advance the pointer.
- The function has no reserved-concurrency setting.
  The mandatory conditional lock uses a six-minute logical lease, which is longer than the five-minute function timeout; TTL lag cannot block takeover.

## Cost model at the pinned scope

Assumptions: one Region, six standard available AZs, 16 instance types per scoring request, 720 successful hourly runs/month (1,440 for a 30-minute schedule), 168 successful hourly runs (336 for 30-minute) in seven days, and $1.25 per million DynamoDB writes.
For `N` types and `M` amounts:

- scoring calls = `M * ceil(N/16)`; total Capacity Manager calls add one attributes call;
- data writes/run = `2*N*M`; metadata writes/run = calls + 2 (lock, one ledger write per attempted call including attributes, and the final status/pointer write);
- retained data items = data writes/run times successful runs in seven days; status is additional, and lock/ledger items are short-lived;
- AZ count changes calls but not data writes.
  Refused runs make no Capacity Manager calls and write only lock/status metadata.

### Cadence and write model

| Example | Calls/run | Data writes/run | Metadata writes/run | Total writes/run | Trailing-hour check |
|---|---:|---:|---:|---:|---|
| **Default:** 77 types, `[1,4]`, hourly, cap 40 | 11 | 308 | 13 | **321** | 11 prior + 11 planned = 22 <= 40. At 30 minutes, 22 + 11 = 33 <= 40 |
| **81-type opt-in:** `[1,4]`, hourly, cap 40 | 13 | 324 | 15 | **339** | 13 + 13 = 26 <= 40. At 30 minutes, 26 + 13 = 39 <= 40 |
| **Single amount faster poll:** 77 types, `[1]`, every 30 min, cap 40 | 6 | 154 | 8 | **162** | At most 12 prior + 6 planned = 18 <= 40 |
| **Four amounts:** 77 types, `[1,2,4,8]`, hourly, cap 50 | 21 | 616 | 23 | **639** | 21 prior + 21 planned = 42 <= 50. At cap 40 it alternates success and zero-call refusal |

### Retention and monthly cost

| Example | Retained data items, 7 days | Writes/month | Approx. write cost/month |
|---|---:|---:|---:|
| **Default:** 77 types, `[1,4]`, hourly | **51,744** | **231,120** | **$0.289** |
| **81-type opt-in:** `[1,4]`, hourly | **54,432** | **244,080** | **$0.305** |
| **Single amount faster poll:** 77 types, `[1]`, every 30 min | **51,744** (336 runs) | **233,280** | **$0.292** |
| **Four amounts:** 77 types, `[1,2,4,8]`, hourly | **103,488** | **460,080** | **$0.575** |

The single-amount 30-minute example stores the same 51,744 data items as the hourly `[1,4]` default but writes slightly more per month because attributes and ledger metadata run twice as often.
It refreshes a 60-minute freshness window every 30 minutes.

`max_calls_per_hour` is a refusal ceiling, not a target.
At the 77-type four-amount example the scheduled collector still makes only 21 calls/hour with cap 50; the higher cap only stops the local ledger refusing the next run.
The service quota remains 100 account queries/hour (10,000 organization queries/hour), and console users, other tools, and other GCO deployments are invisible to the local ledger.
Cap 50 does not make four amounts safe at 30 minutes: 42 prior + 21 planned = 63 > 50.

Lambda, EventBridge, SQS DLQ, and log request costs are expected to be negligible.
The meaningful costs are DynamoDB writes and the shared account query quota.

## Operations

- `gco capacity supportability -i <type> -r <region> --amount <n>` reads the exact-amount snapshot.
  Add `--history` for the observed distribution and transitions, which are a distribution over time, never an equality assertion.
- `gco capacity check --enrich-supportability` adds a separately named document sibling.
  Without it, `gco capacity check` output is unchanged.

### Rollback

Set `historical.supportability.enabled=false` and redeploy.
The function, role, rule, DLQ, and IAM statements are removed.
Additive `_supportability*` items can remain until TTL; they have no `instance_type` and do not enter existing history readers.
There is no ranking fallback that turns missing scores into low or zero.
