from typing import Annotated
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from src.models.mixins.timestamped import _utcnow
from src.schemas.http.event_time import EventRead, EventTime

OrganizationName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class OrganizationCreateSchema(BaseModel):
    """Schema for creating an organization."""

    name: OrganizationName = Field(description="Organization name")
    description: str | None = Field(default=None, description="Organization description")
    inn: str | None = Field(default=None, description="Organization INN")
    is_active: bool = Field(default=True, description="Is organization active")


class OrganizationReadSchema(EventRead):
    """Schema for reading an organization."""

    projects_count: int = 0
    created_at: EventTime = Field(
        default_factory=_utcnow, description="Timestamp when the record was created"
    )
    updated_at: EventTime = Field(
        default_factory=_utcnow, description="Timestamp when the record was last updated"
    )
    id: str | None = Field(default_factory=lambda: str(uuid4()))
    name: str = Field(description="Organization name")
    description: str | None = Field(default=None, description="Organization description")
    inn: str | None = Field(default=None, description="Organization INN")
    is_active: bool = Field(default=True, description="Is organization active")

    model_config = ConfigDict(from_attributes=True)


class OrganizationUpdateSchema(BaseModel):
    """Schema for updating an organization."""

    name: OrganizationName = Field(default=None, description="Organization name")
    description: str | None = Field(default=None, description="Organization description")
    inn: str | None = Field(default=None, description="Organization INN")
    is_active: bool | None = Field(default=None, description="Is organization active")
