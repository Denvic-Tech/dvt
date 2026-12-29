from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from src.enums import RetryBackoff
from src.managers import project_scheduler as project_scheduler_module
from src.managers.project_scheduler import ProjectSchedulerManager
from src.modules.project.domain import ProjectScheduleRunStatus
from src.modules.project.infra.db_models import ProjectScheduleRunRecord
from src.modules.task_execution.domain.types import TaskExecutionStatus, TaskTerminationReason
from src.pipeline.execution_mode import PipelineExecutionMode
from src.schemas.internal.project_scheduler import (
    ProjectSchedulePatchRequest,
    ProjectScheduleRequest,
)


class _FakeAsyncSession:
    def __init__(self) -> None:
        self.committed = False

    async def commit(self) -> None:
        self.committed = True


class _FakeAsyncSessionFactory:
    def __init__(self) -> None:
        self.session = _FakeAsyncSession()

    def __call__(self, _engine):
        return self

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, tb):
        return False


@pytest.fixture
async def calendar_manager(async_test_db_engine, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    from src.modules.app_settings.infra.db_models import AppSettingValueRecord
    from src.modules.project.infra.db_models import ProjectRecord

    monkeypatch.setattr(project_scheduler_module, "engine", async_test_db_engine)
    monkeypatch.setattr(project_scheduler_module, "_utcnow", lambda: datetime(2026, 4, 7, 9, 10, tzinfo=UTC))
    async with AsyncSession(async_test_db_engine) as session:
        session.add(ProjectRecord(id="project-1", name="test", user_id="user-1", organization_id="org"))
        session.add(AppSettingValueRecord(key="runtime.zoned_schedules_enabled", value="true"))
        await session.commit()
    manager = ProjectSchedulerManager()
    manager.scheduler.start(paused=True)
    await manager.schedule_project("project-1", "0 * * * *", "user-1")
    try:
        yield manager
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_patch_schedule_recomputes_next_run_time_when_cron_changes(calendar_manager):
    manager = calendar_manager
    before = await manager.get_scheduled_project("project-1")
    assert before.next_run_time == datetime(2026, 4, 7, 10, 0, tzinfo=UTC)
    await manager.patch_project_schedule("project-1", ProjectSchedulePatchRequest(cron="15 * * * *"))
    after = await manager.get_scheduled_project("project-1")
    assert after.cron == "15 * * * *"
    assert after.next_run_time == datetime(2026, 4, 7, 9, 15, tzinfo=UTC)
    assert after.rule_revision == before.rule_revision + 1


@pytest.mark.asyncio
async def test_patch_schedule_keeps_current_next_run_time_when_cron_is_unchanged(calendar_manager):
    manager = calendar_manager
    before = await manager.get_scheduled_project("project-1")
    await manager.patch_project_schedule(
        "project-1", ProjectSchedulePatchRequest(mode=PipelineExecutionMode.METADATA_ONLY, force_exec=True)
    )
    after = await manager.get_scheduled_project("project-1")
    assert after.mode == PipelineExecutionMode.METADATA_ONLY and after.force_exec
    assert after.next_run_time == before.next_run_time
    assert after.rule_revision == before.rule_revision
    assert after.row_version == before.row_version + 1


@pytest.mark.asyncio
async def test_zone_only_edit_retry_only_legacy_and_stale_version(calendar_manager):
    from fastapi import HTTPException

    from src.schemas.internal.project_scheduler import (
        ProjectScheduleV2ServicePatch,
        SchedulePreviewRequest,
    )

    manager = calendar_manager
    before = await manager.get_scheduled_project("project-1")
    request = SchedulePreviewRequest(project_id="project-1", cron=before.cron, time_zone="Asia/Kathmandu")
    preview = await manager.preview_schedule(request)
    patch = ProjectScheduleV2ServicePatch(
        expected_row_version=before.row_version, time_zone=request.time_zone, preview_token=preview.preview_token,
    )
    after = await manager.save_v2("project-1", patch)
    assert after.next_run_time == preview.next_runs[0].planned_at == datetime(2026, 4, 7, 9, 15, tzinfo=UTC)
    assert after.rule_revision == before.rule_revision + 1
    with pytest.raises(HTTPException) as stale:
        await manager.save_v2("project-1", patch)
    assert stale.value.status_code == 409
    for op in (
        manager.delete_project_schedule("project-1"),
        manager.unschedule_project("project-1"),
        manager.schedule_project("project-1", before.cron, "user-1"),
        manager.patch_project_schedule("project-1", ProjectSchedulePatchRequest(scheduled_by_user_id="other")),
        manager.patch_project_schedule("project-1", ProjectSchedulePatchRequest(disabled=True)),
    ):
        with pytest.raises(HTTPException) as conflict:
            await op
        assert conflict.value.status_code == 409
    await manager.patch_project_schedule("project-1", ProjectSchedulePatchRequest(retry_delay_seconds=99))
    latest = await manager.get_scheduled_project("project-1")
    assert latest.time_zone == "Asia/Kathmandu" and latest.retry_delay_seconds == 99
    assert latest.next_run_time == after.next_run_time


@pytest.mark.asyncio
async def test_repair_late_overlap_duplicate_and_recreation(calendar_manager, monkeypatch):
    manager = calendar_manager

    def clock(at):
        monkeypatch.setattr(project_scheduler_module, "_utcnow", lambda: at)

    original = manager.get_job("project-1").kwargs
    clock(original["planned_at"])
    await manager.start_scheduled_run(**original)
    await manager.start_scheduled_run(**original)
    first = await manager.get_scheduled_project("project-1")
    assert first.latest_occurrence.disposition == "admitted"
    assert first.latest_run_chain.occurrence.id == first.latest_occurrence.id
    manager.scheduler.remove_job("project-1")
    assert await manager.repair_registrations() == 1
    clock(first.next_run_time)
    await manager.start_scheduled_run(**manager.get_job("project-1").kwargs)
    second = await manager.get_scheduled_project("project-1")
    assert second.latest_occurrence.disposition == "overlap"
    assert second.latest_run_chain.run_id == first.latest_run_chain.run_id
    clock(second.next_run_time.replace(second=2))
    await manager.start_scheduled_run(**manager.get_job("project-1").kwargs)
    assert (await manager.get_scheduled_project("project-1")).latest_occurrence.disposition == "late"
    previous = manager.get_job("project-1").kwargs
    await manager.delete_project_schedule("project-1")
    await manager.schedule_project("project-1", "0 * * * *", "user-1")
    clock(previous["planned_at"])
    await manager.start_scheduled_run(**previous)
    assert (await manager.get_scheduled_project("project-1")).latest_run_chain is None


@pytest.mark.asyncio
async def test_legacy_prefix_expression_can_still_be_enabled_and_retried(calendar_manager):
    from fastapi import HTTPException

    from src.schemas.internal.project_scheduler import (
        ProjectScheduleV2ServicePatch,
        SchedulePreviewRequest,
    )

    manager = calendar_manager
    cron = "0  10 * * MON-FRI/2"
    request = SchedulePreviewRequest(project_id="project-1", cron=cron, time_zone="UTC")
    with pytest.raises(HTTPException) as invalid:
        await manager.preview_schedule(request)
    assert invalid.value.status_code == 422
    await manager.schedule_project("project-1", cron, "user-1", disabled=True)
    await manager.patch_project_schedule("project-1", ProjectSchedulePatchRequest(retry_delay_seconds=10))
    disabled = await manager.get_scheduled_project("project-1")
    preview = await manager.preview_schedule(request)
    enabled = await manager.save_v2("project-1", ProjectScheduleV2ServicePatch(
        expected_row_version=disabled.row_version, disabled=False, preview_token=preview.preview_token,
    ))
    assert enabled.cron == cron and enabled.retry_delay_seconds == 10
    # Legacy parser interprets the named range as all weekdays, including this Tuesday.
    assert enabled.next_run_time == datetime(2026, 4, 7, 10, tzinfo=UTC)


@pytest.mark.asyncio
async def test_calendar_update_recalculates_future_and_suspends_missing_zone(calendar_manager, monkeypatch):
    from fastapi import HTTPException

    from core.time_zones import zone_info

    from src.modules.project.infra import schedule_calendar
    from src.schemas.internal.project_scheduler import (
        ProjectScheduleV2ServicePatch,
        SchedulePreviewRequest,
    )

    manager = calendar_manager
    initial = await manager.get_scheduled_project("project-1")
    rule = SchedulePreviewRequest(project_id="project-1", cron="0 13 * * *", time_zone="Europe/Moscow")
    forecast = await manager.preview_schedule(rule)
    saved = await manager.save_v2("project-1", ProjectScheduleV2ServicePatch(
        expected_row_version=initial.row_version, time_zone=rule.time_zone, cron=rule.cron,
        preview_token=forecast.preview_token,
    ))
    assert saved.next_run_time == datetime(2026, 4, 7, 10, tzinfo=UTC)
    monkeypatch.setattr(project_scheduler_module, "_utcnow", lambda: saved.next_run_time)
    await manager.start_scheduled_run(**manager.get_job("project-1").kwargs)
    before = await manager.get_scheduled_project("project-1")
    preview = await manager.preview_schedule(rule)

    # Model a future revision changing the same region's UTC offset.
    def updated_zone(key):
        return zone_info("Asia/Yekaterinburg" if key == rule.time_zone else key)

    monkeypatch.setattr(schedule_calendar, "time_zone_rules_version", lambda: "new-rules")
    for module in (schedule_calendar, project_scheduler_module, project_scheduler_module.dispatch):
        monkeypatch.setattr(module, "zone_info", updated_zone)
    assert await manager.repair_registrations() == 1
    assert await manager.repair_registrations() == 0
    after = await manager.get_scheduled_project("project-1")
    assert after.next_run_time == datetime(2026, 4, 8, 8, tzinfo=UTC)
    assert after.latest_occurrence == before.latest_occurrence
    assert after.row_version == before.row_version
    assert (await manager.preview_schedule(rule)).preview_token != preview.preview_token

    def unavailable(_):
        raise ValueError("zone retired")

    monkeypatch.setattr(project_scheduler_module, "zone_info", unavailable)
    await manager.init_from_project_schedules()
    held = await manager.get_scheduled_project("project-1")
    assert held.time_zone == rule.time_zone and held.registration_state == "suspended"
    assert held.next_run_time is None and "zone retired" in held.suspension_reason
    assert held.latest_run_chain.run_id == after.latest_run_chain.run_id
    with pytest.raises(HTTPException) as stale:
        await manager.delete_project_schedule("project-1", after.row_version)
    assert stale.value.status_code == 409


@pytest.mark.asyncio
async def test_recreate_invalidates_delete_and_export_disable(calendar_manager, async_test_db_engine):
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import AsyncSession

    from src.modules.project_transfer.infra.gateways.schedule import ProjectSchedulerGateway
    from src.schemas.internal.project_scheduler import ProjectScheduleV2ServicePatch

    manager = calendar_manager
    original = await manager.get_scheduled_project("project-1")
    assert 2**32 < original.row_version < 2**53

    class Client:
        async def patch_project_schedule_v2(self, project_id, data):
            await manager.save_v2(project_id, ProjectScheduleV2ServicePatch(**data))

    async with AsyncSession(async_test_db_engine) as session:
        gateway = ProjectSchedulerGateway(session, Client())
        await gateway.read("project-1")
        assert gateway.version_for("project-1") == original.row_version
    await manager.delete_project_schedule("project-1", original.row_version)
    await manager.schedule_project("project-1", original.cron, "user-1")
    with pytest.raises(HTTPException) as conflict:
        await gateway.disable("project-1")
    assert conflict.value.status_code == 409
    for stale_version in (original.row_version, 1):
        with pytest.raises(HTTPException) as conflict:
            await manager.delete_project_schedule("project-1", stale_version)
        assert conflict.value.status_code == 409
    assert not (await manager.get_scheduled_project("project-1")).disabled


@pytest.mark.asyncio
async def test_deleted_project_not_repaired_or_fired(calendar_manager, async_test_db_engine, monkeypatch):
    import sqlalchemy as sa
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import AsyncSession

    from src.modules.project.infra.db_models import ProjectRecord, ScheduleOccurrenceRecord

    manager = calendar_manager
    original = manager.get_job("project-1").kwargs
    async with AsyncSession(async_test_db_engine) as session:
        project = await session.get(ProjectRecord, "project-1")
        project.is_deleted = True
        await session.commit()
    monkeypatch.setattr(project_scheduler_module, "_utcnow", lambda: original["planned_at"])
    await manager.start_scheduled_run(**original)
    manager.scheduler.remove_all_jobs()
    assert await manager.repair_registrations() == 0
    assert await manager.get_scheduled_projects() == []
    with pytest.raises(HTTPException) as missing:
        await manager.schedule_project("project-1", "0 * * * *", "user-1")
    assert missing.value.status_code == 404
    async with AsyncSession(async_test_db_engine) as session:
        assert await session.scalar(sa.select(ScheduleOccurrenceRecord.id)) is None


@pytest.mark.asyncio
async def test_suspension_retains_active_chain_and_skips_elapsed_slots(calendar_manager, monkeypatch):
    from src.schemas.internal.project_scheduler import ScheduleSuspensionServiceRequest
    manager = calendar_manager
    original = manager.get_job("project-1").kwargs
    monkeypatch.setattr(project_scheduler_module, "_utcnow", lambda: original["planned_at"])
    await manager.start_scheduled_run(**original)
    live = await manager.get_scheduled_project("project-1")
    held = await manager.suspend_schedule("project-1", ScheduleSuspensionServiceRequest(
        expected_row_version=live.row_version, scheduled_by_user_id="superadmin", reason="maintenance",
    ))
    assert not held.disabled and held.registration_state == "suspended"
    assert held.next_run_time is None
    monkeypatch.setattr(project_scheduler_module, "_utcnow", lambda: datetime(2026, 4, 8, 10, tzinfo=UTC))
    resumed = await manager.suspend_schedule("project-1", ScheduleSuspensionServiceRequest(
        expected_row_version=held.row_version, scheduled_by_user_id="superadmin", reason=None,
    ))
    assert resumed.latest_run_chain.run_id == held.latest_run_chain.run_id == live.latest_run_chain.run_id
    assert resumed.latest_run_chain.state == ProjectScheduleRunStatus.PENDING
    assert resumed.next_run_time == datetime(2026, 4, 8, 11, tzinfo=UTC)


def _make_run(**overrides) -> ProjectScheduleRunRecord:
    values = {
        "schedule_id": "schedule-1",
        "scheduled_at": datetime(2026, 8, 10, tzinfo=UTC),
        "max_retries": 3,
        "retry_delay_seconds": 10,
        "retry_backoff": RetryBackoff.FIXED,
        "retry_max_delay_seconds": 25,
        "mode": PipelineExecutionMode.FULL,
        "force_exec": False,
        "attempt_number": 1,
    }
    values.update(overrides)
    return ProjectScheduleRunRecord(**values)


@pytest.mark.asyncio
async def test_unresolved_historical_chains_keep_legacy_order(calendar_manager, async_test_db_session):
    from src.crud.project_schedule_run import get_latest_runs_by_schedule_ids

    schedule_id = calendar_manager.get_job("project-1").kwargs["schedule_id"]
    for day, key in ((1, "z-first"), (2, "a-last")):
        created = datetime(2026, 2, day)
        async_test_db_session.add(_make_run(
            id=key, schedule_id=schedule_id, created_at=created, finished_at=created,
            status=ProjectScheduleRunStatus.SUCCESS,
        ))
    await async_test_db_session.flush()
    history = await get_latest_runs_by_schedule_ids(async_test_db_session, schedule_ids=[schedule_id])
    assert history[schedule_id].id == "a-last"


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "expected"), [
    (TaskExecutionStatus.RUNNING, ProjectScheduleRunStatus.RUNNING),
    (TaskExecutionStatus.SUCCESS, ProjectScheduleRunStatus.SUCCESS),
    (TaskExecutionStatus.CANCELLED, ProjectScheduleRunStatus.CANCELLED),
])
async def test_lost_enqueue_response_follows_linked_task(monkeypatch, status, expected):
    manager = ProjectSchedulerManager()
    run = _make_run(status=ProjectScheduleRunStatus.STARTING)
    task = SimpleNamespace(task_id="existing", status=status, termination_reason=None, message=None)
    sessions = _FakeAsyncSessionFactory()
    sessions.session.add = MagicMock()
    monkeypatch.setattr(project_scheduler_module, "AsyncSession", sessions)
    crud = project_scheduler_module.schedule_run_crud
    monkeypatch.setattr(crud, "get_run_by_id", AsyncMock(return_value=run))
    monkeypatch.setattr(crud, "get_attempt_task", AsyncMock(return_value=task))
    await manager._record_attempt_failure_by_id(run_id=run.id, attempt_number=1, error="timeout")
    assert run.current_task_id == "existing"
    assert run.status == expected
    assert run.next_retry_at is run.next_retry_at_utc is None


