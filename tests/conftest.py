"""
Shared pytest fixtures and configuration. Also routes every `aws_cdk.App()`
built without an `outdir` into a session-owned temp root and reaps each test's
assemblies in the background: aws-cdk-lib otherwise leaves one
`$TMPDIR/cdk.outXXXXXX` per App (~150 MB once synthesized) behind forever,
which cost a full local run about 25 GiB

This module provides common fixtures used across multiple test modules,
including mock Kubernetes clients, sample manifests, and configuration objects.
"""

import contextlib
import os
import shutil
import signal
import sys
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, NonCallableMock, patch

import pytest
from click.testing import CliRunner

from gco.models import (
    ClusterConfig,
    HealthStatus,
    ResourceThresholds,
    ResourceUtilization,
)

# ============================================================================
# Process-wide: no ambient AWS credentials reach the test process
# ============================================================================
#
# CI runs the suite with no AWS credentials at all, so any boto3 call a test
# leaves unmocked fails fast with NoCredentialsError there. A developer
# machine is different: ``~/.aws/credentials``, ``AWS_PROFILE``, exported
# keys, or an SSO cache give that same unmocked call a real identity. Caught
# live on 2026-10-04: ``tests/test_stacks.py`` run from a shell with
# administrator credentials, while a live-validation deployment was up,
# drove ``StackManager.destroy_orchestrated`` through two tests whose class
# was exempt from the sweep guard below but mocked only the SG helpers. The
# real implicit log-group sweep deleted the live stacks' Lambda, EKS and
# Container Insights log groups (28 ``DeleteLogGroup`` calls in CloudTrail)
# and the real bastion sweep terminated an operator's SSM bastion; the
# validation harness then refused to tear the deployment down because the
# log-group generations it had checkpointed were gone.
#
# Make every pytest process look like CI before anything else imports boto3:
# drop the credential and profile variables, point the shared credentials
# and config files at paths that do not exist, and disable the instance
# metadata credential provider. The CI job's default Region is mirrored so a
# client built without an explicit Region behaves the same here as there.
# Tests that need credentials set their own (``tests/_floci.py`` installs the
# emulator session's throwaway key over these; ``test_addons_cli.py`` and
# friends export ``testing``), which nests over this and wins.
for _variable in (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_ROLE_ARN",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_BEARER_TOKEN_BEDROCK",
):
    os.environ.pop(_variable, None)
_NO_AWS_FILE = str(Path(__file__).resolve().parent / ".no-aws-credentials-in-tests")
os.environ["AWS_SHARED_CREDENTIALS_FILE"] = _NO_AWS_FILE
os.environ["AWS_CONFIG_FILE"] = _NO_AWS_FILE
os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")

# tests/_floci.py hosts the session fixtures for the opt-in Floci emulator
# layer (see docs/FLOCI_TESTING.md). Registering it as a plugin makes those
# fixtures resolvable from the tests/test_floci_*.py modules without each of
# them re-importing fixture symbols; when GCO_FLOCI_ENDPOINT is unset the
# modules skip at collection time and none of these fixtures ever run.
pytest_plugins = ["tests._floci"]

# ============================================================================
# Session-scoped: ensure Lambda build directories exist for CDK tests
# ============================================================================

PROJECT_ROOT = Path(__file__).resolve().parent.parent


#: Signals a test may re-dispose in this process. An ignored signal stays
#: ignored in every child started afterwards, so one test that left SIGTERM
#: ignored made the subprocesses of later tests on the same worker
#: unkillable. (Windows has no SIGHUP.)
_RESTORED_SIGNALS = tuple(
    getattr(signal, name) for name in ("SIGHUP", "SIGINT", "SIGTERM") if hasattr(signal, name)
)


@pytest.fixture(autouse=True)
def _signal_dispositions_are_restored():
    saved = {signum: signal.getsignal(signum) for signum in _RESTORED_SIGNALS}
    yield
    for signum, handler in saved.items():
        # getsignal() is None for a handler not installed from Python.
        if handler is not None and signal.getsignal(signum) is not handler:
            signal.signal(signum, handler)


