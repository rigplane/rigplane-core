"""MOR-5777: a radio switched off by its button refuses every request.

The USB port stays open and each CI-V request is answered ``FA``. These rows
drive the production serial backend, poller and public state over a fake cable
and compare three radios: one that refuses everything, one that is silent on
an open port, and one that refuses only some reads.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from rigplane.backends._icom_serial_base import _IcomSerialRadioBase
from rigplane.backends.ic705.serial import Ic705SerialRadio
from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.testing.timing import VirtualClock, virtual_clock
from rigplane.web.server import WebConfig, WebServer

from test_icom7610_serial_radio import _FakeUsbAudioDriver
from test_serial_link_health import _Cable, _finish, _patch_serial_monotonic, _Writer

_FREQUENCY = b"\x00\x40\x07\x14\x00"
_PTT_ON = b"\x1c\x00\x01"
#: The bound ``test_production_pollers_bound_open_stream_silence`` gives the
#: silent radio; a refusing radio gets no longer one.
_LIMIT_S = 6.21

_RADIOS: list[Any] = [
    pytest.param(Ic7300SerialRadio, id="ic7300"),
    pytest.param(Ic705SerialRadio, id="ic705"),
]


class _RefusingWriter(_Writer):
    """Answers ``FA`` to each request the cable's radio refuses."""

    cable: _RefusingCable

    async def drain(self) -> None:
        payloads, self.pending = self.pending, []
        for payload in payloads:
            body = payload[4:-1]
            if self.cable.respond and self.cable.refuses(body):
                self._answer(payload, b"\xfa")
            elif self.cable.respond and body in (b"\x25\x00", b"\x25\x01"):
                self._answer(payload, body + _FREQUENCY)
            else:
                self.pending = [payload]
                await super().drain()

    def _answer(self, payload: bytes, body: bytes) -> None:
        self.reader.feed_data(
            bytes((0xFE, 0xFE, payload[3], payload[2])) + body + b"\xfd"
        )


class _RefusingCable(_Cable):
    def __init__(self) -> None:
        super().__init__("icom")
        self.refuses: Callable[[bytes], bool] = lambda _body: False

    async def open(self, *args: Any, **kwargs: Any) -> tuple[Any, Any]:
        await super().open(*args, **kwargs)
        self.writer = _RefusingWriter(self, self.reader)
        return self.reader, self.writer

    def switch_off(self, behaviour: str) -> None:
        if behaviour == "refuses":
            self.refuses = lambda _body: True
        else:
            assert behaviour == "silent"
            self.respond = False

    def switch_on(self) -> None:
        self.refuses = lambda _body: False
        self.respond = True


def _rig(
    radio_type: type[_IcomSerialRadioBase],
) -> tuple[_RefusingCable, _IcomSerialRadioBase]:
    cable = _RefusingCable()
    radio = radio_type(
        device="COM3",
        civ_link=SerialCivLink(
            device="COM3",
            open_serial_connection=cable.open,
            require_optional_deps=False,
        ),
        audio_driver=_FakeUsbAudioDriver(),
        _enumerate_serial_ports_fn=lambda: [],
    )
    return cable, radio


def _server(radio: _IcomSerialRadioBase) -> WebServer:
    return WebServer(
        radio, WebConfig(host="127.0.0.1", port=0, discovery=False, read_only=True)
    )


def _public(server: WebServer) -> tuple[str, str, bool]:
    state = server._build_public_state_for_delivery()[1]
    health = state["radioHealth"]
    return (
        health["readiness"],
        health["likelyCause"],
        state["connection"]["radioReady"],
    )


async def _elapse_until(
    clock: VirtualClock, condition: Callable[[], bool], limit_s: float
) -> float:
    started = clock()
    while not condition() and clock() - started < limit_s:
        await clock.elapse(0.1)
    return clock() - started


