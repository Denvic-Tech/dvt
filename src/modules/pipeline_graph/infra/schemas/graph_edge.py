from pydantic import BaseModel, Field


class GraphEdgeUISchema(BaseModel):
    id: str
    type: str
    subgraphId: str | None = None
    source: str
    sourceHandle: str = Field(
        None, description="Handle ID on the source edge for this edge"
    )
    target: str
    targetHandle: str = Field(
        None, description="Handle ID on the target edge for this edge"
    )


class GraphEdgeUpdateUISchema(BaseModel):
    """Schema for updating a graph edge in the UI."""

    id: str | None = None
    type: str | None = None
    subgraphId: str | None = None
    source: str | None = None
    sourceHandle: str | None = Field(
        None, description="Handle ID on the source edge for this edge"
    )
    target: str | None = None
    targetHandle: str | None = Field(
        None, description="Handle ID on the target edge for this edge"
    )
