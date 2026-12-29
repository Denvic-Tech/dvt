from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from src.modules.project.domain import ProjectScheduleRunStatus
from src.modules.project.infra.db_models import ProjectScheduleRecord, ProjectScheduleRunRecord
from src.modules.task_execution.infra.db_models import TaskRecord

ACTIVE_RUN_STATUSES = (
    ProjectScheduleRunStatus.PENDING,
    ProjectScheduleRunStatus.STARTING,
    ProjectScheduleRunStatus.RUNNING,
    ProjectScheduleRunStatus.WAITING_RETRY,
)


RETRY_HOLD = "UNRESOLVED_RETRY_DEADLINE"
LEASE_HOLD = "UNRESOLVED_ATTEMPT_START"


def chain_instant(run: ProjectScheduleRunRecord, field: str) -> datetime | None:
    """Only a shadow or an explicitly aware in-memory value is an instant."""
    shadow = getattr(run, f"{field}_utc", None)
    if shadow is not None:
        # The SQLite test backend strips offsets even from timezone=True.
        return shadow.replace(tzinfo=UTC) if shadow.utcoffset() is None else shadow.astimezone(UTC)
    raw = getattr(run, field)
    return raw.astimezone(UTC) if raw is not None and raw.utcoffset() is not None else None


def lease_field(run: ProjectScheduleRunRecord) -> str:
    return "attempt_started_at" if run.attempt_started_at is not None else "updated_at"


def set_instant(run: ProjectScheduleRunRecord, field: str, value: datetime | None) -> None:
    if value is not None:
        if value.utcoffset() is None:
            raise ValueError(f"An offset is required for {field}")
        value = value.astimezone(UTC)
    setattr(run, field, value)
    setattr(run, f"{field}_utc", value)


def _attempt_exists():
    run = ProjectScheduleRunRecord
    return sa.exists().where(
        TaskRecord.schedule_run_id == run.id,
        TaskRecord.schedule_attempt
        == sa.case(
            (
                run.status.in_(
                    (ProjectScheduleRunStatus.PENDING, ProjectScheduleRunStatus.WAITING_RETRY)
                ),
                run.attempt_number + 1,
            ),
            else_=run.attempt_number,
        ),
    )


async def protect_unresolved_chains(session: AsyncSession) -> int:
    """Fence ambiguous upgrade rows before launching the first reconciliation loop."""
    run = ProjectScheduleRunRecord
    retry = run.status == ProjectScheduleRunStatus.WAITING_RETRY
    lease = sa.case(
        (run.attempt_started_at.is_not(None), run.attempt_started_at_utc),
        else_=run.updated_at_utc,
    )
    result = await session.execute(
        sa.update(run)
        .where(
            run.finished_at.is_(None),
            run.clock_hold_reason.is_(None),
            sa.or_(
                sa.and_(retry, run.next_retry_at_utc.is_(None)),
                sa.and_(
                    run.status.in_(
                        (ProjectScheduleRunStatus.STARTING, ProjectScheduleRunStatus.RUNNING)
                    ),
                    lease.is_(None),
                ),
            ),
            ~_attempt_exists(),
        )
        # Explicitly suppress onupdate: updated_at can itself be the raw lease origin.
        .values(
            clock_hold_reason=sa.case((retry, RETRY_HOLD), else_=LEASE_HOLD),
            updated_at=run.updated_at,
        )
        .execution_options(synchronize_session=False)
    )
    return result.rowcount


async def hold_clock(session: AsyncSession, run_id: str, reason: str) -> None:
    run = ProjectScheduleRunRecord
    await session.execute(
        sa.update(run)
        .where(run.id == run_id)
        .values(clock_hold_reason=reason, updated_at=run.updated_at)
    )


async def create_project_schedule_run(
    session: AsyncSession,
    *,
    schedule: ProjectScheduleRecord,
    scheduled_at: datetime,
) -> ProjectScheduleRunRecord:
    run = ProjectScheduleRunRecord(
        schedule_id=schedule.id,
        status=ProjectScheduleRunStatus.PENDING,
        scheduled_at=scheduled_at,
        max_retries=schedule.max_retries,
        retry_delay_seconds=schedule.retry_delay_seconds,
        retry_backoff=schedule.retry_backoff,
        retry_max_delay_seconds=schedule.retry_max_delay_seconds,
        mode=schedule.mode,
        force_exec=schedule.force_exec,
        scheduled_by_user_id=schedule.scheduled_by_user_id,
    )
    set_instant(run, "scheduled_at", scheduled_at)
    session.add(run)
    await session.flush()
    return run