@virtual_clock
@pytest.mark.usefixtures("isolated_eibi_cache")
@pytest.mark.parametrize("radio_type", _RADIOS)
@pytest.mark.parametrize(
    ("behaviour", "cause"),
    [("refuses", "radio_powered_off_likely"), ("silent", "radio_not_responding")],
)
async def test_switched_off_radio_leaves_ready_and_returns(
    clock: VirtualClock,
    behaviour: str,
    cause: str,
    radio_type: type[_IcomSerialRadioBase],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_serial_monotonic(clock, monkeypatch)
    cable, radio = _rig(radio_type)
    server = _server(radio)
    try:
        await _finish(clock, radio.connect())
        await _finish(clock, server.start())
        await clock.elapse(10.0)
        assert _public(server) == ("ready", "unknown", True)
        opens = cable.opens

        cable.switch_off(behaviour)
        took = await _elapse_until(
            clock, lambda: _public(server)[0] != "ready", _LIMIT_S
        )
        readiness, likely_cause, radio_ready = _public(server)
        assert readiness != "ready", f"still ready {took:.1f} s after switching off"
        assert (likely_cause, radio_ready) == (cause, False)
        for _ in range(300):
            await clock.elapse(0.1)
            assert _public(server)[0] != "ready"
        if behaviour == "refuses":
            # Power ON needs the port: a radio that refuses keeps it open.
            assert cable.opens == opens
            assert radio.control_connected is True

        cable.switch_on()
        await _elapse_until(clock, lambda: _public(server)[0] == "ready", 15.0)
        assert _public(server) == ("ready", "unknown", True)
    finally:
        await _finish(clock, server.stop())
        await _finish(clock, radio.disconnect())


@virtual_clock
@pytest.mark.usefixtures("isolated_eibi_cache")
@pytest.mark.parametrize("radio_type", _RADIOS)
async def test_radio_that_refuses_only_some_reads_stays_ready(
    clock: VirtualClock,
    radio_type: type[_IcomSerialRadioBase],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_serial_monotonic(clock, monkeypatch)
    cable, radio = _rig(radio_type)
    server = _server(radio)
    refused: list[bytes] = []

    def refuses(body: bytes) -> bool:
        if body[:1] in (b"\x03", b"\x19", b"\x25", b"\x27") or body == b"\x1c\x00":
            return False
        refused.append(body)
        return True

    try:
        await _finish(clock, radio.connect())
        await _finish(clock, server.start())
        await clock.elapse(10.0)
        cable.refuses = refuses
        for _ in range(300):
            await clock.elapse(0.1)
            assert _public(server) == ("ready", "unknown", True)
        assert len(set(refused)) >= 3
    finally:
        await _finish(clock, server.stop())
        await _finish(clock, radio.disconnect())


@virtual_clock
@pytest.mark.usefixtures("isolated_eibi_cache")
@pytest.mark.parametrize(("behaviour", "ons_while_off"), [("refuses", 1), ("silent", 0)])
async def test_key_requested_while_off_does_not_start_on_return(
    clock: VirtualClock,
    behaviour: str,
    ons_while_off: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_serial_monotonic(clock, monkeypatch)
    cable, radio = _rig(Ic7300SerialRadio)
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    server = _server(radio)
    await composition.bind_state_store(server.command_state_store)
    ons: list[float] = []
    write = _Writer.write

    def record(self: _Writer, data: bytes) -> None:
        if data[4:-1] == _PTT_ON:
            ons.append(clock())
        write(self, data)

    monkeypatch.setattr(_Writer, "write", record)

    async def press(on: bool) -> None:
        async def submit() -> None:
            submission = await composition.authority.submit_ptt(on, "test-owner")
            await submission.wait_settlement()

        operation: Awaitable[None] = submit()
        await _finish(clock, operation)

    try:
        await _finish(clock, radio.connect())
        await _finish(clock, server.start())
        await clock.elapse(10.0)

        cable.switch_off(behaviour)
        await clock.elapse(12.0)
        try:
            await press(True)
        except Exception:  # noqa: BLE001 - what the requester is told is not this row
            pass
        await clock.elapse(6.0)
        assert len(ons) == ons_while_off

        cable.switch_on()
        await clock.elapse(20.0)
        assert len(ons) == ons_while_off, "the old request keyed the returned radio"
        assert cable.transmitting is False

        await press(False)
        await press(True)
        assert len(ons) == ons_while_off + 1
        await press(False)
        assert cable.transmitting is False
    finally:
        await _finish(clock, server.stop())
        await _finish(clock, radio.disconnect())
