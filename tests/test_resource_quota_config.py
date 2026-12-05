"""
End-to-end tests that cdk.json resource quota values flow into the Kubernetes
manifests applied on the cluster; every manifest placeholder has a replacement
in the stack sources, and every replacement token the sources render is read by
a manifest or a Helm installer file; every setting the queue processor reads
that the REST Deployment sets is set on the SQS ScaledJob too (`YAML_MAX_DEPTH`
from the REST Deployment's own `{{MP_YAML_MAX_DEPTH}}` token, and the finished
record retention both paths' `JobStore` reads from one token).

Replays the kubectl-applier Lambda's {{MP_*}} and {{QP_*}} placeholder
substitutions against 31-manifest-processor.yaml and
post-helm-sqs-consumer.yaml, then asserts the rendered output contains
the expected `value: "..."` env var entries and no leftover
placeholders. Complementary assertions check that the raw manifests
still carry the placeholder tokens so they're wired into the pipeline.
"""

import re
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from tests._regional_stack_sources import REGIONAL_STACK_SOURCES


class TestResourceQuotaTemplateVars:
    """Verify resource quota template variables are replaced in manifests."""

    def test_manifest_processor_quotas_replaced(self):
        """Simulates the kubectl-applier replacement and verifies env vars are set."""
        from pathlib import Path

        content = Path(
            "lambda/kubectl-applier-simple/manifests/31-manifest-processor.yaml"
        ).read_text()

        # Simulate the replacements the CDK stack would produce
        replacements = {
            "{{MP_MAX_CPU_PER_MANIFEST}}": "96",
            "{{MP_MAX_MEMORY_PER_MANIFEST}}": "192Gi",
            "{{MP_MAX_GPU_PER_MANIFEST}}": "8",
            "{{MP_REQUIRE_ACCELERATOR_TOLERATION}}": "true",
            "{{MP_MAX_REQUEST_BODY_BYTES}}": "1048576",
            "{{MP_VALIDATION_ENABLED}}": "true",
            "{{MP_YAML_MAX_DEPTH}}": "50",
            "{{MP_BLOCK_PRIVILEGED}}": "true",
            "{{MP_BLOCK_PRIVILEGE_ESCALATION}}": "true",
            "{{MP_BLOCK_HOST_NETWORK}}": "true",
            "{{MP_BLOCK_HOST_PID}}": "true",
            "{{MP_BLOCK_HOST_IPC}}": "true",
            "{{MP_BLOCK_HOST_PATH}}": "true",
            "{{MP_BLOCK_ADDED_CAPABILITIES}}": "true",
            "{{MP_BLOCK_RUN_AS_ROOT}}": "false",
            "{{MP_ALLOWED_NAMESPACES}}": "gco-jobs",
            "{{MP_ALLOWED_KINDS}}": (
                "Job,CronJob,Deployment,StatefulSet,DaemonSet,Service,ConfigMap,Pod"
            ),
            # Image registry allowlist — augmented with the project's own
            # ECR registry hostnames in regional_stack.py via
            # ``_augment_trusted_registries_with_project_ecr``. The test
            # only needs the rendered substitution to be a non-empty
            # string; the augmentation itself is covered by
            # tests/test_trusted_registries_augmentation.py.
            "{{MP_TRUSTED_REGISTRIES}}": "docker.io,public.ecr.aws,123456789012.dkr.ecr.us-east-2.amazonaws.com",
            "{{MP_TRUSTED_DOCKERHUB_ORGS}}": "nvidia,pytorch",
            # Sizing (cdk.json manifest_processor.replicas / resource_limits /
            # autoscaling) renders into the Deployment itself, not env vars.
            "{{MP_REPLICAS}}": "4",
            "{{MP_CPU_LIMIT}}": "1500m",
            "{{MP_MEMORY_LIMIT}}": "3Gi",
            "{{MP_HPA_CONTROLS_REPLICAS}}": "false",
            "{{MANIFEST_PROCESSOR_IMAGE}}": "example.invalid/manifest-processor:test",
        }
        for key, value in replacements.items():
            content = content.replace(key, value)

        # After replacement, the rendered manifest should contain the values
        assert 'value: "96"' in content
        assert 'value: "192Gi"' in content
        assert 'value: "8"' in content
        # And no unreplaced MP_ placeholders
        assert "{{MP_" not in content
        deployment = next(doc for doc in yaml.safe_load_all(content) if doc["kind"] == "Deployment")
        assert deployment["spec"]["replicas"] == 4
        assert deployment["metadata"]["annotations"] == {"gco.aws/hpa-controls-replicas": "false"}
        application = deployment["spec"]["template"]["spec"]["containers"][0]
        assert application["resources"]["limits"] == {"cpu": "1500m", "memory": "3Gi"}

    def test_queue_processor_quotas_replaced(self):
        """Simulates the kubectl-applier replacement and verifies env vars are set."""
        from pathlib import Path

        content = Path(
            "lambda/kubectl-applier-simple/manifests/post-helm-sqs-consumer.yaml"
        ).read_text()

        replacements = {
            "{{QP_ALLOWED_NAMESPACES}}": "gco-jobs",
            "{{QP_ALLOWED_KINDS}}": (
                "Job,CronJob,Deployment,StatefulSet,DaemonSet,Service,ConfigMap,Pod"
            ),
            "{{QP_MAX_CPU_PER_MANIFEST}}": "48",
            "{{QP_MAX_MEMORY_PER_MANIFEST}}": "128Gi",
            "{{QP_MAX_GPU_PER_MANIFEST}}": "4",
        }
        for key, value in replacements.items():
            content = content.replace(key, value)

        assert 'value: "gco-jobs"' in content
        assert (
            'value: "Job,CronJob,Deployment,StatefulSet,DaemonSet,Service,ConfigMap,Pod"' in content
        )
        assert 'value: "48"' in content
        assert 'value: "128Gi"' in content
        assert 'value: "4"' in content
        assert "{{QP_MAX_CPU" not in content
        assert "{{QP_MAX_MEMORY" not in content
        assert "{{QP_MAX_GPU" not in content


