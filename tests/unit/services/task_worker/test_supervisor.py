from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import psycopg
import pytest
from billiard.exceptions import WorkerLostError
from celery.exceptions import Terminated
from celery.worker.request import Request

from services.task_worker import supervisor
from services.task_worker.final_write import FinalWrite, TaskOutcome
from services.task_worker.memory_probe import KillCounters

from src.modules.task_execution.domain.types import TaskTerminationReason
from src.modules.task_execution.domain.value_objects import TerminationDetail

PIPELINE = supervisor.PIPELINE_TASK_NAME
DEPENDENCY_INSTALL = "task_worker.install_extension_deps"
CHILD_PID = 4242
SIGKILL_TEXT = "Worker exited prematurely: signal 9 (SIGKILL) Job: 0."


def _finalized(task_id: str) -> SimpleNamespace:
    return SimpleNamespace(task_id=task_id, status="ERROR", termination_reason="WORKER_LOST")


class _FakePorts:
    def __init__(
        self,
        *,
        results: list[object] | None = None,
        intent_results: list[object] | None = None,
    ) -> None:
        # Each call takes the next result; an exception is raised.
        self.results = list(results or [_finalized("t1")])
        self.intent_results = list(intent_results or [FinalWrite.WRITTEN])
        self.finalize_calls: list[tuple[str, float]] = []
        self.terminations: list[tuple[supervisor.LostTermination, int | None]] = []
        self.intent_calls: list[tuple[str, TaskOutcome, object, float]] = []
        self.intent_peaks: list[int | None] = []
        self.published: list[object] = []
        self.clock = lambda: 0.0

    async def finalize_lost_execution(self, task_id: str, *, termination, memory_peak_bytes):
        self.finalize_calls.append((task_id, self.clock()))
        self.terminations.append((termination, memory_peak_bytes))
        return _next(self.results)

    async def persist_intent(self, task_id, outcome, payload, log, memory_peak_bytes):
        self.intent_calls.append((task_id, outcome, payload, self.clock()))
        self.intent_peaks.append(memory_peak_bytes)
        return _next(self.intent_results)

    async def publish_terminal_event(self, execution) -> None:
        self.published.append(execution)

    async def aclose(self) -> None:
        return None


def _next(results: list[object]) -> object:
    result = results.pop(0)
    if isinstance(result, Exception):
        raise result
    return result


class _Harness:
    def __init__(self, ports: _FakePorts) -> None:
        self.now = 0.0
        self.active_request_ids: set[str] | None = set()
        self.closing = False
        self.exits: list[str] = []
        self.peaks: dict[tuple[str, int | None], int] = {}
        self.limit: int | None = None
        self.channel = supervisor.ExecutionChannel.open()
        self.record = supervisor.ExecutionRecord()
        self.ports = ports
        ports.clock = lambda: self.now
        self.supervisor = supervisor.ExecutionSupervisor(
            channel=self.channel,
            record=self.record,
            ports=ports,
            active_request_ids=lambda: self.active_request_ids,
            unfinished_request_ids=lambda: self.active_request_ids,
            is_closing=lambda: self.closing,
            exit_process=self.exits.append,
            clock=lambda: self.now,
            peak_of=lambda request_id, pid: self.peaks.get((request_id, pid)),
            memory_limit=lambda: self.limit,
        )
        self.supervisor.TICK_SEC = 0.0

    def accept(self, request_id: str, task_name: str = PIPELINE, payload=None) -> None:
        self.record.accept(
            request_id=request_id, task_name=task_name, child_pid=CHILD_PID, payload=payload
        )
        self.active_request_ids = {request_id}

    def child_writes(self, kind: str, **fields) -> None:
        assert self.channel.write(kind, **fields)

    def claimed_then_lost(
        self, task_id: str, *, pid: int = CHILD_PID, sigkill: bool = True, **deltas
    ) -> None:
        self.child_writes("claimed", task_id=task_id, pid=pid)
        self.child_writes(
            "lost",
            task_id=task_id,
            task_name=PIPELINE,
            pid=pid,
            reason="signal 9",
            sigkill=sigkill,
            **deltas,
        )

    def view(self) -> supervisor.ExecutionSlotView:
        return self.record.slot_view(is_ready=True)

    def close(self) -> None:
        self.supervisor.close()
        os.close(self.channel.read_fd)
        os.close(self.channel.write_fd)


@pytest.fixture
def harness():
    created: list[_Harness] = []

    def _make(ports: _FakePorts | None = None) -> _Harness:
        created.append(_Harness(ports or _FakePorts()))
        return created[-1]

    yield _make
    for item in created:
        item.close()


