from sqlalchemy.ext.asyncio import AsyncSession

from core.types import OneCMetadata

from src.db import async_engine
from src.modules.user import build_get_user_by_id_use_case
from src.modules.user.flow.exceptions import UserNotFoundError
from src.node_dsl import (
    IO,
    InputField,
    OneCConnectionOutputBaseNode,
    OneCConnectionRecord,
    OutputField,
)
from src.node_dsl.runtime.integrations.one_c import resolve_one_c_connection


class GetExistOneCConnection(OneCConnectionOutputBaseNode):
    TITLE = "1C Connection"
    ICON_KEY = "one-c-connection"
    EMOJI = "🔌"
    CATEGORY = "Connections"
    CACHABLE = False
    DESCRIPTION = "Load an accessible 1C OData or Extractor Web connection from the DVT catalog."

    connection_id: IO.ONE_C_CONNECTION_ID = InputField(
        allow_expressions=False,
        allow_variables=False,
        use_connection=False,
        use_widget=True,
        agent_description=(
            "Select a saved connection with kind=one_c and type one_c_odata or one_c_web. "
            "Supply only its catalog ID. Connect the output to a 1C input by an edge."
        ),
    )
    connection: OneCConnectionRecord = OutputField()

    async def _resolve(self) -> OneCConnectionRecord:
        try:
            async with AsyncSession(async_engine) as session:
                user = await build_get_user_by_id_use_case(session).execute(user_id=self.user_id)
        except UserNotFoundError:
            raise ValueError("1C connection not found or access denied.") from None
        return await resolve_one_c_connection(str(self.connection_id), user=user)

    async def process(self):
        self.connection = await self._resolve()

    async def infer_metadata(self):
        connection = await self._resolve()
        return {
            "connection": OneCMetadata(
                connection_id=connection.id,
                connection_revision=connection.connection_revision,
                connection_type=connection.type,
                name=connection.name,
            )
        }
