"""Validate static references using the same organization as the pipeline run."""

from sqlalchemy.ext.asyncio import AsyncSession

from src.modules.master_forms.domain.types import FormVersionStatus
from src.modules.master_forms.infra.repositories import (
    SQLMasterFormRepository,
    SQLMasterFormVersionRepository,
)
from src.node_dsl.core.input_values import NodeInputConstantValue, parse_node_input_value

from .diagnostics import Diagnostic
from .state import NodeState


async def master_form_input_error(
    node: NodeState,
    *,
    session: AsyncSession,
    organization_id: str,
    incoming_inputs: set[tuple[str, str]],
) -> Diagnostic | None:
    if (node.id, "form_id") in incoming_inputs:
        return None
    form_input = parse_node_input_value(node.inputs.get("form_id"))
    if not isinstance(form_input, NodeInputConstantValue):
        return None
    form_id = form_input.value
    if not isinstance(form_id, str) or not form_id:
        return None

    form = await SQLMasterFormRepository(session).get(form_id)
    if form is None or form.deleted_at is not None or form.organization_id != organization_id:
        return {
            "code": "MASTER_FORM_NOT_FOUND_OR_DENIED",
            "node_id": node.id,
            "input": "form_id",
            "message": "Master form was not found or is unavailable to this project's organization.",
        }

    if (node.id, "version_number") in incoming_inputs:
        return None
    return await _version_input_error(node, session, form.id, form.active_version_number)


async def _version_input_error(
    node: NodeState,
    session: AsyncSession,
    form_id: str,
    active_version_number: int | None,
) -> Diagnostic | None:
    version_input = parse_node_input_value(node.inputs.get("version_number"))
    if version_input is not None and not isinstance(version_input, NodeInputConstantValue):
        return None
    pinned = version_input.value if version_input is not None else None
    if pinned is not None and type(pinned) is not int:
        return None

    number = active_version_number if pinned is None else pinned
    # The database stores version numbers as signed 32-bit integers.
    if number is not None and 1 <= number < 2**31:
        version = await SQLMasterFormVersionRepository(session).get(form_id, number)
        if version is not None and (
            version.status == FormVersionStatus.ACTIVE
            or (pinned is not None and version.status == FormVersionStatus.LOCKED)
        ):
            return None

    return {
        "code": "MASTER_FORM_VERSION_NOT_FOUND",
        "node_id": node.id,
        "input": "version_number",
        "message": (
            "Master form has no active version."
            if pinned is None
            else f"Master form version {pinned} is unavailable. Choose an active or locked version."
        ),
    }
