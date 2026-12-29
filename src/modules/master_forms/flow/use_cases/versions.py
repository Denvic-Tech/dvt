from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

from ...domain import (
    FormRowStorageGateway,
    FormSchemaSnapshot,
    FormVersionStatus,
    MasterForm,
    MasterFormActor,
    MasterFormDraftStateError,
    MasterFormRepository,
    MasterFormRow,
    MasterFormRowValidationError,
    MasterFormSchemaInvalidError,
    MasterFormVersion,
    MasterFormVersionRepository,
    RowValidationIssue,
    SchemaChangeKind,
    SchemaSaveOutcome,
    VersionRestoreMode,
)
from ...domain.entities import SchemaPreview
from ...domain.policies import classify_schema_change, validate_and_normalize_schema, validate_rows
from ._shared import (
    assert_tag_available,
    check_revision,
    get_form,
    get_version,
    make_row,
    normalize_tag,
    project_values,
)


async def _require_draft(
    version_repo: MasterFormVersionRepository, form_id: str
) -> MasterFormVersion:
    draft = await version_repo.get_migrating(form_id, for_update=True)
    if draft is None:
        raise MasterFormDraftStateError("No migrating draft exists")
    return draft


async def _create_successor(
    form_repo: MasterFormRepository,
    version_repo: MasterFormVersionRepository,
    row_storage: FormRowStorageGateway,
    form: MasterForm,
    active: MasterFormVersion,
    actor: MasterFormActor,
    schema: FormSchemaSnapshot,
    based_on: int,
    version_tag: str | None,
    rows: Sequence[MasterFormRow],
    *,
    restore_rows: bool = False,
) -> SchemaSaveOutcome:
    issues: list[RowValidationIssue] = []
    if not restore_rows:
        _, issues = validate_rows(
            schema, [(row.row_id, row.values_by_field_id) for row in rows], apply_defaults=True
        )
    now = datetime.now(UTC)
    version_number = form.latest_version_number + 1
    status = FormVersionStatus.MIGRATING if issues else FormVersionStatus.ACTIVE
    if not issues:
        await version_repo.update(replace(active, status=FormVersionStatus.LOCKED, updated_at=now))
    version = await version_repo.create(
        MasterFormVersion(
            id=str(uuid4()),
            form_id=form.id,
            version_number=version_number,
            version_tag=version_tag,
            status=status,
            based_on_version_number=based_on,
            schema_snapshot=schema,
            schema_rev=1,
            data_rev=1,
            created_by_user_id=actor.user_id,
            created_at=now,
            updated_at=now,
            published_at=None if issues else now,
        )
    )
    if restore_rows:
        await row_storage.replace_all_rows_for_version(
            form.id,
            version_number,
            rows=[
                make_row(
                    form,
                    version,
                    actor,
                    now,
                    values=dict(row.values_by_field_id),
                    sort_key=row.sort_key,
                    row_id=row.row_id,
                )
                for row in rows
            ],
            updated_by_user_id=actor.user_id,
            now=now,
        )
    active_version_number = active.version_number if issues else version_number
    await form_repo.update(
        replace(
            form,
            active_version_number=active_version_number,
            latest_version_number=version_number,
            updated_at=now,
        )
    )
    invalid_count = len({issue.row_id or issue.row_index for issue in issues})
    return SchemaSaveOutcome(
        SchemaChangeKind.NEW_VERSION,
        version,
        active_version_number,
        len(rows) - invalid_count,
        invalid_count,
        tuple(issues),
    )


class ListFormVersions:
    def __init__(
        self, form_repo: MasterFormRepository, version_repo: MasterFormVersionRepository
    ) -> None:
        self._forms = form_repo
        self._versions = version_repo

    async def execute(self, actor: MasterFormActor, form_id: str) -> list[MasterFormVersion]:
        form = await get_form(self._forms, actor, form_id)
        return await self._versions.list_for_form(form.id)


class UpdateVersionTag:
    def __init__(
        self, form_repo: MasterFormRepository, version_repo: MasterFormVersionRepository
    ) -> None:
        self._forms = form_repo
        self._versions = version_repo

    async def execute(
        self, actor: MasterFormActor, form_id: str, version_number: int, version_tag: str | None
    ) -> MasterFormVersion:
        form = await get_form(self._forms, actor, form_id, for_update=True)
        version = await get_version(self._versions, form, version_number, for_update=True)
        tag = normalize_tag(version_tag)
        if tag == version.version_tag:
            return version
        await assert_tag_available(self._versions, form.id, tag, version_number=version_number)
        return await self._versions.update(
            replace(version, version_tag=tag, updated_at=datetime.now(UTC))
        )


