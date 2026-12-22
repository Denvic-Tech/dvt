from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from enum import Enum
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.gateway.mcp_server import calls
from services.gateway.mcp_server.calls import (
    GATEWAY_TIMEOUT_MESSAGE,
    GatewayToolError,
    InProcessGateway,
    bearer_token_context,
)
from services.gateway.routes.internal.ai_mcp.errors import AIMCPHTTPError
from services.gateway.routes.internal.ai_mcp.schemas import ToolResultSchema


class _Status(Enum):
    SUCCESS = "SUCCESS"


class _FakeSession:
    def __init__(self) -> None:
        self.closed = False

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc_info) -> None:
        self.closed = True


PRINCIPAL = SimpleNamespace(
    user=SimpleNamespace(id="user-1"),
    token=SimpleNamespace(
        id="token-1",
        access_scope=SimpleNamespace(
            to_mapping=lambda: {"projects": {"mode": "all"}}, schema_only=False,
        ),
    ),
)


@pytest.fixture
def gateway(monkeypatch):
    """A fresh caller with fake session factory, authentication and providers."""
    sessions: list[_FakeSession] = []

    def session_factory() -> _FakeSession:
        sessions.append(_FakeSession())
        return sessions[-1]

    redis, orchestrator = object(), object()

    async def redis_provider():
        yield redis

    async def orchestrator_provider():
        yield orchestrator

    monkeypatch.setattr(calls, "AsyncSessionLocal", session_factory)
    monkeypatch.setattr(
        calls.ai_mcp_deps, "read_ai_mcp_settings",
        AsyncMock(return_value=SimpleNamespace(access_mode="full")),
    )
    monkeypatch.setattr(calls, "authenticate_mcp_token", AsyncMock(return_value=PRINCIPAL))
    monkeypatch.setattr(calls, "get_redis_bytes", redis_provider)
    monkeypatch.setattr(calls, "get_orchestrator_client", orchestrator_provider)
    monkeypatch.setattr(calls, "call_mcp_tool", AsyncMock(return_value=ToolResultSchema(result={})))
    caller = InProcessGateway()
    caller.sessions = sessions
    caller.redis, caller.orchestrator = redis, orchestrator
    context_token = bearer_token_context.set("raw-token")
    yield caller
    bearer_token_context.reset(context_token)


async def _tool_error(monkeypatch, gateway, exc: Exception) -> GatewayToolError:
    monkeypatch.setattr(calls, "call_mcp_tool", AsyncMock(side_effect=exc))
    with pytest.raises(GatewayToolError) as raised:
        await gateway.call_tool("get_project", {"project_id": "p"})
    return raised.value


async def test_call_authenticates_in_the_session_it_passes_on_and_returns_json(gateway):
    at = datetime(2026, 12, 7, 9, 30, tzinfo=UTC)
    calls.call_mcp_tool.return_value = ToolResultSchema(
        result={"finished_at": at, "status": _Status.SUCCESS, "terminal": True}
    )

    result = await gateway.call_tool("get_task", {"project_id": "p", "task_id": "t"})

    assert result == {
        "finished_at": "2026-12-07T09:30:00Z", "status": "SUCCESS", "terminal": True,
    }
    (session,) = gateway.sessions
    calls.authenticate_mcp_token.assert_awaited_once_with(session, "raw-token")
    args = calls.call_mcp_tool.await_args.args
    assert args[0] == "get_task"
    assert args[1].arguments == {"project_id": "p", "task_id": "t"}
    assert args[2:] == (session, PRINCIPAL, gateway.redis, gateway.orchestrator)
    assert session.closed


async def test_call_without_bearer_token_is_rejected(gateway):
    context_token = bearer_token_context.set("")
    try:
        with pytest.raises(GatewayToolError) as raised:
            await gateway.call_tool("list_projects", {})
    finally:
        bearer_token_context.reset(context_token)

    assert raised.value.code == "AUTH_INVALID"
    assert gateway.sessions == []


@pytest.mark.parametrize(
    ("status", "code", "details"),
    [
        (404, "DATASET_NOT_FOUND_OR_DENIED", None),
        (404, "LINEAGE_TARGET_NOT_FOUND", None),
        (422, "CONNECTION_FAILED", None),
        (422, "INVALID_RELATION", {"reason": "empty relation"}),
        (409, "SOME_FUTURE_CODE", {"retry": False}),
    ],
)
async def test_structured_4xx_error_is_passed_through(monkeypatch, gateway, status, code, details):
    error = await _tool_error(
        monkeypatch, gateway, AIMCPHTTPError(status, code, "Sanitized message.", details=details)
    )

    expected = {"code": code, "message": "Sanitized message."}
    if details is not None:
        expected["details"] = details
    assert error.to_mapping() == expected


@pytest.mark.parametrize(
    ("status", "code"),
    [(504, "QUERY_TIMEOUT"), (504, "ADVICE_TIMEOUT"), (503, "SCHEDULER_UNAVAILABLE")],
)
async def test_known_5xx_error_is_passed_through(monkeypatch, gateway, status, code):
    error = await _tool_error(monkeypatch, gateway, AIMCPHTTPError(status, code, "Safe message."))

    assert error.to_mapping() == {"code": code, "message": "Safe message."}


