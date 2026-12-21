"""Instance-wide extension administration through the Gateway's extension provider."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID
from zipfile import BadZipFile

import httpx
from packaging.version import Version
from sqlalchemy.ext.asyncio import AsyncSession

from services.gateway.deps.extensions import get_extension_manager

from src.modules.ai_mcp_access.domain.types import ResourceScopeMode
from src.modules.extension_management.domain.entities import Extension
from src.modules.extension_management.domain.policies import extension_readiness_reasons
from src.modules.extension_management.flow.providers import ExtensionManagementProvider
from src.utils.user_roles import user_is_superadmin

from .auth import MCPPrincipal
from .errors import AIMCPHTTPError
from .extension_uploads import preview_dvtx


@asynccontextmanager
async def _manager(
    session: AsyncSession,
    principal: MCPPrincipal,
) -> AsyncIterator[ExtensionManagementProvider]:
    scope = principal.token.access_scope
    if (
        not user_is_superadmin(principal.user)
        or scope.projects.mode is not ResourceScopeMode.ALL
        or scope.db_connections.mode is not ResourceScopeMode.ALL
    ):
        raise AIMCPHTTPError(
            403,
            "SCOPE_DENIED",
            "Extensions require a superadmin with projects.mode=all and db_connections.mode=all.",
        )
    try:
        async with asynccontextmanager(get_extension_manager)(session) as provider:
            yield provider
    except httpx.HTTPError as exc:
        raise AIMCPHTTPError(
            503,
            "GATEWAY_UNAVAILABLE",
            "Extension marketplace is unavailable.",
        ) from exc
    except PermissionError as exc:
        raise AIMCPHTTPError(403, "SCOPE_DENIED", "Extension operation denied.") from exc
    except (ValueError, RuntimeError) as exc:
        # Provider diagnostics may include paths, signed URLs and installer output.
        raise AIMCPHTTPError(
            400,
            "EXTENSION_OPERATION_FAILED",
            "Check compatibility, version and downgrade or reinstall permissions. "
            "Re-read the extension state before retrying.",
        ) from exc


def _summary(item: Extension) -> dict[str, Any]:
    # The REST representation also contains private configuration, paths and URLs.
    return {
        "name": item.name,
        "display_name": item.display_name,
        "description": item.description,
        "is_installed": item.is_installed,
        "is_enabled": item.is_enabled,
        "deps_status": item.deps_status.value,
        "ready": not extension_readiness_reasons(
            is_installed=item.is_installed,
            is_enabled=item.is_enabled,
            deps_status=item.deps_status,
        ),
        "has_error": bool(item.error_message),
        "current_version": item.current_version,
        "recommended_version": item.recommended_version,
        "catalog_versions": [
            {
                "version": release.version,
                "channel": release.channel,
                "operation": release.operation,
                "dvt_version": release.dvt_version,
                "incompatibility": release.incompatibility,
            }
            for release in item.catalog_versions
        ],
    }


def _check_flags(*flags: bool) -> None:
    if not all(isinstance(flag, bool) for flag in flags):
        raise AIMCPHTTPError(422, "INVALID_ARGUMENTS", "Flags must be booleans.")


def _check_version(version: str | None) -> None:
    if version is not None:
        try:
            Version(version)
        except (TypeError, ValueError) as exc:
            raise AIMCPHTTPError(422, "INVALID_ARGUMENTS", "Invalid extension version.") from exc


async def _lookup(manager: ExtensionManagementProvider, name: str) -> Extension:
    # Require an exact catalog name before changing any instance-wide state.
    for item in await manager.list_extensions():
        if item.name == name:
            return item
    raise AIMCPHTTPError(
        404,
        "EXTENSION_NOT_FOUND",
        "Unknown extension. Use sync_extensions to refresh the marketplace.",
    )


async def _require_installed(manager: ExtensionManagementProvider, name: str) -> None:
    if not (await _lookup(manager, name)).is_installed:
        raise AIMCPHTTPError(409, "EXTENSION_NOT_INSTALLED", "Extension is not installed.")


async def list_extensions(
    *,
    session: AsyncSession,
    principal: MCPPrincipal,
    extension_name: str | None = None,
) -> dict[str, Any]:
    async with _manager(session, principal) as manager:
        items = (
            [await _lookup(manager, extension_name)]
            if extension_name is not None
            else await manager.list_extensions()
        )
        return {"items": [_summary(item) for item in items]}


async def sync_extensions(*, session: AsyncSession, principal: MCPPrincipal) -> dict[str, Any]:
    async with _manager(session, principal) as manager:
        return {"items": [_summary(item) for item in await manager.sync_available_extensions()]}


async def install_extension(
    *,
    session: AsyncSession,
    principal: MCPPrincipal,
    extension_name: str,
    version: str | None = None,
) -> dict[str, Any]:
    async with _manager(session, principal) as manager:
        _check_version(version)
        if (await _lookup(manager, extension_name)).is_installed:
            raise AIMCPHTTPError(
                409,
                "EXTENSION_ALREADY_INSTALLED",
                "Use update_extension for installed extensions.",
            )
        return _summary(await manager.install_extension(extension_name, version=version))


async def update_extension(
    *,
    session: AsyncSession,
    principal: MCPPrincipal,
    extension_name: str,
    version: str | None = None,
    allow_downgrade: bool = False,
    allow_reinstall: bool = False,
) -> dict[str, Any]:
    async with _manager(session, principal) as manager:
        _check_flags(allow_downgrade, allow_reinstall)
        _check_version(version)
        await _require_installed(manager, extension_name)
        item = await manager.install_extension(
            extension_name,
            version=version,
            allow_downgrade=allow_downgrade,
            allow_reinstall=allow_reinstall,
        )
        return _summary(item)


async def preview_extension_package(
    *,
    session: AsyncSession,
    principal: MCPPrincipal,
    content_base64: str,
    upload_id: str | None = None,
    final: bool = True,
) -> dict[str, Any]:
    async with _manager(session, principal) as manager:
        _check_flags(final)
        if upload_id is not None and (not isinstance(upload_id, str) or not upload_id):
            raise AIMCPHTTPError(422, "INVALID_ARGUMENTS", "Invalid upload ID.")
        try:
            return await preview_dvtx(manager, principal.token.id, content_base64, upload_id, final)
        except (BadZipFile, ValueError) as exc:
            raise AIMCPHTTPError(
                422,
                "EXTENSION_PACKAGE_INVALID",
                "Invalid .dvtx package. Check the archive, bundle metadata and manifest.",
            ) from exc


async def install_extension_package(
    *,
    session: AsyncSession,
    principal: MCPPrincipal,
    package_id: str,
    allow_downgrade: bool = False,
    allow_reinstall: bool = False,
) -> dict[str, Any]:
    async with _manager(session, principal) as manager:
        _check_flags(allow_downgrade, allow_reinstall)
        try:
            package_id = str(UUID(package_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise AIMCPHTTPError(422, "INVALID_ARGUMENTS", "Invalid package ID.") from exc
        try:
            item = await manager.install_uploaded_package(
                package_id,
                allow_downgrade=allow_downgrade,
                allow_reinstall=allow_reinstall,
            )
        except FileNotFoundError as exc:
            raise AIMCPHTTPError(
                404,
                "EXTENSION_PACKAGE_NOT_FOUND",
                "Package missing or expired. Preview it again.",
            ) from exc
        return _summary(item)


async def set_extension_enabled(
    *,
    session: AsyncSession,
    principal: MCPPrincipal,
    extension_name: str,
    enabled: bool,
) -> dict[str, Any]:
    async with _manager(session, principal) as manager:
        _check_flags(enabled)
        await _require_installed(manager, extension_name)
        return _summary(await manager.set_enabled(extension_name, enabled=enabled))


async def uninstall_extension(
    *,
    session: AsyncSession,
    principal: MCPPrincipal,
    extension_name: str,
    drop_extension_data: bool = False,
) -> dict[str, Any]:
    async with _manager(session, principal) as manager:
        _check_flags(drop_extension_data)
        await _require_installed(manager, extension_name)
        return _summary(
            await manager.uninstall_extension(
                extension_name,
                drop_extension_data=drop_extension_data,
            )
        )
