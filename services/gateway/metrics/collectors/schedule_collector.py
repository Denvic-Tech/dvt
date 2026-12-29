"""Schedule health from the durable occurrence ledger. Never publish project identifiers."""

from __future__ import annotations

from datetime import UTC, timedelta

import sqlalchemy as sa

from src.modules.project.infra.db_models import (
    ProjectRecord,
    ProjectScheduleRecord,
    ProjectScheduleRunRecord,
    ScheduleOccurrenceRecord,
)

from ..cache import MetricRecord
from .common import CollectorResult, utcnow


def _gauge(key, description, value, **labels):
    return MetricRecord(
        name="gateway_schedule_" + key,
        documentation=description,
        kind="gauge",
        labels=labels,
        value=float(value or 0),
    )


async def collect_schedule_metrics(session) -> CollectorResult:
    now = utcnow()
    occurrence, schedule, run = (
        ScheduleOccurrenceRecord,
        ProjectScheduleRecord,
        ProjectScheduleRunRecord,
    )
    window = occurrence.observed_at >= now - timedelta(hours=24)
    dispositions = await session.execute(
        sa.select(occurrence.disposition, sa.func.count())
        .where(window)
        .group_by(occurrence.disposition)
    )
    data = [
        _gauge(
            "occurrences_24h",
            "Observed calendar slots and control records in 24 hours",
            count,
            reason=reason,
        )
        for reason, count in dispositions
    ]
    suspended, unplanned, overdue = (
        await session.execute(
            sa.select(
                sa.func.count().filter(schedule.suspension_reason.is_not(None)),
                sa.func.count().filter(
                    schedule.suspension_reason.is_(None), schedule.next_planned_at.is_(None)
                ),
                sa.func.min(schedule.next_planned_at).filter(schedule.suspension_reason.is_(None)),
            )
            .join(ProjectRecord, schedule.project_id == ProjectRecord.id)
            .where(schedule.disabled.is_(False), ProjectRecord.is_deleted.is_(False))
        )
    ).one()
    held, retry = (
        await session.execute(
            sa.select(
                sa.func.count().filter(run.clock_hold_reason.is_not(None)),
                sa.func.min(run.next_retry_at_utc).filter(run.clock_hold_reason.is_(None)),
            )
            .join(schedule, run.schedule_id == schedule.id)
            .join(ProjectRecord, schedule.project_id == ProjectRecord.id)
            .where(run.finished_at.is_(None), ProjectRecord.is_deleted.is_(False))
        )
    ).one()

    def age(instant):
        if instant is None:
            return 0
        if instant.utcoffset() is None:  # SQLite only, on explicitly UTC columns.
            instant = instant.replace(tzinfo=UTC)
        return max(0, (now - instant).total_seconds())

    data.extend(
        [
            _gauge("metrics_available", "Schedule metrics backed by persisted calendar data", 1),
            _gauge(
                "suspended",
                "Enabled rules suspended for operational or calendar reasons",
                suspended,
            ),
            _gauge("missing_cursor", "Enabled unsuspended rules with no planned time", unplanned),
            _gauge("overdue_seconds", "Age of oldest overdue planned slot", age(overdue)),
            _gauge("clock_holds", "Active chains awaiting manual clock resolution", held),
            _gauge("retry_overdue_seconds", "Age of oldest unheld retry deadline", age(retry)),
        ]
    )
    if session.get_bind().dialect.name == "postgresql":
        lag = await session.scalar(
            sa.select(
                sa.func.max(sa.extract("epoch", occurrence.observed_at - occurrence.planned_at))
            ).where(window, occurrence.disposition == "admitted")
        )
        data.append(
            _gauge("max_trigger_lag_seconds_24h", "Maximum admitted trigger delay in 24 hours", lag)
        )
    return CollectorResult(metrics=data, rows_processed=len(data))
