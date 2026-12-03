"""G7250 operator controls through the real local API (MOR-4436 part A round 2).

Codex P1 on the round-1 profile-data commit (``f1d793c``): the corrected
G7250 values — ATT ``[0, 20]``, preamp ``[0, 1, 2]``, AGC OFF/FAST/SLOW =
``0/1/3``, CW pitch quantum 10, key speed 5-50 WPM — were pinned only at the
declaration level (``att_values == (0, 20)`` and friends). Owner rule: UI and
profile control changes need a seam-crossing test, so every case here drives
the real HTTP command handler against the real CLI-built G7250 radio over
the shared serial fake, and asserts the emitted CI-V bytes recorded by the
fake plus the served readback — never profile dict fields.

Harness (reused, not reinvented):

* ``tests/test_band_4m.py`` ``_station`` — a real ``WebServer`` on a real
  socket, the radio Core builds from the CLI options over the testkit
  ``CivSerialFake``, and a queue consumer that executes each submitted
  command through the poller (the role the running poller loop plays in
  production). Copied shape, G7250 build, no band plans.
* ``tests/test_web_split_writes.py`` ``_request`` — ``POST
  /api/v1/commands`` over a real socket.
* ``testkit/test_g7250_session_wire.py`` — ``_DEVICE``,
  ``_ANSWER_WINDOW_S`` and the bench ``RecordedAnswerTable``. No parallel
  fake: the shared ``CivSerialFake`` natively answers identity, frequency,
  mode, PTT and S-meter, and the bench table covers the recorded rows; the
  only addition is a small register overlay for the six operator-control
  registers this profile drives (same subclass pattern as that module's
  ``_G7250QuantizedPowerFake``). ATT / preamp / AGC echo the written
  bytes; the key-speed, MIC-gain and CW-pitch registers apply the
  reference's write/read formulas (MOR-4436 part A gate P1), so a wrong
  encode serves the quantized value instead of the request. Everything
  else falls through to ``super()``. The shared fake does not natively
  model ``0x11`` / ``0x16`` function / ``0x14`` level registers (unknown
  unicast reads answer NAK), so without the overlay the served readbacks
  could not be answered; with it every case below is expressible on
  the shared fake and no case is dropped. No test asserts on a recorded
  GET reply: the profile declares cw_pitch/key_speed
  ``command_response_observable`` (on-demand, never polled), so production
  owes those controls no bare GET, and every served value below is
  observed through the real local API (``GET /api/v1/state``) exactly like
  the ATT/PRE/AGC cases.

Readback path: the poller queues a post-write readback as a genuine
consequence of executing the command; the test dispatches it with one
production drain pass (``poller._send_query()``) and waits for the served
state the same way ``tests/test_ic9700_preamp.py`` does (bounded
``asyncio.timeout`` + ``asyncio.sleep(0)`` yields). No ``time.sleep``, no
wall-clock reads in test code (MOR-4075); the loop-time seeding copied from
``_station`` is the neighbouring pattern.
"""

from __future__ import annotations

from itertools import permutations
from dataclasses import replace
from types import SimpleNamespace

import pytest

from rigplane.commands import parse_civ_frame
from rigplane.commands.commander import IcomCommander
from rigplane.core.exceptions import CommandError, StaleBeforeWireError
from rigplane.commands.commander import Priority
from rigplane.core.tx_target import UnknownTxTarget
from rigplane.core.types import Mode
from rigplane.profiles import get_radio_profile
from rigplane.runtime._state_queries import acquisition_query_resolver_for_profile
from rigplane.runtime.callable_support import _absolute_vfo_frequency_readback
from rigplane.runtime.radio import IcomRadio
from rigplane.web.radio_poller import CommandQueue, SelectVfo, SetFreq
from rigplane.testing.timing import VirtualClock

from rigplane_testkit.serial import CivSerialFake
from serial_stub import SplitIcomTransport


import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any


from rigplane.backends.factory import create_radio
from rigplane.cli import _build_backend_config, _build_parser
from rigplane.commands import (
    CONTROLLER_ADDR,
    _level_bcd_decode,
    _level_bcd_encode,
    build_civ_frame,
)
from rigplane.core import serial_open
from rigplane.core.types import bcd_decode, bcd_encode
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.web.radio_poller import RadioPoller
from rigplane.web.server import WebConfig, WebServer
from test_web_server import _addr, _http_get
from test_web_split_writes import _request
from testkit.test_g7250_session_wire import (
    _ANSWER_WINDOW_S,
    _DEVICE,
    _bench_answer_table,
)

_CIV_ADDR = 0xA0  # G7250 CI-V address (rigs/g7250.toml, MOR-4436)


def _half_up(numerator: int, denominator: int) -> int:
    """Round-to-nearest with exact halves up (the reference's own ``round``)."""
    quotient, remainder = divmod(numerator, denominator)
    return quotient + (1 if 2 * remainder >= denominator else 0)


class _G7250OperatorFake(CivSerialFake):
    """The G7250 operator-control registers on the shared serial fake.

    ATT / preamp / AGC keep the echo-consistent minimal model (the same
    class as the whole-watt register in ``_G7250QuantizedPowerFake``):
    whatever the backend encoder wrote is what the readback decodes.
    Initial values mirror the bench audit (LIVE G7250 2026-11-09: ATT,
    preamp and NR/NB read ``00``); AGC starts at ``00`` (OFF) rather than
    the bench's MID shadow (``02``), which the new profile deliberately
    leaves uncommandable.

    The key-speed, MIC-gain and CW-pitch registers instead apply the
    vendor's documented write/read formulas (Xiegu G7250 CI-V Reference
    Rev 1.2 (2026-11-06), Tables 1-4/1-5/2-2; key speed and MIC gain
    confirmed floor-on-write/floor-on-read LIVE on G7250 V1.0.1 2026-11-14,
    CW pitch write not observable there — see ``[controls.cw_pitch]``):
    a SET stores the NATIVE value the written raw admits, and the bare GET
    answers the raw that native value reads back as — never an echo of
    the written bytes. That quantization is what the old echo model hid
    (a wrong encode still served the request). Initial values equal a
    raw-0 write, whose GET answers ``00 00`` exactly like the previous
    echo model.
    """

    def __init__(self, *, selected_slot: str = "A") -> None:
        super().__init__(
            model="G7250",
            civ_addr=_CIV_ADDR,
            model_id=b"\xa0",
            recorded_answers=_bench_answer_table(),
            frequency_hz=7_138_000,
            mode=0x00,
            filter_width=1,
            s_meter=63,
        )
        self._att = b"\x00"
        self._preamp = b"\x00"
        self._agc = b"\x00"
        # Native stored values (see the class docstring for the formulas).
        self._speed_wpm = 5  # write 5+floor(N*45/255), read floor((x-5)*255/45)
        self._pitch_hz = (
            400  # write 400+10*round(N*80/255), read round(255*(x-400)/800)
        )
        self._mic_native = 0  # write floor(N*30/255), read floor(x*255/30)
        self._absolute_vfo_frequencies = {0: 7_138_000, 1: 7_050_000}
        self._selected_vfo = int(selected_slot == "B")
        self.frequency_hz = self._absolute_vfo_frequencies[self._selected_vfo]
        self.vfo_settings = {0: (0x00, 1, 0x21), 1: (0x01, 2, 0x28)}

    def _answer(self, parsed: Any, connection: Any, frame: bytes) -> bytes | None:
        if parsed.receiver is None:
            if parsed.command == 0x11:
                if parsed.data:
                    self._att = bytes(parsed.data)
                    return self._ack()
                return build_civ_frame(
                    CONTROLLER_ADDR, self._civ_addr, 0x11, data=self._att
                )
            if parsed.command == 0x16 and parsed.sub in (0x02, 0x12):
                register = "_preamp" if parsed.sub == 0x02 else "_agc"
                if parsed.data:
                    setattr(self, register, bytes(parsed.data))
                    return self._ack()
                return build_civ_frame(
                    CONTROLLER_ADDR,
                    self._civ_addr,
                    0x16,
                    sub=parsed.sub,
                    data=getattr(self, register),
                )
            if parsed.command == 0x14 and parsed.sub in (0x09, 0x0B, 0x0C):
                if parsed.data:
                    raw = _level_bcd_decode(bytes(parsed.data))
                    if parsed.sub == 0x0C:
                        self._speed_wpm = 5 + (raw * 45) // 255
                    elif parsed.sub == 0x0B:
                        self._mic_native = (raw * 30) // 255
                    else:
                        self._pitch_hz = 400 + 10 * _half_up(raw * 80, 255)
                    return self._ack()
                if parsed.sub == 0x0C:
                    raw = (self._speed_wpm - 5) * 255 // 45
                elif parsed.sub == 0x0B:
                    raw = self._mic_native * 255 // 30
                else:
                    raw = _half_up(255 * (self._pitch_hz - 400), 800)
                data = _level_bcd_encode(raw)
                return build_civ_frame(
                    CONTROLLER_ADDR,
                    self._civ_addr,
                    0x14,
                    sub=parsed.sub,
                    data=data,
                )
            if parsed.command == 0x07 and parsed.data in (b"\x00", b"\x01"):
                self._selected_vfo = parsed.data[0]
                self.frequency_hz = self._absolute_vfo_frequencies[self._selected_vfo]
                return self._ack()
            if parsed.command == 0x25 and len(parsed.data) in (1, 6):
                selector = parsed.data[0]
                if selector not in (0, 1):
                    return self._nak()
                if len(parsed.data) == 6:
                    self._absolute_vfo_frequencies[selector] = bcd_decode(
                        parsed.data[1:]
                    )
                    self.frequency_hz = self._absolute_vfo_frequencies[
                        self._selected_vfo
                    ]
                    return self._ack()
                return build_civ_frame(
                    CONTROLLER_ADDR,
                    self._civ_addr,
                    0x25,
                    data=parsed.data
                    + bcd_encode(self._absolute_vfo_frequencies[selector]),
                )
            mode, filt, width_index = self.vfo_settings[self._selected_vfo]
            if parsed.command == 0x26 and parsed.data == b"\x00":
                return build_civ_frame(
                    CONTROLLER_ADDR,
                    self._civ_addr,
                    0x26,
                    data=bytes([0, mode, 0, filt]),
                )
            if parsed.command == 0x1A and parsed.sub == 0x03 and not parsed.data:
                return build_civ_frame(
                    CONTROLLER_ADDR,
                    self._civ_addr,
                    0x1A,
                    sub=0x03,
                    data=bytes([width_index]),
                )
        return super()._answer(parsed, connection, frame)


