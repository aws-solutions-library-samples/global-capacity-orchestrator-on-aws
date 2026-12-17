"""The botocore client settings in ``gco/aws_client_config.py``, and the guard that keeps them there.

Each named setting is pinned to its exact options and comes back as a new
``Config``, with a ``retries`` dict of its own, on every call. Every call site
that uses one is driven through its own code, with ``boto3`` patched the way
its module tests patch it, and must hand its client that setting. The guard
parses the Python under ``cli/``, ``gco/``, ``gco_mcp/`` and ``scripts/`` with
:mod:`ast` and fails on a ``botocore.config.Config(...)`` built anywhere but the
settings module, however ``Config`` was imported (by name, under an alias,
through ``botocore.config`` or ``botocore.client``, at module level or inside a
function). A file that has to keep its ``Config`` inline is listed in
:data:`ALLOWED_INLINE_CONFIGS` with the reason, and a listed site that no
longer builds one fails too. The Lambda packages under ``lambda/`` keep their
own settings and are not scanned.

One test pins the botocore behaviour the module's design rests on: building a
client rewrites the ``Config``'s ``retries`` dict in place, which is why each
function returns a new object.
"""

from __future__ import annotations

import ast
import contextlib
import functools
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.config import Config

from gco import aws_client_config
from gco.bedrock import BEDROCK_READ_TIMEOUT_SECONDS

PROJECT_ROOT = Path(__file__).resolve().parents[1]

#: The module every botocore ``Config`` is built in.
SETTINGS_MODULE = "gco/aws_client_config.py"

#: The trees the guard parses. ``lambda/`` is left out on purpose: each Lambda
#: is packaged on its own and cannot import ``gco``.
SCANNED_ROOTS = ("cli", "gco", "gco_mcp", "scripts")

#: Directories skipped wherever they occur, and any ``*-build`` directory.
EXCLUDED_DIR_NAMES = frozenset(
    {
        "__pycache__",
        ".hypothesis",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "build",
        "cdk.out",
        "dist",
        "htmlcov",
        "node_modules",
    }
)

#: ``Config`` constructions that stay where they are, keyed by (path, enclosing
#: function or class), each with the reason it cannot use the settings module.
ALLOWED_INLINE_CONFIGS: dict[tuple[str, str], str] = {
    ("scripts/accelerator_catalog.py", "discover_accelerator_catalog"): (
        "the script imports no project package by design (it reads "
        "gco/config/accelerator_catalog.json and parses gco/config/config_loader.py "
        "by path), so `python3 scripts/accelerator_catalog.py` runs from a checkout "
        "whether or not the project is installed"
    ),
}

#: Modules a botocore ``Config`` can be imported from.
_CONFIG_MODULES = frozenset({"botocore.config", "botocore.client"})


def _options(config: Config) -> dict[str, Any]:
    """Every option ``config`` holds, set or defaulted."""
    return {name: getattr(config, name) for name in sorted(Config.OPTION_DEFAULTS)}


def _effective(config: Config) -> dict[str, Any]:
    """:func:`_options` with ``retries`` in the form botocore normalizes it to.

    A ``Config`` a module holds at import (``_DYNAMODB_CONFIG``) may already
    have been through a real client in this process, and botocore rewrites
    ``max_attempts`` into ``total_max_attempts`` in place when it builds one.
    """
    options = _options(config)
    retries = options["retries"]
    if retries is not None:
        retries = dict(retries)
        if "total_max_attempts" in retries:
            retries.pop("max_attempts", None)
        elif "max_attempts" in retries:
            retries["total_max_attempts"] = retries.pop("max_attempts") + 1
        options["retries"] = retries
    return options


# ---------------------------------------------------------------------------
# The named settings
# ---------------------------------------------------------------------------

