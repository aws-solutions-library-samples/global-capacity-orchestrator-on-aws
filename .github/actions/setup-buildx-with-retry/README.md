# Setup Buildx with Retry Action

This composite action wraps `docker/setup-buildx-action` with bounded retries, so a registry timeout while the builder pulls its BuildKit image does not fail a job before anything is built.

## Table of Contents

- [Behavior](#behavior)
- [Inputs](#inputs)
- [Usage](#usage)

## Behavior

The action runs the setup up to three times.
A failed first attempt waits 15 seconds and a failed second attempt waits 45 seconds; the third attempt is allowed to fail the job.
Every attempt runs the same pinned release of `docker/setup-buildx-action` with the same input.
It retries the whole action instead of pulling a BuildKit tag ahead of time, so it stays correct when a new Buildx release resolves a different image.
Successful behavior matches the wrapped action.

## Inputs

| Input | Required | Default | Purpose |
|---|---:|---|---|
| `driver-opts` | No | `""` | Builder driver options, passed straight through |

## Usage

```yaml
- uses: ./.github/actions/setup-buildx-with-retry
- uses: ./.github/actions/build-image-with-retry
  with:
    file: service_images/Dockerfile.service
    target: my-service
    build-args: SERVICE=my-service
    tags: my-service:ci
    cache-from: type=gha,scope=my-service
```

The action is usually followed by [`build-image-with-retry`](../build-image-with-retry/README.md), which builds with the builder it creates.

See [`action.yml`](action.yml) for the pinned release of the wrapped action, and [`../README.md`](../README.md#setup-buildx-with-retry) for the failure it answers and the jobs that use it.
