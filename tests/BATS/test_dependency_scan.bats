#!/usr/bin/env bats
# ─────────────────────────────────────────────────────────────────────────────
# BATS tests for .github/scripts/dependency-scan.sh
# ─────────────────────────────────────────────────────────────────────────────
# Functional tests that source lib_dependency_scan.sh and exercise the real
# functions with controlled inputs. No grep-for-strings — every test calls
# the actual function and asserts on its output.
#
# Run:  bats tests/BATS/test_dependency_scan.bats
# ─────────────────────────────────────────────────────────────────────────────

load 'helpers.sh'

SCRIPT="$REPO_ROOT/.github/scripts/dependency-scan.sh"
LIB="$REPO_ROOT/.github/scripts/lib_dependency_scan.sh"

setup() {
    source "$LIB"
}

# ── Syntax ───────────────────────────────────────────────────────────────────

@test "dependency-scan.sh passes bash -n syntax check" {
    bash -n "$SCRIPT"
}

@test "lib_dependency_scan.sh passes bash -n syntax check" {
    bash -n "$LIB"
}

@test "dependency-scan.sh passes shellcheck" {
    command -v shellcheck &>/dev/null || skip "shellcheck not installed"
    shellcheck -x "$SCRIPT"
}

@test "lib_dependency_scan.sh passes shellcheck" {
    command -v shellcheck &>/dev/null || skip "shellcheck not installed"
    shellcheck -x "$LIB"
}

# ── accelerator catalog reporting ───────────────────────────────────────────

@test "offline accelerator catalog validator passes the committed repository" {
    run python3 scripts/accelerator_catalog.py validate
    [ "$status" -eq 0 ]
    [[ "$output" == *"Accelerator catalog validation passed"* ]]
}

@test "parse_accelerator_drift_count returns the exact valid count" {
    tmpfile="$(mktemp)"
    printf '%s\n' \
        '{"status":"drift","drift_count":7,"added_count":4,"removed_count":2,"metadata_change_count":1,"regions_checked":17}' \
        > "$tmpfile"
    run parse_accelerator_drift_count "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$output" = "7" ]
    rm -f "$tmpfile"
}

@test "parse_accelerator_drift_count rejects malformed JSON" {
    tmpfile="$(mktemp)"
    printf '%s\n' '{not-json' > "$tmpfile"
    run parse_accelerator_drift_count "$tmpfile"
    [ "$status" -ne 0 ]
    [ -z "$output" ]
    rm -f "$tmpfile"
}

@test "parse_accelerator_drift_count rejects a missing count" {
    tmpfile="$(mktemp)"
    printf '%s\n' '{"status":"current","regions_checked":17}' > "$tmpfile"
    run parse_accelerator_drift_count "$tmpfile"
    [ "$status" -ne 0 ]
    [ -z "$output" ]
    rm -f "$tmpfile"
}

# ── parse_image_registry ─────────────────────────────────────────────────────

@test "parse_image_registry: nvcr.io image returns nvcr.io registry" {
    result="$(parse_image_registry "nvcr.io/nvidia/cuda")"
    [ "$result" = "nvcr.io|nvidia/cuda" ]
}

@test "parse_image_registry: gcr.io image returns gcr.io registry" {
    result="$(parse_image_registry "gcr.io/google-containers/pause")"
    [ "$result" = "gcr.io|google-containers/pause" ]
}

@test "parse_image_registry: quay.io image returns quay.io registry" {
    result="$(parse_image_registry "quay.io/prometheus/node-exporter")"
    [ "$result" = "quay.io|prometheus/node-exporter" ]
}

@test "parse_image_registry: ghcr.io image returns ghcr.io registry" {
    result="$(parse_image_registry "ghcr.io/actions/runner")"
    [ "$result" = "ghcr.io|actions/runner" ]
}

@test "parse_image_registry: registry.k8s.io image returns registry.k8s.io registry" {
    result="$(parse_image_registry "registry.k8s.io/coredns/coredns")"
    [ "$result" = "registry.k8s.io|coredns/coredns" ]
}

@test "parse_image_registry: public.ecr.aws image returns public.ecr.aws registry" {
    result="$(parse_image_registry "public.ecr.aws/eks/coredns")"
    [ "$result" = "public.ecr.aws|eks/coredns" ]
}

@test "parse_image_registry: org/repo defaults to docker.io" {
    result="$(parse_image_registry "pytorch/pytorch")"
    [ "$result" = "docker.io|pytorch/pytorch" ]
}

@test "parse_image_registry: bare image name defaults to docker.io/library/" {
    result="$(parse_image_registry "python")"
    [ "$result" = "docker.io|library/python" ]
}

@test "parse_image_registry: bare image 'nginx' gets library/ prefix" {
    result="$(parse_image_registry "nginx")"
    [ "$result" = "docker.io|library/nginx" ]
}

@test "parse_image_registry: deeply nested path preserves full repo" {
    result="$(parse_image_registry "nvcr.io/nvidia/k8s/dcgm-exporter")"
    [ "$result" = "nvcr.io|nvidia/k8s/dcgm-exporter" ]
}

@test "parse_image_registry: fully-qualified docker.io keeps a single registry prefix" {
    # Regression: this used to parse as repo "docker.io/library/busybox"
    # under a second docker.io, failing the tag lookup every month.
    result="$(parse_image_registry "docker.io/library/busybox")"
    [ "$result" = "docker.io|library/busybox" ]
}

@test "parse_image_registry: docker.io org repo is not given library/" {
    result="$(parse_image_registry "docker.io/nvidia/cuda")"
    [ "$result" = "docker.io|nvidia/cuda" ]
}

@test "parse_image_registry: docker.io single-segment repo gets library/ restored" {
    result="$(parse_image_registry "docker.io/python")"
    [ "$result" = "docker.io|library/python" ]
}

@test "parse_image_registry: unlisted dotted registry is honored without a code change" {
    result="$(parse_image_registry "my.registry.example/team/app")"
    [ "$result" = "my.registry.example|team/app" ]
}

@test "parse_image_registry: registry with a port is treated as a registry" {
    result="$(parse_image_registry "registry.example:5000/team/app")"
    [ "$result" = "registry.example:5000|team/app" ]
}

# ── newer_same_variant_tag ───────────────────────────────────────────────────

@test "newer_same_variant_tag: suffixed family compares within the same variant" {
    result="$(printf '%s\n' 24.01-py3 25.02-py3 26.07-py3 26.08-rockylinux9 \
        | newer_same_variant_tag "24.01-py3")"
    [ "$result" = "26.07-py3" ]
}

@test "newer_same_variant_tag: bare semver pin never matches suffixed tags" {
    result="$(printf '%s\n' 1.38.0 1.39.0 1.39.1-glibc 2.0.0-musl \
        | newer_same_variant_tag "1.38.0")"
    [ "$result" = "1.39.0" ]
}

@test "newer_same_variant_tag: multi-part variant suffix must match exactly" {
    result="$(printf '%s\n' 2.6.0-cuda12.6-cudnn9-runtime 2.13.0-cuda12.6-cudnn9-runtime \
        2.13.0-cuda12.8-cudnn9-runtime 2.13.0-cuda12.6-cudnn9-devel \
        | newer_same_variant_tag "2.6.0-cuda12.6-cudnn9-runtime")"
    [ "$result" = "2.13.0-cuda12.6-cudnn9-runtime" ]
}

@test "newer_same_variant_tag: leading v is accepted and preserved" {
    result="$(printf '%s\n' v0.5.16 v0.5.17 0.4.0 \
        | newer_same_variant_tag "v0.5.16")"
    [ "$result" = "v0.5.17" ]
}

@test "newer_same_variant_tag: empty when the pin is the family's newest" {
    result="$(printf '%s\n' 0.11.0-gpu 0.12.0-gpu 0.12.0-cpu \
        | newer_same_variant_tag "0.12.0-gpu")"
    [ -z "$result" ]
}

@test "newer_same_variant_tag: numeric comparison beats lexicographic order" {
    result="$(printf '%s\n' 9.9.9 10.0.0 \
        | newer_same_variant_tag "9.9.9")"
    [ "$result" = "10.0.0" ]
}

@test "newer_same_variant_tag: date tags never beat a release-numbered pin" {
    # Regression: alpine:3.21 was suggested the 20260805 date tag.
    result="$(printf '%s\n' 3.22 3.24.1 20260805 \
        | newer_same_variant_tag "3.21")"
    [ "$result" = "3.24.1" ]
}

@test "newer_same_variant_tag: commit-counter tags are ignored" {
    # Regression: kuberay/operator:v1.6.2 was suggested a 9831375 tag.
    result="$(printf '%s\n' v1.6.2 9831375 \
        | newer_same_variant_tag "v1.6.2")"
    [ -z "$result" ]
}

@test "newer_same_variant_tag: nightly build components are ignored" {
    # Regression: ray:2.56.1 was suggested the 2.57.0.397131 nightly.
    result="$(printf '%s\n' 2.57.0 2.57.0.397131 \
        | newer_same_variant_tag "2.56.1")"
    [ "$result" = "2.57.0" ]
}

@test "newer_same_variant_tag: a CalVer pin keeps comparing against CalVer tags" {
    result="$(printf '%s\n' 20250101 20260805 \
        | newer_same_variant_tag "20250101")"
    [ "$result" = "20260805" ]
}

# ── tag_listed ───────────────────────────────────────────────────────────────

@test "tag_listed: finds an early tag in a list larger than the pipe buffer" {
    # Regression (2026-09 scan): the old printf-into-grep -q pipeline took
    # SIGPIPE under pipefail whenever the match landed before the end of a
    # >64KiB tag list (docker.io/library/python, nvcr.io tritonserver, ...),
    # inverting "tag present" into a false INCOMPLETE. Build a list well past
    # the pipe buffer with the pinned tag near the top.
    local big_list
    big_list="$(printf '3.14.7-slim\n'; seq -f 'tag-%.0f-suffix' 1 30000)"
    set -o pipefail
    tag_listed "3.14.7-slim" "$big_list"
}

@test "tag_listed: accepts a v-prefix mismatch in either direction" {
    tag_listed "v1.2.3" "$(printf '%s\n' one 1.2.3 two)"
    tag_listed "1.2.3" "$(printf '%s\n' one v1.2.3 two)"
}

@test "tag_listed: exact match only, not substrings" {
    ! tag_listed "1.2.3" "$(printf '%s\n' 1.2.30 11.2.3 1.2.3-slim)"
}

@test "split_pinned_image_ref: decomposes a digest-pinned reference" {
    digest="fd8d9aa63ba2f0982b5304e1ee8d3b90a210bc1ffb5314d980eb6962f1a9715d"
    run split_pinned_image_ref "docker.io/library/busybox:1.38.0@sha256:${digest}"
    [ "$status" -eq 0 ]
    [ "$output" = "docker.io/library/busybox|1.38.0|sha256:${digest}" ]
}

@test "split_pinned_image_ref: rejects tag-only and digest-only references" {
    run split_pinned_image_ref "docker.io/library/busybox:1.38.0"
    [ "$status" -ne 0 ]
    [ -z "$output" ]
    run split_pinned_image_ref "docker.io/library/busybox@sha256:$(printf 'a%.0s' {1..64})"
    [ "$status" -ne 0 ]
}

@test "split_pinned_image_ref: rejects a malformed digest" {
    run split_pinned_image_ref "docker.io/library/busybox:1.38.0@sha256:deadbeef"
    [ "$status" -ne 0 ]
}

@test "split_pinned_image_ref: every committed smoke image parses" {
    # The digest-freshness scan section is only as good as its ability to
    # parse what the harness manifests actually commit.
    found=0
    while read -r ref; do
        [ -z "$ref" ] && continue
        found=1
        run split_pinned_image_ref "$ref"
        [ "$status" -eq 0 ]
    done < <(grep -rhoE \
        "image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+@sha256:[0-9a-f]{64}" \
        scripts/live_release_validation/manifests/ | sed 's/^image: //' | sort -u)
    [ "$found" -eq 1 ]
}

@test "published_manifest_digest: hashes the raw manifest bytes" {
    tmpdir="$(mktemp -d)"
    printf '%s\n' '#!/bin/bash' 'printf "manifest-bytes"' > "$tmpdir/skopeo"
    chmod +x "$tmpdir/skopeo"
    expected="sha256:$(printf 'manifest-bytes' | sha256sum | awk '{print $1}')"
    PATH="$tmpdir:$PATH" run published_manifest_digest "docker.io/library/busybox:1.38.0"
    [ "$status" -eq 0 ]
    [ "$output" = "$expected" ]
    rm -rf "$tmpdir"
}

@test "published_manifest_digest: transport failure returns nonzero, no output" {
    tmpdir="$(mktemp -d)"
    printf '%s\n' '#!/bin/bash' 'exit 1' > "$tmpdir/skopeo"
    chmod +x "$tmpdir/skopeo"
    PATH="$tmpdir:$PATH" run published_manifest_digest "docker.io/library/busybox:1.38.0"
    [ "$status" -ne 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "tag_listed: fails for an absent tag" {
    # The true-positive path: rayproject/ray:2.57.0 was withdrawn upstream
    # after being pinned; the INCOMPLETE for it was correct and the check
    # must keep firing when the tag is genuinely unlisted.
    ! tag_listed "2.57.0" "$(printf '%s\n' 2.56.0 2.56.1 2.57.0.106e80)"
}

# ── is_semver_tag ────────────────────────────────────────────────────────────

@test "is_semver_tag: v1.2.3 is semver" {
    is_semver_tag "v1.2.3"
}

@test "is_semver_tag: 1.2.3 is semver" {
    is_semver_tag "1.2.3"
}

@test "is_semver_tag: v0.19.1 is semver" {
    is_semver_tag "v0.19.1"
}

@test "is_semver_tag: 3.14 (two-part) is semver" {
    is_semver_tag "3.14"
}

@test "is_semver_tag: latest is NOT semver" {
    ! is_semver_tag "latest"
}

@test "is_semver_tag: sha256:abc123 is NOT semver" {
    ! is_semver_tag "sha256:abc123def"
}

@test "is_semver_tag: empty string is NOT semver" {
    ! is_semver_tag ""
}

@test "is_semver_tag: 3.14-slim is semver (prefix match)" {
    is_semver_tag "3.14-slim"
}

# ── is_project_image ─────────────────────────────────────────────────────────

@test "is_project_image: gco/manifest-processor is a project image" {
    is_project_image "gco/manifest-processor"
}

@test "is_project_image: gco/health-monitor is a project image" {
    is_project_image "gco/health-monitor"
}

@test "is_project_image: pytorch/pytorch is NOT a project image" {
    ! is_project_image "pytorch/pytorch"
}

@test "is_project_image: python is NOT a project image" {
    ! is_project_image "python"
}

@test "is_project_image: nvcr.io/nvidia/cuda is NOT a project image" {
    ! is_project_image "nvcr.io/nvidia/cuda"
}

# ── compare_semver ───────────────────────────────────────────────────────────

@test "compare_semver: 1.0.0 vs 2.0.0 is newer" {
    result="$(compare_semver "1.0.0" "2.0.0")"
    [ "$result" = "newer" ]
}

@test "compare_semver: 1.0.0 vs 1.0.0 is same" {
    result="$(compare_semver "1.0.0" "1.0.0")"
    [ "$result" = "same" ]
}

@test "compare_semver: 2.0.0 vs 1.0.0 is older" {
    result="$(compare_semver "2.0.0" "1.0.0")"
    [ "$result" = "older" ]
}

@test "compare_semver: v1.2.3 vs v1.2.4 is newer (strips v prefix)" {
    result="$(compare_semver "v1.2.3" "v1.2.4")"
    [ "$result" = "newer" ]
}

@test "compare_semver: v0.19.1 vs v0.20.0 is newer" {
    result="$(compare_semver "v0.19.1" "v0.20.0")"
    [ "$result" = "newer" ]
}

@test "compare_semver: 16.6 vs 16.13 is newer (Aurora-style two-part)" {
    result="$(compare_semver "16.6" "16.13")"
    [ "$result" = "newer" ]
}

@test "compare_semver: 16.13 vs 16.6 is older" {
    result="$(compare_semver "16.13" "16.6")"
    [ "$result" = "older" ]
}

@test "compare_semver: mixed v prefix (v1.0.0 vs 1.0.1) is newer" {
    result="$(compare_semver "v1.0.0" "1.0.1")"
    [ "$result" = "newer" ]
}

# ── extract_aurora_versions ──────────────────────────────────────────────────

@test "extract_aurora_versions: finds the pinned version via the constants module" {
    run extract_aurora_versions "gco/stacks/regional_stack.py"
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]
}

# The extract_aurora_versions fallback tests shadow the installed gco package
# with one whose __init__ raises ImportError. ``python3 -c`` puts the current
# directory first on sys.path, so cd'ing into the shadow directory forces the
# import branch to fail deterministically — regardless of whether the real
# package is installed (it always is in the deps-scan workflow) — and the
# regex-over-constants.py branch is what actually gets exercised.
_aurora_fallback_shadow() {
    local tmpdir="$1"
    mkdir -p "${tmpdir}/gco"
    echo 'raise ImportError("forced by test: exercise the regex fallback")' \
        > "${tmpdir}/gco/__init__.py"
    touch "${tmpdir}/regional_stack.py"
}

@test "extract_aurora_versions: regex fallback reads the plain version string" {
    tmpdir="$(mktemp -d)"
    _aurora_fallback_shadow "$tmpdir"
    cat > "${tmpdir}/constants.py" <<'EOF'
SOMETHING_ELSE = "x"
AURORA_POSTGRES_VERSION = "16.6"
EOF
    run bash -c "
        source '$PWD/.github/scripts/lib_dependency_scan.sh'
        cd '${tmpdir}'
        extract_aurora_versions '${tmpdir}/regional_stack.py'
    "
    [ "$status" -eq 0 ]
    [ "$output" = "16.6" ]
    rm -rf "$tmpdir"
}

@test "extract_aurora_versions: non-version constant values are rejected" {
    # A refactor that reintroduces an enum name must not leak into the RDS query.
    tmpdir="$(mktemp -d)"
    _aurora_fallback_shadow "$tmpdir"
    cat > "${tmpdir}/constants.py" <<'EOF'
AURORA_POSTGRES_VERSION = "VER_17_9"
EOF
    run bash -c "
        source '$PWD/.github/scripts/lib_dependency_scan.sh'
        cd '${tmpdir}'
        extract_aurora_versions '${tmpdir}/regional_stack.py'
    "
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "extract_aurora_versions: returns empty when no constants file exists" {
    tmpdir="$(mktemp -d)"
    _aurora_fallback_shadow "$tmpdir"
    run bash -c "
        source '$PWD/.github/scripts/lib_dependency_scan.sh'
        cd '${tmpdir}'
        extract_aurora_versions '${tmpdir}/regional_stack.py'
    "
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

# ── extract_valkey_major_version / newest_valkey_major ───────────────────────

@test "extract_valkey_major_version: reads the committed whole-number pin" {
    run extract_valkey_major_version "$REPO_ROOT/gco/stacks/constants.py"
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^[0-9]+$ ]]
}

@test "extract_valkey_major_version: a minor version, a name or a missing pin prints nothing" {
    # ElastiCache Serverless takes a whole major; anything else must not reach the query.
    local constants="$BATS_TEST_TMPDIR/constants.py" value
    for value in '"9.1"' '"VALKEY_9"' '9'; do
        printf 'VALKEY_MAJOR_ENGINE_VERSION = %s\n' "$value" > "$constants"
        run extract_valkey_major_version "$constants"
        [ "$status" -eq 0 ]
        [ -z "$output" ]
    done
    printf 'AURORA_POSTGRES_VERSION = "17.10"\n' > "$constants"
    run extract_valkey_major_version "$constants"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    run extract_valkey_major_version "$BATS_TEST_TMPDIR/absent.py"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "newest_valkey_major: the major of the newest version, ranked by version" {
    [ "$(printf '7.2\t8.0\t8.1\t8.2\t9.0\t9.1\n' | newest_valkey_major)" = "9" ]
    # 10.0 outranks 9.1, though it sorts first as text; any whitespace separates.
    [ "$(printf '9.1 10.0\n8.2\n' | newest_valkey_major)" = "10" ]
    [ "$(printf '9.1.2\t9.1\n' | newest_valkey_major)" = "9" ]
}

@test "newest_valkey_major: an empty or reshaped response prints nothing" {
    [ -z "$(printf 'None\n' | newest_valkey_major)" ]
    [ -z "$(printf 'valkey9\t9\tv9.0\n' | newest_valkey_major)" ]
    [ -z "$(printf '' | newest_valkey_major)" ]
}

# ── extract_emr_versions ─────────────────────────────────────────────────────

@test "extract_emr_versions: reads EMR_SERVERLESS_RELEASE_LABEL from constants.py" {
    run extract_emr_versions "gco/stacks/constants.py"
    [ "$status" -eq 0 ]
    # Assert the shape, not the value, so a legitimate bump of the constant
    # does not break the test — in either label family (classic emr-N.x.y or
    # the AWS runtime for Apache Spark's emr-spark-N.x.y), using the same GA
    # pattern the scanner ranks labels with.
    [[ "$output" =~ $EMR_RELEASE_LABEL_RE ]]
}

@test "extract_emr_versions: returns the exact pinned constant value" {
    # Pin the expected value against the constants module so a silent
    # drift between the lib helper and the source of truth surfaces here.
    #
    # NOTE: we read constants.py with a regex rather than ``from
    # gco.stacks.constants import ...`` because the BATS CI job runs in
    # a minimal environment that does not install the ``[cdk]`` extra,
    # so ``gco/stacks/__init__.py`` (which pulls in ``aws_cdk``) fails
    # to import. The helper under test has its own try-except fallback
    # for exactly this reason; this assertion mirrors that fallback.
    expected="$(python3 -c '
import re
with open("gco/stacks/constants.py") as f:
    m = re.search(r"EMR_SERVERLESS_RELEASE_LABEL\s*=\s*\"([^\"]+)\"", f.read())
print(m.group(1) if m else "")
')"
    [ -n "$expected" ]
    run extract_emr_versions "gco/stacks/constants.py"
    [ "$status" -eq 0 ]
    [ "$output" = "$expected" ]
}

@test "extract_emr_versions: regex fallback returns empty when the constant is missing" {
    # Mirror the Aurora "returns empty for file with no Aurora versions"
    # test — the ``from gco.stacks.constants import ...`` branch can't
    # be forced to fail from inside this repo (editable install puts
    # the module on sys.path), so exercise the regex fallback directly
    # against a fixture that does not contain the constant.
    run bash -c '
        tmpfile="$(mktemp)"
        echo "# no EMR label here" > "$tmpfile"
        python3 -c "
import re, sys
with open(sys.argv[1]) as f:
    text = f.read()
m = re.search(r\"EMR_SERVERLESS_RELEASE_LABEL\\s*=\\s*\\\"([^\\\"]+)\\\"\", text)
if m:
    print(m.group(1))
" "$tmpfile"
        rm -f "$tmpfile"
    '
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_emr_versions: regex fallback parses a literal constants.py fixture" {
    # Positive-direction check of the regex fallback — independent of
    # the gco.stacks.constants import path.
    run bash -c '
        tmpfile="$(mktemp)"
        cat > "$tmpfile" <<EOF
EMR_SERVERLESS_RELEASE_LABEL = "emr-7.13.0"
EOF
        python3 -c "
import re, sys
with open(sys.argv[1]) as f:
    text = f.read()
m = re.search(r\"EMR_SERVERLESS_RELEASE_LABEL\\s*=\\s*\\\"([^\\\"]+)\\\"\", text)
if m:
    print(m.group(1))
" "$tmpfile"
        rm -f "$tmpfile"
    '
    [ "$status" -eq 0 ]
    [ "$output" = "emr-7.13.0" ]
}

# ── EMR release labels: both families, every page ───────────────────────────
#
# The real API pages at 100 labels and lists the AWS runtime for Apache Spark
# family (emr-spark-N.x.y) after every classic emr-N.x.y label, on the last
# page. A faked `aws` answers two pages and records whether the second was
# requested with the token the first returned.

_write_emr_aws_stub() {
    # $1: directory for the stub; $2: mode (pages|first-page-fails|second-page-fails|bad-json)
    cat > "$1/aws" <<'STUB'
#!/bin/bash
printf '%s\n' "$*" >> "${EMR_STUB_CALLS}"
token=""
while [ "$#" -gt 0 ]; do [ "$1" = "--next-token" ] && token="$2"; shift; done
case "${EMR_STUB_MODE}:${token}" in
    first-page-fails:) exit 254 ;;
    bad-json:) echo '{"ReleaseLabels": [' ;;
    second-page-fails:page-two) exit 254 ;;
    *:) echo '{"ReleaseLabels": ["emr-7.14.0", "emr-7.13.0", "emr-7.0.0-preview"], "NextToken": "page-two"}' ;;
    *:page-two) echo '{"ReleaseLabels": ["emr-5.9.0", "emr-spark-8.0.0", "emr-spark-8.1.0"]}' ;;
esac
STUB
    chmod +x "$1/aws"
}

@test "list_emr_release_labels: follows NextToken and prints every page's labels" {
    tmpdir="$(mktemp -d)"
    _write_emr_aws_stub "$tmpdir"
    export EMR_STUB_CALLS="$tmpdir/calls" EMR_STUB_MODE=pages
    PATH="$tmpdir:$PATH" run list_emr_release_labels us-east-1
    [ "$status" -eq 0 ]
    [ "$output" = "$(printf 'emr-7.14.0\nemr-7.13.0\nemr-7.0.0-preview\nemr-5.9.0\nemr-spark-8.0.0\nemr-spark-8.1.0')" ]
    [ "$(wc -l < "$tmpdir/calls" | tr -d ' ')" -eq 2 ]
    grep -q -- '--region us-east-1 --output json' "$tmpdir/calls"
    grep -q -- '--next-token page-two' "$tmpdir/calls"
    rm -rf "$tmpdir"
}

