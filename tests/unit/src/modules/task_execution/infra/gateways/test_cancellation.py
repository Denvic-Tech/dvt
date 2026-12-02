import asyncio
from unittest.mock import MagicMock

import pytest

import src.modules.task_execution.infra.gateways.cancellation as cancellation_module
from src.modules.task_execution.domain.types import TaskExecutionStatus, TaskTerminationReason
from src.modules.task_execution.infra.gateways.cancellation import (
    EXTERNALLY_FINALIZED_REASON,
    ValkeyTaskCancellationGateway,
)


class _FakeResult:
    def __init__(self, row) -> None:
        self._row = row

    def one_or_none(self):
        return self._row


class _FakeSession:
    def __init__(self, reads: list[object]) -> None:
        self._reads = reads

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def execute(self, _statement):
        # The last scripted read repeats, so a waiting watcher keeps seeing it.
        read = self._reads.pop(0) if len(self._reads) > 1 else self._reads[0]
        if isinstance(read, Exception):
            raise read
        return _FakeResult(read)


class _FakePubSub:
    async def subscribe(self, _channel: str) -> None:
        return None

    async def get_message(self, *, ignore_subscribe_messages: bool, timeout: float) -> None:
        # No wakeup is ever published: the watcher must rely on DB polling.
        del ignore_subscribe_messages
        await asyncio.sleep(timeout)

    async def aclose(self) -> None:
        return None


class _FakeRedis:
    def pubsub(self) -> _FakePubSub:
        return _FakePubSub()

    async def aclose(self) -> None:
        return None


def _gateway(monkeypatch, reads: list[object]) -> ValkeyTaskCancellationGateway:
    monkeypatch.setattr(
        cancellation_module.redis,
        "from_url",
        lambda *_args, **_kwargs: _FakeRedis(),
    )
    return ValkeyTaskCancellationGateway(
        lambda: _FakeSession(reads),
        redis_url="redis://unused",
        poll_interval_sec=0.01,
    )


@pytest.mark.asyncio
async def test_wait_for_stop_returns_reason_of_row_finalized_by_someone_else(monkeypatch):
    gateway = _gateway(
        monkeypatch,
        [
            (TaskExecutionStatus.RUNNING, None),
            (TaskExecutionStatus.ERROR, TaskTerminationReason.WORKER_LOST.value),
        ],
    )

    reason = await asyncio.wait_for(gateway.wait_for_stop(task_id="task-1"), timeout=2)

    assert reason == TaskTerminationReason.WORKER_LOST.value


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [TaskExecutionStatus.SUCCESS, TaskExecutionStatus.ERROR])
async def test_wait_for_stop_returns_fallback_for_terminal_row_without_reason(
    monkeypatch,
    status,
):
    gateway = _gateway(monkeypatch, [(status, None)])

    reason = await asyncio.wait_for(gateway.wait_for_stop(task_id="task-1"), timeout=2)

    assert reason == EXTERNALLY_FINALIZED_REASON


@pytest.mark.asyncio
async def test_wait_for_stop_keeps_waiting_through_database_errors(monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(cancellation_module, "logger", log)
    gateway = _gateway(
        monkeypatch,
        [
            RuntimeError("database unavailable"),
            RuntimeError("database unavailable"),
            RuntimeError("database unavailable"),
            (TaskExecutionStatus.RUNNING, None),
            (TaskExecutionStatus.CANCEL_REQUESTED, TaskTerminationReason.USER_STOP.value),
        ],
    )

    reason = await asyncio.wait_for(gateway.wait_for_stop(task_id="task-1"), timeout=2)

    assert reason == TaskTerminationReason.USER_STOP.value
    # One warning when reads start failing and one info on recovery, not one per poll.
    assert log.warning.call_count == 1
    assert log.info.call_count == 1


@pytest.mark.asyncio
async def test_get_stop_reason_ignores_error_row_and_propagates_database_errors(monkeypatch):
    error_row = _gateway(
        monkeypatch,
        [(TaskExecutionStatus.ERROR, TaskTerminationReason.WORKER_LOST.value)],
    )
    assert await error_row.get_stop_reason(task_id="task-1") is None

    failing = _gateway(monkeypatch, [RuntimeError("database unavailable")])
    with pytest.raises(RuntimeError):
        await failing.get_stop_reason(task_id="task-1")
