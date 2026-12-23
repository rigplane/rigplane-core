"""MOR-5667: retired CI-V pumps and cancellation at pump joins."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from rigplane import transport as transport_module
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.core.civ import PttReplyLedger
from rigplane.core.transport import ConnectionState, IcomCivTransport
from rigplane.runtime import _civ_rx, _control_phase
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.runtime.radio import CoreRadio
from rigplane.testing.timing import VirtualClock, await_until, virtual_clock
from _helpers import wrap_civ_in_udp
from test_radio import MockTransport
from test_radio_connect import ConnectMockTransport, _FakeSocket, _build_login_response


@pytest.mark.parametrize("model", ["IC-705", "IC-7610"])
@pytest.mark.parametrize("retire_before_start", [False, True])
@virtual_clock
async def test_retired_pump_cannot_stamp_liveness_or_readiness(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    retire_before_start: bool,
    model: str,
) -> None:
    monkeypatch.setattr(_civ_rx, "time", SimpleNamespace(monotonic=clock))
    radio = CoreRadio("test.invalid", model=model)
    transport = MockTransport()
    radio._civ_transport = transport
    radio._conn_state = RadioConnectionState.CONNECTED
    runtime = radio._civ_runtime
    runtime._ptt_ledger = PttReplyLedger(
        clock=clock,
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
    radio._last_civ_data_received = clock() - 10
    if not retire_before_start:
        runtime.start_pump()
        await clock.elapse(0)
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
    await clock.elapse(0.05)
    transport.queue_response(
        wrap_civ_in_udp(
            build_civ_frame(CONTROLLER_ADDR, radio._radio_addr, 0x1C, 0, b"\x00")
        )
    )
    try:
        await clock.elapse(0.05)
        await await_until(routed.is_set, description="retired pump routing")
        assert radio._last_civ_data_received == stamp
        assert not radio._civ_stream_ready
        assert not radio.radio_ready
        assert radio._civ_recovering
        assert runtime._soft_recovery_epoch == radio._civ_epoch
        assert radio.last_valid_frame_monotonic is None
        # MOR-6189: the debt ended with its session at the generation
        # advance, and the retired pump's answer pays no read after it.
        assert owed.answered_by is None
        assert runtime._ptt_reply_ledger.owed_count == 0
    finally:
        await runtime.stop_pump()
        radio._civ_transport = None
        radio._conn_state = RadioConnectionState.DISCONNECTED


@virtual_clock
async def test_full_connect_replaces_the_retired_pump(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for module in (_civ_rx, _control_phase):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=clock))
    radio = CoreRadio("test.invalid", model="IC-705", auto_reconnect=False)
    runtime = radio._civ_runtime
    radio._civ_transport = MockTransport()
    runtime.start_pump()
    await clock.elapse(0)
    old_generation = radio._civ_epoch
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
        await clock.elapse(2.0)
        await await_until(task.done, description="full connect")
        await task
        assert retired.done()
        messages = [r for r in caplog.records if "Retiring live CI-V pump" in r.message]
        assert len(messages) == 1
        assert messages[0].message.endswith(f"{old_generation} -> {radio._civ_epoch}")
        assert radio._civ_rx_task is not retired
        assert radio._civ_rx_task is not None and not radio._civ_rx_task.done()
        assert runtime._active_rx_source_generation == radio._civ_epoch
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runtime.stop_pump()
        for sock in sockets:
            sock.close()
        radio._civ_transport = None
        radio._conn_state = RadioConnectionState.DISCONNECTED


class PausedReceive(IcomCivTransport):
    def __init__(self) -> None:
        super().__init__()
        self.receiving = asyncio.Event()
        self.joining = asyncio.Event()
        self.block = asyncio.Event()
        self.disconnected = False

    async def disconnect(self) -> None:
        self.disconnected = True

    async def receive_packet(self, timeout: float = 5.0) -> bytes:
        self.receiving.set()
        try:
            await self.block.wait()
        except asyncio.CancelledError:
            self.joining.set()
            await self.block.wait()
        return b""


@pytest.mark.parametrize("model", ["IC-705", "IC-7610"])
@pytest.mark.parametrize(
    "site", ["shim", "release", "soft_disconnect", "force_cleanup", "rebuild"]
)
@virtual_clock
async def test_stop_pump_propagates_outer_cancel_after_cleanup(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, model: str, site: str
) -> None:
    radio = CoreRadio("test.invalid", model=model, auto_reconnect=False)
    runtime = radio._civ_runtime
    phase = radio._control_phase
    transport = PausedReceive()
    radio._civ_transport = transport
    radio._conn_state = RadioConnectionState.CONNECTED
    runtime.start_pump()
    await await_until(transport.receiving.is_set, description="pump receiving")
    pump = radio._civ_rx_task
    assert pump is not None
    monkeypatch.setattr(runtime, "stop_data_watchdog", AsyncMock())
    monkeypatch.setattr(runtime, "stop_worker", AsyncMock())
    monkeypatch.setattr(phase, "_send_open_close", AsyncMock())
    monkeypatch.setattr(radio, "_stop_audio_watchdog", AsyncMock())
    monkeypatch.setattr(radio, "_park_managed_tx", AsyncMock())
    if site == "rebuild":
        radio._civ_transport = None
        ctrl = ConnectMockTransport()
        ctrl.state = ConnectionState.CONNECTED
        ctrl._udp_transport = object()
        radio._ctrl_transport = ctrl
        replacement = ConnectMockTransport()
        monkeypatch.setattr(transport_module, "IcomCivTransport", lambda: replacement)
        monkeypatch.setattr(phase, "_after_reconnect_parts", AsyncMock())
        monkeypatch.setattr(runtime, "start_worker", lambda: None)
        monkeypatch.setattr(runtime, "start_data_watchdog", lambda: None)
        operation = phase.soft_reconnect()
    elif site == "release":
        operation = phase.release()
    elif site == "soft_disconnect":
        operation = radio.soft_disconnect()
    elif site == "force_cleanup":
        operation = radio._force_cleanup_civ()
    else:
        operation = radio._stop_civ_rx_pump()
    task = asyncio.create_task(operation)
    try:
        await await_until(transport.joining.is_set, description="stop_pump joining")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled()
        if site in {"release", "soft_disconnect", "force_cleanup"}:
            assert transport.disconnected
            assert radio._civ_transport is None
        if site == "rebuild":
            assert radio._civ_rx_task is None
    finally:
        transport.block.set()
        task.cancel()
        pump.cancel()
        await asyncio.gather(task, pump, return_exceptions=True)
        radio._civ_transport = None
        radio._conn_state = RadioConnectionState.DISCONNECTED


@pytest.mark.parametrize("with_pump", [False, True])
@virtual_clock
async def test_stop_pump_ignores_handled_cancellation(
    clock: VirtualClock,
    with_pump: bool,
) -> None:
    radio = CoreRadio("test.invalid", model="IC-705")

    async def stop_after_cancel() -> None:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass
        task.uncancel()
        await radio._civ_runtime.stop_pump()
        task.cancel()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass
        if with_pump:
            radio._civ_rx_task = asyncio.create_task(asyncio.Event().wait())
            await clock.elapse(0)
        await radio._civ_runtime.stop_pump()

    task = asyncio.create_task(stop_after_cancel())
    await task
