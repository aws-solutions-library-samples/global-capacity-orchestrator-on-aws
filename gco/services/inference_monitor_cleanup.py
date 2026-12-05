"""Deleting the Kubernetes objects of an endpoint, and its model cache.

Runs when an endpoint is deleted or leaves this Region. The names of every
object an endpoint can own derive from its name, so cleanup deletes each one by
name under the ownership checks, including the generated admin Secret and the
per-endpoint Ingresses releases up to v4.1.0 created. An object counts as gone
only once a read finds it absent, and objects its controllers generated
(ReplicaSets, Pods, Endpoints, EndpointSlices) are read too, so the Region
acknowledges cleanup only when nothing is left.

The pods of an endpoint with an S3 model source copy the weights onto the
inference namespace's EFS volume. Once a deleted endpoint's objects are gone,
so none of its pods can still write there, cleanup runs a Job,
``<name>-rmcache``, that removes the endpoint's directories from the volume. It
records how the Job ended in the Region status, then deletes the Job, and the
Region acknowledges only once the Job and its pods are gone as well. An
endpoint that leaves a Region keeps its cache there until it is deleted.
"""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from typing import Any

from kubernetes import client
from kubernetes.client.exceptions import ApiException

from gco.services.inference_monitor_authority import ENDPOINT_NAME_LABEL, _legacy_ingress_names
from gco.services.inference_monitor_autoscaling import AutoscalingMixin
from gco.services.inference_monitor_base import (
    _LIFECYCLE_ANNOTATION,
    ReconcileAuthority,
    ReconcileFencedError,
    ResourceCleanupResult,
    logger,
)
from gco.services.inference_monitor_deployments import (
    AWS_CLI_IMAGE,
    MODEL_CACHE_CLAIM,
    MODEL_CACHE_MOUNT_DIR,
    _model_cache_dir,
)
from gco.services.inference_monitor_pd_proxy import AdminApiKeySecretError, PdProxyMixin
from gco.services.inference_monitor_status import (
    MODEL_CACHE_CLEANUP_FAILED,
    MODEL_CACHE_CLEANUP_SUCCEEDED,
    RegionStatusMixin,
    recorded_model_cache_cleanup,
)
from gco.services.inference_monitor_tls import _tls_proxy_config_map_name
from gco.services.inference_store import validate_endpoint_name

# The Job that removes a deleted endpoint's model cache is named
# ``<endpoint name><MODEL_CACHE_CLEANUP_JOB_SUFFIX>``. A Job's pods carry its
# name as a label value, so a Job name has at most 63 characters, and the
# longest endpoint name (inference_store.ENDPOINT_NAME_MAX_LENGTH, 55) leaves
# 8 for the suffix. No other object of any endpoint is a Job, so the name
# cannot collide with one and is not in inference_store.endpoint_object_names.
MODEL_CACHE_CLEANUP_JOB_SUFFIX = "-rmcache"
# Marks the Job, and its pods, as the model cache cleanup.
MODEL_CACHE_CLEANUP_COMPONENT_LABEL = "gco.io/component"
MODEL_CACHE_CLEANUP_COMPONENT = "model-cache-cleanup"
# The Job retries a failed removal twice (a retry carries on where the last
# attempt stopped), and the Job controller fails it once it has run this long,
# counted from its start, so scheduling and the image pull count too.
MODEL_CACHE_CLEANUP_BACKOFF_LIMIT = 2
MODEL_CACHE_CLEANUP_DEADLINE_SECONDS = 600
# A Job that has not finished this long after it was created counts as failed,
# for a Job the Job controller does not run (one held suspended, say).
MODEL_CACHE_CLEANUP_GIVE_UP_SECONDS = MODEL_CACHE_CLEANUP_DEADLINE_SECONDS + 300
# The TTL controller deletes a finished Job the monitor never came back for.
MODEL_CACHE_CLEANUP_TTL_SECONDS = 3600
# The owner of every file the efs-sc access points create (their uid and gid in
# 20-storage-efs.yaml). The removal runs as it, never as root.
MODEL_CACHE_OWNER_ID = 1000
# A directory the Job may remove: one endpoint-name-shaped entry of the volume.
_MODEL_CACHE_DIRECTORY = re.compile(
    re.escape(MODEL_CACHE_MOUNT_DIR) + r"/[a-z](?:[-a-z0-9]*[a-z0-9])?"
)
# Statuses a create of the Job keeps failing with: the request is refused (RBAC
# or admission) or invalid. The removal is then given up as if the Job failed.
_PERMANENT_CREATE_STATUSES = frozenset({400, 403, 422})
# The label the Job controller puts on every pod of a Job.
_JOB_NAME_POD_LABEL = "batch.kubernetes.io/job-name"


