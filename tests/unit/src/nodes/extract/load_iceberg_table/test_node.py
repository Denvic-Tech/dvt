from __future__ import annotations

import datetime as dt
import pickle
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pyarrow as pa
import pytest
from pyiceberg.catalog.sql import SqlCatalog
from pyiceberg.partitioning import PartitionField, PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.transforms import IdentityTransform
from pyiceberg.types import (
    BooleanType,
    DateType,
    DecimalType,
    DoubleType,
    IntegerType,
    LongType,
    NestedField,
    StringType,
    TimestampType,
    TimestamptzType,
)

from core.types import DataFrameMetadata
from src.node_dsl import IcebergConnectionRecord
from src.nodes.extract.load_iceberg_table import LoadIcebergTable
from src.node_dsl.runtime.integrations.iceberg import catalog as iceberg_catalog
from src.nodes.extract.load_iceberg_table import reader

BIG = 2**60 + 1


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


def _node(catalog_properties, **params) -> LoadIcebergTable:
    record = SimpleNamespace(
        id="iceberg-1",
        name="Lakehouse",
        kind="lakehouse",
        type="iceberg",
        driver=None,
        driver_options=None,
        properties=catalog_properties,
        secrets={},
    )
    params.setdefault("usecols", None)
    params.setdefault("row_filter", None)
    params.setdefault("snapshot_id", None)
    return LoadIcebergTable(
        user_id="user",
        project_id="project",
        task_id="task",
        node_id="load-iceberg-node",
        connection=IcebergConnectionRecord(record),
        **params,
    )


def _read(node: LoadIcebergTable, sort_by: str = "id") -> pd.DataFrame:
    node.process()
    result = node.output.compute()
    assert result.dtypes.to_dict() == node.output.dtypes.to_dict()
    return result.sort_values(sort_by).reset_index(drop=True)


ORDERS_SCHEMA = Schema(
    NestedField(1, "id", LongType(), required=True, doc="Order id"),
    NestedField(2, "amount", DecimalType(18, 2)),
    NestedField(3, "qty", IntegerType()),
    NestedField(4, "paid", BooleanType()),
    NestedField(5, "status", StringType()),
    NestedField(6, "day", DateType()),
    NestedField(7, "created", TimestampType()),
    NestedField(8, "created_tz", TimestamptzType()),
    NestedField(9, "ratio", DoubleType()),
)

ORDERS_ROWS = pa.table(
    {
        "id": pa.array([1, 2, BIG], pa.int64()),
        "amount": pa.array([Decimal("10.50"), None, Decimal("0.01")], pa.decimal128(18, 2)),
        "qty": pa.array([5, None, 7], pa.int32()),
        "paid": pa.array([True, None, False]),
        "status": pa.array(["new", None, "paid"]),
        "day": pa.array([dt.date(2026, 1, 1), None, dt.date(2026, 1, 3)]),
        "created": pa.array(
            [dt.datetime(2026, 1, 1, 10, 0, 0, 123456), None, dt.datetime(2026, 1, 3)],
            pa.timestamp("us"),
        ),
        "created_tz": pa.array(
            [dt.datetime(2026, 1, 1, tzinfo=dt.UTC), None, dt.datetime(2026, 1, 3, tzinfo=dt.UTC)],
            pa.timestamp("us", tz="UTC"),
        ),
        "ratio": pa.array([0.5, None, 1.5]),
    },
    schema=pa.schema(
        [
            pa.field("id", pa.int64(), nullable=False),
            *[
                pa.field(name, typ)
                for name, typ in [
                    ("amount", pa.decimal128(18, 2)),
                    ("qty", pa.int32()),
                    ("paid", pa.bool_()),
                    ("status", pa.string()),
                    ("day", pa.date32()),
                    ("created", pa.timestamp("us")),
                    ("created_tz", pa.timestamp("us", tz="UTC")),
                    ("ratio", pa.float64()),
                ]
            ],
        ]
    ),
)


