from collections.abc import Callable
from datetime import UTC, datetime
from uuid import uuid4

from src.node_dsl.input_expressions.run_clock import business_time, planned_time
from src.node_dsl.input_expressions.types import EnvironmentGlobalDefinition

DEFAULT_ENVIRONMENT_GLOBALS: dict[str, tuple[Callable, EnvironmentGlobalDefinition]] = {
    "len": (len, EnvironmentGlobalDefinition(
        name="len",
        expression="len",
        description="Length of an object",
    )),
    "uuid": (lambda: str(uuid4()), EnvironmentGlobalDefinition(
        name="uuid",
        expression="uuid",
        description="Generate UUID4 string",
    )),
    "planned_time": (planned_time, EnvironmentGlobalDefinition(
        name="planned_time",
        expression="planned_time",
        description="Planned UTC instant across retries and child runs, or original queue time for manual runs",
    )),
    "business_time": (business_time, EnvironmentGlobalDefinition(
        name="business_time",
        expression="business_time",
        description="Planned time in the supplied IANA zone, e.g. business_time('Europe/Berlin')",
    )),
    "now": (datetime.now, EnvironmentGlobalDefinition(
        name="now",
        expression="now",
        description="Current time",
    )),
    "utcnow": (lambda: datetime.now(tz=UTC), EnvironmentGlobalDefinition(
        name="utcnow",
        expression="utcnow",
        description="Current time in UTC",
    ))
}
