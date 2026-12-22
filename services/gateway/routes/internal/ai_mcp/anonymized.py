"""Response-only masking. Every allowed operation still uses its ordinary production handler."""

import json
import re
from typing import Any
from uuid import uuid4

from redis.asyncio import Redis

from src.modules.ai_mcp_access.domain.schema_only import DESIGN_TOOLS

from .errors import AIMCPHTTPError
from .privacy import Payload, _fields, _form, _project_result, _task, safe_dtype
from .redaction import redact_log_message

_PATH_HANDLE = re.compile(r"mcp-path-[0-9a-f]{32}(?:\.[a-z]+)?")
_FILE_TYPES = {"csv", "xlsx", "xls", "parquet", "json", "txt", "log", "md", "yaml", "yml", "xml"}


async def storage_listing(
    result: Payload, arguments: Payload, redis: Redis, token_id: str
) -> Payload:
    """Keep filenames out of the model context while preserving storage navigation."""
    items = []
    async with redis.pipeline(transaction=False) as batch:
        for item in result["items"]:
            suffix = item["name"].rpartition(".")[2].lower()
            extension = f".{suffix}" if item["kind"] == "file" and suffix in _FILE_TYPES else ""
            handle = f"mcp-path-{uuid4().hex}{extension}"
            batch.set(
                f"dvt:mcp:{token_id}:{handle}",
                json.dumps([arguments["connection_id"], item["path"]]),
                ex=1800,
            )
            items.append({**_fields(item, "kind", "size"), "name": handle, "path": handle})
        await batch.execute()
    return {
        "access_mode": "anonymized",
        **_fields(result, "backend", "next_cursor"),
        "path": arguments["path"] if _PATH_HANDLE.fullmatch(arguments.get("path", "")) else "",
        "items": items,
    }


async def resolve_storage_paths(name: str, arguments: Payload, redis: Redis, token_id: str) -> None:
    async def resolve(path: Any, connection_id: str | None = None) -> Any:
        if not isinstance(path, str) or not _PATH_HANDLE.fullmatch(path):
            return path
        cached = await redis.get(f"dvt:mcp:{token_id}:{path}")
        if cached is not None:
            owner, real_path = json.loads(cached)
            if connection_id is None or owner == connection_id:
                return real_path
        raise AIMCPHTTPError(422, "INVALID_STORAGE_PATH", "List storage again.")

    if name in {"list_storage", "preview_storage_file"} and "path" in arguments:
        arguments["path"] = await resolve(arguments["path"], arguments["connection_id"])
    elif name in {"validate_graph_changes", "apply_graph_changes"}:
        # Persist the real path so scheduled runs also work after the handle expires.
        patch = arguments["patch"]
        for node in (*patch.add_nodes, *patch.update_nodes):
            path = (node.inputs or {}).get("path")
            if path is not None and path.kind == "constant":
                path.value = await resolve(path.value)


class _Samples:
    """Aliases exist only while projecting one response. Never hash low-entropy source values."""

    def __init__(self) -> None:
        self._aliases: dict[tuple[str, str, str], int] = {}
        self._counts: dict[str, int] = {}

    def _index(self, field: str, kind: str, value: str) -> int:
        key = (field, kind, value)
        if key not in self._aliases:
            self._counts[kind] = self._counts.get(kind, 0) + 1
            self._aliases[key] = self._counts[kind]
        return self._aliases[key]

    def value(self, field: str, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, dict):
            # JSON keys may themselves be customer names, phone numbers, etc.
            return {
                f"field_{self._index(field, 'field', str(key))}": self.value(str(key), item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self.value(field, item) for item in value]
        kind = type(value).__name__
        raw = str(value)
        if isinstance(value, str) and re.fullmatch(r"[^@\s]+@[^@\s]+", raw):
            return f"user{self._index(field, 'email', raw)}@example.invalid"
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}([ T].*)?", raw):
            kind = "datetime" if len(raw) > 10 else "date"
        return f"[{kind.upper()}_{self._index(field, kind, raw)}]"

    def rows(self, rows: list[Payload]) -> list[Payload]:
        return [{name: self.value(name, value) for name, value in row.items()} for row in rows]


def _preview(result: Payload) -> Payload:
    preview = _fields(result, "format", "size")
    samples = _Samples()
    if "rows" in result:
        # A spreadsheet or CSV may have no header. Never assume row 1 is safe.
        headers = result.get("columns") or list(
            dict.fromkeys(key for row in result["rows"] for key in row)
        )
        names = {key: f"column_{i}" for i, key in enumerate(headers, 1)}
        preview["columns"] = list(names.values())
        preview["rows"] = [
            {names[k]: samples.value(str(k), v) for k, v in row.items() if k in names}
            for row in result["rows"]
        ]
    elif "value" in result:
        preview["value"] = samples.value("json", result["value"])
    elif "text" in result:
        preview["text"] = "\n".join(
            samples.value("line", line) for line in result["text"].splitlines()
        )
    return preview


