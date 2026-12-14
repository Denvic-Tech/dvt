import asyncio
import json
import multiprocessing
import os
import sys
import time
from pathlib import Path
from typing import Any

import redis
from celery import current_task
from celery.signals import (
    worker_before_create_process,
    worker_init,
    worker_process_init,
    worker_process_shutdown,
    worker_ready,
    worker_shutdown,
)
from celery.worker.control import control_command, inspect_command
from kombu import Exchange, Queue
from sqlmodel import Session, select

from core.db.connect import close_clickhouse_pool_managers

from services.task_worker.deps import get_extension_manager
from services.task_worker.deps.pipeline_callbacks import close_redis_clients
from services.task_worker.extension_refresh import (
    ExtensionRuntimeRefresh,
    consumer_is_ready,
    exit_unusable_idle_worker,
    pool_snapshot,
    resume_task_queues,
)
from services.task_worker.heartbeat import HeartbeatSender
from services.task_worker.helpers import get_async_runner, get_worker_id
from services.task_worker.memory_probe import MemoryProbe
from services.task_worker.memory_sampler import PeakBlock, open_peak_block
from services.task_worker.supervisor import (
    DatabaseLostExecutionPorts,
    close_when_settled,
    configure_memory_probe,
    exit_process,
    is_closing,
    open_execution_channel,
    start_memory_sampler,
    start_supervisor,
    stop_memory_sampler,
    stop_supervisor,
)

from src.db import AsyncSessionLocal, async_engine, engine
from src.enums import ExtensionDepsStatus
from src.infra.celery import create_celery_app
from src.logger import (
    add_db_log_sink,
    add_websocket_log_sink,
    db_sink as logger_db_sink,
    logger,
)
from src.logger._multiprocessing.mp_child_sink import add_mp_queue_sink_child
from src.logger._multiprocessing.mp_parent_listener import start_mp_log_listener
from src.modules.extension_management.domain.value_objects import ExtensionManifest
from src.modules.extension_management.infra.db_models import ExtensionRecord
from src.modules.extension_management.infra.dependency_bootstrap import (
    install_local_extension_deps,
    local_dependency_failures,
    replace_local_dependency_failures,
)
from src.modules.extension_management.infra.dependency_manager import (
    ExtensionDependencyManager,
)
from src.runtime.async_runtime import shared_ws_forward
from src.utils.waiting import wait_for_alembic_migrations, wait_for_db

import config

celery_app = create_celery_app("task_worker")

if config.TASK_WORKER.CELERY_WORKER_CONCURRENCY != 1:
    raise RuntimeError(
        "One task_worker container must execute exactly one pipeline task; "
        "set CELERY_WORKER_CONCURRENCY=1."
    )

_TASKS_EXCHANGE = Exchange(config.CELERY.CELERY_TASKS_QUEUE, type="direct")
_DEPS_EXCHANGE = Exchange(config.CELERY.CELERY_DEPS_EXCHANGE, type="direct")

celery_app.conf.update(
    task_default_queue=config.CELERY.CELERY_TASKS_QUEUE,
    task_default_exchange_type="direct",
    task_default_routing_key=config.CELERY.CELERY_TASKS_QUEUE,
    worker_prefetch_multiplier=config.CELERY.CELERY_WORKER_PREFETCH_MULTIPLIER,
    task_acks_late=config.CELERY.CELERY_TASK_ACKS_LATE,
    # Pipeline tasks can have external side effects.  A lost child must be
    # reconciled by PostgreSQL lifecycle state, never silently re-run by Celery.
    task_reject_on_worker_lost=False,
    worker_pool=config.TASK_WORKER.CELERY_WORKER_POOL,
    worker_concurrency=1,
    worker_disable_prefetch=True,
    worker_max_tasks_per_child=config.TASK_WORKER.CELERY_WORKER_MAX_TASKS_PER_CHILD,
    worker_max_memory_per_child=config.TASK_WORKER.CELERY_WORKER_MAX_MEMORY_PER_CHILD,
    imports=("services.task_worker.tasks.worker_tasks",),
    task_track_started=False,
    task_ignore_result=True,
    worker_send_task_events=False,
    task_send_sent_event=False,
    task_queues=[
        Queue(
            config.CELERY.CELERY_TASKS_QUEUE,
            exchange=_TASKS_EXCHANGE,
            routing_key=config.CELERY.CELERY_TASKS_QUEUE,
        ),
        Queue(
            config.CELERY.CELERY_DEPS_QUEUE,
            exchange=_DEPS_EXCHANGE,
            routing_key=config.CELERY.CELERY_DEPS_QUEUE,
        ),
    ],
)

