from dataclasses import fields, replace
from datetime import UTC, datetime
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from services.gateway.deps import set_user_log_context
from services.gateway.main import app

from src.db import get_async_session
from src.enums import DVTDefaultRoles
from src.models import OrganizationRecord
from src.modules.master_forms.domain import (
    DependentProjectUsage,
    ExcelImportMode,
    ExcelPreviewResult,
    FieldKind,
    FieldSpec,
    FormPopulateMode,
    FormRowsSnapshot,
    FormSchemaSnapshot,
    FormStorageKind,
    FormVersionStatus,
    MasterForm,
    MasterFormActor,
    MasterFormConcurrencyConflictError,
    MasterFormDetails,
    MasterFormInUseError,
    MasterFormNotFoundError,
    MasterFormRow,
    MasterFormRowValidationError,
    MasterFormSummary,
    MasterFormVersion,
    RowBatchPatch,
    RowDeleteInput,
    RowReorderInput,
    RowUpsertInput,
    RowValidationIssue,
    SchemaChangeKind,
    SchemaSaveOutcome,
    StagedImportRow,
    VersionRestoreMode,
)
from src.modules.master_forms.facade import MasterFormsUseCases
from src.modules.master_forms.infra.usage_gateway import SQLFormUsageGateway
from src.modules.user.infra.db_models import UserRecord
from src.modules.user.infra.fastapi.dependencies import get_user_access_only

router_module = import_module("services.gateway.routes.master_forms.router")

FORMS = "/master-forms"
FORM = f"{FORMS}/form-1"
ACTOR = MasterFormActor("user-1", "org-1", can_view_projects=True)
NOW = datetime(2026, 12, 11, tzinfo=UTC)
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
FILENAME = "Финансовые условия-v2.xlsx"
ISSUE = RowValidationIssue("row-1", 0, "field-1", "Amount", "no", "INVALID_INT", "Use an integer")
SCHEMA = {"fields": [{"name": "Amount", "kind": "INT", "nullable": False}]}


@pytest.fixture
def harness(monkeypatch):
    session = SimpleNamespace(commit=AsyncMock())
    form = MasterForm(
        id="form-1",
        organization_id="org-1",
        created_by_user_id="user-1",
        name="Финансовые условия",
        description="Terms",
        active_version_number=1,
        latest_version_number=2,
        populate_mode=FormPopulateMode.MANUAL,
        storage_kind=FormStorageKind.INTERNAL_DB,
        storage_connection_id=None,
        created_at=NOW,
        updated_at=NOW,
    )
    active = MasterFormVersion(
        id="version-1",
        form_id=form.id,
        version_number=1,
        version_tag=None,
        status=FormVersionStatus.ACTIVE,
        based_on_version_number=None,
        schema_snapshot=FormSchemaSnapshot((FieldSpec("field-1", "Amount", FieldKind.INT),)),
        schema_rev=1,
        data_rev=3,
        created_by_user_id="user-1",
        created_at=NOW,
        updated_at=NOW,
        published_at=NOW,
    )
    draft = replace(
        active,
        id="version-2",
        version_number=2,
        status=FormVersionStatus.MIGRATING,
        based_on_version_number=1,
        published_at=None,
    )
    details = MasterFormDetails(form, active, draft, row_count=1, reader_project_count=2)
    row = MasterFormRow(
        row_id="row-1",
        form_id=form.id,
        sort_key=1024.0,
        row_rev=4,
        valid_from_ver=1,
        valid_to_ver=None,
        is_deleted=False,
        values_by_field_id={"field-1": 10},
        updated_by_user_id="user-1",
        updated_at=NOW,
    )
    snapshot = FormRowsSnapshot(form, draft, (row,), (ISSUE,))
    outcome = SchemaSaveOutcome(SchemaChangeKind.NEW_VERSION, draft, 1, 0, 1, (ISSUE,))
    results = {
        "list_forms": [MasterFormSummary(form, active, draft, 1, 2)],
        "get_form": details,
        "create_form": details,
        "update_form_meta": form,
        "list_versions": [draft, active],
        "update_version_tag": replace(draft, version_tag="Beta"),
        "save_schema": outcome,
        "publish_draft": replace(draft, status=FormVersionStatus.ACTIVE, published_at=NOW),
        "restore_version": outcome,
        "get_rows": snapshot,
        "commit_row_batch": snapshot,
        "preview_excel_import": ExcelPreviewResult(
            ("Sheet1", "Sheet2"),
            "Sheet2",
            ("Amount",),
            {"Amount": "field-1"},
            (),
            (),
            ExcelImportMode.APPEND,
            (StagedImportRow(0, None, {"field-1": "10"}, {"field-1": 10}),),
            (),
            3,
        ),
        "commit_excel_import": snapshot,
        "export_excel": (FILENAME, b"excel-content"),
    }
    use_cases = MasterFormsUseCases(
        **{
            field.name: SimpleNamespace(execute=AsyncMock(return_value=results.get(field.name)))
            for field in fields(MasterFormsUseCases)
        }
    )

    def build_use_cases(request_session):
        assert request_session is session
        return use_cases

    monkeypatch.setattr(router_module, "build_master_forms_use_cases", build_use_cases)
    monkeypatch.setitem(app.dependency_overrides, get_async_session, lambda: session)
    monkeypatch.setitem(app.dependency_overrides, set_user_log_context, lambda: None)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_user_access_only,
        lambda: SimpleNamespace(
            id=ACTOR.user_id, organization_id=ACTOR.organization_id, role="user"
        ),
    )
    client = TestClient(app)
    try:
        yield SimpleNamespace(client=client, session=session, use_cases=use_cases)
    finally:
        client.close()


