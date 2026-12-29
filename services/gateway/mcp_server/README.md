# DVT AI MCP

The DVT MCP server (server name `dvt_ai_mcp`) serves end users and their coding agents. The
Gateway process serves it at `/mcp`, outside the `/api` prefix, as stateless Streamable HTTP with
JSON responses (SDK `mcp==2.0.0`). There is no separate container, no internal HTTP facade and no
shared secret: each tool call runs the Gateway's MCP tool handlers
(`services/gateway/routes/internal/ai_mcp`) in the same process, and those handlers own
authorization, scope checks, graph mutations, catalog access and task lifecycle operations.

## Serving

| File | Role |
| --- | --- |
| `server.py` | Tools, server instructions, schema slimming, metrics, the bearer check and `create_http_app()` |
| `calls.py` | In-process tool calls: token check, database session, error mapping, time limit |
| `models.py` | Typed tool arguments (graph patches, DDL, catalog inputs) |
| `mount.py` | The `/mcp` route, the runtime switch and the lazy start of the server |

MCP is switched by the runtime setting `ai_mcp.enabled` (superadmin only; the settings screen or
the settings API). While it is off, or while the setting cannot be read, `/mcp` answers HTTP `503`
with `{"error": {"code": "AI_MCP_DISABLED", ...}}` before the token is checked. The SDK and the
tool definitions are loaded when MCP is first found enabled, at Gateway start or on the first
request after the switch, and stay loaded after a switch-off. During a DVT update the Gateway
answers `/mcp` with its usual `503` `SYSTEM_UPDATING`.

Every HTTP request needs `Authorization: Bearer <MCP token>`. A missing or invalid token answers
`401` with `{"error": {"code": ..., "message": ...}}` (`AUTH_INVALID`, `TOKEN_EXPIRED`,
`TOKEN_REVOKED`); a token check that fails or times out inside the Gateway answers `503`. Each
tool call authenticates the token again in its own database session.

The transport accepts only the exact hosts and origins of the installation's public addresses,
taken from `GATEWAY_ORIGINS` (set from `DVT_PUBLIC_URL` in Compose); DNS-rebinding protection is
on. An entry that is not an `http`/`https` URL with a host is skipped with a warning. The metrics
(`dvt_ai_mcp_*`) appear with unchanged names on the Gateway's `/metrics` endpoint.

A tool call is limited to 58 seconds. After that the agent gets `GATEWAY_TIMEOUT` and the call
keeps running in the Gateway to its commit or rollback; Gateway shutdown cancels the calls still
running.

## MCP access modes

A superadmin can change **MCP access mode** in AI settings or send a JSON string to
`POST /api/app-settings/ai_mcp.access_mode`. The Gateway checks the mode on each tool call.

| Value | Effect |
| --- | --- |
| `anonymized` (default) | All authorized tools operate on live resources. The Gateway masks the responses described below. |
| `strict` | Schema-only access with the execution restrictions below. |
| `full` | Standard tool responses, including live data, subject to normal permissions and secret filtering. |

On upgrade an explicitly stored `ai_mcp.schema_only` becomes `strict` for true or `full`
for false. Installations that relied on the previous implicit strict default now allow
authorized writes and code execution. Review existing tokens before upgrading.

Set `access_scope.schema_only` to `true` when issuing a token, creating an agent connect code,
or restricting an existing token. The restriction persists across resource scope edits.
Issue a new token to restore standard access. The token response describes its own restriction.
Such a token always uses strict mode regardless of the installation setting.

### Anonymized responses

Results carry `access_mode: "anonymized"`. SQL keeps its existing read-only checks. For
example, `SELECT email, amount FROM sales` can return
`{"email":"user1@example.invalid","amount":"[INT_1]"}`. The placeholders preserve
repetition within a column and response. Nulls remain null. Aggregates are masked too.
Never use these values as real inputs or compare them across requests.

Master Form samples and file previews follow the same convention. File headers become
positional column names. Use `list_storage` item paths as supplied for subsequent listings,
previews and constant graph `path` inputs. Valkey stores the token-scoped mappings for
30 minutes. Graphs save the resolved path. File sizes and common extensions remain visible.

Graph reads hide constants and expressions. Omit hidden inputs from updates to preserve them.
Task logs expose timestamp, level, event category and task diagnostics. Raw messages,
tracebacks, free-form error details and comments are withheld. Published agent skills,
node contracts, technical names and identifiers are visible. Keep private data out of them.

Masking protects ordinary MCP responses. SQL filters can still reveal facts through row
counts, nulls and equality patterns. Python, extensions and writers can process or send
real data outside MCP. Use strict mode for agents that should lack those capabilities.

### Strict access

Protected results carry `schema_only: true`. The standard tool descriptions below describe
standard access. In strict mode the following limits apply.

- Project, connection, table, column and Master Form names and technical identifiers remain
  visible. Treat names as public metadata. Never put personal data in them.
