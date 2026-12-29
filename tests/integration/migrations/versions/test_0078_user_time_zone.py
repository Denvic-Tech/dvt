"""Upgrade from legacy users and race fresh Gateway seeds on PostgreSQL."""

import asyncio

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from testcontainers.community.postgres import PostgresContainer

import config
from src.modules.app_settings.public.time_zones import get_time_zone_settings, initialize_time_zone
from src.modules.user.infra.db_models import UserRecord

pytestmark = pytest.mark.docker_required


def _migrate(engine, revision, *, downgrade=False):
    cfg = Config(str(config.PROJECT.ALEMBIC_INI))
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        (command.downgrade if downgrade else command.upgrade)(cfg, revision)


async def _race(url):
    db = create_async_engine(url)
    make = async_sessionmaker(db)

    async def seed(name):
        async with make.begin() as session:
            return await initialize_time_zone(
                session, candidate=name, source="host", server_zone="UTC"
            )

    try:
        assert sorted(await asyncio.gather(seed("Europe/Moscow"), seed("Asia/Tokyo"))) == [False, True]
        async with make.begin() as session:
            snapshot = await get_time_zone_settings(session, lock=True)
            assert snapshot.time_zone in {"Europe/Moscow", "Asia/Tokyo"}
            assert snapshot.revision == 1
            assert snapshot.source == "host"
            assert await session.scalar(sa.text(
                "SELECT count(*) FROM app_setting_changes WHERE key='runtime.time_zone'"
            )) == 1
    finally:
        await db.dispose()


def _verify(engine):
    legacy_insert = sa.text("""
        INSERT INTO users (id, email, auth_provider, is_verified, is_active, role,
                           signed_up_at, organization_id)
        SELECT :id, :email, 'email', true, true, 'user', now(), id FROM organizations LIMIT 1
    """)
    _migrate(engine, "0077")
    with engine.begin() as conn:
        conn.execute(legacy_insert, dict(id="first", email="one@example.com"))
    _migrate(engine, "0078")
    with engine.begin() as conn:
        assert conn.execute(sa.text(
            "SELECT time_zone_mode, time_zone FROM users WHERE id='first'"
        )).one() == (None, None)
        conn.execute(sa.text("UPDATE users SET time_zone_mode='named', time_zone='Asia/Tokyo'"))
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
        conn.execute(sa.text("UPDATE users SET time_zone_mode='device'"))
    _migrate(engine, "0077", downgrade=True)
    with engine.begin() as conn:
        conn.execute(legacy_insert, dict(id="second", email="two@example.com"))
    _migrate(engine, "0078")
    with engine.begin() as conn:
        assert conn.execute(sa.select(
            UserRecord.time_zone_mode, UserRecord.time_zone
        ).order_by(UserRecord.id)).all() == [("named", "Asia/Tokyo"), (None, None)]
        conn.execute(sa.text("DELETE FROM users"))
    asyncio.run(_race(engine.url))


@pytest.mark.parametrize("image", ["postgres:15.3-alpine", "postgres:18-alpine"])
def test_preference_roundtrip_and_parallel_start(image):
    with PostgresContainer(image, driver="psycopg") as pg:
        engine = sa.create_engine(pg.get_connection_url())
        try:
            _verify(engine)
        finally:
            engine.dispose()
