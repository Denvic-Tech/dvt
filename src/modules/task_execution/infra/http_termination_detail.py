"""HTTP form of a task's termination detail.

Kept apart from ``http_schemas`` so that low-level schema modules can import it without
pulling the task request schemas and their dependencies.
"""
from pydantic import BaseModel, ConfigDict, Field


class TaskTerminationDetailSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    mechanism: str = Field(..., description="What ended the task, for example 'kernel'")
    scope: str | None = Field(
        None,
        description="Exhausted memory limit: 'container', 'host', or null when unknown",
    )
    memory_bytes: int | None = Field(
        None,
        description="Highest working memory of the worker container during the task, bytes",
    )
    memory_limit_bytes: int | None = Field(
        None, description="Memory limit of the worker container in bytes; null when unlimited"
    )
