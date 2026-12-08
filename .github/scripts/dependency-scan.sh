#!/usr/bin/env bash
# =============================================================================
# dependency-scan.sh — check Python, Node.js, Docker, Helm, and EKS versions
# =============================================================================
#
# Invoked by .github/workflows/deps-scan.yml (monthly schedule).
#
# Checks for drift across:
#
#   - Python packages pinned in pyproject.toml
#   - Docker images referenced from workflows, K8s manifests, examples,
#     local live-validation manifests, and Helm chart values, and the
#     default images pinned in gco/stacks/default_images.json
#   - Helm chart versions from charts.yaml
#   - EKS add-on versions from gco/stacks/constants.py (AWS creds)
#   - EKS Kubernetes minor from cdk.json (AWS creds)
#   - Aurora PostgreSQL engine versions (AWS creds)
#   - ElastiCache Valkey major engine version (AWS creds)
#   - Dashboard Region coordinates: the REGION_COORDINATES table in
#     cli/dashboard/regions.py against the public Region list in SSM
#     (/aws/service/global-infrastructure/regions), both ways (AWS creds)
#   - EMR Serverless release labels (AWS creds)
#   - Bedrock default model ids from cdk.json
#     context.bedrock.mission_default_model_id (Mission sampling),
#     context.bedrock.capacity_advisor_default_model_id (capacity advisor),
#     context.bedrock.claude_code_default_model_id (Claude Autopilot),
#     context.bedrock.codex_default_model_id (Codex Autopilot),
#     context.bedrock.opencode_default_model_id (OpenCode Autopilot),
#     context.bedrock.embedding_model_id (Mission memory), and
#     context.vector_store.embedding_model_id (workload RAG corpus), each
#     compared against the newest same-family release — inference profiles
#     for the generation keys, EMBEDDING foundation models for the embedding
#     keys (AWS creds)
#   - Accelerator catalog and Karpenter NodePool policy (offline), plus live
#     NVIDIA GPU / AWS Neuron EC2 catalog drift across enabled Regions (AWS creds)
#   - HyperPod health-monitoring agent: the two DaemonSets' instance-type
#     lists in 51-hyperpod-health-monitoring-agent.yaml, the agent image tag
#     and the per-Region ECR accounts in gco/hyperpod_config.py, against the
#     HyperPod team's chart in aws/sagemaker-hyperpod-cli (public raw files,
#     no AWS creds, no GitHub API quota)
#   - Dockerfile.dev ARG pins (Node LTS major, npm, CDK CLI, kubectl,
#     AWS CLI v2, Docker CLI, Docker Buildx, uv), the immutable AWS CLI
#     runtime image in gco/services/inference_monitor_deployments.py and the
#     immutable TLS sidecar image in gco/services/inference_monitor_tls.py —
#     public registries, no AWS creds needed
#   - GCO Autopilot pins from cli/autopilot.py: CLAUDE_CODE_VERSION,
#     CODEX_VERSION and OPENCODE_VERSION install pins vs their npm latest
#     dist-tags, plus companion MCP server liveness (missing/deprecated/yanked
#     on npm or PyPI) — public endpoints, no AWS creds needed
#   - Pre-commit hook revisions in .pre-commit-config.yaml compared
#     against the latest tag published upstream (GitHub API)
#   - CDK enum constants from gco/stacks/constants.py compared against the
#     installed aws-cdk-lib (LAMBDA_PYTHON_RUNTIME, LAMBDA_NODEJS_RUNTIME;
#     the Aurora engine is a plain version string checked against live RDS)
#   - Latest stable Python release from endoflife.date — public endpoint
#   - NVIDIA Run:ai API contract: the routes and fields `gco capacity runai`
#     reads (gco/config/runai_api_contract.json) against every published API
#     reference version from the contract's minimum, plus latest — public
#     endpoint, no credentials
#   - CI tooling the workflows install by hand: Trivy (the install-trivy
#     composite action's version default),
#     actionlint (ACTIONLINT_VERSION), pip-audit (PIP_AUDIT_VERSION), cfn-lint
#     (CFN_LINT_VERSION), Helm and kubectl (HELM_VERSION /
#     KUBECTL_VERSION), kubeconform (KUBECONFORM_VERSION), Calico
#     (CALICO_VERSION), Metrics Server (METRICS_SERVER_VERSION), kind + its
#     node image, the Crossplane function-go-templating package
#     post-helm-crossplane.yaml installs, and the datreeio/CRDs-catalog
#     commit validate_k8s_manifests.py reads CRD schemas at (against the
#     catalog's main head) — public endpoints, no AWS creds
#   - Version consistency: every copy of a pin agreeing with the others
#     (.github/scripts/check_version_pins.py, which lint:pins:consistency
#     also runs on every pull request), every owned npm graph's
#     lockfile/Dependabot coverage, and the SageMaker HyperPod EKS minor
#     against cdk.json (AWS creds)
#   - Base-image security epochs (APT_SECURITY_EPOCH / DNF_SECURITY_EPOCH)
#     older than SECURITY_EPOCH_STALE_DAYS
#   - Suppression expiries: .trivyignore / .pip-audit-ignore /
#     .npm-audit-ignore entries expiring within SUPPRESSION_EXPIRY_WARN_DAYS
#     (before the CI validator hard-fails)
#   - Lockfile freshness: direct deps in pyproject.toml missing from or pinned
#     differently in requirements-lock.txt
#
# Ports the `.dependency-scan-script` YAML anchor from the retired
# GitLab pipeline into a standalone shell script. Two behavior changes:
#
# 1. Workflow file input. The GitLab version grepped `.gitlab-ci.yml` for
#    CI image tags. This version scans every file under
#    `$WORKFLOWS_DIR` (default: `.github/workflows`).
# 2. Reporting. The GitLab version POSTed directly to the GitLab issues
#    API. This version writes a Markdown report to a file and emits
#    `has_drift=true|false`, `scan_complete=true|false`, and `report_path=…`
#    on $GITHUB_OUTPUT so the calling workflow can manage a rolling issue.
#
# Environment inputs:
#   WORKFLOWS_DIR    default: .github/workflows
#   CDK_ENUM_PYTHON  default: python3; the interpreter whose aws-cdk-lib the
#                    CDK enum check reads
#
# Outputs (via $GITHUB_OUTPUT):
#   has_drift     "true" when any version is outdated, else "false"
#   scan_complete "false" when any check fails or is explicitly skipped,
#                 else "true"
#   report_path   path to the Markdown report (only set when has_drift=true)
# =============================================================================
set -uo pipefail

WORKFLOWS_DIR="${WORKFLOWS_DIR:-.github/workflows}"
REPORT_FILE="$(mktemp -t dep-scan-XXXXXX.md 2>/dev/null || mktemp --suffix=.md)"
# The same findings as JSON, for anything that acts on them without parsing
# prose (see the "Machine-readable findings" helpers in lib_dependency_scan.sh).
# Written on every run, drift or not, next to the Markdown report.
FINDINGS_FILE="${REPORT_FILE%.md}.json"
FINDINGS_SURFACES="$(mktemp)"
INCOMPLETE_REASONS_FILE="$(mktemp -t dep-scan-incomplete-XXXXXX 2>/dev/null || mktemp)"

# Persist incomplete reasons to a file because many checks run in pipeline
# subshells. A shell variable assignment made there would be lost, while an
# append to this channel survives and is consumed by the final completeness
# predicate. Messages go to stderr so they cannot corrupt command substitutions.
mark_scan_incomplete() {
  local reason="$1"
  printf '%s\n' "$reason" >> "$INCOMPLETE_REASONS_FILE"
  echo "  INCOMPLETE: $reason" >&2
}

join_scan_incomplete_reasons() {
  sort -u "$INCOMPLETE_REASONS_FILE" \
    | awk 'BEGIN { first = 1 } { if (!first) printf "; "; printf "%s", $0; first = 0 } END { print "" }'
}

# Source shared functions (also used by BATS tests)
SCAN_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=.github/scripts/lib_dependency_scan.sh
source "${SCAN_SCRIPT_DIR}/lib_dependency_scan.sh"

# ---------------------------------------------------------------------------
# Report helpers
#
# Small Markdown emitters shared by every section of the drift report so the
# table formatting lives in one place — previously each section hand-rolled
# its own ``| … |`` header + separator, which drifted as sections were added.
# ``emit_md_table`` turns a pipe-delimited results file into a GitHub table;
# ``md_anchor`` builds the in-page heading slug the top-of-report summary
# links to.
#
# Thresholds for the recurring-hygiene checks. Tunable in one place:
#   SUPPRESSION_EXPIRY_WARN_DAYS  surface .trivyignore / .pip-audit-ignore /
#                                 .npm-audit-ignore entries expiring within
#                                 this many days
#                                 (the CI validator still hard-fails on the
#                                 day itself — this is the early warning).
#   SECURITY_EPOCH_STALE_DAYS     flag a Dockerfile APT/DNF security epoch
#                                 older than this many days.
# ---------------------------------------------------------------------------
SUPPRESSION_EXPIRY_WARN_DAYS="${SUPPRESSION_EXPIRY_WARN_DAYS:-30}"
SECURITY_EPOCH_STALE_DAYS="${SECURITY_EPOCH_STALE_DAYS:-45}"

# md_anchor <title> — GitHub heading slug (lowercase, punctuation dropped,
# spaces → hyphens). Close enough to GitHub's own algorithm for the
# summary-table links to resolve.
md_anchor() {
  printf '%s' "$1" \
    | tr '[:upper:]' '[:lower:]' \
    | sed -E 's/[^a-z0-9 -]//g; s/ /-/g'
}

# emit_md_table <header> <results-file> [wrap]
#
#   <header>       pipe-delimited column labels, e.g. "Package|Current|Latest"
#   <results-file> file of pipe-delimited rows with the same column count
#   [wrap]         when "code", every non-empty cell is wrapped in backticks
#
# Prints a GitHub-flavoured Markdown table. With no wrap, cells are emitted
# verbatim, so a caller that wants a link in a cell just writes the
# ``[text](url)`` markdown straight into the results file.
emit_md_table() {
  local header="$1" file="$2" wrap="${3:-}"
  local -a cells cols
  IFS='|' read -r -a cells <<< "$header"
  local head="|" sep="|" c
  for c in "${cells[@]}"; do
    head+=" ${c} |"
    sep+="---|"
  done
  printf '%s\n%s\n' "$head" "$sep"
  while IFS='|' read -r -a cols; do
    [ "${#cols[@]}" -eq 0 ] && continue
    local row="|" cell
    for cell in "${cols[@]}"; do
      if [ "$wrap" = "code" ] && [ -n "$cell" ]; then
        row+=" \`${cell}\` |"
      else
        row+=" ${cell} |"
      fi
    done
    printf '%s\n' "$row"
  done < "$file"
}

# days_until <YYYY-MM-DD> — integer days from today to the given date
# (negative when the date is in the past). Empty output on a malformed date.
days_until() {
  python3 -c "
import datetime, sys
try:
    d = datetime.date.fromisoformat(sys.argv[1])
except Exception:
    sys.exit(0)
print((d - datetime.date.today()).days)
" "$1" 2>/dev/null
}

# days_since <YYYY-MM-DD> — integer days from the given date to today
# (negative when the date is in the future). Empty output on a malformed date.
days_since() {
  python3 -c "
import datetime, sys
try:
    d = datetime.date.fromisoformat(sys.argv[1])
except Exception:
    sys.exit(0)
print((datetime.date.today() - d).days)
" "$1" 2>/dev/null
}

# ---------------------------------------------------------------------------
# Python packages
#
# We run ``pip list --outdated`` on the installed interpreter, but
# filter the JSON result down to packages we pin *directly* in
# ``pyproject.toml::[project.dependencies]`` or the
# ``[project.optional-dependencies]`` groups. Every other outdated
# entry is a transitive dependency — its version is controlled by
# something we pin (``jsii``, ``aws-cdk-lib``, ``fastmcp``,
# ``botocore``, …) and bumping it ourselves either does nothing or
# breaks the resolver. Leaving those entries in the monthly scan
# report was creating noise: the operator had no action to take on
# them beyond "wait for upstream". Filter them out so the report
# only lists packages we can act on.
#
# The ``[build-system]`` requires pins (the exact-pinned build backend)
# are appended to the same surface below via a direct PyPI lookup — pip
# resolves them inside build isolation, so ``pip list`` never sees them.
# ---------------------------------------------------------------------------
echo "=== Checking for outdated Python dependencies ==="

# Install the project with EVERY optional-dependency group, not just the
# base dependencies: ``pip list --outdated`` can only report packages that
# are installed, so a base-only install silently dropped pins that live
# exclusively in an extras group (``aws-cdk-lib`` in ``cdk``, ``playwright``
# in ``diagrams``, ``mypy`` in ``typecheck``, ...) even though
# ``extract_direct_python_deps`` already includes them in the direct-pin
# filter below. Groups are enumerated from pyproject.toml so a new extras
# group joins the surface automatically; if enumeration fails, fall back to
# the old base-only install rather than dropping the report section.
PYTHON_EXTRAS="$(extract_python_extras pyproject.toml | paste -sd, -)"
if [ -z "$PYTHON_EXTRAS" ]; then
  mark_scan_incomplete "Could not enumerate optional dependency groups from pyproject.toml."
fi
if [ -n "$PYTHON_EXTRAS" ]; then
  echo "Installing with extras: [${PYTHON_EXTRAS}]"
  if ! pip install -e ".[${PYTHON_EXTRAS}]" --quiet --root-user-action=ignore; then
    mark_scan_incomplete "Python dependency installation failed."
  fi
else
  if ! pip install -e . --quiet --root-user-action=ignore; then
    mark_scan_incomplete "Python dependency installation failed and optional groups could not be enumerated."
  fi
fi
if ! OUTDATED_RAW="$(pip list --outdated --format=json)"; then
  mark_scan_incomplete "pip list --outdated failed."
  OUTDATED_RAW="[]"
elif ! printf '%s' "$OUTDATED_RAW" | jq -e 'type == "array"' >/dev/null 2>&1; then
  mark_scan_incomplete "pip list --outdated returned malformed JSON."
  OUTDATED_RAW="[]"
fi

# Build a newline-separated list of PEP-503-normalised direct-dep names.
# An empty list disables the filter so we never silently hide drift when
# the TOML parse breaks. In practice the file always parses — we just
# can't risk a dropped report section.
DIRECT_DEPS="$(extract_direct_python_deps pyproject.toml)"
if [ -z "$DIRECT_DEPS" ]; then
  mark_scan_incomplete "Could not parse direct Python dependencies from pyproject.toml."
fi

if ! OUTDATED="$(printf '%s' "$OUTDATED_RAW" | python3 -c "
import json, re, sys
raw = sys.stdin.read()
direct = set(
    line.strip() for line in '''$DIRECT_DEPS'''.splitlines() if line.strip()
)
try:
    data = json.loads(raw) if raw else []
except json.JSONDecodeError:
    raise SystemExit(1)
if direct:
    data = [
        e for e in data
        if re.sub(r'[-_.]+', '-', e.get('name', '')).lower() in direct
    ]
print(json.dumps(data))
")"; then
  mark_scan_incomplete "Could not parse or filter pip's outdated-package response."
  OUTDATED="[]"
fi

# Build-backend pins ([build-system] requires) are Python dependencies
# too, but they are invisible to ``pip list --outdated``: pip resolves
# them inside build isolation, not in this venv (a Python 3.14 venv does
# not even ship setuptools). Compare each exact pin against its PyPI
# latest and report it through the same Python-packages surface as every
# other pyproject pin. Non-exact entries are skipped here;
# check_version_pins.py (Version Consistency) reports those.
BUILD_SYSTEM_PINS="$(extract_build_system_pins pyproject.toml)"
if [ -z "$BUILD_SYSTEM_PINS" ]; then
  mark_scan_incomplete "Could not parse [build-system] requirements from pyproject.toml."
else
  while IFS='|' read -r bs_name bs_version _; do
    # Only exact pins are compared; non-exact entries surface through
    # the version-consistency policy check instead.
    if [ -z "$bs_name" ] || [ -z "$bs_version" ]; then
      continue
    fi
    if ! bs_latest="$(curl -fsSL --max-time 15 "${SCAN_CURL_RETRY[@]}" \
      "https://pypi.org/pypi/${bs_name}/json" 2>/dev/null \
      | jq -r '.info.version // empty' 2>/dev/null)" || [ -z "$bs_latest" ]; then
      mark_scan_incomplete "PyPI lookup failed or returned an invalid version for build dependency ${bs_name}."
      continue
    fi
    if [ "$(compare_semver "$bs_version" "$bs_latest")" = "newer" ]; then
      OUTDATED="$(echo "$OUTDATED" | jq \
        --arg name "$bs_name" --arg cur "$bs_version" --arg latest "$bs_latest" \
        '. + [{"name": $name, "version": $cur, "latest_version": $latest}]')"
    fi
  done <<< "$BUILD_SYSTEM_PINS"
fi

PYTHON_COUNT="$(echo "$OUTDATED" | jq 'length')"
if [ "$PYTHON_COUNT" -eq 0 ]; then
  echo "All Python dependencies are up to date."
  PYTHON_OUTDATED=""
else
  echo "Found $PYTHON_COUNT outdated Python package(s) (direct dependencies only — transitive bumps are upstream's job)"
  echo "$OUTDATED" | jq -r '.[] | "  - \(.name): \(.version) -> \(.latest_version)"'
  PYTHON_OUTDATED="$OUTDATED"
fi

# ---------------------------------------------------------------------------
# npm packages (every repository-owned graph)
# ---------------------------------------------------------------------------
# Direct npm dependencies never had a drift surface of their own: aws-cdk and
# markdownlint-cli2 only leaked into the report indirectly (via the
# Dockerfile.dev ARG and the pre-commit hook rev), and the
# inference-streaming-proxy's @aws-sdk clients were reported nowhere at all.
# This walks the same repository-owned graphs the npm package-management
# check validates and compares each exact direct pin against the registry's
# ``latest`` dist-tag — the npm analogue of the Python Packages surface.
echo ""
echo "=== Checking for outdated npm packages ==="

NPM_RESULTS="$(mktemp)"
NPM_COUNT=0

NPM_PACKAGE_DIRS="$(list_npm_package_dirs .)"
if [ -z "$NPM_PACKAGE_DIRS" ]; then
  mark_scan_incomplete "Could not enumerate repository-owned npm package manifests."
fi
while IFS= read -r package_dir; do
  [ -n "$package_dir" ] || continue
  manifest="${package_dir}/package.json"
  package_pins="$(extract_npm_direct_pins "$manifest")"
  if [ -z "$package_pins" ]; then
    mark_scan_incomplete "Could not parse exact npm dependency pins from ${manifest}."
    continue
  fi
  while IFS='|' read -r pkg_name pkg_version; do
    [ -n "$pkg_name" ] || continue
    # Scoped names carry a '/', which must be encoded in the registry URL.
    encoded_name="$(printf '%s' "$pkg_name" | sed 's|/|%2F|g')"
    if ! pkg_latest="$(curl -fsSL --max-time 15 "${SCAN_CURL_RETRY[@]}" \
      "https://registry.npmjs.org/${encoded_name}/latest" 2>/dev/null \
      | jq -r '.version // empty' 2>/dev/null)" || [ -z "$pkg_latest" ]; then
      mark_scan_incomplete "npm registry lookup failed or returned an invalid version for ${pkg_name}."
      continue
    fi
    if [ "$(compare_semver "$pkg_version" "$pkg_latest")" = "newer" ]; then
      echo "  - ${package_dir}: ${pkg_name} ${pkg_version} -> ${pkg_latest}"
      echo "${package_dir}|${pkg_name}|${pkg_version}|${pkg_latest}" >> "$NPM_RESULTS"
    fi
  done <<< "$package_pins"
done <<< "$NPM_PACKAGE_DIRS"

NPM_COUNT="$(wc -l < "$NPM_RESULTS" | tr -d ' ')"
if [ "$NPM_COUNT" -eq 0 ]; then
  echo "All npm direct dependencies are up to date."
else
  echo "Found $NPM_COUNT outdated npm package pin(s) across the owned graphs"
fi

# ---------------------------------------------------------------------------
# Docker image tags
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking for outdated Docker images ==="

DOCKER_RESULTS="$(mktemp)"
ALL_IMAGES="$(mktemp)"

check_image() {
  local image="$1"
  local current_tag="$2"

  # Only handle semver tags
  if ! is_semver_tag "$current_tag"; then
    return
  fi
  # Skip images we build in this project
  if is_project_image "$image"; then
    return
  fi

  local parsed registry repo
  parsed="$(parse_image_registry "$image")"
  registry="$(echo "$parsed" | cut -d'|' -f1)"
  repo="$(echo "$parsed" | cut -d'|' -f2)"

  # Fetch and filter separately. A registry/network failure marks the scan
  # incomplete, while "the registry answered and nothing newer exists in
  # this variant family" is an up-to-date pin. The previous single pipeline
  # conflated the two under pipefail: the strict bare-semver grep matched
  # nothing for suffix-tagged repositories (…-py3, …-cuda…, …-ubuntu…), so
  # they reported "tag lookup failed" every month even though the registry
  # was fine.
  local raw_tags=""
  if ! raw_tags="$(skopeo list-tags "${SCAN_SKOPEO_RETRY[@]}" "docker://${registry}/${repo}" 2>/dev/null \
    | jq -r '.Tags[]' 2>/dev/null)" || [ -z "$raw_tags" ]; then
    mark_scan_incomplete "Container registry tag lookup failed for ${registry}/${repo}."
    return
  fi

  local latest_tag line_tag=""
  latest_tag="$(printf '%s\n' "$raw_tags" | newer_same_variant_tag "$current_tag")" || latest_tag=""

  if [ -n "$latest_tag" ]; then
    # The newest tag in the pin's own major.minor line too, so a held line
    # (Python by .python-version, MariaDB's long-term release) still shows
    # the patch it can take beside the newest overall.
    line_tag="$(printf '%s\n' "$raw_tags" | newer_same_variant_tag "$current_tag" 2)" || line_tag=""
    if [ -n "$line_tag" ] && [ "$line_tag" != "$latest_tag" ]; then
      echo "  - ${image}:${current_tag} -> ${latest_tag} (newest in its line: ${line_tag})"
    else
      echo "  - ${image}:${current_tag} -> ${latest_tag}"
    fi
    echo "${image}|${current_tag}|${latest_tag}|${line_tag}" >> "$DOCKER_RESULTS"
    return
  fi

  # No newer family member. If the pinned tag itself is no longer listed,
  # the pin points at something the registry stopped advertising (renamed
  # variant scheme, withdrawn tag) — that deserves eyes, not silence.
  # tag_listed reads the list from an argument, not a printf pipe: under
  # pipefail, grep -q's early exit gave printf SIGPIPE on large tag lists
  # and inverted "tag present" into a false INCOMPLETE (2026-09 scan).
  if ! tag_listed "$current_tag" "$raw_tags"; then
    mark_scan_incomplete "Pinned tag ${current_tag} is no longer listed by ${registry}/${repo}."
  fi
}

# Collect image:tag pairs from workflow files (bare `image:` references in
# container specs and `uses: …@sha` are handled by Dependabot; here we look
# for free-form image references in run steps).
echo "Checking workflow files in $WORKFLOWS_DIR..."
if [ -d "$WORKFLOWS_DIR" ]; then
  grep -rhoE "image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+" "$WORKFLOWS_DIR" 2>/dev/null \
    | sed 's/image: //' >> "$ALL_IMAGES" || true
  grep -rhoE "[a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+" "$WORKFLOWS_DIR" 2>/dev/null \
    | grep -E '^(alpine|hadolint|koalaman|semgrep|bridgecrew|checkmarx|trufflesecurity|zricethezav|aquasec|bats|python):' \
    | sed 's/[[:space:]]*$//' >> "$ALL_IMAGES" || true
fi

echo "Checking K8s manifest images..."
grep -rhoE "image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+" lambda/kubectl-applier-simple/manifests/ 2>/dev/null \
  | grep -v '{{' | sed 's/image: //' >> "$ALL_IMAGES" || true

echo "Checking example manifest images..."
grep -rhoE "image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+" examples/ 2>/dev/null \
  | sed 's/image: //' >> "$ALL_IMAGES" || true

echo "Checking local live-validation manifest images..."
grep -rhoE "image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+" scripts/live_release_validation/manifests/ 2>/dev/null \
  | sed 's/image: //' >> "$ALL_IMAGES" || true

echo "Checking Helm chart value images..."
# Registry-aware walk over every charts.yaml values block (see
# extract_chart_value_images in lib_dependency_scan.sh — moved there so BATS
# exercises the real logic). charts.yaml always pins values images, so an
# empty result means the parse broke — surface that as an incomplete scan
# rather than silently dropping the sweep.
CHART_VALUE_IMAGES="$(extract_chart_value_images lambda/helm-installer/charts.yaml)"
if [ -n "$CHART_VALUE_IMAGES" ]; then
  printf '%s\n' "$CHART_VALUE_IMAGES" >> "$ALL_IMAGES"
else
  mark_scan_incomplete "Could not parse Helm chart value images."
fi

# Default images — the vLLM (also the Mooncake default), SGLang and Triton
# serving images, the example Jobs' base images and the PyTorch, Ray and
# MariaDB images, pinned once in
# gco/stacks/default_images.json. That file is invisible to Dependabot (docker
# ecosystem) and to the manifest/workflow sweeps above, and the examples only
# hold copies of it, so read the pins here: a newer upstream release shows up
# in the monthly drift report, the cue to bump the pin and run
# scripts/sync_image_refs.py --write.
echo "Checking default images (gco/stacks/default_images.json)..."
DEFAULT_IMAGE_REFS="$(extract_default_images gco/stacks/default_images.json)"
if [ -n "$DEFAULT_IMAGE_REFS" ]; then
  printf '%s\n' "$DEFAULT_IMAGE_REFS" >> "$ALL_IMAGES"
else
  mark_scan_incomplete "Could not read the default images from gco/stacks/default_images.json."
fi

# The model-sync init container uses an official AWS CLI image pinned by both
# version and manifest-list digest. Strip only the digest for the registry tag
# lookup; the offline provenance contract separately requires the digest.
echo "Checking AWS CLI runtime image (gco/services/inference_monitor_deployments.py)..."
AWS_CLI_RUNTIME_IMAGE="$(extract_python_string_constant \
  AWS_CLI_IMAGE gco/services/inference_monitor_deployments.py)"
# check_pinned_digest <repo:tag@sha256:digest> <origin label> [sweep]
#
# Shared digest-freshness check for every digest-pinned image the repository
# commits: verify the tag's currently published manifest-list digest still
# equals the committed one. A moved digest is a drift row (the tag was
# re-pushed upstream — the pin is stale); an unreachable registry or an
# implausible response marks the scan incomplete. The tag also joins the
# image sweep below unless <sweep> is ``no``, for a pin whose release drift
# another section already reports (the Crossplane Function package's GitHub
# release check), so the same release is not reported twice.
check_pinned_digest() {
  local pinned_ref="$1" origin="$2" sweep="${3:-yes}" parts repository tag committed published
  if ! parts="$(split_pinned_image_ref "$pinned_ref")"; then
    mark_scan_incomplete "Could not parse an immutable image reference from ${origin}."
    return
  fi
  repository="$(echo "$parts" | cut -d'|' -f1)"
  tag="$(echo "$parts" | cut -d'|' -f2)"
  committed="$(echo "$parts" | cut -d'|' -f3)"
  if [ "$sweep" != "no" ]; then
    printf '%s:%s\n' "$repository" "$tag" >> "$ALL_IMAGES"
  fi

  if ! published="$(published_manifest_digest "${repository}:${tag}")"; then
    mark_scan_incomplete "Container manifest lookup failed for ${repository}:${tag}."
    return
  fi
  if [ "$committed" != "$published" ]; then
    echo "  - ${repository}:${tag}: committed digest does not match the tag (${origin})"
    echo "${repository}|${tag}@${committed}|${tag}@${published}|" >> "$DOCKER_RESULTS"
  fi
}

if [[ "$AWS_CLI_RUNTIME_IMAGE" =~ ^[^@]+:[^@]+@sha256:[0-9a-f]{64}$ ]]; then
  check_pinned_digest "$AWS_CLI_RUNTIME_IMAGE" "gco/services/inference_monitor_deployments.py"