@pytest.fixture
def channel():
    opened = supervisor.ExecutionChannel.open()
    yield opened
    os.close(opened.read_fd)
    os.close(opened.write_fd)


# --- channel framing -------------------------------------------------------------------


@pytest.mark.parametrize("text", ["x" * 10_000, "ж" * 3_000])
def test_record_over_the_limit_is_truncated_to_one_valid_line(channel, text):
    assert channel.write("lost", task_id="t1", task_name=PIPELINE, reason=text)

    raw = os.read(channel.read_fd, 65536)
    assert len(raw) <= supervisor.RECORD_LIMIT_BYTES
    assert raw.endswith(b"\n") and raw.count(b"\n") == 1
    record = json.loads(raw)
    assert record["task_id"] == "t1"
    assert record["task_name"] == PIPELINE
    assert 0 < len(record["reason"]) < len(text)
    assert text.startswith(record["reason"])


def test_two_records_arrive_as_two_and_a_malformed_line_is_skipped(channel):
    channel.write("claimed", task_id="t1", pid=1)
    os.write(channel.write_fd, b"not json\n")
    channel.write("finished", task_id="t1", pid=1)

    records = channel.read_records()

    assert [(record["kind"], record["task_id"]) for record in records] == [
        ("claimed", "t1"),
        ("finished", "t1"),
    ]
    assert all(record["v"] == supervisor.RECORD_VERSION for record in records)


def test_unknown_record_kind_is_ignored(harness):
    h = harness()
    h.accept("t1")
    h.child_writes("intent", task_id="t1", pid=CHILD_PID, status="SUCCESS")

    h.supervisor.run_once()

    assert h.view() == supervisor.ExecutionSlotView(
        active_task_id=None, is_busy=True, available_slots=0
    )
    assert h.supervisor.pending_task_ids == ()


# --- execution record lifecycle ---------------------------------------------------------


def test_pipeline_request_shows_its_task_only_after_the_claim(harness):
    h = harness()
    assert h.view() == supervisor.ExecutionSlotView(None, False, 1)

    h.accept("t1")
    assert h.view() == supervisor.ExecutionSlotView(None, True, 0)

    h.child_writes("claimed", task_id="t1", pid=CHILD_PID)
    h.supervisor.run_once()
    assert h.view() == supervisor.ExecutionSlotView("t1", True, 0)

    h.child_writes("finished", task_id="t1", pid=CHILD_PID)
    h.supervisor.run_once()
    assert h.view() == supervisor.ExecutionSlotView(None, False, 1)


def test_dependency_install_request_is_busy_without_an_active_task(harness):
    h = harness()
    h.accept("celery-id", task_name=DEPENDENCY_INSTALL)
    h.supervisor.run_once()

    assert h.view() == supervisor.ExecutionSlotView(None, True, 0)

    h.child_writes("finished", task_id="celery-id", pid=CHILD_PID)
    h.supervisor.run_once()
    assert h.view() == supervisor.ExecutionSlotView(None, False, 1)


def test_records_for_another_request_or_process_do_not_change_the_current_one(harness):
    h = harness()
    h.accept("t2")
    h.child_writes("finished", task_id="t1", pid=CHILD_PID)
    h.child_writes("claimed", task_id="t2", pid=CHILD_PID + 1)
    h.child_writes("finished", task_id="t2", pid=CHILD_PID + 1)

    h.supervisor.run_once()

    assert h.view() == supervisor.ExecutionSlotView(None, True, 0)


def test_backstop_ends_a_request_celery_no_longer_runs(harness):
    h = harness()
    h.accept("t1")
    h.active_request_ids = None  # the hub thread changed the set while it was read
    h.supervisor.run_once()
    assert h.view().is_busy is True

    h.active_request_ids = set()
    h.supervisor.run_once()
    assert h.view() == supervisor.ExecutionSlotView(None, False, 1)


def test_backstop_keeps_a_newer_acceptance_of_the_same_task_id():
    record = supervisor.ExecutionRecord()
    record.accept(request_id="t1", task_name=PIPELINE, child_pid=1)
    stale = record.snapshot()
    record.accept(request_id="t1", task_name=PIPELINE, child_pid=2)

    assert record.end_if_current(stale) is False
    assert record.snapshot().child_pid == 2


# --- request hooks on the hub thread -----------------------------------------------------


