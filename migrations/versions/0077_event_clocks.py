"""Add reversible, evidence-based UTC event clocks without rewriting existing rows."""

import sqlalchemy as sa
from alembic import op

revision = "0077"
down_revision = "0076"
branch_labels = None
depends_on = None

# Frozen at revision 0077. db_connections is a legacy table with no active writer.
_CLOCKS = {
    "logs": ("created_at",),
    "project_favorites": ("created_at",),
    "project_schedule_runs": (
        "created_at",
        "updated_at",
        "scheduled_at",
        "attempt_started_at",
        "next_retry_at",
        "finished_at",
    ),
    "extensions": ("created_at", "updated_at", "installed_at"),
    "connections_v1": ("created_at", "updated_at", "deleted_at"),
    **dict.fromkeys(
        (
            "projects",
            "project_schedules",
            "project_folders",
            "graph_nodes",
            "graph_edges",
            "subgraphs",
            "organizations",
            "queue_topics",
            "ai_analysis_requests",
            "dvt_service_file_objects",
        ),
        ("created_at", "updated_at"),
    ),
}


def _pair(field: str) -> str:
    # Shadow-only edits by the backfill and hold resolver deliberately preserve the raw reading.
    # Old binaries know nothing about the shadow. Invalidate it atomically if its source changes.
    return f"""
    IF TG_OP = 'INSERT' OR NEW.{field} IS DISTINCT FROM OLD.{field} THEN
        IF NEW.{field} IS NULL THEN
            NEW.{field}_utc := NULL;
        ELSIF NEW.{field}_utc IS NOT NULL AND
              (TG_OP = 'INSERT' OR NEW.{field}_utc IS DISTINCT FROM OLD.{field}_utc) THEN
            NEW.{field} := NEW.{field}_utc AT TIME ZONE 'UTC';
        ELSIF current_setting('dvt.clock_writer', true) = 'utc_v1'
              AND current_setting('TimeZone') = 'UTC' THEN
            NEW.{field}_utc := NEW.{field} AT TIME ZONE 'UTC';
        ELSE
            NEW.{field}_utc := NULL;
        END IF;
    END IF;
    """


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    for table, fields in _CLOCKS.items():
        columns = {col["name"] for col in inspector.get_columns(table)}
        for field in fields:
            if f"{field}_utc" not in columns:
                op.add_column(table, sa.Column(f"{field}_utc", sa.DateTime(timezone=True)))
        if table == "project_schedule_runs" and "clock_hold_reason" not in columns:
            op.add_column(table, sa.Column("clock_hold_reason", sa.String()))
        if conn.dialect.name == "postgresql":
            # Generate direct field references instead of converting large log/graph rows to JSON.
            body = "".join(_pair(field) for field in fields)
            op.execute(f"""
                CREATE OR REPLACE FUNCTION dvt_clock_{table}() RETURNS trigger
                LANGUAGE plpgsql AS $clock$
                BEGIN
                    {body}
                    RETURN NEW;
                END;
                $clock$
            """)
            op.execute(f"DROP TRIGGER IF EXISTS dvt_event_clocks ON {table}")
            op.execute(f"""
                CREATE TRIGGER dvt_event_clocks BEFORE INSERT OR UPDATE ON {table}
                FOR EACH ROW EXECUTE FUNCTION dvt_clock_{table}()
            """)

    if not inspector.has_table("event_clock_resolutions"):
        op.create_table(
            "event_clock_resolutions",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("batch_id", sa.String(), nullable=False),
            sa.Column("source_table", sa.String(), nullable=False),
            sa.Column("row_key", sa.JSON(), nullable=False),
            sa.Column("field_name", sa.String(), nullable=False),
            sa.Column("fingerprint", sa.String(), nullable=False),
            sa.Column("source_zone", sa.String(), nullable=False),
            sa.Column("evidence", sa.String(), nullable=False),
            sa.Column("actor", sa.String(), nullable=False),
            sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("instant", sa.DateTime(timezone=True), nullable=False),
        )
    if not inspector.has_table("event_clock_batches"):
        op.create_table(
            "event_clock_batches",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("scope", sa.JSON(), nullable=False),
            sa.Column("checkpoint", sa.JSON(), nullable=True),
            sa.Column("counts", sa.JSON(), nullable=False),
            sa.Column("complete", sa.Boolean(), nullable=False),
        )


def downgrade() -> None:
    # The prior application ignores nullable columns. Preserve original data, the resolution
    # ledger and the invalidation triggers for old writes ahead of a later re-upgrade.
    pass
