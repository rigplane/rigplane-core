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
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from rigplane.backends.factory import create_radio
from rigplane.cli import _build_backend_config, _build_parser
from rigplane.commands import (
    CONTROLLER_ADDR,
    _level_bcd_decode,
    _level_bcd_encode,
    build_civ_frame,
)
from rigplane.core import serial_open
from rigplane.core.acquisition_scheduler import AcquisitionScheduler
from rigplane.core.types import Mode, bcd_decode, bcd_encode
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.testing.timing import VirtualClock
from rigplane.web.radio_poller import RadioPoller
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.state_schema import (
    KnownTxTargetPublic,
    ServerStatePublic,
    UnknownTxTargetPublic,
)
from rigplane_testkit.serial import CivSerialFake
from test_web_server import _addr, _http_get
from test_web_split_writes import _request
from testkit.test_g7250_session_wire import (
    _ANSWER_WINDOW_S,
    _DEVICE,
    _bench_answer_table,
)

_CIV_ADDR = 0xA0  # G7250 CI-V address (rigs/g7250.toml, MOR-4436)

#: Past any real ``time.monotonic()`` the scheduler stamped, so cadence
#: groups are due on the virtual clock from the first step (the same
#: constant tests/test_mor5004_selected_vfo_fallback.py uses).
_POLL_CLOCK_START = 1_000_000_000.0


async def _drive_cadence_poll(poller: RadioPoller, scheduler: object) -> None:
    """Queue the cadence poll the freshness tick emits and drain it.

    MOR-5171: with ``readback = "selected_unselected"`` the retention
    bootstrap commits the active VFO's freq/mode only once BOTH the active
    and the unselected pairs are observed in one coherence window, so a
    skipped connect policy leaves main.freqHz empty until the cadence poll
    of the profile-declared unselected pair (25 01 / 26 01) completes it.
    The harness runs no StateFreshnessService.tick, so the test queues the
    same requests with ``due_requests`` and drains them through the
    production ``_send_query()`` pass — the shape
    tests/test_mor5004_selected_vfo_fallback.py::_run_gate uses. The
    virtual clock starts past any real time stamp, so every cadence group
    is due on the first call and nothing expires during the test.
    """
    clock = VirtualClock(start=_POLL_CLOCK_START)
    for _ in range(3):
        scheduler.due_requests(now=clock.now)  # type: ignore[attr-defined]
        await poller._send_query()
        await asyncio.sleep(0)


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
            # Unselected-slot SETs the profile newly admits (MOR-5171 P1-1):
            # `25 01` + 5 BCD bytes stores the unselected frequency and
            # `26 01` + mode/DATA/filter stores the unselected mode tuple —
            # the same registers the 25 01 / 26 01 GETs above answer from.
            # The shared fake models neither SET (only the 26 00 one), so a
            # real unselected write through the command handler would NAK
            # without this overlay. Malformed shapes fall through to
            # ``super()`` and NAK there, like on the wire.
            if (
                parsed.command == 0x25
                and parsed.sub is None
                and len(parsed.data) == 6
                and parsed.data[:1] == b"\x01"
            ):
                self.unselected_frequency_hz = bcd_decode(parsed.data[1:])
                return self._ack()
            if (
                parsed.command == 0x26
                and parsed.sub is None
                and len(parsed.data) == 4
                and parsed.data[:1] == b"\x01"
                and parsed.data[3:4] in (b"\x01", b"\x02", b"\x03")
            ):
                _, mode, data, filt = parsed.data
                self.unselected_mode = mode
                self._unselected_data_mode = data
                self._unselected_filter_width = filt
                return self._ack()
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


