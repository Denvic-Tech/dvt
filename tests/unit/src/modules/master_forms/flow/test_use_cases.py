from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest

from src.modules.master_forms.domain import (
    DependentProjectUsage,
    ExcelImportMode,
    ExcelParsedSheet,
    FieldKind,
    FieldSpec,
    FormExcelGateway,
    FormLimitsGateway,
    FormRowStorageGateway,
    FormSchemaSnapshot,
    FormUsageGateway,
    FormVersionStatus,
    MasterFormAccessDeniedError,
    MasterFormActor,
    MasterFormConcurrencyConflictError,
    MasterFormDraftStateError,
    MasterFormDuplicateNameError,
    MasterFormDuplicateTagError,
    MasterFormInUseError,
    MasterFormLimitExceededError,
    MasterFormRepository,
    MasterFormRow,
    MasterFormRowValidationError,
    MasterFormSchemaInvalidError,
    MasterFormsLimits,
    MasterFormVersionRepository,
    RowBatchPatch,
    RowDeleteInput,
    RowReorderInput,
    RowUpsertInput,
    SchemaChangeKind,
    VersionRestoreMode,
)
from src.modules.master_forms.flow import (
    CommitExcelImport,
    CommitRowBatch,
    CreateMasterForm,
    DeleteMasterForm,
    DiscardFormDraft,
    ExportFormExcel,
    GetFormRows,
    GetMasterForm,
    ListFormVersions,
    ListMasterForms,
    PreviewExcelImport,
    PublishFormDraft,
    RestoreFormVersion,
    SaveFormSchema,
    UpdateMasterFormMeta,
    UpdateVersionTag,
    require_actor_org,
)

ACTOR = MasterFormActor("user", "org", can_view_projects=True)
ID_FIELD = FieldSpec("key", "ID", FieldKind.INT, nullable=False)
VALUE_FIELD = FieldSpec("value", "Value", FieldKind.STRING)
SCHEMA = FormSchemaSnapshot((ID_FIELD, VALUE_FIELD), ("key",))


