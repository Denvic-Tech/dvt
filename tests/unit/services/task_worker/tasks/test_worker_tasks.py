import asyncio
import os
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

import pytest

from services.task_worker import final_write, supervisor
from services.task_worker.tasks import worker_tasks

from src import enums
from src.modules.task_execution.domain.types import TaskSource, TaskTerminationReason
from src.pipeline.execution_mode import PipelineExecutionMode


class _UseCase:
    def __init__(self, result=True):
        self.result = result
        self.calls = []

    async def execute(self, **kwargs):
        self.calls.append(kwargs)
        return self.result


class _Cancellation:
    def __init__(self, *, current_reason=None, wait_reason=None):
        self.current_reason = current_reason
        self.wait_reason = wait_reason
        self.wait_calls = []
        self.get_calls = []

    async def get_stop_reason(self, *, task_id):
        self.get_calls.append(task_id)
        return self.current_reason

    async def wait_for_stop(self, *, task_id):
        self.wait_calls.append(task_id)
        if self.wait_reason is None:
            await asyncio.Event().wait()
        return self.wait_reason


class _Processor:
    def __init__(self, result=None, error=None):
        self.result = result or SimpleNamespace(success=True, error_message=None)
        self.error = error
        self.nodes_outputs = {"n": {"out": object()}}
        self.nodes_output_hashes = {"n": {}}
        self.nodes_metadata = {"n": {}}
        self.node_signal_states = {"n": {}}
        self.executed_nodes = ["n"]
        self.failed_nodes = []
        self.skipped_nodes = []
        self.restored_nodes = []
        self._completed_node_ids = {"n"}
        self._recoverable_failed_node_ids = set()
        self._execution_order = ["n"]
        self._planned_execution_order = ["n"]
        self._affected_metadata_nodes = {"n"}
        self.pipeline = {"n": object()}
        self.task = object()
        self.stop_event = object()

    async def process(self):
        if self.error is not None:
            raise self.error
        return self.result


def _task(mode=PipelineExecutionMode.METADATA_ONLY, *, changed_node_ids=None, graph_revision=None):
    return SimpleNamespace(
        user_id="u1",
        task_id="t1",
        project_id="p1",
        send_ws_messages=False,
        source=TaskSource.API,
        mode=mode,
        changed_node_ids=changed_node_ids,
        graph_revision=graph_revision,
    )


def _install_common(monkeypatch, *, facade, task=None, processor=None):
    task = task or _task()
    processor = processor or _Processor()
    monkeypatch.setattr(worker_tasks, "build_task_execution_facade", lambda **_kwargs: facade)
    monkeypatch.setattr(worker_tasks, "_coerce_task", lambda _payload: task)
    monkeypatch.setattr(
        worker_tasks,
        "ensure_extension_runtime_for_task_process",
        lambda _required=None: None,
    )
    monkeypatch.setattr(worker_tasks, "ensure_log_sinks_for_task_process", lambda: None)
    monkeypatch.setattr(worker_tasks, "finalize_task_process_logging", lambda: None)
    monkeypatch.setattr(worker_tasks, "cleanup_tmp_partd_artifacts", lambda: None)
    monkeypatch.setattr(
        worker_tasks.app_settings_helpers,
        "get_app_settings",
        lambda: _async_value(SimpleNamespace(runtime=SimpleNamespace(max_task_duration_sec=None))),
    )
    monkeypatch.setattr(
        worker_tasks.ExecutionSettings,
        "from_app_runtime_settings",
        lambda _runtime: object(),
    )
    monkeypatch.setattr(worker_tasks, "run_task_telemetry_loop", _forever)
    monkeypatch.setattr(worker_tasks, "get_pipeline_processor", lambda **_kwargs: processor)
    monkeypatch.setattr(final_write, "on_task_success", AsyncMock())
    monkeypatch.setattr(final_write, "on_task_error", AsyncMock())
    monkeypatch.setattr(final_write, "on_task_canceled", AsyncMock())
    return processor


def _facade(*, claim=True, running=True, finalize=True, cancellation=None):
    return SimpleNamespace(
        claim_task=_UseCase(claim),
        mark_task_running=_UseCase(running),
        finalize_task=_UseCase(finalize),
        cancellation=cancellation or _Cancellation(),
    )


