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
import importlib.util
import json
import sys
from pathlib import Path
from collections.abc import AsyncIterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from _g7250_absolute_profile import absolute_g7250 as _absolute_g7250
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
from rigplane.core.command_service import FrequencyRefusedError
from rigplane.core.exceptions import CommandError
from rigplane.core.radio_state import RadioState
from rigplane.core.radio_transport import RadioTransport
from rigplane.core.state_store import StateStore
from rigplane.profiles import RadioProfile, get_radio_profile
from rigplane.runtime._civ_rx import CivRuntime
from rigplane.runtime._state_queries import acquisition_query_resolver_for_profile
from rigplane.runtime.callable_support import _absolute_vfo_frequency_readback
from rigplane.core.types import bcd_decode, bcd_encode
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web.radio_poller import RadioPoller
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.serial import CivSerialFake
from test_web_server import (
    _addr,
    _http_get,
    _ws_connect,
    _ws_recv_frame,
    _ws_send_text,
)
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
        # Absolute A/B frequencies the bare `25 00` / `25 01` GETs answer; None
        # leaves them to the shared fake (every test but the A/B read path).
        self._slot_hz: tuple[int, int] | None = None
        # The slot `07 00` / `07 01` selected (0 = A, 1 = B). With `_slot_hz`
        # set, `03` answers that slot and `25 0x` + BCD writes slot x only.
        self._selected = 0
        self._selectors_follow_selection = False
        # Called after a `25 0x` + BCD write is applied (another client's
        # select landing between a write and its `03` readback).
        self._after_slot_write: Any = None
        self._after_select: Any = None
        self._after_frequency_read: Any = None

    def _selector_slot(self, selector: int) -> int:
        return (
            selector ^ self._selected if self._selectors_follow_selection else selector
        )

    def _apply_slot_write(self, slot: int, hz: int) -> None:
        assert self._slot_hz is not None
        slots = list(self._slot_hz)
        slots[slot] = hz
        self._slot_hz = (slots[0], slots[1])
        self.frequency_hz = slots[self._selected]
        if self._after_slot_write is not None:
            self._after_slot_write()

    def _answer(self, parsed: Any, connection: Any, frame: bytes) -> bytes | None:
        if parsed.receiver is None:
            if (
                parsed.command == 0x07
                and parsed.sub is None
                and len(parsed.data) == 1
                and parsed.data[0] in (0, 1)
            ):
                self._selected = parsed.data[0]
                if self._slot_hz is not None:
                    self.frequency_hz = self._slot_hz[self._selected]
                if self._after_select is not None:
                    self._after_select()
                return self._ack()
            if (
                parsed.command == 0x03
                and not parsed.data
                and self._after_frequency_read is not None
            ):
                self._after_frequency_read()
            if (
                parsed.command == 0x25
                and parsed.sub is None
                and len(parsed.data) == 6
                and parsed.data[0] in (0, 1)
                and self._slot_hz is not None
            ):
                self._apply_slot_write(
                    self._selector_slot(parsed.data[0]), bcd_decode(parsed.data[1:])
                )
                return self._ack()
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
            if (
                parsed.command == 0x25
                and parsed.sub is None
                and len(parsed.data) == 1
                and parsed.data[0] in (0, 1)
                and self._slot_hz is not None
            ):
                return build_civ_frame(
                    CONTROLLER_ADDR,
                    self._civ_addr,
                    0x25,
                    data=bytes(parsed.data)
                    + bcd_encode(self._slot_hz[self._selector_slot(parsed.data[0])]),
                )
            # Frequency SET the profile now uses: `25 00` + 5 BCD bytes
            # stores the frequency (the radio applies it and answers FB,
            # like the real radio on serial — reference Table 1-1 — and
            # over LAN, where bare `05` is only echoed, never applied).
            # 0x25 carries no sub-command byte, so the 00 selector rides in
            # the payload: the SET has 6 payload bytes, the bare `25 00`
            # GET has 1 and falls through to the shared fake, which answers
            # it from frequency_hz — as does `03`. `05` is deliberately
            # unhandled here: whatever the shared fake does with it stands.
            if (
                parsed.command == 0x25
                and parsed.sub is None
                and len(parsed.data) == 6
                and parsed.data[:1] == b"\x00"
            ):
                self.frequency_hz = bcd_decode(parsed.data[1:])
                return self._ack()
        return super()._answer(parsed, connection, frame)