- `get_database_table` and `get_master_form` return one `synthetic_example` built only from
  types. An unknown type yields null. The example makes no claim about real values, uniqueness,
  row counts or relationships. Passing `sample_rows=0` omits the form example.
- Graph reads retain topology, accessible connection references and concurrency tokens.
  Leave inputs marked `redacted` out of a patch to preserve their values. Project variables,
  comments, connection settings, task messages and detailed error text are withheld.
- Use `search_nodes` and `get_node_definition` for the supported built-ins. The agent can create
  projects and validate and save graphs within the token's scope. Both the original and the
  proposed graph must use approved nodes and no expressions. Saves skip automatic metadata
  inference. Existing schedules and other users can still run saved projects independently.
- `run_project` executes the approved graph or a target and its upstream dependencies on
  real data inside DVT. Connection permissions still apply. Code, extensions, expressions,
  runtime variable overrides and external writers are blocked. Use fixed source identifiers
  and connect a DB reader to its connection node. A run can consume resources
  and populate DVT caches. Its status can reveal whether an operation succeeded on real data.
- Poll `wait_task` to a terminal state. On error, `wait_task` and `get_task` return a known
  termination reason or a `diagnostic` with a fixed code and hint. For node failures recorded
  by an updated MCP worker it also identifies the failing approved node by ID and type.
  Check its definition and upstream schema, patch only the affected inputs and retry.
  Older tasks and failures without node attribution get a generic hint.
- Other operations, including live SQL, storage, skills, logs, scheduling, DDL and extension
  management, return `SCHEMA_ONLY`.

This boundary covers the Gateway MCP endpoint. Data pasted into a chat, other tools and
previously returned results are outside its scope.

## Tool results and errors

Every tool returns exactly one text content holding compact JSON (no indentation, non-ASCII
characters kept) and no `structuredContent`; tools advertise no `outputSchema`. The exception is a
successful `get_skill`, whose text is the requested markdown document itself. Advertised input
schemas omit pydantic titles and `default: null`, and top-level optional parameters are shown
without their null variant, because the server drops top-level nulls before forwarding. Nested
models keep nullable types where an explicit null has meaning (for example removing a node input,
clearing a comment or a field description). Server-side validation is unchanged.

A Gateway failure is a tool result with `isError: true` whose text is
`{"error":{"code":...,"message":...,"details":...}}` (`details` only when present), not a
JSON-RPC protocol error, so the model sees it and can correct itself. Structured 4xx errors of
the tool handlers are passed through with their code, message and details. A 5xx error keeps its
code only when the server knows it; otherwise it becomes `GATEWAY_UNAVAILABLE` with a generic
message. An error without a valid code is never echoed (`INVALID_ARGUMENTS` for 422, otherwise
`GATEWAY_UNAVAILABLE`). Any other failure (database or Orchestrator unavailable, an unexpected
error) is `GATEWAY_UNAVAILABLE` with a generic message, logged with the tool name but not the
arguments. `GATEWAY_TIMEOUT` means the call did not finish within 58 seconds and the outcome is
unknown: re-read the state before retrying a mutation. Arguments that fail the server's own
schema validation are also `isError` results, with the SDK's plain-text validation message.

Server instructions are kept under the 4,096-character limit after which Claude Code truncates
them; rules that concern one tool or parameter live in that tool's or parameter's description.
Procedures that span several tools live in agent skills (see below); the instructions tell the
agent to load the `dvt-mcp-projects` skill before its first change or project run in a session.

## Extension management

Extensions can run code across the DVT instance. All eight tools require a superadmin whose MCP
token covers all projects and connections (`projects.mode=all` and `db_connections.mode=all`).
Other callers get `SCOPE_DENIED`. Use trusted releases and packages only.

| Tool | Behavior |
| --- | --- |
| `list_extensions(extension_name?)` | Read installed and cached marketplace entries, optionally by exact technical name. |
| `sync_extensions()` | Refresh the local marketplace catalog and return the available entries. |
| `install_extension(extension_name, version?)` | Install a new extension listed by the marketplace. |
| `update_extension(extension_name, version?)` | Update an installed extension from the marketplace. |
| `preview_extension_package(content_base64, upload_id?, final=true)` | Stage a local `.dvtx` and check compatibility without installing it. |
| `install_extension_package(package_id)` | Install or update from a completed preview using the offline installer. |
| `set_extension_enabled(extension_name, enabled)` | Enable or disable an installed extension without removing files. |
| `uninstall_extension(extension_name, drop_extension_data=false)` | Remove the runtime and files. Keep the catalog record. Erase the extension schema and state only if explicitly requested. |

Start with `sync_extensions` for marketplace discovery. Both list and sync return `items` with
the technical `name`, `current_version`, `recommended_version`, and per-release compatibility
and operation in `catalog_versions`. Omitting the version selects the latest compatible stable
release. An installed version at least that new stays in place. Specify an RC explicitly.
`update_extension` and `install_extension_package` accept `allow_downgrade` and `allow_reinstall`,
both false by default. Only set the corresponding flag for an explicitly requested operation.