@pytest.fixture
def app():
    forms = create_autospec(MasterFormRepository, instance=True)
    forms.active_editor.return_value = None
    versions = create_autospec(MasterFormVersionRepository, instance=True)
    rows = create_autospec(FormRowStorageGateway, instance=True)
    usage = create_autospec(FormUsageGateway, instance=True)
    limits = create_autospec(FormLimitsGateway, instance=True)
    excel = create_autospec(FormExcelGateway, instance=True)
    limits.get_limits.return_value = MasterFormsLimits()
    usage.list_dependent_projects.return_value = []
    usage.count_reader_projects_for_forms.return_value = {}
    forms_by_id = {}
    versions_by_key = {}
    row_snapshots = {}

    def save_form(form):
        forms_by_id[form.id] = form
        return form

    def list_forms(org_id, **kwargs):
        return [
            form
            for form in forms_by_id.values()
            if form.organization_id == org_id and form.deleted_at is None
        ]

    def save_version(version):
        versions_by_key[version.form_id, version.version_number] = version
        return version

    def list_versions(form_id):
        return [version for (owner, _), version in versions_by_key.items() if owner == form_id]

    def find_version(form_id, status):
        return next((v for v in list_versions(form_id) if v.status == status), None)

    def delete_version(version_id):
        key = next(key for key, version in versions_by_key.items() if version.id == version_id)
        del versions_by_key[key]

    def list_rows(form_id, version_number, **kwargs):
        source = max(
            (
                number
                for owner, number in row_snapshots
                if owner == form_id and number <= version_number
            ),
            default=0,
        )
        return list(row_snapshots.get((form_id, source), ()))

    def mutate_rows(
        form_id, version_number, *, upserts, deleted_row_ids, expected_row_revs, **kwargs
    ):
        current = {row.row_id: row for row in list_rows(form_id, version_number)}
        for row_id, rev in expected_row_revs.items():
            assert current[row_id].row_rev == rev
        for row_id in deleted_row_ids:
            current.pop(row_id)
        for row in upserts:
            assert row.row_id not in current or row.row_id in expected_row_revs
            current[row.row_id] = row
        row_snapshots[form_id, version_number] = list(current.values())
        return list_rows(form_id, version_number)

    def replace_rows(form_id, version_number, *, rows, **kwargs):
        row_snapshots[form_id, version_number] = list(rows)
        return list_rows(form_id, version_number)

    forms.create.side_effect = forms.update.side_effect = save_form
    forms.get.side_effect = lambda form_id, **kwargs: forms_by_id.get(form_id)
    forms.get_by_name.side_effect = lambda org, name: next(
        (form for form in list_forms(org) if form.name == name), None
    )
    forms.list_for_organization.side_effect = list_forms
    versions.create.side_effect = versions.update.side_effect = save_version
    versions.get.side_effect = lambda form_id, number, **kwargs: versions_by_key.get(
        (form_id, number)
    )
    versions.get_migrating.side_effect = lambda form_id, **kwargs: find_version(
        form_id, FormVersionStatus.MIGRATING
    )
    versions.get_by_tag.side_effect = lambda form_id, tag: next(
        (version for version in list_versions(form_id) if version.version_tag == tag), None
    )
    versions.list_for_form.side_effect = list_versions
    versions.list_current_for_forms.side_effect = lambda form_ids: {
        form_id: (
            find_version(form_id, FormVersionStatus.ACTIVE),
            find_version(form_id, FormVersionStatus.MIGRATING),
        )
        for form_id in form_ids
    }
    versions.delete.side_effect = delete_version
    rows.list_rows.side_effect = list_rows
    rows.count_rows.side_effect = lambda form_id, number: len(list_rows(form_id, number))
    rows.count_rows_for_forms.side_effect = lambda number_by_form: {
        form_id: len(list_rows(form_id, number)) for form_id, number in number_by_form.items()
    }
    rows.save_version_mutations.side_effect = mutate_rows
    rows.replace_all_rows_for_version.side_effect = replace_rows
    rows.discard_draft_revisions.side_effect = lambda form_id, number: row_snapshots.pop(
        (form_id, number), None
    )
    return SimpleNamespace(
        forms=forms,
        versions=versions,
        rows=rows,
        usage=usage,
        limits=limits,
        excel=excel,
        snapshots=row_snapshots,
    )


async def _create(app, *, schema=SCHEMA, tag=None):
    return (
        await CreateMasterForm(app.forms, app.versions).execute(
            ACTOR,
            "  Inventory ",
            schema=schema,
            version_tag=tag,
        )
    ).form.id


def _row(form_id, row_id, key, value, *, sort_key=1024.0, rev=1):
    return MasterFormRow(
        row_id,
        form_id,
        sort_key,
        rev,
        1,
        None,
        False,
        {"key": key, "value": value},
        ACTOR.user_id,
        datetime.now(UTC),
    )


async def test_create_clone_and_organization_access(app):
    creator = CreateMasterForm(app.forms, app.versions)
    form_id = await _create(app, tag="  initial ")
    clone = await creator.execute(ACTOR, "Copy", clone_from_form_id=form_id)
    cloned_schema = clone.active_version.schema_snapshot
    assert cloned_schema.fields[0].name == "ID"
    assert cloned_schema.fields[0].field_id != ID_FIELD.field_id
    assert cloned_schema.unique_key_field_ids == (cloned_schema.fields[0].field_id,)
    assert clone.row_count == 0
    blank = await creator.execute(ACTOR, "Untitled")
    assert blank.active_version.schema_snapshot.fields[0].kind == FieldKind.STRING

    other = MasterFormActor("other", "other-org")
    with pytest.raises(MasterFormAccessDeniedError):
        await creator.execute(other, "Copy", clone_from_form_id=form_id)
    with pytest.raises(MasterFormAccessDeniedError):
        require_actor_org(ACTOR, "other-org")
    assert require_actor_org(MasterFormActor("admin", None, has_global_access=True), "org") == "org"
    with pytest.raises(MasterFormDuplicateNameError):
        await creator.execute(ACTOR, " Inventory ")


