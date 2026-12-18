"""FastAPI-facing types supported for extension routes."""

from src.modules.user.infra.fastapi.dependencies import (
    UserAccessOnly,
    UserAdminAccessOnly,
    UserSuperadminAccessOnly,
)
from src.node_dsl.runtime.integrations.one_c import OneCRevisionError, resolve_one_c_connection

CurrentUserDep = UserAccessOnly
CurrentAdminDep = UserAdminAccessOnly
CurrentSuperadminDep = UserSuperadminAccessOnly

__all__ = [
    "CurrentAdminDep",
    "CurrentSuperadminDep",
    "CurrentUserDep",
    "OneCRevisionError",
    "resolve_one_c_connection",
]
