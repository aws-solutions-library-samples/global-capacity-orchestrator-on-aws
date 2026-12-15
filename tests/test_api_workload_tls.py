"""Contracts for TLS re-encryption from the regional ALB to GCO API pods.
TLS-only ALB target contracts for health-monitor, manifest-processor, and
inference-proxy: same-image proxy termination and forwarding, in-place
certificate rotation (same listener before and after, established streams
untouched, SNI-less and SNI handshakes both served the rotated leaf,
fail-closed before activation), loopback-only application listeners,
sidecar-scoped key mounts and credentials, `ca.crt`-only CA mounts for the two
applications that are in-cluster HTTPS clients (manifest-processor,
inference-proxy), fixed health/manifest TLS resource profiles, inference-only
autoscaling token scope, HTTPS probes/Services, PodMonitors that verify each
leaf against the internal CA with the Service `serverName`, leaves issued by
the `gco-internal-ca` ClusterIssuer with the four Service DNS forms, Gateway
target protocol/ports, the listener's TLS 1.3-only post-quantum security
policy, and NetworkPolicy ingress on 8443.
"""

from __future__ import annotations

import asyncio
import re
import ssl
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from gco.services.tls_proxy import (
    DEFAULT_CERT_FILE,
    DEFAULT_KEY_FILE,
    TLS_CERT_FILE_ENV,
    TLS_KEY_FILE_ENV,
    ProxyConfig,
    TlsProxy,
    _keypair_digest,
    load_proxy_config,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_MANIFEST_DIR = _REPO_ROOT / "lambda" / "kubectl-applier-simple" / "manifests"
_API_WORKLOADS = {
    "30-health-monitor.yaml": ("health-monitor", "health-monitor-tls"),
    "31-manifest-processor.yaml": ("manifest-processor", "manifest-processor-tls"),
    "33-inference-proxy.yaml": ("inference-proxy", "inference-proxy-tls"),
}
#: API applications that are themselves clients of an internal HTTPS hop.
_INTERNAL_HTTPS_CLIENTS = {"manifest-processor", "inference-proxy"}


def _documents(filename: str) -> list[dict]:
    text = (_MANIFEST_DIR / filename).read_text(encoding="utf-8")
    rendered = text.replace("{{INFERENCE_PROXY_TLS_CPU_REQUEST}}", "100m").replace(
        "{{INFERENCE_PROXY_TLS_CPU_TARGET_UTILIZATION}}", "70"
    )
    rendered = re.sub(r"\{\{[A-Z0-9_]+\}\}", "test-value", rendered)
    return [document for document in yaml.safe_load_all(rendered) if document]


def test_inference_tls_autoscaling_tokens_are_scoped_to_inference_proxy() -> None:
    """Health and manifest TLS resource profiles remain fixed and untokenized."""
    tokens = (
        "{{INFERENCE_PROXY_TLS_CPU_REQUEST}}",
        "{{INFERENCE_PROXY_TLS_CPU_TARGET_UTILIZATION}}",
    )
    inference_manifest = (_MANIFEST_DIR / "33-inference-proxy.yaml").read_text(encoding="utf-8")
    assert all(inference_manifest.count(token) == 1 for token in tokens)

    for filename in ("30-health-monitor.yaml", "31-manifest-processor.yaml"):
        manifest = (_MANIFEST_DIR / filename).read_text(encoding="utf-8")
        assert all(token not in manifest for token in tokens)


def _proxy_config(tmp_path: Path) -> ProxyConfig:
    return ProxyConfig(
        host="127.0.0.1",
        port=8443,
        upstream_host="127.0.0.1",
        upstream_port=9000,
        cert_file=tmp_path / "tls.crt",
        key_file=tmp_path / "tls.key",
        poll_seconds=0,
        graceful_shutdown_seconds=1,
    )


def _write_test_keypair(config: ProxyConfig, common_name: str = "localhost") -> str:
    key = ec.generate_private_key(ec.SECP384R1())
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA384())
    )
    config.cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    config.key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return certificate.fingerprint(hashes.SHA256()).hex()


