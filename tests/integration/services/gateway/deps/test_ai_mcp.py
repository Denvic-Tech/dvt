"""The runtime MCP switch on PostgreSQL: the one-time carry-over and a flip through the API."""

from __future__ import annotations

from uuid import uuid4

import pytest
import pytest_asyncio
from tests.integration.fixtures.app import _AsyncSessionAdapter

from services.gateway.deps import ai_mcp as ai_mcp_deps
from services.gateway.lifespan import carry_over_ai_mcp_switch

from src.enums import DVTDefaultRoles
from src.modules.app_settings.public import helpers
from src.modules.user.infra.db_models import UserRecord
from src.modules.user.infra.fastapi.dependencies import get_user_admin_access_only

import config

pytestmark = [pytest.mark.docker_required, pytest.mark.asyncio(loop_scope="session")]


@pytest_asyncio.fixture(autouse=True, loop_scope="session")
async def clear_settings_cache():
    await helpers.invalidate_settings_cache()
    yield
    await helpers.invalidate_settings_cache()


async def test_the_environment_switch_is_carried_over_once_and_never_overwrites(
    monkeypatch: pytest.MonkeyPatch,
    test_db_async_session,
) -> None:
    session = test_db_async_session
    monkeypatch.setattr(config.AI_MCP, "ENABLED", True)

    assert await carry_over_ai_mcp_switch(session) is True
    assert await carry_over_ai_mcp_switch(session) is False
    assert (await helpers.get_app_settings(session=session)).ai_mcp.enabled is True

    await helpers.set_setting_value("ai_mcp.enabled", False, session=session, changed_by="admin")
    await session.commit()
    await helpers.invalidate_settings_cache()

    assert await carry_over_ai_mcp_switch(session) is False
    assert (await helpers.get_app_settings(session=session)).ai_mcp.enabled is False
    history = await helpers.get_setting_history("ai_mcp.enabled", session=session)
    assert sorted(change.changed_by for change in history) == ["admin", "system"]


async def test_a_superadmin_flips_a_guarded_route_through_the_settings_api(
    monkeypatch: pytest.MonkeyPatch,
    gateway_client,
    gateway_app,
    router_prefix: str,
    test_db_session,
    test_user,
) -> None:
    superadmin = UserRecord(
        email=f"superadmin-{uuid4()}@example.com",
        hashed_password="unused",
        auth_provider="email",
        is_verified=True,
        is_active=True,
        role=DVTDefaultRoles.SUPERADMIN.value,
        organization_id=test_user.organization_id,
    )
    test_db_session.add(superadmin)
    test_db_session.commit()

    # The request session of this fixture is one uncommitted outer transaction that a new
    # connection cannot see, so the switch is read through that same session.
    async def read_through_the_test_session():
        settings = await helpers.get_app_settings(session=_AsyncSessionAdapter(test_db_session))
        return settings.ai_mcp

    monkeypatch.setattr(ai_mcp_deps, "read_ai_mcp_settings", read_through_the_test_session)
    gateway_app.dependency_overrides[get_user_admin_access_only] = lambda: superadmin
    tokens = f"{router_prefix}/mcp-tokens"
    switch = f"{router_prefix}/app-settings/ai_mcp.enabled"
    try:
        assert (await gateway_client.get(tokens)).status_code == 503

        assert (await gateway_client.post(switch, json=True)).status_code == 201
        listed = await gateway_client.get(tokens)
        assert listed.status_code == 200, listed.text
        assert listed.json()["items"] == []

        assert (await gateway_client.post(switch, json=False)).status_code == 201
        assert (await gateway_client.get(tokens)).status_code == 503
    finally:
        gateway_app.dependency_overrides.pop(get_user_admin_access_only, None)
