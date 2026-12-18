"""Shared ``cdk.json`` configuration matrix. The canonical list of `cdk.json`
configuration overlays (default, multi-region, single-region and split
control-plane topologies, feature toggles, thresholds, helm matrix, analytics
fixtures). Imported by both `tests/test_cdk_synthesis_matrix.py` and
`tests/test_nag_compliance.py` so the two iterate over the same set. See the
[CDK Configuration Matrix](#cdk-configuration-matrix) section.

Single source of truth for ``tests/test_nag_compliance.py`` and
``tests/test_cdk_synthesis_matrix.py``. Both need to iterate over
the same set of cdk.json overlays to catch the same
configuration-specific regressions — divergence between the two lists
is how we ended up with an ``AwsSolutions-IAM5`` error on a
``gco-us-east-1`` deploy that neither tool had ever exercised. Keep
this list as the canonical definition; both sides just import
``CONFIGS`` from here.

Each entry is a ``(name, overrides)`` tuple where ``overrides`` is a
shallow dict merged into the baseline ``cdk.json`` context before the
CDK app is constructed. Dict values are merged per-key (not
replaced), so a partial override like
``{"eks_cluster": {"endpoint_access": "PUBLIC_AND_PRIVATE"}}`` leaves
other keys in the ``eks_cluster`` block alone.

Notes on the list
-----------------

* ``default-regions`` is always first; it mirrors whatever cdk.json
  ships with the repo. The synthesis matrix script used to rely on
  that ordering to establish a baseline before applying overrides.

* The ``helm-*`` entries exercise the helm chart enable/disable
  matrix. These matter for the compliance test because the Helm
  installer Lambda's IAM role changes shape based on which charts
  it has to install.
"""

from __future__ import annotations

from typing import Any

CONFIGS: list[tuple[str, dict[str, Any]]] = [
    ("default-regions", {}),
    (
        "us-west-regions",
        {
            "deployment_regions": {
                "global": "us-west-2",
                "api_gateway": "us-west-2",
                "monitoring": "us-west-2",
                "regional": ["us-west-1"],
            }
        },
    ),
    (
        "eu-regions",
        {
            "deployment_regions": {
                "global": "eu-west-1",
                "api_gateway": "eu-west-1",
                "monitoring": "eu-west-1",
                "regional": ["eu-central-1"],
            }
        },
    ),
    (
        "multi-region",
        {
            "deployment_regions": {
                "global": "us-east-2",
                "api_gateway": "us-east-2",
                "monitoring": "us-east-2",
                "regional": ["us-east-1", "us-west-2"],
            }
        },
    ),
    (
        # Single-region topology: every stack (global, api_gateway,
        # monitoring) collapses onto the one regional entry. This is the
        # exact shape from issue #125 — when the API Gateway stack is
        # co-located with the regional stack, the auth-secret cross-stack
        # reference resolves to a native CloudFormation export
        # (``gco-api-gateway:ExportsOutputRefGCOAuthSecret<hash>``) instead of
        # an ARN built from the secret's name, and a grant built on it used to
        # fail ``cdk synth`` with an unsuppressed AwsSolutions-IAM5. Only this
        # entry and ``api-gateway-region-split`` put a workload Region in the
        # API Gateway's Region, so they are the two that exercise the
        # same-region auth-secret code path. Keep it here as a regression guard
        # for both the synthesis matrix and the cdk-nag matrix.
        "single-region",
        {
            "deployment_regions": {
                "global": "us-east-1",
                "api_gateway": "us-east-1",
                "monitoring": "us-east-1",
                "regional": ["us-east-1"],
            }
        },
    ),
    (
        # Split control plane: the API Gateway stack, and with it the HMAC
        # auth secret, lives in a different Region from the global stack. It is
        # the only entry where ``api_gateway`` differs from ``global``, so it
        # is the only one that can tell "scoped to the secret's Region" from
        # "scoped to the global Region": everywhere else the two coincide.
        # PR #461 first scoped the regional API bridge's secret grants to the
        # global Region, which would have denied every GetSecretValue in this
        # topology; the synthesis matrix's secret-grant check fails here if a
        # grant does that again. The first workload Region is the API
        # Gateway's own, so its regional stacks also take the same-region
        # cross-stack reference (issue #125); the second takes the
        # cross-region one.
        "api-gateway-region-split",
        {
            "deployment_regions": {
                "global": "us-east-2",
                "api_gateway": "us-west-2",
                "monitoring": "us-east-2",
                "regional": ["us-west-2", "us-east-1"],
            }
        },
    ),
    (
        # The global stack, and with it the DynamoDB tables, outside the
        # monitoring Region. CloudWatch alarms see only their own Region's
        # metrics, so the jobs table's alarms move from the monitoring stack to
        # the global stack with an alert topic of their own
        # (gco/stacks/control_plane_alarms.py); an alarm left in the monitoring
        # stack on the table's metrics fails synthesis here.
        "global-region-split",
        {
            "deployment_regions": {
                "global": "us-west-2",
                "api_gateway": "us-east-2",
                "monitoring": "us-east-2",
                "regional": ["us-east-1"],
            }
        },
    ),
    (
        # The monitoring stack alone in its Region: the global and API Gateway
        # stacks both create their own alarms and alert topics, side by side in
        # one Region, and the monitoring stack keeps only the dashboard and the
        # cost pipeline. Also in NAG_CONFIGS for those topics' acknowledgments.
        "monitoring-region-split",
        {
            "deployment_regions": {
                "global": "us-west-2",
                "api_gateway": "us-west-2",
                "monitoring": "us-east-2",
                "regional": ["us-east-1"],
            }
        },
    ),
    (
        # Control-plane-only topology: zero workload Regions. This is the
        # shape a deployment passes through when it is scaled to zero (and
        # what ``gco upgrade`` leaves standing while it recreates the regional
        # stacks). Only the global, API Gateway, and monitoring stacks
        # synthesize; every per-Region loop in them must degrade to a no-op
        # (no IAM statement without resources, no dashboard widget with an
        # empty metric list, no ECR replication rule without destinations).
        "zero-regions",
        {
            "deployment_regions": {
                "global": "us-east-2",
                "api_gateway": "us-east-2",
                "monitoring": "us-east-2",
                "regional": [],
            }
        },
    ),
    (
        # The run-scoped equivalent of "zero-regions": ``gco upgrade`` passes
        # ``--context gco:control-plane-only=true`` to update the monitoring
        # stack in place without touching cdk.json, so the configured Region
        # list here is deliberately non-empty and must be ignored by synth.
        "control-plane-only-context",
        {"gco:control-plane-only": "true"},
    ),
    (
        # The run-scoped ``--enable`` path: ``gco stacks deploy-all --enable
        # fsx_lustre,valkey`` threads this comma-separated context value
        # instead of editing cdk.json. The knob-coverage guard resolves the
        # constant-named ``try_get_context`` read, so the matrix must vary it.
        "feature-enabled-overrides-context",
        {"feature_enabled_overrides": "fsx_lustre,valkey"},
    ),
    (
        "valkey-enabled",
        {
            "valkey": {
                "enabled": True,
                "max_data_storage_gb": 5,
                "max_ecpu_per_second": 5000,
                "snapshot_retention_limit": 1,
            }
        },
    ),
    (
        "valkey-disabled",
        {
            "valkey": {
                "enabled": False,
                "max_data_storage_gb": 5,
                "max_ecpu_per_second": 5000,
                "snapshot_retention_limit": 1,
            }
        },
    ),
    (
        "fsx-enabled",
        {
            "fsx_lustre": {
                "enabled": True,
                "storage_capacity_gib": 1200,
                "deployment_type": "SCRATCH_2",
                "file_system_type_version": "2.15",
                "per_unit_storage_throughput": 200,
                "data_compression_type": "LZ4",
                "import_path": None,
                "export_path": None,
                "auto_import_policy": "NEW_CHANGED_DELETED",
            }
        },
    ),
    ("fsx-disabled", {"fsx_lustre": {"enabled": False}}),
    ("endpoint-private", {"eks_cluster": {"endpoint_access": "PRIVATE"}}),
    ("endpoint-public-private", {"eks_cluster": {"endpoint_access": "PUBLIC_AND_PRIVATE"}}),
    (
        "aurora-pgvector-enabled",
        {
            "aurora_pgvector": {
                "enabled": True,
                "min_acu": 0,
                "max_acu": 16,
                "backup_retention_days": 7,
                "deletion_protection": False,
            }
        },
    ),
]

