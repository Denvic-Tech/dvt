"""Explicit operator repair of ambiguous schedule deadlines, never a redispatch API."""

from datetime import UTC
from uuid import uuid4

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from core.time_zones import validate_time_zone

from src.crud import project_schedule_run as runs
from src.db.fastapi.dependencies import AsyncSessionDepends
from src.models.clock_resolution import ClockResolutionRecord
from src.modules.project.domain import ProjectScheduleRunStatus
from src.modules.project.infra.db_models import (
    ProjectRecord,
    ProjectScheduleRecord,
    ProjectScheduleRunRecord,
)
from src.modules.task_execution.infra.admission import task_admission_state
from src.utils.access_control import get_access_scope
from src.utils.event_clocks import candidates, clock_fingerprint

from .schedule import UserDepends

router = APIRouter(prefix="/scheduler/clock-holds", tags=["Project Scheduler"])


class ClockHold(BaseModel):
    project_id: str
    run_id: str
    reason: str
    field: str
    raw: str | None
    attempt_number: int
    fingerprint: str


class ClockCorrection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    instant: AwareDatetime
    source_zone: str
    evidence: str = Field(
        min_length=1, max_length=512, description="Evidence reference, no secrets"
    )

    @field_validator("source_zone")
    @classmethod
    def valid_zone(cls, name: str) -> str:
        return validate_time_zone(name)


def _holds(user):
    run = ProjectScheduleRunRecord
    scope = get_access_scope(user)
    query = (
        sa.select(run, ProjectScheduleRecord.project_id)
        .join(ProjectScheduleRecord, ProjectScheduleRecord.id == run.schedule_id)
        .join(ProjectRecord, ProjectRecord.id == ProjectScheduleRecord.project_id)
        .where(
            run.clock_hold_reason.is_not(None),
            run.finished_at.is_(None),
            ProjectRecord.is_deleted.is_(False),
            ProjectScheduleRecord.disabled.is_(False),
        )
    )
    if scope.organization_id is not None:
        query = query.where(ProjectRecord.organization_id == scope.organization_id)
    if scope.owner_user_id is not None:
        query = query.where(ProjectRecord.user_id == scope.owner_user_id)
    return query


def _describe(run: ProjectScheduleRunRecord, project_id: str) -> ClockHold:
    field = "next_retry_at" if run.clock_hold_reason == runs.RETRY_HOLD else runs.lease_field(run)
    raw = getattr(run, field)
    return ClockHold(
        project_id=project_id,
        run_id=run.id,
        reason=run.clock_hold_reason,
        field=field,
        raw=raw.isoformat() if raw else None,
        attempt_number=run.attempt_number,
        fingerprint=clock_fingerprint(
            run.id,
            run.schedule_id,
            run.status,
            run.attempt_number,
            run.current_task_id,
            run.updated_at,
            run.clock_hold_reason,
            field,
            raw,
            getattr(run, f"{field}_utc"),
        ),
    )


@router.get("", response_model=list[ClockHold])
async def list_clock_holds(
    session: AsyncSessionDepends,
    user: UserDepends,
    limit: int = Query(default=100, ge=1, le=500),
    after: str | None = None,
):
    query = _holds(user)
    if after is not None:
        query = query.where(ProjectScheduleRunRecord.id > after)
    rows = await session.execute(query.order_by(ProjectScheduleRunRecord.id).limit(limit))
    return [_describe(run, project_id) for run, project_id in rows]


@router.post("/{run_id}/resolve", status_code=204)
async def resolve_clock_hold(
    run_id: str,
    request: ClockCorrection,
    session: AsyncSessionDepends,
    user: UserDepends,
) -> None:
    gate = await task_admission_state(session, lock=True)
    if gate.operation_id or gate.worker_operation_id:
        raise HTTPException(409, "Wait for task admission to reopen")
    row = (
        await session.execute(
            _holds(user)
            .where(ProjectScheduleRunRecord.id == run_id)
            .with_for_update(of=ProjectScheduleRunRecord)
        )
    ).first()
    if row is None:
        raise HTTPException(404, "Active clock hold not found")
    run, project_id = row
    hold = _describe(run, project_id)
    retry = hold.reason == runs.RETRY_HOLD
    valid_status = (
        run.status == ProjectScheduleRunStatus.WAITING_RETRY
        if retry
        else run.status in (ProjectScheduleRunStatus.STARTING, ProjectScheduleRunStatus.RUNNING)
    )
    if (
        not valid_status
        or hold.fingerprint != request.fingerprint
        or runs.chain_instant(run, hold.field) is not None
        or await runs.get_attempt_task(
            session, run_id=run.id, attempt_number=run.attempt_number + int(retry)
        )
        is not None
    ):
        raise HTTPException(409, "The chain changed. Reload it before resolving")
    raw = getattr(run, hold.field)
    instant = request.instant.astimezone(UTC)
    if raw is not None and instant not in candidates(raw, request.source_zone):
        raise HTTPException(422, "The instant must match the original reading in the evidence zone")

    session.add(
        ClockResolutionRecord(
            batch_id=str(uuid4()),
            source_table=run.__tablename__,
            row_key={"id": run.id},
            field_name=hold.field,
            fingerprint=hold.fingerprint,
            source_zone=request.source_zone,
            actor=user.id,
            evidence=request.evidence,
            instant=instant,
        )
    )
    # Keep the original wall time and updated_at intact, particularly on fallback leases.
    table = ProjectScheduleRunRecord.__table__
    values = {
        f"{hold.field}_utc": instant,
        "clock_hold_reason": None,
        "updated_at": table.c.updated_at,
    }
    await session.execute(table.update().where(table.c.id == run.id).values(**values))
    await session.commit()
