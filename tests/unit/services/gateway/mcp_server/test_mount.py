import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from services.gateway.deps import ai_mcp as ai_mcp_deps
from services.gateway.mcp_server import mount
from services.gateway.mcp_server.mount import McpEndpoint, McpServerHolder


def _switch(monkeypatch, *, enabled: bool | None) -> None:
    """Replace the runtime settings read; `enabled=None` makes the read fail."""

    async def read():
        if enabled is None:
            raise ConnectionError("database is down")
        return SimpleNamespace(enabled=enabled)

    monkeypatch.setattr(ai_mcp_deps, "read_ai_mcp_settings", read)


class FakeServer:
    """A fake loader: counts loads, records the task that enters and exits `run()`.

    `fail_loads` loads raise, then `fail_runs` entries into `run()` raise, then `crash_runs`
    running session managers end on their own shortly after they started.
    """

    def __init__(self, *, fail_loads: int = 0, fail_runs: int = 0, crash_runs: int = 0) -> None:
        self.fail_loads = fail_loads
        self.fail_runs = fail_runs
        self.crash_runs = crash_runs
        self.loads = 0
        self.runs = 0
        self.requests: list[dict] = []
        self.run_tasks: list[tuple[str, asyncio.Task | None]] = []
        self.closed = 0

    async def app(self, scope, receive, send) -> None:
        self.requests.append(dict(scope.get("headers") or []))
        await JSONResponse({"ok": True})(scope, receive, send)

    @asynccontextmanager
    async def run(self):
        self.runs += 1
        task = asyncio.current_task()
        self.run_tasks.append(("enter", task))
        await asyncio.sleep(0.01)
        if self.runs <= self.fail_runs:
            raise RuntimeError("cannot start")
        crash = self.runs <= self.fail_runs + self.crash_runs
        if crash:
            asyncio.get_running_loop().call_later(0.01, task.cancel)
        try:
            yield
        except asyncio.CancelledError:
            if crash:
                raise RuntimeError("task group crashed") from None
            raise
        finally:
            self.run_tasks.append(("exit", asyncio.current_task()))

    async def close(self) -> None:
        self.closed += 1

    def __call__(self):
        self.loads += 1
        if self.loads <= self.fail_loads:
            raise ImportError("no SDK")
        return self.app, self.run, self.close


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _post(endpoint) -> httpx.Response:
    async with _client(endpoint) as client:
        return await client.post("/mcp", json={})


@pytest.mark.parametrize("enabled", [False, None], ids=["off", "unreadable"])
async def test_switch_answers_before_loading_and_token_check(monkeypatch, enabled) -> None:
    _switch(monkeypatch, enabled=enabled)
    server = FakeServer()
    holder = McpServerHolder(server)

    response = await _post(McpEndpoint(holder))

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AI_MCP_DISABLED"
    assert server.loads == 0
    assert server.requests == []
    await holder.stop()


async def test_enabled_reaches_app_and_concurrent_first_requests_load_once(monkeypatch) -> None:
    _switch(monkeypatch, enabled=True)
    server = FakeServer()
    holder = McpServerHolder(server)
    endpoint = McpEndpoint(holder)

    responses = await asyncio.gather(_post(endpoint), _post(endpoint))

    assert [r.status_code for r in responses] == [200, 200]
    assert server.loads == 1
    assert len(server.requests) == 2
    await holder.stop()


async def test_switched_off_after_loading_keeps_the_server(monkeypatch) -> None:
    server = FakeServer()
    holder = McpServerHolder(server)
    endpoint = McpEndpoint(holder)

    _switch(monkeypatch, enabled=True)
    assert (await _post(endpoint)).status_code == 200
    _switch(monkeypatch, enabled=False)
    off = await _post(endpoint)
    _switch(monkeypatch, enabled=True)
    again = await _post(endpoint)

    assert off.status_code == 503
    assert off.json()["error"]["code"] == "AI_MCP_DISABLED"
    assert again.status_code == 200
    assert server.loads == 1
    await holder.stop()