async def test_metadata_counts_and_dependency_guard(app):
    form_id = await _create(app)
    app.snapshots[form_id, 1] = [_row(form_id, "r1", 1, "one")]
    app.usage.count_reader_projects_for_forms.return_value = {form_id: 3}
    listed = await ListMasterForms(app.forms, app.versions, app.rows, app.usage).execute(ACTOR)
    assert [
        (summary.form.id, summary.row_count, summary.reader_project_count) for summary in listed
    ] == [(form_id, 1, 3)]
    app.versions.list_current_for_forms.assert_awaited_once_with([form_id])
    app.rows.count_rows_for_forms.assert_awaited_once_with({form_id: 1})

    update = UpdateMasterFormMeta(app.forms)
    await update.execute(ACTOR, form_id, " New name ", "Description")
    changed = await update.execute(ACTOR, form_id, description=None)
    assert (changed.name, changed.description) == ("New name", None)
    own = DependentProjectUsage("a", "A", "n1", "Reader", ACTOR.user_id)
    app.usage.list_dependent_projects.return_value = [
        own,
        replace(own, node_ui_id="n2", version_number=2),
        replace(own, project_id="b", owner_user_id="private"),
        replace(own, project_id="c", owner_user_id="private"),
    ]
    details = await GetMasterForm(app.forms, app.versions, app.rows, app.usage).execute(
        ACTOR, form_id
    )
    assert (details.row_count, details.reader_project_count) == (1, 3)
    assert [(item.project_id, item.version_number) for item in details.readers] == [
        ("a", None),
        ("a", 2),
    ]

    usage = DependentProjectUsage("p", "Project", "n", "Read a form", "u")
    app.usage.list_dependent_projects.return_value = [usage]
    delete = DeleteMasterForm(app.forms, app.usage)
    with pytest.raises(MasterFormInUseError) as error:
        await delete.execute(ACTOR, form_id)
    assert error.value.usages == (usage,)
    app.usage.list_dependent_projects.return_value = []
    await delete.execute(ACTOR, form_id)
    assert (await app.forms.get(form_id)).deleted_at is not None


async def test_schema_changes_in_place_and_defaulted_successor(app):
    form_id = await _create(app, tag="initial")
    app.snapshots[form_id, 1] = [_row(form_id, "r1", 1, "one")]
    save = SaveFormSchema(app.forms, app.versions, app.rows)
    with pytest.raises(MasterFormConcurrencyConflictError):
        await save.execute(ACTOR, form_id, SCHEMA, expected_schema_rev=0)
    same = await save.execute(ACTOR, form_id, SCHEMA, version_tag="  ")
    assert same.change_kind == SchemaChangeKind.NONE
    assert same.version.version_tag is None
    invalid = replace(
        SCHEMA, fields=(ID_FIELD, replace(VALUE_FIELD, type_params={"max_length": 1}))
    )
    with pytest.raises(MasterFormRowValidationError):
        await save.execute(ACTOR, form_id, invalid)
    revised = replace(SCHEMA, fields=(ID_FIELD, replace(VALUE_FIELD, description="New help text")))
    outcome = await save.execute(ACTOR, form_id, revised)
    assert (outcome.change_kind, outcome.version.schema_rev) == (SchemaChangeKind.IN_PLACE, 2)

    default_field = FieldSpec(
        "amount", "Amount", FieldKind.INT, nullable=False, has_default=True, default_value="15"
    )
    successor = await save.execute(
        ACTOR, form_id, replace(revised, fields=(*revised.fields, default_field))
    )
    assert successor.version.status is FormVersionStatus.ACTIVE
    assert successor.active_version_number == 2
    app.rows.replace_all_rows_for_version.assert_not_awaited()
    app.rows.save_version_mutations.assert_not_awaited()
    read = GetFormRows(app.forms, app.versions, app.rows)
    assert (await read.execute(ACTOR, form_id)).rows[0].values_by_field_id["amount"] == 15
    assert "amount" not in (await read.execute(ACTOR, form_id, 1)).rows[0].values_by_field_id


