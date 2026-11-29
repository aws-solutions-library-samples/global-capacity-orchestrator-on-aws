"""The botocore client settings in ``gco/aws_client_config.py`` and the call sites that use them.

Each named setting is pinned to its exact options and comes back as a new
``Config``, with a ``retries`` dict of its own, on every call. Every call site
that uses one is driven through its own code, with ``boto3`` patched the way
its module tests patch it, and must hand its client that setting.

One test pins the botocore behaviour the module's design rests on: building a
client rewrites the ``Config``'s ``retries`` dict in place, which is why each
function returns a new object.
"""

from __future__ import annotations

import contextlib
import functools
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.config import Config

from gco import aws_client_config
from gco.bedrock import BEDROCK_READ_TIMEOUT_SECONDS

#: The trees whose AWS clients take their settings from the module. The
#: Lambda packages under ``lambda/`` are packaged on their own and keep theirs.
SCANNED_ROOTS = ("cli", "gco", "gco_mcp", "scripts")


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
    aws_client_config.live_validation_retry_config: {
        "retries": {"mode": "adaptive", "max_attempts": 12},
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
    {aws_client_config.bedrock_fixture_capture_config}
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
    [*NAMED_SETTINGS, lambda: aws_client_config.bedrock_fixture_capture_config(30)],
    ids=[*(setting.__name__ for setting in NAMED_SETTINGS), "bedrock_fixture_capture_config"],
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

    assert shared.retries == {"total_max_attempts": 3, "mode": "legacy"}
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


def _teardown_pricing() -> Config:
    from cli.stacks.cleanup_volumes import VolumeCleanupMixin

    return _passed_to(
        "boto3.client",
        lambda: VolumeCleanupMixin._volume_storage_price_per_gib_month("eu-west-1", "gp3"),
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
        "cli/stacks/cleanup_volumes.py VolumeCleanupMixin._volume_storage_price_per_gib_month",
        _teardown_pricing,
        aws_client_config.teardown_price_lookup_config,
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
