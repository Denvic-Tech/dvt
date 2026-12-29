import json
from datetime import date, datetime
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from openpyxl import Workbook

from services.gateway.routes.master_forms import router

from src.db import get_async_session
from src.enums import DVTDefaultRoles
from src.models import OrganizationRecord
from src.modules.master_forms.infra.repositories import SQLMasterFormRepository
from src.modules.user.infra.db_models import UserRecord
from src.modules.user.infra.fastapi.dependencies import get_user_access_only

INFER = "/master-forms/excel/infer"
CREATE = "/master-forms/excel/create"


@pytest.fixture(params=[DVTDefaultRoles.USER, DVTDefaultRoles.MASTER_FORMS_ONLY])
def form_role(request):
    return request.param


@pytest.fixture
async def client(async_test_db_session, form_role):
    session = async_test_db_session
    session.add(OrganizationRecord(id="org", name="Organization"))
    await session.flush()
    user = SimpleNamespace(id="user", organization_id="org", role=form_role.value)
    session.add(
        UserRecord(
            id=user.id,
            organization_id=user.organization_id,
            role=user.role,
            auth_provider="email",
            email="excel@example.com",
            hashed_password="unused",
        )
    )
    await session.commit()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_async_session] = lambda: session
    app.dependency_overrides[get_user_access_only] = lambda: user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest.fixture
def upload():
    book = Workbook()
    book.active.title = "Blank"
    sheet = book.create_sheet("Orders")
    sheet.append(["Sales report"])
    sheet.append([" SKU ", "Count", "Unit price", "Date", "Timestamp", "Active", "Other", "Padded"])
    for i in range(11):
        sheet.append(
            [
                100 + i,
                i,
                "2,50",
                date(2026, 4, 26),
                datetime(2026, 4, 26, 13, 12),
                bool(i),
                i,
                i + 1,
            ]
        )
        sheet.cell(sheet.max_row, 8).number_format = "00000"
    sheet.append([])
    sheet.append(["00123", 3, 5, None, None, "Да", "late text", "00012"])
    backup = book.create_sheet("Other")
    backup.append(["Title"])
    backup.append(["Label", None, "Label", " label ", "Label (2)"])
    backup.append(["a", "123", "b", "c", "d"])
    buf = BytesIO()
    book.save(buf)
    book.close()
    return {"file": ("sales.xlsx", buf.getvalue())}


async def test_infer_preview_and_create_reviewed_columns(client, upload, form_role):
    response = await client.post(INFER, files=upload)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["sheet_names"] == ["Blank", "Orders", "Other"]
    assert preview["selected_sheet"] == "Orders"
    assert preview["header_row"] == 1
    assert preview["row_count"] == 12
    assert len(preview["sample_rows"]) == 10
    fields = preview["schema_snapshot"]["fields"]
    assert [field["kind"] for field in fields] == [
        "STRING",
        "INT",
        "DECIMAL",
        "DATE",
        "DATETIME",
        "BOOLEAN",
        "STRING",
        "STRING",
    ]
    assert [preview["sample_rows"][0][field["field_id"]] for field in fields] == [
        "100",
        0,
        "2.5",
        "2026-04-26",
        "2026-04-26T13:12:00",
        False,
        "0",
        "00001",
    ]
    schema = {
        "fields": [fields[2], {**fields[0], "name": "Product code"}, fields[5]],
        "unique_key_field_ids": [fields[0]["field_id"]],
    }
    payload = {"name": "Inventory", "schema_snapshot": schema}
    response = await client.post(
        CREATE,
        files=upload,
        data={"sheet_name": "Orders", "header_row": "1", "payload_json": json.dumps(payload)},
    )
    assert response.status_code == 201, response.text
    created = response.json()
    if form_role is DVTDefaultRoles.MASTER_FORMS_ONLY:
        assert "reader_project_count" not in created
        assert "readers" not in created
    else:
        assert created["reader_project_count"] == 0
        assert created["readers"] == []
    assert created["row_count"] == 12
    assert created["active_version"]["schema_snapshot"] == schema
    stored = await client.get(f"/master-forms/{created['form']['id']}/rows")
    rows = stored.json()["rows"]
    assert len(rows) == 12
    sample = await client.get(f"/master-forms/{created['form']['id']}/rows", params={"limit": 3})
    assert sample.json() == {**stored.json(), "rows": rows[:3]}
    assert rows[-1]["values_by_field_id"] == {
        fields[0]["field_id"]: "00123",
        fields[2]["field_id"]: "5",
        fields[5]["field_id"]: True,
    }


async def test_review_errors_leave_no_partial_form(client, upload, async_test_db_session):
    response = await client.post(INFER, files=upload)
    field = response.json()["schema_snapshot"]["fields"][6]
    schema = {"fields": [{**field, "kind": "INT"}]}
    params = {
        "sheet_name": "Orders",
        "header_row": "1",
        "payload_json": json.dumps({"name": "Unsaved", "schema_snapshot": schema}),
    }
    rejected = await client.post(CREATE, files=upload, data=params)
    assert rejected.status_code == 422, rejected.text
    (issue,) = rejected.json()["issues"]
    assert issue["row_index"] == 12
    assert issue["raw_value"] == "late text"
    params["sheet_name"] = "Other"
    rejected = await client.post(CREATE, files=upload, data=params)
    assert rejected.status_code == 422
    assert rejected.json()["name"] == "MASTER_FORM_EXCEL_INVALID"
    assert (
        await SQLMasterFormRepository(async_test_db_session).get_by_name("org", "Unsaved") is None
    )


async def test_sheet_selection_and_disambiguation(client, upload):
    response = await client.post(
        INFER, files=upload, data={"sheet_name": "Other", "header_row": "1"}
    )
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["headers"] == ["Label", "Column B", "Label (3)", "label (4)", "Label (2)"]
    fields = preview["schema_snapshot"]["fields"]
    assert len({f["field_id"] for f in fields}) == 5
    assert [preview["sample_rows"][0][f["field_id"]] for f in fields] == ["a", 123, "b", "c", "d"]
    denied = await client.post(INFER, files=upload, data={"organization_id": "another"})
    assert denied.status_code == 403
