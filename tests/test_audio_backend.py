"""Tests for AudioBackend protocol, FakeAudioBackend, and PortAudioBackend."""

from __future__ import annotations


import asyncio
import math
import sys
from collections.abc import Callable

import numpy as np
import pytest

from rigplane.audio.backend import (
    AudioBackend,
    AudioDeviceId,
    AudioDeviceInfo,
    FakeAudioBackend,
    FakeRxStream,
    FakeTxStream,
    PortAudioBackend,
    RxStreamHealth,
    RxStream,
    TxStream,
    TxStreamHealth,
    _PortAudioTxStream,
)
from rigplane.testing.timing import VirtualClock

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

DUPLEX_DEVICE = AudioDeviceInfo(
    id=AudioDeviceId(0),
    name="USB Audio CODEC",
    input_channels=1,
    output_channels=1,
    default_samplerate=48_000,
    is_default_input=True,
    is_default_output=True,
)

INPUT_ONLY_DEVICE = AudioDeviceInfo(
    id=AudioDeviceId(1),
    name="Microphone",
    input_channels=2,
    output_channels=0,
)

OUTPUT_ONLY_DEVICE = AudioDeviceInfo(
    id=AudioDeviceId(2),
    name="Speakers",
    input_channels=0,
    output_channels=2,
)


@pytest.fixture()
def fake_backend() -> FakeAudioBackend:
    return FakeAudioBackend(
        devices=[DUPLEX_DEVICE, INPUT_ONLY_DEVICE, OUTPUT_ONLY_DEVICE]
    )


# ---------------------------------------------------------------------------
# AudioDeviceInfo
# ---------------------------------------------------------------------------


class TestAudioDeviceInfo:
    def test_duplex(self) -> None:
        assert DUPLEX_DEVICE.supports_rx is True
        assert DUPLEX_DEVICE.supports_tx is True
        assert DUPLEX_DEVICE.duplex is True

    def test_input_only(self) -> None:
        assert INPUT_ONLY_DEVICE.supports_rx is True
        assert INPUT_ONLY_DEVICE.supports_tx is False
        assert INPUT_ONLY_DEVICE.duplex is False

    def test_output_only(self) -> None:
        assert OUTPUT_ONLY_DEVICE.supports_rx is False
        assert OUTPUT_ONLY_DEVICE.supports_tx is True
        assert OUTPUT_ONLY_DEVICE.duplex is False

    def test_frozen(self) -> None:
        with pytest.raises(AttributeError):
            DUPLEX_DEVICE.name = "changed"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Protocol conformance (structural typing checks)
# ---------------------------------------------------------------------------


class TestProtocolConformance:
    def test_fake_backend_is_audio_backend(
        self, fake_backend: FakeAudioBackend
    ) -> None:
        assert isinstance(fake_backend, AudioBackend)

    def test_fake_rx_stream_is_rx_stream(self) -> None:
        assert isinstance(FakeRxStream(), RxStream)

    def test_fake_tx_stream_is_tx_stream(self) -> None:
        assert isinstance(FakeTxStream(), TxStream)

    def test_tx_stream_health_is_exported(self) -> None:
        health = TxStreamHealth().to_dict()
        assert health["write_failures"] == 0
        assert health["buffered_audio_ms"] == 0.0
        assert health["written_audio_ms"] == 0.0
        assert health["overrun_events"] == 0
        assert health["underrun_events"] == 0

    def test_tx_stream_health_exports_canonical_and_legacy_metric_keys(self) -> None:
        health = TxStreamHealth(
            enqueued_audio_ms=1.5,
            callback_consumed_audio_ms=2.5,
            callback_output_audio_ms=3.5,
            enqueue_overrun_audio_ms=4.5,
            enqueue_overrun_events=6,
            callback_underrun_audio_ms=7.5,
            callback_underrun_events=8,
            callback_calls_per_sec_ewma=9.5,
        ).to_dict()

        assert health["enqueued_audio_ms"] == 1.5
        assert health["callback_consumed_audio_ms"] == 2.5
        assert health["callback_output_audio_ms"] == 3.5
        assert health["enqueue_overrun_audio_ms"] == 4.5
        assert health["enqueue_overrun_events"] == 6
        assert health["callback_underrun_audio_ms"] == 7.5
        assert health["callback_underrun_events"] == 8
        assert health["callback_calls_per_sec_ewma"] == 9.5
        assert health["queued_audio_ms"] == 1.5
        assert health["consumed_audio_ms"] == 2.5
        assert health["written_audio_ms"] == 3.5
        assert health["overrun_audio_ms"] == 4.5
        assert health["overrun_events"] == 6
        assert health["underrun_audio_ms"] == 7.5
        assert health["underrun_events"] == 8
        assert health["write_calls_per_sec_ewma"] == 9.5

    def test_tx_stream_health_legacy_metric_constructor_mirrors_canonical_keys(
        self,
    ) -> None:
        health = TxStreamHealth(
            queued_audio_ms=1.5,
            consumed_audio_ms=2.5,
            written_audio_ms=3.5,
            overrun_audio_ms=4.5,
            overrun_events=6,
            underrun_audio_ms=7.5,
            underrun_events=8,
            write_calls_per_sec_ewma=9.5,
        )

        assert health.enqueued_audio_ms == 1.5
        assert health.callback_consumed_audio_ms == 2.5
        assert health.callback_output_audio_ms == 3.5
        assert health.enqueue_overrun_audio_ms == 4.5
        assert health.enqueue_overrun_events == 6
        assert health.callback_underrun_audio_ms == 7.5
        assert health.callback_underrun_events == 8
        assert health.callback_calls_per_sec_ewma == 9.5
        assert health.to_dict()["enqueued_audio_ms"] == 1.5
        assert health.to_dict()["callback_calls_per_sec_ewma"] == 9.5

    def test_tx_stream_health_rejects_conflicting_alias_values(self) -> None:
        with pytest.raises(
            ValueError,
            match="enqueued_audio_ms.*queued_audio_ms",
        ):
            TxStreamHealth(enqueued_audio_ms=1.0, queued_audio_ms=2.0)

        with pytest.raises(
            ValueError,
            match="callback_calls_per_sec_ewma.*write_calls_per_sec_ewma",
        ):
            TxStreamHealth(
                callback_calls_per_sec_ewma=1.0,
                write_calls_per_sec_ewma=2.0,
            )

    def test_tx_stream_health_preserves_legacy_positional_constructor_order(
        self,
    ) -> None:
        health = TxStreamHealth(
            1,
            2,
            3,
            4,
            5,
            6,
            7.5,
            8.5,
            9.5,
            10.5,
            11.5,
            12.5,
            13,
            14.5,
            15,
            16,
            {"output_underflow": 2},
            17.5,
            "backend write failed",
        )

        assert health.queued_frames == 1
        assert health.frames_queued == 2
        assert health.frames_dropped == 3
        assert health.write_attempts == 4
        assert health.writes_completed == 5
        assert health.write_failures == 6
        assert health.queued_audio_ms == 7.5
        assert health.buffered_audio_ms == 8.5
        assert health.consumed_audio_ms == 9.5
        assert health.written_audio_ms == 10.5
        assert health.dropped_audio_ms == 11.5
        assert health.overrun_audio_ms == 12.5
        assert health.overrun_events == 13
        assert health.underrun_audio_ms == 14.5
        assert health.underrun_events == 15
        assert health.callback_errors == 16
        assert health.callback_status_flags == {"output_underflow": 2}
        assert health.write_calls_per_sec_ewma == 17.5
        assert health.last_error == "backend write failed"
        assert health.enqueued_audio_ms == 7.5
        assert health.callback_consumed_audio_ms == 9.5
        assert health.callback_output_audio_ms == 10.5
        assert health.enqueue_overrun_audio_ms == 12.5
        assert health.enqueue_overrun_events == 13
        assert health.callback_underrun_audio_ms == 14.5
        assert health.callback_underrun_events == 15
        assert health.callback_calls_per_sec_ewma == 17.5

    def test_rx_stream_health_is_exported(self) -> None:
        health = RxStreamHealth().to_dict()
        assert health["frames_delivered"] == 0
        assert health["input_overflow_events"] == 0
        assert health["input_underflow_events"] == 0
        assert health["callback_errors"] == 0
        assert health["callback_status_flags"] == {}

    def test_portaudio_backend_is_audio_backend(self) -> None:
        # PortAudioBackend satisfies the protocol structurally (deps not needed here)
        backend = PortAudioBackend(dependency_loader=lambda: (None, None))
        assert isinstance(backend, AudioBackend)


# ---------------------------------------------------------------------------
# FakeAudioBackend — device listing
# ---------------------------------------------------------------------------


class TestFakeBackendDevices:
    def test_list_devices(self, fake_backend: FakeAudioBackend) -> None:
        devices = fake_backend.list_devices()
        assert len(devices) == 3
        assert devices[0].name == "USB Audio CODEC"

    def test_list_devices_returns_copy(self, fake_backend: FakeAudioBackend) -> None:
        d1 = fake_backend.list_devices()
        d2 = fake_backend.list_devices()
        assert d1 is not d2

    def test_empty_backend(self) -> None:
        backend = FakeAudioBackend()
        assert backend.list_devices() == []

    def test_open_rx_unknown_device(self, fake_backend: FakeAudioBackend) -> None:
        with pytest.raises(ValueError, match="Unknown device"):
            fake_backend.open_rx(AudioDeviceId(99))

    def test_open_tx_unknown_device(self, fake_backend: FakeAudioBackend) -> None:
        with pytest.raises(ValueError, match="Unknown device"):
            fake_backend.open_tx(AudioDeviceId(99))


