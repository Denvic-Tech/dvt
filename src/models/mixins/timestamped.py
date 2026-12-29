from datetime import UTC, datetime

import sqlalchemy as sa
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


def event_time_field():
    """The original clock reading stays available until its provenance is known."""
    return Field(default=None, nullable=True, sa_type=sa.DateTime(timezone=True), exclude=True)


class TimestampedModel(SQLModel, table=False):
    """Metadata clocks, separate from dates and civil times in customer payloads."""

    created_at: datetime = Field(
        default_factory=_utcnow,
        nullable=False,
        description="Timestamp when the record was created",
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        nullable=False,
        sa_column_kwargs={"onupdate": _utcnow},
        description="Timestamp when the record was last updated",
    )
    created_at_utc: datetime | None = event_time_field()
    updated_at_utc: datetime | None = event_time_field()


# Explicit allowlist: never turn an unrelated *_at value in a graph into an instant.
EVENT_CLOCKS = {
    "logs": ("created_at",),
    "project_favorites": ("created_at",),
    "project_schedule_runs": (
        "created_at",
        "updated_at",
        "scheduled_at",
        "attempt_started_at",
        "next_retry_at",
        "finished_at",
    ),
    "extensions": ("created_at", "updated_at", "installed_at"),
    "connections_v1": ("created_at", "updated_at", "deleted_at"),
    **dict.fromkeys(
        (
            "projects",
            "project_schedules",
            "project_folders",
            "graph_nodes",
            "graph_edges",
            "subgraphs",
            "organizations",
            "queue_topics",
            "ai_analysis_requests",
            "dvt_service_file_objects",
        ),
        ("created_at", "updated_at"),
    ),
}


@sa.event.listens_for(SQLModel, "before_insert", propagate=True)
@sa.event.listens_for(SQLModel, "before_update", propagate=True)
def _pair_event_times(mapper: sa.orm.Mapper, _connection, target: SQLModel) -> None:
    """Pair ORM writes before flush. Revision 0077 also covers bulk SQL and old writers."""
    fields = EVENT_CLOCKS.get(mapper.local_table.name)
    if not fields or "created_at_utc" not in mapper.local_table.c:
        return
    state = sa.inspect(target)
    # Generate the pair from a single application clock even for implicit onupdate.
    if (
        state.persistent
        and isinstance(target, TimestampedModel)
        and not state.attrs.updated_at.history.has_changes()
        and state.session.is_modified(target, include_collections=False)
    ):
        target.updated_at = _utcnow()
    for field in fields:
        if state.persistent and not state.attrs[field].history.has_changes():
            continue
        value = getattr(target, field)
        if value is None:
            setattr(target, f"{field}_utc", None)
        elif value.utcoffset() is not None:
            setattr(target, f"{field}_utc", value.astimezone(UTC))
        elif state.persistent:
            # Unlabelled legacy edits must never retain the previous instant.
            setattr(target, f"{field}_utc", None)
