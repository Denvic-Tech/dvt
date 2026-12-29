"""Durable calendar operations. The caller holds the schedule row lock until commit."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from core.time_zones import zone_info

from src.crud import project_schedule_run
from src.modules.app_settings.public.time_zones import TimeZoneSettings
from src.modules.project.domain.calendar import schedule_edit_version
from src.modules.project.infra.db_models import ProjectScheduleRecord, ScheduleOccurrenceRecord
from src.modules.project.infra.schedule_calendar import calculation_version, forecast, preview
from src.schemas.internal.project_scheduler import SchedulePreviewRequest, SchedulePreviewResponse

GRACE = timedelta(seconds=1)
RETRY_FIELDS = {"max_retries", "retry_delay_seconds", "retry_backoff", "retry_max_delay_seconds"}


def utc(value: datetime | None) -> datetime | None:
    """Only for our aware columns. SQLite test databases strip the offset."""
    if value is None:
        return None
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def check_version(
    schedule: ProjectScheduleRecord | None, expected: int | None, *, legacy: bool, retry_only: bool = False,
) -> None:
    if legacy:
        if schedule and schedule.time_zone != "UTC" and not retry_only:
            raise HTTPException(409, "This schedule requires a time zone aware client")
        return
    current = schedule_edit_version(schedule.id, schedule.row_version) if schedule else None
    if current != expected:
        raise HTTPException(409, "The schedule changed. Reload it before saving")


def checked_preview(
    request: SchedulePreviewRequest, settings: TimeZoneSettings, now: datetime,
    *, existing_rule: bool = False,
) -> SchedulePreviewResponse:
    if request.instance_revision is not None and (
        str(settings.revision) != request.instance_revision or settings.time_zone != request.time_zone
    ):
        raise HTTPException(409, "The installation default changed. Refresh the preview")
    try:
        return preview(request, now, existing_rule=existing_rule)
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc


def validate_calendar_change(
    *, project_id: str, cron: str, name: str, settings: TimeZoneSettings,
    token: str | None, instance_revision: str | None, now: datetime, previous_name: str,
    existing_rule: bool,
) -> SchedulePreviewResponse:
    result = checked_preview(SchedulePreviewRequest(
        project_id=project_id, cron=cron, time_zone=name, instance_revision=instance_revision,
    ), settings, now, existing_rule=existing_rule)
    if (result.time_zone != "UTC" or previous_name != "UTC") and not settings.zoned_schedules_enabled:
        raise HTTPException(409, "Named schedule writes are disabled")
    if token != result.preview_token:
        raise HTTPException(409, "The forecast has changed or is missing. Preview the rule again")
    return result


def advance(schedule: ProjectScheduleRecord, after: datetime) -> None:
    # High-water survives retention, operational suspension and stale callbacks.
    floor = utc(schedule.last_planned_at)
    result = forecast(schedule.cron, schedule.time_zone, max(after, floor) if floor else after, count=1)
    schedule.next_planned_at = result.next_runs[0].planned_at
    schedule.pending_gaps = [gap.isoformat(timespec="minutes") for gap in result.skipped_slots] or None
    schedule.calendar_version = calculation_version()


def audit_control(
    schedule: ProjectScheduleRecord, disposition: str, now: datetime, *,
    actor: str | None = None, reason: str | None = None, since: datetime | None = None,
) -> ScheduleOccurrenceRecord:
    # Control and downtime records occupy a distinct key space from civil slots.
    return ScheduleOccurrenceRecord(
        schedule_id=schedule.id, rule_revision=schedule.rule_revision, cron=schedule.cron,
        time_zone=schedule.time_zone, local_slot=f"control/{uuid4()}", observed_at=now,
        disposition=disposition, operator_id=actor, reason=reason,
        skipped_until=now if since else None, planned_at=since,
    )


def _record(
    schedule: ProjectScheduleRecord, now: datetime, disposition: str, *, run_id: str | None = None,
) -> ScheduleOccurrenceRecord:
    planned_at = utc(schedule.next_planned_at)
    local = planned_at.astimezone(zone_info(schedule.time_zone))
    return ScheduleOccurrenceRecord(
        schedule_id=schedule.id, rule_revision=schedule.rule_revision, cron=schedule.cron,
        time_zone=schedule.time_zone, local_slot=local.replace(tzinfo=None).isoformat(timespec="minutes"),
        offset_seconds=int(local.utcoffset().total_seconds()), planned_at=planned_at,
        observed_at=now, disposition=disposition, run_id=run_id,
        skipped_until=now if now - planned_at > GRACE else None,
    )


async def claim(
    session: AsyncSession, schedule: ProjectScheduleRecord, *, now: datetime, skip: str | None = None,
) -> ScheduleOccurrenceRecord:
    """Advance, record and admit at most one chain in a single DB transaction."""
    due = utc(schedule.next_planned_at)
    if skip is None and now - due > GRACE:
        skip = "late"
    if skip is None and await project_schedule_run.get_active_run(session, schedule_id=schedule.id):
        skip = "overlap"
    run_id = None
    if skip is None:
        run = await project_schedule_run.create_project_schedule_run(
            session, schedule=schedule, scheduled_at=now,
        )
        run_id = run.id
    for gap in schedule.pending_gaps or ():
        session.add(ScheduleOccurrenceRecord(
            schedule_id=schedule.id, rule_revision=schedule.rule_revision, cron=schedule.cron,
            time_zone=schedule.time_zone, local_slot=gap, observed_at=now, disposition="dst_gap",
        ))
    event = _record(schedule, now, skip or "admitted", run_id=run_id)
    session.add(event)
    schedule.last_planned_at = due
    advance(schedule, now)
    return event


async def latest_occurrences(session: AsyncSession, schedule_ids: list[str], run_ids: list[str]):
    if not schedule_ids:
        return {}, {}
    item = ScheduleOccurrenceRecord
    # A DST skip is reported at the next wakeup. Prefer the actual wakeup on ties.
    rank = sa.func.row_number().over(
        partition_by=item.schedule_id,
        order_by=(item.observed_at.desc(), item.planned_at.desc().nulls_last(), item.id.desc()),
    ).label("row_rank")
    ranked = sa.select(item.id, rank).where(item.schedule_id.in_(schedule_ids)).subquery()
    query = sa.select(item).join(ranked, ranked.c.id == item.id).where(ranked.c.row_rank == 1)
    events = {event.schedule_id: event for event in (await session.scalars(query)).all()}
    linked = {}
    if run_ids:
        for event in await session.scalars(sa.select(item).where(item.run_id.in_(run_ids))):
            linked[event.run_id] = event
    return events, linked
