#!/usr/bin/env bats
# ─────────────────────────────────────────────────────────────────────────────
# BATS tests for .github/scripts/run-semgrep.sh
# ─────────────────────────────────────────────────────────────────────────────
# The wrapper runs `semgrep scan` with repo-wide rule suppressions loaded from
# .github/config/semgrep-excluded-rules.txt — each non-comment, non-blank line
# becomes a `--exclude-rule` flag. These tests stub `semgrep` on PATH so the
# real engine never runs: the stub records the exact argv it was handed (one
# token per line) and the tests assert on the flags the wrapper built.
#
# The script is POSIX sh on purpose (the semgrep container image need not ship
# bash), so its target interpreter is `sh` — dash on the Debian-family CI
# runners. The fixture-driven tests run it under `bash` so the coverage gate
# can trace it (bashcov only sees Bash); the two tests against the committed
# default suppression file run it under `sh` as well, so the same read loop,
# `case` and `exec` are proven under the shell it actually ships for.
#
# Run:  bats tests/BATS/test_run_semgrep.bats
# ─────────────────────────────────────────────────────────────────────────────

load 'helpers.sh'

SCRIPT="$REPO_ROOT/.github/scripts/run-semgrep.sh"

setup() {
    # Stub `semgrep` that records its argv and exits 0, so the wrapper's
    # `exec semgrep ...` is intercepted without invoking the real engine.
    STUB_BIN="$BATS_TEST_TMPDIR/bin"
    export SEMGREP_ARGS_OUT="$BATS_TEST_TMPDIR/semgrep_args"
    write_stub "$STUB_BIN" semgrep <<'STUB'
#!/bin/sh
printf '%s\n' "$@" > "$SEMGREP_ARGS_OUT"
STUB
    export PATH="$STUB_BIN:$PATH"
}

# ── Static checks ────────────────────────────────────────────────────────────

@test "run-semgrep.sh passes sh -n syntax check" {
    sh -n "$SCRIPT"
}

@test "run-semgrep.sh passes shellcheck" {
    command -v shellcheck &>/dev/null || skip "shellcheck not installed"
    shellcheck -x "$SCRIPT"
}

# ── Exclude-rule expansion ───────────────────────────────────────────────────

@test "one --exclude-rule per non-comment, non-blank line" {
    printf '# header comment\n\nrule.one\nrule.two\n' > "$BATS_TEST_TMPDIR/excl.txt"
    SEMGREP_EXCLUDE_RULES_FILE="$BATS_TEST_TMPDIR/excl.txt" run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [ "$(grep -ce '--exclude-rule' "$SEMGREP_ARGS_OUT")" -eq 2 ]
    grep -qx 'rule.one' "$SEMGREP_ARGS_OUT"
    grep -qx 'rule.two' "$SEMGREP_ARGS_OUT"
}

@test "comment and blank lines produce no --exclude-rule flags" {
    printf '# only comments\n\n   \n# another\n' > "$BATS_TEST_TMPDIR/excl.txt"
    SEMGREP_EXCLUDE_RULES_FILE="$BATS_TEST_TMPDIR/excl.txt" run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    ! grep -qe '--exclude-rule' "$SEMGREP_ARGS_OUT"
}

@test "an inline comment after a rule id is stripped to the id" {
    printf 'rule.alpha  # keep only the id\n' > "$BATS_TEST_TMPDIR/excl.txt"
    SEMGREP_EXCLUDE_RULES_FILE="$BATS_TEST_TMPDIR/excl.txt" run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [ "$(grep -ce '--exclude-rule' "$SEMGREP_ARGS_OUT")" -eq 1 ]
    grep -qx 'rule.alpha' "$SEMGREP_ARGS_OUT"
    ! grep -q 'keep' "$SEMGREP_ARGS_OUT"
}

@test "a final rule line without a trailing newline is still applied" {
    # `read` returns non-zero at EOF even when it filled the variable; the
    # loop's `|| [ -n "$rule" ]` is what keeps the last line from vanishing.
    printf 'rule.one\nrule.last' > "$BATS_TEST_TMPDIR/excl.txt"
    SEMGREP_EXCLUDE_RULES_FILE="$BATS_TEST_TMPDIR/excl.txt" run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [ "$(grep -ce '--exclude-rule' "$SEMGREP_ARGS_OUT")" -eq 2 ]
    grep -qx 'rule.last' "$SEMGREP_ARGS_OUT"
}

