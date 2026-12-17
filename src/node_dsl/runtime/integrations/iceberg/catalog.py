"""Catalog access and filter parsing for nodes working with Apache Iceberg tables."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from db_connection.connectors.iceberg import (
    build_iceberg_catalog_properties,
    resolve_iceberg_catalog_properties,
)
from pyiceberg.expressions import AlwaysTrue, BooleanExpression
from pyiceberg.expressions.parser import parse as parse_row_filter


def _plain_mapping(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="python")
    return dict(value)


@contextmanager
def open_catalog(properties: Any, secrets: Any) -> Iterator[Any]:
    """Create the pyiceberg catalog described by a stored Iceberg connection."""
    raw_properties = _plain_mapping(properties)
    catalog_props = resolve_iceberg_catalog_properties(raw_properties)
    config = build_iceberg_catalog_properties(raw_properties, _plain_mapping(secrets))
    if catalog_props.catalog_type == "sql":
        from pyiceberg.catalog.sql import SqlCatalog as catalog_class
    else:
        from pyiceberg.catalog.rest import RestCatalog as catalog_class
    # The class is instantiated directly, as db-connection does, so ~/.pyiceberg.yaml and
    # PYICEBERG_* environment variables never change a stored connection.
    catalog = catalog_class(catalog_props.catalog_name, **config)
    try:
        yield catalog
    finally:
        catalog.close()


def parse_filter(expression: str | None, *, field_name: str = "row_filter") -> BooleanExpression:
    """Parse a pyiceberg filter expression; an empty value matches every row."""
    if expression is None or not expression.strip():
        return AlwaysTrue()
    try:
        return parse_row_filter(expression)
    except Exception as exc:
        raise ValueError(f"Invalid Iceberg {field_name} {expression!r}: {exc}") from exc
