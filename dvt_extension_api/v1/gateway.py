"""FastAPI-facing types supported for extension routes."""

from typing import Annotated

from fastapi import Depends

from src.modules.user.infra.db_models import UserRecord
from src.modules.user.infra.fastapi.dependencies import (
    get_user_admin_access_only,
    get_user_superadmin_access_only,
)
from src.modules.user.infra.fastapi.permissions import require_permission
from src.node_dsl.runtime.integrations.one_c import OneCRevisionError, resolve_one_c_connection
from src.utils.permissions import ModulePermission

CurrentUserDep = Annotated[UserRecord, Depends(require_permission(ModulePermission.EXTENSIONS))]
CurrentAdminDep = Annotated[
    UserRecord, Depends(require_permission(ModulePermission.EXTENSIONS, get_user_admin_access_only))
]
CurrentSuperadminDep = Annotated[
    UserRecord, Depends(require_permission(ModulePermission.EXTENSIONS, get_user_superadmin_access_only))
]

__all__ = [
    "CurrentAdminDep",
    "CurrentSuperadminDep",
    "CurrentUserDep",
    "OneCRevisionError",
    "resolve_one_c_connection",
]
