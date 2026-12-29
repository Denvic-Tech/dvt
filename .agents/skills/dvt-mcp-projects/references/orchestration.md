# Several projects and schedules

Read this when work spans several projects with `ExecuteProject`, or when you create, change or disable a schedule.

## When to split into child projects

Split a large ETL into child projects when a part has its own source or target and is worth rerunning or diagnosing alone (for example one project per source system). Keep steps that share intermediate DataFrames in one project: `ExecuteProject` returns no data, so children exchange data only through tables or files.

## Head project

Creating a head project creates a new project: propose it and get the user's yes, unless the user asked for one.

1. Build each child first (build-graph.md). Run a child you built in this task alone to `SUCCESS`. Run an existing child only as run-and-verify.md (Run, step 1) allows; otherwise take its usual result and duration from the user.
2. Create a new child in a sibling's `folder_id` from `list_projects`. Existing projects cannot be moved through MCP.
3. In the head project add one `ExecuteProject` per child, with `target_project_id` from `list_projects` and a display name naming the stage.
4. Order stages with `signal_out` → `signal_in` edges. Only a waiting node (`wait_for_completion=true`) gives a real order: otherwise `signal_out` fires once the child is started. A node with several incoming signal edges runs only when all are active, so independent branches can merge.
5. Set `timeout_sec` above the child's normal duration: `started_at` to `finished_at` of its run from step 1 in `get_task`. For a child you did not run, use the duration from the user (MCP cannot list tasks). Choose `cancel_on_timeout` by the child's side effects.
6. Run the head project; a failed stage names its child task (run-and-verify.md, Diagnose).

## Worker capacity

A waiting `ExecuteProject` keeps its parent's worker slot busy while the child runs on another worker; the `ExecuteProject` documentation gives the exact rule. One running head project holds one slot however many children it waits for, and its children run on the remaining workers, one per free worker. MCP cannot see how many workers are alive, so ask the user before you design waits.

| Workers | Design |
|---|---|
| one | A waiting `ExecuteProject` fails. Offer the user: add a worker; rebuild the dependent steps as one project (a larger change: agree first); or separate schedules with time gaps, which give no ordering guarantee and do not stop later stages after a failure. Children that do not depend on each other may be started without waiting, in no guaranteed order. |
| two or more | Parallel waiting branches in one head are fine; with two workers their children run one after another. Each further waiting level holds one more slot: a child that waits for a grandchild needs a third worker. Head projects running at the same time each hold a slot and compete for the rest. |

`NESTED_WAIT_CAPACITY_LOST` means a worker disappeared while a parent was waiting.

## Schedules

1. Schedule the head project, not its children; a child with its own schedule as well runs twice. Read `get_project_schedule` of each child first; if one has an enabled schedule, tell the user and propose disabling it.
2. Confirm the intended IANA zone. Use `preview_project_schedule` with the local five-field cron and zone, review next times and daylight-saving exceptions, and pass the returned preview token and zone to the write. Include the current row version on changes. Re-read on conflict. Legacy schedules use UTC. If the server lacks support for named zones, explain this limitation before using UTC.
3. Set `max_retries` above 0 only if a whole rerun is safe: targets written with `upsert` or `truncate`, and repeatable external calls.
4. A scheduled run and a run you queue replace each other while still queued (run-and-verify.md, Run): do not queue a manual run just before the scheduled time.
