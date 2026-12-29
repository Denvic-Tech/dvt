from dataclasses import replace
from datetime import UTC, datetime
from enum import Enum
from uuid import uuid4

from ...domain import (
    FieldKind,
    FieldSpec,
    FormPopulateMode,
    FormRowStorageGateway,
    FormSchemaSnapshot,
    FormStorageKind,
    FormUsageGateway,
    FormVersionStatus,
    MasterForm,
    MasterFormActor,
    MasterFormDetails,
    MasterFormDuplicateNameError,
    MasterFormInUseError,
    MasterFormRepository,
    MasterFormSummary,
    MasterFormVersion,
    MasterFormVersionRepository,
)
from ...domain.policies import validate_and_normalize_schema
from ..access import require_actor_org
from ..exceptions import MasterFormInvalidNameError
from ._shared import get_form, get_version, normalize_tag


class _Unset(Enum):
    VALUE = 0


def _normalize_name(name: str) -> str:
    name = name.strip()
    if not name:
        raise MasterFormInvalidNameError()
    return name


async def _assert_name_available(
    form_repo: MasterFormRepository,
    organization_id: str,
    name: str,
    *,
    form_id: str | None = None,
) -> None:
    existing = await form_repo.get_by_name(organization_id, name)
    if existing is not None and existing.id != form_id:
        raise MasterFormDuplicateNameError(name)


class ListMasterForms:
    def __init__(
        self,
        form_repo: MasterFormRepository,
        version_repo: MasterFormVersionRepository,
        row_storage: FormRowStorageGateway,
        usage_gateway: FormUsageGateway,
    ) -> None:
        self._forms = form_repo
        self._versions = version_repo
        self._rows = row_storage
        self._usage = usage_gateway

    async def execute(
        self,
        actor: MasterFormActor,
        organization_id: str | None = None,
        *,
        search: str | None = None,
        limit: int | None = None,
    ) -> list[MasterFormSummary]:
        org_id = require_actor_org(actor, organization_id)
        forms = await self._forms.list_for_organization(org_id, search=search, limit=limit)
        if not forms:
            return []

        form_ids = [form.id for form in forms]
        versions = await self._versions.list_current_for_forms(form_ids)
        row_counts = await self._rows.count_rows_for_forms(
            {
                form_id: active.version_number
                for form_id, (active, _) in versions.items()
                if active is not None
            }
        )
        project_counts = (
            await self._usage.count_reader_projects_for_forms(org_id, form_ids)
            if actor.can_view_projects
            else None
        )
        return [
            MasterFormSummary(
                form,
                *versions.get(form.id, (None, None)),
                row_counts.get(form.id, 0),
                project_counts.get(form.id, 0) if project_counts is not None else None,
            )
            for form in forms
        ]


class GetMasterForm:
    def __init__(
        self,
        form_repo: MasterFormRepository,
        version_repo: MasterFormVersionRepository,
        row_storage: FormRowStorageGateway,
        usage_gateway: FormUsageGateway,
    ) -> None:
        self._forms = form_repo
        self._versions = version_repo
        self._rows = row_storage
        self._usage = usage_gateway

    async def execute(self, actor: MasterFormActor, form_id: str) -> MasterFormDetails:
        form = await get_form(self._forms, actor, form_id)
        versions = await self._versions.list_current_for_forms([form.id])
        active, migrating = versions.get(form.id, (None, None))
        row_count = (
            0 if active is None else await self._rows.count_rows(form.id, active.version_number)
        )
        if not actor.can_view_projects:
            return MasterFormDetails(form, active, migrating, row_count, None, readers=None)

        readers = await self._usage.list_dependent_projects(form.organization_id, form.id)
        # Preserve the organization-wide total without revealing other users' private graphs.
        visible = tuple(
            item
            for item in readers
            if actor.has_global_access or actor.is_admin or item.owner_user_id == actor.user_id
        )
        return MasterFormDetails(
            form, active, migrating, row_count, len({item.project_id for item in readers}), visible
        )


