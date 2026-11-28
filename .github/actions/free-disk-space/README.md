# Free Disk Space Action

This composite action reclaims storage on GitHub-hosted Ubuntu runners for
large dependency installs, coverage collection, [CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html)
synthesis and kind clusters, when the runner has less free space than the job
needs.

## Table of Contents

- [Behavior](#behavior)
- [Safety Boundaries](#safety-boundaries)
- [Usage](#usage)

## Behavior

The caller passes `required-gb`, the free space in GiB its job needs. The
action reports root-volume usage and reads the least free space across `/`,
the workspace and `RUNNER_TEMP`. When that covers `required-gb` it skips the
cleanup. Otherwise it removes preinstalled toolchains unused by this project,
prunes cached Docker images, reports the resulting free space, and warns if
the job is still short. Every cleanup command is best-effort so runner-image
changes do not fail CI; a `required-gb` that is not a whole number fails the
step.

## Safety Boundaries

`/opt/hostedtoolcache` is intentionally preserved because `actions/setup-python`
uses it. Run this action only on disposable GitHub-hosted CI runners, never on a
persistent developer or production host.

## Usage

```yaml
- uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
- uses: ./.github/actions/free-disk-space
  with:
    required-gb: 25
- uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0  # v7.1.0
  with:
    python-version-file: ".python-version"
```

See [`action.yml`](action.yml) for the exact cleanup list, and
[`../README.md`](../README.md#free-disk-space) for the jobs that use it.