else
  mark_scan_incomplete "Could not parse an immutable AWS_CLI_IMAGE from gco/services/inference_monitor_deployments.py."
fi

# The TLS sidecar of every managed model pod runs the official Python image
# from Amazon ECR Public's mirror, pinned by tag and image-index digest the
# same way. The Slurm smoke Job pins the same tag and digest from Docker Hub
# (check_version_pins.py fails a pull request that moves one copy alone), but
# the pods pull the mirror's, so the digest is checked against the mirror's
# tag, and that tag joins the sweep like the AWS CLI image's.
echo "Checking the endpoint TLS sidecar image (gco/services/inference_monitor_tls.py)..."
TLS_PROXY_IMAGE="$(extract_python_string_constant \
  ENDPOINT_TLS_PROXY_IMAGE gco/services/inference_monitor_tls.py)"
if [[ "$TLS_PROXY_IMAGE" =~ ^[^@]+:[^@]+@sha256:[0-9a-f]{64}$ ]]; then
  check_pinned_digest "$TLS_PROXY_IMAGE" "gco/services/inference_monitor_tls.py"
else
  mark_scan_incomplete "Could not parse an immutable ENDPOINT_TLS_PROXY_IMAGE from gco/services/inference_monitor_tls.py."
fi

# The live-validation smoke manifests pin every image by tag AND manifest-list
# digest (tests/test_live_release_validation.py enforces the shape). The tag
# half already rides the normal drift check above; this pass keeps the digest
# half honest too, so an upstream same-tag re-push shows up as drift instead
# of silently diverging from what a validation run would actually pull.
echo "Checking live-validation smoke image digests (scripts/live_release_validation/manifests)..."
SMOKE_PINNED_REFS="$(grep -rhoE \
  "image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+@sha256:[0-9a-f]{64}" \
  scripts/live_release_validation/manifests/ 2>/dev/null | sed 's/^image: //' | sort -u)"
if [ -z "$SMOKE_PINNED_REFS" ]; then
  mark_scan_incomplete "No digest-pinned smoke images found under scripts/live_release_validation/manifests/."
else
  while read -r pinned_ref; do
    [ -z "$pinned_ref" ] && continue
    check_pinned_digest "$pinned_ref" "live-validation smoke manifest"
  done <<< "$SMOKE_PINNED_REFS"
fi

# The Crossplane Function package post-helm-crossplane.yaml installs is pinned
# by release tag AND image-index digest, because Crossplane re-resolves a bare
# tag against the registry on every reconcile. Its release drift is the GitHub
# release check's (CI tooling, below), so it stays out of the tag sweep; this
# pass keeps the digest bound to the tag it names.
echo "Checking the Crossplane function package digest (post-helm-crossplane.yaml)..."
FUNCTION_PACKAGE_REFS="$(extract_crossplane_function_packages \
  lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml function-go-templating)"
if [ -z "$FUNCTION_PACKAGE_REFS" ]; then
  mark_scan_incomplete "Could not parse the Crossplane function-go-templating package from post-helm-crossplane.yaml."
else
  while read -r package_ref; do
    check_pinned_digest "$package_ref" "lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml" no
  done <<< "$FUNCTION_PACKAGE_REFS"
fi

# The kind node image CI boots its clusters from is pinned by tag AND digest:
# kind rebuilds and re-pushes the same version tag for every kind release, so
# the tag alone names a different image after each one. A newer patch within
# the pinned minor is the CI tooling check's (below), which also reports a
# pin that carries no digest; this pass keeps the digest bound to the tag it
# names, out of the tag sweep for the same reason as the Function package.
echo "Checking the kind node image digest (integration-tests.yml)..."
KIND_NODE_IMAGE_REF="$(extract_kind_pins .github/workflows/integration-tests.yml | awk -F'|' '$1=="kind-node"{print $2}' | head -1)"
if split_pinned_image_ref "$KIND_NODE_IMAGE_REF" >/dev/null; then
  check_pinned_digest "$KIND_NODE_IMAGE_REF" ".github/workflows/integration-tests.yml KIND_NODE_IMAGE" no
fi

# Every other image the workflows run (the security and lint scanners, the
# Floci emulator) is pinned by tag AND manifest-list digest, so a re-pushed tag
# cannot change what a gate runs with no diff here
# (tests/test_supply_chain_integrity.py requires the shape). This pass keeps
# each digest bound to its tag, and the tag joins the sweep: the free-form
# scan above only recognizes bare names such as alpine:<tag>, never the
# <namespace>/<repo>:<tag> the scanner images use. The kind node image has its
# own pass above.
echo "Checking workflow image digests ($WORKFLOWS_DIR)..."
WORKFLOW_PINNED_REFS="$(grep -rhoE "[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}" \
  "$WORKFLOWS_DIR" 2>/dev/null | grep -v '^kindest/node:' | sort -u)"
while read -r pinned_ref; do
  [ -z "$pinned_ref" ] && continue
  check_pinned_digest "$pinned_ref" "$WORKFLOWS_DIR"
done <<< "$WORKFLOW_PINNED_REFS"

# One lookup per distinct image: ``python:3.14.8-slim`` and
# ``docker.io/library/python:3.14.8-slim`` are the same Docker Hub tag, and
# listing them separately doubled both the report row and the registry calls.
dedupe_image_refs < "$ALL_IMAGES" | while read -r img; do
  [ -z "$img" ] && continue
  image="$(echo "$img" | cut -d':' -f1)"
  tag="$(echo "$img" | cut -d':' -f2)"
  check_image "$image" "$tag"
done

# One row per image: a Docker Official Image and its ECR Public mirror were
# looked up separately above, and their rows merge here when the lookups
# agree, naming every spelling the tree uses (merge_image_spellings).
DOCKER_RESULTS_BY_LOOKUP="$DOCKER_RESULTS"
DOCKER_RESULTS="$(mktemp)"
if ! merge_image_spellings "$ALL_IMAGES" < "$DOCKER_RESULTS_BY_LOOKUP" > "$DOCKER_RESULTS"; then
  mark_scan_incomplete "Could not merge the image sweep's rows by image."
  cp "$DOCKER_RESULTS_BY_LOOKUP" "$DOCKER_RESULTS"
fi
rm -f "$ALL_IMAGES" "$DOCKER_RESULTS_BY_LOOKUP"

DOCKER_COUNT="$(wc -l < "$DOCKER_RESULTS" | tr -d ' ')"
[ -z "$DOCKER_COUNT" ] && DOCKER_COUNT=0

# ---------------------------------------------------------------------------
# Helm chart versions
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking Helm chart versions ==="

HELM_RESULTS="$(mktemp)"
CHARTS_FILE="lambda/helm-installer/charts.yaml"

if [ -f "$CHARTS_FILE" ]; then
  CHART_ENTRIES="$(extract_helm_charts "$CHARTS_FILE")"
  if [ -z "$CHART_ENTRIES" ]; then
    mark_scan_incomplete "Could not parse Helm chart pins from ${CHARTS_FILE}."
  fi
  while IFS= read -r entry; do
    [ -n "$entry" ] || continue
    chart_name="$(echo "$entry" | jq -r '.name // empty')"
    repo_url="$(echo "$entry" | jq -r '.repo_url // empty')"
    chart="$(echo "$entry" | jq -r '.chart // empty')"
    current="$(echo "$entry" | jq -r '.version // empty')"
    use_oci="$(echo "$entry" | jq -r '.use_oci // false')"
    if [ -z "$chart_name" ] || [ -z "$repo_url" ] || [ -z "$chart" ] || [ -z "$current" ]; then
      mark_scan_incomplete "Helm chart parser emitted an incomplete record from ${CHARTS_FILE}."
      continue
    fi

    latest=""
    if [ "$use_oci" = "true" ]; then
      if ! latest="$(with_retries 3 helm show chart "${repo_url}/${chart}" 2>/dev/null | grep '^version:' | awk '{print $2}')" \
         || [ -z "$latest" ]; then
        mark_scan_incomplete "Helm OCI lookup failed for ${repo_url}/${chart}."
        continue
      fi
    else
      if ! with_retries 3 helm repo add "$chart_name" "$repo_url" --force-update > /dev/null 2>&1; then
        mark_scan_incomplete "Helm repository refresh failed for ${chart_name} (${repo_url})."
        continue
      fi
      if ! latest="$(with_retries 3 helm search repo "${chart_name}/${chart}" --output json 2>/dev/null \
        | jq -r '.[0].version // empty')" || [ -z "$latest" ]; then
        mark_scan_incomplete "Helm chart lookup failed for ${chart_name}/${chart}."
        continue
      fi
    fi

    if [ "$current" != "$latest" ]; then
      current_stripped="${current#v}"
      latest_stripped="${latest#v}"
      if [ "$current_stripped" != "$latest_stripped" ]; then
        echo "  - ${chart_name} (${chart}): ${current} -> ${latest}"
        echo "${chart_name}|${chart}|${current}|${latest}" >> "$HELM_RESULTS"
      fi
    fi
  done <<< "$CHART_ENTRIES"
else
  mark_scan_incomplete "${CHARTS_FILE} is missing."
fi

HELM_COUNT="$(wc -l < "$HELM_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$HELM_COUNT" ] && HELM_COUNT=0

# ---------------------------------------------------------------------------
# EKS add-on versions (best-effort — requires AWS credentials)
#
# Pre-flight: probe for usable AWS credentials. If `sts get-caller-identity`
# fails the scan is skipped entirely and a one-line note goes into both the
# console log and the Markdown report — this is more honest than silently
# dropping the section. Wire AWS creds through OIDC (see the deps-scan
# section in .github/CI.md) to enable the check.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking EKS add-on versions ==="

ADDON_RESULTS="$(mktemp)"
ADDON_SKIP_REASON=""
K8S_VERSION="$(extract_k8s_version "")"

if ! aws sts get-caller-identity >/dev/null 2>&1; then
  ADDON_SKIP_REASON="No AWS credentials available (scan needs eks:DescribeAddonVersions). Configure OIDC to enable."
  echo "  $ADDON_SKIP_REASON"
else
  EKS_ADDONS="$(extract_eks_addons "gco/stacks/regional_stack.py")"
  if [ -z "$EKS_ADDONS" ]; then
    ADDON_SKIP_REASON="Could not read EKS add-on pins from gco/stacks/regional_stack.py."
    echo "  $ADDON_SKIP_REASON"
  else
    while IFS='|' read -r addon_name current_version; do
      [ -z "$addon_name" ] && continue
      latest="$(aws eks describe-addon-versions \
        --addon-name "$addon_name" \
        --kubernetes-version "$K8S_VERSION" \
        --query 'addons[0].addonVersions[0].addonVersion' \
        --output text 2>/dev/null)" || latest=""

      if ! [[ "$latest" =~ ^v[0-9]+\.[0-9]+\.[0-9]+-eksbuild\.[0-9]+$ ]]; then
        ADDON_SKIP_REASON="EKS add-on lookup failed or returned an invalid version for ${addon_name}."
        echo "  $ADDON_SKIP_REASON"
        break
      fi
      if [ "$current_version" != "$latest" ]; then
        echo "  - ${addon_name}: ${current_version} -> ${latest}"
        echo "${addon_name}|${current_version}|${latest}" >> "$ADDON_RESULTS"
      fi
    done <<< "$EKS_ADDONS"
  fi
fi

ADDON_COUNT="$(wc -l < "$ADDON_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$ADDON_COUNT" ] && ADDON_COUNT=0

# ---------------------------------------------------------------------------
# EKS Kubernetes version (best-effort — requires AWS credentials)
#
# Compares ``kubernetes_version`` in cdk.json against the latest minor
# available from ``aws eks describe-cluster-versions`` (filtered to
# ``STANDARD_SUPPORT``). If a newer minor is available, we also report
# when standard support for the currently-pinned minor ends so the
# upgrade urgency is visible in the PR.
#
# The same surface then checks the per-minor kube-proxy pins
# (``EKS_ADDON_KUBE_PROXY_BY_MINOR`` in gco/stacks/constants.py) and the
# newest minor SageMaker HyperPod publishes a node AMI for, so the minor a
# HyperPod Region actually runs is maintained by the scan rather than by
# memory — and, while that minor trails cdk.json's, that the single vpc-cni
# and coredns pins are published for it as well.
#
# IAM actions: ``eks:DescribeClusterVersions``, ``eks:DescribeAddonVersions``,
# ``ssm:GetParametersByPath``. Same credential preflight as the EKS add-on /
# Aurora / EMR checks.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking EKS Kubernetes version ==="

EKS_K8S_RESULTS="$(mktemp)"
EKS_K8S_SKIP_REASON=""
# The newest EKS minor a Region with HyperPod on can run: the newest minor
# HyperPod publishes a node AMI for, capped by the newest one its CreateCluster
# is known to accept. "" until the lookup below succeeds. The Version
# Consistency surface reads both, outside this block.
HYPERPOD_NEWEST_K8S=""
HYPERPOD_AMI_NEWEST_K8S=""

if ! aws sts get-caller-identity >/dev/null 2>&1; then
  EKS_K8S_SKIP_REASON="No AWS credentials available (scan needs eks:DescribeClusterVersions). Configure OIDC to enable."
  echo "  $EKS_K8S_SKIP_REASON"
else
  # ``--version-status STANDARD_SUPPORT`` returns every minor still in
  # standard support — we don't want to flag the extended-support
  # lifecycle as "newer." It must be the only selector: the API rejects
  # combining it with ``--include-all`` ("Only one of the defaultOnly,
  # clusterVersions, includeAll or status request parameters is accepted
  # at a time"), which is exactly how this check silently broke once.
  # stderr is captured into the skip reason so the next API-shape change
  # is diagnosable from the report instead of reading as a generic skip.
  EKS_K8S_ERR_FILE="$(mktemp)"
  CLUSTER_VERSIONS_JSON="$(aws eks describe-cluster-versions \
    --version-status STANDARD_SUPPORT \
    --output json 2>"$EKS_K8S_ERR_FILE")" || CLUSTER_VERSIONS_JSON=""

  if [ -z "$CLUSTER_VERSIONS_JSON" ]; then
    EKS_K8S_ERR="$(head -n 1 "$EKS_K8S_ERR_FILE" 2>/dev/null | tr -d '\r')"
    EKS_K8S_SKIP_REASON="EKS Kubernetes version lookup failed${EKS_K8S_ERR:+: ${EKS_K8S_ERR}}"
    [ -z "$EKS_K8S_ERR" ] && EKS_K8S_SKIP_REASON="EKS Kubernetes version lookup returned an empty response."
    echo "  $EKS_K8S_SKIP_REASON"
    rm -f "$EKS_K8S_ERR_FILE"
  else
    rm -f "$EKS_K8S_ERR_FILE"
    # Max of ``clusterVersion`` across all rows is the newest standard-
    # support minor. We use Python for a proper numeric sort so 1.10
    # beats 1.9 (sort -V already does this, but Python keeps the data
    # wrangling in one place).
    LATEST_K8S="$(echo "$CLUSTER_VERSIONS_JSON" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
versions = sorted(
    {row["clusterVersion"] for row in data.get("clusterVersions", [])},
    key=lambda v: tuple(int(p) for p in v.split(".")),
)
print(versions[-1] if versions else "")
' 2>/dev/null)" || LATEST_K8S=""

    if [ -z "$LATEST_K8S" ]; then
      EKS_K8S_SKIP_REASON="EKS Kubernetes version response contained no parseable standard-support versions."
      echo "  $EKS_K8S_SKIP_REASON"
    else
      CURRENT_K8S="$(extract_k8s_version "cdk.json")"

      if [ "$CURRENT_K8S" != "$LATEST_K8S" ] \
         && [ "$(compare_semver "$CURRENT_K8S" "$LATEST_K8S")" = "newer" ]; then
        # Grab the standard-support end date for the currently-pinned
        # minor. Blank when EKS hasn't published one yet (brand-new release).
        EOS_DATE="$(echo "$CLUSTER_VERSIONS_JSON" | python3 -c "
import json, sys
cv = sys.argv[1]
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
for row in data.get('clusterVersions', []):
    if row.get('clusterVersion') == cv:
        ts = row.get('endOfStandardSupportDate', '')
        # Strip time-of-day; the date is what the report cares about.
        print(str(ts).split('T', 1)[0].split(' ', 1)[0])
        break
" "$CURRENT_K8S" 2>/dev/null)" || EOS_DATE=""

        echo "  - kubernetes_version: ${CURRENT_K8S} -> ${LATEST_K8S} (std support ends ${EOS_DATE:-unknown})"
        echo "kubernetes_version|${CURRENT_K8S}|${LATEST_K8S}|${EOS_DATE:-unknown}" >> "$EKS_K8S_RESULTS"
      fi

      # kube-proxy is pinned per EKS minor (EKS_ADDON_KUBE_PROXY_BY_MINOR, the
      # SageMaker HyperPod mixed-compute add-ons) because EKS publishes it per
      # minor. The add-on check above compares the cdk.json minor's build like
      # any other add-on; this one covers every *other* pinned minor, which is
      # where the minor HyperPod Regions actually run lives (HyperPod's node
      # AMI trails new EKS minors, so a HyperPod Region sits on the newest
      # minor HyperPod supports, usually one behind cdk.json). An entry for a
      # minor EKS no longer keeps in standard support is reported to retire;
      # a stale build is reported like an add-on drift.
      STANDARD_K8S_MINORS="$(eks_standard_support_minors "$CLUSTER_VERSIONS_JSON")"
      KUBE_PROXY_PINS="$(extract_kube_proxy_pins gco/stacks/constants.py)"
      while IFS='|' read -r kp_minor kp_build; do
        [ -n "$kp_minor" ] || continue
        [ "$kp_minor" = "$CURRENT_K8S" ] && continue
        if ! grep -qx -- "$kp_minor" <<< "$STANDARD_K8S_MINORS"; then
          echo "  - kube-proxy@${kp_minor}: ${kp_build} is pinned for a minor outside EKS standard support; retire the entry"
          echo "kube-proxy@${kp_minor}|${kp_build}|retire (EKS ${kp_minor} is out of standard support)|ended" >> "$EKS_K8S_RESULTS"
          continue
        fi
        kp_latest="$(aws eks describe-addon-versions \
          --addon-name kube-proxy \
          --kubernetes-version "$kp_minor" \
          --query 'addons[0].addonVersions[0].addonVersion' \
          --output text 2>/dev/null)" || kp_latest=""
        if ! [[ "$kp_latest" =~ ^v[0-9]+\.[0-9]+\.[0-9]+-eksbuild\.[0-9]+$ ]]; then
          mark_scan_incomplete "kube-proxy add-on lookup for EKS ${kp_minor} failed or returned an invalid version."
          continue
        fi
        if [ "$kp_build" != "$kp_latest" ]; then
          echo "  - kube-proxy@${kp_minor}: ${kp_build} -> ${kp_latest}"
          echo "kube-proxy@${kp_minor}|${kp_build}|${kp_latest}|$(eks_minor_support_end "$CLUSTER_VERSIONS_JSON" "$kp_minor")" >> "$EKS_K8S_RESULTS"
        fi
      done <<< "$KUBE_PROXY_PINS"

      # SageMaker HyperPod picks each node's AMI from the cluster's minor and
      # publishes that AMI per minor, weeks after EKS ships it; the public SSM
      # tree is the list of minors HyperPod supports (the docs page lags it).
      # While its newest minor trails cdk.json's, that is the minor a Region
      # with HyperPod on must run, so it needs a kube-proxy pin here, and the
      # Version Consistency surface says so (further down) — the way the
      # kubernetes client lag is reported — so nobody has to remember which
      # minor that is. A tree at or ahead of cdk.json's minor needs nothing:
      # the cluster runs cdk.json's minor, whose pin the add-on check above
      # and tests/test_integration.py already cover.
      HYPERPOD_NEWEST_K8S="$(newest_hyperpod_eks_minor us-east-1)" || HYPERPOD_NEWEST_K8S=""
      # The tree can list a minor before CreateCluster accepts it (it carried
      # eks-1.37 while CreateCluster refused 1.37), and no API lists the
      # minors CreateCluster accepts, so the HyperPod preflight caps the minor
      # at HYPERPOD_CREATE_CLUSTER_NEWEST_K8S; so does this check.
      HYPERPOD_AMI_NEWEST_K8S="$HYPERPOD_NEWEST_K8S"
      if [ -n "$HYPERPOD_NEWEST_K8S" ]; then
        HYPERPOD_CREATE_CLUSTER_K8S="$(extract_python_string_constant HYPERPOD_CREATE_CLUSTER_NEWEST_K8S cli/hyperpod_preflight.py)"
        if ! [[ "$HYPERPOD_CREATE_CLUSTER_K8S" =~ ^[0-9]+\.[0-9]+$ ]]; then
          mark_scan_incomplete "Could not read HYPERPOD_CREATE_CLUSTER_NEWEST_K8S from cli/hyperpod_preflight.py."
        elif [ "$(compare_semver "$HYPERPOD_CREATE_CLUSTER_K8S" "$HYPERPOD_NEWEST_K8S")" = "newer" ]; then
          HYPERPOD_NEWEST_K8S="$HYPERPOD_CREATE_CLUSTER_K8S"
        fi
      fi
      if [ -z "$HYPERPOD_NEWEST_K8S" ]; then
        mark_scan_incomplete "HyperPod node AMI lookup failed (ssm get-parameters-by-path /aws/service/sagemaker-hyperpod/ami/x86_64)."
      elif [ "$(compare_semver "$CURRENT_K8S" "$HYPERPOD_NEWEST_K8S")" = "older" ] \
           && ! grep -q -- "^${HYPERPOD_NEWEST_K8S}|" <<< "$KUBE_PROXY_PINS"; then
        kp_latest="$(aws eks describe-addon-versions \
          --addon-name kube-proxy \
          --kubernetes-version "$HYPERPOD_NEWEST_K8S" \
          --query 'addons[0].addonVersions[0].addonVersion' \
          --output text 2>/dev/null)" || kp_latest=""
        [[ "$kp_latest" =~ ^v[0-9]+\.[0-9]+\.[0-9]+-eksbuild\.[0-9]+$ ]] || kp_latest="unknown"
        echo "  - kube-proxy@${HYPERPOD_NEWEST_K8S}: no pin for the newest minor HyperPod supports; add ${kp_latest} to EKS_ADDON_KUBE_PROXY_BY_MINOR"
        echo "kube-proxy@${HYPERPOD_NEWEST_K8S}|missing (the newest minor HyperPod supports)|${kp_latest}|$(eks_minor_support_end "$CLUSTER_VERSIONS_JSON" "$HYPERPOD_NEWEST_K8S")" >> "$EKS_K8S_RESULTS"
      fi

      # The other two mixed-compute add-ons, vpc-cni and coredns, are single
      # pins (EKS_ADDON_VPC_CNI, EKS_ADDON_COREDNS) that the add-on check
      # above compares against cdk.json's minor only. EKS publishes add-on
      # builds per minor and does not publish every build for every minor,
      # so while HyperPod trails, a Region with HyperPod on creates those
      # add-ons at a minor nobody checked the pins against; a build cdk.json's
      # minor offers and HyperPod's does not fails CreateAddon mid-deploy.
      # Availability only: the pins' drift is the add-on check's (they track
      # cdk.json's minor), so this reports a pin the HyperPod minor does not
      # publish and names the newest build that minor has.
      if [ -n "$HYPERPOD_NEWEST_K8S" ] \
         && [ "$(compare_semver "$CURRENT_K8S" "$HYPERPOD_NEWEST_K8S")" = "older" ]; then
        while IFS='|' read -r mc_addon mc_pin; do
          case "$mc_addon" in
            vpc-cni|coredns) ;;
            *) continue ;;
          esac
          mc_published="$(aws eks describe-addon-versions \
            --addon-name "$mc_addon" \
            --kubernetes-version "$HYPERPOD_NEWEST_K8S" \
            --query 'addons[0].addonVersions[].addonVersion' \
            --output text 2>/dev/null | tr '\t' '\n')" || mc_published=""
          if ! grep -qE '^v[0-9]+\.[0-9]+\.[0-9]+-eksbuild\.[0-9]+$' <<< "$mc_published"; then
            mark_scan_incomplete "${mc_addon} add-on lookup for EKS ${HYPERPOD_NEWEST_K8S} (the newest minor HyperPod supports) failed or returned no versions."
            continue
          fi
          if ! grep -qxF -- "$mc_pin" <<< "$mc_published"; then
            mc_newest="$(grep -E '^v[0-9]+\.[0-9]+\.[0-9]+-eksbuild\.[0-9]+$' <<< "$mc_published" | head -1)"
            echo "  - ${mc_addon}@${HYPERPOD_NEWEST_K8S}: ${mc_pin} is not published for EKS ${HYPERPOD_NEWEST_K8S}, the newest minor HyperPod supports; that minor's newest is ${mc_newest}"
            echo "${mc_addon}@${HYPERPOD_NEWEST_K8S}|${mc_pin}|not published for EKS ${HYPERPOD_NEWEST_K8S} (the newest minor HyperPod supports); that minor's newest is ${mc_newest}|$(eks_minor_support_end "$CLUSTER_VERSIONS_JSON" "$HYPERPOD_NEWEST_K8S")" >> "$EKS_K8S_RESULTS"
          fi
        done <<< "$(extract_eks_addons gco/stacks/regional_stack.py)"
      fi
    fi
  fi
fi

EKS_K8S_COUNT="$(wc -l < "$EKS_K8S_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$EKS_K8S_COUNT" ] && EKS_K8S_COUNT=0

# ---------------------------------------------------------------------------
# Aurora PostgreSQL engine versions (best-effort — requires AWS credentials)
#
# Checks whether the Aurora PostgreSQL engine version pinned in
# regional_stack.py has a newer minor or major release available.
# Uses the same credential gate as the EKS add-on check above.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking Aurora PostgreSQL engine versions ==="

AURORA_RESULTS="$(mktemp)"
AURORA_SKIP_REASON=""

if ! aws sts get-caller-identity >/dev/null 2>&1; then
  AURORA_SKIP_REASON="No AWS credentials available (scan needs rds:DescribeDBEngineVersions). Configure OIDC to enable."
  echo "  $AURORA_SKIP_REASON"
