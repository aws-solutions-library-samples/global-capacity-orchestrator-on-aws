#!/usr/bin/env bash
#
# install-cli-container.sh — install a `gco` shell function that runs the GCO CLI
# inside the CLI container against your current working directory.
#
# Why a function instead of a bare alias? A function forwards arguments and
# pipes correctly, attaches a TTY only when one is present (so it also works
# in scripts and CI), and bakes in the correct container socket for the
# runtime you actually have — which a copy-pasted `docker run ...` alias does
# not. The block is written between marker lines, so re-running this script
# updates it in place instead of appending duplicates.
#
# By default it also builds (or refreshes) the CLI image from Dockerfile.cli
# with the detected runtime before installing the function, so a single run
# takes a fresh clone all the way to a working `gco`. Re-running always rebuilds
# (cached layers make that cheap), which transparently replaces a stale local
# image. Pass --no-build to skip the build when you manage the image yourself.
#
set -euo pipefail

MARKER_BEGIN="# >>> gco >>>"
MARKER_END="# <<< gco <<<"
IMAGE="gco-dev"
FORCED_RUNTIME=""
RC_FILE=""
PRINT_ONLY=0
NO_BUILD=0
AWS_WRITABLE=0
UNINSTALL=0
SOCKET_OVERRIDE=""
NO_SOCKET=0

# Host environment variables forwarded into the container in bare `-e NAME`
# form. Every runtime (Docker, Finch/nerdctl, and Podman) passes a variable only
# when it is set in the caller's environment, so an unset variable never becomes
# an empty override. The AWS entries preserve the host credential/Region chain;
# the GCO_AUTOPILOT entries preserve engine, model, and generated-config choices;
# the GCO_ENABLE_* entries are the feature flags that gate `gco mission`,
# `gco swarm`, `gco config` and the destructive and infrastructure commands
# (gco_mcp/feature_flags.py is the registry, and tests/test_mcp_feature_flags.py
# fails when a registered flag is missing here); the rest are the CLI settings
# docs/CLI.md lists under "Environment Variables" and the secrets the docs tell
# you to pass through the environment rather than on the command line.
#
# Values naming files outside ~/.aws are forwarded but require a matching mount.
# Likewise, GCO_AUTOPILOT_CONFIG_DIR must be a writable path as seen *inside*
# the container (normally under /root/.gco or /workspace), not an arbitrary host
# path. Variables that name host paths (GCO_CACHE_DIR, GCO_AUTOPILOT_PLUGIN_DIRS,
# GCO_STORAGE_LOCAL_ROOT, GCO_METRICS_LOCAL_ROOT, GCO_RUNAI_CA_FILE, ...) are
# intentionally not forwarded: the path would not exist in the container.
#
# One name per line, sorted (byte order, as `LC_ALL=C sort`); the test checks
# that too.
forwarded_env_vars() {
    cat <<'EOF'
AWS_ACCESS_KEY_ID
AWS_CA_BUNDLE
AWS_CONFIG_FILE
AWS_CREDENTIAL_EXPIRATION
AWS_DEFAULT_PROFILE
AWS_DEFAULT_REGION
AWS_EC2_METADATA_DISABLED
AWS_ENDPOINT_URL
AWS_MAX_ATTEMPTS
AWS_PROFILE
AWS_REGION
AWS_RETRY_MODE
AWS_ROLE_ARN
AWS_ROLE_SESSION_NAME
AWS_SECRET_ACCESS_KEY
AWS_SESSION_TOKEN
AWS_SHARED_CREDENTIALS_FILE
AWS_USE_DUALSTACK_ENDPOINT
AWS_USE_FIPS_ENDPOINT
AWS_WEB_IDENTITY_TOKEN_FILE
GCO_API_GATEWAY_REGION
GCO_ARGOCD_ADMIN_PASSWORD
GCO_AUTOPILOT_CODEX_MODEL
GCO_AUTOPILOT_CONFIG_DIR
GCO_AUTOPILOT_ENGINE
GCO_AUTOPILOT_MODEL
GCO_AUTOPILOT_OPENCODE_MODEL
GCO_AUTOPILOT_SMALL_FAST_MODEL
GCO_DASHBOARD_PORT
GCO_DEFAULT_NAMESPACE
GCO_DEFAULT_REGION
GCO_ENABLE_ALL_TOOLS
GCO_ENABLE_CAPACITY_PURCHASE
GCO_ENABLE_CONFIG_MANAGEMENT
GCO_ENABLE_DESTRUCTIVE_OPERATIONS
GCO_ENABLE_IMAGE_PUBLISH
GCO_ENABLE_INFRASTRUCTURE_DEPLOY
GCO_ENABLE_INFRASTRUCTURE_DESTROY
GCO_ENABLE_LOCAL_METRICS
GCO_ENABLE_LOCAL_STORAGE_SYNC
GCO_ENABLE_MISSION
GCO_ENABLE_MODEL_UPLOAD
GCO_ENABLE_QUOTA_REQUESTS
GCO_ENABLE_RUNAI_CAPACITY
GCO_ENABLE_SEMANTIC_PROGRESS
GCO_ENABLE_SUPPORTABILITY
GCO_ENABLE_SWARM
GCO_GLOBAL_REGION
GCO_GRAFANA_ADMIN_PASSWORD
GCO_GRAFANA_USER_PASSWORD
GCO_LOG_LEVEL
GCO_MCP_CODE_MODE_MAX_DURATION_SECS
GCO_MCP_CODE_MODE_MAX_MEMORY
GCO_MISSION_BEDROCK_MODEL_ID
GCO_MISSION_BEDROCK_REGION
GCO_MISSION_STATE_BACKEND
GCO_MONITORING_REGION
GCO_OUTPUT_FORMAT
GCO_PROJECT_NAME
GCO_REGIONAL_API
GCO_RUNAI_CLIENT_ID
GCO_RUNAI_CLIENT_SECRET
GCO_RUNAI_URL
GCO_STUDIO_NEW_PASSWORD
GCO_STUDIO_PASSWORD
GCO_VERBOSE
GCO_WEBHOOK_SECRET
GCO_WEBHOOK_URL
K8S_API_TIMEOUT
EOF
}

