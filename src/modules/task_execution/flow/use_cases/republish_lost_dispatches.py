from datetime import UTC, datetime, timedelta

from ...domain.entities import LostDispatchOutcome
from ...domain.gateways import BrokerFacts
from ...domain.policies import lost_dispatch_cutoff
from ...domain.repositories import DispatchOutbox

LOST_TASK_EXPIRED_MESSAGE = (
    "Task was not run: its queue message was lost and the task is too old to be sent again"
)


class RepublishLostDispatchesUseCase:
    """Deal with published dispatches whose broker message cannot exist any more.

    A recently queued task is re-armed and the ordinary publisher sends it again; a
    duplicate message is harmless because only one atomic claim of a task can succeed.
    A task queued longer ago than ``max_task_age_sec`` is failed instead: running it now
    would surprise whoever started it.
    """

    def __init__(
        self,
        outbox: DispatchOutbox,
        broker_facts: BrokerFacts,
        *,
        fallback_age_sec: float,
        empty_queue_confirm_sec: float,
        max_task_age_sec: float,
    ) -> None:
        self._outbox = outbox
        self._broker_facts = broker_facts
        self._fallback_age_sec = fallback_age_sec
        self._empty_queue_confirm_sec = empty_queue_confirm_sec
        self._max_task_age_sec = max_task_age_sec
        self._queue_empty_since: datetime | None = None

    async def execute(self, *, now: datetime | None = None, limit: int = 100) -> LostDispatchOutcome:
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
            return LostDispatchOutcome()
        oldest_runnable = now - timedelta(seconds=self._max_task_age_sec)
        expired = await self._outbox.expire_dispatches_published_before(
            cutoff=cutoff,
            queued_before=oldest_runnable,
            message=LOST_TASK_EXPIRED_MESSAGE,
            limit=limit,
        )
        rearmed = await self._outbox.rearm_dispatches_published_before(
            cutoff=cutoff,
            queued_since=oldest_runnable,
            limit=limit,
        )
        return LostDispatchOutcome(rearmed=rearmed, expired=tuple(expired))
