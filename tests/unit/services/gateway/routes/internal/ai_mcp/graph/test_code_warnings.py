from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.gateway.routes.internal.ai_mcp.graph import impl as graph, preparation
from services.gateway.routes.internal.ai_mcp.graph.code_warnings import eager_dask_warnings
from services.gateway.routes.internal.ai_mcp.graph.snapshot import compute_graph_etag
from services.gateway.routes.internal.ai_mcp.graph.state import GraphState, NodeState

from src.crud import graph as graph_crud
from src.modules.pipeline_graph.infra.db_models import GraphNodeRecord
from src.node_dsl import get_definition
from src.node_dsl.core.input_values import NodeInputConstantValue, NodeInputExpressionValue


def _code_node(node_id: str, code: str, node_type: str = "ExecutePython") -> NodeState:
    return NodeState(
        id=node_id,
        node_type=node_type,
        inputs={
            "code": NodeInputConstantValue.model_validate({"__dvt_type": "const", "value": code})
        },
    )


def _patterns(code: str, node_type: str = "ExecutePython") -> list[tuple[str, int]]:
    state = GraphState(nodes={"node": _code_node("node", code, node_type)})
    return [(item["pattern"], item["line"]) for item in eager_dask_warnings(state, {"node"})]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("total = df_in['x'].sum().compute()", [("compute", 1)]),
        ("df_out = df_in.persist()", [("persist", 1)]),
        ("for row in df_in.iterrows():\n    pass\ndf_out = df_in", [("iterrows", 1)]),
        ("rows = list(df_in.itertuples())", [("itertuples", 1)]),
        ("df_out = df_in.repartition(npartitions=1)", [("repartition_single", 1)]),
        ("df_out = df_in.repartition(1)", [("repartition_single", 1)]),
        ("df_out = df_in.reset_index(drop=True)", [("reset_index_drop", 1)]),
        ("df_out = df_in.reset_index()", [("reset_index", 1)]),
        (
            "a = df_in.groupby('g').agg(t=('x', 'sum'))\na = a[a['t'] > 0]\ndf_out = a.reset_index()",
            [("reset_index", 3)],
        ),
        (
            "a = df_in.groupby('g').agg(t=('x', 'sum'))\ndf_out = a.reset_index(drop=True)",
            [("reset_index_drop", 2)],
        ),
        ("df_out = df_in.groupby('g').x.sum().reset_index(drop=True)", [("reset_index_drop", 1)]),
        ("df_out = frame.reset_index()", [("reset_index", 1)]),
        (
            "df_out = df_in.groupby('g').agg(total=('x', 'sum')).reset_index(drop=True)",
            [("reset_index_drop", 1)],
        ),
        (
            "pdf = df_in.compute()\ndf_out = dd.from_pandas(pdf, 1).repartition(npartitions=1)",
            [("compute", 1), ("repartition_single", 2)],
        ),
    ],
)
def test_each_eager_pattern_warns_with_its_line(code, expected):
    assert _patterns(code) == expected


@pytest.mark.parametrize(
    "code",
    [
        "df_out = df_in.groupby('g').agg(total=('x', 'sum')).reset_index()",
        "df_out = df_in.groupby('g')['x'].sum().reset_index()",
        "df_out = df_in.groupby('g').x.sum().reset_index()",
        "a = df_in.groupby('g').agg(t=('x', 'sum'))\ndf_out = a.reset_index()",
        "df_out = df_in.groupby(['g', 'h']).size().reset_index()",
        "# do not call .compute() or .reset_index() here\ndf_out = df_in",
        "note = 'df_in.compute() and df_in.repartition(npartitions=1)'\ndf_out = df_in",
        "df_out = df_in.repartition(npartitions=4)",
        "import pandas as pd\ndf_out = pd.DataFrame(rows)",
    ],
)
def test_lazy_code_comments_and_strings_do_not_warn(code):
    assert _patterns(code) == []


@pytest.mark.parametrize(
    "code",
    ["df_out = df_in.compute(", "df_out = df_in.compute()\n  df_out = df_in", "x = '\0'.compute()"],
)
def test_unparsable_code_yields_no_warning(code):
    assert _patterns(code) == []


def test_warning_payload_carries_location_and_lazy_alternative():
    warnings = eager_dask_warnings(
        GraphState(nodes={"node": _code_node("node", "x = 1\nn = df_in.shape[0].compute()")}),
        {"node"},
    )

    assert len(warnings) == 1
    warning = warnings[0]
    assert {key: value for key, value in warning.items() if key != "message"} == {
        "code": "CODE_NODE_EAGER_DASK",
        "node_id": "node",
        "input": "code",
        "pattern": "compute",
        "line": 2,
    }
    assert "json_out" in warning["message"] and "ExecutePython" in warning["message"]


