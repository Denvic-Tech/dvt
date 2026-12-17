"""Reading what each skill source holds, shared by the use cases."""

from src.logger import logger

from ..domain.entities import SkillSource, SourceContent, StoredSkillBundle
from ..domain.exceptions import InvalidSkillBundleError
from ..domain.gateways import SkillBundleReader, SkillProvider
from ..domain.repositories import SkillBundleRepository


def read_stored_bundle(
    reader: SkillBundleReader, source: SkillSource, bundle: StoredSkillBundle | None
) -> SourceContent:
    """Parse a stored archive on every read; one that no longer validates holds no skills."""
    if bundle is None:
        return SourceContent(source=source, skills=())
    try:
        skills = reader.read(bundle.archive, source=source)
    except InvalidSkillBundleError as exc:
        logger.error(
            "Stored agent skill bundle {} (sha256 {}) is invalid and is not served: {}",
            source.value,
            bundle.sha256,
            exc,
        )
        return SourceContent(source=source, skills=(), bundle=bundle, error=str(exc))
    return SourceContent(source=source, skills=tuple(skills), bundle=bundle)


class SkillSourceLoader:
    def __init__(
        self,
        *,
        bundled: SkillProvider,
        repository: SkillBundleRepository,
        reader: SkillBundleReader,
    ) -> None:
        self.bundled = bundled
        self.repository = repository
        self.reader = reader

    async def load(self) -> list[SourceContent]:
        """Every source in `SkillSource` order, including those that hold nothing."""
        bundled = SourceContent(
            source=SkillSource.BUNDLED, skills=tuple(await self.bundled.list_skills())
        )
        stored = [
            read_stored_bundle(self.reader, source, await self.repository.get(source))
            for source in (SkillSource.IMPORTED, SkillSource.FETCHED)
        ]
        return [bundled, *stored]
