# Data Catalog and lineage

Read this when you answer who reads or writes a table, assess the impact of a source column change, trace column lineage, or write table or column descriptions.

The tool descriptions explain arguments and response fields (field statuses, `op`, provenance values, `targets`). This document owns which tool answers which question, and the limits of the answers.

## What the catalog covers

The catalog records the database tables that saved graphs read or write; it is not a live query. It is updated on graph save, project copy or import, project variable change, after runs, and lazily on read. Its answers cover only:

- nodes of type `ReadTableFromDBV3`, `ReadQueryFromDBV3`, `ExecuteSQL`, `ReadVariablesFromDB`, `CreateTable` and the writers `WriteDataFrameToDB` through `WriteDataFrameToDBV4`, whose connection comes by edge from `GetExistDBConnection` with a constant `connection_id`;
- table names and SQL given as constants or as expressions over stored project variables; a value that depends on an edge (a linked input or `input_variables`) is not resolved;
- projects and connections inside the token's scope.

Files and Kafka topics are not recorded. `ReadQueryFromDBV3` and `ExecuteSQL` count as readers of the tables their SQL names, even when the SQL writes. So "no usage found" means "no covered node in a saved graph within your scope"; say so in the answer.

## Questions and procedures

| Question | Procedure |
|---|---|
| Who reads or writes table T? | `search_datasets` with the table name as `query`, then `get_dataset_usage` with `direction` as needed. For each `ExecuteSQL` in the answer, read its SQL with `get_project_graph` to see whether it writes; `ReadQueryFromDBV3` accepts only one `SELECT`, `WITH` or set-operation statement, so it does not. Add the coverage limits above to the answer. |
| What is T's current schema? | `get_database_table` reads the source. `get_dataset` shows the catalog's snapshot and its drift statuses. |
| What breaks if column C of T changes or is dropped? | `get_dataset` for C's `field_id`, then `get_field_dependents`. For a project that needs detail, `explain_field` with `direction` `downstream` from its reading node. For each writer into T (`get_dataset_usage` with `direction` `write`), check whether its DataFrame carries C (`get_node_fields` on its `df` input) and what its `on_extra_df_columns` does; the writer documentation gives the effect. |
| Where does column X of node N come from? | `explain_field` upstream; each entry in `gaps` is a place where lineage stops. |
| Which columns leave node N? | `get_node_fields` on its port. |
| I am about to reconfigure a reader or writer | `get_dataset_usage` for its table first. |

## Writing descriptions

| Level | Tool | Use for |
|---|---|---|
| Global: the dataset field | `set_dataset_description` | Columns read unchanged from the table. Every project that reads the table sees the text, so write only what is true of the table itself. |
| Local: a node's column | `set_node_column_description` | Computed, aggregated or merged columns (provenance `derived` or `none`), and meaning specific to one project. |

To document a project:

1. Call `get_project_columns` and work through `rows`.
2. Skip rows whose inherited description is correct; for the others pick one of the row's `targets`: `global` only when the text is true of the source table, otherwise `project`.
3. For computed rows (`depends_on` is not empty), state the rule in business terms, for example "net revenue = revenue minus returns".
4. When the target table's column comments should change too, describe the columns on the writer's `df` input.
5. Call `get_project_columns` again and check that the rows changed as intended.

Do not copy a database column comment into a description: it already shows with provenance `source`.

## Freshness and drift

| `freshness` | Meaning | Action |
|---|---|---|
| `fresh` | synced within the time limit | none |
| `stale` | older than the time limit | `refresh_dataset` when the answer needs the current schema |
| `unverified` | never read | `get_dataset` or `refresh_dataset` |
| `unreachable` | the source did not answer | check the connection, try again later |
| `not_found` | the source answered, but the database or table is not there: a node points to a stale location | find the nodes with `get_dataset_usage` and correct their `database_name` or `table_name` (build-graph.md) |

A field pair `missing` and `new` may be one renamed column. Call `confirm_field_rename` only when the user or the source change confirms the rename; it keeps the old field's description.

## Lineage gaps

- A port of a code node, a pivot or a source without a static schema takes its columns from the last run (`partially_resolved`). If the node never ran, the port stays `unresolved`: run the project once, then read again.
- A reader port marked `lineage_schema_not_synced` needs its source fields synchronized: `get_dataset` or `refresh_dataset` on that dataset.
- A table named in SQL but missing from the catalog makes `deps_unknown` true on the derived columns.
