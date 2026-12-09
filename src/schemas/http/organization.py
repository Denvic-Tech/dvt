from datetime import datetime
from uuid import uuid4

from pydantic import BaseModel, Field

from src.models.mixins.timestamped import _utcnow


class OrganizationCreateSchema(BaseModel):
    """Schema for creating an organization."""

    name: str = Field(description="Organization name")
    description: str | None = Field(default=None, description="Organization description")
    inn: str | None = Field(default=None, description="Organization INN")
    is_active: bool = Field(default=True, description="Is organization active")


class OrganizationReadSchema(BaseModel):
    """Schema for reading an organization."""

    projects_count: int = 0
    created_at: datetime = Field(
        default_factory=_utcnow, description="Timestamp when the record was created"
    )
    updated_at: datetime = Field(
        default_factory=_utcnow, description="Timestamp when the record was last updated"
    )
    id: str | None = Field(default_factory=lambda: str(uuid4()))
    name: str = Field(description="Organization name")
    description: str | None = Field(default=None, description="Organization description")
    inn: str | None = Field(default=None, description="Organization INN")
    is_active: bool = Field(default=True, description="Is organization active")

    class Config:
        from_attributes = True


class OrganizationUpdateSchema(BaseModel):
    """Schema for updating an organization."""

    name: str | None = Field(default=None, description="Organization name")
    description: str | None = Field(default=None, description="Organization description")
    inn: str | None = Field(default=None, description="Organization INN")
    is_active: bool | None = Field(default=None, description="Is organization active")
