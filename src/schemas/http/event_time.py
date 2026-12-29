"""Event-only projections. Civil data in node inputs and form rows never passes here."""

from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, WithJsonSchema, model_validator

# Existing API fields retain their old textual representation for unverified rows.
# Distinguish that representation in OpenAPI so strict generated clients accept it.
EventTime = Annotated[
    datetime,
    WithJsonSchema(
        {
            "anyOf": [
                {"type": "string", "format": "date-time"},
                {"type": "string", "pattern": r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?$"},
            ]
        }
    ),
]


def event_time(record, field: str) -> datetime | None:
    shadow = getattr(record, field + "_utc", None)
    if isinstance(shadow, datetime):
        # SQLite drops timezone information from the explicitly UTC shadow.
        return shadow.replace(tzinfo=UTC) if shadow.tzinfo is None else shadow.astimezone(UTC)
    return getattr(record, field, None)


def event_payload(record, **options) -> dict:
    data = record.model_dump(**options)
    for field in ("created_at", "updated_at", "installed_at"):
        if field in data:
            data[field] = event_time(record, field)
    return data


class UnknownClock(BaseModel):
    status: Literal["unknown"] = "unknown"
    raw: str
    instant: None = None


class EventRead(BaseModel):
    unresolved_times: dict[str, UnknownClock] = Field(
        default_factory=dict, exclude_if=lambda v: not v
    )

    @model_validator(mode="before")
    @classmethod
    def project_clocks(cls, value):
        if hasattr(value, "created_at_utc") and hasattr(value, "model_dump"):
            return event_payload(value)
        return value

    @model_validator(mode="after")
    def label_unknown(self):
        for field in (
            "created_at",
            "updated_at",
            "installed_at",
            "next_retry_at",
            "started_at",
            "finished_at",
        ):
            value = getattr(self, field, None)
            if isinstance(value, datetime) and value.utcoffset() is None:
                self.unresolved_times[field] = UnknownClock(raw=value.isoformat())
        return self