@test "a missing suppression file yields no excludes but still runs the scan" {
    SEMGREP_EXCLUDE_RULES_FILE="$BATS_TEST_TMPDIR/does-not-exist.txt" run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"no suppression file"* ]]
    [ "$(grep -c -e '--exclude-rule' "$SEMGREP_ARGS_OUT")" -eq 0 ]
    grep -qx 'scan' "$SEMGREP_ARGS_OUT"
}

# The committed list no longer holds mutable-action-tag: every third-party action
# is pinned to a commit SHA, so the rule has nothing left to flag, and
# re-suppressing it would mask a real regression. These run under `sh`, the
# interpreter the script ships for.
@test "the committed default suppression file no longer excludes mutable-action-tag" {
    run sh "$SCRIPT"
    [ "$status" -eq 0 ]
    ! grep -q 'github-actions-mutable-action-tag' "$SEMGREP_ARGS_OUT"
}

# The one rule the committed list excludes is semgrep's P-384 minimum for
# elliptic curves: GCO's PKIs use P-256 on purpose (the file says why), and
# tests/test_elliptic_curve_minimum.py keeps weaker curves out. Another rule in
# the list is a decision this test makes someone state.
@test "the committed default suppression file excludes the elliptic-curve minimum and nothing else" {
    run sh "$SCRIPT"
    [ "$status" -eq 0 ]
    [ "$(grep -c -x -e '--exclude-rule' "$SEMGREP_ARGS_OUT")" -eq 1 ]
    grep -qx 'python.cryptography.security.insufficient-ec-key-size.insufficient-ec-key-size' "$SEMGREP_ARGS_OUT"
}

@test "the committed default suppression file still drives a clean scan" {
    run sh "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"applied rule suppressions"* ]]
    [ "$(head -1 "$SEMGREP_ARGS_OUT")" = "scan" ]
    [ "$(tail -1 "$SEMGREP_ARGS_OUT")" = "." ]
}

@test "the committed default suppression file resolves from the script's own location" {
    # No SEMGREP_EXCLUDE_RULES_FILE: the wrapper must find .github/config/ from
    # .github/scripts/, whatever the caller's working directory is.
    cd "$BATS_TEST_TMPDIR"
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [[ "$output" == *"applied rule suppressions from $REPO_ROOT/.github/config/semgrep-excluded-rules.txt"* ]]
}

# ── Argument assembly ────────────────────────────────────────────────────────

@test "caller-supplied extra args are forwarded to semgrep" {
    printf 'rule.one\n' > "$BATS_TEST_TMPDIR/excl.txt"
    SEMGREP_EXCLUDE_RULES_FILE="$BATS_TEST_TMPDIR/excl.txt" run bash "$SCRIPT" --verbose
    [ "$status" -eq 0 ]
    grep -qxe '--verbose' "$SEMGREP_ARGS_OUT"
}

@test "the assembled command scans the repo with JSON report output" {
    printf 'rule.one\n' > "$BATS_TEST_TMPDIR/excl.txt"
    SEMGREP_EXCLUDE_RULES_FILE="$BATS_TEST_TMPDIR/excl.txt" run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [ "$(head -1 "$SEMGREP_ARGS_OUT")" = "scan" ]
    grep -qxe '--config' "$SEMGREP_ARGS_OUT"
    grep -qx 'auto' "$SEMGREP_ARGS_OUT"
    grep -qxe '--error' "$SEMGREP_ARGS_OUT"
    grep -qxe '-o' "$SEMGREP_ARGS_OUT"
    grep -qx 'semgrep-report.json' "$SEMGREP_ARGS_OUT"
    [ "$(tail -1 "$SEMGREP_ARGS_OUT")" = "." ]
}

@test "the wrapper exec's semgrep, so its exit status is semgrep's" {
    write_stub "$STUB_BIN" semgrep <<'STUB'
#!/bin/sh
exit 7
STUB
    SEMGREP_EXCLUDE_RULES_FILE="$BATS_TEST_TMPDIR/does-not-exist.txt" run bash "$SCRIPT"
    [ "$status" -eq 7 ]
}
