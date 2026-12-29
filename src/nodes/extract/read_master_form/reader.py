"""Query version metadata and project visible rows using the published field IDs."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any

import pandas as pd
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from src.models.sa_types import JSONBCompat
from src.modules.master_forms.domain.policies import validate_and_canonicalize_cell
from src.modules.master_forms.domain.types import FieldKind, FormVersionStatus
from src.modules.master_forms.domain.value_objects import FormSchemaSnapshot

_FORMS = sa.table(
    "master_forms",
    sa.column("id"),
    sa.column("organization_id"),
    sa.column("name"),
    sa.column("active_version_number"),
    sa.column("deleted_at"),
)
_VERSIONS = sa.table(
    "master_form_versions",
    sa.column("id"),
    sa.column("form_id"),
    sa.column("version_number"),
    sa.column("version_tag"),
    sa.column("status"),
    sa.column("schema_snapshot", JSONBCompat()),
    sa.column("schema_rev"),
    sa.column("data_rev"),
)
_ROWS = sa.table(
    "master_form_row_revisions",
    sa.column("form_id"),
    sa.column("row_id"),
    sa.column("valid_from_ver"),
    sa.column("valid_to_ver"),
    sa.column("sort_key"),
    sa.column("is_deleted", sa.Boolean()),
    sa.column("values_by_field_id", JSONBCompat()),
)
_PROJECTS = sa.table("projects", sa.column("id"), sa.column("organization_id"))

_PANDAS_DTYPES = {
    FieldKind.STRING: pd.StringDtype(),
    FieldKind.CHOICE: pd.StringDtype(),
    FieldKind.INT: pd.Int64Dtype(),
    FieldKind.DECIMAL: pd.Float64Dtype(),
    FieldKind.BOOLEAN: pd.BooleanDtype(),
}
Engine = sa.Engine | AsyncEngine


@dataclass(frozen=True, slots=True)
class MasterFormReadSpec:
    form_id: str
    version_number: int
    schema_rev: int
    data_rev: int
    schema: FormSchemaSnapshot
    engine: Engine = field(repr=False, compare=False)

    def __dask_tokenize__(self) -> tuple:
        return (
            "master-form-read",
            self.form_id,
            self.version_number,
            self.schema_rev,
            self.data_rev,
        )


def _with_connection[T](engine: Engine, query: Callable[[sa.Connection], T]) -> T:
    if isinstance(engine, sa.Engine):
        with engine.connect() as connection:
            return query(connection)

    async def run() -> T:
        async with engine.connect() as connection:
            return await connection.run_sync(query)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(run())
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="read-master-form") as executor:
        return executor.submit(lambda: asyncio.run(run())).result()


def resolve_read_spec(
    engine: Engine,
    form_id: str,
    version_number: int | None,
    *,
    organization_id: str | None = None,
    project_id: str | None = None,
) -> MasterFormReadSpec:
    def read(connection: sa.Connection) -> MasterFormReadSpec:
        scope = organization_id
        if scope is None and project_id is not None:
            scope = connection.scalar(
                sa.select(_PROJECTS.c.organization_id).where(_PROJECTS.c.id == project_id)
            )
            if scope is None:
                raise ValueError(
                    "Could not resolve the project organization for this Master Form read"
                )

        selected = _FORMS.c.active_version_number if version_number is None else version_number
        version_conditions = [
            _VERSIONS.c.form_id == _FORMS.c.id,
            _VERSIONS.c.version_number == selected,
            _FORMS.c.deleted_at.is_(None),
        ]
        if scope is not None:
            version_conditions.append(_FORMS.c.organization_id == scope)
        metadata = (
            connection.execute(
                sa.select(
                    _FORMS.c.organization_id,
                    _FORMS.c.deleted_at,
                    _FORMS.c.active_version_number,
                    *_VERSIONS.c,
                )
                .select_from(_FORMS.outerjoin(_VERSIONS, sa.and_(*version_conditions)))
                .where(_FORMS.c.id == form_id)
            )
            .mappings()
            .one_or_none()
        )
        if metadata is None:
            raise ValueError(f"Master Form '{form_id}' was not found")
        if scope is not None and metadata["organization_id"] != scope:
            raise ValueError(f"Master Form '{form_id}' belongs to another organization")
        if metadata["deleted_at"] is not None:
            raise ValueError(f"Master Form '{form_id}' is deleted")
        if version_number is None and metadata["active_version_number"] is None:
            raise ValueError(f"Master Form '{form_id}' has no active version")
        if metadata["version_number"] is None:
            number = (
                version_number if version_number is not None else metadata["active_version_number"]
            )
            raise ValueError(f"Version {number} of Master Form '{form_id}' was not found")
        if metadata["status"] == FormVersionStatus.MIGRATING:
            raise ValueError(
                f"Version {metadata['version_number']} of Master Form '{form_id}' is MIGRATING"
            )
        if version_number is None and metadata["status"] != FormVersionStatus.ACTIVE:
            raise ValueError(f"Master Form '{form_id}' has no ACTIVE version")
        return MasterFormReadSpec(
            form_id=form_id,
            version_number=metadata["version_number"],
            schema_rev=metadata["schema_rev"],
            data_rev=metadata["data_rev"],
            schema=FormSchemaSnapshot.from_dict(metadata["schema_snapshot"]),
            engine=engine,
        )

    return _with_connection(engine, read)


def build_typed_dataframe(
    schema: FormSchemaSnapshot,
    row_payloads: Sequence[Mapping[str, Any]],
) -> pd.DataFrame:
    columns = {}
    for spec in schema.fields:
        projection_spec = replace(
            spec,
            kind=FieldKind.STRING if spec.kind == FieldKind.CHOICE else spec.kind,
            nullable=True,
            type_params=spec.type_params if spec.is_instant else {},
        )
        values: list[Any] = []
        for row in row_payloads:
            canonical, issue = validate_and_canonicalize_cell(
                projection_spec,
                row.get(spec.field_id),
                apply_default=(spec.is_instant or spec.field_id not in row),
            )
            if issue is not None:
                raise ValueError(
                    f"Invalid stored value for field '{spec.name}' ({spec.kind.value}): {issue[1]}"
                )
            values.append(canonical)
        if spec.kind in {FieldKind.DATE, FieldKind.DATETIME}:
            # Only explicit instant fields retain UTC. Existing outputs stay timezone-naive.
            timestamps = pd.to_datetime(pd.Series(values), format="mixed", errors="raise", utc=True)
            series = (
                timestamps.astype("datetime64[us, UTC]")
                if spec.is_instant else timestamps.dt.tz_localize(None).astype("datetime64[ns]")
            )
        else:
            if spec.kind == FieldKind.DECIMAL:
                values = [float(value) if value is not None else pd.NA for value in values]
            series = pd.Series(values, dtype=_PANDAS_DTYPES[spec.kind])
        columns[spec.name] = series
    return pd.DataFrame(columns, index=pd.RangeIndex(len(row_payloads)))


def build_empty_dataframe(schema: FormSchemaSnapshot) -> pd.DataFrame:
    return build_typed_dataframe(schema, ())


def _read_partition(spec: MasterFormReadSpec) -> pd.DataFrame:
    query = (
        sa.select(_ROWS.c.values_by_field_id)
        .where(
            _ROWS.c.form_id == spec.form_id,
            _ROWS.c.valid_from_ver <= spec.version_number,
            sa.or_(_ROWS.c.valid_to_ver.is_(None), _ROWS.c.valid_to_ver > spec.version_number),
            ~_ROWS.c.is_deleted,
        )
        .order_by(_ROWS.c.sort_key, _ROWS.c.row_id)
    )
    rows = _with_connection(spec.engine, lambda connection: connection.scalars(query).all())
    return build_typed_dataframe(spec.schema, rows)
