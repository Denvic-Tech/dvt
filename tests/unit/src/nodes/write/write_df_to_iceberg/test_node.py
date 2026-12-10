from __future__ import annotations

import datetime as dt
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import dask.dataframe as dd
import pandas as pd
import pytest
from pyiceberg.catalog.sql import SqlCatalog
from pyiceberg.partitioning import PartitionField, PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.transforms import IdentityTransform
from pyiceberg.types import (
    DateType,
    DecimalType,
    IntegerType,
    LongType,
    NestedField,
    StringType,
    TimestampType,
    TimestamptzType,
)

from src.node_dsl import IcebergConnectionRecord
from src.node_dsl.runtime.integrations.iceberg import catalog as iceberg_catalog
from src.nodes.extract.load_iceberg_table import LoadIcebergTable
from src.nodes.write.write_df_to_iceberg import WriteDataFrameToIceberg
from src.nodes.write.write_df_to_iceberg import writer

BIG = 2**60 + 1

EVENTS_SCHEMA = Schema(
    NestedField(1, "id", LongType(), required=True),
    NestedField(2, "day", DateType()),
    NestedField(3, "amount", DecimalType(18, 2)),
    NestedField(4, "qty", IntegerType()),
    NestedField(5, "status", StringType()),
    NestedField(6, "created", TimestampType()),
    NestedField(7, "created_tz", TimestamptzType()),
)
BY_DAY = PartitionSpec(PartitionField(2, 1000, IdentityTransform(), "day"))


@pytest.fixture(autouse=True)
def _no_data_catalog(monkeypatch):
    # Data Catalog descriptions need a database: tests run without them by default.
    monkeypatch.setattr(
        "src.nodes.write.write_df_to_iceberg.node.load_catalog_descriptions",
        AsyncMock(return_value={}),
    )


@pytest.fixture
def catalog_properties(tmp_path) -> dict:
    warehouse = tmp_path / "warehouse"
    warehouse.mkdir()
    return {
        "catalog_type": "sql",
        "drivername": "sqlite",
        "database": str(tmp_path / "catalog.db"),
        "warehouse": warehouse.as_uri(),
        "init_catalog_tables": True,
    }


@pytest.fixture
def catalog(catalog_properties) -> SqlCatalog:
    with iceberg_catalog.open_catalog(catalog_properties, {}) as created:
        created.create_namespace("sales")
    catalog = SqlCatalog(
        "default",
        uri=f"sqlite:///{catalog_properties['database']}",
        warehouse=catalog_properties["warehouse"],
    )
    yield catalog
    catalog.close()


@pytest.fixture
def events(catalog):
    return catalog.create_table("sales.events", schema=EVENTS_SCHEMA, partition_spec=BY_DAY)


def _record(catalog_properties) -> IcebergConnectionRecord:
    return IcebergConnectionRecord(
        SimpleNamespace(
            id="iceberg-1",
            name="Lakehouse",
            kind="lakehouse",
            type="iceberg",
            driver=None,
            driver_options=None,
            properties=catalog_properties,
            secrets={},
        )
    )


def _writer(catalog_properties, df: pd.DataFrame, npartitions: int = 1, **params):
    params.setdefault("table", "sales.events")
    return WriteDataFrameToIceberg(
        user_id="user",
        project_id="project",
        task_id="task",
        node_id="write-iceberg-node",
        connection=_record(catalog_properties),
        df=dd.from_pandas(df, npartitions=npartitions),
        **params,
    )


def _read(catalog_properties, table: str = "sales.events") -> pd.DataFrame:
    node = LoadIcebergTable(
        user_id="user",
        project_id="project",
        task_id="task",
        node_id="load-iceberg-node",
        connection=_record(catalog_properties),
        table=table,
        usecols=None,
        row_filter=None,
        snapshot_id=None,
    )
    node.process()
    return node.output.compute().sort_values("id").reset_index(drop=True)


def _rows(ids, day=dt.date(2026, 1, 1), **columns) -> pd.DataFrame:
    return pd.DataFrame({"id": pd.array(ids, dtype="Int64"), "day": [day] * len(ids), **columns})