def test_browser_access_token_is_required(harness, monkeypatch):
    monkeypatch.delitem(app.dependency_overrides, get_user_access_only)
    response = harness.client.get(FORMS)

    assert response.status_code == 401
    harness.use_cases.list_forms.execute.assert_not_awaited()


def test_list_and_get_master_forms(harness):
    response = harness.client.get(
        FORMS, params={"limit": 250, "search": "terms", "organization_id": "org-1"}
    )
    assert response.status_code == 200
    assert response.json()[0]["reader_project_count"] == 2
    harness.use_cases.list_forms.execute.assert_awaited_once_with(
        ACTOR, organization_id="org-1", search="terms", limit=250
    )

    response = harness.client.get(FORM)
    assert response.status_code == 200
    assert response.json()["form"]["description"] == "Terms"
    assert response.json()["active_version"]["schema_snapshot"]["fields"][0]["kind"] == "INT"
    assert response.json()["migrating_version"]["status"] == "MIGRATING"
    harness.use_cases.get_form.execute.assert_awaited_once_with(ACTOR, "form-1")
    harness.session.commit.assert_not_awaited()


@pytest.mark.parametrize("limit", [0, 501])
def test_list_rejects_out_of_range_limits(harness, limit):
    response = harness.client.get(FORMS, params={"limit": limit})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["query", "limit"]
    harness.use_cases.list_forms.execute.assert_not_awaited()


def test_create_form_maps_schema_and_commits(harness):
    response = harness.client.post(
        FORMS, json={"name": "Terms", "schema_snapshot": SCHEMA, "version_tag": "Initial"}
    )

    assert response.status_code == 201
    assert response.json()["active_version"]["version_number"] == 1
    assert response.json()["form"]["populate_mode"] == "MANUAL"
    harness.use_cases.create_form.execute.assert_awaited_once_with(
        ACTOR,
        name="Terms",
        description=None,
        schema=FormSchemaSnapshot((FieldSpec("", "Amount", FieldKind.INT, nullable=False),)),
        version_tag="Initial",
        clone_from_form_id=None,
        clone_from_version_number=None,
        organization_id=None,
    )
    harness.session.commit.assert_awaited_once()


@pytest.mark.parametrize("metadata", [{"name": "Updated"}, {"description": None}])
def test_update_meta_preserves_unset_fields(harness, metadata):
    response = harness.client.patch(FORM, json=metadata)

    assert response.status_code == 200
    assert response.json()["reader_project_count"] == 2
    harness.use_cases.update_form_meta.execute.assert_awaited_once_with(ACTOR, "form-1", **metadata)
    harness.use_cases.get_form.execute.assert_awaited_once_with(ACTOR, "form-1")
    harness.session.commit.assert_awaited_once()