class TestManifestProcessorEnvVars:
    """Verify the manifest processor K8s manifest has resource quota env vars."""

    @pytest.fixture
    def manifest_content(self):
        path = Path("lambda/kubectl-applier-simple/manifests/31-manifest-processor.yaml")
        return path.read_text()

    def test_has_max_cpu_env(self, manifest_content):
        assert "MAX_CPU_PER_MANIFEST" in manifest_content
        assert "{{MP_MAX_CPU_PER_MANIFEST}}" in manifest_content

    def test_has_max_memory_env(self, manifest_content):
        assert "MAX_MEMORY_PER_MANIFEST" in manifest_content
        assert "{{MP_MAX_MEMORY_PER_MANIFEST}}" in manifest_content

    def test_has_max_gpu_env(self, manifest_content):
        assert "MAX_GPU_PER_MANIFEST" in manifest_content
        assert "{{MP_MAX_GPU_PER_MANIFEST}}" in manifest_content

    def test_has_shared_namespace_and_kind_policy_env(self, manifest_content):
        assert 'value: "{{MP_ALLOWED_NAMESPACES}}"' in manifest_content
        assert 'value: "{{MP_ALLOWED_KINDS}}"' in manifest_content

    def test_has_validation_enabled_env(self, manifest_content):
        assert 'value: "{{MP_VALIDATION_ENABLED}}"' in manifest_content


class TestQueueProcessorEnvVars:
    """Verify the queue processor K8s manifest has resource quota env vars."""

    @pytest.fixture
    def manifest_content(self):
        path = Path("lambda/kubectl-applier-simple/manifests/post-helm-sqs-consumer.yaml")
        return path.read_text()

    def test_has_max_cpu_env(self, manifest_content):
        assert "MAX_CPU_PER_MANIFEST" in manifest_content
        assert "{{QP_MAX_CPU_PER_MANIFEST}}" in manifest_content

    def test_has_max_memory_env(self, manifest_content):
        assert "MAX_MEMORY_PER_MANIFEST" in manifest_content
        assert "{{QP_MAX_MEMORY_PER_MANIFEST}}" in manifest_content

    def test_has_max_gpu_env(self, manifest_content):
        assert "MAX_GPU_PER_MANIFEST" in manifest_content
        assert "{{QP_MAX_GPU_PER_MANIFEST}}" in manifest_content

    def test_has_shared_namespace_and_kind_policy_env(self, manifest_content):
        assert 'value: "{{QP_ALLOWED_NAMESPACES}}"' in manifest_content
        assert 'value: "{{QP_ALLOWED_KINDS}}"' in manifest_content