#: Each parameterless setting and the exact ``Config`` options it builds.
NAMED_SETTINGS: dict[Callable[[], Config], dict[str, Any]] = {
    aws_client_config.alb_hostname_sync_config: {
        "connect_timeout": 3,
        "read_timeout": 10,
        "retries": {"total_max_attempts": 2, "mode": "standard"},
    },
    aws_client_config.api_tls_policy_check_config: {
        "connect_timeout": 5,
        "read_timeout": 20,
        "retries": {"total_max_attempts": 1},
    },
    aws_client_config.bedrock_runtime_config: {"read_timeout": BEDROCK_READ_TIMEOUT_SECONDS},
    aws_client_config.capacity_block_search_config: {
        "retries": {"max_attempts": 10, "mode": "adaptive"},
    },
    aws_client_config.cost_bucket_lookup_config: {
        "connect_timeout": 5,
        "read_timeout": 10,
        "retries": {"max_attempts": 3, "mode": "standard"},
    },
    aws_client_config.cost_report_bucket_config: {
        "connect_timeout": 5,
        "read_timeout": 60,
        "retries": {"max_attempts": 3, "mode": "standard"},
    },
    aws_client_config.in_cluster_lookup_config: {
        "connect_timeout": 3,
        "read_timeout": 10,
        "retries": {"max_attempts": 2, "mode": "standard"},
    },
    aws_client_config.in_cluster_store_config: {
        "connect_timeout": 3,
        "read_timeout": 10,
        "retries": {"max_attempts": 3, "mode": "standard"},
    },
    aws_client_config.job_queue_consumer_config: {
        "connect_timeout": 3,
        "read_timeout": 15,
        "retries": {"max_attempts": 3, "mode": "standard"},
    },
    aws_client_config.live_validation_retry_config: {
        "retries": {"mode": "adaptive", "max_attempts": 12},
    },
    aws_client_config.service_quotas_config: {
        "retries": {"max_attempts": 10, "mode": "adaptive"},
    },
    aws_client_config.synth_availability_zone_lookup_config: {
        "connect_timeout": 5,
        "read_timeout": 5,
        "retries": {"max_attempts": 2},
    },
    aws_client_config.teardown_price_lookup_config: {
        "connect_timeout": 3,
        "read_timeout": 5,
        "retries": {"max_attempts": 2},
    },
}


#: Settings that take an argument; each has its own test below.
PARAMETERIZED_SETTINGS: frozenset[Callable[..., Config]] = frozenset(
    {aws_client_config.bedrock_fixture_capture_config, aws_client_config.dataset_copy_config}
)


@pytest.mark.parametrize(
    ("setting", "expected"),
    list(NAMED_SETTINGS.items()),
    ids=[setting.__name__ for setting in NAMED_SETTINGS],
)
def test_each_setting_builds_exactly_its_options(
    setting: Callable[[], Config], expected: dict[str, Any]
) -> None:
    assert _options(setting()) == _options(Config(**expected))


@pytest.mark.parametrize(("read_timeout", "connect_timeout"), [(300, 10), (10, 10), (5, 5)])
def test_fixture_capture_bounds_the_connect_timeout_by_the_read_timeout(
    read_timeout: int, connect_timeout: int
) -> None:
    config = aws_client_config.bedrock_fixture_capture_config(read_timeout)
    assert _options(config) == _options(
        Config(connect_timeout=connect_timeout, read_timeout=read_timeout)
    )


@pytest.mark.parametrize(("workers", "pool"), [(1, 10), (10, 10), (24, 24), (64, 64)])
def test_dataset_copies_get_a_connection_per_worker(workers: int, pool: int) -> None:
    config = aws_client_config.dataset_copy_config(workers)
    assert _options(config) == _options(Config(max_pool_connections=pool))


def test_the_module_exports_every_setting_and_nothing_else() -> None:
    public = {
        name
        for name, value in vars(aws_client_config).items()
        if callable(value)
        and not name.startswith("_")
        and getattr(value, "__module__", None) == aws_client_config.__name__
    }
    pinned = {setting.__name__ for setting in [*NAMED_SETTINGS, *PARAMETERIZED_SETTINGS]}
    assert public == set(aws_client_config.__all__)
    assert public == pinned, (
        "Pin each new setting's exact options in NAMED_SETTINGS (or give a setting that "
        f"takes an argument its own test): {sorted(public ^ pinned)}"
    )