def test_retry_delay_supports_fixed_and_capped_exponential_backoff():
    manager = ProjectSchedulerManager()
    fixed_run = _make_run(retry_backoff=RetryBackoff.FIXED)
    exponential_run = _make_run(retry_backoff=RetryBackoff.EXPONENTIAL)

    assert manager.calculate_retry_delay_seconds(fixed_run, 3) == 10
    assert manager.calculate_retry_delay_seconds(exponential_run, 1) == 10
    assert manager.calculate_retry_delay_seconds(exponential_run, 2) == 20
    assert manager.calculate_retry_delay_seconds(exponential_run, 3) == 25


@pytest.mark.asyncio
async def test_worker_drain_between_scheduling_and_admission_does_not_spend_retry(monkeypatch):
    manager = ProjectSchedulerManager()
    run = _make_run(status=ProjectScheduleRunStatus.STARTING, attempt_number=2)
    sessions = _FakeAsyncSessionFactory()
    sessions.session.add = MagicMock()
    monkeypatch.setattr(project_scheduler_module, "AsyncSession", sessions)
    monkeypatch.setattr(
        project_scheduler_module.schedule_run_crud, "get_run_by_id", AsyncMock(return_value=run),
    )
    monkeypatch.setattr(
        project_scheduler_module.schedule_run_crud, "get_attempt_task", AsyncMock(return_value=None),
    )
    await manager._record_attempt_failure_by_id(
        run_id=run.id, attempt_number=2, error="Draining workers", deferred=True,
    )
    assert sessions.session.committed
    assert run.status == ProjectScheduleRunStatus.PENDING
    assert run.attempt_number == 1
    assert run.finished_at is None
    assert run.last_error is None


