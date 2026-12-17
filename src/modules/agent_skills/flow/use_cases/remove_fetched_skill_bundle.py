from ...domain.entities import SkillSource, SourceContent
from ...domain.gateways import SkillBundleReader
from ...domain.repositories import SkillBundleRepository
from ..sources import read_stored_bundle


class RemoveFetchedSkillBundle:
    """Stop serving what was fetched: used when the Gateway starts with fetching turned off.

    The caller commits.
    """

    def __init__(self, repository: SkillBundleRepository, reader: SkillBundleReader) -> None:
        self.repository = repository
        self.reader = reader

    async def execute(self) -> SourceContent | None:
        """Remove the fetched bundle; return what it held, or None when nothing was removed.

        Nothing is removed while another Gateway process holds the fetched source's lock.
        """
        if not await self.repository.try_lock(SkillSource.FETCHED):
            return None
        bundle = await self.repository.get(SkillSource.FETCHED)
        if bundle is None:
            return None
        removed = read_stored_bundle(self.reader, SkillSource.FETCHED, bundle)
        await self.repository.delete(SkillSource.FETCHED)
        return removed
