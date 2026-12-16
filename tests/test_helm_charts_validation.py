"""Pins the contract of `.github/scripts/validate_helm_charts.py`, which gates
the `integration:helm:charts-valid` job in
`.github/workflows/integration-tests.yml`. Every `(chart, version)` pinned in
`lambda/helm-installer/charts.yaml` must be a real, installable Helm chart. The
offline tier checks required fields, SemVer versions, and `oci://`/`use_oci`
consistency, builds the same chart reference the installer Lambda uses, and
runs the committed `charts.yaml` through `main()`; an opt-in online tier (gated
behind `GCO_HELM_CHART_VALIDATION=1` plus a `helm` binary) resolves each chart
at its exact version (`helm show chart`) and renders it (`helm template`) so a
typo'd name or a version that never shipped fails in CI rather than mid-deploy.
Covers structural happy/failure fixtures, classic-vs-OCI reference
construction, `main()` exit codes (0/1/2), the live charts.yaml, and the four
lockstep contracts: the Volcano image lockstep (offline: every pinned tag,
per-component overrides included, is `v<chart version>`, and the committed
charts.yaml passes; fixture-driven online: an `appVersion` other than the chart
version, a failed `helm show chart` or a chart without `appVersion` is
reported; plus an opt-in live read of the pinned chart), the Gateway API
CRD-bundle/chart pairing, the Slurm REST API version lockstep (offline: the
committed example job, live-validation probe, API doc sample and route-module
shape note all repeat `SLURM_API_VERSION` from `gco/slurm_config.py`, and the
regex the script uses parses to the very constant the API imports;
fixture-driven online: a pin the pinned slurmrestd image does not serve fails
naming every `data_parser` version it does, a newer served version is only
noted, the image run is `--network none` through the retry ladder with its
failure and a changed listing format reported rather than raised, and `main()`
requires the container runtime in `--mode online`, skips that one check with a
note in auto mode and honours `GCO_CONTAINER_RUNTIME`/`--container-runtime`;
plus an opt-in live run of the pinned image), and the Kubeflow Trainer runtime
lockstep — the always-on offline half proves the committed `torch-distributed`
extraction, the TrainJob example image, and the `docs/DISTRIBUTED_TRAINING.md`
snippet agree, while fixture-driven online tests (plus an opt-in live render)
prove a chart bump without re-extraction, a non-image spec drift beyond the
documented pod-template deviations (`automountServiceAccountToken: false`,
NoNewPrivs on the `node` container, the `kubernetes.io/arch: amd64` node
selector), or a dropped `trainer.kubeflow.org/*` label fails with an actionable
message.

The validator gates a CI job (``integration:helm:charts-valid`` in
``integration-tests.yml``) that proves every ``(chart, version)`` pinned in
``lambda/helm-installer/charts.yaml`` is a real, installable Helm chart. These
tests pin the offline behavior so a refactor can't quietly relax the rules, and
add an opt-in online test that exercises the real ``helm`` resolve/render path.

The script is loaded by file path because ``.github/scripts/`` isn't on
``sys.path`` and shouldn't be turned into a package just to support tests —
same posture as ``tests/test_pip_audit_ignore_validator.py``.

Two tiers:

* **Offline** (always run): structural checks, reference construction, and
  ``main()`` exit codes against in-memory dicts and temp files. No network,
  no ``helm`` binary — these run in the normal unit job.
* **Online** (opt-in): gated behind ``GCO_HELM_CHART_VALIDATION=1`` *and* a
  ``helm`` binary on ``PATH``, so the ~30s network pass never runs in the
  normal unit job. The dedicated CI job sets the env var. The Slurm API
  version test in that tier additionally runs the pinned slurmrestd image
  through ``GCO_CONTAINER_RUNTIME`` (``docker`` by default) and skips when
  that runtime is missing.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from pathlib import Path

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = PROJECT_ROOT / ".github" / "scripts" / "validate_helm_charts.py"
LIVE_CHARTS = PROJECT_ROOT / "lambda" / "helm-installer" / "charts.yaml"


def _load_validator():
    """Load the validator module by file path.

    ``.github/scripts`` is intentionally not a Python package, so import by
    path rather than adding an ``__init__.py`` — mirrors the pip-audit / trivy
    validator tests.
    """
    spec = importlib.util.spec_from_file_location("validate_helm_charts", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


validator = _load_validator()


def _classic(**overrides) -> dict:
    """A minimal well-formed classic (HTTP) chart entry, with overrides."""
    base = {
        "enabled": True,
        "repo_name": "kedacore",
        "repo_url": "https://kedacore.github.io/charts",
        "chart": "keda",
        "version": "2.20.1",
        "namespace": "keda",
    }
    base.update(overrides)
    return base


def _oci(**overrides) -> dict:
    """A minimal well-formed OCI chart entry, with overrides."""
    base = {
        "enabled": True,
        "repo_url": "oci://registry.k8s.io/kueue/charts",
        "chart": "kueue",
        "version": "0.18.2",
        "namespace": "kueue-system",
        "use_oci": True,
    }
    base.update(overrides)
    return base


# ── validate_structure: happy paths ──────────────────────────────────────────


class TestValidateStructureHappyPath:
    def test_well_formed_classic_and_oci_pass(self) -> None:
        charts = {"keda": _classic(), "kueue": _oci()}
        assert validator.validate_structure(charts) == []

    def test_leading_v_version_is_accepted(self) -> None:
        # cert-manager / aws-efa tag their charts as v1.20.3 / v0.5.29.
        charts = {"cert-manager": _classic(version="v1.20.3")}
        assert validator.validate_structure(charts) == []

    def test_two_component_version_is_accepted(self) -> None:
        charts = {"x": _classic(version="1.8")}
        assert validator.validate_structure(charts) == []

    def test_disabled_charts_are_still_validated_by_default(self) -> None:
        # Disabled charts can be toggled on via cdk.json, so a broken pin must
        # still fail by default.
        charts = {"slurm": _oci(enabled=False, version="not-a-version")}
        errors = validator.validate_structure(charts)
        assert any("slurm" in e for e in errors)

    def test_enabled_only_skips_disabled_charts(self) -> None:
        charts = {"slurm": _oci(enabled=False, version="not-a-version")}
        assert validator.validate_structure(charts, enabled_only=True) == []


# ── validate_structure: failure cases ────────────────────────────────────────


class TestValidateStructureFailures:
    def test_missing_version(self) -> None:
        charts = {"x": _classic()}
        del charts["x"]["version"]
        errors = validator.validate_structure(charts)
        assert errors == ["x: missing or empty 'version'"]

    def test_empty_chart_name(self) -> None:
        errors = validator.validate_structure({"x": _classic(chart="  ")})
        assert any("missing or empty 'chart'" in e for e in errors)

    def test_missing_repo_url(self) -> None:
        charts = {"x": _classic()}
        del charts["x"]["repo_url"]
        errors = validator.validate_structure(charts)
        assert any("missing or empty 'repo_url'" in e for e in errors)

    def test_non_semver_version_flagged(self) -> None:
        errors = validator.validate_structure({"x": _classic(version="latest")})
        assert any("not a valid SemVer" in e for e in errors)

    def test_oci_url_without_use_oci_flag(self) -> None:
        charts = {"x": _classic(repo_url="oci://ghcr.io/x/charts")}
        errors = validator.validate_structure(charts)
        assert any("use_oci is not set to true" in e for e in errors)

    def test_use_oci_true_but_http_url(self) -> None:
        errors = validator.validate_structure({"x": _oci(repo_url="https://example.com/charts")})
        assert any("not an oci:// URL" in e for e in errors)

    def test_classic_url_bad_scheme(self) -> None:
        errors = validator.validate_structure({"x": _classic(repo_url="ftp://example.com")})
        assert any("must be http(s):// or oci://" in e for e in errors)

    def test_classic_missing_repo_name(self) -> None:
        charts = {"x": _classic()}
        del charts["x"]["repo_name"]
        errors = validator.validate_structure(charts)
        assert any("needs a 'repo_name'" in e for e in errors)

    def test_entry_not_a_mapping(self) -> None:
        errors = validator.validate_structure({"x": ["not", "a", "dict"]})
        assert errors == ["x: entry is not a mapping"]

    def test_empty_charts_mapping(self) -> None:
        errors = validator.validate_structure({})
        assert errors == ["charts.yaml contains no chart entries under 'charts:'"]

    def test_all_problems_reported_in_one_pass(self) -> None:
        # Operators shouldn't have to fix-and-rerun to find every problem.
        charts = {
            "a": _classic(version="nope"),
            "b": _classic(repo_url="oci://ghcr.io/b/charts"),
        }
        errors = validator.validate_structure(charts)
        assert len(errors) == 2


# ── build_refs + ChartRef.reference ──────────────────────────────────────────


class TestBuildRefs:
    def test_classic_reference_shape(self) -> None:
        (ref,) = validator.build_refs({"keda": _classic()})
        assert ref.use_oci is False
        assert ref.reference() == "kedacore/keda"

    def test_oci_reference_shape(self) -> None:
        (ref,) = validator.build_refs({"kueue": _oci()})
        assert ref.use_oci is True
        # OCI ref is repo_url + "/" + chart — exactly what handler.install_chart builds.
        assert ref.reference() == "oci://registry.k8s.io/kueue/charts/kueue"

    def test_malformed_entries_are_skipped(self) -> None:
        # build_refs only yields entries resolvable by helm; validate_structure
        # is what reports the malformed ones.
        charts = {
            "good": _classic(),
            "no-version": {"repo_name": "r", "repo_url": "https://x", "chart": "c"},
        }
        refs = validator.build_refs(charts)
        assert [r.name for r in refs] == ["good"]

    def test_classic_without_repo_name_is_skipped(self) -> None:
        charts = {"x": _classic()}
        del charts["x"]["repo_name"]
        assert validator.build_refs(charts) == []

    def test_enabled_only_filter(self) -> None:
        charts = {"on": _classic(enabled=True), "off": _classic(enabled=False)}
        refs = validator.build_refs(charts, enabled_only=True)
        assert [r.name for r in refs] == ["on"]

    def test_values_default_to_empty_dict(self) -> None:
        (ref,) = validator.build_refs({"keda": _classic()})
        assert ref.values == {}


# ── load_charts ───────────────────────────────────────────────────────────────


class TestLoadCharts:
    def test_loads_charts_mapping(self, tmp_path: Path) -> None:
        path = tmp_path / "charts.yaml"
        path.write_text("charts:\n  keda:\n    chart: keda\n    version: '2.20.1'\n")
        loaded = validator.load_charts(path)
        assert "keda" in loaded

    def test_missing_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            validator.load_charts(tmp_path / "nope.yaml")

    def test_missing_charts_key_raises_value_error(self, tmp_path: Path) -> None:
        path = tmp_path / "charts.yaml"
        path.write_text("something_else: true\n")
        with pytest.raises(ValueError, match="charts:"):
            validator.load_charts(path)


# ── helper functions ──────────────────────────────────────────────────────────


class TestHelpers:
    def test_chart_version_from_show(self) -> None:
        out = "apiVersion: v2\nname: keda\nversion: 2.20.1\n"
        assert validator._chart_version_from_show(out) == "2.20.1"

    def test_chart_version_from_show_handles_garbage(self) -> None:
        assert validator._chart_version_from_show("::: not yaml :::") in (None, "")

    def test_versions_match_ignores_leading_v(self) -> None:
        assert validator._versions_match("v1.20.3", "1.20.3")
        assert validator._versions_match("1.20.3", "v1.20.3")
        assert not validator._versions_match("1.20.3", "1.20.4")

    def test_tail_truncates_long_text(self) -> None:
        assert validator._tail("x" * 1000, limit=100).startswith("...")
        assert validator._tail("short") == "short"


# ── main(): exit codes ────────────────────────────────────────────────────────


class TestMainExitCodes:
    def _write(self, tmp_path: Path, body: str) -> Path:
        path = tmp_path / "charts.yaml"
        path.write_text(body)
        return path

    def test_offline_clean_returns_zero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = self._write(
            tmp_path,
            "charts:\n"
            "  keda:\n"
            "    repo_name: kedacore\n"
            "    repo_url: https://kedacore.github.io/charts\n"
            "    chart: keda\n"
            "    version: '2.20.1'\n"
            "    namespace: keda\n",
        )
        rc = validator.main(["--charts", str(path), "--mode", "offline"])
        assert rc == 0
        assert "structurally valid" in capsys.readouterr().out

    def test_offline_bad_returns_one_and_names_chart(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = self._write(
            tmp_path,
            "charts:\n"
            "  broken:\n"
            "    repo_name: r\n"
            "    repo_url: https://x/charts\n"
            "    chart: c\n"
            "    version: not-a-version\n",
        )
        rc = validator.main(["--charts", str(path), "--mode", "offline"])
        out = capsys.readouterr().out
        assert rc == 1
        assert "broken" in out

    def test_missing_file_returns_two(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = validator.main(["--charts", str(tmp_path / "nope.yaml"), "--mode", "offline"])
        assert rc == 2
        assert "not found" in capsys.readouterr().err

    def test_online_without_helm_binary_returns_two(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # --mode online must fail loudly when the requested helm binary is
        # absent, rather than silently degrading to a structural-only pass.
        path = self._write(
            tmp_path,
            "charts:\n"
            "  keda:\n"
            "    repo_name: kedacore\n"
            "    repo_url: https://kedacore.github.io/charts\n"
            "    chart: keda\n"
            "    version: '2.20.1'\n",
        )
        rc = validator.main(
            [
                "--charts",
                str(path),
                "--mode",
                "online",
                "--helm-binary",
                "helm-does-not-exist-xyz",
            ]
        )
        assert rc == 2
        assert "requires the" in capsys.readouterr().err

    def test_auto_without_helm_runs_structural_only(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = self._write(
            tmp_path,
            "charts:\n"
            "  keda:\n"
            "    repo_name: kedacore\n"
            "    repo_url: https://kedacore.github.io/charts\n"
            "    chart: keda\n"
            "    version: '2.20.1'\n",
        )
        rc = validator.main(
            ["--charts", str(path), "--mode", "auto", "--helm-binary", "helm-does-not-exist-xyz"]
        )
        assert rc == 0
        assert "structural checks only" in capsys.readouterr().out


# ── emit query modes (--emit-ref / --emit-values) ────────────────────────────


class TestEmitQueryModes:
    """--emit-ref / --emit-values feed the integration:kind:examples-smoke job.

    That CI job helm-installs the pinned trainer and mlflow charts into a
    kind cluster; these flags are how it gets the exact reference, version,
    namespace, and values from charts.yaml at run time instead of carrying
    copies that could drift.
    """

    CHARTS = {
        "mlflow": _oci(
            repo_url="oci://ghcr.io/mlflow/charts",
            chart="mlflow",
            version="0.1.0",
            namespace="monitoring",
            values={"fullnameOverride": "mlflow", "image": {"tag": "v9-full"}},
        ),
        "keda": _classic(values={"watchNamespace": ""}),
    }

    def test_emit_ref_builds_the_installer_reference(self) -> None:
        text, error = validator.emit_chart_ref(self.CHARTS, "mlflow")
        assert error == ""
        assert text == (
            "oci://ghcr.io/mlflow/charts/mlflow 0.1.0 monitoring oci://ghcr.io/mlflow/charts"
        )

    def test_emit_ref_carries_the_repo_url_for_classic_charts(self) -> None:
        """Classic refs are repo_name/chart — the URL is what helm pull needs."""
        text, error = validator.emit_chart_ref(self.CHARTS, "keda")
        assert error == ""
        ref, version, namespace, repo_url = text.split()
        assert ref == "kedacore/keda"
        assert repo_url == "https://kedacore.github.io/charts"
        assert version and namespace

    def test_emit_ref_unknown_chart_names_known_entries(self) -> None:
        text, error = validator.emit_chart_ref(self.CHARTS, "nope")
        assert text == ""
        assert "'nope' not found" in error
        assert "keda" in error and "mlflow" in error

    def test_emit_values_round_trips_the_values_block(self) -> None:
        text, error = validator.emit_chart_values(self.CHARTS, "mlflow")
        assert error == ""
        assert yaml.safe_load(text) == self.CHARTS["mlflow"]["values"]

    def test_emit_values_rejects_deployment_tokens(self) -> None:
        charts = {
            "tokened": _classic(
                values={"serviceAccount": {"roleArn": "{{SERVICE_ACCOUNT_ROLE_ARN}}"}}
            )
        }
        text, error = validator.emit_chart_values(charts, "tokened")
        assert text == ""
        assert "{{SERVICE_ACCOUNT_ROLE_ARN}}" in error
        assert "standalone-installable" in error

    def test_main_emit_ref_prints_and_exits_zero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = tmp_path / "charts.yaml"
        path.write_text(yaml.safe_dump({"charts": self.CHARTS}))
        rc = validator.main(["--charts", str(path), "--emit-ref", "mlflow"])
        assert rc == 0
        assert capsys.readouterr().out == (
            "oci://ghcr.io/mlflow/charts/mlflow 0.1.0 monitoring oci://ghcr.io/mlflow/charts\n"
        )

    def test_main_emit_values_prints_yaml_and_exits_zero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = tmp_path / "charts.yaml"
        path.write_text(yaml.safe_dump({"charts": self.CHARTS}))
        rc = validator.main(["--charts", str(path), "--emit-values", "keda"])
        assert rc == 0
        assert yaml.safe_load(capsys.readouterr().out) == {"watchNamespace": ""}

    def test_main_emit_unknown_chart_exits_two(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = tmp_path / "charts.yaml"
        path.write_text(yaml.safe_dump({"charts": self.CHARTS}))
        rc = validator.main(["--charts", str(path), "--emit-values", "nope"])
        assert rc == 2
        assert "not found" in capsys.readouterr().err

    def test_emit_flags_are_mutually_exclusive(self, tmp_path: Path) -> None:
        path = tmp_path / "charts.yaml"
        path.write_text(yaml.safe_dump({"charts": self.CHARTS}))
        with pytest.raises(SystemExit) as excinfo:
            validator.main(["--charts", str(path), "--emit-ref", "keda", "--emit-values", "keda"])
        assert excinfo.value.code == 2

    def test_live_charts_emit_smoke_charts_cleanly(self) -> None:
        """The two charts the smoke job installs must emit token-free values.

        Guards the job's runtime contract against future charts.yaml edits:
        if someone adds a {{TOKEN}} to mlflow or kubeflow-trainer values, the
        kind job's helm install would receive a literal brace string — fail
        here first, with a message pointing at the contract.
        """
        charts = validator.load_charts(validator._DEFAULT_CHARTS)
        for name in ("mlflow", "kubeflow-trainer", "kube-prometheus-stack"):
            ref_text, ref_error = validator.emit_chart_ref(charts, name)
            assert ref_error == "", ref_error
            assert len(ref_text.split()) == 4
            _, values_error = validator.emit_chart_values(charts, name)
            assert values_error == "", values_error


# ── live charts.yaml (offline) ────────────────────────────────────────────────


class TestLiveChartsOffline:
    """The committed charts.yaml must be structurally valid and fully resolvable-in-principle."""

    def test_committed_charts_yaml_is_structurally_valid(self) -> None:
        charts = validator.load_charts(LIVE_CHARTS)
        errors = validator.validate_structure(charts)
        assert errors == [], "charts.yaml structural validation failed:\n" + "\n".join(errors)

    def test_every_live_chart_builds_a_reference(self) -> None:
        # If a real entry silently fails to build a ref, the online pass would
        # skip it — guard against that.
        charts = validator.load_charts(LIVE_CHARTS)
        assert len(validator.build_refs(charts)) == len(charts)

    def test_main_offline_on_live_charts_returns_zero(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc = validator.main(["--charts", str(LIVE_CHARTS), "--mode", "offline"])
        assert rc == 0


# ── live charts.yaml (online, opt-in) ─────────────────────────────────────────

_HELM = shutil.which("helm")
_ONLINE_ENABLED = os.environ.get("GCO_HELM_CHART_VALIDATION") == "1" and _HELM is not None


@pytest.mark.helm_online
@pytest.mark.skipif(
    not _ONLINE_ENABLED,
    reason="opt-in: set GCO_HELM_CHART_VALIDATION=1 and install helm to run the online checks",
)
class TestLiveChartsOnline:
    """Real ``helm`` resolve/render of every pinned chart. Opt-in, network-bound."""

    def test_all_live_charts_resolve_and_render(self) -> None:
        charts = validator.load_charts(LIVE_CHARTS)
        refs = validator.build_refs(charts)
        errors = validator.validate_online(refs)
        assert errors == [], "Helm resolve/render failed:\n" + "\n".join(errors)

    def test_shipped_trainer_runtime_matches_the_pinned_chart(self) -> None:
        # The committed torch-distributed extraction must reproduce what the
        # pinned kubeflow-trainer chart actually ships (image + full spec,
        # modulo the documented automount deviation).
        charts = validator.load_charts(LIVE_CHARTS)
        errors = validator.validate_trainer_runtime_lockstep(charts, online=True)
        assert errors == [], "Trainer runtime lockstep failed:\n" + "\n".join(errors)

    def test_pinned_slurmrestd_image_serves_the_api_version_pin(self) -> None:
        # Pulls and runs the pinned slurmrestd image (`slurmrestd -d list`):
        # the plugin version every GCO surface addresses must be one it ships.
        # The runtime follows the repo-wide GCO_CONTAINER_RUNTIME override
        # (docker by default; finch/podman locally).
        runtime = os.environ.get("GCO_CONTAINER_RUNTIME", "docker")
        if shutil.which(runtime) is None:
            pytest.skip(f"needs {runtime!r} on PATH to run the pinned slurmrestd image")
        charts = validator.load_charts(LIVE_CHARTS)
        errors = validator.validate_slurm_api_version_lockstep(
            charts, online=True, container_runtime=runtime
        )
        assert errors == [], "Slurm API version lockstep failed:\n" + "\n".join(errors)

    def test_pinned_volcano_images_are_the_charts_release(self) -> None:
        # Reads the pinned chart's appVersion (`helm show chart`): the image
        # tags must name the components the chart's templates were written for.
        charts = validator.load_charts(LIVE_CHARTS)
        errors = validator.validate_volcano_image_lockstep(charts, online=True)
        assert errors == [], "Volcano image lockstep failed:\n" + "\n".join(errors)

    def test_installer_crd_pins_match_the_pinned_charts(self) -> None:
        # Pulls kube-prometheus-stack, kubeflow-trainer and kueue and downloads
        # every pinned CRD bundle through the installer's verification.
        charts = validator.load_charts(LIVE_CHARTS)
        errors = validator.validate_installer_crd_pins(charts, online=True)
        assert errors == [], "Installer CRD pins are stale:\n" + "\n".join(errors)

    def test_every_crds_directory_is_left_to_the_installer(self) -> None:
        # Pulls every pinned chart and renders it with and without
        # --include-crds: a CRD it installs from a crds/ directory must be one
        # the installer pins, for a chart with skip_crds: true.
        charts = validator.load_charts(LIVE_CHARTS)
        errors = validator.validate_crds_directory_ownership(charts, online=True)
        assert errors == [], "Charts install CRDs from crds/ unowned:\n" + "\n".join(errors)

    def test_online_detects_a_bogus_version(self) -> None:
        # Give the check a version that cannot exist and confirm it fails —
        # proves the online gate has teeth against a mistyped pin.
        bogus = validator.ChartRef(
            name="keda",
            chart="keda",
            version="99.99.99",
            repo_name="kedacore",
            repo_url="https://kedacore.github.io/charts",
            use_oci=False,
            namespace="keda",
            enabled=True,
            values={},
        )
        errors = validator.validate_online([bogus])
        assert errors
        assert any("99.99.99" in e for e in errors)


# ── fixed-count network retry guard (offline) ────────────────────────────────
#
# These pin the retry behavior added to ride out intermittent registry blips
# (the kind that used to force a manual rerun of integration:helm:charts-valid):
# a network-touching helm call is retried a fixed number of times and the first
# success wins. All offline: _run and time.sleep are monkeypatched so nothing
# sleeps or touches the network.


class TestRunWithRetry:
    @pytest.fixture(autouse=True)
    def _no_real_sleep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Retry tests must never actually sleep.
        monkeypatch.setattr(validator.time, "sleep", lambda *_a, **_k: None)

    def _script(self, monkeypatch: pytest.MonkeyPatch, results: list[tuple]) -> dict:
        """Make validator._run return successive (rc, out, err) tuples, counting calls.

        The last tuple is repeated once the sequence is exhausted, so a
        single-element list models a persistent failure.
        """
        calls = {"n": 0}
        seq = list(results)

        def fake_run(cmd, env, *, timeout=120):
            calls["n"] += 1
            return seq[min(calls["n"] - 1, len(seq) - 1)]

        monkeypatch.setattr(validator, "_run", fake_run)
        return calls

    def test_success_first_try_runs_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self._script(monkeypatch, [(0, "ok", "")])
        rc, out, _err = validator._run_with_retry(["helm", "x"], {})
        assert rc == 0 and out == "ok"
        assert calls["n"] == 1

    def test_first_success_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Any single successful attempt counts as success, no matter how many
        # attempts failed before it.
        calls = self._script(
            monkeypatch,
            [(1, "", "boom"), (1, "", "still boom"), (0, "ok", "")],
        )
        rc, _out, _err = validator._run_with_retry(["helm", "x"], {}, attempts=4)
        assert rc == 0
        assert calls["n"] == 3  # stopped as soon as it succeeded

    def test_retries_exactly_attempts_times_then_gives_up(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A persistent failure is attempted exactly `attempts` times (regardless
        # of the failure text) and then the last result is returned.
        calls = self._script(monkeypatch, [(1, "", "whatever")])
        rc, _out, _err = validator._run_with_retry(["helm", "x"], {}, attempts=4)
        assert rc == 1
        assert calls["n"] == 4

    def test_attempts_one_means_no_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self._script(monkeypatch, [(1, "", "boom")])
        validator._run_with_retry(["helm", "x"], {}, attempts=1)
        assert calls["n"] == 1

    def test_backoff_is_exponential(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._script(monkeypatch, [(1, "", "boom")])
        sleeps: list[float] = []
        monkeypatch.setattr(validator.time, "sleep", lambda s: sleeps.append(s))
        validator._run_with_retry(["helm", "x"], {}, attempts=4, base_delay=2.0, max_delay=100.0)
        # 3 sleeps between 4 attempts: 2, 4, 8.
        assert sleeps == [2.0, 4.0, 8.0]

    def test_backoff_capped_at_max_delay(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._script(monkeypatch, [(1, "", "boom")])
        sleeps: list[float] = []
        monkeypatch.setattr(validator.time, "sleep", lambda s: sleeps.append(s))
        validator._run_with_retry(["helm", "x"], {}, attempts=5, base_delay=10.0, max_delay=15.0)
        assert sleeps == [10.0, 15.0, 15.0, 15.0]


class TestRenderChartUsesRetry:
    def test_render_routes_through_run_with_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict = {}

        def fake_retry(cmd, env, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return (0, "rendered", "")

        monkeypatch.setattr(validator, "_run_with_retry", fake_retry)
        (ref,) = validator.build_refs({"keda": _classic()})
        err = validator._render_chart(ref, ref.reference(), "helm", {}, verbose=True)
        assert err is None
        assert captured["cmd"][:2] == ["helm", "template"]
        assert "--version" in captured["cmd"]
        # verbose is threaded so a retry is visible in the CI log.
        assert captured["kwargs"].get("verbose") is True


class TestValidateOnlineRetriesEveryNetworkCall:
    def test_repo_update_and_show_chart_go_through_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # `helm repo update` used to bypass the retry helper via a bare _run;
        # prove every network call (repo add, repo update, show chart) now
        # rides the retry path. _render_chart is stubbed so we observe only the
        # resolve/repo commands here.
        retried: list[list[str]] = []

        def fake_retry(cmd, env, **kwargs):
            retried.append(cmd)
            return (0, "apiVersion: v2\nname: keda\nversion: 2.20.1\n", "")

        monkeypatch.setattr(validator, "_run_with_retry", fake_retry)
        monkeypatch.setattr(validator, "_render_chart", lambda *a, **k: None)
        # If any call slipped past the retry helper to a bare _run, fail loudly.
        monkeypatch.setattr(
            validator,
            "_run",
            lambda *a, **k: pytest.fail("network call bypassed _run_with_retry"),
        )

        (ref,) = validator.build_refs({"keda": _classic()})
        errors = validator.validate_online([ref])
        assert errors == []

        joined = [" ".join(c) for c in retried]
        assert any(c.startswith("helm repo add kedacore") for c in joined)
        assert any(c == "helm repo update" for c in joined)
        assert any("show chart kedacore/keda" in c for c in joined)


# ---------------------------------------------------------------------------
# Gateway API / aws-load-balancer-controller lockstep
# ---------------------------------------------------------------------------

_HANDLER_FIXTURE = """
PINNED_GATEWAY_CRD_BUNDLES = (
    _PinnedManifestBundle(
        name="gateway-api-standard-v1.6.0",
        url="https://example.invalid/standard-install.yaml",
    ),
    _PinnedManifestBundle(
        name="aws-lbc-gateway-v3.5.0",
        url="https://example.invalid/gateway-crds.yaml",
    ),
)
"""

_GO_MOD_FIXTURE = """
module sigs.k8s.io/aws-load-balancer-controller/v3

