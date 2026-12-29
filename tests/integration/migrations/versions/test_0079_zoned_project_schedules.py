"""Exercise migrated metadata and two schedulers with independent DB connections."""
import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from testcontainers.community.postgres import PostgresContainer

import config
from src.enums import DVTDefaultRoles
from src.managers import project_scheduler as mod
from src.models import OrganizationRecord
from src.modules.app_settings.infra.db_models import AppSettingValueRecord
from src.modules.project.infra.db_models import ProjectRecord, ProjectScheduleRunRecord, ScheduleOccurrenceRecord
from src.modules.user.infra.db_models import UserRecord
from src.schemas.internal.project_scheduler import ProjectScheduleV2ServicePatch, SchedulePreviewRequest

pytestmark = pytest.mark.docker_required
CURSOR = datetime(2026, 10, 25, tzinfo=UTC)


def _migrate(engine, target, *, down=False):
    cfg = Config(str(config.PROJECT.ALEMBIC_INI))
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        (command.downgrade if down else command.upgrade)(cfg, target)


@pytest.fixture(params=["postgres:15.3-alpine", "postgres:18-alpine"])
def db(request):
    with PostgresContainer(request.param, driver="psycopg") as pg:
        engine = sa.create_engine(pg.get_connection_url(), poolclass=sa.pool.NullPool)
        try:
            _migrate(engine, "0078")
            yield engine
        finally:
            engine.dispose()


@pytest.mark.asyncio
async def test_zoned_callbacks_upgrade_repair_rollback_and_reactivation(db, monkeypatch):
    engine = create_async_engine(db.url, connect_args={"options": "-c timezone=Asia/Kathmandu"})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as session:
        org = OrganizationRecord(name=str(uuid4()))
        session.add(org)
        await session.flush()
        actor = UserRecord(
            email=f"{org.id}@example.com", hashed_password="test", auth_provider="email",
            is_verified=True, is_active=True, role=DVTDefaultRoles.ADMIN.value, organization_id=org.id,
        )
        session.add(actor)
        await session.flush()
        project = ProjectRecord(name="clock", organization_id=org.id, user_id=actor.id)
        session.add(project)
        await session.flush()
        await session.execute(sa.text("""
            INSERT INTO project_schedules(id, project_id, cron, disabled, created_at, updated_at)
            VALUES ('s', :project, '30 2 * * *', false, now(), now())
        """), {"project": project.id})
    _migrate(db, "0079")
    monkeypatch.setattr(mod, "engine", engine)
    monkeypatch.setattr(mod, "_utcnow", lambda: CURSOR)
    manager = mod.ProjectSchedulerManager()
    manager.scheduler.start(paused=True)
    try:
        assert await manager.init_from_project_schedules() == 1
        before = await manager.get_scheduled_project(project.id)
        assert before.time_zone == "UTC" and before.next_run_time == CURSOR + timedelta(hours=2, minutes=30)
        stale_job = manager.get_job(project.id).kwargs
        req = SchedulePreviewRequest(project_id=project.id, cron=before.cron, time_zone="Europe/Berlin")
        preview = await manager.preview_schedule(req)
        patch = ProjectScheduleV2ServicePatch(
            expected_row_version=before.row_version, time_zone=req.time_zone,
            preview_token=preview.preview_token, scheduled_by_user_id=actor.id,
        )
        with pytest.raises(HTTPException) as conflict:
            await manager.save_v2(project.id, patch)
        assert conflict.value.status_code == 409
        async with sessions.begin() as session:
            session.add(AppSettingValueRecord(key="runtime.zoned_schedules_enabled", value="true"))
        after = await manager.save_v2(project.id, patch)
        assert after.next_run_time == CURSOR + timedelta(minutes=30)
        assert after.rule_revision == 2
        with db.begin() as conn:
            conn.exec_driver_sql("UPDATE app_setting_values SET value='false' WHERE key='runtime.zoned_schedules_enabled'")
        # Closing activation must preserve this rule. Concurrent actors contend for one row.
        monkeypatch.setattr(mod, "_utcnow", lambda: after.next_run_time)
        current = manager.get_job(project.id).kwargs
        await manager.start_scheduled_run(**stale_job)
        await asyncio.gather(*(manager.start_scheduled_run(**current) for _ in range(3)))
        latest = await manager.get_scheduled_project(project.id)
        assert latest.latest_occurrence.run_id == latest.latest_run_chain.run_id
        assert latest.latest_occurrence.local_slot == "2026-10-25T02:30"
        assert latest.latest_occurrence.offset_seconds == 7200
        assert latest.latest_occurrence.planned_at == CURSOR + timedelta(minutes=30)
        # Restart between folds and ensure the second 02:30 cannot re-enter.
        monkeypatch.setattr(mod, "_utcnow", lambda: CURSOR + timedelta(hours=1))
        manager.scheduler.remove_all_jobs()
        await manager.init_from_project_schedules()
        assert manager.get_job(project.id).next_run_time == datetime(2026, 10, 26, 1, 30, tzinfo=UTC)
        async with sessions() as session:
            for table in (ProjectScheduleRunRecord, ScheduleOccurrenceRecord):
                assert await session.scalar(sa.select(sa.func.count()).select_from(table)) == 1
        _migrate(db, "0078", down=True)
        with db.begin() as conn:
            assert conn.scalar(sa.text("SELECT disabled FROM project_schedules"))
        with pytest.raises(sa.exc.IntegrityError), db.begin() as conn:
            conn.exec_driver_sql("UPDATE project_schedules SET disabled=false")
        _migrate(db, "0079")
        restored = await manager.get_scheduled_project(project.id)
        assert restored.disabled and restored.time_zone == "Europe/Berlin"
        assert restored.latest_occurrence.id == latest.latest_occurrence.id
    finally:
        await manager.shutdown()
        await engine.dispose()
