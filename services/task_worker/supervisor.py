"""MainProcess supervision of the one Celery execution process of a Task Worker.

The prefork MainProcess stays alive while each execution process runs one task and is
replaced. The MainProcess keeps its own record of the running request, learns from the
execution process through a pipe created before the pool forks, and on a supervisor thread
that owns all of its resources writes the final states the execution process could not:
the WORKER_LOST state of a lost process and a handed-over outcome (``intent``). After an
unclean death of the execution process the worker stops taking tasks, finishes those writes
and exits, so that the restart policy starts a clean container.

Fork safety: the MainProcess forks a new execution process after every task, and a lock
held by another thread at that instant stays locked in the new process. Nothing here
shares a lock with the execution process, and the supervisor thread uses only objects
it owns.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import select
import threading
import time
import traceback
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, replace
from typing import Any, NoReturn, Protocol

import redis.asyncio as redis_asyncio
from billiard.einfo import ExceptionWithTraceback
from billiard.exceptions import WorkerLostError
from celery.exceptions import Terminated
from celery.worker import state as celery_worker_state
from celery.worker.request import Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import configure_mappers
from sqlalchemy.pool import NullPool

from services.task_worker.deps.pipeline_callbacks import on_task_canceled, on_task_error
from services.task_worker.final_write import (
    OUTCOME_KINDS,
    FinalWrite,
    FinalWriteDeps,
    TaskOutcome,
    persist_task_outcome,
)
from services.task_worker.helpers import get_worker_id

from src.db.engine import _custom_json_serializer
from src.logger import logger
from src.modules.task_execution.domain.entities import TaskExecution
from src.modules.task_execution.domain.types import TaskExecutionStatus, TaskTerminationReason
from src.modules.task_execution.facade import build_task_execution_facade
from src.schemas.internal import TaskInternal

import config

PIPELINE_TASK_NAME = "task_worker.handle_task"
WORKER_LOST_MESSAGE = "Celery execution child exited unexpectedly"

# The kernel writes at most PIPE_BUF (4096 on Linux) bytes to a pipe atomically, so a
# killed writer cannot leave half a record behind for the next execution process.
RECORD_LIMIT_BYTES = 4096
RECORD_VERSION = 1
RECORD_CLAIMED = "claimed"
RECORD_FINISHED = "finished"
RECORD_LOST = "lost"
RECORD_INTENT = "intent"


def _write_stderr(message: str) -> None:
    """Report without logging locks: usable on any thread and after any failure."""
    with contextlib.suppress(OSError):
        os.write(2, f"task-worker-supervisor pid={os.getpid()}: {message}\n".encode(
            "utf-8", "replace"
        ))


# --- execution channel ---------------------------------------------------------------


def _record_line(record: dict[str, Any]) -> bytes:
    return json.dumps(record, separators=(",", ":")).encode("ascii") + b"\n"


def encode_record(kind: str, fields: dict[str, Any]) -> bytes:
    """One JSON line of at most RECORD_LIMIT_BYTES; the longest text fields are shortened."""
    record: dict[str, Any] = {"v": RECORD_VERSION, "kind": kind, **fields}
    data = _record_line(record)
    text_keys = sorted(
        (key for key, value in fields.items() if isinstance(value, str)),
        key=lambda name: len(record[name]),
        reverse=True,
    )
    for key in text_keys:
        if len(data) <= RECORD_LIMIT_BYTES:
            break
        # The longest prefix that fits; escaped characters take up to 12 bytes each.
        value, low, high = record[key], 0, len(record[key])
        while low < high:
            middle = (low + high + 1) // 2
            record[key] = value[:middle]
            if len(_record_line(record)) <= RECORD_LIMIT_BYTES:
                low = middle
            else:
                high = middle - 1
        record[key] = value[:low]
        data = _record_line(record)
    if len(data) > RECORD_LIMIT_BYTES:
        raise ValueError(f"Execution channel record {kind!r} does not fit into one line")
    return data


def decode_record(line: bytes) -> dict[str, Any] | None:
    try:
        record = json.loads(line)
    except ValueError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("kind"), str):
        return None
    return record


class ExecutionChannel:
    """A pipe from the execution processes (and the hub thread) to the supervisor thread."""

    def __init__(self, read_fd: int, write_fd: int) -> None:
        self.read_fd = read_fd
        self.write_fd = write_fd
        self.owner_pid = os.getpid()
        self._pending = b""

    @classmethod
    def open(cls) -> ExecutionChannel:
        read_fd, write_fd = os.pipe()
        # A full pipe must never block a task or the Celery hub.
        os.set_blocking(write_fd, False)
        os.set_blocking(read_fd, False)
        return cls(read_fd, write_fd)

    def write(self, kind: str, **fields: Any) -> bool:
        try:
            os.write(self.write_fd, encode_record(kind, fields))
        except (OSError, ValueError) as exc:
            _write_stderr(f"cannot write execution record {kind!r}: {exc!r}")
            return False
        return True

    def read_records(self) -> list[dict[str, Any]]:
        try:
            chunk = os.read(self.read_fd, 65536)
        except BlockingIOError:
            return []
        *lines, self._pending = (self._pending + chunk).split(b"\n")
        if len(self._pending) > RECORD_LIMIT_BYTES:
            _write_stderr("dropping execution channel bytes without a line end")
            self._pending = b""
        records = []
        for line in lines:
            record = decode_record(line)
            if record is None:
                _write_stderr(f"ignoring malformed execution record: {line[:200]!r}")
                continue
            records.append(record)
        return records


# --- execution record ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExecutionState:
    request_id: str | None = None
    task_name: str | None = None
    child_pid: int | None = None
    # Set only after the execution process has claimed the task in PostgreSQL.
    active_task_id: str | None = None
    # Celery terminated the request (revoke) while its process may still be running.
    terminating: bool = False

    @property
    def is_busy(self) -> bool:
        return self.request_id is not None


_IDLE = ExecutionState()


@dataclass(frozen=True, slots=True)
class ExecutionSlotView:
    active_task_id: str | None
    is_busy: bool
    available_slots: int


class ExecutionRecord:
    """The MainProcess's view of the Celery request that the execution process runs.

    The hub thread and the supervisor thread both change it and the heartbeat reads it.
    Every change replaces one immutable snapshot; a conditional change applies only while
    the snapshot it was computed from is still current.
    """

    RECENT_PAYLOADS = 2

    def __init__(self) -> None:
        self._state = _IDLE
        # ((request id, pid), payload) of the last accepted requests, newest last: an intent
        # can arrive after the hub has accepted the next request. Written only by the hub
        # thread, always as a new tuple in one assignment, so a reader on another thread
        # sees either the old or the new tuple and never a partial one.
        self._recent_payloads: tuple[tuple[tuple[str, int | None], Any], ...] = ()

    def snapshot(self) -> ExecutionState:
        return self._state

    def accept(
        self,
        *,
        request_id: str,
        task_name: str,
        child_pid: int | None,
        payload: Any = None,
        terminating: bool = False,
    ) -> None:
        """Hub thread only."""
        self._state = ExecutionState(
            request_id=request_id,
            task_name=task_name,
            child_pid=child_pid,
            terminating=terminating,
        )
        self._recent_payloads = (
            *self._recent_payloads, ((request_id, child_pid), payload)
        )[-self.RECENT_PAYLOADS:]

    def payload_of(self, *, request_id: str, child_pid: int | None) -> Any:
        for key, payload in self._recent_payloads:
            if key == (request_id, child_pid):
                return payload
        return None

    def claim(self, *, task_id: str, child_pid: int | None = None) -> bool:
        """True when the claim is recorded (now or before) for the current request."""
        state = self._state
        if not _is_request(state, task_id, child_pid):
            return False
        if state.active_task_id == task_id:
            return True
        return self._swap(state, replace(state, active_task_id=task_id))

    def mark_terminating(self, *, request_id: str, child_pid: int | None) -> bool:
        """Hub thread: Celery sent the termination signal to the request's process."""
        while True:
            state = self._state
            if not _is_request(state, request_id, child_pid):
                return False
            if state.terminating or self._swap(state, replace(state, terminating=True)):
                return True

    def end(self, *, request_id: str, child_pid: int | None = None) -> bool:
        state = self._state
        if not _is_request(state, request_id, child_pid):
            return False
        return self._swap(state, _IDLE)

    def end_if_current(self, expected: ExecutionState) -> bool:
        return expected.is_busy and self._swap(expected, _IDLE)

    def slot_view(self, *, is_ready: bool) -> ExecutionSlotView:
        state = self._state
        return ExecutionSlotView(
            active_task_id=state.active_task_id,
            is_busy=state.is_busy,
            available_slots=int(is_ready and not state.is_busy),
        )

    def _swap(self, expected: ExecutionState, new: ExecutionState) -> bool:
        # No call between the check and the store: under the GIL no other thread runs
        # in between, so a newer snapshot is never overwritten with a stale one.
        if self._state is expected:
            self._state = new
            return True
        return False


