# Running, diagnosing and verifying

Read this before a run, when a run fails, hangs or is cancelled, and before you report a result.

## Run

1. Before running a project you did not build in this session, check what a run writes or calls (writer modes, `HTTPRequest`, `ExecuteSQL`, code nodes). If it is safe to repeat (writers in `truncate` or `upsert` mode, no external side effects), run it without asking: a run is part of finishing the task. Otherwise ask the user first, or leave the graph saved and not run and report it that way.
2. Run the whole project by default. `target_node_ids` runs those nodes and everything upstream for real, writers and external calls included; use it to check one branch, then run the whole project for the final result.
3. Queue the next run of the same project only after the previous one has left `QUEUED` (the `run_project` description explains why), counting runs from the UI or a schedule.
4. A long `RUNNING` is normal; a timeout on your side does not stop the task.
5. A run that stays `QUEUED` is waiting for a free worker. MCP cannot see the queue: tell the user, and do not queue another run.
6. Stop a wrong run with `cancel_task`, then wait until it is terminal; work it already did stays done.

## Diagnose

1. Read `status`, `message`, `termination_reason`, `termination_detail` (`mechanism`, `scope`, `memory_bytes`, `memory_limit_bytes`) and `memory_peak_bytes` from `wait_task` or `get_task`.
2. If `termination_reason` is set, act on it (next section).
3. Otherwise read `get_task_logs` with `level` `ERROR`, then `CRITICAL`, then the entries around them without a level, and identify the failing node from the messages.
4. If the failing node is an `ExecuteProject`, its error names the child task: read that task with `get_task_logs`, passing the child project's ID.
5. Fix the smallest cause, apply, run and wait again. Before rerunning a run that failed after writing (append mode, external calls), check the target: the rerun can duplicate rows.

## Termination reasons

| `termination_reason` | Status | Action |
|---|---|---|
| `OOM_GUARD` | `ERROR` | The run ran out of memory: follow "Out of memory" below. |
| `WORKER_LOST` | `ERROR` | The execution process or its container died and no memory kill was recorded. Check partial effects in the targets, then rerun once. If it repeats, follow "Out of memory" and report the task ID to the administrator. |
| `NESTED_WAIT_CAPACITY_LOST` | `ERROR` | A waiting `ExecuteProject` lost the spare worker it needed: orchestration.md. Rerun when workers are back. |
| `SUPERSEDED_BY_NEWER_EXECUTION` | `CANCELLED` | The run never started. Follow the newer run if you queued it; otherwise tell the user a UI or scheduled run replaced it. |
| `USER_STOP`, `USER_HARD_STOP` | `CANCELLED` | Someone stopped it. Ask before rerunning. |

## Out of memory

1. Compare `termination_detail.memory_bytes` with `memory_limit_bytes`; `memory_peak_bytes` on the task is the worker's peak. `scope` `container` means this worker's limit; `host` means the whole machine, so also tell the user that other workloads compete for memory.
2. Cut the reader's `columns` to what the pipeline uses.
3. Call `suggest_read_partitioning` again with those `read_columns` and a lower `max_rows_per_partition` (for example half), and apply its answer.
4. Look for nodes whose documentation says they hold the whole result in memory (for example `SaveExcel`, `ExecuteSQL`), and for eager computation in code nodes.
5. Rerun and compare `memory_peak_bytes` with the failed run.
6. After two failed attempts stop and report the numbers: the worker memory limit is the administrator's setting.

## Other tool errors

A failed call returns `{"error": {"code", "message", "details"}}`. Graph validation codes are in build-graph.md.

| Code | Action |
|---|---|
| `SCOPE_DENIED` from `run_project` | A connection input is dynamic or unresolved (`details.inputs`). Set the connection node's `connection_id` to a `connection_ref` (build-graph.md, `UNRESOLVED_CONNECTION_REFERENCE`), or ask the user to run the project in the UI. |
| `SCOPE_DENIED` elsewhere, `*_NOT_FOUND_OR_DENIED` | The token or role lacks the right, or the ID is wrong: rediscover the ID with a list or search tool, otherwise ask the user. |
| `GATEWAY_TIMEOUT` on `run_project` | A run may be queued, and MCP cannot list tasks: ask the user to check in the UI; queue again only if a duplicate run is harmless. |
| `GATEWAY_UNAVAILABLE`, `SCHEDULER_UNAVAILABLE` | A service is down: retry later. After a mutation, re-read the state first. |
| `TOKEN_EXPIRED`, `TOKEN_REVOKED`, `AUTH_INVALID`, or HTTP 401 | The MCP token no longer works. Stop and ask the user for a new connection. |
| `UNSAFE_SQL`, `QUERY_TIMEOUT`, `RESULT_TOO_LARGE` | Send one read-only `SELECT` or `WITH`; narrow it with aggregates, filters, fewer columns or a lower `max_rows`. |
| `STORAGE_PREVIEW_UNSUPPORTED` | Check the file with `list_storage` instead. |

## Verify

A `SUCCESS` status does not prove the result. Check the target separately:

- **Database table**: `query_database_readonly` for `COUNT(*)`, `MIN` and `MAX` of the key or load date, nulls in key columns and duplicates on the business key. Compare with the source count when the pipeline should keep every row, and with the count before the run for an append.
- **File**: `list_storage` on its folder (`size`; `last_modified` after the task's `started_at`), then `preview_storage_file`.

## Done and report

Done means: the exact `project_id`; the graph saved (the apply result lists the new node IDs); a terminal `SUCCESS` of a run that included the changed nodes, of the whole project when the task asks for the final result; the target verified as above; assumptions and unverified steps named. If the user asked only to prepare the graph, or a run needs a yes you do not have (Run, step 1), report it as saved and not run.

Report: project and changed nodes (names and IDs), task ID and status, target with the verification numbers, assumptions, side effects (DDL, external calls), and what the user must still do in the UI.