def test_tls_proxy_defaults_are_tls_only(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        TLS_CERT_FILE_ENV,
        TLS_KEY_FILE_ENV,
        "TLS_PROXY_PORT",
        "TLS_PROXY_UPSTREAM_PORT",
    ):
        monkeypatch.delenv(name, raising=False)

    config = load_proxy_config()

    assert config.port == 8443
    assert config.upstream_host == "127.0.0.1"
    assert config.upstream_port == 9000
    assert config.cert_file == Path(DEFAULT_CERT_FILE)
    assert config.key_file == Path(DEFAULT_KEY_FILE)
    assert not hasattr(config, "http_port")


def test_tls_proxy_fails_closed_when_projected_keypair_is_missing(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="does not reference a readable file"):
        _keypair_digest(_proxy_config(tmp_path))


@pytest.mark.asyncio
async def test_tls_proxy_terminates_tls_and_forwards_only_to_loopback(tmp_path: Path) -> None:
    async def echo(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        writer.write(await reader.read(1024))
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    upstream = await asyncio.start_server(echo, "127.0.0.1", 0)
    upstream_port = upstream.sockets[0].getsockname()[1]
    config = replace(_proxy_config(tmp_path), port=0, upstream_port=upstream_port)
    _write_test_keypair(config)
    proxy = TlsProxy(config)
    await proxy.start()
    assert proxy._server is not None
    tls_port = proxy._server.sockets[0].getsockname()[1]

    client_context = ssl.create_default_context()
    client_context.check_hostname = False
    client_context.verify_mode = ssl.CERT_NONE
    reader, writer = await asyncio.open_connection(
        "127.0.0.1",
        tls_port,
        ssl=client_context,
        server_hostname="localhost",
    )
    writer.write(b"encrypted-hop")
    await writer.drain()
    assert await reader.read(1024) == b"encrypted-hop"
    writer.close()
    await writer.wait_closed()

    await proxy.shutdown()
    upstream.close()
    await upstream.wait_closed()


def _peer_leaf_fingerprint(writer: asyncio.StreamWriter) -> str:
    ssl_object = writer.get_extra_info("ssl_object")
    assert ssl_object is not None
    leaf = x509.load_der_x509_certificate(ssl_object.getpeercert(binary_form=True))
    return leaf.fingerprint(hashes.SHA256()).hex()


@pytest.mark.asyncio
async def test_real_certificate_rotation_preserves_stream_and_updates_new_handshake(
    tmp_path: Path,
) -> None:
    """A live stream survives rotation, the listener never rebinds, new peers see the new leaf."""

    async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(1024):
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    upstream = await asyncio.start_server(echo, "127.0.0.1", 0)
    upstream_port = upstream.sockets[0].getsockname()[1]
    config = replace(
        _proxy_config(tmp_path),
        port=0,
        upstream_port=upstream_port,
        poll_seconds=0.01,
    )
    first_fingerprint = _write_test_keypair(config, "rotation-a")
    proxy = TlsProxy(config)
    await proxy.start()
    listener = proxy._server
    assert listener is not None
    tls_port = listener.sockets[0].getsockname()[1]
    watcher = asyncio.create_task(proxy.watch_certificates())

    client_context = ssl.create_default_context()
    client_context.check_hostname = False
    client_context.verify_mode = ssl.CERT_NONE
    old_reader, old_writer = await asyncio.open_connection(
        "127.0.0.1",
        tls_port,
        ssl=client_context,
        server_hostname="localhost",
    )
    assert _peer_leaf_fingerprint(old_writer) == first_fingerprint
    old_writer.write(b"before-rotation")
    await old_writer.drain()
    assert await old_reader.readexactly(len(b"before-rotation")) == b"before-rotation"

    second_fingerprint = _write_test_keypair(config, "rotation-b")
    assert second_fingerprint != first_fingerprint
    rotated_digest = _keypair_digest(config)

    async def wait_for_watcher_rotation() -> None:
        while proxy._keypair_digest != rotated_digest:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait_for_watcher_rotation(), timeout=2)

    # Rotation swapped the active keypair in place: the very same listening
    # Server object is still bound, so there was no window in which a new
    # connection could have been refused.
    assert proxy._server is listener
    assert listener.is_serving()
    assert listener.sockets[0].getsockname()[1] == tls_port

    # The accepted TLS session keeps forwarding with the leaf it negotiated.
    old_writer.write(b"after-rotation")
    await old_writer.drain()
    assert await old_reader.readexactly(len(b"after-rotation")) == b"after-rotation"
    assert _peer_leaf_fingerprint(old_writer) == first_fingerprint

    # A new handshake without SNI -- the ALB connects to pod IPs and sends
    # none -- is routed to the rotated leaf ...
    no_sni_reader, no_sni_writer = await asyncio.open_connection(
        "127.0.0.1",
        tls_port,
        ssl=client_context,
    )
    assert _peer_leaf_fingerprint(no_sni_writer) == second_fingerprint
    no_sni_writer.write(b"new-handshake")
    await no_sni_writer.drain()
    assert await no_sni_reader.readexactly(len(b"new-handshake")) == b"new-handshake"

    # ... and so is one that does present a server name.
    sni_reader, sni_writer = await asyncio.open_connection(
        "127.0.0.1",
        tls_port,
        ssl=client_context,
        server_hostname="localhost",
    )
    assert _peer_leaf_fingerprint(sni_writer) == second_fingerprint
    sni_writer.write(b"named-handshake")
    await sni_writer.drain()
    assert await sni_reader.readexactly(len(b"named-handshake")) == b"named-handshake"

    for writer in (sni_writer, no_sni_writer, old_writer):
        writer.close()
        await writer.wait_closed()
    await proxy.shutdown()
    await asyncio.wait_for(watcher, timeout=1)
    upstream.close()
    await upstream.wait_closed()


