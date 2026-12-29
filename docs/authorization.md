# Module authorization

The Gateway resolves the current account on each authenticated request.
`GET /user/info` returns the role, effective `permissions` and `assignable_roles`.
The UI uses these lists for navigation and presentation. The Gateway enforces
access independently of what the UI renders or sends.

## Master Forms only

Admins and superadmins can select **Master Forms only** when creating or
editing a user. The API role is `master_forms_only`. It grants only
`master_forms` and uses the existing organization boundary. The default role
for new accounts remains `user`.

After the usual sign-in, the UI opens the form list or an authorized form
link. The account can manage forms, rows, schemas, versions and Excel files.
It cannot inspect usage by projects. Form responses omit `reader_project_count`
and `readers`. Deleting a referenced form still returns HTTP 409, without
the dependency list or project details.

Role changes apply to subsequent requests. When the account loses project
access, the Gateway closes its local project sockets. The UI refreshes grants
on focus and on a fresh session.

## Adding a role

1. Add a wire value to `DVTDefaultRoles` in `src/enums.py`. Keep the default
   registration role unchanged. The database stores a single role string.
2. In `src/utils/permissions.py`, explicitly list the new role's module grants
   and the administrators who can assign it. An unmapped role has no grants.
   Keep organization membership, ownership, and administrative scope in
   `src/utils/user_roles.py` and `src/utils/access_control.py` distinct from
   module admission. Review the mounted auth API's narrower management rules.
3. Choose at least one landing destination in the UI. Review ancillary requests,
   navigation inside permitted modules, and references to other modules in
   both success and error payloads. Module grants do not redact returned data.
4. Refresh the OpenAPI clients, add the role's label and presentation, and
   extend the Gateway and UI permission tests. Release the Gateway before
   the UI that consumes its session fields.

## Adding functionality

- Register a single-module router with `include_module` in
  `services/gateway/main_router.py`. For mixed routers, use
  `require_permission` with the operation's existing authentication dependency.
  Keep auth modes and resource checks in place. The route coverage test lists
  deliberate exceptions such as setup and session discovery.
- Add the required module to each MCP tool in the registry. MCP requires both
  the MCP grant and the tool's grant, in addition to existing token scopes.
  Authenticated extensions should use the dependencies in
  `dvt_extension_api.v1.gateway`. An explicitly public extension route remains public.
- In DVT UI, declare a permission on each private `ProtectedRoute`. Use the
  session grants for links, saved destinations, widgets and background requests.
  A role check is still appropriate for resource scope where ownership differs.
- Test direct requests, denied URLs, organization boundaries, session changes
  and missing grants. The starting points are `test_module_permissions.py` in
  the Gateway suite and `ProtectedRoute.test.tsx` in the UI.