else
  # The pinned Aurora PostgreSQL version (AURORA_POSTGRES_VERSION in
  # gco/stacks/constants.py — a plain version string applied through
  # AuroraPostgresEngineVersion.of(), so no CDK enum is involved).
  AURORA_VERSIONS="$(extract_aurora_versions "gco/stacks/regional_stack.py")"
  if [ -z "$AURORA_VERSIONS" ]; then
    AURORA_SKIP_REASON="Could not read AURORA_POSTGRES_VERSION from gco/stacks/constants.py."
    echo "  $AURORA_SKIP_REASON"
  else
    while read -r current_ver; do
      [ -z "$current_ver" ] && continue
      major="$(echo "$current_ver" | cut -d. -f1)"

      # Query the latest available engine version for this major line.
      latest="$(aws rds describe-db-engine-versions \
        --engine aurora-postgresql \
        --query "DBEngineVersions[?starts_with(EngineVersion, '${major}.')].EngineVersion" \
        --output text 2>/dev/null \
        | tr '\t' '\n' | sort -V | tail -1)" || latest=""

      if ! [[ "$latest" =~ ^[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]; then
        AURORA_SKIP_REASON="Aurora PostgreSQL engine lookup failed or returned an invalid version for major ${major}."
        echo "  $AURORA_SKIP_REASON"
        break
      fi
      if [ "$current_ver" != "$latest" ]; then
        echo "  - aurora-postgresql: ${current_ver} -> ${latest}"
        echo "aurora-postgresql|${current_ver}|${latest}" >> "$AURORA_RESULTS"
      fi
    done <<< "$AURORA_VERSIONS"
  fi
fi

AURORA_COUNT="$(wc -l < "$AURORA_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$AURORA_COUNT" ] && AURORA_COUNT=0

# ---------------------------------------------------------------------------
# ElastiCache Valkey engine version (best-effort — requires AWS credentials)
#
# The optional workload cache (``valkey`` in cdk.json) is an ElastiCache
# Serverless cache pinned to a Valkey major version,
# VALKEY_MAJOR_ENGINE_VERSION in gco/stacks/constants.py. A serverless cache
# applies minor releases on its own, so only a newer major counts as drift:
# the check lists the Valkey engine versions ElastiCache offers and reports
# when the newest one belongs to a later major than the pin.
#
# IAM action: ``elasticache:DescribeCacheEngineVersions``. Same credential
# preflight as the EKS add-on / Aurora checks above.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking ElastiCache Valkey engine version ==="

VALKEY_RESULTS="$(mktemp)"
VALKEY_SKIP_REASON=""

if ! aws sts get-caller-identity >/dev/null 2>&1; then
  VALKEY_SKIP_REASON="No AWS credentials available (scan needs elasticache:DescribeCacheEngineVersions). Configure OIDC to enable."
  echo "  $VALKEY_SKIP_REASON"
else
  VALKEY_CURRENT="$(extract_valkey_major_version "gco/stacks/constants.py")"
  if [ -z "$VALKEY_CURRENT" ]; then
    VALKEY_SKIP_REASON="Could not read VALKEY_MAJOR_ENGINE_VERSION from gco/stacks/constants.py."
    echo "  $VALKEY_SKIP_REASON"
  else
    VALKEY_LATEST="$(aws elasticache describe-cache-engine-versions \
      --engine valkey \
      --query 'CacheEngineVersions[].EngineVersion' \
      --output text 2>/dev/null | newest_valkey_major)" || VALKEY_LATEST=""
    if [ -z "$VALKEY_LATEST" ]; then
      VALKEY_SKIP_REASON="ElastiCache Valkey engine lookup failed or returned no valid version."
      echo "  $VALKEY_SKIP_REASON"
    elif [ "$VALKEY_LATEST" -gt "$VALKEY_CURRENT" ]; then
      echo "  - valkey: ${VALKEY_CURRENT} -> ${VALKEY_LATEST}"
      echo "valkey|${VALKEY_CURRENT}|${VALKEY_LATEST}" >> "$VALKEY_RESULTS"
    fi
  fi
fi

VALKEY_COUNT="$(wc -l < "$VALKEY_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$VALKEY_COUNT" ] && VALKEY_COUNT=0

# ---------------------------------------------------------------------------
# Dashboard Region coordinates (best-effort — requires AWS credentials)
#
# The dashboard's Fleet map places each Region at its metro area from the
# hand-written REGION_COORDINATES table in cli/dashboard/regions.py; a Region
# AWS launched after the table was written is listed everywhere else in the
# dashboard but left off the map, and nothing else says so. The public SSM
# tree /aws/service/global-infrastructure/regions lists every Region across
# the partitions on launch day, so this compares the two sets both ways: a
# public Region without coordinates is drift (add its metro's latitude and
# longitude; the finding carries AWS's long name and ISO geolocation so the
# metro is not guesswork), and a table entry the public list lacks is drift
# too (a typo, or a Region that is gone). Same credential gate as the other
# AWS-backed checks; the same ssm:GetParametersByPath the HyperPod and PCS AMI
# checks already use.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking dashboard Region coordinates against the public Region list ==="
REGION_COORDS_RESULTS="$(mktemp)"
REGION_COORDS_SKIP_REASON=""
if ! aws sts get-caller-identity >/dev/null 2>&1; then
  REGION_COORDS_SKIP_REASON="No AWS credentials available (scan needs ssm:GetParametersByPath on /aws/service/global-infrastructure/regions). Configure OIDC to enable."
  echo "  $REGION_COORDS_SKIP_REASON"
else
  REGION_COORDS_PINNED="$(extract_region_coordinate_codes cli/dashboard/regions.py)" || REGION_COORDS_PINNED=""
  if [ -z "$REGION_COORDS_PINNED" ]; then
    REGION_COORDS_SKIP_REASON="Could not read REGION_COORDINATES from cli/dashboard/regions.py."
    echo "  $REGION_COORDS_SKIP_REASON"
  else
    REGION_COORDS_PUBLIC="$(list_aws_region_codes us-east-1)" || REGION_COORDS_PUBLIC=""
    if [ -z "$REGION_COORDS_PUBLIC" ]; then
      REGION_COORDS_SKIP_REASON="Public Region list lookup failed or returned nothing (ssm get-parameters-by-path /aws/service/global-infrastructure/regions)."
      echo "  $REGION_COORDS_SKIP_REASON"
    else
      REGION_COORDS_MISSING="$(comm -23 <(printf '%s\n' "$REGION_COORDS_PUBLIC") <(printf '%s\n' "$REGION_COORDS_PINNED"))"
      REGION_COORDS_STALE="$(comm -13 <(printf '%s\n' "$REGION_COORDS_PUBLIC") <(printf '%s\n' "$REGION_COORDS_PINNED"))"
      while IFS= read -r rc_code; do
        [ -n "$rc_code" ] || continue
        rc_details="$(aws_region_details "$rc_code" us-east-1)" || rc_details=""
        IFS='|' read -r rc_name rc_country rc_subdivision <<< "$rc_details"
        [ -n "$rc_name" ] || rc_name="unknown"
        rc_where="$rc_name"
        [ -n "$rc_country" ] && rc_where="${rc_where} (${rc_country}${rc_subdivision:+, ${rc_subdivision}})"
        echo "  - ${rc_code}: public Region without coordinates on the dashboard map — ${rc_where}"
        echo "${rc_code}|${rc_where}|missing from REGION_COORDINATES|add the metro's (latitude, longitude) to REGION_COORDINATES in cli/dashboard/regions.py" >> "$REGION_COORDS_RESULTS"
      done <<< "$REGION_COORDS_MISSING"
      while IFS= read -r rc_code; do
        [ -n "$rc_code" ] || continue
        echo "  - ${rc_code}: in REGION_COORDINATES but not in the public Region list"
        echo "${rc_code}|not a public Region|not in /aws/service/global-infrastructure/regions|check the code for a typo; remove the entry if the Region is gone" >> "$REGION_COORDS_RESULTS"
      done <<< "$REGION_COORDS_STALE"
    fi
  fi
fi
REGION_COORDS_COUNT="$(wc -l < "$REGION_COORDS_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$REGION_COORDS_COUNT" ] && REGION_COORDS_COUNT=0

# ---------------------------------------------------------------------------
# EMR Serverless release labels (best-effort — requires AWS credentials)
#
# Checks whether the EMR Serverless release label pinned in
# gco/stacks/constants.py has a newer release available. Uses the same
# credential gate as the EKS add-on / Aurora checks above.
#
# AWS CLI note: the `list-release-labels` subcommand lives on the classic
# `aws emr` service, not on `aws emr-serverless`. Classic EMR and EMR
# Serverless share the same release-label namespace,
# so calling the classic service returns the labels usable by Serverless
# applications. The IAM action is ``elasticmapreduce:ListReleaseLabels``
# (which is what the OIDC policy grants) and is shared between the two
# services — the CLI routing is just a surface-level difference.
#
# Two label families are in play. The classic line is ``emr-N.x.y``; the
# current major line is the "AWS runtime for Apache Spark", ``emr-spark-N.x.y``
# (generally available since ``emr-spark-8.0.0``), which the service lists
# on the *last* page of a paged response. ``list_emr_release_labels`` follows
# every page and ``newest_emr_label`` ranks by version across both families,
# so a newer patch in the pinned line and a newer major in either family are
# both reported (the latter as "new major available"). Both families are
# valid release labels for the ``type: SPARK`` application GCO creates.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking EMR Serverless release labels ==="

EMR_RESULTS="$(mktemp)"
EMR_SKIP_REASON=""

if ! aws sts get-caller-identity >/dev/null 2>&1; then
  EMR_SKIP_REASON="No AWS credentials available (scan needs elasticmapreduce:ListReleaseLabels). Configure OIDC to enable."
  echo "  $EMR_SKIP_REASON"
else
  EMR_VERSIONS="$(extract_emr_versions "gco/stacks/constants.py")"
  if [ -z "$EMR_VERSIONS" ]; then
    EMR_SKIP_REASON="Could not read the EMR Serverless release-label pin from gco/stacks/constants.py."
    echo "  $EMR_SKIP_REASON"
  else
    while read -r current_label; do
      [ -z "$current_label" ] && continue
      # current_label is EMR_SERVERLESS_RELEASE_LABEL, in either family
      # (emr-N.x.y or emr-spark-N.x.y). Within the pinned
      # major line, the newest GA label is a routine bump; the newest GA label
      # across both families is the new-major signal. Preview, beta and
      # release-candidate labels carry a suffix and never qualify.
      current_version="$(emr_label_version "$current_label")"
      major="${current_version%%.*}"
      release_labels="$(list_emr_release_labels us-east-1)" || release_labels=""

      if [ -z "$release_labels" ]; then
        EMR_SKIP_REASON="EMR release-label lookup failed or returned an empty response."
        echo "  $EMR_SKIP_REASON"
        break
      fi

      latest="$(newest_emr_label "$major" <<< "$release_labels")"
      latest_any="$(newest_emr_label <<< "$release_labels")"

      if [ -z "$latest_any" ]; then
        EMR_SKIP_REASON="EMR release-label response contained no parseable stable releases."
        echo "  $EMR_SKIP_REASON"
        break
      fi

      if [ -n "$latest" ] && [ "$current_label" != "$latest" ] \
         && [ "$(compare_semver "$current_version" "$(emr_label_version "$latest")")" = "newer" ]; then
        echo "  - emr-serverless: ${current_label} -> ${latest}"
        echo "emr-serverless|${current_label}|${latest}" >> "$EMR_RESULTS"
      elif [ "$current_label" != "$latest_any" ] \
           && [ "$(compare_semver "$current_version" "$(emr_label_version "$latest_any")")" = "newer" ]; then
        # No newer release in the pinned major line, but a newer major exists
        # in either family.
        echo "  - emr-serverless: ${current_label} -> ${latest_any} (new major available)"
        echo "emr-serverless|${current_label}|${latest_any}" >> "$EMR_RESULTS"
      fi
    done <<< "$EMR_VERSIONS"
  fi
fi

EMR_COUNT="$(wc -l < "$EMR_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$EMR_COUNT" ] && EMR_COUNT=0

# ---------------------------------------------------------------------------
# Bedrock default model (best-effort — requires AWS credentials)
#
# Compares each configured Bedrock model default in cdk.json —
# context.bedrock.mission_default_model_id (Mission sampling),
# context.bedrock.capacity_advisor_default_model_id (the capacity
# advisor), context.bedrock.claude_code_default_model_id (the session
# model GCO Autopilot hands to Claude Code),
# context.bedrock.codex_default_model_id (the session model it hands to Codex),
# context.bedrock.opencode_default_model_id (the session model it hands to
# OpenCode), and context.bedrock.embedding_model_id (Mission memory's
# text-embedding model) — against the newest release in the SAME model
# family. The generation keys compare against system-defined inference profiles
# (aws bedrock list-inference-profiles); the embedding key is a plain
# foundation model, so it compares against
# aws bedrock list-foundation-models --by-output-modality EMBEDDING.
# Every consumer resolves its key through gco.bedrock, so the scan and
# the runtime paths cannot silently diverge; the keys are independent
# knobs and each gets its own drift row.
#
# Same-family scoping (see bedrock_model_family) means we only flag a newer
# release of the same model line (e.g. a newer global Amazon Nova Lite) — never a
# different tier or provider, since switching those is a human decision,
# not drift. When a newer release is reported, update the flagged key in
# cdk.json; for the Mission key also re-capture the scaffold
# fixture with scripts/capture_scaffold_fixtures.py. For the embedding
# key, remember stored vectors are only comparable to vectors from the
# same model: adopting a newer embedding model means re-embedding or
# segregating existing Mission-memory data, not just bumping the pin.
#
# IAM actions: bedrock:ListInferenceProfiles and
# bedrock:ListFoundationModels. Pinned to us-east-1 (the advisor +
# Mission sampling + Mission memory default region) regardless of the
# workflow's configured region. Same credential preflight as the EKS
# add-on / Aurora / EMR checks.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking Bedrock default model ==="

BEDROCK_MODEL_RESULTS="$(mktemp)"
BEDROCK_MODEL_SKIP_REASON=""

if ! aws sts get-caller-identity >/dev/null 2>&1; then
  BEDROCK_MODEL_SKIP_REASON="No AWS credentials available (scan needs bedrock:ListInferenceProfiles). Configure OIDC to enable."
  echo "  $BEDROCK_MODEL_SKIP_REASON"
else
  for BEDROCK_MODEL_LEAF in mission_default_model_id capacity_advisor_default_model_id claude_code_default_model_id codex_default_model_id opencode_default_model_id embedding_model_id; do
    CURRENT_BEDROCK_MODEL="$(extract_default_bedrock_model cdk.json "$BEDROCK_MODEL_LEAF")"
    if [ -z "$CURRENT_BEDROCK_MODEL" ]; then
      BEDROCK_MODEL_SKIP_REASON="Could not read context.bedrock.${BEDROCK_MODEL_LEAF} from cdk.json."
      echo "  $BEDROCK_MODEL_SKIP_REASON"
      continue
    fi
    if [ "$BEDROCK_MODEL_LEAF" = "embedding_model_id" ]; then
      # Embedding defaults are foundation models, not inference profiles.
      LATEST_BEDROCK_MODEL="$(get_latest_bedrock_embedding_model "$CURRENT_BEDROCK_MODEL" us-east-1)" || LATEST_BEDROCK_MODEL=""
    else
      LATEST_BEDROCK_MODEL="$(get_latest_bedrock_model "$CURRENT_BEDROCK_MODEL" us-east-1)" || LATEST_BEDROCK_MODEL=""
    fi
    if [ -z "$LATEST_BEDROCK_MODEL" ]; then
      BEDROCK_MODEL_SKIP_REASON="Bedrock model lookup failed or returned no active release in the model family of context.bedrock.${BEDROCK_MODEL_LEAF}."
      echo "  $BEDROCK_MODEL_SKIP_REASON"
    elif [ "$CURRENT_BEDROCK_MODEL" != "$LATEST_BEDROCK_MODEL" ] \
         && [ "$(compare_bedrock_model "$CURRENT_BEDROCK_MODEL" "$LATEST_BEDROCK_MODEL")" = "newer" ]; then
      echo "  - bedrock ${BEDROCK_MODEL_LEAF}: ${CURRENT_BEDROCK_MODEL} -> ${LATEST_BEDROCK_MODEL}"
      echo "context.bedrock.${BEDROCK_MODEL_LEAF}|${CURRENT_BEDROCK_MODEL}|${LATEST_BEDROCK_MODEL}" >> "$BEDROCK_MODEL_RESULTS"
    fi
  done
  # The vector store keeps its own embedding model at
  # context.vector_store.embedding_model_id (independent of mission memory's
  # bedrock.embedding_model_id by design). Same foundation-model drift check,
  # same re-embed caveat: adopting a newer model means re-ingesting the corpus.
  # The key is optional (the block ships with defaults), so absence is not a
  # skip condition for the whole check.
  VECTOR_STORE_MODEL="$(extract_default_bedrock_model cdk.json embedding_model_id vector_store)"
  if [ -n "$VECTOR_STORE_MODEL" ]; then
    LATEST_VECTOR_STORE_MODEL="$(get_latest_bedrock_embedding_model "$VECTOR_STORE_MODEL" us-east-1)" || LATEST_VECTOR_STORE_MODEL=""
    if [ -z "$LATEST_VECTOR_STORE_MODEL" ]; then
      BEDROCK_MODEL_SKIP_REASON="Bedrock model lookup failed or returned no active release in the model family of context.vector_store.embedding_model_id."
      echo "  $BEDROCK_MODEL_SKIP_REASON"
    elif [ "$VECTOR_STORE_MODEL" != "$LATEST_VECTOR_STORE_MODEL" ] \
         && [ "$(compare_bedrock_model "$VECTOR_STORE_MODEL" "$LATEST_VECTOR_STORE_MODEL")" = "newer" ]; then
      echo "  - vector_store embedding_model_id: ${VECTOR_STORE_MODEL} -> ${LATEST_VECTOR_STORE_MODEL}"
      echo "context.vector_store.embedding_model_id|${VECTOR_STORE_MODEL}|${LATEST_VECTOR_STORE_MODEL}" >> "$BEDROCK_MODEL_RESULTS"
    fi
  fi
fi

BEDROCK_MODEL_COUNT="$(wc -l < "$BEDROCK_MODEL_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$BEDROCK_MODEL_COUNT" ] && BEDROCK_MODEL_COUNT=0

# ---------------------------------------------------------------------------
# PCS Slurm versions (public endpoint — no AWS creds)
#
# The managed AWS PCS backend lets a cluster be created with the Slurm
# versions in PCS_SUPPORTED_SLURM_VERSIONS (gco/pcs_config.py) and defaults
# new clusters to PCS_DEFAULTS["managed"]["slurm_version"]. PCS retires a
# version on a published EOL date — after it no cluster can be created with
# that version — and releases a new one about twice a year. Neither moves a
# package, so nothing else in this scan would notice. The authority is the
# "Slurm versions in AWS PCS" page of the PCS User Guide
# (fetch_pcs_slurm_versions): the PCS service model's own "Valid Values"
# prose lags it by a release and there is no API.
#
# Three findings, each with the action in the row:
#   * a version the guide supports that the tuple does not list — a candidate
#     to add, once a cluster on it is confirmed to serve the slurmrestd
#     OpenAPI plugin version every GCO surface addresses (SLURM_API_VERSION
#     in gco/slurm_config.py; see the constant's comment), unless its EOL is past or within
#     PCS_SLURM_EOL_WARN_DAYS (then only the job log names it);
#   * a version the tuple lists that the guide no longer supports — remove it
#     (and move the default if it was the default);
#   * the default version within PCS_SLURM_EOL_WARN_DAYS of its EOL — move
#     the default to the newest listed version before clusters can no longer
#     be created with it. The urgency is "act soon" for the same reason the
#     EKS standard-support window is.
# ---------------------------------------------------------------------------
PCS_SLURM_EOL_WARN_DAYS="${PCS_SLURM_EOL_WARN_DAYS:-180}"
echo ""
echo "=== Checking PCS Slurm versions ==="

PCS_SLURM_RESULTS="$(mktemp)"
PCS_SLURM_SKIP_REASON=""
PCS_SLURM_SUPPORTED_PIN="$(extract_python_literal_constant PCS_SUPPORTED_SLURM_VERSIONS gco/pcs_config.py)"
PCS_SLURM_DEFAULT_PIN="$(extract_python_literal_constant PCS_DEFAULTS gco/pcs_config.py managed.slurm_version)"
# The add row names the slurmrestd OpenAPI version the tree addresses, read
# from gco/slurm_config.py rather than written here, so the advice follows a
# SLURM_API_VERSION bump.
PCS_SLURM_API_VERSION="$(extract_python_string_constant SLURM_API_VERSION gco/slurm_config.py)"
PCS_SLURM_API_VERSION="${PCS_SLURM_API_VERSION:-the SLURM_API_VERSION in gco/slurm_config.py}"

if [ -z "$PCS_SLURM_SUPPORTED_PIN" ] || [ -z "$PCS_SLURM_DEFAULT_PIN" ]; then
  PCS_SLURM_SKIP_REASON="Could not read PCS_SUPPORTED_SLURM_VERSIONS and the managed slurm_version default from gco/pcs_config.py."
  echo "  $PCS_SLURM_SKIP_REASON"
else
  PCS_SLURM_UPSTREAM="$(fetch_pcs_slurm_versions)"
  if [ -z "$PCS_SLURM_UPSTREAM" ]; then
    PCS_SLURM_SKIP_REASON="Could not read the supported Slurm versions from the AWS PCS User Guide (network, or the page layout changed)."
    echo "  $PCS_SLURM_SKIP_REASON"
  else
    pcs_supported_listed="${PCS_SLURM_SUPPORTED_PIN//,/, }"
    pcs_newest_listed="$(printf '%s\n' "${PCS_SLURM_SUPPORTED_PIN//,/$'\n'}" | sort -V | tail -1)"
    # Versions the guide supports that the tuple does not list. One whose EOL
    # is past or inside PCS_SLURM_EOL_WARN_DAYS is not suggested: the default
    # would have to leave it at once, and adding it costs a live validation
    # (the slurmrestd confirmation below) for a version PCS is about to stop
    # creating clusters with. The 2026-11-30 scan suggested adding 25.05 on
    # its EOL day. The job log still names it.
    while IFS='|' read -r pcs_version pcs_status pcs_eol; do
      [ "$pcs_status" = "supported" ] || continue
      case ",${PCS_SLURM_SUPPORTED_PIN}," in *",${pcs_version},"*) continue ;; esac
      if [ -n "$pcs_eol" ]; then
        pcs_days_left="$(days_until "$pcs_eol")"
        if [ -n "$pcs_days_left" ] && [ "$pcs_days_left" -le "$PCS_SLURM_EOL_WARN_DAYS" ]; then
          echo "  PCS_SUPPORTED_SLURM_VERSIONS: ${pcs_version} is supported upstream but not suggested: EOL ${pcs_eol} (${pcs_days_left} days, within ${PCS_SLURM_EOL_WARN_DAYS})"
          continue
        fi
      fi
      echo "  - PCS_SUPPORTED_SLURM_VERSIONS: ${pcs_version} is supported upstream (EOL ${pcs_eol:-unannounced}) but not listed"
      echo "PCS_SUPPORTED_SLURM_VERSIONS (gco/pcs_config.py)|${pcs_supported_listed}|${pcs_version} supported (EOL ${pcs_eol:-unannounced})|add it once a cluster on it is confirmed to serve slurmrestd OpenAPI ${PCS_SLURM_API_VERSION}" >> "$PCS_SLURM_RESULTS"
    done <<< "$PCS_SLURM_UPSTREAM"
    # Versions the tuple lists that the guide no longer supports, and the
    # default's distance from its EOL.
    for pcs_version in ${PCS_SLURM_SUPPORTED_PIN//,/ }; do
      pcs_row="$(grep -E "^${pcs_version//./\\.}\|" <<< "$PCS_SLURM_UPSTREAM" | head -1)"
      pcs_status="$(cut -d'|' -f2 <<< "$pcs_row")"
      pcs_eol="$(cut -d'|' -f3 <<< "$pcs_row")"
      if [ "$pcs_status" != "supported" ]; then
        echo "  - PCS_SUPPORTED_SLURM_VERSIONS: ${pcs_version} is no longer supported upstream (EOL ${pcs_eol:-unlisted})"
        pcs_action="remove it"
        [ "$pcs_version" != "$PCS_SLURM_DEFAULT_PIN" ] || pcs_action="remove it and move the default to ${pcs_newest_listed}"
        echo "PCS_SUPPORTED_SLURM_VERSIONS (gco/pcs_config.py)|${pcs_version}|unsupported upstream (EOL ${pcs_eol:-unlisted})|${pcs_action}" >> "$PCS_SLURM_RESULTS"
      elif [ "$pcs_version" = "$PCS_SLURM_DEFAULT_PIN" ] && [ -n "$pcs_eol" ]; then
        pcs_days_left="$(days_until "$pcs_eol")"
        if [ -n "$pcs_days_left" ] && [ "$pcs_days_left" -le "$PCS_SLURM_EOL_WARN_DAYS" ]; then
          echo "  - pcs.managed.slurm_version default ${pcs_version}: EOL ${pcs_eol} (${pcs_days_left} days)"
          echo "pcs.managed.slurm_version default (gco/pcs_config.py)|${pcs_version}|EOL ${pcs_eol} (${pcs_days_left} days)|move the default to ${pcs_newest_listed}" >> "$PCS_SLURM_RESULTS"
        fi
      fi
    done
  fi
fi

PCS_SLURM_COUNT="$(wc -l < "$PCS_SLURM_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$PCS_SLURM_COUNT" ] && PCS_SLURM_COUNT=0

# ---------------------------------------------------------------------------
# PCS lifecycle scripts and AMI families (best-effort — requires AWS credentials)
#
# The managed PCS node groups run three AWS-maintained node lifecycle scripts
# pinned to immutable versions in gco/stacks/pcs_cluster.py
# (PCS_MOUNT_EFS_SCRIPT, PCS_MOUNT_FSX_SCRIPT, PCS_CLOUDWATCH_LOGS_SCRIPT:
# ``mount-efs-v1.0.0.sh`` and friends). AWS publishes new versions beside the
# old ones in the public ``aws-pcs-repo-<region>`` bucket and only moves the
# ``-v1-latest`` aliases, so a pinned node never changes behaviour — and never
# picks up a fix either. The check lists the bucket (list_pcs_lifecycle_scripts)
# and, like the EMR check, reports a newer version in the pinned major line
# as a routine bump and a newer major as "new major available".
#
# The lookup Lambda (lambda/pcs-lookup/handler.py) resolves node images by
# family: the PCS-ready DLAMI base named in DLAMI_SSM_PARAMETER
# (``dlami-base-ubuntu2404``) through the public SSM tree
# ``/aws/service/pcs/ami/<base>/...``, and the sample AMI's OS base named in
# SAMPLE_NAME_PATTERN (``al2023``) through ``ec2 describe-images``. When AWS
# publishes a newer release of the same OS line (``dlami-base-ubuntu2604``,
# ``al2025``) the pinned family keeps resolving until AWS stops publishing it,
# which is exactly the silent staleness this scan exists for.
#
# IAM: ``s3:ListBucket`` on ``arn:aws:s3:::aws-pcs-repo-*`` (the bucket admits
# any AWS principal but refuses anonymous listing), ``ssm:GetParametersByPath``
# on the public ``parameter/aws/service/pcs/*`` tree and ``ec2:DescribeImages``.
# Pinned to us-east-1 like the Bedrock and EMR checks: every Region's bucket
# and parameter tree carry the same catalog. Same credential preflight as the
# other AWS-backed checks.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking PCS lifecycle scripts and AMI families ==="

PCS_ASSETS_RESULTS="$(mktemp)"
PCS_ASSETS_SKIP_REASON=""

if ! aws sts get-caller-identity >/dev/null 2>&1; then
  PCS_ASSETS_SKIP_REASON="No AWS credentials available (scan needs s3:ListBucket on aws-pcs-repo-*, ssm:GetParametersByPath and ec2:DescribeImages). Configure OIDC to enable."
  echo "  $PCS_ASSETS_SKIP_REASON"
else
  PCS_SCRIPTS_PREFIX="$(extract_python_string_constant PCS_LIFECYCLE_SCRIPTS_PREFIX gco/stacks/pcs_cluster.py)"
  PCS_SCRIPT_PINS=""
  for pcs_pin_name in PCS_MOUNT_EFS_SCRIPT PCS_MOUNT_FSX_SCRIPT PCS_CLOUDWATCH_LOGS_SCRIPT; do
    pcs_pin_value="$(extract_python_string_constant "$pcs_pin_name" gco/stacks/pcs_cluster.py)"
    [ -n "$pcs_pin_value" ] && PCS_SCRIPT_PINS="${PCS_SCRIPT_PINS}${pcs_pin_name}|${pcs_pin_value}"$'\n'
  done
  PCS_DLAMI_FAMILY="$(pcs_dlami_family "$(extract_python_string_constant DLAMI_SSM_PARAMETER lambda/pcs-lookup/handler.py)")"
  PCS_SAMPLE_FAMILY="$(pcs_sample_ami_family "$(extract_python_string_constant SAMPLE_NAME_PATTERN lambda/pcs-lookup/handler.py)")"

  if [ -z "$PCS_SCRIPTS_PREFIX" ] || [ -z "$PCS_SCRIPT_PINS" ]; then
    PCS_ASSETS_SKIP_REASON="Could not read the PCS lifecycle script pins from gco/stacks/pcs_cluster.py."
    echo "  $PCS_ASSETS_SKIP_REASON"
  elif [ -z "$PCS_DLAMI_FAMILY" ] || [ -z "$PCS_SAMPLE_FAMILY" ]; then
    PCS_ASSETS_SKIP_REASON="Could not read the PCS AMI name patterns from lambda/pcs-lookup/handler.py."
    echo "  $PCS_ASSETS_SKIP_REASON"
  else
    pcs_scripts="$(list_pcs_lifecycle_scripts us-east-1 "$PCS_SCRIPTS_PREFIX")" || pcs_scripts=""
    if [ -z "$pcs_scripts" ]; then
      PCS_ASSETS_SKIP_REASON="PCS lifecycle script listing failed or returned no objects (s3://aws-pcs-repo-us-east-1/${PCS_SCRIPTS_PREFIX}/)."
      echo "  $PCS_ASSETS_SKIP_REASON"
    else
      while IFS='|' read -r pcs_pin_name pcs_pin_value; do
        [ -n "$pcs_pin_name" ] || continue
        pcs_parts="$(pcs_lifecycle_script_parts "$pcs_pin_value")"
        if [ -z "$pcs_parts" ]; then
          PCS_ASSETS_SKIP_REASON="${pcs_pin_name} (${pcs_pin_value}) is not an immutable <name>-vX.Y.Z.sh lifecycle script pin."
          echo "  $PCS_ASSETS_SKIP_REASON"
          break
        fi
        pcs_base="${pcs_parts%%|*}"
        pcs_version="${pcs_parts#*|}"
        pcs_latest="$(newest_pcs_lifecycle_script "$pcs_base" "${pcs_version%%.*}" <<< "$pcs_scripts")"
        pcs_latest_any="$(newest_pcs_lifecycle_script "$pcs_base" <<< "$pcs_scripts")"
        if [ -z "$pcs_latest_any" ]; then
          PCS_ASSETS_SKIP_REASON="The listing of s3://aws-pcs-repo-us-east-1/${PCS_SCRIPTS_PREFIX}/ carries no immutable ${pcs_base} script."
          echo "  $PCS_ASSETS_SKIP_REASON"
          break
        fi
        if [ -n "$pcs_latest" ] && [ "$pcs_latest" != "$pcs_pin_value" ] \
           && [ "$(compare_semver "$pcs_version" "${pcs_latest#*-v}")" = "newer" ]; then
          echo "  - ${pcs_pin_name}: ${pcs_pin_value} -> ${pcs_latest}"
          echo "${pcs_pin_name} (gco/stacks/pcs_cluster.py)|${pcs_pin_value}|${pcs_latest}" >> "$PCS_ASSETS_RESULTS"
        elif [ "$pcs_latest_any" != "$pcs_pin_value" ] \
             && [ "$(compare_semver "$pcs_version" "${pcs_latest_any#*-v}")" = "newer" ]; then
          echo "  - ${pcs_pin_name}: ${pcs_pin_value} -> ${pcs_latest_any} (new major available)"
          echo "${pcs_pin_name} (gco/stacks/pcs_cluster.py)|${pcs_pin_value}|${pcs_latest_any} (new major available)" >> "$PCS_ASSETS_RESULTS"
        fi
      done <<< "$PCS_SCRIPT_PINS"
    fi
    if [ -z "$PCS_ASSETS_SKIP_REASON" ]; then
      pcs_dlami_families="$(list_pcs_dlami_families us-east-1)" || pcs_dlami_families=""
      pcs_sample_families="$(list_pcs_sample_ami_families us-east-1)" || pcs_sample_families=""
      if [ -z "$pcs_dlami_families" ] || [ -z "$pcs_sample_families" ]; then
        PCS_ASSETS_SKIP_REASON="PCS AMI family lookup failed or returned nothing (ssm get-parameters-by-path /aws/service/pcs/ami, ec2 describe-images aws-pcs-sample_ami-*)."
        echo "  $PCS_ASSETS_SKIP_REASON"
      else
        pcs_newer_dlami="$(newest_pcs_ami_family "$PCS_DLAMI_FAMILY" <<< "$pcs_dlami_families")"
        if [ -n "$pcs_newer_dlami" ]; then
          echo "  - DLAMI_SSM_PARAMETER: ${PCS_DLAMI_FAMILY} -> ${pcs_newer_dlami} (newer PCS-ready DLAMI base)"
          echo "DLAMI_SSM_PARAMETER (lambda/pcs-lookup/handler.py)|${PCS_DLAMI_FAMILY}|${pcs_newer_dlami} (newer PCS-ready DLAMI base)" >> "$PCS_ASSETS_RESULTS"
        fi
        pcs_newer_sample="$(newest_pcs_ami_family "$PCS_SAMPLE_FAMILY" <<< "$pcs_sample_families")"
        if [ -n "$pcs_newer_sample" ]; then
          echo "  - SAMPLE_NAME_PATTERN: ${PCS_SAMPLE_FAMILY} -> ${pcs_newer_sample} (newer sample AMI base)"
          echo "SAMPLE_NAME_PATTERN (lambda/pcs-lookup/handler.py)|${PCS_SAMPLE_FAMILY}|${pcs_newer_sample} (newer sample AMI base)" >> "$PCS_ASSETS_RESULTS"
        fi
      fi
    fi
  fi
fi

PCS_ASSETS_COUNT="$(wc -l < "$PCS_ASSETS_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$PCS_ASSETS_COUNT" ] && PCS_ASSETS_COUNT=0

# ---------------------------------------------------------------------------
# SageMaker HyperPod health-monitoring agent
#
# The health-monitoring agent GCO installs on its HyperPod nodes is a copy of
# the HyperPod team's chart (aws/sagemaker-hyperpod-cli,
# helm_chart/HyperPodHelmChart/charts/health-monitoring-agent), which the
# helm-installer cannot consume (the repository publishes no chart index).
# Three things were copied and can drift:
#
#   - the instance types each DaemonSet binds to (nodeAffinity on
#     node.kubernetes.io/instance-type in
#     lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml):
#     the NVIDIA list and the Trainium/Inferentia list. A type missing from
#     GCO's copy runs without the agent, so HyperPod never sees its faults.
#   - the agent image tag, HEALTH_MONITORING_AGENT_TAG in gco/hyperpod_config.py,
#     against the chart's default
#   - the Regions the image is published in, HEALTH_MONITORING_AGENT_ACCOUNTS,
#     against the chart readme's "Supported Regions and their ECR URIs" list
#
# Public raw files on GitHub: no AWS credentials, no GitHub API quota.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking HyperPod health-monitoring agent ==="

HMA_RESULTS="$(mktemp)"
HMA_SKIP_REASON=""
HMA_MANIFEST="lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml"
HMA_CONFIG="gco/hyperpod_config.py"
HMA_NVIDIA_TYPES="$(extract_hma_instance_types "$HMA_MANIFEST" health-monitoring-agent)"
HMA_NEURON_TYPES="$(extract_hma_instance_types "$HMA_MANIFEST" health-monitoring-agent-non-nvidia)"
HMA_TAG="$(extract_python_string_constant HEALTH_MONITORING_AGENT_TAG "$HMA_CONFIG")"
HMA_REGIONS="$(extract_hma_region_accounts "$HMA_CONFIG")"

# hma_report_list_drift <daemonset> <our types> <upstream types>
# One row per DaemonSet whose list differs from upstream, naming the types to
# add and to remove. Order is not drift: both sides are compared as sets.
hma_report_list_drift() {
  local daemonset="$1" ours="$2" upstream="$3"
  local added removed action="" ours_n upstream_n
  added="$(comm -13 <(sort -u <<< "$ours") <(sort -u <<< "$upstream") | paste -sd ' ' -)"
  removed="$(comm -23 <(sort -u <<< "$ours") <(sort -u <<< "$upstream") | paste -sd ' ' -)"
  [ -z "${added}${removed}" ] && return 0
  [ -n "$added" ] && action="add ${added// /, }"
  if [ -n "$removed" ]; then
    [ -n "$action" ] && action="${action}; "
    action="${action}remove ${removed// /, }"
  fi
  ours_n="$(grep -c . <<< "$ours")"
  upstream_n="$(grep -c . <<< "$upstream")"
  echo "  - ${daemonset} instance types: ${ours_n} -> ${upstream_n} (${action})"
  echo "${daemonset} nodeAffinity (51-hyperpod-health-monitoring-agent.yaml)|${ours_n} instance types|${upstream_n} instance types|${action}" >> "$HMA_RESULTS"
}

if [ -z "$HMA_NVIDIA_TYPES" ] || [ -z "$HMA_NEURON_TYPES" ]; then
  HMA_SKIP_REASON="Could not read the DaemonSet instance-type lists from ${HMA_MANIFEST}."
  echo "  $HMA_SKIP_REASON"
elif [ -z "$HMA_TAG" ] || [ -z "$HMA_REGIONS" ]; then
  HMA_SKIP_REASON="Could not read HEALTH_MONITORING_AGENT_TAG and HEALTH_MONITORING_AGENT_ACCOUNTS from ${HMA_CONFIG}."
  echo "  $HMA_SKIP_REASON"
else
  hma_template="$(mktemp)"
  hma_helpers="$(mktemp)"
  hma_readme="$(mktemp)"
  if ! fetch_hma_upstream_file template > "$hma_template" \
     || ! fetch_hma_upstream_file helpers > "$hma_helpers" \
     || ! fetch_hma_upstream_file readme > "$hma_readme"; then
    HMA_SKIP_REASON="HyperPod chart lookup failed (aws/sagemaker-hyperpod-cli helm_chart on raw.githubusercontent.com)."
    echo "  $HMA_SKIP_REASON"
  else
    hma_upstream_nvidia="$(extract_hma_instance_types "$hma_template" health-monitoring-agent)"
    hma_upstream_neuron="$(extract_hma_instance_types "$hma_template" health-monitoring-agent-non-nvidia)"
    hma_upstream_tag="$(extract_hma_default_tag "$hma_helpers")"
    hma_upstream_regions="$(extract_hma_readme_regions "$hma_readme")"
    if [ -z "$hma_upstream_nvidia" ] || [ -z "$hma_upstream_neuron" ] \
       || [ -z "$hma_upstream_tag" ] || [ -z "$hma_upstream_regions" ]; then
      HMA_SKIP_REASON="The HyperPod chart answered without its instance-type lists, default image tag or Region list (the chart layout changed)."
      echo "  $HMA_SKIP_REASON"
    else
      hma_report_list_drift health-monitoring-agent "$HMA_NVIDIA_TYPES" "$hma_upstream_nvidia"
      hma_report_list_drift health-monitoring-agent-non-nvidia "$HMA_NEURON_TYPES" "$hma_upstream_neuron"
      if [ "$HMA_TAG" != "$hma_upstream_tag" ]; then
        echo "  - HEALTH_MONITORING_AGENT_TAG: ${HMA_TAG} -> ${hma_upstream_tag}"
        echo "HEALTH_MONITORING_AGENT_TAG (gco/hyperpod_config.py)|${HMA_TAG}|${hma_upstream_tag}|bump the tag" >> "$HMA_RESULTS"
      fi
      # Regions: one upstream has that GCO lacks is an addition, one GCO
      # lists that upstream dropped is a removal, and a Region whose
      # account moved is an update. The readme's tag is not compared here;
      # the chart default above is the authoritative tag.
      hma_added="" hma_removed="" hma_moved=""
      while IFS='|' read -r hma_region hma_account _hma_tag; do
        [ -n "$hma_region" ] || continue
        hma_ours="$(awk -F'|' -v r="$hma_region" '$1 == r { print $2; exit }' <<< "$HMA_REGIONS")"
        if [ -z "$hma_ours" ]; then
          hma_added="${hma_added:+${hma_added}, }${hma_region}"
        elif [ "$hma_ours" != "$hma_account" ]; then
          hma_moved="${hma_moved:+${hma_moved}, }${hma_region}"
        fi
      done <<< "$hma_upstream_regions"
      while IFS='|' read -r hma_region _hma_account; do
        [ -n "$hma_region" ] || continue
        grep -q "^${hma_region}|" <<< "$hma_upstream_regions" \
          || hma_removed="${hma_removed:+${hma_removed}, }${hma_region}"
      done <<< "$HMA_REGIONS"
      if [ -n "${hma_added}${hma_removed}${hma_moved}" ]; then
        hma_action=""
        [ -n "$hma_added" ] && hma_action="add ${hma_added}"
        if [ -n "$hma_removed" ]; then
          [ -n "$hma_action" ] && hma_action="${hma_action}; "
          hma_action="${hma_action}remove ${hma_removed}"
        fi
        if [ -n "$hma_moved" ]; then
          [ -n "$hma_action" ] && hma_action="${hma_action}; "
          hma_action="${hma_action}update the account for ${hma_moved}"
        fi
        hma_ours_n="$(grep -c . <<< "$HMA_REGIONS")"
        hma_upstream_n="$(grep -c . <<< "$hma_upstream_regions")"
        echo "  - HEALTH_MONITORING_AGENT_ACCOUNTS: ${hma_ours_n} -> ${hma_upstream_n} Regions (${hma_action})"
        echo "HEALTH_MONITORING_AGENT_ACCOUNTS (gco/hyperpod_config.py)|${hma_ours_n} Regions|${hma_upstream_n} Regions|${hma_action}" >> "$HMA_RESULTS"
      fi
    fi
  fi
  rm -f "$hma_template" "$hma_helpers" "$hma_readme"
fi
HMA_COUNT="$(wc -l < "$HMA_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$HMA_COUNT" ] && HMA_COUNT=0

# ---------------------------------------------------------------------------
# Dockerfile.dev ARG pins
#
# Checks the tooling versions pinned in ``Dockerfile.dev`` (Node.js
# release, AWS CDK CLI, kubectl, AWS CLI v2, Docker CLI, Docker Buildx). These ARGs sit
# outside the main dependency surfaces above — Dependabot watches the
# ``FROM python:…`` base image but not the ARG pins — so drift here has
# historically gone undetected until someone rebuilt the image.
#
# Each pin has its own upstream:
#
#   NODE_VERSION   github://nodejs/Release → schedule.json (active LTS
#                  major) + nodejs.org/dist/index.json (newest release
#                  on that major)
#   NPM_VERSION    registry.npmjs.org/npm/latest
#   CDK_VERSION    registry.npmjs.org/aws-cdk/latest
#   KUBECTL_VERSION https://dl.k8s.io/release/stable-<minor>.txt
#                  (minor from cdk.json::kubernetes_version)
#   AWSCLI_VERSION github://aws/aws-cli/tags (v2.x.y semver, no GitHub Releases)
#   DOCKER_VERSION github://moby/moby/releases/latest (``docker-v<ver>``)
#   BUILDX_VERSION github://docker/buildx/releases/latest (v<ver>)
#   UV_VERSION     github://astral-sh/uv/releases/latest (bare semver)
#   SESSION_MANAGER_PLUGIN_VERSION
#                  github://aws/session-manager-plugin/releases/latest
#                  (bare four-part version, e.g. 1.2.896.0)
#   PIP_VERSION    pypi.org/pypi/pip/json (info.version)
#
# All endpoints are public — no AWS credentials needed.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking Dockerfile.dev ARG pins ==="

DOCKERFILE_RESULTS="$(mktemp)"
DOCKERFILE_PIN_FILE="Dockerfile.dev"

check_dockerfile_pin() {
  local name="$1" current="$2" latest="" line_latest=""
  case "$name" in
    NODE_VERSION)
      # Two drift signals folded into one compare. First pick the
      # highest major with an active LTS window from the release
      # schedule (lts <= today AND (end missing or end > today)),
      # then resolve that major's newest release from the official
      # dist index — the same origin the Dockerfile downloads from.
      # A new LTS line and a new patch on the current line both
      # surface as ``newer``.
      local lts_major
      lts_major="$(curl -fsSL --max-time 15 "${SCAN_CURL_RETRY[@]}" \
        "https://raw.githubusercontent.com/nodejs/Release/main/schedule.json" 2>/dev/null \
        | python3 -c '
import sys, json, datetime
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
today = datetime.date.today().isoformat()
candidates = []
for k, v in data.items():
    if not k.startswith("v") or "lts" not in v:
        continue
    if v["lts"] > today:
        continue
    if v.get("end", "9999-12-31") <= today:
        continue
    try:
        candidates.append(int(k[1:]))
    except ValueError:
        continue
if candidates:
    print(max(candidates))
' 2>/dev/null)" || true
      if [ -z "$lts_major" ]; then
        mark_scan_incomplete "Node.js release-schedule lookup failed or returned no active LTS major."
        return
      fi
      # index.json is newest-first per line, so the first entry whose
      # version sits on the LTS major is that major's latest release.
      local node_index pin_major
      node_index="$(curl -fsSL --max-time 15 "${SCAN_CURL_RETRY[@]}" \
        "https://nodejs.org/dist/index.json" 2>/dev/null)" || node_index=""
      latest="$(jq -r --arg prefix "v${lts_major}." \
        '[.[].version | select(startswith($prefix))][0] // empty' <<< "$node_index" 2>/dev/null)" || true
      # Node's release lines are its majors. The pinned major's own newest
      # release is reported beside the newest LTS, so a pin held on its
      # major (Node 26 waited a month for aws-cdk-lib's NODEJS_26_X) still
      # shows the patch it can take.
      pin_major="${current#v}"
      pin_major="${pin_major%%.*}"
      line_latest="$(jq -r --arg prefix "v${pin_major}." \
        '[.[].version | select(startswith($prefix))][0] // empty' <<< "$node_index" 2>/dev/null)" || true
      ;;
    CDK_VERSION)
      latest="$(curl -fsSL --max-time 15 "${SCAN_CURL_RETRY[@]}" \
        "https://registry.npmjs.org/aws-cdk/latest" 2>/dev/null \
        | jq -r '.version // empty' 2>/dev/null)" || true
      ;;
    NPM_VERSION)
      # ``npm`` is part of the dev container's pinned tooling — the
      # npm bundled inside the Node dist tarball is fixed per Node
      # release but lags npm's own line, so the Dockerfile installs a
      # specific ``npm@X.Y.Z`` to keep rebuilds reproducible (same
      # rationale as CDK_VERSION above). The canonical "latest" is the
      # ``latest`` dist-tag on npmjs.org, same source CDK uses.
      latest="$(curl -fsSL --max-time 15 "${SCAN_CURL_RETRY[@]}" \
        "https://registry.npmjs.org/npm/latest" 2>/dev/null \
        | jq -r '.version // empty' 2>/dev/null)" || true
      ;;
    KUBECTL_VERSION)
      # Match the minor line already committed to cdk.json so the pin
      # and the EKS cluster stay within the ±1 minor skew policy.
      local k8s_minor
      k8s_minor="$(extract_k8s_version "cdk.json")"
      latest="$(curl -fsSL --max-time 15 "${SCAN_CURL_RETRY[@]}" \
        "https://dl.k8s.io/release/stable-${k8s_minor}.txt" 2>/dev/null | tr -d '[:space:]')" || true
      ;;
    AWSCLI_VERSION)
      # aws/aws-cli doesn't publish GitHub Releases for v2; tags are the
      # canonical source. First page (per_page=20) is newest-first;
      # filter to 2.x.y semver and take the top match.
      latest="$(github_api_get \
        "https://api.github.com/repos/aws/aws-cli/tags?per_page=20" \
        | jq -r '[.[].name | select(test("^2\\.[0-9]+\\.[0-9]+$"))][0] // empty' 2>/dev/null)" || true
      ;;
    DOCKER_VERSION)
      # moby/moby tags releases as ``docker-v<semver>``; strip the
      # prefix so compare_semver can handle the value.
      latest="$(github_api_get \
        "https://api.github.com/repos/moby/moby/releases/latest" \
        | jq -r '.tag_name // empty' 2>/dev/null \
        | sed -E 's/^(docker-)?v//')" || true
      ;;
    BUILDX_VERSION)
      # docker/buildx publishes GitHub Releases tagged v<semver>
      # (e.g. v0.35.0). The release tag is the canonical source;
      # compare_semver strips the leading v on both sides. The
      # Dockerfile installs the plugin binary buildx-<tag>.linux-<arch>.
      latest="$(github_api_get \
        "https://api.github.com/repos/docker/buildx/releases/latest" \
        | jq -r '.tag_name // empty' 2>/dev/null)" || true
      ;;
    UV_VERSION)
      # astral-sh/uv publishes GitHub Releases tagged with a bare semver
      # (e.g. 0.12.1). The dev container ships uv/uvx for the `gco
      # autopilot` companion MCP servers; bump the two SHA256 ARGs in
      # lockstep from the per-artifact *.sha256 release files.
      latest="$(github_api_get \
        "https://api.github.com/repos/astral-sh/uv/releases/latest" \
        | jq -r '.tag_name // empty' 2>/dev/null)" || true
      ;;
    SESSION_MANAGER_PLUGIN_VERSION)
      # aws/session-manager-plugin tags releases with the bare four-part
      # version the S3 download path embeds (1.2.896.0). Bump the two
      # SESSION_MANAGER_PLUGIN_SHA256_* ARGs from the new .deb packages.
      latest="$(github_api_get \
        "https://api.github.com/repos/aws/session-manager-plugin/releases/latest" \
        | jq -r '.tag_name // empty' 2>/dev/null)" || true
      ;;
    PIP_VERSION)
      # The dev image upgrades the base image's bundled pip to this exact
      # release, because the container scan reads the versions pip records
      # for the packages it vendors (msgpack, urllib3, setuptools). PyPI's
      # newest release is the reference.
      latest="$(curl -fsSL --max-time 15 "${SCAN_CURL_RETRY[@]}" \
        "https://pypi.org/pypi/pip/json" 2>/dev/null \
        | jq -r '.info.version // empty' 2>/dev/null)" || true
      ;;
  esac
  # extract_dockerfile_pins only emits the names above. Should its allowlist
  # ever grow without a matching arm here, ``latest`` stays empty and the
  # pin is reported as an incomplete lookup below, rather than skipped in
  # silence.

  if [ -z "$latest" ]; then
    case "$name" in
      AWSCLI_VERSION|DOCKER_VERSION|BUILDX_VERSION|UV_VERSION|SESSION_MANAGER_PLUGIN_VERSION)
        mark_scan_incomplete "Upstream version lookup failed for Dockerfile.dev pin ${name}$(github_api_failure_hint)."
        ;;
      *)
        mark_scan_incomplete "Upstream version lookup failed for Dockerfile.dev pin ${name}."
        ;;
    esac
    return
  fi

  # Every pin is a semver, NODE_VERSION included. compare_semver strips
  # a leading ``v`` on both sides, matching the kubectl and buildx pins
  # that keep the prefix.
  local relation
  relation="$(compare_semver "$current" "$latest")"

  if [ "$relation" = "newer" ]; then
    # Only NODE_VERSION tracks a line (above); a line release that is not
    # newer than the pin is no finding.
    if [ -n "$line_latest" ] && [ "$(compare_semver "$current" "$line_latest")" != "newer" ]; then
      line_latest=""
    fi
    if [ -n "$line_latest" ] && [ "$line_latest" != "$latest" ]; then
      echo "  - ${name}: ${current} -> ${latest} (newest in its line: ${line_latest})"
    else
      echo "  - ${name}: ${current} -> ${latest}"
    fi
    echo "${name}|${current}|${latest}|${line_latest}" >> "$DOCKERFILE_RESULTS"
  fi
}

