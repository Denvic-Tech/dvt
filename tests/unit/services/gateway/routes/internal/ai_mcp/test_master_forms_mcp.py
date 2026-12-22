import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from services.gateway.routes.internal.ai_mcp import master_forms, router
from services.gateway.routes.internal.ai_mcp.auth import MCPPrincipal
from services.gateway.routes.internal.ai_mcp.errors import AIMCPHTTPError
from services.gateway.routes.internal.ai_mcp.graph import impl as graph, preparation
from services.gateway.routes.internal.ai_mcp.graph.state import GraphSnapshot, GraphState
from services.gateway.routes.internal.ai_mcp.schemas import ToolCallSchema

from src.modules.master_forms.domain import FieldKind, FieldSpec, FormSchemaSnapshot
from src.modules.master_forms.infra.db_models import (
    MasterFormRecord,
    MasterFormRowRevisionRecord,
    MasterFormVersionRecord,
)
from src.node_dsl import get_definition

NOW = datetime(2026, 12, 11, tzinfo=UTC)
SCHEMA = FormSchemaSnapshot(
    fields=(
        FieldSpec("region_id", "Region ID", FieldKind.INT),
        FieldSpec("status", "Статус", FieldKind.STRING, has_default=True, default_value="new"),
        FieldSpec("comment", "Comment", FieldKind.STRING),
    ),
    unique_key_field_ids=("region_id",),
)


def _principal(role="user", organization_id="org"):
    return MCPPrincipal(
        user=SimpleNamespace(id="user", organization_id=organization_id, role=role),
        token=SimpleNamespace(id="token"),
    )


@pytest.fixture
async def form_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    forms = MasterFormRecord.__table__
    versions = MasterFormVersionRecord.__table__
    rows = MasterFormRowRevisionRecord.__table__
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda sync: forms.metadata.create_all(sync, tables=[forms, versions, rows])
            )
            await connection.execute(
                forms.insert(),
                [
                    {
                        "id": form_id,
                        "name": name,
                        "description": "Reference data",
                        "organization_id": org,
                        "active_version_number": active,
                        "created_by_user_id": "owner",
                        "created_at": NOW,
                        "updated_at": NOW,
                        "deleted_at": deleted_at,
                    }
                    for form_id, name, org, active, deleted_at in (
                        ("regions", "A Regions", "org", 2, None),
                        ("no-active", "B Empty", "org", None, None),
                        ("locked-active", "C Locked", "org", 1, None),
                        ("foreign", "D Foreign", "other", 1, None),
                        ("deleted", "E Deleted", "org", 1, NOW),
                    )
                ],
            )
            await connection.execute(
                versions.insert(),
                [
                    {
                        "id": f"{form_id}-{number}",
                        "form_id": form_id,
                        "version_number": number,
                        "version_tag": f"v{number}",
                        "status": status,
                        "schema_snapshot": SCHEMA.to_dict(),
                        "created_by_user_id": "owner",
                        "created_at": NOW,
                        "updated_at": NOW,
                    }
                    for form_id, number, status in (
                        ("regions", 1, "LOCKED"),
                        ("regions", 2, "ACTIVE"),
                        ("regions", 3, "MIGRATING"),
                        ("locked-active", 1, "LOCKED"),
                        ("foreign", 1, "ACTIVE"),
                    )
                ],
            )
            await connection.execute(
                rows.insert(),
                [
                    {
                        "id": str(number),
                        "row_id": str(number),
                        "form_id": "regions",
                        "valid_from_ver": start,
                        "sort_key": number,
                        "is_deleted": deleted,
                        "values_by_field_id": values,
                        "updated_at": NOW,
                    }
                    for number, start, deleted, values in (
                        *((n, 2, False, {"region_id": n}) for n in range(51, 1, -1)),
                        (1, 2, False, {"region_id": 1, "status": None}),
                        (0, 1, False, {"region_id": 0}),
                        (-1, 2, True, {"region_id": -1}),
                        (-2, 3, False, {"region_id": -2}),
                    )
                ],
            )
        async with AsyncSession(engine) as session:
            yield session
    finally:
        await engine.dispose()


