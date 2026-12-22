"""
Tests for the kubectl-applier Lambda
(`lambda/kubectl-applier-simple/handler.py`), including the inference proxy's
typed TLS CPU request/HPA defaults, fixed application resources and HPA
behavior, complete-file skip behavior when either required autoscaling token is
unresolved, the PriorityClass branch's cluster-scoped create, patch-on-409
convergence, and loud failure paths, an existing Certificate whose key never
rotates patched without a change of key algorithm or size (the P-256 CA an
older cluster holds, while a new cluster gets the manifest's P-384 one and a
rotating leaf is patched as written), and the self-managed Argo CD and
Crossplane manifests (`post-helm-argocd-access.yaml`,
`post-helm-argocd-gitops.yaml`, `post-helm-crossplane.yaml`): API versions that
match the applier's non-overlapping custom-object maps, post-Helm placement
behind their feature gates with exact prune inventories (bindings before the
roles they reference), the Crossplane Function package pinned by release tag
and image-index digest, the fenced `gco-tenants` AppProject planned alone
without GitOps and the root Application rendered with it, tenant write grants
that agree with the Argo CD fence, and read-only grants that never cover
Secrets cluster-wide. Also the internal-PKI plumbing: the cluster-scoped
`ClusterIssuer` custom-object dispatch and readiness alongside `Issuer` and
`Certificate`, and the legacy sweep of the retired `gco-api-selfsigned` Issuer
(a no-op before cert-manager's CRDs exist) and of the v0.1.0–v4.1.0 ALB entry
point (Ingress `gco-system/gco-ingress`, then IngressClass and
IngressClassParams `alb`, cluster-scoped deletes without a namespace, a no-op
without EKS Auto Mode's API), with legacy entries compared to the shipped
manifests by kind and name. Also the issuance fence
(`08-internal-ca-issuance.yaml`): cluster-scoped `ValidatingAdmissionPolicy` /
`ValidatingAdmissionPolicyBinding` create and patch-on-409 dispatch with
existence-only readiness. The EKS bearer token presigns the STS client's
resolved endpoint (aws-cn's `.amazonaws.com.cn` host, checked offline with real
botocore), and every Kubernetes call, typed or dynamic, reaches urllib3 with
the bounded default request timeout unless it sets its own.

Covers the manifest-application state machine that bootstraps the
cluster: the two-phase apply that defers `post-helm-*.yaml` files to
after Helm runs, skipping of placeholder manifests for optional
features, PV smart-recreate (skip when unchanged, delete+recreate
when volumeHandle changes), credential verification before any
mutation, and the AllowedKinds allowlist. The handler_module fixture
reloads the handler with sys.modules cleanup so each test runs
against a fresh import.
"""

import base64
import json
import logging
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
import urllib3
import yaml

from gco.gateway_health_check_config import (
    GATEWAY_HEALTH_CHECK_TOKENS,
    render_gateway_health_check_defaults,
)
from gco.hyperpod_accelerators import ACCELERATOR_LABEL, ACCELERATOR_VALUES, AGENT_DAEMONSETS


def _fully_enabled_replacements(manifests_dir: Path) -> dict[str, str]:
    """Stub every feature-gate placeholder in the real manifests directory.

    Shared by the planner tests that must run against the shipped manifests
    with every optional feature resolved: any remaining ``{{TOKEN}}`` would
    gate its whole file out of the plan and silently exempt it from the
    planner's invariants.
    """
    token_re = re.compile(r"\{\{[A-Za-z0-9_]+\}\}")
    quantity_tokens = {
        "{{INFERENCE_PROXY_TLS_CPU_REQUEST}}",
        "{{MP_CPU_LIMIT}}",
        "{{MP_MEMORY_LIMIT}}",
        "{{QUOTA_MAX_CPU}}",
        "{{QUOTA_MAX_MEMORY}}",
        "{{QUOTA_MAX_GPU}}",
    }
    integer_tokens = {
        "{{INFERENCE_PROXY_TLS_CPU_TARGET_UTILIZATION}}",
        "{{INFERENCE_PROXY_MIN_REPLICAS}}",
        "{{INFERENCE_PROXY_MAX_REPLICAS}}",
        "{{MP_REPLICAS}}",
        "{{MP_HPA_MAX_REPLICAS}}",
        "{{MP_HPA_CPU_TARGET_UTILIZATION}}",
    }
    integer_tokens |= set(GATEWAY_HEALTH_CHECK_TOKENS.values())
    integer_prefixes = ("{{QP_", "{{LIMIT_", "{{QUOTA_MAX_PODS}}")
    replacements: dict[str, str] = {
        "{{VPC_ENDPOINT_CIDR_BLOCKS}}": '- ipBlock:\n            cidr: "10.0.0.0/16"',
        # The Argo CD post-Helm manifests: the regional stack renders these two
        # as single-line JSON (YAML flow style) — the AppProject sourceRepos
        # list and the root Application syncPolicy object — so the stubs keep
        # that shape.
        "{{ARGOCD_SOURCE_REPOS}}": '["*"]',
        "{{ARGOCD_GITOPS_SYNC_POLICY}}": "{}",
    }
    for manifest in sorted(manifests_dir.glob("*.yaml")):
        for token in token_re.findall(manifest.read_text(encoding="utf-8")):
            if token in replacements:
                continue
            if (
                token in quantity_tokens
                or token in integer_tokens
                or token.startswith(integer_prefixes)
            ):
                replacements[token] = "1"
            else:
                replacements[token] = "stub-value"
    return replacements


