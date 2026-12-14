# APT Install with Retry Action

This composite action runs `apt-get update` and `apt-get install` on a GitHub-hosted Ubuntu runner with health-probed mirrors, bounded fetch timeouts and a retry loop, so one slow or stale Ubuntu mirror cannot stall or fail a job.

## Table of Contents

- [Behavior](#behavior)
- [Inputs](#inputs)
- [Usage](#usage)

## Behavior

The action works in three layers:

1. When the runner resolves apt through a mirror list (`/etc/apt/apt-mirrors.txt`), it probes each mirror in `mirrors` once, for at most 5 seconds, and writes the reachable ones to that list in the order given. When no mirror answers, it leaves the list as it found it.
2. It caps every fetch (`Acquire::http::Timeout=15`, `Acquire::https::Timeout=15`, `Acquire::Retries=3`), so a mirror that degrades mid-run costs seconds.
3. It retries `update` and `install` as one unit, up to `attempts` times, sleeping `delay` seconds and deleting any partially fetched index between attempts.

`apt-get update` is advisory: a non-zero exit only prints a warning, because a stale third-party repository on the runner image can fail it while every Ubuntu index is current.
`apt-get install` decides the attempt, so a package that does not exist or a dependency conflict still fails the step, on the last attempt, with apt's own error.
An empty `packages` input fails the step at once.

## Inputs

| Input | Required | Default | Purpose |
|---|---:|---|---|
| `packages` | Yes | | Package names, separated by spaces or newlines |
| `mirrors` | No | The Azure mirror, then `archive.ubuntu.com` | Ubuntu archive mirror base URLs, in order of preference |
| `no-install-recommends` | No | `false` | `"true"` installs with `--no-install-recommends` |
| `attempts` | No | `3` | Total attempts of `update` plus `install`; `1` turns retries off |
| `delay` | No | `15` | Seconds to sleep between attempts |

## Usage

```yaml
- name: Install bats + deps (with retry)
  uses: ./.github/actions/apt-install-with-retry
  with:
    packages: bats jq python3-yaml
```

A step that adds a third-party APT repository keeps that setup in a step of its own, before this one: the mirror list governs only the Ubuntu archive.

See [`action.yml`](action.yml) for the script, and [`../README.md`](../README.md#apt-install-with-retry) for the failures each layer answers and the jobs that use the action.