@pytest.mark.parametrize(
    "setting",
    [
        *NAMED_SETTINGS,
        lambda: aws_client_config.bedrock_fixture_capture_config(30),
        lambda: aws_client_config.dataset_copy_config(16),
    ],
    ids=[
        *(setting.__name__ for setting in NAMED_SETTINGS),
        "bedrock_fixture_capture_config",
        "dataset_copy_config",
    ],
)
def test_every_call_returns_a_new_config_with_its_own_retries(
    setting: Callable[[], Config],
) -> None:
    first, second = setting(), setting()
    assert first is not second
    assert first.retries is None or first.retries is not second.retries


def test_every_setting_says_where_it_is_used() -> None:
    """A docstring names the file of each call site, so a reader can go there."""
    for setting in [*NAMED_SETTINGS, *PARAMETERIZED_SETTINGS]:
        doc = setting.__doc__ or ""
        assert any(f"{root}/" in doc for root in SCANNED_ROOTS), setting.__name__


def test_building_a_client_rewrites_the_configs_retries_in_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reason every setting is a function that returns a new object.

    botocore replaces ``max_attempts`` with ``total_max_attempts`` and writes
    in the retry mode it resolved from the environment, on the very dict the
    ``Config`` holds, so a second client built from the same object inherits the
    first one's mode even after the environment changed. If a botocore release
    stops doing this, update the module docstring and this test together.
    """
    for name in ("AWS_RETRY_MODE", "AWS_MAX_ATTEMPTS", "AWS_DEFAULTS_MODE"):
        monkeypatch.delenv(name, raising=False)
    # Building a client opens no connection, and tests/conftest.py keeps
    # botocore away from real credentials and AWS config files.
    session = boto3.session.Session(region_name="us-east-1")
    shared = aws_client_config.synth_availability_zone_lookup_config()

    first = session.client("ec2", config=shared)
    monkeypatch.setenv("AWS_RETRY_MODE", "adaptive")
    second = session.client("ec2", config=shared)
    fresh = session.client("ec2", config=aws_client_config.synth_availability_zone_lookup_config())

    assert shared.retries == {"total_max_attempts": 3, "mode": "standard"}
    assert first.meta.config.retries == second.meta.config.retries == shared.retries
    assert fresh.meta.config.retries == {"total_max_attempts": 3, "mode": "adaptive"}


# ---------------------------------------------------------------------------
# The call sites
# ---------------------------------------------------------------------------


class _ClientCreated(BaseException):
    """Stops a call site at its client; several sites catch ``Exception`` around it."""


def _passed_to(target: str, drive: Callable[[], object]) -> Config:
    """The ``config=`` that ``drive`` hands ``target`` (``boto3.client`` or ``boto3.resource``)."""
    with patch(target, side_effect=_ClientCreated) as factory, contextlib.suppress(_ClientCreated):
        drive()
    return factory.call_args.kwargs["config"]


def _passed_to_session_client(drive: Callable[[], object]) -> Config:
    """The ``config=`` that ``drive`` hands ``boto3.Session().client``."""
    with patch("boto3.Session") as session_cls, contextlib.suppress(_ClientCreated):
        session_cls.return_value.client.side_effect = _ClientCreated
        drive()
    return session_cls.return_value.client.call_args.kwargs["config"]


def _quota_service() -> Config:
    from cli.quotas import QuotaService

    return _passed_to("boto3.client", lambda: QuotaService()._client("service-quotas", "us-east-1"))


def _advisor() -> Config:
    from cli.capacity.advisor import BedrockCapacityAdvisor
    from cli.config import GCOConfig

    return _passed_to_session_client(
        lambda: BedrockCapacityAdvisor(
            GCOConfig(default_region="us-east-1"), model_id="m", bedrock_region="us-east-1"
        )._get_bedrock_client()
    )


def _checker(method: str) -> Callable[[], Config]:
    def drive() -> Config:
        from cli.capacity.checker import CapacityChecker
        from cli.config import GCOConfig

        def call() -> object:
            checker = CapacityChecker(GCOConfig(default_region="us-east-1"))
            if method == "list_capacity_block_offerings":
                return checker.list_capacity_block_offerings("us-east-1", "p5.48xlarge")
            return checker.get_capacity_block_trend("p5.48xlarge", "us-east-1")

        return _passed_to_session_client(call)

    return drive


def _cli_inference_store() -> Config:
    from cli.config import GCOConfig
    from cli.inference import InferenceManager

    manager = InferenceManager(GCOConfig(default_region="us-east-1"))
    return _passed_to("boto3.resource", manager._get_store)


def _api_tls_policy_check() -> Config:
    from cli.stacks.api_tls import _client

    return _passed_to("boto3.client", lambda: _client("apigateway", "us-east-1"))


def _teardown_pricing() -> Config:
    from cli.stacks.cleanup_volumes import VolumeCleanupMixin

    return _passed_to(
        "boto3.client",
        lambda: VolumeCleanupMixin._volume_storage_price_per_gib_month("eu-west-1", "gp3"),
    )


def _auth_secrets_client() -> Config:
    from gco.services import auth_middleware

    with patch.object(auth_middleware, "_secrets_client", None):
        return _passed_to(
            "gco.services.auth_middleware.boto3.client", auth_middleware.get_secrets_client
        )


def _cost_bucket_locator() -> Config:
    from gco.services.cost_monitor import CostReportBucketLocator

    return _passed_to(
        "boto3.client",
        lambda: CostReportBucketLocator("/gco/cost-report-bucket/name", "us-east-1"),
    )


def _cost_monitor() -> Config:
    from gco.services.cost_monitor import CostMonitor

    return _passed_to(
        "boto3.client",
        lambda: CostMonitor(region="us-east-1", cluster="c", opencost=MagicMock(), bucket="b"),
    )


def _alb_hostname_sync() -> Config:
    from gco.services.health_monitor import HealthMonitor

    gateway = {"status": {"addresses": [{"type": "Hostname", "value": "alb.example"}]}}
    monitor = SimpleNamespace(
        _try_acquire_alb_sync_lease=lambda: True,
        _last_alb_sync=None,
        _alb_sync_interval=300,
        metrics_v1beta1=SimpleNamespace(get_namespaced_custom_object=lambda **_: gateway),
        _k8s_timeout=30,
        region="us-east-1",
    )
    return _passed_to("boto3.client", lambda: HealthMonitor._sync_alb_registration(monitor))


def _inference_store() -> Config:
    from gco.services.inference_store import InferenceEndpointStore

    return _passed_to(
        "boto3.resource", lambda: InferenceEndpointStore(table_name="t", region="us-east-1")
    )


def _metrics_publisher() -> Config:
    from gco.services.metrics_publisher import MetricsPublisher

    return _passed_to(
        "boto3.client",
        lambda: MetricsPublisher(namespace="ns", cluster_name="c", region="us-east-1"),
    )


def _pcs_backend(method: str) -> Callable[[], Config]:
    def drive() -> Config:
        from gco.services.pcs_backend import PcsBackend

        backend = PcsBackend("pcs_abc", {"name": "user"}, region="us-east-1")
        return _passed_to("boto3.client", getattr(backend, method))

    return drive


def _queue_processor(function: str) -> Callable[[], Config]:
    def drive() -> Config:
        from gco.services import queue_processor

        calls: dict[str, Callable[[], object]] = {
            "process_one_message": queue_processor.process_one_message,
            "drain_one_message_after_config_failure": lambda: (
                queue_processor.drain_one_message_after_config_failure("no token")
            ),
        }
        with (
            patch.object(queue_processor, "QUEUE_URL", "https://queue.example/jobs"),
            patch.object(queue_processor, "JOBS_TABLE_NAME", "jobs"),
        ):
            return _passed_to("gco.services.queue_processor.boto3.client", calls[function])

    return drive


def _spot_price_gate() -> Config:
    from gco.services.spot_price_gate import SpotPriceGate

    return _passed_to("boto3.client", SpotPriceGate("us-east-1")._client)


def _store(name: str) -> Callable[[], Config]:
    def drive() -> Config:
        from gco.services import template_store

        store_class = getattr(template_store, name)
        return _passed_to("boto3.resource", lambda: store_class(table_name="t", region="us-east-1"))

    return drive


def _synth_zone_lookup() -> Config:
    from gco.stacks.regional.eks import EksClusterMixin

    subject = SimpleNamespace(deployment_region="us-east-1")
    with patch.dict("os.environ", {"CDK_DEFAULT_ACCOUNT": "deploy-account"}):
        return _passed_to(
            "boto3.client", lambda: EksClusterMixin._resolve_unsupported_az_names(subject)
        )


def _mission_embeddings() -> Config:
    from gco_mcp.mission import embeddings

    return _passed_to_session_client(embeddings._build_client)


def _mission_sampling() -> Config:
    from gco_mcp.mission.sampling import BedrockSamplingBackend

    backend = BedrockSamplingBackend(model_id="m", region="us-east-1")
    return _passed_to_session_client(backend._get_client)


def _fixture_capture() -> Config:
    from scripts import capture_scaffold_fixtures as capture

    return _passed_to_session_client(
        lambda: capture._backend_for_capture(
            "us.amazon.nova-lite-v1:0", "us-east-2", read_timeout_seconds=42
        )
    )


def _dataset_copy() -> Config:
    from cli.datasets import create_s3_client

    return _passed_to("boto3.client", lambda: create_s3_client("us-east-1", workers=24))


def _live_validation(kind: str) -> Callable[[], Config]:
    def drive() -> Config:
        from scripts.live_release_validation.aws_session import ThrottleResilientSession

        inner = MagicMock()
        session = ThrottleResilientSession(inner)
        if kind == "client":
            session.client("logs", region_name="us-east-1")
            return inner.client.call_args.kwargs["config"]
        session.resource("dynamodb", region_name="us-east-1")
        return inner.resource.call_args.kwargs["config"]

    return drive


#: Each call site, the driver that returns the ``Config`` its client got, and
#: the named setting that ``Config`` must match. A call site that reuses a
#: setting may be added here; a new setting must be, with one site using it.
CALL_SITES: list[tuple[str, Callable[[], Config], Callable[[], Config]]] = [
    (
        "cli/capacity/advisor.py BedrockCapacityAdvisor._get_bedrock_client",
        _advisor,
        aws_client_config.bedrock_runtime_config,
    ),
    (
        "cli/capacity/checker.py CapacityChecker.list_capacity_block_offerings",
        _checker("list_capacity_block_offerings"),
        aws_client_config.capacity_block_search_config,
    ),
    (
        "cli/capacity/checker.py CapacityChecker.get_capacity_block_trend",
        _checker("get_capacity_block_trend"),
        aws_client_config.capacity_block_search_config,
    ),
    (
        "cli/datasets.py create_s3_client",
        _dataset_copy,
        functools.partial(aws_client_config.dataset_copy_config, 24),
    ),
    (
        # gco inference gets the services' bounds too; the setting's
        # docstring has the trade-off.
        "cli/inference.py InferenceManager._get_store",
        _cli_inference_store,
        aws_client_config.in_cluster_store_config,
    ),
    (
        "cli/quotas.py QuotaService._client",
        _quota_service,
        aws_client_config.service_quotas_config,
    ),
    (
        "cli/stacks/cleanup_volumes.py VolumeCleanupMixin._volume_storage_price_per_gib_month",
        _teardown_pricing,
        aws_client_config.teardown_price_lookup_config,
    ),
    (
        "gco/services/auth_middleware.py get_secrets_client",
        _auth_secrets_client,
        aws_client_config.in_cluster_lookup_config,
    ),
    (
        "gco/services/cost_monitor.py CostReportBucketLocator",
        _cost_bucket_locator,
        aws_client_config.cost_bucket_lookup_config,
    ),
    (
        "gco/services/cost_monitor.py CostMonitor",
        _cost_monitor,
        aws_client_config.cost_report_bucket_config,
    ),
    (
        "gco/services/health_monitor.py HealthMonitor._sync_alb_registration",
        _alb_hostname_sync,
        aws_client_config.alb_hostname_sync_config,
    ),
    (
        "gco/services/inference_store.py InferenceEndpointStore",
        _inference_store,
        aws_client_config.in_cluster_store_config,
    ),
    (
        "gco/services/metrics_publisher.py MetricsPublisher",
        _metrics_publisher,
        aws_client_config.in_cluster_store_config,
    ),
    (
        "gco/services/pcs_backend.py PcsBackend._pcs_client",
        _pcs_backend("_pcs_client"),
        aws_client_config.in_cluster_lookup_config,
    ),
    (
        "gco/services/pcs_backend.py PcsBackend._secrets_client",
        _pcs_backend("_secrets_client"),
        aws_client_config.in_cluster_lookup_config,
    ),
    (
        "gco/services/queue_processor.py process_one_message",
        _queue_processor("process_one_message"),
        aws_client_config.job_queue_consumer_config,
    ),
    (
        "cli/stacks/api_tls.py _client",
        _api_tls_policy_check,
        aws_client_config.api_tls_policy_check_config,
    ),
    (
        "gco/services/queue_processor.py drain_one_message_after_config_failure",
        _queue_processor("drain_one_message_after_config_failure"),
        aws_client_config.job_queue_consumer_config,
    ),
    (
        "gco/services/spot_price_gate.py SpotPriceGate._client",
        _spot_price_gate,
        aws_client_config.in_cluster_lookup_config,
    ),
    (
        "gco/services/template_store.py TemplateStore",
        _store("TemplateStore"),
        aws_client_config.in_cluster_store_config,
    ),
    (
        "gco/services/template_store.py WebhookStore",
        _store("WebhookStore"),
        aws_client_config.in_cluster_store_config,
    ),
    (
        "gco/services/template_store.py JobStore",
        _store("JobStore"),
        aws_client_config.in_cluster_store_config,
    ),
    (
        "gco/stacks/regional/eks.py EksClusterMixin._resolve_unsupported_az_names",
        _synth_zone_lookup,
        aws_client_config.synth_availability_zone_lookup_config,
    ),
    (
        "gco_mcp/mission/embeddings.py _build_client",
        _mission_embeddings,
        aws_client_config.bedrock_runtime_config,
    ),
    (
        "gco_mcp/mission/sampling.py BedrockSamplingBackend._get_client",
        _mission_sampling,
        aws_client_config.bedrock_runtime_config,
    ),
    (
        "scripts/capture_scaffold_fixtures.py _backend_for_capture",
        _fixture_capture,
        functools.partial(aws_client_config.bedrock_fixture_capture_config, 42),
    ),
    (
        "scripts/live_release_validation/aws_session.py ThrottleResilientSession.client",
        _live_validation("client"),
        aws_client_config.live_validation_retry_config,
    ),
    (
        "scripts/live_release_validation/aws_session.py ThrottleResilientSession.resource",
        _live_validation("resource"),
        aws_client_config.live_validation_retry_config,
    ),
]


@pytest.mark.parametrize(
    ("drive", "setting"),
    [(drive, setting) for _, drive, setting in CALL_SITES],
    ids=[site for site, _, _ in CALL_SITES],
)
def test_each_call_site_hands_its_client_its_named_setting(
    drive: Callable[[], Config], setting: Callable[[], Config]
) -> None:
    assert _effective(drive()) == _effective(setting())


def test_every_named_setting_has_a_call_site() -> None:
    """A setting nothing uses any more is removed rather than left to rot."""
    used = {getattr(setting, "func", setting).__name__ for _, _, setting in CALL_SITES}
    unused = sorted(set(aws_client_config.__all__) - used)
    assert not unused, f"Add a CALL_SITES row that drives a client using each of: {unused}"


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------


@dataclass(frozen=True, order=True)
class InlineConfig:
    """One ``botocore.config.Config(...)`` construction."""

    path: str
    scope: str
    line: int
    text: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.path, self.scope)

    def describe(self) -> str:
        return f"{self.path}:{self.line}: {self.scope}: {self.text}"


@dataclass
class _ConfigNames:
    """The names a module binds to botocore's ``Config``, its modules and ``botocore``."""

    config_class: set[str]
    config_module: set[str]
    botocore_package: set[str]