@pytest.fixture
def hooks(monkeypatch, channel):
    record = supervisor.ExecutionRecord()
    monkeypatch.setattr(supervisor, "_record", record)
    monkeypatch.setattr(supervisor, "_channel", channel)
    base_calls: list[str] = []
    monkeypatch.setattr(
        Request, "on_accepted", lambda self, pid, time_accepted: base_calls.append("accepted")
    )
    monkeypatch.setattr(
        Request,
        "on_failure",
        lambda self, exc_info, send_failed_event=True, return_ok=False: base_calls.append(
            "failure"
        ),
    )
    monkeypatch.setattr(supervisor, "_supervisor", object())
    monkeypatch.setattr(supervisor, "_closing", False)
    monkeypatch.setattr(supervisor, "_stop_taking_tasks", lambda: base_calls.append("stop"))
    request = object.__new__(supervisor.SupervisedRequest)
    request.id = "t1"
    request.name = PIPELINE
    request.worker_pid = CHILD_PID
    request._args = [{"task_id": "t1"}]
    return SimpleNamespace(request=request, record=record, channel=channel, base_calls=base_calls)


def test_accepted_request_keeps_a_reference_to_its_payload(hooks):
    hooks.request.on_accepted(CHILD_PID, 0.0)

    state = hooks.record.snapshot()
    assert (state.request_id, state.child_pid) == ("t1", CHILD_PID)
    assert hooks.record.payload_of(request_id="t1", child_pid=CHILD_PID) is hooks.request.args[0]


@pytest.mark.parametrize("task_name", [PIPELINE, DEPENDENCY_INSTALL])
def test_unclean_death_closes_the_worker_before_celery_handles_it(hooks, task_name):
    hooks.request.name = task_name
    hooks.request.on_accepted(CHILD_PID, 0.0)

    hooks.request.on_failure(SimpleNamespace(exception=WorkerLostError("signal 9 (SIGKILL)")))

    assert supervisor.is_closing() is True
    assert hooks.base_calls == ["accepted", "stop", "failure"]
    assert hooks.record.snapshot().is_busy is False
    [record] = hooks.channel.read_records()
    assert record["kind"] == "lost"
    assert (record["task_id"], record["task_name"], record["pid"]) == ("t1", task_name, CHILD_PID)


def test_a_failing_stop_hook_never_skips_the_lost_record_or_celery(hooks, monkeypatch):
    def _broken():
        raise RuntimeError("consumer is gone")

    monkeypatch.setattr(supervisor, "_stop_taking_tasks", _broken)

    hooks.request.on_failure(SimpleNamespace(exception=WorkerLostError("lost")))

    assert supervisor.is_closing() is True
    assert [record["kind"] for record in hooks.channel.read_records()] == ["lost"]
    assert hooks.base_calls == ["failure"]


def test_other_failures_end_the_request_without_a_lost_record(hooks):
    hooks.request.on_accepted(CHILD_PID, 0.0)

    hooks.request.on_failure(SimpleNamespace(exception=RuntimeError("task failed")))

    assert hooks.record.snapshot().is_busy is False
    assert hooks.channel.read_records() == []
    assert supervisor.is_closing() is False
    assert hooks.base_calls == ["accepted", "failure"]


def test_a_supervisor_error_never_skips_celery_failure_handling(hooks, monkeypatch):
    def _broken(**_kwargs):
        raise RuntimeError("supervisor bug")

    monkeypatch.setattr(hooks.record, "end", _broken)

    hooks.request.on_failure(SimpleNamespace(exception=WorkerLostError("lost")))

    assert hooks.base_calls == ["stop", "failure"]


# --- reports from the execution process ----------------------------------------------------


def test_execution_process_reports_go_through_the_channel(monkeypatch, harness):
    h = harness()
    h.channel.owner_pid = os.getpid() + 1  # this test process plays the execution process
    monkeypatch.setattr(supervisor, "_channel", h.channel)
    h.record.accept(request_id="t1", task_name=PIPELINE, child_pid=os.getpid())
    h.active_request_ids = {"t1"}

    supervisor.report_claimed("t1")
    h.supervisor.run_once()
    assert h.view().active_task_id == "t1"

    supervisor.report_finished("t1")
    h.supervisor.run_once()
    assert h.view().is_busy is False


def test_solo_pool_reports_update_the_record_in_process(monkeypatch):
    record = supervisor.ExecutionRecord()
    monkeypatch.setattr(supervisor, "_record", record)
    monkeypatch.setattr(supervisor, "_channel", None)
    record.accept(request_id="t1", task_name=PIPELINE, child_pid=os.getpid())

    supervisor.report_claimed("t1")
    assert supervisor.execution_slot_view(is_ready=True).active_task_id == "t1"

    supervisor.report_finished("t1")
    assert supervisor.execution_slot_view(is_ready=True) == supervisor.ExecutionSlotView(
        None, False, 1
    )


