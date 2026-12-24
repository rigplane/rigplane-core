"""MOR-5777: a radio that refuses every request looks switched off.

An IC-7300 switched off by its button keeps its USB port and answers each
CI-V request ``FA``. These rows drive the production serial backends, pollers
and public state over a fake cable and compare a radio that refuses
everything, one that is silent on an open port, one that refuses only some
reads, and an idle one. The Yaesu rows feed ``?;``; they pin the shared rule,
not what a switched-off Yaesu does.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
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
from rigplane.web.radio_poller import RadioPoller
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import (
    attach_managed_tx_composition,
    prepare_managed_tx_observation_generation,
)
from rigplane_testkit.fixture_rows import read_cat_rows
from rigplane_testkit.serial import civ_serial
from rigplane_testkit.yaesu import FakeCatRadio
from rigplane_testkit.yaesu.replay import RecordedCatAnswerTable

from test_icom7610_serial_radio import _FakeUsbAudioDriver
from test_managed_tx_production_fake_wire import _HttpWriter
from test_serial_link_health import _api_json, _finish
from test_yaesu_audio import FakeAudioDriver
from testkit.ic705_fakes import ic705_usb_fake
from testkit.ic7300_fakes import ic7300_usb_fake

#: The bound ``test_production_pollers_bound_open_stream_silence`` gives the
#: silent radio; a refusing radio gets no longer one.
_LIMIT_S = 6.21

_RADIOS = ["ic7300", "ic705", "ftx1"]
_PTT_ON = b"\x1c\x00\x01"
_PTT_OFF = b"\x1c\x00\x00"


class _Radio:
    """The testkit's recorded radio on a wire that can refuse or fall silent.

    ``refuses`` sees the request body: the CI-V bytes between the addresses
    and ``FD``, or the CAT line without ``;``.
    """

    def __init__(self) -> None:
        self.refuses: Callable[[bytes], bool] = lambda _body: False
        self.silent = False
        self.opens = 0
        self.requests: list[bytes] = []

    def switch_off(self, behaviour: str) -> None:
        assert behaviour in ("refuses", "silent")
        self.silent = behaviour == "silent"
        self.refuses = lambda _body: behaviour == "refuses"

    def switch_on(self) -> None:
        self.silent = False
        self.refuses = lambda _body: False


class _CatWriter:
    """The CAT half of the wire: ``FakeCatRadio`` answers without its socket."""

    def __init__(self, wire: _Radio, fake: FakeCatRadio) -> None:
        self.wire = wire
        self.fake = fake
        self.reader = asyncio.StreamReader()

    def write(self, data: bytes) -> None:
        for line in data.split(b";")[:-1]:
            self.wire.requests.append(line)
            if self.wire.silent:
                continue
            reply = (
                "?;"
                if self.wire.refuses(line)
                else self.fake._reply_for(line.decode("ascii"))  # noqa: SLF001
            )
            if reply is not None:
                self.reader.feed_data(reply.encode("ascii"))

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.reader.feed_eof()

    async def wait_closed(self) -> None:
        return None


def _use_virtual_time(clock: VirtualClock, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every rigplane module reads ``clock``, so the pollers keep their cadence."""
    clock.scope_to(monkeypatch, civ_serial)
    monkeypatch.setattr(civ_serial, "asyncio", asyncio)
    view = civ_serial.time
    for name, module in tuple(sys.modules.items()):
        if (
            name.split(".")[0] in ("rigplane", "rigplane_testkit")
            and not name.startswith("rigplane.testing")
            and getattr(module, "time", None) is time
        ):
            monkeypatch.setattr(module, "time", view)
    monkeypatch.setitem(RadioPoller.__init__.__kwdefaults__, "clock", clock)


def _icom_rig(model: str, wire: _Radio) -> Any:
    fake = ic7300_usb_fake() if model == "ic7300" else ic705_usb_fake()
    answer = fake._answer  # noqa: SLF001

    def on_request(parsed: Any, connection: Any, frame: bytes) -> bytes | None:
        body = frame[4:-1]
        wire.requests.append(body)
        if wire.silent:
            return None
        if wire.refuses(body):
            return fake._nak()  # noqa: SLF001
        return answer(parsed, connection, frame)

    fake._answer = on_request  # type: ignore[method-assign]  # noqa: SLF001

    async def open_port(*_args: Any, **_kwargs: Any) -> Any:
        wire.opens += 1
        return await fake.open_serial_connection()

    radio_type: Any = Ic7300SerialRadio if model == "ic7300" else Ic705SerialRadio
    return radio_type(
        device="COM3",
        civ_link=SerialCivLink(
            device="COM3",
            open_serial_connection=open_port,
            require_optional_deps=False,
        ),
        audio_driver=_FakeUsbAudioDriver(),
        _enumerate_serial_ports_fn=lambda: [],
    )