_ws_forward_client: object | None = None
_heartbeat: HeartbeatSender | None = None
_child_sinks_initialized: bool = False
_child_local_sinks_initialized: bool = False
_child_mp_sink_handler_id: int | None = None
_child_uses_local_sinks: bool = False
_child_ws_init_attempted: bool = False
_extension_runtime_initialized: bool = False
_extension_runtime_generation: tuple[tuple[str, ...], ...] | None = None
# What a task process prepared and reported to this warm parent:
# (extension generation, local dependency failures as name -> error).
_extension_child_report: tuple[tuple[tuple[str, ...], ...] | None, dict[str, str]] | None = None
_mp_log_queue: Any | None = None
_mp_log_listener_thread: object | None = None
_mp_log_stop_event: Any | None = None
_CHILD_LOG_SINK_INIT_TIMEOUT_SEC = 3.0
_extension_parent_refresh: ExtensionRuntimeRefresh | None = None
_peak_block: PeakBlock | None = None
_OOM_SCORE_ADJ_PATH = "/proc/self/oom_score_adj"
_worker_consumer: Any | None = None


def _is_prefork_pool() -> bool:
    return str(celery_app.conf.worker_pool).lower() == "prefork"


def _is_main_process() -> bool:
    return multiprocessing.current_process().name == "MainProcess"


def _ensure_mp_log_bridge_transport() -> None:
    global _mp_log_queue, _mp_log_stop_event

    if not _is_prefork_pool() or not _is_main_process():
        return

    if _mp_log_queue is None:
        _mp_log_queue = multiprocessing.Queue(maxsize=config.LOGGING.LOG_QUEUE_MAXSIZE)

    if _mp_log_stop_event is None:
        _mp_log_stop_event = multiprocessing.Event()


def _start_mp_log_bridge_listener() -> None:
    global _mp_log_listener_thread

    if not _is_prefork_pool() or not _is_main_process():
        return

    _ensure_mp_log_bridge_transport()
    if _mp_log_queue is None or _mp_log_stop_event is None:
        return

    if _mp_log_listener_thread is not None and _mp_log_listener_thread.is_alive():
        return

    _mp_log_stop_event.clear()
    # This bridge is intentionally local-only. The Celery MainProcess may fork
    # replacement children at any time, so it must never turn child payloads into
    # gRPC/WS calls. Each already-forked execution child owns its own WS client.
    _mp_log_listener_thread = start_mp_log_listener(
        _mp_log_queue,
        stop_flag_callable=_mp_log_stop_event.is_set,
        drain_timeout=max(0.2, float(config.LOGGING.LOG_FLUSH_INTERVAL_SEC)),
    )


def _stop_mp_log_bridge_listener() -> None:
    global _mp_log_listener_thread, _mp_log_queue, _mp_log_stop_event

    if _mp_log_stop_event is not None:
        _mp_log_stop_event.set()

    if _mp_log_listener_thread is not None:
        _mp_log_listener_thread.join(timeout=5.0)
        _mp_log_listener_thread = None

    if _mp_log_queue is not None:
        _mp_log_queue.close()
        _mp_log_queue.join_thread()
        _mp_log_queue = None

    _mp_log_stop_event = None


def wait_for_redis(timeout: float = 60.0, interval: float = 1.0) -> None:
    redis_client = redis.Redis(
        host=config.VALKEY.VALKEY_HOST,
        port=config.VALKEY.VALKEY_PORT,
        password=config.VALKEY.VALKEY_PASSWORD,
    )
    deadline = time.time() + timeout

    while time.time() < deadline:
        try:
            redis_client.ping()
            logger.info("VALKEY is available for Celery broker")
            return

        except Exception as exc:
            remaining = max(0.0, deadline - time.time())
            logger.info(
                f"Waiting for VALKEY to start (retry in {interval:.1f}s, left ~{remaining:.1f}s): {exc}"
            )
            time.sleep(interval)

    raise TimeoutError("VALKEY did not become available within the timeout period")


