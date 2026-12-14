"""MCP tool call entrypoint that the Gateway calls in-process."""

from .impl import call_tool

__all__ = ["call_tool"]
