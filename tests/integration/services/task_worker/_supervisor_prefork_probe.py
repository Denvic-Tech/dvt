"""Standalone subprocess: a real prefork worker whose execution process dies.

Mode ``lost``: the running process is SIGKILLed. The worker takes no task, writes the lost
task's final state (the fake database fails once) and only then calls its (injected) exit
function.

Mode ``terminate``: a revoke-terminate (SIGTERM) whose task function finishes its ``finally``
keeps the worker open; a second one whose process is SIGKILLed during a slow ``finally``
closes the worker, which exits without a WORKER_LOST write.

The stock memory transport is synchronous, which makes Celery use billiard's threaded pool.
It is reported as asynchronous and polled from the hub here, so the worker runs AsynPool and
its request hooks on the MainThread exactly as it does with the Redis broker.
"""
from __future__ import annotations

import contextlib
import os
import select
import signal
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from kombu.transport import memory

memory.Transport.implements = memory.Transport.implements.extend(asynchronous=True)


def _register_with_event_loop(self, connection, loop):
    def poll():
        with contextlib.suppress(TimeoutError):
            self.drain_events(connection, timeout=0)

    loop.call_repeatedly(0.01, poll)


memory.Transport.register_with_event_loop = _register_with_event_loop

from celery import Celery, signals  # noqa: E402

from services.task_worker import supervisor  # noqa: E402

app = Celery("supervisor-prefork-probe", broker="memory://", set_as_current=True)
app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=False,
    worker_prefetch_multiplier=1,
    worker_disable_prefetch=True,
    worker_concurrency=1,
    worker_max_tasks_per_child=1,
    task_ignore_result=True,
    worker_send_task_events=False,
    worker_hijack_root_logger=False,
    worker_redirect_stdouts=False,
    broker_connection_retry_on_startup=False,
)
MODE = sys.argv[1] if len(sys.argv) > 1 else "lost"
started_read, started_write = os.pipe()
finally_read, finally_write = os.pipe()
RESULT: dict[str, object] = {}


@app.task(name=supervisor.PIPELINE_TASK_NAME, Request=supervisor.SupervisedRequest)
def handle_task(block: bool, slow_finally: float = 0.0) -> None:
    try:
        supervisor.report_claimed(handle_task.request.id)
        os.write(started_write, f"{os.getpid()}\n".encode())
        if block:
            time.sleep(60)
    finally:
        # A SIGTERM arrives here as SystemExit in the main thread.
        if slow_finally:
            os.write(finally_write, b"f")
            time.sleep(slow_finally)
        supervisor.report_finished(handle_task.request.id)


class FakePorts:
    def __init__(self) -> None:
        self.finalized: list[tuple[str, str]] = []
        self.published: list[str] = []

    async def finalize_worker_lost(self, task_id):
        self.finalized.append((task_id, threading.current_thread().name))
        if len(self.finalized) == 1:
            raise OSError("database is down")  # the supervisor retries after 1 s
        return SimpleNamespace(task_id=task_id, status="ERROR", termination_reason="WORKER_LOST")

    async def publish_terminal_event(self, execution):
        self.published.append(execution.task_id)

    async def persist_intent(self, task_id, outcome, payload, log):
        raise AssertionError("no outcome is handed over in this scenario")

    async def aclose(self):
        return None


PORTS = FakePorts()
CONSUMER: list = []
STOPPED_TAKING_TASKS: list[str] = []
EXITS: list[tuple[str, int, int]] = []


def stop_taking_tasks() -> None:
    STOPPED_TAKING_TASKS.append(threading.current_thread().name)
    CONSUMER[0].cancel_task_queue("celery")


def record_exit(reason: str) -> None:
    EXITS.append((reason, len(PORTS.finalized), len(PORTS.published)))


def wait_for(condition, what: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.02)


def read_started_pid(timeout: float = 15.0) -> int | None:
    if not select.select([started_read], [], [], timeout)[0]:
        return None
    return int(os.read(started_read, 64).decode().split()[0])


def view() -> supervisor.ExecutionSlotView:
    return supervisor.execution_slot_view(is_ready=True)