@pytest.fixture(scope="session", autouse=True)
def ensure_lambda_build_dirs():
    """Prepare every ignored Lambda asset before in-process CDK synthesis.

    CI normally supplies source-current assets through the composite build
    action. The shared production entry point is still invoked here so direct
    pytest execution from a fresh checkout has the same precondition as raw
    ``app.py`` and CLI-managed CDK execution.
    """
    from cli.stacks import cdk_asset_consumer

    with cdk_asset_consumer(PROJECT_ROOT):
        yield


# ============================================================================
# Session-scoped: neutralize StackManager Lambda rebuilds during tests
# ============================================================================
#
# ``StackManager.synth()`` / ``diff()`` and ``deploy()`` all call
# ``_ensure_lambda_build()``. Production builders now use per-asset
# interprocess locks, unique staging trees, completion manifests, and atomic
# rename publication, so they never mutate a final build directory in place.
# Tests still should not perform real pip/npm installs against the checkout:
# the composite action prepares it before pytest in CI, and
# ``ensure_lambda_build_dirs`` above handles the local-development case.
# Patch only the real repository root; tests that intentionally exercise asset
# preparation against ``tmp_path`` continue through the production code.
@pytest.fixture(scope="session", autouse=True)
def _neutralize_lambda_build(ensure_lambda_build_dirs):  # dep order only
    from cli import stacks as _stacks

    real_root = PROJECT_ROOT.resolve()
    orig_ensure = _stacks.StackManager._ensure_lambda_build

    def _guarded_ensure(self):
        try:
            same = Path(self.project_root).resolve() == real_root
        except OSError:
            same = False
        if same:
            return
        return orig_ensure(self)

    _stacks.StackManager._ensure_lambda_build = _guarded_ensure
    try:
        yield
    finally:
        _stacks.StackManager._ensure_lambda_build = orig_ensure


# ============================================================================
# Every App() without an outdir synthesizes under pytest's control
# ============================================================================
#
# aws-cdk-lib gives an ``App`` constructed without ``outdir`` (and without
# ``CDK_OUTDIR``) a fresh ``$TMPDIR/cdk.outXXXXXX`` the moment it is built, and
# nothing ever removes it. The suite constructs about 160 such Apps across 27
# modules; every synthesized assembly stages the Lambda bundles and container
# build contexts, so one full local run left roughly 25 GiB behind. On
# 2026-10-30 that filled the work disk twice, the second time killing a live
# release validation's deploy with ENOSPC. CI runners are discarded after each
# job, which is why the leak never showed there.
#
# The session fixture routes every default-outdir App into a directory under a
# session-owned root; the function fixture hands the directories created during
# each test to a background reaper as soon as the test finishes (a synthesized
# regional assembly is ~150 MB, and removing it inline would add up to a second
# per App to the synth-heavy modules), so peak usage stays at about one test's
# assemblies. An App built by a higher-scoped fixture is constructed before the
# function fixture takes its snapshot, so it is left alone until the root goes
# at session end. Apps that pass ``outdir`` explicitly and the ``CDK_OUTDIR``
# escape hatch are untouched.
_CDK_DEFAULT_OUTDIRS: list[Path] = []
_CDK_OUTDIR_REAPERS: list[threading.Thread] = []


