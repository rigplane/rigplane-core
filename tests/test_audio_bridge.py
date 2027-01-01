"""Tests for audio_bridge module."""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import ctypes.util
import importlib.abc
import importlib.machinery
import sys
import time
import types
from collections.abc import Callable
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from _order_sensitive_radios import ExclusiveUsbRadio, LanLikeRadio

from rigplane.audio._bridge_metrics import BridgeMetrics
from rigplane.audio._bridge_state import BridgeState, BridgeStateChange
from rigplane.audio.backend import (
    AudioDeviceId,
    AudioDeviceInfo,
    FakeAudioBackend,
    FakeRxStream,
    FakeTxStream,
    RxStreamHealth,
)
from rigplane.audio.bus import AudioBus
from rigplane.audio.lan_stream import AudioPacket
from rigplane.audio.session import AudioSession, AudioSessionState
from rigplane.audio_bridge import (
    AudioBridge,
    CHANNELS,
    FRAME_BYTES,
    FRAME_MS,
    SAMPLE_RATE,
    SAMPLES_PER_FRAME,
    derive_bridge_label,
    find_loopback_device,
    list_audio_devices,
)
from rigplane.core.radio_protocol import (
    AudioCapable,
    AudioTransport,
    RxAudioCapable,
    UsbAudioCapable,
    is_rx_only_audio_provider,
)
from rigplane.core.types import AudioCodec
from rigplane.testing.timing import VirtualClock, await_until


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_RP_DEVICE = AudioDeviceInfo(
    id=AudioDeviceId(1),
    name="RigPlane Virtual Cable",
    input_channels=2,
    output_channels=2,
)


class _StateWaiter:
    """Test helper — waits for specific BridgeState transitions via callback."""

    def __init__(self) -> None:
        self.events: list[BridgeStateChange] = []
        self._waiters: dict[BridgeState, asyncio.Event] = {}

    def __call__(self, change: BridgeStateChange) -> None:
        self.events.append(change)
        ev = self._waiters.get(change.current)
        if ev is not None:
            ev.set()

    async def wait_for(
        self, state: BridgeState, *, after: int = 0, timeout: float = 2.0
    ) -> None:
        """Wait until the bridge enters *state*.

        Args:
            state: Target state.
            after: Only consider events at index >= *after* in the event
                list. Use ``len(waiter.events)`` before triggering an
                action to skip earlier transitions.
            timeout: Maximum wait in seconds.
        """
        # Already reached after the cutoff?
        if any(e.current == state for e in self.events[after:]):
            return
        # Need a fresh event — clear any previous one to avoid stale signal
        ev = asyncio.Event()
        self._waiters[state] = ev
        # Check again after registering (race window)
        if any(e.current == state for e in self.events[after:]):
            return
        await asyncio.wait_for(ev.wait(), timeout=timeout)


def _bridge_backend(
    devices: list[AudioDeviceInfo] | None = None,
) -> FakeAudioBackend:
    return FakeAudioBackend(
        devices
        or [
            AudioDeviceInfo(
                id=AudioDeviceId(0),
                name="Built-in Output",
                output_channels=2,
            ),
            _RP_DEVICE,
        ]
    )


def _make_radio() -> types.SimpleNamespace:
    from rigplane.audio_bus import AudioBus

    radio: types.SimpleNamespace = types.SimpleNamespace(
        start_audio_rx_opus=AsyncMock(),
        stop_audio_rx_opus=AsyncMock(),
        start_audio_tx_pcm=AsyncMock(),
        stop_audio_tx_pcm=AsyncMock(),
        push_audio_tx_pcm=AsyncMock(),
        push_audio_tx_opus=AsyncMock(),
    )
    bus = AudioBus(radio)
    radio.audio_bus = bus
    return radio


def _bare_radio(**kwargs: object) -> types.SimpleNamespace:
    """Minimal radio stub for tests that don't call bridge.start()."""
    return types.SimpleNamespace(**kwargs)


class _RxOnlyRadio(RxAudioCapable):
    audio_codec = AudioCodec.PCM_1CH_16BIT
    audio_sample_rate = 16_000
    connected = True

    def __init__(self, caps: set[str] | None = None) -> None:
        self.capabilities = caps
        self._audio_bus = AudioBus(self)
        self._audio_session = AudioSession(self)
        self.callback: Callable[[AudioPacket | None], None] | None = None

    @property
    def audio_bus(self) -> AudioBus:
        return self._audio_bus

    @property
    def audio_session(self) -> AudioSession:
        return self._audio_session

    async def start_rx(self, callback: Callable[[AudioPacket | None], None]) -> None:
        self.callback = callback

    async def stop_rx(self) -> None:
        self.callback = None


async def _drain_bridge_callbacks() -> None:
    """Let call_soon_threadsafe + tx loop callbacks run in tests."""
    for _ in range(5):
        await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


def test_constants():
    assert SAMPLE_RATE == 48000
    assert CHANNELS == 1
    assert FRAME_MS == 20
    assert SAMPLES_PER_FRAME == 960
    assert FRAME_BYTES == 1920


def test_pcm_gain_zero_db_preserves_original_bytes():
    from rigplane.audio.bridge import _apply_pcm_gain_db

    pcm = b"\x00\x80\xff\x7f\x34\x12"

    assert _apply_pcm_gain_db(pcm, 0.0) is pcm


def test_pcm_gain_attenuates_and_amplifies_with_saturation():
    from rigplane.audio.bridge import _apply_pcm_gain_db

    pcm = b"".join(
        sample.to_bytes(2, "little", signed=True)
        for sample in (-20_000, -1_000, 1_000, 20_000)
    )

    attenuated = _apply_pcm_gain_db(pcm, -6.020599913279624)
    amplified = _apply_pcm_gain_db(pcm, 6.020599913279624)

    assert list(memoryview(attenuated).cast("h")) == [-10_000, -500, 500, 10_000]
    assert list(memoryview(amplified).cast("h")) == [-32_768, -2_000, 2_000, 32_767]


def test_bridge_gain_can_be_updated_dynamically():
    bridge = AudioBridge(_bare_radio())

    bridge.set_gains(input_gain_db=6.0)
    bridge.set_gains(output_gain_db=-10.0)

    assert bridge.input_gain_db == 6.0
    assert bridge.output_gain_db == -10.0


@pytest.mark.parametrize(
    ("gain_db", "expected"),
    [
        (1e308, [-32768, 0, 32767]),
        (-1e308, [0, 0, 0]),
    ],
)
def test_pcm_gain_extreme_finite_values(gain_db, expected):
    from rigplane.audio.bridge import _apply_pcm_gain_db

    pcm = b"".join(sample.to_bytes(2, "little", signed=True) for sample in (-1, 0, 1))
    result = _apply_pcm_gain_db(pcm, gain_db)

    assert [
        int.from_bytes(result[index : index + 2], "little", signed=True)
        for index in range(0, len(result), 2)
    ] == expected


@pytest.mark.parametrize("gain_db", [float("nan"), float("inf"), float("-inf")])
def test_bridge_gain_rejects_non_finite_values(gain_db: float):
    bridge = AudioBridge(_bare_radio())

    with pytest.raises(ValueError, match="finite"):
        bridge.set_gains(input_gain_db=gain_db)


# ---------------------------------------------------------------------------
# find_loopback_device (legacy compat)
# ---------------------------------------------------------------------------


def test_find_loopback_device_no_sounddevice():
    with patch.dict("sys.modules", {"sounddevice": None}):
        with pytest.raises(ImportError, match="sounddevice"):
            find_loopback_device("RigPlane Virtual Cable")


def test_find_loopback_device_found():
    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = [
        {"name": "Built-in Output", "index": 0},
        {"name": "RigPlane Virtual Cable Output", "index": 1},
    ]
    with patch.dict("sys.modules", {"sounddevice": mock_sd}):
        dev = find_loopback_device("RigPlane Virtual Cable")
    assert dev is not None
    assert dev["name"] == "RigPlane Virtual Cable Output"


def test_find_loopback_device_not_found():
    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = [
        {"name": "Built-in Output", "index": 0},
        {"name": "Built-in Input", "index": 1},
    ]
    with patch.dict("sys.modules", {"sounddevice": mock_sd}):
        dev = find_loopback_device("RigPlane Virtual Cable")
    assert dev is None


def test_find_loopback_device_auto_detect():
    mock_sd = MagicMock()
    mock_sd.query_devices.return_value = [
        {"name": "Built-in Output", "index": 0},
        {"name": "Loopback Audio", "index": 1},
    ]
    with patch.dict("sys.modules", {"sounddevice": mock_sd}):
        dev = find_loopback_device(None)
    assert dev is not None
    assert dev["name"] == "Loopback Audio"


# ---------------------------------------------------------------------------
# list_audio_devices (legacy compat)
# ---------------------------------------------------------------------------


def test_list_audio_devices():
    mock_sd = MagicMock()
    devs = [{"name": "A", "index": 0}, {"name": "B", "index": 1}]
    mock_sd.query_devices.return_value = devs
    with patch.dict("sys.modules", {"sounddevice": mock_sd}):
        result = list_audio_devices()
    assert result == devs


def test_list_audio_devices_no_sounddevice():
    with patch.dict("sys.modules", {"sounddevice": None}):
        with pytest.raises(ImportError, match="sounddevice"):
            list_audio_devices()


# ---------------------------------------------------------------------------
# AudioBridge init
# ---------------------------------------------------------------------------


def test_bridge_init_defaults():
    radio = _bare_radio()
    bridge = AudioBridge(radio)
    assert not bridge.running
    assert bridge.bridge_state == BridgeState.IDLE
    s = bridge.stats
    assert s["running"] is False
    assert s["bridge_state"] == "idle"
    assert s["reconnect_attempt"] == 0
    assert s["rx_frames"] == 0
    assert s["tx_frames"] == 0
    assert s["rx_drops"] == 0
    assert s["uptime_seconds"] == 0.0
    assert s["rx_interval_ms"] == 0.0
    assert s["tx_interval_ms"] == 0.0
    assert s["buffer_size"] == 0


