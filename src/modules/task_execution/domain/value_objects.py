from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class TaskExecutionId:
    value: str


@dataclass(frozen=True)
class BrokerSnapshot:
    """What the message broker can tell about delivery; ``None`` means unknown."""

    started_at: datetime | None
    task_queue_depth: int | None