@pytest.mark.asyncio
async def test_tls_proxy_fails_closed_before_the_projected_keypair_is_activated(
    tmp_path: Path,
) -> None:
    """Before start() the placeholder context holds no keypair, so no handshake can complete."""
    proxy = TlsProxy(_proxy_config(tmp_path))
    dispatcher = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    dispatcher.sni_callback = proxy._select_context
    listener = await asyncio.start_server(
        lambda _reader, _writer: None, "127.0.0.1", 0, ssl=dispatcher
    )
    tls_port = listener.sockets[0].getsockname()[1]

    client_context = ssl.create_default_context()
    client_context.check_hostname = False
    client_context.verify_mode = ssl.CERT_NONE
    # The server aborts the handshake (no certificate to offer); depending on
    # timing the client observes the TLS alert or the reset that follows it.
    with pytest.raises((ssl.SSLError, ConnectionResetError)):
        await asyncio.open_connection("127.0.0.1", tls_port, ssl=client_context)

    listener.close()
    await listener.wait_closed()


def test_tls_proxy_activates_rotated_keypair_without_touching_listener_or_streams(
    tmp_path: Path,
) -> None:
    proxy = TlsProxy(_proxy_config(tmp_path))
    listener = MagicMock()
    proxy._server = listener
    existing_connection = MagicMock()
    proxy._connections.add(existing_connection)
    rotated_context = MagicMock(spec=ssl.SSLContext)

    proxy.activate_keypair(rotated_context, "new-digest")

    listener.close.assert_not_called()
    assert proxy._server is listener
    assert proxy._active_context is rotated_context
    assert proxy._keypair_digest == "new-digest"
    assert proxy._connections == {existing_connection}

    handshake = MagicMock(spec=ssl.SSLObject)
    proxy._select_context(handshake, None, MagicMock(spec=ssl.SSLContext))
    assert handshake.context is rotated_context