# The CLI image is built from Dockerfile.cli at the repository root. Resolve it
# from this script's own location so the build works from any working directory.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
DOCKERFILE="$REPO_ROOT/Dockerfile.cli"

log()  { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }

# Values supplied through --runtime, --image, CDK_DOCKER, or
# XDG_RUNTIME_DIR are persisted into a shell profile and therefore cross a
# second shell-parsing boundary. Emit simple image/runtime names unchanged for
# readability, but POSIX-single-quote anything containing shell syntax. The
# sed replacement turns each embedded apostrophe into the safe '\'' sequence.
shell_quote() {
    printf "'"
    printf '%s' "$1" | sed "s/'/'\\\\''/g"
    printf "'"
}

shell_word() {
    case "$1" in
        ""|*[!A-Za-z0-9_./:@+-]*) shell_quote "$1" ;;
        *) printf '%s' "$1" ;;
    esac
}

require_single_line() {
    local label="$1" value="$2"
    case "$value" in
        *$'\n'*|*$'\r'*) die "$label must not contain line breaks" ;;
    esac
}

usage() {
    cat <<'EOF'
install-cli-container.sh — install a `gco` shell function for the CLI container.

Usage: scripts/install-cli-container.sh [options]

  -p, --print          Print the shell function to stdout and exit (no build, no writes).
  -r, --runtime NAME   Force a runtime (docker|finch|podman) vs auto-detecting.
      --rc PATH        Target this rc file instead of the one inferred from $SHELL.
      --image NAME     CLI image to build and run (default: gco-dev).
      --no-build       Skip building the CLI image; assume it already exists.
      --aws-writable   Mount ~/.aws read-write so `aws sso login` can run in
                       the container and cache its token for the host (default:
                       read-only).
      --socket PATH    Share this Docker-compatible API socket with the container
                       instead of discovering one. PATH is as the runtime's
                       containers see it (inside its VM, for a VM-based runtime).
      --no-socket      Share no runtime socket. Build-heavy commands then need a
                       host install of the CLI.
      --uninstall      Remove the managed block from the rc file and exit.
  -h, --help           Show this help and exit.

By default the script builds (or refreshes) the CLI image from Dockerfile.cli
with the detected runtime, then installs the `gco` function. Detection prefers
docker, then finch, then podman (the first whose daemon answers `<rt> info`).
GCO_CONTAINER_RUNTIME or CDK_DOCKER override detection.

Runtime socket: build-heavy commands (`gco stacks deploy-all`, `gco images
build`) drive the runtime from inside the container through its Docker-compatible
API socket. The script tries the runtime's usual socket paths (Docker's, the
current Docker context's, Podman's API service, finch-daemon's in the Finch VM),
keeps the first one a Docker CLI in the CLI image can reach, and mounts it at
/var/run/docker.sock. For a daemon without BuildKit (Podman, finch-daemon) the
function also sets DOCKER_BUILDKIT=0, and where SELinux keeps containers off the
socket (Podman machines, Fedora) it disables label separation for the container.

AWS credentials: the function mounts ~/.aws and forwards the standard AWS
environment variables (AWS_PROFILE, AWS_REGION, static keys, session tokens,
role/web-identity settings, endpoint and retry overrides) only when the calling
shell has them set. So `AWS_PROFILE=prod gco status`, an exported SSO or
assume-role session, static keys, and a plain ~/.aws/config all work the same
way inside the container as they do on the host.

Working directory: the function mounts the current directory at /workspace,
over the checkout the image installed the CLI from, so gco runs that
directory's code and reads its cdk.json. Run it from a GCO checkout's root
(cdk.json beside app.py and the gco package). Mounted anywhere else, the
container cannot find the CLI's code, so the function refuses before starting
one, for gco --help and gco --version too: below a checkout's root with gco's
own message, which names the root to run from, and elsewhere with one that
says to run gco from a checkout's root.

Autopilot controls are also forwarded by name: GCO_AUTOPILOT_ENGINE,
GCO_AUTOPILOT_MODEL, GCO_AUTOPILOT_CODEX_MODEL, GCO_AUTOPILOT_OPENCODE_MODEL,
GCO_AUTOPILOT_SMALL_FAST_MODEL, and GCO_AUTOPILOT_CONFIG_DIR. Config-directory
values must name a writable path as seen inside the container.

Feature flags and CLI settings: every GCO_ENABLE_* flag (GCO_ENABLE_MISSION,
GCO_ENABLE_SWARM, GCO_ENABLE_ALL_TOOLS, ...), the Mission settings
(GCO_MISSION_STATE_BACKEND, GCO_MISSION_BEDROCK_MODEL_ID,
GCO_MISSION_BEDROCK_REGION, the script sandbox caps), the settings docs/CLI.md
lists under "Environment Variables" (GCO_PROJECT_NAME, GCO_OUTPUT_FORMAT,
GCO_VERBOSE, GCO_LOG_LEVEL, the Region overrides, ...) and the secrets the docs
pass through the environment (GCO_STUDIO_PASSWORD, GCO_WEBHOOK_SECRET, the
Grafana, Argo CD and Run:ai credentials) are forwarded the same way, so an
export in the calling shell means the same thing inside the container as it
does for an installed gco. Variables that name host paths (GCO_CACHE_DIR,
GCO_AUTOPILOT_PLUGIN_DIRS, GCO_STORAGE_LOCAL_ROOT, GCO_METRICS_LOCAL_ROOT,
GCO_RUNAI_CA_FILE) are not forwarded; the path would not exist in the
container. The list is baked into the function when this script runs, so
re-run the script after pulling a release that adds a variable.

Dashboard: `gco dashboard start` and `gco dashboard serve` serve the web
dashboard from the container in the foreground, so for those two commands (and
only then, global options such as `gco -v dashboard start` included) the
function publishes the container's port 8501 on
127.0.0.1:${GCO_DASHBOARD_PORT:-8501}. Every other command runs in a container
of its own, which cannot reach the dashboard: `gco dashboard status` and `open`
print its link instead of checking it, and Ctrl-C in the terminal it was
started from stops it.
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        -p|--print) PRINT_ONLY=1; shift ;;
        -r|--runtime) [ "$#" -ge 2 ] || die "--runtime needs a value"; FORCED_RUNTIME="$2"; shift 2 ;;
        --runtime=*) FORCED_RUNTIME="${1#*=}"; shift ;;
        --rc) [ "$#" -ge 2 ] || die "--rc needs a value"; RC_FILE="$2"; shift 2 ;;
        --rc=*) RC_FILE="${1#*=}"; shift ;;
        --image) [ "$#" -ge 2 ] || die "--image needs a value"; IMAGE="$2"; shift 2 ;;
        --image=*) IMAGE="${1#*=}"; shift ;;
        --no-build) NO_BUILD=1; shift ;;
        --aws-writable) AWS_WRITABLE=1; shift ;;
        --socket) [ "$#" -ge 2 ] || die "--socket needs a value"; SOCKET_OVERRIDE="$2"; shift 2 ;;
        --socket=*) SOCKET_OVERRIDE="${1#*=}"; shift ;;
        --no-socket) NO_SOCKET=1; shift ;;
        --uninstall) UNINSTALL=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option: $1 (try --help)" ;;
    esac