def test_failed_attempt_waits_for_retry_until_limit_is_exhausted():
    manager = ProjectSchedulerManager()
    now = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    run = _make_run(max_retries=1, attempt_number=1)

    manager._record_attempt_failure(run, now=now, error="first failure")

    assert run.status == ProjectScheduleRunStatus.WAITING_RETRY
    assert run.next_retry_at == now.replace(second=10)
    assert run.finished_at is None

    run.attempt_number = 2
    manager._record_attempt_failure(run, now=now, error="second failure")

    assert run.status == ProjectScheduleRunStatus.ERROR
    assert run.next_retry_at is None
    assert run.finished_at == now
    assert run.last_error == "second failure"


@pytest.mark.parametrize("reason", [
    TaskTerminationReason.WORKER_LOST, TaskTerminationReason.TASK_TIMEOUT,
])
def test_execution_error_uses_scheduler_retry_policy(reason):
    manager = ProjectSchedulerManager()
    now = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    run = _make_run(max_retries=2, attempt_number=1)
    task = SimpleNamespace(
        status=TaskExecutionStatus.ERROR,
        message=None,
        termination_reason=reason,
        maintenance_worker_lost=False,
    )

    assert manager._apply_task_result(run, task=task, now=now) is True
    assert run.status == ProjectScheduleRunStatus.WAITING_RETRY
    assert run.next_retry_at == now.replace(second=10)
    assert run.last_error == reason


