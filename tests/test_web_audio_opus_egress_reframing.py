"""Opus egress PCM→20 ms reframing (MOR-596).

Falsification suite: real radio RX packets are not Opus-frame-aligned
(IC-7610 LAN @48k stereo ≈1280 B ≈6.67 ms), but ``PcmOpusTranscoder``
accepts EXACTLY one fixed frame per encode.  Per-packet transcode
therefore raised ``AudioFormatError`` on every frame and silently fell
back to PCM16 — an Opus-egress client on a PCM radio never received
Opus.  The broadcaster must buffer s16le per client and emit exact
20 ms Opus frames (N packets → M frames); PCM16 and Opus-native
pass-through stay strictly 1:1.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from rigplane.audio_bus import AudioBus
from rigplane.core.exceptions import AudioFormatError
from rigplane.radio_protocol import AudioCapable
from rigplane.testing.timing import await_until
from rigplane.types import AudioCodec
from rigplane.web.handlers import AudioBroadcaster
from rigplane.web.protocol import (
    AUDIO_CODEC_OPUS,
    AUDIO_CODEC_PCM16,
    AUDIO_HEADER_SIZE,
)
from rigplane.ws import WebSocketConnection

# IC-7610 LAN-like RX packet: 1280 B @ 48 kHz stereo s16le ≈ 6.67 ms.
PACKET_BYTES = 1280
# One 20 ms egress frame @ 48 kHz stereo s16le.
FRAME_BYTES = 48000 * 20 // 1000 * 2 * 2  # 3840

_FACTORY = "rigplane.web.handlers.audio.create_pcm_opus_transcoder"


class _StrictFakeTranscoder:
    """Mimics PcmOpusTranscoder's fixed-frame contract without libopus."""

    def __init__(self, frame_bytes: int) -> None:
        self.frame_bytes = frame_bytes
        self.chunks: list[bytes] = []

    def pcm_to_opus(self, pcm: bytes) -> bytes:
        self.chunks.append(bytes(pcm))
        if len(pcm) != self.frame_bytes:
            raise AudioFormatError(
                f"PCM frame size mismatch: expected {self.frame_bytes}, got {len(pcm)}."
            )
        return b"opus-frame"


