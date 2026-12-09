import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ...domain.entities import SkillSource, StoredSkillBundle
from ...domain.repositories import SkillBundleRepository
from ..db_models import AgentSkillBundleRecord
from ..mappers import apply_bundle_to_record, bundle_record_to_domain

_LOCK_KEY_PREFIX = "agent_skill_bundles:"


class SQLSkillBundleRepository(SkillBundleRepository):
    """Works inside the caller's transaction; the caller commits."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, source: SkillSource) -> StoredSkillBundle | None:
        record = await self.session.get(AgentSkillBundleRecord, source.value)
        return bundle_record_to_domain(record) if record is not None else None

    async def save(self, bundle: StoredSkillBundle) -> None:
        record = await self.session.get(AgentSkillBundleRecord, bundle.source.value)
        if record is None:
            record = AgentSkillBundleRecord(
                source=bundle.source.value,
                archive=bundle.archive,
                sha256=bundle.sha256,
                received_at=bundle.received_at,
            )
            self.session.add(record)
        apply_bundle_to_record(bundle, record)
        await self.session.flush()

    async def delete(self, source: SkillSource) -> bool:
        record = await self.session.get(AgentSkillBundleRecord, source.value)
        if record is None:
            return False
        await self.session.delete(record)
        await self.session.flush()
        return True

    async def try_lock(self, source: SkillSource) -> bool:
        connection = await self.session.connection()
        if connection.dialect.name != "postgresql":
            # SQLite (unit tests) runs one writer at a time anyway.
            return True
        acquired = await connection.scalar(
            sa.text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"),
            {"key": f"{_LOCK_KEY_PREFIX}{source.value}"},
        )
        return bool(acquired)
