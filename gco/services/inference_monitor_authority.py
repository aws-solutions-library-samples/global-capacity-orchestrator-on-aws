"""Ownership checks and fencing for the Kubernetes objects of an endpoint.

Every object the monitor creates for an endpoint carries the endpoint's
lifecycle id, its Region generation and the leader epoch as annotations, and
the ``gco.io/endpoint`` label naming the endpoint. Before it patches, claims
or deletes an object, the monitor compares those with the endpoint record it
is reconciling and re-reads DynamoDB, and it fails closed with
``ReconcileFencedError`` when another leader or another incarnation of the
endpoint owns the object. Deletes carry UID and resourceVersion preconditions
and are confirmed by a read.
"""

import re
from collections.abc import Callable, Mapping
from typing import Any, NoReturn

from kubernetes import client
from kubernetes.client.exceptions import ApiException

from gco.services.inference_monitor_base import (
    _LIFECYCLE_ANNOTATION,
    _REGION_GENERATION_ANNOTATION,
    ForeignEndpointResourceError,
    ReconcileAuthority,
    ReconcileFencedError,
    ResourceCleanupResult,
    logger,
)
from gco.services.inference_monitor_leadership import LeaderElectionMixin
from gco.services.inference_store import endpoint_object_names

# The endpoint an object belongs to, on the metadata of every object the
# monitor creates (never on a pod template, where adding it would roll pods).
# Object names are derived from endpoint names without reserved suffixes, so
# ``llama-canary`` is both the canary of ``llama`` and the primary of an
# endpoint named ``llama-canary``; the label tells them apart.
ENDPOINT_NAME_LABEL = "gco.io/endpoint"
_LABEL_VALUE_PATTERN = re.compile(r"[A-Za-z0-9](?:[-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?")


def _legacy_ingress_names(endpoint_name: str) -> tuple[str, str]:
    """The ALB Ingresses releases up to v4.1.0 created for ``endpoint_name``.

    ``inference-{name}`` routed the endpoint (a canary shared it through
    weighted actions), and from v3.0.0 ``inference-{name}-proxy`` routed a
    disaggregated endpoint's prefill-decode proxy. Later releases route every
    endpoint through the shared ``gco-system/inference-proxy`` and create no
    Ingress; endpoint cleanup still deletes these two.
    """
    return f"inference-{endpoint_name}", f"inference-{endpoint_name}-proxy"


