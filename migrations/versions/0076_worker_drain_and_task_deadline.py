"""Keep worker reconfiguration separate from maintenance and persist task deadlines."""

import sqlalchemy as sa
from alembic import op

revision = "0076"
down_revision = "0075"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Fresh installations may already have tables from current SQLModel metadata.
    inspector = sa.inspect(op.get_bind())
    gate = "task_admission_control"
    columns = {column["name"] for column in inspector.get_columns(gate)}
    if "worker_operation_id" not in columns:
        op.add_column(gate, sa.Column("worker_operation_id", sa.Uuid()))
    if "worker_frozen" not in columns:
        op.add_column(
            gate, sa.Column("worker_frozen", sa.Boolean(), nullable=False, server_default=sa.false())
        )
    if "deadline_at" not in {column["name"] for column in inspector.get_columns("tasks")}:
        op.add_column("tasks", sa.Column("deadline_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("tasks", "deadline_at")
    op.drop_column("task_admission_control", "worker_frozen")
    op.drop_column("task_admission_control", "worker_operation_id")
