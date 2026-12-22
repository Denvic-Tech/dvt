"""Exercise MCP schemas, dispatch and the real extension provider on temporary files and SQLite."""

import base64
import hashlib
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from mcp import Client
from mcp_types.version import LATEST_HANDSHAKE_VERSION
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from tests.fixtures.extension_catalog import extension_payload, release_payload

from services.gateway.mcp_server import calls
from services.gateway.mcp_server.server import create_http_app, mcp
from services.gateway.routes.internal.ai_mcp.auth import MCPPrincipal
from services.gateway.routes.internal.ai_mcp.router import impl as dispatch

from src.clients.denvic_extensions_distributor import DenvicExtensionsDistributor
from src.enums import ExtensionDepsStatus
from src.modules.ai_mcp_access.domain.types import ResourceScopeMode
from src.modules.ai_mcp_access.domain.value_objects import MCPAccessScope, ResourceScope
from src.modules.extension_management.infra.db_models import ExtensionRecord
from src.modules.extension_management.infra.management_service import ExtensionManager
from src.modules.extension_management.infra.migrations import ExtensionMigrationManager
from src.modules.extension_management.infra.packages.installer import ExtensionsInstallManager

import config

NAME = "sample-extension"
ALL = ResourceScope(ResourceScopeMode.ALL)
SELECTED = ResourceScope(ResourceScopeMode.SELECTED)


def _dvtx(version: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            ".dvt/bundle.toml",
            '[bundle]\nschema_version = 1\ntype = "dvt-extension"\n'
            '[runtime]\nos = "linux"\narch = "x86_64"\npython = "3.13"\n',
        )
        archive.writestr(
            "pyproject.toml",
            f'[project]\nname = "{NAME}"\nversion = "{version}"\n'
            f'[tool.dvt_extension]\nname = "{NAME}"\ndisplay_name = "Sample"\n',
        )
    return buffer.getvalue()


def _encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


@pytest.fixture
def principal():
    return MCPPrincipal(
        user=SimpleNamespace(id="owner", role="superadmin"),
        token=SimpleNamespace(id="token", access_scope=MCPAccessScope(ALL, ALL)),
    )


