"""Planning and partition reading for Apache Iceberg tables with Parquet data files.

Rows are read through pyiceberg's ``ArrowScan``: it projects columns by Iceberg field id,
applies the table's delete files and the row filter, and restores partition values that
are not stored in the files. Dask partitions are groups of whole data files planned once
from the table snapshot.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import dask.dataframe as dd
import pandas as pd
import pyarrow as pa
from db_connection.connectors.iceberg import (
    build_iceberg_catalog_properties,
    resolve_iceberg_catalog_properties,
)
from pyiceberg.expressions import AlwaysTrue, BooleanExpression
from pyiceberg.expressions.parser import parse as parse_row_filter
from pyiceberg.expressions.visitors import bind
from pyiceberg.io import load_file_io
from pyiceberg.io.pyarrow import ArrowScan, schema_to_pyarrow
from pyiceberg.manifest import FileFormat
from pyiceberg.schema import Schema
from pyiceberg.table import FileScanTask, Table
from pyiceberg.table.metadata import TableMetadata

# Whole data files are grouped until their stored size reaches this value. A file larger
# than the target is read as its own partition: Iceberg file scan tasks are not split.
# A partition expands several times in memory (Arrow read, then pandas); at 32 MiB peak
# memory matched Load Parquet on the same data, while 128 MiB used about 2.5 times more.
TARGET_PARTITION_BYTES = 32 * 1024 * 1024

_NULLABLE_INTEGER_DTYPES: dict[pa.DataType, Any] = {
    pa.int8(): pd.Int8Dtype(),
    pa.int16(): pd.Int16Dtype(),
    pa.int32(): pd.Int32Dtype(),
    pa.int64(): pd.Int64Dtype(),
    pa.uint8(): pd.UInt8Dtype(),
    pa.uint16(): pd.UInt16Dtype(),
    pa.uint32(): pd.UInt32Dtype(),
    pa.uint64(): pd.UInt64Dtype(),
}


@dataclass(frozen=True, slots=True)
class IcebergReadSpec:
    """Everything a partition needs to read its files without the catalog."""

    table_metadata: TableMetadata
    io_properties: dict[str, str]
    projected_schema: Schema
    row_filter: BooleanExpression
    target_schema: pa.Schema

    def __dask_tokenize__(self) -> tuple:
        # Cheap, deterministic token: Dask must not hash the whole table metadata.
        return (
            "iceberg-read-spec",
            str(self.table_metadata.table_uuid),
            self.table_metadata.last_updated_ms,
            tuple(self.target_schema.names),
            str(self.row_filter),
        )


@dataclass(frozen=True, slots=True)
class FileGroup:
    """Data files read by one Dask partition."""

    tasks: tuple[FileScanTask, ...]

    def __dask_tokenize__(self) -> tuple:
        return (
            "iceberg-file-group",
            tuple(
                (task.file.file_path, tuple(sorted(d.file_path for d in task.delete_files)))
                for task in self.tasks
            ),
        )


def _plain_mapping(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="python")
    return dict(value)


@contextmanager
def open_catalog(properties: Any, secrets: Any) -> Iterator[Any]:
    """Create the pyiceberg catalog described by a stored Iceberg connection."""
    raw_properties = _plain_mapping(properties)
    catalog_props = resolve_iceberg_catalog_properties(raw_properties)
    config = build_iceberg_catalog_properties(raw_properties, _plain_mapping(secrets))
    if catalog_props.catalog_type == "sql":
        from pyiceberg.catalog.sql import SqlCatalog as catalog_class
    else:
        from pyiceberg.catalog.rest import RestCatalog as catalog_class
    # The class is instantiated directly, as db-connection does, so ~/.pyiceberg.yaml and
    # PYICEBERG_* environment variables never change a stored connection.
    catalog = catalog_class(catalog_props.catalog_name, **config)
    try:
        yield catalog
    finally:
        catalog.close()


def parse_filter(row_filter: str | None) -> BooleanExpression:
    if row_filter is None or not row_filter.strip():
        return AlwaysTrue()
    try:
        return parse_row_filter(row_filter)
    except Exception as exc:
        raise ValueError(f"Invalid Iceberg row_filter {row_filter!r}: {exc}") from exc


def validate_scan(
    table: Table,
    *,
    usecols: Sequence[str] | None,
    row_filter: BooleanExpression,
    snapshot_id: int | None,
) -> Schema:
    """Validate the requested scan and return the Iceberg schema being read."""
    if snapshot_id is not None and table.metadata.snapshot_by_id(snapshot_id) is None:
        raise ValueError(f"Snapshot {snapshot_id} is not found in Iceberg table {table.name()}")
    if usecols is not None:
        if not usecols:
            raise ValueError("usecols must not be empty; use null to read all columns")
        duplicates = sorted({column for column in usecols if list(usecols).count(column) > 1})
        if duplicates:
            raise ValueError(f"usecols contains duplicate columns: {duplicates}")
    schema = table.scan(snapshot_id=snapshot_id).projection()
    if usecols is not None:
        top_level = {field.name for field in schema.fields}
        missing = [column for column in usecols if column not in top_level]
        if missing:
            raise ValueError(f"Columns not found in Iceberg table {table.name()}: {missing}")
    try:
        bind(table.metadata.schema(), row_filter, case_sensitive=True)
    except Exception as exc:
        raise ValueError(f"row_filter does not match the Iceberg table schema: {exc}") from exc
    return schema


def target_arrow_schema(projected_schema: Schema, usecols: Sequence[str] | None) -> pa.Schema:
    """Arrow schema of the node output; columns follow ``usecols`` order when it is given."""
    arrow_schema = schema_to_pyarrow(projected_schema, include_field_ids=False)
    if usecols is None:
        return arrow_schema
    return pa.schema([arrow_schema.field(column) for column in usecols])


def _types_mapper(arrow_type: pa.DataType) -> Any:
    # NULL must not turn integers into float64 (that loses values above 2**53) or booleans
    # into object, so these use pandas nullable dtypes. Strings, decimals and dates match
    # the dtypes Load Parquet returns through Dask.
    if arrow_type in _NULLABLE_INTEGER_DTYPES:
        return _NULLABLE_INTEGER_DTYPES[arrow_type]
    if pa.types.is_boolean(arrow_type):
        return pd.BooleanDtype()
    if pa.types.is_string(arrow_type) or pa.types.is_large_string(arrow_type):
        return pd.StringDtype("pyarrow")
    if pa.types.is_decimal(arrow_type) or pa.types.is_date(arrow_type):
        return pd.ArrowDtype(arrow_type)
    return None


def arrow_to_pandas(table: pa.Table) -> pd.DataFrame:
    return table.to_pandas(types_mapper=_types_mapper)


def plan_file_groups(
    tasks: Sequence[FileScanTask],
    *,
    target_bytes: int | None = None,
) -> list[FileGroup]:
    """Group planned data files into Dask partitions, rejecting non-Parquet data files."""
    if target_bytes is None:
        target_bytes = TARGET_PARTITION_BYTES
    groups: list[FileGroup] = []
    current: list[FileScanTask] = []
    current_bytes = 0
    for task in tasks:
        file_format = task.file.file_format
        if file_format != FileFormat.PARQUET:
            raise ValueError(
                f"Only Parquet data files are supported; {task.file.file_path} is "
                f"{getattr(file_format, 'value', file_format)}"
            )
        size = int(task.file.file_size_in_bytes or 0)
        if current and current_bytes + size > target_bytes:
            groups.append(FileGroup(tuple(current)))
            current, current_bytes = [], 0
        current.append(task)
        current_bytes += size
    if current:
        groups.append(FileGroup(tuple(current)))
    return groups


def read_file_group(group: FileGroup, spec: IcebergReadSpec) -> pd.DataFrame:
    """Read one Dask partition: the given data files with their deletes and row filter."""
    io = load_file_io(spec.io_properties, spec.table_metadata.location)
    table = ArrowScan(
        spec.table_metadata,
        io,
        spec.projected_schema,
        spec.row_filter,
        case_sensitive=True,
    ).to_table(group.tasks)
    # Batches may carry large_* types; cast to the planned schema so every partition has the
    # same dtypes as the Dask meta.
    table = table.select(spec.target_schema.names).cast(spec.target_schema)
    return arrow_to_pandas(table)


def build_dataframe(
    table: Table,
    *,
    usecols: Sequence[str] | None,
    row_filter: BooleanExpression,
    snapshot_id: int | None,
) -> dd.DataFrame:
    """Plan the scan once and return a lazy Dask DataFrame over the planned data files."""
    projected_schema = validate_scan(
        table,
        usecols=usecols,
        row_filter=row_filter,
        snapshot_id=snapshot_id,
    )
    target_schema = target_arrow_schema(projected_schema, usecols)
    meta = arrow_to_pandas(target_schema.empty_table())

    scan = table.scan(
        row_filter=row_filter,
        selected_fields=tuple(usecols) if usecols is not None else ("*",),
        case_sensitive=True,
        snapshot_id=snapshot_id,
    )
    groups = plan_file_groups(list(scan.plan_files()))
    if not groups:
        return dd.from_pandas(meta, npartitions=1)

    spec = IcebergReadSpec(
        table_metadata=table.metadata,
        io_properties=dict(table.io.properties),
        projected_schema=scan.projection(),
        row_filter=row_filter,
        target_schema=target_schema,
    )
    return dd.from_map(
        read_file_group,
        groups,
        args=(spec,),
        meta=meta,
        label="load-iceberg-table",
    )


def column_comments(schema: Schema) -> dict[str, str]:
    return {field.name: field.doc for field in schema.fields if field.doc}