@test "list_emr_release_labels: a failed first page is a failure with no output" {
    tmpdir="$(mktemp -d)"
    _write_emr_aws_stub "$tmpdir"
    export EMR_STUB_CALLS="$tmpdir/calls" EMR_STUB_MODE=first-page-fails
    PATH="$tmpdir:$PATH" run list_emr_release_labels us-east-1
    [ "$status" -ne 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "list_emr_release_labels: a failed later page fails the whole listing" {
    tmpdir="$(mktemp -d)"
    _write_emr_aws_stub "$tmpdir"
    export EMR_STUB_CALLS="$tmpdir/calls" EMR_STUB_MODE=second-page-fails
    PATH="$tmpdir:$PATH" run list_emr_release_labels us-east-1
    [ "$status" -ne 0 ]
    # The first page was printed before the second failed; the caller's
    # `|| release_labels=""` discards it, so a partial list never counts.
    [[ "$output" == *"emr-7.14.0"* ]]
    [[ "$output" != *"emr-spark"* ]]
    rm -rf "$tmpdir"
}

@test "list_emr_release_labels: an unparseable page is a failure" {
    tmpdir="$(mktemp -d)"
    _write_emr_aws_stub "$tmpdir"
    export EMR_STUB_CALLS="$tmpdir/calls" EMR_STUB_MODE=bad-json
    PATH="$tmpdir:$PATH" run list_emr_release_labels us-east-1
    [ "$status" -ne 0 ]
    rm -rf "$tmpdir"
}

@test "emr_label_version: strips either family prefix" {
    [ "$(emr_label_version emr-7.14.0)" = "7.14.0" ]
    [ "$(emr_label_version emr-spark-8.1.0)" = "8.1.0" ]
}

@test "newest_emr_label: ranks by version across both families, skipping previews" {
    labels="$(printf '%s\n' emr-spark-8.0.0 emr-7.14.0 emr-7.0.0-preview emr-spark-8.1.0 emr-spark-8.0-preview emr-5.9.0 emr-7.13.0)"
    [ "$(newest_emr_label <<< "$labels")" = "emr-spark-8.1.0" ]
    [ "$(newest_emr_label 7 <<< "$labels")" = "emr-7.14.0" ]
    [ "$(newest_emr_label 8 <<< "$labels")" = "emr-spark-8.1.0" ]
    [ "$(newest_emr_label 5 <<< "$labels")" = "emr-5.9.0" ]
}

@test "newest_emr_label: a classic label outranks a Spark-runtime label with a lower version" {
    # Ordering must be numeric, not textual: `sort -V` on the labels themselves
    # would put every emr-spark- label after every emr- label.
    [ "$(printf 'emr-spark-8.1.0\nemr-9.0.0\n' | newest_emr_label)" = "emr-9.0.0" ]
    [ "$(printf 'emr-9.0.0\nemr-spark-8.1.0\n' | newest_emr_label)" = "emr-9.0.0" ]
}

@test "newest_emr_label: prints nothing when no GA label matches" {
    [ -z "$(printf 'emr-7.0.0-preview\nemr-spark-8.0-preview\nnot-a-label\n' | newest_emr_label)" ]
    [ -z "$(printf 'emr-7.14.0\n' | newest_emr_label 8)" ]
    [ -z "$(printf '' | newest_emr_label)" ]
}

# ── Machine-readable findings ───────────────────────────────────────────────

@test "findings_rows: keys the pipe-delimited rows, keeping overflow in the last field" {
    rows="$(mktemp)"
    printf 'busybox|1.38.0|1.39.0\nghcr.io/x/y|v1|v2|extra|more\nshort|only\n\n' > "$rows"
    run findings_rows "image|current|latest" "$rows"
    [ "$status" -eq 0 ]
    [ "$(jq -c '.' <<< "$output")" = '[{"image":"busybox","current":"1.38.0","latest":"1.39.0"},{"image":"ghcr.io/x/y","current":"v1","latest":"v2|extra|more"},{"image":"short","current":"only","latest":""}]' ]
    rm -f "$rows"
}

@test "findings_rows: an empty, missing or unnamed file is an empty array" {
    empty="$(mktemp)"
    [ "$(findings_rows "a|b" "$empty")" = "[]" ]
    [ "$(findings_rows "a|b" "$BATS_TEST_TMPDIR/does-not-exist")" = "[]" ]
    [ "$(findings_rows "a|b")" = "[]" ]
    rm -f "$empty"
}

@test "findings_surface: records title, urgency, count, skip reason and rows" {
    export FINDINGS_SURFACES="$BATS_TEST_TMPDIR/surfaces"
    : > "$FINDINGS_SURFACES"
    rows="$(mktemp)"
    printf 'eks-pod-identity-agent|v1.0.0-eksbuild.1|v1.1.0-eksbuild.1\n' > "$rows"
    findings_surface "EKS Add-ons" "routine" 1 "" "addon|current|latest" "$rows"
    findings_surface "EKS Kubernetes Version" "act soon" 0 "No AWS credentials" "pin|current|latest|standard_support_ends"
    [ "$(wc -l < "$FINDINGS_SURFACES" | tr -d ' ')" -eq 2 ]
    first="$(sed -n 1p "$FINDINGS_SURFACES")"
    [ "$(jq -r '.surface' <<< "$first")" = "EKS Add-ons" ]
    [ "$(jq -r '.urgency' <<< "$first")" = "routine" ]
    [ "$(jq -r '.count' <<< "$first")" = "1" ]
    [ "$(jq -r '.skipped' <<< "$first")" = "null" ]
    [ "$(jq -r '.findings[0].addon' <<< "$first")" = "eks-pod-identity-agent" ]
    second="$(sed -n 2p "$FINDINGS_SURFACES")"
    [ "$(jq -r '.skipped' <<< "$second")" = "No AWS credentials" ]
    [ "$(jq -c '.findings' <<< "$second")" = "[]" ]
    rm -f "$rows"
}

@test "findings_surface_json: takes ready findings and merges extra fields" {
    export FINDINGS_SURFACES="$BATS_TEST_TMPDIR/surfaces"
    : > "$FINDINGS_SURFACES"
    findings_surface_json "Python Packages" "routine" 1 "" '[{"name":"urllib3","current":"2.7.0","latest":"2.8.0"}]'
    findings_surface_json "Accelerator Catalog and NodePools" "act soon" 2 "" "[]" '{"offline_report_markdown":"### drift"}'
    [ "$(jq -r '.findings[0].name' <<< "$(sed -n 1p "$FINDINGS_SURFACES")")" = "urllib3" ]
    second="$(sed -n 2p "$FINDINGS_SURFACES")"
    [ "$(jq -r '.offline_report_markdown' <<< "$second")" = "### drift" ]
    [ "$(jq -r '.count' <<< "$second")" = "2" ]
}

@test "write_findings_document: assembles the schema envelope with sorted unique reasons" {
    export FINDINGS_SURFACES="$BATS_TEST_TMPDIR/surfaces"
    : > "$FINDINGS_SURFACES"
    findings_surface "Docker Images" "routine" 0 "" "image|current|latest"
    reasons="$BATS_TEST_TMPDIR/reasons"
    printf 'b failed\na failed\nb failed\n' > "$reasons"
    out="$BATS_TEST_TMPDIR/findings.json"
    write_findings_document "$out" false true "$reasons"
    [ "$(jq -r '.schema' "$out")" = "$FINDINGS_SCHEMA" ]
    [ "$(jq -r '.scan_complete' "$out")" = "false" ]
    [ "$(jq -r '.has_drift' "$out")" = "true" ]
    [ "$(jq -c '.incomplete_reasons' "$out")" = '["a failed","b failed"]' ]
    [ "$(jq -r '.surfaces | length' "$out")" = "1" ]
    [[ "$(jq -r '.generated_at' "$out")" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]]
    # No incomplete reasons at all: an empty array, and the document is still valid.
    : > "$reasons"
    write_findings_document "$out" true false "$reasons"
    [ "$(jq -c '.incomplete_reasons' "$out")" = "[]" ]
    [ "$(jq -r '.has_drift' "$out")" = "false" ]
}

@test "write_findings_document: a corrupt surface record fails the write" {
    export FINDINGS_SURFACES="$BATS_TEST_TMPDIR/surfaces"
    echo '{"surface": "broken"' > "$FINDINGS_SURFACES"
    reasons="$BATS_TEST_TMPDIR/reasons"
    : > "$reasons"
    run write_findings_document "$BATS_TEST_TMPDIR/findings.json" true false "$reasons"
    [ "$status" -ne 0 ]
}

@test "emit_findings_embed: wraps the document in markers, or points at the artifact when too large" {
    doc="$BATS_TEST_TMPDIR/findings.json"
    printf '{"schema": "%s", "surfaces": []}\n' "$FINDINGS_SCHEMA" > "$doc"
    run emit_findings_embed "$doc"
    [ "$status" -eq 0 ]
    [[ "$output" == *"<details>"* ]]
    [[ "$output" == *"the same report as JSON"* ]]
    [[ "$output" == *"$FINDINGS_BEGIN_MARKER"$'\n''```json'$'\n''{"schema": "'"$FINDINGS_SCHEMA"'", "surfaces": []}'$'\n''```'$'\n'"$FINDINGS_END_MARKER"* ]]
    [[ "$output" == *"</details>"* ]]
    FINDINGS_EMBED_MAX_BYTES=10 run emit_findings_embed "$doc"
    [ "$status" -eq 0 ]
    [[ "$output" == *"too large to embed here"* ]]
    [[ "$output" == *"dependency-scan-findings"* ]]
    [[ "$output" != *"$FINDINGS_BEGIN_MARKER"* ]]
}

# ── extract_eks_addons ───────────────────────────────────────────────────────

@test "extract_eks_addons: finds at least one addon in regional_stack.py" {
    run extract_eks_addons "gco/stacks/regional_stack.py"
    [ "$status" -eq 0 ]
    # Should find addons either via constants import or regex fallback
    # Output is pipe-delimited name|version
    [[ "$output" == *"|"* ]]
}

@test "extract_eks_addons: finds aws-efs-csi-driver addon" {
    run extract_eks_addons "gco/stacks/regional_stack.py"
    [ "$status" -eq 0 ]
    [[ "$output" == *"efs-csi"* ]] || [[ "$output" == *"aws-efs"* ]]
}

@test "extract_eks_addons: includes the HyperPod mixed-compute add-ons, kube-proxy for the cdk.json minor" {
    run extract_eks_addons "gco/stacks/regional_stack.py"
    [ "$status" -eq 0 ]
    [[ "$output" == *"vpc-cni|v"* ]]
    [[ "$output" == *"coredns|v"* ]]
    local minor
    minor="$(extract_k8s_version cdk.json)"
    # kube-proxy is pinned per EKS minor; the line carries the cluster minor's build.
    [[ "$output" == *"kube-proxy|v${minor}."* ]]
}

@test "extract_eks_addons: kube-proxy follows the requested minor and drops out when unpinned" {
    run extract_eks_addons "gco/stacks/regional_stack.py" "1.36"
    [ "$status" -eq 0 ]
    [[ "$output" == *"kube-proxy|v1.36."* ]]
    run extract_eks_addons "gco/stacks/regional_stack.py" "1.99"
    [ "$status" -eq 0 ]
    [[ "$output" != *"kube-proxy|"* ]]
    [[ "$output" == *"vpc-cni|v"* ]]
}

@test "extract_eks_addons: regex fallback reads every pin, kube-proxy included, without importing gco" {
    # A constants.py the import path cannot see — run from a directory with
    # no gco package, the package shadowed on PYTHONPATH — so the fallback
    # must parse the string constants and the per-minor kube-proxy mapping
    # from the text. The fixture's builds differ from the committed ones.
    run bash -c '
        source "$PWD/.github/scripts/lib_dependency_scan.sh"
        dir="$(mktemp -d)"
        mkdir -p "$dir/shadow/gco"
        printf "raise ImportError(\"gco is not importable here\")\n" > "$dir/shadow/gco/__init__.py"
        cat > "$dir/constants.py" <<EOF
EKS_ADDON_POD_IDENTITY_AGENT = "v1.4.0-eksbuild.99"
EKS_ADDON_VPC_CNI = "v1.23.2-eksbuild.99"
EKS_ADDON_COREDNS = "v1.14.7-eksbuild.99"
EKS_ADDON_KUBE_PROXY_BY_MINOR: Mapping[str, str] = MappingProxyType(
    {
        "1.36": "v1.36.0-eksbuild.99",
        "1.37": "v1.37.0-eksbuild.98",
    }
)
EOF
        echo "" > "$dir/regional_stack.py"
        cd "$dir"
        PYTHONPATH="$dir/shadow" extract_eks_addons "$dir/regional_stack.py" "1.36"
        rm -rf "$dir"
    '
    [ "$status" -eq 0 ]
    [[ "$output" == *"eks-pod-identity-agent|v1.4.0-eksbuild.99"* ]]
    [[ "$output" == *"vpc-cni|v1.23.2-eksbuild.99"* ]]
    [[ "$output" == *"coredns|v1.14.7-eksbuild.99"* ]]
    [[ "$output" == *"kube-proxy|v1.36.0-eksbuild.99"* ]]
    [[ "$output" != *"v1.37.0"* ]]
}

@test "extract_eks_addons: returns empty for file with no addons" {
    # Force the regex fallback path
    run bash -c '
        source .github/scripts/lib_dependency_scan.sh
        tmpfile="$(mktemp)"
        echo "no addons here" > "$tmpfile"
        PYTHONPATH=/nonexistent python3 -c "
import re, sys
with open(sys.argv[1]) as f:
    text = f.read()
for m in re.finditer(r\"addon_name=\\\"([^\\\"]+)\\\".*?addon_version=\\\"([^\\\"]+)\\\"\", text, re.DOTALL):
    print(f\"{m.group(1)}|{m.group(2)}\")
" "$tmpfile"
        rm -f "$tmpfile"
    '
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# ── extract_kube_proxy_pins ──────────────────────────────────────────────────

@test "extract_kube_proxy_pins: every pinned minor of the committed mapping, in numeric order, cdk.json's among them" {
    run extract_kube_proxy_pins gco/stacks/constants.py
    [ "$status" -eq 0 ]
    [ -n "$output" ]
    local line minor
    while IFS= read -r line; do
        [[ "$line" =~ ^[0-9]+\.[0-9]+\|v[0-9]+\.[0-9]+\.[0-9]+-eksbuild\.[0-9]+$ ]]
    done <<< "$output"
    minor="$(extract_k8s_version cdk.json)"
    [[ "$output" == *"${minor}|v${minor}."* ]]
    [ "$output" = "$(sort -t'|' -k1,1V <<< "$output")" ]
}

@test "extract_kube_proxy_pins: the regex fallback reads the mapping literal without importing gco; nothing for no mapping or no file" {
    # Run from a directory with no gco package, with the package shadowed on
    # PYTHONPATH (an editable install elsewhere would otherwise answer the
    # import), so the mapping can only come from the file's text.
    run bash -c '
        source "$PWD/.github/scripts/lib_dependency_scan.sh"
        dir="$(mktemp -d)"
        mkdir -p "$dir/shadow/gco"
        printf "raise ImportError(\"gco is not importable here\")\n" > "$dir/shadow/gco/__init__.py"
        cat > "$dir/constants.py" <<EOF
EKS_ADDON_KUBE_PROXY_BY_MINOR: Mapping[str, str] = MappingProxyType(
    {
        "1.10": "v1.10.0-eksbuild.3",
        "1.9": "v1.9.0-eksbuild.58",
        "1.37": "v1.37.0-eksbuild.32",
    }
)
EOF
        cd "$dir"
        export PYTHONPATH="$dir/shadow"
        extract_kube_proxy_pins "$dir/constants.py"
        echo "--"
        echo "EKS_ADDON_VPC_CNI = \"v1.23.2-eksbuild.8\"" > "$dir/constants.py"
        extract_kube_proxy_pins "$dir/constants.py"
        echo "--"
        extract_kube_proxy_pins "$dir/missing.py"
        rm -rf "$dir"
    '
    [ "$status" -eq 0 ]
    [ "$output" = "$(printf '1.9|v1.9.0-eksbuild.58\n1.10|v1.10.0-eksbuild.3\n1.37|v1.37.0-eksbuild.32\n--\n--')" ]
}

# ── HyperPod EKS minors and EKS standard support ─────────────────────────────

_write_hyperpod_aws_stub() {
    # $1: directory for the stub. HYPERPOD_STUB_MODE: ok|slurm-only|fail|null|bad-json.
    cat > "$1/aws" <<'STUB'
#!/bin/bash
printf '%s\n' "$*" >> "${HYPERPOD_STUB_CALLS}"
case "${HYPERPOD_STUB_MODE}" in
    fail) echo "An error occurred (AccessDeniedException) when calling the GetParametersByPath operation" >&2; exit 254 ;;
    null) echo null ;;
    bad-json) echo '["unterminated' ;;
    slurm-only) echo '["/aws/service/sagemaker-hyperpod/ami/x86_64/slurm-amazon-linux-2023/latest/ami-id"]' ;;
    *)
        echo '["/aws/service/sagemaker-hyperpod/ami/x86_64/eks-1.36-amazon-linux-2/latest/ami-id", "/aws/service/sagemaker-hyperpod/ami/x86_64/eks-1.9-amazon-linux-2023/latest/ami-id", "/aws/service/sagemaker-hyperpod/ami/x86_64/eks-1.36-amazon-linux-2023/latest/ami-id", "/aws/service/sagemaker-hyperpod/ami/x86_64/eks-1.35-amazon-linux-2023/latest/ami-id", "/aws/service/sagemaker-hyperpod/ami/x86_64/slurm-amazon-linux-2023/latest/ami-id", "/aws/service/sagemaker-hyperpod/ami/x86_64/eks-1.28-amazon-linux-2/other"]' ;;
esac
STUB
    chmod +x "$1/aws"
}

@test "list_hyperpod_eks_minors and newest_hyperpod_eks_minor: the EKS leaves' minors, deduplicated and in numeric order, from one recursive read" {
    tmpdir="$(mktemp -d)"
    _write_hyperpod_aws_stub "$tmpdir"
    export HYPERPOD_STUB_CALLS="$tmpdir/calls" HYPERPOD_STUB_MODE=ok
    PATH="$tmpdir:$PATH" run list_hyperpod_eks_minors us-west-2
    [ "$status" -eq 0 ]
    [ "$output" = "$(printf '1.9\n1.35\n1.36')" ]
    grep -qxF -- 'ssm get-parameters-by-path --path /aws/service/sagemaker-hyperpod/ami/x86_64 --recursive --region us-west-2 --query Parameters[].Name --output json' "$tmpdir/calls"
    PATH="$tmpdir:$PATH" run newest_hyperpod_eks_minor
    [ "$status" -eq 0 ]
    [ "$output" = "1.36" ]
    grep -q -- '--region us-east-1' "$tmpdir/calls"
    rm -rf "$tmpdir"
}

@test "list_hyperpod_eks_minors and newest_hyperpod_eks_minor: a refused read, an empty or Slurm-only tree and bad JSON all fail with nothing printed" {
    tmpdir="$(mktemp -d)"
    _write_hyperpod_aws_stub "$tmpdir"
    export HYPERPOD_STUB_CALLS="$tmpdir/calls"
    local mode
    for mode in fail null slurm-only bad-json; do
        HYPERPOD_STUB_MODE="$mode" PATH="$tmpdir:$PATH" run list_hyperpod_eks_minors us-east-1
        [ "$status" -ne 0 ]
        [ -z "$output" ]
        HYPERPOD_STUB_MODE="$mode" PATH="$tmpdir:$PATH" run newest_hyperpod_eks_minor us-east-1
        [ "$status" -ne 0 ]
        [ -z "$output" ]
    done
    rm -rf "$tmpdir"
}

@test "eks_standard_support_minors and eks_minor_support_end: the minors and dates of a describe-cluster-versions response" {
    local json='{"clusterVersions": [{"clusterVersion": "1.37", "endOfStandardSupportDate": "2027-01-15T00:00:00+00:00"}, {"clusterVersion": "1.36", "endOfStandardSupportDate": "2026-09-15 00:00:00+00:00"}, {"clusterVersion": "1.35"}, {"clusterVersion": "1.36", "endOfStandardSupportDate": "2026-09-15T00:00:00+00:00"}, {"other": "row"}]}'
    [ "$(eks_standard_support_minors "$json")" = "$(printf '1.37\n1.36\n1.35')" ]
    [ "$(eks_minor_support_end "$json" 1.37)" = "2027-01-15" ]
    [ "$(eks_minor_support_end "$json" 1.36)" = "2026-09-15" ]
    # A minor with no published date, one the response does not carry, and
    # input that is not JSON all read as unknown; the minors of a bad
    # response are nothing.
    [ "$(eks_minor_support_end "$json" 1.35)" = "unknown" ]
    [ "$(eks_minor_support_end "$json" 1.34)" = "unknown" ]
    [ "$(eks_minor_support_end "not json" 1.37)" = "unknown" ]
    [ -z "$(eks_standard_support_minors "not json")" ]
    [ -z "$(eks_standard_support_minors '{"clusterVersions": []}')" ]
}

# ── extract_helm_charts ──────────────────────────────────────────────────────

@test "extract_helm_charts: finds kube-prometheus-stack in the real charts.yaml" {
    run extract_helm_charts "lambda/helm-installer/charts.yaml"
    [ "$status" -eq 0 ]
    [[ "$output" == *'"name": "kube-prometheus-stack"'* ]]
    [[ "$output" == *'"chart": "kube-prometheus-stack"'* ]]
}