def model_cache_cleanup_job_name(endpoint_name: str) -> str:
    """The name of the Job that removes ``endpoint_name``'s model cache."""
    return f"{endpoint_name}{MODEL_CACHE_CLEANUP_JOB_SUFFIX}"


def _syncs_model_cache(spec: dict[str, Any] | None) -> bool:
    """Whether ``spec``'s pods copy an S3 model source onto the volume.

    The test the ``model-sync`` init container is rendered under
    (``DeploymentMixin._build_inference_deployment_object``).
    """
    source = spec.get("model_source") if isinstance(spec, dict) else None
    return isinstance(source, str) and source.startswith("s3://")


def _model_cache_directories(
    endpoint_name: str, other_endpoint_names: Iterable[str]
) -> tuple[str, ...]:
    """The cache directories of ``endpoint_name`` that no other endpoint's pods sync into.

    Its Deployment and Mooncake roles sync into ``/models/<name>`` and its
    canary into ``/models/<name>-canary``. A directory another endpoint
    record's pods sync into is left alone: an endpoint named ``<name>-canary``
    created before deploys refused such names, say.

    Raises:
        ValueError: ``endpoint_name`` is not a valid endpoint name.
    """
    validate_endpoint_name(endpoint_name)
    used_by_others = {
        directory
        for other in other_endpoint_names
        if other != endpoint_name
        for directory in (other, f"{other}-canary")
    }
    return tuple(
        _model_cache_dir(directory)
        for directory in (endpoint_name, f"{endpoint_name}-canary")
        if directory not in used_by_others
    )


@dataclass(frozen=True)
class ModelCacheCleanup:
    """What one pass found of a deleted endpoint's model cache cleanup.

    ``cleanup`` holds the Job and pods still present and the failed requests,
    and is merged with the endpoint's object cleanup before the observation is
    recorded. ``outcome`` is how the Job ended (``MODEL_CACHE_CLEANUP_SUCCEEDED``
    or ``MODEL_CACHE_CLEANUP_FAILED``) once that is known.
    """

    cleanup: ResourceCleanupResult = field(default_factory=ResourceCleanupResult)
    outcome: str | None = None


@dataclass(frozen=True)
class EndpointResourceInventory:
    """Deterministic names of every top-level Kubernetes object owned by an endpoint."""

    deployments: tuple[str, ...]
    services: tuple[str, ...]
    horizontal_pod_autoscalers: tuple[str, ...]
    scaled_objects: tuple[str, ...]
    config_maps: tuple[str, ...]
    legacy_ingresses: tuple[str, ...]
    generated_admin_secret: str