def _rig(
    model: str, clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> tuple[_Radio, Any]:
    _use_virtual_time(clock, monkeypatch)
    wire = _Radio()
    if model != "ftx1":
        return wire, _icom_rig(model, wire)
    rows = read_cat_rows(Path(__file__).parent / "fixtures/ftx1/cat_pairs.jsonl")
    fake = FakeCatRadio(
        profile="ftx1", recorded_answers=RecordedCatAnswerTable.from_cat_pairs(rows)
    )

    async def open_port(*_args: Any, **_kwargs: Any) -> Any:
        wire.opens += 1
        writer = _CatWriter(wire, fake)
        return writer.reader, writer

    monkeypatch.setattr(cat_transport, "open_serial_port", open_port)
    return wire, YaesuCatRadio(
        device="COM3", profile=model, audio_driver=FakeAudioDriver()
    )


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
    wire, radio = _rig(model, clock, monkeypatch)
    server = _server(radio)
    try:
        await _finish(clock, radio.connect())
        await _finish(clock, server.start())
        await clock.elapse(10.0)
        assert _public(server) == ("ready", "unknown", True)
        opens = wire.opens

        wire.switch_off(behaviour)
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
            assert wire.opens == opens
            assert radio.control_connected is True

        wire.switch_on()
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
    wire, radio = _rig(model, clock, monkeypatch)
    server = _server(radio)
    refused: list[bytes] = []
    # What stays answered: frequency, mode, PTT and identity.
    answered = (b"\x03", b"\x04", b"\x19", b"\x1c\x00", b"\x25", b"\x26")
    answered += (b"ID", b"IF", b"FA", b"MD", b"TX")

    def refuses(body: bytes) -> bool:
        if body.startswith(answered):
            return False
        refused.append(body)
        return True

    try:
        await _finish(clock, radio.connect())
        await _finish(clock, server.start())
        await clock.elapse(10.0)
        wire.refuses = refuses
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
    wire, radio = _rig(model, clock, monkeypatch)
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
    wire, radio = _rig(model, clock, monkeypatch)
    server = _server(radio, read_only=False)
    queue: BoundedQueue[dict[str, Any]] = BoundedQueue(maxsize=10_000)
    try:
        await _finish(clock, radio.connect())
        await _finish(clock, server.start())
        await clock.elapse(10.0)
        server.register_control_event_queue(queue)
        assert _pushed_causes(queue) == []

        wire.switch_off("refuses")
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
@pytest.mark.parametrize(
    ("behaviour", "ons_while_off"), [("refuses", 1), ("silent", 0)]
)
async def test_key_requested_while_off_does_not_start_on_return(
    clock: VirtualClock,
    behaviour: str,
    ons_while_off: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire, radio = _rig("ic7300", clock, monkeypatch)
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    server = _server(radio)
    prepare_managed_tx_observation_generation(server)
    await composition.bind_state_store(server.command_state_store)
    attach_managed_tx_composition(server, composition)

    def sent(body: bytes) -> int:
        return wire.requests.count(body)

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

        wire.switch_off(behaviour)
        await clock.elapse(12.0)
        try:
            await press(True)
        except Exception:  # noqa: BLE001 - what the requester is told is not this row
            pass
        await clock.elapse(6.0)
        assert sent(_PTT_ON) == ons_while_off

        wire.switch_on()
        await clock.elapse(20.0)
        assert sent(_PTT_ON) == ons_while_off, "the old request keyed the radio"

        await press(False)
        await press(True)
        assert sent(_PTT_ON) == ons_while_off + 1
        offs = sent(_PTT_OFF)
        await press(False)
        assert sent(_PTT_OFF) > offs
    finally:
        await _finish(clock, server.stop())
        await _finish(clock, radio.disconnect())