def _data_files(tmp_path: Path) -> set[Path]:
    return {path for path in (tmp_path / "warehouse").rglob("*.parquet")}


def _variables(node) -> dict:
    return {name: variable.value for name, variable in node.output_variables.items()}


async def test_append_writes_all_partitions_in_one_snapshot_with_table_types(
    catalog, events, catalog_properties
):
    df = pd.DataFrame(
        {
            "id": pd.array([1, 2, BIG, 4], dtype="Int64"),
            "day": [dt.date(2026, 1, 1), dt.date(2026, 1, 1), dt.date(2026, 1, 2), None],
            "amount": [Decimal("10.5"), None, Decimal("0.01"), Decimal("3")],
            "qty": [5.0, None, 7.0, 1.0],
            "status": pd.array(["new", None, "paid", "x"], dtype="string"),
            "created": pd.to_datetime(
                ["2026-01-01 10:00:00.123456789", None, "2026-01-03", "2026-01-04"],
                format="ISO8601",
            ),
            "created_tz": pd.to_datetime(["2026-01-01 03:00"] * 4).tz_localize("Europe/Moscow"),
        }
    )
    node = _writer(catalog_properties, df, npartitions=3)

    await node.process()

    table = catalog.load_table("sales.events")
    assert len(table.snapshots()) == 1
    assert _variables(node) == {
        "target_table": "sales.events",
        "rows_written": 4,
        "snapshot_id": table.current_snapshot().snapshot_id,
    }
    result = _read(catalog_properties)
    assert result["id"].tolist() == [1, 2, 4, BIG]
    by_id = result.set_index("id")
    assert by_id.loc[1, "qty"] == 5 and pd.isna(by_id.loc[2, "qty"])
    assert by_id.loc[1, "amount"] == Decimal("10.50")
    assert by_id.loc[1, "created"] == pd.Timestamp("2026-01-01 10:00:00.123456")
    assert by_id.loc[1, "created_tz"] == pd.Timestamp("2026-01-01 00:00", tz="UTC")
    assert pd.isna(by_id.loc[4, "day"])
    # Identity partitioning by day: one data file per day value in each Dask partition.
    partitions = {tuple(row.values()) for row in table.inspect.files()["partition"].to_pylist()}
    assert partitions == {(dt.date(2026, 1, 1),), (dt.date(2026, 1, 2),), (None,)}


async def test_missing_optional_columns_are_null_and_internal_columns_are_dropped(
    events, catalog_properties
):
    df = _rows([1, 2])
    df["__dvt_partition_key"] = [0, 0]

    await _writer(catalog_properties, df).process()

    result = _read(catalog_properties)
    assert result["id"].tolist() == [1, 2]
    assert result["status"].isna().all() and result["amount"].isna().all()


async def test_overwrite_without_filter_replaces_table_in_one_commit(
    catalog, events, catalog_properties
):
    await _writer(catalog_properties, _rows([1, 2, 3])).process()
    snapshots_before = len(catalog.load_table("sales.events").snapshots())

    node = _writer(catalog_properties, _rows([10, 11]), mode="overwrite")
    await node.process()

    assert _read(catalog_properties)["id"].tolist() == [10, 11]
    table = catalog.load_table("sales.events")
    assert _variables(node)["snapshot_id"] == table.current_snapshot().snapshot_id
    # Delete and append snapshots of one transaction.
    assert len(table.snapshots()) == snapshots_before + 2


async def test_overwrite_with_filter_replaces_only_matching_rows(events, catalog_properties):
    await _writer(catalog_properties, _rows([1, 2], day=dt.date(2026, 1, 1))).process()
    await _writer(catalog_properties, _rows([3], day=dt.date(2026, 1, 2))).process()

    await _writer(
        catalog_properties,
        _rows([20, 21], day=dt.date(2026, 1, 1)),
        mode="overwrite",
        overwrite_filter="day = '2026-01-01'",
    ).process()

    result = _read(catalog_properties)
    assert result["id"].tolist() == [3, 20, 21]


