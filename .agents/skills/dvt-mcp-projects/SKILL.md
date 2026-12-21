---
name: dvt-mcp-projects
description: "Guides building, changing, running and verifying DVT visual ETL projects through the DVT MCP server: graph patches, node choice, reader partitioning, database write targets, run diagnosis, multi-project orchestration and schedules, Data Catalog lineage and descriptions, code nodes and variables, and incremental loads. Use it before the first graph, schedule or DDL change or project run in a session, and when a run fails or hangs or a question asks who reads or writes a table. Not for single read-only lookups that one tool answers, DVT backend development, or setting up the MCP connection."
metadata:
  version: "1.1.1"
---

# DVT projects through MCP

Tools named here belong to the DVT MCP server (`dvt_ai_mcp`); clients may prefix them. Server instructions, tool descriptions and node documentation (`get_node_definition`) stay authoritative; this skill adds cross-tool procedures.

Terms: an **edge** links two nodes (`add_connections`, `delete_connection_ids`); a **connection** is a stored data-source connection (`list_connections`, `connection_ref`).

## What MCP cannot do

Use the DVT UI to rename, update or delete a project, list, create or move folders, create or
change project variables, create, edit or delete subgraphs, delete a schedule, create or edit
connections, write SQL beyond the DDL tools, or write or upload general data files.
MCP can create projects in an existing `folder_id` and disable
schedules. It cannot hard-stop a run (`cancel_task` is cooperative), run in metadata-only mode,
list a project's tasks, or report how many workers are alive.

Create or edit Master Forms and their rows in the DVT UI. Use `list_master_forms` and
`get_master_form` to discover and inspect forms, then `ReadMasterForm` to read them in a graph.

## Extension nodes

An unavailable node alone does not authorize an instance-wide extension change. When the user
requests one, use a superadmin token covering all projects and connections. Use `sync_extensions`
to select an exact marketplace name for `install_extension` or `update_extension`. For a trusted
local `.dvtx`, check the identity, operation and offline readiness from `preview_extension_package`
before `install_extension_package`. Check `list_extensions` for `ready=true`, then repeat
`search_nodes`. Use `set_extension_enabled` to disable and `uninstall_extension` to remove.
Keep stored data unless the user explicitly requested erasure.

## Routing

| Load | When |
|---|---|
| [build-graph.md](references/build-graph.md) | before creating a project, adding, replacing, rewiring or deleting nodes or edges, or changing inputs of existing nodes |
| [pipeline-design.md](references/pipeline-design.md) | when choosing nodes to read, filter, join, aggregate, union or compare data, or a reader's partitioning |
| [write-targets.md](references/write-targets.md) | before configuring a database writer for a new or changed target, or before any DDL tool call |
| [run-and-verify.md](references/run-and-verify.md) | before a run; when a run fails, hangs or is cancelled; before reporting a result |
| [orchestration.md](references/orchestration.md) | when work spans several projects (`ExecuteProject`), or you create, change or disable a schedule |
| [data-catalog.md](references/data-catalog.md) | who reads or writes a table, impact of a source column change, column lineage, table or column descriptions |
| [code-and-variables.md](references/code-and-variables.md) | before adding or changing `ExecutePython`, `DataFrameExecCode`, `ExecuteSQL` or `HTTPRequest`; when values pass between nodes or runs |
| [incremental-loads.md](references/incremental-loads.md) | loading history in date windows, or an incremental load with a watermark |

## Gotchas

- An existing node you did not touch can block every patch (unavailable type, missing input, inaccessible connection). With the user's agreement, repair it in the same patch: build-graph.md.
- An `ExecutePython`, `DataFrameExecCode` or `ExecuteSQL` node listed in `add_nodes` or `update_nodes` needs a non-empty node comment, even for an unrelated edit; one the patch does not list is not checked.
- An expression may reference only a project variable that already exists, and MCP cannot create one: have the user add it in the UI before you apply the patch.
- Do not queue two runs of the same project back to back (for example a `target_node_ids` run and then a full run): the newer run replaces the older one while it is still queued, whoever started either (you, the UI, a schedule).
- A waiting `ExecuteProject` needs another live worker: orchestration.md.
- A missing table answers `CONNECTION_NOT_FOUND_OR_DENIED`, like a missing permission: check the name with `browse_database` first.
- The Data Catalog lists `ExecuteSQL` as a reader even when its SQL writes.