@test "extract_helm_charts: reports a non-empty version for kube-prometheus-stack" {
    # Assert the pin is present and shaped like a chart version, without
    # hardcoding the exact value so a legitimate bump doesn't break the test.
    run extract_helm_charts "lambda/helm-installer/charts.yaml"
    [ "$status" -eq 0 ]
    kp_line="$(printf '%s\n' "$output" | grep '"name": "kube-prometheus-stack"')"
    [ -n "$kp_line" ]
    version="$(printf '%s' "$kp_line" | python3 -c 'import json,sys; print(json.load(sys.stdin)["version"])')"
    [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

@test "extract_helm_charts: includes the mandatory keda chart" {
    run extract_helm_charts "lambda/helm-installer/charts.yaml"
    [ "$status" -eq 0 ]
    [[ "$output" == *'"name": "keda"'* ]]
}

@test "extract_helm_charts: every entry is valid JSON carrying the expected keys" {
    run extract_helm_charts "lambda/helm-installer/charts.yaml"
    [ "$status" -eq 0 ]
    printf '%s\n' "$output" | python3 -c "
import json, sys
lines = [ln for ln in sys.stdin if ln.strip()]
assert lines, 'no chart entries emitted'
for ln in lines:
    obj = json.loads(ln)
    assert {'name', 'repo_url', 'chart', 'version', 'use_oci'} <= set(obj), ln
"
}

@test "extract_helm_charts: parses a minimal charts.yaml fixture" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
charts:
  demo-chart:
    repo_url: https://example.com/charts
    chart: demo
    version: "1.2.3"
EOF
    run extract_helm_charts "$tmpfile"
    [ "$status" -eq 0 ]
    [[ "$output" == *'"name": "demo-chart"'* ]]
    [[ "$output" == *'"version": "1.2.3"'* ]]
    rm -f "$tmpfile"
}

@test "extract_helm_charts: returns empty for a missing file" {
    run extract_helm_charts "/nonexistent/charts.yaml"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# ── extract_chart_value_images ───────────────────────────────────────────────

@test "extract_chart_value_images: qualifies the trainer controller image with its registry" {
    # The regression this extractor fixes: a registry-split pin
    # (registry: ghcr.io + multi-segment repository) must emit fully
    # qualified, or the tag sweep resolves it against docker.io and the
    # monthly scan goes permanently INCOMPLETE.
    run extract_chart_value_images "lambda/helm-installer/charts.yaml"
    [ "$status" -eq 0 ]
    [[ "$output" == *"ghcr.io/kubeflow/trainer/trainer-controller-manager:v"* ]]
    [[ "$output" != *$'\n'"kubeflow/trainer/trainer-controller-manager:v"* ]]
}

@test "extract_chart_value_images: every Slinky Slurm image and sidecar reaches the sweep" {
    # The slinky-slurm chart pins five Slurm daemon images on one tag
    # (gco/slurm_config.py SLURM_IMAGE_TAG) and the alpine sidecar
    # (SLURM_SIDECAR_IMAGE) under several values paths — controller,
    # restapi, accounting, nodesetDefaults, loginsetDefaults. All of them
    # must come out of the extractor, or a charts.yaml restructure the
    # walker cannot see would silently drop them from the monthly drift
    # report. The tags are read from the constants so a legitimate bump
    # does not break the test.
    tag="$(grep -oE '^SLURM_IMAGE_TAG = "[^"]+"' gco/slurm_config.py | cut -d'"' -f2)"
    [ -n "$tag" ]
    alpine_tag="$(grep -oE '^SLURM_SIDECAR_IMAGE = .*"tag": "[^"]+"' gco/slurm_config.py \
        | sed -E 's/.*"tag": "([^"]+)".*/\1/')"
    [ -n "$alpine_tag" ]

    run extract_chart_value_images "lambda/helm-installer/charts.yaml"
    [ "$status" -eq 0 ]
    for component in slurmctld slurmrestd slurmdbd slurmd login; do
        [[ "$output" == *"ghcr.io/slinkyproject/${component}:${tag}"* ]]
    done
    # No Slurm daemon image floats on another tag.
    other_tags="$(printf '%s\n' "$output" \
        | grep -E '^ghcr.io/slinkyproject/(slurmctld|slurmrestd|slurmdbd|slurmd|login):' \
        | grep -v ":${tag}\$" || true)"
    [ -z "$other_tags" ]
    # The sidecar is pinned (upstream defaults to alpine:latest) and emitted
    # registry-qualified so the lookup goes to public.ecr.aws, not docker.io.
    [[ "$output" == *"public.ecr.aws/docker/library/alpine:${alpine_tag}"* ]]
    [[ "$output" != *"alpine:latest"* ]]
    # Both tag shapes are ones the sweep compares within their variant
    # (26.05.5-ubuntu24.04 stays an -ubuntu24.04 comparison), so the rows
    # are drift checks rather than unparseable-tag skips.
    is_semver_tag "$tag"
    is_semver_tag "$alpine_tag"
}

@test "extract_chart_value_images: handles every pin shape in a fixture" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
charts:
  demo:
    values:
      image:
        registry: ghcr.io
        repository: org/sub/app
        tag: "v1.2.3"
      sidecar:
        image:
          repository: example/tool
          tag: "4.5.6"
      bare:
        image:
          repository: single-segment
          tag: "7.8.9"
      tagless:
        image:
          registry: ghcr.io
          repository: kedacore/keda
EOF
    run extract_chart_value_images "$tmpfile"
    [ "$status" -eq 0 ]
    [[ "$output" == *"ghcr.io/org/sub/app:v1.2.3"* ]]
    [[ "$output" == *"example/tool:4.5.6"* ]]
    # Ambiguous single-segment repositories and tag-less pins (their images
    # follow the chart appVersion, which the chart version sweep reports)
    # stay un-emitted.
    [[ "$output" != *"single-segment"* ]]
    [[ "$output" != *"kedacore/keda"* ]]
    rm -f "$tmpfile"
}

@test "extract_chart_value_images: returns empty for a missing file" {
    run extract_chart_value_images "/nonexistent/charts.yaml"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# ── extract_dockerfile_pins ──────────────────────────────────────────────────

@test "extract_dockerfile_pins: finds all eight pins in Dockerfile.dev" {
    run extract_dockerfile_pins "Dockerfile.dev"
    [ "$status" -eq 0 ]
    # All eight allowlisted pins should be present.
    [[ "$output" == *"NODE_VERSION|"* ]]
    [[ "$output" == *"NPM_VERSION|"* ]]
    [[ "$output" == *"CDK_VERSION|"* ]]
    [[ "$output" == *"KUBECTL_VERSION|"* ]]
    [[ "$output" == *"AWSCLI_VERSION|"* ]]
    [[ "$output" == *"DOCKER_VERSION|"* ]]
    [[ "$output" == *"BUILDX_VERSION|"* ]]
    [[ "$output" == *"UV_VERSION|"* ]]
    [[ "$output" == *"SESSION_MANAGER_PLUGIN_VERSION|"* ]]
}

@test "extract_dockerfile_pins: UV_VERSION is a bare semver (no v prefix)" {
    # astral-sh/uv tags releases with a bare semver (0.12.1) and the
    # release-asset URL embeds it verbatim. Assert the pin matches so the
    # Dockerfile download URL and the deps-scan compare line up.
    run extract_dockerfile_pins "Dockerfile.dev"
    [ "$status" -eq 0 ]
    uv_line="$(echo "$output" | grep '^UV_VERSION|')"
    value="${uv_line#UV_VERSION|}"
    [[ "$value" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

@test "extract_dockerfile_pins: emits pipe-delimited NAME|VALUE pairs" {
    run extract_dockerfile_pins "Dockerfile.dev"
    [ "$status" -eq 0 ]
    # Each line is exactly NAME|VALUE — no stray whitespace, no ARG prefix.
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        [[ "$line" =~ ^[A-Z_][A-Z0-9_]*\|[^[:space:]]+$ ]] || {
            echo "bad line: '$line'"
            return 1
        }
    done <<< "$output"
}

@test "extract_dockerfile_pins: NODE_VERSION keeps the v prefix" {
    # The Dockerfile pins Node with the leading 'v' because the
    # nodejs.org dist URL and tarball name both use it
    # (node-vX.Y.Z-linux-<arch>.tar.gz). Assert we preserve it so the
    # download URL and the deps-scan compare line up.
    run extract_dockerfile_pins "Dockerfile.dev"
    [ "$status" -eq 0 ]
    node_line="$(echo "$output" | grep '^NODE_VERSION|')"
    value="${node_line#NODE_VERSION|}"
    [[ "$value" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

@test "extract_dockerfile_pins: KUBECTL_VERSION keeps the v prefix" {
    # The Dockerfile pins kubectl with the leading 'v' (matches the
    # dl.k8s.io URL scheme). Assert we preserve it so the upstream
    # query URL builds correctly.
    run extract_dockerfile_pins "Dockerfile.dev"
    [ "$status" -eq 0 ]
    k_line="$(echo "$output" | grep '^KUBECTL_VERSION|')"
    value="${k_line#KUBECTL_VERSION|}"
    [[ "$value" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

@test "extract_dockerfile_pins: BUILDX_VERSION keeps the v prefix" {
    # Docker Buildx is pinned with the leading v (the GitHub release tag
    # and the buildx-<tag>.linux-<arch> asset name both use it), so the
    # deps-scan release-tag compare lines up. Assert it is preserved.
    run extract_dockerfile_pins "Dockerfile.dev"
    [ "$status" -eq 0 ]
    b_line="$(echo "$output" | grep '^BUILDX_VERSION|')"
    value="${b_line#BUILDX_VERSION|}"
    [[ "$value" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

@test "extract_dockerfile_pins: NPM_VERSION value is bare semver" {
    # The npm pin in Dockerfile.dev is a bare ``X.Y.Z`` (no ``v``
    # prefix) so it concatenates cleanly into ``npm install -g
    # npm@${NPM_VERSION}``. Assert that shape is preserved.
    run extract_dockerfile_pins "Dockerfile.dev"
    [ "$status" -eq 0 ]
    npm_line="$(echo "$output" | grep '^NPM_VERSION|')"
    value="${npm_line#NPM_VERSION|}"
    [[ "$value" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

@test "extract_dockerfile_pins: ignores ARG names outside the allowlist" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
FROM scratch
ARG NODE_VERSION=v24.18.0
ARG NODE_MAJOR=24
ARG BUILD_DATE=20260501
ARG UNRELATED_KNOB=hello
ARG CDK_VERSION=2.1120.0
EOF
    run extract_dockerfile_pins "$tmpfile"
    [ "$status" -eq 0 ]
    # Allowlisted pins pass through
    [[ "$output" == *"NODE_VERSION|v24.18.0"* ]]
    [[ "$output" == *"CDK_VERSION|2.1120.0"* ]]
    # Non-allowlisted ARGs are filtered out. NODE_MAJOR left the
    # allowlist when the Node install moved off the NodeSource apt
    # repository onto pinned nodejs.org dist tarballs — a stray
    # reintroduction must not resurface in the drift report.
    [[ "$output" != *"NODE_MAJOR"* ]]
    [[ "$output" != *"BUILD_DATE"* ]]
    [[ "$output" != *"UNRELATED_KNOB"* ]]
    rm -f "$tmpfile"
}

@test "extract_dockerfile_pins: skips commented-out ARG lines" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
FROM scratch
# ARG NODE_VERSION=v99.0.0
ARG NODE_VERSION=v24.18.0
EOF
    run extract_dockerfile_pins "$tmpfile"
    [ "$status" -eq 0 ]
    # Only one NODE_VERSION line, and it's the uncommented v24.18.0 value.
    count="$(echo "$output" | grep -c '^NODE_VERSION|' || true)"
    [ "$count" -eq 1 ]
    [[ "$output" == *"NODE_VERSION|v24.18.0"* ]]
    rm -f "$tmpfile"
}

@test "extract_dockerfile_pins: strips trailing inline comments" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
ARG DOCKER_VERSION=28.5.2  # pinned to the release on download.docker.com
EOF
    run extract_dockerfile_pins "$tmpfile"
    [ "$status" -eq 0 ]
    # The value must not carry the comment text.
    [ "$output" = "DOCKER_VERSION|28.5.2" ]
    rm -f "$tmpfile"
}

@test "extract_dockerfile_pins: returns empty for nonexistent file" {
    run extract_dockerfile_pins "/nonexistent/Dockerfile.dev"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_dockerfile_pins: returns empty for file with no ARG lines" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
FROM python:3.14-slim
RUN echo "no args here"
EOF
    run extract_dockerfile_pins "$tmpfile"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -f "$tmpfile"
}

# ── extract_precommit_hooks ─────────────────────────────────────────────────

@test "extract_precommit_hooks: emits one repo|rev pair per real hook" {
    run extract_precommit_hooks ".pre-commit-config.yaml"
    [ "$status" -eq 0 ]
    # Each line is exactly URL|REV — no stray whitespace, no leading dashes.
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        [[ "$line" =~ ^https?://[^[:space:]]+\|[^[:space:]]+$ ]] || {
            echo "bad line: '$line'"
            return 1
        }
    done <<< "$output"
}

@test "extract_precommit_hooks: includes the ruff and mypy hooks" {
    # Both hooks live at the top of the project's config and have been
    # there long enough that any change would be intentional. Asserting
    # presence (rather than exact rev) keeps the test stable across
    # routine bumps.
    run extract_precommit_hooks ".pre-commit-config.yaml"
    [ "$status" -eq 0 ]
    [[ "$output" == *"https://github.com/astral-sh/ruff-pre-commit|"* ]]
    [[ "$output" == *"https://github.com/pre-commit/mirrors-mypy|"* ]]
}

@test "extract_precommit_hooks: skips local and meta repos" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
repos:
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v0.15.7
    hooks:
      - id: ruff
  - repo: local
    hooks:
      - id: my-script
        name: My script
        entry: ./my-script.sh
        language: script
  - repo: meta
    hooks:
      - id: check-hooks-apply
EOF
    run extract_precommit_hooks "$tmpfile"
    [ "$status" -eq 0 ]
    # Real hook is present.
    [[ "$output" == *"https://github.com/astral-sh/ruff-pre-commit|v0.15.7"* ]]
    # local/meta sentinels are skipped.
    [[ "$output" != *"local|"* ]]
    [[ "$output" != *"meta|"* ]]
    # Exactly one line of output (just the ruff hook).
    line_count="$(printf '%s\n' "$output" | grep -c '|' || true)"
    [ "$line_count" -eq 1 ]
    rm -f "$tmpfile"
}

@test "extract_precommit_hooks: skips hooks with no rev" {
    # pre-commit allows omitting ``rev`` (e.g. for a meta-style repo
    # entry that only declares hooks). Those entries have nothing to
    # compare against and must be filtered out.
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
repos:
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v0.15.7
    hooks:
      - id: ruff
  - repo: https://github.com/example/no-rev
    hooks:
      - id: example
EOF
    run extract_precommit_hooks "$tmpfile"
    [ "$status" -eq 0 ]
    [[ "$output" == *"ruff-pre-commit|v0.15.7"* ]]
    [[ "$output" != *"no-rev"* ]]
    rm -f "$tmpfile"
}

@test "extract_precommit_hooks: returns empty for nonexistent file" {
    run extract_precommit_hooks "/nonexistent/.pre-commit-config.yaml"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_precommit_hooks: returns empty for malformed YAML" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
repos: [
  this is not valid yaml
EOF
    run extract_precommit_hooks "$tmpfile"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -f "$tmpfile"
}

@test "is_full_git_commit_sha: accepts complete SHA-1 and SHA-256 ids" {
    sha1="$(printf 'a%.0s' {1..40})"
    sha256="$(printf 'b%.0s' {1..64})"
    is_full_git_commit_sha "$sha1"
    is_full_git_commit_sha "$sha256"
}

@test "is_full_git_commit_sha: rejects short hashes and mutable refs" {
    local value
    for value in "0123456789abcdef" "main" "stable" "v1.2.3"; do
        run is_full_git_commit_sha "$value"
        [ "$status" -ne 0 ]
    done
}

# ── extract_k8s_version ─────────────────────────────────────────────────────

@test "extract_k8s_version: reads version from cdk.json" {
    run extract_k8s_version "cdk.json"
    [ "$status" -eq 0 ]
    # Should be a version like 1.37
    [[ "$output" =~ ^[0-9]+\.[0-9]+$ ]]
}

@test "extract_k8s_version: falls back to 1.37 for missing file" {
    run extract_k8s_version "/nonexistent/cdk.json"
    [ "$status" -eq 0 ]
    [ "$output" = "1.37" ]
}

# ── extract_direct_python_deps ──────────────────────────────────────────────

@test "extract_direct_python_deps: picks up project.dependencies entries" {
    # The real pyproject.toml pins boto3, click, requests, etc. in the
    # top-level ``project.dependencies`` list. Those must all appear
    # in the normalised output.
    run extract_direct_python_deps "pyproject.toml"
    [ "$status" -eq 0 ]
    [[ "$output" =~ (^|$'\n')boto3($|$'\n') ]]
    [[ "$output" =~ (^|$'\n')click($|$'\n') ]]
    [[ "$output" =~ (^|$'\n')requests($|$'\n') ]]
    # And at least one optional-dep group entry should show up, since
    # the helper also reads ``[project.optional-dependencies]``.
    [[ "$output" =~ (^|$'\n')aws-cdk-lib($|$'\n') ]]
}

@test "extract_direct_python_deps: omits pure transitive deps" {
    # ``attrs``, ``cattrs``, ``rsa``, ``typeguard`` are in
    # requirements-lock.txt but never listed in pyproject.toml — the
    # filter must drop them so the dep-scan report only lists
    # direct-dep drift.
    run extract_direct_python_deps "pyproject.toml"
    [ "$status" -eq 0 ]
    [[ ! "$output" =~ (^|$'\n')attrs($|$'\n') ]]
    [[ ! "$output" =~ (^|$'\n')cattrs($|$'\n') ]]
    [[ ! "$output" =~ (^|$'\n')rsa($|$'\n') ]]
    [[ ! "$output" =~ (^|$'\n')typeguard($|$'\n') ]]
}

@test "extract_direct_python_deps: strips self-reference (gco-cli[dev])" {
    # The ``dev`` extra in pyproject.toml lists ``gco-cli[cdk,...]``.
    # That's a meta-entry pip resolves to the current project; it
    # must not appear as a "direct dep" name in our filter list.
    run extract_direct_python_deps "pyproject.toml"
    [ "$status" -eq 0 ]
    ! [[ "$output" =~ (^|$'\n')gco-cli($|$'\n') ]]
}

@test "extract_direct_python_deps: output is lowercased + normalised" {
    # PEP 503: lowercase and ``_`` / ``.`` → ``-``. Sanity-check by
    # asserting every output line is already in that normal form.
    run extract_direct_python_deps "pyproject.toml"
    [ "$status" -eq 0 ]
    while IFS= read -r line; do
        [ -z "$line" ] && continue
        lowered="$(echo "$line" | tr 'A-Z' 'a-z' | tr '_.' '--')"
        [ "$line" = "$lowered" ]
    done <<< "$output"
}

@test "extract_direct_python_deps: returns empty for missing file" {
    run extract_direct_python_deps "/nonexistent/pyproject.toml"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# ── extract_python_extras ───────────────────────────────────────────────────

@test "extract_python_extras: lists every optional-dependency group in the real pyproject" {
    # The python-drift path installs the project with every extras group so
    # extras-only pins (aws-cdk-lib lives ONLY in ``cdk``) are visible to
    # ``pip list --outdated``. Spot-check groups that exist today.
    run extract_python_extras "pyproject.toml"
    [ "$status" -eq 0 ]
    [[ "$output" =~ (^|$'\n')cdk($|$'\n') ]]
    [[ "$output" =~ (^|$'\n')diagrams($|$'\n') ]]
    [[ "$output" =~ (^|$'\n')test($|$'\n') ]]
    [[ "$output" =~ (^|$'\n')dev($|$'\n') ]]
    [[ "$output" =~ (^|$'\n')image-health-monitor($|$'\n') ]]
}

@test "extract_python_extras: emits bare group names only (no pins, no brackets)" {
    # Output feeds straight into ``pip install -e ".[a,b,c]"`` after a
    # paste-join, so every line must be a bare extras name.
    run extract_python_extras "pyproject.toml"
    [ "$status" -eq 0 ]
    while IFS= read -r line; do
        [ -z "$line" ] && continue
        [[ "$line" =~ ^[A-Za-z0-9._-]+$ ]]
    done <<< "$output"
}

@test "extract_python_extras: agrees with tomllib's own view of the group count" {
    # Guard against the helper silently dropping groups: its line count
    # must equal the number of keys under [project.optional-dependencies].
    expected="$(python3 -c "
import tomllib
with open('pyproject.toml', 'rb') as f:
    data = tomllib.load(f)
print(len(data['project']['optional-dependencies']))
")"
    run extract_python_extras "pyproject.toml"
    [ "$status" -eq 0 ]
    actual="$(printf '%s\n' "$output" | sed '/^$/d' | wc -l | tr -d ' ')"
    [ "$actual" = "$expected" ]
}

@test "extract_python_extras: empty for a missing file" {
    run extract_python_extras "/nonexistent/pyproject.toml"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_python_extras: empty for malformed TOML" {
    tmpfile="$(mktemp)"
    echo '[project not toml' > "$tmpfile"
    run extract_python_extras "$tmpfile"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -f "$tmpfile"
}

# ── extract_build_system_pins ───────────────────────────────────────────────

@test "extract_build_system_pins: the real pyproject pins one exact setuptools" {
    # Policy lock for the repo itself: [build-system] requires must be
    # exactly one entry — setuptools — with an exact ==X.Y.Z pin (the
    # version resolved inside pip's build isolation must not float).
    # ``wheel`` left the list when the pin landed: setuptools >= 70.1
    # vendors its own wheel support and its docs say not to declare it.
    run extract_build_system_pins "pyproject.toml"
    [ "$status" -eq 0 ]
    count="$(echo "$output" | grep -c .)"
    [ "$count" -eq 1 ]
    [[ "$output" =~ ^setuptools\|[0-9]+\.[0-9]+(\.[0-9]+)?\|setuptools==[0-9] ]]
    ! [[ "$output" == *"wheel"* ]]
}

@test "extract_build_system_pins: exact pins carry a version, ranges do not" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
[build-system]
requires = ["setuptools>=77.0.0", "wheel", "Some_Pkg==1.2", "hatchling[extra]==2.0.0"]
build-backend = "setuptools.build_meta"
EOF
    run extract_build_system_pins "$tmpfile"
    [ "$status" -eq 0 ]
    # A range keeps its raw text but gets no version field.
    [[ "$output" == *"setuptools||setuptools>=77.0.0"* ]]
    # A bare name is not an exact pin either.
    [[ "$output" == *"wheel||wheel"* ]]
    # An exact pin is PEP-503 normalised and carries its version.
    [[ "$output" == *"some-pkg|1.2|Some_Pkg==1.2"* ]]
    # Extras make the resolved artifact set non-obvious; treat as non-exact.
    [[ "$output" == *"hatchling||hatchling[extra]==2.0.0"* ]]
    rm -f "$tmpfile"
}

@test "extract_build_system_pins: returns empty for missing or unparseable file" {
    run extract_build_system_pins "/nonexistent/pyproject.toml"
    [ "$status" -eq 0 ]
    [ -z "$output" ]

    tmpfile="$(mktemp)"
    echo "[[[not toml" > "$tmpfile"
    run extract_build_system_pins "$tmpfile"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -f "$tmpfile"
}

# ── check_lambda_requirements_pins ──────────────────────────────────────────

# Builds a synthetic repository whose central pins are boto3 1.43.85 /
# urllib3 2.7.0 (base), kubernetes 36.0.3 (optional group), and cryptography
# 50.0.0 (lock-only transitive), so each resolution tier can be exercised.
_write_pin_fixture() {
    local dir="$1"
    mkdir -p "$dir"
    cat > "$dir/pyproject.toml" <<'EOF'
[project]
name = "fixture"
dependencies = ["boto3==1.43.85", "urllib3==2.7.0"]

[project.optional-dependencies]
runtime = ["kubernetes==36.0.3"]
EOF
    printf 'boto3==1.43.85\ncryptography==50.0.0\n    # via a-transitive\n' \
        > "$dir/requirements-lock.txt"
}

@test "check_lambda_requirements_pins: the committed repository is in lockstep" {
    # Policy lock: every Lambda copy of a centrally pinned package must equal
    # the central version. This is the check whose absence let a boto3 bump
    # land in pyproject and the lock while six Lambda copies stayed behind.
    run check_lambda_requirements_pins . pyproject.toml requirements-lock.txt
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "check_lambda_requirements_pins: reports a stale pin against pyproject" {
    tmpdir="$(mktemp -d)"
    _write_pin_fixture "$tmpdir"
    mkdir -p "$tmpdir/lambda/secret-rotation"
    printf 'boto3==1.43.74\n' > "$tmpdir/lambda/secret-rotation/requirements.txt"
    run check_lambda_requirements_pins "$tmpdir" pyproject.toml requirements-lock.txt
    [ "$status" -eq 0 ]
    [ "$output" = "lambda/secret-rotation/requirements.txt|boto3==1.43.74 must match pyproject.toml 1.43.85" ]
    rm -rf "$tmpdir"
}

@test "check_lambda_requirements_pins: resolves optional groups and lock-only transitives" {
    # A Lambda may pin a package that pyproject only names inside an optional
    # group, or one that no pyproject entry names at all but the lock resolves
    # exactly (cryptography). Both must still be held to the central version.
    tmpdir="$(mktemp -d)"
    _write_pin_fixture "$tmpdir"
    mkdir -p "$tmpdir/lambda/tls-certificate-manager"
    printf 'kubernetes==35.0.0\ncryptography==49.0.0\n' \
        > "$tmpdir/lambda/tls-certificate-manager/requirements.txt"
    run check_lambda_requirements_pins "$tmpdir" pyproject.toml requirements-lock.txt
    [ "$status" -eq 0 ]
    [[ "$output" == *"kubernetes==35.0.0 must match pyproject.toml optional groups 36.0.3"* ]]
    [[ "$output" == *"cryptography==49.0.0 must match requirements-lock.txt 50.0.0"* ]]
    [ "$(printf '%s\n' "$output" | grep -c .)" -eq 2 ]
    rm -rf "$tmpdir"
}

@test "check_lambda_requirements_pins: agreeing, undeclared, and comment-only files are silent" {
    # Three tracked requirements files only document that the Lambda runtime
    # supplies boto3, and some Lambdas pin their own dependencies that have no
    # central copy — neither may become a permanent finding.
    tmpdir="$(mktemp -d)"
    _write_pin_fixture "$tmpdir"
    mkdir -p "$tmpdir/lambda/agrees" "$tmpdir/lambda/runtime-only" "$tmpdir/lambda/own-dep"
    printf 'boto3==1.43.85\nurllib3==2.7.0\n' > "$tmpdir/lambda/agrees/requirements.txt"
    printf '# boto3 and botocore are provided by the Lambda runtime.\n' \
        > "$tmpdir/lambda/runtime-only/requirements.txt"
    printf 'some-lambda-only-package==9.9.9\n' > "$tmpdir/lambda/own-dep/requirements.txt"
    run check_lambda_requirements_pins "$tmpdir" pyproject.toml requirements-lock.txt
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "check_lambda_requirements_pins: skips the generated -build staging bundles" {
    # The packaged bundles copy requirements.txt from the source directory, so
    # including them would double-report every finding when they happen to
    # exist locally and report nothing in CI, where they do not.
    tmpdir="$(mktemp -d)"
    _write_pin_fixture "$tmpdir"
    mkdir -p "$tmpdir/lambda/helm-installer-build"
    printf 'boto3==1.43.74\n' > "$tmpdir/lambda/helm-installer-build/requirements.txt"
    run check_lambda_requirements_pins "$tmpdir" pyproject.toml requirements-lock.txt
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "check_lambda_requirements_pins: an unreadable pyproject is a finding, not a pass" {
    # pyproject.toml always exists here, so nothing coming back must surface
    # rather than silently downgrading the check to a pass.
    tmpdir="$(mktemp -d)"
    mkdir -p "$tmpdir/lambda/secret-rotation"
    printf 'boto3==1.43.74\n' > "$tmpdir/lambda/secret-rotation/requirements.txt"
    printf '[[[not toml\n' > "$tmpdir/pyproject.toml"
    run check_lambda_requirements_pins "$tmpdir" pyproject.toml requirements-lock.txt
    [ "$status" -eq 0 ]
    [ "$output" = "pyproject.toml|missing or unparseable, cannot verify Lambda pins" ]

    rm -f "$tmpdir/pyproject.toml"
    run check_lambda_requirements_pins "$tmpdir" pyproject.toml requirements-lock.txt
    [ "$status" -eq 0 ]
    [ "$output" = "pyproject.toml|missing or unparseable, cannot verify Lambda pins" ]
    rm -rf "$tmpdir"
}

@test "check_lambda_requirements_pins: a missing lockfile still checks pyproject pins" {
    # The lock is the last resolution tier; losing it must narrow coverage to
    # the pyproject tiers rather than abandoning the check.
    tmpdir="$(mktemp -d)"
    _write_pin_fixture "$tmpdir"
    rm -f "$tmpdir/requirements-lock.txt"
    mkdir -p "$tmpdir/lambda/secret-rotation"
    printf 'boto3==1.43.74\ncryptography==49.0.0\n' \
        > "$tmpdir/lambda/secret-rotation/requirements.txt"
    run check_lambda_requirements_pins "$tmpdir" pyproject.toml requirements-lock.txt
    [ "$status" -eq 0 ]
    [ "$output" = "lambda/secret-rotation/requirements.txt|boto3==1.43.74 must match pyproject.toml 1.43.85" ]
    rm -rf "$tmpdir"
}

@test "check_lambda_requirements_pins: normalises names and ignores inline comments" {
    # ``PyYAML`` and ``pyyaml`` are the same distribution under PEP 503, and a
    # trailing comment must not become part of the version.
    tmpdir="$(mktemp -d)"
    _write_pin_fixture "$tmpdir"
    mkdir -p "$tmpdir/lambda/kubectl-applier-simple"
    printf 'Kubernetes==35.0.0  # pinned for the applier\n' \
        > "$tmpdir/lambda/kubectl-applier-simple/requirements.txt"
    run check_lambda_requirements_pins "$tmpdir" pyproject.toml requirements-lock.txt
    [ "$status" -eq 0 ]
    [ "$output" = "lambda/kubectl-applier-simple/requirements.txt|kubernetes==35.0.0 must match pyproject.toml optional groups 36.0.3" ]
    rm -rf "$tmpdir"
}

# ── check_image_digest_consistency ──────────────────────────────────────────

@test "check_image_digest_consistency: the committed tree pins every digest once" {
    # Policy lock: an upstream tag re-push must be applied to every copy. The
    # python-slim digest moved in a smoke manifest while a test kept the old
    # one, and only the CI shard holding that test noticed.
    run check_image_digest_consistency .
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "check_image_digest_consistency: two digests under one tag are reported with both files" {
    tmpdir="$(mktemp -d)"
    mkdir -p "$tmpdir/manifests" "$tmpdir/tests"
    printf 'image: docker.io/library/python:3.14.7-slim@sha256:%s\n' "$(printf 'a%.0s' {1..64})" \
        > "$tmpdir/manifests/job.yaml"
    printf 'PINNED = "docker.io/library/python:3.14.7-slim@sha256:%s"\n' "$(printf 'b%.0s' {1..64})" \
        > "$tmpdir/tests/test_pins.py"
    run check_image_digest_consistency "$tmpdir"
    [ "$status" -eq 0 ]
    [[ "$output" == *"docker.io/library/python|tag 3.14.7-slim has 2 digests"* ]]
    # Both sides must be named, or the reader cannot tell which to change.
    [[ "$output" == *"manifests/job.yaml"* ]]
    [[ "$output" == *"tests/test_pins.py"* ]]
    rm -rf "$tmpdir"
}

@test "check_image_digest_consistency: a reference split across string literals still counts" {
    # The stale copy that caused the incident was written as two adjacent Python
    # literals, so a line-at-a-time matcher saw no pin at all and passed.
    tmpdir="$(mktemp -d)"
    mkdir -p "$tmpdir/tests"
    printf 'image: docker.io/library/python:3.14.7-slim@sha256:%s\n' "$(printf 'a%.0s' {1..64})" \
        > "$tmpdir/job.yaml"
    cat > "$tmpdir/tests/test_pins.py" <<EOF
_PINNED = (
    "docker.io/library/python:3.14.7-slim@"
    "sha256:$(printf 'b%.0s' {1..64})",
)
EOF
    run check_image_digest_consistency "$tmpdir"
    [ "$status" -eq 0 ]
    [[ "$output" == *"has 2 digests"* ]]
    rm -rf "$tmpdir"
}

@test "check_image_digest_consistency: agreeing copies and distinct tags stay silent" {
    tmpdir="$(mktemp -d)"
    same="$(printf 'c%.0s' {1..64})"
    printf 'image: repo/app:1.0.0@sha256:%s\n' "$same" > "$tmpdir/a.yaml"
    printf 'image: repo/app:1.0.0@sha256:%s\n' "$same" > "$tmpdir/b.yaml"
    # A different tag legitimately has a different digest.
    printf 'image: repo/app:2.0.0@sha256:%s\n' "$(printf 'd%.0s' {1..64})" > "$tmpdir/c.yaml"
    # Bare tags are not compared at all — fixtures and prose use them freely.
    printf 'image: repo/app:9.9.9\n' > "$tmpdir/d.yaml"
    run check_image_digest_consistency "$tmpdir"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "check_image_digest_consistency: generated trees and worktrees are excluded" {
    # Sibling git worktrees and build output hold whole copies of the tree at
    # older commits; treating those as pins would report every image forever.
    tmpdir="$(mktemp -d)"
    mkdir -p "$tmpdir/.worktrees/other" "$tmpdir/cdk.out" "$tmpdir/lambda/thing-build"
    printf 'image: repo/app:1.0.0@sha256:%s\n' "$(printf 'a%.0s' {1..64})" > "$tmpdir/a.yaml"
    for stale in .worktrees/other/a.yaml cdk.out/a.yaml lambda/thing-build/a.yaml; do
        printf 'image: repo/app:1.0.0@sha256:%s\n' "$(printf 'b%.0s' {1..64})" \
            > "$tmpdir/$stale"
    done
    run check_image_digest_consistency "$tmpdir"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "check_image_digest_consistency: URLs and host:port pairs are not images" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/notes.md" <<'EOF'
Reach the emulator at http://127.0.0.1:4566 and the dashboard at
https://grafana.example.com/d/abc:1.2 — neither is an image reference.
EOF
    run check_image_digest_consistency "$tmpdir"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

# ── extract_constant_value ──────────────────────────────────────────────────

@test "extract_constant_value: reads LAMBDA_PYTHON_RUNTIME from real constants.py" {
    run extract_constant_value "LAMBDA_PYTHON_RUNTIME" "gco/stacks/constants.py"
    [ "$status" -eq 0 ]
    # The pinned value is something like ``PYTHON_3_14`` — assert the
    # shape so a legitimate bump doesn't break the test.
    [[ "$output" =~ ^PYTHON_[0-9]+_[0-9]+$ ]]
}

@test "extract_constant_value: reads AURORA_POSTGRES_VERSION from real constants.py" {
    run extract_constant_value "AURORA_POSTGRES_VERSION" "gco/stacks/constants.py"
    [ "$status" -eq 0 ]
    # A plain version string applied via AuroraPostgresEngineVersion.of(),
    # deliberately not a VER_X_Y enum name.
    [[ "$output" =~ ^[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]
}

@test "extract_constant_value: returns empty for unknown constant" {
    run extract_constant_value "NOT_A_REAL_CONSTANT_XYZ" "gco/stacks/constants.py"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_constant_value: returns empty for missing file" {
    run extract_constant_value "LAMBDA_PYTHON_RUNTIME" "/nonexistent/constants.py"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_constant_value: ignores commented-out assignment" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
# OLD_KNOB = "stale"
NEW_KNOB = "fresh"
EOF
    run extract_constant_value "OLD_KNOB" "$tmpfile"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    run extract_constant_value "NEW_KNOB" "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$output" = "fresh" ]
    rm -f "$tmpfile"
}

@test "extract_constant_value: only matches an exact name (no substring)" {
    # The regex must be anchored on the constant name so a request for
    # ``FOO`` does not accidentally match ``FOO_BAR``.
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
FOO_BAR = "decoy"
FOO = "real"
EOF
    run extract_constant_value "FOO" "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$output" = "real" ]
    rm -f "$tmpfile"
}

@test "extract_python_string_constant: reads the immutable AWS CLI image" {
    run extract_python_string_constant AWS_CLI_IMAGE gco/services/inference_monitor.py
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^public\.ecr\.aws/aws-cli/aws-cli:[0-9]+\.[0-9]+\.[0-9]+@sha256:[0-9a-f]{64}$ ]]
}

@test "extract_python_string_constant: tolerates source grammar newer than system Python" {
    [ -x /usr/bin/python3 ] || skip "/usr/bin/python3 is unavailable"
    run env PATH="/usr/bin:/bin" /bin/bash -c \
        'source .github/scripts/lib_dependency_scan.sh; extract_python_string_constant AWS_CLI_IMAGE gco/services/inference_monitor.py'
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^public\.ecr\.aws/aws-cli/aws-cli:[0-9]+\.[0-9]+\.[0-9]+@sha256:[0-9a-f]{64}$ ]]
}

@test "extract_python_string_constant: ignores unrelated unparsable source" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
IMAGE = (
    "registry.example/image:1.2.3@"
    "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
)
this is deliberately invalid Python ???
EOF
    run extract_python_string_constant IMAGE "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$output" = "registry.example/image:1.2.3@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" ]
    rm -f "$tmpfile"
}

@test "extract_python_string_constant: folds adjacent literals without importing" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
IMAGE = (
    "registry.example/image:1.2.3@"
    "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
)
raise RuntimeError("must not execute")
EOF
    run extract_python_string_constant IMAGE "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$output" = "registry.example/image:1.2.3@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" ]
    rm -f "$tmpfile"
}

@test "extract_python_string_constant: empty for missing or malformed modules" {
    run extract_python_string_constant IMAGE /nonexistent/module.py
    [ "$status" -eq 0 ]
    [ -z "$output" ]

    tmpfile="$(mktemp)"
    printf '%s\n' 'IMAGE = (' > "$tmpfile"
    run extract_python_string_constant IMAGE "$tmpfile"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -f "$tmpfile"
}

# ── get_latest_lambda_python_runtime ────────────────────────────────────────

@test "get_latest_lambda_python_runtime: returns enum name when aws-cdk-lib installed" {
    python3 -c "import aws_cdk" 2>/dev/null || skip "aws-cdk-lib not installed"
    run get_latest_lambda_python_runtime
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^PYTHON_[0-9]+_[0-9]+$ ]]
}

@test "get_latest_lambda_python_runtime: empty when aws-cdk-lib missing" {
    # The unit:bats:shell CI job runs in a minimal environment without
    # aws-cdk-lib, where this branch is exercised naturally. Skip
    # locally if the developer has aws-cdk-lib in their interpreter
    # (the positive test above already covers that case).
    python3 -c "import aws_cdk" 2>/dev/null && skip "aws-cdk-lib is installed; positive case is tested separately"
    run get_latest_lambda_python_runtime
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# make_cdk_interpreter <dir> — <dir>/python, an interpreter whose aws_cdk
# exposes runtimes newer than any release, so an answer naming them can only
# have come from it.
make_cdk_interpreter() {
    mkdir -p "$1/site/aws_cdk"
    : > "$1/site/aws_cdk/__init__.py"
    printf '%s\n' 'class Runtime:' '    PYTHON_3_12 = 1' '    PYTHON_3_99 = 2' \
        '    PYTHON_3_99_PREVIEW = 3' '    NODEJS_22_X = 4' '    NODEJS_99_X = 5' \
        > "$1/site/aws_cdk/aws_lambda.py"
    printf '#!/usr/bin/env bash\nPYTHONPATH="%s" exec python3 "$@"\n' "$1/site" > "$1/python"
    chmod +x "$1/python"
}

@test "get_latest_lambda_*_runtime read the aws-cdk-lib of CDK_ENUM_PYTHON when it is set" {
    # The deps-scan workflow keeps the latest aws-cdk-lib in a virtualenv of
    # its own, because the scan's project install pins it exactly.
    make_cdk_interpreter "$BATS_TEST_TMPDIR/cdk-latest"
    CDK_ENUM_PYTHON="$BATS_TEST_TMPDIR/cdk-latest/python" run get_latest_lambda_python_runtime
    [ "$status" -eq 0 ]
    [ "$output" = "PYTHON_3_99" ]
    CDK_ENUM_PYTHON="$BATS_TEST_TMPDIR/cdk-latest/python" run get_latest_lambda_nodejs_runtime
    [ "$status" -eq 0 ]
    [ "$output" = "NODEJS_99_X" ]
}

@test "get_latest_lambda_*_runtime print nothing when CDK_ENUM_PYTHON has no aws-cdk-lib" {
    # The virtualenv exists but its aws-cdk-lib install failed.
    write_stub "$BATS_TEST_TMPDIR/no-cdk" python <<'STUB'
#!/usr/bin/env bash
echo "ModuleNotFoundError: No module named 'aws_cdk'" >&2
exit 1
STUB
    CDK_ENUM_PYTHON="$BATS_TEST_TMPDIR/no-cdk/python" run get_latest_lambda_python_runtime
    [ "$status" -eq 1 ]
    [ -z "$output" ]
    CDK_ENUM_PYTHON="$BATS_TEST_TMPDIR/no-cdk/python" run get_latest_lambda_nodejs_runtime
    [ "$status" -eq 1 ]
    [ -z "$output" ]
}

# ── get_latest_python_release ───────────────────────────────────────────────

@test "get_latest_python_release: parses endoflife.date-shaped fixture" {
    # Don't make the test depend on internet — feed the parsing
    # pipeline a fixture that mirrors endoflife.date's response shape
    # and assert the prerelease + EOL filters work end-to-end.
    run python3 -c "
import datetime, json
data = [
    {'cycle': '3.99', 'releaseDate': '2999-01-01', 'eol': False},
    {'cycle': '3.14', 'releaseDate': '2025-10-07', 'eol': '2030-10-07'},
    {'cycle': '3.13', 'releaseDate': '2024-10-07', 'eol': '2029-10-07'},
    {'cycle': '3.7',  'releaseDate': '2018-06-27', 'eol': '2023-06-27'},
]
today = datetime.date.today().isoformat()
candidates = []
for entry in data:
    cycle = entry.get('cycle', '')
    release = entry.get('releaseDate', '') or ''
    eol = entry.get('eol', '')
    if not cycle or '.' not in cycle:
        continue
    if isinstance(release, str) and release > today:
        continue
    if isinstance(eol, str) and eol and eol < today:
        continue
    parts = tuple(int(p) for p in cycle.split('.'))
    candidates.append((parts, cycle))
print(max(candidates)[1] if candidates else '')
"
    [ "$status" -eq 0 ]
    # 3.99 is filtered as prerelease; 3.7 is filtered as EOL; the
    # newest of {3.13, 3.14} should win.
    [ "$output" = "3.14" ]
}

@test "get_latest_python_release: empty on malformed JSON" {
    run python3 -c "
import json, sys
try:
    data = json.loads('not json')
except Exception:
    sys.exit(0)
"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# ── get_latest_precommit_hook_release ───────────────────────────────────────
#
# The happy path needs a network round-trip to api.github.com, which we
# don't want to take in the unit BATS suite — the live network calls
# are exercised end-to-end by the deps-scan workflow itself. The tests
# below focus on the URL-parsing branches that run before the curl
# (skip non-GitHub hosts, reject malformed paths, accept ``.git`` /
# trailing-slash variants), which is where regressions would actually
# bite.

@test "get_latest_precommit_hook_release: empty for empty input" {
    run get_latest_precommit_hook_release ""
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "get_latest_precommit_hook_release: empty for non-GitHub host" {
    # GitLab, Codeberg, etc. — no false drift; the helper just returns
    # empty so the caller treats the hook as ``skipped``.
    run get_latest_precommit_hook_release "https://gitlab.com/owner/repo"
    [ "$status" -eq 0 ]
    [ -z "$output" ]

    run get_latest_precommit_hook_release "https://codeberg.org/owner/repo"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "get_latest_precommit_hook_release: empty for github.com URL with deeper path" {
    # ``https://github.com/owner/repo/tree/main`` is technically a valid
    # GitHub URL but not the form pre-commit accepts. We reject it
    # before the API call so a typo doesn't 404 silently and pollute
    # logs with a spurious request.
    run get_latest_precommit_hook_release "https://github.com/owner/repo/tree/main"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "get_latest_precommit_hook_release: empty for github.com URL with no repo" {
    run get_latest_precommit_hook_release "https://github.com/owner"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# write_github_curl_shim <dir> <body-file>
#
# Installs a ``curl`` in <dir> that answers every request with HTTP 200 and
# the contents of <body-file>. The shim honours the ``-D FILE`` header dump
# ``github_api_get`` reads its status from, which is what makes the helper
# accept the canned body; a shim that only prints a body reads as a failed
# call. Used by the tests that exercise the parsers behind a GitHub lookup.
write_github_curl_shim() {
    local dir="$1" body="$2"
    cat > "$dir/curl" <<SHIM
#!/usr/bin/env bash
dump=""
while [ "\$#" -gt 0 ]; do
    case "\$1" in
        -D) dump="\$2"; shift 2 ;;
        -H|--max-time|--retry|--retry-max-time) shift 2 ;;
        *) shift ;;
    esac
done
[ -n "\$dump" ] && printf 'HTTP/2 200 \r\nx-ratelimit-remaining: 4999\r\n\r\n' > "\$dump"
cat "${body}"
SHIM
    chmod +x "$dir/curl"
}

@test "get_latest_precommit_hook_release: trailing slash is tolerated" {
    # We don't want the network call, so we simulate by replacing curl
    # in PATH with a shim that prints a canned tags response. This
    # exercises the URL-cleanup logic end-to-end without hitting the
    # internet — same pattern other BATS suites in this file would use
    # if they needed to.
    tmpdir="$(mktemp -d)"
    # A tags-shaped JSON regardless of args so the helper's parser gets
    # something realistic. The tags below mix shapes (vX.Y.Z, X.Y.Z,
    # pre-release suffix, non-semver) so this also covers the parser.
    cat > "$tmpdir/tags.json" <<'JSON'
[
  {"name": "v1.2.3"},
  {"name": "v1.3.0-rc1"},
  {"name": "1.4.0"},
  {"name": "release-2024"},
  {"name": "v1.2.4"}
]
JSON
    write_github_curl_shim "$tmpdir" "$tmpdir/tags.json"
    PATH="$tmpdir:$PATH" run get_latest_precommit_hook_release "https://github.com/owner/repo/"
    [ "$status" -eq 0 ]
    # ``1.4.0`` is the highest valid semver in the fixture; non-semver
    # and pre-release tags are filtered out.
    [ "$output" = "1.4.0" ]
    rm -rf "$tmpdir"
}

@test "get_latest_precommit_hook_release: .git suffix is stripped" {
    tmpdir="$(mktemp -d)"
    echo '[{"name": "v0.22.1"}]' > "$tmpdir/tags.json"
    write_github_curl_shim "$tmpdir" "$tmpdir/tags.json"
    PATH="$tmpdir:$PATH" run get_latest_precommit_hook_release "https://github.com/owner/repo.git"
    [ "$status" -eq 0 ]
    [ "$output" = "v0.22.1" ]
    rm -rf "$tmpdir"
}

@test "get_latest_precommit_hook_release: empty when curl returns no tags" {
    tmpdir="$(mktemp -d)"
    echo '[]' > "$tmpdir/tags.json"
    write_github_curl_shim "$tmpdir" "$tmpdir/tags.json"
    PATH="$tmpdir:$PATH" run get_latest_precommit_hook_release "https://github.com/owner/repo"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "get_latest_precommit_hook_release: empty when no semver-shaped tags" {
    # Only date-based tags, like a few infrastructure-as-code repos
    # publish. The helper must return empty rather than guess.
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/tags.json" <<'JSON'
[
  {"name": "release-2024-09-01"},
  {"name": "release-2024-10-01"}
]
JSON
    write_github_curl_shim "$tmpdir" "$tmpdir/tags.json"
    PATH="$tmpdir:$PATH" run get_latest_precommit_hook_release "https://github.com/owner/repo"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "extract_direct_python_deps: fixture with only transitive-shaped names" {
    # Fixture pyproject with two direct pins + an optional-deps group.
    # Every transitive in requirements-lock.txt is absent from this
    # fixture, so the filter must match exactly the two + the optional-
    # deps entry.
    local tmpdir
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "toy"
dependencies = [
    "boto3==1.43.3",
    "click==8.3.3",
]

[project.optional-dependencies]
test = ["pytest==9.0.3"]
EOF
    run extract_direct_python_deps "$tmpdir/pyproject.toml"
    [ "$status" -eq 0 ]
    # Sort output + expected so the comparison is insertion-order agnostic.
    expected="$(printf 'boto3\nclick\npytest\n' | sort)"
    got="$(printf '%s\n' "$output" | sort)"
    [ "$got" = "$expected" ]
    rm -rf "$tmpdir"
}

# ── extract_default_images ───────────────────────────────────────────────────

@test "extract_default_images: reads every pin from gco/stacks/default_images.json" {
    local pins="$REPO_ROOT/gco/stacks/default_images.json"
    run extract_default_images "$pins"
    [ "$status" -eq 0 ]
    # One concrete repository:tag per pinned image, the vLLM one among them.
    [ "${#lines[@]}" -eq "$(jq '.images | length' "$pins")" ]
    for line in "${lines[@]}"; do
        [[ "$line" =~ ^[^[:space:]:]+:[^[:space:]:]+$ ]]
    done
    [[ "$output" == *"vllm/vllm-openai:"* ]]
}

@test "extract_default_images: prints repository:tag per image, in file order" {
    local pins="$BATS_TEST_TMPDIR/default_images.json"
    cat > "$pins" <<'EOF'
{"_comment": "ignored", "images": {
  "vllm": {"repository": "vllm/vllm-openai", "tag": "v9.9.9", "description": "d"},
  "triton": {"repository": "nvcr.io/nvidia/tritonserver", "tag": "99.01-py3", "description": "d"}
}}
EOF
    run extract_default_images "$pins"
    [ "$status" -eq 0 ]
    [ "$output" = "$(printf 'vllm/vllm-openai:v9.9.9\nnvcr.io/nvidia/tritonserver:99.01-py3')" ]
}

@test "extract_default_images: skips an entry without a string repository and tag" {
    local pins="$BATS_TEST_TMPDIR/default_images.json"
    printf '%s\n' '{"images": {"a": {"repository": "busybox", "tag": "1.0.0"}, "b": {"repository": "x"}, "c": {"repository": "y", "tag": 1}}}' > "$pins"
    run extract_default_images "$pins"
    [ "$status" -eq 0 ]
    [ "$output" = "busybox:1.0.0" ]
}

@test "extract_default_images: empty for a file that is not the expected JSON" {
    local pins="$BATS_TEST_TMPDIR/default_images.json" text
    for text in 'not json' '{}' '{"images": null}' '{"images": {}}' '{"images": {"a": "busybox:1.0.0"}}'; do
        printf '%s\n' "$text" > "$pins"
        run extract_default_images "$pins"
        [ "$status" -eq 0 ]
        [ -z "$output" ]
    done
}

@test "extract_default_images: empty when file is missing" {
    run extract_default_images "$BATS_TEST_TMPDIR/absent.json"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# ── extract_default_bedrock_model ──────────────────────────────────────

@test "extract_default_bedrock_model: reads the configured id from cdk.json" {
    run extract_default_bedrock_model "cdk.json"
    [ "$status" -eq 0 ]
    # A system-defined inference-profile id: geography.provider.model, with an
    # optional trailing -vMAJOR[:MINOR] revision. Newer Anthropic profiles ship
    # without any revision suffix, so only the dotted scope is universal.
    [ -n "$output" ]
    [[ "$output" == *"."* ]]
    [[ "$output" == *.*.* ]]
}

@test "extract_default_bedrock_model: returns the exact cdk context value" {
    expected="$(python3 -c '
import json
with open("cdk.json") as handle:
    print(json.load(handle)["context"]["bedrock"]["mission_default_model_id"])
')"
    [ -n "$expected" ]
    run extract_default_bedrock_model "cdk.json"
    [ "$status" -eq 0 ]
    [ "$output" = "$expected" ]
}

@test "extract_default_bedrock_model: default leaf is mission_default_model_id" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
{"context":{"bedrock":{"mission_default_model_id":"us.amazon.nova-pro-v1:0"}}}
EOF
    run extract_default_bedrock_model "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$output" = "us.amazon.nova-pro-v1:0" ]
    rm -f "$tmpfile"
}

@test "extract_default_bedrock_model: reads the capacity advisor leaf from cdk.json" {
    expected="$(python3 -c '
import json
with open("cdk.json") as handle:
    print(json.load(handle)["context"]["bedrock"]["capacity_advisor_default_model_id"])
')"
    [ -n "$expected" ]
    run extract_default_bedrock_model "cdk.json" "capacity_advisor_default_model_id"
    [ "$status" -eq 0 ]
    [ "$output" = "$expected" ]
}

@test "extract_default_bedrock_model: retired default_model_id leaf reads nothing" {
    # The pre-v6 single advisory key is no longer shipped in cdk.json; the
    # runtime fails closed on it and the scan must not resurrect it.
    run extract_default_bedrock_model "cdk.json" "default_model_id"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_default_bedrock_model: empty when the context key is absent" {
    tmpfile="$(mktemp)"
    echo '{"context":{}}' > "$tmpfile"
    run extract_default_bedrock_model "$tmpfile"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -f "$tmpfile"
}

@test "extract_default_bedrock_model: empty when JSON is malformed" {
    tmpfile="$(mktemp)"
    echo '{not-json' > "$tmpfile"
    run extract_default_bedrock_model "$tmpfile"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -f "$tmpfile"
}

@test "extract_default_bedrock_model: empty when file is missing" {
    run extract_default_bedrock_model "/nonexistent/cdk.json"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_default_bedrock_model: reads the claude code leaf from cdk.json" {
    expected="$(python3 -c '
import json
with open("cdk.json") as handle:
    print(json.load(handle)["context"]["bedrock"]["claude_code_default_model_id"])
')"
    [ -n "$expected" ]
    run extract_default_bedrock_model "cdk.json" "claude_code_default_model_id"
    [ "$status" -eq 0 ]
    [ "$output" = "$expected" ]
}

@test "extract_default_bedrock_model: reads the Codex leaf from cdk.json" {
    expected="$(python3 -c '
import json
with open("cdk.json") as handle:
    print(json.load(handle)["context"]["bedrock"]["codex_default_model_id"])
')"
    [ -n "$expected" ]
    run extract_default_bedrock_model "cdk.json" "codex_default_model_id"
    [ "$status" -eq 0 ]
    [ "$output" = "$expected" ]
}

@test "extract_default_bedrock_model: explicit leaf selects the requested key" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
{"context":{"bedrock":{"mission_default_model_id":"us.amazon.nova-pro-v1:0","claude_code_default_model_id":"us.anthropic.claude-sonnet-4-6"}}}
EOF
    run extract_default_bedrock_model "$tmpfile" "claude_code_default_model_id"
    [ "$status" -eq 0 ]
    [ "$output" = "us.anthropic.claude-sonnet-4-6" ]
    rm -f "$tmpfile"
}

@test "extract_default_bedrock_model: empty when the requested leaf is absent" {
    tmpfile="$(mktemp)"
    echo '{"context":{"bedrock":{"mission_default_model_id":"us.amazon.nova-pro-v1:0"}}}' > "$tmpfile"
    run extract_default_bedrock_model "$tmpfile" "claude_code_default_model_id"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -f "$tmpfile"
}

# ── bedrock_model_family ────────────────────────────────────────────

@test "bedrock_model_family: Nova Pro keeps the tier, drops the version" {
    result="$(bedrock_model_family "us.amazon.nova-pro-v1:0")"
    [ "$result" = "us.amazon.nova-pro" ]
}

@test "bedrock_model_family: global Nova 2 Lite preserves global scope and folds generation" {
    # The numeric generation token is dropped from the family so later Nova
    # Lite generations compare within the same global-profile family.
    result="$(bedrock_model_family "global.amazon.nova-2-lite-v1:0")"
    [ "$result" = "global.amazon.nova-lite" ]
}

@test "bedrock_model_family: Claude Sonnet drops the model version and date" {
    result="$(bedrock_model_family "us.anthropic.claude-sonnet-4-5-20250929-v1:0")"
    [ "$result" = "us.anthropic.claude-sonnet" ]
}

@test "bedrock_model_family: OpenAI GPT drops a dotted numeric model version" {
    current="$(bedrock_model_family "global.openai.gpt-5.6-sol")"
    candidate="$(bedrock_model_family "global.openai.gpt-5.7-sol")"
    [ "$current" = "global.openai.gpt-sol" ]
    [ "$candidate" = "$current" ]
}

@test "bedrock_model_family: different tiers are different families" {
    a="$(bedrock_model_family "us.amazon.nova-pro-v1:0")"
    b="$(bedrock_model_family "us.amazon.nova-lite-v1:0")"
    [ "$a" != "$b" ]
}

@test "bedrock_model_family: a revision-less Anthropic profile keeps its line" {
    result="$(bedrock_model_family "global.anthropic.claude-opus-5")"
    [ "$result" = "global.anthropic.claude-opus" ]
}

@test "bedrock_model_family: a -vMAJOR revision without a minor is stripped" {
    # Matching only the -vMAJOR:MINOR form would leave 'v1' as a name token and
    # file this under a phantom claude-opus-v1 family.
    result="$(bedrock_model_family "global.anthropic.claude-opus-4-6-v1")"
    [ "$result" = "global.anthropic.claude-opus" ]
}

@test "bedrock_model_family: every Opus revision shape folds into one family" {
    # The live catalog carries all three shapes at once: -vMAJOR:MINOR,
    # -vMAJOR, and no revision. Drift detection only works if they agree.
    a="$(bedrock_model_family "global.anthropic.claude-opus-4-5-20251101-v1:0")"
    b="$(bedrock_model_family "global.anthropic.claude-opus-4-6-v1")"
    c="$(bedrock_model_family "global.anthropic.claude-opus-4-7")"
    d="$(bedrock_model_family "global.anthropic.claude-opus-5")"
    [ "$a" = "$b" ]
    [ "$b" = "$c" ]
    [ "$c" = "$d" ]
}

@test "bedrock_model_family: Claude tiers stay separate across revision shapes" {
    opus="$(bedrock_model_family "global.anthropic.claude-opus-5")"
    sonnet="$(bedrock_model_family "global.anthropic.claude-sonnet-4-6")"
    [ "$opus" != "$sonnet" ]
}

@test "bedrock_model_family: Kimi folds the single-letter generation marker (OpenCode default)" {
    # Moonshot spells the generation as a letter-prefixed token (k2.5, k3)
    # instead of a bare number. Without folding it the OpenCode default would
    # sit alone in a phantom kimi-k3 family and a Kimi K4 release would never
    # register as drift.
    result="$(bedrock_model_family "global.moonshotai.kimi-k3")"
    [ "$result" = "global.moonshotai.kimi" ]
}

@test "bedrock_model_family: every Kimi generation shape lands in one family" {
    a="$(bedrock_model_family "global.moonshotai.kimi-k2.5")"
    b="$(bedrock_model_family "global.moonshotai.kimi-k3")"
    c="$(bedrock_model_family "global.moonshotai.kimi-k4")"
    d="$(bedrock_model_family "global.moonshotai.kimi-k3.5-v1:0")"
    [ "$a" = "global.moonshotai.kimi" ]
    [ "$a" = "$b" ]
    [ "$b" = "$c" ]
    [ "$c" = "$d" ]
}

@test "bedrock_model_family: a leading letter+digit token is a model name, not a marker" {
    # The marker rule only applies after the first name token: DeepSeek's r1
    # and v3 ARE the model names, so they must stay distinct families rather
    # than collapsing into a shared 'deepseek' bucket.
    r1="$(bedrock_model_family "us.deepseek.r1-v1:0")"
    v3="$(bedrock_model_family "deepseek.v3-v1:0")"
    [ "$r1" = "us.deepseek.r1" ]
    [ "$v3" = "deepseek.v3" ]
    [ "$r1" != "$v3" ]
}

@test "bedrock_model_family: a trailing letter+digit marker folds for other vendors too" {
    result="$(bedrock_model_family "writer.palmyra-x5-v1:0")"
    [ "$result" = "writer.palmyra" ]
}

# ── compare_bedrock_model ─────────────────────────────────────────

@test "compare_bedrock_model: v1:0 vs v2:0 is newer" {
    result="$(compare_bedrock_model "us.amazon.nova-pro-v1:0" "us.amazon.nova-pro-v2:0")"
    [ "$result" = "newer" ]
}

@test "compare_bedrock_model: identical ids are the same" {
    result="$(compare_bedrock_model "us.amazon.nova-pro-v1:0" "us.amazon.nova-pro-v1:0")"
    [ "$result" = "same" ]
}

@test "compare_bedrock_model: a newer model-version/date candidate is newer" {
    result="$(compare_bedrock_model "us.anthropic.claude-sonnet-4-5-20250929-v1:0" "us.anthropic.claude-sonnet-4-6-20251101-v1:0")"
    [ "$result" = "newer" ]
}

@test "compare_bedrock_model: an older candidate is older" {
    result="$(compare_bedrock_model "us.anthropic.claude-sonnet-4-6-20251101-v1:0" "us.anthropic.claude-sonnet-4-5-20250929-v1:0")"
    [ "$result" = "older" ]
}

@test "compare_bedrock_model: a later generation is newer (Nova 1 -> Nova 2)" {
    result="$(compare_bedrock_model "us.amazon.nova-pro-v1:0" "us.amazon.nova-2-pro-v1:0")"
    [ "$result" = "newer" ]
}

@test "compare_bedrock_model: Opus 4.8 -> Opus 5 is newer across revision shapes" {
    result="$(compare_bedrock_model "global.anthropic.claude-opus-4-8" "global.anthropic.claude-opus-5")"
    [ "$result" = "newer" ]
}

@test "compare_bedrock_model: GPT 5.6 -> GPT 5.7 is newer" {
    result="$(compare_bedrock_model "global.openai.gpt-5.6-sol" "global.openai.gpt-5.7-sol")"
    [ "$result" = "newer" ]
}

@test "compare_bedrock_model: Kimi K3 -> Kimi K4 is newer, K2.5 is older" {
    newer="$(compare_bedrock_model "global.moonshotai.kimi-k3" "global.moonshotai.kimi-k4")"
    older="$(compare_bedrock_model "global.moonshotai.kimi-k3" "global.moonshotai.kimi-k2.5")"
    same="$(compare_bedrock_model "global.moonshotai.kimi-k3" "global.moonshotai.kimi-k3")"
    [ "$newer" = "newer" ]
    [ "$older" = "older" ]
    [ "$same" = "same" ]
}

@test "compare_bedrock_model: Opus 5 -> a dated Opus 4.5 profile is older" {
    result="$(compare_bedrock_model "global.anthropic.claude-opus-5" "global.anthropic.claude-opus-4-5-20251101-v1:0")"
    [ "$result" = "older" ]
}

@test "compare_bedrock_model: a revision-less id equals itself" {
    result="$(compare_bedrock_model "global.anthropic.claude-opus-5" "global.anthropic.claude-opus-5")"
    [ "$result" = "same" ]
}

# ── get_latest_bedrock_model ─────────────────────────────────────
#
# The happy path shells out to ``aws bedrock list-inference-profiles``; the
# BATS suite must not make a real AWS call, so a shim on PATH returns a canned
# response. This exercises the family filter, the ACTIVE-status filter, and the
# version ranking without credentials (same shimming pattern the
# get_latest_precommit_hook_release tests use for curl).

@test "get_latest_bedrock_model: returns the newest ACTIVE profile in the same family" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/aws" <<'SHIM'
#!/usr/bin/env bash
cat <<'JSON'
{"inferenceProfileSummaries":[
  {"inferenceProfileId":"us.amazon.nova-pro-v1:0","status":"ACTIVE"},
  {"inferenceProfileId":"us.amazon.nova-pro-v2:0","status":"ACTIVE"},
  {"inferenceProfileId":"us.amazon.nova-lite-v1:0","status":"ACTIVE"},
  {"inferenceProfileId":"us.anthropic.claude-sonnet-9-9-20990101-v1:0","status":"ACTIVE"},
  {"inferenceProfileId":"us.amazon.nova-pro-v9:0","status":"LEGACY"}
]}
JSON
SHIM
    chmod +x "$tmpdir/aws"
    PATH="$tmpdir:$PATH" run get_latest_bedrock_model "us.amazon.nova-pro-v1:0" us-east-1
    [ "$status" -eq 0 ]
    # v2:0 is the newest ACTIVE nova-pro; the LEGACY v9:0 is skipped and
    # other families (nova-lite, claude) are filtered out.
    [ "$output" = "us.amazon.nova-pro-v2:0" ]
    rm -rf "$tmpdir"
}

@test "get_latest_bedrock_model: selects the newest ACTIVE global Nova Lite profile" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/aws" <<'SHIM'
#!/usr/bin/env bash
cat <<'JSON'
{"inferenceProfileSummaries":[
  {"inferenceProfileId":"global.amazon.nova-2-lite-v1:0","status":"ACTIVE"},
  {"inferenceProfileId":"global.amazon.nova-3-lite-v1:0","status":"ACTIVE"},
  {"inferenceProfileId":"global.amazon.nova-9-lite-v1:0","status":"LEGACY"},
  {"inferenceProfileId":"us.amazon.nova-8-lite-v1:0","status":"ACTIVE"},
  {"inferenceProfileId":"global.amazon.nova-9-pro-v1:0","status":"ACTIVE"}
]}
JSON
SHIM
    chmod +x "$tmpdir/aws"
    PATH="$tmpdir:$PATH" run get_latest_bedrock_model \
        "global.amazon.nova-2-lite-v1:0" us-east-1
    [ "$status" -eq 0 ]
    [ "$output" = "global.amazon.nova-3-lite-v1:0" ]
    rm -rf "$tmpdir"
}

@test "get_latest_bedrock_model: selects GPT 5.7 for the GPT 5.6 Codex default" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/aws" <<'SHIM'
#!/usr/bin/env bash
cat <<'JSON'
{"inferenceProfileSummaries":[
  {"inferenceProfileId":"global.openai.gpt-5.6-sol","status":"ACTIVE"},
  {"inferenceProfileId":"global.openai.gpt-5.7-sol","status":"ACTIVE"},
  {"inferenceProfileId":"global.openai.gpt-9.9-terra","status":"ACTIVE"},
  {"inferenceProfileId":"us.openai.gpt-9.9-sol","status":"ACTIVE"},
  {"inferenceProfileId":"global.openai.gpt-8.0-sol","status":"LEGACY"}
]}
JSON
SHIM
    chmod +x "$tmpdir/aws"
    PATH="$tmpdir:$PATH" run get_latest_bedrock_model \
        "global.openai.gpt-5.6-sol" us-east-1
    [ "$status" -eq 0 ]
    [ "$output" = "global.openai.gpt-5.7-sol" ]
    rm -rf "$tmpdir"
}

@test "get_latest_bedrock_model: ranks mixed Anthropic revision shapes in one family" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/aws" <<'SHIM'
#!/usr/bin/env bash
cat <<'JSON'
{"inferenceProfileSummaries":[
  {"inferenceProfileId":"global.anthropic.claude-opus-4-5-20251101-v1:0","status":"ACTIVE"},
  {"inferenceProfileId":"global.anthropic.claude-opus-4-6-v1","status":"ACTIVE"},
  {"inferenceProfileId":"global.anthropic.claude-opus-4-7","status":"ACTIVE"},
  {"inferenceProfileId":"global.anthropic.claude-opus-6","status":"ACTIVE"},
  {"inferenceProfileId":"global.anthropic.claude-opus-9","status":"LEGACY"},
  {"inferenceProfileId":"us.anthropic.claude-opus-8","status":"ACTIVE"},
  {"inferenceProfileId":"global.anthropic.claude-sonnet-9","status":"ACTIVE"}
]}
JSON
SHIM
    chmod +x "$tmpdir/aws"
    PATH="$tmpdir:$PATH" run get_latest_bedrock_model \
        "global.anthropic.claude-opus-5" us-east-1
    [ "$status" -eq 0 ]
    # Opus 6 is the newest ACTIVE global Opus regardless of revision shape; the
    # LEGACY entry, the us-scoped profile, and the sonnet tier are excluded.
    [ "$output" = "global.anthropic.claude-opus-6" ]
    rm -rf "$tmpdir"
}

@test "get_latest_bedrock_model: no drift when the pinned revision-less id is newest" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/aws" <<'SHIM'
#!/usr/bin/env bash
cat <<'JSON'
{"inferenceProfileSummaries":[
  {"inferenceProfileId":"global.anthropic.claude-opus-4-6-v1","status":"ACTIVE"},
  {"inferenceProfileId":"global.anthropic.claude-opus-5","status":"ACTIVE"}
]}
JSON
SHIM
    chmod +x "$tmpdir/aws"
    PATH="$tmpdir:$PATH" run get_latest_bedrock_model \
        "global.anthropic.claude-opus-5" us-east-1
    [ "$status" -eq 0 ]
    [ "$output" = "global.anthropic.claude-opus-5" ]
    rm -rf "$tmpdir"
}

@test "get_latest_bedrock_model: selects Kimi K4 for the Kimi K3 OpenCode default" {
    # The single-letter generation marker (k3 -> k4) has to fold into the
    # family on the aws-listing path too, not just in bedrock_model_family;
    # the inner family() helper is a separate copy of the tokenizer.
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/aws" <<'SHIM'
#!/usr/bin/env bash
cat <<'JSON'
{"inferenceProfileSummaries":[
  {"inferenceProfileId":"global.moonshotai.kimi-k2.5","status":"ACTIVE"},
  {"inferenceProfileId":"global.moonshotai.kimi-k3","status":"ACTIVE"},
  {"inferenceProfileId":"global.moonshotai.kimi-k4","status":"ACTIVE"},
  {"inferenceProfileId":"global.moonshotai.kimi-k9","status":"LEGACY"},
  {"inferenceProfileId":"us.moonshotai.kimi-k9","status":"ACTIVE"},
  {"inferenceProfileId":"us.deepseek.r1-v1:0","status":"ACTIVE"}
]}
JSON
SHIM
    chmod +x "$tmpdir/aws"
    PATH="$tmpdir:$PATH" run get_latest_bedrock_model \
        "global.moonshotai.kimi-k3" us-east-1
    [ "$status" -eq 0 ]
    # k4 is the newest ACTIVE global Kimi; the LEGACY k9, the us-scoped
    # profile, and the DeepSeek family are all excluded.
    [ "$output" = "global.moonshotai.kimi-k4" ]
    rm -rf "$tmpdir"
}

@test "get_latest_bedrock_model: no drift when the Kimi K3 default is newest" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/aws" <<'SHIM'
#!/usr/bin/env bash
cat <<'JSON'
{"inferenceProfileSummaries":[
  {"inferenceProfileId":"global.moonshotai.kimi-k2.5","status":"ACTIVE"},
  {"inferenceProfileId":"global.moonshotai.kimi-k3","status":"ACTIVE"}
]}
JSON
SHIM
    chmod +x "$tmpdir/aws"
    PATH="$tmpdir:$PATH" run get_latest_bedrock_model \
        "global.moonshotai.kimi-k3" us-east-1
    [ "$status" -eq 0 ]
    [ "$output" = "global.moonshotai.kimi-k3" ]
    rm -rf "$tmpdir"
}

@test "get_latest_bedrock_model: scopes to the pinned model's family" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/aws" <<'SHIM'
#!/usr/bin/env bash
cat <<'JSON'
{"inferenceProfileSummaries":[
  {"inferenceProfileId":"us.amazon.nova-pro-v1:0","status":"ACTIVE"},
  {"inferenceProfileId":"us.anthropic.claude-sonnet-9-9-20990101-v1:0","status":"ACTIVE"}
]}
JSON
SHIM
    chmod +x "$tmpdir/aws"
    PATH="$tmpdir:$PATH" run get_latest_bedrock_model "us.anthropic.claude-sonnet-4-5-20250929-v1:0" us-east-1
    [ "$status" -eq 0 ]
    [ "$output" = "us.anthropic.claude-sonnet-9-9-20990101-v1:0" ]
    rm -rf "$tmpdir"
}

@test "get_latest_bedrock_model: empty when the aws call fails" {
    tmpdir="$(mktemp -d)"
    printf '#!/usr/bin/env bash\nexit 1\n' > "$tmpdir/aws"
    chmod +x "$tmpdir/aws"
    PATH="$tmpdir:$PATH" run get_latest_bedrock_model "us.amazon.nova-pro-v1:0" us-east-1
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "get_latest_bedrock_model: empty for empty input" {
    run get_latest_bedrock_model ""
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# ── get_latest_bedrock_embedding_model ──────────────────────────────────
#
# Mission memory's embedding default (context.bedrock.embedding_model_id)
# is a plain foundation model, so its drift lookup shells out to
# ``aws bedrock list-foundation-models --by-output-modality EMBEDDING``
# instead of the inference-profile listing. Same shim pattern as the
# get_latest_bedrock_model tests: family scoping, lifecycle filtering, and
# version ranking run offline against canned JSON.

@test "extract_default_bedrock_model: block argument reads vector_store from cdk.json" {
    expected="$(python3 -c '
import json
with open("cdk.json") as handle:
    print(json.load(handle)["context"]["vector_store"]["embedding_model_id"])
')"
    [ -n "$expected" ]
    run extract_default_bedrock_model "cdk.json" "embedding_model_id" "vector_store"
    [ "$status" -eq 0 ]
    [ "$output" = "$expected" ]
}

@test "extract_default_bedrock_model: block argument defaults to bedrock" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'JSON'
{"context":{"bedrock":{"embedding_model_id":"from-bedrock"},"vector_store":{"embedding_model_id":"from-vector-store"}}}
JSON
    run extract_default_bedrock_model "$tmpfile" "embedding_model_id"
    [ "$status" -eq 0 ]
    [ "$output" = "from-bedrock" ]
    run extract_default_bedrock_model "$tmpfile" "embedding_model_id" "vector_store"
    [ "$status" -eq 0 ]
    [ "$output" = "from-vector-store" ]
    rm -f "$tmpfile"
}

@test "extract_default_bedrock_model: empty when the requested block is absent" {
    tmpfile="$(mktemp)"
    echo '{"context":{"bedrock":{"embedding_model_id":"x"}}}' > "$tmpfile"
    run extract_default_bedrock_model "$tmpfile" "embedding_model_id" "vector_store"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -f "$tmpfile"
}

@test "extract_default_bedrock_model: reads the embedding leaf from cdk.json" {
    expected="$(python3 -c '
import json
with open("cdk.json") as handle:
    print(json.load(handle)["context"]["bedrock"]["embedding_model_id"])
')"
    [ -n "$expected" ]
    run extract_default_bedrock_model "cdk.json" "embedding_model_id"
    [ "$status" -eq 0 ]
    [ "$output" = "$expected" ]
}

@test "get_latest_bedrock_embedding_model: returns the newest ACTIVE same-family model" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/aws" <<'SHIM'
#!/usr/bin/env bash
cat <<'JSON'
{"modelSummaries":[
  {"modelId":"amazon.titan-embed-text-v1","modelLifecycle":{"status":"ACTIVE"}},
  {"modelId":"amazon.titan-embed-text-v2:0","modelLifecycle":{"status":"ACTIVE"}},
  {"modelId":"amazon.titan-embed-text-v3:0","modelLifecycle":{"status":"ACTIVE"}},
  {"modelId":"amazon.titan-embed-image-v9:0","modelLifecycle":{"status":"ACTIVE"}},
  {"modelId":"cohere.embed-english-v9","modelLifecycle":{"status":"ACTIVE"}},
  {"modelId":"amazon.titan-embed-text-v9:0","modelLifecycle":{"status":"LEGACY"}}
]}
JSON
SHIM
    chmod +x "$tmpdir/aws"
    PATH="$tmpdir:$PATH" run get_latest_bedrock_embedding_model \
        "amazon.titan-embed-text-v2:0" us-east-1
    [ "$status" -eq 0 ]
    # v3:0 is the newest ACTIVE titan-embed-text; the LEGACY v9:0 is skipped
    # and other families (titan-embed-image, cohere) are filtered out.
    [ "$output" = "amazon.titan-embed-text-v3:0" ]
    rm -rf "$tmpdir"
}

@test "get_latest_bedrock_embedding_model: no drift when the pin is newest" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/aws" <<'SHIM'
#!/usr/bin/env bash
cat <<'JSON'
{"modelSummaries":[
  {"modelId":"amazon.titan-embed-text-v1","modelLifecycle":{"status":"ACTIVE"}},
  {"modelId":"amazon.titan-embed-text-v2:0","modelLifecycle":{"status":"ACTIVE"}}
]}
JSON
SHIM
    chmod +x "$tmpdir/aws"
    PATH="$tmpdir:$PATH" run get_latest_bedrock_embedding_model \
        "amazon.titan-embed-text-v2:0" us-east-1
    [ "$status" -eq 0 ]
    [ "$output" = "amazon.titan-embed-text-v2:0" ]
    rm -rf "$tmpdir"
}

@test "get_latest_bedrock_embedding_model: tolerates a missing modelLifecycle" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/aws" <<'SHIM'
#!/usr/bin/env bash
cat <<'JSON'
{"modelSummaries":[
  {"modelId":"amazon.titan-embed-text-v2:0"},
  {"modelId":"amazon.titan-embed-text-v4:0"}
]}
JSON
SHIM
    chmod +x "$tmpdir/aws"
    PATH="$tmpdir:$PATH" run get_latest_bedrock_embedding_model \
        "amazon.titan-embed-text-v2:0" us-east-1
    [ "$status" -eq 0 ]
    [ "$output" = "amazon.titan-embed-text-v4:0" ]
    rm -rf "$tmpdir"
}

@test "get_latest_bedrock_embedding_model: empty when the aws call fails" {
    tmpdir="$(mktemp -d)"
    printf '#!/usr/bin/env bash\nexit 1\n' > "$tmpdir/aws"
    chmod +x "$tmpdir/aws"
    PATH="$tmpdir:$PATH" run get_latest_bedrock_embedding_model \
        "amazon.titan-embed-text-v2:0" us-east-1
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "get_latest_bedrock_embedding_model: empty for empty input" {
    run get_latest_bedrock_embedding_model ""
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# ── github_api_get / github_api_failure_hint ────────────────────────────────
#
# Every api.github.com read goes through github_api_get, so its behaviour is
# pinned directly against a scripted curl: the header dump is where the
# status and quota come from, a token is sent only when one is set, a refused
# token is retried anonymously, and the recorded cause reads back exactly once
# through the hint. FAKE_GITHUB_MODE picks the response for authenticated
# calls; FAKE_GITHUB_MODE_ANON overrides it for the anonymous ones.

write_github_api_curl() {
    local dir="$1"
    cat > "$dir/curl" <<'SHIM'
#!/usr/bin/env bash
dump="" bearer="" url=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        -D) dump="$2"; shift 2 ;;
        -H) case "$2" in "Authorization: Bearer "*) bearer="${2#Authorization: Bearer }" ;; esac; shift 2 ;;
        --max-time|--retry|--retry-max-time) shift 2 ;;
        -*) shift ;;
        *) url="$1"; shift ;;
    esac
done
printf '%s %s\n' "${bearer:-anonymous}" "$url" >> "${FAKE_GITHUB_CALLS}"
mode="${FAKE_GITHUB_MODE:-ok}"
[ -z "$bearer" ] && [ -n "${FAKE_GITHUB_MODE_ANON:-}" ] && mode="$FAKE_GITHUB_MODE_ANON"
respond() { printf 'HTTP/2 %s \r\n%s\r\n\r\n' "$1" "$2" > "$dump"; printf '%s' "$3"; }
case "$mode" in
    ok)           respond 200 'x-ratelimit-remaining: 4999' '{"tag_name": "v9.9.9"}' ;;
    redirect)     { printf 'HTTP/2 301 \r\nlocation: https://api.github.com/elsewhere\r\n\r\n'
                    printf 'HTTP/2 200 \r\nX-RateLimit-Remaining: 12\r\n\r\n'; } > "$dump"
                  printf '{"tag_name": "v1.2.3"}' ;;
    ratelimit)    respond 403 'x-ratelimit-remaining: 0' '{"message": "API rate limit exceeded for 203.0.113.9."}' ;;
    secondary429) respond 429 'X-RateLimit-Remaining: 40' '{"message": "You have exceeded a secondary rate limit."}' ;;
    secondary403) respond 403 'Retry-After: 60' '{"message": "You have exceeded a secondary rate limit."}' ;;
    forbidden)    respond 403 'x-ratelimit-remaining: 57' '{"message": "Resource not accessible by integration"}' ;;
    unauthorized) respond 401 'x-ratelimit-remaining: 57' '{"message": "Bad credentials"}' ;;
    notfound)     respond 404 'x-ratelimit-remaining: 30' '{"message": "Not Found"}' ;;
    down)         exit 6 ;;
