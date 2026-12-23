# Troubleshooting Guide

Common issues and their solutions.

## Table of Contents

- [Installation Issues](#installation-issues)
  - [`pip install` fails with dependency conflicts](#pip-install-fails-with-dependency-conflicts)
  - [`gco: command not found`](#gco-command-not-found)
  - [`gco` Refuses to Run Below the Checkout's Root](#gco-refuses-to-run-below-the-checkouts-root)
  - [CLI Container Ignores an Exported `GCO_ENABLE_*` Flag](#cli-container-ignores-an-exported-gco_enable_-flag)
  - [CLI Container: `No module named 'gco_mcp'` from `gco mission` or `gco swarm`](#cli-container-no-module-named-gco_mcp-from-gco-mission-or-gco-swarm)
- [Deployment Issues](#deployment-issues)
  - [Stack Creation Fails](#stack-creation-fails)
  - [EKS Cluster Creation Is Denied Its KMS Key](#eks-cluster-creation-is-denied-its-kms-key)
  - [Deploy Fails on Image Mirror or linux/amd64 Asset Build (Apple Silicon)](#deploy-fails-on-image-mirror-or-linuxamd64-asset-build-apple-silicon)
  - [CLI Container Shares No Runtime Socket](#cli-container-shares-no-runtime-socket)
  - [Image Builds Run Out of Space or Memory in the Finch VM](#image-builds-run-out-of-space-or-memory-in-the-finch-vm)
  - [Deploy Refuses Owner-Only Sources (Restrictive umask)](#deploy-refuses-owner-only-sources-restrictive-umask)
  - [Deploy Asks for a Different npm (Inference Streaming Lambda)](#deploy-asks-for-a-different-npm-inference-streaming-lambda)
  - [CDK CLI Not Compatible with the CDK Library](#cdk-cli-not-compatible-with-the-cdk-library)
  - [Stack Stuck in REVIEW_IN_PROGRESS](#stack-stuck-in-review_in_progress)
  - [Stack Stuck in DELETE_FAILED](#stack-stuck-in-delete_failed)
  - [Lambda or State-Machine Custom Resource Timeout](#lambda-or-state-machine-custom-resource-timeout)
- [kubectl Access Issues](#kubectl-access-issues)
  - [Unauthorized Error](#unauthorized-error)
  - [No cluster found Error](#no-cluster-found-error)
  - [kubectl Commands Hang](#kubectl-commands-hang)
- [Pod Issues](#pod-issues)
  - [Pods Stuck in Pending](#pods-stuck-in-pending)
  - [Pods Stuck in ContainerCreating](#pods-stuck-in-containercreating)
  - [Pods CrashLoopBackOff](#pods-crashloopbackoff)
  - [Job Fails After Its Pod Was Preempted](#job-fails-after-its-pod-was-preempted)
  - [A Failed Job's Pods Are Gone](#a-failed-jobs-pods-are-gone)
  - [Service Account Issues](#service-account-issues)
- [Quota Issues](#quota-issues)
  - [GPU Pods Stay Pending on an Instance Quota](#gpu-pods-stay-pending-on-an-instance-quota)
  - [Every Bedrock Call to a Model Is Throttled](#every-bedrock-call-to-a-model-is-throttled)
- [Inference Issues](#inference-issues)
  - [Invoke Says the Model Does Not Exist](#invoke-says-the-model-does-not-exist)
  - [vLLM Fails to Infer Device Type on a GPU Node](#vllm-fails-to-infer-device-type-on-a-gpu-node)
  - [Invoke Returns an HTML 504 Gateway Time-out](#invoke-returns-an-html-504-gateway-time-out)
- [Lambda Issues](#lambda-issues)
  - [Lambda Timeout](#lambda-timeout)
  - [Lambda 401 Unauthorized](#lambda-401-unauthorized)
  - [Lambda Out of Memory](#lambda-out-of-memory)
- [Networking Issues](#networking-issues)
  - [Pods Can't Reach Internet](#pods-cant-reach-internet)
  - [Can't Access Services](#cant-access-services)
  - [In-cluster TLS Errors](#in-cluster-tls-errors)
  - [API Gateway Timeout After Deployment](#api-gateway-timeout-after-deployment)
  - [A gco-system Rollout Waits on Its Readiness Gate](#a-gco-system-rollout-waits-on-its-readiness-gate)
  - [ALB Not Routing Traffic](#alb-not-routing-traffic)
- [Performance Issues](#performance-issues)
  - [Slow Pod Startup](#slow-pod-startup)
  - [High CPU/Memory Usage](#high-cpumemory-usage)
  - [Slow API Responses](#slow-api-responses)
- [Storage Issues](#storage-issues)
  - [PVC Not Found](#pvc-not-found)
  - [EFS Mount Failures](#efs-mount-failures)
  - [FSx for Lustre Issues](#fsx-for-lustre-issues)
- [Getting Help](#getting-help)

## Installation Issues

### `pip install` fails with dependency conflicts

**Symptom**: `pip install -e .` (or `pip install -e ".[dev]"`) fails with one of:

- `ERROR: ResolutionImpossible: ...`
- `The conflict is caused by: ... requires X, but you'll have Y which is incompatible.`
- `Cannot install -e . because these package versions have conflicting dependencies.`

**Cause**: GCO pins exact versions of many Python packages (CDK, AWS SDKs, FastAPI, mypy, Ruff, pre-commit, etc.) so CI builds are reproducible.
When you install on top of an existing Python environment that already has any of those packages at different versions, pip's resolver gives up.

**Recommended fix — use the CLI container.** It ships every dependency at the exact version CI uses, so the resolver never has to do any work:

```bash
docker build -f Dockerfile.cli -t gco-dev .
docker run -it --rm \
  -v ~/.aws:/root/.aws:ro \
  -v $(pwd):/workspace \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -w /workspace \
  gco-dev
```

The container has the `gco` CLI, AWS CLI, kubectl, CDK, and Node.js pre-installed. See [QUICKSTART.md](../QUICKSTART.md#step-1-clone-and-build-the-cli-container) for the full setup.

**If you really need a host install:**

1. Use a brand-new virtual environment — don't reuse one that already has CDK / boto3 / FastAPI installed at different versions.

   ```bash
   python3 -m venv .venv-fresh
   source .venv-fresh/bin/activate
   pip install -e ".[dev]"
   ```

2. Or use `pipx` to give the CLI its own isolated env:

   ```bash
   brew install pipx && pipx ensurepath
   pipx install -e .
   ```

3. Confirm Python ≥ 3.14 (`python3 --version`) — the codebase uses 3.14+ syntax.

Don't loosen the pins in `pyproject.toml` or `requirements-lock.txt` to make local install work — CI's lockfile-staleness check will reject the change.

### `gco: command not found`

**Symptom**: After installing, `gco` isn't on your `PATH`.

**Cause**: Either pip installed it into a venv that isn't currently active, or pipx's bin directory isn't on your `PATH`.

**Solution**:

```bash
# pipx users — make sure the bin dir is on PATH
pipx ensurepath
exec $SHELL  # reload your shell

# venv users — activate the env first
source .venv/bin/activate
which gco
```

If you're using the CLI container, the CLI is always available — just exec into the container shell from the README and call `gco` directly.

### `gco` Refuses to Run Below the Checkout's Root

**Symptom**: Every `gco` command exits 1 with a line like:

```text
✗ /home/me/gco/docs is inside the GCO checkout at /home/me/gco; run gco from /home/me/gco, where its cdk.json is.
```

**Cause**: `gco` reads the `cdk.json` in its working directory, and this directory is below a GCO checkout's root (where `cdk.json` sits beside `app.py` and the `gco/` package) and has no `cdk.json` of its own.
There the CLI would read no `cdk.json` and use the default project name and Regions, while the deployment is described in the checkout's root, so every command refuses before doing any work.
The CLI container `gco` function refuses there too, before it starts the container and for help as well: the container runs the CLI from the directory it mounts, so the function runs only from a checkout's root.
Up to v9.4.0, the stack and config-editing commands used the root's `cdk.json` from there and the rest of the CLI used the defaults.

**Solution**: Change to the directory the message names and run the command again:

```bash
cd /home/me/gco
gco stacks deploy-all -y
```

A script that ran `gco` from a subdirectory needs the same `cd`, and paths it passes to `gco` are then relative to the checkout's root.
Help answers anywhere in an installed `gco`: `gco --help`, `gco --version` and a command's `--help` before any `--` (`gco stacks deploy --help`).
Outside any checkout `gco` runs with the defaults, or with the working directory's own `cdk.json`.
Up to v9.4.0 the stack and config-editing commands there walked up to the nearest parent directory's `cdk.json` when the working directory had none, such as another project's.
The CLI container function answers nothing outside a checkout's root; outside any checkout it prints `✗ <dir> is not a GCO checkout's root; the CLI container runs the CLI from the checkout it mounts, so run gco from a checkout's root.`, so change to your checkout's root there too.
See [CLI.md → Where to run gco](CLI.md#where-to-run-gco).

### CLI Container Ignores an Exported `GCO_ENABLE_*` Flag

**Symptom**: `gco` is the CLI container shell function from `scripts/install-cli-container.sh`, the flag is set in your shell, and the command still refuses:

```text
$ export GCO_ENABLE_SWARM=true
$ gco swarm scaffold-plan --directive "Find documentation about inference endpoints." --tool-allowlist find_docs --no-sampling
✗ Swarm tools are gated. Set GCO_ENABLE_SWARM=true (or GCO_ENABLE_ALL_TOOLS=true) to enable.
$ echo $GCO_ENABLE_SWARM
true
```

`gco mission ...` fails the same way with `Mission tools are gated`, and `GCO_ENABLE_ALL_TOOLS=true` makes no difference either.

**Cause**: The function runs the CLI in a container, and a container sees only the host variables the function passes with `-e NAME`.
Up to v9.6.0 that list held the AWS credential and Region variables, the autopilot controls and `GCO_DASHBOARD_PORT`; every `GCO_ENABLE_*` feature flag was dropped on the way in, so the CLI inside the container saw it unset.
Since v9.6.1 the list also holds every feature flag (`GCO_ENABLE_MISSION`, `GCO_ENABLE_SWARM`, `GCO_ENABLE_ALL_TOOLS`, ...), the Mission settings (`GCO_MISSION_STATE_BACKEND`, `GCO_MISSION_BEDROCK_MODEL_ID`, `GCO_MISSION_BEDROCK_REGION`), the CLI settings listed under [Environment Variables](CLI.md#environment-variables) and the secrets the docs pass through the environment.
The list is baked into the function when the script runs, so a `git pull` alone does not update an installed function.

**Solution**: Re-run the script from the checkout's root on the host and reload your shell profile:

```bash
./scripts/install-cli-container.sh
source ~/.zshrc        # or the profile the script names
gco swarm scaffold-plan --directive "Find documentation about inference endpoints." --tool-allowlist find_docs --no-sampling
```

On a release before v9.6.1, set the flag on the container's side of the boundary instead: run `./scripts/setup-dev-alias.sh --print`, copy the emitted function into your profile with `-e GCO_ENABLE_SWARM` added after the `-e CLAUDE_CONFIG_DIR=/root/.claude` argument on both `run` lines, or run the command from a host `pip install -e .` of the checkout, where the shell's variables apply directly.
Variables that name host paths (`GCO_CACHE_DIR`, `GCO_AUTOPILOT_PLUGIN_DIRS`, `GCO_STORAGE_LOCAL_ROOT`, `GCO_METRICS_LOCAL_ROOT`, `GCO_RUNAI_CA_FILE`) are still not forwarded, because the path would not exist in the container.

### CLI Container: `No module named 'gco_mcp'` from `gco mission` or `gco swarm`

**Symptom**: `gco` is the CLI container shell function, the feature flag reaches the container, and every `gco mission` or `gco swarm` subcommand ends in a traceback:

```text
  File "/workspace/cli/commands/mission_cmd.py", line 100, in configure_mission_deployment
    from gco_mcp.mission import deployment
ModuleNotFoundError: No module named 'gco_mcp'
```

Rebuilding the image, even after deleting it, changes nothing. The same commands work from a host `pip install -e .` of the checkout.

**Cause**: `Dockerfile.cli` installs the CLI with `pip install -e .`, and the editable install setuptools produces maps only the packages present in the build context at build time; at run time the function mounts your checkout at `/workspace`, but the mapping is already fixed.
The root `.dockerignore` allowlists what the build context holds, and from v9.5.0 (when `gco mission` began importing `gco_mcp.mission` as a package) to v9.6.1 it allowlisted `gco/` and `cli/` but not `gco_mcp/`.
The CLI itself resolves (`/workspace/cli/...` in the traceback) while `gco_mcp` does not, which is the signature of this cause.
Since v9.6.2 the allowlist holds every package `pyproject.toml` declares, a test keeps the two lists together, and the CLI container CI job runs a Mission and a Swarm command.

**Solution**: Pull v9.6.2 or later and rebuild the image from the checkout's root on the host:

```bash
git pull
./scripts/install-cli-container.sh
source ~/.zshrc        # or the profile the script names
GCO_ENABLE_SWARM=true gco swarm scaffold-plan --directive "Find documentation about inference endpoints." --tool-allowlist find_docs --no-sampling
```

On v9.5.0 through v9.6.1, put the mounted checkout on the container's module path instead: add `-e PYTHONPATH=/workspace` after the `-e CLAUDE_CONFIG_DIR=/root/.claude` argument on both `run` lines of the installed `gco` function (or add `!gco_mcp/` to `.dockerignore` and rebuild).
A host install of the checkout (`pip install -e .` in a virtual environment) is unaffected, because its build context is the whole checkout.

## Deployment Issues

### Stack Creation Fails

**Symptom**: `cdk deploy` fails with CloudFormation errors

**Common Causes**:

1. **CDK not bootstrapped**

   This should resolve automatically — `deploy` and `deploy-all` auto-detect un-bootstrapped regions and bootstrap them. If auto-bootstrap fails:

   ```bash
   # Manual bootstrap
   gco stacks bootstrap -r REGION
   ```

2. **Insufficient IAM permissions**

   ```bash
   # Check your permissions
   aws sts get-caller-identity
   aws iam get-user --user-name YOUR-USER
   
   # You need permissions for: EKS, EC2, IAM, CloudFormation, Lambda, ECR
   ```

3. **Resource limits exceeded**

   ```bash
   # Check service quotas
   aws service-quotas list-service-quotas \
     --service-code eks \
     --query 'Quotas[?QuotaName==`Clusters`]'
   ```

4. **Docker/[Finch](https://runfinch.com/) not running**

   ```bash
   # Start Finch
   finch vm start
   
   # Or start Docker
   docker info
   ```

**Solution Steps**:

```bash
# 1. Check CloudFormation events
aws cloudformation describe-stack-events \
  --stack-name gco-REGION \
  --region REGION \
  --max-items 20

# 2. Check specific failed resource
aws cloudformation describe-stack-resources \
  --stack-name gco-REGION \
  --region REGION \
  --query 'StackResources[?ResourceStatus==`CREATE_FAILED`]'

# 3. Fix the cause, then deploy again. The deploy deletes a stack left in
#    ROLLBACK_COMPLETE, with the log groups its functions and cluster left, and
#    recreates it; stacks that deployed are not recreated. Read the failed
#    attempt's logs before this step.
gco stacks deploy-all -y
```

### EKS Cluster Creation Is Denied Its KMS Key

**Symptom**: A regional stack rolls back a few minutes into its creation, and the resource that failed is the EKS cluster:

```text
GCOEksCluster... (AWS::EKS::Cluster): CREATE_FAILED
  Resource handler returned message: "Access denied to KMS key <key ARN> due to explicit deny policy or revoked grant. ..."
```

**Cause**: The regional stack creates a KMS key for the cluster's Kubernetes Secrets, and EKS creates a grant on that key as it creates the cluster.
A new grant can take a moment to take effect throughout KMS ([grants are eventually consistent](https://docs.aws.amazon.com/kms/latest/developerguide/grants.html)), and on rare occasions EKS uses the grant before it has.
The key policy is not at fault.
The deploy prints this as the likely cause under the CloudFormation failure details.

**Solution**: Deploy again.
The deploy deletes the rolled-back stack, with the log groups its functions left, and recreates it; the stacks that deployed are not recreated.

```bash
gco stacks deploy-all -y
```

The rolled-back stack keeps its key, as every regional stack does; [schedule the key's deletion](CLI.md#the-eks-secrets-key-a-regional-stack-retains).
If the same error returns on the second attempt, the denial is real: look for a service control policy or a permissions boundary that denies KMS to EKS.

### Deploy Fails on Image Mirror or `linux/amd64` Asset Build (Apple Silicon)

**Symptom**: `gco stacks deploy-all` aborts with one of:

- `No multi-arch image-copy method available. Need one of: 'docker buildx' ... 'docker pull --all-platforms' ... or skopeo on PATH.`
- `failed to ... build ... --platform linux/amd64 ... image ... does not provide the specified platform (linux/amd64)`

**Cause**: The deploy needs a multi-arch image-copy tool for two steps — the [Volcano](https://volcano.sh/) ECR image mirror (`docker buildx imagetools create`) and the cross-architecture build of the `linux/amd64` Lambda/service asset images.
On an arm64 host (Apple Silicon) the legacy Docker builder cannot satisfy either.
This happens when the deploy runs from an environment without Docker Buildx (Finch/nerdctl or [skopeo](https://github.com/podman-container-tools/skopeo) also work).

**Solution**: Run the deploy from the [CLI container](../QUICKSTART.md#step-1-clone-and-build-the-cli-container), which ships Docker Buildx for exactly this.
If you built the image before Buildx was added, rebuild it:

```bash
docker build -f Dockerfile.cli -t gco-dev .
docker run --rm gco-dev docker buildx version   # confirm Buildx is present
```

If you deploy from your host instead, ensure one of `docker buildx`, Finch (`docker pull --all-platforms`), or `skopeo` is on `PATH`.

### CLI Container Shares No Runtime Socket

**Symptom**: `./scripts/install-cli-container.sh` prints `Socket mount : none (...)`,
and `gco stacks deploy-all` in the CLI container stops with `No container
runtime is reachable from the CLI container`.

**Cause**: The setup script shares a socket only after a Docker CLI in the CLI
image has reached a daemon through it. The reason in parentheses says what it
found: no answering API at the paths it tried, a Finch VM without finch-daemon,
`--no-socket`, or a runtime it has no socket path for.

**Solution**: Make the daemon answer and run the setup script again:

- **Docker**: start Docker Desktop, Colima or OrbStack, or `dockerd`. For a
  daemon on its own socket, set `DOCKER_HOST` or select its Docker context
  first, or pass `--socket PATH`.
- **Podman**: start the machine (`podman machine start`), which runs the API
  service. On Linux, start the service with
  `systemctl --user enable --now podman.socket` (rootful:
  `sudo systemctl enable --now podman.socket`).
- **Finch**: upgrade to v1.8.0 or later, which runs finch-daemon in its VM.
- **Other runtimes** (containerd with nerdctl, Rancher Desktop in containerd
  mode): they serve no Docker API, so run build-heavy commands from a
  [host install](../QUICKSTART.md#installing-on-your-host-instead-advanced) with
  `CDK_DOCKER=<runtime>`.

`--socket PATH` takes the path as the runtime's containers see it, which for a
VM-based runtime is a path inside its VM.

### Image Builds Run Out of Space or Memory in the Finch VM

**Symptom**: under [Finch](https://runfinch.com/), an asset image build in
`gco stacks deploy-all` (or in a `gco release validate` deploy) fails with
`no space left on device`, or it is killed or slows to a crawl while macOS swaps.

**Cause**: Finch builds inside a Lima VM. The images and the BuildKit build cache
live on the VM's data disk, a sparse file under `~/.finch/.disks/` whose size
`datadisk` in `~/.finch/finch.yaml` sets. That disk can fill while the home volume
still has space, and removing images inside the VM does not shrink the file until
the guest trims it. The VM also keeps the `memory` the same file sets for as long
as it runs.

**Solution**:

```bash
# How full the VM's data disk is
LIMA_HOME=/Applications/Finch/lima/data /Applications/Finch/lima/bin/limactl shell finch df -h /mnt/lima-finch

# Remove dangling images and the unused build cache (the next build rebuilds its layers)
finch image prune -f
finch builder prune -a -f

# Hand the freed blocks back to macOS; until then the file keeps its size
LIMA_HOME=/Applications/Finch/lima/data /Applications/Finch/lima/bin/limactl shell finch sudo fstrim -av
```

The paths are the Finch macOS installer's. `gco release validate` removes the CDK
asset images each `deploy` publishes and prunes dangling layers, but leaves the
build cache. For more build memory or CPUs, change `memory` or `cpus` in
`~/.finch/finch.yaml`, then run `finch vm stop` and `finch vm start`. Leave the
host enough memory for the CLI and CDK synthesis, and stop the VM with
`finch vm stop` when nothing is building.

### Deploy Refuses Owner-Only Sources (Restrictive umask)

**Symptom**: `gco stacks deploy` or `deploy-all` stops before synthesis with `N deployable path(s) in the checkout are not readable by every user: ...`.
`gco upgrade` stops with the same message after its checkout and before its teardown, and adds `No stack was changed`.

**Cause**: The checkout, or files added to it, was created under a restrictive umask such as `077`.
CDK zips the plain Lambda directories and builds the service images from the checkout exactly as it is on disk.
The Lambda runtime reads function code as an unprivileged user, and the service images run as non-root users, so owner-only files deploy cleanly and then fail at run time.
CDK's asset hash ignores file modes, so an owner-only zip would also stay in the bootstrap bucket for every later deploy of the same content.

**Solution**: From the repository root, make the deployable sources readable and deploy again:

```bash
chmod -R a+rX lambda gco service_images pyproject.toml requirements-lock.txt
```

Cloning under `umask 022` avoids it.
The builds the CLI makes itself (`lambda/*-build`) get git's modes (`0644`, or `0755` for directories and executables) whatever the umask, and a build an older CLI published owner-only is rebuilt on the next deploy.

The umask of the shell you deploy from does not matter.
CDK copies every asset into `cdk.out` before packaging it, creates the copy's directories under its own umask, and reuses the copy for every later deploy of the same content.
`app.py` therefore gives every copy it publishes git's modes as soon as synthesis finishes, whether `gco` or a `cdk` command you ran directly started it, and also corrects a copy an older release left owner-only.
Before this, a deploy from a shell running `umask 077` failed in the service image builds with `distroless runtime smoke FAILED` and `ModuleNotFoundError` for the image's own entry module (for example `gco.services.health_api`), even from a readable checkout.

A deploy made by an older CLI may already have uploaded owner-only code; its functions fail with `Permission denied` or `Unable to import module`.
Because the asset hash ignores modes, the next deploy reuses that object.
Find the asset's `objectKey` in `cdk.out/<stack>.assets.json`, delete that object from the Region's `cdk-*-assets-*` bootstrap bucket, and deploy again so CDK uploads a readable copy.

A container image an older CLI pushed from owner-only files, such as the TLS certificate manager's or the Helm installer's, is reused the same way.
Find its `imageTag` under `dockerImages` in the same file, delete that tag from the Region's `cdk-*-container-assets-*` repository, and remove the local image `cdkasset-<imageTag>` (for example `docker image rm cdkasset-<imageTag>`, or the same with `finch` or `podman`) before you deploy again.
Deleting only the repository tag is not enough: CDK pushes a local `cdkasset-` image that is already there instead of building a new one.

### Deploy Asks for a Different npm (Inference Streaming Lambda)

**Symptom**: `gco stacks deploy`, `deploy-all`, `synth` or `gco upgrade` stops with `npm X is required to package the inference streaming Lambda; found Y`, typically right after a `git pull` or a release upgrade.

**Cause**: The streaming Lambda's `package.json` pins an exact npm in its `packageManager` field, and the CLI packages the Lambda only with that version.
Packaging runs before the first CloudFormation call, so no stack has changed.
When `gco` is the CLI container shell function from `scripts/install-cli-container.sh`, the npm it checks belongs to the `gco-dev` image, not to your host: `git pull` updates the checkout but not the image, and installing npm on the host never reaches the container.
The message tells you which case you are in.

**Solution**: In the CLI container, rebuild the image from the repository root on the host, then rerun the command:

```bash
./scripts/install-cli-container.sh      # rebuilds gco-dev from the checkout's Dockerfile.cli
docker run --rm gco-dev npm --version   # prints the pinned version
```

With Finch, run the same check with `finch` in place of `docker`. Podman stores the image as `localhost/gco-dev`, so run `podman run --rm localhost/gco-dev npm --version`.

The rebuild also brings the Python dependencies, CDK CLI and kubectl up to what the checkout expects.
If the image reports the right version but the error persists, an npm installed into the `gco-dev-tools` volume, which comes first on the container's `PATH`, is shadowing it.
`docker volume rm gco-dev-tools` (or the same with `finch` or `podman`) clears it, and `gco autopilot` reinstalls its engines on next use.

On a host install, install the pinned version with `npm install --global npm@X`.

### CDK CLI Not Compatible with the CDK Library

**Symptom**: `gco stacks deploy`, `deploy-all`, `destroy`, `destroy-all`, `synth`, `diff` or `gco upgrade` stops with `This CDK CLI is not compatible with the CDK library used by your application. Please upgrade the CLI to the latest version.`, followed by `(Cloud assembly schema version mismatch: Maximum schema version supported is X, but found Y. ...)`.
It typically follows a `git pull` or `pip install` that brought a newer `aws-cdk-lib`.
`gco` adds a `Likely cause:` line that names the `cdk` it ran, that CLI's version and the version the library needs.

**Cause**: The CDK library (`aws-cdk-lib`, pinned in `pyproject.toml`) writes a cloud assembly that only a CDK CLI of at least a given version can read, and the two are released separately.
`gco` runs `node_modules/.bin/cdk` at the repository root when `npm ci` has installed it, which is the version `package-lock.json` pins in step with the library, and the first `cdk` on `PATH` otherwise.
A `node_modules` from before the pull, or an older global `cdk`, cannot read the new assembly.
The CLI reads the assembly before it calls CloudFormation, so no stack has changed.

**Solution**: From the repository root, install the pinned CLI and rerun the command:

```bash
npm ci --ignore-scripts --no-audit --no-fund
node_modules/.bin/cdk --version   # prints the version package.json pins
```

To keep using a global CLI instead, upgrade it to at least the version the message names with `npm install --global aws-cdk@<version>`.
In the CLI container, the CLI comes from the `gco-dev` image unless the checkout has its own `node_modules`; run `./scripts/install-cli-container.sh` on the host to rebuild the image with the CLI its `Dockerfile.cli` pins.

### Stack Stuck in REVIEW_IN_PROGRESS

**Symptom**: Deploy fails with `ResourceExistenceCheck` or stack shows `REVIEW_IN_PROGRESS`

This happens when a CloudFormation changeset fails early validation — typically because resources from a previous deployment still exist (e.g., log groups with retention policies that survived a stack delete).

**Solution**: GCO auto-detects and cleans up stuck stacks on the next deploy. If you need to fix it manually:

```bash
aws cloudformation delete-stack --stack-name gco-monitoring --region REGION
aws cloudformation wait stack-delete-complete --stack-name gco-monitoring --region REGION
gco stacks deploy gco-monitoring -y
```

### Stack Stuck in DELETE_FAILED

**Symptom**: Stack won't delete, stuck in DELETE_FAILED state

**Solution**:

```bash
# Option 1: Retain problematic resource
aws cloudformation delete-stack \
  --stack-name gco-REGION \
  --region REGION \
  --retain-resources RESOURCE-LOGICAL-ID

# Option 2: Force delete via Console
# Go to CloudFormation Console → Stack → Delete → Skip failing resources
```

### Lambda or State-Machine Custom Resource Timeout

**Symptom**: A stack reports that a custom resource did not stabilize or a Helm chart task timed out.

**Causes**:

- A Helm chart task ran out of time on every attempt, or the whole convergence ran out of its 2-hour
  state-machine budget. Each chart is one Helm installer invocation: Helm's own `--timeout` (the
  chart's `wait_timeout`, 10 minutes by default) inside a 13-minute process cap
  (`HELM_CMD_TIMEOUT_SECONDS`, 780) and the 15-minute Lambda limit, and the state machine retries
  a failed chart up to four times
- VPC networking or DNS prevented a Lambda from reaching EKS/AWS APIs
- EKS authentication or access-entry failures
- A Kubernetes resource never became ready

**Solution**:

```bash
# 1. Identify the failing logical/physical resource from stack events
aws cloudformation describe-stack-events \
  --stack-name gco-REGION --region REGION --max-items 30

# 2. List generated Lambda/log-group/state-machine names (names are not fixed)
aws cloudformation list-stack-resources \
  --stack-name gco-REGION --region REGION \
  --query "StackResourceSummaries[?ResourceType=='AWS::Lambda::Function' || ResourceType=='AWS::Logs::LogGroup' || ResourceType=='AWS::StepFunctions::StateMachine'].{Type:ResourceType,Logical:LogicalResourceId,Physical:PhysicalResourceId}"

# 3. Tail the exact log group selected from the output above
aws logs tail <LOG_GROUP_NAME> --region REGION --since 30m

# 4. Verify cluster reachability and the Lambda access entry
aws eks describe-cluster \
  --name gco-REGION --region REGION --query 'cluster.{Status:status,Endpoint:endpoint}'
aws eks list-access-entries --cluster-name gco-REGION --region REGION
```

Fix the failing chart, manifest, networking, or access entry and redeploy. Do not increase a timeout until the stack events and exact generated log group identify a genuinely long operation.

## kubectl Access Issues

### "Unauthorized" Error

**Symptom**: `kubectl get nodes` returns "Unauthorized"

**Cause**: Your IAM principal not added to cluster access entries

**Solution**: let the CLI do it. `gco stacks access` updates your kubeconfig,
creates the access entry for the principal you are running as, and associates
the cluster-admin policy in one step; `gco cluster doctor` tells you whether
reachability or authentication is the part that is actually missing:

```bash
gco stacks access -r REGION
gco cluster doctor --region REGION
```

The equivalent by hand, if you cannot run the CLI where the credentials live:

```bash
# 1. Get your IAM principal ARN
PRINCIPAL_ARN=$(aws sts get-caller-identity --query Arn --output text)
echo "Your ARN: $PRINCIPAL_ARN"

# 2. If using assumed role, get the role ARN
# Extract role name from assumed-role ARN
ROLE_NAME=$(echo $PRINCIPAL_ARN | sed 's/.*:assumed-role\/\([^\/]*\)\/.*/\1/')
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
ROLE_ARN="arn:aws:iam::${ACCOUNT_ID}:role/${ROLE_NAME}"

# 3. Add access entry
aws eks create-access-entry \
  --cluster-name gco-REGION \
  --region REGION \
  --principal-arn "$ROLE_ARN"

# 4. Associate policy
aws eks associate-access-policy \
  --cluster-name gco-REGION \
  --region REGION \
  --principal-arn "$ROLE_ARN" \
  --policy-arn arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy \
  --access-scope type=cluster

# 5. Verify
aws eks list-access-entries \
  --cluster-name gco-REGION \
  --region REGION
```

### "No cluster found" Error

**Symptom**: `aws eks update-kubeconfig` fails

**Cause**: Wrong region or cluster name

**Solution**:

```bash
# List all clusters
aws eks list-clusters --region us-east-1
aws eks list-clusters --region us-west-2

# Update kubeconfig with correct name
aws eks update-kubeconfig \
  --name gco-us-east-1 \
  --region us-east-1
```

### kubectl Commands Hang

**Symptom**: kubectl commands timeout or hang

**Causes**:

- Network connectivity issues
- Cluster endpoint not accessible
- kubeconfig misconfigured

**Solution**:

```bash
# 1. Test cluster endpoint
ENDPOINT=$(aws eks describe-cluster \
  --name gco-REGION \
  --region REGION \
  --query 'cluster.endpoint' \
  --output text)

curl -sS -o /dev/null -w 'HTTP %{http_code}\n' "$ENDPOINT/healthz"

# 2. Check kubeconfig
kubectl config view
kubectl config current-context

# 3. Verify credentials
aws eks get-token --cluster-name gco-REGION --region REGION

# 4. Update kubeconfig
aws eks update-kubeconfig \
  --name gco-REGION \
  --region REGION \
  --kubeconfig ~/.kube/config
```

## Pod Issues

### Pods Stuck in Pending

**Symptom**: Pods remain in `Pending` state

**Causes**:

- Insufficient resources
- Node selector mismatch
- Taints/tolerations mismatch
- Service account missing

**Diagnosis**:

```bash
# Check pod events
kubectl describe pod POD-NAME -n NAMESPACE

# Common issues and solutions:

# 1. "no nodes available"
kubectl get nodes
# Solution: Wait for nodes to provision or adjust nodepool limits

# 2. "Insufficient cpu/memory"
kubectl describe nodes
# Solution: Increase nodepool limits or reduce pod requests

# 3. "serviceaccount not found"
kubectl get sa -n gco-system                          # the platform services' accounts
kubectl get sa gco-service-account -n gco-jobs        # job pods (also in gco-inference)
# Solution: re-run the convergence, which applies the base manifests with their
# role ARNs filled in (see Service Account Issues below)
gco stacks addons install -r <region>
```

### Pods Stuck in ContainerCreating

**Symptom**: Pods remain in `ContainerCreating` and never reach `Running`.

**Causes**:

- Image pull errors
- Volume mount issues
- Network plugin issues

**Diagnosis**:

```bash
# Check pod events
kubectl describe pod POD-NAME -n NAMESPACE

# Common issues:

# 1. "ImagePullBackOff" or "ErrImagePull"
# Solution: Verify image exists and ECR permissions
aws ecr describe-images \
  --repository-name REPO-NAME \
  --region REGION

# 2. "FailedMount"
# Solution: Check PVC status
kubectl get pvc -n NAMESPACE

# 3. "CNI plugin not ready"
# Solution: Check VPC CNI pods
kubectl get pods -n kube-system -l k8s-app=aws-node

# 4. FailedMount: secret "<name>-tls" (or "gco-inference-tls") not found
# Solution: the certificate is issued in the post-Helm pass; check the CA and leaves
kubectl get clusterissuer gco-internal-ca
kubectl get certificate -A
gco stacks addons status -r REGION
```

GCO pods that terminate TLS mount their cert-manager Secret non-optionally, so
on a fresh cluster (or right after an upgrade that adds a certificate) they
wait in `ContainerCreating` until cert-manager has issued it. See
[In-cluster TLS](ARCHITECTURE.md#in-cluster-tls).

### Pods CrashLoopBackOff

**Symptom**: Pods repeatedly crash and restart

**Diagnosis**:

```bash
# Check pod logs
kubectl logs POD-NAME -n NAMESPACE --previous

# Check pod events
kubectl describe pod POD-NAME -n NAMESPACE

# Common causes:
# 1. Application error - fix code
# 2. Missing environment variables - check deployment
# 3. Liveness probe failing - adjust probe settings
# 4. OOMKilled - increase memory limits
```

### Job Fails After Its Pod Was Preempted

**Symptom**: A Job with `backoffLimit: 0` fails with `BackoffLimitExceeded`, and its pod's events show `Preempted by pod ... on node ...`.

**Cause**: GCO's platform services and its SQS queue processor run at the `gco-platform-critical` priority class, which preempts pods at the default priority when no node has room.
A preempted pod counts as a failed pod, so a Job that allows no retries fails.

**Solution**: Give the Job a `podFailurePolicy` rule that ignores disruptions, as [`examples/dag-step-preprocess.yaml`](../examples/dag-step-preprocess.yaml) does, or allow retries with a higher `backoffLimit`.
The rule needs `restartPolicy: Never` in the pod template:

```yaml
spec:
  backoffLimit: 0
  podFailurePolicy:
    rules:
    - action: Ignore
      onPodConditions:
      - type: DisruptionTarget
```

### A Failed Job's Pods Are Gone

**Symptom**: `gco jobs get` shows a Job with failed pods, and `gco jobs pods` and `gco jobs events` find no pods and no events.

**Cause**: A pod's container statuses live on the Pod object, and its events last about an hour (the API server's event TTL).
On EKS Auto Mode a pod is deleted with its node a few minutes after it ends, when the node is consolidated or its Spot capacity is reclaimed.

**Solution**: Read how the pods ended from the Job.
The health monitor records it on the Job as each pod ends, and the record lasts as long as the Job:

```bash
gco jobs get my-job -r us-east-1    # a "How pods ended (kept on the Job)" table
gco -o json jobs get my-job -r us-east-1 \
  | jq '.pod_terminations.pods[] | {name, instance_id, disruption_target, containers: [.containers[] | {name, reason, exitCode}]}'
```

A container killed at its memory limit shows `OOMKilled` and exit code 137.
A pod evicted from a node that was drained, as for a Spot reclaim or a consolidation, shows `disruption_target.reason` `EvictionByEvictionAPI`.
[Get Job](API.md#get-job) describes every field.

Why Kubernetes failed the Job as a whole stays on the Job too, after the Job controller's event about it has expired:

```bash
gco -o json jobs get my-job -r us-east-1 | jq '{terminal_condition, backoff_limit, failed_pods}'
```

`terminal_condition.reason` is `BackoffLimitExceeded` when more pods failed than `backoff_limit` allows, `PodFailurePolicy` when a `FailJob` rule of the Job's `podFailurePolicy` matched (`terminal_condition.message` names the pod, the container and the exit code), and `DeadlineExceeded` when `activeDeadlineSeconds` passed.

There is no record for:

- a pod that succeeded with no restart and no disruption, which `status.succeeded` already counts;
- a pod that ended and was deleted before its Region ran a release with the recorder, or while no health-monitor replica held the recorder's Lease;
- a Job that was deleted, by hand or through `ttlSecondsAfterFinished`, which takes its records with it;
- a Job in a namespace other than `gco-jobs` where the health monitor has no Role.
  It logs once per namespace: `The health monitor may not read or patch Jobs in <namespace>, so how their pods ended is not recorded`.

To record the Jobs of another namespace in `job_validation_policy.allowed_namespaces`, give the health monitor the Role it has in `gco-jobs` there.
The same Role records the [keep-warm idle time](GPU_KEEP_WARM.md#reading-the-idle-time):

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: gco-health-monitor-keep-warm-records
  namespace: my-namespace
rules:
  - apiGroups: ["batch"]
    resources: ["jobs"]
    verbs: ["get", "patch"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: gco-health-monitor-keep-warm-records
  namespace: my-namespace
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: gco-health-monitor-keep-warm-records
subjects:
  - kind: ServiceAccount
    name: gco-health-monitor-sa
    namespace: gco-system
```

### Service Account Issues

**Symptom**: Pods can't access Kubernetes API

**Solution**:

```bash
# 1. Verify the service accounts exist: the platform services' accounts in
#    gco-system, and gco-service-account (job and model pods) in gco-jobs and
#    gco-inference
kubectl get sa -n gco-system
kubectl get sa gco-service-account -n gco-jobs
kubectl get sa gco-service-account -n gco-inference

# 2. If one is missing, re-run the convergence. It applies the base manifests,
#    service accounts and RBAC included, with their {{...}} placeholders (the
#    IAM role ARNs and other deploy-time values) filled in. Do not kubectl apply
#    the files under lambda/kubectl-applier-simple/manifests/ yourself: they are
#    templates, and the literal placeholders would replace the role annotations.
gco stacks addons install -r <region>

# 3. Restart pods to pick up service account
kubectl rollout restart deployment/health-monitor -n gco-system
kubectl rollout restart deployment/manifest-processor -n gco-system
```

## Quota Issues

### GPU Pods Stay Pending on an Instance Quota

**Symptom**: GPU, Trainium or Inferentia pods stay `Pending` and no node joins for them, though other Regions or instance types launch.

**Diagnosis**:

```bash
gco quotas list --service ec2 -r us-east-1
```

Each instance class has an On-Demand and a Spot vCPU quota per Region (`g` and `g-spot` for G instances, `p` and `p-spot` for P, ...).
A `VALUE` of 0, or one the `IN USE` vCPUs already reach, makes EC2 refuse the launch.
EKS Auto Mode launches nodes with EC2 `CreateFleet`, and in CloudTrail that call's `errorSet` names `VcpuLimitExceeded` (On-Demand) or `MaxSpotInstanceCountExceeded` (Spot) for a launch a quota stopped.
`InsufficientInstanceCapacity` there means EC2 has no capacity for the type, which no quota increase changes.

**Solution**: request room for the instances, then follow the request.

```bash
gco quotas request -i g6e.12xlarge --instances 2 -r us-east-1 --dry-run
gco quotas request -i g6e.12xlarge --instances 2 -r us-east-1
gco quotas history --open -r us-east-1
```

The quota counts vCPUs, so two `g6e.12xlarge` need 96. Once AWS approves the request, EKS Auto Mode's next launch attempt for the Pending pods succeeds; nothing needs resubmitting.
See [`gco quotas request`](CLI.md#gco-quotas-request).

### Every Bedrock Call to a Model Is Throttled

**Symptom**: Mission, the capacity advisor or a `gco autopilot` session fails with Bedrock's `ThrottlingException` on its first call to a model, not only under load.

**Diagnosis**:

```bash
gco quotas list --service bedrock
```

It shows the tokens-per-minute quota of each model GCO's features call, in the Region each feature calls it from.
A quota of 0 throttles every call; an account's value can be 0 even where AWS's default is higher.

**Solution**: request the quota in that Region, or point the feature at another model.

```bash
gco quotas request global.moonshotai.kimi-k3 --value 10000000 -r us-east-1
```

## Inference Issues

### Invoke Says the Model Does Not Exist

**Symptom**: `gco inference invoke` on a vLLM endpoint fails with `HTTP 404` and vLLM's `NotFoundError` ("The model ... does not exist."), and `gco inference models <endpoint>` lists a different model.

**Cause**: vLLM never reads the `MODEL` environment variable.
Before v8.12.0, a vLLM endpoint deployed with `-e MODEL=...` was started without it and served vLLM's built-in default model (`Qwen/Qwen3-0.6B` for v0.31.0 and v0.32.0), while `invoke` asked for the `MODEL` name.
From v8.12.0 the inference monitor starts vLLM with `--model $(MODEL)`, but only when it creates the Deployment: an endpoint created before your clusters ran v8.12.0 keeps serving the default after an upgrade.
`invoke` names the served model when this happens.

**Solution**: Recreate the endpoint once its Regions run v8.12.0 or later, or name the model in the server arguments, which works on every version:

```bash
gco inference delete my-llm -y
# once it no longer shows in `gco inference list`:
gco inference deploy my-llm -i vllm/vllm-openai:v0.35.0 --gpu-count 1 \
  --extra-args=--model --extra-args Qwen/Qwen2.5-1.5B-Instruct
```

To call the model the endpoint serves without recreating it, send the request body yourself: `gco inference invoke my-llm -d '{"model": "<served model>", "prompt": "Hello", "max_tokens": 50}'`.

### vLLM Fails to Infer Device Type on a GPU Node

**Symptom**: The endpoint never reaches `running`.
Its `inference` container crash-loops (`gco inference status` shows restarts climbing; the TLS sidecar stays healthy) and the container log ends with:

```text
RuntimeError: Failed to infer device type, please set the environment variable `VLLM_LOGGING_LEVEL=DEBUG` ...
```

The pod is on a GPU node (`gco inference status` or the node's `node.kubernetes.io/instance-type` label says `g4dn`, `g5`, `g6`, …), which makes the message look like a driver or node-image problem.
In a `gco release validate` run the `inference` action fails after its 30-minute readiness wait with the same summary (`inference CrashLoopBackOff, last exit 1 Error (restarts=9), on g4dn.xlarge/t4`).

**Cause**: The replica requested no GPU.
A pod only has the device mounted when its container requests `nvidia.com/gpu`; the node being a GPU instance is not enough.
vLLM's GPU image then finds no CUDA device and refuses to start.
The deployment was made with `--gpu-count 0` (or through `gco release validate` on a release up to v8.22.0, whose `--inference-gpu-count` defaulted to `0`).
The pod still lands on a GPU node because it tolerates the `nvidia.com/gpu` taint and Karpenter orders equal-weight NodePools by name in reverse, which puts `gpu-x86-pool` ahead of `cpu-general-pool` for a pod that fits either.
Telltale: the pod's `FailedScheduling` events before placement list only `Insufficient cpu` / `Insufficient memory`, never `Insufficient nvidia.com/gpu`.

**Solution**: Request the GPU:

```bash
gco inference delete my-llm -y
# once it no longer shows in `gco inference list`:
gco inference deploy my-llm -i <vllm image> --gpu-count 1 ...
```

`gco release validate` now defaults to one GPU per replica and refuses `--inference-gpu-count 0`.

### Invoke Returns an HTML 504 Gateway Time-out

**Symptom**: `gco inference invoke ... --region <region>` prints an HTML page (`<center><h1>504 Gateway Time-out</h1></center>`), or `gco inference health ... -r <region>` stops with `Read timed out. (read timeout=30)`, while the same commands work in another Region.

**Cause**: The HTML page is the Region's internal ALB's own error, passed through the regional API: GCO's services and Lambdas answer errors as JSON.
The ALB could not connect to its inference-proxy target within 10 seconds, or got no answer within its 300-second idle timeout.
A `health` call is retried three times on a 504, which together outlast the CLI's 30-second read timeout.
`gco capacity traffic-dial show` often reports the same Region with `no endpoints` at the same time, because the step that registers the ALB with Global Accelerator runs only after the Region's add-on convergence succeeds.

**Solution**: Check the Region's convergence, then the ALB's targets:

```bash
gco stacks addons status -r <region>      # did the last convergence finish, and where did it stop?
gco jobs health -r <region>               # a non-inference route through the same ALB
kubectl -n gco-system get gateway gco-gateway -o jsonpath='{.status.addresses[*].value}'
kubectl -n gco-system get pods -l app=inference-proxy -o wide
```

Compare the Gateway address with the `/<project>/alb-hostname-<region>` SSM parameter and inspect the ALB's target health as described in [ALB Not Routing Traffic](#alb-not-routing-traffic).

If `gco jobs health -r <region>` also returns the HTML 504, the problem sits in front of every route rather than in one endpoint, and the ALB's `k8s-gcosyste-*` target groups usually report their targets `unhealthy` with `Target.Timeout`.
Check whether `base-manifests` is `failed` in `gco stacks addons status`: a failed row prints the full list of resources that did not apply.
Deployments and PodDisruptionBudgets from `30-health-monitor.yaml` through `34-cost-monitor.yaml` in that list mean the platform pods were never updated to the current release, so they do not serve the HTTPS listener the ALB now checks.
Releases up to v8.13.1 could not update those objects on a cluster first deployed before the ALB-to-pod TLS change: the update merged the old `httpGet` probes and `minAvailable` budgets into the new `exec` probes and `maxUnavailable` budgets, and the API server rejects an object with both.
Upgrade to a release with the fix and run `gco stacks deploy-all -y`, which ships the updated manifest applier and re-runs the convergence; the applier now replaces any object whose merged update is invalid.
Once the cause is fixed, `gco stacks addons install -r <region>` re-runs the convergence, which also re-registers the ALB with Global Accelerator; see [RUNBOOKS.md → Global Accelerator Stops Routing to a Region](RUNBOOKS.md#global-accelerator-stops-routing-to-a-region).

## Lambda Issues

### Lambda Timeout

**Symptom**: A Lambda or its surrounding custom-resource workflow reaches its configured timeout.

**Causes**:

- EKS or AWS API connectivity failure
- A Kubernetes/Helm readiness wait that never converges
- An operation whose real duration exceeds the function's configured budget

**Solution**:

```bash
# 1. Find the exact generated function and log group in CloudFormation
aws cloudformation list-stack-resources \
  --stack-name gco-REGION --region REGION \
  --query "StackResourceSummaries[?ResourceType=='AWS::Lambda::Function' || ResourceType=='AWS::Logs::LogGroup'].{Type:ResourceType,Logical:LogicalResourceId,Physical:PhysicalResourceId}"

# 2. Tail the selected log group; wildcards are not accepted by `aws logs tail`
aws logs tail <LOG_GROUP_NAME> --region REGION --since 30m

# 3. Inspect the selected function's VPC and timeout settings
aws lambda get-function-configuration \
  --function-name <FUNCTION_NAME> --region REGION \
  --query '{Timeout:Timeout,MemorySize:MemorySize,VpcConfig:VpcConfig,LogGroup:LoggingConfig.LogGroup}'
```

Resolve connectivity, access, or readiness failures first.
If a healthy operation still needs a larger budget, change the owning CDK construct and redeploy rather than patching the function out of band.

### Lambda 401 Unauthorized

**Symptom**: Lambda logs show "401 Unauthorized" from Kubernetes API

**Cause**: Lambda role not in EKS access entries

**Solution**:

```bash
# 1. Get Lambda role ARN
LAMBDA_ROLE=$(aws lambda get-function \
  --function-name FUNCTION-NAME \
  --region REGION \
  --query 'Configuration.Role' \
  --output text)

# 2. Check if access entry exists
aws eks list-access-entries \
  --cluster-name gco-REGION \
  --region REGION

# 3. If missing, it should be created by CDK
# Redeploy stack to create access entry
gco stacks deploy-all -y
```

### Lambda Out of Memory

**Symptom**: Lambda fails with "Runtime exited with error: signal: killed"

**Solution**:

Edit `_create_kubectl_lambda` in `gco/stacks/regional/manifests.py`:

```python
kubectl_lambda = lambda_.Function(
    ...
    memory_size=1024,  # Increase from 512
    ...
)
```

Redeploy:

```bash
gco stacks deploy-all -y
```

## Networking Issues

### Pods Can't Reach Internet

**Symptom**: Pods can't download images or access external services

**Causes**:

- NAT Gateway issues
- Route table misconfiguration
- Security group blocking outbound

**Solution**:

```bash
# 1. Check NAT Gateways
aws ec2 describe-nat-gateways \
  --filter "Name=vpc-id,Values=VPC-ID" \
  --region REGION

# 2. Check route tables
aws ec2 describe-route-tables \
  --filters "Name=vpc-id,Values=VPC-ID" \
  --region REGION

# 3. Test from pod
kubectl run test-pod --image=busybox --rm -it -- wget -O- https://www.google.com

# 4. Check VPC CNI
kubectl get pods -n kube-system -l k8s-app=aws-node
kubectl logs -n kube-system -l k8s-app=aws-node
```

### Can't Access Services

**Symptom**: Can't reach services via ClusterIP or LoadBalancer

**Solution**:

```bash
# 1. Check service
kubectl get svc -n NAMESPACE
kubectl describe svc SERVICE-NAME -n NAMESPACE

# 2. Check endpoints
kubectl get endpoints SERVICE-NAME -n NAMESPACE

# 3. Test from within cluster
kubectl run test-pod --image=busybox --rm -it -- wget -O- http://SERVICE-NAME.NAMESPACE

# 4. Check network policies
kubectl get networkpolicies -n NAMESPACE
```

GCO's own Services speak only HTTPS: the health-monitor, manifest-processor
and inference-proxy Services on port 443 (their pods' TLS sidecars listen on
8443), the cost monitor on 8443, and model endpoints on 8443
(`https://<service>.gco-inference.svc.cluster.local:8443`). Their
NetworkPolicies admit only their known clients, so a plain-HTTP `wget` from a
test pod is expected to fail. See
[In-cluster TLS](ARCHITECTURE.md#in-cluster-tls).

### In-cluster TLS Errors

**Symptom**: `/inference/*` returns 502 or the `/api/v1/cost/*` routes return
503 while the pods behind them are Ready.

**Cause**: the client could not verify the server against the GCO internal CA,
or its CA bundle (`/var/run/gco/ca/ca.crt`) is missing. The client logs say
which: `Inference upstream TLS trust is unavailable` or a certificate
verification error in an `Inference upstream request failed` line
(inference-proxy), `Cost monitor TLS trust is unavailable` (manifest-processor),
`OpenCost TLS trust is unavailable` (cost-monitor).

**Solution**:

```bash
# 1. The CA and every leaf must be Ready and issued by gco-internal-ca
kubectl get clusterissuer gco-internal-ca
kubectl get certificate -A

# 2. Read the client's log line
kubectl logs -n gco-system deployment/inference-proxy -c inference-proxy | grep -i tls
kubectl logs -n gco-system deployment/manifest-processor -c manifest-processor | grep -i tls

# 3. Check the server's TLS sidecar (for a model endpoint)
kubectl logs -n gco-inference deployment/ENDPOINT -c endpoint-tls-proxy
```

A certificate issued by another CA, or one that does not name the Service the
client dialled, is refused by design. During an in-place upgrade the inference
proxy answers 502 until the post-Helm pass has re-issued `inference-proxy-tls`
and the kubelet has refreshed the proxy's mounted `ca.crt`; its next request
then trusts the new CA, with no restart. The cost monitor's OpenCost calls and
a disaggregated endpoint's PD proxy read their mounted `ca.crt` the same way,
per call; the PD proxy answers 503 `no_decode_backend` and logs
`decode backend trust is unavailable` while that bundle is unusable. See
[UPGRADING_ARCHIVE.md](UPGRADING_ARCHIVE.md#in-cluster-tls-and-tracing).

### API Gateway Timeout After Deployment

**Symptom**: `gco jobs submit` returns a 502/503 or endpoint timeout immediately after a fresh regional deployment.

**Cause**: The AWS load balancer controller creates the internal platform ALB asynchronously.
[Global Accelerator](https://docs.aws.amazon.com/global-accelerator/latest/dg/what-is-global-accelerator.html) registration, the SSM hostname registry, ALB target registration, and pod health must all converge before the backend is routable.

**Solution**:

```bash
PROJECT_NAME=${PROJECT_NAME:-gco}
REGION=us-east-1
GLOBAL_REGION=us-east-2
PARAMETER="/${PROJECT_NAME}/alb-hostname-${REGION}"

# 1. Confirm that GA registration published the verified ALB hostname
ALB_DNS=$(aws ssm get-parameter \
  --name "$PARAMETER" --region "$GLOBAL_REGION" \
  --query 'Parameter.Value' --output text)

# 2. Confirm it is an active internal application ALB
aws elbv2 describe-load-balancers \
  --region "$REGION" \
  --query "LoadBalancers[?DNSName=='${ALB_DNS}'].{State:State.Code,Type:Type,Scheme:Scheme,Arn:LoadBalancerArn}"

# 3. Inspect target groups attached to that ALB and their health
ALB_ARN=$(aws elbv2 describe-load-balancers \
  --region "$REGION" \
  --query "LoadBalancers[?DNSName=='${ALB_DNS}'].LoadBalancerArn | [0]" \
  --output text)
aws elbv2 describe-target-groups \
  --load-balancer-arn "$ALB_ARN" --region "$REGION"
```

Then inspect the regional stack events, GA-registration Lambda log group, and `gco-system` pods. Retry after the ALB is active and its targets are healthy.

For emergency operator access, `submit-direct` uses the configured Kubernetes context and therefore requires network access to the private EKS API.
SQS submission remains the preferred asynchronous production path:

```bash
gco jobs submit-direct examples/simple-job.yaml --region "$REGION" -n gco-jobs
gco jobs submit-sqs examples/simple-job.yaml --region "$REGION"
```

### A gco-system Rollout Waits on Its Readiness Gate

**Symptom**: A health-monitor, manifest-processor or inference-proxy pod is `Running` with all containers ready, but `kubectl get pods -n gco-system -o wide` shows `READINESS GATES 0/1`, and the rollout does not move on.

**Cause**: The pod waits for the AWS Load Balancer Controller to register it with the ALB and for the ALB to report it healthy ([CUSTOMIZATION.md → Rollouts wait for healthy targets](CUSTOMIZATION.md#rollouts-wait-for-healthy-targets)).
The old pods keep serving meanwhile.

**Solution**:

```bash
# 1. Why the gate is not ready yet (Elb.InitialHealthChecking, Target.FailedHealthChecks, ...)
kubectl get pod POD -n gco-system -o yaml | grep -B7 'type: target-health'

# 2. What the controller says about the target group binding. Name the API group:
#    EKS Auto Mode serves a TargetGroupBinding kind of its own (eks.amazonaws.com).
kubectl get targetgroupbindings.elbv2.k8s.aws -n gco-system
kubectl logs -n kube-system deployment/aws-load-balancer-controller --since=15m | grep -i -E 'error|targetgroupbinding'
```

A target that fails its health checks points at the pod: check `/healthz` on it and its TLS sidecar. A binding that does not reconcile points at the controller; it retries at least once a minute.

### ALB Not Routing Traffic

**Symptom**: Can't reach application via ALB

**Solution**:

```bash
# 1. Resolve the platform ALB from the global-region registry
ALB_DNS=$(aws ssm get-parameter \
  --name /gco/alb-hostname-REGION \
  --region GLOBAL-REGION \
  --query 'Parameter.Value' --output text)

# 2. Confirm it is the expected active internal application ALB
aws elbv2 describe-load-balancers \
  --region REGION \
  --query "LoadBalancers[?DNSName=='${ALB_DNS}'].{Arn:LoadBalancerArn,State:State.Code,Type:Type,Scheme:Scheme}"

# 3. Check target groups and target health
aws elbv2 describe-target-groups \
  --load-balancer-arn ALB-ARN --region REGION
aws elbv2 describe-target-health \
  --target-group-arn TARGET-GROUP-ARN --region REGION

# 4. Verify the ALB's EKS cluster and gco.aws/gateway ownership tags
aws elbv2 describe-tags --resource-arns ALB-ARN --region REGION

# 5. Check listeners
aws elbv2 describe-listeners \
  --load-balancer-arn ALB-ARN \
  --region REGION
```

## Performance Issues

### Slow Pod Startup

**Symptom**: Pods take > 5 minutes to start

**Causes**:

- Large images
- Slow image pull
- Node provisioning delay

**Solution**:

```bash
# 1. Check image size
aws ecr describe-images \
  --repository-name REPO-NAME \
  --region REGION

# 2. Use smaller base images
# In your image build recipe: FROM python:3.14-slim instead of python:3.14

# 3. Pull from the cluster's own Region: push the image to the project's ECR
#    registry, which replicates it to the workload Regions (images.replication),
#    instead of pulling it from a public registry or another Region
gco images push my-app -t v1 --local-image my-app:dev
```

Pre-pulling with a DaemonSet helps less than it seems (and kubectl has no
`create daemonset`): EKS Auto Mode adds a node when pods need one, and a
DaemonSet's pod pulls the image on that node at the same time as yours.

### High CPU/Memory Usage

**Symptom**: Nodes or pods using excessive resources, or `gco jobs health` reports "unhealthy" due to threshold violations

**Solution**:

```bash
# 1. Check resource usage
kubectl top nodes
kubectl top pods -n NAMESPACE

# 2. Identify resource hogs
kubectl get pods -n NAMESPACE \
  --sort-by='.status.containerStatuses[0].restartCount' \
  --output=wide

# 3. Adjust resource limits
# Edit deployment to increase limits or reduce requests

# 4. Enable HPA for auto-scaling
kubectl autoscale deployment DEPLOYMENT-NAME \
  --cpu-percent=70 \
  --min=2 \
  --max=10 \
  -n NAMESPACE
```

If the health monitor reports unhealthy due to expected GPU saturation (e.g., inference endpoints), disable the GPU threshold in `cdk.json`:

```json
"resource_thresholds": {
  "gpu_threshold": -1,
  "pending_requested_gpus": -1
}
```

Set any threshold to `-1` to disable that check. See [Customization Guide](CUSTOMIZATION.md#resource-thresholds) for all options.

### Slow API Responses

**Symptom**: API Gateway or Kubernetes API slow

**Solution**:

```bash
# 1. Check API Gateway metrics
START_TIME=$(python3 -c 'from datetime import UTC, datetime, timedelta; print((datetime.now(UTC) - timedelta(hours=1)).isoformat())')
END_TIME=$(python3 -c 'from datetime import UTC, datetime; print(datetime.now(UTC).isoformat())')
aws cloudwatch get-metric-statistics \
  --namespace AWS/ApiGateway \
  --metric-name Latency \
  --dimensions Name=ApiName,Value=gco-global-api \
  --start-time "$START_TIME" \
  --end-time "$END_TIME" \
  --period 300 \
  --statistics Average \
  --region REGION

# 2. Check EKS API server metrics
kubectl get --raw /metrics | grep apiserver_request_duration

# 3. Scale up the manifest processor in cdk.json, not with kubectl scale: the
#    next deploy or convergence resets the Deployment to
#    manifest_processor.replicas (3 by default). Raise replicas, or set
#    manifest_processor.autoscaling.enabled to true for a CPU
#    HorizontalPodAutoscaler up to autoscaling.max_replicas, then redeploy:
gco stacks deploy gco-REGION -y

# 4. Check for resource constraints
kubectl describe nodes | grep -A 5 "Allocated resources"
```

## Storage Issues

### PVC Not Found

**Symptom**: Pod stuck in Pending with "persistentvolumeclaim not found"

**Cause**: The PVC `gco-shared-storage` doesn't exist in the namespace

**Solution**:

```bash
# 1. Check if PVC exists
kubectl get pvc -n gco-jobs
kubectl get pvc -n gco-system

# 2. Check if StorageClass exists
kubectl get storageclass

# 3. If missing, the manifests may not have been applied
# Redeploy the stack to apply EFS storage manifests
gco stacks deploy gco-REGION -y

# 4. Or manually create the PVC
kubectl apply -f - <<EOF
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: gco-shared-storage
  namespace: gco-jobs
spec:
  accessModes:
    - ReadWriteMany
  storageClassName: efs-sc
  resources:
    requests:
      storage: 100Gi
EOF
```

### EFS Mount Failures

**Symptom**: Pod stuck in ContainerCreating with "FailedMount" error

**Causes**:

- EFS CSI driver not installed
- Security group blocking NFS traffic
- EFS file system not accessible from VPC

**Solution**:

```bash
# 1. Check EFS CSI driver pods
kubectl get pods -n kube-system -l app.kubernetes.io/name=aws-efs-csi-driver

# 2. Check EFS file system
aws efs describe-file-systems --region REGION

# 3. Check mount targets
aws efs describe-mount-targets \
  --file-system-id fs-XXXXX \
  --region REGION

# 4. Check security groups allow NFS (port 2049)
aws ec2 describe-security-groups \
  --group-ids sg-XXXXX \
  --region REGION

# 5. Test EFS connectivity from a pod
kubectl run efs-test --image=busybox --rm -it -- \
  nc -zv fs-XXXXX.efs.REGION.amazonaws.com 2049
```

### FSx for Lustre Issues

**Symptom**: FSx PVC not binding or mount failures

**Common Issues**:

1. **FSx not enabled**

   ```bash
   # Check if FSx is enabled
   gco stacks fsx status
   
   # Enable FSx and redeploy
   gco stacks fsx enable -y
   gco stacks deploy gco-REGION -y
   ```

2. **Mount fails with "Invalid argument" (Lustre Version Mismatch)**

   This error occurs when the FSx file system uses Lustre 2.10, which is
   **NOT compatible with kernel 6.x** (used by AL2023 and Bottlerocket 1.19+).

   **Check your FSx Lustre version**:

   ```bash
   aws fsx describe-file-systems --file-system-ids fs-XXXXX --region REGION \
     --query 'FileSystems[0].FileSystemTypeVersion'
   ```

   **Solution**: If the version is "2.10", you need to create a new FSx file system
   with version 2.12 or 2.15. GCO defaults to 2.15 for new deployments.

   | Lustre Version | Kernel 5.x (AL2) | Kernel 6.x (AL2023/Bottlerocket) |
   |----------------|------------------|----------------------------------|
   | 2.10           | ✅ Yes           | ❌ No                            |
   | 2.12           | ✅ Yes           | ✅ Yes                           |
   | 2.15           | ✅ Yes           | ✅ Yes                           |

   See [AWS Lustre Client Compatibility Matrix](https://docs.aws.amazon.com/fsx/latest/LustreGuide/lustre-client-matrix.html).

3. **Security group issues**

   ```bash
   # Check FSx security group allows Lustre traffic
   aws ec2 describe-security-groups \
     --group-ids sg-XXXXX \
     --region REGION
   
   # Lustre requires ports 988 (control) and 1021-1023 (data)
   ```

**Full Diagnosis**:

```bash
# 1. Check FSx file system status
aws fsx describe-file-systems --region REGION

# 2. Check FSx CSI driver
kubectl get pods -n kube-system -l app.kubernetes.io/name=aws-fsx-csi-driver

# 3. Check PVC status
kubectl get pvc gco-fsx-storage -n gco-jobs

# 4. Check pod events for mount errors
kubectl describe pod POD-NAME -n NAMESPACE
```

## Getting Help

### Collect Diagnostic Information

```bash
# Create diagnostic bundle
mkdir -p diagnostics

# Cluster info
kubectl cluster-info dump > diagnostics/cluster-info.txt

# Node info
kubectl get nodes -o wide > diagnostics/nodes.txt
kubectl describe nodes > diagnostics/nodes-describe.txt

# Pod info
kubectl get pods --all-namespaces -o wide > diagnostics/pods.txt
kubectl get events --all-namespaces > diagnostics/events.txt

# Job info via CLI
gco -o json jobs list --all-regions > diagnostics/jobs.json

# Logs
kubectl logs -n gco-system deployment/health-monitor > diagnostics/health-monitor.log
kubectl logs -n gco-system deployment/manifest-processor > diagnostics/manifest-processor.log

# AWS resources
aws eks describe-cluster --name gco-REGION --region REGION > diagnostics/eks-cluster.json
aws cloudformation describe-stacks --stack-name gco-REGION --region REGION > diagnostics/cfn-stack.json

# Create tarball
tar -czf diagnostics-$(date +%Y%m%d-%H%M%S).tar.gz diagnostics/
```

### Contact Support

Include:

- Diagnostic bundle
- Steps to reproduce
- Expected vs actual behavior
- CloudFormation stack events
- Lambda logs
- kubectl output

---

**Still stuck?**
Check the [AWS EKS documentation](https://docs.aws.amazon.com/eks/) or open a [GitHub issue](https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws/issues).
