from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, localcontext

import pytest

from src.modules.master_forms.domain import (
    FieldKind,
    FieldSpec,
    FormSchemaSnapshot,
    RowValidationIssue,
)
from src.modules.master_forms.domain.policies import validate_and_canonicalize_cell, validate_rows


@pytest.mark.parametrize("raw_value", [None, ""])
def test_missing_string_uses_default_only_when_enabled(raw_value):
    field = FieldSpec(
        "a", "A", FieldKind.STRING, nullable=False, has_default=True, default_value=" keep spaces "
    )
    assert validate_and_canonicalize_cell(field, raw_value) == (
        raw_value,
        ("REQUIRED", "Field 'A' is required"),
    )
    assert validate_and_canonicalize_cell(field, raw_value, apply_default=True) == (
        " keep spaces ",
        None,
    )


def test_whitespace_only_is_missing_for_non_string_and_preserved_for_string():
    spaces = " \u00a0\t "
    string = FieldSpec("a", "A", FieldKind.STRING, nullable=False)
    integer = FieldSpec(
        "b", "B", FieldKind.INT, nullable=False, has_default=True, default_value="42"
    )

    assert validate_and_canonicalize_cell(string, spaces) == (spaces, None)
    assert validate_and_canonicalize_cell(integer, spaces)[1] == (
        "REQUIRED",
        "Field 'B' is required",
    )
    assert validate_and_canonicalize_cell(integer, spaces, apply_default=True) == (42, None)


@pytest.mark.parametrize("raw_value", [None, "", " "])
def test_nullable_empty_values_return_none(raw_value):
    nullable = FieldSpec("a", "A", FieldKind.INT, has_default=True, default_value=None)
    assert validate_and_canonicalize_cell(nullable, raw_value, apply_default=True) == (None, None)


@pytest.mark.parametrize(
    ("kind", "params", "raw_value", "expected"),
    [
        (FieldKind.STRING, {"max_length": 4}, " a  ", " a  "),
        (FieldKind.STRING, {}, 42.0, "42.0"),
        (FieldKind.STRING, {}, Decimal("1.20"), "1.20"),
        (FieldKind.INT, {"min_value": -7}, " -7 ", -7),
        (FieldKind.INT, {"max_value": 42}, 42.0, 42),
        (FieldKind.INT, {}, Decimal("42.00"), 42),
        (FieldKind.DECIMAL, {"scale": 2}, " \u00a012,300\u00a0 ", "12.30"),
        (FieldKind.DECIMAL, {"scale": 2}, 0.29, "0.29"),
        (FieldKind.DECIMAL, {"scale": 2}, "-0.0000", "0.00"),
        (FieldKind.DECIMAL, {"scale": 0}, Decimal("42.000"), "42"),
        (FieldKind.DECIMAL, {}, "1e2", "100"),
        (FieldKind.DECIMAL, {}, Decimal("123.4500"), "123.45"),
        (FieldKind.DECIMAL, {}, "-0e4", "0"),
        (FieldKind.DECIMAL, {"min_value": "1.2", "max_value": "1.2"}, "1.20", "1.2"),
        (FieldKind.CHOICE, {"options": ["WH-01", "01", "1"]}, " WH-01 ", "WH-01"),
        (FieldKind.CHOICE, {"options": ["1"]}, 1, "1"),
        (FieldKind.DATE, {}, datetime(2026, 12, 10), "2026-12-10"),
        (FieldKind.DATE, {}, date(2026, 12, 10), "2026-12-10"),
        (FieldKind.DATE, {}, "2026-12-10", "2026-12-10"),
        (FieldKind.DATE, {}, "10.12.2026", "2026-12-10"),
        (FieldKind.DATE, {}, "2026-12-10T00:00:00", "2026-12-10"),
        (FieldKind.DATETIME, {}, date(2026, 12, 10), "2026-12-10T00:00:00"),
        (FieldKind.DATETIME, {}, "10.12.2026", "2026-12-10T00:00:00"),
        (FieldKind.DATETIME, {}, "10.12.2026 01:02", "2026-12-10T01:02:00"),
        (FieldKind.DATETIME, {}, "10.12.2026 01:02:03", "2026-12-10T01:02:03"),
        (FieldKind.DATETIME, {}, "2026-12-10T01:02", "2026-12-10T01:02:00"),
        (FieldKind.DATETIME, {}, "2026-12-10 01:02:03", "2026-12-10T01:02:03"),
        (FieldKind.DATETIME, {}, "2026-12-10T01:02:03.9Z", "2026-12-10T01:02:03"),
        (FieldKind.DATETIME, {}, "2026-12-10T01:02+02:00", "2026-12-09T23:02:00"),
        (
            FieldKind.DATETIME,
            {},
            datetime(2026, 12, 10, 1, 2, 3, tzinfo=UTC),
            "2026-12-10T01:02:03",
        ),
    ],
)
def test_canonicalizes_nonempty_cells(kind, params, raw_value, expected):
    field = FieldSpec("a", "A", kind, type_params=params)
    value, error = validate_and_canonicalize_cell(field, raw_value)
    assert error is None
    assert value == expected
    assert type(value) is type(expected)