def _imported_names(tree: ast.Module) -> _ConfigNames:
    """Every name, anywhere in ``tree``, that an import binds to ``Config`` or its modules."""
    names = _ConfigNames(set(), set(), set())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            for alias in node.names:
                bound = alias.asname or alias.name
                if node.module in _CONFIG_MODULES and alias.name == "Config":
                    names.config_class.add(bound)
                elif node.module == "botocore" and f"botocore.{alias.name}" in _CONFIG_MODULES:
                    names.config_module.add(bound)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname is not None and alias.name in _CONFIG_MODULES:
                    names.config_module.add(alias.asname)
                elif alias.name == "botocore":
                    names.botocore_package.add(alias.asname or "botocore")
                elif alias.name.startswith("botocore.") and alias.asname is None:
                    names.botocore_package.add("botocore")
    return names


def _is_config_module(node: ast.expr, names: _ConfigNames) -> bool:
    if isinstance(node, ast.Name):
        return node.id in names.config_module
    return (
        isinstance(node, ast.Attribute)
        and f"botocore.{node.attr}" in _CONFIG_MODULES
        and isinstance(node.value, ast.Name)
        and node.value.id in names.botocore_package
    )


def _builds_config(call: ast.Call, names: _ConfigNames) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id in names.config_class
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "Config"
        and _is_config_module(func.value, names)
    )