@contextlib.asynccontextmanager
async def _station(
    monkeypatch: pytest.MonkeyPatch,
    *,
    selected_slot: str = "A",
    bind: bool = True,
) -> AsyncIterator[
    tuple[WebServer, Any, _G7250OperatorFake, list[Any], asyncio.Event, RadioPoller]
]:
    """The band-4m harness over a G7250: real server socket, real radio on
    the register fake, real poller consumer. Yields the poller as well so
    tests can dispatch the production post-write readback drain."""
    fake = _G7250OperatorFake(selected_slot=selected_slot)

    async def opener(*, url: str, baudrate: int, **kw: Any) -> Any:
        return await fake.opener(url=url, baudrate=baudrate, **kw)

    monkeypatch.setattr(serial_open, "_open_with_idle_lines", opener)
    args = _build_parser().parse_args(
        ["--model", "G7250", "--serial-port", _DEVICE, "status"]
    )
    radio = create_radio(await _build_backend_config(args))
    radio._civ_get_timeout = _ANSWER_WINDOW_S
    radio._civ_min_interval = 0.0  # no hardware pacing sleep (MOR-4075: no real waits)
    radio._enumerate_serial_ports_fn = lambda: []  # no OS port enumeration
    await asyncio.wait_for(radio.connect(), 30)
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    poller = RadioPoller(radio, web.command_queue, state_store=web.command_state_store)
    web.command_state_store.apply_current(
        Observation(
            path=FieldPath.global_("tx_state", "ptt"),
            value=False,
            source=SourceMetadata(source="test", provider="tests"),
            timestamp_monotonic=asyncio.get_running_loop().time(),
            max_age=60,
        )
    )
    try:
        if bind:
            web._server = await asyncio.start_server(web._accept_client, "127.0.0.1", 0)
    except BaseException:
        await radio.disconnect()
        raise
    entries: list[Any] = []
    executed = asyncio.Event()

    async def consume() -> None:
        while True:
            await web.command_queue.wait(2)
            entry = web.command_queue.take_entry()
            assert entry is not None
            entries.append(entry)
            await poller._execute_queued_entry(entry)
            executed.set()

    consumer = asyncio.create_task(consume())
    try:
        yield web, radio, fake, entries, executed, poller
    finally:
        if web._server is not None:
            web._server.close()
            await web._server.wait_closed()
            web._server = None
        tasks = (consumer, *tuple(web._client_tasks))
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await radio.disconnect()


async def _http_state(host: str, port: int) -> dict:
    status, _, body = await _http_get(host, port, "/api/v1/state")
    assert status == 200, f"GET /api/v1/state: HTTP {status}"
    return json.loads(body)


async def _http_capabilities(host: str, port: int) -> dict:
    status, _, body = await _http_get(host, port, "/api/v1/capabilities")
    assert status == 200, f"GET /api/v1/capabilities: HTTP {status}"
    return json.loads(body)


async def _wait_served(
    host: str, port: int, keys: tuple[str, ...], expected: object
) -> dict:
    """Poll the served state until *keys* resolve to *expected*.

    Same bounded yield-loop shape as
    ``tests/test_ic9700_preamp.py`` (``asyncio.timeout`` +
    ``asyncio.sleep(0)``): the readback reply arrives through the radio's
    own RX pump after the drain pass sends it, so the test yields until
    the store credits it.
    """
    async with asyncio.timeout(5.0):
        while True:
            state = await _http_state(host, port)
            node: object = state
            for key in keys:
                if not isinstance(node, dict) or key not in node:
                    node = None
                    break
                node = node[key]
            if node == expected:
                return state
            await asyncio.sleep(0)


def _single_set(fake: CivSerialFake, command: int, sub: int | None) -> Any:
    """The one SET frame with data the fake recorded for a command."""
    writes = [
        frame
        for frame in fake.commands
        if frame.command == command
        and frame.sub == sub
        and frame.data
        and not (command == 0x25 and len(frame.data) == 1)
    ]
    assert len(writes) == 1, (
        f"expected exactly one SET for {command:#04x}/{sub}, "
        f"got {len(writes)}: {[(f.command, f.sub, bytes(f.data)) for f in fake.commands]}"
    )
    return writes[0]


@pytest.mark.asyncio
async def test_att_on_writes_20_and_serves_readback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ATT on is a write of 20 dB, not 1.

    Previous profile (``attenuator.values = [0, 1]``): level 20 is refused
    (``ValueError`` → HTTP 400) and the on-value wrote ``01`` — so the
    ``11 20`` frame assertion, the served ``att == 20`` and the served
    ``attValues == [0, 20]`` all fail there.
    """
    async with _station(monkeypatch) as (web, _radio, fake, entries, executed, poller):
        host, port = _addr(web)
        status, result = await _request(web, "http", "set_att", {"level": 20})
        assert status == 200, result
        assert result["ok"] is True
        await asyncio.wait_for(executed.wait(), 5)
        assert len(entries) == 1

        # FE FE 88 E0 11 20 FD on the wire.
        written = _single_set(fake, 0x11, None)
        assert written.to_addr == _CIV_ADDR
        assert bytes(written.data) == b"\x20"

        await poller._send_query()
        state = await _wait_served(host, port, ("main", "att"), 20)
        assert state["main"]["att"] == 20

        assert (await _http_capabilities(host, port))["attValues"] == [0, 20]


@pytest.mark.asyncio
async def test_preamp_pre2_writes_02_and_serves_readback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PRE2 is a write of ``16 02 02``.

    Previous profile (``preamp.values = [0, 1]``): level 2 is refused
    (``ValueError`` → HTTP 400), so the ``16 02 02`` frame assertion and
    the served ``preamp == 2`` both fail there.
    """
    async with _station(monkeypatch) as (web, _radio, fake, entries, executed, poller):
        host, port = _addr(web)
        status, result = await _request(web, "http", "set_preamp", {"level": 2})
        assert status == 200, result
        assert result["ok"] is True
        await asyncio.wait_for(executed.wait(), 5)
        assert len(entries) == 1

        # FE FE 88 E0 16 02 02 FD on the wire.
        written = _single_set(fake, 0x16, 0x02)
        assert written.to_addr == _CIV_ADDR
        assert bytes(written.data) == b"\x02"

        await poller._send_query()
        state = await _wait_served(host, port, ("main", "preamp"), 2)
        assert state["main"]["preamp"] == 2

        assert (await _http_capabilities(host, port))["preValues"] == [0, 1, 2]


