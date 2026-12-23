# Helm Installer

Installs and manages Helm charts on [EKS](https://docs.aws.amazon.com/eks/latest/userguide/what-is-eks.html) clusters during [CDK](https://docs.aws.amazon.com/cdk/v2/guide/home.html) deployment.
Supports KEDA, Volcano, KubeRay, Kueue, and more.

## Table of Contents

- [Trigger](#trigger)
- [How It Works](#how-it-works)
- [Packaging](#packaging)
- [Charts](#charts-from-chartsyaml)
- [CloudFormation Properties](#cloudformation-properties)
- [Environment Variables](#environment-variables)
- [IAM Permissions](#iam-permissions)
- [Dependencies](#dependencies)

## Trigger

Create/update convergence and delete teardown use separate [CloudFormation](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/Welcome.html) custom resources:

- Create/update starts the base-manifest → Helm → post-Helm state machine and returns immediately.
- Delete starts a dedicated reverse-order Helm teardown state machine and waits for it to finish before EKS access entries or the cluster are removed.

## How It Works

### Create/Update

1. Applies base Kubernetes manifests.
2. Loads default chart configs from `charts.yaml` and merges property overrides.
3. Runs one `helm upgrade --install` task per chart.
   Four tasks first apply CRDs the installer pins, verifies and applies server-side itself, because Helm installs a chart's `crds/` only on a first install.
   Those charts set `skip_crds: true` in `charts.yaml`, so Helm runs with `--skip-crds`, and `handler.py` pins the bundles to the chart version (`CHART_CRDS_DIRECTORY_BUNDLES` names the ones that replace each chart's `crds/`):
   - The AWS Load Balancer Controller's task applies the Gateway API standard CRDs, which its chart does not ship, and both files of its chart's `crds/`: the controller's Gateway CRDs and `crds.yaml` (TargetGroupBinding, IngressClassParams, ALBTargetControlConfig and GlobalAccelerator), then waits until the latter are Established.
   - kube-prometheus-stack's task applies the Prometheus Operator CRDs and waits until they are Established.
   - Kubeflow Trainer's task does the same for the JobSet CRD of its bundled JobSet subchart, unless an override sets `jobset.install: false` for a cluster that runs its own JobSet.
   - KubeRay's task does the same for the RayCluster, RayJob, RayService and RayCronJob CRDs.

   The API server stores a CRD it has just created with `status.conditions: null` until its controllers write the first condition, and `kubectl wait` fails on that at once instead of waiting.
   The installer runs a wait that failed that way again, a second later, up to five times in all; any other failure of the wait, its own 25-second timeout included, fails the task.

   The CRD files are part of the installer's image, so the installer downloads none of them at run time (the charts still come from their Helm repositories).
   The image build runs `bake_crd_bundles`, which downloads every file of `ALL_PINNED_CRD_BUNDLES`, retries a failed download (four attempts in all, 5, 10 and 20 seconds apart), checks the file's size, SHA-256, object and CRD counts and version annotation, and writes it to `/opt/gco-crds/<bundle name>.yaml`; a file that fails a check fails the build.
   The image sets `GCO_CRD_BUNDLE_DIR=/opt/gco-crds`, and with it set the installer reads each file from there, runs the same checks again, and fails the task when a file is missing instead of downloading it.
   Without `GCO_CRD_BUNDLE_DIR` (the unit tests, `validate_helm_charts.py`, local tooling), it downloads the files from their pinned URLs and runs the same checks.
   Release validation checks that the live CRDs of each enabled chart are present and Established, and that the Prometheus Operator CRDs carry the pinned `operator.prometheus.io/version`.
   The JobSet CRD names no JobSet release (its `controller-gen.kubebuilder.io/version` is checked, but other releases can share it), and the load balancer controller's `crds.yaml` and the Ray CRDs carry no release marker.
   For these, release validation also compares each live CRD's versions, with their served and storage flags, and every keyword of their schemas except descriptions (types, enum values, required fields, CEL rules, defaults, patterns and bounds) with the pinned file.
   Disabling a chart never deletes these CRDs.
   A chart bump moves its pins in `handler.py` with it (see [MAINTENANCE.md](../../docs/MAINTENANCE.md#charts-whose-crds-the-installer-owns)), and the next image build bakes the new files; the installer tests fail while `charts.yaml` names another chart version, and `validate_helm_charts.py --mode online` fails while a pinned file differs from the one the chart bundles.
   It also fails while any chart would install a CRD from a `crds/` directory the installer does not own.
4. Applies post-Helm (CRD-dependent) manifests and registers the regional ALB.

### Delete

1. Lists and stops every visible create/update convergence execution, then repeats that cancellation on each 15-second completion poll to catch executions omitted by [Step Functions](https://docs.aws.amazon.com/step-functions/latest/dg/welcome.html)' eventually consistent listing.
2. Always waits 16 minutes so any [Lambda](https://docs.aws.amazon.com/lambda/latest/dg/welcome.html) invocation already in flight reaches its hard 15-minute limit.
3. Scales `gco-system/health-monitor` to zero and waits for all replicas to terminate, preventing endpoint-registry recreation during teardown.
4. Uninstalls charts in reverse install order while the EKS API and Helm installer access entry still exist.
   Each serialized uninstall has a two-minute Helm deadline and 150-second subprocess cap so all supported releases fit within CloudFormation's one-hour custom-resource ceiling.
5. Only after synchronous teardown succeeds does CloudFormation deregister the [ALB](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/introduction.html) from [Global Accelerator](https://docs.aws.amazon.com/global-accelerator/latest/dg/what-is-global-accelerator.html),
   delete its [SSM](https://docs.aws.amazon.com/systems-manager/latest/userguide/what-is-systems-manager.html) registry entry, and remove the convergence trigger/EKS access.

Helm's explicit `release: not found` result is idempotent success; generic `not found` output is not.
Every other uninstall error is returned as a CloudFormation failure so teardown cannot silently leave live releases or external resources behind.
Transient failures can be retried by retrying stack deletion after the underlying Kubernetes condition is resolved.

### Custom-resource cleanup before an uninstall

KEDA, Kueue, Argo CD, Crossplane, the Slinky Slurm cluster and kube-prometheus-stack (`CHART_CUSTOM_RESOURCE_API_GROUPS` in `handler.py`) have controllers that put finalizers on their custom resources.
Before uninstalling one of them, on a stack delete or on a deploy with the chart disabled, the installer deletes every object of the chart's API groups and waits for the controller to clear the finalizers (if a delete stalls it strips them and retries once), so Helm never removes a controller whose objects still need it.
The cleanup runs only when `helm status` finds GCO's release: a disabled chart goes through the uninstall on every deploy, and without GCO's release the objects of those groups belong to an installation GCO does not manage, so nothing is deleted.
A `helm status` failure other than Helm's `release: not found` fails the uninstall.
Argo CD's cleanup stays in its release namespace and skips cluster-scoped types, because GCO's Argo CD reconciles only that namespace and `argoproj.io` is also the group of Argo Workflows, Rollouts and Events.
kube-prometheus-stack's cleanup stays in its release namespace too and deletes only the four kinds the Prometheus Operator holds its `monitoring.coreos.com/status-cleanup` finalizer on (Prometheus, PrometheusAgent, Alertmanager, ThanosRuler; `CHART_CUSTOM_RESOURCE_TYPES`).
Helm deletes the operator's Deployment before the release's custom resources, and from Operator v0.96.0 a Prometheus or Alertmanager deleted after the operator stays Terminating.

## Packaging

Runs as a container Lambda (see `Dockerfile`). The image includes `helm` and `kubectl` binaries on x86_64.
It also carries the pinned CRD files in `/opt/gco-crds`, which its build downloads and checks ([Create/Update](#createupdate)), so building the image needs HTTPS access to `github.com`, its release-asset storage and `raw.githubusercontent.com`.

## Charts (from `charts.yaml`)

`charts.yaml` is the source of truth for chart identity, version, namespace and
values; the `enabled` key in it is only a default. Operators toggle charts under
`helm.<key>.enabled` in `cdk.json` (EFA and Neuron device plugins, Volcano,
KubeRay, Kubeflow Trainer, cert-manager, Slurm, YuniKorn, Kueue), while
kube-prometheus-stack, OpenCost, MLflow and trust-manager follow
`cluster_observability` and `cost_monitoring` (trust-manager installs whenever
MLflow does). The regional stack also injects a TLS sidecar into three chart
pods through their values: `grafana-tls-proxy` in kube-prometheus-stack's
Grafana and `mlflow-tls-proxy` in MLflow (both run from the manifest-processor
image) and `opencost-tls-proxy` in OpenCost (run from the cost-monitor image),
each with an amd64 node selector because those images are amd64-only; Grafana
rolls out with the `Recreate` strategy because its one replica owns a
ReadWriteOnce volume. A chart entry may declare `autoscaled_replicas` (kind,
resource, the values map and the live object's name pattern): before every
upgrade the installer reads the live `spec.replicas` of each object a KEDA
ScaledObject in the values' `extraObjects` targets and applies that value, so
Helm's server-side apply never conflicts with the autoscaler's field ownership
(the Slinky Slurm cluster's NodeSets use this).
A chart entry may declare `stored_version_migration` (`api_group`, `served_versions`): before every upgrade the installer rewrites the objects of each CRD of that group whose `status.storedVersions` lists a version outside `served_versions` at the CRD's storage version, then trims `storedVersions`, so the upgrade's CRD update is not rejected (Kueue uses this; see [UPGRADING.md](../../docs/UPGRADING.md#kueue-0210-and-its-stored-version-check)).
In install order:

| Chart | Namespace | Shipped default |
|-------|-----------|-----------------|
| AWS Load Balancer Controller | `kube-system` | Always on (creates the shared ALB from the Gateway API resources) |
| KEDA | `keda` | Always on (no toggle; the job autoscaler and the inference monitor depend on it) |
| AWS [EFA](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/efa.html) Device Plugin | `kube-system` | On via `helm.aws_efa_device_plugin` |
| AWS Neuron Device Plugin | `kube-system` | On via `helm.aws_neuron_device_plugin` (OCI) |
| Volcano | `volcano-system` | On via `helm.volcano` |
| KubeRay Operator | `ray-system` | On via `helm.kuberay` |
| cert-manager | `cert-manager` | On via `helm.cert_manager` |
| trust-manager | `trust-manager` | Follows MLflow: publishes the internal CA to MLflow's clients in `gco-jobs` |
| Slinky Slurm operator + cluster | `slurm-operator`, `gco-jobs` | Off; opt in via `helm.slurm` (OCI) |
| YuniKorn | `yunikorn` | Off; opt in via `helm.yunikorn` |
| kube-prometheus-stack | `monitoring` | Follows `cluster_observability.enabled` |
| OpenCost | `monitoring` | Follows `cost_monitoring.enabled` (needs observability) |
| MLflow | `monitoring` | Follows `cluster_observability.mlflow.enabled` (OCI) |
| Kubeflow Trainer | `kubeflow-trainer` | On via `helm.kubeflow_trainer` (OCI) |
| Kueue | `kueue-system` | On via `helm.kueue` (OCI); last, after its dependencies |

## CloudFormation Properties

| Property | Required | Description |
|----------|----------|-------------|
| `ClusterName` | Yes | EKS cluster name |
| `Region` | Yes | AWS region |
| `Charts` | No | Per-chart config overrides as one JSON string (an object is accepted too). CloudFormation turns every number and boolean in an object property into a string, so the regional stack JSON-encodes the overrides and this path, the orchestrator and the teardown provider decode them |
| `EnabledCharts` | No | List of chart names to enable |
| `KedaOperatorRoleArn` | No | [IAM](https://docs.aws.amazon.com/IAM/latest/UserGuide/introduction.html) role ARN for KEDA [IRSA](https://docs.aws.amazon.com/eks/latest/userguide/iam-roles-for-service-accounts.html) |

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `CLUSTER_NAME` | Yes | EKS cluster name |
| `REGION` | Yes | AWS region |
| `GCO_CRD_BUNDLE_DIR` | Set by the image | Directory of the pinned CRD files the image build bakes (`/opt/gco-crds`); unset, the installer downloads them |
| `TEARDOWN_STATE_MACHINE_ARN` | Teardown provider only | Ordered uninstall state machine polled during stack deletion |
| `INSTALL_STATE_MACHINE_ARN` | Teardown provider only | Background convergence state machine whose running executions are stopped and drained before teardown |

## IAM Permissions

- `eks:DescribeCluster` on the EKS cluster
- `sts:GetCallerIdentity` (a presigned URL for the EKS token; needs no IAM permission)
- `ssm:PutParameter` on `/<project>/addons/*` (per-chart status for `gco stacks addons status`)
- Kubernetes RBAC: cluster-admin or equivalent for Helm operations
- `states:StartExecution`/`states:DescribeExecution` on the teardown state machine
- `states:ListExecutions` on the one regional install state machine
- `states:StopExecution`/`states:DescribeExecution` on executions belonging to that install state machine

## Dependencies

- `boto3`, `pyyaml`, `urllib3` (see `requirements.txt`), installed constrained by the repository's `requirements-lock.txt`, which `gco stacks deploy` copies into the `lambda/helm-installer-build/` context the image is built from
- Helm v4.3.3, kubectl v1.37.4 (installed in Docker image)
