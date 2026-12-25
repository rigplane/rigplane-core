"""MOR-6447: what a CAT program's key gets around a reconnect.

The production stack of ``test_tx_under_fault_matrix._stand_up_stack`` over
the ``MockIcomRadio`` LAN simulator. The radio is away long enough for the
command loop's pause between probes to outgrow rigctld's command timeout.
A key pressed while the radio is away is refused and is never sent later; the
first key after the link returns is carried out within that timeout.

FAKE RADIO ONLY — the simulator; nothing here can key a real radio.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from pathlib import Path

import pytest

# Make tests/integration/ importable.
sys.path.insert(0, str(Path(__file__).parent))

from rigplane.rigctld.contract import RigctldConfig  # noqa: E402
from rigplane.testing.timing import await_until  # noqa: E402
from rigplane_testkit.sim.serve import DEFAULT_KEEPALIVE_HOLD_S  # noqa: E402
from test_tx_under_fault_matrix import (  # noqa: E402
    _GATE_TIMEOUT_S,
    _LEASE_BUDGET_S,
    _LINK_FAULT_TOT_S,
    _RigctldKeyClient,
    _stand_up_stack,
    _tear_down_stack,
    _wait_ptt,
    _wait_ptt_observed,
    _wait_released,
)

pytestmark = [
    pytest.mark.mock_integration,
    pytest.mark.realtime(reason="real UDP simulator, real outage and reconnect"),
]

_KEY_TIMEOUT_S = RigctldConfig().command_timeout


@pytest.mark.timeout(120)
async def test_first_key_after_an_outage_is_carried_out_and_no_earlier_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = await _stand_up_stack(
        tmp_path,
        loss="release",
        tot_seconds=_LINK_FAULT_TOT_S,
        unsolicited=False,
        sim_options={"keepalive_hold_s": DEFAULT_KEEPALIVE_HOLD_S},
    )
    sim, radio, authority = stack.sim, stack.radio, stack.composition.authority
    client = _RigctldKeyClient("127.0.0.1", stack.rigctld_port)
    try:
        await client.connect()
        await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)

        poller = stack.web._radio_poller  # noqa: SLF001
        probe = poller._send_query  # noqa: SLF001
        probes: list[float] = []

        async def timed_probe() -> None:
            probes.append(time.monotonic())
            await probe()

        monkeypatch.setattr(poller, "_send_query", timed_probe)

        sim.reboot(at=0.0, down_for=3600.0, busy_for=0.0)
        await await_until(
            lambda: not radio.connected,
            timeout=_GATE_TIMEOUT_S,
            description="the outage to be noticed",
        )
        assert not await client.key(), "a key was accepted while the radio was away"
        # The reconnect uses up part of the pause that follows a probe (about
        # 1.7 s here), so the pause has to be well over the key's timeout: at
        # 1.5 times it, the rest still fitted into the timeout.
        await await_until(
            lambda: len(probes) > 1 and probes[-1] - probes[-2] > 2.0 * _KEY_TIMEOUT_S,
            timeout=40.0,
            description="the pause between probes to reach twice the key's timeout",
        )
        assert not await client.key(), "a key was accepted while the radio was away"

        sim._down_until = sim._busy_until = 0.0  # noqa: SLF001
        await await_until(
            lambda: (
                radio.connected
                and authority.snapshot_nowait().provider_generation is not None
            ),
            timeout=40.0,
            description="the link to return",
        )
        assert [on for _, on in sim.ptt_set_writes if on] == [], "a key was sent late"

        pressed = time.monotonic()
        assert await client.key(), (
            f"the key was refused after {time.monotonic() - pressed:.2f}s"
        )
        await _wait_ptt(sim, True, _KEY_TIMEOUT_S - (time.monotonic() - pressed))
        assert await client.unkey()
        await _wait_ptt(sim, False, _LEASE_BUDGET_S)
        await _wait_released(stack.composition)
        await asyncio.sleep(1.0)
        assert [on for _, on in sim.ptt_set_writes if on] == [True]
    finally:
        with contextlib.suppress(Exception):
            await client.close()
        await _tear_down_stack(stack)
