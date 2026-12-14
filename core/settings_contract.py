"""Allowed installation changes shared by Gateway and Installation Manager."""

from __future__ import annotations

from datetime import datetime
from ipaddress import ip_address
from itertools import combinations
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

from core.operator_contract import WireModel
from core.public_origin import public_origin


class ProxyBinding(WireModel):
    address: str
    port: int = Field(ge=1, le=65535)

    @field_validator("address")
    @classmethod
    def canonical_address(cls, value: str) -> str:
        address = ip_address(value)
        if "%" in value or address.is_multicast or getattr(address, "ipv4_mapped", None):
            raise ValueError("Select a host IP address without a zone identifier")
        return address.compressed


class NetworkSettings(WireModel):
    bindings: list[ProxyBinding] = Field(min_length=1, max_length=128)
    public_urls: list[str] = Field(min_length=1, max_length=32)

    @field_validator("public_urls")
    @classmethod
    def browser_origins(cls, values: list[str]) -> list[str]:
        origins = [public_origin(value) for value in values]
        if any(len(value) > 512 for value in values) or len(set(origins)) != len(origins):
            raise ValueError("Use distinct public origins of at most 512 characters each")
        return origins

    @model_validator(mode="after")
    def unique_bindings(self) -> Self:
        for left, right in combinations(self.bindings, 2):
            a, b = ip_address(left.address), ip_address(right.address)
            if left.port == right.port and (
                a == b or (a.version == b.version and (a.is_unspecified or b.is_unspecified))
            ):
                raise ValueError(f"Overlapping proxy bindings on port {left.port}")
        return self


class WorkerSettings(WireModel):
    count: int = Field(ge=1)
    cpu_limit: float | None = Field(default=None, ge=0.01, allow_inf_nan=False)
    memory_mib: int | None = Field(default=None, ge=6)


class DeploymentConfig(WireModel):
    network: NetworkSettings
    workers: WorkerSettings


class SettingsChange(WireModel):
    revision: str = Field(min_length=1, max_length=128)
    network: NetworkSettings | None = None
    workers: WorkerSettings | None = None
    reconcile: bool = False

    @model_validator(mode="after")
    def one_section(self) -> Self:
        if (self.network is None) == (self.workers is None):
            raise ValueError("Change one settings section at a time")
        return self


class HostInterface(BaseModel):
    name: str
    address: str


class SettingsPreview(BaseModel):
    before: DeploymentConfig
    after: DeploymentConfig
    services: list[str]
    wait_for_tasks: bool
    warnings: list[str] = Field(default_factory=list)


class SettingsOperation(BaseModel):
    id: UUID
    group: Literal["workers", "network"]
    stage: Literal[
        "waiting",
        "applying",
        "confirming",
        "succeeded",
        "cancelled",
        "rolled_back",
        "failed",
        "recovery_required",
    ]
    actor: str
    created_at: datetime
    deadline: datetime | None = None
    detail: str | None = None
    before: DeploymentConfig
    after: DeploymentConfig


class DeploymentState(BaseModel):
    revision: str
    config: DeploymentConfig
    interfaces: list[HostInterface]
    manager_url: str | None = None
    active: SettingsOperation | None = None
    history: list[SettingsOperation] = Field(default_factory=list)
    blocked_reason: str | None = None
    observed: DeploymentConfig | None = None