@pytest.mark.parametrize(("filename", "identity"), _API_WORKLOADS.items())
def test_api_workload_uses_tls_only_sidecar_probe_and_service(
    filename: str,
    identity: tuple[str, str],
) -> None:
    app, secret_name = identity
    documents = _documents(filename)
    deployment = next(document for document in documents if document["kind"] == "Deployment")
    service = next(document for document in documents if document["kind"] == "Service")
    pod_spec = deployment["spec"]["template"]["spec"]
    containers = {container["name"]: container for container in pod_spec["containers"]}
    application = containers[app]
    tls_proxy = containers["api-tls-proxy"]

    assert application["ports"] == [{"name": "app-http", "containerPort": 9000, "protocol": "TCP"}]
    app_environment = {item["name"]: item.get("value") for item in application["env"]}
    assert app_environment["HOST"] == "127.0.0.1"
    assert app_environment["PORT"] == "9000"
    assert all(mount["name"] != "api-tls" for mount in application["volumeMounts"])

    assert tls_proxy["command"] == ["python", "-m", "gco.services.tls_proxy"]
    assert tls_proxy["ports"] == [{"name": "https", "containerPort": 8443, "protocol": "TCP"}]
    expected_proxy_resources = {
        "health-monitor": {
            "requests": {"cpu": "25m", "memory": "32Mi"},
            "limits": {"cpu": "100m", "memory": "128Mi"},
        },
        "manifest-processor": {
            "requests": {"cpu": "25m", "memory": "32Mi"},
            "limits": {"cpu": "100m", "memory": "128Mi"},
        },
        "inference-proxy": {
            "requests": {"cpu": "100m", "memory": "128Mi"},
            "limits": {"cpu": "250m", "memory": "256Mi"},
        },
    }
    assert tls_proxy["resources"] == expected_proxy_resources[app]
    proxy_environment = {item["name"]: item.get("value") for item in tls_proxy["env"]}
    assert proxy_environment[TLS_CERT_FILE_ENV] == "/var/run/gco/tls/tls.crt"
    assert proxy_environment[TLS_KEY_FILE_ENV] == "/var/run/gco/tls/tls.key"
    assert proxy_environment["TLS_PROXY_UPSTREAM_PORT"] == "9000"
    # Both containers delay SIGTERM by the same bounded preStop window so the
    # endpoint can disappear from ALB before the TLS acceptor closes.
    assert tls_proxy["lifecycle"]["preStop"] == application["lifecycle"]["preStop"]
    pre_stop_code = tls_proxy["lifecycle"]["preStop"]["exec"]["command"][2]
    pre_stop_match = re.fullmatch(r"import time; time\.sleep\((\d+)\)", pre_stop_code)
    assert pre_stop_match is not None
    shutdown_budget = int(pre_stop_match.group(1)) + int(
        proxy_environment["GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS"]
    )
    assert pod_spec["terminationGracePeriodSeconds"] > shutdown_budget

    for probe_name in ("startupProbe", "livenessProbe", "readinessProbe"):
        command = application[probe_name]["exec"]["command"]
        # A lean interpreter start (no site-packages scan, no environment) and
        # a bare-socket request to the loopback listener: the probe competes
        # with the server for the container's CPU, so it must stay cheap.
        assert command[:4] == ["python", "-I", "-S", "-c"]
        assert "socket.create_connection(('127.0.0.1',9000),3)" in command[4]
        assert "urllib" not in command[4]
    for probe_name in ("startupProbe", "livenessProbe"):
        assert tls_proxy[probe_name]["tcpSocket"] == {"port": "https"}
    readiness_request = tls_proxy["readinessProbe"]["httpGet"]
    assert readiness_request["port"] == "https"
    assert readiness_request["scheme"] == "HTTPS"

    annotations = deployment["spec"]["template"]["metadata"]["annotations"]
    assert annotations["eks.amazonaws.com/skip-containers"] == "api-tls-proxy"
    assert pod_spec["automountServiceAccountToken"] is False
    proxy_mount_names = {mount["name"] for mount in tls_proxy["volumeMounts"]}
    assert proxy_mount_names == {"api-tls"}
    application_mount_names = {mount["name"] for mount in application["volumeMounts"]}
    assert "aws-iam-token" in application_mount_names
    if app in {"health-monitor", "manifest-processor"}:
        assert "kubernetes-api-token" in application_mount_names
    else:
        assert "kubernetes-api-token" not in application_mount_names

    assert tls_proxy["volumeMounts"] == [
        {"name": "api-tls", "mountPath": "/var/run/gco/tls", "readOnly": True}
    ]
    tls_volume = next(item for item in pod_spec["volumes"] if item["name"] == "api-tls")
    assert tls_volume["secret"] == {"secretName": secret_name, "defaultMode": 0o440}

    # The applications that dial another in-cluster HTTPS hop (manifest
    # processor -> cost monitor, inference proxy -> model endpoints) trust the
    # internal CA from their own leaf Secret: a separate volume projecting
    # only ca.crt, so the application container never sees tls.key.
    volumes = {item["name"]: item for item in pod_spec["volumes"]}
    if app in _INTERNAL_HTTPS_CLIENTS:
        assert volumes["internal-ca"]["secret"] == {
            "secretName": secret_name,
            "items": [{"key": "ca.crt", "path": "ca.crt"}],
            "defaultMode": 0o440,
        }
        assert {
            "name": "internal-ca",
            "mountPath": "/var/run/gco/ca",
            "readOnly": True,
        } in application["volumeMounts"]
        assert app_environment["GCO_INTERNAL_CA_FILE"] == "/var/run/gco/ca/ca.crt"
        assert "internal-ca" not in proxy_mount_names
    else:
        assert "internal-ca" not in volumes
        assert "GCO_INTERNAL_CA_FILE" not in app_environment

    assert service["metadata"]["name"] == app
    # Keep the named targetPort: the AWS controller may represent it with a
    # target-group-wide port-1 sentinel while registering every pod on 8443.
    # Live validation checks those per-target registrations, not the sentinel.
    assert service["spec"]["ports"] == [
        {"port": 443, "targetPort": "https", "protocol": "TCP", "name": "https"}
    ]