@pytest.mark.parametrize(("suffix", "use_case"), [("", "delete_form"), ("/draft", "discard_draft")])
def test_delete_returns_no_content(harness, suffix, use_case):
    response = harness.client.delete(f"{FORM}{suffix}")

    assert response.status_code == 204
    assert response.content == b""
    getattr(harness.use_cases, use_case).execute.assert_awaited_once_with(ACTOR, "form-1")
    harness.session.commit.assert_awaited_once()


def test_list_versions_returns_status_and_revisions(harness):
    response = harness.client.get(f"{FORM}/versions")

    assert response.status_code == 200
    draft, active = response.json()
    assert (draft["status"], draft["based_on_version_number"]) == ("MIGRATING", 1)
    assert (active["status"], active["schema_rev"], active["data_rev"]) == ("ACTIVE", 1, 3)
    harness.use_cases.list_versions.execute.assert_awaited_once_with(ACTOR, "form-1")
    harness.session.commit.assert_not_awaited()


@pytest.mark.parametrize(
    ("method", "path", "use_case", "payload", "args", "kwargs", "expected"),
    [
        (
            "POST",
            "/schema",
            "save_schema",
            {"schema_snapshot": SCHEMA, "expected_schema_rev": 1},
            (),
            {
                "schema": FormSchemaSnapshot(
                    (FieldSpec("", "Amount", FieldKind.INT, nullable=False),)
                ),
                "version_tag": None,
                "expected_schema_rev": 1,
                "expected_version": None,
                "expected_data_rev": None,
            },
            {"change_kind": "new_version", "invalid_row_count": 1},
        ),
        (
            "PATCH",
            "/versions/2/tag",
            "update_version_tag",
            {"version_tag": "Beta"},
            (2,),
            {"version_tag": "Beta"},
            {"version_tag": "Beta"},
        ),
        (
            "POST",
            "/versions/1/restore",
            "restore_version",
            {"mode": "restore_version_rows"},
            (),
            {
                "source_version_number": 1,
                "mode": VersionRestoreMode.RESTORE_VERSION_ROWS,
                "version_tag": None,
            },
            {"change_kind": "new_version", "invalid_row_count": 1},
        ),
        (
            "POST",
            "/draft/publish",
            "publish_draft",
            {"start_empty": True},
            (),
            {"start_empty": True, "version_tag": None},
            {"status": "ACTIVE", "version_number": 2},
        ),
    ],
)
def test_version_writes(harness, method, path, use_case, payload, args, kwargs, expected):
    response = harness.client.request(method, f"{FORM}{path}", json=payload)

    assert response.status_code == 200, response.text
    assert expected.items() <= response.json().items()
    getattr(harness.use_cases, use_case).execute.assert_awaited_once_with(
        ACTOR, "form-1", *args, **kwargs
    )
    harness.session.commit.assert_awaited_once()


