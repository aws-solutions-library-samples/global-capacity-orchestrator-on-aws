"""Tests for the CRD steps of the helm installer's LBC and KubeRay charts.

The aws-load-balancer-controller and kuberay-operator charts ship CRDs in
their ``crds/`` directories, which Helm installs on a first install and never
upgrades. The installer therefore applies the pinned copies (the upstream
files at the chart's tag) server-side before each chart's ``helm upgrade
--install``, waits until they are Established, and runs Helm with
``--skip-crds``. Their CRDs carry no release marker (controller-gen's version
is the same across the charts GCO pinned), so release validation compares
each live CRD's versions and schema shape with the pinned file.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest
import yaml

from tests._lambda_imports import load_lambda_module

helm_handler = load_lambda_module("helm-installer")

CHARTS_YAML = Path(__file__).resolve().parents[1] / "lambda" / "helm-installer" / "charts.yaml"
LBC = "aws-load-balancer-controller"
KUBERAY = "kuberay-operator"


def _charts() -> dict:
    return yaml.safe_load(CHARTS_YAML.read_text(encoding="utf-8"))["charts"]


def _crd(
    name: str = "targetgroupbindings.elbv2.k8s.aws",
    *,
    protocols: tuple[str, ...] = ("HTTP", "GENEVE"),
    extra_field: bool = False,
    storage: bool = True,
    established: bool = True,
) -> dict:
    spec_properties: dict = {
        "targetGroupProtocol": {"type": "string", "enum": list(protocols)},
        "ports": {"type": "array", "items": {"type": "object", "properties": {"port": {}}}},
        "labels": {"type": "object", "additionalProperties": {"type": "string"}},
    }
    if extra_field:
        spec_properties["registerTargetsWithPodAvailabilityZone"] = {"type": "boolean"}
    return {
        "apiVersion": "apiextensions.k8s.io/v1",
        "kind": "CustomResourceDefinition",
        "metadata": {"name": name},
        "spec": {
            "versions": [
                {
                    "name": "v1beta1",
                    "served": True,
                    "storage": storage,
                    "schema": {
                        "openAPIV3Schema": {
                            "type": "object",
                            "properties": {
                                "spec": {"type": "object", "properties": spec_properties}
                            },
                        }
                    },
                },
                {"name": "v1alpha1", "served": True, "storage": not storage},
            ]
        },
        "status": {
            "conditions": [{"type": "Established", "status": "True" if established else "False"}]
        },
    }


class TestPinnedBundles:
    """The bundles, the chart versions and the --skip-crds keys stay paired."""

    def test_lbc_chart_version_matches_the_pinned_bundles(self):
        assert _charts()[LBC]["version"] == helm_handler.LBC_CRDS_CHART_VERSION
        gateway = helm_handler.PINNED_GATEWAY_CRD_BUNDLES[1]
        assert gateway.name == f"aws-lbc-gateway-v{helm_handler.LBC_CRDS_CHART_VERSION}"

    def test_lbc_bundle_is_the_charts_crds_file_at_the_controller_tag(self):
        version = helm_handler.LBC_CRDS_CHART_VERSION
        (bundle,) = helm_handler.PINNED_LBC_CRD_BUNDLES
        assert bundle.url == (
            "https://raw.githubusercontent.com/kubernetes-sigs/aws-load-balancer-controller/"
            f"v{version}/helm/aws-load-balancer-controller/crds/crds.yaml"
        )
        assert bundle.name == f"aws-lbc-v{version}-crds"
        assert (bundle.size, bundle.object_count, bundle.crd_count) == (70_581, 4, 4)
        assert re.fullmatch(r"[0-9a-f]{64}", bundle.sha256)
        assert bundle.version_annotation is None
        assert bundle.match_live_schema is True

    def test_kuberay_chart_version_matches_the_pinned_bundles(self):
        assert _charts()[KUBERAY]["version"] == helm_handler.KUBERAY_CRDS_CHART_VERSION
        assert _charts()[KUBERAY]["values"]["image"]["tag"] == (
            f"v{helm_handler.KUBERAY_CRDS_CHART_VERSION}"
        )

    def test_kuberay_bundles_are_the_charts_crd_files_at_the_tag(self):
        version = helm_handler.KUBERAY_CRDS_CHART_VERSION
        bundles = helm_handler.PINNED_KUBERAY_CRD_BUNDLES
        plurals = ["rayclusters", "raycronjobs", "rayjobs", "rayservices"]
        assert [bundle.name for bundle in bundles] == [f"kuberay-v{version}-{p}" for p in plurals]
        for bundle, plural in zip(bundles, plurals, strict=True):
            assert bundle.url == (
                "https://raw.githubusercontent.com/ray-project/kuberay/"
                f"v{version}/helm-chart/kuberay-operator/crds/ray.io_{plural}.yaml"
            )
            assert bundle.object_count == bundle.crd_count == 1
            assert re.fullmatch(r"[0-9a-f]{64}", bundle.sha256)
            assert bundle.match_live_schema is True
        assert [bundle.size for bundle in bundles] == [966_922, 855_615, 1_437_754, 1_073_053]

    @pytest.mark.parametrize("chart", [LBC, KUBERAY])
    def test_chart_skips_its_crds_directory(self, chart):
        entry = _charts()[chart]
        assert entry["skip_crds"] is True
        assert chart not in helm_handler.CHART_CUSTOM_RESOURCE_API_GROUPS
        with (
            patch.object(helm_handler, "add_helm_repo", return_value=True),
            patch.object(helm_handler, "_clear_stuck_release", return_value=False),
            patch.object(helm_handler, "run_helm", return_value=(0, "", "")) as run_helm,
        ):
            assert helm_handler.install_chart(chart, entry, "/tmp/kc")[0] is True
        assert "--skip-crds" in run_helm.call_args.args[0]

    def test_every_skip_crds_chart_has_crds_directory_bundles(self):
        skipping = {name for name, entry in _charts().items() if entry.get("skip_crds")}
        assert skipping == set(helm_handler.CHART_CRDS_DIRECTORY_BUNDLES)
        lbc_bundles = helm_handler.CHART_CRDS_DIRECTORY_BUNDLES[LBC]
        assert [bundle.name for bundle in lbc_bundles] == [
            helm_handler.PINNED_GATEWAY_CRD_BUNDLES[1].name,
            *(bundle.name for bundle in helm_handler.PINNED_LBC_CRD_BUNDLES),
        ]
        assert helm_handler.CHART_CRDS_DIRECTORY_BUNDLES[KUBERAY] == (
            helm_handler.PINNED_KUBERAY_CRD_BUNDLES
        )


class TestApplyCrds:
    """Both steps use the shared machinery and wait for Established."""

    @pytest.mark.parametrize(
        ("function", "bundles"),
        [
            ("_apply_lbc_crds", "PINNED_LBC_CRD_BUNDLES"),
            ("_apply_kuberay_crds", "PINNED_KUBERAY_CRD_BUNDLES"),
        ],
    )
    def test_applies_the_pinned_bundles_and_waits(self, function, bundles):
        with patch.object(helm_handler, "_apply_crd_bundles", return_value=["e"]) as apply:
            assert getattr(helm_handler, function)("/tmp/kc") == ["e"]
        apply.assert_called_once_with(
            getattr(helm_handler, bundles), "/tmp/kc", wait_established=True
        )

    @pytest.mark.parametrize(
        ("function", "bundles"),
        [
            ("_validate_lbc_crds", "PINNED_LBC_CRD_BUNDLES"),
            ("_validate_kuberay_crds", "PINNED_KUBERAY_CRD_BUNDLES"),
        ],
    )
    def test_validates_the_pinned_bundles(self, function, bundles):
        with patch.object(helm_handler, "_validate_crd_bundles", return_value=["e"]) as validate:
            assert getattr(helm_handler, function)("/tmp/kc", 1.0) == ["e"]
        assert validate.call_args == call(getattr(helm_handler, bundles), "/tmp/kc", 1.0)

    def test_lbc_gets_the_gateway_and_its_own_crds(self):
        with (
            patch.object(helm_handler, "_apply_gateway_crds", return_value=["g"]) as gateway,
            patch.object(helm_handler, "_apply_lbc_crds", return_value=["l"]) as lbc,
            patch.object(helm_handler, "_apply_kuberay_crds") as kuberay,
        ):
            assert helm_handler._apply_chart_crds(LBC, "/tmp/kc") == ["g", "l"]
        gateway.assert_called_once_with("/tmp/kc")
        lbc.assert_called_once_with("/tmp/kc")
        kuberay.assert_not_called()

    @pytest.mark.parametrize("chart", sorted(helm_handler.CHART_CRDS_DIRECTORY_BUNDLES))
    def test_the_crds_directory_bundles_are_what_the_chart_step_applies(self, chart):
        # The online chart validation checks CHART_CRDS_DIRECTORY_BUNDLES
        # against each chart's crds/; this keeps it what _apply_chart_crds
        # actually applies before the chart's Helm step.
        applied = []
        with patch.object(
            helm_handler,
            "_apply_crd_bundles",
            side_effect=lambda bundles, kc, **_: applied.extend(bundles) or [],
        ):
            helm_handler._apply_chart_crds(chart, "/tmp/kc", _charts()[chart])
        assert set(helm_handler.CHART_CRDS_DIRECTORY_BUNDLES[chart]) <= set(applied)

    def test_kuberay_gets_the_ray_crds(self):
        with (
            patch.object(helm_handler, "_apply_kuberay_crds", return_value=["r"]) as kuberay,
            patch.object(helm_handler, "_apply_gateway_crds") as gateway,
            patch.object(helm_handler, "_apply_lbc_crds") as lbc,
        ):
            assert helm_handler._apply_chart_crds(KUBERAY, "/tmp/kc", {}) == ["r"]
        kuberay.assert_called_once_with("/tmp/kc")
        gateway.assert_not_called()
        lbc.assert_not_called()


class TestInstallerOrdering:
    """The CRD step runs before the chart's Helm upgrade, and only when enabled."""

    def _handle(self, chart, enabled):
        order = []
        event = {
            "Action": "install_chart",
            "Chart": chart,
            "ClusterName": "c",
            "Region": "r",
            "EnabledCharts": [chart] if enabled else [],
        }
        with (
            patch.object(helm_handler, "configure_kubeconfig", return_value="/tmp/kc"),
            patch.object(
                helm_handler,
                "_apply_crd_bundles",
                side_effect=lambda bundles, kc, **_: order.append(("crds", bundles)) or [],
            ),
            patch.object(
                helm_handler,
                "install_chart",
                side_effect=lambda name, config, kc, overrides: (
                    order.append(("helm", name, config.get("skip_crds"))) or (True, "ok")
                ),
            ),
            patch.object(
                helm_handler, "uninstall_chart", return_value=(True, "not found")
            ) as uninstall,
            patch.object(helm_handler, "_record_addon_status"),
            patch.object(helm_handler.os, "remove"),
        ):
            result = helm_handler.handle_task(event)
        return result, order, uninstall

    def test_enabled_kuberay_applies_the_crds_before_helm(self):
        result, order, uninstall = self._handle(KUBERAY, True)
        assert result["status"] == "installed"
        assert order == [
            ("crds", helm_handler.PINNED_KUBERAY_CRD_BUNDLES),
            ("helm", KUBERAY, True),
        ]
        uninstall.assert_not_called()

    def test_enabled_lbc_applies_gateway_then_its_crds_before_helm(self):
        result, order, _uninstall = self._handle(LBC, True)
        assert result["status"] == "installed"
        assert order == [
            ("crds", helm_handler.PINNED_GATEWAY_CRD_BUNDLES),
            ("crds", helm_handler.PINNED_LBC_CRD_BUNDLES),
            ("helm", LBC, True),
        ]

    @pytest.mark.parametrize("chart", [LBC, KUBERAY])
    def test_disabled_chart_uninstalls_and_leaves_its_crds(self, chart):
        with patch.object(helm_handler, "run_kubectl") as run_kubectl:
            result, order, uninstall = self._handle(chart, False)
        assert result["status"] == "uninstalled"
        assert order == []
        run_kubectl.assert_not_called()
        uninstall.assert_called_once_with(chart, _charts()[chart]["namespace"], "/tmp/kc")

    def test_legacy_custom_resource_applies_the_ray_crds_before_helm(self):
        order = []
        charts = {"charts": {KUBERAY: {**_charts()[KUBERAY], "enabled": True}}}
        event = {
            "RequestType": "Update",
            "LogicalResourceId": "HelmCharts",
            "ResourceProperties": {"ClusterName": "c", "Region": "r", "EnabledCharts": [KUBERAY]},
        }
        with (
            patch.object(helm_handler, "load_charts_config", return_value=charts),
            patch.object(helm_handler, "configure_kubeconfig", return_value="/tmp/kc"),
            patch.object(
                helm_handler,
                "_apply_kuberay_crds",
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
        assert order == ["crds", KUBERAY]
        assert send.call_args.args[2] == helm_handler.SUCCESS


class TestSchemaShape:
    """The shape covers every keyword of every version's schema but descriptions."""

    def test_shape_lists_paths_types_and_enums(self):
        shape = helm_handler._crd_schema_shape(_crd(protocols=("HTTP",)))
        served, storage, fields = shape["v1beta1"]
        assert (served, storage) == (True, True)
        assert fields == {
            ". type=object",
            ".spec type=object",
            ".spec.targetGroupProtocol type=string",
            '.spec.targetGroupProtocol enum=["HTTP"]',
            ".spec.ports type=array",
            ".spec.ports[] type=object",
            ".spec.ports[].port type=None",
            ".spec.labels type=object",
            ".spec.labels{} type=string",
        }
        assert shape["v1alpha1"] == (True, False, frozenset())

    def test_validation_keywords_count_and_descriptions_do_not(self):
        """A release that only tightens validation still differs from the one before it."""
        schema = {
            "type": "object",
            "description": "Documentation only.",
            "required": ["spec"],
            "x-kubernetes-validations": [{"rule": "self.a <= self.b", "message": "a <= b"}],
            "additionalProperties": False,
            "properties": {
                "replicas": {"type": "integer", "minimum": 0, "default": 1.0},
                "name": {"type": "string", "pattern": "^[a-z]+$", "maxLength": 63},
                "mode": {
                    "oneOf": [{"required": ["a"]}, {"required": ["b"]}],
                    "not": {"required": ["c"]},
                },
            },
        }
        fields = set(helm_handler._schema_shape(schema, ""))
        assert fields == {
            ". type=object",
            '. required=["spec"]',
            '. x-kubernetes-validations=[{"message": "a <= b", "rule": "self.a <= self.b"}]',
            "{} =false",
            ".replicas type=integer",
            ".replicas default=1",
            ".replicas minimum=0",
            ".name type=string",
            ".name maxLength=63",
            '.name pattern="^[a-z]+$"',
            ".mode type=None",
            ".mode<oneOf0> type=None",
            '.mode<oneOf0> required=["a"]',
            ".mode<oneOf1> type=None",
            '.mode<oneOf1> required=["b"]',
            ".mode<not> type=None",
            '.mode<not> required=["c"]',
        }
        # JSON from the API server carries 1 where the YAML file said 1.0.
        assert set(helm_handler._schema_shape({"default": 1}, "")) == {". type=None", ". default=1"}
        assert set(helm_handler._schema_shape({"default": [0.5, {"x": 2.0}]}, "")) == {
            ". type=None",
            '. default=[0.5, {"x": 2}]',
        }

    def test_shape_of_a_crd_without_versions_is_empty(self):
        assert helm_handler._crd_schema_shape({"kind": "CustomResourceDefinition"}) == {}


class TestSchemaValidation:
    """Release validation fails while a live CRD is not the pinned file."""

    def _validate(self, live, *, pinned=None, bundle=None):
        bundle = bundle or helm_handler.PINNED_LBC_CRD_BUNDLES[0]
        expected = pinned or [_crd()]

        @helm_handler.contextlib.contextmanager
        def verified(requested):
            assert requested is bundle
            yield "/tmp/crds.yaml", expected

        with (
            patch.object(helm_handler, "_verified_crd_bundle", side_effect=verified),
            patch.object(
                helm_handler,
                "run_kubectl",
                return_value=(0, json.dumps({"kind": "List", "items": live}), ""),
            ),
            patch.object(helm_handler, "PINNED_LBC_CRD_BUNDLES", (bundle,)),
        ):
            return helm_handler._validate_lbc_crds("/tmp/kc", helm_handler.time.monotonic() + 60)

    def test_live_crd_from_the_pinned_file_validates(self):
        bundle = helm_handler.PINNED_LBC_CRD_BUNDLES[0]
        assert self._validate([_crd()]) == [
            {"bundle": bundle.name, "object_count": 1, "crd_count": 4, "sha256": bundle.sha256}
        ]

    def test_live_crd_without_a_new_enum_value_fails(self):
        # Chart 3.6.2's TargetGroupBinding CRD lacks 3.7.0's GENEVE protocol.
        with pytest.raises(
            RuntimeError,
            match=r"v1beta1 schema differs from the pinned file \(1 entries missing, 1 extra; "
            r"it lacks '.spec.targetGroupProtocol enum=\[\"HTTP\", \"GENEVE\"\]'\)",
        ):
            self._validate([_crd(protocols=("HTTP",))])

    def test_live_crd_with_fields_the_pinned_file_lacks_fails(self):
        with pytest.raises(RuntimeError, match=r"0 entries missing, 1 extra; it has"):
            self._validate([_crd(extra_field=True)])

    def test_live_crd_with_other_version_flags_fails(self):
        with pytest.raises(RuntimeError, match=r"lists versions \(served, storage\)"):
            self._validate([_crd(storage=False)])

    def test_live_crd_must_be_established(self):
        with pytest.raises(RuntimeError, match="Established=True"):
            self._validate([_crd(established=False)])

    def test_non_crd_objects_are_not_compared(self):
        namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "n"}}
        expected = [_crd(), namespace]
        helm_handler._require_matching_schemas(expected, [_crd(), namespace], "live b")

    def test_bundles_without_the_flag_skip_the_comparison(self):
        bundle = helm_handler._PinnedManifestBundle(
            name="b",
            url="https://example.invalid/b.yaml",
            size=1,
            sha256="0" * 64,
            object_count=1,
            crd_count=1,
        )
        with patch.object(helm_handler, "_require_matching_schemas") as compare:
            self._validate([_crd(protocols=("HTTP",))], bundle=bundle)
        compare.assert_not_called()


