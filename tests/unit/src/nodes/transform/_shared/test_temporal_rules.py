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
