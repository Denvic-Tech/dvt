from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .types import FormPopulateMode, FormStorageKind, FormVersionStatus, SchemaChangeKind
from .value_objects import DependentProjectUsage, FormSchemaSnapshot, RowValidationIssue


@dataclass(slots=True)
class MasterForm:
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
    deleted_at: datetime | None = None


@dataclass(slots=True)
class MasterFormVersion:
    id: str
    form_id: str
    version_number: int
    version_tag: str | None
    status: FormVersionStatus
    based_on_version_number: int | None
    schema_snapshot: FormSchemaSnapshot
    schema_rev: int
    data_rev: int
    created_by_user_id: str
    created_at: datetime
    updated_at: datetime
    published_at: datetime | None = None


@dataclass(slots=True)
class MasterFormRow:
    row_id: str
    form_id: str
    sort_key: float
    row_rev: int
    valid_from_ver: int
    valid_to_ver: int | None
    is_deleted: bool
    values_by_field_id: dict[str, Any]
    updated_by_user_id: str | None
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class MasterFormSummary:
    form: MasterForm
    active_version: MasterFormVersion | None
    migrating_version: MasterFormVersion | None
    row_count: int
    reader_project_count: int | None


@dataclass(frozen=True, slots=True)
class MasterFormDetails:
    form: MasterForm
    active_version: MasterFormVersion | None
    migrating_version: MasterFormVersion | None
    row_count: int
    reader_project_count: int | None
    readers: tuple[DependentProjectUsage, ...] | None = ()


@dataclass(frozen=True, slots=True)
class SchemaPreview:
    version_number: int
    schema_rev: int
    data_rev: int
    row_count: int
    invalid_row_count: int
    duplicate_row_count: int
    issues: tuple[RowValidationIssue, ...]


@dataclass(frozen=True, slots=True)
class SchemaSaveOutcome:
    change_kind: SchemaChangeKind
    version: MasterFormVersion
    active_version_number: int | None
    valid_row_count: int
    invalid_row_count: int
    issues: tuple[RowValidationIssue, ...] = ()


@dataclass(frozen=True, slots=True)
class FormRowsSnapshot:
    form: MasterForm
    version: MasterFormVersion
    rows: tuple[MasterFormRow, ...]
    issues: tuple[RowValidationIssue, ...] = ()
