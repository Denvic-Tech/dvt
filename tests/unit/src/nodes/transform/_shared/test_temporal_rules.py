from unittest.mock import patch

import dask.dataframe as dd
import pandas as pd
import pyarrow as pa
import pytest

from src.node_dsl.exceptions import NodeValidationError
from src.node_dsl.node_mixins.column_rules import apply_rules
from src.nodes.transform._shared.column_rules import OPERATIONS, DeltaParams, ReplaceParams
from src.nodes.transform.df_filter.node import FilterCondition, _evaluate_condition
from src.utils.datetime_literals import DateTimePolicy, coerce_datetime_literal

SOURCE = {"version": 2, "mode": "source_zone", "source_zone": "UTC"}
WALL = {"version": 2, "mode": "keep_wall"}


def frame(values):
    return dd.from_pandas(pd.DataFrame({"ts": pd.to_datetime(values)}), npartitions=1)


def operate(df, op, **params):
    rule = {"id": "rule", "selector": {"tokens": [{"kind": "all"}]}, "params": params}
    return apply_rules(df, [rule], OPERATIONS[op]).compute()["ts"]


def filtered(df, value, policy=None, operator="=="):
    condition = FilterCondition(
        left={"type": "column", "column": "ts"},
        operator=operator,
        right={"type": "literal", "value": value},
        datetime_policy=policy,
    )
    return _evaluate_condition(condition, df, set(), {"ts"}, {}).compute().tolist()


@pytest.mark.parametrize("policy,matched", [(SOURCE, 0), (WALL, 1)])
def test_filter_and_replace_have_opt_in_identical_clock_matches(policy, matched):
    df = frame(["2026-01-05 09:00", "2026-01-05 12:00"])
    literal = "2026-01-05T12:00:00+03:00"
    pairs = [{"old": literal, "new": None}]
    assert filtered(df, literal) == [True, False]
    assert operate(df, "replace", pairs=pairs).isna().tolist() == [False, True]
    mask = filtered(df, literal, policy)
    assert mask == [matched == 0, matched == 1]
    assert operate(df, "replace", pairs=pairs, datetime_policy=policy).isna().tolist() == mask
    assert filtered(df, [literal], policy, "isin") == mask


def test_aware_matching_null_membership_collisions_and_strict_mixing():
    df = frame(["2026-01-05T12:00+03:00", None])
    assert filtered(df, ["2026-01-05T09:00Z", None], SOURCE, "isin") == [True, True]
    assert filtered(df, "2026-01-05T09:00", SOURCE) == [True, False]
    with pytest.raises(ValueError, match="Mixed datetime"):
        filtered(df, "2026-01-05T09:00", {"version": 2, "mode": "strict"})
    with pytest.raises(NodeValidationError, match="collide"):
        operate(
            df,
            "replace",
            datetime_policy=SOURCE,
            pairs=[
                {"old": "2026-01-05T12:00:00+03:00", "new": None},
                {"old": "2026-01-05T09:00:00Z", "new": None},
            ],
        )
    with pytest.raises(ValueError, match="legacy replacement"):
        ReplaceParams(
            pairs=[{"old": "a", "new": "b"}], legacy_dictionary={"a": "b"}, datetime_policy=WALL
        )


@pytest.mark.parametrize("value", ["2026-03-29 02:30", "2026-10-25 02:30"])
def test_refuse_to_guess_a_gap_or_fold_and_report_nat(value):
    policy = DateTimePolicy(version=2, mode="source_zone", source_zone="Europe/Berlin")
    with pytest.raises(ValueError, match="Ambiguous or nonexistent"):
        coerce_datetime_literal(value, pd.DatetimeTZDtype(tz="UTC"), policy)
    with patch("src.nodes.transform._shared.column_operations.logger.info") as info:
        dates = operate(frame([value]), "timezone", timezone="Europe/Berlin", report_nat=True)
    assert dates.isna().all()
    assert info.call_args.args[-1] == 1


def test_calendar_and_elapsed_days_are_different_at_dst_and_week_is_civil():
    df = frame(["2026-03-28 11:00"])
    df = df.assign(ts=df.ts.dt.tz_localize("UTC").dt.tz_convert("Europe/Berlin"))
    wall = operate(df, "delta", days=1)
    elapsed = operate(df, "delta", days=1, basis="elapsed")
    assert wall.dt.hour.tolist() == [12] and elapsed.dt.hour.tolist() == [13]
    with pytest.raises(ValueError, match="years or months"):
        DeltaParams(years=1, basis="elapsed")
    # Civil week calculation must not subtract a UTC 24h multiple across the transition.
    week = operate(
        frame(["2026-03-29T22:01:00Z"]), "period", period="week", calendar_zone="Europe/Berlin"
    )
    assert week.iloc[0] == pd.Timestamp("2026-03-30")
    with pytest.raises(ValueError, match="Assign a source"):
        operate(frame(["2026-03-29 22:01"]), "period", period="day", calendar_zone="Europe/Berlin")


