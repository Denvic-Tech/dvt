"""Lazy SQL reads for extensions using DVT's DB Read V3 pipeline."""

import dask.dataframe as dd
from sqlalchemy import Engine

from core.db.read_v3.dask import frame_from_executor
from core.db.read_v3.errors import ReadV3Error
from core.db.read_v3.resolver import resolve_executor, resolve_planner

from src.nodes.extract._shared.read_concurrency import resolve_read_concurrency

import config

__all__ = ["ReadV3Error", "read_query_dataframe"]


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
