"""Audio Scope passband grant, produced by the real server path (MOR-4604).

The browser's audio_fft surfaces all subscribe to a follow view as wide as
the receiver passband plus a small margin (``audioScopePassbandView`` in the frontend scope adapter).
This test sends that exact subscribe document through the real
``ScopeHandler`` and ``ScopeHub`` into the ``AudioFftSource`` the production
``WebServer`` builds for a PCM radio (its own FFT size, its own PCM tap), feeds
one 1 kHz USB tone through the broadcaster's RX tap, and records every message
the socket receives: the grant(s) and the binary frame (the whole 24 kHz
sideband, so every granted column is audio).

``tests/fixtures/audio-scope-passband/usb-tone.json`` (text messages, case)
and ``usb-tone.bin`` (the binary frame) are what this test asserts byte for
byte. The recorded ``subscribe`` document is the shared contract: the
frontend tests mount every audio_fft consumer and assert each emits exactly
this request, then replay the recorded grants and frame:

* ``frontend/src/components-v2/layout/__tests__/RadioLayout.audio-fft.component.test.ts``
  (the audio SpectrumPanel beside the Audio Scope, rendered trace and tone);
* ``frontend/src/components-v2/panels/lcd/__tests__/audio-fft-demand.isolated.test.ts``
  (AudioSpectrumPanel, AmberScope, AmberCockpit each alone, and the wider
  cockpit beside the sidebar Audio Scope);
* ``frontend/src/skins/segmentline/__tests__/scope-stream-consumers.component.test.ts``
  (LcdAfFft).

Regenerate with
``RIGPLANE_UPDATE_AUDIO_PASSBAND_REPLAY=1``.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import numpy as np
import pytest

from rigplane.audio.bus import STAGE_RX_POST_DSP
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web.handlers.scope import ScopeHandler
from rigplane.web.protocol import decode_scope_frame_v2
from rigplane.web.server import WebConfig, WebServer
from rigplane.ws import WS_OP_TEXT
from test_audio_scope_dispatch import _seed_audio_facts
from test_handlers_coverage import _RelayRadio

FIXTURES = Path(__file__).parent / "fixtures" / "audio-scope-passband"
CASE = FIXTURES / "usb-tone.json"
FRAME = FIXTURES / "usb-tone.bin"

TUNED_HZ = 14_100_000
FILTER_HZ = 2400
TONE_HZ = 1000
SAMPLE_RATE = 48_000
# What the browser sends for SSB (MOR-5865 R2): the state carries no low/high
# filter cuts, so nothing is cropped or outlined and the view is the whole
# audio range of the sideband, at the widest surface's backing width (an 800-px
# audio SpectrumPanel beside a 400-px Audio Scope). The span is the audio
# range's own width (Nyquist): the server centres the view on it, so every
# granted column is audio.
SUBSCRIBE = {
    "type": "subscribe",
    "sourceId": "audio_fft",
    "receiver": None,
    "view": {"follow": "vfo", "spanHz": 24000},
    "width": 800,
    "maxFps": 20,
}
FULL_RANGE = {"startHz": TUNED_HZ, "endHz": TUNED_HZ + 24000.0}
# The double-sideband modes span both sides of the dial: twice Nyquist.
SYMMETRIC_SUBSCRIBE = {**SUBSCRIBE, "view": {"follow": "vfo", "spanHz": 48000}}
# What the browser sends when the server advertises `scopeFeatures`: the
# extension area, which carries the frame's own audio axis (MOR-5865).
EXT_SUBSCRIBE = {**SUBSCRIBE, "features": ["ext"]}


class _Socket:
    def __init__(self) -> None:
        self.incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.text: list[str] = []
        self.binary: list[bytes] = []

    async def recv(self):
        message = await self.incoming.get()
        if message is None:
            raise EOFError
        return WS_OP_TEXT, message.encode()

    async def send_text(self, text: str) -> None:
        self.text.append(text)

    async def send_binary(self, data: bytes) -> None:
        self.binary.append(bytes(data))

    async def close(self) -> None:
        pass


def _tone_pcm(*tones_hz: int) -> bytes:
    """The sum of unit tones; twice the largest FFT window the source uses."""
    samples = np.arange(16384)
    wave = sum(
        (8000 // len(tones_hz)) * np.sin(2 * np.pi * hz * samples / SAMPLE_RATE)
        for hz in tones_hz
    )
    return wave.astype("<i2").tobytes()


def _stereo_pcm(main_hz: tuple[int, ...]) -> bytes:
    """Interleaved stereo s16le: the tones on the left channel, a silent right."""
    left = np.frombuffer(_tone_pcm(*main_hz), dtype="<i2")
    stereo = np.zeros(len(left) * 2, dtype="<i2")
    stereo[0::2] = left
    return stereo.tobytes()


def _observe(server, path, value) -> None:
    """Apply one observation (`FieldPath.global_("operator_controls", "cw_pitch")`)."""
    from rigplane.core.state_pipeline_contracts import Observation, SourceMetadata

    server.command_state_store.apply_current(
        Observation(
            path=path,
            value=value,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=0,
        )
    )


async def _record(
    server, subscribe: dict, pcm: bytes | tuple[bytes, ...]
) -> tuple[list[dict], bytes]:
    """One real socket session: the grant(s) and the last binary frame.

    Feed one buffer or one frame-producing chunk at a time at the RX tap.

    One buffer makes several FFT frames. The hub sends the first at once and
    the newest a frame interval (50 ms) later, so on the real clock a slow
    host can send both before the test looks. Every feed in this file runs on
    a virtual clock, which holds the second frame until the test moves time.
    """
    socket = _Socket()
    handler = ScopeHandler(socket, server)
    task = asyncio.create_task(handler.run())
    try:
        await await_until(lambda: handler in server._scope_handlers)
        await socket.incoming.put(json.dumps(subscribe))
        await await_until(lambda: len(socket.text) == 1)
        if isinstance(pcm, tuple):
            tap = server._audio_broadcaster.taps(STAGE_RX_POST_DSP)
            async with VirtualClock.on_running_loop() as clock:
                for chunk in pcm:
                    tap.feed(chunk)
                    await clock.elapse(0.06)
            # First 16384 chunk at decimation 25 (window 163, first_end 167, period 64, 648 outputs) completes 8 windows (due 167..615); each later 1600-sample hop is 64 outputs = 1 window, and the hub pacer delivers the first chunk's immediate + paced latest (2) plus 1 per later chunk, so binary = len(chunks) + 1.
            assert len(socket.binary) == len(pcm) + 1
        else:
            async with VirtualClock.on_running_loop():
                server._audio_broadcaster.taps(STAGE_RX_POST_DSP).feed(pcm)
                await await_until(lambda: len(socket.binary) == 1)
        return [json.loads(text) for text in socket.text], socket.binary[-1]
    finally:
        await socket.incoming.put(None)
        await task


async def _replay() -> tuple[list[dict], bytes]:
    server = WebServer(
        _RelayRadio(sample_rate=SAMPLE_RATE), WebConfig(radio_model="ic7300")
    )
    assert server._audio_scope_source is not None
    _seed_audio_facts(server, mode="USB", frequency=TUNED_HZ, width=FILTER_HZ)
    return await _record(server, SUBSCRIBE, _tone_pcm(TONE_HZ))


async def test_passband_replay_fixture_is_what_the_real_server_sends() -> None:
    messages, frame = await _replay()
    document = {
        "case": {
            "tunedHz": TUNED_HZ,
            "mode": "USB",
            "filterWidthHz": FILTER_HZ,
            "toneHz": TONE_HZ,
            "sampleRateHz": SAMPLE_RATE,
            "subscribe": SUBSCRIBE,
        },
        "messages": messages,
    }
    if os.environ.get("RIGPLANE_UPDATE_AUDIO_PASSBAND_REPLAY") == "1":
        FIXTURES.mkdir(parents=True, exist_ok=True)
        CASE.write_text(json.dumps(document, indent=2) + "\n")
        FRAME.write_bytes(frame)
        return
    assert document == json.loads(CASE.read_text())
    assert frame == FRAME.read_bytes()


RTTY_CASE = FIXTURES / "rtty-pair.json"
RTTY_FRAME = FIXTURES / "rtty-pair.bin"


async def test_rtty_pair_replay_fixture_is_what_the_real_server_sends() -> None:
    """MOR-5865 R7: the sidebar's RTTY frame — the documented pair, 800 columns.

    The browser shows audio 0..4 kHz of this whole-range frame on a 184-px
    canvas (``audioScopeDisplayWindow``); the frontend replay
    (``audio-scope-display-window.test.ts``) asserts two peaks and a valley
    between them. Regenerated with the same ``RIGPLANE_UPDATE_AUDIO_PASSBAND_REPLAY``.
    """
    server = WebServer(
        _RelayRadio(sample_rate=SAMPLE_RATE), WebConfig(radio_model="ic7300")
    )
    _seed_audio_facts(server, mode="RTTY", frequency=TUNED_HZ, width=250)
    subscribe = {**EXT_SUBSCRIBE, "width": SIDEBAR_COLUMNS}
    messages, frame = await _record(server, subscribe, _tone_pcm(2125, 2295))
    document = {
        "case": {
            "tunedHz": TUNED_HZ,
            "mode": "RTTY",
            "filterWidthHz": 250,
            "tonesHz": [2125, 2295],
            "sampleRateHz": SAMPLE_RATE,
            "subscribe": subscribe,
        },
        "messages": messages,
    }
    if os.environ.get("RIGPLANE_UPDATE_AUDIO_PASSBAND_REPLAY") == "1":
        RTTY_CASE.write_text(json.dumps(document, indent=2) + "\n")
        RTTY_FRAME.write_bytes(frame)
        return
    assert document == json.loads(RTTY_CASE.read_text())
    assert frame == RTTY_FRAME.read_bytes()
    # The data is never cropped to what the canvas shows: the whole audio range.
    decoded = decode_scope_frame_v2(frame)
    assert decoded.pixels is not None and decoded.width == SIDEBAR_COLUMNS
    assert decoded.view_end_hz - decoded.view_start_hz == 24000


async def test_full_range_grant_keeps_every_audio_tone_in_place() -> None:
    """The acceptance the browser replay renders: the whole range, tone in place.

    The browser negotiates the extension area (`features: ["ext"]`), so the
    frame carries the axis it was produced with (MOR-5865).
    """
    server = WebServer(
        _RelayRadio(sample_rate=SAMPLE_RATE), WebConfig(radio_model="ic7300")
    )
    _seed_audio_facts(server, mode="USB", frequency=TUNED_HZ, width=FILTER_HZ)
    messages, wire = await _record(server, EXT_SUBSCRIBE, _tone_pcm(TONE_HZ))
    grants = [message for message in messages if message["type"] == "granted"]
    final = grants[-1]
    assert final["view"] == FULL_RANGE
    frame = decode_scope_frame_v2(wire)
    assert frame.pixels is not None and frame.width == final["width"] == len(
        frame.pixels
    )
    span = frame.view_end_hz - frame.view_start_hz
    peak = int(np.argmax(np.frombuffer(frame.pixels, dtype=np.uint8)))
    peak_hz = frame.view_start_hz + (peak + 0.5) * span / frame.width - TUNED_HZ
    assert abs(peak_hz - TONE_HZ) <= 2 * span / frame.width
    # MOR-5865: the frame carries the axis it was produced with.
    assert frame.audio_axis is not None
    assert (frame.audio_axis.carrier_hz, frame.audio_axis.lower) == (
        TUNED_HZ,
        False,
    )


def _tone_peaks(pixels: bytes, low: float, high: float, count: int) -> list[float]:
    """The audio Hz of the `count` strongest separate peaks of a frame."""
    columns = np.frombuffer(pixels, dtype=np.uint8)
    span = (high - low) / len(columns)
    peaks = []
    order = np.argsort(columns)[::-1]
    for index in order:
        if all(abs(int(index) - other) > 4 for other in peaks):
            peaks.append(int(index))
        if len(peaks) == count:
            break
    return sorted(low + (index + 0.5) * span for index in peaks)


@pytest.mark.parametrize(
    "mode,width,pitch,tone",
    [("CW", 500, 600, 600), ("CW-R", 500, 600, 600), ("CW-U", 500, 700, 700)],
)
async def test_cw_tone_at_the_pitch_is_kept_whatever_the_side(
    mode, width, pitch, tone
) -> None:
    """MOR-5865 R3: the window is the pitch plus the filter and its margin.

    The side of a plain CW name is not observed, so nothing is mirrored: the
    audio window is the same for `CW`, `CW-R` and `CW-U`, and the station on
    the pitch sits in its middle.
    """
    server = WebServer(
        _RelayRadio(sample_rate=SAMPLE_RATE), WebConfig(radio_model="ic705")
    )
    _seed_audio_facts(server, mode=mode, frequency=TUNED_HZ, width=width)
    _observe(server, FieldPath.global_("operator_controls", "cw_pitch"), pitch)
    half = width * 0.625
    messages, wire = await _record(
        server,
        {**SUBSCRIBE, "view": {"follow": "vfo", "spanHz": 2 * half}},
        _tone_pcm(tone),
    )
    grant = [message for message in messages if message["type"] == "granted"][-1]
    assert grant["view"] == {
        "startHz": TUNED_HZ - half,
        "endHz": TUNED_HZ + half,
    }
    frame = decode_scope_frame_v2(wire)
    assert frame.pixels is not None
    span = frame.view_end_hz - frame.view_start_hz
    peak = int(np.argmax(np.frombuffer(frame.pixels, dtype=np.uint8)))
    audio_peak = pitch - half + (peak + 0.5) * span / frame.width
    # True bin at 85 ms: decimation 25, window round(1920 * 0.085) = 163 at 1920 Hz, so 1920/163 = 11.78 Hz; the peak can sit half a true bin off the tone.
    assert abs(audio_peak - tone) <= 1920 / 163 / 2


@pytest.mark.timeout(15)
async def test_narrow_cw_tone_contrast_on_the_wire() -> None:
    pitch = 600
    server = WebServer(
        _RelayRadio(sample_rate=SAMPLE_RATE), WebConfig(radio_model="ic705")
    )
    _seed_audio_facts(server, mode="CW", frequency=TUNED_HZ, width=500)
    _observe(server, FieldPath.global_("operator_controls", "cw_pitch"), pitch)
    subscribe = {**EXT_SUBSCRIBE, "view": {"follow": "vfo", "spanHz": 625}}

    # The qualified CW analyzer needs its FIR history before the first
    # frame; subsequent chunks advance at the 30 fps cadence (hop 1600).
    fft_size = 16384
    hop = SAMPLE_RATE // 30
    count = fft_size + 39 * hop
    rng = np.random.default_rng(5910)
    frequencies = np.fft.rfftfreq(count, 1 / SAMPLE_RATE)
    spectrum = np.fft.rfft(rng.standard_normal(count))
    spectrum[(frequencies < 350) | (frequencies > 850)] *= 10 ** (-45 / 20)
    noise = np.fft.irfft(spectrum, n=count)
    noise *= 400 / np.std(noise)
    cycle = np.frombuffer(_tone_pcm(pitch), dtype="<i2")[: SAMPLE_RATE // pitch]
    tone = np.resize(cycle, count) * (400 * 10 ** (15 / 20) / np.std(cycle))
    pcm = np.rint(tone + noise).astype("<i2")
    chunks = (pcm[:fft_size].tobytes(),) + tuple(
        pcm[start : start + hop].tobytes() for start in range(fft_size, count, hop)
    )

    _, wire = await _record(server, subscribe, chunks)
    frame = decode_scope_frame_v2(wire)
    # 47 spectra (8 from the first chunk + 1 per 1600-sample hop, see _record) each count twice in hub seq: native + render, so the last render is seq 2 * 47.
    assert frame.pixels is not None and frame.seq == 2 * 47
    assert (frame.view_start_hz, frame.view_end_hz) == (
        TUNED_HZ - 312.5,
        TUNED_HZ + 312.5,
    )
    columns = np.frombuffer(frame.pixels, dtype=np.uint8)
    tone_column = frame.width // 2
    noise_px = float(np.median(np.delete(columns, tone_column)))
    contrast_px = int(columns[tone_column]) - noise_px
    # The 30th percentile within 287.5..912.5 Hz samples the band noise.
    # Over 50..3500 Hz it lands in the quiet skirt, lifting the median
    # noise well up the 160-pixel scale and leaving little room for the tone.
    assert contrast_px >= 80 and noise_px <= 75, (contrast_px, noise_px)
    (peak,) = _tone_peaks(frame.pixels, 287.5, 912.5, 1)
    assert abs(peak - pitch) <= 2 * SAMPLE_RATE / fft_size


@pytest.mark.parametrize("mode", ["USB", "LSB"])
@pytest.mark.parametrize("tone", [2600, 1000])
async def test_ssb_tone_above_the_filter_width_is_kept(mode: str, tone: int) -> None:
    """MOR-5865 R2: no low/high cuts in the state, so nothing is cropped.

    The IC-705's 2.4 kHz filter spans 300..2700 Hz; a 2600 Hz tone is in it
    and the old 0..BW crop threw it away on both sidebands.
    """
    server = WebServer(
        _RelayRadio(sample_rate=SAMPLE_RATE), WebConfig(radio_model="ic705")
    )
    _seed_audio_facts(server, mode=mode, frequency=TUNED_HZ, width=2400)
    messages, wire = await _record(server, SUBSCRIBE, _tone_pcm(tone))
    grant = [message for message in messages if message["type"] == "granted"][-1]
    lower = mode == "LSB"
    # The view is the audio range itself: no granted column outside the audio.
    assert grant["view"] == {
        "startHz": TUNED_HZ + (-24000 if lower else 0),
        "endHz": TUNED_HZ + (0 if lower else 24000),
    }
    assert grant["coverage"] == {
        "startHz": TUNED_HZ + (-24000 if lower else 0),
        "endHz": TUNED_HZ + (0 if lower else 24000),
    }
    frame = decode_scope_frame_v2(wire)
    assert frame.pixels is not None
    columns = len(frame.pixels)
    peak = int(np.argmax(np.frombuffer(frame.pixels, dtype=np.uint8)))
    # A column's place in the view is its RF offset from the dial; on LSB the
    # audio is that offset mirrored.
    span = frame.view_end_hz - frame.view_start_hz
    rf_offset = frame.view_start_hz - TUNED_HZ + (peak + 0.5) * span / columns
    audio_peak = -rf_offset if lower else rf_offset
    assert abs(audio_peak - tone) <= 2 * span / columns


# MOR-5865: what a 184-px sidebar asks for. Over the whole 24 kHz audio range
# two tones 170 Hz apart are 1.3 px apart on that canvas, so the browser never
# requests fewer columns than `AUDIO_FFT_MIN_COLUMNS` (`scope-view.ts`); the
# frame keeps a valley between the two and the canvas shows what it can.
SIDEBAR_PX = 184
SIDEBAR_COLUMNS = 800


@pytest.mark.parametrize("width", [250, 500])
async def test_rtty_keeps_mark_and_space_over_the_whole_range(width: int) -> None:
    """MOR-5865 R4: the documented pair is a default, never a zoom.

    The browser asks for the whole audio range at the sidebar's columns. The
    IC-7300's 2125/2295 Hz pair is where its audio frequencies are, with a
    valley between the two.
    """
    server = WebServer(
        _RelayRadio(sample_rate=SAMPLE_RATE), WebConfig(radio_model="ic7300")
    )
    _seed_audio_facts(server, mode="RTTY", frequency=TUNED_HZ, width=width)
    messages, wire = await _record(
        server,
        {**EXT_SUBSCRIBE, "width": SIDEBAR_COLUMNS},
        _tone_pcm(2125, 2295),
    )
    grant = [message for message in messages if message["type"] == "granted"][-1]
    # Dial-relative RF: the dial shows the mark tone (2125 Hz). The view is
    # the whole audio range, never a window around the documented pair.
    assert (
        grant["view"]
        == grant["coverage"]
        == {
            "startHz": TUNED_HZ - 2125,
            "endHz": TUNED_HZ + 21875,
        }
    )
    frame = decode_scope_frame_v2(wire)
    assert frame.pixels is not None and frame.width == SIDEBAR_COLUMNS
    columns = np.frombuffer(frame.pixels, dtype=np.uint8)
    # The view starts at audio 0 Hz (the dial less the mark tone).
    column_hz = 24000 / len(columns)
    # The hub max-hold resamples the whole-range bins to the requested
    # columns: each tone is a run of columns at the ceiling, with a valley
    # between the two.
    runs: list[list[int]] = []
    for index in np.flatnonzero(columns == columns.max()):
        if runs and index - runs[-1][1] <= 1:
            runs[-1][1] = int(index)
        else:
            runs.append([int(index), int(index)])
    assert len(runs) == 2, runs
    # At least one column lies between the two tones, and between them the
    # trace falls well below the ceiling: a valley, not one merged bump.
    assert runs[1][0] - runs[0][1] >= 2, runs
    valley = int(columns[runs[0][1] + 1 : runs[1][0]].min())
    assert valley <= int(columns.max()) - 40, (valley, int(columns.max()))
    for (first, last), tone in zip(runs, (2125, 2295), strict=True):
        centre = (first + last + 1) / 2 * column_hz
        assert abs(centre - tone) <= ((last - first) / 2 + 2) * column_hz


@pytest.mark.parametrize("tones", [(1275, 1445), (1615, 1785)])
async def test_rtty_keeps_another_mark_tone_in_the_whole_range(tones) -> None:
    """MOR-5865: an operator's 1275 Hz mark is not the documented pair.

    Nothing crops it away: the whole audio range is in the frame, and both
    of their tones are where their audio frequencies are.
    """
    server = WebServer(
        _RelayRadio(sample_rate=SAMPLE_RATE), WebConfig(radio_model="ic7300")
    )
    _seed_audio_facts(server, mode="RTTY", frequency=TUNED_HZ, width=250)
    messages, wire = await _record(server, SUBSCRIBE, _tone_pcm(*tones))
    grant = [message for message in messages if message["type"] == "granted"][-1]
    # A span as wide as the coverage is the coverage itself.
    assert grant["view"] == {"startHz": TUNED_HZ - 2125, "endHz": TUNED_HZ + 21875}
    frame = decode_scope_frame_v2(wire)
    assert frame.pixels is not None
    peaks = _tone_peaks(frame.pixels, 0, 24000, 2)
    column_hz = 24000 / len(frame.pixels)
    assert all(
        abs(peak - tone) <= 2 * column_hz
        for peak, tone in zip(peaks, tones, strict=True)
    ), peaks


async def test_stereo_pcm_selects_main_before_the_fft() -> None:
    """MOR-5865: the IC-7610 prefers stereo PCM and MAIN is the left channel.

    Interleaved samples read as mono landed 2125/2295 Hz near 1062/1147 Hz.
    The tones ride MAIN (left) with a silent SUB (right), through the
    broadcaster's relay loop into the binary frame.
    """
    from rigplane.audio.lan_stream import AudioPacket
    from rigplane.types import AudioCodec

    server = WebServer(
        _RelayRadio(codec=AudioCodec.PCM_2CH_16BIT, sample_rate=SAMPLE_RATE),
        WebConfig(radio_model="ic7610"),
    )
    _seed_audio_facts(server, mode="RTTY", frequency=TUNED_HZ, width=250)
    socket = _Socket()
    handler = ScopeHandler(socket, server)
    task = asyncio.create_task(handler.run())
    try:
        await await_until(lambda: handler in server._scope_handlers)
        await socket.incoming.put(json.dumps(SUBSCRIBE))
        await await_until(lambda: len(socket.text) == 1)
        broadcaster = server._audio_broadcaster
        assert broadcaster._channels == 2
        async with VirtualClock.on_running_loop():
            broadcaster._radio.audio_bus._on_opus_packet(
                AudioPacket(ident=0x80, send_seq=1, data=_stereo_pcm((2125, 2295)))
            )
            await await_until(lambda: len(socket.binary) == 1)
    finally:
        await socket.incoming.put(None)
        await task
    frame = decode_scope_frame_v2(socket.binary[0])
    assert frame.pixels is not None
    peaks = _tone_peaks(frame.pixels, 0, 24000, 2)
    column_hz = 24000 / len(frame.pixels)
    assert all(
        abs(peak - tone) <= 2 * column_hz
        for peak, tone in zip(peaks, (2125, 2295), strict=True)
    ), peaks


@pytest.mark.parametrize("mode", ["RTTY", "RTTY-R"])
async def test_rtty_without_documented_tones_crops_and_marks_nothing(mode: str) -> None:
    """The IC-705 profile documents no tones: the whole range, no guessed pair."""
    from pathlib import Path

    from rigplane.profiles.rig_loader import load_rig

    rigs = Path(__file__).resolve().parents[1] / "rigs"
    assert load_rig(rigs / "ic705.toml").rtty_tones is None
    server = WebServer(
        _RelayRadio(sample_rate=SAMPLE_RATE), WebConfig(radio_model="ic705")
    )
    _seed_audio_facts(server, mode=mode, frequency=TUNED_HZ, width=500)
    messages, wire = await _record(server, SUBSCRIBE, _tone_pcm(2125, 2295))
    grant = [message for message in messages if message["type"] == "granted"][-1]
    assert grant["view"] == FULL_RANGE
    assert grant["coverage"] == {"startHz": TUNED_HZ, "endHz": TUNED_HZ + 24000}
    frame = decode_scope_frame_v2(wire)
    assert frame.pixels is not None
    columns = len(frame.pixels)
    peak = int(np.argmax(np.frombuffer(frame.pixels, dtype=np.uint8)))
    # At 30 Hz a column over the whole range the pair is one bump: it must
    # still be where the tones are, not in a crop around the dial.
    audio_peak = (peak + 0.5) * 24000 / columns
    assert 2125 - 120 <= audio_peak <= 2295 + 120


@pytest.mark.parametrize("mode", ["AM", "FM"])
async def test_double_sideband_modes_show_the_whole_audio_range(mode: str) -> None:
    """MOR-5865 R5: an IF filter width is never the displayed audio range."""
    server = WebServer(
        _RelayRadio(sample_rate=SAMPLE_RATE), WebConfig(radio_model="ic705")
    )
    _seed_audio_facts(server, mode=mode, frequency=TUNED_HZ, width=9000)
    messages, wire = await _record(server, SYMMETRIC_SUBSCRIBE, _tone_pcm(5000))
    grant = [message for message in messages if message["type"] == "granted"][-1]
    assert grant["view"] == {"startHz": TUNED_HZ - 24000.0, "endHz": TUNED_HZ + 24000.0}
    assert grant["coverage"] == {
        "startHz": TUNED_HZ - 24000,
        "endHz": TUNED_HZ + 24000,
    }
    frame = decode_scope_frame_v2(wire)
    assert frame.pixels is not None
    level = np.frombuffer(frame.pixels, dtype=np.uint8)
    column_hz = 48000 / len(level)
    # A symmetric frame mirrors a real audio tone about 0 Hz: both images sit
    # at their own frequency and carry the frame's maximum. (The maximum is
    # not unique — a strong tone saturates the level scale — so the peak is
    # looked for at the tone's place, not as the first saturated column.)
    ceiling = int(level.max())
    assert ceiling > 0
    for hz in (5000, -5000):
        column = int((hz + 24000) / column_hz)
        assert level[max(0, column - 2) : column + 3].max() == ceiling, hz


@pytest.mark.parametrize(
    "mode,width,pitch,window",
    [("CW", 500, 600, (-312.5, 312.5)), ("USB", 2400, None, (0, 24000))],
)
async def test_the_fft_window_is_the_primary_receivers_whatever_is_active(
    mode, width, pitch, window
) -> None:
    """MOR-5865 R6: the FFT tap follows the primary receiver, as the browser does.

    A SUB receiver with its own frequency, mode and width moves nothing.
    """
    server = WebServer(
        _RelayRadio(sample_rate=SAMPLE_RATE), WebConfig(radio_model="ic7610")
    )
    _seed_audio_facts(server, mode=mode, frequency=TUNED_HZ, width=width)
    if pitch is not None:
        _observe(server, FieldPath.global_("operator_controls", "cw_pitch"), pitch)
    _seed_audio_facts(
        server, receiver="sub", mode="LSB", frequency=TUNED_HZ + 100_000, width=3000
    )
    facts = server._audio_scope_tap.facts()
    assert facts.tuned_hz == TUNED_HZ
    assert facts.sideband == "upper"
    assert (facts.low_offset_hz, facts.high_offset_hz) == window


async def test_sided_cw_without_a_reported_width_keeps_its_side_and_pitch() -> None:
    """MOR-5865: `CW-L` with a known pitch and no filter width is still sided.

    The frame is the whole audio range on the lower sideband, and a station
    on the pitch sits at its audio frequency, not at a null mapping.
    """
    server = WebServer(
        _RelayRadio(sample_rate=SAMPLE_RATE), WebConfig(radio_model="ic705")
    )
    _seed_audio_facts(server, mode="CW-L", frequency=TUNED_HZ, width=None)
    _observe(server, FieldPath.global_("operator_controls", "cw_pitch"), 600)
    facts = server._audio_scope_tap.facts()
    assert facts.sideband == "lower"
    assert (facts.low_offset_hz, facts.high_offset_hz) == (-24000, 0)
    assert facts.carrier_offset_hz == 0
    messages, wire = await _record(server, SUBSCRIBE, _tone_pcm(600))
    grant = [message for message in messages if message["type"] == "granted"][-1]
    assert grant["view"] == {"startHz": TUNED_HZ - 24000, "endHz": TUNED_HZ}
    frame = decode_scope_frame_v2(wire)
    assert frame.pixels is not None
    columns = len(frame.pixels)
    peak = int(np.argmax(np.frombuffer(frame.pixels, dtype=np.uint8)))
    span = frame.view_end_hz - frame.view_start_hz
    audio_peak = -(frame.view_start_hz - TUNED_HZ + (peak + 0.5) * span / columns)
    assert abs(audio_peak - 600) <= 2 * span / columns


async def test_cw_tone_at_the_pitch_is_centred_in_the_follow_window() -> None:
    """MOR-5865, the owner's case: Icom CW, pitch 600 Hz, filter 500 Hz.

    The browser asks for a follow view 1.25x the filter width (625 Hz). The
    plain CW modes used to keep a dial-centred crop, so that window held the
    audio around the dial (nothing of the signal). The passband is the audio
    around the pitch, 350..850 Hz, and a station on the pitch sits in the
    middle of the window.
    """
    from rigplane.core.state_pipeline_contracts import (
        FieldPath,
        Observation,
        SourceMetadata,
    )

    server = WebServer(
        _RelayRadio(sample_rate=SAMPLE_RATE), WebConfig(radio_model="ic705")
    )
    assert server._audio_scope_source is not None
    _seed_audio_facts(server, mode="CW", frequency=TUNED_HZ, width=500)
    server.command_state_store.apply_current(
        Observation(
            path=FieldPath.global_("operator_controls", "cw_pitch"),
            value=600,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=0,
        )
    )
    socket = _Socket()
    handler = ScopeHandler(socket, server)
    task = asyncio.create_task(handler.run())
    pitch_hz = 600
    pcm = (
        (8000 * np.sin(2 * np.pi * pitch_hz * np.arange(16384) / SAMPLE_RATE))
        .astype("<i2")
        .tobytes()
    )
    try:
        await await_until(lambda: handler in server._scope_handlers)
        subscribe = {**SUBSCRIBE, "view": {"follow": "vfo", "spanHz": 625}}
        await socket.incoming.put(json.dumps(subscribe))
        await await_until(lambda: len(socket.text) == 1)
        async with VirtualClock.on_running_loop():
            server._audio_broadcaster.taps(STAGE_RX_POST_DSP).feed(pcm)
            await await_until(lambda: len(socket.binary) == 1)
    finally:
        await socket.incoming.put(None)
        await task
    messages = [json.loads(text) for text in socket.text]
    grant = [message for message in messages if message["type"] == "granted"][-1]
    assert grant["view"] == {"startHz": 14_099_687.5, "endHz": 14_100_312.5}
    frame = decode_scope_frame_v2(socket.binary[0])
    assert frame.pixels is not None
    peak = int(np.argmax(np.frombuffer(frame.pixels, dtype=np.uint8)))
    # The window is the passband plus a 78 Hz margin per side: audio 287.5..912.5.
    audio_peak = 287.5 + (peak + 0.5) * 625 / frame.width
    # True bin at 85 ms: decimation 25, window round(1920 * 0.085) = 163 at 1920 Hz, so 1920/163 = 11.78 Hz; the peak can sit half a true bin off the tone.
    assert abs(audio_peak - pitch_hz) <= 1920 / 163 / 2


async def test_retune_moves_the_follow_window_without_a_new_subscription() -> None:
    """The browser never re-subscribes while tuning: the source re-anchors."""
    server = WebServer(
        _RelayRadio(sample_rate=SAMPLE_RATE), WebConfig(radio_model="ic7300")
    )
    _seed_audio_facts(server, mode="USB", frequency=TUNED_HZ, width=FILTER_HZ)
    socket = _Socket()
    handler = ScopeHandler(socket, server)
    task = asyncio.create_task(handler.run())
    pcm = (
        (8000 * np.sin(2 * np.pi * TONE_HZ * np.arange(8192) / SAMPLE_RATE))
        .astype("<i2")
        .tobytes()
    )
    try:
        await await_until(lambda: handler in server._scope_handlers)
        await socket.incoming.put(json.dumps(SUBSCRIBE))
        await await_until(lambda: len(socket.text) == 1)
        async with VirtualClock.on_running_loop() as clock:
            server._audio_broadcaster.taps(STAGE_RX_POST_DSP).feed(pcm)
            await await_until(lambda: len(socket.binary) == 1)
            _seed_audio_facts(
                server, mode="USB", frequency=TUNED_HZ + 5000, width=FILTER_HZ
            )
            server._audio_broadcaster.taps(STAGE_RX_POST_DSP).feed(pcm)
            await clock.elapse(0.06)
            await await_until(lambda: len(socket.binary) == 2)
            first, second = (decode_scope_frame_v2(wire) for wire in socket.binary)
            assert (first.view_start_hz, first.view_end_hz) == (14_100_000, 14_124_000)
            assert (second.view_start_hz, second.view_end_hz) == (
                14_105_000,
                14_129_000,
            )
    finally:
        await socket.incoming.put(None)
        await task
