import re
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from math import isfinite
from typing import Any
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import Cell
from openpyxl.cell.read_only import ReadOnlyCell
from openpyxl.comments import Comment
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet._read_only import ReadOnlyWorksheet
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.worksheet import Worksheet

from ..domain import (
    ExcelParsedSheet,
    FieldKind,
    FieldSpec,
    FormExcelGateway,
    MasterFormExcelInvalidError,
    MasterFormLimitExceededError,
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


def _header_names(
    values: Sequence[Any], *, positions: Sequence[int] | None = None, folded: bool = False
) -> tuple[str, ...]:
    names = [str(value) if value is not None and str(value).strip() else None for value in values]
    key = str.casefold if folded else str
    reserved = {key(name) for name in names if name is not None}
    used: set[str] = set()
    next_suffix: dict[str, int] = {}
    headers = []
    for index, name in enumerate(names):
        if name is not None and key(name) not in used:
            header = name
        else:
            column = index if positions is None else positions[index]
            base = f"Column {get_column_letter(column + 1)}" if name is None else name
            header = base
            suffix = next_suffix.get(key(base), 2)
            while key(header) in used or key(header) in reserved:
                header = f"{base} ({suffix})"
                suffix += 1
            next_suffix[key(base)] = suffix
        used.add(key(header))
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
            # Workbook date cells cannot carry a zone. Keep instants as unambiguous ISO text.
            return value if field.is_instant else datetime.fromisoformat(value)
        case _:
            return value


# XLSX compression and sparse dimensions can hide a very large in-memory table.
_MAX_EXPANDED_BYTES = 256 * 1024 * 1024
_MAX_TABLE_CELLS = 2_000_000


def _inspect_value(cell: ReadOnlyCell) -> Any:
    value = cell.value
    if cell.data_type == "f":
        raise MasterFormExcelInvalidError(
            f"Paste formulas as values before uploading Excel (cell {cell.coordinate})"
        )
    if cell.data_type == "e" or (isinstance(value, float) and not isfinite(value)):
        raise MasterFormExcelInvalidError(f"Excel contains an error in cell {cell.coordinate}")
    if isinstance(value, int | float) and not isinstance(value, bool):
        # A zero mask commonly represents a code, e.g. the numeric value 42 as 00042.
        mask = cell.number_format.split(";", 1)[0]
        if re.fullmatch(r"0{2,}", mask) and int(value) == value:
            return str(int(value)).zfill(len(mask))
    if isinstance(value, time | timedelta):
        return str(value)
    return value


def _inspect_sheet(
    sheet: ReadOnlyWorksheet, names: tuple[str, ...], header_row: int | None, max_rows: int
) -> ExcelParsedSheet | None:
    # Ignore possibly stale dimensions and keep only populated cells. Formatting at
    # XFD1048576 must not allocate a full Excel grid or count as imported data.
    sheet.reset_dimensions()
    source_rows = []
    columns: set[int] = set()
    first = header_row or 0
    for index, cells in enumerate(sheet.iter_rows(min_row=first + 1), start=first):
        row = {i: _inspect_value(c) for i, c in enumerate(cells) if c.value is not None}
        if not row:
            if index == header_row:
                raise MasterFormExcelInvalidError("Excel header row is empty")
            continue
        if (
            header_row is None
            and len(source_rows) == 1
            and len(source_rows[0][1]) == 1
            and len(row) > 1
            and all(isinstance(value, str) for value in row.values())
        ):
            # A single title cell followed by a line of column labels.
            source_rows.clear()
            columns.clear()
        columns.update(row)
        source_rows.append((index, row))
        if len(source_rows) - 1 > max_rows:
            raise MasterFormLimitExceededError(
                f"Master form cannot contain more than {max_rows} rows"
            )
        if len(columns) * len(source_rows) > _MAX_TABLE_CELLS:
            raise MasterFormLimitExceededError("Selected Excel table is too large")

    if not source_rows:
        return None
    first, labels = source_rows.pop(0)
    positions = sorted(columns)
    headers = _header_names(
        [str(labels[i]).strip() if i in labels else None for i in positions],
        positions=positions,
        folded=True,
    )
    return ExcelParsedSheet(
        sheet_names=names,
        selected_sheet=sheet.title,
        header_row=first,
        headers=headers,
        raw_rows=tuple(
            {name: row.get(i) for name, i in zip(headers, positions, strict=True)}
            for _, row in source_rows
        ),
        source_row_indices=tuple(index - first - 1 for index, _ in source_rows),
    )


class OpenpyxlFormExcelGateway(FormExcelGateway):
    def inspect_workbook(
        self,
        content: bytes,
        *,
        sheet_name: str | None,
        header_row: int | None,
        max_rows: int,
    ) -> ExcelParsedSheet:
        if header_row is not None and not 0 <= header_row < _EXCEL_MAX_ROWS:
            raise MasterFormExcelInvalidError("Excel header row is out of range")
        try:
            with ZipFile(BytesIO(content)) as archive:
                if sum(item.file_size for item in archive.infolist()) > _MAX_EXPANDED_BYTES:
                    raise MasterFormLimitExceededError("Expanded Excel workbook is too large")
            workbook = load_workbook(BytesIO(content), read_only=True, keep_links=False)
            try:
                names = tuple(sheet.title for sheet in workbook.worksheets)
                if sheet_name is not None and sheet_name not in names:
                    raise MasterFormExcelInvalidError("Excel sheet was not found")
                first_error = None
                for sheet in workbook.worksheets:
                    if sheet_name is not None and sheet_name != sheet.title:
                        continue
                    if sheet_name is None and sheet.sheet_state != "visible":
                        continue
                    try:
                        parsed = _inspect_sheet(sheet, names, header_row, max_rows)
                    except (MasterFormExcelInvalidError, MasterFormLimitExceededError) as error:
                        if sheet_name is not None:
                            raise
                        # An unsuitable cover sheet must not prevent choosing another worksheet.
                        first_error = first_error or error
                        continue
                    if parsed is not None:
                        return parsed
                if first_error is not None:
                    raise first_error
                raise MasterFormExcelInvalidError("No Excel header row was found")
            finally:
                workbook.close()
        except (
            BadZipFile,
            InvalidFileException,
            ZlibError,
            EOFError,
            OSError,
            ValueError,
            LookupError,
            SyntaxError,
            TypeError,
            AttributeError,
            RuntimeError,
            OverflowError,
        ) as exc:
            raise MasterFormExcelInvalidError() from exc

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
                if field.is_instant:
                    details.append("ISO 8601 text with Z or ±HH:MM, whole seconds")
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
