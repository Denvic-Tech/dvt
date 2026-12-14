import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import pairwise
from math import isfinite
from typing import Any

from ...domain import (
    ExcelImportMode,
    ExcelPreviewResult,
    FormExcelGateway,
    FormLimitsGateway,
    FormRowsSnapshot,
    FormRowStorageGateway,
    FormSchemaSnapshot,
    MasterFormActor,
    MasterFormExcelInvalidError,
    MasterFormLimitExceededError,
    MasterFormRepository,
    MasterFormRow,
    MasterFormRowValidationError,
    MasterFormSchemaInvalidError,
    MasterFormVersionRepository,
    StagedImportRow,
)
from ...domain.policies import SortKeyPolicy, validate_and_canonicalize_cell, validate_rows
from ._shared import (
    check_revision,
    get_editable_version,
    get_form,
    get_version,
    make_row,
    project_values,
    row_order,
    rows_snapshot,
    save_data_revision,
)


def _column_mapping(
    schema: FormSchemaSnapshot, headers: Sequence[str], explicit: Mapping[str, str] | None
) -> dict[str, str]:
    mapping = dict(explicit or {})
    fields = {field.field_id: field for field in schema.fields}
    if mapping.keys() - set(headers):
        raise MasterFormExcelInvalidError("Column mapping references an unknown Excel header")
    if set(mapping.values()) - fields.keys():
        raise MasterFormExcelInvalidError("Column mapping references an unknown form field")
    used = set(mapping.values())
    if len(mapping) != len(used):
        raise MasterFormExcelInvalidError("Several Excel columns are mapped to the same field")

    exact = {field.name: field.field_id for field in schema.fields}
    folded: defaultdict[str, list[str]] = defaultdict(list)
    for field in schema.fields:
        folded[field.name.strip().casefold()].append(field.field_id)
    for header in headers:
        field_id = exact.get(header)
        if header not in mapping and field_id is not None and field_id not in used:
            mapping[header] = field_id
            used.add(field_id)
    for header in headers:
        candidates = folded[header.strip().casefold()]
        if header not in mapping and len(candidates) == 1 and candidates[0] not in used:
            mapping[header] = candidates[0]
            used.add(candidates[0])
    return {header: mapping[header] for header in headers if header in mapping}


def _require_import_key(schema: FormSchemaSnapshot, mode: ExcelImportMode) -> None:
    if mode == ExcelImportMode.UPSERT_BY_KEY and not schema.unique_key_field_ids:
        raise MasterFormSchemaInvalidError(
            "Upsert mode requires at least one unique key field on the form"
        )


@dataclass(frozen=True, slots=True)
class _ImportPlan:
    retained: tuple[MasterFormRow, ...]
    matched: tuple[MasterFormRow | None, ...]

    def validation_input(
        self, incoming: Sequence[Mapping[str, Any]]
    ) -> list[tuple[str | None, Mapping[str, Any]]]:
        return [
            *((row.row_id, row.values_by_field_id) for row in self.retained),
            *(
                (row.row_id if row else None, values)
                for row, values in zip(self.matched, incoming, strict=True)
            ),
        ]


def _plan_import(
    schema: FormSchemaSnapshot,
    mode: ExcelImportMode,
    existing: Sequence[MasterFormRow],
    incoming: Sequence[Mapping[str, Any]],
) -> _ImportPlan:
    if mode == ExcelImportMode.REPLACE:
        return _ImportPlan((), (None,) * len(incoming))
    if mode == ExcelImportMode.APPEND:
        return _ImportPlan(tuple(existing), (None,) * len(incoming))

    fields = {field.field_id: field for field in schema.fields}
    key_fields = [fields[field_id] for field_id in schema.unique_key_field_ids]

    def canonical_key(values: Mapping[str, Any]) -> tuple[Any, ...] | None:
        parts = []
        for field in key_fields:
            value, issue = validate_and_canonicalize_cell(
                field, values.get(field.field_id), apply_default=True
            )
            if issue is not None:
                return None
            parts.append(value)
        return tuple(parts) if any(part is not None for part in parts) else None

    by_key: defaultdict[tuple[Any, ...], list[MasterFormRow]] = defaultdict(list)
    for row in existing:
        key = canonical_key(row.values_by_field_id)
        if key is not None:
            by_key[key].append(row)

    matched = []
    for values in incoming:
        candidates = by_key.get(canonical_key(values), [])
        matched.append(candidates[0] if len(candidates) == 1 else None)
    matched_ids = {row.row_id for row in matched if row is not None}
    return _ImportPlan(
        tuple(row for row in existing if row.row_id not in matched_ids), tuple(matched)
    )


