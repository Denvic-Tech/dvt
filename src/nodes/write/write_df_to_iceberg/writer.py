"""Writing Dask DataFrames into Apache Iceberg tables as Parquet data files.

The write has two stages, like pyiceberg's own ``Transaction.append``. Every Dask partition is
cast to the table's Arrow schema and written as Parquet data files by pyiceberg, which splits
rows by the table partition spec, assigns field ids and collects column statistics. Then one
catalog transaction commits all files: ``append`` adds them, ``overwrite`` first deletes the rows
matching the overwrite filter. Readers see either the whole write or none of it.
"""

from __future__ import annotations

import threading
import uuid
import warnings
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from concurrent.futures import ThreadPoolExecutor

import dask
import dask.dataframe as dd
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
from loguru import logger
from pyiceberg.exceptions import CommitStateUnknownException
from pyiceberg.expressions import AlwaysTrue, BooleanExpression
from pyiceberg.expressions.visitors import bind
from pyiceberg.io import FileIO, load_file_io
from pyiceberg.io.pyarrow import _dataframe_to_data_files, schema_to_pyarrow
from pyiceberg.manifest import DataFile, FileFormat
from pyiceberg.schema import Schema
from pyiceberg.table import Table, TableProperties
from pyiceberg.table.metadata import TableMetadata
from pyiceberg.utils.properties import property_as_bool

from core.dask_lifecycle import delayed_partitions

WriteMode = Literal["append", "overwrite"]

# Same default as Save Parquet: each worker holds one partition and its Arrow copy in memory.
DEFAULT_WRITE_WORKERS = 2


@dataclass(frozen=True, slots=True)
class IcebergWriteSpec:
    """Everything a partition needs to write its data files without the catalog."""

    table_metadata: TableMetadata
    io_properties: dict[str, str]
    arrow_schema: pa.Schema
    required_columns: frozenset[str]


@dataclass(frozen=True, slots=True)
class IcebergWriteResult:
    rows_written: int
    files_written: int
    snapshot_id: int | None


@dataclass(frozen=True, slots=True)
class _PartitionWriteResult:
    rows: int
    data_files: tuple[DataFile, ...]


@dataclass(slots=True)
class _WrittenFiles:
    """Paths of data files already written, to remove them when the write fails.

    The threaded Dask scheduler raises the first partition error without waiting for partitions
    still running. ``close`` returns the files to remove; a file registered after that is
    refused, and its partition removes it itself.
    """

    paths: list[str] = field(default_factory=list)
    closed: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, path: str) -> bool:
        with self._lock:
            if self.closed:
                return False
            self.paths.append(path)
            return True

    def close(self) -> list[str]:
        with self._lock:
            self.closed = True
            return list(self.paths)


def table_name(table: Table) -> str:
    return ".".join(table.name())


def validate_table(table: Table) -> None:
    """Reject tables whose new data files would not be Parquet."""
    file_format = str(
        table.metadata.properties.get(
            TableProperties.WRITE_FILE_FORMAT,
            TableProperties.WRITE_FILE_FORMAT_DEFAULT,
        )
    )
    if file_format.upper() != FileFormat.PARQUET.value:
        raise ValueError(
            f"Only Parquet data files are supported; Iceberg table {table_name(table)} writes "
            f"{file_format} ({TableProperties.WRITE_FILE_FORMAT})"
        )


def target_arrow_schema(table_schema: Schema, columns: Sequence[str], name: str) -> pa.Schema:
    """Arrow schema of the written columns, in table order, with the table's types."""
    duplicates = sorted({column for column in columns if list(columns).count(column) > 1})
    if duplicates:
        raise ValueError(f"DataFrame contains duplicate columns: {duplicates}")
    arrow_schema = schema_to_pyarrow(table_schema, include_field_ids=False)
    unknown = [column for column in columns if column not in arrow_schema.names]
    if unknown:
        raise ValueError(
            f"Columns not found in Iceberg table {name}: {unknown}. "
            "The node does not change the table schema."
        )
    missing_required = [
        f.name for f in table_schema.fields if f.required and f.name not in set(columns)
    ]
    if missing_required:
        raise ValueError(
            f"Required columns of Iceberg table {name} are missing in the DataFrame: "
            f"{missing_required}"
        )
    return pa.schema([f for f in arrow_schema if f.name in set(columns)])


def validate_overwrite_filter(table: Table, overwrite_filter: BooleanExpression) -> None:
    try:
        bind(table.metadata.schema(), overwrite_filter, case_sensitive=True)
    except Exception as exc:
        raise ValueError(f"overwrite_filter does not match the Iceberg table schema: {exc}") from exc


