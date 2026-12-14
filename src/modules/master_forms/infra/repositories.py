from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import datetime
from typing import Any
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from ..domain.entities import MasterForm, MasterFormRow, MasterFormVersion
from ..domain.exceptions import (
    MasterFormConcurrencyConflictError,
    MasterFormNotFoundError,
    MasterFormVersionNotFoundError,
)
from ..domain.gateways import FormRowStorageGateway
from ..domain.repositories import MasterFormRepository, MasterFormVersionRepository
from ..domain.types import FormVersionStatus
from .db_models import (
    MasterFormRecord,
    MasterFormRowRevisionRecord,
    MasterFormVersionRecord,
    MasterFormWorkspaceRecord,
)
from .mappers import (
    as_utc,
    form_domain_to_record,
    form_record_to_domain,
    row_record_to_domain,
    version_domain_to_record,
    version_record_to_domain,
)
from .usage_gateway import SQLFormUsageGateway


async def _invalidate_readers(
    session: AsyncSession, form: MasterFormRecord, version_number: int | None
) -> None:
    from src.modules.data_catalog.infra import SQLAlchemyProjectionRepository

    readers = await SQLFormUsageGateway(session).list_dependent_projects(
        form.organization_id, form.id
    )
    await SQLAlchemyProjectionRepository(session).invalidate_master_form_readers(
        {
            reader.project_id
            for reader in readers
            if version_number is None or reader.version_number in (None, version_number)
        }
    )


class SQLMasterFormRepository(MasterFormRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, form_id: str, *, for_update: bool = False) -> MasterForm | None:
        statement = sa.select(MasterFormRecord).where(
            col(MasterFormRecord.id) == form_id, col(MasterFormRecord.deleted_at).is_(None)
        )
        if for_update:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        record = (await self._session.execute(statement)).scalar_one_or_none()
        return form_record_to_domain(record) if record is not None else None

    async def active_editor(self, form_id: str, now: datetime) -> tuple[str, str] | None:
        workspace = MasterFormWorkspaceRecord
        # Do not fetch potentially large drafts on every heartbeat.
        query = sa.select(col(workspace.user_id), col(workspace.session_id)).where(
            col(workspace.form_id) == form_id, col(workspace.expires_at) > now
        )
        row = (await self._session.execute(query)).one_or_none()
        return (row[0], row[1]) if row else None

    async def _write_workspace(self, form_id: str, user_id: str, **changes: Any) -> None:
        # The caller already holds the parent form lock, including on the first insert.
        model = MasterFormWorkspaceRecord
        result = await self._session.execute(
            sa.update(model)
            .where(col(model.form_id) == form_id, col(model.user_id) == user_id)
            .values(**changes)
        )
        if not result.rowcount:
            self._session.add(model(form_id=form_id, user_id=user_id, **changes))
            await self._session.flush()

    async def set_editor(
        self, form_id: str, user_id: str, session_id: str | None, expires_at: datetime | None
    ) -> None:
        await self._write_workspace(form_id, user_id, session_id=session_id, expires_at=expires_at)

    async def read_scratch(self, form_id: str, user_id: str) -> dict[str, Any] | None:
        model = MasterFormWorkspaceRecord
        return await self._session.scalar(
            sa.select(col(model.scratch)).where(
                col(model.form_id) == form_id, col(model.user_id) == user_id
            )
        )

    async def write_scratch(self, form_id: str, user_id: str, data: dict[str, Any] | None) -> None:
        await self._write_workspace(form_id, user_id, scratch=data)

    async def get_by_name(self, organization_id: str, name: str) -> MasterForm | None:
        statement = sa.select(MasterFormRecord).where(
            col(MasterFormRecord.organization_id) == organization_id,
            col(MasterFormRecord.name) == name.strip(),
            col(MasterFormRecord.deleted_at).is_(None),
        )
        record = (await self._session.execute(statement)).scalars().first()
        return form_record_to_domain(record) if record is not None else None

    async def list_for_organization(
        self,
        organization_id: str | None,
        *,
        search: str | None = None,
        limit: int | None = None,
    ) -> list[MasterForm]:
        statement = sa.select(MasterFormRecord).where(col(MasterFormRecord.deleted_at).is_(None))
        if organization_id is not None:
            statement = statement.where(col(MasterFormRecord.organization_id) == organization_id)
        if search and (term := search.strip()):
            statement = statement.where(
                sa.or_(
                    col(MasterFormRecord.name).icontains(term, autoescape=True),
                    col(MasterFormRecord.description).icontains(term, autoescape=True),
                )
            )
        statement = statement.order_by(
            col(MasterFormRecord.updated_at).desc(), col(MasterFormRecord.name).asc()
        ).limit(limit)
        return [form_record_to_domain(record) for record in await self._session.scalars(statement)]

    async def create(self, form: MasterForm) -> MasterForm:
        record = form_domain_to_record(form)
        self._session.add(record)
        await self._session.flush()
        return form_record_to_domain(record)

    async def update(self, form: MasterForm) -> MasterForm:
        record = await self._session.get(MasterFormRecord, form.id)
        if record is None:
            raise MasterFormNotFoundError(form.id)
        if (
            record.active_version_number != form.active_version_number
            or form.deleted_at is not None
        ):
            await _invalidate_readers(
                self._session, record, None if form.deleted_at else form.active_version_number
            )
        form_domain_to_record(form, record)
        await self._session.flush()
        return form_record_to_domain(record)