@contextlib.asynccontextmanager
async def _station(
    monkeypatch: pytest.MonkeyPatch,
    *,
    lan: bool = False,
    manual_consumer: bool = True,
    profile: RadioProfile | None = None,
    fake: _G7250OperatorFake | None = None,
) -> AsyncIterator[
    tuple[WebServer, Any, _G7250OperatorFake, list[Any], asyncio.Event, RadioPoller]
]:
    """The band-4m harness over a G7250: real server socket, real radio on
    the register fake, real poller consumer. Yields the poller as well so
    tests can dispatch the production post-write readback drain.

    The wire fake is transport-shaped only in that it speaks serial CI-V;
    ``lan=True`` declares the radio's backend LAN for the cases whose
    semantics are LAN-only. ``profile`` stands in for the shipped G7250
    profile (MOR-4565: the absolute A/B link of MOR-5291, which no shipped
    transport declares any more — see ``_absolute_g7250``).
    """
    if fake is None:
        fake = _G7250OperatorFake()
    if lan:
        from rigplane.backends.ic705.serial import XieguSerialRadio

        monkeypatch.setattr(
            XieguSerialRadio, "backend_id", property(lambda self: "rigplane")
        )

    async def opener(*, url: str, baudrate: int, **kw: Any) -> Any:
        return await fake.opener(url=url, baudrate=baudrate, **kw)

    monkeypatch.setattr(serial_open, "_open_with_idle_lines", opener)
    args = _build_parser().parse_args(
        ["--model", "G7250", "--serial-port", _DEVICE, "status"]
    )
    config = await _build_backend_config(args)
    if profile is not None:
        config = replace(config, profile=profile)
    radio = create_radio(config)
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

    consumer = asyncio.create_task(consume()) if manual_consumer else None
    try:
        yield web, radio, fake, entries, executed, poller
    finally:
        web._server.close()
        await web._server.wait_closed()
        web._server = None
        poller_task = poller._task
        poller.stop()
        tasks = tuple(
            task for task in (consumer, *web._client_tasks) if task is not None
        )
        for task in tasks:
            if not task.done():
                task.cancel()
        if poller_task is not None:
            tasks += (poller_task,)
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
        if frame.command == command and frame.sub == sub and frame.data
    ]
    assert len(writes) == 1, (
        f"expected exactly one SET for {command:#04x}/{sub}, "
        f"got {len(writes)}: {[(f.command, f.sub, bytes(f.data)) for f in fake.commands]}"
    )
    return writes[0]


async def _run(
    web: WebServer,
    entries: list[Any],
    executed: asyncio.Event,
    name: str,
    params: dict[str, Any],
) -> None:
    """Submit one command over HTTP and wait until the consumer executed it."""
    count = len(entries)
    executed.clear()
    status, result = await _request(web, "http", name, params)
    assert status == 200, result
    assert result["ok"] is True, result
    async with asyncio.timeout(5.0):
        while len(entries) == count:
            await executed.wait()
            executed.clear()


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
@pytest.mark.parametrize("slot", ["A", "B"])
async def test_set_freq_writes_25_00_to_a0_and_serves_readback(
    monkeypatch: pytest.MonkeyPatch, slot: str
) -> None:
    """Frequency is written as ``25 00`` + BCD, never bare ``05``.

    Previous profile (``set_freq = [0x05]``): the write goes out as
    ``05 <bcd>`` — which the live G7250 over LAN echoes without applying
    (LIVE G7250 LAN 2026-11-13), and which the reference (Table 1-1)
    does not class as the serial write either — so the ``25 00`` frame
    assertion and the no-``05`` assertion below both fail there, while
    the served readback alone would stay green.

    This fake follows the session's selection with selector 00.
    """
    fake = _G7250OperatorFake()
    fake._slot_hz = (7_138_000, 14_200_000)
    fake._selectors_follow_selection = True
    async with _station(monkeypatch, lan=True, fake=fake) as (
        web,
        _radio,
        fake,
        entries,
        executed,
        poller,
    ):
        host, port = _addr(web)
        await _run(web, entries, executed, "set_vfo", {"vfo": slot})
        await _run(
            web, entries, executed, "set_freq", {"freq": 7_280_000, "receiver": 0}
        )
        assert len(entries) == 2

        # FE FE A0 E0 25 00 00 00 28 07 00 FD on the wire. 0x25 carries no
        # sub-command byte, so the frame parses with sub None and the 00
        # selector rides in the payload ahead of the 5 BCD bytes.
        (written,) = [
            frame
            for frame in fake.commands
            if frame.command == 0x25 and len(frame.data) == 6
        ]
        assert written.to_addr == _CIV_ADDR
        assert written.sub is None
        assert bytes(written.data) == b"\x00" + bcd_encode(7_280_000)
        assert bcd_encode(7_280_000) == bytes.fromhex("00 00 28 07 00")
        assert not any(frame.command == 0x05 for frame in fake.commands)

        await poller._send_query()
        state = await _wait_served(host, port, ("main", "freqHz"), 7_280_000)
        assert state["main"]["freqHz"] == 7_280_000


