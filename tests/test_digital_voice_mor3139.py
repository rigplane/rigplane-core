"""FreeDV receive seam in Core (MOR-3139, step 2).

A fake demodulator built from the :class:`VoiceDemodulator` Protocol pins the
contract Core owns: flagged listeners hear decoded speech on the selected
receiver while everyone else keeps today's bytes, FreeDV off changes nothing,
provider failures degrade to radio sound, and leaving USB switches it off.

Fix regression pins (lead review of the first pass):

- the demodulator is fed whenever FreeDV is on and the relay runs, even with
  no flagged listener yet (``Hear radio`` clears ``rx_digital_voice``);
- a stopped relay resets the demodulator and publishes the off-signal status
  instead of keeping the last values;
- ``set_digital_voice`` creates the demodulator before queueing the USB mode
  change, so a raising factory leaves the radio untouched.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from rigplane.audio import AudioPacket
from rigplane.audio.bus import AudioBus
from rigplane.audio.media_clock import MediaSpan
from rigplane.audio.session import AudioSession
from rigplane.capabilities import (
    CAP_AUDIO,
    CAP_DIGITAL_VOICE,
    CAP_LAN_DUAL_RX_AUDIO_ROUTING,
)
from rigplane.core.radio_protocol import AudioCapable
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.types import AudioCodec
from rigplane.runtime._poller_types import SetMode
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web.handlers.audio import AudioBroadcaster
from rigplane.web.protocol import AUDIO_HEADER_SIZE, MSG_TYPE_AUDIO_RX
from rigplane.core import state_store as state_store_module
from rigplane.web import server as web_server_module
from rigplane.web.server import WebServer, WebConfig
from rigplane.web.web_startup import stop_web_server

_SOURCE = SourceMetadata(source="poll_response", provider="test")


class _FakeDemodulator:
    """Protocol-shaped stand-in for Pro's FreeDV demodulator (MOR-3139).

    ``process`` returns full-scale constant speech and latches sync;
    ``reset`` clears it, mirroring the decoder losing the signal.
    """

    def __init__(self, *, fail: Exception | None = None) -> None:
        self.process_calls = 0
        self.reset_calls = 0
        self.close_calls = 0
        self.last_sample_rate: int | None = None
        self._synced = False
        self._fail = fail

    def process(self, samples: np.ndarray, sample_rate: int) -> np.ndarray:
        self.process_calls += 1
        self.last_sample_rate = sample_rate
        if self._fail is not None:
            raise self._fail
        self._synced = True
        return np.ones_like(samples)

    def status(self) -> dict[str, Any]:
        if not self._synced:
            return {"sync": False, "snr_db": None, "tune_hint": 0, "overloaded": False}
        return {"sync": True, "snr_db": 12, "tune_hint": 0, "overloaded": False}

    def reset(self) -> None:
        self.reset_calls += 1
        self._synced = False

    def close(self) -> None:
        self.close_calls += 1


class _RxSupplier:
    """Minimal LAN-style RX start/stop for the radio-owned AudioSession."""

    async def start_audio_rx_opus(self, callback: Any, **kwargs: Any) -> None:
        await self.start_rx(callback, jitter_depth=kwargs.get("jitter_depth"))

    async def stop_audio_rx_opus(self) -> None:
        await self.stop_rx()

    start_audio_rx_pcm = start_audio_rx_opus
    stop_audio_rx_pcm = stop_audio_rx_opus

    async def start_audio_tx_opus(self, **kwargs: Any) -> None:
        await self.start_tx()

    async def push_audio_tx_opus(self, data: bytes) -> None:
        await self.push_tx(data)

    async def stop_audio_tx_opus(self) -> None:
        await self.stop_tx()

    start_audio_tx_pcm = start_audio_tx_opus
    push_audio_tx_pcm = push_audio_tx_opus
    stop_audio_tx_opus = stop_audio_tx_opus

    async def get_audio_stats(self) -> dict[str, str]:
        return {"state": self.state}


class _DigitalVoiceRadio(AudioCapable, _RxSupplier):
    """Session-routed LAN double with PCM RX audio (MOR-3139 tests)."""

    capabilities = {"audio"}
    # ``AudioCapable`` declares these three as properties; plain class
    # attributes replace them, so the instance can hold its own values.
    audio_codec: Any = AudioCodec.PCM_1CH_16BIT
    audio_sample_rate: Any = 48000
    audio_bus: Any = None

    def __init__(self, *, codec: AudioCodec = AudioCodec.PCM_1CH_16BIT) -> None:
        self.state = "idle"
        self.calls: list[str] = []
        self.rx_callback: Any | None = None
        self.audio_codec = codec
        self.audio_bus = AudioBus(self)
        self._audio_session: AudioSession | None = None

    @property
    def audio_session(self) -> AudioSession:
        if self._audio_session is None:
            self._audio_session = AudioSession(
                self, watchdog_interval=30.0, rx_liveness_timeout=60.0
            )
        return self._audio_session

    async def start_rx(self, callback: Any, **kwargs: Any) -> None:
        if self.state != "idle":
            raise RuntimeError(f"Cannot start RX in state {self.state}")
        self.rx_callback = callback
        self.state = "receiving"

    async def stop_rx(self) -> None:
        if self.state == "receiving":
            self.state = "idle"
        self.rx_callback = None

    async def start_tx(self) -> None:
        self.state = "transmitting"

    async def push_tx(self, data: bytes) -> None:  # noqa: ARG002
        pass

    async def stop_tx(self) -> None:
        self.state = "receiving" if self.rx_callback is not None else "idle"


def _make_ws() -> Any:
    return SimpleNamespace(send_text=AsyncMock(), is_alive=lambda: True)


def _pcm_packet(*, channels: int = 1) -> AudioPacket:
    if channels == 1:
        return AudioPacket(ident=0x0080, send_seq=1, data=b"\x01\x00" * 160)
    frame = b"\x00\x00\x34\x12"  # ch0 silence, ch1 0x1234
    return AudioPacket(ident=0x0080, send_seq=1, data=frame * 160)


def _broadcaster(
    radio: _DigitalVoiceRadio,
    factory: Any,
    notes: list[str] | None = None,
) -> AudioBroadcaster:
    return AudioBroadcaster(
        radio,
        voice_demodulator_factory=factory,
        on_digital_voice_change=(
            (lambda: notes.append("change")) if notes is not None else None
        ),
    )


async def _first_payload(queue: Any) -> bytes:
    await await_until(
        lambda: not queue.empty(), timeout=1.0, description="RX frame delivered"
    )
    frame = queue.get_nowait()
    assert frame[0] == MSG_TYPE_AUDIO_RX
    return bytes(frame[AUDIO_HEADER_SIZE:])


# ── Relay: who hears what ────────────────────────────────────────────────────


@pytest.mark.timeout(30)
async def test_flagged_client_gets_speech_on_selected_channel() -> None:
    """The flagged listener hears decoded speech; the rest is untouched."""
    radio = _DigitalVoiceRadio()
    demodulator = _FakeDemodulator()
    broadcaster = _broadcaster(radio, lambda: demodulator)
    broadcaster.set_digital_voice(True, 0)
    flagged = await broadcaster.subscribe(ws=_make_ws(), rx_digital_voice=True)
    try:
        assert radio.rx_callback is not None
        radio.rx_callback(_pcm_packet())
        assert await _first_payload(flagged) == b"\xff\x7f" * 160
    finally:
        await broadcaster.unsubscribe(flagged)


@pytest.mark.timeout(30)
async def test_unflagged_client_gets_unchanged_bytes() -> None:
    """Cables, taps and plain listeners keep today's bytes while on."""
    radio = _DigitalVoiceRadio()
    demodulator = _FakeDemodulator()
    broadcaster = _broadcaster(radio, lambda: demodulator)
    broadcaster.set_digital_voice(True, 0)
    plain = await broadcaster.subscribe(ws=_make_ws())
    try:
        assert radio.rx_callback is not None
        packet = _pcm_packet()
        radio.rx_callback(packet)
        assert await _first_payload(plain) == packet.data
    finally:
        await broadcaster.unsubscribe(plain)


