from ..domain import MasterForm, MasterFormAccessDeniedError, MasterFormActor


def require_actor_org(actor: MasterFormActor, requested_org_id: str | None = None) -> str:
    if actor.has_global_access:
        organization_id = requested_org_id or actor.organization_id
    else:
        organization_id = actor.organization_id
        if requested_org_id is not None and requested_org_id != organization_id:
            raise MasterFormAccessDeniedError()

    if organization_id is None:
        raise MasterFormAccessDeniedError("An organization is required")
    return organization_id


def assert_can_access_form(actor: MasterFormActor, form: MasterForm) -> None:
    if not actor.has_global_access and actor.organization_id != form.organization_id:
        raise MasterFormAccessDeniedError()
