# capacity-supportability

Optional scheduled collector for EC2 Capacity Manager On-Demand supportability
scores. It is disabled unless both `historical.enabled` and
`historical.supportability.enabled` are true in `cdk.json`.

The collector is deliberately separate from `capacity-poller`: it has its own
execution role, bundled SDK, hourly EventBridge rule, encrypted DLQ, and failure
domain. Readers never call Capacity Manager.

## Table of Contents

- [What it collects](#what-it-collects)
- [Access and sharing prerequisites](#access-and-sharing-prerequisites)
- [Configuration](#configuration)
- [Storage and read model](#storage-and-read-model)
- [States and failure handling](#states-and-failure-handling)
- [Cost model at the pinned scope](#cost-model-at-the-pinned-scope)
- [Operations](#operations)

## What it collects

For each configured amount and Region, the collector discovers standard
available Availability Zone IDs and requests every watched instance type in
stable sorted batches:

- market `on-demand`, unit `instances`, exact configured amounts (default
  `[1, 4]`);
- at most 10 AZ IDs, 50 instance types, and 100 type/AZ combinations per call;
- no offerings-based pruning and no rotation. `unsupported` is stored as a
  service statement; an unknown future enum value is preserved as
  `unknown_service_value`; an omitted combination gets
  `missing_from_response`;
- no Spot Capacity Manager scores. Direct Spot Placement Score remains the
  Spot signal. The response `AggregateScore` is not stored because it describes
  the submitted batch, not a workload or Region.

The response is point-in-time and amount-specific. A `low` score means less
than the requested amount, not zero capacity or a launch failure. Scores do not
reserve capacity and do not guarantee a launch.

## Access and sharing prerequisites

Capacity Manager supportability requires the AWS account to be enabled for
Capacity Manager and to have the required Unified Operations access. GCO does
not call `EnableCapacityManager`; enable it yourself in the home Region. The
collector records `OrganizationsAccess` but makes no organization-wide pool or
quota claim.

AWS documentation says supportability results cannot be shared with third
parties. The local CLI and the customer's own DynamoDB table are the intended
surface. The MCP tool is default-off for this reason; enabling it sends scores
to the MCP host's configured model provider and is an operator decision.

Public documentation:

- [GetCapacityManagerSupportabilityScores](https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_GetCapacityManagerSupportabilityScores.html)
- [Check supportability](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-manager-supportability.html)
- [How to check capacity](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-manager-check-capacity.html)
- [What the scores mean](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-manager-score-meaning.html)
- [Supportability quotas](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-manager-check-quotas.html)
- [Relationship to Spot placement score](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-manager-sps.html)

## Configuration

```json
"historical": {
  "enabled": true,
  "supportability": {
    "enabled": false,
    "home_region": null,
    "poll_interval_minutes": 60,
    "amounts": [1, 4],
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
| `max_calls_per_hour` | Trailing-60-minute attempted-call ceiling, 1-100. Default 40. It is a ceiling, not a target, and the ledger cannot see console users, other tools, or other GCO deployments. |
| `retention_days` | TTL for candidates and observations, 1-30. Status has no TTL. |

Collection Regions reuse the poller's resolved
`historical.enabled_regions or get_regions()`, then `additional_regions`. With
the shipped `deployment_regions.regional = ["us-east-1"]` and empty historical
Region lists, that is **us-east-1 only**. The global Region us-east-2 is the
default home-Region endpoint but is not implicitly collected. Configure
`enabled_regions` or `additional_regions` to collect elsewhere.

The shipped `[1,4]` default is two advisory points, not coverage of every real
job. Amount 1 is not represented as a normal multi-instance launch answer.

### Cadence and budget behavior

The collector writes an attempted-call timestamp before every Capacity Manager
call, including attributes. Every status write refreshes
`max_calls_per_hour`, `calls_made` (this run) and `calls_last_hour` (read from the
current ledger at the write): zero-call exits record zero, attributes-only exits
record one, and recovery probes include their own attempts. It refuses a plan
whose calls would exceed the trailing-hour cap before making any call,
including attributes. There is no SDK,
EventBridge target, or Lambda async retry. Each ledger entry carries the time of
its own call, so attempts expire individually after one hour. A duplicate
invocation sees the conditional active-run lock, exits without calls, and
records only a separate `duplicate_delivery` item; it never rewrites the
winner's status, complete-snapshot pointer, or dormancy. All
`GetCapacityManagerSupportabilityScores` calls go to the home-Region endpoint;
regional clients are used only for Region and AZ discovery.

At 81 watched types x 6 AZs = 486 pairs and 6 scoring calls per amount:

| Amounts | Calls per successful run | Hourly schedule | 30-minute schedule |
|---|---:|---|---|
| `[1]` | 7 | Every run | Every run |
| `[1,4]` | 13 | Every run | Every run (26 prior + 13 planned = 39 <= 40) |
| Four amounts | 25 | Alternates success and zero-call refusal | Success about every 90 minutes |

Four amounts at a 30-minute cadence leave a 60-minute freshness window
(`valid_until = observed_at + 2 * poll_interval_minutes`) and therefore a
roughly 30-minute stale interval between the 60-minute refusal and the
90-minute success. At 60 minutes the 120-minute success interval equals the
120-minute freshness window, leaving no scheduling-jitter margin. This is the
documented behavior of the unchanged trailing ledger; no extra
interval/budget validation rule is added.

## Storage and read model

All items live in the existing `{project}-capacity-history` table. No item has
a top-level `instance_type` attribute, so the `by-timestamp` GSI and existing
history readers do not see them. The scored type is `scored_instance_type`.
Readers use `Query`, never `GetItem`, matching the MCP role's permissions.

| Family | Key shape | Purpose |
|---|---|---|
| Candidate | `pk=_supportability#<market>#<type>#<region>`, `sk=snap#<snapshot_id>#<amount:06d>` | Versioned complete-snapshot candidate. |
| Observation | `pk=_supportability-obs#<market>#<type>#<region>`, `sk=at#<observed_at>#<amount:06d>` | Every successful response, including repeated identical requests and transitions. |
| Status/pointer | `pk=_supportability-status`, `sk=latest` | Collector state and `latest_complete_snapshot_id`. No TTL. |
| Ledger | `pk=_supportability-ledger`, `sk=current` | Attempted-call timestamps for the trailing hour. |
| Lock | `pk=_supportability-lock`, `sk=active` | Conditional six-minute logical lease. TTL is one-day cleanup only. |

A run advances the complete pointer only after every planned call returned and
all candidate/observation writes succeeded. A failed call, throttle, budget
stop, or malformed response leaves the prior complete snapshot readable with
its own age. `ttl` is retention only; `valid_until` is freshness. Readers mark
old snapshots `stale` even if DynamoDB has not deleted them.

Per-AZ rows are the primary answer. A Region summary includes eligible,
observed, and fresh AZ IDs; counts by state; and one `best_observed_az` for
display only. It is not a Region capacity promise.

## States and failure handling

`observed` (high/medium/low), `unsupported`, `unknown_service_value`,
`missing_from_response`, `partial`, `not_collected`, `stale`,
`amount_not_collected`, `disabled`, `not_enabled`, `sdk_too_old`,
`iam_access_denied`, `denied_or_not_entitled`, `throttled`, `over_budget`,
`scope_exceeds_budget`, `duplicate_delivery`, and `failed` are distinct. No
state becomes a numeric ranking value, zero, or an availability replacement.

The reader reports one top-level state by this precedence: `disabled`, the
collector status above, exact amount availability, the snapshot pointer, then
freshness. A collector refusal shows its reason, planned calls, cap and
trailing-hour count and keeps any prior snapshot's scores readable. `partial`
has no stored status of its own: response omissions are the per-pair
`missing_from_response` markers plus `response_partial_count`, and a failed
call or write leaves the prior complete snapshot in place under the failing
status. `read_unavailable` is the reader's own state for a failed read; it
does not claim the feature is disabled and carries no exception text. Its
`enabled` value stays `true` when `cdk.json` is absent or unreadable because the
deployment state is then unknown, and an unknown state must not be presented
as disabled.

- `not_enabled`, durable denial, and `sdk_too_old` set a 24-hour dormant period.
  The daily recovery probe is attributes-only for `not_enabled`, local-only for
  `sdk_too_old`, and attributes plus one scores DryRun for durable denial. A
  durable denial is cleared only by that DryRun when the plan still has scoring
  calls and a home-Region probe pair exists; if no pair can be built while the
  plan has calls, the denial and its dormancy are kept.
- Throttling stops the run immediately and is not capacity evidence.
- Unexpected exceptions raise for DLQ visibility and do not advance the
  pointer.
- The function has no reserved-concurrency setting. The mandatory conditional
  lock uses a six-minute logical lease, which is longer than the five-minute
  function timeout; TTL lag cannot block takeover.

## Cost model at the pinned scope

At 81 types, 6 standard AZs in us-east-1, 486 pairs per amount, 720 hourly runs
per month, and $1.25 per million DynamoDB writes:

| Amounts | Data writes/run | Metadata writes/run | Total writes/month | Approx. write cost/month |
|---|---:|---:|---:|---:|
| `[1]` | 162 | 9 | 123,120 | $0.154 |
| `[1,4]` | 324 | 15 | 244,080 | $0.305 |

Data writes are 81 candidate + 81 observation items per amount. Metadata is one
lock write, one ledger write per Capacity Manager call, and one status/pointer
write. Seven-day candidate + observation retention is 27,216 items at `[1]`
and 54,432 at `[1,4]`; status/ledger/lock items are additional. Lambda,
EventBridge, SQS DLQ, and log request costs are expected to be negligible. The
meaningful costs are DynamoDB writes and the shared account query quota, which
GCO cannot see other consumers of.

Do not extrapolate these totals to four amounts: hourly runs complete every
other time, and 30-minute runs about every 90 minutes. Refused runs write
lock/status metadata but no scoring or attributes ledger entries.

## Operations

- `gco capacity supportability -i <type> -r <region> --amount <n>` reads the
  exact-amount snapshot. Add `--history` for the observed distribution and
  transitions, which are a distribution over time, never an equality
  assertion.
- `gco capacity check --enrich-supportability` adds a separately named
  document sibling. Without it, `gco capacity check` output is unchanged.
- The MCP tool `capacity_supportability` is registered only when
  `GCO_ENABLE_SUPPORTABILITY=true` (or `GCO_ENABLE_ALL_TOOLS=true`).

### Rollback

Set `historical.supportability.enabled=false` and redeploy. The function, role,
rule, DLQ, and IAM statements are removed. Additive `_supportability*` items
can remain until TTL; they have no `instance_type` and do not enter existing
history readers. Remove the MCP flag independently to withdraw tool exposure.
There is no ranking fallback that turns missing scores into low or zero.