done

# Detection mirrors cli/_container_runtime.py: only accept a runtime whose
# daemon actually answers `<rt> info`.
runtime_responds() {
    command -v "$1" >/dev/null 2>&1 || return 1
    "$1" info >/dev/null 2>&1
}

detect_runtime() {
    local rt
    for rt in docker finch podman; do
        if runtime_responds "$rt"; then
            printf '%s\n' "$rt"
            return 0
        fi
    done
    return 1
}

resolve_runtime() {
    local override=""
    if [ -n "$FORCED_RUNTIME" ]; then
        override="$FORCED_RUNTIME"
    elif [ -n "${GCO_CONTAINER_RUNTIME:-}" ]; then
        override="$GCO_CONTAINER_RUNTIME"
    elif [ -n "${CDK_DOCKER:-}" ]; then
        override="$CDK_DOCKER"
    fi
    if [ -n "$override" ]; then
        runtime_responds "$override" || warn "runtime '$override' is not answering '$override info' yet; using it anyway"
        printf '%s\n' "$override"
        return 0
    fi
    detect_runtime
}

# -- Runtime socket ------------------------------------------------------------
#
# A bind-mount source is a path as the runtime's daemon sees it: inside the VM
# of Docker Desktop, Colima, OrbStack, a Podman machine or Finch, on the host
# otherwise. So the candidates below are daemon-side paths, and each one is
# proven by running the CLI image with it mounted rather than by looking for a
# file on this host.

