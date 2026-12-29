from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

from ..exceptions import MasterFormSchemaInvalidError
from ..types import V1_ACTIVE_FIELD_KINDS, FieldKind, SchemaChangeKind
from ..value_objects import FieldSpec, FormSchemaSnapshot
from .validation import _format_decimal, _parse_decimal, validate_and_canonicalize_cell

_ALLOWED_PARAMS = {
    FieldKind.STRING: {"max_length"},
    FieldKind.DATETIME: {"time_semantics"},
    FieldKind.INT: {"min_value", "max_value"},
    FieldKind.DECIMAL: {"scale", "min_value", "max_value"},
    FieldKind.CHOICE: {"options"},
}


def validate_and_normalize_schema(schema: FormSchemaSnapshot) -> FormSchemaSnapshot:
    if not schema.fields:
        raise MasterFormSchemaInvalidError("Schema must have at least one field")

    fields: dict[str, FieldSpec] = {}
    names: set[str] = set()
    for field in schema.fields:
        normalized = _normalize_field(field)
        if normalized.field_id in fields:
            raise MasterFormSchemaInvalidError(f"Duplicate field ID '{normalized.field_id}'")
        if normalized.name in names:
            raise MasterFormSchemaInvalidError(f"Duplicate field name '{normalized.name}'")
        fields[normalized.field_id] = normalized
        names.add(normalized.name)

    for field_id in schema.unique_key_field_ids:
        if not isinstance(field_id, str) or field_id not in fields:
            raise MasterFormSchemaInvalidError(f"Unknown unique key field ID '{field_id}'")

    return FormSchemaSnapshot(
        fields=tuple(fields.values()),
        unique_key_field_ids=tuple(dict.fromkeys(schema.unique_key_field_ids)),
    )


def classify_schema_change(
    old_schema: FormSchemaSnapshot, new_schema: FormSchemaSnapshot
) -> SchemaChangeKind:
    old_fields = {field.field_id: field for field in old_schema.fields}
    new_fields = {field.field_id: field for field in new_schema.fields}
    if old_fields.keys() != new_fields.keys():
        return SchemaChangeKind.NEW_VERSION

    for field_id, old_field in old_fields.items():
        new_field = new_fields[field_id]
        if (
            old_field.name != new_field.name
            or old_field.kind != new_field.kind
            or old_field.is_instant != new_field.is_instant
            or old_field.nullable != new_field.nullable
        ):
            return SchemaChangeKind.NEW_VERSION
        if old_field.kind == FieldKind.DECIMAL:
            old_scale = old_field.type_params.get("scale")
            new_scale = new_field.type_params.get("scale")
            if new_scale is not None and (old_scale is None or new_scale < old_scale):
                return SchemaChangeKind.NEW_VERSION

    return SchemaChangeKind.NONE if old_schema == new_schema else SchemaChangeKind.IN_PLACE


def _normalize_field(field: FieldSpec) -> FieldSpec:
    if not isinstance(field.field_id, str):
        raise MasterFormSchemaInvalidError("Field ID must be a string")
    if not isinstance(field.name, str) or not (name := field.name.strip()):
        raise MasterFormSchemaInvalidError("Field name must be a non-empty string")
    if field.description is not None and not isinstance(field.description, str):
        raise MasterFormSchemaInvalidError(f"Description for field '{name}' must be a string")
    try:
        kind = FieldKind(field.kind)
    except ValueError as exc:
        raise MasterFormSchemaInvalidError(f"Unsupported field kind for '{name}'") from exc
    if kind not in V1_ACTIVE_FIELD_KINDS:
        raise MasterFormSchemaInvalidError(f"Unsupported field kind '{kind}' for '{name}'")

    normalized = replace(
        field,
        field_id=field.field_id.strip() or str(uuid4()),
        name=name,
        kind=kind,
        description=(field.description or "").strip() or None,
        type_params=_normalize_type_params(kind, name, field.type_params),
        default_value=None,
    )
    if not normalized.has_default:
        return normalized

    default, error = validate_and_canonicalize_cell(normalized, field.default_value)
    if error is not None:
        raise MasterFormSchemaInvalidError(f"Invalid default for field '{name}': {error[1]}")
    return replace(normalized, default_value=default)


def _normalize_type_params(kind: FieldKind, name: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise MasterFormSchemaInvalidError(f"Type parameters for '{name}' must be a mapping")
    unknown = raw.keys() - _ALLOWED_PARAMS.get(kind, set())
    if unknown:
        keys = ", ".join(sorted(map(str, unknown)))
        raise MasterFormSchemaInvalidError(f"Unknown type parameters for '{name}': {keys}")

    params = dict(raw)
    if kind == FieldKind.DATETIME and params and params.get("time_semantics") != "instant_v1":
        raise MasterFormSchemaInvalidError(f"Unknown time semantics for '{name}'")
    if kind == FieldKind.STRING:
        max_length = _optional_int(params, "max_length", name)
        if max_length is not None and max_length < 1:
            raise MasterFormSchemaInvalidError(f"max_length for '{name}' must be at least 1")
    elif kind == FieldKind.INT:
        _check_bounds(
            _optional_int(params, "min_value", name),
            _optional_int(params, "max_value", name),
            name,
        )
    elif kind == FieldKind.DECIMAL:
        scale = _optional_int(params, "scale", name)
        if scale is not None and not 0 <= scale <= 18:
            raise MasterFormSchemaInvalidError(f"scale for '{name}' must be between 0 and 18")
        minimum = _decimal_bound(params.get("min_value"), "min_value", name)
        maximum = _decimal_bound(params.get("max_value"), "max_value", name)
        _check_bounds(minimum, maximum, name)
        if minimum is not None:
            params["min_value"] = _format_decimal(minimum)
        if maximum is not None:
            params["max_value"] = _format_decimal(maximum)
    elif kind == FieldKind.CHOICE:
        params["options"] = _normalize_options(params.get("options"), name)
    return params


def _optional_int(params: Mapping[str, Any], key: str, name: str) -> int | None:
    value = params.get(key)
    if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
        raise MasterFormSchemaInvalidError(f"{key} for '{name}' must be an integer or null")
    return value


def _decimal_bound(value: Any, key: str, name: str) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, (int, Decimal, str)):
        try:
            return _parse_decimal(value)
        except (TypeError, ValueError, InvalidOperation) as exc:
            raise MasterFormSchemaInvalidError(
                f"{key} for '{name}' must be a finite decimal"
            ) from exc
    raise MasterFormSchemaInvalidError(f"{key} for '{name}' must be a finite decimal")


def _check_bounds(minimum: int | Decimal | None, maximum: int | Decimal | None, name: str) -> None:
    if minimum is not None and maximum is not None and minimum > maximum:
        raise MasterFormSchemaInvalidError(f"min_value for '{name}' must not exceed max_value")


def _normalize_options(raw: Any, name: str) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise MasterFormSchemaInvalidError(f"Options for '{name}' must be a non-empty list")
    options: list[str] = []
    seen: set[str] = set()
    for value in raw:
        if not isinstance(value, str) or not (option := value.strip()):
            raise MasterFormSchemaInvalidError(f"Options for '{name}' must be non-empty strings")
        if option in seen:
            raise MasterFormSchemaInvalidError(f"Duplicate option '{option}' for '{name}'")
        options.append(option)
        seen.add(option)
    return options
