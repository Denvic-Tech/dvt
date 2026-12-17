from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Protocol

from .entities import MasterFormRow, MasterFormVersion
from .value_objects import DependentProjectUsage, ExcelParsedSheet, MasterFormsLimits


class FormRowStorageGateway(Protocol):
    async def list_rows(
        self,
        form_id: str,
        version_number: int,
        *,
        include_deleted: bool = False,
        limit: int | None = None,
    ) -> list[MasterFormRow]: ...

    async def count_rows(self, form_id: str, version_number: int) -> int: ...

    async def count_rows_for_forms(
        self,
        versions_by_form_id: Mapping[str, int],
    ) -> dict[str, int]: ...

    async def save_version_mutations(
        self,
        form_id: str,
        version_number: int,
        *,
        upserts: Sequence[MasterFormRow],
        deleted_row_ids: Sequence[str],
        expected_row_revs: Mapping[str, int],
        updated_by_user_id: str,
        now: datetime,
    ) -> list[MasterFormRow]: ...

    async def replace_all_rows_for_version(
        self,
        form_id: str,
        version_number: int,
        *,
        rows: Sequence[MasterFormRow],
        updated_by_user_id: str,
        now: datetime,
    ) -> list[MasterFormRow]: ...

    async def discard_draft_revisions(
        self,
        form_id: str,
        draft_version_number: int,
    ) -> None: ...


class FormUsageGateway(Protocol):
    async def list_dependent_projects(
        self,
        organization_id: str,
        form_id: str,
    ) -> list[DependentProjectUsage]: ...

    async def count_reader_projects_for_forms(
        self,
        organization_id: str | None,
        form_ids: Sequence[str],
    ) -> dict[str, int]: ...


class FormExcelGateway(Protocol):
    def inspect_workbook(
        self,
        content: bytes,
        *,
        sheet_name: str | None,
        header_row: int | None,
        max_rows: int,
    ) -> ExcelParsedSheet: ...

    def parse_workbook(
        self,
        content: bytes,
        *,
        sheet_name: str | None = None,
        header_row: int = 0,
    ) -> ExcelParsedSheet: ...

    def export_workbook(
        self,
        form_name: str,
        version: MasterFormVersion,
        rows: Sequence[MasterFormRow],
        *,
        template_only: bool = False,
    ) -> bytes: ...


class FormLimitsGateway(Protocol):
    async def get_limits(self) -> MasterFormsLimits: ...