CONFIGS.extend(
    [
        (
            "thresholds-all-disabled",
            {
                "resource_thresholds": {
                    "cpu_threshold": -1,
                    "memory_threshold": -1,
                    "gpu_threshold": -1,
                    "pending_pods_threshold": -1,
                    "pending_requested_cpu_vcpus": -1,
                    "pending_requested_memory_gb": -1,
                    "pending_requested_gpus": -1,
                }
            },
        ),
        (
            "thresholds-aggressive",
            {
                "resource_thresholds": {
                    "cpu_threshold": 90,
                    "memory_threshold": 90,
                    "gpu_threshold": 95,
                    "pending_pods_threshold": 50,
                    "pending_requested_cpu_vcpus": 500,
                    "pending_requested_memory_gb": 1000,
                    "pending_requested_gpus": 100,
                }
            },
        ),
        (
            "all-features-enabled",
            {
                "valkey": {
                    "enabled": True,
                    "max_data_storage_gb": 10,
                    "max_ecpu_per_second": 10000,
                    "snapshot_retention_limit": 3,
                },
                "fsx_lustre": {
                    "enabled": True,
                    "storage_capacity_gib": 2400,
                    "deployment_type": "SCRATCH_2",
                    "file_system_type_version": "2.15",
                    "per_unit_storage_throughput": 200,
                    "data_compression_type": "LZ4",
                    "import_path": None,
                    "export_path": None,
                    "auto_import_policy": "NEW_CHANGED_DELETED",
                },
                "aurora_pgvector": {
                    "enabled": True,
                    "min_acu": 0,
                    "max_acu": 16,
                    "backup_retention_days": 7,
                    "deletion_protection": False,
                },
                "eks_cluster": {"endpoint_access": "PUBLIC_AND_PRIVATE"},
            },
        ),
        (
            "minimal-config",
            {
                "valkey": {
                    "enabled": False,
                    "max_data_storage_gb": 5,
                    "max_ecpu_per_second": 5000,
                    "snapshot_retention_limit": 1,
                },
                "fsx_lustre": {"enabled": False},
                "eks_cluster": {"endpoint_access": "PRIVATE"},
            },
        ),
        (
            "ap-regions",
            {
                "deployment_regions": {
                    "global": "ap-southeast-1",
                    "api_gateway": "ap-southeast-1",
                    "monitoring": "ap-southeast-1",
                    "regional": ["ap-northeast-1"],
                }
            },
        ),
        (
            "three-regions",
            {
                "deployment_regions": {
                    "global": "us-east-2",
                    "api_gateway": "us-east-2",
                    "monitoring": "us-east-2",
                    "regional": ["us-east-1", "eu-west-1", "ap-northeast-1"],
                }
            },
        ),
        (
            "valkey-large",
            {
                "valkey": {
                    "enabled": True,
                    "max_data_storage_gb": 100,
                    "max_ecpu_per_second": 50000,
                    "snapshot_retention_limit": 7,
                }
            },
        ),
        (
            "fsx-with-s3-import",
            {
                # PERSISTENT_1: FSx refuses an import path on PERSISTENT_2, which
                # links to S3 only through data repository associations.
                "fsx_lustre": {
                    "enabled": True,
                    "storage_capacity_gib": 1200,
                    "deployment_type": "PERSISTENT_1",
                    "file_system_type_version": "2.15",
                    "per_unit_storage_throughput": 200,
                    "data_compression_type": "LZ4",
                    "import_path": "s3://my-bucket/data",
                    "export_path": "s3://my-bucket/output",
                    "auto_import_policy": "NEW_CHANGED_DELETED",
                }
            },
        ),
        (
            # PERSISTENT_2 links to S3 through data repository associations:
            # one importing (the defaults) and one exporting only, each an
            # AWS::FSx::DataRepositoryAssociation, read by drift detection.
            "fsx-persistent-2-data-repository-associations",
            {
                "fsx_lustre": {
                    "enabled": True,
                    "storage_capacity_gib": 2400,
                    "deployment_type": "PERSISTENT_2",
                    "file_system_type_version": "2.15",
                    "per_unit_storage_throughput": 250,
                    "data_compression_type": "LZ4",
                    "data_repository_associations": [
                        {
                            "file_system_path": "/datasets",
                            "data_repository_path": "s3://my-bucket/datasets",
                        },
                        {
                            "file_system_path": "/results",
                            "data_repository_path": "s3://my-bucket/results",
                            "auto_import": [],
                            "auto_export": ["NEW", "CHANGED", "DELETED"],
                            "batch_import_metadata_on_create": False,
                        },
                    ],
                }
            },
        ),
        (
            "high-api-limits",
            {
                "api_gateway": {
                    "throttle_rate_limit": 10000,
                    "throttle_burst_limit": 20000,
                    "log_level": "ERROR",
                    "metrics_enabled": True,
                    "tracing_enabled": False,
                }
            },
        ),
        (
            "helm-slurm-yunikorn-enabled",
            {
                "helm": {
                    "slurm": {"enabled": True},
                    "yunikorn": {"enabled": True},
                }
            },
        ),
        (
            # The shipped gpu-efa partition template, switched on. At its
            # defaults every enabled partition at max_nodes needs 456 CPUs
            # (2x180 EFA, 8x8 cpu, 4x8 gpu), and the quota-fit check in
            # gco/slurm_config.py refuses it under the shipped
            # resource_quota.max_cpu of 400 — so this is the documented
            # "raise the quota first" shape (docs/SLURM_OPERATOR.md, Quota).
            # The one entry that varies resource_quota, which the loader reads
            # for that check; the stack's own validation merges the block over
            # its defaults, so the whole block is spelled out here.
            "helm-slurm-gpu-efa-raised-quota",
            {
                "helm": {
                    "slurm": {
                        "enabled": True,
                        "partitions": {"gpu-efa": {"enabled": True}},
                    }
                },
                "resource_quota": {
                    "max_cpu": "512",
                    "max_memory": "4096Gi",
                    "max_gpu": "32",
                    "max_pods": "50",
                    "container_max_cpu": "192",
                    "container_max_memory": "2048Gi",
                    "container_max_gpu": "8",
                },
            },
        ),
        (
            # AWS PCS fronting a cluster the operator already runs: no PCS
            # resources, the GetCluster facts custom resource through the
            # shared custom-resource role, and the two exact reads on the
            # manifest-processor role (its own IAM surface, also in
            # NAG_CONFIGS). The identity's home is wherever the operator's
            # nodes put it, so a non-/home directory is legal here.
            "pcs-existing",
            {
                "pcs": {
                    "enabled": True,
                    "mode": "existing",
                    "cluster_id": "pcs_0123456789abcdef",
                    "endpoint_cidr": "10.42.0.0/16",
                    "identity": {"name": "hpc", "uid": 2000, "gid": 2000, "dir": "/shared/hpc"},
                }
            },
        ),
        (
            # The managed PCS cluster at its shipped defaults beside the Slinky
            # cluster and FSx (so storage.scratch resolves to FSx): the node
            # role under /aws-pcs/, the AMI lookup provider, launch templates,
            # node groups, queues, the login node, the EFS home access point
            # and the lifecycle actions — the other PCS IAM surface, also in
            # NAG_CONFIGS. Both Slurm backends on is the coexistence shape the
            # live-validation harness deploys. Node groups keep the default
            # (no availability_zones): an env-agnostic synth cannot match
            # subnets by zone, which tests/test_regional_stack_pcs.py covers.
            "pcs-managed-with-slinky-and-fsx",
            {
                "pcs": {
                    "enabled": True,
                    "managed": {
                        # Metrics on: the controller lookup, the tcp/6817 rule and
                        # the ScrapeConfig gate ride this synth and the nag run.
                        "metrics": {"enabled": True},
                        "node_groups": [
                            {"name": "gco-compute", "instance_types": ["c6i.large"]},
                            {
                                "name": "spot",
                                "instance_types": ["m6i.large", "m6i.xlarge"],
                                "purchase_option": "SPOT",
                                "max_nodes": 8,
                            },
                        ],
                        "queues": [
                            {"name": "gco", "node_groups": ["gco-compute"], "default": True},
                            {"name": "spot", "node_groups": ["spot"]},
                        ],
                    },
                },
                "fsx_lustre": {
                    "enabled": True,
                    "storage_capacity_gib": 1200,
                    "deployment_type": "SCRATCH_2",
                    "file_system_type_version": "2.15",
                    "per_unit_storage_throughput": 200,
                    "data_compression_type": "LZ4",
                    "import_path": None,
                    "export_path": None,
                    "auto_import_policy": "NEW_CHANGED_DELETED",
                },
                "helm": {"slurm": {"enabled": True}},
            },
        ),
        (
            # The per-Region overlay: the global block leaves PCS off and the
            # overlay turns it on for one Region with its own identity, the
            # same deep-merge the fsx_lustre_regions list does by name.
            "pcs-regions-overlay",
            {
                "pcs": {"enabled": False, "identity": {"name": "hpc", "uid": 2000, "gid": 2000}},
                "pcs_regions": {
                    "us-east-1": {
                        "enabled": True,
                        "managed": {"login": {"enabled": False}, "accounting": {"enabled": False}},
                    }
                },
            },
        ),
        (
            # SageMaker HyperPod on: the AWS::SageMaker::Cluster orchestrated by
            # the regional EKS cluster, the HYPERPOD_LINUX access entry, the
            # execution role (managed policy plus the exact lifecycle-script
            # grants), the node security group and its reciprocal EKS rule,
            # the lifecycle-script custom resource, the {{HYPERPOD_*}} gates
            # and the NVIDIA device plugin chart. Two instance groups: a GPU
            # one with deep health checks and a CPU one sized to zero. Also in
            # NAG_CONFIGS for the role and security-group acknowledgments.
            "hyperpod-enabled",
            {
                "hyperpod": {
                    "enabled": True,
                    "instance_groups": [
                        {"name": "accelerated", "instance_type": "ml.g5.8xlarge"},
                        {
                            "name": "cpu",
                            "instance_type": "ml.c5.xlarge",
                            "instance_count": 0,
                            "deep_health_checks": [],
                        },
                    ],
                },
            },
        ),
        (
            # The per-Region overlay: the global block leaves HyperPod off and
            # the overlay turns it on for one Region with its own cluster name,
            # a retained removal policy, a tighter GPU quota and a single
            # instance group, the same deep-merge pcs_regions does. (A
            # concrete availability_zone needs the VPC's real zones, which the
            # matrix synth does not have; tests/test_regional_stack_hyperpod.py
            # covers the zone-to-subnet selection with AZ context.)
            "hyperpod-regions-overlay",
            {
                "hyperpod": {"enabled": False, "node_recovery": "None"},
                "hyperpod_regions": {
                    "us-east-1": {
                        "enabled": True,
                        "cluster_name": "gco-matrix-hyperpod",
                        "removal_policy": "retain",
                        "queue": {"max_gpu": "8"},
                        "instance_groups": [
                            {"name": "p5", "instance_type": "ml.p5.48xlarge", "instance_count": 2}
                        ],
                    }
                },
            },
        ),
        (
            "helm-minimal",
            {
                "helm": {
                    "keda": {"enabled": False},
                    "volcano": {"enabled": False},
                    "kuberay": {"enabled": False},
                    "aws_efa_device_plugin": {"enabled": False},
                }
            },
        ),
        (
            "helm-gpu-only",
            {
                "helm": {
                    "keda": {"enabled": False},
                    "volcano": {"enabled": False},
                    "kuberay": {"enabled": False},
                    "kueue": {"enabled": False},
                    "cert_manager": {"enabled": False},
                    "aws_efa_device_plugin": {"enabled": False},
                    "aws_neuron_device_plugin": {"enabled": False},
                }
            },
        ),
        (
            "helm-all-schedulers",
            {
                "helm": {
                    "slurm": {"enabled": True},
                    "yunikorn": {"enabled": True},
                    "volcano": {"enabled": True},
                    "kueue": {"enabled": True},
                    "kuberay": {"enabled": True},
                }
            },
        ),
        (
            "analytics-enabled",
            {
                "analytics_environment": {
                    "enabled": True,
                    "hyperpod": {"enabled": False},
                }
            },
        ),
        (
            "analytics-enabled-hyperpod",
            {
                "analytics_environment": {
                    "enabled": True,
                    "hyperpod": {"enabled": True},
                }
            },
        ),
        (
            "analytics-enabled-canvas",
            {
                "analytics_environment": {
                    "enabled": True,
                    "hyperpod": {"enabled": False},
                    "canvas": {"enabled": True},
                }
            },
        ),
        (
            "analytics-enabled-hyperpod-canvas",
            {
                "analytics_environment": {
                    "enabled": True,
                    "hyperpod": {"enabled": True},
                    "canvas": {"enabled": True},
                }
            },
        ),
        (
            "analytics-efs-retain",
            {
                "analytics_environment": {
                    "enabled": True,
                    "hyperpod": {"enabled": False},
                    "efs": {"removal_policy": "retain"},
                    "cognito": {"removal_policy": "destroy"},
                }
            },
        ),
        (
            "analytics-cognito-retain",
            {
                "analytics_environment": {
                    "enabled": True,
                    "hyperpod": {"enabled": False},
                    "efs": {"removal_policy": "destroy"},
                    "cognito": {"removal_policy": "retain"},
                }
            },
        ),
        (
            "analytics-custom-domain-prefix",
            {
                "analytics_environment": {
                    "enabled": True,
                    "hyperpod": {"enabled": False},
                    "cognito": {
                        "removal_policy": "destroy",
                        "domain_prefix": "my-custom-studio",
                    },
                    "efs": {"removal_policy": "destroy"},
                }
            },
        ),
        (
            "analytics-all-retain",
            {
                "analytics_environment": {
                    "enabled": True,
                    "hyperpod": {"enabled": True},
                    "efs": {"removal_policy": "retain"},
                    "cognito": {"removal_policy": "retain"},
                }
            },
        ),
        # Mission memory ships ON by default, so ``default-regions`` (and every
        # other entry) already synthesizes the table + vector-index custom
        # resource; the disabled overlay is the compatibility contract — an
        # operator opting out must synthesize the pre-feature global stack.
        (
            "mission-memory-disabled",
            {"mission_memory": {"enabled": False}},
        ),
        # How long finished Mission sessions stay in the missions table: one
        # validated integer the global stack publishes as
        # /<project>/mission-state-retention-days. Off its default of 90 it
        # synthesizes the same resources with another parameter value.
        (
            "mission-state-retention-30",
            {"mission_state": {"retention_days": 30}},
        ),
    ]
)

