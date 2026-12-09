"""Hermetic unit tests for the distroless image build scripts under
`service_images/` (loaded by file path — they are deliberately not a package).
Covers `runtime_smoke.py` end to end via doctored manifests: usage errors, the
all-green path, missing stdlib extensions and entry modules, wrong runtime
user, the empty-manifest hard failure (a gutted manifest must never pass
vacuously), failure aggregation, and monkeypatched zero-CA / broken-trust-store
/ missing-tzdata reporting. Covers `build_scratch_rootfs.py`'s pure path
canonicalization (merged-/usr aliasing, rootfs staging), the stdlib import
probe (importable/broken split against a fake `lib-dynload` tree,
critical-floor enforcement, empty-enumeration abort, and that every floor
anchor is a real importable extension), manifest content/placement, and the
`ldd`/`dpkg -S` output parsers faked at the `subprocess.run` seam (per-seed
attribution, builder-broken `_tkinter`-style skips whose resolvable libraries
must not ride along, unresolved-dependency aborts, diversion-line and
`/usr/local` tolerance). Per-Dockerfile drift guards assert each smoke `RUN`'s
entry module matches its `CMD` and resolves to a real `gco/services` module,
and that both build scripts are COPY'd together. `runtime_smoke.py --tracing`:
the deferred imports it derives from `gco/services/tracing.py`'s source (every
statement shape: plain, attribute and submodule from-imports, relative imports,
nested and async functions; module-level, `TYPE_CHECKING` and class-body
imports left out) all succeed in the locked environment, a missing module or
name is reported with its statement, an unfindable, unparseable or empty
derivation fails the build, and httpx2's default truststore context must load
CA anchors (stubbed, plus a Linux-only real check); drift guards pass
`--tracing` in exactly the images whose entry module calls `configure_tracing`
and require traced `image-*` groups to declare every distribution those imports
come from while untraced groups declare no OpenTelemetry. The application trees
`build_scratch_rootfs.py` stages: `/app/gco` without arguments, else the trees
it is given, in order (each directly under `/app`, present in the builder and
named once, all checked before anything is staged; symlinks kept), and a drift
guard requires every Dockerfile that assembles a scratch rootfs (the six
services and `Dockerfile.dashboard`) to stage exactly the trees its builder
copies.

``build_scratch_rootfs.py`` assembles the scratch rootfs in the builder stage
and derives the runtime verification manifest; ``runtime_smoke.py`` enforces
that manifest in the final stage. Both are stdlib-only scripts outside any
package, so they are loaded by file path (the same pattern
``test_ci_runtime_verifiers.py`` uses for ``.github/scripts``).

Everything here is hermetic: filesystem work happens under ``tmp_path``,
``ldd``/``dpkg`` interactions are faked at the ``subprocess.run`` boundary,
and the one real subprocess (the stdlib import probe) only imports stdlib
modules by name in an isolated interpreter. No Docker, no network, no root.

The drift guards at the end tie each service stage's smoke ``RUN`` to its
``CMD`` and to the builder directory only its own ``SERVICE`` creates, the
application trees each distroless Dockerfile stages to the ones its builder
copies, and the service stages that pass the smoke's ``--tracing`` flag and
the ``image-*`` dependency groups to what ``gco/services/tracing.py``
actually imports. The smoke itself derives that import list from the
module's source.
"""

from __future__ import annotations

import ast
import contextlib
import getpass
import importlib
import importlib.metadata
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import textwrap
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from gco.service_images import SERVICE_BASE_STAGE, SERVICE_DOCKERFILE, discover_services

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVICE_IMAGES = REPO_ROOT / "service_images"
SERVICE_DOCKERFILE_PATH = REPO_ROOT / SERVICE_DOCKERFILE

_STAGE_START = re.compile(r"^FROM\s+(\S+)(?:\s+AS\s+(\S+))?\s*$", re.IGNORECASE)


def _stages(text: str) -> dict[str, tuple[str, str]]:
    """``{stage name: (base, text from its FROM line to the next)}`` of a Dockerfile."""
    stages: dict[str, tuple[str, str]] = {}
    name = base = ""
    lines: list[str] = []
    for line in [*text.splitlines(keepends=True), "FROM end-of-file AS end-of-file\n"]:
        match = _STAGE_START.match(line)
        if match:
            if name:
                stages[name] = (base, "".join(lines))
            base, name, lines = match[1], match[2] or "", []
        lines.append(line)
    return stages


#: The service Dockerfile's stages: the shared builder and runtime stages and
#: one per service image.
_SERVICE_DOCKERFILE_STAGES = _stages(SERVICE_DOCKERFILE_PATH.read_text(encoding="utf-8"))

#: ``{service: its stage's text}`` for every discovered service image.
SERVICE_STAGES = {
    service: _SERVICE_DOCKERFILE_STAGES[service][1] for service in discover_services(REPO_ROOT)
}


def _load_script(name: str) -> ModuleType:
    path = SERVICE_IMAGES / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_gco_test_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def rootfs_mod() -> ModuleType:
    return _load_script("build_scratch_rootfs")


@pytest.fixture(scope="module")
def smoke_mod() -> ModuleType:
    return _load_script("runtime_smoke")


# ---------------------------------------------------------------------------
# runtime_smoke.py
# ---------------------------------------------------------------------------

# Importable-everywhere stdlib extensions used as happy-path manifest content.
REAL_EXTENSIONS = ["_socket", "_ssl", "zlib"]