def test_bridge_init_custom():
    radio = _bare_radio()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as custom_executor:
        bridge = AudioBridge(
            radio,
            device_name="MyDevice",
            sample_rate=8000,
            channels=2,
            frame_ms=40,
            tx_enabled=False,
            tx_executor=custom_executor,
        )
        assert bridge._device_name == "MyDevice"
        assert bridge._sample_rate == 8000
        assert bridge._channels == 2
        assert bridge._frame_ms == 40
        assert bridge._tx_enabled is False
        # tx_executor is deprecated and ignored (backend owns threading):
        # the contract is that the kwarg is still ACCEPTED — constructing
        # with it must not raise. Nothing is stored, so there is no
        # attribute to assert.


# ---------------------------------------------------------------------------
# AudioBridge start — device not found
# ---------------------------------------------------------------------------


async def test_bridge_start_no_device():
    radio = _bare_radio()
    backend = FakeAudioBackend(
        [AudioDeviceInfo(id=AudioDeviceId(0), name="Built-in", output_channels=2)]
    )
    bridge = AudioBridge(radio, device_name="RigPlane Virtual Cable", backend=backend)
    with pytest.raises(RuntimeError, match="Virtual audio device not found"):
        await bridge.start()
    # State should revert to IDLE on start failure
    assert bridge.bridge_state == BridgeState.IDLE


# ---------------------------------------------------------------------------
# Direction-aware loopback detection (RigPlane Virtual Cable split ends)
# ---------------------------------------------------------------------------


def _split_cable_backend() -> FakeAudioBackend:
    """Fake backend modeling the RigPlane driver plus a decoy input-only device.

    The decoy sorts before the cable ends and matches the generic "Virtual"
    candidate — the old direction-blind search picked it for RX playback.
    """
    return FakeAudioBackend(
        [
            AudioDeviceInfo(
                id=AudioDeviceId(0),
                name="Virtual Microphone",
                input_channels=2,
                output_channels=0,
            ),
            AudioDeviceInfo(
                id=AudioDeviceId(1),
                name="RigPlane Virtual Cable Output",
                input_channels=0,
                output_channels=2,
            ),
            AudioDeviceInfo(
                id=AudioDeviceId(2),
                name="RigPlane Virtual Cable Input",
                input_channels=2,
                output_channels=0,
            ),
        ]
    )


async def test_auto_detect_picks_cable_output_for_rx_and_input_for_tx():
    """Auto mode: RX playback → Output end, TX capture → Input end."""
    from rigplane.audio.bridge import _find_device_in_backend

    backend = _split_cable_backend()
    rx_dev = await _find_device_in_backend(backend, None, direction="playback")
    tx_dev = await _find_device_in_backend(backend, None, direction="capture")
    assert rx_dev is not None and rx_dev.name == "RigPlane Virtual Cable Output"
    assert tx_dev is not None and tx_dev.name == "RigPlane Virtual Cable Input"


async def test_input_only_device_is_never_chosen_for_rx_playback():
    """An input-only device must not serve the RX playback leg."""
    from rigplane.audio.bridge import _find_device_in_backend

    backend = _split_cable_backend()
    rx_dev = await _find_device_in_backend(backend, None, direction="playback")
    assert rx_dev is not None
    assert rx_dev.output_channels > 0
    assert rx_dev.name != "Virtual Microphone"


async def test_explicit_tx_device_still_wins():
    """An explicit TX name resolves for the capture direction."""
    from rigplane.audio.bridge import _find_device_in_backend

    backend = FakeAudioBackend(
        [
            AudioDeviceInfo(
                id=AudioDeviceId(0),
                name="RigPlane Virtual Cable Output",
                input_channels=0,
                output_channels=2,
            ),
            AudioDeviceInfo(
                id=AudioDeviceId(1),
                name="USB Microphone",
                input_channels=2,
                output_channels=0,
            ),
        ]
    )
    tx_dev = await _find_device_in_backend(
        backend, "USB Microphone", direction="capture"
    )
    assert tx_dev is not None and tx_dev.name == "USB Microphone"


async def test_bidirectional_loopback_serves_both_directions():
    """A single bidirectional loopback is picked for RX and TX alike."""
    from rigplane.audio.bridge import _find_device_in_backend

    backend = FakeAudioBackend(
        [
            AudioDeviceInfo(
                id=AudioDeviceId(0),
                name="PipeWire Loopback",
                input_channels=2,
                output_channels=2,
            ),
        ]
    )
    rx_dev = await _find_device_in_backend(backend, None, direction="playback")
    tx_dev = await _find_device_in_backend(backend, None, direction="capture")
    assert rx_dev is not None and rx_dev.name == "PipeWire Loopback"
    assert tx_dev is not None and tx_dev.name == "PipeWire Loopback"


async def test_bridge_auto_mode_starts_rx_and_tx_on_split_cable():
    """Auto mode on the split cable: playback + capture legs both come up."""
    radio = _make_radio()
    backend = _split_cable_backend()
    bridge = AudioBridge(radio, backend=backend)
    await bridge.start()
    try:
        assert len(backend.tx_streams) == 1  # radio→device playback (open_tx)
        assert len(backend.rx_streams) == 1  # device→radio capture (open_rx)
        assert backend.rx_streams[0].running
        assert bridge._tx_started
        radio.start_audio_tx_pcm.assert_awaited_once()
    finally:
        await bridge.stop()


# ---------------------------------------------------------------------------
# AudioBridge start + stop — happy path
# ---------------------------------------------------------------------------


async def test_rx_only_bridge_that_never_asked_for_tx_has_nothing_to_report():
    bridge = AudioBridge(
        _RxOnlyRadio(), tx_enabled=False, backend=_split_cable_backend()
    )
    assert not bridge.tx_refused and bridge.direction == "RX only"


@pytest.mark.parametrize(
    ("tx_surface", "expected"),
    [
        (None, True),
        (UsbAudioCapable, True),  # a USB marker alone gives the bridge no TX path
        (AudioCapable, False),  # full legacy surface
        (AudioTransport, False),  # full neutral surface
        ("start_tx", False),  # the one method the neutral path needs
        ("start_audio_tx_pcm", False),  # the one method the legacy path needs
    ],
)
def test_receive_provider_is_rx_only_only_without_a_bridge_tx_path(
    tx_surface, expected
):
    async def arm_tx(self, *args, **kwargs):
        return None

    attrs: dict[str, object] = {}
    bases: tuple[type, ...] = (_RxOnlyRadio,)
    if isinstance(tx_surface, str):
        attrs[tx_surface] = arm_tx
    elif tx_surface is not None:
        bases += (tx_surface,)
        if tx_surface is UsbAudioCapable:
            attrs["has_usb_audio"] = True
    provider = type("_Provider", bases, attrs)()
    assert isinstance(provider, RxAudioCapable)
    assert is_rx_only_audio_provider(provider) is expected


async def test_bridge_from_rx_only_provider_plays_audio_without_capture(monkeypatch):
    radio = _RxOnlyRadio()
    backend = _split_cable_backend()
    acquire_tx = AsyncMock(side_effect=AssertionError("RX-only provider requested TX"))
    monkeypatch.setattr(radio.audio_session, "acquire_tx", acquire_tx)
    bridge = AudioBridge(radio, backend=backend)  # default arguments ask for TX
    assert bridge.tx_refused and bridge.direction == "RX only"
    with patch.object(backend, "open_tx", wraps=backend.open_tx) as open_playback:
        await bridge.start()
    try:
        assert open_playback.call_args.kwargs["sample_rate"] == radio.audio_sample_rate
        assert radio.callback is not None
        frame = b"\x01\x02" * (radio.audio_sample_rate * FRAME_MS // 1000)
        radio.callback(AudioPacket(ident=0x80, send_seq=1, data=frame))
        await _drain_bridge_callbacks()
        assert backend.tx_streams[0].written_frames == [frame]
        assert not backend.rx_streams and not backend.duplex_streams
        assert radio.audio_session.rx_demand == 1
        acquire_tx.assert_not_called()
    finally:
        await bridge.stop()
    assert radio.callback is None


async def test_cli_standalone_rx_only_provider_ignores_default_tx(
    monkeypatch, capsys, caplog
):
    from rigplane.audio import bridge as bridge_module
    from rigplane.cli import _cmd_audio_bridge

    radio = _RxOnlyRadio({"audio"})
    backend = _split_cable_backend()
    monkeypatch.setattr(bridge_module, "PortAudioBackend", lambda: backend)
    caplog.set_level("INFO", logger=bridge_module.__name__)
    args = argparse.Namespace(list_devices=False, device=None, rx_only=False)
    task = asyncio.create_task(_cmd_audio_bridge(radio, args))
    try:
        await await_until(lambda: task.done() or "started (" in caplog.text, timeout=2)
        assert not task.done(), capsys.readouterr()
        assert len(backend.tx_streams) == 1 and backend.tx_streams[0].running
        assert not backend.rx_streams and not backend.duplex_streams
        assert radio.audio_session.tx_demand == 0
    finally:
        if not task.done():
            task.cancel()
        await task
    assert task.result() == 0
    output = capsys.readouterr()
    assert "running (RX only)" in output.out
    assert "TX was not enabled" in output.err


async def test_bridge_start_stop_rx_only():
    radio = _make_radio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio, device_name="RigPlane Virtual Cable", tx_enabled=False, backend=backend
    )
    await bridge.start()

    assert bridge._running
    assert bridge.bridge_state == BridgeState.RUNNING
    assert radio.audio_bus.subscriber_count == 1
    assert len(backend.tx_streams) == 1
    assert backend.tx_streams[0].running
    # The RX playback sink (radio -> speakers) uses the default adaptive
    # policy (MOR-4013): a 300 ms cushion absorbs bursty radio delivery.
    # TX audio to the radio (usb_driver) passes
    # playout="immediate" explicitly and keeps the free-running ring.
    assert backend.tx_streams[0].playout == "adaptive"

    await bridge.stop()
    assert not bridge._running
    assert bridge.bridge_state == BridgeState.IDLE
    assert radio.audio_bus.subscriber_count == 0
    assert backend.tx_streams[0].stopped_count == 1


async def test_bridge_start_already_running():
    radio = _make_radio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio, device_name="RigPlane Virtual Cable", tx_enabled=False, backend=backend
    )
    await bridge.start()
    await bridge.start()  # no-op
    assert radio.audio_bus.subscriber_count == 1
    await bridge.stop()


async def test_bridge_stop_when_not_running():
    radio = _bare_radio()
    bridge = AudioBridge(radio)
    await bridge.stop()  # no-op, no error


# ---------------------------------------------------------------------------
# RX-before-TX start order against a LAN-like state machine (MOR-556)
#
# The order-sensitive radio stubs live in tests/_order_sensitive_radios.py
# (shared fixtures with declared transition graphs, MOR-566).
# ---------------------------------------------------------------------------


