"""Connect completion publishes a release before fetching state."""

from __future__ import annotations

import asyncio
import math
from unittest.mock import AsyncMock, create_autospec

import pytest

from rigplane.commands import CONTROLLER_ADDR, parse_civ_frame
from rigplane.core.tx_observation import TxStateReading
from rigplane.core.types import CivFrame
from rigplane.runtime import (
    _civ_rx,
    _control_phase,
    managed_tx_authority,
    managed_tx_effect_lane,
    radio as radio_module,
    radio_reconnect,
    session_lifecycle,
)
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    ManagedTxCompositionPort,
)
from rigplane.runtime.radio import CoreRadio
from rigplane.testing.timing import virtual_clock
from test_icom7610_serial_radio import _elapse_until
from test_radio import MockTransport


def _scope_clocks(clock, monkeypatch):
    for module in (
        _civ_rx,
        _control_phase,
        managed_tx_authority,
        managed_tx_effect_lane,
        radio_module,
        radio_reconnect,
        session_lifecycle,
    ):
        clock.scope_to(monkeypatch, module)


@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("tail_pending", [False, True])
@virtual_clock
async def test_full_connect_sends_owed_off_before_a_stuck_initial_fetch(
    clock,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    confirmed: bool,
    tail_pending: bool,
) -> None:
    _scope_clocks(clock, monkeypatch)
    radio = CoreRadio("test.invalid", model="IC-7610")
    radio._civ_transport = MockTransport()
    radio._conn_state = RadioConnectionState.CONNECTED
    wire: list[bytes] = []
    answer = confirmed

    async def send(frame, **kwargs):
        assert kwargs["is_current"]()
        wire.append(frame)
        return CivFrame(CONTROLLER_ADDR, radio._radio_addr, 0xFB) if answer else None

    monkeypatch.setattr(radio, "_send_civ_raw", send)
    monkeypatch.setattr(
        radio,
        "read_transmit_state",
        AsyncMock(return_value=TxStateReading(value=None, failure="timeout")),
    )
    # The authority reads ``time.monotonic()`` for its retry deadline: put it on
    # the virtual clock so the OFF retry follows the same time as the loop.
    # Start from a whole second and step by a binary fraction: ``retry_due - now``
    # is then exact, so a due retry is never a few ulps short of due while the
    # loop's own timer already counts as expired.
    start = clock()
    await clock.elapse(math.ceil(start) - start)
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    radio._managed_tx_composition = composition
    await composition.bind_state_store(radio._state_store)
    forced = await composition.authority.submit_force_off()
    await forced.wait_settlement()
    assert composition.authority.snapshot_nowait().state.release_required
    assert wire == []
    entered, finish = asyncio.Event(), asyncio.Event()
    off_at_fetch: list[bytes] = []

    async def stuck_fetch() -> None:
        off_at_fetch.extend(wire)
        entered.set()
        await finish.wait()

    monkeypatch.setattr(radio, "_fetch_initial_state", stuck_fetch)
    monkeypatch.setattr(radio, "_scope_session_ready", AsyncMock())
    radio._connect_tail_pending = tail_pending
    completion = asyncio.create_task(radio._complete_connect())
    try:
        await _elapse_until(
            clock,
            completion.done if tail_pending else entered.is_set,
            total=2.0,
            step=0.0625,
            description="full-connect initial fetch",
        )
        off = radio._commands.ptt_off(to_addr=radio._radio_addr)
        if tail_pending:
            await completion
            assert not entered.is_set()
            assert off in wire, "waiting for initial readiness must not defer the OFF"
        else:
            assert not completion.done()
            assert off in off_at_fetch, "the owed OFF was not sent before the fetch"
        assert all(parse_civ_frame(frame).data != b"\x01" for frame in wire)
        assert (
            composition.authority.snapshot_nowait().state.release_required
            is not confirmed
        )
        if not confirmed:
            before = wire.count(off)
            await _elapse_until(
                clock,
                lambda: wire.count(off) > before,
                total=3.0,
                step=0.0625,
                description="retry of the unconfirmed OFF",
            )
            assert composition.authority.snapshot_nowait().state.release_required
        finish.set()
        await completion
    finally:
        completion.cancel()
        await asyncio.gather(completion, return_exceptions=True)
        answer = True
        await radio._arm_managed_tx()
        cleanup = await composition.authority.submit_force_off()
        await cleanup.wait_settlement()
        await composition.authority.close()
        radio._conn_state = RadioConnectionState.DISCONNECTED


