"""MOR-6368: PTT, TX sound and RX sound together, one scenario on three radios.

A client on the real WebSockets hears an RX marker the radio plays, keys the
radio, and streams a TX marker that must go on air. The same scenario runs on
an Icom LAN radio, an Icom USB radio and a Yaesu CAT radio; each simulator is
the one ``python -m rigplane_testkit.sim serve`` builds, and each Core radio
comes from ``create_radio``. USB audio is ``FakeAudioBackend``: no sound device
is opened.

"On air" means audio that arrived while the simulated radio itself was
transmitting. A command reply never counts as evidence.

NOT covered: how Core plays LAN RX audio when the computer is busy. The LAN RX
leg runs on a virtual clock from the start of the stream, and the marker waits
until Core's playout has stopped discarding frames. So this test stays green
when playout falls behind real time and discards frames that arrive after their
deadline, which was seen here on a loaded host: MOR-6520 (playout delay and
late-arrival discards). Core's RX silence watchdog is on that clock too.

FAKE RADIOS ONLY: nothing here can key a real radio.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import struct
import sys
import wave
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import pytest

# Make tests/ importable from tests/integration/.
sys.path.insert(0, str(Path(__file__).parent.parent))

pytestmark = pytest.mark.mock_integration

from rigplane.audio import usb_driver  # noqa: E402
from rigplane.audio.backend import (  # noqa: E402
    AudioDeviceId,
    AudioDeviceInfo,
    FakeAudioBackend,
    FakeRxStream,
    FakeTxStream,
)
from rigplane.audio.lan_stream import _RX_MAX_DELAY  # noqa: E402
from rigplane.backends.config import (  # noqa: E402
    BackendConfig,
    LanBackendConfig,
    SerialBackendConfig,
)
from rigplane.backends.factory import create_radio  # noqa: E402
from rigplane.runtime.managed_tx_config import ManagedTxTotConfigStore  # noqa: E402
from rigplane.runtime.tx_interlock import RfState, resolve_rf_state  # noqa: E402
from rigplane.testing.timing import (  # noqa: E402
    VirtualClock,
    await_until,
    await_until_released,
)
from rigplane.web.protocol import (  # noqa: E402
    AUDIO_CODEC_PCM16,
    AUDIO_HEADER_SIZE,
    MSG_TYPE_AUDIO_RX,
    MSG_TYPE_AUDIO_TX,
    encode_audio_frame,
)

from rigplane_testkit.audio_markers import (  # noqa: E402
    MarkerSpec,
    analyze_marker_pcm16,
    check_marker,
    render_marker_pcm16,
)
from rigplane_testkit.icom import MockIcomRadio  # noqa: E402
from rigplane_testkit.icom.rx_source import WavSource  # noqa: E402
from rigplane_testkit.serial import CivSerialFake  # noqa: E402
from rigplane_testkit.sim.__main__ import build_parser  # noqa: E402
from rigplane_testkit.sim.adapters.yaesu_cat import YaesuCatSerialFake  # noqa: E402
from rigplane_testkit.sim.serve import RadioBackend, build_stack  # noqa: E402

from integration.test_tx_under_fault_matrix import (  # noqa: E402
    _GATE_TIMEOUT_S,
    _LINK_FAULT_TOT_S,
    _serve_radio,
    _Stack,
    _tear_down_stack,
    _wait_ptt_observed,
    _WsKeyClient,
)
from test_web_server import _ws_recv_frame  # noqa: E402

# --- DIAGNOSTICS (scratch branch only) -------------------------------------
import time as _time  # noqa: E402

from rigplane.audio import bus as _bus  # noqa: E402
from rigplane.audio import lan_stream as _lan  # noqa: E402
from rigplane.audio.lan_stream import parse_audio_packet as _parse  # noqa: E402
from rigplane.web.handlers import audio as _webaudio  # noqa: E402

_TRACE: list[tuple[float, float, str, str]] = []
_SOUND: dict[str, set[int]] = {}
_T0 = [0.0]
_LAST: list[str] = []


def _log(stage: str, text: str) -> None:
    real = _time.monotonic() - _T0[0]  # real-time: trace stamps only
    _TRACE.append((asyncio.get_running_loop().time(), real, stage, text))


def _sound(stage: str, key: int, data: bytes) -> str:
    if any(data):
        _SOUND.setdefault(stage, set()).add(key)
        return "SOUND"
    return "quiet"


@pytest.fixture(autouse=True)
def _traced(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    _TRACE.clear()
    _SOUND.clear()
    _T0[0] = _time.monotonic()  # real-time: trace stamps only
    emit = MockIcomRadio._audio_emit_prebuilt

    def t_emit(self: Any, pkt: bytes, addr: Any, generation: int) -> None:
        p = _parse(pkt)
        _log("1 sim-sent", f"seq={p.send_seq} {_sound('1 sim-sent', p.send_seq, p.data)}")
        emit(self, pkt, addr, generation)

    monkeypatch.setattr(MockIcomRadio, "_audio_emit_prebuilt", t_emit)
    buf = _lan._RxPlayoutBuffer
    push, pop = buf.push, buf.pop

    def counters(b: Any) -> tuple[int, ...]:
        return (b.stale_count, b.gap_count, b.overrun_count, b.underrun_count, b.duplicate_count)

    def t_push(self: Any, packet: Any, now: float) -> None:
        before = counters(self)
        push(self, packet, now)
        after = counters(self)
        verdict = "buffered" if before == after else f"REFUSED stale/gap/over/under/dup/late {before}->{after}"
        _log("2 core-received", f"seq={packet.send_seq} {_sound('2 core-received', packet.send_seq, packet.data)} next={self._next_seq} pending={self.pending} delay={self.delay:.3f} {verdict}")

    def t_pop(self: Any, now: float) -> Any:
        before, seq, deadline = counters(self), self._next_seq, self.deadline
        held = self._buffer.get(seq)
        got = pop(self, now)
        after = counters(self)
        if got is None:
            what = "nothing"
        elif got.concealed:
            what = "CONCEALED (silence in place of the frame)"
        else:
            what = f"delivered seq={got.send_seq} {_sound('3 core-played', got.send_seq, got.data)}"
        arrived = "never" if held is None else f"{held.packet.received_at:.4f}"
        _log("3 core-playout", f"want={seq} deadline={deadline:.4f} now={now:.4f} late_by={now - deadline:.4f} arrived={arrived} delay={self.delay:.3f} pending={self.pending} -> {what} counters {before}->{after}")
        return got

    read = WavSource.read_burst

    def t_read(self: Any) -> bytes:
        burst = read(self)
        _log("0 sim-source", f"read burst ending at frame {self._pos} {'SOUND' if any(burst) else 'quiet'}")
        return burst

    monkeypatch.setattr(WavSource, "read_burst", t_read)
    import traceback

    for name in ("start_rx", "stop_rx"):
        real_fn = getattr(_lan.AudioStream, name)

        def t_life(self: Any, *a: Any, _fn: Any = real_fn, _name: str = name, **k: Any) -> Any:
            who = " < ".join(f"{f.name}:{f.lineno}" for f in reversed(traceback.extract_stack()[-8:-1]))
            _log("9 STREAM", f"{_name} by {who}")
            return _fn(self, *a, **k)

        monkeypatch.setattr(_lan.AudioStream, name, t_life)
    monkeypatch.setattr(buf, "push", t_push)
    monkeypatch.setattr(buf, "pop", t_pop)
    deliver = _bus.AudioSubscription.deliver

    def t_deliver(self: Any, packet: Any) -> None:
        before = self._dropped
        deliver(self, packet)
        if self._dropped != before:
            _log("4 core-bus", f"DROPPED oldest, queue full ({self._queue.maxsize})")

    monkeypatch.setattr(_bus.AudioSubscription, "deliver", t_deliver)
    enc = _webaudio.AudioBroadcaster._encode_client_rx_frame

    def t_enc(self: Any, client_id: int, pcm: bytes, frame_ms: int) -> Any:
        q = self._clients[client_id]
        full = " QUEUE FULL, oldest frame DROPPED" if q.full() else ""
        _log("5 web-queue", f"ws_seq={self._seq} {_sound('5 web-queue', self._seq, pcm)} qsize={q.qsize()}/{q.maxsize}{full}")
        return enc(self, client_id, pcm, frame_ms)

    monkeypatch.setattr(_webaudio.AudioBroadcaster, "_encode_client_rx_frame", t_enc)


def _dump_trace() -> None:
    print("SOUND FRAMES PER STAGE", {k: len(v) for k, v in sorted(_SOUND.items())})
    first = next((i for i, e in enumerate(_TRACE) if "SOUND" in e[3]), 0)
    last = max((i for i, e in enumerate(_TRACE) if "SOUND" in e[3]), default=0)
    print("columns: loop clock, real seconds since test start, stage, facts")
    print("last caught_up:", _LAST)
    for e in _TRACE:
        if e[2] in ("9 STREAM", "0 clock"):
            print("KEY", e)
    for loop_t, real_t, stage, text in _TRACE[max(0, first - 40) : last + 60] + _TRACE[-150:]:
        print(f"{loop_t:.4f} {real_t:.4f} {stage}: {text}")


# ``sim serve --radio`` ids.
_RADIOS = ("ic7610", "ic7300", "ftx1")

_LOGIN = {"username": "testuser", "password": "testpass"}
_FRAME_MS = 20
# How long one leg may wait for its real event before it counts as failed.
_PATIENCE_S = 8.0
# As many frames as Core's playout buffer can hold (``lan_stream._RX_MAX_DELAY``).
_PLAYOUT_FRAMES = int(_RX_MAX_DELAY * 1000) // _FRAME_MS + 2
# A socket reader ends with the rig, not on a quiet channel.
_READER_TIMEOUT_S = 120.0

# Different tones, so audio from one direction cannot pass for the other.
_RX_MARKER = MarkerSpec(freq_hz=700.0, duration_s=0.6, gaps=((0.24, 0.32),))
_TX_MARKER = MarkerSpec(freq_hz=1300.0, duration_s=0.6, gaps=((0.36, 0.42),))


def _frames(pcm: bytes, rate: int) -> list[bytes]:
    """Mono s16le cut into 20 ms frames."""
    size = rate * 2 * _FRAME_MS // 1000
    return [pcm[offset : offset + size] for offset in range(0, len(pcm), size)]


# ---------------------------------------------------------------------------
# The radio's audio side: over LAN, or a USB codec in the computer
# ---------------------------------------------------------------------------


class _RadioAudio(Protocol):
    clock: VirtualClock | None  # what the event loop runs on, if not real time

    def rx_leg(self) -> contextlib.AbstractAsyncContextManager[None]:
        """Around the RX leg, from before the client asks for RX audio."""

    def tick(self) -> None:
        """Let the radio's audio hardware run for one poll of a wait."""

    async def play_rx(self, pcm: bytes, rate: int) -> None:
        """The receiver hears ``pcm`` (mono s16le)."""

    def on_air(self) -> bytes:
        """TX audio that reached the radio while it was transmitting."""