async def test_protected_form_never_reads_samples_or_exposes_defaults(form_session, monkeypatch):
    fetch = AsyncMock(side_effect=AssertionError("Read live rows"))
    monkeypatch.setattr(master_forms.SQLFormRowStorageGateway, "list_rows", fetch)

    async def call(name, **kwargs):
        response = await router.call_tool(
            name, ToolCallSchema(arguments=kwargs), form_session, _principal(),
            None, None, access_mode="strict",
        )
        return response.result

    assert not (await call("list_master_forms", search="Reference"))["items"]
    form = await call("get_master_form", form_id="regions", sample_rows=50)
    assert form["synthetic_example"]["Статус"] == "example"
    assert "default_value" not in json.dumps(form) and "sample_rows" not in form
    assert "synthetic_example" not in await call("get_master_form", form_id="regions", sample_rows=0)


async def test_list_master_forms_pages_scoped_results_and_counts_active_rows(form_session):
    options = {"session": form_session, "principal": _principal()}
    first = await master_forms.list_master_forms(**options, search="REFERENCE", limit=0)
    assert first["items"] == [
        {
            "id": "regions",
            "name": "A Regions",
            "description": "Reference data",
            "active_version_number": 2,
            "active_version_tag": "v2",
            "has_migrating_draft": True,
            "row_count": 52,
            "updated_at": NOW.isoformat(),
        }
    ]
    second = await master_forms.list_master_forms(**options, cursor=first["next_cursor"])
    assert [item["id"] for item in second["items"]] == ["no-active", "locked-active"]
    assert second["next_cursor"] is None

    global_results = await master_forms.list_master_forms(
        session=form_session, principal=_principal(role="superadmin")
    )
    assert {item["id"] for item in global_results["items"]} == {
        "regions",
        "no-active",
        "locked-active",
        "foreign",
    }
    assert await master_forms.list_master_forms(
        session=form_session, principal=_principal(organization_id=None)
    ) == {"items": [], "next_cursor": None}


async def test_get_master_form_projects_visible_rows_with_schema_names_and_defaults(form_session):
    options = {"session": form_session, "principal": _principal(), "form_id": "regions"}
    result = await master_forms.get_master_form(**options, sample_rows=51)
    assert result["selected_version"] == {
        "version_number": 2,
        "version_tag": "v2",
        "status": "ACTIVE",
        **SCHEMA.to_dict(),
        "row_count": 52,
    }
    assert [item["status"] for item in result["versions"]] == ["MIGRATING", "ACTIVE", "LOCKED"]
    assert [row["Region ID"] for row in result["sample_rows"]] == list(range(50))
    assert list(result["sample_rows"][0]) == ["Region ID", "Статус", "Comment"]
    assert result["sample_rows"][:2] == [
        {"Region ID": 0, "Статус": "new", "Comment": None},
        {"Region ID": 1, "Статус": None, "Comment": None},
    ]

    pinned = await master_forms.get_master_form(**options, version_number=1, sample_rows=-1)
    assert pinned["selected_version"]["status"] == "LOCKED"
    assert pinned["selected_version"]["row_count"] == 1
    assert pinned["sample_rows"] == []

    draft = await master_forms.get_master_form(**options, version_number=3, sample_rows=1)
    assert draft["selected_version"]["status"] == "MIGRATING"
    assert draft["sample_rows"][0]["Region ID"] == -2


@pytest.mark.parametrize("form_id", ["foreign", "deleted", "missing"])
async def test_get_master_form_does_not_disclose_inaccessible_forms(form_session, form_id):
    with pytest.raises(AIMCPHTTPError) as error:
        await master_forms.get_master_form(
            session=form_session, principal=_principal(), form_id=form_id
        )
    assert error.value.status_code == 404
    assert error.value.detail["code"] == "MASTER_FORM_NOT_FOUND_OR_DENIED"


async def test_get_master_form_allows_global_read_and_reports_missing_version(form_session):
    options = {"session": form_session, "principal": _principal(role="superadmin")}
    result = await master_forms.get_master_form(**options, form_id="foreign")
    assert result["selected_version"]["version_number"] == 1
    empty = await master_forms.get_master_form(**options, form_id="no-active")
    assert empty["selected_version"] is None and empty["sample_rows"] == []
    with pytest.raises(AIMCPHTTPError) as error:
        await master_forms.get_master_form(**options, form_id="foreign", version_number=2)
    assert error.value.status_code == 404
    assert error.value.detail["code"] == "MASTER_FORM_VERSION_NOT_FOUND"


