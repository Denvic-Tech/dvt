import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any

from ..types import FieldKind
from ..value_objects import FieldSpec, FormSchemaSnapshot, RowValidationIssue

_TRUE_VALUES = frozenset({"true", "1", "yes", "y", "t", "да", "истина"})
_FALSE_VALUES = frozenset({"false", "0", "no", "n", "f", "нет", "ложь"})
_INT_TEXT = re.compile(r"[+-]?\d+")
_ISO_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:T00:00:00)?")
_ISO_DATETIME = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:Z|[+-]\d{2}:\d{2})?"
)

_INSTANT = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.0{1,6})?)?"
    r"(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)"
)

type _CellError = tuple[str, str]


def validate_and_canonicalize_cell(
    field: FieldSpec, raw_value: Any, *, apply_default: bool = False
) -> tuple[Any, tuple[str, str] | None]:
    value = raw_value
    if apply_default and field.has_default and _is_missing(field, value):
        value = field.default_value
    if _is_missing(field, value):
        if field.nullable:
            return None, None
        return raw_value, ("REQUIRED", f"Field '{field.name}' is required")
    if isinstance(value, str) and field.kind != FieldKind.STRING:
        value = value.strip()

    try:
        canonical, error = _canonicalize_nonempty(field, value)
    except (TypeError, ValueError, OverflowError, InvalidOperation):
        return raw_value, ("INVALID_TYPE", f"Field '{field.name}' expects {field.kind} values")
    return (canonical, None) if error is None else (raw_value, error)


def validate_rows(
    schema: FormSchemaSnapshot,
    rows: Sequence[tuple[str | None, Mapping[str, Any]]],
    *,
    apply_defaults: bool = False,
) -> tuple[list[dict[str, Any]], list[RowValidationIssue]]:
    validated: list[dict[str, Any]] = []
    issues: list[RowValidationIssue] = []
    key_ids = set(schema.unique_key_field_ids)
    first_occurrences: dict[tuple[Any, ...], int] = {}
    duplicates: set[int] = set()

    for row_index, (row_id, values) in enumerate(rows):
        canonical: dict[str, Any] = {}
        key_is_valid = True
        for field in schema.fields:
            raw_value = values.get(field.field_id)
            value, error = validate_and_canonicalize_cell(
                field, raw_value, apply_default=apply_defaults
            )
            canonical[field.field_id] = value
            if error is None:
                continue
            if field.field_id in key_ids:
                key_is_valid = False
            code, message = error
            issues.append(
                RowValidationIssue(
                    row_id=row_id,
                    row_index=row_index,
                    field_id=field.field_id,
                    field_name=field.name,
                    raw_value=raw_value,
                    code=code,
                    message=message,
                )
            )
        validated.append(canonical)

        if key_ids and key_is_valid:
            key = tuple(canonical[field_id] for field_id in schema.unique_key_field_ids)
            if any(part is not None for part in key):
                first_index = first_occurrences.setdefault(key, row_index)
                if first_index != row_index:
                    duplicates.update((first_index, row_index))

    if duplicates:
        key_field_id = schema.unique_key_field_ids[0]
        field = next(field for field in schema.fields if field.field_id == key_field_id)
        for row_index in sorted(duplicates):
            row_id, values = rows[row_index]
            issues.append(
                RowValidationIssue(
                    row_id=row_id,
                    row_index=row_index,
                    field_id=field.field_id,
                    field_name=field.name,
                    raw_value=values.get(field.field_id),
                    code="DUPLICATE_UNIQUE_KEY",
                    message="Unique key values are shared by multiple rows",
                )
            )

    return validated, issues


def _is_missing(field: FieldSpec, value: Any) -> bool:
    if isinstance(value, str):
        return not (value if field.kind == FieldKind.STRING else value.strip())
    return value is None