async def test_unknown_5xx_error_is_masked(monkeypatch, gateway):
    error = await _tool_error(
        monkeypatch, gateway, AIMCPHTTPError(500, "UNKNOWN_INTERNAL", "private backend details")
    )

    assert error.to_mapping() == {
        "code": "GATEWAY_UNAVAILABLE", "message": "Gateway operation failed.",
    }


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (AIMCPHTTPError(422, "lowercase code", "private input echo"), "INVALID_ARGUMENTS"),
        (AIMCPHTTPError(400, "lowercase code", "private"), "GATEWAY_UNAVAILABLE"),
        (AIMCPHTTPError(404, "X", "private"), "GATEWAY_UNAVAILABLE"),
        (RuntimeError("private database failure"), "GATEWAY_UNAVAILABLE"),
    ],
)
async def test_unstructured_or_unexpected_failure_maps_to_generic_code(
    monkeypatch, gateway, exc, code
):
    error = await _tool_error(monkeypatch, gateway, exc)

    assert error.code == code
    assert error.details is None
    assert "private" not in error.message


async def test_unexpected_failure_is_logged_without_arguments(monkeypatch, gateway):
    log = MagicMock()
    monkeypatch.setattr(calls, "logger", log)
    monkeypatch.setattr(calls, "call_mcp_tool", AsyncMock(side_effect=RuntimeError("boom")))

    with pytest.raises(GatewayToolError):
        await gateway.call_tool("query_database_readonly", {"sql": "SELECT secret_value"})

    logged = repr(log.mock_calls)
    assert "query_database_readonly" in logged
    assert "secret_value" not in logged
    assert "raw-token" not in logged


async def test_failure_outside_the_tool_call_maps_to_generic_code(monkeypatch, gateway):
    async def broken_orchestrator():
        raise RuntimeError("private: orchestrator client unavailable")
        yield

    monkeypatch.setattr(calls, "get_orchestrator_client", broken_orchestrator)

    with pytest.raises(GatewayToolError) as raised:
        await gateway.call_tool("get_project", {"project_id": "p"})

    assert raised.value.to_mapping() == {
        "code": "GATEWAY_UNAVAILABLE", "message": "Gateway operation failed.",
    }
    calls.call_mcp_tool.assert_not_awaited()


async def test_time_limit_reports_timeout_and_the_call_runs_to_its_end(monkeypatch, gateway):
    monkeypatch.setattr(calls, "TOOL_CALL_TIMEOUT_SEC", 0.01)
    release, finished = asyncio.Event(), asyncio.Event()

    async def slow_call(*args, access_mode):
        await release.wait()
        finished.set()
        return ToolResultSchema(result={"saved": True})

    monkeypatch.setattr(calls, "call_mcp_tool", slow_call)

    with pytest.raises(GatewayToolError) as raised:
        await gateway.call_tool("apply_graph_changes", {"project_id": "p"})

    assert raised.value.code == "GATEWAY_TIMEOUT"
    assert raised.value.message == GATEWAY_TIMEOUT_MESSAGE
    assert not finished.is_set()
    release.set()
    await asyncio.wait_for(finished.wait(), 0.1)
    await asyncio.sleep(0)
    assert gateway.sessions[0].closed


async def test_cancelled_caller_leaves_the_call_running(gateway, monkeypatch):
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_call(*args, access_mode):
        started.set()
        await release.wait()
        finished.set()
        return ToolResultSchema(result={})

    monkeypatch.setattr(calls, "call_mcp_tool", slow_call)
    caller = asyncio.create_task(gateway.call_tool("run_project", {"project_id": "p"}))
    await asyncio.wait_for(started.wait(), 0.1)

    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    release.set()

    await asyncio.wait_for(finished.wait(), 0.1)


async def test_close_cancels_a_running_call(gateway, monkeypatch):
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def endless_call(*args, access_mode):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(calls, "call_mcp_tool", endless_call)
    caller = asyncio.create_task(gateway.call_tool("wait_task", {"project_id": "p"}))
    await asyncio.wait_for(started.wait(), 0.1)

    await asyncio.wait_for(gateway.close(), 0.1)

    assert cancelled.is_set()
    assert gateway.sessions[0].closed
    with pytest.raises(asyncio.CancelledError):
        await caller


async def test_verify_returns_the_principal_summary(gateway):
    assert await gateway.verify("raw-token") == {
        "user_id": "user-1",
        "token_id": "token-1",
        "access_scope": {"projects": {"mode": "all"}},
    }
    calls.authenticate_mcp_token.assert_awaited_once_with(gateway.sessions[0], "raw-token")


async def test_verify_passes_token_errors_through(monkeypatch, gateway):
    monkeypatch.setattr(
        calls,
        "authenticate_mcp_token",
        AsyncMock(side_effect=AIMCPHTTPError(401, "TOKEN_EXPIRED", "MCP token is expired.")),
    )

    with pytest.raises(GatewayToolError) as raised:
        await gateway.verify("raw-token")

    assert raised.value.to_mapping() == {
        "code": "TOKEN_EXPIRED", "message": "MCP token is expired.",
    }


async def test_verify_is_limited_in_time(monkeypatch, gateway):
    monkeypatch.setattr(calls, "TOOL_CALL_TIMEOUT_SEC", 0.01)

    async def hanging_authentication(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(calls, "authenticate_mcp_token", hanging_authentication)

    with pytest.raises(GatewayToolError) as raised:
        await gateway.verify("raw-token")

    assert raised.value.code == "GATEWAY_TIMEOUT"
