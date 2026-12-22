"""Build the schema-only MCP view from approved fields before returning a tool result."""

import re
from typing import TYPE_CHECKING, Any

from src.modules.ai_mcp_access.domain.schema_only import DESIGN_NODES, DESIGN_TOOLS
from src.modules.task_execution.domain.types import TaskTerminationReason
from src.node_dsl.core.input_values import parse_node_input_value

from .errors import AIMCPHTTPError

if TYPE_CHECKING:
    from src.schemas.node_definition import NodeDefinition

    from .graph.state import GraphState

Payload = dict[str, Any]


def _denied() -> AIMCPHTTPError:
    return AIMCPHTTPError(
        403,
        "SCHEMA_ONLY",
        "Use search_nodes for approved nodes and wait_task for safe diagnostics. "
        "Raw data, logs, code, expressions, runtime overrides and external writes are unavailable.",
    )


def check_tool(name: str) -> None:
    if name not in DESIGN_TOOLS:
        raise _denied()


def check_design_graph(
    graph: "GraphState",
    definitions: dict[str, "NodeDefinition"] | None = None,
) -> None:
    for node in graph.nodes.values():
        check_node(node.node_type, node.inputs, definitions)
    for edge in graph.edges.values():
        target = graph.nodes.get(edge.target)
        if target is not None:
            check_source_link(target.node_type, edge.target_input)


def check_source_link(node_type: str, port: str) -> None:
    # Links override constants at execution. Keep source selection independent of row values.
    if node_type in {"GetExistDBConnection", "ReadMasterForm"} or (
        node_type == "ReadTableFromDBV3" and port != "connection"
    ):
        raise _denied()


def check_node(
    name: str, inputs: Payload, definitions: dict[str, "NodeDefinition"] | None
) -> None:
    if name not in DESIGN_NODES:
        raise _denied()
    if definitions is not None:
        definition = definitions.get(name)
        if definition is None or definition.extension_name:
            raise _denied()
    for port, value in inputs.items():
        parsed = parse_node_input_value(value)
        if parsed is not None and parsed.dvt_type == "expr":
            raise _denied()
        if parsed is not None and parsed.dvt_type == "link":
            check_source_link(name, port)


def _fields(item: Payload, *names: str) -> Payload:
    return {key: item[key] for key in names if key in item}


def _diagnostics(items: list[Payload]) -> list[Payload]:
    diagnostics = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("code"), str):
            continue
        location = _fields(
            item, "code", "node_id", "node_ref", "input", "connection_index", "severity"
        )
        diagnostics.append({k: v for k, v in location.items() if isinstance(v, (str, int))})
    return diagnostics


def protected_error(error: AIMCPHTTPError) -> AIMCPHTTPError:
    # Never forward a handler's message, nested validation payload, or source exception.
    code = error.detail.get("code")
    if code == "SCHEMA_ONLY":
        return _denied()
    details = error.detail.get("details")
    safe = None
    if code == "GRAPH_VALIDATION_FAILED" and isinstance(details, dict):
        errors = details.get("errors")
        if isinstance(errors, list):
            safe = {"errors": _diagnostics(errors)}
    return AIMCPHTTPError(
        error.status_code,
        code,
        "MCP operation failed. Sensitive details are hidden.",
        details=safe,
    )


def _graph(result: Payload) -> Payload:
    graph = _fields(result, "project_id", "graph_revision", "graph_etag", "next_cursor")
    graph["nodes"] = []
    for node in result["nodes"]:
        item = _fields(node, "id", "node_type", "subgraph_id", "store_enabled")
        item["inputs"] = {}
        for name, value in node["inputs"].items():
            if value["kind"] == "link":
                entry = _fields(value, "kind", "source", "source_output")
            elif value["kind"] == "connection_ref" and value.get("accessible"):
                entry = _fields(value, "kind", "connection_id", "accessible")
            else:
                entry = {"kind": value["kind"], "redacted": True}
            item["inputs"][name] = entry
        graph["nodes"].append(item)
    graph["connections"] = [
        _fields(edge, "id", "source", "source_output", "target", "target_input", "subgraph_id")
        for edge in result["connections"]
    ]
    graph["subgraphs"] = [_fields(group, "id") for group in result["subgraphs"]]
    return graph


def _example(dtype: str) -> Any:
    # Never derive examples from source rows, column defaults, enum labels or statistics.
    kind = dtype.upper().partition("(")[0].strip()
    if kind in {"BOOL", "BOOLEAN"}:
        return True
    if kind.startswith(("DATETIME", "TIMESTAMP")):
        return "2000-01-01T00:00:00"
    if kind.startswith(("INT", "UINT", "BIGINT", "SMALLINT", "TINYINT")):
        return 1
    if kind.startswith(("DECIMAL", "NUMERIC", "NUMBER", "FLOAT", "DOUBLE", "REAL")):
        return 1.5
    if kind.startswith(("STRING", "VARCHAR", "NVARCHAR", "CHAR", "TEXT")):
        return "example"
    return "2000-01-01" if kind == "DATE" else None


def safe_dtype(dtype: str) -> str:
    # A SQL type can include actual enum labels or nested field values.
    if re.fullmatch(r"[a-zA-Z0-9_ ]+(\([0-9, ]+\))?", dtype):
        return dtype
    return dtype.partition("(")[0] if re.fullmatch(r"\w+\(.*\)", dtype) else "UNKNOWN"


