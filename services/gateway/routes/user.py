from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import update

from core.time_zones import time_zone_catalog, time_zone_rules_version, validate_time_zone

from src.db.fastapi.dependencies import AsyncSessionDepends
from src.modules.app_settings.public.time_zones import TimeZoneSettings, get_time_zone_settings
from src.modules.user.infra.db_models import UserRecord
from src.modules.user.infra.fastapi.dependencies import UserAccessOnly
from src.schemas.http.user import UserReadSchema, UserTimeZoneUpdate
from src.utils.permissions import ModulePermission, has_permission

r = router = APIRouter(prefix="/user", tags=["User"])


async def profile_settings(session: AsyncSessionDepends) -> TimeZoneSettings:
    return await get_time_zone_settings(session)


def _available(name: str | None) -> bool:
    try:
        return bool(name and validate_time_zone(name))
    except ValueError:
        return False


def _profile(user: UserRecord, settings: TimeZoneSettings) -> UserReadSchema:
    profile = UserReadSchema.model_validate(user, from_attributes=True)
    profile.master_form_instant_fields_enabled = has_permission(user, ModulePermission.MASTER_FORMS)
    profile.time_zone_preferences_enabled = True
    profile.instance_time_zone = settings.time_zone
    profile.instance_time_zone_revision = settings.revision
    profile.instance_time_zone_source = settings.source
    profile.time_zone_rules_version = time_zone_rules_version()
    profile.zoned_schedules_enabled = settings.zoned_schedules_enabled and has_permission(
        user, ModulePermission.SCHEDULES
    )
    profile.instance_time_zone_available = _available(settings.time_zone)
    profile.personal_time_zone_available = (
        profile.time_zone_mode != "named" or _available(profile.time_zone)
    )
    return profile


@router.get("/info", response_model=UserReadSchema, summary="Получить информацию о пользователе")
async def get_user_info(
    user: UserAccessOnly,
    settings: Annotated[TimeZoneSettings, Depends(profile_settings)],
):
    return _profile(user, settings)


@router.get("/time-zones")
async def get_user_time_zones(_user: UserAccessOnly) -> list[str]:
    """The same offline catalog used by the scheduler, without administrative settings."""
    return list(time_zone_catalog())


@router.patch("/time-zone", response_model=UserReadSchema)
async def update_user_time_zone(
    request: UserTimeZoneUpdate, user: UserAccessOnly, session: AsyncSessionDepends,
):
    # Set these columns only, never write back a possibly stale role or organization.
    account = await session.scalar(
        update(UserRecord)
        .where(
            UserRecord.id == user.id, UserRecord.is_active.is_(True), UserRecord.is_verified.is_(True)
        )
        .values(time_zone_mode=request.mode, time_zone=request.time_zone)
        .returning(UserRecord)
    )
    if account is None:
        raise HTTPException(status_code=403, detail="Active account required")
    profile = _profile(account, await get_time_zone_settings(session))
    await session.commit()
    return profile
