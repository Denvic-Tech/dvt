"""Drive the Gateway client through the actual scheduler ASGI boundary."""
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from services.gateway.routes.project import schedule
from services.project_scheduler.deps import get_project_scheduler_manager
from services.project_scheduler.main import app as scheduler_app

from src.clients.scheduler_client import SchedulerClient, get_schedule_client
from src.managers import project_scheduler as mod
from src.modules.app_settings.infra.db_models import AppSettingValueRecord
from src.modules.project.infra.db_models import ProjectRecord


class _SchedulerSession:
    closed = False
    version_override = None
    calls: list[str]

    def __init__(self, client):
        self.client = client
        self.calls = []

    @asynccontextmanager
    async def request(self, method, path, **kwargs):
        self.calls.append(path)
        if self.version_override:
            kwargs["headers"]["X-DVT-Calendar"] = self.version_override
        response = await self.client.request(method, path, **kwargs)
        yield SimpleNamespace(
            content_type="application/json", status=response.status_code,
            json=AsyncMock(return_value=response.json()),
        )


@pytest.mark.asyncio
async def test_zoned_contract(
    gateway_client, router_prefix, test_admin_project, test_admin_user, async_test_db_engine, monkeypatch,
):
    from services.gateway.main import app

    prefix = f"{router_prefix}/projects/scheduler"
    manager = mod.ProjectSchedulerManager()
    manager.scheduler.start(paused=True)
    monkeypatch.setattr(mod, "engine", async_test_db_engine)
    monkeypatch.setattr(mod, "_utcnow", lambda: datetime(2026, 1, 4, 22, tzinfo=UTC))
    project_id = test_admin_project.id
    async with AsyncSession(async_test_db_engine) as session:
        session.add(ProjectRecord(
            id=project_id, name="Example", user_id=test_admin_user.id, organization_id=test_admin_user.organization_id,
        ))
        session.add(AppSettingValueRecord(key="runtime.zoned_schedules_enabled", value="true"))
        await session.commit()
    async with AsyncClient(transport=ASGITransport(app=scheduler_app), base_url="http://internal") as http:
        transport = _SchedulerSession(http)
        client = SchedulerClient(session=transport)
        monkeypatch.setitem(scheduler_app.dependency_overrides, get_project_scheduler_manager, lambda: manager)
        monkeypatch.setitem(app.dependency_overrides, schedule._get_user, lambda: test_admin_user)
        monkeypatch.setitem(app.dependency_overrides, get_schedule_client, lambda: client)
        try:
            caps = await gateway_client.get(f"{prefix}/v2/capabilities")
            assert caps.json()["zoned_schedules_enabled"] is True
            rule = {"project_id": project_id, "cron": "0 9 * * *", "time_zone": "Europe/Moscow"}
            preview = f"{prefix}/v2/preview"
            count = len(transport.calls)
            assert (await gateway_client.post(f"{prefix}/schedule", json=rule)).status_code == 409
            assert (await gateway_client.post(preview, json={**rule, "project_id": "missing"})).status_code == 404
            assert len(transport.calls) == count
            assert (await gateway_client.post(preview, json={**rule, "time_zone": "PST"})).status_code == 422
            forecast = await gateway_client.post(preview, json=rule)
            assert forecast.status_code == 200
            assert forecast.json()["next_runs"][0]["planned_at"] == "2026-01-05T06:00:00Z"
            body = {**rule, "preview_token": forecast.json()["preview_token"]}
            endpoint = f"{prefix}/v2/schedule"
            assert (await gateway_client.post(endpoint, json={**body, "unknown": True})).status_code == 422
            saved = await gateway_client.post(endpoint, json=body)
            assert saved.status_code == 200, saved.json()
            assert saved.json()["time_zone"] == "Europe/Moscow"
            assert saved.json()["scheduled_by_user_id"] == test_admin_user.id
            assert saved.json()["registration_state"] == "registered"
            assert saved.json()["next_run_time"] == "2026-01-05T06:00:00Z"
            assert (await gateway_client.post(endpoint, json=body)).status_code == 409
            version = {"expected_row_version": saved.json()["row_version"]}
            assert (await gateway_client.patch(
                f"{endpoint}/{project_id}", json={**version, "time_zone": None},
            )).status_code == 422
            assert (await gateway_client.patch(
                f"{endpoint}/{project_id}", json={**version, "time_zone": "Europe/Berlin", "preview_token": body["preview_token"]},
            )).status_code == 409
            assert (await gateway_client.patch(
                f"{endpoint}/{project_id}", json={**version, "max_retries": 2},
            )).status_code == 200
            assert (await gateway_client.delete(f"{endpoint}/{project_id}", params=version)).status_code == 409
            assert (await gateway_client.patch(
                f"{prefix}/schedule/{project_id}", json={"disabled": True},
            )).status_code == 409
            assert (await gateway_client.post(
                f"{prefix}/v2/suspend/{project_id}", json={**version, "reason": "test"},
            )).status_code == 403
            assert (await gateway_client.get(f"{prefix}/v2/scheduled")).json()[0]["max_retries"] == 2
            transport.version_override = "other"
            assert (await gateway_client.post(preview, json=rule)).status_code == 409
            assert transport.calls[-1] == "/projects/v2/preview"
        finally:
            await manager.shutdown()
