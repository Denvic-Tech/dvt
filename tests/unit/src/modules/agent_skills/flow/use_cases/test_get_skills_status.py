from datetime import UTC, datetime

import pytest

from src.modules.agent_skills.domain.entities import SkillSource, StoredSkillBundle
from src.modules.agent_skills.domain.value_objects import (
    ActiveSkillStatus,
    HeldSkillStatus,
    SkillInactiveReason,
)
from src.modules.agent_skills.flow.use_cases import GetSkillsStatus, ImportSkillBundle

from .fakes import RUNNING, FakeBundledProvider, FakeReader, FakeRepository, bundled, loader, skill


async def _status(provider, repository, reader, running: str = RUNNING):
    return await GetSkillsStatus(
        loader(provider, repository, reader), running_dvt_version=running
    ).execute()


@pytest.mark.asyncio
async def test_status_reports_active_copies_sources_and_reasons() -> None:
    provider = FakeBundledProvider(bundled("alpha", "1.0.0"), bundled("beta", "2.0.0"))
    repository, reader = FakeRepository(), FakeReader()
    archive = reader.register(
        b"bundle",
        skill("alpha", "1.1.0"),
        skill("beta", "1.5.0"),
        skill("gamma", "1.0.0", dvt_version=">=1.25,<1.26"),
    )
    # Stored directly: an import would refuse gamma, but an older upload or rules changed by
    # an upgrade can leave such a bundle stored.
    repository.bundles[SkillSource.IMPORTED] = StoredSkillBundle(
        source=SkillSource.IMPORTED,
        archive=archive,
        sha256="a" * 64,
        file_name="dvt-skills.zip",
        received_at=datetime(2026, 12, 1, tzinfo=UTC),
        received_by_user_id="admin-1",
    )

    status = await _status(provider, repository, reader)

    assert status.dvt_version == RUNNING
    assert status.active == (
        ActiveSkillStatus("alpha", SkillSource.IMPORTED, "1.1.0"),
        ActiveSkillStatus("beta", SkillSource.BUNDLED, "2.0.0"),
    )
    bundled_status, imported_status, fetched_status = status.sources
    assert bundled_status.source is SkillSource.BUNDLED
    assert bundled_status.archive is None and bundled_status.error is None
    assert bundled_status.skills == (
        HeldSkillStatus("alpha", "1.0.0", None, False, SkillInactiveReason.NOT_NEWEST),
        HeldSkillStatus("beta", "2.0.0", None, True, None),
    )
    assert imported_status.source is SkillSource.IMPORTED
    assert imported_status.skills == (
        HeldSkillStatus("alpha", "1.1.0", ">=1.24,<1.25", True, None),
        HeldSkillStatus("beta", "1.5.0", ">=1.24,<1.25", False, SkillInactiveReason.NOT_NEWEST),
        HeldSkillStatus(
            "gamma", "1.0.0", ">=1.25,<1.26", False, SkillInactiveReason.INCOMPATIBLE
        ),
    )
    archive_status = imported_status.archive
    assert (archive_status.file_name, archive_status.size_bytes) == ("dvt-skills.zip", 6)
    assert archive_status.received_by_user_id == "admin-1"
    assert archive_status.received_at == datetime(2026, 12, 1, tzinfo=UTC)
    assert archive_status.sha256 == "a" * 64
    assert (fetched_status.source, fetched_status.skills) == (SkillSource.FETCHED, ())


@pytest.mark.asyncio
async def test_status_surfaces_an_invalid_stored_archive() -> None:
    provider = FakeBundledProvider(bundled("alpha"))
    repository, reader = FakeRepository(), FakeReader()
    archive = reader.register(b"bundle", skill("alpha", "1.1.0"))
    await ImportSkillBundle(repository, reader, running_dvt_version=RUNNING).execute(
        archive=archive, file_name=None, received_by_user_id=None
    )
    reader.register_invalid(b"bundle", "Member 'alpha/SKILL.md' is invalid: rules changed.")

    status = await _status(provider, repository, reader)

    imported_status = status.sources[1]
    assert imported_status.error == "Member 'alpha/SKILL.md' is invalid: rules changed."
    assert imported_status.skills == ()
    assert imported_status.archive is not None
    assert status.active == (ActiveSkillStatus("alpha", SkillSource.BUNDLED, "1.0.0"),)


@pytest.mark.asyncio
async def test_status_lists_empty_imported_and_fetched_sources() -> None:
    status = await _status(FakeBundledProvider(bundled("alpha")), FakeRepository(), FakeReader())

    assert [(item.source, item.skills, item.archive) for item in status.sources[1:]] == [
        (SkillSource.IMPORTED, (), None),
        (SkillSource.FETCHED, (), None),
    ]
