from datetime import datetime

import sqlalchemy as sa
from sqlmodel import Field, SQLModel


class AgentSkillBundleRecord(SQLModel, table=True):
    """The skill bundle archive kept for one source; its skills are parsed from it on read."""

    __tablename__ = "agent_skill_bundles"

    source: str = Field(sa_column=sa.Column(sa.String(length=32), primary_key=True))
    archive: bytes = Field(sa_column=sa.Column(sa.LargeBinary(), nullable=False))
    sha256: str = Field(sa_column=sa.Column(sa.String(length=64), nullable=False))
    file_name: str | None = Field(default=None, sa_column=sa.Column(sa.Text(), nullable=True))
    received_at: datetime = Field(sa_column=sa.Column(sa.DateTime(timezone=True), nullable=False))
    # A plain user ID, as `app_setting_values.updated_by`: it stays after the user is deleted.
    received_by_user_id: str | None = Field(
        default=None, sa_column=sa.Column(sa.String(), nullable=True)
    )