if [ -f "$DOCKERFILE_PIN_FILE" ]; then
  DOCKERFILE_PINS="$(extract_dockerfile_pins "$DOCKERFILE_PIN_FILE")"
  if [ -z "$DOCKERFILE_PINS" ]; then
    mark_scan_incomplete "Could not parse tooling pins from ${DOCKERFILE_PIN_FILE}."
  fi
  while IFS='|' read -r pin_name pin_value; do
    [ -z "$pin_name" ] && continue
    check_dockerfile_pin "$pin_name" "$pin_value"
  done <<< "$DOCKERFILE_PINS"
else
  mark_scan_incomplete "$DOCKERFILE_PIN_FILE is missing."
fi

DOCKERFILE_COUNT="$(wc -l < "$DOCKERFILE_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$DOCKERFILE_COUNT" ] && DOCKERFILE_COUNT=0

# ---------------------------------------------------------------------------
# GCO Autopilot pins (agent CLI releases + companion MCP servers)
#
# ``gco autopilot`` (cli/autopilot.py) carries four dependency surfaces that
# live in Python constants, invisible to Dependabot and to every sweep above:
#
#   CLAUDE_CODE_VERSION      exact @anthropic-ai/claude-code release installed
#                            by the default engine on first use.
#   CODEX_VERSION            exact @openai/codex release installed by the Codex
#                            engine on first use.
#   OPENCODE_VERSION         exact opencode-ai release installed by the
#                            OpenCode engine on first use.
#   COMPANION_MCP_SERVERS    the npx/uvx-launched companion MCP servers wired
#                            into every autopilot session. Nothing pins them
#                            (they resolve at launch), so the risk isn't
#                            staleness — it's disappearance: a package that is
#                            unpublished, deprecated, or yanked breaks every
#                            new session. Each is resolved on its registry and
#                            reported when unhealthy. This is exactly how
#                            mcp-server-fetch and mcp-server-calculator broke
#                            before being pruned in 2026-08.
#
# Remediation for companion findings: replace or drop the server in
# cli/autopilot.py *and* the "Recommended Companion MCP Servers" tables in
# gco_mcp/README.md — tests/test_cli_autopilot.py fails the PR until the two
# agree. All endpoints are public — no AWS credentials needed.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking GCO Autopilot pins ==="

AUTOPILOT_RESULTS="$(mktemp)"
AUTOPILOT_SKIP_REASON=""
AUTOPILOT_SOURCE="cli/autopilot.py"

if [ ! -f "$AUTOPILOT_SOURCE" ]; then
  AUTOPILOT_SKIP_REASON="${AUTOPILOT_SOURCE} not found."
  echo "  $AUTOPILOT_SKIP_REASON"
else
  check_autopilot_npm_pin() {
    local constant_name="$1"
    local package_name="$2"
    local extractor="$3"
    local pin="" package_status="" latest="" verdict=""
    local package_url="https://www.npmjs.com/package/${package_name}"

    pin="$("$extractor" "$AUTOPILOT_SOURCE")"
    if [ -z "$pin" ]; then
      AUTOPILOT_SKIP_REASON="${constant_name} not found in ${AUTOPILOT_SOURCE}."
      echo "  $AUTOPILOT_SKIP_REASON"
      return
    fi

    package_status="$(get_registry_package_status npm "$package_name")"
    if [ -z "$package_status" ]; then
      AUTOPILOT_SKIP_REASON="npm lookup for ${package_name} failed (network)."
      echo "  $AUTOPILOT_SKIP_REASON"
      return
    fi

    latest="${package_status#*|}"
    case "$package_status" in
      ok\|*)
        if [ -n "$latest" ] \
           && [ "$(compare_semver "$pin" "$latest")" = "newer" ]; then
          echo "  - ${constant_name}: ${pin} -> ${latest}"
          echo "${package_name} (${constant_name})|${pin}|${latest}|${package_url}" >> "$AUTOPILOT_RESULTS"
        fi
        ;;
      *)
        verdict="${package_status%%|*}"
        echo "  - ${package_name}: ${verdict}"
        echo "${package_name} (${constant_name})|${pin}|${verdict}|${package_url}" >> "$AUTOPILOT_RESULTS"
        ;;
    esac
  }

  check_autopilot_npm_pin \
    "CLAUDE_CODE_VERSION" "@anthropic-ai/claude-code" extract_claude_code_pin
  check_autopilot_npm_pin \
    "CODEX_VERSION" "@openai/codex" extract_codex_pin
  check_autopilot_npm_pin \
    "OPENCODE_VERSION" "opencode-ai" extract_opencode_pin

  # Companion MCP server liveness. Missing/deprecated/yanked is drift; a
  # network failure marks the scan incomplete rather than inventing findings.
  while IFS='|' read -r companion_name companion_registry companion_package; do
    [ -z "$companion_name" ] && continue
    companion_status="$(get_registry_package_status "$companion_registry" "$companion_package")"
    if [ -z "$companion_status" ]; then
      if [ -z "$AUTOPILOT_SKIP_REASON" ]; then
        AUTOPILOT_SKIP_REASON="Registry lookup failed for ${companion_package} (${companion_registry}); companion liveness incomplete."
        echo "  $AUTOPILOT_SKIP_REASON"
      fi
      continue
    fi
    case "$companion_status" in
      ok\|*)
        ;;
      *)
        companion_verdict="${companion_status%%|*}"
        companion_detail="${companion_status#*|}"
        [ -n "$companion_detail" ] && companion_verdict="${companion_verdict}: ${companion_detail}"
        if [ "$companion_registry" = "npm" ]; then
          companion_url="https://www.npmjs.com/package/${companion_package}"
        else
          companion_url="https://pypi.org/project/${companion_package}/"
        fi
        echo "  - companion ${companion_name}: ${companion_verdict}"
        echo "companion ${companion_name} (${companion_registry}: ${companion_package})|launch-time (unpinned)|${companion_verdict}|${companion_url}" >> "$AUTOPILOT_RESULTS"
        ;;
    esac
  done < <(extract_companion_mcp_packages "$AUTOPILOT_SOURCE")
  # Remote companion endpoints (``url=`` entries). A host that does not
  # resolve, a failed TLS handshake or a 404/410 is drift; any other answer
  # is healthy, because MCP servers answer a plain GET with 405/406/400.
  while IFS='|' read -r companion_name companion_endpoint; do
    [ -z "$companion_name" ] && continue
    companion_status="$(get_mcp_endpoint_status "$companion_endpoint")"
    if [ -z "$companion_status" ]; then
      if [ -z "$AUTOPILOT_SKIP_REASON" ]; then
        AUTOPILOT_SKIP_REASON="Endpoint probe failed for ${companion_endpoint}; companion liveness incomplete."
        echo "  $AUTOPILOT_SKIP_REASON"
      fi
      continue
    fi
    case "$companion_status" in
      ok\|*)
        ;;
      *)
        companion_verdict="${companion_status%%|*}: ${companion_status#*|}"
        echo "  - companion ${companion_name}: ${companion_verdict}"
        echo "companion ${companion_name} (remote)|launch-time (unpinned)|${companion_verdict}|${companion_endpoint}" >> "$AUTOPILOT_RESULTS"
        ;;
    esac
  done < <(extract_companion_mcp_urls "$AUTOPILOT_SOURCE")
