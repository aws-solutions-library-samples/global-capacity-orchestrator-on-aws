#!/usr/bin/env bash
# =============================================================================
# lib_dependency_scan.sh — sourceable functions for dependency-scan.sh
# =============================================================================
# Extracted from dependency-scan.sh so BATS tests can exercise the real logic
# without running the full scan (which needs pip, skopeo, helm, AWS creds).
#
# Usage:
#   source .github/scripts/lib_dependency_scan.sh
# =============================================================================

# extract_direct_python_deps [pyproject_path]
#
# Reads the ``project.dependencies`` list and every list under
# ``project.optional-dependencies`` from ``pyproject.toml`` and prints
# one normalized package name per line (lowercased, ``_`` → ``-`` per
# PEP 503). These are the packages we pin *directly* — everything else
# is a transitive dependency whose version is controlled by something
# we pin, and bumping it ourselves either does nothing (pip resolves
# back to the same version) or breaks the resolver.
#
# Used by the python-drift path in ``dependency-scan.sh`` to filter
# ``pip list --outdated`` down to names the operator can actually act
# on, so the monthly report doesn't flag (for example) ``cattrs`` as
# "outdated" when it's a jsii transitive we have no input on.
#
# Falls back silently to an empty list (prints nothing) if the file
# isn't present or can't be parsed — the caller treats an empty list
# as "no filter applied" rather than "no direct deps" so the scan
# never silently hides genuine drift if the TOML parse breaks.
#
# Requires Python 3.11+ for ``tomllib`` (stdlib). The deps-scan
# workflow already runs on 3.14.
extract_direct_python_deps() {
  local pyproject="${1:-pyproject.toml}"
  [ -f "$pyproject" ] || return 0
  python3 -c "
import re, sys, tomllib
try:
    with open(sys.argv[1], 'rb') as f:
        data = tomllib.load(f)
except Exception:
    sys.exit(0)

project = data.get('project', {}) or {}
deps = list(project.get('dependencies', []) or [])
for group in (project.get('optional-dependencies', {}) or {}).values():
    deps.extend(group or [])

# Drop the project self-reference (``gco-cli[dev]`` etc.) before
# normalising — pip doesn't report it in ``list --outdated`` anyway
# but we also don't want to match on it.
seen = set()
for spec in deps:
    if not isinstance(spec, str):
        continue
    name = re.split(r'[\\[=!<>;~ ]', spec, 1)[0].strip()
    if not name or name.lower() == 'gco-cli':
        continue
    # PEP 503 normalisation: lowercase, ``_`` + ``.`` → ``-``.
    name = re.sub(r'[-_.]+', '-', name).lower()
    if name not in seen:
        seen.add(name)
        print(name)
" "$pyproject" 2>/dev/null
}

# =============================================================================
# extract_python_extras [pyproject_path]
#
# Prints every ``[project.optional-dependencies]`` group name from
# ``pyproject.toml``, one per line, in declaration order. The python-drift
# path in ``dependency-scan.sh`` joins these into a single
# ``pip install -e ".[group1,group2,...]"`` so that packages pinned *only*
# inside an optional group (``aws-cdk-lib`` in ``cdk``, ``playwright`` in
# ``diagrams``, ``mypy`` in ``typecheck``, ...) are actually present in the
# scan venv. ``pip list --outdated`` can only report drift for installed
# packages, so the previous base-only install silently dropped every
# extras-only pin from the report even though
# ``extract_direct_python_deps`` already includes those names in the
# direct-pin filter.
#
# Falls back silently to an empty list (prints nothing) if the file is
# missing or unparsable — the caller then falls back to a plain ``-e .``
# install, which is exactly the old behaviour, rather than dropping the
# report section.
extract_python_extras() {
  local pyproject="${1:-pyproject.toml}"
  [ -f "$pyproject" ] || return 0
  python3 -c "
import sys, tomllib
try:
    with open(sys.argv[1], 'rb') as f:
        data = tomllib.load(f)
except Exception:
    sys.exit(0)
groups = (data.get('project', {}) or {}).get('optional-dependencies', {}) or {}
for group in groups:
    print(group)
" "$pyproject" 2>/dev/null
}

# extract_build_system_pins [pyproject_path]
#
# Reads ``[build-system].requires`` and emits one ``name|version|raw``
# line per entry. ``version`` is filled only when the entry is a single
# exact ``==X[.Y[.Z…]]`` pin with no extras, ranges, or markers;
# otherwise it is left empty so the consistency check can flag the
# entry while the PyPI drift check skips it.
#
# The build backend is a Python dependency too, but it is invisible to
# ``pip list --outdated``: pip resolves it inside build isolation, not
# in the scan venv (a Python 3.14 venv does not even ship setuptools).
# Before this extractor existed the backend floated on a ``>=`` range
# with nothing watching it — the exact failure mode the rest of this
# library exists to catch.
#
# Prints nothing for a missing or unparseable file; the consistency
# check treats that as a finding (fail-visible) rather than a pass.
extract_build_system_pins() {
  local pyproject="${1:-pyproject.toml}"
  [ -f "$pyproject" ] || return 0
  python3 -c "
import re, sys, tomllib
try:
    with open(sys.argv[1], 'rb') as f:
        data = tomllib.load(f)
except Exception:
    sys.exit(0)
requires = (data.get('build-system') or {}).get('requires') or []
for raw in requires:
    if not isinstance(raw, str) or not raw.strip():
        continue
    entry = raw.strip()
    exact = re.fullmatch(r'([A-Za-z0-9][A-Za-z0-9._-]*)==([0-9]+(?:\.[0-9]+)*)', entry)
    name_match = re.match(r'[A-Za-z0-9][A-Za-z0-9._-]*', entry)
    # PEP 503 normalisation: lowercase, ``_`` + ``.`` → ``-``.
    name = re.sub(r'[-_.]+', '-', name_match.group(0)).lower() if name_match else ''
    version = exact.group(2) if exact else ''
    print(f'{name}|{version}|{entry}')
" "$pyproject" 2>/dev/null
}

# parse_image_registry <image>
#
# Given a Docker image name (without tag), prints "registry|repo" where
# registry is the domain and repo is the path within that registry.
#
# Examples:
#   parse_image_registry "nvcr.io/nvidia/cuda"          → "nvcr.io|nvidia/cuda"
#   parse_image_registry "pytorch/pytorch"              → "docker.io|pytorch/pytorch"
#   parse_image_registry "python"                       → "docker.io|library/python"
#   parse_image_registry "public.ecr.aws/eks/coredns"   → "public.ecr.aws|eks/coredns"
#   parse_image_registry "docker.io/library/busybox"    → "docker.io|library/busybox"
#   parse_image_registry "docker.io/python"             → "docker.io|library/python"
#
# A first path component containing a dot, a port colon, or the literal
# ``localhost`` is treated as a registry domain — the same heuristic container
# runtimes apply — so a newly referenced registry needs no code change here.
# The previous enumerated-registry list silently misparsed fully-qualified
# Docker Hub references (``docker.io/library/busybox`` became repository
# ``docker.io/library/busybox`` under a second ``docker.io``), which made
# their tag lookups fail every month.
parse_image_registry() {
  local image="$1"
  local registry="" repo="" first=""
  case "$image" in
    */*)
      first="${image%%/*}"
      case "$first" in
        *.*|*:*|localhost)
          registry="$first"
          repo="${image#*/}"
          # Docker Hub keeps official images under the implicit library/
          # namespace; restore it for a fully-qualified single-segment repo.
          if [ "$registry" = "docker.io" ] && [ "${repo#*/}" = "$repo" ]; then
            repo="library/$repo"
          fi
          ;;
        *)
          registry="docker.io"
          repo="$image"
          ;;
      esac
      ;;
    *)
      registry="docker.io"
      repo="library/$image"
      ;;
  esac
  echo "${registry}|${repo}"
}

# dedupe_image_refs
#
# Read ``image:tag`` lines on stdin and print each distinct image once, keyed
# on the canonical ``registry/repo:tag`` from parse_image_registry, so every
# spelling of one Docker Hub image (``python:3.14.8-slim``,
# ``docker.io/library/python:3.14.8-slim``) is looked up and reported once.
# The shortest spelling is kept for display (ties broken by sort order), and
# the output is sorted. Blank lines are dropped; a line without a tag is kept
# as-is (check_image skips it as a non-semver tag).
dedupe_image_refs() {
  _image_ref_keys | sort -t "$(printf '\t')" -k1,1 -k2,2n -k3,3 | awk -F '\t' '$1 != previous { print $3; previous = $1 }' | sort
}

# _image_ref_keys — dedupe_image_refs' first stage: one
# ``<canonical ref>\t<length>\t<original ref>`` line per non-blank stdin line.
_image_ref_keys() {
  local ref image tag parsed
  while IFS= read -r ref; do
    [ -n "$ref" ] || continue
    image="${ref%%:*}"
    tag="${ref#*:}"
    [ "$tag" = "$ref" ] && tag=""
    parsed="$(parse_image_registry "$image")"
    printf '%s/%s:%s\t%d\t%s\n' "${parsed%%|*}" "${parsed#*|}" "$tag" "${#ref}" "$ref"
  done
}

# is_semver_tag <tag>
#
# Returns 0 (true) if the tag looks like a semver version (v1.2.3, 1.2, etc).
# Returns 1 (false) otherwise.
is_semver_tag() {
  echo "$1" | grep -qE "^v?[0-9]+\.[0-9]+(\.[0-9]+)?"
}

# is_project_image <image>
#
# Returns 0 (true) if the image is built by this project (gco/*).
is_project_image() {
  echo "$1" | grep -q "^gco/"
}

# compare_semver <current> <candidate>
#
# Prints "newer" if candidate is strictly newer than current (by sort -V),
# "same" if they're equal, "older" otherwise.
compare_semver() {
  local current="${1#v}"
  local candidate="${2#v}"
  if [ "$current" = "$candidate" ]; then
    echo "same"
    return
  fi
  local newest
  newest="$(printf '%s\n%s' "$current" "$candidate" | sort -V | tail -1)"
  if [ "$newest" = "$candidate" ]; then
    echo "newer"
  else
    echo "older"
  fi
}

# newer_same_variant_tag <current_tag>
#
# Reads a raw registry tag list on stdin (one tag per line) and prints the
# newest tag in the *same variant family* as <current_tag> that is strictly
# newer than it — or nothing when the pin is already the family's newest.
#
# A variant family shares the exact literal suffix after the leading numeric
# version: ``24.01-py3`` compares only against ``NN[.NN…]-py3`` tags,
# ``2.6.0-cuda12.6-cudnn9-runtime`` only against its identical variant
# suffix, ``3.14.6-slim`` only against ``-slim`` tags, and a bare ``1.38.0``
# only against bare ``X.Y[.Z]`` tags. This mirrors the same-family scoping
# the Bedrock model check uses: moving to a different variant (another CUDA
# line, another base distro, dropping ``-slim``) is a human decision, not
# drift, so it is never suggested. A leading ``v`` is accepted on either
# side and ignored for comparison.
#
# The strict ``^v?X.Y.Z$`` filter this replaces matched nothing for every
# suffix-tagged repository (NGC, GHCR Slurm, CUDA, PyTorch), which — under
# ``pipefail`` — surfaced as a permanent "tag lookup failed" every month.
#
# Numeric components of five or more digits are treated as build/date
# identifiers, not release numbers, and disqualify a candidate unless the
# current pin itself carries one (a CalVer pin keeps comparing against
# CalVer tags). Without this, ``alpine:3.21`` was "upgraded" to the
# ``20260805`` date tag, ``kuberay/operator:v1.6.2`` to a ``9831375``
# commit-numbered tag, and ``ray:2.56.1`` to the ``2.57.0.397131`` nightly.
newer_same_variant_tag() {
  python3 -c "
import re, sys

WIDE = 10000  # five digits: build number, date stamp, or commit counter

current = sys.argv[1]
match = re.match(r'^v?(\d+(?:\.\d+)*)(.*)\$', current)
if not match:
    raise SystemExit(0)
suffix = match.group(2)
current_key = [int(part) for part in match.group(1).split('.')]
current_is_calver = any(part >= WIDE for part in current_key)

pattern = re.compile(r'^v?(\d+(?:\.\d+)*)' + re.escape(suffix) + r'\$')
best_key = None
best_tag = None
for line in sys.stdin:
    tag = line.strip()
    if not tag:
        continue
    candidate = pattern.match(tag)
    if candidate is None:
        continue
    key = [int(part) for part in candidate.group(1).split('.')]
    if not current_is_calver and any(part >= WIDE for part in key):
        continue
    if key <= current_key:
        continue
    if best_key is None or key > best_key:
        best_key, best_tag = key, tag
if best_tag:
    print(best_tag)
" "$1" 2>/dev/null
}

# tag_listed <tag> <raw_tags>
#
# Whether <raw_tags> (a newline-separated registry tag list passed as one
# argument, not on stdin) lists <tag> exactly, accepting a leading ``v`` on
# either side. Exists because the obvious spelling —
# ``printf '%s\n' "$raw_tags" | grep -qxF …`` — is wrong under ``pipefail``
# for large repositories: ``grep -q`` exits at the first match and closes
# the pipe, ``printf`` takes SIGPIPE/EPIPE while still writing tag lists
# bigger than the pipe buffer (python has ~3900 tags, tritonserver ~2600),
# and the pipeline reports failure for a tag that is in fact listed. That
# inverted into false "pinned tag is no longer listed" INCOMPLETE findings
# in the 2026-09 scan. A herestring keeps grep's stdin writer-free, so
# early exit has nothing to signal.
tag_listed() {
  local tag="$1" raw_tags="$2"
  grep -qxF -e "$tag" -e "v${tag#v}" -e "${tag#v}" <<< "$raw_tags"
}

# split_pinned_image_ref <repo:tag@sha256:digest>
#
# Validate and decompose a digest-pinned image reference, printing
# ``repository|tag|digest`` on one line. Returns non-zero with no output for
# anything that is not exactly the ``repo:tag@sha256:<64 hex>`` shape —
# tag-only references, digest-only references, and malformed digests all
# fail, so callers can gate the digest-freshness check on the return code.
split_pinned_image_ref() {
  local ref="$1"
  if ! [[ "$ref" =~ ^([^@:]+(:[0-9]+)?(/[^@:]+)*):([^@]+)@(sha256:[0-9a-f]{64})$ ]]; then
    return 1
  fi
  printf '%s|%s|%s\n' "${BASH_REMATCH[1]}" "${BASH_REMATCH[4]}" "${BASH_REMATCH[5]}"
}

# Transient-failure retries for the scan's registry and HTTP lookups. A single
# dropped connection used to mark the whole monthly scan incomplete (and fail
# its job): 2026-10-25, one public.ecr.aws manifest read for a tag that
# resolved fine minutes later. Every lookup now retries before it counts as a
# failure; a lookup that still fails is reported incomplete exactly as before.
#
# SCAN_CURL_RETRY: curl's own retry on timeouts, refused connections, 408, 429
# and 5xx (never on a 404 or another definite answer), bounded in total time
# so a dead host still fails inside the job's budget.
SCAN_CURL_RETRY=(--retry 2 --retry-connrefused --retry-max-time 30)
# SCAN_SKOPEO_RETRY: skopeo's built-in retry for transient registry errors.
SCAN_SKOPEO_RETRY=(--retry-times 3)

# with_retries <attempts> <command...>
#
# Run <command> up to <attempts> times, stopping at the first success, with
# DEPS_SCAN_RETRY_DELAY_SECONDS (default 3) between attempts. For tools that
# have no retry option of their own (helm). The command's stdout passes
# through only from the attempt that succeeded; a failed attempt's partial
# output is discarded so a caller parsing it never sees a mix. Returns the
# last attempt's exit status.
with_retries() {
  local attempts="$1" attempt=1 status=0 output
  shift
  while :; do
    if output="$("$@")"; then
      [ -n "$output" ] && printf '%s\n' "$output"
      return 0
    else
      status=$?
    fi
    [ "$attempt" -ge "$attempts" ] && return "$status"
    attempt=$((attempt + 1))
    sleep "${DEPS_SCAN_RETRY_DELAY_SECONDS:-3}"
  done
}

