"""Decides which errors reach the calling agent.

The server runs with `mask_error_details=True`, so an unexpected failure (a Cosmos, ARM or
storage error, which can carry resource ids, endpoints and request ids) is reduced to a
generic message. The errors this code raises on purpose for the caller -- a bad argument,
a missing collection, "disable the user first" -- are `ValueError`s written for the agent
to read; `ToolRegistrar` turns exactly those into `ToolError`s, which FastMCP passes through.
"""

from __future__ import annotations

import functools

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError


class ToolRegistrar:
    """Stands in for the FastMCP instance in each module's `register()`."""

    def __init__(self, mcp: FastMCP):
        self._mcp = mcp

    def tool(self, fn=None, **kwargs):
        def decorate(f):
            @functools.wraps(f)
            def wrapper(*args, **kw):
                try:
                    return f(*args, **kw)
                except ValueError as e:  # includes UserError, SchemaValidationError, CapacityError
                    raise ToolError(str(e)) from e

            return self._mcp.tool(wrapper, **kwargs)

        return decorate(fn) if fn is not None else decorate