class ResourceAuthorityMixin(LeaderElectionMixin):
    """Provenance checks, authorized creates and fenced deletes for an endpoint's objects."""

    def _authority_from_endpoint(self, endpoint: dict[str, Any]) -> ReconcileAuthority | None:
        """Build object-level provenance for a production endpoint snapshot."""
        lifecycle_id = endpoint.get("lifecycle_id")
        generations = endpoint.get("region_generations")
        region_generation = generations.get(self.region) if isinstance(generations, dict) else None
        if not isinstance(lifecycle_id, str) or not lifecycle_id:
            if isinstance(endpoint.get("updated_at"), str):
                raise ReconcileFencedError("endpoint snapshot has no lifecycle authority")
            return None  # Compatibility for isolated method-level fixtures only.
        if not isinstance(region_generation, str) or not region_generation:
            if isinstance(endpoint.get("updated_at"), str):
                raise ReconcileFencedError("endpoint snapshot has no Region generation")
            return None
        desired_state = endpoint.get("desired_state")
        targets = endpoint.get("target_regions")
        target_regions = targets if isinstance(targets, list) else []
        deletion_generation = endpoint.get("deletion_generation")
        return ReconcileAuthority(
            endpoint_name=str(endpoint.get("endpoint_name", "")),
            lifecycle_id=lifecycle_id,
            region_generation=region_generation,
            leader_epoch=self._leader_epoch or f"direct-{lifecycle_id[:16]}",
            deletion_generation=(
                deletion_generation
                if isinstance(deletion_generation, str) and deletion_generation
                else None
            ),
            deleting=desired_state == "deleted",
            region_removed=desired_state != "deleted" and self.region not in target_regions,
        )

    def _strong_authority_matches(self, authority: ReconcileAuthority) -> bool:
        """Re-read DynamoDB before claiming legacy/previous-epoch objects."""
        try:
            latest = self.store.get_endpoint(authority.endpoint_name, consistent_read=True)
        except AttributeError, TypeError:
            return getattr(self, "_lease_name", None) is None
        if not isinstance(latest, dict):
            return getattr(self, "_lease_name", None) is None
        if latest.get("lifecycle_id") != authority.lifecycle_id:
            return False
        if authority.deleting:
            return (
                latest.get("desired_state") == "deleted"
                and latest.get("deletion_generation") == authority.deletion_generation
            )
        generations = latest.get("region_generations")
        return (
            latest.get("desired_state") != "deleted"
            and isinstance(generations, dict)
            and generations.get(self.region) == authority.region_generation
        )

    @staticmethod
    def _object_metadata(resource: Any) -> tuple[Any, dict[str, str], str | None, str | None]:
        """Return metadata, annotations, UID, and resourceVersion for typed/dict objects."""
        if isinstance(resource, dict):
            metadata = resource.get("metadata")
            metadata = metadata if isinstance(metadata, dict) else {}
            annotations = metadata.get("annotations")
            return (
                metadata,
                dict(annotations) if isinstance(annotations, dict) else {},
                metadata.get("uid") if isinstance(metadata.get("uid"), str) else None,
                (
                    metadata.get("resourceVersion")
                    if isinstance(metadata.get("resourceVersion"), str)
                    else None
                ),
            )
        metadata = getattr(resource, "metadata", None)
        annotations = getattr(metadata, "annotations", None)
        uid = getattr(metadata, "uid", None)
        resource_version = getattr(metadata, "resource_version", None)
        return (
            metadata,
            dict(annotations) if isinstance(annotations, dict) else {},
            uid if isinstance(uid, str) else None,
            resource_version if isinstance(resource_version, str) else None,
        )

    @staticmethod
    def _object_labels(resource: Any) -> dict[str, str]:
        if isinstance(resource, dict):
            metadata = resource.get("metadata")
            labels = metadata.get("labels") if isinstance(metadata, dict) else None
        else:
            metadata = getattr(resource, "metadata", None)
            labels = getattr(metadata, "labels", None)
        return dict(labels) if isinstance(labels, dict) else {}

    @classmethod
    def _has_monitor_provenance(cls, resource: Any) -> bool:
        labels = cls._object_labels(resource)
        return labels.get("project") == "gco" and labels.get("gco.io/type") == "inference"

    def _name_derived_by_another_endpoint(
        self, resource_name: str, endpoint_name: str, kind: str
    ) -> bool:
        """Whether another endpoint record also derives ``resource_name`` for ``kind``.

        A legacy Ingress name is compared with the other endpoints' legacy
        Ingress names only: ``inference-llama`` is the Ingress of ``llama`` and
        the Deployment of an endpoint named ``inference-llama``, which are
        different objects.
        """
        for other in getattr(self, "_endpoint_names", ()):
            if other == endpoint_name:
                continue
            derived = (
                frozenset(_legacy_ingress_names(other))
                if kind == "ingress"
                else endpoint_object_names(other)
            )
            if resource_name in derived:
                return True
        return False

    def _owned_labels(self, labels: Mapping[str, str]) -> dict[str, str]:
        """``labels`` plus :data:`ENDPOINT_NAME_LABEL` for the endpoint being reconciled.

        For object metadata only, never a pod template: an existing
        Deployment's pods would roll if its template gained the label.
        """
        owned = dict(labels)
        authority = getattr(self, "_active_authority", None)
        if authority is not None and _LABEL_VALUE_PATTERN.fullmatch(authority.endpoint_name):
            owned[ENDPOINT_NAME_LABEL] = authority.endpoint_name
        return owned

    def _handoff_stale_resource(
        self,
        resource: Any,
        *,
        kind: str,
        resource_name: str,
        delete_resource: Callable[..., Any] | None,
        reason: str,
    ) -> NoReturn:
        """UID-delete a proven stale monitor object only for current DDB authority."""
        authority = getattr(self, "_active_authority", None)
        if (
            authority is None
            or delete_resource is None
            or not self._has_monitor_provenance(resource)
            or not self._strong_authority_matches(authority)
        ):
            raise ReconcileFencedError(f"{kind} {resource_name} {reason}")
        self._assert_current_leadership()
        try:
            delete_resource(
                body=self._delete_options_for(
                    resource,
                    kind=kind,
                    resource_name=resource_name,
                )
            )
        except ApiException as error:
            if error.status not in {404, 409}:
                raise
        raise ReconcileFencedError(
            f"{kind} {resource_name} stale authority handoff deletion requested"
        )

    def _authorize_resource(
        self,
        resource: Any,
        *,
        kind: str,
        resource_name: str,
        patch_metadata: Callable[..., Any] | None = None,
        read_resource: Callable[[], Any] | None = None,
        delete_resource: Callable[..., Any] | None = None,
        allow_region_mismatch: bool = False,
    ) -> Any:
        """Verify lifecycle provenance and CAS-claim the current leader epoch."""
        authority = getattr(self, "_active_authority", None)
        if authority is None:
            return resource
        self._assert_current_leadership()
        _metadata, annotations, _uid, resource_version = self._object_metadata(resource)
        if getattr(self, "_lease_name", None) is None and resource_version is None:
            # Historical method-level fixtures use metadata-less MagicMocks.
            # Production reconciliation always has a Lease and real metadata.
            return resource
        observed_lifecycle = annotations.get(_LIFECYCLE_ANNOTATION)
        owner = self._object_labels(resource).get(ENDPOINT_NAME_LABEL)
        if owner is not None and owner != authority.endpoint_name:
            raise ForeignEndpointResourceError(
                f"{kind} {resource_name} belongs to endpoint {owner}, not {authority.endpoint_name}"
            )
        if (
            owner is None
            and observed_lifecycle != authority.lifecycle_id
            and self._name_derived_by_another_endpoint(resource_name, authority.endpoint_name, kind)
        ):
            # Created before the label existed by another lifecycle: a stale
            # incarnation of this endpoint, or the object of the other endpoint
            # that derives the same name. Only the label could tell, so it is
            # neither claimed nor handed off.
            raise ForeignEndpointResourceError(
                f"{kind} {resource_name} has no {ENDPOINT_NAME_LABEL} label and another "
                "endpoint derives the same name; it is left untouched"
            )
        if observed_lifecycle is None and not self._has_monitor_provenance(resource):
            raise ReconcileFencedError(f"{kind} {resource_name} has ambiguous legacy ownership")
        if observed_lifecycle not in (None, authority.lifecycle_id):
            self._handoff_stale_resource(
                resource,
                kind=kind,
                resource_name=resource_name,
                delete_resource=delete_resource,
                reason="belongs to another endpoint lifecycle",
            )
        observed_region = annotations.get(_REGION_GENERATION_ANNOTATION)
        if not allow_region_mismatch and observed_region not in (None, authority.region_generation):
            self._handoff_stale_resource(
                resource,
                kind=kind,
                resource_name=resource_name,
                delete_resource=delete_resource,
                reason="belongs to another Region generation",
            )
        expected = authority.annotations
        if all(annotations.get(key) == value for key, value in expected.items()):
            return resource
        if patch_metadata is None or read_resource is None:
            raise ReconcileFencedError(f"{kind} {resource_name} lacks current immutable provenance")
        if not isinstance(resource_version, str) or not resource_version:
            raise ReconcileFencedError(
                f"{kind} {resource_name} has no resourceVersion for authority claim"
            )
        if not self._strong_authority_matches(authority):
            raise ReconcileFencedError("endpoint authority changed before Kubernetes mutation")
        self._assert_current_leadership()
        merged = dict(annotations)
        merged.update(expected)
        claim: dict[str, Any] = {"resourceVersion": resource_version, "annotations": merged}
        # Object metadata only: a Deployment's pod template is untouched. The
        # generated admin Secret keeps its exact ownership labels (its
        # lifecycle annotation identifies it; no other endpoint derives it).
        if (
            owner is None
            and kind != "secret"
            and _LABEL_VALUE_PATTERN.fullmatch(authority.endpoint_name)
        ):
            claim["labels"] = {ENDPOINT_NAME_LABEL: authority.endpoint_name}
        try:
            patch_metadata(body={"metadata": claim})
        except Exception as error:
            raise ReconcileFencedError(
                f"{kind} {resource_name} changed during authority claim"
            ) from error
        claimed = read_resource()
        _metadata, claimed_annotations, _claimed_uid, _claimed_version = self._object_metadata(
            claimed
        )
        if not all(claimed_annotations.get(key) == value for key, value in expected.items()):
            raise ReconcileFencedError(
                f"{kind} {resource_name} authority claim could not be verified"
            )
        return claimed

    def _provenance_annotations(self) -> dict[str, str] | None:
        authority = getattr(self, "_active_authority", None)
        return dict(authority.annotations) if authority is not None else None

    def _assert_mutation_authority(self) -> None:
        authority = getattr(self, "_active_authority", None)
        if authority is None:
            return
        self._assert_current_leadership()
        if not self._strong_authority_matches(authority):
            raise ReconcileFencedError("endpoint authority changed before Kubernetes mutation")

    def _read_or_create(self, read: Callable[[], Any], create: Callable[[], object]) -> Any | None:
        """Return the live object, or create it and return ``None``.

        In the steady state the object exists and this costs one read, without
        the Lease and DynamoDB reads that authorize a mutation. A missing object
        is created under :meth:`_assert_mutation_authority`; a create that loses
        a race to another writer (409) returns the object that writer created.
        """
        try:
            return read()
        except ApiException as error:
            if error.status != 404:
                raise
        self._assert_mutation_authority()
        try:
            create()
        except ApiException as error:
            if error.status != 409:
                raise
            return read()
        return None

    def _confirm_created_resource(
        self,
        *,
        kind: str,
        resource_name: str,
        read_resource: Callable[[], Any],
        delete_resource: Callable[..., Any],
    ) -> Any:
        """Compensate an exact just-created object if Lease/DDB authority changed."""
        authority = getattr(self, "_active_authority", None)
        if authority is None:
            return None
        try:
            created = read_resource()
        except ApiException as error:
            if getattr(self, "_lease_name", None) is None and error.status == 404:
                return None
            raise
        _metadata, annotations, _uid, resource_version = self._object_metadata(created)
        if getattr(self, "_lease_name", None) is None and resource_version is None:
            return created
        if not all(annotations.get(key) == value for key, value in authority.annotations.items()):
            raise ReconcileFencedError(f"{kind} {resource_name} post-create provenance changed")
        try:
            self._assert_mutation_authority()
        except ReconcileFencedError:
            # This process created the exact annotated UID. Remove only that UID;
            # a replacement racing into the name makes the precondition fail and
            # is never touched.
            try:
                delete_resource(
                    body=self._delete_options_for(
                        created,
                        kind=kind,
                        resource_name=resource_name,
                    )
                )
            except ApiException as error:
                if error.status not in {404, 409}:
                    logger.warning(
                        "Post-create compensation failed for %s/%s: status %s",
                        kind,
                        resource_name,
                        error.status,
                    )
            raise
        return created

    def _delete_options_for(self, resource: Any, *, kind: str, resource_name: str) -> Any:
        """Build UID/resourceVersion delete preconditions for one authorized object."""
        _metadata, _annotations, uid, resource_version = self._object_metadata(resource)
        if uid and resource_version:
            return client.V1DeleteOptions(
                propagation_policy="Foreground",
                preconditions=client.V1Preconditions(
                    uid=uid,
                    resource_version=resource_version,
                ),
            )
        if (
            getattr(self, "_active_authority", None) is None
            or getattr(self, "_lease_name", None) is None
        ):
            return client.V1DeleteOptions(
                propagation_policy="Foreground",
                preconditions=client.V1Preconditions(uid=uid) if uid else None,
            )
        raise ReconcileFencedError(
            f"{kind} {resource_name} lacks UID/resourceVersion delete authority"
        )

    @staticmethod
    def _cleanup_error(
        operation: str,
        kind: str,
        resource_name: str,
        error: Exception,
    ) -> str:
        """Build a bounded error containing only an endpoint-owned name."""
        status_value = getattr(error, "status", None)
        status = f" (status {status_value})" if status_value is not None else ""
        return f"{operation} {kind} {resource_name} failed{status}"

    def _delete_and_confirm(
        self,
        *,
        kind: str,
        resource_name: str,
        delete_call: Callable[..., Any],
        read_call: Callable[[], Any],
        patch_metadata: Callable[..., Any] | None,
        pending: list[str],
        errors: list[str],
        observed_resource: Any | None = None,
        foreign: set[str] | None = None,
    ) -> bool:
        """Read-authorize-delete one exact UID/resourceVersion, then re-observe.

        An object that belongs to another endpoint (see
        :class:`ForeignEndpointResourceError`) is neither deleted nor waited
        for: it counts as absent, and its ``kind/name`` is added to ``foreign``.
        """
        resource_id = f"{kind}/{resource_name}"
        if observed_resource is not None:
            observed = observed_resource
        else:
            try:
                observed = read_call()
            except ApiException as error:
                if error.status == 404:
                    return False
                errors.append(self._cleanup_error("read", kind, resource_name, error))
                return False
            except Exception as error:
                errors.append(self._cleanup_error("read", kind, resource_name, error))
                return False

        try:
            observed = self._authorize_resource(
                observed,
                kind=kind,
                resource_name=resource_name,
                patch_metadata=patch_metadata,
                read_resource=read_call,
                delete_resource=delete_call,
                allow_region_mismatch=bool(
                    self._active_authority and self._active_authority.region_removed
                ),
            )
        except ForeignEndpointResourceError as error:
            logger.info("Left %s alone during cleanup: %s", resource_id, error)
            if foreign is not None:
                foreign.add(resource_id)
            return False
        _metadata, _annotations, observed_uid, _resource_version = self._object_metadata(observed)
        self._assert_mutation_authority()
        try:
            delete_call(
                body=self._delete_options_for(observed, kind=kind, resource_name=resource_name)
            )
        except ApiException as error:
            if error.status != 404:
                errors.append(self._cleanup_error("delete", kind, resource_name, error))
        except Exception as error:
            errors.append(self._cleanup_error("delete", kind, resource_name, error))

        try:
            remaining = read_call()
        except ApiException as error:
            if error.status == 404:
                return True
            errors.append(self._cleanup_error("read", kind, resource_name, error))
            return True
        except Exception as error:
            errors.append(self._cleanup_error("read", kind, resource_name, error))
            return True

        _metadata, _annotations, remaining_uid, _remaining_version = self._object_metadata(
            remaining
        )
        # A replacement with a different UID is never deleted by this stale
        # observation. Its continued presence intentionally blocks cleanup.
        if observed_uid and remaining_uid and remaining_uid != observed_uid:
            pending.append(f"{resource_id}:replacement")
        else:
            pending.append(resource_id)
        return True

    @staticmethod
    def _merge_cleanup_results(*results: ResourceCleanupResult) -> ResourceCleanupResult:
        """Combine independently attempted cleanup groups without losing failures."""
        return ResourceCleanupResult(
            pending=tuple(item for result in results for item in result.pending),
            errors=tuple(item for result in results for item in result.errors),
            resources_found=any(result.resources_found for result in results),
        )