def drive() -> None:
    thread = supervisor.ExecutionSupervisor.THREAD_NAME
    try:
        assert RESULT["pool"] == "AsynPool", RESULT["pool"]
        app.send_task(supervisor.PIPELINE_TASK_NAME, args=(False,), task_id="first-task")
        first_pid = read_started_pid()
        assert first_pid is not None, "the first task did not start"
        wait_for(lambda: not view().is_busy, "the first task to end")

        app.send_task(supervisor.PIPELINE_TASK_NAME, args=(True,), task_id="lost-task")
        lost_pid = read_started_pid()
        assert lost_pid not in (None, first_pid)
        wait_for(lambda: view().active_task_id == "lost-task", "the claimed record")
        assert supervisor._record.snapshot().child_pid == lost_pid

        os.kill(lost_pid, signal.SIGKILL)
        wait_for(supervisor.is_closing, "the worker to close")
        app.send_task(supervisor.PIPELINE_TASK_NAME, args=(False,), task_id="next-task")

        wait_for(lambda: EXITS, "the exit after the final state was written")
        assert STOPPED_TAKING_TASKS == ["MainThread"]
        assert PORTS.finalized == [("lost-task", thread), ("lost-task", thread)]
        assert PORTS.published == ["lost-task"]
        assert EXITS[0][1:] == (2, 1), "exit before the final state was written"
        assert view() == supervisor.ExecutionSlotView(None, False, 1)
        assert read_started_pid(timeout=1.0) is None, "a task was taken after the death"
        RESULT["ok"] = (
            f"lost execution finalized, then the worker exited; lost pid={lost_pid}"
        )
    except BaseException as exc:
        RESULT["error"] = repr(exc)
    finally:
        os.kill(os.getpid(), signal.SIGTERM)


def process_is_gone(pid: int) -> bool:
    return not Path(f"/proc/{pid}").exists()


def drive_terminate() -> None:
    try:
        assert RESULT["pool"] == "AsynPool", RESULT["pool"]

        # (a) One SIGTERM, the task function's finally completes: a clean end.
        app.send_task(supervisor.PIPELINE_TASK_NAME, args=(True,), task_id="clean-stop")
        clean_pid = read_started_pid()
        assert clean_pid is not None, "the first task did not start"
        wait_for(lambda: view().active_task_id == "clean-stop", "the claimed record")
        app.control.revoke("clean-stop", terminate=True, signal="SIGTERM")
        wait_for(lambda: process_is_gone(clean_pid), "the terminated process to end")
        wait_for(lambda: not view().is_busy, "the clean end to be recorded")
        app.send_task(supervisor.PIPELINE_TASK_NAME, args=(False,), task_id="after-clean-stop")
        assert read_started_pid() not in (None, clean_pid), "no task after a clean stop"
        wait_for(lambda: not view().is_busy, "the following task to end")
        assert not supervisor.is_closing(), "a clean SIGTERM closed the worker"

        # (b) SIGTERM, then SIGKILL during the slow finally: an unclean end.
        app.send_task(
            supervisor.PIPELINE_TASK_NAME, args=(True, 30.0), task_id="killed-stop"
        )
        killed_pid = read_started_pid()
        assert killed_pid is not None, "the third task did not start"
        wait_for(lambda: view().active_task_id == "killed-stop", "the claimed record")
        app.control.revoke("killed-stop", terminate=True, signal="SIGTERM")
        assert select.select([finally_read], [], [], 15)[0], "finally did not start"
        os.read(finally_read, 1)
        time.sleep(1.5)  # longer than the supervisor's backstop tick
        assert view().is_busy, "the terminated request was ended before its process"
        os.kill(killed_pid, signal.SIGKILL)

        wait_for(lambda: EXITS, "the exit after the unclean end")
        app.send_task(supervisor.PIPELINE_TASK_NAME, args=(False,), task_id="next-task")
        assert supervisor.is_closing()
        assert STOPPED_TAKING_TASKS == ["MainThread"]
        assert PORTS.finalized == [], "a terminated task must not get WORKER_LOST"
        assert view() == supervisor.ExecutionSlotView(None, False, 1)
        assert read_started_pid(timeout=1.0) is None, "a task was taken after the kill"
        RESULT["ok"] = f"clean pid={clean_pid}, killed pid={killed_pid}"
    except BaseException as exc:
        RESULT["error"] = repr(exc)
    finally:
        os.kill(os.getpid(), signal.SIGTERM)


@signals.worker_init.connect
def open_channel(**_kwargs):
    supervisor.open_execution_channel()


@signals.worker_ready.connect
def start(sender=None, **_kwargs):
    RESULT["pool"] = type(sender.controller.pool._pool).__name__
    CONSUMER.append(sender)
    supervisor.start_supervisor(
        PORTS, stop_taking_tasks=stop_taking_tasks, exit_process=record_exit
    )
    driver = drive_terminate if MODE == "terminate" else drive
    threading.Thread(target=driver, name="driver", daemon=True).start()


@signals.worker_shutdown.connect
def stop(**_kwargs):
    supervisor.stop_supervisor()


def main() -> int:
    with contextlib.suppress(SystemExit):
        app.worker_main([
            "worker", "-P", "prefork", "-c", "1", "--without-gossip", "--without-mingle",
            "--without-heartbeat", "-l", "WARNING", "-n", "supervisor-probe@localhost",
        ])
    if "ok" in RESULT:
        print(f"PASS mode={MODE}: {RESULT['ok']}")
        return 0
    print(f"FAIL: {RESULT.get('error', 'driver did not finish')}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
