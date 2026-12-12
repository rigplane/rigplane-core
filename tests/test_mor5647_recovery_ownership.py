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
from rigplane.runtime import managed_tx_authority
from rigplane.runtime.managed_tx_composition import ManagedTxComposition
from rigplane.runtime.radio import CoreRadio
from rigplane.runtime.session_lifecycle import CoreRadioSessionLifecycle, LifecycleState
from rigplane.testing.timing import VirtualClock
from rigplane import transport as transport_module
from _helpers import wrap_civ_in_udp
from test_icom7610_serial_radio import _elapse_until
from test_radio import MockTransport
from test_radio_connect import ConnectMockTransport, _FakeSocket, _build_login_response
from test_session_lifecycle import FakeMechanism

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


async def test_poll_inside_resident_release_waits_for_its_owner(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7610")
    ctrl = ConnectMockTransport()
    ctrl._udp_transport = object()
    radio._ctrl_transport = ctrl
    radio._conn_state = RadioConnectionState.RECONNECTING
    lifecycle = radio._session_lifecycle
    lifecycle._state = LifecycleState.CONNECTED
    lifecycle._claimed = True
    entered, finish = asyncio.Event(), asyncio.Event()
    disconnect = ctrl.disconnect

    async def widened_disconnect() -> None:
        entered.set()
        await finish.wait()
        await disconnect()

    async def restore() -> None:
        radio._ctrl_transport._udp_transport = object()
        radio._civ_transport = MockTransport()
        radio._conn_state = RadioConnectionState.CONNECTED

    monkeypatch.setattr(ctrl, "disconnect", widened_disconnect)
    monkeypatch.setattr(radio_reconnect, "IcomTransport", ConnectMockTransport)
    soft = AsyncMock()
    connect = AsyncMock(side_effect=restore)
    monkeypatch.setattr(radio, "soft_reconnect", soft)
    monkeypatch.setattr(radio, "connect", connect)
    owner = asyncio.create_task(radio._reconnect_loop())
    radio._reconnect_task = owner
    poll = None
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set(), "resident recovery did not enter control teardown"
        poll = asyncio.create_task(
            radio._civ_runtime._wait_for_civ_transport_recovery(timeout=2.0)
        )
        await virtual_clock.elapse(0.15)
        assert not poll.done()
        soft.assert_not_awaited()
        connect.assert_not_awaited()
        finish.set()
        await virtual_clock.elapse(0.2)
        await owner
        await poll
        connect.assert_awaited_once()
        soft.assert_not_awaited()
    finally:
        finish.set()
        tasks = [task for task in (owner, poll) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        radio._conn_state = RadioConnectionState.DISCONNECTED


async def test_connect_joins_in_flight_lifecycle_recovery(
    virtual_clock: VirtualClock,
) -> None:
    mechanism = FakeMechanism()
    mechanism.queue_ok()
    lifecycle = CoreRadioSessionLifecycle(mechanism)
    await lifecycle.connect()
    entered, finish = asyncio.Event(), asyncio.Event()

    async def recover() -> None:
        entered.set()
        await finish.wait()

    mechanism.soft_reconnect_once = recover
    recovery = asyncio.create_task(lifecycle.soft_reconnect())
    connect = None
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set()
        connect = asyncio.create_task(lifecycle.connect())
        await virtual_clock.elapse(0.15)
        assert not connect.done(), (
            "connect must join recovery before starting a session"
        )
        assert mechanism.connect_calls == 1
        finish.set()
        await virtual_clock.elapse(0)
        await recovery
        await connect
        assert mechanism.connect_calls == 1
        assert lifecycle.state is LifecycleState.CONNECTED
    finally:
        finish.set()
        tasks = [task for task in (recovery, connect) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await lifecycle.disconnect()


async def test_soft_reconnect_joins_a_connect_already_in_flight(
    virtual_clock: VirtualClock,
) -> None:
    mechanism = FakeMechanism()
    mechanism.queue_ok()
    lifecycle = CoreRadioSessionLifecycle(mechanism)
    entered, finish = asyncio.Event(), asyncio.Event()
    attempt = mechanism.connect_attempt

    async def widened_connect():
        entered.set()
        await finish.wait()
        return await attempt()

    mechanism.connect_attempt = widened_connect
    connect = asyncio.create_task(lifecycle.connect())
    recovery = None
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set()
        recovery = asyncio.create_task(lifecycle.soft_reconnect())
        await virtual_clock.elapse(0.15)
        assert not recovery.done()
        assert mechanism.soft_reconnect_calls == 0
        finish.set()
        await virtual_clock.elapse(0)
        await connect
        await recovery
        assert mechanism.connect_calls == 1
        assert mechanism.soft_reconnect_calls == 0
        assert lifecycle.state is LifecycleState.CONNECTED
    finally:
        finish.set()
        tasks = [task for task in (connect, recovery) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await lifecycle.disconnect()


async def test_transport_watchdog_retains_stall_until_recovery_finishes(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-705", watchdog_timeout=0.5)
    radio._ctrl_transport = MockTransport()
    radio._conn_state = RadioConnectionState.CONNECTED
    finish = asyncio.Event()
    owner = asyncio.create_task(finish.wait())
    radio._civ_runtime._reconnect_task = owner
    reconnect = AsyncMock()
    monkeypatch.setattr(radio, "_reconnect_loop", reconnect)
    watcher = asyncio.create_task(radio_reconnect.watchdog_loop(radio))
    try:
        await virtual_clock.elapse(1.5)
        reconnect.assert_not_awaited()
        assert radio._reconnect_task is None
        finish.set()
        await virtual_clock.elapse(0.5)
        await owner
        await watcher
        reconnect.assert_awaited_once()
        assert radio._reconnect_task is not None
        await radio._reconnect_task
    finally:
        finish.set()
        for task in (owner, watcher, radio._reconnect_task):
            if task is not None:
                task.cancel()
        await asyncio.gather(owner, watcher, return_exceptions=True)
        if radio._reconnect_task is not None:
            await asyncio.gather(radio._reconnect_task, return_exceptions=True)
        radio._conn_state = RadioConnectionState.DISCONNECTED


async def test_data_watchdog_retains_stall_until_recovery_finishes(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-7300")
    radio._civ_transport = MockTransport()
    radio._conn_state = RadioConnectionState.CONNECTED
    radio._last_civ_data_received = virtual_clock() - 2
    runtime = radio._civ_runtime
    finish = asyncio.Event()
    owner = asyncio.create_task(finish.wait())
    runtime._reconnect_task = owner
    recovery = AsyncMock()
    monkeypatch.setattr(runtime, "_watchdog_recover", recovery)
    monkeypatch.setattr(radio, "_send_open_close", AsyncMock())
    monkeypatch.setattr(_civ_rx, "_CIV_DATA_WATCHDOG_TIMEOUT", 0.5)
    monkeypatch.setattr(_civ_rx, "_CIV_DATA_WATCHDOG_RETRY", 0.1)
    monkeypatch.setattr(_civ_rx, "_SILENT_OPENCLOSE_DEADLINE", 0.2)
    watcher = asyncio.create_task(runtime._civ_data_watchdog_loop())
    try:
        await virtual_clock.elapse(2.0)
        recovery.assert_not_awaited()
        assert runtime._reconnect_task is owner
        finish.set()
        await _elapse_until(
            virtual_clock,
            lambda: recovery.await_count == 1,
            total=2.0,
            step=0.05,
            description="the retained CI-V stall after its owner finished",
        )
        await owner
        await watcher
        recovery.assert_awaited_once()
    finally:
        finish.set()
        tasks = [owner, watcher, runtime._reconnect_task]
        for task in tasks:
            if task is not None:
                task.cancel()
        await asyncio.gather(
            *(task for task in tasks if task is not None), return_exceptions=True
        )
        radio._conn_state = RadioConnectionState.DISCONNECTED
        radio._civ_transport = None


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


async def test_full_connect_replaces_the_retired_pump(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-705", auto_reconnect=False)
    runtime = radio._civ_runtime
    radio._civ_transport = MockTransport()
    runtime.start_pump()
    await virtual_clock.elapse(0)
    retired = radio._civ_rx_task
    assert retired is not None and not retired.done()
    radio._ctrl_transport = ConnectMockTransport()
    replacement = ConnectMockTransport()
    phase = radio._control_phase
    sockets = [_FakeSocket(("127.0.0.1", port)) for port in (50002, 50003)]
    allocated = iter(sockets)
    monkeypatch.setattr(
        _control_phase,
        "_socket",
        SimpleNamespace(AF_INET=2, SOCK_DGRAM=2, socket=lambda *_: next(allocated)),
    )
    monkeypatch.setattr(phase, "_resolve_local_bind_host", lambda: "127.0.0.1")
    monkeypatch.setattr(
        phase, "_wait_for_packet", AsyncMock(return_value=_build_login_response())
    )
    monkeypatch.setattr(phase, "_receive_guid", AsyncMock(return_value=None))
    monkeypatch.setattr(phase, "_receive_civ_port", AsyncMock(return_value=50002))
    for name in (
        "_send_token_ack",
        "_send_conninfo",
        "_send_open_close",
        "_flush_queue",
    ):
        monkeypatch.setattr(phase, name, AsyncMock())
    monkeypatch.setattr(phase, "_start_token_renewal", lambda: None)
    monkeypatch.setattr(
        radio, "probe_connection_identity", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(runtime, "start_worker", lambda: None)
    monkeypatch.setattr(runtime, "start_data_watchdog", lambda: None)
    monkeypatch.setattr(transport_module, "IcomCivTransport", lambda: replacement)
    task = asyncio.create_task(phase._connect_once())
    try:
        await _elapse_until(
            virtual_clock,
            task.done,
            total=2.0,
            step=0.05,
            description="full connect",
        )
        await task
        assert retired.done()
        assert radio._civ_rx_task is not retired
        assert runtime._active_rx_source_generation == radio._civ_epoch
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runtime.stop_pump()
        for sock in sockets:
            sock.close()
        radio._civ_transport = None
        radio._conn_state = RadioConnectionState.DISCONNECTED