def _remove_trees(paths: list[Path]) -> None:
    for path in paths:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def _cdk_default_outdirs_are_session_owned():
    try:
        import aws_cdk
    except ModuleNotFoundError:
        # The integration jobs install the project without the ``cdk`` extra
        # (integration:pytest:cross-module, integration:docker:mooncake-image);
        # with no aws-cdk-lib there is no App to route and nothing to reap.
        yield
        return

    root = Path(tempfile.mkdtemp(prefix="cdk.out-pytest-"))
    original_init = aws_cdk.App.__init__

    def _init(self, *, outdir=None, **kwargs):
        if outdir is None and not os.environ.get("CDK_OUTDIR"):
            outdir = tempfile.mkdtemp(prefix="app-", dir=root)
            _CDK_DEFAULT_OUTDIRS.append(Path(outdir))
        original_init(self, outdir=outdir, **kwargs)

    aws_cdk.App.__init__ = _init
    try:
        yield
    finally:
        aws_cdk.App.__init__ = original_init
        for reaper in _CDK_OUTDIR_REAPERS:
            reaper.join(timeout=60)
        _CDK_OUTDIR_REAPERS.clear()
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(autouse=True)
def _cdk_default_outdirs_are_removed_after_each_test(_cdk_default_outdirs_are_session_owned):
    first_new = len(_CDK_DEFAULT_OUTDIRS)
    yield
    created = _CDK_DEFAULT_OUTDIRS[first_new:]
    del _CDK_DEFAULT_OUTDIRS[first_new:]
    if not created:
        return
    _CDK_OUTDIR_REAPERS[:] = [reaper for reaper in _CDK_OUTDIR_REAPERS if reaper.is_alive()]
    reaper = threading.Thread(
        target=_remove_trees, args=(created,), name="cdk-outdir-reaper", daemon=True
    )
    reaper.start()
    _CDK_OUTDIR_REAPERS.append(reaper)


# ============================================================================
# Function-scoped: never run the real ECR deploy hooks during unit tests
# ============================================================================
#
# cdk.json ships ``volcano_image_mirror.enabled=true``, so ``StackManager.deploy()``
# invokes ``_mirror_images_if_enabled`` on every call. Left real, that reaches
# boto3 STS / a container runtime and fails the many ``test_deploy_*`` cases with
# ``NoCredentialsError`` (and would attempt real ECR copies) on CI. Every regional
# deploy that succeeds also calls ``_put_missing_lifecycle_policies``, which lists
# the Region's ECR repositories through boto3. No-op each hook for every test
# except the class that exercises it with ECR mocked.
_REAL_DEPLOY_ECR_HOOK_TESTS = {
    "_mirror_images_if_enabled": "TestAutoMirrorOnDeploy",
    "_put_missing_lifecycle_policies": "TestLifecyclePoliciesOnDeploy",
}


@pytest.fixture(autouse=True)
def _no_real_deploy_ecr_hooks(request):
    from cli import stacks as _stacks

    test_class = request.cls.__name__ if request.cls is not None else None
    with contextlib.ExitStack() as hooks:
        for hook, exercising_class in _REAL_DEPLOY_ECR_HOOK_TESTS.items():
            if test_class != exercising_class:
                hooks.enter_context(patch.object(_stacks.StackManager, hook, return_value=None))
        yield


# ============================================================================
# Function-scoped: never read the developer's real kubeconfig from tests
# ============================================================================
#
# ``cli.kubectl_helpers.update_kubeconfig`` reads the kubeconfig that
# ``aws eks update-kubeconfig`` would write and, when the cluster entry is
# already pinned to a local tunnel, deliberately leaves it alone and skips the
# refresh. That is the right production behaviour and the wrong thing to let a
# test observe: on a machine where a past ``gco cluster tunnel`` (or a live
# validation run) left ``gco-us-east-1`` pinned in ``~/.kube/config``, every
# test that expects the refresh subprocess to run fails, while CI — with no
# kubeconfig at all — passes. Point ``KUBECONFIG`` at a per-test path that does
# not exist so the helper sees the same empty world everywhere. Tests that
# exercise the pinning itself write their own file and set the variable
# themselves, which nests over this one and wins.


@pytest.fixture(autouse=True)
def _isolated_kubeconfig(monkeypatch, tmp_path):
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / ".kube-isolated" / "config"))