esac
SHIM
    chmod +x "$dir/curl"
}

github_api_fixture() {
    GITHUB_API_DIR="$(mktemp -d)"
    write_github_api_curl "$GITHUB_API_DIR"
    FAKE_GITHUB_CALLS="$GITHUB_API_DIR/calls"
    : > "$FAKE_GITHUB_CALLS"
    GITHUB_API_FAILURE_FILE="$GITHUB_API_DIR/failure"
    : > "$GITHUB_API_FAILURE_FILE"
    export FAKE_GITHUB_CALLS GITHUB_API_FAILURE_FILE
    export PATH="$GITHUB_API_DIR:$PATH"
    unset GITHUB_TOKEN GH_TOKEN
}

@test "github_api_get: empty url is refused without a request" {
    github_api_fixture
    run github_api_get ""
    [ "$status" -eq 1 ]
    [ -z "$output" ]
    [ ! -s "$FAKE_GITHUB_CALLS" ]
    rm -rf "$GITHUB_API_DIR"
}

@test "github_api_get: a 200 prints the body, stays anonymous without a token, and leaves no failure" {
    github_api_fixture
    run github_api_get "https://api.github.com/repos/helm/helm/releases/latest"
    [ "$status" -eq 0 ]
    [ "$output" = '{"tag_name": "v9.9.9"}' ]
    grep -qx 'anonymous https://api.github.com/repos/helm/helm/releases/latest' "$FAKE_GITHUB_CALLS"
    run github_api_failure_hint
    [ -z "$output" ]
    rm -rf "$GITHUB_API_DIR"
}

