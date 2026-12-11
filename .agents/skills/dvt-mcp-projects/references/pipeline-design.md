# Designing the data flow

Read this when you choose nodes to read, filter, join, aggregate, union or compare data, or decide how a database reader is partitioned.

## Node choice

Use one specialized node per step and confirm each type with `search_nodes`. Code and SQL nodes are the escape hatch, not the default (code-and-variables.md).

| Step | Default | Use instead when |
|---|---|---|
| Connection | the `GetExist*Connection` node for the connection's type (DB, S3, FTP, SMB) | |
| Read a table | `ReadTableFromDBV3` plus transform nodes | `ReadQueryFromDBV3` only when (a) a source-side `WHERE` keeps a small share of a large table, for example under a tenth (the table reader has no row filter), or (b) the logic needs SQL that nodes cannot express, such as window functions or a join of tables that should not both be read whole. Aggregation alone is no reason: use `DataFrameGroupByAgg`. |
| Read a few values from a database | `ReadVariablesFromDB` | |
| Read an organization reference table | `ReadMasterForm` | |
| Read a file | `LoadCSV`, `LoadExcel`, `LoadParquet`, `LoadJSON` | |
| Call an API | `HTTPRequest`, then `JsonToDataFrame` | a code node when the API pages its results |
| Keep, drop, rename, cast columns | `DataFrameSelectColumns`, `DataFrameDropColumns`, `DataFrameRenameColumns`, `DataFrameCastColumnType` | |
| Filter rows | `DataFrameFilter` (`inverted_output` holds the remaining rows; its documentation explains null handling) | |
| Calendar period | `DataFrameConvertToPeriodStart` | |
| Aggregate | `DataFrameGroupByAgg` | `DataFrameSelectVariables` when the result is a scalar used as a variable |
| Combine | `DataFrameJoin` (columns by key), `DataFrameUnion` (rows) | |
| Reshape | `DataFramePivot`, `DataFrameUnpivot` | |
| Write | `WriteDataFrameToDBV4` (write-targets.md), `SaveExcel`, `SaveCSV`, `SaveParquet` | |
| Computed column | a specialized node if `search_nodes` finds one | otherwise `DataFrameExecCode`, or the SQL of a `ReadQueryFromDBV3` the read row already justifies |

Measure (a) with `COUNT(*)` through `query_database_readonly`, filtered on an indexed column for a very large table, or compare `relation.total_rows` from `suggest_read_partitioning` for the table and the filtered `sql_code` (`total_rows_estimated` marks an estimate); failing both, ask the user for the approximate size. `ReadQueryFromDBV3` is not a generic code node, but its comment must explain the SQL and which of (a) or (b) applies.

## Organization reference tables

Use `list_master_forms` to find the reference table or dictionary for the project's organization.
Call `get_master_form` with its ID to check the exact column names, key fields and sample values.
Set `ReadMasterForm.form_id` to that ID. Leave `version_number` empty to follow the latest active
version, or pin the number of a published `ACTIVE` or `LOCKED` version. Use the selected version's
column names in downstream nodes.

## Order of steps

- Select at the reader only the columns the pipeline needs, including filter, join, grouping and partition columns.
- Put `DataFrameFilter` before `DataFrameGroupByAgg` when only the selected rows should count.
- A filter after the reader does not reduce what the source sends. Move it into `ReadQueryFromDBV3` only under rule (a) above.
- Reader partitioning only controls how data is read. A business period comes from `DataFrameConvertToPeriodStart` followed by `DataFrameGroupByAgg`.

## Reader partitioning

Applies to both database readers; their documentation owns grouping modes, ceilings and failure cases.

1. Fix the reader's `columns` first: they set the row width.
2. Call `suggest_read_partitioning` with the same table or `sql_code`, the planned `columns` as `read_columns`, and `npartitions` or `max_rows_per_partition` only if you intend to set them.
3. Choose from its answer and record the evidence as the reader documentation describes.
4. If nothing is recommended, change the read scope or the limits and ask again, or ask the user for a suitable key in the source.
5. Revisit the choice if a run failed on a partition or ended with `OOM_GUARD` (run-and-verify.md).

## Joins

Before joining a lookup table on the right side:

1. Check that the full `right_on` combination is unique: `query_database_readonly` with `GROUP BY` the key columns `HAVING COUNT(*) > 1`. Check nulls and type agreement too (text case and spaces, date against timestamp, time zones).
2. If the duplicates are real many-to-many data, stop and ask the user: deduplicating would hide them.
3. Otherwise make the right side unique with a deterministic rule. Default: `DataFrameGroupByAgg` on the key with `min` or `max` per attribute. For "latest record per key", aggregate `max` of the change date and join back on key plus date. Avoid `first` and `last`: they depend on partition order. If no low-code rule fits, use `DataFrameExecCode` with the rule in its comment.
4. Name the rule in the node's display name or comment.
5. After the run, compare row counts before and after a left many-to-one join; they must be equal.

## Unions

`DataFrameUnion` matches columns by name and keeps unmatched columns. Before the union, compare the column names and types of both branches: `get_node_fields` on each upstream node once the graph is saved, or the source schemas. Rename and cast inside each branch so that equal meaning has equal name and type. The union keeps duplicate rows; if the business key must stay unique, apply the deduplication rule from Joins afterwards.

## Comparing two tables

1. Read both schemas with `get_database_table`; pair columns by meaning, not name alone.
2. Agree on the business key and check its uniqueness in both tables. If whole rows repeat, compare counts per key instead of rows.
3. Missing rows: `DataFrameJoin` with `how` set to `outer` on the key, then `DataFrameFilter` with `isnull` on a column that is never null on the side you test.
4. Changed values: filter rows where the paired columns differ.
5. Report "no differences" only after checking that both reads were complete: compare row counts with the source counts.