class SaveFormSchema:
    def __init__(
        self,
        form_repo: MasterFormRepository,
        version_repo: MasterFormVersionRepository,
        row_storage: FormRowStorageGateway,
    ) -> None:
        self._forms = form_repo
        self._versions = version_repo
        self._rows = row_storage

    async def preview(
        self,
        actor: MasterFormActor,
        form_id: str,
        schema: FormSchemaSnapshot,
        *,
        expected_schema_rev: int | None = None,
        expected_version: int | None = None,
    ) -> SchemaPreview:
        form = await get_form(self._forms, actor, form_id)
        active = await get_version(self._versions, form)
        check_revision(expected_version, active.version_number, subject="form version")
        check_revision(expected_schema_rev, active.schema_rev, subject="form schema")
        schema = validate_and_normalize_schema(schema)
        rows = await self._rows.list_rows(form.id, active.version_number)
        _, issues = validate_rows(
            schema, [(row.row_id, row.values_by_field_id) for row in rows], apply_defaults=True
        )
        # Report total affected rows, keeping the sample bounded on large imports.
        return SchemaPreview(
            version_number=active.version_number,
            schema_rev=active.schema_rev,
            data_rev=active.data_rev,
            row_count=len(rows),
            invalid_row_count=len({issue.row_index for issue in issues}),
            duplicate_row_count=sum(issue.code == "DUPLICATE_UNIQUE_KEY" for issue in issues),
            issues=tuple(issues[:20]),
        )

    async def execute(
        self,
        actor: MasterFormActor,
        form_id: str,
        schema: FormSchemaSnapshot,
        version_tag: str | None = None,
        expected_schema_rev: int | None = None,
        expected_version: int | None = None,
        expected_data_rev: int | None = None,
    ) -> SchemaSaveOutcome:
        form = await get_form(self._forms, actor, form_id, for_update=True)
        if await self._versions.get_migrating(form.id, for_update=True) is not None:
            raise MasterFormDraftStateError(
                "Finish or discard the current migrating draft before editing schema"
            )
        active = await get_version(self._versions, form, for_update=True)
        check_revision(expected_schema_rev, active.schema_rev, subject="form schema")
        schema = validate_and_normalize_schema(schema)
        previous_instants = {f.field_id for f in active.schema_snapshot.fields if f.is_instant}
        new_instants = {f.field_id for f in schema.fields if f.is_instant}
        if previous_instants != new_instants and None in (
            expected_schema_rev, expected_version, expected_data_rev
        ):
            raise MasterFormSchemaInvalidError(
                "Preview the schema and submit its version, schema and data revisions"
            )
        check_revision(expected_version, active.version_number, subject="form version")
        check_revision(expected_data_rev, active.data_rev, subject="form data")
        change_kind = classify_schema_change(active.schema_snapshot, schema)
        tag = normalize_tag(version_tag)
        await assert_tag_available(
            self._versions,
            form.id,
            tag,
            version_number=None
            if change_kind is SchemaChangeKind.NEW_VERSION
            else active.version_number,
        )
        rows = await self._rows.list_rows(form.id, active.version_number)

        if change_kind is SchemaChangeKind.NEW_VERSION:
            return await _create_successor(
                self._forms,
                self._versions,
                self._rows,
                form,
                active,
                actor,
                schema,
                active.version_number,
                tag,
                rows,
            )

        if version_tag is None:
            tag = active.version_tag
        if change_kind is SchemaChangeKind.IN_PLACE:
            _, issues = validate_rows(
                schema,
                [(row.row_id, project_values(schema, row.values_by_field_id)) for row in rows],
                apply_defaults=False,
            )
            if issues:
                raise MasterFormRowValidationError(
                    issues, "Existing rows violate updated validation/uniqueness constraints"
                )
            now = datetime.now(UTC)
            active = await self._versions.update(
                replace(
                    active,
                    schema_snapshot=schema,
                    schema_rev=active.schema_rev + 1,
                    version_tag=tag,
                    updated_at=now,
                )
            )
            await self._forms.update(replace(form, updated_at=now))
        elif tag != active.version_tag:
            active = await self._versions.update(
                replace(active, version_tag=tag, updated_at=datetime.now(UTC))
            )
        return SchemaSaveOutcome(change_kind, active, form.active_version_number, len(rows), 0)


