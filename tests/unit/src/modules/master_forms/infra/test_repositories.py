from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from src.models import OrganizationRecord
from src.modules.app_settings.public import invalidate_settings_cache, seed_setting_value
from src.modules.master_forms.domain import (
    FieldKind,
    FieldSpec,
    FormPopulateMode,
    FormSchemaSnapshot,
    FormStorageKind,
    FormVersionStatus,
    MasterForm,
    MasterFormConcurrencyConflictError,
    MasterFormRow,
    MasterFormsLimits,
    MasterFormVersion,
)
from src.modules.master_forms.infra.db_models import MasterFormRowRevisionRecord
from src.modules.master_forms.infra.limits_gateway import AppSettingsFormLimitsGateway
from src.modules.master_forms.infra.repositories import (
    SQLFormRowStorageGateway,
    SQLMasterFormRepository,
    SQLMasterFormVersionRepository,
)
from src.modules.master_forms.infra.usage_gateway import SQLFormUsageGateway
from src.modules.pipeline_graph.infra.db_models import GraphNodeRecord
from src.modules.project.infra.db_models import ProjectRecord
from src.modules.user.infra.db_models import UserRecord

NOW = datetime(2026, 12, 11, 13, tzinfo=timezone(timedelta(hours=3)))
USER = "user-1"


def _form(form_id: str = "form-1", **changes) -> MasterForm:
    form = MasterForm(
        id=form_id,
        organization_id="org-1",
        created_by_user_id=USER,
        name="Inventory",
        description="Stock catalog",
        active_version_number=3,
        latest_version_number=4,
        populate_mode=FormPopulateMode.MANUAL,
        storage_kind=FormStorageKind.INTERNAL_DB,
        storage_connection_id=None,
        created_at=NOW,
        updated_at=NOW,
    )
    return replace(form, **changes)


def _row(row_id: str, value: str, *, sort_key: float = 10.0, row_rev: int = 1) -> MasterFormRow:
    return MasterFormRow(
        row_id=row_id,
        form_id="form-1",
        sort_key=sort_key,
        row_rev=row_rev,
        valid_from_ver=3,
        valid_to_ver=None,
        is_deleted=False,
        values_by_field_id={"sku": value},
        updated_by_user_id=USER,
        updated_at=NOW,
    )


async def _patch(
    gateway, version, *, upserts=(), deletes=(), expected=None, form_id="form-1"
) -> list[MasterFormRow]:
    return await gateway.save_version_mutations(
        form_id,
        version,
        upserts=upserts,
        deleted_row_ids=deletes,
        expected_row_revs=expected or {},
        updated_by_user_id=USER,
        now=NOW,
    )


@pytest.fixture
async def session(async_test_db_session):
    session = async_test_db_session
    session.add_all(OrganizationRecord(id=key, name=key) for key in ("org-1", "org-2"))
    await session.flush()
    session.add(
        UserRecord(
            id=USER,
            email="form-owner@example.com",
            hashed_password="unused",
            organization_id="org-1",
            auth_provider="email",
        )
    )
    await session.flush()
    return session


@pytest.fixture
async def gateway(session):
    await SQLMasterFormRepository(session).create(_form())
    return SQLFormRowStorageGateway(session)


async def test_forms_scope_search_and_soft_delete(session) -> None:
    forms = SQLMasterFormRepository(session)
    await forms.create(_form())
    await forms.create(_form("form-2", name="A% label", description="A STOCK record"))
    await forms.create(_form("form-3", organization_id="org-2", updated_at=NOW + timedelta(days=1)))
    session.expunge_all()

    found = await forms.get("form-1", for_update=True)
    assert found is not None
    assert found.created_at == NOW
    assert found.created_at.tzinfo == UTC
    assert (await forms.get_by_name("org-1", " Inventory ")).id == found.id
    assert await forms.get_by_name("org-1", "inventory") is None
    assert [form.id for form in await forms.list_for_organization("org-1", search="sToCk")] == [
        "form-2",
        "form-1",
    ]
    assert [form.id for form in await forms.list_for_organization("org-1", search="%")] == [
        "form-2"
    ]
    assert [form.id for form in await forms.list_for_organization(None, limit=2)] == [
        "form-3",
        "form-2",
    ]

    removed = await forms.update(replace(found, deleted_at=NOW))
    assert removed.deleted_at.tzinfo == UTC
    assert await forms.get(found.id) is None
    assert await forms.get_by_name("org-1", found.name) is None
    assert [form.id for form in await forms.list_for_organization("org-1")] == ["form-2"]