def _strict_factory(created: list[_StrictFakeTranscoder]) -> Any:
    def factory(*, sample_rate: int, channels: int, frame_ms: int) -> Any:
        if frame_ms not in (10, 20, 40, 60):
            raise AudioFormatError(f"Unsupported frame_ms={frame_ms}.")
        t = _StrictFakeTranscoder(sample_rate * frame_ms // 1000 * channels * 2)
        created.append(t)
        return t

    return factory


def _make_radio(
    codec: AudioCodec = AudioCodec.PCM_2CH_16BIT, sample_rate: int = 48000
) -> tuple[Any, AudioBus]:
    radio = MagicMock(spec=AudioCapable)
    radio.capabilities = {"audio"}
    radio.audio_codec = codec
    radio.audio_sample_rate = sample_rate
    radio.start_audio_rx_opus = AsyncMock()
    radio.stop_audio_rx_opus = AsyncMock()
    bus = AudioBus(radio)
    radio.audio_bus = bus
    return radio, bus


def _make_ws() -> MagicMock:
    ws = MagicMock(spec=WebSocketConnection)
    ws.send_text = AsyncMock()
    return ws


async def _inject(
    bus: AudioBus,
    payloads: list[bytes],
    *,
    queue: asyncio.Queue[bytes] | None = None,
    expect_frames: int | None = None,
) -> None:
    """Deliver radio packets, then wait for the relay loop to process them.

    When ``expect_frames`` is given, waits (via :func:`await_until`, no
    wall-clock sleep) until the client queue holds that many frames — a
    real relay-loop event. Callers expecting zero frames wait on their
    own condition (e.g. the reframing accumulator holding the partial).
    """
    for payload in payloads:
        pkt = MagicMock()
        pkt.data = payload
        bus._on_opus_packet(pkt)
    if queue is not None and expect_frames is not None:
        await await_until(
            lambda: queue.qsize() >= expect_frames,
            timeout=5.0,
            description=f"{expect_frames} egress frame(s) on the client queue",
        )


def _drain(queue: asyncio.Queue[bytes]) -> list[tuple[int, int, bytes]]:
    """Drain (codec, header_frame_ms, payload) from a client queue."""
    frames: list[tuple[int, int, bytes]] = []
    while True:
        try:
            f = queue.get_nowait()
        except asyncio.QueueEmpty:
            return frames
        frames.append((f[1], f[7], f[AUDIO_HEADER_SIZE:]))


class TestOpusEgressReframing:
    async def test_non_aligned_packets_reframe_to_exact_20ms_opus(self) -> None:
        """8×1280 B → exactly floor(10240/3840)=2 Opus frames, every
        encode fed exactly FRAME_BYTES, the remainder carried over to the
        next packet, and NO PCM16 fallback (codec stays 0x01)."""
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        created: list[_StrictFakeTranscoder] = []
        packets = [bytes([0x10 + i]) * PACKET_BYTES for i in range(8)]
        with patch(_FACTORY, side_effect=_strict_factory(created)):
            queue = await broadcaster.subscribe(
                ws=_make_ws(), preferred_rx_codec=AUDIO_CODEC_OPUS
            )
            await _inject(bus, packets, queue=queue, expect_frames=2)
            frames = _drain(queue)
            assert [c for c, _, _ in frames] == [AUDIO_CODEC_OPUS] * 2, (
                "Opus egress fell back to PCM16 — non-aligned radio packets "
                "must be reframed, not encoded per packet (MOR-596)"
            )
            assert all(ms == 20 for _, ms, _ in frames)
            stream = b"".join(packets)
            assert len(created) == 1
            assert all(len(c) == FRAME_BYTES for c in created[0].chunks)
            assert created[0].chunks == [stream[:3840], stream[3840:7680]]
            # Remainder (2560 B) is retained: one more packet completes
            # the third frame.
            await _inject(
                bus, [bytes([0x99]) * PACKET_BYTES], queue=queue, expect_frames=1
            )
            stream += bytes([0x99]) * PACKET_BYTES
            assert _drain(queue) == [(AUDIO_CODEC_OPUS, 20, b"opus-frame")]
            assert created[0].chunks[2] == stream[7680:11520]

    async def test_pcm16_client_stays_one_to_one(self) -> None:
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        queue = await broadcaster.subscribe(
            ws=_make_ws(), preferred_rx_codec=AUDIO_CODEC_PCM16
        )
        packet = b"\x01\x02" * (PACKET_BYTES // 2)
        await _inject(bus, [packet] * 3, queue=queue, expect_frames=3)
        frames = _drain(queue)
        assert [(c, p) for c, _, p in frames] == [(AUDIO_CODEC_PCM16, packet)] * 3
        assert broadcaster._client_opus_transcoders == {}
        assert broadcaster._client_opus_pcm_buffers == {}

    async def test_codec_switch_to_pcm16_clears_accumulator(self) -> None:
        """Adaptive Opus→PCM16 switch must flush the partial frame; a
        later switch back to Opus must not prepend stale PCM."""
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio, adaptive_egress=True)
        broadcaster._adaptive_monotonic = lambda: 1000.0
        created: list[_StrictFakeTranscoder] = []
        with patch(_FACTORY, side_effect=_strict_factory(created)):
            queue = await broadcaster.subscribe(
                ws=_make_ws(), preferred_rx_codec=AUDIO_CODEC_OPUS
            )
            client_id = id(queue)
            state = broadcaster._client_adaptive[client_id]
            state.codec = AUDIO_CODEC_OPUS
            state.last_switch = 1000.0  # inside dwell — controller holds
            await _inject(bus, [b"\xaa" * PACKET_BYTES])  # partial: buffered
            # No frame is emitted, so wait for the real relay-loop event:
            # the partial packet landing in the reframing accumulator.
            await await_until(
                lambda: broadcaster._client_opus_pcm_buffers != {},
                timeout=5.0,
                description="partial packet in the Opus reframing accumulator",
            )
            assert _drain(queue) == []
            broadcaster._adaptive_switch(client_id, state, AUDIO_CODEC_PCM16, 1000.0)
            assert broadcaster._client_opus_pcm_buffers == {}
            broadcaster._adaptive_switch(client_id, state, AUDIO_CODEC_OPUS, 1000.0)
            await _inject(
                bus, [b"\xbb" * PACKET_BYTES] * 3, queue=queue, expect_frames=1
            )
        frames = _drain(queue)
        assert [c for c, _, _ in frames] == [AUDIO_CODEC_OPUS]
        assert created[-1].chunks == [b"\xbb" * FRAME_BYTES]

    async def test_unsubscribe_clears_accumulator(self) -> None:
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        with patch(_FACTORY, side_effect=_strict_factory([])):
            queue = await broadcaster.subscribe(
                ws=_make_ws(), preferred_rx_codec=AUDIO_CODEC_OPUS
            )
            await _inject(bus, [b"\xaa" * PACKET_BYTES])
            await await_until(
                lambda: broadcaster._client_opus_pcm_buffers != {},
                timeout=5.0,
                description="partial packet in the Opus reframing accumulator",
            )
            assert broadcaster._client_opus_pcm_buffers != {}
            await broadcaster.unsubscribe(queue)
        assert broadcaster._client_opus_pcm_buffers == {}

    async def test_format_change_does_not_concatenate_mismatched_pcm(self) -> None:
        """A stereo partial frame must not prefix mono PCM after a codec
        state refresh (invalidate_codec_state path)."""
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        created: list[_StrictFakeTranscoder] = []
        with patch(_FACTORY, side_effect=_strict_factory(created)):
            queue = await broadcaster.subscribe(
                ws=_make_ws(), preferred_rx_codec=AUDIO_CODEC_OPUS
            )
            await _inject(bus, [b"\xaa" * PACKET_BYTES])  # stereo partial
            await await_until(
                lambda: broadcaster._client_opus_pcm_buffers != {},
                timeout=5.0,
                description="partial packet in the Opus reframing accumulator",
            )
            radio.audio_codec = AudioCodec.PCM_1CH_16BIT
            broadcaster.invalidate_codec_state()
            mono_20ms = b"\xbb" * (48000 * 20 // 1000 * 2)  # 1920 B
            await _inject(bus, [mono_20ms], queue=queue, expect_frames=1)
        frames = _drain(queue)
        assert [c for c, _, _ in frames] == [AUDIO_CODEC_OPUS]
        assert created[-1].chunks == [mono_20ms]

    async def test_opus_native_radio_passthrough_unchanged(self) -> None:
        radio, bus = _make_radio(codec=AudioCodec.OPUS_1CH)
        broadcaster = AudioBroadcaster(radio)
        queue = await broadcaster.subscribe(
            ws=_make_ws(), preferred_rx_codec=AUDIO_CODEC_OPUS
        )
        opus_packet = b"\x42" * 120
        await _inject(bus, [opus_packet] * 2, queue=queue, expect_frames=2)
        frames = _drain(queue)
        assert [(c, p) for c, _, p in frames] == [(AUDIO_CODEC_OPUS, opus_packet)] * 2
        assert broadcaster._client_opus_transcoders == {}
        assert broadcaster._client_opus_pcm_buffers == {}


def _libopus_available() -> bool:
    try:
        import opuslib  # noqa: F401
    except Exception:
        return False
    return True


@pytest.mark.skipif(not _libopus_available(), reason="native libopus unavailable")
async def test_real_opus_frames_decode_back_to_20ms() -> None:
    """End-to-end with real libopus: emitted frames are valid Opus and
    decode back to exactly one 20 ms PCM frame each."""
    from rigplane.audio._transcoder import create_pcm_opus_transcoder

    radio, bus = _make_radio()
    broadcaster = AudioBroadcaster(radio)
    queue = await broadcaster.subscribe(
        ws=_make_ws(), preferred_rx_codec=AUDIO_CODEC_OPUS
    )
    await _inject(bus, [b"\x00" * PACKET_BYTES] * 6, queue=queue, expect_frames=2)
    frames = _drain(queue)
    assert [c for c, _, _ in frames] == [AUDIO_CODEC_OPUS] * 2
    decoder = create_pcm_opus_transcoder(sample_rate=48000, channels=2, frame_ms=20)
    for _, _, payload in frames:
        assert len(decoder.opus_to_pcm(payload)) == FRAME_BYTES


class _ListeningGain:
    def __init__(self) -> None:
        self.inputs: list[Any] = []
        self.closes = 0

    def reset(self) -> None:
        pass

    def close(self) -> None:
        self.closes += 1

    def process(self, samples: Any, sample_rate: int) -> Any:
        assert sample_rate == 48000
        assert samples.shape == (960,)
        self.inputs.append(samples.copy())
        return samples * 0.25


@pytest.mark.parametrize("sample_rate", [8000, 16000, 48000])
@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize("source", ["pcm", "ulaw", "opus"])
@pytest.mark.parametrize("output", [AUDIO_CODEC_PCM16, AUDIO_CODEC_OPUS])
@pytest.mark.parametrize("numpy_only", [False, True])
async def test_listening_only_dsp_preserves_digital_clients_and_taps(
    sample_rate: int,
    channels: int,
    source: str,
    output: int,
    numpy_only: bool,
    monkeypatch: Any,
) -> None:
    import numpy as np
    import sys
    from types import ModuleType
    from rigplane.audio._codecs import decode_ulaw_to_pcm16
    from rigplane.audio._transcoder import create_pcm_opus_transcoder

    polyphase = None
    if numpy_only:
        monkeypatch.setitem(sys.modules, "scipy.signal", None)
    else:
        try:
            from scipy.signal import resample_poly
        except ImportError:
            def fallback_resample(samples: Any, up: int, down: int) -> Any:
                size = len(samples) * up // down
                return np.interp(
                    np.linspace(0, len(samples) - 1, size),
                    np.arange(len(samples)),
                    samples,
                )

            resample_poly = fallback_resample
            scipy = ModuleType("scipy")
            signal = ModuleType("scipy.signal")
            scipy.signal = signal  # type: ignore[attr-defined]
            monkeypatch.setitem(sys.modules, "scipy", scipy)
            monkeypatch.setitem(sys.modules, "scipy.signal", signal)
        else:
            import scipy.signal as signal

        polyphase = MagicMock(wraps=resample_poly)
        monkeypatch.setattr(signal, "resample_poly", polyphase, raising=False)

    codecs = {
        "pcm": (AudioCodec.PCM_1CH_16BIT, AudioCodec.PCM_2CH_16BIT),
        "ulaw": (AudioCodec.ULAW_1CH, AudioCodec.ULAW_2CH),
        "opus": (AudioCodec.OPUS_1CH, AudioCodec.OPUS_2CH),
    }
    radio, bus = _make_radio(codecs[source][channels - 1], sample_rate)
    created: list[_ListeningGain] = []

    def factory() -> _ListeningGain:
        pipeline = _ListeningGain()
        created.append(pipeline)
        return pipeline

    broadcaster = AudioBroadcaster(radio, listening_pipeline_factory=factory)
    bridge = bus.subscribe(name="audio-bridge")
    await bridge.start()
    listener = await broadcaster.subscribe(
        ws=_make_ws(), preferred_rx_codec=output, rx_noise_suppression=True
    )
    cable = await broadcaster.subscribe(
        ws=_make_ws(), preferred_rx_codec=AUDIO_CODEC_PCM16
    )
    other = await broadcaster.subscribe(
        ws=_make_ws(), preferred_rx_codec=AUDIO_CODEC_PCM16
    )
    taps: list[bytes] = []
    broadcaster.set_pcm_tap(taps.append)
    count = sample_rate // 50
    samples = np.full((count, channels), 12000, dtype="<i2")
    if channels == 2:
        samples[:, 1] = -6000
    raw = samples.tobytes()
    packet = raw
    if source == "ulaw":
        packet = bytes([0x90, 0x20][:channels]) * count
        raw = decode_ulaw_to_pcm16(packet)
    elif source == "opus":
        encoder = create_pcm_opus_transcoder(sample_rate=sample_rate, channels=channels)
        packet = encoder.pcm_to_opus(raw)
        reference = create_pcm_opus_transcoder(
            sample_rate=sample_rate, channels=channels
        )
        raw = reference.opus_to_pcm(packet)
    try:
        await _inject(bus, [packet], queue=cable, expect_frames=1)
        bridge_packet = bridge.get_nowait()
        assert bridge_packet is not None and bridge_packet.data == packet
        assert listener.qsize() == 1
        for queue in (cable, other):
            frame = queue.get_nowait()
            assert frame[AUDIO_HEADER_SIZE:] == (packet if source == "opus" else raw)
            assert frame[1] == (
                AUDIO_CODEC_OPUS if source == "opus" else AUDIO_CODEC_PCM16
            )
        assert taps == ([] if source == "opus" else [raw])
        frame = listener.get_nowait()
        assert frame[1] == output
        assert frame[4:6] == (sample_rate // 100).to_bytes(2, "little")
        assert frame[6:8] == bytes([channels, 20])
        processed = frame[AUDIO_HEADER_SIZE:]
        if output == AUDIO_CODEC_OPUS:
            decoder = create_pcm_opus_transcoder(
                sample_rate=sample_rate, channels=channels
            )
            processed = decoder.opus_to_pcm(processed)
        assert len(processed) == len(raw)
        assert processed != raw
        assert len(created) == channels
        assert all(len(p.inputs) == 1 for p in created)
        if polyphase is not None:
            assert polyphase.call_count == (channels * 2 if sample_rate != 48000 else 0)
        if channels == 2:
            assert not np.array_equal(created[0].inputs[0], created[1].inputs[0])
        assert (
            np.linalg.norm(np.frombuffer(processed, dtype="<i2").astype(float))
            < np.linalg.norm(np.frombuffer(raw, dtype="<i2").astype(float)) * 0.8
        )
    finally:
        for queue in (listener, cable, other):
            await broadcaster.unsubscribe(queue)
        assert all(p.closes == 1 for p in created)
        broadcaster.set_pcm_tap(None)
        await broadcaster.release_relay_if_idle()
        bridge.stop()


async def test_listening_irregular_chunks_toggle_format_and_disconnect() -> None:
    import numpy as np

    radio, bus = _make_radio(AudioCodec.PCM_1CH_16BIT)
    created: list[_ListeningGain] = []

    def factory() -> _ListeningGain:
        p = _ListeningGain()
        created.append(p)
        return p

    broadcaster = AudioBroadcaster(radio, listening_pipeline_factory=factory)
    listener = await broadcaster.subscribe(ws=_make_ws(), rx_noise_suppression=True)
    cable = await broadcaster.subscribe(ws=_make_ws())
    raw = np.arange(2400, dtype="<i2").tobytes()
    try:
        for chunk in (raw[:126], raw[126:1700], raw[1700:]):
            await _inject(bus, [chunk], queue=cable, expect_frames=1)
            cable.get_nowait()
        frames = _drain(listener)
        assert [ms for _, ms, _ in frames] == [20, 20]
        actual = b"".join(payload for _, _, payload in frames)
        expected = np.round(np.arange(1920) * 0.25).astype("<i2").tobytes()
        assert actual == expected
        broadcaster.configure_client_listening(listener, False)
        assert created[0].closes == 1
        with patch.object(
            broadcaster,
            "_process_client_listening",
            side_effect=AssertionError("off path converted PCM"),
        ) as conversion:
            await _inject(bus, [b"\x12\x34" * 37], queue=cable, expect_frames=1)
            conversion.assert_not_called()
        cable.get_nowait()
        assert _drain(listener) == [(AUDIO_CODEC_PCM16, 1, b"\x12\x34" * 37)]
        broadcaster.configure_client_listening(listener, True)
        await _inject(bus, [b"\x00\x40" * 480], queue=cable, expect_frames=1)
        cable.get_nowait()
        assert listener.empty()
        radio.audio_sample_rate = 16000
        broadcaster.invalidate_codec_state()
        await _inject(bus, [b"\x00\x20" * 320], queue=cable, expect_frames=1)
        cable.get_nowait()
        assert len(_drain(listener)) == 1
        assert created[1].closes == 1
        assert len(created[2].inputs) == 1
    finally:
        await broadcaster.unsubscribe(listener)
        await broadcaster.unsubscribe(cable)
    assert all(p.closes == 1 for p in created)
    assert not broadcaster._client_opus_pcm_buffers


@pytest.mark.parametrize("failure", ["raise", "length", "nan"])
async def test_listening_process_failure_reports_error_and_keeps_raw_delivery(
    failure: str,
) -> None:
    import json
    import numpy as np

    class Broken(_ListeningGain):
        def process(self, samples: Any, sample_rate: int) -> Any:
            if failure == "raise":
                raise RuntimeError("private provider detail")
            if failure == "length":
                return samples[:-1]
            return samples * np.nan

    pipeline = Broken()
    radio, bus = _make_radio(AudioCodec.PCM_1CH_16BIT)
    broadcaster = AudioBroadcaster(radio, listening_pipeline_factory=lambda: pipeline)
    ws = _make_ws()
    listener = await broadcaster.subscribe(ws=ws, rx_noise_suppression=True)
    cable = await broadcaster.subscribe(ws=_make_ws())
    raw = b"\x00\x20" * 960
    try:
        await _inject(bus, [raw], queue=cable, expect_frames=1)
        assert listener.get_nowait()[AUDIO_HEADER_SIZE:] == raw
        assert cable.get_nowait()[AUDIO_HEADER_SIZE:] == raw
        await asyncio.gather(*tuple(broadcaster._ack_tasks))
        ack = json.loads(ws.send_text.await_args.args[0])
        assert ack["rx_noise_suppression"] == {
            "supported": True,
            "applied": False,
            "error": "provider_error",
        }
        assert pipeline.closes == 1
        await _inject(bus, [raw], queue=cable, expect_frames=1)
        assert listener.get_nowait()[AUDIO_HEADER_SIZE:] == raw
    finally:
        await broadcaster.unsubscribe(listener)
        await broadcaster.unsubscribe(cable)


async def test_listening_opus_decoder_history_survives_toggle_and_variable_packets() -> (
    None
):
    import numpy as np
    from rigplane.audio._transcoder import create_pcm_opus_transcoder

    radio, bus = _make_radio(AudioCodec.OPUS_1CH)
    created: list[_ListeningGain] = []

    def factory() -> _ListeningGain:
        p = _ListeningGain()
        created.append(p)
        return p

    broadcaster = AudioBroadcaster(radio, listening_pipeline_factory=factory)
    listener = await broadcaster.subscribe(
        ws=_make_ws(), preferred_rx_codec=AUDIO_CODEC_PCM16
    )
    cable = await broadcaster.subscribe(ws=_make_ws())
    reference = create_pcm_opus_transcoder(sample_rate=48000, channels=1)
    encoders = {ms: create_pcm_opus_transcoder(frame_ms=ms) for ms in (10, 20, 40, 60)}
    decoded: list[bytes] = []
    try:
        with patch(
            _FACTORY, side_effect=AssertionError("default off decoded Opus")
        ) as conversion:
            await _inject(bus, [b"native-opus"], queue=cable, expect_frames=1)
            assert cable.get_nowait()[AUDIO_HEADER_SIZE:] == b"native-opus"
            assert listener.get_nowait()[AUDIO_HEADER_SIZE:] == b"native-opus"
            conversion.assert_not_called()
        for index, (ms, enabled) in enumerate(
            ((20, True), (40, False), (10, True), (60, True), (10, True))
        ):
            broadcaster.configure_client_listening(listener, enabled)
            pcm = (
                (np.sin(np.arange(48 * ms) * 0.07 + index) * 8000)
                .astype("<i2")
                .tobytes()
            )
            packet = encoders[ms].pcm_to_opus(pcm)
            expected = reference.opus_to_pcm(packet, variable_frame=True)
            await _inject(bus, [packet], queue=cable, expect_frames=1)
            assert cable.get_nowait()[AUDIO_HEADER_SIZE:] == packet
            if enabled:
                decoded.append(expected)
                frames = _drain(listener)
                assert all(
                    codec == AUDIO_CODEC_PCM16 and duration == 20
                    for codec, duration, _ in frames
                )
            else:
                assert listener.get_nowait()[AUDIO_HEADER_SIZE:] == packet
                assert created[0].closes == 1
        assert len(created) == 2
        observed = np.concatenate(created[1].inputs)
        expected_samples = (
            np.frombuffer(b"".join(decoded[1:]), dtype="<i2").astype(np.float32)
            / 32768.0
        )
        np.testing.assert_array_equal(observed, expected_samples)
        decoder = broadcaster._listening_opus_decoder
        assert decoder is not None
        broadcaster._refresh_codec_state()
        assert broadcaster._listening_opus_decoder is None
        assert created[1].closes == 1
    finally:
        await broadcaster.unsubscribe(listener)
        await broadcaster.unsubscribe(cable)
    assert broadcaster._listening_opus_decoder is None


@pytest.mark.parametrize("boundary", ["decode", "encode"])
async def test_listening_codec_failure_reports_error_without_touching_other_clients(
    boundary: str,
) -> None:
    import json

    source = AudioCodec.OPUS_1CH if boundary == "decode" else AudioCodec.PCM_1CH_16BIT
    radio, bus = _make_radio(source)
    pipeline = _ListeningGain()
    broadcaster = AudioBroadcaster(radio, listening_pipeline_factory=lambda: pipeline)
    ws = _make_ws()
    listener = await broadcaster.subscribe(
        ws=ws, preferred_rx_codec=AUDIO_CODEC_OPUS, rx_noise_suppression=True
    )
    cable = await broadcaster.subscribe(
        ws=_make_ws(), preferred_rx_codec=AUDIO_CODEC_PCM16
    )
    raw = b"bad-native-opus" if boundary == "decode" else b"\x00\x20" * 960
    try:
        with patch(_FACTORY, side_effect=RuntimeError("codec unavailable")):
            await _inject(bus, [raw], queue=cable, expect_frames=1)
        assert cable.get_nowait()[AUDIO_HEADER_SIZE:] == raw
        frame = listener.get_nowait()
        assert frame[AUDIO_HEADER_SIZE:] == raw
        assert frame[1] == (
            AUDIO_CODEC_OPUS if boundary == "decode" else AUDIO_CODEC_PCM16
        )
        await asyncio.gather(*tuple(broadcaster._ack_tasks))
        assert json.loads(ws.send_text.await_args.args[0])["rx_noise_suppression"] == {
            "supported": True,
            "applied": False,
            "error": "provider_error",
        }
        assert pipeline.closes == 1
    finally:
        await broadcaster.unsubscribe(listener)
        await broadcaster.unsubscribe(cable)


async def test_listening_adaptive_format_switch_resets_partial_pcm_and_provider() -> (
    None
):
    from rigplane.audio._transcoder import create_pcm_opus_transcoder

    radio, bus = _make_radio(AudioCodec.PCM_1CH_16BIT)
    created: list[_ListeningGain] = []

    def factory() -> _ListeningGain:
        pipeline = _ListeningGain()
        created.append(pipeline)
        return pipeline

    broadcaster = AudioBroadcaster(
        radio, adaptive_egress=True, listening_pipeline_factory=factory
    )
    broadcaster._adaptive_monotonic = lambda: 1000.0
    listener = await broadcaster.subscribe(
        ws=_make_ws(), preferred_rx_codec=AUDIO_CODEC_OPUS, rx_noise_suppression=True
    )
    cable = await broadcaster.subscribe(ws=_make_ws())
    client_id = id(listener)
    try:
        await _inject(bus, [b"\x00\x40" * 480], queue=cable, expect_frames=1)
        cable.get_nowait()
        assert listener.empty()
        broadcaster._adaptive_switch(
            client_id, broadcaster._client_adaptive[client_id], AUDIO_CODEC_OPUS, 1000.0
        )
        assert created[0].closes == 1
        assert client_id not in broadcaster._client_opus_pcm_buffers
        await _inject(bus, [b"\x00\x20" * 960], queue=cable, expect_frames=1)
        assert len(created[1].inputs) == 1
        assert (created[1].inputs[0] == 0.25).all()
        frame = listener.get_nowait()
        assert frame[1] == AUDIO_CODEC_OPUS
        decoded = create_pcm_opus_transcoder().opus_to_pcm(frame[AUDIO_HEADER_SIZE:])
        assert len(decoded) == 1920
    finally:
        await broadcaster.unsubscribe(listener)
        await broadcaster.unsubscribe(cable)