_MANIFESTS = Path("lambda/kubectl-applier-simple/manifests")


def _workload_env(file_name: str) -> dict[str, str | None]:
    """``name -> value`` of the one workload container's env in a shipped manifest."""
    text = re.sub(
        r"\{\{[A-Z0-9_]+\}\}", lambda m: f'"{m.group(0)}"', (_MANIFESTS / file_name).read_text()
    )
    # Tokens already inside quotes became doubly quoted; undo that.
    text = text.replace('""{{', '"{{').replace('}}""', '}}"')
    (workload,) = [
        doc
        for doc in yaml.safe_load_all(text)
        if doc and doc.get("kind") in {"Deployment", "ScaledJob"}
    ]
    spec = workload["spec"]
    pod = (spec.get("jobTargetRef") or spec)["template"]["spec"]
    (container,) = [
        c for c in pod["containers"] if c["name"] in {"manifest-processor", "queue-processor"}
    ]
    return {item["name"]: item.get("value") for item in container["env"]}


def _queue_processor_env_names() -> set[str]:
    """Every environment variable gco/services/queue_processor.py reads by name."""
    import ast

    readers = {("environ", "get"), ("os", "getenv"), (None, "parse_boolean_environment")}
    names = set()
    tree = ast.parse(Path("gco/services/queue_processor.py").read_text())
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            owner = (
                func.value.attr
                if isinstance(func.value, ast.Attribute)
                else getattr(func.value, "id", None)
            )
            key = (owner, func.attr)
        else:
            key = (None, getattr(func, "id", None))
        first = node.args[0]
        if key in readers and isinstance(first, ast.Constant) and isinstance(first.value, str):
            names.add(first.value)
    return names


class TestSubmissionPathEnvParity:
    """The SQS consumer gets every setting it shares with the REST Deployment.

    The queue processor falls back to its built-in defaults for an unset
    variable, so a setting the REST Deployment renders from cdk.json but the
    ScaledJob omits silently diverges once an operator changes it.
    """

    def test_every_setting_both_processors_read_is_set_on_the_scaled_job(self):
        rest = _workload_env("31-manifest-processor.yaml")
        sqs = _workload_env("post-helm-sqs-consumer.yaml")
        shared = _queue_processor_env_names() & set(rest)
        assert {"YAML_MAX_DEPTH", "BLOCK_HOST_PATH", "MAX_GPU_PER_MANIFEST"} <= shared
        assert sorted(shared - set(sqs)) == []

    def test_yaml_max_depth_renders_from_the_rest_deployments_token(self):
        rest = _workload_env("31-manifest-processor.yaml")
        sqs = _workload_env("post-helm-sqs-consumer.yaml")
        assert sqs["YAML_MAX_DEPTH"] == rest["YAML_MAX_DEPTH"] == "{{MP_YAML_MAX_DEPTH}}"

    def test_both_writers_of_finished_records_get_one_retention(self):
        """JobStore reads it, not the queue processor, so the name check above misses it."""
        rest = _workload_env("31-manifest-processor.yaml")
        sqs = _workload_env("post-helm-sqs-consumer.yaml")
        assert (
            sqs["CENTRAL_QUEUE_RECORD_RETENTION_DAYS"]
            == rest["CENTRAL_QUEUE_RECORD_RETENTION_DAYS"]
            == "{{CENTRAL_QUEUE_RECORD_RETENTION_DAYS}}"
        )


