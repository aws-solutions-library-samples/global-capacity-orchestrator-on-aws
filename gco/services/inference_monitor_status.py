"""What the monitor writes to an endpoint's DynamoDB record.

Each Region reports its own status under ``region_status``. Every write is
conditioned on the lifecycle id and the Region (or deletion) generation the
pass read, so a stale pass cannot overwrite a newer incarnation of the
endpoint. A Region acknowledges cleanup only after two passes in a row found
every object the endpoint owns absent, and an endpoint moves from
``deploying`` to ``running`` once every target Region reports ``running``
with its rollout complete. The health watchdog logs a warning when an
endpoint has no ready replica, and a degraded-state warning on every pass once
that has lasted ``INFERENCE_UNHEALTHY_THRESHOLD_SECONDS``.
"""

from datetime import UTC, datetime
from typing import Any, TypedDict

from gco.services.inference_monitor_base import InferenceMonitorBase, ResourceCleanupResult, logger


class RegionStatusConditions(TypedDict, total=False):
    """Optional DynamoDB predicates shared by every regional status write."""

    expected_lifecycle_id: str
    expected_region_generation: str
    expected_deletion_generation: str


class RegionStatusMixin(InferenceMonitorBase):
    """Region status write conditions, cleanup acknowledgements, promotion and the health watchdog."""

    @staticmethod
    def _lifecycle_metadata_complete(endpoint: dict[str, Any]) -> bool:
        """Return whether an endpoint has complete immutable cleanup metadata."""
        lifecycle_id = endpoint.get("lifecycle_id")
        cleanup_regions = endpoint.get("cleanup_regions")
        region_generations = endpoint.get("region_generations")
        return (
            isinstance(lifecycle_id, str)
            and bool(lifecycle_id)
            and isinstance(cleanup_regions, list)
            and isinstance(region_generations, dict)
            and all(
                isinstance(region, str)
                and bool(region)
                and isinstance(region_generations.get(region), str)
                and bool(region_generations[region])
                for region in cleanup_regions
            )
        )

    def _status_write_conditions(
        self,
        endpoint: dict[str, Any],
        *,
        deleting: bool = False,
    ) -> RegionStatusConditions:
        """Return lifecycle/generation predicates for one regional status write."""
        lifecycle_id = endpoint.get("lifecycle_id")
        if not isinstance(lifecycle_id, str) or not lifecycle_id:
            return {}
        conditions: RegionStatusConditions = {"expected_lifecycle_id": lifecycle_id}
        if deleting:
            generation = endpoint.get("deletion_generation")
            if isinstance(generation, str) and generation:
                conditions["expected_deletion_generation"] = generation
            return conditions
        raw_generations = endpoint.get("region_generations")
        generations = raw_generations if isinstance(raw_generations, dict) else {}
        region_generation = generations.get(self.region)
        if isinstance(region_generation, str) and region_generation:
            conditions["expected_region_generation"] = region_generation
        return conditions

    @staticmethod
    def _cleanup_ack_is_terminal(endpoint: dict[str, Any], region: str) -> bool:
        """Return whether this region already durably acknowledged this generation."""
        raw_statuses = endpoint.get("region_status")
        statuses = raw_statuses if isinstance(raw_statuses, dict) else {}
        status = statuses.get(region)
        if not isinstance(status, dict) or status.get("state") != "deleted":
            return False
        lifecycle_id = endpoint.get("lifecycle_id")
        if status.get("lifecycle_id") != lifecycle_id:
            return False
        if endpoint.get("desired_state") == "deleted":
            return (
                status.get("deletion_generation") == endpoint.get("deletion_generation")
                and status.get("absence_observations", 0) >= 2
            )
        raw_generations = endpoint.get("region_generations")
        generations = raw_generations if isinstance(raw_generations, dict) else {}
        return (
            status.get("region_generation") == generations.get(region)
            and status.get("absence_observations", 0) >= 2
        )

    def _record_cleanup_observation(
        self,
        endpoint: dict[str, Any],
        cleanup: ResourceCleanupResult,
    ) -> tuple[str, bool]:
        """Persist one stable-absence observation for the active lifecycle/generation."""
        lifecycle_id = endpoint.get("lifecycle_id")
        if not isinstance(lifecycle_id, str) or not lifecycle_id:
            raise RuntimeError("Endpoint cleanup requires an immutable lifecycle id")
        deleting = endpoint.get("desired_state") == "deleted"
        generation = endpoint.get("deletion_generation") if deleting else None
        raw_region_generations = endpoint.get("region_generations")
        region_generations = (
            raw_region_generations if isinstance(raw_region_generations, dict) else {}
        )
        region_generation = region_generations.get(self.region) if not deleting else None
        if deleting and (not isinstance(generation, str) or not generation):
            raise RuntimeError("Endpoint deletion requires an immutable deletion generation")
        if not deleting and (not isinstance(region_generation, str) or not region_generation):
            raise RuntimeError("Endpoint cleanup requires a current Region generation")

        raw_statuses = endpoint.get("region_status")
        statuses = raw_statuses if isinstance(raw_statuses, dict) else {}
        previous = statuses.get(self.region)
        same_generation = (
            isinstance(previous, dict)
            and previous.get("lifecycle_id") == lifecycle_id
            and (
                previous.get("deletion_generation") == generation
                if deleting
                else previous.get("region_generation") == region_generation
            )
        )
        previous_observations = (
            int(previous.get("absence_observations", 0))
            if same_generation and isinstance(previous, dict)
            else 0
        )
        observations = previous_observations + 1 if cleanup.complete else 0
        state = "deleted" if observations >= 2 else "deleting"
        status_kwargs: dict[str, Any] = {
            "extra": {"absence_observations": observations},
            "expected_lifecycle_id": lifecycle_id,
        }
        if deleting:
            status_kwargs["expected_deletion_generation"] = generation
        else:
            status_kwargs["expected_region_generation"] = region_generation
        if cleanup.error_message:
            status_kwargs["error"] = cleanup.error_message
        written = self.store.update_region_status(
            endpoint["endpoint_name"],
            self.region,
            state,
            **status_kwargs,
        )
        return state, bool(written)

    def _promote_deploying_endpoint(
        self,
        name: str,
        endpoint: dict[str, Any],
        local_state: str,
        *,
        rollout_complete: bool = True,
    ) -> bool:
        """Promote ``desired_state`` from ``deploying`` to ``running`` once every region is up.

        ``deploying`` is the endpoint-wide summary while any target region is
        still converging; ``running`` says the last change is applied in every
        region, and is what ``gco inference status`` and ``list`` report and
        what a caller waits for. Serving does not wait for it: the inference
        proxy serves a region whose own status is ``running`` under either
        state.

        Promotion is decided from live local readiness (``local_state``, the
        state this pass just wrote) plus explicit ``running`` observations for
        every *other* target region. A region whose rolling update is still
        under way (``rollout_complete`` is false here, or
        ``rollout_complete: false`` in its stored status) serves from the
        previous template's pods but has not applied the change, so it holds the
        promotion back. The endpoint object may contain a stale local
        region_status from before this pass, which is why the local region is
        never read back from it.

        The write is fenced on the lifecycle id and the ``deploying`` state so a
        concurrent delete or replacement cannot be resurrected. Both the classic
        single-Deployment path and the Mooncake role-keyed path use this.

        Returns:
            ``True`` when a promotion write was issued, ``False`` otherwise.
        """
        if (
            local_state != "running"
            or not rollout_complete
            or endpoint.get("desired_state") != "deploying"
        ):
            return False
        stored_statuses = endpoint.get("region_status", {})
        target_regions = endpoint.get("target_regions", [])
        if not target_regions:
            return False
        for target_region in target_regions:
            if target_region == self.region:
                continue
            target_status = (
                stored_statuses.get(target_region, {}) if isinstance(stored_statuses, dict) else {}
            )
            if (
                not isinstance(target_status, dict)
                or target_status.get("state") != "running"
                or target_status.get("rollout_complete") is False
            ):
                return False
        lifecycle_id = endpoint.get("lifecycle_id")
        if not isinstance(lifecycle_id, str) or not lifecycle_id:
            return False
        self.store.update_desired_state(
            name,
            "running",
            expected_lifecycle_id=lifecycle_id,
            expected_desired_state="deploying",
        )
        return True

    def _check_health_watchdog(
        self,
        name: str,
        namespace: str,
        ready_replicas: int,
        desired_replicas: int,
        spec: dict[str, Any],
        endpoint: dict[str, Any],
    ) -> bool:
        """Track prolonged unavailability without changing shared routing.

        ``gco-system/gco-gateway`` owns the shared ``/inference`` HTTPRoute to
        ``gco-system/inference-proxy``. Individual models are reached through
        internal ClusterIP Services, so their readiness never changes the shared
        Gateway or HTTPRoute. The threshold still drives degraded-state logging.
        """
        del namespace, spec, endpoint
        if ready_replicas > 0:
            if name in self._unready_since:
                logger.info("Endpoint %s recovered", name)
                del self._unready_since[name]
            return False

        now = datetime.now(UTC)
        if name not in self._unready_since:
            self._unready_since[name] = now
            logger.warning(
                "Endpoint %s has 0/%d ready replicas, starting health watchdog timer",
                name,
                desired_replicas,
            )
            return False

        unready_duration = (now - self._unready_since[name]).total_seconds()
        threshold_exceeded = unready_duration >= self._unhealthy_threshold_seconds
        if threshold_exceeded:
            logger.warning(
                "WATCHDOG: Endpoint %s has been unavailable for %ds (threshold %ds); "
                "the authenticated proxy will return 503 until it recovers",
                name,
                int(unready_duration),
                self._unhealthy_threshold_seconds,
            )
        return threshold_exceeded
