from typing import Any, Dict, List
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from core.types import Column

from src.models.mixins.timestamped import _utcnow
from src.schemas.http.event_time import EventRead, EventTime


class QueueTopicCreateSchema(BaseModel):
    """Schema for creating a queue topic."""

    name: str = Field(description="Name of the topic")
    columns_schema: list[Column] = Field(description="Data's schema of the topic")


class QueueTopicReadSchema(EventRead):
    """Schema for reading a queue topic."""

    created_at: EventTime = Field(
        default_factory=_utcnow, description="Timestamp when the record was created"
    )
    updated_at: EventTime = Field(
        default_factory=_utcnow, description="Timestamp when the record was last updated"
    )
    id: str | None = Field(default_factory=lambda: str(uuid4()))
    name: str = Field(description="Name of the topic")
    columns_schema: list[Column] = Field(description="Data's schema of the topic")

    model_config = ConfigDict(from_attributes=True)


class QueueTopicUpdateSchema(BaseModel):
    """Schema for updating a queue topic."""

    name: str | None = Field(default=None, description="Name of the topic")
    columns_schema: list[Column] | None = Field(
        default=None, description="Data's schema of the topic"
    )


class QueueTopicDataSchema(BaseModel):
    data: List[Dict[str, Any]]


class QueueTopicDataSuccessSchema(BaseModel):
    success: bool
    message: str
    stored_count: int
