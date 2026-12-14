# Docker Build with Retry Action

This composite action runs a plain `docker build`, on the daemon's default builder, with a retry loop, for jobs that want the image built exactly as a contributor's `docker build` would build it.

## Table of Contents

- [Behavior](#behavior)
- [Inputs](#inputs)
- [Usage](#usage)

## Behavior

The action runs `docker build -t <tag> [-f <dockerfile>] <context>` up to `attempts` times.
After a failed attempt it sleeps `delay` seconds, then doubles the delay for the next one.
The layers a failed attempt finished stay in the daemon's cache, so a retry resumes the build.
A real build failure, such as a bad Dockerfile or a failing `RUN` step, is deterministic and still fails on the last attempt with its own error.

It uses no Buildx builder and no GitHub Actions layer cache.
A job that wants either uses [`build-image-with-retry`](../build-image-with-retry/README.md).

## Inputs

| Input | Required | Default | Purpose |
|---|---:|---|---|
| `dockerfile` | No | `""` | Dockerfile path, passed to `-f`; empty uses the context's default |
| `tag` | Yes | | Image tag, passed to `-t` |
| `context` | No | `.` | Build context directory |
| `attempts` | No | `3` | Total attempts; `1` turns retries off |
| `delay` | No | `15` | Seconds to sleep after the first failure, doubled after each later one |

## Usage

```yaml
- name: Build CLI container
  uses: ./.github/actions/docker-build-with-retry
  with:
    dockerfile: Dockerfile.cli
    tag: gco-dev
```

See [`action.yml`](action.yml) for the script, and [`../README.md`](../README.md#docker-build-with-retry) for the failure it answers and the job that uses it.
