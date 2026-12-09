from __future__ import annotations

import contextlib
import json
import socket
import ssl
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from services.installation_manager import candidate_api, candidate_executor, host_bootstrap
from services.installation_manager.candidate_api import create_app
from services.installation_manager.domain.operation_state import (
    Checkpoint,
    InstanceIdentity,
    OperationKind,
    OperationRequest,
    OperationStage,
    ReleasePin,
)
from services.installation_manager.infrastructure.operation_store import (
    FORMAT_VERSION,
    OperationStore,
)


def _server_tls(tmp_path, certificate_name):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, certificate_name)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=10))
        .not_valid_after(now + timedelta(minutes=10))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(certificate_name)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    certificate, private_key = tmp_path / "certificate.pem", tmp_path / "private.pem"
    certificate.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private_key.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(certificate, private_key)
    return server_context, ssl.create_default_context(cafile=certificate)


@pytest.mark.parametrize("certificate_name", ["localhost", "wrong-name.invalid"])
def test_manager_probe_uses_numeric_tcp_with_verified_localhost_and_bearer(
    tmp_path, monkeypatch, certificate_name,
) -> None:
    operation, instance, claim = uuid4(), uuid4(), uuid4()
    headers = []
    names = []
    body = json.dumps({
        "journal_format": FORMAT_VERSION,
        "operation": {
            "id": str(operation), "instance_id": str(instance),
            "last_owner": {"claim_id": str(claim)},
        },
    }).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            headers.append((self.path, self.headers["Host"], self.headers["Authorization"]))
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        tls, client = _server_tls(tmp_path, certificate_name)
        tls.set_servername_callback(lambda _sock, name, _ctx: names.append(name))
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        serve = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        serve.start()
        try:
            def unavailable(*_args, **_kwargs):
                raise socket.gaierror("DNS is unavailable")

            monkeypatch.setattr(socket, "getaddrinfo", unavailable)
            if certificate_name == "localhost":
                monkeypatch.setattr(candidate_executor, "CandidateAuth", lambda _: SimpleNamespace(
                    host=f"localhost:{server.server_port}", machine="test-token",
                    probe_tls=lambda: client,
                ))
                store = SimpleNamespace(identity=lambda: SimpleNamespace(instance_id=instance))
                candidate_executor._probe(
                    {"address": "127.0.0.1", "port": server.server_port}, store, operation, claim,
                )
                assert headers == [
                    (f"/api/operations/{operation}", f"localhost:{server.server_port}",
                     "Bearer test-token"),
                ]
            else:
                connection = candidate_executor._ManagerConnection(
                    "127.0.0.1", server.server_port, client,
                )
                with contextlib.closing(connection), pytest.raises(ssl.SSLCertVerificationError):
                    connection.connect()
                assert headers == []
            assert names == ["localhost"]
        finally:
            server.shutdown()
            serve.join(timeout=2)


def _manager(tmp_path):
    instance = uuid4()
    control = tmp_path / host_bootstrap.CONTROL
    control.mkdir(mode=0o700)
    for name, contents in (("session-key", b"k" * 32), ("machine-token", b"fixture-token")):
        host_bootstrap.atomic_write(control / name, contents)
    config = {
        "instance": str(instance), "data": str(tmp_path), "project": "fixture",
        "address": "127.0.0.1", "port": 8888, "public_url": "http://fixture.invalid",
        "manager": f"fixture.invalid/dvt@sha256:{'1' * 64}",
        "candidate": f"fixture.invalid/dvt@sha256:{'2' * 64}",
        "executor": f"fixture.invalid/dvt@sha256:{'3' * 64}",
    }
    store = OperationStore.for_host(tmp_path)
    store.establish_identity(InstanceIdentity(
        instance, str(tmp_path), "fixture", "127.0.0.1", 8888, "http://fixture.invalid",
    ))
    return config, store


def test_handover_endpoint_reports_the_installer_and_the_journal_stage(tmp_path, monkeypatch):
    config, store = _manager(tmp_path)
    monkeypatch.setattr(candidate_api, "installer_version", lambda: "1.26.0")
    operation = store.admit(
        OperationRequest(OperationKind.UPDATE, ReleasePin("dvt-1.26.0", "sha256:" + "a" * 64)),
        idempotency_key="handover",
    )
    with store.claim(operation.id) as owner:
        owner.checkpoint(Checkpoint(OperationStage.INSTALLER))
    client = TestClient(create_app(config, store, None), base_url="https://localhost:8888")
    path = f"/api/installer/handover/{operation.id}"

    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer other"}).status_code == 401
    response = client.get(path, headers={"Authorization": "Bearer fixture-token"})
    assert response.status_code == 200
    assert response.json() == {
        "format": 1, "version": "1.26.0", "instance": config["instance"],
        "operation": str(operation.id), "stage": "installer",
    }
    unknown = client.get(
        f"/api/installer/handover/{uuid4()}", headers={"Authorization": "Bearer fixture-token"},
    )
    assert unknown.status_code == 404


_EXPECTED = {"version": "1.26.0", "instance": "i", "operation": "o"}


def _wait(monkeypatch, replies):
    paths = []

    def reply(_config, _auth, _tls, path):
        paths.append(path)
        item = replies.pop(0) if replies else None
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(candidate_executor, "CandidateAuth", lambda _: SimpleNamespace(
        host="localhost:8888", machine="token", probe_tls=lambda: None,
    ))
    monkeypatch.setattr(candidate_executor, "_manager_json", reply)
    monkeypatch.setattr(candidate_executor.time, "sleep", lambda _: None)
    candidate_executor.wait_for_installer(
        {"address": "127.0.0.1", "port": 8888}, version="1.26.0", instance="i",
        operation_id="o", seconds=0.2,
    )
    return paths


def test_wait_for_installer_accepts_the_expected_installer_and_ignores_unknown_keys(monkeypatch):
    answer = {"format": 1, **_EXPECTED, "stage": "installer", "later": [1]}
    paths = _wait(monkeypatch, [None, OSError("refused"), answer])
    assert paths == ["/api/installer/handover/o"] * 3


@pytest.mark.parametrize("change", [
    {"version": "1.25.0"},
    {"instance": "other"},
    {"operation": "other"},
    {"stage": "preparing"},
    {"format": 2},
    {"format": True},
])
def test_wait_for_installer_rejects_another_installer_or_stage(monkeypatch, change):
    answer = {"format": 1, **_EXPECTED, "stage": "installer", **change}
    with pytest.raises(RuntimeError):
        _wait(monkeypatch, [answer] * 1000)
