from collections.abc import Callable
from functools import lru_cache
from typing import Any

from cryptography.fernet import Fernet
from db_connection import ConnectionDraft, ConnectionPatch, ConnectionRecord, ValidationFailedError
from db_connection.application.service import ConnectionService
from db_connection.domain import patch_fields_set
from db_connection.domain.specs import KindSpec, TypeSpec
from db_connection.fastapi import APISchemaSet, DBConnectionExtension
from db_connection.fastapi.schema_builders import (
    build_connection_create_model,
    build_connection_kind_type,
    build_connection_read_model,
    build_connection_type_type,
    build_connection_update_model,
)
from db_connection.registry import ConnectionRegistry, build_default_registry
from db_connection.runtime import DBConnectionSettings, FernetEncryptionProvider
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.modules.extension_management.domain.value_objects import (
    ONE_C_ODATA,
    ONE_C_TYPES,
    ONE_C_WEB,
)
from src.modules.extension_management.infra.runtime.registry import one_c_available

from .flow.ownership import DVTConnectionOwnershipResolver
from .flow.policies import DVTAccessPolicy
from .flow.use_cases import ResolveConnectionClientUseCase
from .infra.connectors.dvt_service_files import (
    DVTServiceFilesConnector,
    DVTServiceFilesProperties,
    DVTServiceFilesSecrets,
)
from .infra.connectors.one_c import (
    OneCODataConnector,
    OneCProperties,
    OneCPublicationInput,
    OneCSecrets,
    OneCWebProperties,
    one_c_properties_model,
    require_one_c_available,
    require_trusted_publication,
)
from .infra.connectors.one_c_web import OneCWebConnector
from .infra.connectors.smbprotocol import SMBProtocolConnector
from .infra.connectors.smbprotocol.schemas import SMBProtocolProperties, SMBProtocolSecrets
from .infra.errors import DVTErrorMapper
from .infra.repositories import DVTConnectionRepository
from .infra.routes import CatalogExtension
from .infra.schemas import (
    DVTConnectionCreateRequest,
    DVTConnectionReadRequest,
    DVTConnectionUpdateRequest,
)
from .infra.uow import DVTConnectionUnitOfWorkFactory
from .infra.user_repository import ExternalUserRepositoryFactory, SessionScopedUserRepository


@lru_cache
def build_encryption_provider(
    fernet_key: str | bytes | Fernet,
):
    return FernetEncryptionProvider(key=fernet_key)


def build_db_connection_repository(
    session: AsyncSession,
    fernet_key: str | bytes | Fernet,
) -> DVTConnectionRepository:
    return DVTConnectionRepository(
        session=session,
        encryption_provider=build_encryption_provider(fernet_key),
    )


class _RuntimeRegistry(ConnectionRegistry):
    """Keep get_type available for saved records while filtering catalog choices."""

    def list_kinds(self) -> list[KindSpec]:
        kinds = super().list_kinds()
        return kinds if one_c_available() else [k for k in kinds if k.name != "one_c"]

    def list_types(self, *, kind: str | None = None) -> list[TypeSpec]:
        types = super().list_types(kind=kind)
        return [t for t in types if t.name not in ONE_C_TYPES or one_c_available(t.name)]


class _CatalogResolver(DVTConnectionOwnershipResolver):
    """The library calls these hooks for both writes and transient check overrides."""

    async def resolve_create(self, ctx, draft: ConnectionDraft) -> ConnectionDraft:
        resolved = await super().resolve_create(ctx, draft)
        if resolved.type in ONE_C_TYPES:
            require_one_c_available(resolved.type)
            _validate_one_c_settings(resolved.type, resolved.properties, resolved.secrets)
        return resolved

    async def resolve_patch(
        self, ctx, existing: ConnectionRecord, patch: ConnectionPatch
    ) -> ConnectionPatch:
        resolved = await super().resolve_patch(ctx, existing, patch)
        if existing.type in ONE_C_TYPES:
            require_one_c_available(existing.type)
            fields = patch_fields_set(resolved)
            properties = resolved.properties if "properties" in fields else existing.properties
            secrets = resolved.secrets if "secrets" in fields else existing.secrets
            url = _validate_one_c_settings(existing.type, properties, secrets)
            if "secrets" not in fields and url != existing.properties.get("url"):
                raise ValidationFailedError("Re-enter the 1C credentials for the new URL.")
        return resolved


def _validate_one_c_settings(connection_type, properties, secrets) -> str:
    try:
        url = one_c_properties_model(connection_type).model_validate(properties).url
        OneCSecrets.model_validate(secrets)
    except ValueError:
        raise ValidationFailedError("Provide a valid 1C URL, login and password.") from None
    require_trusted_publication(url, connection_type)
    return url


