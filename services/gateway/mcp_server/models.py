from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewNodeReference(StrictModel):
    ref: str = Field(min_length=1, max_length=255, pattern=r"\S",
                     description="Temporary node reference scoped to this patch; never persisted.")


class ExistingNodeReference(StrictModel):
    id: str = Field(min_length=1, max_length=255)


NodeReference = NewNodeReference | ExistingNodeReference


class InputValue(StrictModel):
    kind: Literal["constant", "expression", "connection_ref"] = Field(
        description=(
            "Use connection_ref only for an input whose schema type is *_CONNECTION_ID. "
            "A consumer *_CONNECTION object input must be supplied by an edge from that node."
        )
    )
    value: Any | None = Field(
        default=None,
        description=(
            "Constant value, or the expression text when kind is expression. Reference a project "
            "variable as project_variables.<name> or project_variables['<name>']; it must exist "
            "in the project. project_variables.get(...) is rejected: get is read as a variable "
            "name."
        ),
    )
    expression_kind: Literal["single", "template"] = Field(
        default="single",
        description=(
            "For kind=expression: single is one Jinja expression without braces whose value keeps "
            "its type (a dict or list literal builds a structured input); template is text with "
            "{{ ... }} placeholders."
        ),
    )
    connection_id: str | None = Field(
        default=None,
        description=(
            "Scoped connection ID for a connection node's connection_id input; never place it "
            "directly in a reader, writer, SQL, or storage node's connection object input."
        ),
    )


class AddNode(StrictModel):
    ref: str = Field(
        min_length=1, max_length=255, pattern=r"\S",
        description=(
            "Unique temporary reference within this patch; the server assigns the ID. Refs "
            "address new nodes only in add_connections, never inside input values."
        ),
    )
    node_type: str = Field(min_length=1, description="Node type name from search_nodes.")
    display_name: str | None = Field(
        default=None, description="Meaningful display name; defaults to the node type."
    )
    comment: str | None = Field(
        default=None, max_length=20480,
        description=(
            "Node comment. Record consequential configuration decisions, supporting evidence "
            "and unresolved assumptions here."
        ),
    )
    subgraph_id: str | None = Field(
        default=None, description="Existing subgraph to place the node in."
    )
    inputs: dict[str, InputValue | None] = Field(
        default_factory=dict,
        description=(
            "Initial node inputs. Read get_node_definition for the schema, input "
            "agent_description guidance and node documentation before configuring them. "
            "Supply connection object inputs through add_connections from compatible outputs."
        ),
    )
    store_enabled: bool = False


class UpdateNode(StrictModel):
    id: str = Field(description="ID of the existing node to change.")
    node_type: str | None = None
    display_name: str | None = Field(
        default=None, description="New display name; null resets it to the node type."
    )
    comment: str | None = Field(
        default=None, max_length=20480, description="New comment; null clears it."
    )
    subgraph_id: str | None = Field(
        default=None,
        description=(
            "Move the node into this existing subgraph; null removes it from its subgraph."
        ),
    )
    inputs: dict[str, InputValue | None] | None = Field(
        default=None,
        description=(
            "Only inputs that must change. Omitted keys keep their current value; a null entry "
            "removes the persisted value and is not a shorthand for the node default. "
            "Follow input agent_description guidance and node documentation "
            "when reassessing affected settings. Never replace a connection edge by writing a "
            "connection ID into a consumer connection object input."
        ),
    )
    store_enabled: bool | None = None


class AddConnection(StrictModel):
    source: NodeReference
    source_output: str
    target: NodeReference
    target_input: str
    subgraph_id: str | None = None


class GraphPatch(StrictModel):
    add_nodes: list[AddNode] = Field(default_factory=list)
    update_nodes: list[UpdateNode] = Field(default_factory=list)
    delete_node_ids: list[str] = Field(
        default_factory=list, description="Existing node IDs to delete with their edges."
    )
    add_connections: list[AddConnection] = Field(default_factory=list)
    delete_connection_ids: list[str] = Field(
        default_factory=list, description="Existing edge IDs to delete."
    )


class SchedulePatch(StrictModel):
    """Only supplied settings change; null values and an empty patch are invalid."""

    cron: str | None = Field(default=None, min_length=1)
    time_zone: str | None = Field(default=None, min_length=1)
    expected_row_version: int | None = Field(default=None, ge=1)
    preview_token: str | None = Field(default=None, min_length=1)
    force_exec: bool | None = None
    max_retries: int | None = Field(default=None, ge=0, le=10)
    retry_delay_seconds: int | None = Field(default=None, ge=1, le=86400)
    retry_backoff: Literal["fixed", "exponential"] | None = None
    retry_max_delay_seconds: int | None = Field(default=None, ge=1, le=86400)

    @model_validator(mode="after")
    def validate_patch(self):
        if not self.model_fields_set or any(
            getattr(self, name) is None for name in self.model_fields_set
        ):
            raise ValueError("Provide non-null schedule settings to change.")
        return self