After installation, read `list_extensions(extension_name)` to check the version and `ready`.
Workers may still be installing dependencies. A ready extension is installed, enabled and has
`deps_status=ready`. If `has_error` is true, consult the extension screen for diagnostics.
Tool results omit private state, manifests, download URLs, installation paths and raw errors.
After a timeout, check the current state before deciding whether another change is needed.

### Upload a local .dvtx

Send standard base64 of the file bytes, without line breaks. The Gateway accepts up to 2 MiB
of decoded data per call to stay within the 4 MiB HTTP request limit. Larger files use sequential
calls with the same token. Each non-final response gives `received_bytes` and a new single-use
`upload_id`. If a continuation is lost or expires, restart the upload. The existing
`EXTENSION_PACKAGE_MAX_SIZE_BYTES` limit applies to the complete file. Abandoned uploads share
the package staging cleanup policy.

With a connected Python MCP client, stream the file from the client machine without sending
file paths or package bytes through chat.

```python
import base64
import json
from pathlib import Path


async def preview_dvtx(client, path: Path):
    args = {}
    with path.open("rb") as stream:
        while chunk := stream.read(2 * 1024 * 1024):
            args["content_base64"] = base64.b64encode(chunk).decode("ascii")
            args["final"] = not stream.peek(1)
            response = await client.call_tool("preview_extension_package", args)
            if response.is_error:
                raise RuntimeError(response.content[0].text)
            result = json.loads(response.content[0].text)
            if args["final"]:
                return result
            args["upload_id"] = result["upload_id"]
    raise ValueError("Empty extension package")
```

Check the returned name, version, operation, warnings, `compatible` and `offline_ready`
before passing the resulting `package_id` to `install_extension_package`. A partial upload ID
cannot be installed. An expired or consumed package needs a fresh preview.

## Agent skills

Skills are directories in the Agent Skills format: `<skill-id>/SKILL.md` with YAML frontmatter
and reference documents below it. `SKILL.md` frontmatter must carry `name` equal to the directory
name (lowercase letters, digits and single hyphens, at most 64 characters), a non-empty
`description` (at most 1,024 characters) and a version string in `metadata.version`.

The Gateway serves each skill from one of three sources:

| Source | Where it comes from | Compatibility |
| --- | --- | --- |
| `bundled` | `.agents/skills/` copied into the Gateway image | always fits the image it shipped in |
| `imported` | a bundle zip uploaded by a superadmin, stored in PostgreSQL | `metadata.dvt_version` must fit the running DVT version |
| `fetched` | a bundle zip the Gateway downloads from a configured address, stored in PostgreSQL | `metadata.dvt_version` must fit the running DVT version |

For each skill ID, agents get the compatible copy with the highest `metadata.version` (compared as
versions, so `1.10.0` is higher than `1.9.0`); on equal versions the order is bundled, then
imported, then fetched. **An update must raise `metadata.version` above the bundled copy to be
served.** The running version is the one
in `pyproject.toml`; its base version is compared, so `1.25.0rc1` fits `>=1.25,<1.26`. After a DVT
upgrade an imported bundle built for the previous version stops being served by itself.

Sources are read on every call (the bundled files from disk, the imported and fetched archives
from PostgreSQL); nothing is cached. A bundled skill that fails the frontmatter checks is left out and
logged. A stored archive that no longer validates (for example after an upgrade changed the
rules) is logged, holds no skills, and its reason appears in the status; the bundled copy keeps
being served.

| Tool | Behavior |
| --- | --- |
| `list_skills()` | `{skills: [{id, description, version, source, documents: [{path, chars}]}]}`, sorted by ID; `source` is `bundled`, `imported` or `fetched`. |
| `get_skill(skill_id, document="SKILL.md")` | The document as plain markdown text. `document` is an exact path or a file name that is unique in the skill (`build-graph.md` finds `references/build-graph.md`). |

Both tools are read-only and available to any valid MCP token. An unknown skill fails with
`SKILL_NOT_FOUND` (`details.available_skill_ids`), an unknown document with
`SKILL_DOCUMENT_NOT_FOUND` (`details.available_documents`).

### Skill bundles

A bundle is a zip whose root holds one skill directory per skill; there is no manifest. Each
`SKILL.md` in a bundle must also carry `metadata.dvt_version`, a version range such as
`>=1.24,<1.25`. The whole bundle is rejected, with the member and the rule named, when any of
these fails:

- the archive is at most 2 MiB, has at most 200 members and at most 8 MiB uncompressed in total;
- no encrypted members, symbolic links or other special files, no duplicate names;
- no absolute paths, drive letters, backslashes, or empty, `.` or `..` path parts;
- no files at the archive root; every top-level directory holds a valid `SKILL.md`;
- every file is UTF-8 text; the archive holds at least one skill;
- every skill's `dvt_version` fits the running DVT version.

