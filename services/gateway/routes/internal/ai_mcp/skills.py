"""Agent skills served to agents: per skill, the active copy among the bundled, imported and
fetched sources. Instance-wide like the node catalog."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.modules.agent_skills.domain.entities import SKILL_ENTRY_DOCUMENT
from src.modules.agent_skills.domain.exceptions import (
    SkillDocumentNotFoundError,
    SkillNotFoundError,
)
from src.modules.agent_skills.facade import AgentSkillsUseCases, build_agent_skills_use_cases

from .auth import MCPPrincipal
from .errors import AIMCPHTTPError


def _use_cases(session: AsyncSession) -> AgentSkillsUseCases:
    return build_agent_skills_use_cases(session)


async def list_skills(*, session: AsyncSession, principal: MCPPrincipal) -> dict[str, Any]:
    _ = principal  # Authentication is enforced by the dispatcher; skills are instance-wide.
    skills = await _use_cases(session).list_skills.execute()
    return {
        "skills": [
            {
                "id": skill.id,
                "description": skill.description,
                "version": skill.version,
                "source": skill.source.value,
                "documents": [
                    {"path": document.path, "chars": len(document.content)}
                    for document in skill.documents
                ],
            }
            for skill in skills
        ]
    }


async def get_skill(
    *,
    session: AsyncSession,
    principal: MCPPrincipal,
    skill_id: str,
    document: str = SKILL_ENTRY_DOCUMENT,
) -> dict[str, Any]:
    _ = principal  # Authentication is enforced by the dispatcher; skills are instance-wide.
    if not isinstance(skill_id, str) or not isinstance(document, str):
        raise AIMCPHTTPError(422, "INVALID_ARGUMENTS", "skill_id and document must be strings.")
    try:
        result = await _use_cases(session).get_skill_document.execute(
            skill_id=skill_id, document=document
        )
    except SkillNotFoundError as exc:
        raise AIMCPHTTPError(
            404,
            "SKILL_NOT_FOUND",
            "Skill was not found; pass one of the skill IDs in details or call list_skills.",
            details={"available_skill_ids": exc.available_skill_ids},
        ) from exc
    except SkillDocumentNotFoundError as exc:
        raise AIMCPHTTPError(
            404,
            "SKILL_DOCUMENT_NOT_FOUND",
            "Document was not found in this skill; pass one of the document paths in details.",
            details={"available_documents": exc.available_documents},
        ) from exc
    return {
        "skill_id": result.skill_id,
        "document": result.document.path,
        "version": result.version,
        "content": result.document.content,
    }