# Volcano image mirror (gco/stacks/regional_stack.py
# _configure_volcano_image_mirror). Enabling it injects the Volcano
# basic.image_registry override into the HelmInstallCharts custom resource and
# creates no new resources, so the nag matrix exercises that synth path.
CONFIGS.append(
    (
        "volcano-mirror-enabled",
        {
            "volcano_image_mirror": {
                "enabled": True,
                "ecr_namespace": "gco/dockerhub",
            }
        },
    )
)

# Each workload Region's persistent bucket (gco/stacks/regional_persistent_stack.py).
# The shipped cdk.json turns it on, so the baseline synthesizes the persistent
# stacks and the regional stacks' SSM-backed grant on them. This entry is the
# shape of a cdk.json without the block, such as one upgraded from v9.1.0: no
# persistent stacks, and regional stacks that depend on the global tier only.
CONFIGS.append(
    (
        "regional-persistent-bucket-off",
        {"regional_persistent_bucket": {"enabled": False}},
    )
)

# ---------------------------------------------------------------------------
# Coverage sweep — every remaining ConfigLoader context surface.
# ---------------------------------------------------------------------------
# tests/test_cdk_synthesis_matrix.py::test_every_config_knob_is_matrix_covered
# asserts that every context key the loader reads is varied by at least one
# entry (or sits on MATRIX_COVERAGE_ALLOWLIST with a justification). These
# entries close the gap that guard found on first run: the Global
# Accelerator block (traffic dial, health-check contract, legacy-key
# tolerance), the Historical Capacity Surface, and several long-standing
# blind spots that had never synthesized off their defaults.
CONFIGS.extend(
    [
        # Traffic-dial controller, monitor mode (the shipped default when
        # enabled): controller Lambda + EventBridge schedule + DLQ
        # synthesize through the real ConfigLoader merge path.
        (
            "ga-traffic-dial-monitor",
            {"global_accelerator": {"traffic_dial": {"enabled": True}}},
        ),
        # Enforce mode is the only shape granted
        # globalaccelerator:UpdateEndpointGroup — a distinct IAM surface
        # (also in NAG_CONFIGS). Knob edges ride along: a 7-minute cadence
        # and a zero dial floor.
        (
            "ga-traffic-dial-enforce",
            {
                "global_accelerator": {
                    "traffic_dial": {
                        "enabled": True,
                        "mode": "enforce",
                        "interval_minutes": 7,
                        "min_dial_percentage": 0,
                    }
                }
            },
        ),
        # Every non-dial Global Accelerator knob at a non-default value:
        # the 10-second probe interval (the only other value the GA API
        # accepts), a tuned threshold, a custom health path, SOURCE_IP
        # affinity, and a custom accelerator name.
        (
            "ga-health-check-tuned",
            {
                "global_accelerator": {
                    "name": "gco-matrix-accelerator",
                    "health_check_interval": 10,
                    "health_check_threshold": 5,
                    "health_check_path": "/healthz",
                    "client_affinity": "SOURCE_IP",
                }
            },
        ),
        # Legacy configs carrying the never-consumed
        # health_check_grace_period / health_check_timeout keys must still
        # synthesize: the keys were removed from the schema but are
        # documented as tolerated, so an existing cdk.json upgrading in
        # place cannot fail synth.
        (
            "ga-legacy-keys-tolerated",
            {
                "global_accelerator": {
                    "health_check_grace_period": 300,
                    "health_check_timeout": 10,
                }
            },
        ),
        # Historical Capacity Surface off: the shipped cdk.json enables it,
        # so the poller-absent shape (no table, no schedule, no SSM param)
        # only synthesizes here.
        ("historical-disabled", {"historical": {"enabled": False}}),
        # Historical tuned: long-block probe disabled (0 hours), a single
        # spot-score target capacity, an explicit region subset, a trimmed
        # watch list, and the CloudTrail launch-outcome read (and its
        # permission) off — env-serialization branches the defaults never
        # exercise.
        (
            "historical-tuned",
            {
                "historical": {
                    "enabled": True,
                    "retention_days": 30,
                    "poll_interval_minutes": 60,
                    "capacity_block_duration_hours": 48,
                    "capacity_block_long_duration_hours": 0,
                    "spot_score_target_capacities": [1],
                    "watch_instance_types": [
                        "g5.xlarge",
                        "p5.48xlarge",
                        "trn2.48xlarge",
                    ],
                    "enabled_regions": ["us-east-1"],
                    "launch_outcomes": False,
                }
            },
        ),
        # Capacity Block alerts on for two watched types: the alert topic
        # (TLS-only, with its SNS encryption acknowledgments), the poller's
        # sns:Publish on that topic and the alert environment. Off in the
        # shipped cdk.json, so only this entry builds them (also in NAG_CONFIGS).
        (
            "historical-capacity-block-alerts",
            {
                "historical": {
                    "capacity_block_alerts": {
                        "enabled": True,
                        "instance_types": ["p5.48xlarge", "p5en.48xlarge"],
                    }
                }
            },
        ),
        # Capacity Manager supportability: the complete opt-in topology
        # (separate collector, role, rule, DLQ and retry-0 config). The
        # default-disabled historical-tuned entry covers the absent shape.
        (
            "supportability-enabled",
            {
                "historical": {
                    "enabled": True,
                    "supportability": {
                        "enabled": True,
                        "home_region": "us-east-2",
                        "amounts": [1, 4],
                    },
                }
            },
        ),
        # The vector store defaults OFF, so its entire optional surface
        # (global table + vector index + S3-triggered ingest + regional
        # read wiring) synthesizes only through this entry.
        (
            "vector-store-enabled",
            {"vector_store": {"enabled": True, "replica_regions": ["us-east-1"]}},
        ),
        # Backend TLS lifecycle knobs at non-defaults that still satisfy
        # every cross-field validator (leaf < root validity, overlap >
        # leaf validity, activation delay > max stale trust window).
        (
            "backend-tls-tuned",
            {
                "backend_tls": {
                    "leaf_validity_days": 14,
                    "leaf_rotate_before_days": 7,
                    "rotation_schedule_hours": 6,
                    "trust_cache_ttl_seconds": 120,
                    "trust_cache_max_stale_seconds": 1800,
                }
            },
        ),
        # Observability and cost monitoring off together (cost reporting
        # reads OpenCost, so the coherent disable is both at once).
        (
            "observability-and-cost-disabled",
            {
                "cluster_observability": {"enabled": False},
                "cost_monitoring": {"enabled": False},
            },
        ),
        # Cost monitoring kept on but tuned: report cadence, retention,
        # and the infrequent-access transition age.
        (
            "cost-monitoring-tuned",
            {
                "cost_monitoring": {
                    "reports": {
                        "interval_minutes": 120,
                        "retention_days": 90,
                        "transition_to_infrequent_access_days": 30,
                    }
                }
            },
        ),
        # Grafana/Prometheus persistence sizing flows through to Helm values.
        (
            "observability-tuned",
            {
                "cluster_observability": {
                    "grafana": {"persistence_size": "20Gi"},
                    "prometheus": {"persistence_size": "100Gi", "retention": "30d"},
                }
            },
        ),
        # Platform ALB target-group probe at non-defaults (rendered into
        # post-helm-gateway.yaml through the kubectl-applier replacements).
        (
            "gateway-health-check-tuned",
            {
                "gateway_health_check": {
                    "interval_seconds": 30,
                    "timeout_seconds": 10,
                    "healthy_threshold": 3,
                    "unhealthy_threshold": 4,
                }
            },
        ),
        # The keep-warm GPU pool's window off its default (rendered into
        # 47-nodepool-gpu-keep-warm.yaml's consolidateAfter and the health
        # monitor's environment through the kubectl-applier replacements).
        (
            "gpu-keep-warm-window",
            {"gpu_keep_warm": {"window": "1h30m"}},
        ),
        # A Local Zone of the workload Region: its subnet, NAT route, gateway
        # endpoint routes and drain resource, and the NodeClass and NodePools
        # rendered into 48-nodepool-local-zones.yaml.
        (
            "local-zones-enabled",
            {
                "local_zones": {
                    "enabled": True,
                    "zones": [{"zone": "us-east-1-atl-2a", "cidr": "10.0.240.0/20"}],
                }
            },
        ),
        # The retention of the log groups AWS services create for GCO's
        # resources off its default (every Custom::LogRetention of every
        # stack: Lambda default groups, EKS, Container Insights, API Gateway
        # execution logs).
        (
            "cloudwatch-logs-retention-tuned",
            {"cloudwatch_logs": {"retention_days": 365}},
        ),
        # FSx enabled for a subset of a multi-region topology:
        # fsx_lustre_regions gates which regional stacks grow the FSx
        # surface, and only a multi-region deployment exercises the subset.
        (
            "fsx-region-subset",
            {
                "deployment_regions": {
                    "global": "us-east-2",
                    "api_gateway": "us-east-2",
                    "monitoring": "us-east-2",
                    "regional": ["us-east-1", "us-west-2"],
                },
                "fsx_lustre": {"enabled": False},
                "fsx_lustre_regions": {"us-east-1": {"enabled": True}},
            },
        ),
        # Non-default project name: #139 made every physical name derive
        # from this single knob, so one full-app synth under a different
        # prefix guards the derivation end to end (the dedicated scoping
        # test asserts the details; this proves the whole graph builds).
        # Custom tags ride along — they stamp every taggable resource.
        (
            "custom-project-and-tags",
            {
                "project_name": "gcoalt",
                "tags": {
                    "Project": "GCOALT",
                    "Environment": "staging",
                    "CostCenter": "ml-1234",
                },
            },
        ),
        # Inference proxy autoscaling has a real render path and no IAM
        # effect. Vary every exact-integer knob (TLS sidecar CPU request and
        # target, HPA replica floor and ceiling) through full-app synthesis.
        (
            "inference-proxy-tls-autoscaling-tuned",
            {
                "inference_proxy": {
                    "tls_proxy_cpu_request_millicores": 200,
                    "tls_proxy_cpu_target_utilization_percentage": 60,
                    "min_replicas": 2,
                    "max_replicas": 6,
                }
            },
        ),
        # Network posture knobs. Interface VPC endpoints are opt-in (billed per
        # AZ-hour) and add PrivateLink ENIs plus security groups to the
        # regional VPC; the gateway list is narrowed at the same time so the
        # non-default branch of both lists synthesizes. Switching the Auto
        # Mode network policy controller off flips the value the
        # 06-network-policy-controller.yaml ConfigMap renders.
        (
            "vpc-interface-endpoints-enforcement-off",
            {
                "vpc_endpoints": {
                    "gateway": ["s3"],
                    "interface": ["sts", "ecr.api", "ecr.dkr", "logs", "sqs"],
                },
                "eks_cluster": {"network_policy_enforcement": False},
            },
        ),
        # Manifest-processor service shape (replica count, container limits,
        # request-body cap, the opt-in CPU HPA) and a tightened job-validation
        # policy flow into the regional stack's container env, the optional
        # 35-manifest-processor-hpa.yaml gate, and the queue processor.
        (
            "manifest-processor-tuned",
            {
                "manifest_processor": {
                    "replicas": 5,
                    "resource_limits": {"cpu": "2", "memory": "3Gi"},
                    "max_request_body_bytes": 524288,
                    "autoscaling": {
                        "enabled": True,
                        "max_replicas": 12,
                        "cpu_target_utilization_percentage": 65,
                    },
                },
                "job_validation_policy": {
                    "resource_quotas": {"max_gpu_per_manifest": 8},
                },
            },
        ),
        # The EKS Capabilities (ACK with role selectors and a managed-policy
        # grant, and kro) together with the self-managed platform add-ons:
        # Argo CD with the GitOps hand-off and the repo-server autoscaler, and
        # Crossplane with Crossview. Exercises the capability roles and their
        # managed-policy attachment, the AWS::EKS::Capability resources, the
        # kro tenant-RBAC token, the {{ARGOCD_*}} / {{CROSSPLANE_ENABLED}}
        # applier tokens, the argocd chart values and the longer add-on
        # uninstall tasks through the real loader.
        (
            "eks-capabilities-enabled",
            {
                "eks_capabilities": {
                    "ack": {
                        "enabled": True,
                        "disabled_services": ["ec2"],
                        "assume_role_arns": ["arn:aws:iam::123456789012:role/ack-s3-controller"],
                        "iam_policy_arns": ["arn:aws:iam::aws:policy/AmazonSQSFullAccess"],
                    },
                    "kro": {"enabled": True},
                },
                "helm": {
                    "argocd": {
                        "enabled": True,
                        "source_repos": ["https://github.com/example/*"],
                        "gitops": {
                            "repo_url": "https://github.com/example/gco-tenants.git",
                            "revision": "main",
                            "path": "clusters/{region}",
                            "sync_policy": "automated",
                        },
                        "repo_server": {
                            "replicas": 2,
                            "autoscaling": {"enabled": True, "max_replicas": 6},
                        },
                    },
                    "crossplane": {"enabled": True},
                },
            },
        ),
        # OpenTelemetry -> X-Ray tracing ships ON, so the untraced shape only
        # synthesizes here: no xray:PutTraceSegments / xray:PutSpans grant on
        # the four traced service roles, no Transaction Search custom
        # resource, and {{TRACING_ENABLED}} rendered "false".
        ("tracing-disabled", {"tracing": {"enabled": False}}),
        # Tracing kept on without the Transaction Search custom resource (an
        # account whose X-Ray destination is already CloudWatch Logs), at a
        # non-default sample ratio, with the X-Ray interface endpoint the span
        # exporter reaches from private subnets — the one interface endpoint
        # that exists for tracing. The gateway list stays at its default.
        (
            "tracing-without-transaction-search",
            {
                "tracing": {"sample_ratio": 0.25, "enable_transaction_search": False},
                "vpc_endpoints": {"gateway": ["s3", "dynamodb"], "interface": ["xray"]},
            },
        ),
    ]
)

