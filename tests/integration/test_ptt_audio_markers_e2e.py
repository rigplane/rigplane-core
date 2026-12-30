"""MOR-6368: PTT, TX sound and RX sound together, one scenario on three radios.

A client on the real WebSockets hears an RX marker the radio plays, keys the
radio, and streams a TX marker that must go on air. The same scenario runs on
an Icom LAN radio, an Icom USB radio and a Yaesu CAT radio; each simulator is
the one ``python -m rigplane_testkit.sim serve`` builds, and each Core radio
comes from ``create_radio``. USB audio is ``FakeAudioBackend``: no sound device
is opened.

"On air" means audio that arrived while the simulated radio itself was
transmitting. A command reply never counts as evidence.

The LAN RX marker runs on a virtual clock with Core's RX silence watchdog.
It starts after playout has a window without discarded frames. MOR-6520
tracks real-time playout loss under host load.

FAKE RADIOS ONLY: nothing here can key a real radio.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import struct
import sys
import time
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
from rigplane.cli import _shutdown_managed_tx_composition  # noqa: E402
from rigplane.core.types import AudioCodec, PacketType  # noqa: E402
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
from rigplane_testkit.icom.simulator_audio import (  # noqa: E402
    AUDIO_HEADER_SIZE as LAN_AUDIO_HEADER_SIZE,
)
from rigplane_testkit.serial import CivSerialFake  # noqa: E402
from rigplane_testkit.sim.__main__ import build_parser  # noqa: E402
from rigplane_testkit.sim.adapters.yaesu_cat import YaesuCatSerialFake  # noqa: E402
from rigplane_testkit.sim.serve import RadioBackend, build_stack  # noqa: E402

from integration.test_tx_under_fault_matrix import (  # noqa: E402
    _GATE_TIMEOUT_S,
    _LINK_FAULT_TOT_S,
    _serve_radio,
    _Stack,
    _wait_ptt_observed,
    _WsKeyClient,
)
from test_web_server import _ws_recv_frame  # noqa: E402

# ``sim serve --radio`` ids.
_RADIOS = ("ic7610", "ic7300", "ftx1")

_LOGIN = {"username": "testuser", "password": "testpass"}
_FRAME_MS = 20
# How long one leg may wait for its real event before it counts as failed.
_PATIENCE_S = 8.0
# As many frames as Core's playout buffer can hold (``lan_stream._RX_MAX_DELAY``).
_PLAYOUT_FRAMES = int(_RX_MAX_DELAY * 1000) // _FRAME_MS + 2

# Different tones, so audio from one direction cannot pass for the other.
_RX_MARKER = MarkerSpec(freq_hz=700.0, duration_s=0.6, gaps=((0.24, 0.32),))
_TX_MARKER = MarkerSpec(freq_hz=1300.0, duration_s=0.6, gaps=((0.36, 0.42),))
# ``tx_tail_lost``: the TX marker's last frames go on air as silence. 80 ms,
# under the 100 ms ``check_marker`` allows a marker cut short at its end.
_TX_TAIL_LOST_FRAMES = 4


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

    def tx_sink_rate(self) -> int:
        """Sample rate of the captured mono s16le PCM."""


class _LanAudio:
    """The Icom LAN simulator's own audio port."""

    def __init__(self, sim: MockIcomRadio, tmp_path: Path, *, deaf: bool) -> None:
        self._sim = sim
        self._deaf = deaf  # the radio streams on, without what it should hear
        self.clock: VirtualClock | None = None
        # Set by ``_rig``: Core's session, a sequence check, and the active
        # playout buffer.
        self.session: Any = None
        self.caught_up: Callable[[], bool] = lambda: True
        self.playout: Callable[[], Any] = lambda: None
        self.dropped_tx = False
        self._wav = tmp_path / "rx.wav"
        self._set_source(b"\x00\x00", 48_000)  # a quiet band, not the byte ramp

    def _set_source(self, pcm: bytes, rate: int) -> WavSource:
        with wave.open(str(self._wav), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(rate)
            wav.writeframes(pcm)
        source = WavSource(self._wav)
        self._sim._rx_source = source  # noqa: SLF001
        return source

    def tick(self) -> None:
        """Nothing to do: the simulator streams on the event loop."""

    @contextlib.asynccontextmanager
    async def rx_leg(self) -> AsyncIterator[None]:
        """One virtual clock for the simulator, Core's playout and Core's audio
        session: none skips audio because a busy host stalled the loop, and the
        session does not take the frames' virtual time stamps for old ones."""
        session, loop = self.session, asyncio.get_running_loop()
        real_loop_time = loop.time
        real_clock = session._monotonic  # noqa: SLF001
        async with VirtualClock.on_running_loop() as clock:
            self.clock = clock
            session._monotonic = clock  # noqa: SLF001
            try:
                yield
                # Let wall time catch up to the frozen clock. Pending playout
                # timers and buffered packet stamps then keep their time base.
                await await_until(
                    lambda: real_loop_time() >= clock(),
                    timeout=_GATE_TIMEOUT_S,
                    description="wall time to catch up to virtual RX",
                )
            finally:
                session._monotonic = real_clock  # noqa: SLF001
                self.clock = None
                playout = self.playout()
                if getattr(playout, "clock", None) is clock:
                    playout.clock = real_loop_time
        resumed_at = loop.time()
        await await_until(
            lambda: (session.bus.last_rx_frame_monotonic or 0.0) > resumed_at,
            timeout=_GATE_TIMEOUT_S,
            description="a newly received real-time RX packet to reach the audio bus",
        )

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
            before = (
                playout.stale_count,
                playout.gap_count,
                playout.overrun_count,
                playout.late_playout_count,
            )
            await self._stream(_PLAYOUT_FRAMES)
            after = (
                playout.stale_count,
                playout.gap_count,
                playout.overrun_count,
                playout.late_playout_count,
            )
            if after == before and self.playout() is playout:
                return
        raise AssertionError(f"Core's playout keeps discarding RX: {after}")

    async def play_rx(self, pcm: bytes, rate: int) -> None:
        await self._playout_in_step()
        source = self._set_source(bytes(len(pcm)) if self._deaf else pcm, rate)
        # Then quiet frames, to push the marker out of the playout buffer.
        await self._stream(len(_frames(pcm, rate)) + _PLAYOUT_FRAMES)
        assert source._pos >= source._frames, (  # noqa: SLF001
            "the simulator did not consume the RX source"
        )

    def on_air(self) -> bytes:
        return b"".join(f.payload for f in self._sim.audio_tx_frames if f.ptt)

    def tx_sink_rate(self) -> int:
        formats = {f.tx_format for f in self._sim.audio_tx_frames if f.ptt}
        assert len(formats) == 1, f"TX sink saw inconsistent formats: {formats}"
        (fmt,) = formats
        assert fmt is not None and fmt.codec == AudioCodec.PCM_1CH_16BIT, fmt
        assert fmt.sample_rate > 0, fmt
        return fmt.sample_rate

    def drop_tx(self, monkeypatch: pytest.MonkeyPatch) -> None:
        handle_audio = self._sim._handle_audio_packet  # noqa: SLF001

        def handle(data: bytes, addr: tuple[str, int], ptype: int, *args: Any) -> None:
            if ptype == PacketType.DATA and len(data) > LAN_AUDIO_HEADER_SIZE:
                self.dropped_tx = self.dropped_tx or self._sim.ptt_on
                return
            handle_audio(data, addr, ptype, *args)

        monkeypatch.setattr(self._sim, "_handle_audio_packet", handle)


_CODEC_IN = AudioDeviceInfo(AudioDeviceId(1), "USB Audio CODEC In", 2, 0)
_CODEC_OUT = AudioDeviceInfo(AudioDeviceId(2), "USB Audio CODEC Out", 0, 2)
_OTHER_IN = AudioDeviceInfo(AudioDeviceId(3), "Built-in Microphone", 1, 0)
_OTHER_OUT = AudioDeviceInfo(AudioDeviceId(4), "Built-in Speakers", 0, 2)


class _ComputerAudio(FakeAudioBackend):
    """The computer's sound devices; remembers which stream is on which."""

    def __init__(self) -> None:
        super().__init__([_CODEC_IN, _CODEC_OUT, _OTHER_IN, _OTHER_OUT])
        self.captures: dict[int, tuple[FakeRxStream, int]] = {}
        self.playbacks: dict[int, tuple[FakeTxStream, int, int]] = {}

    def open_rx(self, device: AudioDeviceId, **kwargs: Any) -> FakeRxStream:
        stream = super().open_rx(device, **kwargs)
        self.captures[device] = (stream, kwargs["deliver_channels"])
        return stream

    def open_tx(self, device: AudioDeviceId, **kwargs: Any) -> FakeTxStream:
        stream = super().open_tx(device, **kwargs)
        self.playbacks[device] = (stream, kwargs["sample_rate"], kwargs["channels"])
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
        wired = self._computer.captures.get(_CODEC_IN.id)
        capture = wired or self._computer.captures.get(_OTHER_IN.id)
        if capture is not None and capture[0].running:
            stream, channels = capture
            mono = self._rx_queue.popleft() if self._rx_queue else self._quiet
            if wired is None:
                mono = self._quiet  # the built-in microphone hears a quiet room
            samples = np.frombuffer(mono, dtype="<i2")
            stream.inject_frame(np.repeat(samples, channels).tobytes())
        playback = self._computer.playbacks.get(_CODEC_OUT.id)
        if playback is not None:
            for frame in playback[0].play():
                if self._backend.state()["ptt"]:
                    self._on_air += frame

    async def play_rx(self, pcm: bytes, rate: int) -> None:
        self._rx_queue.extend(_frames(pcm, rate))

    def on_air(self) -> bytes:
        return bytes(self._on_air)

    def tx_sink_rate(self) -> int:
        _, rate, channels = self._computer.playbacks[_CODEC_OUT.id]
        assert rate > 0 and channels == 1, (rate, channels)
        return rate


# ---------------------------------------------------------------------------
# Faults (negative controls), injected in the simulated radio or its wiring
# ---------------------------------------------------------------------------


def _acknowledge_ptt_without_keying(
    sim: Any, monkeypatch: pytest.MonkeyPatch
) -> asyncio.Event:
    """Suppress PTT-on at the radio and record when its write was reached."""
    ignored = asyncio.Event()
    if isinstance(sim, MockIcomRadio):
        switch = sim._set_simulated_ptt  # noqa: SLF001

        def lan_switch(on: bool, *, wire_set: bool) -> None:
            if on and wire_set:
                ignored.set()
            else:
                switch(on, wire_set=wire_set)

        monkeypatch.setattr(sim, "_set_simulated_ptt", lan_switch)
    elif isinstance(sim, CivSerialFake):
        switch_serial = sim._schedule_ptt_switch  # noqa: SLF001

        def serial_switch(on: bool) -> None:
            if on:
                ignored.set()
            else:
                switch_serial(on)

        monkeypatch.setattr(sim, "_schedule_ptt_switch", serial_switch)
    else:
        assert isinstance(sim, YaesuCatSerialFake)
        handlers = sim.model._handlers  # noqa: SLF001
        tx = handlers["TX"]

        def cat_tx(body: str) -> Any:
            if body == "TX1":
                ignored.set()
                return None
            return tx(body)

        monkeypatch.setitem(handlers, "TX", cat_tx)
    return ignored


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
    rx_reader: asyncio.Task[None] | None = None

    async def open(self) -> None:
        await self.control.connect()
        await self.audio.connect()
        await self.audio.send({"type": "audio_start", "direction": "tx"})
        tx = await self.audio._until(  # noqa: SLF001
            lambda message: message.get("type") == "audio_tx_format"
        )
        self.tx_rate = tx["sample_rate"]

    def start_rx(self) -> None:
        self.rx_reader = asyncio.create_task(self.listen())

    async def close(self) -> None:
        async with contextlib.AsyncExitStack() as cleanup:
            cleanup.push_async_callback(self.control.close)
            cleanup.push_async_callback(self.audio.close)
            if self.rx_reader is not None:
                self.rx_reader.cancel()
                (result,) = await asyncio.gather(self.rx_reader, return_exceptions=True)
                if isinstance(result, Exception):
                    raise AssertionError("RX WebSocket reader failed") from result

    async def listen(self) -> None:
        """Ask for RX audio and collect it until cancelled."""
        await self.audio.send(
            {"type": "audio_start", "direction": "rx", "preferred_rx_codec": "pcm16"}
        )
        while True:
            opcode, payload = await _ws_recv_frame(
                self.audio._reader,  # noqa: SLF001
                # This read spans the switch back from virtual time.
                timeout=None,
            )
            assert opcode != 0x8, "RX WebSocket closed during the scenario"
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
    ignored = None
    if fault == "ptt_ignored":
        ignored = _acknowledge_ptt_without_keying(backend.radio, monkeypatch)
    config_path = tmp_path / "managed-tx.json"
    ManagedTxTotConfigStore(config_path).set_timeout_seconds(_LINK_FAULT_TOT_S)
    computer = _ComputerAudio()

    class _InstalledBackend(_ComputerAudio):
        """What Core gets when it asks for the computer's sound system."""

        def __new__(cls) -> Any:
            return computer

    monkeypatch.setattr(usb_driver, "PortAudioBackend", _InstalledBackend)

    async with contextlib.AsyncExitStack() as cleanup:
        cleanup.callback(serve.trace.close)
        cleanup.push_async_callback(backend.stop)
        await backend.start()
        facts = backend.startup_fields()
        audio: _RadioAudio
        config: BackendConfig
        if facts["transport"] == "lan":
            audio = _LanAudio(backend.radio, tmp_path, deaf=fault == "rx_lost")
            if fault == "tx_lost":
                audio.drop_tx(monkeypatch)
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
        cleanup.push_async_callback(stack.cleanup.aclose)

        async def shutdown_managed_tx() -> None:
            assert await _shutdown_managed_tx_composition(stack.composition), (
                "managed TX shutdown left a release unconfirmed"
            )

        # Shut down managed TX before closing the stack.
        cleanup.push_async_callback(shutdown_managed_tx)
        port = stack.web.port
        client = _Client(
            _WsKeyClient("127.0.0.1", port),
            _WsKeyClient("127.0.0.1", port, path="/api/v1/audio"),
        )
        cleanup.push_async_callback(client.close)
        await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)
        await client.open()
        if isinstance(audio, _LanAudio):
            audio.session = stack.radio.audio_session
            audio.caught_up = _lan_caught_up(backend.radio, stack, client)
            audio.playout = lambda: getattr(
                stack.radio._audio_stream,
                "_jitter_buffer",
                None,  # noqa: SLF001
            )
        yield _Rig(backend, audio, stack, client)
        if ignored is not None:
            assert ignored.is_set(), (
                "the PTT-on write never reached the simulated radio"
            )
        if fault == "tx_lost":
            if isinstance(audio, _LanAudio):
                assert audio.dropped_tx, "no TX data reached the drop while keyed"
            else:
                wrong_output = computer.playbacks.get(_OTHER_OUT.id)
                assert wrong_output is not None and wrong_output[0].written_frames, (
                    "no TX audio reached the disconnected output device"
                )
        if fault == "rx_lost" and isinstance(audio, _UsbAudio):
            wrong_input = computer.captures.get(_OTHER_IN.id)
            assert wrong_input is not None and wrong_input[0].running, (
                "Core did not capture from the disconnected input device"
            )


