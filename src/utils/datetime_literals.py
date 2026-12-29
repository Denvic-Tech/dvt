"""Versioned, opt-in interpretation shared by filter and replacement literals."""

import re
from datetime import date
from typing import Literal

import numpy as np
import pandas as pd
import pyarrow as pa
from pydantic import BaseModel, ConfigDict, model_validator

from core.time_zones import validate_time_zone, zone_info

# The opt-in policy must not let pandas fill missing date components from the
# worker's clock, interpret relative dates, or silently truncate extra digits.
_ISO_LITERAL = re.compile(
    r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?"
    r"(?:[Zz]|[+-](?:[01]\d|2[0-3]):?[0-5]\d)?)?"
)


class DateTimePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[2]
    mode: Literal["strict", "source_zone", "keep_wall"]
    source_zone: str | None = None

    @model_validator(mode="after")
    def check_source(self):
        if self.mode == "source_zone":
            self.source_zone = validate_time_zone(self.source_zone)
        elif self.source_zone is not None:
            raise ValueError("source_zone is only valid in source_zone mode")
        return self


def _localize(value: pd.Timestamp, zone) -> pd.Timestamp:
    result = value.tz_localize(zone, ambiguous="NaT", nonexistent="NaT")
    if pd.isna(result):
        raise ValueError("Ambiguous or nonexistent local time. Supply an explicit offset.")
    return result


def coerce_datetime_literal(value, dtype, policy: DateTimePolicy) -> pd.Timestamp | date | None:
    """Preserve precision, compare instants when both sides are aware, reject unsafe guessing."""
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not _ISO_LITERAL.fullmatch(value):
            raise ValueError("Use a complete ISO date or datetime with up to nine fractional digits")
    elif not isinstance(value, (date, np.datetime64)):
        raise TypeError("Use an ISO datetime instead of a number with an unknown epoch unit")
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp):
        raise ValueError("Use explicit NULL for a missing datetime")
    arrow = getattr(dtype, "pyarrow_dtype", None)
    if arrow is not None and pa.types.is_date(arrow):
        if timestamp.tz is not None or timestamp != timestamp.normalize():
            raise ValueError("Use a date without an offset or time in a calendar date column")
        return timestamp.date()
    zone = getattr(dtype, "tz", None) or getattr(arrow, "tz", None)
    if timestamp.tz is None and zone is None:
        return timestamp
    if timestamp.tz is not None and zone is not None:
        return timestamp.tz_convert(zone)
    return _coerce_mixed(timestamp, zone, policy)


def fits_datetime_column(value: pd.Timestamp | date | None, dtype) -> bool:
    """Check precision before pandas/Arrow cast literals to the column's storage unit."""
    if not isinstance(value, pd.Timestamp):
        return True
    if isinstance(dtype, pd.ArrowDtype):
        unit = dtype.pyarrow_dtype.unit
    elif isinstance(dtype, pd.DatetimeTZDtype):
        unit = dtype.unit
    else:
        unit = np.datetime_data(dtype)[0]
    try:
        value.as_unit(unit, round_ok=False)
    except (ValueError, OverflowError):
        return False
    return True


def _coerce_mixed(timestamp: pd.Timestamp, zone, policy: DateTimePolicy) -> pd.Timestamp:
    if policy.mode == "strict":
        raise ValueError("Mixed datetime awareness. Choose source_zone or keep_wall explicitly.")
    if policy.mode == "keep_wall":
        return timestamp.tz_localize(None) if zone is None else _localize(timestamp, zone)
    source = zone_info(policy.source_zone)
    if zone is not None:
        return _localize(timestamp, source).tz_convert(zone)
    wall = timestamp.tz_convert(source).tz_localize(None)
    # A naive column cannot distinguish the two occurrences of a repeated reading.
    _localize(wall, source)
    return wall
