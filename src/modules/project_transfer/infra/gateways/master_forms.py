"""Read the organization-scoped metadata needed to transfer Master Form bindings."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.sa_types import JSONBCompat
from src.modules.project_transfer.domain.entities import (
    TransferMasterForm,
    TransferMasterFormVersion,
)
from src.modules.project_transfer.domain.gateways import MasterFormsTransferGateway
from src.modules.project_transfer.domain.value_objects import ExpectedMasterFormColumn

_FORMS = sa.table(
    "master_forms",
    sa.column("id"),
    sa.column("name"),
    sa.column("organization_id"),
    sa.column("active_version_number"),
    sa.column("deleted_at"),
)
_VERSIONS = sa.table(
    "master_form_versions",
    sa.column("form_id"),
    sa.column("version_number"),
    sa.column("version_tag"),
    sa.column("status"),
    sa.column("schema_snapshot", JSONBCompat()),
)


class SQLMasterFormsTransferGateway(MasterFormsTransferGateway):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, form_id: str, *, organization_id: str) -> TransferMasterForm | None:
        forms = await self._read(organization_id, form_id)
        return forms[0] if forms else None

    async def list(self, *, organization_id: str) -> list[TransferMasterForm]:
        return await self._read(organization_id)

    async def _read(
        self,
        organization_id: str,
        form_id: str | None = None,
    ) -> list[TransferMasterForm]:
        query = (
            sa.select(
                _FORMS.c.id,
                _FORMS.c.name,
                _FORMS.c.active_version_number,
                *_VERSIONS.c,
            )
            .select_from(
                _FORMS.outerjoin(
                    _VERSIONS,
                    sa.and_(
                        _FORMS.c.id == _VERSIONS.c.form_id,
                        _VERSIONS.c.status.in_(("ACTIVE", "LOCKED")),
                    ),
                )
            )
            .where(_FORMS.c.organization_id == organization_id, _FORMS.c.deleted_at.is_(None))
            .order_by(_FORMS.c.id, _VERSIONS.c.version_number)
        )
        if form_id is not None:
            query = query.where(_FORMS.c.id == form_id)
        rows = (await self._session.execute(query)).mappings()
        forms: dict[str, TransferMasterForm] = {}
        for row in rows:
            form = forms.get(row["id"])
            if form is None:
                form = TransferMasterForm(
                    id=row["id"], name=row["name"], active_version_number=None
                )
                forms[form.id] = form
            number = row["version_number"]
            if number is None:
                continue
            if number == row["active_version_number"] and row["status"] == "ACTIVE":
                form.active_version_number = number
            form.versions[number] = TransferMasterFormVersion(
                number=number,
                tag=row["version_tag"],
                columns=[
                    ExpectedMasterFormColumn(
                        name=item["name"],
                        kind=item["kind"],
                        nullable=item.get("nullable", True),
                    )
                    for item in row["schema_snapshot"].get("fields", ())
                ],
            )
        return list(forms.values())
