"""The Gateway is the sole authority for apply and browser confirmation."""

from contextlib import contextmanager
from subprocess import SubprocessError
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from core.settings_contract import (
    DeploymentState,
    SettingsChange,
    SettingsOperation,
    SettingsPreview,
)

from .application.deployment_settings import Conflict, DeploymentSettings
from .domain.operation_state import OperationConflict, OwnershipConflict
from .domain.release_manifest import StagingError
from .infrastructure.deployment_host import DeploymentError
from .infrastructure.installer_snapshot import UnreadableSwitchRecord

Actor = Annotated[str, Header(alias="X-DVT-Actor", min_length=1, max_length=128)]


@contextmanager
def _errors():
    try:
        yield
    except Conflict as error:
        raise HTTPException(409, str(error)) from None
    except DeploymentError as error:
        raise HTTPException(422, str(error)) from None
    except (OperationConflict, OwnershipConflict):
        raise HTTPException(
            409, "Another installation action is in progress. Retry shortly."
        ) from None
    except (
        OSError,
        SubprocessError,
        StagingError,
        UnreadableSwitchRecord,
        KeyError,
        ValueError,
        TypeError,
    ):
        raise HTTPException(
            503, "Check Docker, the installed release and the Installation Manager connection."
        ) from None


def deployment_router(settings: DeploymentSettings, auth) -> APIRouter:
    router = APIRouter(prefix="/deployment-settings")
    gateway = [Depends(auth.require_gateway)]
    operator = [Depends(auth.operator_or_gateway)]

    @router.get("", dependencies=operator)
    def state() -> DeploymentState:
        with _errors():
            return settings.state()

    @router.post("/preview", dependencies=gateway)
    def preview(data: SettingsChange, _actor: Actor) -> SettingsPreview:
        with _errors():
            return settings.preview(data)

    @router.post("/apply", dependencies=gateway, status_code=202)
    def apply(
        data: SettingsChange, actor: Actor, key: Annotated[UUID, Header(alias="Idempotency-Key")]
    ) -> SettingsOperation:
        with _errors():
            return settings.apply(data, key, actor)

    @router.post("/{operation_id}/{action}", dependencies=operator)
    def act(
        request: Request, operation_id: UUID, action: Literal["confirm", "cancel", "rollback"]
    ) -> SettingsOperation:
        if not getattr(request.state, "gateway_operator", False) and action != "rollback":
            raise HTTPException(403, "Only the enrolled Gateway can confirm or cancel settings")
        with _errors():
            return settings.action(operation_id, action, request.headers.get("x-dvt-access-origin"))

    return router
