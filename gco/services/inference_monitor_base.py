"""State and types shared by every part of the inference monitor.

:mod:`gco.services.inference_monitor` composes ``InferenceMonitor`` from one
mixin per sibling ``inference_monitor_*`` module. Each mixin builds on
:class:`InferenceMonitorBase`, which declares the instance state the
constructor sets. This module also holds the logger every part logs through,
the provenance annotations stamped on the objects an endpoint owns, and the
errors and results the parts pass to each other.
"""

import asyncio
import logging
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from kubernetes import client

from gco.services.inference_store import InferenceEndpointStore
from gco.services.k8s_client import BoundedApiClient
from gco.services.leader_lease import LeaseObserver

#: The module the service runs as (``python -m gco.services.inference_monitor``).
_ENTRY_MODULE = "gco.services.inference_monitor"


def _monitor_logger_name() -> str:
    """Return the entry module's ``__name__``, the name the monitor logs under.

    It is ``__main__`` while the service runs as
    ``python -m gco.services.inference_monitor`` and the dotted module name
    when the entry module is imported. Every module of the monitor logs
    through this one logger, so a log record names the same logger whichever
    module the code that wrote it lives in.
    """
    main_spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    return "__main__" if getattr(main_spec, "name", None) == _ENTRY_MODULE else _ENTRY_MODULE


logger = logging.getLogger(_monitor_logger_name())


_LIFECYCLE_ANNOTATION = "gco.io/lifecycle-id"
_REGION_GENERATION_ANNOTATION = "gco.io/region-generation"
_LEADER_EPOCH_ANNOTATION = "gco.io/leader-epoch"


class ReconcileFencedError(RuntimeError):
    """The caller no longer owns the endpoint or leader epoch it read."""


class ForeignEndpointResourceError(RuntimeError):
    """An object at one of this endpoint's names belongs to another endpoint.

    Raised for an object labelled for a different endpoint, and for an
    unlabelled one (created before the label existed) of another lifecycle
    whose name another endpoint also derives. Such an object is never patched,
    claimed or deleted: cleanup treats it as absent, and creating this
    endpoint's own object under the name fails with this error.
    """


@dataclass(frozen=True)
class ReconcileAuthority:
    """Immutable authority carried by one endpoint reconciliation pass."""

    endpoint_name: str
    lifecycle_id: str
    region_generation: str
    leader_epoch: str
    deletion_generation: str | None = None
    deleting: bool = False
    region_removed: bool = False

    @property
    def annotations(self) -> dict[str, str]:
        return {
            _LIFECYCLE_ANNOTATION: self.lifecycle_id,
            _REGION_GENERATION_ANNOTATION: self.region_generation,
            _LEADER_EPOCH_ANNOTATION: self.leader_epoch,
        }


@dataclass(frozen=True)
class ResourceCleanupResult:
    """Observed result of one idempotent endpoint cleanup pass.

    A successful Kubernetes delete only starts asynchronous deletion. ``pending``
    therefore contains objects still returned by a read-after-delete, while
    ``errors`` contains sanitized request failures. Cleanup is complete only
    when every owned object is independently observed absent and no request
    failed during the pass.
    """

    pending: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    resources_found: bool = False

    @property
    def complete(self) -> bool:
        return not self.pending and not self.errors

    @property
    def error_message(self) -> str | None:
        if not self.errors:
            return None
        return "Endpoint cleanup could not be completed: " + "; ".join(self.errors)


class InferenceMonitorBase:
    """The instance state every part of the monitor reads.

    ``InferenceMonitor.__init__`` sets each of these and says what it is for.
    They are declared here so the methods of every mixin type-check against
    them.
    """

    cluster_id: str
    region: str
    store: InferenceEndpointStore
    namespace: str
    reconcile_interval: int
    _running: bool
    _k8s_timeout: int
    api_client: BoundedApiClient
    apps_v1: client.AppsV1Api
    core_v1: client.CoreV1Api
    networking_v1: client.NetworkingV1Api
    discovery_v1: client.DiscoveryV1Api
    _unready_since: dict[str, datetime]
    _unhealthy_threshold_seconds: int
    _master_deferral_since: dict[str, datetime]
    _lease_name: str | None
    _lease_holder: str | None
    _leader_epoch: str | None
    _leadership_lost: threading.Event
    _lease_clock: Callable[[], float]
    _lease_written_at: float | None
    _lease_observer: LeaseObserver
    _active_authority: ReconcileAuthority | None
    _endpoint_names: frozenset[str]
    _pass_stall_seconds: float
    _liveness_window_seconds: float
    _reconcile_count: int
    _errors_count: int
    _last_loop_completed_at: float
    _pass_progress_at: float
    _stopping: asyncio.Event