async def _wait_state(
    host: str, port: int, predicate: Callable[[ServerStatePublic], bool]
) -> ServerStatePublic:
    """Poll the served state until *predicate* holds, through the typed contract.

    Same bounded yield-loop shape as ``_wait_served`` (``asyncio.timeout`` +
    ``asyncio.sleep(0)``), but every poll parses
    ``GET /api/v1/state`` with ``ServerStatePublic.model_validate_json``
    (``strict=True``, like
    ``tests/test_served_state_contract.py``) and the caller asserts on
    typed fields — never on raw keys.
    """
    async with asyncio.timeout(5.0):
        while True:
            status, _, body = await _http_get(host, port, "/api/v1/state")
            assert status == 200, f"GET /api/v1/state: HTTP {status}"
            state = ServerStatePublic.model_validate_json(body, strict=True)
            if predicate(state):
                return state
            await asyncio.sleep(0)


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
    async with _station(monkeypatch) as (web, radio, fake, entries, executed, poller):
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
        # MOR-5171: the post-write readback above observes the ACTIVE side
        # only; with readback = "selected_unselected" the retention
        # bootstrap holds it pending until the unselected pair (25 01 /
        # 26 01) is observed too. Production observes it through the
        # profile-declared cadence poll — run that poll here. The
        # assertions below are unchanged: this only runs more of the
        # production path, never weakens what they pin.
        scheduler = radio._acquisition_scheduler  # noqa: SLF001
        assert isinstance(scheduler, AcquisitionScheduler)
        await _drive_cadence_poll(poller, scheduler)
        state = await _wait_served(host, port, ("main", "freqHz"), 7_280_000)
        assert state["main"]["freqHz"] == 7_280_000


# ── MOR-5171 P1-1: the newly admitted writes through the real handler ──
# ``readback = "selected_unselected"`` also admits ``vfo_freq_direct`` and
# the relative frequency/mode writes. The capability test pins them with a
# mocked ``write_relative_vfo_frequency``; these two drive them through the
# real HTTP command handler against the shipped profile and the shared
# serial CI-V fake, with slot identity seeded by the production connect
# selection — no parallel fake, no weakened assertions.