def test_cert_manager_issues_one_rotating_ecdsa_leaf_per_api_workload() -> None:
    """Each ALB-facing API leaf is signed by the internal CA, not by itself.

    The full chain (bootstrap issuer, CA, every other leaf) is pinned in
    tests/test_internal_tls_manifests.py.
    """
    documents = _documents("post-helm-api-workload-certificates.yaml")
    assert not [document for document in documents if document["kind"] == "Issuer"]
    certificates = {
        document["metadata"]["name"]: document
        for document in documents
        if document["kind"] == "Certificate"
    }

    assert {secret_name for _app, secret_name in _API_WORKLOADS.values()} <= set(certificates)
    for app, name in _API_WORKLOADS.values():
        spec = certificates[name]["spec"]
        assert certificates[name]["metadata"]["namespace"] == "gco-system"
        assert spec["secretName"] == name
        assert spec["privateKey"] == {
            "algorithm": "ECDSA",
            "encoding": "PKCS8",
            "size": 384,
            "rotationPolicy": "Always",
        }
        assert spec["issuerRef"] == {
            "name": "gco-internal-ca",
            "kind": "ClusterIssuer",
            "group": "cert-manager.io",
        }
        assert spec["dnsNames"] == [
            app,
            f"{app}.gco-system",
            f"{app}.gco-system.svc",
            f"{app}.gco-system.svc.cluster.local",
        ]


