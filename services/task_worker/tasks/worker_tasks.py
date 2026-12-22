import asyncio
import time

import sqlalchemy as sa
from celery.exceptions import Retry
from pydantic import ValidationError

from services.task_worker.celery_app import (
    celery_app,
    ensure_extension_runtime_for_task_process,
    ensure_log_sinks_for_task_process,
    finalize_task_process_logging,
)
from services.task_worker.deps.pipeline_callbacks import on_task_error
from services.task_worker.deps.pipeline_processor import get_pipeline_processor
from services.task_worker.final_write import (
    OUTCOME_CRASHED,
    OUTCOME_ERROR,
    OUTCOME_SUCCESS,
    OUTCOME_TERMINATED,
    FinalWriteDeps,
    TaskOutcome,
    persist_task_outcome,
)
from services.task_worker.helpers import get_async_runner, get_worker_id
from services.task_worker.memory_sampler import read_published_peak
from services.task_worker.supervisor import (
    SupervisedRequest,
    report_claimed,
    report_finished,
    report_intent,
)
from services.task_worker.task_cleanup import TaskExecutionCleanup, cleanup_tmp_partd_artifacts
from services.task_worker.telemetry import run_task_telemetry_loop

from src.db import AsyncSessionLocal
from src.logger import logger
from src.modules.app_settings.public import helpers as app_settings_helpers
from src.modules.extension_management.infra.dependency_manager import (
    ExtensionDependencyManager,
)
from src.modules.task_execution.domain.types import (
    TaskSource,
    TaskTerminationReason,
    TerminationMechanism,
)
from src.modules.task_execution.domain.value_objects import TerminationDetail
from src.modules.task_execution.facade import build_task_execution_facade
from src.modules.task_execution.infra.admission import task_admission_state
from src.node_dsl import ExecutionSettings
from src.schemas.internal import TaskInternal

import config

_FINAL_WRITE_ATTEMPT_TIMEOUT_SEC = 15.0
_FINAL_WRITE_RETRY_PAUSES_SEC = (1.0, 2.0)


def _run_in_loop(coro):
    return get_async_runner().run(coro)


def _fail_unreadable_task(task_payload: object, error: ValidationError) -> None:
    """Claim and fail a task whose payload this worker cannot read.

    Celery acknowledges the message either way; without a claim the row would stay
    QUEUED forever.
    """
    task_id = task_payload.get("task_id") if isinstance(task_payload, dict) else None
    if not isinstance(task_id, str) or not task_id:
        logger.error("Dropping a task message without a task ID", error=str(error))
        return

    worker_id = get_worker_id()
    execution = build_task_execution_facade(celery_app=celery_app)
    message = (
        f"Task payload is not valid for this worker ({error.error_count()} validation errors)"
    )
    log = logger.bind(task_id=task_id)

    async def _claim_and_fail() -> None:
        if not await execution.claim_task.execute(task_id=task_id, worker_id=worker_id):
            log.info("Skipping non-claimable task with an unreadable payload")
            return
        if not await execution.finalize_task.execute(
            task_id=task_id,
            worker_id=worker_id,
            status="ERROR",
            message=message,
        ):
            return
        try:
            # The persisted row carries the identity fields the terminal event needs.
            row = await execution.get_task.execute(task_id=task_id)
            if row is not None:
                await on_task_error(row, message)
        except Exception:
            log.exception("Failed to publish terminal task event after DB finalization")

    try:
        _run_in_loop(_claim_and_fail())
    except Exception:
        log.exception("Failed to persist task terminal state in DB")
    log.error("Task payload is not valid for this worker", error=str(error))