class TestResourceQuotaErrorMessages:
    """Verify resource limit errors include specific details and hints."""

    @pytest.fixture
    def processor(self):
        from gco.services.manifest_processor import ManifestProcessor

        with patch("gco.services.manifest_processor.config"):
            return ManifestProcessor(
                cluster_id="test",
                region="us-east-1",
                config_dict={
                    "max_cpu_per_manifest": "10",
                    "max_memory_per_manifest": "32Gi",
                    "max_gpu_per_manifest": 4,
                    "allowed_namespaces": ["default", "gco-jobs"],
                    "validation_enabled": True,
                },
            )

    def _make_job(self, cpu="1", memory="1Gi", gpu="0"):
        return {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": "test", "namespace": "gco-jobs"},
            "spec": {
                "template": {
                    "spec": {
                        # A GPU request requires a matching toleration, so carry
                        # one; these tests exercise the resource caps, not the
                        # toleration rule.
                        "tolerations": [
                            {
                                "key": "nvidia.com/gpu",
                                "operator": "Exists",
                                "effect": "NoSchedule",
                            }
                        ],
                        "containers": [
                            {
                                "name": "main",
                                "image": "docker.io/python:3.12",
                                "resources": {
                                    "limits": {
                                        "cpu": cpu,
                                        "memory": memory,
                                        "nvidia.com/gpu": gpu,
                                    }
                                },
                            }
                        ],
                    }
                }
            },
        }

    def test_cpu_error_shows_values(self, processor):
        _, error = processor.validate_manifest(self._make_job(cpu="20"))
        assert "CPU" in error
        assert "20000m" in error
        assert "10000m" in error

    def test_memory_error_shows_values(self, processor):
        _, error = processor.validate_manifest(self._make_job(memory="64Gi"))
        assert "Memory" in error
        assert "64" in error
        assert "32" in error

    def test_gpu_error_shows_values(self, processor):
        _, error = processor.validate_manifest(self._make_job(gpu="8"))
        assert "GPU" in error
        assert "8" in error
        assert "4" in error

    def test_error_includes_cdk_hint(self, processor):
        _, error = processor.validate_manifest(self._make_job(cpu="20"))
        assert "cdk.json" in error

    def test_multiple_limits_exceeded(self, processor):
        _, error = processor.validate_manifest(self._make_job(cpu="20", memory="64Gi", gpu="8"))
        assert "CPU" in error
        assert "Memory" in error
        assert "GPU" in error

    def test_within_limits_passes(self, processor):
        valid, _ = processor.validate_manifest(self._make_job(cpu="4", memory="16Gi", gpu="2"))
        assert valid is True


# ── Template placeholder coverage (regression test) ─────────────────────
#
# Bug history: 31-manifest-processor.yaml introduced a {{MP_MAX_REQUEST_BODY_BYTES}}
# placeholder but the CDK stack's template_replacements dict was never
# updated to provide it. The kubectl-applier Lambda skips any manifest
# that still contains an unreplaced {{...}} placeholder (it treats that as
# "optional feature not enabled"). Result: the manifest-processor deployment
# was never re-applied, so new pod images (and the rest of the manifest
# changes along with them) never rolled out.
#
# This test enumerates every {{...}} placeholder in every manifest YAML
# and asserts that a production replacement source contains a matching string
# literal. Most replacements live in the regional stack (regional_stack.py and
# gco/stacks/regional/); dependency-light pure renderers may own their tokens
# in a leaf module imported by that stack.


