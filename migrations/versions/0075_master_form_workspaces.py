"""Keep each editor's temporary data separate from published Master Form rows."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0075"
down_revision = "0074"
branch_labels = None
depends_on = None

_TABLE = "master_form_workspaces"


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        op.create_table(
            _TABLE,
            sa.Column("form_id", sa.String(), sa.ForeignKey("master_forms.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("user_id", sa.String(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("session_id", sa.String(64)),
            sa.Column("expires_at", sa.DateTime(timezone=True)),
            sa.Column("scratch", sa.JSON().with_variant(postgresql.JSONB(), "postgresql")),
        )


def downgrade() -> None:
    # This is an additive table. Preserve private unsaved work across a rollback.
    pass
