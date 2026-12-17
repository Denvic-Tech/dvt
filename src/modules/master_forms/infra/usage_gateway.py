from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from src.modules.pipeline_graph.infra.db_models.graph_node import GraphNodeRecord
from src.modules.project.infra.db_models.project import ProjectRecord
from src.node_dsl.core.input_values import NodeInputConstantValue, parse_node_input_value

from ..domain.gateways import FormUsageGateway
from ..domain.value_objects import DependentProjectUsage


def _constant_form_id(input_values: Any) -> str | None:
    if not isinstance(input_values, dict):
        return None
    value = input_values.get("form_id")
    if isinstance(value, str):
        return value
    if not isinstance(value, dict) or value.get("__dvt_type") != "const":
        return None
    try:
        parsed = parse_node_input_value(value)
    except ValueError:
        return None
    if isinstance(parsed, NodeInputConstantValue) and isinstance(parsed.value, str):
        return parsed.value
    return None


def _reader_version(inputs: dict[str, Any]) -> tuple[int | None, bool]:
    value = inputs.get("version_number")
    if isinstance(value, dict):
        if value.get("__dvt_type") != "const":
            return None, True
        value = value.get("value")
    if value is None or value == "":
        return None, False
    if isinstance(value, (str, int)) and str(value).isascii() and str(value).isdigit():
        return int(value), False
    return None, True


class SQLFormUsageGateway(FormUsageGateway):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _reader_nodes(
        self, organization_id: str | None
    ) -> Sequence[tuple[str, str | None, str, str, str, Any]]:
        statement = (
            sa.select(
                col(GraphNodeRecord.project_id),
                col(ProjectRecord.name),
                col(GraphNodeRecord.ui_id),
                col(GraphNodeRecord.display_name),
                col(ProjectRecord.user_id),
                col(GraphNodeRecord.input_values),
            )
            .select_from(GraphNodeRecord)
            .join(
                ProjectRecord,
                sa.and_(
                    col(GraphNodeRecord.project_id) == col(ProjectRecord.id),
                    col(GraphNodeRecord.organization_id) == col(ProjectRecord.organization_id),
                ),
            )
            .where(
                col(GraphNodeRecord.name) == "ReadMasterForm",
                col(ProjectRecord.is_deleted).is_(False),
            )
            .order_by(
                col(ProjectRecord.name), col(GraphNodeRecord.project_id), col(GraphNodeRecord.ui_id)
            )
        )
        if organization_id is not None:
            statement = statement.where(col(ProjectRecord.organization_id) == organization_id)
        return (await self._session.execute(statement)).tuples().all()

    async def list_dependent_projects(
        self, organization_id: str, form_id: str
    ) -> list[DependentProjectUsage]:
        return [
            DependentProjectUsage(
                project_id=project_id,
                project_name=project_name or "",
                node_ui_id=node_ui_id,
                node_display_name=node_display_name,
                owner_user_id=owner_user_id,
                version_number=version,
                dynamic_version=dynamic,
            )
            for project_id, project_name, node_ui_id, node_display_name, owner_user_id, inputs in await self._reader_nodes(
                organization_id
            )
            if _constant_form_id(inputs) == form_id
            for version, dynamic in [_reader_version(inputs)]
        ]

    async def count_reader_projects_for_forms(
        self, organization_id: str | None, form_ids: Sequence[str]
    ) -> dict[str, int]:
        if not form_ids:
            return {}
        projects_by_form: dict[str, set[str]] = {form_id: set() for form_id in form_ids}
        for project_id, _, _, _, _, inputs in await self._reader_nodes(organization_id):
            form_id = _constant_form_id(inputs)
            if form_id in projects_by_form:
                projects_by_form[form_id].add(project_id)
        return {form_id: len(projects) for form_id, projects in projects_by_form.items()}
