from __future__ import annotations

import json
from importlib.metadata import version
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

pytest.importorskip("mcp")
# MCP 2.x does not expose __version__; use distribution metadata instead.
if int(version("mcp").split(".", 1)[0]) < 2:
    pytest.skip("MCP server tests require MCP 2.x", allow_module_level=True)

from mcp import Client
from prometheus_client import REGISTRY

from services.gateway.mcp_server import calls
from services.gateway.mcp_server.calls import GatewayToolError, _jsonable, bearer_token_context
from services.gateway.mcp_server.server import (
    INSTRUCTIONS,
    create_http_app,
    gateway_client,
    mcp,
    slim_input_schema,
    transport_allowlists,
)
from services.gateway.routes.internal.ai_mcp.errors import AIMCPHTTPError
from services.gateway.routes.internal.ai_mcp.router.registry import TOOLS

import config

# Public compatibility baseline. New tools may ship before joining this set.
REQUIRED_TOOLS = {
    "create_project",
    "list_project_schedules",
    "get_project_schedule",
    "preview_project_schedule",
    "set_project_schedule",
    "update_project_schedule",
    "set_project_schedule_enabled",
    "list_projects",
    "get_project",
    "get_project_graph",
    "search_nodes",
    "get_node_definition",
    "list_skills",
    "get_skill",
    "validate_graph_changes",
    "apply_graph_changes",
    "auto_layout_project",
    "list_connections",
    "get_connection",
    "list_master_forms",
    "get_master_form",
    "browse_database",
    "get_database_table",
    "query_database_readonly",
    "suggest_read_partitioning",
    "create_database",
    "create_schema",
    "create_table",
    "resolve_write_columns",
    "apply_table_column_actions",
    "list_storage",
    "preview_storage_file",
    "search_datasets",
    "get_dataset",
    "get_dataset_usage",
    "set_dataset_description",
    "refresh_dataset",
    "confirm_field_rename",
    "get_node_fields",
    "explain_field",
    "get_field_dependents",
    "set_node_column_description",
    "get_project_columns",
    "run_project",
    "get_task",
    "wait_task",
    "get_task_logs",
    "cancel_task",
}


@pytest.mark.asyncio
async def test_mcp_preserves_required_tools() -> None:
    exposed = {tool.name for tool in await mcp.list_tools()}
    assert exposed >= REQUIRED_TOOLS


def test_mcp_tool_annotations() -> None:
    tools = mcp._tool_manager.list_tools()
    by_name = {tool.name: tool for tool in tools}
    assert by_name["list_projects"].annotations.read_only_hint is True
    assert by_name["apply_graph_changes"].annotations.destructive_hint is True
    assert by_name["run_project"].annotations.read_only_hint is False
    assert by_name["create_table"].annotations.idempotent_hint is True
    assert by_name["resolve_write_columns"].annotations.read_only_hint is True
    assert by_name["apply_table_column_actions"].annotations.destructive_hint is True
    assert by_name["apply_table_column_actions"].annotations.idempotent_hint is False
    assert by_name["create_project"].annotations.idempotent_hint is False
    assert by_name["create_project"].annotations.destructive_hint is False
    for name in ("list_project_schedules", "get_project_schedule"):
        assert by_name[name].annotations.read_only_hint is True
    for name in (
        "set_project_schedule", "update_project_schedule", "set_project_schedule_enabled",
    ):
        assert by_name[name].annotations.read_only_hint is False
        assert by_name[name].annotations.open_world_hint is True
        assert by_name[name].annotations.idempotent_hint is True
    layout = by_name["auto_layout_project"].annotations
    assert (layout.destructive_hint, layout.idempotent_hint) == (False, True)
    assert by_name["get_dataset"].annotations.open_world_hint is True
    for name in ("list_skills", "get_skill"):
        assert by_name[name].annotations.read_only_hint is True
    for node_name in (
        "ReadTableFromDBV3", "ReadQueryFromDBV3", "WriteDataFrameToDBV4",
        "GetExistDBConnection", "ExecutePython", "DataFrameExecCode", "ExecuteSQL",
    ):
        assert node_name not in mcp.instructions


