from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.enums import RetryBackoff
from src.modules.project.domain import ProjectScheduleRunStatus
from src.modules.task_execution.domain.types import TaskExecutionStatus
from src.modules.task_execution.infra.http_termination_detail import (
    TaskTerminationDetailSchema,
)
from src.pipeline.execution_mode import PipelineExecutionMode
from src.schemas.http.event_time import EventRead, EventTime


def validate_retry_policy(
    *,
    retry_backoff: RetryBackoff,
    retry_delay_seconds: int,
    retry_max_delay_seconds: int,
) -> None:
    if retry_backoff == RetryBackoff.EXPONENTIAL and retry_max_delay_seconds < retry_delay_seconds:
        raise ValueError(
            "retry_max_delay_seconds must be greater than or equal to "
            "retry_delay_seconds for exponential backoff"
        )


class ProjectScheduleRequest(BaseModel):
    project_id: str = Field(..., description="ID проекта")
    mode: PipelineExecutionMode = Field(PipelineExecutionMode.FULL, description="Режим выполнения задачи")
    force_exec: bool = Field(False, description="Принудительное выполнение")
    cron: str = Field(..., description="Five fields, UTC on legacy routes. Monday is 0.")
    max_retries: int = Field(0, ge=0, le=10, description="Количество повторов после ошибки")
    retry_delay_seconds: int = Field(
        60,
        ge=1,
        le=86400,
        description="Базовая задержка между попытками в секундах",
    )
    retry_backoff: RetryBackoff = Field(
        RetryBackoff.FIXED,
        description="Стратегия увеличения задержки между попытками",
    )
    retry_max_delay_seconds: int = Field(
        3600,
        ge=1,
        le=86400,
        description="Максимальная задержка exponential backoff",
    )

    @model_validator(mode="after")
    def validate_retry_settings(self):
        validate_retry_policy(
            retry_backoff=self.retry_backoff,
            retry_delay_seconds=self.retry_delay_seconds,
            retry_max_delay_seconds=self.retry_max_delay_seconds,
        )
        return self


class ProjectScheduleServiceRequest(ProjectScheduleRequest):
    scheduled_by_user_id: str = Field(..., description="ID пользователя, сохранившего расписание")
    disabled: bool = Field(
        False,
        description="Создать расписание выключенным, без регистрации задания в планировщике",
    )


class ProjectSchedulePatchRequest(BaseModel):
    cron: str | None = Field(None, description="New five-field cron in UTC on legacy routes")
    scheduled_by_user_id: str | None = Field(
        None,
        description="ID пользователя, который последним сохранил расписание",
    )
    mode: PipelineExecutionMode | None = Field(None, description="Новый режим выполнения задачи")
    force_exec: bool | None = Field(
        None, description="Новое значение принудительного выполнения"
    )
    disabled: bool | None = Field(None, description="Новое состояние расписания")
    max_retries: int | None = Field(None, ge=0, le=10, description="Новое количество повторов")
    retry_delay_seconds: int | None = Field(
        None,
        ge=1,
        le=86400,
        description="Новая базовая задержка между попытками",
    )
    retry_backoff: RetryBackoff | None = Field(None, description="Новая retry-стратегия")
    retry_max_delay_seconds: int | None = Field(
        None,
        ge=1,
        le=86400,
        description="Новая максимальная задержка exponential backoff",
    )