fi

AUTOPILOT_COUNT="$(wc -l < "$AUTOPILOT_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$AUTOPILOT_COUNT" ] && AUTOPILOT_COUNT=0

# ---------------------------------------------------------------------------
# Pre-commit hook revisions
#
# Compares the ``rev:`` pinned for each ``repo:`` block in
# ``.pre-commit-config.yaml`` against the latest semver-shaped tag
# published by the upstream Git host. Dependabot has a pre-commit
# ecosystem, but .github/dependabot.yml leaves it off on purpose: the
# ruff, mypy, and yamllint hooks stay in lockstep with their pins in
# requirements-lock.txt, which Dependabot does not manage, so this
# report is what surfaces hook drift. It matters in practice because
# stale hook pins quietly miss new lint rules and bug fixes.
#
# Each hook's repo URL is resolved to a tag list via the GitHub API
# (the only host we use today). Full SHA-1/SHA-256 object ids are accepted as
# immutable exemptions. Other unsupported refs (branches, floating labels,
# prereleases) mark the scan incomplete rather than silently disappearing.
# Calls are unauthenticated; we make one request per hook, which is well below
# the 60 req/h public limit.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking pre-commit hook revisions ==="

PRECOMMIT_RESULTS="$(mktemp)"
PRECOMMIT_CONFIG=".pre-commit-config.yaml"

