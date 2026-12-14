from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.orchestrator import scheduler as scheduler_module

from src.modules.task_execution.domain.entities import LostDispatchOutcome
from src.modules.task_execution.domain.types import TaskExecutionStatus
from src.pipeline.execution_mode import PipelineExecutionMode


class _Registry:
    def reap_dead_workers(self, _now):
        return []


class _Publisher:
    def __init__(self):
        self.calls = 0

    async def execute(self):
        self.calls += 1
        return 2


class _UseCase:
    def __init__(self, result=None):
        self.result = result
        self.calls = []

    async def execute(self, **kwargs):
        self.calls.append(kwargs)
        return self.result


class _SyncUseCase:
    def __init__(self):
        self.calls = []

    def execute(self, **kwargs):
        self.calls.append(kwargs)


class _FailingUseCase:
    def __init__(self):
        self.calls = 0

    async def execute(self, **_kwargs):
        self.calls += 1
        raise ConnectionError("broker unavailable")


def _facade(*, stop_result=None, kill_result=None):
    return SimpleNamespace(
        publish_pending_dispatches=_Publisher(),
        republish_lost_dispatches=_UseCase(LostDispatchOutcome()),
        request_stop=_UseCase(stop_result),
        kill_task=_UseCase(kill_result),
        terminate_execution=_SyncUseCase(),
        release_nested_wait=_UseCase(),
    )


@pytest.mark.asyncio
async def test_tick_publishes_durable_outbox_without_selecting_worker(monkeypatch):
    facade = _facade()
    monkeypatch.setattr(scheduler_module, "build_task_execution_facade", lambda **_kwargs: facade)

    scheduler = scheduler_module.TaskScheduler(registry=_Registry())
    await scheduler._tick()

    assert facade.publish_pending_dispatches.calls == 1
    assert not hasattr(scheduler, "_pending_tasks")


@pytest.mark.asyncio
async def test_failing_lost_dispatch_check_does_not_stop_publishing(monkeypatch):
    facade = _facade()
    facade.republish_lost_dispatches = _FailingUseCase()
    monkeypatch.setattr(scheduler_module, "build_task_execution_facade", lambda **_kwargs: facade)

    scheduler = scheduler_module.TaskScheduler(registry=_Registry())
    await scheduler._tick()

    assert facade.republish_lost_dispatches.calls == 1
    assert facade.publish_pending_dispatches.calls == 1


@pytest.mark.asyncio
async def test_lost_dispatch_check_runs_at_most_once_per_interval(monkeypatch):
    facade = _facade()
    clock = [1000.0]
    monkeypatch.setattr(scheduler_module, "build_task_execution_facade", lambda **_kwargs: facade)
    monkeypatch.setattr(scheduler_module.time, "monotonic", lambda: clock[0])
    interval = scheduler_module.config.ORCHESTRATOR.ORCHESTRATOR_LOST_DISPATCH_CHECK_INTERVAL_SEC

    scheduler = scheduler_module.TaskScheduler(registry=_Registry())
    await scheduler._tick()
    clock[0] += interval - 0.5
    await scheduler._tick()
    clock[0] += 0.5
    await scheduler._tick()

    assert len(facade.republish_lost_dispatches.calls) == 2
    assert facade.publish_pending_dispatches.calls == 3


@pytest.mark.asyncio
async def test_hard_stop_delegates_to_task_execution_kill_use_case(monkeypatch):
    task = SimpleNamespace(status="CANCEL_REQUESTED", termination_reason="OOM_GUARD")
    facade = _facade(kill_result=task)
    monkeypatch.setattr(scheduler_module, "build_task_execution_facade", lambda **_kwargs: facade)

    scheduler = scheduler_module.TaskScheduler(registry=_Registry())

    assert await scheduler.request_task_hard_stop(task_id="task", reason="OOM_GUARD")
    assert facade.kill_task.calls == [{"task_id": "task", "reason": "OOM_GUARD"}]


@pytest.mark.asyncio
async def test_running_stop_stays_cancel_requested_and_uses_cooperative_execution_flow(monkeypatch):
    task = SimpleNamespace(
        task_id="task",
        user_id="user",
        project_id="project",
        mode="full",
        status="CANCEL_REQUESTED",
        termination_reason="USER_STOP",
    )
    facade = _facade(stop_result=task)
    publish = AsyncMock()
    monkeypatch.setattr(scheduler_module, "build_task_execution_facade", lambda **_kwargs: facade)
    monkeypatch.setattr(scheduler_module, "publish_task_terminal_event", publish)
    scheduler = scheduler_module.TaskScheduler(registry=_Registry())

    assert await scheduler.handle_task_cancel(task_id="task")

    assert facade.request_stop.calls == [{"task_id": "task", "reason": "USER_STOP"}]
    assert facade.release_nested_wait.calls == []
    publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_queued_stop_publishes_terminal_event_and_releases_nested_child(monkeypatch):
    task = SimpleNamespace(
        task_id="task",
        user_id="user",
        project_id="project",
        mode="full",
        status="CANCELLED",
        termination_reason="USER_STOP",
    )
    facade = _facade(stop_result=task)
    publish = AsyncMock()
    monkeypatch.setattr(scheduler_module, "build_task_execution_facade", lambda **_kwargs: facade)
    monkeypatch.setattr(scheduler_module, "publish_task_terminal_event", publish)
    scheduler = scheduler_module.TaskScheduler(registry=_Registry())

    assert await scheduler.request_task_stop(task_id="task", reason="USER_STOP")

    assert facade.release_nested_wait.calls == [{"child_task_id": "task"}]
    publish.assert_awaited_once()


def test_stop_escalation_delegates_to_terminate_use_case(monkeypatch):
    facade = _facade()
    monkeypatch.setattr(scheduler_module, "build_task_execution_facade", lambda **_kwargs: facade)
    scheduler = scheduler_module.TaskScheduler(registry=_Registry())

    scheduler.terminate_execution(task_id="task")

    assert facade.terminate_execution.calls == [{"task_id": "task"}]


@pytest.mark.asyncio
async def test_expired_lost_task_is_announced_without_holding_up_the_publisher(monkeypatch):
    import asyncio

    expired = SimpleNamespace(
        task_id="queued-last-week",
        user_id="user-1",
        project_id="project-1",
        mode=PipelineExecutionMode.FULL,
        message="Task was not run",
    )
    facade = _facade()
    facade.republish_lost_dispatches = _UseCase(LostDispatchOutcome(expired=(expired,)))
    gateway_reachable = asyncio.Event()
    published: list[dict] = []

    async def _publish(**kwargs):
        await gateway_reachable.wait()
        published.append(kwargs)

    monkeypatch.setattr(scheduler_module, "build_task_execution_facade", lambda **_kwargs: facade)
    monkeypatch.setattr(scheduler_module, "publish_task_terminal_event", _publish)

    scheduler = scheduler_module.TaskScheduler(registry=_Registry())
    await scheduler._tick()

    # The tick finished and published dispatches although the event is still waiting.
    assert facade.publish_pending_dispatches.calls == 1
    assert published == []

    gateway_reachable.set()
    await asyncio.gather(*scheduler._background_tasks)

    assert facade.release_nested_wait.calls == [{"child_task_id": "queued-last-week"}]
    assert [(item["task_id"], item["status"]) for item in published] == [
        ("queued-last-week", TaskExecutionStatus.ERROR)
    ]