@pytest.fixture
def handler_module():
    """Import the kubectl-applier handler with mocked dependencies."""
    handler_path = str(Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple")
    sys.path.insert(0, handler_path)
    try:
        # Remove cached module if present
        sys.modules.pop("handler", None)
        import handler

        yield handler
    finally:
        sys.path.pop(0)
        sys.modules.pop("handler", None)


@pytest.fixture(autouse=True)
def _neutralize_legacy_sweep(request):
    """Empty the legacy-removal inventory for every test by default.

    ``apply_manifests`` base passes unconditionally sweep
    ``_LEGACY_REMOVED_RESOURCES``; with an empty inventory
    ``_delete_exact_resources`` returns before building a Kubernetes client,
    so the many base-pass tests that mock ``handler.client`` stay isolated.
    ``TestLegacyRemovedResources`` opts out to exercise the real inventory.
    """
    owner = type(request.instance).__name__ if request.instance is not None else ""
    if "handler_module" not in request.fixturenames or owner == "TestLegacyRemovedResources":
        yield
        return
    handler = request.getfixturevalue("handler_module")
    with patch.object(handler, "_LEGACY_REMOVED_RESOURCES", ()):
        yield


class TestPostHelmDeferral:
    """Tests for the post-helm- filename prefix convention."""

    def test_main_pass_skips_post_helm_files(self, handler_module, tmp_path):
        """Main pass (post_helm=False) skips files prefixed with post-helm-."""
        # Create a post-helm manifest
        (tmp_path / "post-helm-keda.yaml").write_text(
            yaml.dump(
                {
                    "apiVersion": "keda.sh/v1alpha1",
                    "kind": "ScaledJob",
                    "metadata": {"name": "test", "namespace": "default"},
                }
            )
        )
        # Create a normal manifest
        (tmp_path / "00-ns.yaml").write_text(
            yaml.dump(
                {
                    "apiVersion": "v1",
                    "kind": "Namespace",
                    "metadata": {"name": "test-ns"},
                }
            )
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_v1 = MagicMock()
            mock_client.CoreV1Api.return_value = mock_v1
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()

            result = handler_module.apply_manifests("test-cluster", "us-east-1", str(tmp_path), {})

        # Namespace should be applied, ScaledJob should be deferred
        assert result["AppliedCount"] == 1
        assert "post-helm-keda.yaml:deferred-to-post-helm" in result["Skipped"]

    def test_post_helm_pass_only_applies_post_helm_files(self, handler_module, tmp_path):
        """Post-helm pass (post_helm=True) only applies post-helm- files."""
        (tmp_path / "post-helm-keda.yaml").write_text(
            yaml.dump(
                {
                    "apiVersion": "keda.sh/v1alpha1",
                    "kind": "ScaledJob",
                    "metadata": {"name": "test", "namespace": "default"},
                    "spec": {
                        "jobTargetRef": {"template": {"spec": {"containers": [{"name": "test"}]}}}
                    },
                }
            )
        )
        (tmp_path / "00-ns.yaml").write_text(
            yaml.dump(
                {
                    "apiVersion": "v1",
                    "kind": "Namespace",
                    "metadata": {"name": "test-ns"},
                }
            )
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_v1 = MagicMock()
            mock_client.CoreV1Api.return_value = mock_v1
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_custom = MagicMock()
            mock_client.CustomObjectsApi.return_value = mock_custom

            result = handler_module.apply_manifests(
                "test-cluster", "us-east-1", str(tmp_path), {}, post_helm=True
            )

        # Only the ScaledJob should be applied, Namespace skipped
        assert result["AppliedCount"] == 1
        assert result["FailedCount"] == 0


class TestPlaceholderSkipping:
    """Tests for skipping manifests with unreplaced template variables."""

    def test_skips_files_with_unreplaced_placeholders(self, handler_module, tmp_path):
        """Files with {{PLACEHOLDER}} values are skipped (feature not enabled)."""
        (tmp_path / "20-fsx.yaml").write_text(
            "apiVersion: v1\nkind: PersistentVolume\nmetadata:\n  name: test\n"
            "spec:\n  csi:\n    volumeHandle: '{{FSX_FILE_SYSTEM_ID}}'\n"
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch.object(
                handler_module,
                "_prune_disabled_feature",
                return_value={"pruned": [], "failed": []},
            ),
            patch("handler.client") as mock_client,
        ):
            mock_client.CoreV1Api.return_value = MagicMock()
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()

            result = handler_module.apply_manifests("test-cluster", "us-east-1", str(tmp_path), {})

        assert result["AppliedCount"] == 0
        assert "20-fsx.yaml:unreplaced-placeholders" in result["Skipped"]

    def test_applies_files_after_placeholder_replacement(self, handler_module, tmp_path):
        """Files with placeholders are applied after replacement."""
        (tmp_path / "00-ns.yaml").write_text(
            "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: '{{NS_NAME}}'\n"
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_v1 = MagicMock()
            mock_client.CoreV1Api.return_value = mock_v1
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()

            result = handler_module.apply_manifests(
                "test-cluster",
                "us-east-1",
                str(tmp_path),
                {"{{NS_NAME}}": "my-namespace"},
            )

        assert result["AppliedCount"] == 1

    def test_lowercase_double_brace_content_is_not_skipped(self, handler_module, tmp_path):
        """Grafana dashboard legend tokens ({{gpu}}, {{service}}) are NOT
        feature-gate placeholders and must survive substitution untouched.

        Regression guard for the observability dashboard ConfigMaps: the old
        blanket ``"{{" in content and "}}" in content`` check skipped any file
        containing double braces, which would have silently dropped every
        dashboard even when observability is enabled. Only UPPER_SNAKE tokens
        gate a file now.
        """
        (tmp_path / "post-helm-grafana-dashboards.yaml").write_text(
            "apiVersion: v1\n"
            "kind: ConfigMap\n"
            "metadata:\n"
            "  name: gco-dashboard-gpu\n"
            "  namespace: monitoring\n"
            "data:\n"
            '  d.json: \'{"targets":[{"legendFormat":"{{Hostname}} gpu{{gpu}}"}]}\'\n'
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_client.CoreV1Api.return_value = MagicMock()
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()

            result = handler_module.apply_manifests(
                "test-cluster", "us-east-1", str(tmp_path), {}, post_helm=True
            )

        assert result["AppliedCount"] == 1
        assert "unreplaced-placeholders" not in result["Skipped"]

    def test_uppercase_gate_still_skips_even_beside_lowercase_tokens(
        self, handler_module, tmp_path
    ):
        """A file mixing an unresolved UPPER_SNAKE gate with lowercase legend
        tokens is still skipped — the gate placeholder wins.

        This is how the dashboards ConfigMap is turned off when observability
        is disabled: ``{{CLUSTER_OBSERVABILITY_ENABLED}}`` stays unresolved and
        gates the whole file, while the ``{{gpu}}`` legend token alone would
        not have.
        """
        (tmp_path / "post-helm-grafana-dashboards.yaml").write_text(
            "apiVersion: v1\n"
            "kind: ConfigMap\n"
            "metadata:\n"
            "  name: gco-dashboard-gpu\n"
            "  namespace: monitoring\n"
            "  annotations:\n"
            '    gco.io/cluster-observability-enabled: "{{CLUSTER_OBSERVABILITY_ENABLED}}"\n'
            "data:\n"
            '  d.json: \'{"targets":[{"legendFormat":"{{gpu}}"}]}\'\n'
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch.object(
                handler_module,
                "_prune_disabled_feature",
                return_value={"pruned": [], "failed": []},
            ),
            patch("handler.client") as mock_client,
        ):
            mock_client.CoreV1Api.return_value = MagicMock()
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()

            result = handler_module.apply_manifests(
                "test-cluster", "us-east-1", str(tmp_path), {}, post_helm=True
            )

        assert result["AppliedCount"] == 0
        assert "post-helm-grafana-dashboards.yaml:unreplaced-placeholders" in result["Skipped"]


class TestDisabledFeaturePruning:
    """Disabled optional features converge by pruning only owned resources."""

    def test_prunes_only_exact_queue_processor_scaled_job(self, handler_module):
        mock_resource = MagicMock()
        mock_dynamic = MagicMock()
        mock_dynamic.resources.get.return_value = mock_resource
        delete_options = MagicMock()

        with (
            patch.object(
                handler_module.dynamic,
                "DynamicClient",
                return_value=mock_dynamic,
            ),
            patch.object(handler_module.client, "ApiClient", return_value=MagicMock()),
            patch.object(
                handler_module.client,
                "V1DeleteOptions",
                return_value=delete_options,
            ),
        ):
            result = handler_module._prune_disabled_feature(
                "{{QUEUE_PROCESSOR_IMAGE}}", post_helm=True
            )

        mock_dynamic.resources.get.assert_called_once_with(
            api_version="keda.sh/v1alpha1", kind="ScaledJob"
        )
        mock_resource.delete.assert_called_once_with(
            name="sqs-queue-processor",
            namespace="gco-system",
            body=delete_options,
        )
        assert result == {
            "pruned": ["keda.sh/v1alpha1/ScaledJob/gco-system/sqs-queue-processor"],
            "failed": [],
        }

    def test_missing_resource_and_missing_crd_are_noops(self, handler_module):
        from kubernetes.client.rest import ApiException

        missing_resource = MagicMock()
        missing_resource.delete.side_effect = ApiException(status=404, reason="Not Found")
        missing_dynamic = MagicMock()
        missing_dynamic.resources.get.return_value = missing_resource

        with (
            patch.object(
                handler_module.dynamic,
                "DynamicClient",
                return_value=missing_dynamic,
            ),
            patch.object(handler_module.client, "ApiClient", return_value=MagicMock()),
            patch.object(handler_module.client, "V1DeleteOptions", return_value=MagicMock()),
        ):
            result = handler_module._prune_disabled_feature(
                "{{QUEUE_PROCESSOR_IMAGE}}", post_helm=True
            )

        assert result == {"pruned": [], "failed": []}

        missing_dynamic.resources.get.side_effect = handler_module.ResourceNotFoundError(
            "ScaledJob CRD is absent"
        )
        with (
            patch.object(
                handler_module.dynamic,
                "DynamicClient",
                return_value=missing_dynamic,
            ),
            patch.object(handler_module.client, "ApiClient", return_value=MagicMock()),
            patch.object(handler_module.client, "V1DeleteOptions", return_value=MagicMock()),
        ):
            result = handler_module._prune_disabled_feature(
                "{{QUEUE_PROCESSOR_IMAGE}}", post_helm=True
            )

        assert result == {"pruned": [], "failed": []}

    def test_non_404_prune_failure_is_reported(self, handler_module):
        from kubernetes.client.rest import ApiException

        mock_resource = MagicMock()
        mock_resource.delete.side_effect = ApiException(status=403, reason="Forbidden")
        mock_dynamic = MagicMock()
        mock_dynamic.resources.get.return_value = mock_resource

        with (
            patch.object(
                handler_module.dynamic,
                "DynamicClient",
                return_value=mock_dynamic,
            ),
            patch.object(handler_module.client, "ApiClient", return_value=MagicMock()),
            patch.object(handler_module.client, "V1DeleteOptions", return_value=MagicMock()),
        ):
            result = handler_module._prune_disabled_feature(
                "{{QUEUE_PROCESSOR_IMAGE}}", post_helm=True
            )

        assert result["pruned"] == []
        assert result["failed"] == [
            "keda.sh/v1alpha1/ScaledJob/gco-system/sqs-queue-processor:403:Forbidden"
        ]

    def test_reconciles_each_gate_once_and_surfaces_prune_results(self, handler_module, tmp_path):
        for filename in ("post-helm-queue-a.yaml", "post-helm-queue-b.yaml"):
            (tmp_path / filename).write_text(
                "apiVersion: v1\n"
                "kind: ConfigMap\n"
                "metadata:\n"
                "  name: disabled-queue\n"
                "  annotations:\n"
                '    image: "{{QUEUE_PROCESSOR_IMAGE}}"\n'
            )

        pruned = "keda.sh/v1alpha1/ScaledJob/gco-system/sqs-queue-processor"
        failure = f"{pruned}:403:Forbidden"
        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch.object(
                handler_module,
                "_prune_disabled_feature",
                return_value={"pruned": [pruned], "failed": [failure]},
            ) as mock_prune,
            patch("handler.client") as mock_client,
        ):
            mock_client.CoreV1Api.return_value = MagicMock()
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()

            result = handler_module.apply_manifests(
                "test-cluster",
                "us-east-1",
                str(tmp_path),
                {},
                post_helm=True,
            )

        mock_prune.assert_called_once_with("{{QUEUE_PROCESSOR_IMAGE}}", True)
        assert result["PrunedCount"] == 1
        assert result["Pruned"] == pruned
        assert result["PruneFailures"] == failure
        assert result["FailedCount"] == 1
        assert result["Failed"] == f"prune:{failure}"


class TestLegacyRemovedResources:
    """Objects shipped by earlier releases are swept from upgraded clusters."""

    @pytest.mark.parametrize(
        ("gate", "filename", "name"),
        [
            ("{{VALKEY_ENDPOINT}}", "23-storage-valkey.yaml", "gco-valkey"),
            (
                "{{AURORA_PGVECTOR_ENDPOINT}}",
                "24-storage-aurora-pgvector.yaml",
                "gco-aurora-pgvector",
            ),
        ],
    )
    def test_data_service_configmaps_live_only_where_they_are_shipped(
        self, handler_module, gate, filename, name
    ):
        # Valkey and Aurora are reachable from gco-jobs only, so only gco-jobs
        # gets their ConfigMap: disabling the feature prunes exactly that copy,
        # and the copies earlier releases put in gco-system and gco-inference
        # are swept whether the feature is on or off.
        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        shipped = {
            (doc["apiVersion"], doc["kind"], doc["metadata"]["namespace"], doc["metadata"]["name"])
            for doc in _parse_manifest_documents(manifests_dir / filename)
        }
        assert shipped == {("v1", "ConfigMap", "gco-jobs", name)}
        assert set(handler_module._FEATURE_RESOURCE_INVENTORY[(gate, False)]) == shipped
        for namespace in ("gco-system", "gco-inference"):
            assert (
                "v1",
                "ConfigMap",
                namespace,
                name,
            ) in handler_module._LEGACY_REMOVED_RESOURCES

    def test_inventory_targets_the_removed_nvidia_device_plugin(self, handler_module):
        # EKS Auto Mode provides the NVIDIA device plugin built into the node;
        # the community DaemonSet GCO used to ship crash-loops there (NVML
        # ERROR_LIBRARY_NOT_FOUND) and must be deleted from upgraded clusters.
        assert (
            "apps/v1",
            "DaemonSet",
            "kube-system",
            "nvidia-device-plugin-daemonset",
        ) in handler_module._LEGACY_REMOVED_RESOURCES

    def test_inventory_targets_the_retired_job_namespace_policies(self, handler_module):
        # The VPC-CIDR-only HTTPS rule and the Ray-only peer rule are strictly
        # contained by allow-https-egress / allow-vpc-egress /
        # allow-same-namespace; sweeping them keeps the live set equal to the
        # shipped set.
        for name in ("allow-vpc-endpoint-egress", "allow-ray-cluster-internal"):
            assert (
                "networking.k8s.io/v1",
                "NetworkPolicy",
                "gco-jobs",
                name,
            ) in handler_module._LEGACY_REMOVED_RESOURCES

    def test_inventory_targets_the_retired_self_signed_api_issuer(self, handler_module):
        # The API leaves moved to the gco-internal-ca ClusterIssuer; the
        # namespaced selfSigned Issuer they used to name is swept exactly.
        assert (
            "cert-manager.io/v1",
            "Issuer",
            "gco-system",
            "gco-api-selfsigned",
        ) in handler_module._LEGACY_REMOVED_RESOURCES

    def test_inventory_targets_the_v4_alb_entry_point(self, handler_module):
        # v0.1.0 through v4.1.0 shipped 10-ingressclass.yaml and
        # 11-ingress.yaml with exactly these three objects (an
        # internet-facing EKS Auto Mode ALB); v5.0.0 replaced them with the
        # Gateway API entry point. Referrers go first, in the order the EKS
        # Auto Mode guide removes an ALB: Ingress, IngressClass, params.
        v4_entry_point = [
            ("networking.k8s.io/v1", "Ingress", "gco-system", "gco-ingress"),
            ("networking.k8s.io/v1", "IngressClass", None, "alb"),
            ("eks.amazonaws.com/v1", "IngressClassParams", None, "alb"),
        ]
        inventory = list(handler_module._LEGACY_REMOVED_RESOURCES)
        positions = [inventory.index(entry) for entry in v4_entry_point]
        assert positions == sorted(positions)

    def test_v4_alb_entry_point_sweep_deletes_cluster_scoped_objects_without_namespace(
        self, handler_module
    ):
        resources: dict[tuple[str, str], MagicMock] = {}

        def resources_get(*, api_version: str, kind: str) -> MagicMock:
            return resources.setdefault((api_version, kind), MagicMock())

        mock_dynamic = MagicMock()
        mock_dynamic.resources.get.side_effect = resources_get
        delete_options = MagicMock()
        with (
            patch.object(handler_module.dynamic, "DynamicClient", return_value=mock_dynamic),
            patch.object(handler_module.client, "ApiClient", return_value=MagicMock()),
            patch.object(handler_module.client, "V1DeleteOptions", return_value=delete_options),
        ):
            result = handler_module._prune_legacy_removed_resources()

        assert resources[("networking.k8s.io/v1", "Ingress")].delete.call_args_list == [
            call(name="gco-ingress", namespace="gco-system", body=delete_options)
        ]
        assert resources[("networking.k8s.io/v1", "IngressClass")].delete.call_args_list == [
            call(name="alb", body=delete_options)
        ]
        assert resources[("eks.amazonaws.com/v1", "IngressClassParams")].delete.call_args_list == [
            call(name="alb", body=delete_options)
        ]
        assert result["pruned"][-3:] == [
            "networking.k8s.io/v1/Ingress/gco-system/gco-ingress",
            "networking.k8s.io/v1/IngressClass/<cluster>/alb",
            "eks.amazonaws.com/v1/IngressClassParams/<cluster>/alb",
        ]
        assert result["failed"] == []

    def test_ingress_class_params_sweep_without_the_auto_mode_api_is_a_noop(self, handler_module):
        """A cluster without EKS Auto Mode's API group (kind CI) has nothing to sweep."""
        from kubernetes.client.rest import ApiException

        def resources_get(*, api_version: str, kind: str) -> MagicMock:
            if api_version == "eks.amazonaws.com/v1":
                raise handler_module.ResourceNotFoundError(f"no {kind} API")
            resource = MagicMock()
            resource.delete.side_effect = ApiException(status=404, reason="Not Found")
            return resource

        mock_dynamic = MagicMock()
        mock_dynamic.resources.get.side_effect = resources_get
        with (
            patch.object(handler_module.dynamic, "DynamicClient", return_value=mock_dynamic),
            patch.object(handler_module.client, "ApiClient", return_value=MagicMock()),
            patch.object(handler_module.client, "V1DeleteOptions", return_value=MagicMock()),
        ):
            result = handler_module._prune_legacy_removed_resources()

        assert result == {"pruned": [], "failed": []}
        assert call(api_version="eks.amazonaws.com/v1", kind="IngressClassParams") in (
            mock_dynamic.resources.get.call_args_list
        )

    def test_issuer_sweep_before_cert_manager_exists_is_a_noop(self, handler_module):
        """Base pass on a fresh cluster: the cert-manager CRDs do not exist yet."""
        mock_dynamic = MagicMock()

        from kubernetes.client.rest import ApiException

        def resources_get(*, api_version: str, kind: str) -> MagicMock:
            if api_version == "cert-manager.io/v1":
                raise handler_module.ResourceNotFoundError(f"no {kind} API")
            resource = MagicMock()
            resource.delete.side_effect = ApiException(status=404, reason="Not Found")
            return resource

        mock_dynamic.resources.get.side_effect = resources_get
        with (
            patch.object(handler_module.dynamic, "DynamicClient", return_value=mock_dynamic),
            patch.object(handler_module.client, "ApiClient", return_value=MagicMock()),
            patch.object(handler_module.client, "V1DeleteOptions", return_value=MagicMock()),
        ):
            result = handler_module._prune_legacy_removed_resources()

        assert result == {"pruned": [], "failed": []}
        assert call(api_version="cert-manager.io/v1", kind="Issuer") in (
            mock_dynamic.resources.get.call_args_list
        )

    def test_no_legacy_entry_still_ships_as_a_manifest(self, handler_module):
        # Compared by kind, namespace and name, not as text: the IngressClass
        # name "alb" also occurs inside shipped names (gco-aws-alb,
        # allow-alb-to-*), and a ConfigMap swept from one namespace may still
        # ship in another (gco-valkey stays in gco-jobs).
        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        shipped = {
            (
                doc.get("kind"),
                (doc.get("metadata") or {}).get("namespace"),
                (doc.get("metadata") or {}).get("name"),
            )
            for path in sorted(manifests_dir.glob("*.yaml"))
            for doc in _parse_manifest_documents(path)
        }
        assert ("Gateway", "gco-system", "gco-gateway") in shipped
        for _, kind, namespace, name in handler_module._LEGACY_REMOVED_RESOURCES:
            assert (kind, namespace, name) not in shipped, (
                f"{kind} {namespace}/{name} is swept as legacy but still shipped"
            )

    def test_sweep_deletes_exact_resource(self, handler_module):
        mock_resource = MagicMock()
        mock_dynamic = MagicMock()
        mock_dynamic.resources.get.return_value = mock_resource
        delete_options = MagicMock()

        with (
            patch.object(handler_module.dynamic, "DynamicClient", return_value=mock_dynamic),
            patch.object(handler_module.client, "ApiClient", return_value=MagicMock()),
            patch.object(handler_module.client, "V1DeleteOptions", return_value=delete_options),
        ):
            result = handler_module._prune_legacy_removed_resources()

        assert mock_dynamic.resources.get.call_args_list == [
            call(api_version=api_version, kind=kind)
            for api_version, kind, _ns, _name in handler_module._LEGACY_REMOVED_RESOURCES
        ]
        assert mock_resource.delete.call_args_list == [
            call(name=name, namespace=namespace, body=delete_options)
            if namespace is not None
            else call(name=name, body=delete_options)
            for _api, _kind, namespace, name in handler_module._LEGACY_REMOVED_RESOURCES
        ]
        assert result == {
            "pruned": [
                f"{api_version}/{kind}/{namespace or '<cluster>'}/{name}"
                for api_version, kind, namespace, name in handler_module._LEGACY_REMOVED_RESOURCES
            ],
            "failed": [],
        }

    def test_sweep_missing_resource_is_noop(self, handler_module):
        from kubernetes.client.rest import ApiException

        missing_resource = MagicMock()
        missing_resource.delete.side_effect = ApiException(status=404, reason="Not Found")
        mock_dynamic = MagicMock()
        mock_dynamic.resources.get.return_value = missing_resource

        with (
            patch.object(handler_module.dynamic, "DynamicClient", return_value=mock_dynamic),
            patch.object(handler_module.client, "ApiClient", return_value=MagicMock()),
            patch.object(handler_module.client, "V1DeleteOptions", return_value=MagicMock()),
        ):
            result = handler_module._prune_legacy_removed_resources()

        assert result == {"pruned": [], "failed": []}

    def test_base_pass_runs_the_sweep_and_post_helm_does_not(self, handler_module, tmp_path):
        (tmp_path / "00-ns.yaml").write_text(
            yaml.dump(
                {
                    "apiVersion": "v1",
                    "kind": "Namespace",
                    "metadata": {"name": "test-ns"},
                }
            )
        )
        swept = "apps/v1/DaemonSet/kube-system/nvidia-device-plugin-daemonset"
        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch.object(
                handler_module,
                "_prune_legacy_removed_resources",
                return_value={"pruned": [swept], "failed": []},
            ) as mock_sweep,
            patch("handler.client") as mock_client,
        ):
            mock_client.CoreV1Api.return_value = MagicMock()
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()

            base = handler_module.apply_manifests(
                "test-cluster", "us-east-1", str(tmp_path), {}, post_helm=False
            )
            post_helm = handler_module.apply_manifests(
                "test-cluster", "us-east-1", str(tmp_path), {}, post_helm=True
            )

        mock_sweep.assert_called_once_with()
        assert base["PrunedCount"] == 1
        assert base["Pruned"] == swept
        assert post_helm["PrunedCount"] == 0


class TestCertManagerCRDs:
    """Issuer and Certificate resources are applied after cert-manager installs its CRDs."""

    @pytest.mark.parametrize(
        ("kind", "plural"),
        [("Issuer", "issuers"), ("Certificate", "certificates")],
    )
    def test_tls_resource_applied_as_namespaced_custom_object(
        self,
        handler_module,
        tmp_path,
        kind: str,
        plural: str,
    ):
        (tmp_path / f"post-helm-{plural}.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "cert-manager.io/v1",
                    "kind": kind,
                    "metadata": {"name": f"test-{plural}", "namespace": "gco-system"},
                    "spec": {"selfSigned": {}} if kind == "Issuer" else {"secretName": "tls"},
                }
            )
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_client.CoreV1Api.return_value = MagicMock()
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_custom = MagicMock()
            mock_client.CustomObjectsApi.return_value = mock_custom

            result = handler_module.apply_manifests(
                "c", "us-east-1", str(tmp_path), {}, post_helm=True
            )

        assert result["AppliedCount"] == 1
        assert result["FailedCount"] == 0
        args = mock_custom.create_namespaced_custom_object.call_args.args
        assert args[:4] == ("cert-manager.io", "v1", "gco-system", plural)


class TestNeverRotatingCertificateKeepsItsKey:
    """An existing Certificate whose key never rotates is patched without a new key spec.

    cert-manager v1.21 answers a changed ``privateKey.size`` on such a
    Certificate with CannotRegenerateKey and leaves it not Ready, which would
    fail the applier's own validation on every in-place redeploy. The shipped
    case is the CA: a cluster an earlier release created holds a P-256 CA while
    the manifest now asks for P-384.
    """

    @staticmethod
    def _shipped_ca() -> dict:
        manifests = Path(__file__).parent.parent / "lambda/kubectl-applier-simple/manifests"
        documents = yaml.safe_load_all(
            (manifests / "post-helm-api-workload-certificates.yaml").read_text()
        )
        (ca,) = [
            document
            for document in documents
            if document["kind"] == "Certificate"
            and document["metadata"]["name"] == "gco-internal-ca"
        ]
        return ca

    @staticmethod
    def _live(private_key: dict | None) -> dict:
        spec: dict = {"isCA": True}
        if private_key is not None:
            spec["privateKey"] = private_key
        return {"metadata": {"name": "gco-internal-ca"}, "spec": spec}

    def test_the_shipped_ca_never_rotates_its_p384_key(self, handler_module) -> None:
        ca = self._shipped_ca()
        assert ca["spec"]["privateKey"] == {
            "algorithm": "ECDSA",
            "encoding": "PKCS8",
            "size": 384,
            "rotationPolicy": "Never",
        }
        assert handler_module._private_key_never_rotates(ca) is True

    @pytest.mark.parametrize(
        "document",
        [
            {"spec": {"privateKey": {"algorithm": "ECDSA", "rotationPolicy": "Always"}}},
            {"spec": {"privateKey": {"algorithm": "ECDSA"}}},
            {"spec": {"secretName": "tls"}},
            {"spec": {"privateKey": "ECDSA"}},
            {"spec": None},
            {},
        ],
        ids=("always", "unset-policy", "no-key", "malformed-key", "malformed-spec", "no-spec"),
    )
    def test_any_other_certificate_takes_the_manifests_key(self, handler_module, document) -> None:
        assert handler_module._private_key_never_rotates(document) is False

    def test_an_older_clusters_ca_keeps_its_p256_key(self, handler_module, caplog) -> None:
        ca = self._shipped_ca()
        live = self._live({"algorithm": "ECDSA", "encoding": "PKCS1", "size": 256})

        with caplog.at_level(logging.INFO):
            patch_body = handler_module._certificate_patch_body(ca, live)

        assert patch_body["spec"]["privateKey"] == {
            "algorithm": "ECDSA",
            "encoding": "PKCS8",
            "size": 256,
            "rotationPolicy": "Never",
        }
        # Every other field is the manifest's, and the manifest itself is untouched.
        assert {**patch_body["spec"], "privateKey": None} == {**ca["spec"], "privateKey": None}
        assert ca["spec"]["privateKey"]["size"] == 384
        assert "Certificate cert-manager/gco-internal-ca keeps its" in caplog.text
        assert "'size': 256" in caplog.text and "'size': 384" in caplog.text

    def test_a_ca_already_on_the_manifests_key_is_patched_as_written(
        self, handler_module, caplog
    ) -> None:
        ca = self._shipped_ca()

        with caplog.at_level(logging.INFO):
            patch_body = handler_module._certificate_patch_body(
                ca, self._live({"algorithm": "ECDSA", "size": 384})
            )

        assert patch_body == ca
        assert "keeps its" not in caplog.text

    @pytest.mark.parametrize(
        ("live_key", "expected"),
        [
            # No key spec at all: cert-manager's defaults stay, so neither field is sent.
            (None, {"encoding": "PKCS8", "rotationPolicy": "Never"}),
            ("ECDSA", {"encoding": "PKCS8", "rotationPolicy": "Never"}),
            # An algorithm with cert-manager's default size: the size stays unset.
            (
                {"algorithm": "ECDSA"},
                {"algorithm": "ECDSA", "encoding": "PKCS8", "rotationPolicy": "Never"},
            ),
        ],
        ids=("no-key-spec", "malformed-key-spec", "default-size"),
    )
    def test_a_field_the_live_object_lacks_is_left_out_of_the_patch(
        self, handler_module, live_key, expected
    ) -> None:
        patch_body = handler_module._certificate_patch_body(
            self._shipped_ca(), self._live(live_key)
        )

        assert patch_body["spec"]["privateKey"] == expected

    def test_a_live_object_without_a_spec_keeps_whatever_it_has(self, handler_module) -> None:
        patch_body = handler_module._certificate_patch_body(self._shipped_ca(), {"metadata": {}})

        assert patch_body["spec"]["privateKey"] == {"encoding": "PKCS8", "rotationPolicy": "Never"}

    def _apply(self, handler_module, tmp_path, document: dict, *, exists: bool, live: dict):
        from kubernetes.client.rest import ApiException

        (tmp_path / "post-helm-certificates.yaml").write_text(yaml.safe_dump(document))
        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_custom = MagicMock()
            if exists:
                mock_custom.create_namespaced_custom_object.side_effect = ApiException(status=409)
            mock_custom.get_namespaced_custom_object.return_value = live
            mock_client.CustomObjectsApi.return_value = mock_custom
            result = handler_module.apply_manifests(
                "c", "us-east-1", str(tmp_path), {}, post_helm=True
            )
        assert (result["AppliedCount"], result["FailedCount"]) == (1, 0)
        return mock_custom

    def test_an_in_place_apply_reads_the_live_ca_and_keeps_its_key(
        self, handler_module, tmp_path
    ) -> None:
        ca = self._shipped_ca()
        custom = self._apply(
            handler_module,
            tmp_path,
            ca,
            exists=True,
            live=self._live({"algorithm": "ECDSA", "encoding": "PKCS8", "size": 256}),
        )

        custom.get_namespaced_custom_object.assert_called_once_with(
            "cert-manager.io", "v1", "cert-manager", "certificates", "gco-internal-ca"
        )
        patched = custom.patch_namespaced_custom_object.call_args
        assert patched.args == (
            "cert-manager.io",
            "v1",
            "cert-manager",
            "certificates",
            "gco-internal-ca",
        )
        assert patched.kwargs["body"]["spec"]["privateKey"]["size"] == 256

    def test_a_new_cluster_gets_the_manifests_p384_ca(self, handler_module, tmp_path) -> None:
        ca = self._shipped_ca()
        custom = self._apply(handler_module, tmp_path, ca, exists=False, live={})

        assert custom.create_namespaced_custom_object.call_args.kwargs["body"] == ca
        custom.get_namespaced_custom_object.assert_not_called()
        custom.patch_namespaced_custom_object.assert_not_called()

    def test_an_existing_rotating_leaf_is_patched_to_the_manifests_key(
        self, handler_module, tmp_path
    ) -> None:
        """A leaf rotates its key on every issuance, so cert-manager re-issues it as P-384."""
        leaf = {
            "apiVersion": "cert-manager.io/v1",
            "kind": "Certificate",
            "metadata": {"name": "health-monitor-tls", "namespace": "gco-system"},
            "spec": {
                "secretName": "health-monitor-tls",
                "privateKey": {
                    "algorithm": "ECDSA",
                    "encoding": "PKCS8",
                    "size": 384,
                    "rotationPolicy": "Always",
                },
            },
        }
        custom = self._apply(
            handler_module,
            tmp_path,
            leaf,
            exists=True,
            live=self._live({"algorithm": "ECDSA", "size": 256}),
        )

        assert custom.patch_namespaced_custom_object.call_args.kwargs["body"] == leaf
        custom.get_namespaced_custom_object.assert_not_called()


class TestPrometheusOperatorCRDs:
    """ServiceMonitor / PodMonitor are applied as monitoring.coreos.com objects.

    Regression guard: these Prometheus Operator CRDs had no dedicated apply
    branch, so they fell through to the "unsupported kind" skip and were never
    created — silently breaking every cluster-observability scrape target.
    They are applied in the post-Helm pass because the kube-prometheus-stack
    chart registers their CRDs.
    """

    def test_servicemonitor_applied_as_namespaced_custom_object(self, handler_module, tmp_path):
        (tmp_path / "post-helm-servicemonitors.yaml").write_text(
            yaml.dump(
                {
                    "apiVersion": "monitoring.coreos.com/v1",
                    "kind": "ServiceMonitor",
                    "metadata": {"name": "gco-kueue", "namespace": "monitoring"},
                    "spec": {"endpoints": [{"port": "metrics"}]},
                }
            )
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_client.CoreV1Api.return_value = MagicMock()
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_custom = MagicMock()
            mock_client.CustomObjectsApi.return_value = mock_custom

            result = handler_module.apply_manifests(
                "c", "us-east-1", str(tmp_path), {}, post_helm=True
            )

        assert result["AppliedCount"] == 1
        assert result["FailedCount"] == 0
        mock_custom.create_namespaced_custom_object.assert_called_once()
        args = mock_custom.create_namespaced_custom_object.call_args.args
        assert args[0] == "monitoring.coreos.com"
        assert args[1] == "v1"
        assert args[2] == "monitoring"
        assert args[3] == "servicemonitors"

    def test_podmonitor_applied_with_podmonitors_plural(self, handler_module, tmp_path):
        (tmp_path / "post-helm-podmonitors.yaml").write_text(
            yaml.dump(
                {
                    "apiVersion": "monitoring.coreos.com/v1",
                    "kind": "PodMonitor",
                    "metadata": {"name": "gco-health-monitor", "namespace": "monitoring"},
                    "spec": {"podMetricsEndpoints": [{"port": "http"}]},
                }
            )
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_client.CoreV1Api.return_value = MagicMock()
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_custom = MagicMock()
            mock_client.CustomObjectsApi.return_value = mock_custom

            result = handler_module.apply_manifests(
                "c", "us-east-1", str(tmp_path), {}, post_helm=True
            )

        assert result["AppliedCount"] == 1
        args = mock_custom.create_namespaced_custom_object.call_args.args
        assert args[3] == "podmonitors"

    def test_servicemonitor_patched_on_conflict(self, handler_module, tmp_path):
        """A 409 on create falls back to patch (idempotent re-apply)."""
        from kubernetes.client.rest import ApiException

        (tmp_path / "post-helm-servicemonitors.yaml").write_text(
            yaml.dump(
                {
                    "apiVersion": "monitoring.coreos.com/v1",
                    "kind": "ServiceMonitor",
                    "metadata": {"name": "gco-kueue", "namespace": "monitoring"},
                    "spec": {"endpoints": [{"port": "metrics"}]},
                }
            )
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_client.CoreV1Api.return_value = MagicMock()
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_custom = MagicMock()
            mock_custom.create_namespaced_custom_object.side_effect = ApiException(status=409)
            mock_client.CustomObjectsApi.return_value = mock_custom

            result = handler_module.apply_manifests(
                "c", "us-east-1", str(tmp_path), {}, post_helm=True
            )

        assert result["AppliedCount"] == 1
        assert result["FailedCount"] == 0
        mock_custom.patch_namespaced_custom_object.assert_called_once()
        patch_args = mock_custom.patch_namespaced_custom_object.call_args.args
        assert patch_args[3] == "servicemonitors"
        assert patch_args[4] == "gco-kueue"


class TestCronJobApply:
    """batch/v1 CronJob is applied via BatchV1Api.

    Regression guard mirroring the ServiceMonitor/PodMonitor fix: the Grafana
    admin-password rotation CronJob (observability post-Helm pass) had no
    dedicated apply branch, so it fell through to the "unsupported kind" skip
    and was never created — its RBAC applied but the rotation CronJob did not.
    Caught in live us-east-1 verification.
    """

    def test_cronjob_applied_via_batch_v1(self, handler_module, tmp_path):
        (tmp_path / "post-helm-grafana-credential-rotation.yaml").write_text(
            yaml.dump(
                {
                    "apiVersion": "batch/v1",
                    "kind": "CronJob",
                    "metadata": {
                        "name": "gco-grafana-admin-password-rotation",
                        "namespace": "monitoring",
                    },
                    "spec": {"schedule": "0 4 1 * *"},
                }
            )
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_client.CoreV1Api.return_value = MagicMock()
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()
            mock_batch = MagicMock()
            mock_client.BatchV1Api.return_value = mock_batch

            result = handler_module.apply_manifests(
                "c", "us-east-1", str(tmp_path), {}, post_helm=True
            )

        assert result["AppliedCount"] == 1
        assert result["FailedCount"] == 0
        assert "CronJob/gco-grafana-admin-password-rotation" not in result["Skipped"]
        mock_batch.create_namespaced_cron_job.assert_called_once()
        assert mock_batch.create_namespaced_cron_job.call_args.args[0] == "monitoring"

    def test_cronjob_patched_on_conflict(self, handler_module, tmp_path):
        """A 409 on create falls back to patch (idempotent re-apply)."""
        from kubernetes.client.rest import ApiException

        (tmp_path / "post-helm-grafana-credential-rotation.yaml").write_text(
            yaml.dump(
                {
                    "apiVersion": "batch/v1",
                    "kind": "CronJob",
                    "metadata": {
                        "name": "gco-grafana-admin-password-rotation",
                        "namespace": "monitoring",
                    },
                    "spec": {"schedule": "0 4 1 * *"},
                }
            )
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_client.CoreV1Api.return_value = MagicMock()
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()
            mock_batch = MagicMock()
            mock_batch.create_namespaced_cron_job.side_effect = ApiException(status=409)
            mock_client.BatchV1Api.return_value = mock_batch

            result = handler_module.apply_manifests(
                "c", "us-east-1", str(tmp_path), {}, post_helm=True
            )

        assert result["AppliedCount"] == 1
        assert result["FailedCount"] == 0
        mock_batch.patch_namespaced_cron_job.assert_called_once()
        patch_args = mock_batch.patch_namespaced_cron_job.call_args.args
        assert patch_args[0] == "gco-grafana-admin-password-rotation"
        assert patch_args[1] == "monitoring"


class TestPriorityClassApply:
    """scheduling.k8s.io/v1 PriorityClass is applied via SchedulingV1Api.

    The planning/dispatch lockstep test proves the branch exists; these pin
    its behavior: cluster-scoped create (no namespace argument), patch on 409
    so the mutable fields (description, labels, globalDefault) converge on
    re-apply, and a loud per-resource failure when the patch is rejected —
    an attempted change to the immutable ``value`` must never silently keep
    the old priority.
    """

    @staticmethod
    def _write_manifest(tmp_path):
        (tmp_path / "05-priority-classes.yaml").write_text(
            yaml.dump(
                {
                    "apiVersion": "scheduling.k8s.io/v1",
                    "kind": "PriorityClass",
                    "metadata": {"name": "gco-platform-critical"},
                    "value": 1000000,
                    "globalDefault": False,
                    "preemptionPolicy": "PreemptLowerPriority",
                    "description": "GCO platform services",
                }
            )
        )

    @staticmethod
    def _client_mocks(mock_client):
        mock_client.CoreV1Api.return_value = MagicMock()
        mock_client.AppsV1Api.return_value = MagicMock()
        mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
        mock_client.NetworkingV1Api.return_value = MagicMock()
        mock_client.CustomObjectsApi.return_value = MagicMock()
        scheduling = MagicMock()
        mock_client.SchedulingV1Api.return_value = scheduling
        return scheduling

    def test_priority_class_created_cluster_scoped(self, handler_module, tmp_path):
        self._write_manifest(tmp_path)
        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            scheduling = self._client_mocks(mock_client)
            result = handler_module.apply_manifests("c", "us-east-1", str(tmp_path), {})
        assert result["AppliedCount"] == 1
        assert result["FailedCount"] == 0
        scheduling.create_priority_class.assert_called_once()
        create_kwargs = scheduling.create_priority_class.call_args.kwargs
        assert create_kwargs["body"]["metadata"]["name"] == "gco-platform-critical"
        # Cluster-scoped: no namespace rides the call.
        assert "namespace" not in create_kwargs
        scheduling.patch_priority_class.assert_not_called()

    def test_priority_class_patched_on_conflict(self, handler_module, tmp_path):
        """A 409 on create falls back to patch (idempotent re-apply)."""
        from kubernetes.client.rest import ApiException

        self._write_manifest(tmp_path)
        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            scheduling = self._client_mocks(mock_client)
            scheduling.create_priority_class.side_effect = ApiException(status=409)
            result = handler_module.apply_manifests("c", "us-east-1", str(tmp_path), {})
        assert result["AppliedCount"] == 1
        assert result["FailedCount"] == 0
        scheduling.patch_priority_class.assert_called_once()
        patch_args = scheduling.patch_priority_class.call_args
        assert patch_args.args[0] == "gco-platform-critical"
        assert patch_args.kwargs["body"]["value"] == 1000000

    def test_rejected_patch_fails_loudly(self, handler_module, tmp_path):
        """An immutable-field change (422 on patch) is a per-resource failure.

        The manifest header promises a changed ``value`` fails loudly instead
        of silently keeping the old priority; the apply loop's per-resource
        isolation must record the failure, not swallow it.
        """
        from kubernetes.client.rest import ApiException

        self._write_manifest(tmp_path)
        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            scheduling = self._client_mocks(mock_client)
            scheduling.create_priority_class.side_effect = ApiException(status=409)
            scheduling.patch_priority_class.side_effect = ApiException(status=422)
            result = handler_module.apply_manifests("c", "us-east-1", str(tmp_path), {})
        assert result["FailedCount"] == 1
        assert result["AppliedCount"] == 0

    def test_non_conflict_create_error_fails_loudly(self, handler_module, tmp_path):
        """Only 409 routes to patch; any other create failure is recorded."""
        from kubernetes.client.rest import ApiException

        self._write_manifest(tmp_path)
        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            scheduling = self._client_mocks(mock_client)
            scheduling.create_priority_class.side_effect = ApiException(status=403)
            result = handler_module.apply_manifests("c", "us-east-1", str(tmp_path), {})
        assert result["FailedCount"] == 1
        scheduling.patch_priority_class.assert_not_called()


class TestPersistentVolumeHandling:
    """Tests for PV smart recreate logic."""

    def test_pv_skip_when_volume_handle_unchanged(self, handler_module, tmp_path):
        """PV with same volumeHandle is skipped (no-op)."""
        from kubernetes.client.rest import ApiException

        pv_doc = {
            "apiVersion": "v1",
            "kind": "PersistentVolume",
            "metadata": {"name": "test-pv"},
            "spec": {
                "capacity": {"storage": "1200Gi"},
                "accessModes": ["ReadWriteMany"],
                "csi": {
                    "driver": "fsx.csi.aws.com",
                    "volumeHandle": "fs-abc123",
                },
            },
        }
        (tmp_path / "20-pv.yaml").write_text(yaml.dump(pv_doc))

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_v1 = MagicMock()
            mock_client.CoreV1Api.return_value = mock_v1
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()

            # create_persistent_volume raises 409 (already exists)
            mock_v1.create_persistent_volume.side_effect = ApiException(status=409)

            # read returns existing PV with same volumeHandle
            existing_pv = MagicMock()
            existing_pv.spec.csi.volume_handle = "fs-abc123"
            mock_v1.read_persistent_volume.return_value = existing_pv

            result = handler_module.apply_manifests("test-cluster", "us-east-1", str(tmp_path), {})

        # Should succeed (skip counts as applied)
        assert result["AppliedCount"] == 1
        assert result["FailedCount"] == 0
        # Should NOT have called delete
        mock_v1.delete_persistent_volume.assert_not_called()

    def test_pv_recreate_when_volume_handle_changed(self, handler_module, tmp_path):
        """PV with different volumeHandle is deleted and recreated."""
        from kubernetes.client.rest import ApiException

        pv_doc = {
            "apiVersion": "v1",
            "kind": "PersistentVolume",
            "metadata": {"name": "test-pv"},
            "spec": {
                "capacity": {"storage": "1200Gi"},
                "accessModes": ["ReadWriteMany"],
                "csi": {
                    "driver": "fsx.csi.aws.com",
                    "volumeHandle": "fs-NEW456",
                },
            },
        }
        (tmp_path / "20-pv.yaml").write_text(yaml.dump(pv_doc))

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_v1 = MagicMock()
            mock_client.CoreV1Api.return_value = mock_v1
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()

            # First create raises 409
            # Second create (after delete) succeeds
            mock_v1.create_persistent_volume.side_effect = [
                ApiException(status=409),
                None,
            ]

            # Existing PV has OLD volumeHandle
            existing_pv = MagicMock()
            existing_pv.spec.csi.volume_handle = "fs-OLD123"
            mock_v1.read_persistent_volume.side_effect = [
                existing_pv,  # first read (check existing)
                ApiException(status=404),  # second read (wait loop — PV gone)
            ]

            result = handler_module.apply_manifests("test-cluster", "us-east-1", str(tmp_path), {})

        assert result["AppliedCount"] == 1
        assert result["FailedCount"] == 0
        # Should have removed finalizer, deleted, and recreated
        mock_v1.patch_persistent_volume.assert_called_once()
        mock_v1.delete_persistent_volume.assert_called_once_with("test-pv")
        assert mock_v1.create_persistent_volume.call_count == 2


class TestPersistentVolumeClaimHandling:
    """Tests for PVC Lost-state recovery.

    When a PV is deleted and recreated (e.g. FSx file system replaced),
    the bound PVC goes into ``Lost`` state because its binding UID no
    longer matches. The handler must detect this and delete+recreate
    the PVC so it binds to the new PV.
    """

    def test_pvc_patch_when_healthy(self, handler_module, tmp_path):
        """Existing healthy PVC is patched (normal update path)."""
        from kubernetes.client.rest import ApiException

        pvc_doc = {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {"name": "gco-fsx-storage", "namespace": "gco-jobs"},
            "spec": {
                "accessModes": ["ReadWriteMany"],
                "storageClassName": "fsx-sc",
                "resources": {"requests": {"storage": "1200Gi"}},
            },
        }
        (tmp_path / "21-pvc.yaml").write_text(yaml.dump(pvc_doc))

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_v1 = MagicMock()
            mock_client.CoreV1Api.return_value = mock_v1
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()

            # create raises 409 (already exists)
            mock_v1.create_namespaced_persistent_volume_claim.side_effect = ApiException(status=409)

            # existing PVC is Bound (healthy)
            existing_pvc = MagicMock()
            existing_pvc.status.phase = "Bound"
            mock_v1.read_namespaced_persistent_volume_claim.return_value = existing_pvc

            result = handler_module.apply_manifests("test-cluster", "us-east-1", str(tmp_path), {})

        assert result["AppliedCount"] == 1
        assert result["FailedCount"] == 0
        # Should patch, not delete
        mock_v1.patch_namespaced_persistent_volume_claim.assert_called_once()
        mock_v1.delete_namespaced_persistent_volume_claim.assert_not_called()

    def test_pvc_recreate_when_lost(self, handler_module, tmp_path):
        """Lost PVC is deleted and recreated to bind to the new PV."""
        from kubernetes.client.rest import ApiException

        pvc_doc = {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {"name": "gco-fsx-storage", "namespace": "gco-jobs"},
            "spec": {
                "accessModes": ["ReadWriteMany"],
                "storageClassName": "fsx-sc",
                "resources": {"requests": {"storage": "1200Gi"}},
            },
        }
        (tmp_path / "21-pvc.yaml").write_text(yaml.dump(pvc_doc))

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_v1 = MagicMock()
            mock_client.CoreV1Api.return_value = mock_v1
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()

            # First create raises 409 (already exists)
            # Second create (after delete) succeeds
            mock_v1.create_namespaced_persistent_volume_claim.side_effect = [
                ApiException(status=409),
                None,
            ]

            # Existing PVC is Lost
            existing_pvc = MagicMock()
            existing_pvc.status.phase = "Lost"
            mock_v1.read_namespaced_persistent_volume_claim.side_effect = [
                existing_pvc,  # first read (check status)
                ApiException(status=404),  # second read (wait loop — PVC gone)
            ]

            result = handler_module.apply_manifests("test-cluster", "us-east-1", str(tmp_path), {})

        assert result["AppliedCount"] == 1
        assert result["FailedCount"] == 0
        # Should have deleted and recreated
        mock_v1.delete_namespaced_persistent_volume_claim.assert_called_once_with(
            "gco-fsx-storage", "gco-jobs"
        )
        assert mock_v1.create_namespaced_persistent_volume_claim.call_count == 2
        # Should NOT have patched
        mock_v1.patch_namespaced_persistent_volume_claim.assert_not_called()


class TestPostHelmPassNoRestarts:
    """Tests that the post-helm pass doesn't restart deployments or verify credentials."""

    def test_post_helm_pass_returns_minimal_response(self, handler_module, tmp_path):
        """Post-helm pass doesn't include RestartedDeployments or CredentialWarnings."""
        (tmp_path / "post-helm-test.yaml").write_text(
            yaml.dump(
                {
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {"name": "test", "namespace": "default"},
                    "data": {"key": "value"},
                }
            )
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_v1 = MagicMock()
            mock_client.CoreV1Api.return_value = mock_v1
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()

            result = handler_module.apply_manifests(
                "test-cluster", "us-east-1", str(tmp_path), {}, post_helm=True
            )

        # Post-helm response should NOT have restart or credential fields
        assert "RestartedDeployments" not in result
        assert "CredentialWarnings" not in result
        assert result["AppliedCount"] == 1


class TestLambdaHandler:
    """Tests for the lambda_handler entry point."""

    def test_passes_post_helm_flag(self, handler_module):
        """lambda_handler passes PostHelm property to apply_manifests."""
        event = {
            "RequestType": "Update",
            "StackId": "arn:aws:cloudformation:us-east-1:123:stack/test/id",
            "RequestId": "req-123",
            "LogicalResourceId": "KubectlApply",
            "PhysicalResourceId": "phys-123",
            "ResponseURL": "https://example.com",
            "ResourceProperties": {
                "ClusterName": "test-cluster",
                "Region": "us-east-1",
                "PostHelm": "true",
                "ImageReplacements": {},
            },
        }

        with (
            patch.object(handler_module, "apply_manifests") as mock_apply,
            patch.object(handler_module, "send_response"),
        ):
            mock_apply.return_value = {"AppliedCount": 0, "FailedCount": 0}
            handler_module.lambda_handler(event, MagicMock())

        # Verify post_helm=True was passed
        _, kwargs = mock_apply.call_args
        assert kwargs.get("post_helm") is True or mock_apply.call_args[0][4] is True

    def test_default_post_helm_is_false(self, handler_module):
        """lambda_handler defaults PostHelm to false."""
        event = {
            "RequestType": "Create",
            "StackId": "arn:aws:cloudformation:us-east-1:123:stack/test/id",
            "RequestId": "req-123",
            "LogicalResourceId": "KubectlApply",
            "PhysicalResourceId": "phys-123",
            "ResponseURL": "https://example.com",
            "ResourceProperties": {
                "ClusterName": "test-cluster",
                "Region": "us-east-1",
                "ImageReplacements": {},
            },
        }

        with (
            patch.object(handler_module, "apply_manifests") as mock_apply,
            patch.object(handler_module, "send_response"),
        ):
            mock_apply.return_value = {
                "AppliedCount": 0,
                "FailedCount": 0,
                "SkippedCount": 0,
            }
            handler_module.lambda_handler(event, MagicMock())

        # Verify post_helm=False was passed
        _, kwargs = mock_apply.call_args
        assert kwargs.get("post_helm") is False or mock_apply.call_args[0][4] is False

    def test_failed_apply_sends_failed_cloudformation_response(self, handler_module):
        event = {
            "RequestType": "Update",
            "StackId": "arn:aws:cloudformation:us-east-1:123:stack/test/id",
            "RequestId": "req-123",
            "LogicalResourceId": "KubectlApply",
            "PhysicalResourceId": "phys-123",
            "ResponseURL": "https://example.com",
            "ResourceProperties": {
                "ClusterName": "test-cluster",
                "Region": "us-east-1",
                "ImageReplacements": {},
            },
        }
        response = {
            "AppliedCount": 2,
            "FailedCount": 1,
            "Failed": "bad.yaml:Deployment/bad",
            "PruneFailures": "None",
        }

        with (
            patch.object(handler_module, "apply_manifests", return_value=response),
            patch.object(handler_module, "send_response") as mock_send,
        ):
            handler_module.lambda_handler(event, MagicMock())

        assert mock_send.call_count == 1
        assert mock_send.call_args.args[2] == handler_module.FAILED
        assert "failed_count=1" in mock_send.call_args.args[5]


class TestAddonRolloutRestarts:
    """
    Regression guards for the post-install IRSA role-ARN race.

    When EKS managed addons (aws-efs-csi-driver, aws-fsx-csi-driver,
    amazon-cloudwatch-observability) are created, their service accounts
    and controller pods land in parallel. We then call UpdateAddon with
    a serviceAccountRoleArn, which patches the SA's role-arn annotation
    but does NOT restart the pods. The existing pods keep their
    un-mutated pod spec (no AWS_ROLE_ARN, no projected token) and fall
    back to IMDS for credentials — which EKS Auto Mode blocks. The
    visible symptom is PVCs stuck Pending forever with
    "no EC2 IMDS role found".

    These tests guard against that regression by asserting the kubectl
    Lambda explicitly rollout-restarts the affected Deployments and
    DaemonSets at the end of the main apply pass.
    """

    def test_restart_deployments_skips_missing_with_404(self, handler_module):
        """404 on patch is treated as "not installed" — not an error."""
        from kubernetes.client.rest import ApiException

        mock_apps_v1 = MagicMock()
        # First deployment is missing (404), second is present.
        mock_apps_v1.patch_namespaced_deployment.side_effect = [
            ApiException(status=404, reason="Not Found"),
            MagicMock(),
        ]

        with patch.object(handler_module.client, "AppsV1Api", return_value=mock_apps_v1):
            result = handler_module.restart_deployments(
                "kube-system", ["fsx-csi-controller", "efs-csi-controller"]
            )

        # The 404 is skipped, not counted as a failure. Only the
        # successfully-patched deployment shows up in `restarted`.
        assert result["restarted"] == ["efs-csi-controller"]
        assert result["failed"] == []

    def test_restart_deployments_records_non_404_errors(self, handler_module):
        """Non-404 errors (403, 500, etc.) are still treated as failures."""
        from kubernetes.client.rest import ApiException

        mock_apps_v1 = MagicMock()
        mock_apps_v1.patch_namespaced_deployment.side_effect = ApiException(
            status=403, reason="Forbidden"
        )

        with patch.object(handler_module.client, "AppsV1Api", return_value=mock_apps_v1):
            result = handler_module.restart_deployments("kube-system", ["efs-csi-controller"])

        assert result["restarted"] == []
        assert result["failed"] == ["efs-csi-controller"]

    def test_restart_daemonsets_patches_daemonset_not_deployment(self, handler_module):
        """restart_daemonsets uses patch_namespaced_daemon_set, not _deployment."""
        mock_apps_v1 = MagicMock()

        with patch.object(handler_module.client, "AppsV1Api", return_value=mock_apps_v1):
            result = handler_module.restart_daemonsets("kube-system", ["efs-csi-node"])

        # Must call the DaemonSet API, not the Deployment API.
        mock_apps_v1.patch_namespaced_daemon_set.assert_called_once()
        mock_apps_v1.patch_namespaced_deployment.assert_not_called()
        assert result["restarted"] == ["efs-csi-node"]
        assert result["failed"] == []

    def test_restart_daemonsets_skips_missing_with_404(self, handler_module):
        """FSx daemonset is missing when FSx is disabled — must not fail."""
        from kubernetes.client.rest import ApiException

        mock_apps_v1 = MagicMock()
        mock_apps_v1.patch_namespaced_daemon_set.side_effect = ApiException(
            status=404, reason="Not Found"
        )

        with patch.object(handler_module.client, "AppsV1Api", return_value=mock_apps_v1):
            result = handler_module.restart_daemonsets("kube-system", ["fsx-csi-node"])

        assert result["restarted"] == []
        assert result["failed"] == []

    def test_restart_patches_include_kubectl_restart_annotation(self, handler_module):
        """The patch body must use the canonical `kubectl.kubernetes.io/restartedAt` annotation."""
        mock_apps_v1 = MagicMock()

        with patch.object(handler_module.client, "AppsV1Api", return_value=mock_apps_v1):
            handler_module.restart_deployments("kube-system", ["efs-csi-controller"])

        call_args = mock_apps_v1.patch_namespaced_deployment.call_args
        body = call_args.kwargs.get("body") or call_args.args[2]
        annotations = body["spec"]["template"]["metadata"]["annotations"]
        # The annotation name must match `kubectl rollout restart` exactly so
        # cluster operators can diff against their own `kubectl` output.
        assert "kubectl.kubernetes.io/restartedAt" in annotations
        # And the value must be a non-empty ISO timestamp.
        assert annotations["kubectl.kubernetes.io/restartedAt"]


class TestMainPassRestartsAddonControllers:
    """
    Assert the main (non-post-helm) apply pass restarts every addon
    controller and DaemonSet that needs to re-pick-up its IRSA role-ARN
    annotation.

    This is the production guardrail against the EFS/FSx/CloudWatch
    post-install IRSA race. If someone adds a new managed addon with a
    serviceAccountRoleArn patched post-install, they should either add
    its controller to this list or accept that it won't work on cold
    installs.
    """

    def test_main_pass_avoids_duplicate_gco_rollout_and_restarts_csi_controllers(
        self, handler_module, tmp_path
    ):
        """GCO rolls via manifest annotation; CSI controllers still restart for IRSA."""
        (tmp_path / "00-ns.yaml").write_text(
            yaml.dump({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "demo"}})
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
            patch.object(handler_module, "restart_deployments") as mock_restart_deploy,
            patch.object(handler_module, "restart_daemonsets") as mock_restart_ds,
            patch.object(
                handler_module, "_verify_workload_credentials", return_value=[]
            ) as mock_verify,
        ):
            mock_client.CoreV1Api.return_value = MagicMock()
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()
            mock_restart_deploy.return_value = {"restarted": [], "failed": []}
            mock_restart_ds.return_value = {"restarted": [], "failed": []}

            handler_module.apply_manifests(
                "test-cluster", "us-east-1", str(tmp_path), {}, post_helm=False
            )

        deploy_calls = {
            (call.args[0], tuple(call.args[1])) for call in mock_restart_deploy.call_args_list
        }
        assert not any(namespace == "gco-system" for namespace, _names in deploy_calls)
        assert ("kube-system", ("efs-csi-controller", "fsx-csi-controller")) in deploy_calls
        # The credential check is scoped to what this pass planned, so a
        # feature-gated platform Deployment that is switched off is not
        # reported as missing.
        mock_verify.assert_called_once()
        _apps_v1, planned = mock_verify.call_args.args
        assert [(item["kind"], item["name"]) for item in planned] == [("Namespace", "demo")]

    def test_main_pass_restarts_csi_and_cloudwatch_daemonsets(self, handler_module, tmp_path):
        """efs-csi-node, fsx-csi-node, and cloudwatch-agent DaemonSets are restarted."""
        (tmp_path / "00-ns.yaml").write_text(
            yaml.dump({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "demo"}})
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
            patch.object(handler_module, "restart_deployments") as mock_restart_deploy,
            patch.object(handler_module, "restart_daemonsets") as mock_restart_ds,
            patch.object(handler_module, "_verify_workload_credentials", return_value=[]),
        ):
            mock_client.CoreV1Api.return_value = MagicMock()
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()
            mock_restart_deploy.return_value = {"restarted": [], "failed": []}
            mock_restart_ds.return_value = {"restarted": [], "failed": []}

            handler_module.apply_manifests(
                "test-cluster", "us-east-1", str(tmp_path), {}, post_helm=False
            )

        ds_calls = {(call.args[0], tuple(call.args[1])) for call in mock_restart_ds.call_args_list}
        assert ("kube-system", ("efs-csi-node", "fsx-csi-node")) in ds_calls
        assert ("amazon-cloudwatch", ("cloudwatch-agent",)) in ds_calls

    def test_post_helm_pass_does_not_restart_addon_controllers(self, handler_module, tmp_path):
        """Post-helm pass is a pure apply — no restarts should fire."""
        (tmp_path / "post-helm-test.yaml").write_text(
            yaml.dump(
                {
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {"name": "t", "namespace": "default"},
                }
            )
        )

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
            patch.object(handler_module, "restart_deployments") as mock_restart_deploy,
            patch.object(handler_module, "restart_daemonsets") as mock_restart_ds,
        ):
            mock_client.CoreV1Api.return_value = MagicMock()
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()

            result = handler_module.apply_manifests(
                "test-cluster", "us-east-1", str(tmp_path), {}, post_helm=True
            )

        # Post-helm pass exits early, before any restart happens.
        mock_restart_deploy.assert_not_called()
        mock_restart_ds.assert_not_called()
        # And the response is the minimal shape without restart metadata.
        assert "RestartedDeployments" not in result


class TestHandleTask:
    """Tests for the Step Functions task entrypoint (Action-dispatched).

    The convergence state machine invokes the handler with an ``Action`` key
    (no CloudFormation ``RequestType``) for both the base and post-Helm apply
    passes. Unlike the custom-resource path — which reports SUCCESS even when
    individual manifests fail — the task path RAISES on any manifest failure so
    the state machine's Retry/Catch can react (the base pass fails the
    execution; the post-Helm pass is caught and the pipeline continues).
    """

    def test_action_event_dispatches_to_apply_and_returns_result(self, handler_module):
        """An ``Action`` event applies manifests and returns the result dict
        directly (no send_response / CloudFormation round-trip)."""
        event = {
            "Action": "apply_manifests",
            "ClusterName": "test-cluster",
            "Region": "us-east-1",
            "ImageReplacements": {"{{X}}": "y"},
            "PostHelm": "false",
        }
        with (
            patch.object(handler_module, "apply_manifests") as mock_apply,
            patch.object(handler_module, "send_response") as mock_send,
        ):
            mock_apply.return_value = {"AppliedCount": 3, "FailedCount": 0}
            result = handler_module.lambda_handler(event, MagicMock())

        assert result == {"AppliedCount": 3, "FailedCount": 0}
        # ImageReplacements forwarded; PostHelm "false" parsed to False.
        assert mock_apply.call_args[0][3] == {"{{X}}": "y"}
        assert mock_apply.call_args[0][4] is False
        # The task path never posts a CloudFormation response.
        mock_send.assert_not_called()

    def test_post_helm_true_string_parsed(self, handler_module):
        """``PostHelm`` arrives as the string "true" from the state machine."""
        event = {
            "Action": "apply_manifests",
            "ClusterName": "c",
            "Region": "us-east-1",
            "PostHelm": "true",
        }
        with patch.object(handler_module, "apply_manifests") as mock_apply:
            mock_apply.return_value = {"AppliedCount": 1, "FailedCount": 0}
            handler_module.handle_task(event)
        assert mock_apply.call_args[0][4] is True

    def test_raises_when_any_manifest_failed(self, handler_module):
        """A non-zero FailedCount must raise so the state machine can retry/catch."""
        event = {
            "Action": "apply_manifests",
            "ClusterName": "c",
            "Region": "us-east-1",
            "PostHelm": "false",
        }
        with patch.object(handler_module, "apply_manifests") as mock_apply:
            mock_apply.return_value = {
                "AppliedCount": 2,
                "FailedCount": 1,
                "Failed": "x.yaml:Foo/bar",
            }
            with pytest.raises(RuntimeError, match="kubectl apply failed"):
                handler_module.handle_task(event)

    def test_records_applied_status_on_success(self, handler_module):
        """On success the base pass records status 'applied' to SSM."""
        event = {
            "Action": "apply_manifests",
            "ClusterName": "c",
            "Region": "us-east-1",
            "PostHelm": "false",
        }
        with (
            patch.object(handler_module, "apply_manifests") as mock_apply,
            patch.object(handler_module, "_record_phase_status") as mock_status,
        ):
            mock_apply.return_value = {"AppliedCount": 5, "FailedCount": 0, "SkippedCount": 1}
            handler_module.handle_task(event)
        mock_status.assert_called_once()
        phase, status = mock_status.call_args[0][0], mock_status.call_args[0][1]
        assert phase == "base-manifests"
        assert status == "applied"

    def test_records_failed_status_before_raising(self, handler_module):
        """On failure the post-Helm pass records status 'failed' before raising."""
        event = {
            "Action": "apply_manifests",
            "ClusterName": "c",
            "Region": "us-east-1",
            "PostHelm": "true",
        }
        with (
            patch.object(handler_module, "apply_manifests") as mock_apply,
            patch.object(handler_module, "_record_phase_status") as mock_status,
        ):
            mock_apply.return_value = {"AppliedCount": 1, "FailedCount": 1, "Failed": "x"}
            with pytest.raises(RuntimeError):
                handler_module.handle_task(event)
        mock_status.assert_called_once()
        phase, status = mock_status.call_args[0][0], mock_status.call_args[0][1]
        assert phase == "post-helm-manifests"
        assert status == "failed"


class TestGatewayResourceDeletion:
    """Gateway teardown is ordered, bounded, idempotent, and task-dispatched."""

    @staticmethod
    def _not_found(handler_module):
        return handler_module.ApiException(status=404, reason="Not Found")

    def test_deletes_routes_first_and_gateway_class_last_waiting_for_absence(self, handler_module):
        custom_api = MagicMock()
        custom_api.get_namespaced_custom_object.side_effect = [
            self._not_found(handler_module) for _ in range(7)
        ]
        custom_api.get_cluster_custom_object.side_effect = self._not_found(handler_module)
        delete_options = MagicMock()

        with (
            patch.object(handler_module, "configure_k8s_client") as configure,
            patch.object(handler_module.client, "CustomObjectsApi", return_value=custom_api),
            patch.object(handler_module.client, "V1DeleteOptions", return_value=delete_options),
        ):
            result = handler_module._delete_gateway_resources("gco-us-east-1", "us-east-1")

        configure.assert_called_once_with("gco-us-east-1", "us-east-1")
        assert result == {
            "status": "deleted",
            "DeletedCount": 8,
            "Deleted": [
                "HTTPRoute/gco-system/gco-routes",
                "Gateway/gco-system/gco-gateway",
                "LoadBalancerConfiguration/gco-system/gco-gateway-load-balancer",
                "TargetGroupConfiguration/gco-system/gco-health-monitor-target-group",
                "TargetGroupConfiguration/gco-system/gco-manifest-processor-target-group",
                "TargetGroupConfiguration/gco-system/gco-inference-proxy-target-group",
                "TargetGroupConfiguration/gco-system/gco-default-target-group",
                "GatewayClass/gco-aws-alb",
            ],
        }
        expected_namespaced_calls = [
            "delete_namespaced_custom_object",
            "get_namespaced_custom_object",
        ] * 7
        assert [entry[0] for entry in custom_api.mock_calls] == [
            *expected_namespaced_calls,
            "delete_cluster_custom_object",
            "get_cluster_custom_object",
        ]
        assert custom_api.delete_namespaced_custom_object.call_args_list[0] == call(
            "gateway.networking.k8s.io",
            "v1",
            "gco-system",
            "httproutes",
            "gco-routes",
            body=delete_options,
        )
        assert custom_api.delete_cluster_custom_object.call_args == call(
            "gateway.networking.k8s.io",
            "v1",
            "gatewayclasses",
            "gco-aws-alb",
            body=delete_options,
        )

    def test_already_absent_resources_are_idempotent(self, handler_module):
        custom_api = MagicMock()
        custom_api.delete_namespaced_custom_object.side_effect = [
            self._not_found(handler_module) for _ in range(7)
        ]
        custom_api.delete_cluster_custom_object.side_effect = self._not_found(handler_module)

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch.object(handler_module.client, "CustomObjectsApi", return_value=custom_api),
            patch.object(handler_module.client, "V1DeleteOptions"),
        ):
            result = handler_module._delete_gateway_resources("cluster", "us-east-1")

        assert result["DeletedCount"] == 8
        assert all(item.endswith(":already-absent") for item in result["Deleted"])
        custom_api.get_namespaced_custom_object.assert_not_called()
        custom_api.get_cluster_custom_object.assert_not_called()

    def test_one_deadline_bounds_the_complete_resource_set(self, handler_module):
        custom_api = MagicMock()
        custom_api.get_namespaced_custom_object.return_value = {"metadata": {}}

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch.object(handler_module.client, "CustomObjectsApi", return_value=custom_api),
            patch.object(handler_module.client, "V1DeleteOptions"),
            patch.object(
                handler_module.time,
                "monotonic",
                side_effect=[100.0, 100.0 + handler_module._GATEWAY_DELETE_WAIT_SECONDS],
            ),
            patch.object(handler_module.time, "sleep") as sleep,
            pytest.raises(RuntimeError, match="complete Gateway resource set"),
        ):
            handler_module._delete_gateway_resources("cluster", "us-east-1")

        assert custom_api.delete_namespaced_custom_object.call_count == 1
        sleep.assert_not_called()

    def test_task_action_dispatches_and_records_gateway_teardown(self, handler_module):
        deleted = {"status": "deleted", "DeletedCount": 8, "Deleted": ["eight objects"]}
        with (
            patch.object(
                handler_module, "_delete_gateway_resources", return_value=deleted
            ) as delete_gateway,
            patch.object(handler_module, "_record_phase_status") as record,
        ):
            result = handler_module.handle_task(
                {
                    "Action": "delete_gateway_resources",
                    "ClusterName": "gco-us-east-1",
                    "Region": "us-east-1",
                }
            )

        assert result is deleted
        delete_gateway.assert_called_once_with("gco-us-east-1", "us-east-1")
        record.assert_called_once_with("gateway-teardown", "deleted", "deleted=8")


class TestHorizontalPodAutoscalerApply:
    """autoscaling/v2 HPAs are created and patched idempotently."""

    @staticmethod
    def _write_hpa(tmp_path):
        document = {
            "apiVersion": "autoscaling/v2",
            "kind": "HorizontalPodAutoscaler",
            "metadata": {
                "name": "inference-proxy-hpa",
                "namespace": "gco-system",
            },
            "spec": {
                "scaleTargetRef": {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "name": "inference-proxy",
                },
                "minReplicas": 3,
                "maxReplicas": 10,
            },
        }
        (tmp_path / "33-inference-proxy-hpa.yaml").write_text(yaml.safe_dump(document))
        return document

    @staticmethod
    def _apply(handler_module, tmp_path, mock_client):
        mock_client.CoreV1Api.return_value = MagicMock()
        mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
        mock_client.NetworkingV1Api.return_value = MagicMock()
        mock_client.CustomObjectsApi.return_value = MagicMock()
        restart_result = {"restarted": [], "failed": []}
        with (
            patch.object(
                handler_module,
                "restart_deployments",
                return_value=restart_result,
            ),
            patch.object(
                handler_module,
                "restart_daemonsets",
                return_value=restart_result,
            ),
            patch.object(handler_module, "_verify_workload_credentials", return_value=[]),
        ):
            return handler_module.apply_manifests(
                "test-cluster",
                "us-east-1",
                str(tmp_path),
                {},
            )

    def test_deployment_update_omits_hpa_owned_replicas(self, handler_module, tmp_path):
        """Create seeds three replicas; reconciliation leaves HPA scale untouched."""
        from kubernetes.client.rest import ApiException

        document = {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {
                "name": "inference-proxy",
                "namespace": "gco-system",
                "annotations": {"gco.aws/hpa-controls-replicas": "true"},
            },
            "spec": {
                "replicas": 3,
                "selector": {"matchLabels": {"app": "inference-proxy"}},
                "template": {
                    "metadata": {"labels": {"app": "inference-proxy"}},
                    "spec": {
                        "containers": [
                            {"name": "inference-proxy", "image": "example.invalid/proxy:test"}
                        ]
                    },
                },
            },
        }
        (tmp_path / "33-inference-proxy-deployment.yaml").write_text(yaml.safe_dump(document))

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_apps = mock_client.AppsV1Api.return_value
            mock_apps.create_namespaced_deployment.side_effect = ApiException(status=409)
            result = self._apply(handler_module, tmp_path, mock_client)

        assert result["AppliedCount"] == 1
        assert result["FailedCount"] == 0
        mock_apps.create_namespaced_deployment.assert_called_once_with(
            "gco-system",
            body=document,
        )
        patch_body = mock_apps.patch_namespaced_deployment.call_args.kwargs["body"]
        assert "replicas" not in patch_body["spec"]
        assert patch_body["spec"]["template"] == document["spec"]["template"]
        assert document["spec"]["replicas"] == 3

    @staticmethod
    def _api_platform_documents() -> tuple[dict, dict]:
        """An HPA-owned Deployment (exec probe) and its maxUnavailable PDB."""
        deployment = {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {
                "name": "health-monitor",
                "namespace": "gco-system",
                "annotations": {"gco.aws/hpa-controls-replicas": "true"},
            },
            "spec": {
                "replicas": 2,
                "selector": {"matchLabels": {"app": "health-monitor"}},
                "template": {
                    "metadata": {"labels": {"app": "health-monitor"}},
                    "spec": {
                        "containers": [
                            {
                                "name": "health-monitor",
                                "image": "example.invalid/hm:test",
                                "livenessProbe": {"exec": {"command": ["true"]}},
                            }
                        ]
                    },
                },
            },
        }
        pdb = {
            "apiVersion": "policy/v1",
            "kind": "PodDisruptionBudget",
            "metadata": {"name": "health-monitor-pdb", "namespace": "gco-system"},
            "spec": {
                "maxUnavailable": 1,
                "selector": {"matchLabels": {"app": "health-monitor"}},
            },
        }
        return deployment, pdb

    def test_invalid_strategic_merge_replaces_deployment_and_pdb(self, handler_module, tmp_path):
        """An install from before the httpGet->exec probe and minAvailable->
        maxUnavailable changes rejects the merged patch with 422; the applier
        then replaces each object with the manifest at its live resourceVersion,
        keeping the HPA's live replica count."""
        from kubernetes.client.rest import ApiException

        deployment, pdb = self._api_platform_documents()
        (tmp_path / "30-health-monitor.yaml").write_text(yaml.safe_dump_all([deployment, pdb]))

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            apps = mock_client.AppsV1Api.return_value
            apps.create_namespaced_deployment.side_effect = ApiException(status=409)
            apps.patch_namespaced_deployment.side_effect = ApiException(
                status=422, reason="Unprocessable Entity"
            )
            live_deployment = MagicMock()
            live_deployment.metadata.resource_version = "4242"
            live_deployment.spec.replicas = 5
            apps.read_namespaced_deployment.return_value = live_deployment

            policy = mock_client.PolicyV1Api.return_value
            policy.create_namespaced_pod_disruption_budget.side_effect = ApiException(status=409)
            policy.patch_namespaced_pod_disruption_budget.side_effect = ApiException(
                status=422, reason="Unprocessable Entity"
            )
            live_pdb = MagicMock()
            live_pdb.metadata.resource_version = "77"
            policy.read_namespaced_pod_disruption_budget.return_value = live_pdb

            result = self._apply(handler_module, tmp_path, mock_client)

        assert result["FailedCount"] == 0, result
        assert result["AppliedCount"] == 2

        apps.read_namespaced_deployment.assert_called_once_with("health-monitor", "gco-system")
        replaced = apps.replace_namespaced_deployment.call_args
        assert replaced.args == ("health-monitor", "gco-system")
        body = replaced.kwargs["body"]
        assert body["metadata"]["resourceVersion"] == "4242"
        assert body["spec"]["replicas"] == 5
        assert body["spec"]["template"] == deployment["spec"]["template"]
        assert "resourceVersion" not in deployment["metadata"]

        policy.read_namespaced_pod_disruption_budget.assert_called_once_with(
            "health-monitor-pdb", "gco-system"
        )
        pdb_body = policy.replace_namespaced_pod_disruption_budget.call_args.kwargs["body"]
        assert pdb_body["metadata"]["resourceVersion"] == "77"
        assert pdb_body["spec"] == pdb["spec"]

    def test_invalid_strategic_merge_replaces_statefulset_and_daemonset(
        self, handler_module, tmp_path
    ):
        """The Slurm accounting MariaDB StatefulSet moved its probes from
        ``exec`` to ``tcpSocket``; against an install carrying the old probes
        the merged patch has both handlers and the API server answers 422.
        StatefulSets and DaemonSets take the same replace-at-live-resourceVersion
        path as Deployments and PodDisruptionBudgets."""
        from kubernetes.client.rest import ApiException

        statefulset = {
            "apiVersion": "apps/v1",
            "kind": "StatefulSet",
            "metadata": {"name": "slinky-slurm-mariadb", "namespace": "gco-jobs"},
            "spec": {
                "serviceName": "slinky-slurm-mariadb",
                "replicas": 1,
                "selector": {"matchLabels": {"app": "mariadb"}},
                "template": {
                    "metadata": {"labels": {"app": "mariadb"}},
                    "spec": {
                        "containers": [
                            {
                                "name": "mariadb",
                                "image": "example.invalid/mariadb:test",
                                "readinessProbe": {"tcpSocket": {"port": "mysql"}},
                            }
                        ]
                    },
                },
            },
        }
        daemonset = {
            "apiVersion": "apps/v1",
            "kind": "DaemonSet",
            "metadata": {"name": "node-agent", "namespace": "gco-system"},
            "spec": {
                "selector": {"matchLabels": {"app": "node-agent"}},
                "template": {
                    "metadata": {"labels": {"app": "node-agent"}},
                    "spec": {
                        "containers": [
                            {
                                "name": "agent",
                                "image": "example.invalid/agent:test",
                                "livenessProbe": {"tcpSocket": {"port": 9000}},
                            }
                        ]
                    },
                },
            },
        }
        (tmp_path / "29-slurm-accounting-db.yaml").write_text(yaml.safe_dump(statefulset))
        (tmp_path / "40-node-agent.yaml").write_text(yaml.safe_dump(daemonset))

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            apps = mock_client.AppsV1Api.return_value
            apps.create_namespaced_stateful_set.side_effect = ApiException(status=409)
            apps.patch_namespaced_stateful_set.side_effect = ApiException(
                status=422, reason="Unprocessable Entity"
            )
            apps.read_namespaced_stateful_set.return_value.metadata.resource_version = "314"
            apps.create_namespaced_daemon_set.side_effect = ApiException(status=409)
            apps.patch_namespaced_daemon_set.side_effect = ApiException(
                status=422, reason="Unprocessable Entity"
            )
            apps.read_namespaced_daemon_set.return_value.metadata.resource_version = "27"

            result = self._apply(handler_module, tmp_path, mock_client)

        assert result["FailedCount"] == 0, result
        assert result["AppliedCount"] == 2

        apps.patch_namespaced_stateful_set.assert_called_once_with(
            "slinky-slurm-mariadb", "gco-jobs", body=statefulset
        )
        apps.read_namespaced_stateful_set.assert_called_once_with(
            "slinky-slurm-mariadb", "gco-jobs"
        )
        replaced = apps.replace_namespaced_stateful_set.call_args
        assert replaced.args == ("slinky-slurm-mariadb", "gco-jobs")
        body = replaced.kwargs["body"]
        assert body["metadata"]["resourceVersion"] == "314"
        assert body["spec"] == statefulset["spec"]
        assert "resourceVersion" not in statefulset["metadata"]

        apps.read_namespaced_daemon_set.assert_called_once_with("node-agent", "gco-system")
        daemonset_body = apps.replace_namespaced_daemon_set.call_args.kwargs["body"]
        assert daemonset_body["metadata"]["resourceVersion"] == "27"
        assert daemonset_body["spec"] == daemonset["spec"]

    def test_patch_or_replace_reraises_non_422_and_handles_missing_live_replicas(
        self, handler_module
    ):
        """Only an invalid merge falls back; an HPA-owned Deployment with no
        live replica count is replaced without one so the API server defaults it."""
        from kubernetes.client.rest import ApiException

        api = MagicMock()
        api.patch_namespaced_deployment.side_effect = ApiException(status=500)
        with pytest.raises(ApiException) as raised:
            handler_module._patch_or_replace(api, "namespaced_deployment", "x", "ns", {})
        assert raised.value.status == 500
        api.read_namespaced_deployment.assert_not_called()
        api.replace_namespaced_deployment.assert_not_called()

        api = MagicMock()
        api.patch_namespaced_deployment.side_effect = ApiException(status=422)
        api.read_namespaced_deployment.return_value.metadata.resource_version = "9"
        api.read_namespaced_deployment.return_value.spec.replicas = None
        handler_module._patch_or_replace(
            api,
            "namespaced_deployment",
            "x",
            "ns",
            {"spec": {"replicas": 3}},
            keep_live_replicas=True,
        )
        api.replace_namespaced_deployment.assert_called_once_with(
            "x", "ns", body={"metadata": {"resourceVersion": "9"}, "spec": {}}
        )

    def test_deployment_update_retains_replicas_without_hpa_ownership(self, handler_module):
        """Ordinary Deployment updates continue to reconcile manifest replicas."""
        document = {
            "metadata": {"annotations": {"example.invalid/owner": "operator"}},
            "spec": {"replicas": 4},
        }

        patch_body = handler_module._deployment_patch_body(document)

        assert patch_body == document
        assert patch_body is not document
        assert patch_body["spec"] is not document["spec"]
        assert patch_body["spec"]["replicas"] == 4

    def test_hpa_applied_via_autoscaling_v2(self, handler_module, tmp_path):
        """The HPA does not fall through to the unsupported-kind branch."""
        document = self._write_hpa(tmp_path)
        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_autoscaling = MagicMock()
            mock_client.AutoscalingV2Api.return_value = mock_autoscaling
            result = self._apply(handler_module, tmp_path, mock_client)

        assert result["AppliedCount"] == 1
        assert result["FailedCount"] == 0
        assert "HorizontalPodAutoscaler/inference-proxy-hpa" not in result["Skipped"]
        mock_autoscaling.create_namespaced_horizontal_pod_autoscaler.assert_called_once_with(
            "gco-system",
            body=document,
        )

    def test_hpa_patched_on_conflict(self, handler_module, tmp_path):
        """A 409 create response patches the existing HPA."""
        from kubernetes.client.rest import ApiException

        document = self._write_hpa(tmp_path)
        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_autoscaling = MagicMock()
            mock_autoscaling.create_namespaced_horizontal_pod_autoscaler.side_effect = ApiException(
                status=409
            )
            mock_client.AutoscalingV2Api.return_value = mock_autoscaling
            result = self._apply(handler_module, tmp_path, mock_client)

        assert result["AppliedCount"] == 1
        assert result["FailedCount"] == 0
        mock_autoscaling.patch_namespaced_horizontal_pod_autoscaler.assert_called_once_with(
            "inference-proxy-hpa",
            "gco-system",
            body=document,
        )


class TestInferenceProxyAutoscalingManifest:
    """Static contract for the shared streaming proxy's HPA and drain budget."""

    def test_hpa_and_deployment_are_stream_safe(self):
        manifest_path = (
            Path(__file__).parent.parent
            / "lambda"
            / "kubectl-applier-simple"
            / "manifests"
            / "33-inference-proxy.yaml"
        )
        content = (
            manifest_path.read_text()
            .replace(
                "{{INFERENCE_PROXY_IMAGE}}",
                "example.invalid/inference-proxy:test",
            )
            .replace("{{INFERENCE_PROXY_TLS_CPU_REQUEST}}", "100m")
            .replace("{{INFERENCE_PROXY_TLS_CPU_TARGET_UTILIZATION}}", "70")
            .replace("{{INFERENCE_PROXY_MIN_REPLICAS}}", "3")
            .replace("{{INFERENCE_PROXY_MAX_REPLICAS}}", "10")
        )
        documents = list(yaml.safe_load_all(content))
        deployment = next(doc for doc in documents if doc["kind"] == "Deployment")
        hpa = next(doc for doc in documents if doc["kind"] == "HorizontalPodAutoscaler")
        pdb = next(doc for doc in documents if doc["kind"] == "PodDisruptionBudget")

        # The create-time replica count is the HPA floor, rendered as an
        # integer (an unquoted token) from the same cdk.json value.
        assert deployment["spec"]["replicas"] == 3
        assert deployment["metadata"]["annotations"] == {"gco.aws/hpa-controls-replicas": "true"}
        assert hpa["apiVersion"] == "autoscaling/v2"
        assert hpa["metadata"] == {
            "name": "inference-proxy-hpa",
            "namespace": "gco-system",
            "labels": {
                "app": "inference-proxy",
                "component": "inference-data-plane",
                "project": "gco",
            },
        }
        assert hpa["spec"]["scaleTargetRef"] == {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "name": "inference-proxy",
        }
        assert hpa["spec"]["minReplicas"] == 3
        assert hpa["spec"]["maxReplicas"] == 10
        assert hpa["spec"]["metrics"] == [
            {
                "type": "ContainerResource",
                "containerResource": {
                    "name": "cpu",
                    "container": "inference-proxy",
                    "target": {"type": "Utilization", "averageUtilization": 70},
                },
            },
            {
                "type": "ContainerResource",
                "containerResource": {
                    "name": "memory",
                    "container": "inference-proxy",
                    "target": {"type": "Utilization", "averageUtilization": 80},
                },
            },
            {
                "type": "ContainerResource",
                "containerResource": {
                    "name": "cpu",
                    "container": "api-tls-proxy",
                    "target": {"type": "Utilization", "averageUtilization": 70},
                },
            },
        ]
        assert hpa["spec"]["behavior"] == {
            "scaleUp": {
                "stabilizationWindowSeconds": 0,
                "selectPolicy": "Max",
                "policies": [
                    {"type": "Percent", "value": 100, "periodSeconds": 60},
                    {"type": "Pods", "value": 4, "periodSeconds": 60},
                ],
            },
            "scaleDown": {
                "stabilizationWindowSeconds": 900,
                "selectPolicy": "Min",
                "policies": [
                    {"type": "Percent", "value": 25, "periodSeconds": 60},
                    {"type": "Pods", "value": 1, "periodSeconds": 60},
                ],
            },
        }
        pod_spec = deployment["spec"]["template"]["spec"]
        assert pod_spec["terminationGracePeriodSeconds"] == 930
        env = {item["name"]: item.get("value") for item in pod_spec["containers"][0]["env"]}
        assert env["GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS"] == "900"
        # python, not /bin/sh: the distroless service image ships no shell.
        assert pod_spec["containers"][0]["lifecycle"]["preStop"]["exec"]["command"] == [
            "python",
            "-c",
            "import time; time.sleep(10)",
        ]
        containers = {container["name"]: container for container in pod_spec["containers"]}
        assert containers["inference-proxy"]["resources"] == {
            "requests": {"cpu": "250m", "memory": "256Mi"},
            "limits": {"cpu": "1000m", "memory": "1Gi"},
        }
        assert containers["api-tls-proxy"]["resources"] == {
            "requests": {"cpu": "100m", "memory": "128Mi"},
            "limits": {"cpu": "250m", "memory": "256Mi"},
        }
        assert (
            containers["api-tls-proxy"]["lifecycle"]["preStop"]
            == containers["inference-proxy"]["lifecycle"]["preStop"]
        )
        # One disruption at a time however far the HPA has scaled the proxy;
        # minAvailable: 2 would have let 8 of 10 replicas be evicted at once.
        assert pdb["spec"] == {
            "maxUnavailable": 1,
            "selector": {"matchLabels": {"app": "inference-proxy"}},
        }

    @pytest.mark.parametrize(
        "missing_token",
        [
            "{{INFERENCE_PROXY_TLS_CPU_REQUEST}}",
            "{{INFERENCE_PROXY_TLS_CPU_TARGET_UTILIZATION}}",
            "{{INFERENCE_PROXY_MIN_REPLICAS}}",
            "{{INFERENCE_PROXY_MAX_REPLICAS}}",
        ],
    )
    def test_missing_tls_autoscaling_replacement_skips_complete_manifest(
        self, handler_module, tmp_path, missing_token
    ):
        """One unresolved required token gates every document in the file."""
        source = (
            Path(__file__).parent.parent
            / "lambda"
            / "kubectl-applier-simple"
            / "manifests"
            / "33-inference-proxy.yaml"
        ).read_text(encoding="utf-8")
        (tmp_path / "33-inference-proxy.yaml").write_text(source, encoding="utf-8")
        token_re = re.compile(r"\{\{[A-Z0-9_]+\}\}")
        replacements = dict.fromkeys(token_re.findall(source), "test-value")
        replacements["{{INFERENCE_PROXY_TLS_CPU_REQUEST}}"] = "100m"
        replacements["{{INFERENCE_PROXY_TLS_CPU_TARGET_UTILIZATION}}"] = "70"
        replacements["{{INFERENCE_PROXY_MIN_REPLICAS}}"] = "3"
        replacements["{{INFERENCE_PROXY_MAX_REPLICAS}}"] = "10"
        del replacements[missing_token]

        plan = handler_module.plan_manifests(str(tmp_path), replacements)

        assert plan["phases"]["base"] == []
        assert plan["skipped"]["base"] == ["33-inference-proxy.yaml:unreplaced-placeholders"]
        assert plan["featureGates"]["base"] == [missing_token]

    def test_gateway_target_group_deregistration_covers_stream_drain(self):
        """ALB draining lasts at least as long as Uvicorn's maximum stream drain."""
        gateway_path = (
            Path(__file__).parent.parent
            / "lambda"
            / "kubectl-applier-simple"
            / "manifests"
            / "post-helm-gateway.yaml"
        )
        documents = list(
            yaml.safe_load_all(render_gateway_health_check_defaults(gateway_path.read_text()))
        )
        target_group = next(
            document
            for document in documents
            if document and document.get("kind") == "TargetGroupConfiguration"
        )
        attributes = {
            item["key"]: item["value"]
            for item in target_group["spec"]["defaultConfiguration"]["targetGroupAttributes"]
        }
        assert attributes["deregistration_delay.timeout_seconds"] == "900"

    def test_uvicorn_runtime_honors_graceful_shutdown_budget(self):
        """The container entrypoint forwards its configured drain window to Uvicorn."""
        from gco.services import inference_api

        assert inference_api.DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS == 900
        with (
            patch.dict(
                "os.environ",
                {"GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS": "901", "PORT": "8080"},
            ),
            patch("uvicorn.run") as mock_run,
        ):
            inference_api._run_server()

        assert mock_run.call_args.kwargs["timeout_graceful_shutdown"] == 901


class TestAuthoritativeManifestPlanner:
    """The raw-manifest planner is the only source of expected inventory."""

    def test_automatically_includes_sorted_yaml_and_yml_and_partitions_phases(
        self, handler_module, tmp_path
    ):
        (tmp_path / "20-second.yml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {"name": "second"},
                }
            )
        )
        (tmp_path / "10-first.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {"name": "first", "namespace": "demo"},
                }
            )
        )
        (tmp_path / "post-helm-third.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {"name": "third", "namespace": "monitoring"},
                }
            )
        )
        (tmp_path / "ignored.txt").write_text("not a manifest")

        plan = handler_module.plan_manifests(str(tmp_path), {})

        assert [item["name"] for item in plan["phases"]["base"]] == ["first", "second"]
        assert [item["sourceFile"] for item in plan["phases"]["post-helm"]] == [
            "post-helm-third.yaml"
        ]
        assert plan["phases"]["base"][0]["namespace"] == "demo"
        assert plan["phases"]["base"][1]["namespace"] == "default"
        assert plan["skipped"]["base"] == ["post-helm-third.yaml:deferred-to-post-helm"]

    def test_excludes_complete_file_for_unresolved_upper_snake_gate(self, handler_module, tmp_path):
        (tmp_path / "10-required.yaml").write_text(
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: required\n"
        )
        (tmp_path / "20-optional.yaml").write_text(
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: optional\n"
            "data:\n  enabled: '{{OPTIONAL_FEATURE_ENABLED}}'\n"
            "  dashboard-token: '{{gpu}}'\n"
        )

        plan = handler_module.plan_manifests(str(tmp_path), {})

        assert [item["name"] for item in plan["phases"]["base"]] == ["required"]
        assert plan["featureGates"]["base"] == ["{{OPTIONAL_FEATURE_ENABLED}}"]
        assert plan["skipped"]["base"] == ["20-optional.yaml:unreplaced-placeholders"]

    def test_planner_accepts_the_real_manifest_directory_fully_enabled(self, handler_module):
        """Every kind in the shipped manifests must pass planning.

        Regression: the 2026-09 live validation deploy failed because the
        Kueue default-queue kinds were added to the apply dispatch and the
        custom-object map but not to _SUPPORTED_MANIFEST_KINDS — planning
        rejected them at deploy time, hours into a live run. Plan the real
        directory with every feature gate resolved so a kind the planner
        does not know can never reach a live cluster first.
        """
        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        replacements = _fully_enabled_replacements(manifests_dir)

        plan = handler_module.plan_manifests(str(manifests_dir), replacements)

        # Post-helm files legitimately appear in base's skip list as
        # deferred-to-post-helm; with every gate resolved, nothing may be
        # skipped for an unreplaced placeholder in either phase.
        unresolved_skips = [
            entry
            for phase in ("base", "post-helm")
            for entry in plan["skipped"][phase]
            if not entry.endswith(":deferred-to-post-helm")
        ]
        assert not unresolved_skips, (
            f"with every gate resolved, no file may be skipped: {unresolved_skips}"
        )
        planned_kinds = {
            item["kind"] for phase in ("base", "post-helm") for item in plan["phases"][phase]
        }
        assert {"ClusterQueue", "LocalQueue", "ResourceFlavor", "NetworkPolicy"} <= planned_kinds

    # ── Cross-phase ServiceAccount/token-projection invariant ────────────
    #
    # Shared synthetic fixtures: a hardened ServiceAccount (base), an RBAC
    # binding declaring it talks to the Kubernetes API (base), and a
    # post-Helm workload running as it — the exact shape of the SQS
    # queue-processor pairing whose split-release deploy caused the outage.

    @staticmethod
    def _write_hardened_sa_fixture(tmp_path, *, rbac_bound=True, project_token=False):
        (tmp_path / "01-sa.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "v1",
                    "kind": "ServiceAccount",
                    "metadata": {"name": "gco-test-sa", "namespace": "gco-system"},
                    "automountServiceAccountToken": False,
                }
            )
        )
        if rbac_bound:
            (tmp_path / "02-rbac.yaml").write_text(
                yaml.safe_dump(
                    {
                        "apiVersion": "rbac.authorization.k8s.io/v1",
                        "kind": "RoleBinding",
                        "metadata": {"name": "gco-test-binding", "namespace": "gco-system"},
                        "roleRef": {
                            "apiGroup": "rbac.authorization.k8s.io",
                            "kind": "Role",
                            "name": "gco-test-role",
                        },
                        "subjects": [{"kind": "ServiceAccount", "name": "gco-test-sa"}],
                    }
                )
            )
        pod_spec: dict = {
            "serviceAccountName": "gco-test-sa",
            "containers": [{"name": "worker", "image": "python:3.14"}],
        }
        if project_token:
            pod_spec["volumes"] = [
                {
                    "name": "kubernetes-api-token",
                    "projected": {
                        "sources": [
                            {"serviceAccountToken": {"expirationSeconds": 3600, "path": "token"}}
                        ]
                    },
                }
            ]
            pod_spec["containers"][0]["volumeMounts"] = [
                {
                    "name": "kubernetes-api-token",
                    "mountPath": "/var/run/secrets/kubernetes.io/serviceaccount",
                    "readOnly": True,
                }
            ]
        (tmp_path / "post-helm-worker.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "metadata": {"name": "worker", "namespace": "gco-system"},
                    "spec": {"template": {"spec": pod_spec}},
                }
            )
        )

    def test_real_manifests_satisfy_the_token_projection_invariant(self, handler_module):
        """The shipped manifests keep every hardened, API-bound SA projected.

        Runs the planner over the real directory with every feature gate
        resolved, so the sqs-queue-processor ScaledJob and both platform
        Deployments are actually planned and subject to the invariant.
        """
        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        plan = handler_module.plan_manifests(
            str(manifests_dir), _fully_enabled_replacements(manifests_dir)
        )
        planned_names = {
            (item["kind"], item["name"])
            for phase in ("base", "post-helm")
            for item in plan["phases"][phase]
        }
        # The pairing that caused the outage must be planned (not gated out)
        # for this test to mean anything.
        assert ("ScaledJob", "sqs-queue-processor") in planned_names
        assert ("ServiceAccount", "gco-manifest-processor-sa") in planned_names

    def test_hardened_rbac_bound_sa_without_projection_fails_planning(
        self, handler_module, tmp_path
    ):
        """The outage shape is a planning error naming both objects."""
        self._write_hardened_sa_fixture(tmp_path, rbac_bound=True, project_token=False)

        with pytest.raises(ValueError, match=re.escape("Manifest planning failed: ")) as error:
            handler_module.plan_manifests(str(tmp_path), {})

        message = str(error.value)
        assert "Deployment/gco-system/worker" in message
        assert "post-helm-worker.yaml" in message
        assert "'gco-test-sa'" in message
        assert "01-sa.yaml" in message
        assert "/var/run/secrets/kubernetes.io/serviceaccount" in message

    def test_hardened_rbac_bound_sa_with_projection_passes(self, handler_module, tmp_path):
        self._write_hardened_sa_fixture(tmp_path, rbac_bound=True, project_token=True)

        plan = handler_module.plan_manifests(str(tmp_path), {})

        assert [item["name"] for item in plan["phases"]["post-helm"]] == ["worker"]

    def test_hardened_unbound_sa_without_projection_is_exempt(self, handler_module, tmp_path):
        """No RBAC binding means the SA holds no Kubernetes API role.

        Matches the shipped inference-proxy and cost-monitor pods: automount
        is disabled, the pods hold only AWS credentials, and requiring a
        Kubernetes token projection for them would be wrong.
        """
        self._write_hardened_sa_fixture(tmp_path, rbac_bound=False, project_token=False)

        plan = handler_module.plan_manifests(str(tmp_path), {})

        assert [item["name"] for item in plan["phases"]["post-helm"]] == ["worker"]

    def test_unhardened_sa_is_exempt_even_when_rbac_bound(self, handler_module, tmp_path):
        """Automount left on (or unset) needs no projection: pods get tokens."""
        self._write_hardened_sa_fixture(tmp_path, rbac_bound=True, project_token=False)
        (tmp_path / "01-sa.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "v1",
                    "kind": "ServiceAccount",
                    "metadata": {"name": "gco-test-sa", "namespace": "gco-system"},
                }
            )
        )

        plan = handler_module.plan_manifests(str(tmp_path), {})

        assert [item["name"] for item in plan["phases"]["post-helm"]] == ["worker"]

    def test_projection_without_matching_mount_still_fails(self, handler_module, tmp_path):
        """A projected volume that no container mounts is not a credential."""
        self._write_hardened_sa_fixture(tmp_path, rbac_bound=True, project_token=True)
        worker = yaml.safe_load((tmp_path / "post-helm-worker.yaml").read_text())
        del worker["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
        (tmp_path / "post-helm-worker.yaml").write_text(yaml.safe_dump(worker))

        with pytest.raises(ValueError, match=re.escape("Manifest planning failed: ")) as error:
            handler_module.plan_manifests(str(tmp_path), {})

        assert "Deployment/gco-system/worker" in str(error.value)

    def test_cluster_role_binding_subject_requires_explicit_namespace(
        self, handler_module, tmp_path
    ):
        """ClusterRoleBinding subjects bind only via their stated namespace."""
        self._write_hardened_sa_fixture(tmp_path, rbac_bound=False, project_token=False)
        (tmp_path / "02-rbac.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "rbac.authorization.k8s.io/v1",
                    "kind": "ClusterRoleBinding",
                    "metadata": {"name": "gco-test-cluster-binding"},
                    "roleRef": {
                        "apiGroup": "rbac.authorization.k8s.io",
                        "kind": "ClusterRole",
                        "name": "gco-test-role",
                    },
                    "subjects": [
                        {
                            "kind": "ServiceAccount",
                            "name": "gco-test-sa",
                            "namespace": "gco-system",
                        }
                    ],
                }
            )
        )

        with pytest.raises(ValueError, match=re.escape("Manifest planning failed: ")) as error:
            handler_module.plan_manifests(str(tmp_path), {})

        assert "Deployment/gco-system/worker" in str(error.value)

    def test_every_supported_kind_has_an_apply_dispatch_branch(self, handler_module):
        """_SUPPORTED_MANIFEST_KINDS and the apply loop must agree exactly.

        Regression: the 2026-08-14 shakeout deploy admitted the shipped
        torch-distributed ClusterTrainingRuntime at planning time (the kind
        was in _SUPPORTED_MANIFEST_KINDS) but the apply loop had no dispatch
        branch for it, so every applier pass died on the defensive
        "Planner admitted unsupported kind" ValueError — hours into a live
        run. Extract every dispatch route from the handler source (literal
        ``kind == "X"`` branches, ``kind in ("X", "Y")`` tuples, and the
        gateway/queueing custom-object maps) and require set equality in
        both directions, so a kind added to planning without an apply
        branch (or a dead branch for an unplannable kind) fails here
        instead of mid-deploy.
        """
        source = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "handler.py"
        ).read_text(encoding="utf-8")
        dispatched = set(re.findall(r'(?:el)?if kind == "([A-Za-z0-9]+)"', source))
        for group in re.findall(r"(?:el)?if kind in \(([^)]*)\)", source):
            dispatched.update(re.findall(r'"([A-Za-z0-9]+)"', group))
        # Table-driven branches use the custom-object maps. Require each
        # map name to appear in the dispatch condition so adding a map cannot
        # leave its kinds admitted by planning but unreachable at apply time.
        for map_name in (
            "_GATEWAY_CUSTOM_OBJECTS",
            "_QUEUEING_CUSTOM_OBJECTS",
            "_CERT_MANAGER_CUSTOM_OBJECTS",
            "_ARGOCD_CUSTOM_OBJECTS",
            "_CROSSPLANE_CUSTOM_OBJECTS",
            "_TRUST_MANAGER_CUSTOM_OBJECTS",
            "_MONITORING_CUSTOM_OBJECT_PLURALS",
        ):
            assert f"kind in {map_name}" in source, (
                f"table-driven custom-object dispatch omitted {map_name}; update the apply loop"
            )
        dispatched.update(handler_module._MONITORING_CUSTOM_OBJECT_PLURALS)
        dispatched.update(handler_module._GATEWAY_CUSTOM_OBJECTS)
        dispatched.update(handler_module._QUEUEING_CUSTOM_OBJECTS)
        dispatched.update(handler_module._CERT_MANAGER_CUSTOM_OBJECTS)
        dispatched.update(handler_module._ARGOCD_CUSTOM_OBJECTS)
        dispatched.update(handler_module._CROSSPLANE_CUSTOM_OBJECTS)
        dispatched.update(handler_module._TRUST_MANAGER_CUSTOM_OBJECTS)

        supported = set(handler_module._SUPPORTED_MANIFEST_KINDS)
        assert supported - dispatched == set(), (
            "kinds admitted by planning but with no apply dispatch branch "
            f"(would die on the defensive ValueError mid-deploy): {sorted(supported - dispatched)}"
        )
        assert dispatched - supported == set(), (
            "apply branches exist for kinds planning rejects (dead code or a "
            f"missing _SUPPORTED_MANIFEST_KINDS entry): {sorted(dispatched - supported)}"
        )

    def test_rejects_duplicate_identity_across_phases(self, handler_module, tmp_path):
        manifest = yaml.safe_dump(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "duplicate", "namespace": "demo"},
            }
        )
        (tmp_path / "10-base.yaml").write_text(manifest)
        (tmp_path / "post-helm-duplicate.yaml").write_text(manifest)

        with pytest.raises(ValueError, match=r"duplicate.*first declared"):
            handler_module.plan_manifests(str(tmp_path), {})

    @pytest.mark.parametrize(
        ("content", "message"),
        [
            (
                "apiVersion: example.io/v1\nkind: Mystery\nmetadata:\n  name: mystery\n",
                "unsupported kind 'Mystery'",
            ),
            ("apiVersion: v1\nkind: ConfigMap\nmetadata: {}\n", "metadata.name"),
            ("- apiVersion: v1\n  kind: ConfigMap\n", "document must be a mapping"),
            ("apiVersion: v1\nkind: [broken\n", "invalid YAML"),
        ],
    )
    def test_rejects_unsupported_or_malformed_documents(
        self, handler_module, tmp_path, content, message
    ):
        (tmp_path / "10-invalid.yaml").write_text(content)

        with pytest.raises(ValueError, match=message):
            handler_module.plan_manifests(str(tmp_path), {})

    def test_apply_returns_exact_planned_count_and_inventory(self, handler_module, tmp_path):
        documents = [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": name, "namespace": "monitoring"},
            }
            for name in ("one", "two")
        ]
        (tmp_path / "post-helm-auto.yaml").write_text(yaml.safe_dump_all(documents))

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch("handler.client") as mock_client,
        ):
            mock_client.CoreV1Api.return_value = MagicMock()
            mock_client.AppsV1Api.return_value = MagicMock()
            mock_client.RbacAuthorizationV1Api.return_value = MagicMock()
            mock_client.NetworkingV1Api.return_value = MagicMock()
            mock_client.CustomObjectsApi.return_value = MagicMock()
            result = handler_module.apply_manifests(
                "cluster", "us-east-1", str(tmp_path), {}, post_helm=True
            )

        assert result["AppliedCount"] == result["ExpectedCount"] == 2
        assert [item["name"] for item in result["ExpectedResources"]] == ["one", "two"]
        assert all(item["phase"] == "post-helm" for item in result["ExpectedResources"])