@pytest.mark.timeout(30)
async def test_freedv_off_is_byte_for_byte_unchanged() -> None:
    """Off means today's path: identical bytes, factory never called."""
    radio = _DigitalVoiceRadio()
    factory = MagicMock(name="voice_demodulator_factory")
    broadcaster = _broadcaster(radio, factory)
    flagged = await broadcaster.subscribe(ws=_make_ws(), rx_digital_voice=True)
    try:
        assert radio.rx_callback is not None
        packet = _pcm_packet()
        radio.rx_callback(packet)
        assert await _first_payload(flagged) == packet.data
        assert factory.call_count == 0
    finally:
        await broadcaster.unsubscribe(flagged)


@pytest.mark.timeout(30)
async def test_monitor_squelch_does_not_mute_speech() -> None:
    """A closed SSB squelch zeroes radio sound but not decoded speech."""
    radio = _DigitalVoiceRadio()
    demodulator = _FakeDemodulator()
    broadcaster = _broadcaster(radio, lambda: demodulator)
    broadcaster.set_digital_voice(True, 0)
    # The squelch gate needs a profiled store; force it closed to pin the
    # ordering (speech is decoded before the squelch, never through it).
    broadcaster._monitor_squelch_closed = lambda: True  # noqa: SLF001
    flagged = await broadcaster.subscribe(ws=_make_ws(), rx_digital_voice=True)
    plain = await broadcaster.subscribe(ws=_make_ws())
    try:
        assert radio.rx_callback is not None
        packet = _pcm_packet()
        radio.rx_callback(packet)
        assert await _first_payload(flagged) == b"\xff\x7f" * 160
        assert await _first_payload(plain) == bytes(len(packet.data))
    finally:
        await broadcaster.unsubscribe(flagged)
        await broadcaster.unsubscribe(plain)


