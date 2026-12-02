from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from src.modules.task_execution.domain.entities import LostDispatchOutcome
from src.modules.task_execution.domain.value_objects import BrokerSnapshot
from src.modules.task_execution.flow.use_cases import RepublishLostDispatchesUseCase

_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_MAX_TASK_AGE_SEC = 6 * 3600


class _Outbox:
    def __init__(self, *, rearmed: int = 0, expired: tuple = ()) -> None:
        self.rearmed = rearmed
        self.expired = expired
        self.rearm_calls: list[dict] = []
        self.expire_calls: list[dict] = []

    async def rearm_dispatches_published_before(self, *, cutoff, queued_since, limit):
        self.rearm_calls.append({"cutoff": cutoff, "queued_since": queued_since, "limit": limit})
        return self.rearmed

    async def expire_dispatches_published_before(self, *, cutoff, queued_before, message, limit):
        self.expire_calls.append(
            {"cutoff": cutoff, "queued_before": queued_before, "message": message, "limit": limit}
        )
        return self.expired


class _BrokerFacts:
    def __init__(self, snapshot: BrokerSnapshot) -> None:
        self._snapshot = snapshot

    async def snapshot(self) -> BrokerSnapshot:
        return self._snapshot


def _use_case(outbox: _Outbox, facts: _BrokerFacts) -> RepublishLostDispatchesUseCase:
    return RepublishLostDispatchesUseCase(
        outbox,
        facts,
        fallback_age_sec=120,
        empty_queue_confirm_sec=10,
        max_task_age_sec=_MAX_TASK_AGE_SEC,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("queue_depth", [None, 3])
async def test_nothing_is_touched_while_no_message_is_known_lost(queue_depth):
    # An unreachable broker, or a busy queue without a restart.
    outbox = _Outbox(rearmed=5, expired=(SimpleNamespace(task_id="t"),))
    use_case = _use_case(
        outbox, _BrokerFacts(BrokerSnapshot(started_at=None, task_queue_depth=queue_depth))
    )

    assert await use_case.execute(now=_NOW) == LostDispatchOutcome()
    assert outbox.rearm_calls == []
    assert outbox.expire_calls == []


@pytest.mark.asyncio
async def test_broker_restart_resends_recent_tasks_and_fails_tasks_queued_too_long_ago():
    started_at = _NOW - timedelta(seconds=40)
    too_old = SimpleNamespace(task_id="queued-last-week")
    outbox = _Outbox(rearmed=2, expired=(too_old,))
    use_case = _use_case(
        outbox, _BrokerFacts(BrokerSnapshot(started_at=started_at, task_queue_depth=0))
    )

    outcome = await use_case.execute(now=_NOW, limit=7)

    assert outcome == LostDispatchOutcome(rearmed=2, expired=(too_old,))
    oldest_runnable = _NOW - timedelta(seconds=_MAX_TASK_AGE_SEC)
    # The same boundary splits the two groups, so no task falls into both or neither.
    assert outbox.rearm_calls == [
        {"cutoff": started_at, "queued_since": oldest_runnable, "limit": 7}
    ]
    assert len(outbox.expire_calls) == 1
    expire = outbox.expire_calls[0]
    assert (expire["cutoff"], expire["queued_before"]) == (started_at, oldest_runnable)
    assert expire["message"]


@pytest.mark.asyncio
async def test_empty_queue_fallback_waits_until_the_queue_stayed_empty():
    outbox = _Outbox(rearmed=1)
    facts = _BrokerFacts(BrokerSnapshot(started_at=None, task_queue_depth=0))
    use_case = _use_case(outbox, facts)

    # First empty reading: a worker may have just taken the last message.
    assert (await use_case.execute(now=_NOW)).rearmed == 0
    assert (await use_case.execute(now=_NOW + timedelta(seconds=5))).rearmed == 0
    assert outbox.rearm_calls == []

    # A message appearing in between restarts the wait.
    facts._snapshot = BrokerSnapshot(started_at=None, task_queue_depth=1)
    assert (await use_case.execute(now=_NOW + timedelta(seconds=10))).rearmed == 0
    facts._snapshot = BrokerSnapshot(started_at=None, task_queue_depth=0)
    assert (await use_case.execute(now=_NOW + timedelta(seconds=15))).rearmed == 0
    assert outbox.rearm_calls == []

    later = _NOW + timedelta(seconds=25)
    assert (await use_case.execute(now=later)).rearmed == 1
    assert outbox.rearm_calls[0]["cutoff"] == later - timedelta(seconds=120)