# MOR-5291 read path, on the link that declares it absolute: 03 is the selected
# frequency, 25 00/01 are the absolute A/B frequencies. Nothing here names a
# selected slot. MOR-4565: that is no longer a shipped link (see
# ``_absolute_g7250``); on the shipped LAN link see
# ``tests/test_mor4565_g7250_lan_no_vfo_letters.py``.
_ACTIVE = FieldPath.active("0", "freq_mode", "freq_hz")
_A, _B = (FieldPath.vfo_slot("0", slot, "freq_mode", "freq_hz") for slot in ("A", "B"))


def _decoder_host(profile: RadioProfile) -> SimpleNamespace:
    """A ``CivRuntime`` host on the LAN link of *profile*."""
    return SimpleNamespace(
        _profile=profile,
        _state_store=StateStore(),
        _radio_state=RadioState(),
        _radio_addr=_CIV_ADDR,
        backend_id="rigplane",
    )


def test_decoder_keeps_absolute_slot_frequencies_apart_from_the_selected_one():
    runtime = CivRuntime(_decoder_host(_absolute_g7250()))
    for command, data, path, value in (
        (0x03, bcd_encode(7_100_000), _ACTIVE, 7_100_000),
        (0x25, b"\x00" + bcd_encode(7_100_000), _A, 7_100_000),
        (0x25, b"\x01" + bcd_encode(14_200_000), _B, 14_200_000),
    ):
        frame = parse_civ_frame(
            build_civ_frame(CONTROLLER_ADDR, _CIV_ADDR, command, data=data)
        )
        (observed,) = runtime._observations_from_frame(frame)
        assert (observed.path, observed.value) == (path, value)


@pytest.mark.parametrize("model", ["G7250", "IC-705", "IC-7300", "IC-7610", "FT-991A"])
def test_absolute_slot_queries_are_profile_data(model):
    profile = get_radio_profile(model)
    # MOR-4565: no shipped link is absolute — the G7250's LAN link included.
    assert not _absolute_vfo_frequency_readback(profile), model
    for transport in RadioTransport:
        assert not _absolute_vfo_frequency_readback(profile, transport), (
            model,
            transport,
        )
    if model not in {"IC-705", "IC-7300"}:
        return
    resolve = acquisition_query_resolver_for_profile(profile)
    current = resolve(_ACTIVE)
    assert current is not None
    assert current.command == 0x25
    for path in (_A, _B):
        assert resolve(path) is None


def test_absolute_slot_queries_come_from_the_profile_not_the_model_name():
    profile = replace(_absolute_g7250(), model="unrelated name")
    assert _absolute_vfo_frequency_readback(profile)
    resolve = acquisition_query_resolver_for_profile(profile)
    current = resolve(_ACTIVE)
    assert current is not None
    assert current.command == 0x03
    for path, selector in ((_A, 0), (_B, 1)):
        query = resolve(path)
        assert query is not None
        assert (query.command, query.data) == (0x25, bytes([selector]))


_REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_golden_generator() -> Any:
    path = _REPO_ROOT / "scripts" / "gen_state_wire_goldens.py"
    spec = importlib.util.spec_from_file_location("gen_state_wire_goldens", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "case",
    [
        "Distinct",
        "Equal",
        "OnlyA",
        "OnlyB",
        "ConfirmedA",
        "ConfirmedB",
        "ConfirmedEqualB",
        "ConfirmedMismatch",
        "ConfirmedNoSlots",
        "ConfirmedOnlyA",
    ],
)
def test_replayed_03_and_25_replies_publish_the_golden_slot_leaves(case: str) -> None:
    """The producer side of the frontend rows test.

    ``semantic-scope-projection.component.test.ts`` renders the committed
    ``connectedLanAbsolute{Distinct,Equal}`` documents. This replays the same
    03 and 25 00/01 replies through the radio's real CI-V receive handler and
    the real public-state builder, and requires the leaves the frontend
    renders to be exactly what that path publishes: 03 stays the selected
    frequency, A and B are separate leaves, and no slot is named.
    """
    generator = _load_golden_generator()
    confirmed: str | None = None
    if case in generator._G7250_CONFIRMED_CASES:
        (slot_a, slot_b), confirmed = generator._G7250_CONFIRMED_CASES[case]
    else:
        slot_a, slot_b = generator._G7250_SLOT_CASES[case]
    # MOR-4565: the absolute A/B shape is produced on the synthetic profile.
    replayed = generator._build_connected_g7250_scenario(
        (slot_a, slot_b), confirmed, profile=generator._absolute_g7250_profile()
    )
    committed = json.loads(generator.GOLDEN_PATH.read_text(encoding="utf-8"))["G7250"]
    for ours, theirs in (
        (replayed["connected"], committed[f"connectedLanAbsolute{case}"]),
        (replayed["polled"], committed[f"connectedLanAbsolute{case}Polled"]),
    ):
        main = ours["data"]["main"]
        # Whole-document equality is the generator's own pin (it freezes clocks
        # this replay does not); the leaves the frontend renders must agree.
        for leaf in ("freqHz", "mode", "filter", "filterWidth", "activeSlot"):
            assert main[leaf] == theirs["data"]["main"][leaf], leaf
        for slot in ("vfoA", "vfoB"):
            assert main[slot]["freqHz"] == theirs["data"]["main"][slot]["freqHz"]
        assert main["freqHz"] == generator._CONNECTED_G7250_FREQ_HZ
        assert (main["vfoA"]["freqHz"], main["vfoB"]["freqHz"]) == (slot_a, slot_b)
        status = ours["data"]["fieldStatus"]
        for slot, hz in (("vfoA", slot_a), ("vfoB", slot_b)):
            observed = status.get(f"main.{slot}.freqHz", {}).get("observed", False)
            assert observed is (hz is not None), slot
        # MOR-5388: only an acknowledged select publishes the slot letter.
        assert main["activeSlot"] == confirmed
        observed_slot = status.get("main.activeSlot", {}).get("observed", False)
        assert observed_slot is (confirmed is not None)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["distinct", "equal"])