async def test_draft_repairs_partial_data_then_publishes(app):
    form_id = await _create(app, tag="first")
    app.snapshots[form_id, 1] = [
        _row(form_id, "r1", 1, "bad"),
        _row(form_id, "r2", 2, "bad", sort_key=2048),
        _row(form_id, "r3", 3, "30", sort_key=3072),
    ]
    save = SaveFormSchema(app.forms, app.versions, app.rows)
    revised = replace(
        SCHEMA, fields=(ID_FIELD, replace(VALUE_FIELD, kind=FieldKind.INT, nullable=False))
    )
    draft = await save.execute(ACTOR, form_id, revised, "draft")
    assert (draft.active_version_number, draft.valid_row_count, draft.invalid_row_count) == (
        1,
        1,
        2,
    )
    read = GetFormRows(app.forms, app.versions, app.rows)
    assert (await read.execute(ACTOR, form_id)).version.version_number == 1
    assert {
        issue.row_id
        for issue in (await read.execute(ACTOR, form_id, include_migrating=True)).issues
    } == {"r1", "r2"}
    with pytest.raises(MasterFormDraftStateError):
        await save.execute(ACTOR, form_id, SCHEMA)

    commit = CommitRowBatch(app.forms, app.versions, app.rows, app.limits)
    with pytest.raises(MasterFormDraftStateError):
        await commit.execute(ACTOR, form_id, RowBatchPatch())
    with pytest.raises(MasterFormRowValidationError):
        await commit.execute(
            ACTOR,
            form_id,
            RowBatchPatch(upserts=(RowUpsertInput("r1", {"key": 3, "value": "10"}),)),
            2,
        )
    fixed = await commit.execute(
        ACTOR,
        form_id,
        RowBatchPatch(upserts=(RowUpsertInput("r1", {"value": "10"}, expected_row_rev=1),)),
        2,
    )
    assert {issue.row_id for issue in fixed.issues} == {"r2"}
    assert fixed.rows[0].values_by_field_id["value"] == 10

    publish = PublishFormDraft(app.forms, app.versions, app.rows)
    with pytest.raises(MasterFormRowValidationError):
        await publish.execute(ACTOR, form_id)
    await commit.execute(ACTOR, form_id, RowBatchPatch(deletes=(RowDeleteInput("r2", 1),)), 2)
    with pytest.raises(MasterFormDuplicateTagError):
        await publish.execute(ACTOR, form_id, version_tag="first")
    published = await publish.execute(ACTOR, form_id)
    history = await ListFormVersions(app.forms, app.versions).execute(ACTOR, form_id)
    assert published.data_rev == 4
    assert [version.status for version in history] == [
        FormVersionStatus.LOCKED,
        FormVersionStatus.ACTIVE,
    ]
    assert len((await read.execute(ACTOR, form_id, 1)).rows) == 3
    assert len((await read.execute(ACTOR, form_id)).rows) == 2
    assert (await read.execute(ACTOR, form_id)).rows[1].values_by_field_id["value"] == 30


