"""Tests for the Prometheus Operator CRD step of the helm installer.

kube-prometheus-stack ships the Prometheus Operator's CRDs in its ``crds/``
directory, which Helm installs on a first install and never upgrades. The
installer therefore applies the pinned, verified CRDs of the Operator release
the chart ships, server-side and before the chart's ``helm upgrade --install``,
waits until they are Established, and runs Helm with ``--skip-crds``. Release
validation then proves the live CRDs carry the pinned Operator version.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest
import yaml

from tests._lambda_imports import load_lambda_module

helm_handler = load_lambda_module("helm-installer")

CHARTS_YAML = Path(__file__).resolve().parents[1] / "lambda" / "helm-installer" / "charts.yaml"
KPS = "kube-prometheus-stack"
VERSION_ANNOTATION = "operator.prometheus.io/version"

# The ten CRDs kube-prometheus-stack ships in charts/crds/crds/.
PROMETHEUS_OPERATOR_CRD_PLURALS = (
    "alertmanagerconfigs",
    "alertmanagers",
    "podmonitors",
    "probes",
    "prometheusagents",
    "prometheuses",
    "prometheusrules",
    "scrapeconfigs",
    "servicemonitors",
    "thanosrulers",
)


def _crd(
    name: str = "prometheuses.monitoring.coreos.com",
    *,
    version: str | None = helm_handler.PROMETHEUS_OPERATOR_VERSION,
    established: bool = True,
) -> dict:
    metadata: dict = {"name": name}
    if version is not None:
        metadata["annotations"] = {VERSION_ANNOTATION: version}
    return {
        "apiVersion": "apiextensions.k8s.io/v1",
        "kind": "CustomResourceDefinition",
        "metadata": metadata,
        "status": {
            "conditions": [{"type": "Established", "status": "True" if established else "False"}]
        },
    }


def _bundle(body: bytes, *, name: str = "test-prometheus-bundle", annotation=None):
    return helm_handler._PinnedManifestBundle(
        name=name,
        url=f"https://example.test/{name}.yaml",
        size=len(body),
        sha256=hashlib.sha256(body).hexdigest(),
        object_count=1,
        crd_count=1,
        version_annotation=annotation,
    )


def _response(body: bytes) -> MagicMock:
    response = MagicMock()
    response.status = 200
    response.data = body
    return response


def _pool(body: bytes) -> MagicMock:
    pool = MagicMock()
    pool.request.return_value = _response(body)
    return pool


def _verified_stub(resources_by_bundle: dict[str, list[dict]]):
    @helm_handler.contextlib.contextmanager
    def verified(bundle):
        yield f"/tmp/{bundle.name}.yaml", resources_by_bundle[bundle.name]

    return verified


class TestPinnedPrometheusOperatorCrds:
    """The pinned bundles, the chart version and the --skip-crds key stay paired."""

    def test_chart_version_matches_the_pinned_crd_bundles(self):
        charts = yaml.safe_load(CHARTS_YAML.read_text(encoding="utf-8"))["charts"]
        # A kube-prometheus-stack bump must move PROMETHEUS_OPERATOR_VERSION and
        # PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES to the Operator release the new
        # chart ships (its Chart.yaml appVersion), then this pairing.
        assert charts[KPS]["version"] == helm_handler.PROMETHEUS_OPERATOR_CRDS_CHART_VERSION

    def test_bundles_cover_every_chart_crd_at_one_operator_version(self):
        version = helm_handler.PROMETHEUS_OPERATOR_VERSION
        assert re.fullmatch(r"\d+\.\d+\.\d+", version)
        bundles = helm_handler.PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES
        expected_urls = [
            "https://raw.githubusercontent.com/prometheus-operator/prometheus-operator/"
            f"v{version}/example/prometheus-operator-crd/monitoring.coreos.com_{plural}.yaml"
            for plural in PROMETHEUS_OPERATOR_CRD_PLURALS
        ]
        assert [bundle.url for bundle in bundles] == expected_urls
        assert len({bundle.name for bundle in bundles}) == len(bundles)
        for bundle in bundles:
            assert bundle.object_count == bundle.crd_count == 1
            assert bundle.size > 0
            assert re.fullmatch(r"[0-9a-f]{64}", bundle.sha256)
            assert bundle.version_annotation == (VERSION_ANNOTATION, version)

    def test_only_kube_prometheus_stack_skips_chart_crds(self):
        charts = yaml.safe_load(CHARTS_YAML.read_text(encoding="utf-8"))["charts"]
        skipping = {name for name, config in charts.items() if config.get("skip_crds")}
        # --skip-crds is safe only where the installer applies the chart's CRDs
        # itself and waits for them: these Operator CRDs, the JobSet CRD of
        # kubeflow-trainer's subchart (tests/test_helm_installer_jobset_crds.py),
        # and the crds/ files of the load balancer controller and KubeRay
        # (tests/test_helm_installer_lbc_kuberay_crds.py).
        assert skipping == {
            KPS,
            helm_handler.KUBEFLOW_TRAINER_CHART_NAME,
            helm_handler.LBC_CHART_NAME,
            helm_handler.KUBERAY_CHART_NAME,
        }
        assert charts[KPS]["skip_crds"] is True


class TestManifestLoader:
    """CRD manifests parse the way the API server reads them."""

    def test_bare_equals_sign_is_the_string_kubernetes_reads(self):
        text = "a: 1\nenum:\n  - '!='\n  - =\n  - =~\n---\n---\nb: 2\n"
        assert helm_handler._load_manifest_documents(text) == [
            {"a": 1, "enum": ["!=", "=", "=~"]},
            None,
            {"b": 2},
        ]
        # Plain safe_load still rejects it; only the installer's loader adds "=".
        with pytest.raises(yaml.constructor.ConstructorError):
            yaml.safe_load("- =")

    def test_empty_manifest_has_no_documents(self):
        assert helm_handler._load_manifest_documents("") == []

    def test_loader_keeps_rejecting_unsafe_tags(self):
        with pytest.raises(yaml.constructor.ConstructorError):
            helm_handler._load_manifest_documents("!!python/object/apply:os.system ['true']")

    def test_the_loader_runs_on_libyaml_when_the_wheel_ships_it(self):
        base = yaml.CSafeLoader if yaml.__with_libyaml__ else yaml.SafeLoader
        assert issubclass(helm_handler._ManifestLoader, base)

    def test_the_pure_python_loader_reads_the_same(self):
        """Both bases construct the same documents, the ``=`` scalar included."""
        text = (
            "apiVersion: apiextensions.k8s.io/v1\n"
            "kind: CustomResourceDefinition\n"
            "metadata: {name: x.example.test, annotations: {v: '0.96.0'}}\n"
            "spec:\n  versions:\n  - name: v1\n    served: true\n"
            "    schema: {openAPIV3Schema: {type: object, properties:"
            " {op: {enum: [=, '!=', =~]}, n: {default: 1.0, maximum: 65535}}}}\n"
            "---\nb: 2\n"
        )
        pure = helm_handler._manifest_loader_on(yaml.SafeLoader)
        assert list(yaml.load_all(text, Loader=pure)) == helm_handler._load_manifest_documents(text)
        with pytest.raises(yaml.constructor.ConstructorError):
            list(yaml.load_all("!!python/object/apply:os.system ['true']", Loader=pure))


class TestVersionAnnotation:
    """Downloads and live CRDs must carry the pinned Operator version."""

    def test_verified_download_accepts_the_pinned_version_and_an_equals_enum(self):
        crd = _crd()
        crd["spec"] = {"enum": ["!=", "="]}
        body = yaml.safe_dump(crd).replace("- '='", "- =").encode("utf-8")
        assert b"- =\n" in body
        bundle = _bundle(body, annotation=(VERSION_ANNOTATION, "0.96.0"))
        with (
            patch.object(helm_handler.urllib3, "PoolManager", return_value=_pool(body)),
            helm_handler._verified_crd_bundle(bundle) as (_path, resources),
        ):
            assert resources == [crd]

    def test_verified_download_rejects_another_version(self):
        body = yaml.safe_dump(_crd(version="0.94.2")).encode("utf-8")
        bundle = _bundle(body, annotation=(VERSION_ANNOTATION, "0.96.0"))
        with (
            patch.object(helm_handler.urllib3, "PoolManager", return_value=_pool(body)),
            pytest.raises(RuntimeError, match=r"has operator.prometheus.io/version='0.94.2'"),
            helm_handler._verified_crd_bundle(bundle),
        ):
            pytest.fail("a bundle of another version must not be yielded")

    def test_non_crd_objects_are_not_checked(self):
        objects = [
            {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "x"}},
            _crd(),
        ]
        helm_handler._require_version_annotation(objects, (VERSION_ANNOTATION, "0.96.0"), "t")

    def test_missing_annotation_names_the_crd(self):
        with pytest.raises(
            RuntimeError,
            match=(
                r"live b: apiextensions.k8s.io/v1/CustomResourceDefinition "
                r"probes.monitoring.coreos.com has operator.prometheus.io/version=None"
            ),
        ):
            helm_handler._require_version_annotation(
                [_crd("probes.monitoring.coreos.com", version=None)],
                (VERSION_ANNOTATION, "0.96.0"),
                "live b",
            )


class TestApplyPrometheusOperatorCrds:
    """The CRDs are applied server-side, forced, in order, then waited for."""

    def test_applies_each_bundle_then_waits_for_every_crd(self):
        bundles = (
            _bundle(b"x", name="first"),
            _bundle(b"y", name="second"),
        )
        resources = {
            "first": [_crd("first.monitoring.coreos.com")],
            "second": [
                {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "c"}},
                _crd("second.monitoring.coreos.com"),
            ],
        }
        calls = []

        def run_kubectl(args, kubeconfig, **kwargs):
            calls.append((args, kubeconfig, kwargs))
            return 0, "ok", ""

        with (
            patch.object(helm_handler, "PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES", bundles),
            patch.object(
                helm_handler, "_verified_crd_bundle", side_effect=_verified_stub(resources)
            ),
            patch.object(helm_handler, "run_kubectl", side_effect=run_kubectl),
        ):
            evidence = helm_handler._apply_prometheus_operator_crds("/tmp/kc")

        apply_args = [
            "apply",
            "--server-side=true",
            "--force-conflicts",
            "--field-manager=gco-helm-installer",
            "-f",
        ]
        assert calls == [
            (
                [*apply_args, "/tmp/first.yaml"],
                "/tmp/kc",
                {"command_timeout_seconds": helm_handler.CRD_BUNDLE_APPLY_COMMAND_TIMEOUT_SECONDS},
            ),
            (
                [*apply_args, "/tmp/second.yaml"],
                "/tmp/kc",
                {"command_timeout_seconds": helm_handler.CRD_BUNDLE_APPLY_COMMAND_TIMEOUT_SECONDS},
            ),
            (
                [
                    "wait",
                    "--for=condition=Established",
                    f"--timeout={helm_handler.CRD_ESTABLISHED_TIMEOUT}",
                    "crd/first.monitoring.coreos.com",
                    "crd/second.monitoring.coreos.com",
                ],
                "/tmp/kc",
                {"command_timeout_seconds": helm_handler.CRD_ESTABLISHED_COMMAND_TIMEOUT_SECONDS},
            ),
        ]
        assert evidence == [
            {"bundle": "first", "object_count": 1, "crd_count": 1, "sha256": bundles[0].sha256},
            {"bundle": "second", "object_count": 2, "crd_count": 1, "sha256": bundles[1].sha256},
        ]

    def test_uses_the_pinned_bundles_and_waits(self):
        with patch.object(helm_handler, "_apply_crd_bundles", return_value=["e"]) as apply:
            assert helm_handler._apply_prometheus_operator_crds("/tmp/kc") == ["e"]
        apply.assert_called_once_with(
            helm_handler.PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES, "/tmp/kc", wait_established=True
        )

    def test_apply_failure_stops_before_later_bundles_and_the_wait(self):
        bundles = (_bundle(b"x", name="first"), _bundle(b"y", name="second"))
        resources = {"first": [_crd("first.monitoring.coreos.com")], "second": [_crd()]}
        with (
            patch.object(
                helm_handler, "_verified_crd_bundle", side_effect=_verified_stub(resources)
            ),
            patch.object(
                helm_handler, "run_kubectl", return_value=(1, "", "the server rejected it")
            ) as run_kubectl,
            pytest.raises(RuntimeError, match="failed to apply first: the server rejected it"),
        ):
            helm_handler._apply_crd_bundles(bundles, "/tmp/kc", wait_established=True)
        assert run_kubectl.call_count == 1

    def test_wait_failure_is_an_error(self):
        bundles = (_bundle(b"x", name="first"),)
        resources = {"first": [_crd("first.monitoring.coreos.com")]}
        with (
            patch.object(
                helm_handler, "_verified_crd_bundle", side_effect=_verified_stub(resources)
            ),
            patch.object(
                helm_handler,
                "run_kubectl",
                side_effect=[(0, "applied", ""), (1, "", "timed out waiting for the condition")],
            ) as run_kubectl,
            patch.object(helm_handler.time, "sleep") as sleep,
            pytest.raises(
                RuntimeError,
                match="applied CRDs did not become Established: timed out waiting",
            ),
        ):
            helm_handler._apply_crd_bundles(bundles, "/tmp/kc", wait_established=True)
        # A wait that timed out is final: the apply, then one wait.
        assert run_kubectl.call_count == 2
        sleep.assert_not_called()

    _CONDITIONS_UNSET = (
        "error: .status.conditions accessor error: <nil> is of the type <nil>, "
        "expected []interface{}"
    )

    def test_a_wait_that_ran_before_the_crd_had_conditions_is_run_again(self):
        """The API server stores a new CRD with ``conditions: null`` until its
        controllers write the first one, and ``kubectl wait`` fails on that at
        once instead of waiting. The JobSet CRD step of a kind job failed that
        way 200 ms after its apply."""
        bundles = (_bundle(b"x", name="first"),)
        resources = {"first": [_crd("first.monitoring.coreos.com")]}
        with (
            patch.object(
                helm_handler, "_verified_crd_bundle", side_effect=_verified_stub(resources)
            ),
            patch.object(
                helm_handler,
                "run_kubectl",
                side_effect=[
                    (0, "applied", ""),
                    (1, "", self._CONDITIONS_UNSET),
                    (1, self._CONDITIONS_UNSET, ""),
                    (0, "condition met", ""),
                ],
            ) as run_kubectl,
            patch.object(helm_handler.time, "sleep") as sleep,
        ):
            evidence = helm_handler._apply_crd_bundles(bundles, "/tmp/kc", wait_established=True)
        assert [item["bundle"] for item in evidence] == ["first"]
        waits = [call for call in run_kubectl.call_args_list if call.args[0][0] == "wait"]
        assert len(waits) == 3
        assert waits[0] == waits[1] == waits[2]
        assert [call.args for call in sleep.call_args_list] == [
            (helm_handler.CRD_ESTABLISHED_RETRY_DELAY_SECONDS,)
        ] * 2

    def test_a_crd_that_never_gets_conditions_fails_after_the_last_attempt(self):
        bundles = (_bundle(b"x", name="first"),)
        resources = {"first": [_crd("first.monitoring.coreos.com")]}
        attempts = helm_handler.CRD_ESTABLISHED_WAIT_ATTEMPTS
        with (
            patch.object(
                helm_handler, "_verified_crd_bundle", side_effect=_verified_stub(resources)
            ),
            patch.object(
                helm_handler,
                "run_kubectl",
                side_effect=[(0, "applied", ""), *[(1, "", self._CONDITIONS_UNSET)] * attempts],
            ) as run_kubectl,
            patch.object(helm_handler.time, "sleep") as sleep,
            pytest.raises(
                RuntimeError,
                match=r"applied CRDs did not become Established: error: \.status\.conditions",
            ),
        ):
            helm_handler._apply_crd_bundles(bundles, "/tmp/kc", wait_established=True)
        assert attempts > 1
        assert run_kubectl.call_count == 1 + attempts
        assert sleep.call_count == attempts - 1

    def test_the_docs_state_the_retry_the_constants_give(self):
        """The installer's README and the CI reference describe the retry in words."""
        assert helm_handler.CRD_ESTABLISHED_WAIT_ATTEMPTS == 5
        assert helm_handler.CRD_ESTABLISHED_RETRY_DELAY_SECONDS == 1.0
        assert helm_handler.CRD_ESTABLISHED_TIMEOUT == "25s"
        root = Path(__file__).resolve().parents[1]
        readme = (root / "lambda/helm-installer/README.md").read_text(encoding="utf-8")
        assert "again, a second later, up to five times in all" in readme
        assert "its own 25-second timeout included" in readme
        ci = (root / ".github/CI.md").read_text(encoding="utf-8")
        assert "again, a second later, up to five times in all" in ci

    def test_bundles_without_crds_need_no_wait(self):
        bundles = (_bundle(b"x", name="first"),)
        resources = {
            "first": [{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "c"}}]
        }
        with (
            patch.object(
                helm_handler, "_verified_crd_bundle", side_effect=_verified_stub(resources)
            ),
            patch.object(helm_handler, "run_kubectl", return_value=(0, "", "")) as run_kubectl,
        ):
            helm_handler._apply_crd_bundles(bundles, "/tmp/kc", wait_established=True)
        assert run_kubectl.call_count == 1

    def test_download_failure_applies_nothing(self):
        bundle = _bundle(b"x")
        response = _response(b"x")
        response.status = 404
        pool = MagicMock()
        pool.request.return_value = response
        with (
            patch.object(helm_handler.urllib3, "PoolManager", return_value=pool),
            patch.object(helm_handler, "run_kubectl") as run_kubectl,
            pytest.raises(RuntimeError, match="HTTP 404"),
        ):
            helm_handler._apply_crd_bundles((bundle,), "/tmp/kc", wait_established=True)
        run_kubectl.assert_not_called()


