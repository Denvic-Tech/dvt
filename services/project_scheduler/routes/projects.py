from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query

from services.project_scheduler.deps import ProjectSchedulerManager, get_project_scheduler_manager

from src.modules.project.infra.http_schemas import ScheduleResponse
from src.modules.project.infra.http_schemas.scheduling import reject_legacy_calendar_fields
from src.schemas.internal.project_scheduler import (
    ProjectSchedulePatchRequest,
    ProjectScheduleResponse,
    ProjectScheduleServiceRequest,
    ProjectScheduleV2ServicePatch,
    ProjectScheduleV2ServiceRequest,
    ScheduleCapabilities,
    SchedulePreviewRequest,
    SchedulePreviewResponse,
    ScheduleSuspensionServiceRequest,
)

Manager = Annotated[ProjectSchedulerManager, Depends(get_project_scheduler_manager)]

router = r = APIRouter(
    prefix="/projects",
    tags=["Tasks"],
)


@r.post("/schedule", response_model=ScheduleResponse, dependencies=[Depends(reject_legacy_calendar_fields)])
async def schedule(
        project: ProjectScheduleServiceRequest,
        project_scheduler_manager: Manager,
):
    """
    Запланировать выполнение проекта по расписанию (crontab)
    """

    await project_scheduler_manager.schedule_project(
        project_id=project.project_id,
        cron=project.cron,
        scheduled_by_user_id=project.scheduled_by_user_id,
        mode=project.mode,
        force_exec=project.force_exec,
        max_retries=project.max_retries,
        retry_delay_seconds=project.retry_delay_seconds,
        retry_backoff=project.retry_backoff,
        retry_max_delay_seconds=project.retry_max_delay_seconds,
        disabled=project.disabled,
    )

    return ScheduleResponse(
        success=True,
        message=f"Project scheduled with cron '{project.cron}'",
        project_id=project.project_id
    )


@r.patch("/schedule/{project_id}", response_model=ScheduleResponse, dependencies=[Depends(reject_legacy_calendar_fields)])
async def patch_schedule(
        project_id: str,
        patch: ProjectSchedulePatchRequest,
        project_scheduler_manager: Manager,
):
    """
    Частично обновить существующее расписание выполнения проекта
    """

    await project_scheduler_manager.patch_project_schedule(project_id=project_id, patch=patch)

    return ScheduleResponse(
        success=True,
        message="Project schedule updated",
        project_id=project_id
    )


@r.post("/unschedule/{project_id}", response_model=ScheduleResponse)
async def unschedule(
        project_id: str,
        project_scheduler_manager: Manager,
):
    """
    Удалить расписание проекта
    """

    await project_scheduler_manager.unschedule_project(project_id)

    return ScheduleResponse(
        success=True,
        message="Project unscheduled",
        project_id=project_id
    )


@r.delete("/schedule/{project_id}", response_model=ScheduleResponse)
async def delete_schedule(
        project_id: str,
        project_scheduler_manager: Manager,
):
    """
    Полностью удалить расписание проекта
    """

    await project_scheduler_manager.delete_project_schedule(project_id)

    return ScheduleResponse(
        success=True,
        message="Project schedule deleted",
        project_id=project_id
    )


@r.get("/scheduled/", response_model=list[ProjectScheduleResponse])
async def get_scheduled_projects(
        scheduler_manager: Manager,
        organization_id: str | None = None,
):
    """
    Список расписаний проектов
    """
    return await scheduler_manager.get_scheduled_projects(organization_id=organization_id)


def _check_calendar_version(x_dvt_calendar: Annotated[str, Header()]) -> None:
    from src.modules.project.infra.schedule_calendar import calculation_version
    if x_dvt_calendar != calculation_version():
        raise HTTPException(409, "Gateway and scheduler calendar versions differ")


v2 = APIRouter(prefix="/v2")
calendar_compatibility = [Depends(_check_calendar_version)]


@v2.get("/capabilities", response_model=ScheduleCapabilities, dependencies=calendar_compatibility)
async def capabilities(manager: Manager):
    return await manager.capabilities()


@v2.get("/scheduled", response_model=list[ProjectScheduleResponse])
async def get_scheduled_projects_v2(manager: Manager, organization_id: str | None = None):
    return await manager.get_scheduled_projects(organization_id=organization_id)


@v2.post("/preview", response_model=SchedulePreviewResponse, dependencies=calendar_compatibility)
async def preview_schedule(request: SchedulePreviewRequest, manager: Manager):
    return await manager.preview_schedule(request)


@v2.post("/schedule", response_model=ProjectScheduleResponse, dependencies=calendar_compatibility)
async def schedule_v2(request: ProjectScheduleV2ServiceRequest, manager: Manager):
    return await manager.save_v2(request.project_id, request)


@v2.patch("/schedule/{project_id}", response_model=ProjectScheduleResponse, dependencies=calendar_compatibility)
async def patch_schedule_v2(project_id: str, request: ProjectScheduleV2ServicePatch, manager: Manager):
    return await manager.save_v2(project_id, request)


@v2.delete("/schedule/{project_id}", response_model=ScheduleResponse, dependencies=calendar_compatibility)
async def delete_schedule_v2(
    project_id: str, expected_row_version: Annotated[int, Query(ge=1)], manager: Manager,
):
    await manager.delete_project_schedule(project_id, expected_row_version)
    return ScheduleResponse(success=True, message="Project schedule deleted", project_id=project_id)


@v2.post("/suspend/{project_id}", response_model=ProjectScheduleResponse)
async def suspend_schedule(
    project_id: str, request: ScheduleSuspensionServiceRequest, manager: Manager,
    x_dvt_calendar: Annotated[str, Header()],
):
    if request.reason is None:
        _check_calendar_version(x_dvt_calendar)
    return await manager.suspend_schedule(project_id, request)


router.include_router(v2)