async def test_discard_publish_empty_and_restore_historical_rows(app):
    form_id = await _create(app, tag="first")
    original = _row(form_id, "r1", 1, "bad", rev=5)
    app.snapshots[form_id, 1] = [original]
    save = SaveFormSchema(app.forms, app.versions, app.rows)
    revised = replace(SCHEMA, fields=(ID_FIELD, replace(VALUE_FIELD, kind=FieldKind.INT)))
    draft = await save.execute(ACTOR, form_id, revised)
    await DiscardFormDraft(app.forms, app.versions, app.rows).execute(ACTOR, form_id)
    app.rows.discard_draft_revisions.assert_awaited_once_with(form_id, draft.version.version_number)
    assert (await app.forms.get(form_id)).latest_version_number == 1
    assert (await save.execute(ACTOR, form_id, revised)).version.version_number == 2

    await PublishFormDraft(app.forms, app.versions, app.rows).execute(
        ACTOR, form_id, start_empty=True
    )
    restore = RestoreFormVersion(app.forms, app.versions, app.rows)
    outcome = await restore.execute(
        ACTOR, form_id, 1, VersionRestoreMode.RESTORE_VERSION_ROWS, " restored "
    )
    assert (
        outcome.version.version_number,
        outcome.version.based_on_version_number,
        outcome.valid_row_count,
    ) == (3, 1, 1)
    read = GetFormRows(app.forms, app.versions, app.rows)
    restored = await read.execute(ACTOR, form_id)
    assert [(row.row_id, row.valid_from_ver, row.row_rev) for row in restored.rows] == [
        ("r1", 3, 1)
    ]
    assert (await read.execute(ACTOR, form_id, 2)).rows == ()
    kept = await restore.execute(ACTOR, form_id, 2, VersionRestoreMode.KEEP_CURRENT_ROWS)
    assert (kept.version.status, kept.active_version_number, kept.invalid_row_count) == (
        FormVersionStatus.MIGRATING,
        3,
        1,
    )
    tag = UpdateVersionTag(app.forms, app.versions)
    with pytest.raises(MasterFormDuplicateTagError):
        await tag.execute(ACTOR, form_id, 3, "first")
    assert (await tag.execute(ACTOR, form_id, 3, "   ")).version_tag is None


async def test_row_batch_rebalances_and_applies_revision_checks(app):
    form_id = await _create(app)
    app.snapshots[form_id, 1] = [
        _row(form_id, "a", 1, "A", sort_key=1.0, rev=2),
        _row(form_id, "b", 2, "B", sort_key=1.0 + 1e-8, rev=3),
        _row(form_id, "c", 3, "C", sort_key=2.0),
    ]
    commit = CommitRowBatch(app.forms, app.versions, app.rows, app.limits)
    for patch in (
        RowBatchPatch(upserts=(RowUpsertInput("a", {"value": "stale"}, 1),)),
        RowBatchPatch(deletes=(RowDeleteInput("b", 1),)),
        RowBatchPatch(reorders=(RowReorderInput("b", 1, after_row_id="a"),)),
        RowBatchPatch(expected_data_rev=0),
    ):
        with pytest.raises(MasterFormConcurrencyConflictError):
            await commit.execute(ACTOR, form_id, patch)
    app.rows.save_version_mutations.assert_not_awaited()

    patch = RowBatchPatch(reorders=(RowReorderInput("c", 1, after_row_id="a", before_row_id="b"),))
    result = await commit.execute(ACTOR, form_id, patch)
    assert [(row.row_id, row.sort_key) for row in result.rows] == [
        ("a", 1024),
        ("c", 2048),
        ("b", 3072),
    ]
    assert app.rows.save_version_mutations.await_args.kwargs["expected_row_revs"] == {
        "a": 2,
        "b": 3,
        "c": 1,
    }


async def test_active_row_batch_validates_unchanged_rows_and_limit(app):
    form_id = await _create(app)
    app.snapshots[form_id, 1] = [_row(form_id, "a", "bad", "A")]
    commit = CommitRowBatch(app.forms, app.versions, app.rows, app.limits)
    patch = RowBatchPatch(upserts=(RowUpsertInput(None, {"key": 2, "value": "B"}),))
    with pytest.raises(MasterFormRowValidationError) as error:
        await commit.execute(ACTOR, form_id, patch)
    assert [issue.row_id for issue in error.value.issues] == ["a"]
    app.limits.get_limits.return_value = MasterFormsLimits(max_rows_per_form=1)
    with pytest.raises(MasterFormLimitExceededError):
        await commit.execute(ACTOR, form_id, patch)
    assert not app.rows.save_version_mutations.await_count