def test_handle_task_claims_runs_and_finalizes_success(monkeypatch):
    facade = _facade()
    _install_common(monkeypatch, facade=facade)

    worker_tasks.handle_task({})

    assert facade.claim_task.calls == [
        {"task_id": "t1", "worker_id": worker_tasks.get_worker_id(), "max_duration_sec": None}
    ]
    assert facade.mark_task_running.calls == [{"task_id": "t1", "worker_id": worker_tasks.get_worker_id()}]
    assert facade.finalize_task.calls == [
        {
            "task_id": "t1",
            "worker_id": worker_tasks.get_worker_id(),
            "status": "SUCCESS",
            "memory_peak_bytes": None,
        }
    ]
    final_write.on_task_success.assert_awaited_once()


def test_worker_uses_start_limit_and_cooperatively_stops_after_setting_is_disabled(monkeypatch):
    facade = _facade()
    facade.request_stop = _UseCase(SimpleNamespace(termination_reason=TaskTerminationReason.TASK_TIMEOUT))
    processor = _install_common(monkeypatch, facade=facade)
    runtime = SimpleNamespace(max_task_duration_sec=1)
    monkeypatch.setattr(
        worker_tasks.app_settings_helpers, "get_app_settings",
        AsyncMock(return_value=SimpleNamespace(runtime=runtime)),
    )

    def get_processor(*, stop_event, **_kwargs):
        async def process():
            runtime.max_task_duration_sec = None
            await asyncio.wait_for(stop_event.wait(), timeout=4)
            return SimpleNamespace(success=True)

        processor.process = process
        return processor

    monkeypatch.setattr(worker_tasks, "get_pipeline_processor", get_processor)
    worker_tasks.handle_task({})

    assert facade.claim_task.calls[0]["max_duration_sec"] == 1
    assert facade.request_stop.calls == [{"task_id": "t1", "reason": "TASK_TIMEOUT"}]
    assert facade.finalize_task.calls[0]["status"] == "ERROR"
    assert facade.finalize_task.calls[0]["message"] == "Task terminated: TASK_TIMEOUT"
    final_write.on_task_canceled.assert_not_awaited()


def test_duplicate_delivery_skips_pipeline_after_rejected_claim(monkeypatch):
    facade = _facade(claim=False)
    monkeypatch.setattr(
        worker_tasks,
        "get_pipeline_processor",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("pipeline must not start")),
    )
    _install_common(monkeypatch, facade=facade)
    monkeypatch.setattr(
        worker_tasks,
        "get_pipeline_processor",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("pipeline must not start")),
    )

    worker_tasks.handle_task({})

    assert len(facade.claim_task.calls) == 1
    assert facade.mark_task_running.calls == []
    assert facade.finalize_task.calls == []


def test_processor_unsuccessful_finalizes_error(monkeypatch):
    facade = _facade()
    processor = _Processor(SimpleNamespace(success=False, error_message="node failed"))
    _install_common(monkeypatch, facade=facade, processor=processor)

    worker_tasks.handle_task({})

    assert facade.finalize_task.calls[-1]["status"] == "ERROR"
    assert facade.finalize_task.calls[-1]["message"] == "node failed"
    final_write.on_task_error.assert_awaited_once()


def test_mcp_failure_records_location_separately_from_raw_error(monkeypatch):
    task = _task(PipelineExecutionMode.FULL)
    task.source = TaskSource.MCP
    task.pipeline = {"cast": SimpleNamespace(name="DataFrameCastColumnType")}
    processor = _Processor(SimpleNamespace(
        success=False, error_message="private", failed_node_id="cast", error_code="MISSING_KEY"
    ))
    facade = _facade()
    _install_common(monkeypatch, facade=facade, processor=processor, task=task)

    worker_tasks.handle_task({})

    detail = facade.finalize_task.calls[-1]["termination_detail"]
    assert (detail.node_id, detail.node_type, detail.error_code) == (
        "cast", "DataFrameCastColumnType", "MISSING_KEY"
    )
    assert "private" not in repr(detail)


def test_processor_exception_finalizes_error(monkeypatch):
    facade = _facade()
    processor = _Processor(error=RuntimeError("boom"))
    _install_common(monkeypatch, facade=facade, processor=processor)

    worker_tasks.handle_task({})

    assert facade.finalize_task.calls[-1]["status"] == "ERROR"
    assert facade.finalize_task.calls[-1]["message"] == "boom"


