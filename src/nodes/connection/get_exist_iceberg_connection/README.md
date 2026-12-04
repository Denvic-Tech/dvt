# Iceberg Connection

Node type: `GetExistIcebergConnection`.

## Purpose and selection

Loads an existing Apache Iceberg catalog connection available to the executing user and passes
it to Iceberg consumers such as Load Iceberg Table. Use it for tables registered in an Iceberg
REST or SQL catalog; use S3 Connection with Load Parquet for plain Parquet files without a catalog.

## Inputs and configuration

`connection_id` is the catalog identifier (`IO.ICEBERG_CONNECTION_ID`) of a saved connection with
`kind=lakehouse` and `type=iceberg`. The connection stores the catalog type, URI, warehouse and
optional S3 storage endpoint/region; tokens, OAuth2 credentials and S3 keys stay in its secrets.
Credentials belong in the connection catalog, never in graph variables.

## Outputs

`connection` contains an `IcebergConnectionRecord`. Loading the record does not contact the
catalog, list namespaces or read tables.

## Behavior and limitations

Access checks use the existing connection service. The node does not return catalog metadata:
namespaces and tables are not listed in node metadata. Consumers create the pyiceberg catalog
directly from the stored record, so `~/.pyiceberg.yaml` and `PYICEBERG_*` environment variables
do not change a stored connection.

## Examples

Prerequisite: an accessible Iceberg connection with catalog ID `lakehouse-main`.

```json
{"connection_id": "lakehouse-main"}
```

Connect the `connection` output to the `connection` input of Load Iceberg Table. The expected
output is the saved record, with no catalog requests.

In MCP, call list_connections/get_connection, then set this node's connection_id to
`{"kind":"connection_ref","connection_id":"lakehouse-main"}` in a graph patch. Object ports of
consumers accept only the edge from this node, not an ID string.

## Common errors

An inaccessible or missing ID fails lookup. A connection of another type fails with
"is not an Iceberg connection". Catalog availability and credentials are checked only when a
consumer opens the catalog; use the connection check in the connection catalog to verify them.