class TestChartCrdDispatch:
    """Each chart gets its own CRD step; other charts get none."""

    def test_load_balancer_controller_gets_the_gateway_bundles(self):
        with (
            patch.object(helm_handler, "_apply_gateway_crds", return_value=["g"]) as gateway,
            patch.object(helm_handler, "_apply_lbc_crds", return_value=["l"]) as lbc,
            patch.object(helm_handler, "_apply_prometheus_operator_crds") as prometheus,
        ):
            assert helm_handler._apply_chart_crds(helm_handler.LBC_CHART_NAME, "/tmp/kc") == [
                "g",
                "l",
            ]
        gateway.assert_called_once_with("/tmp/kc")
        lbc.assert_called_once_with("/tmp/kc")
        prometheus.assert_not_called()

    def test_kube_prometheus_stack_gets_the_operator_crds(self):
        with (
            patch.object(helm_handler, "_apply_gateway_crds") as gateway,
            patch.object(helm_handler, "_apply_prometheus_operator_crds", return_value=["p"]) as op,
        ):
            assert helm_handler._apply_chart_crds(KPS, "/tmp/kc") == ["p"]
        op.assert_called_once_with("/tmp/kc")
        gateway.assert_not_called()

    def test_other_charts_get_no_crd_step(self):
        with (
            patch.object(helm_handler, "_apply_gateway_crds") as gateway,
            patch.object(helm_handler, "_apply_prometheus_operator_crds") as prometheus,
            patch.object(helm_handler, "run_kubectl") as run_kubectl,
        ):
            assert helm_handler._apply_chart_crds("keda", "/tmp/kc") == []
        gateway.assert_not_called()
        prometheus.assert_not_called()
        run_kubectl.assert_not_called()


