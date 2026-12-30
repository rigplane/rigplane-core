"""MOR-5400: what an unconfirmed release still writes after a new start.

Our PTT is released, the radio obeys but the confirmation is lost, and one
second later something else starts. Every number is PTT-off writes that reach
the radio after the new start, in seconds after it. A radio that answers the
state poll has shown receive by then, so nothing more is written. A radio that
stays silent cannot show it: our own release keeps being repeated, and a repeat
may land in what follows (stuck-transmitter protection wins).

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
from rigplane.runtime import managed_tx_authority, managed_tx_effect_lane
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
        #: The operator keyed at the radio (MOR-5400): a CAT PTT-off write
        #: reaches the radio but cannot end this transmission.
        self.remote = False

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
            if params["state"] == "1":
                self.air.remote = False
                self.air.ptt(True)
            elif self.air.remote:
                # A CAT PTT-off write reaches the radio (count it) but
                # cannot end a transmission the radio itself keyed.
                self.air.offs.append(self.air.clock())
            else:
                self.air.ptt(False)

    async def read_ptt_token(self, **_kwargs: object) -> str:
        if not self.air.confirms:
            await asyncio.sleep(_LOST_ANSWER_S)
            raise CatTimeoutError("Read timeout waiting for ';' terminator")
        if not self.air.transmitting:
            return "0"
        return "2" if self.air.remote else "1"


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


_REPEATS_FOR_EVER = [0.5 + 1.5 * n for n in range(20)]


@pytest.mark.parametrize(
    ("start", "answers", "expected"),
    [
        pytest.param(_cw_or_tune, True, [], id="cw-or-tune"),
        pytest.param(_at_the_radio, True, [], id="at-the-radio"),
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
    for module in (managed_tx_authority, managed_tx_effect_lane, state_store):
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
        # MOR-5400: while the radio still answers the ordinary poll, the
        # solicited RECEIVE confirms the owed release on arrival — before
        # any retry is due — so a later start finds no debt. A silent
        # radio still owes it.
        assert authority.snapshot_nowait().state.release_required is not answers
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


async def _keyed_composition(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    model: str,
) -> tuple[ManagedTxComposition, StateStore, _Air]:
    """One composition keyed and held, on the shared virtual clock.

    The ordinary state poll reports while the key is held (as the table
    test does), so the accepted-key readback verdict sees the keyed
    transmitter instead of firing "radio state unknown".
    """
    for module in (managed_tx_authority, managed_tx_effect_lane, state_store):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=virtual_clock))
    air = _Air(virtual_clock)
    radio = _Ftx1(air) if model == "FTX-1" else _ic7610(air)
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    store = StateStore()
    store.begin_provider_generation()
    await composition.transport_ready(radio)
    await composition.bind_state_store(store)

    async def keyed_poll() -> None:
        while True:
            _radio_reports(store, air.transmitting, now=virtual_clock())
            await asyncio.sleep(0.2)

    polling = asyncio.create_task(keyed_poll())
    try:
        await virtual_clock.elapse(1.0)
        assert (
            await composition.authority.ptt_down("client") is ManagedTxOutcome.ACCEPTED
        )
        assert air.transmitting
        await virtual_clock.elapse(10.0)
    finally:
        polling.cancel()
        await asyncio.gather(polling, return_exceptions=True)
    return composition, store, air


async def test_release_confirmed_when_operator_keys_at_radio_ftx1(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """MOR-5400 Part A: a ``TX;`` = "2" readback confirms our release.

    The release confirmation is lost, and the operator keys at the radio
    while our key is still held. The ordinary poll therefore keeps
    reporting transmit — no RECEIVE arrives to confirm the owed release
    early — and the next PTT-off retry reads the radio-keyed token: our
    CAT key is off, so the release is confirmed and nothing further is
    written, even though the operator stays on the air with no notice
    recorded.
    """
    composition, store, air = await _keyed_composition(
        virtual_clock, monkeypatch, tmp_path, "FTX-1"
    )
    authority = composition.authority

    async def poll() -> None:
        while True:
            _radio_reports(store, air.transmitting, now=virtual_clock())
            await asyncio.sleep(0.2)

    polling = asyncio.create_task(poll())
    try:
        air.confirms = False
        # The operator keys at the radio before our unkey settles; a CAT
        # PTT-off write reaches the radio but cannot end this transmission.
        air.remote = True
        await authority.submit_ptt(False, "client")
        await virtual_clock.elapse(1.0)
        assert air.transmitting  # the operator's key, not ours
        assert authority.snapshot_nowait().state.release_required
        # The link answers again; the radio still reports its own key.
        air.confirms = True
        air.offs.clear()
        started = virtual_clock()
        await virtual_clock.elapse(29.5)
        written = [round(at - started, 2) for at in air.offs]
        # One PTT-off: the retry whose confirming read sees the radio-keyed
        # token. After it our release is confirmed; the operator's own
        # transmission stays on the air.
        assert written == [0.5]
        assert air.transmitting
        assert not authority.snapshot_nowait().state.release_required
        assert authority.snapshot_nowait().state.notice is None
    finally:
        air.confirms = True
        polling.cancel()
        await asyncio.gather(polling, return_exceptions=True)
        shutdown = asyncio.create_task(composition.shutdown(asyncio.Event()))
        await virtual_clock.elapse(10.0)
        await shutdown


@pytest.mark.parametrize("model", ["FTX-1", "IC-7610"])
async def test_owed_release_confirmed_by_solicited_receive_poll(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    model: str,
) -> None:
    """MOR-5400 Part B: a verified RECEIVE poll ends the repeats.

    The release confirmation is lost but the radio obeyed, so the ordinary
    state poll keeps reporting receive. The owed release is confirmed when
    that solicited RECEIVE arrives — before any retry is due — instead of
    writing another PTT-off.
    """
    composition, store, air = await _keyed_composition(
        virtual_clock, monkeypatch, tmp_path, model
    )
    authority = composition.authority

    async def poll() -> None:
        while True:
            _radio_reports(store, air.transmitting, now=virtual_clock())
            await asyncio.sleep(0.2)

    polling = asyncio.create_task(poll())
    try:
        air.confirms = False
        await authority.submit_ptt(False, "client")
        await virtual_clock.elapse(1.0)
        assert not air.transmitting
        assert not authority.snapshot_nowait().state.release_required
        air.offs.clear()
        started = virtual_clock()
        await virtual_clock.elapse(29.5)
        written = [round(at - started, 2) for at in air.offs]
        assert written == []
        assert not air.transmitting
        assert not authority.snapshot_nowait().state.release_required
        assert authority.snapshot_nowait().state.notice is None
    finally:
        air.confirms = True
        polling.cancel()
        await asyncio.gather(polling, return_exceptions=True)
        shutdown = asyncio.create_task(composition.shutdown(asyncio.Event()))
        await virtual_clock.elapse(10.0)
        await shutdown


@pytest.mark.parametrize("model", ["FTX-1", "IC-7610"])
async def test_stale_receive_poll_does_not_confirm_release(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    model: str,
) -> None:
    """MOR-5400 Part B guard: a RECEIVE poll older than the PTT-off write
    never confirms the owed release; repeats go on as today."""
    composition, store, air = await _keyed_composition(
        virtual_clock, monkeypatch, tmp_path, model
    )
    authority = composition.authority
    # One RECEIVE reading from before the release, and no live poll after
    # it: the reading stays fresh (the 60 s TTL outlives the run) but is
    # older than every PTT-off write.
    _radio_reports(store, False, now=virtual_clock())
    try:
        air.confirms = False
        await authority.submit_ptt(False, "client")
        await virtual_clock.elapse(1.0)
        assert not air.transmitting
        assert authority.snapshot_nowait().state.release_required
        air.offs.clear()
        started = virtual_clock()
        await virtual_clock.elapse(29.5)
        written = [round(at - started, 2) for at in air.offs]
        assert written == _REPEATS_FOR_EVER
        assert not air.transmitting
        assert authority.snapshot_nowait().state.release_required
    finally:
        air.confirms = True
        shutdown = asyncio.create_task(composition.shutdown(asyncio.Event()))
        await virtual_clock.elapse(10.0)
        await shutdown
