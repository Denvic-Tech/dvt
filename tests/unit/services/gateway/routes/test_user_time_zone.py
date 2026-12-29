from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from services.gateway.routes.app_settings.main_router import router as settings_router
from services.gateway.routes.user import router

from src.db import get_async_session
from src.models import OrganizationRecord
from src.modules.app_settings.infra.db_models import AppSettingChangeRecord, AppSettingValueRecord
from src.modules.app_settings.public import helpers
from src.modules.app_settings.public.time_zones import (
    INSTANCE_ZONE_KEY,
    get_time_zone_settings,
    initialize_time_zone,
)
from src.modules.user.infra.db_models import UserRecord
from src.modules.user.infra.fastapi.dependencies import usrak_get_user_access_only
from src.setup.exceptions import SetupValidationError
from src.setup.steps.superadmin import SuperadminSetupStep


@pytest.fixture
async def api(async_test_db_engine):
    await helpers.invalidate_settings_cache()
    app = FastAPI()
    app.include_router(router)
    app.include_router(settings_router)

    async def session():
        async with AsyncSession(async_test_db_engine, expire_on_commit=False) as db:
            yield db

    account = SimpleNamespace(
        id="self", role="superadmin", email="self@example.com", organization_id="org",
        is_active=True, is_verified=True,
    )
    app.dependency_overrides[usrak_get_user_access_only] = lambda: account
    app.dependency_overrides[get_async_session] = session
    async with AsyncSession(async_test_db_engine) as db:
        for user_id in ("self", "other"):
            db.add(OrganizationRecord(name=user_id, id=user_id))
            await db.flush()
            db.add(UserRecord(
                id=user_id, email=user_id + "@example.com", auth_provider="email", hashed_password="fixture",
                is_active=True, is_verified=True, organization_id=user_id, role="master_forms_only",
            ))
        await db.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://dvt.test") as client:
        yield client, account
    await helpers.invalidate_settings_cache()


@pytest.mark.parametrize(
    ("candidate", "source", "server", "expected", "origin"),
    [
        ("Asia/Tokyo", "explicit", "Europe/Moscow", "Asia/Tokyo", "explicit"),
        ("Europe/Moscow", "host", "UTC", "Europe/Moscow", "host"),
        ("bad", "host", "US/Eastern", "America/New_York", "server"),
        ("", "host", None, "UTC", "fallback"),
    ],
)
async def test_setup_seed_and_optional_override(
    async_test_db_session, candidate, source, server, expected, origin
):
    session = async_test_db_session
    assert await initialize_time_zone(session, candidate=candidate, source=source, server_zone=server)
    assert not await initialize_time_zone(session, candidate="UTC", source="host", server_zone=None)
    assert await session.scalar(select(func.count()).select_from(AppSettingChangeRecord)) == 1
    fields = await SuperadminSetupStep.build_fields(session, completed=False)
    zone = next(field for field in fields if field.key == "instance_time_zone")
    assert zone.type == "text" and not zone.required
    assert (zone.value, zone.time_zone_source) == (expected, origin)
    assert "Europe/Moscow" in zone.time_zone_options
    session.add(OrganizationRecord(name="DVT"))
    await session.flush()
    payload = {"email": "first@example.com", "password": "First-test-password"}
    with pytest.raises(SetupValidationError):
        await SuperadminSetupStep.submit(session, dict(payload, instance_time_zone="MSK"))
    assert not await SuperadminSetupStep.is_completed(session)
    await SuperadminSetupStep.submit(session, dict(payload, instance_time_zone="Asia/Kathmandu"))
    assert (await get_time_zone_settings(session)).time_zone == "Asia/Kathmandu"
    assert await session.scalar(select(UserRecord.time_zone_mode)) == "instance"
    assert await SuperadminSetupStep.is_completed(session)