@pytest.mark.timeout(30)
async def test_stereo_other_channel_untouched() -> None:
    """Only the enabled receiver's channel is replaced; the other stays."""
    radio = _DigitalVoiceRadio(codec=AudioCodec.PCM_2CH_16BIT)
    demodulator = _FakeDemodulator()
    broadcaster = _broadcaster(radio, lambda: demodulator)
    broadcaster.set_digital_voice(True, 0)
    flagged = await broadcaster.subscribe(ws=_make_ws(), rx_digital_voice=True)
    plain = await broadcaster.subscribe(ws=_make_ws())
    try:
        assert radio.rx_callback is not None
        packet = _pcm_packet(channels=2)
        radio.rx_callback(packet)
        assert await _first_payload(flagged) == b"\xff\x7f\x34\x12" * 160
        assert await _first_payload(plain) == packet.data
        assert demodulator.last_sample_rate == 48000
    finally:
        await broadcaster.unsubscribe(flagged)
        await broadcaster.unsubscribe(plain)


@pytest.mark.timeout(30)
async def test_provider_exception_switches_freedv_off_and_relay_goes_on() -> None:
    """A broken provider degrades to radio sound; the relay never stops."""
    radio = _DigitalVoiceRadio()
    demodulator = _FakeDemodulator(fail=RuntimeError("no librade"))
    notes: list[str] = []
    broadcaster = _broadcaster(radio, lambda: demodulator, notes)
    broadcaster.set_digital_voice(True, 0)
    flagged = await broadcaster.subscribe(ws=_make_ws(), rx_digital_voice=True)
    try:
        assert radio.rx_callback is not None
        packet = _pcm_packet()
        radio.rx_callback(packet)
        assert await _first_payload(flagged) == packet.data
        assert broadcaster.digital_voice_enabled is False
        assert demodulator.close_calls == 1
        # The next packet still flows: the relay outlives the provider.
        radio.rx_callback(packet)
        assert await _first_payload(flagged) == packet.data
    finally:
        await broadcaster.unsubscribe(flagged)


# ── Fix pins ─────────────────────────────────────────────────────────────────


@pytest.mark.timeout(30)
async def test_demodulator_fed_with_no_flagged_listener() -> None:
    """Fix 1: the panel's state stays live while ``Hear radio`` is on.

    ``Hear radio`` clears ``rx_digital_voice`` while FreeDV stays on; the
    demodulator must still be fed so the published status tracks the
    signal, and the plain listener keeps today's bytes.
    """
    radio = _DigitalVoiceRadio()
    demodulator = _FakeDemodulator()
    broadcaster = _broadcaster(radio, lambda: demodulator)
    broadcaster.set_digital_voice(True, 0)
    plain = await broadcaster.subscribe(ws=_make_ws())
    try:
        assert radio.rx_callback is not None
        packet = _pcm_packet()
        radio.rx_callback(packet)
        assert await _first_payload(plain) == packet.data
        assert demodulator.process_calls >= 1
        assert broadcaster.digital_voice_status()["sync"] is True
    finally:
        await broadcaster.unsubscribe(plain)


@pytest.mark.timeout(30)
async def test_relay_stop_clears_published_status() -> None:
    """Fix 2: last client gone resets the decoder, no stale sync."""
    radio = _DigitalVoiceRadio()
    demodulator = _FakeDemodulator()
    notes: list[str] = []
    broadcaster = _broadcaster(radio, lambda: demodulator, notes)
    broadcaster.set_digital_voice(True, 0)
    flagged = await broadcaster.subscribe(ws=_make_ws(), rx_digital_voice=True)
    assert radio.rx_callback is not None
    radio.rx_callback(_pcm_packet())
    assert await _first_payload(flagged) == b"\xff\x7f" * 160
    await await_until(
        lambda: notes != [], timeout=1.0, description="status poll published"
    )
    notes.clear()
    await broadcaster.unsubscribe(flagged)
    assert demodulator.reset_calls == 1
    assert broadcaster.digital_voice_status() == {
        "sync": False,
        "snr_db": None,
        "tune_hint": 0,
        "overloaded": False,
    }
    assert notes == ["change"]


# ── Server: command, reconcile, published state ──────────────────────────────


class _ServerRadio(AudioCapable):
    """WebServer double: a real ``AudioCapable`` with Mock-tolerant reads.

    ``runtime_capabilities`` keeps the ``audio`` tag only for an
    ``AudioCapable`` instance, which a bare ``MagicMock`` is not; every
    other attribute falls back to a cached ``MagicMock`` so
    ``WebServer`` construction behaves exactly as with the plain mocks
    the existing server tests use.
    """

    audio_codec: Any = AudioCodec.PCM_1CH_16BIT
    audio_sample_rate: Any = 48000
    audio_bus: Any = None

    def __init__(self, *, codec: AudioCodec = AudioCodec.PCM_1CH_16BIT) -> None:
        self.capabilities = {CAP_AUDIO}
        self.audio_bus = MagicMock(name="server_radio.audio_bus")
        self.audio_codec = codec
        self.audio_sample_rate = 48000

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        mock = MagicMock(name=f"server_radio.{name}")
        object.__setattr__(self, name, mock)
        return mock


