from datetime import UTC, datetime

from ...domain.gateways import BrokerFacts
from ...domain.policies import lost_dispatch_cutoff
from ...domain.repositories import DispatchOutbox


class RepublishLostDispatchesUseCase:
    """Re-arm published dispatches whose broker message cannot exist any more.

    The ordinary publisher then sends them again; a duplicate message is harmless
    because only one atomic claim of a task can succeed.
    """

    def __init__(
        self,
        outbox: DispatchOutbox,
        broker_facts: BrokerFacts,
        *,
        fallback_age_sec: float,
        empty_queue_confirm_sec: float,
    ) -> None:
        self._outbox = outbox
        self._broker_facts = broker_facts
        self._fallback_age_sec = fallback_age_sec
        self._empty_queue_confirm_sec = empty_queue_confirm_sec
        self._queue_empty_since: datetime | None = None

    async def execute(self, *, now: datetime | None = None, limit: int = 100) -> int:
        now = now or datetime.now(tz=UTC)
        broker = await self._broker_facts.snapshot()
        if broker.task_queue_depth == 0:
            self._queue_empty_since = self._queue_empty_since or now
        else:
            self._queue_empty_since = None
        cutoff = lost_dispatch_cutoff(
            now=now,
            broker=broker,
            queue_empty_since=self._queue_empty_since,
            fallback_age_sec=self._fallback_age_sec,
            empty_queue_confirm_sec=self._empty_queue_confirm_sec,
        )
        if cutoff is None:
            return 0
        return await self._outbox.rearm_dispatches_published_before(cutoff=cutoff, limit=limit)
