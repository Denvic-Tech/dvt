from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa

from services.gateway.routes.impl import task as task_impl

from src.clients.orchestrator_client import GrpcOrchestratorClient
from src.crud import graph as graph_crud
from src.infra.task import ExecutionGraph
from src.models import ClockBatchRecord, LogRecord
from src.modules.task_execution.domain.types import (
    TERMINAL_STATUSES,
    TaskExecutionStatus,
    TaskSource,
    TerminationMechanism,
)
from src.modules.task_execution.infra.http_termination_detail import (
    TaskTerminationDetailSchema,
)
from src.modules.task_execution.infra.queries import get_accessible_task
from src.pipeline.execution_mode import PipelineExecutionMode
from src.schemas.http.event_time import event_time
from src.schemas.http.project_variable import ProjectVariableBase
from src.utils.access_control import get_access_scope

from .access import get_accessible_connection, get_accessible_project
from .auth import MCPPrincipal
from .context import _available_definitions
from .errors import AIMCPHTTPError, denied
from .graph import analyze_graph_connection_dependencies
from .privacy import check_node, check_source_link
from .redaction import redact_log_message


def _task_payload(task, *, schema_only: bool = False) -> dict[str, Any]:
    if schema_only:
        payload = {
            "task_id": task.task_id,
            "project_id": task.project_id,
            "status": task.status.value,
            "terminal": task.status in TERMINAL_STATUSES,
            "termination_reason": task.termination_reason,
            "queued_at": task.queued_at.isoformat(),
            "started_at": task.started_at.isoformat() if task.started_at else None,
            "finished_at": task.finished_at.isoformat() if task.finished_at else None,
            "memory_peak_bytes": task.memory_peak_bytes,
        }
        detail = task.termination_detail
        if detail and detail.mechanism == TerminationMechanism.NODE_ERROR:
            payload.update(
                node_id=detail.node_id, node_type=detail.node_type, error_code=detail.error_code
            )
        return payload
    return {
        "task_id": task.task_id,
        "project_id": task.project_id,
        "status": task.status.value,
        "source": task.source.value,
        "mode": task.mode.value,
        "force_exec": task.force_exec,
        "queued_at": task.queued_at.isoformat(),
        "started_at": task.started_at.isoformat() if task.started_at else None,
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
        "updated_at": task.updated_at.isoformat(),
        "message": redact_log_message(task.message),
        "termination_reason": (
            task.termination_reason.value
            if hasattr(task.termination_reason, "value")
            else task.termination_reason
        ),
        "termination_detail": (
            TaskTerminationDetailSchema.model_validate(task.termination_detail).model_dump(
                mode="json"
            )
            if task.termination_detail is not None
            else None
        ),
        "memory_peak_bytes": task.memory_peak_bytes,
        "terminal": task.status in TERMINAL_STATUSES,
    }


async def _get_task(*, session, principal: MCPPrincipal, project_id: str, task_id: str):
    await get_accessible_project(session, principal, project_id)
    access_scope = get_access_scope(principal.user)
    task = await get_accessible_task(
        session,
        task_id=task_id,
        project_id=project_id,
        organization_id=access_scope.organization_id,
        owner_user_id=access_scope.owner_user_id,
    )
    if task is None:
        raise denied("task")
    return task


async def _check_execution_connections(
    *,
    session,
    principal: MCPPrincipal,
    project_id: str,
    target_node_ids: list[str] | None,
    schema_only: bool = False,
) -> ExecutionGraph:
    scope = get_access_scope(principal.user)
    nodes, edges, _ = await graph_crud.get_graph_by(
        session=session,
        organization_id=scope.organization_id,
        owner_user_id=scope.owner_user_id,
        project_id=project_id,
        target_nodes=target_node_ids,
    )
    if schema_only:
        definitions = await _available_definitions(session, "en")
        for node in nodes:
            check_node(node.name, node.input_values or {}, definitions)
        node_types = {node.ui_id: node.name for node in nodes}
        for edge in edges:
            port = (edge.target_handle or "").replace("input-", "")
            check_source_link(node_types[edge.target], port)
    if target_node_ids:
        actual_ids = {node.ui_id for node in nodes}
        missing = sorted(set(target_node_ids) - actual_ids)
        if missing:
            raise AIMCPHTTPError(
                422,
                "GRAPH_VALIDATION_FAILED",
                "One or more target nodes do not exist.",
                details={"target_node_ids": missing},
            )
    connection_ids, unresolved = analyze_graph_connection_dependencies(
        nodes,
        project_id=project_id,
    )
    if unresolved:
        raise AIMCPHTTPError(
            403,
            "SCOPE_DENIED",
            "Execution contains dynamic or unresolved connection dependencies.",
            details={"inputs": unresolved},
        )
    for connection_id in sorted(connection_ids):
        await get_accessible_connection(principal, connection_id)
    return nodes, edges