# published_manifest_digest <repository:tag>
#
# Print the tag's current top-level manifest digest (``sha256:<64 hex>``) as
# published by the registry. Hashes the raw manifest bytes rather than
# selecting a platform child, because committed pins are multi-architecture
# manifest-list digests. Returns non-zero with no output on transport
# failure or an implausible hash, so callers distinguish "registry
# unreachable" from "digest moved".
published_manifest_digest() {
  local tagged_image="$1" manifest digest
  manifest="$(mktemp)"
  if ! skopeo inspect "${SCAN_SKOPEO_RETRY[@]}" --raw "docker://${tagged_image}" > "$manifest" 2>/dev/null; then
    rm -f "$manifest"
    return 1
  fi
  digest="sha256:$(sha256sum "$manifest" | awk '{print $1}')"
  rm -f "$manifest"
  if ! [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    return 1
  fi
  printf '%s\n' "$digest"
}

# parse_accelerator_drift_count <json-summary-file>
#
# Validates the machine-readable output from
# ``scripts/accelerator_catalog.py check-online --json-summary`` and prints
# its exact non-negative ``drift_count``. The status/count relationship is
# checked as well: ``current`` means zero and ``drift`` means one or more.
#
# Returns non-zero with no output for a missing file, malformed JSON, a
# missing/invalid count, or an inconsistent status. The dependency-scan
# driver turns any such parser failure into one operational finding so a
# broken online scan can never be reported as clean.
parse_accelerator_drift_count() {
  local summary_file="$1"
  [ -f "$summary_file" ] || return 1
  python3 -c "
import json, sys
try:
    with open(sys.argv[1]) as handle:
        summary = json.load(handle)
except (OSError, json.JSONDecodeError):
    raise SystemExit(1)
if not isinstance(summary, dict):
    raise SystemExit(1)
count = summary.get('drift_count')
status = summary.get('status')
if isinstance(count, bool) or not isinstance(count, int) or count < 0:
    raise SystemExit(1)
if status not in {'current', 'drift'}:
    raise SystemExit(1)
if (status == 'current') != (count == 0):
    raise SystemExit(1)
print(count)
" "$summary_file" 2>/dev/null
}

# extract_aurora_versions <file>
#
# Prints the pinned Aurora PostgreSQL engine version (``major.minor``) from
# the constants module, importing it when possible and falling back to a
# direct regex over ``constants.py``. The pin is a plain version string
# applied through ``rds.AuroraPostgresEngineVersion.of()`` — there is no CDK
# enum member to scan for. Output is validated to ``X.Y[.Z]`` shape so a
# refactor of the constant can never leak a non-version into the RDS query.
extract_aurora_versions() {
  local file="${1:-gco/stacks/regional_stack.py}"
  python3 -c "
import re, sys
value = None
try:
    from gco.stacks.constants import AURORA_POSTGRES_VERSION
    value = AURORA_POSTGRES_VERSION
except ImportError:
    import os
    constants_path = os.path.join(os.path.dirname(sys.argv[1]), 'constants.py')
    if os.path.exists(constants_path):
        with open(constants_path) as f:
            text = f.read()
        m = re.search(r'^AURORA_POSTGRES_VERSION\s*=\s*\"([^\"]+)\"', text, re.M)
        if m:
            value = m.group(1)
if value and re.fullmatch(r'\d+\.\d+(?:\.\d+)?', value):
    print(value)
" "$file" 2>/dev/null | sort -V
}

# extract_valkey_major_version [constants_path]
#
# Prints VALKEY_MAJOR_ENGINE_VERSION from the constants module: the Valkey
# major version the optional ElastiCache Serverless cache is pinned to
# (``9``). The value is read without importing the module, and printed only
# when it is a whole number, because a serverless cache takes a major version
# (``MajorEngineVersion``) and applies minor releases itself; a ``9.1`` or an
# enum-style name never reaches the ElastiCache query.
extract_valkey_major_version() {
  local file="${1:-gco/stacks/constants.py}" value
  value="$(extract_python_string_constant VALKEY_MAJOR_ENGINE_VERSION "$file")"
  if [[ "$value" =~ ^[0-9]+$ ]]; then
    echo "$value"
  fi
}

# newest_valkey_major
#
# Reads ElastiCache Valkey engine versions on stdin and prints the major
# version of the newest one (``7.2 8.1 9.0 9.1`` -> ``9``). The versions may
# be separated by tabs, spaces or newlines, since ``aws elasticache
# describe-cache-engine-versions --output text`` prints the list on one
# tab-separated line. Anything that is not an ``X.Y[.Z]`` version is ignored,
# so an empty or reshaped response prints nothing and reads as a failed
# lookup, never as drift. Ordering is by version: ``10.0`` outranks ``9.1``.
newest_valkey_major() {
  tr -s '[:space:]' '\n' \
    | grep -E '^[0-9]+\.[0-9]+(\.[0-9]+)?$' \
    | sort -V | tail -1 | cut -d. -f1
}

# extract_eks_addons <file> [k8s_version]
#
# Extracts EKS addon name|version pairs from the constants module.
# Falls back to reading constants.py directly if the module can't be imported.
# Prints one "addon_name|addon_version" per line.
#
# The five platform add-ons are unconditional. The three mixed-compute add-ons
# the regional stack creates with SageMaker HyperPod (vpc-cni, kube-proxy,
# coredns) are included too; kube-proxy is pinned per EKS minor
# (EKS_ADDON_KUBE_PROXY_BY_MINOR), so its line carries the build for
# ``k8s_version`` (default: cdk.json's kubernetes_version) and is omitted when
# that minor has no pin — tests/test_integration.py fails CI on that gap, and
# comparing another minor's build against the cluster minor's latest would
# only report noise.
extract_eks_addons() {
  local file="${1:-gco/stacks/regional_stack.py}"
  local k8s_version="${2:-}"
  python3 -c "
import json, os, re, sys

def cdk_k8s_version():
    try:
        with open('cdk.json') as f:
            return str(json.load(f)['context']['kubernetes_version'])
    except (OSError, ValueError, KeyError, TypeError):
        return ''

k8s = sys.argv[2] or cdk_k8s_version()
try:
    from gco.stacks.constants import (
        EKS_ADDON_POD_IDENTITY_AGENT,
        EKS_ADDON_METRICS_SERVER,
        EKS_ADDON_EFS_CSI_DRIVER,
        EKS_ADDON_CLOUDWATCH_OBSERVABILITY,
        EKS_ADDON_FSX_CSI_DRIVER,
        EKS_ADDON_VPC_CNI,
        EKS_ADDON_COREDNS,
        EKS_ADDON_KUBE_PROXY_BY_MINOR,
    )
    addons = [
        ('eks-pod-identity-agent', EKS_ADDON_POD_IDENTITY_AGENT),
        ('metrics-server', EKS_ADDON_METRICS_SERVER),
        ('aws-efs-csi-driver', EKS_ADDON_EFS_CSI_DRIVER),
        ('amazon-cloudwatch-observability', EKS_ADDON_CLOUDWATCH_OBSERVABILITY),
        ('aws-fsx-csi-driver', EKS_ADDON_FSX_CSI_DRIVER),
        ('vpc-cni', EKS_ADDON_VPC_CNI),
        ('coredns', EKS_ADDON_COREDNS),
    ]
    kube_proxy = dict(EKS_ADDON_KUBE_PROXY_BY_MINOR)
except ImportError:
    # Fallback: read constants.py directly
    addons = []
    kube_proxy = {}
    constants_path = os.path.join(os.path.dirname(sys.argv[1]), 'constants.py')
    if os.path.exists(constants_path):
        with open(constants_path) as f:
            text = f.read()
        # Map constant names to addon names
        mapping = {
            'EKS_ADDON_POD_IDENTITY_AGENT': 'eks-pod-identity-agent',
            'EKS_ADDON_METRICS_SERVER': 'metrics-server',
            'EKS_ADDON_EFS_CSI_DRIVER': 'aws-efs-csi-driver',
            'EKS_ADDON_CLOUDWATCH_OBSERVABILITY': 'amazon-cloudwatch-observability',
            'EKS_ADDON_FSX_CSI_DRIVER': 'aws-fsx-csi-driver',
            'EKS_ADDON_VPC_CNI': 'vpc-cni',
            'EKS_ADDON_COREDNS': 'coredns',
        }
        for const_name, addon_name in mapping.items():
            m = re.search(const_name + r'\s*=\s*\"([^\"]+)\"', text)
            if m:
                addons.append((addon_name, m.group(1)))
        block = re.search(r'EKS_ADDON_KUBE_PROXY_BY_MINOR[^{]*\{(.*?)\}', text, re.DOTALL)
        if block:
            kube_proxy = dict(re.findall(r'\"(\d+\.\d+)\":\s*\"([^\"]+)\"', block.group(1)))
    else:
        # Last resort: scan the file for inline addon_name/addon_version pairs
        with open(sys.argv[1]) as f:
            text = f.read()
        for m in re.finditer(r'addon_name=\"([^\"]+)\".*?addon_version=\"([^\"]+)\"', text, re.DOTALL):
            addons.append((m.group(1), m.group(2)))
if k8s in kube_proxy:
    addons.append(('kube-proxy', kube_proxy[k8s]))
for name, version in addons:
    print(f'{name}|{version}')
" "$file" "$k8s_version" 2>/dev/null
}

# extract_helm_charts [charts_yaml_path]
#
# Reads ``lambda/helm-installer/charts.yaml`` and prints one JSON object per
# chart entry: ``{name, repo_url, chart, version, use_oci}``. Extracted from
# dependency-scan.sh so BATS can exercise the real charts.yaml parse — the
# driver sources this helper and pipes its output into the version-drift loop
# (``helm search repo`` / ``helm show chart`` per entry). Because it iterates
# every entry, a newly-added chart (e.g. kube-prometheus-stack) is picked up
# automatically with no change here.
#
# Prints nothing (exit 0) when the file is missing or unparseable, matching the
# other extractors in this file so the caller treats empty as "skip".
extract_helm_charts() {
  local file="${1:-lambda/helm-installer/charts.yaml}"
  [ -f "$file" ] || return 0
  python3 -c "
import json, sys, yaml
try:
    with open(sys.argv[1]) as f:
        data = yaml.safe_load(f)
except Exception:
    sys.exit(0)
for name, cfg in (data or {}).get('charts', {}).items():
    cfg = cfg or {}
    print(json.dumps({
        'name':     name,
        'repo_url': cfg.get('repo_url', ''),
        'chart':    cfg.get('chart', ''),
        'version':  cfg.get('version', ''),
        'use_oci':  cfg.get('use_oci', False),
    }))
" "$file" 2>/dev/null
}

# extract_kube_proxy_pins [constants_py_path]
#
# Prints every entry of ``EKS_ADDON_KUBE_PROXY_BY_MINOR`` (the kube-proxy
# add-on build pinned per EKS minor for the SageMaker HyperPod mixed-compute
# add-ons) as ``minor|build``, minors in numeric order. Imports the constants
# module when it can and falls back to reading the mapping literal from the
# source file, like extract_eks_addons. Prints nothing when neither works.
extract_kube_proxy_pins() {
  local file="${1:-gco/stacks/constants.py}"
  python3 -c "
import re, sys

def minor_key(minor):
    return tuple(int(part) for part in minor.split('.'))

try:
    from gco.stacks.constants import EKS_ADDON_KUBE_PROXY_BY_MINOR
    pins = dict(EKS_ADDON_KUBE_PROXY_BY_MINOR)
except ImportError:
    pins = {}
    try:
        with open(sys.argv[1]) as f:
            text = f.read()
    except OSError:
        sys.exit(0)
    block = re.search(r'EKS_ADDON_KUBE_PROXY_BY_MINOR[^{]*\{(.*?)\}', text, re.DOTALL)
    if block:
        pins = dict(re.findall(r'\"(\d+\.\d+)\":\s*\"([^\"]+)\"', block.group(1)))
for minor in sorted(pins, key=minor_key):
    print(f'{minor}|{pins[minor]}')
" "$file" 2>/dev/null
}

# list_hyperpod_eks_minors [region]
#
# Prints the EKS minors SageMaker HyperPod publishes a node AMI for, one per
# line in numeric order, from the public SSM tree
# ``/aws/service/sagemaker-hyperpod/ami/x86_64`` (one
# ``eks-<minor>-amazon-linux-{2,2023}/latest/ami-id`` leaf per minor; the
# Slurm leaves are ignored). HyperPod picks each node's AMI from the cluster's
# minor at CreateCluster, so this list is what HyperPod supports — the docs
# page lags it. IAM: ``ssm:GetParametersByPath``. Fails (non-zero, nothing
# printed) when the tree cannot be read, parsed, or names no EKS minor.
list_hyperpod_eks_minors() {
  local region="${1:-us-east-1}" names
  names="$(aws ssm get-parameters-by-path --path /aws/service/sagemaker-hyperpod/ami/x86_64 \
    --recursive --region "$region" --query 'Parameters[].Name' --output json 2>/dev/null)" || return 1
  [ -n "$names" ] || return 1
  printf '%s' "$names" | python3 -c '
import json, re, sys
try:
    names = json.load(sys.stdin)
except ValueError:
    sys.exit(1)
minors = set()
for name in names or []:
    match = re.search(r"/eks-(\d+\.\d+)-amazon-linux-(?:2|2023)/latest/ami-id$", str(name))
    if match:
        minors.add(match.group(1))
if not minors:
    sys.exit(1)
for minor in sorted(minors, key=lambda v: tuple(int(p) for p in v.split("."))):
    print(minor)
'
}

# newest_hyperpod_eks_minor [region]
#
# The highest minor list_hyperpod_eks_minors prints; fails when it fails.
newest_hyperpod_eks_minor() {
  local minors
  minors="$(list_hyperpod_eks_minors "$@")" || return 1
  printf '%s\n' "$minors" | tail -n 1
}

# eks_standard_support_minors <describe-cluster-versions JSON>
#
# Prints every ``clusterVersion`` in the response, one per line (the scan asks
# for ``--version-status STANDARD_SUPPORT``, so these are the minors still in
# standard support). Prints nothing for unparseable input.
eks_standard_support_minors() {
  printf '%s' "$1" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
seen = []
for row in data.get("clusterVersions", []):
    version = str(row.get("clusterVersion") or "")
    if version and version not in seen:
        seen.append(version)
print("\n".join(seen))
' 2>/dev/null | grep . || true
}

# eks_minor_support_end <describe-cluster-versions JSON> <minor>
#
# The date (``YYYY-MM-DD``) standard support ends for ``minor``, or ``unknown``
# when the response does not carry one (a brand-new release, a minor outside
# standard support, unparseable input).
eks_minor_support_end() {
  local date
  date="$(printf '%s' "$1" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
for row in data.get("clusterVersions", []):
    if row.get("clusterVersion") == sys.argv[1]:
        ts = str(row.get("endOfStandardSupportDate") or "")
        print(ts.split("T", 1)[0].split(" ", 1)[0])
        break
' "$2" 2>/dev/null)" || date=""
  printf '%s\n' "${date:-unknown}"
}

# extract_k8s_version [cdk_json_path]
#
# Reads the kubernetes_version from cdk.json. Falls back to "1.37".
extract_k8s_version() {
  local cdk="${1:-cdk.json}"
  python3 -c "import json; print(json.load(open('$cdk'))['context']['kubernetes_version'])" 2>/dev/null || echo "1.37"
}

# extract_dockerfile_pins <dockerfile>
#
# Parses ``ARG <NAME>=<VALUE>`` lines from the given Dockerfile and emits
# ``NAME|VALUE`` for each pin we care about. The allowlist below is
# intentional — random build-time ARGs (e.g. ``BUILD_DATE``) would add
# noise to the drift report.
#
# The line-anchor (``^ARG``) and single-line Python regex avoid matching
# ``ARG`` appearing inside a comment or a RUN heredoc. Leading whitespace
# is permitted so a future ``RUN --mount=…`` or multi-stage FROM line
# doesn't break the scan silently.
#
# Example output for Dockerfile.dev:
#
#     NODE_VERSION|v24.18.0
#     NPM_VERSION|11.14.1
#     CDK_VERSION|2.1120.0
#     KUBECTL_VERSION|v1.37.1
#     AWSCLI_VERSION|2.34.42
#     DOCKER_VERSION|29.4.2
#     BUILDX_VERSION|v0.35.0
#     SESSION_MANAGER_PLUGIN_VERSION|1.2.896.0
extract_dockerfile_pins() {
  local file="${1:-Dockerfile.dev}"
  [ -f "$file" ] || return 0
  python3 -c "
import re, sys
allowlist = {
    'NODE_VERSION',
    'NPM_VERSION',
    'CDK_VERSION',
    'KUBECTL_VERSION',
    'AWSCLI_VERSION',
    'DOCKER_VERSION',
    'BUILDX_VERSION',
    'UV_VERSION',
    'SESSION_MANAGER_PLUGIN_VERSION',
}
with open(sys.argv[1]) as f:
    for line in f:
        # Strip trailing inline comments but keep the ARG value itself.
        stripped = line.split('#', 1)[0]
        m = re.match(r'^\s*ARG\s+([A-Z_][A-Z0-9_]*)=(\S+)\s*$', stripped)
        if not m:
            continue
        name, value = m.group(1), m.group(2)
        if name in allowlist:
            print(f'{name}|{value}')
" "$file" 2>/dev/null
}

# extract_npm_direct_pins [package_json_path]
#
# Prints ``name|version`` for every exactly-pinned direct dependency in one
# ``package.json`` — ``dependencies`` and ``devDependencies`` both count, since
# every repository-owned graph pins tooling through devDependencies. Range
# specifiers (``^``, ``~``, ``>=``, ``*``, tags) are skipped: the npm package
# management check already fails graphs that carry them, and a range cannot
# drift in the "pinned copy is behind latest" sense this scan reports.
# Missing or malformed files print nothing, matching extract_dockerfile_pins.
extract_npm_direct_pins() {
  local file="${1:-package.json}"
  [ -f "$file" ] || return 0
  python3 -c "
import json, re, sys

try:
    with open(sys.argv[1]) as f:
        manifest = json.load(f)
except (OSError, json.JSONDecodeError):
    sys.exit(0)

exact = re.compile(r'^[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$')
for section in ('dependencies', 'devDependencies'):
    entries = manifest.get(section)
    if not isinstance(entries, dict):
        continue
    for name, version in sorted(entries.items()):
        if isinstance(version, str) and exact.match(version):
            print(f'{name}|{version}')
" "$file" 2>/dev/null
}

# extract_precommit_hooks [config_path]
#
# Parses ``.pre-commit-config.yaml`` and emits one ``repo|rev`` pair per
# hook ``repo:`` block. The repo URL is left intact (it's needed to
# resolve the upstream releases endpoint), and ``rev`` is the literal
# string committed to the config — usually a tag like ``v0.15.7`` or
# ``v1.19.1`` but pre-commit also tolerates plain semver and full SHAs.
# Local hook stanzas (``repo: local``) and the pre-commit hook
# meta-stanza (``repo: meta``) are skipped: there's no upstream release
# to compare against.
#
# Falls back silently to an empty list if the file is missing or the
# YAML can't be parsed — the caller treats that as "skip" rather than
# "no drift", same pattern as the other extractors in this file.
extract_precommit_hooks() {
  local file="${1:-.pre-commit-config.yaml}"
  [ -f "$file" ] || return 0
  python3 -c "
import sys, yaml
try:
    with open(sys.argv[1]) as f:
        data = yaml.safe_load(f)
except Exception:
    sys.exit(0)
for entry in (data or {}).get('repos', []) or []:
    repo = (entry or {}).get('repo', '') or ''
    rev = (entry or {}).get('rev', '') or ''
    # ``local`` and ``meta`` are pre-commit conventions for hooks
    # that aren't backed by an upstream repo; skip them.
    if not repo or repo in ('local', 'meta'):
        continue
    if not rev:
        continue
    print(f'{repo}|{rev}')
" "$file" 2>/dev/null
}

# is_full_git_commit_sha <revision>
#
# Returns success only for a complete SHA-1 or SHA-256 object id. Pre-commit
# accepts branch names and floating labels in ``rev`` too, so merely being
# non-semver is not enough to call a ref immutable.
is_full_git_commit_sha() {
  [[ "$1" =~ ^[0-9a-fA-F]{40}$ || "$1" =~ ^[0-9a-fA-F]{64}$ ]]
}

# extract_emr_versions <file>
#
# Extracts the pinned EMR Serverless release label from the constants module.
# Prints the label (e.g. ``emr-7.13.0``) on a single line. Falls back to
# reading constants.py directly if the module can't be imported.
extract_emr_versions() {
  local file="${1:-gco/stacks/constants.py}"
  python3 -c "
import sys
try:
    from gco.stacks.constants import EMR_SERVERLESS_RELEASE_LABEL
    print(EMR_SERVERLESS_RELEASE_LABEL)
except ImportError:
    import re, os
    constants_path = os.path.join(os.path.dirname(sys.argv[1]), 'constants.py') if 'constants.py' not in sys.argv[1] else sys.argv[1]
    if os.path.exists(constants_path):
        with open(constants_path) as f:
            text = f.read()
        m = re.search(r'EMR_SERVERLESS_RELEASE_LABEL\s*=\s*\"([^\"]+)\"', text)
        if m:
            print(m.group(1))
" "$file" 2>/dev/null
}

# list_emr_release_labels <region>
#
# Prints every release label ``emr list-release-labels`` knows in <region>,
# one per line, following ``NextToken`` through every page. Fails (non-zero,
# nothing printed) when a page cannot be fetched or parsed.
#
# Two things about this API decide the shape of the call. It pages at 100
# labels and the AWS CLI does not paginate it on its own, so a single call
# sees the first page only. And EMR Serverless' current major line is not
# named ``emr-8.x.y``: it is the "AWS runtime for Apache Spark" line,
# ``emr-spark-8.x.y`` (``emr-spark-8.0.0`` GA, then ``emr-spark-8.1.0``),
# and the service lists those labels *after* every classic ``emr-N.x.y``
# label — on the last page. The one-page, ``^emr-N.N.N$`` scan that this
# replaces therefore reported the ``emr-7.14.0`` pin as up to date while a
# newer major had been generally available for months. The application GCO
# creates is ``type: SPARK``, for which both label families are valid.
list_emr_release_labels() {
  local region="$1" token="" page
  while :; do
    if [ -n "$token" ]; then
      page="$(aws emr list-release-labels --region "$region" --next-token "$token" \
        --output json 2>/dev/null)" || return 1
    else
      page="$(aws emr list-release-labels --region "$region" --output json 2>/dev/null)" \
        || return 1
    fi
    jq -r '.ReleaseLabels[]?' <<< "$page" 2>/dev/null || return 1
    token="$(jq -r '.NextToken // empty' <<< "$page" 2>/dev/null)" || return 1
    [ -n "$token" ] || break
  done
}

#: A GA EMR release label in either family: ``emr-7.14.0`` or ``emr-spark-8.1.0``.
#: Preview, beta and release-candidate labels carry a suffix and do not match.
EMR_RELEASE_LABEL_RE='^emr-(spark-)?[0-9]+\.[0-9]+\.[0-9]+$'

# emr_label_version <label>
#
# The numeric version of a release label in either family:
# ``emr-7.14.0`` -> ``7.14.0``, ``emr-spark-8.1.0`` -> ``8.1.0``.
emr_label_version() {
  local version="${1#emr-}"
  echo "${version#spark-}"
}

# newest_emr_label [major]
#
# Reads release labels on stdin (one per line) and prints the one with the
# highest version among the GA labels of both families — restricted to the
# given major line when <major> is given. Prints nothing when no label
# qualifies. Ordering is by version, not by label text, so
# ``emr-spark-8.1.0`` ranks above ``emr-7.14.0`` even though ``sort -V`` on
# the labels themselves would put every ``emr-spark-`` label first.
newest_emr_label() {
  local major="${1:-}" label version
  while IFS= read -r label; do
    [[ "$label" =~ $EMR_RELEASE_LABEL_RE ]] || continue
    version="$(emr_label_version "$label")"
    [ -z "$major" ] || [ "${version%%.*}" = "$major" ] || continue
    printf '%s %s\n' "$version" "$label"
  done | sort -V | tail -1 | cut -d' ' -f2-
}

# extract_constant_value <name> [constants_path]
#
# Reads a single string-valued top-level constant from the constants
# module by regex (does *not* import ``gco.stacks``, which would pull
# in the full CDK stack package). Used by the CDK-enum drift checks
# below to look up ``LAMBDA_PYTHON_RUNTIME`` and ``AURORA_POSTGRES_VERSION``
# without assuming the rest of the project is installable.
#
# Example:
#   extract_constant_value LAMBDA_PYTHON_RUNTIME
#   # → PYTHON_3_14
extract_constant_value() {
  local name="$1"
  local file="${2:-gco/stacks/constants.py}"
  [ -f "$file" ] || return 0
  python3 -c "
import re, sys
name = sys.argv[1]
with open(sys.argv[2]) as f:
    text = f.read()
m = re.search(r'^' + re.escape(name) + r'\s*=\s*\"([^\"]+)\"', text, re.MULTILINE)
if m:
    print(m.group(1))
" "$name" "$file" 2>/dev/null
}

# extract_python_string_constant <name> <python_path>
#
# Tokenizes the source without importing or executing it, then literal-evaluates
# only the requested top-level assignment. Parsing only that expression keeps
# extraction compatible when the rest of the module uses syntax newer than the
# scanner's Python interpreter. Adjacent/parenthesized string literals remain
# supported, while names, calls, and other executable expressions are rejected.
extract_python_string_constant() {
  local name="$1"
  local file="$2"
  [ -f "$file" ] || return 0
  python3 -c "
import ast, io, sys, tokenize
try:
    with open(sys.argv[2], encoding='utf-8') as handle:
        source = handle.read()
except OSError:
    raise SystemExit(0)
tokens = tokenize.generate_tokens(io.StringIO(source).readline)
try:
    for token in tokens:
        if not (
            token.type == tokenize.NAME
            and token.string == sys.argv[1]
            and token.start[1] == 0
        ):
            continue
        for token in tokens:
            if token.type not in (tokenize.NL, tokenize.COMMENT):
                break
        if token.type != tokenize.OP or token.string != '=':
            continue
        expression = []
        depth = 0
        for token in tokens:
            if token.type == tokenize.OP:
                if token.string in '([{':
                    depth += 1
                elif token.string in ')]}':
                    depth -= 1
            if token.type in (tokenize.NEWLINE, tokenize.ENDMARKER) and depth == 0:
                break
            expression.append((token.type, token.string))
        try:
            value = ast.literal_eval(tokenize.untokenize(expression))
        except (SyntaxError, ValueError):
            break
        if isinstance(value, str):
            print(value)
        break
except tokenize.TokenError:
    pass
" "$name" "$file" 2>/dev/null
}

# get_latest_lambda_python_runtime
#
# Imports ``aws_cdk.aws_lambda`` and prints the highest ``PYTHON_X_Y``
# enum member of ``Runtime`` (e.g. ``PYTHON_3_14``). Empty output when
# aws-cdk-lib isn't importable — callers treat this as "skip".
#
# Used by the CDK-enum drift check in ``dependency-scan.sh`` to compare
# the ``LAMBDA_PYTHON_RUNTIME`` constant against the newest Lambda
# Python runtime the installed CDK can construct. It runs under
# ``$CDK_ENUM_PYTHON`` when set (the deps-scan workflow's virtualenv with
# the latest ``aws-cdk-lib``); locally the helper just reflects whatever is
# on the active interpreter.
#
# Suffixed members (``PYTHON_3_14_PROVIDED`` if it ever exists) are
# ignored — the regex anchor on ``$`` keeps the result aligned with the
# canonical "X.Y" runtime CDK exposes today.
get_latest_lambda_python_runtime() {
  "${CDK_ENUM_PYTHON:-python3}" -c "
import re
try:
    from aws_cdk import aws_lambda
except Exception:
    raise SystemExit(0)
versions = []
for name in dir(aws_lambda.Runtime):
    m = re.match(r'^PYTHON_(\d+)_(\d+)$', name)
    if m:
        versions.append((int(m.group(1)), int(m.group(2)), name))
if versions:
    print(max(versions)[2])
" 2>/dev/null
}

# get_latest_lambda_nodejs_runtime
#
# Prints the highest canonical ``NODEJS_<major>_X`` member exposed by the
# installed aws-cdk-lib (under ``$CDK_ENUM_PYTHON`` when set). This is the
# Node equivalent of the Python helper above and feeds the managed Lambda
# runtime drift check.
get_latest_lambda_nodejs_runtime() {
  "${CDK_ENUM_PYTHON:-python3}" -c "
import re
try:
    from aws_cdk import aws_lambda
except Exception:
    raise SystemExit(0)
versions = []
for name in dir(aws_lambda.Runtime):
    m = re.match(r'^NODEJS_(\d+)_X$', name)
    if m:
        versions.append((int(m.group(1)), name))
if versions:
    print(max(versions)[1])
" 2>/dev/null
}

# get_latest_endoflife_cycle <product>
#
# Queries https://endoflife.date/api/<product>.json and prints the
# highest ``cycle`` (e.g. ``3.14``) that's already shipped and still
# under standard support. Empty output on network failure or schema
# change — callers treat this as "skip" rather than as drift.
#
# We pick endoflife.date because it's a clean, unauthenticated JSON
# endpoint that already filters out prerelease/EOL cycles via its
# ``releaseDate`` and ``eol`` fields. Going through python.org, ruby-lang.org
# or the upstream GitHub APIs would either rate-limit (no token) or
# require us to hand-roll prerelease-tag filtering.
#
# Interpreters are pinned by *series* here (``3.14``, ``4.0``), not by patch,
# because that's how .python-version and .ruby-version pin them: the patch is
# whatever the runner or the prebuilt toolchain resolves to.
get_latest_endoflife_cycle() {
  local product="$1"
  curl -fsSL --max-time 15 "${SCAN_CURL_RETRY[@]}" "https://endoflife.date/api/${product}.json" 2>/dev/null \
    | python3 -c "
import datetime, json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
today = datetime.date.today().isoformat()
candidates = []
for entry in data:
    cycle = entry.get('cycle', '')
    release = entry.get('releaseDate', '') or ''
    eol = entry.get('eol', '')
    if not cycle or '.' not in cycle:
        continue
    # Skip prereleases (release date in the future).
    if isinstance(release, str) and release > today:
        continue
    # Skip end-of-life cycles. ``eol`` may be a string date or False
    # when EOL hasn't been announced yet — treat False/empty as still
    # supported.
    if isinstance(eol, str) and eol and eol < today:
        continue
    try:
        parts = tuple(int(p) for p in cycle.split('.'))
    except ValueError:
        continue
    candidates.append((parts, cycle))
if candidates:
    print(max(candidates)[1])
" 2>/dev/null
}

# get_latest_python_release
#
# The supported Python series, for the Lambda runtime comparison.
get_latest_python_release() {
  get_latest_endoflife_cycle python
}

# get_latest_ruby_release
#
# The supported Ruby series, for the .ruby-version comparison. Ruby is a
# CI-only dependency (bashcov measures BATS shell coverage — see the Gemfile),
# but it is pinned like every other toolchain, so it gets the same monthly
# "is the pin still the current series?" check .python-version gets.
get_latest_ruby_release() {
  get_latest_endoflife_cycle ruby
}

# ubuntu_variant_release <image_tag>
#
# Prints the Ubuntu release an ``-ubuntuXX.YY`` image-tag variant names
# (``26.05.5-ubuntu24.04`` → ``24.04``), nothing for any other tag. Slinky
# publishes every Slurm image per base distribution, so the Ubuntu release is
# the part of ``SLURM_IMAGE_TAG`` the LTS check in dependency-scan.sh reasons
# about; a Rocky-based or bare tag is "not an Ubuntu variant", not an error.
ubuntu_variant_release() {
  printf '%s\n' "${1:-}" | sed -nE 's/^.*-ubuntu([0-9]{2}\.[0-9]{2})$/\1/p'
}

# get_latest_ubuntu_lts
#
# Prints the newest Ubuntu LTS cycle (``26.04``) that has shipped its first
# point release and is still supported, from endoflife.date. Interim
# (non-LTS) releases are never candidates, and a brand-new LTS stays out
# until its ``.1`` point release: that is the conventional "ready to adopt"
# marker (it is also when ``do-release-upgrade`` starts offering LTS→LTS),
# so the scan does not nag about a base the ecosystem has not settled on.
# Empty output on network failure or schema change — the caller treats that
# as a skip, not drift.
get_latest_ubuntu_lts() {
  curl -fsSL --max-time 15 "${SCAN_CURL_RETRY[@]}" "https://endoflife.date/api/ubuntu.json" 2>/dev/null \
    | python3 -c "
import datetime, json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
today = datetime.date.today().isoformat()
candidates = []
for entry in data:
    cycle = str(entry.get('cycle', '') or '')
    latest = str(entry.get('latest', '') or '')
    release = entry.get('releaseDate', '') or ''
    eol = entry.get('eol', '')
    if entry.get('lts') is not True or '.' not in cycle:
        continue
    if isinstance(release, str) and release > today:
        continue
    if isinstance(eol, str) and eol and eol < today:
        continue
    # First point release out: ``latest`` reads ``<cycle>.N``.
    if not latest.startswith(cycle + '.'):
        continue
    try:
        parts = tuple(int(p) for p in cycle.split('.'))
    except ValueError:
        continue
    candidates.append((parts, cycle))
if candidates:
    print(max(candidates)[1])
" 2>/dev/null
}

# ---------------------------------------------------------------------------
# AWS PCS pins
#
# The managed PCS backend (gco/stacks/pcs_cluster.py, gco/pcs_config.py,
# lambda/pcs-lookup/handler.py) pins four things no package manager watches:
# the AWS-maintained node lifecycle scripts it runs (immutable ``-vX.Y.Z``
# objects in the public ``aws-pcs-repo-<region>`` bucket), the Slurm versions
# it lets a cluster be created with (and the default), and the AMI families
# the lookup Lambda resolves (the PCS-ready DLAMI base and the sample AMI's
# OS). The helpers below read those pins and the upstreams that move them.
# ---------------------------------------------------------------------------

# extract_python_literal_constant <name> <python_path> [key.path]
#
# The literal-valued sibling of ``extract_python_string_constant``: the same
# tokenizer walk (nothing is imported or executed, grammar newer than the
# scanner's interpreter is tolerated), but the assignment may carry a type
# annotation (``NAME: tuple[str, ...] = (...)``) and the value may be any
# ``ast.literal_eval`` literal. A string prints as is; a list or tuple of
# strings prints comma-joined; with <key.path> a dict is walked key by key
# and the string found there is printed. Anything else prints nothing.
extract_python_literal_constant() {
  local name="$1"
  local file="$2"
  local key_path="${3:-}"
  [ -f "$file" ] || return 0
  python3 -c "
import ast, io, sys, tokenize
name, key_path = sys.argv[1], sys.argv[3]
try:
    with open(sys.argv[2], encoding='utf-8') as handle:
        source = handle.read()
except OSError:
    raise SystemExit(0)
tokens = tokenize.generate_tokens(io.StringIO(source).readline)
value = None
try:
    for token in tokens:
        if not (token.type == tokenize.NAME and token.string == name and token.start[1] == 0):
            continue
        for token in tokens:
            if token.type not in (tokenize.NL, tokenize.COMMENT):
                break
        if token.type == tokenize.OP and token.string == ':':
            # An annotation: skip to the '=' that closes it.
            depth = 0
            for token in tokens:
                if token.type == tokenize.OP and token.string in '([{':
                    depth += 1
                elif token.type == tokenize.OP and token.string in ')]}':
                    depth -= 1
                elif token.type == tokenize.OP and token.string == '=' and depth == 0:
                    break
                elif token.type in (tokenize.NEWLINE, tokenize.ENDMARKER):
                    break
        if token.type != tokenize.OP or token.string != '=':
            continue
        expression = []
        depth = 0
        for token in tokens:
            if token.type == tokenize.OP:
                if token.string in '([{':
                    depth += 1
                elif token.string in ')]}':
                    depth -= 1
            if token.type in (tokenize.NEWLINE, tokenize.ENDMARKER) and depth == 0:
                break
            expression.append((token.type, token.string))
        try:
            value = ast.literal_eval(tokenize.untokenize(expression))
        except (SyntaxError, ValueError):
            pass
        break
except tokenize.TokenError:
    raise SystemExit(0)
for key in [part for part in key_path.split('.') if part]:
    value = value.get(key) if isinstance(value, dict) else None
if isinstance(value, str):
    print(value)
elif isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
    print(','.join(value))
" "$name" "$file" "$key_path" 2>/dev/null
}

#: An immutable PCS node lifecycle script object: ``mount-efs-v1.0.0.sh``.
#: The moving ``-v1-latest`` aliases do not match.
PCS_LIFECYCLE_SCRIPT_RE='^([a-z0-9-]+)-v([0-9]+\.[0-9]+\.[0-9]+)\.sh$'

# pcs_lifecycle_script_parts <file-name>
#
# Prints ``base|version`` for an immutable lifecycle script name
# (``mount-efs-v1.0.0.sh`` -> ``mount-efs|1.0.0``), nothing for anything
# else (a ``-v1-latest`` alias, a ``.sha256`` sidecar, a bare name).
pcs_lifecycle_script_parts() {
  [[ "${1:-}" =~ $PCS_LIFECYCLE_SCRIPT_RE ]] || return 0
  printf '%s|%s\n' "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}"
}

# list_pcs_lifecycle_scripts <region> <prefix>
#
# Prints the object names (the key with <prefix>/ stripped) under <prefix>/ in
# the Region's public ``aws-pcs-repo-<region>`` bucket, one per line. The
# bucket admits any AWS principal (anonymous listing is refused), so the OIDC
# role carries ``s3:ListBucket`` on ``arn:aws:s3:::aws-pcs-repo-*``; the AWS
# CLI pages ``list-objects-v2`` on its own. Fails (non-zero, nothing printed)
# when the listing cannot be fetched or parsed.
list_pcs_lifecycle_scripts() {
  local region="$1" prefix="$2" keys
  keys="$(aws s3api list-objects-v2 --bucket "aws-pcs-repo-${region}" --prefix "${prefix}/" \
    --region "$region" --query 'Contents[].Key' --output json 2>/dev/null)" || return 1
  jq -r --arg prefix "${prefix}/" '(. // [])[] | ltrimstr($prefix)' <<< "$keys" 2>/dev/null || return 1
}

# newest_pcs_lifecycle_script <base> [major]
#
# Reads object names on stdin and prints the immutable ``<base>-vX.Y.Z.sh``
# with the highest version — restricted to the given major when <major> is
# given. Prints nothing when none qualifies. The ``-v1-latest`` alias is not
# a candidate: the pin is immutable on purpose, so the report names the
# version to move to.
newest_pcs_lifecycle_script() {
  local base="$1" major="${2:-}" name parts version
  while IFS= read -r name; do
    parts="$(pcs_lifecycle_script_parts "$name")"
    [ -n "$parts" ] || continue
    [ "${parts%%|*}" = "$base" ] || continue
    version="${parts#*|}"
    [ -z "$major" ] || [ "${version%%.*}" = "$major" ] || continue
    printf '%s %s\n' "$version" "$name"
  done | sort -V | tail -1 | cut -d' ' -f2-
}

# pcs_dlami_family <ssm-parameter-template>
#
# The PCS-ready DLAMI base a lookup parameter names:
# ``/aws/service/pcs/ami/dlami-base-ubuntu2404/{architecture}/latest/ami-id``
# -> ``dlami-base-ubuntu2404``. Nothing for any other path.
pcs_dlami_family() {
  printf '%s\n' "${1:-}" | sed -nE 's#^/aws/service/pcs/ami/([^/]+)/.*$#\1#p'
}

# pcs_sample_ami_family <name-pattern>
#
# The OS base of a sample-AMI name pattern:
# ``aws-pcs-sample_ami-al2023-{architecture}*`` -> ``al2023``. Nothing for
# any other pattern.
pcs_sample_ami_family() {
  printf '%s\n' "${1:-}" | sed -nE 's/^aws-pcs-sample_ami-([a-z0-9]+)-.*$/\1/p'
}

# list_pcs_dlami_families <region>
#
# Prints every PCS-ready DLAMI base the public SSM parameter tree
# ``/aws/service/pcs/ami/<base>/<arch>/latest/ami-id`` carries, one per line,
# deduplicated. IAM: ``ssm:GetParametersByPath`` on the public
# ``parameter/aws/service/pcs/*`` tree. Fails (non-zero, nothing printed) when
# the lookup cannot be fetched or parsed.
list_pcs_dlami_families() {
  local region="$1" names
  names="$(aws ssm get-parameters-by-path --path /aws/service/pcs/ami --recursive \
    --region "$region" --query 'Parameters[].Name' --output json 2>/dev/null)" || return 1
  jq -r '(. // [])[]' <<< "$names" 2>/dev/null | sed -nE 's#^/aws/service/pcs/ami/([^/]+)/.*$#\1#p' | sort -u
}

# list_pcs_sample_ami_families <region>
#
# Prints every OS base Amazon publishes PCS sample AMIs on
# (``aws-pcs-sample_ami-<base>-<arch>...``), one per line, deduplicated. IAM:
# ``ec2:DescribeImages``. Fails (non-zero, nothing printed) when the lookup
# cannot be fetched or parsed.
list_pcs_sample_ami_families() {
  local region="$1" names
  names="$(aws ec2 describe-images --owners amazon --region "$region" \
    --filters 'Name=name,Values=aws-pcs-sample_ami-*' --query 'Images[].Name' --output json 2>/dev/null)" \
    || return 1
  jq -r '(. // [])[]' <<< "$names" 2>/dev/null | sed -nE 's/^aws-pcs-sample_ami-([a-z0-9]+)-.*$/\1/p' | sort -u
}

# newest_pcs_ami_family <current>
#
# Reads family names on stdin and prints the newest one in the same line as
# <current>, if it is newer: ``dlami-base-ubuntu2604`` for a
# ``dlami-base-ubuntu2404`` pin, ``al2025`` for ``al2023``. A line is the
# name with its trailing OS release digits stripped, so only a newer release
# of the same OS qualifies — a different OS (``amzn2`` next to ``al2023``, a
# Rocky-based DLAMI next to the Ubuntu one) is a human decision, not drift,
# the same scoping the Bedrock check applies to model families. Nothing when
# the pin is already the newest of its line.
newest_pcs_ami_family() {
  local current="$1" families stem newest
  families="$(cat)"
  stem="$(printf '%s\n' "$current" | sed -E 's/[0-9]+$//')"
  newest="$(printf '%s\n%s\n' "$current" "$families" \
    | grep -E "^${stem}[0-9]+$" | sort -V | tail -1)"
  [ -n "$newest" ] && [ "$newest" != "$current" ] || return 0
  printf '%s\n' "$newest"
}

#: The AWS PCS User Guide page that publishes the supported Slurm versions
#: and their EOL dates. There is no API for this list: the PCS service model
#: documents it in prose that lags the page by a release.
PCS_SLURM_VERSIONS_URL="https://docs.aws.amazon.com/pcs/latest/userguide/slurm-versions.html"

# fetch_pcs_slurm_versions
#
# Prints ``version|status|eol`` for every Slurm version the AWS PCS User Guide
# lists — ``status`` is ``supported`` for rows of the "Supported Slurm
# versions" table and ``unsupported`` for the table that follows, ``eol`` the
# "AWS PCS EOL date" column as ISO ``YYYY-MM-DD`` (the page prints it
# ``M/D/YYYY``; an unparseable cell is printed empty). The tables are read in
# page order with the stdlib HTML parser: the first table is the supported
# one, every later table unsupported. Prints nothing on a fetch failure or
# when the page carries no version table — callers treat both as a skip.
fetch_pcs_slurm_versions() {
  curl -fsSL --max-time 20 "${SCAN_CURL_RETRY[@]}" "$PCS_SLURM_VERSIONS_URL" 2>/dev/null \
    | python3 -c "
import datetime, re, sys
from html.parser import HTMLParser

class Tables(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables, self.row, self.cell = [], None, None
    def handle_starttag(self, tag, attrs):
        if tag == 'table':
            self.tables.append([])
        elif tag == 'tr' and self.tables:
            self.row = []
        elif tag in ('td', 'th') and self.row is not None:
            self.cell = []
    def handle_endtag(self, tag):
        if tag in ('td', 'th') and self.cell is not None and self.row is not None:
            self.row.append(' '.join(''.join(self.cell).split()))
            self.cell = None
        elif tag == 'tr' and self.row is not None:
            self.tables[-1].append(self.row)
            self.row = None
    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

parser = Tables()
try:
    parser.feed(sys.stdin.read())
except Exception:
    raise SystemExit(0)

def iso(cell):
    m = re.fullmatch(r'(\d{1,2})/(\d{1,2})/(\d{4})', cell.strip())
    if not m:
        return ''
    try:
        return datetime.date(int(m.group(3)), int(m.group(1)), int(m.group(2))).isoformat()
    except ValueError:
        return ''

for index, table in enumerate(parser.tables):
    status = 'supported' if index == 0 else 'unsupported'
    for row in table:
        if len(row) < 4 or not re.fullmatch(r'\d+\.\d+', row[0]):
            continue
        print(f'{row[0]}|{status}|{iso(row[3])}')
" 2>/dev/null
}

# ---------------------------------------------------------------------------
# SageMaker HyperPod health-monitoring agent (HMA)
#
# GCO installs the HyperPod health-monitoring agent on its HyperPod nodes from
# a copy of the HyperPod team's chart (aws/sagemaker-hyperpod-cli,
# helm_chart/HyperPodHelmChart/charts/health-monitoring-agent): the two
# DaemonSets and their instance-type node affinities live in
# lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml,
# the agent image tag and the per-Region ECR accounts in
# gco/hyperpod_config.py. The chart is published as source only (no chart
# index the helm-installer could consume), so nothing else notices when the
# upstream copy moves. These helpers read the three facts from both sides;
# the raw files are public and read without the GitHub API, so the lookup
# needs neither credentials nor API quota.
# ---------------------------------------------------------------------------

#: Where the upstream chart's files are read from. Overridable for a fork.
HMA_UPSTREAM_RAW_BASE="${HMA_UPSTREAM_RAW_BASE:-https://raw.githubusercontent.com/aws/sagemaker-hyperpod-cli/main/helm_chart}"
#: The chart's DaemonSet template (the instance-type lists), its helpers
#: (the default image tag) and the chart readme (the Region table).
HMA_UPSTREAM_TEMPLATE_PATH="HyperPodHelmChart/charts/health-monitoring-agent/templates/health-monitoring-agent.yaml"
HMA_UPSTREAM_HELPERS_PATH="HyperPodHelmChart/charts/health-monitoring-agent/templates/_helpers.tpl"
HMA_UPSTREAM_README_PATH="readme.md"

# fetch_hma_upstream_file template|helpers|readme
#
# Prints the named raw upstream file. Non-zero with no output on a transport
# or HTTP failure (or an unknown name), so the caller skips the section
# instead of comparing against an empty page.
fetch_hma_upstream_file() {
  local path
  case "$1" in
    template) path="$HMA_UPSTREAM_TEMPLATE_PATH" ;;
    helpers) path="$HMA_UPSTREAM_HELPERS_PATH" ;;
    readme) path="$HMA_UPSTREAM_README_PATH" ;;
    *) return 1 ;;
  esac
  curl -fsSL --max-time 20 "${SCAN_CURL_RETRY[@]}" "${HMA_UPSTREAM_RAW_BASE}/${path}" 2>/dev/null
}

