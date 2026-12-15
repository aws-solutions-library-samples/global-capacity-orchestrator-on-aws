"""Tests for ``.github/scripts/check_tls_key_exchange.py``, the check that a TLS
client offers post-quantum key exchange.

CI runs the script on stdin inside the Lambda Python base image (with the
``openssl.cnf`` the proxy Lambdas ship) and inside a service image, and it
fails unless a TLS 1.3 client sends an X25519MLKEM768 key share. Covered here:
the ClientHello parser against records built field by field (versions, groups
and key shares read back, an absent extension as an empty tuple, a truncated
record, a record that is not a handshake and a handshake that is not a
ClientHello refused); ``client_hello`` against real contexts (TLS 1.3 only
offers exactly that version, a TLS 1.2 floor offers both, a TLS 1.2 ceiling
sends no supported_versions at all, every key share is one of the offered
groups); the verdict and its messages with the reader stubbed; the script run
from stdin by a fresh interpreter, as CI runs it; and the two CI steps
themselves, read from the workflow.
"""

from __future__ import annotations

import ssl
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests._tls_client_hello import (
    OPENSSL_HAS_ML_KEM,
    SCRIPT,
    SECP384R1,
    TLS_1_2,
    TLS_1_3,
    X25519,
    X25519MLKEM768,
    check_tls_key_exchange,
    client_hello,
)

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "integration-tests.yml"


def _vector(payload: bytes, length_bytes: int) -> bytes:
    return len(payload).to_bytes(length_bytes, "big") + payload


def _numbers(values: list[int]) -> bytes:
    return b"".join(value.to_bytes(2, "big") for value in values)


def _record(
    *,
    versions: list[int] | None = None,
    groups: list[int] | None = None,
    key_shares: list[int] | None = None,
    record_type: int = 22,
    handshake_type: int = 1,
) -> bytes:
    """A TLS record holding a ClientHello with the given extensions."""
    extensions = b""
    if versions is not None:
        extensions += (43).to_bytes(2, "big") + _vector(_vector(_numbers(versions), 1), 2)
    if groups is not None:
        extensions += (10).to_bytes(2, "big") + _vector(_vector(_numbers(groups), 2), 2)
    if key_shares is not None:
        entries = b"".join(
            group.to_bytes(2, "big") + _vector(b"\x01" * 32, 2) for group in key_shares
        )
        extensions += (51).to_bytes(2, "big") + _vector(_vector(entries, 2), 2)
    # An extension the parser has no use for (server_name) sits between them.
    extensions += (0).to_bytes(2, "big") + _vector(b"ignored", 2)
    hello = (
        b"\x03\x03"  # legacy_version
        + b"\x00" * 32  # random
        + _vector(b"\x07" * 32, 1)  # legacy_session_id
        + _vector(_numbers([0x1302, 0x1301]), 2)  # cipher_suites
        + _vector(b"\x00", 1)  # legacy_compression_methods
        + _vector(extensions, 2)
    )
    handshake = bytes([handshake_type]) + _vector(hello, 3)
    return bytes([record_type]) + b"\x03\x01" + _vector(handshake, 2)


class TestParseClientHello:
    def test_versions_groups_and_key_shares_are_read_back(self) -> None:
        hello = check_tls_key_exchange.parse_client_hello(
            _record(
                versions=[TLS_1_3, TLS_1_2],
                groups=[X25519MLKEM768, X25519, SECP384R1],
                key_shares=[X25519MLKEM768, X25519],
            )
        )

        assert hello == check_tls_key_exchange.ClientHello(
            versions=(TLS_1_3, TLS_1_2),
            groups=(X25519MLKEM768, X25519, SECP384R1),
            key_shares=(X25519MLKEM768, X25519),
        )

    def test_an_absent_extension_is_an_empty_tuple(self) -> None:
        hello = check_tls_key_exchange.parse_client_hello(_record())

        assert hello == check_tls_key_exchange.ClientHello((), (), ())

    @pytest.mark.parametrize(
        ("record", "message"),
        [
            (b"", "truncated TLS ClientHello"),
            (_record(versions=[TLS_1_3])[:-3], "truncated TLS ClientHello"),
            (_record(record_type=23), "not a TLS handshake record"),
            (_record(handshake_type=2), "not a TLS ClientHello"),
        ],
        ids=("empty", "cut-short", "application-data", "server-hello"),
    )
    def test_anything_else_is_refused(self, record: bytes, message: str) -> None:
        with pytest.raises(ValueError, match=message):
            check_tls_key_exchange.parse_client_hello(record)


def _context(
    minimum: ssl.TLSVersion, maximum: ssl.TLSVersion = ssl.TLSVersion.TLSv1_3
) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = minimum
    context.maximum_version = maximum
    return context