def test_datetime_converts_aware_values_to_utc_and_preserves_naive_clock_time():
    field = FieldSpec("a", "Timestamp", FieldKind.DATETIME)
    naive = datetime(2026, 12, 10, 1, 0, 30, 123456)
    aware = naive.replace(tzinfo=timezone(timedelta(hours=3)))
    assert validate_and_canonicalize_cell(field, naive) == ("2026-12-10T01:00:30", None)
    assert validate_and_canonicalize_cell(field, aware) == ("2026-12-09T22:00:30", None)


def test_decimal_keeps_all_digits_even_at_low_context_precision():
    field = FieldSpec("value", "Value", FieldKind.DECIMAL, type_params={"scale": 2})
    value = "123456789012345678901234567890.9500"
    with localcontext(prec=4):
        assert validate_and_canonicalize_cell(field, value) == (value[:-2], None)


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        *((value, True) for value in (True, 1, "TRUE", "1", "YES", "y", "t", " Да ", "Истина")),
        *((value, False) for value in (False, 0, "FALSE", "0", "nO", "n", "f", " Нет ", "Ложь")),
    ],
)
def test_boolean_aliases(raw_value, expected):
    field = FieldSpec("a", "A", FieldKind.BOOLEAN)
    value, error = validate_and_canonicalize_cell(field, raw_value)
    assert value is expected
    assert error is None


@pytest.mark.parametrize(
    ("kind", "params", "raw_value", "code"),
    [
        (FieldKind.STRING, {"max_length": 3}, "abcd", "TOO_LONG"),
        (FieldKind.STRING, {}, {"a": "b"}, "INVALID_TYPE"),
        (FieldKind.STRING, {}, ["a"], "INVALID_TYPE"),
        (FieldKind.INT, {}, True, "INVALID_TYPE"),
        (FieldKind.INT, {}, 42.1, "INVALID_TYPE"),
        (FieldKind.INT, {}, Decimal("42.1"), "INVALID_TYPE"),
        (FieldKind.INT, {}, float("inf"), "INVALID_TYPE"),
        (FieldKind.INT, {}, "42.0", "INVALID_TYPE"),
        (FieldKind.INT, {"min_value": -7}, "-8", "OUT_OF_RANGE"),
        (FieldKind.INT, {"max_value": 42}, 43, "OUT_OF_RANGE"),
        (FieldKind.DECIMAL, {}, False, "INVALID_TYPE"),
        (FieldKind.DECIMAL, {}, "NaN", "INVALID_TYPE"),
        (FieldKind.DECIMAL, {}, Decimal("sNaN"), "INVALID_TYPE"),
        (FieldKind.DECIMAL, {}, float("inf"), "INVALID_TYPE"),
        (FieldKind.DECIMAL, {}, "1,234.0", "INVALID_TYPE"),
        (FieldKind.DECIMAL, {"scale": 2}, "12.345", "SCALE_EXCEEDED"),
        (FieldKind.DECIMAL, {"scale": 2}, "12.30000001", "SCALE_EXCEEDED"),
        (FieldKind.DECIMAL, {"min_value": "-5"}, "-5.01", "OUT_OF_RANGE"),
        (FieldKind.DECIMAL, {"max_value": "4"}, "4.01", "OUT_OF_RANGE"),
        (FieldKind.BOOLEAN, {}, 2, "INVALID_TYPE"),
        (FieldKind.BOOLEAN, {}, "on", "INVALID_TYPE"),
        (FieldKind.CHOICE, {"options": ["WH-01"]}, " wh-01 ", "INVALID_CHOICE"),
        (FieldKind.DATE, {}, datetime(2026, 12, 10, 0, 0, 1), "INVALID_TYPE"),
        (FieldKind.DATE, {}, "2026-12-10T01:00:00", "INVALID_TYPE"),
        (FieldKind.DATE, {}, "31.02.2026", "INVALID_TYPE"),
        (FieldKind.DATETIME, {}, "2026-12-10T25:00", "INVALID_TYPE"),
    ],
)
def test_invalid_cells_keep_original_input(kind, params, raw_value, code):
    field = FieldSpec("a", "A", kind, type_params=params)
    value, error = validate_and_canonicalize_cell(field, raw_value)
    assert value is raw_value
    assert error is not None
    assert error[0] == code