class TestValidateReleases:
    """Both charts' CRDs are proven for an enabled release only."""

    @staticmethod
    def _validate_releases(enabled, *, lbc=None, kuberay=None):
        charts = {
            "charts": {
                name: {"chart": name, "version": "1.0.0", "namespace": f"{name}-ns"}
                for name in (LBC, KUBERAY)
            }
        }
        with (
            patch.object(helm_handler, "load_charts_config", return_value=charts),
            patch.object(helm_handler, "_validate_gateway_crds", return_value=[]),
            patch.object(helm_handler, "_validate_lbc_crds", side_effect=lbc) as lbc_check,
            patch.object(
                helm_handler, "_validate_kuberay_crds", side_effect=kuberay
            ) as kuberay_check,
            patch.object(helm_handler, "_validate_enabled_release", return_value=5),
            patch.object(helm_handler, "_validate_disabled_release"),
        ):
            evidence = helm_handler.validate_releases(
                {"EnabledCharts": enabled, "Charts": {}}, "/tmp/kc"
            )
        return evidence, lbc_check, kuberay_check

    def test_enabled_charts_count_their_crds(self):
        def crds(count):
            return lambda kc, deadline: [
                {"bundle": "b", "object_count": count, "crd_count": count, "sha256": "s"}
            ]

        evidence, lbc_check, kuberay_check = self._validate_releases(
            [LBC, KUBERAY], lbc=crds(4), kuberay=crds(1)
        )
        assert lbc_check.call_args.args[0] == kuberay_check.call_args.args[0] == "/tmp/kc"
        assert evidence["lbc_crd_bundles"][0]["object_count"] == 4
        assert evidence["kuberay_crd_bundles"][0]["object_count"] == 1
        assert evidence["expected_resource_count"] == evidence["validated_resource_count"] == 15

    def test_disabled_charts_skip_their_crds(self):
        evidence, lbc_check, kuberay_check = self._validate_releases([])
        lbc_check.assert_not_called()
        kuberay_check.assert_not_called()
        assert evidence["lbc_crd_bundles"] == evidence["kuberay_crd_bundles"] == []

    def test_a_stale_ray_crd_fails_validation(self):
        def fail(kubeconfig, deadline):
            raise RuntimeError("rayclusters.ray.io v1 schema differs from the pinned file")

        with pytest.raises(RuntimeError, match="pinned KubeRay CRD validation failed: rayclusters"):
            self._validate_releases([KUBERAY], kuberay=fail)
