"""Gateway wiring of project export/import: request parsing, archive streaming, upload limits."""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, field

import pytest
import sqlalchemy as sa
from fastapi import UploadFile
from usrak.core.security import hash_password

from services.gateway.routes.impl.project import transfer as transfer_impl

from src.enums import DVTDefaultRoles
from src.models import OrganizationRecord
from src.modules.pipeline_graph.infra.db_models import GraphNodeRecord
from src.modules.project.infra.db_models import ProjectRecord
from src.modules.project_transfer.domain.entities import BundleConnection
from src.modules.project_transfer.domain.exceptions import BundleTooLargeError, InvalidBundleError
from src.modules.project_transfer.domain.value_objects import (
    ExistingConnection,
    InstanceInfo,
    NodeTypeInfo,
)
from src.modules.project_transfer.infra.schemas import ExportRequestSchema
from src.modules.user.infra.db_models import UserRecord


@dataclass
class FakeConnections:
    ids: set[str] = field(default_factory=set)

    async def describe(self, connection_id, *, actor, ref):
        if connection_id not in self.ids:
            return None
        return BundleConnection(ref=ref, name="pg", kind="sql", type="postgresql")

    async def read_secrets(self, connection_id, *, actor):
        return {"password": "pw"} if connection_id in self.ids else None

    async def exists(self, connection_id, *, actor, expected_type=None):
        return connection_id in self.ids

    async def find_candidates(self, connection, *, actor):
        return [ExistingConnection(id=cid, name="pg", kind="sql", type="postgresql") for cid in sorted(self.ids)]

    async def create(self, connection, *, secrets, actor):
        self.ids.add("created")
        return "created"


class FakeNodeTypes:
    async def describe(self, node_name):
        return NodeTypeInfo(
            name=node_name,
            known=True,
            connection_input_names=("connection_id",) if node_name == "GetExistDBConnection" else (),
        )


class FakeInstance:
    def get(self):
        return InstanceInfo(instance_id="test-instance", version="0.0.0-test")


class FakeSchedulerClient:
    def __init__(self) -> None:
        self.unscheduled: list[str] = []
        self.scheduled: list[dict] = []

    async def unschedule_project(self, project_id):
        self.unscheduled.append(project_id)

    async def schedule_project(self, data):
        self.scheduled.append(data)


@pytest.fixture
async def admin_user(async_db_session) -> UserRecord:
    organization = OrganizationRecord(name="Transfer route org")
    user = UserRecord(
        email="transfer-admin@example.com",
        hashed_password=hash_password("Password123"),
        auth_provider="email",
        is_verified=True,
        is_active=True,
        role=DVTDefaultRoles.ADMIN.value,
        organization_id=organization.id,
    )
    async_db_session.add(organization)
    async_db_session.add(user)
    await async_db_session.commit()
    return user


@pytest.fixture
def fake_gateways(monkeypatch):
    connections = FakeConnections(ids={"conn-1"})
    monkeypatch.setattr(transfer_impl, "_connections_gateway", lambda user: connections)
    monkeypatch.setattr(transfer_impl, "_node_catalog", lambda session: FakeNodeTypes())
    monkeypatch.setattr(transfer_impl, "_instance_info", FakeInstance)
    return connections


async def _seed_project(session, user: UserRecord) -> ProjectRecord:
    project = ProjectRecord(name="Routed", user_id=user.id, organization_id=user.organization_id)
    session.add(project)
    await session.flush()
    session.add(
        GraphNodeRecord(
            ui_id="n1",
            type="custom",
            position_x=0,
            position_y=0,
            name="GetExistDBConnection",
            display_name="DB",
            input_values={"connection_id": {"__dvt_type": "const", "value": "conn-1"}},
            project_id=project.id,
            user_id=user.id,
            organization_id=user.organization_id,
        )
    )
    await session.commit()
    return project


async def _collect(response) -> bytes:
    chunks = [chunk async for chunk in response.body_iterator]
    return b"".join(chunk if isinstance(chunk, bytes) else chunk.encode() for chunk in chunks)


def _upload(data: bytes, name="bundle.dvtpkg") -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=name)