async def test_versions_round_trip_and_list_current_versions(session) -> None:
    await SQLMasterFormRepository(session).create(_form())
    versions = SQLMasterFormVersionRepository(session)
    schema = FormSchemaSnapshot(
        fields=(FieldSpec("sku", "SKU", FieldKind.STRING, nullable=False),),
        unique_key_field_ids=("sku",),
    )
    active = MasterFormVersion(
        id="active",
        form_id="form-1",
        version_number=3,
        version_tag="current",
        status=FormVersionStatus.ACTIVE,
        based_on_version_number=2,
        schema_snapshot=schema,
        schema_rev=4,
        data_rev=7,
        created_by_user_id=USER,
        created_at=NOW,
        updated_at=NOW,
        published_at=NOW,
    )
    await versions.create(
        replace(
            active,
            id="old",
            version_number=2,
            version_tag=None,
            status=FormVersionStatus.LOCKED,
        )
    )
    await versions.create(active)
    await versions.create(
        replace(
            active,
            id="draft",
            version_number=4,
            version_tag=None,
            status=FormVersionStatus.MIGRATING,
            based_on_version_number=3,
            published_at=None,
        )
    )
    session.expunge_all()

    stored = await versions.get("form-1", 3, for_update=True)
    assert stored == active
    assert stored.published_at.tzinfo == UTC
    assert await versions.get_by_tag("form-1", "current") == active
    draft = await versions.get_migrating("form-1", for_update=True)
    assert draft.version_number == 4
    assert [version.version_number for version in await versions.list_for_form("form-1")] == [
        4,
        3,
        2,
    ]
    assert await versions.list_current_for_forms(["form-1", "missing"]) == {
        "form-1": (active, draft),
        "missing": (None, None),
    }

    await versions.update(replace(draft, version_tag="next", data_rev=8))
    assert (await versions.get_by_tag("form-1", "next")).data_rev == 8
    await versions.delete(draft.id)
    assert await versions.get_migrating("form-1") is None


async def test_copy_on_write_draft_deletes_and_restores_both_inherited_paths(
    session, gateway
) -> None:
    await _patch(gateway, 3, upserts=[_row("edited", "old"), _row("untouched", "keep")])
    await _patch(
        gateway,
        4,
        upserts=[_row("edited", "draft edit"), _row("born", "only in draft")],
        expected={"edited": 1},
    )
    await _patch(
        gateway,
        4,
        deletes=["edited", "untouched", "born"],
        expected={"edited": 2, "untouched": 1, "born": 1},
    )
    historical = await gateway.list_rows("form-1", 3)
    assert [
        (row.row_id, row.valid_to_ver, row.values_by_field_id["sku"]) for row in historical
    ] == [
        ("edited", 4, "old"),
        ("untouched", 4, "keep"),
    ]
    assert await gateway.list_rows("form-1", 4) == []
    (tombstone,) = await gateway.list_rows("form-1", 4, include_deleted=True)
    assert (tombstone.row_id, tombstone.is_deleted, tombstone.row_rev) == ("edited", True, 3)
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(MasterFormRowRevisionRecord))
        == 3
    )

    (restored,) = await _patch(gateway, 4, upserts=[_row("edited", "restored")])
    assert (restored.row_rev, restored.valid_from_ver, restored.is_deleted) == (4, 4, False)
    assert restored.updated_at.tzinfo == UTC
    await gateway.discard_draft_revisions("form-1", 4)
    await gateway.discard_draft_revisions("form-1", 4)
    assert await gateway.list_rows("form-1", 4, include_deleted=True) == [
        replace(row, valid_to_ver=None) for row in historical
    ]


