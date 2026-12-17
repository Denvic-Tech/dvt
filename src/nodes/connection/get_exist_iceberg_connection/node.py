import sqlalchemy.ext.asyncio as asa
from db_connection import AccessDeniedError, ConnectionNotFoundError

from src.db import async_engine
from src.logger import logger
from src.modules.db_connection import build_connection_service
from src.modules.user import User, build_get_user_by_id_use_case
from src.modules.user.flow.exceptions import UserNotFoundError
from src.modules.user.infra.repositories import SQLAlchemyUserRepository
from src.node_dsl import (
    IO,
    IcebergConnectionOutputBaseNode,
    IcebergConnectionRecord,
    InputField,
    OutputField,
)

import config


class GetExistIcebergConnection(IcebergConnectionOutputBaseNode):
    TITLE = "Iceberg Connection"
    ICON_KEY = "iceberg-connection"
    EMOJI = "🧊"
    CATEGORY = "Connections"
    CACHABLE = False
    DESCRIPTION = "Load an accessible saved Apache Iceberg catalog connection."

    # --- Inputs ---
    connection_id: IO.ICEBERG_CONNECTION_ID = InputField(
        agent_description=(
            "Select an accessible connection with kind=lakehouse and type=iceberg using "
            "list_connections/get_connection. In MCP patches, set kind=connection_ref with its "
            "connection_id on this identifier input. Connect this node's connection output to "
            "Iceberg consumer object inputs by edges. Never infer or expose credentials."
        ),
    )

    # --- Outputs ---
    connection: IcebergConnectionRecord = OutputField()

    async def _get_user(self) -> User:
        async with asa.AsyncSession(async_engine) as session:
            use_case = build_get_user_by_id_use_case(session)
            return await use_case.execute(user_id=self.user_id)

    async def _get_connection_from_db(self) -> IcebergConnectionRecord:
        not_found = f"No Iceberg connection found with ID {self.connection_id} for user {self._user_id}"
        try:
            user = await self._get_user()
            if user is None:
                logger.error(not_found)
                raise ValueError(not_found)

            service = build_connection_service(
                engine=async_engine,
                fernet_key=config.SECURITY.FERNET_KEY,
                user_repository_factory=SQLAlchemyUserRepository,
            )
            record = await service.get(str(self.connection_id), actor=user)
        except (UserNotFoundError, AccessDeniedError, ConnectionNotFoundError):
            logger.error(not_found)
            raise ValueError(not_found) from None

        if str(getattr(record.type, "value", record.type)).lower() == "iceberg":
            return IcebergConnectionRecord(record)

        message = f"Connection with ID {self.connection_id} is not an Iceberg connection."
        logger.error(message)
        raise TypeError(message)

    async def process(self):
        self.connection = await self._get_connection_from_db()