def _validate_with_fake_dynamic(
    handler_module,
    manifests_dir,
    live_objects,
    *,
    endpoint_slice_items=None,
    deployment_token="deployment-token",
):
    """Run validation against an in-memory DynamicClient object inventory."""
    dynamic_client = MagicMock()
    discovered = {}

    def discover(*, api_version, kind):
        key = (api_version, kind)
        if key in discovered:
            return discovered[key]
        resource = MagicMock()

        def get_object(**kwargs):
            if kind == "EndpointSlice":
                return {"items": endpoint_slice_items or []}
            identity = (
                api_version,
                kind,
                kwargs.get("namespace", handler_module._CLUSTER_SCOPE),
                kwargs["name"],
            )
            if identity not in live_objects:
                raise handler_module.ApiException(status=404, reason="Not Found")
            return live_objects[identity]

        resource.get.side_effect = get_object
        discovered[key] = resource
        return resource

    dynamic_client.resources.get.side_effect = discover
    with (
        patch.object(handler_module, "configure_k8s_client"),
        patch.object(handler_module.dynamic, "DynamicClient", return_value=dynamic_client),
        patch.object(handler_module.client, "ApiClient", return_value=MagicMock()),
    ):
        result = handler_module.validate_manifests(
            "cluster",
            "us-east-1",
            str(manifests_dir),
            {},
            deployment_token,
        )
    return result, dynamic_client


