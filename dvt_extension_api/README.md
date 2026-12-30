# DVT Extension API

`dvt-extension-api` is the installable development distribution for the public
`dvt_extension_api` Python namespace used by DVT extensions.

The current V1 implementation is still a facade over DVT runtime internals. This
package therefore makes the public namespace installable/editable for extension
development, but it is not yet a standalone SDK and does not declare or vendor the
full DVT runtime dependency graph.

## Editable development install

The [DVT host setup](../docs/DEVELOPMENT.ru.md#2-зависимости-python-и-grpc-контракты)
includes an editable install of the API in the DVT project environment. If you
develop an extension in a separate environment, set `DVT_PROJECT_DIR` to the root
of the DVT checkout and target the extension's Python 3.13 interpreter explicitly.

On Linux:

```bash
export DVT_PROJECT_DIR="/path/to/dvt"
uv pip install --python "/path/to/extension/.venv/bin/python" --editable "$DVT_PROJECT_DIR/dvt_extension_api"
export PYTHONPATH="$DVT_PROJECT_DIR${PYTHONPATH:+:$PYTHONPATH}"
```

In PowerShell:

```powershell
$env:DVT_PROJECT_DIR = 'C:\path\to\dvt'
uv pip install --python 'C:\path\to\extension\.venv\Scripts\python.exe' --editable "$env:DVT_PROJECT_DIR\dvt_extension_api"
$env:PYTHONPATH = (@($env:DVT_PROJECT_DIR, $env:PYTHONPATH) | Where-Object { $_ }) -join [IO.Path]::PathSeparator
```

Because V1 currently delegates to `src` and `core`, concrete API modules still need
the DVT checkout on `PYTHONPATH` during development. Install the runtime dependencies
that the extension uses in its environment as well.

After that, extensions can use normal imports such as:

```python
from dvt_extension_api.v1.metadata import DataFrameMetadata
from dvt_extension_api.v1.node import DFOutputBaseNode
from dvt_extension_api.v1.parquet import FilenameTemplate, NamingContext
```

Changes made under `dvt_extension_api/` in the DVT checkout are immediately visible
to the environment where the package was installed with `-e`.

## Fernet key

Use the public security capability to obtain the effective DVT installation key:

```python
from cryptography.fernet import Fernet
from dvt_extension_api.v1.security import FernetKeyError, get_fernet_key

cipher = Fernet(get_fernet_key())
```

`get_fernet_key() -> bytes` reads `config.SECURITY.FERNET_KEY` on each call and
validates it using Fernet. It raises `FernetKeyError` if the key is missing or
invalid, without including the secret in the error. It does not independently
read environment variables, load dotenv files, or generate a replacement key.
The current DVT configuration default therefore also applies to extensions.

Gateway and all Task Workers must use the same persisted installation key.
Changing that key requires migrating existing encrypted data. The returned key
is a secret; do not log it or expose it through API responses.

## Cooperative cancellation

Nodes receive a read-only `self.cancellation` token when created by
`PipelineProcessor`. Existing constructors and inputs are unchanged; standalone
nodes receive an inactive token. The additive public symbols are
`CancellationToken` and `NodeExecutionCancelled` in
`dvt_extension_api.v1.execution`.

Call `self.cancellation.raise_if_requested()` between units of work, or use
`is_requested()` with an API accepting a cancellation predicate. For deferred
work, capture the token itself in the graph:

```python
token = self.cancellation

def read_page():
    token.raise_if_requested()
    # Perform one bounded request, then check again before the next request.
```

The bound token is process-local: local threaded Dask work can observe STOP,
including when a downstream node computes a source graph. Do not serialize it
to distributed/process schedulers. Blocking I/O needs its own timeouts; polling
does not interrupt an in-flight system call. Let `NodeExecutionCancelled`
propagate. The processor treats it as cancellation only when the task STOP
signal is set, without node-error callbacks or error-signal branches. Other
exceptions remain errors. Task execution still owns terminal-reason precedence.

## 1C OData and Extractor Web connections

Only the canonical package `1c-connector-for-dvt-denvic` can activate these built-in
catalog types. Declare the supported types in the extension's existing backend table.

```toml
[tool.dvt_extension.backend]
connection_types = ["one_c_odata", "one_c_web"]
```

Each type is inactive unless explicitly listed. Activation also requires successful loading,
an enabled installation and ready dependencies. Disabling the extension preserves
stored records. DVT owns the schemas, permission checks, encryption and catalog routes.

Set the publication URL in the connection catalog. Gateway and Task Workers need
network access to it. DVT accepts the root or the full service path ending in
`/odata/standard.odata` for OData or `/hs/extractor-projects/v1` for Web.
Prefer HTTPS with a trusted certificate. HTTP sends credentials without transport encryption.
Catalog checks use Basic authentication and disable redirects. The OData check requests
`$metadata` with a 64 MiB limit and a 120 second timeout. The Web check posts to
`service/readiness` with a 1 MiB limit and a 30 second timeout. It does not start an export.
Changing the publication or login requires both credentials.

A reader that supports several routes can define the class method
`runtime_inputs_for_connections(inputs, types)`. DVT passes a mapping of linked input names
to connection type strings before it evaluates expressions and computes cache fingerprints.
Return the inputs for the selected route. Validate the actual connection again in the reader.

Use `OneCConnectionRecord` from `dvt_extension_api.v1.node` as the input annotation
for a single edge from `GetExistOneCConnection.connection`. Never serialize or log
the record or its secrets. Only `OneCMetadata` from `dvt_extension_api.v1.metadata`
is intended for the editor. Resolve again on the server for Gateway requests.

```python
from dvt_extension_api.v1.gateway import CurrentUserDep, resolve_one_c_connection

async def load_catalog(connection_id: str, connection_revision: str, user: CurrentUserDep):
    connection = await resolve_one_c_connection(
        connection_id, user=user, connection_revision=connection_revision
    )
    # Use connection.properties["url"] and connection.secrets only on the server.
    return {"name": connection.name}
```

During a local threaded Dask read, call `connection.ensure_current()` before each HTTP
request. The method checks the authorized revision and the active provider without
fetching another password. An edit or deletion raises `OneCRevisionError` (a subclass
of `ValueError` from `dvt_extension_api.v1.gateway`). The caller must stop the read.

The resolver rejects a stale revision, a missing or inaccessible record, an unavailable
extension or invalid connection settings. A record with the wrong kind or type raises
`TypeError`. Map failures to safe extension responses. Never take the actor, publication
address or credentials from the graph or the editor request.

## Resolving a saved SQL connection

Store the catalog ID in an `IO.DB_CONNECTION_ID` input. Resolve it on the server at the
point of use with exactly one authenticated identity.

```python
from dvt_extension_api.v1.db_read import resolve_sql_connection

# In a Gateway handler, user comes from CurrentUserDep.
connection = await resolve_sql_connection(connection_id, user=user)

# In a Task Worker node, use the actual execution identity, including scheduled runs.
connection = await resolve_sql_connection(self.connection_id, user_id=self.user_id)
```

The resolver checks catalog permissions and validates the SQL settings. It raises
`ValueError` on missing, inaccessible, non-SQL or damaged records. It does not open the
target database or verify SELECT privileges. The returned `SqlConnectionRecord` contains
credentials. Never serialize it, log it or store it in the graph. Use only the server's
authenticated actor or execution user ID. Never accept either from editor input.

## SQL reads using DB Read V3

Use `dvt_extension_api.v1.db_read.read_query_dataframe` with an SQLAlchemy engine
for a data source the user is authorized to read. The caller supplies one trusted
SELECT and an output column for partitioning. The function uses DVT's query planner,
partition limits and dialect concurrency policy. Pass `partition_grouping={"mode": "hash"}`
when source ordering differs from pandas ordering. The planner runs during the call.
The returned Dask DataFrame fetches partitions when evaluated. Handle planning
failures with `ReadV3Error`. Keep credentials and user data out of diagnostic messages.

## Scope

This packaging is intentionally development-focused. A later SDK extraction can
remove the remaining `src`/`core` runtime dependency and publish the distribution as
a fully standalone package without changing the `dvt_extension_api.v1` import path.
