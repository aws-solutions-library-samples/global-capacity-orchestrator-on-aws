# Composite Actions

Reusable GitHub Actions composite actions shared across multiple CI workflows. Invoked with `uses: ./.github/actions/<name>`.

## Table of Contents

- [Actions](#actions)
  - [`apt-install-with-retry`](#apt-install-with-retry)
  - [`build-image-with-retry`](#build-image-with-retry)
  - [`build-lambda-package`](#build-lambda-package)
  - [`classify-changes`](#classify-changes)
  - [`docker-build-with-retry`](#docker-build-with-retry)
  - [`docker-pull-with-retry`](#docker-pull-with-retry)
  - [`free-disk-space`](#free-disk-space)
  - [`install-trivy`](#install-trivy)
  - [`setup-buildx-with-retry`](#setup-buildx-with-retry)
  - [`upload-artifact-with-retry`](#upload-artifact-with-retry)
- [Adding a New Action](#adding-a-new-action)

## Actions

### `apt-install-with-retry`

Runs `apt-get update` + `apt-get install` with ordered fallback mirrors, bounded network timeouts, and a retry loop.
GitHub-hosted runners resolve `archive.ubuntu.com` through an ordered mirror list (`/etc/apt/apt-mirrors.txt`); when the first mirror (`azure.archive.ubuntu.com`) is unreachable-but-hanging, stock apt waits out a timeout for **every** index fetch before falling back — observed in CI as ten-plus minutes of `Ign:` lines on a plain `sudo apt-get update` while the job's actual tests never started.
Bounded timeouts alone don't fix that mode: 15 s × 3 retries × ~20 index files still serializes into minutes per attempt.

Three layers, none of which mask real failures: each configured mirror is health-probed once with a 5-second cap and the reachable ones are written to the runner's mirror list in order (apt then falls back across healthy mirrors natively, per fetch; if nothing answers, the list is left untouched);
every fetch is capped (`Acquire::http::Timeout=15`, `Acquire::Retries=3`) so a mirror that degrades mid-run costs seconds; and the update+install pair retries as one unit with backoff, because a failed install often means a stale index, clearing any partially fetched index before each retry.
A genuinely missing package or dependency conflict still fails on the final attempt with the real apt error.
Steps that add a third-party APT repo keep that setup in their own step — the mirror list only governs the Ubuntu archive, and other sources are never touched.

`update` is advisory: its exit code does not fail the attempt, `install` does.
Hosted runner images ship third-party repos this action never needs (Google Chrome, Microsoft, …), and when one of them serves a stale `Packages` index against a freshly signed `Release`, the fetch fails its digest check (`Hash Sum mismatch`) and apt exits non-zero for the whole run —
which failed an `integration:cli-container:podman` job three attempts running while every Ubuntu index was `Hit` and `podman` was installable.
apt already degrades correctly there ("ignored, or old ones used instead"), and no amount of retrying outruns a CDN skew measured in hours.
Letting `install` decide keeps the real signal: a missing package, or a broken index that actually matters, still fails with apt's own error.
The tradeoff is that a stale *Ubuntu* index can yield a slightly older version instead of a hard failure — the right trade for CI on an image that ships a recent index.

**Inputs:**

| Name | Default | Description |
|------|---------|-------------|
| `packages` | (required) | Whitespace- or newline-separated package names to install. |
| `mirrors` | Azure mirror, then `archive.ubuntu.com` | Ordered Ubuntu archive mirror base URLs. First healthy mirror is primary; later entries are apt's native per-fetch fallbacks. Add regional mirrors here for more fallback depth. |
| `no-install-recommends` | `false` | Pass `"true"` to install with `--no-install-recommends`. |
| `attempts` | `3` | Total update+install attempts. Set to `1` to disable retries. |
| `delay` | `15` | Seconds to sleep between attempts. |

**Used by:** `unit-tests.yml` (`unit:bats:shell`), `inference-streaming-proxy.yml` (`unit:node:inference-streaming-proxy`, for `lcov`), `deps-scan.yml` (system tooling), and `integration-tests.yml` (`integration:cli-container:podman`, `integration:cli-container:finch`) — every job that installs Ubuntu packages on a hosted runner.
Steps that add a third-party APT repo first (the Finch job) keep that setup in their own step; this action's `update` then indexes the new source before installing from it.

**Usage:**

```yaml
- name: Install bats + deps (with retry)
  uses: ./.github/actions/apt-install-with-retry
  with:
    packages: bats jq python3-yaml
```

### `build-image-with-retry`

Wraps `docker/build-push-action` with retry-on-failure.
Every build starts by resolving base-image metadata against Docker Hub, whose registry and token endpoints intermittently time out on GitHub runners (`failed to resolve source metadata for docker.io/library/python:3.14.6-slim ... dial tcp ...:443: i/o timeout`) — a network fault that failed an integration job before a single layer was built.
The build-push action has no retry of its own, so one blip fails the job.

Retrying the whole action keeps the GHA layer-cache semantics identical on every attempt, and layers completed by a failed attempt are reused by the next.
Genuine build failures are deterministic and still fail on the final attempt with the real error.
Behaviour matches `docker/build-push-action` on every successful path.
Three attempts with a 15 s / 45 s backoff, matching [`setup-buildx-with-retry`](#setup-buildx-with-retry) (typically paired immediately before this action).

**Inputs (passed straight through to `build-push-action`):**

| Name | Default | Description |
|------|---------|-------------|
| `context` | `.` | Build context |
| `file` | (required) | Dockerfile path |
| `target` | `""` | Stage to build; empty builds the last stage |
| `build-args` | `""` | Newline-separated `KEY=VALUE` build args |
| `tags` | (required) | Image tag(s) |
| `load` | `true` | Load the result into the local image store |
| `cache-from` | `""` | Cache sources |
| `cache-to` | `""` | Cache destinations |

**Used by:** every `integration:docker:*` image job and the kind E2E builds in `integration-tests.yml`, `security:trivy:container-scan` in `security.yml`, and `cve-scan:trivy:container-scan` in `cve-scan.yml`.
Drop-in replacement for `docker/build-push-action` for the input surface above.

**Usage:**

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
    load: true
    cache-from: type=gha,scope=cost-monitor
    cache-to: type=gha,mode=max,scope=cost-monitor,ignore-error=true
```

### `build-lambda-package`

Stages all four generated [Lambda](https://docs.aws.amazon.com/lambda/latest/dg/welcome.html) assets through the build-only
`prepare_cdk_assets()` entry point. [CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) synthesis callers use
`cdk_asset_consumer()` to retain shared locks through app construction and
synthesis. Each asset uses an interprocess lock, a unique staging tree, a
source/full-build completion manifest, and rollback-safe rename publication:

- `lambda/kubectl-applier-simple-build/` — exact Python requirements, handler, and manifests
- `lambda/inference-streaming-proxy-build/` — Node.js 26 handler and production AWS SDK clients from the committed lockfile, with lifecycle scripts disabled
- `lambda/helm-installer-build/` — complete deployable helm-installer Docker context
- `lambda/capacity-supportability-build/` — supportability handler and the locked boto3/botocore it bundles

**Used by:** `unit:cdk:synth`, `unit:cdk:config-matrix`, `unit:cdk:nag-compliance`, `unit:cdk:partitions`, `unit:cdk:project-name-scoping`, `unit:pytest:core` (`unit-tests.yml`), `security:kics:iac` (`security.yml`), and `floci:integration`, `floci:e2e:release-validate` (`floci-tests.yml`)

**Prerequisite:** The calling job must set up Python (via
`actions/setup-python`), install this project's Python package, and set up
Node.js from `.nvmrc` (via `actions/setup-node`) before invoking this action.

**Usage:**

```yaml
steps:
  - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
  - uses: actions/setup-node@8fccf151e3ba8038c300f83b40c8fd1e94f9c5ce  # v7.2.0
    with:
      node-version-file: ".nvmrc"
  - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0  # v7.1.0
    with:
      python-version-file: ".python-version"
  - run: pip install -c requirements-lock.txt -e ".[cdk]"
  - uses: ./.github/actions/build-lambda-package
```

### `classify-changes`

The step behind every gated workflow's `changes` job: it runs [`classify_changes.py`](../scripts/classify_changes.py) for the current event and exposes the verdicts as the outputs `code`, `deps` and `images`, each `"true"` or `"false"`.
On a pull request it fetches the base commit and diffs it against the checked-out head, so the job must check out `github.event.pull_request.head.sha` first (depth 1 is enough; both sides are single commits).
Any other event gets every output `"true"` without a diff, so pushes and dispatched runs run every filtered job.
The verdicts and the paths behind them go to the step summary.

**Outputs:**

| Name | Description |
|------|-------------|
| `code` | `"false"` only when every changed path is documentation (Markdown outside `lambda/`, pictures under `images/`) |
| `deps` | `"true"` when `pyproject.toml`, `requirements-lock.txt` or `.github/workflows/unit-tests.yml` changed |
| `images` | `"true"` when an image input or the image scans' configuration changed |

**Used by:** the `changes` job of `unit-tests.yml`, `integration-tests.yml`, `floci-tests.yml`, `security.yml`, `mooncake-image.yml` and `grafana-dashboards.yml`.
See [Path filters](../CI.md#path-filters) for which jobs read which output.

**Usage:**

```yaml
changes:
  name: "changes"
  runs-on: ubuntu-26.04
  timeout-minutes: 2
  if: github.event_name != 'pull_request' || github.event.pull_request.draft == false
  outputs:
    code: ${{ steps.classify.outputs.code }}
  steps:
    - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
      with:
        ref: ${{ github.event.pull_request.head.sha || github.sha }}
        fetch-depth: 1
    - id: classify
      uses: ./.github/actions/classify-changes
```

### `docker-build-with-retry`

Runs a plain `docker build` (the daemon's default builder — no Buildx) with a retry loop, for jobs that deliberately want the image built exactly as a contributor's `docker build` would produce it.
Same failure class as [`build-image-with-retry`](#build-image-with-retry): Docker Hub registry timeouts while resolving base-image metadata.
Layers completed by a failed attempt stay in the daemon cache, so retries resume rather than rebuild.
Genuine build failures still fail on the final attempt with the real error.

**Inputs:**

| Name | Default | Description |
|------|---------|-------------|
| `dockerfile` | `""` | Dockerfile path passed to `-f` (empty = the context default) |
| `tag` | (required) | Image tag passed to `-t` |
| `context` | `.` | Build context directory |
| `attempts` | `3` | Total attempts. Set to `1` to disable retries. |
| `delay` | `15` | Seconds between attempts, doubled after each failure |

**Used by:** `integration:docker:cli` (`integration-tests.yml`) — the native-arch matrix that intentionally avoids Buildx and the GHA cache.

**Usage:**

```yaml
- name: Build CLI container
  uses: ./.github/actions/docker-build-with-retry
  with:
    dockerfile: Dockerfile.cli
    tag: gco-dev
```

### `docker-pull-with-retry`

Pulls one or more pinned container images with a retry loop, so a following `docker run` finds them in the local cache.
Docker Hub's registry and token endpoints intermittently time out on GitHub runners (`auth.docker.io ... Client.Timeout exceeded while awaiting headers`), and because a plain `docker run` pulls implicitly with no retry, a single blip failed a lint job whose checks never ran.
Retrying with backoff makes that class self-healing; a genuinely missing or unauthorised image still fails on the final attempt with the real registry error.

**Inputs:**

| Name | Default | Description |
|------|---------|-------------|
| `images` | (required) | Whitespace- or newline-separated image references. Always pin a tag. An image a security or lint gate runs is pinned by tag and manifest-list digest (`<repository>:<tag>@sha256:<digest>`), held once in the job's `*_IMAGE` env, so a re-pushed tag cannot change what the gate runs; `test_gate_images_are_pinned_by_tag_and_digest` requires that shape. |
| `attempts` | `3` | Total attempts per image. Set to `1` to disable retries. |
| `delay` | `15` | Seconds to sleep between attempts. |

**Used by:** `lint.yml` (`lint:hadolint:dockerfile`, `lint:shellcheck:shell`), `security.yml` (`security:trufflehog:secrets`, `security:gitleaks:secrets`, `security:checkov:iac`, `security:kics:iac`),
`integration-tests.yml` (`integration:docker:cli` — DinD probe base image; every `integration:kind:*` job — kind node image, plus the probe and emulator images cluster-e2e and cost-pipeline load and the example images examples-smoke runs), and `mooncake-image.yml` — every job that runs or builds from a Docker Hub image it did not itself build.

**Usage:**

```yaml
env:
  # Tag and manifest-list digest; the real value is in lint.yml.
  SHELLCHECK_IMAGE: "koalaman/shellcheck-alpine:v0.12.0@sha256:<digest>"
steps:
  - name: Pre-pull shellcheck image
    uses: ./.github/actions/docker-pull-with-retry
    with:
      images: ${{ env.SHELLCHECK_IMAGE }}
  - name: Run strict ShellCheck on every tracked shell script
    run: |
      git ls-files -z -- '*.sh' > "${RUNNER_TEMP}/shellcheck-files.z"
      xargs -0 -r -- docker run --rm --entrypoint /bin/shellcheck \
        -v "${PWD}:/repo:ro" -w /repo "$SHELLCHECK_IMAGE" \
        --severity=style --external-sources -- \
        < "${RUNNER_TEMP}/shellcheck-files.z"
```

### `free-disk-space`

Reclaims disk on GitHub-hosted Ubuntu runners for disk-heavy jobs, but only when the runner has less free space than the job needs.
A disk that fills mid-run fails the job with a false negative: coverage.py's `.coverage` flush raises `sqlite3.OperationalError: database or disk is full`, which xdist surfaces as a pytest `INTERNALERROR` / `KeyError: <WorkerController gwN>`, and an image pull or `kind load` stops with "no space left on device".

Each caller passes `required-gb`, the space its own peak needs plus a margin.
The action reads the least free space across the disks holding `/` (Docker, the toolcache), the workspace and `RUNNER_TEMP` (the job's `TMPDIR`), and skips the cleanup when that is enough.
Ubuntu 26.04 runners start with about 86 GiB free (106 GiB on arm64), so on today's images the cleanup is skipped everywhere; it took 0.2 to 5.2 minutes per job on the v9.4.0 push.
On a runner with less space (older images had about 14 GB free on the root volume) it removes large preinstalled toolchains the build never uses (Android SDK, .NET, Haskell/GHC, Swift, PowerShell, Chromium) and prunes cached Docker images, which reclaimed about 30 GiB on amd64 and 14 GiB on arm64.
It prints `df -h /` and its decision either way, and warns when the runner is still short after the cleanup.

**Inputs:**

| Name | Default | Description |
|------|---------|-------------|
| `required-gb` | (required) | Free space in GiB (the unit `df -h` prints as `G`) the job needs. A whole number; anything else fails the step. |

**Safe by design:**

- Leaves `/opt/hostedtoolcache` untouched — `actions/setup-python` serves the job's interpreter from there (e.g. `/opt/hostedtoolcache/Python/3.14.x`), so removing it would break the run.
- Every removal is best-effort (`|| true`), so a missing directory on a future runner-image revision can never fail the job.

**Used by:** `unit:pytest:core (shard N/M)`, `unit:cdk:config-matrix`, `unit:cdk:nag-compliance`, `unit:cdk:partitions`, `unit:cdk:project-name-scoping` (`unit-tests.yml`), `integration:kind:cluster-e2e`, `integration:kind:cost-pipeline`, `integration:kind:examples-smoke` (`integration-tests.yml`), and `integration:docker:mooncake-image` (`mooncake-image.yml`).
Each call site's comment gives the measurement or estimate its `required-gb` rests on.

`tests/test_free_disk_space_action.py` runs the script against stubbed `df`, `sudo` and `docker`, and requires every call site to pass a whole-number `required-gb`.
Add the step right after `actions/checkout` (before the Python/Node setup and install steps) so the space exists for the whole job, and size `required-gb` from the job's measured peak.

**Usage:**

```yaml
steps:
  - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
  - uses: ./.github/actions/free-disk-space
    with:
      required-gb: 25
  - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0  # v7.1.0
    with:
      python-version-file: ".python-version"
```

### `install-trivy`

Installs a pinned Trivy binary by wrapping the official `aquasecurity/setup-trivy` installer.
A thin shim so workflows reference one place and the installer version + pin live here, not duplicated across `security.yml` and `cve-scan.yml`.

**Why wrap `setup-trivy` instead of `curl ... contrib/install.sh | sh`:**

- **Supply chain** — `setup-trivy` SHA-pins the `aquasecurity/trivy` ref it pulls `install.sh` from, so the install script is itself pinned.
  A raw `curl | sh` from the upstream `main` branch runs whatever is there at runtime, unpinned.
- **Reliability** — the previous raw-curl step intermittently failed when the `raw.githubusercontent.com` fetch was throttled or dropped mid-download (a hard exit 1 right after the version resolved).
  `setup-trivy` installs via a pinned `actions/checkout` + release download and caches the binary, so most runs restore it without touching that path.

**Why `setup-trivy` (installer), not `trivy-action` (scanner):** our jobs run `trivy fs` / `trivy image` directly with a two-pass JSON+table pattern and flags (`--file-patterns`, dual `--exit-code`, `--skip-version-check`) that don't map onto `trivy-action`'s single-run model.
This action only puts the pinned binary on `PATH`; the run steps stay in the workflows.

**Inputs:**

| Name | Default | Description |
|------|---------|-------------|
| `version` | `v0.77.0` | Trivy version tag. **The default is THE Trivy pin for this repository** — callers pass no version, so bumping the default bumps every workflow at once. Tracked for drift by dependency_scan.py via `extract_install_trivy_pin`. |
| `github-token` | `""` | Token forwarded to `setup-trivy` for the install-script checkout (authenticated API limit vs anonymous). Pass `${{ github.token }}`. |

**Used by:** `security:trivy:filesystem`, `security:trivy:container-scan` (`security.yml`), and `cve-scan.yml` — all inherit the pin from the `version` default.
`setup-trivy` itself is SHA-pinned in `action.yml` with its release tag in the trailing comment (`verify_action_pins.py` checks the two agree); bump it there after reviewing a newer release.

**Usage:**

```yaml
- uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
- name: Install pinned Trivy
  uses: ./.github/actions/install-trivy
  with:
    github-token: "${{ github.token }}"
- run: trivy fs --severity HIGH,CRITICAL .
```

### `setup-buildx-with-retry`

Wraps `docker/setup-buildx-action` with retry-on-failure.
Creating a `docker-container` builder pulls the BuildKit image from Docker Hub, so the same token-endpoint timeouts described above can fail a job before anything is built — one such blip failed a Trivy container scan before any image existed to scan.
The action has no retry of its own.
Retrying the whole action rather than pre-pulling a hard-coded BuildKit tag keeps this correct if the pinned buildx version changes the image it resolves.

Behaviour matches `docker/setup-buildx-action` for every successful path; the only observable difference is on transient failures. Three attempts with a 15 s / 45 s backoff.

**Inputs:**

| Name | Default | Description |
|------|---------|-------------|
| `driver-opts` | `""` | Builder driver options, passed straight through. |

**Used by:** `security.yml` (`security:trivy:container-scan`) and every `integration:docker:*` / kind E2E job in `integration-tests.yml`. Drop-in replacement for `docker/setup-buildx-action`.

**Usage:**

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

### `upload-artifact-with-retry`

Wraps `actions/upload-artifact` with an inline retry loop.
The GitHub Actions artifact backend occasionally returns 5xx or 403s during the finalize step (after the bytes are fully uploaded), and the default upload action surfaces those as a hard job failure.
This composite retries the upload up to 3 times with a 30 s / 60 s backoff so a flaky finalize doesn't fail an otherwise-green CI run.

Behaviour matches `actions/upload-artifact` for every successful path; the only observable difference is on transient failures.

**Inputs (passed straight through to `upload-artifact`):**

| Name | Default | Description |
|------|---------|-------------|
| `name` | (required) | Artifact name |
| `path` | (required) | File or directory path(s) to upload |
| `retention-days` | `""` | Retention period in days |
| `if-no-files-found` | `warn` | Behaviour when no matching files exist (`warn` / `error` / `ignore`) |
| `overwrite` | `false` | Whether to overwrite an existing artifact with the same name |
| `include-hidden-files` | `false` | Whether to include hidden files in the upload |

**Used by:** every workflow that uploads artifacts — `unit-tests.yml`, `inference-streaming-proxy.yml`, `integration-tests.yml`, `floci-tests.yml`, `security.yml`, `mooncake-image.yml`, `cve-scan.yml`.
Drop-in replacement for `actions/upload-artifact`.

**Usage:**

```yaml
- name: Upload coverage artifacts
  if: always()
  uses: ./.github/actions/upload-artifact-with-retry
  with:
    name: pytest-coverage
    path: |
      htmlcov/
      coverage.xml
    retention-days: 7
```

## Adding a New Action

1. Create a new directory under `.github/actions/` (e.g. `my-action/`)
2. Add an `action.yml` with `runs: using: "composite"` and your steps
3. Reference it in workflows with `uses: ./.github/actions/my-action`
4. Document it under [Actions](#actions) above
5. Add an anchor link in the [Table of Contents](#table-of-contents) so the action is discoverable from the top of the file
6. Add a short `README.md` to the action's directory (behavior, inputs or outputs, usage) that links back to its section here; `tests/test_directory_readmes.py` requires one in every directory