class TestManifestReadinessValidation:
    """Exact DynamicClient retrieval and per-kind readiness contracts."""

    def test_all_readiness_kinds_and_service_endpoint_are_ready(self, handler_module, tmp_path):
        def document(api_version, kind, name, namespace=None, spec=None):
            metadata = {"name": name}
            if namespace:
                metadata["namespace"] = namespace
            result = {"apiVersion": api_version, "kind": kind, "metadata": metadata}
            if spec is not None:
                result["spec"] = spec
            return result

        base_documents = [
            document("apps/v1", "Deployment", "deployment", "demo", {"replicas": 2}),
            document("apps/v1", "StatefulSet", "stateful", "demo", {"replicas": 1}),
            document("apps/v1", "DaemonSet", "daemon", "demo"),
            document("batch/v1", "Job", "job", "demo"),
            document("v1", "Pod", "pod", "demo"),
            document("v1", "PersistentVolumeClaim", "claim", "demo"),
            document("v1", "PersistentVolume", "volume"),
            document(
                "apiextensions.k8s.io/v1",
                "CustomResourceDefinition",
                "widgets.example.io",
            ),
            document("apiregistration.k8s.io/v1", "APIService", "v1.example.io"),
            document("autoscaling/v2", "HorizontalPodAutoscaler", "hpa", "demo"),
            document("policy/v1", "PodDisruptionBudget", "pdb", "demo"),
            document("karpenter.sh/v1", "NodePool", "node-pool"),
            document("karpenter.k8s.aws/v1", "EC2NodeClass", "node-class"),
            document("keda.sh/v1alpha1", "ScaledJob", "scaled-job", "demo"),
            document("keda.sh/v1alpha1", "ScaledObject", "scaled-object", "demo"),
            document(
                "v1",
                "Service",
                "service",
                "demo",
                {"selector": {"app": "ready"}},
            ),
        ]
        post_document = document("v1", "ConfigMap", "post-static", "monitoring")
        (tmp_path / "10-all-ready.yaml").write_text(yaml.safe_dump_all(base_documents))
        (tmp_path / "post-helm-static.yml").write_text(yaml.safe_dump(post_document))

        cluster = handler_module._CLUSTER_SCOPE
        live_objects = {
            ("apps/v1", "Deployment", "demo", "deployment"): {
                "metadata": {"generation": 3},
                "spec": {"replicas": 2},
                "status": {
                    "observedGeneration": 3,
                    "replicas": 2,
                    "updatedReplicas": 2,
                    "readyReplicas": 2,
                    "availableReplicas": 2,
                },
            },
            ("apps/v1", "StatefulSet", "demo", "stateful"): {
                "metadata": {"generation": 2},
                "spec": {"replicas": 1},
                "status": {
                    "observedGeneration": 2,
                    "currentReplicas": 1,
                    "updatedReplicas": 1,
                    "readyReplicas": 1,
                },
            },
            ("apps/v1", "DaemonSet", "demo", "daemon"): {
                "metadata": {"generation": 1},
                "status": {
                    "observedGeneration": 1,
                    "desiredNumberScheduled": 0,
                    "currentNumberScheduled": 0,
                    "updatedNumberScheduled": 0,
                    "numberReady": 0,
                    "numberAvailable": 0,
                    "numberMisscheduled": 0,
                },
            },
            ("batch/v1", "Job", "demo", "job"): {
                "metadata": {},
                "status": {"conditions": [{"type": "Complete", "status": "True"}]},
            },
            ("v1", "Pod", "demo", "pod"): {
                "metadata": {},
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            },
            ("v1", "PersistentVolumeClaim", "demo", "claim"): {
                "metadata": {},
                "status": {"phase": "Bound"},
            },
            ("v1", "PersistentVolume", cluster, "volume"): {
                "metadata": {},
                "status": {"phase": "Available"},
            },
            (
                "apiextensions.k8s.io/v1",
                "CustomResourceDefinition",
                cluster,
                "widgets.example.io",
            ): {
                "metadata": {},
                "status": {"conditions": [{"type": "Established", "status": "True"}]},
            },
            ("apiregistration.k8s.io/v1", "APIService", cluster, "v1.example.io"): {
                "metadata": {},
                "status": {"conditions": [{"type": "Available", "status": "True"}]},
            },
            ("autoscaling/v2", "HorizontalPodAutoscaler", "demo", "hpa"): {
                "metadata": {},
                "status": {
                    "conditions": [
                        {"type": "AbleToScale", "status": "True"},
                        {"type": "ScalingActive", "status": "True"},
                    ]
                },
            },
            ("policy/v1", "PodDisruptionBudget", "demo", "pdb"): {
                "metadata": {"generation": 1},
                "status": {
                    "observedGeneration": 1,
                    "currentHealthy": 2,
                    "desiredHealthy": 2,
                },
            },
            ("karpenter.sh/v1", "NodePool", cluster, "node-pool"): {
                "metadata": {},
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            },
            ("karpenter.k8s.aws/v1", "EC2NodeClass", cluster, "node-class"): {
                "metadata": {},
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            },
            ("keda.sh/v1alpha1", "ScaledJob", "demo", "scaled-job"): {
                "metadata": {},
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            },
            ("keda.sh/v1alpha1", "ScaledObject", "demo", "scaled-object"): {
                "metadata": {},
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            },
            ("v1", "Service", "demo", "service"): {"metadata": {}},
            ("v1", "ConfigMap", "monitoring", "post-static"): {"metadata": {}},
        }
        endpoint_slices = [
            {
                "endpoints": [
                    {"conditions": {"ready": False, "terminating": False}},
                    {"conditions": {"ready": True, "terminating": False}},
                ]
            }
        ]

        result, _ = _validate_with_fake_dynamic(
            handler_module,
            tmp_path,
            live_objects,
            endpoint_slice_items=endpoint_slices,
            deployment_token="deploy-123",
        )

        assert result["DeploymentToken"] == "deploy-123"
        assert result["ExpectedCount"] == result["ValidatedCount"] == 17
        assert result["PhaseCounts"] == {
            "base": {"ExpectedCount": 16, "ValidatedCount": 16},
            "post-helm": {"ExpectedCount": 1, "ValidatedCount": 1},
        }
        assert result["ExpectedResources"] == result["ValidatedResources"]

    def test_the_issuance_fence_is_validated_by_exact_cluster_scoped_existence(
        self, handler_module, tmp_path
    ):
        """08-internal-ca-issuance.yaml's policy and binding have no rollout contract.

        The API server compiles a policy's CEL when it stores it and enforces it
        from then on, so the two exact cluster-scoped objects existing is the
        evidence; a status the type-checking controller has not written yet
        must not fail convergence.
        """
        api_version = "admissionregistration.k8s.io/v1"
        kinds = ("ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding")
        (tmp_path / "07-fence.yaml").write_text(
            yaml.safe_dump_all(
                [
                    {"apiVersion": api_version, "kind": kind, "metadata": {"name": "fence"}}
                    for kind in kinds
                ]
            )
        )
        cluster = handler_module._CLUSTER_SCOPE
        live_objects = {
            (api_version, kind, cluster, "fence"): {"metadata": {"generation": 1}} for kind in kinds
        }

        result, dynamic_client = _validate_with_fake_dynamic(handler_module, tmp_path, live_objects)

        assert result["BaseExpectedCount"] == result["BaseValidatedCount"] == 2
        assert [(item["kind"], item["namespace"]) for item in result["ValidatedResources"]] == [
            (kind, cluster) for kind in kinds
        ]
        for kind in kinds:
            resource = dynamic_client.resources.get(api_version=api_version, kind=kind)
            assert resource.get.call_args_list == [call(name="fence")]

        del live_objects[(api_version, kinds[1], cluster, "fence")]
        with pytest.raises(RuntimeError, match=r"ValidatingAdmissionPolicyBinding/<cluster>/fence"):
            _validate_with_fake_dynamic(handler_module, tmp_path, live_objects)

    def test_missing_exact_object_fails_with_identity(self, handler_module, tmp_path):
        (tmp_path / "10-required.yaml").write_text(
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: absent\n  namespace: demo\n"
        )

        with pytest.raises(RuntimeError, match=r"ConfigMap/demo/absent.*API error 404"):
            _validate_with_fake_dynamic(handler_module, tmp_path, {})

    def test_unready_controller_reports_replica_evidence(self, handler_module, tmp_path):
        (tmp_path / "10-deployment.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "metadata": {"name": "api", "namespace": "demo"},
                    "spec": {"replicas": 2},
                }
            )
        )
        live_objects = {
            ("apps/v1", "Deployment", "demo", "api"): {
                "metadata": {"generation": 4},
                "spec": {"replicas": 2},
                "status": {
                    "observedGeneration": 4,
                    "replicas": 2,
                    "updatedReplicas": 2,
                    "readyReplicas": 1,
                    "availableReplicas": 1,
                },
            }
        }

        with pytest.raises(RuntimeError, match=r"replicas not converged.*readyReplicas=1"):
            _validate_with_fake_dynamic(handler_module, tmp_path, live_objects)

    def test_selector_service_requires_ready_nonterminating_endpoint(
        self, handler_module, tmp_path
    ):
        (tmp_path / "10-service.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "v1",
                    "kind": "Service",
                    "metadata": {"name": "api", "namespace": "demo"},
                    "spec": {"selector": {"app": "api"}},
                }
            )
        )
        live_objects = {("v1", "Service", "demo", "api"): {"metadata": {}}}
        endpoint_slices = [{"endpoints": [{"conditions": {"ready": True, "terminating": True}}]}]

        with pytest.raises(RuntimeError, match="no ready, nonterminating EndpointSlice endpoint"):
            _validate_with_fake_dynamic(
                handler_module,
                tmp_path,
                live_objects,
                endpoint_slice_items=endpoint_slices,
            )

    def test_allow_empty_endpoints_annotation_accepts_an_endpointless_service(
        self, handler_module, tmp_path
    ):
        """Accelerator-backed Services are ready by existence on GPU-less clusters.

        Regression: the DCGM exporter Service selects a DaemonSet that only
        schedules onto GPU nodes, so a fresh deployment failed readiness with
        zero endpoints until the first GPU node existed.
        """
        (tmp_path / "10-service.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "v1",
                    "kind": "Service",
                    "metadata": {
                        "name": "dcgm-exporter",
                        "namespace": "kube-system",
                        "annotations": {"gco.io/allow-empty-endpoints": "true"},
                    },
                    "spec": {"selector": {"app": "dcgm-exporter"}},
                }
            )
        )
        live_objects = {("v1", "Service", "kube-system", "dcgm-exporter"): {"metadata": {}}}

        result, _ = _validate_with_fake_dynamic(
            handler_module,
            tmp_path,
            live_objects,
            endpoint_slice_items=[],
        )

        assert result["ExpectedCount"] == result["ValidatedCount"] == 1

    def test_unresolved_optional_resources_are_not_expected(self, handler_module, tmp_path):
        (tmp_path / "10-required.yaml").write_text(
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: required\n  namespace: demo\n"
        )
        (tmp_path / "20-optional.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n"
            "  name: optional\n  namespace: demo\nspec:\n"
            "  template:\n    metadata:\n      annotations:\n"
            "        enabled: '{{OPTIONAL_CONTROLLER_ENABLED}}'\n"
        )
        live_objects = {("v1", "ConfigMap", "demo", "required"): {"metadata": {}}}

        result, dynamic_client = _validate_with_fake_dynamic(handler_module, tmp_path, live_objects)

        assert result["ExpectedCount"] == result["ValidatedCount"] == 1
        assert [item["name"] for item in result["ExpectedResources"]] == ["required"]
        discovered_kinds = {
            call.kwargs["kind"] for call in dynamic_client.resources.get.call_args_list
        }
        assert "Deployment" not in discovered_kinds

    @pytest.mark.parametrize("kind", ["ClusterIssuer", "Issuer", "Certificate"])
    def test_cert_manager_resource_requires_current_ready_condition(self, handler_module, kind):
        pending = {"metadata": {"generation": 2}, "status": {"conditions": []}}
        stale = {
            "metadata": {"generation": 2},
            "status": {
                "conditions": [{"type": "Ready", "status": "True", "observedGeneration": 1}]
            },
        }
        ready = {
            "metadata": {"generation": 2},
            "status": {
                "conditions": [{"type": "Ready", "status": "True", "observedGeneration": 2}]
            },
        }

        assert handler_module._resource_readiness_failure(kind, pending) == (
            f"{kind} condition Ready is missing"
        )
        stale_failure = handler_module._resource_readiness_failure(kind, stale)
        assert stale_failure is not None
        assert "is stale" in stale_failure
        assert handler_module._resource_readiness_failure(kind, ready) is None

    def test_certificate_readiness_requires_a_nonempty_generated_secret(self, handler_module):
        dynamic_client = MagicMock()
        secret_api = MagicMock()
        dynamic_client.resources.get.return_value = secret_api
        planned = {"namespace": "gco-system"}
        certificate = {"spec": {"secretName": "api-tls"}}

        secret_api.get.return_value = {"data": {"tls.crt": "", "tls.key": "a2V5"}}
        failure = handler_module._certificate_secret_failure(
            dynamic_client,
            {},
            planned,
            certificate,
        )
        assert failure == "Certificate Secret 'api-tls' has no nonempty tls.crt"

        secret_api.get.return_value = {"data": {"tls.crt": "Y2VydA==", "tls.key": "a2V5"}}
        assert (
            handler_module._certificate_secret_failure(
                dynamic_client,
                {},
                planned,
                certificate,
            )
            is None
        )

    @pytest.mark.parametrize(
        "resource",
        [
            # Each kind reads a different counter set (Deployment:
            # availableReplicas, StatefulSet: currentReplicas, DaemonSet:
            # numberReady); the omitted-when-zero tolerance is asserted per set.
            {
                "metadata": {"generation": 1},
                "spec": {"replicas": 0},
                "status": {"observedGeneration": 1, "replicas": 0, "updatedReplicas": 0},
            },
            {
                "metadata": {"generation": 1},
                "spec": {"replicas": 0},
                "status": {"observedGeneration": 1, "currentReplicas": 0},
            },
            {
                "metadata": {"generation": 1},
                "status": {"observedGeneration": 1, "desiredNumberScheduled": 0},
            },
        ],
        ids=["deployment", "statefulset", "daemonset"],
    )
    def test_zero_desired_controllers_accept_omitted_zero_counters(
        self, handler_module, resource, request
    ):
        kind = {
            "deployment": "Deployment",
            "statefulset": "StatefulSet",
            "daemonset": "DaemonSet",
        }[request.node.callspec.id]
        assert handler_module._resource_readiness_failure(kind, resource) is None

    def test_daemonset_rejects_misscheduled_pods(self, handler_module):
        resource = {
            "metadata": {"generation": 1},
            "status": {
                "observedGeneration": 1,
                "desiredNumberScheduled": 1,
                "currentNumberScheduled": 1,
                "updatedNumberScheduled": 1,
                "numberReady": 1,
                "numberAvailable": 1,
                "numberMisscheduled": 1,
            },
        }

        failure = handler_module._resource_readiness_failure("DaemonSet", resource)

        assert failure == "pods are misscheduled (numberMisscheduled=1)"


class TestManifestValidationTaskEvidence:
    """The task action preserves deployment-token and phase-status evidence."""

    def test_records_validated_status_and_returns_deployment_token(self, handler_module):
        event = {
            "Action": "validate_manifests",
            "ClusterName": "cluster",
            "Region": "us-east-1",
            "ImageReplacements": {"{{IMAGE}}": "image"},
            "DeploymentToken": "deploy-token-456",
        }
        validation_result = {
            "DeploymentToken": "deploy-token-456",
            "ExpectedCount": 3,
            "ValidatedCount": 3,
            "PhaseCounts": {},
            "ExpectedResources": [],
            "ValidatedResources": [],
        }
        with (
            patch.object(
                handler_module,
                "validate_manifests",
                return_value=validation_result,
            ) as mock_validate,
            patch.object(handler_module, "_record_phase_status") as mock_status,
        ):
            result = handler_module.handle_task(event)

        assert result["DeploymentToken"] == "deploy-token-456"
        assert mock_validate.call_args.args[3] == {"{{IMAGE}}": "image"}
        assert mock_validate.call_args.args[4] == "deploy-token-456"
        phase, status, message = mock_status.call_args.args
        assert (phase, status) == ("manifest-validation", "validated")
        assert "deploy-token-456" in message
        assert "validated=3 expected=3" in message

    def test_records_failed_status_before_validation_error_escapes(self, handler_module):
        event = {
            "Action": "validate_manifests",
            "ClusterName": "cluster",
            "Region": "us-east-1",
            "DeploymentToken": "failed-token",
        }
        with (
            patch.object(
                handler_module,
                "validate_manifests",
                side_effect=RuntimeError("Deployment/demo/api is not ready"),
            ),
            patch.object(handler_module, "_record_phase_status") as mock_status,
            pytest.raises(RuntimeError, match="not ready"),
        ):
            handler_module.handle_task(event)

        assert mock_status.call_args.args == (
            "manifest-validation",
            "failed",
            "token=failed-token Deployment/demo/api is not ready",
        )


def _parse_manifest_documents(manifest: Path) -> list[dict]:
    """Parse a repo manifest, substituting unresolved {{PLACEHOLDER}} tokens.

    The applier replaces template variables before parsing; mirror that so
    templated manifests stay parseable for these consistency checks.
    """
    import re as _re

    text = _re.sub(r"\{\{[A-Z0-9_]+\}\}", "placeholder", manifest.read_text(encoding="utf-8"))
    return [doc for doc in yaml.safe_load_all(text) if isinstance(doc, dict)]


def _parse_manifest_documents_text(text: str) -> list[dict]:
    """Parse already-rendered manifest text (every document that is a mapping)."""
    return [doc for doc in yaml.safe_load_all(text) if isinstance(doc, dict)]


class TestGatewayCustomObjectMapConsistency:
    """The applier's GVK map must agree with the manifests it applies.

    The 2026-08 Gateway API migration moved post-helm-gateway.yaml to
    gateway.k8s.aws/v1 while _GATEWAY_CUSTOM_OBJECTS still said v1beta1 —
    nothing failed until a live deploy's kubectl apply. This pins the two
    surfaces together: every gateway-family resource in the manifests
    directory must resolve to exactly the (group, version) the applier's
    map will use to create, patch, and tear it down.
    """

    def test_manifest_gateway_api_versions_match_the_applier_map(self, handler_module) -> None:
        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        gateway_groups = {
            group for group, _v, _p, _s in handler_module._GATEWAY_CUSTOM_OBJECTS.values()
        }

        seen: list[tuple[str, str, str]] = []
        mismatches: list[str] = []
        for manifest in sorted(manifests_dir.glob("*.yaml")):
            for doc in _parse_manifest_documents(manifest):
                api_version = str(doc.get("apiVersion", ""))
                kind = str(doc.get("kind", ""))
                group, _, version = api_version.partition("/")
                if group not in gateway_groups:
                    continue
                seen.append((manifest.name, kind, api_version))
                mapped = handler_module._GATEWAY_CUSTOM_OBJECTS.get(kind)
                if mapped is None:
                    mismatches.append(
                        f"{manifest.name}: {kind} ({api_version}) has no "
                        "_GATEWAY_CUSTOM_OBJECTS entry"
                    )
                    continue
                mapped_group, mapped_version = mapped[0], mapped[1]
                if (group, version) != (mapped_group, mapped_version):
                    mismatches.append(
                        f"{manifest.name}: {kind} is {api_version} but "
                        f"_GATEWAY_CUSTOM_OBJECTS maps {mapped_group}/{mapped_version} — "
                        "the applier would create/patch/delete a different API version "
                        "than the manifest declares"
                    )

        assert seen, "expected gateway-family resources in the manifests directory"
        assert not mismatches, "\n".join(mismatches)

    def test_every_mapped_gateway_kind_appears_in_a_manifest(self, handler_module) -> None:
        # The inverse direction: a map entry nothing uses is dead weight that
        # can silently rot; force it to be pruned or exercised.
        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        used_kinds = set()
        gateway_groups = {
            group for group, _v, _p, _s in handler_module._GATEWAY_CUSTOM_OBJECTS.values()
        }
        for manifest in sorted(manifests_dir.glob("*.yaml")):
            for doc in _parse_manifest_documents(manifest):
                group = str(doc.get("apiVersion", "")).partition("/")[0]
                if group in gateway_groups:
                    used_kinds.add(str(doc.get("kind", "")))

        unused = set(handler_module._GATEWAY_CUSTOM_OBJECTS) - used_kinds
        assert not unused, f"_GATEWAY_CUSTOM_OBJECTS maps kinds no manifest uses: {sorted(unused)}"


