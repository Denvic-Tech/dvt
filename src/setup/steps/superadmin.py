from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from usrak.core.security import hash_password

from core.time_zones import time_zone_catalog, validate_time_zone

from src import enums
from src.modules.app_settings.public import helpers
from src.modules.app_settings.public.time_zones import INSTANCE_ZONE_KEY, get_time_zone_settings
from src.modules.user.infra.db_models import UserRecord
from src.setup import api as setup_api
from src.setup.dsl import BaseSetupStep, SetupStepField
from src.setup.exceptions import SetupConflictError, SetupValidationError


class SuperadminSetupPayload(BaseModel):
    email: EmailStr = Field(
        ...,
        max_length=255,
        description="Адрес электронной почты",
        json_schema_extra={"setup_label": "Email", "setup_type": "email"},
    )
    password: str = Field(
        ...,
        min_length=8,
        max_length=255,
        description="Пароль",
        json_schema_extra={
            "setup_label": "Password",
            "setup_type": "password",
            "sensitive": True,
        },
    )


    instance_time_zone: str | None = Field(
        default=None, max_length=128, json_schema_extra={"setup_label": "Часовой пояс DVT"}
    )

    @field_validator("instance_time_zone")
    @classmethod
    def validate_zone(cls, value: str | None) -> str | None:
        return validate_time_zone(value) if value is not None else None


class SuperadminSetupStep(BaseSetupStep):
    CODE = "superadmin"
    ORDER = 20
    TITLE = "Супер-пользователь"
    DESCRIPTION = "Создайте аккаунт супер-пользователя."
    SUBMIT_LABEL = "Создайте супер-пользователя."

    @classmethod
    async def is_completed(cls, session: AsyncSession) -> bool:
        return await setup_api.has_superadmin(session)

    @classmethod
    async def build_fields(
        cls,
        session: AsyncSession,
        *,
        completed: bool,
    ) -> list[SetupStepField]:
        user = await setup_api.get_first_superadmin(session)
        if completed:
            return cls.build_fields_from_model(
                SuperadminSetupPayload,
                include=("email", "password"),
                values={"email": user.email} if user else None,
            )
        candidate = await get_time_zone_settings(session)
        fields = cls.build_fields_from_model(
            SuperadminSetupPayload, values={"instance_time_zone": candidate.time_zone}
        )
        for field in fields:
            if field.key == "instance_time_zone":
                field.time_zone_source = candidate.source
                field.time_zone_options = list(time_zone_catalog())
        return fields

    @classmethod
    async def submit(cls, session: AsyncSession, values: Mapping[str, Any]) -> None:
        if await setup_api.has_superadmin(session):
            raise SetupConflictError("Супер-пользователь уже существует.")

        organization = await setup_api.get_first_organization(session)
        if organization is None:
            raise SetupValidationError("Организация должна существовать для супер-пользователя.")

        payload = cls.validate_model(SuperadminSetupPayload, values)
        email = payload.email.lower()
        existing_user = await setup_api.get_user_by_email(session, email)
        if existing_user is not None:
            raise SetupConflictError("Пользователь с таким email уже существует.")

        user = UserRecord(
            email=email,
            user_name=email,
            hashed_password=hash_password(payload.password),
            auth_provider="email",
            time_zone_mode="instance",
            is_verified=True,
            is_active=True,
            role=enums.DVTDefaultRoles.SUPERADMIN.value,
            organization_id=organization.id,
        )
        if payload.instance_time_zone is not None:
            current = await get_time_zone_settings(session, lock=True)
            if current.time_zone != payload.instance_time_zone:
                if current.source == "manual":
                    raise SetupConflictError("Часовой пояс уже изменён. Обновите страницу.")
                await helpers.set_setting_value(
                    INSTANCE_ZONE_KEY,
                    payload.instance_time_zone,
                    session=session,
                    changed_by="setup:manual",
                    change_reason="Selected during initial setup",
                )
        session.add(user)
        await session.commit()
        await helpers.invalidate_settings_cache()
        await session.refresh(user)
