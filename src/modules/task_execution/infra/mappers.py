from src.pipeline.execution_mode import PipelineExecutionMode
from src.schemas.internal import TaskInternal

from ..domain.entities import TaskExecution
from ..domain.types import TaskExecutionStatus, TaskSource, TerminationMechanism
from ..domain.value_objects import TerminationDetail


def task_internal_to_execution(task: TaskInternal) -> TaskExecution:
    return TaskExecution(
        task_id=task.task_id,
        user_id=task.user_id,
        organization_id=task.organization_id,
        project_id=task.project_id,
        mode=PipelineExecutionMode(task.mode),
        source=TaskSource(task.source),
        status=TaskExecutionStatus.PENDING,
        force_exec=task.force_exec,
        queued_at=task.queued_at,
        schedule_run_id=task.schedule_run_id,
        schedule_attempt=task.schedule_attempt,
    )


def termination_detail_to_json(detail: TerminationDetail) -> dict[str, object]:
    if detail.mechanism == TerminationMechanism.NODE_ERROR:
        return {
            "mechanism": str(detail.mechanism),
            "node_id": detail.node_id,
            "node_type": detail.node_type,
            "error_code": detail.error_code,
        }
    return {
        "mechanism": str(detail.mechanism),
        "scope": str(detail.scope) if detail.scope is not None else None,
        "memory_bytes": detail.memory_bytes,
        "memory_limit_bytes": detail.memory_limit_bytes,
    }


def termination_detail_from_json(value: object) -> TerminationDetail | None:
    """Read a stored detail; unknown keys are ignored and an unreadable value maps to None."""
    if not isinstance(value, dict):
        return None
    mechanism = value.get("mechanism")
    if not isinstance(mechanism, str):
        return None
    scope = value.get("scope")
    return TerminationDetail(
        mechanism=mechanism,
        scope=scope if isinstance(scope, str) else None,
        memory_bytes=_optional_int(value.get("memory_bytes")),
        memory_limit_bytes=_optional_int(value.get("memory_limit_bytes")),
        node_id=value.get("node_id") if isinstance(value.get("node_id"), str) else None,
        node_type=value.get("node_type") if isinstance(value.get("node_type"), str) else None,
        error_code=value.get("error_code") if isinstance(value.get("error_code"), str) else None,
    )


def _optional_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None
