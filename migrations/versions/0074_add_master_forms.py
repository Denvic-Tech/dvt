"""Add Master Forms, version snapshots, and version-interval row storage."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0074"
down_revision = "0073"
branch_labels = None
depends_on = None

_FORMS = "master_forms"
_VERSIONS = "master_form_versions"
_ROWS = "master_form_row_revisions"


def _has_table(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def _ensure_index(table: str, name: str, columns: list[str]) -> None:
    if not any(index["name"] == name for index in sa.inspect(op.get_bind()).get_indexes(table)):
        op.create_index(name, table, columns)


def upgrade() -> None:
    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    if not _has_table(_FORMS):
        op.create_table(
            _FORMS,
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column(
                "organization_id", sa.String(), sa.ForeignKey("organizations.id"), nullable=False
            ),
            sa.Column("created_by_user_id", sa.String(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("name", sa.String(255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("active_version_number", sa.Integer(), nullable=True),
            sa.Column("latest_version_number", sa.Integer(), server_default="1", nullable=False),
            sa.Column("populate_mode", sa.String(32), server_default="MANUAL", nullable=False),
            sa.Column("storage_kind", sa.String(32), server_default="INTERNAL_DB", nullable=False),
            sa.Column("storage_connection_id", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        )
    _ensure_index(_FORMS, "ix_master_forms_organization_id", ["organization_id"])
    _ensure_index(_FORMS, "ix_master_forms_name", ["name"])

    if not _has_table(_VERSIONS):
        op.create_table(
            _VERSIONS,
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column(
                "form_id",
                sa.String(),
                sa.ForeignKey(f"{_FORMS}.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("version_number", sa.Integer(), nullable=False),
            sa.Column("version_tag", sa.String(128), nullable=True),
            sa.Column("status", sa.String(32), nullable=False),
            sa.Column("based_on_version_number", sa.Integer(), nullable=True),
            sa.Column("schema_snapshot", json_type, nullable=False),
            sa.Column("schema_rev", sa.Integer(), server_default="1", nullable=False),
            sa.Column("data_rev", sa.Integer(), server_default="1", nullable=False),
            sa.Column("created_by_user_id", sa.String(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint(
                "form_id", "version_number", name="uq_master_form_versions_form_ver"
            ),
        )
    _ensure_index(_VERSIONS, "ix_master_form_versions_form_id", ["form_id"])

    if not _has_table(_ROWS):
        op.create_table(
            _ROWS,
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column(
                "form_id",
                sa.String(),
                sa.ForeignKey(f"{_FORMS}.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("row_id", sa.String(), nullable=False),
            sa.Column("valid_from_ver", sa.Integer(), nullable=False),
            sa.Column("valid_to_ver", sa.Integer(), nullable=True),
            sa.Column("sort_key", sa.Float(), nullable=False),
            sa.Column("row_rev", sa.Integer(), server_default="1", nullable=False),
            sa.Column("is_deleted", sa.Boolean(), server_default=sa.false(), nullable=False),
            sa.Column("values_by_field_id", json_type, nullable=False),
            sa.Column("updated_by_user_id", sa.String(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint(
                "form_id", "row_id", "valid_from_ver", name="uq_master_form_row_rev_start"
            ),
        )
    _ensure_index(
        _ROWS, "ix_master_form_row_rev_lookup", ["form_id", "valid_to_ver", "valid_from_ver"]
    )


def downgrade() -> None:
    for table in (_ROWS, _VERSIONS, _FORMS):
        if _has_table(table):
            op.drop_table(table)