async def _init_db_log_sink() -> None:
    if config.LOGGING.LOG_TO_DB and logger_db_sink.DB_SINK_HANDLER_ID is None:
        try:
            loop = asyncio.get_running_loop()
            add_db_log_sink(
                loop=loop,
                level=config.LOGGING.LOG_LEVEL,
                engine=async_engine,
            )
        except Exception as exc:
            logger.error(f"Failed to add DB log sink: {exc}")


async def _init_ws_log_sink() -> None:
    global _ws_forward_client
    if config.LOGGING.LOG_TO_WS and _ws_forward_client is None:
        try:
            loop = asyncio.get_running_loop()
            _ws_forward_client = await shared_ws_forward.get()
            add_websocket_log_sink(
                send_message_callback=_ws_forward_client.send_message,
                level=config.LOGGING.LOG_LEVEL,
                loop=loop,
            )
            logger.info("WebSocket log sink registered via gRPC forward.")
        except Exception as exc:
            logger.error(f"Failed to add WebSocket log sink: {exc}")


async def _init_log_sinks() -> None:
    await _init_db_log_sink()
    await _init_ws_log_sink()


async def _ensure_log_sinks_for_task_process_async() -> None:
    global _child_sinks_initialized, _child_local_sinks_initialized
    global _child_mp_sink_handler_id, _child_uses_local_sinks, _child_ws_init_attempted

    if _child_sinks_initialized:
        return

    if _mp_log_queue is not None:
        try:
            _child_mp_sink_handler_id = add_mp_queue_sink_child(
                log_queue=_mp_log_queue,
                level=config.LOGGING.LOG_LEVEL,
            )
            _child_uses_local_sinks = False
            _child_sinks_initialized = True

            # The multiprocessing bridge only feeds local/DB logging in the
            # MainProcess. WS forwarding is process-scoped in this already-forked
            # child, so future pool forks never inherit an active gRPC runtime.
            # Forwarding is optional: an unavailable Gateway must never block a task.
            if config.LOGGING.LOG_TO_WS and not _child_ws_init_attempted:
                _child_ws_init_attempted = True
                try:
                    await asyncio.wait_for(
                        _init_ws_log_sink(),
                        timeout=_CHILD_LOG_SINK_INIT_TIMEOUT_SEC,
                    )
                except TimeoutError:
                    logger.warning(
                        "Timed out while initializing child WebSocket log sink; "
                        "continuing without WS logging for this worker child."
                    )
            return
        except Exception as exc:
            _child_sinks_initialized = False
            _child_uses_local_sinks = False
            logger.warning(
                f"Child log sink initialization failed, falling back to local sinks: {exc}"
            )

    try:
        await asyncio.wait_for(
            _init_log_sinks(),
            timeout=_CHILD_LOG_SINK_INIT_TIMEOUT_SEC,
        )
    except TimeoutError:
        logger.warning("Timed out while initializing child log sinks; continue without waiting.")
    except Exception as exc:
        logger.warning(f"Child log sink initialization failed: {exc}")
    finally:
        # Logging is auxiliary. One bounded initialization attempt per child is
        # enough; task execution must not repeatedly stall while logging is down.
        _child_local_sinks_initialized = True
        _child_uses_local_sinks = True
        _child_sinks_initialized = True


def ensure_log_sinks_for_task_process() -> None:
    runner = get_async_runner()
    runner.run(_ensure_log_sinks_for_task_process_async())


async def _finalize_task_process_logging_async() -> None:
    global _child_sinks_initialized, _child_local_sinks_initialized
    global _child_mp_sink_handler_id, _child_uses_local_sinks

    await logger.complete()

    if _child_mp_sink_handler_id is not None:
        logger.remove(_child_mp_sink_handler_id)
        _child_mp_sink_handler_id = None

    if _child_uses_local_sinks and _child_local_sinks_initialized:
        await _shutdown_log_sinks()
    else:
        _child_sinks_initialized = False
        _child_local_sinks_initialized = False
        _child_uses_local_sinks = False


def finalize_task_process_logging() -> None:
    runner = get_async_runner()
    runner.run(_finalize_task_process_logging_async())


