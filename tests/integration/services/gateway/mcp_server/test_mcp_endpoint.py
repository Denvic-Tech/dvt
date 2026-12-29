"""`POST /mcp` on the real Gateway app against PostgreSQL: switch, lazy load, tokens, tool calls.

The in-process tool calls open their own sessions, so everything they need is committed on the
test database and removed again by the fixtures.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.routing import Route

from services.gateway.mcp_server import calls
from services.gateway.mcp_server.mount import McpEndpoint, McpServerHolder

from src.models import LogRecord, OrganizationRecord, UsersTokenRecord
from src.modules.ai_mcp_access import CreateMCPToken, MCPAccessScope, RevokeMCPToken
from src.modules.ai_mcp_access.domain.policies import parse_token_id
from src.modules.ai_mcp_access.domain.types import ResourceScopeMode
from src.modules.ai_mcp_access.domain.value_objects import ResourceScope
from src.modules.ai_mcp_access.infra import SQLAlchemyMCPTokenRepository
from src.modules.app_settings.infra.db_models import AppSettingChangeRecord, AppSettingValueRecord
from src.modules.app_settings.public import helpers as settings_helpers
from src.modules.pipeline_graph.infra.db_models import GraphEdgeRecord, GraphNodeRecord
from src.modules.project.infra.db_models import ProjectRecord
from src.modules.task_execution.domain.types import TaskExecutionStatus, TaskSource
from src.modules.task_execution.infra.db_models import TaskRecord
from src.modules.user.infra.db_models import UserRecord
from src.pipeline.execution_mode import PipelineExecutionMode

import config

pytest.importorskip("mcp")

from mcp_types.version import LATEST_HANDSHAKE_VERSION

from services.gateway.mcp_server import server

pytestmark = [pytest.mark.docker_required, pytest.mark.asyncio(loop_scope="session")]

BASE_URL = "http://localhost:8000"
SWITCH = "ai_mcp.enabled"
ACCESS_MODE = "ai_mcp.access_mode"
MARKER = "mcp-endpoint-integration-test"
INITIALIZE = {
    "protocolVersion": LATEST_HANDSHAKE_VERSION,
    "capabilities": {},
    "clientInfo": {"name": "integration-test", "version": "1"},
}
FULL_SCOPE = MCPAccessScope(
    projects=ResourceScope(ResourceScopeMode.ALL),
    db_connections=ResourceScope(ResourceScopeMode.ALL),
)


@dataclass
class McpGateway:
    client: httpx.AsyncClient
    loads: int = 0


@pytest_asyncio.fixture(loop_scope="session")
async def sessions(monkeypatch: pytest.MonkeyPatch, test_db_async_engine):
    """Committing sessions on the test database, also used by the MCP calls and the switch."""
    factory = async_sessionmaker(test_db_async_engine, expire_on_commit=False)
    monkeypatch.setattr(calls, "AsyncSessionLocal", factory)
    # The real settings read (`read_ai_mcp_settings`) opens its session on this engine.
    monkeypatch.setattr(settings_helpers, "async_engine", test_db_async_engine)
    await settings_helpers.invalidate_settings_cache()
    try:
        yield factory
    finally:
        async with factory.begin() as cleanup:
            await cleanup.execute(
                sa.delete(AppSettingValueRecord).where(
                    AppSettingValueRecord.key.in_([SWITCH, ACCESS_MODE]),
                    AppSettingValueRecord.updated_by == MARKER,
                )
            )
            await cleanup.execute(
                sa.delete(AppSettingChangeRecord).where(
                    AppSettingChangeRecord.key.in_([SWITCH, ACCESS_MODE]),
                    AppSettingChangeRecord.changed_by == MARKER,
                )
            )
        await settings_helpers.invalidate_settings_cache()


@pytest_asyncio.fixture(loop_scope="session")
async def owner(sessions) -> str:
    """A committed admin user in its own organization; everything it owns is deleted after."""
    async with sessions() as session:
        organization = OrganizationRecord(name=f"MCP endpoint {uuid4()}")
        session.add(organization)
        await session.flush()
        user = UserRecord(
            email=f"mcp-endpoint-{uuid4()}@example.com",
            hashed_password="unused",
            auth_provider="email",
            is_verified=True,
            is_active=True,
            role="admin",
            organization_id=organization.id,
        )
        session.add(user)
        await session.commit()
        user_id, organization_id = user.id, organization.id
    try:
        yield user_id
    finally:
        async with sessions.begin() as cleanup:
            for model, condition in (
                (LogRecord, LogRecord.user_id == user_id),
                (TaskRecord, TaskRecord.user_id == user_id),
                (GraphEdgeRecord, GraphEdgeRecord.user_id == user_id),
                (GraphNodeRecord, GraphNodeRecord.user_id == user_id),
                (ProjectRecord, ProjectRecord.user_id == user_id),
                (UsersTokenRecord, UsersTokenRecord.user_id == user_id),
                (UserRecord, UserRecord.id == user_id),
                (OrganizationRecord, OrganizationRecord.id == organization_id),
            ):
                await cleanup.execute(sa.delete(model).where(condition))


@pytest_asyncio.fixture(loop_scope="session")
async def mcp(monkeypatch: pytest.MonkeyPatch, gateway_app, sessions):
    """The Gateway app with a fresh MCP holder behind its `/mcp` route; stopped afterwards."""
    monkeypatch.setattr(config.GATEWAY, "GATEWAY_ORIGINS", [BASE_URL])
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway_app), base_url=BASE_URL)
    gateway = McpGateway(client=client)
    create_http_app = server.create_http_app

    def counting_create_http_app():
        gateway.loads += 1
        return create_http_app()

    monkeypatch.setattr(server, "create_http_app", counting_create_http_app)

    # The real provider opens the process-wide gRPC channel to the Orchestrator on this loop and
    # nothing here closes it; none of the tools called below use the Orchestrator.
    async def no_orchestrator():
        yield object()

    monkeypatch.setattr(calls, "get_orchestrator_client", no_orchestrator)
    holder = McpServerHolder()
    route = next(
        route
        for route in gateway_app.router.routes
        if isinstance(route, Route) and route.path == "/mcp"
    )
    monkeypatch.setattr(route, "app", McpEndpoint(holder))
    try:
        yield gateway
    finally:
        await client.aclose()
        await holder.stop()


async def set_switch(sessions, enabled: bool) -> None:
    async with sessions() as session:
        await settings_helpers.set_setting_value(
            SWITCH, enabled, session=session, changed_by=MARKER
        )
        await session.commit()
    await settings_helpers.invalidate_settings_cache()


async def issue_token(
    sessions, user_id: str, *, expires_at: int | None = None, scope: MCPAccessScope = FULL_SCOPE,
) -> str:
    async with sessions() as session:
        repository = SQLAlchemyMCPTokenRepository(session)
        created = await CreateMCPToken(repository).execute(
            user_id=user_id, name="integration", access_scope=scope, expires_at=expires_at
        )
        await session.commit()
    return created.raw_token


async def rpc(
    client: httpx.AsyncClient, method: str, params: dict, *, token: str | None = None
) -> httpx.Response:
    headers = {"Accept": "application/json, text/event-stream"}
    if method != "initialize":
        headers["MCP-Protocol-Version"] = LATEST_HANDSHAKE_VERSION
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return await client.post("/mcp", json=body, headers=headers)


async def call_tool(
    client: httpx.AsyncClient, token: str, name: str, arguments: dict
) -> tuple[bool, dict]:
    response = await rpc(client, "tools/call", {"name": name, "arguments": arguments}, token=token)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    return result.get("isError", False), json.loads(result["content"][0]["text"])


def error_code(response: httpx.Response) -> str:
    return response.json()["error"]["code"]


async def test_switched_off_answers_503_without_a_token_and_without_loading(mcp, sessions):
    await set_switch(sessions, False)

    response = await rpc(mcp.client, "initialize", INITIALIZE)

    assert response.status_code == 503  # not a redirect, and no token was asked for
    assert error_code(response) == "AI_MCP_DISABLED"
    assert mcp.loads == 0


async def test_first_request_after_enabling_loads_the_server_and_later_ones_reuse_it(
    mcp, sessions, owner
):
    token = await issue_token(sessions, owner)
    await set_switch(sessions, False)
    assert (await rpc(mcp.client, "initialize", INITIALIZE, token=token)).status_code == 503
    assert mcp.loads == 0

    await set_switch(sessions, True)
    first = await rpc(mcp.client, "initialize", INITIALIZE, token=token)
    assert first.status_code == 200, first.text
    assert mcp.loads == 1
    for method, params in (("initialize", INITIALIZE), ("tools/list", {})):
        assert (await rpc(mcp.client, method, params, token=token)).status_code == 200
    assert mcp.loads == 1

    await set_switch(sessions, False)
    switched_off = await rpc(mcp.client, "tools/list", {}, token=token)
    assert switched_off.status_code == 503
    assert error_code(switched_off) == "AI_MCP_DISABLED"


async def test_tokens_are_checked_against_the_database(mcp, sessions, owner):
    await set_switch(sessions, True)
    token = await issue_token(sessions, owner)
    expired = await issue_token(sessions, owner, expires_at=int(time.time()) - 60)
    wrong_secret = f"{token.rsplit('.', 1)[0]}.{'x' * 43}"

    for bearer, code in (
        (None, "AUTH_INVALID"),
        ("not-a-token", "AUTH_INVALID"),
        (wrong_secret, "AUTH_INVALID"),
        (expired, "TOKEN_EXPIRED"),
    ):
        response = await rpc(mcp.client, "initialize", INITIALIZE, token=bearer)
        assert (response.status_code, error_code(response)) == (401, code)

    initialized = await rpc(mcp.client, "initialize", INITIALIZE, token=token)
    assert initialized.status_code == 200, initialized.text
    assert initialized.json()["result"]["protocolVersion"] == LATEST_HANDSHAKE_VERSION
    listed = await rpc(mcp.client, "tools/list", {}, token=token)
    assert listed.status_code == 200, listed.text
    tools = listed.json()["result"]["tools"]
    assert isinstance(tools, list)
    assert tools

    async with sessions.begin() as session:
        repository = SQLAlchemyMCPTokenRepository(session)
        await RevokeMCPToken(repository).execute(token_id=parse_token_id(token), user_id=owner)

    for method, params in (("tools/list", {}), ("initialize", INITIALIZE)):
        denied = await rpc(mcp.client, method, params, token=token)
        assert (denied.status_code, error_code(denied)) == (401, "TOKEN_REVOKED")


async def test_create_project_is_committed(mcp, sessions, owner):
    await set_switch(sessions, True)
    token = await issue_token(sessions, owner)

    is_error, project = await call_tool(
        mcp.client, token, "create_project", {"name": "  MCP endpoint project  "}
    )

    assert not is_error, project
    async with sessions() as session:
        record = await session.get(ProjectRecord, project["id"])
    assert record is not None
    assert (record.name, record.user_id) == ("MCP endpoint project", owner)


async def test_masked_logs_paginate_and_strict_token_stays_strict(mcp, sessions, owner):
    await set_switch(sessions, True)
    token = await issue_token(sessions, owner)
    strict = await issue_token(sessions, owner, scope=replace(FULL_SCOPE, schema_only=True))
    _, project = await call_tool(mcp.client, token, "create_project", {"name": "Logs"})
    assert project["access_mode"] == "anonymized"
    args = {"project_id": project["id"], "task_id": str(uuid4()), "level": "ERROR", "limit": 1}
    async with sessions.begin() as session:
        user = await session.get(UserRecord, owner)
        session.add(TaskRecord(
            task_id=args["task_id"], project_id=project["id"], user_id=owner,
            organization_id=user.organization_id, mode=PipelineExecutionMode.FULL,
            source=TaskSource.MCP, status=TaskExecutionStatus.ERROR, message="private",
            termination_detail={
                "mechanism": "node_error", "node_id": "n1", "node_type": "ExecutePython",
                "error_code": "INVALID_VALUE",
            },
        ))
        await session.flush()
        for level in ("ERROR", "INFO", "ERROR"):
            session.add(LogRecord(
                task_id=args["task_id"], user_id=owner, message="private", level=level,
                service_name="private", module="processor", function="_process_node",
                exception_traceback="private",
            ))
    error, page = await call_tool(mcp.client, token, "get_task_logs", args)
    assert not error and "private" not in json.dumps(page)
    assert page["task"]["diagnostic"]["node_type"] == "ExecutePython"
    assert page["items"][0]["event"] == "NODE_EXECUTION" and page["next_cursor"]
    error, last = await call_tool(
        mcp.client, token, "get_task_logs", {**args, "cursor": page["next_cursor"]},
    )
    assert not error and len(last["items"]) == 1 and last["next_cursor"] is None
    error, denied = await call_tool(mcp.client, strict, "get_task_logs", args)
    assert error and denied["error"]["code"] == "SCHEMA_ONLY"


async def test_schema_only_protects_existing_tokens_and_survives_relaxing_policy(mcp, sessions, owner):
    await set_switch(sessions, True)
    async with sessions.begin() as session:
        await settings_helpers.set_setting_value(ACCESS_MODE, "strict", session=session, changed_by=MARKER)
    await settings_helpers.invalidate_settings_cache()
    token = await issue_token(sessions, owner)
    restricted = await issue_token(sessions, owner, scope=replace(FULL_SCOPE, schema_only=True))
    _, project = await call_tool(mcp.client, token, "create_project", {"name": "Design"})
    assert project["schema_only"] is True
    args = {"project_id": project["id"]}
    _, graph = await call_tool(mcp.client, token, "get_project_graph", args)
    error, saved = await call_tool(mcp.client, token, "apply_graph_changes", {
        **args,
        "expected_graph_revision": graph["graph_revision"],
        "expected_graph_etag": graph["graph_etag"],
        "patch": {"add_nodes": [
            {"ref": "source", "node_type": "JsonToDataFrame", "comment": "private-comment",
             "inputs": {"json": {"kind": "constant", "value": [{"n": "private-row"}]}}},
            {"ref": "sink", "node_type": "DataFrameToJson"},
        ], "add_connections": [{
            "source": {"ref": "source"}, "source_output": "output",
            "target": {"ref": "sink"}, "target_input": "df",
        }]},
    })
    assert not error, saved
    assert "private-" not in json.dumps(saved)
    async with sessions() as session:
        assert await session.scalar(
            sa.select(sa.func.count()).select_from(TaskRecord).where(TaskRecord.user_id == owner)
        ) == 0
    for name, params in [
        ("run_project", {**args, "runtime_variables": {"x": {"type": "STRING", "value": "a"}}}),
        ("get_task_logs", {**args, "task_id": "unavailable"}),
        ("query_database_readonly", {"connection_id": "unavailable", "sql": "SELECT 1"}),
    ]:
        error, failure = await call_tool(mcp.client, token, name, params)
        assert error and failure["error"]["code"] == "SCHEMA_ONLY"
    async with sessions.begin() as session:
        await settings_helpers.set_setting_value(ACCESS_MODE, "full", session=session, changed_by=MARKER)
    await settings_helpers.invalidate_settings_cache()
    _, full = await call_tool(mcp.client, token, "get_project_graph", args)
    assert "private-row" in json.dumps(full) and "private-comment" in json.dumps(full)
    _, limited = await call_tool(mcp.client, restricted, "get_project_graph", args)
    assert limited["graph_etag"] == full["graph_etag"]
    assert len(limited["nodes"]) == 2 and len(limited["connections"]) == 1
    assert "private-" not in json.dumps(limited)

    task_id = str(uuid4())
    node_id = saved["node_ids_by_ref"]["source"]
    async with sessions.begin() as session:
        user = await session.get(UserRecord, owner)
        session.add(TaskRecord(
            task_id=task_id, project_id=project["id"], user_id=owner,
            organization_id=user.organization_id, mode=PipelineExecutionMode.FULL,
            source=TaskSource.MCP, status=TaskExecutionStatus.ERROR,
            message="invalid private-row",
            termination_detail={
                "mechanism": "node_error", "node_id": node_id, "node_type": "JsonToDataFrame",
                "error_code": "INVALID_VALUE", "scope": "private-trace",
            },
        ))
    for tool in ("wait_task", "get_task"):
        error, state = await call_tool(mcp.client, restricted, tool, {**args, "task_id": task_id})
        assert not error and state["terminal"] and state["status"] == "ERROR"
        assert state["diagnostic"]["code"] == "INVALID_VALUE"
        assert state["diagnostic"]["node_id"] == node_id
        assert "private-" not in json.dumps(state)


async def test_failed_graph_change_is_rolled_back_and_reports_its_code(mcp, sessions, owner):
    await set_switch(sessions, True)
    token = await issue_token(sessions, owner)
    _, project = await call_tool(mcp.client, token, "create_project", {"name": "Rollback"})
    is_error, graph = await call_tool(
        mcp.client, token, "get_project_graph", {"project_id": project["id"]}
    )
    assert not is_error, graph
    patch = {
        "add_nodes": [
            {
                "ref": "source",
                "node_type": "JsonToDataFrame",
                "inputs": {"json": {"kind": "constant", "value": [{"n": 1}]}},
            },
            {"ref": "sink", "node_type": "DataFrameToJson"},
        ],
        "add_connections": [
            {
                "source": {"ref": "source"},
                "source_output": "absent",
                "target": {"ref": "sink"},
                "target_input": "df",
            }
        ],
    }

    is_error, failure = await call_tool(
        mcp.client,
        token,
        "apply_graph_changes",
        {
            "project_id": project["id"],
            "expected_graph_revision": graph["graph_revision"],
            "expected_graph_etag": graph["graph_etag"],
            "patch": patch,
        },
    )

    assert is_error
    assert failure["error"]["code"] == "GRAPH_VALIDATION_FAILED"
    assert "UNKNOWN_SOURCE_OUTPUT" in {
        item["code"] for item in failure["error"]["details"]["errors"]
    }
    async with sessions() as session:
        record = await session.get(ProjectRecord, project["id"])
        nodes = await session.scalar(
            sa.select(sa.func.count())
            .select_from(GraphNodeRecord)
            .where(GraphNodeRecord.project_id == project["id"])
        )
    assert (record.graph_revision, nodes) == (graph["graph_revision"], 0)


async def test_list_projects_returns_json_with_iso_timestamps(mcp, sessions, owner):
    await set_switch(sessions, True)
    token = await issue_token(sessions, owner)
    name = f"Listed {uuid4().hex[:8]}"
    _, created = await call_tool(mcp.client, token, "create_project", {"name": name})

    is_error, listed = await call_tool(mcp.client, token, "list_projects", {"search": name})

    assert not is_error, listed
    [item] = listed["items"]
    assert (item["id"], item["name"], item["graph_revision"]) == (created["id"], name, 0)
    async with sessions() as session:
        record = await session.get(ProjectRecord, created["id"])
    assert record.updated_at_utc is not None
    assert datetime.fromisoformat(item["updated_at"]) == record.updated_at_utc
