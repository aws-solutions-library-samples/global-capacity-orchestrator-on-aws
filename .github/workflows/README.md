# GitHub Actions Workflows

CI/CD workflow definitions that run on every push, non-draft pull request, or on a schedule.

## Table of Contents

- [Primary Workflows](#primary-workflows)
- [Satellite Workflows](#satellite-workflows)
- [Naming Conventions](#naming-conventions)
- [Adding a New Workflow](#adding-a-new-workflow)

## Primary Workflows

Six primary workflows run on every push to `main` and every pull request that is not a draft.
Draft PRs skip every job until they are marked ready for review — see [Draft pull requests](../CI.md#draft-pull-requests).

| File | Badge | Description |
|------|-------|-------------|
| `unit-tests.yml` | Unit Tests | dynamically balanced pytest shards with one stable combined-coverage gate (exact 100% line + branch floor), explicit offline accelerator catalog/NodePool/watch-list validation, BATS shell tests, [CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) synth, config matrix, cdk-nag compliance, locked Linux installs, lockfile freshness, CLI smoke, autopilot smoke, and the [upgrade compatibility](../CI.md#upgrade-compatibility) check against the newest release |
| `inference-streaming-proxy.yml` | — | Native Node.js 26 tests for the inference streaming [Lambda](https://docs.aws.amazon.com/lambda/latest/dg/welcome.html) with exact 100% line/function/branch gates; renders the lcov tracefile into the HTML report `pages.yml` serves at `/nodejs-coverage/` |
| `floci-tests.yml` | Floci Tests | Emulated-AWS layer ([Floci](https://github.com/floci-io/floci), digest-pinned service container, zero AWS credentials): production stores/queues/secrets/S3/CloudFormation code issuing real SDK requests against the emulator, plus the live-validation harness E2E through `gco release validate --emulator-endpoint` (verified emulator opt-in, full preflight incl. `cdk list` over the real cloud assembly, baseline capture, negative account-mismatch proof). See `docs/FLOCI_TESTING.md` |
| `integration-tests.yml` | Integration Tests | Dockerfile builds + functional container tests (uvloop + httptools fast-path assertion for the uvicorn images, pod-equivalent boot, HTTP probe/auth contracts, SIGTERM shutdown, queue-processor exit codes against the Floci SQS emulator), CLI container smoke (pinned toolchain incl. uv/uvx + all three engine plans/configs + persisted Codex lazy install), kind cluster E2E with Calico and Metrics Server (5 service deployments, inference-proxy HPA `ScalingActive`, RBAC enforcement, NetworkPolicy blocking, ResourceQuota, PDB validation, server-side dry-run of the rendered vLLM/SGLang inference Deployments and of the model cache cleanup Job), kind cost pipeline (real cost-monitor against the pinned OpenCost + kube-prometheus-stack charts with Floci as the report bucket: data probe, ad-hoc Parquet report read back and column-checked, label-scoped OpenCost egress), K8s manifest validation, Lambda import checks, MCP server tests |
| `security.yml` | Security | bandit, pip-audit, npm audit across every owned package graph, bundler-audit on the committed gem graph, trivy (filesystem + per-image matrix), trufflehog, gitleaks, semgrep, checkov, KICS, CodeQL (Python + JavaScript) |
| `lint.yml` | Linting | actionlint, action SHA-pin verification (each version comment resolved against GitHub), hadolint, markdownlint, strict Zensical wiki build, mypy (strict + stacks + lambda), ruff (format + check, imports included), strict ShellCheck at `style` severity over every tracked `*.sh` path, yamllint |

## Satellite Workflows

Eight satellite workflows sit outside the primary workflows above.
Most are schedule- or dispatch-driven; `mooncake-image.yml` also runs on push and PR but is a narrow, feature-specific contract test rather than a headline gate.

| File | Trigger | Description |
|------|---------|-------------|
| `release.yml` | `workflow_dispatch` | Stage 1 of the release: bump version files on a `release/vX.Y.Z` branch, open the release PR, and dispatch the PR-gating CI workflows against the branch (pushes/PRs made with `GITHUB_TOKEN` don't trigger `push:`/`pull_request:` runs, so required checks are attached via `workflow_dispatch` — the documented exception). Never writes to `main` |
| `release-publish.yml` | `push`: `main` (`VERSION` only), manual | Stage 2 of the release: on the squash-merged release PR, create the annotated `vX.Y.Z` tag on the release commit (the newest first-parent commit that changed `VERSION`, not `main`'s head) and the GitHub Release with auto-generated notes. Idempotent (safe to re-dispatch after a partial failure, even once later PRs have merged), refuses to move an existing tag, and never tags a VERSION change whose commit subject isn't `Release vX.Y.Z` |
| `deps-scan.yml` | Monthly cron + manual | Check pinned dependencies (including both Autopilot agent CLI pins and companion MCP server liveness), offline accelerator/NodePool policy, and online [EC2](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/concepts.html) accelerator-catalog drift; update one rolling issue when findings exist, from a separate `issues: write`-only job so the scan job never holds the issue-writing token |
| `cve-scan.yml` | Weekly cron + manual | Re-run Trivy against current CVE databases (source tree and every image) and keep one rolling issue open while it fails |
| `pages.yml` | `workflow_run` after Unit Tests on `main` | Publish the project site to GitHub Pages: the Zensical wiki (`wiki_source/` + `zensical.toml`, staged by `scripts/build_wiki.py`) at the root with the generated API spec sheets at `/api/`, FastAPI's Swagger UI console per service at `/swagger/` (built from `docs/openapi/*.json` with the locked `swagger-ui-dist` self-hosted), the Python, Bash and Node.js HTML coverage reports at `/python-coverage/`, `/bash-coverage/` and `/nodejs-coverage/` (the Node.js one fetched from the Inference Streaming Proxy run for the same commit), and the three shields.io badge JSONs at the site root. Split out of Unit Tests so a Pages outage (or wiki build failure) can't fail the test gate; `lint:zensical:strict` runs the same build on PRs. The read-only `pages:build` job builds and uploads the site; `pages:deploy`, the only job with `pages: write` / `id-token: write`, runs nothing but `actions/deploy-pages` |
| `mooncake-image.yml` | `push`: `main`, PR, manual | Contract-test the real upstream Mooncake vLLM image GCO defaults to — proxy `/healthz`, store-config loader, KV-connector names, the store `cache_prefix`, and a tripwire on a new S3 or offload tier. Not CVE-scanned (upstream image); version drift is caught by `deps-scan` |
| `pr-type-label.yml` | `pull_request` (`opened`, `edited`, `reopened`, `ready_for_review`, `synchronize`) | Sync a pull request's type label to the "Type of change" box its author ticked, so `.github/release.yml` can group the generated notes without a second step anyone has to remember — v6.5.0 and v6.5.1 both shipped with every entry in "Other changes" for want of a label. Only the nine type labels are touched; ticking nothing is a no-op rather than a strip. Uses `pull_request`, never `pull_request_target`, and the body is fetched by the script through `gh` rather than interpolated into a `run:` script, so fork PRs get a read-only token and the job is skipped for them — fork contributions need the label applied at review time. A second job, `pr:live-validation-label`, runs `apply_live_validation_label.py` to add `live-validation-required` when the PR changes a deployed path (Dependabot PRs are skipped; the `runtime` group labels itself) |
| `grafana-dashboards.yml` | `push`: `main`, PR, manual | Prove the exact Grafana image the pinned kube-prometheus-stack chart ships accepts the curated dashboard ConfigMaps: extract the payloads, resolve the image via `helm template` at the `charts.yaml` pin, boot it with sidecar-shaped file provisioning, and require every uid to answer with `meta.provisioned=true` and an error-free provisioning log. Not paths-filtered: its `gate:grafana-dashboards` job is a required check, and a filtered workflow never reports on a PR outside its paths |

Every PR-triggered workflow except `pr-type-label.yml` ends in a `gate:<file>` job that `needs` every other job in the file and runs `../scripts/verify_gate_needs.py` under `always()`.
Branch protection on `main` requires only those eight gates, so a job can be added, renamed or re-sharded without a ruleset edit — see [Required checks](../CI.md#required-checks).

On pull requests, a `changes` job at the top of `unit-tests.yml`, `integration-tests.yml`, `floci-tests.yml`, `security.yml`, `mooncake-image.yml` and `grafana-dashboards.yml` classifies the changed paths, and the jobs their change cannot affect skip (a documentation-only pull request skips the image, kind, CDK and emulator jobs).
The gate accepts only those skips; pushes and dispatched runs run everything.
See [Path filters](../CI.md#path-filters).

The accelerator check deliberately has two tiers: `unit-tests.yml` runs only the
checked-in deterministic validator, while `deps-scan.yml` adds sequential,
paginated EC2 discovery when its read-only OIDC credentials are available.
Routine drift is reported through the rolling dependency issue rather than
failing the scheduled workflow.

## Naming Conventions

- **Display names:** `category:tool:test_name` (e.g. `unit:pytest:core`, `security:trivy:container-scan`); the per-workflow aggregator is `gate:<file stem>` (e.g. `gate:unit-tests`)
- **Job IDs:** hyphen-delimited (e.g. `unit-pytest-core`, `gate-unit-tests`)

## Adding a New Workflow

1. Create a new `.yml` file in this directory
2. Set `permissions:` to the minimum required (default: `contents: read`)
3. Add `concurrency` with `cancel-in-progress: true` for PR workflows
4. For a PR workflow, add `types: [opened, synchronize, reopened, ready_for_review]` and gate **every** job on `github.event_name != 'pull_request' || github.event.pull_request.draft == false`, then add the file to `tests/test_workflow_draft_pr_gating_contract.py`
5. For a PR workflow, end the file with a `gate-<file>` job named `gate:<file>` that `needs` every other job (alphabetically), carries the `always()` + draft-clause `if:`, and runs `../scripts/verify_gate_needs.py` — copy one from a sibling workflow;
   then add the file to `release.yml`'s dispatch list, the inventory in `tests/test_workflow_gate_contract.py`, the *Required checks* table in `../CI.md`, and the new `gate:<file>` context to the `main` ruleset.
   Never add a `paths` filter to a gated workflow; to skip a job on some pull requests, give it a [path filter](../CI.md#path-filters) instead
6. Set `timeout-minutes` on every job
7. Document the workflow in `../CI.md`
