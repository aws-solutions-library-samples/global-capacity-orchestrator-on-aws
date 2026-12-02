"""Tests for the CRD files the helm installer image carries and the installer reads.

The image build runs ``bake_crd_bundles``, which downloads every bundle of
``ALL_PINNED_CRD_BUNDLES``, retries a failed download a bounded number of
times, runs the installer's checks on the bytes and writes each file into
the directory the image names in ``GCO_CRD_BUNDLE_DIR``. With the variable
set, ``_verified_crd_bundle`` reads the files from there, checks them again
and fails when one is missing instead of downloading it; unset, it downloads
as before. These tests mock every download; none reaches the network.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from tests._lambda_imports import load_lambda_module

helm_handler = load_lambda_module("helm-installer")

DOCKERFILE = Path(__file__).resolve().parents[1] / "lambda" / "helm-installer" / "Dockerfile"
ENV = helm_handler.CRD_BUNDLE_DIRECTORY_ENV


def _crd(name: str) -> dict:
    return {
        "apiVersion": "apiextensions.k8s.io/v1",
        "kind": "CustomResourceDefinition",
        "metadata": {"name": name, "annotations": {"example.test/version": "v1"}},
    }


def _bundle(name: str, body: bytes, **overrides):
    fields = {
        "name": name,
        "url": f"https://example.test/{name}.yaml",
        "size": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
        "object_count": 1,
        "crd_count": 1,
        "version_annotation": ("example.test/version", "v1"),
    }
    fields.update(overrides)
    return helm_handler._PinnedManifestBundle(**fields)


def _pinned(name: str):
    body = yaml.safe_dump(_crd(f"{name}.example.test")).encode("utf-8")
    return _bundle(name, body), body


def _no_network():
    """A ``PoolManager`` stand-in that fails the test on any request."""
    return patch.object(
        helm_handler.urllib3,
        "PoolManager",
        side_effect=AssertionError("the installer must not reach the network"),
    )


class TestAllPinnedCrdBundles:
    """The one pin list the image build bakes."""

    @staticmethod
    def _pin_tuples() -> dict[str, tuple]:
        return {
            name: value
            for name, value in vars(helm_handler).items()
            if re.fullmatch(r"PINNED_[A-Z_]+_CRD_BUNDLES", name)
        }

    def test_it_holds_every_pinned_tuple_and_nothing_else(self):
        tuples = self._pin_tuples()
        # Discovery must find at least the five pin tuples there are today.
        assert set(tuples) >= {
            "PINNED_GATEWAY_CRD_BUNDLES",
            "PINNED_LBC_CRD_BUNDLES",
            "PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES",
            "PINNED_JOBSET_CRD_BUNDLES",
            "PINNED_KUBERAY_CRD_BUNDLES",
        }
        every = helm_handler.ALL_PINNED_CRD_BUNDLES
        for name, bundles in tuples.items():
            assert bundles, name
            assert all(bundle in every for bundle in bundles), name
        assert sorted(every, key=lambda b: b.name) == sorted(
            (bundle for bundles in tuples.values() for bundle in bundles),
            key=lambda b: b.name,
        )
        # The chart crds/ stand-ins are pins too, so they are baked.
        for bundles in helm_handler.CHART_CRDS_DIRECTORY_BUNDLES.values():
            assert all(bundle in every for bundle in bundles)

    def test_no_bundle_name_or_url_appears_twice(self):
        every = helm_handler.ALL_PINNED_CRD_BUNDLES
        assert len(every) == 18
        assert len({bundle.name for bundle in every}) == len(every)
        assert len({bundle.url for bundle in every}) == len(every)

    def test_every_name_is_a_safe_file_name(self):
        for bundle in helm_handler.ALL_PINNED_CRD_BUNDLES:
            assert re.fullmatch(r"[a-z0-9][a-z0-9.-]*", bundle.name), bundle.name


class TestReadFromTheImage:
    """``_verified_crd_bundle`` with ``GCO_CRD_BUNDLE_DIR`` set."""

    def test_it_reads_the_baked_file_without_the_network(self, tmp_path, monkeypatch):
        bundle, body = _pinned("baked-bundle")
        (tmp_path / "baked-bundle.yaml").write_bytes(body)
        monkeypatch.setenv(ENV, str(tmp_path))

        with _no_network(), helm_handler._verified_crd_bundle(bundle) as (path, resources):
            manifest_path = Path(path)
            assert manifest_path.parent != tmp_path
            assert manifest_path.read_bytes() == body
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
            assert resources == [_crd("baked-bundle.example.test")]

        assert not manifest_path.exists()
        assert (tmp_path / "baked-bundle.yaml").read_bytes() == body

    def test_a_missing_file_fails_and_never_downloads(self, tmp_path, monkeypatch):
        bundle, _body = _pinned("absent-bundle")
        monkeypatch.setenv(ENV, str(tmp_path))

        with (
            _no_network(),
            pytest.raises(RuntimeError) as raised,
            helm_handler._verified_crd_bundle(bundle),
        ):
            pytest.fail("a missing bundle must not be yielded")

        message = str(raised.value)
        assert message.startswith("absent-bundle cannot be read from the installer image")
        assert str(tmp_path / "absent-bundle.yaml") in message
        assert f"{ENV}={tmp_path}" in message
        assert "does not download it" in message
        assert "rebuild the image" in message
        assert isinstance(raised.value.__cause__, FileNotFoundError)

    @pytest.mark.parametrize(
        ("content", "message"),
        [
            (lambda body: body + b"\n", "size mismatch"),
            (lambda body: body.replace(b"v1", b"v2"), "SHA-256 mismatch"),
        ],
        ids=["size", "digest"],
    )
    def test_a_baked_file_is_still_verified(self, tmp_path, monkeypatch, content, message):
        bundle, body = _pinned("tampered-bundle")
        (tmp_path / "tampered-bundle.yaml").write_bytes(content(body))
        monkeypatch.setenv(ENV, str(tmp_path))

        with (
            _no_network(),
            pytest.raises(RuntimeError, match=message),
            helm_handler._verified_crd_bundle(bundle),
        ):
            pytest.fail("a file that is not the pin must not be yielded")

    def test_a_baked_file_is_held_to_the_inventory_and_marker(self, tmp_path, monkeypatch):
        crd = _crd("marker.example.test")
        crd["metadata"]["annotations"]["example.test/version"] = "v0"
        body = yaml.safe_dump(crd).encode("utf-8")
        bundle = _bundle("marker-bundle", body)
        (tmp_path / "marker-bundle.yaml").write_bytes(body)
        monkeypatch.setenv(ENV, str(tmp_path))

        with (
            _no_network(),
            pytest.raises(RuntimeError, match=r"example.test/version='v0', expected 'v1'"),
            helm_handler._verified_crd_bundle(bundle),
        ):
            pytest.fail("a file without the pinned marker must not be yielded")

    @pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
    def test_without_the_directory_it_downloads(self, monkeypatch, value):
        bundle, body = _pinned("downloaded-bundle")
        if value is None:
            monkeypatch.delenv(ENV, raising=False)
        else:
            monkeypatch.setenv(ENV, value)
        response = MagicMock(status=200, data=body)
        pool = MagicMock()
        pool.request.return_value = response

        with (
            patch.object(helm_handler.urllib3, "PoolManager", return_value=pool),
            helm_handler._verified_crd_bundle(bundle) as (path, _resources),
        ):
            assert Path(path).read_bytes() == body

        assert pool.request.call_args.args == ("GET", bundle.url)


class TestBakeCrdBundles:
    """``bake_crd_bundles``, the image build's step."""

    @pytest.fixture
    def pins(self):
        pins = [_pinned("first-bundle"), _pinned("second-bundle")]
        with patch.object(
            helm_handler, "ALL_PINNED_CRD_BUNDLES", tuple(bundle for bundle, _ in pins)
        ):
            yield pins

    @staticmethod
    def _downloads(pins, *failures):
        """``_download_crd_bundle`` that raises ``failures`` in turn, then serves each pin."""
        bodies = {bundle.name: body for bundle, body in pins}
        pending = list(failures)

        def download(bundle):
            if pending:
                raise pending.pop(0)
            return bodies[bundle.name]

        return MagicMock(side_effect=download)

    def test_it_writes_every_pin_readable_by_any_user(self, tmp_path, pins, caplog):
        target = tmp_path / "opt" / "gco-crds"
        download = self._downloads(pins)
        with (
            patch.object(helm_handler, "_download_crd_bundle", download),
            patch.object(helm_handler.time, "sleep") as sleep,
            caplog.at_level(logging.INFO),
        ):
            written = helm_handler.bake_crd_bundles(str(target))

        assert written == [target / "first-bundle.yaml", target / "second-bundle.yaml"]
        assert stat.S_IMODE(target.stat().st_mode) == 0o755
        for (bundle, body), path in zip(pins, written, strict=True):
            assert path.read_bytes() == body
            assert stat.S_IMODE(path.stat().st_mode) == 0o644
            assert f"Baked {path}: {len(body)} bytes, SHA-256 {bundle.sha256}" in caplog.text
        assert [call.args[0].name for call in download.call_args_list] == [
            "first-bundle",
            "second-bundle",
        ]
        sleep.assert_not_called()

    def test_the_run_time_read_finds_what_the_bake_wrote(self, tmp_path, pins, monkeypatch):
        with patch.object(helm_handler, "_download_crd_bundle", self._downloads(pins)):
            helm_handler.bake_crd_bundles(str(tmp_path))
        monkeypatch.setenv(ENV, str(tmp_path))

        with _no_network():
            for bundle, body in pins:
                with helm_handler._verified_crd_bundle(bundle) as (path, _resources):
                    assert Path(path).read_bytes() == body

    def test_a_failed_download_is_retried_with_a_doubling_delay(self, tmp_path, pins, caplog):
        failures = (
            helm_handler._CrdBundleDownloadError(
                "first-bundle download returned HTTP 618, expected 200"
            ),
            helm_handler.urllib3.exceptions.ProtocolError("Connection reset by peer"),
            helm_handler.urllib3.exceptions.MaxRetryError(None, "https://example.test", "TLS"),
        )
        download = self._downloads(pins, *failures)
        with (
            patch.object(helm_handler, "_download_crd_bundle", download),
            patch.object(helm_handler.time, "sleep") as sleep,
            caplog.at_level(logging.WARNING),
        ):
            written = helm_handler.bake_crd_bundles(str(tmp_path))

        assert [path.name for path in written] == ["first-bundle.yaml", "second-bundle.yaml"]
        assert [call.args for call in sleep.call_args_list] == [(5.0,), (10.0,), (20.0,)]
        assert download.call_count == 5
        assert (
            "first-bundle download attempt 1 of 4 failed (first-bundle download returned "
            "HTTP 618, expected 200); retrying in 5s"
        ) in caplog.text
        assert "attempt 3 of 4 failed" in caplog.text
        assert "retrying in 20s" in caplog.text

    def test_the_attempts_are_bounded(self, tmp_path, pins):
        failure = helm_handler._CrdBundleDownloadError("HTTP 503")
        download = self._downloads(pins, *([failure] * helm_handler.CRD_BUNDLE_BAKE_ATTEMPTS))
        with (
            patch.object(helm_handler, "_download_crd_bundle", download),
            patch.object(helm_handler.time, "sleep") as sleep,
            pytest.raises(helm_handler._CrdBundleDownloadError, match="HTTP 503"),
        ):
            helm_handler.bake_crd_bundles(str(tmp_path))

        assert download.call_count == helm_handler.CRD_BUNDLE_BAKE_ATTEMPTS == 4
        assert sleep.call_count == 3
        assert list(tmp_path.iterdir()) == []

    def test_a_file_that_fails_its_checks_is_not_retried_or_written(self, tmp_path, pins):
        bundle, body = pins[0]
        download = MagicMock(return_value=body.replace(b"v1", b"v2"))
        with (
            patch.object(helm_handler, "_download_crd_bundle", download),
            patch.object(helm_handler.time, "sleep") as sleep,
            pytest.raises(RuntimeError, match="first-bundle SHA-256 mismatch"),
        ):
            helm_handler.bake_crd_bundles(str(tmp_path))

        download.assert_called_once_with(bundle)
        sleep.assert_not_called()
        assert list(tmp_path.iterdir()) == []

    def test_an_error_that_is_not_a_failed_download_is_not_retried(self, tmp_path, pins):
        download = MagicMock(side_effect=RuntimeError("download returned a non-byte body"))
        with (
            patch.object(helm_handler, "_download_crd_bundle", download),
            patch.object(helm_handler.time, "sleep") as sleep,
            pytest.raises(RuntimeError, match="non-byte body"),
        ):
            helm_handler.bake_crd_bundles(str(tmp_path))

        download.assert_called_once()
        sleep.assert_not_called()

    def test_a_non_200_status_is_a_failed_download(self):
        bundle, _body = _pinned("status-bundle")
        response = MagicMock(status=618, data=b"jwt:expired")
        pool = MagicMock()
        pool.request.return_value = response
        with (
            patch.object(helm_handler.urllib3, "PoolManager", return_value=pool),
            pytest.raises(helm_handler._CrdBundleDownloadError, match="HTTP 618, expected 200"),
        ):
            helm_handler._download_crd_bundle(bundle)
        # Callers that handle a RuntimeError see no change.
        assert issubclass(helm_handler._CrdBundleDownloadError, RuntimeError)
        response.release_conn.assert_called_once_with()


class TestDockerfileBakesTheBundles:
    """The image build bakes into the directory the image names, after the handler lands."""

    def test_the_build_bakes_into_the_directory_the_image_names(self):
        lines = DOCKERFILE.read_text(encoding="utf-8").splitlines()
        env = [index for index, line in enumerate(lines) if line.startswith(f"ENV {ENV}=")]
        assert len(env) == 1
        directory = lines[env[0]].split("=", 1)[1]
        assert directory == "/opt/gco-crds"
        bake = [index for index, line in enumerate(lines) if "bake_crd_bundles" in line]
        bake_runs = [index for index in bake if lines[index].startswith("RUN ")]
        assert len(bake_runs) == 1
        run = lines[bake_runs[0]]
        assert "import handler" in run
        assert f'handler.bake_crd_bundles(os.environ["{ENV}"])' in run
        # The bake imports the copied handler, and runs as root before the
        # image drops to its runtime user, so the files are root-owned.
        assert lines.index("COPY handler.py .") < env[0] < bake_runs[0]
        assert lines.index("COPY eks_bearer_token.py .") < bake_runs[0]
        assert bake_runs[0] < lines.index("USER 1000:1000")