# extract_hma_instance_types <manifest-or-template> <daemonset-name>
#
# Prints, one per line, the ``node.kubernetes.io/instance-type`` values of the
# named DaemonSet's required node affinity. A text scan rather than a YAML
# load, because the upstream copy is a Helm template (``{{ .Values.namespace }}``)
# no YAML parser accepts, and both files write the list the same way: the
# ``- key:`` line, then ``values:`` with one ``- ml.*`` item per line (an
# inline ``values: [...]`` list is read too). Prints nothing when the file,
# the DaemonSet or the list is absent.
extract_hma_instance_types() {
  local file="$1" daemonset="$2"
  [ -f "$file" ] || return 0
  python3 -c "
import re, sys
path, wanted = sys.argv[1], sys.argv[2]
quotes = chr(34) + chr(39)
try:
    with open(path, encoding='utf-8') as handle:
        text = handle.read()
except OSError:
    raise SystemExit(0)
for document in re.split(r'^---[ \t]*$', text, flags=re.MULTILINE):
    if not re.search(r'^kind:[ \t]*DaemonSet[ \t]*$', document, re.MULTILINE):
        continue
    name = re.search(r'^  name:[ \t]*(\S+)[ \t]*$', document, re.MULTILINE)
    if not name or name.group(1).strip(quotes) != wanted:
        continue
    lines = document.splitlines()
    start = None
    for index, line in enumerate(lines):
        if re.match(r'^[ \t]*-[ \t]*key:[ \t]*node\.kubernetes\.io/instance-type[ \t]*$', line):
            start = index
            break
    if start is None:
        break
    values = []
    for index in range(start + 1, len(lines)):
        inline = re.match(r'^[ \t]*values:[ \t]*\[(.*)\][ \t]*$', lines[index])
        if inline:
            values = [item.strip().strip(quotes) for item in inline.group(1).split(',') if item.strip()]
            break
        if re.match(r'^[ \t]*values:[ \t]*$', lines[index]):
            for item_line in lines[index + 1:]:
                item = re.match(r'^[ \t]*-[ \t]*(\S+)[ \t]*$', item_line)
                if not item:
                    break
                values.append(item.group(1).strip(quotes))
            break
        if re.match(r'^[ \t]*-[ \t]*key:', lines[index]):
            break
    for value in values:
        print(value)
    break
" "$file" "$daemonset" 2>/dev/null
}