async def get_active_run(
    session: AsyncSession,
    *,
    schedule_id: str,
    for_update: bool = False,
) -> ProjectScheduleRunRecord | None:
    stmt = (
        sa.select(ProjectScheduleRunRecord)
        .where(
            ProjectScheduleRunRecord.schedule_id == schedule_id,
            ProjectScheduleRunRecord.finished_at.is_(None),
        )
        .order_by(ProjectScheduleRunRecord.created_at.desc())
        .limit(1)
    )
    if for_update:
        # Disable/delete must not report success while a locked retry survives.
        stmt = stmt.with_for_update()
    return (await session.execute(stmt)).scalars().first()


async def get_run_by_id(
    session: AsyncSession,
    *,
    run_id: str,
    for_update: bool = False,
) -> ProjectScheduleRunRecord | None:
    stmt = sa.select(ProjectScheduleRunRecord).where(ProjectScheduleRunRecord.id == run_id)
    if for_update:
        stmt = stmt.with_for_update(skip_locked=True)
    return (await session.execute(stmt)).scalars().first()


async def get_latest_runs_by_schedule_ids(
    session: AsyncSession,
    *,
    schedule_ids: Sequence[str],
) -> dict[str, ProjectScheduleRunRecord]:
    if not schedule_ids:
        return {}

    row_number = (
        sa.func.row_number()
        .over(
            partition_by=ProjectScheduleRunRecord.schedule_id,
            order_by=(
                ProjectScheduleRunRecord.finished_at.is_(None).desc(),
                ProjectScheduleRunRecord.created_at_utc.desc().nulls_last(),
                ProjectScheduleRunRecord.created_at.desc(),
                ProjectScheduleRunRecord.id.desc(),
            ),
        )
        .label("run_rank")
    )
    ranked = (
        sa.select(ProjectScheduleRunRecord.id.label("id"), row_number)
        .where(ProjectScheduleRunRecord.schedule_id.in_(schedule_ids))
        .subquery()
    )
    stmt = (
        sa.select(ProjectScheduleRunRecord)
        .join(ranked, ranked.c.id == ProjectScheduleRunRecord.id)
        .where(ranked.c.run_rank == 1)
    )
    runs = (await session.execute(stmt)).scalars().all()
    return {run.schedule_id: run for run in runs}


async def get_reconcilable_runs(
    session: AsyncSession,
    *,
    now: datetime,
    limit: int = 100,
) -> list[ProjectScheduleRunRecord]:
    stmt = (
        sa.select(ProjectScheduleRunRecord)
        .where(
            ProjectScheduleRunRecord.finished_at.is_(None),
            ProjectScheduleRunRecord.status.in_(ACTIVE_RUN_STATUSES),
            sa.or_(ProjectScheduleRunRecord.clock_hold_reason.is_(None), _attempt_exists()),
            sa.or_(
                ProjectScheduleRunRecord.status.in_(
                    (
                        ProjectScheduleRunStatus.PENDING,
                        ProjectScheduleRunStatus.STARTING,
                        ProjectScheduleRunStatus.RUNNING,
                    )
                ),
                sa.and_(
                    ProjectScheduleRunRecord.status == ProjectScheduleRunStatus.WAITING_RETRY,
                    sa.or_(
                        ProjectScheduleRunRecord.next_retry_at_utc <= now,
                        ProjectScheduleRunRecord.next_retry_at_utc.is_(None),
                    ),
                ),
            ),
        )
        .order_by(
            ProjectScheduleRunRecord.updated_at_utc.asc().nulls_first(),
            ProjectScheduleRunRecord.id,
        )
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


async def get_attempt_task(
    session: AsyncSession,
    *,
    run_id: str,
    attempt_number: int,
) -> TaskRecord | None:
    stmt = sa.select(TaskRecord).where(
        TaskRecord.schedule_run_id == run_id,
        TaskRecord.schedule_attempt == attempt_number,
    )
    return (await session.execute(stmt)).scalars().first()


def touch(run: ProjectScheduleRunRecord) -> None:
    set_instant(run, "updated_at", datetime.now(tz=UTC))


def finish_run(
    run: ProjectScheduleRunRecord,
    *,
    status: ProjectScheduleRunStatus,
    now: datetime,
    error: str | None = None,
) -> None:
    run.status = status
    set_instant(run, "finished_at", now)
    set_instant(run, "next_retry_at", None)
    run.clock_hold_reason = None
    run.last_error = error
    set_instant(run, "updated_at", now)