# ============================================================================
# Function-scoped: never let a test leave a mock boto3 default session behind
# ============================================================================
#
# ``boto3.client()`` and ``boto3.resource()`` build on the module-level
# ``boto3.DEFAULT_SESSION``, which boto3 creates lazily on first use. A test
# that patches ``boto3.Session`` while the code under test calls one of those
# module-level helpers creates that default session from the mock, and
# ``patch`` restores ``boto3.Session`` on exit but not ``DEFAULT_SESSION``.
# Every later test on the same worker that builds a real client through
# ``boto3.client()`` then receives a ``MagicMock``, and ``Stubber`` fails on
# it with "'ParamValidator' object has no attribute '_validate_<MagicMock
# ...>'". The ``BedrockCapacityAdvisor.get_recommendation`` tests in
# ``tests/test_capacity.py`` do exactly that (the capacity-history lookup
# calls ``boto3.resource("dynamodb")``), so ``tests/test_transaction_search.py``
# failed whenever xdist ran it after them on the same worker: an
# order-dependent failure that surfaced when sharding changed worker
# composition. Put the previous default session back whenever a test leaves a
# mock in its place. Only a leaked mock is reverted; a real default session a
# test creates is kept, so its botocore model cache keeps serving later tests.
@pytest.fixture(autouse=True)
def _no_leaked_mock_boto3_default_session():
    import boto3

    previous = boto3.DEFAULT_SESSION
    yield
    leaked = boto3.DEFAULT_SESSION
    if leaked is not previous and isinstance(leaked, NonCallableMock):
        boto3.DEFAULT_SESSION = previous


# ============================================================================
# Function-scoped: put back the __main__ module a test replaced
# ============================================================================
#
# Streamlit's script runner, which the dashboard tests drive through
# ``AppTest``, installs a fake ``__main__`` module whose ``__file__`` is the
# test's temporary script and never puts the real one back
# (``streamlit/runtime/scriptrunner/script_runner.py``). A ``spawn`` child
# process re-imports its parent's ``__main__`` from that file, so a later test
# on the same worker that starts one (the advisory-lock tests in
# ``test_managed_config.py``) had its child run the dashboard test's script,
# fail with ``NameError: name '__args' is not defined``, and time out: an
# order-dependent failure that surfaced when sharding changed worker
# composition.
@pytest.fixture(autouse=True)
def _main_module_is_restored():
    previous = sys.modules.get("__main__")
    yield
    if previous is not None and sys.modules.get("__main__") is not previous:
        sys.modules["__main__"] = previous


# ============================================================================
# Function-scoped: never touch the real mission-memory table from tests
# ============================================================================
#
# The Mission engine factory wires a ``MissionMemoryStore`` into every
# live-dispatcher engine: terminal verdicts write a memory item (SSM name
# lookup -> Bedrock embedding -> DynamoDB PutItem) and sampling sessions
# retrieve similar past missions. Both paths are best-effort and swallow
# every failure, so on a credential-less CI host they silently no-op — but on
# a developer machine with live credentials and a deployed stack they would
# embed and write *test* sessions into the real institutional-memory table.
# Neutralise the single construction seam for every test; memory-specific
# tests construct engines directly with stub stores (or patch this seam
# themselves, which nests over this one and wins).


@pytest.fixture(autouse=True)
def _no_real_mission_memory():
    from gco_mcp.mission import _engine_factory as _factory
    from gco_mcp.mission import deployment as _deployment

    # ``gco mission`` / ``gco swarm`` store the CLI's project and global
    # Region process-wide (mission.deployment.configure); a CLI test must
    # not leave them behind for the next test in the same worker.
    saved = (
        _deployment._configured_project_name,
        _deployment._configured_global_region,
        _deployment._configured_project_root,
    )
    try:
        with patch.object(_factory, "_build_memory_store", return_value=None):
            yield
    finally:
        (
            _deployment._configured_project_name,
            _deployment._configured_global_region,
            _deployment._configured_project_root,
        ) = saved


