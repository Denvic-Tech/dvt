from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.task_worker import final_write
from services.task_worker.final_write import (
    OUTCOME_CRASHED,
    OUTCOME_ERROR,
    OUTCOME_SUCCESS,
    OUTCOME_TERMINATED,
    FinalWrite,
    FinalWriteDeps,
    TaskOutcome,
    persist_task_outcome,
)

from src.modules.task_execution.domain.types import TaskExecutionStatus, TaskTerminationReason
from src.pipeline.execution_mode import PipelineExecutionMode

WORKER = "worker-1"
USER_STOP = TaskTerminationReason.USER_STOP.value
OOM_GUARD = TaskTerminationReason.OOM_GUARD.value


class _Facade:
    """The task-execution facade boundary; every call is recorded in order."""

    def __init__(self, *, stop_reasons=(None,), finalize=(True,), row=None) -> None:
        self.calls: list[tuple] = []
        self.peaks: list[int | None] = []
        self._stop_reasons = list(stop_reasons)
        self._finalize = list(finalize)
        self.row = row
        self.cancellation = SimpleNamespace(get_stop_reason=self._get_stop_reason)
        self.finalize_task = SimpleNamespace(execute=self._finalize_execute)
        self.get_task = SimpleNamespace(execute=self._get_task)

    @staticmethod
    def _next(values: list):
        value = values.pop(0) if len(values) > 1 else values[0]
        if isinstance(value, Exception):
            raise value
        return value

    async def _get_stop_reason(self, *, task_id):
        self.calls.append(("stop_reason",))
        return self._next(self._stop_reasons)

    async def _finalize_execute(self, **kwargs):
        assert kwargs.pop("task_id") == "t1"
        assert kwargs.pop("worker_id") == WORKER
        self.peaks.append(kwargs.pop("memory_peak_bytes"))
        self.calls.append(("finalize", kwargs))
        return self._next(self._finalize)

    async def _get_task(self, *, task_id):
        self.calls.append(("get_task",))
        return self.row


class _Session:
    def __init__(self, log: list) -> None:
        self._log = log

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def commit(self):
        self._log.append("commit")


@pytest.fixture
def events(monkeypatch):
    mocks = SimpleNamespace(
        success=AsyncMock(), error=AsyncMock(), canceled=AsyncMock(), clear=AsyncMock()
    )
    monkeypatch.setattr(final_write, "on_task_success", mocks.success)
    monkeypatch.setattr(final_write, "on_task_error", mocks.error)
    monkeypatch.setattr(final_write, "on_task_canceled", mocks.canceled)
    monkeypatch.setattr(
        final_write.project_crud, "clear_project_graph_dirty_if_revision", mocks.clear
    )
    return mocks


def _task(*, full=False):
    return SimpleNamespace(
        task_id="t1",
        user_id="u1",
        project_id="p1",
        mode=PipelineExecutionMode.FULL if full else PipelineExecutionMode.METADATA_ONLY,
        changed_node_ids=["n1"] if full else None,
        graph_revision=7 if full else None,
    )


def _persist(
    facade, outcome, *, task="default", check_committed=False, sessions=None, peak=None
):
    deps = FinalWriteDeps(
        execution=facade,
        session_factory=lambda: _Session(sessions if sessions is not None else []),
        worker_id=WORKER,
        log=MagicMock(),
        memory_peak=lambda: peak,
    )
    task = _task() if task == "default" else task
    return asyncio.run(persist_task_outcome(
        outcome, task_id="t1", task=task, deps=deps, check_committed=check_committed
    )), deps.log


# --- with a working database: today's calls in today's order ------------------------------


