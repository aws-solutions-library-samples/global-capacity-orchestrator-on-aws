"""The installer CRD step the kind jobs run (`.github/scripts/apply_installer_crds.py`):
`integration:kind:cost-pipeline` before kube-prometheus-stack's `helm install`,
`integration:kind:examples-smoke` before the Kubeflow Trainer install and its
upgrade, and `integration:kind:platform-addons` for the load balancer
controller's and KubeRay's CRDs. The script imports the helm installer's
handler from its file (`sys.path` and the root-logger level restored, as in
`validate_helm_charts.py`), runs its `_apply_chart_crds` with the chart's
`charts.yaml` entry and then `_validate_crd_bundles` for the bundles it
applied under a deadline, and prints the evidence. Covers the real handler's
apply, wait and live check for all four charts against a recorded kubectl
(server-side apply as the installer's field manager, Established waits, one
`get` per bundle, the annotations and live schema comparison reported per
bundle), a live schema that differs failing with the handler's message,
connection-level download failures retried and every other failure
immediate, the usage errors (a missing kubeconfig, a chart not in
`charts.yaml`, one the installer applies no CRDs for, Trainer with
`jobset.install: false`, one without `skip_crds: true`), and the workflow
contract: every chart whose CRDs the installer owns is applied by the script
in a kind job, and every `helm install` or `helm upgrade` of a `skip_crds`
chart in `integration-tests.yml` runs with `--skip-crds` after the script
applied that chart's CRDs. Uses a fake bundle download and a recorded kubectl;
it never contacts GitHub or an API server.
"""

from __future__ import annotations

import contextlib
import copy
import importlib.util
import json
import logging
import re
import runpy
import shlex
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from urllib3.exceptions import ProtocolError

REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = REPO_ROOT / ".github" / "scripts" / "apply_installer_crds.py"
_spec = importlib.util.spec_from_file_location("apply_installer_crds", _SCRIPT)
assert _spec is not None and _spec.loader is not None
script = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("apply_installer_crds", script)
_spec.loader.exec_module(script)

WORKFLOW = REPO_ROOT / ".github" / "workflows" / "integration-tests.yml"
CHARTS_YAML = REPO_ROOT / "lambda" / "helm-installer" / "charts.yaml"
KUBECONFIG_ARG = '--kubeconfig "${HOME}/.kube/config"'

LBC = "aws-load-balancer-controller"
KPS = "kube-prometheus-stack"
TRAINER = "kubeflow-trainer"
KUBERAY = "kuberay-operator"


def _synthetic_resources(bundle: Any) -> list[dict[str, Any]]:
    """A bundle's inventory: its CRDs (with its release annotation) and other objects."""
    resources: list[dict[str, Any]] = []
    for index in range(bundle.crd_count):
        crd: dict[str, Any] = {
            "apiVersion": "apiextensions.k8s.io/v1",
            "kind": "CustomResourceDefinition",
            "metadata": {"name": f"things{index}.{bundle.name}.example.com"},
            "spec": {
                "versions": [
                    {
                        "name": "v1",
                        "served": True,
                        "storage": True,
                        "schema": {
                            "openAPIV3Schema": {
                                "type": "object",
                                "properties": {
                                    "spec": {
                                        "type": "object",
                                        "properties": {
                                            "replicas": {"type": "integer", "maximum": 10.0}
                                        },
                                    }
                                },
                            }
                        },
                    }
                ]
            },
        }
        if bundle.version_annotation is not None:
            name, value = bundle.version_annotation
            crd["metadata"]["annotations"] = {name: value}
        resources.append(crd)
    for index in range(bundle.object_count - bundle.crd_count):
        resources.append(
            {
                "apiVersion": "admissionregistration.k8s.io/v1",
                "kind": "ValidatingAdmissionPolicy",
                "metadata": {"name": f"policy{index}.{bundle.name}"},
            }
        )
    return resources


#: What ``kubectl wait`` prints for a CRD whose ``status.conditions`` is still ``null``.
_CONDITIONS_UNSET = (
    "error: .status.conditions accessor error: <nil> is of the type <nil>, expected []interface{}"
)


