from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from usrak.core.dependencies.user import get_optional_user_any, get_user_access_only as usrak_access

from services.gateway.auth_app import _management_rules, create_auth_app
from services.gateway.exceptions.admin.user import UserActionForbiddenHTTPError
from services.gateway.main_router import router
from services.gateway.policies.admin_user import ensure_role_assignable
from services.gateway.routes.internal.ai_mcp.router.registry import TOOLS
from services.gateway.routes.public.project import task
from services.gateway.routes.user import profile_settings

from src.enums import DVTDefaultRoles
from src.modules.app_settings.public.time_zones import TimeZoneSettings
from src.modules.user.infra.fastapi.dependencies import get_user_access_only, get_user_any_auth
from src.utils.access_control import get_access_scope
from src.utils.permissions import ROLE_PERMISSIONS, ModulePermission, permissions_for_role
from src.utils.user_roles import (
    user_has_admin_access,
    user_has_global_access,
    user_has_organization_scope,
    user_has_organization_wide_access,
)

BASE = {
    "home",
    "projects",
    "connections",
    "storage",
    "data_catalog",
    "master_forms",
    "profile",
    "api_keys",
    "mcp",
    "organizations",
    "extensions",
    "diagnostics",
}


def actor(role):
    return SimpleNamespace(id="u", role=role, organization_id="org", email="user@example.com")


def app_for(user):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[profile_settings] = TimeZoneSettings
    for dependency in (
        get_user_access_only,
        get_user_any_auth,
        get_optional_user_any,
        task._get_user,
    ):
        app.dependency_overrides[dependency] = lambda: user
    return app


@pytest.mark.parametrize(
    ("role", "expected", "org", "owner"),
    [
        (DVTDefaultRoles.USER, BASE, "org", "u"),
        (DVTDefaultRoles.ADMIN, BASE | {"users", "schedules"}, "org", None),
        (DVTDefaultRoles.MASTER_FORMS_ONLY, {"master_forms"}, "org", "u"),
        (DVTDefaultRoles.SUPERADMIN, BASE | {"users", "schedules", "system"}, None, None),
    ],
)
def test_session_grants_and_existing_resource_scopes(role, expected, org, owner):
    user = actor(role)
    assert permissions_for_role(role) == permissions_for_role(role.value) == expected
    scope = get_access_scope(user)
    assert (scope.organization_id, scope.owner_user_id) == (org, owner)
    response = TestClient(app_for(user)).get("/user/info")
    assert response.status_code == 200
    assert response.json()["permissions"] == sorted(expected)
    assert (
        response.json()["assignable_roles"]
        == {
            "user": [],
            "master_forms_only": [],
            "admin": ["admin", "user", "master_forms_only"],
            "superadmin": ["superadmin", "admin", "user", "master_forms_only"],
        }[role.value]
    )


def test_forms_only_account_is_organization_scoped_and_denied_other_modules():
    user = actor(DVTDefaultRoles.MASTER_FORMS_ONLY)
    assert user_has_organization_scope(user)
    assert not user_has_organization_wide_access(user)
    assert not user_has_global_access(user)
    assert not user_has_admin_access(user)
    client = TestClient(app_for(user))
    for path in (
        "/projects",
        "/nodes/",
        "/config/expressions",
        "/db-connections/kinds",
        "/public/db-connections/kinds",
        "/organizations",
        "/admin/users",
        "/queue",
        "/store",
        "/system/stats",
        "/logs/",
        "/mcp-tokens",
        "/extensions/sample/state",
    ):
        assert client.get(path).status_code == 403, path
    for path in ("/projects", "/public/projects/p/tasks/new", "/store"):
        assert client.post(path).status_code == 403, path
    with pytest.raises(WebSocketDisconnect) as error, client.websocket_connect("/ws?project_id=p"):
        pytest.fail("The project socket must be refused")
    assert error.value.code == 1008


def test_restricted_session_cannot_use_other_modules(monkeypatch):
    # Exercise the reverse restriction and the default for unknown role names.
    monkeypatch.setitem(ROLE_PERMISSIONS, "example", frozenset({ModulePermission.PROJECTS}))
    user = actor("example")
    client = TestClient(app_for(user))
    assert client.get("/config/expressions").status_code == 200
    for path in ("/master-forms", "/public/db-connections/kinds", "/logs/", "/mcp-tokens"):
        assert client.get(path).status_code == 403
    user.role = "unregistered"
    assert client.get("/user/info").json()["permissions"] == []
    assert client.get("/config/expressions").status_code == 403
    assert client.post("/public/projects/p/tasks/new").status_code == 403
    with pytest.raises(WebSocketDisconnect) as error, client.websocket_connect("/ws?project_id=p"):
        pytest.fail("The project socket must be refused")
    assert error.value.code == 1008


def dependencies(node):
    for child in node.dependencies:
        yield child.call
        yield from dependencies(child)


def test_gateway_routes_have_explicit_permissions_or_exemptions():
    exempt = {
        "get_version",
        "get_system_state",
        "get_runtime_config",
        "get_user_info",
        "get_user_time_zones",
        "update_user_time_zone",
        "get_setup_status",
        "pair_setup",
        "submit_setup_step_organization",
        "submit_setup_step_superadmin",
        "submit_setup_step_app_settings",
        "get_extension_frontend",
        "get_extension_frontend_asset",
        "connect_instruction",
        "claim_connect_code",
    }
    assert {
        route.name
        for route in router.routes
        if not any(
            isinstance(getattr(dep, "module_permission", None), ModulePermission)
            for dep in dependencies(route.dependant)
        )
    } == exempt
    assert set(ROLE_PERMISSIONS) == set(DVTDefaultRoles.values())
    assert all(isinstance(tool.permission, ModulePermission) for tool in TOOLS.values())


def test_mounted_auth_api_keys_only_use_the_guarded_dependency():
    auth = create_auth_app()
    assert auth.dependency_overrides[usrak_access].module_permission == ModulePermission.API_KEYS
    guarded = {
        (method, route.path)
        for route in auth.routes
        if hasattr(route, "dependant")
        if usrak_access in dependencies(route.dependant)
        for method in route.methods
    }
    assert guarded == {
        ("GET", "/api-tokens"),
        ("POST", "/api-tokens"),
        ("DELETE", "/api-tokens/{token_identifier}"),
    }


def test_assignment_policy_and_existing_auth_restrictions():
    ensure_role_assignable(actor("admin"), DVTDefaultRoles.USER)
    ensure_role_assignable(actor("superadmin"), DVTDefaultRoles.SUPERADMIN)
    with pytest.raises(UserActionForbiddenHTTPError):
        ensure_role_assignable(actor("user"), DVTDefaultRoles.USER)
    with pytest.raises(UserActionForbiddenHTTPError):
        ensure_role_assignable(actor("admin"), DVTDefaultRoles.SUPERADMIN)
    for manager in ("admin", "superadmin"):
        ensure_role_assignable(actor(manager), DVTDefaultRoles.MASTER_FORMS_ONLY)
    with pytest.raises(UserActionForbiddenHTTPError):
        ensure_role_assignable(actor("master_forms_only"), DVTDefaultRoles.USER)
    rules = _management_rules()
    assert set(rules) == {"admin", "superadmin"}
    assert rules["admin"].create == {"admin", "user", "master_forms_only"}
    assert rules["admin"].update == rules["admin"].delete == {"user", "master_forms_only"}
    assert (
        rules["superadmin"].create
        == rules["superadmin"].update
        == rules["superadmin"].delete
        == {"admin", "user", "master_forms_only"}
    )
