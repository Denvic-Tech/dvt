from typing import Any, Literal

from pydantic import BaseModel, Field

from src.enums import ExtensionDepsStatus
from src.schemas.http.event_time import EventRead, EventTime


class ExtensionManifestNodeSchema(BaseModel):
    name: str
    display_name: str
    description: str = ""


class ExtensionManifestBackendSchema(BaseModel):
    nodes_dir: str | None = None
    gateway_entrypoint: str | None = None
    migrations_dir: str | None = None
    connection_types: list[str] = Field(default_factory=list)


class ExtensionManifestFrontendSchema(BaseModel):
    dist_dir: str = "frontend/dist"
    entry_file: str = "index.js"
    entrypoint: str | None = None


class ExtensionManifestSchema(BaseModel):
    name: str = ""
    version: str = ""
    package_name: str | None = None
    legacy_names: list[str] = Field(default_factory=list)
    dvt_version: str | None = None
    display_name: str | None = None
    description: str = ""
    repository_url: str | None = None
    homepage_url: str | None = None
    backend: ExtensionManifestBackendSchema = Field(default_factory=ExtensionManifestBackendSchema)
    frontend: ExtensionManifestFrontendSchema | None = None
    requirements: list[str] = Field(default_factory=list)
    state_schema: dict[str, Any] = Field(default_factory=dict)
    nodes: list[ExtensionManifestNodeSchema] = Field(default_factory=list)


class ExtensionCompatibilityDifferenceSchema(BaseModel):
    field: Literal["os", "architecture", "python", "implementation", "dvt_version"]
    current: str | None
    required: str


class ExtensionCatalogVersionSchema(BaseModel):
    version: str
    channel: Literal["stable", "rc"]
    download_url: str
    dvt_version: str | None = None
    incompatibility: Literal["target", "dvt_version"] | None = None
    operation: Literal["install", "upgrade", "downgrade", "reinstall"] | None = None
    incompatibility_details: list[ExtensionCompatibilityDifferenceSchema] = Field(default_factory=list)


class ExtensionReadSchema(EventRead):
    id: str | None = None
    name: str
    display_name: str
    description: str = ""
    repository_url: str | None = None
    is_enabled: bool
    is_installed: bool
    deps_status: ExtensionDepsStatus = ExtensionDepsStatus.NOT_INSTALLED
    current_version: str | None = None
    last_version: str | None = None
    install_path: str | None = None
    manifest_json: ExtensionManifestSchema = Field(default_factory=ExtensionManifestSchema)
    state_json: dict[str, Any] = Field(default_factory=dict)
    available_versions: list[str] = Field(default_factory=list)
    catalog_versions: list[ExtensionCatalogVersionSchema] = Field(default_factory=list)
    recommended_version: str | None = None
    error_message: str | None = None
    installed_at: EventTime | None = None
    created_at: EventTime | None = None
    updated_at: EventTime | None = None


class ExtensionStateReadSchema(BaseModel):
    extension_name: str
    state_key: str = "default"
    value: dict[str, Any] = Field(default_factory=dict)


class ExtensionStateUpdateSchema(BaseModel):
    value: dict[str, Any] = Field(default_factory=dict)


class ExtensionUninstallSchema(BaseModel):
    drop_extension_data: bool = False


class ExtensionCreateSchema(BaseModel):
    name: str
    display_name: str | None = None
    description: str | None = None
    repository_url: str | None = None


class ExtensionFrontendReadSchema(BaseModel):
    extension_name: str
    installed: bool
    bundle_url: str
    entry_file: str
    entrypoint: str | None = None


class ExtensionPackagePreviewSchema(BaseModel):
    package_id: str
    filename: str
    name: str
    display_name: str
    version: str
    current_version: str | None = None
    dvt_version: str | None = None
    operation: str
    compatible: bool
    offline_ready: bool
    has_wheelhouse: bool
    bundled_wheels_count: int = 0
    warnings: list[str] = Field(default_factory=list)