class TestQueueingCustomObjectMapConsistency:
    """_QUEUEING_CUSTOM_OBJECTS must agree with the manifests, both directions.

    Same regression class the gateway map guards against: an applier map
    whose (group, version) drifts from the manifests fails only on a live
    deploy's apply. The Kueue default-queue topology gets the identical pin.
    """

    def test_manifest_kueue_api_versions_match_the_applier_map(self, handler_module) -> None:
        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        queueing_groups = {
            group for group, _v, _p, _s in handler_module._QUEUEING_CUSTOM_OBJECTS.values()
        }

        seen: list[tuple[str, str, str]] = []
        mismatches: list[str] = []
        for manifest in sorted(manifests_dir.glob("*.yaml")):
            for doc in _parse_manifest_documents(manifest):
                api_version = str(doc.get("apiVersion", ""))
                kind = str(doc.get("kind", ""))
                group, _, version = api_version.partition("/")
                if group not in queueing_groups:
                    continue
                seen.append((manifest.name, kind, api_version))
                mapped = handler_module._QUEUEING_CUSTOM_OBJECTS.get(kind)
                if mapped is None:
                    mismatches.append(
                        f"{manifest.name}: {kind} ({api_version}) has no "
                        "_QUEUEING_CUSTOM_OBJECTS entry"
                    )
                    continue
                if (group, version) != (mapped[0], mapped[1]):
                    mismatches.append(
                        f"{manifest.name}: {kind} is {api_version} but "
                        f"_QUEUEING_CUSTOM_OBJECTS maps {mapped[0]}/{mapped[1]}"
                    )
        assert seen, "expected kueue queue resources in the manifests directory"
        assert not mismatches, "\n".join(mismatches)

    def test_every_mapped_queueing_kind_appears_in_a_manifest(self, handler_module) -> None:
        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        queueing_groups = {
            group for group, _v, _p, _s in handler_module._QUEUEING_CUSTOM_OBJECTS.values()
        }
        used_kinds = set()
        for manifest in sorted(manifests_dir.glob("*.yaml")):
            for doc in _parse_manifest_documents(manifest):
                group = str(doc.get("apiVersion", "")).partition("/")[0]
                if group in queueing_groups:
                    used_kinds.add(str(doc.get("kind", "")))
        unused = set(handler_module._QUEUEING_CUSTOM_OBJECTS) - used_kinds
        assert not unused, f"_QUEUEING_CUSTOM_OBJECTS maps kinds no manifest uses: {sorted(unused)}"

    def test_the_two_custom_object_maps_never_overlap(self, handler_module) -> None:
        # The apply dispatch consults the gateway map first; an overlapping
        # kind would silently take the gateway (group, version) and its
        # ALB-finalizer teardown semantics.
        overlap = set(handler_module._GATEWAY_CUSTOM_OBJECTS) & set(
            handler_module._QUEUEING_CUSTOM_OBJECTS
        )
        assert not overlap, f"custom-object maps overlap on kinds: {sorted(overlap)}"

    def test_kueue_prune_inventory_matches_the_gated_manifest(self, handler_module) -> None:
        """Every object in the gated queue manifest is pruned on disable."""
        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        # Both Kueue-gated files: the default topology and the HyperPod one
        # (which carries the HyperPod gate too and sits under that key as well).
        expected = {
            (str(doc.get("apiVersion")), str(doc.get("kind")), str(doc["metadata"]["name"]))
            for filename in (
                "post-helm-kueue-default-queues.yaml",
                "post-helm-kueue-hyperpod-queue.yaml",
            )
            for doc in _parse_manifest_documents(manifests_dir / filename)
        }
        inventory = handler_module._FEATURE_RESOURCE_INVENTORY[("{{KUEUE_ENABLED}}", True)]
        pruned = {(api_version, kind, name) for api_version, kind, _ns, name in inventory}
        assert pruned == expected

    def test_regional_persistent_prune_inventory_matches_the_gated_manifest(
        self, handler_module
    ) -> None:
        """Turning the persistent bucket off deletes exactly the ConfigMap it shipped."""
        shipped = self._identities("27-storage-regional-persistent-bucket.yaml")
        assert shipped == {("v1", "ConfigMap", "gco-jobs", "gco-regional-persistent-bucket")}
        inventory = handler_module._FEATURE_RESOURCE_INVENTORY[
            ("{{REGIONAL_PERSISTENT_BUCKET}}", False)
        ]
        assert set(inventory) == shipped

    @staticmethod
    def _identities(*filenames: str) -> set[tuple[str, str, str | None, str]]:
        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        return {
            (
                str(doc["apiVersion"]),
                str(doc["kind"]),
                doc["metadata"].get("namespace"),
                str(doc["metadata"]["name"]),
            )
            for filename in filenames
            for doc in _parse_manifest_documents(manifests_dir / filename)
        }

    def test_slurm_prune_inventory_matches_the_gated_manifests(self, handler_module) -> None:
        """Every object a {{SLURM_ENABLED}} manifest applies is pruned on disable.

        The post-Helm key covers the network policies, the API's Slurm
        credential (plus the Secret the operator mints from the Token, which
        the Token does not own) and the observability objects (which carry the
        observability gate too and therefore also sit under that key); the
        base key covers the gp3 StorageClass.
        """
        inventory = handler_module._FEATURE_RESOURCE_INVENTORY
        minted_secret = ("v1", "Secret", "gco-jobs", "slinky-slurm-token-gco-api")
        client_secret = ("v1", "Secret", "gco-jobs", "slinky-slurm-client-token")
        assert set(inventory[("{{SLURM_ENABLED}}", True)]) == self._identities(
            "post-helm-slurm-network.yaml",
            "post-helm-slurm-api-access.yaml",
            "post-helm-slurm-observability.yaml",
        ) | {minted_secret, client_secret}
        post_helm = list(inventory[("{{SLURM_ENABLED}}", True)])
        role_binding = (
            "rbac.authorization.k8s.io/v1",
            "RoleBinding",
            "gco-jobs",
            "gco-manifest-processor-slurm-token",
        )
        role = (
            "rbac.authorization.k8s.io/v1",
            "Role",
            "gco-jobs",
            "gco-manifest-processor-slurm-token",
        )
        token = ("slinky.slurm.net/v1beta1", "Token", "gco-jobs", "slinky-slurm-token-gco-api")
        assert post_helm.index(role_binding) < post_helm.index(role)
        assert post_helm.index(token) < post_helm.index(minted_secret)
        assert set(inventory[("{{SLURM_ENABLED}}", False)]) == self._identities(
            "28-storage-slurm-gp3.yaml"
        )
        observability = set(inventory[("{{CLUSTER_OBSERVABILITY_ENABLED}}", True)])
        assert self._identities("post-helm-slurm-observability.yaml") <= observability

    def test_slurm_accounting_prune_inventories_match_their_manifests(self, handler_module) -> None:
        inventory = handler_module._FEATURE_RESOURCE_INVENTORY
        assert set(inventory[("{{SLURM_ACCOUNTING_DB_ENABLED}}", False)]) == self._identities(
            "29-slurm-accounting-db.yaml"
        )
        assert set(inventory[("{{SLURM_ACCOUNTING_BACKUP_ENABLED}}", True)]) == self._identities(
            "post-helm-slurm-accounting-backup.yaml"
        )

    def test_slurm_api_token_matches_the_operator_crd_and_the_client(self, handler_module) -> None:
        """The API's Token is shaped for the slurm-operator 1.2.3 CRD and the client.

        The datreeio catalog carries no slinky.slurm.net schema (the GVK is in
        validate_k8s_manifests.py's SCHEMA_UNAVAILABLE_SKIPS), so the spec keys
        are pinned here against the v1.2.3 ``tokens`` CRD: ``username`` is the
        only required field, ``jwtKeyRef`` is the current name of the signing
        key reference (``jwtHs256KeyRef`` is deprecated), and ``secretRef``
        names the Secret the operator writes. The Secret name and key must be
        the ones slurm_client reads, the signing key the chart's
        ``<release>-auth-jwt`` Secret, and the Role must grant ``get`` on
        exactly the minted Secret.
        """
        from gco import slurm_config as sc
        from gco.services import slurm_client

        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        documents = _parse_manifest_documents(manifests_dir / "post-helm-slurm-api-access.yaml")
        tokens = {doc["metadata"]["name"]: doc for doc in documents if doc["kind"] == "Token"}
        assert set(tokens) == {"slinky-slurm-token-gco-api", "slinky-slurm-token-client"}
        token = tokens["slinky-slurm-token-gco-api"]
        client = tokens["slinky-slurm-token-client"]
        assert client["spec"] == {
            **token["spec"],
            "secretRef": {"name": "slinky-slurm-client-token", "key": "auth-token"},
        }
        (role,) = [doc for doc in documents if doc["kind"] == "Role"]
        (binding,) = [doc for doc in documents if doc["kind"] == "RoleBinding"]

        assert token["apiVersion"] == "slinky.slurm.net/v1beta1"
        assert token["metadata"]["namespace"] == sc.SLURM_NAMESPACE
        assert token["metadata"]["name"] == slurm_client.SLURM_API_TOKEN_NAME
        spec = token["spec"]
        assert set(spec) <= {
            "jwtKeyRef",
            "jwtHs256KeyRef",
            "lifetime",
            "refresh",
            "secretRef",
            "username",
        }
        assert "jwtHs256KeyRef" not in spec, "deprecated in slurm-operator 1.2.x"
        assert spec["username"] == slurm_client.SLURM_API_USER
        assert spec["refresh"] is True
        assert spec["jwtKeyRef"] == {
            "name": f"{sc.SLURM_CLUSTER_CHART_NAME}-auth-jwt",
            "key": "jwt.key",
        }
        assert spec["secretRef"] == {
            "name": slurm_client.SLURM_API_TOKEN_SECRET,
            "key": slurm_client.SLURM_API_TOKEN_KEY,
        }
        # A token that outlives the client's re-read window by a wide margin,
        # so a refresh at 80% of the lifetime always lands before a re-read.
        assert spec["lifetime"] == "1h"
        assert slurm_client.TOKEN_REFRESH_SECONDS < 0.8 * 3600

        assert role["rules"] == [
            {
                "apiGroups": [""],
                "resources": ["secrets"],
                "resourceNames": [slurm_client.SLURM_API_TOKEN_SECRET],
                "verbs": ["get"],
            }
        ]
        assert binding["roleRef"]["name"] == role["metadata"]["name"]
        assert binding["subjects"] == [
            {
                "kind": "ServiceAccount",
                "name": "gco-manifest-processor-sa",
                "namespace": "gco-system",
            }
        ]

    def test_slurm_gated_manifests_carry_only_registered_tokens(self, handler_module) -> None:
        """Each Slurm manifest resolves with the regional stack's replacements."""
        from gco import slurm_config as sc

        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        config = sc.validate_slurm_config({"enabled": True})
        replacements = {
            "{{SLURM_ENABLED}}": "true",
            "{{CLUSTER_OBSERVABILITY_ENABLED}}": "true",
            "{{REGIONAL_SHARED_BUCKET}}": "bucket",
            "{{REGIONAL_SHARED_BUCKET_REGION}}": "us-east-1",
            **sc.compute_slurm_replacements(config, enabled=True),
        }
        for filename in (
            "28-storage-slurm-gp3.yaml",
            "post-helm-slurm-network.yaml",
            "post-helm-slurm-api-access.yaml",
            "post-helm-slurm-observability.yaml",
            "29-slurm-accounting-db.yaml",
            "post-helm-slurm-accounting-backup.yaml",
        ):
            text = (manifests_dir / filename).read_text(encoding="utf-8")
            for token, value in replacements.items():
                text = text.replace(token, value)
            assert not handler_module._UNRESOLVED_PLACEHOLDER_RE.findall(text), filename

    def test_hyperpod_prune_inventory_matches_the_gated_manifests(self, handler_module) -> None:
        """Every object a {{HYPERPOD_ENABLED}} manifest applies is pruned on disable.

        The base key covers the aws-hyperpod namespace, the three identities'
        RBAC and the three health-monitoring agent DaemonSets; the post-Helm key
        covers the Kueue topology, which also carries the Kueue gate.
        """
        inventory = handler_module._FEATURE_RESOURCE_INVENTORY
        assert set(inventory[("{{HYPERPOD_ENABLED}}", False)]) == self._identities(
            "10-hyperpod-rbac.yaml", "51-hyperpod-health-monitoring-agent.yaml"
        )
        assert set(inventory[("{{HYPERPOD_ENABLED}}", True)]) == self._identities(
            "post-helm-kueue-hyperpod-queue.yaml"
        )
        base = list(inventory[("{{HYPERPOD_ENABLED}}", False)])
        # Workloads before their ServiceAccount, bindings before roles, the
        # fixed-name namespace last.
        kinds = [kind for _api, kind, _ns, _name in base]
        assert kinds[:3] == ["DaemonSet", "DaemonSet", "DaemonSet"]
        assert kinds[-1] == "Namespace"
        for binding_index, (_api, kind, _ns, name) in enumerate(base):
            if kind != "ClusterRoleBinding":
                continue
            role_index = next(
                index
                for index, (_a, k, _n, role_name) in enumerate(base)
                if k == "ClusterRole" and role_name.startswith(name.removesuffix("-binding"))
            )
            assert binding_index < role_index, f"{name} must be pruned before its ClusterRole"
        post_helm = list(inventory[("{{HYPERPOD_ENABLED}}", True)])
        assert [kind for _a, kind, _n, _name in post_helm] == [
            "LocalQueue",
            "ClusterQueue",
            "ResourceFlavor",
        ]

    def test_health_monitoring_agents_cover_every_hyperpod_node_once(self) -> None:
        """One agent DaemonSet per value of the accelerator label, each hardened as the header says.

        HyperPod's chart (agent 1.0.3557.0 on) runs the agent on NVIDIA nodes,
        on Neuron nodes and on every other HyperPod node, told apart by
        instance-type lists. GCO's copy selects on the ``gco.aws/accelerator``
        label each HyperPod node gets from its instance group instead, so no
        list remains: each value is selected by exactly one DaemonSet, named as
        gco/hyperpod_accelerators.py maps it, and the third DaemonSet's NotIn
        set is exactly the other two In sets, so a node without the label runs
        the non-accelerated agent rather than none. All three share the host
        network and PID namespaces for the agent's node checker and keep the
        rest locked down.
        """
        path = (
            Path(__file__).parent.parent
            / "lambda"
            / "kubectl-applier-simple"
            / "manifests"
            / "51-hyperpod-health-monitoring-agent.yaml"
        )
        daemonsets = {
            doc["metadata"]["name"]: doc for doc in yaml.safe_load_all(path.read_text("utf-8"))
        }
        assert list(daemonsets) == [
            "health-monitoring-agent",
            "health-monitoring-agent-non-nvidia",
            "health-monitoring-agent-non-accelerated",
        ]
        assert list(daemonsets) == list(AGENT_DAEMONSETS.values())

        def terms(name: str) -> dict[str, tuple[str, list[str]]]:
            spec = daemonsets[name]["spec"]["template"]["spec"]
            assert "nodeSelector" not in spec, name
            (term,) = spec["affinity"]["nodeAffinity"][
                "requiredDuringSchedulingIgnoredDuringExecution"
            ]["nodeSelectorTerms"]
            return {e["key"]: (e["operator"], e["values"]) for e in term["matchExpressions"]}

        selectors = {name: terms(name) for name in daemonsets}
        for name, selector in selectors.items():
            # The capacity provider and the accelerator label, and no
            # instance-type list.
            assert set(selector) == {"gco.aws/capacity-provider", ACCELERATOR_LABEL}, name
            assert selector["gco.aws/capacity-provider"] == ("In", ["hyperpod"]), name
        nvidia = selectors["health-monitoring-agent"][ACCELERATOR_LABEL]
        neuron = selectors["health-monitoring-agent-non-nvidia"][ACCELERATOR_LABEL]
        other = selectors["health-monitoring-agent-non-accelerated"][ACCELERATOR_LABEL]
        assert nvidia == ("In", ["nvidia"])
        assert neuron == ("In", ["neuron"])
        assert other == ("NotIn", nvidia[1] + neuron[1])

        def selects(expression: tuple[str, list[str]], value: str | None) -> bool:
            operator, values = expression
            return value in values if operator == "In" else value not in values

        # Every value of the label, and its absence, is selected exactly once.
        for value in (*ACCELERATOR_VALUES, None):
            chosen = [
                name
                for name, selector in selectors.items()
                if selects(selector[ACCELERATOR_LABEL], value)
            ]
            assert chosen == [AGENT_DAEMONSETS[value or "none"]], value

        for name, daemonset in daemonsets.items():
            pod = daemonset["spec"]["template"]["spec"]
            assert pod["hostNetwork"] is True and pod["hostPID"] is True, name
            assert pod["securityContext"]["runAsNonRoot"] is True, name
            (container,) = pod["containers"]
            assert container["image"] == "{{HYPERPOD_HMA_IMAGE}}", name
            hardening = container["securityContext"]
            assert hardening["allowPrivilegeEscalation"] is False, name
            assert hardening["readOnlyRootFilesystem"] is True, name
            assert hardening["capabilities"] == {"drop": ["ALL"]}, name
            assert "privileged" not in hardening, name

    def test_pcs_prune_inventory_matches_the_gated_manifest(self, handler_module) -> None:
        """The API's egress policy to the PCS controller is pruned when PCS is disabled."""
        inventory = handler_module._FEATURE_RESOURCE_INVENTORY
        assert set(inventory[("{{PCS_ENABLED}}", True)]) == self._identities(
            "post-helm-pcs-network.yaml"
        )
        assert ("{{PCS_ENABLED}}", False) not in inventory

    def test_pcs_observability_prune_inventory_matches_the_gated_manifest(
        self, handler_module
    ) -> None:
        """The controller scrape, dashboard and alerts go when metrics or observability go.

        The file carries both gates, so its identities sit under the metrics
        key and under the observability key (the Slurm observability pattern);
        the ScrapeConfig is deleted first, so a half-pruned state never keeps
        scraping a controller whose dashboard is gone.
        """
        inventory = handler_module._FEATURE_RESOURCE_INVENTORY
        identities = self._identities("post-helm-pcs-observability.yaml")
        assert set(inventory[("{{PCS_METRICS_ENABLED}}", True)]) == identities
        assert identities <= set(inventory[("{{CLUSTER_OBSERVABILITY_ENABLED}}", True)])
        assert inventory[("{{PCS_METRICS_ENABLED}}", True)][0][1] == "ScrapeConfig"
        assert ("{{PCS_METRICS_ENABLED}}", False) not in inventory

    def test_pcs_observability_manifest_scrapes_the_controller_by_job(self, handler_module) -> None:
        """The static-target scrape and every expression are pinned to one job label.

        Slurm's series carry no cluster label, so in a Region that also runs
        the Slinky cluster the job label is the only thing that keeps the
        two clusters' ``slurm_*`` series apart; the Slinky manifest selects
        on ``slinky-slurm-controller`` for the same reason.
        """
        import json

        from gco import pcs_config as pc

        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        raw = (manifests_dir / "post-helm-pcs-observability.yaml").read_text(encoding="utf-8")
        assert "{{PCS_METRICS_ENABLED}}" in raw and "{{CLUSTER_OBSERVABILITY_ENABLED}}" in raw
        config = pc.validate_pcs_config(
            {"enabled": True, "managed": {"metrics": {"enabled": True}}}
        )
        replacements = {
            "{{CLUSTER_OBSERVABILITY_ENABLED}}": "true",
            **pc.compute_pcs_replacements(
                config,
                enabled=True,
                slinky_enabled=True,
                cluster_id="pcs_abc",
                vpc_cidr="10.0.0.0/16",
                controller_address="10.0.1.5:6817",
            ),
        }
        text = raw
        for token, value in replacements.items():
            text = text.replace(token, value)
        assert not handler_module._UNRESOLVED_PLACEHOLDER_RE.findall(text)
        scrape, dashboard, rule = _parse_manifest_documents_text(text)

        assert scrape["kind"] == "ScrapeConfig"
        assert scrape["apiVersion"] == "monitoring.coreos.com/v1alpha1"
        assert scrape["spec"]["jobName"] == pc.PCS_METRICS_JOB == "pcs-slurm-controller"
        assert scrape["spec"]["scheme"] == "HTTP"
        assert [c["targets"] for c in scrape["spec"]["staticConfigs"]] == [["10.0.1.5:6817"]] * 4
        assert [c["labels"]["__metrics_path__"] for c in scrape["spec"]["staticConfigs"]] == [
            "/metrics/jobs",
            "/metrics/nodes",
            "/metrics/partitions",
            "/metrics/scheduler",
        ]

        selector = f'job="{pc.PCS_METRICS_JOB}"'
        panels = json.loads(dashboard["data"]["gco-pcs.json"])["panels"]
        expressions = [target["expr"] for panel in panels for target in panel["targets"]]
        assert expressions and all(selector in expr for expr in expressions)
        assert dashboard["metadata"]["labels"]["grafana_dashboard"] == "1"
        rules = rule["spec"]["groups"][0]["rules"]
        assert [r["alert"] for r in rules] == [
            "PcsSlurmControllerDown",
            "PcsSlurmNodesDown",
            "PcsSlurmQueueStalled",
        ]
        for item in rules:
            # Every selector in every expression names the job.
            assert item["expr"].count("{") == item["expr"].count(selector)

        # With metrics off the two tokens stay, so the applier skips the file.
        off = pc.compute_pcs_replacements(
            pc.validate_pcs_config({"enabled": True}),
            enabled=True,
            slinky_enabled=False,
            cluster_id="pcs_abc",
            vpc_cidr="10.0.0.0/16",
        )
        text = raw.replace("{{CLUSTER_OBSERVABILITY_ENABLED}}", "true")
        for token, value in off.items():
            text = text.replace(token, value)
        assert set(handler_module._UNRESOLVED_PLACEHOLDER_RE.findall(text)) == {
            "{{PCS_METRICS_ENABLED}}",
            "{{PCS_CONTROLLER_ADDRESS}}",
        }

    def test_slinky_observability_expressions_select_their_own_job(self, handler_module) -> None:
        """Every Slinky ``slurm_*`` expression names ``slinky-slurm-controller``.

        The PCS backend's controller (post-helm-pcs-observability.yaml) serves
        identically named series into the same Prometheus; an unscoped sum
        would mix the two clusters in the Slinky dashboard and alerts.
        """
        import json

        from gco import slurm_config as sc

        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        dashboard, rule = _parse_manifest_documents(
            manifests_dir / "post-helm-slurm-observability.yaml"
        )
        selector = f'job="{sc.SLURM_METRICS_JOB}"'
        panels = json.loads(dashboard["data"]["gco-slurm.json"])["panels"]
        slurm_expressions = [
            target["expr"]
            for panel in panels
            for target in panel["targets"]
            if "slurm_" in target["expr"]
        ]
        assert len(slurm_expressions) == 12
        assert all(expr.count("slurm_") == expr.count(selector) for expr in slurm_expressions)
        for item in rule["spec"]["groups"][0]["rules"]:
            expr = item["expr"]
            if "slurm_" in expr:
                assert expr.count("slurm_") == expr.count(selector), item["alert"]

    def test_slurm_volume_alert_watches_the_controller_and_accounting_claims(self) -> None:
        """One alert watches both gp3 claims the Slurm cluster writes to.

        Kubernetes names a StatefulSet's claims ``<template>-<statefulset>-<ordinal>``,
        so the accounting database's claim is derived from
        29-slurm-accounting-db.yaml (one replica) rather than restated. The
        controller's comes from the Slinky operator: its ``statesave`` template
        on the ``slinky-slurm-controller`` StatefulSet. The alert once matched the
        controller's claim alone, so a filling database volume never fired.
        """
        from gco import slurm_config as sc

        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        (statefulset,) = [
            doc
            for doc in _parse_manifest_documents(manifests_dir / "29-slurm-accounting-db.yaml")
            if doc["kind"] == "StatefulSet"
        ]
        assert statefulset["metadata"]["name"] == sc.SLURM_ACCOUNTING_DB_NAME
        assert statefulset["spec"]["replicas"] == 1
        (template,) = statefulset["spec"]["volumeClaimTemplates"]
        database_claim = f"{template['metadata']['name']}-{statefulset['metadata']['name']}-0"
        assert database_claim == "data-slinky-slurm-mariadb-0"
        controller_claim = f"statesave-{sc.SLURM_CONTROLLER_NAME}-0"

        _dashboard, rule = _parse_manifest_documents(
            manifests_dir / "post-helm-slurm-observability.yaml"
        )
        rules = {item["alert"]: item for item in rule["spec"]["groups"][0]["rules"]}
        assert "SlurmControllerStateVolumeFilling" not in rules
        alert = rules["SlurmVolumeFilling"]
        # Available over capacity: both series select the same claims.
        selectors = re.findall(r'persistentvolumeclaim=~"([^"]+)"', alert["expr"])
        assert len(selectors) == 2 and selectors[0] == selectors[1]
        # Prometheus anchors a regex matcher at both ends, as fullmatch does.
        claims = re.compile(selectors[0])
        assert claims.fullmatch(controller_claim)
        assert claims.fullmatch(database_claim)
        for other in (sc.SLURM_EFS_CLAIM, sc.SLURM_FSX_CLAIM):
            assert not claims.fullmatch(other)
        # The firing alert names the claim, since the two need different remedies.
        assert "{{ $labels.persistentvolumeclaim }}" in alert["annotations"]["summary"]
        description = alert["annotations"]["description"]
        assert database_claim in description
        # Neither key grows an existing claim: the operator never patches the
        # controller StatefulSet's claim template, and the API server refuses a
        # change to the database's, so the remedy for both is the claim itself.
        assert controller_claim in description
        assert "kubectl" in description
        assert "raise helm.slurm.controller.state_storage_size" not in description

    def test_pcs_manifests_resolve_with_the_regional_stack_replacements(
        self, handler_module
    ) -> None:
        """The gated manifest and the API Deployment resolve with PCS on; the
        Deployment also resolves with PCS off (its tokens are always emitted),
        while the gated manifest is then skipped."""
        from gco import pcs_config as pc

        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        deployment = (manifests_dir / "31-manifest-processor.yaml").read_text(encoding="utf-8")
        gated = (manifests_dir / "post-helm-pcs-network.yaml").read_text(encoding="utf-8")
        for token in pc.PCS_ALWAYS_EMITTED_TOKENS:
            assert token in deployment, token
        assert "{{PCS_ENABLED}}" in gated
        assert "{{PCS_RESTAPI_CIDR}}" in gated

        config = pc.validate_pcs_config({"enabled": True})
        pcs_tokens = set(pc.PCS_MANIFEST_TOKENS)
        for enabled in (True, False):
            replacements = pc.compute_pcs_replacements(
                config,
                enabled=enabled,
                slinky_enabled=True,
                cluster_id="pcs_abc",
                vpc_cidr="10.0.0.0/16",
            )
            text = deployment
            for token, value in replacements.items():
                text = text.replace(token, value)
            leftover = set(handler_module._UNRESOLVED_PLACEHOLDER_RE.findall(text))
            assert not leftover & pcs_tokens, leftover
            rendered_gate = gated
            for token, value in replacements.items():
                rendered_gate = rendered_gate.replace(token, value)
            gate_leftover = set(handler_module._UNRESOLVED_PLACEHOLDER_RE.findall(rendered_gate))
            if enabled:
                assert not gate_leftover
                [policy] = _parse_manifest_documents_text(rendered_gate)
                assert policy["spec"]["egress"][0]["to"] == [{"ipBlock": {"cidr": "10.0.0.0/16"}}]
                assert policy["spec"]["egress"][0]["ports"] == [{"protocol": "TCP", "port": 6820}]
            else:
                assert gate_leftover == {"{{PCS_ENABLED}}", "{{PCS_RESTAPI_CIDR}}"}

    def test_pcs_identity_renders_as_valid_yaml_in_the_deployment(self, handler_module) -> None:
        """The identity JSON sits in a single-quoted scalar; quotes inside it survive."""
        import json

        from gco import pcs_config as pc

        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        text = (manifests_dir / "31-manifest-processor.yaml").read_text(encoding="utf-8")
        config = pc.validate_pcs_config(
            {"enabled": True, "identity": {"name": "hpc", "gecos": "O'Brien's HPC"}}
        )
        replacements = {
            **pc.compute_pcs_replacements(
                config,
                enabled=True,
                slinky_enabled=False,
                cluster_id="pcs_abc",
                vpc_cidr="10.0.0.0/16",
            ),
            "{{SLURM_API_ENABLED}}": "false",
        }
        for token, value in replacements.items():
            text = text.replace(token, value)
        text = handler_module._UNRESOLVED_PLACEHOLDER_RE.sub("x", text)
        [deployment] = [
            doc for doc in _parse_manifest_documents_text(text) if doc.get("kind") == "Deployment"
        ]
        [container] = [
            c
            for c in deployment["spec"]["template"]["spec"]["containers"]
            if c["name"] == "manifest-processor"
        ]
        env = {item["name"]: item.get("value") for item in container["env"]}
        assert env["GCO_SLURM_BACKENDS"] == "pcs"
        assert env["GCO_PCS_CLUSTER_ID"] == "pcs_abc"
        assert env["GCO_PCS_DEFAULT_PARTITION"] == "gco"
        assert json.loads(env["GCO_PCS_IDENTITY"]) == {
            "name": "hpc",
            "uid": 1000,
            "gid": 1000,
            "gids": [],
            "dir": "/home/hpc",
            "shell": "/bin/bash",
            "gecos": "O'Brien's HPC",
        }

    def test_vector_store_prune_inventory_matches_the_gated_manifest(self, handler_module) -> None:
        """Every ConfigMap in the gated vector-store manifest is pruned on disable.

        Namespace-inclusive comparison: the same ConfigMap name exists in
        three namespaces, so a 3-tuple check could pass with a missing or
        misplaced namespace entry.
        """
        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        gated = manifests_dir / "26-storage-vector-store.yaml"
        expected = {
            (
                str(doc.get("apiVersion")),
                str(doc.get("kind")),
                str(doc["metadata"]["namespace"]),
                str(doc["metadata"]["name"]),
            )
            for doc in _parse_manifest_documents(gated)
        }
        inventory = handler_module._FEATURE_RESOURCE_INVENTORY[
            ("{{VECTOR_STORE_TABLE_NAME}}", False)
        ]
        pruned = {(api_version, kind, str(ns), name) for api_version, kind, ns, name in inventory}
        assert pruned == expected

    def test_manifest_processor_hpa_prune_inventory_matches_the_gated_manifest(
        self, handler_module
    ) -> None:
        """Disabling manifest_processor.autoscaling removes exactly the HPA it installed.

        A leftover HPA would keep fighting the Deployment's re-asserted replica
        count once ``gco.aws/hpa-controls-replicas`` flips back to ``"false"``.
        """
        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        gated = manifests_dir / "35-manifest-processor-hpa.yaml"
        documents = _parse_manifest_documents(gated)
        assert [doc["kind"] for doc in documents] == ["HorizontalPodAutoscaler"]
        assert documents[0]["metadata"]["annotations"]["gco.aws/feature-gate"] == "placeholder"
        expected = {
            (
                str(doc.get("apiVersion")),
                str(doc.get("kind")),
                str(doc["metadata"]["namespace"]),
                str(doc["metadata"]["name"]),
            )
            for doc in documents
        }
        inventory = handler_module._FEATURE_RESOURCE_INVENTORY[("{{MP_HPA_ENABLED}}", False)]
        pruned = {(api_version, kind, str(ns), name) for api_version, kind, ns, name in inventory}
        assert pruned == expected
        # The gate token really is the one the manifest carries: a renamed
        # placeholder would leave the inventory keyed on a gate that never fires.
        assert "{{MP_HPA_ENABLED}}" in gated.read_text(encoding="utf-8")


_ARGOCD_ACCESS_MANIFEST = "post-helm-argocd-access.yaml"
_ARGOCD_GITOPS_MANIFEST = "post-helm-argocd-gitops.yaml"
_CROSSPLANE_MANIFEST = "post-helm-crossplane.yaml"
_KRO_MANIFEST = "07-kro-tenant-access.yaml"
_KRO_USER = "arn:aws:sts::123456789012:assumed-role/gco-EksCapabilityKroRole-ABC/KRO"

#: (group, Kind) as an AppProject spells the guardrails -> (group, resource) as RBAC does.
_GUARDRAIL_RESOURCES = {
    ("", "ResourceQuota"): ("", "resourcequotas"),
    ("", "LimitRange"): ("", "limitranges"),
    ("networking.k8s.io", "NetworkPolicy"): ("networking.k8s.io", "networkpolicies"),
    ("rbac.authorization.k8s.io", "Role"): ("rbac.authorization.k8s.io", "roles"),
    ("rbac.authorization.k8s.io", "RoleBinding"): ("rbac.authorization.k8s.io", "rolebindings"),
}


def _argocd_replacements(*, gitops: bool) -> dict[str, str]:
    """The replacements the regional stack renders for the Argo CD manifests."""
    from gco.argocd_config import compute_argocd_replacements, validate_argocd_config

    block: dict = {"enabled": True, "source_repos": ["https://github.com/example/*"]}
    if gitops:
        block["gitops"] = {
            "repo_url": "https://github.com/example/gco-tenants.git",
            "revision": "main",
            "path": "clusters/{region}",
            "sync_policy": "automated",
        }
    return compute_argocd_replacements(
        validate_argocd_config(block),
        enabled=True,
        region="us-east-1",
        cluster_name="gco-us-east-1",
    )


class TestPlatformAddOnManifests:
    """The self-managed Argo CD / Crossplane and the kro capability manifests.

    post-helm-argocd-access.yaml (tenant RBAC + the gco-tenants AppProject) is
    gated on ``{{ARGOCD_ENABLED}}``; post-helm-argocd-gitops.yaml (the root
    Application) on ``{{ARGOCD_GITOPS_REPO_URL}}``; post-helm-crossplane.yaml
    (the go-templating Function, Crossplane's composed-kind role and
    Crossview's read-only view) on ``{{CROSSPLANE_ENABLED}}``; and the base-pass
    07-kro-tenant-access.yaml on ``{{KRO_CAPABILITY_USERNAME}}``. The chart-
    installed CRDs make the first three POST-HELM files.
    """

    manifests_dir = Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"

    def _copy(self, tmp_path: Path, *names: str) -> Path:
        for name in names:
            (tmp_path / name).write_text(
                (self.manifests_dir / name).read_text(encoding="utf-8"), encoding="utf-8"
            )
        return tmp_path

    def _documents(self, name: str) -> list[dict]:
        return _parse_manifest_documents(self.manifests_dir / name)

    @pytest.mark.parametrize(
        ("map_name", "group", "manifests"),
        [
            (
                "_ARGOCD_CUSTOM_OBJECTS",
                "argoproj.io",
                {_ARGOCD_ACCESS_MANIFEST, _ARGOCD_GITOPS_MANIFEST},
            ),
            ("_CROSSPLANE_CUSTOM_OBJECTS", "pkg.crossplane.io", {_CROSSPLANE_MANIFEST}),
            (
                "_TRUST_MANAGER_CUSTOM_OBJECTS",
                "trust.cert-manager.io",
                {"post-helm-mlflow-tls.yaml"},
            ),
        ],
    )
    def test_manifest_api_versions_match_the_applier_map(
        self, handler_module, map_name: str, group: str, manifests: set[str]
    ) -> None:
        mapping = getattr(handler_module, map_name)
        seen: list[tuple[str, str]] = []
        for manifest in sorted(self.manifests_dir.glob("*.yaml")):
            for doc in _parse_manifest_documents(manifest):
                doc_group, _, version = str(doc.get("apiVersion", "")).partition("/")
                if doc_group != group:
                    continue
                kind = str(doc.get("kind", ""))
                seen.append((manifest.name, kind))
                mapped = mapping.get(kind)
                assert mapped is not None, f"{manifest.name}: {kind} has no {map_name} entry"
                assert (doc_group, version) == (mapped[0], mapped[1])
                scoped = kind in handler_module._CLUSTER_SCOPED_KINDS
                assert mapped[3] is scoped, f"{kind}: cluster scope disagrees with the map"
        assert {kind for _f, kind in seen} == set(mapping)
        assert {name for name, _k in seen} == manifests

    def test_the_custom_object_maps_never_overlap(self, handler_module) -> None:
        maps = (
            handler_module._GATEWAY_CUSTOM_OBJECTS,
            handler_module._QUEUEING_CUSTOM_OBJECTS,
            handler_module._CERT_MANAGER_CUSTOM_OBJECTS,
            handler_module._ARGOCD_CUSTOM_OBJECTS,
            handler_module._CROSSPLANE_CUSTOM_OBJECTS,
            handler_module._TRUST_MANAGER_CUSTOM_OBJECTS,
        )
        seen: set[str] = set()
        for mapping in maps:
            overlap = seen & set(mapping)
            assert not overlap, f"custom-object maps overlap on kinds: {sorted(overlap)}"
            seen |= set(mapping)

    def test_files_are_post_helm_and_carry_their_gates(self) -> None:
        access = (self.manifests_dir / _ARGOCD_ACCESS_MANIFEST).read_text(encoding="utf-8")
        gitops = (self.manifests_dir / _ARGOCD_GITOPS_MANIFEST).read_text(encoding="utf-8")
        crossplane = (self.manifests_dir / _CROSSPLANE_MANIFEST).read_text(encoding="utf-8")
        kro = (self.manifests_dir / _KRO_MANIFEST).read_text(encoding="utf-8")
        assert '"{{ARGOCD_ENABLED}}"' in access
        # The structural tokens sit unquoted so they land as YAML flow
        # collections, not strings.
        assert "sourceRepos: {{ARGOCD_SOURCE_REPOS}}" in access
        assert "{{ARGOCD_GITOPS" not in access
        assert '"{{ARGOCD_GITOPS_REPO_URL}}"' in gitops
        assert "syncPolicy: {{ARGOCD_GITOPS_SYNC_POLICY}}" in gitops
        assert '"{{CROSSPLANE_ENABLED}}"' in crossplane
        assert '"{{KRO_CAPABILITY_USERNAME}}"' in kro
        # The self-managed Argo CD addresses its own cluster in-cluster; the
        # hosted capability's cluster-ARN registration is gone.
        yaml_only = "\n".join(
            line for line in (access + gitops).splitlines() if not line.lstrip().startswith("#")
        )
        assert "{{EKS_CLUSTER_ARN}}" not in yaml_only
        assert "server: https://kubernetes.default.svc" in yaml_only
        # No resources-finalizer: disabling the hand-off detaches, never deletes.
        assert "finalizers" not in "\n".join(
            line for line in gitops.splitlines() if not line.lstrip().startswith("#")
        )

    @pytest.mark.parametrize(
        ("gate", "post_helm", "manifest"),
        [
            ("{{ARGOCD_ENABLED}}", True, _ARGOCD_ACCESS_MANIFEST),
            ("{{ARGOCD_GITOPS_REPO_URL}}", True, _ARGOCD_GITOPS_MANIFEST),
            ("{{CROSSPLANE_ENABLED}}", True, _CROSSPLANE_MANIFEST),
            ("{{KRO_CAPABILITY_USERNAME}}", False, _KRO_MANIFEST),
        ],
    )
    def test_prune_inventory_is_exactly_the_gated_manifest(
        self, handler_module, gate: str, post_helm: bool, manifest: str
    ) -> None:
        expected = {
            (
                str(doc["apiVersion"]),
                str(doc["kind"]),
                doc["metadata"].get("namespace"),
                str(doc["metadata"]["name"]),
            )
            for doc in self._documents(manifest)
        }
        inventory = handler_module._FEATURE_RESOURCE_INVENTORY[(gate, post_helm)]
        assert set(inventory) == expected
        kinds = [kind for _a, kind, _ns, _n in inventory]
        # Bindings go before the roles they reference.
        for binding, role in (("ClusterRoleBinding", "ClusterRole"), ("RoleBinding", "Role")):
            if binding in kinds and role in kinds:
                assert kinds.index(binding) < kinds.index(role)

    def test_everything_gates_out_when_the_add_ons_are_off(self, handler_module, tmp_path) -> None:
        names = (_ARGOCD_ACCESS_MANIFEST, _ARGOCD_GITOPS_MANIFEST, _CROSSPLANE_MANIFEST)
        plan = handler_module.plan_manifests(str(self._copy(tmp_path, *names)), {})
        assert plan["phases"] == {"base": [], "post-helm": []}
        assert set(plan["skipped"]["post-helm"]) == {
            f"{name}:unreplaced-placeholders" for name in names
        }
        gates = set(plan["featureGates"]["post-helm"])
        inventoried = {
            gate for gate in gates if (gate, True) in handler_module._FEATURE_RESOURCE_INVENTORY
        }
        assert inventoried == {
            "{{ARGOCD_ENABLED}}",
            "{{ARGOCD_GITOPS_REPO_URL}}",
            "{{CROSSPLANE_ENABLED}}",
        }

    def test_argocd_without_gitops_plans_the_fence_alone(self, handler_module, tmp_path) -> None:
        plan = handler_module.plan_manifests(
            str(self._copy(tmp_path, _ARGOCD_ACCESS_MANIFEST, _ARGOCD_GITOPS_MANIFEST)),
            _argocd_replacements(gitops=False),
        )
        planned = {
            (item["kind"], item["namespace"], item["name"]) for item in plan["phases"]["post-helm"]
        }
        assert planned == {
            ("Role", "gco-jobs", "gco-argocd-read"),
            ("RoleBinding", "gco-jobs", "gco-argocd-read"),
            ("Role", "gco-inference", "gco-argocd-read"),
            ("RoleBinding", "gco-inference", "gco-argocd-read"),
            ("Role", "gco-jobs", "gco-argocd-deploy"),
            ("RoleBinding", "gco-jobs", "gco-argocd-deploy"),
            ("Role", "gco-inference", "gco-argocd-deploy"),
            ("RoleBinding", "gco-inference", "gco-argocd-deploy"),
            ("AppProject", "argocd", "gco-tenants"),
        }
        assert plan["skipped"]["post-helm"] == [
            f"{_ARGOCD_GITOPS_MANIFEST}:unreplaced-placeholders"
        ]
        project = next(
            item["document"] for item in plan["phases"]["post-helm"] if item["kind"] == "AppProject"
        )
        spec = project["spec"]
        assert spec["sourceRepos"] == ["https://github.com/example/*"]
        assert spec["destinations"] == [
            {"server": "https://kubernetes.default.svc", "namespace": "gco-jobs"},
            {"server": "https://kubernetes.default.svc", "namespace": "gco-inference"},
        ]
        assert spec["clusterResourceWhitelist"] == []
        # The controller writes; the server only reads.
        bindings = {
            (item["name"], item["namespace"]): item["document"]["subjects"]
            for item in plan["phases"]["post-helm"]
            if item["kind"] == "RoleBinding"
        }
        controller = {
            "kind": "ServiceAccount",
            "name": "argocd-application-controller",
            "namespace": "argocd",
        }
        server = {"kind": "ServiceAccount", "name": "argocd-server", "namespace": "argocd"}
        for namespace in ("gco-jobs", "gco-inference"):
            assert bindings[("gco-argocd-deploy", namespace)] == [controller]
            assert bindings[("gco-argocd-read", namespace)] == [controller, server]

    def test_gitops_renders_the_root_application(self, handler_module, tmp_path) -> None:
        plan = handler_module.plan_manifests(
            str(self._copy(tmp_path, _ARGOCD_ACCESS_MANIFEST, _ARGOCD_GITOPS_MANIFEST)),
            _argocd_replacements(gitops=True),
        )
        assert plan["skipped"]["post-helm"] == []
        application = next(
            item for item in plan["phases"]["post-helm"] if item["kind"] == "Application"
        )
        assert (application["namespace"], application["name"]) == ("argocd", "gco-gitops-root")
        spec = application["document"]["spec"]
        assert spec["project"] == "gco-tenants"
        assert spec["source"] == {
            "repoURL": "https://github.com/example/gco-tenants.git",
            "targetRevision": "main",
            "path": "clusters/us-east-1",
        }
        assert spec["destination"] == {
            "server": "https://kubernetes.default.svc",
            "namespace": "gco-jobs",
        }
        assert spec["syncPolicy"] == {"automated": {"selfHeal": True, "prune": False}}
        assert "finalizers" not in application["document"]["metadata"]

    def test_tenant_write_grants_are_one_allow_list_that_agrees_with_the_fence(self) -> None:
        """Argo CD, kro and Crossplane write exactly the same tenant kinds, never a guardrail.

        Two layers fence what Git (Argo CD), an RGD instance (kro) or an XR
        (Crossplane) can create: the Kubernetes RBAC, and for Argo CD also the
        AppProject blacklist. None may widen a quota, open the network posture
        or grant itself permissions, so the grants carry no guardrail kind, no
        ``*`` and no privilege-escalating verb (CIS 5.1.3; checkov
        CKV_K8S_49/157/158), and the three controllers' lists never drift apart.
        """
        write_roles: dict[str, list] = {}
        for manifest, kind, name in (
            (_ARGOCD_ACCESS_MANIFEST, "Role", "gco-argocd-deploy"),
            (_KRO_MANIFEST, "Role", "gco-kro-compose"),
            (_CROSSPLANE_MANIFEST, "Role", "gco-crossplane-compose"),
        ):
            docs = [
                doc
                for doc in self._documents(manifest)
                if doc["kind"] == kind and doc["metadata"]["name"] == name
            ]
            assert sorted(doc["metadata"]["namespace"] for doc in docs) == [
                "gco-inference",
                "gco-jobs",
            ]
            assert docs[0]["rules"] == docs[1]["rules"], f"{name}: the two Roles differ"
            write_roles[name] = docs[0]["rules"]
        # No write grant is cluster-wide: every write Role is namespaced.
        for manifest in (_ARGOCD_ACCESS_MANIFEST, _KRO_MANIFEST, _CROSSPLANE_MANIFEST):
            for doc in self._documents(manifest):
                if doc["kind"] == "ClusterRole":
                    for rule in doc.get("rules", []):
                        assert set(rule["verbs"]) <= {"get", "list", "watch"}, (manifest, rule)
        reference = write_roles["gco-argocd-deploy"]
        assert all(rules == reference for rules in write_roles.values()), (
            "the tenant write grant drifted between Argo CD, kro and Crossplane"
        )
        granted: set[tuple[str, str]] = set()
        for rule in reference:
            for field in ("apiGroups", "resources", "verbs"):
                assert "*" not in rule[field], f"wildcard in {field}: {rule}"
            assert not {"bind", "escalate", "impersonate", "deletecollection"} & set(rule["verbs"])
            granted |= {(g, r) for g in rule["apiGroups"] for r in rule["resources"]}
        assert not granted & set(_GUARDRAIL_RESOURCES.values())
        assert not any(group == "rbac.authorization.k8s.io" for group, _r in granted)
        project = next(
            doc for doc in self._documents(_ARGOCD_ACCESS_MANIFEST) if doc["kind"] == "AppProject"
        )
        blacklisted = {
            (entry["group"], entry["kind"])
            for entry in project["spec"]["namespaceResourceBlacklist"]
        }
        assert blacklisted == set(_GUARDRAIL_RESOURCES), "the two fences must name the same kinds"
        # The kinds the documentation promises tenants may ship.
        assert {
            ("", "configmaps"),
            ("", "secrets"),
            ("", "services"),
            ("apps", "deployments"),
            ("batch", "jobs"),
            ("keda.sh", "scaledjobs"),
            ("trainer.kubeflow.org", "trainjobs"),
            ("ray.io", "rayclusters"),
        } <= granted

    def test_read_grants_are_read_only_and_never_cluster_wide_secrets(self) -> None:
        # Argo CD reads everything, but only inside the tenant namespaces.
        argocd_reads = [
            doc
            for doc in self._documents(_ARGOCD_ACCESS_MANIFEST)
            if doc["metadata"]["name"] == "gco-argocd-read" and doc["kind"] == "Role"
        ]
        assert sorted(doc["metadata"]["namespace"] for doc in argocd_reads) == [
            "gco-inference",
            "gco-jobs",
        ]
        assert not [
            doc
            for doc in self._documents(_ARGOCD_ACCESS_MANIFEST)
            if doc["kind"].startswith("Cluster")
        ]
        for doc in argocd_reads:
            assert doc["rules"] == [
                {"apiGroups": ["*"], "resources": ["*"], "verbs": ["get", "list", "watch"]}
            ]
        # kro, Crossplane and Crossview read cluster-wide, so never Secrets and
        # never a write.
        cluster_reads: dict[str, list] = {}
        for manifest, name in (
            (_KRO_MANIFEST, "gco-kro-read"),
            (_CROSSPLANE_MANIFEST, "gco-crossplane-read"),
            (_CROSSPLANE_MANIFEST, "gco-crossview-read"),
        ):
            role = next(
                doc
                for doc in self._documents(manifest)
                if doc["kind"] == "ClusterRole" and doc["metadata"]["name"] == name
            )
            for rule in role["rules"]:
                assert set(rule["verbs"]) == {"get", "list", "watch"}, rule
                assert "secrets" not in rule["resources"] and "*" not in rule["resources"], rule
            cluster_reads[name] = role["rules"]
        # kro and Crossplane watch exactly the kinds they may write.
        assert cluster_reads["gco-crossplane-read"] == cluster_reads["gco-kro-read"]
        write = next(
            doc
            for doc in self._documents(_KRO_MANIFEST)
            if doc["kind"] == "Role" and doc["metadata"]["name"] == "gco-kro-compose"
        )
        written = {
            (g, r) for rule in write["rules"] for g in rule["apiGroups"] for r in rule["resources"]
        }
        watched = {
            (g, r)
            for rule in cluster_reads["gco-kro-read"]
            for g in rule["apiGroups"]
            for r in rule["resources"]
        }
        assert written - watched == {("", "secrets")}

    def test_crossplane_wiring(self) -> None:
        documents = self._documents(_CROSSPLANE_MANIFEST)
        function = next(doc for doc in documents if doc["kind"] == "Function")
        assert function["metadata"]["name"] == "crossplane-contrib-function-go-templating"
        package = function["spec"]["package"]
        # Pinned by release tag and image-index digest: Crossplane re-resolves
        # a bare tag against the registry on every reconcile, and a timed-out
        # lookup left the Function unhealthy.
        assert re.fullmatch(
            r"xpkg\.crossplane\.io/crossplane-contrib/function-go-templating"
            r":v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}",
            package,
        ), package
        # Only the read role aggregates into Crossplane's cluster-wide role; the
        # write grant reaches the crossplane ServiceAccount through namespaced
        # RoleBindings in the tenant namespaces.
        aggregated = [
            doc["metadata"]["name"]
            for doc in documents
            if doc["metadata"]["labels"].get("rbac.crossplane.io/aggregate-to-crossplane") == "true"
        ]
        assert aggregated == ["gco-crossplane-read"]
        crossplane = [
            {"kind": "ServiceAccount", "name": "crossplane", "namespace": "crossplane-system"}
        ]
        compose_bindings = [
            doc
            for doc in documents
            if doc["kind"] == "RoleBinding" and doc["metadata"]["name"] == "gco-crossplane-compose"
        ]
        assert sorted(doc["metadata"]["namespace"] for doc in compose_bindings) == [
            "gco-inference",
            "gco-jobs",
        ]
        for binding in compose_bindings:
            assert binding["subjects"] == crossplane
            assert binding["roleRef"] == {
                "kind": "Role",
                "name": "gco-crossplane-compose",
                "apiGroup": "rbac.authorization.k8s.io",
            }
        bindings = {
            doc["metadata"]["name"]: doc for doc in documents if doc["kind"] == "ClusterRoleBinding"
        }
        assert set(bindings) == {"gco-crossview-crossplane-view", "gco-crossview-read"}
        crossview = [
            {"kind": "ServiceAccount", "name": "crossview", "namespace": "crossplane-system"}
        ]
        assert bindings["gco-crossview-crossplane-view"]["subjects"] == crossview
        assert bindings["gco-crossview-crossplane-view"]["roleRef"]["name"] == "crossplane-view"
        assert bindings["gco-crossview-read"]["subjects"] == crossview

    def test_kro_bindings_name_the_capability_session(self, handler_module, tmp_path) -> None:
        plan = handler_module.plan_manifests(
            str(self._copy(tmp_path, _KRO_MANIFEST)), {"{{KRO_CAPABILITY_USERNAME}}": _KRO_USER}
        )
        bindings = [
            item["document"]
            for item in plan["phases"]["base"]
            if item["kind"] in {"RoleBinding", "ClusterRoleBinding"}
        ]
        assert len(bindings) == 3
        for binding in bindings:
            assert binding["subjects"] == [
                {"kind": "User", "name": _KRO_USER, "apiGroup": "rbac.authorization.k8s.io"}
            ]

    def test_custom_kinds_apply_through_the_custom_objects_api(
        self, handler_module, tmp_path
    ) -> None:
        """AppProject/Application are namespaced custom objects; Function is cluster-scoped."""
        from kubernetes.client.rest import ApiException

        self._copy(tmp_path, _ARGOCD_GITOPS_MANIFEST, _CROSSPLANE_MANIFEST)
        replacements = {**_argocd_replacements(gitops=True), "{{CROSSPLANE_ENABLED}}": "true"}
        restart = {"restarted": [], "failed": []}
        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch.object(handler_module, "client") as mock_client,
            patch.object(handler_module, "_verify_workload_credentials", return_value=[]),
            patch.object(handler_module, "restart_deployments", return_value=restart),
            patch.object(handler_module, "restart_daemonsets", return_value=restart),
        ):
            custom_api = mock_client.CustomObjectsApi.return_value
            custom_api.create_namespaced_custom_object.side_effect = ApiException(
                status=409, reason="Conflict"
            )
            result = handler_module.apply_manifests(
                "gco-test", "us-east-1", str(tmp_path), replacements, post_helm=True
            )

        assert [
            call.args[:4] for call in custom_api.create_namespaced_custom_object.call_args_list
        ] == [("argoproj.io", "v1alpha1", "argocd", "applications")]
        custom_api.patch_namespaced_custom_object.assert_called_once()
        assert custom_api.patch_namespaced_custom_object.call_args.args[:5] == (
            "argoproj.io",
            "v1alpha1",
            "argocd",
            "applications",
            "gco-gitops-root",
        )
        assert [
            call.args[:3] for call in custom_api.create_cluster_custom_object.call_args_list
        ] == [("pkg.crossplane.io", "v1", "functions")]
        assert result["FailedCount"] == 0, result