def _server(
    factory: Any,
    *,
    codec: AudioCodec = AudioCodec.PCM_1CH_16BIT,
) -> tuple[WebServer, _ServerRadio, MagicMock]:
    radio = _ServerRadio(codec=codec)
    config = WebConfig(
        host="127.0.0.1",
        port=0,
        keepalive_interval=9999.0,
        voice_demodulator_factory=factory,
    )
    srv = WebServer(radio, config)
    return srv, radio, MagicMock()


@pytest.fixture
def server_clock(monkeypatch: pytest.MonkeyPatch) -> VirtualClock:
    """The clock the server and its state store read in the mode tests."""
    clock = VirtualClock()
    clock.scope_to(monkeypatch, web_server_module)
    # The state store reads ``time`` only; ``scope_to`` wants ``asyncio`` too.
    monkeypatch.setattr(state_store_module, "time", SimpleNamespace(monotonic=clock))
    return clock


def _observe_mode(
    srv: WebServer, clock: VirtualClock, value: str, receiver_id: str = "0"
) -> None:
    srv.command_state_store.apply_current(
        Observation(
            path=FieldPath.active(receiver_id, "freq_mode", "mode"),
            value=value,
            source=_SOURCE,
            timestamp_monotonic=clock(),
            max_age=60.0,
        )
    )


def test_enable_queues_usb_mode_and_confirms_on_observation(
    server_clock: VirtualClock,
) -> None:
    demodulator = _FakeDemodulator()
    srv, _, queue = _server(lambda: demodulator)
    _observe_mode(srv, server_clock, "LSB")
    assert srv.set_digital_voice(enabled=True, receiver=0, queue=queue) == {
        "enabled": True,
        "receiver": 0,
    }
    queue.put.assert_called_once_with(SetMode("USB", receiver=0))
    assert srv._digital_voice_confirmed is False  # noqa: SLF001
    # Only a USB readback newer than the queued change confirms: the clock
    # must move past the request first.
    server_clock.advance(1.0)
    _observe_mode(srv, server_clock, "USB")
    srv._reconcile_digital_voice(0, "USB")  # noqa: SLF001
    assert srv._digital_voice_confirmed is True  # noqa: SLF001


def test_enable_on_usb_queues_no_mode_change(server_clock: VirtualClock) -> None:
    demodulator = _FakeDemodulator()
    srv, _, queue = _server(lambda: demodulator)
    _observe_mode(srv, server_clock, "USB")
    srv.set_digital_voice(enabled=True, receiver=0, queue=queue)
    queue.put.assert_not_called()
    assert srv._digital_voice_payload()["enabled"] is True


def test_factory_failure_leaves_radio_untouched(server_clock: VirtualClock) -> None:
    """Fix 3: the demodulator is created before the USB mode is queued."""

    def _raise() -> _FakeDemodulator:
        raise RuntimeError("no librade")

    srv, _, queue = _server(_raise)
    _observe_mode(
        srv, server_clock, "LSB"
    )  # the old order queued USB here, then raised
    with pytest.raises(RuntimeError, match="no librade"):
        srv.set_digital_voice(enabled=True, receiver=0, queue=queue)
    queue.put.assert_not_called()
    assert srv._digital_voice_enabled is False  # noqa: SLF001


def test_command_refused_without_factory() -> None:
    srv, _, queue = _server(None)
    with pytest.raises(ValueError, match="no voice demodulator"):
        srv.set_digital_voice(enabled=True, receiver=0, queue=queue)
    queue.put.assert_not_called()


def test_command_refused_on_opus_radio() -> None:
    srv, _, queue = _server(lambda: _FakeDemodulator(), codec=AudioCodec.OPUS_1CH)
    with pytest.raises(ValueError, match="Opus, not PCM"):
        srv.set_digital_voice(enabled=True, receiver=0, queue=queue)
    queue.put.assert_not_called()


def test_mode_change_switches_freedv_off(server_clock: VirtualClock) -> None:
    demodulator = _FakeDemodulator()
    srv, _, queue = _server(lambda: demodulator)
    _observe_mode(srv, server_clock, "USB")
    srv.set_digital_voice(enabled=True, receiver=0, queue=queue)
    srv._reconcile_digital_voice(0, "LSB")  # noqa: SLF001
    assert srv._digital_voice_enabled is False  # noqa: SLF001
    assert demodulator.close_calls == 1
    assert srv._digital_voice_payload() == {
        "enabled": False,
        "receiver": 0,
        "sync": False,
        "snr_db": None,
        "tune_hint": 0,
        "overloaded": False,
    }


