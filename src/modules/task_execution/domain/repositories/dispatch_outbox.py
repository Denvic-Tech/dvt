from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from ..entities import DispatchOutboxItem, TaskExecution


class DispatchOutbox(Protocol):
    """Focused contract for durable execution-message delivery."""

    async def pending_dispatches(self, *, limit: int) -> Sequence[DispatchOutboxItem]: ...

    async def mark_dispatch_published(self, *, dispatch_id: str) -> None: ...

    async def record_dispatch_failure(self, *, dispatch_id: str, error: str) -> None: ...

    async def rearm_dispatches_published_before(
        self,
        *,
        cutoff: datetime,
        queued_since: datetime,
        limit: int,
    ) -> int:
        """Return published dispatches of still-claimable tasks to PENDING; count them.

        Only tasks queued at or after ``queued_since`` are sent again.
        """
        ...

    async def expire_dispatches_published_before(
        self,
        *,
        cutoff: datetime,
        queued_before: datetime,
        message: str,
        limit: int,
    ) -> Sequence[TaskExecution]:
        """Fail still-claimable tasks queued before ``queued_before`` whose dispatch is lost."""
        ...