class TestServiceAccountAutomountFlipDiagnostic:
    """Base-pass diagnostic for clusters created by an older release.

    When the incoming manifest disables automountServiceAccountToken on a
    ServiceAccount whose live object still allows it, the apply names every
    planned workload running as that account and whether each carries the
    compensating projected token — the log line that identifies the exact
    workload the flip is about to strand.
    """

    _SA_DOC = {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {"name": "gco-test-sa", "namespace": "gco-system"},
        "automountServiceAccountToken": False,
    }

    @staticmethod
    def _plan_with_worker(project_token: bool) -> dict:
        pod_spec: dict = {
            "serviceAccountName": "gco-test-sa",
            "containers": [{"name": "worker", "image": "python:3.14"}],
        }
        if project_token:
            pod_spec["volumes"] = [
                {
                    "name": "kubernetes-api-token",
                    "projected": {"sources": [{"serviceAccountToken": {"path": "token"}}]},
                }
            ]
            pod_spec["containers"][0]["volumeMounts"] = [
                {
                    "name": "kubernetes-api-token",
                    "mountPath": "/var/run/secrets/kubernetes.io/serviceaccount",
                }
            ]
        return {
            "phases": {
                "base": [],
                "post-helm": [
                    {
                        "apiVersion": "apps/v1",
                        "kind": "Deployment",
                        "namespace": "gco-system",
                        "name": "worker",
                        "sourceFile": "post-helm-worker.yaml",
                        "phase": "post-helm",
                        "document": {
                            "apiVersion": "apps/v1",
                            "kind": "Deployment",
                            "metadata": {"name": "worker", "namespace": "gco-system"},
                            "spec": {"template": {"spec": pod_spec}},
                        },
                    }
                ],
            }
        }

    def _live_sa(self, automount):
        live = MagicMock()
        live.automount_service_account_token = automount
        return live

    def test_flip_on_live_cluster_names_workloads_missing_the_projection(
        self, handler_module, caplog
    ):
        v1 = MagicMock()
        v1.read_namespaced_service_account.return_value = self._live_sa(None)
        with caplog.at_level(logging.WARNING):
            handler_module._log_service_account_automount_flip(
                v1, self._SA_DOC, "gco-system", "gco-test-sa", self._plan_with_worker(False)
            )
        assert "flipped to false" in caplog.text
        assert "post-helm:post-helm-worker.yaml Deployment/worker" in caplog.text
        assert "projected-token=MISSING" in caplog.text

    def test_flip_reports_present_projections(self, handler_module, caplog):
        v1 = MagicMock()
        v1.read_namespaced_service_account.return_value = self._live_sa(True)
        with caplog.at_level(logging.WARNING):
            handler_module._log_service_account_automount_flip(
                v1, self._SA_DOC, "gco-system", "gco-test-sa", self._plan_with_worker(True)
            )
        assert "projected-token=present" in caplog.text

    def test_flip_with_no_referencing_workloads_logs_none(self, handler_module, caplog):
        v1 = MagicMock()
        v1.read_namespaced_service_account.return_value = self._live_sa(None)
        empty_plan = {"phases": {"base": [], "post-helm": []}}
        with caplog.at_level(logging.WARNING):
            handler_module._log_service_account_automount_flip(
                v1, self._SA_DOC, "gco-system", "gco-test-sa", empty_plan
            )
        assert "<none>" in caplog.text

    def test_already_hardened_live_sa_is_not_a_flip(self, handler_module, caplog):
        v1 = MagicMock()
        v1.read_namespaced_service_account.return_value = self._live_sa(False)
        with caplog.at_level(logging.WARNING):
            handler_module._log_service_account_automount_flip(
                v1, self._SA_DOC, "gco-system", "gco-test-sa", self._plan_with_worker(True)
            )
        assert caplog.text == ""

    def test_missing_live_sa_is_a_fresh_cluster_not_a_flip(self, handler_module, caplog):
        v1 = MagicMock()
        v1.read_namespaced_service_account.side_effect = handler_module.ApiException(status=404)
        with caplog.at_level(logging.WARNING):
            handler_module._log_service_account_automount_flip(
                v1, self._SA_DOC, "gco-system", "gco-test-sa", self._plan_with_worker(True)
            )
        assert caplog.text == ""

    def test_live_read_failure_never_blocks_the_apply(self, handler_module, caplog):
        v1 = MagicMock()
        v1.read_namespaced_service_account.side_effect = handler_module.ApiException(status=503)
        with caplog.at_level(logging.WARNING):
            handler_module._log_service_account_automount_flip(
                v1, self._SA_DOC, "gco-system", "gco-test-sa", self._plan_with_worker(True)
            )
        assert caplog.text == ""

    def test_document_without_disabled_automount_skips_the_live_read(self, handler_module, caplog):
        v1 = MagicMock()
        unhardened = {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": {"name": "gco-test-sa", "namespace": "gco-system"},
        }
        with caplog.at_level(logging.WARNING):
            handler_module._log_service_account_automount_flip(
                v1, unhardened, "gco-system", "gco-test-sa", self._plan_with_worker(True)
            )
        v1.read_namespaced_service_account.assert_not_called()
        assert caplog.text == ""


class TestPlannerPodSpecHelpers:
    """Malformed pod specs never crash the cross-phase token-projection guard."""

    _MOUNT = "/var/run/secrets/kubernetes.io/serviceaccount"

    def test_pod_spec_path_stops_at_a_non_mapping_node(self, handler_module):
        """A Deployment whose template is a scalar has no pod spec."""
        document = {"kind": "Deployment", "spec": {"template": "not-a-mapping"}}

        assert handler_module._planned_pod_spec(document) is None

    def test_pod_spec_is_found_for_each_workload_kind(self, handler_module):
        pod_spec = {"containers": [{"name": "c"}]}
        cron_job = {
            "kind": "CronJob",
            "spec": {"jobTemplate": {"spec": {"template": {"spec": pod_spec}}}},
        }
        scaled_job = {
            "kind": "ScaledJob",
            "spec": {"jobTargetRef": {"template": {"spec": pod_spec}}},
        }
        pod = {"kind": "Pod", "spec": pod_spec}

        assert handler_module._planned_pod_spec(cron_job) is pod_spec
        assert handler_module._planned_pod_spec(scaled_job) is pod_spec
        assert handler_module._planned_pod_spec(pod) is pod_spec
        assert handler_module._planned_pod_spec({"kind": "ConfigMap", "data": {}}) is None

    def test_projection_check_skips_malformed_volumes_and_containers(self, handler_module):
        """Garbage entries are skipped; the init container's mount still counts."""
        pod_spec = {
            "volumes": [
                "garbage",
                {"name": "config", "configMap": {"name": "settings"}},
                {"name": "certs", "projected": {"sources": [{"secret": {"name": "tls"}}]}},
                {"projected": {"sources": [{"serviceAccountToken": {"path": "token"}}]}},
                {
                    "name": "kubernetes-api-token",
                    "projected": {"sources": [{"serviceAccountToken": {"path": "token"}}]},
                },
            ],
            "containers": "garbage",
            "initContainers": [
                "garbage",
                {
                    "name": "init",
                    "volumeMounts": [{"name": "kubernetes-api-token", "mountPath": self._MOUNT}],
                },
            ],
        }

        assert handler_module._pod_spec_projects_service_account_token(pod_spec) is True

    def test_projection_check_requires_a_token_volume_to_mount(self, handler_module):
        """A projected volume carrying only a Secret is not a token, even when mounted."""
        pod_spec = {
            "volumes": [{"name": "certs", "projected": {"sources": [{"secret": {"name": "t"}}]}}],
            "containers": [
                {"name": "app", "volumeMounts": [{"name": "certs", "mountPath": self._MOUNT}]}
            ],
        }

        assert handler_module._pod_spec_projects_service_account_token(pod_spec) is False

    def test_rbac_subjects_bind_only_namespaced_service_accounts(self, handler_module):
        """User subjects, garbage entries and namespace-less ClusterRoleBinding
        subjects never make an account API-bound."""
        planned = [
            {
                "kind": "RoleBinding",
                "namespace": "gco-system",
                "document": {
                    "subjects": [
                        {"kind": "User", "name": "alice"},
                        "garbage",
                        {"kind": "ServiceAccount", "name": "gco-worker-sa"},
                    ]
                },
            },
            {
                "kind": "ClusterRoleBinding",
                "namespace": handler_module._CLUSTER_SCOPE,
                "document": {"subjects": [{"kind": "ServiceAccount", "name": "gco-unscoped-sa"}]},
            },
            {"kind": "ConfigMap", "namespace": "gco-system", "document": {}},
        ]

        assert handler_module._rbac_bound_service_accounts(planned) == {
            ("gco-system", "gco-worker-sa")
        }

    def test_deployment_patch_body_without_spec_is_unchanged(self, handler_module):
        """HPA ownership with no spec to trim is a plain deep copy."""
        document = {"metadata": {"annotations": {"gco.aws/hpa-controls-replicas": "true"}}}

        patch_body = handler_module._deployment_patch_body(document)

        assert patch_body == document
        assert patch_body is not document


class TestPlannerInputValidation:
    """plan_manifests rejects malformed replacements and documents with exact messages."""

    @pytest.mark.parametrize(
        ("replacements", "message"),
        [
            (["{{IMAGE}}", "image"], "ImageReplacements must be a string-to-string mapping"),
            ({"": "image"}, "ImageReplacements contains an empty or non-string key"),
            ({7: "image"}, "ImageReplacements contains an empty or non-string key"),
            ({"{{IMAGE}}": 7}, "ImageReplacements value for '{{IMAGE}}' is not a string"),
        ],
        ids=["not-a-mapping", "empty-key", "non-string-key", "non-string-value"],
    )
    def test_rejects_malformed_replacements_before_reading_any_file(
        self, handler_module, tmp_path, replacements, message
    ):
        (tmp_path / "10-cm.yaml").write_text(
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: a\n"
        )

        with (
            patch.object(handler_module.os, "listdir", wraps=os.listdir) as listdir,
            pytest.raises(ValueError, match=re.escape(message)),
        ):
            handler_module.plan_manifests(str(tmp_path), replacements)

        listdir.assert_not_called()

    def test_unreadable_manifest_is_a_planning_error(self, handler_module, tmp_path):
        """A directory carrying the .yaml suffix cannot be read and names itself."""
        (tmp_path / "10-directory.yaml").mkdir()

        with pytest.raises(ValueError, match=r"10-directory\.yaml: unable to read manifest"):
            handler_module.plan_manifests(str(tmp_path), {})

    def test_empty_documents_are_ignored(self, handler_module, tmp_path):
        """Leading and trailing document separators yield no planned resource."""
        (tmp_path / "10-cm.yaml").write_text(
            "---\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: a\n  namespace: demo\n---\n"
        )

        plan = handler_module.plan_manifests(str(tmp_path), {})

        assert [item["name"] for item in plan["phases"]["base"]] == ["a"]

    @pytest.mark.parametrize(
        ("content", "message"),
        [
            (
                "kind: ConfigMap\nmetadata:\n  name: a\n",
                "10-invalid.yaml document 1: apiVersion must be a nonempty string",
            ),
            (
                "apiVersion: v1\nkind: '  '\nmetadata:\n  name: a\n",
                "10-invalid.yaml document 1: kind must be a nonempty string",
            ),
            (
                "apiVersion: v1\nkind: ConfigMap\nmetadata: a-name\n",
                "10-invalid.yaml document 1: metadata must be a mapping",
            ),
            (
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: a\n  namespace: 42\n",
                "10-invalid.yaml document 1: metadata.namespace must be a nonempty string",
            ),
        ],
        ids=["missing-apiVersion", "blank-kind", "scalar-metadata", "numeric-namespace"],
    )
    def test_rejects_documents_with_a_broken_identity(
        self, handler_module, tmp_path, content, message
    ):
        (tmp_path / "10-invalid.yaml").write_text(content)

        with pytest.raises(ValueError, match=re.escape(message)):
            handler_module.plan_manifests(str(tmp_path), {})

    def test_error_report_is_bounded_with_a_hidden_count(self, handler_module, tmp_path):
        """Only the first 20 errors are spelled out; the rest are counted."""
        documents = [
            {"apiVersion": "example.io/v1", "kind": "Mystery", "metadata": {"name": f"m{index}"}}
            for index in range(handler_module._MAX_PLANNING_FAILURES + 3)
        ]
        (tmp_path / "10-mysteries.yaml").write_text(yaml.safe_dump_all(documents))

        with pytest.raises(ValueError, match=re.escape("Manifest planning failed: ")) as error:
            handler_module.plan_manifests(str(tmp_path), {})

        message = str(error.value)
        assert message.count("unsupported kind 'Mystery'") == handler_module._MAX_PLANNING_FAILURES
        assert message.endswith("; ... 3 additional error(s)")


class TestExactResourceDeletion:
    """_delete_exact_resources handles cluster-scoped targets and unexpected errors."""

    @staticmethod
    def _dynamic(handler_module, resource):
        dynamic_client = MagicMock()
        dynamic_client.resources.get.return_value = resource
        return (
            patch.object(handler_module.dynamic, "DynamicClient", return_value=dynamic_client),
            patch.object(handler_module.client, "ApiClient", return_value=MagicMock()),
            patch.object(handler_module.client, "V1DeleteOptions", return_value=MagicMock()),
        )

    def test_cluster_scoped_targets_are_deleted_without_a_namespace(self, handler_module):
        resource = MagicMock()
        dynamic_patch, api_patch, options_patch = self._dynamic(handler_module, resource)

        with dynamic_patch, api_patch, options_patch:
            result = handler_module._prune_disabled_feature("{{FSX_FILE_SYSTEM_ID}}", False)

        deletes = {
            entry.kwargs["name"]: sorted(entry.kwargs) for entry in resource.delete.call_args_list
        }
        assert deletes["gco-fsx-pv-default"] == ["body", "name"]
        assert deletes["fsx-sc"] == ["body", "name"]
        assert deletes["gco-fsx-storage"] == ["body", "name", "namespace"]
        assert result["failed"] == []
        assert "v1/PersistentVolume/<cluster>/gco-fsx-pv-default" in result["pruned"]
        assert "storage.k8s.io/v1/StorageClass/<cluster>/fsx-sc" in result["pruned"]

    def test_unexpected_error_types_are_reported_or_treated_as_absent(self, handler_module, caplog):
        """Non-Kubernetes exceptions fail the prune unless they still signal 404."""

        class _GoneUpstream(Exception):
            """Transport-level error that still carries an HTTP 404 status."""

            status = 404

        resource = MagicMock()
        resource.delete.side_effect = [ValueError("connection reset"), _GoneUpstream("gone")]
        dynamic_patch, api_patch, options_patch = self._dynamic(handler_module, resource)

        with dynamic_patch, api_patch, options_patch, caplog.at_level(logging.INFO):
            result = handler_module._delete_exact_resources(
                (
                    ("v1", "ConfigMap", "gco-system", "gco-valkey"),
                    ("v1", "ConfigMap", "gco-jobs", "gco-valkey"),
                ),
                "disabled-feature",
            )

        assert result == {
            "pruned": [],
            "failed": ["v1/ConfigMap/gco-system/gco-valkey:connection reset"],
        }
        assert "already absent: v1/ConfigMap/gco-jobs/gco-valkey" in caplog.text


class TestEksClientPlumbing:
    """Lazy EKS client, STS presigned token, and default Kubernetes configuration."""

    def test_eks_client_is_created_once_and_cached(self, handler_module):
        with patch.object(handler_module.boto3, "client") as boto_client:
            first = handler_module.get_eks_client()
            second = handler_module.get_eks_client()

        boto_client.assert_called_once_with("eks")
        assert first is second is boto_client.return_value

    def test_eks_token_signs_with_an_sts_client_for_the_region(self, handler_module):
        """The handler's copy of gco/eks_bearer_token.py signs the token
        (tests/test_eks_bearer_token.py); the handler builds its STS client."""
        session = MagicMock()
        with (
            patch.object(handler_module.boto3, "Session", return_value=session),
            patch.object(handler_module, "eks_bearer_token", return_value="k8s-aws-v1.t") as sign,
        ):
            assert handler_module.get_eks_token("gco-us-west-2", "us-west-2") == "k8s-aws-v1.t"
        session.client.assert_called_once_with("sts", region_name="us-west-2")
        sign.assert_called_once_with(session.client.return_value, "gco-us-west-2")

    def test_aws_cn_token_is_signed_for_the_china_sts_host(self, handler_module):
        """Real botocore, offline: the token EKS in cn-north-1 accepts."""
        session = boto3.Session(
            aws_access_key_id="AKIDEXAMPLE",
            aws_secret_access_key="example-secret",
            region_name="cn-north-1",
        )
        with patch.object(handler_module.boto3, "Session", return_value=session):
            token = handler_module.get_eks_token("gco-cn-north-1", "cn-north-1")

        encoded = token.removeprefix("k8s-aws-v1.")
        url = urlsplit(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode())
        assert url.netloc == "sts.cn-north-1.amazonaws.com.cn"
        assert parse_qs(url.query)["X-Amz-Credential"][0].endswith("/cn-north-1/sts/aws4_request")

    @staticmethod
    def _cluster(ca_pem: bytes) -> dict:
        return {
            "cluster": {
                "endpoint": "https://ABCDEF.gr7.us-east-1.eks.amazonaws.com",
                "certificateAuthority": {"data": base64.b64encode(ca_pem).decode("ascii")},
            }
        }

    def test_configure_writes_the_ca_bundle_and_installs_the_default_configuration(
        self, handler_module, tmp_path
    ):
        ca_pem = b"-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----\n"
        eks = MagicMock()
        eks.describe_cluster.return_value = self._cluster(ca_pem)
        ca_path = tmp_path / "eks-ca.crt"
        fd = os.open(ca_path, os.O_RDWR | os.O_CREAT, 0o600)

        with (
            patch.object(handler_module, "get_eks_client", return_value=eks),
            patch.object(handler_module, "get_eks_token", return_value="k8s-aws-v1.tok") as token,
            patch.object(handler_module.client.Configuration, "set_default") as set_default,
            patch.object(handler_module.client.ApiClient, "set_default") as set_api_client,
            patch("tempfile.mkstemp", return_value=(fd, str(ca_path))) as mkstemp,
            patch("socket.setdefaulttimeout") as set_timeout,
        ):
            handler_module.configure_k8s_client("gco-us-east-1", "us-east-1")

        eks.describe_cluster.assert_called_once_with(name="gco-us-east-1")
        mkstemp.assert_called_once_with(suffix=".crt")
        # The process-wide socket default never bounded the client's sockets.
        set_timeout.assert_not_called()
        token.assert_called_once_with("gco-us-east-1", "us-east-1")
        assert ca_path.read_bytes() == ca_pem
        configuration = set_default.call_args.args[0]
        assert isinstance(configuration, handler_module.client.Configuration)
        assert configuration.host == "https://ABCDEF.gr7.us-east-1.eks.amazonaws.com"
        assert configuration.verify_ssl is True
        assert configuration.connection_pool_maxsize == 1
        assert configuration.retries == 3
        assert configuration.ssl_ca_cert == str(ca_path)
        assert configuration.api_key == {"authorization": "Bearer k8s-aws-v1.tok"}
        api_client = set_api_client.call_args.args[0]
        assert isinstance(api_client, handler_module._BoundedApiClient)
        assert api_client.configuration is configuration

    def test_configure_closes_the_descriptor_when_the_ca_write_fails(
        self, handler_module, tmp_path
    ):
        eks = MagicMock()
        eks.describe_cluster.return_value = self._cluster(b"ca")
        ca_path = tmp_path / "eks-ca.crt"
        fd = os.open(ca_path, os.O_RDWR | os.O_CREAT, 0o600)

        with (
            patch.object(handler_module, "get_eks_client", return_value=eks),
            patch.object(handler_module, "get_eks_token") as token,
            patch.object(handler_module.client.Configuration, "set_default") as set_default,
            patch.object(handler_module.client.ApiClient, "set_default") as set_api_client,
            patch("tempfile.mkstemp", return_value=(fd, str(ca_path))),
            patch.object(handler_module.os, "fdopen", side_effect=OSError("disk full")),
            patch.object(handler_module.os, "close", wraps=os.close) as close,
            pytest.raises(OSError, match="disk full"),
        ):
            handler_module.configure_k8s_client("gco-us-east-1", "us-east-1")

        close.assert_called_once_with(fd)
        token.assert_not_called()
        set_default.assert_not_called()
        set_api_client.assert_not_called()


class TestKubernetesRequestTimeout:
    """Every Kubernetes call carries a bounded timeout down to urllib3.

    Kubernetes 37 hands urllib3 ``timeout=None`` for a call without
    ``_request_timeout``, and urllib3 then blocks on the socket with no limit,
    whatever ``socket.setdefaulttimeout`` says. No call in the applier passed
    one, so a stalled API-server connection held the invocation until the
    15-minute Lambda limit.
    """

    @staticmethod
    def _bounded_client(handler_module):
        configuration = handler_module.client.Configuration()
        configuration.host = "https://ABCDEF.gr7.us-east-1.eks.amazonaws.com"
        api_client = handler_module._BoundedApiClient(configuration)
        response = urllib3.HTTPResponse(
            body=b'{"kind":"Namespace","apiVersion":"v1","metadata":{"name":"gco-system"}}',
            status=200,
            headers={"Content-Type": "application/json"},
            preload_content=False,
        )
        pool_request = MagicMock(return_value=response)
        api_client.rest_client.pool_manager.request = pool_request
        return api_client, pool_request

    def test_typed_api_calls_send_the_default_timeout_to_urllib3(self, handler_module):
        api_client, pool_request = self._bounded_client(handler_module)

        namespace = handler_module.client.CoreV1Api(api_client).read_namespace("gco-system")

        assert namespace.metadata.name == "gco-system"
        timeout = pool_request.call_args.kwargs["timeout"]
        assert isinstance(timeout, urllib3.Timeout)
        assert (timeout.connect_timeout, timeout.read_timeout) == (
            handler_module._K8S_REQUEST_TIMEOUT_SECONDS
        )

    def test_an_explicit_request_timeout_is_kept(self, handler_module):
        api_client, pool_request = self._bounded_client(handler_module)

        handler_module.client.CoreV1Api(api_client).read_namespace("gco-system", _request_timeout=5)

        assert pool_request.call_args.kwargs["timeout"].total == 5

    def test_dynamic_client_requests_go_through_the_same_bound(self, handler_module):
        api_client, pool_request = self._bounded_client(handler_module)
        dynamic_client = handler_module.dynamic.DynamicClient(api_client, discoverer=MagicMock())

        dynamic_client.request("GET", "/api/v1/namespaces/gco-system")

        timeout = pool_request.call_args.kwargs["timeout"]
        assert (timeout.connect_timeout, timeout.read_timeout) == (
            handler_module._K8S_REQUEST_TIMEOUT_SECONDS
        )

    def test_typed_apis_after_configure_send_a_bounded_timeout(
        self, handler_module, monkeypatch, tmp_path
    ):
        """The applier's own call shape: configure, then ``client.XxxApi()``."""
        monkeypatch.setattr(handler_module.client.ApiClient, "_default", None)
        eks = MagicMock()
        eks.describe_cluster.return_value = TestEksClientPlumbing._cluster(b"ca")
        ca_path = tmp_path / "eks-ca.crt"
        fd = os.open(ca_path, os.O_RDWR | os.O_CREAT, 0o600)
        response = urllib3.HTTPResponse(
            body=b'{"kind":"Gateway","metadata":{"name":"gco-gateway"}}',
            status=200,
            headers={"Content-Type": "application/json"},
            preload_content=False,
        )

        with (
            patch.object(handler_module, "get_eks_client", return_value=eks),
            patch.object(handler_module, "get_eks_token", return_value="k8s-aws-v1.tok"),
            patch.object(handler_module.client.Configuration, "set_default"),
            patch("tempfile.mkstemp", return_value=(fd, str(ca_path))),
            patch.object(urllib3.PoolManager, "request", return_value=response) as pool_request,
        ):
            handler_module.configure_k8s_client("gco-us-east-1", "us-east-1")
            handler_module.client.CustomObjectsApi().get_namespaced_custom_object(
                "gateway.networking.k8s.io", "v1", "gco-system", "gateways", "gco-gateway"
            )

        timeout = pool_request.call_args.kwargs["timeout"]
        assert timeout is not None
        assert (timeout.connect_timeout, timeout.read_timeout) == (
            handler_module._K8S_REQUEST_TIMEOUT_SECONDS
        )
        installed = handler_module.client.ApiClient.get_default()
        assert isinstance(installed, handler_module._BoundedApiClient)
        assert handler_module._api_client() is installed

    def test_dynamic_client_without_an_installed_default_is_still_bounded(
        self, handler_module, monkeypatch
    ):
        monkeypatch.setattr(handler_module.client.ApiClient, "_default", None)

        assert isinstance(handler_module._api_client(), handler_module._BoundedApiClient)


class TestSendResponse:
    """The CloudFormation callback PUTs the exact response body and never raises."""

    _EVENT = {
        "StackId": "arn:aws:cloudformation:us-east-1:123456789012:stack/gco/abc",
        "RequestId": "req-1",
        "LogicalResourceId": "KubectlApply",
        "ResponseURL": "https://cloudformation-custom-resource-response.s3.amazonaws.com/x",
    }

    def test_puts_the_cloudformation_response_body(self, handler_module):
        http = MagicMock()
        context = MagicMock()
        context.log_stream_name = "2026/09/05/[$LATEST]abc"

        with patch.object(handler_module.urllib3, "PoolManager", return_value=http):
            handler_module.send_response(
                self._EVENT, context, "SUCCESS", {"AppliedCount": 3}, "kubectl-KubectlApply"
            )

        http.request.assert_called_once()
        method, url = http.request.call_args.args
        kwargs = http.request.call_args.kwargs
        assert (method, url) == ("PUT", self._EVENT["ResponseURL"])
        assert kwargs["headers"] == {"Content-Type": "application/json"}
        assert kwargs["timeout"] == 10.0
        assert json.loads(kwargs["body"]) == {
            "Status": "SUCCESS",
            "Reason": "See CloudWatch Log Stream: 2026/09/05/[$LATEST]abc",
            "PhysicalResourceId": "kubectl-KubectlApply",
            "StackId": self._EVENT["StackId"],
            "RequestId": "req-1",
            "LogicalResourceId": "KubectlApply",
            "Data": {"AppliedCount": 3},
        }

    def test_explicit_reason_overrides_the_log_stream_pointer(self, handler_module):
        http = MagicMock()

        with patch.object(handler_module.urllib3, "PoolManager", return_value=http):
            handler_module.send_response(
                self._EVENT, MagicMock(), "FAILED", {}, "phys", reason="Deployment/api failed"
            )

        assert json.loads(http.request.call_args.kwargs["body"])["Reason"] == (
            "Deployment/api failed"
        )

    def test_callback_transport_failure_is_logged_not_raised(self, handler_module, caplog):
        http = MagicMock()
        http.request.side_effect = handler_module.urllib3.exceptions.MaxRetryError(
            MagicMock(), self._EVENT["ResponseURL"], reason="timed out"
        )

        with (
            patch.object(handler_module.urllib3, "PoolManager", return_value=http),
            caplog.at_level(logging.ERROR),
        ):
            handler_module.send_response(self._EVENT, MagicMock(), "SUCCESS", {}, "phys")

        assert "Failed to send response" in caplog.text


class TestRestartDaemonSetFailures:
    """Non-404 DaemonSet restart errors are recorded as failures."""

    def test_restart_daemonsets_records_non_404_errors(self, handler_module):
        from kubernetes.client.rest import ApiException

        mock_apps_v1 = MagicMock()
        mock_apps_v1.patch_namespaced_daemon_set.side_effect = [
            ApiException(status=500, reason="Internal Server Error"),
            MagicMock(),
        ]

        with patch.object(handler_module.client, "AppsV1Api", return_value=mock_apps_v1):
            result = handler_module.restart_daemonsets(
                "kube-system", ["efs-csi-node", "fsx-csi-node"]
            )

        assert result == {"restarted": ["fsx-csi-node"], "failed": ["efs-csi-node"]}


