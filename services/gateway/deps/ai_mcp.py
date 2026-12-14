from fastapi import HTTPException, status

from src.logger import logger
from src.modules.app_settings import get_app_settings
from src.modules.app_settings.public.dvt_app_settings import AIMCPSettings


async def read_ai_mcp_settings() -> AIMCPSettings:
    """The runtime `ai_mcp` settings; raises when they cannot be read.

    The one place the Gateway reads the MCP switch and the skill fetch settings, so tests can
    replace it.
    """
    settings = await get_app_settings()
    return settings.ai_mcp


async def require_ai_mcp_enabled() -> None:
    try:
        settings = await read_ai_mcp_settings()
    except Exception:
        logger.exception("AI MCP settings cannot be read; refusing the request")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI MCP is unavailable because its settings cannot be read.",
        ) from None
    if not settings.enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI MCP is disabled.",
        )


__all__ = ["read_ai_mcp_settings", "require_ai_mcp_enabled"]
