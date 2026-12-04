from datetime import UTC, datetime

from src.modules.task_execution.domain.types import (
    TaskExecutionStatus,
    TaskSource,
    TaskTerminationReason,
)
from src.modules.task_execution.domain.value_objects import TerminationDetail
from src.modules.task_execution.infra.http_mapping import task_read_to_info
from src.modules.task_execution.infra.queries.tasks import TaskReadModel
from src.pipeline.execution_mode import PipelineExecutionMode

_NOW = datetime(2026, 12, 3, tzinfo=UTC)


def _read_model(**changes) -> TaskReadModel:
    values = {
        "task_id": "task-1",
        "user_id": "user",
        "organization_id": "org",
        "project_id": "project",
        "mode": PipelineExecutionMode.FULL,
        "force_exec": False,
        "source": TaskSource.API,
        "status": TaskExecutionStatus.SUCCESS,
        "assigned_worker_id": "worker-a",
        "queued_at": _NOW,
        "started_at": _NOW,
        "finished_at": _NOW,
        "updated_at": _NOW,
        "message": None,
        "termination_reason": None,
        "schedule_run_id": None,
        "schedule_attempt": None,
    }
    values.update(changes)
    return TaskReadModel(**values)


def test_task_info_returns_termination_reason_detail_and_memory_peak():
    task = _read_model(
        status=TaskExecutionStatus.ERROR,
        message="killed by the kernel",
        termination_reason=TaskTerminationReason.OOM_GUARD,
        termination_detail=TerminationDetail(
            mechanism="kernel",
            scope="container",
            memory_bytes=2_000_000_000,
            memory_limit_bytes=4_294_967_296,
        ),
        memory_peak_bytes=5_000_000_000,
    )

    body = task_read_to_info(task).model_dump(mode="json")

    assert body["termination_reason"] == "OOM_GUARD"
    assert body["termination_detail"] == {
        "mechanism": "kernel",
        "scope": "container",
        "memory_bytes": 2_000_000_000,
        "memory_limit_bytes": 4_294_967_296,
    }
    assert body["memory_peak_bytes"] == 5_000_000_000


def test_task_info_returns_nulls_when_nothing_was_recorded():
    body = task_read_to_info(_read_model()).model_dump(mode="json")

    assert body["status"] == "SUCCESS"
    assert body["termination_reason"] is None
    assert body["termination_detail"] is None
    assert body["memory_peak_bytes"] is None
