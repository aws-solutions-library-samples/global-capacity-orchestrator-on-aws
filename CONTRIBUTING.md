# Contributing to Global Capacity Orchestrator (GCO)

Thank you for contributing to Global Capacity Orchestrator (GCO)! This guide will help you get started.

## Table of Contents

- [Development Setup](#development-setup)
  - [Prerequisites](#prerequisites)
  - [Using the CLI Container (Recommended)](#using-the-cli-container-recommended)
  - [Local Development Environment (Advanced)](#local-development-environment-advanced)
- [Development Workflow](#development-workflow)
  - [Dependency Management](#dependency-management)
  - [Type Checking](#type-checking)
  - [Complexity Limit](#complexity-limit)
  - [CLI Errors](#cli-errors)
  - [Code the Previous Release Loads During an Upgrade](#code-the-previous-release-loads-during-an-upgrade)
  - [Authentication](#authentication)
  - [Tenet-Driven Decisions](#tenet-driven-decisions)
- [Code Organization](#code-organization)
  - [Directory Structure](#directory-structure)
  - [Adding New Features](#adding-new-features)
- [Testing](#testing)
  - [Running Tests Locally](#running-tests-locally)
  - [Documenting New Tests](#documenting-new-tests)
  - [Pre-Pull-Request Verification](#pre-pull-request-verification)
  - [Live Release Validation Applicability](#live-release-validation-applicability)
  - [CDK Logical IDs](#cdk-logical-ids)
  - [CI/CD Pipeline](#cicd-pipeline)
  - [Integration Tests](#integration-tests)
- [Documentation](#documentation)
- [Code Review Guidelines](#code-review-guidelines)
- [Release Process](#release-process)
- [Best Practices](#best-practices)
- [Common Tasks](#common-tasks)
- [Getting Help](#getting-help)
- [Code of Conduct](#code-of-conduct)

## Development Setup

### Prerequisites

**Recommended path — the CLI container only needs:**

- AWS account with appropriate permissions
- Docker (or Finch / Colima) and Git

The container itself ships Python 3.14, Node.js 26, CDK, kubectl, AWS CLI, and every Python dependency at the exact versions CI uses, so you don't need any of them on your host.

**Host development path additionally needs:**

- Python 3.14+ (the code uses 3.14 syntax such as un-parenthesized `except A, B:` clauses, so older interpreters fail at import)
- Node.js 26 (for CDK)
- kubectl
- A clean virtualenv (or pipx) for the GCO Python deps — see the warning under [Local Development Environment (Advanced)](#local-development-environment-advanced).

> **Strong recommendation:** use the CLI container.
> GCO pins many exact package versions (FastAPI, mypy, Ruff, AWS SDKs, CDK, etc.) so CI is reproducible.
> Installing those on top of an existing Python environment frequently triggers `ResolutionImpossible` / resolver errors.
> The CLI container sidesteps this entirely and matches CI bit-for-bit.

### Using the CLI Container (Recommended)

The CLI container includes all dependencies pre-installed (Python 3.14, Node.js 26, CDK, kubectl, AWS CLI).
This avoids "works on my machine" issues and is the supported path for everything from running tests to deploying stacks.
[`scripts/install-cli-container.sh`](scripts/install-cli-container.sh) builds the image and installs a `gco` shell function that runs the CLI inside it against your checkout — the [Quick Start](QUICKSTART.md#step-1-clone-and-build-the-cli-container) walks through it, including the host-socket pass-through that `gco stacks deploy-all` needs and the Colima/Finch socket notes:

```bash
./scripts/install-cli-container.sh   # builds gco-dev from Dockerfile.cli + installs the `gco` shell function
source ~/.zshrc                      # or ~/.bashrc — the script prints which file it updated
gco stacks list
```

The image is **multi-arch** — Apple Silicon (`linux/arm64`), Intel/x86_64 hosts, and CI all build natively from the same `Dockerfile.cli` because every baked-in binary (kubectl, AWS CLI v2, Docker static client) is selected by `$TARGETARCH`.
Native builds on Apple Silicon take ~2 min; emulated cross-builds (e.g. `--platform linux/amd64` on an arm64 host) take ~7-8 min and are only needed when you specifically want to test the amd64 image.

The function runs the `gco` CLI only. For anything else inside the container — the test-suite, `cdk synth`, an interactive shell — run the image directly:

```bash
# Run tests
docker run --rm \
  -v $(pwd):/workspace \
  -w /workspace \
  gco-dev pytest tests/ -v

# Run CDK commands
docker run --rm \
  -v ~/.aws:/root/.aws:ro \
  -v $(pwd):/workspace \
  -w /workspace \
  -e CDK_DOCKER=docker \
  gco-dev cdk synth

# Interactive shell
docker run -it --rm \
  -v ~/.aws:/root/.aws:ro \
  -v $(pwd):/workspace \
  -w /workspace \
  gco-dev
```

### Local Development Environment (Advanced)

Use this path only if you specifically want to develop on your host (e.g., editor integrations like the Pyright/mypy LSP).
It is not the supported path for one-off deploys or running tests — those should go through the CLI container above.

```bash
# Clone repository
git clone https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws.git
cd global-capacity-orchestrator-on-aws

# Create a *fresh* virtual environment — do not reuse one that already has
# AWS CDK, FastAPI, mypy, or other commonly-pinned packages installed.
python3 -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate

# Install dependencies
pip install -e ".[dev]"
```

If `pip install` fails with `ResolutionImpossible` or "the conflict is caused by..." messages, your venv is not actually clean (or you're on a Python version older than 3.14).
Recreate the venv from scratch or switch to the CLI container — please don't loosen the pins in `pyproject.toml` or `requirements-lock.txt` to make local install work, since CI will reject the lockfile drift.

## Development Workflow

### Dependency Management

GCO uses exact-pinned Python dependencies in `pyproject.toml` with a committed transitive lock (`requirements-lock.txt`).
It also owns two isolated npm graphs, each with exact direct pins, a committed `package-lock.json`, an npm `packageManager` pin, Dependabot coverage, and CI audit enforcement.

#### Dependency Groups

| Group | Consumer / install command | What it includes |
|-------|----------------------------|------------------|
| Core | `pip install -e .` | CLI and service runtime deps (boto3, click, requests, httpx2, the OpenTelemetry roots, etc.) |
| CDK | `pip install -e ".[cdk]"` | AWS CDK, cdk-nag, constructs (for stack synthesis) |
| Dev | `pip install -e ".[dev]"` | Everything: CDK + dashboard + diagrams + lint + typecheck + test + security + docs |
| Dashboard | `pip install -e ".[dashboard]"` | Streamlit, Altair, pydeck and pandas for the local web dashboard (`gco dashboard serve`; `gco dashboard start` installs them in its own image, `Dockerfile.dashboard`) |
| MCP | `pip install -e ".[mcp]"` | FastMCP server |
| Image: health monitor | Docker reads `[image-health-monitor]` | Direct runtime roots for `gco.services.health_api` and its TLS sidecar, including uvloop + httptools for uvicorn, httpx2, and the OpenTelemetry tracing roots |
| Image: manifest processor | Docker reads `[image-manifest-processor]` | Direct runtime roots for the manifest API, its TLS sidecar, and the Grafana rotator, including uvloop + httptools for uvicorn, httpx2, and the OpenTelemetry tracing roots |
| Image: inference proxy | Docker reads `[image-inference-proxy]` | Direct runtime roots for `gco.services.inference_api` and its TLS sidecar, including uvloop + httptools for uvicorn, httpx2, and the OpenTelemetry tracing roots |
| Image: inference monitor | Docker reads `[image-inference-monitor]` | Direct runtime roots for the inference reconciler |
| Image: queue processor | Docker reads `[image-queue-processor]` | Direct runtime roots for the SQS worker |
| Image: cost monitor | Docker reads `[image-cost-monitor]` | Direct runtime roots for the cost API, report pipeline, and TLS sidecar, including uvloop + httptools for uvicorn, httpx2, and the OpenTelemetry tracing roots |

HTTP clients use [`httpx2`](https://pypi.org/project/httpx2/), the maintained successor fork of `httpx` with the same API (Starlette 1.6's `TestClient` prefers it).
GCO does not depend on `httpx`: the Mooncake PD proxy, which runs on the endpoint's vLLM image, uses the `httpx2` that vLLM's images include from v0.30.0 on, and stops at start on an image without it.
The four traced images carry the OpenTelemetry API and SDK, the OTLP protobuf encoder, the FastAPI and httpx instrumentations, and `protobuf`; the inference-monitor and queue-processor images do not trace and ship none of it.
No Brotli package is installed, because no GCO client has to decode Brotli: the services GCO calls do not compress their responses with it, and the two relaying proxies (inference proxy, PD proxy) pass bytes through untouched and forward only the caller's `Accept-Encoding`.
Every other client keeps httpx2's default `Accept-Encoding` (`gzip, deflate, zstd`); zstd decoding needs no extra package on Python 3.14, whose standard library ships `compression.zstd`.

CDK dependencies are in a separate `[cdk]` extras group so operators who only use the CLI don't need to install the full CDK toolchain.
The six `image-*` groups are build metadata and the single source of each production service image's direct dependencies: each Dockerfile extracts only its own group with `tomllib`, constrains it with `requirements-lock.txt`, and deletes the generated requirements file in the same layer.
The lock fixes the version of every package an image installs, so the groups name their packages without versions (see [One pin per package](#one-pin-per-package)).
Do not add per-image requirements files or install `.[image-*]` inside production images, because either approach introduces extra dependencies or another synchronization surface.

The four Lambda builds that install packages (the `kubectl-applier-simple` and
`capacity-supportability` packages and the `helm-installer` and
`tls-certificate-manager` images) keep their direct pins in their own
`requirements.txt` and install it constrained by `requirements-lock.txt` in the
same way, so the lock also fixes every indirect dependency they deploy.
A lock change rebuilds all four; see [lambda/README.md](lambda/README.md#build).
The versions in every `lambda/*/requirements.txt` are copies of the lock's: after regenerating the lock, run `python scripts/sync_lambda_requirements.py --write`, which rewrites only the version on each line.
`tests/test_dependency_pin_consistency.py` fails while any pin differs from the lock, and the script refuses a line that is not one exact `name==version` pin or names a package the lock does not list.

#### One pin per package

`pyproject.toml` writes each version once for each way the project is installed. `tests/test_dependency_pin_consistency.py` enforces three rules:

- A base dependency is pinned in `[project] dependencies`. A group that also lists it names it without a version, because installing any extra installs the base dependencies too.
- Any other group that pip installs (`pip install -e ".[<group>]"`) pins each package it adds, because it can be installed on its own.
  When two such groups add the same package, both pin it to the same version: `pandas` in `dashboard` and `metrics-parquet`, `pyarrow` in `metrics-parquet` and `test`, `pillow` in `test` and `security`, and `ruff` in `diagrams` and `lint`.
- The `image-*` groups name their packages without versions.
  Their Dockerfiles always install them with `requirements-lock.txt` as the constraints file, so the lock fixes the versions.
  A package that no other group lists keeps one pin, in the first image group that names it, so regenerating the lock cannot move it: `image-health-monitor` pins `botocore`, `httptools` and `starlette`.

To bump a package, change its pin, then regenerate the lock as described below.
A bare name never needs editing.
The lock compiled from the file is the same as it would be with every group repeating the pins, because `pip-compile --all-extras` intersects all the requirements on a package.

#### Node.js Dependency Graphs

| Graph | Purpose | Install command |
|-------|---------|-----------------|
| Repository root | Locked AWS CDK CLI, cdk-dia, and markdownlint tooling | `npm ci --ignore-scripts --no-audit --no-fund` |
| `lambda/inference-streaming-proxy/` | Deployable AWS SDK clients; its package script runs the native tests in `tests/inference-streaming-proxy/` | `npm ci --prefix lambda/inference-streaming-proxy --ignore-scripts --no-audit --no-fund` |

Before installing either graph, select Node from `.nvmrc` and install/verify the
exact npm release declared by `packageManager`:

```bash
python3 .github/scripts/use_pinned_npm.py package.json
```

Keep these graphs separate: root development tools must never enter the deployable Lambda bundle.
Direct versions must be exact, lockfiles must be committed, and every new repository-owned `package.json` must add a matching npm entry in `.github/dependabot.yml`.
CI's `check_npm_package_management` guard fails on an unlocked, ranged, unpinned, or unmanaged graph.
Node 26 and npm 12.2.3 must also agree with `.nvmrc`, `Dockerfile.cli`, `gco/stacks/constants.py`, and both manifests; see [Pins With More Than One Copy](#pins-with-more-than-one-copy).

An npm `overrides` entry is the one sanctioned way to lift a transitive package to an advisory's fixed release when the direct dependency pins the vulnerable version exactly and no release of that dependency has caught up (bundled copies are out of its reach and get an `.npm-audit-ignore` entry instead).
Overrides must be exact versions and must go when the direct dependency catches up; `tests/test_supply_chain_integrity.py` fails the moment the lockfile shows the dependency requesting the fixed line itself.

#### Pins With More Than One Copy

Some versions are written in more than one file, because more than one tool reads them: ruff (`pyproject.toml`, the pre-commit hook and `lint.yml`), the other pre-commit hooks (their `rev:` and the package pin CI installs),
the Node.js major (`.nvmrc`, `LAMBDA_NODEJS_RUNTIME`, `Dockerfile.cli` and both `package.json` files), npm (`packageManager` and `Dockerfile.cli`), kubectl (`Dockerfile.cli` and `lambda/helm-installer/Dockerfile`), and boto3 and other packages (`pyproject.toml` and each Lambda's `requirements.txt`).
Bump every copy in the same change.
`lint:pins:consistency` fails a pull request whose copies disagree, and its message names each file and the value it holds.
Run the same check from the repository root:

```bash
python3 .github/scripts/check_version_pins.py
```

It reads files only and needs PyYAML, which the project already depends on.
The script's docstring lists every copy it compares, and [`.github/CI.md`](.github/CI.md#single-source-pins) lists the pins that have one source.

#### Regenerating the Lockfile

After updating any dependency version in `pyproject.toml`, regenerate the
lockfile using `Dockerfile.cli`. This is the only supported workflow — it
produces a deterministic, Linux-targeted lockfile that matches CI, avoids
host-specific path leakage, and doesn't require `pip-tools` on your machine.

```bash
# Build the CLI image once (cached between runs, ~2 minutes the first time)
docker build -f Dockerfile.cli -t gco-dev .

# Regenerate the lockfile and strip the project self-reference
docker run --rm -v "$(pwd):/workspace" -w /workspace gco-dev bash -c '
  pip install --quiet "pip==26.3" &&
  pip-compile --no-emit-index-url --strip-extras --all-extras \
    -o requirements-lock.txt pyproject.toml &&
  sed -i "/^gco-cli @ file:/,+1d" requirements-lock.txt &&
  chmod 644 requirements-lock.txt
'
```

The `pip install "pip==26.3"` step keeps the resolver on the exact pip that CI's `unit:lockfile:freshness` job uses.
The pinned `pip-tools==7.7.0` is tested against pip 26.3 and refuses any pip before 26.2.2.
The step began as a workaround for `pip-tools==7.6.1` importing pip internals (`pip._internal.utils.compat.stdlib_pkgs`) that newer pip had removed, when it pinned 25.0.1.
The resolver version stays part of the reproducibility contract, so change it in the workflow and here together, and review it with every pip-tools bump.
The pin lives only inside the throwaway container.

The `sed` step removes the `gco-cli @ file:///workspace` self-reference that
`pip-compile` always emits (two lines — the `file://` URI and its `# via`
continuation). CI installs the project separately with `pip install --no-deps`,
and the staleness check strips `^gco-cli @ file` anyway, but we keep it out of
the committed file for readability.

The `chmod` puts the file's mode back. On a bind mount from a macOS host (seen
with Podman), `sed -i` leaves its replacement file owner-only (`0600`), and
`gco stacks deploy` refuses owner-only deployable sources, which include
`requirements-lock.txt`.

Running on Linux directly (native or WSL) matches the container's environment
— macOS-only resolutions will produce a different lockfile that CI rejects,
which is why the Docker path is the only supported workflow.

Then copy the new versions into the Lambda `requirements.txt` files (any
Python 3.14, no container needed):

```bash
python scripts/sync_lambda_requirements.py --write
```

Commit the updated `requirements-lock.txt` and Lambda `requirements.txt`
files alongside your `pyproject.toml` changes. The lockfile pins all
transitive dependencies to ensure reproducible builds across environments.

#### Installing from the Lockfile

For reproducible installs (CI, production containers):

```bash
pip install -r requirements-lock.txt
pip install -e . --no-deps
```

#### Shared Lambda Sources

Each Lambda is packaged from its own directory, so a module that several
Lambdas import is checked in once for each of them. One file is canonical,
and the others are byte-identical copies with the same name.
`LAMBDA_SHARED_SOURCE_TARGETS` in
[`gco/lambda_shared_sources.py`](gco/lambda_shared_sources.py) maps each
canonical file to its copies:

| Canonical file | Copied into |
|----------------|-------------|
| `gco/eks_bearer_token.py` | `lambda/ga-registration/`, `lambda/helm-installer/`, `lambda/kubectl-applier-simple/` |
| `lambda/proxy-shared/proxy_utils.py` | `lambda/api-gateway-proxy/`, `lambda/regional-api-proxy/` |
| `lambda/tls-shared/backend_tls.py` | `lambda/proxy-shared/`, `lambda/api-gateway-proxy/`, `lambda/regional-api-proxy/` |
| `lambda/tls-shared/openssl.cnf` | `lambda/api-gateway-proxy/`, `lambda/cross-region-aggregator/`, `lambda/regional-api-proxy/` |

`openssl.cnf` is not a module: those three functions read it at start-up
through `OPENSSL_CONF` ([lambda/tls-shared/README.md](lambda/tls-shared/README.md#key-exchange)).

Edit only the canonical file. Then refresh the copies and commit them with it:

```bash
python -m gco.lambda_shared_sources --write   # copy each canonical file over its copies
python -m gco.lambda_shared_sources --check   # list copies out of step; exit 1 if any
```

`tests/test_lambda_shared_sources.py` fails while any copy differs from its
canonical file. `gco stacks deploy` also copies every canonical file over its
copies before it packages the Lambdas (`StackManager._sync_lambda_sources` in
`cli/stacks/asset_builds.py`), so a deploy always ships the canonical code.

To share a new module:

1. Put the canonical file in `gco/` if code outside `lambda/` imports it too,
   and otherwise in a `lambda/*-shared/` directory. It can import only what
   every Lambda that carries a copy can import (see
   [lambda/README.md](lambda/README.md#build)).
2. Add it and its copies to `LAMBDA_SHARED_SOURCE_TARGETS`, then run
   `python -m gco.lambda_shared_sources --write` to create the copies.
3. List each copy in `[tool.coverage.run] omit` in `pyproject.toml`, so
   coverage measures only the canonical file
   (`tests/test_coverage_omit_policy.py` requires this).
4. Ship the copy in each Lambda's package:
   - A directory zipped by `lambda_source_code` carries it as it is.
   - An image Lambda needs the file in its Docker build context and a `COPY`
     line in its Dockerfile, like the one for `eks_bearer_token.py` in
     `lambda/helm-installer/Dockerfile`.
   - For `kubectl-applier-simple`, add the file name to
     `_KUBECTL_PACKAGE_COPIES` in `cli/stacks/assets.py`
     (`_CdkAssetSpec.copied_files`). Do not add it to
     `_KUBECTL_PACKAGE_INPUTS`; the `kubectl-applier-simple` item in
     [lambda/README.md](lambda/README.md#build) says why. Add it to the
     manual build commands in `lambda/README.md` and `docs/CUSTOMIZATION.md`
     too.

### Type Checking

mypy runs with the strict options in `pyproject.toml`, over every authored
Python file — application packages, repo tooling and Lambda handlers alike. CI
separates three dependency and module-resolution boundaries:

1. **`lint:mypy:strict`** — checks `gco/`, `cli/`, `gco_mcp/`, `scripts/`, `.github/scripts/`, `service_images/`, `docs/client-examples/`, and `demo/`, excluding `gco/stacks/` so the fast job does not need CDK.
2. **`lint:mypy:stacks`** — checks `gco/stacks/`, `app.py`, and `diagrams/` with the CDK dependencies installed (`diagrams/infra_diagrams/` imports `aws_cdk`).
   It also runs `.github/oidc_provider/` as a second invocation, because that tree and the repository root both contain a module named `app` and mypy rejects two source files resolving to one module name.
3. **`lint:mypy:lambda`** — checks every authored Python package under `lambda/` one directory at a time.
   Lambda packages reuse names such as `handler.py`, so combining them in one invocation would create false duplicate-module errors.
   A CI contract discovers Python Lambda directories and requires the workflow inventory to remain complete.

To run the same scopes locally:

```bash
# Strict non-stack packages and repo tooling (fast, no CDK needed)
mypy gco/ cli/ gco_mcp/ scripts/ .github/scripts/ service_images/ docs/client-examples/ demo/ --exclude 'gco/stacks/'

# Stacks and app entry point (requires: pip install -e ".[cdk,typecheck]")
mypy gco/stacks/ app.py diagrams/
mypy .github/oidc_provider/  # separate run: two modules named "app"

# A changed Lambda package; run each package separately
mypy lambda/<package-name>
```

### Complexity Limit

Ruff's C901 rule fails any function whose McCabe complexity is above 25
(`[tool.ruff.lint.mccabe] max-complexity` in `pyproject.toml`). The number
counts the independent paths through a function: each `if` or `elif`, loop,
`except` handler and `match` case adds one. A function over the limit has more
paths than anyone can test or read in one sitting. `ruff check .` reports it,
both locally and in `lint:ruff:python`.

When a function you are changing goes over the limit, split it: pull a branch
or a loop body out into a helper with a name that says what it decides. Do not
add a `# noqa: C901`. The functions that were over the limit when the rule
arrived are grandfathered, and the list only shrinks:

- Most carry `# noqa: C901 - predates the complexity limit` on their `def`
  line. When a refactor brings one under the limit, ruff's RUF100 reports the
  comment as unused; delete it.
- The ones in a deployed artifact (the two Lambda handlers, where a comment
  would change the shipped bundle or image) are exempted per file in
  `[tool.ruff.lint.per-file-ignores]`.

`tests/test_complexity_ratchet.py` runs ruff with every suppression disabled
and requires the over-limit functions to be exactly that list. A new function
over the limit fails it, even in an exempted file or behind a fresh noqa, and a
grandfathered function that drops under the limit fails it until you remove
the function from the test's `GRANDFATHERED` set. The limit can come down; the
test refuses a value above 25.

### CLI Errors

A command that cannot do what it was asked, for a reason the user can act on, raises `GCOError` from `cli/errors.py` with the message for the user:

```python
from ..errors import GCOError

if not endpoint:
    raise GCOError(f"Endpoint '{endpoint_name}' not found")
```

Click catches it at the top of the call stack, prints `✗ <message>` to stderr (the line `OutputFormatter.print_error` prints) and exits with status 1, in table, JSON and YAML output alike.
Raise it from the command or from any helper the command calls, and inside an `except` block chain it with `raise GCOError(...) from exc`.
Keep `GCOError` for expected failures: an unexpected exception should still end in a traceback.

A failure that exits with another status raises a subclass named for the reason.
It prints the same line and exits with the subclass's `exit_code`:

- `GCOUsageError`, also in `cli/errors.py`, exits 2 when the command cannot run as it was invoked: options that conflict, an environment setting the command cannot use, a command group whose feature flag is off.
  Click's own usage errors exit 2 as well, but print the usage line and a `--help` hint; `GCOUsageError` prints the message alone.
- A status that one command documents gets its own subclass, defined beside the command.
  `gco jobs submit --wait` exits 3 for a failed job and 4 for a timeout by raising `JobFailedError` and `JobWaitTimeoutError` from `cli/commands/jobs_cmd.py`, and `gco analytics studio login` exits 2 for a failed `/studio/login` call by raising `StudioLoginError`:

```python
class JobFailedError(GCOError):
    """``--wait``: the job ran and finished with status ``failed``; exits ``EXIT_JOB_FAILED``."""

    exit_code = EXIT_JOB_FAILED
```

A `GCOError` is an `Exception`, so an `except Exception` between the `raise` and Click catches it and prints its own message instead.
Let it through first:

```python
try:
    ...
except GCOError:
    raise
except Exception as exc:
    raise GCOError(f"Failed to list endpoints: {exc}") from exc
```

Do not print the error and call `sys.exit()` yourself.
`tests/test_print_then_exit_ratchet.py` fails on any block in `cli/` that prints an error line (`print_error`, `print_warning`, `click.echo(..., err=True)` or `print(..., file=sys.stderr)`) with a failing exit as its next statement.
A failure reported on more than one line prints the first lines with `print_error` and raises the last.
A test that mocks the command's `OutputFormatter` reads the errors with `tests._cli_results.error_messages`, which also returns a raised `GCOError`.

### Code the Previous Release Loads During an Upgrade

`gco upgrade` runs in the previous release's `gco` process.
That process checks the new release out into its own tree and keeps running: the modules it has already imported stay in memory at the previous release, and a module it imports later, from inside a function, is read from the new files.
The stack manager loads the image mirror that way (`from . import _image_mirror` inside a method), so the image mirror's own imports run against the previous release's `cli.config`.

The rule: a module the previous release's CLI may load during `gco upgrade` can only import names the previous release's modules already have, and the calls between the two sides must still bind.
In practice:

- Keep each name, module and function signature that the previous release's code imports or calls from inside a function.
  Add a new one beside it instead of renaming it, and remove the old one once the newest release no longer imports or calls it.
- In a module the upgrade loads, import names that the previous release's modules define too, as `cli/_image_mirror.py` imports `_project_dir` rather than the newer `project_cdk_json`.
- When such a module calls a function the previous release keeps in memory, pass only arguments that release's signature accepts.

`python -m scripts.upgrade_validation.compat` enforces the rule.
The `unit:cli:upgrade-compat` job runs it against the newest release tag on every push and every pull request, and the upgrade validation harness runs it before it deploys anything.
To run it locally:

```bash
git worktree add --detach ../previous-release "$(git describe --tags --abbrev=0 --match 'v*')"
python -m scripts.upgrade_validation.compat --old-tree ../previous-release --new-tree .
```

Each problem names a file and line.
A line marked `(previous release)` is in the previous release's code and shows what this commit has to keep.
What the check cannot see is listed in [the upgrade validation developer guide](scripts/upgrade_validation/README.md#the-upgrade-compatibility-check).

### Authentication

The in-cluster services validate short-lived HMAC request envelopes produced by
the IAM-protected API Gateway proxies. The middleware
(`gco/services/auth_middleware.py`) binds each signature to its timestamp, nonce,
HTTP method, exact path/query, and body digest, accepts current and pending
Secrets Manager keys during rotation, and rejects stale or replayed envelopes.
The reusable signing key is never sent to the cluster as a request header.

**Important:** The middleware is fail-closed by default.
If `AUTH_SECRET_ARN` is not set and `GCO_DEV_MODE` is not enabled, all authenticated requests return 503.
To run services locally without Secrets Manager:

```bash
export GCO_DEV_MODE=true
```

This is intentional — a missing `AUTH_SECRET_ARN` in production should fail loudly rather than silently allowing unauthenticated access.

### Tenet-Driven Decisions

Read [TENETS.md](TENETS.md) before making a change that affects architecture,
security, accelerator support, destructive operations, regional behavior,
recovery, or long-term maintenance. The tenets are prioritized: when two
principles genuinely conflict, the earlier one wins. Reviews should name the
relevant tenet and the evidence supporting the choice rather than treating the
document as a generic checklist.

Record an [Architecture Decision Record](docs/adr/README.md) when a decision is
expensive to reverse, changes a trust boundary, resolves a real tenet conflict,
or creates a durable exception. A bounded exception should identify its owner,
scope, compensating controls, and revisit trigger.

### 1. Create a Feature Branch

```bash
git checkout -b feature/your-feature-name
```

### 2. Make Changes

Follow these guidelines:

- **Code Style**: Follow PEP 8 for Python, use type hints
- **Documentation**: Update docs for any user-facing changes
- **Tests**: Add tests for new functionality
- **Commits**: Use clear, descriptive commit messages

### 3. Test Locally

Run the [Pre-Pull-Request Verification](#pre-pull-request-verification) sequence (Ruff, mypy, the accelerator validator, pytest at the coverage floor) and `cdk synth` if you touched the stacks.
Every test in `tests/` is offline and mocked; nothing needs a deployed environment.
When a change alters deployed behaviour, [Live Release Validation](#live-release-validation-applicability) is the separate, authorized, local process for exercising it against a real account — a personal `gco stacks deploy-all` is not a substitute for either.

### 4. Submit Changes

```bash
# Commit changes
git add .
git commit -m "feat: add new feature"

# Push to remote
git push origin feature/your-feature-name

# Open a pull request against main; the template asks for the type of
# change and the verification you ran (see Pre-Pull-Request Verification)
```

## Code Organization

### Directory Structure

```text
gco/
├── stacks/                  # CDK stack definitions
├── services/                # Kubernetes services (Python/FastAPI)
├── models/                  # Data models
└── config/                  # Configuration management

cli/                         # CLI commands and utilities
  ├── commands/              # Per-group command modules (jobs, capacity, stacks, …)
  ├── main.py                # Root CLI group and entry point
  ├── kubectl_helpers.py     # Shared kubeconfig utilities

lambda/
├── kubectl-applier-simple/  # Lambda for kubectl operations
├── helm-installer/          # Lambda for Helm chart installation
├── api-gateway-proxy/       # Global API Gateway proxy and HMAC signer
├── regional-api-proxy/      # Region-pinned API Gateway proxy and HMAC signer
├── ga-registration/         # Global Accelerator registration
└── secret-rotation/         # Backend HMAC signing-key rotation Lambda

service_images/      # Dockerfiles for K8s services
docs/                # Documentation
examples/            # Example job manifests
tests/               # Test suites
scripts/             # Utility scripts
```

### Adding New Features

#### New CDK Stack

1. Create file in `gco/stacks/`
2. Import in `app.py`
3. Add to deployment workflow
4. Document in `docs/ARCHITECTURE.md`

#### New Kubernetes Service

1. Create service code in `gco/services/`
2. Add its stage to `service_images/Dockerfile.service` (see `service_images/README.md`)
3. Add manifest to `lambda/kubectl-applier-simple/manifests/`
4. Build its image in `gco/stacks/regional/images.py` and add its image replacement in `gco/stacks/regional/manifests.py`
5. Document in README

#### New Region Support

1. Update `cdk.json` context
2. Test deployment
3. Update documentation
4. Verify Global Accelerator integration

#### New AWS Client

The timeouts, retries and other botocore settings of GCO's AWS clients live in
`gco/aws_client_config.py`, one function per kind of call, such as
`in_cluster_lookup_config()` for a lookup an in-cluster service makes before it
can answer. Each function returns a new `botocore.config.Config`, and its
docstring says where it is used and why it has its values. Pass the result as
`config=` where you create the client:

```python
boto3.client("pcs", region_name=region, config=in_cluster_lookup_config())
```

Use the function whose docstring fits the new call, or add one beside the others
instead of building a `Config` in place: `tests/test_aws_client_config.py` fails
on a `Config(...)` built anywhere else in `cli/`, `gco/`, `gco_mcp/` or
`scripts/`. A new function also needs a row in that test's `NAMED_SETTINGS`
table, which pins its exact options, and in its `CALL_SITES` table, which checks
that a call site hands it to its client. A script that cannot import `gco`
keeps its own `Config`, listed with the reason in the test's
`ALLOWED_INLINE_CONFIGS`. The Lambda functions under `lambda/` are packaged on
their own and keep their settings in their handlers.

#### New CLI Command or Option

The usage lines, options tables and command lists in [docs/CLI.md](docs/CLI.md)
are generated from the Click definitions in `cli/`, so `gco ... --help` and the
reference say the same thing.

1. Give every option a `help=` text and every command a docstring whose first
   sentence says what it does. `tests/test_generate_cli_reference.py` fails
   when a visible option has no help text, or when help text that states a
   default disagrees with the option's real default.
2. In a docstring, put `\b` alone on a line, at the docstring's left margin, right before each block whose line breaks matter: examples, lists, tables.
   Click rewraps every other paragraph into running text, and a block split by blank lines needs a `\b` before each part.
   `tests/test_cli_help_layout.py` fails when `--help` would run a block's lines together.
3. For a new command, add a heading where it belongs in `docs/CLI.md`, a
   hand-written description, and an empty pair of markers under it:

   ```markdown
   <!-- BEGIN CLI REFERENCE: gco group new-command -->
   <!-- END CLI REFERENCE: gco group new-command -->
   ```

   A new top-level group also needs its own `### ... Commands` section and a
   table-of-contents entry (see
   [cli/commands/README.md](cli/commands/README.md#adding-a-new-command)).
4. Run `python scripts/generate_cli_reference.py --write` to fill the blocks.
   Keep notes and examples outside the markers; the next run overwrites
   anything inside them.
5. `python scripts/generate_cli_reference.py --check` exits 1 with a short
   diff while `docs/CLI.md` is stale. The test suite runs it, so a changed
   option fails CI until the reference is regenerated.

## Testing

### Running Tests Locally

```bash
# Run all tests
pytest tests/

# Run specific test file
pytest tests/test_integration.py

# Run with coverage
pytest --cov tests/

# Run with verbose output
pytest tests/ -v

# Run the tests of one area, selected by name (the suite has no unit/integration split)
pytest tests/ -k inference

# Run only the MCP protocol end-to-end tests (the one module marked integration)
pytest tests/ -m integration
```

### Documenting New Tests

[`tests/README.md`](tests/README.md) indexes every test module, but nobody
writes its rows: `scripts/generate_doc_indexes.py` renders them. For a new
`tests/test_*.py` module (or a shared `tests/_*.py` helper):

1. Give it a module docstring whose first paragraph says what it tests. That
   paragraph is the module's row in the index.
2. Add its name to a category in [`tests/categories.toml`](tests/categories.toml),
   unless a pattern there already matches it.
3. Run `python scripts/generate_doc_indexes.py --write` and commit the result.

A new BATS suite needs a hand-written row in
[`tests/BATS/README.md`](tests/BATS/README.md), and it must run its script in
place so kcov credits the script's lines (see
[Coverage](tests/BATS/README.md#coverage)); the same command fills in its
`@test` count and the total. It also rewrites the MCP tool counts the READMEs
and the quick start quote, so adding a tool needs no hand-edited number, and
the file tables of the package READMEs (see [Directory READMEs](#directory-readmes)).
`--check` writes nothing and exits 1 with a diff when anything is stale;
`tests/test_docs_coverage.py` and `tests/test_mcp_tool_count_docs.py` run it in
CI. See [Documenting a New Test Module](tests/README.md#documenting-a-new-test-module).

### Pre-Pull-Request Verification

Before you open a pull request, run the core test, lint/format, type-check and
version-pin commands plus the deterministic accelerator maintenance guard. These
are the same surfaces invoked by `unit:pytest:core`, `lint:ruff:python`,
`lint:mypy:strict`, `lint:pins:consistency`, and the explicit accelerator
validation steps described under [CI/CD Pipeline](#cicd-pipeline).

Run them from your CLI container shell (the recommended path — see
[Using the CLI Container (Recommended)](#using-the-cli-container-recommended)):

```bash
ruff format --check .   # CI lints the whole checkout, not a directory list
ruff check .
mypy gco/ cli/ gco_mcp/ scripts/ .github/scripts/ service_images/ docs/client-examples/ demo/ --exclude 'gco/stacks/'
python3 .github/scripts/check_version_pins.py
python scripts/accelerator_catalog.py validate
pytest tests/test_accelerator_catalog.py -q
pytest tests/ --cov --cov-fail-under=100
```

**Success indicator:** all seven commands complete with no reported failures —
Ruff reports no formatting diffs or lint findings, mypy reports no type errors,
the version-pin check reports that every copy agrees,
the accelerator validator and focused tests report a current internally
consistent catalog, and the aggregate pytest run passes at or above the coverage
threshold. Fix any failure and re-run the full sequence before submitting.

The pre-commit hooks in `.pre-commit-config.yaml` (install them once with `pre-commit install`) run Ruff, mypy, yamllint and markdownlint on each commit; CI runs the tools directly and does not depend on them.
The linter hook's id is `ruff-check`, ruff-pre-commit's current id, since v9.0.0, so `SKIP=ruff` no longer skips the linter: skip it for one commit with `SKIP=ruff-check git commit ...`, and run it alone with `pre-commit run ruff-check`.

For what to update alongside code changes, see the [Testing](#testing) and
[Documentation](#documentation) guidance below and the
[Contributing section of the README](README.md#contributing).

### Live Release Validation Applicability

Live release validation is a separate, explicitly authorized local operator process for behavior that mocked/offline CI cannot prove. Use the highest-risk row that applies to the pull request.

| Decision | Typical changes |
|---|---|
| **Required** | CDK or CloudFormation topology and lifecycle changes; deploy/destroy or retained-resource cleanup changes; IAM, networking, regional routing, EKS/Kubernetes runtime wiring; and deployed service or Lambda behavior that depends on real AWS integration |
| **Usually not required** | Isolated CLI changes that fast mocked/offline tests completely validate; CI/workflow/test-tooling-only changes; routine dependency bumps with no deployed runtime or infrastructure effect; docs-only or test-only changes; and behavior-preserving refactors |

These are risk categories, not blanket path exemptions.
A CLI command that mutates live AWS resources still requires validation, while a dependency bump may require it if it changes a deployed image, AWS SDK behavior, CDK output, or runtime integration.
Explain the decision in the pull request; maintainers may require validation when impact is uncertain.

When required, obtain explicit account and KMS-deletion authorization, run `python -m scripts.live_release_validation --actions all` only on a developer's local machine, and post a sanitized summary comment (run ID, exact SHA, overall status, per-action statuses) on the pull request.
The full reports enumerate the validation account's ID, ARNs, and endpoint URLs: keep them local alongside `checkpoint.json`, and share a full report only through a private maintainer channel.
Never invoke the harness from GitHub Actions.
See the [Live Release Validation runbook](docs/LIVE_RELEASE_VALIDATION.md) for the safety gates and complete command.

A change that can affect upgrading a running deployment from the previous release (stack names or what they retain, how the control plane stores its state, the teardown and deploy orchestration, the upgrade engine) also needs `gco release validate-upgrade`, under the same authorization and reporting rules.
It deploys the previous release with that release's own `gco` and runs its `gco upgrade` to the change.
See the [Upgrade Validation runbook](docs/UPGRADE_VALIDATION.md).

### Example Manifest Validation

Changes under `examples/` carry their own validation bar, enforced by the same risk framing:

- **Any change** (including comment/doc edits): `gco examples validate --static-only` must pass.
  CI runs the identical checks (`tests/test_example_job_validation.py`), covering YAML validity, transport-gate acceptance for the documented submission path, workload namespaces, and three-way symmetry between `examples/`, the spec registry (`scripts/example_job_validation/specs.py`), and the `gco_mcp` example catalog.
- **Behavior changes** (image, command, resources, scheduler, target namespace, new or removed example): additionally run a live validation scoped to the affected examples — `gco examples validate --examples <name>` with the same account/consent/KMS flags as live release validation — and post a sanitized per-example summary on the pull request.
  The same report-privacy rules apply.

See the [Example Job Validation guide](docs/EXAMPLE_VALIDATION.md) for the full pipeline, per-example criteria, and scoping flags.

### CDK Logical IDs

CloudFormation identifies each resource of a stack by its logical ID, and CDK derives that ID from the construct's path: the ids of the construct and of every construct above it in the stack.
A refactor that moves a construct (under a new parent construct, into another stack, or to a new id) therefore gives its resource a new logical ID even when nothing else about it changed.
On the next deploy CloudFormation creates a resource under the new ID and deletes the one under the old ID, and for a bucket, table, key, file system, database, cache, queue, log group, secret, user pool or cluster the data goes with it.
This applies to every stack: `gco upgrade` updates the control-plane stacks in place (global, API Gateway, monitoring, analytics, and each Region's persistent bucket), and `gco stacks deploy-all` updates the regional stacks in place too.
`gco upgrade --in-place` updates every stack in place and stops at a change set that would delete or replace a stateful resource ([UPGRADING.md](docs/UPGRADING.md#in-place-without-a-teardown)), so a release that moves one also keeps its operators on the teardown upgrade.

[`tests/snapshots/cdk_logical_ids.json`](tests/snapshots/README.md) records every stack's logical IDs and resource types for the shipped `cdk.json` and for the optional configurations that `SNAPSHOT_CONFIGS` in `tests/_cdk_logical_ids.py` names.
`tests/test_cdk_logical_ids.py` compares the shipped configuration in `unit:pytest:core`, and `tests/test_cdk_synthesis_matrix.py` compares the others in `unit:cdk:config-matrix` as part of the synthesis it already runs.
A failure lists first the stateful resources whose logical ID disappeared or whose type changed, each with the added resources of the same type it may have become, then every other difference.

When the comparison fails:

- **The change should not touch deployed resources** (a refactor): keep the old logical IDs.
  Create the construct in its old scope under its old id; a helper function can take the scope as a parameter.
  To wrap a resource in a new construct, give the wrapper the resource's old id and the resource the id `Default`, which CDK leaves out of the logical ID.
  As a last resort, pin the old ID on the CloudFormation resource with `override_logical_id`.
- **The change adds, removes or replaces resources on purpose**: regenerate the snapshot and commit it with the change.

  ```bash
  python scripts/update_cdk_logical_id_snapshot.py                # every configuration
  python scripts/update_cdk_logical_id_snapshot.py --config NAME  # one configuration
  python scripts/update_cdk_logical_id_snapshot.py --check        # compare, write nothing
  ```

A stateful resource's logical ID must not change without a migration plan.
The pull request names each stateful resource the change deletes or replaces, says why, and says how a running deployment keeps its data, for example through CloudFormation stack refactoring ([`cdk refactor`](https://docs.aws.amazon.com/cdk/v2/guide/refactor.html), in preview) or by retaining the resource and importing it under its new ID; `docs/UPGRADING.md` then tells operators what to do.
A new logical ID for a stateless resource, such as a role, a function or an alarm, needs only the snapshot update, unless the resource has a fixed physical name (a `role_name`, `function_name`, `parameter_name` and the like): CloudFormation creates the new resource before it deletes the old one, so that deploy fails on the name.
An aws-cdk-lib upgrade or a changed `@aws-cdk/` feature flag in `cdk.json` can change the logical IDs of resources CDK generates itself, and the same rules apply.

A new optional feature whose resources no recorded configuration creates needs a configuration in `tests/_cdk_config_matrix.py` that turns it on; add that configuration's name to `SNAPSHOT_CONFIGS` and record it with `--config NAME`.
The synthesis matrix fails a configuration outside `SNAPSHOT_CONFIGS` that synthesizes a stateful resource none of the recorded configurations has, and names the configuration to add.

### CI/CD Pipeline

The project uses GitHub Actions for automated testing.
Every push and every non-draft pull request runs six primary workflows in parallel.
Eight satellite workflows cover release publication, scheduled scans, Pages, and feature-specific contracts; some satellites also run on push or pull request.

Open a PR as a draft while you iterate and CI stays idle: every job in a PR-triggered workflow skips on drafts, and the full suite fires when you mark the PR ready for review.
See [Draft pull requests](.github/CI.md#draft-pull-requests) for why the gate is per job and what `ready_for_review` guarantees.

A pull request runs only the jobs its change can affect.
A documentation-only change (Markdown outside `lambda/`, pictures under `images/`) skips the image builds, kind clusters, CDK synthesis and emulator suites, while pytest, BATS, the linters and everything else that reads documentation still run; the lockfile and fresh-install jobs run only when `pyproject.toml` or `requirements-lock.txt` changes.
Pushes to `main` run everything.
See [Path filters](.github/CI.md#path-filters) for the categories and how to filter a new job.

#### Primary workflows (run on every push + PR)

| Workflow file | README row | Purpose |
|---------------|------------|---------|
| `.github/workflows/unit-tests.yml` | Unit Tests | Dynamically balanced pytest shards with combined coverage, accelerator policy, BATS, CLI/autopilot smoke, the upgrade compatibility check, CDK synth/config/nag, lockfile freshness, and workload imports |
| `.github/workflows/floci-tests.yml` | Floci Tests | Credential-free wire-level and live-validation harness contracts against the pinned Floci emulator |
| `.github/workflows/integration-tests.yml` | Integration Tests | Container, dev-image, kind, manifest, Lambda, and MCP integration contracts |
| `.github/workflows/security.yml` | Security | Python/npm/container/IaC/secret scans and Python+JavaScript CodeQL |
| `.github/workflows/inference-streaming-proxy.yml` | — (no badge) | Native Node.js 26 streaming-Lambda tests with exact 100% line/function/branch gates |
| `.github/workflows/lint.yml` | Linting | actionlint, hadolint, markdownlint, strict Zensical wiki build, mypy, version-pin consistency, Ruff, ShellCheck, and yamllint |

Each workflow file has a comment header documenting triggers and per-job purpose.
Every job uses `category:tool:test_name` display names (for example, `unit:pytest:core`) and `category-tool-test_name` job IDs.

#### Satellite workflows

| Workflow | Trigger | Purpose |
|----------|---------|---------|
| `.github/workflows/release.yml` | Manual | Stage 1: open the version-bump PR and dispatch its gating workflows |
| `.github/workflows/release-publish.yml` | `main` VERSION push + manual | Stage 2: verify the merged release commit, then create the immutable tag and GitHub Release |
| `.github/workflows/deps-scan.yml` | Monthly + manual | Check pinned versions and live accelerator-catalog drift; maintain one rolling issue |
| `.github/workflows/cve-scan.yml` | Weekly + manual | Re-run Trivy against current CVE databases (source tree and every image); keeps a rolling issue open while it fails |
| `.github/workflows/pages.yml` | Successful Unit Tests run on `main` | Publish the strict Zensical site, the coverage reports, and the badge JSON |
| `.github/workflows/mooncake-image.yml` | `main`, PR, manual | Validate the pinned upstream Mooncake image contract |
| `.github/workflows/pr-type-label.yml` | PR opened/edited/reopened/ready/synchronize | Sync the declared type-of-change checkbox to its release-note label; label PRs that change a deployed path `live-validation-required` |
| `.github/workflows/grafana-dashboards.yml` | `main`, PR, manual | Provision curated dashboards into the real Grafana image resolved from the pinned chart |

#### Published coverage reports and badges

After a successful `Unit Tests` push run on the repository's default branch, `pages.yml` downloads that exact run's `pytest-coverage` and `bash-coverage-report` artifacts, and the `node-inference-streaming-proxy-coverage` artifact from the `Inference Streaming Proxy` run for the same commit.
It publishes the three reports at `/python-coverage/` (coverage.py's `htmlcov/`), `/bash-coverage/` (kcov's report of the shell scripts, which `unit:bats:shell` measures) and `/nodejs-coverage/` (genhtml's rendering of Node's lcov tracefile),
keeps a redirect at the report's old `/coverage/` address, and renders `python-coverage-badge.json`, `bash-coverage-badge.json` and `nodejs-coverage-badge.json` at the site root with `.github/scripts/render_coverage_badges.py`.
The README's three shields.io endpoint badges read those files; test-count and BATS-count endpoint badges are not generated.
Pull requests cannot deploy Pages because the workflow requires a successful same-repository default-branch push.

#### Running the pipeline locally

You can simulate the CI pipeline locally:

```bash
# Install dev dependencies
pip install -e ".[dev]"

# Run linters (matches lint.yml jobs)
ruff format --check .   # CI lints the whole checkout, not a directory list
ruff check .
yamllint -c .github/config/.yamllint.yml --strict .
python3 .github/scripts/check_version_pins.py

# Install locked tooling and the isolated production-Lambda graph.
python3 .github/scripts/use_pinned_npm.py package.json
npm ci --ignore-scripts --no-audit --no-fund
npm run lint:markdown
npm ci --prefix lambda/inference-streaming-proxy --ignore-scripts --no-audit --no-fund
npm --prefix lambda/inference-streaming-proxy test

# Run type checks (everything except stacks — fast, no CDK needed)
mypy gco/ cli/ gco_mcp/ scripts/ .github/scripts/ service_images/ docs/client-examples/ demo/ --exclude 'gco/stacks/'

# Run type checks on stacks (requires CDK)
pip install -e ".[cdk,typecheck]"
mypy gco/stacks/ app.py diagrams/
mypy .github/oidc_provider/  # separate run: two modules named "app"

# Run security scans (every finding fails; annotate a genuine false positive
# with `# nosec Bxxx  # <why>` on the offending line)
bandit -r . -c pyproject.toml --severity-level low

# Run tests with coverage (matches unit:pytest:core)
pytest tests/ --cov --cov-report=html --cov-fail-under=100 \
    --ignore=tests/test_nag_compliance.py

# Run cdk-nag compliance for every configuration, serially (matches unit:cdk:nag-compliance)
pytest tests/test_nag_compliance.py

# Run CDK config matrix serially (matches unit:cdk:config-matrix)
pytest tests/test_cdk_synthesis_matrix.py
# Synthesize the app for each AWS partition (matches unit:cdk:partitions; needs the
# cfn-lint version the job pins: pip install -c requirements-lock.txt cfn-lint==<CFN_LINT_VERSION>)
pytest tests/test_partition_synthesis.py

# Regenerate the lockfile (after dependency changes — use the Docker workflow
# documented in Dependency Management above; pip-compile on the host produces
# a macOS-resolved lockfile that CI rejects)
docker run --rm -v "$(pwd):/workspace" -w /workspace gco-dev bash -c '
  pip install --quiet "pip==26.3" &&
  pip-compile --no-emit-index-url --strip-extras --all-extras \
    -o requirements-lock.txt pyproject.toml &&
  sed -i "/^gco-cli @ file:/,+1d" requirements-lock.txt &&
  chmod 644 requirements-lock.txt
'
```

#### Debugging a failing check

The README badge label tells you the workflow and job. For example, `unit:pytest:core` maps to:

- Workflow file: `.github/workflows/unit-tests.yml`
- Job ID: `unit-pytest-core`
- Actions UI: repo → Actions → "Unit Tests" → latest run → `unit:pytest:core`

Click any badge to land on the workflow page; the Actions UI lists every job.

### Integration Tests

The `Integration Tests` and `Floci Tests` workflows exercise the containers, kind clusters, Lambda imports and the emulated-AWS layer without AWS credentials; the `tests/` suite does not target a deployed environment.
For changes that need a live account, follow [Live Release Validation](#live-release-validation-applicability).

## Documentation

### When to Update Docs

- New features or capabilities
- Changes to deployment process
- New configuration options
- Breaking changes
- Bug fixes that affect users

### Documentation Files

Where a change belongs:

- `README.md`: the front door — what GCO is, how to start, and where everything else lives. Keep it short; deep detail goes in a guide it links to.
- `QUICKSTART.md`: the one install-and-first-job walkthrough. Other files link to it rather than restating install steps.
- `TENETS.md`: the normative north star and prioritized decision guidance; `docs/adr/`: the append-only log of significant architectural decisions.
- `docs/README.md`: the index of every guide under `docs/` (a test keeps it exact); each guide owns its topic — CLI reference, REST API, concepts, customization, troubleshooting, runbooks, the per-feature guides.
- Directory `README.md` files: every directory has one, saying what the directory is for and what it holds (see [Directory READMEs](#directory-readmes)); several inventories are test-pinned to the directory contents, and some file tables are generated.
- `wiki_source/` + `zensical.toml`: the orientation wiki published to GitHub Pages (see [Developing the wiki](#developing-the-wiki)); it summarizes and links, never restates.
- `CONTRIBUTING.md`: this file.

Repository inventories move in pairs and are guarded by tests. When adding or
removing a top-level `docs/*.md` guide, CLI command module, workflow, production
`image-*` dependency group/Dockerfile, or count-bearing MCP document, update its
human index in the same change. The test index, the BATS counts, the MCP tool
counts and the package file tables are generated instead: run
`python scripts/generate_doc_indexes.py --write`
(see [Documenting New Tests](#documenting-new-tests)). Run
`tests/test_documentation_consistency.py`, `tests/test_docs_coverage.py`,
`tests/test_mcp_tool_count_docs.py`, and `tests/test_mcp_gating_consistency.py`
before pushing. Generated diagrams use the canonical aggregate command:

```bash
python diagrams/generate.py
python diagrams/generate.py --check
```

Commit a change to a charted function together with its regenerated charts.
Only the charts whose drawn code changed are re-rendered, and edits elsewhere
in a charted file need no regeneration. When something is stale, `--check`
names it and the command that fixes it.

### Directory READMEs

Every directory has a `README.md`, and every README has a `## Table of Contents` that lists each of its `##` sections.
[`tests/test_directory_readmes.py`](tests/test_directory_readmes.py) fails when either is missing.
When you add a directory:

1. Write its `README.md`: a title, one paragraph that says what the directory holds, a `## Table of Contents`, and a section that describes the files.
2. For a package of Python modules, generate the file table instead of writing it.
   Copy the `BEGIN FILE INDEX` and `END FILE INDEX` marker lines from [`cli/stacks/README.md`](cli/stacks/README.md), add the README to `FILE_INDEX_READMES` in `scripts/generate_doc_indexes.py`, and run `python scripts/generate_doc_indexes.py --write file-index`.
   Each row is the first paragraph of a module's docstring, or of a subdirectory's README, so a new module in that package needs only a docstring and another run.
3. Name every file that is not a Python module in the README's own text.

Two cases differ:

- `.github/` has no `README.md`, because GitHub shows one there in place of the repository's root README. Its README is [`.github/AUTOMATION.md`](.github/AUTOMATION.md), which follows the same rules.
- The flowchart generator writes the READMEs under `diagrams/code_diagrams/`; `python diagrams/generate.py --code-only` refreshes them, and `--check` fails when one is stale.

### Developing the wiki

The [project wiki](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/)
is a small [Zensical](https://zensical.org/) site built from `wiki_source/*.md` and
`zensical.toml`, published to GitHub Pages by `pages.yml` with the two
coverage reports embedded at `/python-coverage/`, `/bash-coverage/` and
`/nodejs-coverage/`.
[`wiki_source/README.md`](wiki_source/README.md) describes every page
and the full build and publish pipeline; this section is the working checklist.
It is an orientation layer: pages **summarize and link** to the authoritative
docs on GitHub — they must not restate reference detail (flags, config keys,
procedures), which would rot. Deep-doc links use full
`https://github.com/.../blob/main/...` URLs (the docs are not part of the
built site), and images are referenced as `assets/images/<name>` —
`scripts/build_wiki.py` stages the tracked `images/` directory (and the
generated API spec sheets) into the source tree Zensical builds, so never
commit image copies.

To preview changes locally with live reload:

```bash
pip install -e ".[docs]"                 # once, in your venv (or use the CLI container)
python scripts/build_wiki.py serve       # stage + strict build + live server on :8000
python scripts/build_wiki.py build       # just the CI-equivalent strict build into site/
```

`serve` first runs `zensical build --clean --strict` on the staged tree — the
exact build the `lint:zensical:strict` PR gate and the Pages deploy run — so a
broken link or a nav entry without a file fails locally before CI sees it, then
re-stages whenever a page, screenshot or spec sheet changes while the server
runs. From the CLI container, forward the port yourself
(`docker run -p 8000:8000 ... python scripts/build_wiki.py serve`); the `gco`
shell function does not forward ports. The locally served coverage-report paths
(`/python-coverage/`, `/bash-coverage/`, `/nodejs-coverage/`) 404 by design —
the reports are merged in at deploy time, not built by Zensical.

Before pushing wiki changes, also run the wiki's guard tests and markdownlint:

```bash
pytest tests/test_wiki.py tests/test_build_wiki.py -q
npm run lint:markdown
```

`tests/test_wiki.py` enforces the structural invariants (every page in the
nav, every repo link and image resolving, no external image hosts, the
configuration pointing at the staged tree) and `tests/test_build_wiki.py` the
staging step itself; keep `zensical.toml` plain TOML so those guards can keep
parsing it.

### Architecture Decision Records

Record architecturally significant decisions — ones that are expensive to reverse,
resolve a real conflict between the prioritized [project tenets](TENETS.md), or
shape the system in ways future contributors must understand — as an
[Architecture Decision Record](docs/adr/README.md). Copy `docs/adr/template.md`
to the next `docs/adr/NNNN-title.md`, fill in the context, decision, and
consequences, then add a row to the ADR index. See
[docs/adr/README.md](docs/adr/README.md) for when to write one and the full
process.

### Documentation Style

- Use clear, concise language
- Include code examples
- Add diagrams where helpful — GCO has four auto-generated
  catalogues you can lean on or extend:
  - `diagrams/reference_diagrams/` — the three reference architecture
    figures the README and the wiki embed (every Region, one Region, the
    security controls on a request), written to `images/`. The regional
    figure reads its NodePools and `gco-system` services from the Kubernetes
    manifests, so after adding one run
    `python diagrams/generate.py --reference-only`; `--check` fails until the
    figure is current. Change a figure in its module there, never in the SVG.
  - `diagrams/infra_diagrams/` — per-stack and full-architecture
    views synthesized from the CDK app via cdk-dia. Run
    `python diagrams/infra_diagrams/generate.py` to refresh.
  - `diagrams/code_diagrams/` — per-function control-flow charts
    (Lambda handlers, CLI entry points) rendered with pyflowchart +
    Playwright. Run `python diagrams/generate.py --code-only` after changing
    a charted function and commit the regenerated charts with the change.
    Each chart is keyed to the code it draws (the function body as
    `ast.unparse` prints it, docstring included), so only the charts you
    changed are re-rendered, and comments, formatting or other functions in
    the file never make a chart stale. `code_diagrams/provenance.json`
    records each chart's digest; see
    [Freshness](diagrams/code_diagrams/README.md#freshness). Add new targets
    by editing `diagrams/code_diagrams/_targets.py`.
  - `diagrams/api_specs/` — one API spec sheet per HTTP surface plus the
    `api-topology.svg` interaction diagram, rendered from the OpenAPI
    documents in `docs/openapi/`. Three generators own those documents:
    `scripts/generate_openapi.py` exports the FastAPI services' own schemas,
    `scripts/generate_api_gateway_openapi.py` synthesizes the two API Gateway
    stacks in-process and reads their routes (needs the CDK toolchain), and
    `scripts/generate_cluster_gateway_openapi.py` composes the in-cluster
    Gateway from `post-helm-gateway.yaml` and the service documents. After a
    route, API Gateway method, HTTPRoute rule or model change run the
    affected generator(s) and then `python diagrams/generate.py --api-only`;
    `--check` fails until everything is current (each generator has its own
    `--check`, run by `tests/test_api_docs_coverage.py`,
    `tests/test_api_gateway_openapi.py` and
    `tests/test_cluster_gateway_openapi.py`). A new API Gateway route also
    needs its prose in the generator's `ROUTE_DOCS`, and a new front-door
    Lambda its `BACKENDS` entry — generation fails closed without them. The
    sheets and diagram are injected into the wiki as `/api/`, and `pages.yml`
    builds a Swagger UI console per document at `/swagger/` from the same
    documents — nothing to hand-write. Every SVG in the repository is also
    held to the content policy in `.github/scripts/validate_svg_assets.py`
    (an explicit path allowlist; drawing primitives, text and same-site links
    only; no script, foreign namespaces or DOCTYPE), because each one is
    published as its own document on the Pages origin. A new SVG, or a
    renderer change that needs a new element or attribute, is a reviewed
    edit to that policy in the same PR.
- Keep it up-to-date with code changes

Write prose one sentence per line.
A diff and a review comment then point at the sentence that changed, not at a whole rewrapped paragraph.
markdownlint's `MD013` rule (configured in [`.github/config/.markdownlint-cli2.yaml`](.github/config/.markdownlint-cli2.yaml), run by `npm run lint:markdown`) caps a line at 400 characters, about 60 words, which fits nearly every sentence.
Break a sentence that runs longer after a clause: a semicolon, a colon, a dash or a comma.
Never break inside an inline code span or a link, indent a list item's continuation lines to the item's text, and start every line of a blockquote with `>`.
Tables, code blocks and headings are exempt, because they cannot be split without changing what they render.
Paragraphs already wrapped at a fixed width can stay as they are.
Text a generator writes, between a pair of BEGIN and END marker comments or in a file whose header says it is generated, is changed in the generator's source and then regenerated.

### Release Notes for Running Deployments

[Release notes for running deployments](docs/UPGRADING.md#release-notes-for-running-deployments) tells operators what a release changes on a deployment updated in place: one `###` group per release, newest first, each holding the `####` notes that release shipped.
A change an operator of a running deployment or an upgrade will see gets a note; one only contributors see belongs in this guide or in the doc that owns its topic.

To add a note, write a `####` heading under `### Unreleased`, the section's first group, and add that group at the top of the section, above the newest release's group, when it is missing.
The note's first line, under its heading, is `Since the release after vX.Y.Z.` with the latest tag (the version in `VERSION`); leave it as it is.
When the release is cut, `scripts/bump_version.py` rewrites that line to `Since v<new version>.` and moves the note into the new release's group, which takes the place of `### Unreleased`.
A note merged while a release pull request is open misses that bump and ships in that release with its line; the next bump finds the release tag after the version the line names, writes that release instead and moves the note into that release's group.
Rebase a pull request that is still open when a release ships, and change its notes' first lines to name the new `VERSION`: a note left naming the older release would be dated to the release it missed.
The bump rewrites only a note's first line, so the phrase in a note's prose stays as written.

A routine component bump gets a row, not a note: each release group can open with one `#### Component updates` table, `| Component | From | To | On the next deploy |`, with a row for each chart, EKS add-on, image or agent whose new version needs nothing from the operator.
Its last column says what the next deploy does (which pods roll) and, in a few words with a link to the upstream release notes, any change that reaches only resources of the operator's own.
Add the row to the table of `### Unreleased`; when the group has none, start one as its first note, `#### Component updates`, with the same first line as any other note.
A component gets a note of its own when the operator must act before or after the deploy, can lose data or cannot roll back, will see downtime, or when a behavior of the deployment they rely on changes: an MLflow database migration, launch flags an image removes, or a changed IAM policy.

`unit:cli:upgrade-compat` holds the notes to the pins a deployment runs: `.github/scripts/check_release_note_pins.py` compares the chart, EKS add-on, image, engine, runtime and model pins of the newest release with this commit's, and fails while one that changed is not named in `### Unreleased`, or on a release's pull request in the group named for `VERSION`.
A changed or added pin is named by its new version, a removed one by its name; [.github/CI.md](.github/CI.md#release-notes-name-every-deployed-pin) lists the pins and the rules.
Its failure names each pin it misses, with the old and new value and the file, followed by a Component updates row for each, whose last cell you complete.
To see them before you push, check out the newest release tag in a worktree (`git worktree add --detach /tmp/release v<version>`) and run `python3 .github/scripts/check_release_note_pins.py --old-tree /tmp/release --suggest`.

Never rename a note's heading once a release has shipped it: other files and published GitHub release notices link the anchor GitHub derives from the heading's text, and the bump's moves keep it.
Link to a note or to a release's group (`docs/UPGRADING.md#v9130`), not to a Component updates table, whose anchor GitHub numbers by its place on the page.
The contents list at the top of the guide is generated from its headings, so never edit it: `python scripts/generate_doc_indexes.py --write upgrade-notes` rewrites it, and `tests/test_docs_coverage.py` fails while it is stale.
`tests/test_upgrade_notes_versioned.py` fails for a note without its first line, outside a group, or in another group than the one its first line names.

On a major release (`X.0.0`) the bump also moves the groups of every earlier major to the top of [docs/UPGRADING_ARCHIVE.md](docs/UPGRADING_ARCHIVE.md), so the guide keeps the current major's notes, and repoints the links between the two guides to the moved headings.
A link from any other file into the archived notes has to name `UPGRADING_ARCHIVE.md` on that release's pull request; `tests/test_markdown_links.py` names each one.

## Code Review Guidelines

### For Authors

- Keep PRs focused and reasonably sized
- Write clear PR descriptions
- Include tests
- Update documentation
- Respond to feedback promptly

### For Reviewers

- Be constructive and respectful
- Focus on code quality and maintainability
- Check the change against the prioritized [project tenets](TENETS.md), starting with the earliest affected tenet
- Check for security issues
- Verify documentation is updated
- Test changes if possible

## Release Process

### Versioning

We use semantic versioning (MAJOR.MINOR.PATCH):

- MAJOR: Breaking changes
- MINOR: New features (backward compatible)
- PATCH: Bug fixes

### CI/CD Token Setup

No long-lived tokens are required for the GitHub Actions pipeline. The release and dependency-scan workflows use the built-in `GITHUB_TOKEN`:

- `release.yml` (stage 1) needs `contents: write` to push the `release/vX.Y.Z` branch, `pull-requests: write` to open the release PR, and `actions: write` to dispatch the PR-gating CI workflows against that branch.
  It also requires the repository Actions setting "Allow GitHub Actions to create and approve pull requests" to be enabled.
- `release-publish.yml` (stage 2) needs `contents: write` to push the release tag and create the GitHub Release. Each workflow declares its permissions at the top of the file.
- `deps-scan.yml` needs `issues: write` to open a dependency-drift issue. Also declared at the top of the file.

If you fork and run your own copy, no PAT setup is needed — the tokens are generated per-run by GitHub.
Do enable the Actions PR-creation setting above, and keep a `v*` tag ruleset blocking update/deletion/force-push (no bypass actors) so released tags stay immutable; tag creation stays open for the publish workflow, whose existing-tag check refuses to re-point a released version.

### Creating a Release

Releases run in two stages so `main` stays fully branch-protected — nothing,
including the release automation, pushes to it directly.

1. Go to the repository on GitHub → Actions → Release.
2. Click "Run workflow" on `main`, pick the bump type (`patch`, `minor`, or
   `major`), and run it.
3. Stage 1 (`release.yml`) bumps the version files on a `release/vX.Y.Z`
   branch, dates the upgrade notes written for the release (in
   `docs/UPGRADING.md`, a note's first line
   `Since the release after v<latest tag>.` becomes `Since vX.Y.Z.`, and the
   note moves into the release's group; a major release also moves the
   earlier majors' groups to `docs/UPGRADING_ARCHIVE.md`), opens
   a pull request titled `Release vX.Y.Z`, and dispatches the PR-gating CI
   workflows against that branch (required checks appear on the PR as those
   runs finish).
4. Review, approve, and **squash-merge** the release PR. Squash keeps the
   merge commit subject `Release vX.Y.Z (#N)`, which stage 2 verifies before
   tagging.
5. Stage 2 (`release-publish.yml`) fires on the merge, creates the annotated
   `vX.Y.Z` tag on the merge commit, and creates the GitHub Release with
   auto-generated notes (categorized per `.github/release.yml`).

If stage 2 fails partway (for example, the tag pushed but the Release wasn't
created), re-run it from Actions → Release Publish → "Run workflow" on
`main`; every step is idempotent and completes only what's missing. A
VERSION change that reaches `main` without a `Release vX.Y.Z` commit subject
is deliberately never tagged: the push run skips it, a dispatch refuses it,
and its changes ship with the next release cut through stage 1.

#### Manual Release (Alternative)

If you need to release without stage 1, open the version-bump PR by hand;
merging it still triggers stage 2:

```bash
# Bump version on a release branch
git checkout -b release/v1.2.3 main
python scripts/bump_version.py patch  # or minor/major

# Commit and open the PR (title must stay "Release v1.2.3")
git add VERSION README.md gco/_version.py cli/__init__.py gco_mcp/README.md docs/ANALYTICS.md docs/UPGRADING.md docs/UPGRADING_ARCHIVE.md
git commit -m "Release v1.2.3"
git push -u origin release/v1.2.3
gh pr create --base main --title "Release v1.2.3" \
  --body "Manual version bump. release-publish.yml tags on merge."

# After approval, squash-merge; release-publish.yml tags the merge commit
# and creates the GitHub Release with generated notes.
```

Direct pushes of release commits to `main` are blocked by branch
protection, and existing `v*` tags cannot be moved or deleted (tag
ruleset with no bypass actors). Publishing through the workflow is the
supported path; its guards are what keep manual mistakes out of the tag
namespace.

Branch protection on `main` requires one `gate:*` status check per
PR-triggered workflow rather than every job by name (see
[Required checks](.github/CI.md#required-checks)). A new or renamed job —
a pytest shard, a trivy image leg, a new kind run — therefore
never needs a ruleset edit: add it to the gate's `needs` list in its
workflow, which `tests/test_workflow_gate_contract.py` enforces. Only a
new PR-triggered *workflow* touches the ruleset: give it a `gate:<file>`
job, add the file to `release.yml`'s dispatch list and the CI.md table,
and add the new `gate:<file>` context to the ruleset in the same review; a
gate that reports on every PR but isn't required is a silent gap in the
merge gate.

After releasing, confirm the auto-generated GitHub Release notes read well (they are categorized by PR label per `.github/release.yml`), then deploy to production environments.
The GitHub Releases page is GCO's changelog — there is no separate `CHANGELOG.md` to maintain.

### Dependency Updates

Dependency drift is tracked through three layers:

1. **Dependabot (two grouped PRs)** — GitHub Actions and the locked root npm tooling graph in one pull request every Monday, and the deployable inference-streaming Lambda graph and every Docker base image in one pull request on the 1st of each month, labeled `live-validation-required`.
   See `.github/dependabot.yml` and [`.github/CI.md`](.github/CI.md#dependabot).
   Python packages are intentionally excluded because `requirements-lock.txt` is managed through `pip-compile` and bumped intentionally.
2. **`deps-scan` workflow (monthly issue)** — runs on the 1st of each month at 09:00 UTC.
   Checks Python packages, Docker images, Helm charts, EKS add-on versions, Aurora PostgreSQL engine versions, the ElastiCache Valkey major version, the dashboard's Region coordinate table against the public Region list, pre-commit hook revisions, and accelerator catalog/NodePool/watch-list policy.
   Deterministic accelerator validation always runs offline; with OIDC credentials the scan also compares the checked-in catalog with the live enabled-Region EC2 union.
   If anything is out of date or an online check cannot run correctly, it updates one GitHub issue labeled `dependencies, automated`.
   The scan logic lives in [`.github/scripts/dependency_scan.py`](.github/scripts/dependency_scan.py) — see [`.github/CI.md`](.github/CI.md#dependency-scan-script) for the full reference (surfaces checked, inputs, outputs, extension points, failure modes).
   Pinned versions are centralised in [`gco/stacks/constants.py`](gco/stacks/constants.py).
3. **`cve-scan` workflow (weekly job)** — runs Mondays at 09:00 UTC.
   Re-runs Trivy against the latest CVE databases over the source tree and every buildable image, with the flags the per-push `security.yml` scan uses, so a finding here is what the next push to `main` and the next PR that changes an image input would hit.
   (A PR that changes no image input reports Trivy findings without failing on them; see [Gate thresholds](.github/CI.md#gate-thresholds).)
   While it fails it keeps one GitHub issue labeled `security, automated` open with the findings table, and a clean, complete run closes it.

#### What Gets Checked by `deps-scan`

- **Python Packages**: direct dependencies resolved from `pyproject.toml` are checked against PyPI for newer versions; transitive-only drift is left to the direct package that owns it.
  The proposal is the newest release at least seven days old (`DEPS_SCAN_COOLDOWN_DAYS`, Dependabot's `cooldown`), and a pin whose newer releases are all younger is listed as cooling down, not as drift; the npm direct pins follow the same rule
- **Node/npm**: Node 26, npm, the CDK CLI, exact package pins, lockfile presence, and Dependabot coverage across every repository-owned `package.json`
- **Version Consistency**: copies of one pin that disagree, from `.github/scripts/check_version_pins.py` (which `lint:pins:consistency` also runs on every pull request), plus the SageMaker HyperPod EKS minor against `cdk.json`
- **Docker Images**: semver-tagged images referenced in `.github/workflows/*.yml`, K8s manifests, examples, and Helm chart values, and the default images pinned in `gco/stacks/default_images.json`
- **Helm Charts**: from `lambda/helm-installer/charts.yaml`
- **Deprecated Packages**: every package `requirements-lock.txt` and each owned `package-lock.json` pins, direct or transitive, against what its index says of it (a PyPI project archived, deprecated or quarantined, a yanked PyPI release, an npm version's deprecation message), and every chart in `charts.yaml` against `deprecated: true` in its newest version
- **EKS Add-ons**: extracted from `gco/stacks/constants.py`, each against the newest build every checked Region publishes (us-east-1, us-east-2, us-west-2, eu-west-1, ap-northeast-1), because a pin a Region lacks fails `CreateAddon` there (requires AWS credentials via OIDC; records an explicit skip otherwise)
- **Aurora PostgreSQL Engine**: `AURORA_POSTGRES_VERSION` against the newest minor of its major line that RDS lists and both cfn-lint at `CFN_LINT_VERSION` and the locked aws-cdk-lib's template validation accept; a newer minor only RDS lists is held by the toolchain, with the release that lists it
- **Accelerator Catalog and NodePools**: always runs `python scripts/accelerator_catalog.py validate` offline to reject deprecated scheduling, surface newer unreferenced generations, and require exact catalog/`watch_instance_types`/`ConfigLoader` synchronization;
  with AWS credentials, compares the catalog with NVIDIA GPU and AWS Neuron instance types returned by EC2 across enabled commercial Regions
- **Pre-commit Hooks**: `rev:` pins in `.pre-commit-config.yaml` are compared against the latest tag published by the upstream GitHub repo
- **NVIDIA Run:ai API**: the routes and fields `gco capacity runai` reads (`gco/config/runai_api_contract.json`) are checked against every published Run:ai API reference version from the contract's minimum, plus latest (public documentation, no credentials)
- **Dependency Holds**: a row a deliberate hold in `.github/config/dependency-holds.yaml` covers is listed under **Held Updates** instead of as drift; a hold past its `review_by` date, one that matched no row and an entry that is not a hold are findings (see [Holding a dependency back](docs/MAINTENANCE.md#holding-a-dependency-back))

#### Bumping a default container image

The images that code, examples, manifests, docs and the demo repeat are pinned
once in `gco/stacks/default_images.json`: the vLLM, SGLang and Triton serving
images (the vLLM one is also the Mooncake default); the Python, BusyBox, CUDA
and Neuron monitor images of the example Jobs; the PyTorch image of the shipped
Kubeflow Trainer runtime and the training examples; the Ray image of the
RayCluster example; and the MariaDB image of the Slurm accounting database and
its backup. Code reads the pins through `gco/stacks/default_images.py`. To bump
one:

1. Change its `tag` in `gco/stacks/default_images.json`.
2. Run `python scripts/sync_image_refs.py --write`. It moves every copy in the
   YAML examples and kubectl-applier manifests, the Markdown, the demo and
   client scripts, and the docstrings and help text to the new tag.
3. Commit both. `tests/test_default_images.py` runs
   `python scripts/sync_image_refs.py --check` and fails while a copy is on
   another tag, and the dashboard presets and the demo tests read the pins.

Three pins need a step more:

- `pytorch` is the image of the `torch-distributed` runtime that
  `post-helm-kubeflow-trainer-runtimes.yaml` extracts from the pinned
  `kubeflow-trainer` chart, and `.github/scripts/validate_helm_charts.py`
  fails while the two differ. Move it with a chart bump: re-extract the
  runtime, then set the pin to its image. The pin is also the image of the
  job template API's request example in `gco/services/api_shared.py`, which
  `--write` moves with its copies in `docs/openapi/`, so the bump rebuilds
  the service images. The API spec sheets quote the example too, and
  `--write` leaves generated diagrams alone: regenerate them with
  `python diagrams/generate.py --api-only`.
- `ray` also names its release in `spec.rayVersion`, in
  `examples/ray-cluster.yaml` and `docs/KUBERAY.md`. Set those by hand;
  `tests/test_default_images.py` fails while one names another release.
- `mariadb` is the server of the deployed Slurm accounting database
  (`29-slurm-accounting-db.yaml`) and the dump client of its backup
  (`post-helm-slurm-accounting-backup.yaml`). A bump upgrades the database of
  every cluster that runs one, so test the upgrade before moving to a new
  release line.

Dockerfile `FROM` lines are not copies: Dependabot bumps them. Neither are
references pinned by digest (`<tag>@sha256:...`), tests (fixtures, where any tag
is valid), CI configuration and the release history in `docs/UPGRADING.md`. A
copy that must keep its tag gets an `ALLOWED` entry, with its reason, in
`scripts/sync_image_refs.py`.

A reference to a pinned image on a tag that is not a copy of the pin (another
variant, a shorter release number or none) fails the check as well. `--write`
cannot move it, because such a tag may name another build on purpose: put it
on the pinned tag, or give its path an `OTHER_TAGS` entry, with its reason, in
`scripts/sync_image_refs.py`.

#### Running the Dependency Check Manually

The monthly scan is also wired to `workflow_dispatch`:

1. Go to Actions → "Deps scan" → "Run workflow".
2. Pick the `main` branch and click Run.
3. On completion, either a new issue appears (if drift was found) or the workflow just turns green.

#### Checking EKS Addon Versions

The EKS add-on check is one of several AWS-backed dependency surfaces. EKS
cluster-version, Aurora, EMR, Bedrock, and online EC2 accelerator discovery also
use the OIDC role. Without credentials, each online surface is explicitly marked
skipped rather than reported current; deterministic accelerator/NodePool
validation still runs offline. To inspect EKS add-ons manually:

```bash
# Check latest versions for all addons used by GCO
K8S_VERSION="1.37"  # Match your configured Kubernetes version

for addon in eks-pod-identity-agent metrics-server aws-efs-csi-driver amazon-cloudwatch-observability aws-fsx-csi-driver \
             vpc-cni kube-proxy coredns; do  # the last three ship only with SageMaker HyperPod
  echo "=== $addon ==="
  aws eks describe-addon-versions \
    --addon-name "$addon" \
    --kubernetes-version "$K8S_VERSION" \
    --query 'addons[0].addonVersions[0].addonVersion' \
    --output text
done
```

Current add-on versions are defined in `gco/stacks/constants.py` and consumed by
`gco/stacks/regional/eks_addons.py`, and by `gco/stacks/hyperpod_cluster.py` for the
three HyperPod add-ons. To update:

1. Run the command above to get latest versions
2. Update the matching `EKS_ADDON_*` constants in `gco/stacks/constants.py`
3. Test the deployment in a non-production environment first
4. Review the [EKS addon release notes](https://docs.aws.amazon.com/eks/latest/userguide/eks-add-ons.html) for breaking changes

## Best Practices

### Security

- Never commit secrets or credentials
- Use IAM roles, not access keys
- Follow least-privilege principle
- Encrypt sensitive data
- Review security groups and network ACLs

### Performance

- Optimize Docker images (use slim base images)
- Set appropriate resource limits
- Use caching where possible
- Monitor and profile performance

### Cost Optimization

- Use Spot instances for fault-tolerant workloads
- Right-size resources
- Clean up unused resources
- Set up cost alerts

### Reliability

- Implement health checks
- Use multiple replicas
- Test failure scenarios
- Monitor and alert on issues

## Common Tasks

### Adding a New Kubernetes Manifest

```bash
# 1. Create manifest file
cat > lambda/kubectl-applier-simple/manifests/35-my-service.yaml << 'EOF'
apiVersion: apps/v1
kind: Deployment
metadata:
  name: my-service
  namespace: gco-system
spec:
  replicas: 2
  selector:
    matchLabels:
      app: my-service
  template:
    metadata:
      labels:
        app: my-service
    spec:
      containers:
        - name: my-service
          image: {{MY_SERVICE_IMAGE}}
          ports:
            - containerPort: 8080
EOF

# 2. Update CDK stack to build image (if needed)
# Edit gco/stacks/regional/images.py and gco/stacks/regional/manifests.py

# 3. Deploy
gco stacks deploy-all -y
```

### Updating Service Code

```bash
# 1. Make changes to service
vim gco/services/health_monitor.py

# 2. Test locally (if possible)
python gco/services/health_monitor.py

# 3. Rebuild and deploy
gco stacks deploy-all -y

# 4. Verify deployment
kubectl get pods -n gco-system
gco jobs list -r us-east-1
```

### Debugging Issues

```bash
# Check CloudFormation events
aws cloudformation describe-stack-events \
  --stack-name gco-us-east-1 \
  --region us-east-1 \
  --max-items 20

# Resolve generated Lambda and log-group physical names
aws cloudformation list-stack-resources \
  --stack-name gco-us-east-1 \
  --region us-east-1 \
  --query "StackResourceSummaries[?ResourceType=='AWS::Lambda::Function' || ResourceType=='AWS::Logs::LogGroup'].{Type:ResourceType,Logical:LogicalResourceId,Physical:PhysicalResourceId}"

# Tail the exact log group selected from the output above
aws logs tail <EXACT_LOG_GROUP_NAME> \
  --region us-east-1 \
  --since 30m

# Check pod logs (requires kubectl for detailed pod inspection)
kubectl logs -n gco-system deployment/health-monitor --tail=100

# Describe pod for events (requires kubectl)
kubectl describe pod POD-NAME -n gco-system

# Check job logs via CLI
gco jobs logs JOB-NAME -n gco-jobs -r us-east-1
```

## Getting Help

- Check existing documentation
- Search for similar issues
- Open a GitHub issue

## Code of Conduct

This project has adopted the [Amazon Open Source Code of Conduct](CODE_OF_CONDUCT.md). Be respectful and professional, welcome newcomers, keep feedback constructive, and collaborate openly.

---

**Questions?** Open an issue on the [GCO GitHub repository](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/issues).