# The filesystem path of a unix:// endpoint (a Docker context, DOCKER_HOST,
# Podman's remote socket); nothing for tcp://, ssh:// or a named pipe.
endpoint_path() {
    case "$1" in
        unix://*) printf '%s\n' "${1#unix://}" ;;
        /*) printf '%s\n' "$1" ;;
    esac
}

# Socket paths to try for a runtime, most likely first, one per line:
#   docker  /var/run/docker.sock, which Docker Desktop, Colima and OrbStack
#           serve inside their VMs and rootful Linux Docker on the host; then
#           DOCKER_HOST and the current context's socket (rootless Docker).
#   podman  the API socket `podman info` reports (inside the machine on macOS
#           and Windows), then the usual rootless and rootful paths.
#   finch   finch-daemon's /run/finch.sock (in the Finch VM on macOS, on the
#           host on Linux), then the VM's /var/run/docker.sock link to it.
socket_candidates_for() {
    case "$1" in
        docker)
            printf '%s\n' /var/run/docker.sock
            endpoint_path "${DOCKER_HOST:-}"
            endpoint_path "$(docker context inspect --format '{{.Endpoints.docker.Host}}' 2>/dev/null || true)"
            ;;
        podman)
            endpoint_path "$(podman info --format '{{.Host.RemoteSocket.Path}}' 2>/dev/null || true)"
            printf '%s\n' "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/podman/podman.sock" /run/podman/podman.sock
            ;;
        finch)
            printf '%s\n' /run/finch.sock /var/run/docker.sock
            ;;
    esac | awk 'NF && !seen[$0]++'
}

# Run inside the CLI image with a candidate mounted at /var/run/docker.sock: a
# Docker CLI must reach a daemon there, and the daemon's /_ping headers say what
# it is. Docker Engine answers `Server: Docker/<version>`; Podman answers
# `Server: Libpod/<version>` and finch-daemon no Server header, and neither has
# a BuildKit API.
SOCKET_PROBE='docker version --format "{{.Server.Version}}" >/dev/null 2>&1 || exit 3; curl -fsS -o /dev/null -D - --unix-socket /var/run/docker.sock http://localhost/_ping 2>/dev/null | tr -d "\r" | sed -n "s/^[Ss]erver: */server=/p"; echo gco-socket-ok'

# probe_socket RUNTIME IMAGE PATH [RUN ARGS...]: print the probe's answer and
# succeed when the daemon behind PATH answered. --mount, unlike -v, fails on a
# missing source instead of creating an empty directory in its place.
probe_socket() {
    local rt="$1" image="$2" mount="type=bind,source=$3,target=/var/run/docker.sock" out
    shift 3
    out="$("$rt" run --rm "$@" --mount "$mount" "$image" sh -c "$SOCKET_PROBE" 2>/dev/null)" || return 1
    case "$out" in
        *gco-socket-ok*) printf '%s\n' "$out" ;;
        *) return 1 ;;
    esac
}

# discover_socket RUNTIME IMAGE: set SOCKET_PATH, SOCKET_LABEL_OFF and
# SOCKET_BUILDKIT for the first candidate (or --socket) that answers, or leave
# SOCKET_PATH empty with SOCKET_NONE_REASON saying why. SELinux (Podman
# machines, Fedora) keeps a container off a socket it did not label, so a
# candidate that fails is tried again with label separation disabled. Finch's
# nerdctl has no SELinux labels to disable.
SOCKET_PATH=""
SOCKET_LABEL_OFF=0
SOCKET_BUILDKIT=0
SOCKET_TRIED=""
SOCKET_NONE_REASON=""
# Probe the candidate paths read from stdin, keeping the first that answers.
probe_candidates() {
    local rt="$1" image="$2" candidate out
    while IFS= read -r candidate; do
        [ -n "$candidate" ] || continue
        SOCKET_TRIED="${SOCKET_TRIED:+$SOCKET_TRIED, }$candidate"
        if out="$(probe_socket "$rt" "$image" "$candidate")"; then
            SOCKET_LABEL_OFF=0
        elif [ "$rt" != "finch" ] && out="$(probe_socket "$rt" "$image" "$candidate" --security-opt label=disable)"; then
            SOCKET_LABEL_OFF=1
        else
            continue
        fi
        SOCKET_PATH="$candidate"
        case "$out" in
            *"server=Docker/"*) SOCKET_BUILDKIT=1 ;;
            *) SOCKET_BUILDKIT=0 ;;
        esac
        return 0
    done
    return 1
}

discover_socket() {
    local rt="$1" image="$2"
    if [ "$NO_SOCKET" -eq 1 ]; then
        SOCKET_NONE_REASON="--no-socket"
        return 0
    fi
    if [ -n "$SOCKET_OVERRIDE" ]; then
        probe_candidates "$rt" "$image" <<< "$SOCKET_OVERRIDE" && return 0
    else
        probe_candidates "$rt" "$image" < <(socket_candidates_for "$rt") && return 0
    fi
    if [ -z "$SOCKET_TRIED" ]; then
        SOCKET_NONE_REASON="$rt has no host socket to share"
    elif [ "$rt" = "finch" ]; then
        SOCKET_NONE_REASON="this Finch VM serves no Docker-compatible socket"
    else
        SOCKET_NONE_REASON="no Docker-compatible API answered at $SOCKET_TRIED"
    fi
}

# Arguments for `<runtime> run` that share the discovered socket.
socket_args() {
    [ -n "$SOCKET_PATH" ] || return 0
    # shellcheck disable=SC2059  # the format is the literal after --; ShellCheck 0.12.0 reads its -v as printf -v
    printf -- '-v %s ' "$(shell_quote "$SOCKET_PATH:/var/run/docker.sock")"
    if [ "$SOCKET_LABEL_OFF" -eq 1 ]; then
        printf -- '--security-opt label=disable '
    fi
    if [ "$SOCKET_BUILDKIT" -eq 0 ]; then
        printf -- '-e DOCKER_BUILDKIT=0 '
    fi
}

