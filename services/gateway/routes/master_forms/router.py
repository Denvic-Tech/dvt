import json
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, File, Form, Query, Response, UploadFile, status
from pydantic import ValidationError

from src.db.fastapi.dependencies import AsyncSessionDepends
from src.modules.master_forms.domain import (
    ExcelImportMode,
    ExcelInferenceResult,
    ExcelPreviewResult,
    FormRowsSnapshot,
    MasterFormDetails,
    MasterFormExcelInvalidError,
    MasterFormSummary,
    MasterFormVersion,
    SchemaSaveOutcome,
)
from src.modules.master_forms.facade import actor_from_user, build_master_forms_use_cases
from src.modules.user.infra.fastapi.dependencies import UserAccessOnly

from .errors import MasterFormErrorSchema, MasterFormRequestValidationErrorSchema, MasterFormsRoute
from .schemas import (
    ExcelCommitRequest,
    ExcelInferenceResponse,
    ExcelPreviewResponse,
    FormRowsSnapshotResponse,
    MasterFormCreateRequest,
    MasterFormDetailsSchema,
    MasterFormEditorRequest,
    MasterFormSchemaPreviewResponse,
    MasterFormScratch,
    MasterFormSummarySchema,
    MasterFormUpdateMetaRequest,
    MasterFormVersionReadSchema,
    PublishFormDraftRequest,
    RestoreFormVersionRequest,
    RowBatchPatchRequest,
    SaveFormSchemaRequest,
    SchemaSaveOutcomeResponse,
    UpdateVersionTagRequest,
)

_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

router = APIRouter(
    prefix="/master-forms",
    tags=["Master Forms"],
    route_class=MasterFormsRoute,
    responses={
        403: {"model": MasterFormErrorSchema},
        422: {"model": MasterFormErrorSchema | MasterFormRequestValidationErrorSchema},
    },
)


@router.get("", response_model=list[MasterFormSummarySchema])
async def list_master_forms(
    user: UserAccessOnly,
    session: AsyncSessionDepends,
    search: str | None = None,
    organization_id: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[MasterFormSummary]:
    return await build_master_forms_use_cases(session).list_forms.execute(
        actor_from_user(user), organization_id=organization_id, search=search, limit=limit
    )


@router.post(
    "",
    response_model=MasterFormDetailsSchema,
    status_code=status.HTTP_201_CREATED,
    responses={404: {"model": MasterFormErrorSchema}, 409: {"model": MasterFormErrorSchema}},
)
async def create_master_form(
    payload: MasterFormCreateRequest, user: UserAccessOnly, session: AsyncSessionDepends
) -> MasterFormDetails:
    result = await build_master_forms_use_cases(session).create_form.execute(
        actor_from_user(user),
        name=payload.name,
        description=payload.description,
        schema=payload.schema_snapshot.to_domain() if payload.schema_snapshot is not None else None,
        version_tag=payload.version_tag,
        clone_from_form_id=payload.clone_from_form_id,
        clone_from_version_number=payload.clone_from_version_number,
        organization_id=payload.organization_id,
    )
    await session.commit()
    return result


@router.post(
    "/excel/infer",
    response_model=ExcelInferenceResponse,
    responses={413: {"model": MasterFormErrorSchema}},
)
async def infer_master_form_excel(
    user: UserAccessOnly,
    session: AsyncSessionDepends,
    file: Annotated[UploadFile, File()],
    sheet_name: Annotated[str | None, Form()] = None,
    header_row: Annotated[int | None, Form(ge=0)] = None,
    organization_id: Annotated[str | None, Form()] = None,
) -> ExcelInferenceResult:
    """Suggest a schema and sample rows. Omit the zero-based header row to detect it."""
    return await build_master_forms_use_cases(session).infer_excel.execute(
        actor_from_user(user),
        file.file,
        sheet_name=sheet_name,
        header_row=header_row,
        organization_id=organization_id,
    )


@router.post(
    "/excel/create",
    response_model=MasterFormDetailsSchema,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"model": MasterFormErrorSchema}, 413: {"model": MasterFormErrorSchema}},
)
async def create_master_form_from_excel(
    user: UserAccessOnly,
    session: AsyncSessionDepends,
    file: Annotated[UploadFile, File()],
    sheet_name: Annotated[str, Form()],
    header_row: Annotated[int, Form(ge=0)],
    payload_json: Annotated[str, Form()],
) -> MasterFormDetails:
    """Create a populated form using MasterFormCreateRequest JSON with reviewed field IDs."""
    try:
        payload = MasterFormCreateRequest.model_validate_json(payload_json)
    except ValidationError as exc:
        raise MasterFormExcelInvalidError("Invalid master form creation payload") from exc
    if payload.schema_snapshot is None or payload.clone_from_form_id is not None:
        raise MasterFormExcelInvalidError("A reviewed Excel schema is required")
    result = await build_master_forms_use_cases(session).create_from_excel.execute(
        actor_from_user(user),
        file.file,
        sheet_name=sheet_name,
        header_row=header_row,
        name=payload.name,
        schema=payload.schema_snapshot.to_domain(),
        description=payload.description,
        version_tag=payload.version_tag,
        organization_id=payload.organization_id,
    )
    await session.commit()
    return result


