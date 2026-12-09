from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from services.installation_manager.api import build_router
from services.installation_manager.domain.models import Job, JobKind, JobState
from services.installation_manager.infrastructure.job_store import InMemoryJobStore


def _app(jobs: InMemoryJobStore) -> FastAPI:
    app = FastAPI()
    app.include_router(
        build_router(
            settings=MagicMock(),
            install_use_case=MagicMock(),
            update_use_case=MagicMock(),
            status_service=MagicMock(),
            jobs=jobs,
            library=MagicMock(),
        )
    )
    return app


@pytest.mark.asyncio
async def test_current_job_summary_returns_no_logs_or_steps() -> None:
    jobs = InMemoryJobStore()
    job = Job(JobKind.UPDATE, [("pull", "Pull images")])
    job.version = "1.2.3"
    job.log("sensitive log line")
    jobs.start(job)

    async with AsyncClient(
        transport=ASGITransport(app=_app(jobs)),
        base_url="http://test",
    ) as client:
        response = await client.get("/api/jobs/current/summary")

    assert response.status_code == 200
    assert response.json() == {
        "id": job.id,
        "kind": "update",
        "state": "running",
        "version": "1.2.3",
        "started_at": job.started_at.isoformat(),
        "finished_at": None,
    }
    assert "log" not in response.json()
    assert "steps" not in response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [JobState.SUCCEEDED, JobState.FAILED])
async def test_current_job_summary_returns_terminal_state(state: JobState) -> None:
    jobs = InMemoryJobStore()
    job = Job(JobKind.UPDATE, [])
    jobs.start(job)
    job.finish(state)

    async with AsyncClient(
        transport=ASGITransport(app=_app(jobs)),
        base_url="http://test",
    ) as client:
        response = await client.get("/api/jobs/current/summary")

    assert response.status_code == 200
    assert response.json()["state"] == state.value
    assert response.json()["finished_at"] is not None


@pytest.mark.asyncio
async def test_current_job_summary_returns_404_without_job() -> None:
    async with AsyncClient(
        transport=ASGITransport(app=_app(InMemoryJobStore())),
        base_url="http://test",
    ) as client:
        response = await client.get("/api/jobs/current/summary")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_old_screens_may_still_send_the_mcp_secret() -> None:
    install_use_case = MagicMock()
    install_use_case.start.return_value = Job(JobKind.INSTALL, [])
    update_use_case = MagicMock()
    update_use_case.start.return_value = Job(JobKind.UPDATE, [])
    app = FastAPI()
    app.include_router(
        build_router(
            settings=MagicMock(),
            install_use_case=install_use_case,
            update_use_case=update_use_case,
            status_service=MagicMock(),
            jobs=InMemoryJobStore(),
            library=MagicMock(),
        )
    )
    secret = {"ai_mcp_enabled": True, "ai_mcp_internal_secret": "short"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        install = await client.post("/api/install", json={"version": "2.0.0", **secret})
        update = await client.post("/api/update", json={"version": "2.0.0", **secret})

    assert (install.status_code, update.status_code) == (202, 202)
    assert install_use_case.start.call_args.args[0].ai_mcp_enabled is True
    assert update_use_case.start.call_args.args[0].ai_mcp_enabled is True