def test_get_rows_selects_version_and_hides_storage_fields(harness):
    response = harness.client.get(
        f"{FORM}/rows", params={"version_number": 2, "include_migrating": "true"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["version"]["version_number"] == 2
    assert body["issues"][0]["field_id"] == "field-1"
    assert body["rows"][0]["values_by_field_id"] == {"field-1": 10}
    assert set(body["rows"][0]) == {
        "row_id",
        "sort_key",
        "row_rev",
        "values_by_field_id",
        "updated_by_user_id",
        "updated_at",
    }
    harness.use_cases.get_rows.execute.assert_awaited_once_with(
        ACTOR, "form-1", version_number=2, include_migrating=True, limit=None
    )
    harness.session.commit.assert_not_awaited()


def test_preview_limits_rows_for_the_requested_version(harness):
    response = harness.client.get(f"{FORM}/rows", params={"version_number": 2, "limit": 100})
    assert response.status_code == 200
    harness.use_cases.get_rows.execute.assert_awaited_once_with(
        ACTOR, "form-1", version_number=2, include_migrating=False, limit=100
    )
    for invalid in (0, -1, 101):
        assert harness.client.get(f"{FORM}/rows", params={"limit": invalid}).status_code == 422
    harness.use_cases.get_rows.execute.assert_awaited_once()


def test_patch_rows_maps_all_batch_operations(harness):
    response = harness.client.patch(
        f"{FORM}/rows",
        json={
            "upserts": [{"values_by_field_id": {"field-1": 10}, "after_row_id": "row-1"}],
            "deletes": [{"row_id": "row-2", "expected_row_rev": 5}],
            "reorders": [{"row_id": "row-3", "before_row_id": "row-1", "expected_row_rev": 2}],
            "expected_data_rev": 3,
            "target_version_number": 2,
        },
    )

    assert response.status_code == 200
    assert response.json()["rows"][0]["row_rev"] == 4
    harness.use_cases.commit_row_batch.execute.assert_awaited_once_with(
        ACTOR,
        "form-1",
        patch=RowBatchPatch(
            upserts=(RowUpsertInput(None, {"field-1": 10}, after_row_id="row-1"),),
            deletes=(RowDeleteInput("row-2", expected_row_rev=5),),
            reorders=(RowReorderInput("row-3", expected_row_rev=2, before_row_id="row-1"),),
            expected_data_rev=3,
        ),
        target_version_number=2,
    )
    harness.session.commit.assert_awaited_once()


def test_excel_preview_accepts_multipart_and_returns_staged_rows(harness):
    response = harness.client.post(
        f"{FORM}/excel/preview",
        files={"file": ("data.xlsx", b"excel-content", XLSX)},
        data={
            "sheet_name": "Sheet2",
            "header_row": "2",
            "import_mode": "append",
            "column_mapping_json": '{"Amount":"field-1"}',
            "target_version_number": "2",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["expected_data_rev"] == 3
    assert body["rows"][0]["canonical_values_by_field_id"] == {"field-1": 10}
    harness.use_cases.preview_excel_import.execute.assert_awaited_once_with(
        ACTOR,
        "form-1",
        content=b"excel-content",
        import_mode=ExcelImportMode.APPEND,
        sheet_name="Sheet2",
        header_row=2,
        column_mapping={"Amount": "field-1"},
        target_version_number=2,
    )
    harness.session.commit.assert_not_awaited()


@pytest.mark.parametrize("mapping", ['{"missing":', "null", "[]", '{"Amount":42}'])
def test_excel_preview_rejects_malformed_column_mapping(harness, mapping):
    response = harness.client.post(
        f"{FORM}/excel/preview",
        files={"file": ("data.xlsx", b"excel-content", XLSX)},
        data={"column_mapping_json": mapping},
    )

    assert response.status_code == 422
    assert response.json()["name"] == "MASTER_FORM_EXCEL_INVALID"
    assert "column_mapping_json" in response.json()["message"]
    harness.use_cases.preview_excel_import.execute.assert_not_awaited()


def test_excel_commit_applies_staged_values_and_revision(harness):
    rows = [{"field-1": 10}]
    response = harness.client.post(
        f"{FORM}/excel/commit",
        json={
            "rows": rows,
            "import_mode": "upsert_by_key",
            "expected_data_rev": 3,
            "target_version_number": 2,
        },
    )

    assert response.status_code == 200
    assert response.json()["rows"][0]["values_by_field_id"] == rows[0]
    harness.use_cases.commit_excel_import.execute.assert_awaited_once_with(
        ACTOR,
        "form-1",
        import_mode=ExcelImportMode.UPSERT_BY_KEY,
        rows=rows,
        expected_data_rev=3,
        target_version_number=2,
    )
    harness.session.commit.assert_awaited_once()


def test_excel_export_returns_utf8_filename(harness):
    response = harness.client.get(
        f"{FORM}/excel/export", params={"version_number": 2, "template_only": "true"}
    )

    assert response.status_code == 200
    assert response.content == b"excel-content"
    assert response.headers["content-type"] == XLSX
    disposition = response.headers["content-disposition"]
    prefix = "attachment; filename*=UTF-8''"
    assert disposition.startswith(prefix) and disposition.isascii()
    assert unquote(disposition.removeprefix(prefix)) == FILENAME
    harness.use_cases.export_excel.execute.assert_awaited_once_with(
        ACTOR, "form-1", version_number=2, template_only=True
    )
    harness.session.commit.assert_not_awaited()


@pytest.mark.parametrize(
    ("method", "path", "use_case", "error", "expected"),
    [
        (
            "PATCH",
            f"{FORM}/rows",
            "commit_row_batch",
            MasterFormRowValidationError([ISSUE]),
            {
                "issues": [
                    {
                        "row_id": "row-1",
                        "row_index": 0,
                        "field_id": "field-1",
                        "field_name": "Amount",
                        "raw_value": "no",
                        "code": "INVALID_INT",
                        "message": "Use an integer",
                    }
                ],
            },
        ),
        (
            "PATCH",
            f"{FORM}/rows",
            "commit_row_batch",
            MasterFormConcurrencyConflictError(
                conflicting_row_ids=("row-1",), expected_rev=3, actual_rev=4
            ),
            {"conflicting_row_ids": ["row-1"], "expected_rev": 3, "actual_rev": 4},
        ),
        (
            "DELETE",
            FORM,
            "delete_form",
            MasterFormInUseError(
                "form-1", [DependentProjectUsage("p1", "Project", "node", "Reader", "owner")]
            ),
            {
                "usages": [
                    {
                        "project_id": "p1",
                        "project_name": "Project",
                        "node_ui_id": "node",
                        "node_display_name": "Reader",
                        "owner_user_id": "owner",
                    }
                ],
            },
        ),
        ("GET", FORM, "get_form", MasterFormNotFoundError("form-1"), {}),
    ],
)
def test_gateway_preserves_structured_domain_errors(
    harness, method, path, use_case, error, expected
):
    getattr(harness.use_cases, use_case).execute.side_effect = error
    request = {"json": {}} if method == "PATCH" else {}

    response = harness.client.request(method, path, **request)

    assert response.status_code == error.status_code
    body = response.json()
    assert body["name"] == error.name
    assert body["code"] == error.code
    assert body["message"] == str(error)
    assert expected.items() <= body.items()
    harness.session.commit.assert_not_awaited()


def test_gateway_openapi_exposes_master_form_operations_and_excel_binary():
    schema = app.openapi()
    operations = {
        (path.removeprefix(FORMS), method): operation
        for path, methods in schema["paths"].items()
        if path.startswith(FORMS)
        for method, operation in methods.items()
    }
    assert set(operations) == {
        ("", "get"),
        ("", "post"),
        ("/excel/infer", "post"),
        ("/excel/create", "post"),
        ("/{form_id}", "get"),
        ("/{form_id}", "patch"),
        ("/{form_id}", "delete"),
        ("/{form_id}/versions", "get"),
        ("/{form_id}/schema", "post"),
        ("/{form_id}/schema/preview", "post"),
        ("/{form_id}/editor", "post"),
        ("/{form_id}/scratch", "get"),
        ("/{form_id}/scratch", "put"),
        ("/{form_id}/scratch", "delete"),
        ("/{form_id}/versions/{version_number}/tag", "patch"),
        ("/{form_id}/versions/{version_number}/restore", "post"),
        ("/{form_id}/draft/publish", "post"),
        ("/{form_id}/draft", "delete"),
        ("/{form_id}/rows", "get"),
        ("/{form_id}/rows", "patch"),
        ("/{form_id}/excel/preview", "post"),
        ("/{form_id}/excel/commit", "post"),
        ("/{form_id}/excel/export", "get"),
    }
    assert {tuple(operation["tags"]) for operation in operations.values()} == {("Master Forms",)}
    assert len({operation["operationId"] for operation in operations.values()}) == len(operations)

    request = operations["/{form_id}/excel/preview", "post"]["requestBody"]
    ref = request["content"]["multipart/form-data"]["schema"]["$ref"]
    body = schema["components"]["schemas"][ref.rsplit("/", 1)[-1]]
    assert body["required"] == ["file"]
    assert body["properties"]["file"]["format"] == "binary"
    assert body["properties"]["import_mode"]["default"] == "replace"
    responses = operations["/{form_id}/excel/export", "get"]["responses"]
    assert responses["200"]["content"][XLSX]["schema"]["format"] == "binary"


def test_private_scratch_and_editor_routes(harness):
    harness.use_cases.edit.execute.return_value = True
    assert harness.client.post(f"{FORM}/editor", json={"session_id": "a"}).json() is True
    harness.use_cases.edit.execute.assert_awaited_once_with(ACTOR, "form-1", "a", release=False)
    scratch = {
        "version_number": 1,
        "version_id": "v1",
        "schema_rev": 1,
        "data_rev": 1,
        "rows": [
            {"row_id": "abc", "sort_key": 1, "row_rev": 1, "values_by_field_id": {"qty": "bad"}}
        ],
    }
    assert harness.client.put(f"{FORM}/scratch", json=scratch).status_code == 204
    harness.use_cases.save_scratch.execute.assert_awaited_once_with(ACTOR, "form-1", scratch)
    harness.use_cases.get_scratch.execute.return_value = scratch
    assert harness.client.get(f"{FORM}/scratch").json() == scratch
    assert harness.client.delete(f"{FORM}/scratch").status_code == 204
    harness.use_cases.save_scratch.execute.assert_awaited_with(ACTOR, "form-1", None)


async def test_forms_only_hides_project_information_but_preserves_delete_guard(
    async_test_db_session, monkeypatch
):
    session = async_test_db_session
    user = UserRecord(
        id="author",
        organization_id="org",
        email="author@example.org",
        auth_provider="email",
        hashed_password="unused",
        role=DVTDefaultRoles.MASTER_FORMS_ONLY.value,
    )
    session.add(OrganizationRecord(id="org", name="Organization"))
    session.add(user)
    await session.commit()
    monkeypatch.setitem(app.dependency_overrides, get_async_session, lambda: session)
    monkeypatch.setitem(app.dependency_overrides, set_user_log_context, lambda: None)
    monkeypatch.setitem(app.dependency_overrides, get_user_access_only, lambda: user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(FORMS, json={"name": "Inventory"})
        assert created.status_code == 201, created.text
        form_id = created.json()["form"]["id"]
        path = f"{FORMS}/{form_id}"
        # An account may still own projects from a previous role.
        usage = DependentProjectUsage("private-id", "Private project", "node", "Reader", user.id)
        readers = AsyncMock(return_value=[usage])
        counts = AsyncMock(return_value={form_id: 1})
        monkeypatch.setattr(SQLFormUsageGateway, "list_dependent_projects", readers)
        monkeypatch.setattr(SQLFormUsageGateway, "count_reader_projects_for_forms", counts)
        (summary,) = (await client.get(FORMS)).json()
        details = await client.get(path)
        assert details.status_code == 200
        readers.assert_not_awaited()
        counts.assert_not_awaited()
        changed = await client.patch(path, json={"name": "Updated"})
        assert changed.status_code == 200
        for payload in (created.json(), summary, details.json(), changed.json()):
            assert payload["form"]["id"] == form_id
            assert "reader_project_count" not in payload
            assert "readers" not in payload

        assert (await client.get(FORMS, params={"organization_id": "other"})).status_code == 403
        blocked = await client.delete(path)
        assert blocked.status_code == 409
        body = blocked.json()
        assert body["name"] == "MASTER_FORM_IN_USE"
        assert "usages" not in body
        assert body["message"] == body["description"] == body["exc_data"]
        assert "project" not in blocked.text.lower()
        assert "node" not in blocked.text.lower()
        assert form_id not in blocked.text

        user.role = DVTDefaultRoles.USER.value
        details = await client.get(path)
        assert details.json()["reader_project_count"] == 1
        assert details.json()["readers"][0]["project_id"] == usage.project_id
        assert (await client.delete(path)).json()["usages"][0]["project_name"] == usage.project_name
        user.role = DVTDefaultRoles.MASTER_FORMS_ONLY.value
        readers.return_value = []
        assert (await client.delete(path)).status_code == 204


@pytest.fixture
async def committed_form_session(async_test_db_engine):
    # The node resolves metadata and computes its Dask partition in separate connections.
    from sqlalchemy.ext.asyncio import AsyncSession

    async with AsyncSession(async_test_db_engine, expire_on_commit=False) as session:
        yield session


async def test_instant_key_preview_is_read_only_and_refuses_stale_confirmation(
    committed_form_session, async_test_db_engine, monkeypatch,
):
    from src.nodes.extract.read_master_form import ReadMasterForm

    session = committed_form_session
    user = UserRecord(
        id="editor", organization_id="example", email="editor@example.org",
        auth_provider="email", hashed_password="unused",
        role=DVTDefaultRoles.MASTER_FORMS_ONLY.value,
    )
    session.add(OrganizationRecord(id="example", name="Example"))
    session.add(user)
    await session.commit()
    monkeypatch.setitem(app.dependency_overrides, get_async_session, lambda: session)
    monkeypatch.setitem(app.dependency_overrides, set_user_log_context, lambda: None)
    monkeypatch.setitem(app.dependency_overrides, get_user_access_only, lambda: user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        schema = {
            "fields": [
                {"field_id": "t", "name": "Timestamp", "kind": "STRING"},
                {
                    "field_id": "d", "name": "Day", "kind": "DATE",
                    "has_default": True, "default_value": "2026-01-05",
                },
            ],
            "unique_key_field_ids": ["t"],
        }
        form = await client.post(FORMS, json={"name": "Events", "schema_snapshot": schema})
        assert form.status_code == 201
        path = f"{FORMS}/{form.json()['form']['id']}"
        written = await client.patch(path + "/rows", json={"upserts": [
            {"values_by_field_id": {"t": "2026-01-05T12:00:00+03:00"}},
            {"values_by_field_id": {"t": "2026-01-05T09:00:00Z"}},
            {"values_by_field_id": {"t": None}},
        ]})
        assert written.status_code == 200, written.text
        schema["fields"][0].update(
            kind="DATETIME", type_params={"time_semantics": "instant_v1"},
            has_default=True, default_value="2026-01-05T11:00:00+03:00",
        )
        request = {"schema_snapshot": schema}
        result = await client.post(path + "/schema/preview", json=request)
        assert result.status_code == 200, result.text
        preview = result.json()
        assert preview["duplicate_row_count"] == preview["invalid_row_count"] == 2
        assert len((await client.get(path + "/versions")).json()) == 1
        request.update(expected_schema_rev=preview["schema_rev"], expected_version=preview["version_number"],
                       expected_data_rev=preview["data_rev"])
        stale = await client.post(path + "/schema", json={**request, "expected_data_rev": 0})
        assert stale.status_code == 409, stale.text
        assert len((await client.get(path + "/versions")).json()) == 1
        saved = await client.post(path + "/schema", json=request)
        assert saved.status_code == 200, saved.text
        assert saved.json()["version"]["status"] == "MIGRATING"
        assert saved.json()["active_version_number"] == 1

        # Repair the duplicate by supplying an instant on the previous UTC date.
        row_id = written.json()["rows"][1]["row_id"]
        repaired = await client.patch(path + "/rows", json={
            "target_version_number": 2,
            "upserts": [{
                "row_id": row_id, "values_by_field_id": {"t": "2026-01-05T00:30:00+03:00"},
            }],
        })
        assert repaired.status_code == 200, repaired.text
        published = await client.post(path + "/draft/publish", json={})
        assert published.status_code == 200, published.text
        assert published.json()["version_number"] == 2
        expected = [
            {"d": "2026-01-05", "t": "2026-01-05T09:00:00Z"},
            {"d": "2026-01-05", "t": "2026-01-04T21:30:00Z"},
            {"d": "2026-01-05", "t": "2026-01-05T08:00:00Z"},
        ]
        rows = (await client.get(path + "/rows")).json()["rows"]
        assert [row["values_by_field_id"] for row in rows] == expected
        workbook = await client.get(path + "/excel/export")
        assert workbook.status_code == 200
        preview = await client.post(
            path + "/excel/preview", files={"file": ("events.xlsx", workbook.content, XLSX)},
            data={"import_mode": "upsert_by_key"},
        )
        assert preview.status_code == 200, preview.text
        assert not preview.json()["issues"]
        staged = preview.json()["rows"]
        assert staged[2]["raw_values_by_field_id"]["t"] == "2026-01-05T08:00:00Z"
        assert [row["canonical_values_by_field_id"] for row in staged] == expected
        assert [row["matched_row_id"] for row in staged] == [row["row_id"] for row in rows]

        node = ReadMasterForm(
            user_id=user.id, project_id="reader", task_id="task", node_id="events",
            form_id=form.json()["form"]["id"], organization_id="example",
        )
        node.metadata_connection = async_test_db_engine
        node.process()
        frame = node.output.compute()
        assert frame["Timestamp"].iloc[1] == datetime(2026, 1, 4, 21, 30, tzinfo=UTC)
        assert frame["Timestamp"].iloc[2] == datetime(2026, 1, 5, 8, tzinfo=UTC)
        assert frame["Day"].iloc[1] == datetime(2026, 1, 5)