@pytest.mark.parametrize(
    "owed,startup_on", [(False, False), (False, True), (True, False)]
)
@virtual_clock
async def test_silent_connect_defers_one_tail_and_startup_read(
    clock, tmp_path, monkeypatch, owed, startup_on
):
    _scope_clocks(clock, monkeypatch)
    radio = CoreRadio("test.invalid", model="IC-7610")
    radio._civ_transport = MockTransport()
    radio._conn_state = RadioConnectionState.CONNECTED
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    radio._managed_tx_composition = composition
    await composition.bind_state_store(radio._state_store)
    if owed:
        submission = await composition.authority.submit_force_off()
        await submission.wait_settlement()
    read = AsyncMock(
        return_value=TxStateReading(value=startup_on, verified_readback=True)
    )
    monkeypatch.setattr(radio, "read_transmit_state", read)
    send = AsyncMock(return_value=CivFrame(CONTROLLER_ADDR, radio._radio_addr, 0xFB))
    monkeypatch.setattr(radio, "_send_civ_raw", send)
    fetch = AsyncMock()
    callback = AsyncMock()
    monkeypatch.setattr(radio, "_fetch_initial_state", fetch)
    monkeypatch.setattr(radio, "_scope_session_ready", callback)
    reconnects = []
    radio._on_reconnect = lambda: reconnects.append(True)
    radio._connect_tail_pending = True
    try:
        await radio._complete_connect()
        assert fetch.await_count == 0
        assert not reconnects
        assert read.await_count == 0
        assert (composition.command_path_identity is not None) is owed
        radio._connect_tail_pending = False
        await radio._complete_connect()
        assert fetch.await_count == 1
        assert callback.await_count == 1
        assert reconnects == [True]
        assert read.await_count == (0 if owed else 1)
        if startup_on:
            assert send.await_count >= 1
            assert send.await_args_list[0].args[0] == radio._commands.ptt_off(
                to_addr=radio._radio_addr
            )
        assert composition.command_path_identity is radio._civ_transport
    finally:
        try:
            await composition.shutdown(asyncio.Event())
        finally:
            await radio._stop_civ_rx_pump()
            await radio._civ_transport.disconnect()
            radio._civ_transport = None
            radio._conn_state = RadioConnectionState.DISCONNECTED


@pytest.mark.parametrize(
    "stage", ["arm_lock", "transition_lock", "join", "prepare", "publication"]
)
@virtual_clock
async def test_cancel_during_composition_arm_never_fetches(
    clock, tmp_path, monkeypatch, stage
):
    _scope_clocks(clock, monkeypatch)
    radio = CoreRadio("test.invalid", model="IC-7610")
    radio._civ_transport = MockTransport()
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    radio._managed_tx_composition = composition
    await composition.bind_state_store(radio._state_store)
    fetch = AsyncMock()
    monkeypatch.setattr(radio, "_fetch_initial_state", fetch)
    entered, release = asyncio.Event(), asyncio.Event()

    async def parked(*args):
        entered.set()
        await release.wait()

    lock = None
    transition = None
    if stage == "arm_lock":
        lock = radio._managed_tx_arm_lock
    elif stage == "transition_lock":
        lock = composition._transition_lock
    elif stage == "join":
        transition = asyncio.create_task(parked())
        composition._transition_task = transition
    elif stage == "prepare":
        monkeypatch.setattr(composition, "_prepare_provider", parked)
    else:
        monkeypatch.setattr(composition, "_publish_provider_once", parked)
    if lock is not None:
        await lock.acquire()
    task = asyncio.create_task(radio._complete_connect())
    try:
        if lock is not None:
            await clock.elapse(0)
            assert not task.done()
        else:
            await entered.wait()
        task.cancel()
        release.set()
        if lock is not None:
            lock.release()
            lock = None
        with pytest.raises(asyncio.CancelledError):
            await task
        assert fetch.await_count == 0
    finally:
        release.set()
        if lock is not None:
            lock.release()
        if transition is not None:
            await transition
        await composition.shutdown(asyncio.Event())


@virtual_clock
async def test_first_answer_during_arm_runs_one_tail(clock, monkeypatch):
    radio = CoreRadio("test.invalid", model="IC-7610")
    radio._civ_transport = MockTransport()
    composition = create_autospec(ManagedTxCompositionPort, instance=True)
    composition.release_required = True
    entered, release = asyncio.Event(), asyncio.Event()

    async def arm(_transport):
        entered.set()
        await release.wait()

    composition.transport_ready.side_effect = arm
    radio._managed_tx_composition = composition
    fetch = AsyncMock()
    monkeypatch.setattr(radio, "_fetch_initial_state", fetch)
    monkeypatch.setattr(radio, "_scope_session_ready", AsyncMock())
    callbacks = []
    radio._on_reconnect = lambda: callbacks.append(True)
    radio._connect_tail_pending = True
    first = asyncio.create_task(radio._complete_connect())
    await entered.wait()
    radio._connect_tail_pending = False
    tail = asyncio.create_task(radio._complete_connect())
    release.set()
    await asyncio.gather(first, tail)
    assert fetch.await_count == 1
    assert callbacks == [True]


@virtual_clock
async def test_legacy_connect_still_fetches_before_arm(clock, monkeypatch):
    radio = CoreRadio("test.invalid", model="IC-7610")
    order = []

    async def fetch():
        order.append("fetch")

    async def arm():
        order.append("arm")

    monkeypatch.setattr(radio, "_fetch_initial_state", fetch)
    monkeypatch.setattr(radio, "_arm_managed_tx", arm)
    monkeypatch.setattr(radio, "_scope_session_ready", AsyncMock())
    await radio._complete_connect()
    assert order == ["fetch", "arm"]
