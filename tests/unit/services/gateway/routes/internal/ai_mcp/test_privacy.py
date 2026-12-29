import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.gateway.routes.internal.ai_mcp import tasks
from services.gateway.routes.internal.ai_mcp.errors import AIMCPHTTPError
from services.gateway.routes.internal.ai_mcp.graph.state import EdgeState, GraphState, NodeState
from services.gateway.routes.internal.ai_mcp.privacy import check_design_graph, protected_result
from services.gateway.routes.internal.ai_mcp.router import call_tool, registry
from services.gateway.routes.internal.ai_mcp.schemas import ToolCallSchema


async def _call(name):
    principal = SimpleNamespace(
        user=SimpleNamespace(id="u", role="superadmin"), token=SimpleNamespace(id="t")
    )
    return await call_tool(
        name,
        ToolCallSchema(arguments={}),
        AsyncMock(),
        principal,
        None,
        None,
        access_mode="strict",
    )


@pytest.mark.parametrize(
    "name",
    [
        "query_database_readonly",
        "preview_storage_file",
        "list_storage",
        "get_task_logs",
        "set_project_schedule",
        "install_extension",
        "create_table",
        "get_dataset",
        "suggest_read_partitioning",
        "get_skill",
    ],
)
async def test_protected_call_denied_before_source_access(name, monkeypatch):
    handler = AsyncMock()
    monkeypatch.setitem(registry.TOOLS, name, replace(registry.TOOLS[name], handler=handler))
    with pytest.raises(AIMCPHTTPError) as error:
        await _call(name)
    assert error.value.detail["code"] == "SCHEMA_ONLY"
    handler.assert_not_awaited()


async def test_protected_run_checks_existing_upstream_before_enqueue(monkeypatch):
    load = AsyncMock(return_value=([
        SimpleNamespace(name="ExecutePython", ui_id="source", input_values={}),
        SimpleNamespace(name="DataFrameToJson", ui_id="target", input_values={}),
    ], [], []))
    dispatch = AsyncMock()
    monkeypatch.setattr(tasks, "get_accessible_project", AsyncMock())
    monkeypatch.setattr(tasks.graph_crud, "get_graph_by", load)
    monkeypatch.setattr(tasks, "_available_definitions", AsyncMock(return_value={}))
    monkeypatch.setattr(tasks.task_impl, "create_task_route_impl", dispatch)
    with pytest.raises(AIMCPHTTPError, match="SCHEMA_ONLY"):
        await tasks.run_project(
            session=AsyncMock(), principal=SimpleNamespace(user=SimpleNamespace(
                id="u", organization_id="org",
            )), project_id="p", target_node_ids=["target"], schema_only=True,
        )
    dispatch.assert_not_awaited()


def test_data_cannot_override_a_checked_source_identifier():
    reader = NodeState(id="reader", node_type="ReadTableFromDBV3")
    edge = EdgeState(id="e", source="source", target="reader", target_handle="input-table_name")
    graph = GraphState(nodes={reader.id: reader}, edges={edge.id: edge})
    with pytest.raises(AIMCPHTTPError, match="SCHEMA_ONLY"):
        check_design_graph(graph)
    edge.target_handle = "input-connection"
    check_design_graph(graph)


async def test_sensitive_validation_messages_are_removed(monkeypatch):
    handler = AsyncMock(
        side_effect=AIMCPHTTPError(
            422,
            "GRAPH_VALIDATION_FAILED",
            "secret",
            details={
                "errors": [
                    {
                        "code": "INVALID_CONSTANT",
                        "message": "secret",
                        "validation": {"value": "secret"},
                    }
                ]
            },
        )
    )
    monkeypatch.setitem(
        registry.TOOLS, "get_project", replace(registry.TOOLS["get_project"], handler=handler)
    )
    with pytest.raises(AIMCPHTTPError) as error:
        await _call("get_project")
    assert "secret" not in json.dumps(error.value.detail)
    assert error.value.detail["details"]["errors"] == [{"code": "INVALID_CONSTANT"}]


def test_examples_use_only_column_types():
    result = protected_result(
        "get_database_table",
        {
            "item": {
                "name": "customers",
                "comment": "private",
                "columns": [
                    {"name": "id", "dtype": "BIGINT", "comment": "private"},
                    {"name": "email", "dtype": "VARCHAR(255)", "default": "private"},
                    {"name": "tier", "dtype": "Enum8('private' = 1)"},
                ],
            }
        },
        {},
    )
    assert "private" not in json.dumps(result)
    assert result["synthetic_example"] == {"id": 1, "email": "example", "tier": None}


def test_existing_expressions_and_extension_implementations_are_refused():
    node = NodeState(id="node", node_type="DataFrameFilter")
    graph = GraphState(nodes={node.id: node})
    with pytest.raises(AIMCPHTTPError, match="SCHEMA_ONLY"):
        check_design_graph(graph, {node.node_type: SimpleNamespace(extension_name="custom")})
    node.inputs["rules"] = {
        "__dvt_type": "expr",
        "value": "project_variables.x",
        "expression_kind": "single",
    }
    with pytest.raises(AIMCPHTTPError, match="SCHEMA_ONLY"):
        check_design_graph(graph)


@pytest.mark.parametrize(
    "name,private",
    [
        ("get_project", {"variables": {"x": "secret"}}),
        ("get_connection", {"labels": {"name": "secret"}, "properties": {"user": "secret"}}),
        ("get_task", {"message": "secret", "termination_detail": {"reason": "secret"}}),
        ("wait_task", {"message": "secret"}),
    ],
)
def test_unapproved_fields_are_private(name, private):
    result = protected_result(name, {**private, "future_field": "secret"}, {})
    assert result == {"schema_only": True, "access_mode": "strict"}


@pytest.mark.parametrize("name", ["get_task", "wait_task"])
def test_diagnostics_use_only_known_codes_and_never_forward_free_text(name):
    task = {
        "status": "ERROR", "node_id": "n1", "node_type": "DataFrameCastColumnType",
        "error_code": "INVALID_VALUE", "message": "secret", "termination_reason": "secret",
        "termination_detail": {"scope": "secret"}, "hint": "secret",
    }
    result = protected_result(name, task, {})
    assert "secret" not in json.dumps(result)
    assert result["diagnostic"]["node_id"] == "n1"
    assert result["diagnostic"]["code"] == "INVALID_VALUE"
    task["error_code"] = "secret"
    assert "secret" not in json.dumps(protected_result(name, task, {}))
    task["node_type"] = "secret"
    assert protected_result(name, task, {})["diagnostic"]["code"] == "TASK_FAILED"