# ---------------------------------------------------------------------------
# FakeRxStream lifecycle
# ---------------------------------------------------------------------------


class TestFakeRxStreamLifecycle:
    @pytest.mark.asyncio()
    async def test_start_stop(self, fake_backend: FakeAudioBackend) -> None:
        stream = fake_backend.open_rx(DUPLEX_DEVICE.id)
        assert not stream.running

        received: list[bytes] = []
        await stream.start(received.append)
        assert stream.running
        assert stream.started_count == 1

        await stream.stop()
        assert not stream.running
        assert stream.stopped_count == 1

    @pytest.mark.asyncio()
    async def test_double_start_raises(self, fake_backend: FakeAudioBackend) -> None:
        stream = fake_backend.open_rx(DUPLEX_DEVICE.id)
        await stream.start(lambda _: None)
        with pytest.raises(RuntimeError, match="already running"):
            await stream.start(lambda _: None)
        await stream.stop()

    @pytest.mark.asyncio()
    async def test_inject_frame(self, fake_backend: FakeAudioBackend) -> None:
        stream = fake_backend.open_rx(DUPLEX_DEVICE.id)
        received: list[bytes] = []
        await stream.start(received.append)

        assert stream.capture_health.frames_delivered == 0
        stream.inject_frame(b"\x00\x01\x02\x03")
        assert received == [b"\x00\x01\x02\x03"]
        assert stream.capture_health.frames_delivered == 1

        stream.inject_frame(b"\xff")
        assert len(received) == 2
        assert stream.capture_health.frames_delivered == 2

        await stream.stop()

    @pytest.mark.asyncio()
    async def test_inject_after_stop_is_noop(
        self, fake_backend: FakeAudioBackend
    ) -> None:
        stream = fake_backend.open_rx(DUPLEX_DEVICE.id)
        received: list[bytes] = []
        await stream.start(received.append)
        await stream.stop()

        stream.inject_frame(b"\x00")
        assert received == []  # callback cleared

    @pytest.mark.asyncio()
    async def test_tracks_opened_streams(self, fake_backend: FakeAudioBackend) -> None:
        s1 = fake_backend.open_rx(DUPLEX_DEVICE.id)
        s2 = fake_backend.open_rx(INPUT_ONLY_DEVICE.id)
        assert fake_backend.rx_streams == [s1, s2]


# ---------------------------------------------------------------------------
# FakeDuplexStream capture health
# ---------------------------------------------------------------------------


class TestFakeDuplexStreamCaptureHealth:
    @pytest.mark.asyncio()
    async def test_inject_frame_updates_capture_health(
        self, fake_backend: FakeAudioBackend
    ) -> None:
        stream = fake_backend.open_duplex(DUPLEX_DEVICE.id)
        received: list[bytes] = []
        await stream.start(received.append)

        assert stream.capture_health.frames_delivered == 0
        stream.inject_frame(b"\x10\x20")
        assert received == [b"\x10\x20"]
        assert stream.capture_health.frames_delivered == 1
        assert stream.capture_health.input_overflow_events == 0
        assert stream.capture_health.input_underflow_events == 0

        await stream.stop()

    @pytest.mark.asyncio()
    async def test_write_health_preserves_test_double_snapshot_shape(
        self, fake_backend: FakeAudioBackend
    ) -> None:
        stream = fake_backend.open_duplex(DUPLEX_DEVICE.id)
        await stream.start(lambda _: None)

        await stream.write(b"\x00\x01")
        health = stream.write_health

        assert health.frames_queued == 1
        assert health.writes_completed == 1
        assert health.write_attempts == 0
        assert health.enqueued_audio_ms == 0.0
        assert health.callback_calls_per_sec_ewma is None

        await stream.stop()


# ---------------------------------------------------------------------------
# FakeTxStream lifecycle
# ---------------------------------------------------------------------------


class TestFakeTxStreamLifecycle:
    @pytest.mark.asyncio()
    async def test_start_stop(self, fake_backend: FakeAudioBackend) -> None:
        stream = fake_backend.open_tx(DUPLEX_DEVICE.id)
        assert not stream.running

        await stream.start()
        assert stream.running
        assert stream.started_count == 1

        await stream.stop()
        assert not stream.running
        assert stream.stopped_count == 1

    @pytest.mark.asyncio()
    async def test_double_start_raises(self, fake_backend: FakeAudioBackend) -> None:
        stream = fake_backend.open_tx(DUPLEX_DEVICE.id)
        await stream.start()
        with pytest.raises(RuntimeError, match="already running"):
            await stream.start()
        await stream.stop()

    @pytest.mark.asyncio()
    async def test_write(self, fake_backend: FakeAudioBackend) -> None:
        stream = fake_backend.open_tx(DUPLEX_DEVICE.id)
        await stream.start()

        await stream.write(b"\x00\x01")
        await stream.write(b"\x02\x03")
        assert stream.written_frames == [b"\x00\x01", b"\x02\x03"]
        assert stream.write_health.frames_queued == 2
        assert stream.write_health.write_attempts == 2
        assert stream.write_health.writes_completed == 2

        await stream.stop()

    @pytest.mark.asyncio()
    async def test_write_health_tracks_fake_write_failure(
        self, fake_backend: FakeAudioBackend
    ) -> None:
        stream = fake_backend.open_tx(DUPLEX_DEVICE.id)
        await stream.start()
        stream.fail_on_write = OSError("backend write failed")

        with pytest.raises(OSError, match="backend write failed"):
            await stream.write(b"\x00\x01")

        health = stream.write_health
        assert health.write_attempts == 1
        assert health.writes_completed == 0
        assert health.write_failures == 1
        assert health.last_error == "OSError: backend write failed"

        await stream.stop()

    @pytest.mark.asyncio()
    async def test_write_when_stopped_raises(
        self, fake_backend: FakeAudioBackend
    ) -> None:
        stream = fake_backend.open_tx(DUPLEX_DEVICE.id)
        with pytest.raises(RuntimeError, match="not running"):
            await stream.write(b"\x00")

    @pytest.mark.asyncio()
    async def test_tracks_opened_streams(self, fake_backend: FakeAudioBackend) -> None:
        s1 = fake_backend.open_tx(DUPLEX_DEVICE.id)
        s2 = fake_backend.open_tx(OUTPUT_ONLY_DEVICE.id)
        assert fake_backend.tx_streams == [s1, s2]


# ---------------------------------------------------------------------------
# PortAudioBackend — dependency loading
# ---------------------------------------------------------------------------