def test_only_touched_python_code_nodes_with_constant_code_are_inspected():
    code = "df_out = df_in.compute()"
    expression_node = NodeState(
        id="expression",
        node_type="ExecutePython",
        inputs={
            "code": NodeInputExpressionValue.model_validate(
                {"__dvt_type": "expr", "value": code, "expression_kind": "single"}
            )
        },
    )
    state = GraphState(
        nodes={
            "untouched": _code_node("untouched", code),
            "frame": _code_node("frame", code, "DataFrameExecCode"),
            "sql": _code_node("sql", "SELECT 1 -- df_in.compute()", "ExecuteSQL"),
            "sql_python_text": _code_node("sql_python_text", code, "ExecuteSQL"),
            "expression": expression_node,
        }
    )

    warnings = eager_dask_warnings(state, {"frame", "sql", "sql_python_text", "expression"})

    assert [(item["node_id"], item["pattern"]) for item in warnings] == [("frame", "compute")]


@pytest.fixture
def context(monkeypatch):
    project = SimpleNamespace(
        id="project", user_id="user", organization_id="org", variables={}, graph_revision=0
    )
    principal = SimpleNamespace(user=SimpleNamespace(id="user"), token=SimpleNamespace(id="token"))
    existing = GraphNodeRecord(
        ui_id="existing-code",
        type="custom",
        name="ExecutePython",
        display_name="Existing code",
        comment="Existing custom code.",
        position_x=40,
        position_y=40,
        project_id=project.id,
        organization_id=project.organization_id,
        user_id=project.user_id,
        input_values={"code": {"__dvt_type": "const", "value": "df_out = df_in.persist()"}},
    )
    monkeypatch.setattr(graph, "get_accessible_project", AsyncMock(return_value=project))
    monkeypatch.setattr(graph_crud, "get_graph_by", AsyncMock(return_value=([existing], [], [])))
    monkeypatch.setattr(
        preparation,
        "_available_definitions",
        AsyncMock(return_value={"ExecutePython": get_definition("ExecutePython")}),
    )
    return AsyncMock(), principal, project, existing


def _code_patch() -> dict:
    return {
        "add_nodes": [
            {
                "ref": "calc",
                "node_type": "ExecutePython",
                "comment": "No built-in node returns this aggregate.",
                "inputs": {
                    "code": {
                        "kind": "constant",
                        "value": "x = 1\ndf_out = df_in.reset_index(drop=True)",
                    }
                },
            }
        ],
        "update_nodes": [
            {
                "id": "existing-code",
                "inputs": {"code": {"kind": "constant", "value": "df_out = df_in.compute()"}},
            }
        ],
    }


def _eager_warnings(result: dict) -> list[dict]:
    return [
        {key: value for key, value in item.items() if key != "message"}
        for item in result["warnings"]
        if item["code"] == "CODE_NODE_EAGER_DASK"
    ]


EXPECTED_RESPONSE_WARNINGS = [
    {
        "code": "CODE_NODE_EAGER_DASK",
        "node_ref": "calc",
        "input": "code",
        "pattern": "reset_index_drop",
        "line": 2,
    },
    {
        "code": "CODE_NODE_EAGER_DASK",
        "node_id": "existing-code",
        "input": "code",
        "pattern": "compute",
        "line": 1,
    },
]


@pytest.mark.asyncio
async def test_validate_reports_eager_dask_warnings_with_node_references(context):
    session, principal, project, existing = context

    result = await graph.validate_graph_changes(
        session=session,
        principal=principal,
        project_id=project.id,
        expected_graph_revision=0,
        expected_graph_etag=compute_graph_etag([existing], [], []),
        patch=_code_patch(),
    )

    assert result["valid"] is True
    assert sorted(_eager_warnings(result), key=lambda item: item["pattern"]) == sorted(
        EXPECTED_RESPONSE_WARNINGS, key=lambda item: item["pattern"]
    )


@pytest.mark.asyncio
async def test_apply_returns_eager_dask_warnings_and_still_applies(context, monkeypatch):
    session, principal, project, existing = context
    use_case = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(model_dump=lambda mode: {}))
    )
    monkeypatch.setattr(graph, "ApplyGraphOperationsUseCase", lambda: use_case)

    result = await graph.apply_graph_changes(
        session=session,
        principal=principal,
        project_id=project.id,
        expected_graph_revision=0,
        expected_graph_etag=compute_graph_etag([existing], [], []),
        patch=_code_patch(),
    )

    use_case.execute.assert_awaited_once()
    assert sorted(_eager_warnings(result), key=lambda item: item["pattern"]) == sorted(
        EXPECTED_RESPONSE_WARNINGS, key=lambda item: item["pattern"]
    )