def to_arrow(pdf: pd.DataFrame, spec: IcebergWriteSpec) -> pa.Table:
    """Cast one pandas partition to the table's Arrow types.

    Casts are checked (integer overflow and fractional floats fail), except that timestamps are
    truncated to the microseconds Iceberg stores. Naive timestamps written to ``timestamptz``
    are taken as UTC.
    """
    source = pa.Table.from_pandas(pdf, preserve_index=False)
    columns = []
    for target in spec.arrow_schema:
        column = source.column(target.name)
        try:
            columns.append(
                pc.cast(
                    column,
                    options=pc.CastOptions(target_type=target.type, allow_time_truncate=True),
                )
            )
        except (pa.ArrowInvalid, pa.ArrowNotImplementedError) as exc:
            raise ValueError(
                f"Column {target.name!r} ({column.type}) cannot be written as {target.type}: {exc}"
            ) from exc
        if target.name in spec.required_columns and columns[-1].null_count:
            raise ValueError(f"Required column {target.name!r} contains null values")
    return pa.Table.from_arrays(columns, schema=spec.arrow_schema)


def write_partition(
    pdf: pd.DataFrame,
    spec: IcebergWriteSpec,
    written: _WrittenFiles,
) -> _PartitionWriteResult:
    """Write one Dask partition as data files; nothing is committed here."""
    if len(pdf) == 0:
        return _PartitionWriteResult(rows=0, data_files=())
    arrow_table = to_arrow(pdf, spec)
    io = load_file_io(spec.io_properties, spec.table_metadata.location)
    data_files = []
    # A separate write uuid per partition keeps file names unique across parallel partitions.
    for data_file in _dataframe_to_data_files(
        table_metadata=spec.table_metadata,
        df=arrow_table,
        io=io,
        write_uuid=uuid.uuid4(),
    ):
        if not written.add(data_file.file_path):
            # The write already failed and was cleaned up while this partition was running.
            _remove_files(io, [data_file.file_path])
            continue
        data_files.append(data_file)
    return _PartitionWriteResult(rows=arrow_table.num_rows, data_files=tuple(data_files))


def _commit(
    table: Table,
    data_files: Sequence[DataFile],
    *,
    mode: WriteMode,
    overwrite_filter: BooleanExpression,
) -> None:
    with table.transaction() as transaction:
        if mode == "overwrite":
            with warnings.catch_warnings():
                # An overwrite of an empty table or an unmatched filter is not a problem.
                warnings.filterwarnings("ignore", message="Delete operation did not match")
                transaction.delete(overwrite_filter)
        if not data_files:
            return
        merge_manifests = property_as_bool(
            transaction.table_metadata.properties,
            TableProperties.MANIFEST_MERGE_ENABLED,
            TableProperties.MANIFEST_MERGE_ENABLED_DEFAULT,
        )
        update = transaction.update_snapshot()
        producer = update.merge_append() if merge_manifests else update.fast_append()
        with producer as append_files:
            for data_file in data_files:
                append_files.append_data_file(data_file)


def _remove_files(io: FileIO, paths: Sequence[str]) -> None:
    for path in paths:
        try:
            io.delete(path)
        except Exception as exc:
            logger.warning(f"Iceberg data file was not removed after a failed write: {path}: {exc}")


def write_dataframe(
    ddf: dd.DataFrame,
    table: Table,
    *,
    mode: WriteMode,
    overwrite_filter: BooleanExpression | None = None,
    max_workers: int = DEFAULT_WRITE_WORKERS,
) -> IcebergWriteResult:
    """Write all partitions of ``ddf`` and commit them to ``table`` as one transaction."""
    if mode not in ("append", "overwrite"):
        raise ValueError(f"Unknown Iceberg write mode: {mode}")
    if overwrite_filter is None:
        overwrite_filter = AlwaysTrue()
    validate_table(table)
    if mode == "overwrite":
        validate_overwrite_filter(table, overwrite_filter)

    table_schema = table.metadata.schema()
    columns = [str(column) for column in ddf.columns]
    spec = IcebergWriteSpec(
        table_metadata=table.metadata,
        io_properties=dict(table.io.properties),
        arrow_schema=target_arrow_schema(table_schema, columns, table_name(table)),
        required_columns=frozenset(f.name for f in table_schema.fields if f.required),
    )

    written = _WrittenFiles()
    tasks = [
        dask.delayed(write_partition, pure=False)(part, spec, written)
        for part in delayed_partitions(ddf)
    ]
    try:
        # Wait for in-flight writes before cleaning up a failed batch.
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            results = dask.compute(*tasks, scheduler="threads", pool=pool)
        data_files = [data_file for result in results for data_file in result.data_files]
        if data_files or mode == "overwrite":
            _commit(table, data_files, mode=mode, overwrite_filter=overwrite_filter)
    except CommitStateUnknownException:
        # The catalog may have committed the snapshot: its files must stay.
        raise
    except Exception:
        _remove_files(table.io, written.close())
        raise

    snapshot = table.current_snapshot()
    return IcebergWriteResult(
        rows_written=sum(result.rows for result in results),
        files_written=len(data_files),
        snapshot_id=snapshot.snapshot_id if snapshot is not None else None,
    )


def sync_column_docs(table: Table, descriptions: dict[str, str]) -> int:
    """Set Iceberg column docs from catalog descriptions; returns the number of changed docs."""
    current = {f.name: f.doc for f in table.schema().fields}
    changes = {
        name: text.strip()
        for name, text in descriptions.items()
        if name in current and text and text.strip() and text.strip() != current[name]
    }
    if not changes:
        return 0
    with table.update_schema() as update:
        for name, text in changes.items():
            update.update_column(name, doc=text)
    return len(changes)