async def test_overwrite_with_empty_dataframe_clears_table(events, catalog_properties):
    await _writer(catalog_properties, _rows([1, 2])).process()

    node = _writer(catalog_properties, _rows([]), mode="overwrite")
    await node.process()

    assert _read(catalog_properties).empty
    assert _variables(node)["rows_written"] == 0


async def test_append_without_rows_commits_nothing(catalog, events, catalog_properties):
    node = _writer(catalog_properties, _rows([]))
    await node.process()

    assert catalog.load_table("sales.events").snapshots() == []
    assert _variables(node)["snapshot_id"] is None


@pytest.mark.parametrize(
    ("df", "params", "message"),
    [
        (_rows([1], extra=[1]), {}, "Columns not found in Iceberg table sales.events"),
        (pd.DataFrame({"day": [dt.date(2026, 1, 1)]}), {}, "Required columns"),
        (_rows([1], qty=[2**40]), {}, "Column 'qty'"),
        (_rows([1]), {"overwrite_filter": "day = '2026-01-01'"}, "only with mode=overwrite"),
        (_rows([1]), {"mode": "overwrite", "overwrite_filter": "nope = 1"}, "overwrite_filter"),
        (_rows([1]), {"mode": "overwrite", "overwrite_filter": "day =="}, "overwrite_filter"),
    ],
)
async def test_invalid_input_fails_without_changing_table(
    catalog, events, catalog_properties, tmp_path, df, params, message
):
    with pytest.raises(ValueError, match=message):
        await _writer(catalog_properties, df, **params).process()

    assert catalog.load_table("sales.events").snapshots() == []
    assert _data_files(tmp_path) == set()


async def test_null_in_required_column_fails_and_removes_written_files(
    catalog, events, catalog_properties, tmp_path
):
    # The first Dask partition is written before the second one fails.
    df = pd.DataFrame(
        {"id": pd.array([1, 2, 3, None], dtype="Int64"), "day": [dt.date(2026, 1, 1)] * 4}
    )

    with pytest.raises(ValueError, match="Required column 'id' contains null values"):
        await _writer(catalog_properties, df, npartitions=2).process()

    assert catalog.load_table("sales.events").snapshots() == []
    assert _data_files(tmp_path) == set()


async def test_failed_commit_removes_written_files(
    catalog, events, catalog_properties, tmp_path, monkeypatch
):
    def failing_commit(*args, **kwargs):
        raise RuntimeError("commit conflict")

    monkeypatch.setattr(writer, "_commit", failing_commit)

    with pytest.raises(RuntimeError, match="commit conflict"):
        await _writer(catalog_properties, _rows([1, 2]), npartitions=2).process()

    assert catalog.load_table("sales.events").snapshots() == []
    assert _data_files(tmp_path) == set()


async def test_table_writing_other_file_format_is_rejected(catalog, catalog_properties):
    catalog.create_table(
        "sales.orc_events", schema=EVENTS_SCHEMA, properties={"write.format.default": "orc"}
    )

    with pytest.raises(ValueError, match="Only Parquet data files are supported"):
        await _writer(catalog_properties, _rows([1]), table="sales.orc_events").process()


async def test_catalog_descriptions_become_column_docs(
    catalog, events, catalog_properties, monkeypatch
):
    monkeypatch.setattr(
        "src.nodes.write.write_df_to_iceberg.node.load_catalog_descriptions",
        AsyncMock(return_value={"id": "Event id", "day": "  ", "unknown": "Not in table"}),
    )

    await _writer(catalog_properties, _rows([1])).process()

    docs = {f.name: f.doc for f in catalog.load_table("sales.events").schema().fields}
    assert docs["id"] == "Event id"
    assert docs["day"] is None


async def test_failed_doc_sync_does_not_fail_the_write(
    catalog, events, catalog_properties, monkeypatch
):
    monkeypatch.setattr(
        "src.nodes.write.write_df_to_iceberg.node.load_catalog_descriptions",
        AsyncMock(return_value={"id": "Event id"}),
    )

    def failing_sync(*args, **kwargs):
        raise RuntimeError("schema conflict")

    monkeypatch.setattr(writer, "sync_column_docs", failing_sync)

    await _writer(catalog_properties, _rows([1])).process()

    assert _read(catalog_properties)["id"].tolist() == [1]