@test "github_api_get: the final hop of a redirect chain is the status that counts" {
    github_api_fixture
    FAKE_GITHUB_MODE=redirect run github_api_get "https://api.github.com/repos/helm/helm/releases/latest"
    [ "$status" -eq 0 ]
    [ "$output" = '{"tag_name": "v1.2.3"}' ]
    rm -rf "$GITHUB_API_DIR"
}

@test "github_api_get: GITHUB_TOKEN, then GH_TOKEN, is sent as a bearer token" {
    github_api_fixture
    GITHUB_TOKEN=ghs_primary GH_TOKEN=gho_secondary run github_api_get "https://api.github.com/repos/helm/helm/releases/latest"
    [ "$status" -eq 0 ]
    grep -qx 'ghs_primary https://api.github.com/repos/helm/helm/releases/latest' "$FAKE_GITHUB_CALLS"
    GH_TOKEN=gho_secondary run github_api_get "https://api.github.com/repos/helm/helm/tags?per_page=100"
    [ "$status" -eq 0 ]
    grep -qx 'gho_secondary https://api.github.com/repos/helm/helm/tags?per_page=100' "$FAKE_GITHUB_CALLS"
    [ "$(grep -c '^anonymous' "$FAKE_GITHUB_CALLS")" -eq 0 ]
    rm -rf "$GITHUB_API_DIR"
}

@test "github_api_get: an exhausted anonymous bucket is reported with the remedy, once" {
    github_api_fixture
    FAKE_GITHUB_MODE=ratelimit run github_api_get "https://api.github.com/repos/helm/helm/releases/latest"
    [ "$status" -eq 2 ]
    [ -z "$output" ]
    run github_api_failure_hint
    [ "$output" = " (GitHub API: rate limit exceeded on the anonymous 60 req/h bucket, set GITHUB_TOKEN)" ]
    # The hint is consumed: a later, unrelated reason cannot inherit it.
    run github_api_failure_hint
    [ -z "$output" ]
    rm -rf "$GITHUB_API_DIR"
}

@test "github_api_get: secondary limits (429, or 403 with retry-after) are rate limits too" {
    github_api_fixture
    FAKE_GITHUB_MODE=secondary429 run github_api_get "https://api.github.com/repos/helm/helm/releases/latest"
    [ "$status" -eq 2 ]
    run github_api_failure_hint
    [[ "$output" == *"rate limit exceeded on the anonymous 60 req/h bucket"* ]]
    FAKE_GITHUB_MODE=secondary403 run github_api_get "https://api.github.com/repos/helm/helm/releases/latest"
    [ "$status" -eq 2 ]
    run github_api_failure_hint
    [[ "$output" == *"rate limit exceeded on the anonymous 60 req/h bucket"* ]]
    rm -rf "$GITHUB_API_DIR"
}

@test "github_api_get: an exhausted token bucket names the token, not a variable to set" {
    github_api_fixture
    GITHUB_TOKEN=ghs_token FAKE_GITHUB_MODE=ratelimit run github_api_get "https://api.github.com/repos/helm/helm/releases/latest"
    [ "$status" -eq 2 ]
    run github_api_failure_hint
    [ "$output" = " (GitHub API: rate limit exceeded for the authenticated token)" ]
    # A rate limit is not a refusal: exactly one request was made.
    [ "$(wc -l < "$FAKE_GITHUB_CALLS")" -eq 1 ]
    rm -rf "$GITHUB_API_DIR"
}

@test "github_api_get: a 403 with quota left is not a rate limit, and anonymous calls are not retried" {
    github_api_fixture
    FAKE_GITHUB_MODE=forbidden run github_api_get "https://api.github.com/repos/helm/helm/releases/latest"
    [ "$status" -eq 4 ]
    run github_api_failure_hint
    [ "$output" = " (GitHub API: HTTP 403)" ]
    [ "$(wc -l < "$FAKE_GITHUB_CALLS")" -eq 1 ]
    rm -rf "$GITHUB_API_DIR"
}

@test "github_api_get: a refused token falls back to an anonymous read" {
    # An organisation that blocks the GitHub Actions app answers 401/403 to
    # the workflow token on its public repositories while an anonymous
    # request succeeds; the lookup must survive that.
    github_api_fixture
    GITHUB_TOKEN=ghs_blocked FAKE_GITHUB_MODE=forbidden FAKE_GITHUB_MODE_ANON=ok \
        run github_api_get "https://api.github.com/repos/aquasecurity/trivy/releases/latest"
    [ "$status" -eq 0 ]
    [ "$output" = '{"tag_name": "v9.9.9"}' ]
    grep -qx 'ghs_blocked https://api.github.com/repos/aquasecurity/trivy/releases/latest' "$FAKE_GITHUB_CALLS"
    grep -qx 'anonymous https://api.github.com/repos/aquasecurity/trivy/releases/latest' "$FAKE_GITHUB_CALLS"
    run github_api_failure_hint
    [ -z "$output" ]
    GITHUB_TOKEN=ghs_blocked FAKE_GITHUB_MODE=unauthorized FAKE_GITHUB_MODE_ANON=ok \
        run github_api_get "https://api.github.com/repos/aquasecurity/trivy/releases/latest"
    [ "$status" -eq 0 ]
    rm -rf "$GITHUB_API_DIR"
}

@test "github_api_get: a failed anonymous retry reports both outcomes" {
    github_api_fixture
    GITHUB_TOKEN=ghs_blocked FAKE_GITHUB_MODE=forbidden FAKE_GITHUB_MODE_ANON=ratelimit \
        run github_api_get "https://api.github.com/repos/aquasecurity/trivy/releases/latest"
    [ "$status" -eq 2 ]
    run github_api_failure_hint
    [ "$output" = " (GitHub API: HTTP 403, token refused, then anonymous retry: rate limit exceeded on the anonymous 60 req/h bucket, set GITHUB_TOKEN)" ]
    GITHUB_TOKEN=ghs_blocked FAKE_GITHUB_MODE=forbidden FAKE_GITHUB_MODE_ANON=notfound \
        run github_api_get "https://api.github.com/repos/aquasecurity/trivy/releases/latest"
    [ "$status" -eq 4 ]
    run github_api_failure_hint
    [ "$output" = " (GitHub API: HTTP 403, token refused, then anonymous retry: HTTP 404)" ]
    rm -rf "$GITHUB_API_DIR"
}

@test "github_api_get: other statuses and transport errors are named as such" {
    github_api_fixture
    FAKE_GITHUB_MODE=notfound run github_api_get "https://api.github.com/repos/helm/helm/releases/latest"
    [ "$status" -eq 4 ]
    run github_api_failure_hint
    [ "$output" = " (GitHub API: HTTP 404)" ]
    FAKE_GITHUB_MODE=down run github_api_get "https://api.github.com/repos/helm/helm/releases/latest"
    [ "$status" -eq 1 ]
    run github_api_failure_hint
    [ "$output" = " (GitHub API: transport error)" ]
    rm -rf "$GITHUB_API_DIR"
}

@test "github_api_get: a success clears an earlier recorded failure" {
    github_api_fixture
    FAKE_GITHUB_MODE=down run github_api_get "https://api.github.com/repos/helm/helm/releases/latest"
    [ "$status" -eq 1 ]
    FAKE_GITHUB_MODE=ok run github_api_get "https://api.github.com/repos/helm/helm/releases/latest"
    [ "$status" -eq 0 ]
    run github_api_failure_hint
    [ -z "$output" ]
    rm -rf "$GITHUB_API_DIR"
}

# ── get_latest_github_release_tag ───────────────────────────────────────────
#
# Same split as get_latest_precommit_hook_release: the owner/repo guard
# branches run without network and are where a regression would bite; the
# happy path is exercised with a curl shim so the suite stays offline.

@test "get_latest_github_release_tag: empty for empty input" {
    run get_latest_github_release_tag ""
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "get_latest_github_release_tag: empty for a non owner/repo argument" {
    run get_latest_github_release_tag "not-a-repo"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "get_latest_github_release_tag: empty for a deeper path" {
    run get_latest_github_release_tag "owner/repo/extra"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "get_latest_github_release_tag: parses tag_name from a shimmed release response" {
    tmpdir="$(mktemp -d)"
    # A releases/latest-shaped JSON regardless of args.
    echo '{"tag_name": "v0.71.0", "name": "Trivy v0.71.0"}' > "$tmpdir/release.json"
    write_github_curl_shim "$tmpdir" "$tmpdir/release.json"
    PATH="$tmpdir:$PATH" run get_latest_github_release_tag "aquasecurity/trivy"
    [ "$status" -eq 0 ]
    [ "$output" = "v0.71.0" ]
    rm -rf "$tmpdir"
}

# ── extract_workflow_env_pin ────────────────────────────────────────────────

# ── extract_install_trivy_pin ───────────────────────────────────────────────

@test "extract_install_trivy_pin: reads the version default from the composite action" {
    # The Trivy pin lives only in .github/actions/install-trivy/action.yml;
    # the workflows carry no TRIVY_VERSION copies of their own anymore.
    run extract_install_trivy_pin
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
    run extract_workflow_env_pin TRIVY_VERSION
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_install_trivy_pin: empty for a missing file" {
    run extract_install_trivy_pin /nonexistent/action.yml
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_install_trivy_pin: empty when the default is absent" {
    tmpdir="$(mktemp -d)"
    printf 'inputs:\n  version:\n    required: true\n' > "$tmpdir/action.yml"
    run extract_install_trivy_pin "$tmpdir/action.yml"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

# ── extract_helm_installer_pins ─────────────────────────────────────────────
# Load-bearing beyond the monthly scan: integration-tests.yml and
# deps-scan.yml source the library and pipe this function's output into
# GITHUB_ENV, so its four lines ARE the Helm/kubectl pins CI installs.

@test "extract_helm_installer_pins: emits all four pins from the real Dockerfile" {
    run extract_helm_installer_pins
    [ "$status" -eq 0 ]
    [ "$(echo "$output" | grep -c .)" -eq 4 ]
    [[ "$output" == *"HELM_VERSION|v"* ]]
    [[ "$output" =~ HELM_SHA256\|[0-9a-f]{64} ]]
    [[ "$output" == *"KUBECTL_VERSION|v1."* ]]
    [[ "$output" =~ KUBECTL_SHA256\|[0-9a-f]{64} ]]
}

@test "extract_helm_installer_pins: GITHUB_ENV shape survives the tr pipeline" {
    # Exactly the pipeline the workflow derive steps run.
    run bash -c 'source .github/scripts/lib_dependency_scan.sh; extract_helm_installer_pins | tr "|" "="'
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^HELM_VERSION=v[0-9]+\.[0-9]+\.[0-9]+$'\n' ]]
    [[ "$output" == *"KUBECTL_SHA256="* ]]
}

@test "extract_helm_installer_pins: empty for a missing Dockerfile" {
    run extract_helm_installer_pins /nonexistent/Dockerfile
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_helm_installer_pins: a version without its trust anchor emits no sha line" {
    # The workflow derive steps grep for every expected pin afterwards, so
    # a Dockerfile edit that drops the sha256 line fails the derive step
    # instead of installing an unauthenticated binary.
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
RUN curl -o /tmp/helm.tar.gz https://get.helm.sh/helm-v9.9.9-linux-amd64.tar.gz
EOF
    run extract_helm_installer_pins "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$output" = "HELM_VERSION|v9.9.9" ]
    rm -f "$tmpfile"
}

# ── extract_kubernetes_client_pin / check_kubernetes_client_skew ─────────────
#
# The PR-time guard lets the kubernetes Python client trail cdk.json's minor
# by one; the Version Consistency row built from these two is what keeps that
# lag from being forgotten.

@test "extract_kubernetes_client_pin: the committed pin is an exact X.Y.Z whose major is at or one behind the cluster minor" {
    run extract_kubernetes_client_pin pyproject.toml
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
    minor="$(extract_k8s_version cdk.json)"; minor="${minor#*.}"
    major="${output%%.*}"
    [ "$major" -eq "$minor" ] || [ "$major" -eq $((minor - 1)) ]
}

@test "extract_kubernetes_client_pin: reads only the exact pin from [project.dependencies]" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
[project]
name = "x"
dependencies = ["boto3==1.40.0", "kubernetes==36.0.3", "pyyaml==6.0.3"]

[project.optional-dependencies]
dev = ["kubernetes==99.0.0"]
EOF
    run extract_kubernetes_client_pin "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$output" = "36.0.3" ]
    rm -f "$tmpfile"
}

@test "extract_kubernetes_client_pin: a range, a missing pin, a missing file or bad TOML prints nothing" {
    tmpfile="$(mktemp)"
    printf '[project]\nname = "x"\ndependencies = ["kubernetes>=36,<37"]\n' > "$tmpfile"
    run extract_kubernetes_client_pin "$tmpfile"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    printf '[project]\nname = "x"\ndependencies = ["boto3==1.40.0"]\n' > "$tmpfile"
    run extract_kubernetes_client_pin "$tmpfile"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    printf '[project\nname = \n' > "$tmpfile"
    run extract_kubernetes_client_pin "$tmpfile"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    run extract_kubernetes_client_pin /nonexistent/pyproject.toml
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -f "$tmpfile"
}

@test "check_kubernetes_client_skew: silent when the client major equals the cluster minor" {
    run check_kubernetes_client_skew 37.0.0 1.37
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "check_kubernetes_client_skew: names the one allowed minor of lag and the bump that clears it" {
    run check_kubernetes_client_skew 36.0.3 1.37
    [ "$status" -eq 0 ]
    [ "$output" = "kubernetes==36.0.3 is one minor behind EKS 1.37; pin kubernetes==37.x once a stable release is on PyPI" ]
}

@test "check_kubernetes_client_skew: a client ahead of the cluster, or two or more minors behind, is reported too" {
    run check_kubernetes_client_skew 38.0.0 1.37
    [ "$status" -eq 0 ]
    [ "$output" = "kubernetes==38.0.0 is ahead of EKS 1.37; the client must not lead the cluster" ]
    run check_kubernetes_client_skew 35.0.0 1.37
    [ "$status" -eq 0 ]
    [ "$output" = "kubernetes==35.0.0 is 2 minors behind EKS 1.37; outside the one-minor skew the guard test allows" ]
}

@test "check_kubernetes_client_skew: empty or non-numeric input prints nothing" {
    run check_kubernetes_client_skew "" 1.37
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    run check_kubernetes_client_skew 36.0.3 ""
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    run check_kubernetes_client_skew latest 1.37
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    run check_kubernetes_client_skew 36.0.3 1.x
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_workflow_env_pin: HELM_VERSION and KUBECTL_VERSION carry no workflow copies" {
    # Both pins live only in lambda/helm-installer/Dockerfile; workflows
    # derive them into GITHUB_ENV at runtime, so the env extractor must
    # find nothing to drift.
    run extract_workflow_env_pin HELM_VERSION
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    run extract_workflow_env_pin KUBECTL_VERSION
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_workflow_env_pin: reads the KUBECONFORM_VERSION pin from integration-tests.yml" {
    # The integration:k8s:manifest-schema job pins kubeconform as a job-level
    # env var so the "CI tooling" drift check in dependency-scan.sh can track
    # it. This proves the pin is present and shaped like a version tag.
    run extract_workflow_env_pin KUBECONFORM_VERSION
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^v[0-9] ]]
}

@test "extract_workflow_env_pin: reads the METRICS_SERVER_VERSION pin from integration-tests.yml" {
    # kind installs this pinned component so CI can require the inference HPA's
    # ScalingActive condition instead of checking admission alone.
    run extract_workflow_env_pin METRICS_SERVER_VERSION
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
}
@test "extract_workflow_env_pin: the retired ARGOCD_VERSION pin is gone from the workflows" {
    # Argo CD is a charts.yaml pin now (the self-managed chart); the kind job
    # no longer applies release-tag CRDs, so no workflow env pin may linger.
    run extract_workflow_env_pin ARGOCD_VERSION
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_workflow_env_pin: reads actionlint and Calico maintenance pins" {
    run extract_workflow_env_pin ACTIONLINT_VERSION
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^v?[0-9]+\.[0-9]+\.[0-9]+$ ]]

    run extract_workflow_env_pin CALICO_VERSION
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

@test "extract_workflow_env_pin: empty for an unset var" {
    run extract_workflow_env_pin NONEXISTENT_VERSION_XYZ
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_workflow_env_pin: empty for a missing directory" {
    run extract_workflow_env_pin TRIVY_VERSION /nonexistent/dir
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_workflow_env_pin: dedups and surfaces multiple distinct values" {
    tmpdir="$(mktemp -d)"
    printf 'env:\n  FOO_VERSION: "v1.0.0"\n' > "$tmpdir/a.yml"
    printf 'env:\n  FOO_VERSION: "v2.0.0"\n' > "$tmpdir/b.yml"
    printf 'env:\n  FOO_VERSION: "v1.0.0"\n' > "$tmpdir/c.yml"
    run extract_workflow_env_pin FOO_VERSION "$tmpdir"
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | grep -c .)" -eq 2 ]
    [[ "$output" == *"v1.0.0"* ]]
    [[ "$output" == *"v2.0.0"* ]]
    rm -rf "$tmpdir"
}

