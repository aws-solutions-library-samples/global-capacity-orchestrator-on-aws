# 0007. Amazon WorkSpaces Applications as a CLI-only capacity reader and session issuer

- **Status:** Accepted
- **Date:** 2026-12-16
- **Deciders:** GCO maintainers
- **Supersedes:** none
- **Superseded by:** none

## Context

Teams that place GPU work with GCO often also stream interactive
applications (CAD, visualization, notebooks) from
[Amazon WorkSpaces Applications](https://docs.aws.amazon.com/appstream2/latest/developerguide/what-is-appstream.html)
fleets, formerly Amazon AppStream 2.0, whose API namespace is still
`appstream`. They want to see whether a fleet can take a user and to hand a
user a session without the console.

The forces:

- **Truth** ([tenet 2](../../TENETS.md#2-tell-the-truth-about-state-and-capacity)):
  `ComputeCapacityStatus.Available` means different things per fleet type. On
  an `ALWAYS_ON` fleet it is idle running instances; on an `ON_DEMAND` fleet
  it is the service-reported count of capacity that starts when a user
  connects; an `ELASTIC` fleet has no pool at all. None of them is a
  reservation, and a streaming URL does not hold an instance.
- **Security** ([tenet 3](../../TENETS.md#3-secure-every-boundary-by-default)):
  `CreateStreamingURL` takes any `UserId`, and the user ID decides whose
  session and persistent storage the URL opens. The API supports no condition
  key on it, so IAM cannot bound it. The URL itself is a bearer link.
- **Scope**: brokering sessions from the deployed regional API would add an
  `appstream` grant to the API pod's role, a caller-to-user mapping inside the
  control plane, and a new route surface, for an integration no deployment has
  validated yet.

## Decision

We will add WorkSpaces Applications as a CLI-only integration, shaped like
the Run:ai reader ([ADR 0006](0006-runai-read-only-capacity-source.md)):
`gco workspaces capacity` and `gco workspaces connect`
(`cli/commands/workspaces_cmd.py`) are the only importers of
`cli/workspaces_applications.py`.

- **No deployed surface.** No API route, CDK resource, IAM grant on a GCO
  role, MCP tool, `BACKENDS` entry or job-queue path. The commands run with
  the operator's own credentials. `tests/test_workspaces_applications.py`
  enforces the import boundary and that no deployed module builds an
  appstream client.
- **An explicit allowlist.** A local JSON file names each Region, fleet,
  stack, application and fleet type. Nothing is discovered from the account,
  and `connect` addresses one fleet: there is no automatic fallback.
- **Truthful rows.** `DescribeFleets` and `ListAssociatedStacks` only. Each row
  carries `observed_at`, `valid_until` and `capacity_reserved: false`; a
  denied, failed or stale read is `unknown`, never 0; the fleet types are
  reported as what they are, and multi-session fleets in session slots.
- **A derived user ID.** `connect` takes the user ID from the caller's
  `sts:GetCallerIdentity` (assumed-role session name or IAM user name,
  sanitized into the API's 2-32 characters with a hash suffix when changed),
  never from a flag.
- **A short, unlogged URL.** `Validity` is 10-300 seconds (60 by default).
  The URL goes to stdout only, and `cli/log_redaction.py` scrubs its shape
  from every log line. The output says "URL issued; capacity not reserved".
- **No fleet lifecycle.** GCO calls no create, start, stop, update or delete
  action.

Out of scope: brokering sessions through the regional API, mapping a GCO
caller to a different WorkSpaces Applications user, cross-fleet or
cross-Region fallback, elastic-fleet capacity, and any fleet management.

## Consequences

### Positive

- Operators see fleet capacity with its real meaning per fleet type and open a
  session for themselves from the same CLI as the rest of GCO.
- A deployment gains no new permission or network path.

### Negative

- Each operator needs `appstream:CreateStreamingURL` on the named fleet and
  stack ARNs, and IAM cannot limit the user ID they could request through the
  AWS CLI directly; the derivation protects only the GCO path.
- CI proves the module against a fake appstream client and calls no AWS. The
  CLI was also validated manually against temporary `ALWAYS_ON` and
  `ON_DEMAND` single-session Linux fleets at commit `db6cab17`: a desktop
  streamed in Chromium, reconnect and full-fleet behavior were observed, the
  debug log held no URL, and the fleets were deleted afterwards. The later
  `e11c2fec` changes are offline-tested. `ELASTIC`, multi-session,
  `application_id`, `AccessDenied`, a second GCO-derived identity and Windows
  were not covered live.

### Neutral

- A brokering service for users without AWS credentials remains possible
  later, in a new ADR, behind the same reader.

## Alternatives considered

### Option B — a peer backend in the regional API

- **Summary:** `/api/v1/workspaces/*` routes, the allowlist in `cdk.json`, a
  scoped grant on the manifest processor's role, the SigV4 caller mapped to a
  user ID by an entitlement table.
- **Why not:** it puts a session-issuing permission for every listed user into
  the control plane before the reader had been validated against a live
  fleet. Only a limited single-session Linux check exists now; a broader one
  would be needed before brokering. Revisit with that evidence and a user-ID
  policy.

### Option C — automatic fallback across fleets

- **Summary:** try an `ON_DEMAND` fleet when an `ALWAYS_ON` one has no idle
  instance.
- **Why not:** a URL from the second fleet can still fail at connect time, so
  the fallback would promise what it cannot check, and silently moving a user
  to another fleet changes their instance type and storage.

## References

- [docs/WORKSPACES_APPLICATIONS.md](../WORKSPACES_APPLICATIONS.md): allowlist,
  IAM policy, output fields
- [CreateStreamingURL](https://docs.aws.amazon.com/appstream2/latest/APIReference/API_CreateStreamingURL.html),
  [ComputeCapacityStatus](https://docs.aws.amazon.com/appstream2/latest/APIReference/API_ComputeCapacityStatus.html),
  [service authorization reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonappstream2.0.html)
- `cli/workspaces_applications.py`, `cli/commands/workspaces_cmd.py`
