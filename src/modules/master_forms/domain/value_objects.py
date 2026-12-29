from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .types import ExcelImportMode, FieldKind


@dataclass(frozen=True, slots=True)
class MasterFormActor:
    user_id: str
    organization_id: str | None
    is_admin: bool = False
    has_global_access: bool = False
    can_view_projects: bool = False


@dataclass(frozen=True, slots=True)
class MasterFormsLimits:
    max_rows_per_form: int = 50_000
    max_excel_upload_mb: int = 10


@dataclass(frozen=True, slots=True)
class FieldSpec:
    field_id: str
    name: str
    kind: FieldKind
    nullable: bool = True
    has_default: bool = False
    default_value: Any = None
    description: str | None = None
    type_params: dict[str, Any] = field(default_factory=dict)

    @property
    def is_instant(self) -> bool:
        return (
            self.kind == FieldKind.DATETIME
            and self.type_params.get("time_semantics") == "instant_v1"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_id": self.field_id,
            "name": self.name,
            "kind": self.kind.value,
            "nullable": self.nullable,
            "has_default": self.has_default,
            "default_value": self.default_value,
            "description": self.description,
            "type_params": dict(self.type_params),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> FieldSpec:
        return cls(
            field_id=str(raw["field_id"]),
            name=str(raw["name"]),
            kind=FieldKind(str(raw["kind"])),
            nullable=bool(raw.get("nullable", True)),
            has_default=bool(raw.get("has_default", False)),
            default_value=raw.get("default_value"),
            description=raw.get("description"),
            type_params=dict(raw.get("type_params") or {}),
        )


@dataclass(frozen=True, slots=True)
class FormSchemaSnapshot:
    fields: tuple[FieldSpec, ...] = ()
    unique_key_field_ids: tuple[str, ...] = ()

    def field_by_id(self, field_id: str) -> FieldSpec | None:
        for item in self.fields:
            if item.field_id == field_id:
                return item
        return None

    def field_by_name(self, name: str) -> FieldSpec | None:
        for item in self.fields:
            if item.name == name:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "fields": [item.to_dict() for item in self.fields],
            "unique_key_field_ids": list(self.unique_key_field_ids),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> FormSchemaSnapshot:
        fields = tuple(FieldSpec.from_dict(item) for item in (raw.get("fields") or ()))
        unique_keys = tuple(str(fid) for fid in (raw.get("unique_key_field_ids") or ()))
        return cls(fields=fields, unique_key_field_ids=unique_keys)


@dataclass(frozen=True, slots=True)
class RowValidationIssue:
    row_id: str | None
    row_index: int
    field_id: str | None
    field_name: str | None
    raw_value: Any
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class RowUpsertInput:
    row_id: str | None
    values_by_field_id: dict[str, Any]
    expected_row_rev: int | None = None
    sort_key: float | None = None
    after_row_id: str | None = None
    before_row_id: str | None = None


@dataclass(frozen=True, slots=True)
class RowDeleteInput:
    row_id: str
    expected_row_rev: int | None = None


@dataclass(frozen=True, slots=True)
class RowReorderInput:
    row_id: str
    expected_row_rev: int | None = None
    after_row_id: str | None = None
    before_row_id: str | None = None
    sort_key: float | None = None


@dataclass(frozen=True, slots=True)
class RowBatchPatch:
    upserts: tuple[RowUpsertInput, ...] = ()
    deletes: tuple[RowDeleteInput, ...] = ()
    reorders: tuple[RowReorderInput, ...] = ()
    expected_data_rev: int | None = None


@dataclass(frozen=True, slots=True)
class DependentProjectUsage:
    project_id: str
    project_name: str
    node_ui_id: str
    node_display_name: str
    owner_user_id: str
    version_number: int | None = None
    dynamic_version: bool = False


@dataclass(frozen=True, slots=True)
class ExcelParsedSheet:
    sheet_names: tuple[str, ...]
    selected_sheet: str
    headers: tuple[str, ...]
    raw_rows: tuple[dict[str, Any], ...]
    header_row: int = 0
    source_row_indices: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class ExcelInferenceResult:
    sheet_names: tuple[str, ...]
    selected_sheet: str
    header_row: int
    headers: tuple[str, ...]
    schema_snapshot: FormSchemaSnapshot
    row_count: int
    sample_rows: tuple[dict[str, Any], ...]


@dataclass(frozen=True, slots=True)
class StagedImportRow:
    row_index: int
    matched_row_id: str | None
    raw_values_by_field_id: dict[str, Any]
    canonical_values_by_field_id: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ExcelPreviewResult:
    sheet_names: tuple[str, ...]
    selected_sheet: str
    headers: tuple[str, ...]
    column_mapping: dict[str, str]
    unmapped_headers: tuple[str, ...]
    missing_field_ids: tuple[str, ...]
    import_mode: ExcelImportMode
    rows: tuple[StagedImportRow, ...]
    issues: tuple[RowValidationIssue, ...]
    expected_data_rev: int
