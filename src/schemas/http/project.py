from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.models.mixins.timestamped import _utcnow
from src.modules.project.domain import ShuffleMethod
from src.modules.task_execution.domain.types import TaskExecutionStatus
from src.modules.task_execution.infra.http_termination_detail import (
    TaskTerminationDetailSchema,
)
from src.schemas.http.event_time import EventRead, EventTime
from src.schemas.http.project_variable import ProjectVariableBase


class ProjectLastRunSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    task_id: str = Field(..., description="ID запуска проекта")
    status: TaskExecutionStatus = Field(..., description="Статус запуска проекта")
    queued_at: datetime = Field(..., description="Время постановки запуска в очередь")
    started_at: datetime | None = Field(None, description="Время начала запуска проекта")
    finished_at: datetime | None = Field(None, description="Время завершения запуска проекта")
    message: str | None = Field(None, description="Краткое сообщение о результате запуска")
    termination_reason: str | None = Field(None, description="Причина аварийного завершения запуска")
    termination_detail: TaskTerminationDetailSchema | None = Field(
        None, description="How the run was terminated, when recorded"
    )
    memory_peak_bytes: int | None = Field(
        None, description="Peak working memory of the whole worker container during the run"
    )


class ProjectCreateSchema(BaseModel):
    """Схема для создания проекта в БД"""

    folder_id: str | None = Field(default=None, description="ID папки проекта")
    variables: dict[str, ProjectVariableBase] | None = Field(
        default=None,
        description="Typed-переменные проекта",
    )
    name: str = Field(description="Name of the project")
    store_enabled: bool | None = Field(
        default=False, description='Включен ли кеш данных для этого проекта'
    )
    dirty_node_ids: list[str] = Field(
        default_factory=list,
        description="Ноды, измененные после последнего успешного полного запуска",
    )
    graph_revision: int = Field(
        default=0, ge=0, description="Ревизия вычислительной части графа"
    )
    ttl_time: int | None = Field(
        default=0, ge=0, description='Время жизни кеша данных в секундах'
    )
    workers_count: int | None = Field(
        default=0, ge=0, description='Количество потоков для подключений'
    )
    shuffle_method: ShuffleMethod | None = Field(
        default=None,
        description=(
            "Метод shuffle Dask для запусков проекта: disk или tasks; "
            "пусто — значение установки по умолчанию (обычно disk)"
        ),
    )


class ProjectReadSchema(EventRead):
    """Схема для чтения проекта с БД"""

    id: str = Field()
    folder_id: str | None = Field(default=None, description="ID папки проекта")
    user_email: str | None = Field(default=None, description="Email владельца проекта")
    variables: dict[str, ProjectVariableBase] | None = Field(
        default=None,
        description="Typed-переменные проекта",
    )
    last_runs: list[ProjectLastRunSchema] = Field(
        default_factory=list,
        description="Последние scheduler-запуски проекта",
    )
    is_favorite: bool = Field(
        default=False,
        description="Добавлен ли проект в избранное текущим пользователем",
    )
    created_at: EventTime = Field(
        default_factory=_utcnow, description="Timestamp when the record was created"
    )
    updated_at: EventTime = Field(
        default_factory=_utcnow, description="Timestamp when the record was last updated"
    )
    name: str = Field(description="Name of the project")
    organization_id: str = Field(description="ID организации, которой принадлежит проект")
    is_deleted: bool = Field(default=False, description="Flag indicating if the project is deleted")
    store_enabled: bool | None = Field(
        default=False, description='Включен ли кеш данных для этого проекта'
    )
    dirty_node_ids: list[str] = Field(
        default_factory=list,
        description="Ноды, измененные после последнего успешного полного запуска",
    )
    graph_revision: int = Field(
        default=0, ge=0, description="Ревизия вычислительной части графа"
    )
    ttl_time: int | None = Field(
        default=0, ge=0, description='Время жизни кеша данных в секундах'
    )
    workers_count: int | None = Field(
        default=0, ge=0, description='Количество потоков для подключений'
    )
    shuffle_method: ShuffleMethod | None = Field(
        default=None,
        description=(
            "Метод shuffle Dask для запусков проекта: disk или tasks; "
            "пусто — значение установки по умолчанию (обычно disk)"
        ),
    )

    model_config = ConfigDict(from_attributes=True)