async def test_absolute_slot_frequencies_are_served_beside_the_selected_one(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Production polling, the real server socket and ``/api/v1/state``.

    Only the radio is faked. 03 answers the selected frequency; the bare
    ``25 00`` / ``25 01`` GETs answer A and B. "Distinct" puts B on the 03
    frequency, the match that must not be read as "B is selected"; "equal"
    puts both slots on it.
    """
    async with _station(monkeypatch, lan=True, profile=_absolute_g7250()) as (
        web,
        _radio,
        fake,
        _entries,
        _executed,
        poller,
    ):
        host, port = _addr(web)
        selected = fake.frequency_hz
        a, b = (7_100_000, selected) if case == "distinct" else (selected, selected)
        fake._slot_hz = (a, b)
        # The profile's cadence enqueues the due polls (03, 25 00, 25 01); one
        # production dispatch pass sends them.
        web._state_freshness_service.tick(now=asyncio.get_running_loop().time())
        await poller._send_query()
        state = await _wait_served(host, port, ("main", "vfoB", "freqHz"), b)
        main = state["main"]
        assert main["freqHz"] == selected
        assert main["vfoA"]["freqHz"] == a
        assert main["vfoB"]["freqHz"] == b
        assert main["activeSlot"] is None
        assert state["main"].get("unselectedVfo", {}).get("freqHz") is None
        assert not any(
            frame.command == 0x25 and len(frame.data) == 6 for frame in fake.commands
        )


# MOR-5291 write path: 25 00 / 25 01 + BCD write VFO A / B on this radio, not
# the selected / unselected VFO. A frequency write must land on the slot that
# is selected, or the operator tunes the other VFO while 03 does not move.
# MOR-4565: every test below runs on ``_absolute_g7250()``. No shipped link of
# the G7250 is absolute any more (LAN is ``none``), so this is the profile
# that keeps the absolute write path covered.
_SLOT_A_HZ, _SLOT_B_HZ = 7_100_000, 14_200_000


def _frequency_writes(fake: CivSerialFake) -> list[bytes]:
    return [
        bytes(frame.data)
        for frame in fake.commands
        if frame.command == 0x25 and len(frame.data) == 6
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_delayed_tuning_burst_completes_through_the_local_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _station(
        monkeypatch, lan=True, manual_consumer=False, profile=_absolute_g7250()
    ) as (
        web,
        _radio,
        fake,
        _entries,
        _executed,
        poller,
    ):
        host, port = _addr(web)
        fake._slot_hz = (_SLOT_A_HZ, _SLOT_B_HZ)
        fake.frequency_hz = _SLOT_A_HZ
        targets = (7_120_000, 7_121_000, 7_122_000)
        ignored = 7_123_000
        applications: list[asyncio.TimerHandle] = []
        first_readback: int | None = None
        apply = fake._apply_slot_write
        loop = asyncio.get_running_loop()

        def delay_slot_write(slot: int, hz: int) -> None:
            if hz != ignored:
                applications.append(loop.call_later(0.125, apply, slot, hz))

        def record_post_write_readback() -> None:
            nonlocal first_readback
            if applications and first_readback is None:
                first_readback = fake.frequency_hz

        monkeypatch.setattr(fake, "_apply_slot_write", delay_slot_write)
        fake._after_frequency_read = record_post_write_readback
        try:
            async with (
                VirtualClock.on_running_loop() as clock,
                asyncio.TaskGroup() as tasks,
            ):
                commands = []
                for count, hz in enumerate((*targets, ignored), start=1):
                    commands.append(
                        tasks.create_task(
                            _request(
                                web, "http", "set_freq", {"freq": hz, "receiver": 0}
                            )
                        )
                    )
                    await await_until(
                        lambda count=count: web.command_queue.pending_count == count,
                        description=f"tuning command {count} queued",
                    )

                poller.start()
                await clock.elapse(2)
                await await_until(
                    lambda: all(command.done() for command in commands),
                    description="all tuning responses",
                )
        finally:
            for application in applications:
                application.cancel()

        assert first_readback == _SLOT_A_HZ
        for command in commands[:-1]:
            status, result = command.result()
            assert status == 200 and result["ok"] is True, result
        status, result = commands[-1].result()
        assert status == 500 and result["ok"] is False, result
        assert result["error"] == "command_failed"
        assert result["message"] == (
            f"VFO A took {ignored} Hz but the selected VFO reads {targets[-1]} Hz: "
            "the VFO selection changed on the radio"
        )
        assert _frequency_writes(fake) == [
            b"\x00" + bcd_encode(hz) for hz in (*targets, ignored)
        ]
        assert fake._slot_hz == (targets[-1], _SLOT_B_HZ)
        state = await _http_state(host, port)
        assert state["main"]["freqHz"] == targets[-1]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_ignored_write_notifies_its_session_with_frequency_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ignored write on the shipped link toasts its session, no write-back.

    MOR-7214: on the shipped G7250 LAN link both registers are read for
    every write, so the pre-write values are known. The radio acknowledges
    the write but keeps the previous value while the selection stands
    still, so the failure carries the MOR-6250 refusal details, the
    issuing session gets the frequencyRefused notice, and nothing is
    written back.
    """
    async with _station(monkeypatch, lan=True, manual_consumer=False) as (
        web,
        _radio,
        fake,
        _entries,
        _executed,
        poller,
    ):
        host, port = _addr(web)
        fake._slot_hz = (_SLOT_A_HZ, _SLOT_B_HZ)
        fake.frequency_hz = _SLOT_A_HZ
        ignored = 7_123_000
        apply = fake._apply_slot_write
        monkeypatch.setattr(
            fake,
            "_apply_slot_write",
            lambda slot, hz: None if hz == ignored else apply(slot, hz),
        )
        poller.start()
        reader, writer, _accept = await _ws_connect(host, port, "/api/v1/ws")
        try:
            await _ws_send_text(
                writer,
                json.dumps(
                    {
                        "type": "cmd",
                        "id": "tune-ignored",
                        "name": "set_freq",
                        "params": {"freq": ignored, "receiver": 0},
                    }
                ),
            )
            refused: dict[str, Any] | None = None
            async with asyncio.timeout(10):
                while refused is None:
                    _opcode, raw = await _ws_recv_frame(reader)
                    note = json.loads(raw)
                    if (
                        note.get("type") == "notification"
                        and note.get("code") == "frequencyRefused"
                    ):
                        refused = note
        finally:
            writer.close()
            await writer.wait_closed()
        assert refused["level"] == "error"
        assert refused["params"] == {"requested": "7.123000", "kept": "7.100000"}
        assert _frequency_writes(fake) == [b"\x00" + bcd_encode(ignored)]


@pytest.mark.asyncio
async def test_selection_change_on_the_shipped_link_keeps_mismatch_and_write_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other VFO really takes over on the shipped link: mismatch stands.

    MOR-7214: the radio's selected VFO moves to the other slot (whose
    value differs) right after the write. The readback disagrees with the
    request for a real selection reason, so the failure keeps today's
    mismatch error and the slot is written back.
    """
    async with _station(monkeypatch, lan=True) as (
        _web,
        radio,
        fake,
        *_rest,
    ):
        fake._slot_hz = (_SLOT_A_HZ, _SLOT_B_HZ)
        fake._selected = 0
        fake.frequency_hz = _SLOT_A_HZ
        target = 7_123_000

        def other_vfo_takes_over() -> None:
            fake._after_slot_write = None
            fake._selected = 1
            fake.frequency_hz = fake._slot_hz[1]

        fake._after_slot_write = other_vfo_takes_over
        with pytest.raises(CommandError, match="selection changed") as failure:
            await radio.set_freq(target)
        assert not isinstance(failure.value, FrequencyRefusedError)
        assert _frequency_writes(fake) == [
            b"\x00" + bcd_encode(target),
            b"\x00" + bcd_encode(_SLOT_A_HZ),
        ]
        assert fake._slot_hz == (_SLOT_A_HZ, _SLOT_B_HZ)


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", ["A", "B"])
async def test_set_freq_writes_the_selected_slot_through_the_local_api(
    monkeypatch: pytest.MonkeyPatch, slot: str
) -> None:
    """Select a slot, tune: the selected slot moves, 03 serves it, the other
    slot keeps its frequency.

    On main before this fix the write was always ``25 00``: with B selected
    it moved VFO A, and the served frequency (03, VFO B) stayed where it was.
    """
    async with _station(monkeypatch, lan=True, profile=_absolute_g7250()) as (
        web,
        _radio,
        fake,
        entries,
        executed,
        poller,
    ):
        host, port = _addr(web)
        fake._slot_hz = (_SLOT_A_HZ, _SLOT_B_HZ)
        await _run(web, entries, executed, "set_vfo", {"vfo": slot})
        assert fake._selected == "AB".index(slot)

        target = 7_123_000 if slot == "A" else 14_234_000
        await _run(web, entries, executed, "set_freq", {"freq": target, "receiver": 0})

        selector = "AB".index(slot)
        assert _frequency_writes(fake) == [bytes([selector]) + bcd_encode(target)]
        expected = [_SLOT_A_HZ, _SLOT_B_HZ]
        expected[selector] = target
        assert fake._slot_hz == tuple(expected)

        await poller._send_query()
        state = await _wait_served(host, port, ("main", "freqHz"), target)
        assert state["main"]["freqHz"] == target


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selected", "slots", "writes"),
    [
        # 03 names the slot holding it: one write to that slot.
        ("B", (_SLOT_A_HZ, _SLOT_B_HZ), [(1, 14_234_000)]),
        ("A", (_SLOT_A_HZ, _SLOT_B_HZ), [(0, 14_234_000)]),
        # Both slots hold the selected frequency: A is tried, 03 does not move,
        # so A is restored and B is written.
        (
            "B",
            (_SLOT_B_HZ, _SLOT_B_HZ),
            [(0, 14_234_000), (0, _SLOT_B_HZ), (1, 14_234_000)],
        ),
        ("A", (_SLOT_B_HZ, _SLOT_B_HZ), [(0, 14_234_000)]),
    ],
)
async def test_set_freq_without_an_acknowledged_select_asks_the_radio(
    monkeypatch: pytest.MonkeyPatch,
    selected: str,
    slots: tuple[int, int],
    writes: list[tuple[int, int]],
) -> None:
    """No select in this CI-V generation (a CLI ``freq`` call, a library user):
    the radio's own 03 / 25 00 / 25 01 answers decide the slot, and only the
    selected slot ends up changed."""
    async with _station(monkeypatch, lan=True, profile=_absolute_g7250()) as (
        _web,
        radio,
        fake,
        *_rest,
    ):
        fake._slot_hz = slots
        fake._selected = "AB".index(selected)
        fake.frequency_hz = slots[fake._selected]
        await radio.set_freq(14_234_000)
        assert _frequency_writes(fake) == [
            bytes([selector]) + bcd_encode(hz) for selector, hz in writes
        ]
        expected = list(slots)
        expected[fake._selected] = 14_234_000
        assert fake._slot_hz == tuple(expected)
        assert fake.frequency_hz == 14_234_000


@pytest.mark.asyncio
async def test_set_freq_fails_visibly_when_the_radio_selection_moved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The radio's selection moved without us (e.g. the front panel): the
    readback of 03 contradicts the write and the error says so; the next
    write asks the radio again and lands on the slot now selected."""
    async with _station(monkeypatch, lan=True, profile=_absolute_g7250()) as (
        _web,
        radio,
        fake,
        *_rest,
    ):
        fake._slot_hz = (_SLOT_A_HZ, _SLOT_B_HZ)
        await radio.set_vfo_slot("A")
        fake._selected = 1
        fake.frequency_hz = _SLOT_B_HZ
        with pytest.raises(CommandError, match="selection changed"):
            await radio.set_freq(7_123_000)
        assert _frequency_writes(fake) == [b"\x00" + bcd_encode(7_123_000)]
        await radio.set_freq(14_234_000)
        assert _frequency_writes(fake)[-1] == b"\x01" + bcd_encode(14_234_000)
        assert fake._slot_hz == (7_123_000, 14_234_000)