def _check_import_limit(plan: _ImportPlan, max_rows: int) -> None:
    if len(plan.retained) + len(plan.matched) > max_rows:
        raise MasterFormLimitExceededError(f"Master form cannot contain more than {max_rows} rows")


class PreviewExcelImport:
    def __init__(
        self,
        form_repo: MasterFormRepository,
        version_repo: MasterFormVersionRepository,
        row_storage: FormRowStorageGateway,
        excel_gateway: FormExcelGateway,
        limits_gateway: FormLimitsGateway,
    ) -> None:
        self._forms = form_repo
        self._versions = version_repo
        self._rows = row_storage
        self._excel = excel_gateway
        self._limits = limits_gateway

    async def execute(
        self,
        actor: MasterFormActor,
        form_id: str,
        content: bytes,
        import_mode: ExcelImportMode,
        *,
        sheet_name: str | None = None,
        header_row: int = 0,
        column_mapping: dict[str, str] | None = None,
        target_version_number: int | None = None,
    ) -> ExcelPreviewResult:
        form = await get_form(self._forms, actor, form_id)
        version = await get_version(self._versions, form, target_version_number)
        schema = version.schema_snapshot
        _require_import_key(schema, import_mode)
        limits = await self._limits.get_limits()
        if len(content) > limits.max_excel_upload_mb * 1024 * 1024:
            raise MasterFormLimitExceededError(
                f"Excel upload cannot exceed {limits.max_excel_upload_mb} MB"
            )

        parsed = self._excel.parse_workbook(content, sheet_name=sheet_name, header_row=header_row)
        mapping = _column_mapping(schema, parsed.headers, column_mapping)
        incoming = [
            {field_id: raw[header] for header, field_id in mapping.items() if header in raw}
            for raw in parsed.raw_rows
        ]
        existing = []
        if import_mode != ExcelImportMode.REPLACE:
            existing = await self._rows.list_rows(form.id, version.version_number)
        plan = _plan_import(schema, import_mode, sorted(existing, key=row_order), incoming)
        _check_import_limit(plan, limits.max_rows_per_form)
        canonical, issues = validate_rows(
            schema, plan.validation_input(incoming), apply_defaults=True
        )
        offset = len(plan.retained)
        mapped_fields = set(mapping.values())
        return ExcelPreviewResult(
            sheet_names=parsed.sheet_names,
            selected_sheet=parsed.selected_sheet,
            headers=parsed.headers,
            column_mapping=mapping,
            unmapped_headers=tuple(header for header in parsed.headers if header not in mapping),
            missing_field_ids=tuple(
                field.field_id for field in schema.fields if field.field_id not in mapped_fields
            ),
            import_mode=import_mode,
            rows=tuple(
                StagedImportRow(index, matched.row_id if matched else None, raw, values)
                for index, (matched, raw, values) in enumerate(
                    zip(plan.matched, incoming, canonical[offset:], strict=True)
                )
            ),
            issues=tuple(
                replace(issue, row_index=issue.row_index - offset)
                if issue.row_index >= offset
                else issue
                for issue in issues
            ),
            expected_data_rev=version.data_rev,
        )