def test_superseded_scheduled_execution_finishes_without_retry():
    manager = ProjectSchedulerManager()
    now = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    run = _make_run(max_retries=3, attempt_number=1)
    task = SimpleNamespace(
        status=TaskExecutionStatus.CANCELLED,
        message=None,
        termination_reason=TaskTerminationReason.SUPERSEDED_BY_NEWER_EXECUTION,
    )

    assert manager._apply_task_result(run, task=task, now=now) is True
    assert run.status == ProjectScheduleRunStatus.CANCELLED
    assert run.next_retry_at is None
    assert run.finished_at == now
    assert run.last_error == TaskTerminationReason.SUPERSEDED_BY_NEWER_EXECUTION


def test_schedule_request_validates_retry_limits_and_exponential_cap():
    with pytest.raises(ValidationError):
        ProjectScheduleRequest(project_id="project-1", cron="0 * * * *", max_retries=11)

    with pytest.raises(ValidationError, match="retry_max_delay_seconds"):
        ProjectScheduleRequest(
            project_id="project-1",
            cron="0 * * * *",
            retry_backoff=RetryBackoff.EXPONENTIAL,
            retry_delay_seconds=120,
            retry_max_delay_seconds=60,
        )


def test_schedule_response_exposes_persisted_policy_and_latest_chain(monkeypatch):
    manager = ProjectSchedulerManager()
    monkeypatch.setattr(manager, "get_job", lambda _project_id: None)
    schedule = SimpleNamespace(
        id="schedule-1",
        project_id="project-1",
        cron="0 * * * *",
        disabled=False,
        scheduled_by_user_id="user-1",
        mode=PipelineExecutionMode.FULL,
        force_exec=True,
        max_retries=3,
        retry_delay_seconds=10,
        retry_backoff=RetryBackoff.EXPONENTIAL,
        retry_max_delay_seconds=60,
    )
    run = _make_run(
        id="run-1",
        status=ProjectScheduleRunStatus.WAITING_RETRY,
        attempt_number=2,
        max_retries=3,
        current_task_id="task-2",
        next_retry_at=datetime(2026, 8, 10, 12, 1, tzinfo=UTC),
        last_error="temporary error",
    )

    response = manager._to_schedule_response(schedule, run)

    assert response.max_retries == 3
    assert response.retry_backoff == RetryBackoff.EXPONENTIAL
    assert response.latest_run_chain is not None
    assert response.latest_run_chain.run_id == "run-1"
    assert response.latest_run_chain.attempt_number == 2
    assert response.latest_run_chain.max_attempts == 4


def test_worker_lost_during_maintenance_retains_no_retry_decision_after_resume():
    now = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    run = _make_run(max_retries=2, attempt_number=1)
    task = SimpleNamespace(
        status=TaskExecutionStatus.ERROR,
        message=None,
        termination_reason=TaskTerminationReason.WORKER_LOST,
        maintenance_worker_lost=True,
    )

    assert ProjectSchedulerManager()._apply_task_result(run, task=task, now=now) is True
    assert run.status == ProjectScheduleRunStatus.ERROR
    assert run.next_retry_at is None
    assert run.finished_at == now
