from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from src.clients.scheduler_client import SchedulerClient
from src.modules.project.domain.calendar import schedule_edit_version
from src.modules.project.infra.db_models import ProjectScheduleRecord
from src.modules.project_transfer.domain.entities import ScheduleSnapshot
from src.modules.project_transfer.domain.gateways import ScheduleGateway
from src.modules.project_transfer.domain.value_objects import TransferActor


def _enum_value(value) -> str:
    return str(getattr(value, "value", value))


class ProjectSchedulerGateway(ScheduleGateway):
    """Reads schedules from the shared table, writes through the Project Scheduler service."""

    def __init__(self, session: AsyncSession, client: SchedulerClient) -> None:
        self._session = session
        self._client = client
        self._versions: dict[str, int] = {}
        self._forecasts: dict[tuple[str, str], tuple[datetime, ...]] = {}

    def version_for(self, project_id: str | None) -> int | None:
        return self._versions.get(project_id) if project_id else None

    def expect_forecast(self, schedule: ScheduleSnapshot, instants: tuple[datetime, ...]) -> None:
        self._forecasts[schedule.cron, schedule.time_zone] = instants

    async def read(self, project_id: str) -> ScheduleSnapshot | None:
        record = (
            await self._session.execute(
                sa.select(ProjectScheduleRecord).where(ProjectScheduleRecord.project_id == project_id)
            )
        ).scalars().first()
        if record is None:
            return None
        self._versions[project_id] = schedule_edit_version(record.id, record.row_version)
        return ScheduleSnapshot(
            time_zone=record.time_zone,
            cron=record.cron,
            mode=_enum_value(record.mode),
            force_exec=record.force_exec,
            max_retries=record.max_retries,
            retry_delay_seconds=record.retry_delay_seconds,
            retry_backoff=_enum_value(record.retry_backoff),
            retry_max_delay_seconds=record.retry_max_delay_seconds,
            disabled=record.disabled,
        )

    async def disable(self, project_id: str) -> None:
        version = self._versions.get(project_id)
        if version is None:
            raise ValueError("Exported schedule version is unavailable")
        await self._client.patch_project_schedule_v2(
            project_id, {"expected_row_version": version, "disabled": True}
        )

    async def apply(
        self,
        project_id: str,
        schedule: ScheduleSnapshot,
        *,
        enabled: bool,
        actor: TransferActor,
        replace_existing: bool,
    ) -> None:
        preview = await self._client.preview_schedule({
            "project_id": project_id, "cron": schedule.cron, "time_zone": schedule.time_zone,
        })
        expected = self._forecasts.get((schedule.cron, schedule.time_zone))
        if expected is not None and tuple(i.planned_at for i in preview.next_runs) != expected:
            raise ValueError("Forecast changed. Review and apply the schedule separately.")
        version = self._versions.get(project_id)
        await self._client.schedule_project_v2(
            {
                "time_zone": schedule.time_zone,
                "preview_token": preview.preview_token,
                **({"expected_row_version": version} if version is not None and replace_existing else {}),
                "project_id": project_id,
                "cron": schedule.cron,
                "mode": schedule.mode,
                "force_exec": schedule.force_exec,
                "max_retries": schedule.max_retries,
                "retry_delay_seconds": schedule.retry_delay_seconds,
                "retry_backoff": schedule.retry_backoff,
                "retry_max_delay_seconds": schedule.retry_max_delay_seconds,
                "disabled": not enabled,
                "scheduled_by_user_id": actor.user_id,
            }
        )
