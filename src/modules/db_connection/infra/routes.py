from db_connection.fastapi import DBConnectionExtension
from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.modules.extension_management.infra.runtime.connection_types import (
    refresh_pending_connection_types,
)
from src.modules.extension_management.infra.runtime.registry import pending_one_c_provider


class CatalogExtension(DBConnectionExtension):
    """Keep the upstream routes and mappings without logging raw union validation errors."""

    def __init__(self, *, session_factory: async_sessionmaker[AsyncSession], **kwargs):
        super().__init__(**kwargs)
        self._session_factory = session_factory

    def _build_route_class(self) -> type[APIRoute]:
        extension = self

        class CatalogRoute(APIRoute):
            def get_route_handler(self):
                handler = super().get_route_handler()

                async def handle(request: Request):
                    try:
                        if pending_one_c_provider() is not None:
                            async with extension._session_factory() as session:
                                await refresh_pending_connection_types(session)
                        return await handler(request)
                    except RequestValidationError as exc:
                        # FastAPI includes the submitted values for every failed union branch.
                        # They can contain the complete credentials even for unrelated fields.
                        if isinstance(exc.body, dict) and (
                            "secrets" in exc.body or exc.body.get("kind") == "one_c"
                        ):
                            raise HTTPException(
                                422, detail="Invalid connection settings."
                            ) from None
                        raise
                    except HTTPException:
                        raise
                    except Exception as exc:
                        raise extension._to_http_exception(
                            extension.runtime.error_mapper, exc
                        ) from exc

                return handle

        return CatalogRoute