async def _shutdown_log_sinks() -> None:
    global _ws_forward_client, _child_sinks_initialized, _child_ws_init_attempted
    global _child_local_sinks_initialized, _child_mp_sink_handler_id, _child_uses_local_sinks

    if _ws_forward_client is not None:
        try:
            await _ws_forward_client.close()
            logger.info("gRPC WS forward client closed")
        except Exception as exc:
            logger.warning(f"Failed to close gRPC WS client: {exc}")
        finally:
            _ws_forward_client = None

    await logger.complete()

    if logger_db_sink.DB_SINK_HANDLER_ID is not None:
        logger.remove(logger_db_sink.DB_SINK_HANDLER_ID)
        logger_db_sink.DB_SINK_HANDLER_ID = None

    if _child_mp_sink_handler_id is not None:
        logger.remove(_child_mp_sink_handler_id)
        _child_mp_sink_handler_id = None

    if logger_db_sink.DB_SINK is not None:
        try:
            await logger_db_sink.DB_SINK.close()
        except Exception:
            logger.exception("Error while closing DB sink")
        finally:
            logger_db_sink.DB_SINK = None

    _child_sinks_initialized = False
    _child_local_sinks_initialized = False
    _child_uses_local_sinks = False
    _child_ws_init_attempted = False


async def _load_extension_records() -> list[ExtensionRecord]:
    async with AsyncSessionLocal() as session:
        return list((await session.execute(select(ExtensionRecord))).scalars().all())


def _required_extension_records(
    records: list[ExtensionRecord],
    required_extension_names: set[str] | None,
    *,
    allow_installing: bool = False,
) -> list[ExtensionRecord]:
    """Return the records a task requires, or raise if one of them cannot be used.

    ``allow_installing`` leaves an ``INSTALLING`` extension to the caller, which installs its
    dependencies locally and checks the status again.
    """
    from src.modules.extension_management.infra.identity import resolve_record

    required: list[ExtensionRecord] = []
    for name in sorted(required_extension_names or ()):
        record = resolve_record(records, name)
        if record is None:
            raise RuntimeError(f"Required extension '{name}' is missing")
        if not record.is_installed:
            raise RuntimeError(f"Required extension '{name}' is not installed")
        if not record.is_enabled:
            raise RuntimeError(f"Required extension '{name}' is disabled")
        if record.deps_status != ExtensionDepsStatus.READY and not (
            allow_installing and record.deps_status == ExtensionDepsStatus.INSTALLING
        ):
            raise RuntimeError(
                f"Required extension '{name}' dependencies are not READY: {record.deps_status.value}"
            )
        if record.error_message:
            raise RuntimeError(
                f"Required extension '{name}' is unavailable: {record.error_message}"
            )
        required.append(record)
    return required


def _extension_generation(records: list[ExtensionRecord]) -> tuple[tuple[str, ...], ...]:
    return tuple(
        sorted(
            (
                record.name,
                str(record.current_version or ""),
                str(record.install_path or ""),
                "1" if record.is_installed else "0",
                "1" if record.is_enabled else "0",
                # Errors affect which extensions can be loaded into the registry.
                str(record.error_message or ""),
                record.installed_at.isoformat() if record.installed_at is not None else "",
                json.dumps(
                    {
                        key: value
                        for key, value in ExtensionManifest.from_mapping(
                            record.manifest_json or {}
                        ).model_dump(exclude_none=True).items()
                        if key in (
                            "package_name", "dvt_version", "backend", "nodes",
                            "requirements", "state_schema",
                        )
                    },
                    sort_keys=True,
                ),
            )
            for record in records
            if record.is_installed or record.install_path
        )
    )


async def _read_extension_runtime_generation(
    *,
    required_extension_names: set[str] | None = None,
) -> tuple[tuple[str, ...], ...]:
    records = await _load_extension_records()
    _required_extension_records(records, required_extension_names)
    return _extension_generation(records)


def _require_database_schema() -> None:
    """Fail closed: never consume tasks without the database or on a foreign schema revision."""
    try:
        with Session(engine) as session:
            wait_for_db(session)
            wait_for_alembic_migrations(
                session,
                release_path=config.PROJECT.RELEASE_FILE,
                timeout=config.POSTGRES.MIGRATION_WAIT_TIMEOUT_SEC,
            )
    except Exception as exc:
        # Celery only logs an ordinary exception raised by a signal receiver and then starts
        # consuming. SystemExit is not swallowed: the process ends with a non-zero exit code
        # and the container restart policy makes the failure visible.
        logger.critical(f"Task worker cannot start: the database schema is not ready: {exc}")
        raise SystemExit(1) from exc


