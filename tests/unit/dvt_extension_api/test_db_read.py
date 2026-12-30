from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from db_connection import ConnectionDraft
from dvt_extension_api.v1 import db_read
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import OrganizationRecord
from src.modules.db_connection.infra.db_models import DVTStoredConnectionRecord
from src.modules.user.infra.db_models import UserRecord
from src.modules.user.infra.repositories import SQLAlchemyUserRepository
from src.node_dsl.connection_types import SqlConnectionRecord


@pytest.fixture
async def catalog(async_test_db_engine, monkeypatch):
    key = Fernet.generate_key()
    monkeypatch.setattr(db_read, "async_engine", async_test_db_engine)
    monkeypatch.setattr(
        db_read, "config", SimpleNamespace(SECURITY=SimpleNamespace(FERNET_KEY=key))
    )
    async with AsyncSession(async_test_db_engine, expire_on_commit=False) as session:
        org = OrganizationRecord(name="Test")
        session.add(org)
        await session.commit()
        owner, other = [
            UserRecord(
                email=f"{name}@example.com",
                hashed_password="unused",
                auth_provider="email",
                is_verified=True,
                is_active=True,
                role="user",
                organization_id=org.id,
            )
            for name in ("owner", "other")
        ]
        session.add_all([owner, other])
        await session.commit()

    service = db_read.build_connection_service(
        engine=async_test_db_engine,
        fernet_key=key,
        user_repository_factory=SQLAlchemyUserRepository,
    )
    record = await service.create(
        ConnectionDraft(
            name="Receiver",
            kind="sql",
            type="postgres",
            driver="psycopg",
            driver_options=None,
            properties={"host": "db.test", "port": 5432, "database": "test", "username": "reader"},
            secrets={"password": "test-secret"},
        ),
        actor=owner,
    )
    return record.id, owner, other


async def test_gateway_and_worker_resolve_sql_with_catalog_permissions(catalog):
    connection_id, owner, other = catalog
    for context in ({"user": owner}, {"user_id": owner.id}):
        sql = await db_read.resolve_sql_connection(connection_id, **context)
        assert isinstance(sql, SqlConnectionRecord)
        assert sql.id == connection_id
        assert sql.secrets["password"] == "test-secret"
        assert "test-secret" not in repr(sql)
        assert "db.test" not in str(sql)
    for context in ({"user": other}, {"user_id": other.id}, {"user_id": "missing"}):
        with pytest.raises(ValueError, match="not found or access denied"):
            await db_read.resolve_sql_connection(connection_id, **context)


async def test_worker_rechecks_role_on_each_run(catalog, async_test_db_engine):
    connection_id, _, other = catalog
    change_role = update(UserRecord).where(UserRecord.id == other.id)
    async with AsyncSession(async_test_db_engine) as session:
        await session.execute(change_role.values(role="admin"))
        await session.commit()
        sql = await db_read.resolve_sql_connection(connection_id, user_id=other.id)
        assert sql.id == connection_id
        await session.execute(change_role.values(role="user"))
        await session.commit()
    with pytest.raises(ValueError, match="not found or access denied"):
        await db_read.resolve_sql_connection(connection_id, user_id=other.id)


@pytest.mark.parametrize("flag", ["is_active", "is_verified"])
async def test_worker_rechecks_user_on_each_run(catalog, async_test_db_engine, flag):
    connection_id, owner, _ = catalog
    await db_read.resolve_sql_connection(connection_id, user_id=owner.id)
    async with AsyncSession(async_test_db_engine) as session:
        await session.execute(
            update(UserRecord).where(UserRecord.id == owner.id).values({flag: False})
        )
        await session.commit()
        user = await session.get(UserRecord, owner.id)
        assert not getattr(user, flag)
    with pytest.raises(ValueError, match="not found or access denied"):
        await db_read.resolve_sql_connection(connection_id, user_id=owner.id)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("deleted_at", datetime.now(UTC), "not found or access denied"),
        ("kind", "file", "Select a SQL connection"),
        ("properties_json", {"host": "private.test"}, "Repair the SQL connection"),
        ("secrets_ciphertext", "broken", "Repair the SQL connection"),
        ("extra_json", "private.test", "Could not load the SQL connection"),
    ],
)
async def test_deleted_non_sql_or_damaged_records(
    catalog, async_test_db_engine, field, value, message
):
    connection_id, owner, _ = catalog
    async with AsyncSession(async_test_db_engine) as session:
        record = await session.get(DVTStoredConnectionRecord, connection_id)
        setattr(record, field, value)
        await session.commit()
    with pytest.raises(ValueError, match=message) as error:
        await db_read.resolve_sql_connection(connection_id, user=owner)
    assert "private.test" not in str(error.value)
    assert "test-secret" not in str(error.value)


async def test_requires_id_and_exactly_one_execution_identity():
    with pytest.raises(ValueError, match="exactly one"):
        await db_read.resolve_sql_connection("connection")
    with pytest.raises(ValueError, match="exactly one"):
        await db_read.resolve_sql_connection("connection", user=object(), user_id="owner")
    with pytest.raises(ValueError, match="authenticated Gateway user"):
        await db_read.resolve_sql_connection("connection", user=object())
    with pytest.raises(ValueError, match="task user ID"):
        await db_read.resolve_sql_connection("connection", user_id=" ")
    with pytest.raises(ValueError, match="connection ID"):
        await db_read.resolve_sql_connection(" ", user_id="owner")