An accepted bundle replaces the previous imported one; a rejected upload leaves it untouched. A
bundle may hold lower versions than the bundled copy: it is stored, and the status shows that
those skills are not served.

Build a bundle from `.agents/skills/` with the project virtual environment, from the repository
root:

```bash
python -m scripts.misc.build_agent_skills_bundle                # writes tmp/dvt-skills.zip
python -m scripts.misc.build_agent_skills_bundle --output dist/dvt-skills.zip \
    --dvt-version '>=1.24,<1.25'
```

The script stamps `metadata.dvt_version` into each `SKILL.md` inside the archive only (default:
the minor version in `pyproject.toml`, for example `>=1.24,<1.25`), checks the archive with the
same reader the Gateway uses, and prints each skill's ID, version and range, the archive size
and its SHA-256. The archive is deterministic: the same files give the same SHA-256. Zips made by
other tools often add entries such as `__MACOSX/` that the Gateway rejects.

### Fetching the published bundle

A Gateway that can reach the publishing address updates its skills by itself. The address is a
Gateway environment variable that cannot be changed at runtime, because it decides whose
instructions agents follow. Switching fetching on and off and the interval are runtime settings,
changed by a superadmin in the settings screen or through the settings API (`/api/app-settings`):

| Setting | Default | Meaning |
| --- | --- | --- |
| `ai_mcp.skills_fetch_enabled` (runtime) | `true` | Turns fetching on or off. |
| `DVT_AI_MCP_SKILLS_FETCH_URL` (environment) | empty | The bundle address. `{minor}` is replaced by the major and minor of the running DVT version (`1.24` for `1.24.3` and `1.24.0rc2`). Only `http` and `https` are accepted. |
| `ai_mcp.skills_fetch_interval_sec` (runtime) | `43200` (12 hours) | Time between checks; at least `3600`. |

Fetching runs only when MCP is enabled (`ai_mcp.enabled`), fetching is enabled and an address is set; until
an address is configured nothing is downloaded. The Gateway refuses to start when an address is
set and it is not `http`/`https`. The Gateway reads the runtime settings every minute, so a change
takes effect within a minute without a restart.

The first check runs a random 15 to 120 seconds after startup (or at once when fetching is switched
on later), then every interval with 10 percent jitter. Each check is one anonymous GET: redirects
are followed (only to `http`/`https`), the standard proxy variables (`HTTPS_PROXY`, `HTTP_PROXY`,
`NO_PROXY`) are honoured, and no cookie, credential or instance identifier is sent. The connection
must open within 10 seconds, the server must not pause for more than 30 seconds, the whole download
must finish within 60 seconds, and the body may not exceed 2 MiB. Each check ends with one outcome,
logged in one line:

| Outcome | Meaning |
| --- | --- |
| `updated` | The published bundle was valid, fits the running version and replaced the fetched one. A lower published version also replaces it: the fetched copy mirrors what is published, so a publisher can roll back. |
| `unchanged` | The published bundle has the SHA-256 of the stored one. |
| `not_published` | The address answered `404`; nothing changes. |
| `rejected` | The bundle breaks a rule in "Skill bundles" or does not fit the running version; the stored fetched bundle stays. Logged as a warning. |
| `failed` | The download failed (network error, timeout, another HTTP status, too large); the stored fetched bundle stays and the next interval tries again. Logged as a warning. |
| `skipped` | Another Gateway process was writing the fetched bundle at that moment. |

The last check of the running Gateway process is shown in the status (`fetch.last_check`); it is
kept in memory only and is empty after a restart until the first check. While MCP is
enabled but fetching is off (disabled or no address), the Gateway removes the stored fetched
bundle once and logs it, so turning fetching off stops serving what was fetched within a minute.
After the address changes, the previously fetched bundle stays served until the new address
delivers a bundle.

#### Publishing bundles

Publish in a dedicated repository, for example `https://github.com/<owner>/<repo>`:

1. Keep one release per DVT minor version, tagged `dvt-<minor>` (for example `dvt-1.24`), with one
   asset named `dvt-skills.zip`. The instance address is then
   `https://github.com/<owner>/<repo>/releases/download/dvt-{minor}/dvt-skills.zip`.
2. Build the asset with `python -m scripts.misc.build_agent_skills_bundle` (see "Skill bundles") for
   that minor version.
3. Raise `metadata.version` in `SKILL.md` for every published change; the bundled copy wins
   otherwise.
4. To publish, replace the release asset. Connected instances pick it up at their next check.

A closed site either points `DVT_AI_MCP_SKILLS_FETCH_URL` at an internal mirror that serves the
same file, or downloads the file from the release page and imports it by hand. Protect the
publishing repository (required two-factor sign-in, restricted rights to create releases and
tags): a published skill is instructions that agents follow on every connected instance.

### Superadmin API