async def test_bridge_subscribes_rx_before_arming_tx():
    """Regression MOR-556: bus RX subscribe must happen BEFORE radio TX arm.

    On LAN, ``start_tx`` puts the stream in TRANSMITTING and a subsequent
    ``start_rx`` raises — leaving RX dead and the packet queue undrained.
    """
    radio = LanLikeRadio()
    backend = _bridge_backend()
    bridge = AudioBridge(radio, device_name="RigPlane Virtual Cable", backend=backend)
    await bridge.start()
    try:
        # RX must be live on the radio — the regression left it dead.
        assert radio.audio_bus.rx_active
        assert radio.rx_callback is not None
        # TX is still armed for non-rx_only configs — after RX, never before.
        assert radio.state == "transmitting"
        assert radio.calls == ["start_rx", "start_tx"]
        assert bridge._tx_started
    finally:
        await bridge.stop()
    assert radio.audio_bus.subscriber_count == 0
    assert radio.state == "idle"


async def test_bridge_rx_only_never_arms_tx_on_lan_state_machine():
    """rx_only semantics are preserved by the MOR-556 reorder: no TX arm."""
    radio = LanLikeRadio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio, device_name="RigPlane Virtual Cable", tx_enabled=False, backend=backend
    )
    await bridge.start()
    try:
        assert radio.audio_bus.rx_active
        assert radio.state == "receiving"
        assert "start_tx" not in radio.calls
    finally:
        await bridge.stop()
    assert radio.state == "idle"


# ---------------------------------------------------------------------------
# TX-before-RX start order on same-device exclusive USB duplex (MOR-559)
# ---------------------------------------------------------------------------


async def test_bridge_arms_tx_before_rx_on_exclusive_duplex():
    """Regression MOR-559: ``audio_duplex_mode == "exclusive"`` radios need
    the radio TX leg armed BEFORE the bus RX subscribe (pre-MOR-556 order) —
    the same-device TX open kills an already-running RX capture (-50).
    """
    radio = ExclusiveUsbRadio()
    backend = _bridge_backend()
    bridge = AudioBridge(radio, device_name="RigPlane Virtual Cable", backend=backend)
    await bridge.start()
    try:
        assert radio.calls == ["start_tx", "start_rx"]
        # RX capture must survive bridge start — the regression killed it.
        assert radio.rx_running
        assert radio.audio_bus.rx_active
        assert radio.tx_running
        assert bridge._tx_started
    finally:
        await bridge.stop()
    assert radio.audio_bus.subscriber_count == 0


async def test_bridge_rx_only_on_exclusive_duplex_still_starts_rx():
    """rx_only on an exclusive-duplex radio: RX starts, TX never armed."""
    radio = ExclusiveUsbRadio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio, device_name="RigPlane Virtual Cable", tx_enabled=False, backend=backend
    )
    await bridge.start()
    try:
        assert radio.rx_running
        assert "start_tx" not in radio.calls
    finally:
        await bridge.stop()


# ---------------------------------------------------------------------------
# Radio-side RX/TX demand is declared on the AudioSession (MOR-577)
# ---------------------------------------------------------------------------


async def test_bridge_routes_radio_side_through_audio_session():
    """MOR-577: the bridge declares RX demand + a TX lease on an AudioSession
    wrapping the radio's SHARED bus; the session owns the arming order."""
    from rigplane.audio.session import AudioSession, AudioSessionState

    radio = LanLikeRadio()
    backend = _bridge_backend()
    bridge = AudioBridge(radio, device_name="RigPlane Virtual Cable", backend=backend)
    await bridge.start()
    try:
        assert isinstance(bridge._session, AudioSession)
        # Same bus the web/scope consumers use — never a second bus.
        assert bridge._session.bus is radio.audio_bus
        assert bridge._session.state is AudioSessionState.RX_TX
        assert bridge._session.rx_demand == 1
        assert bridge._session.tx_demand == 1
        assert bridge._tx_lease is not None and not bridge._tx_lease.released
    finally:
        await bridge.stop()
    assert bridge._session.state is AudioSessionState.IDLE
    assert bridge._session.rx_demand == 0
    assert bridge._session.tx_demand == 0


# ---------------------------------------------------------------------------
# Failed initial start must release the bus subscription (MOR-560)
# ---------------------------------------------------------------------------


class _RxStartFailRadio:
    """Radio stub whose RX start fails.

    The AudioBus swallows the ``start_rx`` error (logs "audio-bus: failed to
    start RX") and leaves ``rx_active`` False — the session's RX arm then
    raises, with the just-registered bus subscription unwound.
    """

    def __init__(self) -> None:
        from rigplane.audio_bus import AudioBus

        self.audio_bus = AudioBus(self)

    async def start_rx(
        self, callback: object, *, jitter_depth: int | None = None
    ) -> None:
        raise RuntimeError("RX hardware unavailable")

    async def stop_rx(self) -> None:
        pass


class _OpenFailBackend(FakeAudioBackend):
    """FakeAudioBackend whose playback-stream open raises (post-subscribe)."""

    def open_tx(self, device: AudioDeviceId, **kwargs: object) -> object:
        raise OSError("simulated PortAudio open failure")


async def test_bridge_failed_rx_start_releases_bus_subscription():
    """Regression MOR-560: the session's rx_active=False raise must not
    leak the just-registered bus subscription.

    ``start()`` reverts to IDLE on failure and ``stop()`` early-returns on
    IDLE, so without teardown in the failure path the orphaned subscriber
    stays on the bus forever.
    """
    radio = _RxStartFailRadio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio, device_name="RigPlane Virtual Cable", tx_enabled=False, backend=backend
    )
    with pytest.raises(RuntimeError, match="radio RX failed to start"):
        await bridge.start()
    assert bridge.bridge_state == BridgeState.IDLE
    assert radio.audio_bus.subscriber_count == 0


async def test_bridge_failed_stream_open_releases_bus_subscription():
    """Regression MOR-560: a device-stream open failure AFTER the session
    RX subscribe must tear the subscription down — otherwise the leaked
    subscriber keeps radio RX running with no consumer draining the queue.
    """
    radio = _make_radio()
    backend = _OpenFailBackend(
        [
            AudioDeviceInfo(
                id=AudioDeviceId(0),
                name="Built-in Output",
                output_channels=2,
            ),
            _RP_DEVICE,
        ]
    )
    bridge = AudioBridge(
        radio, device_name="RigPlane Virtual Cable", tx_enabled=False, backend=backend
    )
    with pytest.raises(OSError, match="simulated PortAudio open failure"):
        await bridge.start()
    assert bridge.bridge_state == BridgeState.IDLE
    assert radio.audio_bus.subscriber_count == 0
    # Last-subscriber removal must have stopped radio RX too.
    assert radio.audio_bus.rx_active is False
    radio.stop_audio_rx_opus.assert_awaited_once()


# ---------------------------------------------------------------------------
# RX callback — packets flow from bus to backend TxStream
# ---------------------------------------------------------------------------


async def test_bridge_rx_via_bus():
    radio = _make_radio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio, device_name="RigPlane Virtual Cable", tx_enabled=False, backend=backend
    )
    await bridge.start()

    packet = AudioPacket(ident=0x80, send_seq=0, data=b"\x01\x02\x03")
    radio.audio_bus._on_opus_packet(packet)
    assert bridge._rx_sub._inner._received == 1

    radio.audio_bus._on_opus_packet(None)
    assert bridge._rx_sub._inner._received == 2

    await bridge.stop()


# ---------------------------------------------------------------------------
# Opus RX decoder — native library discovery (MOR-1786)
# ---------------------------------------------------------------------------


class _FakeOpuslibFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Meta-path finder that simulates opuslib's import-time native lookup.

    Mirrors the real ``opuslib`` package: at import time it calls
    ``ctypes.util.find_library("opus")`` and raises a bare ``Exception``
    when the lookup returns ``None``. Keeps these tests deterministic on any
    host — with or without libopus installed, including CI containers.
    """

    def find_spec(
        self,
        fullname: str,
        path: object = None,
        target: object = None,
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname != "opuslib":
            return None
        return importlib.machinery.ModuleSpec(fullname, self)

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> None:
        return None  # default module creation semantics

    def exec_module(self, module: types.ModuleType) -> None:
        from ctypes.util import find_library

        lib_location = find_library("opus")
        if lib_location is None:
            raise Exception("Could not find Opus library. Make sure it is installed.")
        module.lib_location = lib_location

        class Decoder:
            """Minimal stand-in for ``opuslib.Decoder``."""

            def __init__(self, sample_rate: int, channels: int) -> None:
                self.sample_rate = sample_rate
                self.channels = channels

        module.Decoder = Decoder


def _install_fake_opuslib(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route ``import opuslib`` to the fake finder for the test duration."""
    monkeypatch.delitem(sys.modules, "opuslib", raising=False)
    monkeypatch.setattr(sys, "meta_path", [_FakeOpuslibFinder(), *sys.meta_path])


async def test_bridge_opus_decoder_found_via_fallback_prefix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """MOR-1786: the platform lookup finds no libopus (``find_library``
    returns ``None``) but the library exists in a known package-manager
    prefix — the bridge RX decoder must still be created, exactly like the
    transcoder-side fix (MOR-1782)."""
    from rigplane.types import AudioCodec

    _install_fake_opuslib(monkeypatch)
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: None)
    fallback = tmp_path / "libopus.dylib"
    fallback.write_bytes(b"")
    monkeypatch.setattr(
        "rigplane.audio._transcoder._OPUS_LIBRARY_FALLBACK_PATHS",
        (str(fallback),),
    )

    radio = _make_radio()
    radio.audio_codec = AudioCodec.OPUS_1CH
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=False,
        backend=_bridge_backend(),
    )

    await bridge.start()
    try:
        assert bridge._decoder is not None
        assert bridge._decoder.sample_rate == SAMPLE_RATE
        assert bridge._decoder.channels == CHANNELS
        assert sys.modules["opuslib"].lib_location == str(fallback)
    finally:
        await bridge.stop()


