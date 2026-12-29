"""Run the real migration path and reconciler against isolated PostgreSQL clocks."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from testcontainers.community.postgres import PostgresContainer

from services.gateway.event_clocks import backfill, create_indexes, status
from services.gateway.routes.project.clock_holds import (
    ClockCorrection,
    list_clock_holds,
    resolve_clock_hold,
)

from src.crud.project_schedule_run import protect_unresolved_chains
from src.enums import DVTDefaultRoles
from src.managers import project_scheduler as scheduler
from src.models import ClockResolutionRecord, OrganizationRecord
from src.modules.project.domain import ProjectScheduleRunStatus as State
from src.modules.project.infra.db_models import (
    ProjectRecord,
    ProjectScheduleRecord,
    ProjectScheduleRunRecord as Run,
)
from src.modules.user.infra.db_models import UserRecord
from src.utils.cleanup import clean_old_logs

import config

pytestmark = pytest.mark.docker_required
DUE = datetime(2026, 1, 5, 9, tzinfo=UTC)


def migrate(engine, target="head", *, downgrade=False):
    cfg = Config(str(config.PROJECT.ALEMBIC_INI))
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        (command.downgrade if downgrade else command.upgrade)(cfg, target)


@pytest.fixture(scope="module", params=["postgres:15.3-alpine", "postgres:18-alpine"])
def db(request):
    with PostgresContainer(request.param, driver="psycopg") as pg:
        engine = sa.create_engine(pg.get_connection_url(), poolclass=sa.pool.NullPool)
        try:
            migrate(engine, "0076")
            yield engine
        finally:
            engine.dispose()


def test_history_and_retention(db):
    old_log = sa.text("""
        INSERT INTO logs (id, created_at, level, service_name, message)
        VALUES (:id, :raw, :level, 'example', 'synthetic')
    """)
    with db.begin() as conn:
        for key, raw in (
            ("a", "2026-01-05 12:00:00"),
            ("b", "2026-01-05 13:00:00"),
            ("c", "2026-03-29 02:30:00"),
            ("d", "2026-10-25 02:30:00"),
            ("e", "2026-10-26 02:30:00"),
        ):
            conn.execute(
                old_log, {"id": key, "raw": raw, "level": "ERROR" if key == "b" else "INFO"}
            )
    migrate(db, "0077")
    create_indexes(db)
    create_indexes(db)
    assert all(status(db)["indexes"].values())
    scope = {
        "batch_id": "test-moscow",
        "table": "logs",
        "field": "created_at",
        "zone": "Europe/Moscow",
        "actor": "operator",
        "evidence": "writer log 123",
        "start": datetime(2026, 1, 1),
        "end": datetime(2026, 2, 1),
        "limit": 1,
    }
    first = backfill(db, **scope)
    assert first["resolved"] == 1 and not first["complete"]
    with pytest.raises(ValueError, match="scope"):
        backfill(db, **{**scope, "zone": "UTC"})
    while not (page := backfill(db, **scope))["complete"]:
        pass
    assert page["resolved"] == 2
    assert backfill(db, **scope) == page
    result = backfill(
        db,
        **{
            **scope,
            "batch_id": "test-berlin",
            "zone": "Europe/Berlin",
            "limit": 100,
            "start": datetime(2026, 3, 1),
            "end": datetime(2026, 10, 26),
        },
    )
    assert result["unresolved"] == 2
    with db.begin() as conn:
        assert conn.scalar(sa.text("SELECT created_at_utc FROM logs WHERE id='a'")) == DUE
        assert conn.scalar(sa.text("SELECT count(*) FROM event_clock_resolutions")) == 2
        conn.exec_driver_sql("SET LOCAL timezone = 'UTC'")
        conn.exec_driver_sql("SET LOCAL dvt.clock_writer = 'utc_v1'")
        conn.execute(old_log, {"id": "f", "raw": "2026-02-12 09:00:00", "level": "INFO"})
        assert conn.scalar(sa.text("SELECT created_at_utc FROM logs WHERE id='f'")) is not None
    migrate(db, "0076", downgrade=True)
    with db.begin() as conn:
        conn.exec_driver_sql("UPDATE logs SET created_at='2026-02-15 15:00:00' WHERE id='f'")
    migrate(db)
    assert status(db)["counts"]["logs"]["created_at_unresolved"] == 4
    assert clean_old_logs(engine=db, threshold=DUE + timedelta(hours=2), batch_size=1) == 1
    assert clean_old_logs(engine=db, threshold=DUE + timedelta(days=365), batch_size=None) == 0
    with db.begin() as conn:
        assert set(conn.scalars(sa.text("SELECT id FROM logs"))) == {"b", "c", "d", "e", "f"}


async def new_chain(session, *, number=1):
    org = OrganizationRecord(name=str(uuid4()))
    session.add(org)
    await session.flush()
    user = UserRecord(
        email=f"{org.id}@example.com",
        hashed_password="test",
        auth_provider="email",
        is_verified=True,
        is_active=True,
        role=DVTDefaultRoles.ADMIN.value,
        organization_id=org.id,
    )
    session.add(user)
    await session.flush()
    project = ProjectRecord(name="clock", organization_id=org.id, user_id=user.id)
    session.add(project)
    await session.flush()
    schedule = ProjectScheduleRecord(project_id=project.id, cron="0 9 * * *")
    session.add(schedule)
    await session.flush()
    run = Run(
        schedule_id=schedule.id,
        status=State.WAITING_RETRY,
        max_retries=1,
        attempt_number=number,
        scheduled_at=DUE - timedelta(minutes=2),
        next_retry_at=DUE,
    )
    session.add(run)
    await session.flush()
    return run, user


@pytest.mark.asyncio
@pytest.mark.parametrize("zone", ["UTC", "Europe/Moscow", "America/New_York"])
async def test_retry_and_start_lease(db, monkeypatch, zone):
    migrate(db)
    engine = create_async_engine(db.url, connect_args={"options": f"-c timezone={zone}"})
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(scheduler, "engine", engine)
    manager = scheduler.ProjectSchedulerManager()
    enqueue = AsyncMock()
    monkeypatch.setattr(manager, "_enqueue_attempt", enqueue)
    try:
        async with session_factory.begin() as session:
            run, _ = await new_chain(session)
        async with session_factory.begin() as session:
            stored = await session.get(Run, run.id)
            assert stored.next_retry_at == DUE.replace(tzinfo=None)
            assert stored.next_retry_at_utc == DUE
        for delta in (-1, 0, 1, 59, 60):
            monkeypatch.setattr(
                scheduler, "_utcnow", lambda offset=delta: DUE + timedelta(seconds=offset)
            )
            await manager.reconcile_once()
            assert enqueue.await_count == int(delta >= 0)
            async with session_factory.begin() as session:
                stored = await session.get(Run, run.id)
                if 0 <= delta < 60:
                    assert stored.status == State.STARTING
                    assert stored.attempt_started_at_utc == DUE
                if delta == 60:
                    assert stored.status == State.ERROR
                    assert stored.finished_at_utc == DUE + timedelta(seconds=60)
                    assert stored.next_retry_at_utc is None and stored.next_retry_at is None
        enqueue.assert_awaited_once_with(run_id=run.id, attempt_number=2)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_hold_and_audited_resolution(db):
    migrate(db)
    engine = create_async_engine(db.url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions.begin() as session:
            run, user = await new_chain(session)
        async with sessions.begin() as session:
            await session.execute(
                sa.text("""
                UPDATE project_schedule_runs SET next_retry_at='2026-01-05 12:00'
                WHERE id=:id
            """),
                {"id": run.id},
            )
            assert await protect_unresolved_chains(session) == 1
            assert await protect_unresolved_chains(session) == 0
        async with sessions.begin() as session:
            (hold,) = await list_clock_holds(session, user, 50)
            other = SimpleNamespace(organization_id="another", role=user.role, id="other")
            assert await list_clock_holds(session, other, 50) == []
            request = ClockCorrection(
                fingerprint=hold.fingerprint,
                instant=DUE,
                source_zone="Europe/Moscow",
                evidence="verified original system time",
            )
            with pytest.raises(HTTPException) as error:
                await resolve_clock_hold(
                    run.id, request.model_copy(update={"fingerprint": "0" * 64}), session, user
                )
            assert error.value.status_code == 409
        async with sessions() as session:
            await resolve_clock_hold(run.id, request, session, user)
        async with sessions() as session:
            stored = await session.get(Run, run.id)
            assert stored.clock_hold_reason is None and stored.next_retry_at_utc == DUE
            assert stored.next_retry_at.hour == 12 and stored.attempt_number == 1
            assert (
                await session.scalar(
                    sa.select(ClockResolutionRecord.actor).where(
                        ClockResolutionRecord.actor == user.id
                    )
                )
                == user.id
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_dvt_options_survive_recycle_and_do_not_leak_to_customer_sessions(db):
    # Reuse the actual DSN query on a database with a deliberately different default zone.
    with db.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        c.exec_driver_sql("ALTER ROLE CURRENT_USER SET timezone TO 'Asia/Tokyo'")
    dvt_url = db.url.update_query_dict(sa.engine.make_url(config.POSTGRES.DATABASE_URL).query)
    sync = sa.create_engine(dvt_url, pool_recycle=0)
    engine = create_async_engine(dvt_url, pool_recycle=0)
    check = sa.text("SELECT current_setting('TimeZone'), current_setting('dvt.clock_writer', true)")
    try:
        for _ in range(2):
            with sync.connect() as c:
                assert c.execute(check).one() == ("UTC", "utc_v1")
            async with engine.connect() as c:
                assert (await c.execute(check)).one() == ("UTC", "utc_v1")
        with db.connect() as customer:
            assert customer.execute(check).one() == ("Asia/Tokyo", None)
    finally:
        with db.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
            c.exec_driver_sql("ALTER ROLE CURRENT_USER RESET timezone")
        sync.dispose()
        await engine.dispose()


@pytest.mark.asyncio
async def test_held_rows_do_not_occupy_due_batch_or_mask_a_late_task(db):
    from src.crud.project_schedule_run import get_reconcilable_runs
    from src.modules.task_execution.domain.types import TaskExecutionStatus
    from src.modules.task_execution.infra.db_models import TaskRecord

    migrate(db)
    engine = create_async_engine(db.url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as session:
            eligible, user = await new_chain(session)
            projects = [
                ProjectRecord(
                    name=f"hold {i}", user_id=user.id, organization_id=user.organization_id
                )
                for i in range(scheduler.RECONCILE_BATCH_SIZE + 1)
            ]
            session.add_all(projects)
            await session.flush()
            schedules = [ProjectScheduleRecord(project_id=p.id, cron="0 * * * *") for p in projects]
            session.add_all(schedules)
            await session.flush()
            waiting = [
                Run(
                    schedule_id=s.id,
                    status=State.STARTING,
                    scheduled_at=DUE,
                    attempt_number=1,
                    attempt_started_at=DUE.replace(tzinfo=None),
                )
                for s in schedules
            ]
            session.add_all(waiting)
            await session.flush()
            assert await protect_unresolved_chains(session) == len(waiting)
            due = await get_reconcilable_runs(
                session, now=DUE, limit=scheduler.RECONCILE_BATCH_SIZE
            )
            assert eligible.id in {r.id for r in due}
            assert not {r.id for r in waiting}.intersection(r.id for r in due)
            session.add(
                TaskRecord(
                    task_id=str(uuid4()),
                    schedule_run_id=waiting[0].id,
                    schedule_attempt=1,
                    project_id=projects[0].id,
                    user_id=user.id,
                    organization_id=user.organization_id,
                    mode=eligible.mode,
                    status=TaskExecutionStatus.SUCCESS,
                )
            )
            await session.flush()
            due = await get_reconcilable_runs(
                session, now=DUE, limit=scheduler.RECONCILE_BATCH_SIZE
            )
            assert waiting[0].id in {r.id for r in due}
            await session.rollback()
    finally:
        await engine.dispose()
