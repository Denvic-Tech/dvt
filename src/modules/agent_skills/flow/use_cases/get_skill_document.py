from ...domain.entities import SKILL_ENTRY_DOCUMENT, SkillDocumentResult
from ...domain.exceptions import SkillDocumentNotFoundError, SkillNotFoundError
from ..sources import SkillSourceLoader
from .list_skills import ListSkills


class GetSkillDocument:
    def __init__(self, loader: SkillSourceLoader, *, running_dvt_version: str) -> None:
        self.list_skills = ListSkills(loader, running_dvt_version=running_dvt_version)

    async def execute(
        self,
        *,
        skill_id: str,
        document: str = SKILL_ENTRY_DOCUMENT,
    ) -> SkillDocumentResult:
        skills = await self.list_skills.execute()
        skill = next((item for item in skills if item.id == skill_id), None)
        if skill is None:
            raise SkillNotFoundError(skill_id, [item.id for item in skills])

        resolved = skill.resolve_document(document)
        if resolved is None:
            raise SkillDocumentNotFoundError(
                skill_id, document, [item.path for item in skill.documents]
            )
        return SkillDocumentResult(skill_id=skill.id, version=skill.version, document=resolved)
