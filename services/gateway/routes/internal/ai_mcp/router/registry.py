"""Tool registration: handler, injected dependencies and existing call policies."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from src.utils.permissions import ModulePermission

from .. import (
    catalog,
    context,
    data,
    ddl,
    ddl_columns,
    extensions,
    graph,
    master_forms,
    partitioning,
    projects,
    schedules,
    skills,
    tasks,
)
from ..errors import AIMCPHTTPError

ToolHandler = Callable[..., Awaitable[dict[str, Any]]]
Dependency = Literal["session", "redis", "orchestrator"]
CommitPolicy = Literal["never", "always", "unless_dry_run"]
ValidationErrorCode = Literal["INVALID_ARGUMENTS", "GRAPH_VALIDATION_FAILED"]


@dataclass(frozen=True)
class Tool:
    permission: ModulePermission
    handler: ToolHandler
    dependencies: tuple[Dependency, ...] = ()
    reject_reserved_arguments: bool = False
    check_signature: bool = False
    validation_error_code: ValidationErrorCode = "GRAPH_VALIDATION_FAILED"
    commit: CommitPolicy = "never"

    def should_commit(self, arguments: dict[str, Any]) -> bool:
        return self.commit == "always" or (
            self.commit == "unless_dry_run" and not arguments.get("dry_run", True)
        )


def _extension_tool(handler: ToolHandler) -> Tool:
    return Tool(
        ModulePermission.SYSTEM,
        handler,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
    )


# Policies intentionally preserve existing differences between tool contracts.
# Tools whose use cases own their transaction do not request a router commit.
TOOLS: dict[str, Tool] = {
    "list_projects": Tool(ModulePermission.PROJECTS, context.list_projects, ("session",)),
    "get_project": Tool(ModulePermission.PROJECTS, context.get_project, ("session",)),
    "search_nodes": Tool(ModulePermission.PROJECTS, context.search_nodes, ("session",)),
    "get_node_definition": Tool(ModulePermission.PROJECTS, context.get_node_definition, ("session",)),
    "list_extensions": _extension_tool(extensions.list_extensions),
    "sync_extensions": _extension_tool(extensions.sync_extensions),
    "install_extension": _extension_tool(extensions.install_extension),
    "update_extension": _extension_tool(extensions.update_extension),
    "preview_extension_package": _extension_tool(extensions.preview_extension_package),
    "install_extension_package": _extension_tool(extensions.install_extension_package),
    "set_extension_enabled": _extension_tool(extensions.set_extension_enabled),
    "uninstall_extension": _extension_tool(extensions.uninstall_extension),
    "list_skills": Tool(
        ModulePermission.MCP,
        skills.list_skills,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
    ),
    "get_skill": Tool(
        ModulePermission.MCP,
        skills.get_skill,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
    ),
    "create_project": Tool(
        ModulePermission.PROJECTS,
        projects.create_project,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
    ),
    "list_project_schedules": Tool(
        ModulePermission.SCHEDULES,
        schedules.list_project_schedules,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
    ),
    "get_project_schedule": Tool(
        ModulePermission.SCHEDULES,
        schedules.get_project_schedule,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
    ),
    "preview_project_schedule": Tool(
        ModulePermission.SCHEDULES,
        schedules.preview_project_schedule,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
    ),
    "set_project_schedule": Tool(
        ModulePermission.SCHEDULES,
        schedules.set_project_schedule,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
    ),
    "update_project_schedule": Tool(
        ModulePermission.SCHEDULES,
        schedules.update_project_schedule,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
    ),
    "set_project_schedule_enabled": Tool(
        ModulePermission.SCHEDULES,
        schedules.set_project_schedule_enabled,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
    ),
    "get_project_graph": Tool(
        ModulePermission.PROJECTS,
        graph.get_project_graph,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
    ),
    "validate_graph_changes": Tool(
        ModulePermission.PROJECTS,
        graph.validate_graph_changes,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
    ),
    "apply_graph_changes": Tool(
        ModulePermission.PROJECTS,
        graph.apply_graph_changes,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        commit="always",
    ),
    "auto_layout_project": Tool(
        ModulePermission.PROJECTS,
        graph.auto_layout_project,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        commit="unless_dry_run",
    ),
    "list_connections": Tool(ModulePermission.CONNECTIONS, data.list_connections, ("session",)),
    "get_connection": Tool(ModulePermission.CONNECTIONS, data.get_connection, ("session",)),
    "list_master_forms": Tool(
        ModulePermission.MASTER_FORMS,
        master_forms.list_master_forms,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
    ),
    "get_master_form": Tool(
        ModulePermission.MASTER_FORMS,
        master_forms.get_master_form,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
    ),
    "browse_database": Tool(ModulePermission.CONNECTIONS, data.browse_database, ("redis",)),
    "get_database_table": Tool(ModulePermission.CONNECTIONS, data.get_database_table, ("redis",)),
    "query_database_readonly": Tool(ModulePermission.CONNECTIONS, data.query_database_readonly),
    "suggest_read_partitioning": Tool(
        ModulePermission.CONNECTIONS,
        partitioning.suggest_read_partitioning, reject_reserved_arguments=True
    ),
    "list_storage": Tool(ModulePermission.STORAGE, data.list_storage, ("session",)),
    "preview_storage_file": Tool(ModulePermission.STORAGE, data.preview_storage_file, ("session",)),
    "create_database": Tool(ModulePermission.CONNECTIONS, ddl.create_database, ("redis",)),
    "create_schema": Tool(ModulePermission.CONNECTIONS, ddl.create_schema, ("redis",)),
    "create_table": Tool(ModulePermission.CONNECTIONS, ddl.create_table, ("redis",)),
    "resolve_write_columns": Tool(
        ModulePermission.CONNECTIONS,
        ddl_columns.resolve_write_columns, reject_reserved_arguments=True
    ),
    "apply_table_column_actions": Tool(
        ModulePermission.CONNECTIONS,
        ddl_columns.apply_table_column_actions,
        ("redis",),
        reject_reserved_arguments=True,
    ),
    "search_datasets": Tool(
        ModulePermission.DATA_CATALOG,
        catalog.search_datasets,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
        commit="always",
    ),
    "get_dataset": Tool(
        ModulePermission.DATA_CATALOG,
        catalog.get_dataset,
        ("session", "redis"),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
        commit="always",
    ),
    "get_dataset_usage": Tool(
        ModulePermission.DATA_CATALOG,
        catalog.get_dataset_usage,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
        commit="always",
    ),
    "set_dataset_description": Tool(
        ModulePermission.DATA_CATALOG,
        catalog.set_dataset_description,
        ("session",),
        reject_reserved_arguments=True,
        validation_error_code="INVALID_ARGUMENTS",
        commit="always",
    ),
    "refresh_dataset": Tool(
        ModulePermission.DATA_CATALOG,
        catalog.refresh_dataset,
        ("session", "redis"),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
        commit="always",
    ),
    "confirm_field_rename": Tool(
        ModulePermission.DATA_CATALOG,
        catalog.confirm_field_rename,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
        commit="always",
    ),
    "get_node_fields": Tool(
        ModulePermission.DATA_CATALOG,
        catalog.get_node_fields,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
        commit="always",
    ),
    "explain_field": Tool(
        ModulePermission.DATA_CATALOG,
        catalog.explain_field,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
        commit="always",
    ),
    "get_field_dependents": Tool(
        ModulePermission.DATA_CATALOG,
        catalog.get_field_dependents,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
        commit="always",
    ),
    "get_project_columns": Tool(
        ModulePermission.DATA_CATALOG,
        catalog.get_project_columns,
        ("session",),
        reject_reserved_arguments=True,
        check_signature=True,
        validation_error_code="INVALID_ARGUMENTS",
        commit="always",
    ),
    "set_node_column_description": Tool(
        ModulePermission.DATA_CATALOG,
        catalog.set_node_column_description,
        ("session",),
        reject_reserved_arguments=True,
        validation_error_code="INVALID_ARGUMENTS",
        commit="always",
    ),
    "run_project": Tool(ModulePermission.PROJECTS, tasks.run_project, ("session",), commit="always"),
    "get_task": Tool(ModulePermission.PROJECTS, tasks.get_task, ("session",)),
    "wait_task": Tool(ModulePermission.PROJECTS, tasks.wait_task, ("session",)),
    "get_task_logs": Tool(ModulePermission.PROJECTS, tasks.get_task_logs, ("session",)),
    "cancel_task": Tool(ModulePermission.PROJECTS, tasks.cancel_task, ("session", "orchestrator"), commit="always"),
}


def get_tool(name: str) -> Tool:
    tool = TOOLS.get(name)
    if tool is None:
        raise AIMCPHTTPError(404, "NODE_NOT_AVAILABLE", "MCP tool is not available.")
    return tool
