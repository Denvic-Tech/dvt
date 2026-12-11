from dataclasses import replace
from decimal import Decimal
from uuid import UUID

import pytest

from src.modules.master_forms.domain import (
    FieldKind,
    FieldSpec,
    FormSchemaSnapshot,
    MasterFormSchemaInvalidError,
    SchemaChangeKind,
)
from src.modules.master_forms.domain.policies import (
    classify_schema_change,
    validate_and_normalize_schema,
)


def test_normalizes_fields_defaults_and_unique_key_without_mutating_input():
    quantity = FieldSpec(
        " quantity ",
        " Количество ",
        FieldKind.DECIMAL,
        nullable=False,
        has_default=True,
        default_value=" 12,300 ",
        description="  Units  ",
        type_params={"scale": 2, "min_value": Decimal("-0.000"), "max_value": "1e2"},
    )
    location = FieldSpec(
        "location",
        "Location",
        FieldKind.CHOICE,
        description=" \u00a0",
        default_value={"ignored": True},
        type_params={"options": [" WH-01 ", "WH-02"]},
    )
    schema = FormSchemaSnapshot((quantity, location), ("location", "quantity", "location"))

    normalized = validate_and_normalize_schema(schema)

    assert normalized == FormSchemaSnapshot(
        (
            replace(
                quantity,
                field_id="quantity",
                name="Количество",
                description="Units",
                default_value="12.30",
                type_params={"scale": 2, "min_value": "0", "max_value": "100"},
            ),
            replace(
                location,
                description=None,
                default_value=None,
                type_params={"options": ["WH-01", "WH-02"]},
            ),
        ),
        ("location", "quantity"),
    )
    assert quantity.type_params["min_value"] == Decimal("-0.000")
    assert location.type_params["options"] == [" WH-01 ", "WH-02"]
    assert validate_and_normalize_schema(normalized) == normalized


def test_generates_distinct_ids_and_preserves_exact_field_names():
    schema = FormSchemaSnapshot(
        (
            FieldSpec("", "Code", FieldKind.STRING),
            FieldSpec(" ", "code", FieldKind.STRING),
            FieldSpec("unicode-1", "é", FieldKind.STRING),
            FieldSpec("unicode-2", "e\u0301", FieldKind.STRING),
        )
    )

    normalized = validate_and_normalize_schema(schema)

    first_id, second_id = (field.field_id for field in normalized.fields[:2])
    assert first_id != second_id
    assert UUID(first_id).version == UUID(second_id).version == 4
    assert [field.name for field in normalized.fields] == ["Code", "code", "é", "e\u0301"]


@pytest.mark.parametrize(
    "schema",
    [
        FormSchemaSnapshot(),
        FormSchemaSnapshot((FieldSpec("a", " \u00a0 ", FieldKind.STRING),)),
        FormSchemaSnapshot((FieldSpec("a", "A", FieldKind.FORM_REF),)),
        FormSchemaSnapshot((FieldSpec("a", "A", FieldKind.COMPUTED),)),
        FormSchemaSnapshot((FieldSpec("a", "A", FieldKind.STRING),), ("missing",)),
        FormSchemaSnapshot(
            (FieldSpec("a", "A", FieldKind.STRING), FieldSpec(" a ", "B", FieldKind.STRING))
        ),
        FormSchemaSnapshot(
            (FieldSpec("a", "A", FieldKind.STRING), FieldSpec("b", " A ", FieldKind.STRING))
        ),
    ],
)
def test_rejects_invalid_schema_structure(schema):
    with pytest.raises(MasterFormSchemaInvalidError):
        validate_and_normalize_schema(schema)


@pytest.mark.parametrize(
    ("kind", "params"),
    [
        (FieldKind.STRING, {"max_length": True}),
        (FieldKind.STRING, {"max_length": 0}),
        (FieldKind.STRING, {"max_length": -1}),
        (FieldKind.STRING, {"max_length": "3"}),
        (FieldKind.STRING, {"min_value": 1}),
        (FieldKind.INT, {"min_value": False}),
        (FieldKind.INT, {"max_value": 2.0}),
        (FieldKind.INT, {"min_value": 3, "max_value": 2}),
        (FieldKind.DECIMAL, {"scale": True}),
        (FieldKind.DECIMAL, {"scale": -1}),
        (FieldKind.DECIMAL, {"scale": 19}),
        (FieldKind.DECIMAL, {"min_value": False}),
        (FieldKind.DECIMAL, {"min_value": 0.5}),
        (FieldKind.DECIMAL, {"min_value": "NaN"}),
        (FieldKind.DECIMAL, {"max_value": Decimal("Infinity")}),
        (FieldKind.DECIMAL, {"max_value": "10,00", "min_value": "10.01"}),
        (FieldKind.CHOICE, {}),
        (FieldKind.CHOICE, {"options": []}),
        (FieldKind.CHOICE, {"options": ("A",)}),
        (FieldKind.CHOICE, {"options": [" "]}),
        (FieldKind.CHOICE, {"options": [1]}),
        (FieldKind.CHOICE, {"options": ["A", " A "]}),
        (FieldKind.BOOLEAN, {"options": []}),
        (FieldKind.DATE, {"max_length": 3}),
        (FieldKind.DATETIME, {"scale": None}),
    ],
)
def test_rejects_invalid_type_parameters(kind, params):
    field = FieldSpec("a", "A", kind, type_params=params)
    with pytest.raises(MasterFormSchemaInvalidError):
        validate_and_normalize_schema(FormSchemaSnapshot((field,)))