def test_instructions_fit_the_client_limit() -> None:
    # Claude Code truncates server instructions after 4096 characters.
    assert mcp.instructions == INSTRUCTIONS
    assert len(INSTRUCTIONS) <= 4096


@pytest.mark.asyncio
async def test_mcp_protocol_lists_each_backend_tool_once() -> None:
    async with Client(mcp) as client:
        result = await client.list_tools()
    by_name = {tool.name: tool for tool in result.tools}
    assert set(by_name) == set(TOOLS)
    assert len(by_name) == len(result.tools)
    assert "mode" not in by_name["set_project_schedule"].input_schema["properties"]
    patch_schema = by_name["update_project_schedule"].input_schema
    assert "mode" not in patch_schema["$defs"]["SchedulePatch"]["properties"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("locale", "documentation"),
    [("en", "# DataFrame Join"), ("ru", "# Объединение DataFrame"), ("ru", None)],
)
async def test_mcp_protocol_forwards_definition_locale_and_documentation(
    monkeypatch, locale, documentation,
) -> None:
    payload = {
        "name": "DataFrameJoin", "documentation": documentation,
        "input_definitions": {
            "left_on": {
                "description": "Left key columns.",
                "agent_description": "Inspect key cardinality before joining.",
            },
        },
    }
    call = AsyncMock(return_value=payload)
    monkeypatch.setattr(gateway_client, "call_tool", call)

    async with Client(mcp) as client:
        result = await client.call_tool(
            "get_node_definition", {"node_name": "DataFrameJoin", "locale": locale},
        )

    call.assert_awaited_once_with(
        "get_node_definition", {"node_name": "DataFrameJoin", "locale": locale},
    )
    assert not result.is_error
    assert json.loads(result.content[0].text) == payload


@pytest.mark.asyncio
async def test_get_skill_returns_the_raw_markdown_as_text(monkeypatch) -> None:
    markdown = '---\nname: dvt-mcp-projects\n---\n# Title\n\n"Quoted" — ü\n'
    call = AsyncMock(return_value={
        "skill_id": "dvt-mcp-projects", "document": "SKILL.md", "version": "1.0.0",
        "content": markdown,
    })
    monkeypatch.setattr(gateway_client, "call_tool", call)

    async with Client(mcp) as client:
        result = await client.call_tool("get_skill", {"skill_id": "dvt-mcp-projects"})

    call.assert_awaited_once_with(
        "get_skill", {"skill_id": "dvt-mcp-projects", "document": "SKILL.md"},
    )
    assert not result.is_error
    assert result.structured_content is None
    assert len(result.content) == 1
    assert result.content[0].text == markdown


@pytest.mark.asyncio
async def test_get_skill_failure_keeps_the_standard_error(monkeypatch) -> None:
    error = GatewayToolError(
        "SKILL_DOCUMENT_NOT_FOUND",
        "Document was not found in this skill.",
        {"available_documents": ["SKILL.md"]},
    )
    monkeypatch.setattr(gateway_client, "call_tool", AsyncMock(side_effect=error))

    async with Client(mcp) as client:
        result = await client.call_tool(
            "get_skill", {"skill_id": "dvt-mcp-projects", "document": "nope.md"},
        )

    assert _error_payload(result) == {"error": error.to_mapping()}


def _error_payload(result) -> dict:
    assert result.is_error
    assert result.structured_content is None
    assert len(result.content) == 1
    return json.loads(result.content[0].text)


@pytest.mark.asyncio
async def test_gateway_error_is_a_tool_result_with_code_and_details(monkeypatch) -> None:
    monkeypatch.setattr(
        gateway_client,
        "call_tool",
        AsyncMock(
            side_effect=GatewayToolError(
                "GRAPH_VALIDATION_FAILED",
                "Tool arguments or graph changes are invalid.",
                {"errors": [{"code": "UNKNOWN_NODE", "node_id": "n1"}]},
            )
        ),
    )

    async with Client(mcp) as client:
        result = await client.call_tool("get_project", {"project_id": "project-id"})

    assert _error_payload(result) == {
        "error": {
            "code": "GRAPH_VALIDATION_FAILED",
            "message": "Tool arguments or graph changes are invalid.",
            "details": {"errors": [{"code": "UNKNOWN_NODE", "node_id": "n1"}]},
        }
    }


