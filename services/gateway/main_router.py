from fastapi import APIRouter, Depends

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

GLOBAL_DEPS = [Depends(set_user_log_context)]

router.include_router(websocket.router)
router.include_router(system.router)
router.include_router(queue.router)
router.include_router(queue_topic.router)
router.include_router(update.router)
router.include_router(deployment_settings.router)
router.include_router(nodes.router)
router.include_router(logs.router)
router.include_router(organization.router)
router.include_router(project.router, dependencies=GLOBAL_DEPS)
router.include_router(db_connections.router)
router.include_router(data_catalog.router, dependencies=GLOBAL_DEPS)
router.include_router(data_catalog.lineage_router, dependencies=GLOBAL_DEPS)
router.include_router(master_forms_router, dependencies=GLOBAL_DEPS)
router.include_router(widgets.router, dependencies=GLOBAL_DEPS)
router.include_router(utils.router)
router.include_router(storage.router, dependencies=GLOBAL_DEPS)
router.include_router(public.router, dependencies=GLOBAL_DEPS)
router.include_router(admin.router)
router.include_router(user.router)
router.include_router(exception_registry.router)
router.include_router(cache.router)
router.include_router(config.router)
router.include_router(store.router)
router.include_router(app_settings.router)
router.include_router(setup.router)
router.include_router(extensions.router)
router.include_router(mcp_tokens_router)
router.include_router(agent_skills_router)
router.include_router(agents_router)


if app_config.COMMON.ENVIRONMENT == "dev":
    from .routes.pytest_mon import PytestMonitorRouter

    pytest_mon_router = PytestMonitorRouter(tests_root=app_config.PROJECT.TESTS_DIR)
    router.include_router(pytest_mon_router)
