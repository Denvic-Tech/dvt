from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from services.gateway.deps import ai_mcp as ai_mcp_deps
from services.gateway.deps.ai_mcp import require_ai_mcp_enabled


def _settings_reader(monkeypatch, *, enabled: bool | None) -> None:
    """Replace the runtime settings read; `enabled=None` makes the read fail."""

    async def read():
        if enabled is None:
            raise ConnectionError("database is down")
        return SimpleNamespace(enabled=enabled)

    monkeypatch.setattr(ai_mcp_deps, "read_ai_mcp_settings", read)


def test_ai_mcp_routes_remain_registered_when_disabled(monkeypatch) -> None:
    _settings_reader(monkeypatch, enabled=False)

    from services.gateway.main_router import router

    paths = {route.path for route in router.routes}
    assert any(path.startswith("/mcp-tokens") for path in paths)


@pytest.mark.asyncio
async def test_ai_mcp_routes_accept_requests_while_the_runtime_switch_is_on(monkeypatch) -> None:
    _settings_reader(monkeypatch, enabled=True)

    await require_ai_mcp_enabled()


@pytest.mark.asyncio
async def test_ai_mcp_routes_reject_requests_while_the_runtime_switch_is_off(monkeypatch) -> None:
    _settings_reader(monkeypatch, enabled=False)

    with pytest.raises(HTTPException) as exc_info:
        await require_ai_mcp_enabled()

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "AI MCP is disabled."


@pytest.mark.asyncio
async def test_ai_mcp_routes_fail_closed_when_the_settings_cannot_be_read(monkeypatch) -> None:
    _settings_reader(monkeypatch, enabled=None)

    with pytest.raises(HTTPException) as exc_info:
        await require_ai_mcp_enabled()

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail != "AI MCP is disabled."
