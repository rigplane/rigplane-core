"""MOR-5777: a radio that refuses every request looks switched off.

An IC-7300 switched off by its button keeps its USB port and answers each
CI-V request ``FA``. These rows drive the production serial backends, pollers
and public state over a fake cable and compare a radio that refuses
everything, one that is silent on an open port, one that refuses only some
reads, and an idle one. The Yaesu rows feed ``?;``; they pin the shared rule,
not what a switched-off Yaesu does.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from rigplane.backends.ic705.serial import Ic705SerialRadio
from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.backends.yaesu_cat import transport as cat_transport
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core._bounded_queue import BoundedQueue
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.testing.timing import VirtualClock, virtual_clock
from rigplane.web.server import WebConfig, WebServer

from test_icom7610_serial_radio import _FakeUsbAudioDriver
from test_managed_tx_production_fake_wire import _HttpWriter
from test_serial_link_health import (
    _api_json,
    _Cable,
    _finish,
    _patch_serial_monotonic,
    _Writer,
)
from test_yaesu_audio import FakeAudioDriver

_FREQUENCY = b"\x00\x40\x07\x14\x00"
_PTT_ON = b"\x1c\x00\x01"
#: The bound ``test_production_pollers_bound_open_stream_silence`` gives the
#: silent radio; a refusing radio gets no longer one.
_LIMIT_S = 6.21

_ICOM: dict[str, Any] = {"ic7300": Ic7300SerialRadio, "ic705": Ic705SerialRadio}
_RADIOS = [*_ICOM, "ftx1"]


class _RefusingWriter(_Writer):
    """Answers ``FA`` or ``?;`` to each request the cable's radio refuses."""

    cable: _RefusingCable

    async def drain(self) -> None:
        payloads, self.pending = self.pending, []
        for payload in payloads:
            yaesu = self.cable.personality == "yaesu"
            body = payload if yaesu else payload[4:-1]
            if self.cable.respond and self.cable.refuses(body):
                if yaesu:
                    self.reader.feed_data(b"?;")
                else:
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
    def __init__(self, personality: str) -> None:
        super().__init__(personality)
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


def _rig(model: str, monkeypatch: pytest.MonkeyPatch) -> tuple[_RefusingCable, Any]:
    if model not in _ICOM:
        cable = _RefusingCable("yaesu")
        monkeypatch.setattr(cat_transport, "open_serial_port", cable.open)
        return cable, YaesuCatRadio(
            device="COM3", profile=model, audio_driver=FakeAudioDriver()
        )
    cable = _RefusingCable("icom")
    radio = _ICOM[model](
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


def _server(radio: Any, *, read_only: bool = True) -> WebServer:
    return WebServer(
        radio,
        WebConfig(host="127.0.0.1", port=0, discovery=False, read_only=read_only),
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
@pytest.mark.parametrize("model", _RADIOS)
@pytest.mark.parametrize(
    ("behaviour", "cause"),
    [("refuses", "radio_powered_off_likely"), ("silent", "radio_not_responding")],
)
async def test_switched_off_radio_leaves_ready_and_returns(
    clock: VirtualClock,
    behaviour: str,
    cause: str,
    model: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_serial_monotonic(clock, monkeypatch)
    cable, radio = _rig(model, monkeypatch)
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
@pytest.mark.parametrize("model", _RADIOS)
async def test_radio_that_refuses_only_some_reads_stays_ready(
    clock: VirtualClock,
    model: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_serial_monotonic(clock, monkeypatch)
    cable, radio = _rig(model, monkeypatch)
    server = _server(radio)
    refused: list[bytes] = []

    def refuses(body: bytes) -> bool:
        if body in (b"ID;", b"IF;", b"FA;", b"TX;", b"\x1c\x00") or body[:1] in (
            b"\x03",
            b"\x19",
            b"\x25",
            b"\x27",
        ):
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
@pytest.mark.parametrize("model", _RADIOS)
async def test_idle_radio_that_refuses_nothing_stays_ready(
    clock: VirtualClock, model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_serial_monotonic(clock, monkeypatch)
    cable, radio = _rig(model, monkeypatch)
    server = _server(radio)
    try:
        await _finish(clock, radio.connect())
        await _finish(clock, server.start())
        await clock.elapse(10.0)
        for _ in range(600):
            await clock.elapse(0.1)
            assert _public(server) == ("ready", "unknown", True)
    finally:
        await _finish(clock, server.stop())
        await _finish(clock, radio.disconnect())


def _pushed_causes(queue: BoundedQueue[dict[str, Any]]) -> list[str]:
    return [
        json.dumps(event)
        for event in iter(lambda: None if queue.empty() else queue.get_nowait(), None)
        if "radio_powered_off_likely" in json.dumps(event)
    ]


@virtual_clock
@pytest.mark.usefixtures("isolated_eibi_cache")
@pytest.mark.parametrize("model", _RADIOS)
async def test_refusing_radio_reaches_the_page_and_the_station_seats(
    clock: VirtualClock, model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verdict is pushed without a request, and no seat blames the cable."""
    _patch_serial_monotonic(clock, monkeypatch)
    cable, radio = _rig(model, monkeypatch)
    server = _server(radio, read_only=False)
    queue: BoundedQueue[dict[str, Any]] = BoundedQueue(maxsize=10_000)
    try:
        await _finish(clock, radio.connect())
        await _finish(clock, server.start())
        await clock.elapse(10.0)
        server.register_control_event_queue(queue)
        assert _pushed_causes(queue) == []

        cable.switch_off("refuses")
        pushed: list[str] = []
        started = clock()
        while not pushed and clock() - started < _LIMIT_S:
            await clock.elapse(0.1)
            pushed = _pushed_causes(queue)
        assert pushed, "no state message named the cause"

        station = (await _api_json(server, "/api/v1/station"))["station"]
        assert station["readiness"] == "radio_powered_off_or_unreachable"
        assert "USB" not in station["message"]

        writer = _HttpWriter()
        connect = server._handle_http(  # noqa: SLF001
            writer,  # type: ignore[arg-type]
            "POST",
            "/api/v1/radio/connect",
            headers={},
        )
        await _finish(clock, connect)
        assert b"backend_recovering" not in bytes(writer.buffer)
        assert writer.status == 200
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
    cable, radio = _rig("ic7300", monkeypatch)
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