async def _initialize_extension_runtime_before_pool() -> None:
    """Load extension nodes before task execution; parent preload is fork-inheritable."""
    if _extension_runtime_initialized:
        return

    try:
        logger.debug("Task worker startup: preparing extensions before pool init")
        await _ensure_extension_runtime_for_task_process_async()
        if await _read_extension_runtime_generation() != _extension_runtime_generation:
            # The synchronization above changed the stored rows itself (a manifest read for
            # the first time) or an installation arrived meanwhile. Prepare that state too,
            # or the first task would take it for a new generation and ask for a refresh.
            await _ensure_extension_runtime_for_task_process_async()
        logger.debug("Task worker startup: extension runtime initialized before pool init")
    finally:
        # asyncio.run() closes its loop after this coroutine. Do not leave pooled
        # async connections bound to that loop or inherited by prefork children.
        await async_engine.dispose()


async def _ensure_extension_runtime_for_task_process_async(
    *,
    required_extension_names: set[str] | None = None,
    install_dependencies: bool = True,
) -> bool:
    """Synchronize this process only when the authoritative extension generation changes.

    Dependencies are installed per extension. An extension that cannot be installed in this
    container is remembered and left out of this process's node runtime; it fails only a
    task that requires it, and it is tried again when such a task arrives.
    """
    global _extension_runtime_initialized, _extension_runtime_generation
    global _extension_child_report

    records = await _load_extension_records()
    required = _required_extension_records(
        records, required_extension_names, allow_installing=install_dependencies,
    )
    current_generation = _extension_generation(records)
    installable = {
        record.name: record for record in records if record.is_installed and record.is_enabled
    }
    previous_failures = local_dependency_failures()
    attempt_failures: dict[str, str] = {}

    if install_dependencies:
        # A READY status may have been produced by another homogeneous worker.
        # A task child owns the local dependency execution barrier before importing
        # the shared-volume runtime.
        known_entries = (
            {entry[0]: entry for entry in _extension_runtime_generation or ()}
            if _extension_runtime_initialized else {}
        )
        to_install = {
            entry[0] for entry in current_generation
            if entry[0] in installable and known_entries.get(entry[0]) != entry
        } | {
            record.name for record in required
            if record.name in previous_failures
            or record.deps_status == ExtensionDepsStatus.INSTALLING
        }
        attempt_failures = await install_local_extension_deps(to_install)
        for name in sorted(to_install):
            record = installable[name]
            if record.deps_status == ExtensionDepsStatus.INSTALLING:
                # The installation task may have been lost or not run yet: this worker's
                # result settles the shared status, as that task would have done.
                await ExtensionDependencyManager().settle_installing_status(
                    name,
                    installed_at=record.installed_at,
                    error_message=attempt_failures.get(name),
                )
        failures = local_dependency_failures()
    elif _extension_child_report is not None:
        # Parent refreshes are requested only after a child has already crossed the
        # barrier, so they skip pip work and take the child's result: its local failures
        # and the generation it prepared. This refresh runs after the child's task, and
        # an installation that arrived meanwhile was not prepared in this container, so
        # the generation read above must not be acknowledged for it.
        reported_generation, failures = _extension_child_report
        _extension_child_report = None
        if reported_generation is not None:
            current_generation = reported_generation
    else:
        failures = previous_failures

    failures = {name: error for name, error in failures.items() if name in installable}
    changed = not (
        _extension_runtime_initialized
        and current_generation == _extension_runtime_generation
        and failures.keys() == previous_failures.keys()
    )
    replace_local_dependency_failures(failures)
    if changed:
        async with AsyncSessionLocal() as session:
            manager = await get_extension_manager(session=session)
            try:
                await manager.sync_installed_extensions()
            finally:
                await manager.close()
        # Do not acknowledge a newer installation that may have arrived while this
        # process was preparing the observed generation.
        _extension_runtime_generation = current_generation
        _extension_runtime_initialized = True

    for record in required:
        if record.name in attempt_failures:
            raise RuntimeError(
                f"Required extension '{record.name}' dependencies could not be installed "
                f"on this worker: {attempt_failures[record.name]}"
            )
    if changed or any(
        record.deps_status == ExtensionDepsStatus.INSTALLING for record in required
    ):
        # Revalidate readiness after the local work.
        await _read_extension_runtime_generation(required_extension_names=required_extension_names)
    return changed


