"""Leader election for the inference monitor.

One monitor replica per cluster reconciles. The replicas compete for the
``inference-monitor-leader`` Lease in the monitor's namespace, which the
manifests pre-create (02-rbac.yaml); the monitor only reads and replaces it.
Each acquisition starts a new epoch, stamped on the Lease and on every object
the leader writes. Whether another replica's hold has lapsed is timed on this
process's monotonic clock (``LeaseObserver``), never read from the holder's
``renewTime``. While a pass runs, a separate thread renews the Lease, and it
stops renewing when the pass stops making progress, so a standby takes over.
"""

import contextlib
import secrets
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from kubernetes import client
from kubernetes.client.exceptions import ApiException

from gco.k8s_objects import present
from gco.services.inference_monitor_base import (
    _LEADER_EPOCH_ANNOTATION,
    InferenceMonitorBase,
    ReconcileFencedError,
    logger,
)
from gco.services.leader_lease import LEASE_REQUEST_TIMEOUT

# Reconcile intervals a leader pass may go without finishing an endpoint before
# the monitor stops renewing its Lease (150 s at the default 15 s interval).
# Every Kubernetes call is bounded by K8S_API_TIMEOUT (30 s; urllib3 retries a
# timed-out read up to three times), so one hung call stays within it.
PASS_STALL_INTERVALS = 10

# Reconcile intervals the leader Lease lasts without a renewal (45 s at the
# default 15 s interval).
LEASE_DURATION_INTERVALS = 3

# The leader election Lease in the monitor's namespace. The manifests
# pre-create it (02-rbac.yaml), and the monitor's Role may only get and update
# this one Lease, so the monitor never creates it.
LEADER_LEASE_NAME = "inference-monitor-leader"


