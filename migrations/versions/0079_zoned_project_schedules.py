"""Add civil schedule rules and durable occurrence claims without rewriting history."""
import sqlalchemy as sa
from alembic import op

revision = "0079"
down_revision = "0078"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    schema = sa.inspect(db)
    names = {column["name"] for column in schema.get_columns("project_schedules")}
    for column in (
        sa.Column("time_zone", sa.String(), nullable=False, server_default="UTC"),
        sa.Column("row_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("rule_revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("next_planned_at", sa.DateTime(timezone=True)),
        sa.Column("last_planned_at", sa.DateTime(timezone=True)),
        sa.Column("pending_gaps", sa.JSON()),
        sa.Column("calendar_version", sa.String()),
        sa.Column("suspension_reason", sa.String()),
        sa.Column("suspended_at", sa.DateTime(timezone=True)),
    ):
        if column.name not in names:
            op.add_column("project_schedules", column)
    if db.dialect.name == "postgresql":
        op.execute("ALTER TABLE project_schedules DROP CONSTRAINT IF EXISTS ck_schedule_legacy_safe")
    if not schema.has_table("project_schedule_occurrences"):
        op.create_table(
            "project_schedule_occurrences",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("schedule_id", sa.String(), nullable=False),
            sa.Column("rule_revision", sa.Integer(), nullable=False),
            sa.Column("cron", sa.String(), nullable=False),
            sa.Column("time_zone", sa.String(), nullable=False),
            sa.Column("local_slot", sa.String(), nullable=False),
            sa.Column("offset_seconds", sa.Integer()),
            sa.Column("planned_at", sa.DateTime(timezone=True)),
            sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("disposition", sa.String(), nullable=False),
            sa.Column("run_id", sa.String(), unique=True),
            sa.Column("skipped_until", sa.DateTime(timezone=True)),
            sa.Column("operator_id", sa.String()),
            sa.Column("reason", sa.String()),
            sa.UniqueConstraint("schedule_id", "rule_revision", "local_slot", name="uq_schedule_civil_slot"),
        )
        op.create_index("ix_schedule_occurrences_observed", "project_schedule_occurrences", ["observed_at"])
        op.create_index(
            "ix_schedule_occurrences_history", "project_schedule_occurrences", ["schedule_id", "observed_at"]
        )


def downgrade() -> None:
    # Schema-only downgrade compatibility. Managed downgrades must check for zoned
    # rows before the maintenance window. Keep snapshots and clocks for re-upgrade.
    op.execute(
        "UPDATE project_schedules SET disabled=true, row_version=row_version+1 "
        "WHERE NOT disabled AND (time_zone <> 'UTC' OR suspension_reason IS NOT NULL)"
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "ALTER TABLE project_schedules ADD CONSTRAINT ck_schedule_legacy_safe "
            "CHECK (disabled OR (time_zone='UTC' AND suspension_reason IS NULL)) NOT VALID"
        )
    # An old writer may subsequently change cron. Rebuild registrations on re-upgrade.
    op.execute(
        "UPDATE project_schedules SET calendar_version=NULL, next_planned_at=NULL, "
        "row_version=row_version+1 WHERE calendar_version IS NOT NULL"
    )
