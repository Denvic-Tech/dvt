import pytest
import pytest_asyncio

from services.gateway import lifespan as lifespan_module

from src.modules.app_settings.public import helpers

import config


@pytest_asyncio.fixture(autouse=True)
async def clear_settings_cache():
    await helpers.invalidate_settings_cache()
    yield
    await helpers.invalidate_settings_cache()


@pytest.mark.parametrize(("old", "mode"), [("true", "strict"), ("false", "full")])
async def test_existing_mcp_mode_is_preserved_once(async_test_db_session, old, mode):
    from src.modules.app_settings.infra.db_models import AppSettingValueRecord

    session = async_test_db_session
    session.add(AppSettingValueRecord(key="ai_mcp.schema_only", value=old))
    await session.commit()
    await lifespan_module.carry_over_mcp_mode(session)
    assert (await helpers.get_app_settings(session=session)).ai_mcp.access_mode == mode
    await helpers.set_setting_value("ai_mcp.access_mode", "anonymized", session=session)
    await session.commit()
    await helpers.invalidate_settings_cache()
    await lifespan_module.carry_over_mcp_mode(session)
    assert (await helpers.get_app_settings(session=session)).ai_mcp.access_mode == "anonymized"


async def _stored(session) -> tuple[bool, list]:
    settings = await helpers.get_app_settings(session=session)
    return settings.ai_mcp.enabled, await helpers.get_setting_history("ai_mcp.enabled", session)


@pytest.mark.asyncio
async def test_the_environment_switch_is_carried_over_once(
    monkeypatch, async_test_db_session
) -> None:
    monkeypatch.setattr(config.AI_MCP, "ENABLED", True)

    first = await lifespan_module.carry_over_ai_mcp_switch(async_test_db_session)
    second = await lifespan_module.carry_over_ai_mcp_switch(async_test_db_session)

    assert (first, second) == (True, False)
    enabled, history = await _stored(async_test_db_session)
    assert enabled is True
    assert len(history) == 1
    assert history[0].changed_by == "system"
    assert "DVT_AI_MCP_ENABLED" in history[0].change_reason


@pytest.mark.asyncio
async def test_a_stored_value_is_not_overwritten(monkeypatch, async_test_db_session) -> None:
    await helpers.set_setting_value(
        "ai_mcp.enabled", False, session=async_test_db_session, changed_by="admin"
    )
    await async_test_db_session.commit()
    await helpers.invalidate_settings_cache()
    monkeypatch.setattr(config.AI_MCP, "ENABLED", True)

    written = await lifespan_module.carry_over_ai_mcp_switch(async_test_db_session)

    assert written is False
    enabled, history = await _stored(async_test_db_session)
    assert enabled is False
    assert [change.changed_by for change in history] == ["admin"]


@pytest.mark.asyncio
async def test_a_false_environment_switch_writes_nothing(
    monkeypatch, async_test_db_session
) -> None:
    monkeypatch.setattr(config.AI_MCP, "ENABLED", False)

    written = await lifespan_module.carry_over_ai_mcp_switch(async_test_db_session)

    assert written is False
    enabled, history = await _stored(async_test_db_session)
    assert enabled is False
    assert history == []
