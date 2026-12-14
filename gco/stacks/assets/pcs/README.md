# PCS Node Lifecycle Action

GCO's own node lifecycle action for the optional [AWS PCS](../../../../docs/PCS.md) Slurm cluster, run on every compute node beside the AWS-maintained ones.

## Table of Contents

- [Files](#files)
- [Why the Action Exists](#why-the-action-exists)
- [How the Script Reaches a Node](#how-the-script-reaches-a-node)

## Files

| File | Description |
|------|-------------|
| `ensure-identity-home.sh` | Makes sure the GCO API's Slurm identity has a home directory on the shared `/home`, and with `--create-user` that the identity exists on the node. Idempotent: an existing directory keeps its contents, and only its ownership and mode are asserted. The script's header documents every flag. |

## Why the Action Exists

PCS's own `mount-efs` action mounts the Region's EFS access point at `/home` just before this one runs.
The access point's root belongs to the identity but is empty, and a Slurm job submitted through the GCO API starts in the identity's home directory, where its `slurm-<jobid>.out` lands.
Without the directory `slurmd` cannot change into it and the job fails, and nothing logs the identity in through PAM, so `mkhomedir` never creates it.

## How the Script Reaches a Node

When the cluster's home is on EFS, [`../../pcs_cluster.py`](../../pcs_cluster.py) publishes the file as an S3 asset of the stack and names it in the compute node groups' lifecycle configuration with its SHA-256 checksum.
The action runs on every boot (`EVERY_BOOT`), and a failure terminates the node (`TERMINATE`).
[`tests/BATS/test_ensure_identity_home.bats`](../../../../tests/BATS/test_ensure_identity_home.bats) checks the script with `bash -n` and ShellCheck and runs it against a temporary home base.