class ProjectUpdateSchema(BaseModel):
    """Схема для обновления проекта в БД"""

    folder_id: str | None = Field(default=None, description="ID папки проекта")
    variables: dict[str, ProjectVariableBase] | None = Field(
        default=None,
        description="Typed-переменные проекта",
    )
    name: str | None = Field(default=None, description="Name of the project")
    store_enabled: bool | None = Field(
        default=None, description='Включен ли кеш данных для этого проекта'
    )
    # An omitted value becomes an empty list, not None.
    dirty_node_ids: list[str] | None = Field(
        default_factory=list,
        description="Ноды, измененные после последнего успешного полного запуска",
    )
    graph_revision: int | None = Field(
        default=None, ge=0, description="Ревизия вычислительной части графа"
    )
    ttl_time: int | None = Field(
        default=None, ge=0, description='Время жизни кеша данных в секундах'
    )
    workers_count: int | None = Field(
        default=None, ge=0, description='Количество потоков для подключений'
    )
    shuffle_method: ShuffleMethod | None = Field(
        default=None,
        description=(
            "Метод shuffle Dask для запусков проекта: disk или tasks; "
            "пусто — значение установки по умолчанию (обычно disk)"
        ),
    )


class ProjectsDeleteSchema(BaseModel):
    """Схема для удаления проектов в БД"""

    project_ids: list[str] = Field(..., description="Список ID проектов для удаления")


class ProjectFolderCreateSchema(BaseModel):
    name: str = Field(..., min_length=1, description="Название папки проектов")
    parent_id: str | None = Field(default=None, description="ID родительской папки")


class ProjectFolderUpdateSchema(BaseModel):
    name: str | None = Field(default=None, min_length=1, description="Новое название папки проектов")
    parent_id: str | None = Field(default=None, description="Новый ID родительской папки")


class ProjectFolderReadSchema(EventRead):
    model_config = ConfigDict(from_attributes=True)

    id: str = Field(..., description="ID папки проектов")
    name: str = Field(..., description="Название папки проектов")
    parent_id: str | None = Field(default=None, description="ID родительской папки")
    user_id: str = Field(..., description="ID владельца папки")
    user_email: str | None = Field(default=None, description="Email владельца папки")
    organization_id: str = Field(..., description="ID организации")
    is_deleted: bool = Field(False, description="Удалена ли папка")
    created_at: EventTime = Field(..., description="Дата создания")
    updated_at: EventTime = Field(..., description="Дата обновления")


class ProjectFolderItemSchema(BaseModel):
    type: Literal["folder", "project"] = Field(..., description="Тип элемента")
    folder: ProjectFolderReadSchema | None = Field(default=None, description="Данные папки")
    project: ProjectReadSchema | None = Field(default=None, description="Данные проекта")


class ProjectItemsPageSchema(BaseModel):
    items: list[ProjectFolderItemSchema] = Field(default_factory=list, description="Элементы папки")
    total: int = Field(..., ge=0, description="Общее количество элементов")
    limit: int = Field(..., ge=1, description="Размер страницы")
    offset: int = Field(..., ge=0, description="Смещение страницы")
    has_more: bool = Field(..., description="Есть ли следующая страница")
    folder_id: str | None = Field(default=None, description="ID текущей папки")


class ProjectSearchPageSchema(BaseModel):
    items: list[ProjectFolderItemSchema] = Field(default_factory=list, description="Найденные папки и проекты")
    total: int = Field(..., ge=0, description="Общее количество найденных элементов")
    limit: int = Field(..., ge=1, description="Размер страницы")
    offset: int = Field(..., ge=0, description="Смещение страницы")
    has_more: bool = Field(..., description="Есть ли следующая страница")
