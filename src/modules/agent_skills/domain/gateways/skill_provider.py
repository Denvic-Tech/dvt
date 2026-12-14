from typing import Protocol

from ..entities import Skill


class SkillProvider(Protocol):
    async def list_skills(self) -> list[Skill]:
        """Return every valid skill this source holds; invalid skills are left out."""
        ...
