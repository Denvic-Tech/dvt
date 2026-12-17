from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException, status

from src.db.fastapi.dependencies import AsyncSessionDepends
from src.modules.app_settings.domain.exceptions import (
    SettingNotFoundError,
    SettingReadOnlyError,
    SettingValidationError,
)
from src.modules.app_settings.public import helpers
from src.modules.user.infra.fastapi.dependencies import UserSuperadminAccessOnly

from ..helpers import (
    _actor_id,
    _ensure_editable,
    _iter_update_items,
    _map_settings_error,
    _settings_to_schema,
    _public_value,
)
from ..schemas import (
    AppSettingsReadSchema,
    AppSettingsUpdateSchema,
)
from src.modules.app_settings.infra.schemas import AppSettingHistoryItemSchema

r = router = APIRouter()


@router.get("", response_model=AppSettingsReadSchema)
async def get_app_settings(
    session: AsyncSessionDepends,
    user: UserSuperadminAccessOnly,  # noqa: ARG001
) -> AppSettingsReadSchema:
    settings = await helpers.get_app_settings(session=session)
    return _settings_to_schema(settings)


@router.post("", response_model=AppSettingsReadSchema)
async def upsert_app_settings(
    request: AppSettingsUpdateSchema,
    session: AsyncSessionDepends,
    user: UserSuperadminAccessOnly,  # noqa: ARG001
) -> AppSettingsReadSchema:
    items = list(_iter_update_items(request))
    try:
        for key, value in items:
            await helpers.set_setting_value(
                key,
                value,
                session=session,
                changed_by=_actor_id(user),
            )
    except (SettingNotFoundError, SettingReadOnlyError, SettingValidationError) as exc:
        raise _map_settings_error(exc) from exc

    await session.commit()
    await helpers.invalidate_settings_cache()

    settings = await helpers.get_app_settings(session=session)
    return _settings_to_schema(settings)


def _history_rows(history) -> list[AppSettingHistoryItemSchema]:
    rows = []
    for item in history:
        definition = helpers.get_setting_definition(item.key)
        row = AppSettingHistoryItemSchema.model_validate(item.__dict__)
        if definition.secret:
            row.old_value = row.new_value = None
            row.change_reason = None
        else:
            if row.old_value is None:
                row.old_value = definition.default
            if row.new_value is None:
                row.new_value = definition.default
        rows.append(row)
    return rows


@router.get("/history", response_model=list[AppSettingHistoryItemSchema])
async def get_app_settings_history(
    session: AsyncSessionDepends,
    user: UserSuperadminAccessOnly,  # noqa: ARG001
) -> list[AppSettingHistoryItemSchema]:
    return _history_rows(await helpers.get_setting_history(None, session=session))


@router.get("/{key}/history", response_model=list[AppSettingHistoryItemSchema])
async def get_app_setting_history(
    key: str,
    session: AsyncSessionDepends,
    user: UserSuperadminAccessOnly,  # noqa: ARG001
) -> list[AppSettingHistoryItemSchema]:
    try:
        history = await helpers.get_setting_history(key, session=session)
    except SettingNotFoundError as exc:
        raise _map_settings_error(exc) from exc
    return _history_rows(history)


@router.get("/{key}", response_model=Any)
async def get_app_settings_by_key(
    key: str,
    session: AsyncSessionDepends,
    user: UserSuperadminAccessOnly,  # noqa: ARG001
) -> Any:
    try:
        settings = await helpers.get_app_settings(session=session)
        return _public_value(key, settings.get(key))
    except (KeyError, ValueError, AttributeError, SettingNotFoundError) as exc:
        raise HTTPException(status_code=404, detail="App setting key not found") from exc


@router.post("/{key}", response_model=Any, status_code=status.HTTP_201_CREATED)
async def set_app_settings_value(
    key: str,
    value: Annotated[Any, Body(embed=False)],
    session: AsyncSessionDepends,
    user: UserSuperadminAccessOnly,  # noqa: ARG001
) -> Any:
    _ensure_editable(key, value)
    try:
        saved = await helpers.set_setting_value(
            key,
            value,
            session=session,
            changed_by=_actor_id(user),
        )
        await session.commit()
        await helpers.invalidate_settings_cache()
        return _public_value(key, saved)
    except (SettingNotFoundError, SettingReadOnlyError, SettingValidationError) as exc:
        raise _map_settings_error(exc) from exc


@router.delete("/{key}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_app_settings_value(
    key: str,
    session: AsyncSessionDepends,
    user: UserSuperadminAccessOnly,
) -> None:
    _ensure_editable(key)
    try:
        await helpers.delete_setting_value(
            key,
            session=session,
            changed_by=_actor_id(user),
        )
        await session.commit()
        await helpers.invalidate_settings_cache()
    except SettingNotFoundError as exc:
        raise _map_settings_error(exc) from exc
