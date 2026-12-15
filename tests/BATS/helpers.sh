#!/usr/bin/env bash
# =============================================================================
# helpers.sh — shared primitives for the BATS suites
# =============================================================================
#
# Loaded at the top of a suite with `load 'helpers.sh'`. Everything here is
# test harness, linted by lint:shellcheck:shell like every tracked script.
#
# Suites name their subjects by absolute path (see REPO_ROOT), so they run the
# tracked scripts whatever directory `bats` is started from.
# =============================================================================

# Absolute path of the checkout the suite is testing.
REPO_ROOT="$(cd "${BATS_TEST_DIRNAME}/../.." && pwd)"
export REPO_ROOT

# write_stub <dir> <name>
#
# Writes stdin to <dir>/<name> and makes it executable, creating <dir>. The
# standard way the suites fake an external command: a bash script that records
# its argv and answers what the test scripted.
write_stub() {
    local dir="$1" name="$2"
    mkdir -p "$dir"
    cat > "$dir/$name"
    chmod +x "$dir/$name"
}

# stub_noop <dir> <name>...
#
# Fakes each named command as an executable that succeeds silently — for
# `sleep`, `clear` and friends, whose only effect on a test is to slow it down.
stub_noop() {
    local dir="$1"
    shift
    local name
    for name in "$@"; do
        write_stub "$dir" "$name" <<'STUB'
#!/usr/bin/env bash
exit 0
STUB
    done
}

# link_tools <dir> <tool>...
#
# Symlinks the real executables for the named tools into <dir>, so a test can
# run a script with PATH restricted to <dir> (plus its stubs) and prove what
# the script does when some *other* tool is absent. Skips a tool that is not
# installed rather than failing, so the caller decides whether that matters.
link_tools() {
    local dir="$1"
    shift
    mkdir -p "$dir"
    local tool real
    for tool in "$@"; do
        real="$(command -v "$tool" 2>/dev/null || true)"
        if [ -n "$real" ] && [ ! -e "$dir/$tool" ]; then
            ln -s "$real" "$dir/$tool"
        fi
    done
}