# --- lost execution handling ------------------------------------------------------------


def test_lost_pipeline_execution_is_finalized_and_its_event_published_once(harness):
    finalized = _finalized("t1")
    h = harness(_FakePorts(results=[finalized]))
    h.claimed_then_lost("t1")
    h.child_writes("lost", task_id="t1", task_name=PIPELINE, pid=CHILD_PID, reason="again")

    h.supervisor.run_once()
    h.supervisor.run_once()

    assert h.ports.finalize_calls == [("t1", 0.0)]
    assert h.ports.published == [finalized]
    assert h.supervisor.pending_task_ids == ()


def test_failing_lost_write_is_retried_with_back_off_until_it_succeeds(harness):
    finalized = _finalized("t1")
    h = harness(_FakePorts(results=[
        OSError("database is down"), TimeoutError(), finalized,
    ]))
    h.claimed_then_lost("t1")

    for now in (0.0, 0.5, 1.0, 2.5, 3.0, 4.0):
        h.now = now
        h.supervisor.run_once()

    assert [at for _, at in h.ports.finalize_calls] == [0.0, 1.0, 3.0]
    assert h.ports.published == [finalized]
    assert h.supervisor.pending_task_ids == ()


def test_lost_write_that_changed_nothing_publishes_no_event(harness):
    h = harness(_FakePorts(results=[None]))
    h.claimed_then_lost("t1")

    h.supervisor.run_once()

    assert h.ports.finalize_calls == [("t1", 0.0)]
    assert h.ports.published == []


def test_lost_dependency_install_gets_no_database_write(harness):
    h = harness()
    h.child_writes(
        "lost", task_id="celery-id", task_name=DEPENDENCY_INSTALL, pid=CHILD_PID, reason="x"
    )

    h.supervisor.run_once()

    assert h.ports.finalize_calls == []
    assert h.supervisor.pending_task_ids == ()


def test_database_ports_use_their_own_engine_with_timeouts(monkeypatch):
    seen: dict[str, object] = {}

    async def _connect(*_args, **kwargs):
        seen.update(kwargs)
        raise ConnectionRefusedError("no database in unit tests")

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(_connect))
    ports = supervisor.DatabaseLostExecutionPorts(celery_app=SimpleNamespace())

    async def _attempt() -> None:
        with pytest.raises(ConnectionRefusedError):
            await ports.finalize_lost_execution(
                "t1",
                termination=supervisor.LostTermination(
                    TaskTerminationReason.WORKER_LOST, supervisor.WORKER_LOST_MESSAGE
                ),
                memory_peak_bytes=None,
            )
        await ports.aclose()

    asyncio.run(_attempt())

    assert type(ports._engine.pool).__name__ == "NullPool"
    assert seen["connect_timeout"] == ports.CONNECT_TIMEOUT_SEC
    assert seen["prepare_threshold"] is None
    assert (
        seen["keepalives"], seen["keepalives_idle"], seen["keepalives_interval"],
        seen["keepalives_count"], seen["tcp_user_timeout"],
    ) == (1, 5, 2, 3, 15_000)
    libpq_keywords = {option.keyword.decode() for option in psycopg.pq.Conninfo.get_defaults()}
    assert {"keepalives_idle", "tcp_user_timeout"} <= libpq_keywords
    assert "statement_timeout=" in seen["options"] and "lock_timeout=" in seen["options"]


# --- claims that arrive before the hub recorded the request ---------------------------------


def test_claim_before_acceptance_is_applied_on_a_later_tick(harness):
    h = harness()
    h.child_writes("claimed", task_id="t1", pid=CHILD_PID)
    h.supervisor.run_once()
    assert h.supervisor.early_claims == (("t1", CHILD_PID),)

    h.accept("t1")
    h.supervisor.run_once()

    assert h.view().active_task_id == "t1"
    assert h.supervisor.early_claims == ()


def test_early_claim_is_dropped_when_its_request_ends_or_grows_stale(harness):
    h = harness()
    h.child_writes("claimed", task_id="t1", pid=CHILD_PID)
    h.child_writes("finished", task_id="t1", pid=CHILD_PID)
    h.child_writes("claimed", task_id="t2", pid=CHILD_PID + 1)
    h.supervisor.run_once()
    assert h.supervisor.early_claims == (("t2", CHILD_PID + 1),)

    h.now = h.supervisor.EARLY_CLAIM_TTL_SEC + 1
    h.supervisor.run_once()
    assert h.supervisor.early_claims == ()


