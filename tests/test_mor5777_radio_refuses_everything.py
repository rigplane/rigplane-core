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
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from rigplane.backends.ic705.serial import Ic705SerialRadio
from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.backends.yaesu_cat import transport as cat_transport
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core._bounded_queue import BoundedQueue
from rigplane.core.tx_observation import TxStateReading
from rigplane.runtime.managed_tx_authority import RETRY_DELAY_S
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.testing.timing import VirtualClock, virtual_clock
from rigplane.web._delta_encoder import apply_delta
from rigplane.web.handlers.control import ControlHandler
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


class _PageSocket:
    """The page's end of the control socket: keeps what the server sends."""

    outbound_progress = 0

    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []

    async def send_text(self, text: str) -> None:
        self.received.append(json.loads(text))


class _Operator:
    """PTT over the control socket, TX LOCK over HTTP, as the page sends them.

    ``press`` and ``release`` return what the page reads from the answer:
    ``(ok, code)``.
    """

    def __init__(
        self, clock: VirtualClock, server: WebServer, radio: Any, control: str
    ) -> None:
        self._clock = clock
        self._server = server
        self._control = control
        self._socket = _PageSocket()
        self._handler = ControlHandler(
            self._socket,  # type: ignore[arg-type]
            radio,
            "test",
            radio.model,
            server=server,
            managed_tx_authority=server._managed_tx_authority(),  # noqa: SLF001
            session_id="page",
            clock=clock,
        )
        self._handler._publish_session_liveness(live=True)  # noqa: SLF001

    async def press(self) -> tuple[bool, str | None]:
        if self._control == "PTT":
            return await self._ptt("ptt_on")
        return await self._lock("transmit_on")

    async def release(self) -> tuple[bool, str | None]:
        if self._control == "PTT":
            return await self._ptt("ptt_off")
        return await self._lock("force_off")

    async def _wait(self, operation: Awaitable[None]) -> None:
        task = asyncio.ensure_future(operation)
        try:
            await _elapse_until(self._clock, task.done, 15.0)
            assert task.done(), "the server did not answer the page in 15 s"
            task.result()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _ptt(self, name: str) -> tuple[bool, str | None]:
        command = {"type": "cmd", "id": name, "name": name, "params": {}}
        await self._wait(self._handler._handle_text(json.dumps(command)))  # noqa: SLF001
        answer = self._socket.received[-1]
        assert (answer["type"], answer["id"]) == ("response", name)
        return answer["ok"], answer.get("code")

    async def _http(self, method: str, path: str, body: bytes) -> dict[str, Any]:
        reader = asyncio.StreamReader()
        reader.feed_data(body)
        reader.feed_eof()
        writer = _HttpWriter()
        await self._wait(
            self._server._handle_http(  # noqa: SLF001
                writer,  # type: ignore[arg-type]
                method,
                path,
                headers={"content-length": str(len(body))},
                reader=reader,
            )
        )
        payload: dict[str, Any] = json.loads(
            bytes(writer.buffer).split(b"\r\n\r\n", 1)[1]
        )
        return payload

    async def _lock(self, operation: str) -> tuple[bool, str | None]:
        answer = await self._http(
            "POST",
            "/api/v1/managed-transmit/command",
            json.dumps({"operation": operation}).encode(),
        )
        return answer["ok"], answer.get("code")

    async def transmit(self) -> tuple[str, bool]:
        """The page's transmit document: what is held, and is a release owed."""
        document = await self._http("GET", "/api/v1/managed-transmit", b"")
        managed = document["managedTransmit"]
        return managed["intent"]["kind"], managed["releaseRequired"]


_REFUSED = (False, "radio_refused")
_NO_LINK = (False, "authority_unavailable")
_TAKEN = (True, None)


