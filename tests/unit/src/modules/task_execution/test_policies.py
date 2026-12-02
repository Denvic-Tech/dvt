import pytest

from src.modules.task_execution.domain.policies import (
    choose_termination_reason,
    heartbeat_absence_proves_worker_loss,
    terminal_status_for_termination_reason,
)
from src.modules.task_execution.domain.types import TaskTerminationReason


@pytest.mark.parametrize(
    ("current", "requested", "hard", "expected"),
    [
        (None, TaskTerminationReason.USER_STOP.value, False, TaskTerminationReason.USER_STOP.value),
        (None, TaskTerminationReason.USER_STOP.value, True, TaskTerminationReason.USER_HARD_STOP.value),
        (TaskTerminationReason.USER_STOP.value, TaskTerminationReason.USER_HARD_STOP.value, True, TaskTerminationReason.USER_HARD_STOP.value),
        (TaskTerminationReason.USER_HARD_STOP.value, TaskTerminationReason.USER_STOP.value, False, TaskTerminationReason.USER_HARD_STOP.value),
        (TaskTerminationReason.USER_STOP.value, TaskTerminationReason.WORKER_LOST.value, False, TaskTerminationReason.USER_STOP.value),
        (TaskTerminationReason.USER_HARD_STOP.value, TaskTerminationReason.WORKER_LOST.value, False, TaskTerminationReason.USER_HARD_STOP.value),
        (TaskTerminationReason.USER_STOP.value, TaskTerminationReason.OOM_GUARD.value, True, TaskTerminationReason.OOM_GUARD.value),
        (TaskTerminationReason.WORKER_LOST.value, TaskTerminationReason.OOM_GUARD.value, True, TaskTerminationReason.OOM_GUARD.value),
        (TaskTerminationReason.OOM_GUARD.value, TaskTerminationReason.WORKER_LOST.value, False, TaskTerminationReason.OOM_GUARD.value),
    ],
)
def test_termination_reason_precedence_is_order_independent_for_known_reasons(
    current,
    requested,
    hard,
    expected,
):
    assert choose_termination_reason(
        current=current,
        requested=requested,
        hard=hard,
    ) == expected


@pytest.mark.parametrize(
    ("reason", "status"),
    [
        (TaskTerminationReason.USER_STOP.value, "CANCELLED"),
        (TaskTerminationReason.USER_HARD_STOP.value, "CANCELLED"),
        (TaskTerminationReason.OOM_GUARD.value, "ERROR"),
        (TaskTerminationReason.WORKER_LOST.value, "ERROR"),
        (TaskTerminationReason.NESTED_WAIT_CAPACITY_LOST.value, "ERROR"),
    ],
)
def test_termination_reason_defines_terminal_semantics(reason, status):
    assert terminal_status_for_termination_reason(reason) == status


@pytest.mark.parametrize(
    ("hearing_since_ts", "last_traffic_ts", "expected"),
    [
        (None, None, False),
        (None, 999.0, False),
        (900.0, None, False),
        # The subscribed connection has been silent longer than the stale limit.
        (900.0, 993.0, False),
        # Last traffic is "in the future": the wall clock jumped backwards.
        (900.0, 1001.0, False),
        # Hearing for less than one full heartbeat timeout.
        (991.0, 999.0, False),
        (990.0, 994.0, True),
        (990.0, 1000.0, True),
        (900.0, 999.0, True),
    ],
)
def test_heartbeat_absence_proves_worker_loss_only_while_listener_hears(
    hearing_since_ts,
    last_traffic_ts,
    expected,
):
    assert heartbeat_absence_proves_worker_loss(
        now_ts=1000.0,
        hearing_since_ts=hearing_since_ts,
        last_traffic_ts=last_traffic_ts,
        heartbeat_timeout_sec=10.0,
        listener_stale_after_sec=6.0,
    ) is expected
