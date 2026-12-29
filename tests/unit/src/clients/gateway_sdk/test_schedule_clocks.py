"""Check SDK wire details, especially omitted patch fields and explicit null resume."""
import json

import httpx
import pytest
from pydantic import ValidationError

from src.clients.gateway_sdk import DVTAPIError
from src.clients.gateway_sdk.generated.models import (
    ClockCorrection,
    LogEntrySchema,
    ProjectScheduleV2Patch,
    ProjectScheduleV2Request,
    SchedulePreviewRequest,
    ScheduleSuspensionRequest,
    UserTimeZoneUpdate,
)

from .test_gateway_sdk import _build_async_client, _build_sync_client

RULE = {"project_id": "p", "cron": "0 9 * * *", "time_zone": "Europe/Berlin"}
ROW = {**RULE, "row_version": 8, "rule_revision": 2, "next_run_time": "2026-01-05T08:00:00Z"}
FINGERPRINT = "0" * 64


def _respond(request: httpx.Request):  # noqa: PLR0911 - one response per SDK route
    url, method = request.url.path, request.method
    data = json.loads(request.content) if request.content else {}
    if url == "/user/time-zones":
        return httpx.Response(200, json=["UTC", "Europe/Berlin"])
    if url == "/user/time-zone":
        assert method == "PATCH" and data == {"mode": "named", "time_zone": RULE["time_zone"]}
        return httpx.Response(200, json={
            "email": "actor@example.com", "organization_id": "org",
            "time_zone_mode": "named", "time_zone": RULE["time_zone"],
        })
    if url == "/projects/scheduler/clock-holds":
        assert request.url.params["limit"] == "10"
        return httpx.Response(200, json=[{
            "project_id": "p", "run_id": "run", "attempt_number": 1, "reason": "unknown",
            "field": "next_retry_at", "fingerprint": FINGERPRINT, "raw": "2026-01-05T09:00:00",
        }])
    if url == "/projects/scheduler/clock-holds/run/resolve":
        assert data["instant"] == "2026-01-05T08:00:00Z"
        return httpx.Response(204)
    assert url.startswith("/projects/scheduler/v2/")
    suffix = url.removeprefix("/projects/scheduler/v2/")
    if suffix == "capabilities":
        return httpx.Response(200, json={
            "calculation_version": "v1", "zoned_schedules_enabled": True,
            "instance_time_zone": "UTC", "instance_time_zone_revision": 5,
        })
    if suffix == "scheduled":
        return httpx.Response(200, json=[ROW])
    if suffix == "preview":
        assert data == RULE
        return httpx.Response(200, json={
            **RULE, "preview_token": "demo", "calculation_version": "v1", "repeated_slots": [],
            "skipped_slots": [], "next_runs": [{
                "planned_at": ROW["next_run_time"], "local_time": "2026-01-05T09:00:00+01:00",
                "ambiguous": False, "offset_seconds": 3600,
            }],
        })
    if suffix == "schedule":
        assert method == "POST" and data["preview_token"] == "demo" and "expected_row_version" not in data
    elif suffix == "suspend/p":
        assert data == {"expected_row_version": 8, "reason": None}
    elif suffix == "schedule/p" and method == "PATCH":
        if data["expected_row_version"] != 8:
            return httpx.Response(409, json={"detail": "stale"})
        assert data == {"expected_row_version": 8, "max_retries": 2}
    else:
        assert suffix == "schedule/p" and method == "DELETE"
        assert request.url.params["expected_row_version"] == "8"
        return httpx.Response(200, json={"success": True, "message": "deleted", "project_id": "p"})
    return httpx.Response(200, json=ROW)


@pytest.mark.asyncio
@pytest.mark.parametrize("use_async", [True, False])
async def test_clock_methods(use_async):
    client = await _build_async_client(_respond) if use_async else _build_sync_client(_respond)
    calendar = client.projects.scheduler.v2

    async def call(fn, **kwargs):
        return (await fn(**kwargs)) if use_async else fn(**kwargs)

    try:
        assert "Europe/Berlin" in await call(client.user.time_zones)
        own = await call(client.user.update_time_zone, data=UserTimeZoneUpdate(mode="named", time_zone=RULE["time_zone"]))
        assert own.time_zone == RULE["time_zone"]
        assert (await call(calendar.capabilities)).zoned_schedules_enabled
        p = await call(calendar.preview, data=SchedulePreviewRequest(**RULE))
        assert p.next_runs[0].offset_seconds == 3600
        r = await call(calendar.schedule.create, data=ProjectScheduleV2Request(**RULE, preview_token=p.preview_token))
        assert r.time_zone == RULE["time_zone"] and r.row_version == 8
        assert (await call(calendar.scheduled))[0].next_run_time == p.next_runs[0].planned_at
        await call(calendar.schedule.update, id="p", data=ProjectScheduleV2Patch(expected_row_version=8, max_retries=2))
        with pytest.raises(DVTAPIError) as stale:
            await call(calendar.schedule.update, id="p", data={"expected_row_version": 1, "max_retries": 2})
        assert stale.value.status_code == 409
        await call(calendar.suspend, id="p", data=ScheduleSuspensionRequest(expected_row_version=8, reason=None))
        holds = client.projects.scheduler.clock_holds
        hold = (await call(holds.list, limit=10))[0]
        correction = ClockCorrection(
            fingerprint=hold.fingerprint, instant=r.next_run_time, source_zone=r.time_zone, evidence="record",
        )
        assert await call(holds.resolve, run_id=hold.run_id, data=correction) is None
        assert (await call(calendar.schedule.delete, id="p", expected_row_version=8)).success
    finally:
        if use_async:
            await client.aclose()
        else:
            client.close()


def test_reject_offsetless_correction():
    with pytest.raises(ValidationError):
        ClockCorrection(
            fingerprint=FINGERPRINT, instant="2026-01-01T00:00:00", source_zone="UTC", evidence="source",
        )


def test_unknown_log_clock_remains_raw():
    raw = "2026-01-05T09:00:00"
    event = LogEntrySchema(
        created_at=raw, service_name="worker", level="INFO", message="test",
        unresolved_times={"created_at": {"raw": raw, "instant": None, "status": "unknown"}},
    )
    assert event.created_at == event.unresolved_times["created_at"].raw == raw
    assert event.unresolved_times["created_at"].instant is None


def test_unknown_schedule_lease_is_not_assumed_utc():
    from src.clients.gateway_sdk.generated.models import ProjectScheduleRunChainResponse

    raw = "2026-11-01T01:30:00"
    chain = ProjectScheduleRunChainResponse(
        run_id="r", state="STARTING", attempt_number=1, max_attempts=2, started_at=raw,
        unresolved_times={"started_at": {"raw": raw, "instant": None, "status": "unknown"}},
    )
    assert chain.started_at == chain.unresolved_times["started_at"].raw
    assert chain.unresolved_times["started_at"].instant is None
