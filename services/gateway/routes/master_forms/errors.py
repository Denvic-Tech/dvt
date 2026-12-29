from collections.abc import Awaitable, Callable

from fastapi import Request
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict
from starlette.responses import Response

from src.exception_registry.registered_exception import RegisteredExceptionMessage
from src.modules.master_forms.domain import (
    MasterFormConcurrencyConflictError,
    MasterFormInUseError,
    MasterFormRowValidationError,
    MasterFormsDomainError,
)

from .schemas import RowValidationIssueSchema


class DependentProjectUsageSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    project_id: str
    project_name: str
    node_ui_id: str
    node_display_name: str
    owner_user_id: str


class MasterFormErrorSchema(RegisteredExceptionMessage):
    message: str
    exc_data: str
    issues: list[RowValidationIssueSchema] | None = None
    usages: list[DependentProjectUsageSchema] | None = None
    conflicting_row_ids: list[str] | None = None
    expected_rev: int | None = None
    actual_rev: int | None = None


class _RequestValidationIssueSchema(BaseModel):
    loc: list[str | int]
    msg: str
    type: str


class MasterFormRequestValidationErrorSchema(BaseModel):
    detail: list[_RequestValidationIssueSchema]


def _domain_error_response(exc: MasterFormsDomainError) -> Response:
    detail = MasterFormErrorSchema(
        name=exc.name,
        code=exc.code,
        category=exc.category,
        type=exc.type,
        description=exc.description,
        message=str(exc),
        exc_data=str(exc),
    )
    if isinstance(exc, MasterFormRowValidationError):
        detail.issues = [RowValidationIssueSchema.model_validate(issue) for issue in exc.issues]
    elif isinstance(exc, MasterFormInUseError) and exc.usages is not None:
        detail.usages = [DependentProjectUsageSchema.model_validate(usage) for usage in exc.usages]
    elif isinstance(exc, MasterFormConcurrencyConflictError):
        detail.conflicting_row_ids = list(exc.conflicting_row_ids)
        detail.expected_rev = exc.expected_rev
        detail.actual_rev = exc.actual_rev
    return Response(
        content=detail.model_dump_json(exclude_unset=True),
        status_code=exc.status_code,
        media_type="application/json",
    )


class MasterFormsRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def route_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except MasterFormsDomainError as exc:
                # Preserve instance details before the Gateway's global exception handler.
                return _domain_error_response(exc)

        return route_handler
