from fastapi import HTTPException, Request

from src.schemas.http.common import CommonResponse


class ScheduleResponse(CommonResponse):
    project_id: str


async def reject_legacy_calendar_fields(request: Request) -> None:
    """A zoned request accidentally sent to v1 must never be accepted as UTC."""
    if not await request.body():
        return  # Leave missing-body validation to FastAPI.
    try:
        payload = await request.json()
    except (ValueError, UnicodeError):
        return  # Non-JSON requests still fail the typed body contract.
    if isinstance(payload, dict) and payload.keys() & {
        "time_zone", "preview_token", "expected_row_version", "instance_revision",
    }:
        raise HTTPException(409, "Use the v2 schedule endpoint for calendar-aware writes")