# extract_hma_default_tag <_helpers.tpl>
#
# Prints the agent image tag the upstream chart deploys when no override is
# given: the literal in ``.Values.imageTag | default \"<tag>\"``. Nothing when
# the file or the expression is absent.
extract_hma_default_tag() {
  local file="$1"
  [ -f "$file" ] || return 0
  python3 -c "
import re, sys
try:
    with open(sys.argv[1], encoding='utf-8') as handle:
        text = handle.read()
except OSError:
    raise SystemExit(0)
m = re.search(r'\.Values\.imageTag[ \t]*\|[ \t]*default[ \t]+(\S+)', text)
if m:
    tag = m.group(1).strip(chr(34) + chr(39))
    if tag:
        print(tag)
" "$file" 2>/dev/null
}

# extract_hma_readme_regions <readme.md>
#
# Prints ``region|account|tag`` for every row of the chart readme's
# \"Supported Regions and their ECR URIs\" list, each written as
# ``<region> (<name>): <account>.dkr.ecr.<region>.amazonaws.com/hyperpod-health-monitoring-agent:<tag>``.
# Nothing when the file is absent or the list is not laid out that way.
extract_hma_readme_regions() {
  local file="$1"
  [ -f "$file" ] || return 0
  python3 -c "
import re, sys
try:
    with open(sys.argv[1], encoding='utf-8') as handle:
        text = handle.read()
except OSError:
    raise SystemExit(0)
row = re.compile(
    r'^[ \t]*([a-z]{2}(?:-gov)?-[a-z]+-\d+)[ \t]*\(.*\):[ \t]*(\d{12})\.dkr\.ecr\.\1\.amazonaws\.com/'
    r'hyperpod-health-monitoring-agent:(\S+)[ \t]*$'
)
seen = set()
for line in text.splitlines():
    m = row.match(line)
    if m and m.group(1) not in seen:
        seen.add(m.group(1))
        print(f'{m.group(1)}|{m.group(2)}|{m.group(3)}')
" "$file" 2>/dev/null
}

# extract_hma_region_accounts [hyperpod_config.py]
#
# Prints ``region|account`` for every entry of ``HEALTH_MONITORING_AGENT_ACCOUNTS``
# in gco/hyperpod_config.py, read from the source text (the module imports
# the project, so it is read rather than imported, like the PCS pins).
# Nothing when the file or the mapping is absent.
extract_hma_region_accounts() {
  local file="${1:-gco/hyperpod_config.py}"
  [ -f "$file" ] || return 0
  python3 -c "
import re, sys
try:
    with open(sys.argv[1], encoding='utf-8') as handle:
        text = handle.read()
except OSError:
    raise SystemExit(0)
m = re.search(r'^HEALTH_MONITORING_AGENT_ACCOUNTS[^=]*=[ \t]*\{(.*?)^\}', text, re.MULTILINE | re.DOTALL)
if not m:
    raise SystemExit(0)
q = chr(34)
for region, account in re.findall(q + r'([a-z]{2}(?:-gov)?-[a-z]+-\d+)' + q + r'[ \t]*:[ \t]*' + q + r'(\d{12})' + q, m.group(1)):
    print(f'{region}|{account}')
" "$file" 2>/dev/null
}

# read_ruby_version_pin [version_file]
#
# Prints the committed Ruby series from .ruby-version (comments and blank
# lines ignored), or nothing when the file is missing or holds no version.
# Empty output makes the caller skip rather than report false drift.
read_ruby_version_pin() {
  local version_file="${1:-.ruby-version}"
  [ -f "$version_file" ] || return 0
  grep -vE '^[[:space:]]*(#|$)' "$version_file" 2>/dev/null \
    | tr -d '[:space:]' \
    | grep -oE '^(ruby-)?[0-9]+\.[0-9]+(\.[0-9]+)?$' \
    | sed -E 's/^ruby-//' \
    | head -1
}

# get_latest_precommit_hook_release <repo_url>
#
# Given the ``repo:`` URL committed to ``.pre-commit-config.yaml``,
# prints the latest semver-shaped tag from the upstream Git host so
# the dep-scan can compare it against the pinned ``rev:``. Empty
# output on network failure, an unsupported host, or when no tag
# matches — callers treat that as "skip" rather than as drift.
#
# Today only GitHub repos are supported. Every hook in the project's
# ``.pre-commit-config.yaml`` is hosted there, and the pre-commit
# ecosystem is overwhelmingly GitHub-based. If a future hook lives
# elsewhere (GitLab, Codeberg) the helper will return empty and the
# scan logs a one-line skip note for that hook — no false drift.
#
# We use ``GET /repos/{owner}/{repo}/tags`` rather than
# ``releases/latest`` because pre-commit pins ``rev:`` to a Git tag,
# not a GitHub Release — and several hooks (yamllint, mirrors-mypy,
# markdownlint-cli2) tag without ever cutting a Release. The tags
# endpoint returns newest-first, so we filter to ``vX.Y.Z`` /
# ``X.Y.Z`` / ``X.Y`` shapes, drop pre-release suffixes (``-rc1``,
# ``-beta``), and take the highest by semver.
#
# Goes through ``github_api_get``, so the call is authenticated whenever
# ``GITHUB_TOKEN`` is set. The scan only makes a handful of these calls,
# but the anonymous 60 req/h bucket is keyed on the runner's *shared*
# egress IP, and a run that starts with that bucket empty loses every
# GitHub lookup at once (see github_api_get).
get_latest_precommit_hook_release() {
  local repo_url="$1"
  [ -n "$repo_url" ] || return 0

  # Only GitHub is supported today. Strip any trailing ``.git`` or
  # ``/`` so the owner/repo extraction works for both forms commonly
  # seen in pre-commit configs.
  local cleaned="${repo_url%.git}"
  cleaned="${cleaned%/}"
  case "$cleaned" in
    https://github.com/*) ;;
    *) return 0 ;;
  esac

  local owner_repo="${cleaned#https://github.com/}"
  # Reject anything that isn't ``owner/repo`` (no extra path segments).
  case "$owner_repo" in
    */*/*) return 0 ;;
    */*) ;;
    *) return 0 ;;
  esac

  github_api_get "https://api.github.com/repos/${owner_repo}/tags?per_page=100" \
    | python3 -c "
import json, re, sys
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
# pre-commit's ``rev:`` accepts ``vX.Y[.Z]``, ``X.Y[.Z]``, or full
# SHAs. We compare on the semver-shaped ones; SHA-pinned hooks are
# left alone (the helper returns empty and the caller skips them).
pat = re.compile(r'^v?\d+\.\d+(?:\.\d+)?$')
candidates = []
for entry in data or []:
    name = (entry or {}).get('name', '')
    if not pat.match(name):
        continue
    stripped = name.lstrip('v')
    parts = stripped.split('.')
    try:
        nums = tuple(int(p) for p in parts)
    except ValueError:
        continue
    candidates.append((nums, name))
if candidates:
    print(max(candidates)[1])
" 2>/dev/null
}


# extract_default_images [default_images_json_path]
#
# Prints one ``repository:tag`` line per default container image pinned in
# ``gco/stacks/default_images.json``: the vLLM, SGLang and Triton serving
# images (the vLLM one is also what disaggregated and Mooncake deploys pull
# when the operator passes no ``--image``), and the Python, BusyBox, CUDA and
# Neuron monitor images of the example Jobs.
#
# The file is data, not a Dockerfile ``FROM`` or a manifest ``image:`` line,
# so neither Dependabot (docker ecosystem) nor the manifest/workflow image
# sweeps in dependency-scan.sh read it. This extractor feeds the pins into
# the Docker-image drift check, so a newer upstream release shows up in the
# monthly report: the cue to bump the pin and run
# ``python scripts/sync_image_refs.py --write`` (for vLLM, the
# ``mooncake-image`` workflow then runs the image contract tests against the
# new tag).
#
# Prints nothing if the file is absent or is not the expected JSON; the
# caller treats an empty result as a broken parse.
extract_default_images() {
  local file="${1:-gco/stacks/default_images.json}" refs
  [ -f "$file" ] || return 0
  refs="$(jq -r '.images | to_entries[] | .value
    | select((.repository | type) == "string" and (.tag | type) == "string")
    | "\(.repository):\(.tag)"' "$file" 2>/dev/null)" || return 0
  [ -n "$refs" ] && printf '%s\n' "$refs"
  return 0
}

# extract_chart_value_images [charts_yaml_path]
#
# Walks every ``values:`` block in charts.yaml and prints one fully-qualified
# ``image:tag`` per line for every mapping that pins BOTH a repository and a
# tag. Handles the two image-pin shapes the file uses:
#
#   image:                          image:
#     repository: example/app         registry: ghcr.io
#     tag: "1.2.3"                    repository: org/sub/app
#                                     tag: "v1.2.3"
#
# The ``registry`` sibling must join the emitted reference: without it a
# ghcr-hosted repository is emitted bare and the tag sweep resolves it
# against docker.io — for multi-segment repositories that cannot exist
# there, turning every monthly scan into a false INCOMPLETE (first hit by
# kubeflow-trainer's controller pin, the first registry-split image with an
# explicit tag; KEDA's registry-split blocks are tag-less and never emit).
#
# Tag-less pins stay un-emitted on purpose: their images follow the chart's
# appVersion, which the Helm chart version sweep already reports. Registry-
# less single-segment repositories are skipped as before (ambiguous
# namespace). Prints nothing on a missing or unparseable file — the caller
# treats empty output as a broken parse, matching the smoke-manifest
# precedent (charts.yaml always carries pinned values images).
extract_chart_value_images() {
  local file="${1:-lambda/helm-installer/charts.yaml}"
  [ -f "$file" ] || return 0
  python3 -c "
import sys
import yaml
try:
    with open(sys.argv[1]) as handle:
        data = yaml.safe_load(handle)
except Exception:
    sys.exit(0)


def find_images(node):
    if isinstance(node, dict):
        registry = node.get('registry', '')
        repository = node.get('repository', '')
        tag = node.get('tag', '')
        if repository and tag:
            if registry:
                print(f'{registry}/{repository}:{tag}')
            elif '/' in repository:
                print(f'{repository}:{tag}')
        for value in node.values():
            find_images(value)
    elif isinstance(node, list):
        for item in node:
            find_images(item)


for _name, cfg in ((data or {}).get('charts') or {}).items():
    if isinstance(cfg, dict):
        find_images(cfg.get('values') or {})
" "$file" 2>/dev/null
}

