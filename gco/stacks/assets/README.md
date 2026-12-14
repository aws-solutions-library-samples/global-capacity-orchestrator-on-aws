# Stack Script Assets

Shell scripts the CDK stacks hand to AWS services, which run them on the nodes those services launch.
The stacks read each script from this checkout at synth time; nothing here is imported, so the directories are not Python packages and do not ship in the wheel (`pyproject.toml` excludes `gco.stacks.assets`).

## Table of Contents

- [Directories](#directories)
- [Changing a Script](#changing-a-script)

## Directories

| Directory | Script | Read by |
|-----------|--------|---------|
| [`hyperpod/`](hyperpod/README.md) | `on_create.sh`, the lifecycle script SageMaker HyperPod runs on every instance it provisions | [`../hyperpod_cluster.py`](../hyperpod_cluster.py) |
| [`pcs/`](pcs/README.md) | `ensure-identity-home.sh`, the AWS PCS node lifecycle action that gives the GCO API's Slurm identity a home directory | [`../pcs_cluster.py`](../pcs_cluster.py) |

## Changing a Script

A script's content reaches the service through the stack that reads it, so an edit takes effect at the next deploy of that stack.
Each script has a BATS suite that checks it with `bash -n` and ShellCheck and then runs it against fakes; [`tests/BATS/README.md`](../../../tests/BATS/README.md) lists them.
