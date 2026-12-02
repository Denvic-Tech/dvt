from datetime import UTC, datetime, timedelta

import pytest

from src.modules.task_execution.domain.value_objects import BrokerSnapshot
from src.modules.task_execution.flow.use_cases import RepublishLostDispatchesUseCase

_NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class _Outbox:
    def __init__(self, rearmed: int = 0) -> None:
        self.rearmed = rearmed
        self.calls: list[dict] = []

    async def rearm_dispatches_published_before(self, *, cutoff, limit):
        self.calls.append({"cutoff": cutoff, "limit": limit})
        return self.rearmed


class _BrokerFacts:
    def __init__(self, snapshot: BrokerSnapshot) -> None:
        self._snapshot = snapshot

    async def snapshot(self) -> BrokerSnapshot:
        return self._snapshot


@pytest.mark.asyncio
async def test_unreachable_broker_rearms_nothing():
    outbox = _Outbox(rearmed=5)
    use_case = RepublishLostDispatchesUseCase(
        outbox,
        _BrokerFacts(BrokerSnapshot(started_at=None, task_queue_depth=None)),
        fallback_age_sec=120,
        empty_queue_confirm_sec=10,
    )

    assert await use_case.execute(now=_NOW) == 0
    assert outbox.calls == []


@pytest.mark.asyncio
async def test_busy_queue_without_restart_rearms_nothing():
    outbox = _Outbox(rearmed=5)
    use_case = RepublishLostDispatchesUseCase(
        outbox,
        _BrokerFacts(BrokerSnapshot(started_at=None, task_queue_depth=3)),
        fallback_age_sec=120,
        empty_queue_confirm_sec=10,
    )

    assert await use_case.execute(now=_NOW) == 0
    assert outbox.calls == []


@pytest.mark.asyncio
async def test_broker_restart_rearms_dispatches_published_before_it_started():
    started_at = _NOW - timedelta(seconds=40)
    outbox = _Outbox(rearmed=2)
    use_case = RepublishLostDispatchesUseCase(
        outbox,
        _BrokerFacts(BrokerSnapshot(started_at=started_at, task_queue_depth=0)),
        fallback_age_sec=120,
        empty_queue_confirm_sec=10,
    )

    assert await use_case.execute(now=_NOW, limit=7) == 2
    assert outbox.calls == [{"cutoff": started_at, "limit": 7}]


@pytest.mark.asyncio
async def test_empty_queue_fallback_waits_until_the_queue_stayed_empty():
    outbox = _Outbox(rearmed=1)
    facts = _BrokerFacts(BrokerSnapshot(started_at=None, task_queue_depth=0))
    use_case = RepublishLostDispatchesUseCase(
        outbox, facts, fallback_age_sec=120, empty_queue_confirm_sec=10,
    )

    # First empty reading: a worker may have just taken the last message.
    assert await use_case.execute(now=_NOW) == 0
    assert await use_case.execute(now=_NOW + timedelta(seconds=5)) == 0
    assert outbox.calls == []

    # A message appearing in between restarts the wait.
    facts._snapshot = BrokerSnapshot(started_at=None, task_queue_depth=1)
    assert await use_case.execute(now=_NOW + timedelta(seconds=10)) == 0
    facts._snapshot = BrokerSnapshot(started_at=None, task_queue_depth=0)
    assert await use_case.execute(now=_NOW + timedelta(seconds=15)) == 0
    assert outbox.calls == []

    later = _NOW + timedelta(seconds=25)
    assert await use_case.execute(now=later) == 1
    assert outbox.calls == [{"cutoff": later - timedelta(seconds=120), "limit": 100}]