@pytest.mark.asyncio
async def test_agc_slow_writes_03_and_capabilities_serve_slow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SLOW is resolved from the served capabilities and writes ``16 12 03``.

    Previous profile (``agc.modes = [0, 1, 2, 3]`` with SLOW = 2): the
    served labels resolve SLOW to 2, so the ``16 12 03`` frame assertion
    fails there — and the capabilities assertions (``[0, 1, 3]`` /
    OFF/FAST/SLOW, no AUTO) fail with it.
    """
    async with _station(monkeypatch) as (web, _radio, fake, entries, executed, poller):
        host, port = _addr(web)
        capabilities = await _http_capabilities(host, port)
        assert capabilities["agcModes"] == [0, 1, 3]
        assert capabilities["agcLabels"] == {"0": "OFF", "1": "FAST", "3": "SLOW"}
        slow = next(
            mode for mode, label in capabilities["agcLabels"].items() if label == "SLOW"
        )
        assert slow == "3"

        status, result = await _request(web, "http", "set_agc", {"mode": int(slow)})
        assert status == 200, result
        assert result["ok"] is True
        await asyncio.wait_for(executed.wait(), 5)
        assert len(entries) == 1

        # FE FE 88 E0 16 12 03 FD on the wire.
        written = _single_set(fake, 0x16, 0x12)
        assert written.to_addr == _CIV_ADDR
        assert bytes(written.data) == b"\x03"

        await poller._send_query()
        state = await _wait_served(host, port, ("main", "agc"), 3)
        assert state["main"]["agc"] == 3


@pytest.mark.asyncio
async def test_cw_pitch_410_encodes_raw_4_and_serves_410(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """410 Hz encodes to raw 4 (``14 09 00 04``) and is served back as 410 Hz.

    The profile declares ``encode_rounding = "ceil"`` (MOR-4436 part A
    gate P1): 410 Hz -> raw ceil((410-400)*255/800) = 4. The fake stores
    the reference's 400+10*round(4*80/255) = 410 Hz, so the served
    readback observed through the real local API is 410 Hz. Previous
    profile (``nearest_half_down``): 410 Hz encoded to raw 3
    (``14 09 00 03``) — so the SET frame assertion fails there — and the
    old echo fake could not tell the two apart. (Live-radio caveat in
    ``[controls.cw_pitch]``: pitch write is not observable on V1.0.1, so
    the harness keeps the reference formula unverified.)
    """
    async with _station(monkeypatch) as (web, _radio, fake, entries, executed, poller):
        host, port = _addr(web)
        status, result = await _request(web, "http", "set_cw_pitch", {"value": 410})
        assert status == 200, result
        assert result["ok"] is True
        await asyncio.wait_for(executed.wait(), 5)
        assert len(entries) == 1

        # FE FE 88 E0 14 09 00 04 FD on the wire.
        written = _single_set(fake, 0x14, 0x09)
        assert written.to_addr == _CIV_ADDR
        assert bytes(written.data) == b"\x00\x04"

        await poller._send_query()
        state = await _wait_served(host, port, ("cwPitch",), 410)
        assert state["cwPitch"] == 410


@pytest.mark.asyncio
async def test_key_speed_25_wpm_encodes_raw_114_and_serves_25(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """25 WPM encodes to raw 114 (``14 0C 01 14``) and is served back as 25 WPM.

    The profile declares ``encode_rounding = "ceil"`` (MOR-4436 part A
    gate P1): 25 WPM -> raw ceil((25-5)*255/45) = 114. The fake stores the
    reference's 5+floor(114*45/255) = 25 WPM, so the served readback
    observed through the real local API is 25 WPM. Previous profile
    (``nearest_half_down``): 25 WPM encoded to raw 113
    (``14 0C 01 13``) — so the SET frame assertion fails there — and the
    stored speed was 5+floor(113*45/255) = 24 WPM, so the served
    ``keySpeed == 25`` fails there too.
    """
    async with _station(monkeypatch) as (web, _radio, fake, entries, executed, poller):
        host, port = _addr(web)
        status, result = await _request(web, "http", "set_key_speed", {"speed": 25})
        assert status == 200, result
        assert result["ok"] is True
        await asyncio.wait_for(executed.wait(), 5)
        assert len(entries) == 1

        # FE FE 88 E0 14 0C 01 14 FD on the wire.
        written = _single_set(fake, 0x14, 0x0C)
        assert written.to_addr == _CIV_ADDR
        assert bytes(written.data) == b"\x01\x14"

        await poller._send_query()
        state = await _wait_served(host, port, ("keySpeed",), 25)
        assert state["keySpeed"] == 25


@pytest.mark.asyncio
async def test_mic_gain_85_raw_round_trips_through_the_reference_formulas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raw MIC gain 85 is stored as native 10 and served back as raw 85.

    ``set_mic_gain`` moves raw 0-255 levels end to end (runtime/radio.py,
    the validation STEP_LEVEL_255 matrix and the frontend all speak raw),
    so there is no display-driven HTTP form here: the display-band mapping
    (``[controls.mic_gain]`` 0-30, ``ceil``) is exercised by the loader
    round-trip test, not by this path. What the HTTP path can pin is the
    radio's quantization: the fake stores the reference's
    floor(85*30/255) = 10 and reads back raw floor(10*255/30) =
    85 (``00 85``) — 85 is a fixed point of the write/read pair, so the
    served value observed through the real local API equals the request. A
    non-fixed raw (e.g. 128, stored as native 15, read back as 127) serves
    the quantized readback, the same posture as every shipped Icom
    profile's raw levels.
    """
    async with _station(monkeypatch) as (web, _radio, fake, entries, executed, poller):
        host, port = _addr(web)
        status, result = await _request(web, "http", "set_mic_gain", {"level": 85})
        assert status == 200, result
        assert result["ok"] is True
        await asyncio.wait_for(executed.wait(), 5)
        assert len(entries) == 1

        # FE FE 88 E0 14 0B 00 85 FD on the wire.
        written = _single_set(fake, 0x14, 0x0B)
        assert written.to_addr == _CIV_ADDR
        assert bytes(written.data) == b"\x00\x85"

        await poller._send_query()
        state = await _wait_served(host, port, ("micGain",), 85)
        assert state["micGain"] == 85


