import re
from collections.abc import Iterable
from datetime import date, datetime, time
from typing import Any

from ..types import FieldKind
from ..value_objects import FieldSpec
from .validation import validate_and_canonicalize_cell

# Do not silently convert common identifiers to numbers even when every value is numeric.
_IDENTIFIER = re.compile(
    r"(?:^|[\W_])(id|sku|code|barcode|phone|zip|postcode|article|identifier|"
    r"код|ид|идентификатор|инн|кпп|огрн|снилс|бик|телефон|индекс|артикул|номер|штрихкод)"
    r"(?:$|[\W_])|№",
    re.IGNORECASE,
)
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:[.,][0-9]+)?")
_DATE = re.compile(r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{2}\.[0-9]{2}\.[0-9]{4})([T ].+)?")


def _value_kind(value: Any) -> FieldKind:
    if isinstance(value, bool):
        return FieldKind.BOOLEAN
    if isinstance(value, datetime) and value.time() != time():
        return FieldKind.DATETIME
    if isinstance(value, date):
        return FieldKind.DATE
    if isinstance(value, int | float):
        if abs(value) > 2**53 - 1:
            return FieldKind.STRING
        return FieldKind.INT if int(value) == value else FieldKind.DECIMAL
    return _text_kind(value) if isinstance(value, str) else FieldKind.STRING


def _text_kind(value: str) -> FieldKind:
    if value.casefold() in {"true", "false", "yes", "no", "да", "нет", "истина", "ложь"}:
        return FieldKind.BOOLEAN
    if len(value) <= 15 and _NUMBER.fullmatch(value):
        return FieldKind.DECIMAL if "." in value or "," in value else FieldKind.INT
    if match := _DATE.fullmatch(value):
        kind = FieldKind.DATETIME if match[1] else FieldKind.DATE
        _, error = validate_and_canonicalize_cell(FieldSpec("", "", kind), value)
        if not error:
            return kind
    return FieldKind.STRING


def infer_field_kind(name: str, values: Iterable[Any]) -> FieldKind:
    if _IDENTIFIER.search(name):
        return FieldKind.STRING
    kinds = {_value_kind(value) for value in values if value is not None and value != ""}
    if len(kinds) == 1:
        return kinds.pop()
    if kinds == {FieldKind.INT, FieldKind.DECIMAL}:
        return FieldKind.DECIMAL
    if kinds == {FieldKind.DATE, FieldKind.DATETIME}:
        return FieldKind.DATETIME
    return FieldKind.STRING
