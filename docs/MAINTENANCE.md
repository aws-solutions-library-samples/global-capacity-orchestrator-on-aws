# Maintenance Guide

Routine upkeep for GCO: adding new instance types, upgrading the EKS
Kubernetes version, refreshing base-image security patches, renewing CVE
suppressions, and acting on the monthly dependency scan. It also covers the
engineering-process areas that keep the project healthy over time — the
dependency-pinning policy, testing and CI hygiene, the release and deployment
flow, monitoring and alerting, day-to-day code health, and how a new maintainer
gets oriented.

This guide is the *how*. The monthly [`deps-scan` workflow](../.github/CI.md#dependency-scan-script)
is the *when* — it opens or refreshes one issue when a pinned version or the EC2
accelerator catalog drifts. You do not have to wait for the monthly run:
[`gco deps scan`](CLI.md#gco-deps-scan) produces the same report on demand from
a checkout. Accelerator discovery is automated, but lifecycle, architecture,
replacement, and NodePool scheduling policy remain explicit human review
decisions.

## Table of contents

- [Maintenance at a glance](#maintenance-at-a-glance)
- [Adding a new instance type or family](#adding-a-new-instance-type-or-family)
- [Upgrading the EKS Kubernetes version](#upgrading-the-eks-kubernetes-version)
- [Refreshing base-image security patches](#refreshing-base-image-security-patches)
- [Renewing CVE suppressions](#renewing-cve-suppressions)
- [Reviewing TLS security policies](#reviewing-tls-security-policies)
- [Routine dependency bumps](#routine-dependency-bumps)
  - [Holding a dependency back](#holding-a-dependency-back)
  - [Charts whose CRDs the installer owns](#charts-whose-crds-the-installer-owns)
- [Refreshing the Bedrock default model](#refreshing-the-bedrock-default-model)
- [Maintaining the MCP server](#maintaining-the-mcp-server)
  - [Repository inventory symmetry](#repository-inventory-symmetry)
- [Dependency management policy](#dependency-management-policy)
- [Testing and CI hygiene](#testing-and-ci-hygiene)
- [Release and deployment](#release-and-deployment)
- [Monitoring and alerting](#monitoring-and-alerting)
- [Code health](#code-health)
- [Onboarding for maintainers](#onboarding-for-maintainers)

## Maintenance at a glance

| Cadence | Task | Trigger |
|---------|------|---------|
| Monthly | Review the dependency-scan issue, including accelerator catalog and NodePool findings | Automated `deps-scan` issue |
| When EC2 accelerator drift appears | Review family policy, refresh the catalog, and update eligible NodePools/watch lists together | `deps-scan` **Accelerator Catalog and NodePools** row or AWS launch announcement |
| When the scan flags EKS standard-support ending (or ~yearly) | Upgrade the EKS Kubernetes minor | `deps-scan` **EKS Kubernetes Version** row |
| When the scan flags an epoch older than 45 days (or [Trivy](https://trivy.dev/) finds an OS CVE) | Bump the base-image security epoch | `deps-scan` **Base-image Security Epochs** row |
| ~30 days before a suppression `exp:` date | Renew or drop the CVE suppression | `deps-scan` **Suppression Expiries** row |
| When the scan flags a deprecated, archived, quarantined or yanked package, or a deprecated chart | Replace a direct dependency with what its maintainers name; for a transitive one, bump the package that pulls it in once a release of it drops the dependency. Move off a quarantined or yanked pin first | `deps-scan` **Deprecated Packages** row |
| When the scan flags a newer same-family model | Bump the Bedrock default model pin | `deps-scan` **Bedrock default model** row |
| When the scan flags a newer default image (vLLM, SGLang, Triton, PyTorch, Ray, MariaDB, or an example Job's Python, BusyBox, CUDA or Neuron monitor image) | Bump its pin in `gco/stacks/default_images.json`, then run `python scripts/sync_image_refs.py --write` ([Routine dependency bumps](#routine-dependency-bumps)) | `deps-scan` **Docker Images** row |
| When the scan flags an NVIDIA Run:ai API version | Update the reader and `gco/config/runai_api_contract.json` for a missing or deprecated route or field, or record a version that holds in `reviewed_versions` ([RUNAI.md](RUNAI.md#keeping-it-working)) | `deps-scan` **NVIDIA Run:ai API** row |
| When the scan flags a PCS Slurm version nearing EOL, retired, or newly supported | Move the managed default / edit `PCS_SUPPORTED_SLURM_VERSIONS` in `gco/pcs_config.py`, then re-run the live release validation | `deps-scan` **PCS Slurm Versions** row |
| When the scan flags a newer PCS lifecycle script or AMI family | Bump the pin in `gco/stacks/pcs_cluster.py` / `lambda/pcs-lookup/handler.py`, then re-run the live release validation | `deps-scan` **PCS Lifecycle Scripts and AMIs** row |
| When the scan flags the HyperPod health-monitoring agent copy behind the upstream chart | For an `ml.*` type upstream's NVIDIA or Neuron agent selects whose family `gco/config/accelerator_catalog.json` lacks or gives the other accelerator, add or correct the family in the catalog ([Adding a new instance type or family](#adding-a-new-instance-type-or-family)): the `gco.aws/accelerator` label of HyperPod nodes, which the agent DaemonSets select on, comes from it. Otherwise add or remove the named DaemonSets in `lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml`, bump `HEALTH_MONITORING_AGENT_TAG` (and port the template changes of that agent release, which can need more than the tag) or extend `HEALTH_MONITORING_AGENT_ACCOUNTS` in `gco/hyperpod_config.py`. Then re-run the live release validation | `deps-scan` **HyperPod Health Monitoring Agent** row |
| When the scan reports a hold expired, stale or malformed | Re-check an expired hold, then take the bump or extend `review_by` with fresh evidence; remove a stale one; fix a malformed entry ([Holding a dependency back](#holding-a-dependency-back)) | `deps-scan` **Dependency Holds** row |
| Weekly | Act on the `[Automated] Weekly CVE scan is failing` issue when one is open | Monday `cve-scan` run |
| Every PR | Hold exact 100% Python line + branch coverage and label the PR so release notes categorize | Opening a pull request |
| Every release | Bump the version and confirm the generated GitHub Release notes | Cutting a version |
| On alarm | Follow the matching runbook in `docs/RUNBOOKS.md` | CloudWatch alarm via the SNS alert topic |

## Adding a new instance type or family

GCO separates three concerns that must not be conflated:

1. **Discovery** — which NVIDIA GPU and AWS Neuron instance types EC2 currently
   advertises in any enabled commercial Region.
2. **Observation** — which types the capacity-history poller watches, including
   types retained for historical visibility.
3. **Scheduling policy** — which reviewed families each [Karpenter](https://karpenter.sh/) NodePool may
   select for new workloads.

The checked-in catalog makes the first two concerns complete and deterministic;
NodePool family lists keep the third concern deliberate.

A fourth concern is outside GCO's control: **which of those families EKS Auto
Mode can provision right now** is decided by the
[Auto Mode supported instance list](https://docs.aws.amazon.com/eks/latest/userguide/automode-learn-instances.html#auto-supported-instances).
That is why NodePool family lists intentionally run ahead of it — a reviewed
family such as `g7`/`g7e` is added to the pools as soon as EC2 advertises it,
so deployments pick it up the day Auto Mode supports it without waiting for a
GCO release. Adding a family that Auto Mode does not support yet is therefore
expected, not a mistake; do not remove one for that reason alone (see
[Which instance types can actually launch](CUSTOMIZATION.md#which-instance-types-can-actually-launch)).

### Sources of truth

| Purpose | Authoritative file(s) | Contract |
|---------|-----------------------|----------|
| EC2 accelerator inventory | `gco/config/accelerator_catalog.json` → `instance_types` | Sorted union of instance types with an NVIDIA GPU or AWS Neuron device across enabled commercial Regions |
| Reviewed family policy | `gco/config/accelerator_catalog.json` → `families` | Accelerator, architecture, track, generation, lifecycle, scheduling eligibility, reason, and replacements |
| GPU model per family | `gco/config/accelerator_catalog.json` → `families.<family>.gpu_model` | Required for every NVIDIA family and absent for Neuron ones: the `GpuInfo.Gpus[].Name` EC2 `DescribeInstanceTypes` reports (`H100`, `A10G`, `L40S`). `python scripts/accelerator_catalog.py capture` prints it per family as `gpu_models`, and the monthly online check reports a mismatch as family metadata drift. It is how a GPU named by something other than an instance type (a [Run:ai](RUNAI.md) node's `gpuType`, for example) is matched to the EC2 families that carry it. A family EC2 does not return yet keeps the reviewed name until the online check can compare it |
| Capacity-history observation | `cdk.json` → `historical.watch_instance_types`; fallback in `gco/config/config_loader.py` | Both copies must exactly equal the catalog's `instance_types` list |
| Spot Placement Score pools | `scripts/accelerator_catalog.py` → `INSTANCE_POOLS` and `UNPOOLED_INSTANCE_TYPES` | Every pool has three-plus interchangeable watched members; every watched type is either pooled or explicitly declared unpooled with a rationale |
| Karpenter scheduling | `lambda/kubectl-applier-simple/manifests/40-*.yaml` through `46-*.yaml` | Explicit `eks.amazonaws.com/instance-family` policy per workload class |
| Reservation NodePool taints | `cli/nodepools.py` (`describe_instance_type`) | No list to maintain: `gco nodepools create-odcr` / `create-capacity-block` read each instance type's accelerator class from EC2 `DescribeInstanceTypes` (`GpuInfo` manufacturer, `NeuronInfo`) and, when that lookup fails, from the catalog's `families`, which ships inside the wheel. A `GpuInfo` entry made by AWS (`Annapurna`, as trn3 reports its Trainium3 devices) is a Neuron device (`gco/ec2_accelerators.py`). Without `--instance-type` the commands pin the reservation's own type. `tests/test_nodepools.py` checks that every shipped NodePool family resolves to its pool's taint |
| HyperPod health-monitoring agent selection | `gco/config/accelerator_catalog.json` → `families`, read by `gco/hyperpod_accelerators.py` | No list to maintain: each SageMaker HyperPod instance group's nodes get the `gco.aws/accelerator` label (`nvidia`, `neuron` or `none`, by the family of the group's instance type), and the three agent DaemonSets in `lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml` select on it. A new GPU or Neuron family runs its agent on HyperPod once its family is in the catalog; the monthly scan's **HyperPod Health Monitoring Agent** row names every type the upstream agent chart selects whose family is missing |
| Rich CLI hardware/pricing metadata | `cli/capacity/models.py` and the curated defaults in `cli/capacity/advisor.py` | Add only when the CLI needs local vCPU, memory, accelerator, or advisor metadata |
| Pinned examples and prose | `examples/*.yaml`, `gco/stacks/regional_stack.py`, `gco/stacks/regional/eks.py`, `README.md`, `docs/CUSTOMIZATION.md` | Keep selectors and human guidance aligned with reviewed scheduling support |

`45-nodepool-cpu-general.yaml` selects by category and generation, so accelerator
catalog maintenance does not require per-type CPU edits.

> **Instance-family gotcha:** EKS Auto Mode labels a node with the exact family
> segment AWS uses in its catalog. `p5`, `p5e`, and `p5en` are separate families;
> `p6-b200`, `p6-b300`, and `p6e-gb200` are separate as well, and so are
> `p7-rubin`, `p7-verarubin`, and `p7n-verarubin`. Catalog presence
> never makes a family schedulable automatically. For example, `p3dn.24xlarge`
> remains observable while the deprecated `p3dn` family is prohibited from new
> NodePools.

### Deterministic offline validation

Run this before and after every accelerator or NodePool change:

```bash
python scripts/accelerator_catalog.py validate
python -m pytest tests/test_accelerator_catalog.py tests/test_accelerator_pools.py -q
```

The validator needs no AWS credentials and fails with actionable guidance when:

- a NodePool references a deprecated or end-of-life family, naming the exact
  manifest and reviewed replacements;
- a newer active generation in the same scheduling track is absent from every
  eligible NodePool, naming the pools to review;
- `cdk.json` or the `ConfigLoader` fallback omits or adds a watched type;
- a Spot Placement Score pool has fewer than three distinct members, includes a
  type outside the watch list, or a watched type has no pooled-or-unpooled
  decision (new catalog entries must be placed in a pool or added to
  `UNPOOLED_INSTANCE_TYPES` with a rationale); or
- the catalog, family metadata, architecture, lifecycle, or manifest policy is
  malformed or contradictory.

Normal pull-request CI runs both commands. Do not replace this deterministic gate
with live EC2 calls.

### Monthly online drift

The monthly dependency scan always runs offline validation first. With valid OIDC
credentials it then calls `DescribeRegions` and paginated
`DescribeInstanceTypes` sequentially, using adaptive retries, and compares the
live enabled-Region union with the checked-in catalog. Ordinary drift updates the
same rolling dependency issue and does not fail the scheduled workflow; an API,
credential, or parser failure becomes one explicit operational finding rather
than a false “current” result.

Run the same comparison manually with:

```bash
python scripts/accelerator_catalog.py check-online --json-summary

# Optional human-readable report for review
python scripts/accelerator_catalog.py check-online \
  --report /tmp/accelerator-catalog-drift.md --json-summary
```

Exit code `0` means current, `1` means reviewed action is needed for catalog
drift, and `2` means the online check itself failed.

### Reviewing and refreshing catalog drift

1. Read every added, removed, and family-metadata change in the report. Confirm
   it against the AWS launch or lifecycle information; catalog output is
   untrusted discovery data, not policy.
2. For a new family, add explicit `accelerator`, `architectures`, `track`,
   `generation`, and `lifecycle` metadata first. Add `manifest_allowed`,
   `reason`, and `replacements` when the default active/allowed policy is not
   correct. A family EC2 does not return to the scanning account, such as the
   UltraServer-only `p6e-gb200`, `p7-verarubin`, and `p7n-verarubin`, gets
   `lifecycle: announced` and `manifest_allowed: false`: the catalog still
   knows its accelerator class for reservation NodePools, and the validator
   keeps it out of the shipped on-demand/Spot pools. Take its architecture
   from the EC2 instance-type documentation (both Grace and Vera are arm64).
3. Decide which NodePools, if any, should schedule the family. Check CPU
   architecture, accelerator class, [EFA](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/efa.html)/RDMA requirements, memory and FP8
   capability, workload fit, and regional support. Deprecated and end-of-life
   families must not enter new scheduling.
4. Refresh to a review file first. The command refuses unknown families and EC2
   metadata that disagrees with reviewed family policy:

   ```bash
   python scripts/accelerator_catalog.py refresh \
     --output /tmp/accelerator_catalog.json
   ```

   Successful refresh output embeds `last_refreshed_at` as a UTC ISO-8601
   timestamp. Read-only `validate`, `capture`, and `check-online` runs never
   rewrite that timestamp.

5. Review the diff, then replace the catalog's `instance_types` with the approved
   output. Synchronize `historical.watch_instance_types` in `cdk.json` and the
   fallback in `gco/config/config_loader.py`; offline validation reports every
   missing or extra type if either copy is incomplete.
6. Update NodePools, CLI hardware metadata/advisor defaults, examples, and prose
   only where the reviewed support decision requires it.
7. Run the focused suite:

   ```bash
   python scripts/accelerator_catalog.py validate
   pytest tests/test_accelerator_catalog.py \
     tests/test_capacity_history_config.py \
     tests/test_mooncake_nodepool_manifest.py \
     tests/test_cli.py tests/test_inference.py tests/test_integration.py
   ```

For an existing family with a newly released size, no NodePool family edit may
be necessary, but the catalog and both observation lists still move together.
For a new generation, the validator intentionally remains advisory until a
maintainer records the scheduling decision.

## Upgrading the EKS Kubernetes version

The version lives in one place — `cdk.json` `context.kubernetes_version` (for
example `1.37`) — and flows through `gco/config/config_loader.py`
(`get_kubernetes_version()`) into `GCORegionalStack`, which resolves it to
`eks.KubernetesVersion.V1_<minor>` (falling back to `.of()` if the installed
`aws-cdk-lib` does not yet expose that enum). Several pinned tools track the
same minor and are guarded by tests, so a partial bump fails CI rather than
shipping a skew.

### Files to change, in order

1. `cdk.json` — set `context.kubernetes_version` to the new minor.
2. `pyproject.toml` — bump `kubernetes==<minor>.x` so the Python client's major
   equals the cluster minor (for example `kubernetes==37.*` for EKS `1.37`),
   then regenerate the lock through the container exactly as described in
   [Updating a dependency](#updating-a-dependency) step 3 — don't run
   `pip-compile` against your host Python; the flags and platform differ from
   what CI's staleness check expects. The same pin is restated in
   `lambda/kubectl-applier-simple/requirements.txt`; move it in the same
   change (`test_lambda_requirements_match_pyproject` fails otherwise).
   kubernetes-client/python publishes the new client weeks after the
   Kubernetes release, so the cluster may move first: the guard allows the
   client to trail the cluster by one minor (see
   [Version-skew rules](#version-skew-rules)), and the monthly dependency
   scan reports that lag under **Version Consistency** until the pin catches
   up. Do not pin a pre-release to close the gap.
3. `gco/stacks/constants.py` — update the `EKS_ADDON_*` constants to builds
   published for the new minor (see [validating add-ons](#validating-add-on-versions)):
   the five platform add-ons, and the two single-pin mixed-compute add-ons
   SageMaker HyperPod needs (`EKS_ADDON_VPC_CNI`, `EKS_ADDON_COREDNS`). EKS
   publishes add-on builds per minor and not every build for every minor, so
   while HyperPod's newest minor trails `cdk.json`'s, pick `vpc-cni` and
   `coredns` builds both minors publish (run the recipe below for each minor;
   the scan's **EKS Kubernetes Version** row reports a pin the HyperPod minor
   does not publish, naming that minor's newest build).
   kube-proxy is published per Kubernetes minor, so add the new minor's build
   to `EKS_ADDON_KUBE_PROXY_BY_MINOR` (keep the previous minors a deployment
   may still run — a HyperPod Region stays on the newest minor HyperPod
   supports, see below);
   `tests/test_integration.py::test_kube_proxy_addon_is_pinned_for_the_cluster_minor`
   fails the bump until the cdk.json minor has an entry. The mapping is not a
   list to keep in your head: the monthly `deps-scan` **EKS Kubernetes
   Version** row compares every other entry's build against EKS, tells you to
   retire an entry whose minor left standard support, and reports the newest
   minor HyperPod supports as missing (with the build to add) when it has no
   entry; while that minor trails `cdk.json`, **Version Consistency** says so.
   **SageMaker HyperPod gates the minor a Region can run.** HyperPod picks
   each node's AMI from the cluster's Kubernetes version and publishes that AMI
   per minor, weeks after EKS ships it (`aws ssm get-parameters-by-path --path
   /aws/service/sagemaker-hyperpod/ami/x86_64 --recursive` lists the
   `eks-<minor>-amazon-linux-2023` leaves that exist). Moving `cdk.json` is
   still right — a Region with HyperPod on pins `kubernetes_version` to the
   newest minor the tree carries, the `kubernetes-version` preflight check
   enforces it, and `gco release validate --kubernetes-version` deploys the
   release run at that minor — but a HyperPod Region cannot follow the bump
   until the AMI exists, and EKS cannot downgrade a cluster that already did.
   The tree can also list a minor before HyperPod's `CreateCluster` accepts
   it, so the preflight caps the minor at `HYPERPOD_CREATE_CLUSTER_NEWEST_K8S`
   (`cli/hyperpod_preflight.py`). When the scan's **Version Consistency**
   surface reports the tree past that pin, raise the pin on a branch and run
   `gco release validate --kubernetes-version <minor>`: the run creates a
   HyperPod cluster, the only test of what `CreateCluster` accepts.
   The HyperPod docs do not settle it: on 2026-12-01 the
   [EKS prerequisites](https://docs.aws.amazon.com/sagemaker/latest/dg/sagemaker-hyperpod-eks-prerequisites.html)
   page listed 1.31 through 1.37, and a release run with the pin raised to
   1.37 failed at `CreateCluster`, so the pin stayed at 1.36 until a release
   run created a HyperPod cluster at 1.37 on 2026-12-23.
4. Check whether the pinned `aws-cdk-lib` exposes
   `eks.KubernetesVersion.V1_<minor>`. The enum usually trails a new EKS minor
   by a release or two, and that is expected and harmless: `GCORegionalStack`
   falls back to `eks.KubernetesVersion.of("<minor>")`, which renders the same
   `AWS::EKS::Cluster` `Version`, and `tests/test_regional_stack.py` asserts
   the synthesized template carries the `cdk.json` minor either way. Do not
   bump `aws-cdk-lib` just to get the enum member.
5. kubectl pins — bump to a patch of the new minor in the two committed spots,
   staying within one minor of the cluster:
   - `lambda/helm-installer/Dockerfile` — the `dl.k8s.io/release/...` URL and
     the `sha256sum -c` line under it (the checksum for each release binary is
     published alongside it as `<url>.sha256`)
   - `Dockerfile.cli` — `ARG KUBECTL_VERSION` and the two per-architecture
     SHA-256s in that `RUN`'s `TARGETARCH` case (amd64 and arm64, each
     published as `https://dl.k8s.io/release/<version>/bin/linux/<arch>/kubectl.sha256`);
     the build fails closed until all three move together

   No workflow edits are needed: every workflow that installs kubectl derives
   the version and checksum from the installer Dockerfile at runtime
   (`extract_helm_installer_pins` into `GITHUB_ENV`), and
   `test_helm_and_kubectl_pins_live_only_in_the_installer_dockerfile`
   (`tests/test_supply_chain_integrity.py`) fails if a literal workflow pin is
   reintroduced. `lint:pins:consistency` cross-checks the `Dockerfile.cli` ARG
   against the installer pin on every pull request, so a half-done bump fails
   before it merges.
6. Helm pin — if a new Helm is needed for the minor, bump the `get.helm.sh`
   URL and its `sha256sum -c` line in `lambda/helm-installer/Dockerfile` (the
   checksum is published alongside the tarball as `<url>.sha256sum`). That
   `RUN` line is the single source: workflows derive `HELM_VERSION` /
   `HELM_SHA256` from it exactly as with kubectl, guarded by the same test.
7. `.github/workflows/integration-tests.yml` — bump the workflow-level
   `KIND_NODE_IMAGE` env so CI exercises the new control plane; every
   kind-based job reads it from there. Copy the full
   `kindest/node:v<minor>.<patch>@sha256:<digest>` reference from the release
   notes of the pinned `KIND_VERSION`: kind builds node images per kind
   release and re-pushes the same version tag each time, so a tag that
   exists on Docker Hub is not necessarily built for the pinned kind, and a
   tag-only pin names a different image after every kind release.
   `test_kind_examples_smoke_issues_the_shipped_internal_pki` requires the digest form;
   the monthly scan checks the digest still matches the tag (**Docker
   Images**), the tag for a newer patch in the same minor (**CI tooling**),
   and `lint:pins:consistency` fails a pin that lost its digest (the scan's
   **Version consistency** row). Move
   `CALICO_VERSION` and
   `CALICO_SHA256` alongside it to a Calico release whose requirements page
   lists the new minor as tested; the checksum is `sha256sum` over
   `https://raw.githubusercontent.com/projectcalico/calico/<tag>/manifests/calico.yaml`.
8. `.github/config/.trivyignore` — revisit any suppressions tied to the old
   kubectl/helm binaries; several entries clear once the pins move.
9. `tests/test_config_loader.py` and `tests/test_config_loader_validation.py` —
   update the hardcoded default minor.

Nothing to change for the manifest schema gate: `integration:k8s:manifest-schema`
validates against `<kubernetes_version>.0` schemas read from `cdk.json`
(`kubernetes_schema_version()` in `.github/scripts/validate_k8s_manifests.py`),
so step 1 moves it. kubeconform fetches those schemas from
yannh/kubernetes-json-schema, which carries every upstream `vX.Y.0` well
before EKS offers the minor.

### Validating add-on versions

The `EKS_ADDON_*` builds are `-eksbuild.N` releases tied to a specific minor.
Query the ones supported for the new minor (recipe also in
[CONTRIBUTING.md](../CONTRIBUTING.md)):

```bash
K8S_VERSION="1.37"  # the minor you are moving to
for addon in eks-pod-identity-agent metrics-server aws-efs-csi-driver \
             amazon-cloudwatch-observability aws-fsx-csi-driver \
             vpc-cni kube-proxy coredns; do
  echo "=== $addon ==="
  aws eks describe-addon-versions \
    --addon-name "$addon" \
    --kubernetes-version "$K8S_VERSION" \
    --query 'addons[0].addonVersions[0].addonVersion' \
    --output text
done
```

EKS publishes a new build Region by Region over days, us-east-1 first, and
`CreateAddon` fails mid-deploy in a Region that does not publish the pinned
build, so take a build every Region you deploy to lists: add `--region <r>` and
query `addons[0].addonVersions[].addonVersion` for the full list. The monthly
scan proposes only builds that all of `EKS_ADDON_REGIONS` in
`.github/scripts/dependency_scan.py` (us-east-1, us-east-2, us-west-2, eu-west-1
and ap-northeast-1) publish, and notes a newer build only some of them list.

The last three are the mixed-compute add-ons the regional stack creates only
with SageMaker HyperPod on (`docs/HYPERPOD.md`, "What gets deployed"). Their
`computeTypes` in the same `describe-addon-versions` output are the contract:
`vpc-cni` and `kube-proxy` must *not* list `auto` (their DaemonSets stay off
the Auto Mode nodes), `coredns` must list it (its pods run there). The
`kube-proxy` build goes under the new minor's key in
`EKS_ADDON_KUBE_PROXY_BY_MINOR`.

When the `metrics-server` pin moves past the `v0.9` line, re-check which
resource-metrics API versions the new release registers
(`pkg/api/install.go` in `kubernetes-sigs/metrics-server`): `v0.9.x` serves
only `metrics.k8s.io/v1beta1`, upstream `master` also registers `v1` (GA in
Kubernetes 1.37), so a `v0.10.x` build is expected to carry it. The health
monitor and the Job metrics endpoint read the version from
`METRICS_API_VERSION` in `gco/k8s_api_versions.py`; flip it to `v1` in that one
place. `tests/test_k8s_api_versions.py` fails on a `v0.10+` pin while the
constant still says `v1beta1`, as the reminder.

### Version-skew rules

- **kubectl** pins in `Dockerfile.cli` and the helm-installer image must match
  each other and stay within ±1 minor of the cluster (the standard Kubernetes
  skew policy). Enforced by
  `tests/test_integration.py::test_kubectl_versions_follow_eks_skew_policy`.
- **kubernetes Python client**: its major must equal the cluster minor
  (`kubernetes==37.x` ↔ EKS `1.37`) or trail it by exactly one
  (`kubernetes==37.x` on EKS `1.38`). kubernetes-client/python documents that
  a client one version behind the server works for every API the two have in
  common, and GCO uses only GA core APIs, so the one-minor lag is safe while
  upstream has no stable release for the new minor. A client ahead of the
  cluster, or two or more minors behind, fails. Enforced by
  `tests/test_integration.py::test_kubernetes_python_client_matches_eks_version`;
  the lag itself is reported by the monthly dependency scan's **Version
  Consistency** section until the pin is bumped. Closing it is a one-line
  change in `pyproject.toml` (the `kubernetes==` pin appears in the base
  dependencies and in the extras that restate it) and
  `lambda/kubectl-applier-simple/requirements.txt`, plus the container
  re-lock of `requirements-lock.txt`.
- **kubernetes 37.x was a migration, not a pin bump; GCO is on 37.0.3.**
  37.0.0 moved the client to the modern OpenAPI generator (see its
  changelog): the typed API methods validate a `dict` body against strict
  Pydantic models before sending it, and every resource quantity is a strict
  string there, so a user Job manifest with `nvidia.com/gpu: 1` — which the
  API server accepts, since `Quantity` unmarshals from a JSON number — was
  rejected client-side before any request. The central queue's
  `apply_queued_job` therefore creates its Job through
  `gco.services.manifest_processor.create_job_from_manifest`: the client's
  own `param_serialize` / `call_api` / `response_deserialize` steps, with an
  explicit `Content-Type` (37.x omits it on `create` and `delete`,
  kubernetes-client/python#2782), the body on the wire exactly as the user
  wrote it, and the server's answer decoded as a plain `dict`. The REST and
  SQS submission paths already go through the dynamic client, which never
  validated bodies; the kubectl-applier Lambda keeps the typed methods for
  GCO's own manifests, which `tests/test_kubectl_applier_typed_manifests.py`
  checks against the pinned client's models offline. Single-resource deletes
  now return plain dicts (nothing in GCO reads a delete's result), and
  `ApiException` is imported from its defining module,
  `kubernetes.client.exceptions`. The client ships `py.typed`, and mypy
  follows it: the generated models type `metadata`, `spec` and `status` as
  Optional (a request body may omit them), while on an object the API server
  returns they are never absent, so the services narrow them with
  `gco.k8s_objects.present` (and the `object`-typed answers of the
  custom-objects API with `json_object`) instead of branching on a `None` no
  real response carries. A new access to such a field should do the same;
  `getattr(obj, "field", None)` only hides the type. The client's
  hand-written modules (`config`, `watch`, `dynamic`, the `client.rest`
  transport and `ApiClient.close`) are unannotated and are exempted from
  `disallow_untyped_calls` alone (`untyped_calls_exclude` in
  `pyproject.toml`).
- **The `python-dateutil` floor (2026-11 to 2026-12).** 37.0.2 (2026-11-06) raised its floor to `python-dateutil>=3.0.0` while botocore, through 1.44.15, caps it `<3.0.0`, so GCO stayed on 37.0.1 for a month.
  37.0.3 (2026-11-18) relaxed the floor back to `python-dateutil>=2.8.2` "so the client can be installed alongside applications that use botocore" (its changelog), and GCO moved to it in 2026-12.
  If a later release raises the floor again, hold the client the same way and record it here.

### Deploy and verify

1. Run the guard tests first — they catch a partial bump immediately:

   ```bash
   pytest tests/test_integration.py tests/test_config_loader.py \
     tests/test_config_loader_validation.py
   ```

2. Deploy to a non-production account/region and confirm the cluster reaches
   the new version and every add-on reconciles.
3. Watch the first NodePool scale-up so a new node image / add-on combination
   does not regress GPU or EFA scheduling.
4. Roll out to remaining regions once non-prod is healthy.

## Refreshing base-image security patches

The container images pull OS security patches at build time behind a
hand-bumped epoch ARG that busts the CI layer cache. Bump the date to force a
rebuild that pulls the latest fixes. The dependency scan flags an epoch older
than 45 days; Trivy's container scan is the backstop.

- `APT_SECURITY_EPOCH` (Debian images): `Dockerfile.cli`, `Dockerfile.dashboard`
  and `service_images/Dockerfile.service`, whose one builder stage serves all six
  service images.
- `DNF_SECURITY_EPOCH` (Amazon Linux 2023): `lambda/helm-installer/Dockerfile`
  and `lambda/tls-certificate-manager/Dockerfile`.

Set the ARG default to today's date (`YYYY-MM-DD`), rebuild, and re-run the
container scan to confirm the previously flagged packages are gone.

## Renewing CVE suppressions

`.github/config/.trivyignore`, `.github/config/.pip-audit-ignore` and `.github/config/.npm-audit-ignore` entries each carry an `exp:YYYY-MM-DD` marker and a justification.
The rules:

- The dependency scan surfaces entries expiring within 30 days so you can act early; the CI validators hard-fail a build on the expiry date itself.
- `check_npm_audit.py` also fails on a stale `.npm-audit-ignore` entry, one the audited graph no longer reports, so drop an entry in the change that clears its finding.
- When an entry is due, re-check upstream. Drop it if the fix has shipped
  (and bump whatever pin carries the fix); otherwise extend the date with a
  fresh justification — never extend blindly.
- To see which `.trivyignore` entries still match a finding, build every image the container scan builds (`python -m gco.service_images --github-matrix` lists them) and scan each with the CI-pinned Trivy, the flags of `security:trivy:container-scan` and `--show-suppressed`, which lists each suppressed finding with the file that suppressed it.
- Keep the files short. A growing ignore file is a smell.

## Reviewing TLS security policies

GCO names its TLS settings in three places. Review them when AWS announces new
security policies, and when a base image changes its OpenSSL major or minor
version:

- **The internal ALB listener.** `sslPolicy` in
  `lambda/kubectl-applier-simple/manifests/post-helm-gateway.yaml`
  (`ELBSecurityPolicy-TLS13-1-3-PQ-2025-09`), which the live release
  validation expects too (`LISTENER_SSL_POLICY` in
  `scripts/live_release_validation/checks/alb_tls.py`).
  `aws elbv2 describe-ssl-policies --names <policy> --region <region>` shows
  whether a Region has a policy.
- **The API Gateway policies.** `gco/api_gateway_tls.py` names the Regional
  and edge-optimized policies. No list of Regions needs maintaining: before a
  deploy, `cli/stacks/api_tls.py` asks API Gateway whether each Region accepts
  its policy, and a refusal stops the deploy with API Gateway's answer.
- **The key exchange groups.** `lambda/tls-shared/openssl.cnf`, which
  `python -m gco.lambda_shared_sources --write` copies to the three
  request-path Lambdas, and `BACKEND_TLS_GROUPS` in
  `lambda/inference-streaming-proxy/index.mjs`; a test holds the two lists
  equal. `integration:lambda:imports` and `integration:docker:inference-proxy`
  fail when a base image's OpenSSL stops offering X25519MLKEM768.

Python 3.15 adds `ssl.SSLContext.set_groups()`, which names key exchange
groups (post-quantum ones included) and the key shares a client sends,
`ssl.SSLSocket.group()`, which returns the group a connection negotiated, and
`ssl.SSLContext.set_ciphersuites()` for TLS 1.3 cipher suites. When GCO moves
to 3.15 (held; see [Python 3.15](#python-315)),
the request-path Lambdas can name their groups in code instead of shipping
`openssl.cnf`, and the key exchange checks can read the negotiated group
instead of inferring it.

## Routine dependency bumps

The monthly [`deps-scan`](../.github/CI.md#dependency-scan-script) issue lists
every surface that has drifted (Python packages, npm graphs, Docker images,
Helm charts, EKS add-ons, accelerator catalog/NodePool policy, CI tooling, and
more), grouped with an urgency hint and per-row links to the upstream source.
The workflow keeps one rolling issue open while drift exists, then posts a
dated resolution comment and closes it automatically only after a complete
clean scan with no explicitly skipped checks.

To generate that same list yourself — before the monthly run, or to confirm a
bump landed — run [`gco deps scan`](CLI.md#gco-deps-scan) from a checkout's root
(`--nodepools-only` for just the accelerator-catalog and NodePool freshness
check, `--report <path>` to keep the markdown). It runs the same scanner the
workflow does, so it needs the same tooling on `PATH` and AWS credentials for
the sections that query AWS; anything unavailable is reported as skipped rather
than silently passed. The equivalent MCP tool is `deps_scan`.

To act on the report:

1. Follow the report's **Ref** links to review changelogs for breaking changes.
   A **Docker Images** row names every spelling the repository uses for the image (a Docker Official Image and its Amazon ECR Public `docker/library` mirror are one image), so move every copy together.
   Its **Newest in its line** column is the newest tag in the pin's own major.minor line and variant: take that patch when the line itself is held (Python by `.python-version`, MariaDB on its long-term release), and record why the newest overall waits.
2. Update the exact version in `pyproject.toml`, the relevant `package.json`, a
   manifest, `charts.yaml`, or the pinned `*_VERSION` env/ARG value. An image
   pinned by tag and digest (the scanner and linter `*_IMAGE` values in
   `security.yml` and `lint.yml`, the semgrep job container, the Floci
   emulator) moves both halves: the new tag and that tag's manifest-list
   digest (`skopeo inspect --raw docker://<image>:<tag> | sha256sum`). A
   **committed digest does not match the tag** row means upstream re-pushed
   the tag; find out what changed before refreshing the digest. Before
   moving a scanner or linter image, run the new image the way its job runs
   it against a clean export of the checkout (`git archive HEAD`), because a
   release can add a rule or change which files it parses: hadolint v2.15
   added DL3066 and KICS v2.2 began reading `Dockerfile.*` names
   (2026-12). The TLS
   sidecar's Python image (`ENDPOINT_TLS_PROXY_IMAGE` in
   `gco/services/inference_monitor_tls.py`) and the Slurm smoke Job's copy of
   it move together, tag and digest: `lint:pins:consistency` fails while they
   differ. A default
   image (the vLLM, SGLang and Triton serving images, the Python, BusyBox,
   CUDA and Neuron monitor images of the example Jobs, and the PyTorch, Ray
   and MariaDB images) is one edit of `gco/stacks/default_images.json`
   followed by `python scripts/sync_image_refs.py --write`, which moves every
   copy in the examples, manifests, docs, demo and docstrings to the new tag;
   `tests/test_default_images.py` fails while one is left behind. For vLLM,
   the `mooncake-image` workflow then runs the image contract tests against
   the new tag. PyTorch moves with the Kubeflow Trainer chart, Ray also needs
   its `spec.rayVersion`, and MariaDB upgrades the deployed accounting
   database ([CONTRIBUTING.md](../CONTRIBUTING.md#bumping-a-default-container-image)).
   The DCGM exporter in `50-dcgm-exporter.yaml` is pinned by tag, and the GPU dashboard reads its metrics by DCGM field name.
   When a release renames fields, add them to `RENAMED_DCGM_FIELDS` in `tests/test_dcgm_exporter_metrics.py`, move the counter file and the dashboard, and check the manifest's `config.yaml` and counter file offline with the new image's `dcgm-exporter config validate`.
   Some rows are held on purpose, each for a reason recorded in [Holding a dependency back](#holding-a-dependency-back): the report lists them under **Held Updates**, not as updates.
   A **Python Packages** or **npm Packages** row proposes the newest release that is at least seven days old (`DEPS_SCAN_COOLDOWN_DAYS`, the `cooldown` Dependabot keeps in `.github/dependabot.yml`), so a release that turns out broken or compromised in its first days is not pulled in; a newer one still inside that week is named beside it.
   A pin whose newer releases are all younger is **cooling down**: it is listed under **Cooling Down**, not counted as an update, and a later scan proposes the release once it is old enough.
   Take a younger release by hand only for a fix you need now, and say why in the pull request.
3. Regenerate the lock that belongs to the changed graph:
   - Python: regenerate `requirements-lock.txt` with the supported container
     workflow documented below.
   - Root npm tooling: run
     `npm install --save-dev --save-exact --ignore-scripts --no-audit --no-fund <package>@<version>`.
   - Streaming Lambda: run
     `npm --prefix lambda/inference-streaming-proxy install --save-exact --ignore-scripts --no-audit --no-fund <package>@<version>`.
4. Reconcile any **Version Consistency** rows so every copy of a pin agrees:
   `python3 .github/scripts/check_version_pins.py` lists them, and
   `lint:pins:consistency` fails the PR until they agree.
5. Run the affected checks and open a PR; CI independently audits both npm
   graphs and rejects lock, runtime, or dependency-management drift.
6. Tell operators what the bump does to a running deployment, under `### Unreleased` in `docs/UPGRADING.md`.
   A routine bump, one that needs nothing from them, is a row in that group's `#### Component updates` table: the component, the old and new versions, and what the next deploy does.
   A bump gets a note of its own when the operator must act, can lose data or cannot roll back, will see downtime, or when a behavior they rely on changes, such as the MLflow database migration, launch flags an image removes, or a changed IAM policy ([CONTRIBUTING.md → Release Notes for Running Deployments](../CONTRIBUTING.md#release-notes-for-running-deployments)).
   `unit:cli:upgrade-compat` fails while a deployed pin the bump moved is not named there, and its log lists each one with a row to complete; `python3 .github/scripts/check_release_note_pins.py --old-tree <worktree of the newest release> --suggest` prints the same rows locally ([.github/CI.md → Release notes name every deployed pin](../.github/CI.md#release-notes-name-every-deployed-pin)).

### Holding a dependency back

A newer version the project has decided not to take yet is a hold.
Its reasoning stays here, under one heading per hold below.
[`.github/config/dependency-holds.yaml`](../.github/config/dependency-holds.yaml) is the index the scan reads: one entry per held row, naming the surface's title, the row's subject (its first field as the findings JSON has it), the held version, a one-sentence reason and clearing condition, a link to the heading here, and a `review_by` date.
The held version is a prefix of the version the row offers that ends on a version boundary, so `3.15` holds 3.15, `3.15.3-slim` and `3.15rc1`, but not `3.150`.
A row a hold covers moves to the report's **Held Updates** table: it no longer counts as an update of its surface or towards `has_drift`.
The workflow opens, refreshes and closes the rolling issue on `has_drift` and `scan_complete` alone, so the issue closes once a complete scan finds only held rows.
A row that also offers a version the hold does not cover, such as a Docker image whose **Newest in its line** is a patch to take, stays in its section, and the held table notes the hold.

- To add a hold, write its reasoning under a heading here and add an entry that links to it, with `review_by` about a month out.
- To extend a hold, re-check its reason when the scan reports it expired: after its `review_by` date a hold stops applying, its rows are drift again, and the report's **Dependency Holds** section says it expired.
  Then take the bump, or move `review_by` and record the fresh evidence here.
- To retire a hold, take the bump and delete the entry and its heading.
  The **Dependency Holds** section reports a hold that matches no row of a complete scan as stale, and an entry the scan cannot read as a hold.

`tests/test_dependency_holds.py` checks the file's schema, dates, surfaces and links on every pull request.
It never compares a date with today, so an expired hold shows up in the monthly report, never as a failing `main`.

#### Python 3.15

The scan's **Python Release** and **CDK Enum Constants** rows offer Python 3.15 and `Runtime.PYTHON_3_15`, but `cel-expr-python` 0.1.4, which the admission-policy tests use to run the shipped CEL, publishes wheels only for CPython 3.10 to 3.14 and no source distribution; every other compiled package in the lock has 3.15 wheels at its latest release.
The request for 3.15 wheels upstream ([cel-expr/cel-python#114](https://github.com/cel-expr/cel-python/issues/114)) was still open on 2026-12-14.
Two other CEL packages were checked as replacements and rejected: `cel-python` 0.5.0 (pure Python) evaluates three expressions differently from what `tests/_cel.py` pins and has no type checker, and `common-expression-language` 0.10.0 publishes 3.15 wheels only for Linux x86.
Either would weaken the tests that prove the admission policies.
`.python-version`, `LAMBDA_PYTHON_RUNTIME` and the Python base images stay on the 3.14 series until a `cel-expr-python` release ships 3.15 wheels.
Held since 2026-11-30 for the images: the `python` default image, the TLS sidecar and the Slurm smoke Job stay on the newest 3.14 patch (`3.14.11-slim`), and the **Docker Images** row for `python` still offers a newer 3.14 patch when one ships.

#### MariaDB 13

Held since 2026-11-30: MariaDB stays on the 11.8 long-term line (`11.8.10`, supported until 2028-06).
13.x is a short-term line; the next long-term line, 12.3 (`12.3.4`, until 2029-06), is a major upgrade of the deployed accounting database on the same deploy that converts its schema for slurmdbd 26.11, and it has not been shown to work yet.
Take it once MariaDB 12.3 has started with `MARIADB_AUTO_UPGRADE` on a data directory that MariaDB 11.8.10 and slurmdbd 26.11 wrote, and slurmdbd 26.11 then serves `sacct` from it.

#### PyTorch 2.16

Held since 2026-12-22: the `pytorch` default image stays on `2.15.0-cuda13.4-cudnn9-runtime`.
It is the image of the `torch-distributed` runtime the pinned `kubeflow-trainer` chart ships, and Kubeflow Trainer v2.4.0 (the newest release) and its main branch still ship 2.15.0 there; `validate_helm_charts.py` fails while the pin and the runtime differ.
Take 2.16 with the first `kubeflow-trainer` chart whose `torch-distributed` runtime ships it.

#### pyarrow 27

Held since 2026-12-22: `pyarrow` stays on 26.0.1, because `streamlit` 1.69.0, the dashboard's pinned release, requires `pyarrow` below 27, and `pip-compile` cannot resolve both.
Take 27 with the first `streamlit` release whose requirements allow it.

#### Aurora PostgreSQL 17.12

Held since 2026-12-22: Aurora PostgreSQL stays on 17.11 (`AURORA_POSTGRES_VERSION`).
The scan holds this one by itself, with no registry entry: it proposes only a minor that cfn-lint at `CFN_LINT_VERSION` and the locked aws-cdk-lib's template validation both list, and reports a newer one RDS alone lists under **Held Updates**, naming what blocks it and, when one exists, the first cfn-lint release that lists it.
RDS lists 17.12 in every Region, but neither cfn-lint 1.64.0, the newest release and the version `unit:cdk:partitions` pins, nor the template validation the locked aws-cdk-lib runs at synth lists it, so cfn-lint's E3690 and `CloudFormation-Validate::E9006` on the cluster's `EngineVersion` fail the nag and partition jobs.
Take it with the first cfn-lint and aws-cdk-lib releases that list 17.12, moving `CFN_LINT_VERSION` in `.github/workflows/unit-tests.yml` in the same change.

### Charts whose CRDs the installer owns

Helm installs a chart's `crds/` only on a first install, so the helm installer applies some CRDs itself before the chart's `helm upgrade --install` and migrates the stored versions of others ([lambda/helm-installer/README.md](../lambda/helm-installer/README.md#createupdate)).
Every chart with `skip_crds: true` in `charts.yaml` has its `crds/` replaced by the bundles `CHART_CRDS_DIRECTORY_BUNDLES` names for it in `lambda/helm-installer/handler.py`.
Bumping one of these charts moves its pins in `handler.py` or `charts.yaml` in the same change:

- `aws-load-balancer-controller`: `LBC_CRDS_CHART_VERSION`, and in `PINNED_GATEWAY_CRD_BUNDLES` the `aws-lbc-gateway` bundle, the controller tag's `config/crd/gateway/gateway-crds.yaml`, and in `PINNED_LBC_CRD_BUNDLES` the tag's `helm/aws-load-balancer-controller/crds/crds.yaml`; the chart's `crds/` holds those two files.
  The `gateway-api-standard` bundle in `PINNED_GATEWAY_CRD_BUNDLES` is not in the chart: it moves to the Gateway API release the controller's `go.mod` requires.
- `kube-prometheus-stack`: `PROMETHEUS_OPERATOR_CRDS_CHART_VERSION`, `PROMETHEUS_OPERATOR_VERSION` (the chart's `appVersion`) and the size and SHA-256 of each file in `PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES`, the Operator release's `example/prometheus-operator-crd/` files.
- `kubeflow-trainer`: `JOBSET_CRDS_CHART_VERSION`, `JOBSET_VERSION` (the `appVersion` in the chart's `charts/jobset/Chart.yaml`) and `PINNED_JOBSET_CRD_BUNDLES`, the JobSet release's `charts/jobset/crds/jobset.x-k8s.io_jobsets.yaml`, with its `controller-gen.kubebuilder.io/version` annotation as the marker release validation reads.
- `kuberay-operator`: `KUBERAY_CRDS_CHART_VERSION` and the size and SHA-256 of each file in `PINNED_KUBERAY_CRD_BUNDLES`, the tag's `helm-chart/kuberay-operator/crds/ray.io_<plural>.yaml`.
- `kueue`: `stored_version_migration.served_versions`, the versions every `kueue.x-k8s.io` CRD of the chart serves.

Take each file from the upstream tag, check it is the chart's file byte for byte, and record its size and SHA-256 from the downloaded bytes (`curl -fsSL <url> | wc -c` and `| shasum -a 256`).
The pins live only in `handler.py`, and the installer image carries the files: its build runs `bake_crd_bundles`, which downloads every bundle of `ALL_PINNED_CRD_BUNDLES` and runs the installer's checks on it, and the installer reads them from the image (`GCO_CRD_BUNDLE_DIR`) instead of GitHub.
So a bump edits no other file: the next deploy rebuilds the image, because the asset hash covers `handler.py`, and a pin whose file cannot be downloaded or fails its checks fails that image build, not the installer on a cluster.
A new pin tuple goes into `ALL_PINNED_CRD_BUNDLES` too; `tests/test_helm_installer_baked_crds.py` fails until it does.
If a CRD stops serving a version the cluster has objects stored at, the bump also needs a stored-version migration first, as Kueue's.
The load balancer controller's, KubeRay's and JobSet's CRDs carry no release marker (JobSet's controller-gen annotation can be shared by other releases), so their bundles set `match_live_schema`: release validation compares each live CRD's versions and every keyword of its schemas except descriptions with the pinned file.
`tests/test_helm_installer_prometheus_crds.py`, `tests/test_helm_installer_jobset_crds.py` and `tests/test_helm_installer_lbc_kuberay_crds.py` fail while `charts.yaml` names another chart version than the pins.
`validate_helm_charts.py --mode online` (`integration:helm:charts-valid`) pulls these charts and fails while a CRD file the chart bundles differs from its pin (kube-prometheus-stack's files may add only their one-line source comment), the sets of CRDs or files differ, the `appVersion` names another release, or a Kueue CRD serves other versions than `served_versions`.
It also renders every chart in `charts.yaml` with its values, with and without `--include-crds`, and fails when a chart would install a CRD from a `crds/` directory (its own or an enabled subchart's) unless the chart sets `skip_crds: true` and its `CHART_CRDS_DIRECTORY_BUNDLES` hold exactly those CRDs, so a chart that starts shipping `crds/` fails CI before it reaches a cluster.

Python dependencies are intentionally not tracked by [Dependabot](https://docs.github.com/en/code-security/dependabot) — they are
pinned through `requirements-lock.txt` with `pip-compile` and reviewed
deliberately. GitHub Actions, Docker base images and both repository-owned
npm graphs *are* tracked by Dependabot, batched into a weekly and a monthly
pull request; see [Dependabot](../.github/CI.md#dependabot) for the split.

## Refreshing the Bedrock default model

GCO's two optional, advisory Bedrock features — Mission sampling (`gco mission
...`) and the capacity advisor (`gco capacity ai-recommend` / `predict` and the
`ai_recommend` MCP tool) — default to **Anthropic Claude Opus 5.6** through its
global cross-Region inference profile (`global.anthropic.claude-opus-5-6`). The
model id and reasoning preference have one checked-in source: `cdk.json`
`context.bedrock`, whose stock `generation_reasoning.effort` is `high` (Opus 5.6
always thinks adaptively; the effort level is its only reasoning control). Mission
sampling and the capacity advisor resolve both
values through the lightweight `gco.bedrock` module; the same file is shipped
as package data for installed CLI/MCP use. The consistency test guards the
compatibility aliases, reasoning translation, packaging, inference-profile
shape, and captured default-model fixture.

Because it is an Anthropic model, the default additionally requires the one-time
[Anthropic first-time-use form](CUSTOMIZATION.md#accepting-the-anthropic-first-time-use-form)
on the account. Bedrock answers `FTUFormNotFilled` until it is submitted. GCO
raises `BedrockFTUFormNotAcceptedError` for that code rather than degrading to a
deterministic fallback, so a missing form surfaces as an actionable error on
every path that reaches Bedrock.

`gco.bedrock` translates the canonical effort into whichever reasoning dialect
the default model speaks:

| Default model family | Converse fields | Inference controls dropped |
|----------------------|-----------------|-----------------------------|
| Claude adaptive thinking (Opus 4.6+, Sonnet 4.6, Mythos/Fable) | `thinking.type=adaptive` + `output_config.effort` | `temperature`, `topP`, `topK` (removed from Opus 4.7 onward) |
| Nova 2 | `reasoningConfig.maxReasoningEffort` | `maxTokens`, `temperature`, `topP` — at `high` effort only |

The adaptive-thinking model list is enumerated in `gco/bedrock.py` rather than
pattern-matched, because pre-4.6 Claude models reject `adaptive` and need the
legacy `enabled` + `budget_tokens` form; an unlisted default therefore receives
no reasoning fields rather than a guessed request shape. Reasoning tokens are
billed as output tokens and high effort can materially increase cost and
latency. Explicit model overrides keep their existing inference controls and do
not inherit the default's reasoning fields.

Because it is a deployment configuration value — not a `pyproject.toml` entry,
a Dockerfile `FROM`, or a manifest image — Dependabot never sees it. The monthly
[`deps-scan`](../.github/CI.md#dependency-scan-script) closes that gap: its
**Bedrock default model** check reads each managed `cdk.json` context value and
flags a newer release **in the same model family**—a future global Claude Opus,
OpenAI GPT, or Moonshot AI Kimi release, never a jump to a different scope,
tier, or provider (that is a choice, not drift).
The family is read from the profile id, so a tier is a different family only when Bedrock spells it into the id (`nova-pro` against `nova-lite`).
`global.moonshotai.kimi-k3.1` is therefore reported against the `kimi-k3` default: Bedrock's own metadata calls it Kimi K3.1 (the `get-foundation-model` model name and the profile name "Global Moonshot AI Kimi K3.1"), and only its model card adds the "Pro - Highspeed" tier and the higher price.
Check the model card's tier and price before adopting a flagged release. The generation keys
(`mission_default_model_id`, `capacity_advisor_default_model_id`) and Autopilot
session keys (`claude_code_default_model_id`, `codex_default_model_id`,
`opencode_default_model_id`) compare against system-defined inference profiles
in `us-east-1`;
`embedding_model_id`—Mission memory's text-embedding model, resolved through
`gco.bedrock.get_default_embedding_model_id()`—is a plain foundation model, so
it compares against `bedrock list-foundation-models --by-output-modality
EMBEDDING` instead. Family derivation tolerates all three revision shapes
Bedrock ships (`-vMAJOR:MINOR`, a bare `-vMAJOR`, and no suffix at all), and a
single-letter generation marker such as Kimi's `k3` folds like a number, so one
model line stays one family and a `kimi-k4` release is reported as drift
against the Kimi K3 default. The check needs AWS credentials via OIDC; without
them the scan skips it with a noted reason, so a credential-less run is not a
false "up to date".

The same section reads each default's lifecycle, because a model can stop
working while it is still the newest of its family: `aws bedrock
get-foundation-model` on the default's foundation model (an inference
profile's base model, `global.anthropic.claude-opus-5-6` read as
`anthropic.claude-opus-5-6`), `modelDetails.modelLifecycle`. A model Bedrock
lists as `LEGACY` still answers until its end of life, and from its public
extended access date at higher prices; the report gives it an act-soon row
with each date Bedrock gives and the action, to move the default to an
`ACTIVE` model before the end of life. A model past its end of life, which
Bedrock refuses with `ResourceNotFoundException` ("This model version has
reached the end of its life"), is an act-soon row to move it now, and a
lookup that fails leaves the scan incomplete. An AWS CLI whose service model
predates the lifecycle times prints the status alone (AWS CLI 2.32.2 does), so
the row then says Bedrock gives no dates; the console's model catalog or a
newer CLI has them. The OIDC role's `bedrock:GetFoundationModel` grant covers
the read.

When the scan flags a newer same-family model (or you decide to move the default
deliberately):

1. Change the flagged `cdk.json` key. The two Converse generation defaults—
   `context.bedrock.mission_default_model_id` (Mission sampling) and
   `context.bedrock.capacity_advisor_default_model_id` (capacity advisor)—share
   `context.bedrock.generation_reasoning.effort`, so review that effort and the
   sibling generation key together. Treat the three Autopilot session defaults
   independently: `context.bedrock.claude_code_default_model_id` should remain
   a Claude model, `context.bedrock.codex_default_model_id` should remain
   a Codex-compatible OpenAI profile and must be reviewed with
   `context.bedrock.codex.reasoning_effort`, and
   `context.bedrock.opencode_default_model_id` may be any Bedrock model OpenCode
   can drive through Converse tool calling (the shipped Kimi K3 profile reasons
   on its own, so it has no effort sibling). When the OpenCode default moves to
   a line OpenCode's models.dev catalog does not list yet, add its model card to
   `_OPENCODE_BEDROCK_MODEL_METADATA` in `cli/autopilot.py` so context
   compaction and cost reporting stay accurate (an undeclared line still
   launches with a status-only declaration). If the new line rejects a Converse
   sampling control, add it to the enumerated allowlists in `gco/bedrock.py`
   the way Kimi K3's `temperature` rejection is recorded. The stock values are
   system-defined **global inference profiles**; global profiles can route
   worldwide and are unsuitable when a geography boundary is required. Use an
   appropriate geography-scoped profile (`us.` / `eu.` / `jp.` / etc.) where
   data residency requires it. If a new generation model speaks a reasoning
   dialect GCO does not yet translate, add it to the dialect dispatch in
   `gco/bedrock.py`; if a new Codex model supports a different effort set,
   update the strict Codex configuration contract instead of carrying an
   unreviewed value forward.

   Update the intentionally independent `_EXPECTED_MISSION_MODEL_ID`,
   `_EXPECTED_CAPACITY_ADVISOR_MODEL_ID`, `_EXPECTED_CLAUDE_CODE_MODEL_ID`,
   `_EXPECTED_CODEX_MODEL_ID`, `_EXPECTED_CODEX`, `_EXPECTED_OPENCODE_MODEL_ID`,
   `_EXPECTED_FIXTURE_NAME`, `_EXPECTED_CODEX_FIXTURE_NAME`,
   `_EXPECTED_OPENCODE_FIXTURE_NAME`, and generation-reasoning pins in
   `tests/test_default_bedrock_model_consistency.py` as applicable. Those
   assertions are not runtime defaults, but they make every model, fixture, and
   reasoning change explicit in review. Update the exact shipped Codex and
   OpenCode models, `xhigh` effort, Mission-compatibility models, and
   fixture-path literals in `docs/AUTOPILOT.md` at the same time; that guide is
   the authoritative user-facing contract and must not describe the previous
   reviewed values.
2. When the Mission, Codex, or OpenCode default moves, capture a genuine
   fixture for the exact profile id:
   `python3 scripts/capture_scaffold_fixtures.py --model <id> --region us-east-1`.
   The canonical directive set makes three paid calls; high reasoning can make
   the run substantially slower and more expensive. Mission's fixture proves
   its default sampling path; the Codex and OpenCode fixtures prove those
   profiles remain valid explicit Mission overrides. A capacity-advisor-only or
   Claude-Code-only move needs no re-capture.
3. Run the Mission, capacity, Autopilot, fixture-replay, and default-consistency
   suites, then open a PR. The consistency guard proves every consumer accessor
   and the dependency scanner still resolve the same `cdk.json` values.

The Codex default moved to `global.openai.gpt-6.2-sol` on 2026-12-01.
Mission refused its first two captures (2026-11-30) with `tool_name_reference_not_statically_allowlisted`, and the second showed the cause was GCO's validator, not the model: the `search_inference_docs` predicate pinned `r.get('tool_name') == 'find_docs'` and then scanned that one result's fields with `r.items()`, and the validator refused every `.items()` call in a predicate that reads `tool_results`.
The validator now accepts a read of one result that runs only after a literal tool-name pin on it, and the third capture passed all three directives (`tests/fixtures/scaffold_responses/global_openai_gpt_6_2_sol.json`).
Codex 0.171.0 and later list 6.2 Sol with `xhigh`, so the effort stays.

The Mission, capacity-advisor and Claude Code defaults moved from `global.anthropic.claude-opus-5-5` to `global.anthropic.claude-opus-5-6` on 2026-12-22.
Opus 5.6 took adaptive thinking with `output_config.effort` and refused `thinking.type = "disabled"`, `temperature` and `topP`, so it joined both Claude allowlists in `gco/bedrock.py`, and its Mission capture passed all three directives (`tests/fixtures/scaffold_responses/global_anthropic_claude_opus_5_6.json`).
Held on 2026-11-30, and again on 2026-12-22 (the scan lists it under **Held Updates** until it moves; see [Holding a dependency back](#holding-a-dependency-back)):
`global.moonshotai.kimi-k3.1` (Kimi K3.1 Pro - Highspeed) was throttled on its first call because the validation account's tokens-per-minute quota for it is 0, so the OpenCode default stays on `global.moonshotai.kimi-k3` until the quota is raised.
When it moves, add `moonshotai.kimi-k3.1` to the Moonshot `temperature` allowlist in `gco/bedrock.py` (models.dev marks it `temperature: false`).
Its list price is a third higher than K3's, and AWS documents a Converse failure when earlier turns' reasoning is replayed.

The scan also tracks `context.vector_store.embedding_model_id` — the workload
RAG corpus's deliberately independent embedding model — through the same
foundation-model lookup. Its remediation is heavier: adopting a newer model
means re-ingesting the corpus (`gco vector ingest`), because stored vectors
are only comparable to vectors from the model that wrote them.

When the flagged key is `context.bedrock.embedding_model_id`, treat the row as
a planning signal rather than a routine bump: vectors are only comparable to
vectors produced by the same model, and every Mission-memory item records its
`embedding_model_id` for exactly this reason. Adopting a newer embedding model
means re-embedding existing items (or segregating old and new vectors) before
changing the pin, and updating `_EXPECTED_EMBEDDING_MODEL_ID` in
`tests/test_default_bedrock_model_consistency.py` alongside the `cdk.json`
value.

Picking a *different* model—for regulatory, data-residency,
model-governance, or cost reasons, or to avoid the Anthropic FTU form—rather
than tracking a newer release in the existing Claude, OpenAI, or Kimi family is
an operator choice, not routine maintenance. Generation override paths live in
[Bedrock Model Selection](CUSTOMIZATION.md#bedrock-model-selection); Autopilot's
per-engine precedence and reasoning behavior live in
[Autopilot](AUTOPILOT.md#choosing-a-model-and-reasoning). Mission and the
capacity advisor are advisory: when no model is reachable Mission falls back to
deterministic templates and the advisor surfaces a clear error, so a stale pin
never blocks core orchestration. An Autopilot session instead reports the
selected engine/model access failure directly.

## Maintaining the MCP server

The in-tree MCP server (`gco_mcp/`) exposes the docs, example manifests, and
`gco` operations to agents. A few catalogs must stay in sync with the rest of
the repo or CI fails — most of this is "when you add X, register it in Y":

| When you… | Update | Guard |
|-----------|--------|-------|
| Add a `docs/*.md` guide | `DOC_METADATA` in `gco_mcp/resources/docs.py` and the human index in `docs/README.md` (keep `topics` from the existing small vocabulary; every `related` entry must reference a real key) | `tests/test_mcp_docs_index.py`, `tests/test_documentation_consistency.py` |
| Add an `examples/*.yaml` manifest | `EXAMPLE_METADATA` in `gco_mcp/resources/docs.py` | `find_examples` discovery |
| Add a package README meant for agents | `PACKAGE_DOC_METADATA` in `gco_mcp/resources/docs.py` | `tests/test_mcp_docs_index.py` |
| Add a normative root document | The root Markdown file, `ROOT_DOC_METADATA`, a static `docs://gco/{name}` resource, and `docs_index()` in `gco_mcp/resources/docs.py` | `tests/test_mcp_docs_index.py`, `tests/test_mcp_server.py`, `tests/test_mcp_integration.py` |
| Add or rename an MCP tool | the Tool Reference table (and the per-module count) in `gco_mcp/tools/README.md` | `tests/test_docs_coverage.py` |
| Gate a tool behind a feature flag | `gco_mcp/feature_flags.py`, `gco_mcp/resources/self.py`, and the exact tool inventory in `gco_mcp/README.md` | `tests/test_mcp_gating_consistency.py` |

Notes:

- **Version** — the MCP server version tracks the project `VERSION` through
  `gco_mcp/version.py`; there is no separate MCP version to bump.
- **Dependency** — `fastmcp` is pinned in `pyproject.toml` and covered by the
  monthly dependency scan (Python packages) and the weekly CVE scan. After
  bumping it, re-run the MCP install smoke (`unit:mcp:install`) to confirm the
  server still launches and registers its tools.
- This guide is itself registered in `DOC_METADATA`, so `find_docs` surfaces it
  to agents — the same step every new guide needs.

### Repository inventory symmetry

Human indexes are executable contracts, not best-effort lists:

| When you… | Update together | Guard |
|-----------|-----------------|-------|
| Add/remove a top-level guide | `docs/*.md`, `docs/README.md`, and MCP metadata when agent-facing | `tests/test_documentation_consistency.py`, `tests/test_mcp_docs_index.py` |
| Add/remove a CLI command module | `cli/commands/*_cmd.py`, `cli/main.py`, `docs/CLI.md` TOC, and `cli/README.md` | `tests/test_documentation_consistency.py` |
| Add/remove a workflow | `.github/workflows/*.yml`, `.github/CI.md`, `.github/workflows/README.md`, `CONTRIBUTING.md`, and the wiki summary | `tests/test_documentation_consistency.py` |
| Add/remove a production image group | `pyproject.toml` `image-*`, its one matching Dockerfile, and `CONTRIBUTING.md` | `tests/test_documentation_consistency.py` |
| Change MCP tool counts | `README.md`, `QUICKSTART.md`, `gco_mcp/README.md`, and `gco_mcp/tools/README.md` | `tests/test_mcp_tool_count_docs.py` |
| Add a row to an inventory that is read by name (package/file inventory tables, the per-module MCP tool tables, the applier manifest tables, the `docs/CLI.md` command groups, a workflow's `Jobs (alphabetical by display name)` roster) | Insert it in alphabetical position (natural order where names carry numbers; files before directories); rosters must also name every job | `tests/test_documentation_alphabetical_order.py` |

## Dependency management policy

GCO pins **every** direct dependency to an exact version and commits a fully
resolved lockfile, so a clean checkout installs the same graph CI ran.

### What is pinned, and where

- Direct Python deps and their extras (`cdk`, `dashboard`, `diagrams`,
  `docs`, `mcp`, `metrics-parquet`, `metrics-tfevents`, `lint`, `typecheck`,
  `test`, `security`, the `metrics` and `dev` umbrellas, and the six
  production `image-*` groups) — exact `==` pins in `pyproject.toml`, each
  written once for each way the project is installed. The `image-*` groups
  name their packages without versions and take them from the lock; see
  [One pin per package](../CONTRIBUTING.md#one-pin-per-package).
- The Python build backend — an exact `==` pin in `pyproject.toml`
  `[build-system] requires` (setuptools). pip resolves it inside build
  isolation, so it never appears in the runtime environment or the lock;
  the monthly scan compares the pin against PyPI and flags any entry that
  is not an exact pin.
- The full Python transitive closure — `requirements-lock.txt`, generated by
  `pip-compile`.
- The Python Lambda builds that install packages (the `kubectl-applier-simple`
  package and the `helm-installer` and `tls-certificate-manager` images) —
  exact `==` pins of their direct dependencies in each Lambda's
  `requirements.txt`, installed with `requirements-lock.txt` as a constraints
  file, as the service images are, so the lock also fixes their indirect
  dependencies. Each pin in every `lambda/*/requirements.txt` must be in the
  lock at the same version (`tests/test_dependency_pin_consistency.py`;
  `python scripts/sync_lambda_requirements.py --write` copies them), and a
  lock change rebuilds all three (see
  [lambda/README.md](../lambda/README.md#build)).
- Repository development tooling — exact `devDependencies` in the root
  `package.json` with the full graph in the adjacent `package-lock.json`.
- The deployable response-streaming Lambda — exact `dependencies` in
  `lambda/inference-streaming-proxy/package.json` with a separate adjacent
  lockfile, so development tools cannot enter the production asset.
- Both npm manifests pin `engines.node` and `packageManager`; the monthly scan
  keeps those values aligned with `.nvmrc`, `Dockerfile.cli`, and
  `LAMBDA_NODEJS_RUNTIME` in `gco/stacks/constants.py`.
  A new Node.js major moves all of them together, once `aws-cdk-lib` has the matching `Runtime.NODEJS_<major>_X` and the `jsii` it requires lists that major in its `@jsii/check-node` release table (on an unlisted major every Python synth prints "This software has not been tested with node v...").
  Node.js held on 24 in the 2026-11 bump because aws-cdk-lib 2.275.0 had no `NODEJS_26_X`, and moved to 26 on 2026-11-30 with aws-cdk-lib 2.278.0, which requires jsii 1.143.0, the first jsii that lists Node.js 26.
- Versions that live outside `pyproject.toml` — workflow `*_VERSION` env pins,
  Dockerfile `ARG`s, `lambda/helm-installer/charts.yaml`,
  `gco/stacks/constants.py`, the default container images in
  `gco/stacks/default_images.json`, and the Bedrock models at `cdk.json`
  `context.bedrock.mission_default_model_id`,
  `context.bedrock.capacity_advisor_default_model_id`,
  `context.bedrock.claude_code_default_model_id`,
  `context.bedrock.codex_default_model_id`,
  `context.bedrock.opencode_default_model_id`,
  `context.bedrock.embedding_model_id`, and
  `context.vector_store.embedding_model_id` (see
  [Refreshing the Bedrock default model](#refreshing-the-bedrock-default-model)).
  These are tracked by the monthly scan rather than Dependabot.

No open ranges. Every direct Python and npm dependency uses an exact version,
and each graph commits its resolved lock. If a local install needs a range to
resolve, the environment is dirty — fix the environment, don't loosen the pin.

### Updating a dependency

1. Change the exact pin (`pyproject.toml`, the appropriate `package.json`, a
   manifest, `charts.yaml`, or a `*_VERSION`), reviewing the upstream changelog
   for breaking changes.
2. For an npm dependency, update only its owning graph and adjacent lockfile:

   ```bash
   # Install and verify npm from the exact packageManager pin first.
   python3 .github/scripts/use_pinned_npm.py package.json

   # Root development tooling
   npm install --save-dev --save-exact --ignore-scripts --no-audit --no-fund \
     <package>@<version>

   # Production streaming-Lambda dependencies
   npm --prefix lambda/inference-streaming-proxy install \
     --save-exact --ignore-scripts --no-audit --no-fund <package>@<version>
   ```

   Never copy root tooling into the Lambda graph. Commit both the changed
   manifest and its `package-lock.json`.
3. For a Python dependency, regenerate the lockfile through the container — the
   only supported path, so the result matches CI's Linux resolution:

   ```bash
   docker build -f Dockerfile.cli -t gco-dev .
   docker run --rm -v "$(pwd):/workspace" -w /workspace gco-dev bash -c '
     pip install --quiet "pip==26.3" &&
     pip-compile --no-emit-index-url --strip-extras --all-extras \
       -o requirements-lock.txt pyproject.toml &&
     sed -i "/^gco-cli @ file:/,+1d" requirements-lock.txt &&
     chmod 644 requirements-lock.txt
   '
   ```

   The `pip==26.3` install keeps the resolver on the exact pip CI's `unit:lockfile:freshness` job uses.
   pip-tools 7.7.0 is tested against pip 26.3 and refuses pip before 26.2.2, and the resolver version is part of the reproducibility contract, so review the pin with every pip-tools bump.
   Until 2026-12 it was 25.0.1, which pip-tools 7.6.1 needed because it imported pip internals newer pip had removed.
   It only affects the throwaway container.
   The final `chmod` undoes `sed -i` leaving the file owner-only on a macOS bind mount, which `gco stacks deploy` would refuse.

   pip-compile keeps every pin of the existing lock that still fits and discards one conflicting pin per round, ten rounds by default.
   A bump that forces more companions than that to move fails with "No stable configuration of concrete packages could be found ... after 10 rounds", or with `ResolutionImpossible` when the conflict is a companion's own floor (2026-12: fastmcp 4.2 → py-key-value-aio 0.5 → aiofile 3.12 → caio 0.12).
   Delete the forced companions' lines from the seed lock (the ones named in the "Discarding" lines) and run it again; every other pin stays where it was.

   When the package is one a Lambda `requirements.txt` also pins (`boto3`,
   `cryptography`, `kubernetes`, `PyYAML`, `urllib3`), move that pin in the
   same change: the Lambda builds install against the lock, and pip refuses a
   pin the lock disagrees with.

4. Run the affected checks, then open a PR. CI rejects stale Python or npm
   lockfiles, unmanaged npm graphs, and inconsistent Node/npm/CDK pins.

See [Regenerating the Lockfile](../CONTRIBUTING.md#regenerating-the-lockfile)
for the full rationale, and [Routine dependency bumps](#routine-dependency-bumps)
for acting on a monthly drift report.

### Checking for vulnerabilities

| Layer | What runs | Cadence |
|-------|-----------|---------|
| `security.yml` | bandit, pip-audit, npm audit (every owned graph), Trivy (filesystem + per-image), semgrep, checkov, KICS, trufflehog, gitleaks, [CodeQL](https://codeql.github.com/docs/) (Python + JavaScript) | Every push + PR |
| `cve-scan.yml` | Trivy re-run against fresh CVE databases (source tree and every image), with a rolling issue while it fails | Weekly (Mon 09:00 UTC) |
| `deps-scan.yml` | Version drift across every pinned surface | Monthly |

When a scanner flags a CVE with no upstream fix yet, suppress it with an
expiring entry — see [Renewing CVE suppressions](#renewing-cve-suppressions).

**Automated updates.** Dependabot is scoped to **GitHub Actions, Docker, and
both repository-owned npm graphs** (`.github/dependabot.yml`) in two grouped
pull requests: a weekly `ci-tooling`
batch that merges on green, and a monthly `runtime` batch (the streaming
Lambda's npm graph and the Docker base images) labeled
`live-validation-required`, which goes out with the monthly dependency PR and
its live release validation run. Python stays on
the deliberate `pip-compile` path above. The security workflow runs
`npm audit` independently in every discovered graph, and Advanced Setup CodeQL
analyzes both Python and JavaScript. See
[Dependabot](../.github/CI.md#dependabot) for the rationale.

## Testing and CI hygiene

### Coverage expectation

Python line + branch coverage has an enforced floor of **exact 100%**
(`fail_under = 100` in `pyproject.toml` `[tool.coverage.report]`), applied by
`unit:pytest:core` to the combined shard data.

Coverage is measured from the repository root (`source = ["."]`), so every
authored Python file counts — application packages, Lambda handlers, the CDK
entry point, repo tooling under `scripts/`, `diagrams/`, `service_images/` and
`.github/`, and the client examples under `docs/`. Measuring the root rather
than a hand-kept package list means a new directory is covered by default
instead of silently escaping the floor. `include_namespace_packages = true` is
load-bearing here: without it coverage's unexecuted-file scan stops at any
directory that is not a regular package, so a Lambda handler no test imports
would be invisible and 0% would read as 100%.

Every file inside that surface is at 100%. `[tool.coverage.run] omit` may
exclude only structural files — the test-suite, `__init__.py` markers,
generated or vendored trees, and the byte-identical shared Lambda copies —
and `tests/test_coverage_omit_policy.py` enforces that with coverage's own
matcher, so neither an exact path nor an over-matching glob can quietly excuse
a source file. A new file is covered, not listed.

The dedicated `unit:node:inference-streaming-proxy` job separately
requires **exact 100%** lines, functions, and branches over
`lambda/inference-streaming-proxy/index.mjs` from Node.js 26's built-in V8
coverage (V8 reports no statement metric, so none is claimed). After each
`main` run, `pages.yml` publishes the three HTML reports to GitHub Pages at
`/python-coverage/`, `/bash-coverage/` and `/nodejs-coverage/`, with the
README's coverage badges rendered from the same runs: one per report, led by
their average.

The shell that stays shell (`scripts/install-cli-container.sh`, the client
examples under `docs/client-examples/`, and the PCS and HyperPod node scripts
under `gco/stacks/assets/`) is held to the same exact floor. `unit:bats:shell`
runs the BATS suites under kcov, and `.github/scripts/bash_coverage.py` fails
the job when a line kcov counts in a tracked `*.sh` outside `tests/` never
ran, or when a script is missing from kcov's report. There is no exclusion
list or marker; [`tests/BATS/README.md`](../tests/BATS/README.md#coverage)
lists the shapes kcov cannot credit and how to measure locally. The runnable
blocks of `docs/RUNBOOKS.md` have BATS tests too, without a coverage number.
CI and maintainer tooling is written in Python, under the floor above.

An exact floor leaves no headroom, which is the point: any new uncovered line
or branch fails CI on the pull request that introduced it. Ship new code with
the tests that cover it rather than lowering the floor, adding `pragma: no
cover`, or extending the `omit` list — each of those hides the gap instead of
closing it.

### Test layout

- `tests/` — the pytest suite. Markers are declared in `pyproject.toml`
  `[tool.pytest.ini_options]` (`slow`, `integration`, `unit`, `mission_e2e`,
  `mooncake_image`, `helm_online`, `asyncio`), and `addopts` includes
  `--strict-markers` so a typo'd marker fails instead of silently skipping
  (and `--strict-config` so a typo'd option in that block does too).
  `filterwarnings` turns every `DeprecationWarning` and
  `PendingDeprecationWarning` into a test failure: a dependency announcing
  that an API we call is going away gets fixed when it is announced, not when
  the upgrade removes it. A third-party warning that is not ours to fix gets a
  narrow ignore there, matched on message and module, with a note on where
  upstream stands. See [Gate thresholds](../.github/CI.md#gate-thresholds) for
  the same rule across every other gate.
- Heavy tests are opt-in via env vars so the default run stays fast:
  `GCO_MOONCAKE_IMAGE_TEST=1` (pulls the ~9 GB [vLLM](https://docs.vllm.ai/en/latest/) image) and
  `GCO_HELM_CHART_VALIDATION=1` (needs `helm` + network).
- `tests/BATS/` — Bash tests for the shell scripts that stay shell (the CLI
  container installer, the client examples, the PCS and HyperPod node scripts,
  cluster-access setup), run by the `unit:bats:*` jobs.
- `tests/inference-streaming-proxy/` — native `node:test` coverage for the
  production response-streaming Lambda. Its isolated Node.js 26 workflow runs
  `npm ci` in the Lambda's dependency graph before enforcing exact 100%
  line/function/branch coverage over `index.mjs`.
- Many tests are **guard tests** that pin an invariant so a partial change
  fails loudly — version-skew guards, manifest-shape guards, the docs index,
  the pip-audit-ignore validator, and accelerator catalog/NodePool/watch-list
  synchronization. A guard failure means "you changed things that must move
  together," not "delete the assertion."

### Flaky-test triage

There is no auto-retry wrapper — a flake is treated as a bug, not hidden.

1. Reproduce in isolation: `pytest tests/test_x.py::test_y -x`.
2. If it only fails under the parallel runner, re-run serially to confirm
   ordering/shared-state coupling: `pytest -p no:xdist tests/test_x.py` (the
   heavier jobs use `pytest-xdist -n auto`).
3. Fix the root cause (shared state, wall-clock assumptions, test ordering). If
   a flake can't be fixed immediately, quarantine it with
   `@pytest.mark.xfail(strict=False, reason="<tracking issue>")` rather than
   leaving it to fail intermittently and erode trust in the gate.

### CI pipeline maintenance

- The primary and satellite workflows are documented in
  [`.github/CI.md`](../.github/CI.md) — that file is the single source of truth
  for what each workflow covers.
- **Caches:** `actions/setup-python` keys the pip cache on
  `requirements-lock.txt`; the mypy jobs key `.mypy_cache` on
  `hashFiles('pyproject.toml', 'requirements-lock.txt')`. Both invalidate
  automatically when dependencies change — don't hand-clear them.
- **Runners and tools:** jobs run on GitHub-hosted runners. Every third-party
  action is pinned to an immutable 40-character commit SHA with its exact
  `# vX.Y.Z` tag as the maintenance comment; Dependabot updates both halves.
  Local `./.github/actions/*` references resolve inside the checked-out commit
  and therefore need no external SHA. Hand-installed CI tools — Trivy (the
  `install-trivy` action's `version` default), Helm and kubectl (derived at
  runtime from the `lambda/helm-installer/Dockerfile` pins), and the kind node
  image (`KIND_NODE_IMAGE` in `integration-tests.yml`, pinned by tag and
  digest) — are tracked by the scan's **CI tooling** and **Version
  consistency** rows (and, for the node image's digest, **Docker Images**), so
  a pin that must move in lockstep across files is caught there.
- On an EKS bump the kind `node_image` moves too — see
  [Upgrading the EKS Kubernetes version](#upgrading-the-eks-kubernetes-version).

Pytest configuration lives in **one** place — `pyproject.toml`
`[tool.pytest.ini_options]`. (A top-level `pytest.ini` used to shadow it and
silently take precedence; it was removed and its settings — `asyncio_mode`, the
marker list, `--strict-markers` — merged in. Don't reintroduce a second config
file.)

## Release and deployment

### Versioning

Semantic Versioning (`MAJOR.MINOR.PATCH`). `VERSION` is the source of truth;
`scripts/bump_version.py` mirrors it into `gco/_version.py` and
`cli/__init__.py`, and `pyproject.toml` reads it dynamically
(`version = {attr = "gco._version.__version__"}`). `gco_mcp` reports the same
version, so there is no second number to bump.

The bump also dates the upgrade notes written for the release: in `docs/UPGRADING.md`, a note's first line `Since the release after v<latest tag>.` becomes `Since v<new version>.`, and the note moves from `### Unreleased` into the new release's group.
A line that names an older release belongs to a note merged while the release after it was being cut, so it becomes that release's version, read from the release tags (the release workflow checks out the whole history), and the note joins that release's group.
On a major release the bump moves the groups of every earlier major to `docs/UPGRADING_ARCHIVE.md` and repoints the links between the two guides; a link from another file into those notes fails `tests/test_markdown_links.py` on the release pull request until it names `UPGRADING_ARCHIVE.md`.
How to write a note is in [CONTRIBUTING.md → Release Notes for Running Deployments](../CONTRIBUTING.md#release-notes-for-running-deployments).
`python scripts/bump_version.py` with no argument lists every file it writes.

### Cadence

Releases are cut **on demand**, not on a calendar — ship when a change set
warrants it (the tag history is mostly frequent patch releases). There is no
release train to keep.

### Cutting a release

Actions → **Release** → *Run workflow* → pick `patch` / `minor` / `major`.
Stage 1 (`release.yml`) opens a dedicated version-bump pull request and
pre-dispatches its required CI. After that PR is reviewed and squash-merged,
Stage 2 (`release-publish.yml`) verifies the release commit, creates the
immutable tag, and publishes generated GitHub Release notes. Full steps (and
the manual fallback) are in
[Creating a Release](../CONTRIBUTING.md#creating-a-release).

### Changelog

The changelog is the **auto-generated GitHub Release notes**, categorized by PR
label via `.github/release.yml` (Breaking / Features / Bug fixes / Documentation
/ Dependencies / Other). Every PR must carry the appropriate label; the
checkboxes and `feat:` / `fix:` / `docs:` tokens in
`.github/pull_request_template.md` are reviewer-facing prompts only. There is no
separate `CHANGELOG.md` — the Releases page is the changelog.

### Deploying

The CDK app (`app.py`) synthesizes stacks in dependency order: `GCOGlobalStack`
→ `GCOApiGatewayGlobalStack` → per-region `GCORegionalStack` →
`GCOMonitoringStack` → optional `GCOAnalyticsStack`. Deploy with the CLI:

```bash
gco stacks deploy-all -y            # every stack, in dependency order
gco stacks deploy gco-us-east-1 -y  # a single stack
```

Roll out to a non-production account/region first, watch the first NodePool
scale-up, then promote to the remaining regions — the same staged pattern as an
EKS upgrade.

### Upgrading a running deployment

`gco stacks deploy-all` updates the stacks a checkout describes, but it does not
move the checkout, refresh the installed CLI or the CLI image, or recreate the
regional stacks — and some release changes to the workload tier cannot be
applied in place. `gco upgrade` does all of that in one pass: it checks out the
latest release tag (preserving `cdk.json`), refreshes the local install, scales
the workload tier to zero with the control plane standing, and runs deploy-all
on the new release. Every regional stack is destroyed and recreated, so the
procedure starts with backing regional data up to the cluster-shared bucket;
[UPGRADING.md](UPGRADING.md) is the guide.

### Rollback

There is no one-click release rollback; infrastructure is declarative, so you
roll *forward to the previous known-good tag*:

1. A failed `cdk deploy` auto-rolls-back that stack via CloudFormation — the
   prior template stays live.
2. To undo a shipped release, check out the previous tag and redeploy:

   ```bash
   git checkout v<previous>
   gco stacks deploy-all -y
   ```

3. Stateful resources such as the ECR image repositories default to *retain*
   (`gco/stacks/global_stack.py`), so rolling back compute never silently drops
   them. For incident recovery of a specific subsystem, use the matching
   [runbook](RUNBOOKS.md).

## Monitoring and alerting

### Where it lives

`gco/stacks/monitoring_stack.py` (`GCOMonitoringStack`, deployed to the
monitoring region resolved in `app.py`) creates the observability surface:

- **Dashboard** — one CloudWatch dashboard with per-region widgets for Global
  Accelerator, API Gateway, Lambda, SQS, DynamoDB, EKS, ALBs, the optional
  FSx/[Valkey](https://valkey.io/)/Aurora services, and custom application metrics.
- **Alarms** — CloudWatch evaluates an alarm only against metrics in its own
  Region, so the alarms live where their metrics are
  (`gco/stacks/control_plane_alarms.py`, `gco/stacks/regional_alarms.py`):
  - API Gateway 5XX and p99 latency, proxy Lambda errors/throttles,
    secret-rotation failure, and a composite of API Gateway and proxy errors:
    in the monitoring stack while `deployment_regions.api_gateway` is the
    monitoring Region (the default), otherwise in the API Gateway stack;
  - DynamoDB jobs-table throttling and system errors: in the monitoring stack
    while `deployment_regions.global` is the monitoring Region (the default),
    otherwise in the global stack;
  - each regional stack: SQS message age (stuck jobs) and dead-letter
    messages, EKS node CPU/memory, manifest-processing failures, and a
    composite of CPU and memory above 90%.
- **Alert delivery** — every alarm above notifies an SNS topic of its own
  stack: the monitoring stack's `AlertTopicArn` output, each regional stack's
  `RegionalAlertTopicArn` output, and, only when they hold alarms (their Region
  is not the monitoring Region), the global stack's `GlobalAlertTopicArn` and
  the API Gateway stack's `ApiGatewayAlertTopicArn` outputs. **Subscribe your
  on-call channel to every one of them** — an alarm with no subscriber is
  silent (see the secret-rotation runbook). The API Gateway stack's
  `BackendTls*` alarms on the internal certificate manager notify no topic;
  attach an action to them yourself
  ([RUNBOOKS.md → Backend Certificate Rotation Fails](RUNBOOKS.md#backend-certificate-rotation-fails)).

Shape is guarded by `tests/test_monitoring_stack.py`,
`tests/test_control_plane_alarms.py`, `tests/test_regional_alarms.py` and
`tests/test_regional_stack.py`; `tests/test_cdk_synthesis_matrix.py` checks
that every alarm of every matrix configuration reads metrics of, and notifies
a topic in, its own Region.

### Custom metrics and health checks

- **Metrics:** `gco/services/metrics_publisher.py` publishes to the
  `GCO/HealthMonitor` and `GCO/ManifestProcessor` namespaces (dimensions
  `ClusterName`, `Region`) from `health_monitor.py` and `manifest_processor.py`.
- **Health endpoints:** `gco/services/health_api.py` exposes `/healthz`
  (liveness), `/readyz` (readiness), `/api/v1/health` (detailed, 200/503), and
  `/metrics` ([Prometheus](https://prometheus.io/docs/introduction/overview/)). These four are the only paths the auth middleware
  leaves unauthenticated (`gco/services/auth_middleware.py`), so ALB and Global
  Accelerator health checks reach them without a token.
- **Traces:** `gco/services/tracing.py` exports OpenTelemetry spans from the
  four API services straight to the X-Ray OTLP endpoint (on by default, 5%
  sampled, `cdk.json` `tracing`); spans land in each regional Region's
  `aws/spans` log group through CloudWatch Transaction Search, and JSON log lines
  carry the matching `trace_id`. See
  [MONITORING.md → Distributed tracing](MONITORING.md#distributed-tracing).

### Logs and rotation

Services emit structured JSON (`gco/services/structured_logging.py`, tunable via
`LOG_FORMAT` / `LOG_LEVEL`) for CloudWatch Logs Insights; inside a traced
request each line also carries `trace_id`, `span_id`, and `trace_sampled`.
Retention is bounded for the logs and reports GCO writes:

- The log groups the stacks define keep their events for one week or one month.
- The log groups AWS services create for GCO's resources (each Lambda
  function's default group, the EKS control-plane and Container Insights groups,
  the API Gateway execution logs and a HyperPod cluster's group) keep theirs for
  `cloudwatch_logs.retention_days` in `cdk.json` (default 30 days); see
  [CUSTOMIZATION.md → CloudWatch Logs Retention](CUSTOMIZATION.md#cloudwatch-logs-retention).
- S3 access logs expire per `s3_access_logs.retention_days` in `cdk.json`
  (default 90 days), in every access-logs bucket including the analytics
  Studio bucket's.
  The log buckets are versioned, so an expired log first stays as a noncurrent
  version, and S3 deletes that version one day later.
- Cost reports and Athena query results expire per the `cost_monitoring`
  retention settings, and their noncurrent versions one day later
  ([COST_MONITORING.md → Configuration](COST_MONITORING.md#configuration)).
- Capacity-history rows carry a DynamoDB TTL (default 90 days).
- Every GCO bucket aborts a multipart upload that has not completed 7 days
  after it started, which deletes the upload's parts and nothing else.
- The exceptions are two account-level log groups that GCO neither creates nor
  deletes and sets no retention on: `aws/spans`, where CloudWatch Transaction
  Search stores the trace spans of every X-Ray producer in the Region, and
  `/aws/application-signals/data`, where CloudWatch Application Signals keeps
  the data of its metrics. The Transaction Search resource policy lets X-Ray
  write to both, and any workload's Application Signals instrumentation writes
  to the second. A group without a retention keeps its events forever, so set
  one that suits the account in each regional Region, once the group exists,
  with `aws logs put-retention-policy --region <region> --log-group-name <group> --retention-in-days <days>`
  ([CUSTOMIZATION.md → CloudWatch Logs Retention](CUSTOMIZATION.md#cloudwatch-logs-retention)).

The buckets that hold your data (model weights, cluster-shared, regional-shared
and the analytics Studio bucket) keep objects and their noncurrent versions
until someone deletes them, apart from the Slurm accounting dumps in the
regional-shared bucket
([SLURM_OPERATOR.md → Accounting](SLURM_OPERATOR.md#accounting)). The
persistent bucket deletes noncurrent versions after 30 days
([REGIONAL_PERSISTENT_BUCKET.md → Expiry](REGIONAL_PERSISTENT_BUCKET.md#expiry)).
`tests/test_cdk_synthesis_matrix.py` checks that every bucket of every matrix
configuration aborts incomplete multipart uploads, and that every rule expiring
objects in a versioned bucket comes with a rule that deletes the noncurrent
versions it leaves.

### On-call

`docs/RUNBOOKS.md` holds eleven step-by-step incident procedures (region
unhealthy, DLQ filling, secret-rotation failure, cost spike, and more), and the
alarms above page through the SNS alert topics. Keep one runbook per alarm so a
page maps to an action.

## Code health

### Lint and format — enforced, not suggested

Ruff owns both formatting and linting (`pyproject.toml` `[tool.ruff]`: line
length 100, target `py314`, rules `E,W,F,I,B,C4,UP,ARG,SIM`). mypy runs in a
`--strict`-equivalent mode (`[tool.mypy]`). Both run three ways so nothing slips:

- **Pre-commit** (`.pre-commit-config.yaml`): `ruff-format`, `ruff-check --fix`,
  `mypy` (on `gco/config|models|services` + `cli/`), `yamllint`,
  `markdownlint-cli2`. Install once with `pre-commit install`.
- **CI** (`lint.yml`): `ruff`, `mypy` (`strict` / `stacks` / `lambda`), plus
  `actionlint`, `hadolint`, `shellcheck`, `yamllint`, `markdownlint`.
- **Locally** before a PR: the exact trio in
  [Pre-Pull-Request Verification](../CONTRIBUTING.md#pre-pull-request-verification).

Keep the Ruff pin identical in `pyproject.toml`, `.pre-commit-config.yaml`, and
`lint.yml`; `lint:pins:consistency` fails a pull request that leaves them apart.

### Dead code

Ruff removes unused imports (`F401`) and unused variables (`F841`) on every run,
in both pre-commit and CI — that is the dead-code coverage the toolchain
enforces.

### Tech-debt tracking

Two mechanisms track debt today: CVE suppressions carry an `exp:` date that CI
enforces (so a suppression can't outlive its justification — see [Renewing CVE
suppressions](#renewing-cve-suppressions)), and the monthly dependency scan
surfaces version drift as a single rolling issue.

### Keep the diagrams current

`diagrams/generate.py` is the canonical driver for the reference architecture
figures, the per-stack CDK views, the per-function code flowcharts, and the
API spec sheets. Refresh the catalogues whenever architecture, a NodePool or
`gco-system` service manifest, a charted flow, an HTTP route or model, an
API Gateway method or an HTTPRoute rule changes (for the API sheets, refresh
the documents first — `python scripts/generate_openapi.py`,
`python scripts/generate_api_gateway_openapi.py`,
`python scripts/generate_cluster_gateway_openapi.py` — then
`python diagrams/generate.py --api-only`, which also redraws the interaction
diagram), then run the read-only contract:

```bash
python diagrams/generate.py
python diagrams/generate.py --check
```

Neither command needs a commit SHA or a timestamp, so a change and its
regenerated diagrams go in one commit. Use `--code-only` or `--infra-only`
only when the other catalogue is known to be unchanged. A code flowchart is
stale only when the code it draws changes: the charted function's body as
`ast.unparse` prints it, docstring included. `code_diagrams/provenance.json`
records each chart's digest of that code and every chart's HTML and PNG carry
the same digest, so the check verifies them with the standard library and
renders nothing. After a generator change that alters the artifacts of
unchanged code (the HTML template, the screenshot settings, a pyflowchart
upgrade), bump `RENDERER_VERSION` in `diagrams/code_diagrams/_provenance.py`
and regenerate. Rendering is not byte-identical across Graphviz or Chromium
versions and platforms, so the contract never compares pixels;
`tests/test_diagram_artifact_contract.py` verifies every committed PNG with
Pillow. Never hand-edit generated marker blocks, indexes, artifacts, or
`provenance.json`.

## Onboarding for maintainers

A new maintainer should become productive from the docs alone. Read in this
order:

1. **Orientation** — [`TENETS.md`](../TENETS.md), [`README.md`](../README.md),
   [`QUICKSTART.md`](../QUICKSTART.md), and the [docs index](README.md) (which
   carries a full reading order for users and operators).
2. **How it is built** — [`docs/ARCHITECTURE.md`](ARCHITECTURE.md) and
   [`docs/CONCEPTS.md`](CONCEPTS.md), backed by the generated `diagrams/`.
3. **How to work on it** — [`CONTRIBUTING.md`](../CONTRIBUTING.md). The CLI
   container is the supported environment; it matches CI bit-for-bit and avoids
   dependency-resolution pain.

### Package-level READMEs (the close-to-the-code context)

| Area | README |
|------|--------|
| CDK stacks | `gco/stacks/README.md` |
| In-cluster services | `gco/services/README.md` |
| CLI | `docs/CLI.md` |
| MCP server + tools | `gco_mcp/README.md`, `gco_mcp/tools/README.md` |
| Lambdas | `lambda/*/README.md` |
| CI / GitHub config | `.github/CI.md` |
| Tests | `tests/README.md` |
| Scripts / examples / diagrams | `scripts/README.md`, `examples/README.md`, `diagrams/README.md` |

### Where decisions and tribal knowledge live

Architecturally significant decisions are recorded as
[Architecture Decision Records](adr/README.md) under `docs/adr/` — an
append-only log of the context, decision, and consequences behind each choice.
Record a new one (copy `docs/adr/template.md`) whenever you make a decision that
is expensive to reverse or that shapes the system in a way future maintainers
must understand; see [`docs/adr/README.md`](adr/README.md) for when and how.

Rationale that does not rise to the level of an ADR still lives close to the
code: PR history and the categorized GitHub Release notes, and unusually
thorough inline comments — [`.github/CI.md`](../.github/CI.md), the
justification strings in `gco/stacks/nag_suppressions.py`, and the comment
headers on the workflows and `pyproject.toml`. When you make a non-obvious
change, add the "why" in those same places.

### Explore by asking

GCO ships an MCP server (`gco_mcp/`); connect it to an agent and ask questions
like "what stacks does the app deploy?" — it reads the source and docs to
answer. Setup is in [`gco_mcp/README.md`](../gco_mcp/README.md).