def _is_request(state: ExecutionState, request_id: str, child_pid: int | None) -> bool:
    return state.request_id == request_id and (child_pid is None or state.child_pid == child_pid)


# --- closing after an unclean death ----------------------------------------------------

EXIT_CODE_AFTER_UNCLEAN_DEATH = 70

# Set on the hub thread when an execution process died uncleanly; never reset. A plain
# flag: the hub, the heartbeat and the supervisor thread only read or set it.
_closing = False
_stop_taking_tasks: Callable[[], None] | None = None


def is_closing() -> bool:
    return _closing


def exit_process(reason: str) -> NoReturn:
    """End the MainProcess at once; the container restart policy starts a clean worker."""
    try:
        _write_stderr(f"exiting: {reason}")
    finally:
        os._exit(EXIT_CODE_AFTER_UNCLEAN_DEATH)


def _set_closing() -> None:
    global _closing  # noqa: PLW0603 - MainProcess runtime flag.
    _closing = True


def _call_stop_taking_tasks() -> None:
    # Celery logs while it cancels a queue; callers write their records before this call.
    stop_taking_tasks = _stop_taking_tasks
    if stop_taking_tasks is None:
        return
    try:
        stop_taking_tasks()
    except Exception:
        _write_stderr(f"cannot stop taking tasks:\n{traceback.format_exc()}")


