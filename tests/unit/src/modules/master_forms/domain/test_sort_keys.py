import pytest

from src.modules.master_forms.domain.policies import SortKeyPolicy


def test_initial_keys_and_rebalance_leave_room_between_rows():
    assert SortKeyPolicy.initial_keys(3, start_after=300.5) == [1324.5, 2348.5, 3372.5]
    assert SortKeyPolicy.rebalance(3) == [1024.0, 2048.0, 3072.0]
    assert SortKeyPolicy.initial_keys(0) == SortKeyPolicy.rebalance(0) == []


@pytest.mark.parametrize(
    ("prev_key", "next_key", "expected"),
    [
        (None, None, (1024.0, False)),
        (2048.0, None, (3072.0, False)),
        (None, 1024.0, (512.0, False)),
        (None, 0.0, (-1024.0, False)),
        (None, -2048.0, (-3072.0, False)),
        (None, 1e-6, (5e-7, True)),
        (1024.0, 2048.0, (1536.0, False)),
        (-1.0, 1.0, (0.0, False)),
        (0.0, 5e-7, (2.5e-7, True)),
        (1024.0, 1024.0, (1024.0, True)),
        (3.0, 1.0, (2.0, True)),
        (2.0**53, 2.0**53 + 2.0, (2.0**53, True)),
    ],
)
def test_between_handles_open_bounds_and_exhausted_gaps(prev_key, next_key, expected):
    assert SortKeyPolicy.between(prev_key, next_key) == expected
