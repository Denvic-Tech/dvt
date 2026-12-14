from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from math import isfinite
from typing import Any

from ...domain import (
    FormLimitsGateway,
    FormRowsSnapshot,
    FormRowStorageGateway,
    FormSchemaSnapshot,
    FormVersionStatus,
    MasterFormActor,
    MasterFormConcurrencyConflictError,
    MasterFormRepository,
    MasterFormRow,
    MasterFormRowValidationError,
    MasterFormVersionRepository,
    RowBatchPatch,
    RowReorderInput,
    RowUpsertInput,
)
from ...domain.policies import SortKeyPolicy, validate_rows
from ..exceptions import MasterFormRowPositionError
from ._shared import (
    check_revision,
    check_row_limit,
    get_editable_version,
    get_form,
    get_version,
    make_row,
    row_order,
    rows_snapshot,
    save_data_revision,
)


def _check_row_revisions(original: dict[str, MasterFormRow], patch: RowBatchPatch) -> set[str]:
    conflicts = set()
    deleted_ids = {item.row_id for item in patch.deletes}
    for item in (*patch.deletes, *patch.upserts, *patch.reorders):
        if item.row_id is None:
            if item.expected_row_rev is not None:
                raise MasterFormConcurrencyConflictError(
                    "A new row cannot have an expected revision", expected_rev=item.expected_row_rev
                )
            continue
        previous = original.get(item.row_id)
        if previous is None or (
            item.expected_row_rev is not None and previous.row_rev != item.expected_row_rev
        ):
            conflicts.add(item.row_id)
    conflicts.update(
        item.row_id for item in (*patch.upserts, *patch.reorders) if item.row_id in deleted_ids
    )
    if conflicts:
        raise MasterFormConcurrencyConflictError(conflicting_row_ids=tuple(sorted(conflicts)))
    return deleted_ids


def _position_row(
    rows: dict[str, MasterFormRow], row_id: str, position: RowReorderInput | RowUpsertInput
) -> None:
    after = position.after_row_id
    before = position.before_row_id
    if position.sort_key is not None:
        if not isfinite(position.sort_key) or after is not None or before is not None:
            raise MasterFormRowPositionError("A finite sort key or neighboring rows are required")
        rows[row_id] = replace(rows[row_id], sort_key=position.sort_key)
        return
    if after is None and before is None:
        return

    ordered = sorted((row for row in rows.values() if row.row_id != row_id), key=row_order)
    indices = {row.row_id: index for index, row in enumerate(ordered)}
    if (after is not None and after not in indices) or (
        before is not None and before not in indices
    ):
        raise MasterFormRowPositionError("The neighboring row was not found")
    if after is not None:
        offset = indices[after] + 1
        if before is not None and offset > indices[before]:
            raise MasterFormRowPositionError("The neighboring rows are in reverse order")
    else:
        offset = indices[before]

    def between() -> tuple[float, bool]:
        prev_key = ordered[offset - 1].sort_key if offset else None
        next_key = ordered[offset].sort_key if offset < len(ordered) else None
        key, needs_rebalance = SortKeyPolicy.between(prev_key, next_key)
        return key, (
            needs_rebalance
            or not isfinite(key)
            or (prev_key is not None and key <= prev_key)
            or (next_key is not None and key >= next_key)
        )

    key, needs_rebalance = between()
    if needs_rebalance:
        ordered.insert(offset, rows[row_id])
        for row, sort_key in zip(ordered, SortKeyPolicy.rebalance(len(ordered)), strict=True):
            rows[row.row_id] = replace(row, sort_key=sort_key)
    else:
        rows[row_id] = replace(rows[row_id], sort_key=key)


def _validate_row_batch(
    schema: FormSchemaSnapshot, rows: list[MasterFormRow], edited: set[str], *, migrating: bool
) -> list[dict[str, Any]]:
    canonical, issues = validate_rows(
        schema, [(row.row_id, row.values_by_field_id) for row in rows], apply_defaults=True
    )
    if migrating:
        # A row with a cell error does not reserve its draft unique key.
        invalid_indices = {
            issue.row_index for issue in issues if issue.code != "DUPLICATE_UNIQUE_KEY"
        }
        keys_by_index = {
            index: tuple(values[field_id] for field_id in schema.unique_key_field_ids)
            for index, values in enumerate(canonical)
            if schema.unique_key_field_ids and index not in invalid_indices
        }
        key_counts = Counter(keys_by_index.values())
        issues = [
            issue
            for issue in issues
            if issue.row_id in edited
            and (
                issue.code != "DUPLICATE_UNIQUE_KEY"
                or key_counts[keys_by_index.get(issue.row_index)] > 1
            )
        ]
    if issues:
        raise MasterFormRowValidationError(issues)
    return canonical


