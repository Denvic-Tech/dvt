from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from ..entities import EnqueueTaskResult, TaskExecution
from ..types import TaskExecutionStatus, TaskTerminationReason
from ..value_objects import TerminationDetail


class TaskExecutionRepository(Protocol):
    """Persistence contract for lifecycle transitions and their outbox transaction."""

    async def create_pending(self, execution: TaskExecution) -> TaskExecution: ...

    async def enqueue_with_dispatch(
        self,
        execution: TaskExecution,
        payload: dict[str, object],
    ) -> EnqueueTaskResult: ...

    async def claim(
        self, *, task_id: str, worker_id: str, max_duration_sec: int | None = None
    ) -> bool: ...

    async def mark_running(self, *, task_id: str, worker_id: str) -> bool: ...

    async def finalize(
        self,
        *,
        task_id: str,
        worker_id: str,
        status: TaskExecutionStatus,
        message: str | None = None,
        termination_reason: TaskTerminationReason | str | None = None,
        memory_peak_bytes: int | None = None,
        termination_detail: TerminationDetail | None = None,
    ) -> bool: ...

    async def finalize_reconciled(
        self,
        *,
        task_id: str,
        termination_reason: TaskTerminationReason,
        message: str | None = None,
        termination_detail: TerminationDetail | None = None,
        memory_peak_bytes: int | None = None,
        expected_worker_id: str | None = None,
    ) -> TaskExecution | None:
        """Finalize a requested termination or a lost worker-owned execution.

        When ``expected_worker_id`` is given, a row assigned to another worker is left
        unchanged and ``None`` is returned.
        """
        ...

    async def fail_pending(
        self,
        *,
        task_id: str,
        termination_reason: TaskTerminationReason | None,
        message: str | None = None,
    ) -> TaskExecution | None: ...

    async def get(self, *, task_id: str) -> TaskExecution | None: ...

    async def list_for_reconciliation(
        self,
        *,
        statuses: Sequence[TaskExecutionStatus],
        limit: int = 1000,
    ) -> Sequence[TaskExecution]: ...

    async def request_stop(
        self,
        *,
        task_id: str,
        reason: TaskTerminationReason,
        hard: bool,
    ) -> TaskExecution | None: ...

    async def list_worker_owned_active(self, *, limit: int = 1000) -> Sequence[TaskExecution]: ...

    async def list_unadmitted_children(
        self,
        *,
        older_than: datetime,
        limit: int = 100,
    ) -> Sequence[TaskExecution]:
        """Prepared nested executions without a dispatch, unchanged since ``older_than``."""
        ...