go 1.24

require (
\tgithub.com/aws/aws-sdk-go-v2 v1.32.0
\tsigs.k8s.io/gateway-api v1.6.0
)
"""


def _lbc_charts(version: str = "3.5.0") -> dict:
    # Shaped like ``load_charts`` output: the unwrapped ``charts:`` mapping.
    return {
        "aws-load-balancer-controller": {
            "enabled": True,
            "repo_name": "eks",
            "repo_url": "https://aws.github.io/eks-charts",
            "chart": "aws-load-balancer-controller",
            "version": version,
            "namespace": "kube-system",
        }
    }


class TestGatewayLockstepParsers:
    def test_parses_both_bundle_versions(self) -> None:
        assert validator.parse_pinned_gateway_bundles(_HANDLER_FIXTURE) == (
            "1.6.0",
            "3.5.0",
        )

    def test_missing_bundles_parse_as_none(self) -> None:
        assert validator.parse_pinned_gateway_bundles("nothing here") == (None, None)

    def test_go_mod_requirement_extraction(self) -> None:
        assert validator.gateway_api_requirement_from_go_mod(_GO_MOD_FIXTURE) == "1.6.0"
        assert validator.gateway_api_requirement_from_go_mod("module x") is None

    def test_real_handler_and_charts_are_in_lockstep_offline(self) -> None:
        # The committed repository state must satisfy its own contract.
        charts = validator.load_charts(validator._DEFAULT_CHARTS)
        assert validator.validate_gateway_lockstep(charts, online=False) == []


class TestGatewayLockstepValidation:
    def test_matching_versions_pass_online(self) -> None:
        errors = validator.validate_gateway_lockstep(
            _lbc_charts(),
            handler_source=_HANDLER_FIXTURE,
            go_mod_fetcher=lambda version: _GO_MOD_FIXTURE,
            online=True,
        )
        assert errors == []

    def test_lbc_bundle_chart_skew_fails_offline(self) -> None:
        errors = validator.validate_gateway_lockstep(
            _lbc_charts(version="3.6.0"),
            handler_source=_HANDLER_FIXTURE,
            online=False,
        )
        assert len(errors) == 1
        assert "aws-lbc-gateway CRD bundle v3.5.0" in errors[0]
        assert "3.6.0" in errors[0]

    def test_stale_gateway_api_bundle_fails_online(self) -> None:
        # The 2026-08 incident shape: controller requires a newer gateway-api
        # than the pinned standard bundle provides.
        newer_go_mod = _GO_MOD_FIXTURE.replace("gateway-api v1.6.0", "gateway-api v1.7.0")
        errors = validator.validate_gateway_lockstep(
            _lbc_charts(),
            handler_source=_HANDLER_FIXTURE,
            go_mod_fetcher=lambda version: newer_go_mod,
            online=True,
        )
        assert len(errors) == 1
        assert "built against gateway-api v1.7.0" in errors[0]
        assert "v1.6.0" in errors[0]

    def test_newer_pinned_bundle_than_required_passes(self) -> None:
        older_go_mod = _GO_MOD_FIXTURE.replace("gateway-api v1.6.0", "gateway-api v1.5.1")
        errors = validator.validate_gateway_lockstep(
            _lbc_charts(),
            handler_source=_HANDLER_FIXTURE,
            go_mod_fetcher=lambda version: older_go_mod,
            online=True,
        )
        assert errors == []

    def test_offline_mode_never_calls_the_fetcher(self) -> None:
        errors = validator.validate_gateway_lockstep(
            _lbc_charts(),
            handler_source=_HANDLER_FIXTURE,
            go_mod_fetcher=lambda version: pytest.fail("offline must not fetch"),
            online=False,
        )
        assert errors == []

    def test_fetch_failure_is_reported_not_swallowed(self) -> None:
        def _boom(version: str) -> str:
            raise RuntimeError("could not fetch https://example.invalid/go.mod: timed out")

        errors = validator.validate_gateway_lockstep(
            _lbc_charts(),
            handler_source=_HANDLER_FIXTURE,
            go_mod_fetcher=_boom,
            online=True,
        )
        assert len(errors) == 1
        assert "could not fetch" in errors[0]

    def test_missing_chart_entry_is_an_error_for_the_real_charts_file(self) -> None:
        errors = validator.validate_gateway_lockstep({}, online=False, require_entry=True)
        assert len(errors) == 1
        assert "no 'aws-load-balancer-controller' entry" in errors[0]

    def test_missing_chart_entry_is_skipped_for_fixture_files(self) -> None:
        assert validator.validate_gateway_lockstep({}, online=False, require_entry=False) == []

    def test_renamed_handler_bundles_fail_loudly(self) -> None:
        errors = validator.validate_gateway_lockstep(
            _lbc_charts(),
            handler_source="PINNED_GATEWAY_CRD_BUNDLES = ()",
            online=False,
        )
        assert len(errors) == 1
        assert "no longer names" in errors[0]

    def test_go_mod_without_gateway_api_fails_loudly(self) -> None:
        errors = validator.validate_gateway_lockstep(
            _lbc_charts(),
            handler_source=_HANDLER_FIXTURE,
            go_mod_fetcher=lambda version: "module x\n",
            online=True,
        )
        assert len(errors) == 1
        assert "does not declare sigs.k8s.io/gateway-api" in errors[0]

    def test_go_mod_fetch_refuses_non_semver_versions(self) -> None:
        # The fetch URL interpolates the chart version; anything that is not
        # strict semver is refused before any network use.
        with pytest.raises(RuntimeError, match="non-semver controller version"):
            validator.fetch_lbc_go_mod("3.5.0/../../evil")


class TestSlinkySlurmValuesShape:
    """Pin the DEPLOYED slinky-slurm values to the chart's schema.

    Helm merges unknown value keys silently, so a misspelled key deploys a
    half-configured cluster with no error anywhere. Both shapes below were
    caught live by the release-validation ``schedulers`` action (run
    sched241-6b8520b2-r2): a camelCase ``nodeSets`` list was ignored — the
    cluster came up with **zero slurmd workers** — and with no enabled
    ``partitions`` entry slurmctld had no default partition, so every
    partition-less submission (``sbatch --wrap``, the REST probe,
    ``examples/slurm-cluster-job.yaml``) failed with rc 2001.

    The deployed values are the static charts.yaml layer (pins and sizing)
    deep-merged with what ``gco.slurm_config.slurm_chart_values`` renders from
    ``helm.slurm`` — the same merge the helm installer performs — so the
    assertions run against the result of that merge for the shipped defaults.

    Chart schema reference: ``helm show values oci://ghcr.io/slinkyproject/charts/slurm``
    — ``nodesets`` is a lowercase MAP keyed by NodeSet name; ``partitions`` is
    a map whose entries carry ``enabled`` + ``configMap``, and every NodeSet
    may also carry its own ``partition`` block.
    """

    @pytest.fixture(scope="class")
    @staticmethod
    def static_values() -> dict:
        import yaml

        charts = yaml.safe_load(LIVE_CHARTS.read_text(encoding="utf-8"))["charts"]
        return charts["slinky-slurm"]["values"]

    @pytest.fixture(scope="class")
    @staticmethod
    def slinky_values(static_values: dict) -> dict:
        from gco import slurm_config as sc
        from tests._lambda_imports import load_lambda_module

        installer = load_lambda_module("helm-installer")
        rendered = sc.slurm_chart_values(
            sc.validate_slurm_config({"enabled": True}), fsx_enabled=False
        )
        return installer.deep_merge(static_values, rendered)

    def test_static_layer_leaves_nodesets_and_loginsets_to_the_rendered_layer(
        self, static_values: dict
    ) -> None:
        # A static NodeSet would survive the deep merge beside the rendered
        # partitions and come up as an unconfigured, unscaled worker pool.
        assert static_values["nodesets"] == {}
        assert static_values["loginsets"] == {}
        assert static_values["partitions"] == {"all": {"enabled": False}}
        assert static_values["accounting"]["enabled"] is False

    def test_no_camelcase_nodesets_key(self, slinky_values: dict) -> None:
        assert "nodeSets" not in slinky_values, (
            "slinky-slurm values use camelCase 'nodeSets' — the chart's key is "
            "lowercase 'nodesets'; Helm ignores the unknown key and deploys a "
            "Slurm cluster with zero workers"
        )

    def test_nodesets_is_nonempty_map_of_maps(self, slinky_values: dict) -> None:
        nodesets = slinky_values.get("nodesets")
        assert isinstance(nodesets, dict) and nodesets, (
            "slinky-slurm values must define 'nodesets' as a non-empty map "
            "keyed by NodeSet name (list shapes are silently ignored)"
        )
        for name, spec in nodesets.items():
            assert isinstance(spec, dict), f"nodesets.{name} must be a mapping"
            assert "name" not in spec, (
                f"nodesets.{name} carries a 'name' key — that's the list shape; "
                "the map key IS the NodeSet name"
            )
            assert spec["enabled"] is True
            assert spec["partition"]["enabled"] is True

    def test_autoscaled_replicas_rule_names_the_rendered_nodesets(
        self, slinky_values: dict
    ) -> None:
        """The installer's live-replicas carry-over must find the NodeSets the
        rendered ScaledObjects target: the rule's ``object_name`` is
        ``gco.slurm_config.nodeset_name``, its ``kind`` the ScaledObject
        target kind, and every autoscaled partition is a key of ``nodesets``."""
        import yaml

        from gco import slurm_config as sc

        charts = yaml.safe_load(LIVE_CHARTS.read_text(encoding="utf-8"))["charts"]
        rule = charts["slinky-slurm"]["autoscaled_replicas"]
        assert rule["values_key"] == "nodesets"
        assert rule["resource"] == "nodesets.slinky.slurm.net"
        for name in slinky_values["nodesets"]:
            assert rule["object_name"].format(name=name) == sc.nodeset_name(name)
        targets = {
            (obj["spec"]["scaleTargetRef"]["kind"], obj["spec"]["scaleTargetRef"]["name"])
            for obj in slinky_values["extraObjects"]
            if obj["kind"] == "ScaledObject"
        }
        assert targets, "the shipped defaults autoscale at least one partition"
        assert {kind for kind, _ in targets} == {rule["kind"]}
        assert targets <= {
            (rule["kind"], rule["object_name"].format(name=name))
            for name in slinky_values["nodesets"]
        }

    def test_exactly_one_default_partition(self, slinky_values: dict) -> None:
        """One NodeSet partition carries Default=YES; the chart's catch-all is off."""
        assert slinky_values["partitions"] == {"all": {"enabled": False}}
        defaults = [
            name
            for name, spec in slinky_values["nodesets"].items()
            if str(spec["partition"]["configMap"].get("Default", "")).upper() == "YES"
        ]
        assert defaults == ["cpu"], (
            "exactly one NodeSet partition must be Slurm's default; without one "
            "every partition-less submission fails with rc 2001"
        )

    def test_every_image_tag_is_pinned_in_lockstep(self, slinky_values: dict) -> None:
        """Every Slinky image carries the one Slurm tag; sidecars are pinned too."""
        from gco import slurm_config as sc

        slurm_images = {
            "controller.slurmctld": slinky_values["controller"]["slurmctld"]["image"],
            "controller.reconfigure": slinky_values["controller"]["reconfigure"]["image"],
            "restapi.slurmrestd": slinky_values["restapi"]["slurmrestd"]["image"],
            "accounting.slurmdbd": slinky_values["accounting"]["slurmdbd"]["image"],
            "nodesetDefaults.slurmd": slinky_values["nodesetDefaults"]["slurmd"]["image"],
            "loginsetDefaults.login": slinky_values["loginsetDefaults"]["login"]["image"],
        }
        for path, image in slurm_images.items():
            assert image["repository"].startswith("ghcr.io/slinkyproject/"), path
            assert image["tag"] == sc.SLURM_IMAGE_TAG, path
        for path, image in {
            "controller.logfile": slinky_values["controller"]["logfile"]["image"],
            "nodesetDefaults.logfile": slinky_values["nodesetDefaults"]["logfile"]["image"],
            "loginsetDefaults.initconf": slinky_values["loginsetDefaults"]["initconf"]["image"],
        }.items():
            assert image == sc.SLURM_SIDECAR_IMAGE, f"{path} must be the pinned sidecar image"
            assert image["tag"] != "latest"

    def test_charts_yaml_aliases_name_only_scalars(self) -> None:
        """An alias in charts.yaml names a scalar, never a mapping or a list.

        The Slinky image tags are written once and aliased (``*slurm_image_tag``).
        PyYAML hands every alias of a mapping the same dict, and the helm
        installer edits chart values in place (the KEDA operator role
        annotation), so an aliased mapping would carry an edit made for one
        place into every place that names it.
        """
        anchored: dict[str, type[yaml.Event]] = {}
        aliased: list[str] = []
        for event in yaml.parse(LIVE_CHARTS.read_text(encoding="utf-8")):
            if isinstance(event, yaml.AliasEvent):
                aliased.append(event.anchor)
            elif isinstance(event, yaml.NodeEvent) and event.anchor is not None:
                anchored[event.anchor] = type(event)
        assert {anchored[name] for name in aliased} <= {yaml.ScalarEvent}


