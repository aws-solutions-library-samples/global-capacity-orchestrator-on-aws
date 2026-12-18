# Amazon WorkSpaces Applications fleets

`gco workspaces capacity` and `gco workspaces connect` read the capacity of
[Amazon WorkSpaces Applications](https://docs.aws.amazon.com/appstream2/latest/developerguide/what-is-appstream.html)
fleets you already run and issue you a short-lived streaming URL on one of
them. Amazon WorkSpaces Applications was called Amazon AppStream 2.0, and its
API, IAM actions and ARNs still use the `appstream` namespace.

Both commands run on your machine with your own AWS credentials. GCO deploys
nothing for them, and it creates, starts, stops, resizes and deletes no fleet
or stack. [ADR 0007](adr/0007-workspaces-applications-cli-only.md) records
why.

## Table of Contents

- [What it does not do](#what-it-does-not-do)
- [Configure the allowlist](#configure-the-allowlist)
- [IAM permissions](#iam-permissions)
- [Read the capacity output](#read-the-capacity-output)
- [Connect](#connect)
- [The user ID](#the-user-id)
- [Keeping the URL out of logs](#keeping-the-url-out-of-logs)
- [What the tests prove](#what-the-tests-prove)

## What it does not do

- It reads only the fleets you list. Nothing is discovered from the account.
- It reserves nothing. No capacity row and no streaming URL holds an instance
  for you; every row says `capacity_reserved: false`.
- It does not fall back. When a fleet refuses a session, `connect` reports the
  refusal and stops; it does not try another fleet.
- Its rows are not part of `gco capacity recommend-region`, the job queue or
  any GCO API route, and the MCP server has no tool for it.

## Configure the allowlist

Write a JSON file and pass it with `--config FILE`, or point
`GCO_WORKSPACES_APPLICATIONS_CONFIG` at it. Without either, both commands
answer that the integration is not configured.

```json
{
  "streaming_url_validity_seconds": 60,
  "capacity_ttl_seconds": 60,
  "fleets": [
    {
      "region": "us-east-1",
      "fleet": "cad-always-on",
      "stack": "cad",
      "application": "cad",
      "application_id": "CADApp",
      "fleet_mode": "ALWAYS_ON"
    },
    {
      "region": "us-east-1",
      "fleet": "cad-on-demand",
      "stack": "cad",
      "application": "cad",
      "fleet_mode": "ON_DEMAND"
    }
  ]
}
```

| Key | Meaning |
|---|---|
| `streaming_url_validity_seconds` | `Validity` of each streaming URL, 10-300 seconds (default 60). The API allows up to 7 days; GCO keeps it short because the URL opens a session for whoever holds it |
| `capacity_ttl_seconds` | How long a capacity row stays valid after `observed_at` (5-900, default 60); after `valid_until` its fit reads `unknown` |
| `fleets[].region`, `fleet`, `stack` | The fleet and the stack you stream it through. Each combination may appear once |
| `fleets[].application` | Your name for what the fleet serves, used to filter `capacity` (`-a`) |
| `fleets[].application_id` | Optional `ApplicationId` passed to `CreateStreamingURL` (the name from Image Assistant, or `Desktop`). Without it, a desktop stack opens the application catalog and no session starts until the user clicks the Desktop tile. On a desktop stack, `"Desktop"` opens the desktop directly; one ELASTIC Windows fleet was live-validated, not every desktop stack (see [Live validation scope](#live-validation-scope)) |
| `fleets[].fleet_mode` | `ALWAYS_ON`, `ON_DEMAND` or `ELASTIC`, as the fleet was created. A fleet that reports another type is not used |

The file holds identifiers only. Unknown keys are refused, so a credential
cannot be stored in it.

## IAM permissions

The identity that runs the commands needs:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ReadFleets",
      "Effect": "Allow",
      "Action": "appstream:DescribeFleets",
      "Resource": "*"
    },
    {
      "Sid": "ReadAssociationsAndSessions",
      "Effect": "Allow",
      "Action": ["appstream:ListAssociatedStacks", "appstream:DescribeSessions"],
      "Resource": [
        "arn:aws:appstream:us-east-1:111122223333:fleet/cad-always-on",
        "arn:aws:appstream:us-east-1:111122223333:fleet/cad-on-demand",
        "arn:aws:appstream:us-east-1:111122223333:stack/cad"
      ]
    },
    {
      "Sid": "IssueStreamingUrls",
      "Effect": "Allow",
      "Action": "appstream:CreateStreamingURL",
      "Resource": [
        "arn:aws:appstream:us-east-1:111122223333:fleet/cad-always-on",
        "arn:aws:appstream:us-east-1:111122223333:fleet/cad-on-demand",
        "arn:aws:appstream:us-east-1:111122223333:stack/cad"
      ]
    }
  ]
}
```

`DescribeFleets` has no resource type in the
[service authorization reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonappstream2.0.html),
so it takes `*`; GCO names the fleet in every call. `CreateStreamingURL`
requires both the fleet and the stack ARN, so list exactly the allowlisted
ones: the example covers both fleets of the sample allowlist, and a fleet
missing from the policy answers `AccessDenied` (shown as `unknown`). `capacity` alone needs only the first two statements, and
`DescribeSessions` is optional: without it `connect` reports
`existing_session: null`.

`CreateStreamingURL` supports no condition key on the user ID (the
`appstream:userId` key applies only to the `Stream` action of SAML
federation). IAM therefore cannot limit which user ID a principal with
`CreateStreamingURL` asks for: grant it only to people who may open sessions
as any user of those stacks, which is why GCO derives the ID instead of taking
it from a flag (see [The user ID](#the-user-id)).

## Read the capacity output

```bash
gco workspaces capacity --config fleets.json
gco -o json workspaces capacity -r us-east-1 -a cad
```

One row per allowlisted fleet, from `DescribeFleets` and
`ListAssociatedStacks`:

| Field | Meaning |
|---|---|
| `state`, `observed_mode`, `instance_type`, `platform` | As `DescribeFleets` reports them |
| `instances` | `ComputeCapacityStatus` `Desired`, `Running`, `InUse`, `Available` |
| `user_sessions` | `DesiredUserSessions`, `ActualUserSessions`, `ActiveUserSessions`, `AvailableUserSessions` (multi-session fleets) |
| `available_sessions`, `available_sessions_unit` | What a new user could take: `Available` instances on a single-session fleet, `AvailableUserSessions` slots on a multi-session one, `null` on an elastic fleet |
| `stack_associated` | Whether the allowlisted stack is associated with the fleet |
| `session_fit` | `available_now`, `start_on_connect`, `none` or `unknown` (below) |
| `capacity_reserved` | Always `false` |
| `status`, `error`, `notes` | `unknown` with the API error code when a read was denied or failed |
| `observed_at`, `valid_until` | When GCO read the fleet, and `capacity_ttl_seconds` later |

The fleet types read differently:

- **`ALWAYS_ON`**: `Available` is what the service last reported for
  `ComputeCapacityStatus`. It can trail a newly started session, so it can be
  higher than the real idle count, and it is not a guaranteed lower bound; in
  the one live check the lag was about 47 seconds from session start. Another
  user can take an instance before you connect.
  `session_fit` is `available_now` when it is above 0.
- **`ON_DEMAND`**: `Available` is the service-reported available count. The
  capacity starts on connect and is not running compute at read time; desktop
  starts took about 1-3 minutes in the two live checks. The start can fail.
  `session_fit` is `start_on_connect` when it is above 0.
- **`ELASTIC`**: there is no instance pool; the service draws from a shared
  pool when a user connects, so GCO cannot see capacity ahead of a session.
  `session_fit` is `unknown`.
- **Multi-session fleets** (`MaxSessionsPerInstance` above 1) are counted in
  session slots, not instances. The service counters trail session starts and
  ends by minutes and can overstate immediately usable capacity while they
  catch up; a positive reading is not a reservation.

`session_fit` is `none` when the fleet is not `RUNNING`, the stack is not
associated with it, or the available count is 0. It is `unknown`, never `none`
or 0, when a read was denied or failed, a count is missing, the fleet reports
another type than the allowlist, or the row is past `valid_until`.

## Connect

```bash
gco workspaces connect --config fleets.json --fleet cad-always-on
```

`connect` reads the fleet first and refuses, before any URL is issued, when it
is not `RUNNING`, reports another type than the allowlist, or is not
associated with the stack. It then calls `CreateStreamingURL` for your user ID
with the configured `Validity` and prints:

```text
URL issued; capacity not reserved.
  Fleet cad-always-on (ALWAYS_ON), stack cad, us-east-1, user alice@example.com
  Expires 2026-12-16T12:01:00Z (open it before then; it is a bearer link: do not share or paste it)
https://appstream2.us-east-1.aws.amazon.com/authenticate?parameters=...
```

When the fleet showed no available instance or slot as the URL was issued
(`session_fit_at_issue: none`), the output adds a line saying the session will
probably fail to start until capacity frees up.

The session starts when the URL is opened, and it can still fail then (for
example, when an on-demand instance cannot start). The capacity read before
the call guarantees nothing. A refusal from the API, such as
`ResourceNotAvailableException`, is reported with its code, and no other fleet
is tried. When `DescribeSessions` shows you already have a session on the
fleet, the output says the URL reconnects to it: the service reconnects a user
to an active session rather than starting a second one.

## The user ID

The WorkSpaces Applications user ID decides whose session, home folder and
application settings a URL opens, so `connect` never takes it from a flag. It
calls `sts:GetCallerIdentity` and uses the session name of an assumed role
(`arn:aws:sts::111122223333:assumed-role/Engineers/alice@example.com` gives
`alice@example.com`) or the name of an IAM user. A name that already fits the
API's `UserId` (2-32 characters of letters, digits and `_+=,.@-`) is used as it
is. Any other name has disallowed characters replaced with `_` and is cut to
23 characters, followed by `-` and 8 hex digits of the name's SHA-256, so two
different names never fold into one ID. The account root and federated users
are refused.

The ID is a person's name, not a principal: only the session or user name is
used, not the account, role or path. An IAM user `alice` and an assumed-role
session named `alice` under any role, in any account, get the same user ID,
and so share one WorkSpaces Applications identity: the same active session,
home folder and application settings on stacks that persist them. This is
intended when the name identifies one person (as IAM Identity Center session
names do); where unrelated principals can carry the same name, do not
allowlist their fleets for both.

Who may pick a session name is decided in IAM: restrict
`sts:RoleSessionName` in the role's trust policy (IAM Identity Center sets it
to the user name) so one person cannot assume a role under another person's
name. This keeps only the ID that GCO derives honest; it is not a control on
the API. Anyone allowed `appstream:CreateStreamingURL` on a fleet and stack
can still send any `UserId` through the AWS CLI or SDK directly, because the
action has no condition key on it (see [IAM permissions](#iam-permissions)).

## Keeping the URL out of logs

The URL is printed on stdout only. `cli/log_redaction.py` replaces any
`https://appstream2.*/authenticate?...` query string, and the value of any
`StreamingURL` or `streaming_url` key, with `[REDACTED]` in every log line the
CLI writes, `-v` and `--debug-aws` included. Do not paste the output of
`connect` into tickets or chats; the URL is a bearer link until it expires.

## What the tests prove

`tests/test_workspaces_applications.py` runs every path against an in-memory
fake of the appstream and STS clients: each fleet type, multi-session slots,
denied, failed and stale reads as unknown, the stack association across pages,
the user ID derivation, each refusal before a URL, API errors reported without
fallback, and that the URL never reaches a log record. It also fails if any
module other than `cli/commands/workspaces_cmd.py` imports the reader or any
deployed module builds an appstream client. No test calls AWS.

## Live validation scope

The CLI was exercised against temporary single-session Linux fleets at commit
`db6cab17`: one `ALWAYS_ON` and one `ON_DEMAND` fleet in one Region, each with
one `stream.standard.small` instance, created and deleted for the check. For
each fleet, the URL from `connect` was opened in headless Chromium, which
streamed a desktop, and `DescribeSessions` reported the session
`ACTIVE`/`CONNECTED` under the user ID derived from the caller's STS session
name. A second `connect` by the same user reported `existing_session: true`
and reconnected to the same session. A second user on the full fleet got "No
streaming resources are available." Refusals were checked live for an
unallowlisted fleet, a stack not associated with the fleet, a fleet type
mismatch, a fleet that was not `RUNNING`, and a missing fleet. The
`--debug-aws` log of a real `CreateStreamingURL` call contained no URL, and
the fleets, stacks and associations were deleted afterwards.

The later `e11c2fec` changes (counter wording, reconnect warning suppression
and catalog documentation) are offline-tested except for the fleet-mode
coverage below. ON_DEMAND's start-on-connect behavior was observed through
start latency, not through EC2 instance state.

### Fleet-mode validation

On 2026-12-18 in us-east-1, temporary fleets were created and deleted to check
the CLI at `cf46db5e`; its tree differs from squash-merged #618 (`dffd9bb0`)
only in `.github/config/.trivyignore`, so the evidence applies to the WorkSpaces
code in the current release. ELASTIC on `WINDOWS_SERVER_2019` with the
service-managed base image and `stream.standard.small` passed:
`available_sessions` stayed `null`, `session_fit` stayed `unknown`,
`capacity_reserved` stayed `false`, and `application_id: "Desktop"` opened the
desktop directly. Multi-session on `AppStream-WinServer2022-12-16-2026` with
`stream.standard.small` and `MaxSessionsPerInstance=2` passed: two users shared
one instance, a same-user reconnect kept its session, and a third user was
refused. The second and third users used raw `CreateStreamingURL`, not a second
GCO-derived identity. An `AccessDenied` principal got exit code 1, no URL and
no fallback. ON_DEMAND remains covered only by the single-session Linux check
above; same-user ELASTIC reconnect and Linux desktops in these fleet modes
were not exercised. One Region/mode/image is not a compatibility matrix;
ELASTIC rejects `ImageName`/`ImageArn`.
