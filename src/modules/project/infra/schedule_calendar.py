"""Use APScheduler for its five-field grammar only. UTC is a neutral label axis."""
import hashlib
import json
from datetime import UTC, datetime, timedelta

from apscheduler import __version__ as scheduler_version
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.cron.expressions import (
    LastDayOfMonthExpression,
    MonthRangeExpression,
    WeekdayRangeExpression,
)

from core.time_zones import time_zone_rules_version, validate_time_zone, zone_info

from src.modules.project.domain.calendar import CalendarSlot, Forecast, resolve_slot
from src.schemas.internal.project_scheduler import (
    ScheduleForecastItem,
    SchedulePreviewRequest,
    SchedulePreviewResponse,
)


def calculation_version() -> str:
    return f"civil-v1/{scheduler_version}/{time_zone_rules_version()}"


def normalize_cron(cron: str) -> str:
    # The input limit belongs to the v2 API. Existing five-field rules may
    # contain long explicit lists and must continue to execute unchanged.
    return " ".join(cron.split())


def has_ignored_suffix(cron: str) -> bool:
    """APScheduler 3.x accepts a prefix for named parts (e.g. MON-FRI/2 runs every weekday)."""
    patterns = (LastDayOfMonthExpression, MonthRangeExpression, WeekdayRangeExpression)
    for field, compiler in zip(cron.split()[2:], patterns, strict=False):
        for part in field.split(","):
            match = compiler.value_re.match(part)
            if match and match.end() != len(part):
                return True
    return False


def forecast(cron: str, time_zone: str, after: datetime, count: int = 3) -> Forecast:
    """Find strictly future slots. Include leap days with weekday constraints."""
    if after.utcoffset() is None or not 1 <= count <= 10:
        raise ValueError("An aware cursor and 1 to 10 dates are required")
    zone = zone_info(time_zone)
    trigger = CronTrigger.from_crontab(normalize_cron(cron), timezone=UTC)
    # No offset rules on the label axis. Bound impossibilities such as 31 February.
    cursor = after.astimezone(UTC)
    label = cursor.astimezone(zone).replace(tzinfo=UTC) + timedelta(microseconds=1)
    trigger.end_date = label + timedelta(days=366 * 400)
    found, skipped = [], []
    # A lost calendar day may consume 1440 cron labels. Never iterate indefinitely.
    for _ in range(2048):
        candidate = trigger.get_next_fire_time(None, label)
        if candidate is None:
            raise ValueError("No matching occurrence in the Gregorian 400-year cycle")
        label = candidate + timedelta(minutes=1)
        civil = candidate.replace(tzinfo=None)
        slot = resolve_slot(civil, zone)
        if slot is None:
            skipped.append(civil)
        elif slot.planned_at > cursor:
            found.append(slot)
            cursor = slot.planned_at
            if len(found) == count:
                return Forecast(tuple(found), tuple(skipped))
    raise ValueError("Schedule search exhausted the civil slot limit")


def _item(slot: CalendarSlot) -> ScheduleForecastItem:
    return ScheduleForecastItem(
        planned_at=slot.planned_at,
        local_time=slot.local_time.isoformat(),
        offset_seconds=slot.offset_seconds,
        ambiguous=slot.ambiguous,
    )


def _transitions(zone, start: datetime):
    """Inspect the coming year for exceptional dates even for every-minute rules."""
    left = start.astimezone(UTC).replace(second=0, microsecond=0)
    for _ in range(370):
        right = left + timedelta(days=1)
        offset = left.astimezone(zone).utcoffset()
        if right.astimezone(zone).utcoffset() != offset:
            lo, hi = left, right
            while hi - lo > timedelta(minutes=1):
                middle = lo + timedelta(minutes=(hi - lo) // timedelta(minutes=2))
                if middle.astimezone(zone).utcoffset() == offset:
                    lo = middle
                else:
                    hi = middle
            yield hi, hi.astimezone(zone).utcoffset() - offset
        left = right


def preview(
    request: SchedulePreviewRequest, now: datetime, *, existing_rule: bool = False,
) -> SchedulePreviewResponse:
    cron = normalize_cron(request.cron)
    if not existing_rule and has_ignored_suffix(cron):
        raise ValueError("Unsupported suffix on a named cron field. Use numeric ranges for steps.")
    name = validate_time_zone(request.time_zone)
    result = forecast(cron, name, now)
    slots = [_item(slot) for slot in result.next_runs]
    skipped = {item.isoformat(timespec="minutes") for item in result.skipped_slots}
    repeated = {item.label for item in result.next_runs if item.ambiguous}
    seasonal = None
    if name != "UTC":
        for transition, delta in _transitions(zone_info(name), now):
            boundary = transition + min(delta, timedelta()) - timedelta(seconds=1)
            sample = forecast(cron, name, max(boundary, now), count=1)
            skipped.update(item.isoformat(timespec="minutes") for item in sample.skipped_slots)
            item = sample.next_runs[0]
            # The first occurrence of every repeated minute still uses the old
            # offset. Report all matching labels and sample the new offset after
            # the fold, even when the next three dates are months away from it.
            while item.ambiguous and item.planned_at < transition:
                repeated.add(item.label)
                item = forecast(cron, name, item.planned_at, count=1).next_runs[0]
            if (
                seasonal is None and item.offset_seconds != slots[0].offset_seconds
                and item.planned_at > slots[-1].planned_at
            ):
                seasonal = _item(item)
    version = calculation_version()
    # Optimistic preview fingerprint, not a credential. Recompute under lock.
    fingerprint = json.dumps([
        request.project_id, cron, name, request.instance_revision, version,
        [item.planned_at.isoformat() for item in slots],
    ]).encode()
    return SchedulePreviewResponse(
        project_id=request.project_id,
        cron=cron,
        time_zone=name,
        instance_revision=request.instance_revision,
        next_runs=slots,
        skipped_slots=sorted(skipped),
        repeated_slots=sorted(repeated),
        seasonal_example=seasonal,
        calculation_version=version,
        preview_token=hashlib.sha256(fingerprint).hexdigest(),
    )