def test_stop_during_task_finalizes_cancelled(monkeypatch):
    cancellation = _Cancellation(current_reason=TaskTerminationReason.USER_STOP.value)
    facade = _facade(cancellation=cancellation)
    _install_common(monkeypatch, facade=facade)

    worker_tasks.handle_task({})

    assert facade.finalize_task.calls[-1] == {
        "task_id": "t1",
        "worker_id": worker_tasks.get_worker_id(),
        "status": "CANCELLED",
        "memory_peak_bytes": None,
        "termination_reason": TaskTerminationReason.USER_STOP.value,
    }
    final_write.on_task_canceled.assert_awaited_once()


def test_oom_cancellation_reason_finalizes_error_not_cancelled(monkeypatch):
    cancellation = _Cancellation(current_reason=TaskTerminationReason.OOM_GUARD.value)
    facade = _facade(cancellation=cancellation)
    _install_common(monkeypatch, facade=facade)

    worker_tasks.handle_task({})

    assert facade.finalize_task.calls[-1] == {
        "task_id": "t1",
        "worker_id": worker_tasks.get_worker_id(),
        "status": "ERROR",
        "memory_peak_bytes": None,
        "message": "Task terminated: OOM_GUARD",
    }
    final_write.on_task_error.assert_awaited_once()
    final_write.on_task_canceled.assert_not_awaited()


def test_success_finalize_race_with_stop_becomes_cancelled(monkeypatch):
    cancellation = _Cancellation()
    finalize = _UseCase(False)
    facade = _facade(cancellation=cancellation)
    facade.finalize_task = finalize
    _install_common(monkeypatch, facade=facade)

    calls = 0

    async def get_stop_reason(*, task_id):
        nonlocal calls
        calls += 1
        return None if calls == 1 else TaskTerminationReason.USER_STOP.value

    cancellation.get_stop_reason = get_stop_reason

    async def finalize_execute(**kwargs):
        if kwargs["status"] == "SUCCESS":
            return False
        finalize.calls.append(kwargs)
        return True

    finalize.execute = finalize_execute

    worker_tasks.handle_task({})

    assert any(call["status"] == "CANCELLED" for call in finalize.calls)
    final_write.on_task_canceled.assert_awaited_once()


def test_graph_dirty_cleanup_only_after_success(monkeypatch):
    facade = _facade()
    task = _task(
        mode=PipelineExecutionMode.FULL,
        changed_node_ids=["node-1"],
        graph_revision=7,
    )
    clear = AsyncMock()
    monkeypatch.setattr(final_write.project_crud, "clear_project_graph_dirty_if_revision", clear)

    class _Session:
        async def __aenter__(self): return self
        async def __aexit__(self, *_args): return False
        async def commit(self): return None

    monkeypatch.setattr(worker_tasks, "AsyncSessionLocal", lambda: _Session())
    _install_common(monkeypatch, facade=facade, task=task)

    worker_tasks.handle_task({})

    clear.assert_awaited_once_with(
        ANY,
        project_id="p1",
        graph_revision=7,
        node_ids=["node-1"],
    )


def test_cleanup_releases_processor_references_on_success(monkeypatch):
    facade = _facade()
    processor = _install_common(monkeypatch, facade=facade)

    worker_tasks.handle_task({})

    assert processor.pipeline == {}
    assert processor.task is None
    assert processor.nodes_outputs == {}


async def _async_value(value):
    return value


async def _forever(*_args, **_kwargs):
    await asyncio.Event().wait()


def _install_unreadable_payload(monkeypatch, *, facade):
    monkeypatch.setattr(worker_tasks, "build_task_execution_facade", lambda **_kwargs: facade)
    monkeypatch.setattr(worker_tasks, "ensure_log_sinks_for_task_process", lambda: None)
    monkeypatch.setattr(worker_tasks, "finalize_task_process_logging", lambda: None)
    monkeypatch.setattr(worker_tasks, "cleanup_tmp_partd_artifacts", lambda: None)
    monkeypatch.setattr(worker_tasks, "on_task_error", AsyncMock())