def test_reads_values_and_nulls_without_precision_loss(catalog, catalog_properties):
    table = catalog.create_table("sales.orders", schema=ORDERS_SCHEMA)
    table.append(ORDERS_ROWS)

    result = _read(_node(catalog_properties, table="sales.orders"))

    assert result["id"].tolist() == [1, 2, BIG]
    assert str(result["id"].dtype) == "Int64"
    assert result["qty"].isna().tolist() == [False, True, False]
    assert result.loc[0, "qty"] == 5
    assert result["paid"].tolist()[0] is True and result["paid"].isna()[1]
    assert result["status"].dtype == pd.StringDtype("pyarrow")
    assert result.loc[0, "amount"] == Decimal("10.50") and pd.isna(result.loc[1, "amount"])
    assert result.loc[0, "day"] == dt.date(2026, 1, 1)
    assert result.loc[0, "created"] == pd.Timestamp("2026-01-01 10:00:00.123456")
    assert str(result["created_tz"].dtype) == "datetime64[us, UTC]"
    assert result.loc[2, "ratio"] == 1.5


def test_schema_evolution_maps_columns_by_field_id(catalog, catalog_properties):
    table = catalog.create_table(
        "sales.evolving",
        schema=Schema(
            NestedField(1, "id", LongType(), required=False),
            NestedField(2, "name", StringType()),
        ),
    )
    table.append(pa.table({"id": [1, 2], "name": ["a", "b"]}))
    with table.update_schema() as update:
        update.rename_column("name", "title")
        update.add_column("score", LongType())
    table = catalog.load_table("sales.evolving")
    table.append(pa.table({"id": [3], "title": ["c"], "score": [BIG]}))

    result = _read(_node(catalog_properties, table="sales.evolving"))

    assert list(result.columns) == ["id", "title", "score"]
    assert result["title"].tolist() == ["a", "b", "c"]
    assert result["score"].isna().tolist() == [True, True, False]
    assert result.loc[2, "score"] == BIG


def test_reads_only_live_files_and_supports_time_travel(catalog, catalog_properties):
    table = catalog.create_table(
        "sales.events",
        schema=Schema(NestedField(1, "id", LongType()), NestedField(2, "kind", StringType())),
    )
    table.append(pa.table({"id": [1, 2, 3], "kind": ["a", "b", "a"]}))
    before_delete = catalog.load_table("sales.events").current_snapshot().snapshot_id
    table = catalog.load_table("sales.events")
    table.delete("kind = 'b'")

    current = _read(_node(catalog_properties, table="sales.events"))
    previous = _read(_node(catalog_properties, table="sales.events", snapshot_id=before_delete))

    assert current["id"].tolist() == [1, 3]
    assert previous["id"].tolist() == [1, 2, 3]


def test_row_filter_prunes_partitions_and_filters_rows_exactly(
    catalog, catalog_properties
):
    schema = Schema(
        NestedField(1, "id", LongType()),
        NestedField(2, "region", StringType()),
        NestedField(3, "ts", TimestampType()),
    )
    spec = PartitionSpec(
        PartitionField(source_id=2, field_id=1000, transform=IdentityTransform(), name="region"),
    )
    table = catalog.create_table("sales.parted", schema=schema, partition_spec=spec)
    table.append(
        pa.table(
            {
                "id": pa.array([1, 2, 3, 4], pa.int64()),
                "region": ["eu", "us", "eu", "us"],
                "ts": pa.array(
                    [
                        dt.datetime(2026, 1, 1, 1),
                        dt.datetime(2026, 1, 1, 2),
                        dt.datetime(2026, 1, 2, 3),
                        dt.datetime(2026, 1, 2, 4),
                    ],
                    pa.timestamp("us"),
                ),
            }
        )
    )
    table = catalog.load_table("sales.parted")
    all_files = len(list(table.scan().plan_files()))
    filtered = table.scan(row_filter="region = 'eu' and ts >= '2026-01-02T00:00:00'")
    assert len(list(filtered.plan_files())) < all_files

    node = _node(
        catalog_properties,
        table="sales.parted",
        usecols=["ts", "id"],
        row_filter="region = 'eu' and ts >= '2026-01-02T00:00:00'",
    )
    result = _read(node)

    assert list(result.columns) == ["ts", "id"]
    assert result["id"].tolist() == [3]
    assert result.loc[0, "ts"] == pd.Timestamp("2026-01-02 03:00:00")