class TestClientHello:
    def test_a_tls_13_floor_offers_no_older_version(self) -> None:
        hello = client_hello(_context(ssl.TLSVersion.TLSv1_3))

        assert hello.versions == (TLS_1_3,)
        assert hello.key_shares
        assert set(hello.key_shares) <= set(hello.groups)

    def test_a_tls_12_floor_offers_both_versions(self) -> None:
        assert client_hello(_context(ssl.TLSVersion.TLSv1_2)).versions == (TLS_1_3, TLS_1_2)

    def test_a_tls_12_ceiling_sends_no_supported_versions(self) -> None:
        hello = client_hello(_context(ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_2))

        assert hello.versions == ()
        assert hello.key_shares == ()

    @pytest.mark.skipif(not OPENSSL_HAS_ML_KEM, reason="ML-KEM groups arrive with OpenSSL 3.5")
    def test_openssl_35_sends_the_hybrid_key_share_first(self) -> None:
        """Stock OpenSSL 3.5 defaults, which the service images run on."""
        hello = client_hello(_context(ssl.TLSVersion.TLSv1_3))

        assert hello.key_shares[:2] == (X25519MLKEM768, X25519)


class TestVerdict:
    @staticmethod
    def _stub(monkeypatch: pytest.MonkeyPatch, key_shares: tuple[int, ...]) -> list[ssl.SSLContext]:
        contexts: list[ssl.SSLContext] = []

        def reader(context: ssl.SSLContext) -> Any:
            contexts.append(context)
            return check_tls_key_exchange.ClientHello((TLS_1_3,), key_shares, key_shares)

        monkeypatch.setattr(check_tls_key_exchange, "client_hello", reader)
        return contexts

    def test_a_hybrid_key_share_passes(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        contexts = self._stub(monkeypatch, (X25519MLKEM768, X25519))

        assert check_tls_key_exchange.main() == 0

        captured = capsys.readouterr()
        assert captured.out == (
            f"{ssl.OPENSSL_VERSION}: a TLS 1.3 client sends key shares for 0x11ec, 0x001d\n"
        )
        assert captured.err == ""
        # The context it read is a client that accepts nothing below TLS 1.3.
        (context,) = contexts
        assert context.minimum_version == ssl.TLSVersion.TLSv1_3

    def test_only_classical_key_shares_fail(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._stub(monkeypatch, (X25519,))

        assert check_tls_key_exchange.main() == 1

        captured = capsys.readouterr()
        assert "sends key shares for 0x001d\n" in captured.out
        assert "error: no X25519MLKEM768 (0x11ec) key share." in captured.err

    def test_ci_runs_the_script_from_stdin(self) -> None:
        """``docker run -i <image> python3 - < script``: no file, no arguments."""
        with SCRIPT.open("rb") as script:
            # nosemgrep: dangerous-subprocess-use-audit - fixed argv, no shell
            completed = subprocess.run(
                [sys.executable, "-"],
                stdin=script,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )

        expected = X25519MLKEM768 in client_hello(_context(ssl.TLSVersion.TLSv1_3)).key_shares
        assert completed.returncode == (0 if expected else 1), completed.stderr
        assert completed.stdout.startswith(f"{ssl.OPENSSL_VERSION}: a TLS 1.3 client sends")


def _steps_running_the_check() -> dict[str, dict[str, Any]]:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return {
        job["name"]: step
        for job in workflow["jobs"].values()
        for step in job["steps"]
        if "check_tls_key_exchange.py" in str(step.get("run", ""))
    }


class TestCiSteps:
    def test_the_check_runs_in_the_lambda_image_and_in_a_service_image(self) -> None:
        assert sorted(_steps_running_the_check()) == [
            "integration:docker:inference-proxy",
            "integration:lambda:imports",
        ]

    def test_the_lambda_step_runs_each_function_with_the_settings_it_ships(self) -> None:
        """The Lambda runtime offers the group only with the openssl.cnf a function ships."""
        from gco.lambda_shared_sources import LAMBDA_SHARED_SOURCE_TARGETS
        from gco.stacks.constants import LAMBDA_OPENSSL_CONF

        run = _steps_running_the_check()["integration:lambda:imports"]["run"]

        shippers = sorted(
            Path(copy).parent.name
            for copy in LAMBDA_SHARED_SOURCE_TARGETS["lambda/tls-shared/openssl.cnf"]
        )
        assert shippers == ["api-gateway-proxy", "cross-region-aggregator", "regional-api-proxy"]
        assert f"for function in {' '.join(shippers)}; do" in run
        assert '-v "${PWD}/lambda/${function}:/var/task:ro"' in run
        assert f"-e OPENSSL_CONF={LAMBDA_OPENSSL_CONF}" in run
        assert "--network none" in run
        assert (
            '--entrypoint python3 "${image}" - < .github/scripts/check_tls_key_exchange.py' in run
        )

    def test_the_service_step_uses_the_image_as_built(self) -> None:
        """No OPENSSL_CONF: the service runtime's own OpenSSL has to offer the group."""
        run = _steps_running_the_check()["integration:docker:inference-proxy"]["run"]

        assert "OPENSSL_CONF" not in run
        assert "docker run --rm -i --network none inference-proxy:ci" in run
        assert "python - < .github/scripts/check_tls_key_exchange.py" in run
