"""Read published schemas for literal Master Form references without loading form data."""

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ...domain import GraphEdge, GraphNode, ObservedField

_INPUTS = {"form_id", "version_number"}


def _selector(node: GraphNode) -> tuple[str, int | None] | None:
    form = node.inputs.get("form_id")
    version = node.inputs.get("version_number")
    if form is None or not isinstance(form.value, str) or not form.value:
        return None
    if version is None or version.value in (None, ""):
        return form.value, None
    number = str(version.value)
    if not (len(number) <= 10 and number.isascii() and number.isdigit()):
        return None
    value = int(number)
    return (form.value, value) if 0 < value < 2**31 else None


async def load_master_form_fields(
    session: AsyncSession,
    organization_id: str,
    nodes: tuple[GraphNode, ...],
    edges: tuple[GraphEdge, ...],
) -> dict[str, tuple[ObservedField, ...]]:
    connected = {edge.target for edge in edges if edge.target_input in _INPUTS}
    result: dict[str, tuple[ObservedField, ...]] = {}
    selectors = {}
    for node in nodes:
        if node.name != "ReadMasterForm" or node.ui_id in connected:
            continue
        if any(node.inputs[key].kind != "const" for key in _INPUTS & node.inputs.keys()):
            continue
        result[node.ui_id] = ()
        if (selector := _selector(node)) is not None:
            selectors[node.ui_id] = selector
    if not selectors:
        return result

    from src.modules.master_forms.domain import FormSchemaSnapshot, FormVersionStatus
    from src.modules.master_forms.infra.db_models import MasterFormRecord, MasterFormVersionRecord

    form = MasterFormRecord.__table__.c
    version = MasterFormVersionRecord.__table__.c
    active = {key for key, number in selectors.values() if number is None}
    pinned = {key for key in selectors.values() if key[1] is not None}
    statement = (
        sa.select(
            form.id,
            form.active_version_number,
            version.version_number,
            version.status,
            version.schema_snapshot,
        )
        .select_from(MasterFormRecord)
        .join(MasterFormVersionRecord, form.id == version.form_id)
        .where(
            form.organization_id == organization_id,
            form.deleted_at.is_(None),
            version.status.in_((FormVersionStatus.ACTIVE, FormVersionStatus.LOCKED)),
            sa.or_(
                sa.and_(form.id.in_(active), version.version_number == form.active_version_number),
                sa.tuple_(form.id, version.version_number).in_(pinned),
            ),
        )
    )
    schemas = {}
    for form_id, current, number, status, snapshot in await session.execute(statement):
        fields = tuple(
            ObservedField(name=field.name, comment=field.description)
            for field in FormSchemaSnapshot.from_dict(snapshot).fields
        )
        schemas[form_id, number] = fields
        if number == current and status == FormVersionStatus.ACTIVE:
            schemas[form_id, None] = fields
    for node_id, key in selectors.items():
        result[node_id] = schemas.get(key, ())
    return result
