from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.enums import ExtensionDepsStatus
from src.modules.extension_management.infra.db_models import ExtensionRecord
from src.modules.extension_management.infra.runtime import registry


async def refresh_pending_connection_types(session: AsyncSession) -> None:
    """Gateway can finish loading a package before a worker finishes installation."""
    provider = registry.pending_one_c_provider()
    if provider is None:
        return
    ready = await session.scalar(
        select(ExtensionRecord.id).where(
            ExtensionRecord.name == provider.name,
            ExtensionRecord.current_version == provider.version,
            ExtensionRecord.is_installed.is_(True),
            ExtensionRecord.is_enabled.is_(True),
            ExtensionRecord.deps_status == ExtensionDepsStatus.READY,
            ExtensionRecord.error_message.is_(None),
        )
    )
    if ready is not None:
        registry.mark_provider_ready(provider)
