from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class TaskExecutionId:
    value: str


@dataclass(frozen=True, slots=True)
class TerminationDetail:
    """How an execution was terminated, recorded next to its termination reason.

    ``mechanism`` and ``scope`` take ``TerminationMechanism`` and ``TerminationScope`` values;
    unknown strings written by a newer release are kept as they are. ``scope`` is ``None``
    when it cannot be told. ``memory_bytes`` is the highest working memory of the worker
    container during the task and ``memory_limit_bytes`` its memory limit (``None`` when
    unlimited).
    """

    mechanism: str
    scope: str | None = None
    memory_bytes: int | None = None
    memory_limit_bytes: int | None = None
    node_id: str | None = None
    node_type: str | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class BrokerSnapshot:
    """What the message broker can tell about delivery; ``None`` means unknown."""

    started_at: datetime | None
    task_queue_depth: int | None
