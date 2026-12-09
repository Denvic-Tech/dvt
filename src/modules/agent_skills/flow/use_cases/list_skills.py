from ...domain.entities import Skill
from ...domain.policies import select_active_skills
from ..sources import SkillSourceLoader


class ListSkills:
    """The skills agents are served: per skill ID, the active copy across all sources."""

    def __init__(self, loader: SkillSourceLoader, *, running_dvt_version: str) -> None:
        self.loader = loader
        self.running_dvt_version = running_dvt_version

    async def execute(self) -> list[Skill]:
        candidates = [skill for content in await self.loader.load() for skill in content.skills]
        active = select_active_skills(candidates, self.running_dvt_version)
        return [active[skill_id] for skill_id in sorted(active)]
