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

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from rigplane.backends.factory import create_radio
from rigplane.cli import _build_backend_config, _build_parser
from rigplane.commands import (
    CONTROLLER_ADDR,
    _level_bcd_decode,
    _level_bcd_encode,
    build_civ_frame,
    parse_civ_frame,
)
from rigplane.core import serial_open
from rigplane.core.exceptions import CommandError, StaleBeforeWireError
from rigplane.core.radio_state import RadioState
from rigplane.core.state_store import FreshnessClock, FreshnessState, StateStore
from rigplane.profiles import get_radio_profile
from rigplane.runtime._civ_rx import CivRuntime
from rigplane.runtime._state_queries import acquisition_query_resolver_for_profile
from rigplane.runtime.callable_support import (
    _absolute_vfo_frequency_readback,
    supports_callable,
)
from rigplane.core.types import bcd_encode
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.web.radio_poller import RadioPoller, SelectVfo
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.serial import CivSerialFake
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

    def __init__(self) -> None:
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
        return super()._answer(parsed, connection, frame)


@contextlib.asynccontextmanager
async def _station(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[
    tuple[WebServer, Any, _G7250OperatorFake, list[Any], asyncio.Event, RadioPoller]
]:
    """The band-4m harness over a G7250: real server socket, real radio on
    the register fake, real poller consumer. Yields the poller as well so
    tests can dispatch the production post-write readback drain."""
    fake = _G7250OperatorFake()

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
    await radio.get_mode()
    await poller._execute(SelectVfo("A"))
    web._server = await asyncio.start_server(web._accept_client, "127.0.0.1", 0)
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
        and (command != 0x25 or len(frame.data) == 6)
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
async def test_set_freq_writes_25_00_to_a0_and_serves_readback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Frequency is written as ``25 00`` + BCD, never bare ``05``.

    Previous profile (``set_freq = [0x05]``): the write goes out as
    ``05 <bcd>`` — which the live G7250 over LAN echoes without applying
    (LIVE G7250 LAN 2026-11-13), and which the reference (Table 1-1)
    does not class as the serial write either — so the ``25 00`` frame
    assertion and the no-``05`` assertion below both fail there, while
    the served readback alone would stay green.
    """
    async with _station(monkeypatch) as (web, _radio, fake, entries, executed, poller):
        host, port = _addr(web)
        status, result = await _request(
            web, "http", "set_freq", {"freq": 7_280_000, "receiver": 0}
        )
        assert status == 200, result
        assert result["ok"] is True
        await asyncio.wait_for(executed.wait(), 5)
        assert len(entries) == 1

        # FE FE A0 E0 25 00 00 00 28 07 00 FD on the wire. 0x25 carries no
        # sub-command byte, so the frame parses with sub None and the 00
        # selector rides in the payload ahead of the 5 BCD bytes.
        written = _single_set(fake, 0x25, None)
        assert written.to_addr == _CIV_ADDR
        assert written.sub is None
        assert bytes(written.data) == b"\x00" + bcd_encode(7_280_000)
        assert bcd_encode(7_280_000) == bytes.fromhex("00 00 28 07 00")
        assert not any(frame.command == 0x05 for frame in fake.commands)

        await poller._send_query()
        state = await _wait_served(host, port, ("main", "freqHz"), 7_280_000)
        assert state["main"]["freqHz"] == 7_280_000


_ACTIVE = FieldPath.active("0", "freq_mode", "freq_hz")
_MODE = FieldPath.active("0", "freq_mode", "mode")
_BINDING = FieldPath.active_slot("0")
_OTHER = FieldPath.unselected("0", "freq_mode", "freq_hz")
_A, _B = (FieldPath.vfo_slot("0", slot, "freq_mode", "freq_hz") for slot in ("A", "B"))


def _sample(store, path, value, at=100.0):
    return Observation(
        path=path,
        value=value,
        source=SourceMetadata(source="poll_response", provider="icom_civ"),
        timestamp_monotonic=at,
        provider_generation=store.provider_generation,
        max_age=2.0,
    )


def _tuple(store, operating=7_100_000, a=7_100_000, b=14_200_000, at=100.0):
    store.apply_relative_vfo_observations(
        tuple(
            _sample(store, path, value, at)
            for path, value in ((_ACTIVE, operating), (_A, a), (_B, b))
        ),
        generation=store.provider_generation,
    )


@pytest.fixture
def normalized_store():
    store = StateStore(freshness_clock=FreshnessClock(start=100.0))
    store.configure_relative_vfo_retention(
        generation=store.provider_generation,
        max_age=2.0,
        coherence_window=0.5,
        absolute_frequencies=True,
    )
    return store


@pytest.mark.parametrize("known", [None, "A", "B"])
def test_equal_frequency_identity_is_bounded(normalized_store, known):
    store = normalized_store
    store.apply(_sample(store, _MODE, "LSB"))
    if known:
        store.apply(_sample(store, _BINDING, known))
    for at in (100.0, 101.0):
        _tuple(store, b=7_100_000, at=at)
        if known:
            assert store.field(_BINDING).value == known
            assert store.field(_BINDING).last_observed_monotonic == 100.0
        else:
            with pytest.raises(KeyError):
                store.field(_BINDING)
    _tuple(store, b=7_100_000, at=102.1)
    with pytest.raises(KeyError):
        store.field(_BINDING)
    assert store.field(_ACTIVE).value == 7_100_000
    assert store.field(_MODE).value == "LSB"


@pytest.mark.parametrize("selected", ["A", "B"])
def test_unique_match_and_partial_retune(normalized_store, selected):
    store = normalized_store
    frequency = 7_100_000 if selected == "A" else 14_200_000
    _tuple(store, operating=frequency)
    assert store.field(_BINDING).value == selected
    assert store.field(_OTHER).value == (14_200_000 if selected == "A" else 7_100_000)
    slot = _A if selected == "A" else _B
    store.apply(_sample(store, slot, frequency + 1000, at=100.1))
    with pytest.raises(KeyError):
        store.field(_BINDING)
    assert store.retained_vfo_slot == selected
    assert store.field(_ACTIVE).value == frequency
    store.apply(_sample(store, _ACTIVE, frequency + 1000, at=100.2))
    store.apply(
        _sample(
            store,
            _B if selected == "A" else _A,
            14_200_000 if selected == "A" else 7_100_000,
            at=100.3,
        )
    )
    assert store.field(_BINDING).value == selected


@pytest.mark.parametrize("reset", ["contradiction", "expiry", "reconnect", "selection"])
def test_identity_reset_keeps_shared_mode(normalized_store, reset):
    store = normalized_store
    store.apply(_sample(store, _MODE, "LSB"))
    _tuple(store)
    if reset == "contradiction":
        _tuple(store, operating=10_000_000, at=100.1)
    elif reset == "expiry":
        store.mark_stale_due(now=102.1)
        assert store.field(_BINDING).freshness is FreshnessState.STALE
    elif reset == "reconnect":
        old = _sample(store, _BINDING, "B")
        store.begin_provider_generation()
        store.apply(old)
        store.apply(_sample(store, _MODE, "LSB", at=100.1))
    else:
        store.reset_relative_vfo_retention(generation=store.provider_generation)
    _tuple(store, b=7_100_000, at=102.2 if reset == "expiry" else 100.2)
    with pytest.raises(KeyError):
        store.field(_BINDING)
    assert store.field(_ACTIVE).value == 7_100_000
    assert store.field(_MODE).value == "LSB"
    with pytest.raises(KeyError):
        store.field(FieldPath.vfo_slot("0", "A", "freq_mode", "mode"))


def test_retention_attachment_is_idempotent(normalized_store):
    store = normalized_store
    _tuple(store)
    before = store.snapshot()
    store.configure_relative_vfo_retention(
        generation=store.provider_generation,
        max_age=2.0,
        coherence_window=0.5,
        absolute_frequencies=True,
    )
    assert store.snapshot().state_revision == before.state_revision
    assert store.field(_BINDING).value == "A"


@pytest.mark.parametrize("model", ["G7250", "IC-705", "IC-7300", "IC-7610", "FT-991A"])
def test_frequency_policy_and_queries_are_profile_data(model):
    profile = get_radio_profile(model)
    assert _absolute_vfo_frequency_readback(profile) is (model == "G7250")
    if model == "G7250":
        profile = replace(profile, model="unrelated name")
        assert _absolute_vfo_frequency_readback(profile)
    if model not in {"G7250", "IC-705", "IC-7300"}:
        return
    resolve = acquisition_query_resolver_for_profile(profile)
    current = resolve(_ACTIVE)
    assert current is not None
    assert current.command == (0x03 if model == "G7250" else 0x25)
    mode = resolve(_MODE)
    assert mode is not None and (mode.command, mode.data) == (0x26, b"\x00")
    for path, selector in ((_A, 0), (_B, 1)):
        query = resolve(path)
        if model == "G7250":
            assert query is not None
            assert (query.command, query.data) == (0x25, bytes([selector]))
        else:
            assert query is None
    if model == "G7250":
        assert resolve(_OTHER) is None
        assert resolve(FieldPath.unselected("0", "freq_mode", "mode")) is None
        assert supports_callable(profile, "write_relative_vfo_frequency")
        assert not supports_callable(profile, "write_relative_vfo_mode")


def test_runtime_constructor_needs_no_profile():
    host = SimpleNamespace()
    runtime = CivRuntime(host)
    assert runtime._host is host


def test_decoder_separates_absolute_frequencies_from_shared_mode(normalized_store):
    host = SimpleNamespace(
        _profile=get_radio_profile("G7250"),
        _state_store=normalized_store,
        _radio_state=RadioState(),
        _radio_addr=_CIV_ADDR,
    )
    runtime = CivRuntime(host)
    for command, data, expected in (
        (0x03, bcd_encode(7_100_000), _ACTIVE),
        (0x25, b"\x00" + bcd_encode(7_100_000), _A),
        (0x25, b"\x01" + bcd_encode(14_200_000), _B),
        (0x26, b"\x00\x00\x00\x01", _MODE),
    ):
        frame = parse_civ_frame(
            build_civ_frame(CONTROLLER_ADDR, _CIV_ADDR, command, data=data)
        )
        assert runtime._observations_from_frame(frame)[0].path == expected
    frame = parse_civ_frame(
        build_civ_frame(CONTROLLER_ADDR, _CIV_ADDR, 0x26, data=b"\x01\x00")
    )
    assert runtime._observations_from_frame(frame) == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selected,target", [("A", "A"), ("A", "B"), ("B", "A"), ("B", "B")]
)
async def test_direct_writes_keep_slot_identity_and_shared_mode(
    monkeypatch, selected, target
):
    async with _station(monkeypatch) as (web, radio, fake, _, _, poller):
        assert fake.profile is not None
        await radio.send_civ(0x25, data=b"\x01" + bcd_encode(14_200_000))
        await poller._execute(SelectVfo(selected))
        assert radio.state_store.field(_MODE).value == "LSB"
        sent_before = len(fake.commands)
        observed = await radio.write_relative_vfo_frequency(
            7_250_000, selected=target == selected
        )
        assert observed == 7_250_000
        assert await radio.get_vfo_slot() == selected
        assert radio.state_store.field(_A if target == "A" else _B).value == observed
        assert radio.state_store.field(_MODE).value == "LSB"
        commands = fake.commands[sent_before:]
        writes = [f for f in commands if f.command == 0x25 and len(f.data) == 6]
        assert len(writes) == 1
        assert writes[0].data == bytes([target == "B"]) + bcd_encode(observed)
        assert not any(f.command in (0x05, 0x07) for f in commands)
        state = await _http_state(*_addr(web))
        assert state["main"]["activeSlot"] == selected
        assert state["main"]["mode"] == "LSB"
        poller.reset_vfo_session()
        assert radio.state_store.field(_MODE).value == "LSB"
        with pytest.raises(CommandError, match="selection is unknown"):
            await radio.get_vfo_slot()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [CommandError("selection failed"), asyncio.CancelledError()]
)
async def test_failed_selection_withdraws_identity_without_losing_mode(
    monkeypatch, failure
):
    async with _station(monkeypatch) as (_, radio, _, _, _, poller):

        async def fail(*args, **kwargs):
            raise failure

        monkeypatch.setattr(radio, "_send_civ_expect", fail)
        with pytest.raises(type(failure)):
            await poller._execute(SelectVfo("B"))
        with pytest.raises(KeyError):
            radio.state_store.field(_BINDING)
        assert radio.state_store.field(_MODE).value == "LSB"


@pytest.mark.asyncio
@pytest.mark.parametrize("fence", ["selection", "provider"])
async def test_frequency_set_checks_fences_at_wire_dispatch(monkeypatch, fence):
    async with _station(monkeypatch) as (_, radio, fake, _, _, _):
        send = radio.send_civ

        async def move_before_set(command, sub=None, *, data=b"", **kwargs):
            if command == 0x25 and len(data) == 6:
                if fence == "provider":
                    radio.state_store.begin_provider_generation()
                else:
                    with radio._vfo_selection_change():
                        pass
            return await send(command, sub, data=data, **kwargs)

        monkeypatch.setattr(radio, "send_civ", move_before_set)
        sent_before = len(fake.commands)
        with pytest.raises(StaleBeforeWireError):
            await radio.set_freq(7_250_000)
        commands = fake.commands[sent_before:]
        assert not any(f.command == 0x25 and len(f.data) == 6 for f in commands)
        assert not any(f.command == 0x05 for f in commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("contradiction", [False, True])
async def test_unknown_frequency_target_refuses_without_writing(
    monkeypatch, contradiction
):
    async with _station(monkeypatch) as (_, radio, fake, _, _, poller):
        poller.reset_vfo_session()
        if contradiction:
            fake._frequency_hz = 10_000_000
        sent_before = len(fake.commands)
        with pytest.raises(CommandError, match="selection is unknown"):
            await radio.set_freq(7_250_000)
        commands = fake.commands[sent_before:]
        assert not any(f.command == 0x25 and len(f.data) == 6 for f in commands)
        assert not any(f.command == 0x05 for f in commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["rx", "tx", "unknown", "read_only"])
async def test_g7250_web_startup_selects_vfo_a_only_for_fresh_rx(
    monkeypatch: pytest.MonkeyPatch, condition: str
) -> None:
    """Exercise the application startup policy against G7250 CI-V frames."""

    class StartupFake(_G7250OperatorFake):
        def _answer(self, parsed: Any, connection: Any, frame: bytes) -> bytes | None:
            if (
                condition == "unknown"
                and parsed.command == 0x1C
                and parsed.sub == 0x00
                and not parsed.data
            ):
                return self._nak()
            return super()._answer(parsed, connection, frame)

    fake = StartupFake()
    fake._ptt = condition == "tx"
    fake._selected_vfo = 1

    async def opener(*, url: str, baudrate: int, **kw: Any) -> Any:
        return await fake.opener(url=url, baudrate=baudrate, **kw)

    monkeypatch.setattr(serial_open, "_open_with_idle_lines", opener)
    args = _build_parser().parse_args(
        ["--model", "G7250", "--serial-port", _DEVICE, "status"]
    )
    radio = create_radio(await _build_backend_config(args))
    radio._civ_get_timeout = _ANSWER_WINDOW_S
    radio._civ_min_interval = 0.0
    radio._enumerate_serial_ports_fn = lambda: []

    def selections() -> list[bytes]:
        return [
            bytes(command.data)
            for command in fake.commands
            if command.command == 0x07 and command.data in (b"\x00", b"\x01")
        ]

    expected = [b"\x00"] if condition == "rx" else []
    try:
        await asyncio.wait_for(radio.connect(), 30)
        server = WebServer(
            radio,
            WebConfig(
                host="127.0.0.1",
                port=0,
                discovery=False,
                read_only=condition == "read_only",
                await_initial_state=True,
            ),
        )
        try:
            await server.start()
            assert selections() == expected
            poller = server._radio_poller
            assert poller is not None
            await poller.select_vfo_a_on_connect(read_only=condition == "read_only")
            assert selections() == expected
        finally:
            await server.stop()
    finally:
        await radio.disconnect()