async def test_bridge_opus_decoder_absent_everywhere_stays_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """MOR-1786: with libopus absent from the platform lookup AND every
    fallback prefix, the bridge degrades exactly as it does today — the
    opuslib error propagates out of ``start()`` after teardown, no decoder
    is created, and no radio RX demand is left armed."""
    from rigplane.types import AudioCodec

    _install_fake_opuslib(monkeypatch)
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: None)
    monkeypatch.setattr(
        "rigplane.audio._transcoder._OPUS_LIBRARY_FALLBACK_PATHS",
        (str(tmp_path / "libopus.dylib"),),  # deliberately absent
    )

    radio = _make_radio()
    radio.audio_codec = AudioCodec.OPUS_1CH
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=False,
        backend=_bridge_backend(),
    )

    with pytest.raises(Exception, match="Could not find Opus library"):
        await bridge.start()

    assert bridge._decoder is None
    assert bridge.bridge_state == BridgeState.IDLE
    radio.start_audio_rx_opus.assert_not_awaited()


# ---------------------------------------------------------------------------
# TX path — captured audio flows from backend RxStream to radio
# ---------------------------------------------------------------------------


async def test_bridge_tx_path_uses_backend_rx_stream():
    radio = _make_radio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio, device_name="RigPlane Virtual Cable", tx_enabled=True, backend=backend
    )
    await bridge.start()

    assert len(backend.tx_streams) == 1
    assert len(backend.rx_streams) == 1
    assert backend.rx_streams[0].running

    loud_frame = (1000).to_bytes(2, "little", signed=True) * SAMPLES_PER_FRAME
    backend.rx_streams[0].inject_frame(loud_frame)

    await asyncio.sleep(0.05)
    await bridge.stop()

    # PCM session (no opus codec) → push_audio_tx_pcm is called
    assert radio.push_audio_tx_pcm.called or bridge._tx_frames > 0


async def test_bridge_tx_path_keeps_pcm_api_for_opus_radio():
    from rigplane.types import AudioCodec

    radio = _make_radio()
    radio.audio_codec = AudioCodec.OPUS_1CH
    backend = _bridge_backend()

    class _DummyDecoder:
        def __init__(self, *_args: object) -> None:
            pass

    fake_opuslib = types.SimpleNamespace(Decoder=_DummyDecoder)
    with (
        patch("rigplane.audio.bridge._require_opuslib", return_value=None),
        patch.dict("sys.modules", {"opuslib": fake_opuslib}),
    ):
        bridge = AudioBridge(
            radio,
            device_name="RigPlane Virtual Cable",
            tx_enabled=True,
            backend=backend,
        )
        await bridge.start()

        loud_frame = (1000).to_bytes(2, "little", signed=True) * SAMPLES_PER_FRAME
        backend.rx_streams[0].inject_frame(loud_frame)

        await asyncio.sleep(0.05)
        await bridge.stop()

    radio.start_audio_tx_pcm.assert_awaited_once()
    radio.push_audio_tx_pcm.assert_awaited()
    radio.push_audio_tx_opus.assert_not_called()


async def test_bridge_tx_queue_overflow_drops_oldest_and_counts_overrun():
    sent_frames: list[bytes] = []

    async def push_audio_tx_pcm(frame: bytes) -> None:
        sent_frames.append(frame)
        if len(sent_frames) == 2:
            bridge._running = False

    radio = _bare_radio(push_audio_tx_pcm=AsyncMock(side_effect=push_audio_tx_pcm))
    bridge = AudioBridge(radio)
    bridge._tx_queue = asyncio.Queue(maxsize=2)
    bridge._tx_stream = types.SimpleNamespace(running=True)

    stale = (1000).to_bytes(2, "little", signed=True) * SAMPLES_PER_FRAME
    queued = (2000).to_bytes(2, "little", signed=True) * SAMPLES_PER_FRAME
    live = (3000).to_bytes(2, "little", signed=True) * SAMPLES_PER_FRAME

    # Fill the queue before starting the consumer to model a stalled TX loop.
    bridge._enqueue_tx(stale)
    bridge._enqueue_tx(queued)
    bridge._enqueue_tx(live)

    assert bridge.metrics.tx_overruns == 1
    assert bridge.stats["tx_overruns"] == 1
    assert bridge._tx_queue.qsize() == 2

    bridge._running = True
    await asyncio.wait_for(asyncio.create_task(bridge._tx_loop()), timeout=1.0)

    assert sent_frames == [queued, live]
    assert bridge._tx_frames == 2


def test_metrics_include_dedicated_capture_health_separately_from_queue_overruns():
    radio = _bare_radio()
    bridge = AudioBridge(radio)
    bridge._tx_stream = types.SimpleNamespace(
        running=True,
        capture_health=RxStreamHealth(
            input_overflow_events=2,
            input_underflow_events=1,
            callback_status_flags={
                "input_overflow": 2,
                "input_underflow": 1,
            },
        ),
    )

    m = bridge.metrics

    assert m.capture_input_overflows == 2
    assert m.capture_input_underflows == 1
    assert m.capture_callback_status_flags == {
        "input_overflow": 2,
        "input_underflow": 1,
    }
    assert m.tx_overruns == 0


async def test_bridge_tx_silence_gate_counts_suppressed_frames_separately():
    radio = _bare_radio(push_audio_tx_pcm=AsyncMock())
    bridge = AudioBridge(radio)
    bridge._running = True
    bridge._tx_stream = types.SimpleNamespace(
        running=True,
        capture_health=RxStreamHealth(),
    )

    silent = b"\x00\x00" * SAMPLES_PER_FRAME
    bridge._enqueue_tx(silent)

    task = asyncio.create_task(bridge._tx_loop())
    await asyncio.sleep(0.05)
    bridge._running = False
    task.cancel()
    await task

    m = bridge.metrics

    assert m.tx_silence_suppressed == 1
    assert m.capture_input_overflows == 0
    assert m.tx_overruns == 0
    radio.push_audio_tx_pcm.assert_not_awaited()


def _loud_frame(sample: int) -> bytes:
    return sample.to_bytes(2, "little", signed=True) * SAMPLES_PER_FRAME


def _echo_tail_frame_count() -> int:
    """Captured frames in the 0.30 s post-key echo-tail byte budget."""
    from rigplane.audio.bridge import _TX_ECHO_TAIL_DROP_S

    return int(SAMPLE_RATE * _TX_ECHO_TAIL_DROP_S) // SAMPLES_PER_FRAME


async def _run_tx_until(
    bridge: AudioBridge, *, frames: int, timeout: float = 1.0
) -> None:
    started = time.monotonic()
    while bridge._tx_frames < frames:
        if time.monotonic() - started > timeout:
            raise AssertionError(f"TX loop pushed {bridge._tx_frames}, wanted {frames}")
        await asyncio.sleep(0)
    bridge._running = False
    await asyncio.wait_for(bridge._tx_task, timeout=timeout)  # type: ignore[arg-type]


async def test_closed_gate_suppresses_nonsilent_frames_without_pushing():
    radio = _bare_radio(push_audio_tx_pcm=AsyncMock())

    async def closed() -> bool:
        return False

    bridge = AudioBridge(radio, tx_gate=closed)
    bridge._running = True
    bridge._tx_stream = types.SimpleNamespace(running=True)
    bridge._enqueue_tx(_loud_frame(1000))
    bridge._enqueue_tx(_loud_frame(2000))
    bridge._tx_task = asyncio.create_task(bridge._tx_loop())

    started = time.monotonic()
    while bridge._tx_gate_suppressed < 2:
        if time.monotonic() - started > 1.0:
            raise AssertionError("gate did not suppress both frames")
        await asyncio.sleep(0)
    bridge._running = False
    await bridge._tx_task

    assert bridge.metrics.tx_gate_suppressed == 2
    assert bridge._tx_frames == 0
    radio.push_audio_tx_pcm.assert_not_awaited()


@pytest.mark.timeout(30)
async def test_opening_gate_drops_frames_queued_while_closed():
    """MOR-4935 rework: the closed→open edge drops the queued echo and the
    first 0.30 s of captured AUDIO after the edge — counted in bytes, so no
    clock is involved — and passes the first frame past the budget."""
    sent: list[bytes] = []

    async def push_audio_tx_pcm(frame: bytes) -> None:
        sent.append(frame)

    state = {"keyed": False}

    async def gate() -> bool:
        return state["keyed"]

    radio = _bare_radio(push_audio_tx_pcm=AsyncMock(side_effect=push_audio_tx_pcm))
    bridge = AudioBridge(radio, tx_gate=gate)
    bridge._running = True
    bridge._tx_stream = types.SimpleNamespace(running=True)
    echo = _loud_frame(1000)
    later = _loud_frame(2000)
    bridge._enqueue_tx(echo)
    bridge._tx_task = asyncio.create_task(bridge._tx_loop())
    try:
        await await_until(
            lambda: bridge._tx_gate_suppressed >= 1,
            timeout=2.0,
            description="closed gate suppression",
        )
        assert bridge._tx_gate_was_closed

        # The key: the frame queued while closed is dropped, and so is
        # every frame of the first 0.30 s of captured audio after it.
        state["keyed"] = True
        bridge._enqueue_tx(echo)
        await await_until(
            lambda: bridge._tx_gate_echo_budget_bytes > 0,
            timeout=2.0,
            description="edge armed the byte budget",
        )
        assert sent == []
        for _ in range(_echo_tail_frame_count() - 1):
            bridge._enqueue_tx(echo)
        await await_until(
            lambda: bridge._tx_queue.empty() and bridge._tx_gate_echo_budget_bytes <= 0,
            timeout=2.0,
            description="tail frames taken",
        )
        assert sent == []
        assert bridge._tx_frames == 0

        # The first frame past the budget goes to the radio.
        bridge._enqueue_tx(later)
        await await_until(
            lambda: bridge._tx_frames >= 1,
            timeout=2.0,
            description="post-tail push",
        )
        assert sent == [later]
    finally:
        bridge._running = False
        bridge._tx_task.cancel()
        await bridge._tx_task


