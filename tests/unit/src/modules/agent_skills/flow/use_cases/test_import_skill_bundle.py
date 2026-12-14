import pytest

from src.modules.agent_skills.domain.entities import SkillSource
from src.modules.agent_skills.domain.exceptions import (
    IncompatibleSkillBundleError,
    InvalidSkillBundleError,
)
from src.modules.agent_skills.flow.use_cases import ImportSkillBundle

from .fakes import RUNNING, FakeReader, FakeRepository, skill


@pytest.fixture
def repository() -> FakeRepository:
    return FakeRepository()


@pytest.fixture
def reader() -> FakeReader:
    return FakeReader()


async def _import(repository, reader, archive: bytes, *, user_id: str = "admin-1"):
    return await ImportSkillBundle(repository, reader, running_dvt_version=RUNNING).execute(
        archive=archive, file_name="dvt-skills.zip", received_by_user_id=user_id
    )


@pytest.mark.asyncio
async def test_accepted_import_replaces_the_previous_bundle(repository, reader) -> None:
    first = reader.register(b"first", skill("alpha", "1.1.0"))
    second = reader.register(b"second", skill("alpha", "1.2.0"), skill("beta", "0.1.0"))

    await _import(repository, reader, first, user_id="admin-1")
    result = await _import(repository, reader, second, user_id="admin-2")

    stored = repository.bundles[SkillSource.IMPORTED]
    assert stored.archive == b"second"
    assert stored.received_by_user_id == "admin-2"
    assert stored.file_name == "dvt-skills.zip"
    assert stored.received_at.tzinfo is not None
    assert len(stored.sha256) == 64 and stored.sha256 == result.bundle.sha256
    assert [(item.id, item.version) for item in result.skills] == [
        ("alpha", "1.2.0"), ("beta", "0.1.0"),
    ]


@pytest.mark.asyncio
async def test_incompatible_bundle_is_rejected_and_the_previous_one_stays(
    repository, reader
) -> None:
    previous = reader.register(b"previous", skill("alpha", "1.1.0"))
    incompatible = reader.register(
        b"incompatible",
        skill("alpha", "2.0.0"),
        skill("beta", "1.0.0", dvt_version=">=1.25,<1.26"),
    )
    await _import(repository, reader, previous)

    with pytest.raises(IncompatibleSkillBundleError) as raised:
        await _import(repository, reader, incompatible)

    assert (raised.value.skill_id, raised.value.dvt_version, raised.value.running_version) == (
        "beta", ">=1.25,<1.26", RUNNING,
    )
    assert raised.value.status_code == 422
    assert repository.bundles[SkillSource.IMPORTED].archive == b"previous"


@pytest.mark.asyncio
async def test_invalid_bundle_is_rejected_and_the_previous_one_stays(repository, reader) -> None:
    previous = reader.register(b"previous", skill("alpha", "1.1.0"))
    invalid = reader.register_invalid(b"invalid", "Member 'x' is broken.")
    await _import(repository, reader, previous)

    with pytest.raises(InvalidSkillBundleError) as raised:
        await _import(repository, reader, invalid)

    assert str(raised.value) == "Member 'x' is broken."

    assert repository.bundles[SkillSource.IMPORTED].archive == b"previous"


@pytest.mark.asyncio
async def test_bundle_with_a_lower_version_than_bundled_is_still_stored(
    repository, reader
) -> None:
    # Whether it is served is decided on read; the status explains it.
    archive = reader.register(b"old", skill("alpha", "0.1.0"))

    await _import(repository, reader, archive)

    assert repository.bundles[SkillSource.IMPORTED].archive == b"old"