async def test_preview_excel_chooses_exact_headers_and_reports_staged_issues(app):
    form_id = await _create(app)
    app.snapshots[form_id, 1] = [_row(form_id, "a", 1, "old")]
    app.excel.parse_workbook.return_value = ExcelParsedSheet(
        ("Sheet",),
        "Sheet",
        (" id ", "ID", "Notes"),
        (
            {" id ": 99, "ID": "01", "Notes": "new"},
            {" id ": 98, "ID": "not-a-number", "Notes": "other"},
        ),
    )
    preview = PreviewExcelImport(app.forms, app.versions, app.rows, app.excel, app.limits)
    result = await preview.execute(
        ACTOR, form_id, b"xlsx", ExcelImportMode.UPSERT_BY_KEY, column_mapping={"Notes": "value"}
    )
    assert result.column_mapping == {"ID": "key", "Notes": "value"}
    assert result.unmapped_headers == (" id ",)
    assert result.rows[0].matched_row_id == "a"
    assert result.rows[0].raw_values_by_field_id == {"key": "01", "value": "new"}
    assert result.rows[0].canonical_values_by_field_id == {"key": 1, "value": "new"}
    assert [(issue.row_index, issue.code) for issue in result.issues] == [(1, "INVALID_TYPE")]
    assert result.expected_data_rev == 1


async def test_excel_replace_append_and_upsert(app):
    form_id = await _create(app)
    commit = CommitExcelImport(app.forms, app.versions, app.rows, app.limits)
    initial = await commit.execute(
        ACTOR, form_id, ExcelImportMode.REPLACE, [{"key": "1", "value": "first"}, {"key": 2}], 1
    )
    first_id = initial.rows[0].row_id
    assert [row.sort_key for row in initial.rows] == [1024, 2048]
    assert initial.version.data_rev == 2

    with pytest.raises(MasterFormConcurrencyConflictError):
        await commit.execute(ACTOR, form_id, ExcelImportMode.APPEND, [{"key": 3}], 1)
    with pytest.raises(MasterFormRowValidationError):
        await commit.execute(ACTOR, form_id, ExcelImportMode.APPEND, [{"key": "01"}], 2)
    with pytest.raises(MasterFormRowValidationError):
        await commit.execute(
            ACTOR, form_id, ExcelImportMode.UPSERT_BY_KEY, [{"key": "01"}, {"key": 1}], 2
        )
    app.rows.save_version_mutations.assert_not_awaited()

    result = await commit.execute(
        ACTOR,
        form_id,
        ExcelImportMode.UPSERT_BY_KEY,
        [{"key": "01", "value": "updated"}, {"key": "3"}],
        2,
    )
    assert result.rows[0].row_id == first_id
    assert result.rows[0].row_rev == 2
    assert result.rows[0].values_by_field_id["value"] == "updated"
    assert [row.sort_key for row in result.rows] == [1024, 2048, 3072]
    assert [row.values_by_field_id["key"] for row in result.rows] == [1, 2, 3]


async def test_excel_append_rebalances_keys_beyond_float_spacing(app):
    form_id = await _create(app)
    app.snapshots[form_id, 1] = [_row(form_id, "old", 1, "first", sort_key=1e20, rev=3)]
    commit = CommitExcelImport(app.forms, app.versions, app.rows, app.limits)

    result = await commit.execute(ACTOR, form_id, ExcelImportMode.APPEND, [{"key": 2}])

    assert [row.sort_key for row in result.rows] == [1024, 2048]
    assert (result.rows[0].row_id, result.rows[0].row_rev) == ("old", 4)
    assert app.rows.save_version_mutations.await_args.kwargs["expected_row_revs"] == {"old": 3}