socket_desc() {
    if [ -z "$SOCKET_PATH" ]; then
        printf 'none (%s)' "$SOCKET_NONE_REASON"
        return 0
    fi
    printf '%s -> /var/run/docker.sock' "$SOCKET_PATH"
    if [ "$SOCKET_BUILDKIT" -eq 1 ]; then
        printf ' (BuildKit)'
    else
        printf ' (classic builder: DOCKER_BUILDKIT=0)'
    fi
    if [ "$SOCKET_LABEL_OFF" -eq 1 ]; then
        printf ', SELinux label separation off'
    fi
}

# fish cannot parse POSIX function syntax, so writing this block into a fish
# config would produce a file fish errors on at every new shell — and writing
# it to ~/.profile (which fish does not read) would look like a successful
# install that silently never provides `gco`. Fail loudly with the two real
# options instead.
refuse_fish() {
    cat >&2 <<'EOF'
error: fish shell cannot source this POSIX function.
Either run the CLI through a POSIX shell:
    bash -lc 'gco --help'
or add a fish wrapper of your own using the printed command as the body:
    scripts/install-cli-container.sh --print
Pass --rc PATH to install into a specific file anyway.
EOF
    exit 1
}

choose_rc_file() {
    if [ -n "$RC_FILE" ]; then
        printf '%s\n' "$RC_FILE"
        return
    fi
    case "$(basename "${SHELL:-sh}")" in
        zsh)  printf '%s\n' "$HOME/.zshrc" ;;
        bash) printf '%s\n' "$HOME/.bashrc" ;;
        fish) refuse_fish ;;
        *)    printf '%s\n' "$HOME/.profile" ;;
    esac
}

# Copy stdin to stdout without the managed block.
strip_block() {
    awk -v b="$MARKER_BEGIN" -v e="$MARKER_END" '$0 == b { skip = 1 }; skip != 1 { print }; $0 == e { skip = 0 }'
}

# Remove the managed block, leaving any surrounding rc content untouched.
remove_block() {
    local rc="$1" tmp
    [ -f "$rc" ] || { log "Nothing to remove: $rc does not exist."; return 0; }
    if ! grep -qF "$MARKER_BEGIN" "$rc"; then
        log "Nothing to remove: no gco block found in $rc."
        return 0
    fi
    tmp="$(mktemp)"
    strip_block < "$rc" > "$tmp"
    mv "$tmp" "$rc"
    log "Removed the 'gco' function block from $rc."
    log "Open a new shell (or unset it with: unset -f gco) to finish."
}

# SELinux-enforcing hosts (Fedora, RHEL, CentOS Stream and friends) deny a
# container access to every bind mount unless the mount carries a relabel
# option. Without it `gco` starts and then fails on "permission denied" for
# /workspace and ~/.aws, which reads like a GCO bug rather than a host policy.
# `z` (lowercase) applies a shared label so several containers — and the host —
# keep access; `Z` would relabel exclusively and break other consumers of
# ~/.aws. Non-SELinux hosts get no suffix, keeping their command lines clean.
mount_suffix_for_host() {
    if command -v selinuxenabled >/dev/null 2>&1 && selinuxenabled 2>/dev/null; then
        printf ',z'
    fi
}

# Emit one bare `-e NAME` flag per forwarded host variable.
forwarded_env_args() {
    local name
    forwarded_env_vars | while IFS= read -r name; do
        printf -- '-e %s ' "$name"
    done
}

