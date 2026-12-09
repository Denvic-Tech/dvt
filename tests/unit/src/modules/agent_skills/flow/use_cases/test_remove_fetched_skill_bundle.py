from datetime import UTC, datetime

import pytest

from src.modules.agent_skills.domain.entities import SkillSource, StoredSkillBundle
from src.modules.agent_skills.flow.use_cases import RemoveFetchedSkillBundle

from .fakes import FakeReader, FakeRepository, skill


def _store(repository: FakeRepository, source: SkillSource, archive: bytes) -> None:
    repository.bundles[source] = StoredSkillBundle(
        source=source,
        archive=archive,
        sha256="b" * 64,
        file_name="dvt-skills.zip",
        received_at=datetime(2026, 12, 1, tzinfo=UTC),
        received_by_user_id=None,
    )


@pytest.mark.asyncio
async def test_removes_only_the_fetched_bundle_and_reports_it() -> None:
    repository, reader = FakeRepository(), FakeReader()
    _store(repository, SkillSource.FETCHED, reader.register(b"fetched", skill("alpha", "1.2.0")))
    _store(repository, SkillSource.IMPORTED, reader.register(b"imported", skill("alpha")))

    removed = await RemoveFetchedSkillBundle(repository, reader).execute()
    repeated = await RemoveFetchedSkillBundle(repository, reader).execute()

    assert removed is not None and removed.source is SkillSource.FETCHED
    assert [(item.id, item.version) for item in removed.skills] == [("alpha", "1.2.0")]
    assert set(repository.bundles) == {SkillSource.IMPORTED}
    assert repeated is None


@pytest.mark.asyncio
async def test_removes_nothing_while_another_process_holds_the_lock() -> None:
    repository, reader = FakeRepository(), FakeReader()
    _store(repository, SkillSource.FETCHED, reader.register(b"fetched", skill("alpha")))
    repository.locked_by_others.add(SkillSource.FETCHED)

    assert await RemoveFetchedSkillBundle(repository, reader).execute() is None
    assert SkillSource.FETCHED in repository.bundles
