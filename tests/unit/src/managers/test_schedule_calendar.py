from datetime import UTC, datetime, timedelta

import pytest
from apscheduler.triggers.cron import CronTrigger

from src.modules.project.infra.schedule_calendar import forecast, preview
from src.schemas.internal.project_scheduler import SchedulePreviewRequest


@pytest.mark.parametrize(("rule", "zone", "cursor", "expected"), [
    ("0 9 * * *", "Europe/Berlin", "2026-01-05", "2026-01-05T08:00"),
    ("0 9 * * *", "Europe/Berlin", "2026-07-06", "2026-07-06T07:00"),
    ("0 9 * * *", "Europe/Moscow", "2026-01-05", "2026-01-05T06:00"),
    ("0 9 * * *", "Europe/Moscow", "2026-07-06", "2026-07-06T06:00"),
    ("30 0 * * MON", "Asia/Kathmandu", "2026-01-04", "2026-01-04T18:45"),
    ("0 * * * *", "Asia/Kathmandu", "2026-01-05", "2026-01-05T00:15"),
    ("30 2 * * *", "Europe/Berlin", "2026-03-29", "2026-03-30T00:30"),
    ("30 2 * * *", "Europe/Berlin", "2026-10-25", "2026-10-25T00:30"),
    ("30 2 * * *", "Europe/Berlin", "2026-10-25T00:31", "2026-10-26T01:30"),
    ("30 2 * * *", "Europe/Berlin", "2026-10-25T01:01", "2026-10-26T01:30"),
    ("45 1 * * *", "Australia/Lord_Howe", "2026-04-04T14:00", "2026-04-04T14:45"),
    ("45 1 * * *", "Australia/Lord_Howe", "2026-04-04T14:46", "2026-04-05T15:15"),
    ("15 2 * * *", "Australia/Lord_Howe", "2026-10-03T14:00", "2026-10-04T15:15"),
    ("0 0 29 2 *", "UTC", "2026-01-01", "2028-02-29"),
])
def test_calendar(rule, zone, cursor, expected):
    result = forecast(rule, zone, datetime.fromisoformat(cursor).replace(tzinfo=UTC))
    instants = [slot.planned_at for slot in result.next_runs]
    assert instants[0] == datetime.fromisoformat(expected).replace(tzinfo=UTC)
    assert len(set(instants)) == len(instants) == 3
    assert instants == sorted(instants)


def test_skips_nonexistent_date_and_bounds_invalid_input():
    runs = forecast("0 9 * * *", "Pacific/Apia", datetime(2011, 12, 29, 20, tzinfo=UTC))
    assert runs.skipped_slots == (datetime(2011, 12, 30, 9),)
    with pytest.raises(ValueError, match="No matching"):
        forecast("0 0 31 2 *", "UTC", datetime(2026, 1, 1, tzinfo=UTC))
    with pytest.raises(ValueError):
        forecast("0 9 * * *", "PST", datetime(2026, 1, 1, tzinfo=UTC))


def test_transition_warnings_even_when_next_three_dates_are_in_winter():
    p = preview(SchedulePreviewRequest(
        cron="30 2 * * *", time_zone="Europe/Berlin", project_id="p"
    ), datetime(2026, 1, 1, tzinfo=UTC))
    assert p.skipped_slots == ["2026-03-29T02:30"]
    assert p.repeated_slots == ["2026-10-25T02:30"]
    assert p.seasonal_example.offset_seconds == 7200
    assert p.next_runs[0].offset_seconds == 3600


@pytest.mark.parametrize("rule", ["1,10 0 * * *", "*/5 * * * *", "0 0 * * 0", "45 18 * * MON", "0 3 31 12 *"])
def test_utc_forecast_matches_legacy_grammar(rule):
    cursor = datetime(2026, 4, 3, 0, 0, 1, tzinfo=UTC)
    trigger = CronTrigger.from_crontab(rule, timezone="UTC")
    for slot in forecast(rule, "UTC", cursor).next_runs:
        assert slot.planned_at == trigger.get_next_fire_time(None, cursor)
        cursor = slot.planned_at + timedelta(seconds=1)


def test_audit_includes_disabled_and_isolates_bad_rules():
    import sqlalchemy as sa

    from services.project_scheduler.forecast_audit import compare

    db = sa.create_engine("sqlite://")
    at = datetime(2026, 1, 1, tzinfo=UTC)
    with db.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE project_schedules(id text, cron text, disabled boolean)")
        conn.exec_driver_sql("INSERT INTO project_schedules VALUES ('test','0 9 * * MON', true)")
    report = compare(db, at)
    assert not report["needs_review"]
    assert report["schedules"]["test"]["disabled"]
    with db.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE project_schedules ADD COLUMN time_zone text DEFAULT 'Europe/Berlin'")
        conn.exec_driver_sql("INSERT INTO project_schedules VALUES ('other','invalid', false, 'UTC')")
    upgraded = compare(db, at, report)
    assert upgraded["schedules"]["other"]["status"] == "invalid"
    assert upgraded["schedules"]["test"]["forecasts"][at.isoformat()][0].endswith("08:00:00+00:00")
    assert upgraded["changed_ids"] == ["other", "test"]
    assert upgraded["needs_review"]
    db.dispose()