def close_when_settled(reason: str) -> bool:
    """Hub thread: let the supervisor end the process once it owes no final write.

    False when no supervisor runs or it owes nothing: the caller exits at once. Otherwise
    the worker closes (no new task, not ready) and the supervisor thread exits the process
    when settled. Cheap and idempotent: a failed extension refresh calls it on every tick.
    """
    supervisor = _supervisor
    if supervisor is None:
        return False
    if _closing:
        return True
    if not supervisor.owes_final_write():
        return False
    _set_closing()
    _write_stderr(f"closing once the pending final states are written: {reason}")
    _call_stop_taking_tasks()
    return True


class _ThreadLog:
    """Loguru for the supervisor thread, or stderr once the worker is closing.

    After an unclean death the hub thread may be blocked inside a log handler whose lock
    the dead process held; the supervisor thread must still reach its exit.
    """

    def __init__(self, is_closing: Callable[[], bool]) -> None:
        self._is_closing = is_closing

    def _emit(self, level: str, message: str, fields: dict[str, Any]) -> None:
        if not self._is_closing():
            getattr(logger, level)(message, **fields)
            return
        details = " ".join(f"{key}={value}" for key, value in fields.items())
        trace = f"\n{traceback.format_exc()}" if level == "exception" else ""
        _write_stderr(f"{level.upper()} {message} {details}{trace}")

    def debug(self, message: str, **fields: Any) -> None:
        self._emit("debug", message, fields)

    def info(self, message: str, **fields: Any) -> None:
        self._emit("info", message, fields)

    def success(self, message: str, **fields: Any) -> None:
        self._emit("success", message, fields)

    def warning(self, message: str, **fields: Any) -> None:
        self._emit("warning", message, fields)

    def error(self, message: str, **fields: Any) -> None:
        self._emit("error", message, fields)

    def exception(self, message: str, **fields: Any) -> None:
        self._emit("exception", message, fields)


# --- final writes on the supervisor thread ---------------------------------------------


class SupervisorPorts(Protocol):
    async def finalize_worker_lost(self, task_id: str) -> TaskExecution | None: ...

    async def publish_terminal_event(self, execution: TaskExecution) -> None: ...

    async def persist_intent(
        self, task_id: str, outcome: TaskOutcome, payload: Any, log: Any
    ) -> FinalWrite: ...

    async def aclose(self) -> None: ...


