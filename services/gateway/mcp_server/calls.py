"""In-process calls from the MCP server to the Gateway's MCP tool handlers."""

import asyncio
import contextvars
import json
import re
from collections.abc import Mapping
from contextlib import asynccontextmanager
from typing import Any

from pydantic import BaseModel

from services.gateway.deps import ai_mcp as ai_mcp_deps
from services.gateway.deps.clients import get_orchestrator_client
from services.gateway.deps.redis import get_redis_bytes
from services.gateway.routes.internal.ai_mcp.auth import authenticate_mcp_token
from services.gateway.routes.internal.ai_mcp.errors import AIMCPHTTPError
from services.gateway.routes.internal.ai_mcp.router import call_tool as call_mcp_tool
from services.gateway.routes.internal.ai_mcp.schemas import ToolCallSchema

from src.db.session import AsyncSessionLocal
from src.logger import logger
from src.modules.ai_mcp_access.domain.schema_only import MCPAccessMode

bearer_token_context: contextvars.ContextVar[str] = contextvars.ContextVar("dvt_mcp_token")

# A 4xx error code in this format is passed to the client as the Gateway sent it; the Gateway
# sanitizes code, message and details. For 5xx errors only the codes below are passed on.
ERROR_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")
GATEWAY_TIMEOUT_MESSAGE = (
    "Gateway did not answer in time; the outcome is unknown. Re-read the current state "
    "before retrying a mutation."
)
# The agent stops waiting after this time; the tool call itself runs on to its commit or rollback.
TOOL_CALL_TIMEOUT_SEC = 58.0

KNOWN_ERROR_CODES = frozenset(
    {
        "AUTH_INVALID",
        "TOKEN_EXPIRED",
        "TOKEN_REVOKED",
        "SCOPE_DENIED",
        "INVALID_ARGUMENTS",
        "FOLDER_NOT_FOUND_OR_DENIED",
        "SCHEDULE_NOT_FOUND",
        "SCHEDULER_UNAVAILABLE",
        "PROJECT_NOT_FOUND_OR_DENIED",
        "CONNECTION_NOT_FOUND_OR_DENIED",
        "GRAPH_REVISION_CONFLICT",
        "GRAPH_ETAG_CONFLICT",
        "GRAPH_VALIDATION_FAILED",
        "GRAPH_LAYOUT_FAILED",
        "NODE_NOT_AVAILABLE",
        "UNSAFE_SQL",
        "QUERY_TIMEOUT",
        "RESULT_TOO_LARGE",
        "DDL_OPERATION_FAILED",
        "DDL_UNSUPPORTED",
        "STORAGE_PREVIEW_UNSUPPORTED",
        "TASK_NOT_FOUND_OR_DENIED",
        "ADVICE_TIMEOUT",
        "GATEWAY_UNAVAILABLE",
    }
)


class GatewayToolError(RuntimeError):
    def __init__(self, code: str, message: str, details: Any | None = None) -> None:
        self.code = code
        self.message = message
        self.details = details
        super().__init__(json.dumps(self.to_mapping(), ensure_ascii=False))

    def to_mapping(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details is not None:
            payload["details"] = self.details
        return payload


def _error_from_facade(error: AIMCPHTTPError) -> GatewayToolError:
    detail = error.detail if isinstance(error.detail, Mapping) else None
    code = detail.get("code") if detail is not None else None
    if not isinstance(code, str) or not ERROR_CODE_PATTERN.fullmatch(code):
        if error.status_code == 422:
            return GatewayToolError("INVALID_ARGUMENTS", "Tool arguments are invalid.")
        return GatewayToolError("GATEWAY_UNAVAILABLE", "Gateway operation failed.")
    if error.status_code >= 500 and code not in KNOWN_ERROR_CODES:
        return GatewayToolError("GATEWAY_UNAVAILABLE", "Gateway operation failed.")
    message = detail.get("message")
    return GatewayToolError(
        code,
        message if isinstance(message, str) else "Gateway operation failed.",
        detail.get("details"),
    )


def _gateway_error(operation: str, exc: Exception) -> GatewayToolError:
    if isinstance(exc, AIMCPHTTPError):
        try:
            return _error_from_facade(exc)
        except (TypeError, ValueError):
            pass  # details that cannot be sent as JSON: reported as a generic failure below
    # Only the exception type: tracebacks and messages may carry the arguments or the token.
    logger.error("AI MCP {} failed in the Gateway: {}", operation, type(exc).__name__)
    return GatewayToolError("GATEWAY_UNAVAILABLE", "Gateway operation failed.")


def _jsonable(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude_unset=True)
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


class InProcessGateway:
    """Runs MCP token checks and tool calls in the Gateway process."""

    def __init__(self) -> None:
        # Strong references: a tool call keeps running after its caller stopped waiting.
        self._tasks: set[asyncio.Task[dict[str, Any]]] = set()

    async def verify(self, token: str) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(self._verify(token), TOOL_CALL_TIMEOUT_SEC)
        except TimeoutError as exc:
            raise GatewayToolError("GATEWAY_TIMEOUT", GATEWAY_TIMEOUT_MESSAGE) from exc

    @staticmethod
    async def _verify(token: str) -> dict[str, Any]:
        try:
            async with AsyncSessionLocal() as session:
                principal = await authenticate_mcp_token(session, token)
                return {
                    "user_id": principal.user.id,
                    "token_id": principal.token.id,
                    "access_scope": principal.token.access_scope.to_mapping(),
                }
        except Exception as exc:
            raise _gateway_error("token check", exc) from exc

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        token = bearer_token_context.get(None)
        if not token:
            raise GatewayToolError("AUTH_INVALID", "A valid MCP bearer token is required.")
        task = asyncio.create_task(self._run_tool(token, tool_name, arguments))
        self._tasks.add(task)
        task.add_done_callback(self._forget)
        try:
            # The shield keeps the call running when the wait times out or is cancelled.
            return await asyncio.wait_for(asyncio.shield(task), TOOL_CALL_TIMEOUT_SEC)
        except TimeoutError as exc:
            raise GatewayToolError("GATEWAY_TIMEOUT", GATEWAY_TIMEOUT_MESSAGE) from exc

    def _forget(self, task: asyncio.Task[dict[str, Any]]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            # Retrieve the outcome of a call nobody waits for; the facade already audited it.
            task.exception()

    @staticmethod
    async def _run_tool(token: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            async with AsyncSessionLocal() as session:
                principal = await authenticate_mcp_token(session, token)
                settings = await ai_mcp_deps.read_ai_mcp_settings()
                async with (
                    asynccontextmanager(get_redis_bytes)() as redis,
                    asynccontextmanager(get_orchestrator_client)() as orchestrator,
                ):
                    result = await call_mcp_tool(
                        tool_name,
                        ToolCallSchema(arguments=_jsonable(arguments)),
                        session,
                        principal,
                        redis,
                        orchestrator,
                        access_mode=(
                            MCPAccessMode.STRICT if principal.token.access_scope.schema_only
                            else settings.access_mode
                        ),
                    )
                return result.model_dump(mode="json", by_alias=True)["result"]
        except Exception as exc:
            raise _gateway_error(f"tool {tool_name}", exc) from exc

    async def close(self) -> None:
        """Cancel the tool calls still running and wait for them to end."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


gateway_client = InProcessGateway()