class TestWorkloadCredentialVerification:
    """_verify_workload_credentials inspects live pod specs and ServiceAccounts."""

    _DEPLOYMENTS = (
        ("gco-system", "health-monitor", "gco-health-monitor-sa"),
        ("gco-system", "manifest-processor", "gco-manifest-processor-sa"),
        ("gco-system", "inference-monitor", "gco-inference-monitor-sa"),
        ("gco-system", "inference-proxy", "gco-inference-proxy-sa"),
        ("gco-system", "cost-monitor", "gco-cost-monitor-sa"),
    )

    def test_platform_inventory_is_the_module_constant(self, handler_module):
        """The list this class drives is the one the handler exports.

        tests/test_platform_workload_contract.py pins PLATFORM_DEPLOYMENTS to
        the shipped manifests; this keeps the fixtures here in lockstep.
        """
        assert handler_module.PLATFORM_DEPLOYMENTS == self._DEPLOYMENTS
        assert handler_module.WORKLOAD_SERVICE_ACCOUNTS == (
            ("gco-jobs", "gco-service-account"),
            ("gco-inference", "gco-service-account"),
        )

    @staticmethod
    def _env(*names):
        variables = []
        for name in names:
            variable = MagicMock()
            variable.name = name
            variables.append(variable)
        return variables

    @staticmethod
    def _volume(*, projected: bool, audience: str | None = "sts.amazonaws.com"):
        volume = MagicMock()
        if not projected:
            volume.projected = None
            return volume
        source = MagicMock()
        if audience is None:
            source.service_account_token = None
        else:
            source.service_account_token.audience = audience
        volume.projected.sources = [source]
        return volume

    @classmethod
    def _deployment(cls, service_account, *, volumes, env):
        deployment = MagicMock()
        spec = deployment.spec.template.spec
        spec.service_account_name = service_account
        spec.volumes = volumes
        if env is None:
            spec.containers = []
        else:
            container = MagicMock()
            container.env = env
            spec.containers = [container]
        return deployment

    @staticmethod
    def _service_account(annotations):
        service_account = MagicMock()
        service_account.metadata.annotations = annotations
        return service_account

    def _run(self, handler_module, apps_v1, v1, planned=None):
        with patch.object(handler_module.client, "CoreV1Api", return_value=v1):
            return handler_module._verify_workload_credentials(apps_v1, planned)

    @staticmethod
    def _planned(*identities):
        """Base-phase plan entries for (kind, namespace, name) triples."""
        return [
            {"apiVersion": "v1", "kind": kind, "namespace": namespace, "name": name}
            for kind, namespace, name in identities
        ]

    def _healthy_apps(self):
        apps_v1 = MagicMock()
        apps_v1.read_namespaced_deployment.side_effect = lambda name, namespace: self._deployment(
            next(sa for ns, dep, sa in self._DEPLOYMENTS if (ns, dep) == (namespace, name)),
            volumes=[
                self._volume(projected=False),
                self._volume(projected=True, audience=None),
                self._volume(projected=True, audience="vault"),
                self._volume(projected=True),
            ],
            env=self._env("AWS_REGION", "AWS_ROLE_ARN", "AWS_WEB_IDENTITY_TOKEN_FILE"),
        )
        return apps_v1

    def test_fully_configured_workloads_produce_no_warnings(self, handler_module, caplog):
        apps_v1 = self._healthy_apps()
        v1 = MagicMock()
        v1.read_namespaced_service_account.return_value = self._service_account(
            {"eks.amazonaws.com/role-arn": "arn:aws:iam::123456789012:role/gco"}
        )

        with caplog.at_level(logging.INFO):
            warnings = self._run(handler_module, apps_v1, v1)

        assert warnings == []
        assert "All workload IAM credential configurations verified" in caplog.text
        # Without a plan every platform Deployment is inspected, and every
        # dedicated account (inference-proxy's and cost-monitor's included).
        read_deployments = {
            entry.args for entry in apps_v1.read_namespaced_deployment.call_args_list
        }
        assert read_deployments == {(name, ns) for ns, name, _sa in self._DEPLOYMENTS}
        read_sas = {entry.args for entry in v1.read_namespaced_service_account.call_args_list}
        assert read_sas == {(sa, ns) for ns, _name, sa in self._DEPLOYMENTS} | {
            ("gco-service-account", "gco-jobs"),
            ("gco-service-account", "gco-inference"),
        }

    def test_plan_scopes_the_check_to_planned_workloads(self, handler_module, caplog):
        """A gated-off cost-monitor is neither read nor reported as missing."""
        apps_v1 = self._healthy_apps()
        v1 = MagicMock()
        v1.read_namespaced_service_account.return_value = self._service_account(
            {"eks.amazonaws.com/role-arn": "arn"}
        )
        planned = self._planned(
            *(("Deployment", ns, name) for ns, name, _sa in self._DEPLOYMENTS[:-1]),
            ("ServiceAccount", "gco-jobs", "gco-service-account"),
            ("Namespace", "cluster", "gco-system"),
        )

        with caplog.at_level(logging.INFO):
            warnings = self._run(handler_module, apps_v1, v1, planned)

        assert warnings == []
        read_deployments = {
            entry.args for entry in apps_v1.read_namespaced_deployment.call_args_list
        }
        assert ("cost-monitor", "gco-system") not in read_deployments
        assert len(read_deployments) == len(self._DEPLOYMENTS) - 1
        read_sas = {entry.args for entry in v1.read_namespaced_service_account.call_args_list}
        assert ("gco-cost-monitor-sa", "gco-system") not in read_sas
        # Only the planned workload account is read; the unplanned namespace
        # (gco-inference here) is left alone.
        assert ("gco-service-account", "gco-jobs") in read_sas
        assert ("gco-service-account", "gco-inference") not in read_sas

    def test_empty_plan_checks_nothing(self, handler_module, caplog):
        """A pass that planned no platform workloads has nothing to verify."""
        apps_v1 = MagicMock()
        v1 = MagicMock()

        with caplog.at_level(logging.INFO):
            warnings = self._run(handler_module, apps_v1, v1, planned=[])

        assert warnings == []
        apps_v1.read_namespaced_deployment.assert_not_called()
        v1.read_namespaced_service_account.assert_not_called()
        assert "All workload IAM credential configurations verified" in caplog.text

    def test_each_misconfiguration_is_named(self, handler_module, caplog):
        from kubernetes.client.rest import ApiException

        apps_v1 = MagicMock()
        apps_v1.read_namespaced_deployment.side_effect = [
            self._deployment(
                "default",
                volumes=None,
                env=self._env("AWS_REGION"),
            ),
            self._deployment(
                "gco-manifest-processor-sa",
                volumes=[self._volume(projected=True, audience="vault")],
                env=None,
            ),
            ApiException(status=503, reason="Service Unavailable"),
            ApiException(status=404, reason="Not Found"),
            self._deployment(
                "gco-cost-monitor-sa",
                volumes=[self._volume(projected=True)],
                env=self._env("AWS_ROLE_ARN", "AWS_WEB_IDENTITY_TOKEN_FILE"),
            ),
        ]
        v1 = MagicMock()
        v1.read_namespaced_service_account.side_effect = [
            self._service_account(None),
            self._service_account({"other": "x"}),
            ApiException(status=404, reason="Not Found"),
            self._service_account({"eks.amazonaws.com/role-arn": "arn"}),
            self._service_account({"eks.amazonaws.com/role-arn": "arn"}),
            ApiException(status=403, reason="Forbidden"),
            self._service_account({"eks.amazonaws.com/role-arn": "arn"}),
        ]

        with caplog.at_level(logging.WARNING):
            warnings = self._run(handler_module, apps_v1, v1)

        assert warnings == [
            "gco-system/health-monitor: uses SA 'default' instead of gco-health-monitor-sa",
            "gco-system/health-monitor: missing projected service-account token volume for IRSA",
            "gco-system/health-monitor: missing AWS_ROLE_ARN env var",
            "gco-system/health-monitor: missing AWS_WEB_IDENTITY_TOKEN_FILE env var",
            "gco-system/manifest-processor: missing projected service-account token volume "
            "for IRSA",
            "gco-system/inference-monitor: failed to read (503)",
            "gco-system/inference-proxy: deployment not found",
            "gco-system/gco-health-monitor-sa: missing eks.amazonaws.com/role-arn annotation",
            "gco-system/gco-manifest-processor-sa: missing eks.amazonaws.com/role-arn annotation",
            "gco-system/gco-inference-monitor-sa: ServiceAccount not found",
            "gco-jobs/gco-service-account: failed to read (403)",
        ]
        assert caplog.text.count("Credential check:") == len(warnings)

    def test_unexpected_read_error_becomes_a_verification_warning(self, handler_module):
        apps_v1 = MagicMock()
        apps_v1.read_namespaced_deployment.side_effect = ValueError("malformed response")
        v1 = MagicMock()
        v1.read_namespaced_service_account.return_value = self._service_account(
            {"eks.amazonaws.com/role-arn": "arn"}
        )

        warnings = self._run(handler_module, apps_v1, v1)

        assert warnings == [
            f"{namespace}/{name}: verification error (malformed response)"
            for namespace, name, _sa in self._DEPLOYMENTS
        ]


# ── Apply dispatch table ─────────────────────────────────────────────────────
#
# One row per kind the apply loop dispatches through a plain create/patch pair:
# (kind, apiVersion, kubernetes.client factory, create method, patch method,
# expected create call, expected patch call). PersistentVolume,
# PersistentVolumeClaim, PriorityClass and StorageClass have bespoke 409
# handling and dedicated test classes; a lockstep test below proves the table
# plus those four equal _SUPPORTED_MANIFEST_KINDS exactly.

_APPLY_NAMESPACE = "demo"
_APPLY_NAME = "obj"


def _cluster_typed_calls():
    return (lambda doc: call(body=doc), lambda doc: call(_APPLY_NAME, body=doc))


def _namespaced_typed_calls():
    return (
        lambda doc: call(_APPLY_NAMESPACE, body=doc),
        lambda doc: call(_APPLY_NAME, _APPLY_NAMESPACE, body=doc),
    )


def _cluster_custom_calls(group, version, plural):
    return (
        lambda doc: call(group, version, plural, body=doc),
        lambda doc: call(group, version, plural, _APPLY_NAME, body=doc),
    )


def _namespaced_custom_calls(group, version, plural):
    return (
        lambda doc: call(group, version, _APPLY_NAMESPACE, plural, body=doc),
        lambda doc: call(group, version, _APPLY_NAMESPACE, plural, _APPLY_NAME, body=doc),
    )


_RBAC = "rbac.authorization.k8s.io/v1"
_RBAC_API = "RbacAuthorizationV1Api"
_CUSTOM_API = "CustomObjectsApi"
_CREATE_CLUSTER_CUSTOM = "create_cluster_custom_object"
_PATCH_CLUSTER_CUSTOM = "patch_cluster_custom_object"
_CREATE_NAMESPACED_CUSTOM = "create_namespaced_custom_object"
_PATCH_NAMESPACED_CUSTOM = "patch_namespaced_custom_object"


def _typed(kind, api_version, factory, create, patch_method, *, cluster_scoped=False):
    calls = _cluster_typed_calls() if cluster_scoped else _namespaced_typed_calls()
    return pytest.param(kind, api_version, factory, create, patch_method, *calls, id=kind)


def _cluster_custom(kind, api_version, plural):
    group, version = api_version.split("/")
    return pytest.param(
        kind,
        api_version,
        _CUSTOM_API,
        _CREATE_CLUSTER_CUSTOM,
        _PATCH_CLUSTER_CUSTOM,
        *_cluster_custom_calls(group, version, plural),
        id=kind,
    )


def _namespaced_custom(kind, api_version, plural):
    group, version = api_version.split("/")
    return pytest.param(
        kind,
        api_version,
        _CUSTOM_API,
        _CREATE_NAMESPACED_CUSTOM,
        _PATCH_NAMESPACED_CUSTOM,
        *_namespaced_custom_calls(group, version, plural),
        id=kind,
    )


_APPLY_DISPATCH = [
    _typed(
        "Namespace", "v1", "CoreV1Api", "create_namespace", "patch_namespace", cluster_scoped=True
    ),
    _typed(
        "ServiceAccount",
        "v1",
        "CoreV1Api",
        "create_namespaced_service_account",
        "patch_namespaced_service_account",
    ),
    _typed(
        "ClusterRole",
        _RBAC,
        _RBAC_API,
        "create_cluster_role",
        "patch_cluster_role",
        cluster_scoped=True,
    ),
    _typed(
        "ClusterRoleBinding",
        _RBAC,
        _RBAC_API,
        "create_cluster_role_binding",
        "patch_cluster_role_binding",
        cluster_scoped=True,
    ),
    _typed("Role", _RBAC, _RBAC_API, "create_namespaced_role", "patch_namespaced_role"),
    _typed(
        "RoleBinding",
        _RBAC,
        _RBAC_API,
        "create_namespaced_role_binding",
        "patch_namespaced_role_binding",
    ),
    _typed(
        "Lease",
        "coordination.k8s.io/v1",
        "CoordinationV1Api",
        "create_namespaced_lease",
        "patch_namespaced_lease",
    ),
    _typed(
        "Deployment",
        "apps/v1",
        "AppsV1Api",
        "create_namespaced_deployment",
        "patch_namespaced_deployment",
    ),
    _typed(
        "StatefulSet",
        "apps/v1",
        "AppsV1Api",
        "create_namespaced_stateful_set",
        "patch_namespaced_stateful_set",
    ),
    _typed(
        "DaemonSet",
        "apps/v1",
        "AppsV1Api",
        "create_namespaced_daemon_set",
        "patch_namespaced_daemon_set",
    ),
    _typed("Job", "batch/v1", "BatchV1Api", "create_namespaced_job", "patch_namespaced_job"),
    _typed(
        "CronJob",
        "batch/v1",
        "BatchV1Api",
        "create_namespaced_cron_job",
        "patch_namespaced_cron_job",
    ),
    _typed(
        "HorizontalPodAutoscaler",
        "autoscaling/v2",
        "AutoscalingV2Api",
        "create_namespaced_horizontal_pod_autoscaler",
        "patch_namespaced_horizontal_pod_autoscaler",
    ),
    _typed(
        "PodDisruptionBudget",
        "policy/v1",
        "PolicyV1Api",
        "create_namespaced_pod_disruption_budget",
        "patch_namespaced_pod_disruption_budget",
    ),
    _typed("Service", "v1", "CoreV1Api", "create_namespaced_service", "patch_namespaced_service"),
    _typed("Pod", "v1", "CoreV1Api", "create_namespaced_pod", "patch_namespaced_pod"),
    _typed(
        "ConfigMap",
        "v1",
        "CoreV1Api",
        "create_namespaced_config_map",
        "patch_namespaced_config_map",
    ),
    _typed("Secret", "v1", "CoreV1Api", "create_namespaced_secret", "patch_namespaced_secret"),
    _cluster_custom("GatewayClass", "gateway.networking.k8s.io/v1", "gatewayclasses"),
    _namespaced_custom("Gateway", "gateway.networking.k8s.io/v1", "gateways"),
    _namespaced_custom("HTTPRoute", "gateway.networking.k8s.io/v1", "httproutes"),
    _namespaced_custom(
        "LoadBalancerConfiguration", "gateway.k8s.aws/v1", "loadbalancerconfigurations"
    ),
    _namespaced_custom(
        "TargetGroupConfiguration", "gateway.k8s.aws/v1", "targetgroupconfigurations"
    ),
    _cluster_custom("ResourceFlavor", "kueue.x-k8s.io/v1beta2", "resourceflavors"),
    _cluster_custom("ClusterQueue", "kueue.x-k8s.io/v1beta2", "clusterqueues"),
    _namespaced_custom("LocalQueue", "kueue.x-k8s.io/v1beta2", "localqueues"),
    _cluster_custom("ClusterIssuer", "cert-manager.io/v1", "clusterissuers"),
    _namespaced_custom("Issuer", "cert-manager.io/v1", "issuers"),
    _namespaced_custom("Certificate", "cert-manager.io/v1", "certificates"),
    _namespaced_custom("AppProject", "argoproj.io/v1alpha1", "appprojects"),
    _namespaced_custom("Application", "argoproj.io/v1alpha1", "applications"),
    _cluster_custom("Function", "pkg.crossplane.io/v1", "functions"),
    _cluster_custom("Bundle", "trust.cert-manager.io/v1alpha1", "bundles"),
    _cluster_custom("NodePool", "karpenter.sh/v1", "nodepools"),
    _cluster_custom("EC2NodeClass", "karpenter.k8s.aws/v1", "ec2nodeclasses"),
    _cluster_custom("NodeClass", "eks.amazonaws.com/v1", "nodeclasses"),
    _typed(
        "APIService",
        "apiregistration.k8s.io/v1",
        "ApiregistrationV1Api",
        "create_api_service",
        "patch_api_service",
        cluster_scoped=True,
    ),
    _typed(
        "ValidatingAdmissionPolicy",
        "admissionregistration.k8s.io/v1",
        "AdmissionregistrationV1Api",
        "create_validating_admission_policy",
        "patch_validating_admission_policy",
        cluster_scoped=True,
    ),
    _typed(
        "ValidatingAdmissionPolicyBinding",
        "admissionregistration.k8s.io/v1",
        "AdmissionregistrationV1Api",
        "create_validating_admission_policy_binding",
        "patch_validating_admission_policy_binding",
        cluster_scoped=True,
    ),
    _typed(
        "CustomResourceDefinition",
        "apiextensions.k8s.io/v1",
        "ApiextensionsV1Api",
        "create_custom_resource_definition",
        "patch_custom_resource_definition",
        cluster_scoped=True,
    ),
    _cluster_custom("DeviceClass", "resource.k8s.io/v1", "deviceclasses"),
    _cluster_custom(
        "ClusterTrainingRuntime", "trainer.kubeflow.org/v1alpha1", "clustertrainingruntimes"
    ),
    _typed(
        "NetworkPolicy",
        "networking.k8s.io/v1",
        "NetworkingV1Api",
        "create_namespaced_network_policy",
        "patch_namespaced_network_policy",
    ),
    _typed(
        "ResourceQuota",
        "v1",
        "CoreV1Api",
        "create_namespaced_resource_quota",
        "patch_namespaced_resource_quota",
    ),
    _typed(
        "LimitRange",
        "v1",
        "CoreV1Api",
        "create_namespaced_limit_range",
        "patch_namespaced_limit_range",
    ),
    _namespaced_custom("ScaledJob", "keda.sh/v1alpha1", "scaledjobs"),
    _namespaced_custom("ScaledObject", "keda.sh/v1alpha1", "scaledobjects"),
    _namespaced_custom("ServiceMonitor", "monitoring.coreos.com/v1", "servicemonitors"),
    _namespaced_custom("PodMonitor", "monitoring.coreos.com/v1", "podmonitors"),
    _namespaced_custom("PrometheusRule", "monitoring.coreos.com/v1", "prometheusrules"),
    # v1alpha1: the version is read from the manifest's apiVersion.
    _namespaced_custom("ScrapeConfig", "monitoring.coreos.com/v1alpha1", "scrapeconfigs"),
    _namespaced_custom("Token", "slinky.slurm.net/v1beta1", "tokens"),
]

_APPLY_DISPATCH_PARAMS = (
    "kind",
    "api_version",
    "factory",
    "create",
    "patch_method",
    "create_call",
    "patch_call",
)

# Kinds whose 409 handling is bespoke and pinned by their own test classes.
_BESPOKE_CONFLICT_KINDS = frozenset(
    {"PersistentVolume", "PersistentVolumeClaim", "PriorityClass", "StorageClass"}
)


def _write_apply_manifest(tmp_path, kind, api_version, handler_module):
    metadata = {"name": _APPLY_NAME}
    if kind not in handler_module._CLUSTER_SCOPED_KINDS:
        metadata["namespace"] = _APPLY_NAMESPACE
    document = {"apiVersion": api_version, "kind": kind, "metadata": metadata}
    (tmp_path / "10-obj.yaml").write_text(yaml.safe_dump(document))
    return document


def _apply_base_pass(handler_module, tmp_path):
    """Run a base apply with the post-apply restarts and credential check stubbed."""
    restart = {"restarted": [], "failed": []}
    with (
        patch.object(handler_module, "configure_k8s_client"),
        patch.object(handler_module, "restart_deployments", return_value=restart),
        patch.object(handler_module, "restart_daemonsets", return_value=restart),
        patch.object(handler_module, "_verify_workload_credentials", return_value=[]),
    ):
        return handler_module.apply_manifests("cluster", "us-east-1", str(tmp_path), {})


class TestApplyDispatchTable:
    """Every dispatched kind creates, patches on 409, and fails loudly otherwise."""

    def test_table_and_bespoke_classes_cover_every_supported_kind(self, handler_module):
        tabled = {param.values[0] for param in _APPLY_DISPATCH}

        assert tabled & _BESPOKE_CONFLICT_KINDS == set()
        assert tabled | _BESPOKE_CONFLICT_KINDS == set(handler_module._SUPPORTED_MANIFEST_KINDS)

    @pytest.mark.parametrize(_APPLY_DISPATCH_PARAMS, _APPLY_DISPATCH)
    def test_fresh_object_is_created_once(
        self,
        handler_module,
        tmp_path,
        kind,
        api_version,
        factory,
        create,
        patch_method,
        create_call,
        patch_call,
    ):
        document = _write_apply_manifest(tmp_path, kind, api_version, handler_module)

        with patch("handler.client") as mock_client:
            result = _apply_base_pass(handler_module, tmp_path)
            api = getattr(mock_client, factory).return_value

        assert (result["AppliedCount"], result["FailedCount"]) == (1, 0)
        assert getattr(api, create).call_args_list == [create_call(document)]
        getattr(api, patch_method).assert_not_called()

    @pytest.mark.parametrize(_APPLY_DISPATCH_PARAMS, _APPLY_DISPATCH)
    def test_existing_object_is_patched_on_conflict(
        self,
        handler_module,
        tmp_path,
        kind,
        api_version,
        factory,
        create,
        patch_method,
        create_call,
        patch_call,
    ):
        document = _write_apply_manifest(tmp_path, kind, api_version, handler_module)

        with patch("handler.client") as mock_client:
            api = getattr(mock_client, factory).return_value
            getattr(api, create).side_effect = handler_module.ApiException(
                status=409, reason="Conflict"
            )
            result = _apply_base_pass(handler_module, tmp_path)

        assert (result["AppliedCount"], result["FailedCount"]) == (1, 0)
        assert getattr(api, patch_method).call_args_list == [patch_call(document)]

    @pytest.mark.parametrize(_APPLY_DISPATCH_PARAMS, _APPLY_DISPATCH)
    def test_non_conflict_create_error_fails_only_that_resource(
        self,
        handler_module,
        tmp_path,
        kind,
        api_version,
        factory,
        create,
        patch_method,
        create_call,
        patch_call,
        caplog,
    ):
        _write_apply_manifest(tmp_path, kind, api_version, handler_module)

        with patch("handler.client") as mock_client, caplog.at_level(logging.ERROR):
            api = getattr(mock_client, factory).return_value
            getattr(api, create).side_effect = handler_module.ApiException(
                status=403, reason="Forbidden"
            )
            result = _apply_base_pass(handler_module, tmp_path)

        assert (result["AppliedCount"], result["FailedCount"]) == (0, 1)
        assert result["Failed"] == f"10-obj.yaml:{kind}/{_APPLY_NAME}"
        getattr(api, patch_method).assert_not_called()
        assert f"API error applying {kind}/{_APPLY_NAME}: 403 - Forbidden" in caplog.text

    def test_rejected_manifest_logs_the_api_servers_message(self, handler_module, tmp_path, caplog):
        """A 422 names the offending field, not just the HTTP phrase.

        The Slurm accounting StatefulSet probe change surfaced in the convergence
        log as a bare "422 - Unprocessable Entity"; the Status message in the
        response body ("may not specify more than 1 handler type") is what an
        operator needs, so it is appended when present.
        """
        _write_apply_manifest(tmp_path, "StatefulSet", "apps/v1", handler_module)
        status = json.dumps(
            {
                "kind": "Status",
                "message": (
                    'StatefulSet.apps "obj" is invalid: spec.template.spec.containers[0]'
                    ".livenessProbe.tcpSocket: Forbidden: may not specify more than 1 handler type"
                ),
            }
        )

        with patch("handler.client") as mock_client, caplog.at_level(logging.ERROR):
            api = mock_client.AppsV1Api.return_value
            api.create_namespaced_stateful_set.side_effect = handler_module.ApiException(
                status=422, reason="Unprocessable Entity"
            )
            api.create_namespaced_stateful_set.side_effect.body = status
            result = _apply_base_pass(handler_module, tmp_path)

        assert (result["AppliedCount"], result["FailedCount"]) == (0, 1)
        assert (
            f"API error applying StatefulSet/{_APPLY_NAME}: 422 - Unprocessable Entity: "
            'StatefulSet.apps "obj" is invalid: spec.template.spec.containers[0]'
            ".livenessProbe.tcpSocket: Forbidden: may not specify more than 1 handler type"
        ) in caplog.text

    @pytest.mark.parametrize(
        "body",
        [
            None,
            "",
            "<html>bad gateway</html>",
            json.dumps(["not", "a", "status"]),
            json.dumps({"kind": "Status", "message": ""}),
        ],
    )
    def test_api_error_detail_is_empty_without_a_status_message(self, handler_module, body):
        exc = handler_module.ApiException(status=500, reason="Internal Server Error")
        exc.body = body
        assert handler_module._api_error_detail(exc) == ""


class TestStorageClassApply:
    """StorageClass fields are immutable, so an existing class is left untouched."""

    @staticmethod
    def _write(tmp_path):
        (tmp_path / "20-storage-class.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "storage.k8s.io/v1",
                    "kind": "StorageClass",
                    "metadata": {"name": "fsx-sc"},
                    "provisioner": "fsx.csi.aws.com",
                }
            )
        )

    def test_created_cluster_scoped(self, handler_module, tmp_path):
        self._write(tmp_path)

        with patch("handler.client") as mock_client:
            result = _apply_base_pass(handler_module, tmp_path)
            storage = mock_client.StorageV1Api.return_value

        assert (result["AppliedCount"], result["FailedCount"]) == (1, 0)
        storage.create_storage_class.assert_called_once()
        assert storage.create_storage_class.call_args.kwargs["body"]["metadata"] == {
            "name": "fsx-sc"
        }

    def test_existing_class_is_skipped_not_patched(self, handler_module, tmp_path, caplog):
        self._write(tmp_path)

        with patch("handler.client") as mock_client, caplog.at_level(logging.INFO):
            storage = mock_client.StorageV1Api.return_value
            storage.create_storage_class.side_effect = handler_module.ApiException(status=409)
            result = _apply_base_pass(handler_module, tmp_path)

        assert (result["AppliedCount"], result["FailedCount"]) == (1, 0)
        assert "StorageClass fsx-sc already exists, skipping update" in caplog.text
        assert [name for name, _a, _k in storage.mock_calls] == ["create_storage_class"]

    def test_non_conflict_error_fails_the_class(self, handler_module, tmp_path):
        self._write(tmp_path)

        with patch("handler.client") as mock_client:
            storage = mock_client.StorageV1Api.return_value
            storage.create_storage_class.side_effect = handler_module.ApiException(status=403)
            result = _apply_base_pass(handler_module, tmp_path)

        assert (result["AppliedCount"], result["FailedCount"]) == (0, 1)
        assert result["Failed"] == "20-storage-class.yaml:StorageClass/fsx-sc"


class TestApplyLoopGuards:
    """Non-API failures are isolated per file; unknown gates never prune."""

    def test_kind_admitted_by_planning_without_a_dispatch_branch_fails_its_file(
        self, handler_module, tmp_path, caplog
    ):
        """Planner/dispatch drift is a recorded per-file failure, not a crash.

        Reproduces the 2026-08-14 shape (a kind added to
        _SUPPORTED_MANIFEST_KINDS with no apply branch) by widening the
        planner's allowlist; the defensive ValueError must be caught by the
        per-file isolation so the remaining manifests still apply.
        """
        (tmp_path / "10-mystery.yaml").write_text(
            "apiVersion: example.io/v1\nkind: Mystery\nmetadata:\n  name: m\n  namespace: demo\n"
        )
        (tmp_path / "20-cm.yaml").write_text(
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: keep\n  namespace: demo\n"
        )
        widened = frozenset(handler_module._SUPPORTED_MANIFEST_KINDS | {"Mystery"})

        with (
            patch.object(handler_module, "_SUPPORTED_MANIFEST_KINDS", widened),
            patch("handler.client") as mock_client,
            caplog.at_level(logging.ERROR),
        ):
            result = _apply_base_pass(handler_module, tmp_path)

        assert (result["AppliedCount"], result["ExpectedCount"], result["FailedCount"]) == (1, 2, 1)
        assert result["Failed"] == "10-mystery.yaml"
        assert "Planner admitted unsupported kind: Mystery" in caplog.text
        mock_client.CoreV1Api.return_value.create_namespaced_config_map.assert_called_once()

    def test_gate_without_a_prune_inventory_is_skipped_without_pruning(
        self, handler_module, tmp_path
    ):
        (tmp_path / "40-optional.yaml").write_text(
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: optional\n"
            "data:\n  enabled: '{{OPTIONAL_FEATURE_ENABLED}}'\n"
        )

        with (
            patch.object(handler_module, "_prune_disabled_feature") as prune,
            patch("handler.client"),
        ):
            result = _apply_base_pass(handler_module, tmp_path)

        prune.assert_not_called()
        assert result["AppliedCount"] == 0
        assert result["Skipped"] == "40-optional.yaml:unreplaced-placeholders"
        assert result["PrunedCount"] == 0


class TestPersistentVolumeDeleteWait:
    """Recreating a PV polls for its disappearance within a bounded budget."""

    _DOC = {
        "apiVersion": "v1",
        "kind": "PersistentVolume",
        "metadata": {"name": "gco-fsx-pv-jobs"},
        "spec": {"csi": {"driver": "fsx.csi.aws.com", "volumeHandle": "fs-new"}},
    }

    @staticmethod
    def _existing(handle):
        existing = MagicMock()
        existing.spec.csi.volume_handle = handle
        return existing

    def _run(self, handler_module, tmp_path, *, reads, creates):
        (tmp_path / "20-pv.yaml").write_text(yaml.safe_dump(self._DOC))
        with (
            patch("handler.client") as mock_client,
            patch.object(handler_module.time, "sleep") as sleep,
        ):
            v1 = mock_client.CoreV1Api.return_value
            v1.create_persistent_volume.side_effect = creates
            v1.read_persistent_volume.side_effect = reads
            result = _apply_base_pass(handler_module, tmp_path)
        return result, v1, sleep

    def test_polls_and_sleeps_until_the_old_volume_is_gone(self, handler_module, tmp_path):
        result, v1, sleep = self._run(
            handler_module,
            tmp_path,
            reads=[
                self._existing("fs-old"),
                self._existing("fs-old"),
                handler_module.ApiException(status=404),
            ],
            creates=[handler_module.ApiException(status=409), None],
        )

        assert (result["AppliedCount"], result["FailedCount"]) == (1, 0)
        sleep.assert_called_once_with(handler_module.PV_PVC_DELETE_POLL_INTERVAL_SECONDS)
        assert v1.create_persistent_volume.call_count == 2

    def test_exhausted_wait_budget_still_attempts_the_recreate(self, handler_module, tmp_path):
        with patch.object(handler_module, "PV_PVC_DELETE_WAIT_SECONDS", 2):
            result, v1, sleep = self._run(
                handler_module,
                tmp_path,
                reads=[self._existing("fs-old")] * 3,
                creates=[handler_module.ApiException(status=409), None],
            )

        assert (result["AppliedCount"], result["FailedCount"]) == (1, 0)
        assert sleep.call_count == 2
        assert v1.read_persistent_volume.call_count == 3
        assert v1.create_persistent_volume.call_count == 2

    def test_poll_error_other_than_404_fails_the_volume(self, handler_module, tmp_path):
        result, v1, sleep = self._run(
            handler_module,
            tmp_path,
            reads=[self._existing("fs-old"), handler_module.ApiException(status=500)],
            creates=[handler_module.ApiException(status=409), None],
        )

        assert (result["AppliedCount"], result["FailedCount"]) == (0, 1)
        assert result["Failed"] == "20-pv.yaml:PersistentVolume/gco-fsx-pv-jobs"
        sleep.assert_not_called()
        assert v1.create_persistent_volume.call_count == 1

    def test_non_conflict_create_error_fails_the_volume(self, handler_module, tmp_path):
        result, v1, _sleep = self._run(
            handler_module,
            tmp_path,
            reads=[],
            creates=handler_module.ApiException(status=403),
        )

        assert result["Failed"] == "20-pv.yaml:PersistentVolume/gco-fsx-pv-jobs"
        v1.read_persistent_volume.assert_not_called()


class TestPersistentVolumeClaimDeleteWait:
    """Recreating a Lost PVC polls for its disappearance within a bounded budget."""

    _DOC = {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": "gco-fsx-storage", "namespace": "gco-jobs"},
        "spec": {"storageClassName": "fsx-sc"},
    }

    @staticmethod
    def _existing(phase):
        existing = MagicMock()
        existing.status.phase = phase
        return existing

    def _run(self, handler_module, tmp_path, *, reads, creates):
        (tmp_path / "21-pvc.yaml").write_text(yaml.safe_dump(self._DOC))
        with (
            patch("handler.client") as mock_client,
            patch.object(handler_module.time, "sleep") as sleep,
        ):
            v1 = mock_client.CoreV1Api.return_value
            v1.create_namespaced_persistent_volume_claim.side_effect = creates
            v1.read_namespaced_persistent_volume_claim.side_effect = reads
            result = _apply_base_pass(handler_module, tmp_path)
        return result, v1, sleep

    def test_polls_and_sleeps_until_the_lost_claim_is_gone(self, handler_module, tmp_path):
        result, v1, sleep = self._run(
            handler_module,
            tmp_path,
            reads=[
                self._existing("Lost"),
                self._existing("Lost"),
                handler_module.ApiException(status=404),
            ],
            creates=[handler_module.ApiException(status=409), None],
        )

        assert (result["AppliedCount"], result["FailedCount"]) == (1, 0)
        sleep.assert_called_once_with(handler_module.PV_PVC_DELETE_POLL_INTERVAL_SECONDS)
        assert v1.create_namespaced_persistent_volume_claim.call_count == 2

    def test_exhausted_wait_budget_still_attempts_the_recreate(self, handler_module, tmp_path):
        with patch.object(handler_module, "PV_PVC_DELETE_WAIT_SECONDS", 2):
            result, v1, sleep = self._run(
                handler_module,
                tmp_path,
                reads=[self._existing("Lost")] * 3,
                creates=[handler_module.ApiException(status=409), None],
            )

        assert (result["AppliedCount"], result["FailedCount"]) == (1, 0)
        assert sleep.call_count == 2
        assert v1.create_namespaced_persistent_volume_claim.call_count == 2

    def test_poll_error_other_than_404_fails_the_claim(self, handler_module, tmp_path):
        result, v1, sleep = self._run(
            handler_module,
            tmp_path,
            reads=[self._existing("Lost"), handler_module.ApiException(status=500)],
            creates=[handler_module.ApiException(status=409), None],
        )

        assert result["Failed"] == "21-pvc.yaml:PersistentVolumeClaim/gco-fsx-storage"
        sleep.assert_not_called()
        assert v1.create_namespaced_persistent_volume_claim.call_count == 1

    def test_non_conflict_create_error_fails_the_claim(self, handler_module, tmp_path):
        result, v1, _sleep = self._run(
            handler_module,
            tmp_path,
            reads=[],
            creates=handler_module.ApiException(status=403),
        )

        assert result["Failed"] == "21-pvc.yaml:PersistentVolumeClaim/gco-fsx-storage"
        v1.read_namespaced_persistent_volume_claim.assert_not_called()


class TestAutomountFlipDiagnosticSkipsUnrelatedPlanItems:
    """Only workloads in the same namespace running as the account are named."""

    def test_flip_ignores_other_namespaces_accounts_and_non_workloads(self, handler_module, caplog):
        def planned(kind, namespace, document):
            return {
                "apiVersion": "apps/v1",
                "kind": kind,
                "namespace": namespace,
                "name": "x",
                "sourceFile": "post-helm-x.yaml",
                "phase": "post-helm",
                "document": document,
            }

        worker = {"spec": {"template": {"spec": {"serviceAccountName": "gco-test-sa"}}}}
        other_account = {"spec": {"template": {"spec": {"serviceAccountName": "other-sa"}}}}
        plan = {
            "phases": {
                "base": [planned("ConfigMap", "gco-system", {"kind": "ConfigMap"})],
                "post-helm": [
                    planned("Deployment", "gco-jobs", {"kind": "Deployment", **worker}),
                    planned("Deployment", "gco-system", {"kind": "Deployment", **other_account}),
                ],
            }
        }
        v1 = MagicMock()
        v1.read_namespaced_service_account.return_value.automount_service_account_token = None
        document = {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": {"name": "gco-test-sa", "namespace": "gco-system"},
            "automountServiceAccountToken": False,
        }

        with caplog.at_level(logging.WARNING):
            handler_module._log_service_account_automount_flip(
                v1, document, "gco-system", "gco-test-sa", plan
            )

        assert "flipped to false" in caplog.text
        assert "running as it: <none>" in caplog.text