emit_block() {
    local rt="$1" socket="$2" image="$3" forwarded_env="$4" mount_opts="$5" rt_word image_word
    rt_word="$(shell_word "$rt")"
    image_word="$(shell_word "$image")"
    # Four persistence mounts make every `gco autopilot` engine (and anything
    # else that keeps state under ~/.gco) survive the --rm container lifecycle:
    #   gco-dev-tools    -> /root/.npm-global           named volume; pinned
    #                                                   Claude Code, Codex, and
    #                                                   OpenCode lazy installs
    #   ~/.claude        -> /root/.claude               host dir; CLAUDE_CONFIG_DIR
    #                                                   keeps Claude onboarding
    #                                                   and transcripts
    #   ~/.gco           -> /root/.gco                  host dir; GCO CLI state
    #                                                   plus the generated MCP/
    #                                                   Codex/OpenCode configs and
    #                                                   isolated Codex sessions
    #   gco-dev-opencode -> /root/.local/share/opencode named volume; OpenCode's
    #                                                   session database, so
    #                                                   --continue/--resume work
    #                                                   across container runs
    # OpenCode state is a named volume rather than a host mount on purpose: the
    # host's own ~/.local/share/opencode may belong to a different OpenCode
    # release, and sharing one SQLite database across versions is not safe.
    # The host dirs are pre-created so a root-owned mount point is never
    # created on Linux hosts.
    cat <<EOF
$MARKER_BEGIN
# Run the \`gco\` CLI inside the GCO CLI container, against \$PWD.
# Managed by scripts/install-cli-container.sh — re-run that script to regenerate
# after switching container runtimes or image names.
# ~/.aws is created (empty is fine) so hosts that authenticate purely through
# environment variables, an OIDC/web-identity file, or instance metadata still
# get a valid mount source instead of the runtime materialising a root-owned
# directory on the host. Forwarded host variables use bare \`-e NAME\`, so
# each is passed only when the calling shell actually has it set.
# \`gco dashboard start\` and \`gco dashboard serve\` serve the web dashboard from
# the container, so for those two alone its port is published on the host's
# loopback address; \`gco dashboard stop\` and the rest run beside it without
# claiming the port. The loop finds the command after gco's global options:
# --config, --region and --output (-c, -r, -o, alone or after -v as in
# \`-vo json\`) take the next word as their value, and every other word that
# starts with - is a flag or carries its own value (--output=json, -ojson).
# The container mounts \$PWD at /workspace, over the checkout the image
# installed the CLI from (Dockerfile.cli), so gco runs only from a GCO
# checkout's root (cdk.json beside app.py and the gco package): mounted from
# anywhere else, the CLI's code is hidden and gco cannot start, not even for
# --help or --version. So the function refuses first, before it starts a
# container or creates anything, and returns 1: below a checkout's root with
# gco's own message, which names the root to run from (the nearest, as a
# physical path), and elsewhere with one that says to run from a checkout's
# root. Below a root gco itself checks its arguments before it refuses, so
# \`gco nosuchcmd\` and \`gco -o xml status\` report "No such command" and
# "Invalid value" and exit 2 there; the function cannot know gco's commands
# and option values, so it refuses those too.
gco() {
    local _gco_publish="" _gco_word _gco_value="" _gco_dashboard="" _gco_here _gco_root
    if ! { [ -f "\$PWD/cdk.json" ] && [ -f "\$PWD/app.py" ] && [ -f "\$PWD/gco/__init__.py" ]; }; then
        _gco_here="\$(pwd -P)"
        _gco_root="\$_gco_here"
        while [ "\$_gco_root" != / ]; do
            _gco_root="\${_gco_root%/*}"
            _gco_root="\${_gco_root:-/}"
            if [ -f "\$_gco_root/cdk.json" ] && [ -f "\$_gco_root/app.py" ] && [ -f "\$_gco_root/gco/__init__.py" ]; then
                printf '✗ %s is inside the GCO checkout at %s; run gco from %s, where its cdk.json is.\n' "\$_gco_here" "\$_gco_root" "\$_gco_root" >&2
                return 1
            fi
        done
        printf "✗ %s is not a GCO checkout's root; the CLI container runs the CLI from the checkout it mounts, so run gco from a checkout's root.\n" "\$_gco_here" >&2
        return 1
    fi
    for _gco_word in "\$@"; do
        if [ -n "\$_gco_value" ]; then
            _gco_value=""
        elif [ -n "\$_gco_dashboard" ]; then
            case "\$_gco_word" in start|serve) _gco_publish="127.0.0.1:\${GCO_DASHBOARD_PORT:-8501}:8501" ;; esac
            break
        else
            case "\$_gco_word" in
                --config|--region|--output) _gco_value=1 ;;
                --*) ;;
                -*[cro]) case "\${_gco_word%?}" in *[!v-]*) ;; *) _gco_value=1 ;; esac ;;
                -*) ;;
                dashboard) _gco_dashboard=1 ;;
                *) break ;;
            esac
        fi
    done
    mkdir -p "\$HOME/.aws" "\$HOME/.claude" "\$HOME/.gco"
    if [ -t 0 ] && [ -t 1 ]; then
        $rt_word run --rm -it -v "\$HOME/.aws:/root/.aws:${mount_opts}" -v "\$HOME/.claude:/root/.claude" -v "\$HOME/.gco:/root/.gco" -v gco-dev-tools:/root/.npm-global -v gco-dev-opencode:/root/.local/share/opencode -e CLAUDE_CONFIG_DIR=/root/.claude ${forwarded_env}\${_gco_publish:+-p} \${_gco_publish:+"\$_gco_publish"} -v "\$PWD:/workspace" ${socket}-w /workspace $image_word gco "\$@"
    else
        $rt_word run --rm -i -v "\$HOME/.aws:/root/.aws:${mount_opts}" -v "\$HOME/.claude:/root/.claude" -v "\$HOME/.gco:/root/.gco" -v gco-dev-tools:/root/.npm-global -v gco-dev-opencode:/root/.local/share/opencode -e CLAUDE_CONFIG_DIR=/root/.claude ${forwarded_env}\${_gco_publish:+-p} \${_gco_publish:+"\$_gco_publish"} -v "\$PWD:/workspace" ${socket}-w /workspace $image_word gco "\$@"
    fi
}
$MARKER_END
EOF
}

# Number of times to try the image build, and the backoff between tries.
# The build's first act is resolving the Dockerfile.cli base image from Docker
# Hub, which is a public registry the build does not control: a single DNS or
# TCP timeout there ("failed to resolve source metadata ... i/o timeout") fails
# an otherwise healthy build. Retrying makes that transient class self-healing
# while a genuine build error still fails on the last attempt with its own
# output. Override the count to 1 to disable retries.
BUILD_ATTEMPTS="${GCO_DEV_IMAGE_BUILD_ATTEMPTS:-3}"
BUILD_RETRY_DELAY="${GCO_DEV_IMAGE_BUILD_RETRY_DELAY:-15}"

