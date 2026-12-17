import hashlib
from datetime import UTC, datetime

import pytest

from src.modules.agent_skills.domain.entities import SkillSource, StoredSkillBundle
from src.modules.agent_skills.domain.exceptions import SkillBundleFetchError
from src.modules.agent_skills.domain.value_objects import (
    SkillBundleRefreshOutcome,
    SkillVersion,
)
from src.modules.agent_skills.flow.use_cases import ListSkills, RefreshFetchedSkillBundle

from .fakes import RUNNING, FakeBundledProvider, FakeReader, FakeRepository, bundled, loader, skill

ADDRESS = "https://downloads.invalid/releases/dvt-1.24/dvt-skills.zip"
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


class FakeFetcher:
    def __init__(self, result: bytes | None | Exception) -> None:
        self.result = result
        self.addresses: list[str] = []

    async def fetch(self, address: str) -> bytes | None:
        self.addresses.append(address)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _refresh(repository, reader, fetcher) -> RefreshFetchedSkillBundle:
    return RefreshFetchedSkillBundle(
        repository,
        reader,
        fetcher,
        address=ADDRESS,
        running_dvt_version=RUNNING,
        now=lambda: NOW,
    )


def _stored(archive: bytes) -> StoredSkillBundle:
    return StoredSkillBundle(
        source=SkillSource.FETCHED,
        archive=archive,
        sha256=hashlib.sha256(archive).hexdigest(),
        file_name="dvt-skills.zip",
        received_at=datetime(2026, 12, 1, tzinfo=UTC),
        received_by_user_id=None,
    )


@pytest.mark.asyncio
async def test_a_valid_bundle_is_stored_and_served() -> None:
    repository, reader = FakeRepository(), FakeReader()
    archive = reader.register(b"published", skill("alpha", "1.1.0"), skill("beta", "2.0.0"))
    fetcher = FakeFetcher(archive)

    result = await _refresh(repository, reader, fetcher).execute()

    assert fetcher.addresses == [ADDRESS]
    assert result.outcome is SkillBundleRefreshOutcome.UPDATED
    assert (result.address, result.checked_at) == (ADDRESS, NOW)
    assert result.sha256 == hashlib.sha256(archive).hexdigest()
    assert result.skills == (SkillVersion("alpha", "1.1.0"), SkillVersion("beta", "2.0.0"))
    stored = repository.bundles[SkillSource.FETCHED]
    assert (stored.archive, stored.sha256, stored.received_at) == (archive, result.sha256, NOW)
    assert stored.file_name == "dvt-skills.zip"
    assert stored.received_by_user_id is None
    assert SkillSource.IMPORTED not in repository.bundles

    served = await ListSkills(
        loader(FakeBundledProvider(bundled("alpha", "1.0.0")), repository, reader),
        running_dvt_version=RUNNING,
    ).execute()
    assert [(item.id, item.source, item.version) for item in served] == [
        ("alpha", SkillSource.FETCHED, "1.1.0"),
        ("beta", SkillSource.FETCHED, "2.0.0"),
    ]


@pytest.mark.asyncio
async def test_not_published_changes_nothing() -> None:
    repository, reader = FakeRepository(), FakeReader()
    previous = reader.register(b"previous", skill("alpha", "1.1.0"))
    repository.bundles[SkillSource.FETCHED] = _stored(previous)

    result = await _refresh(repository, reader, FakeFetcher(None)).execute()

    assert result.outcome is SkillBundleRefreshOutcome.NOT_PUBLISHED
    assert repository.bundles[SkillSource.FETCHED].archive == previous


@pytest.mark.asyncio
async def test_the_same_bundle_is_unchanged_and_not_rewritten() -> None:
    repository, reader = FakeRepository(), FakeReader()
    archive = reader.register(b"published", skill("alpha", "1.1.0"))
    stored = _stored(archive)
    repository.bundles[SkillSource.FETCHED] = stored

    result = await _refresh(repository, reader, FakeFetcher(archive)).execute()

    assert result.outcome is SkillBundleRefreshOutcome.UNCHANGED
    assert result.sha256 is None and result.skills == ()
    assert repository.bundles[SkillSource.FETCHED] is stored


