import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.gateway.routes.internal.ai_mcp.anonymized import anonymized_result
from services.gateway.routes.internal.ai_mcp.errors import AIMCPHTTPError
from services.gateway.routes.internal.ai_mcp.router import call_tool, registry
from services.gateway.routes.internal.ai_mcp.schemas import ToolCallSchema


async def _call(name, arguments, mode, redis=None, token="t"):
    return (
        await call_tool(
            name,
            ToolCallSchema(arguments=arguments),
            AsyncMock(),
            SimpleNamespace(
                user=SimpleNamespace(id="u", role="user"), token=SimpleNamespace(id=token)
            ),
            redis,
            None,
            access_mode=mode,
        )
    ).result


async def test_storage_handles_work_for_previews_and_saved_paths(monkeypatch):
    cache = {}
    redis = MagicMock()
    batch = redis.pipeline.return_value.__aenter__.return_value
    batch.set = MagicMock(side_effect=lambda key, value, ex: cache.update({key: value}))
    batch.execute = AsyncMock()
    redis.get = AsyncMock(side_effect=cache.get)
    path = "private/private.csv"
    handlers = {}
    for name, response in {
        "list_storage": {"items": [{"kind": "file", "name": "private.csv", "path": path}]},
        "preview_storage_file": {"format": "csv", "rows": [{"private": "private"}]},
        "apply_graph_changes": {"warnings": []},
    }.items():
        handlers[name] = AsyncMock(return_value=response)
        monkeypatch.setitem(
            registry.TOOLS, name, replace(registry.TOOLS[name], handler=handlers[name])
        )
    result = await _call("list_storage", {"connection_id": "s"}, "anonymized", redis)
    assert "private" not in json.dumps(result)
    handle = result["items"][0]["path"]
    assert handle.endswith(".csv")
    args = {"connection_id": "s", "path": handle}
    preview = await _call("preview_storage_file", args, "anonymized", redis)
    assert "private" not in json.dumps(preview)
    assert handlers["preview_storage_file"].await_args.kwargs["path"] == path
    patch = {
        "update_nodes": [{"id": "n", "inputs": {"path": {"kind": "constant", "value": handle}}}]
    }
    await _call("apply_graph_changes", {"patch": patch}, "anonymized", redis)
    saved = handlers["apply_graph_changes"].await_args.kwargs["patch"]
    assert saved.update_nodes[0].inputs["path"].value == path
    for connection, token in [("s", "other"), ("other", "t")]:
        with pytest.raises(AIMCPHTTPError, match="INVALID_STORAGE_PATH"):
            await _call(
                "preview_storage_file",
                {**args, "connection_id": connection},
                "anonymized",
                redis,
                token,
            )
    handlers["preview_storage_file"].assert_awaited_once()


async def test_live_sql_only_masks_the_response(monkeypatch):
    args = {
        "connection_id": "db",
        "sql": "SELECT email, amount FROM orders WHERE id=:key",
        "parameters": {"key": 23},
    }
    source = {
        "columns": ["email", "amount"],
        "truncated": False,
        "max_rows": 100,
        "rows": [
            {"email": "private@example.invalid", "amount": 71842},
            {"email": "private@example.invalid", "amount": None},
            {"email": "private2@example.invalid", "amount": 71842},
        ],
    }
    name = "query_database_readonly"
    handler = AsyncMock(return_value=source)
    monkeypatch.setitem(registry.TOOLS, name, replace(registry.TOOLS[name], handler=handler))
    with pytest.raises(AIMCPHTTPError, match="SCHEMA_ONLY"):
        await _call(name, args, "strict")
    handler.assert_not_awaited()
    result = await _call(name, args, "anonymized")
    assert handler.await_args.kwargs["sql"] == args["sql"]
    assert handler.await_args.kwargs["parameters"] == args["parameters"]
    assert result["columns"] == source["columns"]
    assert "private" not in json.dumps(result) and "71842" not in json.dumps(result)
    a, b, c = result["rows"]
    assert a["email"] == b["email"] != c["email"]
    assert a["amount"] == c["amount"] and b["amount"] is None
    assert (await _call(name, args, "full"))["rows"][0]["amount"] == 71842
    handler.side_effect = AIMCPHTTPError(422, "UNSAFE_SQL", "private", details=source)
    with pytest.raises(AIMCPHTTPError) as error:
        await _call(name, args, "anonymized")
    assert error.value.detail["code"] == "UNSAFE_SQL"
    assert "private" not in json.dumps(error.value.detail)


async def test_anonymized_execution_keeps_runtime_variables_and_all_node_types(monkeypatch):
    args = {"project_id": "p", "runtime_variables": {"x": {"type": "STRING", "value": "private"}}}
    handler = AsyncMock(return_value={"task_id": "t", "status": "QUEUED", "message": "private"})
    monkeypatch.setitem(
        registry.TOOLS, "run_project", replace(registry.TOOLS["run_project"], handler=handler)
    )
    result = await _call("run_project", args, "anonymized")
    assert handler.await_args.kwargs["runtime_variables"] == args["runtime_variables"]
    assert not handler.await_args.kwargs.get("schema_only")
    assert result == {"access_mode": "anonymized", "task_id": "t", "status": "QUEUED"}
    nodes = anonymized_result("search_nodes", {"items": [{"name": "ExecutePython"}]}, {})
    assert nodes["items"][0]["name"] == "ExecutePython"


@pytest.mark.parametrize(
    ("name", "source"),
    [
        (
            "query_database_readonly",
            {"columns": ["'private!'"], "rows": [{"'private!'": "private"}]},
        ),
        ("preview_storage_file", {"format": "json", "value": {"private": ["private", 71842]}}),
        ("preview_storage_file", {"format": "text", "text": "private 71842"}),
        ("preview_storage_file", {"format": "csv", "rows": [{"private": "private"}]}),
        (
            "get_project_schedule",
            {
                "schedule": {
                    "recent_runs": [{"message": "private"}],
                    "latest_run_chain": {"last_error": "private"},
                }
            },
        ),
        (
            "get_dataset",
            {
                "fields": [
                    {"name": "email", "source_comment": "private", "dtype": "Enum('private')"}
                ],
                "last_check_error": "private",
            },
        ),
        (
            "suggest_read_partitioning",
            {
                "relation": {"relation": "private"},
                "statistics": [{"min_value": "private", "max_repeat_value": 71842}],
            },
        ),
        (
            "apply_table_column_actions",
            {"sql": ["private"], "diagnostics": [{"message": "private"}]},
        ),
        (
            "get_task_logs",
            {
                "items": [
                    {
                        "created_at": "2026-01-01",
                        "level": "ERROR",
                        "module": "private",
                        "message": "private",
                        "exception_traceback": "private",
                    }
                ],
                "task": {"status": "ERROR", "message": "private", "error_code": "private"},
            },
        ),
    ],
)
def test_nested_and_free_text_fields_are_never_passed_through(name, source):
    result = anonymized_result(name, {**source, "future": "private"}, {})
    assert "private" not in json.dumps(result)
    assert "71842" not in json.dumps(result)


def test_an_unknown_tool_cannot_accidentally_expose_a_new_result():
    with pytest.raises(ValueError):
        anonymized_result("unknown", {"rows": ["private"]}, {})
