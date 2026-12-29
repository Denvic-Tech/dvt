from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from ...domain import (
    FormLimitsGateway,
    FormRowsSnapshot,
    FormSchemaSnapshot,
    FormVersionStatus,
    MasterForm,
    MasterFormActor,
    MasterFormConcurrencyConflictError,
    MasterFormDraftStateError,
    MasterFormDuplicateTagError,
    MasterFormLimitExceededError,
    MasterFormNotFoundError,
    MasterFormRepository,
    MasterFormRow,
    MasterFormVersion,
    MasterFormVersionNotFoundError,
    MasterFormVersionRepository,
)
from ...domain.policies import validate_and_canonicalize_cell, validate_rows
from ..access import assert_can_access_form
from ..exceptions import MasterFormBusyError


async def get_form(
    form_repo: MasterFormRepository,
    actor: MasterFormActor,
    form_id: str,
    *,
    for_update: bool = False,
) -> MasterForm:
    form = await form_repo.get(form_id, for_update=for_update)
    if form is None or form.deleted_at is not None:
        raise MasterFormNotFoundError(form_id)
    assert_can_access_form(actor, form)
    if for_update:
        editor = await form_repo.active_editor(form.id, datetime.now(UTC))
        if editor and editor[0] != actor.user_id:
            raise MasterFormBusyError()
    return form


async def get_version(
    version_repo: MasterFormVersionRepository,
    form: MasterForm,
    version_number: int | None = None,
    *,
    for_update: bool = False,
) -> MasterFormVersion:
    number = form.active_version_number if version_number is None else version_number
    if number is None:
        raise MasterFormVersionNotFoundError(form.id)
    version = await version_repo.get(form.id, number, for_update=for_update)
    if version is None:
        raise MasterFormVersionNotFoundError(form.id, number)
    return version


async def get_editable_version(
    version_repo: MasterFormVersionRepository,
    form: MasterForm,
    target_version_number: int | None,
) -> MasterFormVersion:
    version = await get_version(version_repo, form, target_version_number, for_update=True)
    if version.status is FormVersionStatus.LOCKED:
        raise MasterFormDraftStateError("Rows in a locked version cannot be edited")
    if (
        version.status is FormVersionStatus.ACTIVE
        and await version_repo.get_migrating(form.id, for_update=True) is not None
    ):
        raise MasterFormDraftStateError(
            "Row edits on the active version are paused while a migrating draft is open"
        )
    return version


def normalize_tag(tag: str | None) -> str | None:
    return tag.strip() or None if tag is not None else None


async def assert_tag_available(
    version_repo: MasterFormVersionRepository,
    form_id: str,
    tag: str | None,
    *,
    version_number: int | None = None,
) -> None:
    if tag is not None:
        owner = await version_repo.get_by_tag(form_id, tag)
        if owner is not None and owner.version_number != version_number:
            raise MasterFormDuplicateTagError(tag)


def check_revision(expected_rev: int | None, actual_rev: int, *, subject: str) -> None:
    if expected_rev is not None and expected_rev != actual_rev:
        raise MasterFormConcurrencyConflictError(
            f"The {subject} was modified concurrently",
            expected_rev=expected_rev,
            actual_rev=actual_rev,
        )


async def check_row_limit(limits_gateway: FormLimitsGateway, count: int) -> None:
    limit = (await limits_gateway.get_limits()).max_rows_per_form
    if count > limit:
        raise MasterFormLimitExceededError(f"Master form cannot contain more than {limit} rows")


def make_row(
    form: MasterForm,
    version: MasterFormVersion,
    actor: MasterFormActor,
    now: datetime,
    *,
    sort_key: float,
    values: dict[str, Any],
    row_id: str | None = None,
    row_rev: int = 1,
) -> MasterFormRow:
    return MasterFormRow(
        row_id=row_id if row_id is not None else str(uuid4()),
        form_id=form.id,
        sort_key=sort_key,
        row_rev=row_rev,
        valid_from_ver=version.version_number,
        valid_to_ver=None,
        is_deleted=False,
        values_by_field_id=values,
        updated_by_user_id=actor.user_id,
        updated_at=now,
    )


def project_values(schema: FormSchemaSnapshot, values: Mapping[str, Any]) -> dict[str, Any]:
    # An instant field may inherit a blank value from an older version. Use the
    # same default as preview/publish for Excel export and in-place key checks.
    return {
        field.field_id: (
            validate_and_canonicalize_cell(field, values.get(field.field_id), apply_default=True)[0]
            if field.is_instant and field.has_default
            else values.get(field.field_id, field.default_value)
        )
        for field in schema.fields
        if field.field_id in values or field.has_default
    }


def row_order(row: MasterFormRow) -> tuple[float, str]:
    return row.sort_key, row.row_id


def rows_snapshot(
    form: MasterForm, version: MasterFormVersion, rows: Sequence[MasterFormRow]
) -> FormRowsSnapshot:
    schema = version.schema_snapshot
    migrating = version.status is FormVersionStatus.MIGRATING
    fields = {field.field_id: field for field in schema.fields}
    projected = []
    for row in sorted(rows, key=row_order):
        values = project_values(schema, row.values_by_field_id)
        if not migrating:
            # A newly published version can inherit values stored under earlier field types.
            values = {
                field_id: validate_and_canonicalize_cell(
                    fields[field_id], value, apply_default=True
                )[0]
                for field_id, value in values.items()
            }
        projected.append(replace(row, values_by_field_id=values))
    issues = ()
    if migrating:
        _, validation_issues = validate_rows(
            schema,
            [(row.row_id, row.values_by_field_id) for row in projected],
            apply_defaults=True,
        )
        issues = tuple(validation_issues)
    return FormRowsSnapshot(form, version, tuple(projected), issues)


async def save_data_revision(
    form_repo: MasterFormRepository,
    version_repo: MasterFormVersionRepository,
    form: MasterForm,
    version: MasterFormVersion,
    now: datetime,
) -> tuple[MasterForm, MasterFormVersion]:
    version = await version_repo.update(
        replace(version, data_rev=version.data_rev + 1, updated_at=now)
    )
    form = await form_repo.update(replace(form, updated_at=now))
    return form, version
