from unittest.mock import Mock

import pandas as pd

from src.nodes.extract.read_queue_topic import node


def test_bad_queue_reading_is_counted_without_changing_legacy_values(monkeypatch):
    warning = Mock()
    monkeypatch.setattr(node.logger, "warning", warning)
    times = pd.Series(["2026-01-05T09:00:00Z", "bad input", None])
    result = node._parse_datetimes(times, "event")
    pd.testing.assert_series_equal(result, pd.to_datetime(times, errors="coerce"))
    warning.assert_called_once()
    assert warning.call_args.args[1:] == ("event", 1)
