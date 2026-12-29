"""Compose a module check with the route's existing authentication mode."""

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException, WebSocketException, status
from starlette.requests import HTTPConnection

from src.modules.user.infra.db_models import UserRecord
from src.modules.user.infra.fastapi.dependencies import get_user_access_only
from src.utils.permissions import ModulePermission, has_permission


def require_permission(
    permission: ModulePermission, authenticate: Callable = get_user_access_only
) -> Callable:
    async def check_permission(
        connection: HTTPConnection, user: Annotated[UserRecord, Depends(authenticate)]
    ) -> UserRecord:
        if not has_permission(user, permission):
            if connection.scope["type"] == "websocket":
                raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION)
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
        return user

    check_permission.module_permission = permission
    return check_permission
