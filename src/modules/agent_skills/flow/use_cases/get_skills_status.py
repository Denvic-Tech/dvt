from ...domain.entities import Skill, SourceContent
from ...domain.policies import is_skill_compatible, select_active_skills
from ...domain.value_objects import (
    ActiveSkillStatus,
    BundleArchiveStatus,
    HeldSkillStatus,
    SkillInactiveReason,
    SkillsStatus,
    SourceStatus,
)
from ..sources import SkillSourceLoader


class GetSkillsStatus:
    """For the administrator: what every source holds and which copy of each skill is served."""

    def __init__(self, loader: SkillSourceLoader, *, running_dvt_version: str) -> None:
        self.loader = loader
        self.running_dvt_version = running_dvt_version

    async def execute(self) -> SkillsStatus:
        contents = await self.loader.load()
        candidates = [skill for content in contents for skill in content.skills]
        active = select_active_skills(candidates, self.running_dvt_version)
        return SkillsStatus(
            dvt_version=self.running_dvt_version,
            active=tuple(
                ActiveSkillStatus(
                    skill_id=skill_id,
                    source=active[skill_id].source,
                    version=active[skill_id].version,
                )
                for skill_id in sorted(active)
            ),
            sources=tuple(self._source_status(content, active) for content in contents),
        )

    def _source_status(self, content: SourceContent, active: dict[str, Skill]) -> SourceStatus:
        held: list[HeldSkillStatus] = []
        for skill in sorted(content.skills, key=lambda item: item.id):
            is_active = active.get(skill.id) is skill
            reason = None
            if not is_active:
                reason = (
                    SkillInactiveReason.NOT_NEWEST
                    if is_skill_compatible(skill, self.running_dvt_version)
                    else SkillInactiveReason.INCOMPATIBLE
                )
            held.append(
                HeldSkillStatus(
                    skill_id=skill.id,
                    version=skill.version,
                    dvt_version=skill.dvt_version,
                    active=is_active,
                    inactive_reason=reason,
                )
            )
        bundle = content.bundle
        archive = None
        if bundle is not None:
            archive = BundleArchiveStatus(
                sha256=bundle.sha256,
                file_name=bundle.file_name,
                size_bytes=len(bundle.archive),
                received_at=bundle.received_at,
                received_by_user_id=bundle.received_by_user_id,
            )
        return SourceStatus(
            source=content.source, skills=tuple(held), archive=archive, error=content.error
        )
