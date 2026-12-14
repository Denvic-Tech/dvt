from typing import Protocol

from ..entities import Skill, SkillSource


class SkillBundleReader(Protocol):
    def read(self, archive: bytes, *, source: SkillSource) -> list[Skill]:
        """Parse and validate a skill bundle archive; its skills carry `source`.

        Raises `InvalidSkillBundleError` (or `SkillBundleTooLargeError`) naming the offending
        member and rule; nothing of an invalid bundle is returned.
        """
        ...