@pytest.mark.timeout(30)
async def test_guard_drops_tail_audio_processed_long_after_key(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
):
    """MOR-4935 rework hole B: the guard is a byte budget, not wall clock —
    captured audio from right after the key is dropped however late the loop
    processes it; only audio past 0.30 s passes."""
    from rigplane.audio import bridge as bridge_module

    virtual_clock.scope_to(monkeypatch, bridge_module)

    sent: list[bytes] = []

    async def push_audio_tx_pcm(frame: bytes) -> None:
        sent.append(frame)

    state = {"keyed": False}

    async def gate() -> bool:
        return state["keyed"]

    radio = _bare_radio(push_audio_tx_pcm=AsyncMock(side_effect=push_audio_tx_pcm))
    bridge = AudioBridge(radio, tx_gate=gate)
    bridge._running = True
    bridge._tx_stream = types.SimpleNamespace(running=True)
    echo = _loud_frame(1000)
    later = _loud_frame(2000)
    bridge._enqueue_tx(echo)
    bridge._tx_task = asyncio.create_task(bridge._tx_loop())
    try:
        await await_until(
            lambda: bridge._tx_gate_suppressed >= 1,
            timeout=2.0,
            description="closed gate suppression",
        )

        state["keyed"] = True
        bridge._enqueue_tx(echo)
        await await_until(
            lambda: bridge._tx_gate_echo_budget_bytes > 0,
            timeout=2.0,
            description="edge armed the byte budget",
        )

        # Ten seconds of wall clock pass before the rest of the tail is
        # even processed — a wall-clock guard would have reopened by now.
        await virtual_clock.elapse(10.0)
        for _ in range(_echo_tail_frame_count() - 1):
            bridge._enqueue_tx(echo)
        await await_until(
            lambda: bridge._tx_queue.empty() and bridge._tx_gate_echo_budget_bytes <= 0,
            timeout=2.0,
            description="late tail frames taken",
        )
        assert sent == []
        assert bridge._tx_frames == 0

        bridge._enqueue_tx(later)
        await await_until(
            lambda: bridge._tx_frames >= 1,
            timeout=2.0,
            description="post-tail push",
        )
        assert sent == [later]
    finally:
        bridge._running = False
        bridge._tx_task.cancel()
        await bridge._tx_task


@pytest.mark.timeout(30)
async def test_gate_edge_discards_playback_queued_before_key():
    """MOR-4935 rework: the closed→open edge discards playback queued before
    the key, then drops the first 0.30 s of captured audio by byte count.

    The fake playback stream's pending ring stands in for the received audio
    queued in the cable's buffers.
    """
    sent: list[bytes] = []

    async def push_audio_tx_pcm(frame: bytes) -> None:
        sent.append(frame)

    state = {"keyed": False}

    async def gate() -> bool:
        return state["keyed"]

    radio = _bare_radio(push_audio_tx_pcm=AsyncMock(side_effect=push_audio_tx_pcm))
    bridge = AudioBridge(radio, tx_gate=gate)
    bridge._running = True
    bridge._tx_stream = types.SimpleNamespace(running=True)
    playback = FakeTxStream()
    await playback.start()
    bridge._rx_stream = playback
    await playback.write(_loud_frame(2000))
    await playback.write(_loud_frame(2000))
    assert len(playback.pending_frames) == 2
    echo = _loud_frame(1000)
    bridge._enqueue_tx(echo)
    bridge._tx_task = asyncio.create_task(bridge._tx_loop())
    try:
        await await_until(
            lambda: bridge._tx_gate_suppressed >= 1,
            timeout=2.0,
            description="closed gate suppression",
        )

        # The key: the edge discards the playback queued before it, while
        # the echo captured while closed never reaches the radio.
        state["keyed"] = True
        bridge._enqueue_tx(echo)
        await await_until(
            lambda: (
                playback.discard_events == 1 and bridge._tx_gate_echo_budget_bytes > 0
            ),
            timeout=2.0,
            description="edge stamped",
        )
        assert playback.pending_frames == []
        assert sent == []
        for _ in range(_echo_tail_frame_count() - 1):
            bridge._enqueue_tx(echo)
        await await_until(
            lambda: bridge._tx_queue.empty() and bridge._tx_gate_echo_budget_bytes <= 0,
            timeout=2.0,
            description="tail frames taken",
        )
        assert sent == []
        assert bridge._tx_frames == 0

        # The first frame past the budget goes to the radio.
        later = _loud_frame(2000)
        bridge._enqueue_tx(later)
        await await_until(
            lambda: bridge._tx_frames >= 1,
            timeout=2.0,
            description="post-tail push",
        )
        assert sent == [later]
    finally:
        bridge._running = False
        bridge._tx_task.cancel()
        await bridge._tx_task


@pytest.mark.timeout(30)
async def test_gate_edge_survives_failing_discard_queued():
    """MOR-4935 rework: a failing playback discard_queued must not break the
    TX loop — the byte budget still drops the echo tail."""
    sent: list[bytes] = []

    async def push_audio_tx_pcm(frame: bytes) -> None:
        sent.append(frame)

    state = {"keyed": False}

    async def gate() -> bool:
        return state["keyed"]

    radio = _bare_radio(push_audio_tx_pcm=AsyncMock(side_effect=push_audio_tx_pcm))
    bridge = AudioBridge(radio, tx_gate=gate)
    bridge._running = True
    bridge._tx_stream = types.SimpleNamespace(running=True)
    bridge._rx_stream = types.SimpleNamespace(
        running=True,
        discard_queued=AsyncMock(side_effect=RuntimeError("boom")),
    )
    echo = _loud_frame(1000)
    bridge._enqueue_tx(echo)
    bridge._tx_task = asyncio.create_task(bridge._tx_loop())
    try:
        await await_until(
            lambda: bridge._tx_gate_suppressed >= 1,
            timeout=2.0,
            description="closed gate suppression",
        )

        state["keyed"] = True
        bridge._enqueue_tx(echo)
        await await_until(
            lambda: bridge._tx_gate_echo_budget_bytes > 0,
            timeout=2.0,
            description="edge armed despite failing discard",
        )
        assert sent == []
        for _ in range(_echo_tail_frame_count() - 1):
            bridge._enqueue_tx(echo)
        await await_until(
            lambda: bridge._tx_queue.empty() and bridge._tx_gate_echo_budget_bytes <= 0,
            timeout=2.0,
            description="tail dropped despite failing discard",
        )
        assert sent == []
        assert bridge._tx_frames == 0

        later = _loud_frame(2000)
        bridge._enqueue_tx(later)
        await await_until(
            lambda: bridge._tx_frames >= 1,
            timeout=2.0,
            description="post-tail push despite failing discard",
        )
        assert sent == [later]
    finally:
        bridge._running = False
        bridge._tx_task.cancel()
        await bridge._tx_task


async def test_key_before_first_capture_discards_playback_and_tail():
    """MOR-4935 rework hole A: received audio is written into the cable, then
    the key arrives before any captured frame was ever evaluated — the first
    captured frame still triggers the edge: playback queued before the key
    is discarded and the first 0.30 s of captured audio is dropped."""
    state = {"keyed": False}

    async def gate() -> bool:
        return state["keyed"]

    sent: list[bytes] = []

    async def push_audio_tx_pcm(frame: bytes) -> None:
        sent.append(frame)

    radio = _make_radio()
    radio.push_audio_tx_pcm = AsyncMock(side_effect=push_audio_tx_pcm)
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=True,
        backend=backend,
        tx_gate=gate,
    )
    await bridge.start()
    try:
        loud = _loud_frame(2000)
        # Real received audio written into the cable while the gate is
        # open: arms the edge with no captured frame involved.
        await _feed_rx_packet(radio, 1, loud)
        assert backend.tx_streams[0].written_frames == [loud]
        assert bridge._tx_gate_was_closed

        # The key arrives before any captured frame was evaluated.
        state["keyed"] = True
        echo = _loud_frame(1000)
        backend.rx_streams[0].inject_frame(echo)
        await await_until(
            lambda: (
                backend.tx_streams[0].discard_events == 1
                and bridge._tx_gate_echo_budget_bytes > 0
            ),
            timeout=2.0,
            description="edge on first capture after key",
        )
        assert backend.tx_streams[0].pending_frames == []
        assert sent == []
        for _ in range(_echo_tail_frame_count() - 1):
            backend.rx_streams[0].inject_frame(echo)
        await await_until(
            lambda: bridge._tx_queue.empty() and bridge._tx_gate_echo_budget_bytes <= 0,
            timeout=2.0,
            description="tail dropped",
        )
        assert sent == []
        assert bridge._tx_frames == 0

        later = _loud_frame(2000)
        backend.rx_streams[0].inject_frame(later)
        await await_until(
            lambda: bridge._tx_frames >= 1,
            timeout=2.0,
            description="post-tail push",
        )
        assert sent == [later]
    finally:
        await bridge.stop()


async def test_failing_or_unknown_gate_drops_frames():
    radio = _bare_radio(push_audio_tx_pcm=AsyncMock())

    async def raising() -> bool:
        raise RuntimeError("gate unavailable")

    async def unknown() -> bool:
        return None  # type: ignore[return-value]

    for gate in (raising, unknown):
        radio.push_audio_tx_pcm.reset_mock()
        bridge = AudioBridge(radio, tx_gate=gate)
        bridge._running = True
        bridge._tx_stream = types.SimpleNamespace(running=True)
        bridge._enqueue_tx(_loud_frame(1500))
        bridge._tx_task = asyncio.create_task(bridge._tx_loop())
        started = time.monotonic()
        while bridge._tx_gate_suppressed < 1:
            if time.monotonic() - started > 1.0:
                raise AssertionError("gate did not drop the frame")
            await asyncio.sleep(0)
        bridge._running = False
        await bridge._tx_task

        assert bridge._tx_frames == 0
        assert bridge.metrics.tx_gate_suppressed == 1
        radio.push_audio_tx_pcm.assert_not_awaited()


async def test_open_gate_passes_the_first_frame_immediately():
    radio = _bare_radio(push_audio_tx_pcm=AsyncMock())

    async def keyed() -> bool:
        return True

    bridge = AudioBridge(radio, tx_gate=keyed)
    bridge._running = True
    bridge._tx_stream = types.SimpleNamespace(running=True)
    bridge._enqueue_tx(_loud_frame(1500))
    bridge._tx_task = asyncio.create_task(bridge._tx_loop())
    await _run_tx_until(bridge, frames=1)

    assert bridge._tx_frames == 1
    assert bridge.metrics.tx_gate_suppressed == 0
    radio.push_audio_tx_pcm.assert_awaited_once()


# ---------------------------------------------------------------------------
# RX mute while keyed (MOR-4935)
# ---------------------------------------------------------------------------


async def _feed_rx_packet(radio: types.SimpleNamespace, seq: int, frame: bytes) -> None:
    """Deliver one received-audio packet and let the bridge write it."""
    radio.audio_bus._on_opus_packet(AudioPacket(ident=0x80, send_seq=seq, data=frame))
    await _drain_bridge_callbacks()


