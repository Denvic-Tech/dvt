import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from apscheduler.events import EVENT_JOB_ERROR, JobExecutionEvent
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from core.time_zones import zone_info

from src.crud import (
    project as project_crud,
    project_schedule as project_schedule_crud,
    project_schedule_run as schedule_run_crud,
)
from src.crud.admin import user as user_crud
from src.db import async_engine as engine
from src.db.session import AsyncSession
from src.enums import RetryBackoff
from src.exception_registry import ProjectNotFoundException
from src.infra.task import enqueue_task_from_project
from src.logger import logger
from src.managers import schedule_dispatch as dispatch
from src.modules.app_settings.public.time_zones import get_time_zone_settings
from src.modules.project.domain import ProjectScheduleRunStatus
from src.modules.project.domain.calendar import schedule_edit_version
from src.modules.project.infra.db_models import (
    ProjectScheduleRecord,
    ProjectScheduleRunRecord,
    ScheduleOccurrenceRecord,
)
from src.modules.project.infra.schedule_calendar import (
    calculation_version,
    forecast,
    has_ignored_suffix,
    normalize_cron,
)
from src.modules.task_execution.domain.exceptions import TASK_ADMISSION_CLOSED, WORKER_DRAIN
from src.modules.task_execution.domain.types import (
    TaskExecutionStatus,
    TaskSource,
    TaskTerminationReason,
)
from src.modules.task_execution.infra.admission import task_admission_state
from src.pipeline.execution_mode import PipelineExecutionMode
from src.schemas.internal.project_scheduler import (
    ProjectSchedulePatchRequest,
    ProjectScheduleResponse,
    ProjectScheduleRunChainResponse,
    ProjectScheduleV2ServicePatch,
    ProjectScheduleV2ServiceRequest,
    ScheduleCapabilities,
    SchedulePreviewRequest,
    SchedulePreviewResponse,
    ScheduleSuspensionServiceRequest,
    validate_retry_policy,
)

RECONCILE_INTERVAL_SECONDS = 1.0
START_LEASE_SECONDS = 60
RECONCILE_BATCH_SIZE = 100


def _utcnow() -> datetime:
    return datetime.now(tz=UTC)