def request_parent_extension_runtime_refresh() -> None:
    """Refresh only the parent whose container crossed the local dependency barrier."""
    if not _is_prefork_pool() or _is_main_process():
        return
    try:
        hostname = getattr(getattr(current_task, "request", None), "hostname", None)
        if not hostname:
            logger.warning("Cannot refresh extension runtime without the current worker hostname")
            return
        celery_app.control.broadcast(
            "dvt_refresh_extension_runtime", destination=[hostname], reply=False,
            arguments={
                "local_failures": local_dependency_failures(),
                "generation": _extension_runtime_generation,
            },
        )
    except Exception as exc:
        # The current child has already reloaded its own runtime, so failure to
        # refresh the warm parent must not invalidate the task being executed.
        logger.warning(f"Failed to request parent extension runtime refresh: {exc}")


def ensure_extension_runtime_for_task_process(
    required_extension_names: set[str] | None = None,
) -> None:
    def state() -> tuple:
        return (
            _extension_runtime_initialized,
            _extension_runtime_generation,
            frozenset(local_dependency_failures()),
        )

    before = state()
    try:
        get_async_runner().run(
            _ensure_extension_runtime_for_task_process_async(
                required_extension_names=required_extension_names
            )
        )
    finally:
        # Also when this task must fail: the warm parent learns what this process prepared,
        # so the next task does not repeat the same local work.
        if state() != before:
            request_parent_extension_runtime_refresh()


def _extension_queue_names() -> tuple[str, str]:
    return (config.CELERY.CELERY_TASKS_QUEUE, config.CELERY.CELERY_DEPS_QUEUE)


def _resume_extension_refresh_queues(consumer) -> None:
    resume_task_queues(consumer, _extension_queue_names())


def _exit_after_refresh_failure(reason: str) -> None:
    """Exit at once unless the supervisor still owes a final write; then it exits later."""
    if not close_when_settled(f"extension runtime refresh failed: {reason}"):
        exit_unusable_idle_worker(reason)


def _get_extension_parent_refresh(consumer) -> ExtensionRuntimeRefresh:
    global _extension_parent_refresh  # noqa: PLW0603 - Parent process runtime binding.
    if _extension_parent_refresh is None or _extension_parent_refresh.consumer is not consumer:
        _extension_parent_refresh = ExtensionRuntimeRefresh(
            consumer,
            _extension_queue_names(),
            submit_reload=lambda: get_async_runner().submit(
                _ensure_extension_runtime_for_task_process_async(install_dependencies=False)
            ),
            on_refreshed=lambda: logger.info("Task worker warm extension runtime refreshed"),
            on_failure=_exit_after_refresh_failure,
            # A worker closing after an unclean death takes no task again.
            may_resume=lambda: not is_closing(),
        )
    return _extension_parent_refresh


def _execution_consumer_is_ready() -> bool:
    if is_closing():
        return False
    if _extension_parent_refresh is not None and _extension_parent_refresh.in_progress:
        return False
    return consumer_is_ready(
        _worker_consumer, _extension_queue_names(), prefork=_is_prefork_pool()
    )


@control_command(name="dvt_refresh_extension_runtime")
def _refresh_extension_runtime_control(state, local_failures=None, generation=None, **_kwargs):
    """Drain the prefork pool, refresh the warm parent, then resume one execution slot."""
    global _extension_child_report  # noqa: PLW0603 - Parent process runtime binding.
    if not _is_prefork_pool() or not _is_main_process():
        return {"ok": "extension runtime refresh is not required for this pool"}
    if is_closing():
        return {"ok": "worker is closing after an unclean execution process death"}
    if local_failures is not None:
        _extension_child_report = (
            # The message transport turns the tuples into lists.
            None if generation is None else tuple(tuple(entry) for entry in generation),
            dict(local_failures),
        )
    if not _get_extension_parent_refresh(state.consumer).request():
        return {"ok": "extension runtime refresh is already scheduled"}
    return {"ok": "extension runtime refresh scheduled after current task drain"}