class TestManifestTemplatePlaceholderCoverage:
    """Every {{...}} placeholder in kubectl-applier manifests must have a
    corresponding replacement string literal in the CDK stack source."""

    MANIFEST_DIR = Path("lambda/kubectl-applier-simple/manifests")
    REPLACEMENT_SOURCES = (
        # regional_stack.py and the parts in gco/stacks/regional/.
        *REGIONAL_STACK_SOURCES,
        Path("gco/inference_proxy_config.py"),
        # The {{KRO_CAPABILITY_USERNAME}} token gating 07-kro-tenant-access.yaml
        # is rendered by this CDK-free module (the stack and the kind CI job
        # both call its renderer).
        Path("gco/eks_capabilities_config.py"),
        # The {{ARGOCD_*}} tokens gating post-helm-argocd-access.yaml and
        # post-helm-argocd-gitops.yaml are rendered here, for the same reason.
        Path("gco/argocd_config.py"),
        # The {{SLURM_*}} tokens gating 29-slurm-accounting-db.yaml,
        # post-helm-slurm-accounting-backup.yaml and the manifest processor's
        # GCO_SLURM_ENABLED env are rendered by compute_slurm_replacements.
        Path("gco/slurm_config.py"),
        # The {{PCS_*}} and {{SLURM_BACKENDS}} tokens gating
        # post-helm-pcs-network.yaml and post-helm-pcs-observability.yaml, and
        # feeding the manifest processor's PCS env in 31-manifest-processor.yaml,
        # are rendered by compute_pcs_replacements.
        Path("gco/pcs_config.py"),
        # The {{HYPERPOD_*}} tokens gating 10-hyperpod-rbac.yaml,
        # 51-hyperpod-health-monitoring-agent.yaml and
        # post-helm-kueue-hyperpod-queue.yaml (the agent image and the Kueue
        # quotas) are rendered by compute_hyperpod_replacements.
        Path("gco/hyperpod_config.py"),
        # The {{GATEWAY_*}} tokens of post-helm-gateway.yaml (the platform ALB
        # target-group health check, cdk.json gateway_health_check) are
        # rendered by compute_gateway_health_check_replacements.
        Path("gco/gateway_health_check_config.py"),
        # The {{GPU_KEEP_WARM_*}} tokens of 47-nodepool-gpu-keep-warm.yaml
        # (consolidateAfter) and 30-health-monitor.yaml (the window every idle
        # record carries) are rendered by compute_keep_warm_replacements.
        Path("gco/keep_warm.py"),
    )

    # Placeholders that are intentionally only provided for specific
    # features (FSx, Valkey, Mooncake store, etc.) and may be absent when
    # those features are disabled. The kubectl-applier's "skip on unreplaced
    # placeholder" behavior is correct for these.
    OPTIONAL_PLACEHOLDERS = frozenset(
        {
            "FSX_FILE_SYSTEM_ID",
            "FSX_DNS_NAME",
            "FSX_MOUNT_NAME",
            "VALKEY_ENDPOINT",
            "VALKEY_PORT",
        }
    )
    # Note: MOONCAKE_MASTER_IMAGE has a CDK replacement — it feeds the inference
    # monitor's env, and the monitor creates the shared Mooncake master on
    # demand (create-if-absent). There is no static master manifest.

    def _iter_placeholders(self):
        """Yield (filename, placeholder_name) for every {{NAME}} in every
        manifest YAML."""
        pattern = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")
        for yaml_path in sorted(self.MANIFEST_DIR.glob("*.yaml")):
            try:
                content = yaml_path.read_text()
            except OSError:
                continue
            for match in pattern.finditer(content):
                yield yaml_path.name, match.group(1)

    #: ``{{...}}`` words the replacement sources use in prose, not as tokens.
    PROSE_PLACEHOLDERS = frozenset({"PLACEHOLDER", "TOKEN"})

    def test_every_rendered_token_is_read_somewhere(self):
        """No replacement is built for a token that no manifest or chart file reads.

        EFS_ACCESS_POINT_ID, JOB_QUEUE_ARN, PRIVATE_SUBNET_ID and
        FSX_SECURITY_GROUP_ID were rendered on every deploy and read by nothing.
        """
        pattern = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")
        rendered = {
            token
            for path in self.REPLACEMENT_SOURCES
            for token in pattern.findall(path.read_text(encoding="utf-8"))
        } - self.PROSE_PLACEHOLDERS
        consumers = [
            *self.MANIFEST_DIR.glob("*.yaml"),
            *(
                p
                for p in Path("lambda/helm-installer").rglob("*")
                if p.is_file() and p.suffix in {".yaml", ".yml", ".json", ".py"}
            ),
        ]
        read = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in consumers)
        unread = sorted(t for t in rendered if "{{" + t + "}}" not in read)
        assert not unread, f"replacement tokens nothing reads: {unread}"

    def test_every_placeholder_has_cdk_replacement(self):
        """Every required manifest token has a production replacement literal."""
        replacement_src = "\n".join(
            path.read_text(encoding="utf-8") for path in self.REPLACEMENT_SOURCES
        )

        missing = set()
        for filename, placeholder in self._iter_placeholders():
            if placeholder in self.OPTIONAL_PLACEHOLDERS:
                continue
            needle = "{{" + placeholder + "}}"
            if needle not in replacement_src:
                missing.add((filename, placeholder))

        assert not missing, (
            "The following kubectl-applier manifest placeholders have no "
            "matching replacement in the reviewed production replacement "
            "sources. Any manifest containing these placeholders will be "
            "SKIPPED at deploy time by the kubectl-applier Lambda, leaving the "
            "resource stale. Either add the replacement to the CDK stack or "
            "add the placeholder to OPTIONAL_PLACEHOLDERS in this test if "
            "it's intentionally feature-gated:\n  "
            + "\n  ".join(f"{fn}: {{{{{p}}}}}" for fn, p in sorted(missing))
        )
