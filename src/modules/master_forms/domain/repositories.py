from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Protocol

from .entities import MasterForm, MasterFormVersion


class MasterFormRepository(Protocol):
    async def get(self, form_id: str, *, for_update: bool = False) -> MasterForm | None: ...

    async def active_editor(self, form_id: str, now: datetime) -> tuple[str, str] | None: ...

    async def set_editor(
        self, form_id: str, user_id: str, session_id: str | None, expires_at: datetime | None
    ) -> None: ...

    async def read_scratch(self, form_id: str, user_id: str) -> dict[str, Any] | None: ...

    async def write_scratch(
        self, form_id: str, user_id: str, data: dict[str, Any] | None
    ) -> None: ...

    async def get_by_name(self, organization_id: str, name: str) -> MasterForm | None: ...

    async def list_for_organization(
        self,
        organization_id: str | None,
        *,
        search: str | None = None,
        limit: int | None = None,
    ) -> list[MasterForm]: ...

    async def create(self, form: MasterForm) -> MasterForm: ...

    async def update(self, form: MasterForm) -> MasterForm: ...


class MasterFormVersionRepository(Protocol):
    async def get(
        self,
        form_id: str,
        version_number: int,
        *,
        for_update: bool = False,
    ) -> MasterFormVersion | None: ...

    async def get_by_tag(self, form_id: str, version_tag: str) -> MasterFormVersion | None: ...

    async def get_migrating(
        self,
        form_id: str,
        *,
        for_update: bool = False,
    ) -> MasterFormVersion | None: ...

    async def list_for_form(self, form_id: str) -> list[MasterFormVersion]: ...

    async def list_current_for_forms(
        self,
        form_ids: Sequence[str],
    ) -> dict[str, tuple[MasterFormVersion | None, MasterFormVersion | None]]:
        """Map form_id -> (active_version, migrating_version)."""
        ...

    async def create(self, version: MasterFormVersion) -> MasterFormVersion: ...

    async def update(self, version: MasterFormVersion) -> MasterFormVersion: ...

    async def delete(self, version_id: str) -> None: ...