# extract_default_bedrock_model [cdk_json_path] [leaf_key]
#
# Prints a configured Bedrock model id from ``cdk.json``
# ``context.bedrock.<leaf_key>`` (default leaf: ``mission_default_model_id``).
# The managed generation leaves are ``mission_default_model_id`` — what
# Mission sampling resolves through ``gco.bedrock`` when no explicit override
# is supplied — ``capacity_advisor_default_model_id`` — the capacity
# advisor's equivalent — and ``claude_code_default_model_id``, the session
# model ``gco autopilot`` hands to Claude Code. The keys are deliberately
# independent knobs.
#
# These values feed the Bedrock-model drift check in dependency-scan.sh, which
# compares each against the newest profile in the same model family
# (get_latest_bedrock_model). A newer release is the cue to update cdk.json
# and, for the Mission key, re-capture the scaffold fixture under
# tests/fixtures/scaffold_responses/.
#
# Prints nothing if the file is absent, malformed, or does not contain a
# non-empty string at the expected path. The caller treats empty output as a
# skip, matching the other extractors in this library.
extract_default_bedrock_model() {
  local file="${1:-cdk.json}"
  local leaf="${2:-mission_default_model_id}"
  # Optional third argument selects the context block (default: bedrock).
  # The vector-store feature keeps its own independent embedding model at
  # ``context.vector_store.embedding_model_id``; passing ``vector_store``
  # here lets the same extractor and drift plumbing manage it.
  local block="${3:-bedrock}"
  [ -f "$file" ] || return 0
  python3 -c "
import json, sys
try:
    with open(sys.argv[1]) as handle:
        data = json.load(handle)
    value = data.get('context', {}).get(sys.argv[3], {}).get(sys.argv[2])
except Exception:
    value = None
if isinstance(value, str) and value.strip():
    print(value.strip())
" "$file" "$leaf" "$block" 2>/dev/null
}

# bedrock_model_family <inference_profile_id>
#
# Prints the "model family" key for a Bedrock system-defined inference
# profile id so two releases of the same model line compare equal on
# family and differ only on version. The family is the geography +
# provider + the non-version tokens of the model name, with numeric model
# version/generation/date tokens dropped. Numeric tokens may be integers or
# dotted versions embedded between hyphens, or a single-letter generation
# marker such as Moonshot's ``k2.5`` / ``k3`` (a letter followed by the
# digits) when it follows the model's name word:
#
#   us.amazon.nova-pro-v1:0                       -> us.amazon.nova-pro
#   global.amazon.nova-3-lite-v1:0                -> global.amazon.nova-lite
#   us.anthropic.claude-sonnet-4-5-20250929-v1:0  -> us.anthropic.claude-sonnet
#   global.anthropic.claude-opus-4-6-v1           -> global.anthropic.claude-opus
#   global.anthropic.claude-opus-9                -> global.anthropic.claude-opus
#   global.openai.gpt-5.7-sol                     -> global.openai.gpt-sol
#   global.moonshotai.kimi-k4                     -> global.moonshotai.kimi
#
# The trailing revision appears in three shapes across live profiles:
# ``-vMAJOR:MINOR``, ``-vMAJOR`` alone (newer Anthropic profiles), and
# absent entirely. All three are stripped, so one model line stays one
# family; matching only the ``:MINOR`` form would file
# ``claude-opus-4-6-v1`` under a phantom ``claude-opus-v1`` family and
# silently stop reporting drift against ``claude-opus-5``.
#
# Folding the numeric generation token into the version key (rather
# than the family) is deliberate: it keeps "Nova 1 Pro" and a future
# "Nova 2 Pro" in the same family so a generation bump is reported as
# drift, while different tiers (nova-pro vs nova-lite) and providers
# stay in separate families and are never cross-suggested. The
# single-letter marker rule exists for the same reason: without it
# ``kimi-k3`` would sit in its own ``kimi-k3`` family and a ``kimi-k4``
# release would never be reported. The marker is only folded when it
# follows a name word, so ids whose entire name IS the marker
# (``deepseek.r1`` vs ``deepseek.v3``) keep separate families instead of
# collapsing into a provider-wide one.
bedrock_model_family() {
  python3 -c "
import re, sys
mid = sys.argv[1]
core = re.sub(r'-v\d+(?::\d+)?\Z', '', mid)
parts = core.split('.')
if len(parts) >= 3:
    geo, provider, name = parts[0], parts[1], '.'.join(parts[2:])
elif len(parts) == 2:
    geo, provider, name = '', parts[0], parts[1]
else:
    geo, provider, name = '', '', core
words = [t for t in name.split('-') if t]
tokens = [
    t for i, t in enumerate(words)
    if not re.fullmatch(r'\d+(?:\.\d+)*', t)
    and not (i > 0 and re.fullmatch(r'[A-Za-z]\d+(?:\.\d+)*', t))
]
prefix = '.'.join([p for p in (geo, provider) if p])
print(prefix + ('.' + '-'.join(tokens) if tokens else ''))
" "$1" 2>/dev/null
}

# compare_bedrock_model <current_id> <candidate_id>
#
# Prints "newer" when candidate is a newer release than current,
# "same" when equal, "older" otherwise — mirroring compare_semver's
# contract so the drift check reads the same way. The comparison key
# is the tuple of every integer in the id, left to right (model
# version, generation, date, and the trailing ``vMAJOR:MINOR``), so
# nova-pro-v1:0 (1,0) is older than a hypothetical nova-pro-v2:0 (2,0)
# and claude-sonnet-4-5-...-v1:0 (4,5,...) is older than a
# claude-sonnet-4-6-...-v1:0. Callers scope to one family first (see
# bedrock_model_family); this helper only looks at the integer key.
compare_bedrock_model() {
  python3 -c "
import re, sys
def key(mid):
    return [int(n) for n in re.findall(r'\d+', mid)]
a, b = key(sys.argv[1]), key(sys.argv[2])
print('same' if a == b else ('newer' if b > a else 'older'))
" "$1" "$2" 2>/dev/null
}

# get_latest_bedrock_model <current_id> [region]
#
# Prints the newest system-defined inference-profile id in the same
# model family as <current_id> (see bedrock_model_family), as reported
# by ``aws bedrock list-inference-profiles --type-equals SYSTEM_DEFINED``.
# Used by the Bedrock-model drift check to tell whether a pinned
# generation-model default has a newer release available.
#
# Family scoping keeps the comparison apples-to-apples: a newer Nova
# Pro is reported against a pinned Nova Pro, but a different tier (Nova
# Lite, a Claude model, ...) is never suggested as a "newer" default —
# switching tier/provider is a human decision, not drift.
#
# Region defaults to us-east-1 (matches the advisor + Mission sampling
# default region) regardless of the workflow's configured region, so both
# global.* and geography-scoped cross-Region profiles resolve consistently.
# Profiles without a numeric version key are ignored because they cannot be
# ordered safely. Empty output on any failure (no creds, throttling, schema
# change, or no comparable profile) tells the caller to mark the check skipped.
#
# IAM action: bedrock:ListInferenceProfiles.
get_latest_bedrock_model() {
  local current="$1"
  local region="${2:-us-east-1}"
  if [ -z "$current" ] || ! [[ "$current" =~ [0-9] ]]; then
    return 0
  fi
  aws bedrock list-inference-profiles \
    --type-equals SYSTEM_DEFINED \
    --region "$region" \
    --output json 2>/dev/null \
  | python3 -c "
import json, re, sys
current = sys.argv[1]
def family(mid):
    # Keep in lockstep with bedrock_model_family above: the revision
    # suffix is optional and its ``:MINOR`` half is too, and a
    # single-letter generation marker (kimi-k3) folds like a number.
    core = re.sub(r'-v\d+(?::\d+)?\Z', '', mid)
    parts = core.split('.')
    if len(parts) >= 3:
        geo, provider, name = parts[0], parts[1], '.'.join(parts[2:])
    elif len(parts) == 2:
        geo, provider, name = '', parts[0], parts[1]
    else:
        geo, provider, name = '', '', core
    words = [t for t in name.split('-') if t]
    tokens = [
        t for i, t in enumerate(words)
        if not re.fullmatch(r'\d+(?:\.\d+)*', t)
        and not (i > 0 and re.fullmatch(r'[A-Za-z]\d+(?:\.\d+)*', t))
    ]
    prefix = '.'.join([p for p in (geo, provider) if p])
    return prefix + ('.' + '-'.join(tokens) if tokens else '')
def key(mid):
    return [int(n) for n in re.findall(r'\d+', mid)]
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
target = family(current)
cands = []
for prof in data.get('inferenceProfileSummaries', []) or []:
    pid = prof.get('inferenceProfileId', '') or ''
    if (prof.get('status') or 'ACTIVE') != 'ACTIVE':
        continue
    if pid and key(pid) and family(pid) == target:
        cands.append(pid)
if cands:
    cands.sort(key=key)
    print(cands[-1])
" "$current" 2>/dev/null
}

# get_latest_bedrock_embedding_model <current_id> [region]
#
# Prints the newest ACTIVE text-embedding foundation model in the same
# model family as <current_id> (see bedrock_model_family), as reported by
# ``aws bedrock list-foundation-models --by-output-modality EMBEDDING``.
# Used by the Bedrock-model drift check for
# ``context.bedrock.embedding_model_id`` — Mission memory's embedding
# default, resolved at runtime through
# ``gco.bedrock.get_default_embedding_model_id()``.
#
# Embedding models are plain foundation models, not system-defined
# inference profiles, so this is a separate lookup from
# get_latest_bedrock_model; the family scoping and integer-tuple version
# ranking are deliberately identical. A newer same-family release (e.g. a
# Titan Text Embeddings v3) is reported as drift; a different provider or
# model line never is. Embedding drift is advisory-with-a-caveat: stored
# vectors are only comparable to vectors from the same model, so adopting
# a newer embedding model means re-embedding or segregating existing
# data, not just bumping the pin (the drift report's remediation text
# says so).
#
# Region defaults to us-east-1 (the Mission memory default region).
# Models without a numeric version key are ignored because they cannot be
# ordered safely; non-ACTIVE lifecycles (e.g. LEGACY) are skipped. Empty
# output on any failure tells the caller to mark the check skipped.
#
# IAM action: bedrock:ListFoundationModels (already granted to the scan
# role alongside bedrock:ListInferenceProfiles).
get_latest_bedrock_embedding_model() {
  local current="$1"
  local region="${2:-us-east-1}"
  if [ -z "$current" ] || ! [[ "$current" =~ [0-9] ]]; then
    return 0
  fi
  aws bedrock list-foundation-models \
    --by-output-modality EMBEDDING \
    --region "$region" \
    --output json 2>/dev/null \
  | python3 -c "
import json, re, sys
current = sys.argv[1]
def family(mid):
    # Keep in lockstep with bedrock_model_family above: the revision
    # suffix is optional and its ``:MINOR`` half is too, and a
    # single-letter generation marker (kimi-k3) folds like a number.
    core = re.sub(r'-v\d+(?::\d+)?\Z', '', mid)
    parts = core.split('.')
    if len(parts) >= 3:
        geo, provider, name = parts[0], parts[1], '.'.join(parts[2:])
    elif len(parts) == 2:
        geo, provider, name = '', parts[0], parts[1]
    else:
        geo, provider, name = '', '', core
    words = [t for t in name.split('-') if t]
    tokens = [
        t for i, t in enumerate(words)
        if not re.fullmatch(r'\d+(?:\.\d+)*', t)
        and not (i > 0 and re.fullmatch(r'[A-Za-z]\d+(?:\.\d+)*', t))
    ]
    prefix = '.'.join([p for p in (geo, provider) if p])
    return prefix + ('.' + '-'.join(tokens) if tokens else '')
def key(mid):
    return [int(n) for n in re.findall(r'\d+', mid)]
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
target = family(current)
cands = []
for model in data.get('modelSummaries', []) or []:
    mid = model.get('modelId', '') or ''
    lifecycle = (model.get('modelLifecycle') or {}).get('status') or 'ACTIVE'
    if lifecycle != 'ACTIVE':
        continue
    if mid and key(mid) and family(mid) == target:
        cands.append(mid)
if cands:
    cands.sort(key=key)
    print(cands[-1])
" "$current" 2>/dev/null
}

# =============================================================================
# Expanded coverage helpers
# =============================================================================
# The functions below extend the scan to surfaces that live outside the
# original twelve: CI tooling pins the workflows install by hand, version
# pins that must move in lockstep across several files, and recurring
# hygiene checks (suppression expiry, lockfile freshness, base-image
# security epochs).
#
# Every one keeps the same contract as the extractors above: print one
# record per line to stdout, and print nothing (exit 0) on missing/malformed
# input so the caller treats an empty result as "skip", never as drift.
# =============================================================================

# github_api_get <url>
#
# The one code path for every ``api.github.com`` read the scan makes
# (release and tag lookups for the CI tooling, the pre-commit hooks, and the
# Dockerfile.dev pins). Prints the response body on success and nothing on
# failure, like the ``curl -fsSL`` calls it replaces, so callers keep treating
# empty as "skip".
#
# Authentication is the point. Unauthenticated requests draw from a 60 req/h
# bucket keyed on the *client IP*, and on a GitHub-hosted runner that IP is
# shared with every other tenant's job on the same host — so a scan can start
# with the bucket already empty and every GitHub lookup fails at once while
# PyPI, npm and the OCI registries (different hosts, different limits) all
# succeed. That is exactly the failure shape of a partial monthly report. When
# ``GITHUB_TOKEN`` (the workflow passes the job's own token) or ``GH_TOKEN``
# (what a developer running ``gco deps scan`` has for the gh CLI) is set, the
# call is sent with a bearer header and lands in the 5 000 req/h per-token
# bucket instead; ``contents: read`` is enough because everything read here is
# public. With neither set the call stays anonymous, so the scan still works
# from a laptop with no token at all.
#
# A refused token falls back to an anonymous read. Some organisations block
# the GitHub Actions app, and then a workflow's token gets 401/403 on their
# *public* repositories while an anonymous request to the same URL returns
# 200 — aquasecurity, whose Trivy releases this scan reads, behaves this way
# (``verify_action_pins.py`` carries the same fallback for the same reason).
# A refusal is told apart from a rate limit by the quota headers: a limit
# leaves ``x-ratelimit-remaining: 0`` (or answers 429, or sets
# ``retry-after``); a refusal leaves quota on the table.
#
# Failure diagnostics: the scan used to hide *why* a GitHub call failed
# (``-f ... 2>/dev/null``), which made a rate-limited run indistinguishable
# from an upstream outage in the report. The cause of the last failed call is
# written to the file named by ``GITHUB_API_FAILURE_FILE`` so
# ``github_api_failure_hint`` can put it in the incomplete-lookup line. A
# file rather than a variable because every caller runs this helper inside a
# ``$(...)`` capture, where a shell variable would die with the subshell (the
# same reason ``mark_scan_incomplete`` appends to a file). A successful call
# clears it and the hint consumes it, so it can only ever describe the call
# that just failed.
GITHUB_API_FAILURE_FILE="${GITHUB_API_FAILURE_FILE:-$(mktemp)}"

_github_api_record_failure() {
  printf '%s\n' "$1" > "$GITHUB_API_FAILURE_FILE"
}

# _github_api_request <url> <token>
#
# One request. Prints the body and returns 0 on HTTP 200; otherwise records
# the failure and returns 1 (no response), 2 (rate limited), 3 (the token was
# refused with quota left, so an anonymous retry is worth making), or 4 (any
# other status). ``<token>`` may be empty for an anonymous request.
_github_api_request() {
  local url="$1" token="$2"
  local headers body code remaining retry_after
  headers="$(mktemp)"
  local -a auth=()
  if [ -n "$token" ]; then
    auth=(-H "Authorization: Bearer ${token}")
  fi
  # ``-f`` is deliberately absent: the headers of a failed call are what tell
  # a rate limit apart from an outage. ``--retry`` covers transport flakes
  # (timeouts, resets) with curl's own backoff, capped so a ``retry-after``
  # of a minute cannot stall the scan; a 403 is a policy answer and is not
  # retried. The empty-array expansion is written the bash 3.2 way because
  # ``gco deps scan`` runs this under whatever ``bash`` is on PATH, which on
  # macOS is 3.2 with ``set -u`` active.
  if ! body="$(curl -sSL --max-time 15 --retry 2 --retry-connrefused --retry-max-time 30 \
      -D "$headers" \
      -H "Accept: application/vnd.github+json" \
      -H "X-GitHub-Api-Version: 2022-11-28" \
      ${auth[@]+"${auth[@]}"} \
      "$url" 2>/dev/null)"; then
    rm -f "$headers"
    _github_api_record_failure "transport error"
    return 1
  fi
  # With ``-L`` the header dump holds one block per hop; the final status is
  # the last one. Header names are case-insensitive and lines end in CRLF.
  code="$(awk 'toupper($1) ~ /^HTTP\// { code = $2 } END { print code }' "$headers")"
  remaining="$(awk 'tolower($1) == "x-ratelimit-remaining:" { v = $2 } END { gsub(/\r/, "", v); print v }' "$headers")"
  retry_after="$(awk 'tolower($1) == "retry-after:" { v = $2 } END { gsub(/\r/, "", v); print v }' "$headers")"
  rm -f "$headers"
  if [ "$code" = "200" ]; then
    : > "$GITHUB_API_FAILURE_FILE"
    printf '%s' "$body"
    return 0
  fi
  if [ "$code" = "429" ] \
     || { [ "$code" = "403" ] && { [ "${remaining:-}" = "0" ] || [ -n "$retry_after" ]; }; }; then
    if [ -n "$token" ]; then
      _github_api_record_failure "rate limit exceeded for the authenticated token"
    else
      _github_api_record_failure "rate limit exceeded on the anonymous 60 req/h bucket, set GITHUB_TOKEN"
    fi
    return 2
  fi
  if [ -n "$token" ] && { [ "$code" = "401" ] || [ "$code" = "403" ]; }; then
    _github_api_record_failure "HTTP ${code}, token refused"
    return 3
  fi
  _github_api_record_failure "HTTP ${code:-000}"
  return 4
}

github_api_get() {
  local url="$1"
  [ -n "$url" ] || return 1
  local token="${GITHUB_TOKEN:-${GH_TOKEN:-}}"
  local rc=0 refused
  _github_api_request "$url" "$token" || rc=$?
  if [ "$rc" -ne 3 ]; then
    return "$rc"
  fi
  refused="$(< "$GITHUB_API_FAILURE_FILE")"
  rc=0
  _github_api_request "$url" "" || rc=$?
  if [ "$rc" -ne 0 ]; then
    _github_api_record_failure "${refused}, then anonymous retry: $(< "$GITHUB_API_FAILURE_FILE")"
  fi
  return "$rc"
}

# github_api_failure_hint
#
# Prints a parenthesised suffix for an incomplete-lookup reason describing
# the last ``github_api_get`` failure, or nothing when the last call
# succeeded or none was made, and clears the record so a later reason for an
# unrelated lookup can never inherit it. The rate-limit text says which
# bucket ran dry, which is the one-line remediation (export ``GITHUB_TOKEN``).
github_api_failure_hint() {
  local failure=""
  [ -s "$GITHUB_API_FAILURE_FILE" ] && failure="$(< "$GITHUB_API_FAILURE_FILE")"
  : > "$GITHUB_API_FAILURE_FILE"
  [ -n "$failure" ] || return 0
  printf ' (GitHub API: %s)' "$failure"
}

