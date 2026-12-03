"""MOR-4936: serial teardown releases TX before retiring its keyed link."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from rigplane import RadioConnectionState
from rigplane.backends.icom7610 import Icom7610SerialRadio
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame
from rigplane.core.state_store import StateStore
from rigplane.core.exceptions import StaleBeforeWireError
from rigplane.core.tx_safety import TxOutcome, TxOwner, TxSource
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.runtime.managed_tx_state import ManagedTxOutcome
from rigplane.runtime import _civ_rx, radio as radio_module
from rigplane.backends import _icom_serial_base
from rigplane.testing.timing import VirtualClock
from rigplane.commands.commander import Priority

from test_icom7610_serial_radio import _FakeSerialCivLink, _FakeUsbAudioDriver


class _TxLink(_FakeSerialCivLink):
    ptt = False

    @property
    def io_available(self) -> bool:
        return self.connected and self.healthy

    async def connect(self) -> None:
        if self.connected and not self.healthy:
            await self.disconnect()
        await super().connect()

    async def send(self, frame: bytes) -> None:
        await super().send(frame)
        command = frame[4:-1]
        if command == b"\x1c\x00":
            self.queue_response(
                build_civ_frame(
                    CONTROLLER_ADDR, frame[2], 0x1C, 0x00, bytes([self.ptt])
                )
            )
        elif command in (b"\x1c\x00\x00", b"\x1c\x00\x01"):
            self.ptt = bool(command[-1])


@pytest.mark.parametrize("mounted", [False, True], ids=["legacy", "composition"])
@pytest.mark.parametrize("blocked", [False, True], ids=["answering", "blocked-off"])
@pytest.mark.parametrize("operation", ["disconnect", "soft_reconnect", "connect"])
async def test_serial_reconnecting_teardown_releases_before_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
    mounted: bool,
    blocked: bool,
    operation: str,
) -> None:
    for module in (_civ_rx, radio_module, _icom_serial_base):
        virtual_clock.scope_to(monkeypatch, module)
        monkeypatch.setattr(module, "asyncio", asyncio)

    async def complete(operation):
        task = asyncio.create_task(operation)
        await virtual_clock.elapse(6)
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            pytest.fail(f"{operation!r} did not finish within 6s")
        return task.result()

    monkeypatch.setenv("RIGPLANE_MANAGED_TX", "1")
    events: list[tuple[str, object | None]] = []
    link = _TxLink(lifecycle_events=events)
    radio = Icom7610SerialRadio(
        device="/nonexistent/mor4936",
        civ_link=link,
        audio_driver=_FakeUsbAudioDriver(),
    )
    composition = None
    if mounted:
        composition = ManagedTxComposition(
            radio, config_path=tmp_path / "managed-tx.json"
        )
        install_managed_tx_composition(radio, composition)
        store = StateStore()
        store.begin_provider_generation()
        await composition.bind_state_store(store)
    await complete(radio.connect())
    await radio._stop_civ_data_watchdog()
    if composition is not None:
        keyed = await composition.authority.submit_ptt(True, "serial-owner")
        assert keyed.outcome is ManagedTxOutcome.ACCEPTED
        await complete(keyed.wait_settlement())
    else:
        await complete(radio.rearm_managed_tx())
        runtime = radio._managed_tx_runtime
        assert runtime is not None
        keyed = await complete(
            runtime.request_on(TxOwner(TxSource.WEBSOCKET, "serial-owner"))
        )
        assert keyed.outcome is TxOutcome.ACCEPTED
    expected_on = bytes(radio._commands.ptt_on(to_addr=radio._radio_addr))
    expected_off = bytes(radio._commands.ptt_off(to_addr=radio._radio_addr))
    assert ("send", expected_on) in events
    assert link.ptt
    events.clear()
    off_started = asyncio.Event()
    unblock = asyncio.Event()
    send = link.send_written

    async def send_written(frame, *, is_current=None):
        if bytes(frame) == expected_off:
            events.append(("off-start", None))
            off_started.set()
            if blocked:
                await unblock.wait()
        await send(frame, is_current=is_current)

    monkeypatch.setattr(link, "send_written", send_written)
    radio._conn_state = RadioConnectionState.RECONNECTING
    link.ready = False
    if operation == "connect":
        link.healthy = False
    stopping = asyncio.create_task(getattr(radio, operation)())
    try:
        await virtual_clock.elapse(0.5)
        assert off_started.is_set()
        if blocked:
            assert not stopping.done()
            assert ("disconnect", None) not in events
        await virtual_clock.elapse(6)
        assert stopping.done(), "dead serial port held disconnect open"
        stopping.result()
        assert events.index(("off-start", None)) < events.index(("disconnect", None))
        if not blocked:
            assert events.index(("send", expected_off)) < events.index(
                ("disconnect", None)
            )
        if operation == "disconnect":
            assert not link.connected
            assert radio._civ_transport is None
            assert link.connect_calls == 1
    finally:
        unblock.set()
        await virtual_clock.elapse(6)
        await asyncio.gather(stopping, return_exceptions=True)
        if composition is not None:
            termination = asyncio.Event()
            termination.set()
            await complete(composition.shutdown(termination))
        cleanup = asyncio.create_task(radio._shutdown_managed_tx())
        await virtual_clock.elapse(6)
        assert cleanup.done()
        cleanup.result()
        cleanup = asyncio.create_task(radio.disconnect())
        await virtual_clock.elapse(6)
        assert cleanup.done()
        cleanup.result()


@pytest.mark.parametrize("command", ["on", "off-with-extra-data", "stale-off"])
async def test_reconnecting_release_bypass_refuses_keying_and_stale_writes(
    command: str, virtual_clock: VirtualClock
) -> None:
    link = _TxLink()
    radio = Icom7610SerialRadio(
        device="/nonexistent/mor4936",
        civ_link=link,
        audio_driver=_FakeUsbAudioDriver(),
    )
    radio._civ_transport = radio._serial_session.civ_transport
    radio._conn_state = RadioConnectionState.RECONNECTING
    frame = bytes(radio._commands.ptt_off(to_addr=radio._radio_addr))
    if command == "on":
        frame = bytes(radio._commands.ptt_on(to_addr=radio._radio_addr))
    elif command == "off-with-extra-data":
        frame = frame[:-1] + b"\x01\xfd"
    sending = asyncio.create_task(
        radio._send_civ_raw(
            frame,
            priority=Priority.FORCE_RELEASE,
            is_current=lambda: command != "stale-off",
        )
    )
    try:
        await virtual_clock.elapse(1)
        assert sending.done()
        with pytest.raises(StaleBeforeWireError):
            sending.result()
        assert not link.sent_frames
    finally:
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)
        await radio.disconnect()