class TestPortAudioBackendDeps:
    def test_missing_deps_raises(self) -> None:
        def _fail() -> tuple:
            raise ImportError("no sounddevice")

        backend = PortAudioBackend(dependency_loader=_fail)
        with pytest.raises(ImportError, match="PortAudioBackend requires"):
            backend.list_devices()

    def test_dependency_loader_called_once(self) -> None:
        call_count = 0

        class FakeSd:
            class default:
                device = [0, 0]

            @staticmethod
            def query_devices() -> list[dict]:
                return [
                    {
                        "index": 0,
                        "name": "Test",
                        "max_input_channels": 1,
                        "max_output_channels": 1,
                    }
                ]

        class FakeNp:
            pass

        def loader() -> tuple:
            nonlocal call_count
            call_count += 1
            return FakeSd(), FakeNp()

        backend = PortAudioBackend(dependency_loader=loader)
        backend.list_devices()
        backend.list_devices()
        assert call_count == 1  # cached

    def test_list_devices_via_loader(self) -> None:
        class FakeSd:
            class default:
                device = [0, 1]

            @staticmethod
            def query_devices() -> list[dict]:
                return [
                    {
                        "index": 0,
                        "name": "Mic",
                        "max_input_channels": 2,
                        "max_output_channels": 0,
                        "default_samplerate": 44100,
                    },
                    {
                        "index": 1,
                        "name": "Speaker",
                        "max_input_channels": 0,
                        "max_output_channels": 2,
                        "default_samplerate": 48000,
                    },
                ]

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), object()))
        devices = backend.list_devices()
        assert len(devices) == 2
        assert devices[0].name == "Mic"
        assert devices[0].is_default_input is True
        assert devices[0].is_default_output is False
        assert devices[0].input_channels == 2
        assert devices[1].name == "Speaker"
        assert devices[1].is_default_output is True
        assert devices[1].output_channels == 2

    def test_list_devices_extracts_alsa_hardware_identifier(self) -> None:
        class FakeSd:
            class default:
                device = [-1, -1]

            @staticmethod
            def query_devices() -> list[dict]:
                return [
                    {
                        "index": 3,
                        "name": "USB Audio CODEC: Audio (hw:3,0)",
                        "max_input_channels": 2,
                        "max_output_channels": 2,
                        "default_samplerate": 48000,
                    },
                ]

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), object()))
        devices = backend.list_devices()
        assert devices[0].platform_uid == "hw:3,0"

    def test_open_rx_returns_rx_stream(self) -> None:
        class FakeSd:
            class InputStream:
                def __init__(self, **kw: object) -> None:
                    pass

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), object()))
        stream = backend.open_rx(AudioDeviceId(0))
        assert isinstance(stream, RxStream)

    @pytest.mark.parametrize("failure_stage", ["open", "start"])
    async def test_rx_start_failure_releases_handle_and_allows_retry(
        self, failure_stage
    ) -> None:
        """A native refusal must preserve its error and close any opened handle."""
        failure = RuntimeError("literal native capture refusal")
        handles = []
        attempt = 0

        class FakeSd:
            class InputStream:
                def __init__(self, **kwargs):
                    nonlocal attempt
                    attempt += 1
                    if attempt == 1 and failure_stage == "open":
                        raise failure
                    self.closed = False
                    self.first = attempt == 1
                    handles.append(self)

                def start(self):
                    if self.first and failure_stage == "start":
                        raise failure

                def stop(self):
                    pass

                def close(self):
                    self.closed = True

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), object()))
        stream = backend.open_rx(AudioDeviceId(19), channels=2, deliver_channels=1)
        with pytest.raises(RuntimeError) as caught:
            await stream.start(lambda _pcm: None)
        assert caught.value is failure
        assert not stream.running
        assert all(handle.closed for handle in handles)
        assert stream._stream is None
        assert stream._callback is None
        await stream.start(lambda _pcm: None)
        try:
            assert stream.running
        finally:
            await stream.stop()
        assert all(handle.closed for handle in handles)

    @pytest.mark.parametrize(
        ("platform", "device_info", "host_info", "expected_latency"),
        [
            pytest.param("linux", {"hostapi": 1}, {"name": "ALSA"}, 0.050, id="alsa"),
            pytest.param("linux", {"hostapi": 1}, {"name": "JACK"}, "low", id="jack"),
            pytest.param("linux", {"hostapi": 1}, {"name": "OSS"}, "low", id="oss"),
            pytest.param("linux", {}, {"name": "ALSA"}, "low", id="missing-host-id"),
            pytest.param("linux", {"hostapi": None}, {}, "low", id="null-host-id"),
            pytest.param("linux", {"hostapi": -1}, {}, "low", id="negative-host-id"),
            pytest.param("linux", {"hostapi": "1"}, {}, "low", id="string-host-id"),
            pytest.param("linux", {"hostapi": True}, {}, "low", id="bool-host-id"),
            pytest.param("linux", {"hostapi": 1}, {}, "low", id="missing-host-name"),
            pytest.param("linux", "error", {}, "low", id="device-query-error"),
            pytest.param(
                "linux", {"hostapi": 1}, "error", "low", id="host-query-error"
            ),
            pytest.param(
                "win32", {"hostapi": 1}, {"name": "ALSA"}, "low", id="windows"
            ),
        ],
    )
    @pytest.mark.asyncio()
    async def test_input_latency_scope_and_native_callback_contract(
        self,
        monkeypatch: pytest.MonkeyPatch,
        platform,
        device_info,
        host_info,
        expected_latency,
    ) -> None:
        monkeypatch.setattr(sys, "platform", platform)
        # Isolate callback/blocksize selection with the fake device here.
        # COM lifetime has its own Fake Ole32 regression suite.
        monkeypatch.setattr(
            "rigplane.audio.backend._WindowsMtaLease.acquire", lambda _self: None
        )
        monkeypatch.setattr(
            "rigplane.audio.backend._WindowsMtaLease.release", lambda _self: None
        )
        created: list[dict[str, object]] = []
        queries: list[tuple[str, int]] = []

        class FakeSd:
            @staticmethod
            def query_devices(index):
                queries.append(("device", index))
                if device_info == "error":
                    raise RuntimeError("device metadata unavailable")
                return device_info

            @staticmethod
            def query_hostapis(index):
                queries.append(("host", index))
                if host_info == "error":
                    raise RuntimeError("host metadata unavailable")
                return host_info

            class InputStream:
                def __init__(self, **kw: object) -> None:
                    created.append(kw)
                    self.started = False
                    self.stopped = False
                    self.closed = False

                def start(self) -> None:
                    self.started = True

                def stop(self) -> None:
                    self.stopped = True

                def close(self) -> None:
                    self.closed = True

                def read(self, _frames: int) -> object:  # pragma: no cover
                    raise AssertionError("capture must not use blocking read()")

            class OutputStream(InputStream):
                pass

            class Stream(InputStream):
                pass

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), object()))
        # frame_ms is advisory only on non-darwin: the capture period is engine-native.
        stream = backend.open_rx(
            AudioDeviceId(19), sample_rate=48_000, channels=1, frame_ms=20
        )
        assert isinstance(stream, RxStream)

        await stream.start(lambda _pcm: None)
        assert stream.running

        assert len(created) == 1
        kwargs = created[0]
        assert kwargs["blocksize"] == 0
        assert callable(kwargs["callback"])
        assert kwargs["samplerate"] == 48_000
        assert kwargs["channels"] == 1
        assert kwargs["dtype"] == "int16"
        assert kwargs["latency"] == expected_latency
        # device is passed as the integer index, unchanged.
        assert kwargs["device"] == 19

        await stream.stop()
        assert not stream.running

        reopened = backend.open_rx(AudioDeviceId(19))
        await reopened.start(lambda _pcm: None)
        await reopened.stop()
        assert created[1]["latency"] == expected_latency
        assert created[1]["blocksize"] == 0
        if platform == "win32":
            assert queries == []
        else:
            assert [q for q in queries if q[0] == "device"] == [
                ("device", 19),
                ("device", 19),
            ]
            host_id = (
                device_info.get("hostapi") if isinstance(device_info, dict) else None
            )
            expected_hosts = (
                [("host", 1), ("host", 1)]
                if type(host_id) is int and host_id >= 0
                else []
            )
            assert [q for q in queries if q[0] == "host"] == expected_hosts
        query_count = len(queries)
        playback = backend.open_tx(AudioDeviceId(0))
        await playback.start()
        await playback.stop()
        duplex = backend.open_duplex(AudioDeviceId(0))
        await duplex.start(lambda _pcm: None)
        await duplex.stop()
        assert created[2]["latency"] == created[3]["latency"] == "low"
        assert created[2]["blocksize"] == created[3]["blocksize"] == 960
        assert len(queries) == query_count

    @pytest.mark.asyncio()
    async def test_open_rx_darwin_blocksize_matches_frame(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """darwin RX opens at the configured frame boundary (MOR-2465).

        Non-default rate/frame_ms (44_100 Hz, 10 ms) exercise the formula:
        44_100 * 10 // 1000 = 441, so the assertion cannot pass by
        hardcoding the default 960. Capture stays callback-driven: the
        stream must register ``callback=`` and never use blocking ``read()``.
        """
        monkeypatch.setattr(sys, "platform", "darwin")
        created: list[dict[str, object]] = []

        class FakeSd:
            class InputStream:
                def __init__(self, **kw: object) -> None:
                    created.append(kw)
                    self.started = False
                    self.stopped = False
                    self.closed = False

                def start(self) -> None:
                    self.started = True

                def stop(self) -> None:
                    self.stopped = True

                def close(self) -> None:
                    self.closed = True

                def read(self, _frames: int) -> object:  # pragma: no cover
                    raise AssertionError("capture must not use blocking read()")

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), object()))
        stream = backend.open_rx(
            AudioDeviceId(0), sample_rate=44_100, channels=1, frame_ms=10
        )
        assert isinstance(stream, RxStream)

        await stream.start(lambda _pcm: None)
        assert stream.running

        assert len(created) == 1
        kwargs = created[0]
        assert kwargs["blocksize"] == 441
        assert kwargs["samplerate"] == 44_100
        assert kwargs["channels"] == 1
        assert kwargs["dtype"] == "int16"
        assert kwargs["latency"] == "low"
        assert kwargs["device"] == 0
        assert callable(kwargs["callback"])

        # Default 48 kHz / 20 ms -> 960 on darwin (same formula, defaults).
        stream_default = backend.open_rx(
            AudioDeviceId(0), sample_rate=48_000, channels=1, frame_ms=20
        )
        await stream_default.start(lambda _pcm: None)
        assert created[1]["blocksize"] == 960

        await stream.stop()
        assert not stream.running
        await stream_default.stop()
        assert not stream_default.running

    @pytest.mark.asyncio()
    async def test_open_rx_callback_emits_fixed_frame_ms_frames_lossless(self) -> None:
        """Re-chunk invariant: variable-size device blocks are losslessly
        accumulated and re-emitted to the consumer as FIXED frame_ms-sized
        frames (the downstream PCM-TX validator rejects any other size).

        The PortAudio callback delivers engine-native blocks whose frame count
        varies (480, 480, 200, 760, 480, ...). The capture path must accumulate
        them and hand the consumer only whole frame_ms frames (960 samples =
        1920 bytes s16le mono @ 48 kHz / 20 ms), with every sample delivered in
        order, byte-for-byte equal to the input concatenation truncated to a
        whole number of frames. No loss/dup/reorder. The re-chunk is of a
        continuous callback stream, so it adds no scheduling seam (the ~50 Hz
        comb came from the old blocking read's inter-read gap, not re-chunking).
        """

        class FakeIndata:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def tobytes(self) -> bytes:
                return self._payload

        captured_cb: dict[str, object] = {}

        class FakeSd:
            class InputStream:
                def __init__(self, **kw: object) -> None:
                    captured_cb["cb"] = kw["callback"]

                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    pass

                def close(self) -> None:
                    pass

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), object()))
        stream = backend.open_rx(
            AudioDeviceId(0), sample_rate=48_000, channels=1, frame_ms=20
        )

        received: list[bytes] = []
        await stream.start(received.append)

        cb = captured_cb["cb"]
        assert callable(cb)

        # A reference s16le mono stream split into VARIABLE-size device blocks
        # (480, 480, 200, 760, 480 samples = 2400). The sequence crosses frame
        # boundaries mid-block so re-chunking is genuinely exercised.
        import struct

        frame_samples = 960
        frame_bytes = frame_samples * 2  # 1920 bytes (s16le mono)
        # 2880 samples = exactly 3 whole frames once the final block lands.
        total_samples = 2880
        reference = b"".join(struct.pack("<h", v % 32768) for v in range(total_samples))
        block_splits = (480, 480, 200, 760, 480)  # samples; sums to 2400
        offset = 0
        for n_frames in block_splits:
            chunk = reference[offset : offset + n_frames * 2]
            offset += n_frames * 2
            cb(FakeIndata(chunk), n_frames, None, None)  # type: ignore[operator]

        # 2400 buffered samples -> two whole 960-sample frames emerge; the
        # trailing 480-sample remainder stays buffered (not yet a whole frame).
        assert len(received) == 2
        for frame in received:
            assert len(frame) == frame_bytes  # 1920 bytes / 20 ms each
        assert b"".join(received) == reference[: 2 * frame_bytes]  # in order, no dup

        # A final 480-sample block completes the third frame, draining the
        # remainder. All 2880 samples now delivered as 3 fixed frames.
        cb(FakeIndata(reference[offset:]), 480, None, None)  # type: ignore[operator]
        assert len(received) == 3
        assert all(len(f) == frame_bytes for f in received)
        assert b"".join(received) == reference  # every sample, in order

        await stream.stop()
        # After stop the consumer is detached and the accumulator is cleared: a
        # late callback is a no-op (the audio thread may fire once during
        # teardown).
        cb(FakeIndata(b"\xff" * frame_bytes), 960, None, None)  # type: ignore[operator]
        assert len(received) == 3

    @pytest.mark.asyncio()
    async def test_open_rx_callback_honors_frame_ms(self) -> None:
        """frame_ms sizes the emitted frame: 10 ms -> 480 samples -> 960 bytes."""

        class FakeIndata:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def tobytes(self) -> bytes:
                return self._payload

        captured_cb: dict[str, object] = {}

        class FakeSd:
            class InputStream:
                def __init__(self, **kw: object) -> None:
                    captured_cb["cb"] = kw["callback"]

                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    pass

                def close(self) -> None:
                    pass

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), object()))
        stream = backend.open_rx(
            AudioDeviceId(0), sample_rate=48_000, channels=1, frame_ms=10
        )

        received: list[bytes] = []
        await stream.start(received.append)
        cb = captured_cb["cb"]

        # 1000 samples in one block -> two 480-sample (960-byte) frames, 40 left.
        block = b"\x01\x02" * 1000
        cb(FakeIndata(block), 1000, None, None)  # type: ignore[operator]

        assert len(received) == 2
        for frame in received:
            assert len(frame) == 480 * 2  # 960 bytes / 10 ms each

        await stream.stop()

    @pytest.mark.asyncio()
    async def test_open_rx_capture_health_records_input_overflow(self) -> None:
        class FakeIndata:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def tobytes(self) -> bytes:
                return self._payload

        captured_cb: dict[str, object] = {}

        class FakeSd:
            class InputStream:
                def __init__(self, **kw: object) -> None:
                    captured_cb["cb"] = kw["callback"]

                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    pass

                def close(self) -> None:
                    pass

        class Status:
            input_overflow = True

            def __bool__(self) -> bool:
                return True

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), object()))
        stream = backend.open_rx(
            AudioDeviceId(0), sample_rate=48_000, channels=1, frame_ms=20
        )
        received: list[bytes] = []
        await stream.start(received.append)

        cb = captured_cb["cb"]
        frame = b"\x01\x02" * 960
        cb(FakeIndata(frame), 960, None, Status())  # type: ignore[operator]

        assert received == [frame]
        assert stream.capture_health.frames_delivered == 1
        assert stream.capture_health.input_overflow_events == 1
        assert stream.capture_health.callback_status_flags == {"input_overflow": 1}

        await stream.stop()

    @pytest.mark.asyncio()
    async def test_open_rx_capture_health_records_input_underflow(self) -> None:
        class FakeIndata:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def tobytes(self) -> bytes:
                return self._payload

        captured_cb: dict[str, object] = {}

        class FakeSd:
            class InputStream:
                def __init__(self, **kw: object) -> None:
                    captured_cb["cb"] = kw["callback"]

                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    pass

                def close(self) -> None:
                    pass

        class Status:
            input_underflow = True

            def __bool__(self) -> bool:
                return True

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), object()))
        stream = backend.open_rx(
            AudioDeviceId(0), sample_rate=48_000, channels=1, frame_ms=20
        )
        received: list[bytes] = []
        await stream.start(received.append)

        cb = captured_cb["cb"]
        frame = b"\x03\x04" * 960
        cb(FakeIndata(frame), 960, None, Status())  # type: ignore[operator]

        assert received == [frame]
        assert stream.capture_health.frames_delivered == 1
        assert stream.capture_health.input_underflow_events == 1
        assert stream.capture_health.callback_status_flags == {"input_underflow": 1}

        await stream.stop()

    @pytest.mark.asyncio()
    async def test_open_duplex_capture_health_records_input_overflow_separately(
        self,
    ) -> None:
        class FakeIndata:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def tobytes(self) -> bytes:
                return self._payload

        captured: dict[str, object] = {}

        class FakeSd:
            class Stream:
                def __init__(self, **kw: object) -> None:
                    captured["cb"] = kw["callback"]

                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    pass

                def close(self) -> None:
                    pass

        class Status:
            input_overflow = True

            def __bool__(self) -> bool:
                return True

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), object()))
        stream = backend.open_duplex(
            AudioDeviceId(0),
            sample_rate=48_000,
            channels=1,
            frame_ms=20,
            tx_channels=1,
        )
        received: list[bytes] = []
        await stream.start(received.append)

        cb = captured["cb"]
        frame = b"\x05\x06" * 960
        outdata = bytearray(960 * 2)
        cb(FakeIndata(frame), outdata, 960, None, Status())  # type: ignore[operator]

        assert received == [frame]
        assert stream.capture_health.frames_delivered == 1
        assert stream.capture_health.input_overflow_events == 1
        assert stream.capture_health.callback_status_flags == {"input_overflow": 1}
        assert stream.write_health.callback_status_flags["input_overflow"] == 1

        await stream.stop()

    def test_open_tx_returns_tx_stream(self) -> None:
        class FakeSd:
            class OutputStream:
                def __init__(self, **kw: object) -> None:
                    pass

        class FakeNp:
            pass

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), FakeNp()))
        stream = backend.open_tx(AudioDeviceId(0))
        assert isinstance(stream, TxStream)

    @pytest.mark.asyncio()
    async def test_portaudio_tx_write_drops_oldest_when_buffer_full(self) -> None:
        """``playout="immediate"`` (every TX-to-radio caller) keeps the ring
        free-running at the 1 s capacity and an overflowing write drops the
        oldest queued frames one at a time — the pre-MOR-4013 behaviour,
        byte-identical (MOR-4013; the default is the adaptive RX policy)."""

        class FakeSd:
            class OutputStream:
                def __init__(self, **kw: object) -> None:
                    pass

                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    pass

                def close(self) -> None:
                    pass

        class FakeNp:
            pass

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), FakeNp()))
        stream = backend.open_tx(
            AudioDeviceId(0),
            sample_rate=48_000,
            channels=16,
            frame_ms=20,
            playout="immediate",
        )
        await stream.start()

        frame = b"x" * (320 * 16 * 2)
        for _ in range(180):
            await stream.write(frame)

        health = stream.write_health
        assert health.fill_target_ms == 0.0
        assert health.frames_queued == 180
        assert health.frames_dropped == 30
        assert health.overrun_events == 30
        assert health.buffered_audio_ms == pytest.approx(1000.0)
        assert health.dropped_audio_ms == pytest.approx(200.0)
        assert health.overrun_audio_ms == pytest.approx(200.0)

        await stream.stop()

    @pytest.mark.asyncio()
    async def test_portaudio_tx_write_trims_once_to_fill_target_when_capped(
        self,
    ) -> None:
        """Enqueue overrun trims the ring once back to the fill target.

        The hard cap is fill target (300 ms) + headroom (300 ms) = 600 ms.
        Each overflowing write drops the stalest audio back down to the 300 ms
        target in ONE trim (MOR-4013) instead of the old per-write frame drop
        that pinned a free-running 1 s ring at capacity. Adaptive is the
        default; TX-to-radio streams pass ``playout="immediate"`` explicitly
        and keep the free-running ring.
        """

        class FakeSd:
            class OutputStream:
                def __init__(self, **kw: object) -> None:
                    pass

                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    pass

                def close(self) -> None:
                    pass

        class FakeNp:
            pass

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), FakeNp()))
        stream = backend.open_tx(
            AudioDeviceId(0),
            sample_rate=48_000,
            channels=16,
            frame_ms=20,
        )
        await stream.start()

        frame = b"x" * (320 * 16 * 2)
        for _ in range(180):
            await stream.write(frame)

        # The cap fits 90 writes of 320 samples. Writes 91 and 137 trim
        # 46 writes each, leaving 180 - 92 = 88 writes buffered at the end.
        # Health ms fields are rounded to 3 decimals, so compare with a
        # 1e-3 absolute tolerance.
        health = stream.write_health
        assert health.fill_target_ms == 300.0
        assert health.frames_queued == 180
        assert health.frames_dropped == 92
        assert health.overrun_events == 2
        assert health.buffered_audio_ms == pytest.approx(28_160 / 48.0, abs=1e-3)
        assert health.dropped_audio_ms == pytest.approx(29_440 / 48.0, abs=1e-3)
        assert health.overrun_audio_ms == pytest.approx(29_440 / 48.0, abs=1e-3)

        await stream.stop()

    @pytest.mark.timeout(30)
    @pytest.mark.asyncio()
    async def test_portaudio_tx_callback_consumes_realtime_without_blocking_write(
        self,
        virtual_clock: VirtualClock,
    ) -> None:
        """TX-to-radio streams (``playout="immediate"``) keep the free-running
        ring: the callback consumes frames in real time with the exact
        bit-copy path, and a fully queued second drains to empty — the
        pre-MOR-4013 behaviour, byte-identical. The adaptive variant of this
        test lives in TestPortAudioTxFillTargetAndDrift.

        The enqueue path never parks on a timer (writes enqueue into the
        ring synchronously), so the test requires completion without
        advancing the clock at all: a blocking-write regression leaves the
        task pending and fails here instead of passing on a frozen
        deadline. The real watchdog stays only as a hang guard.
        """
        created: list[object] = []

        class FakeSd:
            class OutputStream:
                def __init__(self, **kw: object) -> None:
                    self.callback = kw["callback"]
                    created.append(self)

                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    pass

                def close(self) -> None:
                    pass

        def frame(idx: int) -> bytes:
            out = bytearray()
            base = idx * 320 * 16
            for sample in range(320):
                for channel in range(16):
                    value = (base + sample * 16 + channel) % 32768
                    out.extend(value.to_bytes(2, "little", signed=True))
            return bytes(out)

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), object()))
        stream = backend.open_tx(
            AudioDeviceId(0),
            sample_rate=48_000,
            channels=16,
            frame_ms=20,
            playout="immediate",
        )
        await stream.start()
        output = created[0]

        input_frames = [frame(idx) for idx in range(150)]
        output_frames: list[bytes] = []

        async def enqueue_one_second() -> None:
            for pcm in input_frames:
                await stream.write(pcm)

        enqueue_task = asyncio.ensure_future(enqueue_one_second())
        try:
            # Settle without advancing the clock, then require completion:
            # the old wall-clock 0.25 s bound cannot expire on a virtual
            # loop nobody advances, so only an explicit done-check enforces
            # the nonblocking contract.
            await virtual_clock.elapse(0)
            assert enqueue_task.done(), (
                "enqueue parked instead of completing without waiting"
            )
            await enqueue_task
        finally:
            if not enqueue_task.done():
                enqueue_task.cancel()
            await asyncio.gather(enqueue_task, return_exceptions=True)
        assert stream.write_health.buffered_audio_ms == pytest.approx(1000.0)

        for _ in range(50):
            outdata = bytearray(960 * 16 * 2)
            output.callback(outdata, 960, None, None)  # type: ignore[attr-defined]
            output_frames.append(bytes(outdata))

        assert b"".join(output_frames) == b"".join(input_frames)
        assert len(output_frames) == 50
        assert [len(write) for write in output_frames] == [960 * 16 * 2] * 50

        health = stream.write_health
        assert health.frames_queued == 150
        assert health.frames_dropped == 0
        assert health.write_attempts == 50
        assert health.writes_completed == 50
        assert health.enqueued_audio_ms == pytest.approx(1000.0)
        assert health.queued_audio_ms == pytest.approx(1000.0)
        assert health.buffered_audio_ms == 0.0
        assert health.callback_consumed_audio_ms == pytest.approx(1000.0)
        assert health.consumed_audio_ms == pytest.approx(1000.0)
        assert health.callback_output_audio_ms == pytest.approx(1000.0)
        assert health.written_audio_ms == pytest.approx(1000.0)
        assert health.dropped_audio_ms == 0.0
        assert health.callback_underrun_audio_ms == 0.0
        assert health.underrun_audio_ms == 0.0
        assert health.callback_calls_per_sec_ewma is not None
        assert health.write_calls_per_sec_ewma is not None

        await stream.stop()

    @pytest.mark.asyncio()
    async def test_portaudio_tx_dry_ring_counts_one_refill_and_silence(
        self,
    ) -> None:
        """A stalled fill-target producer drops the stream to unprimed ONCE:
        the dry block counts a single underrun/refill event and later silent
        blocks count nothing until the ring refills to the target (MOR-4013).

        Each 960-sample block consumes at least floor(960 x 0.9998) = 959
        samples while primed. Drain until the first dry event fires.
        """
        created: list[object] = []

        class FakeSd:
            class OutputStream:
                def __init__(self, **kw: object) -> None:
                    self.callback = kw["callback"]
                    created.append(self)

                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    pass

                def close(self) -> None:
                    pass

        def frame(idx: int) -> bytes:
            value = 3000 + 37 * idx
            # 960 stereo audio frames (20 ms @ 48 kHz) of a constant value.
            return value.to_bytes(2, "little", signed=True) * 1920

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), np))
        stream = backend.open_tx(
            AudioDeviceId(0),
            sample_rate=48_000,
            channels=2,
        )
        await stream.start()
        callback = created[0].callback  # type: ignore[attr-defined]

        # Prime with exactly 300 ms of audio (15 × 20 ms).
        for idx in range(15):
            await stream.write(frame(idx))

        outdata = bytearray(960 * 2 * 2)
        # At the target, the first block takes the exact copy path.
        callback(outdata, 960, None, None)  # type: ignore[operator]
        assert bytes(outdata) == frame(0)

        # Drain without replenishing until the ring goes dry ONCE.
        for _ in range(16):
            callback(outdata, 960, None, None)  # type: ignore[operator]
            if stream.write_health.refill_events == 1:
                break
        assert stream.write_health.refill_events == 1
        # The dry block was full-block silence.
        assert bytes(outdata) == b"\x00" * (960 * 2 * 2)

        # Further starved blocks are plain unprimed silence: no per-block
        # underrun accounting.
        for _ in range(2):
            callback(outdata, 960, None, None)  # type: ignore[operator]
            assert bytes(outdata) == b"\x00" * (960 * 2 * 2)

        health = stream.write_health
        assert health.underrun_events == 1
        assert health.refill_events == 1
        assert health.playback_read_ratio == 1.0

        # Drop the dry leftover, refill to the target: playback resumes from
        # the next written frame bit-exact and no new events are counted.
        await stream.discard_queued()
        for idx in range(15, 30):
            await stream.write(frame(idx))
        callback(outdata, 960, None, None)  # type: ignore[operator]
        assert bytes(outdata) == frame(15)

        health = stream.write_health
        assert health.underrun_events == 1
        assert health.refill_events == 1

        await stream.stop()

    @pytest.mark.asyncio()
    async def test_portaudio_tx_callback_reports_underrun_with_silence(
        self,
    ) -> None:
        backend = PortAudioBackend(dependency_loader=lambda: (object(), object()))
        stream = backend.open_tx(
            AudioDeviceId(0), sample_rate=48_000, channels=2, playout="immediate"
        )
        outdata = bytearray(960 * 2 * 2)

        stream._output_callback(outdata, 960, None, None)  # type: ignore[attr-defined]

        assert bytes(outdata) == b"\x00" * (960 * 2 * 2)
        health = stream.write_health
        assert health.write_attempts == 1
        assert health.writes_completed == 1
        assert health.callback_consumed_audio_ms == 0.0
        assert health.consumed_audio_ms == 0.0
        assert health.callback_output_audio_ms == pytest.approx(20.0)
        assert health.written_audio_ms == pytest.approx(20.0)
        assert health.callback_underrun_events == 1
        assert health.underrun_events == 1
        assert health.callback_underrun_audio_ms == pytest.approx(20.0)
        assert health.underrun_audio_ms == pytest.approx(20.0)

    @pytest.mark.asyncio()
    async def test_portaudio_tx_callback_handles_output_failure(self) -> None:
        class FakeSd:
            class OutputStream:
                def __init__(self, **kw: object) -> None:
                    pass

                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    pass

                def close(self) -> None:
                    pass

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), object()))
        stream = backend.open_tx(AudioDeviceId(0))

        await stream.start()
        await stream.write(b"\x00\x01")
        outdata = bytearray(1)
        stream._output_callback(outdata, 1, None, None)  # type: ignore[attr-defined]

        health = stream.write_health
        assert health.frames_queued == 1
        assert health.write_attempts == 1
        assert health.writes_completed == 0
        assert health.write_failures == 1
        assert health.callback_errors == 1
        assert health.last_error is not None
        assert health.last_error.startswith("ValueError: output buffer is 1 bytes")
        assert outdata == bytearray(1)

        await stream.stop()

    @pytest.mark.asyncio()
    async def test_portaudio_tx_callback_preserves_2ch_interleaving(self) -> None:
        backend = PortAudioBackend(dependency_loader=lambda: (object(), object()))
        stream = backend.open_tx(
            AudioDeviceId(0), sample_rate=48_000, channels=2, playout="immediate"
        )
        pcm = b"".join(
            value.to_bytes(2, "little", signed=True)
            for value in (100, -100, 200, -200, 300, -300)
        )

        stream._running = True  # type: ignore[attr-defined]
        await stream.write(pcm)
        outdata = bytearray(len(pcm))
        stream._output_callback(outdata, 3, None, None)  # type: ignore[attr-defined]

        assert bytes(outdata) == pcm
        assert stream.write_health.underrun_events == 0

    @pytest.mark.asyncio()
    async def test_portaudio_tx_callback_records_status_flags(self) -> None:
        class Status:
            output_underflow = True

            def __bool__(self) -> bool:
                return True

        backend = PortAudioBackend(dependency_loader=lambda: (object(), object()))
        stream = backend.open_tx(
            AudioDeviceId(0), sample_rate=48_000, channels=2, playout="immediate"
        )
        outdata = bytearray(960 * 2 * 2)

        stream._output_callback(outdata, 960, None, Status())  # type: ignore[attr-defined]

        health = stream.write_health
        assert health.callback_status_flags == {"output_underflow": 1}
        assert health.underrun_events == 1
        assert health.refill_events == 0

    @pytest.mark.timeout(30)
    @pytest.mark.asyncio()
    async def test_portaudio_tx_stop_closes_without_drain_wait(
        self, virtual_clock: VirtualClock
    ) -> None:
        # stop() closes the handle synchronously without parking on a
        # timer, so the test requires completion without advancing the
        # clock at all: a drain-wait regression leaves the task pending
        # and fails here instead of passing on a frozen deadline. The
        # real watchdog stays only as a hang guard.
        created: list[object] = []

        class FakeSd:
            class OutputStream:
                def __init__(self, **kw: object) -> None:
                    self.stopped = False
                    self.closed = False
                    created.append(self)

                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    self.stopped = True

                def close(self) -> None:
                    self.closed = True

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), object()))
        stream = backend.open_tx(AudioDeviceId(0), sample_rate=48_000, channels=16)
        await stream.start()
        await stream.write(b"x" * (320 * 16 * 2))

        stop_task = asyncio.ensure_future(stream.stop())
        try:
            # Settle without advancing the clock, then require completion:
            # the old wall-clock 0.05 s bound cannot expire on a virtual
            # loop nobody advances, so only an explicit done-check enforces
            # the no-drain-wait contract.
            await virtual_clock.elapse(0)
            assert stop_task.done(), "stop parked instead of closing without waiting"
            await stop_task
        finally:
            if not stop_task.done():
                stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)

        output = created[0]
        assert output.stopped is True  # type: ignore[attr-defined]
        assert output.closed is True  # type: ignore[attr-defined]
        assert stream.write_health.buffered_audio_ms == 0.0


