from __future__ import annotations

import asyncio
import os
import queue
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.task_worker import celery_app

from src.enums import ExtensionDepsStatus
from src.logger import db_sink as logger_db_sink
from src.modules.extension_management.infra import dependency_bootstrap


@pytest.fixture(autouse=True)
def _no_local_dependency_failures(monkeypatch) -> None:
    monkeypatch.setattr(dependency_bootstrap, "_local_dependency_failures", {})
    monkeypatch.setattr(celery_app, "_extension_child_report", None)


def _extension(name: str, version: str = "1", **fields) -> SimpleNamespace:
    return SimpleNamespace(**{
        "name": name, "version": version, "is_installed": True, "is_enabled": True,
        "deps_status": ExtensionDepsStatus.READY, "error_message": None,
        "installed_at": None, "manifest_json": {}, **fields,
    })


def _use_extension_records(monkeypatch, records: list) -> None:
    async def _load():
        return list(records)

    monkeypatch.setattr(celery_app, "_load_extension_records", _load)
    monkeypatch.setattr(
        celery_app, "_extension_generation",
        lambda items: tuple(sorted((item.name, item.version) for item in items)),
    )


def test_task_worker_uses_configured_visibility_timeout() -> None:
    timeout = celery_app.config.CELERY.CELERY_VISIBILITY_TIMEOUT_SEC

    assert celery_app.celery_app.conf.broker_transport_options["visibility_timeout"] == timeout
    assert (
        celery_app.celery_app.conf.result_backend_transport_options["visibility_timeout"]
        == timeout
    )
    assert celery_app.celery_app.conf.visibility_timeout == timeout


def test_extension_runtime_is_initialized_before_prefork_pool(monkeypatch) -> None:
    events: list[str] = []

    async def _fake_initialize_extension_runtime() -> None:
        events.append("extensions.initialized")

    class _FakeEngine:
        def dispose(self) -> None:
            events.append("engine.disposed")

    monkeypatch.setattr(
        celery_app, "_require_database_schema", lambda: events.append("schema.ready")
    )
    monkeypatch.setattr(
        celery_app,
        "_initialize_extension_runtime_before_pool",
        _fake_initialize_extension_runtime,
    )
    monkeypatch.setattr(celery_app, "engine", _FakeEngine())

    celery_app._init_extension_runtime_before_pool()

    assert events == ["schema.ready", "extensions.initialized", "engine.disposed"]


def test_worker_start_is_aborted_when_database_schema_is_not_ready(monkeypatch) -> None:
    events: list[str] = []

    class _FakeSessionContext:
        def __enter__(self):
            return object()

        def __exit__(self, *_args) -> None:
            return None

    class _FakeEngine:
        def dispose(self) -> None:
            events.append("engine.disposed")

    async def _fake_initialize_extension_runtime() -> None:
        events.append("extensions.initialized")

    def _schema_never_ready(_session, **_kwargs) -> None:
        raise TimeoutError("Database did not reach the expected Alembic revision")

    monkeypatch.setattr(celery_app, "Session", lambda _engine: _FakeSessionContext())
    monkeypatch.setattr(celery_app, "wait_for_db", lambda _session: events.append("db.ready"))
    monkeypatch.setattr(celery_app, "wait_for_alembic_migrations", _schema_never_ready)
    monkeypatch.setattr(
        celery_app,
        "_initialize_extension_runtime_before_pool",
        _fake_initialize_extension_runtime,
    )
    monkeypatch.setattr(celery_app, "engine", _FakeEngine())

    # Celery swallows ordinary exceptions from signal receivers, so only SystemExit
    # keeps a worker without a usable schema from consuming tasks.
    with pytest.raises(SystemExit) as exit_info:
        celery_app._init_extension_runtime_before_pool()

    assert exit_info.value.code == 1
    assert events == ["db.ready", "engine.disposed"]


