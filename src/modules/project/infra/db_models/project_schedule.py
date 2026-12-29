from datetime import datetime
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy import CheckConstraint, Column, Enum as SAEnum
from sqlmodel import Field, SQLModel

from src.enums import RetryBackoff
from src.models.mixins import TimestampedModel
from src.pipeline.execution_mode import PipelineExecutionMode


class ProjectScheduleRecord(TimestampedModel, SQLModel, table=True):
    __tablename__ = "project_schedules"

    id: str | None = Field(default_factory=lambda: str(uuid4()), primary_key=True)
    project_id: str = Field(
        foreign_key="projects.id",
        nullable=False,
        unique=True,
        index=True,
        description="ID проекта, для которого хранится расписание",
    )
    scheduled_by_user_id: str | None = Field(
        default=None,
        foreign_key="users.id",
        nullable=True,
        index=True,
        description="ID пользователя, который последним сохранил расписание",
    )
    cron: str = Field(nullable=False, description="CRON выражение для запуска проекта")
    time_zone: str = Field(default="UTC", sa_column_kwargs={"server_default": "UTC"})
    row_version: int = Field(default=1, sa_column_kwargs={"server_default": "1"})
    rule_revision: int = Field(default=1, sa_column_kwargs={"server_default": "1"})
    next_planned_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    last_planned_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    pending_gaps: list[str] | None = Field(default=None, sa_type=sa.JSON)
    calendar_version: str | None = None
    suspension_reason: str | None = None
    suspended_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    disabled: bool = Field(default=False, nullable=False, description="Отключено ли расписание")
    mode: PipelineExecutionMode = Field(
        default=PipelineExecutionMode.FULL,
        sa_column=Column(
            SAEnum(PipelineExecutionMode, name="project_schedule_exec_mode", native_enum=False),
            nullable=False,
            default=PipelineExecutionMode.FULL,
        ),
    )
    force_exec: bool = Field(default=False, nullable=False)
    max_retries: int = Field(default=0, nullable=False, ge=0, le=10)
    retry_delay_seconds: int = Field(default=60, nullable=False, ge=1, le=86400)
    retry_backoff: RetryBackoff = Field(
        default=RetryBackoff.FIXED,
        sa_column=Column(
            SAEnum(RetryBackoff, name="project_schedule_retry_backoff", native_enum=False),
            nullable=False,
            default=RetryBackoff.FIXED,
        ),
    )
    retry_max_delay_seconds: int = Field(default=3600, nullable=False, ge=1, le=86400)

    __table_args__ = (
        CheckConstraint(
            "max_retries BETWEEN 0 AND 10",
            name="check_project_schedules_max_retries",
        ),
        CheckConstraint(
            "retry_delay_seconds BETWEEN 1 AND 86400",
            name="check_project_schedules_retry_delay",
        ),
        CheckConstraint(
            "retry_max_delay_seconds BETWEEN 1 AND 86400",
            name="check_project_schedules_retry_max_delay",
        ),
    )


class ScheduleOccurrenceRecord(SQLModel, table=True):
    """Immutable rule snapshot. History survives deletion of a schedule and its chains."""
    __tablename__ = "project_schedule_occurrences"

    id: str = Field(default_factory=lambda: str(uuid4()), primary_key=True)
    schedule_id: str
    rule_revision: int
    cron: str
    time_zone: str
    local_slot: str
    offset_seconds: int | None = None
    planned_at: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    observed_at: datetime = Field(sa_type=sa.DateTime(timezone=True))
    disposition: str
    run_id: str | None = Field(default=None, unique=True)
    skipped_until: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    operator_id: str | None = None
    reason: str | None = None

    __table_args__ = (
        sa.UniqueConstraint("schedule_id", "rule_revision", "local_slot", name="uq_schedule_civil_slot"),
        sa.Index("ix_schedule_occurrences_observed", "observed_at"),
        sa.Index("ix_schedule_occurrences_history", "schedule_id", "observed_at"),
    )
