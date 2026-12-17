# Write DataFrame To Iceberg

Node type: `WriteDataFrameToIceberg`.

## Purpose and selection

Writes a DataFrame into an existing Apache Iceberg table through its catalog. The rows become new
Parquet data files and one catalog commit adds them to the table, so readers see either the whole
write or none of it. Choose it for tables registered in an Iceberg catalog; do not write Parquet
files into the table's `data/` directory with Save Parquet, because files that are not in a
snapshot are invisible to Iceberg readers. The node never creates namespaces or tables and never
changes the table schema or partitioning. Only tables that write Parquet data files are
supported.

## Inputs and configuration

Connect the `connection` output of Iceberg Connection to the `connection` input and the
DataFrame to `df`.

- `table` — catalog identifier of an existing table: namespace levels and table name joined by
  dots, for example `sales.orders`.
- `mode` — `append` (default) adds the rows. `overwrite` deletes the rows matching
  `overwrite_filter` and adds the new rows in the same commit.
- `overwrite_filter` — only with `mode=overwrite`. Empty replaces the whole table. Otherwise a
  pyiceberg filter expression with the same syntax as `row_filter` of Load Iceberg Table, for
  example `day = '2026-01-01'` or `day >= '2026-01-01' and region = 'eu'`.
- `sync_column_descriptions` — default `true`: after each successful write, Data Catalog
  descriptions of the input columns become docs of the table columns.

## Outputs

This is a sink: there is no DataFrame result port. System variables: `target_table`,
`rows_written` (input rows written by this run, not the table size) and `snapshot_id` (current
table snapshot after the write; null when an `append` without rows left an empty table without
snapshots).

## Behavior and limitations

DataFrame columns are matched to top-level table columns by exact, case-sensitive name; the
index is not written and internal DVT columns are dropped. A DataFrame column missing in the
table fails the write: the node does not add columns. A table column missing in the DataFrame is
written as null when it is optional and fails the write when it is required. Values are cast to
the table types with checks: an integer that does not fit the column, a float with a fractional
part in an integer column or a null in a required column fails the write. Timestamps are
truncated to the microseconds Iceberg stores; naive timestamps written to a `timestamptz` column
are taken as UTC, and time zone aware values are converted to UTC.

Dask partitions are written in parallel by worker threads: a positive project worker count sets
their number, otherwise 2. Each thread holds one partition and its Arrow copy in memory. pyiceberg
splits the rows of every partition by the table partition spec (identity, bucket, truncate and
time transforms) and into files of about `write.target-file-size-bytes` of in-memory data, and
records column statistics for file pruning. Many small Dask partitions give many small files.

Nothing is visible until all partitions are written: then one transaction commits all files.
`overwrite` commits a delete snapshot and an append snapshot in the same transaction. Data files
that only contain matching rows are dropped as a whole, so filters on partition columns are
cheap; files that also contain other rows are rewritten without the matching rows, which reads
them into memory. New rows are added even when they do not match `overwrite_filter`: make the
DataFrame contain exactly the replaced slice. An empty DataFrame in `overwrite` mode deletes the
matching rows; in `append` mode it commits nothing. Repeating `append` duplicates data.

When the write fails, data files already written by this run are removed and the table is
unchanged. When the catalog cannot tell whether the commit succeeded, the files are kept and the
error is raised: inspect the table history before retrying. A concurrent commit to the same table
can make the commit fail; run writers to one table one after another. Files rewritten by an
interrupted `overwrite` may remain in storage as orphan files; remove them with the table
maintenance of your engine.

Column doc sync runs after the data commit as a separate schema update and changes only docs
that differ. An empty description never clears a doc. A failed doc update is logged as a warning
and does not fail the node.

## Examples

Prerequisite: Iceberg Connection to a catalog with table `sales.daily_revenue(day date, region
string, revenue decimal(18,2))` partitioned by `day`, and an upstream DataFrame with the revenue
of 2026-01-01. A rerun of the day replaces its rows and keeps other days.

```json
{
  "table": "sales.daily_revenue",
  "mode": "overwrite",
  "overwrite_filter": "day = '2026-01-01'",
  "sync_column_descriptions": true
}
```

Edges: Iceberg Connection `connection` → Write DataFrame To Iceberg `connection`; the upstream
DataFrame → `df`.

## Common errors

`NoSuchTableError` or `NoSuchNamespaceError`: create the table in the catalog first and check the
identifier. "Columns not found in Iceberg table": rename or drop DataFrame columns, or evolve the
table schema in your engine. "Required columns … are missing" or "contains null values": supply
the required column without nulls. "cannot be written as": convert the column upstream to a
type that fits the table column. "overwrite_filter is supported only with mode=overwrite",
"Invalid Iceberg overwrite_filter" or "does not match the Iceberg table schema": check the mode,
column names and single quotes. "Only Parquet data files are supported": the table property
`write.format.default` is not `parquet`. `CommitFailedException`: another writer committed to
the table at the same time; run the node again.