def _canonicalize_nonempty(field: FieldSpec, value: Any) -> tuple[Any, _CellError | None]:
    params = field.type_params
    match field.kind:
        case FieldKind.STRING:
            if not isinstance(value, (str, int, float, Decimal)):
                raise TypeError("Expected text or a number")
            value = str(value)
            max_length = params.get("max_length")
            if max_length is not None and len(value) > max_length:
                return None, (
                    "TOO_LONG",
                    f"Field '{field.name}' allows at most {max_length} characters",
                )
        case FieldKind.INT:
            value = _parse_int(value)
            if _is_out_of_range(value, params.get("min_value"), params.get("max_value")):
                return None, ("OUT_OF_RANGE", f"Field '{field.name}' is outside its allowed range")
        case FieldKind.DECIMAL:
            return _canonicalize_decimal(field, _parse_decimal(value))
        case FieldKind.BOOLEAN:
            value = _parse_boolean(value)
        case FieldKind.DATE:
            value = _canonicalize_date(value)
        case FieldKind.DATETIME:
            if field.is_instant:
                if isinstance(value, str) and _INSTANT.fullmatch(value):
                    value = datetime.fromisoformat(value)
                if not isinstance(value, datetime) or value.utcoffset() is None or value.microsecond:
                    return None, (
                        "INVALID_INSTANT",
                        f"Field '{field.name}' needs an ISO timestamp with Z or ±HH:MM at whole seconds",
                    )
                value = value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
            else:
                value = _canonicalize_datetime(value)
        case FieldKind.CHOICE:
            if not isinstance(value, (str, int, float, Decimal)):
                raise TypeError("Expected text")
            value = str(value).strip()
            options = params.get("options") or ()
            if value not in options:
                return None, (
                    "INVALID_CHOICE",
                    f"Field '{field.name}' must match an allowed option",
                )
        case _:
            raise ValueError("Unsupported field kind")
    return value, None


def _parse_int(value: Any) -> int:
    if isinstance(value, bool):
        raise TypeError("Expected an integer")
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, Decimal) and value.is_finite() and value == value.to_integral_value():
        return int(value)
    if isinstance(value, str) and _INT_TEXT.fullmatch(value):
        return int(value)
    raise ValueError("Expected an integer")


def _parse_decimal(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise TypeError("Expected a decimal")
    if isinstance(value, float):
        value = str(value)
    if isinstance(value, str):
        value = value.strip()
        if "." not in value:
            value = value.replace(",", ".")
    number = Decimal(value)
    if not number.is_finite():
        raise ValueError("Expected a finite decimal")
    return number


def _format_decimal(number: Decimal, scale: int | None = None) -> str:
    # Fixed-point formatting and padding preserve precision regardless of the decimal context.
    whole, _, fraction = format(number if number else Decimal(0), "f").partition(".")
    fraction = fraction.rstrip("0")
    if scale is not None:
        fraction = fraction.ljust(scale, "0")
    return f"{whole}.{fraction}" if fraction else whole


def _canonicalize_decimal(
    field: FieldSpec, number: Decimal
) -> tuple[str | None, _CellError | None]:
    scale = field.type_params.get("scale")
    if scale is not None:
        _, digits, exponent = number.as_tuple()
        excess_places = -exponent - scale
        if excess_places > 0 and any(digits[-excess_places:]):
            return None, (
                "SCALE_EXCEEDED",
                f"Field '{field.name}' allows at most {scale} decimal places",
            )

    minimum = field.type_params.get("min_value")
    maximum = field.type_params.get("max_value")
    if _is_out_of_range(
        number,
        Decimal(minimum) if minimum is not None else None,
        Decimal(maximum) if maximum is not None else None,
    ):
        return None, ("OUT_OF_RANGE", f"Field '{field.name}' is outside its allowed range")
    return _format_decimal(number, scale), None


def _is_out_of_range(
    value: int | Decimal, minimum: int | Decimal | None, maximum: int | Decimal | None
) -> bool:
    return (minimum is not None and value < minimum) or (maximum is not None and value > maximum)


def _parse_boolean(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.casefold()
        if lowered in _TRUE_VALUES:
            return True
        if lowered in _FALSE_VALUES:
            return False
    raise ValueError("Expected a boolean")


def _canonicalize_date(value: Any) -> str:
    if isinstance(value, datetime):
        if value.time() != time():
            raise ValueError("Expected a midnight datetime")
        value = value.date()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        raise TypeError("Expected a date")
    if match := _ISO_DATE.fullmatch(value):
        return date.fromisoformat(match[1]).isoformat()
    return datetime.strptime(value, "%d.%m.%Y").date().isoformat()


def _canonicalize_datetime(value: Any) -> str:
    """Represent aware inputs as UTC and naive inputs as given, at second precision."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, time())
    elif isinstance(value, str):
        if _ISO_DATETIME.fullmatch(value):
            parsed = datetime.fromisoformat(value)
        else:
            pattern = "%d.%m.%Y"
            if " " in value:
                pattern += " %H:%M"
                if value.count(":") == 2:
                    pattern += ":%S"
            parsed = datetime.strptime(value, pattern)
    else:
        raise TypeError("Expected a datetime")
    if parsed.utcoffset() is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed.isoformat(timespec="seconds")