# --- outcomes handed over by the execution process ------------------------------------------


def _write_intent(h, task_id="t1", *, outcome="success", pid=CHILD_PID, **fields):
    h.child_writes("intent", task_id=task_id, pid=pid, outcome=outcome, **fields)


def test_intent_is_retried_until_the_database_answers(harness):
    payload = {"task_id": "t1"}
    h = harness(_FakePorts(intent_results=[OSError("down"), TimeoutError(), FinalWrite.WRITTEN]))
    h.accept("t1", payload=payload)
    _write_intent(h, outcome="error", message="node failed")

    for now in (0.0, 0.5, 1.0, 2.5, 3.0, 4.0):
        h.now = now
        h.supervisor.run_once()

    assert [call[3] for call in h.ports.intent_calls] == [0.0, 1.0, 3.0]
    task_id, outcome, received_payload, _ = h.ports.intent_calls[0]
    assert (task_id, outcome) == ("t1", TaskOutcome("error", message="node failed"))
    assert received_payload is payload
    assert h.supervisor.pending_task_ids == ()


def test_intent_that_is_not_writable_is_dropped(harness):
    h = harness(_FakePorts(intent_results=[FinalWrite.NOT_WRITABLE]))
    _write_intent(h)

    h.supervisor.run_once()
    h.supervisor.run_once()

    assert len(h.ports.intent_calls) == 1
    assert h.supervisor.pending_task_ids == ()


def test_intent_without_its_request_is_written_without_payload(harness):
    h = harness()
    h.accept("t1", payload={"task_id": "t1"})
    _write_intent(h, pid=CHILD_PID + 1)  # another process than the recorded one

    h.supervisor.run_once()

    assert h.ports.intent_calls[0][2] is None


def test_intent_wins_over_a_lost_record_for_the_same_task(harness):
    h = harness(_FakePorts(intent_results=[OSError("down"), FinalWrite.WRITTEN]))
    _write_intent(h)
    h.claimed_then_lost("t1")

    for now in (0.0, 1.0):
        h.now = now
        h.supervisor.run_once()

    assert len(h.ports.intent_calls) == 2
    assert h.ports.finalize_calls == []


# --- exit after an unclean death --------------------------------------------------------------


def test_exit_waits_for_the_final_write_and_for_running_requests(harness):
    h = harness(_FakePorts(results=[OSError("down"), _finalized("t1")]))
    h.closing = True
    h.claimed_then_lost("t1")
    h.supervisor.run_once()
    assert h.exits == []  # the write has not been answered

    h.accept("t2")  # a request already reserved before the queues were cancelled
    h.now = 1.0
    h.supervisor.run_once()
    assert h.ports.finalize_calls == [("t1", 0.0), ("t1", 1.0)]
    assert h.exits == []

    h.record.end(request_id="t2")
    h.supervisor.run_once()
    assert h.exits == []  # Celery still lists the request

    h.active_request_ids = set()
    h.supervisor.run_once()
    assert len(h.exits) == 1


def test_exit_waits_for_a_lost_record_written_during_the_iteration(harness):
    h = harness()
    h.closing = True
    h.child_writes("claimed", task_id="t1", pid=CHILD_PID)

    def _hub_finishes_the_failure_meanwhile() -> set[str]:
        # The hub thread writes the record, ends the request and only then Celery drops it.
        if not h.ports.finalize_calls and not h.supervisor.pending_task_ids:
            h.child_writes(
                "lost", task_id="t1", task_name=PIPELINE, pid=CHILD_PID, reason="signal 9"
            )
        return set()

    h.supervisor._unfinished_request_ids = _hub_finishes_the_failure_meanwhile
    h.supervisor.run_once()
    assert h.exits == []

    h.supervisor.run_once()
    assert h.ports.finalize_calls == [("t1", 0.0)]
    assert len(h.exits) == 1


def test_no_exit_while_celery_request_sets_cannot_be_read(harness):
    h = harness()
    h.closing = True
    h.active_request_ids = None

    h.supervisor.run_once()

    assert h.exits == []


def test_a_worker_that_is_not_closing_never_exits(harness):
    h = harness()
    h.supervisor.run_once()
    assert h.exits == []


def test_closing_supervisor_reports_to_stderr_instead_of_loguru(harness, monkeypatch, capfd):
    def _wedged(*_args, **_kwargs):
        raise AssertionError("loguru must not be called while the worker is closing")

    monkeypatch.setattr(
        supervisor, "logger", SimpleNamespace(info=_wedged, error=_wedged, warning=_wedged,
                                              exception=_wedged, debug=_wedged)
    )
    h = harness()
    h.closing = True
    h.claimed_then_lost("t1")
    h.child_writes("lost", task_id="c1", task_name=DEPENDENCY_INSTALL, pid=CHILD_PID)

    h.supervisor.run_once()

    assert h.ports.finalize_calls == [("t1", 0.0)]
    assert "Finalized task after unexpected Celery execution child loss" in capfd.readouterr().err
    assert len(h.exits) == 1


