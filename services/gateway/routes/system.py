from traceback import print_exc
from typing import Annotated

from fastapi import APIRouter, Depends

from services.gateway.deps import ai_mcp as ai_mcp_deps
from services.gateway.deps.clients import get_orchestrator_client
from services.gateway.deps.system_info_manager import get_sys_info
from services.gateway.update_runtime import get_system_state_monitor

from src.clients.orchestrator_client import GrpcOrchestratorClient
from src.clients.scheduler_client import SchedulerClient, get_schedule_client
from src.logger import logger
from src.modules.user.infra.fastapi.dependencies import get_user_any_auth
from src.modules.user.infra.fastapi.permissions import require_permission
from src.schemas.http.system import (
    RuntimeConfig,
    RuntimeConfigFeatures,
    ServicesStatus,
    SystemInfo,
    SystemStateResponse,
    VersionInfo,
    WorkerSystemInfo,
)
from src.utils.permissions import ModulePermission
from src.version import get_version_from_pyproject

import config

r = router = APIRouter(
    prefix="/system",
    tags=["System"],
)


@r.get(
    "/stats",
    response_model=SystemInfo,
    dependencies=[Depends(require_permission(ModulePermission.DIAGNOSTICS, get_user_any_auth))],
)
async def get_system_info(sys_info: Annotated[SystemInfo, Depends(get_sys_info)]):
    return sys_info


@r.get(
    "/services-stats",
    response_model=ServicesStatus,
    dependencies=[Depends(require_permission(ModulePermission.DIAGNOSTICS, get_user_any_auth))],
)
async def get_services_system_info(
    sys_info: Annotated[SystemInfo, Depends(get_sys_info)],
    orchestrator_client: Annotated[GrpcOrchestratorClient, Depends(get_orchestrator_client)],
    schedule_client: Annotated[SchedulerClient, Depends(get_schedule_client)],
):
    scheduler_sys_info: SystemInfo | None = None
    worker_sys_info: list[WorkerSystemInfo] | None = None

    try:
        worker_sys_info = await orchestrator_client.get_system_stats()
    except Exception:
        print_exc()

    try:
        scheduler_sys_info = await schedule_client.system_status()
    except Exception:
        print_exc()

    return ServicesStatus(
        gateway=sys_info,
        project_scheduler=scheduler_sys_info,
        task_workers=worker_sys_info,
    )


@r.get("/version", response_model=VersionInfo)
async def get_version():
    return VersionInfo(version=get_version_from_pyproject())


@r.get("/state", response_model=SystemStateResponse)
async def get_system_state() -> SystemStateResponse:
    snapshot = get_system_state_monitor().snapshot
    return SystemStateResponse(
        state=snapshot.state,
        retry_after_sec=snapshot.retry_after_sec,
        checked_at=snapshot.checked_at,
    )


@r.get("/runtime-config", response_model=RuntimeConfig)
async def get_runtime_config():
    try:
        ai_mcp_enabled = (await ai_mcp_deps.read_ai_mcp_settings()).enabled
    except Exception:
        logger.exception("AI MCP settings cannot be read; reporting the feature as off")
        ai_mcp_enabled = False
    return RuntimeConfig(
        features=RuntimeConfigFeatures(
            ai_analysis=config.AI_ANALYSIS.ENABLED,
            ai_mcp=ai_mcp_enabled,
        ),
    )