def test_success_reads_the_stop_reason_writes_cleans_and_sends_one_event(events):
    facade = _Facade()
    sessions: list[str] = []

    result, _ = _persist(
        facade, TaskOutcome(OUTCOME_SUCCESS), task=_task(full=True), sessions=sessions
    )

    assert result is FinalWrite.WRITTEN
    assert facade.calls == [("stop_reason",), ("finalize", {"status": "SUCCESS"})]
    events.clear.assert_awaited_once()
    assert sessions == ["commit"]
    events.success.assert_awaited_once()


def test_rejected_success_rereads_the_stop_reason_and_becomes_cancelled(events):
    facade = _Facade(stop_reasons=(None, USER_STOP), finalize=(False, True))

    result, _ = _persist(facade, TaskOutcome(OUTCOME_SUCCESS))

    assert result is FinalWrite.WRITTEN
    assert facade.calls == [
        ("stop_reason",),
        ("finalize", {"status": "SUCCESS"}),
        ("stop_reason",),
        ("finalize", {"status": "CANCELLED", "termination_reason": USER_STOP}),
    ]
    events.canceled.assert_awaited_once()
    events.success.assert_not_awaited()


def test_timeout_committed_during_success_write_reports_error(events):
    facade = _Facade(stop_reasons=(None, TaskTerminationReason.TASK_TIMEOUT), finalize=(False, True))

    result, _ = _persist(facade, TaskOutcome(OUTCOME_SUCCESS))

    assert result is FinalWrite.WRITTEN
    assert facade.calls[-1] == (
        "finalize", {"status": "ERROR", "message": "Task terminated: TASK_TIMEOUT"}
    )
    events.error.assert_awaited_once()
    events.canceled.assert_not_awaited()


def test_rejected_success_without_a_stop_reason_is_not_writable(events):
    facade = _Facade(finalize=(False,))

    result, _ = _persist(facade, TaskOutcome(OUTCOME_SUCCESS))

    assert result is FinalWrite.NOT_WRITABLE
    assert ("get_task",) not in facade.calls
    events.success.assert_not_awaited()


def test_pipeline_error_writes_its_message(events):
    facade = _Facade()

    result, _ = _persist(facade, TaskOutcome(OUTCOME_ERROR, message="node failed"))

    assert result is FinalWrite.WRITTEN
    assert facade.calls == [
        ("stop_reason",),
        ("finalize", {"status": "ERROR", "message": "node failed"}),
    ]
    events.error.assert_awaited_once()
    assert events.error.await_args.args[1] == "node failed"


def test_stop_seen_by_the_final_read_wins_over_a_finished_pipeline(events):
    facade = _Facade(stop_reasons=(OOM_GUARD,))

    _persist(facade, TaskOutcome(OUTCOME_SUCCESS))

    assert facade.calls[-1] == (
        "finalize", {"status": "ERROR", "message": f"Task terminated: {OOM_GUARD}"}
    )


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (OOM_GUARD, {"status": "ERROR", "message": f"Task terminated: {OOM_GUARD}"}),
        (USER_STOP, {"status": "CANCELLED", "termination_reason": USER_STOP}),
    ],
)
def test_terminated_maps_the_reason_without_reading_it_again(events, reason, expected):
    facade = _Facade()

    result, _ = _persist(facade, TaskOutcome(OUTCOME_TERMINATED, reason=reason))

    assert result is FinalWrite.WRITTEN
    assert facade.calls == [("finalize", expected)]


@pytest.mark.parametrize(
    ("stored_reason", "expected"),
    [
        (USER_STOP, {"status": "CANCELLED", "termination_reason": USER_STOP}),
        (None, {"status": "ERROR", "message": "boom"}),
        (OOM_GUARD, {"status": "ERROR", "message": "boom"}),
    ],
)
def test_crash_reads_the_stop_reason_inside_the_write(events, stored_reason, expected):
    facade = _Facade(stop_reasons=(stored_reason,))

    _persist(facade, TaskOutcome(OUTCOME_CRASHED, message="boom"))

    assert facade.calls == [("stop_reason",), ("finalize", expected)]


# --- failures -------------------------------------------------------------------------------