# ---------------------------------------------------------------------------
# The scenario
# ---------------------------------------------------------------------------


def _marker_problems(pcm: bytes, spec: MarkerSpec) -> list[str]:
    """``pcm`` against ``spec``: the whole marker, its end included. Only
    the quiet run-up before it is left out, so an end of silence, or one
    that never arrived, is not taken for a shorter marker."""
    sound = np.flatnonzero(np.frombuffer(pcm, dtype="<i2"))
    if not len(sound):
        return ["no sound at all"]
    rendered = render_marker_pcm16(spec)
    # The tone starts at sin(0), so the render opens with silent samples:
    # the capture's first sound is that far into the marker.
    lead = int(np.flatnonzero(np.frombuffer(rendered, dtype="<i2"))[0])
    start = max(0, int(sound[0]) - lead) * 2
    marker = pcm[start : start + len(rendered)]
    # A complete capture holds exactly the marker's length; one that stops
    # before its end is short by whole frames, so half a frame tells them
    # apart.
    return check_marker(
        analyze_marker_pcm16(marker, spec), spec, duration_tol_s=_FRAME_MS / 2000
    )


def test_marker_problems_see_a_lost_tail() -> None:
    """The end of the marker is checked like the rest of it: its last 80 ms
    as silence, or cut off altogether, is not a shorter marker."""
    sr = _TX_MARKER.sample_rate
    marker = render_marker_pcm16(_TX_MARKER)
    quiet = bytes(sr * 2 // 4)  # a quarter second before and after
    assert _marker_problems(quiet + marker + quiet, _TX_MARKER) == []
    assert _marker_problems(quiet + marker, _TX_MARKER) == []
    tail = 2 * (sr * 80 // 1000)  # the last 80 ms
    muted = marker[:-tail] + bytes(tail)
    problems = _marker_problems(quiet + muted + quiet, _TX_MARKER)
    assert any("dropout" in problem for problem in problems), problems
    problems = _marker_problems(quiet + marker[:-tail], _TX_MARKER)
    assert any("duration" in problem for problem in problems), problems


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
            assert await rig.reached(lambda: bool(client.rx_rate and client.rx_pcm)), (
                "Core never delivered the RX format and initial audio"
            )
            rx_spec = MarkerSpec(**{**vars(_RX_MARKER), "sample_rate": client.rx_rate})
            marker = render_marker_pcm16(rx_spec)
            loud = np.count_nonzero(np.frombuffer(marker, dtype="<i2"))
            rx_start = len(client.rx_pcm)
            await audio.play_rx(marker, client.rx_rate)
        if fault == "rx_lost":
            assert await rig.reached(
                lambda: len(client.rx_pcm) - rx_start >= len(marker)
            ), "RX stopped delivering frames during the silence fault"
        if not await rig.reached(
            lambda: np.count_nonzero(np.frombuffer(client.rx_pcm, dtype="<i2")) >= loud
        ):
            problems["rx"] = ["the client did not receive all RX marker samples"]
        heard = bytes(client.rx_pcm)

        # PTT: the radio itself must transmit, and Core must see it do so.
        assert not rig.transmitting()
        # Reply waits run after the clock handoff. Use the earliest possible
        # software timeout, measured before the PTT-on request can reach Core.
        earliest_tot = time.monotonic() + _LINK_FAULT_TOT_S
        reply = await client.control.command("ptt_on", "ptt_on")
        keyed = await rig.reached(rig.transmitting)
        if not keyed:
            problems["ptt"] = [f"the radio never transmitted; Core replied {reply}"]
        elif not await rig.reached(
            lambda: (
                resolve_rf_state(rig.stack.web.command_state_store.snapshot())
                is RfState.TX
            )
        ):
            problems["ptt"] = ["Core never saw the radio transmit"]

        # TX: each frame must be on air before the next is sent.
        frames = _frames(render_marker_pcm16(tx_spec), client.tx_rate)
        if fault == "tx_tail_lost":
            # The end of the TX sound is lost on its way: silence goes on air.
            tail = frames[-_TX_TAIL_LOST_FRAMES:]
            frames[-_TX_TAIL_LOST_FRAMES:] = [bytes(len(frame)) for frame in tail]
        on_air_before = len(audio.on_air())
        sent = 0
        for seq, frame in enumerate(frames):
            await client.send_tx(seq, frame)
            sent += len(frame)
            if not await rig.reached(
                lambda: len(audio.on_air()) >= on_air_before + sent
            ):
                problems["tx"] = [f"TX frame {seq} did not arrive in full while keyed"]
                break
        aired = audio.on_air()
        if aired:
            tx_spec = MarkerSpec(
                **{**vars(tx_spec), "sample_rate": audio.tx_sink_rate()}
            )

        # Back to receive. The PTT-ignored control never keys.
        if keyed or rig.transmitting():
            now = time.monotonic()
            deadline = min(now + _PATIENCE_S, earliest_tot)
            if not rig.transmitting():
                problems["release"] = ["the radio unkeyed before PTT off"]
            elif deadline <= now:
                problems["release"] = ["ran out of time to verify PTT off before TOT"]
            else:
                try:
                    async with asyncio.timeout(deadline - now):
                        await client.control.command("ptt_off", "ptt_off")
                        released = await rig.reached(lambda: not rig.transmitting())
                except TimeoutError:
                    released = False
                if not released or time.monotonic() >= deadline:
                    problems["release"] = [
                        "PTT off did not unkey within the release budget"
                    ]

    # Analysis blocks the loop the simulator shares: only after the teardown.
    if found := _marker_problems(heard, rx_spec):
        problems.setdefault("rx", []).extend(found)
    if found := _marker_problems(aired, tx_spec):
        problems.setdefault("tx", []).extend(found)
    return problems


@pytest.mark.realtime(
    reason="PTT off must land before Core's wall-clock link-fault TOT unkeys by itself"
)
@pytest.mark.timeout(120)
@pytest.mark.parametrize("radio_id", _RADIOS)
async def test_ptt_with_marked_audio_both_ways(
    radio_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await _run_scenario(radio_id, None, tmp_path, monkeypatch) == {}


@pytest.mark.realtime(
    reason="PTT off must land before Core's wall-clock link-fault TOT unkeys by itself"
)
@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    ("fault", "failed_legs"),
    [
        ("tx_lost", {"tx"}),
        # The end of the TX sound on air as silence is not the marker either.
        ("tx_tail_lost", {"tx"}),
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