class LeaderElectionMixin(InferenceMonitorBase):
    """Acquires, renews, verifies and releases the leader Lease."""

    @staticmethod
    def _lease_annotations(lease: Any) -> dict[str, str]:
        metadata = getattr(lease, "metadata", None)
        annotations = getattr(metadata, "annotations", None)
        return dict(annotations) if isinstance(annotations, dict) else {}

    def _lease_duration_seconds(self) -> int:
        """How long this process's hold lasts without a renewal."""
        return self.reconcile_interval * LEASE_DURATION_INTERVALS

    def _recorded_lease_duration(self, spec: Any) -> int:
        """The duration a Lease record declares, or this process's own if it declares none."""
        duration = getattr(spec, "lease_duration_seconds", None)
        if not isinstance(duration, int) or isinstance(duration, bool) or duration <= 0:
            return self._lease_duration_seconds()
        return duration

    def _own_hold_lapsed(self) -> bool:
        """Whether this process holds nothing, or its last successful write is a Lease duration old."""
        written_at = self._lease_written_at
        if written_at is None:
            return True
        return self._lease_clock() - written_at >= self._lease_duration_seconds()

    def _hold_lapsed(self, spec: Any, holder: str, observed_epoch: str | None) -> bool:
        """Whether the hold the Lease records has lapsed, as far as this process can tell.

        A record this process wrote for its current epoch lapses with its own
        hold. Any other record (another replica's, or one an earlier process
        with this holder name left) lapses once this process has seen it
        unchanged for the duration it declares, or at once if it has no
        renewTime.
        """
        own_record = (
            spec.holder_identity == holder
            and self._leader_epoch is not None
            and self._lease_written_at is not None
            and (not observed_epoch or observed_epoch == self._leader_epoch)
        )
        if own_record:
            return self._own_hold_lapsed()
        return self._lease_observer.expired(spec, self._recorded_lease_duration(spec))

    def _stamp_lease_epoch(self, lease: Any, epoch: str) -> None:
        metadata = getattr(lease, "metadata", None)
        if metadata is None:
            lease.metadata = client.V1ObjectMeta()
            metadata = lease.metadata
        annotations = self._lease_annotations(lease)
        annotations[_LEADER_EPOCH_ANNOTATION] = epoch
        metadata.annotations = annotations

    def _try_acquire_lease(self, lease_name: str, holder: str) -> bool:
        """Acquire/renew a Lease and establish one stable acquisition epoch.

        The Lease is pre-created by the manifests; while it is missing no
        replica reconciles. Whether a hold has lapsed is decided by
        :meth:`_hold_lapsed`, never from the holder's renewTime.
        """
        coordination_v1 = client.CoordinationV1Api(self.api_client)
        now = datetime.now(UTC)
        try:
            lease = coordination_v1.read_namespaced_lease(
                lease_name, self.namespace, _request_timeout=self._k8s_timeout
            )
            spec = present(lease.spec, "lease.spec")
            self._lease_observer.observe(spec)
            current_holder = spec.holder_identity
            annotations = self._lease_annotations(lease)
            observed_epoch = annotations.get(_LEADER_EPOCH_ANNOTATION)
            expired = self._hold_lapsed(spec, holder, observed_epoch)

            if current_holder == holder and not expired:
                # Adopt the persisted epoch after a harmless local restart of
                # the loop, but never renew a same-name holder with a different
                # in-memory epoch.
                if self._leader_epoch is None:
                    self._leader_epoch = observed_epoch or secrets.token_hex(32)
                elif observed_epoch and observed_epoch != self._leader_epoch:
                    self._leadership_lost.set()
                    return False
                epoch = self._leader_epoch
            elif current_holder in (None, "") or expired:
                epoch = secrets.token_hex(32)
                self._leader_epoch = epoch
                self._lease_written_at = None
                spec.holder_identity = holder
                spec.acquire_time = now
                transitions = getattr(spec, "lease_transitions", None)
                spec.lease_transitions = int(transitions or 0) + 1
                logger.info("Acquiring leader lease as %s with a new epoch", holder)
            else:
                return False

            spec.renew_time = now
            spec.lease_duration_seconds = self._lease_duration_seconds()
            self._stamp_lease_epoch(lease, epoch)
            written_at = self._lease_clock()
            coordination_v1.replace_namespaced_lease(
                lease_name, self.namespace, lease, _request_timeout=self._k8s_timeout
            )
            self._lease_written_at = written_at
            self._lease_observer.observe(spec)
            self._lease_name = lease_name
            self._lease_holder = holder
            self._leadership_lost.clear()
            return True
        except ApiException as error:
            if error.status == 404:
                logger.warning(
                    "Leader Lease %s/%s does not exist; the manifests create it "
                    "(02-rbac.yaml), and reconciliation waits until it does",
                    self.namespace,
                    lease_name,
                )
                self._leadership_lost.set()
                return False
            if error.status == 409:
                logger.info("Lost leader Lease optimistic-concurrency race")
                self._leadership_lost.set()
                return False
            logger.warning("Lease check failed: %s", error.reason)
            self._leadership_lost.set()
            return False

    def _renew_current_lease(self) -> bool:
        """Renew only the exact holder/epoch currently owned by this process.

        A hold that has gone a full Lease duration without a successful write
        is never renewed: another replica may already have taken the Lease.
        """
        lease_name = self._lease_name
        holder = self._lease_holder
        epoch = self._leader_epoch
        if not (lease_name and holder and epoch):
            return False
        coordination_v1 = client.CoordinationV1Api(self.api_client)
        now = datetime.now(UTC)
        try:
            lease = coordination_v1.read_namespaced_lease(
                lease_name, self.namespace, _request_timeout=self._k8s_timeout
            )
            spec = present(lease.spec, "lease.spec")
            if (
                spec.holder_identity != holder
                or self._lease_annotations(lease).get(_LEADER_EPOCH_ANNOTATION) != epoch
                or self._own_hold_lapsed()
            ):
                return False
            spec.renew_time = now
            written_at = self._lease_clock()
            coordination_v1.replace_namespaced_lease(
                lease_name, self.namespace, lease, _request_timeout=self._k8s_timeout
            )
            self._lease_written_at = written_at
            return True
        except Exception:
            logger.warning("Leader Lease renewal failed", exc_info=True)
            return False

    def _mark_pass_progress(self) -> None:
        """Record that the running leader pass is still making progress."""
        self._pass_progress_at = time.monotonic()

    def _lease_renewal_loop(self, stop_event: threading.Event) -> None:
        """Renew the Lease each interval while the pass progresses.

        Once the pass has made no progress for ``_pass_stall_seconds`` the
        loop stops renewing and marks leadership lost: the Lease expires and a
        standby takes over, and a pass that later resumes is fenced at its next
        mutation.
        """
        interval = max(1.0, float(self.reconcile_interval))
        while not stop_event.wait(interval):
            stalled_for = time.monotonic() - self._pass_progress_at
            if stalled_for > self._pass_stall_seconds:
                logger.error(
                    "Reconcile pass made no progress for %.0fs; no longer renewing the "
                    "leader Lease so a standby can take over",
                    stalled_for,
                )
                self._leadership_lost.set()
                return
            if not self._renew_current_lease():
                self._leadership_lost.set()
                return

    @contextlib.contextmanager
    def _renewing_leadership(self) -> Iterator[None]:
        """Renew the Lease outside the asyncio loop while one pass is running."""
        self._mark_pass_progress()
        stop_event = threading.Event()
        renewal = threading.Thread(
            target=self._lease_renewal_loop,
            args=(stop_event,),
            name="inference-monitor-lease-renewer",
            daemon=True,
        )
        renewal.start()
        try:
            yield
        finally:
            stop_event.set()
            renewal.join(timeout=max(1.0, float(self.reconcile_interval)))

    def _assert_current_leadership(self) -> None:
        """Fail closed before mutation when the persisted Lease epoch changed or the hold lapsed."""
        if self._leadership_lost.is_set():
            raise ReconcileFencedError("leader Lease was lost")
        # Direct method-level unit tests do not enter start(); production does.
        if self._lease_name is None or self._lease_holder is None or self._leader_epoch is None:
            return
        coordination_v1 = client.CoordinationV1Api(self.api_client)
        try:
            lease = coordination_v1.read_namespaced_lease(
                self._lease_name, self.namespace, _request_timeout=self._k8s_timeout
            )
        except Exception as error:
            self._leadership_lost.set()
            raise ReconcileFencedError("leader Lease could not be verified") from error
        if (
            present(lease.spec, "lease.spec").holder_identity != self._lease_holder
            or self._lease_annotations(lease).get(_LEADER_EPOCH_ANNOTATION) != self._leader_epoch
        ):
            self._leadership_lost.set()
            raise ReconcileFencedError("leader Lease holder or epoch changed")
        # Checked after the read, which can take up to the API timeout.
        if self._own_hold_lapsed():
            self._leadership_lost.set()
            raise ReconcileFencedError("leader Lease hold lapsed without a renewal")

    def _release_lease(self) -> None:
        """Give up the leader Lease this process holds, so the standby takes over at once.

        Called with no pass running. Only the holder and epoch this process
        owns are released, by clearing the holder in a compare-and-swap replace
        of the Lease as read (as client-go's ``ReleaseOnCancel`` and
        :meth:`gco.services.leader_lease.LeaseElector.release` do). A Lease
        another replica holds is left alone, and any failure only means the
        Lease expires on its own. No mutation follows a release: leadership
        counts as lost until the next acquisition.
        """
        lease_name, holder, epoch = self._lease_name, self._lease_holder, self._leader_epoch
        if not (lease_name and holder and epoch):
            return
        self._leadership_lost.set()
        self._leader_epoch = None
        self._lease_written_at = None
        coordination_v1 = client.CoordinationV1Api(self.api_client)
        try:
            lease = coordination_v1.read_namespaced_lease(
                lease_name, self.namespace, _request_timeout=LEASE_REQUEST_TIMEOUT
            )
            spec = present(lease.spec, "lease.spec")
            if (
                spec.holder_identity != holder
                or self._lease_annotations(lease).get(_LEADER_EPOCH_ANNOTATION) != epoch
            ):
                return
            spec.holder_identity = None
            spec.renew_time = datetime.now(UTC)
            coordination_v1.replace_namespaced_lease(
                lease_name, self.namespace, lease, _request_timeout=LEASE_REQUEST_TIMEOUT
            )
        except Exception as error:
            logger.warning("Could not release the leader Lease (it will expire): %s", error)
            return
        logger.info("Released leader Lease %s held by %s", lease_name, holder)
