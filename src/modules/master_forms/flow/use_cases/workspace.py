from datetime import UTC, datetime, timedelta
from typing import Any

from ...domain import (
    FormLimitsGateway,
    MasterFormActor,
    MasterFormConcurrencyConflictError,
    MasterFormNotFoundError,
    MasterFormRepository,
    MasterFormVersionRepository,
)
from ..access import assert_can_access_form
from ._shared import check_revision, check_row_limit, get_editable_version, get_form


class EditMasterForm:
    """An editor renews every 20s. On disconnect the lock expires without a cleanup job."""

    def __init__(self, forms: MasterFormRepository):
        self._forms = forms

    async def execute(
        self, actor: MasterFormActor, form_id: str, session_id: str, *, release: bool = False
    ) -> bool:
        form = await self._forms.get(form_id, for_update=True)
        if not form or form.deleted_at is not None:
            raise MasterFormNotFoundError(form_id)
        assert_can_access_form(actor, form)
        now = datetime.now(UTC)
        editor = await self._forms.active_editor(form_id, now)
        if editor and editor != (actor.user_id, session_id):
            return False
        if release:
            if editor:
                await self._forms.set_editor(form_id, actor.user_id, None, None)
            return False
        await self._forms.set_editor(
            form_id, actor.user_id, session_id, now + timedelta(seconds=75)
        )
        return True


class GetMasterFormScratch:
    def __init__(self, forms: MasterFormRepository):
        self._forms = forms

    async def execute(self, actor: MasterFormActor, form_id: str) -> dict[str, Any] | None:
        await get_form(self._forms, actor, form_id)
        return await self._forms.read_scratch(form_id, actor.user_id)


class SaveMasterFormScratch:
    def __init__(
        self,
        forms: MasterFormRepository,
        versions: MasterFormVersionRepository,
        limits: FormLimitsGateway,
    ):
        self._forms = forms
        self._versions = versions
        self._limits = limits

    async def execute(
        self, actor: MasterFormActor, form_id: str, data: dict[str, Any] | None
    ) -> None:
        form = await get_form(self._forms, actor, form_id, for_update=True)
        if data is not None:
            version = await get_editable_version(self._versions, form, data["version_number"])
            if version.id != data["version_id"]:
                raise MasterFormConcurrencyConflictError("The version has changed")
            check_revision(data["data_rev"], version.data_rev, subject="form data")
            check_revision(data["schema_rev"], version.schema_rev, subject="form schema")
            await check_row_limit(self._limits, len(data["rows"]))
        await self._forms.write_scratch(form_id, actor.user_id, data)
