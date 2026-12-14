from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel

from src.modules.app_settings.domain.exceptions import (
    SettingNotFoundError,
    SettingReadOnlyError,
    SettingValidationError,
)
from src.modules.app_settings.public import DVTAppSettings, constants, helpers as settings_helpers
from src.utils.user_roles import user_is_superadmin

from .schemas import AppSettingsReadSchema, AppSettingsUpdateSchema


def _actor_id(user: Any) -> str | None:
    return getattr(user, "id", None)


def _map_settings_error(exc: Exception) -> HTTPException:
    if isinstance(exc, SettingNotFoundError):
        return HTTPException(status_code=404, detail="App setting key not found")
    if isinstance(exc, (SettingReadOnlyError, SettingValidationError)):
        return HTTPException(status_code=422, detail=str(exc))
    raise exc


def _superadmin_only_error(keys: list[str]) -> HTTPException:
    return HTTPException(
        status_code=403,
        detail=f"Only a superadmin can change app setting(s): {', '.join(keys)}",
    )


def _ensure_user_can_change(key: str, user: Any) -> None:
    """Raise 404 for an unknown key and 403 for a superadmin-only key of a non-superadmin."""
    try:
        definition = constants.APP_SETTINGS_REGISTRY.get_definition(key)
    except SettingNotFoundError as exc:
        raise _map_settings_error(exc) from exc
    if definition.superadmin_only and not user_is_superadmin(user):
        raise _superadmin_only_error([key])


async def _filter_bulk_items_for_user(
    items: list[tuple[str, Any]],
    user: Any,
    session: Any,
) -> list[tuple[str, Any]]:
    """Drop unchanged superadmin-only items of a non-superadmin; refuse changed ones with 403.

    A value is unchanged when it equals the current effective value after the registry's
    validation and coercion. Nothing is written here, so a refused request writes nothing.
    """
    if user_is_superadmin(user):
        return items
    registry = constants.APP_SETTINGS_REGISTRY
    current: DVTAppSettings | None = None
    allowed: list[tuple[str, Any]] = []
    refused: list[str] = []
    for key, value in items:
        try:
            definition = registry.get_definition(key)
        except SettingNotFoundError as exc:
            raise _map_settings_error(exc) from exc
        if not definition.superadmin_only:
            allowed.append((key, value))
            continue
        if current is None:
            current = await settings_helpers.get_app_settings(session=session)
        try:
            unchanged = registry.validate_value(key, value) == current.get(key)
        except SettingValidationError:
            unchanged = False
        if not unchanged:
            refused.append(key)
    if refused:
        raise _superadmin_only_error(refused)
    return allowed


def _settings_to_schema(settings: DVTAppSettings) -> AppSettingsReadSchema:
    return AppSettingsReadSchema.model_validate(_to_plain(settings.as_dict()))


def _to_plain(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {key: _to_plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_to_plain(item) for item in value]
    return value


def _iter_update_items(request: AppSettingsUpdateSchema):
    def iter_payload(values: dict[str, Any], parts: tuple[str, ...] = ()):
        for name, value in values.items():
            if value is None:
                continue
            key = ".".join((*parts, name))
            if isinstance(value, dict) and not constants.APP_SETTINGS_REGISTRY.contains(key):
                yield from iter_payload(value, (*parts, name))
            else:
                yield key, value

    payload = request.model_dump(exclude_unset=True, mode="json")
    yield from iter_payload(payload)