class CommitExcelImport:
    def __init__(
        self,
        form_repo: MasterFormRepository,
        version_repo: MasterFormVersionRepository,
        row_storage: FormRowStorageGateway,
        limits_gateway: FormLimitsGateway,
    ) -> None:
        self._forms = form_repo
        self._versions = version_repo
        self._rows = row_storage
        self._limits = limits_gateway

    async def execute(
        self,
        actor: MasterFormActor,
        form_id: str,
        import_mode: ExcelImportMode,
        rows: Sequence[Mapping[str, Any]],
        expected_data_rev: int | None = None,
        target_version_number: int | None = None,
    ) -> FormRowsSnapshot:
        form = await get_form(self._forms, actor, form_id, for_update=True)
        version = await get_editable_version(self._versions, form, target_version_number)
        check_revision(expected_data_rev, version.data_rev, subject="form data")
        schema = version.schema_snapshot
        _require_import_key(schema, import_mode)
        limits = await self._limits.get_limits()
        if import_mode == ExcelImportMode.UPSERT_BY_KEY:
            _, issues = validate_rows(schema, [(None, raw) for raw in rows], apply_defaults=True)
            if issues:
                raise MasterFormRowValidationError(issues)

        existing = []
        if import_mode != ExcelImportMode.REPLACE:
            existing = await self._rows.list_rows(form.id, version.version_number)
        plan = _plan_import(schema, import_mode, existing, rows)
        _check_import_limit(plan, limits.max_rows_per_form)
        canonical, issues = validate_rows(schema, plan.validation_input(rows), apply_defaults=True)
        if issues:
            raise MasterFormRowValidationError(issues)

        now = datetime.now(UTC)
        last_key = max((row.sort_key for row in existing), default=0.0)
        insert_count = sum(row is None for row in plan.matched)
        insert_keys = SortKeyPolicy.initial_keys(insert_count, start_after=last_key)
        rebalanced = {}
        if insert_keys and (
            not isfinite(insert_keys[-1])
            or any(left >= right for left, right in pairwise([last_key, *insert_keys]))
        ):
            rebalanced = {
                row.row_id: key
                for row, key in zip(
                    sorted(existing, key=row_order),
                    SortKeyPolicy.rebalance(len(existing)),
                    strict=True,
                )
            }
            insert_keys = SortKeyPolicy.initial_keys(
                insert_count, start_after=len(existing) * SortKeyPolicy.STEP
            )
        new_keys = iter(insert_keys)
        changes: list[tuple[MasterFormRow | None, dict[str, Any], float]] = [
            (row, row.values_by_field_id, rebalanced[row.row_id])
            for row in plan.retained
            if row.row_id in rebalanced and rebalanced[row.row_id] != row.sort_key
        ]
        changes.extend(
            (
                matched,
                values,
                next(new_keys)
                if matched is None
                else rebalanced.get(matched.row_id, matched.sort_key),
            )
            for matched, values in zip(plan.matched, canonical[len(plan.retained) :], strict=True)
        )
        upserts = [
            make_row(
                form,
                version,
                actor,
                now,
                sort_key=sort_key,
                values=values,
                row_id=None if matched is None else matched.row_id,
                row_rev=1 if matched is None else matched.row_rev + 1,
            )
            for matched, values, sort_key in changes
        ]
        if import_mode == ExcelImportMode.REPLACE:
            saved = await self._rows.replace_all_rows_for_version(
                form.id,
                version.version_number,
                rows=upserts,
                updated_by_user_id=actor.user_id,
                now=now,
            )
        else:
            previous_revs = {row.row_id: row.row_rev for row in existing}
            saved = await self._rows.save_version_mutations(
                form.id,
                version.version_number,
                upserts=upserts,
                deleted_row_ids=(),
                expected_row_revs={
                    row.row_id: previous_revs[row.row_id]
                    for row in upserts
                    if row.row_id in previous_revs
                },
                updated_by_user_id=actor.user_id,
                now=now,
            )

        form, version = await save_data_revision(self._forms, self._versions, form, version, now)
        return rows_snapshot(form, version, saved)


class ExportFormExcel:
    def __init__(
        self,
        form_repo: MasterFormRepository,
        version_repo: MasterFormVersionRepository,
        row_storage: FormRowStorageGateway,
        excel_gateway: FormExcelGateway,
    ) -> None:
        self._forms = form_repo
        self._versions = version_repo
        self._rows = row_storage
        self._excel = excel_gateway

    async def execute(
        self,
        actor: MasterFormActor,
        form_id: str,
        version_number: int | None = None,
        *,
        template_only: bool = False,
    ) -> tuple[str, bytes]:
        form = await get_form(self._forms, actor, form_id)
        version = await get_version(self._versions, form, version_number)
        rows: list[MasterFormRow] = []
        if not template_only:
            stored = await self._rows.list_rows(form.id, version.version_number)
            rows = [
                replace(
                    row,
                    values_by_field_id=project_values(
                        version.schema_snapshot, row.values_by_field_id
                    ),
                )
                for row in sorted(stored, key=row_order)
            ]
        stem = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", form.name).strip(" .") or "master-form"
        suffix = "-template" if template_only else ""
        filename = f"{stem}-v{version.version_number}{suffix}.xlsx"
        return filename, self._excel.export_workbook(
            form.name, version, rows, template_only=template_only
        )