All three endpoints require a superadmin signed in to DVT; the Gateway reads the session from the
`access_token` cookie. They work while MCP is disabled; `mcp_enabled` in the status
tells whether agents can read the skills yet. Each answers with the status:

```text
{dvt_version, mcp_enabled,
 fetch: {active, address: str | null, interval_sec,
         last_check: {checked_at, outcome, detail} | null},
 active: [{skill_id, source, version}],
 sources: [{source, archive: {sha256, file_name, size_bytes, received_at, received_by_user_id} | null,
            error: str | null,
            skills: [{skill_id, version, dvt_version, active, inactive_reason}]}]}
```

`inactive_reason` is `incompatible` (the range does not fit the running version) or `not_newest`
(another compatible copy wins). Sign in once and keep the cookie:

```bash
curl -c cookies.txt -H 'Content-Type: application/json' \
    -d '{"auth_provider": "email", "email": "<superadmin-email>", "password": "<password>"}' \
    https://<dvt-host>/api/auth/sign-in

# Status
curl -b cookies.txt https://<dvt-host>/api/agent-skills/status

# Upload (replaces the imported bundle)
curl -b cookies.txt -F 'file=@tmp/dvt-skills.zip' https://<dvt-host>/api/agent-skills/imported-bundle

# Remove the imported bundle (agents get the bundled copy again)
curl -b cookies.txt -X DELETE https://<dvt-host>/api/agent-skills/imported-bundle
```

A refused upload answers `400` (`AGENT_SKILLS_005`, invalid bundle, including an empty upload),
`413` (`AGENT_SKILLS_006`, over 2 MiB) or `422` (`AGENT_SKILLS_007`, a skill does not fit the
running DVT version), with the reason in `exc_data`. Imports and removals are logged with the
user ID, the SHA-256 and the skill IDs and versions.

## Projects and schedules

If it is unclear whether the user wants an existing or a new project, ask before changing anything.
Explicit intent needs no repeat confirmation. Never reuse a similar project in place of creating
a requested new one. `create_project(name, folder_id=None)` creates an empty project owned by the
token's user in their organization; the name must be non-empty. The token must have
`projects.mode=all`; selected-project tokens receive `SCOPE_DENIED`. Folder access follows the
ordinary Gateway rules. Read the new project's graph before applying graph changes.

Schedule tools require ADMIN/SUPERADMIN and access to the project through both the user and token:

| Tool | Behavior |
| --- | --- |
| `list_project_schedules(cursor=None, limit=50)` | Paginated accessible schedules, including disabled ones. |
| `get_project_schedule(project_id)` | Settings, next run, recent runs and latest retry chain; `schedule: null` if absent. |
| `set_project_schedule(project_id, cron, ...)` | Create or replace settings and immediately enable the schedule. |
| `update_project_schedule(project_id, patch)` | Change supplied settings, preserving omitted values and enabled state. |
| `set_project_schedule_enabled(project_id, enabled)` | Enable or disable an existing schedule without replacing its settings. |

Use `preview_project_schedule(project_id, cron, time_zone)` for named zones. Save local cron with the same `time_zone` and `preview_token`. Supply `expected_row_version` for edits and a fresh token on enable. Re-read after conflict. Legacy cron uses five fields in **UTC**. Ask for the user's timezone when local-time intent is ambiguous.
Settings follow Scheduler defaults: `force_exec=false`,
`max_retries=0` (0–10), `retry_delay_seconds=60` (1–86400),
`retry_backoff="fixed"` (or `"exponential"`), `retry_max_delay_seconds=3600` (1–86400).
For exponential backoff the maximum delay must be at least the base delay.
An update patch must be non-empty; omit unchanged settings, never pass null.
Use the enabled tool rather than a `disabled` patch field.

Activation and changes to enabled schedules check graph connection access, as manual MCP runs do.
Disabling remains possible when connections are unavailable. It cancels the scheduler retry chain
and prevents future scheduled attempts; stopping a running task is a separate task operation.
Schedules persist independently of the MCP token's lifetime, using existing Scheduler semantics.

Mutations return Scheduler confirmation. Read back with `get_project_schedule` to verify settings
and `next_run_time`; a schedule-only change does not require an immediate project run.
Missing schedules on update/toggle return `SCHEDULE_NOT_FOUND`, invalid settings return
`INVALID_ARGUMENTS`, insufficient role/scope returns `SCOPE_DENIED`, inaccessible projects return
`PROJECT_NOT_FOUND_OR_DENIED`, and service failures return `SCHEDULER_UNAVAILABLE`.

## Node documentation

Use `search_nodes` to discover suitable nodes, then read `get_node_definition` before first
configuring each selected type. Its machine schema supplies types and allowed values; colocated
documentation explains selection, configuration, outputs, limitations, examples and common errors.
Consult it again when a parameter or failure is unclear.

Gateway reads `README.md` (English) and `README.ru.md` (Russian) from the installed node package.
Pass `locale="ru"` for Russian; an absent translation or unsupported locale falls back to English.
For an available node without a README, `documentation` remains `null`; unavailable nodes retain
the existing access/error behavior. Documentation ships with the matching code version.

