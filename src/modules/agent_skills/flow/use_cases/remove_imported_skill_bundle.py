from ...domain.entities import SkillSource, SourceContent
from ...domain.gateways import SkillBundleReader
from ...domain.repositories import SkillBundleRepository
from ..sources import read_stored_bundle


class RemoveImportedSkillBundle:
    def __init__(self, repository: SkillBundleRepository, reader: SkillBundleReader) -> None:
        self.repository = repository
        self.reader = reader

    async def execute(self) -> SourceContent | None:
        """Remove the imported bundle; return what it held, or None when there was none."""
        bundle = await self.repository.get(SkillSource.IMPORTED)
        if bundle is None:
            return None
        removed = read_stored_bundle(self.reader, SkillSource.IMPORTED, bundle)
        await self.repository.delete(SkillSource.IMPORTED)
        return removed
