"""Advisory static check for eager Dask patterns in touched Python code nodes."""

import ast

from src.node_dsl.core.input_values import parse_node_input_value

from .diagnostics import Diagnostic
from .state import GraphState

DASK_CODE_NODES = frozenset({"ExecutePython", "DataFrameExecCode"})
EAGER_DASK_WARNING = "CODE_NODE_EAGER_DASK"

_GROUPBY_AGGREGATIONS = frozenset(
    {
        "agg",
        "aggregate",
        "count",
        "first",
        "last",
        "max",
        "mean",
        "median",
        "min",
        "nunique",
        "prod",
        "size",
        "std",
        "sum",
        "var",
    }
)
_ROW_ITERATION_MESSAGE = (
    "Row iteration computes every partition in Python; use vectorized Dask column operations "
    "such as assign, where or the .str and .dt accessors instead."
)
_MESSAGES = {
    "compute": (
        "compute() materializes data in worker memory; keep the expression lazy (the only "
        "accepted use is a small final aggregate for json_out or output_variables in "
        "ExecutePython)."
    ),
    "persist": (
        "persist() holds every partition in worker memory; return the lazy expression, because DVT "
        "passes outputs between nodes lazily and the sink computes the graph."
    ),
    "iterrows": _ROW_ITERATION_MESSAGE,
    "itertuples": _ROW_ITERATION_MESSAGE,
    "repartition_single": (
        "repartition to one partition removes parallelism and holds all rows together; keep the "
        "partitions, because writers already produce one file when asked."
    ),
    "reset_index_drop": (
        "reset_index(drop=True) restarts the index in every partition; keep the existing index "
        "instead."
    ),
    "reset_index": (
        "reset_index() restarts the index in every partition; use it only directly after "
        "groupby(...).agg(...) to turn the group keys into columns."
    ),
}


def _is_constant(node: ast.expr, value: object) -> bool:
    return (
        isinstance(node, ast.Constant) and type(node.value) is type(value) and node.value == value
    )


def _is_groupby_aggregation(node: ast.expr) -> bool:
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _GROUPBY_AGGREGATIONS
    ):
        return False
    receiver = node.func.value
    while isinstance(receiver, (ast.Subscript, ast.Attribute)):
        receiver = receiver.value
    return (
        isinstance(receiver, ast.Call)
        and isinstance(receiver.func, ast.Attribute)
        and receiver.func.attr == "groupby"
    )


def _has_keyword(call: ast.Call, name: str, value: object) -> bool:
    return any(kw.arg == name and _is_constant(kw.value, value) for kw in call.keywords)


def _groupby_result_names(tree: ast.AST) -> set[str]:
    """Names whose every binding is `name = <groupby aggregation>`."""
    accepted: set[str] = set()
    qualifying_targets: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and _is_groupby_aggregation(node.value)
        ):
            accepted.add(node.targets[0].id)
            qualifying_targets.add(id(node.targets[0]))
    rejected = {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Store)
        and id(node) not in qualifying_targets
    }
    return accepted - rejected


def _is_groupby_result(node: ast.expr, groupby_names: set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in groupby_names
    return _is_groupby_aggregation(node)


def _pattern(call: ast.Call, groupby_names: set[str]) -> str | None:
    if not isinstance(call.func, ast.Attribute):
        return None
    name = call.func.attr
    if name in {"compute", "persist", "iterrows", "itertuples"}:
        return name
    if name == "repartition":
        single = _has_keyword(call, "npartitions", 1) or (
            bool(call.args) and _is_constant(call.args[0], 1)
        )
        return "repartition_single" if single else None
    if name == "reset_index" and _has_keyword(call, "drop", True):
        return "reset_index_drop"
    if name == "reset_index" and not _is_groupby_result(call.func.value, groupby_names):
        return "reset_index"
    return None


def eager_dask_patterns(code: str) -> list[tuple[str, int]]:
    """Return (pattern, line) pairs; code that does not parse yields none."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return []
    groupby_names = _groupby_result_names(tree)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            pattern = _pattern(node, groupby_names)
            if pattern is not None:
                found.append((node.lineno, node.col_offset, pattern))
    return [(pattern, line) for line, _, pattern in sorted(found)]


def eager_dask_warnings(graph: GraphState, touched_node_ids: set[str]) -> list[Diagnostic]:
    warnings: list[Diagnostic] = []
    for node_id in sorted(touched_node_ids):
        node = graph.nodes.get(node_id)
        if node is None or node.node_type not in DASK_CODE_NODES:
            continue
        parsed = parse_node_input_value(node.inputs.get("code"))
        if parsed is None or parsed.dvt_type != "const" or not isinstance(parsed.value, str):
            continue
        for pattern, line in eager_dask_patterns(parsed.value):
            warnings.append(
                {
                    "code": EAGER_DASK_WARNING,
                    "node_id": node_id,
                    "input": "code",
                    "pattern": pattern,
                    "line": line,
                    "message": _MESSAGES[pattern],
                }
            )
    return warnings
