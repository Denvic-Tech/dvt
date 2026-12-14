from asyncio import to_thread
from dataclasses import replace
from datetime import date
from hashlib import sha256
from typing import Any, BinaryIO
from uuid import NAMESPACE_URL, uuid5

from ...domain import (
    ExcelInferenceResult,
    ExcelParsedSheet,
    FieldKind,
    FieldSpec,
    FormExcelGateway,
    FormLimitsGateway,
    FormRowStorageGateway,
    FormSchemaSnapshot,
    MasterFormActor,
    MasterFormDetails,
    MasterFormExcelInvalidError,
    MasterFormLimitExceededError,
    MasterFormRowValidationError,
    MasterFormsLimits,
)
from ...domain.policies import SortKeyPolicy, validate_and_normalize_schema, validate_rows
from ...domain.policies.excel_inference import infer_field_kind
from ..access import require_actor_org
from ._shared import make_row
from .forms import CreateMasterForm


def _read_table(
    excel: FormExcelGateway,
    limits: MasterFormsLimits,
    file: BinaryIO,
    sheet_name: str | None,
    header_row: int | None,
) -> tuple[ExcelParsedSheet, dict[str, str]]:
    max_bytes = limits.max_excel_upload_mb * 1024 * 1024
    content = file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise MasterFormLimitExceededError(
            f"Excel upload cannot exceed {limits.max_excel_upload_mb} MB"
        )
    table = excel.inspect_workbook(
        content, sheet_name=sheet_name, header_row=header_row, max_rows=limits.max_rows_per_form
    )
    # Reproduce the source mapping after review without caching user files on the server.
    # Renaming/reordering columns is safe, while selecting a different file invalidates it.
    source = f"{sha256(content).hexdigest()}:{table.selected_sheet}:{table.header_row}"
    headers = {
        str(uuid5(NAMESPACE_URL, f"{source}:{i}")): name for i, name in enumerate(table.headers)
    }
    return table, headers


def _validate(
    table: ExcelParsedSheet,
    headers: dict[str, str],
    schema: FormSchemaSnapshot,
    *,
    sample: bool = False,
) -> list[dict[str, Any]]:
    if any(field.field_id not in headers for field in schema.fields):
        raise MasterFormExcelInvalidError(
            "Review columns again for the selected workbook and sheet"
        )
    incoming = []
    for row in table.raw_rows[:10] if sample else table.raw_rows:
        values = {}
        for field in schema.fields:
            value = row[headers[field.field_id]]
            if isinstance(value, date) and field.kind in (FieldKind.STRING, FieldKind.CHOICE):
                value = value.isoformat()
            values[field.field_id] = value
        incoming.append((None, values))
    rows, issues = validate_rows(schema, incoming, apply_defaults=True)
    if issues:
        raise MasterFormRowValidationError(
            [
                replace(issue, row_index=table.source_row_indices[issue.row_index])
                for issue in issues
            ]
        )
    return rows


class InferMasterFormExcel:
    def __init__(self, excel: FormExcelGateway, limits: FormLimitsGateway) -> None:
        self._excel = excel
        self._limits = limits

    async def execute(
        self,
        actor: MasterFormActor,
        file: BinaryIO,
        *,
        sheet_name: str | None = None,
        header_row: int | None = None,
        organization_id: str | None = None,
    ) -> ExcelInferenceResult:
        require_actor_org(actor, organization_id)
        table, headers = await to_thread(
            _read_table, self._excel, await self._limits.get_limits(), file, sheet_name, header_row
        )
        return await to_thread(_infer, table, headers)


def _infer(table: ExcelParsedSheet, headers: dict[str, str]) -> ExcelInferenceResult:
    schema = FormSchemaSnapshot(
        fields=tuple(
            FieldSpec(field_id, name, infer_field_kind(name, (row[name] for row in table.raw_rows)))
            for field_id, name in headers.items()
        )
    )
    return ExcelInferenceResult(
        table.sheet_names,
        table.selected_sheet,
        table.header_row,
        table.headers,
        schema,
        len(table.raw_rows),
        tuple(_validate(table, headers, schema, sample=True)),
    )


class CreateMasterFormFromExcel:
    def __init__(
        self,
        excel: FormExcelGateway,
        limits: FormLimitsGateway,
        create_form: CreateMasterForm,
        row_storage: FormRowStorageGateway,
    ) -> None:
        self._excel = excel
        self._limits = limits
        self._create = create_form
        self._rows = row_storage

    async def execute(
        self,
        actor: MasterFormActor,
        file: BinaryIO,
        *,
        sheet_name: str,
        header_row: int,
        name: str,
        schema: FormSchemaSnapshot,
        description: str | None = None,
        version_tag: str | None = None,
        organization_id: str | None = None,
    ) -> MasterFormDetails:
        require_actor_org(actor, organization_id)
        schema = validate_and_normalize_schema(schema)
        table, headers = await to_thread(
            _read_table, self._excel, await self._limits.get_limits(), file, sheet_name, header_row
        )
        values = await to_thread(_validate, table, headers, schema)
        details = await self._create.execute(
            actor,
            name,
            description=description,
            schema=schema,
            version_tag=version_tag,
            organization_id=organization_id,
        )
        if not values:
            return details
        version = details.active_version
        assert version is not None
        keys = SortKeyPolicy.initial_keys(len(values))
        rows = [
            make_row(details.form, version, actor, version.created_at, sort_key=key, values=row)
            for key, row in zip(keys, values, strict=True)
        ]
        await self._rows.replace_all_rows_for_version(
            details.form.id,
            version.version_number,
            rows=rows,
            updated_by_user_id=actor.user_id,
            now=version.created_at,
        )
        return replace(details, row_count=len(rows))