class GetFormRows:
    def __init__(
        self,
        form_repo: MasterFormRepository,
        version_repo: MasterFormVersionRepository,
        row_storage: FormRowStorageGateway,
    ) -> None:
        self._forms = form_repo
        self._versions = version_repo
        self._rows = row_storage

    async def execute(
        self,
        actor: MasterFormActor,
        form_id: str,
        version_number: int | None = None,
        *,
        include_migrating: bool = False,
        limit: int | None = None,
    ) -> FormRowsSnapshot:
        form = await get_form(self._forms, actor, form_id)
        if version_number is None and include_migrating:
            draft = await self._versions.get_migrating(form.id)
            if draft is not None:
                version_number = draft.version_number
        version = await get_version(self._versions, form, version_number)
        rows = await self._rows.list_rows(form.id, version.version_number, limit=limit)
        return rows_snapshot(form, version, rows)


class CommitRowBatch:
    def __init__(
        self,
        form_repo: MasterFormRepository,
        version_repo: MasterFormVersionRepository,
        row_storage: FormRowStorageGateway,
        limits_gateway: FormLimitsGateway,
    ) -> None:
        self._forms = form_repo
        self._versions = version_repo
        self._rows = row_storage
        self._limits = limits_gateway

    async def execute(
        self,
        actor: MasterFormActor,
        form_id: str,
        patch: RowBatchPatch,
        target_version_number: int | None = None,
    ) -> FormRowsSnapshot:
        form = await get_form(self._forms, actor, form_id, for_update=True)
        version = await get_editable_version(self._versions, form, target_version_number)
        check_revision(patch.expected_data_rev, version.data_rev, subject="form data")
        current = await self._rows.list_rows(form.id, version.version_number)
        original = {row.row_id: row for row in current}
        deleted = _check_row_revisions(original, patch)
        rows = {row_id: row for row_id, row in original.items() if row_id not in deleted}
        now = datetime.now(UTC)
        edited: set[str] = set()
        last_key = max((row.sort_key for row in rows.values()), default=0.0)
        for item in patch.upserts:
            if item.row_id is None:
                key, _ = SortKeyPolicy.between(last_key, None)
                if not isfinite(key) or key <= last_key:
                    ordered = sorted(rows.values(), key=row_order)
                    for row, sort_key in zip(
                        ordered, SortKeyPolicy.rebalance(len(rows)), strict=True
                    ):
                        rows[row.row_id] = replace(row, sort_key=sort_key)
                    key = SortKeyPolicy.initial_keys(len(rows) + 1)[-1]
                last_key = key
                row = make_row(
                    form, version, actor, now, sort_key=key, values=dict(item.values_by_field_id)
                )
            else:
                previous = rows[item.row_id]
                row = replace(
                    previous,
                    values_by_field_id=previous.values_by_field_id | item.values_by_field_id,
                )
            rows[row.row_id] = row
            edited.add(row.row_id)
            _position_row(rows, row.row_id, item)
            last_key = max(last_key, rows[row.row_id].sort_key)
        for item in patch.reorders:
            _position_row(rows, item.row_id, item)

        await check_row_limit(self._limits, len(rows))
        ordered = sorted(rows.values(), key=row_order)
        canonical = _validate_row_batch(
            version.schema_snapshot,
            ordered,
            edited,
            migrating=version.status is FormVersionStatus.MIGRATING,
        )
        mutations = []
        for current_row, values in zip(ordered, canonical, strict=True):
            previous = original.get(current_row.row_id)
            row = (
                replace(current_row, values_by_field_id=values)
                if current_row.row_id in edited
                else current_row
            )
            if row != previous:
                mutations.append(
                    make_row(
                        form,
                        version,
                        actor,
                        now,
                        sort_key=row.sort_key,
                        values=row.values_by_field_id,
                        row_id=row.row_id,
                        row_rev=1 if previous is None else previous.row_rev + 1,
                    )
                )
        affected = deleted | {row.row_id for row in mutations}
        saved = await self._rows.save_version_mutations(
            form.id,
            version.version_number,
            upserts=mutations,
            deleted_row_ids=tuple(sorted(deleted)),
            expected_row_revs={
                row_id: original[row_id].row_rev for row_id in affected & original.keys()
            },
            updated_by_user_id=actor.user_id,
            now=now,
        )
        form, version = await save_data_revision(self._forms, self._versions, form, version, now)
        return rows_snapshot(form, version, saved)