class FakeCluster:
    """The pinned downloads and kubectl, against an API server that stores what is applied."""

    def __init__(
        self,
        installer: Any,
        *,
        drop_live_property: bool = False,
        waits_before_conditions: int = 0,
    ) -> None:
        self.installer = installer
        self.drop_live_property = drop_live_property
        #: Waits that find the new CRDs without a status condition yet.
        self.waits_before_conditions = waits_before_conditions
        self.files: dict[str, list[dict[str, Any]]] = {}
        self.live: dict[str, dict[str, Any]] = {}
        self.calls: list[list[str]] = []
        self.kubeconfigs: set[str] = set()
        self.download_failures = 0

    @contextlib.contextmanager
    def verified_bundle(self, bundle: Any) -> Iterator[tuple[str, list[dict[str, Any]]]]:
        if self.download_failures:
            self.download_failures -= 1
            raise ProtocolError("Connection aborted.", ConnectionResetError(104, "reset"))
        path = f"/fake/{bundle.name}.yaml"
        resources = _synthetic_resources(bundle)
        self.files[path] = resources
        yield path, resources

    def run_kubectl(
        self,
        args: list[str],
        kubeconfig: str,
        command_timeout_seconds: int = 0,
        log_output: bool = True,
    ) -> tuple[int, str, str]:
        del command_timeout_seconds, log_output
        self.calls.append(list(args))
        self.kubeconfigs.add(kubeconfig)
        if args[0] == "apply":
            for resource in self.files[args[-1]]:
                stored = copy.deepcopy(resource)
                if self.drop_live_property and stored["kind"] == "CustomResourceDefinition":
                    schema = stored["spec"]["versions"][0]["schema"]["openAPIV3Schema"]
                    del schema["properties"]["spec"]["properties"]["replicas"]
                stored["status"] = {"conditions": [{"type": "Established", "status": "True"}]}
                self.live[stored["metadata"]["name"]] = stored
            return 0, "serverside-applied", ""
        if args[0] == "wait":
            if self.waits_before_conditions:
                self.waits_before_conditions -= 1
                return 1, "", _CONDITIONS_UNSET
            return 0, "condition met", ""
        assert args[:2] == ["get", "-f"], args
        items = [self.live[resource["metadata"]["name"]] for resource in self.files[args[2]]]
        return 0, json.dumps({"apiVersion": "v1", "kind": "List", "items": items}), ""

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(self.installer, "_verified_crd_bundle", self.verified_bundle)
        monkeypatch.setattr(self.installer, "run_kubectl", self.run_kubectl)


@pytest.fixture
def installer() -> Any:
    """A fresh import of the real handler, so each test patches its own module."""
    return script.load_installer()


@pytest.fixture
def kubeconfig(tmp_path: Path) -> str:
    path = tmp_path / "kubeconfig"
    path.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
    return str(path)


def _run(installer: Any, *argv: str, sleeps: list[float] | None = None) -> int:
    recorded = sleeps if sleeps is not None else []
    return script.main(list(argv), loader=lambda: installer, sleep=recorded.append)


def _charts() -> dict[str, Any]:
    return yaml.safe_load(CHARTS_YAML.read_text(encoding="utf-8"))["charts"]


