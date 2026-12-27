"""MCP (Model Context Protocol) server for rigplane -- optional extra.

Install with ``pip install "rigplane[mcp]"``. Requires a running
``rigplane web`` instance; the MCP server exposes that instance's command
path to MCP-capable agents. See ``server.py`` for the tool model and the
module docstring of ``tools.py`` for how the table is derived from the
radio's published capabilities.
"""

from __future__ import annotations

from .client import CommandFailed, CommandRefused, RigplaneWebClient
from .server import RigplaneMcpServer, main
from .tools import derive_tools, input_schema, is_offerable

__all__ = [
    "CommandFailed",
    "CommandRefused",
    "RigplaneMcpServer",
    "RigplaneWebClient",
    "derive_tools",
    "input_schema",
    "is_offerable",
    "main",
]