@router.get(
    "/{form_id}",
    response_model=MasterFormDetailsSchema,
    responses={404: {"model": MasterFormErrorSchema}},
)
async def get_master_form(
    form_id: str, user: UserAccessOnly, session: AsyncSessionDepends
) -> MasterFormDetails:
    return await build_master_forms_use_cases(session).get_form.execute(
        actor_from_user(user), form_id
    )


@router.patch(
    "/{form_id}",
    response_model=MasterFormDetailsSchema,
    responses={404: {"model": MasterFormErrorSchema}, 409: {"model": MasterFormErrorSchema}},
)
async def update_master_form_meta(
    form_id: str,
    payload: MasterFormUpdateMetaRequest,
    user: UserAccessOnly,
    session: AsyncSessionDepends,
) -> MasterFormDetails:
    use_cases = build_master_forms_use_cases(session)
    actor = actor_from_user(user)
    await use_cases.update_form_meta.execute(
        actor, form_id, **payload.model_dump(exclude_unset=True)
    )
    result = await use_cases.get_form.execute(actor, form_id)
    await session.commit()
    return result


@router.delete(
    "/{form_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"model": MasterFormErrorSchema}, 409: {"model": MasterFormErrorSchema}},
)
async def delete_master_form(
    form_id: str, user: UserAccessOnly, session: AsyncSessionDepends
) -> None:
    await build_master_forms_use_cases(session).delete_form.execute(actor_from_user(user), form_id)
    await session.commit()


@router.get(
    "/{form_id}/versions",
    response_model=list[MasterFormVersionReadSchema],
    responses={404: {"model": MasterFormErrorSchema}},
)
async def list_master_form_versions(
    form_id: str, user: UserAccessOnly, session: AsyncSessionDepends
) -> list[MasterFormVersion]:
    return await build_master_forms_use_cases(session).list_versions.execute(
        actor_from_user(user), form_id
    )


@router.post(
    "/{form_id}/schema/preview",
    response_model=MasterFormSchemaPreviewResponse,
    responses={404: {"model": MasterFormErrorSchema}, 409: {"model": MasterFormErrorSchema}},
)
async def preview_master_form_schema(
    form_id: str, payload: SaveFormSchemaRequest, user: UserAccessOnly, session: AsyncSessionDepends
):
    """Check candidate field semantics and composite keys without creating a version."""
    return await build_master_forms_use_cases(session).save_schema.preview(
        actor_from_user(user), form_id, payload.schema_snapshot.to_domain(),
        expected_schema_rev=payload.expected_schema_rev,
        expected_version=payload.expected_version,
    )


@router.post(
    "/{form_id}/schema",
    response_model=SchemaSaveOutcomeResponse,
    responses={404: {"model": MasterFormErrorSchema}, 409: {"model": MasterFormErrorSchema}},
)
async def save_master_form_schema(
    form_id: str, payload: SaveFormSchemaRequest, user: UserAccessOnly, session: AsyncSessionDepends
) -> SchemaSaveOutcome:
    result = await build_master_forms_use_cases(session).save_schema.execute(
        actor_from_user(user),
        form_id,
        schema=payload.schema_snapshot.to_domain(),
        version_tag=payload.version_tag,
        expected_schema_rev=payload.expected_schema_rev,
        expected_version=payload.expected_version,
        expected_data_rev=payload.expected_data_rev,
    )
    await session.commit()
    return result