@pytest.mark.asyncio
async def test_a_lower_published_version_replaces_the_stored_one() -> None:
    repository, reader = FakeRepository(), FakeReader()
    newer = reader.register(b"newer", skill("alpha", "1.3.0"))
    repository.bundles[SkillSource.FETCHED] = _stored(newer)
    rolled_back = reader.register(b"rolled-back", skill("alpha", "1.2.0"))

    result = await _refresh(repository, reader, FakeFetcher(rolled_back)).execute()

    assert result.outcome is SkillBundleRefreshOutcome.UPDATED
    assert result.skills == (SkillVersion("alpha", "1.2.0"),)
    assert repository.bundles[SkillSource.FETCHED].archive == rolled_back


@pytest.mark.asyncio
async def test_an_invalid_bundle_is_rejected_and_the_stored_one_stays() -> None:
    repository, reader = FakeRepository(), FakeReader()
    previous = reader.register(b"previous", skill("alpha", "1.1.0"))
    repository.bundles[SkillSource.FETCHED] = _stored(previous)
    invalid = reader.register_invalid(b"broken", "Member 'README.md' is at the archive root.")

    result = await _refresh(repository, reader, FakeFetcher(invalid)).execute()

    assert result.outcome is SkillBundleRefreshOutcome.REJECTED
    assert result.detail == "Member 'README.md' is at the archive root."
    assert repository.bundles[SkillSource.FETCHED].archive == previous


@pytest.mark.asyncio
async def test_an_incompatible_bundle_is_rejected_and_the_stored_one_stays() -> None:
    repository, reader = FakeRepository(), FakeReader()
    previous = reader.register(b"previous", skill("alpha", "1.1.0"))
    repository.bundles[SkillSource.FETCHED] = _stored(previous)
    incompatible = reader.register(
        b"next-minor",
        skill("alpha", "1.2.0"),
        skill("beta", "1.0.0", dvt_version=">=1.25,<1.26"),
    )

    result = await _refresh(repository, reader, FakeFetcher(incompatible)).execute()

    assert result.outcome is SkillBundleRefreshOutcome.REJECTED
    assert "beta" in result.detail and ">=1.25,<1.26" in result.detail
    assert repository.bundles[SkillSource.FETCHED].archive == previous


@pytest.mark.asyncio
async def test_a_failed_download_keeps_the_stored_bundle() -> None:
    repository, reader = FakeRepository(), FakeReader()
    previous = reader.register(b"previous", skill("alpha", "1.1.0"))
    repository.bundles[SkillSource.FETCHED] = _stored(previous)
    fetcher = FakeFetcher(SkillBundleFetchError("The server answered HTTP 500."))

    result = await _refresh(repository, reader, fetcher).execute()

    assert result.outcome is SkillBundleRefreshOutcome.FAILED
    assert result.detail == "The server answered HTTP 500."
    assert result.address == ADDRESS
    assert repository.bundles[SkillSource.FETCHED].archive == previous


@pytest.mark.asyncio
async def test_a_round_is_skipped_while_another_process_holds_the_lock() -> None:
    repository, reader = FakeRepository(), FakeReader()
    previous = reader.register(b"previous", skill("alpha", "1.1.0"))
    repository.bundles[SkillSource.FETCHED] = _stored(previous)
    repository.locked_by_others.add(SkillSource.FETCHED)
    archive = reader.register(b"published", skill("alpha", "1.2.0"))

    result = await _refresh(repository, reader, FakeFetcher(archive)).execute()

    assert result.outcome is SkillBundleRefreshOutcome.SKIPPED
    assert repository.bundles[SkillSource.FETCHED].archive == previous