@pytest.mark.asyncio
async def test_set_freq_never_overwrites_a_selection_made_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another client selects B between our write to A and its 03 readback,
    and B already holds the requested frequency, so 03 agrees. The newer
    acknowledged B must survive: the next tune goes to B."""
    async with _station(monkeypatch, lan=True, profile=_absolute_g7250()) as (
        _web,
        radio,
        fake,
        *_rest,
    ):
        fake._slot_hz = (_SLOT_A_HZ, 7_123_000)
        await radio.set_vfo_slot("A")

        def other_client_selects_b() -> None:
            fake._after_slot_write = None
            with radio._vfo_selection_change():
                fake._selected = 1
                fake.frequency_hz = fake._slot_hz[1]
                radio._absolute_vfo_slot = "B"

        fake._after_slot_write = other_client_selects_b
        await radio.set_freq(7_123_000)
        assert radio._absolute_vfo_slot == "B"
        await radio.set_freq(7_124_000)
        assert _frequency_writes(fake)[-1] == b"\x01" + bcd_encode(7_124_000)
        assert fake.frequency_hz == 7_124_000


@pytest.mark.asyncio
async def test_set_freq_does_not_trust_a_cached_frequency_when_03_is_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A remembered A, the radio switched to B, and the request is A's current
    frequency: if the 03 readback is lost, a cached 03 would match and report
    success while the selected B never moved. The command must fail."""
    async with _station(monkeypatch, lan=True, profile=_absolute_g7250()) as (
        _web,
        radio,
        fake,
        *_rest,
    ):
        fake._slot_hz = (_SLOT_A_HZ, _SLOT_B_HZ)
        await radio.set_vfo_slot("A")
        assert await radio.get_freq(bypass_cache=True) == _SLOT_A_HZ
        fake._selected = 1
        fake.frequency_hz = _SLOT_B_HZ
        fake.lose_next_answer(0x03)
        with pytest.raises(Exception) as failure:
            await radio.set_freq(_SLOT_A_HZ)
        assert not isinstance(failure.value, AssertionError)
        assert radio._absolute_vfo_slot is None
        await radio.set_freq(14_234_000)
        assert _frequency_writes(fake)[-1] == b"\x01" + bcd_encode(14_234_000)


