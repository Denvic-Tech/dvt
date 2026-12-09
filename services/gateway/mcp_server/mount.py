"""The `/mcp` route of the Gateway: runtime switch, lazy load, start and stop of the MCP server.

The MCP SDK and the server modules are imported only when MCP is first enabled, so a Gateway
with MCP switched off never loads them.
"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager

from fastapi import FastAPI, HTTPException
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from services.gateway.deps import ai_mcp as ai_mcp_deps

from src.logger import logger

# The loaded server: the ASGI app, the session manager's `run` and the async shutdown hook.
LoadedServer = tuple[
    ASGIApp,
    Callable[[], AbstractAsyncContextManager[object]],
    Callable[[], Awaitable[None]],
]


def _load_server() -> LoadedServer:
    # Imported here: the SDK is heavy and is needed only once MCP is enabled.
    from services.gateway.mcp_server import calls, server

    app, session_manager = server.create_http_app()
    return app, session_manager.run, calls.gateway_client.close


class McpServerHolder:
    """Loads the MCP server on first use and runs its session manager until `stop()`.

    The session manager's `run()` holds an anyio task group, so it is entered and exited in one
    background task owned by the holder.
    """

    def __init__(self, loader: Callable[[], LoadedServer] = _load_server) -> None:
        self._loader = loader
        self._lock = asyncio.Lock()
        self._app: ASGIApp | None = None
        self._task: asyncio.Task[None] | None = None
        self._started: asyncio.Future[ASGIApp] | None = None
        self._stop_event: asyncio.Event | None = None
        self._close: Callable[[], Awaitable[None]] | None = None
        self._stopped = False

    async def get(self) -> ASGIApp:
        """The MCP app; loads and starts it on first use. Raises when loading or starting fails."""
        if self._app is not None:
            return self._app
        async with self._lock:
            if self._stopped:
                raise RuntimeError("The MCP server is stopped: the Gateway is shutting down.")
            if self._task is None:
                app, run, close = self._loader()
                self._close = close
                self._started = asyncio.get_running_loop().create_future()
                self._stop_event = asyncio.Event()
                self._task = asyncio.create_task(
                    self._serve(app, run, self._started, self._stop_event)
                )
            # Shielded: a cancelled request must not cancel the start that it was waiting for.
            return await asyncio.shield(self._started)

    async def _serve(
        self,
        app: ASGIApp,
        run: Callable[[], AbstractAsyncContextManager[object]],
        started: asyncio.Future[ASGIApp],
        stop_event: asyncio.Event,
    ) -> None:
        try:
            async with run():
                if self._task is asyncio.current_task():
                    self._app = app
                started.set_result(app)
                await stop_event.wait()
        except Exception as error:
            if not started.done():
                started.set_exception(error)
            else:
                logger.exception("The MCP session manager failed")
        finally:
            if not started.done():
                started.set_exception(RuntimeError("The MCP session manager did not start."))
            # Ended on its own (not by `stop()`): forget the server so the next request loads
            # a fresh one.
            if self._task is asyncio.current_task():
                self._task = None
                self._app = None

    async def stop(self) -> None:
        """Stops the session manager and closes the tool-call client; `get()` fails afterwards."""
        self._stopped = True
        async with self._lock:
            task, self._task, self._app = self._task, None, None
            stop_event, close, self._close = self._stop_event, self._close, None
        if task is not None and stop_event is not None:
            stop_event.set()
            await task
        if close is not None:
            try:
                await close()
            except Exception:
                logger.exception("The MCP tool-call client could not be closed")


mcp_server = McpServerHolder()


def _error_response(code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=503)


class McpEndpoint:
    """ASGI endpoint at `/mcp`: the runtime switch first, then the lazily loaded MCP app."""

    def __init__(self, holder: McpServerHolder) -> None:
        self._holder = holder

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # The switch answers before the server is loaded and before the token check.
        try:
            await ai_mcp_deps.require_ai_mcp_enabled()
        except HTTPException as error:
            await _error_response("AI_MCP_DISABLED", str(error.detail))(scope, receive, send)
            return
        try:
            app = await self._holder.get()
        except Exception:
            logger.exception("MCP server could not be started")
            response = _error_response("GATEWAY_UNAVAILABLE", "MCP server could not be started.")
            await response(scope, receive, send)
            return
        await app(scope, receive, send)


def mount_mcp(app: FastAPI) -> None:
    """Serves MCP at exactly `/mcp` for all methods, outside the OpenAPI document.

    A plain route, not `app.mount`: a `Mount` does not match the bare `/mcp` and would answer
    with a redirect, which MCP clients do not follow.
    """
    app.router.routes.append(
        Route("/mcp", endpoint=McpEndpoint(mcp_server), include_in_schema=False)
    )


async def start_mcp_server_if_enabled() -> None:
    """Loads the MCP server at Gateway start when MCP is enabled; never raises."""
    try:
        settings = await ai_mcp_deps.read_ai_mcp_settings()
    except Exception:
        logger.exception("AI MCP settings cannot be read; the MCP server will load on first use")
        return
    if not settings.enabled:
        return
    try:
        await mcp_server.get()
    except Exception:
        logger.exception("MCP server could not be started; the Gateway starts without it")
        return
    logger.info("MCP server started at /mcp")


__all__ = [
    "McpEndpoint",
    "McpServerHolder",
    "mcp_server",
    "mount_mcp",
    "start_mcp_server_if_enabled",
]
