from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from src.modules.master_forms.domain import (
    ExcelImportMode,
    FieldKind,
    FieldSpec,
    FormPopulateMode,
    FormSchemaSnapshot,
    FormStorageKind,
    FormVersionStatus,
    RowBatchPatch,
    RowDeleteInput,
    RowReorderInput,
    RowUpsertInput,
    SchemaChangeKind,
    VersionRestoreMode,
)


class _FromDomain(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class MasterFormFieldSpecSchema(_FromDomain):
    field_id: str = ""
    name: str
    kind: FieldKind
    nullable: bool = True
    has_default: bool = False
    default_value: Any = None
    description: str | None = None
    type_params: dict[str, Any] = Field(default_factory=dict)


class MasterFormSchemaSnapshotSchema(_FromDomain):
    fields: list[MasterFormFieldSpecSchema]
    unique_key_field_ids: list[str] = Field(default_factory=list)

    def to_domain(self) -> FormSchemaSnapshot:
        return FormSchemaSnapshot(
            fields=tuple(FieldSpec(**field.model_dump()) for field in self.fields),
            unique_key_field_ids=tuple(self.unique_key_field_ids),
        )


class MasterFormVersionReadSchema(_FromDomain):
    id: str
    form_id: str
    version_number: int
    version_tag: str | None
    status: FormVersionStatus
    based_on_version_number: int | None
    schema_snapshot: MasterFormSchemaSnapshotSchema
    schema_rev: int
    data_rev: int
    created_by_user_id: str
    created_at: datetime
    updated_at: datetime
    published_at: datetime | None


class MasterFormReadSchema(_FromDomain):
    id: str
    organization_id: str
    created_by_user_id: str
    name: str
    description: str | None
    active_version_number: int | None
    latest_version_number: int
    populate_mode: FormPopulateMode
    storage_kind: FormStorageKind
    storage_connection_id: str | None
    created_at: datetime
    updated_at: datetime


class MasterFormSummarySchema(_FromDomain):
    form: MasterFormReadSchema
    active_version: MasterFormVersionReadSchema | None
    migrating_version: MasterFormVersionReadSchema | None
    row_count: int
    reader_project_count: int | None = Field(default=None, exclude_if=lambda count: count is None)


class MasterFormReaderSchema(_FromDomain):
    project_id: str
    project_name: str
    node_ui_id: str
    node_display_name: str
    version_number: int | None
    dynamic_version: bool


class MasterFormDetailsSchema(MasterFormSummarySchema):
    readers: list[MasterFormReaderSchema] | None = Field(
        default=None, exclude_if=lambda readers: readers is None
    )


class MasterFormCreateRequest(BaseModel):
    name: str
    description: str | None = None
    schema_snapshot: MasterFormSchemaSnapshotSchema | None = None
    version_tag: str | None = None
    clone_from_form_id: str | None = None
    clone_from_version_number: int | None = None
    organization_id: str | None = None


class MasterFormUpdateMetaRequest(BaseModel):
    name: str | None = None
    description: str | None = None


class SaveFormSchemaRequest(BaseModel):
    schema_snapshot: MasterFormSchemaSnapshotSchema
    version_tag: str | None = None
    expected_schema_rev: int | None = None
    expected_data_rev: int | None = None
    expected_version: int | None = None


class RowValidationIssueSchema(_FromDomain):
    row_id: str | None
    row_index: int
    field_id: str | None
    field_name: str | None
    raw_value: Any
    code: str
    message: str


class MasterFormSchemaPreviewResponse(_FromDomain):
    version_number: int
    schema_rev: int
    data_rev: int
    row_count: int
    invalid_row_count: int
    duplicate_row_count: int
    issues: list[RowValidationIssueSchema]


class SchemaSaveOutcomeResponse(_FromDomain):
    change_kind: SchemaChangeKind
    version: MasterFormVersionReadSchema
    active_version_number: int | None
    valid_row_count: int
    invalid_row_count: int
    issues: list[RowValidationIssueSchema]


class UpdateVersionTagRequest(BaseModel):
    version_tag: str | None = None


class PublishFormDraftRequest(BaseModel):
    start_empty: bool = False
    version_tag: str | None = None


class RestoreFormVersionRequest(BaseModel):
    mode: VersionRestoreMode
    version_tag: str | None = None


class MasterFormRowReadSchema(_FromDomain):
    row_id: str
    sort_key: float
    row_rev: int
    values_by_field_id: dict[str, Any]
    updated_by_user_id: str | None
    updated_at: datetime


class FormRowsSnapshotResponse(_FromDomain):
    form: MasterFormReadSchema
    version: MasterFormVersionReadSchema
    rows: list[MasterFormRowReadSchema]
    issues: list[RowValidationIssueSchema]


class RowUpsertSchema(BaseModel):
    row_id: str | None = None
    values_by_field_id: dict[str, Any]
    expected_row_rev: int | None = None
    sort_key: float | None = None
    after_row_id: str | None = None
    before_row_id: str | None = None


class RowDeleteSchema(BaseModel):
    row_id: str
    expected_row_rev: int | None = None


class RowReorderSchema(BaseModel):
    row_id: str
    expected_row_rev: int | None = None
    after_row_id: str | None = None
    before_row_id: str | None = None
    sort_key: float | None = None


class RowBatchPatchRequest(BaseModel):
    upserts: list[RowUpsertSchema] = Field(default_factory=list)
    deletes: list[RowDeleteSchema] = Field(default_factory=list)
    reorders: list[RowReorderSchema] = Field(default_factory=list)
    expected_data_rev: int | None = None
    target_version_number: int | None = None

    def to_domain(self) -> RowBatchPatch:
        return RowBatchPatch(
            upserts=tuple(RowUpsertInput(**item.model_dump()) for item in self.upserts),
            deletes=tuple(RowDeleteInput(**item.model_dump()) for item in self.deletes),
            reorders=tuple(RowReorderInput(**item.model_dump()) for item in self.reorders),
            expected_data_rev=self.expected_data_rev,
        )


class StagedImportRowSchema(_FromDomain):
    row_index: int
    matched_row_id: str | None
    raw_values_by_field_id: dict[str, Any]
    canonical_values_by_field_id: dict[str, Any]


class ExcelInferenceResponse(_FromDomain):
    sheet_names: list[str]
    selected_sheet: str
    header_row: int
    headers: list[str]
    schema_snapshot: MasterFormSchemaSnapshotSchema
    row_count: int
    sample_rows: list[dict[str, Any]]


class ExcelPreviewResponse(_FromDomain):
    sheet_names: list[str]
    selected_sheet: str
    headers: list[str]
    column_mapping: dict[str, str]
    unmapped_headers: list[str]
    missing_field_ids: list[str]
    import_mode: ExcelImportMode
    rows: list[StagedImportRowSchema]
    issues: list[RowValidationIssueSchema]
    expected_data_rev: int


class ExcelCommitRequest(BaseModel):
    import_mode: ExcelImportMode
    rows: list[dict[str, Any]]
    expected_data_rev: int | None = None
    target_version_number: int | None = None


class MasterFormEditorRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=64)
    release: bool = False


class ScratchRow(BaseModel):
    row_id: str
    sort_key: float = Field(allow_inf_nan=False)
    row_rev: int
    values_by_field_id: dict[str, str | int | float | bool | None]


class MasterFormScratch(BaseModel):
    version_id: str
    version_number: int
    schema_rev: int
    data_rev: int
    rows: list[ScratchRow]
