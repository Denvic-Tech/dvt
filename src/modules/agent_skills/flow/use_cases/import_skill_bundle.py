import hashlib
from datetime import UTC, datetime

from ...domain.entities import SkillSource, SourceContent, StoredSkillBundle
from ...domain.exceptions import IncompatibleSkillBundleError
from ...domain.gateways import SkillBundleReader
from ...domain.policies import is_dvt_version_compatible
from ...domain.repositories import SkillBundleRepository


class ImportSkillBundle:
    """Validate an uploaded bundle and make it the imported source, replacing the previous one.

    A rejected bundle raises before anything is written, so the previous one stays.
    """

    def __init__(
        self,
        repository: SkillBundleRepository,
        reader: SkillBundleReader,
        *,
        running_dvt_version: str,
    ) -> None:
        self.repository = repository
        self.reader = reader
        self.running_dvt_version = running_dvt_version

    async def execute(
        self,
        *,
        archive: bytes,
        file_name: str | None,
        received_by_user_id: str | None,
    ) -> SourceContent:
        skills = self.reader.read(archive, source=SkillSource.IMPORTED)
        for skill in skills:
            if not is_dvt_version_compatible(skill.dvt_version, self.running_dvt_version):
                raise IncompatibleSkillBundleError(
                    skill.id, skill.dvt_version, self.running_dvt_version
                )
        bundle = StoredSkillBundle(
            source=SkillSource.IMPORTED,
            archive=archive,
            sha256=hashlib.sha256(archive).hexdigest(),
            file_name=file_name,
            received_at=datetime.now(UTC),
            received_by_user_id=received_by_user_id,
        )
        await self.repository.save(bundle)
        return SourceContent(source=SkillSource.IMPORTED, skills=tuple(skills), bundle=bundle)
