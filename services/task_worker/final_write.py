"""Persist the final state of a pipeline task.

Used by the execution process and, for an outcome it could not write, by the supervisor
thread of the MainProcess. Every dependency is an argument: the supervisor thread passes its
own session factory and Valkey client and must never reach the objects of the execution
process path (``AsyncSessionLocal``, ``get_redis()``).
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from services.task_worker.deps.pipeline_callbacks import (
    on_task_canceled,
    on_task_error,
    on_task_success,
)

from src.crud import project as project_crud
from src.modules.task_execution.domain.policies import terminal_status_for_termination_reason
from src.modules.task_execution.domain.types import TaskExecutionStatus, TaskTerminationReason
from src.modules.task_execution.domain.value_objects import TerminationDetail
from src.pipeline.execution_mode import PipelineExecutionMode

OUTCOME_SUCCESS = "success"
OUTCOME_ERROR = "error"
OUTCOME_TERMINATED = "terminated"
OUTCOME_CRASHED = "crashed"
OUTCOME_KINDS = frozenset({OUTCOME_SUCCESS, OUTCOME_ERROR, OUTCOME_TERMINATED, OUTCOME_CRASHED})

_CANCELLING_STOP_REASONS = frozenset({
    TaskTerminationReason.USER_STOP.value,
    TaskTerminationReason.USER_HARD_STOP.value,
})


@dataclass(frozen=True, slots=True)
class TaskOutcome:
    """What the task body decided, before anything was written.

    ``success`` and ``error``: the pipeline ran (``message`` for an error);
    ``terminated``: a stop reason was observed (``reason``);
    ``crashed``: the task body raised (``message`` is the exception text).
    """

    kind: str
    message: str | None = None
    reason: str | None = None
    detail: TerminationDetail | None = None


class FinalWrite(StrEnum):
    WRITTEN = "written"
    NOT_WRITABLE = "not_writable"


@dataclass(frozen=True, slots=True)
class FinalWriteDeps:
    execution: Any  # TaskExecutionFacade
    session_factory: Callable[[], Any]
    worker_id: str
    log: Any  # loguru-compatible: info, success, warning, error, exception
    redis_client: Any = None  # None: the events module's own per-loop client
    # Peak working memory of the worker container during the task, read when the terminal
    # state is written; None when unknown.
    memory_peak: Callable[[], int | None] = lambda: None


async def persist_task_outcome(
    outcome: TaskOutcome,
    *,
    task_id: str,
    task: Any | None,
    deps: FinalWriteDeps,
    check_committed: bool,
) -> FinalWrite:
    """Write the outcome; raise only when the database did not answer.

    ``task`` is the task payload (``TaskInternal``), or None when it is not available: the
    event then takes its identity from the row and the graph cleanup is skipped.
    ``check_committed``: an earlier attempt may have committed before it raised, so a
    rejected write counts as written when the row already holds the intended state.
    """
    return await _OutcomeWriter(
        outcome, task_id=task_id, task=task, deps=deps, check_committed=check_committed
    ).run()


class _OutcomeWriter:
    def __init__(self, outcome, *, task_id, task, deps, check_committed) -> None:
        self._outcome = outcome
        self._task_id = task_id
        self._task = task
        self._execution = deps.execution
        self._deps = deps
        self._log = deps.log
        self._check_committed = check_committed

    async def run(self) -> FinalWrite:
        kind = self._outcome.kind
        if kind in (OUTCOME_SUCCESS, OUTCOME_ERROR):
            # Closes the race where STOP commits after the last node but before the
            # cancellation watcher observed it.
            reason = await self._stop_reason()
            if reason is not None:
                return await self._terminated(reason)
        if kind == OUTCOME_SUCCESS:
            return await self._success()
        if kind == OUTCOME_ERROR:
            written = await self._error(self._outcome.message)
            self._log.error(f"Task ID={self._task_id} done unsuccessfully")
            return written
        if kind == OUTCOME_TERMINATED:
            return await self._terminated(self._outcome.reason)
        if kind == OUTCOME_CRASHED:
            reason = await self._stop_reason()
            if reason in _CANCELLING_STOP_REASONS:
                return await self._cancelled(reason)
            return await self._error(self._outcome.message)
        raise ValueError(f"Unknown task outcome kind: {kind!r}")

    async def _stop_reason(self) -> str | None:
        return await self._execution.cancellation.get_stop_reason(task_id=self._task_id)

    async def _success(self) -> FinalWrite:
        if await self._finalize(TaskExecutionStatus.SUCCESS):
            await self._clear_graph_dirty()
            await self._emit(TaskExecutionStatus.SUCCESS)
            self._log.success(f"Task ID={self._task_id} done successfully")
            return FinalWrite.WRITTEN
        # SUCCESS is intentionally rejected from CANCEL_REQUESTED. Re-read
        # PostgreSQL so a STOP racing with finalization becomes CANCELLED.
        late_reason = await self._stop_reason()
        if late_reason is not None:
            return await self._terminated(late_reason)
        self._log.warning(f"Task ID={self._task_id} terminal SUCCESS transition was rejected")
        return FinalWrite.NOT_WRITABLE

    async def _terminated(self, reason: str) -> FinalWrite:
        if terminal_status_for_termination_reason(reason) == TaskExecutionStatus.ERROR:
            written = await self._error(f"Task terminated: {reason}")
            self._log.warning(
                f"Task ID={self._task_id} terminated with failure reason={reason}"
            )
            return written
        written = await self._cancelled(reason)
        self._log.info(f"Task ID={self._task_id} cancelled cooperatively")
        return written

    async def _error(self, message: str | None) -> FinalWrite:
        fields = {"termination_detail": self._outcome.detail} if self._outcome.detail else {}
        if not await self._finalize(TaskExecutionStatus.ERROR, message=message, **fields):
            return FinalWrite.NOT_WRITABLE
        await self._emit(TaskExecutionStatus.ERROR, message)
        return FinalWrite.WRITTEN

    async def _cancelled(self, reason: str) -> FinalWrite:
        if not await self._finalize(TaskExecutionStatus.CANCELLED, termination_reason=reason):
            return FinalWrite.NOT_WRITABLE
        await self._emit(TaskExecutionStatus.CANCELLED)
        return FinalWrite.WRITTEN

    async def _finalize(self, status: TaskExecutionStatus, **fields: str | TerminationDetail | None) -> bool:
        if await self._execution.finalize_task.execute(
            task_id=self._task_id,
            worker_id=self._deps.worker_id,
            status=status.value,
            memory_peak_bytes=self._deps.memory_peak(),
            **fields,
        ):
            return True
        if not self._check_committed:
            return False
        row = await self._execution.get_task.execute(task_id=self._task_id)
        return (
            row is not None
            and row.status == status
            and row.assigned_worker_id == self._deps.worker_id
            # Another writer's ERROR carries its own message; CANCELLED may carry a merged
            # stop reason, and its event is the same either way.
            and (status != TaskExecutionStatus.ERROR or _is_our_message(row.message, fields))
        )

    async def _clear_graph_dirty(self) -> None:
        task = self._task
        if task is None:
            self._log.warning(
                "Task payload is not available; changed graph nodes stay marked",
                task_id=self._task_id,
            )
            return
        if not (
            task.mode == PipelineExecutionMode.FULL
            and task.changed_node_ids
            and task.graph_revision is not None
        ):
            return
        try:
            async with self._deps.session_factory() as session:
                await project_crud.clear_project_graph_dirty_if_revision(
                    session,
                    project_id=task.project_id,
                    graph_revision=task.graph_revision,
                    node_ids=task.changed_node_ids,
                )
                await session.commit()
        except Exception:
            # The row is already SUCCESS; the nodes stay marked and run again next time.
            self._log.exception("Failed to clear changed graph nodes after task success")

    async def _emit(self, status: TaskExecutionStatus, message: str | None = None) -> None:
        redis_client = self._deps.redis_client
        try:
            subject = self._task
            if subject is None:
                # The persisted row carries the identity fields the terminal event needs.
                subject = await self._execution.get_task.execute(task_id=self._task_id)
                if subject is None:
                    return
            if status == TaskExecutionStatus.SUCCESS:
                await on_task_success(subject, redis_client=redis_client)
            elif status == TaskExecutionStatus.CANCELLED:
                await on_task_canceled(subject, redis_client=redis_client)
            else:
                await on_task_error(
                    subject, message or "Task execution failed", redis_client=redis_client
                )
        except Exception:
            self._log.exception("Failed to publish terminal task event after DB finalization")


def _is_our_message(stored: str | None, fields: dict) -> bool:
    message = fields.get("message")
    if stored == message:
        return True
    # A handed-over message may have been shortened to fit the channel record.
    return bool(message) and stored is not None and stored.startswith(message)