@pytest.mark.asyncio
async def test_unselected_freq_writes_25_01_and_serves_vfoB(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tuning the UNSELECTED slot emits ``25 01`` and moves only vfoB.

    Slot identity comes from the production selection (``SelectVfo("A")``
    over the wire, like the TX-target test below); the HTTP
    ``set_vfo_freq`` then tunes slot B. The emitted SET must carry
    selector 01, the fake's selected register must stay at 7 138 000 Hz,
    the served ``main.freqHz`` (derived from the active slot) must stay
    there too, and the served unselected slot must show the new
    frequency. The previous profile (no ``readback`` model, no 25/26
    SETs) refuses the command (``CommandError`` → HTTP 500), so the
    200/ok assertions fail there — and without the unselected-register
    overlay a write to a profile that did declare the keys would NAK on
    the shared fake instead of applying.
    """
    async with _station(monkeypatch) as (web, radio, fake, entries, executed, poller):
        host, port = _addr(web)
        await poller.select_vfo_a_on_connect(read_only=False)
        generation = web.command_state_store.provider_generation

        status, result = await _request(
            web,
            "http",
            "set_vfo_freq",
            {
                "freq": 14_244_000,
                "receiver": 0,
                "slot": "B",
                "expected_active_slot": "A",
                "provider_generation": generation,
            },
        )
        assert status == 200, result
        assert result["ok"] is True
        await asyncio.wait_for(executed.wait(), 5)
        assert len(entries) == 1

        # FE FE A0 E0 25 01 <5 BCD bytes> FD on the wire. 0x25 carries no
        # sub-command byte, so the 01 selector rides in the payload ahead
        # of the 5 BCD bytes; the bare `25 01` GETs the polls send carry a
        # 1-byte payload and never match the 6-byte SET shape.
        sets = [
            frame
            for frame in fake.commands
            if frame.command == 0x25 and frame.sub is None and len(frame.data) == 6
        ]
        assert len(sets) == 1, (
            f"expected exactly one 25 SET, got {len(sets)}: "
            f"{[(f.command, f.sub, bytes(f.data)) for f in fake.commands]}"
        )
        assert sets[0].to_addr == _CIV_ADDR
        assert bytes(sets[0].data) == b"\x01" + bcd_encode(14_244_000)

        # The selected VFO is untouched on the wire fake...
        assert fake.frequency_hz == 7_138_000
        assert fake.unselected_frequency_hz == 14_244_000

        # ...and in the served contract: the active slot still reads
        # 7 138 000 Hz while vfoB carries the write.
        state = await _wait_state(
            host, port, lambda s: s.main.vfoB.freqHz == 14_244_000
        )
        assert state.main.activeSlot == "A"
        assert state.main.vfoA.freqHz == 7_138_000
        assert state.main.freqHz == 7_138_000
        assert state.main.vfoB.freqHz == 14_244_000


@pytest.mark.asyncio
async def test_unselected_mode_writes_26_01_and_serves_vfoB(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The relative mode write emits ``26 01`` and moves only vfoB's mode.

    Same real-handler shape as the frequency case above:
    ``set_split_mode`` binds ``selected=False`` and drives
    ``write_relative_vfo_mode`` through the HTTP path. The emitted SET
    must carry selector 01 (USB, DATA off, FIL1), the fake's selected
    mode must stay LSB, and the served unselected slot must read USB
    while the served active mode stays LSB. The previous profile (no
    ``set_unselected_mode`` key) refuses the command, so the 200/ok
    assertions fail there.
    """
    async with _station(monkeypatch) as (web, radio, fake, entries, executed, poller):
        host, port = _addr(web)
        await poller.select_vfo_a_on_connect(read_only=False)

        status, result = await _request(
            web,
            "http",
            "set_split_mode",
            {"mode": int(Mode.USB), "data": False, "filter_width": 1},
        )
        assert status == 200, result
        assert result["ok"] is True
        await asyncio.wait_for(executed.wait(), 5)
        assert len(entries) == 1

        # FE FE A0 E0 26 01 01 00 01 FD on the wire: selector 01, USB,
        # DATA off, FIL1. Bare `26 01` GETs carry a 1-byte payload and
        # never match the 4-byte SET shape.
        sets = [
            frame
            for frame in fake.commands
            if frame.command == 0x26 and frame.sub is None and len(frame.data) == 4
        ]
        assert len(sets) == 1, (
            f"expected exactly one 26 SET, got {len(sets)}: "
            f"{[(f.command, f.sub, bytes(f.data)) for f in fake.commands]}"
        )
        assert sets[0].to_addr == _CIV_ADDR
        assert bytes(sets[0].data) == bytes((0x01, int(Mode.USB), 0x00, 0x01))

        # The selected VFO is untouched on the wire fake...
        assert fake.mode == int(Mode.LSB)
        assert fake.unselected_mode == int(Mode.USB)

        # ...and in the served contract. The split-mode path carries no
        # store target of its own, so the served readback arrives through
        # the profile-declared cadence poll of the unselected pair —
        # production acquisition, run here like the readback tests above.
        scheduler = radio._acquisition_scheduler  # noqa: SLF001
        assert isinstance(scheduler, AcquisitionScheduler)
        await _drive_cadence_poll(poller, scheduler)
        state = await _wait_state(host, port, lambda s: s.main.vfoB.mode == "USB")
        assert state.main.activeSlot == "A"
        assert state.main.mode == "LSB"
        assert state.main.vfoB.mode == "USB"


# ── MOR-5171: a skipped connect policy does not leave main.freqHz empty ──
# With readback = "selected_unselected" every 03/04/25/26 answer goes
# through the retention bootstrap, which publishes the active VFO's
# freq/mode only once BOTH pairs are observed in one coherence window. The
# connect policy's SelectVfo("A") seeds the bootstrap — but the policy
# skips for real reasons (read_only, rf_not_confirmed_rx, ...). The
# profile-declared cadence poll of the unselected pair then completes it:
# IC-7300 declares it (rigs/ic7300.toml polling_only) and G7250 declares
# it since MOR-5171. Parametrized over the shipped applicable profiles;
# IC-705 stays out because its has_lan/has_wifi profile was never
# exercised on this serial harness.

_POLL_MODELS = (
    # (model, served main.freqHz, served main.mode) — the fake's selected VFO.
    ("G7250", 7_138_000, "LSB"),
    ("IC-7300", 14_074_000, "USB"),
)


@contextlib.asynccontextmanager
async def _civ_station(
    monkeypatch: pytest.MonkeyPatch, model: str
) -> AsyncIterator[tuple[WebServer, Any, CivSerialFake, RadioPoller]]:
    """The ``_station`` shape above, parametrized by model over the shipped
    profiles: the shared ``CivSerialFake`` (for the G7250 the operator-
    register overlay, which inherits the shared fake's 25 01 / 26 01 GET
    answers and its 07 00/01 ACK), the CLI-built radio, a real WebServer
    and the poller — no command consumer, this test only polls."""
    if model == "G7250":
        fake: CivSerialFake = _G7250OperatorFake()
    else:
        fake = CivSerialFake(model=model)

    async def opener(*, url: str, baudrate: int, **kw: Any) -> Any:
        return await fake.opener(url=url, baudrate=baudrate, **kw)

    monkeypatch.setattr(serial_open, "_open_with_idle_lines", opener)
    args = _build_parser().parse_args(
        ["--model", model, "--serial-port", _DEVICE, "status"]
    )
    radio = create_radio(await _build_backend_config(args))
    radio._civ_get_timeout = _ANSWER_WINDOW_S
    radio._civ_min_interval = 0.0  # no hardware pacing sleep (MOR-4075)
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
    try:
        yield web, radio, fake, poller
    finally:
        web._server.close()
        await web._server.wait_closed()
        web._server = None
        tasks = tuple(web._client_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await radio.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("model,freq_hz,mode_name", _POLL_MODELS)
async def test_skipped_connect_policy_main_freqhz_appears_after_polling(
    monkeypatch: pytest.MonkeyPatch, model: str, freq_hz: int, mode_name: str
) -> None:
    """read_only skips the connect policy; the cadence poll then publishes.

    Same real skip reason the neighbouring
    tests/test_radio_poller_tx_interlock.py refusal cases drive. Before
    MOR-5171 the G7250 leg never completed the retention bootstrap (no
    unselected polling declared, and the shared fake NAKed 25 01 / 26 01),
    so main.freqHz stayed empty forever after the skip.
    """
    async with _civ_station(monkeypatch, model) as (web, radio, fake, poller):
        host, port = _addr(web)
        await poller.select_vfo_a_on_connect(read_only=True)
        status, _, body = await _http_get(host, port, "/api/v1/state")
        assert status == 200, f"GET /api/v1/state: HTTP {status}"
        state = ServerStatePublic.model_validate_json(body, strict=True)
        assert state.main.freqHz is None
        sent_before_polling = len(fake.commands)

        scheduler = radio._acquisition_scheduler  # noqa: SLF001
        assert isinstance(scheduler, AcquisitionScheduler)
        await _drive_cadence_poll(poller, scheduler)

        state = await _wait_state(host, port, lambda s: s.main.freqHz == freq_hz)
        assert state.main.mode == mode_name

        # No VFO selection went out after the skip: polling never selects —
        # the unselected pair rides the plain 25 01 / 26 01 GETs. The frame
        # assertions come after the served wait on purpose: the drain sends
        # fire-and-forget (wait_dispatch=False), so _drive_cadence_poll
        # only ENQUEUES the cadence burst with the commander — its worker
        # writes one frame per event-loop pass, in dispatch order (KEYING /
        # LIVE / METER before the unselected pair's CONTROL class), and the
        # served wait's yields are what let it reach 25 01 / 26 01. The
        # served freqHz is itself the proof those GETs went out: the
        # retention bootstrap commits only once both pairs are observed.
        # The fake records parse_civ_frame output, and 0x25/0x26 carry no
        # sub-command byte, so the 01 selector sits in .data.
        sent = fake.commands[sent_before_polling:]
        assert not any(frame.command == 0x07 for frame in sent)
        assert any(
            frame.command == 0x25 and bytes(frame.data) == b"\x01" for frame in sent
        )
        assert any(
            frame.command == 0x26 and bytes(frame.data) == b"\x01" for frame in sent
        )


# ── MOR-5171 (review r2 P1): the declared split read completes TX-target ──
# derivation. With readback = "selected_unselected" the poller derives the
# served TX target from three facts: the selected-slot identity (seeded by
# the connect policy's SelectVfo("A")), the active frequency, and a FRESH
# global.tx_state.split. G7250 declared only set_split before this round,
# so nothing could produce the split fact and the served target stayed
# not-observed on a healthy session; rigs/g7250.toml now declares
# get_split = [0x0F] (LIVE G7250 2026-11-09: the GET answered 00) and
# polls it (polling_only, like rigs/ic7300.toml/rigs/ic705.toml). The
# IC-7300 leg pins the unchanged side: its profile already declared and
# polled the read, and the shared fake only answers 0F for the Xiegu
# family, so the IC-7300 session keeps serving not-observed exactly as
# before — the G7250 change moves no Icom behavior.

_TX_TARGET_MODELS = (
    # (model, expected served txTarget) — the selected-VFO frequencies
    # live in _POLL_MODELS above; the targets are built with the typed
    # contract, never handwritten dicts.
    (
        "G7250",
        KnownTxTargetPublic(
            status="known", receiver="MAIN", slot="A", frequencyHz=7_138_000
        ),
    ),
    ("IC-7300", UnknownTxTargetPublic(reason="not-observed")),
)


@pytest.mark.asyncio
@pytest.mark.parametrize("model,expected_target", _TX_TARGET_MODELS)
async def test_served_tx_target_g7250_derived_ic7300_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    expected_target: KnownTxTargetPublic | UnknownTxTargetPublic,
) -> None:
    """The served TX target becomes available on G7250 (split OFF + VFO A
    selected ⇒ MAIN/A on the selected frequency) and stays as before on
    IC-7300 (the Icom fake still never answers 0F, so the derivation keeps
    failing closed on the unobserved split fact)."""
    async with _civ_station(monkeypatch, model) as (web, radio, fake, poller):
        host, port = _addr(web)
        # The connect policy's real selection: seeds the active-slot fact
        # and reads both VFO pairs back over the wire (07 00 → FB, then
        # 25 00 / 26 00 / 25 01 / 26 01) — the identity and frequency
        # inputs of the derivation.
        await poller.select_vfo_a_on_connect(read_only=False)
        sent_before_polling = len(fake.commands)

        scheduler = radio._acquisition_scheduler  # noqa: SLF001
        assert isinstance(scheduler, AcquisitionScheduler)
        await _drive_cadence_poll(poller, scheduler)

        if model == "G7250":
            # Wait for the polled split fact itself before deriving: the
            # drain sends fire-and-forget, so the 0F reply lands only after
            # the test yields (same dispatch-ordering reason the skipped-
            # connect test above waits on served freqHz first).
            split_path = FieldPath.global_("tx_state", "split")
            async with asyncio.timeout(5.0):
                while True:
                    try:
                        split = web.command_state_store.snapshot().field(split_path)
                        if split.value is False:
                            break
                    except KeyError:
                        pass
                    await asyncio.sleep(0)
            assert any(
                frame.command == 0x0F and not bytes(frame.data)
                for frame in fake.commands[sent_before_polling:]
            ), "the G7250 cadence poll never asked for the split read"
        poller._publish_tx_target()  # noqa: SLF001  # store reads only, no wire I/O

        state = await _wait_state(host, port, lambda s: s.txTarget == expected_target)
        assert state.txTarget == expected_target