class CleanupMixin(PdProxyMixin, AutoscalingMixin):
    """Deletes every object an endpoint owns and reports what is still present."""

    @staticmethod
    def _endpoint_resource_inventory(name: str) -> EndpointResourceInventory:
        """Return every deterministic endpoint-owned resource name.

        The shared ``mooncake-master`` Service/StatefulSet and any Secret named
        by the user are deliberately excluded.
        """
        return EndpointResourceInventory(
            deployments=(
                name,
                f"{name}-canary",
                f"{name}-prefill",
                f"{name}-decode",
                f"{name}-proxy",
            ),
            services=(
                name,
                f"{name}-canary",
                f"{name}-prefill",
                f"{name}-decode",
                f"{name}-proxy",
            ),
            horizontal_pod_autoscalers=(
                name,
                f"{name}-prefill",
                f"{name}-decode",
                f"keda-hpa-{name}",
                f"keda-hpa-{name}-prefill",
                f"keda-hpa-{name}-decode",
            ),
            scaled_objects=(
                name,
                f"{name}-prefill",
                f"{name}-decode",
            ),
            config_maps=(
                f"{name}-mooncake",
                f"{name}-pd-proxy",
                _tls_proxy_config_map_name(name),
            ),
            legacy_ingresses=_legacy_ingress_names(name),
            generated_admin_secret=f"{name}-admin",
        )

    @staticmethod
    def _generated_child_matches(
        item: Any,
        kind: str,
        deployment_names: tuple[str, ...],
        service_names: tuple[str, ...],
        replica_set_names: tuple[str, ...] = (),
    ) -> bool:
        """Match generated children only through exact parent identity."""
        metadata = getattr(item, "metadata", None)
        child_name = getattr(metadata, "name", None)
        labels = getattr(metadata, "labels", None)
        labels = labels if isinstance(labels, dict) else {}
        owner_references = getattr(metadata, "owner_references", None)
        owners = owner_references if isinstance(owner_references, (list, tuple)) else ()

        if kind in {"replicaset", "pod"}:
            app_name = labels.get("app")
            if app_name not in deployment_names:
                return False
            if labels.get("project") != "gco" or labels.get("gco.io/type") != "inference":
                return False
            if not owners:
                return True
            for owner in owners:
                owner_kind = getattr(owner, "kind", None)
                owner_name = getattr(owner, "name", None)
                if owner_kind == "Deployment" and owner_name in deployment_names:
                    return True
                if kind == "pod" and owner_kind == "ReplicaSet" and owner_name in replica_set_names:
                    return True
            return False

        if kind == "endpoints":
            return isinstance(child_name, str) and child_name in service_names
        if kind == "endpointslice":
            service_name = labels.get("kubernetes.io/service-name")
            return isinstance(service_name, str) and service_name in service_names
        return False

    def _observe_generated_children(
        self,
        name: str,
        namespace: str,
        inventory: EndpointResourceInventory,
        pending: list[str],
        errors: list[str],
    ) -> bool:
        """Inventory exact endpoint children once per kind and dependency order."""
        resources_found = False
        matched_replica_sets: list[str] = []
        list_calls: tuple[tuple[str, Callable[[], Any]], ...] = (
            (
                "replicaset",
                partial(
                    self.apps_v1.list_namespaced_replica_set,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
            ),
            (
                "pod",
                partial(
                    self.core_v1.list_namespaced_pod,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
            ),
            (
                "endpoints",
                partial(
                    self.core_v1.list_namespaced_endpoints,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
            ),
            (
                "endpointslice",
                partial(
                    self.discovery_v1.list_namespaced_endpoint_slice,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
            ),
        )
        for kind, list_call in list_calls:
            try:
                response = list_call()
            except ApiException as error:
                errors.append(self._cleanup_error("list", kind, name, error))
                continue
            except Exception as error:
                errors.append(self._cleanup_error("list", kind, name, error))
                continue
            items = getattr(response, "items", None)
            if not isinstance(items, (list, tuple)):
                items = ()
            for item in items:
                if not self._generated_child_matches(
                    item,
                    kind,
                    inventory.deployments,
                    inventory.services,
                    tuple(matched_replica_sets),
                ):
                    continue
                metadata = getattr(item, "metadata", None)
                child_name = getattr(metadata, "name", "unknown")
                if kind == "replicaset" and isinstance(child_name, str):
                    matched_replica_sets.append(child_name)
                pending.append(f"{kind}/{child_name}")
                resources_found = True
        return resources_found

    def _delete_resources(
        self,
        name: str,
        namespace: str,
        spec: dict[str, Any] | None = None,
        *,
        expected_lifecycle_id: str | None = None,
    ) -> ResourceCleanupResult:
        """Delete parents and prove all top-level/generated children absent."""
        inventory = self._endpoint_resource_inventory(name)
        autoscaler_cleanup = self._delete_autoscalers(
            inventory.scaled_objects,
            inventory.horizontal_pod_autoscalers,
            namespace,
        )
        pending = list(autoscaler_cleanup.pending)
        errors = list(autoscaler_cleanup.errors)
        resources_found = autoscaler_cleanup.resources_found
        # Parents at this endpoint's names that belong to another endpoint;
        # their pods and endpoint slices are that endpoint's too.
        foreign: set[str] = set()

        for deployment_name in inventory.deployments:
            resources_found |= self._delete_and_confirm(
                kind="deployment",
                resource_name=deployment_name,
                delete_call=partial(
                    self.apps_v1.delete_namespaced_deployment,
                    deployment_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                read_call=partial(
                    self.apps_v1.read_namespaced_deployment,
                    deployment_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                patch_metadata=partial(
                    self.apps_v1.patch_namespaced_deployment,
                    deployment_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                pending=pending,
                errors=errors,
                foreign=foreign,
            )

        for service_name in inventory.services:
            resources_found |= self._delete_and_confirm(
                kind="service",
                resource_name=service_name,
                delete_call=partial(
                    self.core_v1.delete_namespaced_service,
                    service_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                read_call=partial(
                    self.core_v1.read_namespaced_service,
                    service_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                patch_metadata=partial(
                    self.core_v1.patch_namespaced_service,
                    service_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                pending=pending,
                errors=errors,
                foreign=foreign,
            )

        for config_map_name in inventory.config_maps:
            resources_found |= self._delete_and_confirm(
                kind="configmap",
                resource_name=config_map_name,
                delete_call=partial(
                    self.core_v1.delete_namespaced_config_map,
                    config_map_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                read_call=partial(
                    self.core_v1.read_namespaced_config_map,
                    config_map_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                patch_metadata=partial(
                    self.core_v1.patch_namespaced_config_map,
                    config_map_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                pending=pending,
                errors=errors,
            )

        for ingress_name in inventory.legacy_ingresses:
            resources_found |= self._delete_and_confirm(
                kind="ingress",
                resource_name=ingress_name,
                delete_call=partial(
                    self.networking_v1.delete_namespaced_ingress,
                    ingress_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                read_call=partial(
                    self.networking_v1.read_namespaced_ingress,
                    ingress_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                patch_metadata=partial(
                    self.networking_v1.patch_namespaced_ingress,
                    ingress_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                pending=pending,
                errors=errors,
            )

        resources_found |= self._observe_generated_children(
            name,
            namespace,
            replace(
                inventory,
                deployments=tuple(
                    deployment_name
                    for deployment_name in inventory.deployments
                    if f"deployment/{deployment_name}" not in foreign
                ),
                services=tuple(
                    service_name
                    for service_name in inventory.services
                    if f"service/{service_name}" not in foreign
                ),
            ),
            pending,
            errors,
        )

        # A user-named Secret is external and survives. The conventional name
        # is auto-managed only when both labels and immutable provenance match;
        # an ambiguous same-name Secret blocks terminal cleanup.
        mooncake = spec.get("mooncake") if isinstance(spec, dict) else None
        proxy = mooncake.get("proxy") if isinstance(mooncake, dict) else None
        named_secret = proxy.get("admin_api_key_secret") if isinstance(proxy, dict) else None
        generated_secret = inventory.generated_admin_secret
        if named_secret != generated_secret:
            try:
                secret = self.core_v1.read_namespaced_secret(
                    generated_secret,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                )
            except ApiException as error:
                if error.status != 404:
                    errors.append(self._cleanup_error("read", "secret", generated_secret, error))
            except Exception as error:
                errors.append(self._cleanup_error("read", "secret", generated_secret, error))
            else:
                resources_found = True
                if isinstance(expected_lifecycle_id, str) and expected_lifecycle_id:
                    try:
                        owned_secret = self._require_owned_admin_secret(
                            secret,
                            generated_secret,
                            namespace,
                            expected_lifecycle_id,
                        )
                    except AdminApiKeySecretError:
                        errors.append(
                            f"ambiguous secret {generated_secret} is not owned by lifecycle "
                            f"{expected_lifecycle_id}"
                        )
                    else:
                        resources_found |= self._delete_and_confirm(
                            kind="secret",
                            resource_name=generated_secret,
                            delete_call=partial(
                                self.core_v1.delete_namespaced_secret,
                                generated_secret,
                                namespace,
                                _request_timeout=self._k8s_timeout,
                            ),
                            read_call=partial(
                                self.core_v1.read_namespaced_secret,
                                generated_secret,
                                namespace,
                                _request_timeout=self._k8s_timeout,
                            ),
                            patch_metadata=partial(
                                self.core_v1.patch_namespaced_secret,
                                generated_secret,
                                namespace,
                                _request_timeout=self._k8s_timeout,
                            ),
                            pending=pending,
                            errors=errors,
                            observed_resource=owned_secret,
                        )
                else:
                    errors.append(
                        f"ambiguous secret {generated_secret} is not owned by lifecycle unknown"
                    )

        return ResourceCleanupResult(
            pending=tuple(sorted(set(pending))),
            errors=tuple(errors),
            resources_found=resources_found,
        )

    def _remove_model_cache(
        self,
        endpoint: dict[str, Any],
        namespace: str,
        spec: dict[str, Any] | None,
        *,
        objects_absent: bool,
    ) -> ModelCacheCleanup:
        """Remove a deleted endpoint's model cache from the volume, one step per pass.

        Only an endpoint being deleted whose pods synced an S3 model source has
        one. The Job ``<name>-rmcache`` is created once ``objects_absent`` says
        this pass found every object of the endpoint gone, so no pod of it can
        still write to the cache. Each later pass reads the Job: while it runs
        it is pending; once it has ended, how it ended is returned for the
        Region status, and the pass after the status records it deletes the
        Job, which stays pending until the Job and its pods are gone. A failed
        Job is not run again: the deletion goes on with a warning naming the
        directories left on the volume. The Job's name and the recorded outcome
        carry this across monitor restarts and leader changes.
        """
        authority = self._active_authority
        if authority is None or not authority.deleting or not _syncs_model_cache(spec):
            return ModelCacheCleanup()
        name = authority.endpoint_name
        try:
            directories = _model_cache_directories(name, self._endpoint_names)
        except ValueError:
            logger.warning("Endpoint %r has an invalid name; its model cache is left on EFS", name)
            return ModelCacheCleanup()
        if not directories:
            return ModelCacheCleanup()
        job_name = model_cache_cleanup_job_name(name)
        recorded = recorded_model_cache_cleanup(endpoint, self.region)
        batch_v1 = client.BatchV1Api(self.api_client)
        try:
            job = batch_v1.read_namespaced_job(
                job_name, namespace, _request_timeout=self._k8s_timeout
            )
        except ApiException as error:
            if error.status != 404:
                return self._model_cache_cleanup_error("read", job_name, error, recorded)
            job = None
        except Exception as error:
            return self._model_cache_cleanup_error("read", job_name, error, recorded)
        if job is not None:
            return self._observe_model_cache_cleanup_job(
                job, job_name, namespace, directories, recorded, authority, batch_v1
            )
        if recorded is not None:
            return ModelCacheCleanup(
                cleanup=self._model_cache_cleanup_pods(job_name, namespace), outcome=recorded
            )
        if not objects_absent:
            return ModelCacheCleanup()
        return self._start_model_cache_cleanup(
            job_name, namespace, directories, authority, batch_v1
        )

    def _model_cache_cleanup_error(
        self, operation: str, job_name: str, error: Exception, recorded: str | None
    ) -> ModelCacheCleanup:
        return ModelCacheCleanup(
            cleanup=ResourceCleanupResult(
                errors=(self._cleanup_error(operation, "job", job_name, error),)
            ),
            outcome=recorded,
        )

    def _observe_model_cache_cleanup_job(
        self,
        job: Any,
        job_name: str,
        namespace: str,
        directories: tuple[str, ...],
        recorded: str | None,
        authority: ReconcileAuthority,
        batch_v1: client.BatchV1Api,
    ) -> ModelCacheCleanup:
        """Follow the Job found at the cleanup Job's name for one pass."""
        labels = self._object_labels(job)
        if (
            labels.get(ENDPOINT_NAME_LABEL) != authority.endpoint_name
            or labels.get(MODEL_CACHE_CLEANUP_COMPONENT_LABEL) != MODEL_CACHE_CLEANUP_COMPONENT
            or not self._has_monitor_provenance(job)
        ):
            # Not a Job the monitor created for this endpoint (the tenant roles
            # may write Jobs in the namespace). It is neither deleted nor waited
            # for, and this endpoint's Job cannot be created in its place.
            if recorded is None:
                logger.warning(
                    "Job %s/%s is not the model cache cleanup of endpoint %s; leaving %s on EFS",
                    namespace,
                    job_name,
                    authority.endpoint_name,
                    ", ".join(directories),
                )
            return ModelCacheCleanup(outcome=recorded or MODEL_CACHE_CLEANUP_FAILED)
        _metadata, annotations, _uid, _version = self._object_metadata(job)
        if annotations.get(_LIFECYCLE_ANNOTATION) != authority.lifecycle_id:
            # An earlier lifecycle of the endpoint left it. That lifecycle was
            # purged, so the Job removes the same directories this one would;
            # it is deleted before this lifecycle's own Job is created.
            return ModelCacheCleanup(
                cleanup=self._delete_model_cache_cleanup_job(
                    job, job_name, namespace, batch_v1, pending_id=f"job/{job_name}:stale"
                ),
                outcome=recorded,
            )
        if recorded is not None:
            return ModelCacheCleanup(
                cleanup=self._delete_model_cache_cleanup_job(job, job_name, namespace, batch_v1),
                outcome=recorded,
            )
        # Kept until the Region status records how it ended, so a restart
        # between the two cannot run it again.
        return ModelCacheCleanup(
            cleanup=ResourceCleanupResult(pending=(f"job/{job_name}",), resources_found=True),
            outcome=self._model_cache_cleanup_job_outcome(job, job_name, directories),
        )

    @staticmethod
    def _model_cache_cleanup_job_outcome(
        job: Any, job_name: str, directories: tuple[str, ...]
    ) -> str | None:
        """How the cleanup Job ended, or ``None`` while it may still run.

        A Job ends with its ``Complete`` or ``Failed`` condition, which the Job
        controller of Kubernetes 1.31 and later sets once every pod of the Job
        has stopped. A Job that has neither this long after its creation
        (``MODEL_CACHE_CLEANUP_GIVE_UP_SECONDS``) counts as failed.
        """
        conditions = getattr(getattr(job, "status", None), "conditions", None)
        for condition in conditions if isinstance(conditions, list) else ():
            if getattr(condition, "status", None) != "True":
                continue
            condition_type = getattr(condition, "type", None)
            if condition_type == "Complete":
                logger.info("Job %s removed the model cache %s", job_name, ", ".join(directories))
                return MODEL_CACHE_CLEANUP_SUCCEEDED
            if condition_type == "Failed":
                logger.warning(
                    "Job %s failed (%s); the model cache %s may be left on EFS",
                    job_name,
                    getattr(condition, "reason", None) or "no reason given",
                    ", ".join(directories),
                )
                return MODEL_CACHE_CLEANUP_FAILED
        created = getattr(getattr(job, "metadata", None), "creation_timestamp", None)
        if not isinstance(created, datetime):
            return None
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if (datetime.now(UTC) - created).total_seconds() < MODEL_CACHE_CLEANUP_GIVE_UP_SECONDS:
            return None
        logger.warning(
            "Job %s has not finished %d seconds after it was created; giving up, "
            "the model cache %s may be left on EFS",
            job_name,
            MODEL_CACHE_CLEANUP_GIVE_UP_SECONDS,
            ", ".join(directories),
        )
        return MODEL_CACHE_CLEANUP_FAILED

    def _delete_model_cache_cleanup_job(
        self,
        job: Any,
        job_name: str,
        namespace: str,
        batch_v1: client.BatchV1Api,
        *,
        pending_id: str | None = None,
    ) -> ResourceCleanupResult:
        """Delete the read Job by UID and resourceVersion, then confirm it and its pods gone.

        The Job is deleted in the foreground, so it stays readable until its
        pods are gone.
        """
        errors: list[str] = []
        self._assert_mutation_authority()
        try:
            batch_v1.delete_namespaced_job(
                job_name,
                namespace,
                body=self._delete_options_for(job, kind="job", resource_name=job_name),
                _request_timeout=self._k8s_timeout,
            )
        except ApiException as error:
            if error.status != 404:
                errors.append(self._cleanup_error("delete", "job", job_name, error))
        except Exception as error:
            errors.append(self._cleanup_error("delete", "job", job_name, error))
        try:
            batch_v1.read_namespaced_job(job_name, namespace, _request_timeout=self._k8s_timeout)
        except ApiException as error:
            if error.status == 404:
                return self._merge_cleanup_results(
                    ResourceCleanupResult(errors=tuple(errors), resources_found=True),
                    self._model_cache_cleanup_pods(job_name, namespace),
                )
            errors.append(self._cleanup_error("read", "job", job_name, error))
        except Exception as error:
            errors.append(self._cleanup_error("read", "job", job_name, error))
        else:
            return ResourceCleanupResult(
                pending=(pending_id or f"job/{job_name}",),
                errors=tuple(errors),
                resources_found=True,
            )
        return ResourceCleanupResult(errors=tuple(errors), resources_found=True)

    def _model_cache_cleanup_pods(self, job_name: str, namespace: str) -> ResourceCleanupResult:
        """The pods of the cleanup Job still present, which keep the cleanup pending."""
        try:
            response = self.core_v1.list_namespaced_pod(
                namespace,
                label_selector=f"{_JOB_NAME_POD_LABEL}={job_name}",
                _request_timeout=self._k8s_timeout,
            )
        except Exception as error:
            return ResourceCleanupResult(
                errors=(self._cleanup_error("list", "pod", job_name, error),)
            )
        items = getattr(response, "items", None)
        pods = tuple(
            f"pod/{getattr(getattr(item, 'metadata', None), 'name', 'unknown')}"
            for item in (items if isinstance(items, (list, tuple)) else ())
        )
        return ResourceCleanupResult(pending=pods, resources_found=bool(pods))

    def _start_model_cache_cleanup(
        self,
        job_name: str,
        namespace: str,
        directories: tuple[str, ...],
        authority: ReconcileAuthority,
        batch_v1: client.BatchV1Api,
    ) -> ModelCacheCleanup:
        """Create the cleanup Job, unless a strong read shows this Region past that.

        The pass's endpoint snapshot comes from an eventually consistent scan,
        so the record is read again before the create: this Region may already
        have recorded how a Job ended, or acknowledged the deletion, and then
        the record of another lifecycle may follow its purge at any time.
        """
        try:
            latest = self.store.get_endpoint(authority.endpoint_name, consistent_read=True)
        except Exception as error:
            return ModelCacheCleanup(
                cleanup=ResourceCleanupResult(
                    errors=(
                        self._cleanup_error("read", "endpoint", authority.endpoint_name, error),
                    )
                )
            )
        if (
            not isinstance(latest, dict)
            or latest.get("lifecycle_id") != authority.lifecycle_id
            or latest.get("desired_state") != "deleted"
            or latest.get("deletion_generation") != authority.deletion_generation
        ):
            raise ReconcileFencedError("endpoint authority changed before the model cache cleanup")
        durable = recorded_model_cache_cleanup(latest, self.region)
        if durable is not None:
            return ModelCacheCleanup(
                cleanup=self._model_cache_cleanup_pods(job_name, namespace), outcome=durable
            )
        if RegionStatusMixin._cleanup_ack_is_terminal(latest, self.region):
            return ModelCacheCleanup()
        body = self._model_cache_cleanup_job(authority.endpoint_name, namespace, directories)
        self._assert_mutation_authority()
        try:
            batch_v1.create_namespaced_job(namespace, body, _request_timeout=self._k8s_timeout)
        except ApiException as error:
            if error.status == 409:
                # Another writer created it; the next pass reads it.
                return ModelCacheCleanup(
                    cleanup=ResourceCleanupResult(
                        pending=(f"job/{job_name}",), resources_found=True
                    )
                )
            if error.status in _PERMANENT_CREATE_STATUSES:
                logger.warning(
                    "Could not create Job %s/%s (status %s); the model cache %s of deleted "
                    "endpoint %s is left on EFS",
                    namespace,
                    job_name,
                    error.status,
                    ", ".join(directories),
                    authority.endpoint_name,
                )
                return ModelCacheCleanup(outcome=MODEL_CACHE_CLEANUP_FAILED)
            return self._model_cache_cleanup_error("create", job_name, error, None)
        except Exception as error:
            return self._model_cache_cleanup_error("create", job_name, error, None)
        self._confirm_created_resource(
            kind="job",
            resource_name=job_name,
            read_resource=partial(
                batch_v1.read_namespaced_job,
                job_name,
                namespace,
                _request_timeout=self._k8s_timeout,
            ),
            delete_resource=partial(
                batch_v1.delete_namespaced_job,
                job_name,
                namespace,
                _request_timeout=self._k8s_timeout,
            ),
        )
        logger.info(
            "Started Job %s/%s to remove the model cache %s of deleted endpoint %s",
            namespace,
            job_name,
            ", ".join(directories),
            authority.endpoint_name,
        )
        return ModelCacheCleanup(
            cleanup=ResourceCleanupResult(pending=(f"job/{job_name}",), resources_found=True)
        )

    def _model_cache_cleanup_job(
        self, endpoint_name: str, namespace: str, directories: tuple[str, ...]
    ) -> client.V1Job:
        """The Job that removes ``directories`` from the inference namespace's EFS volume.

        Its one container runs ``rm -rf --`` on the directories as literal argv,
        with no shell, from the pinned AWS CLI image ``model-sync`` already
        pulls. It mounts the volume as the model pods do, runs as the access
        point's owner with a read-only root filesystem, no capabilities, the
        runtime's seccomp profile and no service account token, and asks for
        little CPU and memory.

        Raises:
            ValueError: A directory is not one entry of the volume named like
                an endpoint.
        """
        if not directories or not all(
            _MODEL_CACHE_DIRECTORY.fullmatch(directory) for directory in directories
        ):
            raise ValueError(f"refusing to remove model cache directories {directories!r}")
        component = {MODEL_CACHE_CLEANUP_COMPONENT_LABEL: MODEL_CACHE_CLEANUP_COMPONENT}
        container = client.V1Container(
            name="remove-model-cache",
            image=AWS_CLI_IMAGE,
            command=["rm"],
            args=["-rf", "--", *directories],
            resources=client.V1ResourceRequirements(
                requests={"cpu": "50m", "memory": "64Mi"},
                limits={"cpu": "500m", "memory": "128Mi"},
            ),
            security_context=client.V1SecurityContext(
                allow_privilege_escalation=False,
                read_only_root_filesystem=True,
                capabilities=client.V1Capabilities(drop=["ALL"]),
            ),
            volume_mounts=[
                client.V1VolumeMount(name="model-storage", mount_path=MODEL_CACHE_MOUNT_DIR)
            ],
        )
        return client.V1Job(
            api_version="batch/v1",
            kind="Job",
            metadata=client.V1ObjectMeta(
                name=model_cache_cleanup_job_name(endpoint_name),
                namespace=namespace,
                labels=self._owned_labels(
                    {"project": "gco", "gco.io/type": "inference", **component}
                ),
                annotations=self._provenance_annotations(),
            ),
            spec=client.V1JobSpec(
                backoff_limit=MODEL_CACHE_CLEANUP_BACKOFF_LIMIT,
                active_deadline_seconds=MODEL_CACHE_CLEANUP_DEADLINE_SECONDS,
                ttl_seconds_after_finished=MODEL_CACHE_CLEANUP_TTL_SECONDS,
                template=client.V1PodTemplateSpec(
                    # No gco.io/type: inference, so none of the model pods'
                    # network rules admit the pod; it needs no network (the
                    # node mounts EFS).
                    metadata=client.V1ObjectMeta(labels={"project": "gco", **component}),
                    spec=client.V1PodSpec(
                        restart_policy="Never",
                        automount_service_account_token=False,
                        enable_service_links=False,
                        security_context=client.V1PodSecurityContext(
                            run_as_non_root=True,
                            run_as_user=MODEL_CACHE_OWNER_ID,
                            run_as_group=MODEL_CACHE_OWNER_ID,
                            seccomp_profile=client.V1SeccompProfile(type="RuntimeDefault"),
                        ),
                        containers=[container],
                        volumes=[
                            client.V1Volume(
                                name="model-storage",
                                persistent_volume_claim=(
                                    client.V1PersistentVolumeClaimVolumeSource(
                                        claim_name=MODEL_CACHE_CLAIM
                                    )
                                ),
                            )
                        ],
                    ),
                ),
            ),
        )