def test_rows_apply_defaults_and_ignore_values_outside_the_schema():
    quantity = FieldSpec(
        "quantity", "Quantity", FieldKind.INT, nullable=False, has_default=True, default_value=2
    )
    note = FieldSpec("note", "Note", FieldKind.STRING)
    schema = FormSchemaSnapshot((quantity, note))
    rows = [("saved-1", {"unknown": True}), (None, {"quantity": "bad", "note": " untouched "})]

    values, issues = validate_rows(schema, rows, apply_defaults=True)

    assert values == [{"quantity": 2, "note": None}, {"quantity": "bad", "note": " untouched "}]
    assert issues == [
        RowValidationIssue(
            row_id=None,
            row_index=1,
            field_id="quantity",
            field_name="Quantity",
            raw_value="bad",
            code="INVALID_TYPE",
            message="Field 'Quantity' expects INT values",
        )
    ]
    assert [issue.code for issue in validate_rows(schema, rows)[1]] == ["REQUIRED", "INVALID_TYPE"]


def test_unique_keys_highlight_all_collisions_and_skip_invalid_or_all_missing_keys():
    location = FieldSpec(
        "location", "Location", FieldKind.CHOICE, type_params={"options": ["WH-01"]}
    )
    quantity = FieldSpec("quantity", "Quantity", FieldKind.INT)
    note = FieldSpec("note", "Note", FieldKind.STRING)
    schema = FormSchemaSnapshot((location, quantity, note), ("location", "quantity"))
    rows = [
        ("first", {"location": "WH-01", "quantity": "1", "note": []}),
        ("partial", {"location": "WH-01"}),
        ("second", {"location": " WH-01 ", "quantity": 1.0}),
        ("different", {"location": "WH-01", "quantity": 2}),
        (None, {"location": "WH-01", "quantity": Decimal("1.00")}),
        ("other-partial", {"location": "WH-01", "quantity": None}),
        ("empty", {}),
        ("other-empty", {"location": "", "quantity": " "}),
        ("invalid", {"location": "WH-01", "quantity": []}),
        ("other-invalid", {"location": "WH-01", "quantity": []}),
    ]

    values, issues = validate_rows(schema, rows)

    assert values[2] == {"location": "WH-01", "quantity": 1, "note": None}
    assert values[7] == {"location": None, "quantity": None, "note": None}
    assert values[8]["quantity"] is rows[8][1]["quantity"]
    duplicates = [issue for issue in issues if issue.code == "DUPLICATE_UNIQUE_KEY"]
    assert [(issue.row_index, issue.row_id) for issue in duplicates] == [
        (0, "first"),
        (1, "partial"),
        (2, "second"),
        (4, None),
        (5, "other-partial"),
    ]
    assert all(
        issue.field_id == "location" and issue.field_name == "Location" for issue in duplicates
    )
    assert duplicates[2].raw_value == " WH-01 "
    assert [issue.row_index for issue in issues if issue.code == "INVALID_TYPE"] == [0, 8, 9]


def test_explicit_instant_rejects_unknown_offset_and_preserves_legacy_behavior():
    instant = FieldSpec(
        "t", "When", FieldKind.DATETIME, has_default=True,
        default_value="2026-01-05T00:30:00+03:00", type_params={"time_semantics": "instant_v1"},
    )
    for invalid in ["2026-01-05", "2026-01-05T12:00:00", "2026-01-05T12:00:00+01:60",
                    "2026-01-05T12:00:00.123Z", datetime(2026, 1, 5)]:
        assert validate_and_canonicalize_cell(instant, invalid)[1][0] == "INVALID_INSTANT"
    assert validate_and_canonicalize_cell(instant, None, apply_default=True) == (
        "2026-01-04T21:30:00Z", None
    )
    legacy = FieldSpec("t", "When", FieldKind.DATETIME)
    assert validate_and_canonicalize_cell(legacy, instant.default_value) == ("2026-01-04T21:30:00", None)
