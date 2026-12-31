"""MOR-6459: the release record over the production stack and the simulator.

The same accepted PTT-off, twice: a radio that returns to receive, and one
that answers the command and keeps transmitting. Only the radio's own PTT
reading tells them apart.

FAKE RADIO ONLY — the simulator; nothing here can key a real radio.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Make tests/integration/ importable.
sys.path.insert(0, str(Path(__file__).parent))

from rigplane.runtime.managed_tx_authority import (  # noqa: E402
    RELEASE_CHECK_DELAY_S,
    ReleaseVerdict,
)
from rigplane.runtime.managed_tx_state import ActuationResult  # noqa: E402
from rigplane.testing.timing import await_until  # noqa: E402
from test_release_repeats_end import (  # noqa: E402, F401
    _GATE_TIMEOUT_S,
    _PTT_OFF,
    _LEASE_BUDGET_S,
    _KeyClient,
    _Stack,
    _unkey,
    _wait_ptt,
    keyed,
)

pytestmark = [
    pytest.mark.mock_integration,
    pytest.mark.realtime(reason="real UDP simulator, real release timing"),
]


@pytest.mark.parametrize("stays_keyed", [False, True], ids=["returns", "stays-keyed"])
async def test_the_record_follows_the_radio_not_the_accepted_command(
    keyed: tuple[_Stack, _KeyClient],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    stays_keyed: bool,
) -> None:
    stack, client = keyed
    sim, authority = stack.sim, stack.composition.authority
    dispatch = sim._dispatch_civ  # noqa: SLF001

    def accept_and_ignore(cmd: int, payload: bytes, sender: int) -> bytes | None:
        if cmd == 0x1C and payload == _PTT_OFF:
            return sim._civ_ack(sender, sim._radio_addr)  # noqa: SLF001
        return dispatch(cmd, payload, sender)

    if stays_keyed:
        monkeypatch.setattr(sim, "_dispatch_civ", accept_and_ignore)
    try:
        await _unkey(client)
        await await_until(
            lambda: authority.snapshot_nowait().last_release is not None,
            timeout=RELEASE_CHECK_DELAY_S + _GATE_TIMEOUT_S,
            description="the release to be checked",
        )
        record = authority.snapshot_nowait().last_release
        assert record is not None
        assert record.result is ActuationResult.ACCEPTED
        assert record.verdict is (
            ReleaseVerdict.STILL_TRANSMITTING
            if stays_keyed
            else ReleaseVerdict.CONFIRMED
        )
        assert sim.ptt_on is stays_keyed
        if stays_keyed:
            # MOR-7023: the user is told; UNKEY ends it and the notice goes.
            assert authority.snapshot_nowait().state.notice == "release_unconfirmed"
            monkeypatch.setattr(sim, "_dispatch_civ", dispatch)
            await (await authority.submit_force_off()).wait_settlement()
            await _wait_ptt(sim, False, _LEASE_BUDGET_S)
            await await_until(
                lambda: authority.snapshot_nowait().state.notice is None,
                timeout=_GATE_TIMEOUT_S,
                description="the notice to go once the radio reads receive",
            )
    finally:
        sim._set_simulated_ptt(False, wire_set=False)  # noqa: SLF001