# Context keys the loader reads that the matrix deliberately does NOT vary.
# Every entry needs a justification; the coverage guard fails if an
# allowlisted key gains matrix coverage (stale allowlist) or a read key is
# neither covered nor listed.
MATRIX_COVERAGE_ALLOWLIST: dict[str, str] = {
    "kubernetes_version": (
        "Pinned platform version: valid values are coupled to the aws-cdk-lib "
        "release and the EKS standard-support window, both owned by the "
        "monthly dependency scan and the documented upgrade runbook — a "
        "matrix entry would hardcode a second copy of that moving target."
    ),
    "eks_capabilities_overrides": (
        "Run-scoped sibling of feature_enabled_overrides for the EKS Capabilities "
        "block (a JSON object the live-validation harness deep-merges over "
        "eks_capabilities for one deploy). It reaches the very same loader path as "
        "the eks_capabilities entry above, which the matrix varies; the merge "
        "itself is pinned in tests/test_eks_capabilities.py."
    ),
    "tracing_overrides": (
        "Run-scoped sibling of the tracing block, like eks_capabilities_overrides: "
        "a JSON object the live-validation harness deep-merges over tracing for "
        "one deploy (sample_ratio 1.0). resolve_tracing_config merges it before "
        "validating, so it reaches the same loader path the tracing-* entries "
        "above vary; the parse and merge are pinned in tests/test_config_loader.py."
    ),
    "pcs_overrides": (
        "Run-scoped sibling of the pcs block, like eks_capabilities_overrides: a "
        "JSON object the live-validation harness deep-merges over pcs (after the "
        "pcs_regions overlay) for one deploy, so every release run exercises the "
        "managed cluster with metrics on. _raw_pcs_config merges it before "
        "validating, so it reaches the same loader path the pcs-* entries above "
        "vary; the parse and merge order are pinned in tests/test_pcs_config.py."
    ),
    "hyperpod_overrides": (
        "Run-scoped sibling of the hyperpod block, like pcs_overrides: a JSON "
        "object the live-validation harness deep-merges over hyperpod (after the "
        "hyperpod_regions overlay) for one deploy, so every release run deploys a "
        "one-instance cluster. _raw_hyperpod_config merges it before validating, so "
        "it reaches the same loader path the hyperpod-* entries above vary; the "
        "parse and merge order are pinned in tests/test_hyperpod_config.py."
    ),
    "analytics_environment_overrides": (
        "Run-scoped sibling of the analytics_environment block, like "
        "tracing_overrides: a JSON object the live-validation harness deep-merges "
        "over analytics_environment for one deploy (enabled: true), so every "
        "release run deploys the analytics stack. The loader merges it before reading "
        "the block, so it reaches the same path the analytics-* entries above vary; "
        "the parse and merge are pinned in tests/test_config_loader.py."
    ),
}


