"""GET /api/v1/commands/vocabulary serves the MOR-5020 fixture at runtime.

The vocabulary endpoint and the checked-in fixture must agree -- both are
built by ``rigplane.web.command_vocabulary.build_command_vocabulary``
(``.github/scripts/gen-command-vocabulary.py --check`` keeps the file fresh;
this test keeps the endpoint from drifting from the file).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from rigplane.web.server import WebConfig, WebServer

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = REPO_ROOT / "contracts" / "command-vocabulary.json"


@pytest.fixture
async def server() -> AsyncIterator[WebServer]:
    config = WebConfig(
        host="127.0.0.1",
        port=0,
        keepalive_interval=9999.0,
        radio_model="IC-7610",
    )
    srv = WebServer(None, config)
    await srv.start()
    try:
        yield srv
    finally:
        await srv.stop()


def _addr(srv: WebServer) -> tuple[str, int]:
    assert srv._server is not None  # noqa: SLF001
    host, port = srv._server.sockets[0].getsockname()[:2]  # noqa: SLF001
    return str(host), int(port)


async def test_vocabulary_endpoint_matches_checked_in_fixture(
    server: WebServer,
) -> None:
    import aiohttp

    host, port = _addr(server)
    async with (
        aiohttp.ClientSession() as session,
        session.get(f"http://{host}:{port}/api/v1/commands/vocabulary") as resp,
    ):
        assert resp.status == 200
        assert resp.content_type == "application/json"
        served = await resp.json()

    published = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert served["commands"] == published["commands"]
    assert served["metadata"] == published["metadata"]
    assert served["source"] == published["source"]


async def test_vocabulary_shape_contract(server: WebServer) -> None:
    import aiohttp

    host, port = _addr(server)
    async with (
        aiohttp.ClientSession() as session,
        session.get(f"http://{host}:{port}/api/v1/commands/vocabulary") as resp,
    ):
        body = await resp.json()

    assert set(body) == {"generator", "source", "commands", "metadata"}
    commands = body["commands"]
    metadata = body["metadata"]
    assert "set_freq" in commands and "set_freq" in metadata
    # Every published name has metadata; unclassified names are forbidden.
    assert set(commands) == set(metadata)
    for name, entry in metadata.items():
        assert entry["effect_class"] in {
            "read",
            "switch",
            "power",
            "radio_write",
            "forbidden",
        }, name