async def run_project(
    *,
    session,
    principal: MCPPrincipal,
    project_id: str,
    target_node_ids: list[str] | None = None,
    runtime_variables: dict[str, Any] | None = None,
    force_exec: bool = False,
    schema_only: bool = False,
) -> dict[str, Any]:
    if schema_only and runtime_variables:
        raise AIMCPHTTPError(403, "SCHEMA_ONLY", "Runtime overrides are disabled.")
    project = await get_accessible_project(session, principal, project_id)
    target_node_ids = list(dict.fromkeys(target_node_ids or [])) or None
    checked_graph = await _check_execution_connections(
        session=session,
        principal=principal,
        project_id=project_id,
        target_node_ids=target_node_ids,
        schema_only=schema_only,
    )
    try:
        variables = (
            {
                key: ProjectVariableBase.model_validate(value)
                for key, value in runtime_variables.items()
            }
            if runtime_variables is not None
            else None
        )
    except (TypeError, ValueError) as exc:
        raise AIMCPHTTPError(
            422,
            "GRAPH_VALIDATION_FAILED",
            "Runtime variables are invalid.",
        ) from exc

    response = await task_impl.create_task_route_impl(
        session=session,
        project=project,
        user=principal.user,
        target_nodes=target_node_ids,
        mode=PipelineExecutionMode.FULL,
        force_exec=force_exec,
        source=TaskSource.MCP,
        variables=variables,
        checked_graph=checked_graph,
    )
    return {"task_id": response.task_id, "status": TaskExecutionStatus.QUEUED.value}


async def get_task(
    *, session, principal: MCPPrincipal, project_id: str, task_id: str, schema_only: bool = False
) -> dict[str, Any]:
    return _task_payload(
        await _get_task(
            session=session,
            principal=principal,
            project_id=project_id,
            task_id=task_id,
        ),
        schema_only=schema_only,
    )


async def wait_task(
    *,
    session,
    principal: MCPPrincipal,
    project_id: str,
    task_id: str,
    timeout_sec: float = 20,
    schema_only: bool = False,
) -> dict[str, Any]:
    timeout_sec = max(0.0, min(float(timeout_sec), 50.0))
    deadline = asyncio.get_running_loop().time() + timeout_sec
    while True:
        task = await _get_task(
            session=session,
            principal=principal,
            project_id=project_id,
            task_id=task_id,
        )
        if task.status in TERMINAL_STATUSES or asyncio.get_running_loop().time() >= deadline:
            return _task_payload(task, schema_only=schema_only)
        await asyncio.sleep(min(0.5, max(0.0, deadline - asyncio.get_running_loop().time())))


def _encode_log_cursor(
    created_at: datetime | None, log_id: str, generation: int | None = None
) -> str:
    payload = {"created_at": created_at.isoformat() if created_at else None, "id": log_id}
    if generation is not None:
        # v2 placed unknowns in ID order. v3 carries the unmodified raw
        # reading and keeps that group in the historical (reading, ID) order.
        version = 3 if created_at is not None and created_at.utcoffset() is None else 2
        payload.update(version=version, generation=generation)
    encoded = json.dumps(payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(encoded).decode().rstrip("=")


def _decode_log_cursor(cursor: str | None) -> tuple[datetime | None, str, int | None] | None:
    if not cursor:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()))
        version = payload.get("version", 1)
        value = payload["created_at"]
        if version == 1:
            return datetime.fromisoformat(value), str(payload["id"]), None
        if version not in (2, 3) or type(payload["generation"]) is not int:
            raise ValueError("Unknown cursor")
        instant = datetime.fromisoformat(value) if value is not None else None
        if version == 3 and (instant is None or instant.utcoffset() is not None):
            raise ValueError("Expected a raw reading")
        if version == 2 and instant is not None and instant.utcoffset() is None:
            raise ValueError("Missing offset")
        return instant, str(payload["id"]), payload["generation"]
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise AIMCPHTTPError(422, "GRAPH_VALIDATION_FAILED", "Invalid log cursor.") from exc


async def _clock_generation(session) -> int:
    # The per-batch resolved count commits with the corresponding historical clock edits.
    return int(await session.scalar(
        sa.select(sa.func.sum(ClockBatchRecord.counts["resolved"].as_integer()))
        .where(ClockBatchRecord.scope["table"].as_string() == "logs")
    ) or 0)