# ---------------------------------------------------------------------------
# NAG_CONFIGS — subset of CONFIGS used by tests/test_nag_compliance.py
# ---------------------------------------------------------------------------
# The full CONFIGS list is used by tests/test_cdk_synthesis_matrix.py
# (serial in-process synth validation; shared CDK asset staging races under
# pytest-xdist). For the in-process cdk-nag compliance test, we only need the
# *distinct IAM policy surfaces*.
# Most configs (valkey-disabled, thresholds-aggressive, helm-minimal, etc.)
# change Helm charts, resource quotas, or threshold values that don't touch
# IAM at all — running cdk-nag on them is pure overhead.
#
# The configs below cover every IAM code path:
#   1. default-regions     — baseline single-region, all standard roles
#   2. multi-region        — cross-region SSM/DynamoDB roles, 2 regional stacks
#   3. fsx-enabled         — FSx CSI IRSA role + PassRole on shared CR role
#   4. all-features-enabled — FSx + Valkey + public endpoint combined
#   5. three-regions       — 3 regional stacks, max cross-region surface
#   6. single-region / api-gateway-region-split — the auth-secret grants'
#      same-region and split-control-plane forms (see their entries)
#   7. monitoring-region-split — the alert topics and alarms the global and
#      API Gateway stacks create outside the monitoring Region
#
# Plus two analytics-environment fixtures that exercise the
# optional ``GCOAnalyticsStack`` IAM surface — SageMaker Studio execution
# role, Cognito user pool, EMR Serverless application, and the presigned-
# URL Lambda role. These two configs are the only ones where
# ``config.get_analytics_enabled()`` returns ``True``, so the test
# harness (``tests/_cdk_app_builder.build_all_stacks``) has to instantiate
# the analytics stack for them.