@asynccontextmanager
async def _station(
    model: str,
    control: str,
    clock: VirtualClock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[_Radio, WebServer, _Operator]]:
    """A running station with managed transmit, ten seconds after its start."""
    wire, radio = _rig(model, clock, monkeypatch)
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    server = _server(radio, read_only=False)
    prepare_managed_tx_observation_generation(server)
    await composition.bind_state_store(server.command_state_store)
    attach_managed_tx_composition(server, composition)
    try:
        await _finish(clock, radio.connect())
        await _finish(clock, server.start())
        await clock.elapse(10.0)
        yield wire, server, _Operator(clock, server, radio, control)
    finally:
        await _finish(clock, server.stop())
        await _finish(clock, radio.disconnect())


def _key_and_unkey(model: str) -> tuple[bytes, bytes]:
    return (b"TX1", b"TX0") if model == "ftx1" else (_PTT_ON, _PTT_OFF)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "publication_fails", [False, True], ids=["published", "failed"]
)
async def test_public_readiness_tracks_managed_tx_publication(
    publication_fails: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page gets both readiness transitions without radio or poller events."""
    reading = asyncio.Event()
    finish_read = asyncio.Event()

    async def read_transmit_state() -> TxStateReading:
        reading.set()
        await finish_read.wait()
        return TxStateReading(value=False, verified_readback=True)

    radio = SimpleNamespace(
        model="IC-7300",
        connected=True,
        control_connected=True,
        radio_ready=True,
        set_ptt=AsyncMock(),
        actuate=AsyncMock(side_effect=AssertionError("unexpected transmit actuation")),
        read_transmit_state=read_transmit_state,
        capabilities=set(),
    )
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    server = _server(radio)
    await composition.bind_state_store(server.command_state_store)
    attach_managed_tx_composition(server, composition)
    # Keep the real web subscription and delivery path, with no startup poller.
    monkeypatch.setattr("rigplane.web.web_startup.start_web_server", AsyncMock())
    if publication_fails:
        monkeypatch.setattr(
            composition.authority,
            "provider_available",
            AsyncMock(side_effect=RuntimeError("provider publication failed")),
        )
    await server.start()
    queue: BoundedQueue[dict[str, Any]] = BoundedQueue(maxsize=8)
    state = server.register_control_event_queue(queue)["data"]
    assert state["radioHealth"]["readiness"] == "ready"
    assert state["connection"]["radioReady"] is True
    publication = asyncio.create_task(composition.transport_ready(object()))
    try:
        await asyncio.wait_for(reading.wait(), timeout=2.0)
        event = await asyncio.wait_for(queue.get(), timeout=2.0)
        assert event["type"] == "state_update"
        state = apply_delta(state, event["data"])
        assert state["radioHealth"]["readiness"] == "recovering"
        assert state["connection"]["radioReady"] is False
        assert radio.radio_ready is True

        finish_read.set()
        if publication_fails:
            with pytest.raises(RuntimeError, match="provider publication failed"):
                await publication
        else:
            await publication
        event = await asyncio.wait_for(queue.get(), timeout=2.0)
        assert event["type"] == "state_update"
        state = apply_delta(state, event["data"])
        assert state["radioHealth"]["readiness"] == "ready"
        assert state["connection"]["radioReady"] is True
    finally:
        finish_read.set()
        await asyncio.gather(publication, return_exceptions=True)
        await server.stop()
        await composition.shutdown(asyncio.Event())


@virtual_clock
@pytest.mark.usefixtures("isolated_eibi_cache")
@pytest.mark.parametrize("model", ["ic7300", "ftx1"])
@pytest.mark.parametrize(
    ("behaviour", "control", "cause", "press", "ons", "release"),
    [
        # The key went out and was refused: its release is on the books.
        ("refuses", "PTT", "radio_powered_off_likely", _REFUSED, 1, _TAKEN),
        ("refuses", "TX LOCK", "radio_powered_off_likely", _REFUSED, 1, _TAKEN),
        # The link is lost, there is nowhere to send a key (MOR-6111). PTT has
        # nothing to release, so its release is taken as a no-op (MOR-6828);
        # force_off is taken without a condition.
        ("silent", "PTT", "radio_not_responding", _NO_LINK, 0, _TAKEN),
        ("silent", "TX LOCK", "radio_not_responding", _NO_LINK, 0, _TAKEN),
    ],
)
async def test_transmit_pressed_while_the_radio_is_switched_off(
    clock: VirtualClock,
    behaviour: str,
    control: str,
    cause: str,
    press: tuple[bool, str | None],
    ons: int,
    release: tuple[bool, str | None],
    model: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page hears the answer, and nothing starts by itself on return."""
    key, unkey = _key_and_unkey(model)
    async with _station(model, control, clock, tmp_path, monkeypatch) as station:
        wire, server, operator = station
        sent = wire.requests.count
        assert sent(key) == 0

        wire.switch_off(behaviour)
        await clock.elapse(12.0)
        assert _public(server)[1] == cause
        assert await operator.press() == press
        assert sent(key) == ons
        offs = sent(unkey)
        assert await operator.release() == release
        await clock.elapse(5.0)
        if behaviour == "refuses":
            # The open port takes a release, repeated until it is confirmed.
            assert sent(unkey) > offs
        assert (await operator.transmit())[0] == "rx"
        assert sent(key) == ons

        wire.switch_on()
        await _elapse_until(clock, lambda: _public(server)[0] == "ready", 15.0)
        assert _public(server)[0] == "ready"
        assert sent(key) == ons, "the old press keyed the radio on its return"
        assert await operator.press() == _TAKEN
        assert sent(key) == ons + 1
        offs = sent(unkey)
        assert await operator.release() == _TAKEN
        await clock.elapse(20.0)
        assert sent(unkey) > offs
        assert await operator.transmit() == ("rx", False)
        assert sent(key) == ons + 1


@virtual_clock
@pytest.mark.usefixtures("isolated_eibi_cache")
@pytest.mark.parametrize("model", ["ic7300", "ftx1"])
@pytest.mark.parametrize("control", ["PTT", "TX LOCK"])
@pytest.mark.parametrize(
    ("behaviour", "off_for_s", "port_open"),
    [
        ("refuses", 0.5, True),
        ("refuses", 12.0, True),
        # Let go before the silence is noticed, and after the port was closed.
        ("silent", 0.5, True),
        ("silent", 12.0, False),
    ],
)
async def test_release_goes_out_when_the_radio_is_switched_off_while_transmitting(
    clock: VirtualClock,
    behaviour: str,
    off_for_s: float,
    port_open: bool,
    control: str,
    model: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A release is taken, written or owed, and ends the transmission on return."""
    key, unkey = _key_and_unkey(model)
    async with _station(model, control, clock, tmp_path, monkeypatch) as station:
        wire, _, operator = station
        sent = wire.requests.count
        assert await operator.press() == _TAKEN
        await clock.elapse(1.0)
        assert sent(key) == 1
        assert await operator.transmit() == (
            "ptt" if control == "PTT" else "transmit",
            True,
        )

        wire.switch_off(behaviour)
        await clock.elapse(off_for_s)
        offs = sent(unkey)
        assert await operator.release() == _TAKEN
        await clock.elapse(5.0)
        if port_open:
            assert sent(unkey) > offs, "the release was not written"
        # No answer confirmed it, so it is owed, and nothing is held.
        assert await operator.transmit() == ("rx", True)

        offs = sent(unkey)
        wire.switch_on()
        took = await _elapse_until(clock, lambda: sent(unkey) > offs, 15.0)
        assert sent(unkey) > offs, "the owed release was not written on return"
        if behaviour == "refuses":
            # The port never closed, so only the repeat pause can pass first.
            assert took <= 2 * RETRY_DELAY_S
        await clock.elapse(20.0)
        assert await operator.transmit() == ("rx", False)
        assert sent(key) == 1, "the transmission started again"