@pytest.fixture
def tools(monkeypatch, tmp_path, async_test_db_engine, principal):
    async def unused_dependency():
        yield object()

    sessions = async_sessionmaker(async_test_db_engine, expire_on_commit=False)
    monkeypatch.setattr(calls, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(
        calls.ai_mcp_deps, "read_ai_mcp_settings",
        AsyncMock(return_value=SimpleNamespace(access_mode="full")),
    )
    monkeypatch.setattr(calls, "authenticate_mcp_token", AsyncMock(return_value=principal))
    monkeypatch.setattr(calls, "get_redis_bytes", unused_dependency)
    monkeypatch.setattr(calls, "get_orchestrator_client", unused_dependency)
    monkeypatch.setattr(config.EXTENSIONS, "EXTENSIONS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(ExtensionManager, "_refresh_runtime", AsyncMock())
    monkeypatch.setattr(ExtensionsInstallManager, "_request_extension_deps_install", Mock())
    monkeypatch.setattr(ExtensionMigrationManager, "drop_schema", Mock())

    async def invoke(name, arguments):
        token = calls.bearer_token_context.set("test-token")
        try:
            async with Client(mcp) as client:
                return await client.call_tool(name, arguments)
        finally:
            calls.bearer_token_context.reset(token)

    return invoke


async def _call(tools, name, *, error=None, **arguments):
    result = await tools(name, arguments)
    text = result.content[0].text
    assert result.is_error == (error is not None), text
    payload = json.loads(text)
    if error:
        assert payload["error"]["code"] == error
    return payload


@pytest.mark.parametrize(
    ("role", "projects", "connections"),
    [
        ("user", ALL, ALL),
        ("admin", ALL, ALL),
        ("superadmin", SELECTED, ALL),
        ("superadmin", ALL, SELECTED),
    ],
)
async def test_requires_global_superadmin(tools, principal, role, projects, connections, tmp_path):
    principal.user.role = role
    principal.token.access_scope = MCPAccessScope(projects, connections)
    await _call(tools, "list_extensions", error="SCOPE_DENIED")
    await _call(
        tools,
        "preview_extension_package",
        content_base64=_encode(_dvtx("1.0.0")),
        error="SCOPE_DENIED",
    )
    await _call(tools, "uninstall_extension", extension_name=NAME, error="SCOPE_DENIED")
    assert not (tmp_path / ".staging").exists()


async def test_marketplace_install_upgrade_and_uninstall(tools, tmp_path, monkeypatch):
    downloads = {}
    versions = []
    for version in ("3.0.0rc1", "2.0.0", "1.0.0"):
        release = release_payload(version, url=f"https://example.test/{version}.dvtx?private=1")
        data = _dvtx(version)
        release.update(size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        downloads[release["download_url"]] = data
        versions.append(release)
    catalog = extension_payload(NAME, versions)

    async def request(_self, request):
        if request.url.path == "/extensions":
            return httpx.Response(200, json={"extensions": [catalog]})
        if request.url.path == f"/extensions/{NAME}/versions":
            return httpx.Response(200, json=catalog)
        return httpx.Response(200, content=downloads[str(request.url)])

    monkeypatch.setattr(config.EXTENSIONS, "DISTRIBUTOR_URL", "https://example.test")
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", request)
    result = await _call(tools, "sync_extensions")
    (item,) = result["items"]
    assert item["recommended_version"] == "2.0.0"
    assert "private" not in str(item)
    await _call(tools, "update_extension", extension_name=NAME, error="EXTENSION_NOT_INSTALLED")
    installed = await _call(tools, "install_extension", extension_name=NAME, version="1.0.0")
    assert installed["current_version"] == "1.0.0"
    assert installed["deps_status"] == "installing" and not installed["ready"]
    assert (tmp_path / NAME / "pyproject.toml").exists()
    await _call(
        tools, "install_extension", extension_name=NAME, error="EXTENSION_ALREADY_INSTALLED"
    )
    upgraded = await _call(tools, "update_extension", extension_name=NAME)
    assert upgraded["current_version"] == "2.0.0"
    assert upgraded["recommended_version"] is None
    await _call(
        tools,
        "update_extension",
        extension_name=NAME,
        version="1.0.0",
        error="EXTENSION_OPERATION_FAILED",
    )
    disabled = await _call(tools, "set_extension_enabled", extension_name=NAME, enabled=False)
    assert not disabled["is_enabled"]
    removed = await _call(tools, "uninstall_extension", extension_name=NAME)
    assert not removed["is_installed"]
    assert not (tmp_path / NAME).exists()
    ExtensionMigrationManager.drop_schema.assert_not_called()


async def test_marketplace_failure_does_not_disclose_private_details(tools, monkeypatch):
    monkeypatch.setattr(
        DenvicExtensionsDistributor,
        "list_extensions",
        AsyncMock(side_effect=httpx.ConnectError("private distributor URL")),
    )
    failure = await _call(tools, "sync_extensions", error="GATEWAY_UNAVAILABLE")
    assert "private" not in str(failure)


async def test_package_preview_install_and_chunked_update(tools, principal, tmp_path, monkeypatch):
    log = Mock()
    monkeypatch.setattr(dispatch, "logger", log)
    preview = await _call(tools, "preview_extension_package", content_base64=_encode(_dvtx("1.0")))
    assert preview["operation"] == "install" and preview["offline_ready"]
    assert not (tmp_path / NAME).exists()
    installed = await _call(tools, "install_extension_package", package_id=preview["package_id"])
    assert installed["name"] == NAME and installed["current_version"] == "1.0"
    assert log.bind.call_args.kwargs["extension_name"] == NAME
    assert preview["package_id"] not in str(log.bind.call_args_list)
    assert "content_base64" not in str(log.bind.call_args_list)
    await _call(
        tools,
        "install_extension_package",
        package_id=preview["package_id"],
        error="EXTENSION_PACKAGE_NOT_FOUND",
    )

    data = _dvtx("1.1")
    first = await _call(
        tools,
        "preview_extension_package",
        content_base64=_encode(data[:100]),
        final=False,
    )
    assert first["received_bytes"] == 100 and "package_id" not in first
    principal.token.id = "another-token"
    await _call(
        tools,
        "preview_extension_package",
        content_base64=_encode(data[100:]),
        upload_id=first["upload_id"],
        error="EXTENSION_UPLOAD_NOT_FOUND",
    )
    principal.token.id = "token"
    second = await _call(
        tools,
        "preview_extension_package",
        content_base64=_encode(data[100:200]),
        upload_id=first["upload_id"],
        final=False,
    )
    await _call(
        tools,
        "preview_extension_package",
        content_base64=_encode(data[100:]),
        upload_id=first["upload_id"],
        error="EXTENSION_UPLOAD_NOT_FOUND",
    )
    preview = await _call(
        tools,
        "preview_extension_package",
        content_base64=_encode(data[200:]),
        upload_id=second["upload_id"],
    )
    assert preview["current_version"] == "1.0" and preview["operation"] == "upgrade"
    updated = await _call(tools, "install_extension_package", package_id=preview["package_id"])
    assert updated["current_version"] == "1.1"
    assert not list((tmp_path / ".staging").iterdir())


async def test_invalid_and_oversized_uploads_do_not_leave_files(tools, tmp_path, monkeypatch):
    await _call(tools, "preview_extension_package", content_base64="%%%", error="INVALID_ARGUMENTS")
    await _call(
        tools,
        "preview_extension_package",
        content_base64=_encode(b"invalid"),
        error="EXTENSION_PACKAGE_INVALID",
    )
    monkeypatch.setattr(config.EXTENSIONS, "PACKAGE_MAX_SIZE_BYTES", 5)
    first = await _call(
        tools,
        "preview_extension_package",
        content_base64=_encode(b"123"),
        final=False,
    )
    await _call(
        tools,
        "preview_extension_package",
        content_base64=_encode(b"456"),
        upload_id=first["upload_id"],
        error="EXTENSION_PACKAGE_TOO_LARGE",
    )
    assert not list((tmp_path / ".staging").iterdir())


async def test_full_chunk_fits_http_transport(tools, monkeypatch):
    monkeypatch.setattr(config.GATEWAY, "GATEWAY_ORIGINS", ["http://localhost"])
    app, manager = create_http_app()
    package = io.BytesIO(_dvtx("1.0"))
    chunk_size = 2 * 1024 * 1024
    with zipfile.ZipFile(package, "a") as archive:
        archive.writestr("assets/data", bytes(chunk_size))
    data = package.getvalue()
    async with (
        manager.run(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
        ) as client,
    ):
        response = await client.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": "Bearer test-token",
                "MCP-Protocol-Version": LATEST_HANDSHAKE_VERSION,
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "preview_extension_package",
                    "arguments": {"content_base64": _encode(data[:chunk_size]), "final": False},
                },
            },
        )
    assert response.status_code == 200
    first = json.loads(response.json()["result"]["content"][0]["text"])
    assert first["received_bytes"] == chunk_size
    preview = await _call(
        tools,
        "preview_extension_package",
        content_base64=_encode(data[chunk_size:]),
        upload_id=first["upload_id"],
    )
    assert preview["name"] == NAME


