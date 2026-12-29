"""Operation schemas and adapters for built-in column transformations."""

import re
from functools import partial
from typing import Any, Literal

import pandas as pd
from pydantic import Field, model_validator

from core.time_zones import validate_time_zone

from src.node_dsl.node_mixins.column_rules import ColumnRuleOperation, RuleModel
from src.utils.datetime_literals import DateTimePolicy

from .column_operations import transform_column


class Replacement(RuleModel):
    old: str | int | float | bool | None
    new: str | int | float | bool | None


class ReplaceParams(RuleModel):
    pairs: list[Replacement] = Field(min_length=1)
    legacy_dictionary: dict[str, Any] | None = None
    datetime_policy: DateTimePolicy | None = None

    @model_validator(mode="after")
    def unique_keys(self):
        if self.legacy_dictionary is not None and self.datetime_policy is not None:
            raise ValueError("Convert the legacy replacement dictionary to explicit pairs first")
        keys = [(type(pair.old).__name__, pair.old) for pair in self.pairs]
        if len(keys) != len(set(keys)):
            raise ValueError("Duplicate replacement keys")
        return self


class RegexParams(RuleModel):
    pattern: str = Field(min_length=1)
    replacement: str = ""

    @model_validator(mode="after")
    def valid_regex(self):
        compiled = re.compile(self.pattern)
        compiled.sub(self.replacement, "")
        return self


class TimezoneParams(RuleModel):
    timezone: str = "Europe/Moscow"
    report_nat: bool = False

    @model_validator(mode="after")
    def valid_timezone(self):
        pd.Timestamp("2026-01-01").tz_localize(self.timezone)
        return self


class PeriodParams(RuleModel):
    calendar_zone: str | None = None
    period: Literal["month", "week", "year", "day", "hour", "minute", "second"] = "month"


    @model_validator(mode="after")
    def valid_calendar_zone(self):
        if self.calendar_zone is not None:
            self.calendar_zone = validate_time_zone(self.calendar_zone)
        return self


class DeltaParams(RuleModel):
    years: int = 0
    months: int = 0
    days: int = 0
    hours: int = 0
    minutes: int = 0
    seconds: int = 0
    basis: Literal["calendar", "elapsed"] = "calendar"

    @model_validator(mode="after")
    def elapsed_units(self):
        if self.basis == "elapsed" and (self.years or self.months):
            raise ValueError("Elapsed offsets cannot contain years or months")
        return self


class SplitParams(RuleModel):
    delimiter: str = Field(min_length=1)
    max_splits: int = Field(default=1, ge=1, le=1000)
    drop_source: bool = False


class ExpressionParams(RuleModel):
    expression: str = Field(min_length=1)


PARAM_MODELS = {
    "replace": ReplaceParams,
    "regex": RegexParams,
    "timezone": TimezoneParams,
    "period": PeriodParams,
    "delta": DeltaParams,
    "split": SplitParams,
    "expression": ExpressionParams,
}


def split_targets(source, params):
    return [f"{source}_{index + 1}" for index in range(params.max_splits + 1)]


OPERATIONS = {
    name: ColumnRuleOperation(
        params_model=model,
        transform=partial(transform_column, operation=name),
        compatible_kinds=("datetime",) if name == "delta" else (),
        compatibility_kinds=("datetime", "timedelta") if name == "delta" else (),
        expanded_targets=split_targets if name == "split" else None,
        drops_source=(lambda params: params.drop_source) if name == "split" else None,
    )
    for name, model in PARAM_MODELS.items()
}
