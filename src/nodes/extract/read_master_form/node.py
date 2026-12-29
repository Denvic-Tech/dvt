import hashlib
import json

from dask import dataframe as dd
from sqlalchemy import Engine
from sqlalchemy.ext.asyncio import AsyncEngine

from core.types import Column, DataFrameMetadata, DataType
from core.types.column import DTypeMetadata

from src import utils
from src.db.session import engine as default_metadata_engine
from src.modules.master_forms.domain.types import FieldKind
from src.node_dsl import DFOutputBaseNode, InputField, OutputField
from src.node_dsl.types import NodeMetadata

from .reader import MasterFormReadSpec, _read_partition, build_empty_dataframe, resolve_read_spec

_COLUMN_TYPES = {
    FieldKind.STRING: DataType.STRING,
    FieldKind.CHOICE: DataType.STRING,
    FieldKind.INT: DataType.INT,
    FieldKind.DECIMAL: DataType.FLOAT,
    FieldKind.BOOLEAN: DataType.BOOLEAN,
    FieldKind.DATE: DataType.DATETIME,
    FieldKind.DATETIME: DataType.DATETIME,
}


class ReadMasterForm(DFOutputBaseNode):
    TITLE = "Read Master Form"
    ICON_KEY = "master-form"
    EMOJI = "📋"
    CATEGORY = "Extraction"
    DESCRIPTION = "Read rows of an organization Master Form version as a typed DataFrame."
    REQUIRES_FRESH_EXECUTION = False

    form_id: str = InputField(
        description="Master Form ID",
        agent_description=(
            "Set an existing organization Master Form UUID. Discover available forms and their "
            "schemas with list_master_forms / get_master_form rather than guessing."
        ),
    )
    version_number: int | None = InputField(
        default=None,
        min_value=1,
        description="Form version number (empty reads the latest active version)",
        agent_description=(
            "Optionally pin a published version number (1, 2, ...). Leave null to read the "
            "form's latest ACTIVE version. MIGRATING drafts cannot be read."
        ),
    )

    output: dd.DataFrame = OutputField()

    def __init__(self, *args, organization_id: str | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.metadata_connection: Engine | AsyncEngine = default_metadata_engine
        self.organization_id = organization_id
        self._project_scope_required = False
        self._read_spec: MasterFormReadSpec | None = None

    @classmethod
    def from_pipeline_processor(cls, *, pipeline_processor, **kwargs):
        node = super().from_pipeline_processor(pipeline_processor=pipeline_processor, **kwargs)
        node.organization_id = getattr(pipeline_processor.task, "organization_id", None)
        node._project_scope_required = True
        return node

    def _resolve_spec(self) -> MasterFormReadSpec:
        # A pipeline run uses the same version and schema for its cache key, output and metadata.
        if self._read_spec is not None:
            return self._read_spec
        if not isinstance(self.form_id, str) or not self.form_id:
            raise ValueError("A Master Form ID is required")
        self._read_spec = resolve_read_spec(
            self.metadata_connection,
            self.form_id,
            self.version_number,
            organization_id=self.organization_id,
            project_id=self.project_id if self._project_scope_required else None,
        )
        return self._read_spec

    def process(self) -> None:
        spec = self._resolve_spec()
        meta = build_empty_dataframe(spec.schema)
        self.output = dd.from_map(_read_partition, [spec], meta=meta)

    async def process_metadata(self) -> None:
        # Plan the lazy output so downstream metadata inference sees the same pandas dtypes.
        await utils.async_run_callable(self.process)

    def infer_metadata(self) -> NodeMetadata:
        spec = self._resolve_spec()
        columns = [
            Column(
                name=field.name,
                dtype=_COLUMN_TYPES[field.kind],
                dtype_metadata=DTypeMetadata(
                    name="datetime64[us, UTC]", class_name="DatetimeTZDtype", origin="pandas",
                    timezone="UTC", unit="us", is_extension=True,
                ) if field.is_instant else None,
                nullable=field.nullable,
                index=False,
                comment=field.description,
            )
            for field in spec.schema.fields
        ]
        return {"output": DataFrameMetadata(columns=columns)}

    def get_metadata_cache_key(self) -> str | None:
        try:
            spec = self._resolve_spec()
        except ValueError:
            # Report invalid or unresolved inputs through the normal execution/validation path.
            return None
        parts = (
            type(self).__name__,
            spec.form_id,
            spec.version_number,
            spec.schema_rev,
            spec.data_rev,
        )
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()
