from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession
from usrak import (
    AppConfig,
    AuthApp,
    PersistentTokenTypeConfig,
    RouterConfig,
    TokenTypeManagement,
)
from usrak.core.config_schemas import UserManagementRuleSet
from usrak.core.db import get_db
from usrak.core.dependencies.config_provider import get_router_config
from usrak.core.dependencies.user import build_user_dependency, get_user_access_only
from usrak.core.enums import AuthMode
from usrak.core.policies.user_management import UserManagementPolicy

from services.gateway.deps.websocket import get_websocket_manager

from src import enums
from src.models.user_tokens import UsersTokenRecord as UsersTokensModel
from src.modules.user.infra.db_models import UserRecord as UserModel
from src.modules.user.infra.fastapi.permissions import require_permission
from src.schemas.http.user import UserAccountSchema
from src.schemas.http.users_tokens import UserTokenRead as UserTokenReadSchema
from src.utils.permissions import (
    ASSIGNABLE_ROLES,
    ModulePermission,
    assignable_roles,
    has_permission,
)

import config


def _management_rules() -> dict[str, UserManagementRuleSet]:
    # The mounted auth API has always excluded superadmin targets and
    # reserved edits/deletions of admins for superadmins.
    rules = {}
    for actor in ASSIGNABLE_ROLES:
        targets = {role.value for role in assignable_roles(actor)} - {
            enums.DVTDefaultRoles.SUPERADMIN.value
        }
        editable = targets - {actor}
        rules[actor] = UserManagementRuleSet(create=targets, update=editable, delete=editable)
    return rules


async def _management_policy(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db)],
    router_config: Annotated[RouterConfig, Depends(get_router_config)],
):
    # The mounted auth API commits its own user updates, independently of
    # DVT's admin routes. Only revoke sockets after a successful update.
    yield UserManagementPolicy(session=session, router_config=router_config)
    target = request.path_params.get("user_identifier")
    if request.method == "PATCH" and target and get_websocket_manager().active_connections:
        user = await session.get(UserModel, target)
        if not has_permission(user, ModulePermission.PROJECTS):
            await get_websocket_manager().disconnect_user(target)


def create_auth_app():
    config.SECURITY.validate()
    app = AuthApp(
        app_config=AppConfig(
            DATABASE_URL=config.POSTGRES.DATABASE_URL,
            COOKIE_SECURE=config.GATEWAY.GATEWAY_COOKIE_SECURE,
            JWT_ACCESS_TOKEN_SECRET_KEY=config.SECURITY.JWT_ACCESS_TOKEN_SECRET_KEY,
            JWT_REFRESH_TOKEN_SECRET_KEY=config.SECURITY.JWT_REFRESH_TOKEN_SECRET_KEY,
            JWT_ONETIME_TOKEN_SECRET_KEY=config.SECURITY.JWT_ONETIME_TOKEN_SECRET_KEY,
            JWT_API_TOKEN_SECRET_KEY=config.SECURITY.JWT_API_TOKEN_SECRET_KEY,
            ACCESS_TOKEN_EXPIRE_SEC=60 * 60 * 24,  # 24 hours
            CODE_HASH_SALT=config.SECURITY.CODE_HASH_SALT,
            FERNET_KEY=config.SECURITY.FERNET_KEY,
        ),
        router_config=RouterConfig(
            USER_MODEL=UserModel,
            USER_READ_SCHEMA=UserAccountSchema,
            TOKENS_MODEL=UsersTokensModel,
            TOKENS_READ_SCHEMA=UserTokenReadSchema,
            TOKENS_OWNER_FIELD_NAME="user_id",
            TOKENS_OWNER_RELATION_FIELD_NAME="user",
            PERSISTENT_TOKEN_TYPES=(
                PersistentTokenTypeConfig(
                    token_type="api_token",
                    management=TokenTypeManagement.USRAK_API,
                ),
                PersistentTokenTypeConfig(
                    token_type="MCP",
                    management=TokenTypeManagement.APPLICATION,
                ),
            ),
            DEFAULT_ROLES_ENUM=enums.DVTDefaultRoles,
            DEFAULT_USER_MANAGEMENT_RULES=_management_rules(),
        ),
    )
    app.dependency_overrides[UserManagementPolicy] = _management_policy
    # In usrak 0.5 the mounted API-key routes alone use this dependency.
    # Use a separate resolver so FastAPI does not override it recursively.
    app.dependency_overrides[get_user_access_only] = require_permission(
        ModulePermission.API_KEYS,
        build_user_dependency(
            auth_mode=AuthMode.ACCESS_ONLY, require_verified=True, require_active=True
        ),
    )
    return app