class ScheduleOccurrence(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    rule_revision: int
    cron: str
    time_zone: str
    local_slot: str
    offset_seconds: int | None
    planned_at: datetime | None
    observed_at: datetime
    disposition: str
    run_id: str | None
    skipped_until: datetime | None = None


class ProjectScheduleRunChainResponse(EventRead):
    clock_hold_reason: str | None = None
    occurrence: ScheduleOccurrence | None = None
    run_id: str = Field(..., description="ID цепочки запуска")
    state: ProjectScheduleRunStatus = Field(..., description="Состояние цепочки запуска")
    attempt_number: int = Field(..., ge=0, description="Номер текущей или последней попытки")
    max_attempts: int = Field(..., ge=1, description="Первичный запуск плюс допустимые повторы")
    current_task_id: str | None = Field(None, description="ID текущей или последней Task")
    next_retry_at: EventTime | None = Field(None, description="Время следующего повтора")
    last_error: str | None = Field(None, description="Последняя ошибка цепочки")
    started_at: EventTime = Field(..., description="Время создания цепочки")
    finished_at: EventTime | None = Field(None, description="Время завершения цепочки")


class ProjectScheduleRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    task_id: str = Field(..., description="ID запуска проекта")
    status: TaskExecutionStatus = Field(..., description="Статус запуска проекта")
    queued_at: datetime = Field(..., description="Время постановки запуска в очередь")
    started_at: datetime | None = Field(None, description="Время начала запуска проекта")
    finished_at: datetime | None = Field(None, description="Время завершения запуска проекта")
    message: str | None = Field(None, description="Краткое сообщение о результате запуска")
    termination_reason: str | None = Field(
        None, description="Причина аварийного завершения запуска"
    )
    termination_detail: TaskTerminationDetailSchema | None = Field(
        None, description="How the run was terminated, when recorded"
    )
    memory_peak_bytes: int | None = Field(
        None, description="Peak working memory of the whole worker container during the run"
    )
    schedule_run_id: str | None = Field(None, description="ID цепочки scheduler-запуска")
    attempt_number: int | None = Field(None, description="Номер попытки в цепочке")
    is_retry: bool = Field(False, description="Является ли запуск повторной попыткой")


class ProjectScheduleResponse(ProjectScheduleRequest):
    """Схема данных для возврата данных о расписаниях проектов."""

    time_zone: str = "UTC"
    row_version: int = 1
    rule_revision: int = 1
    registration_state: str = "unknown"
    suspension_reason: str | None = None
    latest_occurrence: ScheduleOccurrence | None = None
    project_name: str | None = Field(None, description="Название проекта")
    disabled: bool = Field(False, description="Отключено ли расписание")
    scheduled_by_user_id: str | None = Field(
        None,
        description="ID пользователя, который последним сохранил расписание",
    )
    task_id: str | None = Field(None, description="ID задачи в планировщике")
    next_run_time: datetime | None = Field(None, description="Время следующего запуска")
    last_run_time: datetime | None = Field(None, description="Время последнего запуска проекта")
    last_run_status: TaskExecutionStatus | None = Field(
        None, description="Статус последнего запуска проекта"
    )
    last_run_task_id: str | None = Field(None, description="ID последнего запуска проекта")
    last_run_message: str | None = Field(
        None, description="Сообщение последнего запуска проекта"
    )
    last_run_termination_reason: str | None = Field(
        None,
        description="Причина аварийного завершения последнего запуска проекта",
    )
    last_run_termination_detail: TaskTerminationDetailSchema | None = Field(
        None, description="How the last run of the project was terminated, when recorded"
    )
    last_run_memory_peak_bytes: int | None = Field(
        None,
        description="Peak working memory of the whole worker container during the last run",
    )
    recent_runs: list[ProjectScheduleRunResponse] = Field(
        default_factory=list,
        description="История последних scheduler-запусков проекта",
    )
    latest_run_chain: ProjectScheduleRunChainResponse | None = Field(
        None,
        description="Состояние последней цепочки запуска расписания",
    )


class ScheduleCapabilities(BaseModel):
    zoned_schedules_enabled: bool
    calculation_version: str
    instance_time_zone: str
    instance_time_zone_revision: int


class SchedulePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    project_id: str = Field(min_length=1)
    cron: str = Field(min_length=1, max_length=4096)
    time_zone: str = Field(min_length=1, max_length=128)
    instance_revision: str | None = None


class ScheduleForecastItem(BaseModel):
    planned_at: datetime
    local_time: str
    offset_seconds: int
    ambiguous: bool


class SchedulePreviewResponse(SchedulePreviewRequest):
    next_runs: list[ScheduleForecastItem]
    skipped_slots: list[str]
    repeated_slots: list[str]
    seasonal_example: ScheduleForecastItem | None = None
    calculation_version: str
    preview_token: str
    gap_policy: str = "skip"
    fold_policy: str = "first"


class ProjectScheduleV2Request(ProjectScheduleRequest):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    cron: str = Field(min_length=1, max_length=4096)
    time_zone: str = Field(min_length=1, max_length=128)
    instance_revision: str | None = None
    preview_token: str = Field(min_length=1, max_length=128)
    expected_row_version: int | None = Field(None, ge=1)
    disabled: bool = False


class ProjectScheduleV2ServiceRequest(ProjectScheduleV2Request):
    scheduled_by_user_id: str


class ProjectScheduleV2Patch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_row_version: int = Field(ge=1)
    cron: str | None = Field(None, min_length=1, max_length=4096)
    time_zone: str | None = Field(None, min_length=1, max_length=128)
    preview_token: str | None = Field(None, min_length=1, max_length=128)
    instance_revision: str | None = None
    mode: PipelineExecutionMode | None = None
    force_exec: bool | None = None
    disabled: bool | None = None
    max_retries: int | None = Field(None, ge=0, le=10)
    retry_delay_seconds: int | None = Field(None, ge=1, le=86400)
    retry_backoff: RetryBackoff | None = None
    retry_max_delay_seconds: int | None = Field(None, ge=1, le=86400)

    @model_validator(mode="after")
    def validate_patch(self):
        changed = self.model_fields_set - {
            "expected_row_version", "preview_token", "instance_revision", "scheduled_by_user_id"
        }
        if not changed or any(getattr(self, key) is None for key in changed):
            raise ValueError("Supply at least one schedule field and omit unchanged fields")
        return self


class ProjectScheduleV2ServicePatch(ProjectScheduleV2Patch):
    scheduled_by_user_id: str | None = None


class ScheduleSuspensionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_row_version: int = Field(ge=1)
    # A null reason explicitly resumes this rule. No other operation clears a manual hold.
    reason: str | None = Field(min_length=1, max_length=256)


class ScheduleSuspensionServiceRequest(ScheduleSuspensionRequest):
    scheduled_by_user_id: str
