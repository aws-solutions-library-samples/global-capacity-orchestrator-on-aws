#!/usr/bin/env bash
# =============================================================================
# helpers.sh — shared primitives for the BATS suites
# =============================================================================
#
# Loaded at the top of a suite with `load 'helpers.sh'`. Everything here is
# test harness: .simplecov keeps tests/ out of the coverage report and the
# shell coverage gate never lists it, but lint:shellcheck:shell does lint it.
#
# Subjects are referenced by ABSOLUTE path (see REPO_ROOT). bashcov records
# BASH_SOURCE as the script was invoked and resolves a relative one through a
# single working-directory stack shared by every traced shell; with fixture
# repositories that carry same-named copies (a tracked script copied under a
# temp checkout, say), a relative `source` of that name can be credited to
# the wrong file in either direction. An absolute path needs no resolution.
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

# stub_forbidden <dir> <name>...
#
# Fakes each named command as one that must never run: it fails with a
# distinctive status and message, so a script that reaches for the live
# tool by mistake fails the test loudly instead of silently succeeding.
stub_forbidden() {
    local dir="$1"
    shift
    local name
    for name in "$@"; do
        write_stub "$dir" "$name" <<'STUB'
#!/usr/bin/env bash
echo "unexpected live command: $(basename "$0") $*" >&2
exit 97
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

# path_without <dir> <tool>...
#
# The complement of link_tools: mirrors every executable reachable through the
# current PATH into <dir> as symlinks, first match winning as in PATH lookup,
# except the named tools. For a script that runs most of the toolchain (a
# recorder driving a whole demo, say) an explicit link_tools list is
# impractical; this proves what the script does when one specific tool is
# absent while everything else stays exactly as installed. The named tools may
# also be installed on the machine running the suite — that is the point.
path_without() {
    local dir="$1"
    shift
    mkdir -p "$dir"
    python3 - "$dir" "$@" <<'MIRROR'
import os
import sys

dest, hidden = sys.argv[1], set(sys.argv[2:])
seen = set()
for entry in os.environ.get("PATH", "").split(os.pathsep):
    if not entry or not os.path.isdir(entry):
        continue
    for name in sorted(os.listdir(entry)):
        if name in hidden or name in seen:
            continue
        path = os.path.join(entry, name)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            os.symlink(path, os.path.join(dest, name))
            seen.add(name)
MIRROR
}
# init_fixture_repo <dir>
#
# Turns <dir> into a git repository with everything in it committed, and
# prints the resulting HEAD SHA. The recorders bind a live recording to one
# reviewed commit through verify_recording_git_state, so a fixture checkout
# needs a real history for that guard to pass.
init_fixture_repo() {
    local dir="$1"
    git -C "$dir" init -q
    git -C "$dir" add -A .
    git -C "$dir" -c user.name=CI -c user.email=ci@example.invalid \
        commit -q -m fixture
    git -C "$dir" rev-parse HEAD
}