def test_database_failure_raises_and_never_writes_error_for_a_success(events):
    facade = _Facade(finalize=(OSError("connection refused"),))

    with pytest.raises(OSError):
        _persist(facade, TaskOutcome(OUTCOME_SUCCESS))

    assert [call[1]["status"] for call in facade.calls if call[0] == "finalize"] == ["SUCCESS"]
    events.success.assert_not_awaited()
    events.error.assert_not_awaited()


def test_ambiguous_commit_counts_as_written_and_sends_the_event(events):
    row = SimpleNamespace(
        status=TaskExecutionStatus.SUCCESS, assigned_worker_id=WORKER, message=None
    )
    facade = _Facade(finalize=(False,), row=row)
    sessions: list[str] = []

    result, _ = _persist(
        facade,
        TaskOutcome(OUTCOME_SUCCESS),
        task=_task(full=True),
        check_committed=True,
        sessions=sessions,
    )

    assert result is FinalWrite.WRITTEN
    assert facade.calls == [
        ("stop_reason",), ("finalize", {"status": "SUCCESS"}), ("get_task",)
    ]
    assert sessions == ["commit"]
    events.success.assert_awaited_once()


def test_an_error_written_by_someone_else_is_not_taken_as_ours(events):
    row = SimpleNamespace(
        status=TaskExecutionStatus.ERROR,
        assigned_worker_id=WORKER,
        message="Task worker heartbeat was lost",
    )
    facade = _Facade(finalize=(False,), row=row)

    result, _ = _persist(
        facade, TaskOutcome(OUTCOME_ERROR, message="node failed"), check_committed=True
    )

    assert result is FinalWrite.NOT_WRITABLE
    events.error.assert_not_awaited()


@pytest.mark.parametrize(
    ("handed_over", "stored", "ours"),
    [
        ("node fai", "node failed", True),  # shortened to fit the channel record
        ("node failed", "node failed", True),
        ("", "node failed", False),
        ("node failed", "node", False),
    ],
)
def test_committed_error_matches_a_shortened_handed_over_message(
    events, handed_over, stored, ours
):
    row = SimpleNamespace(
        status=TaskExecutionStatus.ERROR, assigned_worker_id=WORKER, message=stored
    )
    facade = _Facade(finalize=(False,), row=row)

    result, _ = _persist(
        facade, TaskOutcome(OUTCOME_ERROR, message=handed_over), check_committed=True
    )

    assert (result is FinalWrite.WRITTEN) is ours


def test_graph_cleanup_failure_still_sends_the_success_event(events):
    events.clear.side_effect = OSError("database went away")
    facade = _Facade()

    result, log = _persist(facade, TaskOutcome(OUTCOME_SUCCESS), task=_task(full=True))

    assert result is FinalWrite.WRITTEN
    events.success.assert_awaited_once()
    log.exception.assert_called_once()


def test_without_the_payload_the_event_uses_the_row_and_cleanup_is_skipped(events):
    row = SimpleNamespace(task_id="t1", user_id="u1", project_id="p1", mode="FULL")
    facade = _Facade(row=row)

    result, log = _persist(facade, TaskOutcome(OUTCOME_SUCCESS), task=None)

    assert result is FinalWrite.WRITTEN
    events.success.assert_awaited_once()
    assert events.success.await_args.args[0] is row
    events.clear.assert_not_awaited()
    log.warning.assert_called_once()


@pytest.mark.parametrize(
    "outcome",
    [
        TaskOutcome(OUTCOME_SUCCESS),
        TaskOutcome(OUTCOME_ERROR, message="node failed"),
        TaskOutcome(OUTCOME_TERMINATED, reason=USER_STOP),
    ],
)
def test_every_terminal_write_carries_the_memory_peak(events, outcome):
    facade = _Facade()

    _persist(facade, outcome, peak=512 * 2**20)

    assert facade.peaks == [512 * 2**20]