@pytest.mark.asyncio
async def test_extension_runtime_syncs_and_closes_pre_fork_resources(monkeypatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(celery_app, "_extension_runtime_initialized", False)

    class _FakeAsyncSessionContext:
        async def __aenter__(self):
            events.append("async_db.session.open")
            return object()

        async def __aexit__(self, *_args) -> None:
            events.append("async_db.session.close")

    class _FakeDistributorClient:
        async def aclose(self) -> None:
            events.append("distributor.close")

    class _FakeManager:
        distributor_client = _FakeDistributorClient()

        async def sync_installed_extensions(self) -> None:
            events.append("extensions.sync")

        async def close(self) -> None:
            await self.distributor_client.aclose()

    class _FakeAsyncEngine:
        async def dispose(self) -> None:
            events.append("async_engine.dispose")

    async def _fake_install_local_extension_deps(_names) -> dict:
        events.append("extensions.deps")
        return {}

    async def _fake_get_extension_manager(*, session):
        assert session is not None
        events.append("extensions.manager")
        return _FakeManager()

    monkeypatch.setattr(
        celery_app,
        "install_local_extension_deps",
        _fake_install_local_extension_deps,
    )
    monkeypatch.setattr(
        celery_app,
        "AsyncSessionLocal",
        lambda: _FakeAsyncSessionContext(),
    )
    monkeypatch.setattr(celery_app, "get_extension_manager", _fake_get_extension_manager)
    monkeypatch.setattr(celery_app, "async_engine", _FakeAsyncEngine())

    _use_extension_records(monkeypatch, [_extension("base")])

    await celery_app._initialize_extension_runtime_before_pool()

    assert celery_app._extension_runtime_initialized is True
    assert events == [
        "extensions.deps",
        "async_db.session.open",
        "extensions.manager",
        "extensions.sync",
        "distributor.close",
        "async_db.session.close",
        "async_engine.dispose",
    ]


@pytest.mark.asyncio
async def test_spawned_child_lazy_extension_bootstrap_runs_once(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(celery_app, "_extension_runtime_initialized", False)
    monkeypatch.setattr(celery_app, "_extension_runtime_generation", None)

    async def _deps(names) -> dict:
        calls.append(("deps", sorted(names)))
        return {}

    class _SessionContext:
        async def __aenter__(self):
            return object()
        async def __aexit__(self, *_args):
            return False

    class _Distributor:
        async def aclose(self):
            calls.append("close")

    class _Manager:
        distributor_client = _Distributor()

        async def sync_installed_extensions(self):
            calls.append("sync")

        async def close(self):
            await self.distributor_client.aclose()

    async def _manager(*, session):
        assert session is not None
        return _Manager()

    _use_extension_records(monkeypatch, [_extension("extension-a")])
    monkeypatch.setattr(celery_app, "install_local_extension_deps", _deps)
    monkeypatch.setattr(celery_app, "AsyncSessionLocal", lambda: _SessionContext())
    monkeypatch.setattr(celery_app, "get_extension_manager", _manager)

    assert await celery_app._ensure_extension_runtime_for_task_process_async() is True
    assert await celery_app._ensure_extension_runtime_for_task_process_async() is False

    assert calls == [("deps", ["extension-a"]), "sync", "close", ("deps", [])]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old_generation", "new_generation"),
    [
        ((), (("extension-a", "1"), ("extension-b", "1"))),
        ((("extension-a", "1"), ("extension-b", "1")), (("extension-a", "2"), ("extension-b", "1"))),
    ],
)
async def test_process_runtime_reloads_once_for_extension_install_or_update(
    monkeypatch,
    old_generation,
    new_generation,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(celery_app, "_extension_runtime_initialized", True)
    monkeypatch.setattr(celery_app, "_extension_runtime_generation", old_generation)

    async def _deps(names) -> dict:
        calls.append(("deps", sorted(names)))
        return {}

    class _SessionContext:
        async def __aenter__(self):
            return object()
        async def __aexit__(self, *_args):
            return False

    class _Manager:
        distributor_client = None

        async def sync_installed_extensions(self):
            calls.append("registry.reload")

        async def close(self):
            return None

    async def _manager(*, session):
        assert session is not None
        return _Manager()

    _use_extension_records(
        monkeypatch, [_extension(name, version) for name, version in new_generation],
    )
    monkeypatch.setattr(celery_app, "install_local_extension_deps", _deps)
    monkeypatch.setattr(celery_app, "AsyncSessionLocal", lambda: _SessionContext())
    monkeypatch.setattr(celery_app, "get_extension_manager", _manager)

    assert await celery_app._ensure_extension_runtime_for_task_process_async(
        required_extension_names={"extension-a"}
    ) is True
    assert await celery_app._ensure_extension_runtime_for_task_process_async(
        required_extension_names={"extension-a"}
    ) is False

    # Only the extension whose generation entry changed is installed again.
    changed = sorted(name for name, _ in set(new_generation) - set(old_generation))
    assert calls == [("deps", changed), "registry.reload", ("deps", [])]
    assert celery_app._extension_runtime_generation == new_generation


def test_recycled_spawned_child_starts_with_fresh_extension_bootstrap(monkeypatch) -> None:
    class _Runner:
        def __init__(self):
            self.calls = 0

        def run(self, coro):
            self.calls += 1
            coro.close()
            return False

    runner = _Runner()
    monkeypatch.setattr(celery_app, "_extension_runtime_initialized", False)
    monkeypatch.setattr(celery_app, "get_async_runner", lambda: runner)

    celery_app.ensure_extension_runtime_for_task_process()

    assert runner.calls == 1


def test_task_process_reports_new_local_failure_to_parent_even_when_the_task_fails(
    monkeypatch,
) -> None:
    class _Runner:
        def run(self, coro):
            coro.close()
            dependency_bootstrap.replace_local_dependency_failures({"broken": "No wheel"})
            raise RuntimeError("Required extension 'broken' dependencies could not be installed")

    requests: list[str] = []
    monkeypatch.setattr(celery_app, "get_async_runner", _Runner)
    monkeypatch.setattr(
        celery_app, "request_parent_extension_runtime_refresh", lambda: requests.append("refresh"),
    )

    with pytest.raises(RuntimeError, match="could not be installed"):
        celery_app.ensure_extension_runtime_for_task_process({"broken"})
    assert requests == ["refresh"]

    # The same failure again changes nothing, so the parent is not refreshed again.
    with pytest.raises(RuntimeError, match="could not be installed"):
        celery_app.ensure_extension_runtime_for_task_process({"broken"})
    assert requests == ["refresh"]


def test_parent_refresh_control_keeps_reported_local_failures(monkeypatch) -> None:
    refresh = MagicMock()
    monkeypatch.setattr(celery_app, "_get_extension_parent_refresh", lambda _consumer: refresh)
    monkeypatch.setattr(celery_app, "_is_prefork_pool", lambda: True)
    monkeypatch.setattr(celery_app, "_is_main_process", lambda: True)
    state = SimpleNamespace(consumer=object())

    # The generation arrives as lists: the message transport has no tuples.
    celery_app._refresh_extension_runtime_control(
        state, local_failures={"broken": "No wheel"}, generation=[["extension-a", "1"]],
    )
    report = ((("extension-a", "1"),), {"broken": "No wheel"})
    assert celery_app._extension_child_report == report

    # A refresh requested without a report does not erase it.
    celery_app._refresh_extension_runtime_control(state)
    assert celery_app._extension_child_report == report


def test_changed_prefork_child_requests_warm_parent_refresh(monkeypatch) -> None:
    broadcasts = []

    class _Control:
        def broadcast(
            self, command: str, *, destination: list[str], reply: bool, arguments: dict,
        ):
            broadcasts.append((command, destination, reply, arguments))

    monkeypatch.setattr(
        celery_app, "current_task",
        SimpleNamespace(request=SimpleNamespace(hostname="celery@worker-a")),
    )

    monkeypatch.setattr(celery_app, "_is_prefork_pool", lambda: True)
    monkeypatch.setattr(celery_app, "_is_main_process", lambda: False)
    monkeypatch.setattr(celery_app.celery_app, "control", _Control())
    monkeypatch.setattr(celery_app, "_extension_runtime_generation", (("extension-a", "1"),))
    dependency_bootstrap.replace_local_dependency_failures({"broken": "No matching wheel"})

    celery_app.request_parent_extension_runtime_refresh()

    assert broadcasts == [(
        "dvt_refresh_extension_runtime", ["celery@worker-a"], False,
        {
            "local_failures": {"broken": "No matching wheel"},
            "generation": (("extension-a", "1"),),
        },
    )]


def test_parent_refresh_control_uses_controller_and_reports_duplicate(monkeypatch) -> None:
    refresh = MagicMock()
    refresh.request.side_effect = [True, False]
    consumer = object()
    get_refresh = MagicMock(return_value=refresh)
    monkeypatch.setattr(celery_app, "_get_extension_parent_refresh", get_refresh)
    monkeypatch.setattr(celery_app, "_is_prefork_pool", lambda: True)
    monkeypatch.setattr(celery_app, "_is_main_process", lambda: True)

    assert celery_app._refresh_extension_runtime_control(SimpleNamespace(consumer=consumer)) == {
        "ok": "extension runtime refresh scheduled after current task drain"
    }
    assert celery_app._refresh_extension_runtime_control(SimpleNamespace(consumer=consumer)) == {
        "ok": "extension runtime refresh is already scheduled"
    }
    get_refresh.assert_called_with(consumer)


def test_refresh_controller_submits_reload_without_blocking_celery(monkeypatch) -> None:
    runner = MagicMock()
    monkeypatch.setattr(celery_app, "_extension_parent_refresh", None)
    monkeypatch.setattr(celery_app, "get_async_runner", lambda: runner)
    refresh = celery_app._get_extension_parent_refresh(object())
    assert refresh.submit_reload() is runner.submit.return_value
    runner.submit.call_args.args[0].close()
    runner.run.assert_not_called()


def test_heartbeat_readiness_is_false_while_refresh_is_in_progress(monkeypatch) -> None:
    monkeypatch.setattr(
        celery_app, "_extension_parent_refresh", SimpleNamespace(in_progress=True)
    )
    monkeypatch.setattr(celery_app, "consumer_is_ready", lambda *_args, **_kwargs: True)
    assert celery_app._execution_consumer_is_ready() is False


def test_prefork_child_uses_only_fork_safe_initialization(monkeypatch) -> None:
    events: list[str] = []

    monkeypatch.setattr(celery_app.sys, "platform", "linux")
    monkeypatch.setattr(celery_app.engine, "dispose", lambda: events.append("engine.dispose"))
    monkeypatch.setattr(
        celery_app.asyncio,
        "get_event_loop",
        lambda: (_ for _ in ()).throw(RuntimeError("event loop is not initialized")),
    )
    celery_app._init_worker_child()

    assert events == ["engine.dispose"]


@pytest.mark.asyncio
async def test_main_process_db_logging_does_not_create_ws_grpc_client(monkeypatch) -> None:
    events: list[str] = []

    async def _db_sink() -> None:
        events.append("db")

    async def _ws_sink() -> None:
        events.append("ws")

    monkeypatch.setattr(celery_app.config.LOGGING, "LOG_TO_DB", True)
    monkeypatch.setattr(celery_app, "wait_for_redis", lambda: None)
    monkeypatch.setattr(celery_app, "_start_mp_log_bridge_listener", lambda: None)
    monkeypatch.setattr(celery_app, "_init_db_log_sink", _db_sink)
    monkeypatch.setattr(celery_app, "_init_ws_log_sink", _ws_sink)

    class _Heartbeat:
        def __init__(self, *, is_ready):
            assert is_ready is celery_app._execution_consumer_is_ready

        async def start(self): return None

    monkeypatch.setattr(celery_app, "HeartbeatSender", _Heartbeat)

    await celery_app._startup()

    assert events == ["db"]


def test_main_process_log_bridge_never_receives_ws_forward_handler(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class _Thread:
        def is_alive(self):
            return True

    def _start_listener(_queue, *, stop_flag_callable, drain_timeout, payload_handler=None):
        captured["payload_handler"] = payload_handler
        captured["stop_flag_callable"] = stop_flag_callable
        captured["drain_timeout"] = drain_timeout
        return _Thread()

    monkeypatch.setattr(celery_app, "_is_main_process", lambda: True)
    monkeypatch.setattr(celery_app, "_is_prefork_pool", lambda: True)
    monkeypatch.setattr(celery_app, "_mp_log_queue", queue.Queue())
    monkeypatch.setattr(celery_app, "_mp_log_stop_event", threading.Event())
    monkeypatch.setattr(celery_app, "_mp_log_listener_thread", None)
    monkeypatch.setattr(celery_app, "start_mp_log_listener", _start_listener)
    monkeypatch.setattr(celery_app, "_ws_forward_client", None)

    celery_app._start_mp_log_bridge_listener()

    assert captured["payload_handler"] is None
    assert celery_app._ws_forward_client is None


@pytest.mark.asyncio
async def test_forked_child_owns_ws_client_even_when_using_parent_log_bridge(monkeypatch) -> None:
    init_ws = AsyncMock()
    monkeypatch.setattr(celery_app.config.LOGGING, "LOG_TO_WS", True)
    monkeypatch.setattr(celery_app, "_mp_log_queue", object())
    monkeypatch.setattr(celery_app, "_child_sinks_initialized", False)
    monkeypatch.setattr(celery_app, "_child_ws_init_attempted", False)
    monkeypatch.setattr(celery_app, "_child_mp_sink_handler_id", None)
    monkeypatch.setattr(celery_app, "add_mp_queue_sink_child", lambda **_kwargs: 17)
    monkeypatch.setattr(celery_app, "_init_ws_log_sink", init_ws)

    await celery_app._ensure_log_sinks_for_task_process_async()

    init_ws.assert_awaited_once()
    assert celery_app._child_mp_sink_handler_id == 17


@pytest.mark.asyncio
async def test_forked_child_ws_logging_timeout_is_best_effort_and_not_retried(monkeypatch) -> None:
    calls = 0

    class _FakeLogger:
        async def _awaitable(self):
            return None

        def complete(self):
            return self._awaitable()

        def remove(self, _handler_id: int) -> None:
            return None

        def warning(self, *_args, **_kwargs) -> None:
            return None

    async def _hanging_ws_sink() -> None:
        nonlocal calls
        calls += 1
        await asyncio.Event().wait()

    monkeypatch.setattr(celery_app, "logger", _FakeLogger())
    monkeypatch.setattr(celery_app.config.LOGGING, "LOG_TO_WS", True)
    monkeypatch.setattr(celery_app, "_mp_log_queue", object())
    monkeypatch.setattr(celery_app, "_child_sinks_initialized", False)
    monkeypatch.setattr(celery_app, "_child_local_sinks_initialized", False)
    monkeypatch.setattr(celery_app, "_child_mp_sink_handler_id", None)
    monkeypatch.setattr(celery_app, "_child_uses_local_sinks", False)
    monkeypatch.setattr(celery_app, "_child_ws_init_attempted", False)
    monkeypatch.setattr(celery_app, "_CHILD_LOG_SINK_INIT_TIMEOUT_SEC", 0.01)
    monkeypatch.setattr(celery_app, "add_mp_queue_sink_child", lambda **_kwargs: 17)
    monkeypatch.setattr(celery_app, "_init_ws_log_sink", _hanging_ws_sink)

    await asyncio.wait_for(
        celery_app._ensure_log_sinks_for_task_process_async(),
        timeout=0.2,
    )

    # Task-scoped finalization removes the MP sink and resets sink state. A
    # second initialization in the same process remains best-effort and must not
    # repeatedly block on the same unavailable WS endpoint.
    await celery_app._finalize_task_process_logging_async()
    await celery_app._ensure_log_sinks_for_task_process_async()

    assert calls == 1
    assert celery_app._child_ws_init_attempted is True
    assert celery_app._child_sinks_initialized is True
    assert celery_app._child_mp_sink_handler_id == 17
    assert celery_app._child_uses_local_sinks is False


@pytest.mark.asyncio
async def test_ready_startup_does_not_reload_extensions_after_pool_creation(monkeypatch) -> None:
    events: list[str] = []

    class _FakeHeartbeat:
        def __init__(self, *, is_ready):
            assert is_ready is celery_app._execution_consumer_is_ready

        async def start(self) -> None:
            events.append("heartbeat.start")

    monkeypatch.setattr(celery_app, "wait_for_redis", lambda: events.append("redis.wait"))
    monkeypatch.setattr(
        celery_app,
        "_start_mp_log_bridge_listener",
        lambda: events.append("logging.bridge"),
    )

    async def _fake_init_log_sinks() -> None:
        events.append("logging.sinks")

    monkeypatch.setattr(celery_app, "_init_log_sinks", _fake_init_log_sinks)
    monkeypatch.setattr(celery_app, "HeartbeatSender", _FakeHeartbeat)

    await celery_app._startup()

    assert events == [
        "redis.wait",
        "logging.bridge",
        "heartbeat.start",
    ]


@pytest.mark.asyncio
async def test_shutdown_closes_actual_db_sink_instance(monkeypatch):
    class _FakeLogger:
        def __init__(self):
            self.removed: list[int] = []

        def info(self, *_args, **_kwargs):
            return None

        def warning(self, *_args, **_kwargs):
            return None

        def error(self, *_args, **_kwargs):
            return None

        def exception(self, *_args, **_kwargs):
            return None

        async def _awaitable(self):
            return None

        def complete(self):
            return self._awaitable()

        def remove(self, handler_id: int):
            self.removed.append(handler_id)

    class _FakeSink:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    fake_logger = _FakeLogger()
    fake_sink = _FakeSink()
    close_redis_clients_called = {"value": False}

    async def _fake_close_redis_clients():
        close_redis_clients_called["value"] = True

    monkeypatch.setattr(celery_app, "logger", fake_logger)
    monkeypatch.setattr(celery_app, "_heartbeat", None)
    monkeypatch.setattr(celery_app, "_ws_forward_client", None)
    monkeypatch.setattr(celery_app, "close_redis_clients", _fake_close_redis_clients)

    previous_handler_id = logger_db_sink.DB_SINK_HANDLER_ID
    previous_sink = logger_db_sink.DB_SINK
    logger_db_sink.DB_SINK_HANDLER_ID = 17
    logger_db_sink.DB_SINK = fake_sink

    try:
        await celery_app._shutdown()
        assert fake_logger.removed == [17]
        assert fake_sink.closed is True
        assert close_redis_clients_called["value"] is True
        assert logger_db_sink.DB_SINK_HANDLER_ID is None
        assert logger_db_sink.DB_SINK is None
    finally:
        logger_db_sink.DB_SINK_HANDLER_ID = previous_handler_id
        logger_db_sink.DB_SINK = previous_sink


@pytest.mark.asyncio
async def test_finalize_task_process_logging_closes_local_sinks(monkeypatch):
    removed: list[int] = []
    shutdown_calls = {"count": 0}

    class _FakeLogger:
        async def _awaitable(self):
            return None

        def complete(self):
            return self._awaitable()

        def remove(self, handler_id: int):
            removed.append(handler_id)

    async def _fake_shutdown_log_sinks():
        shutdown_calls["count"] += 1

    monkeypatch.setattr(celery_app, "logger", _FakeLogger())
    monkeypatch.setattr(celery_app, "_shutdown_log_sinks", _fake_shutdown_log_sinks)
    monkeypatch.setattr(celery_app, "_child_sinks_initialized", True)
    monkeypatch.setattr(celery_app, "_child_local_sinks_initialized", True)
    monkeypatch.setattr(celery_app, "_child_uses_local_sinks", True)
    monkeypatch.setattr(celery_app, "_child_mp_sink_handler_id", None)

    await celery_app._finalize_task_process_logging_async()

    assert removed == []
    assert shutdown_calls["count"] == 1


@pytest.mark.asyncio
async def test_finalize_task_process_logging_removes_mp_handler(monkeypatch):
    removed: list[int] = []

    class _FakeLogger:
        async def _awaitable(self):
            return None

        def complete(self):
            return self._awaitable()

        def remove(self, handler_id: int):
            removed.append(handler_id)

    monkeypatch.setattr(celery_app, "logger", _FakeLogger())
    monkeypatch.setattr(celery_app, "_child_sinks_initialized", True)
    monkeypatch.setattr(celery_app, "_child_local_sinks_initialized", False)
    monkeypatch.setattr(celery_app, "_child_uses_local_sinks", False)
    monkeypatch.setattr(celery_app, "_child_mp_sink_handler_id", 23)

    await celery_app._finalize_task_process_logging_async()

    assert removed == [23]
    assert celery_app._child_mp_sink_handler_id is None
    assert celery_app._child_sinks_initialized is False
    assert celery_app._child_local_sinks_initialized is False
    assert celery_app._child_uses_local_sinks is False


def test_shutdown_worker_child_closes_clickhouse_pools_before_stopping_runner(monkeypatch):
    events: list[str] = []

    class _FakeRunner:
        def stop(self) -> None:
            events.append("runner.stop")

    def _get_async_runner() -> _FakeRunner:
        return _FakeRunner()

    monkeypatch.setattr(celery_app, "get_async_runner", _get_async_runner)
    monkeypatch.setattr(
        celery_app,
        "close_clickhouse_pool_managers",
        lambda: events.append("clickhouse.close"),
    )

    celery_app._shutdown_worker_child()

    assert events == ["clickhouse.close", "runner.stop"]


def test_shutdown_worker_child_stops_runner_when_clickhouse_cleanup_fails(monkeypatch):
    warnings: list[str] = []
    runner_stopped = {"value": False}

    class _FakeRunner:
        def stop(self) -> None:
            runner_stopped["value"] = True

    class _FakeLogger:
        def warning(self, message: str) -> None:
            warnings.append(message)

    def _raise_cleanup_error() -> None:
        raise RuntimeError("cleanup failed")

    def _get_async_runner() -> _FakeRunner:
        return _FakeRunner()

    monkeypatch.setattr(celery_app, "get_async_runner", _get_async_runner)
    monkeypatch.setattr(celery_app, "logger", _FakeLogger())
    monkeypatch.setattr(
        celery_app,
        "close_clickhouse_pool_managers",
        _raise_cleanup_error,
    )

    celery_app._shutdown_worker_child()

    assert runner_stopped["value"] is True
    assert warnings == ["Failed to close ClickHouse HTTP pool managers: cleanup failed"]


def test_runtime_inspect_reports_idle_pool_without_creating_refresh(monkeypatch):
    raw = SimpleNamespace(_pool=[], _cache={}, _processes=1, _fileno_to_inq={})
    consumer = SimpleNamespace(
        pool=SimpleNamespace(_pool=raw),
        task_consumer=SimpleNamespace(consuming_from=lambda _name: False),
    )
    monkeypatch.setattr(celery_app, "_extension_parent_refresh", None)
    monkeypatch.setattr(celery_app, "_is_prefork_pool", lambda: True)
    monkeypatch.setattr(celery_app, "_execution_consumer_is_ready", lambda: False)
    dependency_bootstrap.replace_local_dependency_failures({"broken": "No wheel"})

    result = celery_app._inspect_extension_runtime(SimpleNamespace(consumer=consumer))
    assert result["ready"] is False
    assert result["active_queues"] == []
    assert result["extension_dependency_failures"] == ["broken"]
    assert result["refresh"]["pool_target_size"] == 1
    assert result["refresh"]["children"] == []
    assert celery_app._extension_parent_refresh is None


def test_closing_worker_is_not_ready_and_starts_or_resumes_no_refresh(monkeypatch) -> None:
    monkeypatch.setattr(celery_app, "is_closing", lambda: True)
    monkeypatch.setattr(celery_app, "consumer_is_ready", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(celery_app, "_extension_parent_refresh", None)
    monkeypatch.setattr(celery_app, "_is_prefork_pool", lambda: True)
    monkeypatch.setattr(celery_app, "_is_main_process", lambda: True)

    assert celery_app._execution_consumer_is_ready() is False
    assert celery_app._get_extension_parent_refresh(object()).may_resume() is False

    get_refresh = MagicMock()
    monkeypatch.setattr(celery_app, "_get_extension_parent_refresh", get_refresh)
    result = celery_app._refresh_extension_runtime_control(
        SimpleNamespace(consumer=object()), local_failures={}, generation=None
    )
    assert "closing" in result["ok"]
    get_refresh.assert_not_called()


def test_unclean_death_hook_cancels_both_task_queues(monkeypatch) -> None:
    consumer = MagicMock()
    monkeypatch.setattr(celery_app, "_worker_consumer", consumer)

    celery_app._stop_taking_tasks()

    names = celery_app._extension_queue_names()
    consumer.app.amqp.queues.deselect.assert_called_once_with(names)
    assert [call.args[0] for call in consumer.cancel_task_queue.call_args_list] == list(names)


def test_stop_hook_deselects_and_cancels_every_queue_before_raising(monkeypatch) -> None:
    consumer = MagicMock()
    first_error = ConnectionError("connection is dropping")
    consumer.cancel_task_queue.side_effect = [first_error, None]
    monkeypatch.setattr(celery_app, "_worker_consumer", consumer)

    with pytest.raises(ConnectionError) as raised:
        celery_app._stop_taking_tasks()

    assert raised.value is first_error
    consumer.app.amqp.queues.deselect.assert_called_once()
    assert consumer.cancel_task_queue.call_count == 2


@pytest.mark.parametrize("owes_a_write", [True, False])
def test_refresh_failure_exits_only_when_no_final_write_is_owed(monkeypatch, owes_a_write):
    exits: list[str] = []
    monkeypatch.setattr(celery_app, "close_when_settled", lambda _reason: owes_a_write)
    monkeypatch.setattr(celery_app, "exit_unusable_idle_worker", exits.append)
    monkeypatch.setattr(celery_app, "_extension_parent_refresh", None)

    refresh = celery_app._get_extension_parent_refresh(object())
    refresh.on_failure("reload timed out")

    assert exits == ([] if owes_a_write else ["reload timed out"])


def test_worker_exits_when_the_supervisor_cannot_start(monkeypatch) -> None:
    class _Exited(BaseException):
        pass

    def _exit(reason: str):
        raise _Exited(reason)

    def _broken_ports(**_kwargs):
        raise OSError("no file descriptors left")

    runner = MagicMock()
    monkeypatch.setattr(celery_app, "_is_prefork_pool", lambda: True)
    monkeypatch.setattr(celery_app, "DatabaseLostExecutionPorts", _broken_ports)
    monkeypatch.setattr(celery_app, "exit_process", _exit)
    monkeypatch.setattr(celery_app, "get_async_runner", lambda: runner)

    with pytest.raises(_Exited, match="no file descriptors left"):
        celery_app._init_worker_main(sender=object())
    runner.run.assert_not_called()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
def test_forked_execution_process_drops_handlers_queued_to_the_main_process() -> None:
    queued_id = celery_app.logger.add(lambda _message: None, enqueue=True)
    read_fd, write_fd = os.pipe()
    try:
        pid = os.fork()
        if pid == 0:  # pragma: no cover - runs in the forked child
            try:
                celery_app._drop_inherited_queued_log_handlers()
                remaining = set(celery_app.logger._core.handlers)
                celery_app.logger.info("logged by the child")
                celery_app.logger.complete()
                os.write(write_fd, b"dropped" if queued_id not in remaining and remaining else b"kept")
            finally:
                os._exit(0)
        os.waitpid(pid, 0)
        os.close(write_fd)
        assert os.read(read_fd, 16) == b"dropped"
        assert queued_id in celery_app.logger._core.handlers
    finally:
        os.close(read_fd)
        celery_app.logger.remove(queued_id)


def test_execution_process_offers_itself_to_the_oom_killer(monkeypatch, tmp_path) -> None:
    target = tmp_path / "oom_score_adj"
    target.write_text("0")
    monkeypatch.setattr(celery_app, "_OOM_SCORE_ADJ_PATH", str(target))

    celery_app._prefer_as_oom_victim()

    assert target.read_text() == "1000"


def test_failing_oom_score_adjustment_is_only_a_warning(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(celery_app, "_OOM_SCORE_ADJ_PATH", str(tmp_path / "missing" / "file"))

    celery_app._prefer_as_oom_victim()


@pytest.mark.parametrize(("main_process", "adjusted"), [(False, True), (True, False)])
def test_only_the_prefork_execution_process_adjusts_its_oom_score(
    monkeypatch, main_process, adjusted
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(celery_app.sys, "platform", "linux")
    monkeypatch.setattr(celery_app, "_is_prefork_pool", lambda: True)
    monkeypatch.setattr(celery_app, "_is_main_process", lambda: main_process)
    monkeypatch.setattr(celery_app, "_prefer_as_oom_victim", lambda: calls.append("adjust"))
    monkeypatch.setattr(celery_app.engine, "dispose", lambda: None)

    celery_app._init_worker_child()

    assert calls == (["adjust"] if adjusted else [])


def test_memory_sampling_failure_does_not_stop_the_worker(monkeypatch) -> None:
    def _broken_probe():
        raise PermissionError("cgroup not readable")

    monkeypatch.setattr(celery_app, "MemoryProbe", _broken_probe)

    celery_app._start_memory_sampling()