async def test_master_form_protocol_dispatch_and_slim_schemas(form_session, monkeypatch):
    Client = pytest.importorskip("mcp").Client
    from services.gateway.mcp_server.server import gateway_client, mcp

    async def dispatch(name, arguments):
        result = await router.call_tool(
            name, ToolCallSchema(arguments=arguments), form_session, _principal(), None, None
        )
        return result.result

    monkeypatch.setattr(gateway_client, "call_tool", dispatch)
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        for name, optional in (
            ("list_master_forms", "search"),
            ("get_master_form", "version_number"),
        ):
            assert tools[name].annotations.read_only_hint is True
            parameter = tools[name].input_schema["properties"][optional]
            assert "default" not in parameter and "anyOf" not in parameter

        listed = await client.call_tool("list_master_forms", {"search": "regions"})
        selected = await client.call_tool(
            "get_master_form", {"form_id": "regions", "sample_rows": 0}
        )
    assert json.loads(listed.content[0].text)["items"][0]["id"] == "regions"
    assert json.loads(selected.content[0].text)["selected_version"]["status"] == "ACTIVE"


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("list_master_forms", {"principal": "override"}),
        ("get_master_form", {"form_id": "regions", "session": "override"}),
        ("get_master_form", {"version_number": 1}),
    ],
)
async def test_master_form_dispatch_rejects_invalid_arguments(form_session, tool, arguments):
    with pytest.raises(AIMCPHTTPError) as error:
        await router.call_tool(
            tool, ToolCallSchema(arguments=arguments), form_session, _principal(), None, None
        )
    assert error.value.status_code == 422
    assert error.value.detail["code"] == "INVALID_ARGUMENTS"


@pytest.fixture
def graph_request(form_session, monkeypatch):
    project = SimpleNamespace(
        id="project", user_id="user", organization_id="org", variables={}, graph_revision=0
    )
    monkeypatch.setattr(graph, "get_accessible_project", AsyncMock(return_value=project))
    monkeypatch.setattr(
        graph, "load_snapshot", AsyncMock(return_value=GraphSnapshot(GraphState(), "etag"))
    )
    monkeypatch.setattr(
        preparation,
        "_available_definitions",
        AsyncMock(return_value={"ReadMasterForm": get_definition("ReadMasterForm")}),
    )

    def request(form_id, version_number):
        inputs = {"form_id": {"kind": "constant", "value": form_id}}
        if version_number != "omit":
            inputs["version_number"] = {"kind": "constant", "value": version_number}
        return {
            "session": form_session,
            "principal": _principal(role="superadmin"),
            "project_id": project.id,
            "expected_graph_revision": 0,
            "expected_graph_etag": "etag",
            "patch": {
                "add_nodes": [{"ref": "reader", "node_type": "ReadMasterForm", "inputs": inputs}]
            },
        }

    return request


@pytest.mark.parametrize(
    ("form_id", "number", "input_name"),
    [
        ("foreign", "omit", "form_id"),
        ("deleted", 1, "form_id"),
        ("missing", 1, "form_id"),
        ("regions", 3, "version_number"),
        ("regions", 4, "version_number"),
        ("no-active", "omit", "version_number"),
        ("locked-active", None, "version_number"),
    ],
)
async def test_graph_validation_reports_bad_master_form_inputs(
    graph_request, form_id, number, input_name
):
    with pytest.raises(AIMCPHTTPError) as error:
        await graph.validate_graph_changes(**graph_request(form_id, number))
    assert error.value.detail["code"] == "GRAPH_VALIDATION_FAILED"
    assert [
        (item["node_ref"], item["input"], item["code"])
        for item in error.value.detail["details"]["errors"]
    ] == [
        (
            "reader",
            input_name,
            "MASTER_FORM_NOT_FOUND_OR_DENIED"
            if input_name == "form_id"
            else "MASTER_FORM_VERSION_NOT_FOUND",
        )
    ]


@pytest.mark.parametrize("number", ["omit", None, 1, 2])
async def test_graph_validation_accepts_default_or_published_master_form_version(
    graph_request, number
):
    assert (await graph.validate_graph_changes(**graph_request("regions", number)))["valid"]


async def test_apply_graph_changes_rejects_master_form_draft_before_writing(
    graph_request, monkeypatch
):
    write = AsyncMock()
    monkeypatch.setattr(graph.ApplyGraphOperationsUseCase, "execute", write)
    with pytest.raises(AIMCPHTTPError) as error:
        await graph.apply_graph_changes(**graph_request("regions", 3))
    assert error.value.detail["details"]["errors"][0]["code"] == "MASTER_FORM_VERSION_NOT_FOUND"
    write.assert_not_awaited()