# ============================================================================
# Function-scoped: never make real AWS calls from the destroy-cleanup helpers
# ============================================================================
#
# ``StackManager.destroy_orchestrated`` runs a set of boto3/AWS-CLI-backed
# sweeps around the stack deletions: the ephemeral-bastion sweep (EC2
# TerminateInstances), the backup-vault purge
# (Backup StopBackupJob and DeleteRecoveryPoint), the EKS security-group
# watchdog and its final pass, the implicit log-group sweep (CloudWatch
# DeleteLogGroup on every Lambda/EKS/Container Insights group the stacks
# imply), the sweep of explicit log groups Lambda recreated
# after CloudFormation deleted them, the listing of the monitoring stack's
# functions around a keep-control-plane update (CloudFormation
# ListStackResources), bastion IAM retirement, the traffic-dial
# SSM purge, and the post-regional EBS volume and add-on SSM sweeps.
# Orchestration tests that mock ``destroy`` / ``list_stacks`` but not these
# helpers otherwise fire real AWS calls: slow and non-hermetic, and outright
# destructive when ``config.project_name`` resolves to a live value (see the
# credential scrub at the top of this module for the day that happened).
#
# Every helper is no-oped for every test, except the exact helpers a test
# class (or module-level test) owns and exercises for real with its own boto3
# mocks. The map is per helper, not per class: a class that owns the SG
# watchdog still gets the log-group and bastion sweeps stubbed, which is the
# gap the 2026-10-04 incident fell through. Tests that assert one of these
# methods was called still patch it locally, so their patch nests over this
# one and wins.
_DESTROY_CLEANUP_STUBS: dict[str, object] = {
    "cleanup_orphaned_bastions": 0,
    # The orchestrator reads the outcome (``resource_status``) to decide
    # whether a failed global-stack delete is retried, so stub a real one.
    "_cleanup_backup_vault": {
        "status": "not-needed",
        "deleted_recovery_points": 0,
        "stopped_backup_jobs": [],
        "errors": [],
    },
    # Backup StopBackupJob on the global vault's unfinished jobs.
    "_stop_backup_vault_jobs": {"stopped": [], "unstoppable": [], "errors": []},
    "_cleanup_eks_security_groups": None,
    "_start_eks_sg_watchdog": MagicMock(),
    "_collect_implicit_log_groups": {},
    "_cleanup_implicit_log_groups": {"deleted": [], "missing": [], "errors": []},
    "_collect_stack_identities": {},
    "_cleanup_regenerated_log_groups": {"deleted": [], "errors": []},
    "_collect_stack_functions": None,
    "_removed_function_log_groups": {},
    "_cleanup_bastion_iam": {"completed_steps": 0, "absent_steps": 0, "errors": []},
    "_detach_stack_roles_from_instance_profiles": {"detached": [], "errors": []},
    "_cleanup_traffic_dial_parameters": {"deleted": [], "errors": []},
    "_cleanup_addon_parameters": {"deleted": [], "errors": []},
    # The post-regional EBS sweep calls EC2 DeleteVolume. Left real, an
    # orchestration test that names a live regional stack would destroy that
    # cluster's Prometheus/Grafana data — the most destructive helper here.
    "_cleanup_cluster_volumes": {"deleted": [], "surviving": [], "errors": []},
    # The ECR replication guard (cli/ecr_replication.py) reads the global
    # stack's template and the registry on every deploy that reaches the
    # global stack and before its destroy, and rewrites the registry's
    # replication configuration after it.
    "_ecr_replication_deploy_preflight": None,
    "_ecr_replication_destroy_preflight": None,
    "_remove_gco_replication_rules": 0,
    # Every deploy asks API Gateway whether it accepts the APIs' TLS security
    # policy, by creating and deleting a REST API (cli/stacks/api_tls.py).
    "check_api_tls_policies": None,
}
# Owner -> the helpers it exercises for real. An owner is a test class name,
# a module-level test function name, or a test module name (its file stem);
# a test unions the helpers of every key that applies to it.
_DESTROY_CLEANUP_OWNERS: dict[str, frozenset[str]] = {
    "TestCleanupOrphanedBastions": frozenset({"cleanup_orphaned_bastions"}),
    "test_cleanup_orphaned_bastions_filters_stacks_and_parallelizes": frozenset(
        {"cleanup_orphaned_bastions"}
    ),
    "test_cleanup_orphaned_bastions_default_strict_and_empty_inputs": frozenset(
        {"cleanup_orphaned_bastions"}
    ),
    # The vault sweep stops the vault's unfinished backup jobs first, through
    # the same mocked Backup client.
    "TestCleanupBackupVault": frozenset({"_cleanup_backup_vault", "_stop_backup_vault_jobs"}),
    "TestStopBackupVaultJobs": frozenset({"_stop_backup_vault_jobs"}),
    "TestEksSecurityGroupCleanup": frozenset({"_cleanup_eks_security_groups"}),
    "TestCleanupEksSecurityGroups": frozenset({"_cleanup_eks_security_groups"}),
    "TestEksSgWatchdog": frozenset({"_start_eks_sg_watchdog", "_cleanup_eks_security_groups"}),
    "TestImplicitLogGroupCleanup": frozenset(
        {"_collect_implicit_log_groups", "_cleanup_implicit_log_groups"}
    ),
    "TestRegeneratedLogGroupCleanup": frozenset(
        {"_collect_stack_identities", "_cleanup_regenerated_log_groups"}
    ),
    # A deploy that clears a stuck stack deletes the log groups it left; the
    # class drives both sweeps through its own CloudFormation and Logs mocks.
    "TestCheckAndFixStuckStack": frozenset(
        {"_cleanup_implicit_log_groups", "_cleanup_regenerated_log_groups"}
    ),
    "TestRemovedFunctionLogGroups": frozenset(
        {
            "_collect_stack_functions",
            "_removed_function_log_groups",
            "_cleanup_implicit_log_groups",
        }
    ),
    "TestBastionIamCleanup": frozenset({"_cleanup_bastion_iam"}),
    "TestRoleInstanceProfileDetach": frozenset({"_detach_stack_roles_from_instance_profiles"}),
    "TestTrafficDialParameterCleanup": frozenset({"_cleanup_traffic_dial_parameters"}),
    "TestAddonParameterCleanup": frozenset({"_cleanup_addon_parameters"}),
    "TestClusterVolumeCleanup": frozenset({"_cleanup_cluster_volumes"}),
    "test_ecr_replication": frozenset(
        {
            "_ecr_replication_deploy_preflight",
            "_ecr_replication_destroy_preflight",
            "_remove_gco_replication_rules",
        }
    ),
    # Floci layer: drives the real method against the local emulator, so the
    # no-op stub would defeat the entire point of the module.
    "TestClusterVolumeSweepOverTheWire": frozenset({"_cleanup_cluster_volumes"}),
    # Drives the check through its own fake CloudFormation and API Gateway.
    "test_api_tls_policy_check": frozenset({"check_api_tls_policies"}),
    # Patches every sweep itself to assert the wiring; owns none for real.
    "TestDestroyOrchestratedImplicitCleanupWiring": frozenset(),
}