async def test_load_failure_answers_503_and_a_later_request_loads(monkeypatch) -> None:
    _switch(monkeypatch, enabled=True)
    server = FakeServer(fail_loads=1)
    holder = McpServerHolder(server)
    endpoint = McpEndpoint(holder)

    failed = await _post(endpoint)
    loaded = await _post(endpoint)

    assert failed.status_code == 503
    assert failed.json()["error"]["code"] == "GATEWAY_UNAVAILABLE"
    assert loaded.status_code == 200
    assert server.loads == 2
    await holder.stop()


async def test_failure_entering_run_is_raised_and_not_cached() -> None:
    server = FakeServer(fail_runs=1)
    holder = McpServerHolder(server)

    with pytest.raises(RuntimeError, match="cannot start"):
        await holder.get()
    assert await holder.get() == server.app
    assert server.loads == 2
    await holder.stop()


async def test_run_is_entered_and_exited_in_one_task_and_stop_closes() -> None:
    server = FakeServer()
    holder = McpServerHolder(server)

    await holder.get()
    await holder.stop()
    await holder.stop()

    (enter, enter_task), (exit_, exit_task) = server.run_tasks
    assert (enter, exit_) == ("enter", "exit")
    assert enter_task is exit_task
    assert enter_task is not asyncio.current_task()
    assert server.closed == 1
    with pytest.raises(RuntimeError):
        await holder.get()
    assert server.loads == 1


async def test_stop_without_a_load_is_harmless() -> None:
    server = FakeServer()
    holder = McpServerHolder(server)

    await holder.stop()
    await holder.stop()

    assert (server.loads, server.closed) == (0, 0)


async def test_a_session_manager_that_ends_on_its_own_is_forgotten() -> None:
    server = FakeServer(crash_runs=1)
    holder = McpServerHolder(server)

    await holder.get()
    await asyncio.sleep(0.05)
    await holder.get()

    assert server.loads == 2
    await holder.stop()


async def test_start_if_enabled_loads(monkeypatch) -> None:
    _switch(monkeypatch, enabled=True)
    server = FakeServer()
    monkeypatch.setattr(mount, "mcp_server", McpServerHolder(server))

    await mount.start_mcp_server_if_enabled()

    assert server.loads == 1
    await mount.mcp_server.stop()


@pytest.mark.parametrize(
    ("enabled", "fail_loads", "loads"),
    [(False, 0, 0), (None, 0, 0), (True, 1, 1)],
    ids=["disabled", "unreadable", "load-fails"],
)
async def test_start_if_enabled_never_raises(monkeypatch, enabled, fail_loads, loads) -> None:
    _switch(monkeypatch, enabled=enabled)
    server = FakeServer(fail_loads=fail_loads)
    monkeypatch.setattr(mount, "mcp_server", McpServerHolder(server))

    await mount.start_mcp_server_if_enabled()

    assert server.loads == loads


class _PassThrough(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        return await call_next(request)


@pytest.mark.parametrize("path", ["/mcp", "/api/mcp"])
async def test_route_answers_post_without_redirect(monkeypatch, path) -> None:
    _switch(monkeypatch, enabled=True)
    server = FakeServer()
    monkeypatch.setattr(mount, "mcp_server", McpServerHolder(server))
    app = FastAPI(root_path="/api")
    app.add_middleware(_PassThrough)
    mount.mount_mcp(app)

    async with _client(app) as client:
        response = await client.post(path, json={})

    assert response.status_code == 200
    assert len(server.requests) == 1
    assert "/mcp" not in app.openapi()["paths"]
    await mount.mcp_server.stop()


@pytest.mark.parametrize("path", ["/mcp", "/api/mcp"])
async def test_gateway_app_refuses_when_disabled(monkeypatch, path) -> None:
    _switch(monkeypatch, enabled=False)
    from services.gateway.main import app

    async with _client(app) as client:
        response = await client.post(path, json={})

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AI_MCP_DISABLED"
