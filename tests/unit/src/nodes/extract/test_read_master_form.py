from datetime import UTC, datetime
from types import SimpleNamespace

import pandas as pd
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool

from core.dask_lifecycle import OutputLifecycleHandlers, attach_lifecycle
from core.types import DataType

from src.modules.master_forms.domain import FieldKind, FieldSpec, FormSchemaSnapshot
from src.modules.master_forms.infra.db_models import (
    MasterFormRecord,
    MasterFormRowRevisionRecord,
    MasterFormVersionRecord,
)
from src.nodes.extract.read_master_form import ReadMasterForm

_FORMS = MasterFormRecord.__table__
_VERSIONS = MasterFormVersionRecord.__table__
_ROWS = MasterFormRowRevisionRecord.__table__
_SCHEMA = FormSchemaSnapshot(
    fields=(
        FieldSpec("id", "ID", FieldKind.INT, nullable=False, description="Stable order ID"),
        FieldSpec("total", "Сумма заказа", FieldKind.DECIMAL),
        FieldSpec("paid", "Paid", FieldKind.BOOLEAN),
        FieldSpec("day", "Day", FieldKind.DATE),
        FieldSpec("created", "Created", FieldKind.DATETIME),
        FieldSpec("status", "Status", FieldKind.CHOICE, has_default=True, default_value="new"),
        FieldSpec("memo", "Memo", FieldKind.STRING),
    ),
)
_BIG_ID = 2**60 + 1


def _init_database(connection):
    MasterFormRecord.metadata.create_all(connection, tables=[_FORMS, _VERSIONS, _ROWS])
    now = datetime.now(UTC)
    for form_id, org, active, deleted in (
        ("orders", "org", 2, None),
        ("empty", "org", 1, None),
        ("foreign", "other", 1, None),
        ("deleted", "org", 1, now),
        ("no-active", "org", None, None),
        ("inactive", "org", 1, None),
    ):
        connection.execute(
            _FORMS.insert().values(
                id=form_id,
                name=form_id,
                organization_id=org,
                active_version_number=active,
                deleted_at=deleted,
                created_by_user_id="user",
                created_at=now,
                updated_at=now,
            )
        )
    for form_id, number, status in (
        ("orders", 1, "LOCKED"),
        ("orders", 2, "ACTIVE"),
        ("orders", 3, "MIGRATING"),
        ("empty", 1, "ACTIVE"),
        ("foreign", 1, "ACTIVE"),
        ("deleted", 1, "ACTIVE"),
        ("inactive", 1, "LOCKED"),
    ):
        connection.execute(
            _VERSIONS.insert().values(
                id=f"{form_id}-{number}",
                form_id=form_id,
                version_number=number,
                status=status,
                schema_snapshot=_SCHEMA.to_dict(),
                created_by_user_id="user",
                created_at=now,
                updated_at=now,
            )
        )

    for row_id, start, end, sort, deleted, payload in (
        ("c", 1, None, 10, False, {"id": 12, "status": None, "paid": False}),
        ("b", 1, None, 10, False, {"id": 11, "status": "paid", "total": 1}),
        ("a", 1, 2, 20, False, {"id": 15}),
        (
            "a",
            2,
            None,
            5,
            False,
            {
                "id": _BIG_ID,
                "total": "123.45",
                "paid": True,
                "day": "2026-12-04",
                "created": "2026-12-04T11:12:13+02:00",
                "memo": "Заказ",
            },
        ),
        ("removed", 1, 2, 2, False, {"id": 17}),
        ("removed", 2, None, 2, True, {"id": 17}),
        ("future", 3, None, 0, False, {"id": 19}),
    ):
        connection.execute(
            _ROWS.insert().values(
                id=f"{row_id}-{start}",
                row_id=row_id,
                form_id="orders",
                valid_from_ver=start,
                valid_to_ver=end,
                sort_key=sort,
                is_deleted=deleted,
                values_by_field_id=payload,
                updated_at=now,
            )
        )


