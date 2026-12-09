# Preparing a database write target

Read this before you configure a database writer for a new or changed target table, or before any DDL tool call.

The `WriteDataFrameToDBV4` documentation and the DDL tool descriptions own the rules of each step. This document owns the order across tools and the decisions around it.

## Order

1. Check who else uses the target: `search_datasets`, then `get_dataset_usage`. If another project writes the same table, ask the user before you change its schema or write mode. Before you drop or recreate a column, run `get_field_dependents` (data-catalog.md).
2. Describe the DataFrame the writer will receive (`dataframe_metadata`). For a new graph take the column names from your design and the types from the source's `get_database_table`, adjusted for casts and computed columns. `get_node_fields` on the node that feeds `df` applies only when that node already exists in a saved graph.
3. `resolve_write_columns`, then create what is missing (`create_database`, `create_schema`, `create_table`) or change columns with `apply_table_column_actions` (dry run, review the SQL, apply the same batch).
4. Re-read with `get_database_table`, resolve again and set the writer's `column_mapping` from the result.
5. Only then apply the graph (build-graph.md) and run it. The graph does not need a DDL node or a signal edge for this one-time preparation.

The DDL tools create only the types `INT`, `FLOAT`, `STRING`, `BOOLEAN`, `DATETIME`, `TIMEDELTA`, `CATEGORY`, `DICTIONARY` and `OBJECT`. `get_database_table` already reports a source `numeric` or `decimal` column as `FLOAT` and a `date` column as `DATETIME`, so a created column becomes floating point or a timestamp. Money and other values that must be exact need an exact numeric type: tell the user, ask them to create the table or column themselves, then continue from step 4. A date-only value stored as a timestamp at midnight is acceptable unless the user wants a date type; mention it in the report.

## Decisions

| Question | Rule |
|---|---|
| Write mode | Choose by what each run delivers. The whole result, into a target this pipeline alone fills and rebuilds every run (for example an aggregate): `truncate`. Rows that can arrive again (incremental loads, reruns after a failure): `upsert`. Strictly new rows only: `append`; a rerun duplicates them. |
| Consent for `truncate` | A table created in this task for this pipeline needs no extra yes; say so in the report. A pre-existing table, or one another project writes (step 1), needs the user's yes. |
| Upsert key | `upsert_config` takes one `key_column`: the target's stable business ID. For a composite business key add one combined key column (pipeline-design.md, computed column) and upsert on it. Before the first run check that the key is unique in the input (`query_database_readonly` on the source, `GROUP BY` the key `HAVING COUNT(*) > 1`); for a source you cannot query (an API, a file), run the same check on the target after the first load. Upsert does not deduplicate. Duplicates need a rule upstream (pipeline-design.md, Joins). |
| Data loss | `drop_column` and `recreate_column` need the user's yes for the named table and columns; a `suggested_action` is not that yes. |
| DDL inside the pipeline | None by default: prepare once through the tools above. Only when the DDL must run on every execution (for example a target name taken from a variable): a `CreateTable` node before the writer, linked `signal_out` to `signal_in`; `ExecuteSQL` only when no specialized node fits. |

When a later change adds or renames columns that reach the writer, repeat steps 2-4 in the same task.
