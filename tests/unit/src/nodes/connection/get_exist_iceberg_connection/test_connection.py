from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.node_dsl import IO, IcebergConnectionRecord
from src.nodes.connection.get_exist_iceberg_connection import node as module


def _instance(monkeypatch, record):
    service = SimpleNamespace(get=AsyncMock(return_value=record))
    monkeypatch.setattr(module, "build_connection_service", lambda **kwargs: service)
    instance = object.__new__(module.GetExistIcebergConnection)
    instance.connection_id = "iceberg-1"
    instance._user_id = "user"
    monkeypatch.setattr(
        module.GetExistIcebergConnection, "_get_user", AsyncMock(return_value=object())
    )
    return instance


@pytest.mark.asyncio
async def test_resolves_iceberg_record(monkeypatch):
    record = SimpleNamespace(id="iceberg-1", name="Lake", kind="lakehouse", type="iceberg")

    result = await _instance(monkeypatch, record)._get_connection_from_db()

    assert isinstance(result, IcebergConnectionRecord)
    assert result.record is record
    assert (
        module.GetExistIcebergConnection.input_fields()["connection_id"].resolved_type
        == IO.ICEBERG_CONNECTION_ID
    )


@pytest.mark.asyncio
async def test_rejects_other_connection_types(monkeypatch):
    record = SimpleNamespace(id="s3-1", name="S3", kind="file", type="s3")

    with pytest.raises(TypeError, match="not an Iceberg connection"):
        await _instance(monkeypatch, record)._get_connection_from_db()