build_image() {
    local rt="$1"
    [ -f "$DOCKERFILE" ] || die "cannot build '$IMAGE': $DOCKERFILE not found."
    log "Building the '$IMAGE' image from Dockerfile.cli with $rt ..."
    log "(the first build can take a few minutes; re-runs reuse cached layers and just refresh what changed)"

    local attempt=1
    while true; do
        if "$rt" build -f "$DOCKERFILE" -t "$IMAGE" "$REPO_ROOT"; then
            break
        fi
        if [ "$attempt" -ge "$BUILD_ATTEMPTS" ]; then
            die "$rt failed to build '$IMAGE' from $DOCKERFILE."
        fi
        log "build attempt $attempt/$BUILD_ATTEMPTS failed; retrying in ${BUILD_RETRY_DELAY}s ..."
        log "(usually a transient registry/network error pulling the base image)"
        sleep "$BUILD_RETRY_DELAY"
        attempt=$((attempt + 1))
    done

    log "Image '$IMAGE' is ready."
    log ""
}

# install_block RC EMIT_BLOCK_ARGS...: write the block emit_block prints for
# the arguments into RC, in place of the one already there or after the rest
# of RC's content. The new RC is assembled in a temporary file and moved into
# place whole.
install_block() {
    local rc="$1" tmp
    shift
    tmp="$(mktemp)"
    if [ -f "$rc" ]; then
        strip_block < "$rc" > "$tmp"
        if [ -s "$tmp" ]; then printf '\n' >> "$tmp"; fi
    fi
    emit_block "$@" >> "$tmp"
    mv "$tmp" "$rc"
}

# Uninstall is pure rc-file surgery: it must work on a machine whose container
# runtime is gone or broken, so it runs before any runtime detection or build.
if [ "$UNINSTALL" -eq 1 ]; then
    rc="$(choose_rc_file)"
    remove_block "$rc"
    exit 0
fi

runtime="$(resolve_runtime || true)"
[ -n "$runtime" ] || die "no container runtime found. Install Docker, Finch, or Podman and start it, then re-run (or force one with --runtime NAME)."
require_single_line "container runtime" "$runtime"
if [ "$runtime" = "podman" ]; then
    require_single_line "XDG_RUNTIME_DIR" "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
fi