A non-empty `search_nodes.query` also searches README text in the requested locale (with the same
fallback). Results contain compact summaries, never the complete README. Full text is returned
only by `get_node_definition` for a specific node. JSON examples contain parameter values without
an MCP request envelope; required graph edges are described separately.

All built-in node inputs, including inherited and hidden fields, provide `agent_description`:
non-localized guidance about prerequisites, value selection and configuration mistakes. This also
covers experimental, deprecated, testing and internal packages. The localized `description` remains
the UI help text. Agents should read both and consult the node README for interactions and examples.
The field stays optional for extensions and older definition payloads; when it is absent or null,
use the existing description and README. Nested input schemas may carry the same
`agent_description` metadata on their properties.

General server instructions and graph-patch schemas are independent of concrete node classes.
Node-specific configuration guidance belongs to the node's fields and colocated documentation.
Optional inputs can still require a deliberate choice; omitting them follows the documented
behavior, not a universal policy to skip configuration.

## Database comments

`browse_database` includes an optional `comment` on table/view items.
`get_database_table` includes `item.comment` and `item.columns[].comment`, so agents can
interpret tables and columns using source documentation. These fields are available through
the corresponding public Gateway catalog endpoints as well.

PostgreSQL, MySQL/MariaDB, SQL Server (`MS_Description`), Oracle and ClickHouse comments are
read from the source. Missing/empty or unsupported comments (including SQLite) are `null`.
Non-empty text is preserved, including Unicode and line breaks. If a separate optional comment
query fails, available structure is still returned and a safe warning is logged.
Catalog comments follow the existing cache TTL and refresh operation.

`ReadTableFromDBV3` preserves source table/column comments in its output metadata during full
reads, metadata-only execution and execution-cache restoration. Older node metadata without
these fields remains readable; refresh metadata or rerun the node to obtain comments.
Propagation through transform nodes and creating/updating/deleting comments are outside this
read-only feature.

## Read partitioning advice

`suggest_read_partitioning` profiles partition-key candidates before an agent sets
`partition_col` / `partition_grouping` of `ReadTableFromDBV3` or `ReadQueryFromDBV3`. Pass
`connection_id` and exactly one of `table_name` (with optional `database_name` /
`schema_name`) or `sql_code`; optional `columns` (candidates; default up to `candidate_limit`
scalar columns, sort-key/index columns first), `read_columns` (the reader's selected columns,
for the row width), `npartitions` and `max_rows_per_partition` (planned overrides).

The response holds per-column `statistics` (distinct count, `max_repeat` with
`max_repeat_value`, NULLs, min/max, `source` and `estimated`), the planner `sizing`
(`target_npartitions`, rows per partition, the `max_rows_per_partition` ceiling),
ranked `recommendations` with node-ready `partition_col`, `partition_grouping`, `npartitions`
and `max_rows_per_partition` plus reasons/warnings, and `excluded` columns with reasons.
Relations up to `READ_V3_KEY_STATS_SAMPLE_ROWS` rows are profiled exactly; larger ones use
estimates (ClickHouse `uniq` plus a sample, PostgreSQL `pg_stats`, sampling elsewhere).
Queries follow the `query_database_readonly` policy (one read-only SELECT/WITH, PostgreSQL,
MySQL, Oracle and ClickHouse only) and the request is limited by
`READ_V3_KEY_STATS_TIMEOUT_SEC`. The same contract is available as
`POST /db-connections/{connection_id}/partitioning-advice`.

## Preparing write targets

Use scoped MCP DDL for one-time preparation before applying/running the graph. Configure the
writer with an explicit column mapping; no DDL node or signal dependency is needed for that setup.

- `resolve_write_columns` is read-only. Pass the known DataFrame metadata, target and optional
  mapping/policies. Use `typed_create` before creating a missing table and `existing_table` for
  an existing one. It returns effective mapping, differences, diagnostics and suggested actions.
  Use it on initial writer setup or schema changes, not before every unchanged pipeline run.
- `create_database`, `create_schema`, `create_table` prepare missing objects.
  Existing objects are unchanged; create_table does not update their columns.
- `apply_table_column_actions` supports add/drop/recreate, comments and nullability.
  Preview every batch with `dry_run=true` (MCP default), review SQL/diagnostics, then apply the
  same batch explicitly with `dry_run=false`. During preview, applied_actions describes planned
  actions and table_metadata is absent; apply returns refreshed table metadata. Reread the
  catalog and resolve mapping again after changes. Preview alone needs no repeat user approval.

Suggestions do not authorize destructive changes. Drop/recreate require explicitly agreed data
loss; recreate_column drops and adds the column, rather than converting existing values.
For comment deletion supply explicit `comment: null`. set_column_nullable requires an explicit
boolean and no column/comment fields. Preview does not scan data for NULLs; apply checks them
before the first DDL when tightening nullable. Pause concurrent ClickHouse writes for that change.
DDL may partially commit depending on dialect: after failure or timeout, inspect the target and
plan remaining actions instead of blindly replaying a batch. Apply attempts invalidate the
catalog even on failure; preview and resolution do not.

