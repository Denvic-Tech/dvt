import pytest

from src.modules.agent_skills.domain.entities import SkillSource
from src.modules.agent_skills.flow.use_cases import ImportSkillBundle, RemoveImportedSkillBundle

from .fakes import RUNNING, FakeReader, FakeRepository, skill


@pytest.mark.asyncio
async def test_removal_deletes_the_imported_bundle_and_reports_what_it_held() -> None:
    repository, reader = FakeRepository(), FakeReader()
    archive = reader.register(b"bundle", skill("alpha", "1.2.0"))
    await ImportSkillBundle(repository, reader, running_dvt_version=RUNNING).execute(
        archive=archive, file_name=None, received_by_user_id=None
    )

    removed = await RemoveImportedSkillBundle(repository, reader).execute()

    assert SkillSource.IMPORTED not in repository.bundles
    assert removed.bundle.archive == b"bundle"
    assert [(item.id, item.version) for item in removed.skills] == [("alpha", "1.2.0")]


@pytest.mark.asyncio
async def test_removal_without_an_imported_bundle_does_nothing() -> None:
    assert await RemoveImportedSkillBundle(FakeRepository(), FakeReader()).execute() is None
