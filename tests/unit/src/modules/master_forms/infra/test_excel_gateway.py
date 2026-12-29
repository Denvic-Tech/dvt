from datetime import UTC, date, datetime
from io import BytesIO

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from src.modules.master_forms.domain import (
    FieldKind,
    FieldSpec,
    FormSchemaSnapshot,
    FormVersionStatus,
    MasterFormExcelInvalidError,
    MasterFormLimitExceededError,
    MasterFormRow,
    MasterFormVersion,
)
from src.modules.master_forms.infra.excel_gateway import OpenpyxlFormExcelGateway


def _bytes(workbook):
    result = BytesIO()
    workbook.save(result)
    workbook.close()
    return result.getvalue()


def test_parse_selected_sheet_preserves_native_values_and_internal_empty_rows():
    workbook = Workbook(iso_dates=True)
    workbook.active.title = "First"
    workbook.active.append(("Unused",))
    sheet = workbook.create_sheet("Import")
    sheet.append(("Title",))
    sheet.append(("Text", "Int", "Bool", "Decimal", "Date", "Datetime", "Error"))
    timestamp = datetime(2026, 10, 1, 12, 30)
    sheet.append(("hello", 1, True, 1.25, date(2026, 10, 1), timestamp, "#VALUE!"))
    sheet.append((None,) * 7)
    sheet.append(("end",))
    sheet["XFD100000"].font = Font(bold=True)
    parsed = OpenpyxlFormExcelGateway().parse_workbook(
        _bytes(workbook), sheet_name="1", header_row=1
    )

    assert parsed.sheet_names == ("First", "Import")
    assert parsed.selected_sheet == "Import"
    assert parsed.headers == ("Text", "Int", "Bool", "Decimal", "Date", "Datetime", "Error")
    assert tuple(parsed.raw_rows[0].values()) == (
        "hello",
        1,
        True,
        1.25,
        date(2026, 10, 1),
        timestamp,
        "#VALUE!",
    )
    assert all(value is None for value in parsed.raw_rows[1].values())
    assert parsed.raw_rows[-1]["Text"] == "end"
    assert len(parsed.raw_rows) == 3


def test_parse_exact_sheet_name_before_index_and_keep_duplicate_column_values():
    workbook = Workbook()
    workbook.active.append(("Ignored",))
    sheet = workbook.create_sheet("0")
    sheet.append(("Name", "Name", None, "Name (2)"))
    sheet.append(("first", "second", "third", "fourth"))

    parsed = OpenpyxlFormExcelGateway().parse_workbook(_bytes(workbook), sheet_name="0")
    assert parsed.selected_sheet == "0"
    assert parsed.headers == ("Name", "Name (3)", "Column C", "Name (2)")
    assert tuple(parsed.raw_rows[0].values()) == ("first", "second", "third", "fourth")


def test_invalid_workbook_sheet_and_header_raise_domain_error():
    gateway = OpenpyxlFormExcelGateway()
    with pytest.raises(MasterFormExcelInvalidError):
        gateway.parse_workbook(b"invalid")
    workbook = Workbook()
    workbook.active.append(("Heading",))
    content = _bytes(workbook)
    for options in (
        {"sheet_name": "3"},
        {"sheet_name": "missing"},
        {"header_row": -1},
        {"header_row": 1},
    ):
        with pytest.raises(MasterFormExcelInvalidError):
            gateway.parse_workbook(content, **options)


def test_inspection_skips_unusable_cover_sheet_and_ignores_styled_empty_cells():
    book = Workbook()
    book.active.title = "Cover"
    book.active["A1"] = "=SUM(A2:A3)"
    sheet = book.create_sheet("Table")
    sheet.append(("Code",))
    sheet.append((42, None, 123))
    sheet["XFD100000"].font = Font(bold=True)
    content = _bytes(book)
    gateway = OpenpyxlFormExcelGateway()
    table = gateway.inspect_workbook(content, sheet_name=None, header_row=None, max_rows=1)
    assert table.selected_sheet == "Table"
    assert table.raw_rows == ({"Code": 42, "Column C": 123},)
    with pytest.raises(MasterFormExcelInvalidError, match="A1"):
        gateway.inspect_workbook(content, sheet_name="Cover", header_row=0, max_rows=1)