class ProjectSchedulerManager:
    """Планирует cron-запуски и сопровождает устойчивые retry-цепочки."""

    def __init__(self):
        self.scheduler = AsyncIOScheduler(timezone=UTC)
        self._repair_task: asyncio.Task | None = None
        self._frozen_due: set[str] = set()
        self.scheduler.add_listener(self.job_error_listener, EVENT_JOB_ERROR)
        self._reconcile_task: asyncio.Task | None = None
        self._reconcile_wakeup = asyncio.Event()

    # -------------------- lifecycle --------------------

    def start(self) -> None:
        self.scheduler.start()
        self._repair_task = asyncio.create_task(self._repair_loop(), name="calendar-registration-repair")
        self._reconcile_task = asyncio.create_task(
            self._reconcile_loop(),
            name="project-schedule-reconciler",
        )
        logger.info("AsyncIOScheduler and project schedule reconciler started")

    async def init_from_project_schedules(self) -> int:
        count = await self.repair_registrations(startup=True)
        self._reconcile_wakeup.set()
        logger.info("Project scheduler restored {} timers", count)
        return count

    async def _repair_loop(self) -> None:
        while True:
            await asyncio.sleep(10)
            try:
                await self.repair_registrations()
            except Exception:
                logger.exception("Failed to check schedule registrations")

    async def repair_registrations(self, *, startup: bool = False) -> int:
        """Repair the commit → timer gap. Never replay an outage."""
        async with AsyncSession(engine) as session:
            gate = await task_admission_state(session)
            if gate.frozen:
                return 0
            rows = list(await project_schedule_crud.get_project_schedules_by(
                session=session, disabled=False,
            ))
        count = 0
        for row in rows:
            job = self.get_job(row.project_id)
            if row.suspension_reason:
                continue
            if (
                not startup and job is not None
                and row.calendar_version == calculation_version()
                and job.kwargs == self._timer_identity(row)
            ):
                continue
            try:
                if await self._repair_one(row.id, startup=startup):
                    count += 1
            except Exception:
                logger.exception("Schedule registration repair failed schedule_id={}", row.id)
        return count

    async def _repair_one(self, schedule_id: str, *, startup: bool) -> bool:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            gate = await task_admission_state(session, lock=True)
            if gate.frozen:
                return False
            row = (await project_schedule_crud.get_project_schedules_by(
                session=session, schedule_id=schedule_id, for_update=True, disabled=False,
            )).first()
            if row is None or row.suspension_reason:
                return False
            now = _utcnow()
            due = dispatch.utc(row.next_planned_at)
            try:
                zone_info(row.time_zone)
                if row.calendar_version != calculation_version() or due is None:
                    dispatch.advance(row, now)
                elif due <= now:
                    # A due callback can be running between the in-memory pop and
                    # DB commit. Leave it the entire grace period to acquire the lock.
                    if not startup and now - due <= dispatch.GRACE:
                        return False
                    reason = "maintenance" if gate.operation_id or schedule_id in self._frozen_due else "outage"
                    await dispatch.claim(session, row, now=now, skip=reason)
            except (ValueError, OverflowError) as exc:
                row.suspension_reason = f"Calendar unavailable: {exc}"
                row.suspended_at = now
                row.row_version += 1
                session.add(dispatch.audit_control(row, "suspended", now, reason=row.suspension_reason))
                logger.error("Suspending invalid calendar schedule_id={} reason={}", row.id, exc)
            await session.commit()
            self._frozen_due.discard(schedule_id)
            self._register(row)
            return not row.suspension_reason

    async def shutdown(self) -> None:
        if self._repair_task is not None:
            self._repair_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._repair_task
            self._repair_task = None
        if self._reconcile_task is not None:
            self._reconcile_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._reconcile_task
            self._reconcile_task = None
        self.scheduler.shutdown(wait=False)
        logger.info("AsyncIOScheduler and project schedule reconciler stopped")

    # -------------------- listeners --------------------

    @staticmethod
    def job_error_listener(event: JobExecutionEvent) -> None:
        if event.exception:
            logger.error(f"Error in scheduled job ID={event.job_id}: {event.exception}")
            if event.traceback:
                logger.debug(f"Traceback:\n{event.traceback}")

    # -------------------- cron and retry chains --------------------

    async def start_scheduled_run(
        self, project_id: str, *, schedule_id: str, rule_revision: int, planned_at: datetime,
    ) -> None:
        """The database fences callbacks from earlier rules, processes and deleted projects."""
        observed = _utcnow()
        async with AsyncSession(engine, expire_on_commit=False) as session:
            gate = await task_admission_state(session, lock=True)
            if gate.frozen:
                self._frozen_due.add(schedule_id)
                return
            row = (await project_schedule_crud.get_project_schedules_by(
                session=session, schedule_id=schedule_id, project_id=project_id,
                disabled=False, for_update=True,
            )).first()
            if (
                row is None or row.suspension_reason or row.rule_revision != rule_revision
                or dispatch.utc(row.next_planned_at) != planned_at
                or row.calendar_version != calculation_version() or observed < planned_at
            ):
                logger.info("Ignored stale or premature callback schedule_id={} due={}", schedule_id, planned_at)
                return
            event = await dispatch.claim(
                session, row, now=observed, skip="maintenance" if gate.operation_id is not None else None,
            )
            await session.commit()
            self._register(row)
        logger.info(
            "Schedule occurrence={} disposition={} lag_seconds={} chain={}",
            event.id, event.disposition, (observed - planned_at).total_seconds(), event.run_id,
        )
        self._reconcile_wakeup.set()

    async def _reconcile_loop(self) -> None:
        while True:
            try:
                await self.reconcile_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Project schedule reconciliation pass failed")

            try:
                await asyncio.wait_for(
                    self._reconcile_wakeup.wait(),
                    timeout=RECONCILE_INTERVAL_SECONDS,
                )
            except TimeoutError:
                pass
            finally:
                self._reconcile_wakeup.clear()

    async def reconcile_once(self) -> int:
        now = _utcnow()
        async with AsyncSession(engine) as session:
            runs = await schedule_run_crud.get_reconcilable_runs(
                session,
                now=now,
                limit=RECONCILE_BATCH_SIZE,
            )
            run_ids = [run.id for run in runs if run.id is not None]

        for run_id in run_ids:
            await self._reconcile_run(run_id)
        return len(run_ids)

    async def _reconcile_run(self, run_id: str) -> None:  # noqa: PLR0911 - guarded state transitions
        should_start_attempt = False
        attempt_number = 0
        now = _utcnow()

        async with AsyncSession(engine) as session:
            # Match the order used by disable/delete (admission, then run). A
            # frozen maintenance snapshot must not acquire new chain updates.
            gate = await task_admission_state(session, lock=True)
            if gate.frozen:
                return
            run = await schedule_run_crud.get_run_by_id(
                session,
                run_id=run_id,
                for_update=True,
            )
            if run is None or run.finished_at is not None:
                return

            schedule = (
                await project_schedule_crud.get_project_schedules_by(
                    session=session,
                    schedule_id=run.schedule_id,
                )
            ).first()
            if schedule is None or schedule.disabled:
                schedule_run_crud.finish_run(
                    run,
                    status=ProjectScheduleRunStatus.CANCELLED,
                    now=now,
                    error="Schedule disabled or deleted",
                )
                session.add(run)
                await session.commit()
                return

            queued = run.status in (
                ProjectScheduleRunStatus.PENDING, ProjectScheduleRunStatus.WAITING_RETRY,
            )
            expected_attempt = run.attempt_number + 1 if queued else run.attempt_number
            task = await schedule_run_crud.get_attempt_task(
                session, run_id=run_id, attempt_number=expected_attempt,
            )
            if task is None and queued:
                if run.status == ProjectScheduleRunStatus.WAITING_RETRY:
                    due = schedule_run_crud.chain_instant(run, "next_retry_at")
                    if due is None:
                        await schedule_run_crud.hold_clock(session, run_id, schedule_run_crud.RETRY_HOLD)
                        await session.commit()
                        return
                    if due > now:
                        return
                if run.clock_hold_reason is not None:
                    return
                if gate.operation_id is not None or gate.worker_operation_id is not None:
                    return
                run.attempt_number = expected_attempt
                run.status = ProjectScheduleRunStatus.STARTING
                schedule_run_crud.set_instant(run, "attempt_started_at", now)
                run.current_task_id = None
                schedule_run_crud.set_instant(run, "next_retry_at", None)
                schedule_run_crud.touch(run)
                attempt_number = run.attempt_number
                session.add(run)
                await session.commit()
                should_start_attempt = True
            elif task is None:
                if gate.operation_id is not None or gate.worker_operation_id is not None:
                    return
                lease_started_at = schedule_run_crud.chain_instant(
                    run, schedule_run_crud.lease_field(run)
                )
                if lease_started_at is None:
                    await schedule_run_crud.hold_clock(session, run_id, schedule_run_crud.LEASE_HOLD)
                    await session.commit()
                    return
                if run.clock_hold_reason is not None:
                    return
                if (now - lease_started_at).total_seconds() >= START_LEASE_SECONDS:
                    self._record_attempt_failure(
                        run,
                        now=now,
                        error=f"Task start lease expired after {START_LEASE_SECONDS} seconds",
                    )
                    session.add(run)
                    await session.commit()
                return
            else:
                run.attempt_number = expected_attempt
                run.clock_hold_reason = None
                schedule_run_crud.set_instant(run, "next_retry_at", None)
                run.current_task_id = task.task_id
                if not self._apply_task_result(run, task=task, now=now):
                    run.status = ProjectScheduleRunStatus.RUNNING
                    schedule_run_crud.touch(run)

                session.add(run)
                await session.commit()

        if should_start_attempt:
            await self._enqueue_attempt(run_id=run_id, attempt_number=attempt_number)

    async def _enqueue_attempt(self, *, run_id: str, attempt_number: int) -> None:
        logger.info(f"Starting schedule attempt run_id={run_id} attempt={attempt_number}")
        try:
            async with AsyncSession(engine) as session:
                run = await schedule_run_crud.get_run_by_id(session, run_id=run_id)
                if (
                    run is None
                    or run.finished_at is not None
                    or run.status != ProjectScheduleRunStatus.STARTING
                    or run.attempt_number != attempt_number
                ):
                    return

                schedule = (
                    await project_schedule_crud.get_project_schedules_by(
                        session=session,
                        schedule_id=run.schedule_id,
                    )
                ).first()
                if schedule is None or schedule.disabled:
                    return

                user = None
                if run.scheduled_by_user_id is not None:
                    user = (
                        await user_crud.get_users_by(
                            session=session,
                            user_id=run.scheduled_by_user_id,
                            is_active=True,
                            is_verified=True,
                        )
                    ).first()
                if user is None:
                    user = await user_crud.get_default_service_user(session)

                project = (
                    await project_crud.get_projects_by(
                        session=session,
                        project_id=schedule.project_id,
                    )
                ).first()
                if project is None or project.is_deleted:
                    raise ProjectNotFoundException(schedule.project_id)

                task = await enqueue_task_from_project(
                    project=project,
                    mode=run.mode,
                    force_exec=run.force_exec,
                    user=user,
                    session=session,
                    source=TaskSource.SCHEDULER,
                    schedule_run_id=run_id,
                    schedule_attempt=attempt_number,
                )

            async with AsyncSession(engine) as update_session:
                current_run = await schedule_run_crud.get_run_by_id(
                    update_session,
                    run_id=run_id,
                    for_update=True,
                )
                if (
                    current_run is not None
                    and current_run.finished_at is None
                    and current_run.status == ProjectScheduleRunStatus.STARTING
                    and current_run.attempt_number == attempt_number
                ):
                    current_run.current_task_id = task.task_id
                    current_run.status = ProjectScheduleRunStatus.RUNNING
                    schedule_run_crud.touch(current_run)
                    update_session.add(current_run)
                    await update_session.commit()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            from src.clients.orchestrator_client import OrchestratorTaskRejected

            deferred = isinstance(exc, OrchestratorTaskRejected) and exc.detail == WORKER_DRAIN
            if not deferred:
                logger.exception(
                    f"Failed to start schedule attempt run_id={run_id} attempt={attempt_number}"
                )
            await self._record_attempt_failure_by_id(
                run_id=run_id,
                attempt_number=attempt_number,
                error=str(exc),
                deferred=deferred,
                maintenance=(
                    isinstance(exc, OrchestratorTaskRejected)
                    and exc.detail == TASK_ADMISSION_CLOSED
                ),
            )
        finally:
            self._reconcile_wakeup.set()

    async def _record_attempt_failure_by_id(
        self,
        *,
        run_id: str,
        attempt_number: int,
        error: str,
        maintenance: bool = False,
        deferred: bool = False,
    ) -> None:
        async with AsyncSession(engine) as session:
            run = await schedule_run_crud.get_run_by_id(
                session,
                run_id=run_id,
                for_update=True,
            )
            if (
                run is None or run.finished_at is not None or run.attempt_number != attempt_number
                or run.status != ProjectScheduleRunStatus.STARTING
            ):
                return
            task = await schedule_run_crud.get_attempt_task(
                session,
                run_id=run_id,
                attempt_number=attempt_number,
            )
            if task is not None and not (maintenance and task.status == TaskExecutionStatus.ERROR):
                # The enqueue response can be lost after admission. The linked
                # task is authoritative, including a success before our read.
                run.current_task_id = task.task_id
                if not self._apply_task_result(run, task=task, now=_utcnow()):
                    run.status = ProjectScheduleRunStatus.RUNNING
                    schedule_run_crud.touch(run)
            elif deferred and task is None:
                # The gate closed between STARTING and creation of the task.
                # No attempt was admitted, so do not spend the retry budget.
                run.status = ProjectScheduleRunStatus.PENDING
                run.attempt_number -= 1
                schedule_run_crud.set_instant(run, "attempt_started_at", None)
                schedule_run_crud.touch(run)
            elif maintenance:
                if task is not None:
                    run.current_task_id = task.task_id
                schedule_run_crud.finish_run(
                    run, status=ProjectScheduleRunStatus.CANCELLED,
                    now=_utcnow(), error=TASK_ADMISSION_CLOSED,
                )
            else:
                self._record_attempt_failure(run, now=_utcnow(), error=error)
            session.add(run)
            await session.commit()

    def _apply_task_result(self, run: ProjectScheduleRunRecord, *, task, now: datetime) -> bool:
        """Apply terminal execution result while keeping retry policy in Project Scheduler."""
        if task.status == TaskExecutionStatus.SUCCESS:
            schedule_run_crud.finish_run(
                run,
                status=ProjectScheduleRunStatus.SUCCESS,
                now=now,
            )
            logger.info(
                f"Schedule run succeeded run_id={run.id} attempt={run.attempt_number}"
            )
            return True

        if task.status == TaskExecutionStatus.ERROR:
            error = task.message or task.termination_reason or "Task execution failed"
            if (
                task.termination_reason == TaskTerminationReason.WORKER_LOST
                and task.maintenance_worker_lost
            ):
                schedule_run_crud.finish_run(
                    run, status=ProjectScheduleRunStatus.ERROR, now=now, error=error,
                )
            else:
                self._record_attempt_failure(run, now=now, error=error)
            return True

        if task.status == TaskExecutionStatus.CANCELLED:
            schedule_run_crud.finish_run(
                run,
                status=ProjectScheduleRunStatus.CANCELLED,
                now=now,
                error=task.termination_reason or task.message,
            )
            logger.info(
                f"Schedule run cancelled without retry run_id={run.id} "
                f"attempt={run.attempt_number}"
            )
            return True

        return False

    def _record_attempt_failure(
        self,
        run: ProjectScheduleRunRecord,
        *,
        now: datetime,
        error: str,
    ) -> None:
        run.last_error = error
        if run.attempt_number <= run.max_retries:
            delay_seconds = self.calculate_retry_delay_seconds(run, run.attempt_number)
            run.status = ProjectScheduleRunStatus.WAITING_RETRY
            schedule_run_crud.set_instant(run, "next_retry_at", now + timedelta(seconds=delay_seconds))
            schedule_run_crud.set_instant(run, "updated_at", now)
            logger.warning(
                f"Schedule attempt failed; retry planned run_id={run.id} "
                f"attempt={run.attempt_number} delay_seconds={delay_seconds} error={error}"
            )
            return

        schedule_run_crud.finish_run(
            run,
            status=ProjectScheduleRunStatus.ERROR,
            now=now,
            error=error,
        )
        logger.error(
            f"Schedule retries exhausted run_id={run.id} attempts={run.attempt_number} error={error}"
        )

    @staticmethod
    def calculate_retry_delay_seconds(
        run: ProjectScheduleRunRecord,
        failed_attempt_number: int,
    ) -> int:
        if run.retry_backoff == RetryBackoff.FIXED:
            return run.retry_delay_seconds
        exponential_delay = run.retry_delay_seconds * (2 ** max(0, failed_attempt_number - 1))
        return min(exponential_delay, run.retry_max_delay_seconds)

    # -------------------- scheduling configuration --------------------

    @staticmethod
    def _timer_identity(row: ProjectScheduleRecord) -> dict:
        return {
            "project_id": row.project_id, "schedule_id": row.id,
            "rule_revision": row.rule_revision, "planned_at": dispatch.utc(row.next_planned_at),
        }

    def _register(self, row: ProjectScheduleRecord) -> None:
        if row.disabled or row.suspension_reason or row.next_planned_at is None:
            if self.get_job(row.project_id) is not None:
                self.scheduler.remove_job(row.project_id)
            return
        try:
            self._schedule_project_in_memory(**self._timer_identity(row))
        except Exception:
            # The commit is authoritative. The next repair sweep will retry.
            logger.exception("Registration failed for committed schedule id={}", row.id)

    def _schedule_project_in_memory(
        self, *, project_id: str, schedule_id: str, rule_revision: int, planned_at: datetime,
    ) -> None:
        self.scheduler.add_job(
            self.start_scheduled_run,
            trigger=DateTrigger(run_date=planned_at, timezone=UTC),
            kwargs={
                "project_id": project_id, "schedule_id": schedule_id,
                "rule_revision": rule_revision, "planned_at": planned_at,
            },
            id=project_id, replace_existing=True, max_instances=1, coalesce=True,
            # Let the callback record late skips durably using the same 1s tolerance.
            misfire_grace_time=None,
            next_run_time=planned_at,
        )

    async def capabilities(self) -> ScheduleCapabilities:
        async with AsyncSession(engine) as session:
            settings = await get_time_zone_settings(session)
            # Probe the actual schema, including ledger, before promising v2 support.
            await session.execute(sa.select(ProjectScheduleRecord.next_planned_at).limit(0))
            await session.execute(sa.select(ScheduleOccurrenceRecord.id).limit(0))
            zone_info("UTC")
            return ScheduleCapabilities(
                zoned_schedules_enabled=settings.zoned_schedules_enabled,
                calculation_version=calculation_version(),
                instance_time_zone=settings.time_zone,
                instance_time_zone_revision=settings.revision,
            )

    async def preview_schedule(self, request: SchedulePreviewRequest) -> SchedulePreviewResponse:
        async with AsyncSession(engine) as session:
            existing_rule = False
            if has_ignored_suffix(request.cron):
                # Old clients could store these. Allow an unchanged rule to be
                # previewed and re-enabled without legitimizing a new typo.
                row = (await project_schedule_crud.get_project_schedules_by(
                    session=session, project_id=request.project_id,
                )).first()
                existing_rule = (
                    row is not None and row.time_zone == request.time_zone
                    and normalize_cron(row.cron) == normalize_cron(request.cron)
                )
            return dispatch.checked_preview(
                request, await get_time_zone_settings(session), _utcnow(), existing_rule=existing_rule,
            )

    async def schedule_project(
        self, project_id: str, cron: str, scheduled_by_user_id: str,
        mode: PipelineExecutionMode = PipelineExecutionMode.FULL,
        force_exec: bool = False, max_retries: int = 0, retry_delay_seconds: int = 60,
        retry_backoff: RetryBackoff = RetryBackoff.FIXED, retry_max_delay_seconds: int = 3600,
        disabled: bool = False,
    ) -> None:
        # V1 is always UTC. Ignore echoed next_run_time, which is server-owned.
        await self._save_rule(project_id, {
            "cron": cron, "scheduled_by_user_id": scheduled_by_user_id, "disabled": disabled,
            "mode": mode, "force_exec": force_exec, "max_retries": max_retries,
            "retry_delay_seconds": retry_delay_seconds, "retry_backoff": retry_backoff,
            "retry_max_delay_seconds": retry_max_delay_seconds,
        }, legacy=True, replace=True)

    async def patch_project_schedule(self, project_id: str, patch: ProjectSchedulePatchRequest) -> None:
        await self._save_rule(
            project_id, patch.model_dump(exclude_unset=True, exclude_none=True), legacy=True, replace=False,
        )

    async def save_v2(
        self, project_id: str, data: ProjectScheduleV2ServicePatch | ProjectScheduleV2ServiceRequest,
    ) -> ProjectScheduleResponse:
        replace = isinstance(data, ProjectScheduleV2ServiceRequest)
        fields = data.model_dump(exclude={"project_id"}, exclude_unset=not replace, exclude_none=True)
        await self._save_rule(project_id, fields, legacy=False, replace=replace)
        return await self._read_saved(project_id)

    async def _read_saved(self, project_id: str) -> ProjectScheduleResponse:
        result = await self.get_scheduled_project(project_id)
        if result is None:
            raise HTTPException(409, "Schedule removed concurrently")
        return result

    @staticmethod
    async def _lock_schedule(session: AsyncSession, project_id: str) -> ProjectScheduleRecord | None:
        gate = await task_admission_state(session, lock=True)
        if gate.operation_id is not None or gate.frozen:
            raise HTTPException(409, "Schedule changes are unavailable during maintenance")
        return (await project_schedule_crud.get_project_schedules_by(
            session=session, project_id=project_id, for_update=True,
        )).first()

    async def _save_rule(self, project_id: str, fields: dict, *, legacy: bool, replace: bool) -> None:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            row = await self._lock_schedule(session, project_id)
            expected = fields.pop("expected_row_version", None)
            instance_revision = fields.pop("instance_revision", None)
            token = fields.pop("preview_token", None)
            edited = fields.keys() - {"scheduled_by_user_id"}
            retry_only = not replace and bool(edited) and edited <= dispatch.RETRY_FIELDS
            dispatch.check_version(row, expected, legacy=legacy, retry_only=retry_only)
            if not row and not replace:
                raise HTTPException(404, "Schedule not found")
            if not row:
                project = (await project_crud.get_projects_by(session=session, project_id=project_id)).first()
                if project is None or project.is_deleted:
                    raise HTTPException(404, "Project not found")
            now = _utcnow()
            cron = fields.get("cron", row.cron if row else "")
            zone = fields.pop("time_zone", row.time_zone if row else "UTC")
            disabled = fields.get("disabled", row.disabled if row else False)
            changed = row is None or cron != row.cron or zone != row.time_zone
            enabling = row is not None and row.disabled and not disabled
            try:
                validate_retry_policy(**{
                    name: fields[name] if name in fields else getattr(row, name)
                    for name in ("retry_backoff", "retry_delay_seconds", "retry_max_delay_seconds")
                })
                if not legacy and (replace or changed or enabling):
                    result = dispatch.validate_calendar_change(
                        project_id=project_id, cron=cron, name=zone,
                        settings=await get_time_zone_settings(session, lock=True), token=token,
                        instance_revision=instance_revision, now=now,
                        previous_name=row.time_zone if row else "UTC",
                        existing_rule=not changed,
                    )
                    # Preview normalizes whitespace and aliases. On a partial
                    # edit keep omitted fields exactly as they were persisted.
                    if "cron" in fields:
                        fields["cron"] = result.cron
                    if row is None or zone != row.time_zone:
                        zone = result.time_zone
                elif changed or enabling:
                    forecast(cron, zone, now, count=1)
            except (ValueError, OverflowError) as exc:
                raise HTTPException(422, str(exc)) from exc

            try:
                if row is None:
                    row = await project_schedule_crud.create_project_schedule(
                        session=session, project_id=project_id, **fields,
                    )
                else:
                    row.row_version += 1
                    if changed:
                        row.rule_revision += 1
                    await project_schedule_crud.update_project_schedule(session=session, schedule=row, **fields)
                row.time_zone = zone
                if disabled:
                    await self._cancel_active_run(session, row.id, "Schedule disabled")
                if disabled or row.suspension_reason:
                    row.next_planned_at = None
                    row.pending_gaps = None
                elif changed or enabling or row.next_planned_at is None:
                    dispatch.advance(row, now)
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise HTTPException(409, "Concurrent schedule change. Reload the rule") from exc
            self._register(row)
        self._reconcile_wakeup.set()

    async def suspend_schedule(
        self, project_id: str, request: ScheduleSuspensionServiceRequest,
    ) -> ProjectScheduleResponse:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            row = await self._lock_schedule(session, project_id)
            dispatch.check_version(row, request.expected_row_version, legacy=False)
            now = _utcnow()
            session.add(dispatch.audit_control(
                row, "suspended" if request.reason else "resumed", now,
                actor=request.scheduled_by_user_id, reason=request.reason, since=dispatch.utc(row.suspended_at),
            ))
            row.row_version += 1
            row.suspension_reason = request.reason
            row.suspended_at = now if request.reason else None
            row.next_planned_at = None
            if not row.disabled and not request.reason:
                try:
                    dispatch.advance(row, now)
                except (ValueError, OverflowError) as exc:
                    raise HTTPException(422, str(exc)) from exc
            await session.commit()
            self._register(row)
        return await self._read_saved(project_id)

    async def unschedule_project(self, project_id: str) -> None:
        async with AsyncSession(engine) as session:
            row = await self._lock_schedule(session, project_id)
            if row is None:
                return
            dispatch.check_version(row, None, legacy=True)
            row.disabled = True
            row.row_version += 1
            row.next_planned_at = None
            await self._cancel_active_run(session, row.id, "Schedule unscheduled")
            await session.commit()
        if self.get_job(project_id) is not None:
            self.scheduler.remove_job(project_id)
        self._reconcile_wakeup.set()

    async def delete_project_schedule(self, project_id: str, expected_row_version: int | None = None) -> None:
        async with AsyncSession(engine) as session:
            row = await self._lock_schedule(session, project_id)
            if row is None:
                raise HTTPException(404, "Schedule not found")
            dispatch.check_version(row, expected_row_version, legacy=expected_row_version is None)
            await self._cancel_active_run(session, row.id, "Schedule deleted")
            await project_schedule_crud.delete_project_schedule(session=session, schedule=row)
            await session.commit()
        if self.get_job(project_id) is not None:
            self.scheduler.remove_job(project_id)
        self._reconcile_wakeup.set()

    async def _cancel_active_run(
        self,
        session: AsyncSession,
        schedule_id: str,
        reason: str,
    ) -> None:
        active_run = await schedule_run_crud.get_active_run(
            session,
            schedule_id=schedule_id,
            for_update=True,
        )
        if active_run is not None:
            schedule_run_crud.finish_run(
                active_run,
                status=ProjectScheduleRunStatus.CANCELLED,
                now=_utcnow(),
                error=reason,
            )
            session.add(active_run)
            logger.info(f"Cancelled schedule run run_id={active_run.id}: {reason}")

    # -------------------- getters --------------------

    def get_jobs(self):
        return self.scheduler.get_jobs()

    def get_job(self, task_id: str):
        return self.scheduler.get_job(task_id)

    async def get_scheduled_projects(
        self,
        organization_id: str | None = None,
    ) -> list[ProjectScheduleResponse]:
        async with AsyncSession(engine) as session:
            schedules = await project_schedule_crud.get_project_schedules_with_project_names_by(
                session=session,
                organization_id=organization_id,
            )
            latest_runs = await schedule_run_crud.get_latest_runs_by_schedule_ids(
                session,
                schedule_ids=[schedule.id for schedule, _ in schedules],
            )
            events, linked = await dispatch.latest_occurrences(
                session, [row.id for row, _ in schedules], [run.id for run in latest_runs.values()],
            )
            return [
                self._to_schedule_response(
                    schedule,
                    latest_runs.get(schedule.id),
                    project_name=project_name,
                    latest_event=events.get(schedule.id),
                    linked=linked,
                )
                for schedule, project_name in schedules
            ]

    async def get_scheduled_project(self, project_id: str) -> ProjectScheduleResponse | None:
        async with AsyncSession(engine) as session:
            schedules = await project_schedule_crud.get_project_schedules_with_project_names_by(
                session=session,
                project_id=project_id,
            )
            if not schedules:
                return None
            schedule, project_name = schedules[0]
            latest_runs = await schedule_run_crud.get_latest_runs_by_schedule_ids(
                session,
                schedule_ids=[schedule.id],
            )
            events, linked = await dispatch.latest_occurrences(
                session, [schedule.id], [run.id for run in latest_runs.values()],
            )
            return self._to_schedule_response(
                schedule,
                latest_run=latest_runs.get(schedule.id),
                latest_event=events.get(schedule.id),
                linked=linked,
                project_name=project_name,
            )

    def _to_schedule_response(
        self,
        schedule: ProjectScheduleRecord,
        latest_run: ProjectScheduleRunRecord | None = None,
        project_name: str | None = None,
        latest_event: ScheduleOccurrenceRecord | None = None,
        linked: dict[str, ScheduleOccurrenceRecord] | None = None,
    ) -> ProjectScheduleResponse:
        job = None if schedule.disabled else self.get_job(schedule.project_id)
        suspension = getattr(schedule, "suspension_reason", None)
        if suspension or (job and job.kwargs != self._timer_identity(schedule)):
            job = None
        state = (
            "suspended" if suspension else "disabled" if schedule.disabled
            else "registered" if job else "unregistered"
        )
        latest_run_chain = None
        if latest_run is not None:
            latest_run_chain = ProjectScheduleRunChainResponse(
                run_id=latest_run.id,
                occurrence=(linked or {}).get(latest_run.id),
                clock_hold_reason=latest_run.clock_hold_reason,
                state=latest_run.status,
                attempt_number=latest_run.attempt_number,
                max_attempts=latest_run.max_retries + 1,
                current_task_id=latest_run.current_task_id,
                next_retry_at=schedule_run_crud.chain_instant(latest_run, "next_retry_at") or latest_run.next_retry_at,
                last_error=latest_run.last_error,
                started_at=schedule_run_crud.chain_instant(latest_run, "created_at") or latest_run.created_at,
                finished_at=schedule_run_crud.chain_instant(latest_run, "finished_at") or latest_run.finished_at,
            )
        return ProjectScheduleResponse(
            project_id=schedule.project_id,
            project_name=project_name,
            time_zone=getattr(schedule, "time_zone", "UTC"),
            rule_revision=getattr(schedule, "rule_revision", 1),
            row_version=schedule_edit_version(schedule.id, getattr(schedule, "row_version", 1)),
            suspension_reason=suspension,
            registration_state=state,
            latest_occurrence=latest_event,
            cron=schedule.cron,
            disabled=schedule.disabled,
            scheduled_by_user_id=schedule.scheduled_by_user_id,
            mode=schedule.mode,
            force_exec=schedule.force_exec,
            max_retries=schedule.max_retries,
            retry_delay_seconds=schedule.retry_delay_seconds,
            retry_backoff=schedule.retry_backoff,
            retry_max_delay_seconds=schedule.retry_max_delay_seconds,
            next_run_time=(job.next_run_time if job is not None else None),
            task_id=(schedule.project_id if job is not None else None),
            latest_run_chain=latest_run_chain,
        )


project_scheduler_manager: ProjectSchedulerManager | None = None