@inspect_command(name="dvt_runtime_state")
def _inspect_extension_runtime(state, **_kwargs):
    """Expose readiness and refresh progress without task payloads or configuration."""
    result: dict[str, object] = {
        "ready": _execution_consumer_is_ready(),
        "active_queues": [
            name for name in _extension_queue_names()
            if state.consumer.task_consumer is not None
            and state.consumer.task_consumer.consuming_from(name)
        ],
        "refresh": None,
        # Names only: the installation errors stay in this worker's log.
        "extension_dependency_failures": sorted(local_dependency_failures()),
    }
    if _is_prefork_pool():
        refresh = _extension_parent_refresh
        result["refresh"] = (
            refresh.snapshot()
            if refresh is not None and refresh.consumer is state.consumer
            else {"phase": "idle", "failure": None, **pool_snapshot(state.consumer.pool._pool)}
        )
    return result


async def _startup() -> None:
    global _ws_forward_client, _heartbeat

    wait_for_redis()
    _start_mp_log_bridge_listener()
    # The MainProcess can fork future Celery children. It may own the DB sink,
    # but it must never create the gRPC/WebSocket forwarding client.
    if config.LOGGING.LOG_TO_DB:
        await _init_db_log_sink()

    logger.info(f"Task worker {get_worker_id()} service starting up.")
    logger.info(f"LOG_LEVEL: {config.LOGGING.LOG_LEVEL}")
    logger.info(f"LOG_TO_WS: {config.LOGGING.LOG_TO_WS}")
    logger.info(f"LOG_TO_DB: {config.LOGGING.LOG_TO_DB}")

    _heartbeat = HeartbeatSender(is_ready=_execution_consumer_is_ready)
    await _heartbeat.start()
    logger.info("Heartbeat started")


async def _shutdown() -> None:
    global _heartbeat, _worker_consumer  # noqa: PLW0603 - Worker shutdown signal.
    _worker_consumer = None

    logger.info("Task worker service shutting down.")

    if _heartbeat is not None:
        try:
            await _heartbeat.stop()
            logger.info("Heartbeat stopped")
        except Exception as exc:
            logger.warning(f"Failed to stop heartbeat: {exc}")

    _stop_mp_log_bridge_listener()
    await _shutdown_log_sinks()
    try:
        await close_redis_clients()
        logger.info("Task worker Redis event clients closed")
    except Exception as exc:
        logger.warning(f"Failed to close task worker Redis event clients: {exc}")

    _heartbeat = None


@worker_before_create_process.connect
def _prepare_log_bridge_before_child_fork(**_kwargs) -> None:
    _ensure_mp_log_bridge_transport()


@worker_init.connect
def _init_extension_runtime_before_pool(**_kwargs) -> None:
    if _is_prefork_pool() and _is_main_process():
        # Before the pool exists: every execution process inherits the channel by fork.
        open_execution_channel()
        _open_peak_block()
    try:
        _require_database_schema()
        # A failure stays non-fatal here: Celery logs it, and the per-task readiness
        # barrier prepares the extension runtime again before a task may run.
        asyncio.run(_initialize_extension_runtime_before_pool())
    finally:
        # The synchronous health-check pool must not be inherited either.
        engine.dispose()


def _open_peak_block() -> None:
    global _peak_block  # noqa: PLW0603 - MainProcess runtime binding.
    try:
        _peak_block = open_peak_block()
    except Exception as exc:
        # The peak is diagnostic: the worker runs without it.
        logger.warning(f"Task memory peaks are not shared with execution processes: {exc!r}")


def _start_memory_sampling() -> None:
    """Prefork MainProcess. Diagnostic: a failure is logged and the worker runs on."""
    try:
        probe = MemoryProbe()
        configure_memory_probe(probe)
        logger.info(f"Task worker memory probe: {probe.describe()}")
        start_memory_sampler(_peak_block)
    except Exception as exc:
        logger.warning(f"Task memory sampling is not available: {exc!r}")


def _prefer_as_oom_victim() -> None:
    """Execution process: the kernel's OOM killer takes it before any other process."""
    try:
        Path(_OOM_SCORE_ADJ_PATH).write_text("1000", encoding="ascii")
    except OSError as exc:
        logger.warning(f"Could not raise the execution process oom_score_adj: {exc!r}")


def _stop_taking_tasks() -> None:
    """Runs on the hub thread when the worker closes; raises the first error at the end."""
    consumer = _worker_consumer
    if consumer is None:
        return
    names = _extension_queue_names()
    errors: list[Exception] = []
    # Deselect every queue first, so that a reconnect never consumes from one again.
    try:
        consumer.app.amqp.queues.deselect(names)
    except Exception as exc:
        errors.append(exc)
    for name in names:
        try:
            consumer.cancel_task_queue(name)
        except Exception as exc:
            errors.append(exc)
    if errors:
        raise errors[0]


