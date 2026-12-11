import re
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from typing import Any
from zipfile import BadZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import Cell
from openpyxl.comments import Comment
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.worksheet import Worksheet

from ..domain import (
    ExcelParsedSheet,
    FieldKind,
    FieldSpec,
    FormExcelGateway,
    MasterFormExcelInvalidError,
    MasterFormRow,
    MasterFormVersion,
)
from ..domain.policies import validate_and_canonicalize_cell

_INVALID_SHEET_CHARS = re.compile(r"[\\/*?:\[\]\x00-\x1f]")
_EXCEL_MAX_ROWS = 1_048_576


def _select_sheet(workbook: Workbook, sheet_name: str | None) -> Worksheet:
    if sheet_name in workbook.sheetnames:
        sheet = workbook[sheet_name]
    elif sheet_name is None or re.fullmatch(r"[0-9]+", sheet_name):
        index = 0 if sheet_name is None else int(sheet_name)
        if index >= len(workbook.sheetnames):
            raise MasterFormExcelInvalidError("Excel sheet index is out of range")
        sheet = workbook[workbook.sheetnames[index]]
    else:
        raise MasterFormExcelInvalidError(f"Excel sheet '{sheet_name}' was not found")
    if not isinstance(sheet, Worksheet):
        raise MasterFormExcelInvalidError("The selected Excel sheet has no cells")
    return sheet


def _header_names(values: Sequence[Any]) -> tuple[str, ...]:
    names = [str(value) if value is not None and str(value).strip() else None for value in values]
    reserved = set(names)
    used: set[str] = set()
    headers = []
    for index, name in enumerate(names, start=1):
        if name is not None and name not in used:
            header = name
        else:
            base = f"Column {get_column_letter(index)}" if name is None else name
            header = base
            suffix = 2
            while header in used or header in reserved:
                header = f"{base} ({suffix})"
                suffix += 1
        used.add(header)
        headers.append(header)
    return tuple(headers)


def _choice_validation(field: FieldSpec) -> DataValidation | None:
    options = field.type_params.get("options", ())
    if not options or any(re.search(r'[,"\r\n]', option) for option in options):
        return None
    inline_options = ",".join(options)
    if len(inline_options) > 255:
        return None
    return DataValidation(
        type="list",
        formula1=f'"{inline_options}"',
        allow_blank=field.nullable,
        showErrorMessage=True,
    )


def _write_cell(cell: Cell, value: Any) -> None:
    cell.value = value
    if isinstance(value, str):
        cell.data_type = "s"


def _excel_value(field: FieldSpec, raw: Any) -> Any:
    value, issue = validate_and_canonicalize_cell(field, raw)
    if issue is not None:
        # Export unresolved draft values as text so the spreadsheet can be used to repair them.
        return str(raw) if raw is not None else None
    if value is None:
        return None
    match field.kind:
        case FieldKind.DECIMAL:
            return Decimal(value)
        case FieldKind.DATE:
            return date.fromisoformat(value)
        case FieldKind.DATETIME:
            return datetime.fromisoformat(value)
        case _:
            return value


class OpenpyxlFormExcelGateway(FormExcelGateway):
    def parse_workbook(
        self,
        content: bytes,
        *,
        sheet_name: str | None = None,
        header_row: int = 0,
    ) -> ExcelParsedSheet:
        if not 0 <= header_row < _EXCEL_MAX_ROWS:
            raise MasterFormExcelInvalidError("Excel header row is out of range")
        try:
            workbook = load_workbook(
                BytesIO(content), data_only=True, read_only=False, keep_links=False
            )
            try:
                sheet = _select_sheet(workbook, sheet_name)
                if header_row >= sheet.max_row:
                    raise MasterFormExcelInvalidError("Excel header row is out of range")
                first_row = header_row + 1
                # Worksheet dimensions include styled empty cells. Find the data bounds
                # before iter_rows allocates cells for the entire rectangular range.
                populated = [
                    cell
                    for cell in sheet._cells.values()
                    if cell.row >= first_row and cell.value is not None
                ]
                if all(cell.row != first_row for cell in populated):
                    raise MasterFormExcelInvalidError("Excel header row is empty")
                cells = sheet.iter_rows(
                    min_row=first_row,
                    max_row=max(cell.row for cell in populated),
                    max_col=max(cell.column for cell in populated),
                    values_only=True,
                )
                headers = _header_names(next(cells))
                return ExcelParsedSheet(
                    sheet_names=tuple(workbook.sheetnames),
                    selected_sheet=sheet.title,
                    headers=headers,
                    raw_rows=tuple(dict(zip(headers, row, strict=True)) for row in cells),
                )
            finally:
                workbook.close()
        except (
            BadZipFile,
            InvalidFileException,
            OSError,
            ValueError,
            LookupError,
            SyntaxError,
            TypeError,
            AttributeError,
            RuntimeError,
        ) as exc:
            raise MasterFormExcelInvalidError() from exc

    def export_workbook(
        self,
        form_name: str,
        version: MasterFormVersion,
        rows: Sequence[MasterFormRow],
        *,
        template_only: bool = False,
    ) -> bytes:
        workbook = Workbook(iso_dates=True)
        try:
            sheet = workbook.active
            sheet.title = _INVALID_SHEET_CHARS.sub("_", form_name)[:31].strip(" '") or "Master Form"
            sheet.freeze_panes = "A2"
            fields = version.schema_snapshot.fields
            key_ids = set(version.schema_snapshot.unique_key_field_ids)
            data_end = min(_EXCEL_MAX_ROWS, max(500, (0 if template_only else len(rows)) + 100))
            for column, field in enumerate(fields, start=1):
                cell = sheet.cell(row=1, column=column)
                _write_cell(cell, field.name)
                cell.font = Font(bold=True)
                details = [field.kind.value, "Optional" if field.nullable else "Required"]
                if field.field_id in key_ids:
                    details.append("Unique key")
                if field.description:
                    details.append(field.description)
                cell.comment = Comment("\n".join(details), "DVT")
                if field.kind is FieldKind.CHOICE and (validation := _choice_validation(field)):
                    sheet.add_data_validation(validation)
                    letter = get_column_letter(column)
                    validation.add(f"{letter}2:{letter}{data_end}")

            if not template_only:
                for row_index, row in enumerate(rows, start=2):
                    for column, field in enumerate(fields, start=1):
                        raw = row.values_by_field_id.get(
                            field.field_id, field.default_value if field.has_default else None
                        )
                        _write_cell(
                            sheet.cell(row=row_index, column=column), _excel_value(field, raw)
                        )
            output = BytesIO()
            workbook.save(output)
            return output.getvalue()
        finally:
            workbook.close()
