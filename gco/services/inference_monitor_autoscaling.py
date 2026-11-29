"""Autoscalers for classic endpoints and Mooncake roles.

CPU and memory targets become a HorizontalPodAutoscaler. GPU utilization is
not a Kubernetes resource metric, so a target list that asks for a GPU metric
becomes a KEDA ScaledObject with an ``aws-cloudwatch`` trigger on
ContainerInsights instead, which carries the CPU and memory targets too. Once
autoscaling is enabled the autoscaler alone sets the Deployment's replica
count, and a switch between HPA, KEDA and a static count waits until the
previous owner is gone.
"""

from functools import partial
from typing import Any

from kubernetes import client
from kubernetes.client.exceptions import ApiException

from gco.k8s_objects import present
from gco.services.inference_monitor_base import ReconcileFencedError, ResourceCleanupResult, logger
from gco.services.inference_monitor_deployments import DeploymentMixin

# GPU utilization is not a Kubernetes Resource metric, so a native
# HorizontalPodAutoscaler cannot scale on it (Resource metrics are limited to
# cpu and memory). The cluster's amazon-cloudwatch-observability agent publishes
# per-pod GPU utilization to CloudWatch ContainerInsights, so any autoscaler
# that requests a GPU metric is materialized as a KEDA ScaledObject with an
# aws-cloudwatch trigger instead. KEDA generates the backing HPA under the hood,
# and cpu/memory targets ride along as native cpu/memory triggers on the same
# ScaledObject. KEDA is a mandatory cluster component, so this path is always
# available.
KEDA_API_GROUP = "keda.sh"
KEDA_API_VERSION = "v1alpha1"
KEDA_SCALEDOBJECT_PLURAL = "scaledobjects"

# Metric types that can only be served via CloudWatch (KEDA), keyed to the
# ContainerInsights metric the aws-cloudwatch trigger reads. PodName in the
# ContainerInsights dimension set is the workload (Deployment) name, so the
# dimension triple ClusterName/Namespace/PodName yields the average across a
# Deployment's pods — exactly the signal autoscaling needs.
GPU_METRIC_NAMESPACE = "ContainerInsights"
_CLOUDWATCH_METRIC_BY_TYPE = {
    "gpu": "pod_gpu_utilization",
    "gpu_memory": "pod_gpu_memory_utilization",
}