def test_handle_task_claims_and_fails_task_with_unreadable_payload(monkeypatch):
    row = SimpleNamespace(task_id="t1", user_id="u1", project_id="p1", mode="FULL")
    facade = _facade()
    facade.get_task = _UseCase(row)
    _install_unreadable_payload(monkeypatch, facade=facade)

    # The payload has an ID but none of the fields the pipeline needs.
    worker_tasks.handle_task({"task_id": "t1"})

    assert facade.claim_task.calls == [{"task_id": "t1", "worker_id": ANY}]
    assert facade.finalize_task.calls == [
        {"task_id": "t1", "worker_id": ANY, "status": "ERROR", "message": ANY}
    ]
    worker_tasks.on_task_error.assert_awaited_once_with(row, ANY)


def test_handle_task_leaves_unclaimable_task_with_unreadable_payload_alone(monkeypatch):
    facade = _facade(claim=False)
    _install_unreadable_payload(monkeypatch, facade=facade)

    worker_tasks.handle_task({"task_id": "t1"})

    assert facade.finalize_task.calls == []
    worker_tasks.on_task_error.assert_not_awaited()


def test_handle_task_drops_unreadable_payload_without_task_id(monkeypatch):
    facade = _facade()
    _install_unreadable_payload(monkeypatch, facade=facade)

    worker_tasks.handle_task({"pipeline": {}})

    assert facade.claim_task.calls == []



# --- final write retries and hand-over ---------------------------------------------------------


@pytest.fixture
def handover_channel(monkeypatch):
    channel = supervisor.ExecutionChannel.open()
    # This test process plays the execution process of another MainProcess.
    channel.owner_pid = os.getpid() + 1
    monkeypatch.setattr(supervisor, "_channel", channel)
    monkeypatch.setattr(worker_tasks, "_FINAL_WRITE_RETRY_PAUSES_SEC", (0.0, 0.0))
    yield channel
    os.close(channel.read_fd)
    os.close(channel.write_fd)


def _intents(channel) -> list[dict]:
    return [record for record in channel.read_records() if record["kind"] == "intent"]


def _database_down_after_running(facade, statuses: list[str]) -> None:
    async def _down(**kwargs):
        if "status" in kwargs:
            statuses.append(kwargs["status"])
        raise OSError("database is down")

    facade.finalize_task.execute = _down
    facade.cancellation.get_stop_reason = _down


def test_success_that_cannot_be_written_is_handed_over_never_written_as_error(
    monkeypatch, handover_channel
):
    facade = _facade()
    statuses: list[str] = []
    _database_down_after_running(facade, statuses)
    _install_common(monkeypatch, facade=facade)

    worker_tasks.handle_task({})

    [record] = _intents(handover_channel)
    assert (record["task_id"], record["pid"]) == ("t1", os.getpid())
    assert record["outcome"] == "success"
    assert "ERROR" not in statuses
    final_write.on_task_error.assert_not_awaited()


def test_crash_without_a_database_is_handed_over_with_its_message(monkeypatch, handover_channel):
    facade = _facade()
    statuses: list[str] = []
    _database_down_after_running(facade, statuses)
    _install_common(monkeypatch, facade=facade, processor=_Processor(error=RuntimeError("boom")))

    worker_tasks.handle_task({})

    [record] = _intents(handover_channel)
    assert (record["outcome"], record["message"]) == ("crashed", "boom")
    assert statuses == []


def test_retry_after_an_ambiguous_commit_sends_the_event_without_hand_over(
    monkeypatch, handover_channel
):
    facade = _facade()
    attempts: list[str] = []

    async def _finalize(**kwargs):
        attempts.append(kwargs["status"])
        if len(attempts) == 1:
            raise OSError("connection lost during commit")
        return False

    facade.finalize_task.execute = _finalize
    facade.get_task = _UseCase(SimpleNamespace(
        status="SUCCESS", assigned_worker_id=worker_tasks.get_worker_id(), message=None
    ))
    _install_common(monkeypatch, facade=facade)

    worker_tasks.handle_task({})

    assert attempts == ["SUCCESS", "SUCCESS"]
    final_write.on_task_success.assert_awaited_once()
    assert _intents(handover_channel) == []


def test_execution_process_writes_the_peak_published_by_the_main_process(monkeypatch):
    facade = _facade()
    _install_common(monkeypatch, facade=facade)
    monkeypatch.setattr(worker_tasks, "read_published_peak", lambda: 3 * 2**30)

    worker_tasks.handle_task({})

    assert facade.finalize_task.calls[-1]["memory_peak_bytes"] == 3 * 2**30