async def test_export_then_preview_then_import(async_db_session, admin_user, fake_gateways):
    project = await _seed_project(async_db_session, admin_user)
    scheduler = FakeSchedulerClient()

    response = await transfer_impl.export_route_impl(
        data=ExportRequestSchema(project_ids=[project.id], include_schedule=True, disable_schedule_after_export=True),
        session=async_db_session,
        user=admin_user,
        scheduler_client=scheduler,
    )

    assert response.media_type == "application/zip"
    assert response.headers["content-disposition"].startswith('attachment; filename="Routed.dvtpkg"')
    assert transfer_impl.EXPORT_WARNINGS_HEADER not in response.headers
    archive = await _collect(response)
    assert archive[:2] == b"PK"
    assert scheduler.unscheduled == []  # the project had no active schedule

    preview = await transfer_impl.preview_import_route_impl(
        file=_upload(archive),
        payload=json.dumps({"mode": "create"}),
        session=async_db_session,
        user=admin_user,
    )
    assert preview.projects[0].name == "Routed"
    assert preview.connections[0].candidates[0].id == "conn-1"
    assert preview.can_manage_schedules is True

    result = await transfer_impl.import_route_impl(
        file=_upload(archive),
        payload=json.dumps(
            {
                "mode": "create",
                "connections": {"connection-1": {"action": "use_existing", "connection_id": "conn-1"}},
            }
        ),
        session=async_db_session,
        user=admin_user,
        scheduler_client=scheduler,
    )

    imported_id = result.project_ids["project-1"]
    assert imported_id != project.id
    node = (
        await async_db_session.execute(sa.select(GraphNodeRecord).where(GraphNodeRecord.project_id == imported_id))
    ).scalar_one()
    assert node.input_values["connection_id"]["value"] == "conn-1"


async def test_import_rejects_bad_payload_empty_and_oversized_uploads(async_db_session, admin_user, fake_gateways, monkeypatch):
    with pytest.raises(InvalidBundleError):
        await transfer_impl.preview_import_route_impl(
            file=_upload(b"PK..."), payload="{not json", session=async_db_session, user=admin_user
        )
    with pytest.raises(InvalidBundleError):
        await transfer_impl.preview_import_route_impl(
            file=_upload(b""), payload=None, session=async_db_session, user=admin_user
        )

    monkeypatch.setattr(transfer_impl.config.OTHER, "PROJECT_TRANSFER_BUNDLE_MAX_SIZE_BYTES", 4)
    with pytest.raises(BundleTooLargeError):
        await transfer_impl.preview_import_route_impl(
            file=_upload(b"PK\x03\x04 too big"), payload=None, session=async_db_session, user=admin_user
        )


async def test_export_warnings_header_lists_schedule_outcomes(async_db_session, admin_user, fake_gateways, monkeypatch):
    project = await _seed_project(async_db_session, admin_user)

    class FailingScheduler(FakeSchedulerClient):
        async def unschedule_project(self, project_id):
            raise RuntimeError("scheduler down")

    from src.modules.project_transfer.domain.entities import ScheduleSnapshot
    from src.modules.project_transfer.infra.gateways import schedule as schedule_gateway

    async def fake_read(self, project_id):
        return ScheduleSnapshot(cron="0 0 * * *", mode="full")

    monkeypatch.setattr(schedule_gateway.ProjectSchedulerGateway, "read", fake_read)

    response = await transfer_impl.export_route_impl(
        data=ExportRequestSchema(project_ids=[project.id], include_schedule=True, disable_schedule_after_export=True),
        session=async_db_session,
        user=admin_user,
        scheduler_client=FailingScheduler(),
    )

    warnings = json.loads(response.headers[transfer_impl.EXPORT_WARNINGS_HEADER])
    assert warnings[0]["code"] == "schedule_disable_failed"
    await _collect(response)


