"""Read-only Master Form discovery and inspection for MCP."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.modules.master_forms.domain.entities import MasterFormVersion
from src.modules.master_forms.infra.repositories import (
    SQLFormRowStorageGateway,
    SQLMasterFormRepository,
    SQLMasterFormVersionRepository,
)
from src.utils.access_control import can_manage_organization
from src.utils.user_roles import user_has_global_access

from .auth import MCPPrincipal
from .errors import AIMCPHTTPError
from .pagination import decode_cursor, encode_cursor


async def list_master_forms(
    *,
    session: AsyncSession,
    principal: MCPPrincipal,
    search: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
    schema_only: bool = False,
) -> dict[str, Any]:
    limit = max(1, min(limit, 200))
    offset = decode_cursor(cursor)
    organization_id = principal.user.organization_id
    if user_has_global_access(principal.user):
        organization_id = None
    elif organization_id is None:
        return {"items": [], "next_cursor": None}

    forms = await SQLMasterFormRepository(session).list_for_organization(
        organization_id, search=None if schema_only else search
    )
    if schema_only and search:
        # The repository search also matches hidden descriptions.
        forms = [form for form in forms if search.casefold() in form.name.casefold()]
    page = forms[offset : offset + limit]
    if not page:
        return {"items": [], "next_cursor": None}

    versions = await SQLMasterFormVersionRepository(session).list_current_for_forms(
        [form.id for form in page]
    )
    row_counts = await SQLFormRowStorageGateway(session).count_rows_for_forms(
        {
            form_id: active.version_number
            for form_id, (active, _) in versions.items()
            if active is not None
        }
    )
    items = []
    for form in page:
        active, migrating = versions[form.id]
        items.append(
            {
                "id": form.id,
                "name": form.name,
                "description": form.description,
                "active_version_number": form.active_version_number,
                "active_version_tag": active.version_tag if active else None,
                "has_migrating_draft": migrating is not None,
                "row_count": row_counts.get(form.id, 0),
                "updated_at": form.updated_at.isoformat(),
            }
        )
    return {"items": items, "next_cursor": encode_cursor(offset + len(page), len(forms))}


def _version_summary(version: MasterFormVersion) -> dict[str, Any]:
    return {
        "version_number": version.version_number,
        "version_tag": version.version_tag,
        "status": version.status.value,
    }


async def get_master_form(
    *,
    session: AsyncSession,
    principal: MCPPrincipal,
    form_id: str,
    version_number: int | None = None,
    sample_rows: int = 5,
) -> dict[str, Any]:
    form = await SQLMasterFormRepository(session).get(form_id)
    if (
        form is None
        or form.deleted_at is not None
        or not can_manage_organization(principal.user, form.organization_id)
    ):
        raise AIMCPHTTPError(
            404, "MASTER_FORM_NOT_FOUND_OR_DENIED", "Master form was not found or access is denied."
        )

    versions = await SQLMasterFormVersionRepository(session).list_for_form(form.id)
    number = form.active_version_number if version_number is None else version_number
    selected_version = None
    samples = []
    if number is not None:
        version = next((item for item in versions if item.version_number == number), None)
        if version is None:
            raise AIMCPHTTPError(
                404, "MASTER_FORM_VERSION_NOT_FOUND", f"Master form version {number} was not found."
            )

        rows = SQLFormRowStorageGateway(session)
        schema = version.schema_snapshot
        selected_version = {
            **_version_summary(version),
            **schema.to_dict(),
            "row_count": await rows.count_rows(form.id, number),
        }
        sample_rows = max(0, min(sample_rows, 50))
        if sample_rows:
            # The storage gateway returns live rows in the form's visual order.
            ordered_rows = await rows.list_rows(form.id, number)
            samples = [
                {
                    field.name: row.values_by_field_id.get(
                        field.field_id, field.default_value if field.has_default else None
                    )
                    for field in schema.fields
                }
                for row in ordered_rows[:sample_rows]
            ]

    return {
        "id": form.id,
        "name": form.name,
        "description": form.description,
        "active_version_number": form.active_version_number,
        "selected_version": selected_version,
        "versions": [_version_summary(version) for version in versions],
        "sample_rows": samples,
    }
