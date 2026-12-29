from collections.abc import Callable

from fastapi import APIRouter, Depends

from src.modules.user.infra.fastapi.dependencies import (
    get_user_access_only,
    get_user_any_auth,
    get_user_superadmin_access_only,
)
from src.modules.user.infra.fastapi.permissions import require_permission
from src.utils.permissions import ModulePermission

import config as app_config

from .deps import set_user_log_context
from .routes import (
    admin,
    app_settings,
    cache,
    config,
    data_catalog,
    db_connections,
    exception_registry,
    extensions,
    logs,
    nodes,
    organization,
    project,
    public,
    queue,
    queue_topic,
    setup,
    storage,
    store,
    system,
    user,
    utils,
    websocket,
    widgets,
)
from .routes.agent_skills import router as agent_skills_router
from .routes.agents import router as agents_router
from .routes.installation import settings as deployment_settings, update
from .routes.master_forms import router as master_forms_router
from .routes.mcp_tokens import router as mcp_tokens_router

router = APIRouter()


def include_module(
    module: APIRouter,
    permission: ModulePermission,
    *,
    log: bool = False,
    authenticate: Callable = get_user_access_only,
) -> None:
    guard = require_permission(permission, authenticate)
    dependencies = [Depends(guard)]
    if log:
        dependencies.append(Depends(set_user_log_context))
    router.include_router(module, dependencies=dependencies)


# Routers with mixed auth modes declare grants on individual operations.
# Bootstrap, session discovery and code-authenticated links stay independent.
include_module(websocket.router, ModulePermission.PROJECTS)
router.include_router(system.router)
include_module(queue.router, ModulePermission.PROJECTS)
include_module(queue_topic.router, ModulePermission.PROJECTS)
include_module(update.router, ModulePermission.SYSTEM, authenticate=get_user_superadmin_access_only)
include_module(
    deployment_settings.router,
    ModulePermission.SYSTEM,
    authenticate=get_user_superadmin_access_only,
)
include_module(nodes.router, ModulePermission.PROJECTS, authenticate=get_user_any_auth)
include_module(logs.router, ModulePermission.DIAGNOSTICS, authenticate=get_user_any_auth)
include_module(organization.router, ModulePermission.ORGANIZATIONS)
include_module(project.router, ModulePermission.PROJECTS, log=True)
include_module(db_connections.router, ModulePermission.CONNECTIONS)
include_module(data_catalog.router, ModulePermission.DATA_CATALOG, log=True)
include_module(data_catalog.lineage_router, ModulePermission.DATA_CATALOG, log=True)
include_module(master_forms_router, ModulePermission.MASTER_FORMS, log=True)
include_module(widgets.router, ModulePermission.HOME, log=True)
include_module(utils.router, ModulePermission.CONNECTIONS)
include_module(storage.router, ModulePermission.STORAGE, log=True)
router.include_router(public.router, dependencies=[Depends(set_user_log_context)])
include_module(admin.router, ModulePermission.USERS)
router.include_router(user.router)
include_module(
    exception_registry.router, ModulePermission.DIAGNOSTICS, authenticate=get_user_any_auth
)
include_module(cache.router, ModulePermission.PROJECTS)
include_module(config.router, ModulePermission.PROJECTS, authenticate=get_user_any_auth)
include_module(store.router, ModulePermission.STORAGE, authenticate=get_user_any_auth)
include_module(
    app_settings.router, ModulePermission.SYSTEM, authenticate=get_user_superadmin_access_only
)
router.include_router(setup.router)
router.include_router(extensions.router)
include_module(mcp_tokens_router, ModulePermission.MCP)
include_module(
    agent_skills_router, ModulePermission.SYSTEM, authenticate=get_user_superadmin_access_only
)
router.include_router(agents_router)


if app_config.COMMON.ENVIRONMENT == "dev":
    from .routes.pytest_mon import PytestMonitorRouter

    pytest_mon_router = PytestMonitorRouter(tests_root=app_config.PROJECT.TESTS_DIR)
    include_module(pytest_mon_router, ModulePermission.DIAGNOSTICS)
