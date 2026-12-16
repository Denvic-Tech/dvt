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

## 1C OData connections

Only the canonical package `1c-connector-for-dvt-denvic` can activate this built-in
catalog type. Declare it in the extension's existing backend table.

```toml
[tool.dvt_extension.backend]
connection_types = ["one_c_odata"]
```

An omitted list keeps the type inactive. Activation also requires successful loading,
an enabled installation and ready dependencies. Disabling the extension preserves
stored records. DVT owns the schemas, permission checks, encryption and catalog routes.

Configure the same comma-separated list of exact publication roots on Gateway and
every Task Worker, for example `DVT_ONE_C_TRUSTED_PUBLICATIONS=https://erp.example/erp`.
The list defaults to empty. DVT accepts the publication root or the full path ending
in `/odata/standard.odata`. Use HTTPS with a trusted certificate. Only use an explicit
HTTP entry for an isolated test publication. The catalog check requests `$metadata`
with Basic authentication, disables redirects and limits the response to 64 MiB and
120 seconds, including up to 20 seconds to connect. Changing the publication or
login requires both credentials.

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
extension and an untrusted publication. A record with the wrong kind or type raises
`TypeError`. Map failures to safe extension responses. Never take the actor, publication
address or credentials from the graph or the editor request.

## Scope

This packaging is intentionally development-focused. A later SDK extraction can
remove the remaining `src`/`core` runtime dependency and publish the distribution as
a fully standalone package without changing the `dvt_extension_api.v1` import path.