async def test_row_conflicts_are_sorted_and_leave_the_batch_unapplied(gateway) -> None:
    before = await _patch(
        gateway,
        3,
        upserts=[
            _row("stale", "old"),
            _row("collision", "existing"),
            _row("delete", "keep"),
        ],
    )
    with pytest.raises(MasterFormConcurrencyConflictError) as error:
        await _patch(
            gateway,
            4,
            upserts=[_row("collision", "overwrite"), _row("new", "new"), _row("stale", "edit")],
            deletes=["delete"],
            expected={"stale": 2, "missing": 1, "delete": 1},
        )
    assert str(error.value) == "One or more rows were modified by another user"
    assert error.value.conflicting_row_ids == ("collision", "missing", "stale")
    assert await gateway.list_rows("form-1", 3) == before
    assert await gateway.list_rows("form-1", 4) == before

    newer, *_ = await _patch(
        gateway,
        3,
        upserts=[_row("stale", "edit", sort_key=1.0)],
        expected={"stale": 1},
    )
    assert (newer.row_id, newer.row_rev, newer.valid_from_ver) == ("stale", 2, 3)


async def test_full_replacement_counts_visible_rows_and_preserves_history(session, gateway) -> None:
    await SQLMasterFormRepository(session).create(_form("form-2", name="Other"))
    await _patch(gateway, 3, upserts=[_row("old", "active data"), _row("same", "old version")])
    await _patch(
        gateway,
        4,
        upserts=[_row("draft", "draft data"), _row("same", "draft version")],
        expected={"same": 1},
    )
    await _patch(gateway, 3, form_id="form-2", upserts=[_row("other", "another form")])
    replacement = await gateway.replace_all_rows_for_version(
        "form-1",
        4,
        rows=[_row("same", "replacement", row_rev=2)],
        updated_by_user_id=USER,
        now=NOW,
    )
    assert [(row.row_id, row.row_rev, row.values_by_field_id["sku"]) for row in replacement] == [
        ("same", 2, "replacement"),
    ]
    assert await gateway.count_rows("form-1", 3) == 2
    assert await gateway.count_rows_for_forms({"form-1": 4, "form-2": 3, "missing": 2}) == {
        "form-1": 1,
        "form-2": 1,
        "missing": 0,
    }
    assert await gateway.count_rows_for_forms({}) == {}
    await gateway.discard_draft_revisions("form-1", 4)
    assert [row.row_id for row in await gateway.list_rows("form-1", 4)] == ["old", "same"]
    assert [row.row_id for row in await gateway.list_rows("form-2", 4)] == ["other"]


async def test_row_and_form_writes_are_rolled_back_by_the_caller(session) -> None:
    forms = SQLMasterFormRepository(session)
    gateway = SQLFormRowStorageGateway(session)
    async with session.begin_nested() as transaction:
        await forms.create(_form())
        await _patch(gateway, 3, upserts=[_row("new", "uncommitted")])
        assert await gateway.count_rows("form-1", 3) == 1
        await transaction.rollback()
    assert await forms.get("form-1") is None
    assert await gateway.count_rows("form-1", 3) == 0


async def test_usage_finds_both_constant_formats_and_counts_distinct_projects(session) -> None:
    projects = [
        ("a", "org-1", False),
        ("b", "org-1", False),
        ("deleted", "org-1", True),
        ("other-org", "org-2", False),
    ]
    session.add_all(
        ProjectRecord(id=key, name=key, organization_id=org, is_deleted=deleted, user_id=USER)
        for key, org, deleted in projects
    )
    await session.flush()
    nodes = [
        ("raw", "a", "org-1", "ReadMasterForm", "form-1"),
        ("wrapped", "a", "org-1", "ReadMasterForm", {"__dvt_type": "const", "value": "form-1"}),
        ("form-two", "b", "org-1", "ReadMasterForm", "form-2"),
        ("expression", "b", "org-1", "ReadMasterForm", {"__dvt_type": "expr", "value": "form-1"}),
        ("malformed", "b", "org-1", "ReadMasterForm", {"__dvt_type": "const"}),
        ("wrong-node", "b", "org-1", "OtherNode", "form-1"),
        ("deleted-node", "deleted", "org-1", "ReadMasterForm", "form-1"),
        ("other-org-node", "other-org", "org-2", "ReadMasterForm", "form-1"),
    ]
    session.add_all(
        GraphNodeRecord(
            ui_id=key,
            project_id=project,
            organization_id=org,
            user_id=USER,
            name=name,
            display_name=f"Node {key}",
            type="node",
            input_values={
                "form_id": value,
                "version_number": {"__dvt_type": "const", "value": 3} if key == "wrapped" else None,
            },
            position_x=0,
            position_y=0,
        )
        for key, project, org, name, value in nodes
    )
    await session.flush()

    usage = SQLFormUsageGateway(session)
    dependencies = await usage.list_dependent_projects("org-1", "form-1")
    assert [(item.project_id, item.node_ui_id, item.owner_user_id) for item in dependencies] == [
        ("a", "raw", USER),
        ("a", "wrapped", USER),
    ]
    assert [item.version_number for item in dependencies] == [None, 3]
    form_ids = ["form-1", "form-2", "missing"]
    assert await usage.count_reader_projects_for_forms("org-1", form_ids) == {
        "form-1": 1,
        "form-2": 1,
        "missing": 0,
    }
    assert await usage.count_reader_projects_for_forms(None, form_ids) == {
        "form-1": 2,
        "form-2": 1,
        "missing": 0,
    }


