from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.enums import (
    DVTDefaultRoles,
    RetryBackoff,
)
from src.managers import project_scheduler as project_scheduler_module
from src.managers.project_scheduler import ProjectSchedulerManager
from src.models import OrganizationRecord
from src.modules.project.domain import ProjectScheduleRunStatus
from src.modules.project.infra.db_models import (
    ProjectRecord,
    ProjectScheduleRecord,
    ProjectScheduleRunRecord,
)
from src.modules.task_execution.domain.types import TaskExecutionStatus
from src.modules.task_execution.infra.db_models import TaskRecord
from src.modules.user.infra.db_models import UserRecord

pytestmark = pytest.mark.asyncio


async def test_reconciler_retries_failed_task_and_finishes_on_success(
    test_db_async_engine,
    monkeypatch,
) -> None:
    session_factory = async_sessionmaker(test_db_async_engine, expire_on_commit=False)
    suffix = uuid4().hex
    async with session_factory() as session:
        organization = OrganizationRecord(name=f"Manager retry org {suffix}")
        session.add(organization)
        await session.flush()
        user = UserRecord(
            email=f"manager-retry-{suffix}@example.com",
            hashed_password="hashed",
            auth_provider="email",
            is_verified=True,
            is_active=True,
            role=DVTDefaultRoles.ADMIN.value,
            organization_id=organization.id,
        )
        session.add(user)
        await session.flush()
        project = ProjectRecord(
            name="Manager retry project",
            user_id=user.id,
            organization_id=organization.id,
        )
        session.add(project)
        await session.flush()
        schedule = ProjectScheduleRecord(
            project_id=project.id,
            scheduled_by_user_id=user.id,
            cron="0 * * * *",
            max_retries=1,
            retry_delay_seconds=1,
            retry_backoff=RetryBackoff.FIXED,
            retry_max_delay_seconds=60,
        )
        session.add(schedule)
        await session.commit()

    enqueue_calls: list[tuple[str, int]] = []

    async def fake_enqueue_task_from_project(
        *,
        project,
        mode,
        force_exec,
        user,
        session,
        source,
        schedule_run_id,
        schedule_attempt,
        **_kwargs,
    ):
        task_id = f"{schedule_run_id}-attempt-{schedule_attempt}"
        task = TaskRecord(
            task_id=task_id,
            mode=mode,
            force_exec=force_exec,
            status=TaskExecutionStatus.PENDING,
            source=source.value,
            user_id=user.id,
            organization_id=project.organization_id,
            project_id=project.id,
            schedule_run_id=schedule_run_id,
            schedule_attempt=schedule_attempt,
        )
        session.add(task)
        await session.commit()
        enqueue_calls.append((schedule_run_id, schedule_attempt))
        return SimpleNamespace(task_id=task_id)

    monkeypatch.setattr(project_scheduler_module, "engine", test_db_async_engine)
    monkeypatch.setattr(
        project_scheduler_module,
        "enqueue_task_from_project",
        fake_enqueue_task_from_project,
    )
    manager = ProjectSchedulerManager()
    operation_id = uuid4()
    # Exercise a real registration with an injectable clock, including its
    # revision and planned instant. Keep automatic firing paused for the test.
    manager.scheduler.start(paused=True)
    await manager.init_from_project_schedules()

    async def fire():
        identity = manager.get_job(project.id).kwargs
        with monkeypatch.context() as clock:
            clock.setattr(project_scheduler_module, "_utcnow", lambda: identity["planned_at"])
            await manager.start_scheduled_run(**identity)


    async def admission(*, closed: bool) -> None:
        async with session_factory.begin() as session:
            await session.execute(sa.text(
                "UPDATE task_admission_control SET operation_id=:operation WHERE singleton=1"
            ), {"operation": operation_id if closed else None})

    await admission(closed=True)
    try:
        await fire()
        async with session_factory() as session:
            assert await session.scalar(sa.select(ProjectScheduleRunRecord.id).where(
                ProjectScheduleRunRecord.schedule_id == schedule.id
            )) is None
    finally:
        await admission(closed=False)

    # Unlike maintenance, a worker drain must record the occurrence but defer
    # its first attempt. The usual no-overlap rule still applies.
    async with session_factory.begin() as session:
        await session.execute(sa.text(
            "UPDATE task_admission_control SET worker_operation_id=:operation WHERE singleton=1"
        ), {"operation": operation_id})
    try:
        await fire()
        await fire()
        await manager.reconcile_once()
        async with session_factory() as session:
            pending = (await session.scalars(sa.select(ProjectScheduleRunRecord).where(
                ProjectScheduleRunRecord.schedule_id == schedule.id
            ))).one()
            assert pending.status == ProjectScheduleRunStatus.PENDING
            assert pending.attempt_number == 0
        assert enqueue_calls == []
    finally:
        async with session_factory.begin() as session:
            await session.execute(sa.text(
                "UPDATE task_admission_control SET worker_operation_id=NULL WHERE singleton=1"
            ))
    await manager.reconcile_once()

    async with session_factory() as session:
        runs = list(
            (
                await session.execute(
                    sa.select(ProjectScheduleRunRecord).where(
                        ProjectScheduleRunRecord.schedule_id == schedule.id
                    )
                )
            ).scalars()
        )
        assert len(runs) == 1
        first_task = (
            (
                await session.execute(
                    sa.select(TaskRecord).where(TaskRecord.schedule_run_id == runs[0].id)
                )
            )
            .scalars()
            .one()
        )
        first_task.status = TaskExecutionStatus.ERROR
        first_task.message = "temporary failure"
        first_task.finished_at = datetime.now(tz=UTC)
        session.add(first_task)
        await session.commit()

    await manager.reconcile_once()
    async with session_factory() as session:
        run = (
            (
                await session.execute(
                    sa.select(ProjectScheduleRunRecord).where(
                        ProjectScheduleRunRecord.schedule_id == schedule.id
                    )
                )
            )
            .scalars()
            .one()
        )
        assert run.status == ProjectScheduleRunStatus.WAITING_RETRY
        run.next_retry_at = datetime.now(tz=UTC) - timedelta(seconds=1)
        session.add(run)
        await session.commit()

    await admission(closed=True)
    try:
        await manager.reconcile_once()
        assert enqueue_calls == [(run.id, 1)]
        async with session_factory() as session:
            waiting = await session.get(ProjectScheduleRunRecord, run.id)
            assert waiting.status == ProjectScheduleRunStatus.WAITING_RETRY
            assert waiting.attempt_number == 1
    finally:
        await admission(closed=False)

    await manager.reconcile_once()
    async with session_factory() as session:
        tasks = list(
            (
                await session.execute(
                    sa.select(TaskRecord)
                    .where(TaskRecord.schedule_run_id == run.id)
                    .order_by(TaskRecord.schedule_attempt)
                )
            ).scalars()
        )
        assert [task.schedule_attempt for task in tasks] == [1, 2]
        tasks[1].status = TaskExecutionStatus.SUCCESS
        tasks[1].finished_at = datetime.now(tz=UTC)
        session.add(tasks[1])
        await session.commit()

    await manager.reconcile_once()
    async with session_factory() as session:
        finished_run = await session.get(ProjectScheduleRunRecord, run.id)
        assert finished_run.status == ProjectScheduleRunStatus.SUCCESS
        assert finished_run.finished_at is not None

    assert [attempt for _run_id, attempt in enqueue_calls] == [1, 2]

    await manager.shutdown()
