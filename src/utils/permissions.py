"""Module admission, independent of object ownership and organization scope."""

from enum import StrEnum

from src.enums import DVTDefaultRoles
from src.utils.user_roles import normalize_user_role


class ModulePermission(StrEnum):
    HOME = "home"
    PROJECTS = "projects"
    SCHEDULES = "schedules"
    CONNECTIONS = "connections"
    DATA_CATALOG = "data_catalog"
    STORAGE = "storage"
    MASTER_FORMS = "master_forms"
    PROFILE = "profile"
    API_KEYS = "api_keys"
    MCP = "mcp"
    USERS = "users"
    ORGANIZATIONS = "organizations"
    EXTENSIONS = "extensions"
    SYSTEM = "system"
    DIAGNOSTICS = "diagnostics"


# Explicit grants: new modules and new roles start with no access. Existing
# organization, owner, token scope and administrative checks still apply.
_USER = frozenset(
    {
        ModulePermission.HOME,
        ModulePermission.PROJECTS,
        ModulePermission.CONNECTIONS,
        ModulePermission.DATA_CATALOG,
        ModulePermission.STORAGE,
        ModulePermission.MASTER_FORMS,
        ModulePermission.PROFILE,
        ModulePermission.API_KEYS,
        ModulePermission.MCP,
        ModulePermission.ORGANIZATIONS,
        ModulePermission.EXTENSIONS,
        ModulePermission.DIAGNOSTICS,
    }
)
_ADMIN = _USER | {ModulePermission.SCHEDULES, ModulePermission.USERS}
ROLE_PERMISSIONS = {
    DVTDefaultRoles.MASTER_FORMS_ONLY.value: frozenset({ModulePermission.MASTER_FORMS}),
    DVTDefaultRoles.USER.value: _USER,
    DVTDefaultRoles.ADMIN.value: _ADMIN,
    DVTDefaultRoles.SUPERADMIN.value: _ADMIN | {ModulePermission.SYSTEM},
}


def permissions_for_role(role: object) -> frozenset[ModulePermission]:
    return ROLE_PERMISSIONS.get(normalize_user_role(role), frozenset())


def has_permission(user: object, permission: ModulePermission) -> bool:
    return permission in permissions_for_role(getattr(user, "role", None))


# Explicitly enumerate targets. Registering an enum member must not make it
# assignable by every organization administrator.
_ORG_ROLES = (DVTDefaultRoles.ADMIN, DVTDefaultRoles.USER, DVTDefaultRoles.MASTER_FORMS_ONLY)
ASSIGNABLE_ROLES = {
    DVTDefaultRoles.ADMIN.value: _ORG_ROLES,
    DVTDefaultRoles.SUPERADMIN.value: (DVTDefaultRoles.SUPERADMIN, *_ORG_ROLES),
}


def assignable_roles(role: object) -> tuple[DVTDefaultRoles, ...]:
    if ModulePermission.USERS not in permissions_for_role(role):
        return ()
    return ASSIGNABLE_ROLES.get(normalize_user_role(role), ())