def test_stale_snapshot_mode_does_not_switch_off(
    server_clock: VirtualClock,
) -> None:
    """A snapshot LSB reading while the USB write is in flight is stale.

    Store readings cannot say whether the queued change has executed yet,
    so a non-USB snapshot while unconfirmed only keeps waiting (the
    confirmation timeout bounds it). An executed non-USB write arriving
    as a poller event is different: see the supersession test below.
    """
    demodulator = _FakeDemodulator()
    srv, _, queue = _server(lambda: demodulator)
    srv.set_digital_voice(enabled=True, receiver=0, queue=queue)
    assert srv._digital_voice_confirmed is False  # noqa: SLF001
    queue.put.assert_called_once_with(SetMode("USB", receiver=0))
    _observe_mode(srv, server_clock, "LSB")
    srv._reconcile_digital_voice_from_snapshot()  # noqa: SLF001
    assert srv._digital_voice_enabled is True  # noqa: SLF001
    assert srv._digital_voice_confirmed is False  # noqa: SLF001
    srv._reconcile_digital_voice(0, None)  # noqa: SLF001
    assert srv._digital_voice_enabled is True  # noqa: SLF001
    srv._reconcile_digital_voice(1, "LSB")  # noqa: SLF001
    assert srv._digital_voice_enabled is True  # noqa: SLF001


def test_front_panel_mode_change_switches_off(server_clock: VirtualClock) -> None:
    """A mode turned at the radio arrives via the store snapshot."""
    demodulator = _FakeDemodulator()
    srv, _, queue = _server(lambda: demodulator)
    _observe_mode(srv, server_clock, "USB")
    srv.set_digital_voice(enabled=True, receiver=0, queue=queue)
    _observe_mode(srv, server_clock, "LSB")
    srv._reconcile_digital_voice_from_snapshot()  # noqa: SLF001
    assert srv._digital_voice_enabled is False  # noqa: SLF001


def test_poller_mode_event_switches_off(
    monkeypatch: pytest.MonkeyPatch, server_clock: VirtualClock
) -> None:
    """The ``mode_changed`` poller event reaches the same reconcile."""
    demodulator = _FakeDemodulator()
    srv, _, queue = _server(lambda: demodulator)
    _observe_mode(srv, server_clock, "USB")
    srv.set_digital_voice(enabled=True, receiver=0, queue=queue)
    monkeypatch.setattr(srv, "_broadcast_state_update", lambda *a, **k: None)
    srv._on_poller_state_event("mode_changed", {"receiver": 0, "mode": "LSB"})
    assert srv._digital_voice_enabled is False  # noqa: SLF001


def test_capability_tag_needs_factory_and_pcm() -> None:
    tagged, _, _ = _server(lambda: _FakeDemodulator())
    assert CAP_DIGITAL_VOICE in tagged._projected_runtime_capabilities()  # noqa: SLF001
    no_factory, _, _ = _server(None)
    assert CAP_DIGITAL_VOICE not in no_factory._projected_runtime_capabilities()  # noqa: SLF001
    opus, _, _ = _server(lambda: _FakeDemodulator(), codec=AudioCodec.OPUS_1CH)
    assert CAP_DIGITAL_VOICE not in opus._projected_runtime_capabilities()  # noqa: SLF001


def test_digital_voice_state_payload_off_and_on() -> None:
    demodulator = _FakeDemodulator()
    srv, _, queue = _server(lambda: demodulator)
    assert srv._digital_voice_payload() == {  # noqa: SLF001
        "enabled": False,
        "receiver": 0,
        "sync": False,
        "snr_db": None,
        "tune_hint": 0,
        "overloaded": False,
    }
    srv.set_digital_voice(enabled=True, receiver=0, queue=queue)
    demodulator._synced = True
    assert srv._digital_voice_payload() == {  # noqa: SLF001
        "enabled": True,
        "receiver": 0,
        "sync": True,
        "snr_db": 12,
        "tune_hint": 0,
        "overloaded": False,
    }


# ── Review fixes (MOR-7150): confirmation, timeout, supersession ────────────


def test_mode_changed_usb_event_alone_does_not_confirm(
    monkeypatch: pytest.MonkeyPatch, server_clock: VirtualClock
) -> None:
    """A ``mode_changed`` USB event is the sent command, not a readback.

    The store still reads the old FRESH LSB afterwards: no confirmation
    and no switch-off. Only a newer USB readback confirms.
    """
    demodulator = _FakeDemodulator()
    srv, _, queue = _server(lambda: demodulator)
    _observe_mode(srv, server_clock, "LSB")
    srv.set_digital_voice(enabled=True, receiver=0, queue=queue)
    assert srv._digital_voice_confirmed is False  # noqa: SLF001
    monkeypatch.setattr(srv, "_broadcast_state_update", lambda *a, **k: None)
    srv._on_poller_state_event("mode_changed", {"receiver": 0, "mode": "USB"})
    assert srv._digital_voice_enabled is True  # noqa: SLF001
    assert srv._digital_voice_confirmed is False  # noqa: SLF001
    server_clock.advance(1.0)
    _observe_mode(srv, server_clock, "USB")
    srv._reconcile_digital_voice_from_snapshot()  # noqa: SLF001
    assert srv._digital_voice_confirmed is True  # noqa: SLF001