if [ -f "$PRECOMMIT_CONFIG" ]; then
  PRECOMMIT_HOOKS="$(extract_precommit_hooks "$PRECOMMIT_CONFIG")"
  if [ -z "$PRECOMMIT_HOOKS" ]; then
    mark_scan_incomplete "Could not parse hook pins from ${PRECOMMIT_CONFIG}."
  fi
  while IFS='|' read -r repo current_rev; do
    [ -z "$repo" ] && continue
    [ -z "$current_rev" ] && continue
    # Complete Git object ids are immutable and intentionally have no release
    # drift lookup. Every other non-semver ref may move or cannot be compared
    # safely, so it makes this scan incomplete instead of receiving a blanket
    # "SHA" exemption.
    if is_full_git_commit_sha "$current_rev"; then
      continue
    fi
    if ! [[ "$current_rev" =~ ^v?[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]; then
      mark_scan_incomplete "Unsupported mutable or non-semver pre-commit rev '${current_rev}' for ${repo}."
      continue
    fi

    latest_rev="$(get_latest_precommit_hook_release "$repo")"
    if [ -z "$latest_rev" ]; then
      mark_scan_incomplete "Pre-commit tag lookup failed for ${repo}$(github_api_failure_hint)."
      continue
    fi

    # Strip ``v`` so compare_semver ranks ``v0.22.1`` vs ``v0.22.2``
    # (and the rare unprefixed ``1.38.0`` from yamllint historically)
    # consistently. We keep the original ``current_rev`` / ``latest_rev``
    # strings in the report so the operator copy-pastes the exact
    # value pre-commit expects.
    if [ "$current_rev" != "$latest_rev" ] \
       && [ "$(compare_semver "$current_rev" "$latest_rev")" = "newer" ]; then
      echo "  - ${repo}: ${current_rev} -> ${latest_rev}"
      echo "${repo}|${current_rev}|${latest_rev}" >> "$PRECOMMIT_RESULTS"
    fi
  done <<< "$PRECOMMIT_HOOKS"
else
  mark_scan_incomplete "$PRECOMMIT_CONFIG is missing."
fi

PRECOMMIT_COUNT="$(wc -l < "$PRECOMMIT_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$PRECOMMIT_COUNT" ] && PRECOMMIT_COUNT=0

# ---------------------------------------------------------------------------
# CDK enum constants
#
# Compares the CDK-enum-name constants pinned in
# ``gco/stacks/constants.py`` against the highest enum members exposed
# by the installed ``aws-cdk-lib``. This catches the case where
# aws-cdk-lib already supports a newer enum (because we bumped the
# library, or simply because the latest published release added one)
# but ``constants.py`` still pins an older one.
#
# Two enums are tracked today:
#
#   - ``LAMBDA_PYTHON_RUNTIME`` → ``aws_cdk.aws_lambda.Runtime.PYTHON_X_Y``
#   - ``LAMBDA_NODEJS_RUNTIME`` → ``aws_cdk.aws_lambda.Runtime.NODEJS_<major>_X``
#
# The Aurora engine deliberately is NOT an enum: constants.py pins a plain
# version string applied through ``AuroraPostgresEngineVersion.of()``, and
# the "Aurora PostgreSQL engine" section validates it against the live RDS
# API — the authoritative source — instead of the CDK library's catalog.
#
# ``CDK_ENUM_PYTHON`` names the interpreter whose aws-cdk-lib is read. The
# deps-scan workflow points it at a virtualenv holding the latest release:
# the project install at the top of this scan pins aws-cdk-lib exactly, so a
# latest copy in the scan's own environment is downgraded before this
# section runs. Unset (a local run), the section reads whatever the active
# interpreter has. If aws-cdk-lib isn't importable we skip with a one-line
# note (mirrors the AWS-creds skip pattern used elsewhere).
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking CDK enum constants ==="

CDK_ENUM_RESULTS="$(mktemp)"
CDK_ENUM_SKIP_REASON=""

if ! "${CDK_ENUM_PYTHON:-python3}" -c "import aws_cdk" 2>/dev/null; then
  CDK_ENUM_SKIP_REASON="aws-cdk-lib not importable. Install with 'pip install aws-cdk-lib' to enable."
  echo "  $CDK_ENUM_SKIP_REASON"
else
  # Lambda Python runtime enum
  LAMBDA_RT_CURRENT="$(extract_constant_value LAMBDA_PYTHON_RUNTIME)"
  LAMBDA_RT_LATEST="$(get_latest_lambda_python_runtime)"
  if [ -z "$LAMBDA_RT_CURRENT" ] || [ -z "$LAMBDA_RT_LATEST" ]; then
    mark_scan_incomplete "Could not parse the current or latest Lambda Python runtime enum."
  elif [ "$LAMBDA_RT_CURRENT" != "$LAMBDA_RT_LATEST" ]; then
    # Convert PYTHON_3_14 → 3.14 so compare_semver can rank them.
    cur_v="$(echo "$LAMBDA_RT_CURRENT" | sed -E 's/^PYTHON_([0-9]+)_([0-9]+)$/\1.\2/')"
    lat_v="$(echo "$LAMBDA_RT_LATEST"  | sed -E 's/^PYTHON_([0-9]+)_([0-9]+)$/\1.\2/')"
    if [ "$(compare_semver "$cur_v" "$lat_v")" = "newer" ]; then
      echo "  - LAMBDA_PYTHON_RUNTIME: ${LAMBDA_RT_CURRENT} -> ${LAMBDA_RT_LATEST}"
      echo "LAMBDA_PYTHON_RUNTIME|aws_lambda.Runtime|${LAMBDA_RT_CURRENT}|${LAMBDA_RT_LATEST}" >> "$CDK_ENUM_RESULTS"
    fi
  fi

  # Lambda Node.js runtime enum
  LAMBDA_NODE_RT_CURRENT="$(extract_constant_value LAMBDA_NODEJS_RUNTIME)"
  LAMBDA_NODE_RT_LATEST="$(get_latest_lambda_nodejs_runtime)"
  if [ -z "$LAMBDA_NODE_RT_CURRENT" ] || [ -z "$LAMBDA_NODE_RT_LATEST" ]; then
    mark_scan_incomplete "Could not parse the current or latest Lambda Node.js runtime enum."
  elif [ "$LAMBDA_NODE_RT_CURRENT" != "$LAMBDA_NODE_RT_LATEST" ]; then
    cur_major="${LAMBDA_NODE_RT_CURRENT#NODEJS_}"
    cur_major="${cur_major%_X}"
    lat_major="${LAMBDA_NODE_RT_LATEST#NODEJS_}"
    lat_major="${lat_major%_X}"
    if [[ "$cur_major" =~ ^[0-9]+$ ]] && [[ "$lat_major" =~ ^[0-9]+$ ]] \
       && [ "$lat_major" -gt "$cur_major" ]; then
      echo "  - LAMBDA_NODEJS_RUNTIME: ${LAMBDA_NODE_RT_CURRENT} -> ${LAMBDA_NODE_RT_LATEST}"
      echo "LAMBDA_NODEJS_RUNTIME|aws_lambda.Runtime|${LAMBDA_NODE_RT_CURRENT}|${LAMBDA_NODE_RT_LATEST}" >> "$CDK_ENUM_RESULTS"
    fi
  fi

fi

CDK_ENUM_COUNT="$(wc -l < "$CDK_ENUM_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$CDK_ENUM_COUNT" ] && CDK_ENUM_COUNT=0

# ---------------------------------------------------------------------------
# Python release
#
# Compares the Lambda Python runtime constant (which encodes the major
# Python version we standardise on across every Lambda in the project)
# against the latest stable Python release on endoflife.date.
#
# This is informational drift — Lambda may not ship support for a brand-
# new Python release for several months — but the signal is useful so
# the operator knows when to start planning a runtime bump. It also
# complements the CDK-enum check above: that check answers "what does
# aws-cdk-lib expose?", this one answers "what has python.org actually
# shipped?".
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking Python release ==="

PYTHON_RELEASE_RESULTS="$(mktemp)"
PYTHON_RELEASE_SKIP_REASON=""

# Re-read in case the CDK section was skipped and never set the var.
LAMBDA_RT_CURRENT="${LAMBDA_RT_CURRENT:-$(extract_constant_value LAMBDA_PYTHON_RUNTIME)}"
LATEST_PYTHON="$(get_latest_python_release)"

if [ -z "$LATEST_PYTHON" ]; then
  PYTHON_RELEASE_SKIP_REASON="endoflife.date query failed (network or schema change)."
  echo "  $PYTHON_RELEASE_SKIP_REASON"
elif [ -z "$LAMBDA_RT_CURRENT" ]; then
  PYTHON_RELEASE_SKIP_REASON="Could not parse LAMBDA_PYTHON_RUNTIME for the Python release comparison."
  echo "  $PYTHON_RELEASE_SKIP_REASON"
else
  cur_v="$(echo "$LAMBDA_RT_CURRENT" | sed -E 's/^PYTHON_([0-9]+)_([0-9]+)$/\1.\2/')"
  if [ "$cur_v" != "$LATEST_PYTHON" ] \
     && [ "$(compare_semver "$cur_v" "$LATEST_PYTHON")" = "newer" ]; then
    echo "  - python (LAMBDA_PYTHON_RUNTIME): ${cur_v} -> ${LATEST_PYTHON}"
    echo "python|${cur_v}|${LATEST_PYTHON}" >> "$PYTHON_RELEASE_RESULTS"
  fi
fi

PYTHON_RELEASE_COUNT="$(wc -l < "$PYTHON_RELEASE_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$PYTHON_RELEASE_COUNT" ] && PYTHON_RELEASE_COUNT=0

# ---------------------------------------------------------------------------
# Ruby release
#
# Ruby is a CI-only toolchain: bashcov (see the Gemfile) measures which lines
# of each shell script the BATS suite executes, and the unit:bats:shell job
# gets its interpreter from .ruby-version via ruby/setup-ruby. Dependabot
# watches the *gems* in Gemfile.lock but has nothing to say about the
# interpreter series, so — exactly like .python-version — the pin is compared
# against the newest supported series here. Informational, not a failure: a new
# Ruby series is a deliberate move, not a security patch.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking Ruby release ==="

RUBY_RELEASE_RESULTS="$(mktemp)"
RUBY_RELEASE_SKIP_REASON=""

RUBY_PIN_CURRENT="$(read_ruby_version_pin .ruby-version)"
LATEST_RUBY="$(get_latest_ruby_release)"

if [ -z "$LATEST_RUBY" ]; then
  RUBY_RELEASE_SKIP_REASON="endoflife.date query failed (network or schema change)."
  echo "  $RUBY_RELEASE_SKIP_REASON"
elif [ -z "$RUBY_PIN_CURRENT" ]; then
  RUBY_RELEASE_SKIP_REASON="Could not parse .ruby-version for the Ruby release comparison."
  echo "  $RUBY_RELEASE_SKIP_REASON"
else
  if [ "$RUBY_PIN_CURRENT" != "$LATEST_RUBY" ] \
     && [ "$(compare_semver "$RUBY_PIN_CURRENT" "$LATEST_RUBY")" = "newer" ]; then
    echo "  - ruby (.ruby-version): ${RUBY_PIN_CURRENT} -> ${LATEST_RUBY}"
    echo "ruby|${RUBY_PIN_CURRENT}|${LATEST_RUBY}" >> "$RUBY_RELEASE_RESULTS"
  else
    echo "  .ruby-version pins ${RUBY_PIN_CURRENT}; newest supported series is ${LATEST_RUBY}."
  fi
fi

RUBY_RELEASE_COUNT="$(wc -l < "$RUBY_RELEASE_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$RUBY_RELEASE_COUNT" ] && RUBY_RELEASE_COUNT=0

# ---------------------------------------------------------------------------
# Ubuntu LTS base (Slinky Slurm images)
#
# Slinky publishes every Slurm image per Ubuntu LTS base
# (``<slurm>-ubuntu24.04``, ``<slurm>-ubuntu26.04``) and GCO pins one base
# through SLURM_IMAGE_TAG in gco/slurm_config.py. The image sweep above
# deliberately compares within a tag's variant family — a newer Slurm patch
# on the same base is drift there, a newer base never is — so without this
# section the pin could ride an Ubuntu release towards end of life with
# nothing in the report saying so. The cue fires once the newest LTS has
# shipped its first point release (get_latest_ubuntu_lts) and the registry
# carries the pinned Slurm version on that base; until upstream publishes
# that variant there is nothing to move to, and the section says so without
# a finding. Informational: changing base is a deliberate move (re-run the
# live Slurm validation), not a security patch.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking Ubuntu LTS base (Slurm images) ==="

UBUNTU_LTS_RESULTS="$(mktemp)"
UBUNTU_LTS_SKIP_REASON=""

SLURM_IMAGE_TAG_CURRENT="$(extract_python_string_constant SLURM_IMAGE_TAG gco/slurm_config.py)"
SLURM_IMAGE_UBUNTU="$(ubuntu_variant_release "$SLURM_IMAGE_TAG_CURRENT")"
# The registry probe uses slurmd: every Slinky daemon image shares the one
# tag, and the chart-values walk above already yielded its repository.
SLURMD_REPOSITORY="$(printf '%s\n' "${CHART_VALUE_IMAGES:-}" | sed -nE 's#^([^|]*/slurmd):.*$#\1#p' | head -1)"
if [ -z "$SLURM_IMAGE_TAG_CURRENT" ]; then
  UBUNTU_LTS_SKIP_REASON="Could not parse SLURM_IMAGE_TAG from gco/slurm_config.py for the Ubuntu LTS comparison."
  echo "  $UBUNTU_LTS_SKIP_REASON"
elif [ -z "$SLURM_IMAGE_UBUNTU" ]; then
  echo "  SLURM_IMAGE_TAG ${SLURM_IMAGE_TAG_CURRENT} is not an Ubuntu variant; nothing to compare."
else
  LATEST_UBUNTU_LTS="$(get_latest_ubuntu_lts)"
  if [ -z "$LATEST_UBUNTU_LTS" ]; then
    UBUNTU_LTS_SKIP_REASON="endoflife.date query failed (network or schema change)."
    echo "  $UBUNTU_LTS_SKIP_REASON"
  elif [ "$(compare_semver "$SLURM_IMAGE_UBUNTU" "$LATEST_UBUNTU_LTS")" != "newer" ]; then
    echo "  Slurm images are on ubuntu${SLURM_IMAGE_UBUNTU}; newest adoptable Ubuntu LTS is ${LATEST_UBUNTU_LTS}."
  elif [ -z "$SLURMD_REPOSITORY" ]; then
    UBUNTU_LTS_SKIP_REASON="Could not find the slurmd image repository in lambda/helm-installer/charts.yaml for the Ubuntu LTS comparison."
    echo "  $UBUNTU_LTS_SKIP_REASON"
  else
    UBUNTU_LTS_CANDIDATE="${SLURM_IMAGE_TAG_CURRENT%-ubuntu*}-ubuntu${LATEST_UBUNTU_LTS}"
    slurmd_tags=""
    if ! slurmd_tags="$(skopeo list-tags "${SCAN_SKOPEO_RETRY[@]}" "docker://${SLURMD_REPOSITORY}" 2>/dev/null \
      | jq -r '.Tags[]' 2>/dev/null)" || [ -z "$slurmd_tags" ]; then
      mark_scan_incomplete "Container registry tag lookup failed for ${SLURMD_REPOSITORY} (Ubuntu LTS comparison)."
    elif tag_listed "$UBUNTU_LTS_CANDIDATE" "$slurmd_tags"; then
      echo "  - SLURM_IMAGE_TAG (gco/slurm_config.py): ${SLURM_IMAGE_TAG_CURRENT} -> ${UBUNTU_LTS_CANDIDATE} (Ubuntu ${LATEST_UBUNTU_LTS} LTS)"
      echo "SLURM_IMAGE_TAG (gco/slurm_config.py)|${SLURM_IMAGE_TAG_CURRENT}|${UBUNTU_LTS_CANDIDATE}" >> "$UBUNTU_LTS_RESULTS"
    else
      echo "  Ubuntu ${LATEST_UBUNTU_LTS} LTS is adoptable, but ${SLURMD_REPOSITORY} does not publish ${UBUNTU_LTS_CANDIDATE} yet; nothing to move to."
    fi
  fi
fi

UBUNTU_LTS_COUNT="$(wc -l < "$UBUNTU_LTS_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$UBUNTU_LTS_COUNT" ] && UBUNTU_LTS_COUNT=0

# ---------------------------------------------------------------------------
# Runner images
#
# `runs-on: ubuntu-latest` is not a version pin, so Dependabot has nothing to
# bump and the platform underneath every job changes only when GitHub moves the
# label. Two opposite mistakes are possible: staying on an explicitly pinned
# image long after a newer one is generally available (and eventually on one
# upstream has marked deprecated, which is a removal notice), or chasing an
# image that is still in preview.
#
# check_runner_images.py reports those separately: `--format rows` is drift to
# act on (newer GA, or deprecated), `--format notes` is context (a newer image
# exists but is preview, so the current pin is deliberate). It exits 2 without
# printing anything when the upstream catalog cannot be read, which is treated
# as a skip here rather than as an all-clear.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking runner images ==="

RUNNER_IMAGE_RESULTS="$(mktemp)"
RUNNER_IMAGE_NOTES="$(mktemp)"
RUNNER_IMAGE_SKIP_REASON=""

if python3 .github/scripts/check_runner_images.py --format rows > "$RUNNER_IMAGE_RESULTS" 2>/dev/null; then
  python3 .github/scripts/check_runner_images.py --format notes > "$RUNNER_IMAGE_NOTES" 2>/dev/null || true
  while IFS='|' read -r label current recommended; do
    [ -z "$label" ] && continue
    echo "  - runner ${label}: ${current} -> ${recommended}"
  done < "$RUNNER_IMAGE_RESULTS"
  while IFS='|' read -r label current recommended; do
    [ -z "$label" ] && continue
    echo "  ${label} pins ${current}; ${recommended} exists but is still in preview."
  done < "$RUNNER_IMAGE_NOTES"
  if [ ! -s "$RUNNER_IMAGE_RESULTS" ]; then
    echo "  every runner label in use is the newest generally-available image."
  fi
else
  RUNNER_IMAGE_SKIP_REASON="Could not read the actions/runner-images catalog (network or upstream README change)."
  echo "  $RUNNER_IMAGE_SKIP_REASON"
  : > "$RUNNER_IMAGE_RESULTS"
fi

RUNNER_IMAGE_COUNT="$(wc -l < "$RUNNER_IMAGE_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$RUNNER_IMAGE_COUNT" ] && RUNNER_IMAGE_COUNT=0

# ---------------------------------------------------------------------------
# NVIDIA Run:ai API contract (public endpoint — no credentials)
#
# `gco capacity runai` reads six routes of the NVIDIA Run:ai control-plane REST
# API, declared with every field it reads in gco/config/runai_api_contract.json.
# NVIDIA publishes the API reference per version with the OpenAPI document
# embedded in each page, so check_runai_api_contract.py checks every published
# version from the contract's min_version on, plus the unversioned latest,
# without a Run:ai installation. A row is a route missing or deprecated, a
# parameter, value or field missing (the reader breaks on that version), or a
# newly published version that still satisfies the contract (record it in
# reviewed_versions). It exits 2 without rows when the reference cannot be
# read, which is a skip here, never an all-clear.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking NVIDIA Run:ai API contract ==="
RUNAI_API_RESULTS="$(mktemp)"
RUNAI_API_SKIP_REASON=""
if python3 .github/scripts/check_runai_api_contract.py --format rows > "$RUNAI_API_RESULTS" 2>/dev/null; then
  while IFS='|' read -r runai_version runai_route runai_finding _; do
    [ -z "$runai_version" ] && continue
    echo "  - Run:ai API ${runai_version}: ${runai_route}: ${runai_finding}"
  done < "$RUNAI_API_RESULTS"
  if [ ! -s "$RUNAI_API_RESULTS" ]; then
    echo "  every published version from the contract's minimum serves what the reader uses."
  fi
else
  RUNAI_API_SKIP_REASON="Could not read the NVIDIA Run:ai API reference (network, or the page layout changed)."
  echo "  $RUNAI_API_SKIP_REASON"
  : > "$RUNAI_API_RESULTS"
fi
RUNAI_API_COUNT="$(wc -l < "$RUNAI_API_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$RUNAI_API_COUNT" ] && RUNAI_API_COUNT=0

# ---------------------------------------------------------------------------
# CI tooling pins (public endpoints — no AWS creds)
#
# The workflows install their own pinned tooling — Trivy (cve-scan.yml /
# security.yml), actionlint (lint.yml), Helm + kubectl (deps-scan.yml), and
# kubeconform, Calico, and Metrics Server (integration-tests.yml) — from plain
# ``*_VERSION`` env strings. The integration workflow also pins kind + its node
# image on the ``helm/kind-action`` step. None are ``uses:`` refs or Dockerfile
# ``FROM`` lines, so Dependabot never sees them. Compare each against upstream.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking CI tooling pins ==="

CI_TOOLING_RESULTS="$(mktemp)"

# check_github_tool <display-name> <current-pin> <owner/repo> <ref-url>
# Records drift when the pinned semver is behind the latest GitHub Release.
check_github_tool() {
  local name="$1" current="$2" repo="$3" url="$4" latest=""
  if [ -z "$current" ]; then
    mark_scan_incomplete "Could not parse the committed version pin for ${name}."
    return 0
  fi
  latest="$(get_latest_github_release_tag "$repo")"
  if [ -z "$latest" ]; then
    mark_scan_incomplete "GitHub release lookup failed for ${name} (${repo})$(github_api_failure_hint)."
    return 0
  fi
  if [ "$current" != "$latest" ] \
     && [ "$(compare_semver "$current" "$latest")" = "newer" ]; then
    echo "  - ${name}: ${current} -> ${latest}"
    echo "${name}|${current}|${latest}|${url}" >> "$CI_TOOLING_RESULTS"
  fi
}

# Trivy (aquasecurity/trivy) — the version-input default of the
# install-trivy composite action, the single pin every caller inherits.
TRIVY_PIN="$(extract_install_trivy_pin .github/actions/install-trivy/action.yml | head -1)"
check_github_tool "Trivy (install-trivy action default)" "$TRIVY_PIN" "aquasecurity/trivy" \
  "https://github.com/aquasecurity/trivy/releases"

# actionlint (rhysd/actionlint) — lint.yml downloads this release archive.
ACTIONLINT_PIN="$(extract_workflow_env_pin ACTIONLINT_VERSION | head -1)"
check_github_tool "actionlint (ACTIONLINT_VERSION)" "$ACTIONLINT_PIN" "rhysd/actionlint" \
  "https://github.com/rhysd/actionlint/releases"

# pip-audit (pypa/pip-audit) — PIP_AUDIT_VERSION, the single-job pin
# security:pip-audit:deps installs to audit requirements-lock.txt.
PIP_AUDIT_PIN="$(extract_workflow_env_pin PIP_AUDIT_VERSION | head -1)"
check_github_tool "pip-audit (PIP_AUDIT_VERSION)" "$PIP_AUDIT_PIN" "pypa/pip-audit" \
  "https://github.com/pypa/pip-audit/releases"
# cfn-lint (aws-cloudformation/cfn-lint) — CFN_LINT_VERSION, the single-job pin
# unit:cdk:partitions installs. Each release carries every Region's
# CloudFormation registry as of its date, so a stale pin lags the Regions.
CFN_LINT_PIN="$(extract_workflow_env_pin CFN_LINT_VERSION | head -1)"
check_github_tool "cfn-lint (CFN_LINT_VERSION)" "$CFN_LINT_PIN" "aws-cloudformation/cfn-lint" \
  "https://github.com/aws-cloudformation/cfn-lint/releases"

# Helm (helm/helm) — the authenticated RUN-line pin in
# lambda/helm-installer/Dockerfile, the single source every CI job derives
# its HELM_VERSION/HELM_SHA256 from at runtime.
HELM_PIN="$(extract_helm_installer_pins lambda/helm-installer/Dockerfile | awk -F'|' '$1=="HELM_VERSION"{print $2}' | head -1)"
check_github_tool "Helm (helm-installer Dockerfile)" "$HELM_PIN" "helm/helm" \
  "https://github.com/helm/helm/releases"

# kubeconform (yannh/kubeconform) — KUBECONFORM_VERSION the
# integration:k8s:manifest-schema job installs to schema-validate the K8s
# manifests. Plain env pin Dependabot doesn't watch; a stale kubeconform
# silently validates against outdated Kubernetes schemas.
KUBECONFORM_PIN="$(extract_workflow_env_pin KUBECONFORM_VERSION | head -1)"
check_github_tool "kubeconform (KUBECONFORM_VERSION)" "$KUBECONFORM_PIN" "yannh/kubeconform" \
  "https://github.com/yannh/kubeconform/releases"

# Metrics Server (kubernetes-sigs/metrics-server) — kind installs this pin so
# the inference proxy HPA must reach ScalingActive, mirroring the EKS managed
# add-on contract used in production.
METRICS_SERVER_PIN="$(extract_workflow_env_pin METRICS_SERVER_VERSION | head -1)"
check_github_tool \
  "Metrics Server (METRICS_SERVER_VERSION)" \
  "$METRICS_SERVER_PIN" \
  "kubernetes-sigs/metrics-server" \
  "https://github.com/kubernetes-sigs/metrics-server/releases"

# Calico (projectcalico/calico) — kind installs the authenticated release
# manifest so NetworkPolicy behavior is exercised by the E2E job.
CALICO_PIN="$(extract_workflow_env_pin CALICO_VERSION | head -1)"
check_github_tool "Calico (CALICO_VERSION)" "$CALICO_PIN" "projectcalico/calico" \
  "https://github.com/projectcalico/calico/releases"

# Crossplane function-go-templating (crossplane-contrib/function-go-templating)
# — the composition Function package post-helm-crossplane.yaml installs when
# helm.crossplane is on. The Argo CD, Crossplane and Crossview charts (and
# Crossview's image) are charts.yaml pins the Helm sections above cover; this
# xpkg reference is the one add-on pin outside charts.yaml, and it is not an
# ``image:`` line, so no image sweep would notice it ageing.
FUNCTION_GO_TEMPLATING_PIN="$(extract_crossplane_function_pin \
  lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml function-go-templating \
  | head -1)"
check_github_tool "Crossplane function-go-templating (post-helm-crossplane.yaml)" \
  "$FUNCTION_GO_TEMPLATING_PIN" "crossplane-contrib/function-go-templating" \
  "https://github.com/crossplane-contrib/function-go-templating/releases"

# kind (kubernetes-sigs/kind) — the kind binary on the kind-action steps.
# check_version_pins.py (Version Consistency) reports steps that disagree.
KIND_PIN="$(extract_kind_pins .github/workflows/integration-tests.yml | awk -F'|' '$1=="kind"{print $2}' | head -1)"
check_github_tool "kind" "$KIND_PIN" "kubernetes-sigs/kind" \
  "https://github.com/kubernetes-sigs/kind/releases"

# kubectl — the authenticated RUN-line pin in lambda/helm-installer/
# Dockerfile (the single source the CI jobs derive from); compared against
# the stable release for its own minor line (dl.k8s.io), the same source
# the Dockerfile.dev kubectl pin uses.
KUBECTL_WF_PIN="$(extract_helm_installer_pins lambda/helm-installer/Dockerfile | awk -F'|' '$1=="KUBECTL_VERSION"{print $2}' | head -1)"
if [ -n "$KUBECTL_WF_PIN" ]; then
  kubectl_minor="$(echo "${KUBECTL_WF_PIN#v}" | cut -d. -f1-2)"
  if ! kubectl_latest="$(curl -fsSL --max-time 15 "${SCAN_CURL_RETRY[@]}" \
    "https://dl.k8s.io/release/stable-${kubectl_minor}.txt" 2>/dev/null | tr -d '[:space:]')" \
     || [ -z "$kubectl_latest" ]; then
    mark_scan_incomplete "kubectl stable-version lookup failed for minor ${kubectl_minor}."
  elif [ "$KUBECTL_WF_PIN" != "$kubectl_latest" ] \
     && [ "$(compare_semver "$KUBECTL_WF_PIN" "$kubectl_latest")" = "newer" ]; then
    echo "  - kubectl (helm-installer Dockerfile): ${KUBECTL_WF_PIN} -> ${kubectl_latest}"
    echo "kubectl (helm-installer Dockerfile)|${KUBECTL_WF_PIN}|${kubectl_latest}|https://kubernetes.io/releases/" >> "$CI_TOOLING_RESULTS"
  fi
else
  mark_scan_incomplete "Could not parse the kubectl pin from lambda/helm-installer/Dockerfile."
fi

# kind node image (kindest/node) — report a newer PATCH within the pinned K8s
# minor only. Jumping minors is governed by the kind release, not free drift,
# so scoping to the same minor avoids false "upgrade" noise. The pin is tag
# AND digest (the digest half is checked in the Docker section above), so the
# tag is taken from the split reference, never from the text after the last
# colon, which for a digest-pinned image is the digest.
KIND_NODE_PIN="$(extract_kind_pins .github/workflows/integration-tests.yml | awk -F'|' '$1=="kind-node"{print $2}' | head -1)"
if [ -n "$KIND_NODE_PIN" ]; then
  if kind_node_parts="$(split_pinned_image_ref "$KIND_NODE_PIN")"; then
    node_tag="$(echo "$kind_node_parts" | cut -d'|' -f2)"
  else
    # Tag only: still check the tag for a newer patch. check_version_pins.py
    # reports the missing digest under Version Consistency, because the pin
    # names a different image after every kind release until a digest binds it.
    node_tag="${KIND_NODE_PIN##*:}"
  fi
  node_minor="$(echo "${node_tag#v}" | cut -d. -f1-2)"
  if ! node_latest="$(skopeo list-tags "${SCAN_SKOPEO_RETRY[@]}" "docker://docker.io/kindest/node" 2>/dev/null \
    | jq -r '.Tags[]' 2>/dev/null \
    | grep -E "^v?${node_minor}\.[0-9]+$" \
    | sort -V | tail -1)" || [ -z "$node_latest" ]; then
    mark_scan_incomplete "Container registry lookup failed for kindest/node minor ${node_minor}."
  elif [ "$node_tag" != "$node_latest" ] \
     && [ "$(compare_semver "$node_tag" "$node_latest")" = "newer" ]; then
    echo "  - kind node image (kindest/node): ${node_tag} -> ${node_latest}"
    echo "kind node image (kindest/node)|${node_tag}|${node_latest}|https://hub.docker.com/r/kindest/node/tags" >> "$CI_TOOLING_RESULTS"
  fi
else
  mark_scan_incomplete "Could not parse the kind node-image pin from integration-tests.yml."
fi

# datreeio/CRDs-catalog — validate_k8s_manifests.py reads CRD schemas at one
# commit of the catalog's main branch (CRD_CATALOG_COMMIT), so an upstream
# schema change reaches integration:k8s:manifest-schema only when the pin
# moves. The catalog has published no release since 2023, so drift is main
# having moved past the pin: set the constant to main's head and re-run the
# validator.
CRD_CATALOG_PIN="$(extract_python_string_constant CRD_CATALOG_COMMIT .github/scripts/validate_k8s_manifests.py)"
if ! [[ "$CRD_CATALOG_PIN" =~ ^[0-9a-f]{40}$ ]]; then
  mark_scan_incomplete "Could not parse CRD_CATALOG_COMMIT from .github/scripts/validate_k8s_manifests.py."
elif ! crd_catalog_head="$(github_api_get "https://api.github.com/repos/datreeio/CRDs-catalog/commits/main" \
    | jq -r '.sha // empty' 2>/dev/null)" || ! [[ "$crd_catalog_head" =~ ^[0-9a-f]{40}$ ]]; then
  mark_scan_incomplete "GitHub commit lookup failed for datreeio/CRDs-catalog main$(github_api_failure_hint)."
elif [ "$CRD_CATALOG_PIN" != "$crd_catalog_head" ]; then
  echo "  - datreeio/CRDs-catalog (CRD_CATALOG_COMMIT): ${CRD_CATALOG_PIN:0:12} -> ${crd_catalog_head:0:12}"
  echo "datreeio/CRDs-catalog (CRD_CATALOG_COMMIT)|${CRD_CATALOG_PIN:0:12}|${crd_catalog_head:0:12}|https://github.com/datreeio/CRDs-catalog/compare/${CRD_CATALOG_PIN}...${crd_catalog_head}" >> "$CI_TOOLING_RESULTS"
fi

CI_TOOLING_COUNT="$(wc -l < "$CI_TOOLING_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$CI_TOOLING_COUNT" ] && CI_TOOLING_COUNT=0

# ---------------------------------------------------------------------------
# Version consistency (no network, except the HyperPod rows)
#
# Some versions are pinned in more than one place and must move together.
# The other sections answer "is this pin behind upstream?"; this one answers
# "do the copies of this pin agree with each other?" — a class of drift that
# otherwise only surfaces when a formatter/linter behaves differently in CI
# than it does locally, or a Lambda ships a library CI never ran.
#
# .github/scripts/check_version_pins.py makes every file-only comparison:
# ruff and the other pre-commit hooks against their package pins, the Python
# series and the Node.js major, npm, the CDK CLI, workflow env pins, Helm and
# kubectl, the kind steps, the kubernetes client against cdk.json, exact
# [build-system] requires, per-Lambda requirements, the TLS sidecar's image
# against its smoke-manifest copy, and image digests (its docstring names
# every source). lint:pins:consistency runs the same script
# on every pull request, so a row here is a standing reminder (the client
# one minor behind the cluster) or drift that reached the branch without
# that job. --format rows prints what|pinned values and exits 0 whenever it
# ran, so a non-zero exit is the check failing, and the scan is incomplete.
#
# Two kinds of row stay here: check_npm_package_management (security.yml
# runs it on every pull request too), and the SageMaker HyperPod rows, which
# compare cdk.json with the minors the EKS Kubernetes version section looked
# up with AWS credentials.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking version consistency ==="

CONSISTENCY_RESULTS="$(mktemp)"
VERSION_PIN_ROWS="$(mktemp)"
VERSION_PIN_ERRORS="$(mktemp)"
if python3 "${SCAN_SCRIPT_DIR}/check_version_pins.py" --root . --format rows \
    > "$VERSION_PIN_ROWS" 2> "$VERSION_PIN_ERRORS"; then
  while IFS='|' read -r pin_what pin_detail; do
    [ -n "$pin_what" ] || continue
    echo "  - ${pin_what}: ${pin_detail}"
    echo "${pin_what}|${pin_detail}" >> "$CONSISTENCY_RESULTS"
  done < "$VERSION_PIN_ROWS"
else
  sed 's/^/    /' "$VERSION_PIN_ERRORS" >&2
  mark_scan_incomplete "The version-pin consistency check (check_version_pins.py) failed; inspect its error above."
fi
rm -f "$VERSION_PIN_ROWS" "$VERSION_PIN_ERRORS"

NPM_MANAGEMENT_PROBLEMS="$(check_npm_package_management . .github/dependabot.yml)"
if [ -n "$NPM_MANAGEMENT_PROBLEMS" ]; then
  while IFS='|' read -r manifest problem; do
    [ -n "$manifest" ] || continue
    echo "  - npm dependency management: ${manifest}: ${problem}"
    echo "npm dependency management|${manifest}: ${problem}" >> "$CONSISTENCY_RESULTS"
  done <<< "$NPM_MANAGEMENT_PROBLEMS"
fi

# SageMaker HyperPod's node AMI trails new EKS minors by weeks, so a Region
# with HyperPod on runs the newest minor HyperPod supports (the EKS version
# check looked it up) rather than cdk.json's — via ``gco release validate
# --kubernetes-version`` and the ``kubernetes_version`` CDK context. Like the
# kubernetes client lag check_version_pins.py reports, the gap is a standing
# fact nobody would otherwise be reminded of; it closes on its own when
# HyperPod catches up.
HYPERPOD_K8S_LAG_CURRENT="$(extract_k8s_version cdk.json)"
if [ -n "$HYPERPOD_NEWEST_K8S" ] \
   && [ "$(compare_semver "$HYPERPOD_K8S_LAG_CURRENT" "$HYPERPOD_NEWEST_K8S")" = "older" ]; then
  if [ "$HYPERPOD_NEWEST_K8S" = "$HYPERPOD_AMI_NEWEST_K8S" ]; then
    echo "  - HyperPod EKS minor vs cdk.json: HyperPod node AMIs stop at ${HYPERPOD_NEWEST_K8S}, cdk.json pins ${HYPERPOD_K8S_LAG_CURRENT}"
    echo "SageMaker HyperPod EKS minor (cdk.json / HyperPod node AMIs)|HyperPod node AMIs stop at ${HYPERPOD_NEWEST_K8S}; cdk.json kubernetes_version is ${HYPERPOD_K8S_LAG_CURRENT}. A Region with HyperPod on runs ${HYPERPOD_NEWEST_K8S} (gco release validate --kubernetes-version ${HYPERPOD_NEWEST_K8S})" >> "$CONSISTENCY_RESULTS"
  else
    echo "  - HyperPod EKS minor vs cdk.json: HyperPod's CreateCluster accepts up to ${HYPERPOD_NEWEST_K8S}, cdk.json pins ${HYPERPOD_K8S_LAG_CURRENT}"
    echo "SageMaker HyperPod EKS minor (cdk.json / HyperPod CreateCluster)|HyperPod's CreateCluster accepts EKS up to ${HYPERPOD_NEWEST_K8S} (HYPERPOD_CREATE_CLUSTER_NEWEST_K8S); cdk.json kubernetes_version is ${HYPERPOD_K8S_LAG_CURRENT}. A Region with HyperPod on runs ${HYPERPOD_NEWEST_K8S} (gco release validate --kubernetes-version ${HYPERPOD_NEWEST_K8S})" >> "$CONSISTENCY_RESULTS"
  fi
fi
# The node AMI tree reaching past HYPERPOD_CREATE_CLUSTER_NEWEST_K8S is the
# cue to find out whether CreateCluster has caught up. It cannot be asked
# (there is no dry run), so the test is a release run at the newer minor with
# the pin raised on a branch: the run creates a HyperPod cluster.
if [ -n "$HYPERPOD_AMI_NEWEST_K8S" ] && [ -n "$HYPERPOD_NEWEST_K8S" ] \
   && [ "$HYPERPOD_NEWEST_K8S" != "$HYPERPOD_AMI_NEWEST_K8S" ]; then
  echo "  - HyperPod CreateCluster pin vs node AMIs: HyperPod node AMIs reach ${HYPERPOD_AMI_NEWEST_K8S}, HYPERPOD_CREATE_CLUSTER_NEWEST_K8S is ${HYPERPOD_NEWEST_K8S}"
  echo "SageMaker HyperPod CreateCluster minor (cli/hyperpod_preflight.py / HyperPod node AMIs)|HyperPod node AMIs reach ${HYPERPOD_AMI_NEWEST_K8S}; HYPERPOD_CREATE_CLUSTER_NEWEST_K8S is ${HYPERPOD_NEWEST_K8S}. Raise the pin on a branch and run gco release validate --kubernetes-version ${HYPERPOD_AMI_NEWEST_K8S}: the run creates a HyperPod cluster, which is the only test of what CreateCluster accepts" >> "$CONSISTENCY_RESULTS"
fi

CONSISTENCY_COUNT="$(wc -l < "$CONSISTENCY_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$CONSISTENCY_COUNT" ] && CONSISTENCY_COUNT=0

# ---------------------------------------------------------------------------
# Base-image security epochs (no network)
#
# The service, dashboard and dev images (Debian) and the helm-installer and
# tls-certificate-manager Lambdas (AL2023) pull OS security patches at build
# time behind a hand-bumped ``*_SECURITY_EPOCH`` ARG that busts the CI layer
# cache. Nothing else
# reminds anyone to move the date, so a stale epoch silently reuses an old
# upgrade layer. Trivy's container scan is the backstop; this flags an epoch
# older than the window as the proactive nudge. Only the real Dockerfiles
# are scanned — the generated ``*-build`` staging copies are skipped.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking base-image security epochs ==="

EPOCH_RESULTS="$(mktemp)"
EPOCH_FILES=(service_images/Dockerfile.* Dockerfile.dev Dockerfile.dashboard lambda/helm-installer/Dockerfile lambda/tls-certificate-manager/Dockerfile)
for df in "${EPOCH_FILES[@]}"; do
  [ -f "$df" ] || continue
  extract_security_epochs "$df" | while IFS='|' read -r epoch_arg epoch_date; do
    [ -z "$epoch_date" ] && continue
    epoch_age="$(days_since "$epoch_date")"
    [ -z "$epoch_age" ] && continue
    if [ "$epoch_age" -gt "$SECURITY_EPOCH_STALE_DAYS" ]; then
      echo "  - ${df} (${epoch_arg}): ${epoch_date} (${epoch_age} days old)"
      echo "${df}|${epoch_arg}|${epoch_date}|${epoch_age}" >> "$EPOCH_RESULTS"
    fi
  done
done

EPOCH_COUNT="$(wc -l < "$EPOCH_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$EPOCH_COUNT" ] && EPOCH_COUNT=0

# ---------------------------------------------------------------------------
# Suppression expiries (no network)
#
# ``.trivyignore`` / ``.pip-audit-ignore`` / ``.npm-audit-ignore`` entries
# carry an ``exp:YYYY-MM-DD`` marker. The CI validators hard-fail a PR on the
# day an entry expires; this surfaces entries expiring *soon* so they get
# re-evaluated (fixed upstream? extend with a new justification?) before they
# break a build.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking suppression expiries ==="

SUPPRESSION_RESULTS="$(mktemp)"
for supfile in .github/config/.trivyignore .github/config/.pip-audit-ignore .github/config/.npm-audit-ignore; do
  [ -f "$supfile" ] || continue
  supbase="$(basename "$supfile")"
  parse_suppression_expiries "$supfile" | while IFS='|' read -r sup_id sup_date; do
    [ -z "$sup_date" ] && continue
    sup_left="$(days_until "$sup_date")"
    [ -z "$sup_left" ] && continue
    if [ "$sup_left" -le "$SUPPRESSION_EXPIRY_WARN_DAYS" ]; then
      echo "  - ${supbase}: ${sup_id} expires ${sup_date} (${sup_left} days)"
      echo "${supbase}|${sup_id}|${sup_date}|${sup_left}" >> "$SUPPRESSION_RESULTS"
    fi
  done
done

SUPPRESSION_COUNT="$(wc -l < "$SUPPRESSION_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$SUPPRESSION_COUNT" ] && SUPPRESSION_COUNT=0

# ---------------------------------------------------------------------------
# Lockfile freshness (no network)
#
# ``requirements-lock.txt`` is compiled from ``pyproject.toml`` with
# ``pip-compile --all-extras``. Every direct pin must be exact and concrete
# (a group may name a package bare when another entry pins it) and is matched
# to the lock by normalized name, canonical marker identity, and version.
# Missing or mismatched records mean the lock is stale; unrelated transitive
# pins are ignored.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking lockfile freshness ==="

LOCKFILE_RESULTS="$(mktemp)"
LOCKFILE_RAW="$(mktemp)"
if check_lockfile_freshness pyproject.toml requirements-lock.txt > "$LOCKFILE_RAW"; then
  while IFS='|' read -r lock_name expected_version locked_version; do
    [ -z "$lock_name" ] && continue
    if [ "$locked_version" = "<missing>" ]; then
      echo "  - direct dep missing from requirements-lock.txt: ${lock_name}==${expected_version}"
    else
      echo "  - direct dep version mismatch: ${lock_name}==${expected_version} (lock has ${locked_version})"
    fi
    echo "${lock_name}|${expected_version}|${locked_version}" >> "$LOCKFILE_RESULTS"
  done < "$LOCKFILE_RAW"
else
  mark_scan_incomplete "Lockfile freshness validation failed; inspect its error above."
fi
rm -f "$LOCKFILE_RAW"

LOCKFILE_COUNT="$(wc -l < "$LOCKFILE_RESULTS" 2>/dev/null | tr -d ' ')"
[ -z "$LOCKFILE_COUNT" ] && LOCKFILE_COUNT=0

# ---------------------------------------------------------------------------
# Accelerator catalog and Karpenter NodePools
#
# The deterministic check always runs and validates the reviewed catalog
# against every NodePool plus the exact cdk.json capacity-history watch list.
# With AWS credentials, the monthly job also compares the catalog against the
# union of NVIDIA GPU / AWS Neuron types returned across enabled commercial
# Regions. Ordinary policy/catalog drift joins the rolling dependency issue;
# execution or parser failures become one operational finding, never a
# false-clean result.
# ---------------------------------------------------------------------------
echo ""
echo "=== Checking accelerator catalog and Karpenter NodePools ==="

ACCELERATOR_OFFLINE_REPORT="$(mktemp)"
ACCELERATOR_ONLINE_REPORT="$(mktemp)"
ACCELERATOR_ONLINE_SUMMARY="$(mktemp)"
ACCELERATOR_OFFLINE_ERROR="$(mktemp)"
ACCELERATOR_ONLINE_ERROR="$(mktemp)"
ACCELERATOR_OFFLINE_COUNT=0
ACCELERATOR_ONLINE_COUNT=0
ACCELERATOR_SKIP_REASON=""
ACCELERATOR_SUMMARY_SKIP_REASON=""

write_accelerator_operational_report() {
  local report_path="$1" title="$2" detail="$3" error_path="$4"
  {
    echo "## ${title}"
    echo ""
    echo "**Status: OPERATIONAL ERROR.**"
    echo ""
    echo "### Accelerator maintenance check could not complete"
    echo ""
    echo "- **Why:** ${detail}"
    echo "- **Recommended change:** Re-run the command locally, repair the tool or credentials, and do not treat this scan as current until it succeeds."
    if [ -s "$error_path" ]; then
      echo "- **Tool output:**"
      sed 's/^/    /' "$error_path"
    fi
  } > "$report_path"
}

record_accelerator_operational_error() {
  local report_path="$1" title="$2" detail="$3" error_path="$4"
  write_accelerator_operational_report "$report_path" "$title" "$detail" "$error_path"
  mark_scan_incomplete "${title}: ${detail}"
}

python3 scripts/accelerator_catalog.py validate \
  --format markdown \
  --output "$ACCELERATOR_OFFLINE_REPORT" \
  2>"$ACCELERATOR_OFFLINE_ERROR"
ACCELERATOR_OFFLINE_STATUS=$?
if [ "$ACCELERATOR_OFFLINE_STATUS" -eq 0 ]; then
  echo "  Offline NodePool/watch-list policy is current."
elif [ "$ACCELERATOR_OFFLINE_STATUS" -eq 1 ]; then
  ACCELERATOR_OFFLINE_COUNT="$(grep -c '^### ' "$ACCELERATOR_OFFLINE_REPORT" || true)"
  if ! [[ "$ACCELERATOR_OFFLINE_COUNT" =~ ^[1-9][0-9]*$ ]]; then
    ACCELERATOR_OFFLINE_COUNT=1
    record_accelerator_operational_error \
      "$ACCELERATOR_OFFLINE_REPORT" \
      "Offline accelerator catalog validation" \
      "The validator reported drift but emitted no parseable actionable findings." \
      "$ACCELERATOR_OFFLINE_ERROR"
  else
    echo "  Found ${ACCELERATOR_OFFLINE_COUNT} offline accelerator policy finding(s)."
  fi
else
  ACCELERATOR_OFFLINE_COUNT=1
  record_accelerator_operational_error \
    "$ACCELERATOR_OFFLINE_REPORT" \
    "Offline accelerator catalog validation" \
    "The deterministic validator exited with status ${ACCELERATOR_OFFLINE_STATUS}." \
    "$ACCELERATOR_OFFLINE_ERROR"
  echo "  Offline accelerator validator failed operationally."
fi

if ! aws sts get-caller-identity >/dev/null 2>&1; then
  ACCELERATOR_SKIP_REASON="No AWS credentials available for the online EC2 catalog check (needs ec2:DescribeRegions and ec2:DescribeInstanceTypes); offline policy validation still ran."
  echo "  $ACCELERATOR_SKIP_REASON"
else
  python3 scripts/accelerator_catalog.py check-online \
    --report "$ACCELERATOR_ONLINE_REPORT" \
    --json-summary \
    >"$ACCELERATOR_ONLINE_SUMMARY" \
    2>"$ACCELERATOR_ONLINE_ERROR"
  ACCELERATOR_ONLINE_STATUS=$?
  if [ "$ACCELERATOR_ONLINE_STATUS" -eq 0 ] || [ "$ACCELERATOR_ONLINE_STATUS" -eq 1 ]; then
    if ACCELERATOR_ONLINE_COUNT="$(parse_accelerator_drift_count "$ACCELERATOR_ONLINE_SUMMARY")"; then
      if { [ "$ACCELERATOR_ONLINE_STATUS" -eq 0 ] && [ "$ACCELERATOR_ONLINE_COUNT" -ne 0 ]; } \
         || { [ "$ACCELERATOR_ONLINE_STATUS" -eq 1 ] && [ "$ACCELERATOR_ONLINE_COUNT" -eq 0 ]; }; then
        ACCELERATOR_ONLINE_COUNT=1
        record_accelerator_operational_error \
          "$ACCELERATOR_ONLINE_REPORT" \
          "Online EC2 accelerator catalog drift" \
          "The command exit status disagreed with its JSON drift summary." \
          "$ACCELERATOR_ONLINE_ERROR"
        echo "  Online accelerator scan returned an inconsistent result."
      elif [ "$ACCELERATOR_ONLINE_COUNT" -eq 0 ]; then
        echo "  Live EC2 accelerator catalog is current."
      else
        echo "  Found ${ACCELERATOR_ONLINE_COUNT} live EC2 catalog drift finding(s)."
      fi
    else
      ACCELERATOR_ONLINE_COUNT=1
      record_accelerator_operational_error \
        "$ACCELERATOR_ONLINE_REPORT" \
        "Online EC2 accelerator catalog drift" \
        "The online scanner emitted a missing or malformed JSON summary." \
        "$ACCELERATOR_ONLINE_ERROR"
      echo "  Online accelerator scan summary could not be parsed."
    fi
  else
    ACCELERATOR_ONLINE_COUNT=1
    record_accelerator_operational_error \
      "$ACCELERATOR_ONLINE_REPORT" \
      "Online EC2 accelerator catalog drift" \
      "The online scanner exited with status ${ACCELERATOR_ONLINE_STATUS}." \
      "$ACCELERATOR_ONLINE_ERROR"
    echo "  Online accelerator scanner failed operationally."
  fi
fi

ACCELERATOR_COUNT=$((ACCELERATOR_OFFLINE_COUNT + ACCELERATOR_ONLINE_COUNT))
if [ -n "$ACCELERATOR_SKIP_REASON" ] && [ "$ACCELERATOR_COUNT" -eq 0 ]; then
  ACCELERATOR_SUMMARY_SKIP_REASON="$ACCELERATOR_SKIP_REASON"
fi

# ---------------------------------------------------------------------------
# Summary + Markdown report
# ---------------------------------------------------------------------------
echo ""
echo "=== Summary ==="
echo "Python packages outdated: $PYTHON_COUNT"
echo "Docker images outdated:   $DOCKER_COUNT"
echo "Helm charts outdated:     $HELM_COUNT"
if [ -n "$ADDON_SKIP_REASON" ]; then
  echo "EKS add-ons outdated:     (skipped)"
else
  echo "EKS add-ons outdated:     $ADDON_COUNT"
fi
if [ -n "$EKS_K8S_SKIP_REASON" ]; then
  echo "EKS Kubernetes version:   (skipped)"
else
  echo "EKS Kubernetes version:   $EKS_K8S_COUNT"
fi
if [ -n "$AURORA_SKIP_REASON" ]; then
  echo "Aurora PostgreSQL:        (skipped)"
else
  echo "Aurora PostgreSQL:        $AURORA_COUNT"
fi
if [ -n "$VALKEY_SKIP_REASON" ]; then
  echo "ElastiCache Valkey:       (skipped)"
else
  echo "ElastiCache Valkey:       $VALKEY_COUNT"
fi
if [ -n "$REGION_COORDS_SKIP_REASON" ]; then
  echo "Dashboard Region coords:  (skipped)"
else
  echo "Dashboard Region coords:  $REGION_COORDS_COUNT"
fi
if [ -n "$EMR_SKIP_REASON" ]; then
  echo "EMR Serverless release:   (skipped)"
else
  echo "EMR Serverless release:   $EMR_COUNT"
fi
if [ -n "$BEDROCK_MODEL_SKIP_REASON" ]; then
  echo "Bedrock default model:    (skipped)"
else
  echo "Bedrock default model:    $BEDROCK_MODEL_COUNT"
fi
if [ -n "$PCS_SLURM_SKIP_REASON" ]; then
  echo "PCS Slurm versions:       (skipped)"
else
  echo "PCS Slurm versions:       $PCS_SLURM_COUNT"
fi
if [ -n "$PCS_ASSETS_SKIP_REASON" ]; then
  echo "PCS scripts and AMIs:     (skipped)"
else
  echo "PCS scripts and AMIs:     $PCS_ASSETS_COUNT"
fi
if [ -n "$HMA_SKIP_REASON" ]; then
  echo "HyperPod health agent:    (skipped)"
else
  echo "HyperPod health agent:    $HMA_COUNT"
fi
if [ -n "$ACCELERATOR_SKIP_REASON" ]; then
  echo "Accelerator catalog:      ${ACCELERATOR_COUNT} (online skipped)"
else
  echo "Accelerator catalog:      $ACCELERATOR_COUNT"
fi
echo "Dockerfile.dev pins:      $DOCKERFILE_COUNT"
echo "Pre-commit hooks:         $PRECOMMIT_COUNT"
if [ -n "$CDK_ENUM_SKIP_REASON" ]; then
  echo "CDK enum constants:       (skipped)"
else
  echo "CDK enum constants:       $CDK_ENUM_COUNT"
fi
if [ -n "$PYTHON_RELEASE_SKIP_REASON" ]; then
  echo "Python release:           (skipped)"
else
  echo "Python release:           $PYTHON_RELEASE_COUNT"
fi
if [ -n "$RUBY_RELEASE_SKIP_REASON" ]; then
  echo "Ruby release:             (skipped)"
else
  echo "Ruby release:             $RUBY_RELEASE_COUNT"
fi
if [ -n "$UBUNTU_LTS_SKIP_REASON" ]; then
  echo "Ubuntu LTS base:          (skipped)"
else
  echo "Ubuntu LTS base:          $UBUNTU_LTS_COUNT"
fi
if [ -n "$RUNNER_IMAGE_SKIP_REASON" ]; then
  echo "Runner images:            (skipped)"
else
  echo "Runner images:            $RUNNER_IMAGE_COUNT"
fi
if [ -n "$RUNAI_API_SKIP_REASON" ]; then
  echo "Run:ai API contract:      (skipped)"
else
  echo "Run:ai API contract:      $RUNAI_API_COUNT"
fi
if [ -n "$AUTOPILOT_SKIP_REASON" ]; then
  echo "GCO autopilot pins:       (skipped)"
else
  echo "GCO autopilot pins:       $AUTOPILOT_COUNT"
fi
echo "CI tooling pins:          $CI_TOOLING_COUNT"
echo "Version consistency:      $CONSISTENCY_COUNT"
echo "Base-image epochs:        $EPOCH_COUNT"
echo "Suppression expiries:     $SUPPRESSION_COUNT"
echo "Lockfile freshness:       $LOCKFILE_COUNT"
INCOMPLETE_LOOKUP_COUNT="$(sort -u "$INCOMPLETE_REASONS_FILE" 2>/dev/null | grep -c . || true)"
echo "Incomplete lookups:       ${INCOMPLETE_LOOKUP_COUNT:-0}"

SCAN_COMPLETE=true
if ! dependency_scan_is_complete \
  "$INCOMPLETE_REASONS_FILE" \
  "$ADDON_SKIP_REASON" \
  "$EKS_K8S_SKIP_REASON" \
  "$AURORA_SKIP_REASON" \
  "$VALKEY_SKIP_REASON" \
  "$REGION_COORDS_SKIP_REASON" \
  "$EMR_SKIP_REASON" \
  "$BEDROCK_MODEL_SKIP_REASON" \
  "$ACCELERATOR_SKIP_REASON" \
  "$AUTOPILOT_SKIP_REASON" \
  "$CDK_ENUM_SKIP_REASON" \
  "$PYTHON_RELEASE_SKIP_REASON" \
  "$RUBY_RELEASE_SKIP_REASON" \
  "$UBUNTU_LTS_SKIP_REASON" \
  "$RUNNER_IMAGE_SKIP_REASON" \
  "$RUNAI_API_SKIP_REASON" \
  "$PCS_SLURM_SKIP_REASON" \
  "$PCS_ASSETS_SKIP_REASON" \
  "$HMA_SKIP_REASON"; then
  SCAN_COMPLETE=false
fi

# ----- Machine-readable findings -----
# One record per surface, in the order of the summary table below, with the
# columns named the way the Markdown tables label them. Rows are the same
# pipe-delimited results the tables render; the Python surface is already
# JSON and the accelerator surface carries its two Markdown reports.
PYTHON_FINDINGS="$(printf '%s' "${PYTHON_OUTDATED:-[]}" \
  | jq '[.[] | {name: .name, current: .version, latest: .latest_version}]')"
findings_surface_json "Python Packages" "routine" "$PYTHON_COUNT" "" "$PYTHON_FINDINGS"
findings_surface "npm Packages"             "routine" "$NPM_COUNT"            ""                           "graph|package|current|latest" "$NPM_RESULTS"
# The image rows add two fields to the original image|current|latest:
# latest_in_line ("" when the pin's own line has nothing newer) and
# spellings, the array of every spelling the tree uses for the image.
DOCKER_FINDINGS="$(findings_rows "image|current|latest|latest_in_line|spellings" "$DOCKER_RESULTS" \
  | jq -c 'map(.spellings = (if .spellings == "" then [.image] else (.spellings | split(", ")) end))')"
findings_surface_json "Docker Images" "routine" "$DOCKER_COUNT" "" "$DOCKER_FINDINGS"
findings_surface "Helm Charts"              "routine" "$HELM_COUNT"           ""                           "chart|name|current|latest" "$HELM_RESULTS"
findings_surface "EKS Add-ons"              "routine" "$ADDON_COUNT"          "$ADDON_SKIP_REASON"         "addon|current|latest" "$ADDON_RESULTS"
findings_surface "EKS Kubernetes Version"   "act soon" "$EKS_K8S_COUNT"       "$EKS_K8S_SKIP_REASON"       "pin|current|latest|standard_support_ends" "$EKS_K8S_RESULTS"
findings_surface "Aurora PostgreSQL Engine" "routine" "$AURORA_COUNT"         "$AURORA_SKIP_REASON"        "engine|current|latest" "$AURORA_RESULTS"
findings_surface "ElastiCache Valkey Engine" "routine" "$VALKEY_COUNT"        "$VALKEY_SKIP_REASON"        "engine|current|latest" "$VALKEY_RESULTS"
findings_surface "Dashboard Region Coordinates" "routine" "$REGION_COORDS_COUNT" "$REGION_COORDS_SKIP_REASON" "region|where|finding|action" "$REGION_COORDS_RESULTS"
findings_surface "EMR Serverless"           "routine" "$EMR_COUNT"            "$EMR_SKIP_REASON"           "release|current|latest" "$EMR_RESULTS"
findings_surface "Bedrock Default Model"    "routine" "$BEDROCK_MODEL_COUNT"  "$BEDROCK_MODEL_SKIP_REASON" "key|current|latest" "$BEDROCK_MODEL_RESULTS"
findings_surface "PCS Slurm Versions"       "act soon" "$PCS_SLURM_COUNT"     "$PCS_SLURM_SKIP_REASON"     "pin|current|upstream|action" "$PCS_SLURM_RESULTS"
findings_surface "PCS Lifecycle Scripts and AMIs" "routine" "$PCS_ASSETS_COUNT" "$PCS_ASSETS_SKIP_REASON"  "pin|current|latest" "$PCS_ASSETS_RESULTS"
findings_surface "HyperPod Health Monitoring Agent" "routine" "$HMA_COUNT"      "$HMA_SKIP_REASON"           "pin|current|upstream|action" "$HMA_RESULTS"
ACCELERATOR_EXTRA="$(jq -n --rawfile offline "$ACCELERATOR_OFFLINE_REPORT" --rawfile online "$ACCELERATOR_ONLINE_REPORT" \
  '{offline_report_markdown: $offline, online_report_markdown: $online}')"
findings_surface_json "Accelerator Catalog and NodePools" "act soon" "$ACCELERATOR_COUNT" "$ACCELERATOR_SUMMARY_SKIP_REASON" "[]" "$ACCELERATOR_EXTRA"
findings_surface "Dockerfile.dev Pins"      "routine" "$DOCKERFILE_COUNT"     ""                           "pin|current|latest|latest_in_line" "$DOCKERFILE_RESULTS"
findings_surface "GCO Autopilot Pins"       "act soon" "$AUTOPILOT_COUNT"     "$AUTOPILOT_SKIP_REASON"     "surface|current|latest|url" "$AUTOPILOT_RESULTS"
findings_surface "Pre-commit Hooks"         "routine" "$PRECOMMIT_COUNT"      ""                           "repo|current|latest" "$PRECOMMIT_RESULTS"
findings_surface "CDK Enum Constants"       "routine" "$CDK_ENUM_COUNT"       "$CDK_ENUM_SKIP_REASON"      "constant|enum_class|current|latest" "$CDK_ENUM_RESULTS"
findings_surface "Python Release"           "informational" "$PYTHON_RELEASE_COUNT" "$PYTHON_RELEASE_SKIP_REASON" "surface|current|latest" "$PYTHON_RELEASE_RESULTS"
findings_surface "Ruby Release"             "informational" "$RUBY_RELEASE_COUNT" "$RUBY_RELEASE_SKIP_REASON" "surface|current|latest" "$RUBY_RELEASE_RESULTS"
findings_surface "Ubuntu LTS Base"          "informational" "$UBUNTU_LTS_COUNT"   "$UBUNTU_LTS_SKIP_REASON"   "surface|current|latest" "$UBUNTU_LTS_RESULTS"
findings_surface "Runner Images"            "act soon" "$RUNNER_IMAGE_COUNT"  "$RUNNER_IMAGE_SKIP_REASON"  "label|current|latest" "$RUNNER_IMAGE_RESULTS"
findings_surface "NVIDIA Run:ai API"        "act soon" "$RUNAI_API_COUNT"     "$RUNAI_API_SKIP_REASON"     "version|route|finding|action" "$RUNAI_API_RESULTS"
findings_surface "CI Tooling"               "act soon" "$CI_TOOLING_COUNT"    ""                           "tool|current|latest|url" "$CI_TOOLING_RESULTS"
findings_surface "Version Consistency"      "routine" "$CONSISTENCY_COUNT"    ""                           "what|pinned_values" "$CONSISTENCY_RESULTS"
findings_surface "Base-image Security Epochs" "act soon" "$EPOCH_COUNT"       ""                           "dockerfile|arg|epoch|age_days" "$EPOCH_RESULTS"
findings_surface "Suppression Expiries"     "act soon" "$SUPPRESSION_COUNT"   ""                           "file|id|expires|days_left" "$SUPPRESSION_RESULTS"
findings_surface "Lockfile Freshness"       "routine" "$LOCKFILE_COUNT"       ""                           "dependency|expected|locked" "$LOCKFILE_RESULTS"

if [ "$PYTHON_COUNT" -eq 0 ] && [ "$NPM_COUNT" -eq 0 ] && [ "$DOCKER_COUNT" -eq 0 ] \
   && [ "$HELM_COUNT" -eq 0 ] && [ "$ADDON_COUNT" -eq 0 ] \
   && [ "$EKS_K8S_COUNT" -eq 0 ] \
   && [ "$AURORA_COUNT" -eq 0 ] && [ "$VALKEY_COUNT" -eq 0 ] \
   && [ "$REGION_COORDS_COUNT" -eq 0 ] \
   && [ "$EMR_COUNT" -eq 0 ] \
   && [ "$DOCKERFILE_COUNT" -eq 0 ] \
   && [ "$AUTOPILOT_COUNT" -eq 0 ] \
   && [ "$PRECOMMIT_COUNT" -eq 0 ] \
   && [ "$CDK_ENUM_COUNT" -eq 0 ] \
   && [ "$PYTHON_RELEASE_COUNT" -eq 0 ] \
   && [ "$RUBY_RELEASE_COUNT" -eq 0 ] \
   && [ "$UBUNTU_LTS_COUNT" -eq 0 ] \
   && [ "$RUNNER_IMAGE_COUNT" -eq 0 ] \
   && [ "$RUNAI_API_COUNT" -eq 0 ] \
   && [ "$BEDROCK_MODEL_COUNT" -eq 0 ] \
   && [ "$PCS_SLURM_COUNT" -eq 0 ] \
   && [ "$PCS_ASSETS_COUNT" -eq 0 ] \
   && [ "$HMA_COUNT" -eq 0 ] \
   && [ "$ACCELERATOR_COUNT" -eq 0 ] \
   && [ "$CI_TOOLING_COUNT" -eq 0 ] \
   && [ "$CONSISTENCY_COUNT" -eq 0 ] \
   && [ "$EPOCH_COUNT" -eq 0 ] \
   && [ "$SUPPRESSION_COUNT" -eq 0 ] \
   && [ "$LOCKFILE_COUNT" -eq 0 ]; then
  echo ""
  SKIP_NOTES=""
  if [ -n "$ADDON_SKIP_REASON" ]; then
    SKIP_NOTES="EKS add-ons skipped: $ADDON_SKIP_REASON"
  fi
  if [ -n "$EKS_K8S_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}EKS Kubernetes skipped: $EKS_K8S_SKIP_REASON"
  fi
  if [ -n "$AURORA_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}Aurora engine skipped: $AURORA_SKIP_REASON"
  fi
  if [ -n "$VALKEY_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}Valkey engine skipped: $VALKEY_SKIP_REASON"
  fi
  if [ -n "$REGION_COORDS_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}Dashboard Region coordinates skipped: $REGION_COORDS_SKIP_REASON"
  fi
  if [ -n "$EMR_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}EMR Serverless skipped: $EMR_SKIP_REASON"
  fi
  if [ -n "$BEDROCK_MODEL_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}Bedrock model skipped: $BEDROCK_MODEL_SKIP_REASON"
  fi
  if [ -n "$PCS_SLURM_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}PCS Slurm versions skipped: $PCS_SLURM_SKIP_REASON"
  fi
  if [ -n "$PCS_ASSETS_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}PCS scripts and AMIs skipped: $PCS_ASSETS_SKIP_REASON"
  fi
  if [ -n "$HMA_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}HyperPod health agent skipped: $HMA_SKIP_REASON"
  fi
  if [ -n "$ACCELERATOR_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}Online accelerator catalog skipped: $ACCELERATOR_SKIP_REASON"
  fi
  if [ -n "$AUTOPILOT_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}GCO autopilot pins skipped: $AUTOPILOT_SKIP_REASON"
  fi
  if [ -n "$CDK_ENUM_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}CDK enums skipped: $CDK_ENUM_SKIP_REASON"
  fi
  if [ -n "$PYTHON_RELEASE_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}Python release skipped: $PYTHON_RELEASE_SKIP_REASON"
  fi
  if [ -n "$RUBY_RELEASE_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}Ruby release skipped: $RUBY_RELEASE_SKIP_REASON"
  fi
  if [ -n "$UBUNTU_LTS_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}Ubuntu LTS base skipped: $UBUNTU_LTS_SKIP_REASON"
  fi
  if [ -n "$RUNNER_IMAGE_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}Runner images skipped: $RUNNER_IMAGE_SKIP_REASON"
  fi
  if [ -n "$RUNAI_API_SKIP_REASON" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}Run:ai API contract skipped: $RUNAI_API_SKIP_REASON"
  fi
  if [ -s "$INCOMPLETE_REASONS_FILE" ]; then
    [ -n "$SKIP_NOTES" ] && SKIP_NOTES="$SKIP_NOTES; "
    SKIP_NOTES="${SKIP_NOTES}Incomplete checks: $(join_scan_incomplete_reasons)"
  fi
  if [ "$SCAN_COMPLETE" != true ]; then
    STATUS_MESSAGE="No drift was found in completed checks, but the scan is incomplete."
  else
    STATUS_MESSAGE="All dependencies are up to date."
  fi
  echo "$STATUS_MESSAGE"
  write_findings_document "$FINDINGS_FILE" "$SCAN_COMPLETE" false "$INCOMPLETE_REASONS_FILE"
  rm -f "$FINDINGS_SURFACES"
  rm -f "$NPM_RESULTS" "$DOCKER_RESULTS" "$HELM_RESULTS" "$ADDON_RESULTS" "$EKS_K8S_RESULTS" "$AURORA_RESULTS" "$VALKEY_RESULTS" "$REGION_COORDS_RESULTS" "$EMR_RESULTS" "$DOCKERFILE_RESULTS" "$AUTOPILOT_RESULTS" "$PRECOMMIT_RESULTS" "$CDK_ENUM_RESULTS" "$PYTHON_RELEASE_RESULTS" "$RUBY_RELEASE_RESULTS" "$UBUNTU_LTS_RESULTS" "$RUNNER_IMAGE_RESULTS" "$RUNNER_IMAGE_NOTES" "$RUNAI_API_RESULTS" "$BEDROCK_MODEL_RESULTS" "$PCS_SLURM_RESULTS" "$PCS_ASSETS_RESULTS" "$CI_TOOLING_RESULTS" "$CONSISTENCY_RESULTS" "$EPOCH_RESULTS" "$SUPPRESSION_RESULTS" "$LOCKFILE_RESULTS" "$HMA_RESULTS" "$ACCELERATOR_OFFLINE_REPORT" "$ACCELERATOR_ONLINE_REPORT" "$ACCELERATOR_ONLINE_SUMMARY" "$ACCELERATOR_OFFLINE_ERROR" "$ACCELERATOR_ONLINE_ERROR" "$INCOMPLETE_REASONS_FILE"
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    {
      echo "# Dependency Update Report"
      echo ""
      echo "$STATUS_MESSAGE"
      if [ -n "$SKIP_NOTES" ]; then
        echo ""
        echo "_Incomplete or skipped checks: ${SKIP_NOTES}_"
      fi
    } >> "$GITHUB_STEP_SUMMARY"
  fi
  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    {
      echo "has_drift=false"
      echo "scan_complete=$SCAN_COMPLETE"
      echo "findings_path=$FINDINGS_FILE"
    } >> "$GITHUB_OUTPUT"
  fi
  echo "Wrote findings to $FINDINGS_FILE"
  exit 0
fi

# summary_row <title> <count> <skip_reason> <urgency>
# Emits one row of the top-of-report TL;DR table. Surfaces with drift link to
# their detailed section; skipped surfaces are marked and get no urgency.
summary_row() {
  local title="$1" count="$2" skip="$3" urgency="$4"
  local anchor label
  anchor="$(md_anchor "$title")"
  if [ -n "$skip" ]; then
    label="skipped"
    urgency="—"
  elif [ "$count" -gt 0 ]; then
    label="${count} update(s)"
    title="[${title}](#${anchor})"
  elif [ "$SCAN_COMPLETE" != true ]; then
    label="no drift found (incomplete scan)"
    urgency="—"
  else
    label="up to date"
    urgency="—"
  fi
  echo "| ${title} | ${label} | ${urgency} |"
}

write_findings_document "$FINDINGS_FILE" "$SCAN_COMPLETE" true "$INCOMPLETE_REASONS_FILE"
rm -f "$FINDINGS_SURFACES"

{
  echo "# Dependency Update Report"
  echo ""
  echo "_Generated $(date -u '+%Y-%m-%d %H:%M UTC') by the \`deps-scan\` workflow._"
  echo ""
  echo "> [!TIP]"
  echo "> Reproduce this update list programmatically, on demand: run"
  echo "> \`gco deps scan\` from a checkout (add \`--nodepools-only\` for just the"
  echo "> accelerator-catalog / NodePool freshness check, \`-o json\` for a"
  echo "> machine-readable envelope), or call the \`deps_scan\` MCP tool from an"
  echo "> agent session. Surfaces needing AWS credentials or missing host tools"
  echo "> are skipped and flagged as incomplete, exactly as in this workflow."
  echo ""
  if [ "$SCAN_COMPLETE" != true ]; then
    echo "> [!WARNING]"
    echo "> **Incomplete scan.** Zero-count surfaces are provisional, not confirmed current."
    if [ -s "$INCOMPLETE_REASONS_FILE" ]; then
      echo "> Recorded failures: $(join_scan_incomplete_reasons)"
    else
      echo "> One or more credential-dependent or optional checks were skipped; see the workflow log."
    fi
    echo ""
  fi

  # ----- TL;DR summary -----
  echo "## Summary"
  echo ""
  echo "| Surface | Status | Urgency |"
  echo "|---------|--------|---------|"
  summary_row "Python Packages"          "$PYTHON_COUNT"         ""                          "routine"
  summary_row "npm Packages"             "$NPM_COUNT"            ""                          "routine"
  summary_row "Docker Images"            "$DOCKER_COUNT"         ""                          "routine"
  summary_row "Helm Charts"              "$HELM_COUNT"           ""                          "routine"
  summary_row "EKS Add-ons"              "$ADDON_COUNT"          "$ADDON_SKIP_REASON"        "routine"
  summary_row "EKS Kubernetes Version"   "$EKS_K8S_COUNT"        "$EKS_K8S_SKIP_REASON"      "act soon"
  summary_row "Aurora PostgreSQL Engine" "$AURORA_COUNT"         "$AURORA_SKIP_REASON"       "routine"
  summary_row "ElastiCache Valkey Engine" "$VALKEY_COUNT"        "$VALKEY_SKIP_REASON"       "routine"
  summary_row "Dashboard Region Coordinates" "$REGION_COORDS_COUNT" "$REGION_COORDS_SKIP_REASON" "routine"
  summary_row "EMR Serverless"           "$EMR_COUNT"            "$EMR_SKIP_REASON"          "routine"
  summary_row "Bedrock Default Model"    "$BEDROCK_MODEL_COUNT"  "$BEDROCK_MODEL_SKIP_REASON" "routine"
  summary_row "PCS Slurm Versions"       "$PCS_SLURM_COUNT"      "$PCS_SLURM_SKIP_REASON"    "act soon"
  summary_row "PCS Lifecycle Scripts and AMIs" "$PCS_ASSETS_COUNT" "$PCS_ASSETS_SKIP_REASON" "routine"
  summary_row "HyperPod Health Monitoring Agent" "$HMA_COUNT"    "$HMA_SKIP_REASON"          "routine"
  summary_row "Accelerator Catalog and NodePools" "$ACCELERATOR_COUNT" "$ACCELERATOR_SUMMARY_SKIP_REASON" "act soon"
  summary_row "Dockerfile.dev Pins"      "$DOCKERFILE_COUNT"     ""                          "routine"
  summary_row "GCO Autopilot Pins"       "$AUTOPILOT_COUNT"      "$AUTOPILOT_SKIP_REASON"    "act soon"
  summary_row "Pre-commit Hooks"         "$PRECOMMIT_COUNT"      ""                          "routine"
  summary_row "CDK Enum Constants"       "$CDK_ENUM_COUNT"       "$CDK_ENUM_SKIP_REASON"     "routine"
  summary_row "Python Release"           "$PYTHON_RELEASE_COUNT" "$PYTHON_RELEASE_SKIP_REASON" "informational"
  summary_row "Ruby Release"             "$RUBY_RELEASE_COUNT"   "$RUBY_RELEASE_SKIP_REASON" "informational"
  summary_row "Ubuntu LTS Base"          "$UBUNTU_LTS_COUNT"     "$UBUNTU_LTS_SKIP_REASON"   "informational"
  summary_row "Runner Images"            "$RUNNER_IMAGE_COUNT"   "$RUNNER_IMAGE_SKIP_REASON" "act soon"
  summary_row "NVIDIA Run:ai API"        "$RUNAI_API_COUNT"      "$RUNAI_API_SKIP_REASON"    "act soon"
  summary_row "CI Tooling"               "$CI_TOOLING_COUNT"     ""                          "act soon"
  summary_row "Version Consistency"      "$CONSISTENCY_COUNT"    ""                          "routine"
  summary_row "Base-image Security Epochs" "$EPOCH_COUNT"        ""                          "act soon"
  summary_row "Suppression Expiries"     "$SUPPRESSION_COUNT"    ""                          "act soon"
  summary_row "Lockfile Freshness"       "$LOCKFILE_COUNT"       ""                          "routine"
  echo ""
  echo "_Urgency is a hint: **act soon** = security or a support/cost deadline;"
  echo "**routine** = bump at leisure; **informational** = no action yet. Only"
  echo "surfaces with drift have a detailed section below._"
  echo ""

  if [ "$PYTHON_COUNT" -gt 0 ]; then
    echo "## Python Packages"
    echo ""
    echo "Direct dependencies pinned in \`pyproject.toml\` (transitive-only drift"
    echo "is excluded — those versions are controlled by upstream pins and bumping"
    echo "them ourselves either no-ops or breaks the resolver)."
    echo ""
    echo "| Package | Current | Latest | Ref |"
    echo "|---------|---------|--------|-----|"
    echo "$PYTHON_OUTDATED" | jq -r '.[] | "| \(.name) | \(.version) | \(.latest_version) | [PyPI](https://pypi.org/project/\(.name)/) |"'
    echo ""
  fi

  if [ "$NPM_COUNT" -gt 0 ]; then
    echo "## npm Packages"
    echo ""
    echo "Exact direct pins in every repository-owned \`package.json\` (the root"
    echo "tooling graph and \`lambda/inference-streaming-proxy\`), compared against"
    echo "each package's \`latest\` dist-tag. Transitives are excluded — those are"
    echo "controlled by the lockfiles. Bump the pin, then regenerate the graph's"
    echo "\`package-lock.json\` with the pinned npm."
    echo ""
    npm_disp="$(mktemp)"
    while IFS='|' read -r graph pkg cur lat; do
      echo "\`${graph}\`|${pkg}|${cur}|${lat}|[npm](https://www.npmjs.com/package/${pkg})"
    done < "$NPM_RESULTS" > "$npm_disp"
    emit_md_table "Graph|Package|Current|Latest|Ref" "$npm_disp"
    rm -f "$npm_disp"
    echo ""
  fi

  if [ "$DOCKER_COUNT" -gt 0 ]; then
    echo "## Docker Images"
    echo ""
    echo "One row per image, naming every spelling the repository uses for it (a"
    echo "Docker Official Image and its Amazon ECR Public \`docker/library\` mirror"
    echo "are one image): move every copy together. **Latest** is the newest tag in"
    echo "the pin's variant family; **Newest in its line** is the newest tag in the"
    echo "pin's own major.minor line and variant, the patch to take while the line"
    echo "itself is held (— when the line has nothing newer than the pin)."
    echo ""
    docker_disp="$(mktemp)"
    while IFS='|' read -r image cur lat line_tag spellings; do
      echo "${spellings:-$image}|${cur}|${lat}|${line_tag:-—}"
    done < "$DOCKER_RESULTS" > "$docker_disp"
    emit_md_table "Image|Current|Latest|Newest in its line" "$docker_disp"
    rm -f "$docker_disp"
    echo ""
  fi

  if [ "$HELM_COUNT" -gt 0 ]; then
    echo "## Helm Charts"
    echo ""
    helm_disp="$(mktemp)"
    while IFS='|' read -r cname chart cur lat; do
      echo "${cname}|${chart}|${cur}|${lat}|[ArtifactHub](https://artifacthub.io/packages/search?ts_query_web=${chart})"
    done < "$HELM_RESULTS" > "$helm_disp"
    emit_md_table "Chart|Name|Current|Latest|Ref" "$helm_disp"
    rm -f "$helm_disp"
    echo ""
  fi

  if [ "$ADDON_COUNT" -gt 0 ]; then
    echo "## EKS Add-ons"
    echo ""
    emit_md_table "Add-on|Current|Latest" "$ADDON_RESULTS"
    echo ""
  fi

  if [ "$EKS_K8S_COUNT" -gt 0 ]; then
    echo "## EKS Kubernetes Version"
    echo ""
    echo "A \`kubernetes_version\` row means the minor pinned in \`cdk.json\` is behind"
    echo "the latest release still in EKS **standard support**; upgrade before"
    echo "standard support ends to avoid the extended-support pricing uplift."
    echo "A \`kube-proxy@<minor>\` row is an entry of \`EKS_ADDON_KUBE_PROXY_BY_MINOR\`"
    echo "(\`gco/stacks/constants.py\`, the SageMaker HyperPod mixed-compute add-ons)"
    echo "whose build is stale for its minor, whose minor left standard support"
    echo "(retire it), or that is missing for the newest minor HyperPod supports"
    echo "(add it). A \`vpc-cni@<minor>\` or \`coredns@<minor>\` row is a single pin"
    echo "(\`EKS_ADDON_VPC_CNI\`, \`EKS_ADDON_COREDNS\`) that EKS does not publish for"
    echo "the minor a Region with HyperPod on runs; pick a build both minors"
    echo "publish. See \`docs/MAINTENANCE.md\`."
    echo ""
    eks_disp="$(mktemp)"
    while IFS='|' read -r pin cur lat eos; do
      echo "\`${pin}\`|${cur}|${lat}|${eos}"
    done < "$EKS_K8S_RESULTS" > "$eks_disp"
    emit_md_table "Pin|Current|Latest (standard support)|Std support ends" "$eks_disp"
    rm -f "$eks_disp"
    echo ""
  fi

  if [ "$AURORA_COUNT" -gt 0 ]; then
    echo "## Aurora PostgreSQL Engine"
    echo ""
    emit_md_table "Engine|Current|Latest" "$AURORA_RESULTS"
    echo ""
  fi

  if [ "$VALKEY_COUNT" -gt 0 ]; then
    echo "## ElastiCache Valkey Engine"
    echo ""
    echo "ElastiCache offers a newer Valkey major than \`VALKEY_MAJOR_ENGINE_VERSION\`"
    echo "(\`gco/stacks/constants.py\`), the major the optional serverless cache runs."
    echo "Raising the pin upgrades each deployed cache in place, and a cache cannot go"
    echo "back to an older major, so check the new major's behavior changes first and"
    echo "describe them in \`docs/UPGRADING.md\`."
    echo ""
    emit_md_table "Engine|Current|Latest" "$VALKEY_RESULTS"
    echo ""
  fi
  if [ "$REGION_COORDS_COUNT" -gt 0 ]; then
    echo "## Dashboard Region Coordinates"
    echo ""
    echo "The dashboard's Fleet map places each Region from the hand-written"
    echo "\`REGION_COORDINATES\` table in \`cli/dashboard/regions.py\`, and the public"
    echo "Region list (\`/aws/service/global-infrastructure/regions\`) disagrees with it."
    echo "A public Region without an entry is listed everywhere else in the dashboard"
    echo "but left off the map: add its metro area's (latitude, longitude), using the"
    echo "long name and ISO geolocation below to place it. An entry the public list"
    echo "lacks is a typo or a Region that is gone."
    echo ""
    emit_md_table "Region|Where|Finding|Action" "$REGION_COORDS_RESULTS"
    echo ""
  fi

  if [ "$EMR_COUNT" -gt 0 ]; then
    echo "## EMR Serverless"
    echo ""
    emit_md_table "Release|Current|Latest" "$EMR_RESULTS"
    echo ""
  fi

  if [ "$BEDROCK_MODEL_COUNT" -gt 0 ]; then
    echo "## Bedrock Default Model"
    echo ""
    echo "A Bedrock model default configured in \`cdk.json\` is behind a newer"
    echo "release in the same model family. For"
    echo "\`bedrock.mission_default_model_id\`, \`bedrock.codex_default_model_id\`"
    echo "and \`bedrock.opencode_default_model_id\`, update the value and"
    echo "re-capture the matching scaffold fixture"
    echo "(\`scripts/capture_scaffold_fixtures.py\`). For"
    echo "\`bedrock.capacity_advisor_default_model_id\` and"
    echo "\`bedrock.claude_code_default_model_id\`, updating the value is enough."
    echo "For the embedding keys — \`bedrock.embedding_model_id\` (Mission memory)"
    echo "and \`vector_store.embedding_model_id\` (workload RAG corpus) — stored"
    echo "vectors are only comparable to vectors from the same model: plan to"
    echo "re-embed (for the vector store, re-ingest the corpus) or segregate"
    echo "existing data before adopting the newer model."
    echo ""
    emit_md_table "Configuration key|Current|Latest" "$BEDROCK_MODEL_RESULTS"
    echo ""
  fi

  if [ "$PCS_SLURM_COUNT" -gt 0 ]; then
    echo "## PCS Slurm Versions"
    echo ""
    echo "The Slurm versions the managed AWS PCS backend lets a cluster be created"
    echo "with (\`PCS_SUPPORTED_SLURM_VERSIONS\` in \`gco/pcs_config.py\`) and the"
    echo "default for new clusters (\`PCS_DEFAULTS[\"managed\"][\"slurm_version\"]\`),"
    echo "against the supported versions and EOL dates in the"
    echo "[PCS User Guide](${PCS_SLURM_VERSIONS_URL}). After a version's EOL, PCS no"
    echo "longer creates clusters with it. Before adding a version, confirm a"
    echo "cluster on it serves the slurmrestd OpenAPI plugin version every GCO"
    echo "surface addresses (\`gco.slurm_config.SLURM_API_VERSION\`); a bump of the"
    echo "default is a deployed change, so re-run the live release validation"
    echo "(it deploys and proves the PCS backend)."
    echo ""
    emit_md_table "Pin|Current|Upstream|Action" "$PCS_SLURM_RESULTS"
    echo ""
  fi

  if [ "$PCS_ASSETS_COUNT" -gt 0 ]; then
    echo "## PCS Lifecycle Scripts and AMIs"
    echo ""
    echo "The AWS-maintained node lifecycle scripts the managed PCS node groups"
    echo "run, pinned to immutable versions in \`gco/stacks/pcs_cluster.py\` (AWS"
    echo "publishes new versions beside the old ones in the public"
    echo "\`aws-pcs-repo-<region>\` bucket and only moves the \`-v1-latest\`"
    echo "aliases), and the AMI families \`lambda/pcs-lookup/handler.py\` resolves"
    echo "node images from (the PCS-ready DLAMI base in the public SSM tree and"
    echo "the sample AMI's OS base). Bump the constant; a change to the scripts or"
    echo "the image family is a deployed change, so re-run the live release"
    echo "validation."
    echo ""
    emit_md_table "Pin|Current|Latest" "$PCS_ASSETS_RESULTS"
    echo ""
  fi

  if [ "$HMA_COUNT" -gt 0 ]; then
    echo "## HyperPod Health Monitoring Agent"
    echo ""
    echo "GCO installs the HyperPod health-monitoring agent from a copy of the"
    echo "HyperPod team's chart (\`aws/sagemaker-hyperpod-cli\`,"
    echo "\`helm_chart/HyperPodHelmChart/charts/health-monitoring-agent\`): the two"
    echo "DaemonSets' instance-type lists in"
    echo "\`lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml\`,"
    echo "and the agent image tag (\`HEALTH_MONITORING_AGENT_TAG\`) and per-Region ECR"
    echo "accounts (\`HEALTH_MONITORING_AGENT_ACCOUNTS\`) in \`gco/hyperpod_config.py\`."
    echo "A type missing from a list runs without the agent, so HyperPod never sees"
    echo "its faults; a new tag carries the team's detector fixes; a new Region is"
    echo "one more place HyperPod can be enabled. Apply the action, keeping the"
    echo "lists in the order upstream writes them, then re-run the live release"
    echo "validation (it deploys and proves the HyperPod backend)."
    echo ""
    emit_md_table "Pin|Current|Upstream|Action" "$HMA_RESULTS"
    echo ""
  fi

  if [ "$ACCELERATOR_COUNT" -gt 0 ]; then
    echo "## Accelerator Catalog and NodePools"
    echo ""
    echo "The offline check keeps reviewed lifecycle/generation policy, Karpenter"
    echo "NodePools, \`historical.watch_instance_types\`, and the Spot Placement"
    echo "Score instance pools synchronized. The online check compares the catalog"
    echo "with EC2 across enabled commercial Regions."
    echo "Follow each recommended change; review family metadata before refreshing"
    echo "the checked-in catalog."
    echo ""
    if [ -s "$ACCELERATOR_OFFLINE_REPORT" ]; then
      sed -E 's/^### /#### /; s/^## /### /' "$ACCELERATOR_OFFLINE_REPORT"
      echo ""
    fi
    if [ -s "$ACCELERATOR_ONLINE_REPORT" ]; then
      sed -E 's/^### /#### /; s/^## /### /' "$ACCELERATOR_ONLINE_REPORT"
      echo ""
    fi
  fi

  if [ "$DOCKERFILE_COUNT" -gt 0 ]; then
    echo "## Dockerfile.dev Pins"
    echo ""
    echo "Tooling versions pinned as build-time ARGs in \`Dockerfile.dev\`."
    dockerfile_disp="$(mktemp)"
    if cut -d'|' -f4 "$DOCKERFILE_RESULTS" | grep -q .; then
      # Only NODE_VERSION tracks a line: its newest LTS and its own major.
      echo "For \`NODE_VERSION\`, **Latest** is the newest release of the newest"
      echo "active LTS major and **Newest in its line** the newest release of the"
      echo "pinned major; the other pins compare against their single latest release."
      while IFS='|' read -r pin cur lat line_latest; do
        echo "\`${pin}\`|${cur}|${lat}|${line_latest:-—}"
      done < "$DOCKERFILE_RESULTS" > "$dockerfile_disp"
      dockerfile_header="Pin|Current|Latest|Newest in its line"
    else
      while IFS='|' read -r pin cur lat _; do
        echo "\`${pin}\`|${cur}|${lat}"
      done < "$DOCKERFILE_RESULTS" > "$dockerfile_disp"
      dockerfile_header="Pin|Current|Latest"
    fi
    echo ""
    emit_md_table "$dockerfile_header" "$dockerfile_disp"
    rm -f "$dockerfile_disp"
    echo ""
  fi

  if [ "$AUTOPILOT_COUNT" -gt 0 ]; then
    echo "## GCO Autopilot Pins"
    echo ""
    echo "\`gco autopilot\`'s dependency surfaces in \`cli/autopilot.py\`: the"
    echo "pinned \`CLAUDE_CODE_VERSION\`, \`CODEX_VERSION\` and \`OPENCODE_VERSION\`"
    echo "agent CLIs (each compared against its npm \`latest\` dist-tag) and the"
    echo "launch-time"
    echo "companion MCP servers"
    echo "(reported when a package is missing, deprecated, or yanked on its"
    echo "registry — an unhealthy companion breaks every new session, so treat"
    echo "it like the removals documented in \`gco_mcp/README.md\`). When"
    echo "changing the companion set, update \`cli/autopilot.py\` and the"
    echo "\`gco_mcp/README.md\` tables together; \`tests/test_cli_autopilot.py\`"
    echo "enforces the lockstep."
    echo ""
    autopilot_disp="$(mktemp)"
    while IFS='|' read -r surface cur stat url; do
      echo "${surface}|\`${cur}\`|${stat}|[registry](${url})"
    done < "$AUTOPILOT_RESULTS" > "$autopilot_disp"
    emit_md_table "Surface|Current|Latest / status|Ref" "$autopilot_disp"
    rm -f "$autopilot_disp"
    echo ""
  fi

  if [ "$PRECOMMIT_COUNT" -gt 0 ]; then
    echo "## Pre-commit Hooks"
    echo ""
    echo "Hook \`rev:\` pins in \`.pre-commit-config.yaml\` are behind the latest"
    echo "tag published by their upstream repos. Bump in \`.pre-commit-config.yaml\`,"
    echo "then run \`pre-commit autoupdate\` locally (or edit by hand) and verify"
    echo "the hooks still pass."
    echo ""
    precommit_disp="$(mktemp)"
    while IFS='|' read -r repo cur lat; do
      echo "${repo}|\`${cur}\`|\`${lat}\`|[releases](${repo}/releases)"
    done < "$PRECOMMIT_RESULTS" > "$precommit_disp"
    emit_md_table "Repo|Current|Latest|Ref" "$precommit_disp"
    rm -f "$precommit_disp"
    echo ""
  fi

  if [ "$CDK_ENUM_COUNT" -gt 0 ]; then
    echo "## CDK Enum Constants"
    echo ""
    echo "Enum-name constants in \`gco/stacks/constants.py\` are behind the highest"
    echo "enum member exposed by the installed \`aws-cdk-lib\`. Update the constant"
    echo "in \`constants.py\` so new stacks construct the latest CDK enum."
    # The two runtime constants are series pins with copies across the tree:
    # check_version_pins.py fails a pull request that moves one alone, and a
    # Lambda runtime change reaches running deployments.
    if grep -qE '^LAMBDA_(PYTHON|NODEJS)_RUNTIME\|' "$CDK_ENUM_RESULTS" 2>/dev/null; then
      echo "\`LAMBDA_PYTHON_RUNTIME\` and \`LAMBDA_NODEJS_RUNTIME\` are the Python series and"
      echo "Node.js major the whole tree runs: move each with every copy"
      echo "\`python3 .github/scripts/check_version_pins.py\` lists (\`.python-version\` and"
      echo "the workflows' \`python-version\`; \`.nvmrc\`, \`engines.node\` and \`Dockerfile.dev\`"
      echo "\`NODE_VERSION\`), since \`lint:pins:consistency\` fails a pull request that moves"
      echo "one alone, and add a \`docs/UPGRADING.md\` note for running deployments."
    fi
    echo ""
    emit_md_table "Constant|CDK enum class|Current|Latest" "$CDK_ENUM_RESULTS" code
    echo ""
  fi

  if [ "$PYTHON_RELEASE_COUNT" -gt 0 ]; then
    echo "## Python Release"
    echo ""
    echo "A newer stable Python release is available on python.org than the version"
    echo "encoded by \`LAMBDA_PYTHON_RUNTIME\`."
    # Once aws-cdk-lib exposes the new series' Runtime enum (the CDK Enum
    # Constants row), waiting for Lambda is no longer the advice: the
    # 2026-11-30 report still said to wait while that row offered PYTHON_3_15.
    python_release_latest="$(cut -d'|' -f3 "$PYTHON_RELEASE_RESULTS" | head -1)"
    cdk_python_enum="$(awk -F'|' '$1 == "LAMBDA_PYTHON_RUNTIME" { print $4; exit }' "$CDK_ENUM_RESULTS" 2>/dev/null)"
    cdk_python_series="${cdk_python_enum#PYTHON_}"
    cdk_python_series="${cdk_python_series//_/.}"
    if [ -n "$cdk_python_enum" ] && [ -n "$python_release_latest" ] \
       && [ "$(compare_semver "$python_release_latest" "$cdk_python_series")" != "older" ]; then
      echo "\`aws-cdk-lib\` already exposes \`Runtime.${cdk_python_enum}\` (the **CDK Enum"
      echo "Constants** section above), so Lambda is not what holds the series: before"
      echo "moving it, confirm every compiled package in \`requirements-lock.txt\` publishes"
      echo "wheels for the new series. See <https://www.python.org/downloads/>."
    else
      echo "AWS Lambda may lag the upstream release by a few months — wait for the"
      echo "matching \`Runtime.PYTHON_X_Y\` enum to appear in \`aws-cdk-lib\` (tracked by"
      echo "the **CDK Enum Constants** section above) before bumping."
      echo "See <https://www.python.org/downloads/>."
    fi
    echo ""
    emit_md_table "Surface|Current|Latest" "$PYTHON_RELEASE_RESULTS"
    echo ""
  fi

  if [ "$RUNNER_IMAGE_COUNT" -gt 0 ]; then
    echo "## Runner Images"
    echo ""
    echo "A \`runs-on:\` label below is behind a newer **generally-available** image,"
    echo "or names one upstream has deprecated (a deprecated image is a removal"
    echo "notice with a date attached). Images still in *preview* are deliberately"
    echo "not listed here — see the notes under the skipped/collapsed section for"
    echo "those, since moving to a preview trades a stable CI platform for an"
    echo "unannounced one. Update the \`runs-on:\` value in the named workflow job."
    echo "See <https://github.com/actions/runner-images#available-images>."
    echo ""
    emit_md_table "Label|Current image|Recommended" "$RUNNER_IMAGE_RESULTS"
    echo ""
  fi
  if [ "$RUNAI_API_COUNT" -gt 0 ]; then
    echo "## NVIDIA Run:ai API"
    echo ""
    echo "\`gco capacity runai\` reads the routes and fields declared in"
    echo "\`gco/config/runai_api_contract.json\`. A row below is a published API"
    echo "reference version that no longer serves one of them (the reader breaks on"
    echo "control planes at that version), or a new version that still satisfies the"
    echo "contract and only needs recording in \`reviewed_versions\`. See"
    echo "[docs/RUNAI.md](../blob/main/docs/RUNAI.md#keeping-it-working) and"
    echo "<https://run-ai-docs.nvidia.com/api>."
    echo ""
    emit_md_table "Version|Route|Finding|Action" "$RUNAI_API_RESULTS"
    echo ""
  fi

  if [ "$RUBY_RELEASE_COUNT" -gt 0 ]; then
    echo "## Ruby Release"
    echo ""
    echo "A newer stable Ruby series is supported upstream than the one pinned in"
    echo "\`.ruby-version\`. Ruby is CI-only — \`bundle exec bashcov\` measures shell"
    echo "coverage in the \`unit:bats:shell\` job — so bumping is low risk, but it is"
    echo "still a deliberate move: check that \`ruby/setup-ruby\` publishes a prebuilt"
    echo "binary for the new series and that \`bashcov\` supports it, then update"
    echo "\`.ruby-version\` and re-resolve \`Gemfile.lock\`."
    echo "See <https://endoflife.date/ruby>."
    echo ""
    emit_md_table "Surface|Current|Latest" "$RUBY_RELEASE_RESULTS"
    echo ""
  fi

  if [ "$UBUNTU_LTS_COUNT" -gt 0 ]; then
    echo "## Ubuntu LTS Base"
    echo ""
    echo "The Slinky Slurm images are pinned to an older Ubuntu LTS base than the"
    echo "newest one that has shipped its first point release, and the registry"
    echo "already publishes the pinned Slurm version on the newer base. The image"
    echo "sweep never suggests this move because it compares within a tag's variant"
    echo "family; changing base is a deliberate step: update \`SLURM_IMAGE_TAG\` in"
    echo "\`gco/slurm_config.py\` and every image tag in \`lambda/helm-installer/charts.yaml\`"
    echo "together (the unit suite holds them in lockstep), then re-run the live Slurm"
    echo "validation before shipping. See <https://endoflife.date/ubuntu> and"
    echo "<https://github.com/orgs/SlinkyProject/packages>."
    echo ""
    emit_md_table "Surface|Current|Latest" "$UBUNTU_LTS_RESULTS"
    echo ""
  fi

  # ----- New coverage surfaces -----

  if [ "$CI_TOOLING_COUNT" -gt 0 ]; then
    echo "## CI Tooling"
    echo ""
    echo "Tool versions the workflows install by hand — not \`uses:\` refs or"
    echo "Dockerfile \`FROM\` lines, so Dependabot doesn't watch them. A stale"
    echo "**Trivy** in particular means the CVE scan silently misses newer"
    echo "detections; bump the \`*_VERSION\` env / kind-action inputs in lockstep."
    echo ""
    ci_disp="$(mktemp)"
    while IFS='|' read -r name cur lat url; do
      echo "${name}|\`${cur}\`|\`${lat}\`|[releases](${url})"
    done < "$CI_TOOLING_RESULTS" > "$ci_disp"
    emit_md_table "Tool|Current|Latest|Ref" "$ci_disp"
    rm -f "$ci_disp"
    echo ""
  fi

  if [ "$CONSISTENCY_COUNT" -gt 0 ]; then
    echo "## Version Consistency"
    echo ""
    echo "These versions and dependency-management surfaces must move together."
    echo "The rows below identify missing coverage or disagreement across runtime,"
    echo "package, dev-container, pre-commit, and CI pins."
    echo "\`python3 .github/scripts/check_version_pins.py\` reproduces every row but"
    echo "the npm dependency-management and SageMaker HyperPod ones, and"
    echo "\`lint:pins:consistency\` runs it on every pull request."
    echo ""
    emit_md_table "What|Pinned values" "$CONSISTENCY_RESULTS"
    echo ""
  fi

  if [ "$EPOCH_COUNT" -gt 0 ]; then
    echo "## Base-image Security Epochs"
    echo ""
    echo "The build-time \`*_SECURITY_EPOCH\` ARGs bust the CI layer cache so a"
    echo "fresh OS-security-upgrade layer is built. An epoch older than"
    echo "${SECURITY_EPOCH_STALE_DAYS} days may be reusing a stale upgrade layer —"
    echo "bump the date to force a rebuild that pulls current patches."
    echo ""
    epoch_disp="$(mktemp)"
    while IFS='|' read -r df arg edate eage; do
      echo "\`${df}\`|\`${arg}\`|${edate}|${eage}"
    done < "$EPOCH_RESULTS" > "$epoch_disp"
    emit_md_table "Dockerfile|ARG|Epoch|Age (days)" "$epoch_disp"
    rm -f "$epoch_disp"
    echo ""
  fi

  if [ "$SUPPRESSION_COUNT" -gt 0 ]; then
    echo "## Suppression Expiries"
    echo ""
    echo "\`.trivyignore\` / \`.pip-audit-ignore\` / \`.npm-audit-ignore\` entries"
    echo "expiring within ${SUPPRESSION_EXPIRY_WARN_DAYS} days (the CI validator hard-fails a PR on"
    echo "the expiry date). Re-evaluate each: drop it if the CVE is fixed upstream,"
    echo "or extend with a fresh justification if not."
    echo ""
    sup_disp="$(mktemp)"
    while IFS='|' read -r sbase sid sdate sleft; do
      echo "\`${sbase}\`|\`${sid}\`|${sdate}|${sleft}"
    done < "$SUPPRESSION_RESULTS" > "$sup_disp"
    emit_md_table "File|ID|Expires|Days left" "$sup_disp"
    rm -f "$sup_disp"
    echo ""
  fi

  if [ "$LOCKFILE_COUNT" -gt 0 ]; then
    echo "## Lockfile Freshness"
    echo ""
    echo "Direct dependencies whose exact pyproject.toml pin is missing from or"
    echo "different in requirements-lock.txt. Regenerate the lock with"
    echo "pip-compile --all-extras --strip-extras -o requirements-lock.txt pyproject.toml."
    echo ""
    emit_md_table "Dependency|Expected|Locked" "$LOCKFILE_RESULTS" code
    echo ""
  fi

  # ----- Skipped checks (collapsed) -----
  if [ -n "${ADDON_SKIP_REASON}${EKS_K8S_SKIP_REASON}${AURORA_SKIP_REASON}${VALKEY_SKIP_REASON}${REGION_COORDS_SKIP_REASON}${EMR_SKIP_REASON}${BEDROCK_MODEL_SKIP_REASON}${PCS_SLURM_SKIP_REASON}${PCS_ASSETS_SKIP_REASON}${HMA_SKIP_REASON}${ACCELERATOR_SKIP_REASON}${AUTOPILOT_SKIP_REASON}${CDK_ENUM_SKIP_REASON}${PYTHON_RELEASE_SKIP_REASON}${RUBY_RELEASE_SKIP_REASON}${UBUNTU_LTS_SKIP_REASON}${RUNNER_IMAGE_SKIP_REASON}${RUNAI_API_SKIP_REASON}" ] \
     || [ -s "$INCOMPLETE_REASONS_FILE" ]; then
    echo "<details>"
    echo "<summary>Skipped checks</summary>"
    echo ""
    [ -n "$ADDON_SKIP_REASON" ]         && echo "- **EKS Add-ons:** $ADDON_SKIP_REASON"
    [ -n "$EKS_K8S_SKIP_REASON" ]       && echo "- **EKS Kubernetes Version:** $EKS_K8S_SKIP_REASON"
    [ -n "$AURORA_SKIP_REASON" ]        && echo "- **Aurora PostgreSQL Engine:** $AURORA_SKIP_REASON"
    [ -n "$VALKEY_SKIP_REASON" ]        && echo "- **ElastiCache Valkey Engine:** $VALKEY_SKIP_REASON"
    [ -n "$REGION_COORDS_SKIP_REASON" ] && echo "- **Dashboard Region Coordinates:** $REGION_COORDS_SKIP_REASON"
    [ -n "$EMR_SKIP_REASON" ]           && echo "- **EMR Serverless:** $EMR_SKIP_REASON"
    [ -n "$BEDROCK_MODEL_SKIP_REASON" ] && echo "- **Bedrock Default Model:** $BEDROCK_MODEL_SKIP_REASON"
    [ -n "$PCS_SLURM_SKIP_REASON" ]     && echo "- **PCS Slurm Versions:** $PCS_SLURM_SKIP_REASON"
    [ -n "$PCS_ASSETS_SKIP_REASON" ]    && echo "- **PCS Lifecycle Scripts and AMIs:** $PCS_ASSETS_SKIP_REASON"
    [ -n "$HMA_SKIP_REASON" ]           && echo "- **HyperPod Health Monitoring Agent:** $HMA_SKIP_REASON"
    [ -n "$ACCELERATOR_SKIP_REASON" ]   && echo "- **Online Accelerator Catalog:** $ACCELERATOR_SKIP_REASON"
    [ -n "$AUTOPILOT_SKIP_REASON" ]     && echo "- **GCO Autopilot Pins:** $AUTOPILOT_SKIP_REASON"
    [ -n "$CDK_ENUM_SKIP_REASON" ]      && echo "- **CDK Enum Constants:** $CDK_ENUM_SKIP_REASON"
    [ -n "$PYTHON_RELEASE_SKIP_REASON" ] && echo "- **Python Release:** $PYTHON_RELEASE_SKIP_REASON"
    [ -n "$RUBY_RELEASE_SKIP_REASON" ] && echo "- **Ruby Release:** $RUBY_RELEASE_SKIP_REASON"
    [ -n "$UBUNTU_LTS_SKIP_REASON" ] && echo "- **Ubuntu LTS Base:** $UBUNTU_LTS_SKIP_REASON"
    [ -n "$RUNNER_IMAGE_SKIP_REASON" ] && echo "- **Runner Images:** $RUNNER_IMAGE_SKIP_REASON"
    [ -n "$RUNAI_API_SKIP_REASON" ] && echo "- **NVIDIA Run:ai API:** $RUNAI_API_SKIP_REASON"
    if [ -s "$INCOMPLETE_REASONS_FILE" ]; then
      while IFS= read -r incomplete_reason; do
        echo "- **Incomplete lookup or parse:** ${incomplete_reason}"
      done < <(sort -u "$INCOMPLETE_REASONS_FILE")
    fi
    echo ""
    echo "</details>"
    echo ""
  fi

  echo "## Action Required"
  echo ""
  echo "1. Review changelogs for breaking changes (see the per-row **Ref** links)"
  echo "2. Follow accelerator findings exactly; review lifecycle/generation metadata"
  echo "   before running \`python scripts/accelerator_catalog.py refresh\`"
  echo "3. Update versions in \`pyproject.toml\`, manifests, \`charts.yaml\`, or the"
  echo "   pinned \`*_VERSION\` env / ARG values"
  echo "4. Regenerate \`requirements-lock.txt\` if Python deps changed"
  echo "5. Reconcile any **Version Consistency** rows so every copy of a pin agrees"
  echo "6. Run tests locally to verify compatibility, then open a PR"
  echo ""
  echo "The findings below are the same report as JSON, for a script or an agent"
  echo "session that acts on them: \`gco deps scan -o json\` returns the document"
  echo "under \`findings\`, and every run uploads it as the"
  echo "\`dependency-scan-findings\` artifact."
  echo ""
  emit_findings_embed "$FINDINGS_FILE"
  echo ""
  echo "---"
  echo "_Automatically created by the \`deps-scan\` workflow._"
} > "$REPORT_FILE"

rm -f "$NPM_RESULTS" "$DOCKER_RESULTS" "$HELM_RESULTS" "$ADDON_RESULTS" "$EKS_K8S_RESULTS" "$AURORA_RESULTS" "$VALKEY_RESULTS" "$REGION_COORDS_RESULTS" "$EMR_RESULTS" "$DOCKERFILE_RESULTS" "$AUTOPILOT_RESULTS" "$PRECOMMIT_RESULTS" "$CDK_ENUM_RESULTS" "$PYTHON_RELEASE_RESULTS" "$RUBY_RELEASE_RESULTS" "$UBUNTU_LTS_RESULTS" "$RUNNER_IMAGE_RESULTS" "$RUNNER_IMAGE_NOTES" "$RUNAI_API_RESULTS" "$BEDROCK_MODEL_RESULTS" "$PCS_SLURM_RESULTS" "$PCS_ASSETS_RESULTS" "$CI_TOOLING_RESULTS" "$CONSISTENCY_RESULTS" "$EPOCH_RESULTS" "$SUPPRESSION_RESULTS" "$LOCKFILE_RESULTS" "$HMA_RESULTS" "$ACCELERATOR_OFFLINE_REPORT" "$ACCELERATOR_ONLINE_REPORT" "$ACCELERATOR_ONLINE_SUMMARY" "$ACCELERATOR_OFFLINE_ERROR" "$ACCELERATOR_ONLINE_ERROR" "$INCOMPLETE_REASONS_FILE"

if [ -n "${GITHUB_OUTPUT:-}" ]; then
  {
    echo "has_drift=true"
    echo "scan_complete=$SCAN_COMPLETE"
    echo "report_path=$REPORT_FILE"
    echo "findings_path=$FINDINGS_FILE"
  } >> "$GITHUB_OUTPUT"
fi

# Mirror the report into the workflow run's job summary so results are visible
# on the Actions run page even for workflow_dispatch runs and regardless of
# whether an issue is opened.
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  cat "$REPORT_FILE" >> "$GITHUB_STEP_SUMMARY"
fi

echo ""
echo "Wrote report to $REPORT_FILE"
echo "Wrote findings to $FINDINGS_FILE"
