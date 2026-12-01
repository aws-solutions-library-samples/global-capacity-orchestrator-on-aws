"""Tests for the JobSet CRD step of the helm installer (Kubeflow Trainer).

Kubeflow Trainer installs JobSet as a subchart whose CRD ships in the
subchart's ``crds/`` directory, which Helm installs on a first install and
never upgrades. The installer therefore applies the pinned JobSet CRD of the
JobSet release the Trainer chart bundles, server-side and before the chart's
``helm upgrade --install``, waits until it is Established, and runs Helm with
``--skip-crds``. Release validation then proves the live CRD carries the
pinned file's controller-gen marker. A cluster that runs its own JobSet
(``jobset.install: false``) gets neither step.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from tests._lambda_imports import load_lambda_module

helm_handler = load_lambda_module("helm-installer")

CHARTS_YAML = Path(__file__).resolve().parents[1] / "lambda" / "helm-installer" / "charts.yaml"
TRAINER = "kubeflow-trainer"
MARKER = "controller-gen.kubebuilder.io/version"


def _charts() -> dict:
    return yaml.safe_load(CHARTS_YAML.read_text(encoding="utf-8"))["charts"]


def _jobset_crd(*, marker: str | None = "v0.22.0", established: bool = True) -> dict:
    metadata: dict = {"name": "jobsets.jobset.x-k8s.io"}
    if marker is not None:
        metadata["annotations"] = {MARKER: marker}
    return {
        "apiVersion": "apiextensions.k8s.io/v1",
        "kind": "CustomResourceDefinition",
        "metadata": metadata,
        "status": {
            "conditions": [{"type": "Established", "status": "True" if established else "False"}]
        },
    }


class TestPinnedJobSetCrd:
    """The bundle, the Trainer chart version and the --skip-crds key stay paired."""

    def test_trainer_chart_version_matches_the_pinned_bundle(self):
        # A kubeflow-trainer bump must re-pin PINNED_JOBSET_CRD_BUNDLES to the
        # JobSet release the new chart bundles (charts/jobset/Chart.yaml), then
        # this pairing; the online chart validation compares the files.
        assert _charts()[TRAINER]["version"] == helm_handler.JOBSET_CRDS_CHART_VERSION

    def test_bundle_is_the_upstream_crd_file_of_the_pinned_jobset_release(self):
        version = helm_handler.JOBSET_VERSION
        assert re.fullmatch(r"\d+\.\d+\.\d+", version)
        (bundle,) = helm_handler.PINNED_JOBSET_CRD_BUNDLES
        assert bundle.url == (
            "https://raw.githubusercontent.com/kubernetes-sigs/jobset/"
            f"v{version}/charts/jobset/crds/jobset.x-k8s.io_jobsets.yaml"
        )
        assert bundle.name == f"jobset-v{version}-jobsets"
        assert bundle.object_count == bundle.crd_count == 1
        assert bundle.size == 891_301
        assert re.fullmatch(r"[0-9a-f]{64}", bundle.sha256)
        # JobSet 0.12.0's file (Trainer 2.3.0) carries v0.17.2, so the live
        # marker tells an upgraded CRD from one Helm left behind.
        assert bundle.version_annotation == (MARKER, "v0.22.0")

    def test_trainer_skips_chart_crds_and_installs_its_jobset(self):
        entry = _charts()[TRAINER]
        assert entry["skip_crds"] is True
        assert entry["values"]["jobset"]["install"] is True
        assert helm_handler._owns_pinned_crds(TRAINER, entry) is True
        # Helm uninstall deletes the Trainer CRDs (crds.keep: false); the JobSet
        # CRD is no part of the release and has no cleanup of its own.
        assert entry["values"]["crds"]["keep"] is False
        assert TRAINER not in helm_handler.CHART_CUSTOM_RESOURCE_API_GROUPS

    def test_install_chart_passes_skip_crds_for_the_trainer(self):
        with (
            patch.object(helm_handler, "add_helm_repo", return_value=True),
            patch.object(helm_handler, "_clear_stuck_release", return_value=False),
            patch.object(helm_handler, "run_helm", return_value=(0, "", "")) as run_helm,
        ):
            assert helm_handler.install_chart(TRAINER, _charts()[TRAINER], "/tmp/kc")[0] is True
        args = run_helm.call_args.args[0]
        assert args[:2] == ["upgrade", "--install"]
        assert "--skip-crds" in args
        assert args[args.index("--version") + 1] == helm_handler.JOBSET_CRDS_CHART_VERSION


class TestJobSetOwnership:
    """``jobset.install: false`` hands the JobSet CRD to the cluster's own JobSet."""

    @pytest.mark.parametrize(
        ("config", "owned"),
        [
            ({}, True),
            ({"values": None}, True),
            ({"values": {"jobset": None}}, True),
            ({"values": {"jobset": {"install": True}}}, True),
            ({"values": {"jobset": {"install": False}}}, False),
        ],
    )
    def test_trainer_owns_the_crd_unless_its_jobset_is_off(self, config, owned):
        assert helm_handler._owns_pinned_crds(TRAINER, config) is owned

    def test_other_charts_always_own_their_pinned_crds(self):
        config = {"values": {"jobset": {"install": False}}}
        assert helm_handler._owns_pinned_crds(helm_handler.LBC_CHART_NAME, config) is True