def test_arrow_calendar_dates_are_not_shifted_by_viewer_or_literal_zone():
    from datetime import date

    dtype = pd.ArrowDtype(pa.date32())
    policy = DateTimePolicy.model_validate(SOURCE)
    assert coerce_datetime_literal("2026-01-05", dtype, policy) == date(2026, 1, 5)
    with pytest.raises(ValueError, match="calendar date column"):
        coerce_datetime_literal("2026-01-05T00:00+03:00", dtype, policy)


@pytest.mark.parametrize("kind", [pa.date32(), pa.date64(), pa.timestamp("us", tz="UTC")])
def test_arrow_membership_handles_nulls_and_matches_replacement(kind):
    df = dd.from_pandas(
        pd.DataFrame({"ts": pd.Series([pd.Timestamp("2026-01-05"), None], dtype=pd.ArrowDtype(kind))}),
        npartitions=2,
    )
    assert filtered(df, ["2026-01-05", None], SOURCE, "isin") == [True, True]
    assert filtered(df, [None], SOURCE, "notin") == [True, False]
    assert operate(
        df, "replace", pairs=[{"old": None, "new": "2026-01-05"}], datetime_policy=SOURCE
    ).notna().all()


@pytest.mark.parametrize("arrow", [False, True])
@pytest.mark.parametrize("unit", ["us", "ns"])
def test_membership_and_replacement_never_round_to_a_different_instant(arrow, unit):
    dtype = (
        pd.ArrowDtype(pa.timestamp(unit, tz="UTC"))
        if arrow else pd.DatetimeTZDtype(unit=unit, tz="UTC")
    )
    first = "2026-01-05T00:00:00Z"
    next_ns = "2026-01-05T00:00:00.000000001Z"
    values = [pd.Timestamp(first), pd.Timestamp(next_ns) if unit == "ns" else None]
    df = dd.from_pandas(pd.DataFrame({"ts": pd.Series(values, dtype=dtype)}), npartitions=2)
    assert filtered(df, [next_ns], SOURCE, "isin") == filtered(df, next_ns, SOURCE)
    pairs = [{"old": first, "new": next_ns}]
    if unit == "ns":
        result = operate(df, "replace", pairs=pairs, datetime_policy=SOURCE)
        assert result.iloc[0] == pd.Timestamp(next_ns)
    else:
        with pytest.raises(NodeValidationError, match="represented exactly"):
            operate(df, "replace", pairs=pairs, datetime_policy=SOURCE)


@pytest.mark.parametrize("value", ["now", "10:30", "2026-02", "2026-01-05T12:00:00.1234567891Z"])
def test_opt_in_literal_cannot_depend_on_workers_date_or_lose_digits(value):
    with pytest.raises(ValueError, match="complete ISO"):
        filtered(frame(["2026-01-05"]), value, SOURCE)


def test_arrow_calendar_operations_keep_dst_and_nulls():
    dates = pd.Series(
        [pd.Timestamp("2026-03-28 12:00"), pd.Timestamp("2026-03-29 02:30"), None],
        dtype=pd.ArrowDtype(pa.timestamp("us")),
    )
    df = dd.from_pandas(pd.DataFrame({"ts": dates}), npartitions=2)
    local = operate(df, "timezone", timezone="Europe/Berlin", report_nat=True)
    assert local.isna().tolist() == [False, True, True]
    aware = local.astype(pd.ArrowDtype(pa.timestamp("us", tz="Europe/Berlin")))
    df = dd.from_pandas(pd.DataFrame({"ts": aware}), npartitions=2)
    assert operate(df, "delta", days=1).iloc[0].hour == 12
    assert operate(df, "delta", days=1, basis="elapsed").iloc[0].hour == 13
    month = operate(df, "period", period="month", calendar_zone="Europe/Berlin")
    assert month.iloc[0] == pd.Timestamp("2026-03-01")
    assert month.isna().tolist() == [False, True, True]


def test_migrated_timezone_and_period_rules_keep_arrow_outputs():
    dtype = pd.ArrowDtype(pa.timestamp("us", tz="Europe/Berlin"))
    dates = pd.Series([pd.Timestamp("2026-03-28 12:00"), None], dtype=dtype)
    df = dd.from_pandas(pd.DataFrame({"ts": dates}), npartitions=1)
    for op, params, expected in (
        ("timezone", {"timezone": "UTC"}, dates.dt.tz_convert("UTC")),
        ("period", {"period": "day"}, dates.dt.floor("D").dt.tz_localize(None)),
    ):
        rule = {
            "id": "old", "compatibility": "v1",
            "selector": {"tokens": [{"kind": "all"}]}, "params": params,
        }
        actual = apply_rules(df, [rule], OPERATIONS[op]).compute()["ts"]
        pd.testing.assert_series_equal(actual, expected.rename("ts"))
