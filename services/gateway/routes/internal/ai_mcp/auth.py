from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from src.modules.ai_mcp_access.domain import (
    ExpiredMCPTokenError,
    InvalidMCPTokenError,
    MCPToken,
    RevokedMCPTokenError,
)
from src.modules.ai_mcp_access.flow import AuthenticateMCPToken
from src.modules.ai_mcp_access.infra import SQLAlchemyMCPTokenRepository
from src.modules.user.infra.db_models import UserRecord
from src.utils.permissions import ModulePermission, has_permission

from .errors import AIMCPHTTPError


@dataclass(frozen=True, slots=True)
class MCPPrincipal:
    user: UserRecord
    token: MCPToken

    def allows_project(self, project_id: str) -> bool:
        return self.token.access_scope.allows_project(project_id)

    def allows_connection(self, connection_id: str) -> bool:
        return self.token.access_scope.allows_connection(connection_id)


async def authenticate_mcp_token(session: AsyncSession, raw_token: str) -> MCPPrincipal:
    """Resolve a raw MCP token (without the `Bearer ` prefix) to its principal."""
    if not raw_token:
        raise AIMCPHTTPError(401, "AUTH_INVALID", "A valid MCP bearer token is required.")

    try:
        token = await AuthenticateMCPToken(SQLAlchemyMCPTokenRepository(session)).execute(
            raw_token=raw_token,
        )
    except ExpiredMCPTokenError as exc:
        raise AIMCPHTTPError(401, "TOKEN_EXPIRED", "MCP token is expired.") from exc
    except RevokedMCPTokenError as exc:
        raise AIMCPHTTPError(401, "TOKEN_REVOKED", "MCP token is revoked.") from exc
    except InvalidMCPTokenError as exc:
        raise AIMCPHTTPError(401, "AUTH_INVALID", "Invalid MCP token.") from exc

    user = await session.get(UserRecord, token.user_id)
    if user is None or not user.is_verified or not user.is_active:
        raise AIMCPHTTPError(401, "AUTH_INVALID", "Invalid MCP token.")
    if not has_permission(user, ModulePermission.MCP):
        raise AIMCPHTTPError(403, "SCOPE_DENIED", "MCP access denied.")
    return MCPPrincipal(user=user, token=token)