@pytest.mark.asyncio
async def test_key_speed_5_wpm_encodes_raw_0_and_serves_5(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 5 WPM floor encodes to raw 0 and reads back as 5 WPM.

    Previous profile (key speed band 6-48 WPM): 5 is outside the domain
    and refused (``ValueError`` → HTTP 400), so nothing is written and
    nothing is served.
    """
    async with _station(monkeypatch) as (web, _radio, fake, entries, executed, poller):
        host, port = _addr(web)
        status, result = await _request(web, "http", "set_key_speed", {"speed": 5})
        assert status == 200, result
        assert result["ok"] is True
        await asyncio.wait_for(executed.wait(), 5)
        assert len(entries) == 1

        written = _single_set(fake, 0x14, 0x0C)
        assert written.to_addr == _CIV_ADDR
        assert bytes(written.data) == b"\x00\x00"

        await poller._send_query()
        state = await _wait_served(host, port, ("keySpeed",), 5)
        assert state["keySpeed"] == 5


@pytest.mark.asyncio
async def test_key_speed_50_wpm_encodes_raw_255_and_serves_50(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 50 WPM ceiling encodes to raw 255 and reads back as 50 WPM.

    Previous profile (key speed band 6-48 WPM): 50 is outside the domain
    and refused (``ValueError`` → HTTP 400), so nothing is written and
    nothing is served.
    """
    async with _station(monkeypatch) as (web, _radio, fake, entries, executed, poller):
        host, port = _addr(web)
        status, result = await _request(web, "http", "set_key_speed", {"speed": 50})
        assert status == 200, result
        assert result["ok"] is True
        await asyncio.wait_for(executed.wait(), 5)
        assert len(entries) == 1

        written = _single_set(fake, 0x14, 0x0C)
        assert written.to_addr == _CIV_ADDR
        assert bytes(written.data) == b"\x02\x55"

        await poller._send_query()
        state = await _wait_served(host, port, ("keySpeed",), 50)
        assert state["keySpeed"] == 50


@pytest.mark.asyncio
@pytest.mark.parametrize("selected_slot,selector", [("A", 0), ("B", 1)])
async def test_set_freq_writes_selected_slot_to_a0_and_serves_readback(
    monkeypatch: pytest.MonkeyPatch,
    selected_slot: str,
    selector: int,
) -> None:
    """Write absolute A/B via 25 00/01 and serve the selected frequency."""
    async with _station(monkeypatch, selected_slot=selected_slot) as station:
        web, _radio, fake, entries, executed, poller = station
        initial_frequencies = dict(fake._absolute_vfo_frequencies)
        host, port = _addr(web)
        status, result = await _request(
            web, "http", "set_freq", {"freq": 7_280_000, "receiver": 0}
        )
        assert status == 200, result
        assert result["ok"] is True
        await asyncio.wait_for(executed.wait(), 5)
        assert len(entries) == 1

        written = _single_set(fake, 0x25, None)
        assert written.to_addr == _CIV_ADDR
        assert written.sub is None
        assert bytes(written.data) == bytes([selector]) + bcd_encode(7_280_000)
        assert bcd_encode(7_280_000) == bytes.fromhex("00 00 28 07 00")
        assert not any(frame.command == 0x05 for frame in fake.commands)
        assert fake._absolute_vfo_frequencies == {
            **initial_frequencies,
            selector: 7_280_000,
        }
        assert not any(frame.command == 0x07 for frame in fake.commands)

        await poller._send_query()
        state = await _wait_served(host, port, ("main", "freqHz"), 7_280_000)
        assert state["main"]["freqHz"] == 7_280_000


# Trimmed from the receive-only G7250 LAN capture, 2026-12-03,
# Scope frames omitted; 03 is from the subsequent selected-frequency probe.
# Keep the A reply AFTER B select.
CAPTURE = (
    ("c2r", "fefea0e00701fd"),
    ("r2c", "fefee0a00701fd"),
    ("c2r", "fefea0e02500fd"),
    ("r2c", "fefee0a025000080270700fd"),
    ("c2r", "fefea0e02600fd"),
    ("r2c", "fefee0a02600000001fd"),
    ("c2r", "fefea0e02501fd"),
    ("r2c", "fefee0a025010040241400fd"),
    ("c2r", "fefea0e02601fd"),
    ("r2c", "fefee0a02601000001fd"),
    ("c2r", "fefea0e003fd"),
    ("r2c", "fefee0a0030040241400fd"),
)


class VfoPeer(SplitIcomTransport):
    """In-memory wire; no socket or physical radio."""

    def __init__(self, radio: IcomRadio) -> None:
        super().__init__(selected="A")
        self.radio = radio
        self.bodies: list[bytes] = []
        self.frequencies = {"A": 7_278_000, "B": 14_244_000}

    async def send_tracked(self, packet: bytes, *, is_current=None) -> None:
        if is_current is not None and not is_current():
            raise CommandError("stale command")
        request = parse_civ_frame(packet[packet.rindex(b"\xfe\xfe") :])
        command, data = request.command, request.data
        self.bodies.append(bytes([command]) + data)
        absolute = _absolute_vfo_frequency_readback(self.radio.profile)
        if command == 0x07:
            self.selected = "B" if data == b"\x01" else "A"
            reply = bytes([command]) + data if absolute else b"\xfb"
        elif command == 0x25:
            slot = (
                ("B" if data[0] else "A")
                if absolute
                else (
                    self.selected
                    if data[0] == 0
                    else ("A" if self.selected == "B" else "B")
                )
            )
            if len(data) == 6:
                self.frequencies[slot] = bcd_decode(data[1:])
                reply = b"\xfb"
            else:
                reply = bytes([command]) + data + bcd_encode(self.frequencies[slot])
        elif command == 0x03:
            reply = b"\x03" + bcd_encode(self.frequencies[self.selected])
        elif command == 0x26:
            if len(data) == 4:
                self.mode = data[1:]
                reply = b"\xfb"
            else:
                reply = bytes([command]) + data + getattr(self, "mode", b"\x00\x00\x01")
        elif command == 0x04:
            reply = b"\x04\x00\x01"
        elif command == 0x0F:
            reply = b"\x0f" + bytes([self.split])
        elif command == 0x1C:
            reply = b"\x1c\x00\x00"
        else:
            raise AssertionError(request)
        response = parse_civ_frame(
            build_civ_frame(0xE0, request.to_addr, reply[0], data=reply[1:])
        )
        await self.radio._civ_runtime._route_civ_frame(
            response, generation=self.radio._civ_epoch
        )


@pytest.fixture
async def pair(request):
    setting = getattr(request, "param", "G7250")
    model, with_poller = setting if isinstance(setting, tuple) else (setting, True)
    radio = IcomRadio("127.0.0.1", model=model)
    wire = VfoPeer(radio)
    radio._connected = True
    radio._civ_transport = wire
    radio._civ_min_interval = 0
    poller = (
        RadioPoller(radio, CommandQueue(), state_store=radio.state_store)
        if with_poller
        else None
    )
    try:
        yield radio, wire, poller
    finally:
        await radio._civ_runtime.stop_pump()
        radio._connected = False
        radio._civ_transport = None


ACTIVE = FieldPath.active("0", "freq_mode", "freq_hz")
BINDING = FieldPath.active_slot("0")
OTHER = FieldPath.unselected("0", "freq_mode", "freq_hz")


def value(radio, path):
    return radio.state_store.field(path).value


async def refresh(radio):
    for command, data in ((0x25, b"\x00"), (0x25, b"\x01"), (0x03, b"")):
        await radio.send_civ(command, data=data, wait_response=True)


@pytest.mark.parametrize("selection", ["unobserved", "equal", "contradictory"])
async def test_unknown_selection_still_publishes_operating_frequency(pair, selection):
    radio, wire, _ = pair
    server = WebServer(radio)
    if selection == "equal":
        wire.frequencies["B"] = wire.frequencies["A"]
        await refresh(radio)
    elif selection == "contradictory":
        await radio.send_civ(0x25, data=b"\x00", wait_response=True)
        await radio.send_civ(0x25, data=b"\x01", wait_response=True)
        wire.frequencies["A"] = 7_279_000
    await radio.send_civ(0x03, wait_response=True)

    state = server.build_public_state()
    assert state["main"]["freqHz"] == wire.frequencies["A"]
    assert state["fieldStatus"]["main.freqHz"]["observed"] is True
    assert state["fieldStatus"]["main.freqHz"]["freshness"] == "fresh"
    assert state["fieldStatus"]["main.activeSlot"]["observed"] is False
    assert not any(body[0] == 0x07 for body in wire.bodies)


async def test_slot_frequency_change_keeps_last_operating_frequency_published(pair):
    radio, wire, _ = pair
    server = WebServer(radio)
    await refresh(radio)
    wire.frequencies["A"] = 7_279_000
    await radio.send_civ(0x03, wait_response=True)
    await radio.send_civ(0x25, data=b"\x00", wait_response=True)

    state = server.build_public_state()
    assert state["main"]["freqHz"] == 7_279_000
    assert state["fieldStatus"]["main.freqHz"]["observed"] is True
    assert state["fieldStatus"]["main.activeSlot"]["observed"] is False


async def test_connect_selection_publishes_03_before_returning(pair):
    radio, wire, poller = pair
    server = WebServer(radio)
    wire.selected = "B"
    await refresh(radio)
    await poller.select_vfo_a_on_connect(read_only=False)

    state = server.build_public_state()
    assert state["main"]["freqHz"] == wire.frequencies["A"]
    assert state["fieldStatus"]["main.freqHz"]["observed"] is True
    assert wire.bodies[-1] == b"\x03"


async def test_resetting_slot_identity_keeps_observed_operating_frequency(pair):
    radio, _, poller = pair
    server = WebServer(radio)
    await refresh(radio)
    before = radio.state_store.field(ACTIVE)
    poller.reset_vfo_session()

    state = server.build_public_state()
    assert state["main"]["freqHz"] == 7_278_000
    assert state["fieldStatus"]["main.freqHz"]["observed"] is True
    assert state["fieldStatus"]["main.activeSlot"]["observed"] is False
    assert radio.state_store.field(ACTIVE).last_observed_monotonic == (
        before.last_observed_monotonic
    )


async def test_absolute_frequency_readback_does_not_enable_tx_target_derivation(pair):
    radio, _, poller = pair
    server = WebServer(radio)
    await refresh(radio)
    await radio.send_civ(0x0F, wait_response=True)
    poller._publish_tx_target()

    state = server.build_public_state()
    assert state["main"]["freqHz"] == 7_278_000
    assert state["txTarget"] == {"status": "unknown", "reason": "unsupported"}


@pytest.fixture(params=[False, True], ids=["direct", "commander"])
async def write_pair(pair, request):
    radio, _, _ = pair
    if request.param:
        commander = IcomCommander(radio._civ_runtime.execute_civ_raw)
        commander.start()
        radio._commander = commander
    try:
        yield pair
    finally:
        if request.param:
            await commander.stop()
            radio._commander = None


@pytest.mark.timeout(10)
@pytest.mark.parametrize("order", tuple(permutations((0, 1, 2))))
async def test_staggered_first_poll_after_b_select_keeps_write_route(
    write_pair, monkeypatch, virtual_clock: VirtualClock, order
):
    from rigplane.runtime import _civ_rx

    radio, wire, poller = write_pair
    virtual_clock.scope_to(monkeypatch, _civ_rx)
    monkeypatch.setattr(
        radio.state_store, "_freshness_clock", SimpleNamespace(now=virtual_clock)
    )
    await radio.set_vfo_slot("B")
    for _ in range(50):
        await virtual_clock.elapse(0.2)
        await radio.send_civ(0x03, wait_response=True)
    queries = ((0x03, b""), (0x25, b"\x00"), (0x25, b"\x01"))
    for index in order:
        command, data = queries[index]
        await virtual_clock.elapse(0.1)
        await radio.send_civ(command, data=data, wait_response=True)
    assert radio.radio_state.main.freq == 14_244_000
    await poller._execute(SetFreq(14_245_000))
    assert wire.frequencies == {"A": 7_278_000, "B": 14_245_000}


@pytest.mark.parametrize("slot", ["A", "B"])
async def test_repeated_writes_between_staggered_poll_answers(
    write_pair, monkeypatch, virtual_clock: VirtualClock, slot
):
    from rigplane.runtime import _civ_rx

    radio, wire, poller = write_pair
    virtual_clock.scope_to(monkeypatch, _civ_rx)
    monkeypatch.setattr(
        radio.state_store, "_freshness_clock", SimpleNamespace(now=virtual_clock)
    )
    await radio.set_vfo_slot(slot)
    await refresh(radio)
    other = "B" if slot == "A" else "A"
    untouched = wire.frequencies[other]
    queries = ((0x03, b""), (0x25, b"\x00"), (0x25, b"\x01"))
    for index in range(60):
        virtual_clock.advance(10)
        command, data = queries[index % len(queries)]
        await radio.send_civ(command, data=data, wait_response=True)
        target = 7_278_000 + (index % 3) * 1_000
        await poller._execute(SetFreq(target))
        assert wire.frequencies == {slot: target, other: untouched}
    assert sum(body[0] == 0x25 and len(body) == 7 for body in wire.bodies) == 60
    assert not any(body[0] == 0x05 for body in wire.bodies)


async def test_unchanged_poll_answers_refresh_binding_individually(
    pair, monkeypatch, virtual_clock: VirtualClock
):
    from rigplane.runtime import _civ_rx

    radio, _, _ = pair
    virtual_clock.scope_to(monkeypatch, _civ_rx)
    monkeypatch.setattr(
        radio.state_store, "_freshness_clock", SimpleNamespace(now=virtual_clock)
    )
    await refresh(radio)
    step = radio.state_store.field(BINDING).max_age * 0.4
    for _ in range(30):
        for command, data in ((0x03, b""), (0x25, b"\x00"), (0x25, b"\x01")):
            virtual_clock.advance(step)
            await radio.send_civ(command, data=data, wait_response=True)
            assert await radio.get_vfo_slot() == "A"


@pytest.mark.parametrize("missing", [b"\x03", b"\x25\x00", b"\x25\x01"])
async def test_write_requires_every_fresh_selection_answer(
    write_pair, monkeypatch, missing
):
    radio, wire, _ = write_pair
    await refresh(radio)
    execute = radio._civ_runtime._execute_civ_raw

    async def incomplete(frame, **kwargs):
        if frame[4:-1] == missing:
            return None
        return await execute(frame, **kwargs)

    monkeypatch.setattr(radio._civ_runtime, "_execute_civ_raw", incomplete)
    start = len(wire.bodies)
    with pytest.raises(CommandError, match="readback unavailable"):
        await radio.set_freq(7_279_000)
    assert all(len(body) <= 2 for body in wire.bodies[start:])
    assert wire.frequencies == {"A": 7_278_000, "B": 14_244_000}


async def test_fresh_contradiction_refuses_despite_cached_binding(
    write_pair, monkeypatch
):
    radio, wire, _ = write_pair
    await refresh(radio)
    execute = radio._civ_runtime._execute_civ_raw

    async def contradictory(frame, **kwargs):
        if frame[4:-1] == b"\x03":
            return parse_civ_frame(
                build_civ_frame(
                    0xE0, radio._radio_addr, 0x03, data=bcd_encode(7_100_000)
                )
            )
        return await execute(frame, **kwargs)

    monkeypatch.setattr(radio._civ_runtime, "_execute_civ_raw", contradictory)
    start = len(wire.bodies)
    with pytest.raises(CommandError, match="selection is unknown"):
        await radio.set_freq(7_279_000)
    assert all(len(body) <= 2 for body in wire.bodies[start:])


@pytest.mark.timeout(10)
async def test_commander_keeps_selection_reads_set_and_readback_together(
    pair, monkeypatch
):
    radio, wire, _ = pair
    entered = asyncio.Event()
    queued = asyncio.Event()
    send = wire.send_tracked

    async def hold_first_read(packet, **kwargs):
        if packet[packet.rindex(b"\xfe\xfe") + 4 : -1] == b"\x03":
            entered.set()
            await queued.wait()
        await send(packet, **kwargs)

    monkeypatch.setattr(wire, "send_tracked", hold_first_read)
    commander = IcomCommander(radio._civ_runtime.execute_civ_raw)
    commander.start()
    radio._commander = commander
    writing = asyncio.create_task(radio.set_freq(7_279_000))
    try:
        await entered.wait()
        await radio.send_civ(
            0x0F, wait_response=False, wait_dispatch=False, priority=Priority.BACKGROUND
        )
        queued.set()
        await writing
        await commander._queue.join()
        assert wire.bodies == [
            b"\x03",
            b"\x25\x00",
            b"\x25\x01",
            b"\x25\x00" + bcd_encode(7_279_000),
            b"\x25\x00",
            b"\x03",
            b"\x25\x01",
            b"\x0f",
        ]
    finally:
        queued.set()
        writing.cancel()
        await asyncio.gather(writing, return_exceptions=True)
        await commander.stop()
        radio._commander = None


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "slot,freq", [("A", 7_279_000), ("A", 7_278_000), ("B", 14_245_000)]
)
@pytest.mark.parametrize("ack_in_send", [False, True])
async def test_polling_new_frequency_before_ack_does_not_fail_applied_write(
    write_pair, monkeypatch, slot, freq, ack_in_send, virtual_clock: VirtualClock
):
    from rigplane.runtime import _civ_rx

    radio, wire, poller = write_pair
    virtual_clock.scope_to(monkeypatch, _civ_rx)
    wire.selected = slot
    if freq == 7_278_000:
        wire.frequencies["A"] = 7_279_000
    await refresh(radio)
    applied = asyncio.Event()
    release_ack = asyncio.Event()
    route = radio._civ_runtime._route_civ_frame
    pending_ack = []

    async def delayed_ack(frame, **kwargs):
        if frame.command == 0xFB:
            pending_ack.append((frame, kwargs))
            applied.set()
            if ack_in_send:
                await release_ack.wait()
            else:
                return
        await route(frame, **kwargs)

    monkeypatch.setattr(radio._civ_runtime, "_route_civ_frame", delayed_ack)
    writing = asyncio.create_task(poller._execute(SetFreq(freq)))
    try:
        await applied.wait()
        assert wire.frequencies[slot] == freq
        for command, data in ((0x03, b""), (0x25, b"\x00"), (0x25, b"\x01")):
            await virtual_clock.elapse(0.05)
            reply = (
                bytes([command]) + bcd_encode(wire.frequencies[slot])
                if command == 0x03
                else bytes([command])
                + data
                + bcd_encode(wire.frequencies["B" if data[0] else "A"])
            )
            await route(
                parse_civ_frame(
                    build_civ_frame(0xE0, radio._radio_addr, reply[0], data=reply[1:])
                ),
                generation=radio._civ_epoch,
            )
        release_ack.set()
        if not ack_in_send:
            frame, kwargs = pending_ack.pop()
            await route(frame, **kwargs)
        await writing
    finally:
        release_ack.set()
        writing.cancel()
        await asyncio.gather(writing, return_exceptions=True)
    assert wire.frequencies[slot] == freq


