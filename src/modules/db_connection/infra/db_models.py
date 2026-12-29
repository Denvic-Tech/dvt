from datetime import datetime

from db_connection.infra import DefaultStoredConnection
from sqlmodel import Field

from src.models.mixins.timestamped import event_time_field


class DVTStoredConnectionRecord(DefaultStoredConnection, table=True):
    __tablename__ = "connections_v1"

    created_at_utc: datetime | None = event_time_field()
    updated_at_utc: datetime | None = event_time_field()
    deleted_at_utc: datetime | None = event_time_field()

    user_id: str = Field(
        foreign_key="users.id",
        nullable=False,
        description="ID пользователя, которому принадлежит соединение",
    )
    organization_id: str = Field(
        foreign_key="organizations.id",
        nullable=False,
        index=True,
        description="ID организации, которой принадлежит соединение",
    )
