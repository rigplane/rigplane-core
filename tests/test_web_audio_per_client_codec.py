"""Per-connection web egress codecs (MOR-584, ADR §3.6 problem P11).

Falsification suite: the broadcaster must encode egress PER CLIENT — a
PCM16-preferring browser must not force PCM16 onto a concurrently
connected Opus client (the old aggregate ``_web_codec`` did exactly
that). The PCM spine (bus → DSP → taps → bridge) stays PCM and never
grows an encoder (T1a digital-path invariant): only browser WS clients
get per-client codecs.
"""

from __future__ import annotations

import asyncio
import json
import struct
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from test_web_audio_session_rx import _SessionLanRadio
from test_web_server import (
    _close_ws,
    _ws_connect,
    _ws_recv_frame,
    _ws_send_text,
)

from rigplane.audio import AudioPacket
from rigplane.audio._transcoder import create_pcm_opus_transcoder
from rigplane.audio.media_clock import MediaSpan
from rigplane.audio.media_wire import MSG_TYPE_AUDIO_RX_TIMED, TimedRxReader
from rigplane.audio_bus import AudioBus
from rigplane.profiles import resolve_radio_profile
from rigplane.core.exceptions import AudioCodecBackendError
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import StateStore
from rigplane.radio_protocol import AudioCapable
from rigplane.testing.timing import await_until
from rigplane.types import AudioCodec
from rigplane.web.handlers import AudioBroadcaster, AudioHandler
from rigplane.web.handlers.audio import (
    AudioRxFormat,
    ListeningSettings,
    RxNoiseSuppressionStatus,
    parse_rx_noise_suppression_request,
    rx_noise_suppression_status,
)
from rigplane.web.protocol import (
    AUDIO_CODEC_OPUS,
    AUDIO_CODEC_PCM16,
    AUDIO_HEADER_SIZE,
    MSG_TYPE_AUDIO_RX,
    encode_audio_frame,
)
from rigplane.web.server import WebConfig, WebServer
from rigplane.ws import WS_OP_BINARY, WS_OP_TEXT, WebSocketConnection

# 20 ms @ 48 kHz mono s16le.
PCM_PAYLOAD = b"\x01\x02" * 960


