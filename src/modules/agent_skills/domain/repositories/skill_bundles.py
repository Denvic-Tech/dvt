from typing import Protocol

from ..entities import SkillSource, StoredSkillBundle


class SkillBundleRepository(Protocol):
    async def get(self, source: SkillSource) -> StoredSkillBundle | None:
        """Return the bundle stored for `source`, if any."""
        ...

    async def save(self, bundle: StoredSkillBundle) -> None:
        """Store `bundle`, replacing the one kept for its source."""
        ...

    async def delete(self, source: SkillSource) -> bool:
        """Remove the bundle stored for `source`; return whether there was one."""
        ...

    async def try_lock(self, source: SkillSource) -> bool:
        """Take the write lock for `source` until the caller's transaction ends.

        Returns False, without waiting, when another transaction holds it.
        """
        ...