def test_confirmation_timeout_switches_off_and_notifies(
    monkeypatch: pytest.MonkeyPatch, server_clock: VirtualClock
) -> None:
    """A USB wait that never confirms switches off and tells the operator."""
    demodulator = _FakeDemodulator()
    srv, _, queue = _server(lambda: demodulator)
    _observe_mode(srv, server_clock, "LSB")
    srv.set_digital_voice(enabled=True, receiver=0, queue=queue)
    notices: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(
        srv, "broadcast_notification", lambda *a, **k: notices.append((a, k))
    )
    server_clock.advance(web_server_module.DIGITAL_VOICE_USB_CONFIRM_TIMEOUT_S + 1.0)
    srv._reconcile_digital_voice_from_snapshot()  # noqa: SLF001
    assert srv._digital_voice_enabled is False  # noqa: SLF001
    assert demodulator.close_calls == 1
    assert len(notices) == 1
    (args, kwargs) = notices[0]
    assert args[0] == "warning"
    assert kwargs.get("code") == "digitalVoiceSwitchedOff"
    assert kwargs.get("params", {}).get("reason") == "timeout"
    assert srv._digital_voice_payload()["enabled"] is False  # noqa: SLF001


def test_superseded_setmode_switches_off_and_notifies(
    monkeypatch: pytest.MonkeyPatch, server_clock: VirtualClock
) -> None:
    """A later SetMode replaces the queued USB one; its execution ends FreeDV.

    The command queue coalesces by type, so the test first pins that the
    newer write really displaced the queued USB request.
    """
    demodulator = _FakeDemodulator()
    srv, _, _ = _server(lambda: demodulator)
    _observe_mode(srv, server_clock, "LSB")
    srv.set_digital_voice(enabled=True, receiver=0, queue=srv._command_queue)
    assert srv._command_queue.pending_count == 1
    srv._command_queue.put(SetMode("LSB", receiver=0))
    assert srv._command_queue.pending_count == 1
    entry = srv._command_queue.take_entry()
    assert entry is not None and entry.command == SetMode("LSB", receiver=0)
    notices: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(
        srv, "broadcast_notification", lambda *a, **k: notices.append((a, k))
    )
    monkeypatch.setattr(srv, "_broadcast_state_update", lambda *a, **k: None)
    srv._on_poller_state_event("mode_changed", {"receiver": 0, "mode": "LSB"})
    assert srv._digital_voice_enabled is False  # noqa: SLF001
    assert demodulator.close_calls == 1
    assert len(notices) == 1
    assert notices[0][1].get("params", {}).get("reason") == "superseded"


def test_generation_change_rearms_usb_request(server_clock: VirtualClock) -> None:
    """A new provider generation never confirms from an old epoch's readings."""
    demodulator = _FakeDemodulator()
    srv, _, _ = _server(lambda: demodulator)
    _observe_mode(srv, server_clock, "LSB")
    srv.set_digital_voice(enabled=True, receiver=0, queue=srv._command_queue)
    assert srv._command_queue.pending_count == 1
    srv.command_state_store.begin_provider_generation()
    srv._reconcile_digital_voice_from_snapshot()  # noqa: SLF001
    assert srv._digital_voice_enabled is True  # noqa: SLF001
    assert srv._digital_voice_confirmed is False  # noqa: SLF001
    assert (  # noqa: SLF001
        srv._digital_voice_generation == srv.command_state_store.provider_generation
    )
    # The re-armed USB write coalesces into the still-pending one (the
    # queue folds same-type writes, as the supersede test pins), so the
    # wait is re-armed without a second entry. The re-arm evidence is the
    # generation above; the entry below is still the USB switch.
    assert srv._command_queue.pending_count == 1
    entry = srv._command_queue.take_entry()
    assert entry is not None and entry.command == SetMode("USB", receiver=0)


def test_digital_voice_notice_broadcasts_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Demodulator episodes reach the operator through the notice callback."""
    demodulator = _FakeDemodulator()
    srv, _, _ = _server(lambda: demodulator)
    notices: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(
        srv, "broadcast_notification", lambda *a, **k: notices.append((a, k))
    )
    srv._on_digital_voice_notice("provider_error")  # noqa: SLF001
    assert len(notices) == 1
    (args, kwargs) = notices[0]
    assert args[0] == "warning"
    assert kwargs.get("code") == "digitalVoiceSwitchedOff"
    assert kwargs.get("params") == {"reason": "provider_error"}
    srv._on_digital_voice_notice("bogus")  # noqa: SLF001
    assert len(notices) == 1


def test_factory_failure_warns_with_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A raising factory fails the command and logs the exception."""

    def _raise() -> _FakeDemodulator:
        raise RuntimeError("no librade")

    srv, _, queue = _server(_raise)
    with caplog.at_level(logging.WARNING, logger="rigplane.web.handlers.audio"):
        with pytest.raises(RuntimeError, match="no librade"):
            srv.set_digital_voice(enabled=True, receiver=0, queue=queue)
    assert srv._digital_voice_enabled is False  # noqa: SLF001
    assert any(
        record.levelno == logging.WARNING
        and "factory" in record.getMessage()
        and record.exc_info is not None
        for record in caplog.records
    )


