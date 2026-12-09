from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class AgentSkillActiveSchema(BaseModel):
    skill_id: str
    source: str = Field(
        description="Source of the copy agents are served: bundled, imported or fetched."
    )
    version: str


class AgentSkillHeldSchema(BaseModel):
    skill_id: str
    version: str
    dvt_version: str | None = Field(
        description="DVT versions the copy fits; null for the bundled copy, which always fits."
    )
    active: bool
    inactive_reason: Literal["incompatible", "not_newest"] | None = Field(
        description=(
            "Why agents are not served this copy: it does not fit the running DVT version, or "
            "another compatible copy has a higher version (on equal versions bundled wins)."
        )
    )


class AgentSkillBundleArchiveSchema(BaseModel):
    sha256: str
    file_name: str | None
    size_bytes: int
    received_at: datetime
    received_by_user_id: str | None


class AgentSkillSourceSchema(BaseModel):
    source: str
    archive: AgentSkillBundleArchiveSchema | None = Field(
        description="The stored bundle; null for the bundled copy and for an empty source."
    )
    error: str | None = Field(
        description="Why the stored bundle no longer validates; the source then holds no skills."
    )
    skills: list[AgentSkillHeldSchema]


class AgentSkillsFetchCheckSchema(BaseModel):
    checked_at: datetime
    outcome: Literal["updated", "unchanged", "not_published", "rejected", "failed", "skipped"]
    detail: str


class AgentSkillsFetchSchema(BaseModel):
    active: bool = Field(
        description=(
            "Whether this Gateway downloads the published bundle: the MCP facade is enabled, "
            "fetching is enabled and an address is configured."
        )
    )
    address: str | None = Field(
        description="The configured address for the running DVT version; null when none is set."
    )
    interval_sec: int
    last_check: AgentSkillsFetchCheckSchema | None = Field(
        description="The last check since this Gateway process started; null before the first."
    )


class AgentSkillsStatusSchema(BaseModel):
    dvt_version: str = Field(description="Version of the running DVT instance.")
    mcp_enabled: bool = Field(
        description="Whether the MCP facade is enabled; agents can read skills only when it is."
    )
    fetch: AgentSkillsFetchSchema
    active: list[AgentSkillActiveSchema]
    sources: list[AgentSkillSourceSchema]


class AgentSkillBundleRejectedSchema(BaseModel):
    """The Gateway error shape (`src.exception_registry`) with the reason in `exc_data`."""

    name: str
    code: str
    description: str
    category: str
    type: str
    exc_data: str = Field(description="Which member or skill breaks which rule.")