def test_gateway_reencrypts_to_https_service_ports() -> None:
    documents = _documents("post-helm-gateway.yaml")
    target_groups = [
        document for document in documents if document["kind"] == "TargetGroupConfiguration"
    ]
    default_target_group = next(
        document
        for document in target_groups
        if document["metadata"]["name"] == "gco-default-target-group"
    )
    service_target_groups = {
        document["spec"]["targetReference"]["name"]: document
        for document in target_groups
        if "targetReference" in document["spec"]
    }
    route = next(document for document in documents if document["kind"] == "HTTPRoute")
    default = default_target_group["spec"]["defaultConfiguration"]

    assert default["targetType"] == "ip"
    assert default["protocol"] == "HTTPS"
    assert default["healthCheckConfig"]["healthCheckProtocol"] == "HTTPS"
    assert default["healthCheckConfig"]["healthCheckPath"] == "/healthz"
    assert set(service_target_groups) == {
        "health-monitor",
        "manifest-processor",
        "inference-proxy",
    }
    for backend, configuration in service_target_groups.items():
        assert configuration["spec"]["defaultConfiguration"]["tags"] == {"gco.aws/backend": backend}
    assert {
        backend["port"] for rule in route["spec"]["rules"] for backend in rule["backendRefs"]
    } == {443}


def test_gateway_listener_is_tls_13_only_with_post_quantum_key_exchange() -> None:
    """One HTTPS listener, on the policy the live validation requires of the load balancer.

    The policy name says what it does: ``TLS13-1-3`` accepts TLS 1.3 and
    nothing older, and ``PQ`` prefers the hybrid ML-KEM key exchange groups.
    """
    from scripts.live_release_validation.checks.alb_tls import LISTENER_SSL_POLICY

    (configuration,) = [
        document
        for document in _documents("post-helm-gateway.yaml")
        if document["kind"] == "LoadBalancerConfiguration"
    ]

    assert configuration["spec"]["listenerConfigurations"] == [
        {
            "protocolPort": "HTTPS:443",
            "defaultCertificate": "test-value",
            "sslPolicy": "ELBSecurityPolicy-TLS13-1-3-PQ-2025-09",
        }
    ]
    assert LISTENER_SSL_POLICY == "ELBSecurityPolicy-TLS13-1-3-PQ-2025-09"


def test_api_podmonitors_scrape_over_encrypted_transport() -> None:
    documents = _documents("post-helm-monitoring-servicemonitors.yaml")
    monitors = {
        document["spec"]["selector"]["matchLabels"].get("app"): document
        for document in documents
        if document["kind"] == "PodMonitor"
    }

    for app, _secret_name in _API_WORKLOADS.values():
        endpoint = monitors[app]["spec"]["podMetricsEndpoints"][0]
        assert endpoint["port"] == "https"
        assert endpoint["scheme"] == "https"
        # Verified, not merely encrypted: the internal CA from the monitoring
        # namespace's trust leaf, and the Service name the pod's leaf carries
        # (Prometheus dials pod IPs, so the name has to be supplied).
        assert endpoint["tlsConfig"] == {
            "ca": {"secret": {"name": "gco-monitoring-trust", "key": "ca.crt"}},
            "serverName": f"{app}.gco-system.svc",
        }


def test_alb_network_policies_expose_only_the_tls_proxy_port() -> None:
    documents = _documents("03-network-policies.yaml")
    policies = {
        document["metadata"]["name"]: document
        for document in documents
        if document["kind"] == "NetworkPolicy"
    }

    for app, _secret_name in _API_WORKLOADS.values():
        policy = policies[f"allow-alb-to-{app}"]
        assert policy["spec"]["ingress"] == [{"ports": [{"protocol": "TCP", "port": 8443}]}]


def test_api_service_accounts_disable_ambient_kubernetes_tokens() -> None:
    documents = _documents("02-rbac.yaml")
    service_accounts = {
        document["metadata"]["name"]: document
        for document in documents
        if document["kind"] == "ServiceAccount"
    }

    for name in (
        "gco-health-monitor-sa",
        "gco-manifest-processor-sa",
        "gco-inference-proxy-sa",
    ):
        assert service_accounts[name]["automountServiceAccountToken"] is False