class SQLMasterFormVersionRepository(MasterFormVersionRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(
        self, form_id: str, version_number: int, *, for_update: bool = False
    ) -> MasterFormVersion | None:
        return await self._get_matching(
            form_id,
            col(MasterFormVersionRecord.version_number) == version_number,
            for_update=for_update,
        )

    async def get_by_tag(self, form_id: str, version_tag: str) -> MasterFormVersion | None:
        return await self._get_matching(
            form_id, col(MasterFormVersionRecord.version_tag) == version_tag
        )

    async def get_migrating(
        self, form_id: str, *, for_update: bool = False
    ) -> MasterFormVersion | None:
        return await self._get_matching(
            form_id,
            col(MasterFormVersionRecord.status) == FormVersionStatus.MIGRATING.value,
            for_update=for_update,
        )

    async def _get_matching(
        self, form_id: str, condition: sa.ColumnElement[bool], *, for_update: bool = False
    ) -> MasterFormVersion | None:
        statement = (
            sa.select(MasterFormVersionRecord)
            .where(col(MasterFormVersionRecord.form_id) == form_id, condition)
            .order_by(col(MasterFormVersionRecord.version_number).desc())
            .limit(1)
        )
        if for_update:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        record = (await self._session.execute(statement)).scalar_one_or_none()
        return version_record_to_domain(record) if record is not None else None

    async def list_for_form(self, form_id: str) -> list[MasterFormVersion]:
        statement = (
            sa.select(MasterFormVersionRecord)
            .where(col(MasterFormVersionRecord.form_id) == form_id)
            .order_by(col(MasterFormVersionRecord.version_number).desc())
        )
        return [
            version_record_to_domain(record) for record in await self._session.scalars(statement)
        ]

    async def list_current_for_forms(
        self, form_ids: Sequence[str]
    ) -> dict[str, tuple[MasterFormVersion | None, MasterFormVersion | None]]:
        if not form_ids:
            return {}
        statement = (
            sa.select(MasterFormVersionRecord)
            .where(
                col(MasterFormVersionRecord.form_id).in_(form_ids),
                col(MasterFormVersionRecord.status).in_(
                    (FormVersionStatus.ACTIVE.value, FormVersionStatus.MIGRATING.value)
                ),
            )
            .order_by(col(MasterFormVersionRecord.version_number).asc())
        )
        current = {
            (record.form_id, record.status): version_record_to_domain(record)
            for record in await self._session.scalars(statement)
        }
        return {
            form_id: (
                current.get((form_id, FormVersionStatus.ACTIVE.value)),
                current.get((form_id, FormVersionStatus.MIGRATING.value)),
            )
            for form_id in form_ids
        }

    async def create(self, version: MasterFormVersion) -> MasterFormVersion:
        record = version_domain_to_record(version)
        self._session.add(record)
        await self._session.flush()
        return version_record_to_domain(record)

    async def update(self, version: MasterFormVersion) -> MasterFormVersion:
        record = await self._session.get(MasterFormVersionRecord, version.id)
        if record is None:
            raise MasterFormVersionNotFoundError(version.form_id, version.version_number)
        if record.schema_rev != version.schema_rev and version.status == FormVersionStatus.ACTIVE:
            form = await self._session.get(MasterFormRecord, version.form_id)
            if form is not None:
                await _invalidate_readers(self._session, form, version.version_number)
        version_domain_to_record(version, record)
        await self._session.flush()
        return version_record_to_domain(record)

    async def delete(self, version_id: str) -> None:
        await self._session.execute(
            sa.delete(MasterFormVersionRecord).where(col(MasterFormVersionRecord.id) == version_id)
        )
        await self._session.flush()


def _visible_at(version: int | sa.ColumnElement[int]) -> sa.ColumnElement[bool]:
    return sa.and_(
        col(MasterFormRowRevisionRecord.valid_from_ver) <= version,
        sa.or_(
            col(MasterFormRowRevisionRecord.valid_to_ver).is_(None),
            col(MasterFormRowRevisionRecord.valid_to_ver) > version,
        ),
    )


def _new_row_revision(
    row: MasterFormRow, form_id: str, version: int, row_rev: int, user_id: str, now: datetime
) -> MasterFormRowRevisionRecord:
    return MasterFormRowRevisionRecord(
        id=str(uuid4()),
        form_id=form_id,
        row_id=row.row_id,
        valid_from_ver=version,
        sort_key=row.sort_key,
        row_rev=row_rev,
        values_by_field_id=deepcopy(row.values_by_field_id),
        updated_by_user_id=user_id,
        updated_at=now,
    )


class SQLFormRowStorageGateway(FormRowStorageGateway):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _lock_form(self, form_id: str) -> None:
        # Lock the form before reading intervals, including when no row exists yet.
        await self._session.execute(
            sa.select(col(MasterFormRecord.id))
            .where(col(MasterFormRecord.id) == form_id)
            .with_for_update()
        )

    async def list_rows(
        self,
        form_id: str,
        version_number: int,
        *,
        include_deleted: bool = False,
        limit: int | None = None,
    ) -> list[MasterFormRow]:
        statement = (
            sa.select(MasterFormRowRevisionRecord)
            .where(col(MasterFormRowRevisionRecord.form_id) == form_id, _visible_at(version_number))
            .order_by(
                col(MasterFormRowRevisionRecord.sort_key).asc(),
                col(MasterFormRowRevisionRecord.row_id).asc(),
            )
        )
        if not include_deleted:
            statement = statement.where(col(MasterFormRowRevisionRecord.is_deleted).is_(False))
        if limit is not None:
            statement = statement.limit(limit)
        return [row_record_to_domain(record) for record in await self._session.scalars(statement)]

    async def count_rows(self, form_id: str, version_number: int) -> int:
        statement = (
            sa.select(sa.func.count())
            .select_from(MasterFormRowRevisionRecord)
            .where(
                col(MasterFormRowRevisionRecord.form_id) == form_id,
                _visible_at(version_number),
                col(MasterFormRowRevisionRecord.is_deleted).is_(False),
            )
        )
        return (await self._session.execute(statement)).scalar_one()

    async def count_rows_for_forms(self, versions_by_form_id: Mapping[str, int]) -> dict[str, int]:
        if not versions_by_form_id:
            return {}
        requested = (
            sa.values(sa.column("form_id", sa.String), sa.column("version_number", sa.Integer))
            .data(list(versions_by_form_id.items()))
            .cte("requested_versions")
        )
        statement = (
            sa.select(requested.c.form_id, sa.func.count(col(MasterFormRowRevisionRecord.id)))
            .select_from(requested)
            .outerjoin(
                MasterFormRowRevisionRecord,
                sa.and_(
                    col(MasterFormRowRevisionRecord.form_id) == requested.c.form_id,
                    _visible_at(requested.c.version_number),
                    col(MasterFormRowRevisionRecord.is_deleted).is_(False),
                ),
            )
            .group_by(requested.c.form_id)
        )
        return dict((await self._session.execute(statement)).tuples().all())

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
    ) -> list[MasterFormRow]:
        await self._lock_form(form_id)
        statement = (
            sa.select(MasterFormRowRevisionRecord)
            .where(col(MasterFormRowRevisionRecord.form_id) == form_id, _visible_at(version_number))
            .execution_options(populate_existing=True)
        )
        current = {record.row_id: record for record in await self._session.scalars(statement)}
        active = {row_id: record for row_id, record in current.items() if not record.is_deleted}
        conflicts = {
            row_id
            for row_id, expected in expected_row_revs.items()
            if row_id not in active or active[row_id].row_rev != expected
        }
        conflicts.update(
            row.row_id
            for row in upserts
            if row.row_id in active and expected_row_revs.get(row.row_id) is None
        )
        if conflicts:
            raise MasterFormConcurrencyConflictError(
                "One or more rows were modified by another user",
                conflicting_row_ids=tuple(sorted(conflicts)),
            )

        now = as_utc(now)
        deletions = [
            active[row_id] for row_id in dict.fromkeys(deleted_row_ids) if row_id in active
        ]
        earlier_row_ids: set[str] = set()
        if any(record.valid_from_ver == version_number for record in deletions):
            earlier = sa.select(col(MasterFormRowRevisionRecord.row_id)).where(
                col(MasterFormRowRevisionRecord.form_id) == form_id,
                col(MasterFormRowRevisionRecord.valid_from_ver) < version_number,
                col(MasterFormRowRevisionRecord.valid_to_ver) == version_number,
            )
            earlier_row_ids = set(await self._session.scalars(earlier))
        for record in deletions:
            if record.valid_from_ver < version_number:
                record.valid_to_ver = version_number
                del current[record.row_id]
            elif record.row_id in earlier_row_ids:
                record.is_deleted = True
                record.row_rev += 1
                record.updated_at = now
                record.updated_by_user_id = updated_by_user_id
            else:
                await self._session.delete(record)
                del current[record.row_id]

        new_records = []
        for row in upserts:
            record = current.get(row.row_id)
            if record is not None and record.valid_from_ver == version_number:
                record.sort_key = row.sort_key
                record.values_by_field_id = deepcopy(row.values_by_field_id)
                record.is_deleted = False
                record.row_rev += 1
                record.updated_at = now
                record.updated_by_user_id = updated_by_user_id
                continue

            row_rev = 1
            if record is not None:
                record.valid_to_ver = version_number
                if not record.is_deleted:
                    row_rev = record.row_rev + 1
            new_records.append(
                _new_row_revision(row, form_id, version_number, row_rev, updated_by_user_id, now)
            )
        await self._session.flush()
        self._session.add_all(new_records)
        await self._session.flush()
        return await self.list_rows(form_id, version_number)

    async def replace_all_rows_for_version(
        self,
        form_id: str,
        version_number: int,
        *,
        rows: Sequence[MasterFormRow],
        updated_by_user_id: str,
        now: datetime,
    ) -> list[MasterFormRow]:
        await self._lock_form(form_id)
        await self._session.execute(
            sa.update(MasterFormRowRevisionRecord)
            .where(
                col(MasterFormRowRevisionRecord.form_id) == form_id,
                col(MasterFormRowRevisionRecord.valid_from_ver) < version_number,
                _visible_at(version_number),
            )
            .values(valid_to_ver=version_number)
        )
        await self._delete_revisions_starting_at(form_id, version_number)
        await self._session.flush()

        now = as_utc(now)
        self._session.add_all(
            _new_row_revision(row, form_id, version_number, row.row_rev, updated_by_user_id, now)
            for row in rows
        )
        await self._session.flush()
        return await self.list_rows(form_id, version_number)

    async def discard_draft_revisions(self, form_id: str, draft_version_number: int) -> None:
        await self._lock_form(form_id)
        await self._delete_revisions_starting_at(form_id, draft_version_number)
        await self._session.execute(
            sa.update(MasterFormRowRevisionRecord)
            .where(
                col(MasterFormRowRevisionRecord.form_id) == form_id,
                col(MasterFormRowRevisionRecord.valid_to_ver) == draft_version_number,
            )
            .values(valid_to_ver=None)
        )
        await self._session.flush()

    async def _delete_revisions_starting_at(self, form_id: str, version: int) -> None:
        await self._session.execute(
            sa.delete(MasterFormRowRevisionRecord).where(
                col(MasterFormRowRevisionRecord.form_id) == form_id,
                col(MasterFormRowRevisionRecord.valid_from_ver) == version,
            )
        )
