from db_connection import (
    AccessDeniedError,
    ConnectionNotFoundError,
    SecretDecryptionError,
    ValidationFailedError,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db import async_engine, engine
from src.modules.db_connection import DVTStoredConnectionRecord, build_connection_service
from src.modules.db_connection.flow.actor import DVTActor
from src.modules.db_connection.infra.connectors.one_c import (
    OneCSecrets,
    one_c_properties_model,
    require_one_c_available,
    require_trusted_publication,
)
from src.modules.extension_management.infra.runtime.connection_types import (
    refresh_pending_connection_types,
)
from src.modules.extension_management.infra.runtime.registry import pending_one_c_provider
from src.modules.user.infra.repositories import SQLAlchemyUserRepository
from src.node_dsl.connection_types import OneCConnectionRecord

import config


class OneCRevisionError(ValueError):
    """The saved connection no longer matches an authorized snapshot."""


def ensure_current_revision(
    connection_id: str, revision: str, connection_type: str = "one_c_odata"
) -> None:
    """A connection was authorized at resolution. An edit invalidates that decision."""
    model = DVTStoredConnectionRecord
    with engine.connect() as db:
        updated = db.scalar(
            select(model.updated_at).where(model.id == connection_id, model.deleted_at.is_(None))
        )
    if updated is None or updated.isoformat() != revision:
        raise OneCRevisionError("The 1C connection changed. Refresh its metadata.")
    try:
        require_one_c_available(connection_type)
    except ValidationFailedError as exc:
        raise ValueError(exc.message) from None


async def resolve_one_c_connection(
    connection_id: str,
    *,
    user: DVTActor,
    connection_revision: str | None = None,
) -> OneCConnectionRecord:
    """Resolve a saved connection for the authenticated actor at the point of use."""
    if user is None:
        raise ValueError("1C connection not found or access denied.")
    service = build_connection_service(
        engine=async_engine,
        fernet_key=config.SECURITY.FERNET_KEY,
        user_repository_factory=SQLAlchemyUserRepository,
    )
    try:
        record = await service.get(connection_id, actor=user)
    except (AccessDeniedError, ConnectionNotFoundError):
        raise ValueError("1C connection not found or access denied.") from None
    except SecretDecryptionError:
        raise ValueError("Re-enter the 1C credentials in the connection catalog.") from None

    connection = OneCConnectionRecord(record)
    if pending_one_c_provider() is not None:
        async with AsyncSession(async_engine) as session:
            await refresh_pending_connection_types(session)
    if connection_revision is not None and connection.connection_revision != connection_revision:
        raise OneCRevisionError("The 1C connection changed. Refresh its metadata.")
    try:
        require_one_c_available(record.type)
        if record.read_issues:
            raise ValueError
        url = one_c_properties_model(record.type).model_validate(record.properties).url
        OneCSecrets.model_validate(record.secrets)
        if url != record.properties["url"]:
            raise ValueError
        require_trusted_publication(url, record.type)
    except ValidationFailedError as exc:
        raise ValueError(exc.message) from None
    except ValueError:
        raise ValueError("Repair the 1C connection in the connection catalog.") from None
    return connection
