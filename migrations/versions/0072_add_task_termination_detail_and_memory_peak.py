"""Add task termination detail and peak worker memory.

Revision ID: 0072
Revises: 0071
Create Date: 2026-12-03 00:00:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0072"
down_revision: Union[str, Sequence[str], None] = "0071"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "tasks"


def _new_columns() -> tuple[sa.Column, ...]:
    # Both columns are nullable: existing rows and rows written by previous binaries stay NULL.
    return (
        sa.Column("termination_detail", sa.JSON(), nullable=True),
        sa.Column("memory_peak_bytes", sa.BigInteger(), nullable=True),
    )


def _existing_columns() -> set[str]:
    return {item["name"] for item in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    existing = _existing_columns()
    for column in _new_columns():
        if column.name not in existing:
            op.add_column(_TABLE, column)


def downgrade() -> None:
    existing = _existing_columns()
    for column in reversed(_new_columns()):
        if column.name in existing:
            op.drop_column(_TABLE, column.name)