def _restart_cursor() -> AIMCPHTTPError:
    return AIMCPHTTPError(
        409, "LOG_CURSOR_EXPIRED", "Historical log times changed. Restart without a cursor."
    )


async def get_task_logs(
    *,
    session,
    principal: MCPPrincipal,
    project_id: str,
    task_id: str,
    cursor: str | None = None,
    limit: int = 100,
    level: str | None = None,
    schema_only: bool = False,
) -> dict[str, Any]:
    task = await _get_task(
        session=session,
        principal=principal,
        project_id=project_id,
        task_id=task_id,
    )
    limit = max(1, min(int(limit), 500))
    filters = [LogRecord.task_id == task_id]
    if level:
        filters.append(LogRecord.level == level.upper())
    decoded = _decode_log_cursor(cursor)
    legacy = decoded is not None and decoded[2] is None
    generation = None if legacy else await _clock_generation(session)
    clock = LogRecord.created_at if legacy else LogRecord.created_at_utc
    # For known instants the ID is the sole tie breaker, even if raw offsets differ.
    raw_order = sa.case((clock.is_(None), LogRecord.created_at))
    order = [clock.asc().nulls_last()]
    if not legacy:
        order.append(raw_order.asc())
    if decoded is not None:
        created_at, log_id, saved_generation = decoded
        if saved_generation != generation:
            raise _restart_cursor()
        if created_at is None:
            # Finish a v2 traversal which already entered the ID-only group.
            order = []
            filters.extend((clock.is_(None), LogRecord.id > log_id))
        elif not legacy and created_at.utcoffset() is None:
            filters.extend((
                clock.is_(None),
                sa.tuple_(LogRecord.created_at, LogRecord.id) > (created_at, log_id),
            ))
        else:
            greater = sa.or_(
                clock > created_at,
                sa.and_(clock == created_at, LogRecord.id > log_id),
            )
            filters.append(greater if legacy else sa.or_(greater, clock.is_(None)))
    if schema_only:
        # Do not even load log messages or tracebacks for a masked response.
        statement = sa.select(
            LogRecord.id, LogRecord.created_at, LogRecord.created_at_utc,
            LogRecord.level, LogRecord.module, LogRecord.function,
        )
    else:
        statement = sa.select(LogRecord)
    result = await session.execute(
        statement.where(*filters)
        .order_by(*order, LogRecord.id.asc())
        .limit(limit + 1)
    )
    rows = result.all() if schema_only else result.scalars().all()
    if not legacy and await _clock_generation(session) != generation:
        raise _restart_cursor()
    page = rows[:limit]
    next_cursor = None
    if len(rows) > limit:
        last = page[-1]
        timestamp = last.created_at if legacy else last.created_at_utc
        if not legacy and timestamp is not None and timestamp.utcoffset() is None:
            timestamp = timestamp.replace(tzinfo=UTC)  # SQLite UTC shadow
        if timestamp is None and order:
            timestamp = last.created_at
        next_cursor = _encode_log_cursor(timestamp, last.id, generation)
    if schema_only:
        return {
            "task": _task_payload(task, schema_only=True),
            "items": [
                {
                    "created_at": event_time(row, "created_at").isoformat(),
                    "level": row.level,
                    "module": row.module,
                    "function": row.function,
                }
                for row in page
            ],
            "next_cursor": next_cursor,
        }
    return {
        "items": [
            {
                "id": item.id,
                "created_at": event_time(item, "created_at").isoformat(),
                **({"unresolved_times": {"created_at": {
                    "raw": item.created_at.isoformat(), "status": "unknown", "instant": None,
                }}} if item.created_at_utc is None else {}),
                "level": item.level,
                "service_name": item.service_name,
                "message": redact_log_message(item.message),
                "module": item.module,
                "function": item.function,
                "line": item.line,
            }
            for item in page
        ],
        "next_cursor": next_cursor,
    }


async def cancel_task(
    *,
    session,
    principal: MCPPrincipal,
    orchestrator: GrpcOrchestratorClient,
    project_id: str,
    task_id: str,
    schema_only: bool = False,
) -> dict[str, Any]:
    task = await _get_task(
        session=session,
        principal=principal,
        project_id=project_id,
        task_id=task_id,
    )
    if task.status in TERMINAL_STATUSES:
        return _task_payload(task, schema_only=schema_only)
    await orchestrator.cancel_task(task_id=task.task_id)
    return {"task_id": task.task_id, "status": "CANCEL_REQUESTED"}
