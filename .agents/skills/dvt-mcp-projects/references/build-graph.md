# Building and changing a graph

Read this before you create a project, add, replace, rewire or delete nodes or edges, or change inputs of existing nodes.

## Procedure

1. Identify the project as the server instructions require. For a new project call `create_project`; to place it beside related projects, take `folder_id` from one of them in `list_projects`.
2. Read every page of `get_project_graph` until `next_cursor` is null.
3. If the graph has nodes, call `validate_graph_changes` with an empty patch `{}`. Any error it returns already blocks every patch: follow "Repairing an existing graph" before you plan your change.
4. Find sources and targets: `list_connections` (`kind`, `type` and `capabilities` tell which tools and `GetExist*Connection` node fit), `browse_database` down to the table, then `get_database_table` for columns and comments. Other projects' use of that table: data-catalog.md.
5. Choose node types (pipeline-design.md), then read `get_node_definition` for each new type.
6. Build the whole change as one patch. Give every new node a display name and a comment with the decisions and evidence behind its settings.
7. If the change adds or retargets a database writer, prepare the target table first: write-targets.md.
8. Call `apply_graph_changes`. On `GRAPH_VALIDATION_FAILED` fix every entry of `details.errors` (table below) and apply again; nothing was saved.
9. Fix `MISSING_DISPLAY_NAME` and `MISSING_COMMENT` warnings on nodes you added; code node warnings: code-and-variables.md.
10. Keep `node_ids_by_ref` and the new tokens for the next patch and for `run_project`. Then run: run-and-verify.md.

Every node of the resulting graph must be valid, so a step that leaves a required input empty cannot be saved. Build in one patch, or in steps that are each complete.

## Repairing an existing graph

An error entry with `node_id` (not `node_ref`) is on an existing node. Repairs beyond the requested change need the user's agreement: list each blocker with the fix you propose, then put the agreed fixes into the same patch as your change.

| Error on an existing node | Repair in the same patch |
|---|---|
| `NODE_NOT_AVAILABLE` | Change `node_type` in `update_nodes` to an available type found with `search_nodes`, and set to null every input the new type does not have; or delete the node. If the type belongs to an extension, ask the user whether to make the extension ready instead. |
| `REQUIRED_INPUT_MISSING`, `INVALID_CONSTANT`, `INVALID_EXPRESSION` | Set the input as its `get_node_definition` schema requires, or add the missing edge. |
| `CONNECTION_NOT_FOUND_OR_DENIED` | The token cannot use that connection. Ask the user to widen the token's scope; do not swap the connection without agreement. |
| `UNKNOWN_SOURCE_OUTPUT`, `UNKNOWN_TARGET_INPUT` | Delete the edge (`delete_connection_ids`) and add one between existing ports. |

`auto_layout_project` does not validate, so it works on such a graph without a repair.

## Edit patterns

- **Insert a node into an edge**: delete the old edge and add the two new edges in the same patch; otherwise the downstream input keeps the old edge as well.
- **Replace a node by another type**: prefer `update_nodes.node_type` on the existing node when its ports keep the same names. The node keeps its ID, edges and node column descriptions; deleting it would drop them.
- **Remove a node**: deleting it removes its edges. Then reconnect or remove the downstream nodes that lose a required input.
- **Concurrent change**: on `GRAPH_REVISION_CONFLICT` or `GRAPH_ETAG_CONFLICT` re-read all pages; if the other change touched your nodes, show it to the user before rebuilding the patch.
- **Tidy the layout only**: `auto_layout_project`, preview first.

## Validation errors

`GRAPH_VALIDATION_FAILED` carries `details.errors`; each entry names a node by `node_ref` (new) or `node_id` (existing), and an edge of the patch by `connection_index`.

| Code | Action |
|---|---|
| `REQUIRED_INPUT_MISSING` | Set the input or add the edge into it. `ReadTableFromDBV3` also demands explicit `columns` and `partition_col`. |
| `UNKNOWN_INPUT` | The type has no such input: remove it (null in `update_nodes`), typically after a `node_type` change. |
| `INVALID_CONSTANT`, `INVALID_EXPRESSION`, `EXPRESSION_NOT_ALLOWED` | Fix the value from the input schema and the message; for expressions see the `InputValue` description. |
| `NODE_NOT_AVAILABLE` | Choose a type that `search_nodes` returns, or repair an existing node (above). |
| `UNKNOWN_SOURCE_OUTPUT`, `UNKNOWN_TARGET_INPUT` | Use port names from `get_node_definition`. |
| `CONNECTION_NODE_REQUIRED` | Add an edge from the matching `GetExist*Connection` node's `connection` output. |
| `UNRESOLVED_CONNECTION_REFERENCE` | Set the connection node's `connection_id` input to `{"kind": "connection_ref", "connection_id": "<id>"}`, not an expression. |
| `CONNECTION_NOT_FOUND_OR_DENIED` | Use a connection that `list_connections` returns for this token. |
| `GENERIC_CODE_COMMENT_REQUIRED` | Add a node comment that justifies the code node. |
| `PIPELINE_INVALID` | Read `validation` in the entry: usually a cycle or incompatible edge types. |
| `PIPELINE_EMPTY` | A patch may not delete every node. |
| `DUPLICATE_NODE_REF`, `UNKNOWN_NODE_REF` | Make refs unique; reference only refs defined in this patch. |
| `UNKNOWN_NODE`, `UNKNOWN_CONNECTION`, `UNKNOWN_CONNECTION_NODE`, `UNKNOWN_SUBGRAPH` | An ID is stale or deleted in this patch: re-read the graph. |
| `INVALID_INPUT` | The input value has the wrong shape for `InputValue`. |

`GRAPH_LAYOUT_FAILED` also saves nothing; report its message to the user.