_LOG_LEVELS = {"TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"}
_EVENTS = {
    ("processor", "_process_node"): "NODE_EXECUTION",
    ("processor", "_run_pipeline"): "PIPELINE_EXECUTION",
    ("processor", "_run_metadata_variable_prepass"): "METADATA_PREPARATION",
    ("processor", "_try_restore_node_meta_cache_and_skip"): "CACHE_LOOKUP",
    ("worker_tasks", "_handle_task_payload"): "WORKER_EXECUTION",
    ("final_write", "run"): "TASK_FINALIZATION",
    ("final_write", "_success"): "TASK_SUCCESS",
    ("node", "process"): "NODE_PROCESSING",
    ("node", "infer_metadata"): "NODE_METADATA",
    ("node", "validate"): "NODE_VALIDATION",
}


def _logs(result: Payload) -> Payload:
    task = _task(result["task"], all_nodes=True)
    return {
        "task": task,
        "items": [
            {
                "created_at": item["created_at"],
                "level": item["level"] if item["level"] in _LOG_LEVELS else "OTHER",
                "event": _EVENTS.get((item.get("module"), item.get("function")), "TASK_LOG"),
                "message": "[REDACTED]",
            }
            for item in result["items"]
        ],
        "next_cursor": result.get("next_cursor"),
    }


# Only structural fields from these contracts may pass. Do not copy arbitrary
# strings from descriptions, comments, SQL, examples, partition bounds or failures.
_SCHEDULE = frozenset(
    [
        "items",
        "next_cursor",
        "schedule",
        "project_id",
        "project_name",
        "cron",
        "disabled",
        "force_exec",
        "max_retries",
        "retry_delay_seconds",
        "retry_backoff",
        "retry_max_delay_seconds",
        "task_id",
        "next_run_time",
        "last_run_time",
        "last_run_status",
        "last_run_task_id",
        "recent_runs",
        "latest_run_chain",
        "run_id",
        "state",
        "attempt_number",
        "max_attempts",
        "current_task_id",
        "next_retry_at",
        "queued_at",
        "started_at",
        "finished_at",
        "status",
        "is_retry",
        "schedule_run_id",
        "success",
    ]
)
_CATALOG = frozenset(
    [
        "items",
        "next_cursor",
        "id",
        "locator",
        "kind",
        "freshness",
        "schema_synced_at",
        "field_count",
        "reader_count",
        "writer_count",
        "updated_at",
        "created_at",
        "connection_ids",
        "fields",
        "name",
        "dtype",
        "nullable",
        "ordinal",
        "primary_key",
        "status",
        "project_id",
        "project_name",
        "node_id",
        "node_name",
        "direction",
        "resolved_via",
        "graph_revision",
        "dataset_id",
        "field_id",
        "field_name",
        "column",
        "available_ports",
        "port",
        "groups",
        "rows",
        "occurrences",
        "depth",
        "depends_on",
        "deps",
        "deps_unknown",
        "gaps",
        "targets",
        "steps",
        "role",
        "root",
        "start",
        "ref",
        "is_override",
        "is_refinement",
        "is_rename",
        "lineage_available",
        "node_count",
        "override_count",
        "op",
        "origin",
        "origin_field_name",
        "origin_node_name",
        "scope",
        "truncated",
        "unresolved_ports",
        "renamed_from",
        "description_provenance",
        "description_updated_at",
        "success",
        "refreshed",
    ]
)
_DDL = frozenset(
    [
        "success",
        "column_comments_supported",
        "columns",
        "effective_column_mapping",
        "source_name",
        "requested_target_name",
        "effective_target_name",
        "db_name",
        "source_dtype",
        "db_dtype",
        "dtype",
        "nullable",
        "source_nullable",
        "db_nullable",
        "status",
        "suggested_action",
        "action",
        "column_name",
        "target_name",
        "applied_actions",
        "diagnostics",
        "code",
        "severity",
        "table_metadata",
        "name",
        "primary_key",
        "indexed",
        "ordinal",
    ]
)
_PARTITION = frozenset(
    [
        "relation",
        "mode",
        "dialect",
        "statistics",
        "name",
        "value_kind",
        "indexed",
        "available",
        "estimated",
        "sizing",
        "target_npartitions",
        "max_rows_per_partition",
        "max_partitions",
        "recommendations",
        "rank",
        "partition_col",
        "strategy",
        "partition_grouping",
        "buckets",
        "granularity",
        "npartitions",
        "granularity_option",
        "excluded",
    ]
)
_EXTENSIONS = frozenset(
    [
        "items",
        "name",
        "is_installed",
        "is_enabled",
        "deps_status",
        "ready",
        "has_error",
        "current_version",
        "recommended_version",
        "catalog_versions",
        "version",
        "channel",
        "operation",
        "dvt_version",
        "compatible",
        "offline_ready",
        "has_wheelhouse",
        "bundled_wheels_count",
        "package_id",
        "upload_id",
        "received_bytes",
    ]
)
_LAYOUT = frozenset(
    [
        "dry_run",
        "moved_node_ids",
        "moved_subgraph_ids",
        "changes_count",
        "bounds",
        "x",
        "y",
        "width",
        "height",
        "graph_revision",
        "graph_etag",
    ]
)

