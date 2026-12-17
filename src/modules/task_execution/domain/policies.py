from collections.abc import Collection
from datetime import datetime, timedelta

from .entities import NestedWaitDecision
from .types import (
    CLAIMABLE_STATUSES,
    TaskExecutionStatus,
    ROOT_EXECUTION_SOURCES,
    SUPERSEDABLE_STATUSES,
    TaskSource,
    TaskTerminationReason,
)
from .value_objects import BrokerSnapshot

_TERMINATION_REASON_PRIORITY = {
    TaskTerminationReason.SUPERSEDED_BY_NEWER_EXECUTION: 10,
    # Once an intentional user termination is authoritative in PostgreSQL, a
    # subsequent prefork process exit must not be reclassified as WORKER_LOST.
    TaskTerminationReason.WORKER_LOST: 50,
    TaskTerminationReason.USER_STOP: 100,
    TaskTerminationReason.USER_HARD_STOP: 200,
    TaskTerminationReason.TASK_TIMEOUT: 250,
    TaskTerminationReason.NESTED_WAIT_CAPACITY_LOST: 300,
    TaskTerminationReason.OOM_GUARD: 400,
}

_FAILURE_TERMINATION_REASONS = frozenset({
    TaskTerminationReason.TASK_TIMEOUT,
    TaskTerminationReason.OOM_GUARD,
    TaskTerminationReason.WORKER_LOST,
    TaskTerminationReason.NESTED_WAIT_CAPACITY_LOST,
})


_LOST_EXECUTION_TERMINATION_REASONS = frozenset({
    TaskTerminationReason.WORKER_LOST,
    TaskTerminationReason.OOM_GUARD,
})


def can_reconcile_worker_owned_active_execution(
    reason: TaskTerminationReason | str | None,
) -> bool:
    """Tell whether reconciliation may finalize a STARTED/RUNNING execution with this reason.

    Only a lost execution process (``WORKER_LOST``) or one killed for memory (``OOM_GUARD``)
    leaves an active execution that its worker can no longer finalize itself. Any other
    reason must first be recorded as ``CANCEL_REQUESTED``.
    """
    return reason in _LOST_EXECUTION_TERMINATION_REASONS


def can_supersede(*, source: TaskSource, status: TaskExecutionStatus) -> bool:
    """Only not-yet-started root executions can be coalesced."""
    return source in ROOT_EXECUTION_SOURCES and status in SUPERSEDABLE_STATUSES


def can_claim(status: TaskExecutionStatus) -> bool:
    """ASSIGNED is accepted exclusively to drain records from the old scheduler."""
    return status in CLAIMABLE_STATUSES


def normalize_termination_request(
    *,
    reason: TaskTerminationReason | str,
    hard: bool,
) -> TaskTerminationReason | str:
    """Turn transport intent into a domain reason before precedence is applied."""
    if hard and reason == TaskTerminationReason.USER_STOP:
        return TaskTerminationReason.USER_HARD_STOP
    return reason


def choose_termination_reason(
    *,
    current: TaskTerminationReason | str | None,
    requested: TaskTerminationReason | str,
    hard: bool,
) -> TaskTerminationReason | str:
    """Resolve concurrent termination requests deterministically.

    Unknown legacy reasons are preserved unless a known request arrives. System
    failures outrank user cancellation, and an explicit hard stop outranks STOP.
    """
    requested = normalize_termination_request(reason=requested, hard=hard)
    if current is None or current == requested:
        return requested

    current_priority = _TERMINATION_REASON_PRIORITY.get(current)
    requested_priority = _TERMINATION_REASON_PRIORITY.get(requested)
    if requested_priority is None:
        return current
    if current_priority is None:
        return requested
    return requested if requested_priority > current_priority else current


def terminal_status_for_termination_reason(
    reason: TaskTerminationReason | str | None,
) -> TaskExecutionStatus:
    """Map an authoritative termination reason to its terminal lifecycle status."""
    return (
        TaskExecutionStatus.ERROR
        if reason in _FAILURE_TERMINATION_REASONS
        else TaskExecutionStatus.CANCELLED
    )


def heartbeat_absence_proves_worker_loss(
    *,
    now_ts: float,
    hearing_since_ts: float | None,
    last_traffic_ts: float | None,
    heartbeat_timeout_sec: float,
    listener_stale_after_sec: float,
) -> bool:
    """Tell whether a missing worker heartbeat is evidence that the worker is gone.

    Absence counts only if the listener could have heard the heartbeat: its subscribed
    connection is delivering frames right now, and it has been delivering without
    interruption for at least one full heartbeat timeout.
    """
    if hearing_since_ts is None or last_traffic_ts is None:
        return False
    if not 0 <= now_ts - last_traffic_ts <= listener_stale_after_sec:
        return False
    return now_ts - hearing_since_ts >= heartbeat_timeout_sec


def lost_dispatch_cutoff(
    *,
    now: datetime,
    broker: BrokerSnapshot,
    queue_empty_since: datetime | None,
    fallback_age_sec: float,
    empty_queue_confirm_sec: float,
) -> datetime | None:
    """Return the time before which a published, still-claimable dispatch has lost its message.

    A broker that started after the publish has certainly lost the message. Otherwise an
    empty task queue is the fallback: a worker has one slot and takes no message in
    advance, so the message of a waiting task sits in the queue; a queue that stayed empty
    and an old claimable task mean the message is gone. ``None`` means nothing is known lost.
    """
    cutoffs: list[datetime] = []
    if broker.started_at is not None:
        cutoffs.append(broker.started_at)
    if (
        broker.task_queue_depth == 0
        and queue_empty_since is not None
        and (now - queue_empty_since).total_seconds() >= empty_queue_confirm_sec
    ):
        cutoffs.append(now - timedelta(seconds=fallback_age_sec))
    return max(cutoffs) if cutoffs else None


def decide_nested_wait_reservation(
    *,
    origin_worker_id: str,
    alive_worker_ids: Collection[str],
    reserved_origin_worker_ids: Collection[str],
) -> NestedWaitDecision:
    """Keep at least one alive worker slot outside synchronous parent waits."""
    alive = set(alive_worker_ids)
    if origin_worker_id not in alive:
        return NestedWaitDecision(
            accepted=False,
            error=f"Nested wait origin worker {origin_worker_id} is not alive.",
        )

    other_alive = alive - {origin_worker_id}
    if not other_alive:
        return NestedWaitDecision(
            accepted=False,
            error=(
                "Nested wait is not allowed: no alive workers are available "
                f"besides origin worker {origin_worker_id}."
            ),
        )

    active_waiters = set(reserved_origin_worker_ids) & alive
    prospective_waiters = active_waiters | {origin_worker_id}
    if len(prospective_waiters) >= len(alive):
        return NestedWaitDecision(
            accepted=False,
            error=(
                "Nested wait rejected to prevent distributed deadlock: "
                f"{len(prospective_waiters)} parent waits would occupy all "
                f"{len(alive)} alive worker slots."
            ),
        )

    return NestedWaitDecision(accepted=True)
