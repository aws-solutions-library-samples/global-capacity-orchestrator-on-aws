"""
Stack management for the GCO CLI.

:class:`StackManager` runs the ``gco stacks`` lifecycle: CDK bootstrapping,
building the generated Lambda assets, deploying and destroying one stack or
every stack in dependency order, and removing what CloudFormation leaves
behind after a teardown. It is assembled from one mixin per concern, each in
its own module of this package:

    base                  the shared state, run-scoped CDK settings and callback types
    asset_builds          building the generated Lambda assets; the asset entry points
    cdk_cli               finding, running and stopping the CDK CLI
    regions               which Region each stack is deployed to and destroyed in
    cloudformation        reading stack state, waiting on it, deleting by stack ID
    deploy_diagnostics    the stuck-stack pre-check and failed-deploy diagnostics
    bootstrap             the CDKToolkit stack of each Region
    change_sets           strict deployments through prepared change sets
    ecr                   ECR replication-rule fences and the pre-deploy image mirror
    api_tls               asking API Gateway whether it accepts the APIs' TLS policy
    deploy                deploying one stack
    destroy               destroying one stack, the analytics stack included
    cleanup_*             what a teardown removes after CloudFormation: bastions,
                          ENIs and security groups, EBS volumes, log groups, IAM,
                          backup recovery points and SSM parameters
    orchestrated_deploy   ``gco stacks deploy-all``
    orchestrated_destroy  ``gco stacks destroy-all`` (and the teardown of ``gco upgrade``)
    in_place              one stack's update through a change set read before it runs
                          (``gco upgrade --in-place``)

The functions outside the manager live beside them: ``assets`` (the build
manifest that proves a generated asset current, its locks and atomic
publication), ``file_locks``, ``cdk_json`` (the cdk.json transaction lock and
serializer), ``feature_toggles`` (``get_*_config`` / ``update_*_config``),
``ordering`` (stack classification and deploy/destroy order), ``addons``
(add-on status records) and ``change_safety`` (whether a change set can
delete or replace a stateful resource).

Every name other code uses is re-exported here, so ``from cli.stacks import X``
works whichever module defines ``X``. A test that patches a name patches it in
the module that looks it up, for example ``cli.stacks.deploy._detect_container_runtime``.

Key design decisions:
    - Global, API Gateway and monitoring stacks deploy one at a time; regional
      stacks deploy in parallel when --parallel asks for it
    - Generated Lambda builds are checked before every CDK command that
      evaluates app.py and rebuilt only when their sources changed
    - The container runtime is auto-detected; CDK_DOCKER overrides it
    - Destructive operations require -y/--yes confirmation
    - Stack status is read from CloudFormation, never cached locally

Environment variables:
    CDK_DOCKER: Override container runtime (default: auto-detect Docker/Finch/Podman)
    AWS_REGION: Default region for single-region operations
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .addons import (
    ADDON_FAILED_STATUS,
    ADDON_HEALTHY_STATUSES,
    ADDON_TEARDOWN_STATUS,
    AddonRecord,
    read_addon_status,
)
from .api_tls import ApiTlsPolicyRefusedError, ApiTlsTarget
from .asset_builds import (
    _CDK_ASSET_CONSUMER_MAX_ATTEMPTS,
    _LAMBDA_SOURCE_COPY_IGNORE_PATTERNS,
    _LAMBDA_ZIP_UNZIPPED_LIMIT_BYTES,
    DEV_CONTAINER_ENV_VAR,
    DEV_CONTAINER_NPM_PREFIX,
    _asset_build_timeout_seconds,
    _lambda_zip_unzipped_size,
    _running_in_dev_container,
    _thread_asset_consumers,
    cdk_asset_consumer,
    prepare_cdk_assets,
)
from .assets import (
    _ASSET_SOURCE_EXCLUDED,
    _ASSET_SOURCE_REPORT_LIMIT,
    _ASSET_SOURCE_ROOTS,
    _CLI_BUILT_LAMBDA_SOURCES,
    _HELM_CDK_ASSET,
    _INFERENCE_STREAMING_CDK_ASSET,
    _KUBECTL_CDK_ASSET,
    _LAMBDA_BUILD_MANIFEST,
    _LAMBDA_SOURCE_IGNORED_DIRECTORIES,
    _LAMBDA_SOURCE_IGNORED_FILES,
    _SUPPORTABILITY_CDK_ASSET,
    CDK_ASSET_SPECS,
    AssetPermissionError,
    _asset_build_is_fresh_unlocked,
    _asset_input_digests,
    _asset_tree_digest,
    _asset_tree_is_world_readable,
    _asset_tree_paths,
    _hidden_from_other_users,
    _lambda_asset_lock,
    _modes_gate_reads,
    _normalize_asset_modes,
    _prepare_lambda_asset,
    _publish_staged_asset,
    _published_while_waiting,
    _read_build_manifest,
    _recover_interrupted_asset_publish,
    _safe_rmtree,
    _skip_asset_source_directory,
    _skip_asset_source_file,
    _thread_asset_locks,
    _write_build_manifest,
    check_asset_sources_readable,
    normalize_staged_asset_modes,
    unreadable_asset_sources,
)
from .base import (
    ChangeSetPreparedCallback,
    CleanupOutcomeCallback,
    EcrRepositoryCreatedCallback,
    PreparedChangeSetAuthority,
    StackAuthorizationCallback,
)
from .cdk_cli import (
    CDK_TERMINATE_GRACE_SECONDS,
    CdkToolchainError,
    StackOperationTerminated,
    _cdk_library_minimum_cli_version,
    _cdk_version_key,
    _sigterm_raises_terminated,
)
from .cdk_json import (
    _CONFIG_LOCK_FILENAME,
    ConfigMutationLockError,
    _atomic_write_bytes,
    _config_mutation_lock,
    _config_process_lock,
    _find_cdk_json,
    serialize_cdk_json,
)
from .change_safety import (
    STATEFUL_RESOURCE_TYPES,
    BlockingChange,
    ChangeSetVerdict,
    ReplacementCause,
    classify_change_set,
    is_stateful_type,
)
from .cleanup_volumes import _describe_volume_record, _volume_pvc_name
from .cloudformation import StackInfo
from .deploy import _detect_container_runtime
from .feature_toggles import (
    _CLUSTER_OBSERVABILITY_DEFAULTS,
    _get_feature_config,
    _update_feature_config,
    get_analytics_config,
    get_aurora_config,
    get_cluster_observability_config,
    get_eks_cluster_config,
    get_fsx_config,
    get_hyperpod_config,
    get_local_zones_config,
    get_pcs_config,
    get_valkey_config,
    local_zone_configuration_problem,
    update_analytics_config,
    update_aurora_config,
    update_cluster_observability_config,
    update_eks_cluster_config,
    update_fsx_config,
    update_hyperpod_config,
    update_local_zones_config,
    update_pcs_config,
    update_valkey_config,
)
from .file_locks import (
    _ASSET_LOCK_TIMEOUT_SECONDS_DEFAULT,
    _FILE_LOCK_RETRY_SECONDS,
    _acquire_file_lock,
    _acquire_posix_flock,
    _ensure_windows_lock_byte,
    _file_lock_timeout_seconds,
    _release_file_lock,
    _try_shared_file_lock,
)
from .in_place import (
    IN_PLACE_CREATABLE_STATUSES,
    IN_PLACE_UPDATABLE_STATUSES,
    InPlaceUpdateMixin,
    PreparedChangeSet,
)
from .orchestrated_deploy import OrchestratedDeployMixin
from .orchestrated_destroy import OrchestratedDestroyMixin
from .ordering import (
    _is_pre_regional_stack,
    _persistent_stack_region,
    get_deploy_all_order,
    get_stack_deployment_order,
    get_stack_destroy_order,
)
from .regions import _known_cloudformation_regions

if TYPE_CHECKING:
    from ..config import GCOConfig


class StackManager(OrchestratedDestroyMixin, OrchestratedDeployMixin, InPlaceUpdateMixin):
    """Manages CDK stack operations."""


def get_stack_manager(config: GCOConfig) -> StackManager:
    """Factory function to get a StackManager instance."""
    return StackManager(config)


#: Every name the package re-exports: its public API, and the private helpers
#: other modules and the tests import from it. Patch a name in the module
#: that looks it up, not here.
__all__ = [
    "ADDON_FAILED_STATUS",
    "ADDON_HEALTHY_STATUSES",
    "ADDON_TEARDOWN_STATUS",
    "CDK_ASSET_SPECS",
    "CDK_TERMINATE_GRACE_SECONDS",
    "DEV_CONTAINER_ENV_VAR",
    "DEV_CONTAINER_NPM_PREFIX",
    "IN_PLACE_CREATABLE_STATUSES",
    "IN_PLACE_UPDATABLE_STATUSES",
    "STATEFUL_RESOURCE_TYPES",
    "_ASSET_LOCK_TIMEOUT_SECONDS_DEFAULT",
    "_ASSET_SOURCE_EXCLUDED",
    "_ASSET_SOURCE_REPORT_LIMIT",
    "_ASSET_SOURCE_ROOTS",
    "_CDK_ASSET_CONSUMER_MAX_ATTEMPTS",
    "_CLI_BUILT_LAMBDA_SOURCES",
    "_CLUSTER_OBSERVABILITY_DEFAULTS",
    "_CONFIG_LOCK_FILENAME",
    "_FILE_LOCK_RETRY_SECONDS",
    "_HELM_CDK_ASSET",
    "_INFERENCE_STREAMING_CDK_ASSET",
    "_KUBECTL_CDK_ASSET",
    "_LAMBDA_BUILD_MANIFEST",
    "_LAMBDA_SOURCE_COPY_IGNORE_PATTERNS",
    "_LAMBDA_SOURCE_IGNORED_DIRECTORIES",
    "_LAMBDA_SOURCE_IGNORED_FILES",
    "_LAMBDA_ZIP_UNZIPPED_LIMIT_BYTES",
    "_SUPPORTABILITY_CDK_ASSET",
    "AddonRecord",
    "ApiTlsPolicyRefusedError",
    "ApiTlsTarget",
    "AssetPermissionError",
    "BlockingChange",
    "CdkToolchainError",
    "ChangeSetPreparedCallback",
    "ChangeSetVerdict",
    "CleanupOutcomeCallback",
    "ConfigMutationLockError",
    "EcrRepositoryCreatedCallback",
    "PreparedChangeSet",
    "PreparedChangeSetAuthority",
    "ReplacementCause",
    "StackAuthorizationCallback",
    "StackInfo",
    "StackManager",
    "StackOperationTerminated",
    "_acquire_file_lock",
    "_acquire_posix_flock",
    "_asset_build_is_fresh_unlocked",
    "_asset_build_timeout_seconds",
    "_asset_input_digests",
    "_asset_tree_digest",
    "_asset_tree_is_world_readable",
    "_asset_tree_paths",
    "_atomic_write_bytes",
    "_cdk_library_minimum_cli_version",
    "_cdk_version_key",
    "_config_mutation_lock",
    "_config_process_lock",
    "_describe_volume_record",
    "_detect_container_runtime",
    "_ensure_windows_lock_byte",
    "_file_lock_timeout_seconds",
    "_find_cdk_json",
    "_get_feature_config",
    "_hidden_from_other_users",
    "_is_pre_regional_stack",
    "_known_cloudformation_regions",
    "_lambda_asset_lock",
    "_lambda_zip_unzipped_size",
    "_modes_gate_reads",
    "_normalize_asset_modes",
    "_persistent_stack_region",
    "_prepare_lambda_asset",
    "_publish_staged_asset",
    "_published_while_waiting",
    "_read_build_manifest",
    "_recover_interrupted_asset_publish",
    "_release_file_lock",
    "_running_in_dev_container",
    "_safe_rmtree",
    "_sigterm_raises_terminated",
    "_skip_asset_source_directory",
    "_skip_asset_source_file",
    "_thread_asset_consumers",
    "_thread_asset_locks",
    "_try_shared_file_lock",
    "_update_feature_config",
    "_volume_pvc_name",
    "_write_build_manifest",
    "cdk_asset_consumer",
    "check_asset_sources_readable",
    "classify_change_set",
    "get_analytics_config",
    "get_aurora_config",
    "get_cluster_observability_config",
    "get_deploy_all_order",
    "get_eks_cluster_config",
    "get_fsx_config",
    "get_hyperpod_config",
    "get_local_zones_config",
    "get_pcs_config",
    "get_stack_deployment_order",
    "get_stack_destroy_order",
    "get_stack_manager",
    "get_valkey_config",
    "is_stateful_type",
    "local_zone_configuration_problem",
    "normalize_staged_asset_modes",
    "prepare_cdk_assets",
    "read_addon_status",
    "serialize_cdk_json",
    "unreadable_asset_sources",
    "update_analytics_config",
    "update_aurora_config",
    "update_cluster_observability_config",
    "update_eks_cluster_config",
    "update_fsx_config",
    "update_hyperpod_config",
    "update_local_zones_config",
    "update_pcs_config",
    "update_valkey_config",
]