@pytest.mark.timeout(10)
async def test_stale_unchanged_slots_do_not_discard_new_operating_sample(
    write_pair, monkeypatch, virtual_clock: VirtualClock
):
    from rigplane.runtime import _civ_rx

    radio, wire, _ = write_pair
    virtual_clock.scope_to(monkeypatch, _civ_rx)
    monkeypatch.setattr(
        radio.state_store, "_freshness_clock", SimpleNamespace(now=virtual_clock)
    )
    await refresh(radio)
    ttl = radio.state_store.field(ACTIVE).max_age
    await virtual_clock.elapse(ttl + 1)
    radio.state_store.mark_stale_due(now=virtual_clock())
    for command, data in ((0x03, b""), (0x25, b"\x00"), (0x25, b"\x01")):
        await virtual_clock.elapse(0.1)
        await radio.send_civ(command, data=data, wait_response=True)
    await radio.set_freq(7_279_000)
    assert wire.frequencies["A"] == 7_279_000


@pytest.mark.timeout(10)
async def test_selection_change_at_final_wire_guard_refuses_without_set(
    write_pair, monkeypatch
):
    radio, wire, _ = write_pair
    await refresh(radio)
    sent = list(wire.bodies)
    send = wire.send_tracked

    async def selection_moves_before_send(packet, *, is_current=None):
        body = packet[packet.rindex(b"\xfe\xfe") + 4 : -1]
        if body[0] != 0x25 or len(body) != 7:
            return await send(packet, is_current=is_current)
        with radio._vfo_selection_change():
            await send(packet, is_current=is_current)

    monkeypatch.setattr(wire, "send_tracked", selection_moves_before_send)
    with pytest.raises(StaleBeforeWireError):
        await radio.set_freq(7_279_000)
    assert wire.bodies[len(sent) :] == [b"\x03", b"\x25\x00", b"\x25\x01"]
    assert wire.frequencies == {"A": 7_278_000, "B": 14_244_000}