# ============================================================================
# Function-scoped: never run the stuck-stack pre-check against real AWS
# ============================================================================
#
# ``StackManager.deploy()`` runs ``_check_and_fix_stuck_stack`` before every
# deployment. Left real, it creates its own boto3 CloudFormation client and
# calls ``describe_stacks`` — and for a stack in a genuinely stuck state
# (ROLLBACK_COMPLETE and friends) it proceeds to ``delete_stack``. That is
# non-hermetic in both directions: on a developer machine with live
# credentials, any ``test_deploy_*`` case that names a real stack reads it (and
# in a stuck state would *delete* it); on a shard worker where an earlier test
# leaked a ``boto3.client`` mock, ``describe_stacks`` returns a MagicMock and
# the identity validation fails with "CloudFormation returned an invalid
# identity" — an order-dependent failure that surfaced when sharding changed
# worker composition. No-op the pre-check for every test except the classes
# that exercise it directly with their own boto3 mocks; tests that assert it
# was called still patch it locally, so their patch nests over this one and
# wins.
_STUCK_STACK_PRECHECK_OWNERS = {
    "TestCheckAndFixStuckStack",
    "TestStrictDeployStackOwnership",
    # Floci layer: drives the real pre-check against a rolled-back stack in
    # the local emulator, so the no-op stub would defeat the module.
    "TestStuckStackRecoveryOverTheWire",
}


