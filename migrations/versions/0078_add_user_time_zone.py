"""Personal display preferences. Legacy NULL means follow the device."""

from alembic import op
import sqlalchemy as sa

revision = "0078"
down_revision = "0077"
branch_labels = None
depends_on = None

_CHECK = "ck_users_time_zone_pair"
_PAIR = """
(time_zone_mode IS NULL AND time_zone IS NULL) OR
(time_zone_mode IS NOT NULL AND (
    (time_zone_mode IN ('device', 'instance') AND time_zone IS NULL) OR
    (time_zone_mode = 'named' AND time_zone IS NOT NULL AND length(time_zone) > 0)
))
"""


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("users")}
    for name, size in (("time_zone_mode", 12), ("time_zone", 128)):
        if name not in columns:
            op.add_column("users", sa.Column(name, sa.String(size), nullable=True))
    if _CHECK not in {item["name"] for item in inspector.get_check_constraints("users")}:
        op.create_check_constraint(_CHECK, "users", _PAIR, postgresql_not_valid=True)


def downgrade() -> None:
    # Older clients omit both fields and their writes satisfy the constraint.
    # Retain selected names and the legacy NULL mode for a subsequent upgrade.
    pass