@pytest.mark.asyncio
async def test_a_failed_probe_restores_vfo_a(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both slots on the selected frequency with B selected: the probe write
    to A is followed by a lost 03. The command fails and A is restored."""
    async with _station(monkeypatch, lan=True, profile=_absolute_g7250()) as (
        _web,
        radio,
        fake,
        *_rest,
    ):
        fake._slot_hz = (_SLOT_B_HZ, _SLOT_B_HZ)
        fake._selected = 1
        fake.frequency_hz = _SLOT_B_HZ

        def lose_the_probe_readback() -> None:
            fake._after_slot_write = None
            fake.lose_next_answer(0x03)

        fake._after_slot_write = lose_the_probe_readback
        with pytest.raises(Exception) as failure:
            await radio.set_freq(14_234_000)
        assert not isinstance(failure.value, AssertionError)
        assert _frequency_writes(fake) == [
            b"\x00" + bcd_encode(14_234_000),
            b"\x00" + bcd_encode(_SLOT_B_HZ),
        ]
        assert fake._slot_hz == (_SLOT_B_HZ, _SLOT_B_HZ)


@pytest.mark.asyncio
async def test_concurrent_tunes_do_not_undo_each_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two clients tune at once while both slots hold the selected frequency
    and no slot is known: the later tune survives on the selected VFO A and
    VFO B is never touched."""
    async with _station(monkeypatch, lan=True, profile=_absolute_g7250()) as (
        _web,
        radio,
        fake,
        *_rest,
    ):
        fake._slot_hz = (_SLOT_B_HZ, _SLOT_B_HZ)
        fake.frequency_hz = _SLOT_B_HZ
        results = await asyncio.gather(
            radio.set_freq(14_234_000),
            radio.set_freq(14_235_000),
            return_exceptions=True,
        )
        assert results == [None, None]
        assert fake._slot_hz == (14_235_000, _SLOT_B_HZ)
        assert fake.frequency_hz == 14_235_000
        assert not any(write[:1] == b"\x01" for write in _frequency_writes(fake))


@pytest.mark.asyncio
async def test_a_cancelled_restoration_still_restores_vfo_a(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B selected, both slots equal: the probe shows A is not selected, and the
    request is cancelled just as VFO A's restoration starts, before its frame
    is sent. A still goes back to its frequency and B is not written."""
    async with _station(monkeypatch, lan=True, profile=_absolute_g7250()) as (
        _web,
        radio,
        fake,
        *_rest,
    ):
        fake._slot_hz = (_SLOT_B_HZ, _SLOT_B_HZ)
        fake._selected = 1
        fake.frequency_hz = _SLOT_B_HZ
        write = radio._write_absolute_slot_frequency
        calls: list[tuple[str, int]] = []
        task: asyncio.Task[None]

        async def cancel_at_the_restoration(
            slot: str, freq_hz: int, **kwargs: Any
        ) -> None:
            calls.append((slot, freq_hz))
            if len(calls) == 2:
                task.cancel()
            await write(slot, freq_hz, **kwargs)

        monkeypatch.setattr(
            radio, "_write_absolute_slot_frequency", cancel_at_the_restoration
        )
        task = asyncio.create_task(radio.set_freq(14_234_000))
        with pytest.raises(asyncio.CancelledError):
            await task
        assert calls == [("A", 14_234_000), ("A", _SLOT_B_HZ)]
        assert fake._slot_hz == (_SLOT_B_HZ, _SLOT_B_HZ)
        assert not any(write[:1] == b"\x01" for write in _frequency_writes(fake))


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["select", "write"])
async def test_a_slot_settled_across_a_new_civ_generation_is_not_remembered(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """The radio answers, then a new CI-V generation starts (and forgets the
    selection) before the caller resumes: the old generation's select ACK or
    verified write must not bring its slot back."""
    async with _station(monkeypatch, lan=True, profile=_absolute_g7250()) as (
        _web,
        radio,
        fake,
        *_rest,
    ):
        fake._slot_hz = (_SLOT_A_HZ, _SLOT_B_HZ)
        fake.frequency_hz = _SLOT_A_HZ

        def new_generation() -> None:
            radio._civ_epoch += 1
            radio._forget_selection()

        if step == "select":
            expect = radio._send_civ_expect

            async def answered_then_retired(*args: Any, **kwargs: Any) -> Any:
                response = await expect(*args, **kwargs)
                new_generation()
                return response

            monkeypatch.setattr(radio, "_send_civ_expect", answered_then_retired)
            await radio.set_vfo_slot("A")
        else:
            read = radio._read_selected_frequency
            reads = 0

            async def verified_then_retired() -> int:
                nonlocal reads
                reads += 1
                observed = await read()
                if _frequency_writes(fake):
                    new_generation()
                return observed

            monkeypatch.setattr(
                radio, "_read_selected_frequency", verified_then_retired
            )
            await radio.set_freq(7_123_000)
            assert fake._slot_hz == (7_123_000, _SLOT_B_HZ)
        assert radio._absolute_vfo_slot is None


@pytest.mark.asyncio
async def test_the_selected_slot_is_published_from_the_radios_acknowledgement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-5388 producer through the real command API: ``set_vfo`` publishes
    ``main.activeSlot`` from the radio's ACK, and the served leaves the
    frontend reads are those of the committed ``connectedLanAbsoluteConfirmedB``
    document; a verified ``set_freq`` publishes the slot's new frequency with
    it; a write whose readback contradicts it withdraws the slot."""
    generator = _load_golden_generator()
    (slot_a, slot_b), confirmed = generator._G7250_CONFIRMED_CASES["ConfirmedB"]
    golden = json.loads(generator.GOLDEN_PATH.read_text(encoding="utf-8"))["G7250"][
        "connectedLanAbsoluteConfirmedB"
    ]["data"]
    async with _station(monkeypatch, lan=True, profile=_absolute_g7250()) as (
        web,
        _radio,
        fake,
        entries,
        executed,
        poller,
    ):
        host, port = _addr(web)
        fake._slot_hz = (slot_a, slot_b)
        fake.frequency_hz = slot_a
        # The profile's due polls (03, 25 00, 25 01) first, as on a live
        # connection, then the select through the command API.
        web._state_freshness_service.tick(now=asyncio.get_running_loop().time())
        await poller._send_query()
        await _wait_served(host, port, ("main", "vfoB", "freqHz"), slot_b)
        await _run(web, entries, executed, "set_vfo", {"vfo": confirmed})
        # The next scheduled poll of the selected frequency (03).
        web._state_freshness_service.tick(now=asyncio.get_running_loop().time() + 60)
        await poller._send_query()
        state = await _wait_served(host, port, ("main", "freqHz"), slot_b)
        for leaf in ("freqHz", "activeSlot"):
            assert state["main"][leaf] == golden["main"][leaf], leaf
        for slot in ("vfoA", "vfoB"):
            assert state["main"][slot]["freqHz"] == golden["main"][slot]["freqHz"]
        for path in ("main.activeSlot", "main.vfoA.freqHz", "main.vfoB.freqHz"):
            assert state["fieldStatus"][path]["observed"] is True, path
            assert golden["fieldStatus"][path]["observed"] is True, path

        await _run(
            web, entries, executed, "set_freq", {"freq": 1_826_000, "receiver": 0}
        )
        state = await _http_state(host, port)
        assert state["main"]["activeSlot"] == "B"
        assert state["main"]["vfoB"]["freqHz"] == 1_826_000
        assert state["fieldStatus"]["main.vfoB.freqHz"]["observed"] is True

        # The radio's selection moved behind our back: the next write fails and
        # the served slot letter is withdrawn.
        fake._selected = 0
        fake.frequency_hz = slot_a
        status, result = await _request(
            web, "http", "set_freq", {"freq": 1_827_000, "receiver": 0}
        )
        assert status == 500, result
        assert "selection changed" in result["message"]
        state = await _http_state(host, port)
        assert (
            state["fieldStatus"].get("main.activeSlot", {}).get("observed") is not True
        )