def test_accepts_explicit_null_parameters_and_nullable_default():
    field = FieldSpec(
        "a",
        "A",
        FieldKind.DECIMAL,
        has_default=True,
        type_params={"scale": None, "min_value": None, "max_value": 2},
    )
    snapshot = validate_and_normalize_schema(FormSchemaSnapshot((field,)))
    assert snapshot.fields == (
        replace(field, type_params={"scale": None, "min_value": None, "max_value": "2"}),
    )


@pytest.mark.parametrize("default", [None, " ", True, "11", "not a number"])
def test_rejects_defaults_that_fail_cell_validation(default):
    field = FieldSpec(
        "a",
        "A",
        FieldKind.INT,
        nullable=False,
        has_default=True,
        default_value=default,
        type_params={"max_value": 10},
    )
    with pytest.raises(MasterFormSchemaInvalidError, match="Invalid default"):
        validate_and_normalize_schema(FormSchemaSnapshot((field,)))


@pytest.mark.parametrize(
    ("changes", "classification"),
    [
        ({}, SchemaChangeKind.NONE),
        ({"field_id": "renumbered"}, SchemaChangeKind.NEW_VERSION),
        ({"name": "Renamed"}, SchemaChangeKind.NEW_VERSION),
        ({"kind": FieldKind.INT, "type_params": {}}, SchemaChangeKind.NEW_VERSION),
        ({"nullable": False}, SchemaChangeKind.NEW_VERSION),
        ({"type_params": {"scale": 1}}, SchemaChangeKind.NEW_VERSION),
        ({"type_params": {"scale": 4}}, SchemaChangeKind.IN_PLACE),
        ({"type_params": {"scale": None}}, SchemaChangeKind.IN_PLACE),
        ({"type_params": {"scale": 2, "min_value": "1"}}, SchemaChangeKind.IN_PLACE),
        ({"description": "Description"}, SchemaChangeKind.IN_PLACE),
        ({"has_default": True}, SchemaChangeKind.IN_PLACE),
        ({"has_default": True, "default_value": "1.00"}, SchemaChangeKind.IN_PLACE),
    ],
)
def test_classifies_field_changes(changes, classification):
    field = FieldSpec("a", "A", FieldKind.DECIMAL, type_params={"scale": 2})
    assert (
        classify_schema_change(
            FormSchemaSnapshot((field,)),
            FormSchemaSnapshot((replace(field, **changes),)),
        )
        == classification
    )


def test_classifies_added_or_removed_fields_and_scale_introduced_as_new_version():
    a = FieldSpec("a", "A", FieldKind.DECIMAL)
    b = FieldSpec("b", "B", FieldKind.STRING)
    one_field = FormSchemaSnapshot((a,))
    two_fields = FormSchemaSnapshot((a, b))
    constrained = FormSchemaSnapshot((replace(a, type_params={"scale": 0}),))

    assert classify_schema_change(one_field, two_fields) == SchemaChangeKind.NEW_VERSION
    assert classify_schema_change(two_fields, one_field) == SchemaChangeKind.NEW_VERSION
    assert classify_schema_change(one_field, constrained) == SchemaChangeKind.NEW_VERSION


def test_classifies_field_order_and_unique_key_order_as_in_place_changes():
    a = FieldSpec("a", "A", FieldKind.STRING)
    b = FieldSpec("b", "B", FieldKind.STRING)
    original = FormSchemaSnapshot((a, b), ("a", "b"))

    assert (
        classify_schema_change(original, replace(original, fields=(b, a)))
        == SchemaChangeKind.IN_PLACE
    )
    assert (
        classify_schema_change(original, replace(original, unique_key_field_ids=("b", "a")))
        == SchemaChangeKind.IN_PLACE
    )
