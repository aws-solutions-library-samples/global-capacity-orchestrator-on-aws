# Shared linter & scanner configuration

Configuration for the linters and security scanners that run in CI
(`.github/workflows/`), in pre-commit (`.pre-commit-config.yaml`), and locally.

These files used to sit at the repository root. They were moved here to keep the
root tree small. The tools no longer discover them automatically at the root, so
every consumer now points at them explicitly — each section below says where.

## Table of Contents

- [`.actionlint.yaml`](#actionlintyaml)
- [`.checkov.yaml`](#checkovyaml)
- [`.gitleaks.toml`](#gitleakstoml)
- [`.kics.yaml`](#kicsyaml)
- [`.markdownlint-cli2.yaml`](#markdownlint-cli2yaml)
- [`.npm-audit-ignore`](#npm-audit-ignore)
- [`.pip-audit-ignore`](#pip-audit-ignore)
- [`.trivyignore`](#trivyignore)
- [`.yamllint.yml`](#yamllintyml)
- [`dependency-holds.yaml`](#dependency-holdsyaml)
- [`semgrep-excluded-rules.txt`](#semgrep-excluded-rulestxt)
- [Why `.semgrepignore` is not here](#why-semgrepignore-is-not-here)

## `.actionlint.yaml`

actionlint settings. It declares the `ubuntu-26.04` and `ubuntu-26.04-arm`
runner labels, which the pinned actionlint release predates. Remove the entries
once a release knows them.

- **Used by:** `lint:actionlint:workflows` in `.github/workflows/lint.yml`
  via `actionlint -config-file .github/config/.actionlint.yaml`.

## `.checkov.yaml`

Checkov IaC scan settings — frameworks to scan and globally skipped checks.

- **Used by:** `security:checkov:iac` in `.github/workflows/security.yml`
  via `checkov --config-file .github/config/.checkov.yaml`.

## `.gitleaks.toml`

Gitleaks secret-scanning config — allowlists and path exclusions.

- **Used by:** `security:gitleaks:secrets` in `.github/workflows/security.yml`
  via `gitleaks detect --config .github/config/.gitleaks.toml`.

## `.kics.yaml`

KICS IaC scan settings — severity threshold, excluded query IDs, and output.

- **Used by:** `security:kics:iac` in `.github/workflows/security.yml`
  via `kics scan --config .github/config/.kics.yaml`, which scans `cdk.out`
  and every tracked Dockerfile by its own path (KICS v2.2 reads
  `Dockerfile.*` names as Dockerfiles).
- The job's `--fail-on critical,high` must list the same severities as
  `fail-on` here: a flag on the command line replaces the file's list.

## `.markdownlint-cli2.yaml`

markdownlint-cli2 rule set, globs, and ignores for Markdown linting.

- **Used by:** `lint:markdownlint:md` in `.github/workflows/lint.yml`
  (the action's `config:` input) and the `markdownlint-cli2` pre-commit hook
  (`--config`). The VS Code markdownlint extension can be pointed at this path
  too.

## `.npm-audit-ignore`

Exact, dated npm advisory suppressions scoped to one package graph, package,
advisory ID, and installed node path. The file documents each risk decision and
its upstream remediation tracker; entries expire inclusively and cannot hide
additional findings.

- **Used by:** `security:npm-audit:all-packages` in
  `.github/workflows/security.yml`. `.github/scripts/check_npm_audit.py`
  validates npm's JSON report, rejects expired or stale entries, and fails on
  every unmatched vulnerability of moderate severity or above. The
  "depends on vulnerable versions of X" records npm derives when X has no
  fixed version in range take no entry of their own: they clear once X is
  suppressed, and are named in the job log when they do.

## `.pip-audit-ignore`

Dated, justified pip-audit CVE suppressions. pip-audit has no native ignore
file, so this is a project convention expanded into `--ignore-vuln` flags.

- **Used by:** `security:pip-audit:deps` in `.github/workflows/security.yml`.
  `.github/scripts/check_pip_audit_ignore.py` validates that every entry carries
  an unexpired `exp:YYYY-MM-DD` marker.

## `.trivyignore`

Dated, justified Trivy CVE suppressions (one ID per line).

- **Used by:** the `security:trivy:*` jobs in `.github/workflows/security.yml`
  and the weekly `.github/workflows/cve-scan.yml`, via
  `trivy ... --ignorefile .github/config/.trivyignore`.

## `.yamllint.yml`

yamllint rule overrides — line length, indentation, and ignored paths.

- **Used by:** `lint:yamllint:yaml` in `.github/workflows/lint.yml` via
  `yamllint -c .github/config/.yamllint.yml`, and the `yamllint` pre-commit hook.

## `dependency-holds.yaml`

The deliberate holds of the monthly dependency scan: one entry per version the
project has decided not to take yet (the report surface, the row's subject,
the held version, a reason, a clearing condition, a link to the reasoning in
`docs/MAINTENANCE.md`, and a `review_by` date). A row a hold covers is
reported as held, not as drift, until the review date passes. The file's
header comment documents every key.

- **Used by:** `.github/scripts/dependency_scan.py` (the `deps-scan` workflow
  and `gco deps scan`), through `load_dependency_holds` in
  `.github/scripts/lib_dependency_scan.py`. `tests/test_dependency_holds.py`
  validates its schema, dates, surfaces and links without comparing a date
  with today.

## `semgrep-excluded-rules.txt`

Repo-wide semgrep rule suppressions — one rule ID per line, with rationale.
**Currently empty.** Two entries have been retired, and the file records why:
`github-actions-mutable-action-tag`, once every third-party action was pinned
to a commit SHA (see [Action pinning](../CI.md#action-pinning)), and
`insufficient-ec-key-size`, once GCO's backend TLS root and in-cluster CA moved
from ECDSA P-256 to P-384, the minimum that rule has enforced since December
2026. The file stays in place because `run_semgrep.py` degrades to "no
excludes" when it is absent, and an empty-but-present list is the reviewable
home for a future suppression.

- **Used by:** `security:semgrep:sast` in `.github/workflows/security.yml`
  through `.github/scripts/run_semgrep.py`, which expands each line into a
  `--exclude-rule` flag. Keeping the IDs in a data file (like `.trivyignore`)
  keeps suppressions reviewable instead of buried in pipeline YAML.

## Why `.semgrepignore` is not here

`.semgrepignore` stays at the repository root on purpose. Semgrep discovers it
only from the scan root and dropped the override that used to point it elsewhere
(`SEMGREP_R2C_INTERNAL_EXPLICIT_SEMGREPIGNORE`, removed in v1.111.0). Moving it
would silently disable its path exclusions, so it stays at the root next to
`.gitignore`.