@pytest.mark.asyncio
async def test_success_is_one_compact_text_without_structured_content(monkeypatch) -> None:
    payload = {"items": [{"id": "p1", "name": "Проект"}], "next_cursor": None}
    monkeypatch.setattr(gateway_client, "call_tool", AsyncMock(return_value=payload))

    async with Client(mcp) as client:
        result = await client.call_tool("list_projects", {})

    assert not result.is_error
    assert result.structured_content is None
    assert len(result.content) == 1
    assert result.content[0].text == json.dumps(
        payload, separators=(",", ":"), ensure_ascii=False
    )


@pytest.mark.asyncio
async def test_tools_list_has_no_output_schema() -> None:
    async with Client(mcp) as client:
        tools = (await client.list_tools()).tools
    assert all(tool.output_schema is None for tool in tools)


def _schema_keys(value, found: set[str]) -> set[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            if key != "properties":
                found.add(key)
            _schema_keys(item, found)
    elif isinstance(value, list):
        for item in value:
            _schema_keys(item, found)
    return found


@pytest.mark.asyncio
async def test_advertised_schemas_are_slim_and_describe_every_parameter() -> None:
    async with Client(mcp) as client:
        tools = (await client.list_tools()).tools
    for tool in tools:
        schema = tool.input_schema
        assert "title" not in _schema_keys(schema, set()), tool.name
        for name, parameter in schema.get("properties", {}).items():
            assert parameter.get("description"), (tool.name, name)
            assert {"type": "null"} not in parameter.get("anyOf", []), (tool.name, name)
            assert "default" not in parameter or parameter["default"] is not None
        assert len(tool.description) < 2000, tool.name


@pytest.mark.asyncio
async def test_nested_nullable_fields_stay_nullable() -> None:
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    def nullable(schema: dict) -> bool:
        return {"type": "null"} in schema.get("anyOf", [])

    graph_defs = tools["apply_graph_changes"].input_schema["$defs"]
    update_node = graph_defs["UpdateNode"]["properties"]
    inputs_map = next(
        variant for variant in update_node["inputs"]["anyOf"] if variant.get("type") == "object"
    )
    assert nullable(inputs_map["additionalProperties"])
    assert nullable(update_node["comment"])
    assert nullable(update_node["subgraph_id"])
    actions = tools["apply_table_column_actions"].input_schema["$defs"]
    assert nullable(actions["TableColumnAction"]["properties"]["comment"])
    catalog = tools["set_dataset_description"].input_schema["$defs"]
    assert nullable(catalog["FieldDescriptionInput"]["properties"]["description"])


def test_schema_slimming_keeps_properties_named_title_and_data_values() -> None:
    schema = {
        "title": "toolArguments",
        "type": "object",
        "properties": {
            "title": {"title": "Title", "type": "string"},
            "mode": {"title": "Mode", "enum": ["a"], "default": {"title": "kept data"}},
            "name": {
                "title": "Name", "description": "Optional name.",
                "anyOf": [{"type": "string"}, {"type": "null"}], "default": None,
            },
        },
        "required": ["title"],
        "$defs": {
            "Nested": {
                "title": "Nested",
                "properties": {
                    "value": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
                },
            },
        },
    }

    assert slim_input_schema(schema) == {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "mode": {"enum": ["a"], "default": {"title": "kept data"}},
            "name": {"type": "string", "description": "Optional name."},
        },
        "required": ["title"],
        "$defs": {
            "Nested": {
                "properties": {"value": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
            },
        },
    }


def test_transport_allowlists_are_exact() -> None:
    assert transport_allowlists(["https://dvt.example", "https://dvt.example:8443"]) == (
        ["dvt.example", "dvt.example:8443"],
        ["https://dvt.example", "https://dvt.example:8443"],
    )


def test_transport_allowlists_skip_invalid_entries() -> None:
    urls = ["", "dvt.example", "ftp://files.example", "http://dvt.example"]
    assert transport_allowlists(urls) == (["dvt.example"], ["http://dvt.example"])


@pytest.mark.asyncio
async def test_mcp_requires_bearer() -> None:
    app, _ = create_http_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
    ) as client:
        denied = await client.post("/mcp", json={})

    assert denied.status_code == 401
    assert denied.json()["error"]["code"] == "AUTH_INVALID"