@worker_ready.connect
def _init_worker_main(sender=None, **_kwargs) -> None:
    global _worker_consumer  # noqa: PLW0603 - Worker ready signal.
    _worker_consumer = sender
    if _is_prefork_pool():
        try:
            start_supervisor(
                DatabaseLostExecutionPorts(celery_app=celery_app),
                stop_taking_tasks=_stop_taking_tasks,
            )
        except Exception as exc:
            # Celery only logs an exception raised here. Without the supervisor no finished
            # task is reported and no final state can be handed over: let the restart
            # policy try again.
            exit_process(f"the task worker supervisor cannot start: {exc!r}")
        _start_memory_sampling()
    runner = get_async_runner()
    runner.run(_startup())


def _drop_inherited_queued_log_handlers() -> None:
    """Remove loguru handlers whose queue and writer thread belong to the MainProcess.

    A process killed while it writes to such a queue leaves the queue's lock held for every
    process that shares it. The execution process logs through the bridge sink instead,
    added when its task starts. In a process that does not own the handler, loguru's
    ``remove`` neither writes to the queue nor joins the writer thread.
    """
    pid = os.getpid()
    # loguru has no public view of handler ownership.
    for handler_id, handler in tuple(logger._core.handlers.items()):
        if getattr(handler, "_enqueue", False) and handler._owner_process_pid != pid:
            logger.remove(handler_id)
            if handler_id == logger_db_sink.DB_SINK_HANDLER_ID:
                # The sink object belongs to the MainProcess as well.
                logger_db_sink.DB_SINK_HANDLER_ID = None
                logger_db_sink.DB_SINK = None


@worker_process_init.connect
def _init_worker_child(**_kwargs) -> None:
    """
    SpawnPoolWorker safety: ensure Celery fast trace locals are initialized.
    Without this, child may crash with:
    ValueError: not enough values to unpack (expected 3, got 0)
    in celery.app.trace.fast_trace_task.
    """
    _drop_inherited_queued_log_handlers()
    if sys.platform.startswith("linux") and _is_prefork_pool() and not _is_main_process():
        _prefer_as_oom_victim()
    engine.dispose()

    # Так как dispose() у AsyncEngine возвращает корутину,
    # а этот обработчик синхронный, используем простой трюк:
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            loop.create_task(async_engine.dispose())
        else:
            loop.run_until_complete(async_engine.dispose())
        logger.info("Success dispose db connection")
    except Exception as e:
        # Если цикла еще нет, SQLAlchemy сама создаст новый пул при первом запросе,
        # но принудительный dispose лучше сделать явно.
        logger.warning(f"Could not dispose async_engine: {e}")

    if not sys.platform.startswith("win"):
        return

    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    try:
        from celery.app import trace as celery_trace

        if not celery_trace._localized:
            celery_trace.setup_worker_optimizations(celery_app)

        for task in celery_app.tasks.values():
            if getattr(task, "__trace__", None) is None:
                task.__trace__ = celery_trace.build_tracer(task.name, task, app=celery_app)
    except Exception as exc:
        logger.warning(f"Failed to initialize celery trace optimization in worker child: {exc}")
        try:
            from celery.app import trace as celery_trace

            celery_trace.reset_worker_optimizations(celery_app)
        except Exception as fallback_exc:
            logger.warning(
                f"Failed to disable celery fast trace fallback in worker child: {fallback_exc}"
            )

    # Do not perform network/log sink initialization here.
    # Child must become "UP" quickly; sink init is done lazily inside task execution.


@worker_process_shutdown.connect
def _shutdown_worker_child(**_kwargs) -> None:
    runner = get_async_runner()
    # This hook stays fork-safe and does not rebuild the extension runtime.
    try:
        close_clickhouse_pool_managers()
    except Exception as exc:
        logger.warning(f"Failed to close ClickHouse HTTP pool managers: {exc}")
    finally:
        runner.stop()


@worker_shutdown.connect
def _shutdown_worker_main(**_kwargs) -> None:
    stop_memory_sampler()
    stop_supervisor()
    runner = get_async_runner()
    runner.run(_shutdown())
    runner.stop()