async def test_zoned_bundle_requires_preview_and_preserves_zone(async_db_session, admin_user, fake_gateways):
    from datetime import UTC, datetime

    from src.modules.app_settings.infra.db_models import AppSettingValueRecord
    from src.modules.project.infra.db_models import ProjectScheduleRecord
    from src.modules.project.infra.schedule_calendar import preview
    from src.schemas.internal.project_scheduler import SchedulePreviewRequest

    project = await _seed_project(async_db_session, admin_user)
    async_db_session.add(ProjectScheduleRecord(
        project_id=project.id, cron="0 9 * * *", time_zone="Europe/Berlin",
    ))
    async_db_session.add(AppSettingValueRecord(key="runtime.zoned_schedules_enabled", value="true"))
    await async_db_session.commit()

    class Scheduler(FakeSchedulerClient):
        async def preview_schedule(self, data):
            return preview(SchedulePreviewRequest(**data), datetime.now(UTC))

        async def schedule_project_v2(self, data):
            self.scheduled.append(data)

    scheduler = Scheduler()
    args = {"session": async_db_session, "user": admin_user}
    archive = await _collect(await transfer_impl.export_route_impl(
        data=ExportRequestSchema(project_ids=[project.id], include_schedule=True),
        scheduler_client=scheduler, **args,
    ))
    shown = await transfer_impl.preview_import_route_impl(file=_upload(archive), payload=None, **args)
    assert shown.manifest.format_version == 2
    assert shown.projects[0].schedule_time_zone == "Europe/Berlin"
    assert len(shown.projects[0].schedule_next_runs) == 3
    payload = {
        "connections": {"connection-1": {"action": "use_existing", "connection_id": "conn-1"}},
        "schedule": {"import_schedule": True, "preview_tokens": {"project-1": "old"}},
    }
    with pytest.raises(InvalidBundleError, match="preview"):
        await transfer_impl.import_route_impl(
            file=_upload(archive), payload=json.dumps(payload), scheduler_client=scheduler, **args,
        )
    assert not scheduler.scheduled
    payload["schedule"]["preview_tokens"]["project-1"] = shown.projects[0].schedule_preview_token
    result = await transfer_impl.import_route_impl(
        file=_upload(archive), payload=json.dumps(payload), scheduler_client=scheduler, **args,
    )
    assert scheduler.scheduled[0]["project_id"] == result.project_ids["project-1"]
    assert scheduler.scheduled[0]["disabled"] is True
    assert scheduler.scheduled[0]["time_zone"] == "Europe/Berlin"


async def test_utc_bundle_cannot_overwrite_zoned_target_while_gate_closed(async_db_session, admin_user, fake_gateways):
    from src.modules.project.infra.db_models import ProjectScheduleRecord

    project = await _seed_project(async_db_session, admin_user)
    row = ProjectScheduleRecord(project_id=project.id, cron="0 9 * * *")
    async_db_session.add(row)
    await async_db_session.commit()
    scheduler = FakeSchedulerClient()
    args = {"session": async_db_session, "user": admin_user}
    archive = await _collect(await transfer_impl.export_route_impl(
        data=ExportRequestSchema(project_ids=[project.id], include_schedule=True),
        scheduler_client=scheduler, **args,
    ))
    row.time_zone = "Europe/Moscow"
    row.row_version += 1
    await async_db_session.commit()
    target = {"mode": "merge", "project_id": project.id}
    shown = await transfer_impl.preview_import_route_impl(file=_upload(archive), payload=json.dumps(target), **args)
    assert shown.manifest.format_version == 1
    assert shown.projects[0].schedule_time_zone == "UTC"
    assert "disabled" in shown.projects[0].schedule_error
    payload = {
        **target,
        "connections": {"connection-1": {"action": "use_existing", "connection_id": "conn-1"}},
        "schedule": {
            "import_schedule": True, "conflict": "overwrite",
            "preview_tokens": {"project-1": shown.projects[0].schedule_preview_token},
        },
    }
    with pytest.raises(InvalidBundleError, match="disabled"):
        await transfer_impl.import_route_impl(
            file=_upload(archive), payload=json.dumps(payload), scheduler_client=scheduler, **args,
        )
    count = await async_db_session.scalar(sa.select(sa.func.count()).select_from(GraphNodeRecord).where(
        GraphNodeRecord.project_id == project.id
    ))
    assert count == 1
    assert not scheduler.scheduled
