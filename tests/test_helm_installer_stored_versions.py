"""`lambda/helm-installer/handler.py` — the stored-version migration that runs
before an upgrade of a chart with ``stored_version_migration`` in charts.yaml
(Kueue: 0.21.0 removed ``v1beta1`` from its CRDs, and the API server rejects
the CRD update while ``status.storedVersions`` still lists it).

Covers the needed/not-needed decision per CRD, the rewrite of every object at
the storage version in per-namespace batches, the ``storedVersions`` update
that follows only a complete rewrite, re-runs after a partial failure against
a stateful fake cluster, the time budget, and the failure messages
``install_chart`` reports without attempting the upgrade. ``run_kubectl`` is
replaced by the fake; nothing runs kubectl or helm.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from tests._lambda_imports import load_lambda_module

helm_handler = load_lambda_module("helm-installer")

CHARTS_YAML = Path(__file__).resolve().parents[1] / "lambda" / "helm-installer" / "charts.yaml"
RULE = {"api_group": "kueue.x-k8s.io", "served_versions": ["v1beta2"]}


def _config(**overrides):
    config = {
        "repo_name": "kueue-oci",
        "repo_url": "oci://registry.k8s.io/kueue/charts",
        "chart": "kueue",
        "version": "0.21.0",
        "namespace": "kueue-system",
        "use_oci": True,
        "stored_version_migration": dict(RULE),
    }
    config.update(overrides)
    return config


class FakeCluster:
    """Answers the migration's kubectl calls from an in-memory CRD/object set.

    ``crds`` maps a CRD name to ``(scope, storage version, storedVersions)``;
    ``objects`` maps a CRD name to its ``(namespace, name)`` objects, each
    recorded in ``stored_at`` at the version it is stored at (the CRD's first
    stored version). A patch through the storage version moves an object to
    it, as the API server's write does; names in ``failing`` are rejected.
    """

    def __init__(self, crds, objects=None, failing=()):
        self.crds = {
            name: [scope, storage, list(stored)] for name, (scope, storage, stored) in crds.items()
        }
        self.objects = {
            name: list(items) for name, items in (objects or {}).items() if name in self.crds
        }
        self.stored_at = {
            (crd, ns, obj): self.crds[crd][2][0]
            for crd, items in self.objects.items()
            for ns, obj in items
        }
        self.failing = set(failing)
        self.calls: list[list[str]] = []

    def __call__(self, args, kubeconfig, command_timeout_seconds=None, log_output=True):
        assert kubeconfig == "/tmp/kube"
        assert (
            command_timeout_seconds == helm_handler.STORED_VERSION_MIGRATION_COMMAND_TIMEOUT_SECONDS
        )
        assert log_output is False
        self.calls.append(list(args))
        if args[:2] == ["get", "customresourcedefinitions"]:
            assert args[2:4] == ["-o", args[3]] and '@.spec.group=="kueue.x-k8s.io"' in args[3]
            lines = [
                f"{name}\t{scope}\t{storage}\t{json.dumps(stored, separators=(',', ':'))}"
                for name, (scope, storage, stored) in self.crds.items()
            ]
            return 0, "".join(f"{line}\n" for line in lines), ""
        if args[:2] == ["patch", "customresourcedefinition"]:
            body = json.loads(args[args.index("-p") + 1])
            assert "--subresource=status" in args
            self.crds[args[2]][2] = body["status"]["storedVersions"]
            return 0, f"customresourcedefinition.apiextensions.k8s.io/{args[2]} patched", ""
        plural, version, group = args[1].split(".", 2)
        crd = f"{plural}.{group}"
        assert version == self.crds[crd][1]
        if args[0] == "get":
            assert ("--all-namespaces" in args) == (self.crds[crd][0] == "Namespaced")
            rows = "".join(f"{ns}\t{obj}\n" for ns, obj in self.objects.get(crd, []))
            return 0, rows, ""
        assert args[0] == "patch"
        assert json.loads(args[args.index("-p") + 1]) == {"apiVersion": f"{group}/{version}"}
        namespace = args[args.index("-n") + 1] if "-n" in args else ""
        names = args[2 : args.index("-n") if "-n" in args else args.index("--type=merge")]
        errors = []
        for name in names:
            if name in self.failing:
                errors.append(
                    f'Error from server (InternalError): {plural} "{name}": conversion webhook failed'
                )
            elif (namespace, name) not in self.objects.get(crd, []):
                errors.append(f'Error from server (NotFound): {crd} "{name}" not found')
            else:
                self.stored_at[(crd, namespace, name)] = version
        return (1 if errors else 0), "", "".join(f"{e}\n" for e in errors)


V1BETA1_STORED = {
    "clusterqueues.kueue.x-k8s.io": ("Cluster", "v1beta2", ["v1beta1", "v1beta2"]),
    "workloads.kueue.x-k8s.io": ("Namespaced", "v1beta2", ["v1beta1", "v1beta2"]),
    "resourceflavors.kueue.x-k8s.io": ("Cluster", "v1beta2", ["v1beta2"]),
}
OBJECTS = {
    "clusterqueues.kueue.x-k8s.io": [("", "gco-cluster-queue")],
    "workloads.kueue.x-k8s.io": [("gco-jobs", "job-a"), ("gco-jobs", "job-b"), ("team-x", "job-c")],
    "resourceflavors.kueue.x-k8s.io": [("", "gco-default-flavor")],
}


def _migrate(cluster, config=None):
    with patch.object(helm_handler, "run_kubectl", side_effect=cluster):
        return helm_handler._migrate_stored_versions("kueue", config or _config(), "/tmp/kube")


class TestChartsYamlRule:
    def test_kueue_declares_the_migration_for_its_pinned_version(self):
        kueue = yaml.safe_load(CHARTS_YAML.read_text(encoding="utf-8"))["charts"]["kueue"]
        assert kueue["version"] == "0.21.0"
        assert kueue["stored_version_migration"] == RULE


class TestNeededOrNot:
    def test_chart_without_the_rule_runs_nothing(self):
        cluster = FakeCluster({})
        assert _migrate(cluster, _config(stored_version_migration=None)) is None
        assert cluster.calls == []

    def test_first_install_is_one_list_call(self):
        cluster = FakeCluster({})
        assert _migrate(cluster) is None
        assert len(cluster.calls) == 1

    def test_crds_storing_only_served_versions_are_left_alone(self):
        cluster = FakeCluster(
            {"workloads.kueue.x-k8s.io": ("Namespaced", "v1beta2", ["v1beta2"])}, OBJECTS
        )
        assert _migrate(cluster) is None
        assert len(cluster.calls) == 1

    def test_storage_version_the_new_chart_does_not_serve_fails_before_writing(self):
        cluster = FakeCluster({"workloads.kueue.x-k8s.io": ("Namespaced", "v1beta1", ["v1beta1"])})
        message = _migrate(cluster)
        assert "workloads.kueue.x-k8s.io stores v1beta1" in message
        assert "upgrade through a release that stores a served version first" in message
        assert len(cluster.calls) == 1

    def test_missing_storage_version_is_named(self):
        cluster = FakeCluster({"workloads.kueue.x-k8s.io": ("Namespaced", "", ["v1beta1"])})
        assert "stores no version" in _migrate(cluster)

    @pytest.mark.parametrize("stored", ["not-json", '{"v1beta1":1}', "[1]"])
    def test_unreadable_stored_versions_fail_closed(self, stored):
        line = f"workloads.kueue.x-k8s.io\tNamespaced\tv1beta2\t{stored}\n"
        with patch.object(helm_handler, "run_kubectl", return_value=(0, line, "")):
            message = helm_handler._migrate_stored_versions("kueue", _config(), "/tmp/kube")
        assert message == (
            "kueue stored-version check failed: CRD workloads.kueue.x-k8s.io has unreadable "
            f"status.storedVersions {stored!r}"
        )

    def test_blank_lines_and_empty_stored_versions_need_nothing(self):
        output = "\n  \nworkloads.kueue.x-k8s.io\tNamespaced\tv1beta2\t\n"
        with patch.object(helm_handler, "run_kubectl", return_value=(0, output, "")) as kubectl:
            assert helm_handler._migrate_stored_versions("kueue", _config(), "/tmp/kube") is None
        assert kubectl.call_count == 1

    def test_crd_list_failure_blocks_the_upgrade(self):
        with patch.object(helm_handler, "run_kubectl", return_value=(1, "", "forbidden")):
            message = helm_handler._migrate_stored_versions("kueue", _config(), "/tmp/kube")
        assert (
            message
            == "kueue stored-version check failed: could not read the kueue.x-k8s.io CRDs: forbidden"
        )


class TestMigration:
    def test_rewrites_every_object_then_trims_stored_versions(self, caplog):
        cluster = FakeCluster(V1BETA1_STORED, OBJECTS)
        with caplog.at_level("INFO"):
            assert _migrate(cluster) is None
        assert cluster.crds["clusterqueues.kueue.x-k8s.io"][2] == ["v1beta2"]
        assert cluster.crds["workloads.kueue.x-k8s.io"][2] == ["v1beta2"]
        assert set(cluster.stored_at.values()) == {"v1beta2"}
        patches = [
            call
            for call in cluster.calls
            if call[0] == "patch" and call[1] != "customresourcedefinition"
        ]
        # One call per namespace; a cluster-scoped kind gets no -n.
        assert patches == [
            [
                "patch",
                "clusterqueues.v1beta2.kueue.x-k8s.io",
                "gco-cluster-queue",
                "--type=merge",
                "-p",
                '{"apiVersion": "kueue.x-k8s.io/v1beta2"}',
                "-o",
                "name",
            ],
            [
                "patch",
                "workloads.v1beta2.kueue.x-k8s.io",
                "job-a",
                "job-b",
                "-n",
                "gco-jobs",
                "--type=merge",
                "-p",
                '{"apiVersion": "kueue.x-k8s.io/v1beta2"}',
                "-o",
                "name",
            ],
            [
                "patch",
                "workloads.v1beta2.kueue.x-k8s.io",
                "job-c",
                "-n",
                "team-x",
                "--type=merge",
                "-p",
                '{"apiVersion": "kueue.x-k8s.io/v1beta2"}',
                "-o",
                "name",
            ],
        ]
        # resourceflavors stores only v1beta2: never listed or patched.
        assert not any("resourceflavors" in arg for call in cluster.calls[1:] for arg in call)
        assert (
            "lists v1beta1 in status.storedVersions, which kueue 0.21.0 no longer serves"
            in caplog.text
        )
        assert "Rewriting 3 workloads.kueue.x-k8s.io object(s) at v1beta2" in caplog.text
        # A re-run finds nothing to do.
        cluster.calls.clear()
        assert _migrate(cluster) is None
        assert len(cluster.calls) == 1

    def test_batches_split_a_namespace(self):
        objects = {"workloads.kueue.x-k8s.io": [("gco-jobs", f"job-{i}") for i in range(5)]}
        cluster = FakeCluster(
            {"workloads.kueue.x-k8s.io": V1BETA1_STORED["workloads.kueue.x-k8s.io"]}, objects
        )
        with patch.object(helm_handler, "STORED_VERSION_MIGRATION_BATCH_SIZE", 2):
            assert _migrate(cluster) is None
        batches = [
            call[2 : call.index("-n")]
            for call in cluster.calls
            if call[0] == "patch" and "-n" in call
        ]
        assert batches == [["job-0", "job-1"], ["job-2", "job-3"], ["job-4"]]

    def test_object_deleted_since_the_list_is_gone_not_failed(self):
        cluster = FakeCluster(
            {"workloads.kueue.x-k8s.io": V1BETA1_STORED["workloads.kueue.x-k8s.io"]}, OBJECTS
        )
        listing = "gco-jobs\tjob-a\ngco-jobs\tdeleted-meanwhile\n\nmalformed-line\n"
        real = cluster.__call__

        def kubectl(args, *rest, **kwargs):
            if args[0] == "get" and args[1].startswith("workloads."):
                cluster.calls.append(list(args))
                return 0, listing, ""
            return real(args, *rest, **kwargs)

        with patch.object(helm_handler, "run_kubectl", side_effect=kubectl):
            assert helm_handler._migrate_stored_versions("kueue", _config(), "/tmp/kube") is None
        assert cluster.crds["workloads.kueue.x-k8s.io"][2] == ["v1beta2"]

    def test_partial_failure_keeps_stored_versions_and_a_rerun_finishes(self):
        cluster = FakeCluster(V1BETA1_STORED, OBJECTS, failing={"job-b"})
        message = _migrate(cluster)
        assert message.startswith(
            "kueue stored-version migration did not finish, so the upgrade was not attempted: "
            'workloads.kueue.x-k8s.io (Error from server (InternalError): workloads "job-b": '
            "conversion webhook failed)."
        )
        assert "fix or delete the objects named above and redeploy" in message
        assert "docs/UPGRADING.md" in message
        # The finished CRD stays finished; the failed one keeps v1beta1 listed.
        assert cluster.crds["clusterqueues.kueue.x-k8s.io"][2] == ["v1beta2"]
        assert cluster.crds["workloads.kueue.x-k8s.io"][2] == ["v1beta1", "v1beta2"]
        assert cluster.stored_at[("workloads.kueue.x-k8s.io", "gco-jobs", "job-b")] == "v1beta1"
        cluster.failing.clear()
        cluster.calls.clear()
        assert _migrate(cluster) is None
        assert cluster.crds["workloads.kueue.x-k8s.io"][2] == ["v1beta2"]
        assert set(cluster.stored_at.values()) == {"v1beta2"}
        assert not any("clusterqueues" in arg for call in cluster.calls[1:] for arg in call)

    def test_many_failures_are_summarized(self):
        objects = {"workloads.kueue.x-k8s.io": [("gco-jobs", f"job-{i}") for i in range(8)]}
        cluster = FakeCluster(
            {"workloads.kueue.x-k8s.io": V1BETA1_STORED["workloads.kueue.x-k8s.io"]},
            objects,
            failing={f"job-{i}" for i in range(8)},
        )
        message = _migrate(cluster)
        assert '"job-4": conversion webhook failed; 3 more)' in message
        assert '"job-5"' not in message

    def test_list_failure_is_reported_per_crd(self):
        def kubectl(args, *_args, **_kwargs):
            if args[:2] == ["get", "customresourcedefinitions"]:
                return (
                    0,
                    'workloads.kueue.x-k8s.io\tNamespaced\tv1beta2\t["v1beta1","v1beta2"]\n',
                    "",
                )
            return -1, "", "timeout: kubectl command exceeded 60s"

        with patch.object(helm_handler, "run_kubectl", side_effect=kubectl):
            message = helm_handler._migrate_stored_versions("kueue", _config(), "/tmp/kube")
        assert (
            "workloads.kueue.x-k8s.io (could not list workloads.v1beta2.kueue.x-k8s.io: "
            "timeout: kubectl command exceeded 60s)"
        ) in message

    @pytest.mark.parametrize(
        ("stderr", "namespace", "expected"),
        [
            ("", "gco-jobs", "patching 1 object(s) in gco-jobs exited 1"),
            ("Warning: deprecated\n", "", "patching 1 object(s) exited 1"),
            ("Warning: deprecated\nerror: unable to connect\n", "", "error: unable to connect"),
        ],
    )
    def test_patch_failures_without_object_errors_are_reported(self, stderr, namespace, expected):
        crd = helm_handler._StaleCrd(
            name="workloads.kueue.x-k8s.io",
            namespaced=bool(namespace),
            storage_version="v1beta2",
            stored_versions=("v1beta1", "v1beta2"),
        )
        responses = iter([(0, f"{namespace}\tjob-a\n", ""), (1, "", stderr)])
        with patch.object(helm_handler, "run_kubectl", side_effect=lambda *a, **k: next(responses)):
            failures = helm_handler._rewrite_custom_resources(crd, "/tmp/kube", float("inf"))
        assert failures == [expected]

    def test_budget_stops_the_rewrite_and_leaves_stored_versions(self):
        cluster = FakeCluster(
            {"workloads.kueue.x-k8s.io": V1BETA1_STORED["workloads.kueue.x-k8s.io"]}, OBJECTS
        )
        clock = iter([0.0, 0.0, 1000.0])
        with patch.object(helm_handler.time, "monotonic", side_effect=lambda: next(clock, 1000.0)):
            message = _migrate(cluster)
        assert "the 90 s budget ran out after 2 of 3 object(s)" in message
        assert cluster.crds["workloads.kueue.x-k8s.io"][2] == ["v1beta1", "v1beta2"]

    def test_stored_versions_update_failure_is_reported(self):
        cluster = FakeCluster(
            {"clusterqueues.kueue.x-k8s.io": V1BETA1_STORED["clusterqueues.kueue.x-k8s.io"]},
            OBJECTS,
        )
        real = cluster.__call__

        def kubectl(args, *rest, **kwargs):
            if args[:2] == ["patch", "customresourcedefinition"]:
                return 1, "", 'customresourcedefinitions.apiextensions.k8s.io "x" is forbidden'
            return real(args, *rest, **kwargs)

        with patch.object(helm_handler, "run_kubectl", side_effect=kubectl):
            message = helm_handler._migrate_stored_versions("kueue", _config(), "/tmp/kube")
        assert "clusterqueues.kueue.x-k8s.io (could not update status.storedVersions: " in message
        assert cluster.crds["clusterqueues.kueue.x-k8s.io"][2] == ["v1beta1", "v1beta2"]


class TestInstallChartRunsTheMigrationFirst:
    def test_failed_migration_skips_the_upgrade(self):
        with (
            patch.object(
                helm_handler, "_migrate_stored_versions", return_value="kueue migration failed"
            ),
            patch.object(helm_handler, "run_helm") as run_helm,
            patch.object(helm_handler, "_clear_stuck_release") as clear,
        ):
            ok, message = helm_handler.install_chart("kueue", _config(), "/tmp/kube")
        assert (ok, message) == (False, "kueue migration failed")
        run_helm.assert_not_called()
        clear.assert_not_called()

    def test_migration_runs_before_the_upgrade(self):
        order: list[str] = []
        with (
            patch.object(
                helm_handler,
                "_migrate_stored_versions",
                side_effect=lambda *a: order.append("migrate"),
            ) as migrate,
            patch.object(helm_handler, "_clear_stuck_release"),
            patch.object(
                helm_handler,
                "run_helm",
                side_effect=lambda args, *a, **k: (order.append(args[0]), (0, "", ""))[1],
            ),
        ):
            ok, _ = helm_handler.install_chart("kueue", _config(), "/tmp/kube")
        assert ok is True
        assert order == ["migrate", "upgrade"]
        migrate.assert_called_once_with("kueue", _config(), "/tmp/kube")