# ---------------------------------------------------------------------------
# MOR-6799 — cumulative inserted silence in adaptive playback stream health
# ---------------------------------------------------------------------------


class TestPortAudioTxSilenceHealth:
    """`callback_silence_audio_ms` counts zero-filled adaptive output (MOR-6799).

    The adaptive callback zero-fills the whole starved block and every refill
    block, while `callback_underrun_audio_ms` holds only the first block's
    input shortfall. The cumulative silence counter is what consumers use to
    learn how much silence was actually played.
    """

    FRAME_SAMPLES = 960  # 20 ms @ 48 kHz mono
    FRAME_BYTES = FRAME_SAMPLES * 2

    def _make_stream(
        self, *, immediate: bool = False
    ) -> tuple[_PortAudioTxStream, list[Callable[..., None]]]:
        callbacks: list[Callable[..., None]] = []

        class FakeSd:
            class OutputStream:
                def __init__(
                    self, *, callback: Callable[..., None], **kw: object
                ) -> None:
                    callbacks.append(callback)

                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    pass

                def close(self) -> None:
                    pass

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), np))
        stream = backend.open_tx(
            AudioDeviceId(0),
            sample_rate=48_000,
            channels=1,
            frame_ms=20,
            playout="immediate" if immediate else "adaptive",
        )
        assert isinstance(stream, _PortAudioTxStream)
        return stream, callbacks

    def test_silence_counter_defaults_to_none(self) -> None:
        """A stream that does not measure inserted silence reports None, not 0."""
        assert TxStreamHealth().callback_silence_audio_ms is None
        assert TxStreamHealth().to_dict()["callback_silence_audio_ms"] is None

    @pytest.mark.asyncio()
    async def test_adaptive_silence_counts_starved_and_refill_blocks(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level("INFO", logger="rigplane.audio.backend")
        stream, callbacks = self._make_stream()
        await stream.start()
        try:
            callback = callbacks[0]
            silence = b"\x00" * self.FRAME_BYTES
            pcm = b"\x44\x44" * self.FRAME_SAMPLES

            # Prime with exactly 300 ms (15 x 20 ms); the first block plays audio.
            for _ in range(15):
                await stream.write(pcm)
            outdata = bytearray(self.FRAME_BYTES)
            callback(outdata, self.FRAME_SAMPLES, None, None)
            assert bytes(outdata) == pcm
            assert stream.write_health.callback_silence_audio_ms == 0.0

            # Drain without replenishing until the ring goes dry: the dry
            # block is full-block silence.
            for _ in range(20):
                callback(outdata, self.FRAME_SAMPLES, None, None)
                if stream.write_health.refill_events == 1:
                    break
            assert stream.write_health.refill_events == 1
            assert bytes(outdata) == silence

            # Further starved blocks are silent refill blocks.
            extra = 3
            for _ in range(extra):
                callback(outdata, self.FRAME_SAMPLES, None, None)
                assert bytes(outdata) == silence

            health = stream.write_health
            expected_silence_ms = (1 + extra) * 20.0
            assert health.callback_silence_audio_ms == pytest.approx(
                expected_silence_ms
            )
            assert health.to_dict()["callback_silence_audio_ms"] == pytest.approx(
                expected_silence_ms
            )
            # The underrun counter holds only the first block's input
            # shortfall, not the whole silence actually played.
            assert health.callback_underrun_audio_ms < expected_silence_ms

            # Refill to the target and resume: the pending dry episode is
            # reported on the log line, and the cumulative counter survives it.
            await stream.discard_queued()
            for _ in range(15):
                await stream.write(pcm)
            callback(outdata, self.FRAME_SAMPLES, None, None)
            assert bytes(outdata) == pcm
            await stream.write(pcm)
            dry_msgs = [
                record.getMessage()
                for record in caplog.records
                if "adaptive dry" in record.getMessage()
            ]
            assert len(dry_msgs) == 1
            assert f"silence_ms={expected_silence_ms:.3f}" in dry_msgs[0]
            assert stream.write_health.callback_silence_audio_ms == pytest.approx(
                expected_silence_ms
            )

            # A second dry episode grows the cumulative counter further.
            for _ in range(20):
                callback(outdata, self.FRAME_SAMPLES, None, None)
                if stream.write_health.refill_events == 2:
                    break
            assert stream.write_health.refill_events == 2
            assert bytes(outdata) == silence
            extra2 = 1
            for _ in range(extra2):
                callback(outdata, self.FRAME_SAMPLES, None, None)
                assert bytes(outdata) == silence
            assert stream.write_health.callback_silence_audio_ms == pytest.approx(
                expected_silence_ms + (1 + extra2) * 20.0
            )
        finally:
            await stream.stop()

    @pytest.mark.asyncio()
    async def test_immediate_stream_reports_no_silence_counter(self) -> None:
        """`immediate` playout zero-fills starved blocks without measuring them."""
        stream, callbacks = self._make_stream(immediate=True)
        await stream.start()
        try:
            outdata = bytearray(self.FRAME_BYTES)
            callbacks[0](outdata, self.FRAME_SAMPLES, None, None)
            assert bytes(outdata) == b"\x00" * self.FRAME_BYTES
            health = stream.write_health
            assert health.callback_silence_audio_ms is None
            assert health.to_dict()["callback_silence_audio_ms"] is None
        finally:
            await stream.stop()


# ---------------------------------------------------------------------------
# MOR-4013 — RX playback fill target + device-clock drift compensation
# ---------------------------------------------------------------------------


class TestPortAudioTxFillTargetAndDrift:
    """Exercise default adaptive RX playback with a simulated device clock."""

    FRAME_SAMPLES = 960  # 20 ms @ 48 kHz mono
    FRAME_BYTES = FRAME_SAMPLES * 2
    PRIMING_BLOCKS = 15

    def _make_stream(self) -> tuple[_PortAudioTxStream, list[Callable[..., None]]]:
        callbacks: list[Callable[..., None]] = []

        class FakeSd:
            class OutputStream:
                def __init__(
                    self, *, callback: Callable[..., None], **kw: object
                ) -> None:
                    callbacks.append(callback)

                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    pass

                def close(self) -> None:
                    pass

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), np))
        stream = backend.open_tx(
            AudioDeviceId(0),
            sample_rate=48_000,
            channels=1,
            frame_ms=20,
        )
        assert isinstance(stream, _PortAudioTxStream)
        return stream, callbacks

    def _delivery_schedule(
        self,
        blocks: int,
        *,
        producer_ratio: float = 1.0,
        delay_blocks: Callable[[int], int],
    ) -> dict[int, list[int]]:
        """Generate PCM frames at the producer cadence and deliver in order."""
        schedule: dict[int, list[int]] = {}
        last_block = 0
        for index in range(math.floor(blocks * producer_ratio)):
            generated = math.ceil((index + 1) / producer_ratio) - 1
            last_block = max(last_block, generated + delay_blocks(index))
            if last_block >= blocks:
                break
            schedule.setdefault(last_block, []).append(index)
        return schedule

    @staticmethod
    def _swinging_delay(index: int) -> int:
        phase = index % 600  # 12 s @ 50 blocks/s
        return min(phase, 600 - phase) // 30  # 0–10 blocks (0–200 ms)

    @staticmethod
    def _assert_ratio_limited(stream: _PortAudioTxStream) -> None:
        assert 1.0 - 200e-6 <= stream._drift_ratio <= 1.0 + 200e-6

    @pytest.mark.asyncio()
    async def test_a_slowed_read_fills_the_whole_block(self) -> None:
        """Below ratio 1.0 a block consumes fewer frames than it plays; the
        difference must not be overwritten with silence (MOR-6741)."""
        stream, callbacks = self._make_stream()
        await stream.start()
        try:
            pcm = np.full(self.FRAME_SAMPLES, 1000, dtype=np.int16).tobytes()
            for _ in range(self.PRIMING_BLOCKS):
                await stream.write(pcm)
            outdata = bytearray(self.FRAME_BYTES)
            for _ in range(10):  # drain to a fill well under the target
                callbacks[0](outdata, self.FRAME_SAMPLES, None, None)

            for _ in range(1500):
                await stream.write(pcm)
                callbacks[0](outdata, self.FRAME_SAMPLES, None, None)
                assert bytes(outdata) == pcm

            assert stream._drift_ratio < 1.0
        finally:
            await stream.stop()

    @pytest.mark.asyncio()
    async def test_matched_clocks_hold_fill_target_with_bit_exact_copy(
        self,
    ) -> None:
        """Matched producer/device clocks on a fill-target stream: the ring
        holds at the fill target and every block takes the exact
        bit-identical copy path (ratio 1.0, MOR-4013). The producer
        replenishes one 20 ms frame per consumed block, so the fill error
        stays inside the drift deadband and no resampling ever engages."""
        stream, callbacks = self._make_stream()
        await stream.start()
        callback = callbacks[0]

        def frame(idx: int) -> bytes:
            out = bytearray()
            for sample in range(self.FRAME_SAMPLES):
                value = (idx * 100_000 + sample * 37) % 30_001
                out.extend(value.to_bytes(2, "little"))
            return bytes(out)

        blocks = 40
        priming = self.PRIMING_BLOCKS
        input_frames = [frame(idx) for idx in range(priming + blocks)]
        output_frames: list[bytes] = []

        # With matched clocks each callback sees exactly the priming depth.
        for pcm in input_frames[:priming]:
            await stream.write(pcm)
        assert stream.write_health.buffered_audio_ms == 300.0

        for idx in range(blocks):
            outdata = bytearray(self.FRAME_BYTES)
            callback(outdata, self.FRAME_SAMPLES, None, None)
            output_frames.append(bytes(outdata))
            await stream.write(input_frames[priming + idx])
            assert stream.write_health.buffered_audio_ms == 300.0

        assert b"".join(output_frames) == b"".join(input_frames[:blocks])
        assert [len(write) for write in output_frames] == [self.FRAME_BYTES] * blocks

        health = stream.write_health
        assert health.fill_target_ms == 300.0
        assert health.frames_queued == priming + blocks
        assert health.frames_dropped == 0
        assert health.overrun_events == 0
        assert health.underrun_events == 0
        assert health.refill_events == 0
        assert health.playback_read_ratio == 1.0
        assert health.write_attempts == blocks
        assert health.writes_completed == blocks
        assert health.enqueued_audio_ms == (priming + blocks) * 20.0
        assert health.queued_audio_ms == health.enqueued_audio_ms
        assert health.buffered_audio_ms == 300.0
        assert health.callback_consumed_audio_ms == pytest.approx(
            blocks * 20.0, abs=1e-3
        )
        assert health.consumed_audio_ms == pytest.approx(blocks * 20.0, abs=1e-3)
        assert health.callback_output_audio_ms == pytest.approx(blocks * 20.0, abs=1e-3)
        assert health.written_audio_ms == pytest.approx(blocks * 20.0, abs=1e-3)
        assert health.dropped_audio_ms == 0.0
        assert health.callback_underrun_audio_ms == 0.0
        assert health.underrun_audio_ms == 0.0

        await stream.stop()

    @pytest.mark.asyncio()
    async def test_fill_target_discard_reprimes_and_plays_new_frames(
        self,
    ) -> None:
        """``discard_queued`` on a fill-target stream (the bridge RX playback
        sink): the ring drops to unprimed, the next callbacks are silent, and
        frames written after the discard re-prime the target and then play
        intact (MOR-4013). TX-to-radio streams keep the no-priming contract
        pinned by TestPortAudioTxDiscardQueued."""
        stream, callbacks = self._make_stream()
        await stream.start()
        callback = callbacks[0]

        # 300 ms of neutral filler primes the target, then three
        # identifiable 20 ms frames queue behind it.
        filler = b"\x00" * self.FRAME_BYTES
        for _ in range(self.PRIMING_BLOCKS):
            await stream.write(filler)
        frame_a = b"\x11" * self.FRAME_BYTES
        frame_b = b"\x22" * self.FRAME_BYTES
        frame_c = b"\x33" * self.FRAME_BYTES
        for pending in (frame_a, frame_b, frame_c):
            await stream.write(pending)

        # Drain the filler, then consume half of frame A.
        outdata = bytearray(960)
        for _ in range(2 * self.PRIMING_BLOCKS + 1):
            callback(outdata, 480, None, None)
        assert bytes(outdata) == frame_a[:960]

        # Discard: the rest of frame A plus frames B and C — three queued
        # writes are still pending, and the stream drops to unprimed.
        dropped = await stream.discard_queued()
        assert dropped == 3
        assert stream.write_health.queued_frames == 0

        # The next callback produces silence, not the discarded bytes.
        outdata = bytearray(self.FRAME_BYTES)
        callback(outdata, self.FRAME_SAMPLES, None, None)
        assert bytes(outdata) == b"\x00" * self.FRAME_BYTES

        health = stream.write_health
        assert health.discard_events == 1
        assert health.discarded_audio_ms == 50.0

        # Frames written after the discard refill the target and then play
        # next, intact (frame_d first, bit-exact).
        frame_d = b"\x44" * self.FRAME_BYTES
        for _ in range(self.PRIMING_BLOCKS):
            await stream.write(frame_d)
        outdata = bytearray(self.FRAME_BYTES)
        callback(outdata, self.FRAME_SAMPLES, None, None)
        assert bytes(outdata) == frame_d

        # No dry stall happened anywhere in this scenario.
        assert stream.write_health.refill_events == 0
        assert stream.write_health.underrun_events == 0

        await stream.stop()

    @pytest.mark.asyncio()
    async def test_delay_swings_stay_within_buffer_and_ratio_limits(self) -> None:
        stream, callbacks = self._make_stream()
        await stream.start()
        blocks = 600 * 50  # ten minutes at 50 callbacks/s
        schedule = self._delivery_schedule(blocks, delay_blocks=self._swinging_delay)
        pcm = b"\x44\x44" * self.FRAME_SAMPLES
        outdata = bytearray(self.FRAME_BYTES)
        previous_ratio = 1.0
        for block in range(blocks):
            for _ in schedule.get(block, ()):
                await stream.write(pcm)
            callbacks[0](outdata, self.FRAME_SAMPLES, None, None)
            self._assert_ratio_limited(stream)
            assert abs(stream._drift_ratio - previous_ratio) <= 40e-6 * 0.020 + 1e-15
            previous_ratio = stream._drift_ratio

        health = stream.write_health
        assert health.callback_errors == 0
        assert health.underrun_events == health.refill_events == 0
        assert health.overrun_events == 0
        assert health.callback_consumed_audio_ms > 599_000
        await stream.stop()

    @pytest.mark.parametrize("frequency", [1_000, 3_000])
    @pytest.mark.asyncio()
    async def test_delay_swings_keep_each_second_of_tone_in_tune(
        self, frequency: int
    ) -> None:
        stream, callbacks = self._make_stream()
        await stream.start()
        blocks = 600 * 50
        schedule = self._delivery_schedule(blocks, delay_blocks=self._swinging_delay)

        rate = 48_000
        # Both tones have a whole number of periods in a producer block.
        phases = 2 * np.pi * frequency * np.arange(self.FRAME_SAMPLES) / rate
        pcm = np.rint(12_000 * np.sin(phases)).astype(np.int16).tobytes()
        window = bytearray()
        outdata = bytearray(self.FRAME_BYTES)
        started = False
        for block in range(blocks):
            for _ in schedule.get(block, ()):
                await stream.write(pcm)
            callbacks[0](outdata, self.FRAME_SAMPLES, None, None)
            if not started:
                started = any(outdata)
                if not started:
                    continue
            window.extend(outdata)
            if len(window) < rate * 2:
                continue
            played = np.frombuffer(window, dtype=np.int16).astype(np.float64)
            window.clear()
            assert np.sqrt(np.mean(played**2)) > 8_000
            # Interpolate rising zero crossings for sub-sample timing.
            edges = np.flatnonzero((played[:-1] <= 0) & (played[1:] > 0))
            assert len(edges) > 1
            crossings = edges - played[edges] / (played[edges + 1] - played[edges])
            measured = rate * (len(crossings) - 1) / (crossings[-1] - crossings[0])
            assert measured == pytest.approx(frequency, rel=0.0005), block // 50

        health = stream.write_health
        assert health.callback_errors == 0
        assert health.underrun_events == health.refill_events == 0
        assert health.overrun_events == 0
        await stream.stop()

    @pytest.mark.parametrize("mismatch_ppm", [-100, 100])
    @pytest.mark.asyncio()
    async def test_small_clock_mismatch_needs_no_one_shot_corrections(
        self, mismatch_ppm: int
    ) -> None:
        stream, callbacks = self._make_stream()
        await stream.start()
        blocks = 1_200 * 50
        schedule = self._delivery_schedule(
            blocks,
            producer_ratio=1 + mismatch_ppm * 1e-6,
            delay_blocks=lambda _: 0,
        )
        pcm = b"\x44\x44" * self.FRAME_SAMPLES
        outdata = bytearray(self.FRAME_BYTES)
        for block in range(blocks):
            for _ in schedule.get(block, ()):
                await stream.write(pcm)
            callbacks[0](outdata, self.FRAME_SAMPLES, None, None)
            self._assert_ratio_limited(stream)
            if block >= 50:
                # A slower read still fills every output sample.
                assert outdata == pcm

        health = stream.write_health
        assert health.callback_errors == 0
        assert health.underrun_events == health.refill_events == 0
        assert health.overrun_events == 0
        assert health.playback_read_ratio == pytest.approx(
            1.0 + mismatch_ppm * 1e-6, abs=40e-6
        )
        await stream.stop()

    @pytest.mark.asyncio()
    async def test_stall_refills_and_trims_once_with_logs_from_write(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level("INFO", logger="rigplane.audio.backend")
        stream, callbacks = self._make_stream()
        await stream.start()
        pcm = b"\x44\x44" * self.FRAME_SAMPLES
        outdata = bytearray(self.FRAME_BYTES)
        stall_start, stall_end = 750, 825  # 75 × 20 ms = 1.5 s
        for block in range(3_500):
            if block == stall_end:
                # One catch-up write contains the held audio and the new block.
                await stream.write(pcm * (stall_end - stall_start + 1))
                assert stream.write_health.buffered_audio_ms == 300.0
            elif block < stall_start or block > stall_end:
                await stream.write(pcm)
            records_before_callback = len(caplog.records)
            callbacks[0](outdata, self.FRAME_SAMPLES, None, None)
            assert len(caplog.records) == records_before_callback
            self._assert_ratio_limited(stream)

        health = stream.write_health
        assert health.callback_errors == 0
        assert health.underrun_events == health.refill_events == 1
        assert health.overrun_events == 1
        messages = [record.getMessage() for record in caplog.records]
        assert [msg for msg in messages if "adaptive dry" in msg] == [
            "portaudio-tx: adaptive dry silence_ms=1220.000 fill_ms=0.000"
        ]
        assert [msg for msg in messages if "adaptive trim" in msg] == [
            "portaudio-tx: adaptive trim dropped_ms=1220.000 fill_ms=300.000"
        ]
        summaries = [msg for msg in messages if "adaptive summary" in msg]
        assert summaries == [
            "portaudio-tx: adaptive summary ratio_min=1.0000000 ratio_max=1.0000000 "
            "fill_min_ms=0.000 fill_max_ms=300.000 dry_events=1 trim_events=1",
            "portaudio-tx: adaptive summary ratio_min=1.0000000 ratio_max=1.0000000 "
            "fill_min_ms=280.000 fill_max_ms=300.000 dry_events=1 trim_events=1",
        ]
        await stream.stop()

    @pytest.mark.asyncio()
    async def test_slow_device_trims_occasionally_instead_of_pinning_at_capacity(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level("INFO", logger="rigplane.audio.backend")
        stream, callbacks = self._make_stream()
        await stream.start()
        blocks = 6_000
        schedule = self._delivery_schedule(
            blocks, producer_ratio=50 / 49.25, delay_blocks=lambda index: index % 2
        )
        pcm = b"\x44\x44" * self.FRAME_SAMPLES
        outdata = bytearray(self.FRAME_BYTES)
        fills: list[float] = []
        for block in range(blocks):
            for _ in schedule.get(block, ()):
                await stream.write(pcm)
                assert stream.write_health.buffered_audio_ms <= 600.0
            callbacks[0](outdata, self.FRAME_SAMPLES, None, None)
            self._assert_ratio_limited(stream)
            fills.append(stream.write_health.buffered_audio_ms)

        health = stream.write_health
        assert health.callback_errors == 0
        assert health.underrun_events == health.refill_events == 0
        assert 1 <= health.overrun_events <= 7
        trim_records = [msg for msg in caplog.messages if "adaptive trim" in msg]
        assert len(trim_records) == health.overrun_events
        assert 300.0 < float(np.median(fills[250:])) < 600.0
        await stream.stop()


# ---------------------------------------------------------------------------
# MOR-3760 — discard_queued on TX playback streams
# ---------------------------------------------------------------------------


class TestTxStreamHealthDiscardCounters:
    def test_discard_counters_are_exported(self) -> None:
        health = TxStreamHealth(discard_events=2, discarded_audio_ms=40.0)
        assert health.to_dict()["discard_events"] == 2
        assert health.to_dict()["discarded_audio_ms"] == 40.0

    def test_discard_counters_default_to_zero(self) -> None:
        health = TxStreamHealth().to_dict()
        assert health["discard_events"] == 0
        assert health["discarded_audio_ms"] == 0.0


class TestPortAudioTxDiscardQueued:
    """``discard_queued`` drops queued-but-unplayed playback frames (MOR-3760).

    Pinned on the free-running ``playout="immediate"`` stream every
    TX-to-radio caller uses: after a discard, a frame written next plays on
    the very next callback — the pre-MOR-4013 behaviour, byte-identical.
    The adaptive discard contract is pinned in
    TestPortAudioTxFillTargetAndDrift.
    """

    @pytest.mark.asyncio()
    async def test_discard_drops_pending_frames_and_recovers(self) -> None:
        created: list[object] = []

        class FakeSd:
            class OutputStream:
                def __init__(self, **kw: object) -> None:
                    self.callback = kw["callback"]
                    created.append(self)

                def start(self) -> None:
                    pass

                def stop(self) -> None:
                    pass

                def close(self) -> None:
                    pass

        backend = PortAudioBackend(dependency_loader=lambda: (FakeSd(), object()))
        stream = backend.open_tx(
            AudioDeviceId(0),
            sample_rate=48_000,
            channels=1,
            frame_ms=20,
            playout="immediate",
        )
        await stream.start()
        callback = created[0].callback  # type: ignore[attr-defined]

        # Three identifiable 20 ms frames (1920 bytes s16le mono @ 48 kHz).
        frame_a = b"\x11" * 1920
        frame_b = b"\x22" * 1920
        frame_c = b"\x33" * 1920
        for frame in (frame_a, frame_b, frame_c):
            await stream.write(frame)

        # The device clock consumes half of frame A (480 samples = 960 bytes).
        outdata = bytearray(960)
        callback(outdata, 480, None, None)  # type: ignore[operator]
        assert bytes(outdata) == frame_a[:960]

        # Discard: the rest of frame A plus frames B and C — three queued
        # writes are still pending.
        dropped = await stream.discard_queued()
        assert dropped == 3
        assert stream.write_health.queued_frames == 0

        # The next output callback produces silence, not the discarded bytes.
        outdata = bytearray(1920)
        callback(outdata, 960, None, None)  # type: ignore[operator]
        assert bytes(outdata) == b"\x00" * 1920

        health = stream.write_health
        assert health.discard_events == 1
        # 3×1920 - 960 = 4800 bytes = 2400 samples = 50 ms @ 48 kHz mono.
        assert health.discarded_audio_ms == pytest.approx(50.0)

        # A frame written after the discard plays next and intact.
        frame_d = b"\x44" * 1920
        await stream.write(frame_d)
        outdata = bytearray(1920)
        callback(outdata, 960, None, None)  # type: ignore[operator]
        assert bytes(outdata) == frame_d

        # A second discard with nothing queued returns 0; counters unchanged.
        assert await stream.discard_queued() == 0
        health = stream.write_health
        assert health.discard_events == 1
        assert health.discarded_audio_ms == pytest.approx(50.0)

        await stream.stop()

        # Discard on a stopped stream returns 0 and changes nothing.
        assert await stream.discard_queued() == 0
        assert stream.write_health.discard_events == 1


class TestFakeTxStreamPlaybackQueue:
    """The fake models a real playback queue: pending vs played (MOR-3760)."""

    @pytest.mark.asyncio()
    async def test_play_moves_oldest_pending_frames_in_order(
        self, fake_backend: FakeAudioBackend
    ) -> None:
        stream = fake_backend.open_tx(DUPLEX_DEVICE.id)
        await stream.start()
        for frame in (b"\x01", b"\x02", b"\x03"):
            await stream.write(frame)

        assert stream.play(2) == [b"\x01", b"\x02"]
        assert stream.played_frames == [b"\x01", b"\x02"]
        assert stream.pending_frames == [b"\x03"]
        assert stream.play() == [b"\x03"]
        assert stream.pending_frames == []
        assert stream.play() == []
        # written_frames keeps every frame ever written, in order.
        assert stream.written_frames == [b"\x01", b"\x02", b"\x03"]
        await stream.stop()

    @pytest.mark.asyncio()
    async def test_discard_queued_clears_pending_only(
        self, fake_backend: FakeAudioBackend
    ) -> None:
        stream = fake_backend.open_tx(DUPLEX_DEVICE.id)
        assert isinstance(stream, TxStream)
        await stream.start()
        await stream.write(b"\x01")
        await stream.write(b"\x02")
        stream.play(1)

        assert await stream.discard_queued() == 1
        assert stream.pending_frames == []
        assert stream.played_frames == [b"\x01"]
        assert stream.written_frames == [b"\x01", b"\x02"]
        assert stream.discard_events == 1
        assert stream.write_health.discard_events == 1
        assert stream.write_health.discarded_audio_ms == 0.0

        # Nothing queued: no discard event is counted.
        assert await stream.discard_queued() == 0
        assert stream.discard_events == 1

        await stream.stop()
        # Not running: discard is a no-op.
        assert await stream.discard_queued() == 0
        assert stream.discard_events == 1

    @pytest.mark.asyncio()
    async def test_stop_clears_pending_frames_for_a_restart(
        self, fake_backend: FakeAudioBackend
    ) -> None:
        """stop() drops the pending ring like the real PortAudio streams
        (``_PortAudioTxStream.stop`` → ``_clear_buffer``): after a restart,
        play() returns only frames written after the restart (MOR-3760)."""
        stream = fake_backend.open_tx(DUPLEX_DEVICE.id)
        await stream.start()
        await stream.write(b"\x01")
        assert await stream.discard_queued() == 1  # a real discard event
        await stream.write(b"\x02")
        await stream.stop()
        # stop is not a discard event and does not reset the counters.
        assert stream.discard_events == 1

        await stream.start()
        await stream.write(b"\x03")
        assert stream.play() == [b"\x03"]
        assert stream.played_frames == [b"\x03"]
        # written_frames keeps every frame ever written, in order.
        assert stream.written_frames == [b"\x01", b"\x02", b"\x03"]
        assert stream.discard_events == 1
        await stream.stop()