@pytest.fixture
def metadata_engine():
    with sa.create_engine(
        "sqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    ).begin() as connection:
        engine = connection.engine
        _init_database(connection)
    yield engine
    engine.dispose()


def _node(engine, **inputs):
    params = {"form_id": "orders", "organization_id": "org", **inputs}
    node = ReadMasterForm(
        user_id="user", project_id="project", task_id="task", node_id="reader", **params
    )
    node.metadata_connection = engine
    return node


def _assert_dtypes(frame):
    assert frame.dtypes.tolist() == [
        pd.Int64Dtype(),
        pd.Float64Dtype(),
        pd.BooleanDtype(),
        "datetime64[ns]",
        "datetime64[ns]",
        pd.StringDtype(),
        pd.StringDtype(),
    ]


def test_lazy_read_and_lifecycle_preserve_schema_and_visual_order(metadata_engine):
    queries = []

    @sa.event.listens_for(metadata_engine, "before_cursor_execute")
    def record_query(_connection, _cursor, statement, _parameters, _context, _executemany):
        queries.append(statement)

    node = _node(metadata_engine)
    node.process()
    metadata = node.infer_metadata()["output"]
    assert all("master_form_row_revisions" not in statement for statement in queries)
    assert [column.name for column in metadata.columns] == [field.name for field in _SCHEMA.fields]
    assert [column.dtype for column in metadata.columns] == [
        DataType.INT,
        DataType.FLOAT,
        DataType.BOOLEAN,
        DataType.DATETIME,
        DataType.DATETIME,
        DataType.STRING,
        DataType.STRING,
    ]
    assert metadata.columns[0].comment == "Stable order ID"
    assert metadata.columns[0].nullable is False
    assert metadata.columns[1].nullable is True
    assert all(column.index is False for column in metadata.columns)

    events = []
    frame = attach_lifecycle(
        node.output,
        OutputLifecycleHandlers(
            on_start=lambda: events.append("start"),
            on_partition=lambda part, index: events.append((index, len(part))),
            on_end=lambda: events.append("end"),
        ),
    ).compute(scheduler="threads")
    assert events == ["start", (0, 3), "end"]
    assert sum("master_form_row_revisions" in statement for statement in queries) == 1
    _assert_dtypes(frame)
    pd.testing.assert_series_equal(frame.dtypes, node.output.dtypes)
    assert list(frame.columns) == [field.name for field in _SCHEMA.fields]
    assert frame["ID"].tolist() == [_BIG_ID, 11, 12]
    assert frame["Сумма заказа"].iloc[:2].tolist() == [123.45, 1.0]
    assert frame["Paid"].isna().tolist() == [False, True, False]
    assert frame["Day"].iloc[0] == pd.Timestamp("2026-12-04")
    assert frame["Created"].iloc[0] == pd.Timestamp("2026-12-04 09:12:13")
    assert frame["Status"].iloc[:2].tolist() == ["new", "paid"]
    assert pd.isna(frame["Status"].iloc[2])
    assert frame["Memo"].iloc[0] == "Заказ"


def test_empty_and_historical_version(metadata_engine):
    empty = _node(metadata_engine, form_id="empty")
    empty.process()
    result = empty.output.compute()
    assert result.shape == (0, 7)
    _assert_dtypes(result)

    pinned = _node(metadata_engine, version_number=1)
    pinned.process()
    assert pinned.output.compute()["ID"].tolist() == [17, 11, 12, 15]


@pytest.mark.parametrize(
    ("inputs", "error"),
    [
        ({"form_id": "unknown"}, "was not found"),
        ({"form_id": "deleted"}, "is deleted"),
        ({"form_id": "foreign"}, "another organization"),
        ({"form_id": "no-active"}, "no active version"),
        ({"form_id": "inactive"}, "no ACTIVE version"),
        ({"version_number": 3}, "MIGRATING"),
        ({"version_number": 4}, "Version 4.*was not found"),
    ],
)
def test_invalid_form_version_or_scope(metadata_engine, inputs, error):
    with pytest.raises(ValueError, match=error):
        _node(metadata_engine, **inputs).process()


def test_pipeline_factory_forwards_task_organization(metadata_engine):
    task = SimpleNamespace(
        organization_id="org",
        user_id="user",
        project_id="project",
        task_id="task",
        project_settings=None,
        project_variables=None,
        mode=None,
    )
    processor = SimpleNamespace(
        task=task,
        refresh_node_metadata=None,
        data_store=None,
        data_index_store=None,
        metadata_store=None,
        metadata_index_store=None,
        execution_settings=None,
    )
    node = ReadMasterForm.from_pipeline_processor(
        pipeline_processor=processor, node_id="reader", form_id="foreign"
    )
    node.metadata_connection = metadata_engine
    with pytest.raises(ValueError, match="another organization"):
        node.infer_metadata()


def test_metadata_cache_key_tracks_data_schema_and_selected_version(metadata_engine):
    node = _node(metadata_engine)
    key = node.get_metadata_cache_key()
    assert key is not None and len(key) == 64
    assert key == _node(metadata_engine).get_metadata_cache_key()
    node.process()
    original_dask_name = node.output._name

    with metadata_engine.begin() as connection:
        connection.execute(
            _VERSIONS.update().where(_VERSIONS.c.id == "orders-2").values(data_rev=2)
        )
    next_run = _node(metadata_engine)
    data_key = next_run.get_metadata_cache_key()
    assert data_key != key
    next_run.process()
    assert next_run.output._name != original_dask_name
    assert node.get_metadata_cache_key() == key

    with metadata_engine.begin() as connection:
        connection.execute(
            _VERSIONS.update().where(_VERSIONS.c.id == "orders-2").values(schema_rev=2)
        )
    schema_key = _node(metadata_engine).get_metadata_cache_key()
    assert schema_key != data_key
    assert schema_key != _node(metadata_engine, version_number=1).get_metadata_cache_key()
    assert _node(metadata_engine, form_id=None).get_metadata_cache_key() is None


async def test_async_metadata_engine_and_lazy_partition():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_init_database)
        node = _node(engine)
        assert node.infer_metadata()["output"].columns[0].name == "ID"
        node.process()
        assert node.output.compute()["ID"].tolist() == [_BIG_ID, 11, 12]
    finally:
        await engine.dispose()


