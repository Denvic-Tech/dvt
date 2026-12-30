"""Server-side SQL catalog access and lazy reads using DVT's DB Read V3 pipeline."""

import dask.dataframe as dd
from db_connection import AccessDeniedError, ConnectionNotFoundError, DBConnectionError
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.read_v3.dask import frame_from_executor
from core.db.read_v3.errors import ReadV3Error
from core.db.read_v3.resolver import resolve_executor, resolve_planner

from src.db import async_engine
from src.modules.db_connection import build_connection_service
from src.modules.db_connection.flow.actor import DVTActor
from src.modules.user.infra.db_models import UserRecord
from src.modules.user.infra.repositories import SQLAlchemyUserRepository
from src.node_dsl.connection_types import SqlConnectionRecord
from src.node_dsl.runtime.connections import validate_connection_record
from src.nodes.extract._shared.read_concurrency import resolve_read_concurrency

import config

__all__ = ["ReadV3Error", "read_query_dataframe", "resolve_sql_connection"]


async def resolve_sql_connection(
    connection_id: str,
    *,
    user: DVTActor | None = None,
    user_id: str | None = None,
) -> SqlConnectionRecord:
    """Resolve a saved SQL connection for a Gateway actor or the executing node's user.

    The returned record contains credentials. Keep it on the server and resolve
    it again for each execution. No query is sent to the target database.
    """
    if (user is None) == (user_id is None):
        raise ValueError("Provide exactly one of user or user_id.")
    if not isinstance(connection_id, str) or not connection_id.strip():
        raise ValueError("A SQL connection ID is required.")

    if user_id is not None:
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("A task user ID is required.")
        try:
            async with AsyncSession(async_engine) as session:
                user = await session.get(UserRecord, user_id)
        except SQLAlchemyError:
            raise ValueError("Could not load the task user.") from None
        if user is None or not user.is_active or not user.is_verified:
            raise ValueError("SQL connection not found or access denied.")
    elif not getattr(user, "id", None):
        raise ValueError("An authenticated Gateway user is required.")

    try:
        service = build_connection_service(
            engine=async_engine,
            fernet_key=config.SECURITY.FERNET_KEY,
            user_repository_factory=SQLAlchemyUserRepository,
        )
        record = await service.get(connection_id, actor=user)
    except (AccessDeniedError, ConnectionNotFoundError):
        raise ValueError("SQL connection not found or access denied.") from None
    except (DBConnectionError, SQLAlchemyError, TypeError, ValueError):
        raise ValueError("Could not load the SQL connection from the catalog.") from None

    if record.kind != "sql":
        raise ValueError("Select a SQL connection.")
    if record.read_issues:
        raise ValueError("Repair the SQL connection in the connection catalog.")
    try:
        validate_connection_record(record)
    except (DBConnectionError, TypeError, ValueError):
        raise ValueError("Repair the SQL connection in the connection catalog.") from None
    return SqlConnectionRecord(record)


def read_query_dataframe(
    engine: Engine,
    query: str,
    *,
    partition_col: str,
    partition_grouping: dict | None = None,
    npartitions: int | None = None,
) -> dd.DataFrame:
    """Plan a trusted SELECT on the caller's engine and return its lazy DataFrame."""
    settings = config.DASK_PARTITIONING
    plan = resolve_planner(mode="query").build_plan(
        engine=engine,
        query=query,
        partition_col=partition_col,
        partition_grouping=partition_grouping,
        npartitions=npartitions,
        min_rows_per_partition=settings.MIN_ROWS_PER_PART,
        target_partition_mem_mb=settings.TARGET_PARTITION_MEM_MB,
        partitioning_overhead_coef=settings.OVERHEAD_COEF,
        max_partitions=settings.MAX_PARTITIONS,
        key_skew_check=settings.READ_V3_KEY_SKEW_CHECK,
    )
    executor = resolve_executor(
        engine,
        max_concurrent_queries=resolve_read_concurrency(None, engine),
        pg_arrow_read=config.OTHER.DB_PG_ARROW_READ,
    )
    return frame_from_executor(executor, plan)
