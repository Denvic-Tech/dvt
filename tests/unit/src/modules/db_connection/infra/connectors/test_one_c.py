from base64 import b64encode
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import httpx
import pytest
from cryptography.fernet import Fernet
from db_connection import ConnectionDraft, ValidationFailedError
from db_connection.application.validation import ValidationService
from db_connection.runtime import FernetEncryptionProvider
from dvt_extension_api.v1.gateway import resolve_one_c_connection
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from src.enums import DVTDefaultRoles, ExtensionDepsStatus
from src.modules.db_connection import DVTStoredConnectionRecord, build_db_connection_extension
from src.modules.db_connection.facade import build_registry
from src.modules.db_connection.infra.connectors import one_c as probe
from src.modules.db_connection.infra.connectors.one_c import OneCODataConnector, publication_url
from src.modules.db_connection.infra.connectors.one_c_web import OneCWebConnector
from src.modules.extension_management.domain.value_objects import ONE_C_EXTENSION
from src.modules.extension_management.infra.db_models import ExtensionRecord
from src.modules.extension_management.infra.runtime import registry
from src.modules.project_transfer.domain.value_objects import TransferActor
from src.modules.project_transfer.infra.gateways.connections import ConnectionServiceGateway
from src.node_dsl.runtime.integrations import one_c

import config

ROOT = "https://example.test/erp"
URL = ROOT + "/odata/standard.odata"
SECRETS = {"login": "test-reader", "password": "test-password"}
PAYLOAD = {
    "name": "ERP",
    "kind": "one_c",
    "type": "one_c_odata",
    "properties": {"url": ROOT},
    "secrets": SECRETS,
}
EDMX = b"""<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx">
<DataServices><Schema xmlns="http://schemas.microsoft.com/ado/2008/09/edm"
Namespace="StandardODATA"/></DataServices></Edmx>"""


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setattr(config.ONE_C, "TRUSTED_PUBLICATIONS", (ROOT, ROOT + "-other"))
    monkeypatch.setattr(registry, "_EXTENSIONS", {})
    manifest = registry.RegisteredExtension(
        name=ONE_C_EXTENSION,
        version="1",
        connection_types_ready=True,
        backend={"connection_types": ["one_c_odata"]},
    )
    registry.add(manifest)
    return manifest


@pytest.mark.parametrize(
    "value",
    [
        "https://user:pass@host",
        ROOT + "?key=x",
        ROOT + "#x",
        "file:///tmp",
        ROOT + "/%2e%2e/other",
        ROOT + "/%00",
    ],
)
def test_publication_url(value):
    with pytest.raises(ValueError):
        publication_url(value)


@pytest.mark.parametrize(
    ("name", "types"),
    [
        ("other", ["one_c_odata"]),
        ("other", ["one_c_web"]),
        (ONE_C_EXTENSION, ["postgres"]),
        (ONE_C_EXTENSION, ["one_c_odata", "one_c_odata"]),
        (ONE_C_EXTENSION, "one_c_odata"),
    ],
)
def test_invalid_declaration_cannot_replace_provider(provider, name, types):
    with pytest.raises(ValueError):
        registry.add(
            registry.RegisteredExtension(
                name=name, version="2", backend={"connection_types": types}
            )
        )
    assert registry.one_c_available("one_c_odata")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["one_c_odata", "one_c_web"])