def test_payload_reuses_fetched_status(server_clock: VirtualClock) -> None:
    """One status snapshot per payload: a fetched status is never re-read."""
    demodulator = _FakeDemodulator()
    srv, _, queue = _server(lambda: demodulator)
    _observe_mode(srv, server_clock, "USB")
    srv.set_digital_voice(enabled=True, receiver=0, queue=queue)
    demodulator._synced = True
    calls = 0
    real_status = demodulator.status

    def _counting() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return real_status()

    demodulator.status = _counting  # type: ignore[method-assign]
    fetched = srv._audio_broadcaster.digital_voice_status()
    assert calls == 1
    payload = srv._digital_voice_payload(fetched)  # noqa: SLF001
    assert calls == 1
    assert payload["sync"] is True


@pytest.mark.timeout(30)
async def test_receiver_1_on_mono_main_stream_keeps_radio_sound() -> None:
    """Receiver 1 is not in a mono MAIN stream: ordinary audio plus a notice."""
    radio = _DigitalVoiceRadio()
    radio.capabilities = {"audio", "dual_rx"}
    demodulator = _FakeDemodulator()
    notices: list[str] = []
    broadcaster = AudioBroadcaster(
        radio,
        voice_demodulator_factory=lambda: demodulator,
        on_digital_voice_notice=notices.append,
    )
    broadcaster.set_digital_voice(True, 1)
    flagged = await broadcaster.subscribe(ws=_make_ws(), rx_digital_voice=True)
    try:
        assert radio.rx_callback is not None
        packet = _pcm_packet()
        radio.rx_callback(packet)
        assert await _first_payload(flagged) == packet.data
        assert demodulator.process_calls == 0
        radio.rx_callback(packet)
        assert await _first_payload(flagged) == packet.data
        assert notices == ["receiver_not_in_stream"]
        assert broadcaster.digital_voice_enabled is True
    finally:
        await broadcaster.unsubscribe(flagged)


@pytest.mark.timeout(30)
async def test_decoded_receiver_change_resets_decoder_and_status() -> None:
    """MAIN to SUB with the same format resets the decoder and the status."""
    radio = _DigitalVoiceRadio(codec=AudioCodec.PCM_2CH_16BIT)
    radio.capabilities = {"audio", CAP_LAN_DUAL_RX_AUDIO_ROUTING}
    demodulator = _FakeDemodulator()
    notes: list[str] = []
    broadcaster = _broadcaster(radio, lambda: demodulator, notes)
    broadcaster.set_digital_voice(True, 0)
    flagged = await broadcaster.subscribe(ws=_make_ws(), rx_digital_voice=True)
    try:
        assert radio.rx_callback is not None
        packet = _pcm_packet(channels=2)
        radio.rx_callback(packet)
        assert await _first_payload(flagged) == b"\xff\x7f\x34\x12" * 160
        assert demodulator.reset_calls == 0
        broadcaster.set_digital_voice(True, 1)
        radio.rx_callback(packet)
        assert await _first_payload(flagged) == b"\x00\x00\xff\x7f" * 160
        assert demodulator.reset_calls == 1
        # The published cache is reset too; the live read follows the signal.
        assert broadcaster._voice_status_last["sync"] is False  # noqa: SLF001
        assert broadcaster.digital_voice_status()["sync"] is True
        assert notes == ["change", "change"]
    finally:
        await broadcaster.unsubscribe(flagged)


@pytest.mark.timeout(30)
async def test_source_generation_change_resets_decoder() -> None:
    """A reconnect with a kept subscription resets the decoder and status."""
    radio = _DigitalVoiceRadio()
    demodulator = _FakeDemodulator()
    broadcaster = _broadcaster(radio, lambda: demodulator)
    broadcaster.set_digital_voice(True, 0)
    flagged = await broadcaster.subscribe(ws=_make_ws(), rx_digital_voice=True)
    try:
        assert radio.rx_callback is not None
        first = AudioPacket(
            ident=0x0080,
            send_seq=1,
            data=b"\x01\x00" * 160,
            span=MediaSpan(7, 0, 160),
        )
        radio.rx_callback(first)
        assert await _first_payload(flagged) == b"\xff\x7f" * 160
        assert demodulator.reset_calls == 0
        second = AudioPacket(
            ident=0x0080,
            send_seq=2,
            data=b"\x01\x00" * 160,
            span=MediaSpan(9, 0, 160),
        )
        radio.rx_callback(second)
        assert await _first_payload(flagged) == b"\xff\x7f" * 160
        assert demodulator.reset_calls == 1
        assert broadcaster._voice_status_last["sync"] is False  # noqa: SLF001
    finally:
        await broadcaster.unsubscribe(flagged)


