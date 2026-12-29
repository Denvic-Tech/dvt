"""Read-only comparison of installed schedule forecasts, including disabled rules."""
import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import sqlalchemy as sa
from apscheduler import __version__ as aps_version
from apscheduler.triggers.cron import CronTrigger

from src.modules.project.infra.schedule_calendar import calculation_version, forecast


def _legacy(cron: str, anchor: datetime) -> list[str]:
    trigger = CronTrigger.from_crontab(cron, timezone=UTC)
    trigger.end_date = anchor + timedelta(days=366 * 400)
    instants = []
    for _ in range(3):
        slot = trigger.get_next_fire_time(None, anchor + timedelta(microseconds=1))
        if slot is None:
            raise ValueError("No more matching slots")
        instants.append(slot.isoformat())
        anchor = slot
    return instants


def compare(engine: sa.Engine, at: datetime, baseline: dict | None = None) -> dict:
    if at.utcoffset() is None:
        raise ValueError("Use an --at timestamp with Z or an offset")
    at = at.astimezone(UTC)
    if baseline is not None and baseline["at"] != at.isoformat():
        raise ValueError("Use the same --at as the previous report")
    # Explicit anchors keep month, seasonal and leap-day comparisons reproducible.
    year = at.year
    anchors = [at, datetime(year, 1, 31, tzinfo=UTC), datetime(year, 7, 1, tzinfo=UTC),
               datetime(year + (-year % 4), 2, 28, tzinfo=UTC)]
    with engine.connect() as conn:
        if conn.dialect.name == "postgresql":
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        table = sa.Table("project_schedules", sa.MetaData(), autoload_with=conn, resolve_fks=False)
        zone = table.c.time_zone if "time_zone" in table.c else sa.literal("UTC")
        rows = conn.execute(sa.select(table.c.id, table.c.cron, table.c.disabled, zone).order_by(table.c.id)).all()
    reports = {}
    for schedule_id, cron, disabled, name in rows:
        entry = {"zone": name, "disabled": disabled, "forecasts": {}, "status": "ok"}
        reports[schedule_id] = entry
        try:
            for anchor in anchors:
                planned = [slot.planned_at.isoformat() for slot in forecast(cron, name, anchor).next_runs]
                entry["forecasts"][anchor.isoformat()] = planned
                if name == "UTC" and planned != _legacy(cron, anchor):
                    entry["status"] = "utc_mismatch"
        except (ValueError, OverflowError):
            entry["status"] = "invalid"
    changes = []
    if baseline is not None:
        previous = baseline["schedules"]
        changes = sorted(
            key for key in set(previous) | set(reports)
            if previous.get(key) != reports.get(key)
        )
    return {
        "at": at.isoformat(), "calculation_version": calculation_version(),
        "apscheduler": aps_version, "schedules": reports, "changed_ids": changes,
        "needs_review": bool(changes) or any(item["status"] != "ok" for item in reports.values()),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--at", type=datetime.fromisoformat, required=True)
    parser.add_argument("--baseline", type=Path, help="Report from the same installation at the same anchor")
    args = parser.parse_args()
    from src.db import engine
    previous = json.loads(args.baseline.read_text()) if args.baseline else None
    report = compare(engine, args.at, previous)
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return int(report["needs_review"])


if __name__ == "__main__":
    raise SystemExit(main())
