"""In-process MCP tool call: prepare, invoke, commit or roll back, and audit."""

import hashlib
import time
from typing import Any
from uuid import uuid4

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.clients.orchestrator_client import GrpcOrchestratorClient
from src.logger import logger
from src.modules.ai_mcp_access.domain.schema_only import MCPAccessMode
from src.utils.permissions import has_permission

from ..anonymized import anonymized_result, resolve_storage_paths, storage_listing
from ..auth import MCPPrincipal
from ..errors import AIMCPHTTPError
from ..privacy import check_tool, protected_error, protected_result
from ..schemas import ToolCallSchema, ToolResultSchema
from .arguments import prepare_arguments
from .failures import translate_failure
from .registry import get_tool


def _safe_operation_summary(
    tool_name: str, arguments: dict[str, Any], result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "project_id": arguments.get("project_id"),
        "connection_id": arguments.get("connection_id"),
        "task_id": arguments.get("task_id"),
        "dataset_id": arguments.get("dataset_id"),
        "node_id": arguments.get("node_id"),
        "field_id": arguments.get("field_id"),
        "column": arguments.get("column"),
        "port": arguments.get("port"),
    }
    if tool_name in ("set_dataset_description", "set_node_column_description"):
        # Текст описаний в audit-лог не попадает: только объём изменения.
        fields = arguments.get("fields")
        summary["fields_count"] = len(fields) if isinstance(fields, list) else 0
    if tool_name == "set_dataset_description":
        summary["clear_description"] = bool(arguments.get("clear_description", False))
    for key in ("sql", "patch"):
        value = arguments.get(key)
        if value is not None:
            encoded = repr(value).encode("utf-8")
            summary[f"{key}_sha256"] = hashlib.sha256(encoded).hexdigest()
            summary[f"{key}_bytes"] = len(encoded)
    if tool_name == "apply_graph_changes":
        patch = arguments.get("patch") or {}
        summary["mutation_summary"] = {
            key: len(value) if isinstance(value, list) else 0 for key, value in patch.items()
        }
    if tool_name == "auto_layout_project":
        summary["dry_run"] = arguments.get("dry_run", True)
    if result and tool_name in {
        "install_extension", "update_extension", "install_extension_package",
        "set_extension_enabled", "uninstall_extension",
    }:
        # Audit the resolved identity, never the package bytes or staging handles.
        summary["extension_name"] = result.get("name")
        summary["extension_version"] = result.get("current_version")
        if tool_name == "uninstall_extension":
            summary["drop_extension_data"] = arguments.get("drop_extension_data") is True
        if tool_name == "set_extension_enabled":
            summary["enabled"] = result.get("is_enabled")
    return {key: value for key, value in summary.items() if value is not None}


async def call_tool(
    tool_name: str,
    payload: ToolCallSchema,
    session: AsyncSession,
    principal: MCPPrincipal,
    redis: Redis,
    orchestrator: GrpcOrchestratorClient,
    correlation_id: str | None = None,
    *,
    access_mode: MCPAccessMode = MCPAccessMode.FULL,
) -> ToolResultSchema:
    mode = MCPAccessMode(access_mode)
    schema_only = mode == MCPAccessMode.STRICT
    correlation_id = correlation_id or str(uuid4())
    started = time.monotonic()
    tool = get_tool(tool_name)

    # Rollback expires ORM identities; audit must use values captured before it.
    user_id, token_id = principal.user.id, principal.token.id
    outcome = "success"
    result = None
    try:
        if not has_permission(principal.user, tool.permission):
            raise AIMCPHTTPError(403, "SCOPE_DENIED", "Access to this module is denied.")
        if schema_only:
            check_tool(tool_name)
        arguments = prepare_arguments(
            tool_name,
            tool,
            payload.arguments,
            principal=principal,
            session=session,
            redis=redis,
            orchestrator=orchestrator,
        )
        if schema_only:
            if tool_name == "get_master_form":
                arguments["sample_rows"] = 0
            if tool_name in {
                "search_nodes", "list_master_forms", "validate_graph_changes", "apply_graph_changes",
                "run_project", "get_task", "wait_task",
            }:
                arguments["schema_only"] = True
        elif mode == MCPAccessMode.ANONYMIZED:
            await resolve_storage_paths(tool_name, arguments, redis, token_id)
            if tool_name in {"get_task", "wait_task", "get_task_logs", "cancel_task"}:
                arguments["schema_only"] = True
        result = await tool.handler(**arguments)
        if schema_only:
            result = protected_result(tool_name, result, payload.arguments)
        elif mode == MCPAccessMode.ANONYMIZED:
            if tool_name == "list_storage":
                result = await storage_listing(result, payload.arguments, redis, token_id)
            else:
                result = anonymized_result(tool_name, result, payload.arguments)
        if tool.should_commit(arguments):
            await session.commit()
        return ToolResultSchema(result=result)
    except Exception as exc:
        failure = translate_failure(exc, tool.validation_error_code)
        outcome = failure.outcome
        await session.rollback()
        if failure.log_message is not None:
            logger.error(failure.log_message, tool_name, correlation_id, type(exc).__name__)
        if mode != MCPAccessMode.FULL:
            raise protected_error(failure.response) from None
        if failure.response is exc:
            raise
        raise failure.response from exc
    finally:
        logger.bind(
            correlation_id=correlation_id,
            tool=tool_name,
            user_id=user_id,
            token_id=token_id,
            duration_ms=round((time.monotonic() - started) * 1000, 3),
            outcome=outcome,
            **_safe_operation_summary(tool_name, payload.arguments, result),
        ).info("AI MCP tool call")
