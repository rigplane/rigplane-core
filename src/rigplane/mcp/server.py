"""``rigplane-mcp``: an MCP stdio server for a running rigplane web instance.

The server is a thin, honest client of the rigplane web API. It never talks
to a radio directly: every operation rides ``POST /api/v1/commands`` -- the
same command path the web UI uses, with the same admission, ordering, TX
safety and refusal semantics -- and every read rides ``GET /api/v1/state``.
The tool table is derived per radio (see ``tools.py``): the published
command vocabulary intersected with the live capability set, with forbidden
commands excluded. A radio without a capability sees no tool that requires
it; no tool table is hardcoded per model.

Usage::

    rigplane web ...                 # or an already-running instance
    rigplane-mcp --url http://127.0.0.1:8080

Configure as an MCP server (Claude Desktop / any stdio MCP host)::

    {"command": "rigplane-mcp", "args": ["--url", "http://127.0.0.1:8080"]}
"""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any

import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from .client import CommandFailed, CommandRefused, RigplaneWebClient
from .tools import derive_tools

#: Read/meta tools that exist independently of the command vocabulary.
#: ``tests/test_mcp_tools.py`` guards that none collides with a command name.
META_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "get_state",
        "description": (
            "The projected radio state document (``GET /api/v1/state``): "
            "frequency, mode, meters, VFOs and every published field."
        ),
        "inputSchema": {"type": "object", "properties": {}, "required": []},
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
        },
    },
    {
        "name": "get_capabilities",
        "description": (
            "The radio's published capabilities document "
            "(``GET /api/v1/capabilities``): model, capability list, "
            "receiver count and audio/scope support."
        ),
        "inputSchema": {"type": "object", "properties": {}, "required": []},
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
        },
    },
    {
        "name": "get_info",
        "description": ("The connection/model info document (``GET /api/v1/info``)."),
        "inputSchema": {"type": "object", "properties": {}, "required": []},
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
        },
    },
)

_META_PATHS = {
    "get_state": "state",
    "get_capabilities": "capabilities",
    "get_info": "info",
}


class RigplaneMcpServer:
    """Owns one MCP ``Server`` bound to one rigplane web instance."""

    def __init__(self, client: RigplaneWebClient) -> None:
        self._client = client
        self._command_tools: list[dict[str, Any]] | None = None
        self._server: Server = Server(
            "rigplane",
            instructions=(
                "Control the rigplane-managed transceiver. Every tool here "
                "is a rigplane web command: the same safe, queued command "
                "path the web UI uses. Read current state with get_state "
                "before changing controls."
            ),
            on_list_tools=lambda ctx, params: self._on_list_tools(params),
            on_call_tool=lambda ctx, params: self._on_call_tool(params),
        )

    # -- tool table ---------------------------------------------------------

    async def _refresh(self) -> list[dict[str, Any]]:
        capabilities_doc, vocabulary = await asyncio.gather(
            self._client.get_capabilities(),
            self._client.get_command_vocabulary(),
        )
        capabilities = set(capabilities_doc.get("capabilities") or [])
        self._command_tools = derive_tools(vocabulary, capabilities)
        return self._command_tools

    async def _tools(self) -> list[dict[str, Any]]:
        if self._command_tools is None:
            return await self._refresh()
        return self._command_tools

    # -- handlers -----------------------------------------------------------

    async def list_tools(self) -> list[types.Tool]:
        table = await self._tools()
        return [types.Tool.model_validate(entry) for entry in (*table, *META_TOOLS)]

    async def _on_list_tools(
        self, _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=await self.list_tools())

    async def _on_call_tool(
        self, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        return await self.call_tool(params.name, params.arguments)

    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None
    ) -> types.CallToolResult:
        params = dict(arguments or {})
        try:
            if name in _META_PATHS:
                payload = await getattr(self._client, f"get_{_META_PATHS[name]}")()
                return _ok(payload)
            await self._tools()  # ensure the table is loaded for gating
            if self._command_tools is None or not any(
                tool["name"] == name for tool in self._command_tools
            ):
                return _refused(
                    f"unknown_or_gated_tool: {name!r} is not offered for "
                    "this radio's capability set"
                )
            result = await self._client.execute_command(name, params)
            return _ok(result)
        except (CommandRefused, CommandFailed) as exc:
            return _refused(f"{exc.error}: {exc.message}" if exc.message else exc.error)
        except ConnectionError as exc:
            return _refused(f"connection_error: {exc}")

    def mcp_server(self) -> Server:
        return self._server

    async def serve_stdio(self) -> None:
        async with stdio_server() as (read, write):
            await self._server.run(
                read,
                write,
                self._server.create_initialization_options(),
            )


def _ok(payload: dict[str, Any]) -> types.CallToolResult:
    text = json.dumps(payload, ensure_ascii=False, default=str)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=payload,
        is_error=False,
    )


def _refused(message: str) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=message)],
        is_error=True,
    )


async def _amain(url: str) -> None:
    client = RigplaneWebClient(url)
    try:
        await RigplaneMcpServer(client).serve_stdio()
    finally:
        await client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rigplane-mcp",
        description="Serve rigplane's command path as an MCP stdio server.",
    )
    parser.add_argument(
        "--url",
        default="http://127.0.0.1:8080",
        help=("base URL of the running rigplane web server (default: %(default)s)"),
    )
    args = parser.parse_args(argv)
    try:
        asyncio.run(_amain(args.url))
    except KeyboardInterrupt:
        pass
    return 0