# ── bounded re-pass over failed charts (offline) ──────────────────────────────
#
# The inner per-command retry rides out blips shorter than one command's
# attempt window; these pin the outer layer: charts that still fail the first
# sweep are re-validated once more behind a fresh repo index, so a registry
# outage lasting minutes no longer forces a manual rerun of the job while a
# genuinely bad pin still fails every pass. All offline: _run and time.sleep
# are monkeypatched.


class TestValidateOnlineRepass:
    @pytest.fixture(autouse=True)
    def _no_real_sleep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(validator.time, "sleep", lambda *_a, **_k: None)

    @staticmethod
    def _ref(name: str = "keda") -> validator.ChartRef:
        return validator.ChartRef(
            name=name,
            chart=name,
            version="1.2.3",
            repo_name="repo",
            repo_url="https://example.invalid/charts",
            use_oci=False,
            namespace="default",
            enabled=True,
            values={},
        )

    def _fake_run(self, monkeypatch: pytest.MonkeyPatch, outcomes: dict) -> list[list[str]]:
        """Route validator._run by helm subcommand.

        ``outcomes["show"]`` is a list of (rc, out, err) consumed one per
        ``helm show chart`` call (last repeated when exhausted); repo
        add/update and template always succeed. Returns the recorded argv
        list for assertions.
        """
        calls: list[list[str]] = []
        show_seq = list(outcomes.get("show", [(0, "version: 1.2.3\n", "")]))
        shows = {"n": 0}

        def fake_run(cmd, env, *, timeout=120):
            calls.append(list(cmd))
            if cmd[1] == "show":
                result = show_seq[min(shows["n"], len(show_seq) - 1)]
                shows["n"] += 1
                return result
            return (0, "", "")

        monkeypatch.setattr(validator, "_run", fake_run)
        return calls

    def test_transient_failure_clears_on_the_second_pass(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # First sweep: every inner attempt fails (4 attempts). Second sweep:
        # first attempt succeeds. The job must end green.
        failures = [(1, "", "registry blip")] * 4
        self._fake_run(monkeypatch, {"show": [*failures, (0, "version: 1.2.3\n", "")]})
        errors = validator.validate_online([self._ref()], skip_template=True, repass_delay=0.0)
        assert errors == []

    def test_persistent_failure_survives_every_pass_and_is_reported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._fake_run(monkeypatch, {"show": [(1, "", "no such version")]})
        errors = validator.validate_online([self._ref()], skip_template=True, repass_delay=0.0)
        assert len(errors) == 1
        assert "cannot resolve" in errors[0]
        # Two sweeps x four inner attempts.
        assert sum(1 for c in calls if c[1] == "show") == 8

    def test_repass_refreshes_the_repo_index(self, monkeypatch: pytest.MonkeyPatch) -> None:
        failures = [(1, "", "blip")] * 4
        calls = self._fake_run(monkeypatch, {"show": [*failures, (0, "version: 1.2.3\n", "")]})
        validator.validate_online([self._ref()], skip_template=True, repass_delay=0.0)
        repo_adds = [c for c in calls if c[1] == "repo" and c[2] == "add"]
        repo_updates = [c for c in calls if c[1] == "repo" and c[2] == "update"]
        assert len(repo_adds) == 2, "re-pass must re-add repos behind a fresh index"
        assert len(repo_updates) == 2

    def test_only_failed_charts_are_revalidated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        good = self._ref("good-chart")
        bad = self._ref("bad-chart")
        calls: list[list[str]] = []

        def fake_run(cmd, env, *, timeout=120):
            calls.append(list(cmd))
            if cmd[1] == "show":
                if "bad-chart" in cmd[3]:
                    return (1, "", "still broken")
                return (0, "version: 1.2.3\n", "")
            return (0, "", "")

        monkeypatch.setattr(validator, "_run", fake_run)
        errors = validator.validate_online([good, bad], skip_template=True, repass_delay=0.0)
        assert len(errors) == 1 and "bad-chart" in errors[0]
        good_shows = [c for c in calls if c[1] == "show" and "good-chart" in c[3]]
        assert len(good_shows) == 1, "a chart that passed must not be re-fetched"

    def test_single_pass_configuration_disables_the_repass(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._fake_run(monkeypatch, {"show": [(1, "", "boom")]})
        errors = validator.validate_online(
            [self._ref()], skip_template=True, passes=1, repass_delay=0.0
        )
        assert errors
        assert sum(1 for c in calls if c[1] == "show") == 4


# ---------------------------------------------------------------------------
# Kubeflow Trainer runtime / example / docs lockstep
# ---------------------------------------------------------------------------

_TRAINER_IMAGE = "pytorch/pytorch:9.9.9-cuda99.9-cudnn9-runtime"

_RUNTIME_MANIFEST_FIXTURE = f"""
apiVersion: trainer.kubeflow.org/v1alpha1
kind: ClusterTrainingRuntime
metadata:
  name: torch-distributed
  labels:
    trainer.kubeflow.org/framework: torch
    trainer.kubeflow.org/webhook-validation: disabled
    project: gco
spec:
  mlPolicy:
    numNodes: 1
    torch: {{}}
  template:
    spec:
      replicatedJobs:
        - name: node
          template:
            spec:
              template:
                spec:
                  automountServiceAccountToken: false
                  nodeSelector:
                    kubernetes.io/arch: amd64
                  containers:
                    - name: node
                      image: {_TRAINER_IMAGE}
                      securityContext:
                        allowPrivilegeEscalation: false
"""

_EXAMPLE_FIXTURE = f"""
apiVersion: trainer.kubeflow.org/v1alpha1
kind: TrainJob
metadata:
  name: kubeflow-trainjob-example
spec:
  runtimeRef:
    name: torch-distributed
  trainer:
    numNodes: 2
    image: {_TRAINER_IMAGE}
"""

_DOC_FIXTURE = f"""
# Distributed Training

```yaml
  trainer:
    image: {_TRAINER_IMAGE}
```
"""


def _upstream_runtime(image: str = _TRAINER_IMAGE) -> dict:
    """The runtime as the chart ships it: helm labels, no automount override."""
    return {
        "apiVersion": "trainer.kubeflow.org/v1alpha1",
        "kind": "ClusterTrainingRuntime",
        "metadata": {
            "name": "torch-distributed",
            "labels": {
                "trainer.kubeflow.org/framework": "torch",
                "trainer.kubeflow.org/webhook-validation": "disabled",
                "helm.sh/chart": "kubeflow-trainer-9.9.9",
                "app.kubernetes.io/managed-by": "Helm",
            },
        },
        "spec": {
            "mlPolicy": {"numNodes": 1, "torch": {}},
            "template": {
                "spec": {
                    "replicatedJobs": [
                        {
                            "name": "node",
                            "template": {
                                "spec": {
                                    "template": {
                                        "spec": {"containers": [{"name": "node", "image": image}]}
                                    }
                                }
                            },
                        }
                    ]
                }
            },
        },
    }


def _trainer_charts(version: str = "9.9.9") -> dict:
    return {
        "kubeflow-trainer": {
            "enabled": True,
            "repo_url": "oci://ghcr.io/kubeflow/charts",
            "chart": "kubeflow-trainer",
            "version": version,
            "namespace": "kubeflow-trainer",
            "use_oci": True,
        }
    }


def _lockstep(charts: dict | None = None, **overrides) -> list[str]:
    kwargs = {
        "manifest_text": _RUNTIME_MANIFEST_FIXTURE,
        "example_text": _EXAMPLE_FIXTURE,
        "doc_text": _DOC_FIXTURE,
        "online": False,
    }
    kwargs.update(overrides)
    return validator.validate_trainer_runtime_lockstep(
        _trainer_charts() if charts is None else charts, **kwargs
    )


class TestTrainerLockstepParsers:
    def test_parses_the_shipped_runtime(self) -> None:
        runtime = validator.parse_shipped_torch_runtime(_RUNTIME_MANIFEST_FIXTURE)
        assert runtime is not None
        assert validator.trainer_node_image(runtime) == _TRAINER_IMAGE

    def test_zero_or_many_runtimes_parse_as_none(self) -> None:
        assert validator.parse_shipped_torch_runtime("kind: ConfigMap") is None
        doubled = _RUNTIME_MANIFEST_FIXTURE + "\n---\n" + _RUNTIME_MANIFEST_FIXTURE
        assert validator.parse_shipped_torch_runtime(doubled) is None

    def test_upstream_runtime_extracted_from_installer_configmap(self) -> None:
        payload = yaml.safe_dump(_upstream_runtime())
        render = yaml.safe_dump(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "kubeflow-trainer-runtimes-installer"},
                "data": {"runtimes.yaml": payload},
            }
        )
        runtime = validator.upstream_torch_runtime_from_render(render)
        assert runtime is not None
        assert validator.trainer_node_image(runtime) == _TRAINER_IMAGE

    def test_render_without_installer_configmap_is_none(self) -> None:
        assert validator.upstream_torch_runtime_from_render("kind: Deployment") is None

    def test_trainer_node_image_requires_the_node_container(self) -> None:
        runtime = _upstream_runtime()
        (job,) = runtime["spec"]["template"]["spec"]["replicatedJobs"]
        job["template"]["spec"]["template"]["spec"]["containers"][0]["name"] = "sidecar"
        assert validator.trainer_node_image(runtime) is None

    def test_example_trainer_image(self) -> None:
        assert validator.example_trainer_image(_EXAMPLE_FIXTURE) == _TRAINER_IMAGE
        assert validator.example_trainer_image("kind: Job") is None

    def test_doc_regex_binds_only_pytorch_org_images(self) -> None:
        text = (
            "image: pytorch/pytorch:1.0.0-runtime\n"
            "image: nvcr.io/nvidia/pytorch:24.01\n"
            "    image: pytorch/pytorch:2.0.0-runtime\n"
        )
        assert validator.doc_pytorch_images(text) == [
            "pytorch/pytorch:1.0.0-runtime",
            "pytorch/pytorch:2.0.0-runtime",
        ]

    def test_real_repo_is_in_lockstep_offline(self) -> None:
        # The committed manifest, example and doc must satisfy their own
        # contract — this is the always-on (network-free) half of the gate.
        charts = validator.load_charts(validator._DEFAULT_CHARTS)
        assert validator.validate_trainer_runtime_lockstep(charts, online=False) == []


class TestTrainerLockstepValidation:
    def test_everything_in_sync_passes_offline(self) -> None:
        assert _lockstep() == []

    def test_example_drift_fails_offline(self) -> None:
        stale = _EXAMPLE_FIXTURE.replace(_TRAINER_IMAGE, "pytorch/pytorch:8.8.8-runtime")
        errors = _lockstep(example_text=stale)
        assert len(errors) == 1
        assert "examples/kubeflow-trainjob.yaml" in errors[0]
        assert "pytorch/pytorch:8.8.8-runtime" in errors[0]
        assert _TRAINER_IMAGE in errors[0]

    def test_doc_drift_fails_offline(self) -> None:
        stale = _DOC_FIXTURE.replace(_TRAINER_IMAGE, "pytorch/pytorch:8.8.8-runtime")
        errors = _lockstep(doc_text=stale)
        assert len(errors) == 1
        assert "DISTRIBUTED_TRAINING.md" in errors[0]

    def test_doc_without_pytorch_mentions_is_unconstrained(self) -> None:
        assert _lockstep(doc_text="# rewritten doc, prose only") == []

    def test_manifest_without_the_runtime_fails_loudly(self) -> None:
        errors = _lockstep(manifest_text="kind: ConfigMap")
        assert len(errors) == 1
        assert "update this check" in errors[0]

    def test_missing_chart_entry_is_an_error_for_the_real_charts_file(self) -> None:
        errors = _lockstep(charts={}, require_entry=True)
        assert len(errors) == 1
        assert "no 'kubeflow-trainer' entry" in errors[0]

    def test_missing_chart_entry_is_skipped_for_fixture_files(self) -> None:
        assert _lockstep(charts={}, require_entry=False) == []

    def test_offline_mode_never_calls_the_fetcher(self) -> None:
        errors = _lockstep(
            runtime_fetcher=lambda entry, helm: pytest.fail("offline must not render"),
        )
        assert errors == []

    def test_matching_upstream_passes_online(self) -> None:
        # The upstream fixture has no automount override, no NoNewPrivs
        # securityContext and no amd64 nodeSelector — proving all three
        # documented deviations are tolerated by the spec comparison.
        errors = _lockstep(
            online=True,
            runtime_fetcher=lambda entry, helm: _upstream_runtime(),
        )
        assert errors == []

    def test_upstream_image_drift_fails_online(self) -> None:
        errors = _lockstep(
            online=True,
            runtime_fetcher=lambda entry, helm: _upstream_runtime(
                image="pytorch/pytorch:8.8.8-runtime"
            ),
        )
        image_errors = [e for e in errors if "re-extract the runtime" in e]
        assert len(image_errors) == 1
        assert "pytorch/pytorch:8.8.8-runtime" in image_errors[0]
        assert _TRAINER_IMAGE in image_errors[0]

    def test_a_shipped_runtime_without_the_amd64_pin_fails_online(self) -> None:
        # The deviations are required, not just tolerated: the image is
        # linux/amd64 only, so dropping the pin is drift.
        unpinned = _RUNTIME_MANIFEST_FIXTURE.replace(
            "                  nodeSelector:\n                    kubernetes.io/arch: amd64\n", ""
        )
        assert unpinned != _RUNTIME_MANIFEST_FIXTURE
        errors = _lockstep(
            manifest_text=unpinned,
            online=True,
            runtime_fetcher=lambda entry, helm: _upstream_runtime(),
        )
        assert len(errors) == 1
        assert "differs from what chart" in errors[0]

    def test_non_image_spec_drift_fails_online(self) -> None:
        upstream = _upstream_runtime()
        upstream["spec"]["mlPolicy"]["torch"] = {"numProcPerNode": "2"}
        errors = _lockstep(online=True, runtime_fetcher=lambda entry, helm: upstream)
        assert len(errors) == 1
        assert "differs from what chart" in errors[0]
        assert "_apply_documented_runtime_deviations" in errors[0]

    def test_semantic_label_drift_fails_online(self) -> None:
        shipped = _RUNTIME_MANIFEST_FIXTURE.replace(
            "trainer.kubeflow.org/webhook-validation: disabled",
            "trainer.kubeflow.org/webhook-validation: enabled",
        )
        errors = _lockstep(
            manifest_text=shipped,
            online=True,
            runtime_fetcher=lambda entry, helm: _upstream_runtime(),
        )
        assert len(errors) == 1
        assert "webhook-validation" in errors[0]

    def test_render_failure_is_reported_not_swallowed(self) -> None:
        def _boom(entry: dict, helm: str) -> dict:
            raise RuntimeError("helm template oci://ghcr.io/... failed: registry down")

        errors = _lockstep(online=True, runtime_fetcher=_boom)
        assert len(errors) == 1
        assert "registry down" in errors[0]