@router.patch(
    "/{form_id}/versions/{version_number}/tag",
    response_model=MasterFormVersionReadSchema,
    responses={404: {"model": MasterFormErrorSchema}, 409: {"model": MasterFormErrorSchema}},
)
async def update_master_form_version_tag(
    form_id: str,
    version_number: int,
    payload: UpdateVersionTagRequest,
    user: UserAccessOnly,
    session: AsyncSessionDepends,
) -> MasterFormVersion:
    result = await build_master_forms_use_cases(session).update_version_tag.execute(
        actor_from_user(user), form_id, version_number, version_tag=payload.version_tag
    )
    await session.commit()
    return result


@router.post(
    "/{form_id}/versions/{version_number}/restore",
    response_model=SchemaSaveOutcomeResponse,
    responses={404: {"model": MasterFormErrorSchema}, 409: {"model": MasterFormErrorSchema}},
)
async def restore_master_form_version(
    form_id: str,
    version_number: int,
    payload: RestoreFormVersionRequest,
    user: UserAccessOnly,
    session: AsyncSessionDepends,
) -> SchemaSaveOutcome:
    result = await build_master_forms_use_cases(session).restore_version.execute(
        actor_from_user(user),
        form_id,
        source_version_number=version_number,
        mode=payload.mode,
        version_tag=payload.version_tag,
    )
    await session.commit()
    return result


@router.post(
    "/{form_id}/draft/publish",
    response_model=MasterFormVersionReadSchema,
    responses={404: {"model": MasterFormErrorSchema}, 409: {"model": MasterFormErrorSchema}},
)
async def publish_master_form_draft(
    form_id: str,
    payload: PublishFormDraftRequest,
    user: UserAccessOnly,
    session: AsyncSessionDepends,
) -> MasterFormVersion:
    result = await build_master_forms_use_cases(session).publish_draft.execute(
        actor_from_user(user),
        form_id,
        start_empty=payload.start_empty,
        version_tag=payload.version_tag,
    )
    await session.commit()
    return result


@router.delete(
    "/{form_id}/draft",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"model": MasterFormErrorSchema}, 409: {"model": MasterFormErrorSchema}},
)
async def discard_master_form_draft(
    form_id: str, user: UserAccessOnly, session: AsyncSessionDepends
) -> None:
    await build_master_forms_use_cases(session).discard_draft.execute(
        actor_from_user(user), form_id
    )
    await session.commit()


@router.get(
    "/{form_id}/rows",
    response_model=FormRowsSnapshotResponse,
    responses={404: {"model": MasterFormErrorSchema}},
)
async def get_master_form_rows(
    form_id: str,
    user: UserAccessOnly,
    session: AsyncSessionDepends,
    version_number: int | None = None,
    include_migrating: bool = False,
    limit: Annotated[
        int | None,
        Query(ge=1, le=100, description="First rows for preview. Omit for the full form."),
    ] = None,
) -> FormRowsSnapshot:
    return await build_master_forms_use_cases(session).get_rows.execute(
        actor_from_user(user),
        form_id,
        version_number=version_number,
        include_migrating=include_migrating,
        limit=limit,
    )


@router.patch(
    "/{form_id}/rows",
    response_model=FormRowsSnapshotResponse,
    responses={
        404: {"model": MasterFormErrorSchema},
        409: {"model": MasterFormErrorSchema},
        413: {"model": MasterFormErrorSchema},
    },
)
async def patch_master_form_rows(
    form_id: str, payload: RowBatchPatchRequest, user: UserAccessOnly, session: AsyncSessionDepends
) -> FormRowsSnapshot:
    result = await build_master_forms_use_cases(session).commit_row_batch.execute(
        actor_from_user(user),
        form_id,
        patch=payload.to_domain(),
        target_version_number=payload.target_version_number,
    )
    await session.commit()
    return result


def _parse_column_mapping(raw: str | None) -> dict[str, str] | None:
    if not raw:
        return None
    try:
        mapping = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MasterFormExcelInvalidError("column_mapping_json must be valid JSON") from exc
    if not isinstance(mapping, dict) or any(
        not isinstance(value, str) for value in mapping.values()
    ):
        raise MasterFormExcelInvalidError("column_mapping_json must map Excel headers to field IDs")
    return mapping


