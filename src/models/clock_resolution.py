"""Evidence retained when an original, unlabelled metadata timestamp is resolved."""

from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa
from sqlmodel import Field, SQLModel


class ClockResolutionRecord(SQLModel, table=True):
    __tablename__ = "event_clock_resolutions"

    id: str = Field(primary_key=True, default_factory=lambda: str(uuid4()))
    batch_id: str
    source_table: str
    row_key: dict[str, str] = Field(sa_type=sa.JSON)
    field_name: str
    fingerprint: str
    source_zone: str
    evidence: str
    actor: str
    resolved_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_type=sa.DateTime(timezone=True)
    )
    instant: datetime = Field(sa_type=sa.DateTime(timezone=True))


class ClockBatchRecord(SQLModel, table=True):
    __tablename__ = "event_clock_batches"

    id: str = Field(primary_key=True)
    scope: dict = Field(sa_type=sa.JSON)
    checkpoint: list | None = Field(default=None, sa_type=sa.JSON)
    counts: dict = Field(sa_type=sa.JSON)
    complete: bool = False
