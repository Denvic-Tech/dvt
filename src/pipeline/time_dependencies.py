"""Identify paths that must not restore another execution's clock-dependent output."""
import re
from collections.abc import Mapping

from src.node_dsl.core.input_values.types import NodeInputConstantValue, NodeInputExpressionValue
from src.pipeline.graph_utils import find_all_dependents
from src.pipeline.types import Pipeline

_CLOCK = re.compile(r"\b(?:planned_time|business_time)\b")


def _uses_clock(value: object) -> bool:
    if isinstance(value, NodeInputExpressionValue):
        return bool(_CLOCK.search(value.value))
    if isinstance(value, NodeInputConstantValue):
        return _uses_clock(value.value)
    if isinstance(value, Mapping):
        if value.get("__dvt_type") == "expr":
            return bool(_CLOCK.search(str(value.get("value", ""))))
        return any(_uses_clock(child) for child in value.values())
    if isinstance(value, (list, tuple)):
        return any(_uses_clock(child) for child in value)
    # SQL and other node-specific template engines may retain templates as strings.
    return isinstance(value, str) and "{{" in value and bool(_CLOCK.search(value))


def clock_dependencies(pipeline: Pipeline) -> set[str]:
    direct = [key for key, node in pipeline.items() if _uses_clock(node.inputs)]
    return find_all_dependents(pipeline, direct) if direct else set()