@router.post(
    "/{form_id}/excel/preview",
    response_model=ExcelPreviewResponse,
    responses={404: {"model": MasterFormErrorSchema}, 413: {"model": MasterFormErrorSchema}},
)
async def preview_master_form_excel(
    form_id: str,
    user: UserAccessOnly,
    session: AsyncSessionDepends,
    file: Annotated[UploadFile, File()],
    import_mode: Annotated[ExcelImportMode, Form()] = ExcelImportMode.REPLACE,
    sheet_name: Annotated[str | None, Form()] = None,
    header_row: Annotated[int, Form()] = 0,
    column_mapping_json: Annotated[str | None, Form()] = None,
    target_version_number: Annotated[int | None, Form()] = None,
) -> ExcelPreviewResult:
    column_mapping = _parse_column_mapping(column_mapping_json)
    return await build_master_forms_use_cases(session).preview_excel_import.execute(
        actor_from_user(user),
        form_id,
        content=await file.read(),
        import_mode=import_mode,
        sheet_name=sheet_name,
        header_row=header_row,
        column_mapping=column_mapping,
        target_version_number=target_version_number,
    )


@router.post(
    "/{form_id}/excel/commit",
    response_model=FormRowsSnapshotResponse,
    responses={
        404: {"model": MasterFormErrorSchema},
        409: {"model": MasterFormErrorSchema},
        413: {"model": MasterFormErrorSchema},
    },
)
async def commit_master_form_excel(
    form_id: str, payload: ExcelCommitRequest, user: UserAccessOnly, session: AsyncSessionDepends
) -> FormRowsSnapshot:
    result = await build_master_forms_use_cases(session).commit_excel_import.execute(
        actor_from_user(user),
        form_id,
        import_mode=payload.import_mode,
        rows=payload.rows,
        expected_data_rev=payload.expected_data_rev,
        target_version_number=payload.target_version_number,
    )
    await session.commit()
    return result


@router.get(
    "/{form_id}/excel/export",
    response_class=Response,
    responses={
        200: {
            "content": {_XLSX_MEDIA_TYPE: {"schema": {"type": "string", "format": "binary"}}},
            "headers": {"Content-Disposition": {"schema": {"type": "string"}}},
        },
        404: {"model": MasterFormErrorSchema},
    },
)
async def export_master_form_excel(
    form_id: str,
    user: UserAccessOnly,
    session: AsyncSessionDepends,
    version_number: int | None = None,
    template_only: bool = False,
) -> Response:
    filename, content = await build_master_forms_use_cases(session).export_excel.execute(
        actor_from_user(user), form_id, version_number=version_number, template_only=template_only
    )
    return Response(
        content=content,
        media_type=_XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}"},
    )


@router.post("/{form_id}/editor", responses={404: {"model": MasterFormErrorSchema}})
async def edit_master_form(
    form_id: str,
    payload: MasterFormEditorRequest,
    user: UserAccessOnly,
    session: AsyncSessionDepends,
) -> bool:
    acquired = await build_master_forms_use_cases(session).edit.execute(
        actor_from_user(user), form_id, payload.session_id, release=payload.release
    )
    await session.commit()
    return acquired


@router.get("/{form_id}/scratch", response_model=MasterFormScratch | None)
async def get_master_form_scratch(form_id: str, user: UserAccessOnly, session: AsyncSessionDepends):
    return await build_master_forms_use_cases(session).get_scratch.execute(
        actor_from_user(user), form_id
    )


@router.put(
    "/{form_id}/scratch", status_code=204, responses={409: {"model": MasterFormErrorSchema}}
)
async def save_master_form_scratch(
    form_id: str, payload: MasterFormScratch, user: UserAccessOnly, session: AsyncSessionDepends
) -> None:
    await build_master_forms_use_cases(session).save_scratch.execute(
        actor_from_user(user), form_id, payload.model_dump()
    )
    await session.commit()


@router.delete("/{form_id}/scratch", status_code=204)
async def discard_master_form_scratch(
    form_id: str, user: UserAccessOnly, session: AsyncSessionDepends
) -> None:
    await build_master_forms_use_cases(session).save_scratch.execute(
        actor_from_user(user), form_id, None
    )
    await session.commit()