class TestGatewayResourceDeletionErrors:
    """Teardown surfaces API errors with the failing object and polls while present."""

    @staticmethod
    def _custom_api(handler_module):
        custom_api = MagicMock()
        custom_api.get_namespaced_custom_object.side_effect = handler_module.ApiException(
            status=404, reason="Not Found"
        )
        custom_api.get_cluster_custom_object.side_effect = handler_module.ApiException(
            status=404, reason="Not Found"
        )
        return custom_api

    def _patches(self, handler_module, custom_api):
        return (
            patch.object(handler_module, "configure_k8s_client"),
            patch.object(handler_module.client, "CustomObjectsApi", return_value=custom_api),
            patch.object(handler_module.client, "V1DeleteOptions"),
        )

    def test_delete_error_other_than_404_names_the_object(self, handler_module):
        custom_api = self._custom_api(handler_module)
        custom_api.delete_namespaced_custom_object.side_effect = handler_module.ApiException(
            status=403, reason="Forbidden"
        )
        configure, api, options = self._patches(handler_module, custom_api)

        with (
            configure,
            api,
            options,
            pytest.raises(
                RuntimeError, match=r"failed to delete HTTPRoute/gco-system/gco-routes"
            ) as e,
        ):
            handler_module._delete_gateway_resources("cluster", "us-east-1")

        assert "Kubernetes API 403 (Forbidden)" in str(e.value)
        assert isinstance(e.value.__cause__, handler_module.ApiException)

    def test_poll_error_other_than_404_names_the_object(self, handler_module):
        custom_api = self._custom_api(handler_module)
        custom_api.get_namespaced_custom_object.side_effect = handler_module.ApiException(
            status=500, reason="Internal Server Error"
        )
        configure, api, options = self._patches(handler_module, custom_api)

        with (
            configure,
            api,
            options,
            pytest.raises(
                RuntimeError, match=r"waiting for HTTPRoute/gco-system/gco-routes deletion"
            ),
        ):
            handler_module._delete_gateway_resources("cluster", "us-east-1")

    def test_still_present_objects_are_polled_after_a_sleep(self, handler_module):
        custom_api = self._custom_api(handler_module)
        custom_api.get_namespaced_custom_object.side_effect = [
            {"metadata": {"deletionTimestamp": "2026-09-05T00:00:00Z"}},
            handler_module.ApiException(status=404, reason="Not Found"),
            *[handler_module.ApiException(status=404, reason="Not Found") for _ in range(6)],
        ]
        configure, api, options = self._patches(handler_module, custom_api)

        with (
            configure,
            api,
            options,
            patch.object(handler_module.time, "monotonic", return_value=1000.0),
            patch.object(handler_module.time, "sleep") as sleep,
        ):
            result = handler_module._delete_gateway_resources("cluster", "us-east-1")

        sleep.assert_called_once_with(handler_module._GATEWAY_DELETE_POLL_SECONDS)
        assert result["DeletedCount"] == 8
        assert result["Deleted"][0] == "HTTPRoute/gco-system/gco-routes"


class TestReadinessHelpers:
    """Condition, generation and replica helpers tolerate real API status shapes."""

    def test_as_plain_dict_accepts_dynamic_resource_instances(self, handler_module):
        class _ResourceInstance:
            def to_dict(self):
                return {"metadata": {"name": "api"}}

        class _WeirdInstance:
            """to_dict() misbehaves, but the object is still a mapping of pairs."""

            def to_dict(self):
                return "not-a-mapping"

            def __iter__(self):
                return iter([("kind", "Service")])

        assert handler_module._as_plain_dict({"a": 1}) == {"a": 1}
        assert handler_module._as_plain_dict(_ResourceInstance()) == {"metadata": {"name": "api"}}
        assert handler_module._as_plain_dict(_WeirdInstance()) == {"kind": "Service"}
        assert handler_module._as_plain_dict([("items", [])]) == {"items": []}

    def test_as_plain_dict_rejects_non_mappings(self, handler_module):
        with pytest.raises(TypeError, match="Kubernetes response is not a mapping: int"):
            handler_module._as_plain_dict(42)

    def test_condition_status_accepts_booleans_and_strings(self, handler_module):
        assert handler_module._condition_matches({"status": True}, "True") is True
        assert handler_module._condition_matches({"status": False}, "False") is True
        assert handler_module._condition_matches({"status": "true"}, "True") is True
        assert handler_module._condition_matches({"status": "Unknown"}, "True") is False

    def test_conditions_ignore_a_non_list_and_non_mapping_entries(self, handler_module):
        assert handler_module._conditions({"conditions": "Ready"}) == []
        assert handler_module._conditions({"conditions": ["x", {"type": "Ready"}]}) == [
            {"type": "Ready"}
        ]

    def test_required_condition_reports_the_last_matching_detail(self, handler_module):
        status = {
            "conditions": [
                {"type": "Ready", "status": "False", "reason": "Pending"},
                {"type": "Ready", "status": "False", "message": "waiting for nodes"},
            ]
        }

        assert handler_module._required_condition_failure(status, "Ready") == (
            "condition Ready is not True (waiting for nodes)"
        )
        assert handler_module._required_condition_failure({}, "Ready") == (
            "condition Ready is missing"
        )

    def test_generation_must_be_observed(self, handler_module):
        stale = {"metadata": {"generation": 4}, "status": {"observedGeneration": 3}}

        assert handler_module._generation_failure(stale) == (
            "generation not observed (generation=4, observedGeneration=3)"
        )
        assert handler_module._generation_failure({"metadata": {"generation": True}}) is not None
        assert (
            handler_module._generation_failure(
                {"metadata": {"generation": 2}, "status": {"observedGeneration": 2}}
            )
            is None
        )

    def test_replica_failure_rejects_unavailable_replicas(self, handler_module):
        status = {
            "replicas": 2,
            "updatedReplicas": 2,
            "readyReplicas": 2,
            "availableReplicas": 2,
            "unavailableReplicas": 1,
        }
        fields = ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas")

        assert handler_module._replica_failure(status, 2, fields) == "replicas unavailable (1)"

    def test_current_condition_failure_reports_current_stale_and_missing(self, handler_module):
        conditions = [
            {"type": "Accepted", "status": "False", "observedGeneration": 2, "reason": "Invalid"},
            {"type": "Programmed", "status": "True", "observedGeneration": 1},
        ]

        assert handler_module._current_condition_failure(conditions, "Accepted", 2, "Gateway") == (
            "Gateway condition Accepted is not True (Invalid)"
        )
        assert handler_module._current_condition_failure(
            conditions, "Programmed", 2, "Gateway"
        ) == ("Gateway condition Programmed is stale (generation=2, observedGeneration=1)")
        assert handler_module._current_condition_failure(conditions, "Ready", 2, "Gateway") == (
            "Gateway condition Ready is missing"
        )


def _gateway_condition(condition_type, generation, status="True"):
    return {"type": condition_type, "status": status, "observedGeneration": generation}


class TestGatewayApiReadiness:
    """Gateway API objects are ready only with current, listener- and parent-level evidence."""

    _GENERATION = 3

    @classmethod
    def _gateway(cls, **overrides):
        generation = cls._GENERATION
        resource = {
            "metadata": {
                "name": "gco-gateway",
                "namespace": "gco-system",
                "generation": generation,
            },
            "spec": {"listeners": [{"name": "https", "port": 443}, "garbage", {"port": 80}]},
            "status": {
                "conditions": [
                    _gateway_condition("Accepted", generation),
                    _gateway_condition("Programmed", generation),
                ],
                "addresses": [{"type": "Hostname", "value": "k8s-gco-abc.elb.amazonaws.com"}],
                "listeners": [
                    {
                        "name": "https",
                        "conditions": [
                            _gateway_condition("Accepted", generation),
                            _gateway_condition("ResolvedRefs", generation),
                            _gateway_condition("Programmed", generation),
                        ],
                    },
                    "garbage",
                ],
            },
        }
        for key, value in overrides.items():
            resource["status"][key] = value
        return resource

    @classmethod
    def _http_route(cls, **overrides):
        generation = cls._GENERATION
        parent_ref = {"name": "gco-gateway", "sectionName": "https"}
        resource = {
            "metadata": {"name": "gco-routes", "namespace": "gco-system", "generation": generation},
            "spec": {"parentRefs": [parent_ref, "garbage"]},
            "status": {
                "parents": [
                    {
                        "parentRef": {
                            "group": "gateway.networking.k8s.io",
                            "kind": "Gateway",
                            "namespace": "gco-system",
                            "name": "gco-gateway",
                            "sectionName": "https",
                        },
                        "conditions": [
                            _gateway_condition("Accepted", generation),
                            _gateway_condition("ResolvedRefs", generation),
                        ],
                    },
                    {"controllerName": "gateway.k8s.aws/alb"},
                ]
            },
        }
        for key, value in overrides.items():
            resource["status"][key] = value
        return resource

    def test_readiness_dispatches_gateway_kinds_and_requires_a_generation(self, handler_module):
        failure = handler_module._resource_readiness_failure("Gateway", {"metadata": {}})

        assert failure == "invalid metadata.generation (None)"

    def test_gateway_class_requires_a_current_accepted_condition(self, handler_module):
        accepted = {
            "metadata": {"generation": 2},
            "status": {"conditions": [_gateway_condition("Accepted", 2)]},
        }
        stale = {
            "metadata": {"generation": 2},
            "status": {"conditions": [_gateway_condition("Accepted", 1)]},
        }

        assert handler_module._gateway_api_readiness_failure("GatewayClass", accepted) is None
        assert handler_module._gateway_api_readiness_failure("GatewayClass", stale) == (
            "GatewayClass condition Accepted is stale (generation=2, observedGeneration=1)"
        )

    def test_fully_programmed_gateway_is_ready(self, handler_module):
        assert handler_module._gateway_api_readiness_failure("Gateway", self._gateway()) is None

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            (
                {"conditions": [_gateway_condition("Accepted", 3)]},
                "Gateway condition Programmed is missing",
            ),
            ({"addresses": []}, "Gateway has no address"),
            (
                {"addresses": [{"type": "Hostname", "value": "  "}, "garbage"]},
                "Gateway has no address",
            ),
            ({"listeners": {}}, "Gateway listener status is missing"),
            ({"listeners": [{"name": "http"}]}, "Gateway listener 'https' status is missing"),
            (
                {"listeners": [{"name": "https", "conditions": "Ready"}]},
                "Gateway listener 'https' conditions are missing",
            ),
            (
                {
                    "listeners": [
                        {
                            "name": "https",
                            "conditions": [
                                "garbage",
                                _gateway_condition("Accepted", 3),
                                _gateway_condition("ResolvedRefs", 3, status="False"),
                            ],
                        }
                    ]
                },
                "Gateway listener 'https' condition ResolvedRefs is not True (status is not True)",
            ),
        ],
        ids=[
            "not-programmed",
            "no-address",
            "blank-address",
            "listener-status-not-a-list",
            "intended-listener-missing",
            "listener-conditions-not-a-list",
            "listener-condition-false",
        ],
    )
    def test_gateway_failures_name_the_missing_evidence(self, handler_module, overrides, message):
        resource = self._gateway(**overrides)

        assert handler_module._gateway_api_readiness_failure("Gateway", resource) == message

    def test_http_route_with_an_accepted_intended_parent_is_ready(self, handler_module):
        assert (
            handler_module._gateway_api_readiness_failure("HTTPRoute", self._http_route()) is None
        )

    def test_http_route_parent_ref_defaults_fill_group_kind_and_namespace(self, handler_module):
        """A parentRef omitting group/kind/namespace matches a fully qualified status entry."""
        route = self._http_route()
        route["status"]["parents"][0]["parentRef"] = {"name": "gco-gateway", "sectionName": "https"}

        assert handler_module._gateway_api_readiness_failure("HTTPRoute", route) is None

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"parents": None}, "HTTPRoute parent status is missing"),
            (
                {"parents": []},
                "HTTPRoute intended parent ('gateway.networking.k8s.io', 'Gateway', 'gco-system', "
                "'gco-gateway', 'https') status is missing",
            ),
            (
                {
                    "parents": [
                        {
                            "parentRef": {"name": "gco-gateway", "sectionName": "https"},
                            "conditions": {"type": "Accepted"},
                        }
                    ]
                },
                "HTTPRoute intended parent ('gateway.networking.k8s.io', 'Gateway', 'gco-system', "
                "'gco-gateway', 'https') conditions are missing",
            ),
            (
                {
                    "parents": [
                        {
                            "parentRef": {"name": "gco-gateway", "sectionName": "https"},
                            "conditions": [
                                _gateway_condition("Accepted", 3),
                                {
                                    "type": "ResolvedRefs",
                                    "status": "False",
                                    "observedGeneration": 3,
                                    "message": "backend Service not found",
                                },
                            ],
                        }
                    ]
                },
                "HTTPRoute parent ('gateway.networking.k8s.io', 'Gateway', 'gco-system', "
                "'gco-gateway', 'https') condition ResolvedRefs is not True "
                "(backend Service not found)",
            ),
        ],
        ids=[
            "parents-not-a-list",
            "intended-parent-missing",
            "parent-conditions-not-a-list",
            "parent-condition-false",
        ],
    )
    def test_http_route_failures_name_the_intended_parent(self, handler_module, overrides, message):
        resource = self._http_route(**overrides)

        assert handler_module._gateway_api_readiness_failure("HTTPRoute", resource) == message

    def test_non_gateway_kinds_have_no_gateway_readiness_contract(self, handler_module):
        resource = {"metadata": {"generation": 1}}

        assert handler_module._gateway_api_readiness_failure("ConfigMap", resource) is None


class TestResourceReadinessFailures:
    """Per-kind readiness reasons are actionable and name the offending field."""

    def test_terminating_object_is_never_ready(self, handler_module):
        resource = {"metadata": {"deletionTimestamp": "2026-09-05T10:00:00Z"}}

        assert handler_module._resource_readiness_failure("ConfigMap", resource) == (
            "object is terminating since 2026-09-05T10:00:00Z"
        )

    def test_explicit_false_ready_or_available_condition_fails_any_kind(self, handler_module):
        resource = {
            "status": {
                "conditions": [
                    {
                        "type": "Available",
                        "status": "False",
                        "message": "MinimumReplicasUnavailable",
                    }
                ]
            }
        }

        assert handler_module._resource_readiness_failure("Deployment", resource) == (
            "condition Available is False (MinimumReplicasUnavailable)"
        )

    @pytest.mark.parametrize(
        ("kind", "resource", "message"),
        [
            (
                "Deployment",
                {"metadata": {"generation": 2}, "status": {"observedGeneration": 1}},
                "generation not observed (generation=2, observedGeneration=1)",
            ),
            (
                "StatefulSet",
                {
                    "metadata": {"generation": 1},
                    "spec": {"replicas": "two"},
                    "status": {"observedGeneration": 1},
                },
                "invalid desired replica count (two)",
            ),
            (
                "DaemonSet",
                {"metadata": {"generation": 5}, "status": {"observedGeneration": 4}},
                "generation not observed (generation=5, observedGeneration=4)",
            ),
            (
                "DaemonSet",
                {"metadata": {"generation": 1}, "status": {"observedGeneration": 1}},
                "invalid desiredNumberScheduled (None)",
            ),
            (
                "DaemonSet",
                {
                    "metadata": {"generation": 1},
                    "status": {
                        "observedGeneration": 1,
                        "desiredNumberScheduled": 2,
                        "currentNumberScheduled": 2,
                        "updatedNumberScheduled": 2,
                        "numberReady": 1,
                    },
                },
                "replicas not converged (numberReady=1, desired=2)",
            ),
            (
                "Job",
                {"status": {"conditions": [{"type": "Failed", "status": "True"}]}},
                "condition Failed is True",
            ),
            (
                "Job",
                {"status": {"conditions": [{"type": "Complete", "status": "False"}]}},
                "condition Complete is not True (status is not True)",
            ),
            (
                "PersistentVolumeClaim",
                {"status": {"phase": "Pending"}},
                "PVC phase is 'Pending', expected 'Bound'",
            ),
            (
                "PersistentVolume",
                {"status": {"phase": "Released"}},
                "PV phase is 'Released', expected 'Bound' or 'Available'",
            ),
            (
                "HorizontalPodAutoscaler",
                {"status": {"conditions": [{"type": "AbleToScale", "status": "True"}]}},
                "condition ScalingActive is missing",
            ),
            (
                "PodDisruptionBudget",
                {"metadata": {"generation": 2}, "status": {"observedGeneration": 1}},
                "generation not observed (generation=2, observedGeneration=1)",
            ),
            (
                "PodDisruptionBudget",
                {
                    "metadata": {"generation": 1},
                    "status": {"observedGeneration": 1, "currentHealthy": 2},
                },
                "invalid PDB health (currentHealthy=2, desiredHealthy=None)",
            ),
            (
                "PodDisruptionBudget",
                {
                    "metadata": {"generation": 1},
                    "status": {"observedGeneration": 1, "currentHealthy": 1, "desiredHealthy": 2},
                },
                "PDB health below target (currentHealthy=1, desiredHealthy=2)",
            ),
            ("Certificate", {"metadata": {}, "status": {}}, "invalid metadata.generation (None)"),
        ],
        ids=[
            "deployment-stale-generation",
            "statefulset-invalid-replicas",
            "daemonset-stale-generation",
            "daemonset-missing-desired",
            "daemonset-not-converged",
            "job-failed",
            "job-incomplete",
            "pvc-pending",
            "pv-released",
            "hpa-missing-condition",
            "pdb-stale-generation",
            "pdb-invalid-health",
            "pdb-below-target",
            "certificate-no-generation",
        ],
    )
    def test_each_kind_reports_its_unready_reason(self, handler_module, kind, resource, message):
        assert handler_module._resource_readiness_failure(kind, resource) == message

    @pytest.mark.parametrize(
        ("conditions", "message"),
        [
            (
                [{"type": "Synced", "status": "True", "observedGeneration": 2}],
                None,
            ),
            (
                [{"type": "Synced", "status": "True", "observedGeneration": 1}],
                "Bundle condition Synced is stale (generation=2, observedGeneration=1)",
            ),
            (
                [
                    {
                        "type": "Synced",
                        "status": "False",
                        "reason": "SourceNotFound",
                        "message": 'Bundle source was not found: secret "gco-internal-ca-source"',
                        "observedGeneration": 2,
                    }
                ],
                "Bundle condition Synced is not True "
                '(Bundle source was not found: secret "gco-internal-ca-source")',
            ),
            # A Ready condition is not what trust-manager reports.
            (
                [{"type": "Ready", "status": "True", "observedGeneration": 2}],
                "Bundle condition Synced is missing",
            ),
        ],
        ids=["synced", "stale", "source-missing", "no-synced-condition"],
    )
    def test_a_bundle_is_ready_once_trust_manager_synced_its_current_spec(
        self, handler_module, conditions, message
    ):
        resource = {"metadata": {"generation": 2}, "status": {"conditions": conditions}}
        assert handler_module._resource_readiness_failure("Bundle", resource) == message

    def test_a_bundle_needs_a_generation(self, handler_module):
        assert handler_module._resource_readiness_failure(
            "Bundle", {"metadata": {"generation": True}, "status": {}}
        ) == ("invalid metadata.generation (True)")


class TestServiceEndpointEvidence:
    """Selector-backed Services need one ready, nonterminating EndpointSlice endpoint."""

    @staticmethod
    def _planned(spec, annotations=None):
        metadata = {"name": "api", "namespace": "gco-system"}
        if annotations:
            metadata["annotations"] = annotations
        return {
            "namespace": "gco-system",
            "name": "api",
            "document": {"apiVersion": "v1", "kind": "Service", "metadata": metadata, "spec": spec},
        }

    @staticmethod
    def _dynamic(items):
        dynamic_client = MagicMock()
        dynamic_client.resources.get.return_value.get.return_value = {"items": items}
        return dynamic_client

    def test_selectorless_service_has_no_endpoint_contract(self, handler_module):
        dynamic_client = MagicMock()
        planned = self._planned({"type": "ExternalName", "externalName": "example.invalid"})

        assert handler_module._service_endpoint_failure(dynamic_client, {}, planned) is None
        dynamic_client.resources.get.assert_not_called()

    def test_items_must_be_a_list(self, handler_module):
        dynamic_client = self._dynamic(None)
        planned = self._planned({"selector": {"app": "api"}})

        assert handler_module._service_endpoint_failure(dynamic_client, {}, planned) == (
            "EndpointSlice response does not contain an items list"
        )

    def test_terminating_slices_and_malformed_entries_are_skipped(self, handler_module):
        items = [
            {
                "metadata": {"deletionTimestamp": "2026-09-05T10:00:00Z"},
                "endpoints": [{"conditions": {"ready": True}}],
            },
            {"metadata": {}, "endpoints": "garbage"},
            {"metadata": {}, "endpoints": ["garbage", {"conditions": "garbage"}]},
            {"metadata": {}, "endpoints": [{"conditions": {"ready": False}}]},
        ]
        planned = self._planned({"selector": {"app": "api"}})

        failure = handler_module._service_endpoint_failure(self._dynamic(items), {}, planned)
        assert (
            failure == "selector-backed Service has no ready, nonterminating EndpointSlice endpoint"
        )

        items.append({"metadata": {}, "endpoints": [{"conditions": {"ready": True}}]})
        dynamic_client = self._dynamic(items)
        assert handler_module._service_endpoint_failure(dynamic_client, {}, planned) is None
        dynamic_client.resources.get.return_value.get.assert_called_once_with(
            namespace="gco-system", label_selector="kubernetes.io/service-name=api"
        )

    def test_certificate_without_a_secret_name_is_not_ready(self, handler_module):
        dynamic_client = MagicMock()

        failure = handler_module._certificate_secret_failure(
            dynamic_client, {}, {"namespace": "gco-system"}, {"spec": {"issuerRef": {"name": "x"}}}
        )

        assert failure == "Certificate spec.secretName is missing"
        dynamic_client.resources.get.assert_not_called()


class TestManifestValidationEdgeCases:
    """validate_manifests bounds its report and classifies every failure type."""

    def test_certificate_validation_reads_the_issued_secret(self, handler_module, tmp_path):
        (tmp_path / "post-helm-tls.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "cert-manager.io/v1",
                    "kind": "Certificate",
                    "metadata": {"name": "api-tls", "namespace": "gco-system"},
                    "spec": {"secretName": "api-tls", "issuerRef": {"name": "gco-issuer"}},
                }
            )
        )
        live_objects = {
            ("cert-manager.io/v1", "Certificate", "gco-system", "api-tls"): {
                "metadata": {"generation": 1},
                "spec": {"secretName": "api-tls"},
                "status": {"conditions": [_gateway_condition("Ready", 1)]},
            },
            ("v1", "Secret", "gco-system", "api-tls"): {
                "data": {"tls.crt": "Y2VydA==", "tls.key": "a2V5"}
            },
        }

        result, dynamic_client = _validate_with_fake_dynamic(handler_module, tmp_path, live_objects)

        assert result["ValidatedCount"] == 1
        discovered = {entry.kwargs["kind"] for entry in dynamic_client.resources.get.call_args_list}
        assert discovered == {"Certificate", "Secret"}

    def test_failure_report_is_bounded_and_reuses_discovered_resources(
        self, handler_module, tmp_path
    ):
        count = handler_module._MAX_VALIDATION_FAILURES + 2
        documents = [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": f"cm-{i}", "namespace": "d"},
            }
            for i in range(count)
        ]
        (tmp_path / "10-many.yaml").write_text(yaml.safe_dump_all(documents))

        with pytest.raises(RuntimeError) as error:
            _validate_with_fake_dynamic(handler_module, tmp_path, {})

        message = str(error.value)
        assert message.startswith(f"Manifest validation failed: validated=0 expected={count};")
        assert message.count("Kubernetes API error 404") == handler_module._MAX_VALIDATION_FAILURES
        assert message.endswith("; ... 2 additional failure(s)")

    def test_missing_api_resource_and_unexpected_errors_are_classified(
        self, handler_module, tmp_path
    ):
        documents = [
            {
                "apiVersion": "kueue.x-k8s.io/v1beta2",
                "kind": "ResourceFlavor",
                "metadata": {"name": "gco-default-flavor"},
            },
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "odd", "namespace": "d"},
            },
        ]
        (tmp_path / "post-helm-mixed.yaml").write_text(yaml.safe_dump_all(documents))
        dynamic_client = MagicMock()
        odd_resource = MagicMock()
        odd_resource.get.return_value = 42
        dynamic_client.resources.get.side_effect = [
            handler_module.ResourceNotFoundError("resourceflavors not registered"),
            odd_resource,
        ]

        with (
            patch.object(handler_module, "configure_k8s_client"),
            patch.object(handler_module.dynamic, "DynamicClient", return_value=dynamic_client),
            patch.object(handler_module.client, "ApiClient", return_value=MagicMock()),
            pytest.raises(RuntimeError) as error,
        ):
            handler_module.validate_manifests("cluster", "us-east-1", str(tmp_path), {})

        message = str(error.value)
        assert (
            "kueue.x-k8s.io/v1beta2/ResourceFlavor/<cluster>/gco-default-flavor "
            "[post-helm:post-helm-mixed.yaml]: object or API resource not found "
            "(resourceflavors not registered)"
        ) in message
        assert (
            "v1/ConfigMap/d/odd [post-helm:post-helm-mixed.yaml]: validation error "
            "(Kubernetes response is not a mapping: int)"
        ) in message


class TestPhaseStatusRecording:
    """Convergence phase status is a best-effort SSM write keyed by project and region."""

    def test_writes_a_json_parameter_when_configured(self, handler_module):
        ssm = MagicMock()

        with (
            patch.dict(os.environ, {"PROJECT_NAME": "gco", "REGION": "us-east-1"}),
            patch.object(handler_module.boto3, "client", return_value=ssm) as boto_client,
            patch.object(handler_module.time, "time", return_value=1_757_000_000.7),
        ):
            handler_module._record_phase_status("base-manifests", "applied", "applied=40 " * 200)

        boto_client.assert_called_once_with("ssm")
        kwargs = ssm.put_parameter.call_args.kwargs
        assert kwargs["Name"] == "/gco/addons/us-east-1/base-manifests"
        assert kwargs["Type"] == "String"
        assert kwargs["Overwrite"] is True
        value = json.loads(kwargs["Value"])
        assert value["phase"] == "base-manifests"
        assert value["status"] == "applied"
        assert value["updated_at"] == 1_757_000_000
        assert len(value["message"]) == 1024

    def test_unconfigured_environment_is_a_noop(self, handler_module):
        environment = {k: v for k, v in os.environ.items() if k not in ("PROJECT_NAME", "REGION")}

        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(handler_module.boto3, "client") as boto_client,
        ):
            handler_module._record_phase_status("base-manifests", "applied", "ok")

        boto_client.assert_not_called()

    def test_ssm_failures_are_swallowed(self, handler_module):
        ssm = MagicMock()
        ssm.put_parameter.side_effect = RuntimeError("AccessDeniedException")

        with (
            patch.dict(os.environ, {"PROJECT_NAME": "gco", "REGION": "us-east-1"}),
            patch.object(handler_module.boto3, "client", return_value=ssm),
        ):
            handler_module._record_phase_status("post-helm-manifests", "failed", "boom")

        ssm.put_parameter.assert_called_once()


class TestHandleTaskFailurePaths:
    """Every task action records a failed phase status before the error escapes."""

    _EVENT = {"ClusterName": "gco-us-east-1", "Region": "us-east-1"}

    def test_gateway_teardown_failure_is_recorded_then_raised(self, handler_module):
        with (
            patch.object(
                handler_module,
                "_delete_gateway_resources",
                side_effect=RuntimeError("timed out waiting"),
            ),
            patch.object(handler_module, "_record_phase_status") as record,
            pytest.raises(RuntimeError, match="timed out waiting"),
        ):
            handler_module.handle_task({**self._EVENT, "Action": "delete_gateway_resources"})

        record.assert_called_once_with("gateway-teardown", "failed", "timed out waiting")

    def test_unknown_action_is_rejected(self, handler_module):
        with pytest.raises(ValueError, match="Unsupported task action: reboot"):
            handler_module.handle_task({**self._EVENT, "Action": "reboot"})

    def test_apply_exception_is_recorded_then_raised(self, handler_module):
        with (
            patch.object(
                handler_module,
                "apply_manifests",
                side_effect=ValueError("Manifest planning failed: bad"),
            ),
            patch.object(handler_module, "_record_phase_status") as record,
            pytest.raises(ValueError, match="planning failed"),
        ):
            handler_module.handle_task({**self._EVENT, "Action": "apply_manifests"})

        record.assert_called_once_with("base-manifests", "failed", "Manifest planning failed: bad")

    def test_apply_count_mismatch_is_recorded_then_raised(self, handler_module):
        with (
            patch.object(
                handler_module,
                "apply_manifests",
                return_value={"AppliedCount": 3, "ExpectedCount": 4, "FailedCount": 0},
            ),
            patch.object(handler_module, "_record_phase_status") as record,
            pytest.raises(RuntimeError, match="apply count mismatch: applied=3 expected=4"),
        ):
            handler_module.handle_task(
                {**self._EVENT, "Action": "apply_manifests", "PostHelm": "true"}
            )

        record.assert_called_once_with(
            "post-helm-manifests", "failed", "apply count mismatch: applied=3 expected=4"
        )


class TestLambdaHandlerDelete:
    """Stack deletion always reports SUCCESS so CloudFormation never gets stuck."""

    @staticmethod
    def _event(properties):
        return {
            "RequestType": "Delete",
            "StackId": "arn:aws:cloudformation:us-east-1:123456789012:stack/gco/abc",
            "RequestId": "req-1",
            "LogicalResourceId": "KubectlApply",
            "PhysicalResourceId": "kubectl-KubectlApply",
            "ResponseURL": "https://example.invalid/response",
            "ResourceProperties": properties,
        }

    @pytest.mark.parametrize("skip_deletion", ["true", "false"])
    def test_delete_reports_deleted_without_touching_the_cluster(
        self, handler_module, caplog, skip_deletion
    ):
        event = self._event(
            {"ClusterName": "c", "Region": "us-east-1", "SkipDeletionOnStackDelete": skip_deletion}
        )

        with (
            patch.object(handler_module, "apply_manifests") as apply,
            patch.object(handler_module, "send_response") as send,
            caplog.at_level(logging.INFO),
        ):
            handler_module.lambda_handler(event, MagicMock())

        apply.assert_not_called()
        send.assert_called_once()
        assert send.call_args.args[2:] == (
            handler_module.SUCCESS,
            {"Status": "Deleted"},
            "kubectl-KubectlApply",
        )
        assert ("Skipping deletion" in caplog.text) is (skip_deletion == "true")

    def test_delete_forces_success_when_the_event_is_malformed(self, handler_module):
        event = self._event({"Region": "us-east-1"})

        with patch.object(handler_module, "send_response") as send:
            handler_module.lambda_handler(event, MagicMock())

        send.assert_called_once()
        assert send.call_args.args[2:] == (
            handler_module.SUCCESS,
            {"Status": "Forced success on delete"},
            "kubectl-KubectlApply",
        )

    def test_unrecognized_request_type_fails_the_resource_without_applying(self, handler_module):
        """A RequestType other than Create/Update/Delete gets a FAILED callback.

        CloudFormation never sends one, but if it did, staying silent would
        leave the stack waiting on this resource until its timeout.
        """
        event = {**self._event({"ClusterName": "c", "Region": "us-east-1"}), "RequestType": "Read"}
        context = MagicMock()

        with (
            patch.object(handler_module, "apply_manifests") as apply,
            patch.object(handler_module, "send_response") as send,
        ):
            handler_module.lambda_handler(event, context)

        apply.assert_not_called()
        send.assert_called_once_with(
            event,
            context,
            handler_module.FAILED,
            {},
            event["PhysicalResourceId"],
            "Unsupported RequestType: Read",
        )


from kubernetes.client.rest import ApiException  # noqa: E402  (test-local import, see above)


class TestGeneratedSecrets:
    """Secrets annotated gco.io/generate-keys get in-cluster random values.

    The Slurm accounting database password
    (29-slurm-accounting-db.yaml) is the first consumer: the manifest
    ships no data for the listed keys, the applier fills them when it creates
    the Secret, and a redeploy never rotates them behind the database's back.
    """

    @staticmethod
    def _secret(keys: str | None, **fields):
        document = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": "db-creds", "namespace": _APPLY_NAMESPACE, "annotations": {}},
            "type": "Opaque",
            **fields,
        }
        if keys is not None:
            document["metadata"]["annotations"]["gco.io/generate-keys"] = keys
        return document

    def test_unannotated_secret_lists_no_generated_keys(self, handler_module):
        assert handler_module._generated_secret_keys(self._secret(None)) == []
        assert handler_module._generated_secret_keys({"kind": "Secret"}) == []
        assert handler_module._generated_secret_keys(self._secret("  ")) == []
        assert handler_module._generated_secret_keys(
            self._secret(" password , root-password ,")
        ) == [
            "password",
            "root-password",
        ]

    def test_shipping_a_value_for_a_generated_key_is_rejected(self, handler_module):
        with pytest.raises(ValueError, match=r"generated key\(s\) \['password'\].*also ships"):
            handler_module._generated_secret_keys(
                self._secret("password", stringData={"password": "x"})
            )
        with pytest.raises(ValueError, match=r"\['root-password'\]"):
            handler_module._generated_secret_keys(
                self._secret("password,root-password", data={"root-password": "eA=="})
            )

    def test_new_secret_is_created_with_random_values(self, handler_module, tmp_path):
        document = self._secret("password,root-password")
        (tmp_path / "10-secret.yaml").write_text(yaml.safe_dump(document))
        with patch("handler.client") as mock_client:
            api = mock_client.CoreV1Api.return_value
            api.read_namespaced_secret.side_effect = ApiException(status=404)
            result = _apply_base_pass(handler_module, tmp_path)
        assert (result["AppliedCount"], result["FailedCount"]) == (1, 0)
        ((namespace,), kwargs) = api.create_namespaced_secret.call_args
        assert namespace == _APPLY_NAMESPACE
        body = kwargs["body"]
        generated = body["stringData"]
        assert set(generated) == {"password", "root-password"}
        assert all(len(value) >= 40 for value in generated.values())
        assert generated["password"] != generated["root-password"]
        # The manifest itself stays credential-free.
        assert "stringData" not in document
        api.patch_namespaced_secret.assert_not_called()

    def test_existing_secret_is_left_untouched(self, handler_module, tmp_path):
        document = self._secret("password,root-password")
        (tmp_path / "10-secret.yaml").write_text(yaml.safe_dump(document))
        with patch("handler.client") as mock_client:
            api = mock_client.CoreV1Api.return_value
            api.read_namespaced_secret.return_value = SimpleNamespace(
                data={"password": "YQ==", "root-password": "Yg=="}
            )
            result = _apply_base_pass(handler_module, tmp_path)
        assert (result["AppliedCount"], result["FailedCount"]) == (1, 0)
        api.create_namespaced_secret.assert_not_called()
        api.patch_namespaced_secret.assert_not_called()

    def test_only_missing_generated_keys_are_added(self, handler_module, tmp_path):
        document = self._secret("password,root-password")
        (tmp_path / "10-secret.yaml").write_text(yaml.safe_dump(document))
        with patch("handler.client") as mock_client:
            api = mock_client.CoreV1Api.return_value
            api.read_namespaced_secret.return_value = SimpleNamespace(data={"password": "YQ=="})
            result = _apply_base_pass(handler_module, tmp_path)
        assert (result["AppliedCount"], result["FailedCount"]) == (1, 0)
        api.create_namespaced_secret.assert_not_called()
        ((name, namespace), kwargs) = api.patch_namespaced_secret.call_args
        assert (name, namespace) == ("db-creds", _APPLY_NAMESPACE)
        assert set(kwargs["body"]["stringData"]) == {"root-password"}

    def test_existing_secret_without_data_gets_every_key(self, handler_module):
        api = MagicMock()
        api.read_namespaced_secret.return_value = SimpleNamespace(data=None)
        handler_module._apply_generated_secret(
            api, self._secret("password"), _APPLY_NAMESPACE, "db-creds", ["password"]
        )
        assert set(api.patch_namespaced_secret.call_args.kwargs["body"]["stringData"]) == {
            "password"
        }

    def test_read_errors_other_than_not_found_propagate(self, handler_module, tmp_path):
        document = self._secret("password")
        (tmp_path / "10-secret.yaml").write_text(yaml.safe_dump(document))
        with patch("handler.client") as mock_client:
            api = mock_client.CoreV1Api.return_value
            api.read_namespaced_secret.side_effect = ApiException(status=500)
            result = _apply_base_pass(handler_module, tmp_path)
        assert (result["AppliedCount"], result["FailedCount"]) == (0, 1)
        api.create_namespaced_secret.assert_not_called()

    def test_accounting_db_manifest_generates_both_database_passwords(self, handler_module):
        manifests_dir = (
            Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple" / "manifests"
        )
        documents = _parse_manifest_documents(manifests_dir / "29-slurm-accounting-db.yaml")
        (secret,) = [doc for doc in documents if doc["kind"] == "Secret"]
        assert handler_module._generated_secret_keys(secret) == ["password", "root-password"]
        assert "data" not in secret and "stringData" not in secret
        (statefulset,) = [doc for doc in documents if doc["kind"] == "StatefulSet"]
        env = statefulset["spec"]["template"]["spec"]["containers"][0]["env"]
        refs = {
            item["name"]: item["valueFrom"]["secretKeyRef"] for item in env if "valueFrom" in item
        }
        assert refs["MARIADB_PASSWORD"] == {"name": secret["metadata"]["name"], "key": "password"}
        assert refs["MARIADB_ROOT_PASSWORD"] == {
            "name": secret["metadata"]["name"],
            "key": "root-password",
        }
        assert statefulset["spec"]["persistentVolumeClaimRetentionPolicy"] == {
            "whenDeleted": "Delete",
            "whenScaled": "Retain",
        }