def test_inspection_enforces_row_limit_and_rejects_unreadable_sheets():
    book = Workbook()
    book.active.append(["A"])
    book.active.append([1])
    book.active.append([2])
    content = _bytes(book)
    gateway = OpenpyxlFormExcelGateway()
    with pytest.raises(MasterFormLimitExceededError):
        gateway.inspect_workbook(content, sheet_name=None, header_row=None, max_rows=1)
    for data, name, header in (
        (b"invalid", None, 0),
        (content, "unknown", None),
        (content, None, 5),
    ):
        with pytest.raises(MasterFormExcelInvalidError):
            gateway.inspect_workbook(data, sheet_name=name, header_row=header, max_rows=5)


def _version(fields):
    now = datetime.now(UTC)
    return MasterFormVersion(
        "version",
        "form",
        1,
        None,
        FormVersionStatus.ACTIVE,
        None,
        FormSchemaSnapshot(tuple(fields), ("int",)),
        1,
        1,
        "user",
        now,
        now,
        now,
    )


def test_export_writes_typed_cells_comments_lists_and_literal_text():
    fields = [
        FieldSpec("int", "Integer", FieldKind.INT, nullable=False, description="An identifier"),
        FieldSpec("decimal", "Decimal", FieldKind.DECIMAL),
        FieldSpec("bool", "Boolean", FieldKind.BOOLEAN),
        FieldSpec("date", "Date", FieldKind.DATE),
        FieldSpec("datetime", "Datetime", FieldKind.DATETIME),
        FieldSpec("text", "=Text", FieldKind.STRING),
        FieldSpec("choice", "Choice", FieldKind.CHOICE, type_params={"options": ["alpha", "beta"]}),
        FieldSpec(
            "default", "Default", FieldKind.STRING, has_default=True, default_value="fallback"
        ),
    ]
    version = _version(fields)
    row = MasterFormRow(
        "row",
        "form",
        1024,
        1,
        1,
        None,
        False,
        {
            "int": 42,
            "decimal": "1.25",
            "bool": False,
            "date": "2026-10-01",
            "datetime": "2026-10-01T12:30:00+02:00",
            "text": "=1+1",
            "choice": "alpha",
        },
        "user",
        version.updated_at,
    )
    gateway = OpenpyxlFormExcelGateway()
    name = "Orders:[archived]/long sheet title for the export"
    exported = gateway.export_workbook(name, version, [row])
    workbook = load_workbook(BytesIO(exported))
    sheet = workbook.active
    assert len(sheet.title) == 31
    assert all(character not in sheet.title for character in ":[]/")
    assert sheet["A1"].font.bold
    assert sheet["A1"].comment.text.splitlines() == [
        "INT",
        "Required",
        "Unique key",
        "An identifier",
    ]
    assert sheet["F1"].value == "=Text"
    assert sheet["F1"].data_type == sheet["F2"].data_type == "s"
    assert tuple(cell.value for cell in sheet[2]) == (
        42,
        1.25,
        False,
        date(2026, 10, 1),
        datetime(2026, 10, 1, 10, 30),
        "=1+1",
        "alpha",
        "fallback",
    )
    (validation,) = sheet.data_validations.dataValidation
    assert str(validation.sqref) == "G2:G500"
    assert validation.formula1 == '"alpha,beta"'
    workbook.close()

    template = gateway.parse_workbook(
        gateway.export_workbook(name, version, [row], template_only=True)
    )
    assert template.headers == tuple(field.name for field in fields)
    assert template.raw_rows == ()


def test_export_skips_options_that_excel_cannot_represent_inline():
    version = _version(
        [
            FieldSpec(
                "choice", "Long option", FieldKind.CHOICE, type_params={"options": ["x" * 256]}
            ),
            FieldSpec("comma", "Comma", FieldKind.CHOICE, type_params={"options": ["a,b"]}),
        ]
    )
    output = OpenpyxlFormExcelGateway().export_workbook("Form", version, [], template_only=True)
    workbook = load_workbook(BytesIO(output))
    assert not workbook.active.data_validations.dataValidation
    workbook.close()


def test_instant_exports_as_iso_text_and_roundtrips_without_excel_zone_loss():
    stamp = FieldSpec("t", "Timestamp", FieldKind.DATETIME, type_params={"time_semantics": "instant_v1"})
    version = _version([stamp])
    row = MasterFormRow(
        "row", "form", 1024, 1, 1, None, False,
        {"t": "2026-01-05T00:30:00+03:00"}, "user", version.updated_at,
    )
    gateway = OpenpyxlFormExcelGateway()
    workbook = gateway.export_workbook("Events", version, [row])
    assert gateway.parse_workbook(workbook).raw_rows == ({"Timestamp": "2026-01-04T21:30:00Z"},)
