from datetime import UTC, datetime

from src.models.db_log import LogRecord
from src.schemas.http.log import LogEntrySchema


def test_legacy_log_projection_preserves_unknown_and_prefers_resolved_instant():
    row = LogRecord(
        created_at=datetime(2026, 1, 5, 12), level="INFO", message="test", service_name="test"
    )
    legacy = LogEntrySchema.model_validate(row).model_dump(mode="json")
    assert legacy["created_at"] == "2026-01-05T12:00:00"
    assert legacy["unresolved_times"]["created_at"]["status"] == "unknown"
    row.created_at_utc = datetime(2026, 1, 5, 9, tzinfo=UTC)
    known = LogEntrySchema.model_validate(row).model_dump(mode="json")
    assert known["created_at"] == "2026-01-05T09:00:00Z"
    assert "unresolved_times" not in known
    assert row.created_at.hour == 12