class ParentFilters(StrictModel):
    """Parent scope of a catalog listing; unknown keys are rejected instead of ignored."""

    database: str | None = Field(default=None, description="Database name.")
    # `schema` would shadow a BaseModel attribute, so the field uses an alias.
    schema_: str | None = Field(default=None, alias="schema", description="Schema name.")


class RuntimeVariable(StrictModel):
    """Typed value of a project variable for one run; overrides the stored value."""

    type: Literal["STRING", "BOOLEAN", "INT", "FLOAT", "DATETIME", "TIMEDELTA", "JSON"]
    value: Any
    is_list_type: bool = Field(default=False, description="True when value is a list.")


class DDLColumn(StrictModel):
    name: str = Field(min_length=1, max_length=255)
    dtype: Literal[
        "INT",
        "FLOAT",
        "STRING",
        "BOOLEAN",
        "DATETIME",
        "TIMEDELTA",
        "CATEGORY",
        "DICTIONARY",
        "OBJECT",
    ]
    nullable: bool = True


class TableCreateSpec(StrictModel):
    primary_key_cols: str | list[str] | None = None
    indexes: list[dict[str, Any]] | None = None
    foreign_keys: list[dict[str, Any]] | None = None
    clickhouse: dict[str, Any] | None = Field(
        default=None,
        description=(
            "ClickHouse engine options such as engine_name, order_by, partition_by, "
            "primary_key, and settings."
        ),
    )


ColumnDataType = Literal[
    "INT", "FLOAT", "STRING", "BOOLEAN", "DATETIME", "TIMEDELTA", "CATEGORY",
    "DICTIONARY", "OBJECT", "UNKNOWN", "BINARY", "LIST", "STRUCT",
]


class DataFrameColumn(StrictModel):
    name: str = Field(min_length=1)
    dtype: ColumnDataType
    nullable: bool | None = None
    comment: str | None = None
    dtype_metadata: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Advanced pandas/Arrow dtype details from node metadata, forwarded unchanged; "
            "normally omitted."
        ),
    )
    index: bool | None = None


class DatabaseColumn(DataFrameColumn):
    indexes: list[str] | None = None
    primary_key: bool | None = None


class DataFrameMetadata(StrictModel):
    type: Literal["DATAFRAME"] = "DATAFRAME"
    columns: list[DataFrameColumn]
    comment: str | None = None
    rows_num: int | None = Field(default=None, ge=0)
    size: int | None = Field(default=None, ge=0)


class WriteColumnMapping(StrictModel):
    source_name: str = Field(min_length=1, description="DataFrame column name.")
    target_name: str = Field(min_length=1, description="Target table column name.")
    dtype: str | None = None
    nullable: bool | None = None


class TableColumnAction(StrictModel):
    type: Literal[
        "add_column", "drop_column", "recreate_column",
        "set_column_nullable", "set_column_comment",
    ] = Field(description=(
        "recreate_column drops and adds the column, losing its values; it is not a "
        "data-preserving type conversion. Drop/recreate require explicitly agreed data loss."
    ))
    column_name: str = Field(min_length=1)
    column: DatabaseColumn | None = None
    comment: str | None = Field(
        default=None, description="For set_column_comment, supply explicitly; null removes it."
    )
    nullable: StrictBool | None = Field(default=None, description=(
        "Explicit boolean for set_column_nullable. Preview does not scan for NULLs; "
        "apply checks existing NULLs before any DDL. Pause concurrent ClickHouse writes "
        "before setting nullable=false."
    ))

    @model_validator(mode="after")
    def validate_action(self):
        if not self.column_name.strip():
            raise ValueError("column_name must not be blank.")
        if self.type in {"add_column", "recreate_column"} and (
            self.column is None or self.column.name.strip() != self.column_name.strip()
        ):
            raise ValueError("Provide column with a name matching column_name.")
        if self.type == "set_column_comment" and (
            "comment" not in self.model_fields_set or self.column is not None
        ):
            raise ValueError("Provide comment explicitly and omit column.")
        if self.type == "set_column_nullable":
            if self.nullable is None or {"column", "comment"} & self.model_fields_set:
                raise ValueError("Provide nullable explicitly and omit column/comment.")
        elif self.nullable is not None:
            raise ValueError("nullable is only allowed for set_column_nullable.")
        return self


class FieldRefInput(StrictModel):
    """Reference to one catalog field: exactly one of field_id or name."""

    field_id: str | None = Field(default=None, min_length=1)
    name: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _exactly_one(self) -> FieldRefInput:
        if (self.field_id is None) == (self.name is None):
            raise ValueError("Exactly one of field_id or name must be provided.")
        return self


class FieldDescriptionInput(FieldRefInput):
    """Description change for one field; description is required and null clears it."""

    description: str | None = Field(max_length=20480)


class ColumnDescriptionInput(StrictModel):
    """Description change for one node port column; null removes the description."""

    column: str = Field(min_length=1, max_length=512)
    description: str | None = Field(max_length=20480)