def test_empty_table_returns_schema_only(catalog, catalog_properties):
    catalog.create_table("sales.empty", schema=ORDERS_SCHEMA)

    node = _node(catalog_properties, table="sales.empty", usecols=["status", "id"])
    node.process()
    result = node.output.compute()

    assert result.empty
    assert list(result.columns) == ["status", "id"]
    assert str(result["id"].dtype) == "Int64"


def test_infer_metadata_uses_schema_nullability_and_docs(catalog, catalog_properties):
    catalog.create_table("sales.orders", schema=ORDERS_SCHEMA)

    metadata = _node(catalog_properties, table="sales.orders").infer_metadata()["output"]

    assert isinstance(metadata, DataFrameMetadata)
    columns = {column.name: column for column in metadata.columns}
    assert list(columns) == [field.name for field in ORDERS_SCHEMA.fields]
    assert columns["id"].nullable is False and columns["id"].comment == "Order id"
    assert columns["status"].nullable is True


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"usecols": ["missing"]}, "Columns not found"),
        ({"usecols": []}, "must not be empty"),
        ({"usecols": ["id", "id"]}, "duplicate"),
        ({"row_filter": "missing = 1"}, "row_filter does not match"),
        ({"row_filter": "id ==="}, "Invalid Iceberg row_filter"),
        ({"snapshot_id": 123}, "Snapshot 123"),
    ],
)
def test_invalid_scan_parameters_fail_clearly(catalog, catalog_properties, params, message):
    table = catalog.create_table("sales.orders", schema=ORDERS_SCHEMA)
    table.append(ORDERS_ROWS)

    with pytest.raises(ValueError, match=message):
        _node(catalog_properties, table="sales.orders", **params).process()


def test_partition_spec_survives_pickling_for_process_schedulers(catalog, catalog_properties):
    table = catalog.create_table("sales.orders", schema=ORDERS_SCHEMA)
    table.append(ORDERS_ROWS)
    table = catalog.load_table("sales.orders")
    scan = table.scan(row_filter="id > 1")
    tasks = tuple(scan.plan_files())
    spec = reader.IcebergReadSpec(
        table_metadata=table.metadata,
        io_properties=dict(table.io.properties),
        projected_schema=scan.projection(),
        row_filter=iceberg_catalog.parse_filter("id > 1"),
        target_schema=reader.target_arrow_schema(scan.projection(), None),
    )

    restored_group, restored_spec = pickle.loads(pickle.dumps((reader.FileGroup(tasks), spec)))
    result = reader.read_file_group(restored_group, restored_spec)

    assert sorted(result["id"].tolist()) == [2, BIG]


def _task(path: str, size: int, file_format: str = "PARQUET"):
    from pyiceberg.manifest import FileFormat

    return SimpleNamespace(
        file=SimpleNamespace(
            file_path=path,
            file_size_in_bytes=size,
            file_format=FileFormat(file_format),
        )
    )


def test_plan_file_groups_merges_small_files_and_keeps_large_files_alone():
    tasks = [_task("a", 40), _task("b", 40), _task("c", 40), _task("d", 500), _task("e", 10)]

    groups = reader.plan_file_groups(tasks, target_bytes=100)

    assert [[task.file.file_path for task in group.tasks] for group in groups] == [
        ["a", "b"],
        ["c"],
        ["d"],
        ["e"],
    ]


def test_plan_file_groups_rejects_non_parquet_data_files():
    with pytest.raises(ValueError, match="Only Parquet data files"):
        reader.plan_file_groups([_task("a.parquet", 1), _task("b.orc", 1, "ORC")])
