from datetime import UTC, datetime
from typing import Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    computed_field,
    field_validator,
    model_validator,
)

from core.time_zones import validate_time_zone

from src import enums
from src.utils.permissions import ModulePermission, assignable_roles, permissions_for_role


class UserAccountSchema(BaseModel):
    """Схема для чтения пользователя с БД"""

    external_id: str | None = Field(default=None, max_length=64)
    email: EmailStr = Field(max_length=255)
    user_name: str | None = Field(default=None, max_length=255)
    role: enums.DVTDefaultRoles | str = Field(default=enums.DVTDefaultRoles.USER)
    organization_id: str = Field(description="ID организации пользователя")

    @computed_field
    @property
    def permissions(self) -> list[ModulePermission]:
        """Effective module grants computed from the authenticated account."""
        return sorted(permissions_for_role(self.role))

    @computed_field
    @property
    def assignable_roles(self) -> list[enums.DVTDefaultRoles]:
        return list(assignable_roles(self.role))

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, v: str) -> str:
        return v.lower().strip()

    model_config = ConfigDict(from_attributes=True)


class UserReadSchema(UserAccountSchema):
    """Own profile. The separate auth account schema omits personal preferences."""

    time_zone_mode: Literal["device", "named", "instance"] | None = None
    time_zone: str | None = None
    master_form_instant_fields_enabled: bool = False
    time_zone_preferences_enabled: bool = False
    server_time: datetime | None = Field(default_factory=lambda: datetime.now(UTC))
    instance_time_zone: str = "UTC"
    instance_time_zone_revision: int = 0
    instance_time_zone_source: str = "default"
    time_zone_rules_version: str = ""
    zoned_schedules_enabled: bool = False
    instance_time_zone_available: bool = True
    personal_time_zone_available: bool = True


class UserTimeZoneUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["device", "named", "instance"]
    time_zone: str | None = Field(None, max_length=128)

    @model_validator(mode="after")
    def validate_pair(self) -> Self:
        if self.mode == "named":
            if not self.time_zone:
                raise ValueError("time_zone is required in named mode")
            self.time_zone = validate_time_zone(self.time_zone)
        elif self.time_zone is not None:
            raise ValueError("Only named mode accepts time_zone")
        return self