Use runtime DDL nodes only when schema changes belong to execution or MCP lacks the required
operation. Discover specialized nodes first; justify generic SQL fallback and enforce execution
ordering. The MCP server has no arbitrary write-SQL tool, table truncation/recreation tool, or
new connection privileges. New arguments are typed transport models; Gateway owns execution and
validates its existing DDL contracts. Invalid arguments return INVALID_ARGUMENTS from the Gateway's
tool handlers; execution failures remain redacted DDL_OPERATION_FAILED/DDL_UNSUPPORTED errors.

## Configuration

MCP is off by default. A superadmin turns it on with the runtime setting `ai_mcp.enabled` in the
settings screen or through the settings API; the change needs no restart. The Gateway also accepts
MCP token and agent connection requests only while the setting is on; otherwise they answer `503`.
`DVT_AI_MCP_ENABLED=true` at Gateway start writes that setting once when it was never stored; a
stored value is never overwritten.

The Gateway image carries the SDK (`mcp==2.0.0` in `services/gateway/requirements.txt`); no
other service or variable is needed. `GATEWAY_ORIGINS` (one or more semicolon-separated public
DVT URLs, filled from `DVT_PUBLIC_URL` in Compose) gives the exact Host and Origin allowlists.

There is no separate `dvt-ai-mcp` Compose service and no `ai-mcp` profile. The proxy sends
`/mcp` and `/mcp/*` to the Gateway unconditionally, with response buffering off for that path. A
`dvt-ai-mcp` container left from an earlier deployment is removed by running
`scripts/docker/deploy_dev.py` or `scripts/docker/deploy_prod.py` once with `--remove-orphans`.

## Connecting agents with a one-time link

Users do not have to configure MCP clients by hand or paste tokens into a chat. Gateway issues
a connection link whose Markdown instruction an AI agent (Claude Code, Codex, Cursor, Gemini CLI
and other coding agents) follows to configure its own client with the client's native commands
(`claude mcp add`, `codex mcp add`, `mcp.json`, `code --add-mcp`).

1. `POST /api/agents/connect` (cookie auth) with the token `access_scope`, optional `name` and
   `token_expires_at` returns `{ id, code, connect_url, expires_at }`. No token exists yet.
2. The user gives `connect_url` (`/api/agents/connect/<code>.md`) to the agent. The instruction
   is anonymous and contains no secret: only the address of the exchange endpoint.
3. The agent runs the command from the instruction, which embeds
   `$(curl -sf <dvt>/api/agents/claim/<code>)`: the shell substitutes the token straight into
   the client configuration, so it never reaches the model context or the chat history.
4. `GET /api/agents/claim/<code>` creates the MCP token for the link's owner and returns it as
   plain text. Every claim issues a new token and revokes the previous one, so an agent whose
   first attempt to store the token failed simply retries. A code lives
   `DVT_AGENT_CONNECT_CODE_TTL_SEC` (600 s) and accepts at most `DVT_AGENT_CONNECT_MAX_CLAIMS`
   (5) exchanges; afterwards the endpoint answers 410.
5. `GET /api/agents/connect` lists the user's links with `status`
   (`pending | claimed | expired | revoked`); `DELETE /api/agents/connect/<id>` revokes a link
   and the token it issued.

The UI sends its origin (`base_url`, `window.location.origin`) when creating a link; Gateway
accepts it only if it is one of the installation's public addresses (`GATEWAY_ORIGINS`, filled
from `DVT_PUBLIC_URL`) and builds every link in the instruction from it, so multi-host
installations get links for the host the user actually uses. Codes are stored in Valkey (digest
only) with key TTLs; nothing is persisted in Postgres except the MCP token itself. The
instruction template is `services/gateway/routes/agents/connect_template.md`. Connected agents
read the `dvt-mcp-projects` skill through `list_skills` and `get_skill` (see "Agent skills").

## Codex

Create a purpose-bound MCP token through `POST /api/mcp-tokens`, copy the returned token once, and
store it in an environment variable, or use the connection link above and let Codex configure
itself. A Codex configuration is:

```toml
[mcp_servers.dvt]
url = "https://<dvt-host>/mcp"
bearer_token_env_var = "DVT_MCP_TOKEN"
default_tools_approval_mode = "writes"
tool_timeout_sec = 60
```

