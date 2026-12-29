from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from fastapi import FastAPI

from services.gateway import lifespan as lifespan_module


class _AsyncSessionContext:
    def __init__(self, session: object) -> None:
        self.session = session

    async def __aenter__(self) -> object:
        return self.session

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class _SyncSessionContext:
    def __init__(self, session: object) -> None:
        self.session = session

    def __enter__(self) -> object:
        return self.session

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class _StopAfterExtensionSync(RuntimeError):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("seeded", [True, False])
async def test_lifespan_uses_shared_async_session_factory(monkeypatch, seeded) -> None:
    sync_session = object()
    app_settings_session = SimpleNamespace(commit=AsyncMock(), scalar=AsyncMock(return_value=None))
    extension_session = object()
    sessions = iter((app_settings_session, extension_session))
    async_session_local = Mock(
        side_effect=lambda: _AsyncSessionContext(next(sessions))
    )

    initialize_time_zone = AsyncMock(return_value=seeded)
    invalidate_cache = AsyncMock()
    monkeypatch.setattr(lifespan_module, "initialize_time_zone", initialize_time_zone)
    monkeypatch.setattr(lifespan_module.app_settings_helpers, "invalidate_settings_cache", invalidate_cache)
    monkeypatch.setattr(lifespan_module.MigrationContext, "read", Mock(return_value=None))
    monkeypatch.setenv("DVT_INITIAL_TIME_ZONE", "Europe/Moscow")
    monkeypatch.setenv("DVT_INITIAL_TIME_ZONE_SOURCE", "host")
    monkeypatch.setenv("TZ", "UTC")
    ensure_setting_value = AsyncMock()
    ensure_extension_deps_installed = AsyncMock()
    sync_installed_extensions = AsyncMock()
    close_extension_management = AsyncMock()
    distributor_client = SimpleNamespace(aclose=AsyncMock())
    extension_management = SimpleNamespace(
        sync_installed_extensions=sync_installed_extensions,
        close=close_extension_management,
    )
    extension_management_factory = Mock(return_value=extension_management)

    startup = Mock()
    wait_for_db = Mock()
    wait_for_alembic = Mock()
    startup.attach_mock(wait_for_db, "wait_for_db")
    startup.attach_mock(wait_for_alembic, "wait_for_alembic")
    startup.attach_mock(async_session_local, "async_session")
    startup.attach_mock(ensure_setting_value, "ensure_setting_value")
    startup.attach_mock(ensure_extension_deps_installed, "ensure_extension_deps")

    monkeypatch.setattr(lifespan_module.config.AI_MCP, "validate", Mock())
    # The carry-over of DVT_AI_MCP_ENABLED has its own tests; keep this one off the environment.
    monkeypatch.setattr(lifespan_module.config.AI_MCP, "ENABLED", False)
    monkeypatch.setattr(
        lifespan_module,
        "Session",
        Mock(return_value=_SyncSessionContext(sync_session)),
    )
    monkeypatch.setattr(lifespan_module, "wait_for_db", wait_for_db)
    monkeypatch.setattr(lifespan_module, "wait_for_alembic_migrations", wait_for_alembic)
    monkeypatch.setattr(lifespan_module, "AsyncSessionLocal", async_session_local)
    monkeypatch.setattr(
        lifespan_module.app_settings_helpers,
        "ensure_setting_value",
        ensure_setting_value,
    )
    monkeypatch.setattr(
        lifespan_module,
        "ensure_extension_deps_installed",
        ensure_extension_deps_installed,
    )
    monkeypatch.setattr(
        lifespan_module,
        "DenvicExtensionsDistributor",
        Mock(return_value=distributor_client),
    )
    monkeypatch.setattr(
        lifespan_module,
        "build_extension_management_provider",
        extension_management_factory,
    )
    monkeypatch.setattr(
        lifespan_module.asyncio,
        "get_running_loop",
        Mock(side_effect=_StopAfterExtensionSync),
    )

    with pytest.raises(_StopAfterExtensionSync):
        async with lifespan_module.lifespan(FastAPI()):
            pass

    assert startup.mock_calls[:2] == [
        call.wait_for_db(sync_session),
        call.wait_for_alembic(
            sync_session,
            release_path=lifespan_module.config.PROJECT.RELEASE_FILE,
            timeout=lifespan_module.config.POSTGRES.MIGRATION_WAIT_TIMEOUT_SEC,
        ),
    ]
    assert async_session_local.call_count == 2
    assert ensure_setting_value.await_args.kwargs["session"] is app_settings_session
    initialize_time_zone.assert_awaited_once_with(
        app_settings_session, candidate="Europe/Moscow", source="host", server_zone="UTC", upgrading=False,
    )
    assert app_settings_session.commit.await_args_list == [call()] * (2 if seeded else 1)
    assert invalidate_cache.await_args_list == ([call()] if seeded else [])
    ensure_extension_deps_installed.assert_awaited_once_with()
    extension_management_factory.assert_called_once_with(
        extension_session,
        distributor_client,
        gateway_runtime=True,
    )
    sync_installed_extensions.assert_awaited_once_with()
    close_extension_management.assert_awaited_once_with()
    distributor_client.aclose.assert_not_awaited()