def _table(result: Payload) -> Payload:
    table = result["item"]
    item = _fields(table, "name", "kind", "database_name", "schema_name")
    columns = []
    for source in table["columns"]:
        column = _fields(source, "name", "ordinal", "nullable", "indexed", "primary_key")
        column["dtype"] = safe_dtype(str(source["dtype"]))
        columns.append(column)
    item["columns"] = columns
    return {
        "item": item,
        "synthetic_example": {c["name"]: _example(c["dtype"]) for c in columns},
    }


def _form(result: Payload, arguments: Payload) -> Payload:
    form = _fields(result, "id", "name", "active_version_number")
    form["versions"] = [_fields(v, "version_number", "status") for v in result["versions"]]
    version = result["selected_version"]
    form["selected_version"] = None
    if version is not None:
        selected = _fields(version, "version_number", "status", "unique_key_field_ids")
        fields = [
            _fields(field, "field_id", "name", "kind", "nullable") for field in version["fields"]
        ]
        selected["fields"] = fields
        form["selected_version"] = selected
        if arguments.get("sample_rows", 5) > 0:
            form["synthetic_example"] = {f["name"]: _example(f["kind"]) for f in fields}
    return form


_PAGE_FIELDS = {
    "list_projects": ("id", "name", "folder_id", "graph_revision", "updated_at"),
    "list_connections": ("id", "name", "kind", "type"),
    "browse_database": ("name", "kind", "database_name", "schema_name", "is_current"),
    "list_master_forms": ("id", "name", "active_version_number"),
}

_ERROR_HINTS = {
    "INVALID_INPUT": "Check required inputs and port types against get_node_definition.",
    "MISSING_KEY": "Compare configured column or key names with the upstream schema.",
    "TYPE_MISMATCH": "Check input types and upstream casts against the target schema.",
    "INVALID_VALUE": "Check input formats, cast targets and null handling.",
    "NODE_EXECUTION_FAILED": "Check node configuration and upstream dependencies.",
    "TASK_FAILED": "Validate the graph and isolate the failing branch with target_node_ids.",
}


def _task(result: Payload, *, all_nodes: bool = False) -> Payload:
    task = _fields(result, "task_id", "project_id", "status", "terminal")
    if all_nodes:
        task.update(_fields(result, "queued_at", "started_at", "finished_at", "memory_peak_bytes"))
    reason = result.get("termination_reason")
    if "termination_reason" in result:
        task["termination_reason"] = reason if reason in set(TaskTerminationReason) else None
    if result.get("status") == "ERROR" and not task.get("termination_reason"):
        diagnostic = {"code": "TASK_FAILED"}
        node_type = result.get("node_type")
        if (
            isinstance(node_type, str) and (all_nodes or node_type in DESIGN_NODES)
            and isinstance(result.get("node_id"), str)
        ):
            code = result.get("error_code")
            diagnostic = {
                "node_id": result["node_id"],
                "node_type": result["node_type"],
                "code": code if code in _ERROR_HINTS else "NODE_EXECUTION_FAILED",
            }
        diagnostic["hint"] = _ERROR_HINTS[diagnostic["code"]]
        task["diagnostic"] = diagnostic
    return task


def protected_result(name: str, result: Payload, arguments: Payload) -> Payload:
    return {"schema_only": True, "access_mode": "strict", **_project_result(name, result, arguments)}


def _project_result(name: str, result: Payload, arguments: Payload) -> Payload:  # noqa: PLR0911
    if name in _PAGE_FIELDS:
        return {
            "items": [_fields(item, *_PAGE_FIELDS[name]) for item in result["items"]],
            "next_cursor": result.get("next_cursor"),
        }
    if name in {"get_project", "create_project"}:
        return _fields(result, "id", "name", "folder_id", "graph_revision", "store_enabled")
    if name == "get_connection":
        return _fields(result, *_PAGE_FIELDS["list_connections"])
    if name == "get_project_graph":
        return _graph(result)
    if name in {"validate_graph_changes", "apply_graph_changes"}:
        summary = _fields(result, "valid", "graph_revision", "graph_etag", "node_ids_by_ref")
        summary["warnings"] = _diagnostics(result["warnings"])
        if name == "validate_graph_changes":
            summary["changes"] = _fields(
                result["preview"]["changes"],
                "nodes_created",
                "nodes_updated",
                "nodes_deleted",
                "connections_created",
                "connections_deleted",
            )
        return summary
    if name == "get_database_table":
        return _table(result)
    if name == "get_master_form":
        return _form(result, arguments)
    if name == "run_project":
        return _fields(result, "task_id", "status")
    if name in {"get_task", "wait_task"}:
        return _task(result)
    if name == "search_nodes":
        return {
            "items": [
                _fields(item, "name", "category", "input_types", "output_types")
                for item in result["items"]
                if item["name"] in DESIGN_NODES and not item.get("extension_name")
            ]
        }
    if (
        name == "get_node_definition"
        and result["name"] in DESIGN_NODES
        and not result.get("extension_name")
    ):
        # Only static, built-in node definitions and their shipped documentation.
        return _fields(
            result,
            "name",
            "category",
            "input_definitions",
            "output_definitions",
            "description",
            "documentation",
        )
    raise _denied()