# get_latest_github_release_tag <owner/repo>
#
# Prints the ``tag_name`` of the latest non-prerelease GitHub Release for
# ``<owner/repo>`` (e.g. ``v0.70.0``). Generalises the inline release lookups
# the Dockerfile.dev section already does for moby/moby and docker/buildx so
# the CI-tooling drift check (Trivy, Helm, kind) can share one code path.
#
# Empty output on network failure, a non ``owner/repo`` argument, or a repo
# with no published Release — callers treat empty as "skip", same as the
# other lookups here. Goes through ``github_api_get`` so the call is
# authenticated whenever ``GITHUB_TOKEN`` is set (see that helper for why the
# anonymous bucket is not enough on a shared runner).
get_latest_github_release_tag() {
  local owner_repo="$1"
  [ -n "$owner_repo" ] || return 0
  # Reject anything that isn't exactly ``owner/repo`` (mirrors the guard in
  # get_latest_precommit_hook_release) so a stray URL or path can't 404.
  case "$owner_repo" in
    */*/*) return 0 ;;
    */*) ;;
    *) return 0 ;;
  esac
  github_api_get "https://api.github.com/repos/${owner_repo}/releases/latest" \
    | jq -r '.tag_name // empty' 2>/dev/null
}

# extract_workflow_env_pin <VAR_NAME> [workflows_dir]
#
# Prints the unique value(s) of a ``<VAR_NAME>: "<value>"`` env assignment
# found across the workflow YAML under <workflows_dir> (default
# ``.github/workflows``). Used by the CI-tooling drift check to read the
# pinned ``KUBECONFORM_VERSION`` / ``CALICO_VERSION`` / ``METRICS_SERVER_VERSION`` the
# workflows install their own tooling from — pins Dependabot doesn't watch
# (they're plain env strings, not ``uses:`` refs or Dockerfile ``FROM``
# lines).
#
# Prints one value per line, de-duplicated and sorted. More than one line
# means the same tool is pinned to *different* values across files — a
# lockstep-drift bug the Version Consistency section reports. Empty output
# when the dir is absent or the var is unset anywhere.
extract_workflow_env_pin() {
  local var="$1"
  local dir="${2:-.github/workflows}"
  [ -n "$var" ] || return 0
  [ -d "$dir" ] || return 0
  grep -rhoE "^[[:space:]]*${var}:[[:space:]]*\"?[A-Za-z0-9._+-]+\"?" "$dir" 2>/dev/null \
    | sed -E "s/^[[:space:]]*${var}:[[:space:]]*//" \
    | tr -d '"' \
    | sort -u
}

# extract_crossplane_function_packages <manifest> <function-name>
#
# Prints every Crossplane package reference (``spec.package``) in <manifest>
# whose repository is ``<registry>/<org>/<function-name>``, exactly as written,
# one per line, de-duplicated and sorted. post-helm-crossplane.yaml pins
# function-go-templating as ``<repo>:<tag>@sha256:<index digest>``. The
# reference is an xpkg OCI package, not a container ``image:``, so neither the
# manifest image sweep nor Dependabot sees it. The manifest is parsed as YAML,
# not grepped, because the digest-pinned reference is too long for the
# ``package:`` line and sits on the next one. GCO's ``{{TOKEN}}`` placeholders
# are neutralised first, so an unrendered template still parses. Empty output
# when the manifest is absent or unparseable, the name is blank, or no such
# package is named.
extract_crossplane_function_packages() {
  local manifest="$1" name="$2"
  [ -n "$name" ] || return 0
  [ -f "$manifest" ] || return 0
  python3 -c "
import re, sys, yaml
try:
    with open(sys.argv[1], encoding='utf-8') as f:
        text = re.sub(r'\{\{[A-Za-z0-9_]+\}\}', 'placeholder', f.read())
    documents = list(yaml.safe_load_all(text))
except Exception:
    sys.exit(0)
found = set()
for document in documents:
    spec = document.get('spec') if isinstance(document, dict) else None
    package = spec.get('package') if isinstance(spec, dict) else None
    if not isinstance(package, str):
        continue
    last = package.strip().split('@', 1)[0].rsplit('/', 1)[-1]
    if last.split(':', 1)[0] == sys.argv[2]:
        found.add(package.strip())
for package in sorted(found):
    print(package)
" "$manifest" "$name" 2>/dev/null
}

# extract_crossplane_function_pin <manifest> <function-name>
#
# Prints the release tag of every package reference
# extract_crossplane_function_packages finds, one per line, de-duplicated and
# sorted. The ``@sha256:`` digest is dropped, and a digest-only reference has
# no tag, so it prints nothing. More than one line means two tags drifted
# apart. Empty output under the same conditions as the package extractor.
extract_crossplane_function_pin() {
  extract_crossplane_function_packages "$1" "$2" \
    | sed -nE 's/@sha256:[0-9a-f]{64}$//; s#^.*/[^/:@]+:([A-Za-z0-9._+-]+)$#\1#p' \
    | sort -u
}

# extract_install_trivy_pin [action_yml]
#
# Prints the Trivy version pinned as the ``version`` input default of the
# install-trivy composite action — the one place the Trivy pin lives, now
# that security.yml and cve-scan.yml carry no copies of their own. Empty
# output when the file, the input, or the default is absent.
extract_install_trivy_pin() {
  local file="${1:-.github/actions/install-trivy/action.yml}"
  [ -f "$file" ] || return 0
  python3 -c "
import sys, yaml
try:
    with open(sys.argv[1]) as f:
        data = yaml.safe_load(f)
except Exception:
    sys.exit(0)
value = ((((data or {}).get('inputs') or {}).get('version') or {}).get('default') or '')
if value:
    print(value)
" "$file" 2>/dev/null
}

# extract_kind_pins [workflow_file]
#
# Prints the kind pins configured on the ``helm/kind-action`` step:
#   kind|<version>        e.g. kind|v0.32.0        (the kind binary)
#   kind-node|<image ref> e.g. kind-node|kindest/node:v1.37.0@sha256:<64 hex>
#
# The node image is passed through exactly as written. The committed pin is
# tag AND digest (the form kind's release notes publish); callers split it
# with split_pinned_image_ref and treat a tag-only value as a finding.
#
# These live in the action's ``with:`` block, not a top-level ``image:`` or
# a Dockerfile ``FROM``, so neither the workflow image sweep nor Dependabot's
# docker ecosystem sees them. The caller checks the kind binary against
# kubernetes-sigs/kind releases, the node image's tag against its own
# registry tags within the pinned K8s minor, and its digest against what the
# tag currently resolves to.
#
# Empty output if the file or the kind-action step is absent.
extract_kind_pins() {
  local file="${1:-.github/workflows/integration-tests.yml}"
  [ -f "$file" ] || return 0
  python3 -c "
import re, sys, yaml
try:
    with open(sys.argv[1]) as f:
        data = yaml.safe_load(f)
except Exception:
    sys.exit(0)

# The kind-action steps reference the single workflow-level declarations as
# \${{ env.KIND_VERSION }} / \${{ env.KIND_NODE_IMAGE }}; resolve those here
# so callers keep seeing concrete values. Literal with: values (the
# pre-hoist shape) still pass through unchanged. An env reference that does
# not resolve prints nothing — the caller's presence checks report the pin
# as missing rather than passing a template string to a release lookup.
workflow_env = {
    str(k): str(v) for k, v in ((data or {}).get('env') or {}).items()
}
_REF = re.compile(r'^\\\$\\{\\{\\s*env\\.([A-Za-z_][A-Za-z0-9_]*)\\s*\\}\\}\$')

def resolve(value, job_env):
    value = str(value or '')
    match = _REF.match(value.strip())
    if not match:
        return value
    name = match.group(1)
    if name in job_env:
        return str(job_env[name])
    return workflow_env.get(name, '')

seen = []
for job in (data or {}).get('jobs', {}).values():
    job_env = {str(k): str(v) for k, v in ((job or {}).get('env') or {}).items()}
    for step in (job or {}).get('steps', []) or []:
        uses = (step or {}).get('uses', '') or ''
        if uses.startswith('helm/kind-action'):
            with_ = (step or {}).get('with', {}) or {}
            ver = resolve(with_.get('version', ''), job_env)
            node = resolve(with_.get('node_image', ''), job_env)
            if ver and ('kind', ver) not in seen:
                seen.append(('kind', ver))
            if node and ('kind-node', node) not in seen:
                seen.append(('kind-node', node))
# De-duplicated: multiple kind-action steps (cluster-e2e + examples-smoke)
# resolving to the SAME versions print once. A key appearing twice therefore
# always means the steps drifted apart — the caller's consistency check
# reports exactly that.
for key, value in seen:
    print(f'{key}|{value}')
" "$file" 2>/dev/null
}

# extract_ruff_pins [pyproject] [precommit] [lint_workflow]
#
# Prints the ruff version pinned in each place the project keeps it, one
# ``source|version`` per line (version normalised without a leading ``v``):
# Example output shape (the values differ when local pins drift):
#   pyproject|1.2.3      ruff==X in [project.optional-dependencies]
#   precommit|1.2.4      astral-sh/ruff-pre-commit rev in .pre-commit-config.yaml
#   lint-action|1.2.3    astral-sh/ruff-action version input in lint.yml
#
# Ruff is pinned in three spots that must move together (developer install,
# the pre-commit hook, and the prebuilt-binary CI lint job). The base Python
# deps check already flags ruff drift vs PyPI, but nothing catches the three
# local pins silently disagreeing — which is exactly what the Version
# Consistency section reports.
extract_ruff_pins() {
  local pyproject="${1:-pyproject.toml}"
  local precommit="${2:-.pre-commit-config.yaml}"
  local lintwf="${3:-.github/workflows/lint.yml}"
  python3 -c "
import re, sys
pyproject, precommit, lintwf = sys.argv[1], sys.argv[2], sys.argv[3]

def norm(v):
    return v.lstrip('v').strip()

# pyproject: first ruff==X.Y.Z anywhere (the lint + diagrams extras pin the
# same value; report it once).
try:
    with open(pyproject) as f:
        m = re.search(r'ruff==([0-9.]+)', f.read())
    if m:
        print(f'pyproject|{norm(m.group(1))}')
except OSError:
    pass

# pre-commit: rev of the astral-sh/ruff-pre-commit repo block.
try:
    import yaml
    with open(precommit) as f:
        data = yaml.safe_load(f)
    for entry in (data or {}).get('repos', []) or []:
        if 'astral-sh/ruff-pre-commit' in ((entry or {}).get('repo', '') or ''):
            rev = (entry or {}).get('rev', '')
            if rev:
                print(f'precommit|{norm(rev)}')
            break
except Exception:
    pass

# lint workflow: version input on the first astral-sh/ruff-action step (the
# two steps pin the same value). Parse the YAML rather than regex the raw
# text so a nearby ``python-version:`` can't be mistaken for the action's
# own ``version:`` input.
try:
    import yaml
    with open(lintwf) as f:
        wf = yaml.safe_load(f)
    found = ''
    for job in (wf or {}).get('jobs', {}).values():
        for step in (job or {}).get('steps', []) or []:
            uses = (step or {}).get('uses', '') or ''
            if uses.startswith('astral-sh/ruff-action'):
                found = str(((step or {}).get('with', {}) or {}).get('version', '') or '')
                if found:
                    break
        if found:
            break
    if found:
        print(f'lint-action|{norm(found)}')
except Exception:
    pass
" "$pyproject" "$precommit" "$lintwf" 2>/dev/null
}

# extract_python_version_pins [workflows_dir]
#
# Prints one line per ``python-version: "X.Y"`` occurrence across the
# workflow YAML (value only, e.g. ``3.14``). The caller collapses these to
# unique values: more than one distinct value, or a value that disagrees
# with the project's canonical Python (derived from LAMBDA_PYTHON_RUNTIME),
# means the CI matrix drifted from the runtime the Lambdas actually ship on.
extract_python_version_pins() {
  local dir="${1:-.github/workflows}"
  local version_file="${2:-.python-version}"
  [ -d "$dir" ] || return 0
  # The CI Python lives once, in .python-version (every setup-python step
  # uses python-version-file). Emit that single pin, PLUS any literal
  # python-version: leftovers in the workflows — a stray literal is
  # exactly the drift the consistency check should surface.
  if [ -f "$version_file" ]; then
    grep -oE "^[0-9]+\.[0-9]+" "$version_file" | head -1
  fi
  grep -rhoE "python-version:[[:space:]]*\"?[0-9]+\.[0-9]+\"?" "$dir" 2>/dev/null \
    | sed -E "s/python-version:[[:space:]]*//" \
    | tr -d '"'
}

# list_npm_package_dirs [root]
#
# Prints every repository-owned npm package directory. Generated, vendored,
# virtual-environment, and CDK assembly trees are excluded so a copied
# ``package.json`` never becomes a false dependency surface.
list_npm_package_dirs() {
  local root="${1:-.}"
  python3 -c "
from pathlib import Path
import sys

root = Path(sys.argv[1]).resolve()
excluded = {
    '.git', '.kiro', '.mypy_cache', '.pytest_cache', '.ruff_cache',
    'build', 'cdk.out', 'dist', 'node_modules', '__pycache__',
}

def owned(path):
    parts = path.relative_to(root).parts[:-1]
    return not any(
        part in excluded or part.startswith('.venv') or part.endswith('-build')
        for part in parts
    )

for manifest in sorted(root.rglob('package.json')):
    if not owned(manifest):
        continue
    relative = manifest.parent.relative_to(root)
    print('.' if relative == Path('.') else relative.as_posix())
" "$root" 2>/dev/null
}