async def test_limits_use_registry_defaults_and_stored_overrides(session) -> None:
    limits = AppSettingsFormLimitsGateway(session)
    await invalidate_settings_cache()
    try:
        assert await limits.get_limits() == MasterFormsLimits()
        await seed_setting_value("master_forms.max_rows_per_form", 1234, session)
        await seed_setting_value("master_forms.max_excel_upload_mb", 20, session)
        await invalidate_settings_cache()
        assert await limits.get_limits() == MasterFormsLimits(1234, 20)
    finally:
        await invalidate_settings_cache()


async def test_limits_use_defaults_when_sqlite_fixture_omits_settings_table(session) -> None:
    await session.execute(sa.text("DROP TABLE app_setting_values"))
    await invalidate_settings_cache()
    assert await AppSettingsFormLimitsGateway(session).get_limits() == MasterFormsLimits()
    assert await session.scalar(sa.select(sa.func.count()).select_from(OrganizationRecord)) == 2


async def test_exclusive_editor_and_private_invalid_data_never_change_live_rows(session):
    from src.modules.master_forms.domain import MasterFormActor
    from src.modules.master_forms.facade import build_master_forms_use_cases
    from src.modules.master_forms.flow.exceptions import MasterFormBusyError

    session.add(
        UserRecord(
            id="other",
            email="editor@example.com",
            auth_provider="email",
            hashed_password="unused",
            organization_id="org-1",
        )
    )
    await session.flush()
    first, second = MasterFormActor(USER, "org-1"), MasterFormActor("other", "org-1")
    app = build_master_forms_use_cases(session)
    schema = FormSchemaSnapshot((FieldSpec("qty", "Qty", FieldKind.INT),))
    result = await app.create_form.execute(first, "Test", schema=schema)
    form_id = result.form.id
    version = result.active_version
    assert await app.edit.execute(first, form_id, "a")
    assert await app.edit.execute(first, form_id, "a")
    assert not await app.edit.execute(second, form_id, "b")
    assert not await app.edit.execute(first, form_id, "wrong", release=True)
    with pytest.raises(MasterFormBusyError):
        await app.update_form_meta.execute(second, form_id, "Blocked")

    data = {
        "version_number": 1,
        "version_id": version.id,
        "schema_rev": version.schema_rev,
        "data_rev": version.data_rev,
        "rows": [
            {"row_id": "draft:1", "sort_key": 1, "row_rev": 0, "values_by_field_id": {"qty": "bad"}}
        ],
    }
    await app.save_scratch.execute(first, form_id, data)
    assert await app.get_scratch.execute(first, form_id) == data
    assert await app.get_scratch.execute(second, form_id) is None
    assert not (await app.get_rows.execute(second, form_id)).rows
    with pytest.raises(MasterFormConcurrencyConflictError):
        await app.save_scratch.execute(first, form_id, {**data, "data_rev": 999})
    await app.edit.execute(first, form_id, "a", release=True)
    assert await app.edit.execute(second, form_id, "b")
    await SQLMasterFormRepository(session).set_editor(
        form_id, "other", "b", datetime.now(UTC) - timedelta(seconds=1)
    )
    assert await app.edit.execute(first, form_id, "c")
    await app.save_scratch.execute(first, form_id, None)
    assert await app.get_scratch.execute(first, form_id) is None
