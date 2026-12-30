"""What a remote transmission sounds like at the radio's codec (MOR-5849).

A remote operator hears a periodic crackle on the transmitted audio. This
module sends a pure tone through the station's real transmit path — the web
audio handler, the session lease, ``UsbAudioDriver`` and the PortAudio output
ring with its device callback — and looks for breaks in the tone the device
was given.

Time is virtual: frame arrivals and device callbacks are events on one
sorted timeline, so clock drift, jitter, loss and stalls are exact and no
sound device or sleep is involved. Only the PortAudio module is a double.

The detector uses the one property a sampled sine has whatever its phase:
``y[n-1] + y[n+1] == 2 cos(w) y[n]``. A gap, a splice, a repeated or a
missing sample breaks it; a clean tone keeps it within rounding.
"""

from __future__ import annotations

import heapq
import random
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import numpy as np
import pytest

from rigplane.audio.backend import (
    AudioDeviceId,
    AudioDeviceInfo,
    PortAudioBackend,
    TxOutputHealth,
    TxStreamHealth,
)
from rigplane.audio.bus import AudioBus
from rigplane.audio.session import AudioSession
from rigplane.audio.usb_driver import UsbAudioDriver
from rigplane.core.types import AudioCodec
from rigplane.web.handlers import AudioHandler
from rigplane.web.handlers.audio import AudioBroadcaster
from rigplane.web.protocol import AUDIO_CODEC_PCM16, MSG_TYPE_AUDIO_TX

RATE = 48_000
FRAME = 960  # the browser's 20 ms frame
FRAME_S = FRAME / RATE
AMPLITUDE = 12_000.0
# Not a multiple of 50 Hz: a whole number of cycles per 20 ms frame would
# hide a lost frame from any detector.
TONE_HZ = 1_517.0
FT8_S = 13.0
NETWORK_S = 0.030

_CODEC = AudioDeviceInfo(
    id=AudioDeviceId(0),
    name="USB Audio CODEC",
    input_channels=0,
    output_channels=1,
    default_samplerate=RATE,
)
_CAPTURE = AudioDeviceInfo(
    id=AudioDeviceId(1),
    name="USB Audio CODEC capture",
    input_channels=1,
    output_channels=0,
    default_samplerate=RATE,
)


class _FakeSd:
    """The PortAudio module: keeps the callback the stream registers."""

    def __init__(self) -> None:
        self.outputs: list[dict[str, Any]] = []
        module = self

        class OutputStream:
            def __init__(self, **kwargs: Any) -> None:
                module.outputs.append(kwargs)

            def start(self) -> None: ...

            def stop(self) -> None: ...

            def close(self) -> None: ...

        self.OutputStream = OutputStream


class _CodecBackend(PortAudioBackend):
    """The real PortAudio backend with a fixed device list and rates."""

    def __init__(self, sd: _FakeSd, rates: Iterable[int]) -> None:
        super().__init__(dependency_loader=lambda: (sd, np))
        self._rates = frozenset(rates)

    def list_devices(self) -> list[AudioDeviceInfo]:
        return [_CODEC, _CAPTURE]

    def check_sample_rate(
        self, device: AudioDeviceId, sample_rate: int, *, direction: str
    ) -> bool:
        return sample_rate in self._rates


class _UsbRadio:
    """A radio whose transmit leg is the real ``UsbAudioDriver``, wired as
    the USB backends wire theirs."""

    capabilities = {"audio", "tx"}
    backend_id = "rigplane"
    has_usb_audio = True
    audio_sample_rate = RATE
    audio_tx_codec = AudioCodec.PCM_1CH_16BIT
    audio_setup_order = "rx_first"

    def __init__(self, rates: Iterable[int]) -> None:
        self.sd = _FakeSd()
        self.audio_bus = AudioBus(self)
        self.driver = UsbAudioDriver(
            rx_device=_CAPTURE.name,
            tx_device=_CODEC.name,
            backend=_CodecBackend(self.sd, rates),
        )
        self.audio_session = AudioSession(self)

    @property
    def tx_output_health(self) -> tuple[TxOutputHealth, ...]:
        return self.driver.tx_write_health

    async def start_rx(self, callback: Any) -> None: ...

    async def stop_rx(self) -> None: ...

    async def start_tx(self) -> None:
        await self.driver.start_tx(sample_rate=RATE, channels=1, frame_ms=20)

    async def push_tx(self, audio_data: bytes) -> None:
        await self.driver._push_tx_pcm(audio_data)

    async def stop_tx(self) -> None:
        await self.driver.stop_tx()


