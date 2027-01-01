"""MOR-7035: an echoed PTT-off over the whole stack (web, rigctld, authority).

A radio that confirms a write with the write's own frame ends its transmission
normally: "receive" comes from its own answer, soon, and the next key goes out.
If it kept transmitting, the page is told so, and UNKEY sends the off again.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from integration.test_tx_under_fault_matrix import (
    _http_json,
    _RigctldKeyClient,
    _stand_up_stack,
    _tear_down_stack,
    _wait_ptt,
    _wait_ptt_observed,
    _WsKeyClient,
)

from rigplane.core.tx_observation import (
    OBSERVED_PTT_PATH,
    ObservedPtt,
)
from rigplane.runtime.managed_tx_authority import ReleaseVerdict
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
            if isinstance(client, _WsKeyClient):
                assert (await client.command(f"{press}-off", "ptt_off")).get("ok")
            else:
                assert await client.unkey()
            await _wait_ptt(stack.sim, False, 5)
        seen_before = len(seen)
        await await_until(
            lambda: ("poll_response", ObservedPtt.OFF) in seen[seen_before:],
            timeout=5,
            description="the radio's own receive answer",
        )
        # Over both releases.
        assert ("write_echo", ObservedPtt.OFF) not in seen
    finally:
        unsubscribe()
        await client.close()
        await _tear_down_stack(stack)


@pytest.mark.realtime(reason="real UDP simulator, real poll and verdict timing")
@pytest.mark.parametrize("confirmation", ["echo", "ack"])
async def test_unkey_reaches_a_radio_that_kept_transmitting(
    confirmation: str, tmp_path: Path
) -> None:
    """MOR-6680: Core takes the first off as done; the UNKEY button sends another.

    The button's request is ``force_off``. It must reach the radio although
    nothing is held or owed any more, whichever way the radio confirms.
    """
    stack = await _stand_up_stack(
        tmp_path,
        loss="hold",
        tot_seconds=60,
        unsolicited=False,
        sim_options={"write_confirmation": confirmation},
    )
    sim, authority = stack.sim, stack.composition.authority
    client = _WsKeyClient("127.0.0.1", stack.web.port)
    path = "/api/v1/managed-transmit"
    try:
        await _wait_ptt_observed(stack.web, 20)
        await client.connect()
        assert await client.key("key")
        await _wait_ptt(sim, True, 5)
        sim.ignored_civ_commands.add((0x1C, 0x00))
        assert (await client.command("off", "ptt_off")).get("ok")
        await await_until(
            lambda: (
                (release := authority.snapshot_nowait().last_release) is not None
                and release.verdict is ReleaseVerdict.STILL_TRANSMITTING
            ),
            timeout=10,
            description="the check that finds the radio still transmitting",
        )
        assert sim.ptt_on
        _, document = await _http_json(stack.web.port, "GET", path)
        assert document["txObservation"]["observedPtt"] == "on"
        assert document["managedTransmit"]["releaseRequired"] is False
        sim.ignored_civ_commands.clear()
        writes = len(sim.ptt_set_writes)

        status, reply = await _http_json(
            stack.web.port, "POST", f"{path}/command", {"operation": "force_off"}
        )

        assert status == 202, reply
        await _wait_ptt(sim, False, 5)
        assert [on for _, on in sim.ptt_set_writes[writes:]] == [False]
    finally:
        sim.ignored_civ_commands.clear()
        await client.close()
        await _tear_down_stack(stack)
