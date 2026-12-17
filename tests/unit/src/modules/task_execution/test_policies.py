from datetime import UTC, datetime, timedelta

import pytest

from src.modules.task_execution.domain.policies import (
    can_reconcile_worker_owned_active_execution,
    choose_termination_reason,
    heartbeat_absence_proves_worker_loss,
    lost_dispatch_cutoff,
    terminal_status_for_termination_reason,
)
from src.modules.task_execution.domain.types import TaskTerminationReason
from src.modules.task_execution.domain.value_objects import BrokerSnapshot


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
    ("reason", "expected"),
    [
        (TaskTerminationReason.WORKER_LOST, True),
        (TaskTerminationReason.OOM_GUARD, True),
        (TaskTerminationReason.OOM_GUARD.value, True),
        (TaskTerminationReason.USER_STOP, False),
        (TaskTerminationReason.USER_HARD_STOP, False),
        (TaskTerminationReason.NESTED_WAIT_CAPACITY_LOST, False),
        (TaskTerminationReason.SUPERSEDED_BY_NEWER_EXECUTION, False),
        ("LEGACY_REASON", False),
        (None, False),
    ],
)
def test_only_lost_or_memory_killed_execution_is_reconciled_from_an_active_status(
    reason, expected,
):
    assert can_reconcile_worker_owned_active_execution(reason) is expected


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


_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("started_ago_sec", "queue_depth", "expected_cutoff_ago_sec"),
    [
        # Nothing known: no message can be declared lost.
        (None, None, None),
        # Certain loss: the broker started after anything published before it.
        (30, None, 30),
        (30, 4, 30),
        # Fallback: an empty queue makes dispatches older than the fallback age lost.
        (None, 0, 120),
        # A non-empty queue disables the fallback.
        (None, 1, None),
        # Both apply: the later cutoff wins, whichever rule gives it.
        (30, 0, 30),
        (600, 0, 120),
    ],
)
def test_lost_dispatch_cutoff_combines_broker_restart_and_empty_queue(
    started_ago_sec,
    queue_depth,
    expected_cutoff_ago_sec,
):
    broker = BrokerSnapshot(
        started_at=None if started_ago_sec is None else _NOW - timedelta(seconds=started_ago_sec),
        task_queue_depth=queue_depth,
    )

    cutoff = lost_dispatch_cutoff(
        now=_NOW,
        broker=broker,
        queue_empty_since=_NOW - timedelta(seconds=60),
        fallback_age_sec=120,
        empty_queue_confirm_sec=10,
    )

    if expected_cutoff_ago_sec is None:
        assert cutoff is None
    else:
        assert cutoff == _NOW - timedelta(seconds=expected_cutoff_ago_sec)


@pytest.mark.parametrize("queue_empty_for_sec", [None, 0, 9])
def test_lost_dispatch_cutoff_ignores_a_queue_that_only_just_became_empty(queue_empty_for_sec):
    broker = BrokerSnapshot(started_at=None, task_queue_depth=0)

    cutoff = lost_dispatch_cutoff(
        now=_NOW,
        broker=broker,
        queue_empty_since=(
            None if queue_empty_for_sec is None else _NOW - timedelta(seconds=queue_empty_for_sec)
        ),
        fallback_age_sec=120,
        empty_queue_confirm_sec=10,
    )

    assert cutoff is None
