import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import urlsplit

from ...domain.entities import Skill, SkillSource, StoredSkillBundle
from ...domain.exceptions import (
    IncompatibleSkillBundleError,
    SkillBundleFetchError,
    SkillBundleRejectedError,
)
from ...domain.gateways import SkillBundleFetcher, SkillBundleReader
from ...domain.policies import is_dvt_version_compatible
from ...domain.repositories import SkillBundleRepository
from ...domain.value_objects import (
    SkillBundleRefreshOutcome,
    SkillBundleRefreshResult,
    SkillVersion,
)


class RefreshFetchedSkillBundle:
    """Download the published bundle and make it the fetched source when it is valid.

    The stored fetched bundle mirrors what is published: a valid, compatible bundle replaces it
    even with lower versions, so a publisher can roll back. Every expected case (nothing
    published, unchanged, rejected, download failure, another writer) is an outcome, not an
    exception; the stored bundle changes only on `UPDATED`. The caller commits.
    """

    def __init__(
        self,
        repository: SkillBundleRepository,
        reader: SkillBundleReader,
        fetcher: SkillBundleFetcher,
        *,
        address: str,
        running_dvt_version: str,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.repository = repository
        self.reader = reader
        self.fetcher = fetcher
        self.address = address
        self.running_dvt_version = running_dvt_version
        self.now = now

    async def execute(self) -> SkillBundleRefreshResult:
        # The download runs before any database statement, so no transaction stays open
        # while waiting for the network.
        try:
            archive = await self.fetcher.fetch(self.address)
        except SkillBundleFetchError as exc:
            return self._result(SkillBundleRefreshOutcome.FAILED, str(exc))
        if archive is None:
            return self._result(
                SkillBundleRefreshOutcome.NOT_PUBLISHED,
                "Nothing is published at the address (HTTP 404).",
            )

        if not await self.repository.try_lock(SkillSource.FETCHED):
            return self._result(
                SkillBundleRefreshOutcome.SKIPPED,
                "Another Gateway process is writing the fetched bundle.",
            )

        sha256 = hashlib.sha256(archive).hexdigest()
        stored = await self.repository.get(SkillSource.FETCHED)
        if stored is not None and stored.sha256 == sha256:
            return self._result(
                SkillBundleRefreshOutcome.UNCHANGED,
                "The published bundle is the one already stored.",
            )

        try:
            skills = self._read_compatible(archive)
        except SkillBundleRejectedError as exc:
            return self._result(SkillBundleRefreshOutcome.REJECTED, str(exc))

        await self.repository.save(
            StoredSkillBundle(
                source=SkillSource.FETCHED,
                archive=archive,
                sha256=sha256,
                file_name=urlsplit(self.address).path.rsplit("/", 1)[-1] or None,
                received_at=self.now(),
                received_by_user_id=None,
            )
        )
        versions = tuple(SkillVersion(skill.id, skill.version) for skill in skills)
        return self._result(
            SkillBundleRefreshOutcome.UPDATED,
            "Stored the published bundle: "
            + ", ".join(f"{item.skill_id} {item.version}" for item in versions)
            + ".",
            sha256=sha256,
            skills=versions,
        )

    def _read_compatible(self, archive: bytes) -> list[Skill]:
        skills = self.reader.read(archive, source=SkillSource.FETCHED)
        for skill in skills:
            if not is_dvt_version_compatible(skill.dvt_version, self.running_dvt_version):
                raise IncompatibleSkillBundleError(
                    skill.id, skill.dvt_version, self.running_dvt_version
                )
        return skills

    def _result(
        self,
        outcome: SkillBundleRefreshOutcome,
        detail: str,
        *,
        sha256: str | None = None,
        skills: tuple[SkillVersion, ...] = (),
    ) -> SkillBundleRefreshResult:
        return SkillBundleRefreshResult(
            outcome=outcome,
            address=self.address,
            checked_at=self.now(),
            detail=detail,
            sha256=sha256,
            skills=skills,
        )
