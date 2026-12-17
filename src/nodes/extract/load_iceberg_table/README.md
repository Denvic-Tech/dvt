# Load Iceberg Table

Node type: `LoadIcebergTable`.

## Purpose and selection

Reads an Apache Iceberg table through its catalog into a Dask DataFrame. Choose it for tables
registered in an Iceberg catalog: it reads only the files of the selected snapshot, applies delete
files and maps columns by Iceberg field id. Do not point Load Parquet at an Iceberg `data/`
directory: it would also read files of old snapshots, ignore deletes and match columns by name.
Only tables whose data files are Parquet are supported.

## Inputs and configuration

Connect the `connection` output of Iceberg Connection to the `connection` input.

- `table` — catalog identifier: namespace levels and table name joined by dots, for example
  `sales.orders`. Not a storage path or a `metadata.json` location.
- `usecols` — optional list of top-level column names. Only these columns are read and the output
  keeps this order. Null reads all columns; an empty list is rejected.
- `row_filter` — optional pyiceberg filter expression: comparisons, `between`, `in`,
  `is null`, `is not null`, `like 'prefix%'` (prefix match only), combined with `and`/`or`/`not`. String, date and timestamp
  literals use single quotes, for example `created_at >= '2026-01-01T00:00:00'`. Columns used only
  in the filter do not need to be in `usecols`.
- `snapshot_id` — optional snapshot ID for time travel. Null reads the current snapshot.

## Outputs

`output` is a Dask DataFrame with the table columns, or `usecols` in the given order.
Column types follow the Iceberg schema: integers use pandas nullable `Int32`/`Int64`, booleans
nullable `boolean`, strings `string[pyarrow]`, decimals and dates Arrow-backed dtypes, timestamps
`datetime64[us]` (UTC-aware for `timestamptz`), floats `float32`/`float64`; nested types and
binary values are Python objects. Each partition has its own `RangeIndex`; row order is not
guaranteed.

## Behavior and limitations

The scan is planned once when the node runs: partition values and column statistics from the
manifests exclude data files that cannot match `row_filter`, then the filter is applied to rows
exactly. Each Dask partition reads a group of whole data files, about 32 MiB of stored data, so small
files are merged; a larger file forms its own partition, because files are not split by row
groups. A partition needs several times its stored size in memory, so tables written with very
large files (for example the 512 MiB Iceberg default) produce correspondingly large partitions. Reading is lazy
and happens when a downstream node computes the data.

Rows are read with pyiceberg: columns are matched by field id, so renamed columns keep their
values and columns added later are null in older files; positional deletes and deletion vectors
are applied; identity partition values are restored. Tables with equality deletes fail, because
pyiceberg cannot apply them. Data files in ORC or Avro fail with an explicit error. Integer
values keep full 64-bit precision with nulls. The snapshot's schema defines the output of a time
travel read; `row_filter` is checked against the current table schema.

Metadata inference loads only the table schema without planning files. Column nullability comes
from Iceberg `required`, and column comments from field docs.

## Examples

Prerequisite: Iceberg Connection to a catalog with table `sales.orders` containing columns `id`,
`amount`, `status`, `created_at`. The result contains paid orders from 2026 with `id` and `amount`.

```json
{
  "table": "sales.orders",
  "usecols": ["id", "amount"],
  "row_filter": "status = 'paid' and created_at >= '2026-01-01T00:00:00'",
  "snapshot_id": null
}
```

Edge: Iceberg Connection `connection` → Load Iceberg Table `connection`.

## Common errors

`NoSuchTableError` or `NoSuchNamespaceError`: check the identifier and the namespace levels.
"Columns not found": `usecols` names must be exact, case-sensitive top-level names.
"row_filter does not match the Iceberg table schema" or "Invalid Iceberg row_filter": check
column names and quote literals with single quotes. "Snapshot … is not found": use an ID from the
table history. "Only Parquet data files are supported": the table contains ORC/Avro data files.
"does not yet support equality deletes": rewrite the table data (compaction) in the engine that
wrote the deletes. S3 access errors: check the storage endpoint, region and keys of the connection.
