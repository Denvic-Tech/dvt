"""Local, paired recovery only. The Gateway cannot change a restore target."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException

from .application.restore_network import RestoreAddresses, restore_addresses
from .deployment_api import _errors


def restore_network_router(config, store, auth) -> APIRouter:
    router = APIRouter(
        prefix="/api/operator/operations/{operation_id}/restore-network",
        dependencies=[Depends(auth.require_operator)],
    )

    @router.get("")
    def read(operation_id: UUID) -> RestoreAddresses | None:
        with _errors():
            return restore_addresses(config, store, operation_id)

    @router.post("")
    def choose(operation_id: UUID, data: dict[str, str]) -> RestoreAddresses:
        with _errors():
            result = restore_addresses(config, store, operation_id, data)
            if result is None:
                raise HTTPException(409, "The backup has no managed proxy configuration")
            return result

    return router