@pytest.mark.timeout(10)
async def test_retired_session_after_set_is_still_rejected(write_pair, monkeypatch):
    from rigplane.core.exceptions import ConnectionError

    radio, wire, _ = write_pair
    await refresh(radio)
    send = wire.send_tracked

    async def retire_after_send(packet, *, is_current=None):
        await send(packet, is_current=is_current)
        body = packet[packet.rindex(b"\xfe\xfe") + 4 : -1]
        if body[0] == 0x25 and len(body) == 7:
            radio._civ_epoch += 1

    monkeypatch.setattr(wire, "send_tracked", retire_after_send)
    with pytest.raises(ConnectionError, match="retired session"):
        await radio.set_freq(7_279_000)
    assert wire.frequencies["A"] == 7_279_000


async def test_capture_b_selected_never_publishes_a_as_current(pair):
    radio, wire, poller = pair

    published = []

    def on_state_change(name, data):
        if name != "state_store_changed":
            return
        try:
            current = value(radio, ACTIVE)
        except KeyError:
            return
        published.append((current, radio.radio_state.main.freq))

    radio._on_state_change = on_state_change
    await radio.set_vfo_slot("B")
    assert wire.bodies == [b"\x07\x01"]
    assert value(radio, BINDING) == "B"
    for direction, hex_frame in CAPTURE[2:]:
        if direction != "r2c":
            continue
        await radio._civ_runtime._route_civ_frame(
            parse_civ_frame(bytes.fromhex(hex_frame)), generation=radio._civ_epoch
        )
        try:
            current = value(radio, ACTIVE)
        except KeyError:
            continue
        assert current == 14_244_000
        assert radio.radio_state.main.freq == 14_244_000
    assert published
    assert set(published) == {(14_244_000, 14_244_000)}
    assert value(radio, ACTIVE) == 14_244_000
    assert value(radio, BINDING) == "B"
    assert value(radio, OTHER) == 7_278_000
    for slot in ("A", "B"):
        assert (
            value(radio, FieldPath.vfo_slot("0", slot, "freq_mode", "freq_hz"))
            == wire.frequencies[slot]
        )
    await radio.send_civ(0x0F, wait_response=True)
    assert poller._compute_tx_target() == UnknownTxTarget(reason="unsupported")


async def test_front_panel_switch_is_followed_without_core_select(pair):
    radio, wire, poller = pair
    await refresh(radio)
    assert value(radio, BINDING) == "A"
    published = []

    def on_state_change(name, data):
        if name != "state_store_changed":
            return
        try:
            current = value(radio, ACTIVE)
        except KeyError:
            return
        published.append((current, radio.radio_state.main.freq))

    radio._on_state_change = on_state_change
    wire.selected = "B"
    await radio.send_civ(0x03, wait_response=True)
    assert published
    assert set(published) == {(14_244_000, 14_244_000)}
    assert value(radio, ACTIVE) == 14_244_000
    with pytest.raises(KeyError):
        value(radio, BINDING)
    assert isinstance(poller._compute_tx_target(), UnknownTxTarget)
    await refresh(radio)
    assert value(radio, BINDING) == "B"
    assert value(radio, OTHER) == 7_278_000
    assert not any(body[0] == 0x07 for body in wire.bodies)


@pytest.mark.parametrize("known", [None, "A", "B"])
async def test_equal_frequencies_keep_only_last_known_slot(pair, known):
    radio, wire, _ = pair
    if known:
        await radio.set_vfo_slot(known)
    wire.frequencies["B"] = wire.frequencies["A"]
    await refresh(radio)
    assert value(radio, ACTIVE) == 7_278_000
    if known:
        assert await radio.get_vfo_slot() == known
        await radio.set_freq(7_279_000)
        assert wire.frequencies[known] == 7_279_000
    else:
        with pytest.raises(CommandError, match="selection is unknown"):
            await radio.set_freq(7_279_000)
        assert all(body[0] != 0x05 and len(body) <= 2 for body in wire.bodies)


async def test_equal_frequencies_preserve_last_passively_resolved_slot(pair):
    radio, wire, _ = pair
    wire.selected = "B"
    await refresh(radio)
    wire.frequencies["A"] = wire.frequencies["B"]
    await refresh(radio)
    assert await radio.get_vfo_slot() == "B"


async def test_connect_selects_a_once_and_session_reset_forgets_it(pair):
    radio, wire, poller = pair
    await poller.select_vfo_a_on_connect(read_only=False)
    await poller.select_vfo_a_on_connect(read_only=False)
    assert wire.bodies.count(b"\x07\x00") == 1
    assert value(radio, BINDING) == "A"
    wire.frequencies["B"] = wire.frequencies["A"]
    await refresh(radio)
    assert await radio.get_vfo_slot() == "A"
    poller.reset_vfo_session()
    await refresh(radio)
    with pytest.raises(CommandError, match="selection is unknown"):
        await radio.get_vfo_slot()


@pytest.mark.parametrize("selected", ["A", "B"])
async def test_frequency_write_uses_resolved_slot_never_05(pair, selected):
    radio, wire, _ = pair
    wire.selected = selected
    await refresh(radio)
    await radio.set_freq(14_245_000)
    assert wire.frequencies[selected] == 14_245_000
    other = "A" if selected == "B" else "B"
    assert wire.frequencies[other] == (7_278_000 if other == "A" else 14_244_000)
    assert not any(body[0] == 0x05 for body in wire.bodies)
    selector = b"\x00" if selected == "A" else b"\x01"
    assert b"\x25" + selector + bcd_encode(14_245_000) in wire.bodies


@pytest.mark.parametrize("slot", ["A", "B"])
async def test_unselected_frequency_write_resolves_fresh_absolute_slot(
    write_pair, slot
):
    radio, wire, _ = write_pair
    wire.selected = slot
    other = "B" if slot == "A" else "A"
    untouched = wire.frequencies[slot]
    assert (
        await radio.write_relative_vfo_frequency(7_100_000, selected=False) == 7_100_000
    )
    assert wire.frequencies == {slot: untouched, other: 7_100_000}
    assert wire.selected == slot


async def test_queued_write_refuses_selection_aba(pair, monkeypatch):
    radio, wire, _ = pair
    await radio.set_vfo_slot("A")

    async def queued_send(*args, **kwargs):
        await radio.set_vfo_slot("B")
        await radio.set_vfo_slot("A")
        await kwargs["dispatch"]()
        raise AssertionError("stale SET reached the wire")

    monkeypatch.setattr(radio, "_commander", SimpleNamespace(send=queued_send))

    # The synthetic queue runs the selection changes directly.
    async def select(slot):
        with radio._vfo_selection_change():
            wire.selected = slot

    monkeypatch.setattr(radio, "set_vfo_slot", select)
    with pytest.raises(CommandError, match="selection changed"):
        await radio.write_relative_vfo_frequency(14_245_000, selected=True)
    assert all(body[0] == 0x07 for body in wire.bodies)