class TestSkipCrds:
    """``skip_crds: true`` makes Helm leave the chart's crds/ to the installer."""

    @staticmethod
    def _helm_args(config):
        with (
            patch.object(helm_handler, "add_helm_repo", return_value=True),
            patch.object(helm_handler, "_clear_stuck_release", return_value=False),
            patch.object(helm_handler, "run_helm", return_value=(0, "", "")) as run_helm,
        ):
            assert helm_handler.install_chart(KPS, config, "/tmp/kc")[0] is True
        return run_helm.call_args.args[0]

    def test_skip_crds_adds_the_helm_flag(self):
        config = yaml.safe_load(CHARTS_YAML.read_text(encoding="utf-8"))["charts"][KPS]
        args = self._helm_args(config)
        assert args[:2] == ["upgrade", "--install"]
        assert "--skip-crds" in args
        assert (
            args[args.index("--version") + 1] == helm_handler.PROMETHEUS_OPERATOR_CRDS_CHART_VERSION
        )

    def test_charts_without_the_key_keep_helm_crd_handling(self):
        args = self._helm_args(
            {"repo_name": "r", "repo_url": "https://example.test", "chart": "c", "version": "1"}
        )
        assert "--skip-crds" not in args


class TestInstallerOrdering:
    """The CRD step runs before the chart's Helm upgrade, and only for an enabled chart."""

    _EVENT = {"Action": "install_chart", "Chart": KPS, "ClusterName": "c", "Region": "r"}

    def test_enabled_chart_applies_crds_before_helm(self):
        order = []
        with (
            patch.object(helm_handler, "configure_kubeconfig", return_value="/tmp/kc"),
            patch.object(
                helm_handler,
                "_apply_prometheus_operator_crds",
                side_effect=lambda kc: order.append(("crds", kc)) or [],
            ),
            patch.object(
                helm_handler,
                "install_chart",
                side_effect=lambda name, config, kc, overrides: (
                    order.append(("helm", name, config.get("skip_crds"))) or (True, "ok")
                ),
            ),
            patch.object(helm_handler, "_record_addon_status"),
            patch.object(helm_handler.os, "remove"),
        ):
            result = helm_handler.handle_task({**self._EVENT, "EnabledCharts": [KPS]})
        assert result["status"] == "installed"
        assert order == [("crds", "/tmp/kc"), ("helm", KPS, True)]

    def test_crd_failure_leaves_the_release_alone_and_cleans_up(self):
        with (
            patch.object(helm_handler, "configure_kubeconfig", return_value="/tmp/kc"),
            patch.object(
                helm_handler,
                "_apply_prometheus_operator_crds",
                side_effect=RuntimeError("SHA-256 mismatch"),
            ),
            patch.object(helm_handler, "install_chart") as install,
            patch.object(helm_handler, "_record_addon_status"),
            patch.object(helm_handler.os, "remove") as remove,
            pytest.raises(RuntimeError, match="SHA-256 mismatch"),
        ):
            helm_handler.handle_task({**self._EVENT, "EnabledCharts": [KPS]})
        install.assert_not_called()
        remove.assert_called_once_with("/tmp/kc")

    def test_disabled_chart_uninstalls_and_leaves_the_crds(self):
        with (
            patch.object(helm_handler, "configure_kubeconfig", return_value="/tmp/kc"),
            patch.object(helm_handler, "_apply_prometheus_operator_crds") as apply_crds,
            patch.object(
                helm_handler, "uninstall_chart", return_value=(True, "not found")
            ) as uninstall,
            patch.object(helm_handler, "run_kubectl") as run_kubectl,
            patch.object(helm_handler, "_record_addon_status"),
            patch.object(helm_handler.os, "remove"),
        ):
            result = helm_handler.handle_task({**self._EVENT, "EnabledCharts": []})
        assert result["status"] == "uninstalled"
        apply_crds.assert_not_called()
        run_kubectl.assert_not_called()
        uninstall.assert_called_once_with(KPS, "monitoring", "/tmp/kc")
        # The uninstall's custom-resource cleanup deletes only the operator's
        # workloads, in the release namespace, and helm uninstall never removes
        # the CRDs.
        assert helm_handler.CHART_CUSTOM_RESOURCE_TYPES[KPS] == {
            "prometheuses.monitoring.coreos.com",
            "prometheusagents.monitoring.coreos.com",
            "alertmanagers.monitoring.coreos.com",
            "thanosrulers.monitoring.coreos.com",
        }
        assert KPS in helm_handler.CHART_CUSTOM_RESOURCES_IN_RELEASE_NAMESPACE

    def test_legacy_custom_resource_applies_crds_before_helm(self):
        order = []
        charts = {
            "charts": {
                KPS: {
                    "enabled": True,
                    "repo_name": "prometheus-community",
                    "repo_url": "https://example.test",
                    "chart": KPS,
                    "version": "1",
                    "namespace": "monitoring",
                }
            }
        }
        event = {
            "RequestType": "Create",
            "LogicalResourceId": "HelmCharts",
            "ResourceProperties": {"ClusterName": "c", "Region": "r", "EnabledCharts": [KPS]},
        }
        with (
            patch.object(helm_handler, "load_charts_config", return_value=charts),
            patch.object(helm_handler, "configure_kubeconfig", return_value="/tmp/kc"),
            patch.object(
                helm_handler,
                "_apply_prometheus_operator_crds",
                side_effect=lambda kc: order.append("crds") or [],
            ),
            patch.object(
                helm_handler,
                "install_chart",
                side_effect=lambda name, *_: order.append(name) or (True, "Successfully"),
            ),
            patch.object(helm_handler, "send_response") as send,
            patch.object(helm_handler.os, "remove"),
        ):
            helm_handler.lambda_handler(event, MagicMock())
        assert order == ["crds", KPS]
        assert send.call_args.args[2] == helm_handler.SUCCESS