def test_supervisor_cannot_start_without_the_execution_channel(monkeypatch):
    monkeypatch.setattr(supervisor, "_channel", None)
    monkeypatch.setattr(supervisor, "_supervisor", None)

    with pytest.raises(RuntimeError):
        supervisor.start_supervisor(_FakePorts(), stop_taking_tasks=lambda: None)


# --- terminated requests (revoke-terminate) -----------------------------------------------------


def test_terminated_request_whose_task_function_did_not_finish_closes_the_worker(hooks):
    hooks.request.on_accepted(CHILD_PID, 0.0)

    hooks.request.on_failure(SimpleNamespace(exception=Terminated(15)))

    assert supervisor.is_closing() is True
    assert hooks.base_calls == ["accepted", "stop", "failure"]
    assert hooks.channel.read_records() == []  # the Orchestrator owns the row: no WORKER_LOST
    assert hooks.record.snapshot().is_busy is False


def test_terminated_request_after_its_finished_record_is_a_clean_end(hooks):
    hooks.request.on_accepted(CHILD_PID, 0.0)
    hooks.record.end(request_id="t1", child_pid=CHILD_PID)  # the supervisor applied ``finished``

    hooks.request.on_failure(SimpleNamespace(exception=Terminated(15)))

    assert supervisor.is_closing() is False
    assert hooks.base_calls == ["accepted", "failure"]


def test_unclean_death_writes_and_ends_before_it_stops_taking_tasks(hooks, monkeypatch):
    seen: list[tuple] = []

    def _stop() -> None:
        seen.append((
            supervisor.is_closing(),
            [record["kind"] for record in hooks.channel.read_records()],
            hooks.record.snapshot().is_busy,
        ))

    monkeypatch.setattr(supervisor, "_stop_taking_tasks", _stop)
    hooks.request.on_accepted(CHILD_PID, 0.0)

    hooks.request.on_failure(SimpleNamespace(exception=WorkerLostError("signal 9")))

    assert seen == [(True, ["lost"], False)]


def test_revoke_marks_the_request_and_the_backstop_keeps_it_until_it_finishes(harness):
    h = harness()
    h.accept("t1")
    assert h.record.mark_terminating(request_id="t1", child_pid=CHILD_PID)
    h.active_request_ids = set()  # Celery forgets a terminated request at once

    h.supervisor.run_once()
    assert h.view().is_busy is True

    h.child_writes("finished", task_id="t1", pid=CHILD_PID)
    h.supervisor.run_once()
    assert h.view().is_busy is False


def test_revoke_before_acceptance_is_recorded_as_terminating(hooks):
    hooks.request._terminate_on_ack = (object(), 15)

    hooks.request.on_accepted(CHILD_PID, 0.0)

    assert hooks.record.snapshot().terminating is True


# --- owner fence, payloads, refresh failure ---------------------------------------------------


def test_lost_process_without_a_claim_record_still_gets_the_fenced_write(harness):
    # The repository fence (this worker's id) decides; a refused write returns None.
    h = harness(_FakePorts(results=[None]))
    h.child_writes("lost", task_id="t1", task_name=PIPELINE, pid=CHILD_PID, reason="signal 9")

    h.supervisor.run_once()

    assert h.ports.finalize_calls == [("t1", 0.0)]
    assert h.ports.published == []
    assert h.supervisor.pending_task_ids == ()


def test_payload_of_an_intent_survives_the_next_acceptance():
    record = supervisor.ExecutionRecord()
    first, second, third = {"task_id": "t1"}, {"task_id": "t2"}, {"task_id": "t3"}
    record.accept(request_id="t1", task_name=PIPELINE, child_pid=1, payload=first)
    record.accept(request_id="t2", task_name=PIPELINE, child_pid=2, payload=second)

    assert record.payload_of(request_id="t1", child_pid=1) is first
    assert record.payload_of(request_id="t1", child_pid=2) is None

    record.accept(request_id="t3", task_name=PIPELINE, child_pid=3, payload=third)
    assert record.payload_of(request_id="t1", child_pid=1) is None
    assert record.payload_of(request_id="t2", child_pid=2) is second


