# HyperPod Lifecycle Script

The node lifecycle script [SageMaker HyperPod](../../../../docs/HYPERPOD.md) runs on every instance of the regional stack's HyperPod cluster.

## Table of Contents

- [Files](#files)
- [How the Script Reaches a Node](#how-the-script-reaches-a-node)
- [Editing It Safely](#editing-it-safely)

## Files

| File | Description |
|------|-------------|
| `on_create.sh` | HyperPod's `OnCreate` script. With EKS as the orchestrator the service bootstraps the kubelet itself, so the script only records that it ran, in `/var/log/gco-hyperpod-on-create.log`. HyperPod requires an `OnCreate` script for every instance group. |

## How the Script Reaches a Node

[`../../hyperpod_cluster.py`](../../hyperpod_cluster.py) reads the file at synth time and writes its text to `hyperpod/lifecycle/on_create.sh` in the Region's shared bucket, through a custom resource that re-publishes on every stack update and deletes the object with the stack.
HyperPod copies that whole S3 prefix onto each node and runs the script once, before the node joins the EKS cluster.
The script is not a CDK file asset, because the asset bucket's prefix holds every other asset too.

## Editing It Safely

Keep the script free of anything that can fail.
A non-zero exit puts the instance into a failed state, and with automatic node recovery HyperPod replaces the instance and runs the script again.
[`tests/BATS/test_hyperpod_on_create.bats`](../../../../tests/BATS/test_hyperpod_on_create.bats) checks it with `bash -n` and ShellCheck and runs it against fakes.