@pytest.fixture(autouse=True)
def _no_real_stuck_stack_precheck(request):
    if request.cls is not None and request.cls.__name__ in _STUCK_STACK_PRECHECK_OWNERS:
        yield
        return
    from cli import stacks as _stacks

    with patch.object(_stacks.StackManager, "_check_and_fix_stuck_stack", return_value=None):
        yield


@pytest.fixture(autouse=True)
def _no_real_destroy_cleanup_aws_calls(request):
    owners = [request.module.__name__.rsplit(".", 1)[-1], request.function.__name__]
    if request.cls is not None:
        owners.append(request.cls.__name__)
    owned = frozenset().union(*(_DESTROY_CLEANUP_OWNERS.get(name, frozenset()) for name in owners))
    from contextlib import ExitStack

    from cli import stacks as _stacks

    with ExitStack() as stack:
        for helper, stub in _DESTROY_CLEANUP_STUBS.items():
            if helper in owned:
                continue
            stack.enter_context(patch.object(_stacks.StackManager, helper, return_value=stub))
        yield


# ============================================================================
# Model Fixtures
# ============================================================================


@pytest.fixture
def sample_thresholds():
    """Create sample resource thresholds."""
    return ResourceThresholds(cpu_threshold=80, memory_threshold=85, gpu_threshold=90)


@pytest.fixture
def sample_utilization():
    """Create sample resource utilization."""
    return ResourceUtilization(cpu=50.0, memory=60.0, gpu=30.0)


@pytest.fixture
def sample_cluster_config(sample_thresholds):
    """Create sample cluster configuration."""
    return ClusterConfig(
        region="us-east-1",
        cluster_name="gco-us-east-1",
        kubernetes_version="1.37",
        addons=["metrics-server"],
        resource_thresholds=sample_thresholds,
    )


@pytest.fixture
def sample_health_status(sample_thresholds, sample_utilization):
    """Create sample health status."""
    return HealthStatus(
        cluster_id="gco-us-east-1",
        region="us-east-1",
        timestamp=datetime.now(UTC),
        status="healthy",
        resource_utilization=sample_utilization,
        thresholds=sample_thresholds,
        active_jobs=5,
    )


# ============================================================================
# Kubernetes Manifest Fixtures
# ============================================================================


@pytest.fixture
def sample_deployment_manifest():
    """Create sample Kubernetes Deployment manifest."""
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "test-app", "namespace": "default"},
        "spec": {
            "replicas": 2,
            "selector": {"matchLabels": {"app": "test"}},
            "template": {
                "metadata": {"labels": {"app": "test"}},
                "spec": {
                    "containers": [
                        {
                            "name": "app",
                            "image": "docker.io/nginx:latest",
                            "ports": [{"containerPort": 80}],
                            "resources": {
                                "requests": {"cpu": "100m", "memory": "128Mi"},
                                "limits": {"cpu": "500m", "memory": "512Mi"},
                            },
                        }
                    ]
                },
            },
        },
    }


@pytest.fixture
def sample_job_manifest():
    """Create sample Kubernetes Job manifest."""
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": "test-job", "namespace": "gco-jobs"},
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "worker",
                            "image": "public.ecr.aws/test/worker:v1",
                            "resources": {
                                "requests": {"cpu": "1", "memory": "2Gi"},
                                "limits": {"cpu": "2", "memory": "4Gi"},
                            },
                        }
                    ],
                    "restartPolicy": "Never",
                }
            }
        },
    }


