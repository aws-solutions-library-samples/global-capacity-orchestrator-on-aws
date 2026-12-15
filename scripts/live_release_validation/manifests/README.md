# Live Validation Manifests

The Kubernetes Jobs the [live release validation harness](../README.md) submits to the cluster it deployed: one small probe for each job path, scheduler and platform behavior that only a real cluster can prove.

## Table of Contents

- [Files](#files)
- [Placeholders](#placeholders)
- [Rules Every Manifest Follows](#rules-every-manifest-follows)
- [Adding a Manifest](#adding-a-manifest)

## Files

| File | Action | What the Job is for |
|------|--------|---------------------|
| `api-smoke-job.yaml` | `api`, `central-queue` | Prints a marker and exits. Submitted through the authenticated API, and again through the DynamoDB-backed central queue. |
| `sqs-smoke-job.yaml` | `sqs` | The same shape of Job, submitted straight to the regional SQS queue. |
| `kueue-smoke-job.yaml` | `schedulers` | Carries the `gco-default` queue label, so Kueue suspends it at admission; it completes only once Kueue admits it. |
| `volcano-smoke-job.yaml` | `schedulers` | Names Volcano as its scheduler, which the default scheduler ignores; it completes only if Volcano scheduled it. |
| `yunikorn-smoke-job.yaml` | `schedulers` | Names YuniKorn as its scheduler, in the same way. |
| `slurm-smoke-job.yaml` | `schedulers` | Submits a real batch job through the Slurm REST API and requires Slurm to complete and record it. The one Job on a Python base, which the round trip needs. |
| `hyperpod-smoke-job.yaml` | `hyperpod` | Requests one GPU through the `gco-hyperpod` queue; the action requires it to run on a SageMaker HyperPod node. |
| `nitro-sandbox-smoke-job.yaml` | `sandboxes` | Runs with the `isolated-sandbox` RuntimeClass and prints its marker only when its disks are the virtio devices of an AWS Nitro Sandbox. |
| `keep-warm-smoke-job.yaml` | `keep-warm` | A GPU Job submitted twice, back to back, with the keep-warm settings; the second must land on the node the first one left. |
| `pod-terminations-oom-smoke-job.yaml` | `pod-terminations` | Allocates memory until the kernel kills it at its limit. |
| `pod-terminations-evict-smoke-job.yaml` | `pod-terminations` | Runs until the action evicts its pod through the Eviction API, as a node drain would. |
| `netpol-probe-job.yaml` | `network-posture` | The client: dials one URL until the answer holds steady, and exits 0 when the server answered (any HTTP status, or an `https://` connection that got as far as TLS: BusyBox's TLS client cannot finish a handshake with GCO's P-384 certificates), 42 when nothing did and 43 when the answer never settled. |
| `netpol-target-job.yaml` | `network-posture` | A listener the default-deny policies select; the action runs one in `gco-system` and one in `gco-jobs`. |
| `netpol-model-target-job.yaml` | `network-posture` | A stand-in for a model pod in `gco-inference`, listening on the model port with the label the inference policies select. |

Each manifest's comments explain its own fields.
[`../checks/jobs.py`](../checks/jobs.py) loads a file by name from this directory (`MANIFEST_DIR` in [`../constants.py`](../constants.py)), and the action or check that submits a Job names the file.

## Placeholders

The loader substitutes these in every string of a manifest before it is submitted.

| Placeholder | Value |
|-------------|-------|
| `__RUN_TOKEN__` | The run ID reduced to a Kubernetes-safe token of at most 24 characters. It makes each Job's name unique to the run and is the value of the `gco.aws/validation-run` label, by which the harness recognizes a Job as its own. |
| `__KEEP_WARM_STEP__` | `first`, then `second`, in `keep-warm-smoke-job.yaml`. |
| `__PROBE_URL__` | The URL one network-posture probe dials, in `netpol-probe-job.yaml`. |

## Rules Every Manifest Follows

- Every container image is pinned by tag and manifest-list digest and pulled with `IfNotPresent`, so a tag that is pushed again cannot change what a run executes.
  The monthly dependency scan reads the references in this directory and reports drift in the tag and in the digest.
- A `*-smoke-job.yaml` Job has a backoff limit of zero and a pod failure policy that ignores `DisruptionTarget`.
  A node drain therefore replaces the pod instead of failing the Job, and a real non-zero exit still fails it at once.
- A `netpol-*-job.yaml` Job has no such policy: its verdict needs one pod's uninterrupted connection, so the action re-runs a probe that was disrupted.

`TestSmokeManifestSupplyChain` in [`tests/test_live_release_validation.py`](../../../tests/test_live_release_validation.py) enforces all three, and requires every file here to be on one side of the last two.

## Adding a Manifest

1. Add the file, with `__RUN_TOKEN__` in the Job's name and in its `gco.aws/validation-run` label, and one of the pinned images the test lists.
2. Name the file `<probe>-smoke-job.yaml`, or `netpol-<role>-job.yaml` for a network-posture pod, and add the name to the matching set in `TestSmokeManifestSupplyChain`.
3. Load it from the check or action that submits it, and add a row to the table above.
