import asyncio
from typing import Literal

import dask.dataframe as dd
from pydantic import BaseModel, Field

from core.utils import is_internal_dvt_name

from src.logger import logger
from src.node_dsl import BaseNode, IcebergConnectionRecord, InputField
from src.node_dsl.runtime.integrations.iceberg import catalog as iceberg_catalog
from src.nodes.write._shared.catalog_descriptions import load_catalog_descriptions

from . import writer


class WriteDataFrameToIcebergSystemVariables(BaseModel):
    target_table: str = Field(description="Iceberg table the data was written to")
    rows_written: int = Field(description="Number of rows written to the table")
    snapshot_id: int | None = Field(description="Current table snapshot after the write")


class WriteDataFrameToIceberg(BaseNode):
    TITLE = "Write DataFrame To Iceberg"
    ICON_KEY = "write-iceberg-table"
    EMOJI = "🧊"
    CATEGORY = "Writing"
    OUTPUT_NODE = True
    SYSTEM_VARIABLES_MODEL = WriteDataFrameToIcebergSystemVariables
    DESCRIPTION = (
        "Write a DataFrame into an existing Apache Iceberg table as Parquet data files in one "
        "catalog commit."
    )

    # --- Inputs ---
    connection: IcebergConnectionRecord = InputField(
        description="Iceberg catalog connection",
        agent_description=(
            "Connect the connection output of an Iceberg Connection node. Catalog and S3 "
            "credentials stay in the connection record; never pass a connection ID here."
        ),
    )
    df: dd.DataFrame = InputField(
        agent_description=(
            "Connect the final DataFrame. Column names must be exact top-level column names of "
            "the target table; values are cast to the table types and must fit them. Writing "
            "triggers upstream computation."
        ),
    )
    table: str = InputField(
        description="Table identifier in the catalog: namespace.table",
        agent_description=(
            "Use the exact catalog identifier of an existing table, namespace levels and table "
            "name joined by dots, for example sales.orders. The node never creates namespaces "
            "or tables and never changes the table schema or partitioning."
        ),
    )
    mode: Literal["append", "overwrite"] = InputField(
        default="append",
        description="append | overwrite",
        agent_description=(
            "append adds the rows; repeating it duplicates data. overwrite deletes the rows "
            "matching overwrite_filter (all rows when it is empty) and adds the new rows in the "
            "same commit. Both are one atomic catalog commit."
        ),
    )
    overwrite_filter: str | None = InputField(
        default=None,
        description="Rows to replace in overwrite mode, for example: day = '2026-01-01'",
        agent_description=(
            "Only with mode=overwrite; empty replaces the whole table. Same pyiceberg expression "
            "syntax as row_filter of Load Iceberg Table, over table columns, string and date "
            "literals in single quotes. New rows are added even when they do not match the "
            "filter, so make the DataFrame contain exactly the replaced slice. Filtering on "
            "partition columns drops whole files; other filters rewrite affected files."
        ),
    )
    sync_column_descriptions: bool = InputField(
        default=True,
        description="Store Data Catalog column descriptions as Iceberg column docs.",
        agent_description=(
            "When true, after each successful write the node sets the docs of table columns "
            "from Data Catalog descriptions of the input columns, changing only differing docs. "
            "An empty description never clears a doc; a failed update is logged and does not "
            "fail the write."
        ),
    )

    @staticmethod
    def _drop_internal_columns(df: dd.DataFrame) -> dd.DataFrame:
        internal_columns = [column for column in df.columns if is_internal_dvt_name(column)]
        if not internal_columns:
            return df
        return df.drop(columns=internal_columns)

    def _write_workers(self) -> int:
        project_workers = getattr(self.project_settings, "workers_count", None) or 0
        return project_workers if project_workers > 0 else writer.DEFAULT_WRITE_WORKERS

    def _sync_column_docs(self, table, descriptions: dict[str, str]) -> None:
        try:
            updated = writer.sync_column_docs(table, descriptions)
        except Exception as exc:
            logger.warning(f"Iceberg column docs were not synced for {self.table}: {exc}")
            return
        if updated:
            logger.info(f"Synced {updated} Iceberg column doc(s) for {self.table}")

    def _write(self, descriptions: dict[str, str]) -> writer.IcebergWriteResult:
        if self.mode != "overwrite" and self.overwrite_filter and self.overwrite_filter.strip():
            raise ValueError("overwrite_filter is supported only with mode=overwrite")
        overwrite_filter = iceberg_catalog.parse_filter(
            self.overwrite_filter, field_name="overwrite_filter"
        )
        with iceberg_catalog.open_catalog(
            self.connection.properties, self.connection.secrets
        ) as catalog:
            table = catalog.load_table(self.table)
            result = writer.write_dataframe(
                self.df,
                table,
                mode=self.mode,
                overwrite_filter=overwrite_filter,
                max_workers=self._write_workers(),
            )
            if descriptions:
                self._sync_column_docs(table, descriptions)
        return result

    async def process(self) -> None:
        self.df = self._drop_internal_columns(self.df)
        descriptions: dict[str, str] = {}
        if self.sync_column_descriptions:
            descriptions = await load_catalog_descriptions(
                project_id=self._project_id, node_id=self._node_id, port="df"
            )
        logger.info(f"Writing DataFrame to Iceberg table {self.table} (mode={self.mode})")
        try:
            result = await asyncio.to_thread(self._write, descriptions)
        except Exception as exc:
            logger.error(f"Error writing to Iceberg table {self.table}: {exc}")
            raise
        logger.info(
            f"Iceberg write committed: table={self.table} rows={result.rows_written} "
            f"files={result.files_written} snapshot_id={result.snapshot_id}"
        )
        self.emit_system_variables(
            WriteDataFrameToIcebergSystemVariables(
                target_table=self.table,
                rows_written=result.rows_written,
                snapshot_id=result.snapshot_id,
            )
        )
