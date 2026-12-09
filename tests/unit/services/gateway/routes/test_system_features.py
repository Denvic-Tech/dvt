import pytest

from services.gateway.deps import ai_mcp as ai_mcp_deps

from src.modules.app_settings.public.dvt_app_settings import AIMCPSettings

import config


def _ai_mcp_settings(monkeypatch, *, enabled: bool | None) -> None:
    """Replace the runtime settings read; `enabled=None` makes the read fail."""

    async def read() -> AIMCPSettings:
        if enabled is None:
            raise ConnectionError("database is down")
        return AIMCPSettings(enabled=enabled)

    monkeypatch.setattr(ai_mcp_deps, "read_ai_mcp_settings", read)


@pytest.mark.asyncio
async def test_get_runtime_config_returns_ai_analysis_flag(
    gateway_client,
    router_prefix,
    monkeypatch,
):
    monkeypatch.setattr(config.AI_ANALYSIS, "ENABLED", True)
    _ai_mcp_settings(monkeypatch, enabled=False)

    response = await gateway_client.get(f"{router_prefix}/system/runtime-config")

    assert response.status_code == 200, response.json()
    assert response.json() == {"features": {"ai_analysis": True, "ai_mcp": False}}


@pytest.mark.asyncio
@pytest.mark.parametrize(("enabled", "reported"), [(True, True), (False, False), (None, False)])
async def test_get_runtime_config_reports_the_ai_mcp_runtime_switch(
    unauthenticated_gateway_client,
    router_prefix,
    monkeypatch,
    enabled,
    reported,
):
    _ai_mcp_settings(monkeypatch, enabled=enabled)

    response = await unauthenticated_gateway_client.get(f"{router_prefix}/system/runtime-config")

    assert response.status_code == 200, response.json()
    assert response.json()["features"]["ai_mcp"] is reported
