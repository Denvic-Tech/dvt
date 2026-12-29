"""Per-execution reference instant, also propagated by asyncio.to_thread."""
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timezone

from core.time_zones import zone_info

_clock: ContextVar[datetime | None] = ContextVar("dvt_run_instant", default=None)


@contextmanager
def bind_run_clock(instant: datetime | None) -> Iterator[None]:
    # Older scheduled jobs have no durable nominal timestamp. Do not infer it
    # from the worker's system clock or the current retry's queue timestamp.
    value = instant.astimezone(UTC) if instant is not None and instant.utcoffset() is not None else None
    token = _clock.set(value)
    try:
        yield
    finally:
        _clock.reset(token)


def inherited_run_instant() -> datetime | None:
    return _clock.get()


def planned_time() -> datetime:
    """The original scheduled instant or the queue instant of a manual root."""
    if (instant := _clock.get()) is None:
        raise ValueError("No known planned time in this execution context")
    return instant


def business_time(zone: str) -> datetime:
    """Project the same instant into a named zone. Preserve its offset for transport."""
    local = planned_time().astimezone(zone_info(zone))
    # ZoneInfo.from_file objects cannot be pickled by Dask. The expression
    # returns an offset-bearing snapshot of a single instant.
    return local.replace(tzinfo=timezone(local.utcoffset(), zone))