@pytest.mark.asyncio
async def test_transport_rejects_invalid_host_and_origin(monkeypatch) -> None:
    monkeypatch.setattr(config.GATEWAY, "GATEWAY_ORIGINS", ["http://localhost"])
    monkeypatch.setattr(gateway_client, "verify", AsyncMock(return_value={"valid": True}))
    app, session_manager = create_http_app()
    headers = {"Authorization": "Bearer test", "Host": "evil.example"}
    async with (
        session_manager.run(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
        ) as client,
    ):
        invalid_host = await client.post("/mcp", headers=headers, json={})
        invalid_origin = await client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer test",
                "Host": "localhost",
                "Origin": "https://evil.example",
            },
            json={},
        )

    assert invalid_host.status_code == 421
    assert invalid_origin.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (GatewayToolError("TOKEN_EXPIRED", "MCP token is expired."), 401),
        (GatewayToolError("GATEWAY_UNAVAILABLE", "Gateway operation failed."), 503),
        (GatewayToolError("GATEWAY_TIMEOUT", "Outcome unknown."), 503),
    ],
)
async def test_bearer_verification_failure_maps_to_http_status(monkeypatch, exc, status) -> None:
    monkeypatch.setattr(gateway_client, "verify", AsyncMock(side_effect=exc))
    app, _ = create_http_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        response = await client.post("/mcp", headers={"Authorization": "Bearer t"}, json={})
    assert response.status_code == status
    assert response.json()["error"]["code"] == exc.code


@pytest.mark.asyncio
async def test_browse_parent_filters_map_known_keys_and_reject_unknown(monkeypatch) -> None:
    call = AsyncMock(return_value={"items": []})
    monkeypatch.setattr(gateway_client, "call_tool", call)
    base = {"connection_id": "c", "level": "tables"}
    async with Client(mcp) as client:
        result = await client.call_tool(
            "browse_database", {**base, "parent_filters": {"database": "d", "schema": "s"}},
        )
        assert not result.is_error
        rejected = await client.call_tool(
            "browse_database", {**base, "parent_filters": {"database_name": "d"}},
        )
    assert rejected.is_error
    call.assert_awaited_once_with("browse_database", {
        "connection_id": "c", "level": "tables", "database_name": "d", "schema_name": "s",
        "limit": 100,
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,arguments", [
    ("create_project", {"name": "New project", "folder_id": "folder"}),
    ("list_project_schedules", {"cursor": None, "limit": 5}),
    ("get_project_schedule", {"project_id": "p"}),
    ("update_project_schedule", {
        "project_id": "p", "patch": {"force_exec": False, "max_retries": 0},
    }),
    ("set_project_schedule_enabled", {"project_id": "p", "enabled": False}),
    ("set_project_schedule", {
        "project_id": "p", "cron": "0 4 * * *",
        "force_exec": False, "max_retries": 0, "retry_delay_seconds": 60,
        "retry_backoff": "fixed", "retry_max_delay_seconds": 3600,
    }),
])
async def test_project_and_schedule_tools_forward_arguments(monkeypatch, tool, arguments):
    call = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(gateway_client, "call_tool", call)
    async with Client(mcp) as client:
        result = await client.call_tool(tool, arguments)
    assert not result.is_error
    call.assert_awaited_once_with(tool, {
        key: value for key, value in arguments.items() if value is not None
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("patch", [
    {}, {"max_retries": None}, {"max_retries": 11}, {"disabled": False},
    {"scheduled_by_user_id": "other"}, {"mode": "invalid"},
    {"mode": "metadata_only"}, {"mode": "full"},
])
async def test_schedule_patch_schema_rejects_invalid_fields(monkeypatch, patch):
    call = AsyncMock()
    monkeypatch.setattr(gateway_client, "call_tool", call)
    async with Client(mcp) as client:
        result = await client.call_tool(
            "update_project_schedule", {"project_id": "p", "patch": patch},
        )
    assert result.is_error
    call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code", [
    (404, "SCHEDULE_NOT_FOUND"),
    (422, "INVALID_ARGUMENTS"),
    (503, "SCHEDULER_UNAVAILABLE"),
    (404, "FOLDER_NOT_FOUND_OR_DENIED"),
])
async def test_new_gateway_errors_survive_in_process_call(monkeypatch, status, code):
    detail = {"code": code, "message": "Safe operation error."}
    result = await _call_through_gateway(
        monkeypatch, AIMCPHTTPError(status, code, detail["message"]),
    )
    assert _error_payload(result) == {"error": detail}