# Podman does not resolve a bare, locally-built image name: an image built with
# `podman build -t gco-dev` is stored as `localhost/gco-dev`, but `podman run
# gco-dev` treats the unqualified name as remote and searches the configured
# registries (docker.io, quay.io, ...) instead of local storage. Prefix
# `localhost/` so the emitted `podman run` finds the image you built locally.
# Names that already carry a registry/namespace (contain a `/`) are untouched,
# and docker/finch — which do resolve bare local names — keep the plain name.
image_ref="$IMAGE"
if [ "$runtime" = "podman" ]; then
    case "$IMAGE" in
        */*) : ;;
        *)   image_ref="localhost/$IMAGE" ;;
    esac
fi
require_single_line "image name" "$image_ref"

mount_suffix="$(mount_suffix_for_host)"
if [ "$AWS_WRITABLE" -eq 1 ]; then
    # Writable ~/.aws lets `aws sso login` / `aws configure` run INSIDE the
    # container and cache their tokens where the host can reuse them. Opt-in:
    # the read-only default keeps a container that runs third-party tooling
    # from rewriting the operator's credential files.
    aws_mount_opts="rw${mount_suffix}"
else
    aws_mount_opts="ro${mount_suffix}"
fi

if [ -n "$SOCKET_OVERRIDE" ]; then
    require_single_line "--socket" "$SOCKET_OVERRIDE"
    [ "$NO_SOCKET" -eq 0 ] || die "--socket and --no-socket cannot be combined"
fi

if [ "$PRINT_ONLY" -eq 1 ]; then
    # The socket check runs the CLI image, so before the first build the
    # printed function shares no socket; the install run then finds it.
    if [ "$NO_SOCKET" -eq 0 ] && ! "$runtime" image inspect "$image_ref" >/dev/null 2>&1; then
        warn "'$image_ref' is not built yet, so no runtime socket could be checked; the printed function shares none (run without --print to build the image)"
        NO_SOCKET=1
    fi
    discover_socket "$runtime" "$image_ref"
    emit_block "$runtime" "$(socket_args)" "$image_ref" "$(forwarded_env_args)" "$aws_mount_opts"
    exit 0
fi

# Build (or refresh) the CLI image before wiring up the function, so a single
# run takes a fresh clone all the way to a working `gco`. Always rebuilding also
# means a stale local image is transparently replaced. Skipped with --no-build.
if [ "$NO_BUILD" -eq 1 ]; then
    log "Skipping the image build (--no-build); assuming '$image_ref' already exists."
    log ""
else
    build_image "$runtime"
fi

discover_socket "$runtime" "$image_ref"
require_single_line "socket path" "$SOCKET_PATH"
rc="$(choose_rc_file)"
install_block "$rc" "$runtime" "$(socket_args)" "$image_ref" "$(forwarded_env_args)" "$aws_mount_opts"

log "Installed the 'gco' CLI container function."
log ""
log "  Container runtime : $runtime"
log "  Socket mount      : $(socket_desc)"
log "  CLI image         : $image_ref"
log "  Shell profile     : $rc"
log "  AWS credentials   : ~/.aws mounted $([ "$AWS_WRITABLE" -eq 1 ] && printf 'read-write' || printf 'read-only') + AWS_PROFILE/AWS_REGION/keys/session"
log "                      forwarded from your shell when set"
log "  Autopilot env     : engine/model/config controls forwarded when set"
log "  GCO env           : GCO_ENABLE_* feature flags, Mission and CLI settings"
log "                      forwarded when set (see --help)"
if [ -n "$mount_suffix" ]; then
    log "  SELinux           : enforcing host detected; bind mounts carry the ',z' shared label"
fi
log ""
if [ "$AWS_WRITABLE" -eq 0 ]; then
    log "Note: ~/.aws is mounted read-only, so an SSO/session token that expires must be"
    log "refreshed on the host ('aws sso login'); re-run with --aws-writable to allow the"
    log "container to refresh and cache it instead."
fi
if [ -n "${AWS_CONFIG_FILE:-}${AWS_SHARED_CREDENTIALS_FILE:-}${AWS_WEB_IDENTITY_TOKEN_FILE:-}" ]; then
    log ""
    log "Note: you have an AWS file-path variable set. It is forwarded, but the file is"
    log "only readable in the container when it lives under ~/.aws (the mounted path)."
    log "Copy or symlink it under ~/.aws, or add your own -v mount to the function."
fi
log ""
log "Activate it in this shell:  source \"$rc\""
log "Then try:                   gco --help"
if [ -n "$SOCKET_PATH" ]; then
    log ""
    log "Note: the function shares $runtime's Docker-compatible API socket with the"
    log "container, so build-heavy commands such as 'gco stacks deploy-all' and"
    log "'gco images build' run in the container too."
    if [ "$SOCKET_BUILDKIT" -eq 0 ]; then
        log "This daemon has no BuildKit API, so the function also sets DOCKER_BUILDKIT=0:"
        log "'docker build' then hands each build to the daemon, which stores the image"
        log "where CDK tags and pushes it from."
    fi
    if [ "$SOCKET_LABEL_OFF" -eq 1 ]; then
        log "SELinux keeps containers off the socket on this daemon's host, so the function"
        log "also passes '--security-opt label=disable'. Access to the socket already gives"
        log "the container root-equivalent control of $runtime."
    fi
else
    log ""
    if [ "$NO_SOCKET" -eq 1 ]; then
        log "Note: the function shares no runtime socket with the container, so it cannot"
        log "build images. Everyday commands (jobs, status, costs, inference, and stacks"
        log "operations that build nothing) work as-is."
        log ""
        log "Build-heavy commands ('gco stacks deploy-all', image builds) need a container"
        log "daemon at CDK synth time, so run them on the host with $runtime as the builder:"
    elif [ "$runtime" = "finch" ]; then
        log "Note: this Finch VM serves no Docker-compatible socket the container can reach"
        log "(a host socket connects to nothing across the VM boundary), so the function"
        log "omits the socket mount. Everyday commands (jobs, status, costs, inference, and"
        log "stacks operations that build nothing) work as-is."
        log ""
        log "From v1.8.0, Finch runs finch-daemon in its VM; after upgrading Finch, re-run"
        log "this script and the function mounts its socket. Until then, run build-heavy"
        log "commands ('gco stacks deploy-all', image builds) from a host install with"
        log "Finch as the builder:"
    elif [ -n "$SOCKET_TRIED" ]; then
        log "Note: no Docker-compatible API answered from inside the CLI image at"
        log "$SOCKET_TRIED, so the function omits the socket mount. Everyday"
        log "commands (jobs, status, costs, inference, and stacks operations that build"
        log "nothing) work as-is."
        log ""
        if [ "$runtime" = "podman" ]; then
            log "Start Podman's API service and re-run this script: a Podman machine runs it"
            log "while the machine is up; on Linux, 'systemctl --user enable --now podman.socket'"
            log "(rootful: 'sudo systemctl enable --now podman.socket'). Or pass --socket PATH."
        else
            log "Start the daemon, or pass --socket PATH with the path its containers see, and"
            log "re-run this script."
        fi
        log "Until then, run build-heavy commands ('gco stacks deploy-all', image builds)"
        log "from a host install with $runtime as the builder:"
    else
        log "Note: this script knows no socket of $runtime to share with the container, so"
        log "the function omits the socket mount. Everyday commands (jobs, status, costs,"
        log "inference, and stacks operations that build nothing) work as-is."
        log ""
        log "Build-heavy commands ('gco stacks deploy-all', image builds) need a container"
        log "daemon at CDK synth time, so run them on the host with $runtime as the builder:"
    fi
    log ""
    log "    CDK_DOCKER=$runtime gco stacks deploy-all -y"
    log ""
    log "Run that against a host install of the GCO CLI whose deps match the lockfile"
    log "(e.g. a project virtualenv), so the pinned aws-cdk-lib / cdk-nag are used."
fi
