#!/usr/bin/env python3
"""Check that this interpreter's TLS client offers post-quantum key exchange.

GCO's TLS clients (the proxy Lambdas and the services' in-cluster clients) do
not name key exchange groups; Python gains that API in 3.15. They rely on the
OpenSSL they run on, which from 3.5 sends an X25519MLKEM768 key share in every
TLS 1.3 ClientHello. That is the hybrid post-quantum group the Gateway
listener's security policy prefers. An image built on an older OpenSSL would
still connect, on a classical group, and nothing would say so.

This script reads, in memory, the ClientHello a TLS 1.3 client context writes
and fails unless it carries that key share. CI runs it on stdin inside the
Lambda Python base image and inside a service image, so it uses only the
standard library::

    docker run --rm -i <image> python3 - < .github/scripts/check_tls_key_exchange.py

``client_hello`` is also how the unit tests read the protocol versions and
groups that GCO's own client contexts offer.
"""

from __future__ import annotations

import contextlib
import ssl
import sys
from dataclasses import dataclass

TLS_1_2 = 0x0303
TLS_1_3 = 0x0304
#: IANA TLS Supported Groups: X25519 with ML-KEM-768, the hybrid group
#: OpenSSL 3.5 and later offer first.
X25519MLKEM768 = 0x11EC

_HANDSHAKE_RECORD = 22
_CLIENT_HELLO = 1
_SUPPORTED_GROUPS = 10
_SUPPORTED_VERSIONS = 43
_KEY_SHARE = 51


@dataclass(frozen=True)
class ClientHello:
    """What a TLS client offers in its first message.

    ``versions`` is empty when the client offers TLS 1.2 at most: the
    supported_versions extension exists only for TLS 1.3. ``key_shares`` are
    the groups the client sent a public key for, a subset of ``groups``.
    """

    versions: tuple[int, ...]
    groups: tuple[int, ...]
    key_shares: tuple[int, ...]


def _take(data: bytes, offset: int, size: int) -> tuple[bytes, int]:
    end = offset + size
    if end > len(data):
        raise ValueError("truncated TLS ClientHello")
    return data[offset:end], end


def _vector(data: bytes, offset: int, length_bytes: int) -> tuple[bytes, int]:
    """Read a TLS vector: a big-endian length of ``length_bytes``, then that many bytes."""
    prefix, offset = _take(data, offset, length_bytes)
    return _take(data, offset, int.from_bytes(prefix, "big"))


def _numbers(data: bytes) -> tuple[int, ...]:
    return tuple(int.from_bytes(data[index : index + 2], "big") for index in range(0, len(data), 2))


def parse_client_hello(record: bytes) -> ClientHello:
    """Parse the TLS record that carries a ClientHello (RFC 8446, section 4.1.2)."""
    header, offset = _take(record, 0, 5)
    if header[0] != _HANDSHAKE_RECORD:
        raise ValueError("not a TLS handshake record")
    handshake, _ = _take(record, offset, int.from_bytes(header[3:5], "big"))
    if handshake[:1] != bytes([_CLIENT_HELLO]):
        raise ValueError("not a TLS ClientHello")
    hello, _ = _vector(handshake, 1, 3)
    offset = 2 + 32  # legacy_version and random
    _, offset = _vector(hello, offset, 1)  # legacy_session_id
    _, offset = _vector(hello, offset, 2)  # cipher_suites
    _, offset = _vector(hello, offset, 1)  # legacy_compression_methods
    extensions, _ = _vector(hello, offset, 2)
    found: dict[int, bytes] = {}
    offset = 0
    while offset < len(extensions):
        kind, offset = _take(extensions, offset, 2)
        found[int.from_bytes(kind, "big")], offset = _vector(extensions, offset, 2)
    versions = groups = b""
    if _SUPPORTED_VERSIONS in found:
        versions, _ = _vector(found[_SUPPORTED_VERSIONS], 0, 1)
    if _SUPPORTED_GROUPS in found:
        groups, _ = _vector(found[_SUPPORTED_GROUPS], 0, 2)
    key_shares: list[int] = []
    if _KEY_SHARE in found:
        entries, _ = _vector(found[_KEY_SHARE], 0, 2)
        offset = 0
        while offset < len(entries):
            group, offset = _take(entries, offset, 2)
            _, offset = _vector(entries, offset, 2)  # the public key
            key_shares.append(int.from_bytes(group, "big"))
    return ClientHello(_numbers(versions), _numbers(groups), tuple(key_shares))


def client_hello(context: ssl.SSLContext, server_name: str = "client-hello.invalid") -> ClientHello:
    """Return the ClientHello ``context`` sends, without opening a connection.

    The handshake runs against two memory buffers. OpenSSL writes its
    ClientHello to the outgoing one and then stops, waiting for a server.
    """
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = context.wrap_bio(incoming, outgoing, server_hostname=server_name)
    with contextlib.suppress(ssl.SSLWantReadError):
        tls.do_handshake()
    return parse_client_hello(outgoing.read())


def main() -> int:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    hello = client_hello(context)
    shares = ", ".join(f"0x{group:04x}" for group in hello.key_shares)
    print(f"{ssl.OPENSSL_VERSION}: a TLS 1.3 client sends key shares for {shares}")
    if X25519MLKEM768 not in hello.key_shares:
        print(
            f"error: no X25519MLKEM768 (0x{X25519MLKEM768:04x}) key share. This OpenSSL does "
            "not offer hybrid post-quantum key exchange by default; OpenSSL 3.5 and later do.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