async def test_excel_requires_key_checks_upload_size_and_exports_template(app):
    form_id = await _create(app, schema=replace(SCHEMA, unique_key_field_ids=()))
    preview = PreviewExcelImport(app.forms, app.versions, app.rows, app.excel, app.limits)
    with pytest.raises(MasterFormSchemaInvalidError):
        await preview.execute(ACTOR, form_id, b"xlsx", ExcelImportMode.UPSERT_BY_KEY)
    app.limits.get_limits.return_value = MasterFormsLimits(max_excel_upload_mb=0)
    with pytest.raises(MasterFormLimitExceededError):
        await preview.execute(ACTOR, form_id, b"xlsx", ExcelImportMode.REPLACE)
    app.excel.parse_workbook.assert_not_called()

    app.excel.export_workbook.return_value = b"template"
    result = await ExportFormExcel(app.forms, app.versions, app.rows, app.excel).execute(
        ACTOR, form_id, template_only=True
    )
    assert result == ("Inventory-v1-template.xlsx", b"template")
    assert app.excel.export_workbook.call_args.args[2] == []
    app.rows.list_rows.assert_not_awaited()


async def test_instant_preview_detects_colliding_offsets_and_freezes_previous_version(app):
    form_id = await _create(app)
    app.snapshots[form_id, 1] = [
        _row(form_id, "r1", 1, "2026-01-05T00:30:00+03:00"),
        _row(form_id, "r2", 2, "2026-01-04T21:30:00Z", sort_key=2048),
        _row(form_id, "r3", 3, "2026-01-05T00:30:00", sort_key=3072),
    ]
    save = SaveFormSchema(app.forms, app.versions, app.rows)
    instant = replace(
        VALUE_FIELD, kind=FieldKind.DATETIME, type_params={"time_semantics": "instant_v1"}
    )
    schema = FormSchemaSnapshot((ID_FIELD, instant), ("value",))
    preview = await save.preview(ACTOR, form_id, schema)
    assert (preview.row_count, preview.invalid_row_count, preview.duplicate_row_count) == (3, 3, 2)
    assert {issue.code for issue in preview.issues} == {"DUPLICATE_UNIQUE_KEY", "INVALID_INSTANT"}
    assert (await app.forms.get(form_id)).latest_version_number == 1
    with pytest.raises(MasterFormSchemaInvalidError):
        await save.execute(ACTOR, form_id, schema)
    with pytest.raises(MasterFormConcurrencyConflictError):
        await save.execute(
            ACTOR, form_id, schema, expected_schema_rev=1, expected_version=1, expected_data_rev=99
        )
    outcome = await save.execute(
        ACTOR, form_id, schema,
        expected_schema_rev=preview.schema_rev, expected_version=preview.version_number,
        expected_data_rev=preview.data_rev,
    )
    assert outcome.version.status == FormVersionStatus.MIGRATING
    publish = PublishFormDraft(app.forms, app.versions, app.rows)
    with pytest.raises(MasterFormRowValidationError):
        await publish.execute(ACTOR, form_id)
    await CommitRowBatch(app.forms, app.versions, app.rows, app.limits).execute(
        ACTOR, form_id,
        RowBatchPatch(upserts=(
            RowUpsertInput("r2", {"value": "2026-01-04T22:30:00Z"}, expected_row_rev=1),
            RowUpsertInput("r3", {"value": "2026-01-05T00:30:00Z"}, expected_row_rev=1),
        )), 2,
    )
    await publish.execute(ACTOR, form_id)
    read = GetFormRows(app.forms, app.versions, app.rows)
    assert (await read.execute(ACTOR, form_id)).rows[0].values_by_field_id["value"] == "2026-01-04T21:30:00Z"
    original = (await read.execute(ACTOR, form_id, 1)).rows
    assert original[0].values_by_field_id["value"] == "2026-01-05T00:30:00+03:00"
    assert original[2].values_by_field_id["value"] == "2026-01-05T00:30:00"