The server offers tools for extension management, project and graph discovery, node search, agent skills,
atomic graph validation and patching, server-side graph layout, connection listing (SQL, file and
Kafka connections; other queue types are excluded), SQL/file catalogs, bounded read-only previews,
read partitioning advice, scoped idempotent creation of missing databases/schemas/tables,
read-only write-column resolution and preview/apply column actions, the Data Catalog (dataset
search, usage, global descriptions, schema refresh, rename confirmation), column lineage
(node fields, project columns, field explanation and dependents, node column descriptions),
project creation, scheduling, and task lifecycle.
It does not expose arbitrary write SQL, MCP resources or prompts, OAuth, stdio, legacy SSE,
project update/deletion, folder management, subgraph CRUD, schedule deletion, connection CRUD,
queue read/write tools, or general file writes.


## Graph identities and layout

New nodes require a patch-local `ref`, not a permanent `id`. References must contain a
non-whitespace character, be at most 255 characters long, and be unique within `add_nodes`.
An edge endpoint is exactly one of `{"ref": "source"}` (a new node in this patch) or
`{"id": "node_existing"}` (an existing node). Identical strings in these two namespaces
do not collide. Updates/deletions continue to address existing permanent IDs.
References are not substituted inside input values, expressions, SQL, or Python.

For example, this patch creates a small conversion pipeline:

```json
{
  "add_nodes": [
    {
      "ref": "source",
      "node_type": "JsonToDataFrame",
      "inputs": {"json": {"kind": "constant", "value": [{"value": 1}]}}
    },
    {"ref": "sink", "node_type": "DataFrameToJson"}
  ],
  "add_connections": [
    {
      "source": {"ref": "source"},
      "source_output": "output",
      "target": {"ref": "sink"},
      "target_input": "df"
    }
  ]
}
```

Pass the patch and current `expected_graph_revision` / `expected_graph_etag` to
`apply_graph_changes`. Apply runs the same validation as `validate_graph_changes` atomically
before saving, so calling `validate_graph_changes` first is optional: it is a dry run that
writes nothing and returns `valid`, warnings, and a `preview` with created refs, change counts,
and moved node references / subgraph IDs. Use it only to preview warnings and layout. The old
`preview_graph_etag` has been removed: temporary graph identities are not the eventual stored
graph.

After successful validation during apply, Gateway creates `node_<uuid>` and `edge_<uuid>`
identities, saves the graph, and returns `node_ids_by_ref` together with the usual operation
result and actual revision/etag. Existing graph IDs are preserved without migration.
Errors/warnings address new nodes using `node_ref`; mixed node lists use `{ref}` / `{id}`
selectors. Invalid added edges may be identified by their zero-based `connection_index`.
Duplicate refs, unknown references, references to deleted nodes, caller-supplied IDs on additions,
and input positions are rejected. This replaces the previous contract without a compatibility mode.

Both validate and apply check every edge in the resulting graph against the node definitions.
Unknown ports produce `UNKNOWN_SOURCE_OUTPUT` / `UNKNOWN_TARGET_INPUT` inside
`GRAPH_VALIDATION_FAILED`, with the node, `endpoint`, `port`, and either `connection_index`
for an added edge or `connection_id` for an existing edge. No changes or tasks are saved.
An already stored invalid edge blocks patches that leave it in place; a patch removing the edge
can pass because validation inspects the resulting graph. Known data, signal, and variable ports
remain supported; pipeline validation still checks type compatibility.

After a timeout, reread the graph before planning remaining changes; never blindly recreate nodes
with refreshed concurrency tokens.

Agents cannot supply positions for either added or updated nodes. Structural edits automatically
rearrange affected connected components, considering both the original and resulting graph.
All edge types participate. Affected subgraphs and all their members move together; unrelated
components retain their positions. Parameter/comment-only edits do not cause layout.
The geometry and requested changes are persisted together; `GRAPH_LAYOUT_FAILED` aborts the patch.

Layout uses deterministic layers directed left to right, branch ordering, cycle condensation,
and collision avoidance against unchanged components. Cycles can be drawn but do not bypass
pipeline validation. Node size is estimated as a fixed 360 × 240 with gaps of 140 between layers,
80 between nodes, and 120 between components. Expanded panels use UI padding and a minimum
520 × 340; collapsed panels occupy 360 × 160. The server stores absolute node/group positions,
not measured browser sizes. Actual oversized UI cards can still overlap; this is not pixel parity
with the UI's ELK layout.

### Arrange an existing project

`auto_layout_project(project_id, expected_graph_revision, expected_graph_etag, dry_run=true)`
arranges the entire project, including subgraphs and isolated nodes. Preview returns
`moved_node_ids`, `moved_subgraph_ids`, `changes_count`, `bounds`, and current revision/etag.
Apply with `dry_run=false` and the same tokens; a concurrent edit requires a new preview.
No additional user confirmation is required when layout is already within the authorized task.

This operation checks access and structural references, but does not require configured inputs
or installed node extensions. Empty projects are accepted. It updates only changed coordinates,
does not execute pipelines or metadata inference, and leaves computational revision/dirty state
unchanged. The graph etag reflects changed positions. A no-op performs no graph writes.
Creating, deleting, or editing subgraph properties through MCP remains unsupported; automatic
movement of existing subgraphs is allowed.
