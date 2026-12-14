# Build Image with Retry Action

This composite action wraps `docker/build-push-action` with bounded retries, so a registry timeout while Buildx resolves a base image does not fail a job before a single layer is built.

## Table of Contents

- [Behavior](#behavior)
- [Inputs](#inputs)
- [Usage](#usage)

## Behavior

The action runs the build up to three times.
A failed first attempt waits 15 seconds and a failed second attempt waits 45 seconds; the third attempt is allowed to fail the job.
Every attempt passes the same inputs to the same pinned release of `docker/build-push-action`, so the GitHub Actions layer cache behaves identically each time and the layers a failed attempt finished are reused by the next.
A real build failure, such as a bad Dockerfile or a failing `RUN` step, is deterministic and still fails on the third attempt with its own error.
Successful behavior matches the wrapped action.

## Inputs

Each input is passed straight through to `docker/build-push-action`.

| Input | Required | Default | Purpose |
|---|---:|---|---|
| `context` | No | `.` | Build context |
| `file` | Yes | | Dockerfile path |
| `target` | No | `""` | Stage to build; empty builds the last stage |
| `build-args` | No | `""` | Build arguments, one `KEY=VALUE` per line |
| `tags` | Yes | | Image tags |
| `load` | No | `true` | Load the result into the local image store |
| `cache-from` | No | `""` | Cache sources |
| `cache-to` | No | `""` | Cache destinations |

## Usage

```yaml
- uses: ./.github/actions/setup-buildx-with-retry
- name: Build image
  uses: ./.github/actions/build-image-with-retry
  with:
    context: .
    file: service_images/Dockerfile.service
    target: cost-monitor
    build-args: SERVICE=cost-monitor
    tags: cost-monitor:ci
    cache-from: type=gha,scope=cost-monitor
    cache-to: type=gha,mode=max,scope=cost-monitor,ignore-error=true
```

The action is usually paired with [`setup-buildx-with-retry`](../setup-buildx-with-retry/README.md), which creates the builder it uses.

See [`action.yml`](action.yml) for the pinned release of the wrapped action, and [`../README.md`](../README.md#build-image-with-retry) for the failure it answers and the jobs that use it.