class TestPrometheusOperatorCrdValidation:
    """Release validation proves the live CRDs are the pinned release."""

    def _validate(self, live):
        bundle = _bundle(b"x", annotation=(VERSION_ANNOTATION, "0.96.0"))
        with (
            patch.object(helm_handler, "PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES", (bundle,)),
            patch.object(
                helm_handler,
                "_verified_crd_bundle",
                side_effect=_verified_stub({bundle.name: [_crd()]}),
            ),
            patch.object(
                helm_handler,
                "run_kubectl",
                return_value=(0, json.dumps({"kind": "List", "items": [live]}), ""),
            ),
        ):
            return bundle, helm_handler._validate_prometheus_operator_crds(
                "/tmp/kc", helm_handler.time.monotonic() + 60
            )

    def test_live_crds_at_the_pinned_version_validate(self):
        bundle, evidence = self._validate(_crd())
        assert evidence == [
            {"bundle": bundle.name, "object_count": 1, "crd_count": 1, "sha256": bundle.sha256}
        ]

    def test_live_crds_left_at_an_older_version_fail(self):
        with pytest.raises(RuntimeError, match=r"live test-prometheus-bundle: .* has .*='0.94.2'"):
            self._validate(_crd(version="0.94.2"))

    def test_live_crds_must_be_established(self):
        with pytest.raises(RuntimeError, match="Established=True"):
            self._validate(_crd(established=False))

    @staticmethod
    def _validate_releases(enabled, prometheus):
        charts = {
            "charts": {
                KPS: {"chart": KPS, "version": "94.3.0", "namespace": "monitoring"},
            }
        }
        with (
            patch.object(helm_handler, "load_charts_config", return_value=charts),
            patch.object(helm_handler, "_validate_gateway_crds") as gateway,
            patch.object(
                helm_handler, "_validate_prometheus_operator_crds", side_effect=prometheus
            ) as validate_crds,
            patch.object(helm_handler, "_validate_enabled_release", return_value=3),
            patch.object(helm_handler, "_validate_disabled_release"),
        ):
            evidence = helm_handler.validate_releases({"EnabledCharts": enabled}, "/tmp/kc")
        gateway.assert_not_called()
        return evidence, validate_crds

    def test_validate_releases_counts_the_crds_of_an_enabled_chart(self):
        crd_evidence = [{"bundle": "b", "object_count": 10, "crd_count": 10, "sha256": "s"}]
        evidence, validate_crds = self._validate_releases([KPS], lambda kc, deadline: crd_evidence)
        assert validate_crds.call_args.args[0] == "/tmp/kc"
        assert evidence["prometheus_operator_crd_bundles"] == crd_evidence
        assert evidence["gateway_crd_bundles"] == []
        assert evidence["expected_resource_count"] == evidence["validated_resource_count"] == 13

    def test_validate_releases_skips_the_crds_of_a_disabled_chart(self):
        evidence, validate_crds = self._validate_releases([], None)
        validate_crds.assert_not_called()
        assert evidence["prometheus_operator_crd_bundles"] == []
        assert evidence["expected_resource_count"] == 0

    def test_validate_releases_reports_a_crd_failure(self):
        def fail(kubeconfig, deadline):
            raise RuntimeError("has operator.prometheus.io/version='0.94.2'")

        with pytest.raises(
            RuntimeError, match="pinned Prometheus Operator CRD validation failed: has operator"
        ):
            self._validate_releases([KPS], fail)

    def test_validate_releases_propagates_a_timeout(self):
        def timeout(kubeconfig, deadline):
            raise helm_handler._ValidationTimeout("budget")

        with pytest.raises(helm_handler._ValidationTimeout, match="budget"):
            self._validate_releases([KPS], timeout)


def test_gateway_wrappers_keep_their_bundles_and_wait_until_established():
    # Controller v3.8.0 detects the Gateway CRDs once, at startup.
    with patch.object(helm_handler, "_apply_crd_bundles", return_value=[]) as apply:
        helm_handler._apply_gateway_crds("/tmp/kc")
    assert apply.call_args == call(
        helm_handler.PINNED_GATEWAY_CRD_BUNDLES, "/tmp/kc", wait_established=True
    )
    with patch.object(helm_handler, "_validate_crd_bundles", return_value=[]) as validate:
        helm_handler._validate_gateway_crds("/tmp/kc", 1.0)
    assert validate.call_args == call(helm_handler.PINNED_GATEWAY_CRD_BUNDLES, "/tmp/kc", 1.0)