_NAG_CONFIG_NAMES = {
    "default-regions",
    "multi-region",
    # Single-region topology (global == api_gateway == regional). This is the
    # IAM code path from issue #125: the auth-secret grants on the regional
    # stack's roles and on the regional API bridge's proxy roles must not be
    # built on the cross-stack reference, which is a native export when the
    # API Gateway stack is co-located with them; ``f"{export}*"`` is an
    # AwsSolutions-IAM5 finding no acknowledgment covers. That same-region
    # form only appears when a workload Region is the API Gateway's Region, so
    # it MUST run through cdk-nag, not just the synthesis matrix.
    "single-region",
    # The only config where the API Gateway (and the auth secret) is not in
    # the global Region, so every grant and acknowledgment keyed on a Region
    # is checked against two different ones. (The auth-secret grants end in
    # ``-??????``, which IAM5 does not flag; the synthesis matrix checks their
    # Region instead.)
    "api-gateway-region-split",
    # The global and API Gateway stacks outside the monitoring Region, so both
    # create their own alarms and an alert topic, with the topics' SNS
    # encryption and the composite inputs' alarm-action acknowledgments.
    "monitoring-region-split",
    "fsx-enabled",
    "all-features-enabled",
    "three-regions",
    "aurora-pgvector-enabled",
    # Exercises the Volcano image-mirror registry override (no new resources,
    # just the basic.image_registry override on the HelmInstallCharts CR).
    "volcano-mirror-enabled",
    "analytics-enabled",
    # ``analytics-enabled-hyperpod-canvas`` exercises *both* analytics
    # sub-toggles in a single synth — it subsumes the coverage that
    # dedicated ``analytics-enabled-hyperpod`` and
    # ``analytics-enabled-canvas`` entries would give us individually.
    # Keeping only the combined variant in the nag matrix avoids two
    # redundant full-app synths without losing IAM surface coverage,
    # because both sub-toggles layer on top of the baseline
    # ``analytics-enabled`` IAM surface independently.
    "analytics-enabled-hyperpod-canvas",
    # The traffic-dial controller's IAM role is new in v6.4: enforce mode is
    # its maximal shape (adds globalaccelerator:UpdateEndpointGroup to the
    # wildcard-resource GA statement) and carries every suppression the
    # monitor shape uses (namespace-conditioned PutMetricData, project-scoped
    # SSM tree, DLQ without its own redrive) — so the single enforce entry
    # covers the whole controller surface under cdk-nag.
    "ga-traffic-dial-enforce",
    # The Capacity Block alert topic is built nowhere else: its SNS encryption
    # acknowledgments and the poller role's sns:Publish grant on it.
    "historical-capacity-block-alerts",
    # The opt-in vector store adds an IAM surface nothing else in this set
    # builds: the ingest Lambda's execution role (corpus-prefix object reads,
    # PutItem on the replicated table, InvokeModel on the embedding model, and
    # the X-Ray wildcard every traced Lambda carries). No other config enables
    # it, so its acknowledgments were only ever exercised by the live examples
    # harness — which is where the missing X-Ray acknowledgment surfaced.
    "vector-store-enabled",
    # The EKS Capability roles are an IAM surface no other config builds: one
    # role per capability trusted by capabilities.eks.amazonaws.com, and the
    # ACK role's opt-in AWS managed policies with their acknowledgment.
    "eks-capabilities-enabled",
    # The supportability collector adds its own IAM role, EC2 read actions,
    # table-scoped Query/PutItem/BatchWriteItem grant, EventBridge DLQ, and
    # Lambda async retry configuration. The supportability-enabled entry is
    # the only config that synthesizes that surface.
    "supportability-enabled",
    # AWS PCS, both modes. Existing mode adds the manifest-processor role's
    # pcs:GetCluster and Secrets Manager reads (exact ARNs, the latter from a
    # custom resource's output). Managed mode adds the compute node role under
    # /aws-pcs/ (two AWS managed policies with their acknowledgments, the
    # lifecycle-script prefix and lifecycle log-group wildcards), the AMI
    # lookup Lambda (DescribeImages and the public SSM parameter path) and
    # its cr.Provider role.
    "pcs-existing",
    "pcs-managed-with-slinky-and-fsx",
    # The HyperPod execution role (Resource::* for the documented ENI/ECR/Pod
    # Identity actions, the lifecycle-script prefix) and the all-traffic
    # security-group rules carry scoped acknowledgments that must stay exact.
    "hyperpod-enabled",
}

NAG_CONFIGS: list[tuple[str, dict[str, Any]]] = [
    (name, overrides) for name, overrides in CONFIGS if name in _NAG_CONFIG_NAMES
]

# Sanity check — if someone renames a config in CONFIGS but forgets to
# update _NAG_CONFIG_NAMES, this catches it at import time rather than
# silently running fewer configs.
assert len(NAG_CONFIGS) == len(_NAG_CONFIG_NAMES), (
    f"NAG_CONFIGS has {len(NAG_CONFIGS)} entries but expected "
    f"{len(_NAG_CONFIG_NAMES)}. Check that _NAG_CONFIG_NAMES matches "
    f"the names in CONFIGS: missing = "
    f"{_NAG_CONFIG_NAMES - {n for n, _ in NAG_CONFIGS}}"
)
