"""Pins the contract of `.github/scripts/validate_k8s_manifests.py`, which
gates the `integration:k8s:manifest-schema` job in
`.github/workflows/integration-tests.yml`. Schema-validates the kubectl-applier
manifests and the `examples/` gallery with kubeconform (not just YAML syntax).
The offline tier covers placeholder rendering (`{{...}}` tokens to
schema-shaped stubs — generic string, bare integer, quoted Kubernetes quantity,
and the structural VPC-CIDR ipBlock — including the inference TLS request/HPA
target typing), the API-server defaults the rendered copy gains (a kro
`ResourceGraphDefinition` without `spec.schema.scope` gets `Namespaced`, and
the shipped kro example leaves the field out and renders with it; a scope the
manifest sets, a graph with no schema, a document with no `apiVersion`, other
kinds and versions, and invalid YAML pass through unchanged; only empty
documents are dropped from a multi-document file; EKS Auto Mode's
`NodeNotHealthy` budget reason gets upstream Karpenter's name `Unhealthy` in
the rendered copy, only inside a `karpenter.sh/v1` NodePool's budgets (other
kinds, versions and shapes, comments and invalid YAML pass through, and the
shipped keep-warm pool renders with it), while every shipped NodePool names
only reasons EKS Auto Mode accepts), the schema-download retry (a run whose
only failures are schema downloads runs again from one schema cache kept
outside the rendered tree; a download that recovers passes, downloads that keep
failing exit 2 after every attempt with no fix-the-manifest advice, any other
failure is reported without a retry, and only `failed downloading schema at`
and `error while downloading schema at` errors count as downloads), target-file
selection (only `*.yaml`/`*.yml`, `pipeline-dag.yaml` and `*.json` fixtures
excluded, `dag-step-*.yaml` included), `format_failures` parsing
(`statusInvalid`/`statusError` fail; `statusValid`/`statusSkipped` don't), the
binary-missing exit code, the `-kubernetes-version` derivation (`<cdk.json
kubernetes_version>.0`, rejected shapes, passed to kubeconform ahead of the
schema locations, and `main` failing closed with exit `2` when it cannot be
derived), and the design constants (GVK-qualified Ray/Volcano skips, Datree
CRD-catalog URL); an opt-in online tier (gated behind
`GCO_KUBECONFORM_VALIDATION=1` plus a `kubeconform` binary) runs the committed
manifests and confirms a schema violation is caught.

The validator gates a CI job (``integration:k8s:manifest-schema`` in
``integration-tests.yml``) that schema-validates every hand-authored
Kubernetes manifest — the kubectl-applier's own manifests and the
``examples/`` gallery — with kubeconform, not just a YAML-syntax check. These
tests pin the offline behavior (placeholder rendering, file selection, failure
parsing, the binary-missing exit path) so a refactor can't quietly relax the
rules, and add an opt-in online tier that exercises the real ``kubeconform``
binary against the committed manifests.

The script is loaded by file path because ``.github/scripts/`` isn't on
``sys.path`` and shouldn't be turned into a package just to support tests —
same posture as ``tests/test_helm_charts_validation.py`` and
``tests/test_pip_audit_ignore_validator.py``.

Two tiers:

* **Offline** (always run): placeholder rendering, target-file selection,
  ``format_failures`` parsing, and the ``main()`` binary-missing exit code —
  all against in-memory strings, temp files, and the committed manifests. No
  network, no ``kubeconform`` binary.
* **Online** (opt-in): gated behind ``GCO_KUBECONFORM_VALIDATION=1`` *and* a
  ``kubeconform`` binary on ``PATH``, so the network-bound schema pass never
  runs in the normal unit job. The dedicated CI job installs the pinned
  binary and sets the env var.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sys
from pathlib import Path

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = PROJECT_ROOT / ".github" / "scripts" / "validate_k8s_manifests.py"
MANIFESTS_DIR = PROJECT_ROOT / "lambda" / "kubectl-applier-simple" / "manifests"
EXAMPLES_DIR = PROJECT_ROOT / "examples"


def _load_validator():
    """Load the validator module by file path.

    ``.github/scripts`` is intentionally not a Python package, so import by
    path rather than adding an ``__init__.py`` — mirrors the helm-charts /
    pip-audit validator tests.
    """
    spec = importlib.util.spec_from_file_location("validate_k8s_manifests", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


validator = _load_validator()


class TestBuiltInNodePoolContracts:
    def test_cpu_general_pool_does_not_mislabel_arm_nodes_as_x86(self) -> None:
        manifest = yaml.safe_load(
            (MANIFESTS_DIR / "45-nodepool-cpu-general.yaml").read_text(encoding="utf-8")
        )
        template = manifest["spec"]["template"]
        labels = template["metadata"]["labels"]
        arch_requirement = next(
            requirement
            for requirement in template["spec"]["requirements"]
            if requirement["key"] == "kubernetes.io/arch"
        )

        assert set(arch_requirement["values"]) == {"amd64", "arm64"}
        assert "arch" not in labels

    @pytest.mark.parametrize(
        "manifest_path",
        sorted(MANIFESTS_DIR.glob("4*-nodepool-*.yaml")),
        ids=lambda path: path.name,
    )
    def test_every_shipped_nodepool_states_its_consolidation_policy(
        self, manifest_path: Path
    ) -> None:
        """Every shipped NodePool must write its ``consolidationPolicy`` down.

        On EKS Auto Mode, a NodePool created without the field gets the
        platform default, and from Kubernetes 1.37 that default is ``Balanced``
        (it was ``WhenEmptyOrUnderutilized`` before). An unset pool therefore
        changes behavior on a GitOps recreate, with nothing in Git to show for
        it. GCO's pools stay ``WhenEmpty`` deliberately — batch and inference
        pods must not be consolidated mid-run — so the policy has to be
        explicit, and one of the three values Karpenter accepts.
        """
        # The Local Zone template holds a gated placeholder; judge what it renders.
        rendered = validator.render_placeholders(manifest_path.read_text(encoding="utf-8"))
        documents = [document for document in yaml.safe_load_all(rendered) if document]
        nodepools = [
            document
            for document in documents
            if document.get("apiVersion") == "karpenter.sh/v1"
            and document.get("kind") == "NodePool"
        ]
        assert nodepools, f"{manifest_path.name} ships no karpenter.sh/v1 NodePool"

        for nodepool in nodepools:
            name = nodepool["metadata"]["name"]
            disruption = nodepool["spec"].get("disruption") or {}
            policy = disruption.get("consolidationPolicy")
            assert policy is not None, (
                f"NodePool {name} in {manifest_path.name} leaves consolidationPolicy unset; "
                "Auto Mode would default it (Balanced from EKS 1.37), silently changing "
                "how running pods are evicted. State the policy in the manifest."
            )
            assert policy in {"WhenEmpty", "WhenEmptyOrUnderutilized", "Balanced"}, (
                f"NodePool {name} in {manifest_path.name} has unknown "
                f"consolidationPolicy {policy!r}"
            )

    def test_the_shipped_nodepool_count_is_the_expected_nine(self) -> None:
        """The parametrized guard above runs over the real glob; make sure it
        cannot pass vacuously because the files moved or were renamed. The
        ninth file is the Local Zone template, which renders two NodePools
        per configured zone."""
        assert len(list(MANIFESTS_DIR.glob("4*-nodepool-*.yaml"))) == 9

    def test_every_budget_reason_is_one_eks_auto_mode_accepts(self) -> None:
        """Budget reasons are EKS Auto Mode's names, which the clusters accept.

        kubeconform checks them against upstream Karpenter's schema after
        apply_auto_mode_budget_reasons() renames them, so it would also pass
        upstream's Unhealthy, which an Auto Mode API server refuses.
        """
        named = set()
        for path in sorted(MANIFESTS_DIR.glob("4*-nodepool-*.yaml")):
            rendered = validator.render_placeholders(path.read_text(encoding="utf-8"))
            for document in yaml.safe_load_all(rendered):
                for budget in (
                    ((document or {}).get("spec") or {}).get("disruption", {}).get("budgets", [])
                ):
                    named.update(budget.get("reasons", []))
        assert named <= validator.AUTO_MODE_BUDGET_REASONS
        assert "NodeNotHealthy" in named, "the keep-warm pool names node repair"
        # Every rename starts from an Auto Mode name and ends outside them.
        assert set(validator._UPSTREAM_BUDGET_REASONS) <= validator.AUTO_MODE_BUDGET_REASONS
        assert not set(validator._UPSTREAM_BUDGET_REASONS.values()) & (
            validator.AUTO_MODE_BUDGET_REASONS
        )


class TestStaticPodTokenBoundaries:
    @staticmethod
    def _documents(filename: str) -> list[dict]:
        text = (MANIFESTS_DIR / filename).read_text(encoding="utf-8")
        rendered = validator.render_placeholders(text)
        return [document for document in yaml.safe_load_all(rendered) if document]

    def test_shared_inference_service_account_disables_api_token(self) -> None:
        accounts = {
            document["metadata"]["namespace"]: document
            for document in self._documents("01-serviceaccounts.yaml")
            if document["kind"] == "ServiceAccount"
        }
        assert accounts["gco-jobs"]["automountServiceAccountToken"] is False
        assert accounts["gco-inference"]["automountServiceAccountToken"] is False
        assert accounts["gco-inference"]["metadata"]["annotations"]["eks.amazonaws.com/role-arn"]

    def test_cost_monitor_disables_api_token_but_keeps_sts_projection(self) -> None:
        documents = self._documents("34-cost-monitor.yaml")
        account = next(document for document in documents if document["kind"] == "ServiceAccount")
        deployment = next(document for document in documents if document["kind"] == "Deployment")
        pod = deployment["spec"]["template"]["spec"]

        assert account["automountServiceAccountToken"] is False
        assert pod["automountServiceAccountToken"] is False
        assert pod["serviceAccountName"] == "gco-cost-monitor-sa"

        container = pod["containers"][0]
        assert container["name"] == "cost-monitor"
        # Downward-API entries (POD_NAME/POD_NAMESPACE for tracing) carry
        # valueFrom instead of value.
        environment = {entry["name"]: entry.get("value") for entry in container["env"]}
        role_arn = account["metadata"]["annotations"]["eks.amazonaws.com/role-arn"]
        token_directory = "/var/run/secrets/eks.amazonaws.com/serviceaccount"
        assert environment["AWS_ROLE_ARN"] == role_arn
        assert environment["AWS_WEB_IDENTITY_TOKEN_FILE"] == f"{token_directory}/token"

        token_mount = next(
            mount for mount in container["volumeMounts"] if mount["name"] == "aws-iam-token"
        )
        assert token_mount["mountPath"] == token_directory
        assert token_mount["readOnly"] is True
        token_source = next(
            volume["projected"]["sources"][0]["serviceAccountToken"]
            for volume in pod["volumes"]
            if volume["name"] == "aws-iam-token"
        )
        assert token_source == {
            "audience": "sts.amazonaws.com",
            "expirationSeconds": 86400,
            "path": "token",
        }
        # The TLS sidecar holds no AWS identity: the Pod Identity webhook skips
        # it and it mounts neither the STS token nor the application's env.
        sidecar = next(item for item in pod["containers"] if item["name"] == "api-tls-proxy")
        annotations = deployment["spec"]["template"]["metadata"]["annotations"]
        assert annotations["eks.amazonaws.com/skip-containers"] == "api-tls-proxy"
        assert "aws-iam-token" not in {mount["name"] for mount in sidecar["volumeMounts"]}
        assert "AWS_ROLE_ARN" not in {entry["name"] for entry in sidecar["env"]}


# ── render_placeholders ───────────────────────────────────────────────────────


class TestRenderPlaceholders:
    def test_generic_token_becomes_string_stub(self) -> None:
        out = validator.render_placeholders("image: {{HEALTH_MONITOR_IMAGE}}")
        assert "{{" not in out
        assert validator._GENERIC_STUB in out

    def test_integer_token_becomes_bare_integer(self) -> None:
        # pollingInterval sits in a bare numeric scalar position — the stub
        # must be a bare int, not a quoted string, or the schema's
        # type: integer check would reject it.
        out = validator.render_placeholders("pollingInterval: {{QP_POLLING_INTERVAL}}")
        assert out == "pollingInterval: 1"

    def test_all_integer_tokens_covered(self) -> None:
        for token in validator._INTEGER_PLACEHOLDER_TOKENS:
            out = validator.render_placeholders(f"field: {token}")
            assert out == "field: 1", f"{token} did not render to a bare integer"

    def test_all_quantity_tokens_render_as_strings_when_quoted(self) -> None:
        for token in validator._QUANTITY_PLACEHOLDER_TOKENS:
            out = validator.render_placeholders(f'field: "{token}"')
            assert yaml.safe_load(out)["field"] == "1", (
                f"{token} did not render to a quoted Kubernetes quantity"
            )

    def test_structural_cidr_token_becomes_ipblock_sequence(self) -> None:
        # {{VPC_ENDPOINT_CIDR_BLOCKS}} sits at the head of a YAML sequence, so
        # the stub must be a real list item, not a scalar.
        out = validator.render_placeholders("      to:\n        {{VPC_ENDPOINT_CIDR_BLOCKS}}")
        assert "ipBlock" in out
        assert "{{" not in out

    def test_structural_argocd_tokens_become_flow_collections(self) -> None:
        # post-helm-argocd-*.yaml: the regional stack renders the AppProject
        # sourceRepos and the root Application syncPolicy as single-line JSON,
        # so the stubs must parse as a list of repository patterns and a
        # mapping — a string stub would fail the argoproj.io schema's type
        # checks.
        out = validator.render_placeholders(
            "spec:\n"
            "  sourceRepos: {{ARGOCD_SOURCE_REPOS}}\n"
            "  syncPolicy: {{ARGOCD_GITOPS_SYNC_POLICY}}\n"
        )
        assert "{{" not in out
        spec = yaml.safe_load(out)["spec"]
        assert isinstance(spec["sourceRepos"], list) and spec["sourceRepos"]
        assert all(isinstance(repo, str) for repo in spec["sourceRepos"])
        assert isinstance(spec["syncPolicy"], dict)

    @pytest.mark.parametrize(
        "manifest_name",
        [
            "post-helm-argocd-access.yaml",
            "post-helm-argocd-gitops.yaml",
            "post-helm-crossplane.yaml",
            "07-kro-tenant-access.yaml",
        ],
    )
    def test_platform_add_on_manifests_render_to_parseable_yaml(self, manifest_name: str) -> None:
        raw = (MANIFESTS_DIR / manifest_name).read_text(encoding="utf-8")
        assert "{{" in raw, "fixture drifted: expected a templated manifest"
        docs = [doc for doc in yaml.safe_load_all(validator.render_placeholders(raw)) if doc]
        assert docs and all({"apiVersion", "kind", "metadata"} <= set(doc) for doc in docs)

    def test_gateway_health_check_tokens_render_the_shipped_probe(self) -> None:
        # The TargetGroupConfiguration CRD bounds these fields, so the stubs
        # are the shipped defaults, not the generic integer 1.
        from gco.gateway_health_check_config import (
            GATEWAY_HEALTH_CHECK_DEFAULTS,
            GATEWAY_HEALTH_CHECK_TOKENS,
        )

        for name, token in GATEWAY_HEALTH_CHECK_TOKENS.items():
            out = validator.render_placeholders(f"field: {token}")
            assert out == f"field: {GATEWAY_HEALTH_CHECK_DEFAULTS[name]}", token

    def test_text_without_placeholders_is_unchanged(self) -> None:
        text = "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: gco-jobs\n"
        assert validator.render_placeholders(text) == text

    def test_multiple_distinct_tokens_all_replaced(self) -> None:
        out = validator.render_placeholders("a: {{ONE}}\nb: {{TWO}}\nc: {{THREE}}")
        assert "{{" not in out

    @pytest.mark.parametrize(
        "manifest_name",
        [
            "03-network-policies.yaml",  # the structural VPC CIDR placeholder
            "30-health-monitor.yaml",  # bare image: placeholder + quoted values
            "31-manifest-processor.yaml",  # REST policy env wiring
            "33-inference-proxy.yaml",  # quoted Quantity + bare integer HPA target
            "post-helm-sqs-consumer.yaml",  # the bare integer placeholders
            "post-helm-gateway.yaml",  # the bare integer health-check placeholders
            "04-resource-quotas.yaml",  # quoted-string placeholders only
        ],
    )
    def test_real_templated_manifest_renders_to_parseable_yaml(self, manifest_name: str) -> None:
        # The whole point of rendering (vs skipping templated files): the
        # result must parse so kubeconform can schema-check it.
        raw = (MANIFESTS_DIR / manifest_name).read_text(encoding="utf-8")
        assert "{{" in raw, "fixture drifted: expected a templated manifest"
        rendered = validator.render_placeholders(raw)
        assert "{{" not in rendered
        docs = list(yaml.safe_load_all(rendered))
        assert any(doc for doc in docs), "rendered manifest produced no YAML documents"

    def test_inference_tls_cpu_placeholders_render_with_kubernetes_types(self) -> None:
        raw = (MANIFESTS_DIR / "33-inference-proxy.yaml").read_text(encoding="utf-8")
        documents = list(yaml.safe_load_all(validator.render_placeholders(raw)))
        deployment = next(doc for doc in documents if doc["kind"] == "Deployment")
        hpa = next(doc for doc in documents if doc["kind"] == "HorizontalPodAutoscaler")

        containers = {
            container["name"]: container
            for container in deployment["spec"]["template"]["spec"]["containers"]
        }
        request = containers["api-tls-proxy"]["resources"]["requests"]["cpu"]
        tls_metric = next(
            metric
            for metric in hpa["spec"]["metrics"]
            if metric["containerResource"]["container"] == "api-tls-proxy"
        )
        target = tls_metric["containerResource"]["target"]["averageUtilization"]

        assert request == "1"
        assert type(request) is str
        assert target == 1
        assert type(target) is int

    def test_manifest_processor_security_policy_env_is_fully_wired(self) -> None:
        raw = (MANIFESTS_DIR / "31-manifest-processor.yaml").read_text(encoding="utf-8")
        # The image and replica tokens occupy unquoted YAML scalars. Preserve
        # the quoted env tokens so this test can assert their exact wiring.
        docs = list(
            yaml.safe_load_all(
                raw.replace(
                    "{{MANIFEST_PROCESSOR_IMAGE}}", "example.invalid/manifest:test"
                ).replace("{{MP_REPLICAS}}", "3")
            )
        )
        deployment = next(doc for doc in docs if doc and doc.get("kind") == "Deployment")
        env = {
            item["name"]: item.get("value")
            for item in deployment["spec"]["template"]["spec"]["containers"][0]["env"]
        }

        expected = {
            "VALIDATION_ENABLED": "{{MP_VALIDATION_ENABLED}}",
            "YAML_MAX_DEPTH": "{{MP_YAML_MAX_DEPTH}}",
            "BLOCK_PRIVILEGED": "{{MP_BLOCK_PRIVILEGED}}",
            "BLOCK_PRIVILEGE_ESCALATION": "{{MP_BLOCK_PRIVILEGE_ESCALATION}}",
            "BLOCK_HOST_NETWORK": "{{MP_BLOCK_HOST_NETWORK}}",
            "BLOCK_HOST_PID": "{{MP_BLOCK_HOST_PID}}",
            "BLOCK_HOST_IPC": "{{MP_BLOCK_HOST_IPC}}",
            "BLOCK_HOST_PATH": "{{MP_BLOCK_HOST_PATH}}",
            "BLOCK_ADDED_CAPABILITIES": "{{MP_BLOCK_ADDED_CAPABILITIES}}",
            "BLOCK_RUN_AS_ROOT": "{{MP_BLOCK_RUN_AS_ROOT}}",
        }
        assert {name: env.get(name) for name in expected} == expected


# ── iter_target_files (live, offline) ─────────────────────────────────────────


class TestIterTargetFiles:
    """Selection logic exercised against the real repo directories."""

    def test_returns_only_yaml_files(self) -> None:
        files = validator.iter_target_files()
        assert files, "expected to find manifests under the default target dirs"
        assert all(f.suffix in (".yaml", ".yml") for f in files)

    def test_excludes_non_manifest_pipeline_dag(self) -> None:
        names = {f.name for f in validator.iter_target_files()}
        assert "pipeline-dag.yaml" not in names

    def test_excludes_non_yaml_json_fixtures(self) -> None:
        # examples/ also ships *.json (metric criteria, trainer state) that are
        # not manifests; the *.yaml/*.yml glob must never pick them up.
        names = {f.name for f in validator.iter_target_files()}
        assert not any(n.endswith(".json") for n in names)
        assert "megatrain-trainer-state.json" not in names

    def test_includes_known_real_manifests(self) -> None:
        names = {f.name for f in validator.iter_target_files()}
        assert "simple-job.yaml" in names  # a real example manifest
        assert "00-namespaces.yaml" in names  # a real kubectl-applier manifest

    def test_real_dag_step_files_are_included(self) -> None:
        # dag-step-*.yaml ARE real Job manifests (only pipeline-dag.yaml is the
        # non-K8s DAG definition) — guard against over-broad exclusion.
        names = {f.name for f in validator.iter_target_files()}
        assert "dag-step-preprocess.yaml" in names

    def test_missing_directory_is_skipped(self) -> None:
        # Compatibility wrapper still returns valid files only; detailed callers
        # use collect_target_files() to surface the missing-input error.
        assert validator.iter_target_files(("does/not/exist",)) == []


class TestCollectTargetFiles:
    def test_existing_file_is_kept_when_another_input_is_missing(self, tmp_path: Path) -> None:
        manifest = tmp_path / "valid.yaml"
        manifest.write_text("apiVersion: v1\nkind: Namespace\nmetadata:\n  name: valid\n")

        files, errors = validator.collect_target_files(
            (str(manifest), str(tmp_path / "missing.yaml"))
        )

        assert files == [manifest.resolve()]
        assert len(errors) == 1
        assert "missing.yaml: path does not exist" in errors[0]

    def test_explicit_non_yaml_file_is_reported(self, tmp_path: Path) -> None:
        text_file = tmp_path / "notes.txt"
        text_file.write_text("not yaml")
        files, errors = validator.collect_target_files((str(text_file),))
        assert files == []
        assert errors == [f"{text_file}: explicit file is not .yaml or .yml"]

    def test_empty_explicit_directory_is_reported(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        files, errors = validator.collect_target_files((str(empty),))
        assert files == []
        assert errors == [f"{empty}: directory contains no Kubernetes YAML manifests"]

    def test_quoted_recursive_glob_is_supported(self, tmp_path: Path) -> None:
        nested = tmp_path / "nested"
        nested.mkdir()
        manifest = nested / "job.yaml"
        manifest.write_text("apiVersion: batch/v1\nkind: Job\nmetadata:\n  name: x\n")
        files, errors = validator.collect_target_files((str(tmp_path / "**" / "*.yaml"),))
        assert files == [manifest.resolve()]
        assert errors == []

    def test_duplicate_inputs_preserve_first_seen_order(self, tmp_path: Path) -> None:
        manifest = tmp_path / "a.yaml"
        manifest.write_text("apiVersion: v1\nkind: Namespace\nmetadata:\n  name: a\n")
        files, errors = validator.collect_target_files((str(manifest), str(manifest)))
        assert files == [manifest.resolve()]
        assert errors == []


# ── render_tree ────────────────────────────────────────────────────────────────


class TestRenderTree:
    def test_non_templated_file_copied_verbatim(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        src.mkdir()
        content = "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: x\n"
        (src / "plain.yaml").write_text(content)
        dest = tmp_path / "out"
        rendered_paths = validator.render_tree([src / "plain.yaml"], dest)
        assert rendered_paths[0].read_text() == content

    def test_templated_file_is_rendered(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        src.mkdir()
        (src / "tmpl.yaml").write_text("image: {{SOME_IMAGE}}\n")
        dest = tmp_path / "out"
        rendered_path = validator.render_tree([src / "tmpl.yaml"], dest)[0]
        rendered = rendered_path.read_text()
        assert "{{" not in rendered

    def test_dest_created_if_absent(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        src.mkdir()
        (src / "a.yaml").write_text("kind: Namespace\n")
        dest = tmp_path / "nested" / "out"
        rendered_paths = validator.render_tree([src / "a.yaml"], dest)
        assert rendered_paths[0].exists()

    def test_repo_relative_paths_are_preserved(self, tmp_path: Path) -> None:
        dest = tmp_path / "out"
        source = EXAMPLES_DIR / "simple-job.yaml"
        rendered_path = validator.render_tree([source], dest)[0]
        assert rendered_path == dest / "examples" / "simple-job.yaml"


# ── apply_api_server_defaults ─────────────────────────────────────────────────

_KRO_GRAPH = """\
apiVersion: kro.run/v1alpha1
kind: ResourceGraphDefinition
metadata:
  name: demo
