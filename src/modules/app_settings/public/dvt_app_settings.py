from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src import enums
from src.modules.ai_mcp_access.domain.schema_only import MCPAccessMode

from ..domain import SettingsModel, SettingsRegistry, TypedAppSettings, setting


class OOMGuardConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    mode: enums.OOMGuardMode = Field(default=enums.OOMGuardMode.DISABLED)
    host_threshold_percent: float | None = Field(default=None)
    worker_threshold_type: enums.OOMWorkerThresholdType | None = Field(default=None)
    worker_threshold_percent: float | None = Field(default=None)
    worker_threshold_mb: int | None = Field(default=None)

    @model_validator(mode="after")
    def validate_mode_settings(self) -> "OOMGuardConfig":
        if self.mode == enums.OOMGuardMode.DISABLED:
            return self
        if self.mode == enums.OOMGuardMode.HOST_PRESSURE:
            if self.host_threshold_percent is None:
                raise ValueError("host_threshold_percent is required for HOST_PRESSURE mode")
            if not 0 < self.host_threshold_percent <= 100:
                raise ValueError("host_threshold_percent must be within (0, 100]")
            return self
        if self.mode == enums.OOMGuardMode.WORKER_THRESHOLD:
            if self.worker_threshold_type is None:
                raise ValueError("worker_threshold_type is required for WORKER_THRESHOLD mode")
            if self.worker_threshold_type == enums.OOMWorkerThresholdType.PERCENT:
                if self.worker_threshold_percent is None:
                    raise ValueError(
                        "worker_threshold_percent is required for PERCENT threshold type"
                    )
                if not 0 < self.worker_threshold_percent <= 100:
                    raise ValueError("worker_threshold_percent must be within (0, 100]")
                if self.worker_threshold_mb is not None:
                    raise ValueError(
                        "worker_threshold_mb must not be set for PERCENT threshold type"
                    )
                return self
            if self.worker_threshold_type == enums.OOMWorkerThresholdType.ABSOLUTE_MB:
                if self.worker_threshold_mb is None:
                    raise ValueError(
                        "worker_threshold_mb is required for ABSOLUTE_MB threshold type"
                    )
                if self.worker_threshold_mb <= 0:
                    raise ValueError("worker_threshold_mb must be greater than zero")
                if self.worker_threshold_percent is not None:
                    raise ValueError(
                        "worker_threshold_percent must not be set for ABSOLUTE_MB threshold type"
                    )
                return self
        raise ValueError(f"Unsupported OOM guard mode: {self.mode}")


class DateTimePrecision(StrEnum):
    NANOSECONDS = "Nanoseconds"
    MICROSECONDS = "Microseconds"
    SECONDS = "Seconds"


class DccSettings(SettingsModel):
    connector_id: str | None = setting(
        section="integrations",
        default=None,
        description="Connector ID",
        setup_label="Connector ID",
        runtime_editable=False,
    )
    url: str | None = setting(
        section="integrations",
        default=None,
        description="DCC URL",
        setup_label="DCC URL",
    )
    username: str | None = setting(
        section="integrations",
        default=None,
        description="DCC User for auth",
        setup_label="DCC User",
    )
    password: str | None = setting(
        section="integrations",
        default=None,
        description="DCC Password for auth",
        secret=True,
        setup_label="DCC Password",
        setup_type="password",
    )


class RuntimeSettings(SettingsModel):
    time_zone: str = setting(
        section="general",
        default="UTC",
        setup_label="DVT time zone",
        description="IANA zone for inherited displays and newly suggested schedules.",
        superadmin_only=True,
    )
    zoned_schedules_enabled: bool = setting(
        section="execution",
        default=False,
        setup_label="Enable writing local schedules",
        description="Allow new local rules and conversions. Existing rules keep running.",
        superadmin_only=True,
    )
    max_task_duration_sec: int | None = setting(
        section="execution", unit="s", keywords=("timeout",),
        default=None,
        ge=1,
        le=2_147_483_647,
        description=(
            "Maximum task duration in seconds, excluding queue time. "
            "Leave empty for no limit. Changes apply to tasks starting after save."
        ),
        setup_label="Maximum task duration, seconds",
        superadmin_only=True,
    )
    datetime_precision: DateTimePrecision = setting(
        default_factory=lambda: DateTimePrecision.MICROSECONDS,
        description="DateTime precision in Dask",
    )
    oom_guard: OOMGuardConfig = setting(
        section="execution", keywords=("OOM", "RAM", "memory"),
        default_factory=OOMGuardConfig,
        description="OOM guard policy settings configurable from UI",
    )


class AIMCPSettings(SettingsModel):
    enabled: bool = setting(
        section="ai",
        default=False,
        description="Lets AI agents work with projects and data through MCP tokens",
        setup_label="MCP server for AI agents",
        superadmin_only=True,
    )
    access_mode: MCPAccessMode = setting(
        section="ai",
        default=MCPAccessMode.ANONYMIZED,
        description=(
            "strict: approved tools only. anonymized: all authorized tools with masked results. "
            "SQL, code and external writes run on real data. full: original results. "
            "Token restrictions still apply."
        ),
        setup_label="MCP access mode",
        superadmin_only=True,
    )
    skills_fetch_enabled: bool = setting(
        section="ai",
        default=True,
        description=(
            "Download agent skills; has effect only while MCP is enabled "
            "and a download address is configured"
        ),
        setup_label="Download agent skills",
        superadmin_only=True,
    )
    skills_fetch_interval_sec: int = setting(
        unit="s",
        section="ai",
        default=43200,
        ge=3600,
        description="Interval between agent skill checks, in seconds",
        setup_label="Skill check interval, seconds",
        superadmin_only=True,
    )


class MasterFormsSettings(SettingsModel):
    max_rows_per_form: int = setting(
        default=50_000,
        ge=100,
        le=1_000_000,
        description="Maximum number of active rows allowed in a single Master Form",
        setup_label="Max rows per Master Form",
        superadmin_only=True,
    )
    max_excel_upload_mb: int = setting(
        unit="MiB",
        default=10,
        ge=1,
        le=100,
        description="Maximum .xlsx file size in MiB accepted for Master Form Excel import",
        setup_label="Max Master Form Excel upload size, MiB",
        superadmin_only=True,
    )


class DVTAppSettings(TypedAppSettings):
    dcc: DccSettings
    runtime: RuntimeSettings
    ai_mcp: AIMCPSettings
    master_forms: MasterFormsSettings


class DVTApplicationSettings(SettingsRegistry[DVTAppSettings]):
    settings_model = DVTAppSettings