async def test_rx_loop_writes_silence_while_keyed_and_audio_after_release():
    """Keyed + TX armed: the cable gets same-length silence, not RX audio."""
    state = {"keyed": False}

    async def gate() -> bool:
        return state["keyed"]

    radio = _make_radio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=True,
        backend=backend,
        tx_gate=gate,
    )
    await bridge.start()
    try:
        loud = _loud_frame(2000)
        await _feed_rx_packet(radio, 1, loud)
        assert backend.tx_streams[0].written_frames == [loud]

        state["keyed"] = True
        await _feed_rx_packet(radio, 2, loud)
        muted = backend.tx_streams[0].written_frames[-1]
        assert len(muted) == len(loud)
        assert muted == b"\x00" * len(loud)

        from rigplane.audio.bridge import _rms_dbfs

        assert bridge.metrics.rx_level_dbfs == round(_rms_dbfs(loud), 1)

        state["keyed"] = False
        await _feed_rx_packet(radio, 3, loud)
        assert backend.tx_streams[0].written_frames[-1] == loud
    finally:
        await bridge.stop()


async def test_two_cable_ends_pair_mutes_while_keyed():
    """The documented two-ends pair is one loop and IS muted (MOR-4935).

    Configures the documented WSJT-X setup
    (``--bridge "RigPlane Virtual Cable Output" --bridge-tx-device
    "RigPlane Virtual Cable Input"``): two device ids, one loop. Without
    device-name matching the two cases cannot be told apart, so the keyed
    state mutes RX and drops the echo tail here too.
    """
    state = {"keyed": False}

    async def gate() -> bool:
        return state["keyed"]

    sent: list[bytes] = []

    async def push_audio_tx_pcm(frame: bytes) -> None:
        sent.append(frame)

    radio = _make_radio()
    radio.push_audio_tx_pcm = AsyncMock(side_effect=push_audio_tx_pcm)
    backend = FakeAudioBackend(
        [
            AudioDeviceInfo(
                id=AudioDeviceId(0),
                name="RigPlane Virtual Cable Output",
                input_channels=0,
                output_channels=2,
            ),
            AudioDeviceInfo(
                id=AudioDeviceId(1),
                name="RigPlane Virtual Cable Input",
                input_channels=2,
                output_channels=0,
            ),
        ]
    )
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable Output",
        tx_device_name="RigPlane Virtual Cable Input",
        tx_enabled=True,
        backend=backend,
        tx_gate=gate,
    )
    await bridge.start()
    try:
        # Two streams on the two ends of the loop, no duplex stream.
        assert len(backend.tx_streams) == 1
        assert len(backend.rx_streams) == 1
        assert backend.duplex_streams == []

        loud = _loud_frame(2000)
        await _feed_rx_packet(radio, 1, loud)
        assert backend.tx_streams[0].written_frames == [loud]

        # Gate closed: a captured echo is suppressed, as before.
        echo = _loud_frame(1000)
        backend.rx_streams[0].inject_frame(echo)
        await await_until(
            lambda: bridge.metrics.tx_gate_suppressed >= 1,
            timeout=2.0,
            description="closed-gate TX suppression",
        )
        assert bridge._tx_frames == 0

        # Keyed: RX is muted — the cable gets same-length silence — while
        # the level still describes what the radio sent.
        state["keyed"] = True
        await _feed_rx_packet(radio, 2, loud)
        muted = backend.tx_streams[0].written_frames[-1]
        assert len(muted) == len(loud)
        assert muted == b"\x00" * len(loud)

        from rigplane.audio.bridge import _rms_dbfs

        assert bridge.metrics.rx_level_dbfs == round(_rms_dbfs(loud), 1)

        # The opening stamps the edge and discards playback queued before
        # the key, then drops the first 0.30 s of captured audio: frames
        # captured right after the key never reach the radio.
        backend.rx_streams[0].inject_frame(echo)
        await await_until(
            lambda: (
                backend.tx_streams[0].discard_events == 1
                and bridge._tx_gate_echo_budget_bytes > 0
            ),
            timeout=2.0,
            description="two-ends edge stamped",
        )
        assert backend.tx_streams[0].pending_frames == []
        assert sent == []
        for _ in range(_echo_tail_frame_count() - 1):
            backend.rx_streams[0].inject_frame(echo)
        await await_until(
            lambda: bridge._tx_queue.empty() and bridge._tx_gate_echo_budget_bytes <= 0,
            timeout=2.0,
            description="two-ends tail dropped",
        )
        assert sent == []
        assert bridge._tx_frames == 0

        # The first frame past the budget goes to the radio.
        later = _loud_frame(2000)
        backend.rx_streams[0].inject_frame(later)
        await await_until(
            lambda: bridge._tx_frames >= 1,
            timeout=2.0,
            description="two-ends post-tail push",
        )
        assert sent == [later]
    finally:
        await bridge.stop()


async def test_explicit_tx_device_on_same_device_mutes_while_keyed():
    """An explicit TX name resolving to the playback device still mutes (MOR-4935)."""
    state = {"keyed": False}

    async def gate() -> bool:
        return state["keyed"]

    radio = _make_radio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_device_name="RigPlane Virtual Cable",
        tx_enabled=True,
        backend=backend,
        tx_gate=gate,
    )
    await bridge.start()
    try:
        loud = _loud_frame(2000)
        await _feed_rx_packet(radio, 1, loud)
        assert backend.tx_streams[0].written_frames == [loud]

        state["keyed"] = True
        await _feed_rx_packet(radio, 2, loud)
        muted = backend.tx_streams[0].written_frames[-1]
        assert len(muted) == len(loud)
        assert muted == b"\x00" * len(loud)
    finally:
        await bridge.stop()


async def test_rx_only_bridge_ignores_keyed_gate():
    """RX-only bridges behave as today even while the gate reports keyed."""

    async def gate() -> bool:
        return True

    radio = _make_radio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=False,
        backend=backend,
        tx_gate=gate,
    )
    await bridge.start()
    try:
        loud = _loud_frame(2000)
        await _feed_rx_packet(radio, 1, loud)
        assert backend.tx_streams[0].written_frames == [loud]
    finally:
        await bridge.stop()


async def test_rx_loop_without_gate_passes_audio_through():
    """A bridge with no gate behaves exactly as today."""
    radio = _make_radio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=True,
        backend=backend,
    )
    await bridge.start()
    try:
        loud = _loud_frame(2000)
        await _feed_rx_packet(radio, 1, loud)
        assert backend.tx_streams[0].written_frames == [loud]
    finally:
        await bridge.stop()


async def test_rx_flows_while_raising_gate_keeps_tx_closed():
    """A raising gate counts as not keyed for RX but stays closed for TX."""

    async def raising() -> bool:
        raise RuntimeError("gate unavailable")

    radio = _make_radio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=True,
        backend=backend,
        tx_gate=raising,
    )
    await bridge.start()
    try:
        loud = _loud_frame(2000)
        await _feed_rx_packet(radio, 1, loud)
        assert backend.tx_streams[0].written_frames == [loud]

        backend.rx_streams[0].inject_frame(loud)
        await await_until(
            lambda: bridge.metrics.tx_gate_suppressed >= 1,
            timeout=2.0,
            description="raising-gate TX suppression",
        )
        assert bridge._tx_frames == 0
        radio.push_audio_tx_pcm.assert_not_awaited()
    finally:
        await bridge.stop()


# ---------------------------------------------------------------------------
# State machine — BridgeState transitions
# ---------------------------------------------------------------------------


def test_initial_state_is_idle():
    radio = _bare_radio()
    bridge = AudioBridge(radio)
    assert bridge.bridge_state == BridgeState.IDLE


async def test_state_transitions_to_running_on_start():
    radio = _make_radio()
    backend = _bridge_backend()
    events: list[BridgeStateChange] = []
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=False,
        backend=backend,
        on_state_changed=events.append,
    )
    await bridge.start()
    assert bridge.bridge_state == BridgeState.RUNNING

    # Expect IDLE→CONNECTING→RUNNING
    assert len(events) == 2
    assert events[0].previous == BridgeState.IDLE
    assert events[0].current == BridgeState.CONNECTING
    assert events[0].reason == "start"
    assert events[1].previous == BridgeState.CONNECTING
    assert events[1].current == BridgeState.RUNNING
    assert events[1].reason == "started"

    await bridge.stop()
    # RUNNING→IDLE
    assert events[-1].current == BridgeState.IDLE
    assert events[-1].reason == "stopped"


async def test_on_state_changed_callback_fires():
    radio = _make_radio()
    backend = _bridge_backend()
    events: list[BridgeStateChange] = []
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=False,
        backend=backend,
        on_state_changed=events.append,
    )
    await bridge.start()
    await bridge.stop()

    assert len(events) >= 3  # CONNECTING, RUNNING, IDLE
    states = [e.current for e in events]
    assert BridgeState.CONNECTING in states
    assert BridgeState.RUNNING in states
    assert BridgeState.IDLE in states


# ---------------------------------------------------------------------------
# Reconnect state machine
# ---------------------------------------------------------------------------


async def test_reconnect_on_stream_write_failure():
    """When the RX TxStream write fails, bridge reconnects."""
    radio = _make_radio()
    backend = _bridge_backend()
    waiter = _StateWaiter()
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=False,
        backend=backend,
        max_retries=2,
        retry_base_delay=0.01,
        on_state_changed=waiter,
    )
    await bridge.start()
    checkpoint = len(waiter.events)  # skip initial RUNNING

    backend.tx_streams[0].fail_on_write = OSError("device removed")
    packet = AudioPacket(ident=0x80, send_seq=1, data=b"\x01\x02\x03" * 100)
    radio.audio_bus._on_opus_packet(packet)

    # Wait for reconnect to complete (event-based, no timing assumption)
    await waiter.wait_for(BridgeState.RUNNING, after=checkpoint, timeout=2.0)
    assert bridge.bridge_state == BridgeState.RUNNING
    assert any(e.reason == "reconnected" for e in waiter.events)

    await bridge.stop()


