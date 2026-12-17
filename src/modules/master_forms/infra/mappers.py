from copy import deepcopy
from datetime import UTC, datetime

from ..domain.entities import MasterForm, MasterFormRow, MasterFormVersion
from ..domain.types import FormPopulateMode, FormStorageKind, FormVersionStatus
from ..domain.value_objects import FormSchemaSnapshot
from .db_models import MasterFormRecord, MasterFormRowRevisionRecord, MasterFormVersionRecord


def as_utc(value: datetime) -> datetime:
    # SQLite reads timezone-aware columns back as naive timestamps.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def form_record_to_domain(record: MasterFormRecord) -> MasterForm:
    return MasterForm(
        id=record.id,
        organization_id=record.organization_id,
        created_by_user_id=record.created_by_user_id,
        name=record.name,
        description=record.description,
        active_version_number=record.active_version_number,
        latest_version_number=record.latest_version_number,
        populate_mode=FormPopulateMode(record.populate_mode),
        storage_kind=FormStorageKind(record.storage_kind),
        storage_connection_id=record.storage_connection_id,
        created_at=as_utc(record.created_at),
        updated_at=as_utc(record.updated_at),
        deleted_at=as_utc(record.deleted_at) if record.deleted_at is not None else None,
    )


def form_domain_to_record(
    form: MasterForm, record: MasterFormRecord | None = None
) -> MasterFormRecord:
    values = {
        "id": form.id,
        "organization_id": form.organization_id,
        "created_by_user_id": form.created_by_user_id,
        "name": form.name,
        "description": form.description,
        "active_version_number": form.active_version_number,
        "latest_version_number": form.latest_version_number,
        "populate_mode": form.populate_mode.value,
        "storage_kind": form.storage_kind.value,
        "storage_connection_id": form.storage_connection_id,
        "created_at": as_utc(form.created_at),
        "updated_at": as_utc(form.updated_at),
        "deleted_at": as_utc(form.deleted_at) if form.deleted_at is not None else None,
    }
    return MasterFormRecord(**values) if record is None else record.sqlmodel_update(values)


def version_record_to_domain(record: MasterFormVersionRecord) -> MasterFormVersion:
    return MasterFormVersion(
        id=record.id,
        form_id=record.form_id,
        version_number=record.version_number,
        version_tag=record.version_tag,
        status=FormVersionStatus(record.status),
        based_on_version_number=record.based_on_version_number,
        schema_snapshot=FormSchemaSnapshot.from_dict(deepcopy(record.schema_snapshot)),
        schema_rev=record.schema_rev,
        data_rev=record.data_rev,
        created_by_user_id=record.created_by_user_id,
        created_at=as_utc(record.created_at),
        updated_at=as_utc(record.updated_at),
        published_at=as_utc(record.published_at) if record.published_at is not None else None,
    )


def version_domain_to_record(
    version: MasterFormVersion, record: MasterFormVersionRecord | None = None
) -> MasterFormVersionRecord:
    values = {
        "id": version.id,
        "form_id": version.form_id,
        "version_number": version.version_number,
        "version_tag": version.version_tag,
        "status": version.status.value,
        "based_on_version_number": version.based_on_version_number,
        "schema_snapshot": deepcopy(version.schema_snapshot.to_dict()),
        "schema_rev": version.schema_rev,
        "data_rev": version.data_rev,
        "created_by_user_id": version.created_by_user_id,
        "created_at": as_utc(version.created_at),
        "updated_at": as_utc(version.updated_at),
        "published_at": as_utc(version.published_at) if version.published_at is not None else None,
    }
    return MasterFormVersionRecord(**values) if record is None else record.sqlmodel_update(values)


def row_record_to_domain(record: MasterFormRowRevisionRecord) -> MasterFormRow:
    return MasterFormRow(
        row_id=record.row_id,
        form_id=record.form_id,
        sort_key=record.sort_key,
        row_rev=record.row_rev,
        valid_from_ver=record.valid_from_ver,
        valid_to_ver=record.valid_to_ver,
        is_deleted=record.is_deleted,
        values_by_field_id=deepcopy(record.values_by_field_id),
        updated_by_user_id=record.updated_by_user_id,
        updated_at=as_utc(record.updated_at),
    )
