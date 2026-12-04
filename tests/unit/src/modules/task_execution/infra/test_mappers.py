import json

import pytest

from src.modules.task_execution.domain.types import TerminationMechanism, TerminationScope
from src.modules.task_execution.domain.value_objects import TerminationDetail
from src.modules.task_execution.infra.mappers import (
    termination_detail_from_json,
    termination_detail_to_json,
)


def test_termination_detail_round_trips_through_its_json_form():
    detail = TerminationDetail(
        mechanism=TerminationMechanism.KERNEL,
        scope=TerminationScope.HOST,
        memory_bytes=6 * 1024**3,
        memory_limit_bytes=None,
    )

    stored = json.loads(json.dumps(termination_detail_to_json(detail)))

    assert stored == {
        "mechanism": "kernel",
        "scope": "host",
        "memory_bytes": 6 * 1024**3,
        "memory_limit_bytes": None,
    }
    assert termination_detail_from_json(stored) == detail


def test_stored_termination_detail_ignores_unknown_keys_and_unreadable_fields():
    stored = {
        "mechanism": "future-mechanism",
        "scope": 7,
        "memory_bytes": "100",
        "memory_limit_bytes": True,
        "added_by_a_newer_release": {"x": 1},
    }

    assert termination_detail_from_json(stored) == TerminationDetail(
        mechanism="future-mechanism"
    )


@pytest.mark.parametrize(
    "stored",
    [None, [], ["kernel"], "kernel", 42, {}, {"mechanism": None}, {"scope": "host"}],
)
def test_unreadable_stored_termination_detail_maps_to_none(stored):
    assert termination_detail_from_json(stored) is None