def _make_radio(
    codec: AudioCodec | None = AudioCodec.PCM_1CH_16BIT,
    sample_rate: int | None = 48000,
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


class _FakeTranscoder:
    """Stands in for PcmOpusTranscoder — native libopus may be absent."""

    def __init__(self) -> None:
        self.frames: list[bytes] = []

    def set_opus_bitrate(self, bps: int) -> None:
        assert bps in (64000, 128000)

    def pcm_to_opus(self, pcm: bytes) -> bytes:
        self.frames.append(bytes(pcm))
        return b"opus-frame"


async def _inject(bus: AudioBus, *queues: Any, payload: bytes = PCM_PAYLOAD) -> None:
    """Deliver one radio packet, then wait for the relay fan-out to land.

    ``bus._on_opus_packet`` hands the packet to the broadcaster's relay
    task synchronously; the relay fans out onto each client's queue on a
    later loop turn. The wait is on that real delivery event (frames
    landing in the given client queues), never on wall time.
    """
    pkt = MagicMock()
    pkt.data = payload
    bus._on_opus_packet(pkt)
    for queue in queues:
        assert await await_until(lambda: not queue.empty())


class TestPerClientEgressCodec:
    async def test_mixed_clients_each_receive_their_own_codec(self) -> None:
        """Two concurrent clients: PCM16-preferring must NOT force PCM16
        on the Opus-preferring one (the aggregate-_web_codec regression)."""
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        h_pcm = AudioHandler(_make_ws(), radio, broadcaster)
        h_opus = AudioHandler(_make_ws(), radio, broadcaster)
        created: list[_FakeTranscoder] = []

        def _factory(**_kwargs: Any) -> _FakeTranscoder:
            t = _FakeTranscoder()
            created.append(t)
            return t

        with patch(
            "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
            side_effect=_factory,
        ):
            await h_pcm._start_rx(preferred_rx_codec=AUDIO_CODEC_PCM16)
            await h_opus._start_rx(preferred_rx_codec=AUDIO_CODEC_OPUS)
            await _inject(bus, h_pcm._frame_queue, h_opus._frame_queue)

        f_pcm = h_pcm._frame_queue.get_nowait()
        f_opus = h_opus._frame_queue.get_nowait()
        assert f_pcm[1] == AUDIO_CODEC_PCM16
        assert f_pcm[AUDIO_HEADER_SIZE:] == PCM_PAYLOAD
        assert f_opus[1] == AUDIO_CODEC_OPUS, (
            "PCM16 client forced PCM16 onto the Opus client — egress "
            "must be per-connection (MOR-584)"
        )
        assert f_opus[AUDIO_HEADER_SIZE:] == b"opus-frame"
        # One dedicated encoder, fed the shared post-DSP PCM frame.
        assert len(created) == 1
        assert created[0].frames == [PCM_PAYLOAD]
        # Both frames stem from the same packet → same sequence number.
        seq_pcm = struct.unpack_from("<H", f_pcm, 2)[0]
        seq_opus = struct.unpack_from("<H", f_opus, 2)[0]
        assert seq_pcm == seq_opus

    async def test_single_default_client_pcm16_frame_byte_identical(self) -> None:
        """The common case — one browser, no preference — stays byte-
        identical to the pre-MOR-584 wire format, and no encoder pool
        entry is ever created. The bare (non-async) ws mock also proves
        a legacy client that cannot take the audio_format ack still
        streams."""
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        handler = AudioHandler(MagicMock(spec=WebSocketConnection), radio, broadcaster)
        await handler._start_rx()
        await _inject(bus, handler._frame_queue)

        frame = handler._frame_queue.get_nowait()
        expected = encode_audio_frame(
            MSG_TYPE_AUDIO_RX, AUDIO_CODEC_PCM16, 0, 480, 1, 20, PCM_PAYLOAD
        )
        assert frame == expected
        assert broadcaster._client_opus_transcoders == {}

    async def test_pcm_spine_and_bridge_path_never_get_an_encoder(self) -> None:
        """T1a boundary: the post-DSP tap (FFT scope) and a bus
        subscriber (how the AudioBridge consumes RX, upstream of the
        broadcaster) both see raw PCM; the encoder pool is keyed by WS
        client id only."""
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        tap_frames: list[bytes] = []
        broadcaster.set_pcm_tap(tap_frames.append)
        bridge_sub = bus.subscribe(name="audio-bridge")
        await bridge_sub.start()
        handler = AudioHandler(_make_ws(), radio, broadcaster)
        with patch(
            "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
            return_value=_FakeTranscoder(),
        ):
            await handler._start_rx(preferred_rx_codec=AUDIO_CODEC_OPUS)
            await _inject(bus, handler._frame_queue)

        assert tap_frames == [PCM_PAYLOAD]
        bridge_pkt = bridge_sub.get_nowait()
        assert bridge_pkt is not None and bridge_pkt.data == PCM_PAYLOAD
        assert set(broadcaster._client_opus_transcoders) == {
            id(handler._frame_queue)
        }, "encoders must exist for browser WS clients only (T1a)"
        bridge_sub.stop()

    async def test_disconnect_tears_down_client_encoder(self) -> None:
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        handler = AudioHandler(_make_ws(), radio, broadcaster)
        with patch(
            "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
            return_value=_FakeTranscoder(),
        ):
            await handler._start_rx(preferred_rx_codec=AUDIO_CODEC_OPUS)
            await _inject(bus, handler._frame_queue)
        assert len(broadcaster._client_opus_transcoders) == 1

        await broadcaster.unsubscribe(handler._frame_queue)
        assert broadcaster._client_opus_transcoders == {}
        assert broadcaster._client_rx_codec == {}

    async def test_reap_dead_clients_tears_down_client_encoder(self) -> None:
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        ws = _make_ws()
        handler = AudioHandler(ws, radio, broadcaster)
        with patch(
            "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
            return_value=_FakeTranscoder(),
        ):
            await handler._start_rx(preferred_rx_codec=AUDIO_CODEC_OPUS)
            await _inject(bus, handler._frame_queue)
        assert len(broadcaster._client_opus_transcoders) == 1

        ws.is_alive.return_value = False
        assert await broadcaster.reap_dead_clients() == 1
        assert broadcaster._client_opus_transcoders == {}
        assert broadcaster._client_rx_codec == {}

    async def test_opus_native_radio_passes_through_for_all_clients(self) -> None:
        """Opus-native radios (IC-705) stay un-decoded passthrough for
        every client regardless of preference — there is no PCM to
        re-encode (issue #762), so no pool encoder is created either."""
        radio, bus = _make_radio(codec=AudioCodec.OPUS_1CH)
        broadcaster = AudioBroadcaster(radio)
        handler = AudioHandler(_make_ws(), radio, broadcaster)
        await handler._start_rx(preferred_rx_codec=AUDIO_CODEC_PCM16)
        opus_payload = b"\x42" * 120
        await _inject(bus, handler._frame_queue, payload=opus_payload)

        frame = handler._frame_queue.get_nowait()
        assert frame[1] == AUDIO_CODEC_OPUS
        assert frame[AUDIO_HEADER_SIZE:] == opus_payload
        assert broadcaster._client_opus_transcoders == {}


class TestAudioFormatAck:
    async def test_ack_sent_with_negotiated_format(self) -> None:
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        ws = _make_ws()
        handler = AudioHandler(ws, radio, broadcaster)
        with patch(
            "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
            return_value=_FakeTranscoder(),
        ):
            await handler._start_rx(preferred_rx_codec=AUDIO_CODEC_OPUS)

        sent = [json.loads(c.args[0]) for c in ws.send_text.await_args_list]
        acks = [m for m in sent if m.get("type") == "audio_format"]
        assert acks == [
            {
                "type": "audio_format",
                "codec": "opus",
                "sample_rate": 48000,
                "channels": 1,
                "frame_ms": 20,
                "rx_noise_suppression": {
                    "supported": False,
                    "applied": False,
                    "error": "unavailable",
                },
            }
        ]

    async def test_default_client_ack_reports_pcm16(self) -> None:
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        ws = _make_ws()
        handler = AudioHandler(ws, radio, broadcaster)
        await handler._start_rx()

        sent = [json.loads(c.args[0]) for c in ws.send_text.await_args_list]
        acks = [m for m in sent if m.get("type") == "audio_format"]
        assert len(acks) == 1
        assert acks[0]["codec"] == "pcm16"

    async def test_ack_send_failure_does_not_break_rx(self) -> None:
        """An old client may close the text path or choke on the ack —
        absence of ack handling must not affect frame delivery."""
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        ws = _make_ws()
        ws.send_text = AsyncMock(side_effect=RuntimeError("legacy client"))
        handler = AudioHandler(ws, radio, broadcaster)
        await handler._start_rx()
        await _inject(bus, handler._frame_queue)

        frame = handler._frame_queue.get_nowait()
        assert frame[1] == AUDIO_CODEC_PCM16
        assert frame[AUDIO_HEADER_SIZE:] == PCM_PAYLOAD


def _suppression_ack(ws: MagicMock) -> dict[str, Any]:
    messages = [json.loads(c.args[0]) for c in ws.send_text.await_args_list]
    return [m for m in messages if m["type"] == "audio_format"][-1][
        "rx_noise_suppression"
    ]


class _ListeningPipeline:
    required_sample_rate: int | None = None

    def __init__(self) -> None:
        self.resets = 0
        self.closes = 0

    def process(self, samples: np.ndarray, sample_rate: int) -> np.ndarray:
        return -samples

    def reset(self) -> None:
        self.resets += 1

    def close(self) -> None:
        self.closes += 1


def _observe(store: StateStore, path: FieldPath, value: object) -> None:
    store.apply_current(
        Observation(
            path=path,
            value=value,
            timestamp_monotonic=1.0,  # ordering only; no reader ages it
            source=SourceMetadata(source="poll_response", provider="test"),
        )
    )


def _seed_voice(store: StateStore) -> None:
    _observe(store, FieldPath.global_("slow_state", "active"), "MAIN")
    _observe(store, FieldPath.active("0", "freq_mode", "mode"), "USB")
    _observe(store, FieldPath.active("0", "freq_mode", "data_mode"), 0)


def _voice_store() -> StateStore:
    store = StateStore()
    _seed_voice(store)
    return store


class TestListeningContract:
    async def test_configurable_provider_follows_the_heard_receiver(self) -> None:
        radio, bus = _make_radio(codec=AudioCodec.PCM_2CH_16BIT)
        radio.capabilities.add("lan_dual_rx_audio_routing")
        radio.send_civ = AsyncMock()
        store = _voice_store()
        sub_mode = FieldPath.active("1", "freq_mode", "mode")
        sub_data = FieldPath.active("1", "freq_mode", "data_mode")
        _observe(store, sub_mode, "CW-L")
        settings_received: list[tuple[int, int]] = []

        class Provider:
            supports_settings = True

            def __call__(
                self, *, strength: int = 100, pause_suppression: int = 0
            ) -> _ListeningPipeline:
                settings_received.append((strength, pause_suppression))
                return _ListeningPipeline()

        broadcaster = AudioBroadcaster(
            radio, state_store=store, listening_pipeline_factory=Provider()
        )
        ws = _make_ws()
        handler = AudioHandler(ws, radio, broadcaster)
        await handler._handle_control(
            {
                "type": "audio_start",
                "focus": "sub",
                "rx_noise_suppression": True,
                "rx_noise_suppression_settings": {
                    "strength": 60,
                    "pause_suppression": 25,
                },
            }
        )
        queue = handler._frame_queue
        packet = struct.pack("<hh", 100, 200) * 960

        async def payload() -> bytes:
            await _inject(bus, queue, payload=packet)
            return queue.get_nowait()[AUDIO_HEADER_SIZE:]

        assert _suppression_ack(ws)["error"] == "voice_mode_required"
        assert await payload() == packet
        assert settings_received == []
        _observe(store, sub_mode, "FM-N")
        _observe(store, sub_data, 0)
        assert await payload() == struct.pack("<hh", 100, -200) * 960
        assert settings_received == [(60, 25)]

        await handler._handle_control(
            {
                "type": "audio_config",
                "rx_noise_suppression": True,
                "rx_noise_suppression_settings": {
                    "strength": 0,
                    "pause_suppression": 100,
                },
            }
        )
        assert settings_received[-1] == (0, 100)
        _observe(store, sub_data, 1)
        assert await payload() == packet
        _observe(store, sub_mode, "unknown")
        _observe(store, sub_data, 0)
        assert await payload() == packet
        _observe(store, sub_mode, "AM")
        assert await payload() == struct.pack("<hh", 100, -200) * 960
        assert settings_received == [(60, 25), (0, 100), (0, 100)]
        await handler._stop_rx()

    async def test_cli_provider_reaches_web_subscriber(self) -> None:
        from rigplane.cli import _build_parser, _cmd_web
        from rigplane.web.server import WebConfig, WebServer

        assert WebConfig().listening_pipeline_factory is None
        factory = MagicMock(side_effect=_ListeningPipeline)
        servers: list[WebServer] = []

        def make_server(radio: Any, config: WebConfig) -> WebServer:
            server = WebServer(None, config)
            server.serve_forever = AsyncMock(side_effect=asyncio.CancelledError)
            servers.append(server)
            return server

        args = _build_parser().parse_args(["web", "--no-rigctld", "--no-tci"])
        args.web_bridge = None
        radio, _ = _make_radio()
        with (
            patch("rigplane.web.server.WebServer", side_effect=make_server),
            patch("rigplane.cli._detect_loopback_hint", return_value=None),
        ):
            assert await _cmd_web(radio, args, listening_pipeline_factory=factory) == 0
        ws = _make_ws()
        broadcaster = servers[0]._audio_broadcaster
        assert broadcaster._listening_pipeline_factory is factory
        handler = AudioHandler(ws, None, broadcaster)
        await handler._handle_control(
            {"type": "audio_start", "rx_noise_suppression": True}
        )
        assert _suppression_ack(ws) == {
            "supported": True,
            "applied": False,
            "error": "unavailable",
        }
        factory.assert_not_called()
        await handler._stop_rx()

    @pytest.mark.parametrize("with_provider", [False, True])
    async def test_default_off(self, with_provider: bool) -> None:
        radio, bus = _make_radio()
        factory = MagicMock(side_effect=_ListeningPipeline) if with_provider else None
        broadcaster = AudioBroadcaster(
            radio, state_store=_voice_store(), listening_pipeline_factory=factory
        )
        ws = _make_ws()
        handler = AudioHandler(ws, radio, broadcaster)
        await handler._handle_control({"type": "audio_start"})
        assert _suppression_ack(ws) == {
            "supported": with_provider,
            "applied": False,
            "error": None if with_provider else "unavailable",
        }
        assert not broadcaster._client_listening[id(handler._frame_queue)].requested
        if factory is not None:
            factory.assert_not_called()
        await handler._stop_rx()

    @pytest.mark.parametrize("value", [None, 0, 1, "true", "false", [], {}])
    @pytest.mark.parametrize("message_type", ["audio_start", "audio_config"])
    async def test_strict_bool(self, value: Any, message_type: str) -> None:
        radio, _ = _make_radio()
        broadcaster = AudioBroadcaster(
            radio,
            state_store=_voice_store(),
            listening_pipeline_factory=_ListeningPipeline,
        )
        ws = _make_ws()
        handler = AudioHandler(ws, radio, broadcaster)
        await handler._handle_control(
            {"type": "audio_start", "rx_noise_suppression": True}
        )
        queue = handler._frame_queue
        ws.send_text.reset_mock()
        await handler._handle_control(
            {"type": message_type, "rx_noise_suppression": value}
        )
        reply = json.loads(ws.send_text.await_args.args[0])
        assert reply["type"] == "error"
        assert reply["code"] == "invalid_type"
        assert reply["field"] == "rx_noise_suppression"
        assert handler._frame_queue is queue
        assert broadcaster._client_listening[id(queue)].requested is True
        await handler._stop_rx()

    async def test_mono_live_toggle_filters_only_the_opted_in_listener(self) -> None:
        radio, bus = _make_radio(sample_rate=None)
        created: list[_ListeningPipeline] = []

        async def start_rx(*_args: Any, **_kwargs: Any) -> None:
            radio.audio_sample_rate = 48000

        def factory() -> _ListeningPipeline:
            pipeline = _ListeningPipeline()
            created.append(pipeline)
            return pipeline

        radio.start_audio_rx_opus.side_effect = start_rx
        broadcaster = AudioBroadcaster(
            radio, state_store=_voice_store(), listening_pipeline_factory=factory
        )
        ws = _make_ws()
        handler = AudioHandler(ws, radio, broadcaster)
        other = AudioHandler(_make_ws(), radio, broadcaster)
        await handler._handle_control({"type": "audio_start"})
        await other._handle_control({"type": "audio_start"})
        # A listening-only config must not consult controller or dual-RX routing.
        handler._controller = MagicMock()
        handler._controller_ticket = MagicMock()
        handler._controller.validate.side_effect = AssertionError("radio command path")
        await handler._handle_control(
            {
                "type": "audio_config",
                "rx_noise_suppression": True,
                "rx_noise_suppression_settings": {
                    "strength": 80,
                    "pause_suppression": 15,
                },
            }
        )
        assert _suppression_ack(ws) == {
            "supported": True,
            "applied": True,
            "error": None,
        }
        state = broadcaster._client_listening[id(handler._frame_queue)]
        assert state.requested and list(state.pipelines.values()) == created
        assert len(created) == 1 and created[0].resets == 1
        assert not broadcaster._client_listening[id(other._frame_queue)].requested
        tap_frames: list[bytes] = []
        broadcaster.set_pcm_tap(tap_frames.append)
        await _inject(bus, handler._frame_queue, other._frame_queue)
        processed = struct.pack("<h", -513) * 960
        assert handler._frame_queue.get_nowait()[AUDIO_HEADER_SIZE:] == processed
        assert other._frame_queue.get_nowait()[AUDIO_HEADER_SIZE:] == PCM_PAYLOAD
        assert tap_frames == [PCM_PAYLOAD]
        broadcaster.set_pcm_tap(None)
        await handler._handle_control(
            {"type": "audio_config", "rx_noise_suppression": False}
        )
        assert _suppression_ack(ws)["applied"] is False
        assert not state.requested and not state.pipelines
        assert created[0].closes == 1
        await handler._stop_rx()
        await other._stop_rx()

    async def test_stereo_filters_channels_before_opus_reframing(self) -> None:
        radio, bus = _make_radio(codec=AudioCodec.PCM_2CH_16BIT)
        main, sub = _ListeningPipeline(), _ListeningPipeline()
        sub.process = MagicMock(side_effect=lambda samples, rate: samples / 2)
        factory = MagicMock(side_effect=[main, sub])
        broadcaster = AudioBroadcaster(
            radio, state_store=_voice_store(), listening_pipeline_factory=factory
        )
        opus, raw = (
            AudioHandler(_make_ws(), radio, broadcaster),
            AudioHandler(_make_ws(), radio, broadcaster),
        )
        encoder = _FakeTranscoder()
        await opus._start_rx(
            preferred_rx_codec=AUDIO_CODEC_OPUS, rx_noise_suppression=True
        )
        await raw._start_rx(preferred_rx_codec=AUDIO_CODEC_PCM16)
        packet = struct.pack("<hh", 1024, 2048) * 320
        with patch(
            "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
            return_value=encoder,
        ):
            for index in range(3):
                await _inject(bus, raw._frame_queue, payload=packet)
                assert raw._frame_queue.get_nowait()[AUDIO_HEADER_SIZE:] == packet
                assert opus._frame_queue.empty() is (index < 2)
        frame = opus._frame_queue.get_nowait()
        assert frame[1] == AUDIO_CODEC_OPUS
        assert frame[7] == 20
        assert encoder.frames == [struct.pack("<hh", -1024, 1024) * 960]
        await opus._stop_rx()
        await raw._stop_rx()

    async def test_real_opus_decodes_to_filtered_pcm(self) -> None:
        try:
            decoder = create_pcm_opus_transcoder(
                sample_rate=48000, channels=1, frame_ms=20
            )
        except AudioCodecBackendError:
            pytest.skip("native libopus unavailable")

        pipeline = _ListeningPipeline()
        pipeline.process = MagicMock(
            side_effect=lambda samples, rate: np.zeros_like(samples)
        )
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(
            radio,
            state_store=_voice_store(),
            listening_pipeline_factory=lambda: pipeline,
        )
        handler = AudioHandler(_make_ws(), radio, broadcaster)
        await handler._start_rx(
            preferred_rx_codec=AUDIO_CODEC_OPUS, rx_noise_suppression=True
        )
        tone = (10000 * np.sin(np.arange(960) * (2 * np.pi * 1000 / 48000))).astype(
            "<i2"
        )
        try:
            await _inject(bus, handler._frame_queue, payload=tone.tobytes())
            frame = handler._frame_queue.get_nowait()
            assert frame[1] == AUDIO_CODEC_OPUS
            pcm = np.frombuffer(
                decoder.opus_to_pcm(frame[AUDIO_HEADER_SIZE:]), dtype="<i2"
            )
            assert pcm.size == tone.size
            assert np.max(np.abs(pcm.astype(np.int32))) < 64
        finally:
            await handler._stop_rx()

    @pytest.mark.parametrize(
        ("codec", "rate", "reason"),
        [
            (AudioCodec.OPUS_1CH, 48000, "codec_unsupported"),
            (AudioCodec.OPUS_1CH, None, "unavailable"),
            (AudioCodec.PCM_1CH_16BIT, 44100, "sample_rate_unsupported"),
            (None, 48000, "unavailable"),
            (AudioCodec.PCM_1CH_16BIT, None, "unavailable"),
            (AudioCodec.PCM_1CH_8BIT, 48000, "unavailable"),
        ],
    )
    async def test_refuses_unsupported_source_with_reason(
        self, codec: AudioCodec | None, rate: int | None, reason: str
    ) -> None:
        radio, bus = _make_radio()

        async def start_rx(*_args: Any, **_kwargs: Any) -> None:
            # The requested format can differ from the format after RX opens.
            radio.audio_codec = codec
            radio.audio_sample_rate = rate

        radio.start_audio_rx_opus.side_effect = start_rx
        pipeline = _ListeningPipeline()
        pipeline.required_sample_rate = 48000
        factory = MagicMock(return_value=pipeline)
        broadcaster = AudioBroadcaster(
            radio, state_store=_voice_store(), listening_pipeline_factory=factory
        )
        ws = _make_ws()
        handler = AudioHandler(ws, radio, broadcaster)
        await handler._start_rx(
            preferred_rx_codec=AUDIO_CODEC_PCM16, rx_noise_suppression=True
        )
        assert _suppression_ack(ws) == {
            "supported": True,
            "applied": False,
            "error": reason,
        }
        await _inject(bus, handler._frame_queue)
        frame = handler._frame_queue.get_nowait()
        expected_codec = (
            AUDIO_CODEC_OPUS if codec == AudioCodec.OPUS_1CH else AUDIO_CODEC_PCM16
        )
        assert frame[1] == expected_codec
        assert frame[AUDIO_HEADER_SIZE:] == PCM_PAYLOAD
        expected_instances = 1 if reason == "sample_rate_unsupported" else 0
        assert factory.call_count == pipeline.closes == expected_instances
        await handler._stop_rx()

    @pytest.mark.parametrize("failure", ["length", "exception"])
    async def test_process_failure_acks_and_continues_raw(self, failure: str) -> None:
        radio, bus = _make_radio()
        pipeline = _ListeningPipeline()
        if failure == "length":
            pipeline.process = MagicMock(side_effect=lambda samples, rate: samples[:-1])
        else:
            pipeline.process = MagicMock(
                side_effect=RuntimeError("private provider detail")
            )
        broadcaster = AudioBroadcaster(
            radio,
            state_store=_voice_store(),
            listening_pipeline_factory=lambda: pipeline,
        )
        ws = _make_ws()
        handler = AudioHandler(ws, radio, broadcaster)
        await handler._start_rx(rx_noise_suppression=True)
        assert _suppression_ack(ws)["applied"] is True
        for _ in range(2):
            await _inject(bus, handler._frame_queue)
            assert handler._frame_queue.get_nowait()[AUDIO_HEADER_SIZE:] == PCM_PAYLOAD
        assert await await_until(
            lambda: _suppression_ack(ws)["error"] == "provider_error"
        )
        assert _suppression_ack(ws)["applied"] is False
        assert pipeline.closes == 1
        pipeline.process.assert_called_once()
        await handler._stop_rx()

    @pytest.mark.parametrize("detach", [False, True])
    async def test_deferred_refresh_ack_skips_disabled_and_detached_listener(
        self, detach: bool
    ) -> None:
        radio, _ = _make_radio()
        broadcaster = AudioBroadcaster(
            radio,
            state_store=_voice_store(),
            listening_pipeline_factory=_ListeningPipeline,
        )
        ws = _make_ws()
        handler = AudioHandler(ws, radio, broadcaster)
        await handler._start_rx(rx_noise_suppression=True)
        ws.send_text.reset_mock()
        radio.audio_codec = AudioCodec.PCM_2CH_16BIT
        broadcaster._refresh_codec_state()
        pending = tuple(broadcaster._ack_tasks)
        assert pending
        if detach:
            await handler._stop_rx()
            await asyncio.gather(*pending)
            ws.send_text.assert_not_awaited()
        else:
            await handler._handle_control(
                {"type": "audio_config", "rx_noise_suppression": False}
            )
            await asyncio.gather(*pending)
            ws.send_text.assert_awaited_once()
            assert _suppression_ack(ws)["applied"] is False
            await handler._stop_rx()

    async def test_missing_provider_never_applies_request(self) -> None:
        radio, _ = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        ws = _make_ws()
        handler = AudioHandler(ws, radio, broadcaster)
        for message_type in ("audio_start", "audio_config"):
            await handler._handle_control(
                {"type": message_type, "rx_noise_suppression": True}
            )
            assert _suppression_ack(ws) == {
                "supported": False,
                "applied": False,
                "error": "unavailable",
            }
            assert broadcaster._client_listening[id(handler._frame_queue)].requested
        await handler._stop_rx()

    @pytest.mark.parametrize("failure", ["create", "reset"])
    @pytest.mark.parametrize("message_type", ["audio_start", "audio_config"])
    async def test_provider_error_closes_partial_channel_set(
        self, failure: str, message_type: str
    ) -> None:
        radio, _ = _make_radio(codec=AudioCodec.PCM_2CH_16BIT)
        first, second = _ListeningPipeline(), _ListeningPipeline()
        if failure == "reset":
            second.reset = MagicMock(side_effect=RuntimeError("provider detail"))
        factory = MagicMock(
            side_effect=[
                first,
                RuntimeError("provider detail") if failure == "create" else second,
            ]
        )
        broadcaster = AudioBroadcaster(
            radio, state_store=_voice_store(), listening_pipeline_factory=factory
        )
        ws = _make_ws()
        handler = AudioHandler(ws, radio, broadcaster)
        if message_type == "audio_config":
            await handler._handle_control({"type": "audio_start"})
        await handler._handle_control(
            {"type": message_type, "rx_noise_suppression": True}
        )
        assert _suppression_ack(ws) == {
            "supported": True,
            "applied": False,
            "error": "provider_error",
        }
        assert first.closes == 1
        assert second.closes == (1 if failure == "reset" else 0)
        assert not broadcaster._client_listening[id(handler._frame_queue)].pipelines
        await handler._stop_rx()

    @pytest.mark.parametrize("teardown", ["stop", "reap", "rearm"])
    async def test_owned_channels_close_on_teardown(self, teardown: str) -> None:
        radio, _ = _make_radio(codec=AudioCodec.PCM_2CH_16BIT)
        created = [_ListeningPipeline(), _ListeningPipeline()]
        broadcaster = AudioBroadcaster(
            radio,
            state_store=_voice_store(),
            listening_pipeline_factory=MagicMock(side_effect=created),
        )
        ws = _make_ws()
        handler = AudioHandler(ws, radio, broadcaster)
        await handler._handle_control(
            {"type": "audio_start", "rx_noise_suppression": True}
        )
        assert _suppression_ack(ws)["applied"] is True
        assert [p.resets for p in created] == [1, 1]
        old_id = id(handler._frame_queue)
        created[0].close = MagicMock(side_effect=RuntimeError("close failed"))
        if teardown == "reap":
            ws.is_alive.return_value = False
            assert await broadcaster.reap_dead_clients() == 1
        elif teardown == "rearm":
            await handler._handle_control({"type": "audio_start"})
            assert _suppression_ack(ws)["applied"] is False
        else:
            await handler._handle_control({"type": "audio_stop"})
        created[0].close.assert_called_once()
        assert created[1].closes == 1
        assert old_id not in broadcaster._client_listening
        await handler._stop_rx()

    async def test_absent_live_flag_turns_off(self) -> None:
        radio, _ = _make_radio()
        broadcaster = AudioBroadcaster(
            radio,
            state_store=_voice_store(),
            listening_pipeline_factory=_ListeningPipeline,
        )
        ws = _make_ws()
        handler = AudioHandler(ws, radio, broadcaster)
        await handler._handle_control(
            {"type": "audio_start", "rx_noise_suppression": True}
        )
        assert _suppression_ack(ws)["applied"] is True
        await handler._handle_control({"type": "audio_config"})
        assert _suppression_ack(ws)["applied"] is False
        assert not broadcaster._client_listening[id(handler._frame_queue)].requested
        await handler._stop_rx()

    async def test_codec_refresh_without_format_change_retries_provider_error(
        self,
    ) -> None:
        """A listener whose noise reduction failed to START is retried on a
        format-less codec refresh; every other listener is untouched."""
        radio, _ = _make_radio(codec=AudioCodec.PCM_2CH_16BIT)
        healthy = [_ListeningPipeline(), _ListeningPipeline()]
        broadcaster = AudioBroadcaster(
            radio,
            state_store=_voice_store(),
            listening_pipeline_factory=MagicMock(
                side_effect=[*healthy, RuntimeError("provider down")]
            ),
        )
        ws_ok, ws_bad = _make_ws(), _make_ws()
        ok_handler = AudioHandler(ws_ok, radio, broadcaster)
        bad_handler = AudioHandler(ws_bad, radio, broadcaster)
        await ok_handler._start_rx(rx_noise_suppression=True)
        await bad_handler._start_rx(rx_noise_suppression=True)
        try:
            assert _suppression_ack(ws_ok)["applied"] is True
            assert _suppression_ack(ws_bad) == {
                "supported": True,
                "applied": False,
                "error": "provider_error",
            }
            ws_ok.send_text.reset_mock()
            factory_calls = broadcaster._listening_pipeline_factory.call_count
            retried = [_ListeningPipeline(), _ListeningPipeline()]
            broadcaster._listening_pipeline_factory = MagicMock(side_effect=retried)
            broadcaster._refresh_codec_state()
            await asyncio.gather(*tuple(broadcaster._ack_tasks))
            assert _suppression_ack(ws_bad)["applied"] is True
            assert _suppression_ack(ws_bad)["error"] is None
            ok_state = broadcaster._client_listening[id(ok_handler._frame_queue)]
            assert [ok_state.pipelines[channel] for channel in (0, 1)] == healthy
            assert [pipeline.closes for pipeline in healthy] == [0, 0]
            assert [pipeline.resets for pipeline in healthy] == [1, 1]
            assert broadcaster._listening_pipeline_factory.call_count == 2
            assert factory_calls == 3
            ws_ok.send_text.assert_not_awaited()
        finally:
            await ok_handler._stop_rx()
            await bad_handler._stop_rx()

    async def test_format_change_replaces_channels_and_reports_provider_failure(
        self,
    ) -> None:
        radio, bus = _make_radio()
        original = _ListeningPipeline()
        replacement = _ListeningPipeline()
        factory = MagicMock(
            side_effect=[original, replacement, RuntimeError("missing")]
        )
        broadcaster = AudioBroadcaster(
            radio, state_store=_voice_store(), listening_pipeline_factory=factory
        )
        ws = _make_ws()
        handler = AudioHandler(ws, radio, broadcaster)
        await handler._handle_control(
            {"type": "audio_start", "rx_noise_suppression": True}
        )
        assert _suppression_ack(ws)["applied"] is True
        radio.audio_codec = AudioCodec.PCM_2CH_16BIT
        broadcaster.invalidate_codec_state()
        await _inject(bus, handler._frame_queue)
        assert await await_until(
            lambda: _suppression_ack(ws)["error"] == "provider_error"
        )
        assert _suppression_ack(ws)["applied"] is False
        assert original.closes == replacement.closes == 1
        assert replacement.resets == 1
        await handler._stop_rx()


class TestRxNoiseSuppressionContract:
    """The typed request/acknowledgement contracts of the listening opt-in."""

    def test_request_parse_resolves_absent_key_to_opt_out(self) -> None:
        assert parse_rx_noise_suppression_request({}) == {"rx_noise_suppression": False}
        assert parse_rx_noise_suppression_request(
            {"type": "audio_config", "focus": "main"}
        ) == {"rx_noise_suppression": False}

    @pytest.mark.parametrize("value", [True, False])
    def test_request_parse_accepts_boolean(self, value: bool) -> None:
        assert parse_rx_noise_suppression_request({"rx_noise_suppression": value}) == {
            "rx_noise_suppression": value
        }

    def test_request_parse_defaults_missing_settings_and_ignores_unknown_fields(
        self,
    ) -> None:
        assert parse_rx_noise_suppression_request(
            {
                "rx_noise_suppression": True,
                "rx_noise_suppression_settings": {"future": "ignored"},
            }
        ) == {"rx_noise_suppression": True, "settings": ListeningSettings(100, 0)}

    @pytest.mark.parametrize("field", ["strength", "pause_suppression"])
    @pytest.mark.parametrize("value", [True, None, -1, 101, 10.5, "20"])
    def test_request_parse_rejects_invalid_percent(
        self, field: str, value: object
    ) -> None:
        assert (
            parse_rx_noise_suppression_request(
                {
                    "rx_noise_suppression_settings": {field: value},
                }
            )
            is None
        )

    @pytest.mark.parametrize("value", [None, 0, 1, "true", "false", [], {}])
    def test_request_parse_rejects_non_boolean(self, value: Any) -> None:
        assert (
            parse_rx_noise_suppression_request({"rx_noise_suppression": value}) is None
        )

    @pytest.mark.parametrize("error", ["unavailable", "provider_error", None])
    def test_status_serializes_the_closed_error_set(self, error: Any) -> None:
        status = rx_noise_suppression_status(supported=True, applied=False, error=error)
        assert set(status) == set(RxNoiseSuppressionStatus.__annotations__)
        assert json.loads(json.dumps(status)) == {
            "supported": True,
            "applied": False,
            "error": error,
        }

    def test_negotiated_format_matches_the_audio_rx_format_contract(self) -> None:
        radio, _ = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        ack = broadcaster.negotiated_rx_format(asyncio.Queue())
        assert set(ack) == set(AudioRxFormat.__annotations__)
        assert set(ack["rx_noise_suppression"]) == set(
            RxNoiseSuppressionStatus.__annotations__
        )
        assert json.loads(json.dumps(ack)) == {
            "codec": "pcm16",
            "sample_rate": 48000,
            "channels": 1,
            "frame_ms": 20,
            "rx_noise_suppression": {
                "supported": False,
                "applied": False,
                "error": "unavailable",
            },
        }


async def _read_format_ack(reader: Any) -> dict[str, Any]:
    """Read until the next ``audio_format`` ack; no error may precede it."""
    async with asyncio.timeout(5):
        while True:
            opcode, payload = await _ws_recv_frame(reader)
            assert opcode == WS_OP_TEXT
            message = json.loads(payload)
            assert message.get("type") != "error", message
            if message.get("type") == "audio_format":
                return message


class TestListeningOverRealAudioWebSocket:
    """The opt-in travels through the REAL /api/v1/audio endpoint (R3).

    Mocked-connection tests cannot catch the request field being stripped
    in ``_reader_loop``; these drive a real WebServer on the fake
    session radio over a real WebSocket, as
    tests/test_web_audio_rx_wire_fixture.py does.
    """

    @staticmethod
    async def _start_server(factory: Any) -> tuple[Any, WebServer]:
        radio = _SessionLanRadio()
        server = WebServer(
            radio,
            WebConfig(
                host="127.0.0.1",
                port=0,
                keepalive_interval=9999.0,
                listening_pipeline_factory=factory,
            ),
        )
        _seed_voice(server.command_state_store)
        # Bind only the HTTP/WS dispatcher (no unrelated CAT poller).
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        return radio, server

    async def test_opt_in_toggle_second_client_and_frames(self) -> None:
        created: list[_ListeningPipeline] = []

        def factory() -> _ListeningPipeline:
            pipeline = _ListeningPipeline()
            created.append(pipeline)
            return pipeline

        pcm = b"\x2a\x00" * 960
        radio, server = await self._start_server(factory)
        writers: list[Any] = []
        try:
            reader_a, writer_a, _ = await _ws_connect(
                "127.0.0.1", server.port, "/api/v1/audio"
            )
            writers.append(writer_a)
            reader_b, writer_b, _ = await _ws_connect(
                "127.0.0.1", server.port, "/api/v1/audio"
            )
            writers.append(writer_b)

            # Client A opts in at audio_start; client B takes the default.
            await _ws_send_text(
                writer_a,
                json.dumps(
                    {
                        "type": "audio_start",
                        "direction": "rx",
                        "rx_noise_suppression": True,
                    }
                ),
            )
            await _ws_send_text(
                writer_b, json.dumps({"type": "audio_start", "direction": "rx"})
            )
            ack_start = await _read_format_ack(reader_a)
            assert ack_start["rx_noise_suppression"] == {
                "supported": True,
                "applied": True,
                "error": None,
            }
            ack_other = await _read_format_ack(reader_b)
            assert ack_other["rx_noise_suppression"] == {
                "supported": True,
                "applied": False,
                "error": None,
            }

            # A live audio_config toggle is acknowledged independently.
            await _ws_send_text(
                writer_a,
                json.dumps({"type": "audio_config", "rx_noise_suppression": False}),
            )
            ack_off = await _read_format_ack(reader_a)
            assert ack_off["rx_noise_suppression"] == {
                "supported": True,
                "applied": False,
                "error": None,
            }
            await _ws_send_text(
                writer_a,
                json.dumps({"type": "audio_config", "rx_noise_suppression": True}),
            )
            ack_on = await _read_format_ack(reader_a)
            assert ack_on["rx_noise_suppression"]["applied"] is True

            # The other connected client never opted in and stays disabled.
            states = {
                state.requested
                for state in server._audio_broadcaster._client_listening.values()
            }
            assert states == {False, True}
            assert len(created) == 2  # one mono pipeline per opt-in arm
            assert created[0].closes == 1  # torn down by the live toggle off

            # Only the opted-in listener receives the inverted PCM.
            assert radio.rx_callback is not None
            radio.rx_callback(AudioPacket(ident=0x0080, send_seq=1, data=pcm))
            inverted = struct.pack("<h", -42) * 960
            for reader, expected in ((reader_a, inverted), (reader_b, pcm)):
                opcode, frame = await _ws_recv_frame(reader, timeout=5)
                assert opcode == WS_OP_BINARY
                assert frame[0] == MSG_TYPE_AUDIO_RX
                assert frame[AUDIO_HEADER_SIZE:] == expected
        finally:
            for writer in writers:
                await _close_ws(writer)
            await server._audio_broadcaster._stop_relay()
            await server.stop()

    async def test_opt_in_without_provider_reports_unavailable(self) -> None:
        pcm = b"\x07\x00" * 960
        radio, server = await self._start_server(None)
        writer = None
        try:
            reader, writer, _ = await _ws_connect(
                "127.0.0.1", server.port, "/api/v1/audio"
            )
            await _ws_send_text(
                writer,
                json.dumps(
                    {
                        "type": "audio_start",
                        "direction": "rx",
                        "rx_noise_suppression": True,
                    }
                ),
            )
            ack = await _read_format_ack(reader)
            assert ack["rx_noise_suppression"] == {
                "supported": False,
                "applied": False,
                "error": "unavailable",
            }
            # The refused opt-in does not disturb frame delivery.
            assert radio.rx_callback is not None
            radio.rx_callback(AudioPacket(ident=0x0080, send_seq=1, data=pcm))
            opcode, frame = await _ws_recv_frame(reader, timeout=5)
            assert opcode == WS_OP_BINARY
            assert frame[AUDIO_HEADER_SIZE:] == pcm
        finally:
            if writer is not None:
                await _close_ws(writer)
            await server._audio_broadcaster._stop_relay()
            await server.stop()


class TestRxOpusProfiles:
    async def test_cable_and_live_use_independent_rates_without_a_restart(self) -> None:
        radio, _ = _make_radio()
        store = _voice_store()
        source = AudioBroadcaster(radio, state_store=store, adaptive_egress=True)
        live = AudioHandler(_make_ws(), radio, source)
        cable = AudioHandler(_make_ws(), radio, source)
        args = {"type": "audio_start", "direction": "rx", "preferred_rx_codec": "pcm16"}
        await live._handle_control({**args, "rx_opus_profile": "auto"})
        await cable._handle_control({**args, "rx_opus_profile": "digital"})
        first, second = id(live._frame_queue), id(cable._frame_queue)
        enc = MagicMock()
        enc.pcm_to_opus.return_value = b"live"
        other = MagicMock()
        other.pcm_to_opus.return_value = b"data"
        try:
            with patch(
                "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
                side_effect=[enc, other],
            ):
                assert (
                    source._encode_client_rx_frame(first, PCM_PAYLOAD[:960], 10) == []
                )
                enc.set_opus_bitrate.assert_called_with(64000)
                assert source._encode_client_rx_frame(second, PCM_PAYLOAD, 20) == [
                    (AUDIO_CODEC_OPUS, 20, b"data")
                ]
                other.set_opus_bitrate.assert_called_with(128000)
                data = FieldPath.active("0", "freq_mode", "data_mode")
                _observe(store, data, 1)
                assert source._encode_client_rx_frame(first, PCM_PAYLOAD[960:], 10) == [
                    (AUDIO_CODEC_OPUS, 20, b"live")
                ]
                enc.set_opus_bitrate.assert_called_with(128000)
                enc.pcm_to_opus.assert_called_once_with(PCM_PAYLOAD)
                _observe(store, data, 0)
                source._encode_client_rx_frame(first, PCM_PAYLOAD, 20)
                enc.set_opus_bitrate.assert_called_with(64000)
                _observe(store, FieldPath.active("0", "freq_mode", "mode"), "DATA-U")
                source._encode_client_rx_frame(first, PCM_PAYLOAD, 20)
                enc.set_opus_bitrate.assert_called_with(128000)
        finally:
            await live._stop_rx()
            await cable._stop_rx()
        assert not source._rx_profiles
        assert not source._client_opus_transcoders

    @pytest.mark.parametrize("profile", ["digital", "auto", "other", {}, 1, False])
    async def test_unavailable_or_invalid_profile_retains_pcm(
        self, profile: object
    ) -> None:
        radio, bus = _make_radio()
        source = AudioBroadcaster(radio)
        handler = AudioHandler(_make_ws(), radio, source)
        await handler._handle_control(
            {
                "type": "audio_start",
                "direction": "rx",
                "preferred_rx_codec": "pcm16",
                "rx_opus_profile": profile,
            }
        )
        try:
            with patch(
                "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
                side_effect=RuntimeError,
            ) as factory:
                for _ in range(2):
                    await _inject(bus, handler._frame_queue)
                    frame = handler._frame_queue.get_nowait()
                    assert frame[1] == AUDIO_CODEC_PCM16
                    assert frame[AUDIO_HEADER_SIZE:] == PCM_PAYLOAD
                assert factory.call_count == int(profile in ("digital", "auto"))
                assert (
                    source.negotiated_rx_format(handler._frame_queue)["codec"]
                    == "pcm16"
                )
        finally:
            await handler._stop_rx()

    def test_native_bitrate_round_trip(self) -> None:
        try:
            codec = create_pcm_opus_transcoder()
        except AudioCodecBackendError:
            pytest.skip("native libopus unavailable")
        for bps in (64000, 128000, 64000):
            codec.set_opus_bitrate(bps)
            assert len(codec.opus_to_pcm(codec.pcm_to_opus(PCM_PAYLOAD))) == len(
                PCM_PAYLOAD
            )

    async def test_sequence_counts_sent_frames_and_wraps(self) -> None:
        radio, bus = _make_radio()
        source = AudioBroadcaster(radio)
        source._seq = 65535
        handler = AudioHandler(_make_ws(), radio, source)
        encoder = MagicMock()
        encoder.pcm_to_opus.return_value = b"packet"
        with patch(
            "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
            return_value=encoder,
        ):
            await handler._start_rx(
                preferred_rx_codec=AUDIO_CODEC_PCM16, rx_opus_profile="digital"
            )
            try:
                q = handler._frame_queue
                await _inject(bus, q, payload=PCM_PAYLOAD * 2)
                assert [
                    struct.unpack_from("<H", q.get_nowait(), 2)[0] for _ in range(2)
                ] == [65535, 0]
            finally:
                await handler._stop_rx()
        assert not source._rx_wire_seq

    async def test_wire_sequence_continues_over_a_repeated_start(self) -> None:
        """The same socket asks again and names no identity."""
        radio, bus = _make_radio()
        handler = AudioHandler(_make_ws(), radio, AudioBroadcaster(radio))
        seen: list[int] = []
        with patch(
            "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
            return_value=_FakeTranscoder(),
        ):
            try:
                for _ in range(2):
                    await handler._start_rx(
                        preferred_rx_codec=AUDIO_CODEC_PCM16, rx_opus_profile="digital"
                    )
                    queue = handler._frame_queue
                    await _inject(bus, queue, payload=PCM_PAYLOAD * 2)
                    seen += [
                        struct.unpack_from("<H", queue.get_nowait(), 2)[0]
                        for _ in range(2)
                    ]
            finally:
                await handler._stop_rx()
        assert seen == [0, 1, 2, 3]

    async def test_wire_sequence_continues_across_same_identity_resubscribe(
        self,
    ) -> None:
        """A reconnect with the same identity keeps counting wire frames.

        One radio packet can yield several wire frames (Opus reframing), so
        the per-client counter runs ahead of the source sequence: starting it
        again from the source sequence would repeat numbers (0, 1, then 1).
        """
        radio, bus = _make_radio()
        source = AudioBroadcaster(radio)
        with patch(
            "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
            return_value=_FakeTranscoder(),
        ):
            first = await source.subscribe(
                preferred_rx_codec=AUDIO_CODEC_PCM16,
                rx_opus_profile="digital",
                identity="browser-1",
            )
            try:
                await _inject(bus, first, payload=PCM_PAYLOAD * 2)
                assert [
                    struct.unpack_from("<H", first.get_nowait(), 2)[0] for _ in range(2)
                ] == [0, 1]
                second = await source.subscribe(
                    preferred_rx_codec=AUDIO_CODEC_PCM16,
                    rx_opus_profile="digital",
                    identity="browser-1",
                )
                try:
                    await _inject(bus, second, payload=PCM_PAYLOAD * 2)
                    assert [
                        struct.unpack_from("<H", second.get_nowait(), 2)[0]
                        for _ in range(2)
                    ] == [2, 3]
                finally:
                    await source.unsubscribe(second)
            finally:
                await source.unsubscribe(first)

    async def test_partial_frame_is_retained_on_fallback(self) -> None:
        radio, _ = _make_radio()
        source = AudioBroadcaster(radio)
        q = await source.subscribe(
            preferred_rx_codec=AUDIO_CODEC_PCM16, rx_opus_profile="auto"
        )
        encoder = MagicMock()
        encoder.pcm_to_opus.side_effect = RuntimeError
        try:
            with patch(
                "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
                return_value=encoder,
            ):
                assert (
                    source._encode_client_rx_frame(id(q), PCM_PAYLOAD[:960], 10) == []
                )
                frames = source._encode_client_rx_frame(id(q), PCM_PAYLOAD[960:], 10)
                assert b"".join(frame[2] for frame in frames) == PCM_PAYLOAD
                assert all(frame[:2] == (AUDIO_CODEC_PCM16, 10) for frame in frames)
        finally:
            await source.unsubscribe(q)


class TestDigitalRxReviewFindings:
    """Review findings on the remote-RX Opus profiles (MOR-6855)."""

    async def test_auto_profile_hears_digital_on_both_naming_schemes(self) -> None:
        """Finding 1: one shared classification, no assumed receiver.

        Mode names come from profile data of two radios: the FTX-1
        supplies the previously missed ``DATA-FM-N``/``RTTY-L``/``RTTY-U``,
        the IC-7610 supplies already-covered ``RTTY``/``PSK``. Each is
        observed under the Icom (``"0"``) and the Yaesu (``"main"``)
        receiver id, and an ``auto`` subscriber must pick 128 kbit/s for
        every one of them — 64 kbit/s with no receiver selected, and a
        boolean data flag must not count as a data indication.
        """
        ftx1 = resolve_radio_profile(model="FTX-1")
        ic7610 = resolve_radio_profile(model="IC-7610")
        missed = ("DATA-FM-N", "RTTY-L", "RTTY-U")
        assert all(name in ftx1.modes for name in missed)
        covered = ("RTTY", "PSK")
        assert all(name in ic7610.modes for name in covered)

        radio, _ = _make_radio()
        encoder = MagicMock()
        encoder.pcm_to_opus.return_value = b"opus"

        async def bitrate(
            receiver: str, mode: str, data: object, *, active: bool
        ) -> int:
            store = StateStore()
            if active:
                _observe(store, FieldPath.global_("slow_state", "active"), "MAIN")
            _observe(store, FieldPath.active(receiver, "freq_mode", "mode"), mode)
            _observe(store, FieldPath.active(receiver, "freq_mode", "data_mode"), data)
            source = AudioBroadcaster(radio, state_store=store)
            handler = AudioHandler(_make_ws(), radio, source)
            await handler._handle_control(
                {
                    "type": "audio_start",
                    "direction": "rx",
                    "preferred_rx_codec": "pcm16",
                    "rx_opus_profile": "auto",
                }
            )
            try:
                with patch(
                    "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
                    return_value=encoder,
                ):
                    source._encode_client_rx_frame(
                        id(handler._frame_queue), PCM_PAYLOAD, 20
                    )
            finally:
                await handler._stop_rx()
            return int(encoder.set_opus_bitrate.call_args.args[0])

        # No receiver selected: never assume MAIN, even with DATA present.
        assert await bitrate("0", "DATA-U", 0, active=False) == 64000
        for receiver in ("0", "main"):
            for name in (*missed, *covered):
                assert await bitrate(receiver, name, 0, active=True) == 128000, (
                    receiver,
                    name,
                )
        # A boolean data flag is not a real data indication.
        assert await bitrate("0", "USB", True, active=True) == 64000

    async def test_unchanged_format_refresh_keeps_partial_buffers(self) -> None:
        """Finding 2: invalidating the codec cache must not drop the
        other subscriber's partial Opus input while the stream format is
        unchanged; a real format change still drops it."""
        radio, _ = _make_radio()
        source = AudioBroadcaster(radio)
        qa = await source.subscribe(preferred_rx_codec=AUDIO_CODEC_OPUS)
        qb = await source.subscribe(preferred_rx_codec=AUDIO_CODEC_OPUS)
        ida, idb = id(qa), id(qb)
        enca, encb, enc_new = _FakeTranscoder(), _FakeTranscoder(), _FakeTranscoder()
        try:
            with patch(
                "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
                side_effect=[enca, encb, enc_new],
            ):
                assert source._encode_client_rx_frame(ida, PCM_PAYLOAD[:960], 10) == []
                assert source._encode_client_rx_frame(idb, PCM_PAYLOAD[:960], 10) == []
                # One subscriber's audio_config invalidates the cache; the
                # next relay iteration refreshes with an unchanged format.
                source.invalidate_codec_state()
                source._refresh_codec_state()
                for client, enc in ((idb, encb), (ida, enca)):
                    frames = source._encode_client_rx_frame(
                        client, PCM_PAYLOAD[960:], 10
                    )
                    assert frames == [(AUDIO_CODEC_OPUS, 20, b"opus-frame")]
                    assert enc.frames == [PCM_PAYLOAD]
                # A real format change still drops partial input as before.
                assert source._encode_client_rx_frame(idb, PCM_PAYLOAD[:960], 10) == []
                radio.audio_codec = AudioCodec.PCM_2CH_16BIT
                source._refresh_codec_state()
                assert not source._client_opus_pcm_buffers.get(idb)
                stereo = b"\x01\x02" * 1920
                frames = source._encode_client_rx_frame(idb, stereo, 20)
                assert frames == [(AUDIO_CODEC_OPUS, 20, b"opus-frame")]
                assert enc_new.frames == [stereo]
        finally:
            await source.unsubscribe(qa)
            await source.unsubscribe(qb)

    async def test_unchanged_format_refresh_keeps_a_listener_with_noise_reduction(
        self,
    ) -> None:
        radio, _ = _make_radio()
        created: list[_ListeningPipeline] = []

        def factory() -> _ListeningPipeline:
            created.append(_ListeningPipeline())
            return created[-1]

        source = AudioBroadcaster(
            radio, state_store=_voice_store(), listening_pipeline_factory=factory
        )
        handler = AudioHandler(_make_ws(), radio, source)
        await handler._start_rx(rx_noise_suppression=True)
        client = id(handler._frame_queue)
        source._client_opus_pcm_buffers[client] = bytearray(PCM_PAYLOAD[:960])
        try:
            source.invalidate_codec_state()
            source._refresh_codec_state()
            assert source._client_opus_pcm_buffers[client] == PCM_PAYLOAD[:960]
            assert len(created) == 1 and created[0].closes == 0
        finally:
            await handler._stop_rx()

    async def test_opus_native_passthrough_header_uses_packet_duration(self) -> None:
        """Finding 3: a radio-native Opus packet passes through unchanged,
        also for a profiled subscriber, and its header duration comes
        from the packet — not from its byte length as PCM16."""
        radio, bus = _make_radio(codec=AudioCodec.OPUS_1CH)
        source = AudioBroadcaster(radio)
        handler = AudioHandler(_make_ws(), radio, source)
        await handler._start_rx(
            preferred_rx_codec=AUDIO_CODEC_PCM16, rx_opus_profile="digital"
        )
        try:
            payload = b"\xf8" + bytes(59)  # one 20 ms Opus frame
            await _inject(bus, handler._frame_queue, payload=payload)
            frame = handler._frame_queue.get_nowait()
            assert frame[1] == AUDIO_CODEC_OPUS
            assert frame[AUDIO_HEADER_SIZE:] == payload
            assert frame[7] == 20
            assert source._client_opus_transcoders == {}
        finally:
            await handler._stop_rx()

    @pytest.mark.parametrize("timed_first", [True, False])
    async def test_opus_native_header_is_not_shared_between_kinds_of_clients(
        self, timed_first: bool
    ) -> None:
        """A packet without a position goes out as 0x10 to both clients; only
        the one that asked for positions gets the packet's own duration."""
        radio, bus = _make_radio(codec=AudioCodec.OPUS_1CH)
        source = AudioBroadcaster(radio)
        plain = AudioHandler(_make_ws(), radio, source)
        timed = AudioHandler(_make_ws(), radio, source)
        for handler in (timed, plain) if timed_first else (plain, timed):
            await handler._start_rx(rx_timeline=handler is timed)
        try:
            payload = b"\xf8" + bytes(59)  # one 20 ms Opus frame
            bus._on_opus_packet(AudioPacket(ident=0x80, send_seq=0, data=payload))
            (plain_frame,) = await _drain(plain._frame_queue, 1)
            (timed_frame,) = await _drain(timed._frame_queue, 1)
            assert plain_frame[AUDIO_HEADER_SIZE:] == payload
            assert timed_frame[AUDIO_HEADER_SIZE:] == payload
            assert (plain_frame[7], timed_frame[7]) == (1, 20)
        finally:
            await timed._stop_rx()
            await plain._stop_rx()

    async def test_opus_native_passthrough_legacy_client_keeps_frame_ms(
        self,
    ) -> None:
        """A client with neither profile nor timeline gets the bytes it got
        before the duration branch: the header duration stays frame_ms."""
        radio, bus = _make_radio(codec=AudioCodec.OPUS_1CH)
        source = AudioBroadcaster(radio)
        plain = AudioHandler(_make_ws(), radio, source)
        positioned = AudioHandler(_make_ws(), radio, source)
        await plain._start_rx()
        await positioned._start_rx(
            preferred_rx_codec=AUDIO_CODEC_PCM16, rx_opus_profile="digital"
        )
        try:
            payload = b"\xf8" + bytes(59)  # one 20 ms Opus frame
            await _inject(
                bus, plain._frame_queue, positioned._frame_queue, payload=payload
            )
            plain_frame = plain._frame_queue.get_nowait()
            positioned_frame = positioned._frame_queue.get_nowait()
            assert positioned_frame[1] == AUDIO_CODEC_OPUS
            assert positioned_frame[AUDIO_HEADER_SIZE:] == payload
            assert positioned_frame[7] == 20
            frame_ms = max(1, len(payload) * 1000 // (48000 * 1 * 2))
            assert plain_frame == encode_audio_frame(
                MSG_TYPE_AUDIO_RX, AUDIO_CODEC_OPUS, 0, 480, 1, frame_ms, payload
            )
        finally:
            await positioned._stop_rx()
            await plain._stop_rx()


async def _inject_packets(
    bus: AudioBus, queue: asyncio.Queue[bytes], packets: list[AudioPacket]
) -> None:
    """Deliver real packets and wait for the relay fan-out to land them."""
    for packet in packets:
        bus._on_opus_packet(packet)


async def _drain(queue: asyncio.Queue[bytes], count: int) -> list[bytes]:
    assert await await_until(lambda: queue.qsize() >= count)
    return [queue.get_nowait() for _ in range(count)]


def _timed_payload(data: bytes, samples: int, start: int) -> AudioPacket:
    return AudioPacket(
        ident=0x80, send_seq=0, data=data, span=MediaSpan(7, start, samples)
    )


class TestRxTimeline:
    """The station sends received audio with its position (MOR-6858).

    A subscriber with ``"rx_timeline": 1`` in ``audio_start`` gets 0x12
    frames carrying the packet's span; everyone else keeps today's 0x10
    bytes. Every test reads back with ``TimedRxReader`` and fails on the
    pre-MOR-6858 code (a 0x10 frame reads as ``None`` there).
    """

    async def test_timed_and_plain_clients_share_packets(self) -> None:
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        timed = AudioHandler(_make_ws(), radio, broadcaster)
        plain = AudioHandler(_make_ws(), radio, broadcaster)
        await timed._handle_control(
            {"type": "audio_start", "direction": "rx", "rx_timeline": 1}
        )
        await plain._handle_control({"type": "audio_start", "direction": "rx"})
        data = [b"\x01\x02" * 480, b"\x03\x04" * 480]
        packets = [
            AudioPacket(
                ident=0x80,
                send_seq=index,
                data=payload,
                span=MediaSpan(7, index * 480, 480),
                concealed=index == 1,
            )
            for index, payload in enumerate(data)
        ]
        try:
            await _inject_packets(bus, timed._frame_queue, packets)
            timed_frames = await _drain(timed._frame_queue, 2)
            plain_frames = await _drain(plain._frame_queue, 2)
            for seq, payload in enumerate(data):
                assert plain_frames[seq] == encode_audio_frame(
                    MSG_TYPE_AUDIO_RX, AUDIO_CODEC_PCM16, seq, 480, 1, 10, payload
                )
            reader = TimedRxReader()
            parsed = [reader.read(frame) for frame in timed_frames]
            assert all(frame[0] == MSG_TYPE_AUDIO_RX_TIMED for frame in timed_frames)
            assert parsed[0] is not None and parsed[1] is not None
            assert parsed[0].generation == parsed[1].generation
            assert (parsed[0].start, parsed[1].start) == (0, 480)
            assert [frame.codec for frame in parsed] == [
                AUDIO_CODEC_PCM16,
                AUDIO_CODEC_PCM16,
            ]
            assert [frame.sample_rate for frame in parsed] == [48000, 48000]
            assert [frame.channels for frame in parsed] == [1, 1]
            assert [frame.payload for frame in parsed] == data
            plain_seq = [
                struct.unpack_from("<H", frame, 2)[0] for frame in plain_frames
            ]
            timed_seq = [
                struct.unpack_from("<H", frame, 2)[0] for frame in timed_frames
            ]
            assert timed_seq == plain_seq == [0, 1]
        finally:
            await timed._stop_rx()
            await plain._stop_rx()
        assert not broadcaster._rx_timeline

    async def test_plain_client_keeps_todays_bytes_with_timed_listener(self) -> None:
        """The plain client's bytes match a run where nobody asked for time."""
        data = b"\x05\x06" * 480
        packets = [
            AudioPacket(
                ident=0x80,
                send_seq=0,
                data=data,
                span=MediaSpan(7, 0, 480),
            )
        ]
        alone_radio, alone_bus = _make_radio()
        alone_source = AudioBroadcaster(alone_radio)
        alone = AudioHandler(_make_ws(), alone_radio, alone_source)
        await alone._handle_control({"type": "audio_start", "direction": "rx"})
        try:
            await _inject_packets(alone_bus, alone._frame_queue, packets)
            (alone_frame,) = await _drain(alone._frame_queue, 1)
        finally:
            await alone._stop_rx()

        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        timed = AudioHandler(_make_ws(), radio, broadcaster)
        plain = AudioHandler(_make_ws(), radio, broadcaster)
        await timed._handle_control(
            {"type": "audio_start", "direction": "rx", "rx_timeline": 1}
        )
        await plain._handle_control({"type": "audio_start", "direction": "rx"})
        try:
            await _inject_packets(bus, plain._frame_queue, packets)
            (mixed_frame,) = await _drain(plain._frame_queue, 1)
            assert mixed_frame == alone_frame
        finally:
            await timed._stop_rx()
            await plain._stop_rx()

    @pytest.mark.parametrize("value", [True, "1", 2, None])
    async def test_other_values_do_not_turn_it_on(self, value: object) -> None:
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        handler = AudioHandler(_make_ws(), radio, broadcaster)
        try:
            await handler._handle_control(
                {"type": "audio_start", "direction": "rx", "rx_timeline": value}
            )
            await _inject_packets(
                bus, handler._frame_queue, [_timed_payload(b"\x01\x02" * 480, 480, 0)]
            )
            (frame,) = await _drain(handler._frame_queue, 1)
            assert frame[0] == MSG_TYPE_AUDIO_RX
            assert TimedRxReader().read(frame) is None
            assert not broadcaster._rx_timeline
            # Control: the exact integer 1 on the same setup gives 0x12.
            await handler._handle_control(
                {"type": "audio_start", "direction": "rx", "rx_timeline": 1}
            )
            await _inject_packets(
                bus, handler._frame_queue, [_timed_payload(b"\x01\x02" * 480, 480, 480)]
            )
            (timed_frame,) = await _drain(handler._frame_queue, 1)
            parsed = TimedRxReader().read(timed_frame)
            assert timed_frame[0] == MSG_TYPE_AUDIO_RX_TIMED
            assert parsed is not None and parsed.start == 480
        finally:
            await handler._stop_rx()

    @pytest.mark.parametrize(
        ("codec", "rate", "size"),
        [
            (AudioCodec.PCM_1CH_8BIT, 48_000, 960),
            (AudioCodec.PCM_2CH_8BIT, 48_000, 1920),  # LAN
            (AudioCodec.PCM_2CH_8BIT, 48_000, 3840),  # USB captures 16 bit
            (AudioCodec.PCM_1CH_16BIT, 22_050, 1920),
            # Processing returned one sample less, or one more.
            (AudioCodec.PCM_1CH_16BIT, 48_000, 1918),
            (AudioCodec.PCM_1CH_16BIT, 48_000, 1922),
            # Two bytes for each one that the radio's codec would have.
            (AudioCodec.ULAW_1CH, 48_000, 1920),
        ],
    )
    async def test_sound_that_does_not_match_its_span_has_no_position(
        self, codec: AudioCodec, rate: int, size: int
    ) -> None:
        """Such a listener gets the frame that one without positions gets."""
        radio, bus = _make_radio(codec=codec, sample_rate=rate)
        broadcaster = AudioBroadcaster(radio)
        timed = AudioHandler(_make_ws(), radio, broadcaster)
        plain = AudioHandler(_make_ws(), radio, broadcaster)
        await timed._handle_control(
            {"type": "audio_start", "direction": "rx", "rx_timeline": 1}
        )
        await plain._handle_control({"type": "audio_start", "direction": "rx"})
        try:
            await _inject_packets(
                bus, timed._frame_queue, [_timed_payload(b"\x81" * size, 960, 0)]
            )
            (timed_frame,) = await _drain(timed._frame_queue, 1)
            (plain_frame,) = await _drain(plain._frame_queue, 1)
            assert timed_frame == plain_frame
            assert timed_frame[0] == MSG_TYPE_AUDIO_RX
        finally:
            await timed._stop_rx()
            await plain._stop_rx()

    async def test_packet_longer_than_its_span_is_cut(self) -> None:
        """A concealed unit reaching into the next one is cut, never padded."""
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        handler = AudioHandler(_make_ws(), radio, broadcaster)
        await handler._handle_control(
            {"type": "audio_start", "direction": "rx", "rx_timeline": 1}
        )
        payload = b"\x01\x02" * 600 + b"\x03\x04" * 360
        packet = AudioPacket(
            ident=0x80,
            send_seq=0,
            data=payload,
            span=MediaSpan(7, 100, 600),
            concealed=True,
        )
        try:
            await _inject_packets(bus, handler._frame_queue, [packet])
            (frame,) = await _drain(handler._frame_queue, 1)
            parsed = TimedRxReader().read(frame)
            assert parsed is not None
            assert parsed.start == 100
            assert parsed.payload == b"\x01\x02" * 600
        finally:
            await handler._stop_rx()

    async def test_pcm_to_opus_follows_packet_positions(self) -> None:
        """Consecutive 20 ms frames carry the position of their first sample."""
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        handler = AudioHandler(_make_ws(), radio, broadcaster)
        await handler._handle_control(
            {
                "type": "audio_start",
                "direction": "rx",
                "preferred_rx_codec": "opus",
                "rx_timeline": 1,
            }
        )
        packets = [
            AudioPacket(
                ident=0x80,
                send_seq=index,
                data=bytes([index]) * 1364,
                span=MediaSpan(7, index * 682, 682),
            )
            for index in range(5)
        ]
        try:
            with patch(
                "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
                return_value=_FakeTranscoder(),
            ):
                await _inject_packets(bus, handler._frame_queue, packets)
                frames = await _drain(handler._frame_queue, 3)
            reader = TimedRxReader()
            parsed = [reader.read(frame) for frame in frames]
            assert all(frame[0] == MSG_TYPE_AUDIO_RX_TIMED for frame in frames)
            assert all(frame is not None for frame in parsed)
            assert {frame.generation for frame in parsed} == {
                parsed[0].generation  # type: ignore[union-attr]
            }
            assert [frame.start for frame in parsed] == [0, 960, 1920]  # type: ignore[union-attr]
        finally:
            await handler._stop_rx()

    async def test_pcm_to_opus_restarts_after_a_gap(self) -> None:
        """The first frame after a gap starts at the packet after the gap."""
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        handler = AudioHandler(_make_ws(), radio, broadcaster)
        await handler._handle_control(
            {
                "type": "audio_start",
                "direction": "rx",
                "preferred_rx_codec": "opus",
                "rx_timeline": 1,
            }
        )
        packets = [
            AudioPacket(
                ident=0x80,
                send_seq=index,
                data=bytes([index]) * 1364,
                span=MediaSpan(7, start, 682),
            )
            for index, start in enumerate([0, 682, 2046, 2728])
        ]
        try:
            with patch(
                "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
                return_value=_FakeTranscoder(),
            ):
                await _inject_packets(bus, handler._frame_queue, packets)
                frames = await _drain(handler._frame_queue, 2)
            reader = TimedRxReader()
            parsed = [reader.read(frame) for frame in frames]
            assert all(frame is not None for frame in parsed)
            assert [frame.start for frame in parsed] == [0, 2046]  # type: ignore[union-attr]
        finally:
            await handler._stop_rx()

    async def test_encoder_failure_keeps_the_positions(self) -> None:
        """The kept partial input and the packet go out as PCM16 in place."""
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        handler = AudioHandler(_make_ws(), radio, broadcaster)
        await handler._handle_control(
            {
                "type": "audio_start",
                "direction": "rx",
                "preferred_rx_codec": "pcm16",
                "rx_opus_profile": "digital",
                "rx_timeline": 1,
            }
        )
        failing = MagicMock()
        failing.pcm_to_opus.side_effect = RuntimeError("no codec")
        packets = [
            _timed_payload(bytes([index + 1]) * 1364, 682, 5000 + index * 682)
            for index in range(2)
        ]
        try:
            with patch(
                "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
                return_value=failing,
            ):
                await _inject_packets(bus, handler._frame_queue, packets)
                frames = await _drain(handler._frame_queue, 2)
            reader = TimedRxReader()
            parsed = [reader.read(frame) for frame in frames]
            assert [(f.codec, f.start) for f in parsed if f is not None] == [
                (AUDIO_CODEC_PCM16, 5000),
                (AUDIO_CODEC_PCM16, 5682),
            ]
        finally:
            await handler._stop_rx()

    async def test_spanless_capture_is_heard_as_plain_frames(self) -> None:
        """A USB capture that fell back to another rate carries no position.

        Its packets arrive with span None, so even a timed subscriber hears
        today's 0x10 frames for them: the audio stays audible.
        """
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        handler = AudioHandler(_make_ws(), radio, broadcaster)
        await handler._handle_control(
            {
                "type": "audio_start",
                "direction": "rx",
                "preferred_rx_codec": "opus",
                "rx_timeline": 1,
            }
        )
        packets = [
            AudioPacket(ident=0x80, send_seq=index, data=b"\x02\x02" * 960)
            for index in range(2)
        ]
        try:
            with patch(
                "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
                return_value=_FakeTranscoder(),
            ):
                await _inject_packets(bus, handler._frame_queue, packets)
                frames = await _drain(handler._frame_queue, 2)
            assert [frame[0] for frame in frames] == [MSG_TYPE_AUDIO_RX] * 2
            assert all(TimedRxReader().read(frame) is None for frame in frames)
            assert [frame[AUDIO_HEADER_SIZE:] for frame in frames] == [
                b"opus-frame",
                b"opus-frame",
            ]
        finally:
            await handler._stop_rx()

    async def test_sound_without_a_position_never_joins_a_timed_frame(self) -> None:
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        handler = AudioHandler(_make_ws(), radio, broadcaster)
        await handler._handle_control(
            {
                "type": "audio_start",
                "direction": "rx",
                "preferred_rx_codec": "opus",
                "rx_timeline": 1,
            }
        )
        encoders = [_FakeTranscoder(), _FakeTranscoder(), _FakeTranscoder()]
        packets = [
            _timed_payload(b"\x01\x01" * 480, 480, 0),
            AudioPacket(ident=0x80, send_seq=1, data=b"\x02\x02" * 120),
            _timed_payload(b"\x03\x03" * 960, 960, 480),
        ]
        try:
            with patch(
                "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
                side_effect=encoders,
            ):
                await _inject_packets(bus, handler._frame_queue, packets)
                (frame,) = await _drain(handler._frame_queue, 1)
            parsed = TimedRxReader().read(frame)
            assert parsed is not None and parsed.start == 480
            encoded = [frame for one in encoders for frame in one.frames]
            assert encoded == [b"\x03\x03" * 960]
        finally:
            await handler._stop_rx()

    async def test_a_lost_native_opus_packet_is_a_gap_in_the_positions(self) -> None:
        """The packet put in for it decodes to 20 ms, but only 10 ms are missing:
        sent with a position, it would push away the audio after the gap."""
        radio, bus = _make_radio(codec=AudioCodec.OPUS_1CH)
        broadcaster = AudioBroadcaster(radio)
        timed = AudioHandler(_make_ws(), radio, broadcaster)
        plain = AudioHandler(_make_ws(), radio, broadcaster)
        await timed._handle_control(
            {"type": "audio_start", "direction": "rx", "rx_timeline": 1}
        )
        await plain._handle_control({"type": "audio_start", "direction": "rx"})
        payloads = [b"\xf8" + bytes([index]) + bytes(58) for index in range(3)]
        spans = [MediaSpan(9, 0, 960), MediaSpan(9, 960, 480), MediaSpan(9, 1440, 960)]
        packets = [
            AudioPacket(
                ident=0x80,
                send_seq=index,
                data=payload,
                span=span,
                concealed=index == 1,
            )
            for index, (payload, span) in enumerate(zip(payloads, spans))
        ]
        try:
            await _inject_packets(bus, plain._frame_queue, packets)
            plain_frames = await _drain(plain._frame_queue, 3)
            timed_frames = await _drain(timed._frame_queue, 2)
            assert timed._frame_queue.empty()
            assert [frame[AUDIO_HEADER_SIZE:] for frame in plain_frames] == payloads
            reader = TimedRxReader()
            parsed = [reader.read(frame) for frame in timed_frames]
            assert [
                (frame.codec, frame.start, frame.payload)  # type: ignore[union-attr]
                for frame in parsed
            ] == [
                (AUDIO_CODEC_OPUS, 0, payloads[0]),
                (AUDIO_CODEC_OPUS, 1440, payloads[2]),
            ]
        finally:
            await timed._stop_rx()
            await plain._stop_rx()

    async def test_packet_without_span_arrives_as_plain_frame(self) -> None:
        """A spanless packet on a timed subscription keeps today's 0x10."""
        radio, bus = _make_radio()
        broadcaster = AudioBroadcaster(radio)
        handler = AudioHandler(_make_ws(), radio, broadcaster)
        await handler._handle_control(
            {"type": "audio_start", "direction": "rx", "rx_timeline": 1}
        )
        payload = b"\x07\x08" * 480
        packets = [
            _timed_payload(payload, 480, 0),
            AudioPacket(ident=0x80, send_seq=1, data=payload),
        ]
        try:
            await _inject_packets(bus, handler._frame_queue, packets)
            timed_frame, plain_frame = await _drain(handler._frame_queue, 2)
            assert timed_frame[0] == MSG_TYPE_AUDIO_RX_TIMED
            assert plain_frame[0] == MSG_TYPE_AUDIO_RX
            assert plain_frame[AUDIO_HEADER_SIZE:] == payload
            assert TimedRxReader().read(plain_frame) is None
        finally:
            await handler._stop_rx()