class DatabaseLostExecutionPorts:
    """PostgreSQL and Valkey clients used by the supervisor thread only.

    Built on the hub thread, which is the thread that forks, so that import-time and
    configuration-time work of the libraries never runs on the supervisor thread. Nothing
    connects before the supervisor thread's event loop uses it.
    """

    CONNECT_TIMEOUT_SEC = 5
    KEEPALIVES_IDLE_SEC = 5
    KEEPALIVES_INTERVAL_SEC = 2
    KEEPALIVES_COUNT = 3
    TCP_USER_TIMEOUT_MS = 15_000
    STATEMENT_TIMEOUT_MS = 10_000
    LOCK_TIMEOUT_MS = 10_000
    EVENT_SOCKET_TIMEOUT_SEC = 5.0

    def __init__(self, *, celery_app) -> None:
        # Mapper configuration holds a process-wide mutex the execution process may need.
        configure_mappers()
        self._engine = create_async_engine(
            url=config.POSTGRES.DATABASE_URL,
            echo=config.DEBUG.SQL_ECHO,
            json_serializer=_custom_json_serializer,
            poolclass=NullPool,
            connect_args={
                "prepare_threshold": None,
                "connect_timeout": self.CONNECT_TIMEOUT_SEC,
                # libpq TCP settings: a peer that stops answering fails the connection
                # within about 15 s, also inside the shielded session close that
                # ``wait_for`` waits for after its timeout.
                "keepalives": 1,
                "keepalives_idle": self.KEEPALIVES_IDLE_SEC,
                "keepalives_interval": self.KEEPALIVES_INTERVAL_SEC,
                "keepalives_count": self.KEEPALIVES_COUNT,
                "tcp_user_timeout": self.TCP_USER_TIMEOUT_MS,
                "options": (
                    f"-c statement_timeout={self.STATEMENT_TIMEOUT_MS} "
                    f"-c lock_timeout={self.LOCK_TIMEOUT_MS}"
                ),
            },
        )
        self._session_factory = async_sessionmaker(
            bind=self._engine, class_=AsyncSession, expire_on_commit=False
        )
        self._execution = build_task_execution_facade(
            celery_app=celery_app, session_factory=self._session_factory
        )
        self._worker_id = get_worker_id()
        # Not the shared per-loop helper of the events module: its registry lock is also
        # taken by the execution process.
        self._redis = redis_asyncio.from_url(
            config.CELERY.CELERY_BROKER_URL,
            socket_connect_timeout=self.EVENT_SOCKET_TIMEOUT_SEC,
            socket_timeout=self.EVENT_SOCKET_TIMEOUT_SEC,
        )

    async def finalize_worker_lost(self, task_id: str) -> TaskExecution | None:
        return await self._execution.finalize_reconciled.execute(
            task_id=task_id,
            termination_reason=TaskTerminationReason.WORKER_LOST,
            message=WORKER_LOST_MESSAGE,
        )

    async def publish_terminal_event(self, execution: TaskExecution) -> None:
        # A stronger stop reason recorded earlier can make the row CANCELLED.
        if execution.status == TaskExecutionStatus.CANCELLED:
            await on_task_canceled(execution, redis_client=self._redis)
        else:
            await on_task_error(
                execution, execution.message or WORKER_LOST_MESSAGE, redis_client=self._redis
            )

    async def persist_intent(
        self, task_id: str, outcome: TaskOutcome, payload: Any, log: Any
    ) -> FinalWrite:
        return await persist_task_outcome(
            outcome,
            task_id=task_id,
            task=_task_from_payload(payload),
            deps=FinalWriteDeps(
                execution=self._execution,
                session_factory=self._session_factory,
                worker_id=self._worker_id,
                log=log,
                redis_client=self._redis,
            ),
            # The execution process's last attempt may have committed before it raised.
            check_committed=True,
        )

    async def aclose(self) -> None:
        try:
            await self._redis.aclose()
        finally:
            await self._engine.dispose()


def _task_from_payload(payload: Any) -> TaskInternal | None:
    if isinstance(payload, TaskInternal):
        return payload
    if not isinstance(payload, dict):
        return None
    try:
        return TaskInternal.model_validate(payload)
    except ValueError:
        return None


@dataclass(slots=True)
class _PendingWrite:
    task_id: str
    due_at: float
    retry_delay_sec: float
    # None: the WORKER_LOST write of a lost execution process.
    outcome: TaskOutcome | None = None
    payload: Any = None