class TestApplyJobSetCrds:
    """The CRD is applied with the shared machinery and waited for."""

    def test_uses_the_pinned_bundle_and_waits(self):
        with patch.object(helm_handler, "_apply_crd_bundles", return_value=["e"]) as apply:
            assert helm_handler._apply_jobset_crds("/tmp/kc") == ["e"]
        apply.assert_called_once_with(
            helm_handler.PINNED_JOBSET_CRD_BUNDLES, "/tmp/kc", wait_established=True
        )

    @pytest.mark.parametrize("config", [None, {}, {"values": {"jobset": {"install": True}}}])
    def test_trainer_gets_the_jobset_crd(self, config):
        with (
            patch.object(helm_handler, "_apply_jobset_crds", return_value=["j"]) as jobset,
            patch.object(helm_handler, "_apply_prometheus_operator_crds") as prometheus,
            patch.object(helm_handler, "_apply_gateway_crds") as gateway,
        ):
            assert helm_handler._apply_chart_crds(TRAINER, "/tmp/kc", config) == ["j"]
        jobset.assert_called_once_with("/tmp/kc")
        prometheus.assert_not_called()
        gateway.assert_not_called()

    def test_trainer_without_its_jobset_gets_no_crd_step(self):
        with (
            patch.object(helm_handler, "_apply_jobset_crds") as jobset,
            patch.object(helm_handler, "run_kubectl") as run_kubectl,
        ):
            config = {"values": {"jobset": {"install": False}}}
            assert helm_handler._apply_chart_crds(TRAINER, "/tmp/kc", config) == []
        jobset.assert_not_called()
        run_kubectl.assert_not_called()