# ── Slurm REST API version lockstep ──────────────────────────────────────────
#
# ``SLURM_API_VERSION`` (gco/slurm_config.py) is the slurmrestd plugin version
# every GCO surface addresses. Offline: the example job, the live-validation
# probe, the API doc and the route module's shape note must repeat it exactly.
# Online: the slurmrestd image pinned in charts.yaml must serve it
# (``slurmrestd -d list``). All offline here: the image run is faked at the
# fetcher seam, exactly as the trainer check fakes its chart render.

_SLURM_PIN = "v0.0.44"
_SLURMRESTD_IMAGE = "ghcr.io/slinkyproject/slurmrestd:26.05.5-ubuntu24.04"
_SLURM_CONFIG_FIXTURE = (
    "#: Image pins GCO keeps in lockstep with the chart version in charts.yaml.\n"
    'SLURM_IMAGE_TAG = "26.05.5-ubuntu24.04"\n'
    "\n"
    "#: The slurmrestd OpenAPI plugin version every GCO surface addresses.\n"
    'SLURM_API_VERSION = "v0.0.44"\n'
)
_SLURM_SURFACES_FIXTURE = {
    "examples/slurm-cluster-job.yaml": (
        '          RESTAPI = "http://slinky-slurm-restapi.gco-jobs.svc.cluster.local:6820"\n'
        '          API_VER = "v0.0.44"\n'
    ),
    "docs/API.md": '  "jobs": {"total": 1},\n  "api_version": "v0.0.44"\n',
    "gco/services/api_routes/slurm.py": "    # slurmrestd's job_desc_msg (v0.0.44): ...\n",
}
# Verbatim ``slurmrestd -d list`` output from the pinned image (unordered upstream).
_SLURMRESTD_LISTING = (
    "Possible data_parser plugins:\n"
    "data_parser/v0.0.45\n"
    "data_parser/v0.0.43\n"
    "data_parser/v0.0.44\n"
    "data_parser/v0.0.42\n"
)


_SLURMRESTD_IMAGE_PIN = {
    "repository": "ghcr.io/slinkyproject/slurmrestd",
    "tag": "26.05.5-ubuntu24.04",
}


def _slurm_charts(*, image: object = _SLURMRESTD_IMAGE_PIN) -> dict:
    """A ``slinky-slurm`` entry; ``image=None`` drops the slurmrestd image pin."""
    values: dict = {"restapi": {"replicas": 2, "slurmrestd": {}}}
    if image is not None:
        values["restapi"]["slurmrestd"]["image"] = image
    return {
        "slinky-slurm": _oci(
            enabled=False,
            repo_url="oci://ghcr.io/slinkyproject/charts",
            chart="slurm",
            version="1.2.3",
            namespace="gco-jobs",
            values=values,
        )
    }


def _slurm_lockstep(charts: dict | None = None, **overrides) -> list[str]:
    kwargs = {
        "config_source": _SLURM_CONFIG_FIXTURE,
        "surface_texts": dict(_SLURM_SURFACES_FIXTURE),
        "online": False,
    }
    kwargs.update(overrides)
    return validator.validate_slurm_api_version_lockstep(
        _slurm_charts() if charts is None else charts, **kwargs
    )


class TestSlurmApiVersionParsers:
    def test_parses_the_pin(self) -> None:
        assert validator.parse_slurm_api_version(_SLURM_CONFIG_FIXTURE) == _SLURM_PIN

    @pytest.mark.parametrize(
        "source",
        [
            'SLURM_REST_VERSION = "v0.0.44"\n',  # renamed
            'SLURM_API_VERSION = os.getenv("X", "v0.0.44")\n',  # no longer a literal
            '    SLURM_API_VERSION = "v0.0.44"\n',  # indented: not the module constant
            "",
        ],
    )
    def test_a_renamed_or_non_literal_pin_is_none(self, source: str) -> None:
        assert validator.parse_slurm_api_version(source) is None

    def test_mentions_carry_line_numbers_and_every_token(self) -> None:
        text = "x\nAPI_VER = 'v0.0.44'  # was v0.0.43\n\nnothing\nv0.0.45\n"
        assert validator.slurm_api_version_mentions(text) == [
            (2, "v0.0.44"),
            (2, "v0.0.43"),
            (5, "v0.0.45"),
        ]

    def test_mentions_ignore_other_version_shapes(self) -> None:
        assert validator.slurm_api_version_mentions("v1.0.44 0.0.44 av0.0.44 v0.0.44x") == []

    def test_served_versions_parsed_from_the_listing(self) -> None:
        assert validator.parse_served_slurm_api_versions(_SLURMRESTD_LISTING) == {
            "v0.0.42",
            "v0.0.43",
            "v0.0.44",
            "v0.0.45",
        }
        assert validator.parse_served_slurm_api_versions("slurmrestd: no plugins\n") == set()

    def test_slurmrestd_image_is_repository_colon_tag(self) -> None:
        assert validator.slurmrestd_image(_slurm_charts()["slinky-slurm"]) == _SLURMRESTD_IMAGE

    @pytest.mark.parametrize(
        "entry",
        [
            _oci(),  # no values at all
            _slurm_charts(image=None)["slinky-slurm"],
            _slurm_charts(image={"repository": "ghcr.io/slinkyproject/slurmrestd"})["slinky-slurm"],
            _slurm_charts(image={"tag": "26.05.5-ubuntu24.04"})["slinky-slurm"],
            _slurm_charts(image="ghcr.io/slinkyproject/slurmrestd:26.05.5")["slinky-slurm"],
        ],
        ids=["no-values", "no-image", "no-tag", "no-repository", "string-image"],
    )
    def test_slurmrestd_image_requires_repository_and_tag(self, entry: dict) -> None:
        assert validator.slurmrestd_image(entry) is None

    def test_real_repo_is_in_lockstep_offline(self) -> None:
        # The committed example, probe, doc and route note must all repeat the
        # committed pin — the always-on (network-free) half of the gate.
        charts = validator.load_charts(validator._DEFAULT_CHARTS)
        assert validator.validate_slurm_api_version_lockstep(charts, online=False) == []

    def test_real_repo_pin_parses_to_the_importable_constant(self) -> None:
        # The regex must see exactly what Python sees, or the script would
        # hold the surfaces to a different version than the API uses.
        from gco import slurm_config

        source = validator._SLURM_CONFIG_MODULE.read_text(encoding="utf-8")
        assert validator.parse_slurm_api_version(source) == slurm_config.SLURM_API_VERSION

    def test_real_repo_pins_the_slurmrestd_image_the_check_runs(self) -> None:
        from gco import slurm_config

        charts = validator.load_charts(validator._DEFAULT_CHARTS)
        image = validator.slurmrestd_image(charts["slinky-slurm"])
        assert image == f"ghcr.io/slinkyproject/slurmrestd:{slurm_config.SLURM_IMAGE_TAG}"


