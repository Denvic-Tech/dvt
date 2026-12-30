from collections import defaultdict
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from db_connection import ConnectionRecord
from dvt_extension_api.v1.gateway import OneCRevisionError
from dvt_extension_api.v1.metadata import OneCMetadata
from dvt_extension_api.v1.node import IO, BaseNode, InputField, OneCConnectionRecord

from src.modules.db_connection import DVTStoredConnectionRecord
from src.modules.extension_management.domain.value_objects import ONE_C_EXTENSION
from src.modules.extension_management.infra.runtime import registry as extensions
from src.modules.project_transfer.infra.gateways.node_types import _connection_input_names
from src.node_dsl.core.input_values import NodeInputConstantValue, NodeInputLinkValue
from src.node_dsl.registry import definitions, nodes
from src.node_dsl.runtime.integrations import one_c
from src.nodes.connection.get_exist_one_c_connection import NODE_CLASS
from src.nodes.connection.get_exist_s3_connection import GetExistS3Connection
from src.pipeline.validation import validate_pipeline
from src.schemas.internal import NodeData


class ExampleOneCReader(BaseNode):
    OUTPUT_NODE = True
    connection_1c: OneCConnectionRecord = InputField()

    async def process(self):
        pass


class LegacyOneCReader(BaseNode):
    OUTPUT_NODE = True
    connection_1c: OneCConnectionRecord | None = InputField(default=None)

    async def process(self):
        pass


@pytest.fixture
def catalog(monkeypatch):
    monkeypatch.setattr(extensions, "_EXTENSIONS", {})
    monkeypatch.setattr(nodes, "NODE_CLASSES", {})
    monkeypatch.setattr(definitions, "NODE_DEFINITIONS", defaultdict(dict))
    for cls in (NODE_CLASS, ExampleOneCReader, LegacyOneCReader, GetExistS3Connection):
        nodes.add(cls)
        definitions.build(cls)


@pytest.mark.parametrize(
    ("kind", "utc_time"),
    [
        ("one_c_odata", None),
        ("one_c_web", datetime(2026, 1, 1, 12, 0, 0, 446860, tzinfo=UTC)),
        ("one_c_odata", datetime(2026, 1, 1, 9, 0, 0, 446860, tzinfo=UTC)),
    ],
)
def test_revision_check_detects_edits_and_deletion(monkeypatch, catalog, kind, utc_time):
    extensions.add(
        extensions.RegisteredExtension(
            name=ONE_C_EXTENSION,
            version="1",
            connection_types_ready=True,
            backend={"connection_types": [kind]},
        )
    )
    raw_time = datetime(2026, 1, 1, 12, 0, 0, 446860)
    table = DVTStoredConnectionRecord.__table__
    db = sa.create_engine("sqlite://")
    monkeypatch.setattr(one_c, "engine", db)
    table.create(db)
    with db.begin() as conn:
        conn.execute(
            table.insert().values(
                id="revision-test",
                name="ERP",
                user_id="user",
                organization_id="org",
                kind="one_c",
                type=kind,
                properties_json={},
                labels_json={},
                metadata_json={},
                extra_json={},
                secrets_ciphertext="opaque",
                created_at=datetime(2026, 1, 1),
                updated_at=raw_time,
                updated_at_utc=utc_time,
            )
        )
    current = utc_time or raw_time
    one_c.ensure_current_revision("revision-test", current.isoformat(), kind)
    changed = current + timedelta(microseconds=1)
    field = table.c.updated_at_utc if utc_time else table.c.updated_at
    with db.begin() as conn:
        conn.execute(table.update().values({field: changed}))
    with pytest.raises(OneCRevisionError):
        one_c.ensure_current_revision("revision-test", current.isoformat(), kind)
    one_c.ensure_current_revision("revision-test", changed.isoformat(), kind)
    with db.begin() as conn:
        conn.execute(table.update().values(deleted_at=datetime(2026, 1, 3)))
    with pytest.raises(OneCRevisionError):
        one_c.ensure_current_revision("revision-test", changed.isoformat(), kind)
    db.dispose()


def test_empty_legacy_port_is_not_a_literal_connection(catalog):
    node = NodeData(
        name="LegacyOneCReader",
        inputs={"connection_1c": NodeInputConstantValue(value=None)},
    )
    assert validate_pipeline({"legacy": node}).is_valid
    node.inputs["connection_1c"] = NodeInputConstantValue(value={"connection_id": "id"})
    assert not validate_pipeline({"legacy": node}).is_valid


def test_typed_edges_and_palette(catalog):
    assert not definitions.get(NODE_CLASS.__name__).visible
    assert _connection_input_names(NODE_CLASS.__name__) == ("connection_id",)
    extensions.add(
        extensions.RegisteredExtension(
            name=ONE_C_EXTENSION,
            version="1",
            connection_types_ready=True,
            backend={"connection_types": ["one_c_odata"]},
        )
    )
    definition = definitions.get(NODE_CLASS.__name__)
    assert definition.visible
    assert definition.input_definitions["connection_id"].type == IO.ONE_C_CONNECTION_ID
    assert definition.output_definitions["connection"].type == IO.ONE_C_CONNECTION
    link = NodeInputLinkValue(node_id="catalog", output_name="connection")
    graph = {
        "catalog": NodeData(
            name=NODE_CLASS.__name__, inputs={"connection_id": NodeInputConstantValue(value="id")}
        ),
        "read": NodeData(name=ExampleOneCReader.__name__, inputs={"connection_1c": link}),
    }
    assert validate_pipeline(graph).is_valid
    graph["catalog"].name = "GetExistS3Connection"
    assert not validate_pipeline(graph).is_valid
    graph["catalog"].name = NODE_CLASS.__name__
    for invalid in ("id", {"url": "https://example.test"}):
        graph["read"].inputs["connection_1c"] = NodeInputConstantValue(value=invalid)
        assert not validate_pipeline(graph).is_valid
    graph["read"].inputs.clear()
    assert not validate_pipeline(graph).is_valid
    extensions.clear()
    assert not definitions.get(NODE_CLASS.__name__).visible


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["one_c_odata", "one_c_web"])
async def test_metadata_is_a_projection_and_is_resolved_again(monkeypatch, kind):
    now = datetime.now(UTC)
    record = ConnectionRecord(
        id="id",
        name="ERP",
        kind="one_c",
        type=kind,
        properties={"url": "https://example.test/erp"},
        secrets={"login": "private-user", "password": "private-password"},
        created_at=now,
        updated_at=now,
    )
    node = object.__new__(NODE_CLASS)
    connection = OneCConnectionRecord(record)
    monkeypatch.setattr(NODE_CLASS, "_resolve", AsyncMock(return_value=connection))
    await node.process()
    assert node.connection is connection
    metadata = (await node.infer_metadata())["connection"]
    assert isinstance(metadata, OneCMetadata)
    assert metadata.model_dump(mode="json") == {
        "type": "ONE_C",
        "connection_id": "id",
        "connection_type": kind,
        "name": "ERP",
        "connection_revision": now.isoformat(),
    }
    monkeypatch.setattr(NODE_CLASS, "_resolve", AsyncMock(side_effect=ValueError("denied")))
    with pytest.raises(ValueError, match="denied"):
        await node.infer_metadata()
    record.type = "postgres"
    with pytest.raises(TypeError):
        OneCConnectionRecord(record)