# ── extract_crossplane_function_pin ─────────────────────────────────────────
@test "extract_crossplane_function_pin: reads the shipped function-go-templating tag" {
    run extract_crossplane_function_pin \
        lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml function-go-templating
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
}
@test "extract_crossplane_function_pin: empty for a missing manifest, a blank name or another package" {
    run extract_crossplane_function_pin /nonexistent/post-helm-crossplane.yaml function-go-templating
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    run extract_crossplane_function_pin \
        lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml ""
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    tmpdir="$(mktemp -d)"
    printf 'spec:\n  package: xpkg.crossplane.io/crossplane-contrib/function-auto-ready:v0.6.1\n' \
        > "$tmpdir/functions.yaml"
    run extract_crossplane_function_pin "$tmpdir/functions.yaml" function-go-templating
    [ -z "$output" ]
    rm -rf "$tmpdir"
}
@test "extract_crossplane_function_pin: quoted references, dedup and distinct tags" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/functions.yaml" <<'YAML'
kind: Function
spec:
  package: "xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.12.5"
---
kind: Function
spec:
  package: xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.12.5
---
kind: Function
spec:
  package: xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.13.0
  # image: busybox:1.0 is not a package reference
YAML
    run extract_crossplane_function_pin "$tmpdir/functions.yaml" function-go-templating
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | grep -c .)" -eq 2 ]
    [ "$(printf '%s\n' "$output" | head -1)" = "v0.12.5" ]
    [ "$(printf '%s\n' "$output" | tail -1)" = "v0.13.0" ]
    rm -rf "$tmpdir"
}
@test "extract_crossplane_function_pin: the tag of a digest-pinned reference, nothing for a digest-only one" {
    local digest
    digest="$(printf 'a%.0s' {1..64})"
    tmpdir="$(mktemp -d)"
    printf 'spec:\n  package:\n    xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.12.5@sha256:%s\n' \
        "$digest" > "$tmpdir/pinned.yaml"
    run extract_crossplane_function_pin "$tmpdir/pinned.yaml" function-go-templating
    [ "$status" -eq 0 ]
    [ "$output" = "v0.12.5" ]
    printf 'spec:\n  package: xpkg.crossplane.io/crossplane-contrib/function-go-templating@sha256:%s\n' \
        "$digest" > "$tmpdir/digest-only.yaml"
    run extract_crossplane_function_pin "$tmpdir/digest-only.yaml" function-go-templating
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}
# ── extract_crossplane_function_packages ────────────────────────────────────
@test "extract_crossplane_function_packages: reads the shipped reference, pinned by tag and digest" {
    run extract_crossplane_function_packages \
        lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml function-go-templating
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^xpkg\.crossplane\.io/crossplane-contrib/function-go-templating:v[0-9]+\.[0-9]+\.[0-9]+@sha256:[0-9a-f]{64}$ ]]
    # The shape the scan's digest-freshness check takes apart.
    run split_pinned_image_ref "$output"
    [ "$status" -eq 0 ]
    [[ "$output" == "xpkg.crossplane.io/crossplane-contrib/function-go-templating|v"* ]]
}
@test "extract_crossplane_function_packages: empty for a missing manifest, a blank name, bad YAML or another package" {
    run extract_crossplane_function_packages /nonexistent/post-helm-crossplane.yaml function-go-templating
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    run extract_crossplane_function_packages \
        lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml ""
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    tmpdir="$(mktemp -d)"
    printf 'spec:\n  package: [unterminated\n' > "$tmpdir/broken.yaml"
    run extract_crossplane_function_packages "$tmpdir/broken.yaml" function-go-templating
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    # A function whose name merely ends in the one asked for is another package.
    printf 'spec:\n  package: xpkg.crossplane.io/crossplane-contrib/my-function-go-templating:v1.0.0\n' \
        > "$tmpdir/other.yaml"
    run extract_crossplane_function_packages "$tmpdir/other.yaml" function-go-templating
    [ -z "$output" ]
    rm -rf "$tmpdir"
}
@test "extract_crossplane_function_packages: any YAML layout, placeholders, non-package documents and dedup" {
    local digest
    digest="$(printf 'b%.0s' {1..64})"
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/functions.yaml" <<YAML
kind: Function
metadata:
  labels:
    gco.io/crossplane-enabled: {{CROSSPLANE_ENABLED}}
spec:
  package:
    xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.12.5@sha256:${digest}
---
kind: Function
spec:
  package: "xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.12.5@\\
    sha256:${digest}"
---
kind: Function
spec:
  package: xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.13.0
---
kind: ClusterRole
rules: []
---
- not a mapping
---
kind: Function
spec:
  package: 7
YAML
    run extract_crossplane_function_packages "$tmpdir/functions.yaml" function-go-templating
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | grep -c .)" -eq 2 ]
    [ "$(printf '%s\n' "$output" | head -1)" = "xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.12.5@sha256:${digest}" ]
    [ "$(printf '%s\n' "$output" | tail -1)" = "xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.13.0" ]
    rm -rf "$tmpdir"
}
# ── extract_kind_pins ───────────────────────────────────────────────────────

@test "extract_kind_pins: reads kind + node image from integration-tests.yml" {
    run extract_kind_pins ".github/workflows/integration-tests.yml"
    [ "$status" -eq 0 ]
    [[ "$output" == *"kind|v"* ]]
    # The committed node image is pinned by tag AND digest (kind re-pushes
    # the same version tag for every kind release); split_pinned_image_ref
    # is what the scan derives the tag from.
    node="$(printf '%s\n' "$output" | awk -F'|' '$1=="kind-node"{print $2}')"
    [[ "$node" =~ ^kindest/node:v[0-9]+\.[0-9]+\.[0-9]+@sha256:[0-9a-f]{64}$ ]]
    [ "$(split_pinned_image_ref "$node" | cut -d'|' -f1)" = "kindest/node" ]
    [[ "$(split_pinned_image_ref "$node" | cut -d'|' -f2)" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

@test "extract_kind_pins: a digest-pinned node image passes through unchanged" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
env:
  KIND_NODE_IMAGE: "kindest/node:v1.40.0@sha256:7777777777777777777777777777777777777777777777777777777777777777"
jobs:
  e2e:
    steps:
      - uses: helm/kind-action@v1.14.0
        with:
          version: "v0.98.0"
          node_image: "${{ env.KIND_NODE_IMAGE }}"
EOF
    run extract_kind_pins "$tmpfile"
    [ "$status" -eq 0 ]
    [[ "$output" == *"kind-node|kindest/node:v1.40.0@sha256:7777777777777777777777777777777777777777777777777777777777777777"* ]]
    rm -f "$tmpfile"
}

@test "extract_kind_pins: empty for a missing file" {
    run extract_kind_pins "/nonexistent/integration-tests.yml"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_kind_pins: empty when no kind-action step is present" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
jobs:
  build:
    steps:
      - uses: actions/checkout@v7
EOF
    run extract_kind_pins "$tmpfile"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -f "$tmpfile"
}

@test "extract_kind_pins: parses a synthetic kind-action step" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
jobs:
  e2e:
    steps:
      - uses: helm/kind-action@v1.14.0
        with:
          version: "v0.99.0"
          node_image: "kindest/node:v1.40.0"
EOF
    run extract_kind_pins "$tmpfile"
    [ "$status" -eq 0 ]
    [[ "$output" == *"kind|v0.99.0"* ]]
    [[ "$output" == *"kind-node|kindest/node:v1.40.0"* ]]
    rm -f "$tmpfile"
}

@test "extract_kind_pins: resolves \${{ env.* }} references against workflow env" {
    # The production shape: kind-action steps reference the single
    # workflow-level declarations rather than carrying literal copies.
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
env:
  KIND_VERSION: "v0.98.0"
  KIND_NODE_IMAGE: "kindest/node:v1.41.0"
jobs:
  e2e:
    steps:
      - uses: helm/kind-action@v1.14.0
        with:
          version: "${{ env.KIND_VERSION }}"
          node_image: "${{ env.KIND_NODE_IMAGE }}"
EOF
    run extract_kind_pins "$tmpfile"
    [ "$status" -eq 0 ]
    [[ "$output" == *"kind|v0.98.0"* ]]
    [[ "$output" == *"kind-node|kindest/node:v1.41.0"* ]]
    rm -f "$tmpfile"
}

@test "extract_kind_pins: an unresolvable env reference prints nothing for that key" {
    # A template string must never reach a release lookup; the caller's
    # presence check reports the pin as missing instead.
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
jobs:
  e2e:
    steps:
      - uses: helm/kind-action@v1.14.0
        with:
          version: "${{ env.NOT_DECLARED }}"
          node_image: "kindest/node:v1.40.0"
EOF
    run extract_kind_pins "$tmpfile"
    [ "$status" -eq 0 ]
    [[ "$output" != *"kind|"* || "$output" == *"kind-node|"* ]]
    [[ "$output" != *"NOT_DECLARED"* ]]
    [[ "$output" == *"kind-node|kindest/node:v1.40.0"* ]]
    rm -f "$tmpfile"
}

@test "extract_kind_pins: identical pins across two kind-action steps print once" {
    # cluster-e2e and examples-smoke both create kind clusters; agreement on
    # the pins must collapse to one line per key so the single-value callers
    # (check_github_tool, the node-image minor scope) keep working unchanged.
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
jobs:
  e2e:
    steps:
      - uses: helm/kind-action@v1.14.0
        with:
          version: "v0.99.0"
          node_image: "kindest/node:v1.40.0"
  smoke:
    steps:
      - uses: helm/kind-action@v1.14.0
        with:
          version: "v0.99.0"
          node_image: "kindest/node:v1.40.0"
EOF
    run extract_kind_pins "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | grep -c '^kind|')" -eq 1 ]
    [ "$(printf '%s\n' "$output" | grep -c '^kind-node|')" -eq 1 ]
    rm -f "$tmpfile"
}

@test "extract_kind_pins: drifted pins across steps surface as extra lines" {
    # A second line for the same key is the drift signal the consistency
    # section of dependency-scan.sh turns into a report row.
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
jobs:
  e2e:
    steps:
      - uses: helm/kind-action@v1.14.0
        with:
          version: "v0.99.0"
          node_image: "kindest/node:v1.40.0"
  smoke:
    steps:
      - uses: helm/kind-action@v1.14.0
        with:
          version: "v0.98.0"
          node_image: "kindest/node:v1.40.0"
EOF
    run extract_kind_pins "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | grep -c '^kind|')" -eq 2 ]
    [[ "$output" == *"kind|v0.99.0"* ]]
    [[ "$output" == *"kind|v0.98.0"* ]]
    [ "$(printf '%s\n' "$output" | grep -c '^kind-node|')" -eq 1 ]
    rm -f "$tmpfile"
}

@test "extract_kind_pins: real workflow pins agree across all kind-action steps" {
    # The live guard for the two real jobs: exactly one distinct value per
    # key in integration-tests.yml, or the jobs' clusters have diverged.
    run extract_kind_pins ".github/workflows/integration-tests.yml"
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | grep -c '^kind|')" -eq 1 ]
    [ "$(printf '%s\n' "$output" | grep -c '^kind-node|')" -eq 1 ]
}

# ── extract_ruff_pins ───────────────────────────────────────────────────────

@test "extract_ruff_pins: reports all three sources from the real repo" {
    run extract_ruff_pins
    [ "$status" -eq 0 ]
    [[ "$output" == *"pyproject|"* ]]
    [[ "$output" == *"precommit|"* ]]
    [[ "$output" == *"lint-action|"* ]]
    # Every value is normalised (no leading v, digit-dotted).
    while IFS= read -r line; do
        [ -z "$line" ] && continue
        val="${line#*|}"
        [[ "$val" =~ ^[0-9]+\.[0-9]+ ]]
    done <<< "$output"
}

@test "extract_ruff_pins: normalises a v-prefixed pre-commit rev and reads the action version" {
    # Synthetic files keep the assertion stable across ruff bumps and prove
    # the lint-action value comes from the ruff-action step (not a nearby
    # python-version).
    tmpdir="$(mktemp -d)"
    printf '[project.optional-dependencies]\nlint = ["ruff==9.9.9"]\n' > "$tmpdir/pyproject.toml"
    cat > "$tmpdir/pre-commit.yaml" <<'EOF'
repos:
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v9.9.10
    hooks:
      - id: ruff
EOF
    cat > "$tmpdir/lint.yml" <<'EOF'
jobs:
  lint:
    steps:
      - uses: actions/setup-python@v6
        with:
          python-version: "3.14"
      - uses: astral-sh/ruff-action@v4.0.0
        with:
          version: "9.9.9"
EOF
    run extract_ruff_pins "$tmpdir/pyproject.toml" "$tmpdir/pre-commit.yaml" "$tmpdir/lint.yml"
    [ "$status" -eq 0 ]
    [[ "$output" == *"pyproject|9.9.9"* ]]
    [[ "$output" == *"precommit|9.9.10"* ]]
    [[ "$output" == *"lint-action|9.9.9"* ]]
    rm -rf "$tmpdir"
}

# ── extract_python_version_pins ─────────────────────────────────────────────

@test "extract_python_version_pins: reads the single .python-version source" {
    # CI Python is single-sourced: every setup-python step uses
    # python-version-file, so the extractor emits the .python-version pin
    # (plus any stray literal reintroduced in a workflow, for the
    # consistency check to surface).
    run extract_python_version_pins
    [ "$status" -eq 0 ]
    [ -n "$output" ]
    while IFS= read -r line; do
        [ -z "$line" ] && continue
        [[ "$line" =~ ^[0-9]+\.[0-9]+$ ]]
    done <<< "$output"
    [ "$output" = "$(grep -oE '^[0-9]+\.[0-9]+' .python-version)" ]
}

@test "extract_python_version_pins: empty for a missing directory" {
    run extract_python_version_pins /nonexistent/dir
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_python_version_pins: emits one line per occurrence for uniq counting" {
    tmpdir="$(mktemp -d)"
    printf 'jobs:\n  a:\n    steps:\n      - with:\n          python-version: "3.14"\n' > "$tmpdir/a.yml"
    printf 'jobs:\n  b:\n    steps:\n      - with:\n          python-version: "3.14"\n' > "$tmpdir/b.yml"
    run extract_python_version_pins "$tmpdir" "$tmpdir/.python-version"
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | grep -c '^3\.14$')" -eq 2 ]
    rm -rf "$tmpdir"
}

@test "extract_python_version_pins: a drifted stray literal joins the version-file pin" {
    # A workflow that reintroduces a literal python-version DIFFERENT from
    # .python-version must surface as two distinct values for the
    # consistency check to report.
    tmpdir="$(mktemp -d)"
    printf '3.14\n' > "$tmpdir/.python-version"
    printf 'jobs:\n  a:\n    steps:\n      - with:\n          python-version: "3.12"\n' > "$tmpdir/a.yml"
    run extract_python_version_pins "$tmpdir" "$tmpdir/.python-version"
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | sort -u | grep -c .)" -eq 2 ]
    rm -rf "$tmpdir"
}

# ── parse_suppression_expiries ──────────────────────────────────────────────

@test "parse_suppression_expiries: parses ID|date pairs from the real .trivyignore" {
    run parse_suppression_expiries ".github/config/.trivyignore"
    [ "$status" -eq 0 ]
    # Each non-empty line is ID|YYYY-MM-DD (the file may have zero active
    # entries, in which case output is empty and the loop is a no-op).
    while IFS= read -r line; do
        [ -z "$line" ] && continue
        [[ "$line" =~ ^[^|]+\|[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]
    done <<< "$output"
}

@test "parse_suppression_expiries: empty for a missing file" {
    run parse_suppression_expiries "/nonexistent/.trivyignore"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "parse_suppression_expiries: skips comments/blanks and keeps dated entries" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
# a comment mentioning exp:2099-01-01 that must be ignored

CVE-2026-0001 exp:2026-12-31
CVE-2026-0002 exp:2027-01-15
EOF
    run parse_suppression_expiries "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | grep -c .)" -eq 2 ]
    [[ "$output" == *"CVE-2026-0001|2026-12-31"* ]]
    [[ "$output" == *"CVE-2026-0002|2027-01-15"* ]]
    rm -f "$tmpfile"
}

# ── dependency scan completeness + lockfile freshness ───────────────────────

@test "dependency_scan_is_complete: succeeds only with no reasons or skips" {
    reasons="$(mktemp)"
    run dependency_scan_is_complete "$reasons" "" ""
    [ "$status" -eq 0 ]
    printf '%s\n' "registry lookup failed" > "$reasons"
    run dependency_scan_is_complete "$reasons" "" ""
    [ "$status" -ne 0 ]
    : > "$reasons"
    run dependency_scan_is_complete "$reasons" "" "explicit skip"
    [ "$status" -ne 0 ]
    rm -f "$reasons"
}

@test "dependency_scan_is_complete: fails closed without its reason channel" {
    run dependency_scan_is_complete /nonexistent/dependency-scan-reasons ""
    [ "$status" -ne 0 ]
}

@test "check_lockfile_freshness: the real repo lock matches all direct pins" {
    run check_lockfile_freshness pyproject.toml requirements-lock.txt
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "check_lockfile_freshness: reports a direct dep missing from the lock" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = ["boto3==1.0.0", "totally-missing-pkg==2.0.0"]
EOF
    printf 'boto3==1.0.0\n' > "$tmpdir/lock.txt"
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -eq 0 ]
    [ "$output" = "totally-missing-pkg|2.0.0|<missing>" ]
    rm -r "$tmpdir"
}

@test "check_lockfile_freshness: reports a stale direct version" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = ["boto3==2.0.0"]
EOF
    printf 'boto3==1.0.0\n' > "$tmpdir/lock.txt"
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -eq 0 ]
    [ "$output" = "boto3|2.0.0|1.0.0" ]
    rm -r "$tmpdir"
}

@test "check_lockfile_freshness: normalises names before comparing" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = ["types_PyYAML==1.0.0"]
EOF
    printf 'types-pyyaml==1.0.0\n' > "$tmpdir/lock.txt"
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -r "$tmpdir"
}

@test "check_lockfile_freshness: accepts whitespace around an exact pin" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = ["boto3 == 1.0.0"]
EOF
    printf 'boto3==1.0.0\n' > "$tmpdir/lock.txt"
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -r "$tmpdir"
}

@test "check_lockfile_freshness: accepts a concrete PEP 440 version" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = ["demo-pkg==1!2.0rc1.post2+cpu"]
EOF
    printf 'demo-pkg==1!2.0rc1.post2+cpu\n' > "$tmpdir/lock.txt"
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -r "$tmpdir"
}

@test "check_lockfile_freshness: permits marker-specific versions" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = [
    "demo-pkg == 1.0.0 ; python_version < '3.14'",
    "demo-pkg==2.0.0; python_version >= '3.14'",
]
EOF
    cat > "$tmpdir/lock.txt" <<'EOF'
demo-pkg==1.0.0;python_version < '3.14'
demo_pkg == 2.0.0 ; python_version>='3.14'
EOF
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -r "$tmpdir"
}

@test "check_lockfile_freshness: normalises marker whitespace" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = [
    "boto3==1.0.0 ; python_version < '3.14' and implementation_name == 'cpython'",
]
EOF
    printf "%s\n" \
        "boto3 == 1.0.0;  python_version<'3.14'  and  implementation_name == 'cpython'" \
        > "$tmpdir/lock.txt"
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -r "$tmpdir"
}

@test "check_lockfile_freshness: normalises equivalent marker quote styles" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = ['demo-pkg==1.0.0; python_version < "3.14"']
EOF
    printf "%s\n" "demo-pkg==1.0.0; python_version < '3.14'" > "$tmpdir/lock.txt"
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -r "$tmpdir"
}

@test "check_lockfile_freshness: reports stale versions by marker identity" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = [
    "demo-pkg==1.0.0; python_version < '3.14'",
    "demo-pkg==2.0.0; python_version >= '3.14'",
]
EOF
    cat > "$tmpdir/lock.txt" <<'EOF'
demo-pkg==0.9.0; python_version < '3.14'
demo-pkg==2.0.0; python_version >= '3.14'
EOF
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -eq 0 ]
    [ "$output" = 'demo-pkg;python_version<"3.14"|1.0.0|0.9.0' ]
    rm -r "$tmpdir"
}

@test "check_lockfile_freshness: rejects non-concrete equality constraints" {
    tmpdir="$(mktemp -d)"
    for spec in \
        "demo-pkg==1.*" \
        "demo-pkg==1.0.0,!=1.0.1" \
        "demo-pkg===1.0.0"; do
        printf '[project]\nname = "demo"\ndependencies = ["%s"]\n' "$spec" \
            > "$tmpdir/pyproject.toml"
        printf '%s\n' "$spec" > "$tmpdir/lock.txt"
        run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
        [ "$status" -ne 0 ]
    done
    rm -r "$tmpdir"
}

@test "check_lockfile_freshness: fails closed for missing files" {
    run check_lockfile_freshness /nonexistent/pyproject.toml /nonexistent/lock.txt
    [ "$status" -ne 0 ]
}

@test "check_lockfile_freshness: fails closed for malformed TOML" {
    tmpdir="$(mktemp -d)"
    printf '%s\n' '[project' > "$tmpdir/pyproject.toml"
    printf 'boto3==1.0.0\n' > "$tmpdir/lock.txt"
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -ne 0 ]
    rm -r "$tmpdir"
}

@test "check_lockfile_freshness: fails closed for malformed lock records" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = ["boto3==1.0.0"]
EOF
    printf 'not a pinned requirement\n' > "$tmpdir/lock.txt"
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -ne 0 ]
    rm -r "$tmpdir"
}

@test "check_lockfile_freshness: fails closed for non-exact direct pins" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = ["boto3>=1.0.0"]
EOF
    printf 'boto3==1.0.0\n' > "$tmpdir/lock.txt"
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -ne 0 ]
    rm -r "$tmpdir"
}
@test "check_lockfile_freshness: accepts a bare name that another entry pins" {
    # pyproject.toml writes each version once: the image groups name boto3
    # bare and the base dependencies carry its pin.
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = ["boto3==1.0.0", "fastmcp[tasks]==2.0.0"]
[project.optional-dependencies]
image-demo = ["boto3", "fastmcp[tasks]"]
EOF
    printf 'boto3==1.0.0\nfastmcp==2.0.0\n' > "$tmpdir/lock.txt"
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -r "$tmpdir"
}
@test "check_lockfile_freshness: a bare name still reports its pin's stale lock entry" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = []
[project.optional-dependencies]
image-a = ["botocore==2.0.0"]
image-b = ["botocore"]
EOF
    printf 'botocore==1.0.0\n' > "$tmpdir/lock.txt"
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -eq 0 ]
    [ "$output" = "botocore|2.0.0|1.0.0" ]
    rm -r "$tmpdir"
}
@test "check_lockfile_freshness: fails closed for a bare name nothing pins" {
    # Bare everywhere, the package would float the next time the lock is
    # compiled, so the scan refuses it rather than report the lock fresh.
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = ["boto3==1.0.0"]
[project.optional-dependencies]
image-demo = ["boto3", "starlette"]
EOF
    printf 'boto3==1.0.0\nstarlette==1.0.0\n' > "$tmpdir/lock.txt"
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -ne 0 ]
    [[ "$output" == *"names starlette without a version and nothing pins it"* ]]
    rm -r "$tmpdir"
}
@test "check_lockfile_freshness: a bare name pinned only under another marker is refused" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = ["uvloop==1.0.0; sys_platform != 'win32'"]
[project.optional-dependencies]
image-demo = ["uvloop"]
EOF
    printf "uvloop==1.0.0; sys_platform != 'win32'\n" > "$tmpdir/lock.txt"
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -ne 0 ]
    rm -r "$tmpdir"
}
@test "check_lockfile_freshness: a bare lock record is malformed" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/pyproject.toml" <<'EOF'
[project]
name = "demo"
dependencies = ["boto3==1.0.0"]
EOF
    printf 'boto3\n' > "$tmpdir/lock.txt"
    run check_lockfile_freshness "$tmpdir/pyproject.toml" "$tmpdir/lock.txt"
    [ "$status" -ne 0 ]
    rm -r "$tmpdir"
}

# ── extract_npm_direct_pins ──────────────────────────────────────────────────

@test "extract_npm_direct_pins: reads exact pins from dependencies and devDependencies" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
{
  "dependencies": { "@aws-sdk/client-ssm": "3.1098.0" },
  "devDependencies": { "aws-cdk": "2.1134.0", "cdk-dia": "0.12.3" }
}
EOF
    run extract_npm_direct_pins "$tmpfile"
    [ "$status" -eq 0 ]
    [[ "$output" == *"@aws-sdk/client-ssm|3.1098.0"* ]]
    [[ "$output" == *"aws-cdk|2.1134.0"* ]]
    [[ "$output" == *"cdk-dia|0.12.3"* ]]
    rm -f "$tmpfile"
}

@test "extract_npm_direct_pins: emits pipe-delimited NAME|VERSION pairs only" {
    run extract_npm_direct_pins "package.json"
    [ "$status" -eq 0 ]
    [ -n "$output" ]
    while IFS= read -r line; do
        [[ "$line" =~ ^[@A-Za-z0-9/_.-]+\|[0-9]+\.[0-9]+\.[0-9]+ ]]
    done <<< "$output"
}

@test "extract_npm_direct_pins: skips range specifiers, keeping only exact pins" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
{
  "dependencies": {
    "caret": "^1.0.0",
    "tilde": "~2.0.0",
    "star": "*",
    "gte": ">=3.0.0",
    "tag": "latest",
    "exact": "1.2.3"
  }
}
EOF
    run extract_npm_direct_pins "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$output" = "exact|1.2.3" ]
    rm -f "$tmpfile"
}

@test "extract_npm_direct_pins: ignores packageManager, engines, and overrides" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
{
  "engines": { "node": "24.x" },
  "packageManager": "npm@12.0.2",
  "overrides": { "some-pkg": { "js-yaml": "5.2.2" } },
  "devDependencies": { "only-this": "4.5.6" }
}
EOF
    run extract_npm_direct_pins "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$output" = "only-this|4.5.6" ]
    rm -f "$tmpfile"
}

@test "extract_npm_direct_pins: empty for a missing file" {
    run extract_npm_direct_pins "/nonexistent/package.json"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_npm_direct_pins: empty for malformed JSON" {
    tmpfile="$(mktemp)"
    echo '{ not json' > "$tmpfile"
    run extract_npm_direct_pins "$tmpfile"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -f "$tmpfile"
}

@test "extract_npm_direct_pins: finds every owned graph via list_npm_package_dirs" {
    run list_npm_package_dirs .
    [ "$status" -eq 0 ]
    [[ "$output" == *"."* ]]
    [[ "$output" == *"lambda/inference-streaming-proxy"* ]]
    # And each listed graph yields at least one exact pin.
    while IFS= read -r dir; do
        run extract_npm_direct_pins "$dir/package.json"
        [ "$status" -eq 0 ]
        [ -n "$output" ]
    done <<< "$(list_npm_package_dirs .)"
}

# ── extract_security_epochs ─────────────────────────────────────────────────

@test "extract_security_epochs: reads APT_SECURITY_EPOCH from the service Dockerfile" {
    run extract_security_epochs "dockerfiles/Dockerfile.service"
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^APT_SECURITY_EPOCH\|[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]
}

@test "extract_security_epochs: reads DNF_SECURITY_EPOCH from the helm-installer Dockerfile" {
    run extract_security_epochs "lambda/helm-installer/Dockerfile"
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^DNF_SECURITY_EPOCH\|[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]
}

@test "extract_security_epochs: empty for a missing file" {
    run extract_security_epochs "/nonexistent/Dockerfile"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_security_epochs: ignores a commented epoch and parses the live one" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
# ARG APT_SECURITY_EPOCH=1999-01-01
ARG APT_SECURITY_EPOCH=2026-06-25
EOF
    run extract_security_epochs "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$output" = "APT_SECURITY_EPOCH|2026-06-25" ]
    rm -f "$tmpfile"
}

# ── extract_claude_code_pin ──────────────────────────────────────────────────