_METADATA = {
    **dict.fromkeys(
        (
            "list_project_schedules",
            "get_project_schedule",
            "set_project_schedule",
            "update_project_schedule",
            "set_project_schedule_enabled",
        ),
        _SCHEDULE,
    ),
    **dict.fromkeys(
        (
            "search_datasets",
            "get_dataset",
            "get_dataset_usage",
            "set_dataset_description",
            "refresh_dataset",
            "confirm_field_rename",
            "get_node_fields",
            "explain_field",
            "get_field_dependents",
            "get_project_columns",
            "set_node_column_description",
        ),
        _CATALOG,
    ),
    **dict.fromkeys(
        (
            "create_database",
            "create_table",
            "create_schema",
            "resolve_write_columns",
            "apply_table_column_actions",
        ),
        _DDL,
    ),
    **dict.fromkeys(
        (
            "list_extensions",
            "sync_extensions",
            "install_extension",
            "update_extension",
            "preview_extension_package",
            "install_extension_package",
            "set_extension_enabled",
            "uninstall_extension",
        ),
        _EXTENSIONS,
    ),
    "suggest_read_partitioning": _PARTITION,
    "auto_layout_project": _LAYOUT,
    "list_skills": frozenset({"skills", "id", "version", "source", "documents", "path", "chars"}),
}


def _metadata(value: Any, keys: frozenset[str]) -> Any:
    if isinstance(value, list):
        return [_metadata(item, keys) for item in value]
    if isinstance(value, dict):
        return {
            key: safe_dtype(item)
            if key.endswith("dtype") and isinstance(item, str)
            else _metadata(item, keys)
            for key, item in value.items()
            if key in keys and (key != "relation" or isinstance(item, dict))
        }
    return value


def _query(result: Payload) -> Payload:
    # Some drivers return literal expressions, including parameter values, as headers.
    columns = result["columns"]
    names = {
        key: key if re.fullmatch(r"[^\W\d]\w{0,127}", key) else f"column_{i}"
        for i, key in enumerate(columns, 1)
    }
    if len(set(names.values())) != len(names):
        names = {key: f"column_{i}" for i, key in enumerate(columns, 1)}
    return {
        **_fields(result, "truncated", "max_rows"),
        "columns": [names[column] for column in columns],
        "rows": [{names[k]: v for k, v in row.items()} for row in _Samples().rows(result["rows"])],
    }


def _project(name: str, result: Payload, arguments: Payload) -> Payload:  # noqa: PLR0911
    if name == "query_database_readonly":
        return _query(result)
    if name == "preview_storage_file":
        return _preview(result)
    if name == "get_master_form":
        return {
            **_form(result, arguments),
            "sample_rows": _Samples().rows(result["sample_rows"]),
        }
    if name == "get_task_logs":
        return _logs(result)
    if name in {"get_task", "wait_task", "cancel_task"}:
        return _task(result, all_nodes=True)
    if name == "search_nodes":
        return {
            "items": [
                _fields(item, "name", "category", "input_types", "output_types", "extension_name")
                for item in result["items"]
            ]
        }
    # These are published agent instructions and node contracts, not project data.
    if name == "get_skill":
        return {"content": redact_log_message(result["content"])}
    if name == "get_node_definition":
        return _fields(
            result,
            "name",
            "category",
            "extension_name",
            "input_definitions",
            "output_definitions",
            "description",
            "documentation",
        )
    if name in _METADATA:
        return _metadata(result, _METADATA[name])
    if name in DESIGN_TOOLS:
        return _project_result(name, result, arguments)
    raise ValueError("Missing MCP response projection")


def anonymized_result(name: str, result: Payload, arguments: Payload) -> Payload:
    return {"access_mode": "anonymized", **_project(name, result, arguments)}