class _FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return None


async def _fake_provider():
    yield object()


async def _call_through_gateway(monkeypatch, error, tool="get_project_schedule", arguments=None):
    """Run a tool through the real in-process caller with a facade call that raises `error`."""
    monkeypatch.setattr(calls, "AsyncSessionLocal", _FakeSession)
    principal = SimpleNamespace(token=SimpleNamespace(access_scope=SimpleNamespace(schema_only=False)))
    monkeypatch.setattr(calls, "authenticate_mcp_token", AsyncMock(return_value=principal))
    monkeypatch.setattr(
        calls.ai_mcp_deps, "read_ai_mcp_settings",
        AsyncMock(return_value=SimpleNamespace(access_mode="full")),
    )
    monkeypatch.setattr(calls, "get_redis_bytes", _fake_provider)
    monkeypatch.setattr(calls, "get_orchestrator_client", _fake_provider)
    monkeypatch.setattr(calls, "call_mcp_tool", AsyncMock(side_effect=error))
    context_token = bearer_token_context.set("test-token")
    try:
        async with Client(mcp) as client:
            return await client.call_tool(tool, arguments or {"project_id": "p"})
    finally:
        bearer_token_context.reset(context_token)


@pytest.mark.asyncio
async def test_unknown_gateway_error_remains_redacted(monkeypatch):
    result = await _call_through_gateway(
        monkeypatch, AIMCPHTTPError(500, "UNKNOWN_INTERNAL", "private backend details"),
    )
    assert _error_payload(result) == {"error": {
        "code": "GATEWAY_UNAVAILABLE", "message": "Gateway operation failed.",
    }}


@pytest.mark.asyncio
async def test_unlisted_dataset_denial_reaches_client_and_scope_metric(monkeypatch):
    def scope_failures() -> float:
        return REGISTRY.get_sample_value(
            "dvt_ai_mcp_scope_failures_total", {"code": "DATASET_NOT_FOUND_OR_DENIED"},
        ) or 0.0

    before = scope_failures()
    detail = {
        "code": "DATASET_NOT_FOUND_OR_DENIED",
        "message": "Dataset was not found or is not accessible.",
    }
    result = await _call_through_gateway(
        monkeypatch,
        AIMCPHTTPError(404, detail["code"], detail["message"]),
        tool="get_dataset",
        arguments={"dataset_id": "d"},
    )
    assert _error_payload(result) == {"error": detail}
    assert scope_failures() == before + 1


@pytest.mark.asyncio
async def test_column_actions_default_to_preview_and_preserve_explicit_null(monkeypatch):
    captured = []

    async def call(name, arguments):
        captured.append((name, _jsonable(arguments)))
        return {"success": True}

    monkeypatch.setattr(gateway_client, "call_tool", call)
    async with Client(mcp) as client:
        for action in [
            {"type": "set_column_comment", "column_name": "value", "comment": None},
            {"type": "set_column_nullable", "column_name": "value", "nullable": False},
        ]:
            result = await client.call_tool("apply_table_column_actions", {
                "connection_id": "allowed", "table_name": "target", "actions": [action],
            })
            assert not result.is_error
    assert captured[0][1]["dry_run"] is True
    assert captured[0][1]["actions"][0] == {
        "type": "set_column_comment", "column_name": "value", "comment": None,
    }
    assert captured[1][1]["actions"][0] == {
        "type": "set_column_nullable", "column_name": "value", "nullable": False,
    }