class _Ws:
    async def send_text(self, text: str) -> None: ...


@dataclass(frozen=True)
class Arrival:
    at: float
    seq: int


@dataclass(frozen=True)
class Result:
    breaks: list[float]  # seconds of device time, one per audible break
    gap_ms: float  # silence inside the tone
    facts: Any  # what the support report keeps
    health: TxStreamHealth
    fill_ms: list[float]  # ring fill before each callback
    max_step: float  # largest sample-to-sample step over the middle 80%

    @property
    def periods(self) -> list[float]:
        return [round(b - a, 3) for a, b in zip(self.breaks, self.breaks[1:])]


def _tone(seq: int) -> bytes:
    n = np.arange(FRAME, dtype=np.float64) + seq * FRAME
    wave = AMPLITUDE * np.sin(2 * np.pi * TONE_HZ * n / RATE)
    return np.rint(wave).astype("<i2").tobytes()


def _packet(seq: int) -> bytes:
    header = bytes([MSG_TYPE_AUDIO_TX, AUDIO_CODEC_PCM16, seq & 0xFF, seq >> 8 & 0xFF])
    return header + bytes([RATE // 100 & 0xFF, RATE // 100 >> 8, 1, 20]) + _tone(seq)


def arrivals(
    seconds: float,
    *,
    producer_ppm: float = 0.0,
    jitter_ms: float = 0.0,
    ordered: bool = False,
    group: int = 1,
    lost: Iterable[int] = (),
    stall_every_s: float = 0.0,
    stall_ms: float = 0.0,
    capture_block: int = FRAME,
    seed: int = 5849,
) -> list[Arrival]:
    """When each browser frame reaches the station.

    ``producer_ppm`` is how fast the operator's sound clock runs against
    true time. ``group`` frames travel together; a stall holds everything
    that would arrive inside it and lets it go at its end.
    ``capture_block`` is the page's processing block: a frame leaves when
    the block holding its last sample is complete.
    """
    rng = random.Random(seed)
    speed = 1.0 + producer_ppm * 1e-6
    gone = frozenset(lost)
    out: list[Arrival] = []
    newest = 0.0
    for seq in range(int(seconds / FRAME_S)):
        last = (seq // group + 1) * group * FRAME
        blocks = -(-last // capture_block)
        at = blocks * capture_block / RATE / speed + NETWORK_S
        at += rng.uniform(0.0, jitter_ms / 1000.0)
        if stall_every_s:
            into = at % stall_every_s
            if at > stall_every_s and into < stall_ms / 1000.0:
                at += stall_ms / 1000.0 - into
        if ordered:
            at = newest = max(at, newest)
        if seq not in gone:
            out.append(Arrival(at, seq))
    return sorted(out, key=lambda item: item.at)


def _breaks(played: np.ndarray, rate: int) -> tuple[list[float], float]:
    """Break times and the silence inside the tone, first to last sample."""
    sound = np.flatnonzero(np.abs(played) > 200)
    if not len(sound):
        return [], 0.0
    first, last = int(sound[0]) + 2, int(sound[-1]) - 2
    y = played[first:last].astype(np.float64)
    w = 2 * np.pi * TONE_HZ / RATE
    residual = np.abs(y[:-2] + y[2:] - 2 * np.cos(w) * y[1:-1])
    times: list[float] = []
    previous = -rate
    for hit in np.flatnonzero(residual > 400.0):
        # The two edges of one gap are one break to the ear.
        between = y[previous + 1 : hit]
        joined = hit - previous <= rate // 200 or not np.any(between[2:])
        if not joined:
            times.append(round((first + int(hit)) / rate, 3))
        previous = int(hit)
    silent = np.concatenate(([0], (y == 0).astype(np.int8), [0]))
    edges = np.flatnonzero(np.diff(silent))
    runs = edges[1::2] - edges[::2]
    return times, float(runs[runs >= 8].sum()) * 1000.0 / rate


async def transmit(
    frames: list[Arrival],
    *,
    device_ppm: float = 0.0,
    phase: float = 0.5,
    rates: Iterable[int] = (RATE,),
    lead_in_s: float = 0.0,
) -> Result:
    """Run one transmission; the device starts ``lead_in_s`` before the
    first frame arrives and stops with the last one."""
    radio = _UsbRadio(rates)
    broadcaster = AudioBroadcaster(None)
    handler = AudioHandler(_Ws(), radio, broadcaster)  # type: ignore[arg-type]
    await handler._handle_control({"type": "audio_start", "direction": "tx"})
    # The lease opens the stream at once when somebody listens to receive;
    # with nobody listening the first push does. Both give a running device.
    if not radio.driver.tx_running:
        await radio.start_tx()
    stream = radio.driver._tx_stream
    output = radio.sd.outputs[0]
    rate, block = output["samplerate"], output["blocksize"]
    step = block / rate / (1.0 + device_ppm * 1e-6)
    begin = frames[0].at - lead_in_s + phase * step
    end = frames[-1].at
    timeline = [(begin + k * step, 0, k) for k in range(int((end - begin) / step))]
    timeline += [(item.at, 1, item.seq) for item in frames]
    heapq.heapify(timeline)
    played: list[bytes] = []
    fill: list[float] = []
    while timeline:
        _at, kind, value = heapq.heappop(timeline)
        if kind:
            await handler._handle_tx_audio(_packet(value))
            continue
        fill.append(stream.write_health.buffered_audio_ms)
        out = bytearray(block * 2)
        output["callback"](out, block, None, None)
        played.append(bytes(out))
    health = stream.write_health
    await handler._handle_control({"type": "audio_stop", "direction": "tx"})
    played_arr = np.frombuffer(b"".join(played), dtype="<i2")
    breaks, gap_ms = _breaks(played_arr, rate)
    mid = played_arr[len(played_arr) // 10 : len(played_arr) * 9 // 10].astype(
        np.float64
    )
    max_step = float(np.abs(mid[1:] - mid[:-1]).max())
    return Result(breaks, gap_ms, broadcaster.last_tx_stream(), health, fill, max_step)


ROWS: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "ideal": ({}, {}),
    "lead-in 300 ms": ({}, {"lead_in_s": 0.3}),
    "jitter 20 unordered": ({"jitter_ms": 20}, {}),
    "jitter 50 unordered": ({"jitter_ms": 50}, {}),
    "jitter 100 unordered": ({"jitter_ms": 100}, {}),
    "jitter 20 ordered": ({"jitter_ms": 20, "ordered": True}, {}),
    "jitter 50 ordered": ({"jitter_ms": 50, "ordered": True}, {}),
    "jitter 100 ordered": ({"jitter_ms": 100, "ordered": True}, {}),
    "bursts of 5": ({"group": 5}, {}),
    "stall 60 ms every 2 s": ({"stall_every_s": 2.0, "stall_ms": 60}, {}),
    "one loss": ({"lost": [200]}, {}),
    "loss each 50th": ({"lost": range(49, 9999, 50)}, {}),
    "loss each 50th + stall": (
        {"lost": range(49, 9999, 50), "stall_every_s": 2.0, "stall_ms": 60},
        {},
    ),
    "page block 1024": ({"capture_block": 1024}, {}),
}
for _ppm in (20, 50, 100, 200, 1_000, 5_000, 10_000, 15_000):
    ROWS[f"device fast {_ppm} ppm"] = ({}, {"device_ppm": _ppm})
    ROWS[f"device slow {_ppm} ppm"] = ({}, {"device_ppm": -_ppm})
ROWS["page slow 15000 ppm"] = ({"producer_ppm": -15_000}, {})
ROWS["page fast 15000 ppm"] = ({"producer_ppm": 15_000}, {})


TONE_MAX_STEP = float(2 * AMPLITUDE * np.sin(np.pi * TONE_HZ / RATE))
# A hard splice steps by up to the full amplitude (12 000); a shaped one
# stays near the tone's own slope (~2 380) plus the 5 ms fade envelope.
STEP_BOUND = TONE_MAX_STEP * 1.5


async def test_lost_frame_means_silence_without_click() -> None:
    """(a) One lost 20 ms frame in the middle: nothing backfills it — the
    device has already played the hole as silence by the time the next
    real frame arrives, so a copy would only add latency. The pushed
    count equals the received count, the sequence still counts the gap,
    one callback starves, and the silence edges are faded, so the
    largest step stays near the tone's own slope."""
    r = await transmit(arrivals(5.0, lost=[100]))
    assert r.facts["seq_gaps"] == 1
    assert r.facts["frames_pushed"] == r.facts["frames_received"]
    assert r.health.callback_underrun_events >= 1
    assert r.max_step <= STEP_BOUND


async def test_late_frame_starves_one_callback_without_click() -> None:
    """(b) A 45 ms stall holds every frame past one device callback: the
    starved block is silence with faded edges, and the resumed audio fades
    back in. Nothing is lost, so the pushed count equals the received one."""
    r = await transmit(arrivals(5.0, stall_every_s=2.5, stall_ms=45))
    assert r.health.callback_underrun_events >= 1
    assert r.facts["seq_gaps"] == 0
    assert r.facts["frames_pushed"] == r.facts["frames_received"]
    assert r.max_step <= STEP_BOUND


async def test_overflow_drop_without_click() -> None:
    """(c) A producer 15% faster than the device outruns the 1 s ring, so
    the oldest queued frames are dropped mid-transmission — right after
    audio the device already played. Each drop skips whole 20 ms frames
    of the tone, which steps on the unfixed code; the fix fades the new
    head in from the played value, so the largest step stays near the
    tone's own slope. (Bursts alone cannot show this: a burst that lands
    on an empty ring drops audio nothing played yet, so the played output
    stays contiguous either way.)"""
    r = await transmit(arrivals(FT8_S, producer_ppm=150_000))
    assert r.health.enqueue_overrun_events >= 1
    assert r.facts["seq_gaps"] == 0
    assert r.max_step <= STEP_BOUND


@pytest.mark.parametrize("seconds", [FT8_S, 120.0])
@pytest.mark.parametrize("name", ROWS)
async def test_table(name: str, seconds: float, capsys) -> None:
    sent, device = ROWS[name]
    r = await transmit(arrivals(seconds, **sent), **device)
    f = r.facts
    with capsys.disabled():
        print(
            f"\nROW|{name}|{seconds:.0f}|breaks={len(r.breaks)}|gap_ms={r.gap_ms:.0f}"
            f"|first={r.breaks[:6]}|last={r.breaks[-3:]}"
            f"|per_med={np.median(r.periods) if r.periods else '-'}"
            f"|per_p10-90={np.percentile(r.periods, [10, 90]).round(2).tolist() if r.periods else '-'}"
            f"|und={f['output_underruns']}/{f['output_underrun_audio_ms']}"
            f"|gaps={f['seq_gaps']}|late={f['seq_reordered_or_duplicate']}"
            f"|ovr={r.health.enqueue_overrun_events}/{r.health.dropped_audio_ms:.0f}"
            f"|fill {r.fill_ms[0]:.0f}->{r.fill_ms[-1]:.0f} max {max(r.fill_ms):.0f}"
        )
