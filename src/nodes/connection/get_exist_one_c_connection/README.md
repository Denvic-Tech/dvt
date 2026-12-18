# 1C Connection

Node type `GetExistOneCConnection`.

## Purpose and selection

Select a saved 1C OData or Extractor (Web) connection for one or more 1C readers.
Each reader defines its own selection. This node performs no query against 1C.

## Inputs and configuration

Choose the catalog ID in `connection_id` (`IO.ONE_C_CONNECTION_ID`). The saved record must
have kind `one_c` and type `one_c_odata` or `one_c_web`. Enter the publication URL, login
and password in the DVT catalog. Keep credentials out of graph parameters and variables.

## Outputs

The `connection` output carries a server-side `OneCConnectionRecord` on
`IO.ONE_C_CONNECTION`. Editor metadata contains only the ID, revision, type and name.

## Behavior and limitations

DVT checks the executing user's access in both modes. Resolving the connection bypasses
result caching. The enabled, ready connector must declare the selected type.
The administrator must trust the publication in Gateway and each Task Worker.

## Examples

Given an accessible connection with ID `erp-main`, select it with these parameters.

```json
{"connection_id": "erp-main"}
```

Connect `GetExistOneCConnection.connection` to an input of type `IO.ONE_C_CONNECTION`
in an installed reader. The reader receives the current saved connection.
The 1C reader selects its route from the connection type. The catalog check requests
OData metadata or calls `service/readiness` for Web. Neither check starts an export.

## Common errors

If lookup fails, check the ID and the executing user's permissions. Enable the compatible
extension if the type is unavailable. For an untrusted address, ask the administrator to
check `DVT_ONE_C_TRUSTED_PUBLICATIONS`. Re-enter both credentials when changing the URL or login.