@pytest.fixture
def running_supervisor(monkeypatch, harness):
    h = harness()
    stops: list[str] = []
    monkeypatch.setattr(supervisor, "_supervisor", h.supervisor)
    monkeypatch.setattr(supervisor, "_closing", False)
    monkeypatch.setattr(supervisor, "_stop_taking_tasks", lambda: stops.append("stop"))
    return SimpleNamespace(h=h, stops=stops)


def test_refresh_failure_exits_at_once_when_no_final_write_is_owed(running_supervisor):
    assert supervisor.close_when_settled("refresh failed") is False
    assert supervisor.is_closing() is False
    assert running_supervisor.stops == []


def test_refresh_failure_waits_for_an_owed_final_write(running_supervisor):
    # A record not read yet counts: it may be an intent.
    running_supervisor.h.child_writes("intent", task_id="t1", pid=CHILD_PID, outcome="success")

    assert supervisor.close_when_settled("refresh failed") is True
    assert supervisor.close_when_settled("refresh failed") is True

    assert supervisor.is_closing() is True
    assert running_supervisor.stops == ["stop"]


def test_refresh_failure_without_a_supervisor_exits_at_once(monkeypatch):
    monkeypatch.setattr(supervisor, "_supervisor", None)
    assert supervisor.close_when_settled("refresh failed") is False


# --- kernel memory-kill attribution ------------------------------------------------------------


class _CounterProbe:
    def __init__(self, *readings) -> None:
        self.readings = list(readings)

    def kill_counters(self):
        reading = self.readings.pop(0)
        if isinstance(reading, Exception):
            raise reading
        return reading


@pytest.mark.parametrize(
    ("readings", "deltas"),
    [
        ((KillCounters(oom_kill=3, oom=5), KillCounters(oom_kill=4, oom=6)), (1, 1)),
        ((KillCounters(oom_kill=3, oom=None), KillCounters(oom_kill=4, oom=None)), (1, None)),
        ((None, KillCounters(oom_kill=4, oom=6)), (None, None)),
        ((OSError("gone"), KillCounters(oom_kill=4, oom=6)), (None, None)),
    ],
)
def test_lost_record_carries_the_kill_counter_deltas_of_the_request(
    hooks, monkeypatch, readings, deltas
):
    monkeypatch.setattr(supervisor, "_memory_probe", _CounterProbe(*readings))
    hooks.request.on_accepted(CHILD_PID, 0.0)

    hooks.request.on_failure(SimpleNamespace(exception=WorkerLostError("signal 9")))

    [record] = hooks.channel.read_records()
    assert (record["oom_kill_delta"], record["oom_delta"]) == deltas
    assert record["sigkill"] is False  # not billiard's text for a SIGKILL
    assert hooks.base_calls == ["accepted", "stop", "failure"]


def test_a_failing_probe_at_the_loss_never_reaches_celery(hooks, monkeypatch):
    monkeypatch.setattr(
        supervisor, "_memory_probe", _CounterProbe(KillCounters(1, 1), RuntimeError("bug"))
    )
    hooks.request.on_accepted(CHILD_PID, 0.0)

    hooks.request.on_failure(SimpleNamespace(exception=WorkerLostError("signal 9")))

    [record] = hooks.channel.read_records()
    assert record["oom_kill_delta"] is None
    assert hooks.base_calls == ["accepted", "stop", "failure"]


@pytest.mark.parametrize(
    ("deltas", "reason", "scope", "message"),
    [
        ({"oom_kill_delta": 1, "oom_delta": 1}, "OOM_GUARD", "container",
         supervisor.OOM_MESSAGE_CONTAINER),
        ({"oom_kill_delta": 1, "oom_delta": 0}, "OOM_GUARD", "host", supervisor.OOM_MESSAGE_HOST),
        ({"oom_kill_delta": 2, "oom_delta": None}, "OOM_GUARD", None,
         supervisor.OOM_MESSAGE_UNKNOWN_SCOPE),
    ],
)
def test_kernel_memory_kill_is_written_as_oom_guard_with_detail_and_peak(
    harness, deltas, reason, scope, message
):
    h = harness()
    h.peaks[("t1", CHILD_PID)] = 900 * 2**20
    h.limit = 2**30
    h.claimed_then_lost("t1", **deltas)

    h.supervisor.run_once()

    [(termination, peak)] = h.ports.terminations
    assert (termination.reason, termination.message) == (reason, message)
    # memory_bytes is the request's peak, not a sample taken after the kill.
    assert termination.detail == TerminationDetail(
        mechanism="kernel", scope=scope, memory_bytes=900 * 2**20, memory_limit_bytes=2**30
    )
    assert peak == 900 * 2**20