async def test_partial_refresh_does_not_reuse_previous_slot_pair(pair):
    radio, wire, _ = pair
    await refresh(radio)
    wire.frequencies["A"] = 7_279_000
    await radio.send_civ(0x25, data=b"\x00", wait_response=True)
    assert value(radio, ACTIVE) == 7_278_000
    with pytest.raises(KeyError):
        value(radio, BINDING)
    await radio.send_civ(0x03, wait_response=True)
    assert value(radio, ACTIVE) == 7_279_000
    with pytest.raises(KeyError):
        value(radio, BINDING)
    await radio.send_civ(0x25, data=b"\x01", wait_response=True)
    assert value(radio, BINDING) == "A"


async def test_profile_queries_change_frequency_only(pair):
    radio, _, _ = pair
    assert _absolute_vfo_frequency_readback(radio.profile)
    resolve = acquisition_query_resolver_for_profile(radio.profile)
    assert resolve(ACTIVE).command == 0x03
    for slot, selector in (("A", 0), ("B", 1)):
        query = resolve(FieldPath.vfo_slot("0", slot, "freq_mode", "freq_hz"))
        assert (query.command, query.data) == (0x25, bytes([selector]))
    query = resolve(FieldPath.active("0", "freq_mode", "mode"))
    assert (query.command, query.data) == (0x26, b"\x00")
    assert resolve(OTHER) is None


async def test_mode_writes_keep_origin_main_26_route(pair):
    radio, wire, _ = pair
    await radio.set_mode(Mode.CW)
    assert any(body[:2] == b"\x26\x00" and len(body) == 5 for body in wire.bodies)
    assert not any(body[0] == 0x04 for body in wire.bodies)


@pytest.mark.parametrize("pair", ["IC-7300", "IC-705"], indirect=True)
async def test_selected_unselected_profiles_unchanged(pair):
    radio, wire, poller = pair
    assert not _absolute_vfo_frequency_readback(radio.profile)
    assert radio.profile.vfo_readback == "selected_unselected"
    await poller._execute(SelectVfo("B"))
    assert value(radio, ACTIVE) == 14_244_000
    assert b"\x26\x00" in wire.bodies
    assert b"\x26\x01" in wire.bodies
    query = acquisition_query_resolver_for_profile(radio.profile)(ACTIVE)
    assert (query.command, query.data) == (0x25, b"\x00")


def test_cat_and_dual_rx_profiles_do_not_opt_in():
    for model in ("FT-991A", "IC-7610"):
        profile = get_radio_profile(model)
        assert not _absolute_vfo_frequency_readback(profile)


async def test_shared_mechanism_uses_profile_fact_without_model_identity(pair):
    radio, wire, _ = pair
    radio._profile = replace(
        get_radio_profile("G7250"),
        model="IC-705",
    )
    wire.selected = "B"
    await refresh(radio)
    assert value(radio, ACTIVE) == 14_244_000
    assert await radio.get_vfo_slot() == "B"
    await radio.set_freq(14_245_000)
    assert wire.frequencies["B"] == 14_245_000


async def test_tuning_between_reads_is_resolved_again_for_write(pair):
    radio, wire, _ = pair
    await radio.send_civ(0x25, data=b"\x00", wait_response=True)
    await radio.send_civ(0x25, data=b"\x01", wait_response=True)
    wire.frequencies["A"] = 7_279_000
    await radio.send_civ(0x03, wait_response=True)
    assert value(radio, ACTIVE) == 7_279_000
    with pytest.raises(CommandError, match="selection is unknown"):
        await radio.get_vfo_slot()
    await radio.set_freq(7_280_000)
    await refresh(radio)
    assert await radio.get_vfo_slot() == "A"


async def test_retired_generation_cannot_restore_selection(pair):
    radio, _, _ = pair
    await refresh(radio)
    generation = radio.state_store.provider_generation
    radio.state_store.begin_provider_generation()
    for _, hex_frame in CAPTURE:
        if hex_frame[4:8] != "e0a0":
            continue
        radio._civ_runtime._apply_state_store_observations(
            parse_civ_frame(bytes.fromhex(hex_frame)), generation=generation
        )
    with pytest.raises(CommandError, match="selection is unknown"):
        await radio.get_vfo_slot()


async def test_expired_partial_pair_cannot_resolve_selection(pair, monkeypatch):
    from rigplane.runtime import _civ_rx
    from rigplane.testing.timing import VirtualClock

    clock = VirtualClock(start=100)
    clock.scope_to(monkeypatch, _civ_rx)
    radio, _, _ = pair
    monkeypatch.setattr(
        radio.state_store, "_freshness_clock", SimpleNamespace(now=clock)
    )
    await radio.send_civ(0x25, data=b"\x00", wait_response=True)
    a = radio.state_store.field(FieldPath.vfo_slot("0", "A", "freq_mode", "freq_hz"))
    clock.advance(a.max_age + 1)
    await radio.send_civ(0x25, data=b"\x01", wait_response=True)
    await radio.send_civ(0x03, wait_response=True)
    assert value(radio, ACTIVE) == 7_278_000
    with pytest.raises(CommandError, match="selection is unknown"):
        await radio.get_vfo_slot()
    await radio.set_freq(7_279_000)
    await refresh(radio)
    assert await radio.get_vfo_slot() == "A"


async def test_expired_resolved_binding_is_refreshed_inside_write(pair, monkeypatch):
    from rigplane.runtime import _civ_rx
    from rigplane.testing.timing import VirtualClock

    clock = VirtualClock(start=100)
    clock.scope_to(monkeypatch, _civ_rx)
    radio, wire, _ = pair
    monkeypatch.setattr(
        radio.state_store, "_freshness_clock", SimpleNamespace(now=clock)
    )
    await refresh(radio)
    binding = radio.state_store.field(BINDING)
    clock.advance(binding.max_age + 1)
    start = len(wire.bodies)
    await radio.set_freq(7_279_000)
    assert wire.bodies[start : start + 3] == [b"\x03", b"\x25\x00", b"\x25\x01"]
    assert wire.frequencies["A"] == 7_279_000


async def test_03_before_old_selected_slot_cannot_change_legacy_current(pair):
    radio, wire, _ = pair
    wire.selected = "B"
    await refresh(radio)
    assert radio.radio_state.main.freq == 14_244_000
    wire.selected = "A"
    await radio.send_civ(0x03, wait_response=True)
    assert radio.radio_state.main.freq == 7_278_000
    await radio.send_civ(0x25, data=b"\x01", wait_response=True)
    assert radio.radio_state.main.freq == 7_278_000
    await radio.send_civ(0x25, data=b"\x00", wait_response=True)
    assert radio.radio_state.main.freq == 7_278_000
    await radio.send_civ(0x03, wait_response=True)
    assert await radio.get_vfo_slot() == "A"
    assert radio.radio_state.main.vfo_a.freq_hz == 7_278_000
    assert radio.radio_state.main.vfo_b.freq_hz == 14_244_000


@pytest.mark.parametrize("pair", ["G7250", "IC-705"], indirect=True)
@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize("outcome", ["success", "nak", "unacknowledged", "unavailable"])
async def test_frequency_write_lifecycle_is_shared(
    pair, monkeypatch, selected, outcome
):
    radio, wire, _ = pair
    wire.selected = "B"
    events = []
    wrote = False

    async def intercept(command, data, execute):
        nonlocal wrote
        if command == 0x25 and len(data) == 6:
            wrote = True
            events.append("set")
            if outcome in {"nak", "unacknowledged"}:
                return (
                    parse_civ_frame(build_civ_frame(0xE0, radio._radio_addr, 0xFA))
                    if outcome == "nak"
                    else None
                )
        elif command == 0x25 and wrote:
            events.append("read")
            if outcome == "unavailable":
                return None
        return await execute()

    if _absolute_vfo_frequency_readback(radio.profile):
        execute = radio._civ_runtime._execute_civ_raw

        async def raw(frame, **kwargs):
            request = parse_civ_frame(frame)
            return await intercept(
                request.command, request.data, lambda: execute(frame, **kwargs)
            )

        monkeypatch.setattr(radio._civ_runtime, "_execute_civ_raw", raw)
    else:
        send = radio.send_civ

        async def relative(command, sub=None, *, data=b"", **kwargs):
            return await intercept(
                command, data, lambda: send(command, sub, data=data, **kwargs)
            )

        monkeypatch.setattr(radio, "send_civ", relative)

    async def write():
        return await radio.write_relative_vfo_frequency(
            7_100_000,
            selected=selected,
            before_set=lambda: events.append("before"),
            after_ack=lambda: events.append("ack"),
            after_readback=lambda: events.append("readback"),
        )

    if outcome == "success":
        assert await write() == 7_100_000
        assert wire.frequencies["B" if selected else "A"] == 7_100_000
    else:
        with pytest.raises(CommandError):
            await write()
    phases = [event for event in events if event != "before"]
    assert phases == (
        ["set"]
        if outcome in {"nak", "unacknowledged"}
        else [
            "set",
            "ack",
            "read",
            *(
                ["read"]
                if _absolute_vfo_frequency_readback(radio.profile)
                and outcome == "success"
                else []
            ),
            "readback",
        ]
    )
    assert events[0] == "before"
    if "ack" in events:
        assert "before" not in events[events.index("ack") :]