@pytest.mark.asyncio
async def test_resolve_columns_forwards_metadata_mapping_and_returns_diagnostics(monkeypatch):
    response = {"columns": [{"status": "missing_in_db"}], "diagnostics": []}
    captured = {}

    async def call(name, arguments):
        captured.update(_jsonable(arguments))
        return response

    monkeypatch.setattr(gateway_client, "call_tool", call)
    async with Client(mcp) as client:
        result = await client.call_tool("resolve_write_columns", {
            "connection_id": "allowed", "table_name": "target", "mode": "existing_table",
            "dataframe_metadata": {"columns": [
                {"name": "source", "dtype": "STRING", "nullable": True,
                 "dtype_metadata": {"name": "string", "class": "StringDtype", "origin": "pandas"}},
            ]},
            "column_mapping": [{"source_name": "source", "target_name": "target"}],
        })
    assert not result.is_error
    assert json.loads(result.content[0].text) == response
    # The Gateway validates dtype_metadata; the adapter forwards the mapping unchanged.
    assert captured["dataframe_metadata"]["columns"][0]["dtype_metadata"] == {
        "name": "string", "class": "StringDtype", "origin": "pandas",
    }
    assert captured["column_mapping"] == [{"source_name": "source", "target_name": "target"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", [
    {"type": "set_column_comment", "column_name": "value"},
    {"type": "set_column_nullable", "column_name": "value", "nullable": "false"},
    {"type": "add_column", "column_name": "value"},
    {"type": "execute_sql", "column_name": "value", "sql": "DROP TABLE target"},
])
async def test_column_action_invalid_contract_cannot_reach_gateway(monkeypatch, action):
    call = AsyncMock()
    monkeypatch.setattr(gateway_client, "call_tool", call)
    async with Client(mcp) as client:
        result = await client.call_tool("apply_table_column_actions", {
            "connection_id": "allowed", "table_name": "target", "actions": [action],
        })
    assert result.is_error
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_graph_protocol_accepts_local_refs_and_returns_server_ids(monkeypatch):
    captured = []

    async def call(name, arguments):
        captured.append((name, _jsonable(arguments)))
        return {"node_ids_by_ref": {"a": "node-generated"}}

    monkeypatch.setattr(gateway_client, "call_tool", call)
    patch = {
        "add_nodes": [{"ref": "a", "node_type": "N"}],
        "add_connections": [{
            "source": {"id": "existing"}, "source_output": "out",
            "target": {"ref": "a"}, "target_input": "in",
        }],
    }
    async with Client(mcp) as client:
        result = await client.call_tool("apply_graph_changes", {
            "project_id": "p", "expected_graph_revision": 0,
            "expected_graph_etag": "etag", "patch": patch,
        })
    assert not result.is_error
    assert captured[0][1]["patch"] == patch
    assert json.loads(result.content[0].text)["node_ids_by_ref"] == {"a": "node-generated"}


