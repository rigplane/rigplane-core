"""MOR-5647: recovery ownership, pump generations and release-before-fetch."""

from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.core.civ import PttReplyLedger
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
from rigplane.runtime.managed_tx_composition import ManagedTxComposition
from rigplane.runtime.radio import CoreRadio
from rigplane.testing.timing import VirtualClock
from _helpers import wrap_civ_in_udp
from test_icom7610_serial_radio import _elapse_until
from test_radio import MockTransport

pytestmark = pytest.mark.timeout(30)


@pytest.fixture(autouse=True)
def _module_clocks(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    for module in (
        _civ_rx,
        _control_phase,
        managed_tx_authority,
        managed_tx_effect_lane,
        radio_module,
        radio_reconnect,
        session_lifecycle,
    ):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=virtual_clock))


@pytest.mark.parametrize("retire_before_start", [False, True])
async def test_retired_pump_cannot_stamp_liveness_or_readiness(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
    retire_before_start: bool,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7610")
    transport = MockTransport()
    radio._civ_transport = transport
    radio._conn_state = RadioConnectionState.CONNECTED
    runtime = radio._civ_runtime
    runtime._ptt_ledger = PttReplyLedger(
        clock=virtual_clock,
        answer_window=radio._civ_get_timeout,
    )
    request = parse_civ_frame(
        build_civ_frame(radio._radio_addr, CONTROLLER_ADDR, 0x1C, 0)
    )
    owed = runtime._ptt_reply_ledger.note_dispatch(request)
    assert owed is not None
    runtime._ptt_reply_ledger.note_written(owed)
    generation = radio._civ_epoch
    provider_generation = radio._state_store.provider_generation
    if retire_before_start:
        runtime.advance_generation("test retirement before pump scheduling")
    radio._last_civ_data_received = virtual_clock() - 10
    if not retire_before_start:
        runtime.start_pump()
        await virtual_clock.elapse(0)
        runtime.advance_generation("test retirement during receive")
    else:
        radio._civ_rx_task = asyncio.create_task(
            runtime._civ_rx_loop(
                source_generation=generation,
                store_provider_generation=provider_generation,
            )
        )
    stamp = radio._last_civ_data_received
    radio._civ_stream_ready = False
    radio._civ_recovering = True
    runtime._soft_recovery_epoch = radio._civ_epoch
    routed = asyncio.Event()
    route = runtime._route_civ_frame

    async def observe_route(*args, **kwargs) -> None:
        await route(*args, **kwargs)
        routed.set()

    monkeypatch.setattr(runtime, "_route_civ_frame", observe_route)
    await virtual_clock.elapse(0.05)
    transport.queue_response(
        wrap_civ_in_udp(
            build_civ_frame(CONTROLLER_ADDR, radio._radio_addr, 0x1C, 0, b"\x00")
        )
    )
    try:
        await virtual_clock.elapse(0.05)
        assert routed.is_set(), "the retired pump did not consume the injected frame"
        assert radio._last_civ_data_received == stamp
        assert not radio._civ_stream_ready
        assert not radio.radio_ready
        assert radio._civ_recovering
        assert runtime._soft_recovery_epoch == radio._civ_epoch
        assert radio.last_valid_frame_monotonic is None
        assert owed.answered_by is not None
    finally:
        await runtime.stop_pump()
        radio._civ_transport = None
        radio._conn_state = RadioConnectionState.DISCONNECTED


@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("tail_pending", [False, True])
async def test_full_connect_sends_owed_off_before_a_stuck_initial_fetch(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
    confirmed: bool,
    tail_pending: bool,
) -> None:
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
    virtual_clock.scope_to(monkeypatch, managed_tx_authority)
    # Start from a whole second and step by a binary fraction: ``retry_due - now``
    # is then exact, so a due retry is never a few ulps short of due while the
    # loop's own timer already counts as expired.
    start = virtual_clock()
    await virtual_clock.elapse(math.ceil(start) - start)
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
            virtual_clock,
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
                virtual_clock,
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