async def test_normalized_public_contract_does_not_claim_unselected_mode(pair):
    radio, _, _ = pair
    assert _absolute_vfo_frequency_readback(radio.profile)
    resolve = acquisition_query_resolver_for_profile(radio.profile)
    assert resolve(FieldPath.unselected("0", "freq_mode", "mode")) is None
    for selector in (0, 1):
        await radio.send_civ(0x26, data=bytes([selector]), wait_response=True)
    assert value(radio, FieldPath.active("0", "freq_mode", "mode")) == "LSB"
    with pytest.raises(KeyError):
        value(radio, FieldPath.unselected("0", "freq_mode", "mode"))
    assert get_radio_profile("FT-991A").vfo_readback == "absolute"


async def test_select_vfo_refreshes_current_mode_before_decoding_width(monkeypatch):
    from test_web_controller import request
    from rigplane.testing.timing import await_until

    async with _station(monkeypatch, bind=False) as station:
        web, radio, fake, _, executed, poller = station
        capabilities = await request(web, "GET", "/api/v1/capabilities")
        assert capabilities.status == 200
        assert capabilities.payload["vfoReadback"] == "selected_unselected"
        fake.vfo_settings[1] = (0x02, 2, 0x29)  # AM FIL2, 6000 Hz
        for command, sub, data in (
            (0x03, None, b""),
            (0x26, None, b"\x00"),
            (0x1A, 0x03, b""),
        ):
            await radio.send_civ(command, sub, data=data, wait_response=True)
        assert web.build_public_state()["main"]["filterWidth"] == 1700
        for slot, expected in (
            ("B", (7_050_000, "AM", 2, 6000)),
            ("A", (7_138_000, "LSB", 1, 1700)),
        ):
            executed.clear()
            response = await request(
                web,
                "POST",
                "/api/v1/commands",
                {"id": f"select-{slot}", "name": "select_vfo", "params": {"vfo": slot}},
            )
            assert response.status == 200, response.payload
            assert response.payload["ok"] is True
            await asyncio.wait_for(executed.wait(), 5)
            state = web.build_public_state()
            assert state["main"]["freqHz"] == expected[0]
            for name in ("mode", "filter", "filterWidth"):
                assert state["fieldStatus"][f"main.{name}"]["observed"] is False
            await poller._send_query()
            await await_until(
                lambda: web.build_public_state()["main"]["filterWidth"] == expected[3],
                timeout=5,
            )
            current = web.build_public_state()["main"]
            assert (
                current["freqHz"],
                current["mode"],
                current["filter"],
                current["filterWidth"],
            ) == expected
            assert current["activeSlot"] == slot
            selected = current["vfoA" if slot == "A" else "vfoB"]
            assert (
                selected["freqHz"],
                selected["mode"],
                selected["filterNum"],
            ) == expected[:3]


async def test_first_frequency_reply_preserves_already_observed_current_mode(pair):
    radio, _, _ = pair
    await radio.send_civ(0x26, data=b"\x00", wait_response=True)
    path = FieldPath.active("0", "freq_mode", "mode")
    before = radio.state_store.field(path)
    await refresh(radio)
    after = radio.state_store.field(path)
    assert after.value == before.value == "LSB"
    assert after.last_observed_monotonic == before.last_observed_monotonic


def test_normalized_frequency_support_does_not_advertise_relative_mode_write():
    radio = IcomRadio("127.0.0.1", model="G7250")
    assert radio.supports_command("write_relative_vfo_frequency")
    assert not radio.supports_command("write_relative_vfo_mode")


async def test_selection_reset_during_03_does_not_schedule_retired_refresh(
    pair, monkeypatch
):
    radio, _, poller = pair
    get_freq = radio.get_freq
    refreshed = []

    async def reset_during_read(*args, **kwargs):
        result = await get_freq(*args, **kwargs)
        poller.reset_vfo_session()
        return result

    monkeypatch.setattr(radio, "get_freq", reset_during_read)
    monkeypatch.setattr(
        poller,
        "_request_post_write_readback",
        lambda *args, **kwargs: refreshed.append(args),
    )
    await poller._execute(SelectVfo("B"))
    assert refreshed == []
    with pytest.raises(KeyError):
        value(radio, BINDING)


@pytest.mark.parametrize("transport", ["http", "websocket"])
@pytest.mark.parametrize("selected_slot", ["A", "B"])
@pytest.mark.parametrize("target", ["A", "B"])
async def test_direct_frequency_completion_preserves_identity(
    pair, selected_slot, target, transport
):
    from test_web_controller import request
    from rigplane.web.handlers.control import ControlHandler

    radio, wire, _ = pair
    wire.selected = selected_slot
    server = WebServer(radio)
    poller = RadioPoller(
        radio, server.command_queue, state_store=server.command_state_store
    )
    await refresh(radio)
    await radio.send_civ(0x1C, 0x00, wait_response=True)
    untouched = dict(wire.frequencies)

    class Socket:
        def __init__(self):
            self.messages = []

        async def send_text(self, message):
            self.messages.append(json.loads(message))

    socket = Socket()
    handler = ControlHandler(socket, radio, "test", "G7250", server=server)
    for index, freq in enumerate((7_100_000, 7_101_000)):
        message = {
            "id": f"direct-{index}",
            "name": "set_vfo_freq",
            "params": {
                "freq": freq,
                "receiver": 0,
                "slot": target,
                "expected_active_slot": selected_slot,
                "provider_generation": radio.state_store.provider_generation,
            },
        }
        pending = asyncio.create_task(
            request(server, "POST", "/api/v1/commands", message)
            if transport == "http"
            else handler._handle_command(message)
        )
        try:
            await server.command_queue.wait(2)
            entry = server.command_queue.take_entry()
            assert entry is not None
            await poller._execute_queued_entry(entry)
            response = await asyncio.wait_for(pending, 3)
            if transport == "http":
                assert response.status == 200, response.payload
                result = response.payload
            else:
                result = socket.messages[-1]
                assert result["id"] == message["id"]
            assert result["ok"] is True, result
            assert wire.frequencies == {**untouched, target: freq}
            state = server.build_public_state()
            assert state["main"]["activeSlot"] == selected_slot
            assert state["fieldStatus"]["main.activeSlot"]["freshness"] == "fresh"
            assert state["main"]["vfoA" if target == "A" else "vfoB"]["freqHz"] == freq
            assert state["main"]["freqHz"] == wire.frequencies[selected_slot]
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("pair", [("G7250", False)], indirect=True)
@pytest.mark.parametrize("slot", ["A", "B"])
async def test_headless_retention_resolves_and_forgets_slot(pair, slot):
    radio, wire, poller = pair
    assert poller is None
    wire.selected = slot
    await refresh(radio)
    assert await radio.get_vfo_slot() == slot
    await radio.set_vfo_slot(slot)
    wire.frequencies = {"A": 7_278_000, "B": 7_278_000}
    await refresh(radio)
    assert await radio.get_vfo_slot() == slot
    await radio.set_freq(7_279_000)
    assert wire.frequencies[slot] == 7_279_000
    radio.state_store.begin_provider_generation()
    wire.frequencies = {"A": 7_278_000, "B": 7_278_000}
    await refresh(radio)
    assert value(radio, ACTIVE) == 7_278_000
    with pytest.raises(CommandError, match="selection is unknown"):
        await radio.get_vfo_slot()
    await radio.set_vfo_slot(slot)
    await radio.set_freq(7_280_000)
    assert wire.frequencies[slot] == 7_280_000