@pytest.mark.asyncio
@pytest.mark.parametrize("patch", [
    {"add_nodes": [{"id": "old-id", "node_type": "N"}]},
    {"add_nodes": [{"ref": "a", "node_type": "N", "position": {"x": 0, "y": 0}}]},
    {"update_nodes": [{"id": "existing", "position": {"x": 0, "y": 0}}]},
    {"add_nodes": [{"ref": "   ", "node_type": "N"}]},
    {"add_connections": [{"source": {"id": "a", "ref": "b"}, "target": {"id": "c"},
                          "source_output": "out", "target_input": "in"}]},
])
async def test_graph_protocol_rejects_old_contract_before_gateway(monkeypatch, patch):
    call = AsyncMock()
    monkeypatch.setattr(gateway_client, "call_tool", call)
    async with Client(mcp) as client:
        result = await client.call_tool("validate_graph_changes", {
            "project_id": "p", "expected_graph_revision": 0,
            "expected_graph_etag": "etag", "patch": patch,
        })
    assert result.is_error
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_layout_protocol_defaults_to_preview_and_preserves_false(monkeypatch):
    call = AsyncMock(return_value={"changes_count": 1})
    monkeypatch.setattr(gateway_client, "call_tool", call)
    args = {"project_id": "p", "expected_graph_revision": 0, "expected_graph_etag": "etag"}
    async with Client(mcp) as client:
        result = await client.call_tool("auto_layout_project", args)
        assert not result.is_error
        call.assert_awaited_with("auto_layout_project", {**args, "dry_run": True})
        result = await client.call_tool("auto_layout_project", {**args, "dry_run": False})
        assert not result.is_error
        call.assert_awaited_with("auto_layout_project", {**args, "dry_run": False})
        call.reset_mock()
        result = await client.call_tool("auto_layout_project", {**args, "dry_run": "false"})
        assert result.is_error
        call.assert_not_awaited()


def test_catalog_write_tools_have_expected_annotations() -> None:
    by_name = {tool.name: tool for tool in mcp._tool_manager.list_tools()}
    for name in ("get_node_fields", "explain_field", "get_field_dependents", "get_project_columns"):
        assert by_name[name].annotations.read_only_hint is True
        assert by_name[name].annotations.open_world_hint is False
    assert by_name["set_dataset_description"].annotations.idempotent_hint is True
    assert by_name["set_dataset_description"].annotations.open_world_hint is False
    assert by_name["set_node_column_description"].annotations.idempotent_hint is True
    assert by_name["set_node_column_description"].annotations.read_only_hint is False
    assert by_name["refresh_dataset"].annotations.open_world_hint is True
    assert by_name["confirm_field_rename"].annotations.destructive_hint is True


@pytest.mark.asyncio
async def test_set_dataset_description_preserves_nested_null_and_rejects_conflict(monkeypatch):
    captured = []

    async def call(name, arguments):
        captured.append((name, _jsonable(arguments)))
        return {"id": "d1"}

    monkeypatch.setattr(gateway_client, "call_tool", call)
    async with Client(mcp) as client:
        result = await client.call_tool(
            "set_dataset_description",
            {"dataset_id": "d1", "fields": [{"name": "id", "description": None}]},
        )
        assert not result.is_error
        conflict = await client.call_tool(
            "set_dataset_description",
            {"dataset_id": "d1", "description": "x", "clear_description": True},
        )
        assert _error_payload(conflict)["error"]["code"] == "INVALID_ARGUMENTS"

    name, payload = captured[0]
    assert name == "set_dataset_description"
    assert payload["fields"][0] == {"name": "id", "description": None}
    assert "description" not in payload, "a top-level null is not forwarded: omitted means keep"


@pytest.mark.asyncio
async def test_set_node_column_description_forwards_nested_null_and_defaults(monkeypatch):
    captured = []

    async def call(name, arguments):
        captured.append((name, _jsonable(arguments)))
        return {"node_id": "n1"}

    monkeypatch.setattr(gateway_client, "call_tool", call)
    async with Client(mcp) as client:
        result = await client.call_tool(
            "set_node_column_description",
            {"project_id": "p1", "node_id": "n1", "fields": [{"column": "score", "description": None}]},
        )
        assert not result.is_error
        rejected = await client.call_tool(
            "set_node_column_description",
            {"project_id": "p1", "node_id": "n1", "fields": [{"column": "score"}]},
        )
        assert rejected.is_error, "description key is required so that null means removal"

    name, payload = captured[0]
    assert name == "set_node_column_description"
    assert payload["fields"] == [{"column": "score", "description": None}]
    assert payload["locale"] == "en"
    assert "port" not in payload, "a top-level null is dropped before forwarding"
