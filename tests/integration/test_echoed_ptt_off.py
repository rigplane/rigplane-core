"""MOR-7035: an echoed PTT-off over the whole stack (web, rigctld, authority).

A radio that confirms a write with the write's own frame ends its transmission
normally: "receive" comes from its own answer, soon, and the next key goes out.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from integration.test_tx_under_fault_matrix import (
    _RigctldKeyClient,
    _stand_up_stack,
    _tear_down_stack,
    _wait_ptt,
    _wait_ptt_observed,
    _WsKeyClient,
)

from rigplane.core.tx_observation import OBSERVED_PTT_PATH, ObservedPtt
from rigplane.testing.timing import await_until

pytestmark = pytest.mark.mock_integration


@pytest.mark.realtime(reason="real UDP simulator and real poll timing")
@pytest.mark.parametrize("lane", ["ws", "rigctld"])
async def test_an_echoed_off_shows_receive_from_the_radios_answer_only(
    lane: str, tmp_path: Path
) -> None:
    stack = await _stand_up_stack(
        tmp_path,
        loss="hold",
        tot_seconds=30,
        unsolicited=False,
        sim_options={"write_confirmation": "echo"},
    )
    seen: list[tuple[str, object]] = []
    unsubscribe = stack.web.command_state_store.subscribe_observations(
        lambda observation: (
            seen.append((observation.source.source, observation.value))
            if observation.path == OBSERVED_PTT_PATH
            else None
        )
    )
    client: _WsKeyClient | _RigctldKeyClient
    if lane == "ws":
        client = _WsKeyClient("127.0.0.1", stack.web.port)
    else:
        client = _RigctldKeyClient("127.0.0.1", stack.rigctld_port)
    try:
        await _wait_ptt_observed(stack.web, 20)
        await client.connect()
        for press in ("first", "second"):
            # The second key follows the release at once.
            if isinstance(client, _WsKeyClient):
                assert await client.key(press)
            else:
                assert await client.key()
            await _wait_ptt(stack.sim, True, 5)
            assert ("write_echo", ObservedPtt.ON) in seen
            seen.clear()
            if isinstance(client, _WsKeyClient):
                assert (await client.command(f"{press}-off", "ptt_off")).get("ok")
            else:
                assert await client.unkey()
            await _wait_ptt(stack.sim, False, 5)
        await await_until(
            lambda: ("poll_response", ObservedPtt.OFF) in seen,
            timeout=5,
            description="the radio's own receive answer",
        )
        assert ("write_echo", ObservedPtt.OFF) not in seen
    finally:
        unsubscribe()
        await client.close()
        await _tear_down_stack(stack)