@pytest.mark.timeout(30)
async def test_toggle_drops_half_filled_egress_buffers() -> None:
    """Toggling never mixes speech and radio audio in one egress frame."""
    radio = _DigitalVoiceRadio()
    broadcaster = _broadcaster(radio, lambda: _FakeDemodulator())
    plain = await broadcaster.subscribe(ws=_make_ws())
    try:
        client_id = id(plain)
        broadcaster._client_opus_pcm_buffers[client_id] = bytearray(b"half")  # noqa: SLF001
        broadcaster.set_digital_voice(True, 0)
        assert client_id not in broadcaster._client_opus_pcm_buffers  # noqa: SLF001
        broadcaster._client_opus_pcm_buffers[client_id] = bytearray(b"half")  # noqa: SLF001
        broadcaster.set_digital_voice(False, 0)
        assert client_id not in broadcaster._client_opus_pcm_buffers  # noqa: SLF001
    finally:
        await broadcaster.unsubscribe(plain)


@pytest.mark.timeout(30)
async def test_failing_provider_notifies_once_and_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A raising decoder switches off, notifies once, and warns with the error."""
    radio = _DigitalVoiceRadio()
    demodulator = _FakeDemodulator(fail=RuntimeError("no librade"))
    notices: list[str] = []
    broadcaster = AudioBroadcaster(
        radio,
        voice_demodulator_factory=lambda: demodulator,
        on_digital_voice_notice=notices.append,
    )
    broadcaster.set_digital_voice(True, 0)
    flagged = await broadcaster.subscribe(ws=_make_ws(), rx_digital_voice=True)
    try:
        assert radio.rx_callback is not None
        with caplog.at_level(logging.WARNING, logger="rigplane.web.handlers.audio"):
            packet = _pcm_packet()
            radio.rx_callback(packet)
            assert await _first_payload(flagged) == packet.data
            radio.rx_callback(packet)
            assert await _first_payload(flagged) == packet.data
        assert broadcaster.digital_voice_enabled is False
        assert demodulator.close_calls == 1
        assert notices == ["provider_error"]
        assert any(
            record.levelno == logging.WARNING
            and "provider failed" in record.getMessage()
            and record.exc_info is not None
            for record in caplog.records
        )
    finally:
        await broadcaster.unsubscribe(flagged)


@pytest.mark.timeout(30)
async def test_shutdown_closes_demodulator_once() -> None:
    """The final switch-off is idempotent: one close, restartable relay."""
    radio = _DigitalVoiceRadio()
    demodulator = _FakeDemodulator()
    broadcaster = _broadcaster(radio, lambda: demodulator)
    broadcaster.set_digital_voice(True, 0)
    broadcaster.shutdown_digital_voice()
    broadcaster.shutdown_digital_voice()
    assert demodulator.close_calls == 1
    assert broadcaster.digital_voice_enabled is False
    assert broadcaster.digital_voice_status()["sync"] is False
    # A temporary relay stop only resets: the switch stays restartable.
    broadcaster.set_digital_voice(True, 0)
    await broadcaster._stop_relay()  # noqa: SLF001
    assert demodulator.close_calls == 1
    assert demodulator.reset_calls == 1
    assert broadcaster.digital_voice_enabled is True


@pytest.mark.timeout(30)
async def test_server_stop_closes_decoder_even_when_relay_stop_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Server shutdown closes the decoder, also when relay stop fails."""
    demodulator = _FakeDemodulator()
    srv, _, queue = _server(lambda: demodulator)
    srv.set_digital_voice(enabled=True, receiver=0, queue=queue)
    srv._stopping = True  # noqa: SLF001

    async def _fail() -> None:
        raise RuntimeError("relay stop exploded")

    monkeypatch.setattr(srv._audio_broadcaster, "_stop_relay", _fail)
    await stop_web_server(srv)
    assert demodulator.close_calls == 1
    assert srv._audio_broadcaster.digital_voice_enabled is False


@pytest.mark.timeout(30)
async def test_server_stop_closes_decoder_on_clean_relay_stop() -> None:
    """Server shutdown closes the decoder when relay stop succeeds too."""
    demodulator = _FakeDemodulator()
    srv, _, queue = _server(lambda: demodulator)
    srv.set_digital_voice(enabled=True, receiver=0, queue=queue)
    srv._stopping = True  # noqa: SLF001
    await stop_web_server(srv)
    assert demodulator.close_calls == 1
    assert srv._audio_broadcaster.digital_voice_enabled is False
