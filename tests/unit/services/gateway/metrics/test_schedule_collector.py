from datetime import UTC, datetime, timedelta

import pytest

from services.gateway.metrics.collectors import schedule_collector as collector

from src.modules.project.infra.db_models import ScheduleOccurrenceRecord


@pytest.mark.asyncio
async def test_schedule_collector_uses_bounded_window_without_project_labels(
    async_test_db_session, monkeypatch
):
    now = datetime(2026, 1, 5, 9, tzinfo=UTC)
    monkeypatch.setattr(collector, "utcnow", lambda: now)
    for hours in (1, 2, 25):
        async_test_db_session.add(
            ScheduleOccurrenceRecord(
                schedule_id="private",
                rule_revision=1,
                cron="0 9 * * *",
                time_zone="UTC",
                local_slot=str(hours),
                observed_at=now - timedelta(hours=hours),
                disposition="late",
            )
        )
    await async_test_db_session.flush()
    metrics = (await collector.collect_schedule_metrics(async_test_db_session)).metrics
    assert all("private" not in str(m.labels) for m in metrics)
    assert [(m.labels, m.value) for m in metrics if m.name.endswith("occurrences_24h")] == [
        ({"reason": "late"}, 2.0)
    ]