async def test_catalog_runtime_and_authorized_resolution(
    async_test_db_engine, provider, monkeypatch, kind
):
    provider = registry.RegisteredExtension(
        name=ONE_C_EXTENSION, version="1", connection_types_ready=True,
        backend={"connection_types": [kind]},
    )
    payload = {**PAYLOAD, "type": kind}
    url = URL if kind == "one_c_odata" else ROOT + "/hs/extractor-projects/v1"
    actor = SimpleNamespace(id="user", organization_id="org", role=DVTDefaultRoles.USER.value)
    app = FastAPI()
    key = Fernet.generate_key()
    registry.clear()
    for prefix in ("/db-connections", "/public/db-connections"):
        extension = build_db_connection_extension(
            engine=async_test_db_engine,
            fernet_key=key,
            user_repository_factory=lambda _: SimpleNamespace(get=AsyncMock(return_value=actor)),
            get_actor_dependency=lambda: actor,
        )
        extension.install(app, prefix=prefix)
    service = extension.runtime.service
    monkeypatch.setattr(one_c, "build_connection_service", lambda **_: service)
    transfer = ConnectionServiceGateway(service, service_actor=actor)
    owner = TransferActor(actor.id, actor.organization_id)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path in ("/db-connections", "/public/db-connections"):
            assert "one_c" not in [s["name"] for s in (await client.get(path + "/kinds")).json()]
            assert (await client.post(path, json=payload)).status_code == 422
            assert (await client.post(path + "/check", json=payload)).status_code == 422

        registry.add(registry.RegisteredExtension(**provider.model_dump()))
        async with AsyncSession(async_test_db_engine, expire_on_commit=False) as session:
            extension_row = ExtensionRecord(
                name=provider.name,
                display_name="1C",
                current_version=provider.version,
                is_installed=True,
                is_enabled=True,
                deps_status=ExtensionDepsStatus.INSTALLING,
            )
            session.add(extension_row)
            await session.commit()
            assert (await client.post(path, json=payload)).status_code == 422
            extension_row.deps_status = ExtensionDepsStatus.READY
            await session.commit()
        bad = await client.post(path, json={**payload, "properties": {"url": ROOT + "?bad"}})
        assert bad.status_code == 422 and "test-password" not in bad.text
        for path in ("/db-connections", "/public/db-connections"):
            assert "one_c" in [s["name"] for s in (await client.get(path + "/kinds")).json()]
            assert [
                t["name"] for t in (await client.get(path + "/types")).json()
                if t["name"].startswith("one_c_")
            ] == [kind]

        response = await client.post("/db-connections", json=payload)
        assert response.is_success, response.text
        assert response.json()["properties"] == {"url": url}
        assert all(value not in response.text for value in SECRETS.values())
        cid = response.json()["id"]
        path = "/public/db-connections/" + cid
        async with AsyncSession(async_test_db_engine) as session:
            stored = await session.get(DVTStoredConnectionRecord, cid)
            assert all(value not in str(stored.secrets_ciphertext) for value in SECRETS.values())

        record = await resolve_one_c_connection(cid, user=actor)
        assert record.secrets == SECRETS
        assert "test-password" not in repr(record)
        foreign = SimpleNamespace(id="other", organization_id="org", role=actor.role)
        with pytest.raises(ValueError, match="access denied"):
            await resolve_one_c_connection(cid, user=foreign)
        with pytest.raises(ValueError, match="changed"):
            await resolve_one_c_connection(cid, user=actor, connection_revision="stale")
        assert await transfer.exists(cid, actor=owner, expected_type=kind)
        other = "one_c_web" if kind == "one_c_odata" else "one_c_odata"
        assert not await transfer.exists(cid, actor=owner, expected_type=other)
        assert not await transfer.exists(cid, actor=owner, expected_type="s3")
        assert "test-password" not in repr(await transfer.describe(cid, actor=owner, ref="c1"))

        override = {"properties": {"url": ROOT + "-other"}}
        assert (await client.patch(path, json=override)).status_code == 422
        assert (await client.post(path + "/check", json=override)).status_code == 422
        assert (await client.patch(path, json={"secrets": {"login": "new"}})).status_code == 422
        updated = await client.patch(path, json={**override, "secrets": SECRETS})
        assert updated.is_success, updated.text
        assert updated.json()["properties"]["url"] == url.replace(ROOT, ROOT + "-other")
        assert (await client.get(path)).json()["properties"] == updated.json()["properties"]
        with pytest.raises(ValueError, match="changed"):
            await resolve_one_c_connection(
                cid, user=actor, connection_revision=record.connection_revision
            )

        registry.clear()
        assert (await client.patch(path, json={"name": "changed"})).status_code == 422
        assert (await client.post(path + "/check")).status_code == 422
        assert not await transfer.exists(cid, actor=owner, expected_type=kind)
        with pytest.raises(ValueError, match="Enable"):
            await resolve_one_c_connection(cid, user=actor)
        saved = await client.get(path)
        assert saved.json()["id"] == cid and "test-password" not in saved.text
        registry.add(provider)
        assert (await resolve_one_c_connection(cid, user=actor)).id == cid

        async with AsyncSession(async_test_db_engine) as session:
            stored = await session.get(DVTStoredConnectionRecord, cid)
            stored.secrets_ciphertext = FernetEncryptionProvider(key=key).encrypt(
                {"password": SECRETS["password"]}
            )
            stored.properties_json = {"url": ROOT, "login": SECRETS["login"]}
            await session.commit()
        for endpoint in (path, "/db-connections"):
            broken = await client.get(endpoint)
            assert broken.is_success and "invalid_secrets" in broken.text
            assert all(value not in broken.text for value in SECRETS.values())
        with pytest.raises(ValueError, match="Repair"):
            await resolve_one_c_connection(cid, user=actor)
        repaired = await client.patch(path, json={"properties": {"url": ROOT}, "secrets": SECRETS})
        assert repaired.is_success


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["valid", "zip", "bad", "large", "redirect", "denied"])
async def test_web_probe_only_calls_readiness(provider, monkeypatch, variant):
    registry.add(registry.RegisteredExtension(
        name=ONE_C_EXTENSION, version="1", connection_types_ready=True,
        backend={"connection_types": ["one_c_odata", "one_c_web"]},
    ))
    url = ROOT + "/hs/extractor-projects/v1"
    connection = ValidationService(build_registry()).validate(
        ConnectionDraft(**{**PAYLOAD, "type": "one_c_web"})
    )
    assert connection.properties.url == url
    assert publication_url(url + "/", "one_c_web") == url
    with pytest.raises(ValueError):
        publication_url(URL, "one_c_web")
    requests = []

    def respond(request):
        requests.append(request)
        body = b'{"methodsVersion":"3.3.6","capabilities":["receiver_inspection"]}'
        headers = {"Location": "https://other.test"}
        status = {"redirect": 307, "denied": 403}.get(variant, 200)
        if variant == "zip":
            zipped = BytesIO()
            with ZipFile(zipped, "w") as archive:
                archive.writestr("reply.json", body)
            body = b64encode(zipped.getvalue())
            headers["X-Extractor-Content-Encoding"] = "zip+base64"
        elif variant == "bad":
            body = b'{"message":"private-response"}'
        elif variant == "large":
            body += b" " * (1024 * 1024)
        return httpx.Response(status, headers=headers, stream=httpx.ByteStream(body))

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(respond))
    )
    result = await OneCWebConnector().check(connection)
    assert result.connected is (variant in ("valid", "zip"))
    assert "private-response" not in repr(result)
    [request] = requests
    assert request.method == "POST" and request.content == b"{}"
    assert str(request.url) == url + "/service/readiness"
    assert request.headers["Authorization"].startswith("Basic ")
    monkeypatch.setattr(config.ONE_C, "TRUSTED_PUBLICATIONS", (ROOT + "-other",))
    with pytest.raises(ValidationFailedError, match="not trusted"):
        await OneCWebConnector().check(connection)
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "ok"),
    [
        (200, EDMX, True),
        (200, b"<html>auth</html>", False),
        (200, EDMX[:-3], False),
        (200, b'<!DOCTYPE Edmx [<!ENTITY x "a">]>' + EDMX, False),
        (302, b"", False),
        (403, b"secret-response", False),
    ],
)
async def test_metadata_probe(provider, monkeypatch, status, body, ok):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            status, stream=httpx.ByteStream(body), headers={"Location": "https://other.test"}
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(**kw, transport=httpx.MockTransport(respond)),
    )
    connection = ValidationService(build_registry()).validate(ConnectionDraft(**PAYLOAD))
    result = await OneCODataConnector().check(connection)
    assert result.connected is ok
    if status == 200 and not ok:
        assert "XML" in result.message
    assert "secret-response" not in repr(result)
    assert [str(req.url) for req in requests] == [URL + "/$metadata"]
    assert requests[0].headers["Authorization"].startswith("Basic ")
    monkeypatch.setattr(config.ONE_C, "TRUSTED_PUBLICATIONS", (ROOT + "-other",))
    with pytest.raises(ValidationFailedError, match="not trusted"):
        await OneCODataConnector().check(connection)
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_metadata_size_boundary_and_diagnostics(provider, monkeypatch):
    client = httpx.AsyncClient
    headers = {}
    body = EDMX

    def respond(request):
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(body))

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(respond))
    )
    connection = ValidationService(build_registry()).validate(ConnectionDraft(**PAYLOAD))
    connector = OneCODataConnector()
    headers["content-length"] = str(64 * 1024**2 + 1)
    declared = await connector.check(connection)
    assert not declared.connected
    assert "67108865" in declared.message and "64 МиБ" in declared.message

    headers.clear()
    monkeypatch.setattr(probe, "_MAX_BYTES", 1024**2)
    body = EDMX.ljust(1024**2)
    assert (await connector.check(connection)).connected
    body += b" "
    streamed = await connector.check(connection)
    assert not streamed.connected
    assert "не менее 1048577" in streamed.message and "1 МиБ" in streamed.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "message"),
    [(httpx.ReadTimeout, "время ожидания"), (httpx.ConnectError, "Сетевая ошибка")],
)
async def test_metadata_transport_errors_are_distinct(provider, monkeypatch, failure, message):
    def respond(request):
        raise failure("private-response", request=request)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(respond))
    )
    connection = ValidationService(build_registry()).validate(ConnectionDraft(**PAYLOAD))
    result = await OneCODataConnector().check(connection)
    assert not result.connected
    assert message in result.message and "private-response" not in result.message
