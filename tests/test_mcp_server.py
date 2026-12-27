"""RigplaneMcpServer round-trips over a stub web instance (hardware-free).

The stub serves the four endpoints the MCP tier consumes, so this exercises
gating, POST mapping, error mapping and the meta tools without a radio.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import pytest

from rigplane.mcp.client import RigplaneWebClient
from rigplane.mcp.server import RigplaneMcpServer

_CAPABILITIES = {"model": "IC-7610", "capabilities": ["dual_rx", "scan"]}
_VOCAB = {
    "generator": ".github/scripts/gen-command-vocabulary.py",
    "source": "test",
    "commands": {
        "set_freq": None,
        "quick_split": None,
        "ptt": None,
        "set_tsql_freq": None,
    },
    "metadata": {
        "set_freq": {
            "effect_class": "radio_write",
            "params": [{"name": "freq_hz", "kind": "integer", "required": True}],
            "state_field": "freq",
        },
        "quick_split": {
            "effect_class": "switch",
            "params": [],
            "state_field": None,
        },
        "ptt": {
            "effect_class": "forbidden",
            "params": [],
            "state_field": "ptt",
        },
        "set_tsql_freq": {
            "effect_class": "radio_write",
            "params": [{"name": "freq_hz", "kind": "integer", "required": True}],
            "state_field": None,
        },
    },
}
_SEEN: list = []


async def _app_factory():
    from aiohttp import web

    app = web.Application()

    async def caps(request: web.Request) -> web.Response:
        return web.json_response(_CAPABILITIES)

    async def vocab(request: web.Request) -> web.Response:
        return web.json_response(_VOCAB)

    async def state(request: web.Request) -> web.Response:
        return web.json_response({"freq": 14_270_000})

    async def commands(request: web.Request) -> web.Response:
        body = await request.json()
        _SEEN.append(body)
        if body["name"] == "set_freq" and body["params"].get("freq_hz") == 99:
            return web.json_response(
                {
                    "ok": False,
                    "name": "set_freq",
                    "error": "validation",
                    "message": "out of range",
                }
            )
        if body["name"] == "ptt":
            return web.json_response(
                {"error": "forbidden_command", "message": "ptt via command path"},
                status=403,
            )
        return web.json_response(
            {"ok": True, "name": body["name"], "result": {"echo": body["params"]}}
        )

    app.router.add_get("/api/v1/capabilities", caps)
    app.router.add_get("/api/v1/commands/vocabulary", vocab)
    app.router.add_get("/api/v1/state", state)
    app.router.add_post("/api/v1/commands", commands)
    return app


@pytest.fixture
async def mcp() -> AsyncIterator[RigplaneMcpServer]:
    from aiohttp import web

    app = await _app_factory()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    client = RigplaneWebClient(f"http://127.0.0.1:{port}")
    yield RigplaneMcpServer(client)
    await client.close()
    await runner.cleanup()


async def test_list_tools_is_capability_derived(mcp: RigplaneMcpServer) -> None:
    names = {tool.name for tool in await mcp.list_tools()}
    # gated in: set_freq (no gate) + quick_split (dual_rx is live)
    assert "set_freq" in names and "quick_split" in names
    # gated out: tsql capability not in the stub's live set
    assert "set_tsql_freq" not in names
    # forbidden never surfaces regardless of capabilities
    assert "ptt" not in names
    # meta tools always present
    assert {"get_state", "get_capabilities", "get_info"} <= names


async def test_call_tool_posts_to_the_command_path(mcp: RigplaneMcpServer) -> None:
    result = await mcp.call_tool("set_freq", {"freq_hz": 14_270_000})
    assert result.is_error is False
    payload = json.loads(result.content[0].text)
    assert payload == {"echo": {"freq_hz": 14_270_000}}
    assert _SEEN[-1] == {"name": "set_freq", "params": {"freq_hz": 14_270_000}}


async def test_gated_tool_refused_before_the_wire(mcp: RigplaneMcpServer) -> None:
    before = len(_SEEN)
    result = await mcp.call_tool("set_tsql_freq", {"freq_hz": 6700})
    assert result.is_error is True
    assert "unknown_or_gated_tool" in result.content[0].text
    assert len(_SEEN) == before  # never reached POST /api/v1/commands


async def test_server_side_refusal_maps_to_tool_error(mcp: RigplaneMcpServer) -> None:
    result = await mcp.call_tool("set_freq", {"freq_hz": 99})
    assert result.is_error is True
    assert "validation" in result.content[0].text


async def test_meta_tool_reads_state_endpoint(mcp: RigplaneMcpServer) -> None:
    result = await mcp.call_tool("get_state", None)
    assert result.is_error is False
    assert json.loads(result.content[0].text)["freq"] == 14_270_000