class TestInstallerCode:
    """The handler's own apply, wait and live check run, for each chart it owns CRDs for."""

    @pytest.mark.parametrize("chart", [LBC, KPS, TRAINER, KUBERAY])
    def test_each_chart_applies_waits_and_validates_its_bundles(
        self,
        chart: str,
        installer: Any,
        kubeconfig: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cluster = FakeCluster(installer)
        cluster.install(monkeypatch)
        deadlines: list[float] = []
        validate = installer._validate_crd_bundles

        def spy(bundles: Any, config: str, deadline: float) -> Any:
            deadlines.append(deadline - time.monotonic())
            return validate(bundles, config, deadline)

        monkeypatch.setattr(installer, "_validate_crd_bundles", spy)

        assert _run(installer, "--kubeconfig", kubeconfig, chart) == 0

        expected = {
            LBC: (*installer.PINNED_GATEWAY_CRD_BUNDLES, *installer.PINNED_LBC_CRD_BUNDLES),
            KPS: installer.PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES,
            TRAINER: installer.PINNED_JOBSET_CRD_BUNDLES,
            KUBERAY: installer.PINNED_KUBERAY_CRD_BUNDLES,
        }[chart]
        paths = [f"/fake/{bundle.name}.yaml" for bundle in expected]
        applies = [call for call in cluster.calls if call[0] == "apply"]
        assert applies == [
            [
                "apply",
                "--server-side=true",
                "--force-conflicts",
                "--field-manager=gco-helm-installer",
                "-f",
                path,
            ]
            for path in paths
        ]
        waits = [call for call in cluster.calls if call[0] == "wait"]
        # LBC waits after the Gateway bundles and again after crds.yaml.
        assert len(waits) == (2 if chart == LBC else 1)
        assert all(call[1] == "--for=condition=Established" for call in waits)
        gets = [call for call in cluster.calls if call[0] == "get"]
        assert gets == [["get", "-f", path, "-o", "json"] for path in paths]
        # Validation follows the whole apply step, under the default deadline.
        assert cluster.calls.index(gets[0]) > cluster.calls.index(waits[-1])
        assert len(deadlines) == 1
        assert 0 < deadlines[0] <= script.DEFAULT_VALIDATION_TIMEOUT_SECONDS
        assert cluster.kubeconfigs == {kubeconfig}

        out = capsys.readouterr().out
        assert f"{chart}: applied {len(expected)} pinned CRD bundle(s) server-side" in out
        for bundle in expected:
            line = next(row for row in out.splitlines() if row.startswith(f"  {bundle.name}: "))
            assert f"{bundle.object_count} object(s), {bundle.crd_count} CRD(s)" in line
            assert f"sha256 {bundle.sha256}" in line
            assert ("live versions and schemas" in line) is bundle.match_live_schema
            if bundle.version_annotation is not None:
                assert "=".join(bundle.version_annotation) in line

    def test_a_wait_that_beats_the_first_status_condition_is_run_again(
        self,
        installer: Any,
        kubeconfig: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The JobSet step of a kind job failed 200 ms after its apply: the API
        server had not yet written the new CRD's first condition, and ``kubectl
        wait`` fails on ``conditions: null`` instead of waiting."""
        cluster = FakeCluster(installer, waits_before_conditions=1)
        cluster.install(monkeypatch)
        delays: list[float] = []
        monkeypatch.setattr(installer.time, "sleep", delays.append)

        assert _run(installer, "--kubeconfig", kubeconfig, TRAINER) == 0

        waits = [call for call in cluster.calls if call[0] == "wait"]
        assert len(waits) == 2
        assert waits[0] == waits[1]
        assert delays == [installer.CRD_ESTABLISHED_RETRY_DELAY_SECONDS]
        assert f"{TRAINER}: applied 1 pinned CRD bundle(s) server-side" in capsys.readouterr().out

    def test_several_charts_run_in_order(
        self,
        installer: Any,
        kubeconfig: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        FakeCluster(installer).install(monkeypatch)
        assert _run(installer, "--kubeconfig", kubeconfig, LBC, KUBERAY) == 0
        out = capsys.readouterr().out
        assert out.index(f"{LBC}: applied 3 pinned") < out.index(
            f"{KUBERAY}: applied {len(installer.PINNED_KUBERAY_CRD_BUNDLES)} pinned"
        )

    def test_a_live_schema_that_differs_fails_with_the_handlers_message(
        self,
        installer: Any,
        kubeconfig: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # The API server answers with a schema other than the one applied:
        # the Gateway bundles have no schema check, crds.yaml does.
        FakeCluster(installer, drop_live_property=True).install(monkeypatch)
        assert _run(installer, "--kubeconfig", kubeconfig, LBC) == 1
        out = capsys.readouterr().out
        (error,) = [line for line in out.splitlines() if line.startswith("::error::")]
        bundle = installer.PINNED_LBC_CRD_BUNDLES[0].name
        assert error.startswith(
            f"::error::{LBC}: installer CRD step failed: live {bundle}: "
            f"things0.{bundle}.example.com v1 schema differs from the pinned file "
            "(2 entries missing, 0 extra; it lacks '.spec.replicas maximum=10')"
        )
        # Validation stops at the first bundle that fails.
        assert f"{LBC}: applied" not in out

    def test_an_apply_step_that_applies_nothing_fails(
        self,
        installer: Any,
        kubeconfig: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(installer, "_apply_chart_crds", lambda *_args: [])
        assert _run(installer, "--kubeconfig", kubeconfig, KPS) == 1
        assert (
            f"::error::{KPS}: installer CRD step failed: the installer's CRD step applied nothing"
            in capsys.readouterr().out
        )

    def test_the_handler_logs_its_kubectl_calls(
        self,
        installer: Any,
        kubeconfig: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cluster = FakeCluster(installer)
        cluster.install(monkeypatch)
        configured: list[dict[str, Any]] = []
        monkeypatch.setattr(script.logging, "basicConfig", lambda **kw: configured.append(kw))
        assert _run(installer, "--kubeconfig", kubeconfig, TRAINER) == 0
        assert configured == [{"level": logging.INFO, "format": "%(levelname)s %(message)s"}]


class TestRetries:
    """Only a connection-level download failure retries the chart's step."""

    def test_a_dropped_download_is_retried(
        self,
        installer: Any,
        kubeconfig: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cluster = FakeCluster(installer)
        cluster.download_failures = 1
        cluster.install(monkeypatch)
        sleeps: list[float] = []
        assert _run(installer, "--kubeconfig", kubeconfig, TRAINER, sleeps=sleeps) == 0
        assert sleeps == [script.RETRY_DELAY_SECONDS]
        out = capsys.readouterr().out
        assert (
            f"::warning::{TRAINER}: a CRD bundle download failed (attempt 1/3), retrying in 10s"
            in out
        )
        assert f"{TRAINER}: applied 1 pinned CRD bundle(s)" in out

    def test_running_out_of_attempts_fails(
        self,
        installer: Any,
        kubeconfig: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cluster = FakeCluster(installer)
        cluster.download_failures = 5
        cluster.install(monkeypatch)
        sleeps: list[float] = []
        argv = ("--kubeconfig", kubeconfig, "--attempts", "2", KUBERAY)
        assert _run(installer, *argv, sleeps=sleeps) == 1
        assert sleeps == [script.RETRY_DELAY_SECONDS]
        assert cluster.calls == []
        assert (
            f"::error::{KUBERAY}: installer CRD step failed: "
            "a CRD bundle download failed 2 time(s)" in capsys.readouterr().out
        )

    def test_a_kubectl_failure_is_not_retried(
        self,
        installer: Any,
        kubeconfig: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cluster = FakeCluster(installer)
        cluster.install(monkeypatch)
        monkeypatch.setattr(
            installer, "run_kubectl", lambda *_args, **_kw: (1, "", "the server is unreachable")
        )
        sleeps: list[float] = []
        assert _run(installer, "--kubeconfig", kubeconfig, KPS, sleeps=sleeps) == 1
        assert sleeps == []
        first = installer.PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES[0].name
        assert (
            f"::error::{KPS}: installer CRD step failed: failed to apply {first}: "
            "the server is unreachable" in capsys.readouterr().out
        )


class TestUsage:
    """What the installer does not apply CRDs for is a usage error, before any kubectl call."""

    def test_a_missing_kubeconfig(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        def loader() -> Any:
            raise AssertionError("the handler is not imported")

        missing = tmp_path / "missing"
        assert script.main(["--kubeconfig", str(missing), KPS], loader=loader) == 2
        assert f"::error::kubeconfig {missing} does not exist" in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("chart", "message"),
        [
            ("no-such-chart", "no such chart in lambda/helm-installer/charts.yaml"),
            ("opencost", "the helm installer applies no CRDs for this chart"),
        ],
    )
    def test_a_chart_without_installer_crds(
        self,
        chart: str,
        message: str,
        installer: Any,
        kubeconfig: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cluster = FakeCluster(installer)
        cluster.install(monkeypatch)
        # The usage check covers every chart named before anything is applied.
        assert _run(installer, "--kubeconfig", kubeconfig, KPS, chart) == 2
        assert f"::error::{chart}: {message}" in capsys.readouterr().out
        assert cluster.calls == []

    def test_trainer_without_its_jobset_subchart(
        self,
        installer: Any,
        kubeconfig: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        charts = _charts()
        charts[TRAINER]["values"]["jobset"]["install"] = False
        monkeypatch.setattr(installer, "load_charts_config", lambda: {"charts": charts})
        assert _run(installer, "--kubeconfig", kubeconfig, TRAINER) == 2
        assert (
            f"::error::{TRAINER}: the helm installer applies no CRDs for this chart"
            in capsys.readouterr().out
        )

    def test_a_chart_helm_installs_crds_for(
        self,
        installer: Any,
        kubeconfig: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        charts = _charts()
        del charts[KUBERAY]["skip_crds"]
        monkeypatch.setattr(installer, "load_charts_config", lambda: {"charts": charts})
        assert _run(installer, "--kubeconfig", kubeconfig, KUBERAY) == 2
        assert (
            f"::error::{KUBERAY}: charts.yaml does not set skip_crds: true"
            in capsys.readouterr().out
        )

    @pytest.mark.parametrize("option", ["--timeout-seconds", "--attempts"])
    def test_counts_must_be_positive(self, option: str, kubeconfig: str) -> None:
        with pytest.raises(SystemExit) as raised:
            script.main(["--kubeconfig", kubeconfig, option, "0", KPS])
        assert raised.value.code == 2

    def test_run_as_a_script(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            sys, "argv", [str(_SCRIPT), "--kubeconfig", str(tmp_path / "missing"), KPS]
        )
        with pytest.raises(SystemExit) as raised:
            runpy.run_path(str(_SCRIPT), run_name="__main__")
        assert raised.value.code == 2


class TestLoadInstaller:
    """The handler import leaves sys.path and the root logger as it found them."""

    def test_the_real_handler(self) -> None:
        root = logging.getLogger()
        before_path = list(sys.path)
        before_level = root.level
        root.setLevel(logging.ERROR)
        try:
            module = script.load_installer()
            assert root.level == logging.ERROR
            assert sys.path == before_path
        finally:
            root.setLevel(before_level)
        assert module.CHART_CRDS_DIRECTORY_BUNDLES.keys() == {LBC, KPS, TRAINER, KUBERAY}

    def test_a_failing_import_still_restores_them(self, tmp_path: Path) -> None:
        handler = tmp_path / "handler.py"
        handler.write_text(
            "import logging\nlogging.getLogger().setLevel(logging.DEBUG)\n"
            "raise ImportError('boom')\n",
            encoding="utf-8",
        )
        root = logging.getLogger()
        before_path = list(sys.path)
        before_level = root.level
        with pytest.raises(ImportError, match="boom"):
            script.load_installer(handler)
        assert sys.path == before_path
        assert root.level == before_level

    def test_a_path_python_cannot_load(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError, match="cannot load"):
            script.load_installer(tmp_path / "handler.txt")


# ---------------------------------------------------------------------------
# The workflow contract
# ---------------------------------------------------------------------------

_HELM_MUTATION = re.compile(r"^\s*(?:if !\s+)?helm (?:install|upgrade)\s+(\S+)")


def _commands(run: str) -> list[str]:
    """The run block's lines, with backslash continuations joined."""
    return run.replace("\\\n", " ").splitlines()


def _script_charts(command: str) -> list[str]:
    """The charts an ``apply_installer_crds.py`` command names (none for other commands)."""
    if ".github/scripts/apply_installer_crds.py" not in command:
        return []
    assert KUBECONFIG_ARG in command, command
    words = shlex.split(command.split("apply_installer_crds.py", 1)[1])
    charts = []
    skip = False
    for word in words:
        if skip:
            skip = False
        elif word.startswith("--"):
            skip = "=" not in word
        else:
            charts.append(word)
    return charts


def _kind_jobs() -> dict[str, Any]:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    return {name: job for name, job in jobs.items() if name.startswith("integration-kind-")}


class TestWorkflowContract:
    """The kind jobs install the skip_crds charts the way the installer does."""

    def test_every_installer_owned_chart_is_applied_in_a_kind_job(self, installer: Any) -> None:
        applied: dict[str, set[str]] = {}
        for job_name, job in _kind_jobs().items():
            for step in job["steps"]:
                for command in _commands(str(step.get("run", ""))):
                    for chart in _script_charts(command):
                        applied.setdefault(chart, set()).add(job_name)
        assert applied.keys() == installer.CHART_CRDS_DIRECTORY_BUNDLES.keys()
        assert applied == {
            LBC: {"integration-kind-platform-addons"},
            KPS: {"integration-kind-cost-pipeline"},
            TRAINER: {"integration-kind-examples-smoke"},
            KUBERAY: {"integration-kind-platform-addons"},
        }

    def test_skip_crds_charts_install_with_skip_crds_after_the_script(self) -> None:
        skip_crds = {name for name, entry in _charts().items() if entry.get("skip_crds")}
        assert skip_crds == {LBC, KPS, TRAINER, KUBERAY}
        mutated: list[str] = []
        for job_name, job in _kind_jobs().items():
            applied: set[str] = set()
            for step in job["steps"]:
                for command in _commands(str(step.get("run", ""))):
                    applied.update(_script_charts(command))
                    match = _HELM_MUTATION.match(command)
                    if match is None or match.group(1) not in skip_crds:
                        continue
                    release = match.group(1)
                    where = f"{job_name}: {step.get('name')}"
                    assert "--skip-crds" in command.split(), where
                    assert release in applied, f"{where} runs Helm before the CRD step"
                    mutated.append(f"{job_name}:{release}")
        assert sorted(mutated) == [
            "integration-kind-cost-pipeline:kube-prometheus-stack",
            "integration-kind-examples-smoke:kubeflow-trainer",
            "integration-kind-examples-smoke:kubeflow-trainer",
        ]

    def test_the_upgrade_reapplies_the_crds_first(self) -> None:
        steps = _kind_jobs()["integration-kind-examples-smoke"]["steps"]
        (upgrade,) = [
            step
            for step in steps
            if step.get("name") == "Re-run the trainer install as an upgrade (idempotency contract)"
        ]
        commands = _commands(upgrade["run"])
        script_index = next(i for i, line in enumerate(commands) if _script_charts(line))
        helm_index = next(i for i, line in enumerate(commands) if _HELM_MUTATION.match(line))
        assert script_index < helm_index
