# BATS Shell Script Tests

[BATS](https://github.com/bats-core/bats-core) (Bash Automated Testing System) tests for GCO's shell scripts.
These are primarily functional tests that execute real bash logic (parameter expansion, sed transforms, jq queries against cdk.json, JSON validation) rather than just checking for string presence.

## Table of Contents

- [What's Tested](#whats-tested)
- [Running Locally](#running-locally)
- [Coverage](#coverage)
  - [Measuring Coverage Locally](#measuring-coverage-locally)
  - [Shapes kcov Cannot Credit](#shapes-kcov-cannot-credit)
- [CI Integration](#ci-integration)
- [Adding New Tests](#adding-new-tests)
- [Test Design Philosophy](#test-design-philosophy)

## What's Tested

The Tests column and the total under the table are counted from the suites by
`python scripts/generate_doc_indexes.py --write bats-index`; the other columns
are written by hand.

| Test File | Script Under Test | Tests | What It Covers |
|---|---|---|---|
| `test_install_cli_container.bats` | `scripts/install-cli-container.sh` | 104 | Functional tests with PATH-shimmed container runtimes: detection precedence (docker > finch > podman via `<rt> info`), `GCO_CONTAINER_RUNTIME` / `CDK_DOCKER` / `--runtime` override precedence, the `--runtime=` / `--image=` / `--rc=` spellings producing the same block as the two-argument forms and an unknown option failing with the option named, per-runtime socket selection (docker & podman mount a socket, finch omits it), `--print` block emission (markers, TTY `-it` vs non-TTY `-i` branches, custom `--image`, no file writes), idempotent rc-file install (exactly one marked block, preserves existing content, in-place block replacement), and an end-to-end check that the emitted `gco` function forwards args and mounts the workspace, plus podman qualifying a bare image as `localhost/<name>` while leaving registry-qualified names untouched. Credential coverage: every AWS variable is forwarded by *name only* (`-e NAME`, never `-e NAME=`, so an unset host variable can't blank the container's), profile/region/static-key/session/role/web-identity variables appear on both TTY branches of every runtime, an exported `AWS_PROFILE` reaches the runtime argv, `~/.aws` is read-only by default and read-write under `--aws-writable`, and the function pre-creates `~/.aws` so env-only/OIDC/IMDS auth still has a mount source. Autopilot persistence: the npm-global, `~/.claude`, `~/.gco`, and OpenCode session-state (`gco-dev-opencode`, a named volume and never a host bind mount) mounts on every runtime and both TTY branches, and every `GCO_AUTOPILOT_*` control forwarded by name. Feature flags: the `GCO_ENABLE_*` flags, the umbrella and the Mission settings forwarded by name on every runtime and both TTY branches, and an exported `GCO_ENABLE_SWARM` reaching the runtime argv. Plus `--uninstall` (removes only the managed block, no-op success when absent, works with no container runtime installed), shell-profile selection without `--rc` (zsh to `~/.zshrc`, bash to `~/.bashrc`, any other or an empty `SHELL` to `~/.profile`, and `--uninstall` finding the same file), fish-shell handling (fails loudly, with the exact refusal, rather than writing a block fish can't parse into a file it never reads; `--uninstall` without `--rc` refuses the same way instead of reporting nothing to remove; `--rc` still forces an explicit target for install and uninstall), and the install-time notes: the podman socket description in the install summary, an SELinux-enforcing host (faked `selinuxenabled`) labels the bind mounts `,z` and says so, an `AWS_CONFIG_FILE`-style variable draws the note about files outside `~/.aws`, and a VM-backed runtime (finch) explains the missing socket mount and the `CDK_DOCKER=finch` host-side builder. Dashboard: the function publishes container port 8501 on the host's `127.0.0.1` (at `GCO_DASHBOARD_PORT`) only for `gco dashboard start` and `serve`, found after gco's global options with their values skipped, and never for any other command. Checkout root: the function starts the container only in a GCO checkout's root (cdk.json beside app.py and the gco package), a nested one and one reached through a symlink included, for every command line; anywhere else it refuses every command line, `gco --help`, `gco --version`, a bare `gco` and a mistyped command or option value included, with exit status 1 before starting a container or creating anything: below a checkout's root (in a directory with a cdk.json of its own too) with gco's own message, naming the nearest checkout's physical path past another project's cdk.json, and outside any checkout (below or beside an unrelated project's cdk.json, without the gco package, with a directory named cdk.json, in `/`) with its own; and the emitted function passes ShellCheck |
| `test_runbooks.bats` | `docs/RUNBOOKS.md` Root-State Recovery | 4 | Pins the ALB-to-listener command order with realistic `loadbalancer/app/...` and `listener/app/...` ARN fixtures; proves one matching listener succeeds and no matching listener fails closed |
| `test_aws_cli_examples.bats` | `docs/client-examples/aws_cli_examples.sh` | 24 | API region detection with fallback chain, URL trailing-slash stripping, JSON payload validation, trusted registry enforcement, [SigV4](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv.html) signing patterns — plus end-to-end runs against a faked `aws` and `curl` that record every argv: all four requests signed with `--aws-sigv4 aws:amz:<region>:execute-api` and the exported credentials, the session-token header present exactly when the credential chain returns one, the documented endpoints hit with the trailing slash stripped, region/project read from `cdk.json` unless overridden, the `us-east-2`/`gco-api-gateway` fallback when the example is copied out of the checkout (run through a symlink in an empty project), and the refusals for a stack without `ApiEndpoint` and for a missing required tool |
| `test_curl_sigv4_proxy.bats` | `docs/client-examples/curl_sigv4_proxy_example.sh` | 37 | URL host/path parsing pipeline, stack name construction, proxy lifecycle (port check, trap, kill), HTTP method coverage, Host header inclusion, auth failure testing, temp file cleanup — plus end-to-end runs against a faked `aws`, `aws-sigv4-proxy` and `curl` (which honours `-w` the way curl does): the proxy argv for execute-api in the API region, every request routed through `localhost:<port>` on the stage path with the real `Host`, the `PROXY_PORT` override, `y` deleting the job and a plain-text reply printed as-is, an unsigned request not rejected with 403 reported rather than celebrated, a failed submission stopping the walkthrough, a proxy that exits at start-up, a port already in use (faked `lsof`), a missing `ApiEndpoint`, the copied-out-of-checkout fallback, and a missing required tool — and the proxy stopped by the trap on every exit path |
| `test_ensure_identity_home.bats` | `gco/stacks/assets/pcs/ensure-identity-home.sh` | 19 | Static checks (`bash -n`, shellcheck), then the PCS node lifecycle action against a temporary home base: a missing home is created with the requested uid/gid owner and mode, an existing home keeps its contents and only has ownership and mode asserted, the home base defaults to `/home`, `--dir` naming a directory other than the user name (and validated like it), every refusal path (missing required flags print usage, unknown argument, invalid user name, non-numeric ids, invalid mode, an unmounted home base refused before anything is created), and `--create-user` against passwd/group fixtures (no lookup without the flag; the group and user created before the home with the shell and GECOS given or defaulted; an existing group reused; a matching user left alone; a uid owned by another user, a name with another uid and a group name with another gid refused; a relative shell and a GECOS with a colon refused) |
| `test_hyperpod_on_create.bats` | `gco/stacks/assets/hyperpod/on_create.sh` | 4 | Static checks (`bash -n`, shellcheck), then the HyperPod OnCreate lifecycle script against fake `tee` and `hostname`: a run exits 0 and prints the five-line record (timestamped start, hostname, instance group, the EKS no-bootstrap note, timestamped done); the record is appended (`tee -a`) to `/var/log/gco-hyperpod-on-create.log` and matches stdout line for line; an unset `SAGEMAKER_INSTANCE_GROUP_NAME` is logged as `unknown` |

Total: **192 tests** across 6 files.

## Running Locally

```bash
# Install BATS (pick one)
brew install bats-core       # via Homebrew (macOS)
apt install bats             # via apt (Debian/Ubuntu)

# Run all BATS tests
bats tests/BATS/

# Run a single test file
bats tests/BATS/test_install_cli_container.bats

# TAP output (verbose, shows each test name)
bats tests/BATS/ --tap
```

## Coverage

Every tracked `*.sh` outside `tests/` is held to 100% line coverage, the floor the Python and Node.js code meet.
`unit:bats:shell` runs the suites under [kcov](https://github.com/SimonKagstrom/kcov) (Ubuntu's `kcov` package) through [`.github/scripts/bash_coverage.py`](../../.github/scripts/bash_coverage.py), which fails the job when a line kcov counts never ran, or a script is missing from kcov's report.
There is no exclusion list and no exclusion marker, so a new script lands with a suite that runs every line of it.
Every `main` run publishes the report at [`/bash-coverage/`](https://aws-solutions-library-samples.github.io/global-capacity-orchestrator-on-aws/bash-coverage/), and the README's Bash badge reads its summary.

### Measuring Coverage Locally

Run the two commands CI runs, on Linux: kcov on macOS hangs under bats.
From a clone's root, in an Ubuntu 26.04 container:

```bash
docker run --rm -v "$PWD:/src" -w /src ubuntu:26.04 bash -c '
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq && apt-get install -y -qq bats kcov jq python3 curl git >/dev/null
  git config --global --add safe.directory /src
  python3 .github/scripts/bash_coverage.py run coverage -- bats tests/BATS/ &&
  python3 .github/scripts/bash_coverage.py check coverage --report coverage/report'
```

`podman` and `finch` take the same arguments as `docker`.
`check` prints each script's lines and the ones that never ran, and `coverage/report/index.html` is kcov's report.
The script lists the scripts with `git ls-files`, which needs the `.git` directory in the container: in a `git worktree`, whose `.git` is a file naming the main checkout, mount the main checkout's `.git` at its own path too.

### Shapes kcov Cannot Credit

kcov counts the lines of each script from its text and credits the lines Bash's `set -x` trace reports, so a few shapes read as never run although they ran.
The scripts are written around them:

- **A statement over several lines.** kcov counts each line of a multi-line array, `$(...)` assignment or quoted string (an awk program, a long message), and Bash reports the statement on one of them.
  Keep such a statement on one line, add array elements with one `+=` per line, or put the text in a here-document, whose body kcov does not count (as `forwarded_env_vars` in `scripts/install-cli-container.sh` does).
- **A traced word holding a line break and an apostrophe.** Bash traces it as `$'...\'...'`, and kcov's reader skips the trace lines after it.
  Pass such text through a file or a pipe rather than a variable or an argument: the installer writes its rc block straight into the file and prints the fish refusal from a here-document.
- **A copy or a sourced script.** kcov traces only a bash process running a tracked script itself, so a suite runs `bash "$REPO_ROOT/scripts/x.sh"`, not a copy under `$BATS_TEST_TMPDIR`, and does not `source` it.

## CI Integration

BATS tests run on every push and PR in the `unit:bats:shell` job in `.github/workflows/unit-tests.yml`, which runs every suite in this directory under kcov and then holds the scripts at 100% (see [Coverage](#coverage)); `gate:unit-tests`, the check branch protection requires, needs it to pass.
The suites are behavior tests: each runs its script against faked tools and checks what the script does.
Their focused ShellCheck assertions are optional local checks and skip when `shellcheck` is absent.
The authoritative pinned gate is `lint:shellcheck:shell` in `.github/workflows/lint.yml`; it runs ShellCheck 0.11.0 at `style` severity with external sources enabled over every tracked `*.sh` path using NUL-safe Git-index discovery.

## Adding New Tests

1. Create a new `.bats` file in this directory (e.g., `test_my_script.bats`)
2. Prefer functional tests — run bash logic, parse real files, validate output
3. Use `command -v tool &>/dev/null || skip "tool not installed"` for optional dependencies
4. Use `run bash -c '...'` for portable inline evaluation (avoids subshell variable issues)
5. The CI job auto-discovers all `.bats` files in this directory
6. Run the script under test in place (`SCRIPT="$REPO_ROOT/scripts/my_script.sh"`, then `run bash "$SCRIPT"`), so kcov credits its lines, and reach every line of it (see [Coverage](#coverage))
7. Add a row for the file to the [What's Tested](#whats-tested) table, then run `python scripts/generate_doc_indexes.py --write bats-index` to fill in its count and the total (`tests/test_docs_coverage.py` fails while they are stale)

## Test Design Philosophy

These tests prioritize functional correctness over string matching:

- **Parameter expansion**: Tests actually evaluate `${VAR:-default}` and `${VAR:+override}` patterns to verify defaults and overrides work
- **sed/awk transforms**: Tests run the real sed and cut commands from the scripts against sample input (e.g., the API endpoint's host and stage parsing)
- **jq queries**: Tests execute the actual jq expressions against the real `cdk.json` to verify feature detection
- **JSON validation**: Tests pipe payloads through `jq -e` to verify structure, not just syntax
- **Portability**: All tests use `bash -c` for inline evaluation, avoid GNU-only flags (like `head -n -1`), and skip gracefully when optional tools are missing