class _LanAudio:
    """The Icom LAN simulator's own audio port."""

    def __init__(self, sim: MockIcomRadio, tmp_path: Path, *, deaf: bool) -> None:
        self._sim = sim
        self._deaf = deaf  # the radio streams on, without what it should hear
        self.clock: VirtualClock | None = None
        # Set by ``_rig``: Core's audio session, whether the client holds all RX
        # audio sent so far, and Core's playout buffer of the running stream.
        self.session: Any = None
        self.caught_up: Callable[[], bool] = lambda: True
        self.playout: Callable[[], Any] = lambda: None
        self._wav = tmp_path / "rx.wav"
        self._set_source(b"\x00\x00", 48_000)  # a quiet band, not the byte ramp

    def _set_source(self, pcm: bytes, rate: int) -> None:
        with wave.open(str(self._wav), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(rate)
            wav.writeframes(pcm)
        self._sim._rx_source = WavSource(self._wav)  # noqa: SLF001

    def tick(self) -> None:
        """Nothing to do: the simulator streams on the event loop."""

    @contextlib.asynccontextmanager
    async def rx_leg(self) -> AsyncIterator[None]:
        """One virtual clock for the simulator, Core's playout and Core's audio
        session: none skips audio because a busy host stalled the loop, and the
        session does not take the frames' virtual time stamps for old ones."""
        session, loop = self.session, asyncio.get_running_loop()
        real_clock = session._monotonic  # noqa: SLF001
        async with VirtualClock.on_running_loop() as self.clock:
            session._monotonic = self.clock  # noqa: SLF001
            _log("0 clock", "virtual clock INSTALLED")
            try:
                yield
            finally:
                self.clock = None
                _log("0 clock", "virtual clock about to be removed")
        if (playout := self.playout()) is not None:
            playout.clock = loop.time
        resumed_at = loop.time()
        await await_until(
            lambda: (session.bus.last_rx_frame_monotonic or 0.0) >= resumed_at,
            timeout=_GATE_TIMEOUT_S,
            description="RX audio to go on in real time",
        )
        session._monotonic = real_clock  # noqa: SLF001

    async def _stream(self, frames: int) -> None:
        assert self.clock is not None
        for _ in range(frames):
            await self.clock.elapse(_FRAME_MS / 1000)
            await await_until(
                self.caught_up,
                timeout=_GATE_TIMEOUT_S,
                interval=0.001,
                description="the client to receive the RX audio sent so far",
            )

    async def _playout_in_step(self) -> None:
        """Quiet RX audio until Core's playout has discarded nothing for as long
        as it can hold a frame (what this leaves uncovered: module docstring)."""
        for _ in range(10):
            playout = self.playout()
            assert playout is not None, "Core has no RX stream"
            assert playout.clock is self.clock, "RX started on another clock"
            before = playout.stale_count, playout.gap_count, playout.overrun_count
            await self._stream(_PLAYOUT_FRAMES)
            after = playout.stale_count, playout.gap_count, playout.overrun_count
            if after == before and self.playout() is playout:
                return
        raise AssertionError(f"Core's playout keeps discarding RX: {after}")

    async def play_rx(self, pcm: bytes, rate: int) -> None:
        await self._playout_in_step()
        _log("0 clock", f"playout in step, MARKER starts, lag={_time.monotonic() - self.clock():.3f}")  # real-time: trace only
        self._set_source(bytes(len(pcm)) if self._deaf else pcm, rate)
        # Then quiet frames, to push the marker out of the playout buffer.
        await self._stream(len(_frames(pcm, rate)) + _PLAYOUT_FRAMES)

    def on_air(self) -> bytes:
        return b"".join(f.payload for f in self._sim.audio_tx_frames if f.ptt)


_CODEC_IN = AudioDeviceInfo(AudioDeviceId(1), "USB Audio CODEC In", 2, 0)
_CODEC_OUT = AudioDeviceInfo(AudioDeviceId(2), "USB Audio CODEC Out", 0, 2)
_OTHER_IN = AudioDeviceInfo(AudioDeviceId(3), "Built-in Microphone", 1, 0)
_OTHER_OUT = AudioDeviceInfo(AudioDeviceId(4), "Built-in Speakers", 0, 2)


class _ComputerAudio(FakeAudioBackend):
    """The computer's sound devices; remembers which stream is on which."""

    def __init__(self) -> None:
        super().__init__([_CODEC_IN, _CODEC_OUT, _OTHER_IN, _OTHER_OUT])
        self.captures: dict[int, tuple[FakeRxStream, int]] = {}
        self.playbacks: dict[int, FakeTxStream] = {}

    def open_rx(self, device: AudioDeviceId, **kwargs: Any) -> FakeRxStream:
        stream = super().open_rx(device, **kwargs)
        self.captures[device] = (stream, kwargs["deliver_channels"])
        return stream

    def open_tx(self, device: AudioDeviceId, **kwargs: Any) -> FakeTxStream:
        stream = super().open_tx(device, **kwargs)
        self.playbacks[device] = stream
        return stream


class _UsbAudio:
    """The radio's end of its USB codec: only the two CODEC devices are wired
    to this simulator, whatever devices Core opened."""

    def __init__(self, backend: RadioBackend, computer: _ComputerAudio) -> None:
        self._backend = backend
        self._computer = computer
        self._rx_queue: deque[bytes] = deque()
        self._quiet = bytes(48_000 * 2 * _FRAME_MS // 1000)
        self._on_air = bytearray()
        self.clock: VirtualClock | None = None

    def rx_leg(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()

    def tick(self) -> None:
        capture = self._computer.captures.get(_CODEC_IN.id)
        if capture is not None and capture[0].running:
            stream, channels = capture
            mono = self._rx_queue.popleft() if self._rx_queue else self._quiet
            samples = np.frombuffer(mono, dtype="<i2")
            stream.inject_frame(np.repeat(samples, channels).tobytes())
        playback = self._computer.playbacks.get(_CODEC_OUT.id)
        if playback is not None:
            for frame in playback.play():
                if self._backend.state()["ptt"]:
                    self._on_air += frame

    async def play_rx(self, pcm: bytes, rate: int) -> None:
        self._rx_queue.extend(_frames(pcm, rate))

    def on_air(self) -> bytes:
        return bytes(self._on_air)


# ---------------------------------------------------------------------------
# Faults (negative controls), injected in the simulated radio or its wiring
# ---------------------------------------------------------------------------


def _acknowledge_ptt_without_keying(sim: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The radio accepts the PTT command and stays in receive."""
    if isinstance(sim, MockIcomRadio):
        monkeypatch.setattr(sim, "_set_simulated_ptt", lambda on, *, wire_set: None)
    elif isinstance(sim, CivSerialFake):
        monkeypatch.setattr(sim, "_schedule_ptt_switch", lambda on: None)
    else:
        assert isinstance(sim, YaesuCatSerialFake)
        monkeypatch.setitem(
            sim.model._handlers,  # noqa: SLF001
            "TX",
            lambda body: "TX0;" if body == "TX" else None,
        )


# ---------------------------------------------------------------------------
# The rig: simulator + production stack + one client
# ---------------------------------------------------------------------------


@dataclass
class _Client:
    """The operator's client: one control and one audio WebSocket."""

    control: _WsKeyClient
    audio: _WsKeyClient
    rx_rate: int = 0
    tx_rate: int = 0
    rx_pcm: bytearray = field(default_factory=bytearray)  # mono: first channel
    rx_seq: int = 0xFFFF  # of the newest RX frame; before the first, 0 is next
    replies: dict[str, dict[str, Any]] = field(default_factory=dict)
    readers: list[asyncio.Task[None]] = field(default_factory=list)

    async def open(self) -> None:
        await self.control.connect()
        await self.audio.connect()
        await self.audio.send({"type": "audio_start", "direction": "tx"})
        tx = await self.audio._until(  # noqa: SLF001
            lambda message: message.get("type") == "audio_tx_format"
        )
        self.tx_rate = tx["sample_rate"]
        self.readers.append(asyncio.create_task(self.read_control()))

    def start_rx(self) -> None:
        self.readers.append(asyncio.create_task(self.listen()))

    async def close(self) -> None:
        for reader in self.readers:
            reader.cancel()
        await asyncio.gather(*self.readers, return_exceptions=True)
        await self.audio.close()
        await self.control.close()

    async def read_control(self) -> None:
        """Read the control channel until cancelled: the server drops a client
        that lets its state updates pile up."""
        while True:
            opcode, payload = await _ws_recv_frame(
                self.control._reader,  # noqa: SLF001
                timeout=_READER_TIMEOUT_S,
            )
            if opcode != 0x1:
                continue
            message = json.loads(payload)
            if message.get("type") == "response":
                self.replies[message["id"]] = message

    async def command(self, name: str) -> dict[str, Any]:
        """Send one command; its reply."""
        await self.control.send({"type": "cmd", "id": name, "name": name, "params": {}})
        return await await_until(
            lambda: self.replies.get(name),
            timeout=_GATE_TIMEOUT_S,
            description=f"the reply to {name}",
        )

    async def listen(self) -> None:
        """Ask for RX audio and collect it until cancelled."""
        await self.audio.send(
            {"type": "audio_start", "direction": "rx", "preferred_rx_codec": "pcm16"}
        )
        while True:
            opcode, payload = await _ws_recv_frame(
                self.audio._reader,  # noqa: SLF001
                timeout=_READER_TIMEOUT_S,
            )
            if opcode == 0x1:
                message = json.loads(payload)
                if message.get("type") == "audio_format":
                    self.rx_rate = message["sample_rate"]
                continue
            if opcode != 0x2 or payload[0] != MSG_TYPE_AUDIO_RX:
                continue
            _, codec, seq, _, channels, _ = struct.unpack_from("<BBHHBB", payload)
            assert codec == AUDIO_CODEC_PCM16, codec
            samples = np.frombuffer(payload[AUDIO_HEADER_SIZE:], dtype="<i2")
            self.rx_pcm += samples[::channels].tobytes()
            _log("6 client", f"ws_seq={seq} {_sound('6 client', seq, samples.tobytes())}")
            self.rx_seq = seq

    async def send_tx(self, seq: int, pcm: bytes) -> None:
        await self.audio.send_binary(
            encode_audio_frame(
                MSG_TYPE_AUDIO_TX,
                AUDIO_CODEC_PCM16,
                seq,
                self.tx_rate // 100,
                1,
                _FRAME_MS,
                pcm,
            )
        )


@dataclass
class _Rig:
    backend: RadioBackend
    audio: _RadioAudio
    stack: _Stack
    client: _Client

    async def reached(self, condition: Callable[[], bool]) -> bool:
        """Whether ``condition`` came true, the radio's audio running meanwhile."""

        def poll() -> bool:
            self.audio.tick()
            return condition()

        clock = self.audio.clock
        try:
            if clock is not None:
                return await await_until_released(
                    poll, clock, timeout=_GATE_TIMEOUT_S, step=_FRAME_MS / 1000
                )
            return await await_until(poll, timeout=_PATIENCE_S)
        except AssertionError:
            return False

    def transmitting(self) -> bool:
        return bool(self.backend.state()["ptt"])


def _lan_caught_up(
    sim: MockIcomRadio, stack: _Stack, client: _Client
) -> Callable[[], bool]:
    """Radio -> Core -> client: the newest number sent is the newest received."""

    def caught_up() -> bool:
        stream = stack.radio._audio_stream  # noqa: SLF001
        relayed = stack.web._audio_broadcaster._seq  # noqa: SLF001
        _LAST[:] = [f"sent={sim.audio_rx_frames_sent} core_last={stream._rx_last_seq} relayed={relayed} client={client.rx_seq}"]
        return (
            stream._rx_last_seq == (sim.audio_rx_frames_sent - 1) & 0xFFFF  # noqa: SLF001
            and client.rx_seq == (relayed - 1) & 0xFFFF
        )

    return caught_up


@contextlib.asynccontextmanager
async def _rig(
    radio_id: str, fault: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Rig]:
    """``radio_id`` simulated, with Core and a client on it."""
    serve = build_stack(
        build_parser().parse_args(
            ["serve", "--radio", radio_id]
            + [arg for key, value in _LOGIN.items() for arg in (f"--{key}", value)]
        )
    )
    backend = serve.backend
    if fault == "ptt_ignored":
        _acknowledge_ptt_without_keying(backend.radio, monkeypatch)
    config_path = tmp_path / "managed-tx.json"
    ManagedTxTotConfigStore(config_path).set_timeout_seconds(_LINK_FAULT_TOT_S)
    computer = _ComputerAudio()

    class _InstalledBackend(_ComputerAudio):
        """What Core gets when it asks for the computer's sound system."""

        def __new__(cls) -> Any:
            return computer

    monkeypatch.setattr(usb_driver, "PortAudioBackend", _InstalledBackend)

    await backend.start()
    try:
        facts = backend.startup_fields()
        audio: _RadioAudio
        config: BackendConfig
        if facts["transport"] == "lan":
            audio = _LanAudio(backend.radio, tmp_path, deaf=fault == "rx_lost")
            config = LanBackendConfig(
                host=facts["host"],
                port=facts["control_port"],
                model=facts["radio"],
                **_LOGIN,
            )
        else:
            audio = _UsbAudio(backend, computer)
            config = SerialBackendConfig(
                device=facts["device"],
                model=facts["radio"],
                rx_device=(_OTHER_IN if fault == "rx_lost" else _CODEC_IN).name,
                tx_device=(_OTHER_OUT if fault == "tx_lost" else _CODEC_OUT).name,
            )
        stack = await _serve_radio(backend, create_radio(config), config_path)
        port = stack.web.port
        client = _Client(
            _WsKeyClient("127.0.0.1", port),
            _WsKeyClient("127.0.0.1", port, path="/api/v1/audio"),
        )
        try:
            await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)
            await client.open()
            if isinstance(audio, _LanAudio):
                audio.session = stack.radio.audio_session
                audio.caught_up = _lan_caught_up(backend.radio, stack, client)
                audio.playout = lambda: stack.radio._audio_stream._jitter_buffer  # noqa: SLF001
            yield _Rig(backend, audio, stack, client)
        finally:
            await client.close()
            await _tear_down_stack(stack)
    finally:
        await backend.stop()
        serve.trace.close()


@contextlib.contextmanager
def _lan_audio_port_dead(rig: _Rig, lost: bool) -> Any:
    """The LAN radio's audio port dead for the block (USB loses its audio by
    being wired to another sound device, see ``_rig``)."""
    dead = lost and isinstance(rig.backend.radio, MockIcomRadio)
    if dead:
        rig.backend.radio.audio_port_silence(at=0.0, for_seconds=3600.0)
    try:
        yield
    finally:
        if dead:
            rig.backend.radio.audio_port_silence(at=0.0, for_seconds=0.0)


# ---------------------------------------------------------------------------
# The scenario
# ---------------------------------------------------------------------------


def _marker_problems(pcm: bytes, spec: MarkerSpec) -> list[str]:
    """``pcm`` against ``spec``, the silence around the marker cut off."""
    sound = np.flatnonzero(np.frombuffer(pcm, dtype="<i2"))
    if not len(sound):
        return ["no sound at all"]
    marker = pcm[int(sound[0]) * 2 : (int(sound[-1]) + 1) * 2]
    return check_marker(analyze_marker_pcm16(marker, spec), spec)


async def _run_scenario(
    radio_id: str, fault: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, list[str]]:
    """RX marker, PTT on, TX marker, PTT off. The problems of each failed leg."""
    problems: dict[str, list[str]] = {}
    async with _rig(radio_id, fault, tmp_path, monkeypatch) as rig:
        client, audio = rig.client, rig.audio
        tx_spec = MarkerSpec(**{**vars(_TX_MARKER), "sample_rate": client.tx_rate})

        # RX: once the stream runs, the radio hears the marker; the client must.
        async with audio.rx_leg():
            client.start_rx()
            await rig.reached(lambda: bool(client.rx_rate and client.rx_pcm))
            assert client.rx_rate, "Core never named the RX audio format"
            rx_spec = MarkerSpec(**{**vars(_RX_MARKER), "sample_rate": client.rx_rate})
            marker = render_marker_pcm16(rx_spec)
            loud = np.count_nonzero(np.frombuffer(marker, dtype="<i2"))
            await audio.play_rx(marker, client.rx_rate)
        await rig.reached(
            lambda: np.count_nonzero(np.frombuffer(client.rx_pcm, dtype="<i2")) >= loud
        )
        heard = bytes(client.rx_pcm)

        # PTT: the radio itself must transmit, and Core must see it do so.
        assert not rig.transmitting()
        reply = await client.command("ptt_on")
        if not await rig.reached(rig.transmitting):
            problems["ptt"] = [f"the radio never transmitted; Core replied {reply}"]
        elif not await rig.reached(
            lambda: (
                resolve_rf_state(rig.stack.web.command_state_store.snapshot())
                is RfState.TX
            )
        ):
            problems["ptt"] = ["Core never saw the radio transmit"]

        # TX: each frame must be on air before the next is sent.
        with _lan_audio_port_dead(rig, fault == "tx_lost"):
            sent = 0
            for seq, frame in enumerate(
                _frames(render_marker_pcm16(tx_spec), client.tx_rate)
            ):
                await client.send_tx(seq, frame)
                sent += len(frame)
                if not await rig.reached(lambda: len(audio.on_air()) >= sent):
                    break
        aired = audio.on_air()

        # Back to receive.
        await client.command("ptt_off")
        if not await rig.reached(lambda: not rig.transmitting()):
            problems["release"] = ["the radio kept transmitting after PTT off"]

    # Analysis blocks the loop the simulator shares: only after the teardown.
    if found := _marker_problems(heard, rx_spec):
        problems["rx"] = found
    if found := _marker_problems(aired, tx_spec):
        problems["tx"] = found
    return problems


@pytest.mark.timeout(120)
@pytest.mark.parametrize("radio_id", _RADIOS + ("ic7610",) * 59)
async def test_ptt_with_marked_audio_both_ways(
    radio_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    try:
        problems = await _run_scenario(radio_id, None, tmp_path, monkeypatch)
    except BaseException:
        _dump_trace()
        raise
    if problems:
        _dump_trace()
    assert problems == {}


@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    ("fault", "failed_legs"),
    [
        ("tx_lost", {"tx"}),
        ("rx_lost", {"rx"}),
        # Audio sent to a radio that is not transmitting is not on air either.
        ("ptt_ignored", {"ptt", "tx"}),
    ],
)
@pytest.mark.parametrize("radio_id", _RADIOS)
async def test_the_scenario_fails_on_exactly_the_broken_leg(
    radio_id: str,
    fault: str,
    failed_legs: set[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    problems = await _run_scenario(radio_id, fault, tmp_path, monkeypatch)
    assert set(problems) == failed_legs, problems