def test_inherited_string_values_canonicalize_after_zero_copy_type_upgrade():
    from src.modules.master_forms.domain.value_objects import FieldSpec, FormSchemaSnapshot
    from src.nodes.extract.read_master_form.reader import build_typed_dataframe

    schema = FormSchemaSnapshot(
        fields=(
            FieldSpec(field_id="f_bool", name="Активен", kind=FieldKind.BOOLEAN, nullable=False),
            FieldSpec(field_id="f_int", name="Код", kind=FieldKind.INT, nullable=False),
            FieldSpec(field_id="f_dec", name="Сумма", kind=FieldKind.DECIMAL, nullable=False),
            FieldSpec(field_id="f_date", name="Дата", kind=FieldKind.DATE, nullable=False),
        )
    )
    rows = [
        {"f_bool": "false", "f_int": "42", "f_dec": "12,50", "f_date": "10.12.2026"},
        {"f_bool": "да", "f_int": "7", "f_dec": "100", "f_date": "2026-12-11"},
    ]
    df = build_typed_dataframe(schema, rows)
    assert df["Активен"].tolist() == [False, True]
    assert df["Код"].tolist() == [42, 7]
    assert df["Сумма"].tolist() == [12.5, 100.0]
    assert df["Дата"].dt.strftime("%Y-%m-%d").tolist() == ["2026-12-10", "2026-12-11"]



def test_read_instant_retains_utc_dtype_with_or_without_rows():
    from src.nodes.extract.read_master_form.reader import (
        build_empty_dataframe,
        build_typed_dataframe,
    )

    schema = FormSchemaSnapshot((
        FieldSpec("t", "Timestamp", FieldKind.DATETIME, type_params={"time_semantics": "instant_v1"}),
        FieldSpec("d", "Day", FieldKind.DATE),
        FieldSpec("x", "Local", FieldKind.DATETIME),
    ))
    result = build_typed_dataframe(schema, [{
        "t": "2026-01-05T00:30:00+03:00", "d": "2026-01-05", "x": "2026-01-05T00:30:00"
    }])
    node = _node(None)
    node._read_spec = SimpleNamespace(schema=schema)
    metadata = node.infer_metadata()["output"].columns
    assert metadata[0].dtype_metadata.timezone == "UTC"
    assert metadata[1].dtype_metadata is None
    assert result.dtypes.equals(build_empty_dataframe(schema).dtypes)
    assert str(result.Timestamp.dtype) == "datetime64[us, UTC]"
    assert result.Timestamp[0] == pd.Timestamp("2026-01-04 21:30:00+00:00")
    assert result.Day[0] == pd.Timestamp("2026-01-05")
    assert result.Local[0] == pd.Timestamp("2026-01-05 00:30:00")
    with pytest.raises(ValueError, match="Timestamp"):
        build_typed_dataframe(schema, [{"t": "2026-01-05T00:30:00"}])
