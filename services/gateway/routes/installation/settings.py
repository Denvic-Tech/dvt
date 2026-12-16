"""Superadmin facade for the enrolled manager's deployment configuration."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ValidationError

from core.operator_contract import WireModel
from core.settings_contract import (
    DeploymentState,
    SettingsChange,
    SettingsOperation,
    SettingsPreview,
)

from services.gateway.update_runtime.operator import operator_request, require_browser_origin

from src.modules.user.infra.fastapi.dependencies import UserSuperadminAccessOnly

router = APIRouter(prefix="/installation/settings", tags=["Deployment Settings"])
_mutation = [Depends(require_browser_origin)]
_path = "/api/operator/deployment-settings"


async def _request[T: BaseModel](
    response_model: type[T],
    method: str,
    suffix: str = "",
    **kwargs,
) -> T:
    response = await operator_request(method, _path + suffix, **kwargs)
    try:
        return response_model.model_validate_json(response.content)
    except ValidationError:
        raise HTTPException(502, "The manager returned an invalid settings response") from None


@router.get("")
async def get_deployment_settings(_user: UserSuperadminAccessOnly) -> DeploymentState:
    return await _request(DeploymentState, "GET")


@router.post("/preview", dependencies=_mutation)
async def preview_deployment_settings(
    data: SettingsChange,
    user: UserSuperadminAccessOnly,
) -> SettingsPreview:
    return await _request(
        SettingsPreview,
        "POST",
        "/preview",
        json=data.model_dump(mode="json"),
        headers={"X-DVT-Actor": str(user.id)},
    )


@router.post("/apply", status_code=202, dependencies=_mutation)
async def apply_deployment_settings(
    data: SettingsChange,
    key: Annotated[UUID, Header(alias="Idempotency-Key")],
    user: UserSuperadminAccessOnly,
) -> SettingsOperation:
    return await _request(
        SettingsOperation,
        "POST",
        "/apply",
        json=data.model_dump(mode="json"),
        headers={"X-DVT-Actor": str(user.id), "Idempotency-Key": str(key)},
    )


@router.post("/{operation_id}/{action}", dependencies=_mutation)
async def deployment_settings_action(
    operation_id: UUID,
    action: Literal["confirm", "cancel", "rollback"],
    data: WireModel,
    request: Request,
    user: UserSuperadminAccessOnly,
) -> SettingsOperation:
    return await _request(
        SettingsOperation,
        "POST",
        f"/{operation_id}/{action}",
        json=data.model_dump(),
        headers={"X-DVT-Actor": str(user.id), "X-DVT-Access-Origin": request.headers["origin"]},
    )
