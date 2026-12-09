from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.modules.agent_skills.domain.entities import SkillSource, StoredSkillBundle
from src.modules.agent_skills.infra.db_models import AgentSkillBundleRecord  # noqa: F401
from src.modules.agent_skills.infra.repositories import SQLSkillBundleRepository

pytestmark = [pytest.mark.docker_required, pytest.mark.asyncio(loop_scope="session")]


def _bundle(archive: bytes, *, user_id: str | None, received_at: datetime) -> StoredSkillBundle:
    return StoredSkillBundle(
        source=SkillSource.IMPORTED,
        archive=archive,
        sha256=archive.hex().ljust(64, "0")[:64],
        file_name="dvt-skills.zip",
        received_at=received_at,
        received_by_user_id=user_id,
    )


async def test_save_replace_get_and_delete_against_postgresql(test_db_async_session) -> None:
    repository = SQLSkillBundleRepository(test_db_async_session)
    first_time = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    second_time = datetime(2026, 12, 2, 13, 0, tzinfo=timezone(timedelta(hours=3)))

    assert await repository.get(SkillSource.IMPORTED) is None

    await repository.save(
        _bundle(b"PK\x03\x04first\x00\xff", user_id="admin-1", received_at=first_time)
    )
    await test_db_async_session.commit()
    test_db_async_session.expunge_all()
    first = await repository.get(SkillSource.IMPORTED)

    await repository.save(_bundle(b"second", user_id=None, received_at=second_time))
    await test_db_async_session.commit()
    test_db_async_session.expunge_all()
    replaced = await repository.get(SkillSource.IMPORTED)

    assert first == _bundle(b"PK\x03\x04first\x00\xff", user_id="admin-1", received_at=first_time)
    assert replaced.archive == b"second"
    assert replaced.received_by_user_id is None
    assert replaced.received_at == second_time
    assert replaced.received_at.tzinfo is not None

    assert await repository.delete(SkillSource.IMPORTED) is True
    await test_db_async_session.commit()
    assert await repository.get(SkillSource.IMPORTED) is None
    assert await repository.delete(SkillSource.IMPORTED) is False


async def test_the_write_lock_is_held_until_the_transaction_ends(test_db_async_engine) -> None:
    async with (
        AsyncSession(test_db_async_engine) as first,
        AsyncSession(test_db_async_engine) as second,
    ):
        holder = SQLSkillBundleRepository(first)
        other = SQLSkillBundleRepository(second)

        assert await holder.try_lock(SkillSource.FETCHED) is True
        assert await other.try_lock(SkillSource.FETCHED) is False
        # Each source has its own lock.
        assert await other.try_lock(SkillSource.IMPORTED) is True

        await first.commit()

        assert await other.try_lock(SkillSource.FETCHED) is True
        await second.rollback()