async def test_reconnect_succeeds_when_device_returns():
    """Device removed then re-added — bridge reconnects."""
    radio = _make_radio()
    backend = _bridge_backend()
    waiter = _StateWaiter()
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=False,
        backend=backend,
        max_retries=5,
        retry_base_delay=0.01,
        on_state_changed=waiter,
    )
    await bridge.start()
    checkpoint = len(waiter.events)

    backend.tx_streams[0].fail_on_write = OSError("device removed")
    backend.remove_devices()

    packet = AudioPacket(ident=0x80, send_seq=2, data=b"\xaa" * 100)
    radio.audio_bus._on_opus_packet(packet)

    # Wait for RECONNECTING state
    await waiter.wait_for(BridgeState.RECONNECTING, after=checkpoint, timeout=2.0)

    # Bring device back — reconnect loop will find it on next retry
    backend.add_device(_RP_DEVICE)

    # Wait for successful reconnect
    await waiter.wait_for(BridgeState.RUNNING, after=checkpoint, timeout=2.0)
    assert bridge.bridge_state == BridgeState.RUNNING
    assert any(e.reason == "reconnected" for e in waiter.events)

    await bridge.stop()


async def test_failed_state_after_max_retries():
    """Bridge enters FAILED when device never comes back."""
    radio = _make_radio()
    backend = _bridge_backend()
    waiter = _StateWaiter()
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=False,
        backend=backend,
        max_retries=2,
        retry_base_delay=0.01,
        on_state_changed=waiter,
    )
    await bridge.start()

    backend.tx_streams[0].fail_on_write = OSError("gone")
    backend.remove_devices()

    packet = AudioPacket(ident=0x80, send_seq=3, data=b"\xbb" * 100)
    radio.audio_bus._on_opus_packet(packet)

    # Wait for FAILED state (event-based — no timing assumption)
    await waiter.wait_for(BridgeState.FAILED, timeout=2.0)
    assert bridge.bridge_state == BridgeState.FAILED
    assert any(e.reason == "max_retries" for e in waiter.events)


