"""Superadmin API for agent skills: the status of the sources and the hand-imported bundle.

These routes work while the MCP facade is disabled; the status reports the switch.
"""

from typing import Annotated

from fastapi import APIRouter, File, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from services.gateway.background.agent_skills_fetch import fetch_state
from services.gateway.deps import ai_mcp as ai_mcp_deps

from src.db.fastapi.dependencies import AsyncSessionDepends
from src.logger import logger
from src.modules.agent_skills.domain import (
    IncompatibleSkillBundleError,
    InvalidSkillBundleError,
    SkillBundleRejectedError,
    SkillBundleTooLargeError,
    SkillsStatus,
    SourceContent,
)
from src.modules.agent_skills.facade import AgentSkillsUseCases, build_agent_skills_use_cases
from src.modules.agent_skills.infra import MAX_ARCHIVE_BYTES
from src.modules.app_settings.public.dvt_app_settings import AIMCPSettings
from src.modules.user.infra.fastapi.dependencies import UserSuperadminAccessOnly

import config

from .schemas import (
    AgentSkillActiveSchema,
    AgentSkillBundleArchiveSchema,
    AgentSkillBundleRejectedSchema,
    AgentSkillHeldSchema,
    AgentSkillsFetchCheckSchema,
    AgentSkillsFetchSchema,
    AgentSkillSourceSchema,
    AgentSkillsStatusSchema,
)

router = APIRouter(prefix="/agent-skills", tags=["Agent Skills"])

_UPLOAD_CHUNK_SIZE = 256 * 1024


def _use_cases(session: AsyncSession) -> AgentSkillsUseCases:
    return build_agent_skills_use_cases(session)


async def _read_upload(file: UploadFile) -> bytes:
    """Read the upload in memory; the proxy sets no body limit, so the cap is enforced here."""
    chunks: list[bytes] = []
    total = 0
    while chunk := await file.read(_UPLOAD_CHUNK_SIZE):
        total += len(chunk)
        if total > MAX_ARCHIVE_BYTES:
            raise SkillBundleTooLargeError(
                f"The uploaded skill bundle exceeds the limit of {MAX_ARCHIVE_BYTES} bytes."
            )
        chunks.append(chunk)
    if total == 0:
        raise InvalidSkillBundleError("The uploaded skill bundle is empty.")
    return b"".join(chunks)


def _rejection(exc: SkillBundleRejectedError) -> JSONResponse:
    # Answered here rather than by the global handler: that one runs in the server-error
    # middleware, which logs a traceback for every refused upload, and it would read the
    # message from a class attribute.
    content = AgentSkillBundleRejectedSchema(
        name=exc.name,
        code=exc.code,
        description=exc.description,
        category=exc.category,
        type=exc.type,
        exc_data=str(exc),
    )
    return JSONResponse(status_code=exc.status_code, content=content.model_dump())


_REJECTIONS = {
    error.status_code: {"model": AgentSkillBundleRejectedSchema, "description": error.description}
    for error in (InvalidSkillBundleError, SkillBundleTooLargeError, IncompatibleSkillBundleError)
}


def _skill_versions(content: SourceContent) -> list[str]:
    return [f"{skill.id}@{skill.version}" for skill in content.skills]


def _fetch_schema(settings: AIMCPSettings) -> AgentSkillsFetchSchema:
    last = fetch_state.last_result
    address = config.AI_MCP.skills_fetch_url()
    return AgentSkillsFetchSchema(
        active=settings.enabled and settings.skills_fetch_enabled and bool(address),
        address=address or None,
        interval_sec=settings.skills_fetch_interval_sec,
        last_check=(
            AgentSkillsFetchCheckSchema(
                checked_at=last.checked_at, outcome=last.outcome.value, detail=last.detail
            )
            if last is not None
            else None
        ),
    )


async def _status_schema(status: SkillsStatus) -> AgentSkillsStatusSchema:
    settings = await ai_mcp_deps.read_ai_mcp_settings()
    return AgentSkillsStatusSchema(
        dvt_version=status.dvt_version,
        mcp_enabled=settings.enabled,
        fetch=_fetch_schema(settings),
        active=[
            AgentSkillActiveSchema(
                skill_id=item.skill_id, source=item.source.value, version=item.version
            )
            for item in status.active
        ],
        sources=[
            AgentSkillSourceSchema(
                source=source.source.value,
                archive=(
                    AgentSkillBundleArchiveSchema(
                        sha256=source.archive.sha256,
                        file_name=source.archive.file_name,
                        size_bytes=source.archive.size_bytes,
                        received_at=source.archive.received_at,
                        received_by_user_id=source.archive.received_by_user_id,
                    )
                    if source.archive is not None
                    else None
                ),
                error=source.error,
                skills=[
                    AgentSkillHeldSchema(
                        skill_id=skill.skill_id,
                        version=skill.version,
                        dvt_version=skill.dvt_version,
                        active=skill.active,
                        inactive_reason=(
                            skill.inactive_reason.value
                            if skill.inactive_reason is not None
                            else None
                        ),
                    )
                    for skill in source.skills
                ],
            )
            for source in status.sources
        ],
    )


@router.get("/status", response_model=AgentSkillsStatusSchema)
async def get_agent_skills_status(
    user: UserSuperadminAccessOnly,  # noqa: ARG001
    session: AsyncSessionDepends,
) -> AgentSkillsStatusSchema:
    """Which copy of each skill agents are served and what every source holds."""
    return await _status_schema(await _use_cases(session).get_status.execute())


@router.post(
    "/imported-bundle", response_model=AgentSkillsStatusSchema, responses=_REJECTIONS
)
async def import_agent_skill_bundle(
    user: UserSuperadminAccessOnly,
    session: AsyncSessionDepends,
    file: Annotated[UploadFile, File(...)],
) -> AgentSkillsStatusSchema | JSONResponse:
    """Replace the imported bundle with the uploaded zip; a rejected upload changes nothing."""
    user_id = user.id
    use_cases = _use_cases(session)
    try:
        archive = await _read_upload(file)
        imported = await use_cases.import_bundle.execute(
            archive=archive, file_name=file.filename, received_by_user_id=user_id
        )
    except SkillBundleRejectedError as exc:
        logger.warning("Agent skill bundle upload by user {} rejected: {}", user_id, exc)
        return _rejection(exc)
    await session.commit()
    logger.info(
        "Agent skill bundle imported by user {}: sha256 {}, skills {}",
        user_id,
        imported.bundle.sha256 if imported.bundle is not None else None,
        _skill_versions(imported),
    )
    return await _status_schema(await use_cases.get_status.execute())


@router.delete("/imported-bundle", response_model=AgentSkillsStatusSchema)
async def remove_imported_agent_skill_bundle(
    user: UserSuperadminAccessOnly,
    session: AsyncSessionDepends,
) -> AgentSkillsStatusSchema:
    """Remove the imported skill bundle, if any; agents are served the bundled copy again."""
    user_id = user.id
    use_cases = _use_cases(session)
    removed = await use_cases.remove_imported_bundle.execute()
    await session.commit()
    if removed is not None and removed.bundle is not None:
        logger.info(
            "Agent skill bundle removed by user {}: sha256 {}, skills {}",
            user_id,
            removed.bundle.sha256,
            _skill_versions(removed),
        )
    return await _status_schema(await use_cases.get_status.execute())
