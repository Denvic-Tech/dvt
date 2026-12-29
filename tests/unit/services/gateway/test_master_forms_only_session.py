"""Real Gateway login and role changes against the isolated SQLite fixture."""

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlmodel.ext.asyncio.session import AsyncSession
from usrak.core.db import get_db
from usrak.core.dependencies import config_provider

from services.gateway.auth_app import create_auth_app
from services.gateway.deps.websocket import get_websocket_manager
from services.gateway.main_router import router

from src.crud.admin.user import create_user
from src.db import get_async_session
from src.models import OrganizationRecord
from src.modules.user.infra.db_models import UserRecord


@pytest.mark.asyncio
async def test_assign_restrict_and_restore_signed_in_account(
    async_test_db_engine, tmp_path, monkeypatch
):
    # AuthApp installs process-level configuration. Restore the previous app
    # after the test, and keep test cookies and the token ledger local.
    monkeypatch.setattr(config_provider, "app_config", None)
    monkeypatch.setattr(config_provider, "router_config", None)
    auth = create_auth_app()
    config = config_provider.get_app_config()
    config.LMDB_PATH = str(tmp_path / "auth")
    app = FastAPI()
    app.include_router(router)
    app.mount("/auth", auth)

    async def database():
        async with AsyncSession(async_test_db_engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_async_session] = database
    app.dependency_overrides[get_db] = database
    auth.dependency_overrides[get_db] = database

    password = "ExamplePass123!"
    async with AsyncSession(async_test_db_engine) as session:
        session.add(OrganizationRecord(id="org", name="Example"))
        await session.flush()
        await create_user(
            session,
            email="admin@example.com",
            username="admin",
            password=password,
            role="admin",
            organization_id="org",
        )
        await session.commit()

    async def sign_in(client, email):
        response = await client.post(
            "/auth/sign-in", json={"email": email, "password": password, "auth_provider": "email"}
        )
        assert response.status_code == 200

    manager = get_websocket_manager()
    monkeypatch.setattr(manager, "active_connections", {})
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver") as admin,
        AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver") as operator,
    ):
        await sign_in(admin, "admin@example.com")
        email = "operator@example.com"
        created = await admin.post(
            "/admin/users",
            json={
                "user_name": "operator",
                "email": email,
                "password": password,
                "role": "master_forms_only",
            },
        )
        assert created.status_code == 200
        async with AsyncSession(async_test_db_engine) as session:
            user_id = await session.scalar(select(UserRecord.id).where(UserRecord.email == email))
        assert user_id
        await sign_in(operator, email)
        assert (await operator.get("/user/info")).json()["permissions"] == ["master_forms"]
        assert (await operator.get("/master-forms")).status_code == 200
        assert (await operator.get("/auth/api-tokens")).status_code == 403
        assert (await operator.get("/projects")).status_code == 403
        assert (await operator.get("/admin/users")).status_code == 403
        for url in ("/admin/users", f"/auth/admin/users/{user_id}"):
            restored = await admin.patch("/admin/users", json={"user_id": user_id, "role": "user"})
            assert restored.status_code == 200
            assert (await operator.get("/config/expressions")).status_code == 200
            socket = AsyncMock()
            other = AsyncMock()
            manager.active_connections.update(
                {f"{user_id}:project": socket, "other:project": other}
            )
            payload = {"role": "master_forms_only"}
            if url == "/admin/users":
                payload["user_id"] = user_id
            changed = await admin.patch(url, json=payload)
            assert changed.status_code == 200
            assert (await operator.get("/config/expressions")).status_code == 403
            assert (await operator.get("/master-forms")).status_code == 200
            socket.close.assert_awaited_once_with(code=1008)
            assert manager.active_connections == {"other:project": other}
        assert (await operator.post("/auth/logout")).status_code == 200
        assert (await operator.get("/user/info")).status_code == 401