class AutoscalingMixin(DeploymentMixin):
    """Applies, verifies and removes HPAs and KEDA ScaledObjects."""

    def _delete_scaled_objects(
        self,
        names: tuple[str, ...],
        namespace: str,
    ) -> ResourceCleanupResult:
        """Delete and verify the requested KEDA ScaledObjects."""
        pending: list[str] = []
        errors: list[str] = []
        resources_found = False
        custom_objects = client.CustomObjectsApi(self.api_client)
        for autoscaler_name in names:
            resources_found |= self._delete_and_confirm(
                kind="scaledobject",
                resource_name=autoscaler_name,
                delete_call=partial(
                    custom_objects.delete_namespaced_custom_object,
                    group=KEDA_API_GROUP,
                    version=KEDA_API_VERSION,
                    namespace=namespace,
                    plural=KEDA_SCALEDOBJECT_PLURAL,
                    name=autoscaler_name,
                    _request_timeout=self._k8s_timeout,
                ),
                read_call=partial(
                    custom_objects.get_namespaced_custom_object,
                    group=KEDA_API_GROUP,
                    version=KEDA_API_VERSION,
                    namespace=namespace,
                    plural=KEDA_SCALEDOBJECT_PLURAL,
                    name=autoscaler_name,
                    _request_timeout=self._k8s_timeout,
                ),
                patch_metadata=partial(
                    custom_objects.patch_namespaced_custom_object,
                    group=KEDA_API_GROUP,
                    version=KEDA_API_VERSION,
                    namespace=namespace,
                    plural=KEDA_SCALEDOBJECT_PLURAL,
                    name=autoscaler_name,
                    _request_timeout=self._k8s_timeout,
                ),
                pending=pending,
                errors=errors,
            )
        return ResourceCleanupResult(
            pending=tuple(pending),
            errors=tuple(errors),
            resources_found=resources_found,
        )

    def _delete_hpas(
        self,
        names: tuple[str, ...],
        namespace: str,
    ) -> ResourceCleanupResult:
        """Delete and verify the requested native or KEDA-generated HPAs."""
        pending: list[str] = []
        errors: list[str] = []
        resources_found = False
        autoscaling_v2 = client.AutoscalingV2Api(self.api_client)
        for autoscaler_name in names:
            resources_found |= self._delete_and_confirm(
                kind="hpa",
                resource_name=autoscaler_name,
                delete_call=partial(
                    autoscaling_v2.delete_namespaced_horizontal_pod_autoscaler,
                    autoscaler_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                read_call=partial(
                    autoscaling_v2.read_namespaced_horizontal_pod_autoscaler,
                    autoscaler_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                patch_metadata=partial(
                    autoscaling_v2.patch_namespaced_horizontal_pod_autoscaler,
                    autoscaler_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                pending=pending,
                errors=errors,
            )
        return ResourceCleanupResult(
            pending=tuple(pending),
            errors=tuple(errors),
            resources_found=resources_found,
        )

    def _delete_autoscalers(
        self,
        scaled_object_names: tuple[str, ...],
        hpa_names: tuple[str, ...],
        namespace: str,
    ) -> ResourceCleanupResult:
        """Delete every autoscaler owner and wait for all of them to disappear."""
        # KEDA must stop first; only then is it safe to remove its generated HPA
        # alongside any native HPA that may remain from a prior configuration.
        scaled_objects = self._delete_scaled_objects(scaled_object_names, namespace)
        hpas = self._delete_hpas(hpa_names, namespace)
        return self._merge_cleanup_results(scaled_objects, hpas)

    def _build_hpa_metrics(self, metrics_config: list[dict[str, Any]]) -> list[Any]:
        """Translate a metrics config list into autoscaler metric specs.

        Each entry names a resource (``cpu`` or ``memory``) and a target
        average utilization. Unrecognized entries are skipped, and when nothing
        recognizable remains the autoscaler falls back to scaling on CPU at 70%
        so a Deployment is never left without a scaling signal.
        """
        hpa_metrics = []
        for m in metrics_config:
            metric_type = m.get("type", "cpu")
            target_value = m.get("target", 70)

            if metric_type == "cpu":
                hpa_metrics.append(
                    client.V2MetricSpec(
                        type="Resource",
                        resource=client.V2ResourceMetricSource(
                            name="cpu",
                            target=client.V2MetricTarget(
                                type="Utilization",
                                average_utilization=target_value,
                            ),
                        ),
                    )
                )
            elif metric_type == "memory":
                hpa_metrics.append(
                    client.V2MetricSpec(
                        type="Resource",
                        resource=client.V2ResourceMetricSource(
                            name="memory",
                            target=client.V2MetricTarget(
                                type="Utilization",
                                average_utilization=target_value,
                            ),
                        ),
                    )
                )

        if not hpa_metrics:
            # Default to CPU if no recognized metrics
            hpa_metrics.append(
                client.V2MetricSpec(
                    type="Resource",
                    resource=client.V2ResourceMetricSource(
                        name="cpu",
                        target=client.V2MetricTarget(
                            type="Utilization",
                            average_utilization=70,
                        ),
                    ),
                )
            )

        return hpa_metrics

    @staticmethod
    def _metrics_require_keda(metrics_config: list[dict[str, Any]]) -> bool:
        """Return True when any metric can only be scaled via KEDA/CloudWatch.

        GPU metrics are not Kubernetes Resource metrics, so a native HPA cannot
        consume them. Their presence forces the whole autoscaler onto the KEDA
        ScaledObject path, where cpu/memory targets become native KEDA triggers
        alongside the aws-cloudwatch GPU trigger.
        """
        return any(m.get("type") in _CLOUDWATCH_METRIC_BY_TYPE for m in metrics_config)

    def _build_keda_triggers(
        self,
        metrics_config: list[dict[str, Any]],
        target_name: str,
        namespace: str,
    ) -> list[dict[str, Any]]:
        """Translate a metrics config list into KEDA ScaledObject triggers.

        ``cpu`` and ``memory`` map to KEDA's native resource triggers (the same
        utilization signal a plain HPA would use). ``gpu``/``gpu_memory`` map to
        an ``aws-cloudwatch`` trigger reading the matching ContainerInsights
        metric for this Deployment, identified by the
        ClusterName/Namespace/PodName dimension triple. Unrecognized entries are
        skipped; when nothing recognizable remains the autoscaler falls back to
        CPU at 70% so a Deployment is never left without a scaling signal.
        """
        triggers: list[dict[str, Any]] = []
        for m in metrics_config:
            metric_type = m.get("type", "cpu")
            target_value = m.get("target", 70)

            if metric_type in ("cpu", "memory"):
                triggers.append(
                    {
                        "type": metric_type,
                        "metricType": "Utilization",
                        "metadata": {"value": str(target_value)},
                    }
                )
            elif metric_type in _CLOUDWATCH_METRIC_BY_TYPE:
                triggers.append(
                    {
                        "type": "aws-cloudwatch",
                        "metadata": {
                            "namespace": GPU_METRIC_NAMESPACE,
                            "metricName": _CLOUDWATCH_METRIC_BY_TYPE[metric_type],
                            "dimensionName": "ClusterName;Namespace;PodName",
                            "dimensionValue": f"{self.cluster_id};{namespace};{target_name}",
                            "targetMetricValue": str(target_value),
                            "minMetricValue": "0",
                            "metricStat": "Average",
                            "awsRegion": self.region,
                            "identityOwner": "operator",
                        },
                    }
                )

        if not triggers:
            triggers.append(
                {
                    "type": "cpu",
                    "metricType": "Utilization",
                    "metadata": {"value": "70"},
                }
            )

        return triggers

    def _apply_scaled_object(
        self,
        name: str,
        namespace: str,
        target_name: str,
        min_replicas: int,
        max_replicas: int,
        metrics_config: list[dict[str, Any]],
    ) -> None:
        """Create or patch a KEDA ScaledObject targeting one Deployment.

        Used whenever the metric set includes a GPU signal (see
        :meth:`_metrics_require_keda`). KEDA owns the backing HPA and reads GPU
        utilization from CloudWatch via the keda-operator's IRSA role, scaling
        ``target_name`` between ``min_replicas`` and ``max_replicas``. An
        already-present ScaledObject of the same name is merge-patched rather
        than duplicated.
        """
        body: dict[str, Any] = {
            "apiVersion": f"{KEDA_API_GROUP}/{KEDA_API_VERSION}",
            "kind": "ScaledObject",
            "metadata": {
                "name": name,
                "namespace": namespace,
                "labels": self._owned_labels(
                    {
                        "app": name,
                        "project": "gco",
                        "gco.io/type": "inference",
                    }
                ),
                "annotations": self._provenance_annotations() or {},
            },
            "spec": {
                "scaleTargetRef": {"name": target_name},
                "minReplicaCount": min_replicas,
                "maxReplicaCount": max_replicas,
                "triggers": self._build_keda_triggers(metrics_config, target_name, namespace),
            },
        }

        custom = client.CustomObjectsApi(self.api_client)
        scaled_object: dict[str, Any] = {
            "group": KEDA_API_GROUP,
            "version": KEDA_API_VERSION,
            "namespace": namespace,
            "plural": KEDA_SCALEDOBJECT_PLURAL,
        }
        read_scaled_object = partial(
            custom.get_namespaced_custom_object,
            name=name,
            **scaled_object,
            _request_timeout=self._k8s_timeout,
        )
        delete_scaled_object = partial(
            custom.delete_namespaced_custom_object,
            name=name,
            **scaled_object,
            _request_timeout=self._k8s_timeout,
        )

        def create() -> None:
            custom.create_namespaced_custom_object(
                body=body, **scaled_object, _request_timeout=self._k8s_timeout
            )
            self._confirm_created_resource(
                kind="scaledobject",
                resource_name=name,
                read_resource=read_scaled_object,
                delete_resource=delete_scaled_object,
            )

        existing = self._read_or_create(read_scaled_object, create)
        if existing is None:
            logger.info(
                "Created KEDA ScaledObject %s targeting %s (min=%d, max=%d)",
                name,
                target_name,
                min_replicas,
                max_replicas,
            )
            return
        existing = self._authorize_resource(
            existing,
            kind="scaledobject",
            resource_name=name,
            patch_metadata=partial(
                custom.patch_namespaced_custom_object,
                name=name,
                **scaled_object,
                _request_timeout=self._k8s_timeout,
            ),
            read_resource=read_scaled_object,
            delete_resource=delete_scaled_object,
        )
        _metadata, _annotations, _uid, resource_version = self._object_metadata(existing)
        body["metadata"]["resourceVersion"] = resource_version
        self._assert_mutation_authority()
        custom.patch_namespaced_custom_object(
            name=name, body=body, **scaled_object, _request_timeout=self._k8s_timeout
        )
        logger.info("Updated KEDA ScaledObject %s", name)

    def _apply_hpa(
        self,
        hpa_name: str,
        namespace: str,
        target_name: str,
        min_replicas: int,
        max_replicas: int,
        metrics_config: list[dict[str, Any]],
    ) -> None:
        """Create or patch a single autoscaler targeting one Deployment.

        Builds a V2 autoscaler that scales ``target_name`` between
        ``min_replicas`` and ``max_replicas`` on the given metrics, then creates
        it. An already-present autoscaler of the same name is patched in place
        rather than duplicated. When the metric set includes a GPU signal the
        autoscaler is materialized as a KEDA ScaledObject instead (native HPA
        Resource metrics cannot read GPU utilization).
        """
        if self._metrics_require_keda(metrics_config):
            self._apply_scaled_object(
                name=hpa_name,
                namespace=namespace,
                target_name=target_name,
                min_replicas=min_replicas,
                max_replicas=max_replicas,
                metrics_config=metrics_config,
            )
            return

        hpa = client.V2HorizontalPodAutoscaler(
            metadata=client.V1ObjectMeta(
                name=hpa_name,
                namespace=namespace,
                labels=self._owned_labels(
                    {
                        "app": hpa_name,
                        "project": "gco",
                        "gco.io/type": "inference",
                    }
                ),
                annotations=self._provenance_annotations(),
            ),
            spec=client.V2HorizontalPodAutoscalerSpec(
                scale_target_ref=client.V2CrossVersionObjectReference(
                    api_version="apps/v1",
                    kind="Deployment",
                    name=target_name,
                ),
                min_replicas=min_replicas,
                max_replicas=max_replicas,
                metrics=self._build_hpa_metrics(metrics_config),
            ),
        )

        autoscaling_v2 = client.AutoscalingV2Api(self.api_client)
        read_hpa = partial(
            autoscaling_v2.read_namespaced_horizontal_pod_autoscaler,
            hpa_name,
            namespace,
            _request_timeout=self._k8s_timeout,
        )
        delete_hpa = partial(
            autoscaling_v2.delete_namespaced_horizontal_pod_autoscaler,
            hpa_name,
            namespace,
            _request_timeout=self._k8s_timeout,
        )

        def create() -> None:
            autoscaling_v2.create_namespaced_horizontal_pod_autoscaler(
                namespace, hpa, _request_timeout=self._k8s_timeout
            )
            self._confirm_created_resource(
                kind="hpa",
                resource_name=hpa_name,
                read_resource=read_hpa,
                delete_resource=delete_hpa,
            )

        existing = self._read_or_create(read_hpa, create)
        if existing is None:
            logger.info(
                "Created HPA %s targeting %s (min=%d, max=%d)",
                hpa_name,
                target_name,
                min_replicas,
                max_replicas,
            )
            return
        existing = self._authorize_resource(
            existing,
            kind="hpa",
            resource_name=hpa_name,
            patch_metadata=partial(
                autoscaling_v2.patch_namespaced_horizontal_pod_autoscaler,
                hpa_name,
                namespace,
                _request_timeout=self._k8s_timeout,
            ),
            read_resource=read_hpa,
            delete_resource=delete_hpa,
        )
        _metadata, _annotations, _uid, resource_version = self._object_metadata(existing)
        present(hpa.metadata, "hpa.metadata").resource_version = resource_version
        self._assert_mutation_authority()
        autoscaling_v2.patch_namespaced_horizontal_pod_autoscaler(
            hpa_name,
            namespace,
            hpa,
            _request_timeout=self._k8s_timeout,
        )
        logger.info("Updated HPA %s", hpa_name)

    def _verify_hpa_owner(
        self,
        hpa_name: str,
        namespace: str,
        target_name: str,
    ) -> ResourceCleanupResult:
        """Verify that the exact native/KEDA HPA owns the expected Deployment."""
        autoscaling_v2 = client.AutoscalingV2Api(self.api_client)
        try:
            hpa = autoscaling_v2.read_namespaced_horizontal_pod_autoscaler(
                hpa_name,
                namespace,
                _request_timeout=self._k8s_timeout,
            )
        except ApiException as error:
            if error.status == 404:
                return ResourceCleanupResult(pending=(f"hpa/{hpa_name}",))
            return ResourceCleanupResult(
                errors=(self._cleanup_error("read", "hpa", hpa_name, error),)
            )
        except Exception as error:
            return ResourceCleanupResult(
                errors=(self._cleanup_error("read", "hpa", hpa_name, error),)
            )
        try:
            hpa = self._authorize_resource(
                hpa,
                kind="hpa",
                resource_name=hpa_name,
                patch_metadata=partial(
                    autoscaling_v2.patch_namespaced_horizontal_pod_autoscaler,
                    hpa_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                read_resource=lambda: autoscaling_v2.read_namespaced_horizontal_pod_autoscaler(
                    hpa_name, namespace, _request_timeout=self._k8s_timeout
                ),
                delete_resource=partial(
                    autoscaling_v2.delete_namespaced_horizontal_pod_autoscaler,
                    hpa_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
            )
        except ReconcileFencedError:
            raise
        hpa_spec = getattr(hpa, "spec", None)
        target_ref = getattr(hpa_spec, "scale_target_ref", None)
        observed_api_version = getattr(target_ref, "api_version", None)
        observed_kind = getattr(target_ref, "kind", None)
        observed_target = getattr(target_ref, "name", None)
        if (
            observed_api_version != "apps/v1"
            or observed_kind != "Deployment"
            or observed_target != target_name
        ):
            return ResourceCleanupResult(
                pending=(f"hpa/{hpa_name}",),
                resources_found=True,
            )
        return ResourceCleanupResult(resources_found=True)

    def _reconcile_classic_autoscaler(
        self,
        name: str,
        namespace: str,
        spec: dict[str, Any],
        *,
        apply_desired: bool = True,
    ) -> ResourceCleanupResult:
        """Converge a classic endpoint to exactly one autoscaler owner.

        A stopped target is first restored to a positive minimum, then the
        desired native/KEDA owner is applied and read back before reconciliation
        may proceed. Obsolete owners are always confirmed absent first.
        """
        autoscaling = spec.get("autoscaling", {})
        metrics_config = autoscaling.get("metrics", [{"type": "cpu", "target": 70}])
        keda = self._metrics_require_keda(metrics_config)
        if keda:
            cleanup = self._delete_hpas((name,), namespace)
        else:
            cleanup = self._merge_cleanup_results(
                self._delete_scaled_objects((name,), namespace),
                self._delete_hpas((f"keda-hpa-{name}",), namespace),
            )

        if cleanup.complete and apply_desired:
            target = self._get_deployment(name, namespace)
            current = getattr(getattr(target, "spec", None), "replicas", None)
            if target is not None and current == 0:
                minimum = max(1, int(autoscaling.get("min_replicas", 1)))
                self._scale_deployment(name, namespace, minimum)
            self._create_or_update_hpa(name, namespace, spec)
            desired_hpa = f"keda-hpa-{name}" if keda else name
            return self._merge_cleanup_results(
                cleanup,
                self._verify_hpa_owner(desired_hpa, namespace, name),
            )
        return cleanup

    def _create_or_update_hpa(self, name: str, namespace: str, spec: dict[str, Any]) -> None:
        """Create or update a Horizontal Pod Autoscaler for an inference endpoint."""
        autoscaling_config = spec.get("autoscaling", {})
        if not autoscaling_config.get("enabled"):
            return

        min_replicas = autoscaling_config.get("min_replicas", 1)
        max_replicas = autoscaling_config.get("max_replicas", 10)
        metrics_config = autoscaling_config.get("metrics", [{"type": "cpu", "target": 70}])

        self._apply_hpa(
            hpa_name=name,
            namespace=namespace,
            target_name=name,
            min_replicas=min_replicas,
            max_replicas=max_replicas,
            metrics_config=metrics_config,
        )

    @staticmethod
    def _role_autoscaling_config(
        spec: dict[str, Any],
        role: str,
    ) -> dict[str, Any] | None:
        """Return an enabled role config, or ``None`` for static ownership."""
        mooncake = spec.get("mooncake")
        if not isinstance(mooncake, dict):
            return None
        autoscaling = mooncake.get("autoscaling")
        if not isinstance(autoscaling, dict) or autoscaling.get("enabled") is not True:
            return None
        role_config = autoscaling.get(role)
        return role_config if isinstance(role_config, dict) else None

    def _reconcile_role_autoscaler(
        self,
        name: str,
        namespace: str,
        spec: dict[str, Any],
        role: str,
        *,
        apply_desired: bool = True,
    ) -> ResourceCleanupResult:
        """Converge one Mooncake role to exactly one or zero replica owners."""
        target_name = f"{name}-{role}"
        role_config = self._role_autoscaling_config(spec, role)
        if role_config is None:
            return self._delete_autoscalers(
                (target_name,),
                (target_name, f"keda-hpa-{target_name}"),
                namespace,
            )

        metrics_config = role_config.get("metrics", [{"type": "cpu", "target": 70}])
        if self._metrics_require_keda(metrics_config):
            cleanup = self._delete_hpas((target_name,), namespace)
        else:
            cleanup = self._merge_cleanup_results(
                self._delete_scaled_objects((target_name,), namespace),
                self._delete_hpas((f"keda-hpa-{target_name}",), namespace),
            )
        if cleanup.complete and apply_desired:
            self._create_role_hpa(name, namespace, spec, role)
        return cleanup

    def _create_role_hpa(self, name: str, ns: str, spec: dict[str, Any], role: str) -> None:
        """Create or update one autoscaler for a single Mooncake role.

        When the endpoint's ``mooncake.autoscaling`` block is enabled and
        carries a config for this role, this materializes exactly one autoscaler
        named ``{name}-{role}`` that scales the matching ``{name}-{role}``
        Deployment between the role's ``min_replicas`` and ``max_replicas``. The
        role Deployment itself is already materialized at ``min_replicas`` by
        :meth:`_replica_count_for_role`, so the autoscaler owns the count from
        that lower bound. When autoscaling is absent or disabled, or when the
        role carries no config, no autoscaler is created and the role's replicas
        stay at their topology value.

        Args:
            name: The endpoint name.
            ns: The namespace the role Deployment lives in.
            spec: The endpoint spec; ``spec["mooncake"]["autoscaling"]`` drives
                the bounds and metrics.
            role: One of ``"prefill"`` or ``"decode"``.
        """
        role_cfg = self._role_autoscaling_config(spec, role)
        if role_cfg is None:
            return

        min_replicas = role_cfg.get("min_replicas", 1)
        max_replicas = role_cfg.get("max_replicas", 10)
        metrics_config = role_cfg.get("metrics", [{"type": "cpu", "target": 70}])

        target_name = f"{name}-{role}"
        self._apply_hpa(
            hpa_name=target_name,
            namespace=ns,
            target_name=target_name,
            min_replicas=min_replicas,
            max_replicas=max_replicas,
            metrics_config=metrics_config,
        )
