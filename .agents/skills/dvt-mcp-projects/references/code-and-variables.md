# Code nodes and variables

Read this before you add or change `ExecutePython`, `DataFrameExecCode`, `ExecuteSQL` or `HTTPRequest`, or when values must pass between nodes or runs.

## When code is justified

1. Search with `search_nodes` for the operation in a few words and read the candidates' definitions.
2. Use code only when no available node, and no short chain of nodes, does the step. Typical justified cases: an API that pages its results (`HTTPRequest` makes one request), parsing no node offers, a deduplication rule no aggregate expresses.
3. Choose the narrowest node:

| Need | Node |
|---|---|
| Transform one DataFrame | `DataFrameExecCode` |
| JSON in or out, several requests, other Python work | `ExecutePython` |
| Read with source-side SQL | `ReadQueryFromDBV3` (partitioned; not a generic code node) |
| Change the database during the run | `ExecuteSQL`; a result it returns arrives as one pandas partition |

4. Write the reason into the node comment: which searches found nothing suitable. A code node listed in `add_nodes` or `update_nodes` needs that comment; one the patch does not list is not checked, even when an edge next to it changes.
5. After applying, act on `warnings`. `GENERIC_CODE_NODE` marks every code node and is acceptable with the justifying comment. `CODE_NODE_EAGER_DASK` points at eager Dask calls: fix them by the node documentation's Dask rules. `GENERIC_CODE_HEAVY_GRAPH` means code nodes make up at least half of the graph: look again for specialized nodes.

## Values between nodes and runs

| Scope | Mechanism |
|---|---|
| A setting kept for every run (base URL, API page size) | A project variable. `get_project` reads them; MCP cannot create or change them: give the user the name, type and value to add in the UI. |
| One run | `runtime_variables` of `run_project`. They override project variables for that run, but an expression that names a project variable the project lacks still fails validation. |
| Node to node within a run | An edge from `output_variables` to the consumer's `input_variables`, then an expression `input_variables.<name>`, which yields the value itself. |
| Parent to child project | `ExecuteProject` forwards variables as its documentation describes. |

Producers of variables: `ReadVariablesFromDB` (a database value without loading a table), `DataFrameSelectVariables` (an aggregate of a DataFrame already in the graph), `ExecuteSQL` with a one-row result, and code nodes. To store values, turn them into a row with `ConvertVariablesToDataFrame` and write it.

The `InputValue` description owns expression syntax (`single` or `template`, project variable references). A constant is never evaluated: `{{ ... }}` inside a constant stays plain text.

## External side effects

Side effects come from `HTTPRequest` with a writing method, `ExecuteSQL` that changes data, and code nodes that call services or write.

- Every rerun repeats them: a manual rerun, a schedule retry, and a `target_node_ids` run whose targets lie downstream of them.
- Make them safe to repeat: write by key (`upsert`), store the IDs of objects created elsewhere and skip them on the next run, and change a final status only after every earlier step succeeded.
- On partial success keep processing independent records, collect failures by ID and report both counts.
- After a timeout or error, check the external system's state before any retry.
- Do not run two side-effecting runs of the same project at the same time; there is no transaction across systems.