# check_npm_package_management [root] [dependabot_config]
#
# Emits ``package.json|problem`` for every repository-owned npm graph that is
# not fully reproducible and managed. A graph must have a package-lock.json,
# an exact npm packageManager pin, exact direct dependency pins, and a matching
# Dependabot npm directory entry. The all-package npm-audit CI job treats any
# output as a hard failure; the monthly scan also reports it as consistency
# drift.
check_npm_package_management() {
  local root="${1:-.}"
  local dependabot="${2:-.github/dependabot.yml}"
  python3 -c "
import json, re, sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
dependabot_path = Path(sys.argv[2])
if not dependabot_path.is_absolute():
    dependabot_path = root / dependabot_path
excluded = {
    '.git', '.kiro', '.mypy_cache', '.pytest_cache', '.ruff_cache',
    'build', 'cdk.out', 'dist', 'node_modules', '__pycache__',
}
exact_version = re.compile(r'^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$')

def owned(path):
    parts = path.relative_to(root).parts[:-1]
    return not any(
        part in excluded or part.startswith('.venv') or part.endswith('-build')
        for part in parts
    )

dependabot_dirs = set()
try:
    text = dependabot_path.read_text(encoding='utf-8')
except OSError:
    text = ''
for block in re.split(r'(?m)(?=^\s*-\s+package-ecosystem:)', text):
    if not re.search(r'(?m)^\s*-\s+package-ecosystem:\s*[\"\']?npm[\"\']?\s*$', block):
        continue
    match = re.search(r'(?m)^\s+directory:\s*[\"\']?([^\"\'\s]+)', block)
    if match:
        dependabot_dirs.add('/' + match.group(1).strip('/'))

for manifest in sorted(root.rglob('package.json')):
    if not owned(manifest):
        continue
    rel_manifest = manifest.relative_to(root).as_posix()
    rel_dir = manifest.parent.relative_to(root)
    dependabot_dir = '/' if rel_dir == Path('.') else '/' + rel_dir.as_posix()
    try:
        package = json.loads(manifest.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        print(f'{rel_manifest}|invalid JSON: {exc}')
        continue
    if not manifest.with_name('package-lock.json').is_file():
        print(f'{rel_manifest}|missing package-lock.json')
    manager = package.get('packageManager', '')
    if not re.fullmatch(r'npm@\d+\.\d+\.\d+', manager):
        print(f'{rel_manifest}|packageManager must be an exact npm@X.Y.Z pin')
    for section in ('dependencies', 'devDependencies', 'optionalDependencies'):
        for name, version in (package.get(section) or {}).items():
            if not isinstance(version, str) or not exact_version.fullmatch(version):
                print(f'{rel_manifest}|{section}.{name} must use an exact version pin')
    if dependabot_dir not in dependabot_dirs:
        print(f'{rel_manifest}|missing Dependabot npm entry for {dependabot_dir}')
" "$root" "$dependabot" 2>/dev/null
}

# extract_node_major_pins [root] [constants] [nvmrc] [dockerfile]
#
# Emits ``source|major`` for every place that intentionally mirrors the
# repository Node major: the Lambda runtime constant, .nvmrc, every owned npm
# graph's engine, and Dockerfile.dev. The driver reports missing sources and
# disagreement; the CDK enum check separately detects a newer Lambda runtime.
extract_node_major_pins() {
  local root="${1:-.}"
  local constants="${2:-gco/stacks/constants.py}"
  local nvmrc="${3:-.nvmrc}"
  local dockerfile="${4:-Dockerfile.dev}"
  python3 -c "
import json, re, sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
excluded = {
    '.git', '.kiro', '.mypy_cache', '.pytest_cache', '.ruff_cache',
    'build', 'cdk.out', 'dist', 'node_modules', '__pycache__',
}

def resolve(path):
    candidate = Path(path)
    return candidate if candidate.is_absolute() else root / candidate

def emit(source, value):
    match = re.search(r'\d+', str(value))
    if match:
        print(f'{source}|{int(match.group())}')

def owned(path):
    parts = path.relative_to(root).parts[:-1]
    return not any(
        part in excluded or part.startswith('.venv') or part.endswith('-build')
        for part in parts
    )

try:
    text = resolve(sys.argv[2]).read_text(encoding='utf-8')
    match = re.search(r'^LAMBDA_NODEJS_RUNTIME\s*=\s*\"NODEJS_(\d+)_X\"', text, re.MULTILINE)
    if match:
        emit('gco/stacks/constants.py', match.group(1))
except OSError:
    pass
try:
    emit('.nvmrc', resolve(sys.argv[3]).read_text(encoding='utf-8').strip())
except OSError:
    pass
try:
    text = resolve(sys.argv[4]).read_text(encoding='utf-8')
    # NODE_VERSION pins the exact release (e.g. ``v24.18.0``); emit()
    # reduces it to the leading major for the cross-source comparison.
    match = re.search(r'^\s*ARG\s+NODE_VERSION=(v?\d+(?:\.\d+)*)\s*$', text, re.MULTILINE)
    if match:
        emit('Dockerfile.dev', match.group(1))
except OSError:
    pass
for manifest in sorted(root.rglob('package.json')):
    if not owned(manifest):
        continue
    try:
        package = json.loads(manifest.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        continue
    emit(manifest.relative_to(root).as_posix(), (package.get('engines') or {}).get('node', ''))
" "$root" "$constants" "$nvmrc" "$dockerfile" 2>/dev/null
}

# extract_npm_version_pins [root] [dockerfile]
#
# Emits every package.json packageManager npm version plus Dockerfile.dev's
# NPM_VERSION so Dependabot/tooling updates cannot leave contributor and CI
# npm versions disagreeing.
extract_npm_version_pins() {
  local root="${1:-.}"
  local dockerfile="${2:-Dockerfile.dev}"
  python3 -c "
import json, re, sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
excluded = {
    '.git', '.kiro', '.mypy_cache', '.pytest_cache', '.ruff_cache',
    'build', 'cdk.out', 'dist', 'node_modules', '__pycache__',
}

def owned(path):
    parts = path.relative_to(root).parts[:-1]
    return not any(
        part in excluded or part.startswith('.venv') or part.endswith('-build')
        for part in parts
    )

for manifest in sorted(root.rglob('package.json')):
    if not owned(manifest):
        continue
    try:
        package = json.loads(manifest.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        continue
    match = re.fullmatch(r'npm@(\d+\.\d+\.\d+)', package.get('packageManager', ''))
    if match:
        print(f'{manifest.relative_to(root).as_posix()}|{match.group(1)}')
docker = Path(sys.argv[2])
if not docker.is_absolute():
    docker = root / docker
try:
    text = docker.read_text(encoding='utf-8')
    match = re.search(r'^\s*ARG\s+NPM_VERSION=(\d+\.\d+\.\d+)\s*$', text, re.MULTILINE)
    if match:
        print(f'Dockerfile.dev|{match.group(1)}')
except OSError:
    pass
" "$root" "$dockerfile" 2>/dev/null
}

# extract_cdk_cli_pins [root] [dockerfile]
#
# Emits the root tooling graph's aws-cdk version and Dockerfile.dev's global
# CDK CLI pin. Both execution paths must synthesize with the same CLI release.
extract_cdk_cli_pins() {
  local root="${1:-.}"
  local dockerfile="${2:-Dockerfile.dev}"
  python3 -c "
import json, re, sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
try:
    package = json.loads((root / 'package.json').read_text(encoding='utf-8'))
    version = (package.get('devDependencies') or {}).get('aws-cdk', '')
    if re.fullmatch(r'\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?', version):
        print(f'package.json|{version}')
except (OSError, json.JSONDecodeError):
    pass
docker = Path(sys.argv[2])
if not docker.is_absolute():
    docker = root / docker
try:
    text = docker.read_text(encoding='utf-8')
    match = re.search(r'^\s*ARG\s+CDK_VERSION=(\S+)\s*$', text, re.MULTILINE)
    if match:
        print(f'Dockerfile.dev|{match.group(1)}')
except OSError:
    pass
" "$root" "$dockerfile" 2>/dev/null
}

# parse_suppression_expiries <file>
#
# Prints ``ID|YYYY-MM-DD`` for every dated suppression entry in a
# ``.trivyignore`` / ``.pip-audit-ignore`` / ``.npm-audit-ignore`` file (any
# non-comment line carrying an ``exp:YYYY-MM-DD`` marker). For the
# whitespace-delimited trivy/pip format the ID is the first token; for the
# npm-audit pipe format (``package-dir|package|advisory|node-path|exp:…``)
# the ID is the advisory field, so the report names the GHSA rather than the
# whole entry line. The caller computes days-to-expiry and surfaces entries
# expiring soon so they get renewed *before* the CI expiry validator hard-
# fails a PR — the report is the early warning, the validator is the gate.
#
# Empty output when the file is absent or has no dated entries.
parse_suppression_expiries() {
  local file="$1"
  [ -f "$file" ] || return 0
  python3 -c "
import re, sys
with open(sys.argv[1]) as f:
    for line in f:
        s = line.strip()
        if not s or s.startswith('#'):
            continue
        m = re.search(r'exp:(\d{4}-\d{2}-\d{2})', s)
        if not m:
            continue
        fields = s.split('|')
        if len(fields) == 5:
            # .npm-audit-ignore pipe format — the advisory is field 3.
            ident = fields[2]
        else:
            ident = s.split()[0]
        print(f'{ident}|{m.group(1)}')
" "$file" 2>/dev/null
}

# extract_helm_installer_pins [dockerfile]
#
# Prints the tool versions hardcoded in the helm-installer Lambda's
# Dockerfile RUN lines:
#   HELM_VERSION|vX.Y.Z     from the get.helm.sh download URL
#   KUBECTL_VERSION|vX.Y.Z  from the dl.k8s.io download URL
#
# These pins are RUN-line URL literals — not ARGs, ``FROM`` lines, or
# workflow env — so Dependabot, the Dockerfile.dev ARG sweep, and the
# workflow-env consistency check were all blind to them. The consistency
# section compares them against the HELM_VERSION / KUBECTL_VERSION workflow
# env pins (and Dockerfile.dev's KUBECTL_VERSION ARG) so the Lambda image,
# the CI installs, and the dev container can't silently disagree about
# which helm/kubectl they ship.
#
# Empty output when the file is absent or the URLs aren't found — callers
# treat that as "skip", matching every other extractor here.
extract_helm_installer_pins() {
  local file="${1:-lambda/helm-installer/Dockerfile}"
  [ -f "$file" ] || return 0
  python3 -c "
import re, sys
with open(sys.argv[1]) as f:
    text = f.read()
# Versions from the download URLs; checksums from the sha256sum trust
# anchor bound to each download's output path. These four lines are the
# single Helm/kubectl source the CI jobs load into GITHUB_ENV — the
# workflows deliberately carry no literal copies of their own.
m = re.search(r'get\.helm\.sh/helm-(v\d+\.\d+\.\d+)-', text)
if m:
    print(f'HELM_VERSION|{m.group(1)}')
m = re.search(r'([0-9a-f]{64})\s+/tmp/helm\.tar\.gz', text)
if m:
    print(f'HELM_SHA256|{m.group(1)}')
m = re.search(r'dl\.k8s\.io/release/(v\d+\.\d+\.\d+)/', text)
if m:
    print(f'KUBECTL_VERSION|{m.group(1)}')
m = re.search(r'([0-9a-f]{64})\s+/tmp/kubectl', text)
if m:
    print(f'KUBECTL_SHA256|{m.group(1)}')
" "$file" 2>/dev/null
}

# extract_kubernetes_client_pin [pyproject_path]
#
# Prints the version of the exact ``kubernetes==X.Y.Z`` pin in
# ``[project.dependencies]`` of pyproject.toml (``X.Y.Z``), or nothing when
# the file is missing, unparseable, or carries no exact pin. Callers treat
# empty output as "skip", matching the other extractors here.
#
# kubernetes-client/python numbers its major after the Kubernetes minor it
# was generated from, so the Version Consistency section compares this major
# with cdk.json's ``kubernetes_version`` minor (see check_kubernetes_client_skew).
extract_kubernetes_client_pin() {
  local pyproject="${1:-pyproject.toml}"
  [ -f "$pyproject" ] || return 0
  python3 -c "
import re, sys, tomllib
try:
    with open(sys.argv[1], 'rb') as f:
        data = tomllib.load(f)
except Exception:
    sys.exit(0)
for spec in (data.get('project', {}) or {}).get('dependencies', []) or []:
    m = re.fullmatch(r'kubernetes==(\d+\.\d+\.\d+)', str(spec).strip())
    if m:
        print(m.group(1))
        break
" "$pyproject" 2>/dev/null
}

# check_kubernetes_client_skew <client-version> <k8s-version>
#
# Applies the client/server rule the PR-time guard
# (tests/test_integration.py::TestDependencyVersionConsistency::
# test_kubernetes_python_client_matches_eks_version) enforces: the client's
# major must equal the cluster minor, or trail it by exactly one. Trailing
# by one is allowed because upstream publishes the new client weeks after
# the Kubernetes release; this check is the monthly reminder that the one
# allowed minor of lag is being used, so the report nags until the client is
# bumped. Prints one ``problem`` line when the client trails the cluster
# (for a 37.x client on EKS 1.38: ``kubernetes==37.0.1 is one minor behind
# EKS 1.38; pin kubernetes==38.x once a stable release is on PyPI``);
# prints nothing when they agree. A client *ahead* of the
# cluster, or two or more minors behind, is also reported — the PR-time
# guard rejects both, so seeing either here means the guard was bypassed.
# Empty input prints nothing (the caller already skipped).
check_kubernetes_client_skew() {
  local client="$1" k8s="$2"
  [ -n "$client" ] && [ -n "$k8s" ] || return 0
  local client_major k8s_minor
  client_major="${client%%.*}"
  k8s_minor="${k8s#*.}"
  k8s_minor="${k8s_minor%%.*}"
  [[ "$client_major" =~ ^[0-9]+$ && "$k8s_minor" =~ ^[0-9]+$ ]] || return 0
  if [ "$client_major" -eq "$k8s_minor" ]; then
    return 0
  elif [ "$client_major" -eq $((k8s_minor - 1)) ]; then
    echo "kubernetes==${client} is one minor behind EKS ${k8s}; pin kubernetes==${k8s_minor}.x once a stable release is on PyPI"
  elif [ "$client_major" -gt "$k8s_minor" ]; then
    echo "kubernetes==${client} is ahead of EKS ${k8s}; the client must not lead the cluster"
  else
    echo "kubernetes==${client} is $((k8s_minor - client_major)) minors behind EKS ${k8s}; outside the one-minor skew the guard test allows"
  fi
}

# ---------------------------------------------------------------------------
# Machine-readable findings
#
# The Markdown report is for people. Anything that acts on the findings (a
# script, an agent session, ``gco deps scan -o json``) must not parse prose,
# so every surface is also recorded as JSON: the rows the Markdown tables
# render, keyed by column name, plus the surface's urgency and skip reason.
# The scan emits facts only; which findings to act on is the consumer's
# policy.
# ---------------------------------------------------------------------------

#: Schema identifier written into every findings document. Bump the suffix
#: when a field changes meaning, so a consumer can refuse a shape it does not
#: know.
FINDINGS_SCHEMA="gco.dependency-scan.findings/1"

#: Markers around the findings JSON embedded in the Markdown report, so a
#: consumer can lift it out of the rolling issue body without parsing the
#: rest. Both lines are HTML comments and render as nothing.
FINDINGS_BEGIN_MARKER="<!-- gco-deps-findings:begin -->"
FINDINGS_END_MARKER="<!-- gco-deps-findings:end -->"

#: An issue body is capped at 65,536 characters. The report itself runs to
#: about 15,000, so a findings document above this size is left to the
#: workflow artifact and the report says so instead of risking a failed
#: ``gh issue edit``.
FINDINGS_EMBED_MAX_BYTES="${FINDINGS_EMBED_MAX_BYTES:-40000}"

# findings_rows <keys> <results-file>
#
# Turns a pipe-delimited results file into a JSON array of objects. <keys>
# names the columns, pipe-separated, in the order the scan writes them
# (``image|current|latest``). A row with more cells than keys keeps the
# overflow in its last field, joined back with ``|``; a row with fewer
# cells fills the missing fields with "". An empty or missing file is ``[]``.
findings_rows() {
  local keys="$1" file="${2:-}"
  if [ -z "$file" ] || [ ! -s "$file" ]; then
    echo "[]"
    return
  fi
  jq -R -s --arg keys "$keys" '
    ($keys | split("|")) as $cols
    | ($cols | length) as $n
    | split("\n")
    | map(select(length > 0))
    | map(
        split("|") as $cells
        | ($cells[0:($n - 1)] + [($cells[($n - 1):] | join("|"))]) as $fitted
        | [range(0; $n)] | map({key: $cols[.], value: ($fitted[.] // "")}) | from_entries
      )' "$file"
}

# findings_surface <title> <urgency> <count> <skip-reason> <keys> [results-file]
#
# Appends one surface record to the file named by ``FINDINGS_SURFACES``:
# the Markdown section title, the urgency the summary table shows, the row
# count, the skip reason (null when the surface ran) and the rows as
# objects. Surfaces whose findings are not rows (the Python packages' JSON,
# the accelerator catalog's Markdown) append their own record with
# ``findings_surface_json``.
findings_surface() {
  local title="$1" urgency="$2" count="$3" skip="$4" keys="$5" file="${6:-}"
  local rows
  rows="$(findings_rows "$keys" "$file")"
  findings_surface_json "$title" "$urgency" "$count" "$skip" "$rows"
}

# findings_surface_json <title> <urgency> <count> <skip-reason> <findings-json> [extra-json]
#
# The general form of ``findings_surface``: <findings-json> is the ready
# JSON array of findings and the optional <extra-json> object is merged
# into the record (the accelerator surface carries its reports this way).
findings_surface_json() {
  local title="$1" urgency="$2" count="$3" skip="$4" rows="$5" extra="${6:-{\}}"
  jq -cn --arg title "$title" --arg urgency "$urgency" --argjson count "$count" \
    --arg skip "$skip" --argjson rows "$rows" --argjson extra "$extra" '
    {surface: $title, urgency: $urgency, count: $count,
     skipped: (if $skip == "" then null else $skip end), findings: $rows} + $extra' \
    >> "$FINDINGS_SURFACES"
}

# write_findings_document <output-file> <scan-complete> <has-drift> <incomplete-reasons-file>
#
# Assembles the findings document from the surface records accumulated in
# ``FINDINGS_SURFACES`` and writes it to <output-file>. Fails when a record
# is not valid JSON, so a broken emitter can never publish a half document.
write_findings_document() {
  local output="$1" complete="$2" drift="$3" reasons_file="$4"
  local reasons='[]'
  if [ -s "$reasons_file" ]; then
    reasons="$(sort -u "$reasons_file" | jq -R -s 'split("\n") | map(select(length > 0))')"
  fi
  jq -s --arg schema "$FINDINGS_SCHEMA" \
    --arg generated "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" \
    --argjson complete "$complete" --argjson drift "$drift" --argjson reasons "$reasons" '
    {schema: $schema, generated_at: $generated, scan_complete: $complete, has_drift: $drift,
     incomplete_reasons: $reasons, surfaces: .}' "$FINDINGS_SURFACES" > "$output"
}

# emit_findings_embed <findings-file>
#
# Prints the Markdown that carries the findings document inside the report:
# a collapsed block between the two markers, or a pointer at the workflow
# artifact when the document is too large to embed.
emit_findings_embed() {
  local file="$1" size
  size="$(wc -c < "$file" | tr -d ' ')"
  echo "<details>"
  echo "<summary>Machine-readable findings (the same report as JSON)</summary>"
  echo ""
  if [ "$size" -gt "$FINDINGS_EMBED_MAX_BYTES" ]; then
    echo "_The findings document (${size} bytes) is too large to embed here; download the"
    echo "\`dependency-scan-findings\` artifact of the workflow run, or run \`gco deps scan\`._"
  else
    echo "$FINDINGS_BEGIN_MARKER"
    echo '```json'
    cat "$file"
    echo '```'
    echo "$FINDINGS_END_MARKER"
  fi
  echo ""
  echo "</details>"
}

# dependency_scan_is_complete <incomplete-reasons-file> [skip-reason ...]
#
# Returns success only when the durable incomplete-reason channel exists and
# is empty and every section-specific skip reason is empty. The driver uses
# this single predicate for its ``scan_complete`` output, so a failed lookup,
# parser, or explicit skip can never close the rolling dependency issue.
dependency_scan_is_complete() {
  local incomplete_reasons_file="$1"
  shift

  [ -f "$incomplete_reasons_file" ] || return 1
  [ ! -s "$incomplete_reasons_file" ] || return 1

  local skip_reason
  for skip_reason in "$@"; do
    [ -z "$skip_reason" ] || return 1
  done
}

# check_lockfile_freshness [pyproject] [lockfile]
#
# Prints ``normalised-name[;marker]|expected-version|locked-version`` for each
# exact direct dependency whose compiled lock entry is missing or has a
# different version. ``locked-version`` is ``<missing>`` when no matching
# name-and-marker entry exists. Both base and optional dependency groups are
# checked; self-referential ``gco-cli`` extras are intentionally excluded.
#
# Whitespace around ``==`` and marker operators is insignificant. Marker text
# remains part of the comparison identity so mutually exclusive platform pins
# can carry different exact versions without being treated as conflicts.
# A dependency may also be a bare name (extras and a marker allowed) when
# another entry with the same name and marker pins it: pyproject.toml writes
# each version once, so most groups name a package and leave the version to
# its one pin (see the comment at the top of [project.optional-dependencies]).
# Returns nonzero for missing/malformed input, a dependency that is neither an
# exact pin nor a bare name pinned elsewhere, conflicting pins with the same
# marker, or unparseable lock records.
check_lockfile_freshness() {
  local pyproject="${1:-pyproject.toml}"
  local lockfile="${2:-requirements-lock.txt}"
  python3 -c "
import re, sys, tomllib

pyproject, lockfile = sys.argv[1], sys.argv[2]

def fail(message):
    print(f'lockfile freshness error: {message}', file=sys.stderr)
    raise SystemExit(2)

try:
    with open(pyproject, 'rb') as handle:
        data = tomllib.load(handle)
except (OSError, tomllib.TOMLDecodeError) as exc:
    fail(f'cannot read {pyproject}: {exc}')

project = data.get('project')
if not isinstance(project, dict):
    fail(f'{pyproject} has no valid [project] table')
base_dependencies = project.get('dependencies', [])
optional_dependencies = project.get('optional-dependencies', {})
if not isinstance(base_dependencies, list) or not isinstance(optional_dependencies, dict):
    fail(f'{pyproject} dependency tables have invalid types')

def norm(name):
    return re.sub(r'[-_.]+', '-', name).lower()

def canonical_marker(marker, source):
    marker = (marker or '').strip()
    if not marker:
        return ''
    if '|' in marker:
        fail(f'{source} marker contains an unsupported pipe character')
    result = []
    quote = None
    escaped = False
    for character in marker:
        if quote is not None:
            result.append(character)
            if escaped:
                escaped = False
            elif character == '\\\\':
                escaped = True
            elif character == quote:
                # PEP 508 treats single- and double-quoted marker values as
                # equivalent. Emit one quote style for identity comparison.
                result[-1] = '\"'
                quote = None
        elif character in ('\"', \"'\"):
            quote = character
            result.append('\"')
        elif not character.isspace():
            result.append(character)
    if quote is not None:
        fail(f'{source} marker has an unterminated quoted value')
    return ''.join(result)

exact_requirement = re.compile(
    r'\\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\\s*'
    r'(?:\\[\\s*[A-Za-z0-9._-]+(?:\\s*,\\s*[A-Za-z0-9._-]+)*\\s*\\])?\\s*'
    r'==\\s*(?P<version>[^\\s;]+)\\s*'
    r'(?:;\\s*(?P<marker>.+?))?\\s*'
)
bare_requirement = re.compile(
    r'\\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\\s*'
    r'(?:\\[\\s*[A-Za-z0-9._-]+(?:\\s*,\\s*[A-Za-z0-9._-]+)*\\s*\\])?\\s*'
    r'(?:;\\s*(?P<marker>.+?))?\\s*'
)
# A concrete PEP-440-shaped literal may carry an epoch, pre/post/dev suffix,
# or local version, but never a wildcard, another comparator, or a comma-
# separated clause. This deliberately rejects ``===`` arbitrary equality.
concrete_version = re.compile(r'v?(?:[0-9]+!)?[0-9]+[A-Za-z0-9._+-]*')

def display_identity(identity):
    return identity[0] + (f';{identity[1]}' if identity[1] else '')

def parse_exact(spec, source, allow_bare=False):
    if not isinstance(spec, str):
        fail(f'{source} contains a non-string dependency')
    name_match = re.match(r'^\\s*([A-Za-z0-9][A-Za-z0-9._-]*)', spec)
    if not name_match:
        fail(f'{source} contains an invalid dependency: {spec!r}')
    name = norm(name_match.group(1))
    if name == 'gco-cli':
        return None
    match = exact_requirement.fullmatch(spec)
    if not match:
        bare = bare_requirement.fullmatch(spec) if allow_bare else None
        if bare is None:
            fail(f'{source} dependency is not an exact == pin: {spec!r}')
        # The version is the one another entry pins; checked once all are read.
        return (name, canonical_marker(bare.group('marker'), source)), None
    version = match.group('version')
    if not concrete_version.fullmatch(version):
        fail(f'{source} dependency is not a concrete exact == pin: {spec!r}')
    marker = canonical_marker(match.group('marker'), source)
    return (name, marker), version

def add_pin(pins, parsed, source, bare_names=None):
    if parsed is None:
        return
    identity, version = parsed
    if version is None:
        bare_names.setdefault(identity, source)
        return
    previous = pins.get(identity)
    if previous is not None and previous != version:
        fail(f'{display_identity(identity)} has conflicting pins in {source}: {previous} and {version}')
    pins[identity] = version

expected = {}
bare_names = {}
for dependency in base_dependencies:
    add_pin(
        expected,
        parse_exact(dependency, '[project].dependencies', allow_bare=True),
        '[project].dependencies',
        bare_names,
    )
for group, dependencies in optional_dependencies.items():
    if not isinstance(dependencies, list):
        fail(f'[project.optional-dependencies].{group} is not an array')
    source = f'[project.optional-dependencies].{group}'
    for dependency in dependencies:
        add_pin(expected, parse_exact(dependency, source, allow_bare=True), source, bare_names)
for identity, source in sorted(bare_names.items()):
    if identity not in expected:
        fail(f'{source} names {display_identity(identity)} without a version and nothing pins it')
if not expected:
    fail(f'{pyproject} contains no exact direct dependency pins')

locked = {}
try:
    with open(lockfile, encoding='utf-8') as handle:
        for line_number, raw_line in enumerate(handle, 1):
            candidate = raw_line.strip()
            if not candidate or candidate.startswith(('#', '-')):
                continue
            candidate = candidate.split(' #', 1)[0].rstrip()
            if candidate.endswith('\\\\'):
                candidate = candidate[:-1].rstrip()
            source = f'{lockfile}:{line_number}'
            add_pin(locked, parse_exact(candidate, source), source)
except OSError as exc:
    fail(f'cannot read {lockfile}: {exc}')
if not locked:
    fail(f'{lockfile} contains no pinned requirements')

for identity, expected_version in sorted(expected.items()):
    locked_version = locked.get(identity)
    if locked_version != expected_version:
        name, marker = identity
        display = name + (f';{marker}' if marker else '')
        print(f'{display}|{expected_version}|{locked_version or \"<missing>\"}')
" "$pyproject" "$lockfile"
}

# extract_security_epochs <dockerfile>
#
# Prints ``ARGNAME|YYYY-MM-DD`` for each build-time security-refresh epoch
# ARG in the given Dockerfile (``APT_SECURITY_EPOCH`` for the Debian service
# images / dev image, ``DNF_SECURITY_EPOCH`` for the AL2023 helm-installer
# Lambda). These dates are bumped by hand to bust the CI layer cache and pull
# freshly-published OS security patches; nothing else reminds anyone to move
# them, so the report flags an epoch older than the freshness window. Trivy's
# container scan is the backstop; this is the proactive nudge.
#
# Empty output when the file is absent or pins no epoch ARG.
extract_security_epochs() {
  local file="$1"
  [ -f "$file" ] || return 0
  python3 -c "
import re, sys
with open(sys.argv[1]) as f:
    for line in f:
        stripped = line.split('#', 1)[0]
        m = re.match(r'^\s*ARG\s+((?:APT|DNF)_SECURITY_EPOCH)=(\d{4}-\d{2}-\d{2})\s*$', stripped)
        if m:
            print(f'{m.group(1)}|{m.group(2)}')
" "$file" 2>/dev/null
}

# extract_claude_code_pin [autopilot_py]
#
# Prints the exact Claude Code release ``gco autopilot`` installs, read from
# the ``CLAUDE_CODE_VERSION`` constant in ``cli/autopilot.py``.
#
# Like the default images above, this pin lives outside any manifest, so
# neither Dependabot nor the npm-graph sweep sees it — autopilot installs
# Claude Code lazily via ``npm install -g`` rather than declaring it in any
# package.json. This extractor feeds the autopilot-pins drift check so a
# newer npm release is surfaced in the monthly report.
#
# The textual contract (a single-line, double-quoted assignment) is locked
# by tests/test_cli_autopilot.py, so this regex and the constant cannot
# silently drift apart. Prints nothing if the file or constant is absent —
# the caller treats an empty result as "skip".
extract_claude_code_pin() {
  local file="${1:-cli/autopilot.py}"
  [ -f "$file" ] || return 0
  python3 -c "
import re, sys
with open(sys.argv[1]) as f:
    text = f.read()
m = re.search(r'^CLAUDE_CODE_VERSION = \"([^\"]+)\"', text, re.MULTILINE)
if m:
    print(m.group(1))
" "$file" 2>/dev/null
}

# extract_codex_pin [autopilot_py]
#
# Prints the exact OpenAI Codex CLI release the Codex Autopilot engine installs,
# read from the scanner-stable ``CODEX_VERSION`` literal in cli/autopilot.py.
# Codex is another lazy global npm dependency, so it must flow through the same
# monthly registry-drift system as Claude Code rather than package.json.
extract_codex_pin() {
  local file="${1:-cli/autopilot.py}"
  [ -f "$file" ] || return 0
  python3 -c "
import re, sys
with open(sys.argv[1]) as f:
    text = f.read()
m = re.search(r'^CODEX_VERSION = \"([^\"]+)\"', text, re.MULTILINE)
if m:
    print(m.group(1))
" "$file" 2>/dev/null
}

# extract_opencode_pin [autopilot_py]
#
# Prints the exact OpenCode CLI release the OpenCode Autopilot engine
# installs, read from the scanner-stable ``OPENCODE_VERSION`` literal in
# cli/autopilot.py. OpenCode (npm ``opencode-ai``) is the third lazy global
# npm dependency, so it flows through the same monthly registry-drift
# system as Claude Code and Codex rather than package.json.
extract_opencode_pin() {
  local file="${1:-cli/autopilot.py}"
  [ -f "$file" ] || return 0
  python3 -c "
import re, sys
with open(sys.argv[1]) as f:
    text = f.read()
m = re.search(r'^OPENCODE_VERSION = \"([^\"]+)\"', text, re.MULTILINE)
if m:
    print(m.group(1))
" "$file" 2>/dev/null
}

# extract_companion_mcp_packages [autopilot_py]
#
# Prints one ``name|registry|package`` line per companion MCP server in the
# ``COMPANION_MCP_SERVERS`` registry of ``cli/autopilot.py`` — the servers
# ``gco autopilot`` wires into every session. ``registry`` is ``npm`` or
# ``pypi``.
#
# These packages are launch-time dependencies fetched by npx/uvx, so they
# appear in no lockfile and no manifest Dependabot watches. The autopilot
# liveness check uses this list to verify each package is still published
# (and not deprecated/yanked) on its registry — exactly the failure mode
# that got mcp-server-fetch and mcp-server-calculator pruned in 2026-08.
#
# Parses the ``name=`` / ``registry=`` / ``package=`` keywords inside each
# ``CompanionServer(`` block textually (no imports), so BATS can exercise it
# against fixtures; tests/test_cli_autopilot.py locks the source formatting.
# Prints nothing for a missing or unparseable file.
extract_companion_mcp_packages() {
  local file="${1:-cli/autopilot.py}"
  [ -f "$file" ] || return 0
  python3 -c "
import re, sys
with open(sys.argv[1]) as f:
    text = f.read()
pattern = re.compile(
    r'CompanionServer\(\s*name=\"([^\"]+)\",\s*registry=\"([^\"]+)\",\s*package=\"([^\"]+)\",'
)
for name, registry, package in pattern.findall(text):
    print(f'{name}|{registry}|{package}')
" "$file" 2>/dev/null
}

# get_registry_package_status <registry> <package>
#
# Resolves a package's publication status on its public registry and prints
# exactly one of:
#
#   ok|<latest-version>       published and healthy
#   missing|                  registry answers 404 — unpublished/renamed
#   deprecated|<message>      npm ``deprecated`` flag on the latest release
#   yanked|<latest-version>   PyPI ``yanked`` flag on the latest release
#
# Prints nothing on a network/transport failure or an unknown registry so
# the caller marks the check skipped instead of reporting phantom drift —
# the same fail-quiet contract as the other ``get_latest_*`` helpers here.
# Both endpoints are public; no credentials needed.
get_registry_package_status() {
  local registry="$1" package="$2"
  local url="" body="" code=""
  case "$registry" in
    npm)
      # Scoped packages need the slash percent-encoded on the
      # per-version route (@scope%2Fname/latest).
      url="https://registry.npmjs.org/${package//\//%2F}/latest"
      ;;
    pypi)
      url="https://pypi.org/pypi/${package}/json"
      ;;
    *)
      return 0
      ;;
  esac

  body="$(mktemp)"
  code="$(curl -sSL --max-time 15 "${SCAN_CURL_RETRY[@]}" -o "$body" -w '%{http_code}' "$url" 2>/dev/null)" || code=""
  if [ "$code" = "404" ]; then
    rm -f "$body"
    echo "missing|"
    return 0
  fi
  if [ "$code" != "200" ]; then
    rm -f "$body"
    return 0
  fi

  python3 -c "
import json, sys
registry, path = sys.argv[1], sys.argv[2]
try:
    with open(path) as handle:
        data = json.load(handle)
except Exception:
    sys.exit(0)
if registry == 'npm':
    deprecated = data.get('deprecated')
    if deprecated:
        print('deprecated|' + ' '.join(str(deprecated).split())[:120])
    else:
        version = str(data.get('version', '') or '')
        if version:
            print('ok|' + version)
else:
    info = data.get('info') or {}
    urls = data.get('urls') or []
    yanked = bool(urls and urls[0].get('yanked'))
    version = str(info.get('version', '') or '')
    if version:
        print(('yanked|' if yanked else 'ok|') + version)
" "$registry" "$body" 2>/dev/null
  rm -f "$body"
}

# check_lambda_requirements_pins [root] [pyproject] [lockfile]
#
# Emits ``requirements-path|problem`` for every pin in a per-Lambda
# ``requirements.txt`` that disagrees with the version this repository
# actually resolves for that package.
#
# Each Lambda carries its own ``requirements.txt`` because it is packaged and
# deployed independently, so the same library is pinned in up to seven places:
# ``pyproject.toml`` (what the test suite and the CLI resolve),
# ``requirements-lock.txt`` (what pip-compile pins the whole graph to), and one
# copy per Lambda that declares it. Nothing watched the Lambda copies. A bump
# applied centrally therefore left them behind silently, and the handlers
# shipped a different boto3 than anything CI ever exercised — the exact drift
# class the rest of this library exists to catch, on the one surface that
# reaches production directly.
#
# Resolution order for the authoritative version, most specific first:
#   1. ``[project].dependencies``          — the packages we pin deliberately
#   2. ``[project.optional-dependencies]`` — group-only pins
#   3. ``requirements-lock.txt``           — transitives (cryptography, …) that
#      no pyproject entry names but the repository still resolves exactly
# A package found in none of the three is a Lambda-only dependency with no
# central copy to disagree with, so it is skipped rather than reported.
#
# Only ``lambda/<name>/requirements.txt`` is read. The generated ``*-build``
# staging bundles copy their requirements from the source directory, so
# including them would double-report every finding when they happen to exist
# locally and report nothing in CI, where they do not.
#
# A requirements file that pins nothing (three of them only document that the
# Lambda runtime supplies boto3) is a skip, not a finding. A missing or
# unparseable ``pyproject.toml`` is reported, because it always exists here and
# a parse break must not silently downgrade this to a pass.
#
# Example output:
#
#     lambda/secret-rotation/requirements.txt|boto3==1.43.74 must match pyproject.toml 1.43.85
#
# The PR-time half of this contract lives in
# tests/test_integration.py::TestDependencyVersionConsistency::test_lambda_requirements_match_pyproject.
check_lambda_requirements_pins() {
  local root="${1:-.}"
  local pyproject="${2:-pyproject.toml}"
  local lockfile="${3:-requirements-lock.txt}"
  python3 -c "
import re, sys, tomllib
from pathlib import Path

root = Path(sys.argv[1]).resolve()

def resolve(path):
    candidate = Path(path)
    return candidate if candidate.is_absolute() else root / candidate

def normalize(name):
    # PEP 503 normalisation: lowercase, ``_`` + ``.`` -> ``-``.
    return re.sub(r'[-_.]+', '-', name).lower()

pin = re.compile(r'([A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*([^\s;]+)')

try:
    with open(resolve(sys.argv[2]), 'rb') as handle:
        data = tomllib.load(handle)
except Exception:
    print('pyproject.toml|missing or unparseable, cannot verify Lambda pins')
    sys.exit(0)

project = data.get('project', {}) or {}

def collect(specs):
    found = {}
    for spec in specs or []:
        if not isinstance(spec, str):
            continue
        match = pin.fullmatch(spec.strip())
        if match:
            found.setdefault(normalize(match.group(1)), set()).add(match.group(2))
    return found

direct = collect(project.get('dependencies'))
optional = {}
for group in (project.get('optional-dependencies', {}) or {}).values():
    for name, versions in collect(group).items():
        optional.setdefault(name, set()).update(versions)

locked = {}
try:
    for line in resolve(sys.argv[3]).read_text(encoding='utf-8').splitlines():
        # Lock annotations are indented (''    # via boto3''); pins are not.
        if not line or line[:1].isspace() or line.lstrip().startswith('#'):
            continue
        match = pin.match(line.split('#', 1)[0].strip())
        if match:
            locked.setdefault(normalize(match.group(1)), set()).add(match.group(2))
except OSError:
    pass

def authority(name):
    for label, table in (
        ('pyproject.toml', direct),
        ('pyproject.toml optional groups', optional),
        ('requirements-lock.txt', locked),
    ):
        if name in table:
            return label, table[name]
    return None, None

def owned(path):
    return not any(part.endswith('-build') for part in path.relative_to(root).parts[:-1])

for requirements in sorted((root / 'lambda').glob('*/requirements.txt')):
    if not owned(requirements):
        continue
    relative = requirements.relative_to(root).as_posix()
    try:
        lines = requirements.read_text(encoding='utf-8').splitlines()
    except OSError:
        print(relative + '|unreadable, cannot verify Lambda pins')
        continue
    for line in lines:
        entry = line.split('#', 1)[0].strip()
        if not entry:
            continue
        match = pin.fullmatch(entry)
        if not match:
            continue
        name, version = normalize(match.group(1)), match.group(2)
        label, expected = authority(name)
        if not expected or version in expected:
            continue
        want = ','.join(sorted(expected))
        print(f'{relative}|{name}=={version} must match {label} {want}')
" "$root" "$pyproject" "$lockfile" 2>/dev/null
}

# check_image_digest_consistency [root]
#
# Emits ``image|problem`` for every ``repo:tag`` this repository pins to two
# different ``@sha256:`` digests — the tag was re-pushed upstream and only some
# of the copies were refreshed.
#
# This exists because the drift sections answer "is this pin behind upstream?"
# and the version-consistency checks answer "do the copies of a *named* pin
# agree?", but neither could see a pin restated as a bare literal elsewhere in
# the tree. That is the class that keeps escaping: the #317 sweep refreshed the
# python-slim digest in a smoke manifest while a test kept the previous one, and
# it surfaced only when the CI shard holding that test happened to run.
#
# Deliberately narrow. Two broader variants were written and measured against
# this tree before being cut, because both were pure noise here:
#
#   * "same repo, different tags" reported python at 3.14, 3.14.6-slim and
#     3.14.7-slim for three legitimate purposes, busybox pinned in examples
#     versus ``:latest`` in property-test fixtures, and several synthetic
#     Volcano tags — about fifteen rows, none of them drift.
#   * "digest-pinned here but named at a bare tag there" reported only fixture
#     image strings and the quoted registry-timeout error messages in the
#     ``build-image-with-retry`` docs.
#
# A section that is mostly noise trains readers to skip it. Two digests under
# one tag, by contrast, cannot be anything but a copy someone missed: a fixture
# does not invent a real 64-hex digest. Images that need tag-level coverage get
# a dedicated guard instead — see ``tests/test_pinned_floci_version.py``.
#
# Excludes generated trees, sibling git worktrees, recorded terminal casts, and
# the generated flowchart HTML: all of them hold point-in-time copies of source
# that are not pins.
#
# Example output:
#
#     docker.io/library/python|tag 3.14.7-slim has 2 digests: 656d12e7… in a.yaml, ce407646… in b.py
#
# Prints nothing when every digest-pinned image agrees with itself.
check_image_digest_consistency() {
  local root="${1:-.}"
  python3 -c "
import re, sys
from pathlib import Path
from collections import defaultdict

root = Path(sys.argv[1]).resolve()
excluded = {
    '.git', '.kiro', '.mypy_cache', '.pytest_cache', '.ruff_cache', '.worktrees',
    'build', 'cdk.out', 'dist', 'node_modules', '__pycache__', 'site',
    '.example-job-validation',
}
suffixes = {'.py', '.yaml', '.yml', '.md', '.sh', '.txt', '.toml'}

def owned(path):
    parts = path.relative_to(root).parts
    if any(p in excluded or p.startswith('.venv') or p.endswith('-build') for p in parts[:-1]):
        return False
    if parts and parts[0] in excluded:
        return False
    # Generated flowchart HTML embeds a copy of the source it charts.
    if parts and parts[0] == 'diagrams' and path.suffix != '.py':
        return False
    return path.suffix in suffixes or 'ockerfile' in path.name

# repo:tag[@sha256:digest]. The tag must look like a version so ordinary
# ''key: value'' text and ''host:port'' pairs are never read as images.
reference = re.compile(
    r'(?<![\w./:-])'
    r'([a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)+)'
    r':(v?[0-9][A-Za-z0-9._-]*)'
    r'(?:@sha256:([0-9a-f]{64}))?'
)

pinned = defaultdict(lambda: defaultdict(set))   # repo -> tag -> {(digest, file)}

for path in sorted(root.rglob('*')):
    if not path.is_file() or not owned(path):
        continue
    try:
        text = path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        continue
    relative = path.relative_to(root).as_posix()
    # Rejoin references split across adjacent string literals. The stale copy
    # that caused the incident was written exactly this way —
    # ''docker.io/library/python:3.14.7-slim@'' on one line and
    # ''sha256:656d…'' on the next — so a line-at-a-time matcher saw no pin at
    # all and reported nothing. Only the seam around the digest is rejoined, so
    # unrelated adjacent literals cannot be welded into a false reference.
    text = re.sub(r'@[\"\x27][\s,]*[\"\x27]sha256:', '@sha256:', text)
    text = re.sub(r'[\"\x27][\s,]*[\"\x27]@sha256:', '@sha256:', text)
    for line in text.splitlines():
        for match in reference.finditer(line):
            repo, tag, digest = match.group(1), match.group(2), match.group(3)
            prefix = line[: match.start()]
            # ''https://host/path:1.2'' is a URL, not an image reference.
            if '://' in prefix[-12:] or prefix.endswith('//'):
                continue
            if digest:
                pinned[repo][tag].add((digest, relative))

def listing(items):
    return ', '.join(sorted(items))

for repo in sorted(pinned):
    for tag in sorted(pinned[repo]):
        seen = pinned[repo][tag]
        distinct = sorted({digest for digest, _ in seen})
        if len(distinct) > 1:
            detail = ', '.join(
                d[:8] + '… in ' + listing(f for g, f in seen if g == d) for d in distinct
            )
            print(f'{repo}|tag {tag} has {len(distinct)} digests: {detail}')

" "$root" 2>/dev/null
}