def build_registry(*, for_schema: bool = False) -> ConnectionRegistry:
    defaults = build_default_registry()
    registry = ConnectionRegistry() if for_schema else _RuntimeRegistry()
    for kind in defaults.list_kinds():
        registry.register_kind(kind)
    for spec in defaults.list_types():
        registry.register_type(spec)
    registry.register_kind(KindSpec(name="one_c", description="1С", capabilities={"check"}))
    registry.register_type(
        TypeSpec(
            name=ONE_C_ODATA,
            kind="one_c",
            properties_model=OneCPublicationInput if for_schema else OneCProperties,
            secrets_model=OneCSecrets,
            public_model=OneCProperties,
            connector_factory=OneCODataConnector,
            capabilities={"check"},
        )
    )
    registry.register_type(
        TypeSpec(
            name=ONE_C_WEB,
            kind="one_c",
            properties_model=OneCPublicationInput if for_schema else OneCWebProperties,
            secrets_model=OneCSecrets,
            public_model=OneCWebProperties,
            connector_factory=OneCWebConnector,
            capabilities={"check"},
        )
    )
    registry.register_type(
        TypeSpec(
            name="dvt_service_files",
            kind="file",
            properties_model=DVTServiceFilesProperties,
            secrets_model=DVTServiceFilesSecrets,
            public_model=DVTServiceFilesProperties,
            connector_factory=DVTServiceFilesConnector,
            capabilities={"check", "client"},
        )
    )
    registry.register_type(
        TypeSpec(
            name="smbprotocol",
            kind="file",
            properties_model=SMBProtocolProperties,
            secrets_model=SMBProtocolSecrets,
            public_model=SMBProtocolProperties,
            connector_factory=SMBProtocolConnector,
            capabilities={"check", "client"},
        )
    )
    return registry


def build_api_schema_set():
    registry = build_registry(for_schema=True)
    return APISchemaSet(
        create=build_connection_create_model(registry, DVTConnectionCreateRequest),
        read=build_connection_read_model(registry, DVTConnectionReadRequest),
        update=build_connection_update_model(registry, DVTConnectionUpdateRequest),
        connection_kind=build_connection_kind_type(registry),
        connection_type=build_connection_type_type(registry),
    )


def build_session_factory(
    engine: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


def build_db_connection_user_repository(
    session_factory: async_sessionmaker[AsyncSession],
    user_repository_factory: ExternalUserRepositoryFactory,
) -> SessionScopedUserRepository:
    return SessionScopedUserRepository(
        session_factory=session_factory,
        user_repository_factory=user_repository_factory,
    )


def build_uow_factory(
    engine: AsyncEngine,
    fernet_key: str | bytes | Fernet,
) -> DVTConnectionUnitOfWorkFactory:
    return DVTConnectionUnitOfWorkFactory(
        build_session_factory(engine),
        encryption_provider=build_encryption_provider(fernet_key),
    )


def build_connection_service(
    engine: AsyncEngine,
    fernet_key: str | bytes | Fernet,
    user_repository_factory: ExternalUserRepositoryFactory,
    *,
    max_connections: int | None = None,
) -> ConnectionService:
    registry = build_registry()
    session_factory = build_session_factory(engine)
    return ConnectionService(
        settings=DBConnectionSettings(max_connections=max_connections),
        registry=registry,
        uow_factory=build_uow_factory(engine, fernet_key),
        access_policy=DVTAccessPolicy(),
        ownership_resolver=_CatalogResolver(
            user_repository=build_db_connection_user_repository(
                session_factory=session_factory,
                user_repository_factory=user_repository_factory,
            ),
        ),
    )


def build_resolve_connection_client_use_case(
    engine: AsyncEngine,
    fernet_key: str | bytes | Fernet,
    user_repository_factory: ExternalUserRepositoryFactory,
    *,
    max_connections: int | None = None,
) -> ResolveConnectionClientUseCase:
    registry = build_registry()
    session_factory = build_session_factory(engine)
    service = ConnectionService(
        settings=DBConnectionSettings(max_connections=max_connections),
        registry=registry,
        uow_factory=build_uow_factory(engine, fernet_key),
        access_policy=DVTAccessPolicy(),
        ownership_resolver=_CatalogResolver(
            user_repository=build_db_connection_user_repository(
                session_factory=session_factory,
                user_repository_factory=user_repository_factory,
            ),
        ),
    )
    return ResolveConnectionClientUseCase(
        service=service,
        registry=registry,
    )


def build_db_connection_extension(
    engine: AsyncEngine,
    fernet_key: str | bytes | Fernet,
    user_repository_factory: ExternalUserRepositoryFactory,
    max_connections: int | None = None,
    get_actor_dependency: Callable[..., Any] | None = None,
) -> DBConnectionExtension:
    uow_factory = build_uow_factory(engine, fernet_key)
    session_factory = build_session_factory(engine)
    registry = build_registry()

    # The upstream builder copies the registry, losing runtime availability filtering.
    return CatalogExtension(
        session_factory=session_factory,
        registry=registry,
        uow_factory=uow_factory,
        settings=DBConnectionSettings(max_connections=max_connections),
        access_policy=DVTAccessPolicy(),
        ownership_resolver=_CatalogResolver(
            user_repository=build_db_connection_user_repository(
                session_factory=session_factory,
                user_repository_factory=user_repository_factory,
            ),
        ),
        error_mapper=DVTErrorMapper(),
        api_schemas=build_api_schema_set(),
        get_actor=get_actor_dependency,
    )
