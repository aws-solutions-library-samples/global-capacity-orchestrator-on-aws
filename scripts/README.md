# Scripts

Utility scripts for development, testing, and operations.

## Table of Contents

- [Contents](#contents)
- [Usage](#usage)
  - [Install CLI Container](#install-cli-container)
  - [Bump Version](#bump-version)
  - [Sync Default Image References](#sync-default-image-references)
  - [Test CDK Synthesis](#test-cdk-synthesis)
  - [Dump cdk-nag Findings](#dump-cdk-nag-findings)
  - [Update the CDK Logical-ID Snapshot](#update-the-cdk-logical-id-snapshot)
  - [Generate Documentation Indexes](#generate-documentation-indexes)
  - [Test Webhook Delivery](#test-webhook-delivery)
  - [Capture Mission Scaffolder Fixtures](#capture-mission-scaffolder-fixtures)
  - [Maintain the Accelerator Catalog](#maintain-the-accelerator-catalog)
  - [MCP Install Smoke Test](#mcp-install-smoke-test)

## Contents

| Script | Description |
|--------|-------------|
| `accelerator_catalog.py` | Validates and refreshes the reviewed NVIDIA GPU/AWS Neuron catalog, NodePool families, capacity-history watch lists, and capacity pools. |
| `build_wiki.py` | Stages the orientation wiki's source tree into `build/wiki` — `wiki_source/*.md` (minus the directory README), `images/` as `assets/images/`, the generated API spec sheets and their diagram from `diagrams/api_specs/` as `api/` — then builds it with Zensical (`build`: `zensical build --clean --strict`, the exact command `lint:zensical:strict` and `pages.yml` run) or serves it with live reload (`serve`, re-staging whenever a source changes). Zensical has no build hooks or `exclude_docs`, so this is the explicit, tested replacement for both. |
| `bump_version.py` | Bumps `VERSION` and every maintained version mirror used by packages and release documentation, and dates the upgrade notes written for the release (`Since the release after vX.Y.Z.` becomes `Since v<new version>.` in `docs/UPGRADING.md`), then moves each note into the group of the release it names, drops the emptied `Unreleased` group and regenerates the guide's contents list, with `upgrade_notes.py`; a major release also moves the earlier majors' groups to `docs/UPGRADING_ARCHIVE.md`. |
| `capture_monitoring_screenshots.py` | Uses Playwright against a live Grafana/OpenCost port-forward to refresh monitoring screenshots under `images/`. |
| `capture_scaffold_fixtures.py` | Captures model output for the Mission scaffolder fixture-replay corpus. |
| `dump_nag_findings.py` | Runs the cdk-nag harness and prints findings grouped by rule and resource path. |
| `generate_api_gateway_openapi.py` | Synthesizes the global and regional API Gateway stacks in-process and writes or checks their OpenAPI documents (`docs/openapi/api-gateway-*.json`), including each route's authorization, integration, Lambda backend and hop chain. |
| `generate_cli_reference.py` | Writes or checks the generated parts of `docs/CLI.md`: each command's usage line and options table, and each group's command list, from the `gco` Click tree. |
| `generate_cluster_gateway_openapi.py` | Composes the in-cluster Gateway's OpenAPI document (`docs/openapi/cluster-gateway.json`) from the HTTPRoute manifest and the service documents: the operations the internal ALB actually delivers, tagged with their backend Service. |
| `generate_doc_indexes.py` | Writes or checks the inventories and counts the docs would otherwise repeat by hand: the per-module test index in `tests/README.md` (from module docstrings and `tests/categories.toml`), the BATS counts in `tests/BATS/README.md`, the MCP tool counts in the READMEs and the quick start, the file tables of the package READMEs (from module docstrings and the subdirectories' READMEs), and the contents lists of `docs/UPGRADING.md` and `docs/UPGRADING_ARCHIVE.md` (from their headings, with `upgrade_notes.py`). |
| `generate_openapi.py` | Writes or checks the committed OpenAPI documents for all four GCO HTTP services. |
| `install-cli-container.sh` | Builds the CLI image and installs the shell function that runs `gco` through the containerized toolchain. |
| `mcp_install_smoke.py` | Verifies a packaged install exposes a self-contained, version-matched `gco-mcp` server and bundled `gco` CLI. |
| `migrate_fork.py` | Safely rewrites references owned by this repository when adopting GCO into a fork. See [`docs/FORKING.md`](../docs/FORKING.md). |
| `split_tests.py` | Collects and deterministically balances the core pytest suite across CI shards. |
| `sync_image_refs.py` | Checks or rewrites the copies of the default container images (examples, manifests, docs, demo, docstrings) to the tags pinned in `gco/stacks/default_images.json`, and fails on a reference to one of the images on a tag that is not a copy of its pin. |
| `sync_lambda_requirements.py` | Copies each `lambda/*/requirements.txt` pin's version from `requirements-lock.txt`: `--check` lists stale pins, `--write` rewrites them. Run `--write` after regenerating the lock. Standard library only. |
| `test_webhook_delivery.py` | Sends sample lifecycle events and verifies webhook delivery, signatures, and retries. |
| `update_cdk_logical_id_snapshot.py` | Synthesizes the configurations `tests/_cdk_logical_ids.SNAPSHOT_CONFIGS` names and writes or checks `tests/snapshots/cdk_logical_ids.json`, every stack's logical IDs and resource types, printing each difference with stateful resources first. |
| `upgrade_notes.py` | Reads and rewrites the release notes of `docs/UPGRADING.md` and `docs/UPGRADING_ARCHIVE.md`: one `###` group per release, newest first, each `####` note in the group its first line names, the earlier majors' groups moved to the archive, and each guide's contents list generated from its headings. `bump_version.py` and `generate_doc_indexes.py` import it; standard library only. |
| `example_job_validation/` | Static and authorized live validation harness for every shipped example manifest. See its [README](example_job_validation/README.md) for the layout and where a new example belongs. |
| `live_release_validation/` | Checkpointed, explicitly authorized live deployment/recovery validation and sanitized reporting harness. See its [README](live_release_validation/README.md) for the layout and where a new check belongs. |
| `upgrade_validation/` | Authorized live validation of `gco upgrade`: deploys the previous release with its own `gco` from a private clone, upgrades it to the checkout, verifies what the upgrade keeps and recreates, and tears it down. Its `compat.py` is the offline check, run in CI on every code change, that the previous release's `gco upgrade` can load the checkout's modules. See its [README](upgrade_validation/README.md) for the layout and why it owns stacks by run tag. |

> CI-only scripts live under [`.github/scripts/`](../.github/scripts/).
> In particular, [`.github/scripts/dependency_scan.py`](../.github/scripts/dependency_scan.py) powers the monthly `deps-scan` workflow and invokes `accelerator_catalog.py` for the offline and online accelerator maintenance tiers — see [`.github/CI.md`](../.github/CI.md#dependency-scan-script) for its full reference.

Each script has corresponding tests under `tests/` (Python) or `tests/BATS/` (shell).
The matrix is generated into [`tests/README.md`](../tests/README.md) from the test modules' docstrings; see [Documenting a New Test Module](../tests/README.md#documenting-a-new-test-module) for what a new script's tests need.

## Usage

### Install CLI Container

```bash
# Build the gco-dev image and install the `gco` shell function
./scripts/install-cli-container.sh
source ~/.zshrc   # or ~/.bashrc — the script prints which file it updated

# Preview the generated function without building or writing anything
./scripts/install-cli-container.sh --print

# Reuse an existing image (skip the Dockerfile.cli build)
./scripts/install-cli-container.sh --no-build
```

Builds (or refreshes) the `gco-dev` image from `Dockerfile.cli`, then makes `gco` run inside the CLI container against your current directory, a GCO checkout's root — no interactive session needed, and no separate build step.
Re-running rebuilds the image so a stale one is refreshed automatically (`--no-build` skips it).
Auto-detects Docker, Finch, or Podman (override with `--runtime`) and writes an idempotent block to your shell profile (`--rc` to target a specific file).
This is the onboarding path recommended in the [main README](../README.md).
The function mounts the current directory over the checkout the image installed the CLI from, so it runs `gco` only from a checkout's root, where `cdk.json` sits beside `app.py` and the `gco/` package.
Anywhere else the container could not import the CLI, so the function refuses on the host before starting one, for `gco --help` and `gco --version` too: below a checkout's root with `gco`'s own message, which names the root to run from, and elsewhere with `✗ <dir> is not a GCO checkout's root; the CLI container runs the CLI from the checkout it mounts, so run gco from a checkout's root.`

The build starts by resolving the `Dockerfile.cli` base image from Docker Hub, so a transient registry timeout there would otherwise fail an otherwise-healthy build.
It is retried three times with a 15-second backoff; tune or disable that with `GCO_DEV_IMAGE_BUILD_ATTEMPTS` (set to `1` for no retries) and `GCO_DEV_IMAGE_BUILD_RETRY_DELAY`.

### Bump Version

```bash
python3 scripts/bump_version.py patch   # 1.0.0 → 1.0.1
python3 scripts/bump_version.py minor   # 1.0.0 → 1.1.0
python3 scripts/bump_version.py major   # 1.0.0 → 2.0.0
```

### Sync Default Image References

The default container images are pinned once, in
`gco/stacks/default_images.json`. After changing a pin, move every copy to it:

```bash
python scripts/sync_image_refs.py --write   # rewrite the copies on another tag
python scripts/sync_image_refs.py --check   # list what differs from the pins, exit 1 (CI runs this)
```

The script's docstring defines what counts as a copy, which paths it leaves
alone (tests, CI configuration, Dockerfiles, generated diagrams, history), and
why a reference to a pinned image on a tag that is not a copy (another variant,
a shorter release number or none) fails the check unless its path has an
`OTHER_TAGS` entry.

### Test CDK Synthesis

The [CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) configuration matrix is exercised via pytest.
Run it serially, as CI does, because concurrent in-process synths can race while staging shared CDK assets:

```bash
pytest tests/test_cdk_synthesis_matrix.py
```

### Dump cdk-nag Findings

Reach for this when the `unit:cdk:nag-compliance` CI job fails.
It synthesizes every config the job checks (`NAG_CONFIGS` in `tests/_cdk_config_matrix.py`) with the full cdk-nag rule pack lineup attached and prints a compact, grouped summary of every unsuppressed finding.
Exits 0 if clean, 1 otherwise.

```bash
python3 scripts/dump_nag_findings.py
```

Once you've scoped the relevant `acknowledge_nag_findings` entries, re-run to verify, then run the pytest gate to confirm:

```bash
pytest tests/test_nag_compliance.py -q
```

### Update the CDK Logical-ID Snapshot

Run this when `tests/test_cdk_logical_ids.py` or `tests/test_cdk_synthesis_matrix.py` reports that the synthesized logical IDs differ from `tests/snapshots/cdk_logical_ids.json` and the change is intended.
Read [CDK Logical IDs](../CONTRIBUTING.md#cdk-logical-ids) first: a stateful resource's logical ID must not change without a migration plan.
Each configuration is one offline in-process synthesis of the whole app, and every difference from the recorded snapshot is printed before the file is written.

```bash
python3 scripts/update_cdk_logical_id_snapshot.py                           # every recorded configuration
python3 scripts/update_cdk_logical_id_snapshot.py --config default-regions  # one; repeatable
python3 scripts/update_cdk_logical_id_snapshot.py --check                   # compare only; exits 1 on a difference
```

### Generate Documentation Indexes

Some docs repeat what the code already knows: one row per test module, the
`@test` count of every BATS suite, how many tools the MCP server registers, and
one row per module of a package.
This script renders those parts from the code. `--check` writes nothing and
exits 1 with a short diff when a file is stale; `--write` rewrites it.

```bash
python3 scripts/generate_doc_indexes.py --check               # every target
python3 scripts/generate_doc_indexes.py --write               # rewrite stale files
python3 scripts/generate_doc_indexes.py --write tests-index   # one target
```

| Target | Generated part | Source |
|--------|----------------|--------|
| `tests-index` | The "Test Files by Category" tables in `tests/README.md` | The first paragraph of each `tests/*.py` module docstring, and `tests/categories.toml` |
| `bats-index` | The per-file counts and the total in `tests/BATS/README.md` | The `@test` lines of each suite |
| `mcp-counts` | The default and all-flags tool counts in `README.md`, `QUICKSTART.md`, `gco_mcp/README.md` and `gco_mcp/tools/README.md`, and that last file's per-module counts | The tools the server registers with every flag off, and with `GCO_ENABLE_ALL_TOOLS` |
| `file-index` | The file table, between the `BEGIN FILE INDEX` and `END FILE INDEX` markers, of each package README listed in `FILE_INDEX_READMES` | The first paragraph of each module's docstring in that directory, and the first paragraph of each subdirectory's README |

`tests/test_docs_coverage.py` and `tests/test_mcp_tool_count_docs.py` run the
same check, so a stale file fails CI with the command that fixes it.

### Test Webhook Delivery

```bash
python3 scripts/test_webhook_delivery.py
```

### Capture Mission Scaffolder Fixtures

Captures raw Bedrock model output for the Mission scaffolder prompt across a curated cross-family model set (Anthropic Claude, [Amazon Nova](https://docs.aws.amazon.com/nova/latest/userguide/what-is-nova.html), Meta Llama, Mistral, DeepSeek).
Each captured response is checked into `tests/fixtures/scaffold_responses/` and replayed by `tests/test_scaffold_fixture_replay.py` on every CI run, so a regression that breaks one model is caught against every captured model on the next push.

```bash
# Capture every default model against the canonical directive set
# (writes one JSON file per model). Per-model failures (denied
# access, transient errors) are reported and never abort the run.
python3 scripts/capture_scaffold_fixtures.py

# Capture the canonical global Claude Opus 5.6 fixture. This makes three
# sequential paid Converse calls and applies the stock high reasoning effort.
python3 scripts/capture_scaffold_fixtures.py \
  --model global.anthropic.claude-opus-5-6 \
  --region us-east-1

# Capture a different single model.
python3 scripts/capture_scaffold_fixtures.py \
  --model us.anthropic.claude-haiku-4-5-20251001-v1:0

# Use a different region.
python3 scripts/capture_scaffold_fixtures.py --region us-west-2
```

Requires AWS credentials with `bedrock:InvokeModel` access to the listed
models, plus the one-time
[Anthropic first-time-use form](../docs/CUSTOMIZATION.md#accepting-the-anthropic-first-time-use-form)
for Anthropic models such as the stock default. The configured default also
consumes `cdk.json` `context.bedrock.generation_reasoning`; the stock `high` effort can
materially increase billed output tokens and latency, and omits
`temperature`, `topP`, and `topK`, which Claude no longer supports. Schedule capture as a
quarterly canary if you want fresh data; otherwise the existing fixtures
continue to protect the validator surface. The full lifecycle (adding a new
model, what to do when the replay test fires red) is documented in
[`tests/fixtures/scaffold_responses/README.md`](../tests/fixtures/scaffold_responses/README.md).

### Maintain the Accelerator Catalog

The authoritative accelerator inventory and reviewed family policy live in
`gco/config/accelerator_catalog.json`. Normal development and CI use the offline
command, which needs no AWS credentials:

```bash
python scripts/accelerator_catalog.py validate
python -m pytest tests/test_accelerator_catalog.py -q
```

The monthly dependency workflow adds live EC2 discovery. Maintainers can run the
same online paths manually:

```bash
# Print the discovered enabled-Region NVIDIA GPU / AWS Neuron union
python scripts/accelerator_catalog.py capture

# Compare it with the checked-in catalog (0=current, 1=drift, 2=tool failure)
python scripts/accelerator_catalog.py check-online --json-summary

# After reviewing family lifecycle/generation/architecture policy, stage a refresh
python scripts/accelerator_catalog.py refresh \
  --output /tmp/accelerator_catalog.json
```

`refresh` refuses an unreviewed family or EC2 metadata that conflicts with
checked-in policy. It updates the catalog type list and embeds a UTC
`last_refreshed_at` timestamp; read-only commands never rewrite that timestamp.
The maintainer must review NodePool scheduling eligibility and synchronize `cdk.json`
`historical.watch_instance_types` plus the `ConfigLoader` fallback. Follow the
complete [maintenance runbook](../docs/MAINTENANCE.md#adding-a-new-instance-type-or-family).

### MCP Install Smoke Test

Verifies that a packaged install of GCO (via `uv` or `pip`) exposes a working, self-contained MCP server.
These are the same checks the `unit:mcp:install` CI job runs.
Invoke it with the target environment interpreter so it exercises the installed package, not the working tree:

```bash
# After installing into an isolated environment, e.g.:
# uv venv /tmp/gco && uv pip install --python /tmp/gco .
/tmp/gco/bin/python scripts/mcp_install_smoke.py
```

It asserts the package imports from site-packages as a regular package (with an `__init__.py`, not a namespace package), and that importing it neither puts `gco_mcp/` on `sys.path` nor loads any of its modules under a bare name such as `server`.
It also asserts the PyPI `mcp` SDK is not shadowed by the in-tree `gco_mcp` package, `gco_mcp.run_mcp.main` is callable, and the server resolves its own bundled, version-matched `gco` CLI.
It exits non-zero with the failing checks listed if any invariant breaks.
