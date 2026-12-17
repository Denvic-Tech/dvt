from dask import dataframe as dd
from loguru import logger

from core.types import Column, DataFrameMetadata, DataType

from src.node_dsl import DFOutputBaseNode, IcebergConnectionRecord, InputField, OutputField
from src.node_dsl.types import NodeMetadata

from src.node_dsl.runtime.integrations.iceberg import catalog as iceberg_catalog

from . import reader


class LoadIcebergTable(DFOutputBaseNode):
    TITLE = "Load Iceberg Table"
    ICON_KEY = "load-iceberg-table"
    EMOJI = "🧊"
    CATEGORY = "Extraction"
    DESCRIPTION = "Read an Apache Iceberg table with Parquet data files through its catalog."

    # --- Inputs ---
    connection: IcebergConnectionRecord = InputField(
        description="Iceberg catalog connection",
        agent_description=(
            "Connect the connection output of an Iceberg Connection node. Catalog and S3 "
            "credentials stay in the connection record; never pass a connection ID here."
        ),
    )
    table: str = InputField(
        description="Table identifier in the catalog: namespace.table",
        agent_description=(
            "Use the exact catalog identifier, namespace levels and table name joined by dots, "
            "for example sales.orders or db.sales.orders. Do not pass a storage path or a "
            "metadata.json location."
        ),
    )
    usecols: list[str] | None = InputField(
        description="Columns to read; empty reads all columns",
        default=None,
        agent_description=(
            "Optionally list exact top-level Iceberg column names to read only those columns; "
            "the output keeps this order. Null reads all columns. Columns used only in "
            "row_filter do not need to be listed. Do not use an empty list for all columns."
        ),
    )
    row_filter: str | None = InputField(
        description="Row filter, for example: created_at >= '2026-01-01' and status = 'paid'",
        default=None,
        agent_description=(
            "Optional pyiceberg row filter expression over table columns: comparisons, BETWEEN, "
            "IN, IS NULL, IS NOT NULL, LIKE 'prefix%', combined with and/or/not. String and date "
            "literals use single quotes. The filter prunes data files by partition values and "
            "column statistics before reading, then filters rows exactly. Prefer filtering "
            "partition columns here instead of in a downstream node."
        ),
    )
    snapshot_id: int | None = InputField(
        description="Snapshot to read; empty reads the current snapshot",
        default=None,
        agent_description=(
            "Optional existing snapshot ID for time travel. Null reads the current snapshot. "
            "The snapshot's schema defines the output columns."
        ),
    )

    # --- Outputs ---
    output: dd.DataFrame = OutputField()

    def _usecols(self) -> list[str] | None:
        return list(self.usecols) if self.usecols is not None else None

    def _read(self) -> dd.DataFrame:
        row_filter = iceberg_catalog.parse_filter(self.row_filter)
        with iceberg_catalog.open_catalog(self.connection.properties, self.connection.secrets) as catalog:
            table = catalog.load_table(self.table)
            # Planning stays inside the catalog context: REST catalogs may plan on the server.
            return reader.build_dataframe(
                table,
                usecols=self._usecols(),
                row_filter=row_filter,
                snapshot_id=self.snapshot_id,
            )

    def process(self) -> None:
        logger.info(f"Loading Iceberg table: {self.table}")
        try:
            self.output = self._read()
            logger.info(f"Iceberg table planned (npartitions={self.output.npartitions})")
        except Exception as exc:
            logger.error(f"Error loading Iceberg table {self.table}: {exc}")
            raise

    def infer_metadata(self) -> NodeMetadata:
        """Build column metadata from the table schema without planning data files."""
        try:
            row_filter = iceberg_catalog.parse_filter(self.row_filter)
            usecols = self._usecols()
            with iceberg_catalog.open_catalog(self.connection.properties, self.connection.secrets) as catalog:
                table = catalog.load_table(self.table)
                schema = reader.validate_scan(
                    table,
                    usecols=usecols,
                    row_filter=row_filter,
                    snapshot_id=self.snapshot_id,
                )
            meta = reader.arrow_to_pandas(reader.target_arrow_schema(schema, usecols).empty_table())
            comments = reader.column_comments(schema)
            required = {field.name for field in schema.fields if field.required}
            columns = [
                Column(
                    name=column,
                    dtype=DataType.from_type(dtype),
                    nullable=str(column) not in required,
                    index=False,
                    comment=comments.get(str(column)),
                )
                for column, dtype in meta.dtypes.items()
            ]
            return {"output": DataFrameMetadata(columns=columns)}
        except Exception as exc:
            logger.error(f"Error inferring metadata for Iceberg table {self.table}: {exc}")
            raise
