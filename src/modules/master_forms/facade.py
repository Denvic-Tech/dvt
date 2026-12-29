from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.utils.permissions import ModulePermission, has_permission
from src.utils.user_roles import user_has_admin_access, user_has_global_access

from .domain import MasterFormActor
from .flow import (
    CommitExcelImport,
    CommitRowBatch,
    CreateMasterForm,
    CreateMasterFormFromExcel,
    DeleteMasterForm,
    DiscardFormDraft,
    ExportFormExcel,
    GetFormRows,
    GetMasterForm,
    InferMasterFormExcel,
    ListFormVersions,
    ListMasterForms,
    PreviewExcelImport,
    PublishFormDraft,
    RestoreFormVersion,
    SaveFormSchema,
    UpdateMasterFormMeta,
    UpdateVersionTag,
)
from .flow.use_cases.workspace import EditMasterForm, GetMasterFormScratch, SaveMasterFormScratch
from .infra import (
    AppSettingsFormLimitsGateway,
    OpenpyxlFormExcelGateway,
    SQLFormRowStorageGateway,
    SQLFormUsageGateway,
    SQLMasterFormRepository,
    SQLMasterFormVersionRepository,
)


@dataclass(frozen=True, slots=True)
class MasterFormsUseCases:
    edit: EditMasterForm
    get_scratch: GetMasterFormScratch
    save_scratch: SaveMasterFormScratch
    list_forms: ListMasterForms
    get_form: GetMasterForm
    create_form: CreateMasterForm
    infer_excel: InferMasterFormExcel
    create_from_excel: CreateMasterFormFromExcel
    update_form_meta: UpdateMasterFormMeta
    delete_form: DeleteMasterForm
    list_versions: ListFormVersions
    update_version_tag: UpdateVersionTag
    save_schema: SaveFormSchema
    publish_draft: PublishFormDraft
    discard_draft: DiscardFormDraft
    restore_version: RestoreFormVersion
    get_rows: GetFormRows
    commit_row_batch: CommitRowBatch
    preview_excel_import: PreviewExcelImport
    commit_excel_import: CommitExcelImport
    export_excel: ExportFormExcel


def actor_from_user(user: Any) -> MasterFormActor:
    return MasterFormActor(
        user_id=str(user.id),
        organization_id=getattr(user, "organization_id", None),
        is_admin=user_has_admin_access(user),
        has_global_access=user_has_global_access(user),
        can_view_projects=has_permission(user, ModulePermission.PROJECTS),
    )


def build_master_forms_use_cases(session: AsyncSession) -> MasterFormsUseCases:
    """Use cases bound to `session`; callers commit after write operations."""
    forms = SQLMasterFormRepository(session)
    versions = SQLMasterFormVersionRepository(session)
    rows = SQLFormRowStorageGateway(session)
    usage = SQLFormUsageGateway(session)
    limits = AppSettingsFormLimitsGateway(session)
    excel = OpenpyxlFormExcelGateway()
    create_form = CreateMasterForm(forms, versions)

    return MasterFormsUseCases(
        edit=EditMasterForm(forms),
        get_scratch=GetMasterFormScratch(forms),
        save_scratch=SaveMasterFormScratch(forms, versions, limits),
        list_forms=ListMasterForms(forms, versions, rows, usage),
        get_form=GetMasterForm(forms, versions, rows, usage),
        create_form=create_form,
        infer_excel=InferMasterFormExcel(excel, limits),
        create_from_excel=CreateMasterFormFromExcel(excel, limits, create_form, rows),
        update_form_meta=UpdateMasterFormMeta(forms),
        delete_form=DeleteMasterForm(forms, usage),
        list_versions=ListFormVersions(forms, versions),
        update_version_tag=UpdateVersionTag(forms, versions),
        save_schema=SaveFormSchema(forms, versions, rows),
        publish_draft=PublishFormDraft(forms, versions, rows),
        discard_draft=DiscardFormDraft(forms, versions, rows),
        restore_version=RestoreFormVersion(forms, versions, rows),
        get_rows=GetFormRows(forms, versions, rows),
        commit_row_batch=CommitRowBatch(forms, versions, rows, limits),
        preview_excel_import=PreviewExcelImport(forms, versions, rows, excel, limits),
        commit_excel_import=CommitExcelImport(forms, versions, rows, limits),
        export_excel=ExportFormExcel(forms, versions, rows, excel),
    )