class TestSlurmApiVersionLockstepValidation:
    def test_everything_in_sync_passes_offline(self) -> None:
        assert _slurm_lockstep() == []

    def test_surface_drift_names_the_file_line_and_both_versions(self) -> None:
        surfaces = dict(_SLURM_SURFACES_FIXTURE)
        surfaces["examples/slurm-cluster-job.yaml"] = surfaces[
            "examples/slurm-cluster-job.yaml"
        ].replace("v0.0.44", "v0.0.45")

        errors = _slurm_lockstep(surface_texts=surfaces)

        assert len(errors) == 1
        assert errors[0].startswith("slurm api lockstep: examples/slurm-cluster-job.yaml:2 ")
        assert "names slurmrestd v0.0.45" in errors[0]
        assert "SLURM_API_VERSION in gco/slurm_config.py is v0.0.44" in errors[0]

    def test_every_stale_mention_is_reported(self) -> None:
        surfaces = {"docs/API.md": "v0.0.43 here\nfine v0.0.44\nand v0.0.45 there\n"}

        errors = _slurm_lockstep(surface_texts=surfaces)

        assert [e.split(" ")[3] for e in errors] == ["docs/API.md:1", "docs/API.md:3"]

    def test_a_surface_without_mentions_is_unconstrained(self) -> None:
        assert _slurm_lockstep(surface_texts={"docs/API.md": "# prose only\n"}) == []

    def test_a_renamed_pin_fails_loudly(self) -> None:
        errors = _slurm_lockstep(config_source='SLURM_REST_VERSION = "v0.0.44"\n')
        assert len(errors) == 1
        assert "no longer defines SLURM_API_VERSION" in errors[0]
        assert "update this check" in errors[0]

    def test_missing_chart_entry_is_an_error_for_the_real_charts_file(self) -> None:
        errors = _slurm_lockstep(charts={}, require_entry=True)
        assert errors == [
            "slurm api lockstep: no 'slinky-slurm' entry with a version in charts.yaml"
        ]

    def test_missing_chart_entry_is_skipped_for_fixture_files(self) -> None:
        assert _slurm_lockstep(charts={}, require_entry=False) == []
        assert _slurm_lockstep(charts={"slinky-slurm": "junk"}, require_entry=False) == []

    def test_offline_mode_never_runs_the_image(self) -> None:
        errors = _slurm_lockstep(
            versions_fetcher=lambda image, runtime: pytest.fail("offline must not run the image"),
        )
        assert errors == []

    def test_served_pin_passes_online_and_notes_newer_versions(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        errors = _slurm_lockstep(
            online=True,
            versions_fetcher=lambda image, runtime: {"v0.0.45", "v0.0.43", "v0.0.44", "v0.0.42"},
        )

        assert errors == []
        out = capsys.readouterr().out
        assert out.startswith(f"note: {_SLURMRESTD_IMAGE} serves SLURM_API_VERSION v0.0.44")
        assert "newer plugin version(s) v0.0.45;" in out
        assert "not required now" in out

    def test_newer_versions_are_listed_in_order(self, capsys: pytest.CaptureFixture[str]) -> None:
        _slurm_lockstep(
            online=True,
            versions_fetcher=lambda image, runtime: {"v0.0.46", "v0.0.44", "v0.0.45", "v0.0.100"},
        )
        assert "version(s) v0.0.45, v0.0.46, v0.0.100;" in capsys.readouterr().out

    def test_served_pin_as_the_newest_prints_no_note(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        errors = _slurm_lockstep(
            online=True, versions_fetcher=lambda image, runtime: {"v0.0.41", "v0.0.44"}
        )
        assert errors == []
        assert capsys.readouterr().out == ""

    def test_unserved_pin_fails_online_with_the_served_list(self) -> None:
        errors = _slurm_lockstep(
            online=True,
            versions_fetcher=lambda image, runtime: {"v0.0.47", "v0.0.45", "v0.0.46"},
        )

        assert len(errors) == 1
        assert (
            f"slurm api lockstep: {_SLURMRESTD_IMAGE} serves data_parser plugin version(s) "
            "v0.0.45, v0.0.46, v0.0.47 but SLURM_API_VERSION is v0.0.44"
        ) in errors[0]
        assert "404 for every Slurm request" in errors[0]
        assert "gco/slurm_config.py" in errors[0]

    def test_offline_drift_and_online_mismatch_are_both_reported(self) -> None:
        errors = _slurm_lockstep(
            surface_texts={"docs/API.md": "v0.0.43\n"},
            online=True,
            versions_fetcher=lambda image, runtime: {"v0.0.45"},
        )
        assert len(errors) == 2
        assert "docs/API.md:1" in errors[0]
        assert "serves data_parser plugin version(s) v0.0.45" in errors[1]

    def test_fetcher_receives_the_pinned_image_and_the_chosen_runtime(self) -> None:
        calls: list[tuple[str, str]] = []

        def record(image: str, runtime: str) -> set[str]:
            calls.append((image, runtime))
            return {_SLURM_PIN}

        assert (
            _slurm_lockstep(online=True, versions_fetcher=record, container_runtime="finch") == []
        )
        assert calls == [(_SLURMRESTD_IMAGE, "finch")]

    def test_fetcher_failure_is_reported_not_swallowed(self) -> None:
        def _boom(image: str, runtime: str) -> set[str]:
            raise RuntimeError(f"docker run {image} (slurmrestd -d list) failed: pull timed out")

        errors = _slurm_lockstep(online=True, versions_fetcher=_boom)
        assert errors == [
            f"slurm api lockstep: docker run {_SLURMRESTD_IMAGE} (slurmrestd -d list) failed: "
            "pull timed out"
        ]

    def test_a_restructured_image_pin_fails_online_only(self) -> None:
        charts = _slurm_charts(image=None)
        assert _slurm_lockstep(charts) == []

        errors = _slurm_lockstep(
            charts,
            online=True,
            versions_fetcher=lambda image, runtime: pytest.fail("nothing to run"),
        )

        assert len(errors) == 1
        assert "slinky-slurm.values.restapi.slurmrestd.image" in errors[0]
        assert "update this check" in errors[0]


class TestFetchServedSlurmApiVersions:
    """The image run, with the retry ladder faked so no container ever starts."""

    def test_runs_the_image_without_network_and_parses_stdout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict = {}

        def fake_retry(cmd, env, **kwargs):
            seen["cmd"] = cmd
            seen["kwargs"] = kwargs
            return (0, _SLURMRESTD_LISTING, "")

        monkeypatch.setattr(validator, "_run_with_retry", fake_retry)

        served = validator.fetch_served_slurm_api_versions(_SLURMRESTD_IMAGE, "finch")

        assert served == {"v0.0.42", "v0.0.43", "v0.0.44", "v0.0.45"}
        assert seen["cmd"] == [
            "finch",
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "slurmrestd",
            _SLURMRESTD_IMAGE,
            "-d",
            "list",
        ]
        assert seen["kwargs"]["timeout"] == 600
        assert seen["kwargs"]["description"] == f"finch run {_SLURMRESTD_IMAGE} slurmrestd -d list"

    def test_defaults_to_docker_and_accepts_the_listing_on_stderr(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[list[str]] = []
        monkeypatch.setattr(
            validator,
            "_run_with_retry",
            lambda cmd, env, **k: (seen.append(cmd), (0, "", _SLURMRESTD_LISTING))[1],
        )

        served = validator.fetch_served_slurm_api_versions(_SLURMRESTD_IMAGE)

        assert served == {"v0.0.42", "v0.0.43", "v0.0.44", "v0.0.45"}
        assert seen[0][0] == "docker"

    def test_a_failed_run_is_a_runtime_error_with_the_tail(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            validator,
            "_run_with_retry",
            lambda cmd, env, **k: (125, "", "Error: manifest unknown: 26.05.5-ubuntu24.04"),
        )

        with pytest.raises(RuntimeError, match="manifest unknown") as excinfo:
            validator.fetch_served_slurm_api_versions(_SLURMRESTD_IMAGE)

        assert str(excinfo.value).startswith(
            f"docker run {_SLURMRESTD_IMAGE} (slurmrestd -d list) failed: "
        )

    def test_a_failed_run_with_only_stdout_reports_that(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            validator, "_run_with_retry", lambda cmd, env, **k: (1, "fatal: no such user", "")
        )

        with pytest.raises(RuntimeError, match="fatal: no such user"):
            validator.fetch_served_slurm_api_versions(_SLURMRESTD_IMAGE)

    def test_a_listing_without_plugins_is_a_runtime_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            validator, "_run_with_retry", lambda cmd, env, **k: (0, "Possible plugins:\n", "")
        )

        with pytest.raises(RuntimeError, match=r"printed no data_parser/vX\.Y\.Z plugin lines"):
            validator.fetch_served_slurm_api_versions(_SLURMRESTD_IMAGE)


class TestSlurmApiVersionLockstepFileFallbacks:
    def test_an_unreadable_config_module_is_reported_not_raised(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(validator, "_SLURM_CONFIG_MODULE", tmp_path / "missing.py")

        errors = validator.validate_slurm_api_version_lockstep(_slurm_charts())

        assert len(errors) == 1
        assert errors[0].startswith("slurm api lockstep: cannot read")
        assert "missing.py" in errors[0]

    def test_an_unreadable_surface_is_reported_not_raised(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(validator, "_SLURM_API_VERSION_SURFACES", (tmp_path / "gone.yaml",))

        errors = validator.validate_slurm_api_version_lockstep(
            _slurm_charts(), config_source=_SLURM_CONFIG_FIXTURE
        )

        assert len(errors) == 1
        assert errors[0].startswith("slurm api lockstep: cannot read")
        assert "gone.yaml" in errors[0]

    def test_surfaces_default_to_the_files_on_disk(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # A surface outside the repo root is displayed by its full path.
        stale = tmp_path / "probe.yaml"
        stale.write_text('API_VER = "v0.0.41"\n', encoding="utf-8")
        monkeypatch.setattr(validator, "_SLURM_API_VERSION_SURFACES", (stale,))

        errors = validator.validate_slurm_api_version_lockstep(
            _slurm_charts(), config_source=_SLURM_CONFIG_FIXTURE
        )

        assert len(errors) == 1
        assert f"slurm api lockstep: {stale}:1 names slurmrestd v0.0.41" in errors[0]

    def test_repo_relative_display_for_in_repo_paths(self) -> None:
        assert validator._repo_relative(validator._SLURM_CONFIG_MODULE) == "gco/slurm_config.py"


class TestMainSlurmLockstepWiring:
    """``main()`` plumbing for the container-runtime half of the Slurm check."""

    @pytest.fixture(autouse=True)
    def _default_runtime(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A developer's own GCO_CONTAINER_RUNTIME must not change what these assert.
        monkeypatch.delenv("GCO_CONTAINER_RUNTIME", raising=False)

    @staticmethod
    def _charts_file(tmp_path: Path) -> Path:
        path = tmp_path / "charts.yaml"
        path.write_text(yaml.safe_dump({"charts": _slurm_charts()}), encoding="utf-8")
        return path

    @staticmethod
    def _which(available: set[str]):
        return lambda name: f"/usr/bin/{name}" if name in available else None

    def test_online_mode_without_a_container_runtime_is_exit_two(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(validator.shutil, "which", self._which({"helm"}))
        monkeypatch.setattr(
            validator,
            "fetch_served_slurm_api_versions",
            lambda image, runtime: pytest.fail("must not run without a runtime"),
        )

        rc = validator.main(["--charts", str(self._charts_file(tmp_path)), "--mode", "online"])

        assert rc == 2
        err = capsys.readouterr().err
        assert "--mode online requires the 'docker' binary on PATH" in err
        assert "--container-runtime podman|finch" in err

    def test_auto_mode_without_a_container_runtime_notes_and_skips_that_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(validator.shutil, "which", self._which({"helm"}))
        monkeypatch.setattr(
            validator, "_run_with_retry", lambda cmd, env, **k: (0, "version: 1.2.3\n", "")
        )
        monkeypatch.setattr(
            validator,
            "fetch_served_slurm_api_versions",
            lambda image, runtime: pytest.fail("auto mode must skip the image run"),
        )

        rc = validator.main(["--charts", str(self._charts_file(tmp_path)), "--mode", "auto"])

        assert rc == 0
        out = capsys.readouterr().out
        assert "note: 'docker' not found on PATH; skipping the online slurmrestd" in out
        assert "resolvable + rendered" in out

    def test_online_mode_runs_the_image_with_the_chosen_runtime(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(validator.shutil, "which", self._which({"helm", "finch"}))
        monkeypatch.setattr(
            validator, "_run_with_retry", lambda cmd, env, **k: (0, "version: 1.2.3\n", "")
        )
        calls: list[tuple[str, str]] = []

        def fake_fetch(image: str, runtime: str) -> set[str]:
            calls.append((image, runtime))
            return {"v0.0.44"}

        monkeypatch.setattr(validator, "fetch_served_slurm_api_versions", fake_fetch)

        rc = validator.main(
            [
                "--charts",
                str(self._charts_file(tmp_path)),
                "--mode",
                "online",
                "--container-runtime",
                "finch",
            ]
        )

        assert rc == 0
        assert calls == [(_SLURMRESTD_IMAGE, "finch")]
        assert "note:" not in capsys.readouterr().out

    def test_the_repo_wide_runtime_variable_sets_the_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GCO_CONTAINER_RUNTIME", "podman")
        monkeypatch.setattr(validator.shutil, "which", self._which({"helm", "podman"}))
        monkeypatch.setattr(
            validator, "_run_with_retry", lambda cmd, env, **k: (0, "version: 1.2.3\n", "")
        )
        calls: list[str] = []
        monkeypatch.setattr(
            validator,
            "fetch_served_slurm_api_versions",
            lambda image, runtime: (calls.append(runtime), {"v0.0.44"})[1],
        )

        rc = validator.main(["--charts", str(self._charts_file(tmp_path)), "--mode", "online"])

        assert rc == 0
        assert calls == ["podman"]

    def test_online_mismatch_fails_the_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(validator.shutil, "which", self._which({"helm", "docker"}))
        monkeypatch.setattr(
            validator, "_run_with_retry", lambda cmd, env, **k: (0, "version: 1.2.3\n", "")
        )
        monkeypatch.setattr(
            validator, "fetch_served_slurm_api_versions", lambda image, runtime: {"v0.0.45"}
        )

        rc = validator.main(["--charts", str(self._charts_file(tmp_path)), "--mode", "online"])

        assert rc == 1
        assert "but SLURM_API_VERSION is v0.0.44" in capsys.readouterr().out

    def test_offline_mode_never_looks_for_a_container_runtime(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(validator.shutil, "which", self._which(set()))

        rc = validator.main(["--charts", str(self._charts_file(tmp_path)), "--mode", "offline"])

        assert rc == 0
        assert "docker" not in capsys.readouterr().out


# ── Volcano image / chart lockstep ───────────────────────────────────────────


def _volcano_entry(version: str = "1.16.0", **basic) -> dict:
    """A ``volcano`` charts.yaml entry pinning ``v1.16.0``, with ``values.basic`` overrides."""
    values = {
        "basic": {
            "scheduler_image_name": "volcanosh/vc-scheduler",
            "image_tag_version": "v1.16.0",
            **basic,
        }
    }
    return _classic(
        repo_name="volcano-sh",
        repo_url="https://volcano-sh.github.io/helm-charts",
        chart="volcano",
        version=version,
        namespace="volcano-system",
        values=values,
    )


def _volcano_lockstep(charts: dict | None = None, **overrides) -> list[str]:
    kwargs = {"online": False}
    kwargs.update(overrides)
    return validator.validate_volcano_image_lockstep(
        {"volcano": _volcano_entry()} if charts is None else charts, **kwargs
    )


class TestVolcanoImageTags:
    def test_returns_the_shared_tag_and_every_non_empty_override(self) -> None:
        entry = _volcano_entry(
            scheduler_image_tag_version=" v1.16.1 ",
            hypernode_controller_image_tag_version="v1.16.2",
            admission_image_tag_version="",
            controller_image_tag_version=None,
        )

        assert validator.volcano_image_tags(entry) == {
            "image_tag_version": "v1.16.0",
            "scheduler_image_tag_version": "v1.16.1",
            "hypernode_controller_image_tag_version": "v1.16.2",
        }

    def test_other_basic_keys_are_not_tags(self) -> None:
        entry = _volcano_entry(image_tag_version_note="v0", image_registry="docker.io")
        assert validator.volcano_image_tags(entry) == {"image_tag_version": "v1.16.0"}

    @pytest.mark.parametrize(
        "values",
        [None, {}, {"basic": None}, {"basic": ["image_tag_version"]}],
        ids=["no-values", "no-basic", "null-basic", "list-basic"],
    )
    def test_an_entry_without_a_basic_mapping_pins_nothing(self, values) -> None:
        assert validator.volcano_image_tags({"version": "1.16.0", "values": values}) == {}

    def test_real_charts_pin_only_the_shared_tag(self) -> None:
        charts = validator.load_charts(validator._DEFAULT_CHARTS)
        tags = validator.volcano_image_tags(charts["volcano"])
        assert tags == {"image_tag_version": f"v{charts['volcano']['version']}"}


class TestChartAppVersionFromShow:
    def test_reads_app_version(self) -> None:
        show = "apiVersion: v2\nappVersion: 1.16.0\nname: volcano\nversion: 1.16.0\n"
        assert validator.chart_app_version_from_show(show) == "1.16.0"

    @pytest.mark.parametrize(
        "show",
        [
            "name: volcano\nversion: 1.16.0\n",
            "appVersion: ''\n",
            "appVersion: 1.16\n",
            "- not\n- a mapping\n",
            "appVersion: [unclosed\n",
        ],
        ids=["absent", "empty", "not-a-string", "not-a-mapping", "invalid-yaml"],
    )
    def test_anything_else_is_none(self, show: str) -> None:
        assert validator.chart_app_version_from_show(show) is None


class TestVolcanoImageLockstepValidation:
    def test_matching_tags_pass_offline(self) -> None:
        assert _volcano_lockstep() == []

    def test_a_stale_shared_tag_names_the_key_both_versions_and_the_fix(self) -> None:
        charts = {"volcano": _volcano_entry(image_tag_version="v1.15.2")}

        errors = _volcano_lockstep(charts)

        assert len(errors) == 1
        assert errors[0].startswith(
            "volcano image lockstep: charts.yaml volcano.values.basic.image_tag_version is "
            "'v1.15.2' but the chart is 1.16.0; pin 'v1.16.0' in the same change."
        )
        assert "reject every PodGroup update" in errors[0]

    def test_every_stale_override_is_reported_in_key_order(self) -> None:
        charts = {
            "volcano": _volcano_entry(
                scheduler_image_tag_version="v1.15.2",
                admission_image_tag_version="v1.15.1",
                controller_image_tag_version="",
            )
        }

        errors = _volcano_lockstep(charts)

        assert [e.split(" ")[4] for e in errors] == [
            "volcano.values.basic.admission_image_tag_version",
            "volcano.values.basic.scheduler_image_tag_version",
        ]

    def test_a_tag_without_the_v_prefix_is_stale(self) -> None:
        # Volcano tags its images v<version>; 1.16.0 names no image.
        errors = _volcano_lockstep({"volcano": _volcano_entry(image_tag_version="1.16.0")})
        assert len(errors) == 1
        assert "is '1.16.0' but the chart is 1.16.0; pin 'v1.16.0'" in errors[0]

    def test_a_v_prefixed_chart_version_is_compared_without_it(self) -> None:
        assert _volcano_lockstep({"volcano": _volcano_entry(version="v1.16.0")}) == []

    def test_an_entry_that_pins_no_tag_fails(self) -> None:
        entry = _volcano_entry()
        del entry["values"]["basic"]["image_tag_version"]

        errors = _volcano_lockstep({"volcano": entry})

        assert errors == [
            "volcano image lockstep: charts.yaml volcano.values.basic pins no "
            "image_tag_version; gco images mirror reads it to know which tag to copy"
        ]

    def test_missing_chart_entry_is_an_error_for_the_real_charts_file(self) -> None:
        assert _volcano_lockstep({}, require_entry=True) == [
            "volcano image lockstep: no 'volcano' entry with a version in charts.yaml"
        ]

    @pytest.mark.parametrize(
        "charts",
        [{}, {"volcano": "junk"}, {"volcano": {"chart": "volcano"}}],
        ids=["absent", "not-a-mapping", "no-version"],
    )
    def test_missing_chart_entry_is_skipped_for_fixture_files(self, charts: dict) -> None:
        assert _volcano_lockstep(charts, require_entry=False) == []

    def test_offline_mode_never_asks_helm(self) -> None:
        errors = _volcano_lockstep(
            app_version_fetcher=lambda entry, helm: pytest.fail("offline must not call helm")
        )
        assert errors == []

    @pytest.mark.parametrize("app_version", ["1.16.0", "v1.16.0"])
    def test_a_matching_app_version_passes_online(self, app_version: str) -> None:
        assert (
            _volcano_lockstep(online=True, app_version_fetcher=lambda entry, helm: app_version)
            == []
        )

    def test_an_app_version_other_than_the_chart_version_fails_online(self) -> None:
        errors = _volcano_lockstep(online=True, app_version_fetcher=lambda entry, helm: "1.16.1")

        assert errors == [
            "volcano image lockstep: chart 1.16.0 declares appVersion 1.16.1, so its images "
            "are not tagged v<chart version>; pin 'v1.16.1' and change this check to compare "
            "against appVersion"
        ]

    def test_fetcher_receives_the_entry_and_the_helm_binary(self) -> None:
        calls: list[tuple[dict, str]] = []
        charts = {"volcano": _volcano_entry()}

        def record(entry: dict, helm: str) -> str:
            calls.append((entry, helm))
            return "1.16.0"

        errors = _volcano_lockstep(
            charts, online=True, app_version_fetcher=record, helm_binary="h3"
        )

        assert errors == []
        assert calls == [(charts["volcano"], "h3")]

    def test_fetcher_failure_is_reported_not_swallowed(self) -> None:
        def _boom(entry: dict, helm: str) -> str:
            raise RuntimeError("helm show chart volcano-sh/volcano at '1.16.0' failed: timeout")

        errors = _volcano_lockstep(online=True, app_version_fetcher=_boom)

        assert errors == [
            "volcano image lockstep: helm show chart volcano-sh/volcano at '1.16.0' failed: timeout"
        ]

    def test_stale_tags_and_an_online_mismatch_are_both_reported(self) -> None:
        errors = _volcano_lockstep(
            {"volcano": _volcano_entry(image_tag_version="v1.15.2")},
            online=True,
            app_version_fetcher=lambda entry, helm: "1.16.1",
        )
        assert len(errors) == 2
        assert "is 'v1.15.2' but the chart is 1.16.0" in errors[0]
        assert "declares appVersion 1.16.1" in errors[1]

    def test_real_repo_is_in_lockstep_offline(self) -> None:
        # The always-on half of the gate, on the committed charts.yaml: the
        # pinned images are the chart's own release.
        charts = validator.load_charts(validator._DEFAULT_CHARTS)
        assert validator.validate_volcano_image_lockstep(charts, online=False) == []


class TestFetchVolcanoAppVersion:
    """The ``helm show chart`` call, with the retry ladder faked so helm never runs."""

    def test_adds_the_classic_repo_then_reads_app_version(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[tuple[list[str], dict]] = []

        def fake_retry(cmd, env, **kwargs):
            calls.append((cmd, kwargs))
            if cmd[1:3] == ["show", "chart"]:
                return (0, "appVersion: 1.16.0\nversion: 1.16.0\n", "")
            return (0, "", "")

        monkeypatch.setattr(validator, "_run_with_retry", fake_retry)

        assert validator.fetch_volcano_app_version(_volcano_entry(), "h3") == "1.16.0"

        commands = [cmd for cmd, _ in calls]
        assert commands[0][:4] == [
            "h3",
            "repo",
            "add",
            "volcano-sh",
        ]
        assert commands[-1] == [
            "h3",
            "show",
            "chart",
            "volcano-sh/volcano",
            "--version",
            "1.16.0",
        ]
        assert calls[-1][1]["description"] == "helm show chart volcano (appVersion)"

    def test_an_oci_chart_needs_no_repo_add(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []
        monkeypatch.setattr(
            validator,
            "_run_with_retry",
            lambda cmd, env, **k: (calls.append(cmd), (0, "appVersion: v1.16.0\n", ""))[1],
        )
        entry = _volcano_entry()
        entry.update(repo_url="oci://example.invalid/charts", use_oci=True)

        assert validator.fetch_volcano_app_version(entry) == "v1.16.0"
        assert calls == [
            ["helm", "show", "chart", "oci://example.invalid/charts/volcano", "--version", "1.16.0"]
        ]

    def test_a_failed_show_is_a_runtime_error_with_the_tail(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            validator,
            "_run_with_retry",
            lambda cmd, env, **k: (
                (1, "", 'Error: chart "volcano" version "1.16.0" not found')
                if cmd[1] == "show"
                else (0, "", "")
            ),
        )

        with pytest.raises(RuntimeError) as excinfo:
            validator.fetch_volcano_app_version(_volcano_entry())

        assert str(excinfo.value) == (
            "helm show chart volcano-sh/volcano at '1.16.0' failed: "
            'Error: chart "volcano" version "1.16.0" not found'
        )

    def test_a_chart_without_app_version_is_a_runtime_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            validator, "_run_with_retry", lambda cmd, env, **k: (0, "version: 1.16.0\n", "")
        )

        with pytest.raises(RuntimeError, match=r"^chart 1\.16\.0 declares no appVersion; update"):
            validator.fetch_volcano_app_version(_volcano_entry())

    def test_an_entry_helm_cannot_address_is_a_runtime_error(self) -> None:
        entry = _volcano_entry()
        del entry["repo_url"]

        with pytest.raises(RuntimeError, match="cannot build a Helm reference from the 'volcano'"):
            validator.fetch_volcano_app_version(entry)


class TestMainVolcanoLockstepWiring:
    @staticmethod
    def _charts_file(tmp_path: Path, **basic) -> Path:
        path = tmp_path / "charts.yaml"
        path.write_text(
            yaml.safe_dump({"charts": {"volcano": _volcano_entry(**basic)}}), encoding="utf-8"
        )
        return path

    def test_offline_mode_reports_a_stale_tag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = self._charts_file(tmp_path, image_tag_version="v1.15.2")

        rc = validator.main(["--charts", str(path), "--mode", "offline"])

        assert rc == 1
        assert "volcano.values.basic.image_tag_version is 'v1.15.2'" in capsys.readouterr().out

    def test_online_mode_reads_app_version_with_the_chosen_helm(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(validator.shutil, "which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr(
            validator, "_run_with_retry", lambda cmd, env, **k: (0, "version: 1.16.0\n", "")
        )
        calls: list[str] = []
        monkeypatch.setattr(
            validator,
            "fetch_volcano_app_version",
            lambda entry, helm: (calls.append(helm), "1.16.0")[1],
        )

        rc = validator.main(
            [
                "--charts",
                str(self._charts_file(tmp_path)),
                "--mode",
                "online",
                "--helm-binary",
                "helm3",
            ]
        )

        assert rc == 0
        assert calls == ["helm3"]

    def test_the_real_charts_file_requires_the_entry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # main() holds only the repository's own charts.yaml to the entry.
        charts = validator.load_charts(validator._DEFAULT_CHARTS)
        del charts["volcano"]
        path = tmp_path / "charts.yaml"
        path.write_text(yaml.safe_dump({"charts": charts}), encoding="utf-8")
        monkeypatch.setattr(validator, "_DEFAULT_CHARTS", path)

        rc = validator.main(["--charts", str(path), "--mode", "offline"])

        assert rc == 1
        assert "no 'volcano' entry with a version in charts.yaml" in capsys.readouterr().out


# ── Remaining branches ────────────────────────────────────────────────────────
#
# Everything below closes a specific branch the suites above route around.
# Grouped by the function they land in; ``validator._run`` is faked the same
# way TestValidateOnlineRepass does, so helm is never actually invoked.


def _fake_ref(name: str = "keda", *, use_oci: bool = False, values: dict | None = None):
    return validator.ChartRef(
        name=name,
        chart=name,
        version="1.2.3",
        repo_name="repo",
        repo_url="oci://example.invalid/charts" if use_oci else "https://example.invalid/charts",
        use_oci=use_oci,
        namespace="default",
        enabled=True,
        values=values or {},
    )


class TestBuildRefsSkips:
    def test_a_non_mapping_entry_is_skipped(self) -> None:
        """``validate_structure`` already reports it; no point asking Helm."""
        assert validator.build_refs({"broken": "not-a-mapping", "keda": _classic()}) != []
        assert [ref.name for ref in validator.build_refs({"broken": "not-a-mapping"})] == []

    @pytest.mark.parametrize("field", ["chart", "repo_url"])
    def test_an_entry_missing_a_reference_field_is_skipped(self, field: str) -> None:
        entry = _classic()
        entry[field] = "   "
        assert validator.build_refs({"keda": entry}) == []


class TestRunSubprocessBoundary:
    def test_run_returns_the_process_streams(self) -> None:
        rc, out, err = validator._run(
            [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr)"],
            dict(os.environ),
        )
        assert (rc, out.strip(), err.strip()) == (0, "out", "err")

    def test_run_maps_a_timeout_to_the_uniform_failure_contract(self) -> None:
        """Callers get ``(-1, "", "timeout: ...")``, never an exception."""
        rc, out, err = validator._run(
            [sys.executable, "-c", "import time; time.sleep(5)"], dict(os.environ), timeout=1
        )
        assert rc == -1
        assert out == ""
        assert err.startswith("timeout: command exceeded")


class TestRunWithRetryVerbose:
    @pytest.fixture(autouse=True)
    def _no_real_sleep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(validator.time, "sleep", lambda *_a, **_k: None)

    def test_verbose_narrates_each_failed_attempt_with_the_description(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(validator, "_run", lambda cmd, env, *, timeout=120: (1, "", "boom"))

        validator._run_with_retry(
            ["helm", "x"], {}, attempts=3, verbose=True, description="helm show chart keda"
        )

        out = capsys.readouterr().out
        assert out.count("failed, retrying in") == 2, "the last attempt is not retried"
        assert "helm show chart keda: boom" in out

    def test_verbose_falls_back_to_the_argv_when_undescribed(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(validator, "_run", lambda cmd, env, *, timeout=120: (1, "", "boom"))

        validator._run_with_retry(["helm", "repo", "update"], {}, attempts=2, verbose=True)

        assert "helm repo update: boom" in capsys.readouterr().out


class TestRenderChartValuesFile:
    def test_values_are_written_to_a_temp_file_and_removed_afterwards(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The values block reaches helm as ``--values <file>`` and never lingers."""
        seen: dict[str, object] = {}

        def fake_retry(cmd, env, **kwargs):
            index = cmd.index("--values")
            values_path = Path(cmd[index + 1])
            seen["path"] = values_path
            seen["content"] = yaml.safe_load(values_path.read_text(encoding="utf-8"))
            return (0, "", "")

        monkeypatch.setattr(validator, "_run_with_retry", fake_retry)

        error = validator._render_chart(
            _fake_ref(values={"replicaCount": 3}), "repo/keda", "helm", {}
        )

        assert error is None
        assert seen["content"] == {"replicaCount": 3}
        assert not Path(seen["path"]).exists(), "the temporary values file leaked"

    def test_a_values_block_that_cannot_be_serialised_surfaces_the_real_error(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """If ``yaml.safe_dump`` raises, *that* error propagates and no file leaks.

        Regression: the handler used to ``os.close(fd)`` after ``fdopen`` had
        already closed it, which raised ``EBADF`` in place of the real exception
        and left the half-written values file behind.
        """

        def explode(*_a, **_k):
            raise TypeError("unserialisable")

        monkeypatch.setattr(validator.yaml, "safe_dump", explode)
        monkeypatch.setattr(validator.tempfile, "tempdir", str(tmp_path))

        with pytest.raises(TypeError, match="unserialisable"):
            validator._render_chart(_fake_ref(values={"k": object()}), "repo/keda", "helm", {})

        assert list(tmp_path.iterdir()) == [], "the temporary values file leaked"

    def test_a_render_failure_is_returned_with_the_error_tail(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            validator, "_run_with_retry", lambda cmd, env, **k: (1, "", "template: bad value")
        )

        error = validator._render_chart(_fake_ref(), "repo/keda", "helm", {})

        assert error == "chart failed to render (helm template): template: bad value"


class TestSyncClassicReposFailures:
    def test_a_failing_repo_add_is_reported_and_the_index_still_refreshed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[list[str]] = []

        def fake_retry(cmd, env, **kwargs):
            calls.append(list(cmd))
            if cmd[1:3] == ["repo", "add"]:
                return (
                    1,
                    "",
                    "Error: looks like https://example.invalid is not a valid chart repository",
                )
            return (0, "", "")

        monkeypatch.setattr(validator, "_run_with_retry", fake_retry)

        errors = validator._sync_classic_repos({"repo": "https://example.invalid"}, "helm", {})

        assert errors == [
            "helm repo add repo (https://example.invalid) failed: Error: looks like "
            "https://example.invalid is not a valid chart repository"
        ]
        assert ["helm", "repo", "update"] in calls

    def test_no_classic_repos_means_no_index_refresh(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An all-OCI charts file must not run ``helm repo update`` against nothing."""
        calls: list[list[str]] = []
        monkeypatch.setattr(
            validator,
            "_run_with_retry",
            lambda cmd, env, **k: (calls.append(list(cmd)), (0, "", ""))[1],
        )

        assert validator._sync_classic_repos({}, "helm", {}) == []
        assert calls == []


class TestValidateRefsVerbose:
    """The verbose narration for each resolve/render outcome."""

    def _route(self, monkeypatch: pytest.MonkeyPatch, *, show: tuple, template: tuple) -> None:
        def fake_retry(cmd, env, **kwargs):
            return show if cmd[1] == "show" else template

        monkeypatch.setattr(validator, "_run_with_retry", fake_retry)

    def test_resolve_failure_is_narrated(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._route(monkeypatch, show=(1, "", "not found"), template=(0, "", ""))

        failures = validator._validate_refs([_fake_ref()], "helm", {}, verbose=True)

        assert "keda" in failures
        assert "FAIL  resolve  keda 1.2.3" in capsys.readouterr().out

    def test_version_disagreement_is_a_failure_even_when_resolve_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Helm silently serving a different version is the classic pin-drift."""
        self._route(monkeypatch, show=(0, "version: 9.9.9\n", ""), template=(0, "", ""))

        failures = validator._validate_refs([_fake_ref()], "helm", {}, skip_template=True)

        assert failures == {"keda": ["keda: requested version '1.2.3' but helm resolved '9.9.9'"]}

    def test_render_success_and_failure_are_both_narrated(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._route(monkeypatch, show=(0, "version: 1.2.3\n", ""), template=(0, "", ""))
        assert validator._validate_refs([_fake_ref()], "helm", {}, verbose=True) == {}
        assert "ok    render   keda 1.2.3" in capsys.readouterr().out

        self._route(monkeypatch, show=(0, "version: 1.2.3\n", ""), template=(1, "", "nope"))
        failures = validator._validate_refs([_fake_ref()], "helm", {}, verbose=True)
        assert "keda" in failures
        assert "FAIL  render   keda 1.2.3" in capsys.readouterr().out


class TestValidateOnlineEdges:
    @pytest.fixture(autouse=True)
    def _no_real_sleep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(validator.time, "sleep", lambda *_a, **_k: None)

    def test_no_refs_is_an_immediate_empty_result(self) -> None:
        """Nothing to validate must not spin up a Helm home or touch the network."""
        assert validator.validate_online([]) == []

    def test_a_verbose_repass_announces_itself(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        shows = {"n": 0}

        # Faked at the *retry* boundary: faking `_run` would let the inner
        # per-command retry absorb the blip, and the outer re-pass -- the thing
        # under test -- would never trigger.
        def fake_retry(cmd, env, **kwargs):
            if cmd[1] == "show":
                shows["n"] += 1
                return (1, "", "blip") if shows["n"] == 1 else (0, "version: 1.2.3\n", "")
            return (0, "", "")

        monkeypatch.setattr(validator, "_run_with_retry", fake_retry)

        errors = validator.validate_online(
            [_fake_ref()], skip_template=True, verbose=True, passes=2, repass_delay=0
        )

        assert errors == []
        assert "re-pass 2/2: retrying 1 failed chart(s)" in capsys.readouterr().out


class TestGoModFetch:
    """``fetch_lbc_go_mod`` against a stubbed ``urlopen`` -- never the network."""

    @pytest.fixture(autouse=True)
    def _no_real_sleep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(validator.time, "sleep", lambda *_a, **_k: None)

    class _Response:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *_: object) -> None:
            return None

    def test_returns_the_decoded_go_mod(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import urllib.request

        seen: dict[str, object] = {}

        def fake_urlopen(url, timeout=None):
            seen["url"] = url
            return self._Response(b"module x\n\nrequire sigs.k8s.io/gateway-api v1.5.0\n")

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        text = validator.fetch_lbc_go_mod("3.5.0")

        assert "gateway-api v1.5.0" in text
        assert seen["url"] == (
            "https://raw.githubusercontent.com/kubernetes-sigs/aws-load-balancer-controller/v3.5.0/go.mod"
        )

    def test_retries_transient_failures_then_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import urllib.error
        import urllib.request

        attempts = {"n": 0}

        def flaky(url, timeout=None):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise urllib.error.URLError("reset")
            return self._Response(b"module x\n")

        monkeypatch.setattr(urllib.request, "urlopen", flaky)

        assert validator.fetch_lbc_go_mod("3.5.0") == "module x\n"
        assert attempts["n"] == 3

    def test_gives_up_after_the_attempt_budget_with_the_last_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import urllib.request

        def down(url, timeout=None):
            raise TimeoutError("timed out")

        monkeypatch.setattr(urllib.request, "urlopen", down)

        with pytest.raises(RuntimeError, match=r"could not fetch .*go\.mod: timed out"):
            validator.fetch_lbc_go_mod("3.5.0")


class TestGatewayLockstepFileFallbacks:
    def test_an_unreadable_handler_is_reported_not_raised(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(validator, "_HANDLER_PATH", tmp_path / "missing" / "handler.py")

        errors = validator.validate_gateway_lockstep(
            {"aws-load-balancer-controller": _classic(version="3.5.0")}
        )

        assert len(errors) == 1
        assert errors[0].startswith("gateway lockstep: cannot read")


class TestTrainerLockstepParserEdges:
    def test_shipped_runtime_parser_returns_none_for_invalid_yaml(self) -> None:
        assert validator.parse_shipped_torch_runtime("kind: [unterminated") is None

    def test_upstream_render_parser_returns_none_for_invalid_yaml(self) -> None:
        assert validator.upstream_torch_runtime_from_render("kind: [unterminated") is None

    def test_upstream_render_parser_skips_configmaps_that_are_not_the_installer(self) -> None:
        render = (
            "kind: ConfigMap\nmetadata:\n  name: other-config\ndata:\n  runtimes.yaml: 'x'\n"
            "---\nkind: ConfigMap\nmetadata:\n  name: trainer-runtimes-installer\ndata:\n"
            "  notes.txt: 'no runtimes key'\n"
        )
        assert validator.upstream_torch_runtime_from_render(render) is None

    def test_upstream_render_parser_returns_none_for_an_unparseable_payload(self) -> None:
        render = (
            "kind: ConfigMap\nmetadata:\n  name: trainer-runtimes-installer\ndata:\n"
            "  runtimes.yaml: 'kind: [unterminated'\n"
        )
        assert validator.upstream_torch_runtime_from_render(render) is None

    def test_upstream_render_parser_skips_a_payload_without_the_runtime(self) -> None:
        render = (
            "kind: ConfigMap\nmetadata:\n  name: trainer-runtimes-installer\ndata:\n"
            "  runtimes.yaml: |\n    kind: ClusterTrainingRuntime\n    metadata:\n"
            "      name: some-other-runtime\n"
        )
        assert validator.upstream_torch_runtime_from_render(render) is None

    @pytest.mark.parametrize(
        "runtime",
        [
            pytest.param(
                {"spec": {"template": {"spec": {"replicatedJobs": "not-a-list"}}}},
                id="jobs-not-a-list",
            ),
            pytest.param(
                {
                    "spec": {
                        "template": {
                            "spec": {"replicatedJobs": ["not-a-mapping", {"name": "other"}]}
                        }
                    }
                },
                id="no-node-job",
            ),
            pytest.param(
                {
                    "spec": {
                        "template": {
                            "spec": {
                                "replicatedJobs": [
                                    {
                                        "name": "node",
                                        "template": {
                                            "spec": {"template": {"spec": {"containers": "nope"}}}
                                        },
                                    }
                                ]
                            }
                        }
                    }
                },
                id="containers-not-a-list",
            ),
            pytest.param(
                {
                    "spec": {
                        "template": {
                            "spec": {
                                "replicatedJobs": [
                                    {
                                        "name": "node",
                                        "template": {
                                            "spec": {
                                                "template": {
                                                    "spec": {
                                                        "containers": [
                                                            "not-a-mapping",
                                                            {"name": "sidecar", "image": "x"},
                                                        ]
                                                    }
                                                }
                                            }
                                        },
                                    }
                                ]
                            }
                        }
                    }
                },
                id="no-node-container",
            ),
            pytest.param(
                {
                    "spec": {
                        "template": {
                            "spec": {
                                "replicatedJobs": [
                                    {
                                        "name": "node",
                                        "template": {
                                            "spec": {
                                                "template": {
                                                    "spec": {
                                                        "containers": [
                                                            {"name": "node", "image": 42}
                                                        ]
                                                    }
                                                }
                                            }
                                        },
                                    }
                                ]
                            }
                        }
                    }
                },
                id="image-not-a-string",
            ),
        ],
    )
    def test_trainer_node_image_returns_none_for_every_malformed_shape(self, runtime: dict) -> None:
        assert validator.trainer_node_image(runtime) is None

    def test_example_trainer_image_edges(self) -> None:
        assert validator.example_trainer_image("kind: [unterminated") is None
        assert (
            validator.example_trainer_image("kind: TrainJob\nspec:\n  trainer:\n    image: 7\n")
            is None
        )
        assert validator.example_trainer_image("kind: Job\n") is None

    def test_documented_deviations_skip_malformed_node_jobs(self) -> None:
        """A shape the deviation pass cannot navigate is left untouched, not crashed on."""
        spec = {
            "template": {
                "spec": {
                    "replicatedJobs": [
                        "not-a-mapping",
                        {"name": "other"},
                        {
                            "name": "node",
                            "template": {"spec": {"template": {"spec": "not-a-mapping"}}},
                        },
                        {
                            "name": "node",
                            "template": {
                                "spec": {"template": {"spec": {"nodeSelector": "not-a-mapping"}}}
                            },
                        },
                        {
                            "name": "node",
                            "template": {
                                "spec": {
                                    "template": {
                                        "spec": {
                                            "containers": [
                                                "not-a-mapping",
                                                {"name": "sidecar"},
                                                {
                                                    "name": "node",
                                                    "securityContext": "not-a-mapping",
                                                },
                                            ]
                                        }
                                    }
                                }
                            },
                        },
                    ]
                }
            }
        }

        adjusted = validator._apply_documented_runtime_deviations(spec)

        jobs = adjusted["template"]["spec"]["replicatedJobs"]
        node_pod = jobs[4]["template"]["spec"]["template"]["spec"]
        assert node_pod["automountServiceAccountToken"] is False
        assert node_pod["nodeSelector"] == {"kubernetes.io/arch": "amd64"}
        # A non-mapping securityContext or nodeSelector is left alone rather
        # than overwritten.
        assert node_pod["containers"][2]["securityContext"] == "not-a-mapping"
        assert jobs[3]["template"]["spec"]["template"]["spec"]["nodeSelector"] == "not-a-mapping"
        assert adjusted["template"]["spec"]["replicatedJobs"][0] == "not-a-mapping"

    def test_documented_deviations_tolerate_a_non_list_jobs_field(self) -> None:
        spec = {"template": {"spec": {"replicatedJobs": "nope"}}}
        assert validator._apply_documented_runtime_deviations(spec) == spec


class TestFetchUpstreamTorchRuntime:
    """The render step of the online trainer lockstep, with helm faked."""

    _RENDER = (
        "kind: ConfigMap\nmetadata:\n  name: trainer-runtimes-installer\ndata:\n"
        "  runtimes.yaml: |\n    kind: ClusterTrainingRuntime\n    metadata:\n"
        "      name: torch-distributed\n    spec: {}\n"
    )

    def test_an_unbuildable_entry_is_refused(self) -> None:
        with pytest.raises(RuntimeError, match="cannot build a Helm reference"):
            validator.fetch_upstream_torch_runtime({"chart": ""})

    def test_a_classic_entry_syncs_its_repo_first(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []

        def fake_retry(cmd, env, **kwargs):
            calls.append(list(cmd))
            return (0, self._RENDER, "")

        monkeypatch.setattr(validator, "_run_with_retry", fake_retry)

        runtime = validator.fetch_upstream_torch_runtime(_classic(chart="kubeflow-trainer"))

        assert runtime["metadata"]["name"] == "torch-distributed"
        assert calls[0][1:3] == ["repo", "add"], "classic repos are added before templating"
        assert any("runtimes.torchDistributed.enabled=true" in call for call in calls)

    def test_an_oci_entry_skips_the_repo_sync(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []
        monkeypatch.setattr(
            validator,
            "_run_with_retry",
            lambda cmd, env, **k: (calls.append(list(cmd)), (0, self._RENDER, ""))[1],
        )

        validator.fetch_upstream_torch_runtime(_oci(chart="kubeflow-trainer"))

        assert all(call[1] == "template" for call in calls)

    def test_a_render_failure_is_a_runtime_error_with_the_tail(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            validator, "_run_with_retry", lambda cmd, env, **k: (1, "", "registry 503")
        )

        with pytest.raises(RuntimeError, match=r"helm template .* failed: registry 503"):
            validator.fetch_upstream_torch_runtime(_oci(chart="kubeflow-trainer"))

    def test_a_render_without_the_runtime_is_an_actionable_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            validator, "_run_with_retry", lambda cmd, env, **k: (0, "kind: Service\n", "")
        )

        with pytest.raises(RuntimeError, match="no longer ships a 'runtimes-installer' ConfigMap"):
            validator.fetch_upstream_torch_runtime(_oci(chart="kubeflow-trainer"))


class TestTrainerLockstepFileFallbacks:
    @pytest.mark.parametrize(
        "attribute", ["_TRAINER_RUNTIME_MANIFEST", "_TRAINJOB_EXAMPLE", "_DISTRIBUTED_TRAINING_DOC"]
    )
    def test_an_unreadable_input_file_is_reported_not_raised(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, attribute: str
    ) -> None:
        monkeypatch.setattr(validator, attribute, tmp_path / "missing")

        errors = validator.validate_trainer_runtime_lockstep(
            {"kubeflow-trainer": _oci(chart="kubeflow-trainer")}
        )

        assert len(errors) == 1
        assert errors[0].startswith("trainer runtime lockstep: cannot read")

    def test_a_shipped_runtime_without_a_node_image_fails_loudly(self) -> None:
        manifest = (
            "kind: ClusterTrainingRuntime\nmetadata:\n  name: torch-distributed\n"
            "spec:\n  template:\n    spec:\n      replicatedJobs: []\n"
        )

        errors = validator.validate_trainer_runtime_lockstep(
            {"kubeflow-trainer": _oci(chart="kubeflow-trainer")},
            manifest_text=manifest,
            example_text="kind: TrainJob\n",
            doc_text="",
        )

        assert errors == [
            "trainer runtime lockstep: the shipped torch-distributed runtime has no "
            "containers[name=node] image; update this check alongside any restructure"
        ]


class TestMainRemainingPaths:
    def test_an_unparseable_charts_file_is_exit_two(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        charts = tmp_path / "charts.yaml"
        charts.write_text("charts: [unterminated", encoding="utf-8")

        assert validator.main(["--charts", str(charts)]) == 2
        assert "could not parse" in capsys.readouterr().err

    def test_online_mode_runs_the_resolve_pass_and_reports_the_rendered_scope(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The full online path, with helm faked at the retry boundary."""
        charts = tmp_path / "charts.yaml"
        charts.write_text(yaml.safe_dump({"charts": {"kueue": _oci()}}), encoding="utf-8")
        monkeypatch.setattr(validator.shutil, "which", lambda name: "/usr/bin/helm")
        monkeypatch.setattr(validator.time, "sleep", lambda *_a, **_k: None)

        def fake_retry(cmd, env, **kwargs):
            if cmd[1] == "show":
                return (0, "version: 0.18.2\n", "")
            return (0, "", "")

        monkeypatch.setattr(validator, "_run_with_retry", fake_retry)

        rc = validator.main(["--charts", str(charts), "--mode", "online"])

        assert rc == 0
        assert "resolvable + rendered at their pinned versions" in capsys.readouterr().out

    def test_online_skip_template_reports_resolve_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        charts = tmp_path / "charts.yaml"
        charts.write_text(yaml.safe_dump({"charts": {"kueue": _oci()}}), encoding="utf-8")
        monkeypatch.setattr(validator.shutil, "which", lambda name: "/usr/bin/helm")
        monkeypatch.setattr(
            validator, "_run_with_retry", lambda cmd, env, **k: (0, "version: 0.18.2\n", "")
        )

        rc = validator.main(["--charts", str(charts), "--mode", "online", "--skip-template"])

        assert rc == 0
        out = capsys.readouterr().out
        assert "resolvable at their pinned versions" in out
        assert "rendered" not in out

    def test_enabled_only_is_reflected_in_the_summary_scope(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        charts = tmp_path / "charts.yaml"
        charts.write_text(
            yaml.safe_dump({"charts": {"kueue": _oci(), "off": _oci(enabled=False)}}),
            encoding="utf-8",
        )

        rc = validator.main(["--charts", str(charts), "--mode", "offline", "--enabled-only"])

        assert rc == 0
        assert "OK: 1 Helm chart(s) (enabled) are structurally valid." in capsys.readouterr().out


class TestLastBranches:
    def test_show_output_with_a_non_string_version_is_none(self) -> None:
        """``version: 1.2`` parses as a float; only a string is a version."""
        assert validator._chart_version_from_show("version: 1.2\n") is None
        assert validator._chart_version_from_show("name: x\n") is None
        assert validator._chart_version_from_show("- not\n- a\n- mapping\n") is None

    def test_a_quiet_render_failure_is_still_recorded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without --verbose nothing is printed, but the failure must not be lost."""

        def fake_retry(cmd, env, **kwargs):
            return (0, "version: 1.2.3\n", "") if cmd[1] == "show" else (1, "", "nope")

        monkeypatch.setattr(validator, "_run_with_retry", fake_retry)

        failures = validator._validate_refs([_fake_ref()], "helm", {}, verbose=False)

        assert failures == {"keda": ["keda: chart failed to render (helm template): nope"]}

    def test_auto_mode_goes_online_when_helm_is_present(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``auto`` is the developer default: use helm if it is there, quietly."""
        charts = tmp_path / "charts.yaml"
        charts.write_text(yaml.safe_dump({"charts": {"kueue": _oci()}}), encoding="utf-8")
        monkeypatch.setattr(validator.shutil, "which", lambda name: "/usr/bin/helm")
        monkeypatch.setattr(
            validator, "_run_with_retry", lambda cmd, env, **k: (0, "version: 0.18.2\n", "")
        )

        rc = validator.main(["--charts", str(charts), "--mode", "auto"])

        assert rc == 0
        out = capsys.readouterr().out
        assert "resolvable" in out
        assert "not found on PATH" not in out


# ── installer-owned CRD pins (online half, offline tests) ────────────────────
#
# validate_installer_crd_pins pulls kube-prometheus-stack, kubeflow-trainer
# and kueue and compares them with the helm installer's pins. These tests
# drive it with a fake installer, a fake puller writing chart files, a fake
# renderer and a fake bundle fetcher; nothing touches helm or the network.

_PIN_URL = "https://example.test/crd.yaml"


def _crd_yaml(name: str, *, group: str = "example.test", served=("v1",)) -> bytes:
    crd = {
        "apiVersion": "apiextensions.k8s.io/v1",
        "kind": "CustomResourceDefinition",
        "metadata": {"name": name},
        "spec": {
            "group": group,
            "versions": [{"name": version, "served": True} for version in served],
        },
    }
    return yaml.safe_dump(crd).encode("utf-8")


def _load_documents(text: str) -> list:
    return list(yaml.safe_load_all(text))


def _bundle(name: str, url: str = _PIN_URL):
    from types import SimpleNamespace

    return SimpleNamespace(name=name, url=url)


def _fake_installer(**overrides):
    from types import SimpleNamespace

    fields = {
        "PROMETHEUS_OPERATOR_CRDS_CHART_VERSION": "94.3.0",
        "PROMETHEUS_OPERATOR_VERSION": "0.95.2",
        "PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES": (_bundle("prom-a", "https://e.test/a.yaml"),),
        "JOBSET_CRDS_CHART_VERSION": "2.4.0",
        "JOBSET_VERSION": "0.13.0",
        "PINNED_JOBSET_CRD_BUNDLES": (_bundle("jobset", "https://e.test/jobset.yaml"),),
        "LBC_CRDS_CHART_VERSION": "3.7.0",
        "KUBERAY_CRDS_CHART_VERSION": "1.8.0",
        "CHART_CRDS_DIRECTORY_BUNDLES": {
            "aws-load-balancer-controller": (
                _bundle("lbc-gateway", "https://e.test/v3.7.0/gateway-crds.yaml"),
                _bundle("lbc-crds", "https://e.test/v3.7.0/crds.yaml"),
            ),
            "kuberay-operator": (_bundle("ray-a", "https://e.test/v1.8.0/ray.io_a.yaml"),),
        },
        "_load_manifest_documents": _load_documents,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


_PIN_BYTES = {
    "prom-a": _crd_yaml("a.monitoring.coreos.com"),
    "jobset": _crd_yaml("jobsets.jobset.x-k8s.io"),
    "lbc-gateway": _crd_yaml("g.gateway.k8s.aws"),
    "lbc-crds": _crd_yaml("t.elbv2.k8s.aws") + b"---\n" + _crd_yaml("i.elbv2.k8s.aws"),
    "ray-a": _crd_yaml("a.ray.io"),
}
#: The crds/ files the fake puller writes for the charts pinned file by file.
_CRDS_DIRECTORY_FILES = {
    "aws-load-balancer-controller": {
        "gateway-crds.yaml": _PIN_BYTES["lbc-gateway"],
        "crds.yaml": _PIN_BYTES["lbc-crds"],
    },
    "kuberay-operator": {"ray.io_a.yaml": _PIN_BYTES["ray-a"]},
}


def _pin_charts() -> dict:
    return {
        "kube-prometheus-stack": {
            "repo_name": "prometheus-community",
            "repo_url": "https://prometheus-community.github.io/helm-charts",
            "chart": "kube-prometheus-stack",
            "version": "94.3.0",
        },
        "kubeflow-trainer": {
            "repo_url": "oci://ghcr.io/kubeflow/charts",
            "chart": "kubeflow-trainer",
            "version": "2.4.0",
            "use_oci": True,
        },
        "kueue": {
            "repo_url": "oci://registry.k8s.io/kueue/charts",
            "chart": "kueue",
            "version": "0.21.0",
            "use_oci": True,
            "stored_version_migration": {
                "api_group": "kueue.x-k8s.io",
                "served_versions": ["v1beta2"],
            },
        },
        "aws-load-balancer-controller": {
            "repo_name": "eks",
            "repo_url": "https://aws.github.io/eks-charts",
            "chart": "aws-load-balancer-controller",
            "version": "3.7.0",
            "skip_crds": True,
        },
        "kuberay-operator": {
            "repo_name": "kuberay",
            "repo_url": "https://ray-project.github.io/kuberay-helm",
            "chart": "kuberay-operator",
            "version": "1.8.0",
            "skip_crds": True,
        },
    }


def _fake_puller(
    *,
    kps_app="v0.95.2",
    jobset_app="v0.13.0",
    kps_files=None,
    jobset_files=None,
    crds_files=None,
):
    """Write a pulled chart's Chart.yaml and CRD files under the temp dir."""

    def pull(entry, chart_key, helm_binary, dest):
        chart_dir = dest / "chart" / chart_key
        if chart_key in _CRDS_DIRECTORY_FILES:
            crd_dir = chart_dir / "crds"
            files = (crds_files or _CRDS_DIRECTORY_FILES)[chart_key]
            chart_dir.mkdir(parents=True)
            (chart_dir / "Chart.yaml").write_text(f"name: {chart_key}\n", encoding="utf-8")
        elif chart_key == "kube-prometheus-stack":
            crd_dir = chart_dir / "charts" / "crds" / "crds"
            meta = {"name": chart_key, "version": entry["version"], "appVersion": kps_app}
            files = kps_files
            if files is None:
                files = {
                    "crd-a.yaml": b"# https://e.test/a.yaml\n" + _PIN_BYTES["prom-a"],
                }
            (chart_dir).mkdir(parents=True)
            (chart_dir / "Chart.yaml").write_text(yaml.safe_dump(meta), encoding="utf-8")
        else:
            subchart = chart_dir / "charts" / "jobset"
            crd_dir = subchart / "crds"
            files = jobset_files
            if files is None:
                files = {"jobset.x-k8s.io_jobsets.yaml": _PIN_BYTES["jobset"]}
            subchart.mkdir(parents=True)
            (subchart / "Chart.yaml").write_text(
                yaml.safe_dump({"name": "jobset", "appVersion": jobset_app}), encoding="utf-8"
            )
        crd_dir.mkdir(parents=True)
        for name, data in files.items():
            (crd_dir / name).write_bytes(data)
        return chart_dir

    return pull


def _kueue_render(*served_sets) -> str:
    documents = [
        yaml.safe_load(_crd_yaml(f"crd{i}.kueue.x-k8s.io", group="kueue.x-k8s.io", served=served))
        for i, served in enumerate(served_sets or (("v1beta2",),))
    ]
    documents.append({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "c"}})
    return yaml.safe_dump_all(documents)


def _pins(charts=None, **overrides) -> list[str]:
    kwargs = {
        "online": True,
        "installer_loader": _fake_installer,
        "chart_puller": _fake_puller(),
        "chart_renderer": lambda entry, key, helm, dest: _kueue_render(),
        "bundle_fetcher": lambda installer, bundle: _PIN_BYTES[bundle.name],
    }
    kwargs.update(overrides)
    return validator.validate_installer_crd_pins(
        _pin_charts() if charts is None else charts, **kwargs
    )


class TestInstallerCrdPins:
    """The installer's CRD pins must match the charts they were taken from."""

    def test_matching_pins_pass(self) -> None:
        assert _pins() == []

    def test_offline_runs_nothing(self) -> None:
        def boom():
            raise AssertionError("must not import the installer offline")

        assert _pins(online=False, installer_loader=boom) == []

    def test_missing_entries_are_errors_for_the_real_charts_file(self) -> None:
        errors = _pins({}, installer_loader=lambda: pytest.fail("nothing to check"))
        assert errors == [
            "kube-prometheus-stack CRD pins: no 'kube-prometheus-stack' entry with a "
            "version in charts.yaml",
            "kubeflow-trainer JobSet CRD pin: no 'kubeflow-trainer' entry with a version "
            "in charts.yaml",
            "kueue stored-version migration: no 'kueue' entry with a version in charts.yaml",
            "aws-load-balancer-controller crds/ pins: no 'aws-load-balancer-controller' entry "
            "with a version in charts.yaml",
            "kuberay-operator crds/ pins: no 'kuberay-operator' entry with a version in "
            "charts.yaml",
        ]

    def test_fixture_files_may_omit_the_entries(self) -> None:
        assert _pins({"keda": {"version": "1"}}, require_entry=False) == []

    def test_an_installer_that_cannot_be_imported_is_reported(self) -> None:
        def broken():
            raise ImportError("No module named 'boto3'")

        assert _pins(installer_loader=broken) == [
            "installer CRD pins: cannot import lambda/helm-installer/handler.py: "
            "No module named 'boto3'"
        ]

    def test_each_chart_is_checked_only_when_present(self) -> None:
        charts = {"kueue": _pin_charts()["kueue"]}
        pulled = []
        errors = _pins(
            charts,
            require_entry=False,
            chart_puller=lambda *args: pulled.append(args) or pytest.fail("no pull"),
        )
        assert errors == []
        assert pulled == []

    def test_a_fixture_file_without_kueue_checks_the_other_charts(self) -> None:
        charts = _pin_charts()
        del charts["kueue"]
        assert _pins(charts, require_entry=False, chart_renderer=lambda *a: pytest.fail("x")) == []

    def test_kube_prometheus_stack_version_and_app_version_must_match(self) -> None:
        charts = _pin_charts()
        charts["kube-prometheus-stack"]["version"] = "92.17.0"
        errors = _pins(charts, chart_puller=_fake_puller(kps_app="v0.94.2"))
        assert errors == [
            "kube-prometheus-stack CRD pins: charts.yaml pins 92.17.0 but handler.py pins "
            "the CRDs of chart 94.3.0 (PROMETHEUS_OPERATOR_CRDS_CHART_VERSION); bump them "
            "together",
            "kube-prometheus-stack CRD pins: chart 92.17.0 ships Operator v0.94.2 "
            "(appVersion) but PROMETHEUS_OPERATOR_VERSION is 0.95.2; re-pin the CRD bundles "
            "to its release",
        ]

    def test_kube_prometheus_stack_file_must_be_the_pin_plus_its_source_line(self) -> None:
        changed = b"# https://e.test/a.yaml\n# another line\n" + _PIN_BYTES["prom-a"]
        errors = _pins(chart_puller=_fake_puller(kps_files={"crd-a.yaml": changed}))
        assert errors == [
            "kube-prometheus-stack CRD pins: chart file crd-a.yaml (a.monitoring.coreos.com) "
            "differs from pinned bundle prom-a beyond its one-line source comment; re-pin it "
            "in lambda/helm-installer/handler.py"
        ]

    def test_kube_prometheus_stack_file_without_the_source_line_is_the_pin(self) -> None:
        files = {"crd-a.yaml": _PIN_BYTES["prom-a"]}
        assert _pins(chart_puller=_fake_puller(kps_files=files)) == []

    def test_pull_failures_are_reported_per_chart(self) -> None:
        def fail(entry, chart_key, helm_binary, dest):
            raise RuntimeError(f"helm pull {chart_key} failed")

        charts = _pin_charts()
        charts["kubeflow-trainer"]["version"] = "2.3.0"
        charts["kuberay-operator"]["version"] = "1.7.1"
        assert _pins(charts, chart_puller=fail) == [
            "kube-prometheus-stack CRD pins: helm pull kube-prometheus-stack failed",
            "kubeflow-trainer JobSet CRD pin: charts.yaml pins 2.3.0 but handler.py pins the "
            "JobSet CRD of chart 2.4.0 (JOBSET_CRDS_CHART_VERSION); bump them together",
            "kubeflow-trainer JobSet CRD pin: helm pull kubeflow-trainer failed",
            "aws-load-balancer-controller crds/ pins: helm pull aws-load-balancer-controller "
            "failed",
            "kuberay-operator crds/ pins: charts.yaml pins 1.7.1 but handler.py pins the crds/ "
            "files of chart 1.8.0 (KUBERAY_CRDS_CHART_VERSION); bump them together",
            "kuberay-operator crds/ pins: helm pull kuberay-operator failed",
        ]

    def test_crds_directory_files_must_be_the_pinned_files(self) -> None:
        stale = {
            "aws-load-balancer-controller": {
                "gateway-crds.yaml": _PIN_BYTES["lbc-gateway"],
                "crds.yaml": _crd_yaml("t.elbv2.k8s.aws"),
            },
            "kuberay-operator": {
                "ray.io_a.yaml": _PIN_BYTES["ray-a"],
                "ray.io_b.yaml": _crd_yaml("b.ray.io"),
            },
        }
        assert _pins(chart_puller=_fake_puller(crds_files=stale)) == [
            "aws-load-balancer-controller crds/ pins: chart file crds/crds.yaml differs from "
            "pinned bundle lbc-crds; re-pin it in lambda/helm-installer/handler.py",
            "kuberay-operator crds/ pins: crds/ files no pinned bundle covers: ray.io_b.yaml",
        ]

    def test_trainer_jobset_version_and_file_must_match(self) -> None:
        stale = {
            "jobset.x-k8s.io_jobsets.yaml": _crd_yaml("jobsets.jobset.x-k8s.io", served=("v2",))
        }
        errors = _pins(chart_puller=_fake_puller(jobset_app="v0.12.0", jobset_files=stale))
        assert errors == [
            "kubeflow-trainer JobSet CRD pin: chart 2.4.0 bundles JobSet v0.12.0 but "
            "JOBSET_VERSION is 0.13.0; re-pin PINNED_JOBSET_CRD_BUNDLES to its release",
            "kubeflow-trainer JobSet CRD pin: chart file jobset.x-k8s.io_jobsets.yaml "
            "(jobsets.jobset.x-k8s.io) differs from pinned bundle jobset; re-pin it in "
            "lambda/helm-installer/handler.py",
        ]

    def test_kueue_served_versions_must_be_what_every_crd_serves(self) -> None:
        errors = _pins(
            chart_renderer=lambda *args: _kueue_render(("v1beta2",), ("v1beta2", "v1")),
        )
        assert errors == [
            "kueue stored-version migration: charts.yaml stored_version_migration."
            "served_versions is ['v1beta2'], but in chart 0.21.0 crd1.kueue.x-k8s.io "
            "serves ['v1', 'v1beta2']; set it to the versions every kueue.x-k8s.io CRD "
            "serves (the migration keeps objects only at those versions)"
        ]

    def test_kueue_without_a_migration_needs_no_render(self) -> None:
        charts = _pin_charts()
        del charts["kueue"]["stored_version_migration"]
        assert _pins(charts, chart_renderer=lambda *args: pytest.fail("no render")) == []

    def test_kueue_render_failures_and_missing_crds_are_reported(self) -> None:
        def fail(*args):
            raise RuntimeError("helm template failed")

        assert _pins(chart_renderer=fail) == [
            "kueue stored-version migration: helm template failed"
        ]
        assert _pins(chart_renderer=lambda *args: "kind: ConfigMap\n") == [
            "kueue stored-version migration: chart 0.21.0 renders no 'kueue.x-k8s.io' CRDs"
        ]


class TestCompareChartCrds:
    """Files and pins pair by CRD name; the sets must be the same."""

    def test_sets_and_shapes_are_reported(self) -> None:
        two = _crd_yaml("x.example.test") + b"---\n" + _crd_yaml("y.example.test")
        chart_files = {
            "both.yaml": two,
            "extra.yaml": _crd_yaml("extra.example.test"),
            "none.yaml": b"kind: ConfigMap\n",
        }
        pinned = [
            ("dropped", _PIN_URL, _crd_yaml("dropped.example.test")),
            ("empty", _PIN_URL, b"kind: ConfigMap\n"),
        ]
        assert validator.compare_chart_crds("t", chart_files, pinned, _load_documents) == [
            "t: chart file both.yaml holds 2 CRDs, expected one",
            "t: chart file none.yaml holds 0 CRDs, expected one",
            "t: pinned bundle empty holds 0 CRDs",
            "t: the chart ships CRDs no pinned bundle covers: extra.example.test",
            "t: pinned bundles cover CRDs the chart does not ship: dropped.example.test",
        ]

    def test_only_the_pinned_source_line_is_tolerated(self) -> None:
        body = _crd_yaml("x.example.test")
        pinned = [("x", _PIN_URL, body)]
        with_line = {"x.yaml": f"# {_PIN_URL}\n".encode() + body}
        other_line = {"x.yaml": b"# https://elsewhere.test/x.yaml\n" + body}
        assert (
            validator.compare_chart_crds(
                "t", with_line, pinned, _load_documents, source_comment=True
            )
            == []
        )
        assert validator.compare_chart_crds("t", with_line, pinned, _load_documents) == [
            "t: chart file x.yaml (x.example.test) differs from pinned bundle x; re-pin it in "
            "lambda/helm-installer/handler.py"
        ]
        assert validator.compare_chart_crds(
            "t", other_line, pinned, _load_documents, source_comment=True
        ) == [
            "t: chart file x.yaml (x.example.test) differs from pinned bundle x beyond its "
            "one-line source comment; re-pin it in lambda/helm-installer/handler.py"
        ]


class TestServedVersionsByCrd:
    def test_only_served_versions_of_the_group_count(self) -> None:
        documents = [
            None,
            {"kind": "ConfigMap"},
            yaml.safe_load(_crd_yaml("other.example.test", served=("v9",))),
            {
                "kind": "CustomResourceDefinition",
                "metadata": {"name": "q.kueue.x-k8s.io"},
                "spec": {
                    "group": "kueue.x-k8s.io",
                    "versions": [
                        {"name": "v1beta1", "served": False},
                        {"name": "v1beta2", "served": True},
                        "not-a-mapping",
                    ],
                },
            },
            {"kind": "CustomResourceDefinition", "spec": {"group": "kueue.x-k8s.io"}},
        ]
        text = yaml.safe_dump_all(documents)
        assert validator.served_versions_by_crd(text, "kueue.x-k8s.io", _load_documents) == {
            "q.kueue.x-k8s.io": ["v1beta2"],
            "": [],
        }


class TestInstallerCrdPinHelpers:
    """The default loader, puller, renderer and fetcher."""

    def test_load_installer_reads_the_real_pins_without_side_effects(self) -> None:
        import logging

        root = logging.getLogger()
        before_level, before_path = root.level, list(sys.path)
        root.setLevel(logging.WARNING)
        try:
            installer = validator.load_installer()
            assert root.level == logging.WARNING
        finally:
            root.setLevel(before_level)
        assert sys.path == before_path
        charts = validator.load_charts(LIVE_CHARTS)
        assert charts["kubeflow-trainer"]["version"] == installer.JOBSET_CRDS_CHART_VERSION
        assert (
            charts["kube-prometheus-stack"]["version"]
            == installer.PROMETHEUS_OPERATOR_CRDS_CHART_VERSION
        )
        assert installer._load_manifest_documents("- =\n") == [["="]]

    def test_load_installer_without_a_loader_is_an_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(importlib.util, "spec_from_file_location", lambda *a, **k: None)
        with pytest.raises(RuntimeError, match="cannot load"):
            validator.load_installer(Path("/nonexistent/handler.py"))

    def test_pull_chart_adds_a_classic_repo_and_untars(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = []
        monkeypatch.setattr(
            validator,
            "_sync_classic_repos",
            lambda classic, helm, env: calls.append(("repo", classic)) or [],
        )

        def fake_retry(cmd, env, **kwargs):
            calls.append(("pull", cmd))
            chart_dir = Path(cmd[cmd.index("--untardir") + 1]) / "kube-prometheus-stack"
            chart_dir.mkdir(parents=True)
            (chart_dir / "Chart.yaml").write_text("name: kube-prometheus-stack\n")
            return 0, "", ""

        monkeypatch.setattr(validator, "_run_with_retry", fake_retry)
        entry = _pin_charts()["kube-prometheus-stack"]
        chart_dir = validator.pull_chart(entry, "kube-prometheus-stack", "helm", tmp_path)
        assert chart_dir == tmp_path / "chart" / "kube-prometheus-stack"
        assert calls[0] == ("repo", {"prometheus-community": entry["repo_url"]})
        assert calls[1][1][:6] == [
            "helm",
            "pull",
            "prometheus-community/kube-prometheus-stack",
            "--version",
            "94.3.0",
            "--untar",
        ]

    def test_pull_chart_failures(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        with pytest.raises(RuntimeError, match="cannot build a Helm reference"):
            validator.pull_chart({"version": "1"}, "kueue", "helm", tmp_path)
        entry = _pin_charts()["kueue"]
        monkeypatch.setattr(validator, "_sync_classic_repos", lambda *a: pytest.fail("OCI"))
        monkeypatch.setattr(validator, "_run_with_retry", lambda cmd, env, **k: (1, "", "denied"))
        with pytest.raises(RuntimeError, match=r"at '0\.21\.0' failed: denied"):
            validator.pull_chart(entry, "kueue", "helm", tmp_path)
        monkeypatch.setattr(validator, "_run_with_retry", lambda cmd, env, **k: (0, "", ""))
        with pytest.raises(RuntimeError, match=r"left no kueue/Chart\.yaml"):
            validator.pull_chart(entry, "kueue", "helm", tmp_path)

    def test_chart_metadata_must_be_a_mapping(self, tmp_path: Path) -> None:
        (tmp_path / "Chart.yaml").write_text("- not a mapping\n")
        with pytest.raises(RuntimeError, match=r"Chart\.yaml is not a mapping"):
            validator._chart_metadata(tmp_path)

    def test_render_chart_templates_the_pulled_chart_with_its_values(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            validator, "pull_chart", lambda entry, key, helm, dest: dest / "chart" / key
        )
        seen = {}

        def fake_run(cmd, env, **kwargs):
            seen["cmd"] = cmd
            seen["values"] = yaml.safe_load(Path(cmd[-1]).read_text(encoding="utf-8"))
            return 0, "rendered", ""

        monkeypatch.setattr(validator, "_run", fake_run)
        entry = {**_pin_charts()["kueue"], "namespace": "kueue-system", "values": {"a": 1}}
        assert validator.render_chart(entry, "kueue", "helm", tmp_path) == "rendered"
        assert seen["cmd"][:6] == [
            "helm",
            "template",
            "kueue",
            str(tmp_path / "chart" / "kueue"),
            "--namespace",
            "kueue-system",
        ]
        assert seen["values"] == {"a": 1}
        monkeypatch.setattr(validator, "_run", lambda cmd, env, **k: (1, "", "bad template"))
        with pytest.raises(RuntimeError, match="pulled kueue chart failed: bad template"):
            validator.render_chart({"version": "1", "values": None}, "kueue", "helm", tmp_path)

    def test_fetch_pinned_bundle_downloads_with_retries_then_verifies(self) -> None:
        from types import SimpleNamespace

        calls = []
        installer = SimpleNamespace(
            _download_crd_bundle_with_retries=lambda bundle: (
                calls.append(("get", bundle)) or b"verified"
            ),
            _verify_crd_bundle=lambda bundle, body: calls.append(("verify", bundle, body)),
        )
        assert validator.fetch_pinned_bundle(installer, "b") == b"verified"
        assert calls == [("get", "b"), ("verify", "b", b"verified")]

    def test_fetch_pinned_bundle_retries_a_reset_download(self, monkeypatch) -> None:
        """A connection reset, as raw.githubusercontent.com answered in CI, is retried."""
        import urllib3

        installer = validator.load_installer()
        bundle = installer.ALL_PINNED_CRD_BUNDLES[0]
        answers = iter([urllib3.exceptions.ProtocolError("Connection aborted.")])
        body = b"pinned"

        def download(_bundle):
            error = next(answers, None)
            if error is not None:
                raise error
            return body

        monkeypatch.setattr(installer, "_download_crd_bundle", download)
        monkeypatch.setattr(installer.time, "sleep", lambda _seconds: None)
        verified = []
        monkeypatch.setattr(
            installer, "_verify_crd_bundle", lambda b, data: verified.append((b, data))
        )
        assert validator.fetch_pinned_bundle(installer, bundle) == body
        assert verified == [(bundle, body)]


class TestCompareCrdFiles:
    """crds/ files and pins pair by file name, byte for byte."""

    def test_unpinned_dropped_and_changed_files_are_reported(self) -> None:
        pinned = [
            ("a", "https://e.test/a.yaml", b"a"),
            ("gone", "https://e.test/gone.yaml", b"g"),
        ]
        chart_files = {"a.yaml": b"changed", "new.yaml": b"n"}
        assert validator.compare_crd_files("t", chart_files, pinned) == [
            "t: crds/ files no pinned bundle covers: new.yaml",
            "t: pinned bundles name files the chart's crds/ no longer has: gone.yaml",
            "t: chart file crds/a.yaml differs from pinned bundle a; re-pin it in "
            "lambda/helm-installer/handler.py",
        ]
        assert validator.compare_crd_files("t", {"a.yaml": b"a"}, pinned[:1]) == []


# validate_crds_directory_ownership: every chart's crds/ CRDs (rendered with
# --include-crds minus without) must be none, or skip_crds plus pins holding
# exactly those CRDs. A fake lister stands in for the pull and the renders.


def _guard_charts() -> dict:
    charts = _pin_charts()
    charts["kube-prometheus-stack"]["skip_crds"] = True
    charts["kubeflow-trainer"]["skip_crds"] = True
    charts["keda"] = {
        "repo_name": "kedacore",
        "repo_url": "https://kedacore.github.io/charts",
        "chart": "keda",
        "version": "2.21.1",
    }
    return charts


_CRDS_DIRECTORY_CRDS = {
    "kube-prometheus-stack": {"a.monitoring.coreos.com"},
    "kubeflow-trainer": {"jobsets.jobset.x-k8s.io"},
    "aws-load-balancer-controller": {"g.gateway.k8s.aws", "t.elbv2.k8s.aws", "i.elbv2.k8s.aws"},
    "kuberay-operator": {"a.ray.io"},
}


def _guard_installer():
    installer = _fake_installer()
    installer.CHART_CRDS_DIRECTORY_BUNDLES = {
        **installer.CHART_CRDS_DIRECTORY_BUNDLES,
        "kube-prometheus-stack": installer.PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES,
        "kubeflow-trainer": installer.PINNED_JOBSET_CRD_BUNDLES,
    }
    return installer


def _guard(charts=None, *, crds=None, **overrides) -> list[str]:
    listed = {**_CRDS_DIRECTORY_CRDS, **(crds or {})}
    kwargs = {
        "online": True,
        "installer_loader": _guard_installer,
        "crd_lister": lambda entry, key, helm, dest, load: set(listed.get(key, ())),
        "bundle_fetcher": lambda installer, bundle: _PIN_BYTES[bundle.name],
    }
    kwargs.update(overrides)
    return validator.validate_crds_directory_ownership(
        _guard_charts() if charts is None else charts, **kwargs
    )


class TestCrdsDirectoryOwnership:
    """A chart may install CRDs from crds/ only through the installer's pins."""

    def test_covered_charts_and_charts_without_crds_directories_pass(self) -> None:
        assert _guard() == []

    def test_offline_and_fixture_files_run_nothing(self) -> None:
        def boom():
            raise AssertionError("must not import the installer")

        assert _guard(online=False, installer_loader=boom) == []
        assert _guard(require_entry=False, installer_loader=boom) == []

    def test_an_installer_that_cannot_be_imported_is_reported(self) -> None:
        def broken():
            raise ImportError("No module named 'urllib3'")

        assert _guard(installer_loader=broken) == [
            "crds/ ownership: cannot import lambda/helm-installer/handler.py: "
            "No module named 'urllib3'"
        ]

    def test_a_chart_that_starts_shipping_crds_fails(self) -> None:
        assert _guard(crds={"keda": {"b.keda.sh", "a.keda.sh"}}) == [
            "crds/ ownership: keda 2.21.1 installs CRDs from a crds/ directory (a.keda.sh, "
            "b.keda.sh), which Helm never upgrades; pin them in "
            "lambda/helm-installer/handler.py (CHART_CRDS_DIRECTORY_BUNDLES and "
            "_apply_chart_crds) and set skip_crds: true in charts.yaml"
        ]

    def test_pinned_crds_need_skip_crds(self) -> None:
        charts = _guard_charts()
        del charts["kuberay-operator"]["skip_crds"]
        assert _guard(charts) == [
            "crds/ ownership: kuberay-operator: the installer applies its crds/ CRDs but "
            "charts.yaml does not set skip_crds: true, so Helm also installs them on a first "
            "install"
        ]

    def test_pins_must_hold_exactly_the_charts_crds(self) -> None:
        errors = _guard(
            crds={
                "aws-load-balancer-controller": {"g.gateway.k8s.aws", "t.elbv2.k8s.aws", "n.aws"},
                "kuberay-operator": set(),
            }
        )
        assert errors == [
            "crds/ ownership: aws-load-balancer-controller 3.7.0 installs n.aws CRDs from "
            "crds/ beyond the installer's pins, and the pins hold i.elbv2.k8s.aws CRDs the "
            "chart's crds/ does not; make CHART_CRDS_DIRECTORY_BUNDLES hold exactly the "
            "chart's crds/ CRDs",
            "crds/ ownership: kuberay-operator 1.8.0 installs no other CRDs from crds/ beyond "
            "the installer's pins, and the pins hold a.ray.io CRDs the chart's crds/ does not; "
            "make CHART_CRDS_DIRECTORY_BUNDLES hold exactly the chart's crds/ CRDs",
        ]
        missing_only = _guard(crds={"kuberay-operator": {"a.ray.io", "b.ray.io"}})
        assert missing_only == [
            "crds/ ownership: kuberay-operator 1.8.0 installs b.ray.io CRDs from crds/ beyond "
            "the installer's pins, and the pins hold no other CRDs the chart's crds/ does not; "
            "make CHART_CRDS_DIRECTORY_BUNDLES hold exactly the chart's crds/ CRDs"
        ]

    def test_pull_render_and_download_failures_are_reported_per_chart(self) -> None:
        def lister(entry, key, helm, dest, load):
            if key == "keda":
                raise RuntimeError("helm pull keda failed")
            return set(_CRDS_DIRECTORY_CRDS.get(key, ()))

        assert _guard(crd_lister=lister) == ["crds/ ownership: keda: helm pull keda failed"]

    def test_default_lister_renders_with_and_without_crds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            validator, "pull_chart", lambda entry, key, helm, dest: dest / "chart" / key
        )
        commands = []

        def fake_run(cmd, env, **kwargs):
            commands.append(cmd)
            documents = _crd_yaml("t.example.test")
            if "--include-crds" in cmd:
                documents += b"---\n" + _crd_yaml("crds-dir.example.test")
            return 0, documents.decode("utf-8"), ""

        monkeypatch.setattr(validator, "_run", fake_run)
        entry = {"version": "1", "namespace": "ns", "values": {"a": 1}}
        crds = validator.crds_directory_crds(entry, "c", "helm", tmp_path, _load_documents)
        assert crds == {"crds-dir.example.test"}
        assert [cmd[-1] == "--include-crds" for cmd in commands] == [False, True]
        assert commands[0][:6] == [
            "helm",
            "template",
            "c",
            str(tmp_path / "chart" / "c"),
            "--namespace",
            "ns",
        ]

    def test_main_runs_the_guard_for_the_repository_charts_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = []
        monkeypatch.setattr(
            validator,
            "validate_crds_directory_ownership",
            lambda charts, **kwargs: seen.append(kwargs) or [],
        )
        charts = tmp_path / "charts.yaml"
        charts.write_text(yaml.safe_dump({"charts": {"kueue": _oci()}}), encoding="utf-8")
        assert validator.main(["--charts", str(charts), "--mode", "offline"]) == 0
        assert seen == [{"online": False, "helm_binary": "helm", "require_entry": False}]