class CreateMasterForm:
    def __init__(
        self, form_repo: MasterFormRepository, version_repo: MasterFormVersionRepository
    ) -> None:
        self._forms = form_repo
        self._versions = version_repo

    async def execute(
        self,
        actor: MasterFormActor,
        name: str,
        description: str | None = None,
        schema: FormSchemaSnapshot | None = None,
        version_tag: str | None = None,
        clone_from_form_id: str | None = None,
        clone_from_version_number: int | None = None,
        organization_id: str | None = None,
    ) -> MasterFormDetails:
        org_id = require_actor_org(actor, organization_id)
        name = _normalize_name(name)
        await _assert_name_available(self._forms, org_id, name)

        if schema is None and clone_from_form_id is not None:
            source = await get_form(self._forms, actor, clone_from_form_id)
            version = await get_version(self._versions, source, clone_from_version_number)
            original = version.schema_snapshot
            new_ids = {field.field_id: str(uuid4()) for field in original.fields}
            schema = FormSchemaSnapshot(
                fields=tuple(
                    replace(field, field_id=new_ids[field.field_id]) for field in original.fields
                ),
                unique_key_field_ids=tuple(
                    new_ids[field_id] for field_id in original.unique_key_field_ids
                ),
            )
        if schema is None:
            schema = FormSchemaSnapshot(
                fields=(FieldSpec(str(uuid4()), "Value", FieldKind.STRING),)
            )
        schema = validate_and_normalize_schema(schema)

        now = datetime.now(UTC)
        form = await self._forms.create(
            MasterForm(
                id=str(uuid4()),
                organization_id=org_id,
                created_by_user_id=actor.user_id,
                name=name,
                description=description,
                active_version_number=1,
                latest_version_number=1,
                populate_mode=FormPopulateMode.MANUAL,
                storage_kind=FormStorageKind.INTERNAL_DB,
                storage_connection_id=None,
                created_at=now,
                updated_at=now,
            )
        )
        version = await self._versions.create(
            MasterFormVersion(
                id=str(uuid4()),
                form_id=form.id,
                version_number=1,
                version_tag=normalize_tag(version_tag),
                status=FormVersionStatus.ACTIVE,
                based_on_version_number=None,
                schema_snapshot=schema,
                schema_rev=1,
                data_rev=1,
                created_by_user_id=actor.user_id,
                created_at=now,
                updated_at=now,
                published_at=now,
            )
        )
        return MasterFormDetails(
            form,
            version,
            None,
            0,
            reader_project_count=0 if actor.can_view_projects else None,
            readers=() if actor.can_view_projects else None,
        )


class UpdateMasterFormMeta:
    def __init__(self, form_repo: MasterFormRepository) -> None:
        self._forms = form_repo

    async def execute(
        self,
        actor: MasterFormActor,
        form_id: str,
        name: str | None = None,
        description: str | None | _Unset = _Unset.VALUE,
    ) -> MasterForm:
        form = await get_form(self._forms, actor, form_id, for_update=True)
        new_name = form.name if name is None else _normalize_name(name)
        if new_name != form.name:
            await _assert_name_available(
                self._forms, form.organization_id, new_name, form_id=form.id
            )

        new_description = form.description if isinstance(description, _Unset) else description
        if new_name == form.name and new_description == form.description:
            return form
        return await self._forms.update(
            replace(form, name=new_name, description=new_description, updated_at=datetime.now(UTC))
        )


class DeleteMasterForm:
    def __init__(self, form_repo: MasterFormRepository, usage_gateway: FormUsageGateway) -> None:
        self._forms = form_repo
        self._usage = usage_gateway

    async def execute(self, actor: MasterFormActor, form_id: str) -> None:
        form = await get_form(self._forms, actor, form_id, for_update=True)
        usages = await self._usage.list_dependent_projects(form.organization_id, form.id)
        if usages:
            raise MasterFormInUseError(form.id, usages if actor.can_view_projects else None)
        now = datetime.now(UTC)
        await self._forms.update(replace(form, deleted_at=now, updated_at=now))