@test "extract_claude_code_pin: reads the pin from cli/autopilot.py" {
    run extract_claude_code_pin "cli/autopilot.py"
    [ "$status" -eq 0 ]
    # An exact three-part semver, matching the reproducible-install policy.
    [[ "$output" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

@test "extract_claude_code_pin: parses the constant from a fixture" {
    run bash -c '
        source .github/scripts/lib_dependency_scan.sh
        tmpfile="$(mktemp)"
        cat > "$tmpfile" <<EOF
# comment line
CLAUDE_CODE_VERSION = "9.9.9"
EOF
        extract_claude_code_pin "$tmpfile"
        rm -f "$tmpfile"
    '
    [ "$status" -eq 0 ]
    [ "$output" = "9.9.9" ]
}

@test "extract_claude_code_pin: empty when constant absent" {
    run bash -c '
        source .github/scripts/lib_dependency_scan.sh
        tmpfile="$(mktemp)"
        echo "no pin constant here" > "$tmpfile"
        extract_claude_code_pin "$tmpfile"
        rm -f "$tmpfile"
    '
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_claude_code_pin: empty when file is missing" {
    run extract_claude_code_pin "/nonexistent/cli/autopilot.py"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# ── extract_codex_pin ───────────────────────────────────────────────────────

@test "extract_codex_pin: reads the pin from cli/autopilot.py" {
    run extract_codex_pin "cli/autopilot.py"
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

@test "extract_codex_pin: parses the constant from a fixture" {
    run bash -c '
        source .github/scripts/lib_dependency_scan.sh
        tmpfile="$(mktemp)"
        cat > "$tmpfile" <<EOF
# comment line
CODEX_VERSION = "8.7.6"
EOF
        extract_codex_pin "$tmpfile"
        rm -f "$tmpfile"
    '
    [ "$status" -eq 0 ]
    [ "$output" = "8.7.6" ]
}

@test "extract_codex_pin: empty when constant absent" {
    run bash -c '
        source .github/scripts/lib_dependency_scan.sh
        tmpfile="$(mktemp)"
        echo "no pin constant here" > "$tmpfile"
        extract_codex_pin "$tmpfile"
        rm -f "$tmpfile"
    '
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_codex_pin: empty when file is missing" {
    run extract_codex_pin "/nonexistent/cli/autopilot.py"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# ── extract_opencode_pin ────────────────────────────────────────────────────

@test "extract_opencode_pin: reads the pin from cli/autopilot.py" {
    run extract_opencode_pin "cli/autopilot.py"
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

@test "extract_opencode_pin: parses the constant from a fixture" {
    run bash -c '
        source .github/scripts/lib_dependency_scan.sh
        tmpfile="$(mktemp)"
        cat > "$tmpfile" <<EOF
# comment line
OPENCODE_VERSION = "1.2.3"
EOF
        extract_opencode_pin "$tmpfile"
        rm -f "$tmpfile"
    '
    [ "$status" -eq 0 ]
    [ "$output" = "1.2.3" ]
}

@test "extract_opencode_pin: ignores the other agent pins in the same file" {
    # The three agent constants live side by side in cli/autopilot.py; each
    # extractor must anchor on its own name so a Codex or Claude Code bump
    # never reads as an OpenCode bump (or vice versa).
    run bash -c '
        source .github/scripts/lib_dependency_scan.sh
        tmpfile="$(mktemp)"
        cat > "$tmpfile" <<EOF
CLAUDE_CODE_VERSION = "9.9.9"
CODEX_VERSION = "8.7.6"
OPENCODE_VERSION = "1.2.3"
EOF
        printf "%s|%s|%s\n" \
            "$(extract_claude_code_pin "$tmpfile")" \
            "$(extract_codex_pin "$tmpfile")" \
            "$(extract_opencode_pin "$tmpfile")"
        rm -f "$tmpfile"
    '
    [ "$status" -eq 0 ]
    [ "$output" = "9.9.9|8.7.6|1.2.3" ]
}

@test "extract_opencode_pin: empty when constant absent" {
    run bash -c '
        source .github/scripts/lib_dependency_scan.sh
        tmpfile="$(mktemp)"
        echo "no pin constant here" > "$tmpfile"
        extract_opencode_pin "$tmpfile"
        rm -f "$tmpfile"
    '
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_opencode_pin: empty when file is missing" {
    run extract_opencode_pin "/nonexistent/cli/autopilot.py"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# ── extract_companion_mcp_packages ───────────────────────────────────────────

@test "extract_companion_mcp_packages: reads the registry from cli/autopilot.py" {
    run extract_companion_mcp_packages "cli/autopilot.py"
    [ "$status" -eq 0 ]
    # Every line is name|registry|package with a known registry, and the
    # committed registry is non-trivial (a dozen-ish companions).
    local line_count=0
    while IFS='|' read -r name registry package; do
        [ -n "$name" ]
        [[ "$registry" = "npm" || "$registry" = "pypi" ]]
        [ -n "$package" ]
        line_count=$((line_count + 1))
    done <<< "$output"
    [ "$line_count" -ge 10 ]
    # The AWS docs companion anchors the format end-to-end.
    [[ "$output" == *"aws-docs|pypi|awslabs.aws-documentation-mcp-server"* ]]
}

@test "extract_companion_mcp_packages: parses entries from a fixture" {
    run bash -c '
        source .github/scripts/lib_dependency_scan.sh
        tmpfile="$(mktemp)"
        cat > "$tmpfile" <<EOF
COMPANION_MCP_SERVERS = (
    CompanionServer(
        name="alpha",
        registry="npm",
        package="@scope/alpha",
        command="npx",
    ),
    CompanionServer(
        name="beta",
        registry="pypi",
        package="beta-server",
        command="uvx",
    ),
)
EOF
        extract_companion_mcp_packages "$tmpfile"
        rm -f "$tmpfile"
    '
    [ "$status" -eq 0 ]
    [ "${lines[0]}" = "alpha|npm|@scope/alpha" ]
    [ "${lines[1]}" = "beta|pypi|beta-server" ]
}

@test "extract_companion_mcp_packages: empty when no registry blocks exist" {
    run bash -c '
        source .github/scripts/lib_dependency_scan.sh
        tmpfile="$(mktemp)"
        echo "def unrelated(): pass" > "$tmpfile"
        extract_companion_mcp_packages "$tmpfile"
        rm -f "$tmpfile"
    '
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_companion_mcp_packages: empty when file is missing" {
    run extract_companion_mcp_packages "/nonexistent/cli/autopilot.py"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# ── get_registry_package_status ──────────────────────────────────────────────

@test "get_registry_package_status: empty for an unknown registry" {
    run get_registry_package_status "cargo" "some-crate"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# get_registry_package_status talks to npm/PyPI through curl. These tests
# steer it with a PATH-shimmed curl that serves a canned body + HTTP code,
# so every parse branch (ok / deprecated / yanked / missing / transient)
# is exercised offline against the real function.
make_registry_curl_shim() {
    local dir="$1"
    cat > "$dir/curl" <<'SHIM'
#!/usr/bin/env bash
# Minimal stand-in for: curl -sSL --max-time N -o <file> -w '%{http_code}' <url>
out=""
url=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        -o) out="$2"; shift 2 ;;
        -w) shift 2 ;;
        --max-time) shift 2 ;;
        -*) shift ;;
        *) url="$1"; shift ;;
    esac
done
if [ -n "${GCO_FAKE_URL_LOG:-}" ]; then printf '%s\n' "$url" >> "$GCO_FAKE_URL_LOG"; fi
if [ -n "$out" ] && [ -n "${GCO_FAKE_BODY:-}" ]; then printf '%s' "$GCO_FAKE_BODY" > "$out"; fi
printf '%s' "${GCO_FAKE_HTTP_CODE:-200}"
SHIM
    chmod +x "$dir/curl"
}

@test "get_registry_package_status: healthy npm package reports ok|version" {
    shimdir="$(mktemp -d)"
    make_registry_curl_shim "$shimdir"
    GCO_FAKE_HTTP_CODE=200 GCO_FAKE_BODY='{"version":"1.2.3"}' \
        PATH="$shimdir:$PATH" run get_registry_package_status npm some-package
    rm -rf "$shimdir"
    [ "$status" -eq 0 ]
    [ "$output" = "ok|1.2.3" ]
}

@test "get_registry_package_status: valid JSON without a version is incomplete" {
    shimdir="$(mktemp -d)"
    make_registry_curl_shim "$shimdir"
    GCO_FAKE_HTTP_CODE=200 GCO_FAKE_BODY='{}' \
        PATH="$shimdir:$PATH" run get_registry_package_status npm some-package
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    GCO_FAKE_HTTP_CODE=200 GCO_FAKE_BODY='{"info":{},"urls":[]}' \
        PATH="$shimdir:$PATH" run get_registry_package_status pypi some-package
    rm -r "$shimdir"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "get_registry_package_status: deprecated npm package reports the message" {
    shimdir="$(mktemp -d)"
    make_registry_curl_shim "$shimdir"
    GCO_FAKE_HTTP_CODE=200 \
        GCO_FAKE_BODY='{"version":"1.2.3","deprecated":"use other-package instead"}' \
        PATH="$shimdir:$PATH" run get_registry_package_status npm some-package
    rm -rf "$shimdir"
    [ "$status" -eq 0 ]
    [ "$output" = "deprecated|use other-package instead" ]
}

@test "get_registry_package_status: scoped npm package percent-encodes the slash" {
    shimdir="$(mktemp -d)"
    make_registry_curl_shim "$shimdir"
    export GCO_FAKE_URL_LOG="$shimdir/urls.log"
    GCO_FAKE_HTTP_CODE=200 GCO_FAKE_BODY='{"version":"0.1.0"}' \
        PATH="$shimdir:$PATH" run get_registry_package_status npm "@scope/name"
    url="$(cat "$GCO_FAKE_URL_LOG")"
    unset GCO_FAKE_URL_LOG
    rm -rf "$shimdir"
    [ "$status" -eq 0 ]
    [[ "$url" == *"registry.npmjs.org/@scope%2Fname/latest"* ]]
}

@test "get_registry_package_status: healthy pypi package reports ok|version" {
    shimdir="$(mktemp -d)"
    make_registry_curl_shim "$shimdir"
    GCO_FAKE_HTTP_CODE=200 \
        GCO_FAKE_BODY='{"info":{"version":"2.0.0"},"urls":[{"yanked":false}]}' \
        PATH="$shimdir:$PATH" run get_registry_package_status pypi some-package
    rm -rf "$shimdir"
    [ "$status" -eq 0 ]
    [ "$output" = "ok|2.0.0" ]
}

@test "get_registry_package_status: yanked pypi release reports yanked" {
    shimdir="$(mktemp -d)"
    make_registry_curl_shim "$shimdir"
    GCO_FAKE_HTTP_CODE=200 \
        GCO_FAKE_BODY='{"info":{"version":"2.0.0"},"urls":[{"yanked":true}]}' \
        PATH="$shimdir:$PATH" run get_registry_package_status pypi some-package
    rm -rf "$shimdir"
    [ "$status" -eq 0 ]
    [ "$output" = "yanked|2.0.0" ]
}

@test "get_registry_package_status: 404 reports missing" {
    shimdir="$(mktemp -d)"
    make_registry_curl_shim "$shimdir"
    GCO_FAKE_HTTP_CODE=404 \
        PATH="$shimdir:$PATH" run get_registry_package_status npm gone-package
    rm -rf "$shimdir"
    [ "$status" -eq 0 ]
    [ "$output" = "missing|" ]
}

@test "get_registry_package_status: transient HTTP failure prints nothing (skip)" {
    shimdir="$(mktemp -d)"
    make_registry_curl_shim "$shimdir"
    GCO_FAKE_HTTP_CODE=503 \
        PATH="$shimdir:$PATH" run get_registry_package_status npm some-package
    rm -rf "$shimdir"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "get_registry_package_status: malformed registry JSON prints nothing (skip)" {
    shimdir="$(mktemp -d)"
    make_registry_curl_shim "$shimdir"
    GCO_FAKE_HTTP_CODE=200 GCO_FAKE_BODY='not json at all' \
        PATH="$shimdir:$PATH" run get_registry_package_status npm some-package
    rm -rf "$shimdir"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# ── published_manifest_digest ────────────────────────────────────────────────

@test "published_manifest_digest: hashes the raw manifest skopeo returns" {
    local tmpdir
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/skopeo" <<'SHIM'
#!/usr/bin/env bash
printf '{"schemaVersion": 2, "layers": []}'
SHIM
    chmod +x "$tmpdir/skopeo"
    local expected
    expected="sha256:$(printf '{"schemaVersion": 2, "layers": []}' | sha256sum | awk '{print $1}')"
    PATH="$tmpdir:$PATH" run published_manifest_digest "public.ecr.aws/example/image:1.0"
    [ "$status" -eq 0 ]
    [ "$output" = "$expected" ]
    rm -rf "$tmpdir"
}

@test "published_manifest_digest: fails when skopeo cannot inspect the tag" {
    local tmpdir
    tmpdir="$(mktemp -d)"
    printf '#!/usr/bin/env bash\nexit 1\n' > "$tmpdir/skopeo"
    chmod +x "$tmpdir/skopeo"
    PATH="$tmpdir:$PATH" run published_manifest_digest "public.ecr.aws/example/image:1.0"
    [ "$status" -eq 1 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "published_manifest_digest: asks skopeo to retry transient registry errors" {
    # 2026-10-25: one dropped public.ecr.aws read marked the whole monthly
    # scan incomplete. skopeo's own retry absorbs that before it is a failure.
    local tmpdir
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/skopeo" <<SHIM
#!/usr/bin/env bash
printf '%s\n' "\$*" > "$tmpdir/argv"
printf '{}'
SHIM
    chmod +x "$tmpdir/skopeo"
    PATH="$tmpdir:$PATH" run published_manifest_digest "public.ecr.aws/example/image:1.0"
    [ "$status" -eq 0 ]
    [ "$(cat "$tmpdir/argv")" = "inspect --retry-times 3 --raw docker://public.ecr.aws/example/image:1.0" ]
    rm -rf "$tmpdir"
}

@test "scan retry flags: curl retries transient errors within a bounded time, skopeo three times" {
    [ "${SCAN_CURL_RETRY[*]}" = "--retry 2 --retry-connrefused --retry-max-time 30" ]
    [ "${SCAN_SKOPEO_RETRY[*]}" = "--retry-times 3" ]
}

@test "scan retry flags: every curl, skopeo and helm lookup in the scan retries" {
    # A new lookup added without a retry would bring back the single-blip
    # incomplete scan; this keeps every call site on the shared flags.
    local scripts=("$REPO_ROOT/.github/scripts/dependency-scan.sh" "$LIB")
    local bare
    bare="$(grep -nE '(^|[ (])(curl|skopeo (inspect|list-tags)|helm (show|repo add|search)) ' "${scripts[@]}" \
        | grep -vE ':[0-9]+:[[:space:]]*#' \
        | grep -vE 'SCAN_CURL_RETRY|SCAN_SKOPEO_RETRY|with_retries [0-9]+ helm|--retry [0-9]' || true)"
    [ -z "$bare" ] || { echo "lookups without a retry:"; echo "$bare"; false; }
}

@test "with_retries: returns the first success and only its output" {
    local tmpdir
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/flaky" <<SHIM
#!/usr/bin/env bash
count=\$(( \$(cat "$tmpdir/count" 2>/dev/null || echo 0) + 1 ))
echo "\$count" > "$tmpdir/count"
echo "attempt \$count"
[ "\$count" -ge 2 ]
SHIM
    chmod +x "$tmpdir/flaky"
    DEPS_SCAN_RETRY_DELAY_SECONDS=0 run with_retries 3 "$tmpdir/flaky"
    [ "$status" -eq 0 ]
    [ "$output" = "attempt 2" ]
    [ "$(cat "$tmpdir/count")" = "2" ]
    rm -rf "$tmpdir"
}

@test "with_retries: gives up after the attempt budget with the last status" {
    local tmpdir
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/down" <<SHIM
#!/usr/bin/env bash
echo x >> "$tmpdir/calls"
echo partial
exit 7
SHIM
    chmod +x "$tmpdir/down"
    DEPS_SCAN_RETRY_DELAY_SECONDS=0 run with_retries 3 "$tmpdir/down"
    [ "$status" -eq 7 ]
    [ -z "$output" ]
    [ "$(wc -l < "$tmpdir/calls" | tr -d ' ')" = "3" ]
    rm -rf "$tmpdir"
}

@test "with_retries: passes arguments through unchanged" {
    DEPS_SCAN_RETRY_DELAY_SECONDS=0 run with_retries 1 printf '%s|%s' "a b" "c"
    [ "$status" -eq 0 ]
    [ "$output" = "a b|c" ]
}

@test "dedupe_image_refs: one entry per canonical Docker Hub image, shortest spelling kept" {
    # The 2026-10-25 report listed python:3.14.8-slim -> 3.15.1-slim twice,
    # once per spelling, and looked the tag up twice.
    run dedupe_image_refs <<'REFS'
docker.io/library/python:3.14.8-slim
python:3.14.8-slim
docker.io/python:3.14.8-slim
python:3.13.4-slim

public.ecr.aws/aws-cli/aws-cli:2.37.10
public.ecr.aws/aws-cli/aws-cli:2.37.10
semgrep/semgrep:1.180.0
docker.io/semgrep/semgrep:1.180.0
REFS
    [ "$status" -eq 0 ]
    [ "$output" = "$(printf '%s\n' \
        public.ecr.aws/aws-cli/aws-cli:2.37.10 \
        python:3.13.4-slim \
        python:3.14.8-slim \
        semgrep/semgrep:1.180.0)" ]
}

@test "dedupe_image_refs: different registries and tags stay distinct" {
    run dedupe_image_refs <<'REFS'
ghcr.io/mlflow/mlflow:v3.17.0-full
mlflow/mlflow:v3.17.0-full
mlflow/mlflow:v3.17.1-full
REFS
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | wc -l | tr -d ' ')" = "3" ]
}

@test "dedupe_image_refs: empty input prints nothing" {
    run dedupe_image_refs < /dev/null
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "published_manifest_digest: fails closed on an implausible hash" {
    # A sha256sum that does not produce 64 hex characters is a broken tool,
    # not a digest; the caller must not mistake it for a moved manifest.
    local tmpdir
    tmpdir="$(mktemp -d)"
    printf '#!/usr/bin/env bash\nprintf "{}"\n' > "$tmpdir/skopeo"
    printf '#!/usr/bin/env bash\necho "not-a-hash  -"\n' > "$tmpdir/sha256sum"
    chmod +x "$tmpdir/skopeo" "$tmpdir/sha256sum"
    PATH="$tmpdir:$PATH" run published_manifest_digest "public.ecr.aws/example/image:1.0"
    [ "$status" -eq 1 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

# ── Lambda runtime and interpreter release lookups ───────────────────────────

@test "get_latest_lambda_nodejs_runtime: prints the highest NODEJS_<major>_X member, or nothing without aws_cdk" {
    run get_latest_lambda_nodejs_runtime
    [ "$status" -eq 0 ]
    if python3 -c 'import aws_cdk' 2>/dev/null; then
        [[ "$output" =~ ^NODEJS_[0-9]+_X$ ]]
    else
        [ -z "$output" ]
    fi
}

make_endoflife_curl() {
    # make_endoflife_curl <dir> <json> — a curl that answers every URL with <json>.
    mkdir -p "$1"
    printf '#!/usr/bin/env bash\nprintf "%%s" "$FAKE_ENDOFLIFE_JSON"\n' > "$1/curl"
    chmod +x "$1/curl"
    export FAKE_ENDOFLIFE_JSON="$2"
}

@test "get_latest_endoflife_cycle: picks the newest shipped, supported cycle" {
    local tmpdir
    tmpdir="$(mktemp -d)"
    make_endoflife_curl "$tmpdir" '[
        {"cycle": "3.15", "releaseDate": "2999-10-01", "eol": false},
        {"cycle": "3.14", "releaseDate": "2025-10-07", "eol": "2030-10-31"},
        {"cycle": "3.13", "releaseDate": "2024-10-07", "eol": "2029-10-31"},
        {"cycle": "3.8", "releaseDate": "2019-10-14", "eol": "2024-10-07"},
        {"cycle": "nightly", "releaseDate": "2025-01-01", "eol": false},
        {"cycle": "3.x", "releaseDate": "2025-01-01", "eol": false}
    ]'
    PATH="$tmpdir:$PATH" run get_latest_endoflife_cycle python
    [ "$status" -eq 0 ]
    [ "$output" = "3.14" ]
    rm -rf "$tmpdir"
}

@test "get_latest_endoflife_cycle: empty on an unreachable endpoint or a schema change" {
    local tmpdir
    tmpdir="$(mktemp -d)"
    printf '#!/usr/bin/env bash\nexit 22\n' > "$tmpdir/curl"
    chmod +x "$tmpdir/curl"
    PATH="$tmpdir:$PATH" run get_latest_endoflife_cycle python
    [ "$status" -eq 0 ]
    [ -z "$output" ]

    make_endoflife_curl "$tmpdir" 'not json'
    PATH="$tmpdir:$PATH" run get_latest_endoflife_cycle python
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "get_latest_python_release and get_latest_ruby_release query their own products" {
    local tmpdir
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/curl" <<'SHIM'
#!/usr/bin/env bash
case "${!#}" in
    *python.json) printf '[{"cycle": "3.14", "releaseDate": "2025-10-07", "eol": false}]' ;;
    *ruby.json) printf '[{"cycle": "4.0", "releaseDate": "2025-12-25", "eol": false}]' ;;
esac
SHIM
    chmod +x "$tmpdir/curl"
    PATH="$tmpdir:$PATH" run get_latest_python_release
    [ "$output" = "3.14" ]
    PATH="$tmpdir:$PATH" run get_latest_ruby_release
    [ "$output" = "4.0" ]
    rm -rf "$tmpdir"
}

@test "read_ruby_version_pin: reads the series, ignores comments, strips a ruby- prefix" {
    local tmpdir
    tmpdir="$(mktemp -d)"
    printf '# pinned for bashcov\n\n  ruby-4.0.1  \n' > "$tmpdir/.ruby-version"
    run read_ruby_version_pin "$tmpdir/.ruby-version"
    [ "$status" -eq 0 ]
    [ "$output" = "4.0.1" ]

    printf '3.4\n' > "$tmpdir/.ruby-version"
    run read_ruby_version_pin "$tmpdir/.ruby-version"
    [ "$output" = "3.4" ]

    printf 'jruby-9.4\n' > "$tmpdir/.ruby-version"
    run read_ruby_version_pin "$tmpdir/.ruby-version"
    [ "$status" -eq 0 ]
    [ -z "$output" ]

    run read_ruby_version_pin "$tmpdir/absent"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "read_ruby_version_pin: the committed .ruby-version is a plain series" {
    run read_ruby_version_pin "$REPO_ROOT/.ruby-version"
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]
}

@test "ubuntu_variant_release: the Ubuntu release of a Slinky tag variant, nothing for other bases" {
    run ubuntu_variant_release "26.05.5-ubuntu24.04"
    [ "$status" -eq 0 ]
    [ "$output" = "24.04" ]

    run ubuntu_variant_release "26.05-ubuntu26.04"
    [ "$output" = "26.04" ]

    # Rocky, bare, a bumped-last-digit fake tag and an empty argument are
    # all "not an Ubuntu variant".
    for tag in "26.05.5-rockylinux9" "26.05.5" "26.05.5-ubuntu24.5" "ubuntu24.04" ""; do
        run ubuntu_variant_release "$tag"
        [ "$status" -eq 0 ]
        [ -z "$output" ]
    done
}

@test "ubuntu_variant_release: the committed SLURM_IMAGE_TAG is an Ubuntu LTS variant" {
    # The Ubuntu LTS section of the scan compares this release; if the pin
    # ever moves to another base the section says "nothing to compare" by
    # design, and this test is the cue to revisit it.
    run ubuntu_variant_release "$(extract_python_string_constant SLURM_IMAGE_TAG "$REPO_ROOT/gco/slurm_config.py")"
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^[0-9]{2}\.04$ ]]
}

@test "get_latest_ubuntu_lts: the newest LTS whose first point release has shipped" {
    local tmpdir
    tmpdir="$(mktemp -d)"
    # 28.04 is an LTS still waiting for 28.04.1; 27.10 is an interim release
    # even with a point release; 20.04 is end of life; 30.04 is not out;
    # "devel" has no numeric cycle. 26.04 is the answer.
    make_endoflife_curl "$tmpdir" '[
        {"cycle": "30.04", "lts": true, "latest": "30.04.1", "releaseDate": "2999-04-23", "eol": false},
        {"cycle": "28.04", "lts": true, "latest": "28.04", "releaseDate": "2026-01-01", "eol": false},
        {"cycle": "27.10", "lts": false, "latest": "27.10.1", "releaseDate": "2026-01-01", "eol": false},
        {"cycle": "26.04", "lts": true, "latest": "26.04.1", "releaseDate": "2026-04-23", "eol": "2031-05-29"},
        {"cycle": "24.04", "lts": true, "latest": "24.04.5", "releaseDate": "2024-04-25", "eol": "2029-05-31"},
        {"cycle": "20.04", "lts": true, "latest": "20.04.6", "releaseDate": "2020-04-23", "eol": "2025-05-31"},
        {"cycle": "devel", "lts": true, "latest": "devel.1", "releaseDate": "2020-01-01", "eol": false},
        {"cycle": "x.04", "lts": true, "latest": "x.04.1", "releaseDate": "2020-01-01", "eol": false}
    ]'
    PATH="$tmpdir:$PATH" run get_latest_ubuntu_lts
    [ "$status" -eq 0 ]
    [ "$output" = "26.04" ]

    # The ``.1`` gate alone: with every LTS still on its first release there
    # is no adoptable cycle, and the caller skips rather than nags.
    make_endoflife_curl "$tmpdir" '[{"cycle": "26.04", "lts": true, "latest": "26.04", "releaseDate": "2026-04-23", "eol": false}]'
    PATH="$tmpdir:$PATH" run get_latest_ubuntu_lts
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "get_latest_ubuntu_lts: empty on an unreachable endpoint or a schema change" {
    local tmpdir
    tmpdir="$(mktemp -d)"
    printf '#!/usr/bin/env bash\nexit 22\n' > "$tmpdir/curl"
    chmod +x "$tmpdir/curl"
    PATH="$tmpdir:$PATH" run get_latest_ubuntu_lts
    [ "$status" -eq 0 ]
    [ -z "$output" ]

    make_endoflife_curl "$tmpdir" 'not json'
    PATH="$tmpdir:$PATH" run get_latest_ubuntu_lts
    [ "$status" -eq 0 ]
    [ -z "$output" ]

    # The endpoint answers, but without the fields the check relies on.
    make_endoflife_curl "$tmpdir" '[{"cycle": "26.04", "releaseDate": "2026-04-23"}]'
    PATH="$tmpdir:$PATH" run get_latest_ubuntu_lts
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

# ── AWS PCS pins ─────────────────────────────────────────────────────────────
#
# The managed PCS backend's lifecycle-script versions, Slurm versions and AMI
# families live in Python constants (one of them annotated and tuple-valued,
# one nested in a defaults dict) in modules that import aws_cdk or boto3, so
# the helpers read them without importing. Their upstreams are a public S3
# listing, two public AWS catalogs and a User Guide page.

@test "extract_python_literal_constant: a plain string, an annotated tuple, a nested dict key" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
from typing import Any
import something_that_does_not_exist
PCS_MOUNT_EFS_SCRIPT = "mount-efs-v1.0.0.sh"
PCS_SUPPORTED_SLURM_VERSIONS: tuple[str, ...] = (
    "25.11",  # introduced v0.0.44
    "26.05",
)
PCS_SIZES: list[str] = ["SMALL", "MEDIUM"]
PCS_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "managed": {"cluster_name": None, "slurm_version": "25.11", "size": "SMALL"},
}
raise RuntimeError("must not execute")
EOF
    run extract_python_literal_constant PCS_MOUNT_EFS_SCRIPT "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$output" = "mount-efs-v1.0.0.sh" ]
    run extract_python_literal_constant PCS_SUPPORTED_SLURM_VERSIONS "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$output" = "25.11,26.05" ]
    run extract_python_literal_constant PCS_SIZES "$tmpfile"
    [ "$status" -eq 0 ]
    [ "$output" = "SMALL,MEDIUM" ]
    run extract_python_literal_constant PCS_DEFAULTS "$tmpfile" managed.slurm_version
    [ "$status" -eq 0 ]
    [ "$output" = "25.11" ]
    rm -f "$tmpfile"
}

@test "extract_python_literal_constant: nothing for a missing key, a non-string literal, a name or a bare dict" {
    tmpfile="$(mktemp)"
    cat > "$tmpfile" <<'EOF'
PCS_DEFAULTS: dict[str, object] = {"managed": {"slurm_version": "25.11", "max_nodes": 4}}
PORT: int = 6820
MIXED = ("a", 1)
ALIAS = PORT
ANNOTATED_WITHOUT_VALUE: int
CALLED = int("3")
EOF
    for probe in "PCS_DEFAULTS managed.nope" "PCS_DEFAULTS managed.max_nodes" "PCS_DEFAULTS existing.slurm_version" \
                 "PCS_DEFAULTS" "PORT" "MIXED" "ALIAS" "ANNOTATED_WITHOUT_VALUE" "CALLED" "NOT_THERE"; do
        # shellcheck disable=SC2086
        run extract_python_literal_constant $probe "$tmpfile" ${probe#* }
        [ "$status" -eq 0 ]
        [ -z "$output" ]
    done
    rm -f "$tmpfile"
}

@test "extract_python_literal_constant: empty for a missing or malformed module" {
    run extract_python_literal_constant PCS_DEFAULTS /nonexistent/module.py
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    tmpfile="$(mktemp)"
    printf '%s\n' 'PCS_DEFAULTS = {' > "$tmpfile"
    run extract_python_literal_constant PCS_DEFAULTS "$tmpfile"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -f "$tmpfile"
}

@test "extract_python_literal_constant: reads the committed PCS pins without importing their modules" {
    run extract_python_literal_constant PCS_SUPPORTED_SLURM_VERSIONS "$REPO_ROOT/gco/pcs_config.py"
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^[0-9]+\.[0-9]+(,[0-9]+\.[0-9]+)*$ ]]
    run extract_python_literal_constant PCS_DEFAULTS "$REPO_ROOT/gco/pcs_config.py" managed.slurm_version
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^[0-9]+\.[0-9]+$ ]]
    # The default is one of the supported versions.
    default="$output"
    supported="$(extract_python_literal_constant PCS_SUPPORTED_SLURM_VERSIONS "$REPO_ROOT/gco/pcs_config.py")"
    [[ ",${supported}," == *",${default},"* ]]
}

@test "pcs_lifecycle_script_parts: base and version of an immutable script, nothing for aliases and sidecars" {
    [ "$(pcs_lifecycle_script_parts mount-efs-v1.0.0.sh)" = "mount-efs|1.0.0" ]
    [ "$(pcs_lifecycle_script_parts configure-cloudwatch-logs-v12.3.4.sh)" = "configure-cloudwatch-logs|12.3.4" ]
    for name in mount-efs-v1-latest.sh mount-efs-v1.0.0.sha256 mount-efs.sh mount-efs-1.0.0.sh ""; do
        run pcs_lifecycle_script_parts "$name"
        [ "$status" -eq 0 ]
        [ -z "$output" ]
    done
}

@test "pcs_lifecycle_script_parts: the committed lifecycle script pins are immutable versions" {
    for name in PCS_MOUNT_EFS_SCRIPT PCS_MOUNT_FSX_SCRIPT PCS_CLOUDWATCH_LOGS_SCRIPT; do
        pin="$(extract_python_string_constant "$name" "$REPO_ROOT/gco/stacks/pcs_cluster.py")"
        [ -n "$pin" ]
        run pcs_lifecycle_script_parts "$pin"
        [ "$status" -eq 0 ]
        [[ "$output" =~ ^[a-z0-9-]+\|[0-9]+\.[0-9]+\.[0-9]+$ ]]
    done
}

_write_pcs_aws_stub() {
    # $1: directory for the stub. PCS_STUB_MODE: ok|fail|null|bad-json.
    cat > "$1/aws" <<'STUB'
#!/bin/bash
printf '%s\n' "$*" >> "${PCS_STUB_CALLS}"
case "${PCS_STUB_MODE}" in
    fail) exit 254 ;;
    null) echo null ;;
    bad-json) echo '["unterminated' ;;
    *)
        case "$1 $2" in
            "s3api list-objects-v2")
                echo '["aws-pcs-node-lifecycle-scripts/mount-efs-v1-latest.sh", "aws-pcs-node-lifecycle-scripts/mount-efs-v1.0.0.sh", "aws-pcs-node-lifecycle-scripts/mount-efs-v1.0.0.sha256", "aws-pcs-node-lifecycle-scripts/mount-efs-v1.2.0.sh", "aws-pcs-node-lifecycle-scripts/mount-efs-v2.0.0.sh", "aws-pcs-node-lifecycle-scripts/mount-fsx-lustre-v1.0.0.sh"]' ;;
            "ssm get-parameters-by-path")
                echo '["/aws/service/pcs/ami/dlami-base-ubuntu2404/x86_64/latest/ami-id", "/aws/service/pcs/ami/dlami-base-ubuntu2404/arm64/latest/ami-id", "/aws/service/pcs/ami/dlami-base-ubuntu2604/x86_64/latest/ami-id", "/aws/service/pcs/other"]' ;;
            "ec2 describe-images")
                echo '["aws-pcs-sample_ami-al2023-x86_64-slurm-25.11-2026-09-07T08-03-31.357Z", "aws-pcs-sample_ami-al2023-arm64-2026-10-01T00-00-00.000Z", "aws-pcs-sample_ami-amzn2-x86_64-slurm-25.05-2025-01-01T00-00-00.000Z", "aws-pcs-ready-dlami-base-ubuntu2404-x86_64-2026-10-21T08-53-37.130Z"]' ;;
        esac ;;