def _persist_final_state(
    task: TaskInternal,
    *,
    execution,
    worker_id: str,
    outcome: TaskOutcome,
    log,
    context: dict,
) -> None:
    """Write the task's final state; hand it to the worker supervisor if PostgreSQL is away."""
    deps = FinalWriteDeps(
        execution=execution,
        session_factory=AsyncSessionLocal,
        worker_id=worker_id,
        log=log,
        memory_peak=read_published_peak,
    )

    async def _attempt(check_committed: bool) -> None:
        with logger.contextualize(**context):
            await asyncio.wait_for(
                persist_task_outcome(
                    outcome,
                    task_id=task.task_id,
                    task=task,
                    deps=deps,
                    check_committed=check_committed,
                ),
                timeout=_FINAL_WRITE_ATTEMPT_TIMEOUT_SEC,
            )

    pauses = (*_FINAL_WRITE_RETRY_PAUSES_SEC, None)
    for attempt, pause in enumerate(pauses):
        try:
            # A failed attempt may still have committed; later attempts check the row.
            _run_in_loop(_attempt(check_committed=attempt > 0))
        except Exception as exc:
            error = exc
        else:
            return
        if pause is not None:
            log.warning(
                "Final state write failed; retrying",
                outcome=outcome.kind,
                retry_in_sec=pause,
                error=str(error),
            )
            time.sleep(pause)

    if report_intent(task.task_id, outcome):
        log.error(
            "Final state could not be written; handed over to the worker supervisor",
            outcome=outcome.kind,
            error=str(error),
        )
    else:
        log.error(
            "Final state could not be written and no worker supervisor can take it",
            outcome=outcome.kind,
            error=str(error),
        )


def _handle_task_payload(task: TaskInternal) -> None:
    worker_id = get_worker_id()
    execution = build_task_execution_facade(celery_app=celery_app)
    context = {
        "user_id": task.user_id,
        "task_id": task.task_id,
        "project_id": task.project_id,
        "send_ws_messages": task.send_ws_messages,
    }
    log = logger.bind(**context)

    def _persist(outcome: TaskOutcome) -> None:
        _persist_final_state(
            task,
            execution=execution,
            worker_id=worker_id,
            outcome=outcome,
            log=log,
            context=context,
        )

    async def _prepare_task():
        with logger.contextualize(**context):
            # A reused child (or a solo worker) must see edits from another process.
            await app_settings_helpers.invalidate_settings_cache()
            try:
                settings = await app_settings_helpers.get_app_settings()
            except Exception:
                # Claim an unreadable configuration before reporting a failure.
                # Otherwise an acknowledged message would leave its row QUEUED.
                if not await execution.claim_task.execute(task_id=task.task_id, worker_id=worker_id):
                    return None
                report_claimed(task.task_id)
                raise
            if not await execution.claim_task.execute(
                task_id=task.task_id,
                worker_id=worker_id,
                max_duration_sec=settings.runtime.max_task_duration_sec,
            ):
                return None
            return settings.runtime

    async def _current_cancellation_reason() -> str | None:
        return await execution.cancellation.get_stop_reason(task_id=task.task_id)

    with logger.contextualize(**context):
        try:
            runtime = _run_in_loop(_prepare_task())
            if runtime is None:
                log.info(f"Skipping non-claimable task ID={task.task_id}")
                return

            limit = runtime.max_task_duration_sec
            deadline = time.monotonic() + limit if limit is not None else None
            report_claimed(task.task_id)

            # Claim first so runtime/readiness failures have an authoritative
            # worker owner and can be persisted as ERROR. Pipeline execution
            # still cannot begin until the required extension revision is loaded.
            ensure_extension_runtime_for_task_process(
                set(getattr(task, "extension_names", None) or ())
            )

            async def _run_task():
                with logger.contextualize(**context):
                    execution_settings = ExecutionSettings.from_app_runtime_settings(runtime)

                    async def _timeout_reason() -> str | None:
                        row = await execution.request_stop.execute(
                            task_id=task.task_id, reason=TaskTerminationReason.TASK_TIMEOUT
                        )
                        return row.termination_reason if row is not None else None

                    if deadline is not None and time.monotonic() >= deadline:
                        return None, await _timeout_reason()
                    if not await execution.mark_task_running.execute(
                        task_id=task.task_id,
                        worker_id=worker_id,
                    ):
                        return None, await _current_cancellation_reason()

                    stop_event = asyncio.Event()
                    cancellation_reason: dict[str, str | None] = {"value": None}

                    async def _watch_cancellation() -> None:
                        remaining = deadline - time.monotonic() if deadline is not None else None
                        try:
                            async with asyncio.timeout(remaining):
                                reason = await execution.cancellation.wait_for_stop(
                                    task_id=task.task_id
                                )
                        except TimeoutError:
                            reason = await _timeout_reason()
                        cancellation_reason["value"] = reason
                        stop_event.set()

                    telemetry_task = asyncio.create_task(
                        run_task_telemetry_loop(task),
                        name=f"task-telemetry-{task.task_id}",
                    )
                    cancellation_watcher = asyncio.create_task(
                        _watch_cancellation(),
                        name=f"task-cancellation-{task.task_id}",
                    )
                    processor = None
                    try:
                        processor = get_pipeline_processor(
                            task=task,
                            stop_event=stop_event,
                            execution_settings=execution_settings,
                        )
                        result = await processor.process()
                        # Synchronous node work can prevent the watcher from running.
                        if (
                            cancellation_reason["value"] is None
                            and deadline is not None and time.monotonic() >= deadline
                        ):
                            return result, await _timeout_reason()
                        # A STOP the watcher has not seen yet is read by the final write.
                        return result, cancellation_reason["value"]
                    finally:
                        await TaskExecutionCleanup().execute(
                            background_tasks=(telemetry_task, cancellation_watcher),
                            processor=processor,
                        )

            result, cancellation_reason = _run_in_loop(_run_task())
            if cancellation_reason is not None:
                outcome = TaskOutcome(OUTCOME_TERMINATED, reason=cancellation_reason)
            elif result is None:
                log.info(f"Skipping task whose RUNNING transition was rejected ID={task.task_id}")
                return
            elif result.success:
                outcome = TaskOutcome(OUTCOME_SUCCESS)
            else:
                detail = None
                if task.source == TaskSource.MCP and result.failed_node_id in task.pipeline:
                    detail = TerminationDetail(
                        mechanism=TerminationMechanism.NODE_ERROR,
                        node_id=result.failed_node_id,
                        node_type=task.pipeline[result.failed_node_id].name,
                        error_code=result.error_code,
                    )
                outcome = TaskOutcome(
                    OUTCOME_ERROR,
                    message=result.error_message or "Task processing finished unsuccessfully",
                    detail=detail,
                )
        except Exception as exc:
            _persist(TaskOutcome(OUTCOME_CRASHED, message=str(exc)))
            log.exception("Task crashed in celery worker")
            return

        _persist(outcome)


