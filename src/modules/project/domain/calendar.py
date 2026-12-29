"""Civil labels identify run opportunities independently from callback times."""
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo


@dataclass(frozen=True, slots=True)
class CalendarSlot:
    planned_at: datetime
    local_time: datetime
    ambiguous: bool

    @property
    def offset_seconds(self) -> int:
        return int(self.local_time.utcoffset().total_seconds())

    @property
    def label(self) -> str:
        return self.local_time.replace(tzinfo=None).isoformat(timespec="minutes")


@dataclass(frozen=True, slots=True)
class Forecast:
    next_runs: tuple[CalendarSlot, ...]
    skipped_slots: tuple[datetime, ...]


def resolve_slot(label: datetime, zone: tzinfo) -> CalendarSlot | None:
    """Skip a gap, and resolve a fold before testing a cursor against it."""
    if label.tzinfo is not None:
        raise ValueError("Expected a civil label")
    candidates = set()
    for fold in (0, 1):
        instant = label.replace(tzinfo=zone, fold=fold).astimezone(UTC)
        if instant.astimezone(zone).replace(tzinfo=None) == label:
            candidates.add(instant)
    if not candidates:
        return None
    instant = min(candidates)
    return CalendarSlot(instant, instant.astimezone(zone), len(candidates) > 1)
