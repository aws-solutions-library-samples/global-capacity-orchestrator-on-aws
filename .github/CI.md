# `.github/` — GitHub-native configuration

Everything GitHub reads from this folder: CI/CD workflows, issue and PR templates, Dependabot config, CODEOWNERS, composite actions used by the workflows, and helper scripts.

For contributor-facing docs (how to run tests locally, release process, dependency updates), see [`CONTRIBUTING.md`](../CONTRIBUTING.md).

## Table of contents

- [Layout](#layout)
- [Workflows](#workflows)
  - [Primary (run on every push + PR)](#primary-run-on-every-push--pr)
  - [Satellites](#satellites)
  - [Required checks](#required-checks)
  - [Path filters](#path-filters)
  - [Naming conventions](#naming-conventions)
  - [Draft pull requests](#draft-pull-requests)
  - [Cross-cutting defaults](#cross-cutting-defaults)
  - [Caches](#caches)
  - [Gate thresholds](#gate-thresholds)
  - [Action pinning](#action-pinning)
- [Live release validation stays local](#live-release-validation-stays-local)
- [Upgrade compatibility](#upgrade-compatibility)
  - [Release notes name every deployed pin](#release-notes-name-every-deployed-pin)
- [Composite actions](#composite-actions)
- [Sharded unit tests](#sharded-unit-tests)
- [Shell coverage gate](#shell-coverage-gate)
- [CodeQL config](#codeql-config)
- [README badges](#readme-badges)
- [Issue & PR templates](#issue--pr-templates)
- [CODEOWNERS](#codeowners)
- [Dependabot](#dependabot)
- [Helper scripts](#helper-scripts)
  - [Dependency-scan script](#dependency-scan-script)
  - [pip-audit-ignore validator](#pip-audit-ignore-validator)
- [Kind config](#kind-config)
  - [In-cluster TLS in the kind jobs](#in-cluster-tls-in-the-kind-jobs)
  - [Post-quantum key exchange](#post-quantum-key-exchange)
  - [The SQS consumer's apply path](#the-sqs-consumers-apply-path)
  - [The installer's CRD step on a real API server](#the-installers-crd-step-on-a-real-api-server)
- [Markdownlint config](#markdownlint-config)
- [Running checks locally](#running-checks-locally)

## Layout

```text
.github/
├── actions/                          # Ten composite actions (see actions/README.md)
│   ├── classify-changes/             #   the path filter behind every `changes` job
│   ├── build-lambda-package/         #   stage Lambda build dirs
│   ├── install-trivy/                #   pinned Trivy via setup-trivy
│   ├── free-disk-space/              #   reclaim runner disk when a job needs more
│   └── *-with-retry/                 #   apt, buildx, docker build/pull, image build, artifact upload
├── codeql/
│   └── codeql-config.yml             # Paths + query-filters for Code Scanning
├── config/                           # Tool configs the workflows point at (see config/README.md)
│   ├── .checkov.yaml, .kics.yaml, .trivyignore, .gitleaks.toml
│   ├── .markdownlint-cli2.yaml, .yamllint.yml
│   ├── .npm-audit-ignore, .pip-audit-ignore
│   └── semgrep-excluded-rules.txt
├── ISSUE_TEMPLATE/
│   ├── bug_report.md
│   ├── config.yml                    # Blank-issue + contact links config
│   └── feature_request.md
├── kind/
│   └── kind-calico.yaml              # Kind cluster config for the three integration:kind:* jobs
├── oidc_provider/                    # CDK app for the GitHub OIDC role deps-scan assumes
├── scripts/                          # Helpers the workflows call (inventory in scripts/README.md)
│   ├── dependency_scan.py            #   monthly dependency-drift scanner
│   ├── verify_action_pins.py         #   SHA-pin / tag-comment cross-check
│   └── ...                           #   validators, probes, smoke tests
├── workflows/
│   ├── unit-tests.yml                # Unit Tests workflow
│   ├── inference-streaming-proxy.yml # Native Node.js streaming-proxy tests
│   ├── integration-tests.yml         # Integration Tests workflow
│   ├── floci-tests.yml               # Floci emulated-AWS tests workflow
│   ├── security.yml                  # Security workflow
│   ├── lint.yml                      # Linting workflow
│   ├── mooncake-image.yml            # Mooncake vLLM image contract test (push/PR)
│   ├── release.yml                   # Release stage 1: open the version-bump PR
│   ├── release-publish.yml           # Release stage 2: tag + GitHub Release on merge
│   ├── deps-scan.yml                 # Monthly dependency scan
│   ├── cve-scan.yml                  # Weekly CVE scan
│   ├── pages.yml                     # Publish coverage reports to GitHub Pages (workflow_run)
│   ├── pr-type-label.yml             # Sync PR type checkbox to release-note label
│   └── grafana-dashboards.yml        # Real Grafana dashboard provisioning contract
├── AUTOMATION.md                     # Autopilot (agent) CI contract
├── CODEOWNERS
├── SECURITY.md                       # Vulnerability reporting + scanner inventory
├── dependabot.yml
├── pull_request_template.md
├── release.yml                       # GitHub Release notes categorization
└── CI.md                             # You are here (reference for everything in this folder)
```

## Workflows

### Primary (run on every push + PR)

Each file maps to one row in the README badge table.

| File | README row | What it covers |
|------|------------|----------------|
| `workflows/unit-tests.yml` | Unit Tests | five dynamically balanced pytest shards with a stable combined-coverage gate (exact 100% line + branch floor), explicit offline accelerator catalog/NodePool/watch-list/instance-pool validation, the BATS suites of the shell scripts in one job under kcov with an exact 100% line floor ([shell coverage gate](#shell-coverage-gate)), CLI smoke, autopilot smoke (three-engine dry-run/config validation + exact pinned Claude Code, Codex, and OpenCode installs, including OpenCode's AWS-profile environment matrix and `small_model` pin), CDK synth + config matrix, lockfile freshness, fresh install, MCP install + launch smoke, workload import checks, the newest release's `gco upgrade` loading this commit's modules ([upgrade compatibility](#upgrade-compatibility)) |
| `workflows/inference-streaming-proxy.yml` | — | Native Node.js 26 tests for the production streaming Lambda, with exact 100% line/function/branch thresholds; renders the lcov tracefile into the HTML report `pages.yml` serves at `/nodejs-coverage/` |
| `workflows/floci-tests.yml` | Floci Tests | Emulated-AWS integration + E2E layer against a digest-pinned [Floci](https://github.com/floci-io/floci) service container with zero AWS credentials: wire-level DynamoDB/SQS/S3/Secrets Manager/CloudFormation behavior through unmodified production classes, harness inventory scanners, and the live-validation preflight+baseline E2E via `gco release validate --emulator-endpoint` (see `docs/FLOCI_TESTING.md`) |
| `workflows/integration-tests.yml` | Integration Tests | Autopilot boot probes for all three engines (`gco autopilot` on a bare runner self-installs the pinned Claude Code — and, in the codex and opencode twins, the pinned Codex or OpenCode — pre-warms and boots the in-tree gco MCP server plus every curated companion under the engine, and dispatches to Bedrock with the shipped per-engine default model, stopped fail-closed at the credential boundary by fabricated keys — AWS rejecting the signed request is the success condition: 403 under claude, SigV4's 401 under codex, whose probe also asserts the engine delta that codex races MCP init against the first turn instead of blocking on connections, and the SigV4 `security token … invalid` rejection under opencode, whose probe proves per-server connections through `opencode mcp list` because that engine logs MCP servers only when they fail, and asserts the `small_model` pin and that no pinned AWS profile bypassed the exported credentials), per-Dockerfile build + functional container tests (import plus a uvloop + httptools fast-path assertion for the four uvicorn images, boot under pod-equivalent constraints, probe/auth-fail-closed/degraded-503 HTTP contracts, kubelet exec-command shapes, SIGTERM shutdown, consume/reject exit codes for the queue processor against the digest-pinned Floci SQS emulator), CLI container smoke (pinned toolchain incl. uv/uvx, native-arch binaries, all three engine plans/configs, and Codex's persisted lazy install across disposable containers), kind E2E with Calico and pinned Metrics Server (every platform TLS Secret issued from a CI internal CA with the shipped Certificates' dnsNames and `ca.crt`, health-monitor and manifest-processor rollouts to Ready under the shipped NetworkPolicies — plus one CI-only egress allow for kind's `:6443` API server endpoint, which on EKS is `:443` and already admitted — the inference proxy verifying its own sidecar through `gco.services.internal_tls`, the gated manifest-processor HPA pair, inference-proxy HPA `ScalingActive`, PDB shape `maxUnavailable: 1`, RBAC verification including the kro capability's tenant RBAC fence under impersonation, ResourceQuota/LimitRange defaults and the per-container GPU cap policy, NetworkPolicy enforcement probed both ways — cross-namespace denied, same-namespace admitted, the inference monitor's metrics admitted only on its TLS sidecar's 9443, and model pods only on 8443 and only from the inference proxy — and a server-side `--dry-run` of the inference Deployments the in-cluster monitor renders through its production `_build_inference_deployment_object` for the vLLM default, the SGLang default with its injected launcher, and SGLang with operator-supplied launcher flags and placement, each checked for its `endpoint-tls-proxy` sidecar on 8443, so the apiserver's admission chain sees the rendered objects before a live deploy does), kind cost pipeline (the real `cost-monitor:ci` image against the pinned OpenCost and kube-prometheus-stack charts from `charts.yaml`, kube-prometheus-stack installed with `--skip-crds` over the Prometheus Operator CRDs the installer's own CRD code applies and proves live, with the `opencost-tls-proxy` sidecar the regional stack injects and the digest-pinned Floci emulator as the report bucket — Prometheus proven to scrape OpenCost, `/internal/status` reaching `opencost_healthy` + `opencost_returning_data` over verified HTTPS through the shipped `allow-cost-monitor-to-opencost` egress rule under Calico, the monitor's own API read through its TLS sidecar, an ad-hoc `POST /internal/reports` whose Parquet object is read back inside the monitor's own container with its columns checked against `ALLOCATION_REPORT_FIELDS`, and TLS-client probes proving the monitor reaches OpenCost only on 9443 and only the manifest processor reaches the monitor), kind examples smoke (Calico-enforced, pinned kubeflow-trainer, trust-manager and mlflow charts installed with the exact `charts.yaml` values via `validate_helm_charts.py --emit-ref/--emit-values`, the trainer with `--skip-crds` over the JobSet CRD the installer's own CRD code applies and proves live before its install and its upgrade, ServiceMonitor CRD from the pinned kube-prometheus-stack, the shipped `gco-internal-ca` PKI issued by the pinned cert-manager with every leaf verified under strict X.509 rules, the post-Helm mlflow NetworkPolicies applied with the deployment token filled from kind's own node CIDR so the kubelet-probe allow is exercised for real — the chart's policy admits only pod sources and silently drops probes, which is invisible under kindnet, the real `examples/kubeflow-trainjob.yaml` applied as the manifest-processor ServiceAccount and run to `Complete` with the all-reduce sentinel verified, a `SubjectAccessReview` (SAR) sweep derived from the submission allowlist — SAR is the `authorization.k8s.io` object that answers "may this user *verb* this resource?", posted as an explicit body rather than through `kubectl auth can-i`, because can-i resolves its resource argument via discovery and answers "no" for a CRD kind whose chart is not installed yet, mlflow host-validation probes — allowed Host 200 / arbitrary Host 403 / `/health` exempt —, and the real `examples/mlflow-tracking-job.yaml` logging a run over verified HTTPS against the CA bundle trust-manager publishes in `gco-jobs`), kind platform add-ons (the load balancer controller's and KubeRay's CRDs applied and proven live by the installer's own CRD code, its schema comparison run on the API server's answer, the pinned argo-cd, crossplane and crossview charts with the `charts.yaml` values plus the stack-derived Argo CD values — a repo-server HPA that owns its replica count —, a real Git sync of `examples/gitops/hello-job` at the pull request's own commit, the `gco-tenants` project and RBAC fences under impersonation, the example Application's resources-finalizer cascade through the installer's pre-uninstall cleanup, which leaves `argoproj.io` objects outside the release namespace alone, a Crossplane v2 composition round trip with its namespaced write fence, and both dashboards captured by the CLI's screenshot code into the `platform-addon-dashboards` artifact), K8s manifest schema validation (kubeconform), Lambda import validation (every zipped Python handler imported inside the Lambda Python base image the image Lambdas' Dockerfiles build FROM, one offline container per handler, with the code its zip ships — the source directory or the build action's `kubectl-applier-simple-build` or `capacity-supportability-build` — mounted read-only at `/var/task` and, from the image's own site-packages, only the runtime's SDK: boto3 and the packages it requires, read from the image's package metadata; the two image Lambdas' handlers are imported inside their built images by their `integration:docker:*` jobs), cross-module pytest, MCP server pytest |
| `workflows/security.yml` | Security | bandit (preceded by the tracked demo GIF and SVG asset content validators), pip-audit, npm audit across every owned package graph, trivy (filesystem + per-image matrix), trufflehog, gitleaks, semgrep, checkov, KICS, CodeQL (Python + JavaScript) |
| `workflows/lint.yml` | Linting | actionlint, action SHA-pin verification (including each version comment resolved against GitHub), hadolint, markdownlint, strict Zensical wiki build (`scripts/build_wiki.py build` — the same build `pages.yml` runs at deploy time, so wiki breakage fails pre-merge), mypy (strict / stacks / lambda), version-pin consistency (`check_version_pins.py`: every copy of a pin agrees, see [Single-source pins](#single-source-pins)), ruff (format + check, imports included), strict ShellCheck at `style` severity over every tracked `*.sh` path (NUL-safe, external sources enabled, empty inventory fails), yamllint |

### Satellites

Workflows outside the primary set.
Most are schedule- or dispatch-driven; `mooncake-image.yml` and `grafana-dashboards.yml` also run on every push and PR (each carries a required `gate:*` check, see [Required checks](#required-checks)) but are narrow, feature-specific contract tests rather than headline gates.

| File | Trigger | Purpose |
|------|---------|---------|
| `workflows/release.yml` | `workflow_dispatch` | Release stage 1: bump the version files on a `release/vX.Y.Z` branch, open the release PR, and dispatch the PR-gating CI workflows against that branch so its required checks report (pushes/PRs made with `GITHUB_TOKEN` never trigger `push:`/`pull_request:` runs; `workflow_dispatch` is the documented exception). Never writes to `main`, so it works under full branch protection. Uses the built-in `GITHUB_TOKEN` — no PAT required |
| `workflows/release-publish.yml` | `push`: `main` (paths: `VERSION`) + manual | Release stage 2: after the release PR squash-merges, locate the release commit (the newest commit on `main`'s first-parent history that changed `VERSION`, so a dispatch never tags whatever `main` points to by then), verify all three version mirrors agree there, create the annotated `vX.Y.Z` tag on it, and create the GitHub Release with auto-generated notes. Idempotent end to end (a partial failure is completed by re-dispatching, even after later merges), refuses to move an existing v-tag, and publishes only a release commit whose subject is `Release vX.Y.Z`: a stray VERSION edit is skipped on push and refused on dispatch, so it never becomes a release |
| `workflows/deps-scan.yml` | `cron: 0 9 1 * *` (monthly, UTC) + manual | Check pinned dependency versions, deterministic accelerator/NodePool/watch-list policy, and live EC2 accelerator-catalog drift; open or refresh one rolling issue when drift is found, then comment and close it after a complete clean scan with no skipped checks. The scan runs in a job holding only `contents: read` + `id-token: write` (the AWS OIDC role) and uses the runner's AWS CLI v2; the issue writes run in `deps-scan:drift-issue`, which holds only `issues: write`, checks nothing out, and acts on the scan job's outputs and uploaded report |
| `workflows/cve-scan.yml` | `cron: 0 9 * * 1` (Mondays, UTC) + manual | Re-run Trivy against current CVE databases over the source tree (`requirements-lock.txt` included) and every buildable image (the `security.yml` matrix, from the same layer cache and with the same flags); on the default branch the `cve-scan:report` job opens or refreshes one rolling `security, automated` issue with the findings table from `.github/scripts/cve_scan_report.py`, and closes it after a clean, complete run |
| `workflows/pages.yml` | `workflow_run` after **Unit Tests** completes on `main` | Publish the project site to GitHub Pages via `actions/deploy-pages`: build the Zensical orientation wiki (`wiki_source/` + `zensical.toml`, strict mode, via `scripts/build_wiki.py build`, which first stages the pages, `images/` and the generated API spec sheets into `build/wiki`) from the triggering run's commit at the site root, with the spec sheets at `/api/`; build FastAPI's Swagger UI console per service at `/swagger/` from `docs/openapi/*.json` with the locked `swagger-ui-dist` self-hosted (`diagrams/api_specs/generate.py --swagger-ui-dir`, zero third-party requests); download that run's `pytest-coverage` and `bash-coverage-report` artifacts and the `node-inference-streaming-proxy-coverage` artifact from the **Inference Streaming Proxy** run for the same commit; serve the three reports at `/python-coverage/`, `/bash-coverage/` and `/nodejs-coverage/` (with a redirect at the old `/coverage/`); and render the three shields.io badge JSONs at the site root with `scripts/render_coverage_badges.py` (so the README badges' percent-encoded URLs never change). Split out of `unit-tests.yml` so a GitHub Pages backend stall — or a wiki build failure — surfaces here instead of failing the test gate; the PR-side `lint:zensical:strict` job runs the identical build pre-merge. Two jobs, so no build-time code can publish: `pages:build` does all of the above with read-only permissions and no persisted checkout token and uploads the Pages artifact, and `pages:deploy`, the only job holding `pages: write` and `id-token: write`, checks nothing out and runs only `actions/deploy-pages` |
| `workflows/mooncake-image.yml` | `push`: `main`, PR, manual | Pull the upstream Mooncake vLLM image pinned as `vllm` in `gco/stacks/default_images.json` (read through `cli/images.py` `_DISAGGREGATED_DEFAULT_IMAGE`) and run `tests/test_mooncake_image_contract.py`: prefill-decode proxy health under the image's `python3`, `MooncakeStoreConfig` acceptance of the rendered store config, KV-connector name registration, the store worker taking each endpoint's `cache_prefix` verbatim, a tripwire on a new S3, cold or offload tier in `MooncakeStoreConfig` or vLLM's Mooncake modules (the deprecated cold tier and `--offload` rest on there being none), and that every vLLM POST path the inference proxy forwards (including the decision APIs `/v1/systemone` and `/v1/decisions`) is a route the image serves. Deliberately not Trivy/CVE-scanned — the image is upstream and unpatchable; version drift is surfaced by `deps-scan` |
| `workflows/pr-type-label.yml` | PR opened/edited/reopened/ready/synchronize (drafts included) | Sync the declared type-of-change checkbox to the corresponding release-note label, and add `live-validation-required` when the PR changes a deployed path, without using `pull_request_target` or interpolating untrusted body text into shell; fork PRs (and, for the deployed-path label, Dependabot PRs) are skipped |
| `workflows/grafana-dashboards.yml` | `push`: `main`, PR, manual | Resolve the Grafana image from the pinned kube-prometheus-stack chart, provision every curated dashboard ConfigMap into the real image, and require each uid to load without provisioning errors. Not paths-filtered at the workflow level: its gate is a required check, and a paths-filtered workflow never reports on a PR outside its paths, which blocks the merge instead of skipping the job. The provisioning job itself skips documentation-only PRs through the `changes` job ([Path filters](#path-filters)) |

### Required checks

Branch protection on `main` (the ruleset *main — required CI (no bypass)*, with "require branches to be up to date" on) requires exactly one status check per PR-triggered workflow — its `gate:*` job — rather than every job by name.
`pr-type-label.yml` is the one PR workflow without a gate: it is a labeler, not a merge gate, and cannot be one (it skips fork PRs, where a required check would never report, and its result follows the PR body, which `edited` changes without a new commit).

| Required check | Workflow | What has to pass |
|----------------|----------|------------------|
| `gate:floci-tests` | `workflows/floci-tests.yml` | the emulated-AWS integration layer and the live-validation E2E |
| `gate:grafana-dashboards` | `workflows/grafana-dashboards.yml` | every curated dashboard provisions into the pinned Grafana |
| `gate:inference-streaming-proxy` | `workflows/inference-streaming-proxy.yml` | the streaming Lambda's Node.js suite at its exact 100% floors |
| `gate:integration-tests` | `workflows/integration-tests.yml` | every image build, functional container test, CLI container leg, kind run and autopilot probe |
| `gate:lint` | `workflows/lint.yml` | every linter, type checker, the version-pin consistency check and the strict Zensical wiki build |
| `gate:mooncake-image` | `workflows/mooncake-image.yml` | the upstream Mooncake image contract |
| `gate:security` | `workflows/security.yml` | every scanner, including each discovered trivy image leg and both CodeQL languages |
| `gate:unit-tests` | `workflows/unit-tests.yml` | every pytest shard and the combined 100% floor, BATS, CLI smoke, the upgrade compatibility check, CDK synth, the cdk-nag run over every configuration, and the dependency-path jobs |

Each gate is the last job of its workflow.
It `needs` every other job in the file, is scheduled with `if: always() && (draft clause)`, and hands `toJSON(needs)` to `.github/scripts/verify_gate_needs.py`, which prints one row per needed job to the log and the step summary and refuses to pass unless every result is `success`.
A matrix job is covered by its one entry in `needs` — `needs.<job>.result` is the aggregate over every leg — so the discovered trivy image matrix, the pytest shards and the CLI container architectures are all gated without being named anywhere outside their workflow.

What this buys over requiring jobs individually:

- **Job changes never touch the ruleset.**
  Adding, renaming, re-sharding or matrix-expanding a job is a workflow edit; `tests/test_workflow_gate_contract.py` fails the PR until the gate's `needs` lists the new job, alphabetically.
- **A ruleset entry cannot rot.**
  Under per-job required checks, a name that drifted from its job (a renamed matrix leg, a mistyped context) was silently unsatisfiable: the PR sat at *Expected — Waiting for status to be reported* and nothing in the repository could detect it.
  Eight names derived from eight filenames leave nothing to drift.
- **Skips no longer pass.**
  GitHub treats a skipped required check as passing, so a job whose `if:` broke and skipped used to satisfy the ruleset.
  The gate demands `success` from every unconditional job.
  Only jobs whose `if:` is conditional beyond the draft clause may skip, and the only conditional shape allowed is a [path filter](#path-filters): the draft clause and `needs.changes.outputs.<category> == 'true'`.
  Each such job needs the matching allowance in the gate step, `--allow-skipped JOB=changes.<category>=false`, so it may skip only while the filter reported its category `false` — the filter's own verdict, not a broken condition.
  The contract test requires the allowance set to be exactly the conditional jobs and each allowance to match its job's condition, so a new conditional job has to be given its reason in the same review.
- **Cancellation fails closed.** `always()` runs the gate even when the run was cancelled, and a `cancelled` dependency is a failing gate — never a skipped check standing in for a pass.

Rules the contract test enforces around the gates:

- A gated workflow carries no `paths`/`paths-ignore` filter on `push` or `pull_request`: a filtered workflow does not run at all on a PR outside its paths, so its required gate would never report and the PR would be blocked rather than the job skipped (this is why `grafana-dashboards.yml` runs on every PR).
  Skipping work by path is done per job instead, through the `changes` job (see [Path filters](#path-filters)): the workflow still runs, and its gate still reports.
- No job in a gated workflow sets job-level `continue-on-error`, which would report `success` to `needs` after failing.
- `release.yml` dispatches exactly the gated workflows against the release branch, since a PR opened with `GITHUB_TOKEN` gets its checks only by `workflow_dispatch`.
- The table above lists exactly the gates, and the draft-gating contract's one exemption is the same file as this one's.

Adding a PR workflow therefore means: a `gate-<file>` job named `gate:<file>` as its last job, needing every other job, with the gate `if:`, checkout with `sparse-checkout: .github/scripts` and the verifier step;
the file in `release.yml`'s dispatch list; a row in the table above; the inventory in both `tests/test_workflow_gate_contract.py` and `tests/test_workflow_draft_pr_gating_contract.py`; and the new `gate:<file>` context added to the ruleset.
The ruleset edit is the one step outside the repository, and it happens once per workflow rather than once per job.

### Path filters

A pull request skips the jobs its change cannot affect.
GitHub's workflow-level `paths:` filter cannot do that here, because a filtered workflow does not run at all and its required gate never reports.
Each gated workflow that skips work instead starts with a `changes` job, which runs [`actions/classify-changes`](actions/README.md#classify-changes) once:
on a pull request it diffs the head commit against the base commit (`git diff --no-renames`, so a rename counts as a deletion plus an addition) and [`scripts/classify_changes.py`](scripts/classify_changes.py) sorts the paths into three categories.
A filtered job `needs: changes` and runs only while its category is `true`, and the gate excuses its skip only while the category is `false`.
Pushes to `main` and dispatched runs (the release PR's checks) get every category `true` without a diff, so every merge still gets a complete run, and so does a pull request whose diff names no path.

| Category | `false` when | While `false` |
|----------|--------------|---------------|
| `code` | every changed path is documentation: Markdown outside `lambda/` (a Lambda directory's README ships in its bundle), or a picture under `images/` | Unit Tests skips the four `unit:cdk:*` jobs, `unit:cli:smoke:windows` and `unit:cli:autopilot`; Integration Tests skips every job except `integration:helm:charts-valid`, `integration:mcp:server` and `integration:pytest:cross-module`; Floci Tests skips both suites; Mooncake Image Contract and Grafana Dashboards skip their one job; Security skips `security:discover:images` and the per-image Trivy matrix |
| `deps` | none of `pyproject.toml`, `requirements-lock.txt`, `.github/workflows/unit-tests.yml` changed | `unit:lockfile:freshness` and `unit:fresh-install` skip |
| `images` | no path that goes into an image, and none of the image scans' own configuration, changed | nothing skips; the Trivy scans report findings without failing |

Jobs that read documentation never skip, whatever the category:
pytest (READMEs and docs all over the tree), BATS (`test_runbooks.bats` runs the shell in `docs/RUNBOOKS.md`), `integration:helm:charts-valid` (lockstep checks against `docs/API.md` and `docs/DISTRIBUTED_TRAINING.md`), `integration:mcp:server` (the `docs://` resources), `integration:pytest:cross-module` (`README.md`), the linters, the wiki build and every secret scanner.
So does `unit:cli:upgrade-compat`, whose release-notes step reads `docs/UPGRADING.md`.
A documentation-only pull request therefore still runs about a hundred runner-minutes of checks; on the v9.4.0 timings it skips about 120 more.
When it is unclear whether a path can affect a job, leave the job unfiltered.

Three tests keep this honest.
`tests/test_classify_changes.py` covers the classifier and fails if a job filtered on `code` starts running one of the known documentation readers, or if a file an image build copies stops counting as an image input.
`tests/test_workflow_gate_contract.py` requires every conditional job to be a path filter on a category the classifier publishes, and its gate allowance to match.
`tests/test_workflow_draft_pr_gating_contract.py` still requires the draft clause in every filtered job's `if:`.

To filter another job, add `needs: changes` (or add `changes` to its `needs` list) and this `if:`:

```yaml
if: >-
  (github.event_name != 'pull_request' || github.event.pull_request.draft == false)
  && needs.changes.outputs.code == 'true'
```

then pass the category through the workflow's `changes` outputs if it is not there yet, and add `--allow-skipped <job-id>=changes.code=false` to the gate step, keeping that list sorted.

### Naming conventions

- **Display names:** colon-delimited `category:tool:test_name`, for example `unit:pytest:core`, `security:trivy:container-scan`, `lint:mypy:stacks`.
  The aggregators are `gate:<workflow file stem>`, for example `gate:unit-tests`, so the required-check name is derivable from the filename.
- **Job IDs:** hyphen-delimited (GitHub Actions requires `[A-Za-z0-9_-]`), for example `unit-pytest-core`, `security-trivy-container-scan`, `gate-unit-tests`.
- **Click target for every badge:** the workflow file on the Actions tab, not a per-job deep link.
  GitHub's per-job URL scheme is inconsistent; the Actions tab surfaces every job of a workflow in one view.

### Draft pull requests

Every job in a PR-triggered workflow is gated on `github.event.pull_request.draft == false`, so a draft PR starts nothing.
GitHub has no workflow-level `if:`, which is why the clause is repeated per job rather than declared once — and why one ungated job is enough to keep spending runner capacity.

Two details make that safe rather than lossy:

- `ready_for_review` is in every PR workflow's trigger `types`, so the full suite fires the moment a PR leaves draft. Without it a PR could reach a mergeable state having never run CI.
- Declaring `types` at all **replaces** the default `[opened, synchronize, reopened]`, so those three are restated explicitly.
  Dropping `synchronize` would silently stop CI on pushes to an open PR while opened/reopened kept working.

`unit:pytest:core` and every `gate:*` job compose the draft clause with their `always()` schedule.
That is the only permitted narrowing of a stable required check: a draft PR cannot merge, and marking it ready re-runs the workflow with the clause true, so every mergeable state still yields a real aggregate result instead of a skip standing in for a pass.

`pr-type-label.yml` is the one deliberate exemption — one short job, and the type label drives release-note grouping and review routing, both worth having correct while a PR is still a draft.
`tests/test_workflow_draft_pr_gating_contract.py` pins the gate, the trigger types, the concurrency defaults, and that exemption.

### Cross-cutting defaults

All CI workflows share the same safety defaults:

- `concurrency.group: ${{ github.workflow }}-${{ github.ref }}` with `cancel-in-progress: true` so rapid pushes on the same branch supersede in-flight runs.
  Explicitly **off** for the release pair, each in a repository-wide group of its own with `cancel-in-progress: false` (`release` for `release.yml`, `release-publish` for `release-publish.yml`), so runs of each stage serialize and a half-run release is never cancelled mid-flight.
  The groups are separate because GitHub keeps at most one pending run per group and a newer queued run cancels it even with `cancel-in-progress: false`: under one shared group, a Release dispatch made while stage 1 was running cancelled the publish queued behind it, and that merged version was never tagged.
  `pages.yml` is the other exception: it uses a dedicated `concurrency.group: pages` with `cancel-in-progress: false` so a real Pages deployment is never cancelled mid-flight.
  The scheduled scans (`cve-scan.yml`, `deps-scan.yml`) keep the standard per-ref group but also set `cancel-in-progress: false` — a scan in flight is never worth cancelling, and scoping the group by ref keeps two manual `workflow_dispatch` runs on different branches from serializing behind each other.
- `timeout-minutes` on every job, sized to the job: 2 min for path-filter and list jobs, 5 for the `gate:*` aggregators, 10 for lint,
  15–20 for unit, 20–30 for integration and image builds, 45 for the Floci release-validation e2e and 60 for the Kind examples smoke run.
  The rule of thumb is about twice a job's current worst case: enough that a slow runner never fails a healthy job, tight enough that a hung one is killed promptly.
- `permissions:` scoped narrowly.
  All CI workflows run with `contents: read`.
  `release.yml` grants `contents: write` (push the release branch), `pull-requests: write` (open the release PR; also requires the repository Actions setting "Allow GitHub Actions to create and approve pull requests"), and `actions: write` (dispatch the PR-gating workflows).
  `release-publish.yml` grants `contents: write` for the tag push and Release creation.
  `deps-scan.yml` keeps its two grants in separate jobs: the scan job adds `id-token: write` (the AWS OIDC role), and `deps-scan:drift-issue`, which runs no scan code, holds only `issues: write`.
  `pages.yml` splits its grant across two jobs: `pages:build` holds `contents: read` + `actions: read` (to pull the coverage artifacts from the triggering runs) and runs the whole build, and `pages:deploy`, which runs nothing but `actions/deploy-pages`, holds `pages: write` + `id-token: write` (to publish to Pages).
  `cve-scan.yml`'s `report` job holds `issues: write` (the rolling CVE issue), both `pr-type-label.yml` jobs hold `pull-requests: write` (to set labels), and the two CodeQL jobs in `security.yml` hold `security-events: write` (to upload their SARIF) + `actions: read`.
  `tests/test_supply_chain_integrity.py::test_ci_md_names_every_permission_beyond_contents_read` keeps this list complete.
- Temporary files on the work disk: the first step of every job that runs on an Ubuntu label is `Keep temporary files on the work disk`, which exports `TMPDIR=$RUNNER_TEMP` through `GITHUB_ENV`.
  The Ubuntu 26.04 runner image mounts `/tmp` as a tmpfs sized to half the machine's memory with a per-user quota of a few gigabytes ([actions/runner-images#14777](https://github.com/actions/runner-images/issues/14777));
  `unit:cdk:config-matrix` and three `unit:pytest:core` shards hit it (`Unknown system error -122`, `EDQUOT`) while the work disk had more than a hundred gigabytes free, and the kind image loader writes whole image archives to `TMPDIR`.
  The `runner` context is not available to `jobs.<id>.env`, so the export is a step; it is identical everywhere and sits before checkout so nothing can run ahead of it (the one job with a `defaults.run.working-directory`, which checkout creates, points this step at `${{ github.workspace }}`, which exists from the start).
  `gate:*` jobs are exempt (they are pinned to two steps and write nothing of size); macOS and Windows jobs do not get it.
  `tests/test_workflow_tmpdir_contract.py` enforces all of this.
- Caching: see [Caches](#caches) below.
- AWS-backed dependency discovery uses OIDC via `aws-actions/configure-aws-credentials` — never long-lived access keys.
  The monthly scan uses the role for EKS, RDS, EMR, Bedrock, EC2 accelerator-catalog and AWS PCS catalog reads (the public `aws-pcs-repo-*` buckets, the `/aws/service/pcs/ami` SSM tree and the sample AMIs); deterministic accelerator policy validation remains offline.

### Caches

Three kinds of cache restore run in these workflows: `actions/setup-python` with `cache: pip` and `cache-dependency-path: requirements-lock.txt` (~120 MB), `actions/setup-node`'s npm cache (~90 MB, keyed on the root `package-lock.json`), and the explicit `actions/cache` steps in which the mypy jobs keep `.mypy_cache/`.
Two rules, both pinned by `tests/test_supply_chain_integrity.py`:

- **Every restore is bounded.**
  Each workflow that restores any cache sets `SEGMENT_DOWNLOAD_TIMEOUT_MINS: "1"` in its workflow-level `env`, which `@actions/cache` (the library inside all three actions) reads as the time a segment download may take before the restore is abandoned and the job falls back to a fresh install.
  The default is ten minutes, and the library leaves that timer running after a download has already *failed*: the Node process cannot exit while a timer is pending, so a refused restore holds the action for the full ten minutes.
  That is what happened on 2026-10-30 when GitHub's cache storage answered `Egress is over the account limit` (an Azure Blob Storage throttle on GitHub's side, nothing a repository configures):
  the `setup-node` step reported the failure within 35 s, then sat idle for nine and a half minutes, and `unit:pytest:core (shard 2/4)` and `unit:cli:autopilot` were cancelled by their own `timeout-minutes` with no test having failed.
  One minute is far above a healthy restore, which moves ~120 MB in about a second, and far below every job timeout, so the worst case is now a minute of waiting plus a registry install.
  The workflow-level `env` reaches every action step, so there is one place to keep it per file.
- **The npm cache is restored only where a job installs from the lockfile.**
  `setup-node` v7 restores the npm cache by default because `package.json` names npm as the package manager, so a job that never runs `npm ci` or `npm install` still downloaded ~90 MB keyed on the root lockfile before doing anything; it was that implicit restore that stalled the two jobs above.
  Jobs that install from a lockfile say so with `cache: npm`; every other `setup-node` step sets `package-manager-cache: false`.
  Their remaining npm work (the pinned global `npm` itself, the agent CLIs the autopilot smoke installs, the inference-streaming Lambda's three packages) fetches faster than the restore it replaces.

### Gate thresholds

Every static gate fails at the lowest level that carries signal, and the tree
is clean at that level. The intent is a fence rather than a report: the first
push that adds a hard-coded secret, an unreachable branch, a naive `datetime`,
or a call to a deprecated API fails, instead of joining a backlog below some
threshold. When a finding is a genuine false positive the fix is an inline
annotation on the offending line that names the rule *and says why* — never a
wider threshold or a blanket ignore — so the exception is reviewed in the diff
where it lives.

| Gate | Fails on | False positive goes in | Configured in |
|------|----------|------------------------|---------------|
| ruff (`lint:ruff:python`) | every enabled rule, including `T10`/`PGH`/`YTT`/`PLE`/`LOG`/`EXE`/`PIE`/`RUF`/`PT`/`DTZ`, `PLW1510` (`subprocess.run` without `check=`), `PLW2901`; `RUF100` fails a `# noqa` that suppresses nothing | `# noqa: RULE  # why` on the line | `[tool.ruff.lint]` in `pyproject.toml` |
| mypy (`lint:mypy:*`) | `--strict` plus `warn_unreachable`: a branch the types say can never run is either dead code or a lying annotation | `# type: ignore[code]  # why`, and `warn_unused_ignores` removes it the day it stops being needed | `[tool.mypy]` in `pyproject.toml` |
| bandit (`security:bandit:sast`) | `--severity-level low` — every finding | `# nosec Bxxx  # why` on the line (the second `#` keeps bandit from reading the reason as test names); only the three blanket subprocess rules (`B404`/`B603`/`B607`) are skipped outright, with the reasoning next to them | `[tool.bandit]` in `pyproject.toml`, `security.yml` |
| npm audit (`security:npm-audit:all-packages`) | advisories of `moderate` severity and above in every owned graph | an exact, expiring entry in `.github/config/.npm-audit-ignore` (see [`check_npm_audit.py`](scripts/check_npm_audit.py)) | `FAIL_AT` in the checker, pinned to the workflow's `--audit-level` by a test |
| pip-audit (`security:pip-audit:deps`) | every advisory | an exact, expiring entry in `.github/config/.pip-audit-ignore` | [pip-audit-ignore validator](#pip-audit-ignore-validator) |
| yamllint (`lint:yamllint:yaml`) | `--strict`; booleans must be spelled `true` / `false` (YAML 1.1 parsers read `yes`/`on` as booleans, YAML 1.2 parsers as strings) | `# yamllint disable-line rule:<name>` | `.github/config/.yamllint.yml` |
| pytest (`unit:pytest:*`) | any `DeprecationWarning` / `PendingDeprecationWarning` raised during a test, an unregistered marker (`--strict-markers`), a misspelled config option (`--strict-config`), an `xfail` that passes (`xfail_strict`) | a narrow `filterwarnings` ignore matched on message *and* module, with a note on where upstream stands | `[tool.pytest.ini_options]` in `pyproject.toml` |
| coverage (`unit:pytest:core`) | any authored line or branch left unexecuted (`fail_under = 100`) | `# pragma: no cover` on the line, or an `omit` entry that `tests/test_coverage_omit_policy.py` accepts | `[tool.coverage.*]` in `pyproject.toml` |
| shell coverage (`unit:bats:shell`) | any line kcov counts in a tracked `*.sh` outside `tests/` left unrun, or a script missing from kcov's report | nowhere: restructure the script until kcov credits the line ([the shapes it cannot](../tests/BATS/README.md#coverage)) | [`bash_coverage.py`](scripts/bash_coverage.py) |
| checkov (`security:checkov:iac`) | every Kubernetes and Dockerfile check, no severity floor | `# checkov:skip=CKV_ID:why` in the manifest or Dockerfile | `.github/config/.checkov.yaml` |

Trivy (`--severity HIGH,CRITICAL`) and KICS (`--fail-on critical,high`) keep their
floors: their medium tiers are dominated by advisories in base-image packages
the images never exercise, and every image is rebuilt on a security epoch that
picks up the OS patches regardless (see the *Base-image security epochs* row
under [What it checks](#what-it-checks)).
KICS fails only on the severities `--fail-on` lists, and the flag replaces the `fail-on` list in `.github/config/.kics.yaml`, so both name `critical` and `high`; the job used to pass `--fail-on high`, which let a CRITICAL finding through.
KICS scans `cdk.out` and every tracked Dockerfile in place: the job lists them with `git ls-files` and passes them to `-p`, failing on a path that holds a comma or a newline, which `-p` and `GITHUB_ENV` cannot carry.
KICS v2.2 reads a file named `Dockerfile` or starting with `Dockerfile.` as a Dockerfile, so it scans `service_images/Dockerfile.service`, `Dockerfile.cli` and `Dockerfile.dashboard` by their own paths.
KICS v2.1 read only `Dockerfile` and `*.dockerfile` names (and `.ubi8`, `.debian` or extensionless files that start with `FROM`), so the job used to scan copies staged as `kics-dockerfiles/<path>.dockerfile`, and `cdk.out` holds only the container Lambdas' Dockerfiles.

Trivy's floor applies to a pull request only when the pull request changes an
image input: a Dockerfile or `.dockerignore`, a dependency manifest or lock
file, a file an image build copies (`gco/`, `cli/`, `service_images/`, the two
container Lambdas' directories), or the scan's own configuration
(`.trivyignore`, `security.yml`, the Trivy and image-build actions). A new
upstream CVE in a base image or a locked package used to fail whichever pull
request ran next, whatever it changed. Now `security:trivy:filesystem` and
`security:trivy:container-scan` gate with `--exit-code "$TRIVY_EXIT_CODE"`,
which is `0` on a pull request whose `changes` job reports `images=false` and
`1` everywhere else; in the `0` case a follow-up step turns the report's count
into a warning and a step-summary line. Pushes to `main`, dispatched runs (the
release PR's checks) and the weekly `cve-scan.yml` still fail on every finding,
and `cve-scan.yml` keeps its rolling issue. `tests/test_ci_trivy_scan_parity.py`
pins both halves.

### Action pinning

Every third-party action is pinned to a **40-character commit SHA** with its tag
kept as a trailing comment:

```yaml
- uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
```

A tag — even a patch tag like `v7.0.1` — is a mutable pointer. The action's
publisher, or anyone who takes over their account, can move it onto code that
reads this repository's secrets and the `GITHUB_TOKEN` of whichever job runs it,
retroactively and with no diff here. A commit SHA is the only ref that cannot be
repointed. The trailing comment is what keeps the pin maintainable: Dependabot
recognizes the `@<sha>  # <tag>` shape and rewrites both halves when it bumps an
action, so version drift stays visible in review instead of hiding inside forty
opaque characters.

Local composite refs (`uses: ./.github/actions/<name>`) are deliberately
unpinned — they resolve inside the checked-out commit, so they are already as
fixed as the workflow calling them.

Resolve a tag to its SHA with:

```bash
gh api repos/actions/checkout/commits/v7.0.1 --jq '.sha'
```

#### What CI enforces

The rules live in [`scripts/verify_action_pins.py`](scripts/verify_action_pins.py)
so the PR-time pytest contract and the CI job cannot disagree about what
"pinned" means. Three layers, over every workflow **and** every composite
action:

| Layer | Checks | Where it runs |
|---|---|---|
| Format | Ref is a 40-hex commit SHA; comment is an exact `vX.Y.Z` | `unit:pytest:core` + `lint:actions:pinning` |
| Agreement | Every reference to one action resolves to one commit and claims one version | same |
| Truth | The tag in the comment really points at the pinned SHA on GitHub | `lint:actions:pinning` only (needs network) |

The comment must be an exact three-part version. A bare `# v7` is
*unfalsifiable* — nobody, human or machine, can tell which release the hash is
supposed to be, so the truth layer would have nothing to check.

Agreement is keyed per **repository**, not per action path, because
`github/codeql-action/init` and `github/codeql-action/analyze` are one
repository at one commit; two SHAs there would mean two builds of the same
action in one pipeline.

Truth is what makes the comment more than a claim: `lint:actions:pinning`
resolves each `# vX.Y.Z` through `api.github.com/repos/{owner}/{repo}/commits/{tag}`
— the same endpoint the pins were generated from — and fails when the tag points
somewhere else. That catches a mistyped or copy-pasted comment *and* a tag the
publisher has since moved. One request per distinct action repository, authenticated
with `github.token`. A lookup that cannot be completed (rate limit, timeout,
deleted tag) is reported without failing the job: an api.github.com blip must
not block unrelated pull requests, or people learn to ignore the check.

One wrinkle worth knowing about: an organization can block the GitHub Actions
app, and then a workflow's `GITHUB_TOKEN` gets 403 on that org's *public*
repositories while an anonymous request to the same URL returns 200
(`aquasecurity/setup-trivy` behaves this way). A refused token therefore falls
back to an unauthenticated read, so the pin is really verified instead of
quietly landing in the tolerated "incomplete" bucket.

The contract also asserts [Dependabot](#dependabot) is configured to see these
pins, since a pin nothing bumps is a pin that rots.

Run it locally:

```bash
python .github/scripts/verify_action_pins.py                      # format + agreement
GH_TOKEN=$(gh auth token) \
  python .github/scripts/verify_action_pins.py --verify-upstream  # + resolve every tag
```

Because the finding is now structurally impossible, semgrep's
`github-actions-mutable-action-tag` suppression was removed from
`.github/config/semgrep-excluded-rules.txt`; that file is intentionally empty
([`config/README.md`](config/README.md#semgrep-excluded-rulestxt)).

### Single-source pins

Every version CI installs is declared in exactly one place; jobs read that place instead of carrying copies, so a bump edits one file. Where each pin lives:

| Pin | Single source | How jobs consume it | Reintroduction guard |
|-----|---------------|---------------------|----------------------|
| Python (all CI jobs) | `.python-version` at the repo root | `actions/setup-python` with `python-version-file: ".python-version"` on every job (same pattern as `.nvmrc` for Node) | `lint:pins:consistency` fails a literal `python-version` in a workflow or composite action, and a `.python-version` series other than `LAMBDA_PYTHON_RUNTIME`'s |
| Node / npm | `.nvmrc` / `packageManager` in `package.json` | `node-version-file` + `.github/scripts/use_pinned_npm.py` | `lint:pins:consistency` compares the Node.js major of `.nvmrc`, `LAMBDA_NODEJS_RUNTIME`, `Dockerfile.cli` and every `package.json` (and any literal `node-version`), and npm across every `packageManager` and `Dockerfile.cli` |
| Trivy | `version` input **default** of `.github/actions/install-trivy/action.yml` | callers pass no `version:` | deps-scan reads the default via `extract_install_trivy_pin`; a workflow-level `TRIVY_VERSION` no longer exists |
| kind binary + node image, Calico version + sha | workflow-level `env` block of `integration-tests.yml` (`KIND_VERSION`, `KIND_NODE_IMAGE` as `kindest/node:<tag>@sha256:<digest>`, the reference the kind release notes publish, `CALICO_VERSION`, `CALICO_SHA256`) | `.github/scripts/install_calico.py`, which the three Calico kind jobs run, reads `${CALICO_*}` from that env; `helm/kind-action` steps use `${{ env.* }}` | `test_repeated_workflow_pins_agree_across_jobs` requires the workflow-level declarations and rejects job-level shadows; `test_kind_examples_smoke_issues_the_shipped_internal_pki` requires the node image's digest; `extract_kind_pins` resolves the env references for the drift scan, which checks the digest against the tag and the tag against its minor's newest patch |
| Helm + kubectl (version and sha256) | the authenticated `RUN` lines of `lambda/helm-installer/Dockerfile` — the binaries production actually ships | a "Derive … pins" step runs `lib_dependency_scan.py helm-installer-pins` and loads its output into `GITHUB_ENV` (`integration-tests.yml` ×4, `grafana-dashboards.yml`, `deps-scan.yml`), and an `Install Helm` step after it downloads that release and checks its SHA-256 | `test_helm_and_kubectl_pins_live_only_in_the_installer_dockerfile` bans literal `HELM_*`/`KUBECTL_*` declarations in workflows; `lint:pins:consistency` reports a reintroduced copy too and cross-checks `Dockerfile.cli`'s kubectl |
| Python packages CI needs at runtime | `pyproject.toml` — jobs install the project, never a named distribution | `pip install -c requirements-lock.txt -e .` (base deps, e.g. PyYAML for the Grafana dashboard validator), `pip install -c requirements-lock.txt -e ".[extra]"`, or `pip install -r requirements-lock.txt` + `pip install -e . --no-deps` for the reproducibility-critical jobs. The lock is the constraints file for every project install, so no job resolves a transitive dependency against live PyPI; the two exceptions are `unit:fresh-install`, which proves a cold install resolves from `pyproject.toml` alone, and `deps-scan.yml`. `integration:docker:queue-processor` needs a real SQS wire API and installs nothing at all: it reuses the digest-pinned Floci service container that `floci-tests.yml` already runs | `test_workflows_never_pip_install_a_package_pyproject_declares` fails on any workflow step that pip-installs a distribution `pyproject.toml` declares — in any form, including a bare name or an interpolated version. This drifted for real: a `moto[server]==5.2.2` pin sat against a lock constraining 5.2.3, so pip refused to resolve at all; deriving the version would have fixed the symptom and kept the second copy, so the packages are not named. Targets that are not declared distributions stay legal (`pip==26.3`, `uv` through `use_pinned_uv.py`, `pip-audit==${PIP_AUDIT_VERSION}`, `cfn-lint==${CFN_LINT_VERSION}`, lock-derived `"$pin"`), and `deps-scan.yml` is exempt because resolving against *latest* is its purpose. `test_project_installs_are_constrained_by_the_lock` fails on any workflow or composite-action step that installs the project (`.` or `.[extra]`) without `-c requirements-lock.txt` or `--no-deps`, outside the `unit:fresh-install` exemption |
| Scanner and linter images (tag + digest) | one `<repository>:<tag>@sha256:<digest>` value per gate: the job-level `*_IMAGE` env of `security:trufflehog:secrets`, `security:gitleaks:secrets`, `security:checkov:iac` and `security:kics:iac` (`security.yml`) and of `lint:hadolint:dockerfile` and `lint:shellcheck:shell` (`lint.yml`); `security:semgrep:sast` names its job container as a literal, because the `env` context is not available to `jobs.<id>.container` | the `docker-pull-with-retry` pre-pull reads `${{ env.*_IMAGE }}` and the `docker run` reads `"$*_IMAGE"`. The digest keeps a re-pushed tag from changing what a gate runs, and so what it lets through, with no diff here | `test_gate_images_are_pinned_by_tag_and_digest` walks every job of both workflows (job container, services, pre-pulls and `docker run` operands) and fails on an image without a digest; `test_direct_docker_scanners_are_prepulled_with_retry` requires the one env source. The drift scan checks each digest against its tag and compares the tag against newer releases |
| uv | `ARG UV_VERSION` in `Dockerfile.cli`, the CLI container's pin, which the deps scan already tracks | `.github/scripts/use_pinned_uv.py` installs `uv==<pin>` and verifies `uv --version` in the three `integration:autopilot:*-boot` probes and `unit:mcp:install` | `test_ci_installs_uv_at_the_dockerfile_cli_pin` rejects a bare `pip install uv` in any workflow or composite action |
| Lambda Python base image (the runtime, its SDK and their versions) | the `FROM public.ecr.aws/lambda/python:<X.Y>` line of the two image Lambdas' Dockerfiles (`lambda/helm-installer/`, `lambda/tls-certificate-manager/`); the tag floats on purpose, and a digest added there is used everywhere below | both image builds, and `.github/scripts/verify_lambda_imports.py` (`integration:lambda:imports`), which reads the FROM lines, refuses them if they disagree or name another image, pulls that image once and imports every zipped handler in it, computing the SDK a handler may use (boto3 and the packages it requires, no extras) from the image's package metadata at run time, so no list of the runtime's packages is kept here | `test_image_lambdas_build_on_the_lambda_python_runtime` (`tests/test_ci_runtime_verifiers.py`) holds the FROM to `LAMBDA_PYTHON_RUNTIME` (digest optional) and `.python-version`; `test_every_image_lambda_is_imported_inside_its_built_image` requires every `DockerImageFunction` in `gco/stacks` to be imported inside its built image by its `integration:docker:*` job |
| Floci emulator image (tag + digest) | one `floci/floci:<tag>@sha256:<digest>` value, shared by every workflow that runs it | `services.floci.image` in `floci-tests.yml` (emulator-backed test layer) and `integration-tests.yml` (the queue-processor job's SQS endpoint), plus that workflow's `CI_SQS_EMULATOR_IMAGE` (cluster-e2e) and `CI_S3_EMULATOR_IMAGE` (cost-pipeline) job envs, which run the same emulator *inside* kind — as the consumer's SQS queue and as the cost monitor's report bucket respectively. GitHub does not expand `env` inside `services.*.image`, so the string is repeated and reconciled by test instead | `tests/test_pinned_floci_version.py` discovers every workflow referencing the image rather than naming them, requires all pins identical in both tag and digest, rejects any unpinned or off-pin reference, and holds `docs/FLOCI_TESTING.md`'s local-run tag to the same value |
| Claude Code/Codex/OpenCode pins, per-engine default Bedrock models, companion MCP registry | `cli/autopilot.py` / `gco.bedrock` (production modules) | `.github/scripts/autopilot_ci_contract.py` derives facts and centralizes assertions for `unit:cli:autopilot`, the CLI container step, and all three engines' boot probes | `tests/test_autopilot_ci_contract.py` holds the three-engine contract in lockstep with production |

Single-job pins (`KUBECONFORM_*`, `METRICS_SERVER_*`, `ACTIONLINT_*`, `PIP_AUDIT_VERSION`, `CFN_LINT_VERSION`) stay declared in the one job that installs them — there is no second copy to drift, and the declaration-next-to-download shape keeps the checksum-binding tests simple.

Some versions cannot have one source, because each copy is read by a tool that cannot read the others: ruff in `pyproject.toml`, the pre-commit hook and the `astral-sh/ruff-action` steps;
the mypy, yamllint and markdownlint-cli2 hooks' `rev:` against the package pin CI installs; the Node.js major and npm (rows above); `Dockerfile.cli`'s kubectl; boto3 and the other packages pinned centrally and again in a `lambda/*/requirements.txt`;
and the TLS sidecar's Python image (`ENDPOINT_TLS_PROXY_IMAGE`, from Amazon ECR Public's mirror), which the Slurm smoke Job's manifest pins again from Docker Hub.
For those, `lint:pins:consistency` runs `.github/scripts/check_version_pins.py` on every pull request and push.
It fails when any copies of one pin disagree, and also when a `*_VERSION`/`*_SHA256` env pin is declared twice with two values, when the kind steps or their node image digest disagree, when a `[build-system] requires` entry is not exact, when the TLS sidecar's image and its smoke-manifest copy differ in tag or digest, and when one image tag carries two `@sha256:` digests.
Each finding names the files and the value each holds; the script's docstring lists every copy it reads.
Run it locally with `python3 .github/scripts/check_version_pins.py` (it reads files only and needs PyYAML).
The monthly dependency scan reports the same rows under [Version consistency](#what-it-checks).

## Live release validation stays local

Live release validation is intentionally outside GitHub Actions.
No file under `workflows/` may invoke `scripts.live_release_validation`, upload its reports, or upload `checkpoint.json`; the offline guard contracts scan every YAML workflow for those regressions.
A developer runs the harness locally only after explicit authorization and posts a sanitized summary comment (run ID, exact SHA, overall status, per-action statuses) on the pull request; the full reports enumerate the validation account's ID, ARNs, and endpoint URLs and stay on the operator's machine.
Ordinary CI remains mocked/offline and never receives the checkpoint, which carries resumable destructive authority.

A full local run is normally required for changes to deployed CDK/CloudFormation lifecycle, deploy/destroy and retained-resource cleanup, IAM/networking/regional routing, EKS/Kubernetes wiring, or deployed service/Lambda integrations that cannot be established offline.
It is usually not required for isolated CLI behavior fully covered by fast mocked tests, CI/test-tooling-only changes, dependency bumps with no deployed runtime effect, docs/test-only changes, and behavior-preserving refactors.
These are risk-based defaults: a live-resource CLI change or a dependency bump that alters deployed behavior can still require a run.
Record the decision in the pull request and follow [`docs/LIVE_RELEASE_VALIDATION.md`](../docs/LIVE_RELEASE_VALIDATION.md) when required.

## Upgrade compatibility

`gco upgrade` runs in the previous release's process, which keeps its own modules in memory and reads each module it imports later from the new checkout.
A module of this commit that imports a name the previous release's modules lack therefore fails the upgrade in its stack cycle, after the regional stacks are destroyed, as upgrade validation from v9.4.0 did with `cannot import name 'project_cdk_json' from 'cli.config'`.
`unit:cli:upgrade-compat` in `unit-tests.yml` catches that on the pull request, offline and without deploying anything.

The job installs the CLI the way `unit:cli:smoke` does, then:

1. lists the remote's tags with `git ls-remote --tags --refs origin` and keeps the newest `vMAJOR.MINOR.PATCH`, because the checkout is shallow and has none;
2. fetches only that commit (`git fetch --depth 1 origin tag <tag>`) and checks it out in a worktree under `RUNNER_TEMP`;
3. checks the release notes against the release's pins ([below](#release-notes-name-every-deployed-pin));
4. runs `python -m scripts.upgrade_validation.compat --old-tree <worktree> --new-tree .`, which prints each problem with its file and line and exits 1 when there is one.

Both sides run under the job's interpreter and this commit's locked dependencies.
The check only has to import the release's CLI, which needs its dependencies to be importable rather than pinned to that release's versions, so a second environment built from the release's own `requirements-lock.txt` would add a resolver run to every pull request without changing the answer.
If a dependency change ever stops the release's CLI importing under this commit's lock, the job fails with that import error and exit status 2 rather than passing, and the job can then build the release's environment and pass it as `--old-python`.
The upgrade validation harness already runs the check with the base release's own venv before it deploys anything ([`docs/UPGRADE_VALIDATION.md`](../docs/UPGRADE_VALIDATION.md#upgrade-compatibility-check)).

On the push that publishes a release, the newest tag can be the pushed commit itself, and the check then compares the release with itself; the release's pull request has already compared it with the release before it.

The job is not path-filtered: a documentation-only pull request cannot change a module the upgrade loads, but it can change the release notes the job's next step reads.
The rule it enforces, and how to fix a report, are in [CONTRIBUTING.md](../CONTRIBUTING.md#code-the-previous-release-loads-during-an-upgrade).

### Release notes name every deployed pin

With the release's tree checked out, the job's next step holds [the release notes](../docs/UPGRADING.md#release-notes-for-running-deployments) to the pins a deployment runs: `python3 .github/scripts/check_release_note_pins.py --old-tree <worktree> --suggest`.
It reads the deployed pins of both trees with the dependency scan's extractors (`lib_dependency_scan.py`) and fails when a pin that changed is not named in the group of `docs/UPGRADING.md` that ships this commit: `### Unreleased`, or, on a release's pull request, where `scripts/bump_version.py` has renamed that group, the group named for `VERSION`.
A pin is deployed when an operator's running deployment changes with it:

| Pin | Read from |
|---|---|
| Helm chart versions | `lambda/helm-installer/charts.yaml` |
| EKS add-on builds, kube-proxy once for each Kubernetes minor | `EKS_ADDON_*` and `EKS_ADDON_KUBE_PROXY_BY_MINOR` in `gco/stacks/constants.py` |
| Container image tags, one pin per image across the files that name it | `gco/stacks/default_images.json`, the `image:` lines under `lambda/kubectl-applier-simple/manifests`, the chart values in `charts.yaml` and `SLURM_SIDECAR_IMAGE` in `gco/slurm_config.py` |
| Images pinned by tag and digest | `AWS_CLI_IMAGE` in `gco/services/inference_monitor_deployments.py`, the TLS sidecar's `ENDPOINT_TLS_PROXY_IMAGE` in `gco/services/inference_monitor_tls.py`, and the Crossplane `function-go-templating` package in `post-helm-crossplane.yaml` |
| The Slurm images' tag and the HyperPod health-monitoring agent | `SLURM_IMAGE_TAG` in `gco/slurm_config.py`, `HEALTH_MONITORING_AGENT_TAG` in `gco/hyperpod_config.py` |
| Engine and runtime versions | `AURORA_POSTGRES_VERSION`, `VALKEY_MAJOR_ENGINE_VERSION`, `EMR_SERVERLESS_RELEASE_LABEL`, `LAMBDA_PYTHON_RUNTIME` and `LAMBDA_NODEJS_RUNTIME` in `gco/stacks/constants.py` |
| The AWS PCS backend | the lifecycle scripts in `gco/stacks/pcs_cluster.py`, the default Slurm version (`PCS_DEFAULTS`) in `gco/pcs_config.py` and the node AMI families in `lambda/pcs-lookup/handler.py` |
| The defaults a new checkout deploys | `cdk.json`: `kubernetes_version`, the `context.bedrock` model ids and `context.vector_store.embedding_model_id` |

Left out, because a running deployment does not change with them or another record covers them:

- the Python packages of `requirements-lock.txt` and the npm packages of the Lambda graphs, which move the service images and Lambda packages GCO builds from the checkout on every deploy: the lock records each version, and a note describes an image where its behavior changes;
- the base images and tool versions of GCO's own Dockerfiles, rebuilt the same way;
- the CRD bundles the helm installer applies before a chart, which move with the chart's version;
- `Dockerfile.cli` and the `gco autopilot` pins, which run on the operator's machine, and the CI tooling;
- the manifests under `examples/` and `scripts/live_release_validation/`, which no deployment applies.

A changed or added pin counts as named when each new value appears in the group as a whole version, with or without a leading `v`: `2.21.2` is not named by `12.21.2`, `2.21.20` or `2.21.2-rc1`.
An image whose tag stayed and whose digest moved is named by the digest's first twelve hex digits (`sha256:0123456789ab`), a removed pin by its name, and the kube-proxy builds and the Valkey major only on a line that also says `kube-proxy` or `Valkey`.
A row of the group's `#### Component updates` table names a routine bump; a note of its own names one the operator must act on.
On a failure the step prints one line per pin, with its component, old and new value and file, and then, because it runs with `--suggest`, a Component updates row for each, whose last cell the author completes.
A line of the group that still holds that cell's placeholder (`TODO: say what the next deploy does`) fails the step as well.
Run the same command against a worktree of the newest release (`git worktree add --detach <dir> v<version>`) to see the rows before pushing.

The check reads the release's tree leniently, where a value it lacks is a pin added since, and this tree strictly: a file that is there but yields no value fails the step with exit status 2, so a refactor that moves a pin moves the check with it.
Status 2 also means this tree's `VERSION` is older than the release, a branch to update with `main` first, or that `VERSION` or the release notes cannot be read.
The step runs on documentation-only pull requests too, so a pull request that drops a pin from the notes fails itself rather than the next pull request after it.

## Composite actions

Shared logic used by multiple jobs. Invoked with `uses: ./.github/actions/<name>`.
[`actions/README.md`](actions/README.md) documents all ten (inputs, defaults,
and which jobs use each), and each action's directory has a short README of its
own; the one with the most moving parts is:

- **`actions/build-lambda-package`** — stages `lambda/kubectl-applier-simple-build/`, `lambda/helm-installer-build/`, the production-only `lambda/inference-streaming-proxy-build/` graph, and `lambda/capacity-supportability-build/` with the locked SDK that CDK synth, pytest, and KICS scans expect.
  Callers must configure Python 3.14 and Node.js from `.nvmrc`; the action installs and verifies the exact npm version from the Lambda `packageManager` pin before its locked install.
  Used by `unit:cdk:synth`, `unit:cdk:config-matrix`, `unit:cdk:nag-compliance`, `unit:cdk:partitions`, `unit:cdk:project-name-scoping`, `unit:pytest:core`, `security:kics:iac`, `floci:integration` and `floci:e2e:release-validate`.

## Sharded unit tests

The core pytest suite is split across parallel jobs. `unit:pytest:core (shard N/M)`
runs one slice; `unit:pytest:core` then combines every slice's coverage and
enforces the floor. Keeping the combining job's display name means an existing
required-status-check rule for `unit:pytest:core` still applies, and it still
means "the whole core suite passed and coverage is at or above the floor".

The split is computed at run time by
[`scripts/split_tests.py`](../scripts/split_tests.py), which asks pytest for the
test count of every file and greedily bin-packs files into equally weighted
shards. Nothing about the partition is checked in, so it cannot drift as tests
are added, renamed, or deleted.

**To change the shard count, edit `matrix.shard` in `unit-pytest-core-shard` and
nothing else.** Adding `11` to the list yields eleven shards: `--of` comes from
`strategy.job-total`, and the combining job discovers shard artifacts by glob, so
both adapt automatically. `tests/test_split_tests.py` fails if that contract is
broken — for instance if the shard total were hardcoded a second time, which
would keep splitting the suite by the old count while the newest shard's share
of the tests silently stopped running.

Two details worth knowing before editing these jobs:

- Each shard passes `--cov-fail-under=0`. This is load-bearing, not redundant:
  pytest-cov reads `fail_under` from `[tool.coverage.report]` and applies it even
  when `--cov-report=` suppresses all reports, so without it every shard fails
  for covering only its own slice.
- The combining job writes `coverage xml/json/html` *before* `coverage report`,
  each with `--fail-under=0`, so a coverage regression still publishes a report
  and the Pages badge input. The final `coverage report` applies the real floor
  and decides the job result.

The BATS suites are not sharded: `unit:bats:shell` runs `bats tests/BATS/` in
one job, under kcov (see [Shell coverage gate](#shell-coverage-gate)).

## Shell coverage gate

The shell that stays shell (`scripts/install-cli-container.sh`, the two client examples under `docs/client-examples/`, and the PCS and HyperPod node scripts under `gco/stacks/assets/`) is held to the floor the Python and Node.js code meet: every line [kcov](https://github.com/SimonKagstrom/kcov) counts, in every tracked `*.sh` outside `tests/`, must run under the BATS suites.
`unit:bats:shell` installs Ubuntu's `kcov` package and runs [`scripts/bash_coverage.py`](scripts/bash_coverage.py) twice:

1. `bash_coverage.py run coverage -- bats tests/BATS/` runs every suite under kcov, which writes its report to `coverage/kcov/`, and exits with bats' status.
2. `bash_coverage.py check coverage --report coverage/report` fails the job when a tracked script has a line kcov counts that never ran, naming the lines, or is missing from kcov's report, which is what a suite that runs only a copy of its script looks like.
   It copies kcov's HTML report to `coverage/report/` with a `summary.json`, and the job uploads `coverage/` as the `bash-coverage-report` artifact that `pages.yml` publishes at `/bash-coverage/` and renders the README's Bash badge from.

There is no exclusion list and no exclusion marker.
A new script is gated from its first commit, so it lands with a suite that runs it in place.

kcov's bash engine turns on `set -x` in every bash process and reads all of their traces from one stream.
Its reader takes a trace line with an odd number of unescaped apostrophes for a quoted string that continues, and skips lines until the count evens out; Bash traces a word holding both a line break and an apostrophe as `$'...\'...'`, which counts odd.
bats' own functions trace such words for any test whose output has both, so tracing the whole run dropped records of the scripts under test.
`run` therefore puts a filter in `BASH_ENV` that starts kcov's tracing only in a bash process whose `$0` is a tracked script.
The scripts themselves are written around the shapes kcov cannot credit (a statement spread over several lines, such a word in a variable); [`tests/BATS/README.md`](../tests/BATS/README.md#coverage) lists them and gives the container command that measures the suites locally the same way.

## CodeQL config

[`codeql/codeql-config.yml`](codeql/codeql-config.yml) is read by the Advanced Setup Python and JavaScript CodeQL jobs in [`workflows/security.yml`](workflows/security.yml), via the `config-file:` input on `github/codeql-action/init`.
It does three things:

- **Scopes the scan** to hand-authored Python and JavaScript runtime code (`gco/`, `cli/`, `gco_mcp/`, `lambda/`, `scripts/`).
  Generated output (`cdk.out/`, `lambda/*-build/`), virtualenvs, caches, tests, and the demo folder are excluded.
  The deployable `lambda/inference-streaming-proxy/index.mjs` remains in scope while its tests and staged build copy are excluded.
- **Pins the query pack** to `security-and-quality` so the additional maintainability queries still surface alongside the default security suite.
- **Filters two rules** that have been reviewed and classified as false positives against this codebase: `py/clear-text-logging-sensitive-data` (we log operational identifiers like ARNs and registry hostnames, not credential values) and `py/incomplete-url-substring-sanitization` (only ever hit by test-file assertions, not access-control code paths).
  Each exclusion carries an inline comment in the config naming the exact call sites and the reason — audit them when the codebase shape changes.

The scan runs as an Advanced Setup workflow rather than Default Setup so the filters and paths are pinned in git instead of hidden in repo Settings.
To swap back to Default Setup: remove the two `security:codeql:*` jobs from `workflows/security.yml` and re-enable Default Setup in repo Settings → Code security → CodeQL.
The config file has no effect under Default Setup.

## README badges

The README's badges sit on three rows, each in a fixed order that
`tests/test_integration.py` pins:

1. **Project links**: the wiki, the license and the latest release, in that order.
   They change rarely and answer where to read, under what terms, and which release is current.
2. **Workflow status**: `Integration Tests`, `Linting`, `Security` and `Unit Tests`, alphabetically, from GitHub's native `badge.svg` endpoint.
3. **Coverage**: average, Bash, Node.js and Python, alphabetically.

The badges:

- **The wiki badge** is a static shields.io badge (`docs: wiki`) linking to the Pages site root, where `pages.yml` serves the Zensical-built wiki.
- **The license badge** is a static shields.io badge (`license: MIT-0`) linking to the repository's `LICENSE` file by relative path.
  It is static rather than the API-backed `img.shields.io/github/license/<owner>/<repo>` form so it carries no owner/repo path for `scripts/migrate_fork.py` to rewrite and does not depend on GitHub's license detection on a fork; it only changes if the license does.
- **The latest-release badge** is rendered by shields.io from the GitHub Releases API (`img.shields.io/github/v/release/<owner>/<repo>?sort=semver&display_name=tag`) and links to `/releases/latest`.
  It shows the newest semver tag automatically, so nothing in the repo needs bumping when a release is published.
  `scripts/migrate_fork.py` rewrites its owner/repo path for forks (the `shields-release-badge-path` rule); on a fork with no published releases it renders `release: no releases` until the first one exists.
- **The four workflow-status badges** each link to their workflow's runs on `main`.
- **The four coverage badges** are rendered by shields.io from the endpoint JSON that `pages.yml` publishes at the Pages site root (`/average-coverage-badge.json`, `/bash-coverage-badge.json`, `/nodejs-coverage-badge.json`, `/python-coverage-badge.json`).
  `scripts/render_coverage_badges.py` generates each from the same run whose HTML report is served at `/bash-coverage/`, `/nodejs-coverage/` or `/python-coverage/`, and each badge links to its report.
  For every stack, badge, report and the exact 100% gate all describe one run: coverage.py's `totals.percent_covered` (statements and branches), the lines kcov counts in the shell scripts (from the gate's `summary.json`), and Node's lcov tracefile (lines and branches).
  The average badge is the unweighted mean of the other three, so each stack counts the same however many lines it has; it links to the wiki's [coverage gate](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/build-and-test/#the-coverage-gate) section, which links all three reports.
  Bright green at exactly 100%, red below it, so the badges add no second threshold; the average is green only when all three are.

Below the badges, the README's navigation links are alphabetical too.

### "repo or workflow not found" on fresh or private repositories

The four workflow-status badges at the top of the README come from GitHub's native `badge.svg` endpoint and render a placeholder image when the repo is unreachable.
The wiki and license badges (`img.shields.io/badge/...`) are static and always render; the four coverage badges (`img.shields.io/endpoint`) render whatever badge JSON the Pages site last published, so they need one successful `pages.yml` deploy before they show a number.

If a stale run ever shows a `img.shields.io/github/actions/workflow/status/...` URL rendering as **"repo or workflow not found"**, the usual cause is the repo being private (shields.io hits the public GitHub REST API and gets a 404).
Making the repo public resolves it; there's no code change needed.

## Issue & PR templates

- `ISSUE_TEMPLATE/bug_report.md` — structured bug report with environment, repro steps, expected vs. actual.
- `ISSUE_TEMPLATE/feature_request.md` — problem/solution/alternatives framing.
- `ISSUE_TEMPLATE/config.yml` — links out to the docs (TROUBLESHOOTING.md, QUICKSTART.md) so users who arrive here with a support question are routed there first.
- `pull_request_template.md` — summary, reviewer-facing type-of-change checkboxes, release-label guidance (generated notes are categorized by PR labels from `release.yml`), testing checklist.

## CODEOWNERS

[`CODEOWNERS`](CODEOWNERS) lists path-based review owners.
Reviews are requested automatically when matched paths change.
Make it mandatory by enabling "Require review from Code Owners" in branch protection.

## Dependabot

[`dependabot.yml`](dependabot.yml) covers **GitHub Actions, Docker, and both repository-owned npm graphs**, not Python.

Rationale: Python deps are pinned through `requirements-lock.txt` with `pip-compile` and reviewed intentionally; Dependabot would fight that workflow.
CVE-driven Python bumps are caught by the weekly `cve-scan` workflow (Trivy) and the monthly `deps-scan` workflow.

**Two batches, split by blast radius.**
Every `updates` entry joins one of two [multi-ecosystem groups](https://docs.github.com/en/code-security/dependabot/working-with-dependabot/configuring-multi-ecosystem-updates):

| Group | Schedule | Ecosystems | Merge rule |
|---|---|---|---|
| `ci-tooling` | Mondays 06:00 US Eastern | GitHub Actions and the root npm tooling graph (minus `aws-cdk`) | Merge on green; CI exercises everything in it |
| `runtime` | The 1st of each month, 06:00 US Eastern (the day `deps-scan` opens its issue) | The inference streaming Lambda's npm graph and every Docker base image | Labeled `live-validation-required`; fold it into the monthly dependency PR and its live release validation run instead of merging on green |

The AWS CDK CLI (`aws-cdk`) is held out of the weekly batch with an `ignore` entry: it synthesizes and deploys every stack, and its pin moves together with `Dockerfile.cli`'s `CDK_VERSION` in the monthly dependency PR.
The `runtime` entries also carry the label themselves, because entry labels reach the security updates Dependabot raises outside the schedule.
The ruleset on `main` requires a branch to be up to date before it merges, and every PR runs the full check suite, so separate PRs cost one sequential CI run each plus a rebase of every sibling; the batch costs one run.
Batching also makes lockstep updates atomic, which is why each ecosystem sits whole inside one group.
Two contracts reject a half-applied bump, so these could never pass CI as separate PRs:

- every reference to one action repository, which the [Action pinning](#action-pinning) agreement check requires to resolve to one commit (`github/codeql-action/init` and `/analyze` once arrived as #287/#284)
- the Python base image, which `tests/test_python_base_image_consistency.py` requires to be one tag across the root images (`Dockerfile.cli`, `Dockerfile.dashboard`) and the service Dockerfile (a bump used to arrive as one PR for `/` and another for `/service_images`)

The `@aws-sdk/*` clients version in lockstep too; as separate PRs each one invalidated the others' `package-lock.json`.

Each entry keeps a 7-day `cooldown`, so a release is at least a week old before it joins the batch.

Because `main` only merges up-to-date branches, bring the batch current by commenting `@dependabot rebase` rather than clicking **Update branch**: any commit Dependabot did not author stops it from maintaining the PR, and recovering takes `@dependabot recreate`.
When one update breaks the batch, either push the fix onto the Dependabot branch (accepting that you now keep the branch current yourself), or hold the update back with an `ignore` entry in `dependabot.yml`; Dependabot re-runs as soon as that file changes on `main`.
Prefer the `ignore` entry to the `@dependabot ignore …` comment command: the command closes the PR and stores the rule outside the repository, where reviewers cannot see it.

Security updates do not wait for the weekly schedule: Dependabot raises them as soon as an alert fires.
The repository's **Grouped security updates** setting (**Settings > Advanced Security**, enabled upstream) batches them into one pull request per ecosystem across every directory, instead of one per vulnerable package.
It is the only grouping that reaches Python: `dependabot.yml` can group security updates only for the ecosystems it lists, and it lists no pip entry on purpose, so security updates are the only Dependabot pull requests that touch `requirements-lock.txt` and the Lambda `requirements.txt` files.
The setting does not live in any file, so a fork has to enable it, along with Dependabot version updates; see [Repository settings that do not live in files](../docs/FORKING.md#repository-settings-that-do-not-live-in-files).

Ecosystems tracked:

- GitHub Actions, in one entry with `directories: ["/", "/.github/actions/*"]`.
  The glob is not redundant — for this ecosystem `/` scans `.github/workflows` and an `action.yml` at the *repository root* only, so without it the third-party refs inside `.github/actions/*/action.yml` would never be bumped.
  Only the plural `directories` key supports the `*` wildcard.
  Since every ref is a commit SHA ([Action pinning](#action-pinning)), this is what keeps the pins current rather than frozen; `tests/test_workflow_security_contract.py` fails if a composite action pins something Dependabot cannot see.
- npm root tooling (`/`) and the deployable streaming Lambda (`/lambda/inference-streaming-proxy`), one entry each, because `check_npm_package_management` in `scripts/lib_dependency_scan.py` matches a singular npm `directory:` entry to every repository-owned `package.json`
- Docker (`Dockerfile.cli` and `Dockerfile.dashboard` at repo root, `service_images/`, `lambda/helm-installer/`, `lambda/tls-certificate-manager/`).
  The Python bases take patch releases only: an `ignore` rule holds back minor and major bumps of `python` and `lambda/python`, because a new Python series moves `.python-version`, `requires-python`, `LAMBDA_PYTHON_RUNTIME`, and every image together and is made deliberately from the `deps-scan` report.
  Without it Dependabot also proposes the next series' betas and release candidates

Dependabot also supports a `pre-commit` ecosystem, which is deliberately left out: the `ruff`, `mypy`, and `yamllint` hooks in `.pre-commit-config.yaml` stay in lockstep with their pins in `requirements-lock.txt`, which Dependabot does not manage, so bumping a hook alone would split local and CI lint.
The monthly `deps-scan` report covers hook drift instead.

## Helper scripts

Every file under `scripts/` is inventoried in
[`scripts/README.md`](scripts/README.md) (a test fails when a script is added
without a row). The ones the workflows lean on most:

- **`scripts/use_pinned_npm.py`** — installs (when necessary) and verifies the exact npm release declared by a supplied `package.json` `packageManager` field.
  Every CI path that invokes npm calls this helper first; the Lambda packaging composite also enforces it internally.
- **`scripts/dependency_scan.py`** — backs the `deps-scan` workflow and `gco deps scan`. See [below](#dependency-scan-script) for the full reference.
- **`scripts/check_pip_audit_ignore.py`** — backs the `security:pip-audit:deps` job. See [below](#pip-audit-ignore-validator) for the full reference.
- **`scripts/verify_action_pins.py`** — cross-checks every `uses:` SHA against its `# vX.Y.Z` comment. See [Action pinning](#action-pinning).
- **`scripts/check_version_pins.py`** — backs `lint:pins:consistency` and the scan's Version consistency section: every copy of a version pin agrees. See [Single-source pins](#single-source-pins).

### Dependency-scan script

`scripts/dependency_scan.py` is the engine behind the monthly `deps-scan` workflow, built from the helpers in `scripts/lib_dependency_scan.py`.
It detects drift across every dependency surface the project controls and, when run from CI, writes a Markdown report.
The workflow opens or refreshes one rolling issue while drift exists, then posts a dated resolution comment and closes that issue only when a later scan reports both no drift and no explicitly skipped checks.
Rows a deliberate hold covers are not drift, so the issue closes once a complete scan finds only held rows: the workflow's open and close steps key on `has_drift` and `scan_complete` alone.
The script's `scan_complete` output prevents missing AWS credentials or another recorded skip from being mistaken for a clean result.

#### What it checks

| Surface | Source | Notes |
|---------|--------|-------|
| Python packages | `pip list --outdated` against an editable install of the current repo with **every** `[project.optional-dependencies]` group enabled (groups enumerated by `extract_python_extras` in `lib_dependency_scan.py`), filtered to packages we pin *directly* in `pyproject.toml` | Transitive-only drift is excluded because those versions are controlled by upstream pins (`jsii`, `aws-cdk-lib`, `botocore`, `fastmcp`, …) and bumping them ourselves either no-ops or breaks the resolver. The filter is driven by `extract_direct_python_deps` in `lib_dependency_scan.py`. Installing all extras closes the gap where pins living *only* in an optional group (`aws-cdk-lib` in `cdk`, `playwright` in `diagrams`, …) were invisible to `pip list --outdated` and so never reached the report. The proposal is the newest release at least `DEPS_SCAN_COOLDOWN_DAYS` (7, Dependabot's `cooldown` `default-days`) old that no hold covers, dated by its first file's PEP 700 `upload-time` on PyPI's JSON Simple API page (read once per scan and shared with the deprecation check); a newer release still inside the cooldown is named beside it (`newest`, `newest_age_days`), and a pin whose newer releases are all younger is **cooling down**: listed in the report's Cooling Down table and the record's `cooling_down`, not counted as drift. A page that cannot be read or dates no newer release is an incomplete lookup, and pip's newest is then proposed unchecked |
| npm packages | Exact direct pins (`dependencies` + `devDependencies`) in every repository-owned `package.json`, enumerated by `list_npm_package_dirs` and parsed by `extract_npm_direct_pins` in `lib_dependency_scan.py` | Public registry, no AWS creds. Compares each pin against the package's `latest` dist-tag — the npm analogue of the Python-packages surface. Closes the gap where `aws-cdk` and `markdownlint-cli2` drift only surfaced indirectly (Dockerfile ARG, pre-commit rev) and the inference-streaming-proxy's `@aws-sdk` clients surfaced nowhere. Transitives are excluded; lockfiles own those. For a pin behind `latest`, the package's full npm document (compressed) dates each version through its `time` map, and the proposal is the newest final, undeprecated release at least `DEPS_SCAN_COOLDOWN_DAYS` old that no hold covers, with the same cooling-down and incomplete rules as the Python row. The row's first field is the package, then the graph |
| Node/npm package management | Every repository-owned `package.json`, its adjacent lockfile, and `.github/dependabot.yml` | Requires exact direct pins, `packageManager`, a committed lockfile, and a matching Dependabot npm directory; `security:npm-audit:all-packages` runs the same check on every pull request. Node/npm/CDK agreement with `.nvmrc`, `Dockerfile.cli`, and `gco/stacks/constants.py` is the Version consistency row's. |
| Docker image tags | `image: …:<tag>` references in `.github/workflows/*.yml`, `lambda/kubectl-applier-simple/manifests/`, `examples/`, `scripts/live_release_validation/manifests/`, and `lambda/helm-installer/charts.yaml`; every `<repository>:<tag>@sha256:<digest>` reference in `.github/workflows/*.yml` (the scanner and linter images, the Floci emulator); the default images pinned in `gco/stacks/default_images.json` (the vLLM, SGLang and Triton serving images, the vLLM one also the Mooncake default, the example Jobs' base images, and the PyTorch, Ray and MariaDB images); the model-sync `AWS_CLI_IMAGE` in `gco/services/inference_monitor_deployments.py`; and the TLS sidecar's `ENDPOINT_TLS_PROXY_IMAGE` in `gco/services/inference_monitor_tls.py` | Queries the image's own registry via `skopeo` (with retries); any first path component containing a dot/port is honored as the registry, so new registries need no scanner change. Comparison is **same-variant**: a pin is compared only against tags sharing its exact suffix (`24.01-py3` against `-py3` tags, `3.14.6-slim` against `-slim`, bare semver against bare semver) — moving variants (another CUDA line or base distro) is a human decision, not drift (`newer_same_variant_tag` in `lib_dependency_scan.py`). Each row also names the newest tag in the pin's own major.minor line and variant (**Newest in its line**, `latest_in_line` in the findings), so a held line still shows the patch it can take: `python:3.14.9-slim` offers `3.14.10-slim` beside `3.15.2-slim`, and MariaDB's long-term `11.8.9` offers `11.8.10` beside `13.1.2`. The Mooncake image is a Python constant — not a Dockerfile `FROM` or a manifest — so Dependabot doesn't see it; surfacing its drift here is the cue to validate and bump the pin (the `mooncake-image` workflow re-runs the image contract tests against the new tag). The AWS CLI and TLS sidecar images are additionally bound to their readable tags by hashing the raw multi-architecture registry manifest and comparing it with the committed digest, on the registry their pods pull from (the sidecar's is Amazon ECR Public's mirror of the Docker Official Images). The Crossplane `function-go-templating` package in `post-helm-crossplane.yaml`, pinned by tag and image-index digest, gets the same digest check. It stays out of the tag sweep, because its release drift is the CI tooling row's GitHub release check. Every digest-pinned workflow image other than the kind node image (which the CI tooling row covers) gets the digest check too, and its tag joins the sweep: the workflow sweep otherwise reads only `image:` keys and bare names such as `alpine:<tag>` in run steps, so the tags of the six scanners and linters started with `docker run` were never compared. |
| Helm charts | `lambda/helm-installer/charts.yaml` | Uses `helm show chart` for OCI charts and `helm search repo` for traditional repos |
| Deprecated packages | Every pin of `requirements-lock.txt` with what pulls it in (`locked_python_pins`, from pip-compile's `# via` comments), every registry package each owned `package-lock.json` installs (`locked_npm_packages`), and every chart the Helm section found a newest version of | Public endpoints, no AWS creds. Reads each locked project's page of PyPI's JSON Simple API (PEP 691, compressed) for its project status (PEP 792: `archived`, `deprecated` or `quarantined`) and whether every file of the pinned release is yanked (PEP 592); npm's document of each locked version for its deprecation message, once per name and version across the graphs; and `helm show chart <chart> --version <newest>` for `deprecated: true`. Transitive packages are included and named with their parents (`via ...`, or `transitive`), so a row says what to bump. A quarantined or yanked pin makes the surface act soon. A lookup that fails is an incomplete lookup, never a clean answer |
| EKS add-ons | `addon_name`/`addon_version` pairs extracted from `gco/stacks/constants.py` | Requires AWS credentials (via OIDC). The script pre-flights `sts get-caller-identity`; without valid creds the add-on section is explicitly **skipped** and the report notes why — everything else still runs. Each build is looked up in every Region of `EKS_ADDON_REGIONS` (us-east-1, us-east-2, us-west-2, eu-west-1 and ap-northeast-1; `describe-addon-versions --region <r>`, the list form), because EKS publishes a new build Region by Region, us-east-1 first, and `CreateAddon` fails in a Region that lacks the pin: the row offers the newest build all five list, its **Note** names a newer build only some list so far, and a pin some Region does not list is drift towards a build they all do. A Region whose read fails names itself in the skip |
| Accelerator catalog and Karpenter NodePools | `gco/config/accelerator_catalog.json` (also the offline fallback `cli/nodepools.py` taints reservation NodePools from), NodePool manifests `40`–`46`, `cdk.json` `historical.watch_instance_types`, the `ConfigLoader` fallback, and the `INSTANCE_POOLS` Spot Placement Score pools | Always runs deterministic offline policy validation: rejects deprecated/end-of-life scheduling, reports newer unreferenced generations with exact NodePool guidance, requires both watch lists to equal the catalog, and holds every pool to three-plus watched members with an explicit pooled-or-unpooled decision per watched type. With OIDC, sequential paginated EC2 discovery compares the catalog with all NVIDIA GPU/AWS Neuron types across enabled commercial Regions |
| EKS Kubernetes version | `kubernetes_version` in `cdk.json`; every entry of `EKS_ADDON_KUBE_PROXY_BY_MINOR` in `gco/stacks/constants.py` (`extract_kube_proxy_pins`); the newest minor SageMaker HyperPod publishes a node AMI for (`newest_hyperpod_eks_minor`, the public `/aws/service/sagemaker-hyperpod/ami/x86_64` SSM tree), capped by `HYPERPOD_CREATE_CLUSTER_NEWEST_K8S` in `cli/hyperpod_preflight.py` (the tree can list a minor before HyperPod's `CreateCluster` accepts it; the Version Consistency surface reports a tree past the pin) | Requires AWS credentials (via OIDC): `eks:DescribeClusterVersions`, `eks:DescribeAddonVersions`, `ssm:GetParametersByPath`. Compares the cdk.json minor against the newest minor still in EKS **standard support** (`eks describe-cluster-versions`) and reports the standard-support end date so upgrade urgency is visible. kube-proxy is published per EKS minor, and a Region with HyperPod on runs the newest minor HyperPod supports rather than cdk.json's, so the same section compares every *other* pinned minor's build against `eks describe-addon-versions --kubernetes-version <minor>` in every checked Region, as the EKS add-ons row does (the cdk.json minor's build is that row's), reports an entry whose minor left standard support as one to retire, and reports the newest HyperPod minor as missing when it has no entry — the build to add is in the row. While that minor trails cdk.json's, the single `vpc-cni` and `coredns` pins (`EKS_ADDON_VPC_CNI`, `EKS_ADDON_COREDNS`) are also looked up in the list of builds EKS publishes for it (`describe-addon-versions --kubernetes-version <minor> --query 'addons[0].addonVersions[].addonVersion'`): EKS does not publish every build for every minor, and a pin cdk.json's minor offers but the HyperPod minor does not would fail `CreateAddon` mid-deploy on a HyperPod Region, so such a pin is a row naming that minor's newest build (availability only; the pins' drift stays the EKS add-ons row's). A tree that cannot be read, or a build list that cannot be read, is an incomplete lookup, not a verdict. See [Maintenance](../docs/MAINTENANCE.md#upgrading-the-eks-kubernetes-version) for the upgrade steps |
| Aurora PostgreSQL engine | `AURORA_POSTGRES_VERSION` from `gco/stacks/constants.py` (a plain version string applied via `AuroraPostgresEngineVersion.of()`, so a bump never waits for an aws-cdk-lib enum release) | Requires AWS credentials (via OIDC). Queries `rds describe-db-engine-versions` for the minor releases of the same major line and proposes the newest one the toolchain accepts: cfn-lint at `CFN_LINT_VERSION` (`unit-tests.yml`), whose E3690 reads `src/cfnlint/data/schemas/extensions/aws_rds_dbcluster/engine_version.json` (read at the release tag on raw.githubusercontent.com, `cfn_lint_engine_versions`), and the template validation of the locked aws-cdk-lib, `CloudFormation-Validate::E9006`, whose list the scan reads from the `@aws/cloudformation-validate` module in the installed release's jsii tarball (`cdk_validator_engine_versions`; the release `python3` has must be the one `requirements-lock.txt` pins). A newer minor only RDS lists is held by the toolchain: it goes to **Held Updates** with what blocks it, the first of cfn-lint's five newest releases that lists it (`cfn_lint_release_tags`, one `api.github.com` read) or "no cfn-lint release lists it yet", and the blocking aws-cdk-lib, and it is not drift. A list that cannot be read is an incomplete lookup, and the row says it was not checked |
| ElastiCache Valkey engine | `VALKEY_MAJOR_ENGINE_VERSION` from `gco/stacks/constants.py` (read without importing the module by `extract_valkey_major_version`; a whole major such as `9`, the only form `AWS::ElastiCache::ServerlessCache` accepts) | Requires AWS credentials (via OIDC): `elasticache:DescribeCacheEngineVersions`. Lists the Valkey engine versions ElastiCache offers (`elasticache describe-cache-engine-versions --engine valkey`) and reports a newer major than the pin (`newest_valkey_major`). A new minor release is never drift, because a serverless cache applies minor releases itself |
| Dashboard Region coordinates | The keys of `REGION_COORDINATES` in `cli/dashboard/regions.py`, the hand-written (latitude, longitude) table the dashboard's Fleet map draws Regions from (read with `ast` by `extract_region_coordinate_codes`, never by importing the module) | Requires AWS credentials (via OIDC): `ssm:GetParametersByPath`, the action the HyperPod and PCS AMI checks already use. Reads the public Region list `/aws/service/global-infrastructure/regions` (`list_aws_region_codes`; one parameter per Region across every partition, present from a Region's launch day and ahead of the botocore endpoint data the dashboard labels Regions from) and compares the two sets both ways. A public Region without an entry is drift, reported with AWS's long name and ISO geolocation from the Region's own leaves (`aws_region_details`) so the metro can be placed; an entry the public list lacks is drift too (a typo, or a Region that is gone). A Region whose leaves cannot be read is still reported, placed as `unknown` |
| EMR Serverless | `EMR_SERVERLESS_RELEASE_LABEL` from `gco/stacks/constants.py` | Requires AWS credentials (via OIDC). Lists release labels (`emr list-release-labels`, following every `NextToken` page, since the CLI does not paginate it and the API pages at 100) and reports a newer GA release in the pinned major line, or a new major line when one exists. Both label families count: the classic `emr-N.x.y` line and the AWS runtime for Apache Spark line, `emr-spark-N.x.y`, which the service lists on the last page and which is the current major (`emr-spark-8.2.0`); ranking is by version across both, so `emr-spark-8.x` is reported as the new major for an `emr-7.x` pin. Preview, beta and rc labels never qualify |
| Bedrock default models | `context.bedrock.mission_default_model_id` (Mission sampling), `context.bedrock.capacity_advisor_default_model_id` (capacity advisor), `context.bedrock.claude_code_default_model_id` (`gco autopilot`'s Claude Code session model), `context.bedrock.codex_default_model_id` (its Codex session model), `context.bedrock.opencode_default_model_id` (its OpenCode session model), and `context.bedrock.embedding_model_id` (Mission memory's text-embedding model) from `cdk.json`, each resolved through `gco.bedrock`; plus `context.vector_store.embedding_model_id` (the workload RAG corpus's independent embedding model) | Requires AWS credentials (via OIDC). The generation keys compare against system-defined inference profiles (`bedrock list-inference-profiles`); the embedding keys compare against `bedrock list-foundation-models --by-output-modality EMBEDDING` (both pinned to us-east-1). Drift is reported per key only within the *same model family*; a single-letter generation marker (Kimi `k3`) folds like a numeric generation, so `kimi-k4` is drift against the OpenCode default rather than a separate family. Each key's foundation model (an inference profile's base model: `global.anthropic.claude-opus-5-6` is read as `anthropic.claude-opus-5-6`) is also read with `bedrock get-foundation-model`: one Bedrock lists as `LEGACY` is an act-soon row with the legacy, public extended access and end-of-life dates Bedrock gives and the action to move the default, one past its end of life (Bedrock answers that the model "has reached the end of its life") an act-soon row to move it now, and a lookup that fails is incomplete. Dependabot does not inspect these deployment configuration values |
| PCS Slurm versions | `PCS_SUPPORTED_SLURM_VERSIONS` and `PCS_DEFAULTS["managed"]["slurm_version"]` in `gco/pcs_config.py` (read without importing the module, via `extract_python_literal_constant`) | Public endpoint, no AWS creds. Reads the supported and unsupported version tables of the [PCS User Guide](https://docs.aws.amazon.com/pcs/latest/userguide/slurm-versions.html) (`fetch_pcs_slurm_versions`; the service model's own "Valid Values" prose lags it and there is no API). Reports a supported version the tuple lacks (add it once a cluster on it serves the slurmrestd OpenAPI plugin version GCO addresses; one whose EOL is past or within `PCS_SLURM_EOL_WARN_DAYS` is only named in the job log, since adding it costs a live validation for a version PCS is about to stop creating clusters with), a listed version PCS has retired (remove it, move the default), and the default within `PCS_SLURM_EOL_WARN_DAYS` (180) of its EOL — after EOL, PCS creates no clusters with that version. Urgency **act soon** |
| PCS lifecycle scripts and AMIs | `PCS_MOUNT_EFS_SCRIPT`, `PCS_MOUNT_FSX_SCRIPT`, `PCS_CLOUDWATCH_LOGS_SCRIPT` in `gco/stacks/pcs_cluster.py` (immutable `<name>-vX.Y.Z.sh` objects); `DLAMI_SSM_PARAMETER` and `SAMPLE_NAME_PATTERN` in `lambda/pcs-lookup/handler.py` (the PCS-ready DLAMI base and the sample AMI's OS base) | Requires AWS credentials (via OIDC): `s3:ListBucket` on the public `aws-pcs-repo-*` buckets (anonymous listing is refused), `ssm:GetParametersByPath` on the public `/aws/service/pcs/ami` tree and `ec2:DescribeImages` for `aws-pcs-sample_ami-*`. Lists the scripts under `aws-pcs-node-lifecycle-scripts/` in us-east-1 and, like EMR, reports a newer version in the pinned major line or a new major (`-v1-latest` aliases never qualify: the pin is immutable on purpose); reports a newer release of each AMI family's OS line (`dlami-base-ubuntu2604`, `al2025`), never another OS |
| HyperPod health-monitoring agent | The `DaemonSet`s in `lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml` (`extract_hma_daemonsets`), which select HyperPod nodes by GCO's `gco.aws/accelerator` label, not by instance-type lists; the accelerator `families` of `gco/config/accelerator_catalog.json` that label is valued from (`extract_hma_catalog_families`, read as JSON by path); `HEALTH_MONITORING_AGENT_TAG` and `HEALTH_MONITORING_AGENT_ACCOUNTS` in `gco/hyperpod_config.py` (`extract_python_string_constant`, `extract_hma_region_accounts`) | Public raw files, no AWS creds and no GitHub API quota: the HyperPod team's chart in [aws/sagemaker-hyperpod-cli](https://github.com/aws/sagemaker-hyperpod-cli) (`helm_chart/HyperPodHelmChart/charts/health-monitoring-agent`), which GCO's manifest copies because the repository publishes no chart index. Reads the instance types upstream's NVIDIA and Neuron DaemonSets select (`hma_instance_types`, a text scan of the Helm template that follows its `toYaml .Values.<list>` lines into the chart's `values.yaml`: `nvidiaInstanceTypes`, `neuronInstanceTypes`) and reports each listed type whose family the catalog lacks (add the family) or gives the other accelerator, since a HyperPod node of that type would run another agent than upstream's; a catalog family upstream lists no type of, and the order of a list, are not drift. Also compares the DaemonSets the chart runs with the copy's (`hma_daemonsets`: one the copy lacks, or one upstream dropped); the chart's default image tag (`_helpers.tpl`) against the pin; and the readme's "Supported Regions and their ECR URIs" list against the Region map (a new Region, a dropped one, or an account that moved). A changed chart layout or an unreachable file is a named skip, never a verdict |
| Dockerfile.cli pins | `ARG` pins in `Dockerfile.cli` (Node LTS major, npm, CDK CLI, kubectl, AWS CLI v2, Docker CLI, Buildx, uv) | Public endpoints, no AWS creds. Each ARG resolves against its own upstream (`nodejs/Release`, the npm/CDK registries, `dl.k8s.io`, `aws/aws-cli` tags, `moby/moby`, `docker/buildx`, `astral-sh/uv`). `NODE_VERSION` is compared with the newest release of the newest active LTS major and also reports the pinned major's own newest release (**Newest in its line**, `latest_in_line`), so a major held back still shows its patch. kubectl already resolves within the `cdk.json` minor; the other pins compare against their single latest release, since nothing holds them on a line |
| GCO Autopilot pins | `CLAUDE_CODE_VERSION`, `CODEX_VERSION`, `OPENCODE_VERSION`, and `COMPANION_MCP_SERVERS` in `cli/autopilot.py` (via `extract_claude_code_pin` / `extract_codex_pin` / `extract_opencode_pin` / `extract_companion_mcp_packages` / `extract_companion_mcp_urls`) | Public endpoints, no AWS creds. The Claude Code, Codex, and OpenCode install pins are each compared against the npm `latest` dist-tag; each packaged companion MCP server is resolved on its registry (`get_registry_package_status`) and reported when missing, deprecated, or yanked — companions are launched unpinned by npx/uvx, so registry health *is* the dependency surface. Each remote companion (`url=`, such as DeepWiki's `https://mcp.deepwiki.com/mcp`) gets one plain GET (`get_mcp_endpoint_status`) and is reported when its host does not resolve, its TLS handshake fails, or it answers 404/410; any other answer counts as healthy, because MCP servers answer a plain GET with 405, 406, or 400, and a refused connection, timeout, or 5xx marks the section incomplete. All these constants live in Python, invisible to Dependabot |
| Pre-commit hooks | `repo:` / `rev:` blocks in `.pre-commit-config.yaml` | Calls `GET /repos/{owner}/{repo}/tags` on GitHub for each hook and reports drift when our pinned `rev:` is older than the highest semver-shaped tag. Authenticated with the job token like every other `api.github.com` read (see [GitHub API lookups](#github-api-lookups)); full 40- or 64-character Git object IDs are accepted as immutable exemptions, while unsupported revisions and failed lookups make the scan incomplete |
| CDK enum constants | `LAMBDA_PYTHON_RUNTIME` and `LAMBDA_NODEJS_RUNTIME` from `gco/stacks/constants.py` | Introspects the `aws-cdk-lib` of `$CDK_ENUM_PYTHON`, or of `python3` when that is unset (the `deps-scan` workflow installs the latest release into a virtualenv of its own and points `CDK_ENUM_PYTHON` at it, because the scan's project install pins `aws-cdk-lib` exactly and would downgrade a latest copy in the scan's environment), for `aws_lambda.Runtime.PYTHON_X_Y` and `aws_lambda.Runtime.NODEJS_<major>_X`, then reports drift when a pinned enum is older than the highest matching member exposed by the library. Skipped with a note when `aws-cdk-lib` isn't importable, which is also what a failed latest install becomes: that workflow step is `continue-on-error`, so a PyPI blip costs this one check, not the report |
| Python release | `LAMBDA_PYTHON_RUNTIME` (the major Python version we standardise on across Lambdas) | Queries `https://endoflife.date/api/python.json` for the highest currently-supported stable cycle and reports drift compared to the `LAMBDA_PYTHON_RUNTIME` constant. Public endpoint, no AWS creds. Once the CDK enum constants row offers the new series' `Runtime.PYTHON_X_Y`, the section stops saying to wait for Lambda and names the remaining gate, wheels for every compiled package in `requirements-lock.txt` |
| Ubuntu LTS base | `SLURM_IMAGE_TAG` in `gco/slurm_config.py` (the Ubuntu base every Slinky Slurm image in `charts.yaml` is built on) | Queries `endoflife.date/api/ubuntu.json` for the newest LTS whose first point release has shipped (the conventional adopt-now marker) and, when the pinned `-ubuntuXX.YY` variant is older, asks the registry (`skopeo list-tags` on the slurmd repository) whether the pinned Slurm version is published on the newer base. Only a published variant is a finding; an unpublished one is a note, a non-Ubuntu pin is "nothing to compare". Exists because the image sweep compares within a tag's variant family on purpose, so a base move would otherwise never appear. Informational — changing base means re-running the live Slurm validation |
| Runner images | `runs-on:` values across `.github/workflows/*.yml`, plus the `runner:` matrix values an expression-valued `runs-on:` resolves to | Public endpoint, no AWS creds. Compares each label against the `Available Images` table in [`actions/runner-images`](https://github.com/actions/runner-images#available-images) via `check_runner_images.py`. `runs-on: ubuntu-latest` is not a version pin, so Dependabot has nothing to bump. A newer **generally-available** image — or a label upstream marked **deprecated**, which is a removal notice with a date — counts as drift; a newer image still in **preview** is reported as a note instead, because moving to a preview trades a stable CI platform for an unannounced one. Never compares across image families or architectures |
| CI tooling | Trivy (the `install-trivy` action's `version` default), `ACTIONLINT_VERSION` (`lint.yml`), `PIP_AUDIT_VERSION` (`security.yml`), `CFN_LINT_VERSION` (`unit-tests.yml`), Helm and kubectl (the `lambda/helm-installer/Dockerfile` RUN-line pins every workflow derives from), `KUBECONFORM_VERSION`, `CALICO_VERSION`, and `METRICS_SERVER_VERSION` (`integration-tests.yml`), the kind binary + node image (the workflow-level env of `integration-tests.yml`), the Crossplane `function-go-templating` package tag in `post-helm-crossplane.yaml`, and `CRD_CATALOG_COMMIT` in `.github/scripts/validate_k8s_manifests.py` (the datreeio/CRDs-catalog commit the manifest-schema job reads CRD schemas at) | Public endpoints, no AWS creds. Compares each hand-installed CI tool against its upstream (GitHub Releases for Trivy/actionlint/pip-audit/Helm/kind/kubeconform/Calico/Metrics Server/function-go-templating — authenticated with the job token, see [GitHub API lookups](#github-api-lookups) — `dl.k8s.io` for kubectl, registry tags within the pinned minor for the kind node image, and the catalog's `main` head for `CRD_CATALOG_COMMIT`, since the catalog has published no release since 2023). These are plain env / `with:` pins Dependabot doesn't watch — stale linting, validation, networking, and autoscaling tools can silently weaken CI coverage, and the composition function Crossplane runs would age unnoticed (an xpkg reference, not an `image:` line the image sweeps read; the add-on charts and Crossview's image are `charts.yaml` pins the Helm sections cover) |
| Version consistency | `.github/scripts/check_version_pins.py --format rows`, the script `lint:pins:consistency` runs on every pull request (see [Single-source pins](#single-source-pins); its docstring lists every copy it reads): ruff across `pyproject.toml`, the pre-commit hook and `lint.yml`; the other pre-commit hooks and exact `additional_dependencies` against their package pins; the Python series of `.python-version`, literal `python-version` values and `LAMBDA_PYTHON_RUNTIME`; the Node.js major and npm across the runtime constant, `.nvmrc`, `Dockerfile.cli` and every `package.json`; the CDK CLI; each `*_VERSION`/`*_SHA256` env pin declared more than once in the workflows; a literal Helm or kubectl workflow copy and `Dockerfile.cli`'s kubectl against `lambda/helm-installer/Dockerfile`; the kind binary and node image of every `helm/kind-action` step, and a node image pinned by tag alone; the kubernetes Python client against the `cdk.json` minor; exact `[build-system] requires`; every `lambda/*/requirements.txt` pin against the version resolved centrally; the TLS sidecar's `ENDPOINT_TLS_PROXY_IMAGE` against its copy in the live-validation smoke manifests, tag and digest; and every digest-pinned image carrying two digests under one tag. Then `check_npm_package_management`'s rows and the SageMaker HyperPod minor rows | No network, except the HyperPod rows. Reports when copies of a pin that must move together disagree, naming each file and the value it holds. Because the same script gates every pull request, a row here is normally one of two standing lags, reported so they are not forgotten and closing on their own when upstream catches up: the kubernetes Python client trailing the `cdk.json` minor by the one minor `tests/test_integration.py` allows (a reminder the PR job prints but does not fail on), and — from the EKS Kubernetes version section's lookup, the one row here that needs AWS credentials — the newest minor SageMaker HyperPod publishes a node AMI for sitting behind `cdk.json`, which names the minor a Region with HyperPod on runs and the `gco release validate --kubernetes-version` flag that deploys it. Each Lambda is packaged independently, so a library like `boto3` is pinned centrally *and* in one copy per Lambda that declares it; the authoritative version is `[project].dependencies`, then the optional groups, then `requirements-lock.txt` (so lock-only transitives such as `cryptography` are covered too), and an unreadable `pyproject.toml` is a finding rather than a pass. The digest comparison exists because an immutable digest is only immutable where it is written down: when an upstream tag is re-pushed and the pin is refreshed in one file but restated as a literal in another, two digests appear under one tag. It matches references split across adjacent string literals, because the real stale copy was written that way, and is scoped to digest-pinned images on purpose: broader "same repo, different tags" variants produced only legitimate divergence and fixture strings. A non-zero exit from the script marks the scan incomplete |
| Base-image security epochs | `APT_SECURITY_EPOCH` / `DNF_SECURITY_EPOCH` ARGs in `Dockerfile.cli`, `Dockerfile.dashboard`, `service_images/*`, `lambda/helm-installer/Dockerfile`, and `lambda/tls-certificate-manager/Dockerfile` | No network. Flags an epoch older than `SECURITY_EPOCH_STALE_DAYS` (default 45) so a stale cache-bust date masking new OS patches gets bumped |
| Suppression expiries | `exp:` markers in `.github/config/.trivyignore`, `.pip-audit-ignore` and `.npm-audit-ignore` | No network. Surfaces entries expiring within `SUPPRESSION_EXPIRY_WARN_DAYS` (default 30) so they're renewed before the CI validator hard-fails a build on the expiry date |
| Lockfile freshness | `pyproject.toml` direct deps vs `requirements-lock.txt` | No network. Requires concrete exact direct pins and matches lock records by normalized package name, canonical marker identity, and exact version. Missing or mismatched records are reported as drift; malformed or non-exact inputs make the scan incomplete |
| Dependency holds | `.github/config/dependency-holds.yaml`, the index of the project's deliberate holds (`load_dependency_holds` in `lib_dependency_scan.py`; the reasoning of each is in [Holding a dependency back](../docs/MAINTENANCE.md#holding-a-dependency-back)) | No network. Applied after every other section: a row whose offered version (`latest`, `latest_in_line` or `upstream`) a hold covers moves to the report's **Held Updates** table and the `held` list of its surface's findings record, and stops counting towards the surface's updates and `has_drift`. A hold's version is a prefix of the offered version ending on a version boundary (`3.15` covers `3.15.3-slim`, not `3.150`); a row that still offers a version no hold covers, such as a Docker Images row's takeable patch, stays drift with the hold noted (`hold` on the finding). This surface's own rows are the registry's problems, each a routine finding: an entry that is not a valid hold, a hold past its `review_by` date (it stops applying, so its rows are drift again; "today" is the local date the suppression expiries use), and a hold that matched no row, judged only when its surface ran on a scan with no skip and no failed lookup |

Images matching `gco/*` are skipped (we build those).
Tags without a leading numeric version (`latest`, branch names, SHAs) are ignored.
Every registry and HTTP lookup retries transient failures first (`skopeo --retry-times 3`, curl `--retry 2 --retry-connrefused` within 30 s, and three attempts for each Helm repository/chart call via `with_retries`), so a single dropped connection no longer makes the whole scan incomplete; `tests/test_lib_dependency_scan.py` fails if a new lookup is added without one.
Each distinct image is looked up once per registry, whatever its spelling (`python:3.14.9-slim` and `docker.io/library/python:3.14.9-slim` are one lookup, via `dedupe_image_refs`).
The report then has one row per image, naming every spelling the tree uses (`merge_image_spellings`): a Docker Official Image and Amazon ECR Public's `docker/library` mirror of it are one image, as `scripts/sync_image_refs.py` treats them, so the row moves every copy together.
Each registry is still looked up on its own, because a mirror's tag list or digest can differ, and rows whose lookups disagree stay apart.
A registry that still cannot be reached marks the scan incomplete, and so does a pinned tag the registry no longer lists; a reachable registry with nothing newer in the pin's variant family is simply up to date.
The terminal summary ends with an `Incomplete lookups` count so recurring lookup failures are visible at a glance.
Acting on a drift report is documented in the [Maintenance guide](../docs/MAINTENANCE.md).

#### GitHub API lookups

Sixteen of the scan's upstream reads go to `api.github.com`: the seven CI-tooling
releases, one tags page per GitHub-hosted pre-commit hook, and the five
Dockerfile.cli pins that live in GitHub repositories (`AWSCLI_VERSION`,
`DOCKER_VERSION`, `BUILDX_VERSION`, `UV_VERSION`,
`SESSION_MANAGER_PLUGIN_VERSION`), plus cfn-lint's release list when the pinned
cfn-lint rejects a newer Aurora minor. All of them go through one
helper, `github_api_get` in `lib_dependency_scan.py`, and the workflow passes
the job's own `GITHUB_TOKEN` to the scan step so they are sent as bearer-token
requests. That is not a permissions matter — every repository queried is
public and `contents: read` is enough — it is a rate-limit one. Anonymous
requests draw from a 60 req/h bucket keyed on the client IP, and on a
GitHub-hosted runner that IP is shared with every other tenant's job on the
same host, so a run can start with the bucket already empty. When that
happens every GitHub lookup fails at once while PyPI, npm, the OCI registries
and the Helm repos (different hosts, different limits) all succeed, and the
monthly report arrives with fifteen "lookup failed" entries and every
GitHub-backed surface marked provisional. The per-token bucket is 5 000 req/h
and is not shared. A refused token (an organisation that blocks the GitHub
Actions app answers 401/403 to a workflow token on its *public* repositories;
aquasecurity does) falls back to an anonymous read of the same URL, the same
fallback `verify_action_pins.py` carries.

The helper also records *why* a call failed, and the incomplete-lookup line
carries it: `(GitHub API: rate limit exceeded on the anonymous 60 req/h bucket,
set GITHUB_TOKEN)`, `(GitHub API: rate limit exceeded for the authenticated
token)`, `(GitHub API: HTTP 404)`, or `(GitHub API: transport error)`. A
403 counts as a rate limit only when the quota headers say so
(`x-ratelimit-remaining: 0`, or a `retry-after` from a secondary limit); a
403 with quota left is reported as what it is. Locally, `gco deps scan` sends
the developer's `GITHUB_TOKEN` or `GH_TOKEN` when either is exported and stays
anonymous otherwise.

#### Inputs

Set via environment variables:

| Variable | Default | Purpose |
|----------|---------|---------|
| `WORKFLOWS_DIR` | `.github/workflows` | Directory scanned for Docker image references in workflow files. Lets forks that vendor workflows elsewhere still use the script. |
| `GITHUB_TOKEN` / `GH_TOKEN` | unset | Bearer token for the `api.github.com` release and tag lookups (see [GitHub API lookups](#github-api-lookups)). The workflow passes the job token; `gco deps scan` forwards whichever a developer has exported. Unset, those lookups run anonymously against the shared 60 req/h bucket. |
| `CDK_ENUM_PYTHON` | `python3` | Interpreter whose `aws-cdk-lib` the CDK enum check reads. The workflow points it at a virtualenv holding the latest release, since the scan's own project install pins `aws-cdk-lib` exactly. |
| `DEPS_SCAN_COOLDOWN_DAYS` | `7` | Days a Python or npm release must have been public before the scan proposes it, the `cooldown` `default-days` of every `.github/dependabot.yml` entry (a test keeps the two equal). A value that is not a whole number of days reads as 7. |

#### Outputs

The script writes a Markdown report and a JSON findings document to temp files and, when invoked from a workflow, emits these keys on `$GITHUB_OUTPUT` for the caller:

| Output | Value |
|--------|-------|
| `has_drift` | `true` when any scanned surface reported drift, else `false` |
| `scan_complete` | `true` only when no check was skipped and no lookup failed |
| `report_path` | Path to the Markdown report (only set when `has_drift=true`) |
| `findings_path` | Path to the JSON findings document (set on every run) |

The report opens with a summary table (every surface, its status, and an urgency hint) linking to per-surface detail sections; skipped checks collapse into a single `<details>` block.
When run in CI the script also mirrors the report — or an "up to date" line — into `$GITHUB_STEP_SUMMARY`, so results show on the workflow run page even when no issue is opened.

The findings document (`schema: gco.dependency-scan.findings/1`) is the same report for machines: one record per summary-table surface, in order, with its urgency, row count, skip reason and the table rows keyed by column (`image|current|latest`, `pin|current|latest|standard_support_ends`, ...); the Python surface from its own JSON, the accelerator surface carrying its two Markdown reports.
The Docker Images rows also carry `spellings`, the array of every spelling the tree uses for the image.
The Docker Images and Dockerfile.cli rows carry `latest_in_line`, empty when the pin's own line has nothing newer or the pin tracks no line.
Both fields are additive under the same schema name, so a consumer reading the original keys is unaffected.
Every record also carries `held`, the rows a hold covers (each with its `hold`: `version`, `reason`, `clears_when`, `review_by`, `docs` and `source`, `registry` for a hold from `.github/config/dependency-holds.yaml`); they are not in `findings` and not in `count`.
A finding that stays drift beside a hold carries that `hold` too.
The Python Packages and npm Packages records also carry `cooling_down`, the pins whose newer releases are all younger than the cooldown, and their rows `newest` and `newest_age_days`, a newer release still cooling down (empty when there is none).
The scan emits facts only; which findings to act on is the consumer's policy.
The workflow uploads the document as the `dependency-scan-findings` artifact (90 days) and the drift report embeds a copy in a collapsed **Machine-readable findings** block between `<!-- gco-deps-findings:begin -->` and `<!-- gco-deps-findings:end -->`, unless it exceeds 40 KB (an issue body is capped at 64 KB), in which case the report points at the artifact.
`gco -o json deps scan` returns it under `findings`.
The helpers are the "Machine-readable findings" block of `lib_dependency_scan.py`, covered by `tests/test_lib_dependency_scan.py`; the driver suite, `tests/test_dependency_scan_driver.py`, asserts the document the clean and drift scans produce.

Exit code is `0` whether the report is current or contains drift — drift is a
signal, not a scheduled-workflow failure. Deterministic policy findings, live
catalog drift, and operational/parser failures all set `has_drift=true` and join
the report; an unavailable online EC2 check is explicitly marked skipped while
the offline guard still runs. When `has_drift=true` the `deps-scan` workflow
opens **or refreshes** a single rolling GitHub issue labeled
`dependencies, automated`; a stable, date-free title means the same issue is
updated each month rather than a new one piling up. See the
[Maintenance guide](../docs/MAINTENANCE.md#adding-a-new-instance-type-or-family)
for the reviewed accelerator workflow.

#### Running it locally

```bash
# Requires: python3 3.14 with the project installed (PyYAML; boto3 for online
# EC2 discovery), pip, curl, skopeo, helm, kubectl, aws (AWS CLI v2)
# Missing/invalid AWS credentials explicitly skip AWS-backed reads; offline
# accelerator policy validation still runs.

python3 .github/scripts/dependency_scan.py
```

The console output shows each surface's drift inline. To trigger the exact workflow path from GitHub, go to Actions → "Deps scan" → "Run workflow" and pick `main`.

#### Extending it

- **New Docker image source** — add a `(label, directory)` pair to the manifest loop of `Scan._collect_images` alongside the existing ones. Anything with a semver tag is picked up automatically.
- **New Helm chart** — nothing to change; the script walks every entry in `lambda/helm-installer/charts.yaml`.
- **A row to leave on purpose** — record the reasoning under [Holding a dependency back](../docs/MAINTENANCE.md#holding-a-dependency-back) and add an entry to `.github/config/dependency-holds.yaml`; no scanner change is needed.
  A new surface whose rows offer a version in a `latest`, `latest_in_line` or `upstream` column goes in `HOLDABLE_SURFACES` too.
- **New EKS add-on** — add the constant in `gco/stacks/constants.py`, reference it in `gco/stacks/regional/eks_addons.py` (or `hyperpod_cluster.py` for the HyperPod-only mixed-compute add-ons), and list it in `extract_eks_addons` (`lib_dependency_scan.py`), which imports the constants module by name;
  kube-proxy is pinned per EKS minor (`EKS_ADDON_KUBE_PROXY_BY_MINOR`): the add-on section reports the cdk.json minor's build, the EKS Kubernetes version section every other entry (`extract_kube_proxy_pins`), so a new per-minor add-on would follow the same split.
- **New Aurora engine version** — update the plain `AURORA_POSTGRES_VERSION` string in `gco/stacks/constants.py`; the stack applies it with `AuroraPostgresEngineVersion.of()`, so no aws-cdk-lib enum needs to exist.
  The scan proposes only a minor that cfn-lint at `CFN_LINT_VERSION` and the locked aws-cdk-lib's template validation list, because either one rejecting it fails CI (cfn-lint's E3690, and `E9006` from CDK's built-in template validation, which fails `tests/test_nag_compliance.py`).
  A newer minor it holds by the toolchain names the release to move to; take that cfn-lint (moving `CFN_LINT_VERSION`) or aws-cdk-lib release with the bump, or acknowledge `CloudFormation-Validate::E9006` on `self.aurora_cluster.node.default_child` (the DBCluster resource alone, not the cluster construct) with the reason until one lists it.
- **New Valkey major** — raise `VALKEY_MAJOR_ENGINE_VERSION` in `gco/stacks/constants.py` and describe the major's behavior changes in `docs/UPGRADING.md`.
  CloudFormation upgrades a deployed cache in place, and a cache cannot go back to an older major.
- **New pre-commit hook** — nothing to change; `extract_precommit_hooks` walks every `repo:` block in `.pre-commit-config.yaml` and the GitHub-tags lookup picks up the hook automatically (as long as the upstream lives on GitHub and tags semver-shaped releases).
- **New CDK enum constant** — add the constant in `gco/stacks/constants.py`, then add a comparison to `Scan.cdk_enums` in `dependency_scan.py` (the "Checking CDK enum constants" section) that calls a new `get_latest_<name>` helper in `lib_dependency_scan.py`.
  Pattern-match the existing `LAMBDA_PYTHON_RUNTIME` comparison.
- **New accelerator family or type** — follow the reviewed catalog workflow in [`docs/MAINTENANCE.md`](../docs/MAINTENANCE.md#adding-a-new-instance-type-or-family).
  Add family policy before `refresh`; synchronize both watch lists and update NodePools only after reviewing architecture, lifecycle, generation, and workload fit.
  No scanner code change is needed.
- **New default Bedrock model** — change `cdk.json` `context.bedrock.mission_default_model_id` (Mission sampling), `context.bedrock.capacity_advisor_default_model_id` (the capacity advisor's independent default), and/or the independent Autopilot session defaults `context.bedrock.claude_code_default_model_id` (Claude Code),
  `context.bedrock.codex_default_model_id` with `context.bedrock.codex.reasoning_effort` (Codex), and `context.bedrock.opencode_default_model_id` (OpenCode), while `tests/test_default_bedrock_model_consistency.py` guards the per-consumer accessors, all pins, and packaged config.
  The "Checking Bedrock default model" section tracks each key's model family automatically, including `context.bedrock.embedding_model_id` (Mission memory).
  Embedding drift carries a data caveat: stored vectors are only comparable to vectors from the same model, so re-embed or segregate existing Mission-memory data when adopting a newer embedding model.
  If a new Mission, Codex, or OpenCode default has no captured scaffold fixture yet, run `python scripts/capture_scaffold_fixtures.py --model <id>`.
- **New CI tool pin** — add a `(name, pin, owner/repo)` entry to the GitHub-release loop of `Scan.ci_tooling` (the "Checking CI tooling pins" section; or a `dl.k8s.io` / registry lookup for non-GitHub tools), reading the current pin with `Scan._env_pin` (`extract_workflow_env_pin`) or `extract_kind_pins` from `lib_dependency_scan.py`.
- **New consistency check** — add a `check_*` function to `.github/scripts/check_version_pins.py` that reads the copies and returns `compare(what, copies, missing)`, list it in `CHECKS`, and test it in `tests/test_check_version_pins.py` (a fixture case plus a `test_moving_any_real_copy_is_reported` case for each real copy).
  `lint:pins:consistency` and the monthly report pick it up with no other change; only a comparison that needs the network or AWS credentials belongs in `dependency_scan.py`'s section.
- **New recurring-hygiene check** (suppression file, base-image epoch, lockfile, …) — add a parser to `lib_dependency_scan.py` and a `Scan` section method that filters by the shared thresholds (`SUPPRESSION_EXPIRY_WARN_DAYS`, `SECURITY_EPOCH_STALE_DAYS`), and call it from `Scan.run`.
  Remember to add its title to `REPORT_ORDER` (the summary table and the findings document), `SUMMARY_LINES` (the console summary) and `section_renderers` (the detailed section), and for a check that can be skipped to `COMPLETENESS_SKIPS`, `SKIP_NOTE_LABELS` and `SKIPPED_BLOCK_LABELS`; `has_drift` counts every registered surface by itself.

#### Failure modes & debugging

| Symptom | Likely cause |
|---------|--------------|
| `has_drift=false` but you expected drift | The latest-tag query returned empty (rate-limited Docker Hub, private registry). Run with `skopeo` directly to confirm |
| Every GitHub-backed lookup incomplete at once, other registries fine | The `api.github.com` calls ran anonymously and the runner's shared 60 req/h bucket was empty; the incomplete-lookup lines say `rate limit exceeded on the anonymous 60 req/h bucket, set GITHUB_TOKEN`. In the workflow the scan step passes `GITHUB_TOKEN: ${{ github.token }}`; locally export `GH_TOKEN` (see [GitHub API lookups](#github-api-lookups)) |
| AWS-backed sections explicitly skipped | No AWS credentials. Either expected for a local run or an OIDC misconfiguration. See [Enabling AWS-backed dependency checks](#enabling-aws-backed-dependency-checks) |
| Accelerator offline finding | A NodePool uses deprecated hardware, a newer generation needs review, a watch list differs from the catalog, or an instance pool breaks the three-member/subset/coverage policy. Run `python scripts/accelerator_catalog.py validate` for exact files and recommended changes |
| Accelerator operational finding | Offline validation, online EC2 discovery, or JSON parsing failed. Re-run the named command; do not treat the catalog as current until the operational finding is resolved |
| Helm chart lookup incomplete | `helm repo add` or the chart search still failed after its retries; the scan records an incomplete lookup for that chart and moves on to the next one. Check the console log |

#### Enabling AWS-backed dependency checks

Several dependency surfaces require authoritative AWS APIs: EKS add-on and
cluster versions, Aurora engine versions, ElastiCache Valkey engine versions,
EMR Serverless releases, Bedrock model profiles and lifecycles, the enabled-Region EC2 accelerator catalog, and the AWS PCS node
lifecycle script and AMI catalogs. Without credentials,
each online surface records an explicit skip; all public and deterministic
offline checks continue. The accelerator validator always checks NodePool policy
and watch-list completeness before any AWS call.

To turn the check on without introducing long-lived access keys, configure a GitHub OIDC trust to a read-only IAM role:

1. **Create the OIDC identity provider in the target AWS account** (one-time, skip if already present):

   ```text
   URL:      https://token.actions.githubusercontent.com
   Audience: sts.amazonaws.com
   Thumbprint: (auto-fetched by AWS; no manual step)
   ```

2. **Create a role** `GCODependencyScanRole` with a trust policy scoped to this repo's main branch:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [{
       "Effect": "Allow",
       "Principal": { "Federated": "arn:aws:iam::<ACCOUNT_ID>:oidc-provider/token.actions.githubusercontent.com" },
       "Action": "sts:AssumeRoleWithWebIdentity",
       "Condition": {
         "StringEquals": { "token.actions.githubusercontent.com:aud": "sts.amazonaws.com" },
         "StringLike":   { "token.actions.githubusercontent.com:sub": "repo:aws-solutions-library-samples/global-capacity-orchestrator-on-aws:ref:refs/heads/main" }
       }
     }]
   }
   ```

3. **Attach a least-privilege inline policy** listing only the read-only actions the scan needs. Keep this in sync with `.github/oidc_provider/policy.json` when you add new checks:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
     {
       "Effect":   "Allow",
       "Action": [
         "bedrock:ListFoundationModels",
         "bedrock:GetFoundationModel",
         "bedrock:ListInferenceProfiles",
         "bedrock:GetInferenceProfile",
         "ec2:DescribeImages",
         "ec2:DescribeInstanceTypes",
         "ec2:DescribeRegions",
         "eks:DescribeAddonVersions",
         "eks:DescribeClusterVersions",
         "elasticache:DescribeCacheEngineVersions",
         "elasticmapreduce:ListReleaseLabels",
         "rds:DescribeDBEngineVersions",
         "ssm:GetParametersByPath",
         "sts:GetCallerIdentity"
       ],
       "Resource": "*"
     },
     {
       "Effect":   "Allow",
       "Action":   "s3:ListBucket",
       "Resource": "arn:aws:s3:::aws-pcs-repo-*"
     }
     ]
   }
   ```

4. **Add the OIDC step to `deps-scan.yml`** just above the "Run dependency scan" step.
   `id-token: write` belongs to the scan job only; `issues: write` stays on the separate `deps-scan:drift-issue` job, which runs no scan code:

   ```yaml
   permissions:          # the deps-scan job's own block
     id-token: write     # required to mint the OIDC JWT
     contents: read
   steps:
     # ...existing checkout + tooling install steps...
     - uses: aws-actions/configure-aws-credentials@dc15517bef6b1d2dbba9c6871a971c61ecfbc08e  # v6.3.2
       with:
         role-to-assume: arn:aws:iam::<ACCOUNT_ID>:role/GCODependencyScanRole
         aws-region: us-east-1
     - name: Run dependency scan
       # ...
   ```

The script self-detects credentials with `aws sts get-caller-identity`. The
workflow sets `AWS_RETRY_MODE=adaptive` and `AWS_MAX_ATTEMPTS=10`; accelerator
catalog reads are additionally sequential and paginated to avoid regional burst
traffic. No script changes are needed when you enable the role.

### pip-audit-ignore validator

`scripts/check_pip_audit_ignore.py` gates the `security:pip-audit:deps` job in `workflows/security.yml`.
It validates the project-local `.pip-audit-ignore` file before pip-audit itself runs, so a stale CVE suppression can't quietly outlive its expiration date and hide a finding forever.

#### What it checks

Each non-comment, non-blank line in `.pip-audit-ignore` must:

- start with the vulnerability ID (e.g. `PYSEC-2025-183`, `CVE-2025-45768`, `GHSA-xxxx-xxxx-xxxx`); and
- carry an `exp:YYYY-MM-DD` marker somewhere on the same line.

The script fails the workflow when:

- any entry's `exp:` date is on-or-before today (inclusive — the listed date is itself expired, no bonus day); or
- any entry is missing the `exp:` marker entirely or has a malformed date (e.g. `exp:2026-13-40`).

Comment lines (`#…`) and blank lines are skipped. A missing `.pip-audit-ignore` file is treated as clean, not as an error — the suppression file is opt-in.

#### How it's wired

The `security:pip-audit:deps` job runs the validator as a dedicated step before the actual `pip-audit` invocation:

```yaml
- name: Validate .pip-audit-ignore expirations
  run: python3 .github/scripts/check_pip_audit_ignore.py .github/config/.pip-audit-ignore

- name: Run pip-audit
  # ... reads .pip-audit-ignore and converts each ID into --ignore-vuln <ID>
```

Splitting validation into its own step makes the failure surface clearly in the GitHub Actions UI when a suppression expires — the step name itself tells the operator what's wrong.

#### Running it locally

```bash
# Pass current date (default)
python3 .github/scripts/check_pip_audit_ignore.py .github/config/.pip-audit-ignore

# Pin "today" to a specific date — useful for previewing what will fail
# on or after that date
python3 .github/scripts/check_pip_audit_ignore.py .github/config/.pip-audit-ignore --today 2026-09-01
```

Exit codes: `0` (clean), `1` (one or more entries failed), `2` (argparse / I/O error).

#### Tests

Validator coverage lives in `tests/test_pip_audit_ignore_validator.py` (19 tests).
It covers happy paths, expired-date detection (boundary tests for ±1 day and equal-to-today), missing or malformed markers, `main()` exit codes / stdout, and a live-file check that runs the committed `.pip-audit-ignore` against the validator with today's date.
The live-file check is what catches drift between the suppression file and the validator's own rules.

#### Adding a suppression

Append a single line to `.pip-audit-ignore` with rationale and an expiration date:

```text
# CVE-2026-12345 — Brief one-line description.
#
# Why we're suppressing it (disputed, no upstream fix, not on a code path
# we exercise, etc.). Link to the upstream advisory and any tracking issue
# so the next reviewer can verify the rationale still holds.
#
# CVE record: https://www.cve.org/CVERecord?id=CVE-2026-12345
# OSV record: https://github.com/pypa/advisory-database/blob/main/vulns/<package>/PYSEC-XXXX-XXX.yaml
PYSEC-XXXX-XXX exp:2026-09-30
```

Pick an `exp:` date that gives upstream a reasonable window to ship a fix or have the advisory withdrawn (90 days is the typical default).
When the date arrives, the validator step fails and forces a re-evaluation — extend with fresh rationale or remove the entry once the underlying CVE is fixed.

## Kind config

- **`kind/kind-calico.yaml`** — kind cluster config with `disableDefaultCNI: true` so Calico can be installed on top and actually enforce the `NetworkPolicy` resources from `lambda/kubectl-applier-simple/manifests/03-network-policies.yaml`.
  The default kindnet CNI does not enforce NetworkPolicy.
  It also turns on the `ExtendedResourceToleration` admission plugin, which EKS enables and kube-apiserver does not by default: the plugin gives a pod that names an extended resource, at any quantity, a toleration of that resource's taint,
  so `integration:kind:cluster-e2e` can prove that the `gco-jobs` `LimitRange` gives a defaulted CPU-only pod no `nvidia.com/gpu` toleration (a GPU entry there, even `0`, would let every pod onto GPU nodes) and that the `gco-jobs-container-gpu-limit` admission policy refuses a pod over the per-container GPU cap and admits one at it.
  Used by the three Calico kind jobs (`integration:kind:cluster-e2e`, `integration:kind:cost-pipeline`, `integration:kind:examples-smoke`), which all install Calico through `.github/scripts/install_calico.py`; `integration:kind:platform-addons` keeps kind's default CNI because nothing it proves depends on NetworkPolicy enforcement.

### In-cluster TLS in the kind jobs

Every in-cluster hop GCO owns is verified HTTPS: a TLS sidecar (`gco.services.tls_proxy`) serves a leaf from the `gco-internal-ca` ClusterIssuer, and each client trusts only the `ca.crt` projected from a Secret in its own namespace (`gco.services.internal_tls`).
The kind jobs split that in two:

- **The shipped chain** meets the pinned cert-manager in `integration:kind:examples-smoke`, the one job that installs it anyway: `post-helm-api-workload-certificates.yaml` is applied as shipped, both ClusterIssuers and the CA Certificate must turn Ready, and every leaf must turn Ready with the CA's own certificate as `ca.crt` and pass `openssl verify -x509_strict` for the name clients dial.
  The CA and every leaf must hold ECDSA P-384 keys.
  Strict is the point: Python 3.13+ verifies chains with `VERIFY_X509_STRICT` by default, so a chain that only passes a lenient check would fail every service call.
- **The issuance fence** (`08-internal-ca-issuance.yaml`, the `gco-internal-ca-issuance` ValidatingAdmissionPolicy) is applied just before the chain, then proven in the same API server once a server-side dry run shows it enforced.
  A tenant `Certificate` in `gco-jobs` naming `gco-internal-ca` must be refused with the policy's message.
  So must a patch that widens `gco-inference-tls` to a `gco-system` name, and a `CertificateRequest` from a user in `system:masters` who is not cert-manager, since RBAC cannot refuse that one.
  A tenant's own selfSigned `Issuer`, named like the CA on purpose, must still issue, and cert-manager must still re-issue a deleted leaf that verifies against the CA.
  Each refusal fails the step if the API server admits the object instead, and the probe objects are deleted at the end.
  `tests/test_internal_tls_manifests.py` evaluates the same probes against the policy's CEL.
  The pinned `kindest/node` is Kubernetes 1.36; ValidatingAdmissionPolicy v1 needs 1.30 or later.
- **The tenant write fence** (`09-tenant-write-fence.yaml`, the `gco-tenant-write-fence` ValidatingAdmissionPolicy) goes in with the issuance fence, so cert-manager issues `gco-inference-tls`, which only it may write, with the write fence in force.
  The next step waits for a refused dry run, then an identity in `system:masters` that is not the inference monitor must be refused, with the policy's messages, a patch of `gco-inference-tls`'s `ca.crt` (the monitor's ServiceAccount is refused that too), a ConfigMap carrying `gco.io/type: inference`, a rewrite or unlabelling of a monitor ConfigMap,
  a change or removal of its `gco.io/endpoint` or `project` label (and setting either again after the monitor's ServiceAccount has removed them), the recreation of a deleted `<name>-tls-proxy` ConfigMap without the label, an env change or restart of a monitor Deployment's pod template, the shared `mooncake-master` Service, and a forged `gco.io/lifecycle-id`.
  Its own labels and annotations, delete and scale in between are admitted, and so are the monitor's own writes, those two labels included.
  The probe Deployment has zero replicas.
  `tests/test_tenant_write_fence.py` evaluates the same rules offline.
- **The MLflow hop** is the one verified end to end on cert-manager's own leaves, in the same job.
  The pinned trust-manager installs from the shipped values right after cert-manager (and again as an upgrade, the Helm 4 field-ownership class the trainer upgrade guards), and `kubectl auth can-i` proves its scope: Secrets in its own namespace only, never `cert-manager`'s, and ConfigMaps in `gco-jobs` only.
  The mlflow chart pod gets the regional stack's `mlflow-tls-proxy` sidecar, executed from the stack source as the cost pipeline does for OpenCost; this job builds no service image, so the same stdlib-only `tls_proxy.py` runs from a ConfigMap on the pinned Python image the inference monitor uses.
  That image is on ECR Public, and anonymous kubelet pulls of it failed the rollout with 429 "Data limit exceeded" from shared runner addresses.
  The job therefore stages its digest on the node first (`preload_kind_images.py --pinned`, Docker Hub's copy of the Docker Official Image before ECR Public) under a local tag, and the sidecar runs that tag with `imagePullPolicy: Never`.
  `post-helm-mlflow-tls.yaml` is applied as rendered: both leaves turn Ready, the `gco-internal-ca` Bundle turns `Synced`, and its ConfigMap must exist only in `gco-jobs` and hold exactly the internal CA's certificate.
  The write fence must refuse a tenant's rewrite of that ConfigMap with the policy's message and admit trust-manager's ServiceAccount, and the sidecar must answer a verified `/health` once the kubelet has filled its optional Secret volume.
  Then the real `examples/mlflow-tracking-job.yaml` runs as the manifest-processor ServiceAccount: it logs a run to `https://mlflow-tls.monitoring.svc.cluster.local:5443`, verifying the server against the mounted ConfigMap, and reads it back.
  Its path to the server is the shipped `allow-mlflow-clients` policy; a CI-only policy adds DNS and 443 for MLflow clients only (production's `03-network-policies.yaml` grants those to every `gco-jobs` pod, and applying it here would isolate the TrainJob's pods too).
  `test_kind_examples_smoke_serves_mlflow_over_verified_https` in `tests/test_supply_chain_integrity.py` pins that shape.
- **The services** run on leaves from a one-day CI CA in `integration:kind:cluster-e2e` and `integration:kind:cost-pipeline`, which install no cert-manager.
  Each leaf takes the namespace, `secretName` and `dnsNames` of the shipped Certificate of the same name, each Secret carries the three keys cert-manager writes (`tls.crt`, `tls.key`, `ca.crt` — a pod whose Secret lacks `ca.crt` never leaves ContainerCreating), and every leaf is verified with `openssl verify -x509_strict` before it is stored.

On top of the rollouts, cluster-e2e runs `internal_ssl_context()` inside a live inference-proxy container against its own sidecar: the connection is TLS 1.3, the Service name verifies and any other name is refused.
The same step checks the sidecar's key exchange ([Post-quantum key exchange](#post-quantum-key-exchange)).
The job's NetworkPolicy probes cover the TLS-only ports: the inference monitor's metrics on 9443 admitted and 9090 denied, and model pods on 8443 from the inference proxy only.
Its server-side dry-run of the monitor's model Deployments checks each one's `endpoint-tls-proxy` sidecar.
A second dry-run submits the model cache cleanup Job the monitor runs after an endpoint with an S3 model source is deleted (`<name>-rmcache`), rendered by the monitor for the longest endpoint name, whose 63-character Job name the API server copies into the pods' `batch.kubernetes.io/job-name` label, and for an endpoint with a canary.
A Job's dry run creates no pod, so the step asserts what only pod admission on EKS would meet (the restricted security context, the literal `rm` argv on the pinned AWS CLI image, the `efs-claim` claim `20-storage-efs.yaml` creates in `gco-inference`) and waits for the `default` ServiceAccount the Job's pods run as.
`test_kind_cluster_e2e_dry_runs_the_model_cache_cleanup_jobs_the_monitor_renders` in `tests/test_supply_chain_integrity.py` pins the step, and `test_kind_cluster_e2e_model_cache_job_render_runs_offline` runs its render against the checkout.
The cost pipeline's two hops are covered in [The cost pipeline against the real OpenCost](#the-cost-pipeline-against-the-real-opencost).
Tracing is rendered off in both jobs (`{{TRACING_ENABLED}}` `"false"`): kind has no X-Ray endpoint or credentials.
Both renders let only listed opaque tokens (role ARNs, table and SSM parameter names, the Mooncake image) fall back to a stub; a new token a service parses fails the render until it gets a CI value.

### Post-quantum key exchange

GCO's TLS clients and the sidecars take their key exchange groups from the OpenSSL they run on ([ARCHITECTURE.md → Transport encryption](../docs/ARCHITECTURE.md#transport-encryption)), so CI checks each runtime that matters:

- `integration:lambda:imports` runs [`check_tls_key_exchange.py`](scripts/check_tls_key_exchange.py) in the Lambda Python base image for each function that ships `openssl.cnf` (the two API proxies and the cross-region aggregator), with the function's code at `/var/task` and `OPENSSL_CONF` set as the stacks set it.
  The script reads, in memory, the ClientHello that a TLS 1.3 client context writes, and fails unless it carries an X25519MLKEM768 key share.
- `integration:docker:inference-proxy` runs the same script in the built service image, whose runtime stage every service image shares.
- `integration:kind:cluster-e2e` connects to a live `api-tls-proxy` sidecar with `internal_ssl_context()` from an interpreter whose OpenSSL is limited to X25519MLKEM768 through `OPENSSL_CONF`, which succeeds only if the sidecar negotiates that group, and from one limited to `ffdhe8192`, which the sidecar does not accept and which must fail.
  Python 3.14 cannot read the negotiated group itself.
- The unit tests read the ClientHello of GCO's own client contexts for the protocol versions they offer (`tests/test_check_tls_key_exchange.py`, `tests/test_backend_tls_openssl_conf.py`), and `tests/inference-streaming-proxy/aws-runtime.test.mjs` holds the Node.js streaming proxy's group list equal to `openssl.cnf`'s.

Nothing in CI observes the internal ALB's handshakes; the live release validation checks the listener's security policy.

### The SQS consumer's apply path

`integration:kind:cluster-e2e` is also where the SQS submission loop closes, because it is the only job with both halves the queue processor needs: a real API server and an SQS wire API.
`integration:docker:queue-processor` runs the same image against the emulator with a *stub* kubeconfig, which covers the empty-queue exit, the policy rejection that must retain its message, and the missing-configuration exit — every path that stops before the apply.

The kind job supplies the rest, deliberately reusing production artifacts rather than restating them:

- The **message** is built by `gco.job_envelope.build_job_message`, the same function `gco jobs submit-sqs` calls, from the CPU Job in `examples/sqs-job-submission.yaml` — the manifest the docs tell users to submit.
  Selected by name, so reordering the example cannot switch the test to the GPU job.
- The **consumer** is the shipped `post-helm-sqs-consumer.yaml` ScaledJob's `jobTargetRef`, lifted out and applied as the `batch/v1` Job KEDA would have created (KEDA itself arrives through Helm, which this raw-manifest job does not install).
  The image, the `gco-manifest-processor-sa` ServiceAccount, the two projected service-account tokens, the non-root read-only security context, and the whole validation-policy env block are production's.
  Only three things change: static credentials plus `AWS_ENDPOINT_URL_SQS` replace the IRSA variables that resolve only on EKS, and `JOBS_TABLE_NAME` is empty because the failure-record path has no DynamoDB here.
- The **queue** is the digest-pinned Floci emulator, this time as a Deployment in its own `gco-ci-sqs` namespace.
  gco-system's shipped default-deny egress is part of what the job tests, so instead of relaxing it, one CI-only NetworkPolicy admits exactly `app: queue-processor` → that namespace on 4566.
  The queue is created and the message sent through a `kubectl port-forward`; the URL the emulator returns names the forwarded loopback, so its authority is rewritten to the in-cluster Service before the consumer sees it.

The assertions are the ones that would catch a real break: the consumer Job reaches `Complete` (both terminal conditions are polled, so a failed Job fails fast with its logs), the submitted manifest exists in `gco-jobs` with the example's own labels and image intact —
proving the manifest-processor SA's RBAC really permits the create — and the queue drains to zero, which is the consumer's only success signal.

### The kro capability's tenant RBAC

The same job is where `07-kro-tenant-access.yaml`, the one base-pass file the opt-in [kro EKS Capability](../docs/EKS_CAPABILITIES.md) switches on, meets a real API server.
kro itself is AWS-managed and has no kind equivalent (the example harness covers it live), but its RBAC is plain Kubernetes:
the job renders the file with the helpers the regional stack uses (`gco.eks_capabilities_config.kro_kubernetes_username` for the session user the capability acts as, `compute_eks_capabilities_replacements` for the token), applies it, and proves the fence by impersonating that user.
The allow-listed kinds are readable cluster-wide but Secrets are not; writes land in `gco-jobs`/`gco-inference` only; the guardrail kinds (`NetworkPolicy`, `ResourceQuota`, `LimitRange`, `Role`, `RoleBinding`) are never writable; nothing in `gco-system`, `kube-system` or at cluster scope is.
The applier's own disable-path inventory (`_FEATURE_RESOURCE_INVENTORY`) then has to remove exactly what the file applied.

### The platform add-ons against the real charts

`integration:kind:platform-addons` is where the self-managed [Argo CD](../docs/GITOPS.md) and [Crossplane](../docs/CROSSPLANE.md) add-ons meet a real API server before a live deploy.
It reuses the production artifacts rather than restating them: the argo-cd, crossplane and crossview charts at their `charts.yaml` versions, namespaces and values (`validate_helm_charts.py --emit-ref/--emit-values`, prefetched with bounded retries and installed once from the local archive, in the installer Lambda's order),
the chart values the stack derives from `helm.argocd` (`gco.argocd_config.argocd_chart_values`, merged over the shipped values the way the installer's `deep_merge` does), and the post-Helm manifests rendered by `compute_argocd_replacements`.
kind's default CNI is enough: nothing here depends on NetworkPolicy enforcement.

Before each install, the job renders the chart with the install's values and preloads every image it runs into the kind node (`preload_kind_images.py`), so `helm install --wait` never waits on a registry pull.
That matters for Argo CD's Redis, which the chart runs from Amazon ECR Public.
ECR Public allows anonymous clients one pull request a second, and a pull by tag makes its manifest requests back to back, so the kubelet's pulls kept getting 429 Too Many Requests from GitHub's shared runner addresses until the install's wait expired.
The script resolves that Docker Official Image's tag to its digest with paced requests to ECR Public, pulls the same digest from Docker Hub (the two publish the identical index), and tags it back to the chart's own reference.
The node then holds the bytes ECR Public serves under the name the chart renders; every other image is pulled as written, with retry.
The same script is the only way any `integration:kind:*` job loads an image (`--image` for one a previous step built or pulled, `--pinned` for a digest a pod must run under a local tag):
it saves each image with `docker save --platform` for the daemon's platform and loads the archive with `kind load image-archive`, because `kind load docker-image` imports with `ctr images import --all-platforms` and fails on Docker 29's containerd image store, where a built or pulled image sits under its multi-platform index with content for one platform (kubernetes-sigs/kind#4224).
`test_every_kind_image_load_goes_through_the_preload_script` in `tests/test_supply_chain_integrity.py` keeps raw `kind load` out of the workflows.

- **Argo CD.**
  The block turns the repo-server autoscaler on with a floor of two.
  The job checks the chart's HPA (the repo-server container's CPU, the damped behavior), that the rendered Deployment leaves `replicas` out, and that the HPA lifts it to two ready pods; no metrics-server is needed for that, because the HPA clamps to `minReplicas` before it reads a metric.
  The root Application then syncs `examples/gitops/hello-job` from GitHub at the pull request's own head commit (fork PRs included) and the Job completes.
  A probe Application aimed at `gco-system` is refused by the `gco-tenants` project, and `kubectl auth can-i` impersonation proves the RBAC fence: the controller writes the tenant allow-list in the two tenant namespaces and nothing else, and the server only reads.
  Deleting the root Application detaches the Job; the shipped `examples/argocd-gitops-job.yaml`, repointed at this commit, adopts it; and the helm installer's own `_delete_chart_custom_resources` cascades its resources finalizer before the applier's disable-path inventories and `helm uninstall` remove the rest (the CRDs stay).
  The cascade has to finish inside the installer's wait, with the AppProjects in a later pass: a run that needs the finalizer-strip fallback fails.
  That cleanup runs only while GCO's Argo CD release exists and only in its `argocd` namespace (`argoproj.io` is also the group of Argo Workflows, Rollouts and Events, and of a cluster's own Argo CD),
  so the job checks for survivors there, and an AppProject it creates first in another namespace, with a finalizer of its own, must come through with neither a deletion timestamp nor a stripped finalizer.
- **Crossplane.**
  The go-templating Function turns Healthy, `examples/crossplane-batch-api.yaml` serves `BatchJob`, `examples/crossplane-batch-job.yaml` composes a Job in `gco-jobs` that completes and marks the XR Ready, and an XR in `gco-system` is refused by the namespaced write grant.
  The Crossplane and Crossview fences hold under impersonation, Crossview answers `/api/health`, and teardown runs the installer cleanup (the packages in their own last pass, again without the finalizer-strip fallback) and the applier prune.
- **Dashboards.**
  Both UIs are captured by the code `gco gitops screenshot` and `gco crossplane screenshot` run once their tunnel is up (port-forward, the Argo CD API login and session cookie, headless Chromium from the pinned Playwright) and uploaded as the `platform-addon-dashboards` artifact, the source of `images/argocd-ui.png` and `images/crossview-dashboard.png`.

`test_kind_platform_addons_is_a_real_artifact_test_that_stays_fail_fast` in `tests/test_supply_chain_integrity.py` pins that shape.

### The cost pipeline against the real OpenCost

`integration:kind:cost-pipeline` is the one place the three processes of the cost pipeline meet before a live deploy: Prometheus scrapes the cluster and OpenCost, OpenCost prices allocations from those series, and the cost monitor turns OpenCost's answer into Parquet in S3.
Every other layer checks one of them in isolation —
the unit suite feeds the monitor a hand-written `/allocation/compute` body, the Floci suite proves the S3 write against an OpenCost double, `integration:docker:cost-monitor` boots the image against an unreachable OpenCost, and `integration:kind:cluster-e2e` scales the monitor to zero before its rollouts (no AWS, and the node's CPU goes to the API tiers).
The seams that only break for real — the response shape of the *pinned* OpenCost release, the shipped `charts.yaml` Prometheus wiring and ServiceMonitor, the `allow-cost-monitor-to-opencost` egress rule under an enforcing CNI, and `opencost_returning_data`, the status flag `gco release validate` gates on — used to be exercised for the first time on a real cluster.

The job reuses production artifacts rather than restating them.
The charts are the installer Lambda's — `kube-prometheus-stack` and `opencost` at the `charts.yaml` version, namespace and static values via `validate_helm_charts.py --emit-ref/--emit-values`, prefetched once with bounded retries and installed from the local archive —
and the only overlay is the deploy-time layer `GCORegionalStack._observability_chart_values` / `_opencost_chart_values` inject (the `cdk.json` retention and sizes, the `gco-observability-gp3` class name aliased to kind's local-path provisioner, the cluster id) plus CI-only omissions that sit outside the path under test and are named where they are set:
Grafana, Alertmanager, node-exporter's host root mount, and the OpenCost UI.
The OpenCost values are the stack's own output rather than a copy: `_opencost_chart_values` and the `_chart_tls_proxy_sidecar` it calls are executed from their source, `gco/stacks/regional/helm_values.py` (importing the module would need the `[cdk]` extra and a node runtime for two plain functions) with `cost-monitor:ci` as the image,
so the `opencost-tls-proxy` sidecar, its optional `opencost-tls` Secret volume and the amd64 `nodeSelector` are exactly what a deploy injects; the price-sheet scratch volume joins the stack's `extraVolumes` list because Helm replaces lists.
The monitor is `cost-monitor:ci` from the shipped Dockerfile, rendered from the shipped `34-cost-monitor.yaml` with the production `OPENCOST_BASE_URL`, its `api-tls-proxy` sidecar and every probe untouched (containers picked by name);
as with the queue processor, the two IRSA variables go and static emulator credentials come in, with `AWS_ENDPOINT_URL` set by ClusterIP because botocore addresses a hostname endpoint virtual-hosted-style.
gco-system's shipped policies are applied so the egress rule is a real verdict; one CI-only rule admits `app: cost-monitor` → the emulator namespace on 4566 and nothing else.

Both of the monitor's hops are verified HTTPS, as shipped.
There is no cert-manager in this job, so `post-helm-cost-monitoring-tls.yaml` is rendered the way the applier renders it and split: its `opencost-tls` Service is applied as shipped, and its two Certificates are issued by a CI CA with their own namespaces, Secret names and dnsNames — one CA for both, so the `ca.crt` the monitor projects from `cost-monitor-tls` is what verifies OpenCost's leaf.
OpenCost starts before that Secret exists, as on a fresh cluster, so the step also proves the kubelet fills the optional volume and the sidecar's keypair wait picks the leaf up (a verified `/healthz` through `internal_ssl_context`, run inside the sidecar).
The monitor's own API is then read the way the manifest processor reads it: `curl --cacert` through `svc/cost-monitor` on 8443, verified for the Service's cluster name.

The assertions follow the data: Prometheus reports an `up` OpenCost target and a `node_total_hourly_cost` series (the failure the monitor's data probe exists to catch, asserted at its source); `/internal/status` reaches `opencost_healthy` and `opencost_returning_data` within a bounded wait; `POST /internal/reports` returns a key under `adhoc/region=us-east-1/`,
which the monitor's own `GET` lists, `aws s3api head-object` finds in the emulator, and the monitor's container reads back with the boto3 + pyarrow it wrote with — columns exactly `ALLOCATION_REPORT_FIELDS` (the Glue table contract in `gco/stacks/monitoring_stack.py`), matching row count, every row stamped with the injected cluster id, the `monitoring` namespace present, at least one row priced.
Five probes that run one command and differ only in the client's namespace and labels and the target then prove the policies admit only the TLS hops: the monitor reaches `opencost-tls:9443` but not OpenCost's plaintext 9003, an unlabelled gco-system pod reaches neither, and only a manifest-processor-labelled pod reaches `cost-monitor:8443`.
They run the loaded `cost-monitor:ci` image because a verdict on a TLS port needs a TLS client: "reachable" means a handshake verified against the CI CA answered `/healthz` with 200, "blocked" means the connect timed out, and anything else (a refusal, a DNS failure, a failed verification) fails the step.
`test_kind_cost_pipeline_runs_the_real_monitor_against_the_pinned_charts` in `tests/test_supply_chain_integrity.py` pins that shape.

### The installer's CRD step on a real API server

The helm installer owns the CRDs of the four charts whose `crds/` directories Helm installs once and never upgrades (`skip_crds: true` in `charts.yaml`).
Before each chart's Helm step it applies the pinned, digest-verified files server-side and waits until they are Established (`_apply_chart_crds`), Helm runs with `--skip-crds`, and release validation proves the live CRDs (`_validate_crd_bundles`).
For the CRDs with no release marker (the load balancer controller's `crds.yaml`, JobSet's and KubeRay's), that proof compares each live CRD's versions and every schema keyword except descriptions with the pinned file, which holds only if the API server stores the schemas as applied.
A false mismatch there would fail release validation on every deployment, and the unit tests mock kubectl, so the kind jobs run the installer's own functions against their API servers through `.github/scripts/apply_installer_crds.py`, with each chart's `charts.yaml` entry:

- `integration:kind:cost-pipeline`, step *Apply kube-prometheus-stack's CRDs with the installer's code*: the ten Prometheus Operator CRDs, before `helm install kube-prometheus-stack --skip-crds`.
  The ServiceMonitors and the Prometheus the job reads use them.
- `integration:kind:examples-smoke`, step *Apply the JobSet CRD with the installer's code*, before `helm install kubeflow-trainer --skip-crds`, and again at the start of *Re-run the trainer install as an upgrade (idempotency contract)*, before `helm upgrade --skip-crds`.
  The second run applies over the CRD the running JobSet controller serves and checks it after the chart's first Helm step, as a redeploy does; the TrainJob example's JobSet runs on that CRD.
- `integration:kind:platform-addons`, step *Apply the load balancer controller's and KubeRay's CRDs with the installer's code*: the two Gateway API bundles and `crds.yaml`, and the four Ray CRDs.
  Neither controller runs on kind, so only the CRDs are installed.

Each run prints one line per bundle with its live object and CRD counts, its SHA-256 and the checks it passed, and the handler logs every kubectl call.
A failure is one `::error::<chart>: installer CRD step failed: <message>` line carrying the handler's message.
A schema the API server did not store as applied reads `live <bundle>: <crd> <version> schema differs from the pinned file (N entries missing, M extra; it lacks '<keyword>'), so the CRD is not the pinned release`.
A rejected apply reads `failed to apply <bundle>: <kubectl output>`, and a stalled wait `applied CRDs did not become Established: <kubectl output>`.
A wait that starts before the API server has written a new CRD's first status condition fails at once with `.status.conditions accessor error`; the handler runs it again, a second later, up to five times in all, here as in a deployment.
Only a connection-level download failure retries the chart's step (three attempts, server-side apply being idempotent); anything else fails the step at once.
`tests/test_apply_installer_crds.py` runs the real handler against a recorded kubectl and pins the wiring: every chart the installer owns CRDs for is applied in a kind job, and every `helm install` or `helm upgrade` of a `skip_crds` chart runs with `--skip-crds` after the script applied that chart's CRDs.

## Markdownlint config

Configuration for the `lint:markdownlint:md` job lives in **`.github/config/.markdownlint-cli2.yaml`**. The same file covers three repository-wired CLI surfaces:

- The **GitHub Actions job** (`lint:markdownlint:md` in `workflows/lint.yml`), which runs the same `npm run lint:markdown` from the locked `package-lock.json` graph so CI and local runs execute one dependency set.
- The **pre-commit hook** (`markdownlint-cli2` in `.pre-commit-config.yaml`).
- The local **npm command** (`npm run lint:markdown`).

The vscode-markdownlint extension is not currently configured to read this nested file: `.vscode/settings.json` contains no markdownlint config path.
Do not assume editor diagnostics match CI unless that workspace integration is deliberately added and verified.

The config does two things worth calling out:

1. **Rules** — starts from the markdownlint defaults and disables a few that fire a lot of aesthetic noise against this repo's style (`MD033` inline HTML, `MD036` emphasis-as-heading, `MD041` first-line heading, `MD060` table column style).
   `MD013` (line length) allows 400 characters per line of prose, which is written one sentence per line (see [Documentation Style](../CONTRIBUTING.md#documentation-style)); tables, code blocks and headings are exempt.
   An `overrides` entry turns `MD013` off for the files a generator writes in full (`diagrams/api_specs/*.md` and `diagrams/code_diagrams/README.md`).
   Every override is commented inline so future maintainers can audit the reason.
   `MD044` (proper-names) is intentionally left unconfigured: it does a case-insensitive substring match and mangles legitimate lowercase identifiers that share letters with product names (`cdk.json` becomes `cdk.JSON`, `kubernetes-sigs/karpenter` becomes `Kubernetes-sigs/...`, and so on).
2. **Globs** — the `globs` list targets `**/*.md`; the `ignores` list excludes `cdk.out/`, `build/`, `node_modules/`, Lambda build-staging directories, every tool cache, and `.kiro/` (IDE-local workspace content).
   `gitignore: true` additionally pulls in everything the repo's `.gitignore` already excludes.

To add a new exclusion (e.g. a generated-docs folder), extend the `ignores` list.
To loosen or tighten a rule, adjust the `config:` block — see the [markdownlint rule reference](https://github.com/DavidAnson/markdownlint/blob/main/doc/Rules.md) for the full catalog.

## Running checks locally

Most jobs map to a single command you can run locally. Quick reference:

```bash
# Lint (matches jobs in workflows/lint.yml)
ruff format --check .   # CI lints the whole checkout, not a directory list
ruff check .
yamllint -c .github/config/.yamllint.yml --strict .
python .github/scripts/verify_action_pins.py   # add --verify-upstream to resolve each tag
python .github/scripts/check_version_pins.py   # every copy of a version pin agrees
python3 .github/scripts/use_pinned_npm.py package.json
npm ci --ignore-scripts --no-audit --no-fund
npm run lint:markdown
npm ci --prefix lambda/inference-streaming-proxy --ignore-scripts --no-audit --no-fund
npm --prefix lambda/inference-streaming-proxy test

# Type check (matches lint:mypy:strict and lint:mypy:stacks)
mypy gco/ cli/ gco_mcp/ scripts/ .github/scripts/ service_images/ docs/client-examples/ demo/ --exclude 'gco/stacks/'
mypy gco/stacks/ app.py diagrams/   # requires ".[cdk,typecheck]"
mypy .github/oidc_provider/         # separate run: two modules named "app"

# Unit tests — the whole core suite in one go. CI splits the same set across
# `unit:pytest:core (shard N/M)` jobs and combines coverage in `unit:pytest:core`;
# locally there is no reason to shard.
pytest $(python scripts/split_tests.py --shard 1 --of 1) \
    --cov

# Or run one shard exactly as CI does (coverage floor off; it applies to the
# combined data only)
pytest $(python scripts/split_tests.py --shard 1 --of 2) \
    --cov --cov-report= --cov-fail-under=0

# CDK matrices run serially: concurrent in-process synths race while staging
# shared CDK assets. CI fans cdk-nag configs across separate runners instead.
pytest tests/test_nag_compliance.py

# CDK synth / config matrix (matches unit:cdk:synth and unit:cdk:config-matrix)
cdk synth --quiet
pytest tests/test_cdk_synthesis_matrix.py

# Security (matches security:bandit:sast). Every finding fails; a line that
# is a false positive carries `# nosec Bxxx  # <why>` (see [tool.bandit] in
# pyproject.toml for the three blanket subprocess rules that are skipped).
bandit -r . -c pyproject.toml --severity-level low

# Validate workflow files (matches lint:actionlint:workflows)
actionlint -config-file .github/config/.actionlint.yaml
```

See [`CONTRIBUTING.md`](../CONTRIBUTING.md) for the full contributor setup and dependency management workflow.
