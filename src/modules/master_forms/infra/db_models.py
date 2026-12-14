from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlmodel import Field, SQLModel

from src.models.sa_types import JSONBCompat


class MasterFormRecord(SQLModel, table=True):
    __tablename__ = "master_forms"

    id: str = Field(primary_key=True)
    organization_id: str = Field(foreign_key="organizations.id", nullable=False, index=True)
    created_by_user_id: str = Field(foreign_key="users.id", nullable=False)
    name: str = Field(max_length=255, nullable=False, index=True)
    description: str | None = Field(default=None, sa_type=sa.Text)
    active_version_number: int | None = Field(default=None)
    latest_version_number: int = Field(
        default=1, nullable=False, sa_column_kwargs={"server_default": sa.text("1")}
    )
    populate_mode: str = Field(
        default="MANUAL",
        max_length=32,
        nullable=False,
        sa_column_kwargs={"server_default": "MANUAL"},
    )
    storage_kind: str = Field(
        default="INTERNAL_DB",
        max_length=32,
        nullable=False,
        sa_column_kwargs={"server_default": "INTERNAL_DB"},
    )
    storage_connection_id: str | None = Field(default=None)
    created_at: datetime = Field(sa_type=sa.DateTime(timezone=True), nullable=False)
    updated_at: datetime = Field(sa_type=sa.DateTime(timezone=True), nullable=False)
    deleted_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))


class MasterFormVersionRecord(SQLModel, table=True):
    __tablename__ = "master_form_versions"

    id: str = Field(primary_key=True)
    form_id: str = Field(
        foreign_key="master_forms.id", ondelete="CASCADE", nullable=False, index=True
    )
    version_number: int = Field(nullable=False)
    version_tag: str | None = Field(default=None, max_length=128)
    status: str = Field(max_length=32, nullable=False)
    based_on_version_number: int | None = Field(default=None)
    schema_snapshot: dict[str, Any] = Field(sa_column=sa.Column(JSONBCompat, nullable=False))
    schema_rev: int = Field(
        default=1, nullable=False, sa_column_kwargs={"server_default": sa.text("1")}
    )
    data_rev: int = Field(
        default=1, nullable=False, sa_column_kwargs={"server_default": sa.text("1")}
    )
    created_by_user_id: str = Field(foreign_key="users.id", nullable=False)
    created_at: datetime = Field(sa_type=sa.DateTime(timezone=True), nullable=False)
    updated_at: datetime = Field(sa_type=sa.DateTime(timezone=True), nullable=False)
    published_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))

    __table_args__ = (
        sa.UniqueConstraint("form_id", "version_number", name="uq_master_form_versions_form_ver"),
    )


class MasterFormRowRevisionRecord(SQLModel, table=True):
    __tablename__ = "master_form_row_revisions"

    id: str = Field(primary_key=True)
    form_id: str = Field(foreign_key="master_forms.id", ondelete="CASCADE", nullable=False)
    row_id: str = Field(nullable=False)
    valid_from_ver: int = Field(nullable=False)
    valid_to_ver: int | None = Field(default=None)
    sort_key: float = Field(nullable=False)
    row_rev: int = Field(
        default=1, nullable=False, sa_column_kwargs={"server_default": sa.text("1")}
    )
    is_deleted: bool = Field(
        default=False, nullable=False, sa_column_kwargs={"server_default": sa.false()}
    )
    values_by_field_id: dict[str, Any] = Field(sa_column=sa.Column(JSONBCompat, nullable=False))
    updated_by_user_id: str | None = Field(default=None)
    updated_at: datetime = Field(sa_type=sa.DateTime(timezone=True), nullable=False)

    __table_args__ = (
        sa.UniqueConstraint(
            "form_id", "row_id", "valid_from_ver", name="uq_master_form_row_rev_start"
        ),
        sa.Index("ix_master_form_row_rev_lookup", "form_id", "valid_to_ver", "valid_from_ver"),
    )


class MasterFormWorkspaceRecord(SQLModel, table=True):
    __tablename__ = "master_form_workspaces"

    form_id: str = Field(foreign_key="master_forms.id", ondelete="CASCADE", primary_key=True)
    user_id: str = Field(foreign_key="users.id", ondelete="CASCADE", primary_key=True)
    session_id: str | None = Field(default=None, max_length=64)
    expires_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    scratch: dict[str, Any] | None = Field(default=None, sa_column=sa.Column(JSONBCompat))
