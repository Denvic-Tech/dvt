from pydantic import BaseModel, Field

from src.node_dsl.core.input_values import NodeInputValues


class Position(BaseModel):
    x: float
    y: float


class GraphNodeData(BaseModel):
    name: str
    displayName: str
    storeEnabled: bool | None = Field(default=False)
    showSignalIo: bool | None = Field(default=False)
    showVariablesIo: bool | None = Field(default=False)
    comment: str | None = None
    inputValues: NodeInputValues = Field(default_factory=dict)


class GraphNodeUISchema(BaseModel):
    id: str
    type: str
    subgraphId: str | None = None
    position: Position
    selected: bool = False
    data: GraphNodeData


class GraphNodeDataUpdate(BaseModel):
    name: str | None = None
    displayName: str | None = None
    storeEnabled: bool | None = None
    showSignalIo: bool | None = None
    showVariablesIo: bool | None = None
    comment: str | None = None
    # An omitted value becomes an empty dict, not None.
    inputValues: NodeInputValues | None = Field(default_factory=dict)


class GraphNodeUIUpdateSchema(BaseModel):
    """Schema for updating a graph node in the database."""
    id: str
    data: GraphNodeDataUpdate | None = None
    type: str | None = None
    subgraphId: str | None = None
    position: Position | None = None
    selected: bool | None = None
