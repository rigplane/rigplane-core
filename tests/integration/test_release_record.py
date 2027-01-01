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
    _KeyClient,
    _Stack,
    _unkey,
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

    def radio_under_test(cmd: int, payload: bytes, sender: int) -> bytes | None:
        if stays_keyed and cmd == 0x1C and payload == _PTT_OFF:
            return sim._civ_ack(sender, sim._radio_addr)  # noqa: SLF001
        reply = dispatch(cmd, payload, sender)
        # A real radio answers the reads its profile declares. The simulator
        # refuses those it does not model; a refusal arriving while two reads are
        # open leaves the next release "uncertain" for 2 s, and a run of them
        # outlasts the release check (MOR-7011).
        if reply is not None and reply[4] == 0xFA:
            return sim._civ_frame(  # noqa: SLF001
                sender, sim._radio_addr, cmd, data=payload + b"\x00\x00"
            )
        return reply

    monkeypatch.setattr(sim, "_dispatch_civ", radio_under_test)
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
    finally:
        sim._set_simulated_ptt(False, wire_set=False)  # noqa: SLF001