@pytest.mark.parametrize("erase", [False, True])
async def test_private_state_and_destructive_opt_in(tools, erase):
    async with calls.AsyncSessionLocal() as session:
        session.add(
            ExtensionRecord(
                name=NAME,
                display_name="Sample",
                is_installed=True,
                current_version="1.0.0",
                deps_status=ExtensionDepsStatus.READY,
                state_json={"credential": "private"},
                manifest_json={"other": "private"},
                repository_url="https://private.test",
            )
        )
        await session.commit()
    listed = await _call(tools, "list_extensions", extension_name=NAME)
    assert "private" not in str(listed) and listed["items"][0]["ready"]
    invalid = await tools(
        "uninstall_extension",
        {"extension_name": NAME, "drop_extension_data": "false"},
    )
    assert invalid.is_error
    ExtensionMigrationManager.drop_schema.assert_not_called()
    options = {"drop_extension_data": True} if erase else {}
    await _call(tools, "uninstall_extension", extension_name=NAME, **options)
    if erase:
        ExtensionMigrationManager.drop_schema.assert_called_once_with(NAME)
    else:
        ExtensionMigrationManager.drop_schema.assert_not_called()
    async with calls.AsyncSessionLocal() as session:
        record = await session.scalar(select(ExtensionRecord))
        assert not record.is_installed
        assert record.state_json == ({} if erase else {"credential": "private"})
