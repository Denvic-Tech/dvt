# Incremental loads

Read this when you load history from a source in date windows, or build an incremental load with a watermark read from the target table.

The pattern fits any source node that filters by a change date (database query, API request, extension node); its documentation tells which inputs filter and whether bounds are inclusive.

## 1. Choose the change field

Verify one change-date field before you build anything:

1. It exists in the source and is updated by every change you must capture. Ask the user, or change a test record and read it again.
2. Note its exact name in the source node's output (`get_node_fields` after a first run, or the documentation) and in the target table (`get_database_table`); they may differ.
3. It has a date or timestamp type in the target.

Never copy the field name from another entity or project. Without a reliable field, invent no watermark: reload by windows or compare in full on a schedule, and agree with the user how deletions are detected.

## 2. Prepare the target

For a source that is not a database, first learn its columns: get the response shape from the user (documentation or a sample), or build and run only the source part (for example `HTTPRequest`, then `JsonToDataFrame`, no writer) and read its columns with `get_node_fields`. Then create the target and add the watermark and the writer. How the request authenticates must come from the user, as a project variable they create or an `auth` value they give; never search for or invent a secret.

Create the target table before the first run (write-targets.md) with the stable ID and the change field. The writer upserts on the stable ID, so rows delivered twice replace themselves.

## 3. Load history in windows

When one full load fails or times out:

1. Ask the user to add two project variables for the window bounds (MCP cannot create them), and reference them in the source node's date filter inputs. If the user cannot add them, change constant bounds with one patch per window instead.
2. Start with windows of one to two months; halve the window after a failure.
3. For each window: `run_project` with the bounds in `runtime_variables`, wait for `SUCCESS`, then check with `query_database_readonly` that the target holds rows with change dates inside the window, and compare counts with the source where it can be counted.
4. After a failed window, read the logs and check what it wrote before repeating it; upsert makes the repeat safe.
5. Let adjacent windows meet or overlap, never leave a gap: overlap is absorbed by the upsert.
6. Switch to the incremental graph only when every window is loaded and verified.

A source that filters only by a lower bound cannot be windowed. Run it once from the history start; if that fails (timeout, memory), stop and agree an alternative with the user: a bulk export, or an endpoint with paging or an upper bound.

## 4. Incremental load with a watermark

Graph: `GetExistDBConnection` feeds `ReadVariablesFromDB` and the writer; `ReadVariablesFromDB.output_variables` feeds the source's `input_variables`; the source feeds `WriteDataFrameToDBV4` (`upsert`).

1. `ReadVariablesFromDB` in `manual` mode reads `max` of the change field from the target table. Give it a literal default, the start of history, for an empty table. A missing table makes it fail, which is why step 2 comes first.
2. Set the source's change-date filter to the expression `input_variables.<name>`. A dict input such as `HTTPRequest.params` takes one `single` expression that builds the whole dict, for example `{'updated_since': input_variables.since}`; a `template` renders text (see the `InputValue` description).
3. Prefer an inclusive filter: it reads again the rows that share the watermark time, and the upsert absorbs them. An exclusive filter loses rows stamped with the watermark time that arrive after the previous run.
4. Leave no fixed end date in the incremental graph: once the date passes, the load stops fetching new changes.
5. Use `ReadVariablesFromDB` rather than a query reader followed by `DataFrameSelectVariables`: it reads the one value without building a DataFrame.
6. Before scheduling, run once when nothing changed and confirm `SUCCESS` and an unchanged row count in the target. On the first real increment confirm that the source received the watermark in the expected format: compare the change dates of the returned rows with the watermark.

## 5. Child records

Child records (comments, history, line items) fetched by the IDs of the parents in the current increment:

- cover only parents whose change date moved. Check whether adding or changing a child moves its parent's change date. If not, add a catch-up: load children by their own change date, or fetch children again for a recent window on a schedule;
- go into their own table, written with `upsert` on the child's stable ID;
- during history windows, must be checked per window as well: no parent that should have children is left without them.

## 6. Deletions and late changes

A watermark load never sees rows deleted in the source, or changes stamped earlier than the watermark. If either matters, add a periodic full comparison or a reload of recent windows, agreed with the user.
