from datetime import datetime, timezone
from typing import Literal, Optional
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from src.enums import DVTDefaultRoles


class AdminUserCreateSchema(BaseModel):
    """Схема для создания пользователя в БД"""
    email: EmailStr = Field(..., title="Email пользователя")
    user_name: str = Field(..., title="Имя пользователя")
    password: str = Field(..., title="Пароль пользователя")
    role: DVTDefaultRoles = Field(DVTDefaultRoles.USER, title="Роль пользователя")
    organization_id: Optional[str] = Field(default=None, title="ID организации пользователя")


class AdminUserReadSchema(BaseModel):
    external_id: Optional[str] = Field(default=None, max_length=64)
    email: EmailStr = Field(max_length=255)
    password_version: Optional[int] = Field(default=1)
    auth_provider: Literal["email", "google", "telegram"]
    user_name: Optional[str] = Field(default=None, max_length=255)
    is_verified: bool = Field(default=False, description="User verification status")
    is_active: bool = Field(default=False, description="User account active status")
    role: DVTDefaultRoles | str = Field(default=DVTDefaultRoles.USER)
    signed_up_at: Optional[datetime] = Field(default_factory=lambda: datetime.now(timezone.utc))
    last_password_change: Optional[datetime] = Field(default=None)
    id: str | None = Field(default_factory=lambda: str(uuid4()))
    organization_id: str = Field(description="ID организации пользователя")

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, v: str) -> str:
        return v.lower().strip()

    model_config = ConfigDict(from_attributes=True)


class AdminUserUpdateSchema(BaseModel):
    user_id: str
    email: Optional[EmailStr] = None
    user_name: Optional[str] = None
    password: Optional[str] = None
    role: Optional[DVTDefaultRoles] = None
    is_active: Optional[bool] = None
    is_verified: Optional[bool] = None
    organization_id: Optional[str] = None
