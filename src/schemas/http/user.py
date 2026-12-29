from pydantic import BaseModel, ConfigDict, EmailStr, Field, computed_field, field_validator

from src import enums
from src.utils.permissions import ModulePermission, assignable_roles, permissions_for_role


class UserReadSchema(BaseModel):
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