async def test_upgrade_ignores_new_host_and_reset_stays_utc(api, async_test_db_engine):
    client, _ = api
    async with AsyncSession(async_test_db_engine) as db:
        assert await initialize_time_zone(
            db, candidate="Europe/Moscow", source="host", server_zone="Europe/Berlin"
        )
        await db.commit()
    profile = (await client.get("/user/info")).json()
    assert profile["instance_time_zone"] == "UTC"
    assert profile["instance_time_zone_source"] == "upgrade"
    assert not profile["zoned_schedules_enabled"]
    response = await client.post("/app-settings", json={
        "runtime": {"time_zone": "Europe/London", "zoned_schedules_enabled": True},
    })
    assert response.status_code == 200
    updated = (await client.get("/user/info")).json()
    assert updated["instance_time_zone_revision"] == profile["instance_time_zone_revision"] + 1
    assert updated["zoned_schedules_enabled"]
    assert (await client.delete("/app-settings/runtime.time_zone")).status_code == 204
    async with AsyncSession(async_test_db_engine) as db:
        assert not await initialize_time_zone(
            db, candidate="America/New_York", source="explicit", server_zone=None
        )
        snapshot = await get_time_zone_settings(db)
        assert snapshot.time_zone == "UTC"
        assert snapshot.revision == 3


@pytest.mark.parametrize("invalid", ["Europe/Unknown", "GMT+3", "", "../Zone"])
async def test_bad_mutation_never_commits_another_setting(api, invalid):
    client, _ = api
    update_settings = await client.post("/app-settings", json={
        "runtime": {"max_task_duration_sec": 999, "time_zone": invalid}
    })
    assert update_settings.status_code == 422
    assert (await client.post("/app-settings/runtime.time_zone", json=invalid)).status_code == 422
    assert (await client.patch("/user/time-zone", json={"mode": "named", "time_zone": invalid})).status_code == 422
    assert (await client.get("/app-settings")).json()["runtime"]["max_task_duration_sec"] is None


@pytest.mark.parametrize("role", ["user", "master_forms_only", "admin", "superadmin"])
async def test_preference_is_self_only_and_catalog_is_scoped(api, role, async_test_db_engine):
    client, actor = api
    actor.role = role
    assert "UTC" in (await client.get("/user/time-zones")).json()
    body = {"mode": "named", "time_zone": "US/Eastern"}
    for bad in [dict(body, user_id="other"), dict(body, role="admin"), dict(body, mode="instance"),
                {"mode": "named"}, {"mode": "other"}]:
        assert (await client.patch("/user/time-zone", json=bad)).status_code == 422
    response = await client.patch("/user/time-zone", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["time_zone"] == "America/New_York"
    async with AsyncSession(async_test_db_engine) as db:
        assert (await db.get(UserRecord, "self")).time_zone_mode == "named"
        assert (await db.get(UserRecord, "other")).time_zone is None
    assert (await client.patch("/user/time-zone", json={"mode": "device"})).json()["time_zone"] is None
    if role != "superadmin":
        assert (await client.post("/app-settings/runtime.time_zone", json="UTC")).status_code == 403


async def test_missing_catalog_entry_does_not_break_profile_or_history(api, async_test_db_engine):
    client, _ = api
    await client.post("/app-settings/runtime.time_zone", json="Europe/Berlin")
    async with AsyncSession(async_test_db_engine) as db:
        await db.execute(update(AppSettingValueRecord).where(
            AppSettingValueRecord.key == INSTANCE_ZONE_KEY
        ).values(value='"Retired/Zone"'))
        await db.commit()
    await helpers.invalidate_settings_cache()
    profile = (await client.get("/user/info")).json()
    assert profile["instance_time_zone"] == "Retired/Zone"
    assert not profile["instance_time_zone_available"]
    assert (await client.get("/app-settings")).json()["runtime"]["time_zone"] == "Retired/Zone"
    assert (await client.post("/app-settings/runtime.time_zone", json="UTC")).status_code == 201
    assert "Retired/Zone" in (await client.get("/app-settings/history")).text


@pytest.mark.parametrize("column", ["is_active", "is_verified"])
async def test_stale_identity_cannot_write_after_access_is_revoked(api, async_test_db_engine, column):
    client, _ = api
    async with AsyncSession(async_test_db_engine) as session:
        await session.execute(update(UserRecord).where(UserRecord.id == "self").values({column: False}))
        await session.commit()
    response = await client.patch("/user/time-zone", json={"mode": "named", "time_zone": "Asia/Tokyo"})
    assert response.status_code == 403
    async with AsyncSession(async_test_db_engine) as session:
        account = await session.get(UserRecord, "self")
        assert account.time_zone is None and account.time_zone_mode == "instance"