class _ConfigFinder(ast.NodeVisitor):
    """Collects the ``Config`` constructions of one module with their enclosing scope."""

    def __init__(self, path: str, names: _ConfigNames) -> None:
        self.path = path
        self.names = names
        self.scopes: list[str] = []
        self.found: list[InlineConfig] = []

    def _visit_scope(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scopes.append(node.name)
        self.generic_visit(node)
        self.scopes.pop()

    visit_ClassDef = _visit_scope
    visit_FunctionDef = _visit_scope
    visit_AsyncFunctionDef = _visit_scope

    def visit_Call(self, node: ast.Call) -> None:
        if _builds_config(node, self.names):
            self.found.append(
                InlineConfig(
                    path=self.path,
                    scope=".".join(self.scopes) or "<module>",
                    line=node.lineno,
                    text=ast.unparse(node),
                )
            )
        self.generic_visit(node)


def find_inline_configs(source: str, path: str) -> list[InlineConfig]:
    """Every ``botocore.config.Config(...)`` construction in ``source``."""
    tree = ast.parse(source, filename=path)
    finder = _ConfigFinder(path, _imported_names(tree))
    finder.visit(tree)
    return finder.found


def _python_files(root: Path, roots: Iterable[str]) -> Iterator[Path]:
    for top in roots:
        for path in sorted((root / top).rglob("*.py")):
            directories = path.relative_to(root).parts[:-1]
            if not any(p in EXCLUDED_DIR_NAMES or p.endswith("-build") for p in directories):
                yield path


def scan(root: Path, roots: Iterable[str] = SCANNED_ROOTS) -> list[InlineConfig]:
    """Every ``Config`` construction under ``roots`` outside the settings module."""
    found: list[InlineConfig] = []
    for path in _python_files(root, roots):
        relative = path.relative_to(root).as_posix()
        if relative != SETTINGS_MODULE:
            found.extend(find_inline_configs(path.read_text(encoding="utf-8"), relative))
    return sorted(found)


@functools.cache
def _repository_configs() -> tuple[InlineConfig, ...]:
    return tuple(scan(PROJECT_ROOT))


def test_scanned_roots_and_the_settings_module_exist() -> None:
    for top in SCANNED_ROOTS:
        assert any(_python_files(PROJECT_ROOT, [top])), top
    module = PROJECT_ROOT / SETTINGS_MODULE
    assert find_inline_configs(module.read_text(encoding="utf-8"), SETTINGS_MODULE)


def test_no_botocore_config_is_built_outside_the_settings_module() -> None:
    unreviewed = [site for site in _repository_configs() if site.key not in ALLOWED_INLINE_CONFIGS]
    assert not unreviewed, (
        "Build botocore client settings (timeouts, retries, user agent, ...) in "
        f"{SETTINGS_MODULE}: add a function there whose docstring says where it is used "
        "and why it has its values, and pass its result as config=. If a file cannot "
        "import gco, list it in ALLOWED_INLINE_CONFIGS with the reason.\n"
        + "\n".join(site.describe() for site in unreviewed)
    )


def test_every_allowed_site_still_builds_a_config() -> None:
    present = {site.key for site in _repository_configs()}
    stale = sorted(set(ALLOWED_INLINE_CONFIGS) - present)
    assert not stale, f"ALLOWED_INLINE_CONFIGS entries that build no Config any more: {stale}"


_SAMPLE = """
import botocore
import botocore as core
import botocore.config as bc
from botocore import config as config_module
from botocore.config import Config
from botocore.config import Config as BotoConfig
from botocore.client import Config as ClientConfig

PLAIN = Config(retries={"max_attempts": 2})
DOTTED = botocore.config.Config(read_timeout=5)
VIA_CLIENT = botocore.client.Config(signature_version="v4")
PACKAGE_ALIAS = core.config.Config(proxies={})
MODULE_ALIAS = bc.Config(connect_timeout=1)
FROM_PACKAGE = config_module.Config(**SETTINGS)
RE_EXPORTED = ClientConfig(max_pool_connections=20)


def build():
    return BotoConfig(user_agent_extra="gco-test/1")


class Holder:
    def make(self):
        from botocore.config import Config as Local

        return Local(tcp_keepalive=True)


MERGED = PLAIN.merge(DOTTED)
RETRIES = run(retries=3)
OTHER = settings.Config(1)
CORE = botocore.Config()
"""

_UNRELATED = """
class Config:
    pass


FIRST = Config()
SECOND = kubernetes.client.Configuration()
"""


def test_the_finder_sees_every_way_of_building_a_config() -> None:
    found = find_inline_configs(_SAMPLE, "sample.py")
    assert [(site.scope, site.line) for site in found] == [
        ("<module>", 10),
        ("<module>", 11),
        ("<module>", 12),
        ("<module>", 13),
        ("<module>", 14),
        ("<module>", 15),
        ("<module>", 16),
        ("build", 20),
        ("Holder.make", 27),
    ]
    assert found[0].describe() == "sample.py:10: <module>: Config(retries={'max_attempts': 2})"


def test_the_finder_leaves_other_config_classes_alone() -> None:
    assert find_inline_configs(_UNRELATED, "unrelated.py") == []


def test_the_scan_skips_the_settings_module_caches_and_build_trees(tmp_path: Path) -> None:
    for directory in ("pkg", "pkg/__pycache__", "pkg/helm-installer-build", "gco"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "module.py").write_text(_SAMPLE, encoding="utf-8")
    (tmp_path / "gco" / "module.py").rename(tmp_path / SETTINGS_MODULE)
    found = scan(tmp_path, roots=("pkg", "gco"))
    assert {site.path for site in found} == {"pkg/module.py"}
