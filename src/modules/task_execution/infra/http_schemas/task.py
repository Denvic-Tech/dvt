from datetime import datetime

from pydantic import BaseModel, Field

from src.schemas.http.common import CommonResponse
from src.schemas.http.project_variable import ProjectVariableBase

from ...domain.types import TaskExecutionStatus, TaskSource
from ..http_termination_detail import TaskTerminationDetailSchema


class TaskCreateRequest(BaseModel):
    variables: dict[str, ProjectVariableBase] | None = Field(
        default=None,
        description="Typed runtime-переменные для конкретного запуска",
    )


class TaskResponse(CommonResponse):
    task_id: str


class TaskInfo(BaseModel):
    task_id: str = Field(..., description="Task's ID")
    status: TaskExecutionStatus = Field(..., description="Task's status")
    started_at: datetime | None = Field(None, description="Task processing started time")
    message: str | None = Field(None, description="Optional task's message")
    source: TaskSource = Field(..., description="Task source")
    termination_reason: str | None = Field(
        None, description="Reason for task termination if applicable"
    )
    termination_detail: TaskTerminationDetailSchema | None = Field(
        None, description="How the task was terminated, when recorded"
    )
    memory_peak_bytes: int | None = Field(
        None, description="Peak working memory of the whole worker container during the task"
    )