class PublishFormDraft:
    def __init__(
        self,
        form_repo: MasterFormRepository,
        version_repo: MasterFormVersionRepository,
        row_storage: FormRowStorageGateway,
    ) -> None:
        self._forms = form_repo
        self._versions = version_repo
        self._rows = row_storage

    async def execute(
        self,
        actor: MasterFormActor,
        form_id: str,
        start_empty: bool = False,
        version_tag: str | None = None,
    ) -> MasterFormVersion:
        form = await get_form(self._forms, actor, form_id, for_update=True)
        draft = await _require_draft(self._versions, form.id)
        active = await get_version(self._versions, form, for_update=True)
        tag = draft.version_tag if version_tag is None else normalize_tag(version_tag)
        await assert_tag_available(
            self._versions, form.id, tag, version_number=draft.version_number
        )
        now = datetime.now(UTC)
        if start_empty:
            await self._rows.replace_all_rows_for_version(
                form.id, draft.version_number, rows=(), updated_by_user_id=actor.user_id, now=now
            )
        else:
            rows = await self._rows.list_rows(form.id, draft.version_number)
            _, issues = validate_rows(
                draft.schema_snapshot,
                [(row.row_id, row.values_by_field_id) for row in rows],
                apply_defaults=True,
            )
            if issues:
                raise MasterFormRowValidationError(issues)

        await self._versions.update(
            replace(active, status=FormVersionStatus.LOCKED, updated_at=now)
        )
        published = await self._versions.update(
            replace(
                draft,
                status=FormVersionStatus.ACTIVE,
                published_at=now,
                updated_at=now,
                data_rev=draft.data_rev + 1,
                version_tag=tag,
            )
        )
        await self._forms.update(
            replace(form, active_version_number=draft.version_number, updated_at=now)
        )
        return published


class DiscardFormDraft:
    def __init__(
        self,
        form_repo: MasterFormRepository,
        version_repo: MasterFormVersionRepository,
        row_storage: FormRowStorageGateway,
    ) -> None:
        self._forms = form_repo
        self._versions = version_repo
        self._rows = row_storage

    async def execute(self, actor: MasterFormActor, form_id: str) -> None:
        form = await get_form(self._forms, actor, form_id, for_update=True)
        draft = await _require_draft(self._versions, form.id)
        await self._rows.discard_draft_revisions(form.id, draft.version_number)
        await self._versions.delete(draft.id)
        latest = form.latest_version_number
        if draft.version_number == latest and form.active_version_number is not None:
            latest = form.active_version_number
        await self._forms.update(
            replace(form, latest_version_number=latest, updated_at=datetime.now(UTC))
        )


class RestoreFormVersion:
    def __init__(
        self,
        form_repo: MasterFormRepository,
        version_repo: MasterFormVersionRepository,
        row_storage: FormRowStorageGateway,
    ) -> None:
        self._forms = form_repo
        self._versions = version_repo
        self._rows = row_storage

    async def execute(
        self,
        actor: MasterFormActor,
        form_id: str,
        source_version_number: int,
        mode: VersionRestoreMode,
        version_tag: str | None = None,
    ) -> SchemaSaveOutcome:
        form = await get_form(self._forms, actor, form_id, for_update=True)
        if await self._versions.get_migrating(form.id, for_update=True) is not None:
            raise MasterFormDraftStateError(
                "Finish or discard the current migrating draft before restoring a version"
            )
        source = await get_version(self._versions, form, source_version_number)
        active = await get_version(self._versions, form, for_update=True)
        tag = normalize_tag(version_tag)
        await assert_tag_available(self._versions, form.id, tag)
        restore_rows = mode == VersionRestoreMode.RESTORE_VERSION_ROWS
        row_version = source.version_number if restore_rows else active.version_number
        rows = await self._rows.list_rows(form.id, row_version)
        return await _create_successor(
            self._forms,
            self._versions,
            self._rows,
            form,
            active,
            actor,
            source.schema_snapshot,
            source.version_number,
            tag,
            rows,
            restore_rows=restore_rows,
        )