@pytest.fixture
def sample_gpu_job_manifest():
    """Create sample GPU Job manifest."""
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": "gpu-training-job", "namespace": "gco-jobs"},
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "trainer",
                            "image": "docker.io/pytorch/pytorch:latest",
                            "resources": {
                                "requests": {"cpu": "4", "memory": "16Gi", "nvidia.com/gpu": "1"},
                                "limits": {"cpu": "8", "memory": "32Gi", "nvidia.com/gpu": "1"},
                            },
                        }
                    ],
                    "restartPolicy": "Never",
                    "tolerations": [
                        {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}
                    ],
                }
            }
        },
    }


@pytest.fixture
def sample_configmap_manifest():
    """Create sample ConfigMap manifest."""
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "test-config", "namespace": "default"},
        "data": {"config.yaml": "key: value\nother: setting"},
    }


# ============================================================================
# Mock Fixtures
# ============================================================================


@pytest.fixture
def mock_k8s_config():
    """Mock Kubernetes configuration loading."""
    with (
        patch("kubernetes.config.load_incluster_config") as mock_incluster,
        patch("kubernetes.config.load_kube_config") as mock_kubeconfig,
    ):
        mock_incluster.side_effect = Exception("Not in cluster")
        mock_kubeconfig.return_value = None
        yield {"incluster": mock_incluster, "kubeconfig": mock_kubeconfig}


@pytest.fixture
def mock_k8s_clients():
    """Mock Kubernetes API clients."""
    with (
        patch("kubernetes.client.CoreV1Api") as mock_core,
        patch("kubernetes.client.AppsV1Api") as mock_apps,
        patch("kubernetes.client.BatchV1Api") as mock_batch,
        patch("kubernetes.client.CustomObjectsApi") as mock_custom,
    ):
        yield {
            "core_v1": mock_core.return_value,
            "apps_v1": mock_apps.return_value,
            "batch_v1": mock_batch.return_value,
            "custom_objects": mock_custom.return_value,
        }


@pytest.fixture
def mock_secrets_manager():
    """Mock AWS Secrets Manager client."""
    with patch("boto3.client") as mock_boto:
        mock_client = MagicMock()
        mock_client.get_secret_value.return_value = {
            "SecretString": '{"token": "test-secret-token"}'
        }
        mock_boto.return_value = mock_client
        yield mock_client


# ============================================================================
# Configuration Fixtures
# ============================================================================


@pytest.fixture
def valid_cdk_context():
    """Create valid CDK context for ConfigLoader tests."""
    return {
        "project_name": "gco",
        "deployment_regions": {
            "global": "us-east-2",
            "api_gateway": "us-east-2",
            "monitoring": "us-east-2",
            "regional": ["us-east-1", "us-west-2"],
        },
        "kubernetes_version": "1.37",
        "resource_thresholds": {"cpu_threshold": 80, "memory_threshold": 85, "gpu_threshold": 90},
        "global_accelerator": {
            "name": "gco-accelerator",
            "health_check_grace_period": 30,
            "health_check_interval": 30,
            "health_check_timeout": 5,
            "health_check_path": "/api/v1/health",
        },
        "alb_config": {
            "health_check_interval": 30,
            "health_check_timeout": 5,
            "healthy_threshold": 2,
            "unhealthy_threshold": 2,
        },
        "manifest_processor": {
            "replicas": 3,
            "resource_limits": {"cpu": "1000m", "memory": "2Gi"},
        },
        "job_validation_policy": {
            "allowed_namespaces": ["gco-jobs"],
            "resource_quotas": {
                "max_cpu_per_manifest": "10",
                "max_memory_per_manifest": "32Gi",
                "max_gpu_per_manifest": 4,
            },
        },
        "api_gateway": {
            "throttle_rate_limit": 1000,
            "throttle_burst_limit": 2000,
            "log_level": "INFO",
            "metrics_enabled": True,
            "tracing_enabled": True,
        },
        "tags": {"Environment": "test", "Project": "gco"},
    }


# ============================================================================
# CLI Fixtures
# ============================================================================


@pytest.fixture
def runner() -> CliRunner:
    """A Click test runner for invoking CLI commands in-process."""
    return CliRunner()