@pytest.mark.parametrize("radio_type", [LanLikeRadio, ExclusiveUsbRadio])
async def test_exhausted_reconnect_holds_no_radio_audio(
    radio_type: type[LanLikeRadio] | type[ExclusiveUsbRadio],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-7119: every attempt takes the transmit lease first and then finds
    the radio's receive sound missing. The bridge that gave up must not keep
    that lease: the next press from the page would leave the device open."""
    radio = radio_type()
    backend = _bridge_backend()
    waiter = _StateWaiter()
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        backend=backend,
        max_retries=2,
        retry_base_delay=0.01,
        on_state_changed=waiter,
    )
    await bridge.start()
    session = bridge._session
    assert session is not None and session.tx_demand == 1

    async def _no_receive(callback: object, *, jitter_depth: int | None = None) -> None:
        raise ConnectionError("radio is away")

    monkeypatch.setattr(radio, "start_rx", _no_receive)
    backend.tx_streams[0].fail_on_write = OSError("gone")
    radio.audio_bus._on_opus_packet(
        AudioPacket(ident=0x80, send_seq=3, data=b"\xbb" * 100)
    )
    await waiter.wait_for(BridgeState.FAILED, timeout=2.0)

    assert (session.rx_demand, session.tx_demand) == (0, 0)
    lease = await session.acquire_tx("web")
    await lease.push(b"\x01\x00" * 160)
    await bridge.stop()  # not the owner of the page's transmission
    assert session.state is AudioSessionState.TX_ONLY
    await lease.release()
    assert session.state is AudioSessionState.IDLE


async def test_failed_receive_release_still_returns_the_transmit_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-7119: the radio refuses to settle receive while the bridge cleans up
    a failed attempt; the transmit lease goes back all the same."""
    radio = LanLikeRadio()
    bridge = AudioBridge(
        radio, device_name="RigPlane Virtual Cable", backend=_bridge_backend()
    )
    await bridge.start()
    session, rx_sub = bridge._session, bridge._rx_sub
    assert session is not None and rx_sub is not None and session.tx_demand == 1
    release = rx_sub.release

    async def _release_then_fail() -> None:
        await release()
        raise ConnectionError("radio is away")

    monkeypatch.setattr(rx_sub, "release", _release_then_fail)
    with pytest.raises(ConnectionError):
        await bridge._teardown_streams()
    assert (session.rx_demand, session.tx_demand) == (0, 0)
    assert session.state is AudioSessionState.IDLE
    await bridge.stop()


async def test_stop_during_the_cleanup_of_a_failed_attempt_ends_the_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-7119: a cleanup that swallows the cancellation of stop() must not
    bring an endlessly retrying bridge back to life."""
    bridge = AudioBridge(
        LanLikeRadio(),
        device_name="RigPlane Virtual Cable",
        backend=_bridge_backend(),
        max_retries=0,
        retry_base_delay=0.0,
    )
    calls = 0

    async def _setup() -> None:
        raise ConnectionError("radio is away")

    async def _teardown() -> None:
        nonlocal calls
        calls += 1
        if calls == 2:  # the cleanup after the first failed attempt
            bridge._set_state(BridgeState.IDLE, "stopped")

    monkeypatch.setattr(bridge, "_setup_streams", _setup)
    monkeypatch.setattr(bridge, "_teardown_streams", _teardown)
    bridge._set_state(BridgeState.RECONNECTING, "device_lost")
    await bridge._reconnect_loop()
    assert calls == 2
    assert bridge.bridge_state is BridgeState.IDLE


async def test_stop_cancels_reconnect_task():
    """Calling stop() during reconnect cancels the reconnect loop."""
    radio = _make_radio()
    backend = _bridge_backend()
    waiter = _StateWaiter()
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=False,
        backend=backend,
        max_retries=10,
        retry_base_delay=1.0,  # long delay so reconnect is in progress
        on_state_changed=waiter,
    )
    await bridge.start()

    backend.tx_streams[0].fail_on_write = OSError("gone")
    backend.remove_devices()

    packet = AudioPacket(ident=0x80, send_seq=4, data=b"\xcc" * 100)
    radio.audio_bus._on_opus_packet(packet)

    # Wait for RECONNECTING (event-based)
    await waiter.wait_for(BridgeState.RECONNECTING, timeout=2.0)

    # Stop should cancel the long backoff reconnect
    await bridge.stop()
    assert bridge.bridge_state == BridgeState.IDLE


async def test_stats_includes_bridge_state():
    radio = _make_radio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio, device_name="RigPlane Virtual Cable", tx_enabled=False, backend=backend
    )
    assert bridge.stats["bridge_state"] == "idle"
    await bridge.start()
    assert bridge.stats["bridge_state"] == "running"
    await bridge.stop()
    assert bridge.stats["bridge_state"] == "idle"


# ---------------------------------------------------------------------------
# Latency stats
# ---------------------------------------------------------------------------


def test_stats_has_new_fields():
    radio = _bare_radio()
    bridge = AudioBridge(radio)
    s = bridge.stats
    assert "uptime_seconds" in s
    assert "rx_interval_ms" in s
    assert "tx_interval_ms" in s
    assert "buffer_size" in s
    assert "bridge_state" in s
    assert "reconnect_attempt" in s


def test_rx_latency_calculation():
    import time

    radio = _bare_radio()
    bridge = AudioBridge(radio)
    bridge._last_rx_time = time.monotonic() - 0.020
    bridge._rx_latency_samples.append(0.020)
    bridge._rx_latency_samples.append(0.020)

    s = bridge.stats
    assert s["rx_interval_ms"] == pytest.approx(20.0, abs=0.1)
    assert s["buffer_size"] == 2


def test_tx_latency_calculation():
    radio = _bare_radio()
    bridge = AudioBridge(radio)
    bridge._tx_latency_samples.append(0.040)
    bridge._tx_latency_samples.append(0.040)

    s = bridge.stats
    assert s["tx_interval_ms"] == pytest.approx(40.0, abs=0.1)


def test_latency_buffer_capped_at_100():
    import time

    radio = _bare_radio()
    bridge = AudioBridge(radio)
    bridge._last_rx_time = time.monotonic() - 0.020

    bridge._rx_latency_samples = [0.020] * 100
    bridge._rx_latency_samples.append(0.030)
    if len(bridge._rx_latency_samples) > 100:
        bridge._rx_latency_samples.pop(0)

    assert len(bridge._rx_latency_samples) == 100
    assert bridge.stats["buffer_size"] == 100


# ---------------------------------------------------------------------------
# derive_bridge_label
# ---------------------------------------------------------------------------


def test_derive_label_explicit():
    radio = _bare_radio(model="IC-7610")
    assert derive_bridge_label(radio, "my-label") == "my-label"


def test_derive_label_from_model():
    radio = _bare_radio(model="IC-7610")
    assert derive_bridge_label(radio, None) == "rigplane (IC-7610)"


def test_derive_label_no_model():
    radio = _bare_radio()  # no model attr — same semantics as MagicMock(spec=[])
    assert derive_bridge_label(radio, None) == "rigplane"


def test_derive_label_empty_model():
    radio = _bare_radio(model="")
    assert derive_bridge_label(radio, None) == "rigplane"


# ---------------------------------------------------------------------------
# Label parameter
# ---------------------------------------------------------------------------


def test_bridge_label_default():
    radio = _bare_radio()
    bridge = AudioBridge(radio)
    assert bridge.label == "rigplane"


def test_bridge_label_custom():
    radio = _bare_radio()
    bridge = AudioBridge(radio, label="rigplane (IC-7610)")
    assert bridge.label == "rigplane (IC-7610)"


def test_bridge_label_in_stats():
    radio = _bare_radio()
    bridge = AudioBridge(radio, label="rigplane (IC-905)")
    assert bridge.stats["label"] == "rigplane (IC-905)"


async def test_bridge_label_in_log_messages(caplog):
    import logging

    radio = _bare_radio()
    bridge = AudioBridge(radio, label="rigplane (IC-905)")

    with caplog.at_level(logging.WARNING):
        bridge._running = True
        await bridge.start()

    assert "rigplane (IC-905): already running" in caplog.text


# ---------------------------------------------------------------------------
# BridgeMetrics
# ---------------------------------------------------------------------------


def test_metrics_returns_bridge_metrics_instance():
    radio = _bare_radio()
    bridge = AudioBridge(radio)
    m = bridge.metrics
    assert isinstance(m, BridgeMetrics)
    assert m.running is False
    assert m.bridge_state == "idle"
    assert m.rx_frames == 0
    assert m.rx_jitter_ms == 0.0
    assert m.rx_level_dbfs == -96.0
    assert m.tx_level_dbfs == -96.0
    assert m.rx_underruns == 0
    assert m.tx_overruns == 0


def test_metrics_to_dict_backward_compat():
    """stats returns a dict with all BridgeMetrics fields."""
    radio = _bare_radio()
    bridge = AudioBridge(radio)
    s = bridge.stats
    assert isinstance(s, dict)
    assert "rx_jitter_ms" in s
    assert "rx_level_dbfs" in s
    assert "tx_overruns" in s
    assert "capture_input_overflows" in s
    assert "capture_input_underflows" in s
    assert "capture_callback_status_flags" in s
    assert "tx_silence_suppressed" in s
    assert "bridge_state" in s


def test_metrics_jitter_computed():
    """Jitter is the std dev of inter-frame intervals."""
    radio = _bare_radio()
    bridge = AudioBridge(radio)
    # Vary intervals: 20ms, 22ms, 18ms, 20ms
    bridge._rx_latency_samples = [0.020, 0.022, 0.018, 0.020]
    m = bridge.metrics
    assert m.rx_jitter_ms > 0
    assert m.rx_jitter_ms < 5  # should be small


async def test_on_metrics_callback():
    """on_metrics callback receives BridgeMetrics snapshots."""
    radio = _make_radio()
    backend = _bridge_backend()
    metrics_list: list[BridgeMetrics] = []
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=False,
        backend=backend,
        on_metrics=metrics_list.append,
    )
    await bridge.start()

    # Deliver 50 frames to trigger a metrics emission (every 50 frames)
    for i in range(51):
        packet = AudioPacket(ident=0x80, send_seq=i, data=b"\xaa" * 100)
        radio.audio_bus._on_opus_packet(packet)

    await asyncio.sleep(0.1)
    await bridge.stop()

    assert len(metrics_list) >= 1
    assert isinstance(metrics_list[0], BridgeMetrics)
    assert metrics_list[0].rx_frames > 0


async def test_bridge_metrics_surface_capture_overflow_separately_from_queue_drops():
    radio = _make_radio()
    backend = _bridge_backend()
    bridge = AudioBridge(radio, device_name="RigPlane Virtual Cable", backend=backend)
    await bridge.start()
    try:
        capture = backend.rx_streams[0]
        frame = (1000).to_bytes(2, "little", signed=True) * SAMPLES_PER_FRAME
        capture.inject_frame(frame, input_overflow=True)

        await _drain_bridge_callbacks()

        assert bridge.metrics.capture_input_overflows == 1
        assert bridge.metrics.capture_input_underflows == 0
        assert bridge.metrics.capture_callback_status_flags == {"input_overflow": 1}
        assert bridge.metrics.tx_overruns == 0
        radio.push_audio_tx_pcm.assert_awaited_once_with(frame)
    finally:
        await bridge.stop()


async def test_bridge_applies_output_gain_to_radio_audio_playback():
    radio = _make_radio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=False,
        output_gain_db=-6.020599913279624,
        backend=backend,
    )
    await bridge.start()
    try:
        frame = (2_000).to_bytes(2, "little", signed=True) * SAMPLES_PER_FRAME
        radio.audio_bus._on_opus_packet(AudioPacket(ident=0x80, send_seq=1, data=frame))

        await _drain_bridge_callbacks()

        expected = (1_000).to_bytes(2, "little", signed=True) * SAMPLES_PER_FRAME
        assert backend.tx_streams[0].written_frames == [expected]
    finally:
        await bridge.stop()


async def test_bridge_output_gain_does_not_mutate_shared_radio_audio():
    radio = _make_radio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        tx_enabled=False,
        output_gain_db=-10.0,
        backend=backend,
    )
    await bridge.start()
    try:
        frame = (2_000).to_bytes(2, "little", signed=True) * SAMPLES_PER_FRAME
        packet = AudioPacket(ident=0x80, send_seq=1, data=frame)
        radio.audio_bus._on_opus_packet(packet)

        await _drain_bridge_callbacks()

        assert packet.data is frame
        assert backend.tx_streams[0].written_frames[0] != frame
    finally:
        await bridge.stop()


async def test_bridge_applies_input_gain_to_captured_audio():
    radio = _make_radio()
    backend = _bridge_backend()
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        input_gain_db=6.020599913279624,
        backend=backend,
    )
    await bridge.start()
    try:
        frame = (1_000).to_bytes(2, "little", signed=True) * SAMPLES_PER_FRAME
        backend.rx_streams[0].inject_frame(frame)

        await _drain_bridge_callbacks()

        expected = (2_000).to_bytes(2, "little", signed=True) * SAMPLES_PER_FRAME
        radio.push_audio_tx_pcm.assert_awaited_once_with(expected)
    finally:
        await bridge.stop()


async def test_bridge_metrics_track_silence_suppression_separately_from_capture_health():
    radio = _make_radio()
    backend = _bridge_backend()
    bridge = AudioBridge(radio, device_name="RigPlane Virtual Cable", backend=backend)
    await bridge.start()
    try:
        capture = backend.rx_streams[0]
        silence = b"\x00\x00" * SAMPLES_PER_FRAME
        capture.inject_frame(silence)

        await _drain_bridge_callbacks()

        assert bridge.metrics.tx_silence_suppressed == 1
        assert bridge.metrics.capture_input_overflows == 0
        assert bridge.metrics.capture_input_underflows == 0
        assert bridge.metrics.tx_overruns == 0
        radio.push_audio_tx_pcm.assert_not_awaited()
    finally:
        await bridge.stop()


# ---------------------------------------------------------------------------
# FakeAudioBackend strict device exclusivity + RX heartbeat (MOR-566)
# ---------------------------------------------------------------------------

_CODEC_DEVICE = AudioDeviceInfo(
    id=AudioDeviceId(7),
    name="USB Audio CODEC",
    input_channels=2,
    output_channels=2,
)


def _strict_backend() -> FakeAudioBackend:
    return FakeAudioBackend([_CODEC_DEVICE], strict_device_exclusive=True)


async def test_strict_open_on_device_with_running_stream_raises_minus_50():
    """MOR-566: a second open on a busy device fails like CoreAudio AUHAL -50."""
    backend = _strict_backend()
    rx = backend.open_rx(_CODEC_DEVICE.id)
    await rx.start(lambda _frame: None)
    with pytest.raises(OSError) as tx_err:
        backend.open_tx(_CODEC_DEVICE.id)
    assert tx_err.value.errno == -50
    assert "-50" in str(tx_err.value)
    with pytest.raises(OSError) as duplex_err:
        backend.open_duplex(_CODEC_DEVICE.id)
    assert duplex_err.value.errno == -50


async def test_strict_start_of_second_preopened_stream_raises_minus_50():
    """Streams opened up-front still collide at start() — where -50 fires live."""
    backend = _strict_backend()
    rx = backend.open_rx(_CODEC_DEVICE.id)
    tx = backend.open_tx(_CODEC_DEVICE.id)
    await rx.start(lambda _frame: None)
    with pytest.raises(OSError) as err:
        await tx.start()
    assert err.value.errno == -50
    assert not tx.running
    assert rx.running


async def test_strict_stop_frees_device_for_next_stream():
    """Closing the holding stream frees the device for a new open+start."""
    backend = _strict_backend()
    rx = backend.open_rx(_CODEC_DEVICE.id)
    await rx.start(lambda _frame: None)
    await rx.stop()
    tx = backend.open_tx(_CODEC_DEVICE.id)
    await tx.start()
    assert tx.running
    await tx.stop()


async def test_strict_streams_on_different_devices_coexist():
    """Exclusivity is per-device: distinct device ids never collide."""
    backend = FakeAudioBackend(
        [_CODEC_DEVICE, _RP_DEVICE], strict_device_exclusive=True
    )
    rx = backend.open_rx(_CODEC_DEVICE.id)
    tx = backend.open_tx(_RP_DEVICE.id)
    await rx.start(lambda _frame: None)
    await tx.start()
    assert rx.running and tx.running


async def test_default_mode_allows_concurrent_same_device_streams():
    """Default (strict OFF) keeps the historical permissive fake behavior."""
    backend = FakeAudioBackend([_CODEC_DEVICE])
    rx = backend.open_rx(_CODEC_DEVICE.id)
    tx = backend.open_tx(_CODEC_DEVICE.id)
    await rx.start(lambda _frame: None)
    await tx.start()
    assert rx.running and tx.running


async def test_fake_rx_stream_inject_heartbeat_advances_liveness():
    """MOR-566: opt-in heartbeat injection — counter + synthetic frame."""
    backend = _bridge_backend()
    stream = backend.open_rx(AudioDeviceId(1))
    assert stream.heartbeat_count == 0  # unused -> no behavior change
    frames: list[bytes] = []
    await stream.start(frames.append)
    stream.inject_heartbeat()
    stream.inject_heartbeat(b"\x01\x02")
    assert stream.heartbeat_count == 2
    assert frames == [b"\x00\x00", b"\x01\x02"]
    # Without a registered callback the counter still advances (liveness only).
    bare = FakeRxStream()
    bare.inject_heartbeat()
    assert bare.heartbeat_count == 1


# ---------------------------------------------------------------------------
# Shared order-sensitive stubs reproduce both ordering constraints (MOR-566)
# ---------------------------------------------------------------------------


async def test_lan_like_radio_rejects_rx_start_from_transmitting():
    """Declared LAN graph edge: transmitting --start_rx--> raises (MOR-556)."""
    from rigplane.audio.usb_driver import AudioAlreadyStartedError

    radio = LanLikeRadio()
    await radio.start_tx()
    with pytest.raises(AudioAlreadyStartedError, match="Cannot start RX"):
        await radio.start_rx(lambda _packet: None)
    assert radio.state == "transmitting"


async def test_exclusive_usb_radio_tx_start_kills_running_rx():
    """Declared exclusive graph edge: TX on running RX -> silent kill (MOR-559)."""
    radio = ExclusiveUsbRadio()
    await radio.start_rx(lambda _packet: None)
    assert radio.rx_running
    await radio.start_tx()
    # The -50 kill is silent: no exception, the capture just dies.
    assert not radio.rx_running
    assert radio.tx_running


async def test_exclusive_usb_radio_rx_after_tx_is_clean():
    """Declared exclusive graph edge: RX onto a running TX leg is clean."""
    radio = ExclusiveUsbRadio()
    await radio.start_tx()
    await radio.start_rx(lambda _packet: None)
    assert radio.rx_running and radio.tx_running
