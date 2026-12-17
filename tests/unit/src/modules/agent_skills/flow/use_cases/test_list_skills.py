from datetime import UTC, datetime

import pytest

from src.modules.agent_skills.domain.entities import SkillSource, StoredSkillBundle
from src.modules.agent_skills.domain.exceptions import SkillNotFoundError
from src.modules.agent_skills.flow.use_cases import GetSkillDocument, ListSkills

from .fakes import RUNNING, FakeBundledProvider, FakeReader, FakeRepository, bundled, loader, skill


def _store(repository: FakeRepository, archive: bytes) -> None:
    repository.bundles[SkillSource.IMPORTED] = StoredSkillBundle(
        source=SkillSource.IMPORTED,
        archive=archive,
        sha256="0" * 64,
        file_name=None,
        received_at=datetime.now(UTC),
        received_by_user_id=None,
    )


async def _served(provider, repository, reader, running: str = RUNNING):
    skills = await ListSkills(
        loader(provider, repository, reader), running_dvt_version=running
    ).execute()
    return [(item.id, item.version, item.source) for item in skills]


@pytest.mark.asyncio
async def test_imported_skill_is_served_only_with_a_higher_version() -> None:
    provider = FakeBundledProvider(bundled("alpha", "1.0.0"), bundled("beta", "1.0.0"))
    repository, reader = FakeRepository(), FakeReader()
    _store(repository, reader.register(b"b", skill("alpha", "1.0.1"), skill("beta", "1.0.0")))

    assert await _served(provider, repository, reader) == [
        ("alpha", "1.0.1", SkillSource.IMPORTED),
        ("beta", "1.0.0", SkillSource.BUNDLED),
    ]


@pytest.mark.asyncio
async def test_imported_bundle_for_an_older_dvt_drops_out_after_an_upgrade() -> None:
    provider = FakeBundledProvider(bundled("alpha", "1.0.0"))
    repository, reader = FakeRepository(), FakeReader()
    _store(repository, reader.register(b"b", skill("alpha", "5.0.0")))

    assert await _served(provider, repository, reader, running="1.25.0") == [
        ("alpha", "1.0.0", SkillSource.BUNDLED),
    ]


@pytest.mark.asyncio
async def test_skill_that_exists_only_in_the_imported_bundle_is_served() -> None:
    provider = FakeBundledProvider(bundled("alpha"))
    repository, reader = FakeRepository(), FakeReader()
    _store(repository, reader.register(b"b", skill("gamma", "0.1.0")))

    assert [item[0] for item in await _served(provider, repository, reader)] == ["alpha", "gamma"]


@pytest.mark.asyncio
async def test_invalid_stored_bundle_leaves_the_bundled_copy_served() -> None:
    provider = FakeBundledProvider(bundled("alpha"))
    repository, reader = FakeRepository(), FakeReader()
    _store(repository, reader.register_invalid(b"b", "Member 'alpha/SKILL.md' is invalid."))

    assert await _served(provider, repository, reader) == [
        ("alpha", "1.0.0", SkillSource.BUNDLED),
    ]


@pytest.mark.asyncio
async def test_get_document_reads_the_active_copy_and_lists_active_ids_when_unknown() -> None:
    provider = FakeBundledProvider(bundled("alpha", "1.0.0"))
    repository, reader = FakeRepository(), FakeReader()
    _store(repository, reader.register(b"b", skill("alpha", "2.0.0")))
    use_case = GetSkillDocument(loader(provider, repository, reader), running_dvt_version=RUNNING)

    result = await use_case.execute(skill_id="alpha")
    with pytest.raises(SkillNotFoundError) as raised:
        await use_case.execute(skill_id="missing")

    assert (result.version, result.document.content) == ("2.0.0", "alpha 2.0.0")
    assert raised.value.available_skill_ids == ["alpha"]