class TestInstallerOrdering:
    """The CRD step runs before the Trainer's Helm upgrade, and only when enabled."""

    _EVENT = {"Action": "install_chart", "Chart": TRAINER, "ClusterName": "c", "Region": "r"}

    def _handle(self, event, **patches):
        order = []
        with (
            patch.object(helm_handler, "configure_kubeconfig", return_value="/tmp/kc"),
            patch.object(
                helm_handler,
                "_apply_jobset_crds",
                side_effect=lambda kc: order.append(("crds", kc)) or [],
            ) as apply_crds,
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
        return result, order, apply_crds, uninstall

    def test_enabled_trainer_applies_the_crd_before_helm(self):
        result, order, _apply, uninstall = self._handle({**self._EVENT, "EnabledCharts": [TRAINER]})
        assert result["status"] == "installed"
        assert order == [("crds", "/tmp/kc"), ("helm", TRAINER, True)]
        uninstall.assert_not_called()

    def test_override_without_jobset_skips_the_crd_step(self):
        event = {
            **self._EVENT,
            "EnabledCharts": [TRAINER],
            "Charts": {TRAINER: {"values": {"jobset": {"install": False}}}},
        }
        result, order, apply_crds, _uninstall = self._handle(event)
        assert result["status"] == "installed"
        assert order == [("helm", TRAINER, True)]
        apply_crds.assert_not_called()

    def test_disabled_trainer_uninstalls_and_leaves_the_jobset_crd(self):
        with patch.object(helm_handler, "run_kubectl") as run_kubectl:
            result, order, apply_crds, uninstall = self._handle(
                {**self._EVENT, "EnabledCharts": []}
            )
        assert result["status"] == "uninstalled"
        assert order == []
        apply_crds.assert_not_called()
        run_kubectl.assert_not_called()
        uninstall.assert_called_once_with(TRAINER, "kubeflow-trainer", "/tmp/kc")

    def test_legacy_custom_resource_applies_the_crd_before_helm(self):
        order = []
        charts = {"charts": {TRAINER: {**_charts()[TRAINER], "enabled": True}}}
        event = {
            "RequestType": "Update",
            "LogicalResourceId": "HelmCharts",
            "ResourceProperties": {"ClusterName": "c", "Region": "r", "EnabledCharts": [TRAINER]},
        }
        with (
            patch.object(helm_handler, "load_charts_config", return_value=charts),
            patch.object(helm_handler, "configure_kubeconfig", return_value="/tmp/kc"),
            patch.object(
                helm_handler,
                "_apply_jobset_crds",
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
        assert order == ["crds", TRAINER]
        assert send.call_args.args[2] == helm_handler.SUCCESS


class TestJobSetCrdValidation:
    """Release validation proves the live CRD is the pinned file and Established."""

    def _validate(self, live):
        (bundle,) = helm_handler.PINNED_JOBSET_CRD_BUNDLES

        @helm_handler.contextlib.contextmanager
        def verified(pinned):
            assert pinned is bundle
            yield "/tmp/jobset.yaml", [_jobset_crd()]

        with (
            patch.object(helm_handler, "_verified_crd_bundle", side_effect=verified),
            patch.object(
                helm_handler,
                "run_kubectl",
                return_value=(0, json.dumps({"kind": "List", "items": [live]}), ""),
            ),
        ):
            return bundle, helm_handler._validate_jobset_crds(
                "/tmp/kc", helm_handler.time.monotonic() + 60
            )

    def test_live_crd_from_the_pinned_file_validates(self):
        bundle, evidence = self._validate(_jobset_crd())
        assert evidence == [
            {"bundle": bundle.name, "object_count": 1, "crd_count": 1, "sha256": bundle.sha256}
        ]

    def test_live_crd_left_by_jobset_0_12_fails(self):
        with pytest.raises(
            RuntimeError, match=r"has controller-gen.kubebuilder.io/version='v0.17.2'"
        ):
            self._validate(_jobset_crd(marker="v0.17.2"))

    def test_live_crd_must_be_established(self):
        with pytest.raises(RuntimeError, match="Established=True"):
            self._validate(_jobset_crd(established=False))

    @staticmethod
    def _validate_releases(enabled, jobset, overrides=None):
        charts = {
            "charts": {
                TRAINER: {
                    "chart": TRAINER,
                    "version": "2.4.0",
                    "namespace": "kubeflow-trainer",
                    "values": {"jobset": {"install": True}},
                },
            }
        }
        with (
            patch.object(helm_handler, "load_charts_config", return_value=charts),
            patch.object(helm_handler, "_validate_gateway_crds") as gateway,
            patch.object(helm_handler, "_validate_prometheus_operator_crds") as prometheus,
            patch.object(
                helm_handler, "_validate_jobset_crds", side_effect=jobset
            ) as validate_crds,
            patch.object(helm_handler, "_validate_enabled_release", return_value=5),
            patch.object(helm_handler, "_validate_disabled_release"),
        ):
            evidence = helm_handler.validate_releases(
                {"EnabledCharts": enabled, "Charts": overrides or {}}, "/tmp/kc"
            )
        gateway.assert_not_called()
        prometheus.assert_not_called()
        return evidence, validate_crds

    def test_validate_releases_counts_the_crd_of_an_enabled_trainer(self):
        crd_evidence = [{"bundle": "b", "object_count": 1, "crd_count": 1, "sha256": "s"}]
        evidence, validate_crds = self._validate_releases(
            [TRAINER], lambda kc, deadline: crd_evidence
        )
        assert validate_crds.call_args.args[0] == "/tmp/kc"
        assert evidence["jobset_crd_bundles"] == crd_evidence
        assert evidence["prometheus_operator_crd_bundles"] == []
        assert evidence["expected_resource_count"] == evidence["validated_resource_count"] == 6

    def test_validate_releases_skips_the_crd_of_a_disabled_trainer(self):
        evidence, validate_crds = self._validate_releases([], None)
        validate_crds.assert_not_called()
        assert evidence["jobset_crd_bundles"] == []

    def test_validate_releases_skips_the_crd_of_a_cluster_with_its_own_jobset(self):
        overrides = {TRAINER: {"values": {"jobset": {"install": False}}}}
        evidence, validate_crds = self._validate_releases([TRAINER], None, overrides)
        validate_crds.assert_not_called()
        assert evidence["jobset_crd_bundles"] == []
        assert evidence["expected_resource_count"] == 5

    def test_validate_releases_reports_a_crd_failure(self):
        def fail(kubeconfig, deadline):
            raise RuntimeError("has controller-gen.kubebuilder.io/version='v0.17.2'")

        with pytest.raises(RuntimeError, match="pinned JobSet CRD validation failed: has"):
            self._validate_releases([TRAINER], fail)
