from pydantic import BaseModel

from ..schemas.graph_node import Position


class SubgraphData(BaseModel):
    name: str
    displayName: str
    color: str | None = None
    comment: str | None = None


class SubgraphUISchema(BaseModel):
    id: str
    type: str
    position: Position
    selected: bool = False
    expanded: bool = True
    data: SubgraphData


class SubgraphDataUpdate(BaseModel):
    name: str | None = None
    displayName: str | None = None
    color: str | None = None
    comment: str | None = None


class SubgraphUIUpdateSchema(BaseModel):
    """Schema for updating a subgraph in the database."""
    id: str
    data: SubgraphDataUpdate | None = None
    type: str | None = None
    position: Position | None = None
    selected: bool | None = None
    expanded: bool | None = None
