"""MOR-5400: what an unconfirmed release still writes after a new start.

A measurement, not a wish: our PTT is released, the radio obeys but the
confirmation is lost, and one second later something else starts. Every number
is PTT-off writes that reach the radio after the new start, in seconds after
it. Our own release is always sent, so a repeat may land in what follows.

Two rig profiles through their own ``actuate``; only the wire is faked.
Virtual time; nothing here can key a real radio.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_controller_sessions import _radio_reports
from test_mor4186_startup_unkey import _YaesuStartupFake

from rigplane.backends.yaesu_cat.transport import CatTimeoutError
from rigplane.commands import parse_civ_frame
from rigplane.core import state_store
from rigplane.core.state_store import StateStore
from rigplane.core.tx_observation import TxStateReading
from rigplane.core.types import CivFrame
from rigplane.runtime import (
    local_tx_work,
    managed_tx_authority,
    managed_tx_effect_lane,
)
from rigplane.runtime.managed_tx_composition import ManagedTxComposition
from rigplane.runtime.managed_tx_state import ManagedTxOutcome
from rigplane.runtime.radio import CoreRadio
from rigplane.testing.timing import VirtualClock

pytestmark = pytest.mark.timeout(60)

#: How long a radio exchange waits before its answer counts as lost.
_LOST_ANSWER_S = 0.5


class _Air:
    """The radio's transmitter and every PTT-off write that reached it."""

    def __init__(self, clock: VirtualClock) -> None:
        self.clock = clock
        self.transmitting = False
        self.confirms = True
        self.offs: list[float] = []

    def ptt(self, on: bool) -> None:
        self.transmitting = on
        if not on:
            self.offs.append(self.clock())


class _Ftx1(_YaesuStartupFake):
    def __init__(self, air: _Air) -> None:
        super().__init__()
        self.air = air

    async def _write(self, command: str, **params: object) -> None:
        if command == "set_ptt":
            self.air.ptt(params["state"] == "1")

    async def read_ptt_token(self, **_kwargs: object) -> str:
        if not self.air.confirms:
            await asyncio.sleep(_LOST_ANSWER_S)
            raise CatTimeoutError("Read timeout waiting for ';' terminator")
        return "1" if self.air.transmitting else "0"


def _ic7610(air: _Air) -> CoreRadio:
    radio = CoreRadio("unused.invalid", model="IC-7610")

    async def send(frame: bytes, **_kwargs: object) -> CivFrame | None:
        parsed = parse_civ_frame(frame)
        if parsed.command == 0x1C and parsed.sub == 0:
            on = parsed.data == b"\x01"
            air.ptt(on)
            if not on and not air.confirms:
                await asyncio.sleep(_LOST_ANSWER_S)
                return None
        return CivFrame(to_addr=0xE0, from_addr=radio._radio_addr, command=0xFB)

    async def read(**_kwargs: object) -> TxStateReading:
        if not air.confirms:
            return TxStateReading(value=None, failure="timeout")
        return TxStateReading(value=air.transmitting, verified_readback=True)

    radio._send_civ_raw = send  # type: ignore[method-assign, assignment]
    radio.read_transmit_state = read  # type: ignore[method-assign, assignment]
    return radio


async def _cw_or_tune(composition: ManagedTxComposition, air: _Air) -> None:
    """CW text and tune pass this one runner; the radio then keys itself."""

    async def send(is_current: Callable[[], bool]) -> None:
        assert is_current()
        air.transmitting = True

    await composition.local_tx_work_runner.run(send)


async def _at_the_radio(_composition: ManagedTxComposition, air: _Air) -> None:
    air.transmitting = True


async def _new_ptt(composition: ManagedTxComposition, _air: _Air) -> None:
    key = await composition.authority.submit_ptt(True, "next")
    assert key.outcome is ManagedTxOutcome.ACCEPTED
    await key.wait_settlement()


_REPEATS_FOR_5_S = [0.5, 2.0, 3.5, 5.0]
_REPEATS_FOR_EVER = [0.5 + 1.5 * n for n in range(20)]


@pytest.mark.parametrize(
    ("start", "answers", "expected"),
    [
        pytest.param(_cw_or_tune, True, _REPEATS_FOR_5_S, id="cw-or-tune"),
        pytest.param(_at_the_radio, True, _REPEATS_FOR_5_S, id="at-the-radio"),
        pytest.param(_new_ptt, True, [], id="new-ptt"),
        pytest.param(_cw_or_tune, False, _REPEATS_FOR_EVER, id="cw-or-tune-silent"),
        pytest.param(_at_the_radio, False, _REPEATS_FOR_EVER, id="at-the-radio-silent"),
        pytest.param(_new_ptt, False, [], id="new-ptt-silent"),
    ],
)
@pytest.mark.parametrize("model", ["FTX-1", "IC-7610"])
async def test_ptt_off_writes_after_a_new_start(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    model: str,
    start: Callable[[ManagedTxComposition, _Air], object],
    answers: bool,
    expected: list[float],
) -> None:
    """``answers``: the radio still answers the ordinary PTT poll."""
    for module in (
        local_tx_work,
        managed_tx_authority,
        managed_tx_effect_lane,
        state_store,
    ):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=virtual_clock))
    air = _Air(virtual_clock)
    radio = _Ftx1(air) if model == "FTX-1" else _ic7610(air)
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    store = StateStore()
    store.begin_provider_generation()
    await composition.transport_ready(radio)
    await composition.bind_state_store(store)

    async def poll() -> None:
        while answers or air.confirms:
            _radio_reports(store, air.transmitting, now=virtual_clock())
            await asyncio.sleep(0.2)

    polling = asyncio.create_task(poll())
    authority = composition.authority
    try:
        await virtual_clock.elapse(1.0)
        assert await authority.ptt_down("client") is ManagedTxOutcome.ACCEPTED
        assert air.transmitting
        await virtual_clock.elapse(10.0)
        air.confirms = False
        await authority.submit_ptt(False, "client")
        await virtual_clock.elapse(1.0)
        assert not air.transmitting
        assert authority.snapshot_nowait().state.release_required
        air.offs.clear()
        started = virtual_clock()
        await start(composition, air)  # type: ignore[misc]
        await virtual_clock.elapse(29.5)
        written = [round(at - started, 2) for at in air.offs]
        assert written == expected
        # Any repeat ends what started, on a radio that obeys PTT-off.
        assert air.transmitting is (not expected)
    finally:
        air.confirms = True
        polling.cancel()
        await asyncio.gather(polling, return_exceptions=True)
        shutdown = asyncio.create_task(composition.shutdown(asyncio.Event()))
        await virtual_clock.elapse(10.0)
        await shutdown
