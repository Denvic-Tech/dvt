from __future__ import annotations

from types import SimpleNamespace

import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from services.gateway.routes.app_settings.main_router import router as app_settings_router

from src.db import get_async_session
from src.modules.app_settings.infra.db_models import AppSettingValueRecord
from src.modules.app_settings.public import constants, helpers
from src.modules.user.infra.fastapi.dependencies import usrak_get_user_access_only

ADMIN = SimpleNamespace(id="admin-1", role="admin", is_verified=True, is_active=True)
SUPERADMIN = SimpleNamespace(id="superadmin-1", role="superadmin", is_verified=True, is_active=True)


@pytest_asyncio.fixture(autouse=True)
async def clear_app_settings_cache():
    await constants._CACHE.invalidate()
    yield
    await constants._CACHE.invalidate()


@pytest.fixture
def current_user():
    return {"user": SUPERADMIN}


@pytest.fixture
async def client(async_test_db_session, current_user):
    app = FastAPI()

    async def override_get_async_session():
        yield async_test_db_session

    app.include_router(app_settings_router, prefix="/api")
    app.dependency_overrides[get_async_session] = override_get_async_session
    app.dependency_overrides[usrak_get_user_access_only] = lambda: current_user["user"]

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as async_client:
        yield async_client


async def stored_values(session) -> dict[str, str | None]:
    rows = (await session.execute(sa.select(AppSettingValueRecord))).scalars().all()
    return {row.key: row.value for row in rows}


@pytest.mark.parametrize(("method", "path"), [
    ("GET", ""), ("GET", "/definitions"), ("GET", "/history"),
    ("GET", "/dcc.url"), ("GET", "/dcc.password/history"),
    ("DELETE", "/ai_mcp.enabled"), ("POST", ""), ("POST", "/dcc.url"),
])
async def test_admin_has_no_access_to_instance_settings(
    client, current_user, method, path, async_test_db_session,
):
    current_user["user"] = ADMIN
    response = await client.request(method, "/api/app-settings" + path, json=(
        {"dcc": {"url": "https://dcc.example"}} if not path else "https://dcc.example"
    ))
    assert response.status_code == 403
    assert await stored_values(async_test_db_session) == {}


async def test_superadmin_can_set_and_delete_superadmin_only_setting(
    client,
    current_user,
    async_test_db_session,
):
    current_user["user"] = SUPERADMIN

    set_response = await client.post("/api/app-settings/ai_mcp.enabled", json=True)

    assert set_response.status_code == 201
    assert await helpers.get_setting_value("ai_mcp.enabled", session=async_test_db_session) is True

    delete_response = await client.delete("/api/app-settings/ai_mcp.enabled")

    assert delete_response.status_code == 204
    assert await stored_values(async_test_db_session) == {}


async def test_superadmin_can_set_dcc_setting(client, async_test_db_session):
    response = await client.post("/api/app-settings/dcc.url", json="https://dcc.example")

    assert response.status_code == 201
    assert "dcc.url" in await stored_values(async_test_db_session)


@pytest.mark.parametrize("method", ["post", "delete"])
async def test_unknown_key_still_returns_404(client, method):
    if method == "post":
        response = await client.post("/api/app-settings/missing.key", json="value")
    else:
        response = await client.delete("/api/app-settings/missing.key")

    assert response.status_code == 404
    assert response.json()["detail"] == "App setting key not found"


async def test_secret_is_write_only_and_history_is_redacted(client, async_test_db_session):
    url = "/api/app-settings"
    secret = "synthetic-private-value"
    response = await client.post(url + "/dcc.password", json=secret)
    assert response.status_code == 201 and response.json() == "**********"
    for path in ("", "/dcc.password", "/history", "/dcc.password/history"):
        result = await client.get(url + path)
        assert result.status_code == 200 and secret not in result.text
        if path.endswith("/history"):
            assert result.json()[0]["new_value"] is None
            assert result.json()[0]["changed_by"] == SUPERADMIN.id
    assert (await client.post(url, json={"dcc": {"password": "**********"}})).status_code == 422
    assert await helpers.get_setting_value("dcc.password", session=async_test_db_session) == secret
    result = await client.post(url, json={"dcc": {"password": None}})
    assert result.status_code == 200 and result.json()["dcc"]["password"] is None


async def test_max_duration_can_be_reset_and_history_restored(client):
    path = "/api/app-settings"
    for value in (True, 1.2, -1, 0):
        res = await client.post(path, json={"runtime": {"max_task_duration_sec": value}})
        assert res.status_code == 422
    for value in (120, None):
        res = await client.post(path, json={"runtime": {"max_task_duration_sec": value}})
        assert res.status_code == 200 and res.json()["runtime"]["max_task_duration_sec"] == value
    latest = (await client.get(path + "/history")).json()[0]
    assert latest["old_value"] == 120 and latest["new_value"] is None
    assert (await client.delete(path + "/dcc.connector_id")).status_code == 422
    assert (await client.post(path, json={"runtime": {"tasks_per_child": 2}})).status_code == 422


async def test_superadmin_bulk_save_changes_restricted_value(
    client,
    current_user,
    async_test_db_session,
):
    current_user["user"] = SUPERADMIN

    response = await client.post(
        "/api/app-settings",
        json={"ai_mcp": {"enabled": True, "skills_fetch_interval_sec": 7200}},
    )

    assert response.status_code == 200
    assert response.json()["ai_mcp"]["enabled"] is True
    assert response.json()["ai_mcp"]["skills_fetch_interval_sec"] == 7200
    assert set(await stored_values(async_test_db_session)) == {
        "ai_mcp.enabled",
        "ai_mcp.skills_fetch_interval_sec",
    }


async def test_skills_fetch_interval_below_minimum_is_rejected(client, current_user):
    current_user["user"] = SUPERADMIN

    response = await client.post(
        "/api/app-settings/ai_mcp.skills_fetch_interval_sec",
        json=3599,
    )

    assert response.status_code == 422
    assert "3600" in response.json()["detail"]


@pytest.mark.parametrize(
    ("method", "path", "payload", "expected"),
    [
        ("post", "/api/app-settings/dcc.url", "https://new.example", "https://new.example"),
        ("post", "/api/app-settings", {"dcc": {"url": "https://new.example"}}, "https://new.example"),
        ("delete", "/api/app-settings/dcc.url", None, None),
    ],
)
async def test_route_write_is_visible_to_next_read_despite_stale_read_before_commit(
    client,
    async_test_db_session,
    monkeypatch,
    method,
    path,
    payload,
    expected,
):
    await helpers.set_setting_value("dcc.url", "https://old.example", session=async_test_db_session)
    await async_test_db_session.commit()

    # A concurrent read between the use case's flush and the route's commit caches the
    # value that is committed at that moment: the old one.
    stale_settings = await helpers.get_app_settings(session=async_test_db_session)
    assert stale_settings.dcc.url == "https://old.example"
    real_commit = async_test_db_session.commit

    async def commit_after_concurrent_read():
        await constants._CACHE.set(stale_settings)
        await real_commit()

    monkeypatch.setattr(async_test_db_session, "commit", commit_after_concurrent_read)

    if method == "post":
        response = await client.post(path, json=payload)
    else:
        response = await client.delete(path)

    assert response.status_code < 300
    assert (
        await helpers.get_setting_value("dcc.url", session=async_test_db_session) == expected
    )
