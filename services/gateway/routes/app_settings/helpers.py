from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel

from src.modules.app_settings.domain.exceptions import (
    SettingNotFoundError,
    SettingReadOnlyError,
    SettingValidationError,
)
from src.modules.app_settings.public import DVTAppSettings, constants

from .schemas import AppSettingsReadSchema, AppSettingsUpdateSchema


def _actor_id(user: Any) -> str | None:
    return getattr(user, "id", None)


def _map_settings_error(exc: Exception) -> HTTPException:
    if isinstance(exc, SettingNotFoundError):
        return HTTPException(status_code=404, detail="App setting key not found")
    if isinstance(exc, (SettingReadOnlyError, SettingValidationError)):
        return HTTPException(status_code=422, detail=str(exc))
    raise exc


SECRET_MASK = "**********"


def _public_value(key: str, value: Any) -> Any:
    definition = constants.APP_SETTINGS_REGISTRY.get_definition(key)
    if definition.secret:
        return SECRET_MASK if value is not None else None
    return _to_plain(value)


def _ensure_editable(key: str, value: Any = None) -> None:
    try:
        definition = constants.APP_SETTINGS_REGISTRY.get_definition(key)
    except SettingNotFoundError as exc:
        raise _map_settings_error(exc) from exc
    if not definition.runtime_editable:
        raise HTTPException(422, f"App setting is not editable at runtime: {key}")
    if definition.secret and value == SECRET_MASK:
        raise HTTPException(422, "Enter a new secret or omit the unchanged field")


def _settings_to_schema(settings: DVTAppSettings) -> AppSettingsReadSchema:
    data = _to_plain(settings.as_dict())
    for definition in constants.APP_SETTINGS_REGISTRY.all_definitions():
        if definition.secret:
            group = data[definition.namespace]
            if definition.group is not None:
                group = group[definition.group]
            group[definition.name] = _public_value(definition.key, group[definition.name])
    return AppSettingsReadSchema.model_validate(data)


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
            key = ".".join((*parts, name))
            if constants.APP_SETTINGS_REGISTRY.contains(key):
                _ensure_editable(key, value)
                yield key, value
            elif isinstance(value, dict):
                yield from iter_payload(value, (*parts, name))

    payload = request.model_dump(exclude_unset=True, mode="json")
    yield from iter_payload(payload)