def _active_request_ids() -> set[str] | None:
    """Celery's active requests; None when the hub thread changed the set meanwhile."""
    try:
        return {request.id for request in tuple(celery_worker_state.active_requests)}
    except RuntimeError:
        return None


def _unfinished_request_ids() -> set[str] | None:
    """Reserved or active requests; None when the hub thread changed a set meanwhile."""
    try:
        return {
            request.id
            for requests in (celery_worker_state.reserved_requests,
                             celery_worker_state.active_requests)
            for request in tuple(requests)
        }
    except RuntimeError:
        return None


class ExecutionSupervisor:
    """The supervisor thread: reads the execution channel and owns the pending final writes."""

    THREAD_NAME = "task-worker-supervisor"
    TICK_SEC = 1.0
    ATTEMPT_TIMEOUT_SEC = 15.0
    FIRST_RETRY_DELAY_SEC = 1.0
    MAX_RETRY_DELAY_SEC = 10.0
    EARLY_CLAIM_TTL_SEC = 60.0

    def __init__(
        self,
        *,
        channel: ExecutionChannel,
        record: ExecutionRecord,
        ports: SupervisorPorts,
        active_request_ids: Callable[[], set[str] | None] = _active_request_ids,
        unfinished_request_ids: Callable[[], set[str] | None] = _unfinished_request_ids,
        is_closing: Callable[[], bool] = is_closing,
        exit_process: Callable[[str], Any] = exit_process,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._channel = channel
        self._record = record
        self._ports = ports
        self._active_request_ids = active_request_ids
        self._unfinished_request_ids = unfinished_request_ids
        self._is_closing = is_closing
        self._exit_process = exit_process
        self._clock = clock
        self._log = _ThreadLog(is_closing)
        self._pending: dict[str, _PendingWrite] = {}
        # (task id, pid) -> when a claim arrived before the hub recorded its request.
        self._early_claims: dict[tuple[str, int | None], float] = {}
        # (task id, pid) of every claim read from the channel and not yet ended: the owner
        # fence for a WORKER_LOST write.
        self._claimed: set[tuple[str, int | None]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stopping = False

    @property
    def pending_task_ids(self) -> tuple[str, ...]:
        return tuple(self._pending)

    def owes_final_write(self) -> bool:
        """Any thread: a write is pending, or the channel holds records not read yet."""
        return bool(self._pending) or bool(
            select.select([self._channel.read_fd], [], [], 0)[0]
        )

    @property
    def early_claims(self) -> tuple[tuple[str, int | None], ...]:
        return tuple(self._early_claims)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=self.THREAD_NAME, daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stopping = True
        if self._thread is not None:
            self._thread.join(timeout)
        if self._pending:
            _write_stderr(f"stopping with unwritten final states: {sorted(self._pending)}")

    def run_once(self) -> None:
        readable, _, _ = select.select([self._channel.read_fd], [], [], self._wait_timeout())
        if readable:
            for record in self._channel.read_records():
                self._apply(record)
        self._apply_early_claims()
        self._end_inactive_request()
        self._run_due_writes()
        if self._is_closing():
            self._exit_when_settled()

    def close(self) -> None:
        try:
            self._run_bounded(self._ports.aclose())
        except Exception as exc:
            _write_stderr(f"cannot close supervisor clients: {exc!r}")
        if self._loop is not None:
            self._loop.close()
            self._loop = None

    def _run(self) -> None:
        try:
            while not self._stopping:
                try:
                    self.run_once()
                except Exception:
                    _write_stderr(f"supervisor iteration failed:\n{traceback.format_exc()}")
                    time.sleep(self.TICK_SEC)
        finally:
            self.close()

    def _wait_timeout(self) -> float:
        if not self._pending:
            return self.TICK_SEC
        next_due = min(work.due_at for work in self._pending.values())
        return min(self.TICK_SEC, max(next_due - self._clock(), 0.0))

    def _end_inactive_request(self) -> None:
        """Backstop for a request that ended without a ``finished`` record or a failure."""
        # Snapshot first: Celery marks a request active before the hook records it, so a
        # request recorded in this snapshot is already in the set read afterwards.
        state = self._record.snapshot()
        # A terminated request leaves Celery's active set at once, while its process may
        # still run its cleanup; it ends with ``finished`` or with the hub's failure hook.
        if not state.is_busy or state.terminating:
            return
        active_request_ids = self._active_request_ids()
        if active_request_ids is not None and state.request_id not in active_request_ids:
            self._record.end_if_current(state)

    def _apply_early_claims(self) -> None:
        now = self._clock()
        for key, received_at in tuple(self._early_claims.items()):
            task_id, pid = key
            if self._record.claim(task_id=task_id, child_pid=pid):
                del self._early_claims[key]
            elif now - received_at > self.EARLY_CLAIM_TTL_SEC:
                # The hub never recorded that request; nothing will claim it any more.
                del self._early_claims[key]

    def _apply(self, record: dict[str, Any]) -> None:
        kind = record["kind"]
        task_id = record.get("task_id")
        pid = record.get("pid") if isinstance(record.get("pid"), int) else None
        if kind not in (RECORD_CLAIMED, RECORD_FINISHED, RECORD_LOST, RECORD_INTENT):
            self._log.debug("Ignoring execution record of an unknown kind", kind=kind)
            return
        if not isinstance(task_id, str) or not task_id:
            _write_stderr(f"ignoring execution record without a task id: {record!r}")
            return
        if kind == RECORD_CLAIMED:
            self._claimed.add((task_id, pid))
            if not self._record.claim(task_id=task_id, child_pid=pid):
                self._early_claims.setdefault((task_id, pid), self._clock())
            return
        self._early_claims.pop((task_id, pid), None)
        if kind == RECORD_FINISHED:
            self._claimed.discard((task_id, pid))
            self._record.end(request_id=task_id, child_pid=pid)
        elif kind == RECORD_INTENT:
            self._accept_intent(task_id, pid, record)
        else:
            self._accept_lost(task_id, pid, record)

    def _accept_lost(self, task_id: str, pid: int | None, record: dict[str, Any]) -> None:
        claimed = (task_id, pid) in self._claimed
        self._claimed.discard((task_id, pid))
        if record.get("task_name") != PIPELINE_TASK_NAME:
            self._log.warning(
                "Execution process of a non-pipeline task exited unexpectedly",
                task_id=task_id,
                task_name=record.get("task_name"),
            )
        elif task_id in self._pending:
            # A pending intent for this task wins over WORKER_LOST.
            return
        elif not claimed:
            # The process may have died before or after a failed claim; the row may belong
            # to another worker. Rows this worker id still owns are finalized by the
            # Orchestrator after this worker has exited.
            _write_stderr(f"no WORKER_LOST write for task {task_id}: this process never claimed it")
        else:
            self._pending[task_id] = self._new_pending(task_id)

    def _accept_intent(self, task_id: str, pid: int | None, record: dict[str, Any]) -> None:
        outcome_kind = record.get("outcome")
        if outcome_kind not in OUTCOME_KINDS:
            _write_stderr(f"ignoring intent with an unknown outcome: {record!r}")
            return
        current = self._pending.get(task_id)
        if current is not None and current.outcome is not None:
            return
        payload = self._record.payload_of(request_id=task_id, child_pid=pid)
        self._pending[task_id] = self._new_pending(
            task_id,
            outcome=TaskOutcome(
                outcome_kind,
                message=_text_or_none(record.get("message")),
                reason=_text_or_none(record.get("reason")),
            ),
            payload=payload,
        )

    def _new_pending(self, task_id: str, **fields: Any) -> _PendingWrite:
        return _PendingWrite(
            task_id=task_id,
            due_at=self._clock(),
            retry_delay_sec=self.FIRST_RETRY_DELAY_SEC,
            **fields,
        )

    def _run_due_writes(self) -> None:
        for work in tuple(self._pending.values()):
            if self._stopping:
                return
            if work.due_at > self._clock() or self._pending.get(work.task_id) is not work:
                continue
            # The database write comes before any logging: a wedged log handler must not
            # keep the task from its final state.
            try:
                if work.outcome is None:
                    answer = self._run_bounded(self._ports.finalize_worker_lost(work.task_id))
                else:
                    answer = self._run_bounded(
                        self._ports.persist_intent(
                            work.task_id, work.outcome, work.payload, self._log
                        )
                    )
            except Exception as exc:
                _write_stderr(
                    f"final state write for task {work.task_id} failed, retrying in "
                    f"{work.retry_delay_sec:.0f}s: {exc!r}"
                )
                work.due_at = self._clock() + work.retry_delay_sec
                work.retry_delay_sec = min(work.retry_delay_sec * 2, self.MAX_RETRY_DELAY_SEC)
                continue
            if self._pending.get(work.task_id) is work:
                del self._pending[work.task_id]
            if work.outcome is None:
                self._after_worker_lost_write(work.task_id, answer)
            elif answer is FinalWrite.WRITTEN:
                self._log.info("Wrote a final task state handed over by the execution process",
                               task_id=work.task_id, outcome=work.outcome.kind)
            else:
                self._log.warning(
                    "Final task state handed over by the execution process is not writable",
                    task_id=work.task_id,
                    outcome=work.outcome.kind,
                )

    def _after_worker_lost_write(self, task_id: str, finalized: TaskExecution | None) -> None:
        if finalized is None:
            self._log.info(
                "WorkerLostError did not change authoritative task lifecycle", task_id=task_id
            )
            return
        try:
            self._run_bounded(self._ports.publish_terminal_event(finalized))
        except Exception:
            self._log.exception(
                "Failed to publish terminal task event after WORKER_LOST", task_id=task_id
            )
        self._log.error(
            "Finalized task after unexpected Celery execution child loss",
            task_id=task_id,
            status=finalized.status,
            termination_reason=finalized.termination_reason,
        )

    def _exit_when_settled(self) -> None:
        """Exit after an unclean death once nothing is left to write or to run."""
        if self._pending or self._record.snapshot().is_busy:
            return
        unfinished = self._unfinished_request_ids()
        if unfinished is None or unfinished:
            return
        # The hub writes the ``lost`` record before it ends the request, so by now the
        # record is in the channel; one written during this iteration is read by the next.
        if select.select([self._channel.read_fd], [], [], 0)[0]:
            return
        self._exit_process(
            "an execution process died uncleanly; nothing is left to write and no "
            "request runs, restarting the worker"
        )
        # Reached only when an injected exit function returns.
        self._stopping = True

    def _run_bounded(self, coro: Coroutine[Any, Any, Any]) -> Any:
        if self._loop is None:
            # Created by the thread that runs the supervisor loop.
            self._loop = asyncio.new_event_loop()
        return self._loop.run_until_complete(asyncio.wait_for(coro, self.ATTEMPT_TIMEOUT_SEC))


def _text_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


# --- process-wide wiring -------------------------------------------------------------

_record = ExecutionRecord()
_channel: ExecutionChannel | None = None
_supervisor: ExecutionSupervisor | None = None


def open_execution_channel() -> ExecutionChannel:
    """Create the channel in the prefork MainProcess before the pool forks."""
    global _channel  # noqa: PLW0603 - MainProcess runtime binding inherited by children.
    if _channel is None:
        _channel = ExecutionChannel.open()
    return _channel


def start_supervisor(
    ports: SupervisorPorts,
    *,
    stop_taking_tasks: Callable[[], None],
    exit_process: Callable[[str], Any] = exit_process,
) -> None:
    """Start the supervisor thread; raise when it cannot run.

    ``stop_taking_tasks`` runs on the hub thread after an unclean death of the execution
    process; ``exit_process`` ends the worker once the final state is written.
    """
    global _supervisor, _stop_taking_tasks  # noqa: PLW0603 - MainProcess runtime binding.
    if _channel is None:
        raise RuntimeError("the execution channel was not opened before the pool started")
    if _supervisor is not None:
        return
    supervisor = ExecutionSupervisor(
        channel=_channel, record=_record, ports=ports, exit_process=exit_process
    )
    supervisor.start()
    _stop_taking_tasks = stop_taking_tasks
    _supervisor = supervisor


def stop_supervisor() -> None:
    global _supervisor  # noqa: PLW0603 - MainProcess runtime binding.
    if _supervisor is not None:
        _supervisor.stop()
        _supervisor = None


def execution_slot_view(*, is_ready: bool) -> ExecutionSlotView:
    return _record.slot_view(is_ready=is_ready)


def report_claimed(task_id: str | None) -> None:
    """Called by the execution process right after its PostgreSQL claim succeeded."""
    _report(RECORD_CLAIMED, task_id)


def report_finished(task_id: str | None) -> None:
    """Called by the execution process when the Celery task function ends."""
    _report(RECORD_FINISHED, task_id)


def report_intent(task_id: str, outcome: TaskOutcome) -> bool:
    """Hand a final state the execution process could not write to the supervisor.

    False when there is no supervisor to take it (solo pool) or the write failed.
    """
    try:
        channel = _channel
        pid = os.getpid()
        if channel is None or pid == channel.owner_pid:
            return False
        return channel.write(
            RECORD_INTENT,
            task_id=task_id,
            pid=pid,
            outcome=outcome.kind,
            message=outcome.message,
            reason=outcome.reason,
        )
    except Exception:
        _write_stderr(f"cannot hand over the final state:\n{traceback.format_exc()}")
        return False


def _report(kind: str, task_id: str | None) -> None:
    if not task_id:
        return
    try:
        pid = os.getpid()
        channel = _channel
        if channel is not None and pid != channel.owner_pid:
            channel.write(kind, task_id=task_id, pid=pid)
        elif kind == RECORD_CLAIMED:
            # Solo pool: the task runs in the process that owns the record.
            _record.claim(task_id=task_id, child_pid=pid)
        else:
            _record.end(request_id=task_id, child_pid=pid)
    except Exception:
        _write_stderr(f"cannot report execution record {kind!r}:\n{traceback.format_exc()}")


class SupervisedRequest(Request):
    """Celery request hooks that run on the MainProcess hub thread.

    ``on_success`` is not overridden: Celery's generated request class shadows it.
    """

    def on_accepted(self, pid, time_accepted):
        # Celery registers the request as active first; the supervisor's backstop
        # compares the record with that set.
        super().on_accepted(pid, time_accepted)
        try:
            args = self.args
            _record.accept(
                request_id=self.id,
                task_name=self.name,
                child_pid=pid,
                payload=args[0] if args else None,
                # A revoke that arrived before acceptance is carried out by super() above.
                terminating=self._terminate_on_ack is not None,
            )
        except Exception:
            _write_stderr(f"execution record on_accepted failed:\n{traceback.format_exc()}")

    def terminate(self, pool, signal=None):
        super().terminate(pool, signal)
        try:
            if self.time_start:
                _record.mark_terminating(request_id=self.id, child_pid=self.worker_pid)
        except Exception:
            _write_stderr(f"execution record terminate failed:\n{traceback.format_exc()}")

    def on_failure(self, exc_info, send_failed_event=True, return_ok=False):
        try:
            self._record_failure(exc_info)
        except Exception:
            _write_stderr(f"execution record on_failure failed:\n{traceback.format_exc()}")
        return super().on_failure(
            exc_info, send_failed_event=send_failed_event, return_ok=return_ok
        )

    def _record_failure(self, exc_info) -> None:
        exception = exc_info.exception
        if isinstance(exception, ExceptionWithTraceback):
            exception = exception.exc
        worker_lost = isinstance(exception, WorkerLostError)
        # billiard reports every exit of a process that got a revoke-terminate as
        # Terminated, also a kill during its cleanup (the Orchestrator repeats SIGTERM, the
        # kernel may OOM-kill it). Such an exit is clean only if the task function finished:
        # then its ``finished`` record has already ended this request. If the supervisor
        # has not read that record yet, the worker restarts needlessly: the safe direction.
        terminated_uncleanly = isinstance(exception, Terminated) and _is_request(
            _record.snapshot(), self.id, self.worker_pid
        )
        unclean = _supervisor is not None and (worker_lost or terminated_uncleanly)
        if unclean:
            # The dead process may have held locks shared with this process and its
            # successors; the worker finishes the final state and is then replaced.
            _set_closing()
            if worker_lost:
                # Terminated: the row is CANCEL_REQUESTED and the Orchestrator owns it.
                # A stronger reason already stored wins inside finalize_reconciled.
                _channel.write(
                    RECORD_LOST,
                    task_id=self.id,
                    task_name=self.name,
                    pid=self.worker_pid,
                    reason=str(exception),
                )
        try:
            _record.end(request_id=self.id, child_pid=self.worker_pid)
        finally:
            if unclean:
                _call_stop_taking_tasks()
