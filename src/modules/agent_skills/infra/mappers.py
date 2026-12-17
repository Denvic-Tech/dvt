from datetime import UTC

from ..domain.entities import SkillSource, StoredSkillBundle
from .db_models import AgentSkillBundleRecord


def bundle_record_to_domain(record: AgentSkillBundleRecord) -> StoredSkillBundle:
    received_at = record.received_at
    if received_at.tzinfo is None:
        # SQLite drops the time zone; PostgreSQL keeps it.
        received_at = received_at.replace(tzinfo=UTC)
    return StoredSkillBundle(
        source=SkillSource(record.source),
        archive=bytes(record.archive),
        sha256=record.sha256,
        file_name=record.file_name,
        received_at=received_at,
        received_by_user_id=record.received_by_user_id,
    )


def apply_bundle_to_record(bundle: StoredSkillBundle, record: AgentSkillBundleRecord) -> None:
    record.source = bundle.source.value
    record.archive = bundle.archive
    record.sha256 = bundle.sha256
    record.file_name = bundle.file_name
    record.received_at = bundle.received_at
    record.received_by_user_id = bundle.received_by_user_id
