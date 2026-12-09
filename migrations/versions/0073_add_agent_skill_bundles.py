"""ADD agent skill bundles

Revision ID: 0073
Revises: 0072
Create Date: 2026-12-04 00:00:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0073"
down_revision: Union[str, Sequence[str], None] = "0072"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "agent_skill_bundles"


def _has_table() -> bool:
    return sa.inspect(op.get_bind()).has_table(_TABLE)


def upgrade() -> None:
    # A new, empty table: nothing to migrate, and a repeated run finds it in place.
    if _has_table():
        return
    op.create_table(
        _TABLE,
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("archive", sa.LargeBinary(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("file_name", sa.Text(), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_by_user_id", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("source"),
    )


def downgrade() -> None:
    # The previous version does not know the table. An imported bundle is lost and has to be
    # uploaded again after the next upgrade; the bundled skills keep being served meanwhile.
    if _has_table():
        op.drop_table(_TABLE)
