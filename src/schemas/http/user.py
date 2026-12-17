from typing import Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from src import enums


class UserReadSchema(BaseModel):
    """Схема для чтения пользователя с БД"""

    external_id: Optional[str] = Field(default=None, max_length=64)
    email: EmailStr = Field(max_length=255)
    user_name: Optional[str] = Field(default=None, max_length=255)
    role: enums.DVTDefaultRoles | str = Field(default=enums.DVTDefaultRoles.USER)
    organization_id: str = Field(description="ID организации пользователя")

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, v: str) -> str:
        return v.lower().strip()

    model_config = ConfigDict(from_attributes=True)