def _write_manifest(directory: Path, **overrides: object) -> None:
    manifest: dict[str, object] = {
        "python": "3.14.6",
        "runtime_user": getpass.getuser(),
        "stdlib_extensions": REAL_EXTENSIONS,
        "expected_broken": {},
    }
    manifest.update(overrides)
    (directory / "runtime_smoke_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


@pytest.fixture
def smoke_at(smoke_mod: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The smoke module relocated so it reads a manifest under ``tmp_path``."""
    monkeypatch.setattr(smoke_mod, "__file__", str(tmp_path / "runtime_smoke.py"))
    return smoke_mod


def _run_smoke(smoke: ModuleType, monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["runtime_smoke.py", *argv])
    result = smoke.main()
    assert isinstance(result, int)
    return result


class TestRuntimeSmoke:
    def test_usage_error_without_exactly_one_argument(
        self, smoke_at: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        assert _run_smoke(smoke_at, monkeypatch) == 2
        assert "usage:" in capsys.readouterr().err

    def test_all_green_returns_zero_and_reports_counts(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        _write_manifest(tmp_path)
        assert _run_smoke(smoke_at, monkeypatch, "json") == 0
        out = capsys.readouterr().out
        assert "distroless runtime smoke OK" in out
        assert f"{len(REAL_EXTENSIONS)} stdlib extensions" in out
        assert "entry module json" in out
        assert getpass.getuser() in out

    def test_missing_stdlib_extension_fails_and_names_it(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        _write_manifest(tmp_path, stdlib_extensions=[*REAL_EXTENSIONS, "_no_such_extension"])
        assert _run_smoke(smoke_at, monkeypatch, "json") == 1
        err = capsys.readouterr().err
        assert "stdlib extension _no_such_extension" in err
        assert "ModuleNotFoundError" in err

    def test_missing_entry_module_fails(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        _write_manifest(tmp_path)
        assert _run_smoke(smoke_at, monkeypatch, "no.such.entry_module") == 1
        assert "entry module no.such.entry_module" in capsys.readouterr().err

    def test_wrong_runtime_user_fails_with_expected_and_actual(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        _write_manifest(tmp_path, runtime_user="definitely-not-this-user")
        assert _run_smoke(smoke_at, monkeypatch, "json") == 1
        err = capsys.readouterr().err
        assert "definitely-not-this-user" in err
        assert getpass.getuser() in err

    def test_unresolvable_runtime_identity_is_reported_not_raised(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        """A distroless image can have no passwd entry for its uid.

        ``getpass.getuser`` then raises rather than returning a name, and the
        smoke check has to record that as a failure like any other. Letting the
        exception escape would abort the check before the remaining probes ran,
        so a broken trust store or missing extension would go unreported behind
        it.
        """
        _write_manifest(tmp_path)

        def _no_passwd_entry() -> str:
            raise OSError("no username found for uid 1000")

        monkeypatch.setattr(getpass, "getuser", _no_passwd_entry)

        assert _run_smoke(smoke_at, monkeypatch, "json") == 1
        err = capsys.readouterr().err
        assert "runtime identity lookup" in err
        assert "OSError" in err

    def test_empty_extension_list_is_a_hard_failure(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        # A gutted manifest must never produce a vacuously green smoke.
        _write_manifest(tmp_path, stdlib_extensions=[])
        assert _run_smoke(smoke_at, monkeypatch, "json") == 1
        assert "manifest lists no stdlib extensions" in capsys.readouterr().err

    def test_failures_aggregate_instead_of_stopping_at_the_first(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        _write_manifest(
            tmp_path,
            stdlib_extensions=[*REAL_EXTENSIONS, "_no_such_extension"],
            runtime_user="definitely-not-this-user",
        )
        assert _run_smoke(smoke_at, monkeypatch, "no.such.entry_module") == 1
        err = capsys.readouterr().err
        assert "3 problem(s)" in err
        assert "stdlib extension _no_such_extension" in err
        assert "entry module no.such.entry_module" in err
        assert "runtime user" in err

    def test_zero_ca_certificates_fails(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        _write_manifest(tmp_path)
        import ssl

        context = SimpleNamespace(cert_store_stats=lambda: {"x509_ca": 0})
        monkeypatch.setattr(ssl, "create_default_context", lambda: context)
        assert _run_smoke(smoke_at, monkeypatch, "json") == 1
        assert "zero CA certificates" in capsys.readouterr().err

    def test_broken_trust_store_is_reported_not_raised(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        _write_manifest(tmp_path)
        import ssl

        def _boom() -> None:
            raise OSError("no trust anchors")

        monkeypatch.setattr(ssl, "create_default_context", _boom)
        assert _run_smoke(smoke_at, monkeypatch, "json") == 1
        err = capsys.readouterr().err
        assert "CA trust store" in err
        assert "no trust anchors" in err

    def test_missing_tzdata_is_reported(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        _write_manifest(tmp_path)
        import zoneinfo

        def _boom(_key: str) -> None:
            raise zoneinfo.ZoneInfoNotFoundError("no tzdata")

        monkeypatch.setattr(zoneinfo, "ZoneInfo", _boom)
        assert _run_smoke(smoke_at, monkeypatch, "json") == 1
        assert "zoneinfo/tzdata" in capsys.readouterr().err

    def test_unknown_second_argument_is_a_usage_error(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        _write_manifest(tmp_path)
        assert _run_smoke(smoke_at, monkeypatch, "json", "--trace") == 2
        assert "[--tracing]" in capsys.readouterr().err
        assert _run_smoke(smoke_at, monkeypatch, "json", "--tracing", "extra") == 2


# ---------------------------------------------------------------------------
# runtime_smoke.py --tracing
# ---------------------------------------------------------------------------


def _stub_default_trust(monkeypatch: pytest.MonkeyPatch, anchors: int) -> list[dict[str, object]]:
    """Replace httpx2's default-context factory; return the recorded calls.

    truststore only reads OpenSSL's store on Linux (macOS and Windows verify
    through the OS), so the hermetic tests stand in for the context and the
    Linux-only test below exercises the real one.
    """
    import httpx2

    calls: list[dict[str, object]] = []

    class _Context:
        def wrap_bio(
            self, incoming: object, outgoing: object, *, server_hostname: str
        ) -> SimpleNamespace:
            calls.append({"server_hostname": server_hostname})
            return SimpleNamespace(
                context=SimpleNamespace(cert_store_stats=lambda: {"x509_ca": anchors})
            )

    def _create_ssl_context(**kwargs: object) -> _Context:
        calls.append(kwargs)
        return _Context()

    monkeypatch.setattr(httpx2, "create_ssl_context", _create_ssl_context)
    return calls


def _write_importable(root: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> None:
    """Write ``files`` under ``root/importable`` and put that directory on ``sys.path``."""
    base = root / "importable"
    base.mkdir(exist_ok=True)
    for relative, content in files.items():
        path = base / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    monkeypatch.syspath_prepend(str(base))


def _fake_tracing_module(
    root: Path, monkeypatch: pytest.MonkeyPatch, smoke: ModuleType, source: str
) -> None:
    """Point the smoke's derivation at a stand-in tracing module holding ``source``.

    The stand-in is only ever parsed, never imported, exactly like the real one.
    """
    _write_importable(root, monkeypatch, {"_gco_smoke_fake_tracing.py": textwrap.dedent(source)})
    monkeypatch.setattr(smoke, "TRACING_MODULE", "_gco_smoke_fake_tracing")


class TestTracingImportDerivation:
    def test_every_statement_shape_inside_a_function_is_found(self, smoke_mod: ModuleType) -> None:
        source = textwrap.dedent(
            """
            import os
            from typing import TYPE_CHECKING

            if TYPE_CHECKING:
                import httpx2

            class Exporter:
                import json

                def export(self):
                    import botocore.auth as auth
                    from opentelemetry.sdk.trace import TracerProvider, sampling

            async def handler():
                from . import sibling
                from ..config import loader
                from .helpers import build

                def nested():
                    import zlib
                    from . import sibling
            """
        )
        # Module-level imports (the TYPE_CHECKING block and class body
        # included) already ran when the module was imported; only the
        # deferred ones are found, relative ones against the package, once.
        assert smoke_mod.function_scope_imports(source, "gco.services") == [
            ("botocore.auth", None),
            ("gco.config", "loader"),
            ("gco.services", "sibling"),
            ("gco.services.helpers", "build"),
            ("opentelemetry.sdk.trace", "TracerProvider"),
            ("opentelemetry.sdk.trace", "sampling"),
            ("zlib", None),
        ]

    def test_a_module_without_functions_defers_nothing(self, smoke_mod: ModuleType) -> None:
        assert smoke_mod.function_scope_imports("import json\nVALUE = 1\n", None) == []

    def test_the_real_tracing_module_is_found_from_its_installed_source(
        self, smoke_mod: ModuleType
    ) -> None:
        failures: list[str] = []
        found = smoke_mod.tracing_imports(failures)
        assert failures == []
        assert found == smoke_mod.function_scope_imports(
            _TRACING_SOURCE.read_text(encoding="utf-8"), "gco.services"
        )
        # Spot checks that the derivation reaches the exporter, the SDK and
        # both instrumentations the traced services depend on.
        assert {
            ("botocore.auth", "SigV4Auth"),
            ("opentelemetry.sdk.trace", "TracerProvider"),
            ("opentelemetry.instrumentation.fastapi", "FastAPIInstrumentor"),
            ("opentelemetry.instrumentation.httpx", "AsyncOpenTelemetryTransportHttpx2"),
            ("httpx2", None),
        } <= set(found)


class TestRuntimeSmokeTracing:
    def test_tracing_flag_imports_the_stack_and_counts_trust_anchors(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        # No stubbed module list: this runs every deferred import of the real
        # gco/services/tracing.py, derived from its source, in the locked
        # environment the images install.
        _write_manifest(tmp_path)
        calls = _stub_default_trust(monkeypatch, anchors=150)
        derived = len(smoke_at.tracing_imports([]))
        assert derived > 0
        assert _run_smoke(smoke_at, monkeypatch, "json", "--tracing") == 0
        out = capsys.readouterr().out
        assert "distroless runtime smoke OK" in out
        assert f"{derived} deferred imports of gco.services.tracing present" in out
        assert "httpx2 default trust loads 150 CA certificates" in out
        # The exporter's own client ignores the environment; so does the check.
        assert calls == [{"trust_env": False}, {"server_hostname": "localhost"}]

    def test_tracing_checks_do_not_run_without_the_flag(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        _write_manifest(tmp_path)
        calls = _stub_default_trust(monkeypatch, anchors=0)
        monkeypatch.setattr(smoke_at, "TRACING_MODULE", "_no_such_tracing_module")
        assert _run_smoke(smoke_at, monkeypatch, "json") == 0
        assert "tracing" not in capsys.readouterr().out
        assert calls == []

    def test_missing_deferred_imports_fail_and_name_their_statement(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        _write_manifest(tmp_path)
        _stub_default_trust(monkeypatch, anchors=150)
        _fake_tracing_module(
            tmp_path,
            monkeypatch,
            smoke_at,
            """
            import _no_such_module_level_import_is_never_rechecked  # noqa

            def setup():
                import json
                import _no_such_tracing_module
                from zlib import crc32
                from json import no_such_name
                from email import mime  # a submodule, found the way the statement finds it
            """,
        )
        # The module-level import above would fail too; only importing the
        # module runs it, which the entry-module check already covers.
        assert _run_smoke(smoke_at, monkeypatch, "json", "--tracing") == 1
        err = capsys.readouterr().err
        assert "2 problem(s)" in err
        assert "tracing import (import _no_such_tracing_module): ModuleNotFoundError" in err
        assert "tracing import (from json import no_such_name): ModuleNotFoundError" in err
        assert "_no_such_module_level_import" not in err

    @pytest.mark.parametrize(
        ("module", "files", "expected"),
        [
            pytest.param("_no_such_tracing_module", {}, "ModuleNotFoundError", id="no-such-module"),
            pytest.param("no_such_parent.tracing", {}, "ModuleNotFoundError", id="no-such-parent"),
            # A namespace package has no source file to read.
            pytest.param(
                "_gco_smoke_namespace",
                {"_gco_smoke_namespace/placeholder.txt": ""},
                "no source file for _gco_smoke_namespace",
                id="no-source-file",
            ),
            pytest.param(
                "_gco_smoke_broken",
                {"_gco_smoke_broken.py": "def setup(:\n"},
                "SyntaxError",
                id="unparseable",
            ),
            # A function-scope relative import needs the module's package.
            pytest.param(
                "_gco_smoke_toplevel",
                {"_gco_smoke_toplevel.py": "def setup():\n    from . import sibling\n"},
                "ImportError",
                id="relative-import-without-package",
            ),
        ],
    )
    def test_underivable_tracing_imports_fail_the_build(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
        module: str,
        files: dict[str, str],
        expected: str,
    ) -> None:
        _write_manifest(tmp_path)
        _stub_default_trust(monkeypatch, anchors=150)
        _write_importable(tmp_path, monkeypatch, files)
        monkeypatch.setattr(smoke_at, "TRACING_MODULE", module)
        assert _run_smoke(smoke_at, monkeypatch, "json", "--tracing") == 1
        err = capsys.readouterr().err
        assert "1 problem(s)" in err
        assert f"tracing imports of {module}: " in err
        assert expected in err

    def test_a_tracing_module_without_deferred_imports_is_a_hard_failure(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        # A derivation that finds nothing must never produce a vacuously
        # green smoke (the stdlib-extension manifest has the same rule).
        _write_manifest(tmp_path)
        _stub_default_trust(monkeypatch, anchors=150)
        _fake_tracing_module(
            tmp_path, monkeypatch, smoke_at, "import json\n\ndef setup():\n    return json\n"
        )
        assert _run_smoke(smoke_at, monkeypatch, "json", "--tracing") == 1
        assert "has no function-scope imports; the tracing derivation broke" in (
            capsys.readouterr().err
        )

    def test_zero_trust_anchors_fail_the_build(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        _write_manifest(tmp_path)
        _stub_default_trust(monkeypatch, anchors=0)
        assert _run_smoke(smoke_at, monkeypatch, "json", "--tracing") == 1
        assert "default trust store (truststore) loaded zero CA certificates" in (
            capsys.readouterr().err
        )

    def test_broken_default_trust_is_reported_not_raised(
        self,
        smoke_at: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        import httpx2

        _write_manifest(tmp_path)

        def _boom(**_kwargs: object) -> None:
            raise OSError("no trust store")

        monkeypatch.setattr(httpx2, "create_ssl_context", _boom)
        assert _run_smoke(smoke_at, monkeypatch, "json", "--tracing") == 1
        assert "httpx2 default trust: OSError: no trust store" in capsys.readouterr().err

    @pytest.mark.skipif(
        sys.platform != "linux", reason="truststore reads OpenSSL's store only on Linux"
    )
    def test_real_truststore_context_loads_the_system_bundle(
        self, smoke_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No stubs: the SSL object's context is the store truststore filled.

        ``SSL_CERT_FILE`` stands in for the image's ``/usr/lib/ssl/cert.pem``
        (OpenSSL's default CA file, which not every CI host ships); truststore
        reads it through the same ``set_default_verify_paths`` call.
        """
        import certifi

        monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
        failures: list[str] = []
        imported, anchors = smoke_mod.check_tracing_stack(failures)
        assert failures == []
        assert imported > 0
        assert anchors > 0


# ---------------------------------------------------------------------------
# build_scratch_rootfs.py — pure path logic
# ---------------------------------------------------------------------------


class TestPathCanonicalization:
    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ("/lib/x86_64-linux-gnu/libc.so.6", "/usr/lib/x86_64-linux-gnu/libc.so.6"),
            ("/lib64/ld-linux-x86-64.so.2", "/usr/lib64/ld-linux-x86-64.so.2"),
            ("/bin/true", "/usr/bin/true"),
            ("/sbin/nologin", "/usr/sbin/nologin"),
            ("/usr/lib/ssl/certs", "/usr/lib/ssl/certs"),
            ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/certs/ca-certificates.crt"),
        ],
    )
    def test_canonical_usr_path(self, rootfs_mod: ModuleType, source: str, expected: str) -> None:
        assert rootfs_mod.canonical_usr_path(Path(source)) == Path(expected)

    def test_stage_path_roots_canonical_form_under_rootfs(self, rootfs_mod: ModuleType) -> None:
        staged = rootfs_mod.stage_path(Path("/lib/x86_64-linux-gnu/libz.so.1"))
        assert staged == rootfs_mod.ROOTFS / "usr/lib/x86_64-linux-gnu/libz.so.1"
        assert rootfs_mod.stage_path(Path("/etc/passwd")) == rootfs_mod.ROOTFS / "etc/passwd"

    def test_fail_raises_systemexit_one(
        self, rootfs_mod: ModuleType, capsys: pytest.CaptureFixture
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            rootfs_mod.fail("boom")
        assert excinfo.value.code == 1
        assert "build_scratch_rootfs: ERROR: boom" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# build_scratch_rootfs.py — stdlib import probe + manifest
# ---------------------------------------------------------------------------

_SO_SUFFIX = "cpython-314-x86_64-linux-gnu.so"


def _fake_dynload(tmp_path: Path, module_names: list[str]) -> Path:
    dynload = tmp_path / "lib" / "python3.14" / "lib-dynload"
    dynload.mkdir(parents=True)
    for name in module_names:
        (dynload / f"{name}.{_SO_SUFFIX}").touch()
    return tmp_path


class TestStdlibProbe:
    def test_probe_splits_importable_from_broken(
        self, rootfs_mod: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        critical = sorted(rootfs_mod.CRITICAL_STDLIB_EXTENSIONS)
        fake_root = _fake_dynload(tmp_path, [*critical, "_no_such_extension"])
        monkeypatch.setattr(rootfs_mod, "USR_LOCAL", fake_root)
        importable, broken = rootfs_mod.probe_stdlib_extensions()
        assert importable == critical
        assert set(broken) == {"_no_such_extension"}
        assert "ModuleNotFoundError" in broken["_no_such_extension"]

    def test_probe_enforces_the_critical_floor(
        self,
        rootfs_mod: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        # A tree that lost _ssl must abort the build, not degrade the manifest.
        remaining = sorted(rootfs_mod.CRITICAL_STDLIB_EXTENSIONS - {"_ssl"})
        monkeypatch.setattr(rootfs_mod, "USR_LOCAL", _fake_dynload(tmp_path, remaining))
        with pytest.raises(SystemExit):
            rootfs_mod.probe_stdlib_extensions()
        err = capsys.readouterr().err
        assert "sanity floor" in err
        assert "_ssl" in err

    def test_probe_fails_on_empty_enumeration(
        self, rootfs_mod: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "lib" / "python3.14" / "lib-dynload").mkdir(parents=True)
        monkeypatch.setattr(rootfs_mod, "USR_LOCAL", tmp_path)
        with pytest.raises(SystemExit):
            rootfs_mod.probe_stdlib_extensions()

    def test_critical_floor_names_are_real_stdlib_extensions(self, rootfs_mod: ModuleType) -> None:
        # Guards the floor itself against typos: every anchor must import in
        # the interpreter running this suite (the same pin CI uses). The
        # names are a frozen constant from the build script, not user input.
        for name in rootfs_mod.CRITICAL_STDLIB_EXTENSIONS:
            # nosemgrep: python.lang.security.audit.non-literal-import.non-literal-import
            importlib.import_module(name)


class TestManifestWriter:
    def test_manifest_content_and_placement(
        self, rootfs_mod: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        shutil.copy2(SERVICE_IMAGES / "runtime_smoke.py", tmp_path / "runtime_smoke.py")
        monkeypatch.setattr(rootfs_mod, "__file__", str(tmp_path / "build_scratch_rootfs.py"))
        rootfs_mod.write_runtime_smoke_manifest(["_ssl", "zlib"], {"_tkinter": "boom"})
        manifest = json.loads((tmp_path / "runtime_smoke_manifest.json").read_text())
        assert manifest["stdlib_extensions"] == ["_ssl", "zlib"]
        assert manifest["expected_broken"] == {"_tkinter": "boom"}
        assert manifest["runtime_user"] == rootfs_mod.RUNTIME_USER
        version = sys.version_info
        assert manifest["python"] == f"{version.major}.{version.minor}.{version.micro}"

    def test_manifest_refuses_to_write_without_the_smoke_script(
        self, rootfs_mod: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(rootfs_mod, "__file__", str(tmp_path / "build_scratch_rootfs.py"))
        with pytest.raises(SystemExit):
            rootfs_mod.write_runtime_smoke_manifest(["_ssl"], {})


# ---------------------------------------------------------------------------
# build_scratch_rootfs.py — ldd / dpkg output parsing at the subprocess seam
# ---------------------------------------------------------------------------


def _completed(stdout: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["fake"], returncode=0, stdout=stdout, stderr="")


class TestResolveClosure:
    def test_parses_resolved_direct_and_skips_builder_broken_dynload(
        self,
        rootfs_mod: ModuleType,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        ssl_seed = "/usr/local/lib/python3.14/lib-dynload/_ssl.cpython-314-x86_64-linux-gnu.so"
        tk_seed = "/usr/local/lib/python3.14/lib-dynload/_tkinter.cpython-314-x86_64-linux-gnu.so"
        ldd_output = (
            f"{ssl_seed}:\n"
            "\tlibssl.so.3 => /lib/x86_64-linux-gnu/libssl.so.3 (0x00007f0000000000)\n"
            "\tlibcrypto.so.3 => /lib/x86_64-linux-gnu/libcrypto.so.3 (0x00007f0000001000)\n"
            "\t/lib64/ld-linux-x86-64.so.2 (0x00007f0000002000)\n"
            f"{tk_seed}:\n"
            "\tlibtk8.6.so => not found\n"
            "\tlibX11.so.6 => /lib/x86_64-linux-gnu/libX11.so.6 (0x00007f0000003000)\n"
        )
        monkeypatch.setattr(
            rootfs_mod.subprocess, "run", lambda *args, **kwargs: _completed(ldd_output)
        )
        resolved = rootfs_mod.resolve_closure([Path(ssl_seed), Path(tk_seed)])
        assert resolved == {
            Path("/lib/x86_64-linux-gnu/libssl.so.3"),
            Path("/lib/x86_64-linux-gnu/libcrypto.so.3"),
            Path("/lib64/ld-linux-x86-64.so.2"),
        }
        # The broken extension's resolvable libs must NOT ride along.
        assert Path("/lib/x86_64-linux-gnu/libX11.so.6") not in resolved
        assert "_tkinter" in capsys.readouterr().out

    def test_unresolved_dependency_outside_dynload_aborts(
        self, rootfs_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seed = "/usr/local/lib/python3.14/site-packages/pkg/native.so"
        ldd_output = f"{seed}:\n\tlibmystery.so.1 => not found\n"
        monkeypatch.setattr(
            rootfs_mod.subprocess, "run", lambda *args, **kwargs: _completed(ldd_output)
        )
        with pytest.raises(SystemExit):
            rootfs_mod.resolve_closure([Path(seed)])

    def test_empty_resolution_aborts(
        self, rootfs_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            rootfs_mod.subprocess,
            "run",
            lambda *args, **kwargs: _completed("\tstatically linked\n"),
        )
        with pytest.raises(SystemExit):
            rootfs_mod.resolve_closure([Path("/usr/local/bin/python3.14")])


class TestOwningPackages:
    def test_maps_files_to_packages_and_tolerates_usr_local(
        self, rootfs_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dpkg_output = (
            "libc6:amd64: /usr/lib/x86_64-linux-gnu/libc.so.6\n"
            "libssl3t64:amd64: /usr/lib/x86_64-linux-gnu/libssl.so.3\n"
            "diversion by dash from: /usr/bin/sh\n"
        )
        monkeypatch.setattr(
            rootfs_mod.subprocess, "run", lambda *args, **kwargs: _completed(dpkg_output)
        )
        packages = rootfs_mod.owning_packages(
            {
                # Alias form on purpose: the query must canonicalize to /usr.
                Path("/lib/x86_64-linux-gnu/libc.so.6"),
                Path("/lib/x86_64-linux-gnu/libssl.so.3"),
                Path("/usr/local/lib/libpython3.14.so.1.0"),
            }
        )
        assert packages == {"libc6", "libssl3t64"}

    def test_unowned_file_outside_usr_local_aborts(
        self, rootfs_mod: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(rootfs_mod.subprocess, "run", lambda *args, **kwargs: _completed(""))
        with pytest.raises(SystemExit):
            rootfs_mod.owning_packages({Path("/usr/lib/x86_64-linux-gnu/libwho.so.1")})


# ---------------------------------------------------------------------------
# build_scratch_rootfs.py — the whole assembly against a synthetic builder
# ---------------------------------------------------------------------------
#
# The script reads the builder filesystem through ``host()``/``host_glob()``
# (rooted at ``SYSROOT``) and stages into ``ROOTFS``. Pointing both at
# ``tmp_path`` lets the real functions — ``main()`` included — run against a
# minimal Debian-like tree, while ``ldd``/``dpkg``/``ldconfig`` are answered at
# the ``subprocess.run`` seam. The stdlib import probe stays real: it only
# imports stdlib modules by name in an isolated interpreter.

_REAL_RUN = subprocess.run
_PY_VERSION = f"{sys.version_info.major}.{sys.version_info.minor}"
_PY = f"python{_PY_VERSION}"
_TRIPLET = "x86_64-linux-gnu"
# Debian's ldd prints the merged-/usr alias form; the files physically live
# under /usr, which is also the form dpkg's database records.
_LIBDIR_ALIAS = f"/lib/{_TRIPLET}"
_LIBDIR = f"/usr/lib/{_TRIPLET}"
_SHIPPED_PACKAGES = ("base-files", "ca-certificates", "libc6", "libgcc-s1", "tzdata", "zlib1g")
_PACKAGE_VERSIONS = {
    "base-files": "13.8",
    "ca-certificates": "20250419",
    "libc6": "2.41-12",
    "libgcc-s1": "14.2.0-19",
    "tzdata": "2025b-4",
    "zlib1g": "1:1.3.dfsg+really1.3.1-1+b1",
}
_DPKG_OWNERS = {
    f"{_LIBDIR}/libc.so.6": "libc6:amd64",
    f"{_LIBDIR}/libm.so.6": "libc6:amd64",
    f"{_LIBDIR}/ld-linux-x86-64.so.2": "libc6:amd64",
    f"{_LIBDIR}/libnss_files.so.2": "libc6:amd64",
    f"{_LIBDIR}/libgcc_s.so.1": "libgcc-s1:amd64",
    f"{_LIBDIR}/libz.so.1.3.1": "zlib1g:amd64",
}
_CA_TEXT = "-----BEGIN CERTIFICATE-----\nMIIBexampleRootCA\n-----END CERTIFICATE-----\n"
_OS_RELEASE = (
    'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\n'
    'NAME="Debian GNU/Linux"\n'
    'VERSION_ID="13"\n'
    "ID=debian\n"
)


def _status_paragraph(package: str, version: str) -> str:
    return (
        f"Package: {package}\n"
        "Status: install ok installed\n"
        "Priority: required\n"
        "Section: libs\n"
        "Installed-Size: 1024\n"
        "Maintainer: Debian Maintainers <debian-devel@lists.debian.org>\n"
        "Architecture: amd64\n"
        f"Version: {version}\n"
        f"Description: synthetic {package}\n"
        " Test double for one dpkg status paragraph.\n"
    )


class _FakeBuilder:
    """A minimal Debian-like builder tree plus the ``subprocess.run`` seam.

    ``sysroot`` stands in for the builder's ``/`` (the script's ``SYSROOT``),
    ``rootfs`` for the staging target, ``build_dir`` for ``/opt/build`` where
    the script and ``runtime_smoke.py`` live. ``run`` answers ``ldd``,
    ``dpkg -S`` and ``ldconfig`` from the synthetic layout and records every
    call; the stdlib import probe is delegated to the real interpreter unless
    ``probe_result`` is set.
    """

    def __init__(self, tmp_path: Path, stdlib_extensions: list[str]) -> None:
        self.sysroot = tmp_path / "sysroot"
        self.rootfs = tmp_path / "rootfs"
        self.build_dir = tmp_path / "opt" / "build"
        self.calls: list[tuple[list[str], dict[str, object]]] = []
        self.probe_result: subprocess.CompletedProcess[str] | None = None
        self.ldd_reports_interpreter = True
        self.stdlib_extensions = [*stdlib_extensions, "_tkinter"]
        self._lay_out()

    # -- synthetic builder layout -------------------------------------------

    def file(self, relative: str, content: str | bytes = "", mode: int | None = None) -> Path:
        path = self.sysroot / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        if mode is not None:
            path.chmod(mode)
        return path

    def link(self, relative: str, target: str) -> Path:
        path = self.sysroot / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)
        return path

    def _lay_out(self) -> None:
        # CPython as python:*-slim installs it: everything under /usr/local.
        self.file(f"usr/local/bin/{_PY}", b"\x7fELF interpreter", mode=0o755)
        self.link("usr/local/bin/python3", _PY)
        _fake_dynload(self.sysroot / "usr/local", self.stdlib_extensions)
        stdlib = next((self.sysroot / "usr/local/lib").glob("python3.*"))
        # Builder-absolute stdlib directory, e.g. /usr/local/lib/python3.14.
        self.stdlib = Path("/") / stdlib.relative_to(self.sysroot)
        stdlib_rel = stdlib.relative_to(self.sysroot)
        self.file(f"usr/local/lib/libpython{_PY_VERSION}.so.1.0", b"\x7fELF libpython")
        self.link(f"usr/local/lib/libpython{_PY_VERSION}.so", f"libpython{_PY_VERSION}.so.1.0")
        self.file(f"{stdlib_rel}/site-packages/pydantic_core/__init__.py")
        self.file(
            f"{stdlib_rel}/site-packages/pydantic_core/_pydantic_core.{_SO_SUFFIX}",
            b"\x7fELF rust extension",
        )
        # A directory whose *name* matches the ``*.so*`` seed glob (a dotted
        # distribution's dist-info); it must not become an ldd seed.
        self.file(f"{stdlib_rel}/site-packages/acme.sockets-1.0.dist-info/METADATA", "Name: x\n")
        self.file(f"{stdlib_rel}/ensurepip/__init__.py")
        self.file(f"{stdlib_rel}/ensurepip/_bundled/pip-25.1-py3-none-any.whl", b"PK")
        # The precompiled application tree.
        self.file("app/gco/__init__.py", '"""gco"""\n')
        self.file("app/gco/services/__init__.py")
        self.file("app/gco/services/__pycache__/manifest_api.cpython-314.pyc", b"\x00pyc")
        # Merged-/usr Debian: the aliases are symlinks, files live under /usr.
        for alias in ("lib", "lib64", "bin", "sbin"):
            self.link(alias, f"usr/{alias}")
        (self.sysroot / "usr/bin").mkdir()
        (self.sysroot / "usr/sbin").mkdir()
        libdir = f"usr/lib/{_TRIPLET}"
        for name in (
            "libc.so.6",
            "libm.so.6",
            "libgcc_s.so.1",
            "libnss_files.so.2",  # libnss_dns.so.2 deliberately absent
            "libz.so.1.3.1",
            "ld-linux-x86-64.so.2",
        ):
            self.file(f"{libdir}/{name}", b"\x7fELF " + name.encode())
        self.link(f"{libdir}/libz.so.1", "libz.so.1.3.1")
        # libc6 ships the PT_INTERP path as an absolute symlink into /lib.
        self.link("usr/lib64/ld-linux-x86-64.so.2", f"{_LIBDIR_ALIAS}/ld-linux-x86-64.so.2")
        # CA trust: the hashed-symlink farm points into /usr/share (relative
        # here so the dereference stays inside the synthetic builder).
        self.file("usr/share/ca-certificates/mozilla/Example_Root_CA.crt", _CA_TEXT)
        self.file("etc/ssl/certs/ca-certificates.crt", _CA_TEXT * 2)
        self.link(
            "etc/ssl/certs/Example_Root_CA.pem",
            "../../../usr/share/ca-certificates/mozilla/Example_Root_CA.crt",
        )
        self.link("etc/ssl/certs/abcd1234.0", "Example_Root_CA.pem")
        self.file("etc/ssl/openssl.cnf", "openssl_conf = openssl_init\n")
        # OPENSSLDIR: symlinks into /etc/ssl, one regular file, one directory.
        self.link("usr/lib/ssl/certs", "/etc/ssl/certs")
        self.link("usr/lib/ssl/openssl.cnf", "/etc/ssl/openssl.cnf")
        self.link("usr/lib/ssl/private", "/etc/ssl/private")
        self.file("usr/lib/ssl/openssl.cnf.dist", "# distributed default\n")
        (self.sysroot / "usr/lib/ssl/misc").mkdir()
        # tzdata, with its symlink aliases.
        self.file("usr/share/zoneinfo/Etc/UTC", b"TZif2\x00UTC")
        self.link("usr/share/zoneinfo/UTC", "Etc/UTC")
        # OS identity.
        self.file("etc/debian_version", "13.1\n")
        self.file("usr/lib/os-release", _OS_RELEASE)
        self.link("etc/os-release", "../usr/lib/os-release")
        # dpkg database: dpkg terminates every paragraph with a blank line, so
        # the file ends in "\n\n" and splitting yields a trailing empty
        # paragraph with no Package: field.
        paragraphs = [
            _status_paragraph(package, version) for package, version in _PACKAGE_VERSIONS.items()
        ]
        self.file("var/lib/dpkg/status", "\n".join(paragraphs) + "\n")
        for package in _PACKAGE_VERSIONS:
            self.file(f"usr/share/doc/{package}/copyright", f"{package} license text\n")
        # /opt/build: the script's own directory, where the manifest lands.
        self.build_dir.mkdir(parents=True)
        shutil.copy2(SERVICE_IMAGES / "runtime_smoke.py", self.build_dir / "runtime_smoke.py")

    # -- seams ----------------------------------------------------------------

    def install(self, module: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(module, "SYSROOT", self.sysroot)
        monkeypatch.setattr(module, "ROOTFS", self.rootfs)
        monkeypatch.setattr(module, "subprocess", SimpleNamespace(run=self.run))
        monkeypatch.setattr(module, "sysconfig", SimpleNamespace(get_config_var=self.config_var))
        monkeypatch.setattr(module, "__file__", str(self.build_dir / "build_scratch_rootfs.py"))

    @staticmethod
    def config_var(name: str) -> object:
        # macOS reports MULTIARCH as "darwin" (or nothing); the image is Debian.
        return _TRIPLET if name == "MULTIARCH" else sysconfig.get_config_var(name)

    def run(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), kwargs))
        tool = argv[0]
        if tool == "ldd":
            return _completed(self._ldd(argv[1:]))
        if tool == "dpkg":
            assert argv[1] == "-S"
            return self._dpkg_search(argv)
        if tool == "ldconfig":
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")
        if tool == sys.executable:
            return self.probe_result or _REAL_RUN(argv, **kwargs)
        raise AssertionError(f"unexpected subprocess: {argv}")

    def calls_to(self, tool: str) -> list[tuple[list[str], dict[str, object]]]:
        return [(argv, kwargs) for argv, kwargs in self.calls if argv[0] == tool]

    def _ldd(self, files: list[str]) -> str:
        lines: list[str] = []
        for file in files:
            # ldd prefixes each section with "<path>:" only for several files.
            if len(files) > 1:
                lines.append(f"{file}:")
            lines.extend(self._ldd_section(Path(file).name))
        return "\n".join(lines) + "\n"

    def _ldd_section(self, name: str) -> list[str]:
        # linux-vdso has no path: it matches neither ldd regex and is skipped.
        lines = ["\tlinux-vdso.so.1 (0x00007ffd3b5f9000)"]
        if name == _PY:
            lines.append(
                f"\tlibpython{_PY_VERSION}.so.1.0 => /usr/local/lib/libpython{_PY_VERSION}.so.1.0"
                " (0x00007f1a8e400000)"
            )
            lines.append(f"\tlibm.so.6 => {_LIBDIR_ALIAS}/libm.so.6 (0x00007f1a8e300000)")
        elif name.startswith("libpython"):
            lines.append(f"\tlibm.so.6 => {_LIBDIR_ALIAS}/libm.so.6 (0x00007f1a8e300000)")
        elif name.startswith("_tkinter."):
            # python:*-slim ships _tkinter but never libtk/libtcl.
            lines.append("\tlibtk8.6.so => not found")
            lines.append("\tlibtcl8.6.so => not found")
        elif name.startswith("zlib."):
            lines.append(f"\tlibz.so.1 => {_LIBDIR_ALIAS}/libz.so.1 (0x00007f1a8e200000)")
        elif name.startswith("_pydantic_core."):
            # Rust extensions DT_NEED libgcc_s for unwinding.
            lines.append(f"\tlibgcc_s.so.1 => {_LIBDIR_ALIAS}/libgcc_s.so.1 (0x00007f1a8e100000)")
        lines.append(f"\tlibc.so.6 => {_LIBDIR_ALIAS}/libc.so.6 (0x00007f1a8e000000)")
        if self.ldd_reports_interpreter:
            lines.append("\t/lib64/ld-linux-x86-64.so.2 (0x00007f1a8e7c9000)")
        return lines

    @staticmethod
    def _dpkg_search(argv: list[str]) -> subprocess.CompletedProcess[str]:
        paths = argv[2:]
        owned = [f"{_DPKG_OWNERS[path]}: {path}\n" for path in paths if path in _DPKG_OWNERS]
        unknown = [
            f"dpkg-query: no path found matching pattern {path}\n"
            for path in paths
            if path not in _DPKG_OWNERS
        ]
        # dpkg -S exits 1 when any pattern is unmatched; the script ignores that.
        return subprocess.CompletedProcess(
            args=argv,
            returncode=1 if unknown else 0,
            stdout="".join(owned),
            stderr="".join(unknown),
        )


def _resolve_within(rootfs: Path, path: str) -> Path:
    """Follow ``path`` as the kernel would inside an image rooted at ``rootfs``.

    Absolute symlink targets are re-rooted under ``rootfs`` rather than the
    test host, so merged-/usr alias chains can be checked end to end.
    """
    current = Path(path)
    for _ in range(16):
        staged = rootfs / current.relative_to("/")
        if not staged.is_symlink():
            assert staged.is_file(), f"{path} resolves to nothing inside the rootfs"
            return staged
        target = Path(os.readlink(staged))
        current = Path(
            os.path.normpath(target if target.is_absolute() else current.parent / target)
        )
    raise AssertionError(f"symlink loop resolving {path} inside the rootfs")


def _assert_aborts(
    capsys: pytest.CaptureFixture[str], action: Callable[[], object], message: str
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        action()
    assert excinfo.value.code == 1
    assert f"build_scratch_rootfs: ERROR: {message}" in capsys.readouterr().err


@pytest.fixture
def builder(
    rootfs_mod: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> _FakeBuilder:
    """A fresh synthetic builder wired into the script for one test."""
    fake = _FakeBuilder(tmp_path, sorted(rootfs_mod.CRITICAL_STDLIB_EXTENSIONS))
    fake.install(rootfs_mod, monkeypatch)
    return fake


@dataclass(frozen=True)
class _Assembled:
    builder: _FakeBuilder
    stdout: str


@pytest.fixture(scope="class")
def assembled(rootfs_mod: ModuleType, tmp_path_factory: pytest.TempPathFactory) -> _Assembled:
    """One real ``main()`` run against the synthetic builder, shared by a class.

    The stdlib probe is a real interpreter subprocess (about a second), so the
    assembly happens once and each test below inspects a different facet of
    the staged tree.
    """
    fake = _FakeBuilder(
        tmp_path_factory.mktemp("scratch-rootfs"), sorted(rootfs_mod.CRITICAL_STDLIB_EXTENSIONS)
    )
    stdout = io.StringIO()
    with pytest.MonkeyPatch.context() as monkeypatch:
        fake.install(rootfs_mod, monkeypatch)
        with contextlib.redirect_stdout(stdout):
            rootfs_mod.main()
    return _Assembled(fake, stdout.getvalue())


class TestSyntheticBuilderAssembly:
    """``main()`` end to end: the staged tree is what a scratch image needs."""

    def test_stages_interpreter_stdlib_and_app_tree_without_ensurepip(
        self, assembled: _Assembled, rootfs_mod: ModuleType
    ) -> None:
        """/usr/local and /app/gco are copied wholesale (symlinks kept); ensurepip is dropped."""
        rootfs = assembled.builder.rootfs
        interpreter = rootfs / "usr/local/bin" / _PY
        assert interpreter.is_file()
        assert interpreter.stat().st_mode & 0o777 == 0o755
        assert os.readlink(rootfs / "usr/local/bin/python3") == _PY
        stdlib = rootfs / assembled.builder.stdlib.relative_to("/")
        staged_extensions = sorted(p.name.split(".")[0] for p in (stdlib / "lib-dynload").iterdir())
        assert staged_extensions == sorted([*rootfs_mod.CRITICAL_STDLIB_EXTENSIONS, "_tkinter"])
        assert (rootfs / f"usr/local/lib/libpython{_PY_VERSION}.so.1.0").is_file()
        assert (
            os.readlink(rootfs / f"usr/local/lib/libpython{_PY_VERSION}.so")
            == f"libpython{_PY_VERSION}.so.1.0"
        )
        assert (stdlib / "site-packages/pydantic_core" / f"_pydantic_core.{_SO_SUFFIX}").is_file()
        assert not (stdlib / "ensurepip").exists()
        assert not list(rootfs.rglob("*.whl"))
        assert (rootfs / "app/gco/__init__.py").read_text(encoding="utf-8") == '"""gco"""\n'
        assert (rootfs / "app/gco/services/__pycache__/manifest_api.cpython-314.pyc").is_file()

    def test_seeds_every_elf_object_exactly_once(
        self, assembled: _Assembled, rootfs_mod: ModuleType
    ) -> None:
        """ldd sees the interpreter, every extension, libpython and the forced/NSS libraries.

        Directories matching the ``*.so*`` glob and absent optional NSS
        plugins are not seeds, and one chunk covers the whole set.
        """
        builder = assembled.builder
        ((argv, kwargs),) = builder.calls_to("ldd")
        expected = {
            f"/usr/local/bin/{_PY}",
            *(
                str(builder.stdlib / "lib-dynload" / f"{name}.{_SO_SUFFIX}")
                for name in builder.stdlib_extensions
            ),
            f"/usr/local/lib/libpython{_PY_VERSION}.so",
            f"/usr/local/lib/libpython{_PY_VERSION}.so.1.0",
            str(builder.stdlib / "site-packages/pydantic_core" / f"_pydantic_core.{_SO_SUFFIX}"),
            f"{_LIBDIR}/libgcc_s.so.1",
            f"{_LIBDIR}/libnss_files.so.2",
        }
        assert set(argv[1:]) == expected
        assert len(argv[1:]) == len(expected)
        assert kwargs == {"capture_output": True, "text": True, "check": False}
        assert f"{_LIBDIR}/libnss_dns.so.2" not in argv
        assert len(rootfs_mod.CRITICAL_STDLIB_EXTENSIONS) + 1 == len(builder.stdlib_extensions)

    def test_replicates_the_shared_library_closure_under_usr(self, assembled: _Assembled) -> None:
        """Alias paths from ldd land under /usr; symlink hops are recreated, real files copied."""
        builder = assembled.builder
        rootfs = builder.rootfs
        libdir = rootfs / f"usr/lib/{_TRIPLET}"
        for name in (
            "libc.so.6",
            "libm.so.6",
            "libgcc_s.so.1",
            "ld-linux-x86-64.so.2",
            "libz.so.1.3.1",
        ):
            staged = libdir / name
            assert staged.is_file() and not staged.is_symlink(), name
            assert (
                staged.read_bytes() == (builder.sysroot / f"usr/lib/{_TRIPLET}" / name).read_bytes()
            )
        assert os.readlink(libdir / "libz.so.1") == "libz.so.1.3.1"
        # libc6's absolute PT_INTERP link is replicated verbatim ...
        assert (
            os.readlink(rootfs / "usr/lib64/ld-linux-x86-64.so.2")
            == f"{_LIBDIR_ALIAS}/ld-linux-x86-64.so.2"
        )
        # ... and the kernel's /lib64/ld-linux path resolves to a regular file
        # inside the image, through the recreated aliases.
        assert _resolve_within(rootfs, "/lib64/ld-linux-x86-64.so.2").samefile(
            libdir / "ld-linux-x86-64.so.2"
        )
        assert _resolve_within(rootfs, f"{_LIBDIR_ALIAS}/libz.so.1").samefile(
            libdir / "libz.so.1.3.1"
        )
        # Nothing is staged at the alias paths themselves.
        assert not (rootfs / "lib").is_dir() or (rootfs / "lib").is_symlink()

    def test_recreates_merged_usr_aliases_only_where_usr_is_populated(
        self, assembled: _Assembled
    ) -> None:
        """/lib and /lib64 point into /usr; /bin and /sbin are absent because nothing ships there."""
        rootfs = assembled.builder.rootfs
        assert os.readlink(rootfs / "lib") == "usr/lib"
        assert os.readlink(rootfs / "lib64") == "usr/lib64"
        for alias in ("bin", "sbin"):
            assert not (rootfs / alias).is_symlink()
            assert not (rootfs / alias).exists()
            assert not (rootfs / "usr" / alias).exists()

    def test_writes_runtime_identity_and_os_metadata(self, assembled: _Assembled) -> None:
        """passwd/group/nsswitch for uid 1000, Debian identity files, home and sticky tmp dirs."""
        builder = assembled.builder
        rootfs = builder.rootfs
        etc = rootfs / "etc"
        assert (etc / "passwd").read_text(encoding="utf-8") == (
            "root:x:0:0:root:/root:/usr/sbin/nologin\n"
            "gco:x:1000:1000:gco:/home/gco:/usr/sbin/nologin\n"
        )
        assert (etc / "group").read_text(encoding="utf-8") == "root:x:0:\ngco:x:1000:\n"
        assert (etc / "nsswitch.conf").read_text(encoding="utf-8") == (
            "passwd: files\ngroup: files\nhosts: files dns\n"
        )
        assert (etc / "debian_version").read_text(encoding="utf-8") == "13.1\n"
        for os_release in (etc / "os-release", rootfs / "usr/lib/os-release"):
            assert os_release.is_file() and not os_release.is_symlink()
            assert os_release.read_text(encoding="utf-8") == _OS_RELEASE
        assert (rootfs / "home/gco").is_dir()
        for scratch in ("tmp", "var/tmp"):
            assert (rootfs / scratch).is_dir()
            assert (rootfs / scratch).stat().st_mode & 0o7777 == 0o1777

    def test_materializes_trust_anchors_and_zoneinfo(self, assembled: _Assembled) -> None:
        """Cert symlinks become real files, OPENSSLDIR links stay links, tzdata keeps its links."""
        builder = assembled.builder
        rootfs = builder.rootfs
        certs = rootfs / "etc/ssl/certs"
        assert (certs / "ca-certificates.crt").read_text(encoding="utf-8") == _CA_TEXT * 2
        for entry in ("Example_Root_CA.pem", "abcd1234.0"):
            assert (certs / entry).is_file() and not (certs / entry).is_symlink(), entry
            assert (certs / entry).read_text(encoding="utf-8") == _CA_TEXT
        assert not (rootfs / "usr/share/ca-certificates").exists()
        assert (rootfs / "etc/ssl/openssl.cnf").read_text(encoding="utf-8") == (
            "openssl_conf = openssl_init\n"
        )
        ssl_dir = rootfs / "usr/lib/ssl"
        assert os.readlink(ssl_dir / "certs") == "/etc/ssl/certs"
        assert os.readlink(ssl_dir / "openssl.cnf") == "/etc/ssl/openssl.cnf"
        assert os.readlink(ssl_dir / "private") == "/etc/ssl/private"
        assert (ssl_dir / "openssl.cnf.dist").is_file() and not (
            ssl_dir / "openssl.cnf.dist"
        ).is_symlink()
        assert not (ssl_dir / "misc").exists()
        private = rootfs / "etc/ssl/private"
        assert private.is_dir()
        assert private.stat().st_mode & 0o777 == 0o700
        zoneinfo = rootfs / "usr/share/zoneinfo"
        assert (zoneinfo / "Etc/UTC").read_bytes() == b"TZif2\x00UTC"
        assert os.readlink(zoneinfo / "UTC") == "Etc/UTC"
        assert os.readlink(rootfs / "etc/localtime") == "/usr/share/zoneinfo/Etc/UTC"
        assert _resolve_within(rootfs, "/etc/localtime").samefile(zoneinfo / "Etc/UTC")
        assert (rootfs / "etc/timezone").read_text(encoding="utf-8") == "Etc/UTC\n"

    def test_attributes_shipped_files_to_packages_with_licenses(
        self, assembled: _Assembled
    ) -> None:
        """dpkg is asked about the real files in /usr form; status.d + copyright ship per package."""
        builder = assembled.builder
        rootfs = builder.rootfs
        ((argv, kwargs),) = builder.calls_to("dpkg")
        assert argv[:2] == ["dpkg", "-S"]
        assert kwargs == {"capture_output": True, "text": True, "check": False}
        queried = argv[2:]
        assert queried == sorted(queried)
        assert all(path.startswith("/usr/") for path in queried)
        assert f"{_LIBDIR}/libz.so.1.3.1" in queried
        assert f"{_LIBDIR}/libz.so.1" not in queried
        assert f"{_LIBDIR}/ld-linux-x86-64.so.2" in queried
        # CPython's own library is not dpkg-owned and is tolerated under /usr/local.
        assert f"/usr/local/lib/libpython{_PY_VERSION}.so.1.0" in queried
        status_d = rootfs / "var/lib/dpkg/status.d"
        assert sorted(entry.name for entry in status_d.iterdir()) == list(_SHIPPED_PACKAGES)
        for package in _SHIPPED_PACKAGES:
            paragraph = (status_d / package).read_text(encoding="utf-8")
            assert paragraph == _status_paragraph(package, _PACKAGE_VERSIONS[package])
            copyright_file = rootfs / "usr/share/doc" / package / "copyright"
            assert copyright_file.read_text(encoding="utf-8") == f"{package} license text\n"
        # The monolithic database itself does not ship.
        assert not (rootfs / "var/lib/dpkg/status").exists()

    def test_probes_stdlib_and_writes_the_parity_manifest_outside_the_rootfs(
        self, assembled: _Assembled, rootfs_mod: ModuleType
    ) -> None:
        """Every enumerated extension lands in exactly one manifest bucket; the file stays in /opt/build."""
        builder = assembled.builder
        manifest_path = builder.build_dir / "runtime_smoke_manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        version = sys.version_info
        assert manifest["python"] == f"{version.major}.{version.minor}.{version.micro}"
        assert manifest["runtime_user"] == "gco"
        importable = manifest["stdlib_extensions"]
        broken = manifest["expected_broken"]
        assert importable == sorted(importable)
        assert set(importable) >= rootfs_mod.CRITICAL_STDLIB_EXTENSIONS
        assert set(importable) | set(broken) == set(builder.stdlib_extensions)
        assert set(importable).isdisjoint(broken)
        assert not list(builder.rootfs.rglob("runtime_smoke_manifest.json"))
        ((argv, kwargs),) = builder.calls_to(sys.executable)
        assert argv[:3] == [sys.executable, "-I", "-c"]
        assert json.loads(str(kwargs["input"])) == sorted(builder.stdlib_extensions)
        assert (
            f"runtime smoke manifest lists {len(importable)} builder-importable stdlib extensions"
            in assembled.stdout
        )
        # The builder-broken extension is excluded from the closure with a notice.
        assert "skipping stdlib extension already broken in the builder image: _tkinter" in (
            assembled.stdout
        )
        assert "(missing: libtk8.6.so => not found, libtcl8.6.so => not found)" in assembled.stdout

    def test_prewarms_the_linker_cache_and_reports_the_summary(self, assembled: _Assembled) -> None:
        """ldconfig runs against the staged tree (check=True) and the summary counts packages."""
        builder = assembled.builder
        assert builder.calls_to("ldconfig") == [
            (["ldconfig", "-r", str(builder.rootfs)], {"check": True})
        ]
        assert [argv[0] for argv, _ in builder.calls] == ["ldd", sys.executable, "dpkg", "ldconfig"]
        assert assembled.stdout.rstrip().splitlines()[-1] == (
            "build_scratch_rootfs: staged 6 shared objects from 6 Debian packages: "
            "base-files ca-certificates libc6 libgcc-s1 tzdata zlib1g"
        )

    def test_replicate_symlink_chain_stages_each_hop_once(
        self, builder: _FakeBuilder, rootfs_mod: ModuleType
    ) -> None:
        """Every hop of a SONAME chain is recreated; re-running is a no-op with the same real file."""
        alias = Path(f"{_LIBDIR_ALIAS}/libz.so.1")
        real = rootfs_mod.replicate_symlink_chain(alias)
        assert real == Path(f"{_LIBDIR_ALIAS}/libz.so.1.3.1")
        libdir = builder.rootfs / f"usr/lib/{_TRIPLET}"
        assert os.readlink(libdir / "libz.so.1") == "libz.so.1.3.1"
        assert (libdir / "libz.so.1.3.1").read_bytes() == b"\x7fELF libz.so.1.3.1"
        assert rootfs_mod.replicate_symlink_chain(alias) == real
        assert sorted(entry.name for entry in libdir.iterdir()) == ["libz.so.1", "libz.so.1.3.1"]


class TestAssemblyAborts:
    """Every hard failure exits 1 with a specific message on stderr."""

    def test_refuses_to_assemble_over_an_existing_rootfs(
        self, builder: _FakeBuilder, rootfs_mod: ModuleType, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A pre-existing ROOTFS aborts before anything is copied or executed."""
        builder.rootfs.mkdir()
        _assert_aborts(
            capsys, rootfs_mod.main, "/rootfs already exists; refusing to assemble over prior state"
        )
        assert not builder.calls
        assert list(builder.rootfs.iterdir()) == []

    def test_missing_multiarch_triplet(
        self,
        builder: _FakeBuilder,
        rootfs_mod: ModuleType,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """No MULTIARCH from sysconfig means the library directory cannot be located."""
        monkeypatch.setattr(
            rootfs_mod, "sysconfig", SimpleNamespace(get_config_var=lambda name: None)
        )
        _assert_aborts(capsys, rootfs_mod.multiarch_dir, "sysconfig reports no MULTIARCH triplet")

    def test_missing_forced_library(
        self, builder: _FakeBuilder, rootfs_mod: ModuleType, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A FORCED_LIBS entry absent from the builder is a hard error, not a silent skip."""
        (builder.sysroot / f"usr/lib/{_TRIPLET}/libgcc_s.so.1").unlink()
        _assert_aborts(
            capsys,
            rootfs_mod.seed_binaries,
            f"forced library missing from builder: {_LIBDIR}/libgcc_s.so.1",
        )

    def test_symlink_loop_is_too_deep(
        self, builder: _FakeBuilder, rootfs_mod: ModuleType, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A self-referential SONAME chain exhausts the hop budget after staging each link once."""
        builder.link(f"usr/lib/{_TRIPLET}/libloop.so.1", "libloop.so.1.0")
        builder.link(f"usr/lib/{_TRIPLET}/libloop.so.1.0", "libloop.so.1")
        _assert_aborts(
            capsys,
            lambda: rootfs_mod.replicate_symlink_chain(Path(f"{_LIBDIR_ALIAS}/libloop.so.1")),
            f"symlink chain too deep at {_LIBDIR_ALIAS}/libloop.so.1",
        )
        libdir = builder.rootfs / f"usr/lib/{_TRIPLET}"
        assert os.readlink(libdir / "libloop.so.1") == "libloop.so.1.0"
        assert os.readlink(libdir / "libloop.so.1.0") == "libloop.so.1"

    def test_package_without_status_paragraph(
        self, builder: _FakeBuilder, rootfs_mod: ModuleType, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An owning package missing from /var/lib/dpkg/status aborts (after earlier ones are written)."""
        _assert_aborts(
            capsys,
            lambda: rootfs_mod.write_dpkg_metadata({"libc6", "libmystery1"}),
            "package libmystery1 owns shipped files but has no status paragraph",
        )
        assert (builder.rootfs / "var/lib/dpkg/status.d/libc6").is_file()
        assert not (builder.rootfs / "var/lib/dpkg/status.d/libmystery1").exists()

    def test_package_without_copyright(
        self, builder: _FakeBuilder, rootfs_mod: ModuleType, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Redistributing a package without its license text is refused."""
        (builder.sysroot / "usr/share/doc/zlib1g/copyright").unlink()
        _assert_aborts(
            capsys,
            lambda: rootfs_mod.write_dpkg_metadata({"zlib1g"}),
            "missing license text for redistributed package: /usr/share/doc/zlib1g/copyright",
        )
        assert (builder.rootfs / "var/lib/dpkg/status.d/zlib1g").is_file()

    @pytest.mark.parametrize("bundle_state", ["missing", "empty"])
    def test_ca_bundle_missing_or_empty(
        self,
        builder: _FakeBuilder,
        rootfs_mod: ModuleType,
        capsys: pytest.CaptureFixture[str],
        bundle_state: str,
    ) -> None:
        """No usable CA bundle after staging aborts before zoneinfo; a missing openssl.cnf is skipped."""
        bundle = builder.sysroot / "etc/ssl/certs/ca-certificates.crt"
        if bundle_state == "missing":
            bundle.unlink()
        else:
            bundle.write_text("", encoding="utf-8")
        (builder.sysroot / "etc/ssl/openssl.cnf").unlink()
        _assert_aborts(
            capsys, rootfs_mod.copy_trust_and_time, "CA bundle missing or empty after staging"
        )
        assert (builder.rootfs / "etc/ssl/certs/Example_Root_CA.pem").is_file()
        assert not (builder.rootfs / "etc/ssl/openssl.cnf").exists()
        assert not (builder.rootfs / "usr/share/zoneinfo").exists()

    def test_probe_crash_surfaces_its_stderr(
        self, builder: _FakeBuilder, rootfs_mod: ModuleType, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A non-zero probe interpreter aborts with the probe's stderr, not a JSON error."""
        builder.probe_result = subprocess.CompletedProcess(
            args=[sys.executable],
            returncode=1,
            stdout="",
            stderr="Fatal Python error: init_import_site: Failed to import the site module\n",
        )
        _assert_aborts(
            capsys,
            rootfs_mod.probe_stdlib_extensions,
            "stdlib import probe crashed: Fatal Python error: init_import_site: "
            "Failed to import the site module",
        )

    def test_closure_without_dynamic_linker(
        self, builder: _FakeBuilder, rootfs_mod: ModuleType, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """If ldd never reports ld-linux the fully staged tree is still rejected at the end."""
        builder.ldd_reports_interpreter = False
        _assert_aborts(capsys, rootfs_mod.main, "dynamic linker never entered the closure")
        # Everything else had already been staged: the check is the last gate.
        assert builder.calls_to("ldconfig")
        assert (builder.rootfs / f"usr/lib/{_TRIPLET}/libc.so.6").is_file()
        assert not (builder.rootfs / "usr/lib64").exists()
        assert not (builder.rootfs / "lib64").is_symlink()


class TestApplicationTrees:
    """Which application trees ``main`` stages: ``/app/gco`` alone, or the named ones."""

    def test_no_arguments_stage_the_gco_tree(
        self, builder: _FakeBuilder, rootfs_mod: ModuleType
    ) -> None:
        assert rootfs_mod.app_trees(()) == [Path("/app/gco")]

    def test_named_trees_are_staged_in_the_order_given(
        self, builder: _FakeBuilder, rootfs_mod: ModuleType
    ) -> None:
        builder.file("app/cli/__init__.py")
        assert rootfs_mod.app_trees(["/app/cli", "/app/gco"]) == [
            Path("/app/cli"),
            Path("/app/gco"),
        ]

    @pytest.mark.parametrize(
        "tree", ["app/cli", "/app/cli/dashboard", "/opt/cli", "/app", "/app/.."]
    )
    def test_a_tree_not_directly_under_app_is_refused(
        self,
        builder: _FakeBuilder,
        rootfs_mod: ModuleType,
        capsys: pytest.CaptureFixture[str],
        tree: str,
    ) -> None:
        """``/app`` is the image's PYTHONPATH: a tree anywhere else would not import.

        ``/app/..`` has ``/app`` as its parent on paper, but it is the root
        that holds every other tree (and the rootfs itself).
        """
        builder.file("app/cli/dashboard/__init__.py")
        builder.file("opt/cli/__init__.py")
        _assert_aborts(
            capsys,
            lambda: rootfs_mod.app_trees(["/app/gco", tree]),
            f"application tree {tree} must be a directory directly under /app",
        )

    @pytest.mark.parametrize("shape", ["absent", "a file"])
    def test_a_tree_missing_from_the_builder_is_refused(
        self,
        builder: _FakeBuilder,
        rootfs_mod: ModuleType,
        capsys: pytest.CaptureFixture[str],
        shape: str,
    ) -> None:
        if shape == "a file":
            builder.file("app/cli", "not a package\n")
        _assert_aborts(
            capsys,
            lambda: rootfs_mod.app_trees(["/app/gco", "/app/cli"]),
            "application tree /app/cli is missing from the builder",
        )

    @pytest.mark.parametrize(
        ("trees", "repeated"),
        [
            (["/app/gco", "/app/gco"], "/app/gco"),
            (["/app/cli", "/app/gco", "/app/cli/"], "/app/cli"),
        ],
        ids=["same-spelling", "trailing-slash"],
    )
    def test_a_tree_named_more_than_once_is_refused(
        self,
        builder: _FakeBuilder,
        rootfs_mod: ModuleType,
        capsys: pytest.CaptureFixture[str],
        trees: list[str],
        repeated: str,
    ) -> None:
        """Staging a tree twice would copy it onto itself and crash half-way through."""
        builder.file("app/cli/__init__.py")
        _assert_aborts(
            capsys,
            lambda: rootfs_mod.app_trees(trees),
            f"application tree {repeated} is named more than once",
        )

    def test_main_refuses_a_repeated_tree_before_staging_anything(
        self, builder: _FakeBuilder, rootfs_mod: ModuleType, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _assert_aborts(
            capsys,
            lambda: rootfs_mod.main(["/app/gco", "/app/gco"]),
            "application tree /app/gco is named more than once",
        )
        assert not builder.calls
        assert not builder.rootfs.exists()

    def test_the_default_tree_must_exist_too(
        self, builder: _FakeBuilder, rootfs_mod: ModuleType, capsys: pytest.CaptureFixture[str]
    ) -> None:
        shutil.rmtree(builder.sysroot / "app/gco")
        _assert_aborts(
            capsys,
            lambda: rootfs_mod.app_trees(()),
            "application tree /app/gco is missing from the builder",
        )

    def test_main_refuses_a_bad_tree_before_staging_anything(
        self, builder: _FakeBuilder, rootfs_mod: ModuleType, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _assert_aborts(
            capsys,
            lambda: rootfs_mod.main(["/app/gco", "/app/cli"]),
            "application tree /app/cli is missing from the builder",
        )
        assert not builder.calls
        assert not builder.rootfs.exists()

    def test_main_stages_every_named_tree_beside_gco(
        self, builder: _FakeBuilder, rootfs_mod: ModuleType, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The dashboard image's call: ``cli`` ships next to ``gco``, symlinks kept."""
        builder.file("app/cli/__init__.py", '"""cli"""\n')
        builder.file("app/cli/dashboard/__pycache__/app.cpython-314.pyc", b"\x00pyc")
        builder.link("app/cli/dashboard/views.py", "../__init__.py")

        rootfs_mod.main(["/app/gco", "/app/cli"])

        app = builder.rootfs / "app"
        assert sorted(entry.name for entry in app.iterdir()) == ["cli", "gco"]
        assert (app / "gco/__init__.py").read_text(encoding="utf-8") == '"""gco"""\n'
        assert (app / "gco/services/__pycache__/manifest_api.cpython-314.pyc").is_file()
        assert (app / "cli/__init__.py").read_text(encoding="utf-8") == '"""cli"""\n'
        assert (app / "cli/dashboard/__pycache__/app.cpython-314.pyc").is_file()
        assert os.readlink(app / "cli/dashboard/views.py") == "../__init__.py"
        assert "build_scratch_rootfs: staged" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Dockerfile drift guards: each service stage's per-service data must stay true
# ---------------------------------------------------------------------------

#: A service stage's smoke RUN. The mount source is the stage's own builder
#: directory, which only a builder run with that SERVICE creates.
_SMOKE_RUN = re.compile(
    r"^RUN --mount=type=bind,from=builder,source=/opt/build/(?P<service>[a-z0-9-]+),"
    r"target=/opt/build \\\n"
    r'    \["python", "/opt/build/runtime_smoke\.py", "(gco\.services\.[a-z_]+)"'
    r'(, "--tracing")?\]$',
    re.MULTILINE,
)
_CMD = re.compile(r'^CMD \["python", "-m", "(gco\.services\.[a-z_]+)"\]$', re.MULTILINE)
#: The builder's COPY of both build scripts: into ``/opt/build/${SERVICE}/``
#: in the service Dockerfile, into ``/opt/build/`` in a single-image one.
_COPY_BUILD_SCRIPTS = re.compile(
    r"^COPY service_images/build_scratch_rootfs\.py service_images/runtime_smoke\.py "
    r"/opt/build/(?P<service>\$\{SERVICE\}/)?$",
    re.MULTILINE,
)


class TestDockerfileSmokeWiring:
    def test_service_stages_discovered(self) -> None:
        assert len(SERVICE_STAGES) >= 5, "service stage discovery broke"

    def test_the_service_dockerfile_is_builder_runtime_and_the_service_stages(self) -> None:
        """No stage beyond the two shared ones and the services: each would go unbuilt."""
        bases = {name: base for name, (base, _) in _SERVICE_DOCKERFILE_STAGES.items()}
        assert bases.pop("builder").startswith("python:")
        assert bases.pop(SERVICE_BASE_STAGE) == "scratch"
        assert bases == dict.fromkeys(SERVICE_STAGES, SERVICE_BASE_STAGE)

    @pytest.mark.parametrize("service", sorted(SERVICE_STAGES))
    def test_smoke_entry_module_matches_cmd_and_exists(self, service: str) -> None:
        text = SERVICE_STAGES[service]
        smoke = _SMOKE_RUN.search(text)
        assert smoke, f"{service}: bind-mounted runtime smoke RUN not found"
        cmd = _CMD.search(text)
        assert cmd, f"{service}: exec-form CMD not found"
        assert smoke.group(2) == cmd.group(1), (
            f"{service}: smoke verifies {smoke.group(2)} but CMD runs {cmd.group(1)}"
        )
        module_path = REPO_ROOT / (smoke.group(2).replace(".", "/") + ".py")
        assert module_path.is_file(), f"{service}: {module_path} does not exist"

    @pytest.mark.parametrize("service", sorted(SERVICE_STAGES))
    def test_the_smoke_mounts_the_builder_directory_of_its_own_service(self, service: str) -> None:
        """A stage built with another service's SERVICE then finds no tooling and fails."""
        smoke = _SMOKE_RUN.search(SERVICE_STAGES[service])
        assert smoke, f"{service}: bind-mounted runtime smoke RUN not found"
        assert smoke["service"] == service

    @pytest.mark.parametrize("service", sorted(SERVICE_STAGES))
    def test_a_service_stage_only_smokes_and_describes_the_image(self, service: str) -> None:
        """Files belong to the shared stages; a service stage adds metadata and its smoke."""
        instructions = [
            line.split()[0]
            for line in SERVICE_STAGES[service].splitlines()
            if line and not line.startswith(("#", " "))
        ]
        assert instructions[0] == "FROM"
        assert instructions.count("RUN") == 1
        assert instructions[-1] == "CMD"
        assert set(instructions) <= {"FROM", "ENV", "RUN", "EXPOSE", "CMD"}, instructions

    def test_the_builder_copies_both_build_scripts_into_the_services_directory(self) -> None:
        builder = _SERVICE_DOCKERFILE_STAGES["builder"][1]
        copy = _COPY_BUILD_SCRIPTS.search(builder)
        assert copy and copy["service"], (
            "the builder must COPY build_scratch_rootfs.py and runtime_smoke.py together "
            "into /opt/build/${SERVICE}/"
        )
        assert 'RUN python "/opt/build/${SERVICE}/build_scratch_rootfs.py"' in builder

    def test_service_is_declared_after_the_layers_every_service_shares(self) -> None:
        """The security patch and the lock copy stay one cache entry for every image."""
        builder = _SERVICE_DOCKERFILE_STAGES["builder"][1]
        assert builder.count("ARG SERVICE\n") == 1
        shared, _, per_service = builder.partition("ARG SERVICE\n")
        assert "apt-get upgrade -y" in shared
        assert "COPY pyproject.toml requirements-lock.txt ./" in shared
        instructions = [line for line in shared.splitlines() if not line.startswith("#")]
        assert not [line for line in instructions if "SERVICE" in line], instructions
        assert per_service.startswith("RUN python -c ")


_ROOTFS_RUN = re.compile(
    r'^RUN python "?/opt/build/(?:\$\{SERVICE\}/)?build_scratch_rootfs\.py"?'
    r"(?P<trees>(?: /app/[a-z_]+)*)$",
    re.MULTILINE,
)
_COPY_APP_TREE = re.compile(r"^COPY (?P<tree>[a-z_]+)/ \./(?P=tree)/$", re.MULTILINE)
#: Every Dockerfile that assembles a scratch rootfs: the service Dockerfile and
#: the root images that reuse the build (the dashboard).
_ROOTFS_DOCKERFILES = [
    path
    for path in [SERVICE_DOCKERFILE_PATH, *sorted(REPO_ROOT.glob("Dockerfile.*"))]
    if _COPY_BUILD_SCRIPTS.search(path.read_text(encoding="utf-8"))
]


class TestRootfsApplicationTreeWiring:
    def test_the_dashboard_image_assembles_a_rootfs_like_the_services(self) -> None:
        names = {path.name for path in _ROOTFS_DOCKERFILES}
        assert names == {SERVICE_DOCKERFILE_PATH.name, "Dockerfile.dashboard"}

    @pytest.mark.parametrize("dockerfile", _ROOTFS_DOCKERFILES, ids=lambda p: p.name)
    def test_the_staged_trees_are_the_trees_the_builder_copies(
        self, dockerfile: Path, rootfs_mod: ModuleType
    ) -> None:
        """A tree copied but not named would be missing from the runtime image."""
        text = dockerfile.read_text(encoding="utf-8")
        run = _ROOTFS_RUN.search(text)
        assert run, f"{dockerfile.name}: build_scratch_rootfs.py RUN not found"
        staged = run.group("trees").split() or [str(rootfs_mod.APP_TREE)]
        # The builder stage's WORKDIR, which ``COPY <tree>/ ./<tree>/`` lands under.
        workdir = re.search(r"^WORKDIR (\S+)$", text, re.MULTILINE)
        assert workdir and workdir.group(1) == "/app", f"{dockerfile.name}: builder WORKDIR"
        copied = [f"/app/{match.group('tree')}" for match in _COPY_APP_TREE.finditer(text)]
        assert staged == copied, f"{dockerfile.name}: stages {staged} but copies {copied}"


# ---------------------------------------------------------------------------
# Tracing drift guards: the Dockerfiles that pass --tracing and the image-*
# groups must follow gco/services/tracing.py (whose deferred imports the
# smoke derives from its source)
# ---------------------------------------------------------------------------

_TRACING_SOURCE = REPO_ROOT / "gco" / "services" / "tracing.py"


def _is_submodule(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        # The parent is a plain module, so ``name`` is one of its attributes.
        return False


def _lazy_third_party_imports(smoke: ModuleType) -> set[str]:
    """Third-party modules tracing.py imports inside functions, as they load.

    The smoke's own derivation, so this guard and the image build agree on
    what the tracing stack is. ``from package import name`` counts as
    ``package.name`` when that is a submodule and as ``package`` otherwise.
    Standard-library and first-party (``gco``) modules are left out: the
    image always has them.
    """
    modules: set[str] = set()
    source = _TRACING_SOURCE.read_text(encoding="utf-8")
    for module, name in smoke.function_scope_imports(source, "gco.services"):
        submodule = f"{module}.{name}"
        modules.add(submodule if name and _is_submodule(submodule) else module)
    return {
        name for name in modules if name.partition(".")[0] not in sys.stdlib_module_names | {"gco"}
    }


def _distribution_of(module: str) -> str:
    """Canonical name of the installed distribution whose files hold ``module``."""
    spec = importlib.util.find_spec(module)
    assert spec is not None and spec.origin is not None, module
    origin = Path(spec.origin).resolve()
    top_level = module.partition(".")[0]
    for name in importlib.metadata.packages_distributions().get(top_level, []):
        distribution = importlib.metadata.distribution(name)
        root = Path(str(distribution.locate_file(""))).resolve()
        if not origin.is_relative_to(root):
            continue
        relative = origin.relative_to(root).as_posix()
        if any(str(file) == relative for file in distribution.files or ()):
            return canonicalize_name(name)
    raise AssertionError(f"no installed distribution ships {module} ({origin})")


def _configures_tracing(entry_module: str) -> bool:
    """Whether the entry module calls ``configure_tracing`` (it traces)."""
    source = (REPO_ROOT / (entry_module.replace(".", "/") + ".py")).read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            called = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if called == "configure_tracing":
                return True
    return False


def _smoke_runs() -> dict[str, re.Match[str]]:
    runs: dict[str, re.Match[str]] = {}
    for service, text in SERVICE_STAGES.items():
        smoke = _SMOKE_RUN.search(text)
        assert smoke, f"{service}: bind-mounted runtime smoke RUN not found"
        runs[service] = smoke
    return runs


class TestTracingSmokeContract:
    def test_smoke_traces_exactly_the_services_that_configure_tracing(self) -> None:
        runs = _smoke_runs()
        traced = {service for service, smoke in runs.items() if smoke.group(3)}
        configured = {
            service for service, smoke in runs.items() if _configures_tracing(smoke.group(2))
        }
        assert traced == configured, (
            "runtime_smoke.py --tracing must be passed by exactly the images whose entry "
            f"module calls configure_tracing: flag={sorted(traced)}, "
            f"configure_tracing={sorted(configured)}"
        )
        # Guards the regex and the AST walk: neither side may be vacuous.
        assert traced
        assert traced != set(runs)

    def test_traced_image_groups_declare_every_distribution_tracing_imports(
        self, smoke_mod: ModuleType
    ) -> None:
        groups = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
            "project"
        ]["optional-dependencies"]
        required = {_distribution_of(name) for name in _lazy_third_party_imports(smoke_mod)}
        assert {"httpx2", "opentelemetry-sdk", "protobuf"} <= required, required
        for service, smoke in _smoke_runs().items():
            declared = {
                canonicalize_name(Requirement(spec).name) for spec in groups[f"image-{service}"]
            }
            if smoke.group(3):
                missing = sorted(required - declared)
                assert not missing, (
                    f"image-{service} traces but does not declare what "
                    f"gco/services/tracing.py imports: {missing}"
                )
            else:
                shipped = sorted(name for name in declared if name.startswith("opentelemetry-"))
                assert not shipped, f"image-{service} does not trace but ships {shipped}"


# ---------------------------------------------------------------------------
# Service images must never import synth-only code
# ---------------------------------------------------------------------------


class TestServiceEntryModulesShipWithoutStacks:
    """Every service image's smoke entry module must import without gco.stacks.

    The CDK service-image assets exclude ``gco/stacks/**`` from their build
    context (``_SERVICE_IMAGE_COMMON_EXCLUDES``: synth-only code must never
    rebuild service images), so any import of ``gco.stacks`` from a service
    module passes every offline test and then fails the distroless runtime
    smoke at deploy time — observed live when the resource-governance
    defaults briefly lived under ``gco.stacks.constants`` (run
    ex241-85d0ae2f). This walk is the offline mirror of that build gate:
    statically follow every gco-internal import reachable from each
    service stage's declared entry module and reject the walk if it reaches
    ``gco.stacks``. Runtime-shared values belong in top-level modules such
    as ``gco.resource_governance``.
    """

    _SMOKE_ENTRY = re.compile(r'runtime_smoke\.py",\s*"(gco\.[a-z_.]+)"')

    @staticmethod
    def _module_file(name: str) -> Path | None:
        relative = Path(*name.split("."))
        for candidate in (
            REPO_ROOT / relative.with_suffix(".py"),
            REPO_ROOT / relative / "__init__.py",
        ):
            if candidate.is_file():
                return candidate
        return None

    @classmethod
    def _gco_imports(cls, module: str, source: str) -> set[str]:
        """Every gco-internal module name ``module`` imports (runtime only)."""
        import ast

        tree = ast.parse(source)
        type_checking_nodes: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.If):
                test = node.test
                name = getattr(test, "id", getattr(test, "attr", ""))
                if name == "TYPE_CHECKING":
                    for child in ast.walk(node):
                        type_checking_nodes.add(id(child))
        found: set[str] = set()
        for node in ast.walk(tree):
            if id(node) in type_checking_nodes:
                continue
            if isinstance(node, ast.Import):
                found.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    package_parts = module.split(".")[: -node.level]
                    base = ".".join([*package_parts, node.module] if node.module else package_parts)
                else:
                    base = node.module or ""
                if base:
                    found.add(base)
                    # `from pkg import sub` may bind a submodule, not an attr.
                    for alias in node.names:
                        if cls._module_file(f"{base}.{alias.name}"):
                            found.add(f"{base}.{alias.name}")
        return {name for name in found if name == "gco" or name.startswith("gco.")}

    def _reachable_gco_modules(self, entry: str) -> set[str]:
        seen: set[str] = set()
        frontier = [entry]
        while frontier:
            module = frontier.pop()
            if module in seen:
                continue
            seen.add(module)
            path = self._module_file(module)
            if path is None:
                continue
            for imported in self._gco_imports(module, path.read_text(encoding="utf-8")):
                if imported not in seen:
                    frontier.append(imported)
                # Importing gco.a.b also imports packages gco and gco.a.
                parts = imported.split(".")
                for end in range(1, len(parts)):
                    parent = ".".join(parts[:end])
                    if parent not in seen:
                        frontier.append(parent)
        return seen

    def _entry_modules(self) -> dict[str, str]:
        entries: dict[str, str] = {}
        for service, text in SERVICE_STAGES.items():
            match = self._SMOKE_ENTRY.search(text)
            if match:
                entries[service] = match.group(1)
        return entries

    def test_every_service_stage_declares_a_smoke_entry(self) -> None:
        entries = self._entry_modules()
        assert sorted(entries) == sorted(SERVICE_STAGES)
        for service, entry in entries.items():
            assert self._module_file(entry) is not None, (
                f"{service} smoke-tests {entry}, which does not exist"
            )

    def test_no_entry_module_reaches_gco_stacks(self) -> None:
        violations: dict[str, list[str]] = {}
        for service, entry in self._entry_modules().items():
            reached = self._reachable_gco_modules(entry)
            stacks = sorted(
                name for name in reached if name == "gco.stacks" or name.startswith("gco.stacks.")
            )
            if stacks:
                violations[f"{service} ({entry})"] = stacks
        assert not violations, (
            "service entry modules transitively import synth-only gco.stacks "
            f"(excluded from their image build context): {violations}"
        )

    def test_walk_actually_traverses_transitive_imports(self) -> None:
        # Sanity: the manifest-api entry must reach the processor module and
        # the shared runtime governance module through the walk; an
        # accidentally inert walker would make the guard above vacuous.
        reached = self._reachable_gco_modules("gco.services.manifest_api")
        assert "gco.services.manifest_processor" in reached
        assert "gco.resource_governance" in reached
