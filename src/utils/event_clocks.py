"""Resolve only evidenced clock readings. Never guess from a current local offset."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

from core.time_zones import zone_info


def event_time(record, field: str) -> datetime | None:
    shadow = getattr(record, field + "_utc", None)
    if isinstance(shadow, datetime):
        # SQLite drops timezone information from the explicitly UTC shadow.
        return shadow.replace(tzinfo=UTC) if shadow.tzinfo is None else shadow.astimezone(UTC)
    return getattr(record, field, None)


def candidates(raw: datetime, source_zone: str) -> set[datetime]:
    if raw.utcoffset() is not None:
        raise ValueError("Expected a local reading without a zone")
    zone = zone_info(source_zone)
    result = set()
    for fold in (0, 1):
        try:
            instant = raw.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            if instant.astimezone(zone).replace(tzinfo=None) == raw:
                result.add(instant)
        except OverflowError:
            # Out of range in UTC. Keep the original for review.
            continue
    return result


def clock_fingerprint(*values) -> str:
    raw = json.dumps(values, default=str, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()