def _run_with_new_loop(coro):
    return asyncio.run(coro)


def _coerce_task(payload: TaskInternal | dict) -> TaskInternal:
    if isinstance(payload, TaskInternal):
        return payload
    return TaskInternal.model_validate(payload)


@celery_app.task(
    name="task_worker.handle_task",
    queue=config.CELERY.CELERY_TASKS_QUEUE,
    Request=SupervisedRequest,
)
def handle_task(task_payload: TaskInternal | dict) -> None:
    try:
        ensure_log_sinks_for_task_process()
        try:
            task = _coerce_task(task_payload)
        except ValidationError as error:
            _fail_unreadable_task(task_payload, error)
        else:
            _handle_task_payload(task)
    finally:
        # Safety net for failures before the task-scoped cleanup object is created.
        cleanup_tmp_partd_artifacts()
        finalize_task_process_logging()
        report_finished(handle_task.request.id)


async def _install_while_admitted(extension_name: str):
    # INSTALLING covers queued work. A delayed duplicate or an installation whose
    # shared status another worker has settled can also be in flight. Hold the
    # shared advisory lock until pip finishes. The manager only tries its exclusive
    # counterpart, so it can poll or cancel without waiting on a long installation.
    async with AsyncSessionLocal() as session:
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock_shared(hashtext('dvt.worker.extension_install'))")
        )
        if (await task_admission_state(session)).worker_frozen:
            return None
        return await ExtensionDependencyManager().install_dependencies(extension_name)


@celery_app.task(
    name="task_worker.install_extension_deps",
    queue=config.CELERY.CELERY_DEPS_QUEUE,
    Request=SupervisedRequest,
    max_retries=None,
)
def install_extension_deps(payload: dict) -> None:
    """Install dependencies for one extension in the one-slot worker container."""
    ensure_log_sinks_for_task_process()
    extension_name = (payload or {}).get("extension_name")
    log = logger.bind(extension_name=extension_name)

    if not extension_name:
        log.error("Missing extension_name in payload")
        finalize_task_process_logging()
        report_finished(install_extension_deps.request.id)
        return

    try:
        result = _run_with_new_loop(_install_while_admitted(extension_name))
        if result is None:
            raise install_extension_deps.retry(countdown=5)
        if result.success:
            log.info(f"Extension dependencies installed count={result.dependencies_count}")
        else:
            log.error(f"Extension dependencies installation failed error={result.error_message}")
    except Retry:
        raise
    except Exception:
        log.exception("Failed to install extension dependencies")
        raise
    finally:
        finalize_task_process_logging()
        report_finished(install_extension_deps.request.id)
