"""Operator tools for a monitored, resumable migration of verified historical clocks.

Run with python -m services.gateway.event_clocks --help in the Gateway environment.
This module is deliberately separate from the transactional release migrator.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from core.time_zones import time_zone_rules_version, validate_time_zone

from src.models.clock_resolution import ClockBatchRecord, ClockResolutionRecord
from src.models.mixins.timestamped import EVENT_CLOCKS
from src.utils.event_clocks import candidates, clock_fingerprint

_INDEXES = {
    "ix_logs_event_utc": ("logs", "created_at_utc, id"),
    "ix_logs_task_event_utc": ("logs", "task_id, created_at_utc, id"),
    "ix_runs_retry_utc": ("project_schedule_runs", "status, next_retry_at_utc"),
    "ix_runs_update_utc": ("project_schedule_runs", "updated_at_utc, id"),
    "ix_projects_update_utc": ("projects", "updated_at_utc, id"),
}


def _index_state(connection, name):
    return connection.execute(
        sa.text("""
        SELECT t.relname AS table_name, i.indisvalid AS valid, pg_get_indexdef(i.indexrelid) AS ddl
        FROM pg_index i JOIN pg_class t ON i.indrelid = t.oid
        WHERE i.indexrelid = to_regclass(:name)
    """),
        {"name": name},
    ).first()


def create_indexes(engine: sa.Engine) -> None:
    """Only repair interrupted builds owned by this job. Never drop an unrelated index."""
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        if not conn.scalar(sa.text("SELECT pg_try_advisory_lock(hashtext('dvt.clock_indexes'))")):
            raise RuntimeError("Clock index build already running")
        try:
            for name, (table, columns) in _INDEXES.items():
                found = _index_state(conn, name)
                if found is not None:
                    if found.table_name != table or not found.ddl.endswith(f"({columns})"):
                        raise RuntimeError(f"Unexpected definition of {name}")
                    if found.valid:
                        continue
                    conn.exec_driver_sql(f"DROP INDEX CONCURRENTLY {name}")
                conn.exec_driver_sql(f"CREATE INDEX CONCURRENTLY {name} ON {table} ({columns})")
                if not _index_state(conn, name).valid:
                    raise RuntimeError(f"Index {name} is invalid. Retry the index build.")
        finally:
            conn.execute(sa.text("SELECT pg_advisory_unlock(hashtext('dvt.clock_indexes'))"))


def status(engine: sa.Engine) -> dict:
    result = {}
    with engine.connect() as conn:
        result["session_zone"] = conn.scalar(sa.text("SHOW TimeZone"))
        result["indexes"] = {
            name: bool((row := _index_state(conn, name)) and row.valid) for name in _INDEXES
        }
        result["holds"] = dict(
            conn.exec_driver_sql("""
            SELECT clock_hold_reason, count(*) FROM project_schedule_runs
            WHERE finished_at IS NULL AND clock_hold_reason IS NOT NULL GROUP BY 1
        """).all()
        )
        counts = {}
        for table, fields in EVENT_CLOCKS.items():
            # One scan per table, no payload values or identities in operational output.
            stats = ["count(*) AS total"]
            for field in fields:
                stats.extend(
                    (
                        f"count(*) FILTER (WHERE {field} IS NULL) AS {field}_absent",
                        f"count(*) FILTER (WHERE {field}_utc IS NULL AND {field} IS NOT NULL) AS {field}_unresolved",
                    )
                )
            counts[table] = dict(
                conn.exec_driver_sql(f"SELECT {', '.join(stats)} FROM {table}").mappings().one()
            )
        result["counts"] = counts
    return result


def backfill(
    engine: sa.Engine,
    *,
    batch_id: str,
    table: str,
    field: str,
    zone: str,
    actor: str,
    evidence: str,
    start: datetime,
    end: datetime,
    limit: int = 200,
) -> dict:
    """Apply at most one page and checkpoint it in the same transaction as the audit trail."""
    if field not in EVENT_CLOCKS.get(table, ()):
        raise ValueError("Choose a listed event clock")
    if start.tzinfo or end.tzinfo or start >= end:
        raise ValueError("Provide a nonempty half-open range of original local timestamps")
    if not 1 <= limit <= 5000:
        raise ValueError("Batch size must be 1 to 5000")
    if not all(x.strip() for x in (batch_id, actor, evidence)):
        raise ValueError("Batch ID, operator and evidence reference are required")
    zone = validate_time_zone(zone)
    scope = {
        "table": table,
        "field": field,
        "source_zone": zone,
        "actor": actor,
        "evidence": evidence,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "tzdata": time_zone_rules_version(),
    }
    with Session(engine) as session, session.begin():
        session.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
        session.execute(sa.text("SET LOCAL statement_timeout = '20s'"))
        if not session.scalar(
            sa.text("SELECT pg_try_advisory_xact_lock(hashtext('dvt.clock_copy'))")
        ):
            raise RuntimeError("Another clock batch is running")
        batch = session.get(ClockBatchRecord, batch_id, with_for_update=True)
        if batch is None:
            batch = ClockBatchRecord(id=batch_id, scope=scope, counts={})
            session.add(batch)
        elif batch.scope != scope:
            raise ValueError("Existing batch scope differs. Use another batch ID.")
        elif batch.complete:
            return {"complete": True, **batch.counts}
        # Reflect just the storage columns, without ORM onupdate or a payload transformation.
        source = sa.Table(
            table, sa.MetaData(), autoload_with=session.connection(), resolve_fks=False
        )
        keys = tuple(source.primary_key)
        raw = source.c[field]
        shadow = source.c[f"{field}_utc"]
        version = sa.literal_column("xmin::text")
        query = sa.select(*keys, raw, shadow, version.label("clock_version")).order_by(*keys)
        if batch.checkpoint:
            query = query.where(sa.tuple_(*keys) > sa.tuple_(*batch.checkpoint))
        rows = session.execute(query.limit(limit)).mappings().all()
        counts = Counter(batch.counts)
        for row in rows:
            clock = row[field]
            identity = {key.name: row[key.name] for key in keys}
            batch.checkpoint = list(identity.values())
            if clock is None:
                counts["source_null"] += 1
                continue
            if not start <= clock < end:
                counts["outside_range"] += 1
                continue
            if row[shadow.name] is not None:
                counts["already_resolved"] += 1
                continue
            options = candidates(clock, zone)
            if len(options) != 1:
                counts["unresolved"] += 1
                continue
            instant = options.pop()
            update = source.update().where(
                *(key == identity[key.name] for key in keys),
                raw == clock,
                shadow.is_(None),
                version == row["clock_version"],
            )
            if table == "project_schedule_runs":
                # Only the audited operator route may resolve an active chain under lock.
                update = update.where(source.c.finished_at.is_not(None))
            changed = session.execute(update.values({shadow: instant})).rowcount
            if not changed:
                counts["changed_or_active"] += 1
                continue
            session.add(
                ClockResolutionRecord(
                    batch_id=batch_id,
                    source_table=table,
                    row_key=identity,
                    field_name=field,
                    fingerprint=clock_fingerprint(identity, field, clock, row["clock_version"]),
                    source_zone=zone,
                    actor=actor,
                    evidence=evidence,
                    instant=instant,
                )
            )
            counts["resolved"] += 1
        batch.counts = dict(counts)
        batch.complete = len(rows) < limit
        return {"complete": batch.complete, **batch.counts}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="Count unknowns, active holds and valid indexes")
    commands.add_parser("indexes", help="Build the read indexes concurrently after migration")
    copy = commands.add_parser("backfill", help="Resolve only a verified, single-writer cohort")
    copy.add_argument("--table", required=True, choices=tuple(EVENT_CLOCKS))
    for arg in ("batch-id", "field", "zone", "actor", "evidence"):
        copy.add_argument("--" + arg, required=True)
    copy.add_argument("--start", type=datetime.fromisoformat, required=True)
    copy.add_argument("--end", type=datetime.fromisoformat, required=True)
    copy.add_argument("--limit", type=int, default=200)
    copy.add_argument("--steps", type=int, default=1, help="Number of bounded transactions")
    copy.add_argument("--pause-ms", type=int, default=250)
    copy.add_argument(
        "--verified-cohort",
        action="store_true",
        required=True,
        help="Every writer used the stated zone over this complete raw time range",
    )
    args = parser.parse_args()
    from src.db import engine

    if args.command == "indexes":
        create_indexes(engine)
    elif args.command == "status":
        sys.stdout.write(json.dumps(status(engine), indent=2) + "\n")
    else:
        if args.steps <= 0 or args.pause_ms < 0:
            parser.error("Use positive --steps and a non-negative delay")
        for i in range(args.steps):
            if i:
                time.sleep(args.pause_ms / 1000)
            page = backfill(
                engine,
                batch_id=args.batch_id,
                table=args.table,
                field=args.field,
                zone=args.zone,
                actor=args.actor,
                evidence=args.evidence,
                start=args.start,
                end=args.end,
                limit=args.limit,
            )
            sys.stdout.write(json.dumps(page) + "\n")
            sys.stdout.flush()
            if page["complete"]:
                break


if __name__ == "__main__":
    main()
