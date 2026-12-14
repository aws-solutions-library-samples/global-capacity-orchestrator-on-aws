# Docker Pull with Retry Action

This composite action pulls one or more container images with a retry loop, so the `docker run` or `kind load` that follows finds them in the local cache.

## Table of Contents

- [Behavior](#behavior)
- [Inputs](#inputs)
- [Usage](#usage)

## Behavior

A plain `docker run` pulls its image implicitly and without a retry, so one registry timeout fails a job whose checks never ran.
The action pulls each image in `images` up to `attempts` times, sleeping `delay` seconds between attempts.
An image that does not exist, or that the runner may not pull, still fails on the last attempt with the registry's own error.
An empty `images` input fails the step at once.

Put the step directly before the one that runs the image.

## Inputs

| Input | Required | Default | Purpose |
|---|---:|---|---|
| `images` | Yes | | Image references, separated by spaces or newlines, each with a pinned tag |
| `attempts` | No | `3` | Total attempts per image; `1` turns retries off |
| `delay` | No | `15` | Seconds to sleep between attempts |

An image that a lint or security gate runs is pinned by tag and manifest-list digest (`<repository>:<tag>@sha256:<digest>`), held once in the job's `*_IMAGE` environment variable, so a tag that is pushed again cannot change what the gate runs.
`tests/test_supply_chain_integrity.py` requires that shape.

## Usage

```yaml
- name: Pre-pull shellcheck image
  uses: ./.github/actions/docker-pull-with-retry
  with:
    images: ${{ env.SHELLCHECK_IMAGE }}
```

See [`action.yml`](action.yml) for the script, and [`../README.md`](../README.md#docker-pull-with-retry) for the failure it answers and the jobs that use it.