spec:
  schema:
    apiVersion: v1alpha1
    kind: Demo
    spec:
      message: 'string | default="hi"'
  resources: []
"""


class TestApiServerDefaults:
    """The rendered copy carries the defaults the API server applies before validating.

    kubeconform validates a document as written, so a field a CRD marks
    required but also defaults (kro's ``spec.schema.scope``) would be reported
    missing although the API server accepts the manifest.
    """

    def test_a_kro_graph_without_a_scope_gets_the_api_server_default(self) -> None:
        expected = yaml.safe_load(_KRO_GRAPH)
        expected["spec"]["schema"]["scope"] = "Namespaced"
        rendered = validator.apply_api_server_defaults(_KRO_GRAPH)
        assert list(yaml.safe_load_all(rendered)) == [expected]

    def test_a_scope_the_manifest_sets_is_kept_and_the_text_is_untouched(self) -> None:
        text = _KRO_GRAPH.replace("    kind: Demo\n", "    kind: Demo\n    scope: Cluster\n")
        assert validator.apply_api_server_defaults(text) == text

    def test_a_graph_without_a_schema_is_left_for_kubeconform_to_report(self) -> None:
        text = (
            "apiVersion: kro.run/v1alpha1\nkind: ResourceGraphDefinition\n"
            "metadata:\n  name: demo\nspec:\n  resources: []\n"
        )
        assert validator.apply_api_server_defaults(text) == text

    def test_other_kinds_and_api_versions_are_untouched(self) -> None:
        job = "apiVersion: batch/v1\nkind: Job\nmetadata:\n  name: x\n"
        other_version = _KRO_GRAPH.replace("kro.run/v1alpha1", "kro.run/v1beta1")
        assert validator.apply_api_server_defaults(job) == job
        assert validator.apply_api_server_defaults(other_version) == other_version

    def test_a_document_without_an_api_version_is_left_for_kubeconform_to_report(self) -> None:
        text = _KRO_GRAPH.replace("apiVersion: kro.run/v1alpha1\n", "")
        assert validator.apply_api_server_defaults(text) == text

    def test_every_other_document_of_the_file_is_kept(self) -> None:
        config_map = "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cm\ndata:\n  key: value\n"
        text = f"---\n{config_map}---\n---\n{_KRO_GRAPH}"
        documents = list(yaml.safe_load_all(validator.apply_api_server_defaults(text)))
        assert len(documents) == 2, "only the empty document may be dropped"
        assert documents[0] == yaml.safe_load(config_map)
        assert documents[1]["spec"]["schema"]["scope"] == "Namespaced"

    def test_text_that_is_not_yaml_is_left_for_kubeconform_to_report(self) -> None:
        text = "kind: ResourceGraphDefinition\nspec: [unterminated\n"
        assert validator.apply_api_server_defaults(text) == text

    def test_the_shipped_kro_example_omits_the_scope_and_is_rendered_with_it(
        self, tmp_path: Path
    ) -> None:
        source = EXAMPLES_DIR / "kro-batch-api.yaml"
        text = source.read_text(encoding="utf-8")
        graph = next(document for document in yaml.safe_load_all(text) if document)
        # Left out so the example also applies on a kro older than v0.9.0,
        # whose strict field validation would reject an unknown field.
        assert "scope" not in graph["spec"]["schema"]

        rendered_path = validator.render_tree([source], tmp_path)[0]
        rendered = next(
            document
            for document in yaml.safe_load_all(rendered_path.read_text(encoding="utf-8"))
            if document
        )
        graph["spec"]["schema"]["scope"] = "Namespaced"
        assert rendered == graph


# ── format_failures ────────────────────────────────────────────────────────────


# ── apply_auto_mode_budget_reasons ────────────────────────────────────────────

_AUTO_MODE_POOL = """\
apiVersion: karpenter.sh/v1
kind: NodePool
metadata:
  name: demo
spec:
  disruption:
    budgets:
      - nodes: "100%"
        reasons: ["Empty"]
      - nodes: "10%"
        reasons: ["Underutilized", "NodeNotHealthy", 5]
      - nodes: "5"
      - not-a-budget
"""


class TestAutoModeBudgetReasons:
    """The rendered copy names EKS Auto Mode's node-repair reason as upstream does.

    The catalog's NodePool schema is upstream Karpenter's, which calls the
    reason Unhealthy; an Auto Mode cluster accepts only NodeNotHealthy.
    """

    def test_the_auto_mode_reason_gets_the_upstream_name(self) -> None:
        expected = yaml.safe_load(_AUTO_MODE_POOL)
        expected["spec"]["disruption"]["budgets"][1]["reasons"] = ["Underutilized", "Unhealthy", 5]
        rendered = validator.apply_auto_mode_budget_reasons(_AUTO_MODE_POOL)
        assert list(yaml.safe_load_all(rendered)) == [expected]

    def test_text_without_an_auto_mode_reason_is_untouched(self) -> None:
        text = _AUTO_MODE_POOL.replace(', "NodeNotHealthy"', "")
        assert validator.apply_auto_mode_budget_reasons(text) == text

    @pytest.mark.parametrize(
        "text",
        [
            # The name outside a NodePool's budgets.
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cm\ndata:\n  r: NodeNotHealthy\n",
            # Another NodePool version, and NodePools without budgets to rename.
            _AUTO_MODE_POOL.replace("karpenter.sh/v1", "karpenter.sh/v1beta1"),
            "apiVersion: karpenter.sh/v1\nkind: NodePool\nspec: [NodeNotHealthy]\n",
            "apiVersion: karpenter.sh/v1\nkind: NodePool\nspec:\n  r: NodeNotHealthy\n",
            "apiVersion: karpenter.sh/v1\nkind: NodePool\nspec:\n  disruption:\n"
            "    budgets: {reasons: [NodeNotHealthy]}\n",
            # An empty document and a comment.
            "---\n---\n# NodeNotHealthy\n",
        ],
        ids=["other-kind", "other-version", "spec-list", "no-disruption", "budgets-map", "empty"],
    )
    def test_anything_but_a_nodepool_budget_is_untouched(self, text: str) -> None:
        assert validator.apply_auto_mode_budget_reasons(text) == text

    def test_text_that_is_not_yaml_is_left_for_kubeconform_to_report(self) -> None:
        text = "kind: NodePool\nreasons: [NodeNotHealthy\n"
        assert validator.apply_auto_mode_budget_reasons(text) == text

    def test_every_other_document_of_the_file_is_kept(self) -> None:
        config_map = "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cm\n"
        text = f"---\n{config_map}---\n---\n{_AUTO_MODE_POOL}"
        documents = list(yaml.safe_load_all(validator.apply_auto_mode_budget_reasons(text)))
        assert len(documents) == 2, "only the empty document may be dropped"
        assert documents[0] == yaml.safe_load(config_map)
        assert "Unhealthy" in documents[1]["spec"]["disruption"]["budgets"][1]["reasons"]

    def test_the_shipped_keep_warm_pool_is_rendered_with_the_upstream_name(
        self, tmp_path: Path
    ) -> None:
        source = MANIFESTS_DIR / "47-nodepool-gpu-keep-warm.yaml"
        assert '"NodeNotHealthy"' in source.read_text(encoding="utf-8")
        rendered_path = validator.render_tree([source], tmp_path)[0]
        (pool,) = [
            document
            for document in yaml.safe_load_all(rendered_path.read_text(encoding="utf-8"))
            if document
        ]
        reasons = [
            reason
            for budget in pool["spec"]["disruption"]["budgets"]
            for reason in budget["reasons"]
        ]
        assert reasons == ["Empty", "Underutilized", "Drifted", "Unhealthy"]
        assert pool["spec"]["disruption"]["consolidateAfter"] == "10m"


class TestFormatFailures:
    def test_invalid_and_error_are_failures(self) -> None:
        result = {
            "resources": [
                {
                    "filename": "a.yaml",
                    "kind": "Pod",
                    "name": "p",
                    "status": "statusInvalid",
                    "msg": "bad",
                },
                {
                    "filename": "b.yaml",
                    "kind": "",
                    "name": "",
                    "status": "statusError",
                    "msg": "missing kind",
                },
            ]
        }
        failures = validator.format_failures(result)
        assert len(failures) == 2
        assert any("a.yaml" in f and "Pod" in f for f in failures)
        assert any("b.yaml" in f for f in failures)

    def test_valid_and_skipped_are_not_failures(self) -> None:
        result = {
            "resources": [
                {
                    "filename": "a.yaml",
                    "kind": "Pod",
                    "name": "p",
                    "status": "statusValid",
                    "msg": "",
                },
                {
                    "filename": "b.yaml",
                    "kind": "RayCluster",
                    "name": "r",
                    "status": "statusSkipped",
                    "msg": "",
                },
            ]
        }
        assert validator.format_failures(result) == []

    def test_empty_result_is_no_failures(self) -> None:
        assert validator.format_failures({}) == []
        assert validator.format_failures({"resources": []}) == []


class TestKubeconformOutputIntegrity:
    @pytest.mark.parametrize(
        "result",
        [
            pytest.param({}, id="blank-or-malformed-json"),
            pytest.param([], id="non-object-json"),
            pytest.param(
                {
                    "resources": [],
                    "summary": {"valid": 0, "invalid": 0, "errors": 0, "skipped": 0},
                },
                id="empty-results",
            ),
            pytest.param(
                {
                    "resources": [
                        {
                            "filename": "one.yaml",
                            "kind": "Namespace",
                            "name": "one",
                            "status": "statusValid",
                            "msg": "",
                        }
                    ],
                    "summary": {"valid": 1, "invalid": 0, "errors": 0, "skipped": 0},
                },
                id="partial-results",
            ),
        ],
    )
    def test_zero_exit_with_unusable_json_fails_closed(
        self,
        result: object,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        for name in ("one", "two"):
            (tmp_path / f"{name}.yaml").write_text(
                f"apiVersion: v1\nkind: Namespace\nmetadata:\n  name: {name}\n",
                encoding="utf-8",
            )
        monkeypatch.setattr(validator.shutil, "which", lambda _binary: "/usr/bin/kubeconform")
        monkeypatch.setattr(validator, "run_kubeconform", lambda *_args, **_kwargs: (0, result))

        rc = validator.main(["--path", str(tmp_path), "--kubeconform-binary", "fake"])

        assert rc == 2
        assert "unusable JSON output" in capsys.readouterr().err

    def test_v080_separator_pseudo_record_is_ignored(self) -> None:
        result = {
            "resources": [
                {
                    "filename": "one.yaml",
                    "kind": "",
                    "name": "",
                    "version": "",
                    "status": "",
                    "msg": "",
                },
                {
                    "filename": "one.yaml",
                    "kind": "Namespace",
                    "name": "one",
                    "version": "v1",
                    "status": "statusValid",
                    "msg": "",
                },
            ],
            "summary": {"valid": 1, "invalid": 0, "errors": 0, "skipped": 0},
        }

        assert (
            validator.validate_kubeconform_output(
                result,
                expected_filenames={"one.yaml"},
            )
            == []
        )

    def test_multidocument_file_cannot_mask_a_missing_input(self) -> None:
        result = {
            "resources": [
                {
                    "filename": "one.yaml",
                    "kind": "Namespace",
                    "name": name,
                    "status": "statusValid",
                    "msg": "",
                }
                for name in ("one-a", "one-b")
            ],
            "summary": {"valid": 2, "invalid": 0, "errors": 0, "skipped": 0},
        }

        errors = validator.validate_kubeconform_output(
            result,
            expected_filenames={"one.yaml", "two.yaml"},
        )

        assert any("two.yaml" in error and "no resource result" in error for error in errors)

    @pytest.mark.parametrize(
        "record",
        [
            pytest.param(
                {
                    "filename": "one.yaml",
                    "kind": "Namespace",
                    "name": "",
                    "version": "",
                    "status": "",
                    "msg": "",
                },
                id="partially-populated",
            ),
            pytest.param(
                {
                    "filename": "one.yaml",
                    "kind": "",
                    "name": "",
                    "version": "",
                    "status": "",
                    "msg": "",
                    "futureField": "",
                },
                id="unknown-field",
            ),
            pytest.param(
                {
                    "filename": "one.yaml",
                    "kind": "",
                    "name": "",
                    "status": "",
                    "msg": "",
                },
                id="missing-field",
            ),
            pytest.param(
                {
                    "filename": "",
                    "kind": "",
                    "name": "",
                    "version": "",
                    "status": "",
                    "msg": "",
                },
                id="empty-filename",
            ),
            pytest.param(
                {
                    "filename": 7,
                    "kind": "",
                    "name": "",
                    "version": "",
                    "status": "",
                    "msg": "",
                },
                id="non-string-filename",
            ),
        ],
    )
    def test_non_separator_blank_records_still_fail_closed(self, record: dict) -> None:
        result = {
            "resources": [record],
            "summary": {"valid": 0, "invalid": 0, "errors": 0, "skipped": 0},
        }

        errors = validator.validate_kubeconform_output(
            result,
            expected_filenames={"one.yaml"},
        )
        assert "resources[0] has unknown status ''" in errors

    def test_complete_accounted_output_succeeds(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        manifest = tmp_path / "one.yaml"
        manifest.write_text(
            "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: one\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(validator.shutil, "which", lambda _binary: "/usr/bin/kubeconform")

        def fake_run(directory: Path, **_kwargs):
            rendered = next(directory.rglob("*.yaml"))
            return 0, {
                "resources": [
                    {
                        "filename": str(rendered),
                        "kind": "Namespace",
                        "name": "one",
                        "status": "statusValid",
                        "msg": "",
                    }
                ],
                "summary": {"valid": 1, "invalid": 0, "errors": 0, "skipped": 0},
            }

        monkeypatch.setattr(validator, "run_kubeconform", fake_run)

        rc = validator.main(["--path", str(manifest), "--kubeconform-binary", "fake"])

        captured = capsys.readouterr()
        assert rc == 0
        assert "OK: 1 manifest(s)" in captured.out
        assert captured.err == ""


class TestMainExplicitInputs:
    def test_missing_input_does_not_mask_existing_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        manifest = tmp_path / "valid.yaml"
        manifest.write_text("apiVersion: v1\nkind: Namespace\nmetadata:\n  name: valid\n")
        missing = tmp_path / "missing.yaml"
        calls: list[Path] = []

        monkeypatch.setattr(validator.shutil, "which", lambda _binary: "/usr/bin/kubeconform")

        def fake_run(directory: Path, **_kwargs):
            rendered = list(directory.rglob("*.yaml"))
            calls.extend(rendered)
            return 0, {
                "resources": [
                    {
                        "filename": str(rendered[0]),
                        "kind": "Namespace",
                        "name": "valid",
                        "status": "statusValid",
                        "msg": "",
                    }
                ],
                "summary": {"valid": 1, "invalid": 0, "errors": 0, "skipped": 0},
            }

        monkeypatch.setattr(validator, "run_kubeconform", fake_run)
        rc = validator.main(
            ["--path", str(manifest), "--path", str(missing), "--kubeconform-binary", "fake"]
        )

        captured = capsys.readouterr()
        assert rc == 2
        assert calls, "the existing explicit file must still be validated"
        assert str(missing) in captured.err

    def test_schema_and_input_failures_are_both_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        manifest = tmp_path / "bad.yaml"
        manifest.write_text("apiVersion: v1\nkind: Pod\nmetadata:\n  name: bad\n")
        missing = tmp_path / "missing.yaml"
        monkeypatch.setattr(validator.shutil, "which", lambda _binary: "/usr/bin/kubeconform")

        def fake_run(directory: Path, **_kwargs):
            rendered = next(directory.rglob("*.yaml"))
            return 1, {
                "resources": [
                    {
                        "filename": str(rendered),
                        "kind": "Pod",
                        "name": "bad",
                        "status": "statusInvalid",
                        "msg": "schema error",
                    }
                ],
                "summary": {"valid": 0, "invalid": 1, "errors": 0, "skipped": 0},
            }

        monkeypatch.setattr(validator, "run_kubeconform", fake_run)

        rc = validator.main(
            ["--path", str(manifest), "--path", str(missing), "--kubeconform-binary", "fake"]
        )
        captured = capsys.readouterr()
        assert rc == 2
        assert "bad.yaml" in captured.out
        assert str(missing) in captured.err


# ── main(): binary-missing exit path (offline) ────────────────────────────────


class TestMainBinaryMissing:
    def test_missing_binary_returns_two(self, capsys: pytest.CaptureFixture[str]) -> None:
        # main() must fail loudly (exit 2) when kubeconform isn't on PATH,
        # rather than silently reporting success.
        rc = validator.main(["--kubeconform-binary", "kubeconform-does-not-exist-xyz"])
        assert rc == 2
        assert "not found on PATH" in capsys.readouterr().err


# ── module-level constants (guard the design contract) ────────────────────────


class TestConstants:
    def test_pipeline_dag_is_excluded_by_name(self) -> None:
        assert "pipeline-dag.yaml" in validator.NON_MANIFEST_FILENAMES

    def test_ray_and_volcano_skipped_by_gvk(self) -> None:
        # GVK-qualified (not bare-Kind) so Volcano's Job doesn't also skip
        # every built-in batch/v1 Job.
        assert "ray.io/v1/RayCluster" in validator.SCHEMA_UNAVAILABLE_SKIPS
        assert "batch.volcano.sh/v1alpha1/Job" in validator.SCHEMA_UNAVAILABLE_SKIPS
        assert all("/" in gvk for gvk in validator.SCHEMA_UNAVAILABLE_SKIPS)

    def test_trainer_gvks_skipped_by_gvk(self) -> None:
        # Kubeflow Trainer v2 has no datreeio catalog schema; the shipped
        # runtime is covered by the (stronger) trainer runtime lockstep in
        # validate_helm_charts.py instead. Removing these skips without a
        # catalog schema appearing upstream re-breaks the schema job on
        # every trainer manifest.
        assert "trainer.kubeflow.org/v1alpha1/TrainJob" in validator.SCHEMA_UNAVAILABLE_SKIPS
        assert (
            "trainer.kubeflow.org/v1alpha1/ClusterTrainingRuntime"
            in validator.SCHEMA_UNAVAILABLE_SKIPS
        )

    def test_crd_catalog_is_datree_templated_url(self) -> None:
        loc = validator.CRD_CATALOG_SCHEMA_LOCATION
        assert loc.endswith(".json")
        assert "datreeio/CRDs-catalog" in loc

    def test_crd_catalog_is_read_at_one_pinned_commit(self) -> None:
        """Schemas come from one catalog commit, so upstream changes reach the
        gate only when CRD_CATALOG_COMMIT moves (the catalog was
        read from ``main``). The deps scan reads the constant as a plain string
        literal to report when main moves past it."""
        assert re.fullmatch(r"[0-9a-f]{40}", validator.CRD_CATALOG_COMMIT)
        expected = (
            f"https://raw.githubusercontent.com/{validator.CRD_CATALOG_REPOSITORY}/"
            f"{validator.CRD_CATALOG_COMMIT}/"
            "{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
        )
        assert expected == validator.CRD_CATALOG_SCHEMA_LOCATION
        source = (PROJECT_ROOT / ".github/scripts/validate_k8s_manifests.py").read_text(
            encoding="utf-8"
        )
        assert f'\nCRD_CATALOG_COMMIT = "{validator.CRD_CATALOG_COMMIT}"\n' in source
        assert "CRDs-catalog/main/" not in source

    def test_schema_pass_hands_kubeconform_the_pinned_catalog(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[list[str]] = []

        class _Done:
            returncode = 0
            stdout = '{"resources": [], "summary": {}}'

        def fake_run(cmd, **_kwargs):
            seen.append(list(cmd))
            return _Done()

        monkeypatch.setattr(validator.subprocess, "run", fake_run)
        validator.run_kubeconform(tmp_path, kubernetes_version="1.37.0")

        (cmd,) = seen
        locations = [cmd[index + 1] for index, arg in enumerate(cmd) if arg == "-schema-location"]
        assert locations == [
            validator.DEFAULT_SCHEMA_LOCATION,
            validator.CRD_CATALOG_SCHEMA_LOCATION,
        ]
        assert f"/{validator.CRD_CATALOG_COMMIT}/" in locations[1]


# ── -kubernetes-version follows cdk.json (offline) ────────────────────────────
#
# The upstream schemas are resolved at the cluster's minor, not kubeconform's
# floating ``master`` default. The minor comes from cdk.json's
# ``context.kubernetes_version`` (the one source for the EKS minor) with patch
# 0; a bump of that key moves the schema gate with it, with no edit here.


class TestKubernetesSchemaVersion:
    def test_follows_the_cdk_json_minor_with_patch_zero(self) -> None:
        cdk_minor = json.loads((PROJECT_ROOT / "cdk.json").read_text(encoding="utf-8"))["context"][
            "kubernetes_version"
        ]
        assert re.fullmatch(r"\d+\.\d+", cdk_minor)
        assert validator.kubernetes_schema_version() == f"{cdk_minor}.0"

    def test_reads_the_minor_from_the_given_cdk_json(self, tmp_path: Path) -> None:
        cdk_json = tmp_path / "cdk.json"
        cdk_json.write_text(json.dumps({"context": {"kubernetes_version": "1.42"}}))
        assert validator.kubernetes_schema_version(cdk_json) == "1.42.0"

    @pytest.mark.parametrize(
        "context",
        [
            {},
            {"kubernetes_version": "1.37.1"},
            {"kubernetes_version": "latest"},
            {"kubernetes_version": 1.37},
            {"kubernetes_version": ""},
        ],
        ids=["missing", "patch-included", "word", "number", "empty"],
    )
    def test_rejects_a_minor_that_is_not_major_dot_minor(
        self, tmp_path: Path, context: dict
    ) -> None:
        cdk_json = tmp_path / "cdk.json"
        cdk_json.write_text(json.dumps({"context": context}))
        with pytest.raises(ValueError, match="kubernetes_version"):
            validator.kubernetes_schema_version(cdk_json)

    def test_rejects_an_unreadable_cdk_json(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="cannot read"):
            validator.kubernetes_schema_version(tmp_path / "absent.json")
        broken = tmp_path / "cdk.json"
        broken.write_text("{not json")
        with pytest.raises(ValueError, match="cannot read"):
            validator.kubernetes_schema_version(broken)

    def test_run_kubeconform_passes_the_version_before_the_schema_locations(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[list[str]] = []

        class _Done:
            returncode = 0
            stdout = '{"resources": [], "summary": {}}'

        def fake_run(cmd, **_kwargs):
            seen.append(list(cmd))
            return _Done()

        monkeypatch.setattr(validator.subprocess, "run", fake_run)

        rc, parsed = validator.run_kubeconform(tmp_path, kubernetes_version="1.42.0")

        assert (rc, parsed) == (0, {"resources": [], "summary": {}})
        (cmd,) = seen
        version_at = cmd.index("-kubernetes-version")
        assert cmd[version_at + 1] == "1.42.0"
        assert version_at < cmd.index("-schema-location")
        assert "master" not in cmd

    def test_run_kubeconform_derives_the_version_from_cdk_json_by_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[list[str]] = []

        class _Done:
            returncode = 0
            stdout = ""

        monkeypatch.setattr(
            validator.subprocess, "run", lambda cmd, **_kw: seen.append(list(cmd)) or _Done()
        )

        validator.run_kubeconform(tmp_path)

        (cmd,) = seen
        assert cmd[cmd.index("-kubernetes-version") + 1] == validator.kubernetes_schema_version()

    def test_main_fails_closed_when_the_version_cannot_be_derived(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        manifest = tmp_path / "one.yaml"
        manifest.write_text("apiVersion: v1\nkind: Namespace\nmetadata:\n  name: one\n")
        monkeypatch.setattr(validator.shutil, "which", lambda _binary: "/usr/bin/kubeconform")

        def refuse(cdk_json: Path = validator.CDK_JSON_PATH) -> str:
            raise ValueError(f"{cdk_json}: context.kubernetes_version missing")

        monkeypatch.setattr(validator, "kubernetes_schema_version", refuse)
        ran: list[Path] = []
        monkeypatch.setattr(
            validator, "run_kubeconform", lambda directory, **_kw: ran.append(directory) or (0, {})
        )

        rc = validator.main(["--path", str(manifest), "--kubeconform-binary", "fake"])

        assert rc == 2
        assert ran == [], "kubeconform must not run against the floating master schemas"
        assert "cannot derive the Kubernetes schema version" in capsys.readouterr().err


# ── live manifests (online, opt-in) ────────────────────────────────────────────

_KUBECONFORM = shutil.which("kubeconform")
_ONLINE_ENABLED = os.environ.get("GCO_KUBECONFORM_VALIDATION") == "1" and _KUBECONFORM is not None


@pytest.mark.kubeconform_online
@pytest.mark.skipif(
    not _ONLINE_ENABLED,
    reason=(
        "opt-in: set GCO_KUBECONFORM_VALIDATION=1 and install kubeconform to run "
        "the online schema checks"
    ),
)
class TestLiveManifestsOnline:
    """Real ``kubeconform`` schema validation of the committed manifests.

    Opt-in, network-bound (fetches upstream + CRD-catalog schemas).
    """

    def test_all_committed_manifests_are_schema_valid(self) -> None:
        rc = validator.main(["--verbose"])
        assert rc == 0

    def test_detects_a_schema_violation(self, tmp_path: Path) -> None:
        # Give kubeconform a manifest with an unknown field under -strict and
        # confirm it's reported — proves the online gate has teeth.
        bad = tmp_path / "bad"
        bad.mkdir()
        (bad / "bad-pod.yaml").write_text(
            "apiVersion: v1\nkind: Pod\nmetadata:\n  name: bad\nspec:\n"
            "  containers:\n  - name: x\n    imageBogusField: nginx\n"
        )
        rc, result = validator.run_kubeconform(bad)
        assert rc != 0
        failures = validator.format_failures(result)
        assert failures
        assert any("bad-pod.yaml" in f for f in failures)


# ── main() offline, against a scripted kubeconform ───────────────────────────
#
# The real binary is network-bound and opt-in above. Everything main() does
# around it -- input collection, rendering, envelope validation, exit-code
# policy -- is deterministic and worth pinning without the network. So these
# drive main() with a stand-in ``kubeconform`` executable that walks the
# rendered directory and emits exactly the JSON shape the pinned v0.8.0 emits,
# with a per-run behaviour chosen through an environment variable.


_FAKE_KUBECONFORM = r'''#!/usr/bin/env python3
"""Stand-in kubeconform: emit v0.8.0-shaped JSON for every rendered manifest."""
import json, os, sys
mode = os.environ.get("FAKE_KUBECONFORM_MODE", "valid")
# FAKE_KUBECONFORM_STATE names a file counting this binary's runs, so a mode
# can fail the first run only.
state = os.environ.get("FAKE_KUBECONFORM_STATE")
attempt = 1
if state:
    if os.path.exists(state):
        attempt = int(open(state, encoding="utf-8").read()) + 1
    with open(state, "w", encoding="utf-8") as handle:
        handle.write(str(attempt))
download_error = (
    "failed downloading schema at https://raw.githubusercontent.com/catalog/kind_v1.json: "
    "GET https://raw.githubusercontent.com/catalog/kind_v1.json giving up after 3 attempt(s)"
)
directory = sys.argv[-1]
files = sorted(
    os.path.join(root, name)
    for root, _dirs, names in os.walk(directory)
    for name in names
    if name.endswith((".yaml", ".yml"))
)
if mode == "silent-crash":
    sys.exit(3)
if mode == "garbage":
    sys.stdout.write("this is not json")
    sys.exit(0)
resources = []
download_fails = mode in ("download-down", "download-and-invalid") or (
    mode == "download-flake" and attempt == 1
)
for path in files:
    if mode == "invalid-first" and path == files[0]:
        resources.append({"filename": path, "kind": "Pod", "name": "bad", "version": "v1",
                          "status": "statusInvalid", "msg": "unknown field imageBogusField"})
    elif download_fails and path == files[0]:
        resources.append({"filename": path, "kind": "ClusterIssuer", "name": "ca",
                          "version": "cert-manager.io/v1", "status": "statusError",
                          "msg": download_error})
    elif mode == "download-and-invalid" and path == files[1]:
        resources.append({"filename": path, "kind": "Pod", "name": "bad", "version": "v1",
                          "status": "statusInvalid", "msg": "unknown field imageBogusField"})
    else:
        resources.append({"filename": path, "kind": "ConfigMap", "name": "ok", "version": "v1",
                          "status": "statusValid", "msg": ""})
if mode == "partial":
    resources = resources[:-1]  # drop one file's record: incomplete accounting
counts = {"valid": 0, "invalid": 0, "errors": 0, "skipped": 0}
for r in resources:
    counts[{"statusValid": "valid", "statusInvalid": "invalid", "statusError": "errors"}[
        r["status"]
    ]] += 1
json.dump({"resources": resources, "summary": counts}, sys.stdout)
sys.exit(1 if counts["invalid"] or counts["errors"] else (0 if mode != "nonzero-clean" else 4))
'''


@pytest.fixture
def fake_kubeconform(tmp_path: Path) -> Path:
    binary = tmp_path / "bin" / "kubeconform"
    binary.parent.mkdir()
    binary.write_text(_FAKE_KUBECONFORM, encoding="utf-8")
    binary.chmod(0o755)
    return binary


@pytest.fixture
def manifest_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "manifests"
    directory.mkdir()
    (directory / "a.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: a\n", encoding="utf-8"
    )
    (directory / "b.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: b\n", encoding="utf-8"
    )
    return directory


def _run_main(binary: Path, *args: str, mode: str = "valid", monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FAKE_KUBECONFORM_MODE", mode)
    return validator.main(["--kubeconform-binary", str(binary), *args])


class TestMainOffline:
    def test_a_clean_run_reports_ok_and_exits_zero(
        self,
        fake_kubeconform: Path,
        manifest_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc = _run_main(fake_kubeconform, "--path", str(manifest_dir), monkeypatch=monkeypatch)

        assert rc == 0
        assert "OK: 2 manifest(s) are schema-valid" in capsys.readouterr().out

    def test_verbose_lists_each_valid_resource(
        self,
        fake_kubeconform: Path,
        manifest_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc = _run_main(
            fake_kubeconform, "--path", str(manifest_dir), "--verbose", monkeypatch=monkeypatch
        )

        assert rc == 0
        out = capsys.readouterr().out
        assert out.count("ok    ") == 2
        assert "ConfigMap ok" in out

    def test_verbose_lists_only_the_valid_resources_of_a_mixed_result(
        self,
        fake_kubeconform: Path,
        manifest_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The invalid record belongs in the failure list, not the ``ok`` list."""
        rc = _run_main(
            fake_kubeconform,
            "--path",
            str(manifest_dir),
            "--verbose",
            mode="invalid-first",
            monkeypatch=monkeypatch,
        )

        assert rc == 1
        out = capsys.readouterr().out
        assert out.count("ok    ") == 1
        assert "Pod bad" not in [line for line in out.splitlines() if line.startswith("ok")]

    def test_a_schema_violation_is_listed_and_exits_one(
        self,
        fake_kubeconform: Path,
        manifest_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Exit 1 is reserved for real validation failures."""
        rc = _run_main(
            fake_kubeconform,
            "--path",
            str(manifest_dir),
            mode="invalid-first",
            monkeypatch=monkeypatch,
        )

        assert rc == 1
        out = capsys.readouterr().out
        assert "1 Kubernetes manifest validation problem(s) found" in out
        assert "unknown field imageBogusField" in out
        assert "SCHEMA_UNAVAILABLE_SKIPS" in out, "the remediation hint must be printed"

    def test_a_missing_binary_is_exit_two_with_a_pointer_to_the_docs(
        self,
        manifest_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Exit 2 keeps 'could not run' distinguishable from 'manifests are wrong'."""
        rc = validator.main(
            ["--kubeconform-binary", "definitely-not-on-path-xyz", "--path", str(manifest_dir)]
        )

        assert rc == 2
        err = capsys.readouterr().err
        assert "not found on PATH" in err
        assert "docs/MAINTENANCE.md" in err

    def test_no_files_at_all_is_exit_two(
        self,
        fake_kubeconform: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()

        rc = _run_main(fake_kubeconform, "--path", str(empty), monkeypatch=monkeypatch)

        assert rc == 2
        err = capsys.readouterr().err
        # The directory-with-no-manifests case is reported as an input error,
        # which takes the place of the generic "no files" message.
        assert "contains no Kubernetes YAML manifests" in err

    def test_a_bad_input_is_reported_but_good_inputs_are_still_validated(
        self,
        fake_kubeconform: Path,
        manifest_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """One missing path must not mask the report for the paths that exist."""
        rc = _run_main(
            fake_kubeconform,
            "--path",
            str(manifest_dir),
            "--path",
            str(tmp_path / "does-not-exist"),
            "--verbose",
            monkeypatch=monkeypatch,
        )

        assert rc == 2, "an input error takes precedence in the exit code"
        captured = capsys.readouterr()
        assert "path does not exist" in captured.err
        assert captured.out.count("ok    ") == 2, "the valid files were still validated"

    def test_unusable_json_is_exit_two_not_a_pass(
        self,
        fake_kubeconform: Path,
        manifest_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Garbage on stdout with exit 0 must fail closed, never read as OK."""
        rc = _run_main(
            fake_kubeconform, "--path", str(manifest_dir), mode="garbage", monkeypatch=monkeypatch
        )

        assert rc == 2
        assert "unusable JSON output" in capsys.readouterr().err

    def test_a_record_missing_for_one_file_is_exit_two(
        self,
        fake_kubeconform: Path,
        manifest_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Completeness is per rendered filename; a dropped record is not 'valid'."""
        rc = _run_main(
            fake_kubeconform, "--path", str(manifest_dir), mode="partial", monkeypatch=monkeypatch
        )

        assert rc == 2
        assert "no resource result was returned for input file(s)" in capsys.readouterr().err

    def test_a_silent_nonzero_exit_is_a_runtime_failure(
        self,
        fake_kubeconform: Path,
        manifest_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Non-zero with no JSON is an invocation error, reported as such."""
        rc = _run_main(
            fake_kubeconform,
            "--path",
            str(manifest_dir),
            mode="silent-crash",
            monkeypatch=monkeypatch,
        )

        assert rc == 2
        # No JSON at all is caught by the envelope check first.
        assert "unusable JSON output" in capsys.readouterr().err

    def test_a_nonzero_exit_with_clean_json_is_still_a_runtime_failure(
        self,
        fake_kubeconform: Path,
        manifest_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Valid-looking JSON does not excuse a non-zero process result."""
        rc = _run_main(
            fake_kubeconform,
            "--path",
            str(manifest_dir),
            mode="nonzero-clean",
            monkeypatch=monkeypatch,
        )

        assert rc == 2
        assert "exited non-zero without validation failures" in capsys.readouterr().err

    def test_no_strict_is_forwarded(
        self, fake_kubeconform: Path, manifest_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, list[str]] = {}
        real_run = validator.subprocess.run

        def spy(cmd, **kwargs):
            seen["cmd"] = list(cmd)
            return real_run(cmd, **kwargs)

        monkeypatch.setattr(validator.subprocess, "run", spy)
        _run_main(
            fake_kubeconform, "--path", str(manifest_dir), "--no-strict", monkeypatch=monkeypatch
        )

        assert "-strict" not in seen["cmd"]
        assert "-skip" in seen["cmd"], "the CRD skips must still be passed"


class TestInputCollectionEdges:
    """The ``collect_target_files`` branches the default targets never hit."""

    def test_a_glob_that_matches_directories_expands_them(self, tmp_path: Path) -> None:
        for name in ("one", "two"):
            sub = tmp_path / name
            sub.mkdir()
            (sub / "m.yaml").write_text("kind: ConfigMap\n", encoding="utf-8")
        (tmp_path / "loose.txt").write_text("not yaml", encoding="utf-8")

        files, errors = validator.collect_target_files((str(tmp_path / "*"),))

        assert errors == []
        assert sorted(path.parent.name for path in files) == ["one", "two"]

    def test_a_glob_matching_no_manifests_is_an_error(self, tmp_path: Path) -> None:
        (tmp_path / "notes.txt").write_text("x", encoding="utf-8")

        files, errors = validator.collect_target_files((str(tmp_path / "*.txt"),))

        assert files == []
        assert errors == [f"{tmp_path / '*.txt'}: glob matched no Kubernetes YAML manifests"]

    def test_an_explicit_non_manifest_yaml_is_refused(self, tmp_path: Path) -> None:
        """``pipeline-dag.yaml`` is GCO's own format, not a Kubernetes document."""
        dag = tmp_path / "pipeline-dag.yaml"
        dag.write_text("steps: []\n", encoding="utf-8")

        files, errors = validator.collect_target_files((str(dag),))

        assert files == []
        assert errors == [f"{dag}: explicit file is not a Kubernetes manifest"]


class TestEnvelopeValidationEdges:
    """The remaining shapes ``validate_kubeconform_output`` must fail closed on."""

    @staticmethod
    def _valid(filename: str = "one.yaml") -> dict:
        return {
            "filename": filename,
            "kind": "Namespace",
            "name": "one",
            "version": "v1",
            "status": "statusValid",
            "msg": "",
        }

    def test_a_non_object_resource_record_is_reported_by_index(self) -> None:
        result = {
            "resources": [self._valid(), "not-a-record"],
            "summary": {"valid": 1, "invalid": 0, "errors": 0, "skipped": 0},
        }

        errors = validator.validate_kubeconform_output(result, expected_filenames={"one.yaml"})

        assert "resources[1] is not an object" in errors

    def test_a_missing_summary_is_reported_and_stops_further_checks(self) -> None:
        errors = validator.validate_kubeconform_output(
            {"resources": [self._valid()]}, expected_filenames={"one.yaml"}
        )

        assert errors == ["'summary' is missing or is not an object"]

    @pytest.mark.parametrize(
        ("valid_count", "expected"),
        [
            pytest.param(True, "is missing or is not a non-negative integer", id="bool-is-not-int"),
            pytest.param(-1, "is missing or is not a non-negative integer", id="negative"),
            pytest.param("1", "is missing or is not a non-negative integer", id="string"),
            pytest.param(3, "summary.valid reports 3, but resources contain 1", id="disagrees"),
        ],
    )
    def test_summary_counts_are_type_checked_and_reconciled(
        self, valid_count: object, expected: str
    ) -> None:
        """``True`` is an ``int`` in Python; the check must not be fooled by it."""
        result = {
            "resources": [self._valid()],
            "summary": {"valid": valid_count, "invalid": 0, "errors": 0, "skipped": 0},
        }

        errors = validator.validate_kubeconform_output(result, expected_filenames={"one.yaml"})

        assert any(expected in error for error in errors)


class TestRunKubeconformArguments:
    def test_no_skips_omits_the_skip_flag_entirely(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An empty ``-skip`` would be passed as a literal empty string."""
        seen: dict[str, list[str]] = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = list(cmd)

            class _Done:
                returncode = 0
                stdout = "{}"

            return _Done()

        monkeypatch.setattr(validator.subprocess, "run", fake_run)

        validator.run_kubeconform(tmp_path, skip_gvks=())

        assert "-skip" not in seen["cmd"]


def test_main_reports_the_generic_no_files_message_for_a_bare_glob_miss(
    fake_kubeconform: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When collection yields nothing *and* no input error explains why."""
    # An input that is neither a glob, a file nor a directory can only be reached
    # through a path object that exists but is something else (a FIFO). Rather
    # than depend on that, exercise the branch the same way main() would see it:
    # no files, no errors.
    monkeypatch.setattr(validator, "collect_target_files", lambda targets: ([], []))
    monkeypatch.setenv("FAKE_KUBECONFORM_MODE", "valid")

    rc = validator.main(["--kubeconform-binary", str(fake_kubeconform), "--path", str(tmp_path)])

    assert rc == 2
    assert "no *.yaml/*.yml files found" in capsys.readouterr().err


def test_collect_target_files_reports_an_unsupported_input_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path that exists but is neither file nor directory (e.g. a FIFO)."""
    fifo = tmp_path / "pipe.yaml"
    os.mkfifo(fifo)

    files, errors = validator.collect_target_files((str(fifo),))

    assert files == []
    assert errors == [f"{fifo}: unsupported input type"]


# ── schema downloads that fail are retried ────────────────────────────────────

_DOWNLOAD_FAILURE = {
    "status": "statusError",
    "msg": "failed downloading schema at https://example.test/x.json: giving up after 3 attempt(s)",
}


class TestSchemaDownloadRetries:
    """A run whose only failures are schema downloads runs again, from one schema cache.

    kubeconform gives up on a download after three quick attempts, and a
    raw.githubusercontent.com outage of a minute or two once failed the job on
    a schema it could not fetch.
    """

    @staticmethod
    def _spy(monkeypatch: pytest.MonkeyPatch) -> tuple[list[list[str]], list[float]]:
        calls: list[list[str]] = []
        sleeps: list[float] = []
        real_run = validator.subprocess.run

        def spy(cmd, **kwargs):
            calls.append(list(cmd))
            return real_run(cmd, **kwargs)

        monkeypatch.setattr(validator.subprocess, "run", spy)
        # Only the retry's own pause: time.sleep is also how subprocess waits.
        monkeypatch.setattr(validator, "_sleep", sleeps.append)
        return calls, sleeps

    def test_a_download_that_recovers_passes_and_reuses_one_cache(
        self,
        fake_kubeconform: Path,
        manifest_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("FAKE_KUBECONFORM_STATE", str(tmp_path / "runs"))
        calls, sleeps = self._spy(monkeypatch)

        rc = _run_main(
            fake_kubeconform,
            "--path",
            str(manifest_dir),
            mode="download-flake",
            monkeypatch=monkeypatch,
        )

        captured = capsys.readouterr()
        assert rc == 0
        assert "OK: 2 manifest(s) are schema-valid" in captured.out
        assert sleeps == [validator.SCHEMA_DOWNLOAD_RETRY_DELAYS[0]]
        assert "retrying in 15s (attempt 2 of 3)" in captured.err
        assert len(calls) == 2
        caches = {cmd[cmd.index("-cache") + 1] for cmd in calls}
        assert len(caches) == 1, "every attempt reads the same schema cache"
        (cache,) = caches
        # Outside the rendered tree (kubeconform would read it as manifests),
        # and gone with the run.
        assert not Path(cache).is_relative_to(Path(calls[0][-1]))
        assert not Path(cache).exists()

    def test_downloads_that_keep_failing_exit_two_after_every_attempt(
        self,
        fake_kubeconform: Path,
        manifest_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        calls, sleeps = self._spy(monkeypatch)

        rc = _run_main(
            fake_kubeconform,
            "--path",
            str(manifest_dir),
            mode="download-down",
            monkeypatch=monkeypatch,
        )

        out = capsys.readouterr().out
        assert rc == 2, "a network failure is not a validation failure"
        assert sleeps == list(validator.SCHEMA_DOWNLOAD_RETRY_DELAYS)
        assert len(calls) == len(validator.SCHEMA_DOWNLOAD_RETRY_DELAYS) + 1
        assert "could not download 1 schema(s) in 3 attempts" in out
        assert "failed downloading schema at" in out
        assert "No manifest was found invalid" in out
        assert "Fix the manifest" not in out

    def test_any_other_failure_is_reported_at_once(
        self,
        fake_kubeconform: Path,
        manifest_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        calls, sleeps = self._spy(monkeypatch)

        rc = _run_main(
            fake_kubeconform,
            "--path",
            str(manifest_dir),
            mode="download-and-invalid",
            monkeypatch=monkeypatch,
        )

        out = capsys.readouterr().out
        assert rc == 1
        assert (len(calls), sleeps) == (1, [])
        assert "2 Kubernetes manifest validation problem(s) found" in out
        assert "Fix the manifest" in out

    def test_no_delays_means_one_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        runs: list[dict[str, object]] = []

        def fake_run(directory: Path, **kwargs: object) -> tuple[int, object]:
            runs.append(kwargs)
            return 1, {"resources": [_DOWNLOAD_FAILURE]}

        monkeypatch.setattr(validator, "run_kubeconform", fake_run)
        rc, result = validator.run_kubeconform_retrying_downloads(
            Path("rendered"), schema_cache=Path("cache"), retry_delays=(), strict=False
        )
        assert (rc, result) == (1, {"resources": [_DOWNLOAD_FAILURE]})
        assert runs == [{"schema_cache": Path("cache"), "strict": False}]

    @pytest.mark.parametrize(
        ("result", "expected"),
        [
            ({"resources": [_DOWNLOAD_FAILURE]}, True),
            (
                {
                    "resources": [
                        "not-a-record",
                        {"status": "statusValid", "msg": ""},
                        {
                            "status": "statusError",
                            "msg": "error while downloading schema at https://example.test/x.json"
                            " - received HTTP status 503",
                        },
                    ]
                },
                True,
            ),
            ({"resources": [{"status": "statusValid", "msg": ""}]}, False),
            ({"resources": [_DOWNLOAD_FAILURE, {"status": "statusInvalid", "msg": "bad"}]}, False),
            ({"resources": [{**_DOWNLOAD_FAILURE, "status": "statusInvalid"}]}, False),
            (
                {"resources": [{"status": "statusError", "msg": "could not find schema for Foo"}]},
                False,
            ),
            ({"resources": [{"status": "statusError", "msg": None}]}, False),
            ({"resources": "not-a-list"}, False),
            ({}, False),
            ("not-a-result", False),
        ],
        ids=[
            "download",
            "http-status",
            "nothing-failed",
            "and-invalid",
            "invalid-wording",
            "schema-missing",
            "no-message",
            "resources-not-a-list",
            "empty",
            "not-a-dict",
        ],
    )
    def test_only_schema_download_failures_count(self, result: object, expected: bool) -> None:
        assert validator.only_schema_downloads_failed(result) is expected

    def test_the_cache_flag_is_passed_only_when_asked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[list[str]] = []

        class _Done:
            returncode = 0
            stdout = '{"resources": [], "summary": {}}'

        def fake_run(cmd, **_kwargs):
            seen.append(list(cmd))
            return _Done()

        monkeypatch.setattr(validator.subprocess, "run", fake_run)
        cache = tmp_path / "cache"
        validator.run_kubeconform(tmp_path, kubernetes_version="1.37.0", schema_cache=cache)
        validator.run_kubeconform(tmp_path, kubernetes_version="1.37.0")
        assert seen[0][-3:] == ["-cache", str(cache), str(tmp_path)]
        assert "-cache" not in seen[1]