@pytest.mark.parametrize(
    ("sigkill", "deltas"),
    [
        (True, {"oom_kill_delta": 0, "oom_delta": 0}),
        (True, {}),
        # Another process was OOM-killed, but this one died otherwise (e.g. SIGSEGV).
        (False, {"oom_kill_delta": 1, "oom_delta": 1}),
    ],
)
def test_lost_process_without_a_kernel_kill_is_worker_lost(harness, sigkill, deltas):
    h = harness()
    h.peaks[("t1", CHILD_PID)] = 7
    h.claimed_then_lost("t1", sigkill=sigkill, **deltas)

    h.supervisor.run_once()

    [(termination, peak)] = h.ports.terminations
    assert termination == supervisor.LostTermination(
        TaskTerminationReason.WORKER_LOST, supervisor.WORKER_LOST_MESSAGE
    )
    assert peak == 7


def test_handed_over_outcome_is_written_with_the_sampled_peak(harness):
    h = harness()
    h.peaks[("t1", CHILD_PID)] = 11
    h.child_writes("intent", task_id="t1", pid=CHILD_PID, outcome="success")

    h.supervisor.run_once()

    assert h.ports.intent_peaks == [11]


def test_database_ports_fence_the_lost_write_on_this_worker(monkeypatch):
    calls: list[dict] = []

    async def _execute(**kwargs):
        calls.append(kwargs)

    ports = supervisor.DatabaseLostExecutionPorts(celery_app=SimpleNamespace())
    monkeypatch.setattr(ports._execution.finalize_reconciled, "execute", _execute)
    detail = TerminationDetail(mechanism="kernel", scope="host")

    asyncio.run(ports.finalize_lost_execution(
        "t1",
        termination=supervisor.LostTermination(
            TaskTerminationReason.OOM_GUARD, supervisor.OOM_MESSAGE_HOST, detail
        ),
        memory_peak_bytes=99,
    ))
    asyncio.run(ports.aclose())

    assert calls == [{
        "task_id": "t1",
        "termination_reason": TaskTerminationReason.OOM_GUARD,
        "message": supervisor.OOM_MESSAGE_HOST,
        "termination_detail": detail,
        "memory_peak_bytes": 99,
        "expected_worker_id": ports._worker_id,
    }]


@pytest.mark.parametrize(
    ("text", "sigkill"),
    [
        (SIGKILL_TEXT, True),
        ("Worker exited prematurely: signal 11 (SIGSEGV) Job: 0.", False),
        ("Worker exited prematurely: exitcode 1 Job: 0.", False),
        ("Worker exited prematurely: signal 99 Job: 0.", False),
        ("Could not start worker processes", False),
    ],
)
def test_sigkill_is_read_from_billiards_worker_lost_text(text, sigkill):
    assert supervisor.died_from_sigkill(WorkerLostError(text)) is sigkill


def test_billiard_builds_the_text_the_sigkill_check_expects():
    from billiard.common import human_status

    # The format of billiard 4.3.2's mark_as_worker_lost.
    text = f"Worker exited prematurely: {human_status(-9)} Job: 0."
    assert supervisor.died_from_sigkill(WorkerLostError(text)) is True


def test_hub_marks_a_sigkill_death_in_the_lost_record(hooks):
    hooks.request.on_accepted(CHILD_PID, 0.0)

    hooks.request.on_failure(SimpleNamespace(exception=WorkerLostError(SIGKILL_TEXT)))

    [record] = hooks.channel.read_records()
    assert record["sigkill"] is True


def test_pending_write_keeps_its_peak_when_the_sampler_forgets_the_request(harness):
    h = harness(_FakePorts(results=[OSError("database is down"), _finalized("t1")]))
    h.peaks[("t1", CHILD_PID)] = 500
    h.claimed_then_lost("t1")
    h.supervisor.run_once()  # the first attempt fails

    h.peaks.clear()  # newer requests pushed it out of the sampler
    h.now = 1.0
    h.supervisor.run_once()

    assert [peak for _termination, peak in h.ports.terminations] == [500, 500]


def test_pending_write_takes_a_newer_peak_while_the_sampler_has_one(harness):
    h = harness(_FakePorts(intent_results=[OSError("database is down"), FinalWrite.WRITTEN]))
    h.child_writes("intent", task_id="t1", pid=CHILD_PID, outcome="success")
    h.supervisor.run_once()  # no peak yet

    h.peaks[("t1", CHILD_PID)] = 800
    h.now = 1.0
    h.supervisor.run_once()

    assert h.ports.intent_peaks == [None, 800]
