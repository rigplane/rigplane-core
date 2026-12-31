"""MOR-6926: a CAT program cannot end, or deny, somebody else's transmission.

The production stack over the LAN simulator. One client holds the key: a web
session or a CAT program. A second CAT program sends ``T 0``, as WSJT-X does
whenever its rig connection shuts down.

FAKE RADIO ONLY — the simulator; nothing here can key a real radio.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

# Make tests/integration/ importable.
sys.path.insert(0, str(Path(__file__).parent))

from rigplane.testing.timing import await_until  # noqa: E402
from test_release_repeats_end import (  # noqa: E402, F401
    _GATE_TIMEOUT_S,
    _LEASE_BUDGET_S,
    _KeyClient,
    _Stack,
    _connect_lane_client,
    _hold_ptt,
    _SETTLE_S,
    _unkey,
    _wait_ptt,
    keyed,
)

pytestmark = [
    pytest.mark.mock_integration,
    pytest.mark.realtime(reason="real UDP simulator and TCP CAT clients"),
]


class _Program:
    """A CAT program on its own TCP connection."""

    def __init__(self, client: _KeyClient) -> None:
        self._client = client

    async def ask(self, line: str) -> str:
        reader, writer = self._client._reader, self._client._writer  # type: ignore[union-attr]  # noqa: SLF001
        writer.write(f"{line}\n".encode())
        await writer.drain()
        answer = await asyncio.wait_for(reader.readline(), _GATE_TIMEOUT_S)
        return bytes(answer).decode().strip()


@pytest.fixture
async def second(
    keyed: tuple[_Stack, _KeyClient],  # noqa: F811
) -> AsyncIterator[_Program]:
    client = await _connect_lane_client(keyed[0], "rigctld")
    try:
        yield _Program(client)
    finally:
        await client.close()


async def test_off_from_another_program_is_refused_and_tells_the_truth(
    keyed: tuple[_Stack, _KeyClient],  # noqa: F811
    second: _Program,
) -> None:
    stack, holder = keyed
    sim, composition = stack.sim, stack.composition
    await await_until(
        lambda: composition.radio_tx_since(0.0),
        timeout=_GATE_TIMEOUT_S,
        description="Core to read the radio in transmit",
    )
    assert await second.ask("T 0") == "RPRT -9"
    assert await second.ask("t") == "1"
    assert [w for w in await _hold_ptt(sim, True, _SETTLE_S) if not w[1]] == []

    await _unkey(holder)
    await _wait_ptt(sim, False, _LEASE_BUDGET_S)
    # Read before the off: its own success would answer the ``t`` after it.
    async with asyncio.timeout(_GATE_TIMEOUT_S):
        while await second.ask("t") != "0":
            await asyncio.sleep(0.05)
    assert await second.ask("T 0") == "RPRT 0"