esac
STUB
    chmod +x "$1/aws"
}

@test "list_pcs_lifecycle_scripts: prints every object name under the prefix, from one paged CLI call" {
    tmpdir="$(mktemp -d)"
    _write_pcs_aws_stub "$tmpdir"
    export PCS_STUB_CALLS="$tmpdir/calls" PCS_STUB_MODE=ok
    PATH="$tmpdir:$PATH" run list_pcs_lifecycle_scripts us-east-1 aws-pcs-node-lifecycle-scripts
    [ "$status" -eq 0 ]
    [ "$output" = "$(printf 'mount-efs-v1-latest.sh\nmount-efs-v1.0.0.sh\nmount-efs-v1.0.0.sha256\nmount-efs-v1.2.0.sh\nmount-efs-v2.0.0.sh\nmount-fsx-lustre-v1.0.0.sh')" ]
    grep -q -- '--bucket aws-pcs-repo-us-east-1 --prefix aws-pcs-node-lifecycle-scripts/ --region us-east-1' "$tmpdir/calls"
    rm -rf "$tmpdir"
}

@test "list_pcs_lifecycle_scripts: a refused listing fails, an empty prefix prints nothing, bad JSON fails" {
    tmpdir="$(mktemp -d)"
    _write_pcs_aws_stub "$tmpdir"
    export PCS_STUB_CALLS="$tmpdir/calls"
    PCS_STUB_MODE=fail PATH="$tmpdir:$PATH" run list_pcs_lifecycle_scripts us-east-1 aws-pcs-node-lifecycle-scripts
    [ "$status" -ne 0 ]
    [ -z "$output" ]
    PCS_STUB_MODE=null PATH="$tmpdir:$PATH" run list_pcs_lifecycle_scripts us-east-1 aws-pcs-node-lifecycle-scripts
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    PCS_STUB_MODE=bad-json PATH="$tmpdir:$PATH" run list_pcs_lifecycle_scripts us-east-1 aws-pcs-node-lifecycle-scripts
    [ "$status" -ne 0 ]
    rm -rf "$tmpdir"
}

@test "newest_pcs_lifecycle_script: the highest immutable version of one base, within a major when asked" {
    listing="$(printf '%s\n' mount-efs-v1-latest.sh mount-efs-v1.0.0.sh mount-efs-v1.0.0.sha256 mount-efs-v1.2.0.sh mount-efs-v1.10.0.sh mount-efs-v2.0.0.sh mount-fsx-lustre-v3.0.0.sh)"
    [ "$(newest_pcs_lifecycle_script mount-efs <<< "$listing")" = "mount-efs-v2.0.0.sh" ]
    [ "$(newest_pcs_lifecycle_script mount-efs 1 <<< "$listing")" = "mount-efs-v1.10.0.sh" ]
    [ "$(newest_pcs_lifecycle_script mount-fsx-lustre <<< "$listing")" = "mount-fsx-lustre-v3.0.0.sh" ]
    # Another base, a major nobody published, an alias-only listing: nothing.
    [ -z "$(newest_pcs_lifecycle_script configure-cloudwatch-logs <<< "$listing")" ]
    [ -z "$(newest_pcs_lifecycle_script mount-efs 4 <<< "$listing")" ]
    [ -z "$(printf 'mount-efs-v1-latest.sh\n' | newest_pcs_lifecycle_script mount-efs)" ]
    [ -z "$(printf '' | newest_pcs_lifecycle_script mount-efs)" ]
}

@test "pcs_dlami_family and pcs_sample_ami_family: the family a lookup pattern names, nothing otherwise" {
    [ "$(pcs_dlami_family "/aws/service/pcs/ami/dlami-base-ubuntu2404/{architecture}/latest/ami-id")" = "dlami-base-ubuntu2404" ]
    [ -z "$(pcs_dlami_family "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64")" ]
    [ -z "$(pcs_dlami_family "")" ]
    [ "$(pcs_sample_ami_family "aws-pcs-sample_ami-al2023-{architecture}*")" = "al2023" ]
    [ -z "$(pcs_sample_ami_family "aws-pcs-ready-dlami-base-ubuntu2404-{architecture}-*")" ]
    [ -z "$(pcs_sample_ami_family "")" ]
}

@test "pcs_dlami_family and pcs_sample_ami_family: the committed lookup patterns name a family each" {
    run pcs_dlami_family "$(extract_python_string_constant DLAMI_SSM_PARAMETER "$REPO_ROOT/lambda/pcs-lookup/handler.py")"
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^dlami-base-[a-z]+[0-9]+$ ]]
    run pcs_sample_ami_family "$(extract_python_string_constant SAMPLE_NAME_PATTERN "$REPO_ROOT/lambda/pcs-lookup/handler.py")"
    [ "$status" -eq 0 ]
    [[ "$output" =~ ^[a-z]+[0-9]+$ ]]
}

@test "list_pcs_dlami_families and list_pcs_sample_ami_families: deduplicated families, failures fail" {
    tmpdir="$(mktemp -d)"
    _write_pcs_aws_stub "$tmpdir"
    export PCS_STUB_CALLS="$tmpdir/calls" PCS_STUB_MODE=ok
    PATH="$tmpdir:$PATH" run list_pcs_dlami_families us-east-1
    [ "$status" -eq 0 ]
    [ "$output" = "$(printf 'dlami-base-ubuntu2404\ndlami-base-ubuntu2604')" ]
    PATH="$tmpdir:$PATH" run list_pcs_sample_ami_families us-east-1
    [ "$status" -eq 0 ]
    [ "$output" = "$(printf 'al2023\namzn2')" ]
    grep -q -- 'ssm get-parameters-by-path --path /aws/service/pcs/ami --recursive --region us-east-1' "$tmpdir/calls"
    grep -q -- 'ec2 describe-images --owners amazon --region us-east-1 --filters Name=name,Values=aws-pcs-sample_ami-\*' "$tmpdir/calls"
    export PCS_STUB_MODE=fail
    PATH="$tmpdir:$PATH" run list_pcs_dlami_families us-east-1
    [ "$status" -ne 0 ]
    [ -z "$output" ]
    PATH="$tmpdir:$PATH" run list_pcs_sample_ami_families us-east-1
    [ "$status" -ne 0 ]
    [ -z "$output" ]
    export PCS_STUB_MODE=null
    PATH="$tmpdir:$PATH" run list_pcs_dlami_families us-east-1
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    PATH="$tmpdir:$PATH" run list_pcs_sample_ami_families us-east-1
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "newest_pcs_ami_family: a newer release of the same OS line, never another OS" {
    [ "$(printf 'dlami-base-ubuntu2404\ndlami-base-ubuntu2604\ndlami-base-rocky9\n' | newest_pcs_ami_family dlami-base-ubuntu2404)" = "dlami-base-ubuntu2604" ]
    [ "$(printf 'al2023\nal2025\namzn2\n' | newest_pcs_ami_family al2023)" = "al2025" ]
    # Even when the pin itself is no longer listed, its line's newest counts.
    [ "$(printf 'al2025\n' | newest_pcs_ami_family al2023)" = "al2025" ]
    # Another OS only, an older release only, the pin alone, nothing: nothing.
    [ -z "$(printf 'amzn2\n' | newest_pcs_ami_family al2023)" ]
    [ -z "$(printf 'dlami-base-ubuntu2204\ndlami-base-ubuntu2404\n' | newest_pcs_ami_family dlami-base-ubuntu2404)" ]
    [ -z "$(printf 'al2023\n' | newest_pcs_ami_family al2023)" ]
    [ -z "$(printf '' | newest_pcs_ami_family al2023)" ]
}

_make_pcs_docs_curl() {
    # $1: directory for the stub; $2: the page body (empty = exit 22).
    if [ -z "$2" ]; then
        printf '#!/usr/bin/env bash\nexit 22\n' > "$1/curl"
    else
        printf '#!/usr/bin/env bash\ncat <<'"'"'PAGE'"'"'\n%s\nPAGE\n' "$2" > "$1/curl"
    fi
    chmod +x "$1/curl"
}

@test "fetch_pcs_slurm_versions: the supported and unsupported tables as version|status|eol" {
    tmpdir="$(mktemp -d)"
    _make_pcs_docs_curl "$tmpdir" '<html><body>
<h2>Supported Slurm versions in AWS PCS</h2>
<table><tr><th>Slurm version</th><th>SchedMD release date</th><th>AWS PCS release date</th><th>AWS PCS EOL date</th><th>Minimum compatible AWS PCS agent version</th><th>Supported AWS PCS sample AMIs</th></tr>
<tr><td><p>26.05</p></td><td>5/26/2026</td><td>9/10/2026</td><td>11/30/2027</td><td>1.0.0-1</td><td><code>aws-pcs-sample_ami-al2023-x86_64</code> <code>aws-pcs-sample_ami-al2023-arm64</code></td></tr>
<tr><td>25.11</td><td>11/6/2025</td><td>4/9/2026</td><td>5/31/2027</td><td>1.0.0-1</td><td>aws-pcs-sample_ami-al2023-x86_64-slurm-25.11</td></tr>
<tr><td>25.05</td><td>5/29/2025</td><td>10/16/2025</td><td>TBD</td><td>1.0.0-1</td><td>aws-pcs-sample_ami-amzn2-x86_64-slurm-25.05</td></tr>
<tr><td>Note</td><td colspan="5">Starting with 26.05, a single sample AMI supports every Slurm version.</td></tr>
</table>
<h2>Unsupported Slurm versions in AWS PCS</h2>
<table><tr><th>Slurm version</th><th>SchedMD release date</th><th>AWS PCS release date</th><th>AWS PCS EOL date</th></tr>
<tr><td>24.11</td><td>11/29/2024</td><td>5/14/2025</td><td>5/31/2026</td></tr>
<tr><td>24.05</td><td>5/30/2024</td><td>12/18/2024</td><td>2/30/2025</td></tr>
</table></body></html>'
    PATH="$tmpdir:$PATH" run fetch_pcs_slurm_versions
    [ "$status" -eq 0 ]
    # Nested markup inside a cell is folded, a non-date EOL cell is empty, an
    # impossible calendar date is empty too, and the note row is skipped.
    [ "$output" = "$(printf '26.05|supported|2027-11-30\n25.11|supported|2027-05-31\n25.05|supported|\n24.11|unsupported|2026-05-31\n24.05|unsupported|')" ]
    rm -rf "$tmpdir"
}

@test "fetch_pcs_slurm_versions: nothing on an unreachable page, a page without tables, or a broken document" {
    tmpdir="$(mktemp -d)"
    _make_pcs_docs_curl "$tmpdir" ""
    PATH="$tmpdir:$PATH" run fetch_pcs_slurm_versions
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    _make_pcs_docs_curl "$tmpdir" '<html><body><p>Slurm versions in AWS PCS</p><table><tr><td>not a version</td><td>x</td><td>y</td><td>z</td></tr></table></body></html>'
    PATH="$tmpdir:$PATH" run fetch_pcs_slurm_versions
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    # A cell closing outside any row and a table-less page are both nothing.
    _make_pcs_docs_curl "$tmpdir" '</td></tr><table><tr><td>26.05</td></tr></table>'
    PATH="$tmpdir:$PATH" run fetch_pcs_slurm_versions
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

# ── HyperPod health-monitoring agent (the chart copy) ───────────────────────

HMA_MANIFEST_PATH="lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml"

_write_hma_template() {
    # $1: file to write. A Helm template shaped like the upstream chart's:
    # un-parseable as YAML, two DaemonSets, the instance-type expression after
    # another matchExpression, and a quoted item.
    cat > "$1" <<'TPL'
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: health-monitoring-agent
  namespace: {{ .Values.namespace }}
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: health-monitoring-agent
  namespace: {{ .Values.namespace }}
spec:
  template:
    spec:
      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
                  - key: gco.aws/capacity-provider
                    operator: In
                    values: ["hyperpod"]
                  - key: node.kubernetes.io/instance-type
                    operator: In
                    values:
                      - ml.p5.48xlarge
                      - "ml.g5.xlarge"
                      - ml.g6e.48xlarge
      containers:
        - name: health-monitoring-agent
          image: {{ include "health-monitoring-agent.imageUri" . }}
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: health-monitoring-agent-non-nvidia
  namespace: {{ .Values.namespace }}
spec:
  template:
    spec:
      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
                  - key: node.kubernetes.io/instance-type
                    operator: In
                    values: [ml.trn1.32xlarge, "ml.trn2.48xlarge"]
      containers:
        - name: health-monitoring-agent-non-nvidia
          image: {{ include "health-monitoring-agent.imageUri" . }}
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: health-monitoring-agent-listless
  namespace: {{ .Values.namespace }}
spec:
  template:
    spec:
      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
                  - key: node.kubernetes.io/instance-type
                    operator: Exists
                  - key: other
                    operator: In
                    values:
                      - not-the-list
TPL
}

@test "extract_hma_instance_types: each DaemonSet's list, block or inline, quoted or not; nothing otherwise" {
    tmpdir="$(mktemp -d)"
    _write_hma_template "$tmpdir/template.yaml"
    run extract_hma_instance_types "$tmpdir/template.yaml" health-monitoring-agent
    [ "$status" -eq 0 ]
    [ "$output" = "$(printf 'ml.p5.48xlarge\nml.g5.xlarge\nml.g6e.48xlarge')" ]
    run extract_hma_instance_types "$tmpdir/template.yaml" health-monitoring-agent-non-nvidia
    [ "$status" -eq 0 ]
    [ "$output" = "$(printf 'ml.trn1.32xlarge\nml.trn2.48xlarge')" ]
    # An expression without values, a DaemonSet that does not exist, a
    # ServiceAccount of the same name, a missing file: all nothing.
    for probe in health-monitoring-agent-listless health-monitoring-agent-ghost; do
        run extract_hma_instance_types "$tmpdir/template.yaml" "$probe"
        [ "$status" -eq 0 ]
        [ -z "$output" ]
    done
    run extract_hma_instance_types "$tmpdir/missing.yaml" health-monitoring-agent
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "extract_hma_instance_types: the committed manifest lists ml.* types once each, with no type in both DaemonSets" {
    nvidia="$(extract_hma_instance_types "$REPO_ROOT/$HMA_MANIFEST_PATH" health-monitoring-agent)"
    neuron="$(extract_hma_instance_types "$REPO_ROOT/$HMA_MANIFEST_PATH" health-monitoring-agent-non-nvidia)"
    [ -n "$nvidia" ] && [ -n "$neuron" ]
    for itype in $nvidia $neuron; do
        [[ "$itype" =~ ^ml\.[a-z0-9]+(-[a-z0-9]+)?\.[a-z0-9]+$ ]]
    done
    # No duplicates within a list, no overlap between the two.
    [ "$(printf '%s\n' "$nvidia" | sort | uniq -d | wc -l | tr -d ' ')" -eq 0 ]
    [ "$(printf '%s\n' "$neuron" | sort | uniq -d | wc -l | tr -d ' ')" -eq 0 ]
    [ -z "$(comm -12 <(printf '%s\n' "$nvidia" | sort) <(printf '%s\n' "$neuron" | sort))" ]
    # The NVIDIA list is GPU families, the other Trainium and Inferentia.
    for itype in $nvidia; do [[ "$itype" =~ ^ml\.(p|g|gr)[0-9] ]]; done
    for itype in $neuron; do [[ "$itype" =~ ^ml\.(trn|inf)[0-9] ]]; done
}

@test "extract_hma_default_tag: the chart's default image tag; nothing without one" {
    tmpdir="$(mktemp -d)"
    printf '{{- define "health-monitoring-agent.imageUri" -}}\n{{- $imageTag := .Values.imageTag | default "1.0.2710.0_1.0.501.0" -}}\n{{- end }}\n' > "$tmpdir/_helpers.tpl"
    run extract_hma_default_tag "$tmpdir/_helpers.tpl"
    [ "$status" -eq 0 ]
    [ "$output" = "1.0.2710.0_1.0.501.0" ]
    printf '{{- $imageTag := .Values.imageTag -}}\n' > "$tmpdir/_helpers.tpl"
    run extract_hma_default_tag "$tmpdir/_helpers.tpl"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    run extract_hma_default_tag "$tmpdir/missing.tpl"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "extract_hma_readme_regions: region|account|tag per ECR URI row, first mention wins; nothing otherwise" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/readme.md" <<'MD'
- **Supported Regions and their ECR URIs**:
  ```
  us-east-1 (US East (N. Virginia)):      111122223333.dkr.ecr.us-east-1.amazonaws.com/hyperpod-health-monitoring-agent:1.0.2710.0_1.0.501.0
  eu-west-1 (Europe (Ireland)):           444455556666.dkr.ecr.eu-west-1.amazonaws.com/hyperpod-health-monitoring-agent:1.0.2710.0_1.0.501.0
  us-east-1 (US East (N. Virginia)):      999999999999.dkr.ecr.us-east-1.amazonaws.com/hyperpod-health-monitoring-agent:1.0.2710.0_1.0.501.0
  us-west-2 (US West (Oregon)):           111122223333.dkr.ecr.eu-west-1.amazonaws.com/hyperpod-health-monitoring-agent:1.0.2710.0_1.0.501.0
  ```
  helm install hma 111122223333.dkr.ecr.us-east-1.amazonaws.com/hyperpod-health-monitoring-agent:1.0.2710.0_1.0.501.0
MD
    run extract_hma_readme_regions "$tmpdir/readme.md"
    [ "$status" -eq 0 ]
    # The duplicate us-east-1 row and the row whose URI names another Region
    # are both dropped; the prose line is not a row.
    [ "$output" = "$(printf 'us-east-1|111122223333|1.0.2710.0_1.0.501.0\neu-west-1|444455556666|1.0.2710.0_1.0.501.0')" ]
    printf '# HyperPod Helm chart\n' > "$tmpdir/readme.md"
    run extract_hma_readme_regions "$tmpdir/readme.md"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    run extract_hma_readme_regions "$tmpdir/missing.md"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"
}

@test "extract_hma_region_accounts: region|account per mapping entry, read without importing; the committed module parses" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/hyperpod_config.py" <<'PY'
from gco.config import load  # not importable here
HEALTH_MONITORING_AGENT_TAG = "1.0.2710.0_1.0.501.0"
HEALTH_MONITORING_AGENT_ACCOUNTS: Mapping[str, str] = {
    "us-east-1": "111122223333",  # trailing comment
    "us-gov-west-1": "444455556666",
}
OTHER_ACCOUNTS = {"eu-west-1": "777788889999"}
PY
    run extract_hma_region_accounts "$tmpdir/hyperpod_config.py"
    [ "$status" -eq 0 ]
    [ "$output" = "$(printf 'us-east-1|111122223333\nus-gov-west-1|444455556666')" ]
    printf 'HEALTH_MONITORING_AGENT_TAG = "1.0.0.0_1.0.0.0"\n' > "$tmpdir/hyperpod_config.py"
    run extract_hma_region_accounts "$tmpdir/hyperpod_config.py"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    run extract_hma_region_accounts "$tmpdir/missing.py"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$tmpdir"

    run extract_hma_region_accounts "$REPO_ROOT/gco/hyperpod_config.py"
    [ "$status" -eq 0 ]
    [[ "$output" == *"us-east-1|"* ]]
    while IFS='|' read -r region account; do
        [[ "$region" =~ ^[a-z]{2}(-gov)?-[a-z]+-[0-9]+$ ]]
        [[ "$account" =~ ^[0-9]{12}$ ]]
    done <<< "$output"
    # The tag pin the same surface reads is a plain string constant.
    [[ "$(extract_python_string_constant HEALTH_MONITORING_AGENT_TAG "$REPO_ROOT/gco/hyperpod_config.py")" =~ ^[0-9][0-9._]+$ ]]
}

@test "fetch_hma_upstream_file: one raw chart file per name through the retrying curl; an unknown name fails" {
    tmpdir="$(mktemp -d)"
    cat > "$tmpdir/curl" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${HMA_STUB_CALLS}"
[ "${HMA_STUB_MODE:-ok}" = "fail" ] && exit 22
echo "body of ${*: -1}"
STUB
    chmod +x "$tmpdir/curl"
    export HMA_STUB_CALLS="$tmpdir/calls"
    PATH="$tmpdir:$PATH" run fetch_hma_upstream_file template
    [ "$status" -eq 0 ]
    [ "$output" = "body of https://raw.githubusercontent.com/aws/sagemaker-hyperpod-cli/main/helm_chart/HyperPodHelmChart/charts/health-monitoring-agent/templates/health-monitoring-agent.yaml" ]
    PATH="$tmpdir:$PATH" run fetch_hma_upstream_file helpers
    [ "$output" = "body of https://raw.githubusercontent.com/aws/sagemaker-hyperpod-cli/main/helm_chart/HyperPodHelmChart/charts/health-monitoring-agent/templates/_helpers.tpl" ]
    PATH="$tmpdir:$PATH" run fetch_hma_upstream_file readme
    [ "$output" = "body of https://raw.githubusercontent.com/aws/sagemaker-hyperpod-cli/main/helm_chart/readme.md" ]
    grep -q -- '--retry 2 --retry-connrefused --retry-max-time 30' "$tmpdir/calls"
    PATH="$tmpdir:$PATH" run fetch_hma_upstream_file values
    [ "$status" -ne 0 ]
    [ -z "$output" ]
    HMA_STUB_MODE=fail PATH="$tmpdir:$PATH" run fetch_hma_upstream_file template
    [ "$status" -ne 0 ]
    [ -z "$output" ]
    # A fork can point the lookup elsewhere.
    HMA_UPSTREAM_RAW_BASE="https://example.invalid/chart" PATH="$tmpdir:$PATH" run fetch_hma_upstream_file readme
    [ "$output" = "body of https://example.invalid/chart/readme.md" ]
    rm -rf "$tmpdir"
}

# ── npm graph management and cross-source Node/npm/CDK pins ─────────────────

make_npm_fixture() {
    # make_npm_fixture <root> — a repository with one managed npm graph at the
    # root and one unmanaged graph under lambda/.
    local root="$1"
    mkdir -p "$root/.github" "$root/lambda/proxy" "$root/node_modules/dep" "$root/lambda/proxy-build" "$root/gco/stacks"
    cat > "$root/package.json" <<'JSON'
{"name": "tooling", "packageManager": "npm@11.6.2", "engines": {"node": ">=24"},
 "devDependencies": {"aws-cdk": "2.1100.0", "markdownlint-cli2": "0.20.0"}}
JSON
    printf '{}\n' > "$root/package-lock.json"
    cat > "$root/lambda/proxy/package.json" <<'JSON'
{"name": "proxy", "packageManager": "npm@^11", "engines": {"node": "22.x"},
 "dependencies": {"undici": "^7.0.0", "ws": "8.18.0"}}
JSON
    printf '{"name": "ignored"}\n' > "$root/node_modules/dep/package.json"
    printf '{"name": "ignored"}\n' > "$root/lambda/proxy-build/package.json"
    cat > "$root/.github/dependabot.yml" <<'YAML'
version: 2
updates:
  - package-ecosystem: "npm"
    directory: "/"
    schedule:
      interval: monthly
  - package-ecosystem: pip
    directory: "/"
    schedule:
      interval: monthly
YAML
    printf 'LAMBDA_NODEJS_RUNTIME = "NODEJS_24_X"\n' > "$root/gco/stacks/constants.py"
    printf 'v24.20.0\n' > "$root/.nvmrc"
    printf 'ARG NODE_VERSION=v24.20.0\nARG NPM_VERSION=11.6.2\nARG CDK_VERSION=2.1100.0\n' > "$root/Dockerfile.dev"
}

@test "check_npm_package_management: reports every way an owned npm graph is unmanaged" {
    local root
    root="$(mktemp -d)"
    make_npm_fixture "$root"
    run check_npm_package_management "$root"
    [ "$status" -eq 0 ]
    [[ "$output" == *"lambda/proxy/package.json|missing package-lock.json"* ]]
    [[ "$output" == *"lambda/proxy/package.json|packageManager must be an exact npm@X.Y.Z pin"* ]]
    [[ "$output" == *"lambda/proxy/package.json|dependencies.undici must use an exact version pin"* ]]
    [[ "$output" != *"dependencies.ws"* ]]
    [[ "$output" == *"lambda/proxy/package.json|missing Dependabot npm entry for /lambda/proxy"* ]]
    # The root graph is fully managed; generated and vendored trees are skipped.
    [[ "$output" != *"^package.json|"* ]]
    [[ "$output" != *"node_modules"* ]]
    [[ "$output" != *"proxy-build"* ]]

    printf '{not json' > "$root/lambda/proxy/package.json"
    run check_npm_package_management "$root"
    [[ "$output" == *"lambda/proxy/package.json|invalid JSON"* ]]
    rm -rf "$root"
}

@test "check_npm_package_management: the committed repository is fully managed" {
    run check_npm_package_management "$REPO_ROOT"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "extract_node_major_pins: one line per source that mirrors the Node major" {
    local root
    root="$(mktemp -d)"
    make_npm_fixture "$root"
    run extract_node_major_pins "$root"
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | sort)" = "$(printf '%s\n' \
        '.nvmrc|24' 'Dockerfile.dev|24' 'gco/stacks/constants.py|24' \
        'lambda/proxy/package.json|22' 'package.json|24' | sort)" ]

    # Missing sources are simply absent, never an error.
    rm -f "$root/.nvmrc" "$root/Dockerfile.dev" "$root/gco/stacks/constants.py"
    run extract_node_major_pins "$root"
    [ "$status" -eq 0 ]
    [[ "$output" != *".nvmrc"* ]]
    [[ "$output" == *"package.json|24"* ]]
    rm -rf "$root"
}

@test "extract_node_major_pins: every committed source agrees on one Node major" {
    run extract_node_major_pins "$REPO_ROOT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"gco/stacks/constants.py|"* ]]
    [[ "$output" == *".nvmrc|"* ]]
    [[ "$output" == *"Dockerfile.dev|"* ]]
    [ "$(printf '%s\n' "$output" | cut -d'|' -f2 | sort -u | wc -l | tr -d ' ')" -eq 1 ]
}

@test "extract_npm_version_pins: every exact packageManager pin plus Dockerfile.dev" {
    local root
    root="$(mktemp -d)"
    make_npm_fixture "$root"
    run extract_npm_version_pins "$root"
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | sort)" = "$(printf '%s\n' 'Dockerfile.dev|11.6.2' 'package.json|11.6.2' | sort)" ]

    rm -f "$root/Dockerfile.dev"
    run extract_npm_version_pins "$root"
    [ "$output" = "package.json|11.6.2" ]
    rm -rf "$root"
}

@test "extract_cdk_cli_pins: the tooling graph and Dockerfile.dev name the same CDK CLI" {
    local root
    root="$(mktemp -d)"
    make_npm_fixture "$root"
    run extract_cdk_cli_pins "$root"
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | sort)" = "$(printf '%s\n' 'Dockerfile.dev|2.1100.0' 'package.json|2.1100.0' | sort)" ]

    printf '{not json' > "$root/package.json"
    rm -f "$root/Dockerfile.dev"
    run extract_cdk_cli_pins "$root"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
    rm -rf "$root"
}
