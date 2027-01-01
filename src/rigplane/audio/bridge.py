"""Audio bridge — bidirectional PCM bridge between radio and a system audio device.

Routes decoded PCM audio from the radio to a virtual audio output device
and captures PCM from the same device back to the radio for TX.  This
allows applications like WSJT-X, fldigi, or JS8Call to use the radio
without any special configuration — they simply select the virtual audio
device as their sound card.

Architecture::

    Radio ←(LAN/Opus)→ rigplane ←(PCM)→ AudioBackend ←(PortAudio)→ Loopback device ←→ WSJT-X

Supported loopback drivers:
    - **macOS**: RigPlane Virtual Cable or Rogue Amoeba Loopback
    - **Linux**: PipeWire loopback, PulseAudio null-sink, or ALSA snd-aloop
    - **Windows**: VB-Cable (https://vb-audio.com/Cable/)

Requirements:
    - ``sounddevice`` and ``numpy`` (``pip install rigplane[bridge]``)
    - A virtual audio loopback driver (see above)

Usage::

    bridge = AudioBridge(radio, device_name="RigPlane Virtual Cable Output")  # macOS
    bridge = AudioBridge(radio, device_name="VB-Cable")       # Windows
    await bridge.start()    # begins bidirectional audio flow
    ...
    await bridge.stop()     # clean shutdown
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from array import array
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal, cast

import math

from rigplane.core._optional_deps import _require_opuslib, _require_sounddevice
from rigplane.core.radio_protocol import RxAudioCapable, is_rx_only_audio_provider
from rigplane.core.types import _AUDIO_CODEC_CHANNELS

from ._bridge_metrics import BridgeMetrics
from ._bridge_state import BridgeState, BridgeStateChange
from ._transcoder import _opus_library_lookup
from ._portaudio_enum import portaudio_native_access
from .backend import (
    AudioBackend,
    AudioDeviceId,
    AudioDeviceInfo,
    DuplexStream,
    PortAudioBackend,
    device_scan_generation,
    RxStream,
    RxStreamHealth,
    TxStream,
)
from .loop_handoff import CoalescedLoopHandoff
from .session import AudioSession, AudioSessionState, RxSubscription, TxLease
from .usb_driver import bounded_portaudio_pool, classify_audio_start_failure

if TYPE_CHECKING:
    from concurrent.futures import Executor

    from rigplane.core.radio_protocol import AudioCapable

logger = logging.getLogger(__name__)

BridgeDirection = Literal["RX+TX", "RX only"]

__all__ = [
    "AudioBridge",
    "BridgeDirection",
    "BridgeMetrics",
    "BridgeState",
    "BridgeStateChange",
    "LoopbackNotFoundError",
    "derive_bridge_label",
    "find_loopback_device",
]


class LoopbackNotFoundError(RuntimeError):
    """Raised when no virtual loopback audio device can be located.

    Subclass of :class:`RuntimeError` for backward compatibility with
    callers that catch the generic exception. Use this type to distinguish
    "loopback driver not installed" (recoverable in auto-bridge mode) from
    other bridge setup failures (unsupported radio, missing audio backend,
    runtime errors).
    """


# Audio format constants — must match radio PCM settings
SAMPLE_RATE = 48000
CHANNELS = 1
FRAME_MS = 20
SAMPLES_PER_FRAME = SAMPLE_RATE * FRAME_MS // 1000  # 960
BYTES_PER_SAMPLE = 2  # s16le
FRAME_BYTES = SAMPLES_PER_FRAME * CHANNELS * BYTES_PER_SAMPLE  # 1920

# Default per-call await bound for the bridge's PortAudio work on the
# shared pool (MOR-2892 review round 1). Mirrors UsbAudioDriver's default
# ``capture_open_timeout`` — the same stuck-OS-audio-call class, the
# same bound. This is NOT a second pool bound: the worker count and the
# saturation counter live on the shared ``bounded_portaudio_pool``.
_BRIDGE_PORTAUDIO_TIMEOUT_S = 8.0

# Echo-tail drop after the TX gate opens (MOR-4935). The virtual cable is
# one loop device: while the radio is keyed the bridge keeps writing
# received audio into it and the capture leg replays it back, so audio
# already sitting in the cable's buffers would go on the air. The measured
# echo tail was 0.22 s; the first 0.30 s of captured AUDIO after the
# closed-to-open edge is discarded, counted in bytes so an event-loop
# stall cannot reopen the guard early.
_TX_ECHO_TAIL_DROP_S = 0.30

# Virtual loopback device name candidates for auto-detection.
# The RigPlane driver is first: other platforms' loopbacks follow in their
# previous relative order.
_LOOPBACK_CANDIDATES = (
    "RigPlane Virtual Cable",  # RigPlane's own driver (default)
    "Loopback",  # macOS (Rogue Amoeba) / Linux (generic)
    "VB-Audio",  # Windows (VB-Cable)
    "Virtual",  # generic virtual device
    "pipewire",  # Linux (PipeWire loopback)
    "PipeWire",  # Linux (PipeWire loopback, title case)
    "null",  # Linux (PulseAudio null-sink)
    "snd-aloop",  # Linux (ALSA loopback)
    "JACK",  # Linux (JACK audio)
)

_INT16_MAX = 32767.0


def _std_dev(values: list[float]) -> float:
    """Compute standard deviation of a list of floats."""
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    variance = sum((v - mean) ** 2 for v in values) / (len(values) - 1)
    return math.sqrt(variance)


def _rms_dbfs(pcm: bytes) -> float:
    """Compute RMS level of PCM s16le data in dBFS.

    Vectorized with numpy (MOR-4227): the per-sample generator loop ran on
    the event loop for every RX/TX frame. s16 squares and their sums stay
    exact integers in float64, so the dot-product sum equals the previous
    left-to-right sum bit for bit (equality pins in
    ``tests/test_audio_cpu_hotspots_mor4227.py``).
    """
    import numpy as np

    samples = _pcm16le_samples(pcm)
    if not samples:
        return -96.0
    values = np.frombuffer(samples, dtype=np.int16)
    as_float = values.astype(np.float64)
    rms = math.sqrt(float(as_float @ as_float) / len(samples))
    if rms < 1.0:
        return -96.0
    return 20.0 * math.log10(rms / _INT16_MAX)


def _pcm16le_samples(pcm: bytes) -> array[int]:
    """Return signed 16-bit little-endian samples from raw PCM bytes."""
    even_length = len(pcm) - (len(pcm) % BYTES_PER_SAMPLE)
    samples: array[int] = array("h")
    if even_length <= 0:
        return samples
    samples.frombytes(pcm[:even_length])
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def _apply_pcm_gain_db(pcm: bytes, gain_db: float) -> bytes:
    """Apply gain to s16le PCM, saturating samples at the int16 limits."""
    if gain_db == 0.0:
        return pcm
    if not math.isfinite(gain_db):
        raise ValueError("Audio gain must be a finite dB value")

    # A factor of 32768 already clips every nonzero int16 sample.
    scale = 10.0 ** (min(gain_db, 20.0 * math.log10(32768)) / 20.0)
    samples = _pcm16le_samples(pcm)
    for index, sample in enumerate(samples):
        scaled = round(sample * scale)
        samples[index] = max(-32768, min(32767, scaled))
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


def _downmix_stereo_to_mono(pcm: bytes) -> bytes:
    """Downmix L+R interleaved s16le → mono s16le via average.

    Used when the radio negotiates a stereo codec (PCM_2CH_16BIT, OPUS_2CH,
    etc.) but the bridge output stream remains mono — WSJT-X / JS8Call /
    fldigi are mono-only consumers. Without this, interleaved stereo bytes
    fed to a mono PortAudio stream halve the effective sample-rate and
    compress the spectrum 2x (issue #1381).
    """
    import numpy as np

    arr = np.frombuffer(pcm, dtype=np.int16).reshape(-1, 2).astype(np.int32)
    mono = ((arr[:, 0] + arr[:, 1]) // 2).astype(np.int16)
    return bytes(mono.tobytes())


def derive_bridge_label(radio: Any, explicit: str | None = None) -> str:
    """Derive a descriptive bridge label.

    Args:
        radio: Radio instance (used to read ``.model`` when *explicit* is not set).
        explicit: Caller-supplied label. Returned as-is when truthy.

    Returns:
        ``"rigplane (<model>)"`` when the model is known, otherwise ``"rigplane"``.
    """
    if explicit:
        return explicit
    model = getattr(radio, "model", None)
    return f"rigplane ({model})" if isinstance(model, str) and model else "rigplane"


def find_loopback_device(name: str | None = None) -> dict[str, Any] | None:
    """Find a virtual loopback audio device by name.

    .. deprecated::
        Use :class:`AudioBridge` with an :class:`AudioBackend` instead.
        This function is kept for backward compatibility.
    """
    _require_sounddevice()
    import sounddevice as sd

    with portaudio_native_access():
        devices = sd.query_devices()
    search_names = [name] if name else list(_LOOPBACK_CANDIDATES)

    for dev in devices:
        dev_name = dev.get("name", "")
        for search in search_names:
            if search.lower() in dev_name.lower():
                return dict(dev)
    return None


def list_audio_devices() -> list[dict[str, Any]]:
    """List all available audio devices."""
    _require_sounddevice()
    import sounddevice as sd

    with portaudio_native_access():
        return list(sd.query_devices())


def _candidate_matches(name: str, search: str) -> bool:
    """Whether *search* matches the device *name* (case-insensitive substring)."""
    return search.lower() in name.lower()


async def _find_device_in_backend(
    backend: AudioBackend,
    name: str | None,
    *,
    direction: str = "playback",
    timeout: float = _BRIDGE_PORTAUDIO_TIMEOUT_S,
) -> AudioDeviceInfo | None:
    """Find a virtual loopback device using the backend's device list.

    Args:
        backend: Backend exposing the device list.
        name: Explicit name (or substring) — wins over auto-detection.
        direction: ``"playback"`` (RX leg writes here — needs output
            channels) or ``"capture"`` (TX leg reads here — needs input
            channels).
        timeout: Per-call await bound for the enumeration.

    The search is direction-aware: an explicit name still resolves to the
    first device whose name matches *and* which serves the direction, and
    auto-detection walks the candidate list in order, picking the first
    match per direction. A single bidirectional loopback matches both.

    The listing itself runs on the shared bounded PortAudio pool, never
    on the event loop (MOR-2892 review round 1): on the real backend it
    is ``sd.query_devices()``, which a stuck OS audio call can wedge
    exactly like the driver's enumeration. On exceeding the bound the
    lookup raises :class:`AudioCaptureOpenTimeoutError` with one
    operator-readable warning.
    """
    devices: list[AudioDeviceInfo] = await bounded_portaudio_pool.run_bounded(
        backend.list_devices,
        what="device enumeration",
        direction="bridge",
        timeout=timeout,
    )
    search_names = [name] if name else list(_LOOPBACK_CANDIDATES)

    for search in search_names:
        for dev in devices:
            if not _candidate_matches(dev.name, search):
                continue
            if direction == "capture" and dev.input_channels <= 0:
                continue
            if direction == "playback" and dev.output_channels <= 0:
                continue
            return dev
    return None


def _is_virtual_loopback_device(dev: AudioDeviceInfo) -> bool:
    """Whether *dev* is a virtual loopback (RigPlane cable/VB-Cable/PipeWire/…).

    The same-device full-duplex path (MOR-531) exists to dodge the macOS
    CoreAudio AUHAL -50 that two separate streams cause on one *real* C-Media
    USB CODEC. Virtual loopback drivers do not have that limitation and work
    fine as two separate streams, so they stay on the two-stream path.
    """
    lowered = dev.name.lower()
    return any(candidate.lower() in lowered for candidate in _LOOPBACK_CANDIDATES)


class AudioBridge:
    """Bidirectional PCM audio bridge between radio and a system audio device.

    Args:
        radio: A connected :class:`RxAudioCapable` or legacy :class:`AudioCapable` provider.
        device_name: Name (or substring) of the audio device to use.
        sample_rate: PCM sample rate (defaults to the RX-only provider's rate
                     or 48000 for legacy bridges).
        channels: Number of audio channels (default 1, mono).
        frame_ms: PCM frame duration in milliseconds (default 20).
        input_gain_db: Gain applied to device-to-radio PCM (default 0 dB).
        output_gain_db: Gain applied to radio-to-device PCM (default 0 dB).
        tx_enabled: Whether to bridge TX audio (device → radio). Default True.
        tx_executor: Accepted but ignored (deprecated) — the backend owns
            threading. Kept only so existing callers passing it keep working.
        label: Descriptive label used in log messages (default ``"rigplane"``).
        backend: Audio backend for device discovery and stream I/O.
        max_retries: Maximum reconnect attempts (0 = infinite).
        retry_base_delay: Initial backoff delay in seconds.
        retry_max_delay: Maximum backoff delay in seconds.
        portaudio_timeout: Per-call await bound for device enumeration
            and stream start/stop on the shared bounded PortAudio pool
            (MOR-2892). A stuck OS audio call fails the bridge request
            after this long instead of freezing the event loop.
        on_state_changed: Callback fired on every state transition.
        tx_gate: Optional async predicate. ``None`` (the default) always
            sends, which is what the standalone bridge CLI relies on. A
            gate is fail-closed (MOR-2863): only an explicit ``True``
            sends. ``False``, any other result, or an exception drops
            the frame.
    """

    def __init__(
        self,
        radio: "RxAudioCapable | AudioCapable",
        *,
        device_name: str | None = None,
        tx_device_name: str | None = None,
        sample_rate: int | None = None,
        channels: int = CHANNELS,
        frame_ms: int = FRAME_MS,
        input_gain_db: float = 0.0,
        output_gain_db: float = 0.0,
        tx_enabled: bool = True,
        tx_executor: Executor | None = None,
        label: str = "rigplane",
        backend: AudioBackend | None = None,
        max_retries: int = 5,
        retry_base_delay: float = 1.0,
        retry_max_delay: float = 30.0,
        portaudio_timeout: float = _BRIDGE_PORTAUDIO_TIMEOUT_S,
        on_state_changed: Callable[[BridgeStateChange], None] | None = None,
        on_metrics: Callable[[BridgeMetrics], None] | None = None,
        tx_gate: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self._radio = radio
        self._label = label
        self._device_name = device_name
        self._tx_device_name = tx_device_name
        rx_only = is_rx_only_audio_provider(radio)
        if sample_rate is None:
            sample_rate = radio.audio_sample_rate if rx_only else SAMPLE_RATE
        self._sample_rate = sample_rate
        self._channels = channels
        self._frame_ms = frame_ms
        self._input_gain_db = 0.0
        self._output_gain_db = 0.0
        self.set_gains(
            input_gain_db=input_gain_db,
            output_gain_db=output_gain_db,
        )
        self._tx_refused = tx_enabled and rx_only
        self._tx_enabled = tx_enabled and not rx_only
        self._tx_started = False
        self._backend: AudioBackend = backend or PortAudioBackend()

        # State machine
        self._bridge_state: BridgeState = BridgeState.IDLE
        self._max_retries = max_retries
        self._retry_base_delay = retry_base_delay
        self._retry_max_delay = retry_max_delay
        self._portaudio_timeout = portaudio_timeout
        self._on_state_changed = on_state_changed
        self._reconnect_task: asyncio.Task[None] | None = None
        self._reconnect_attempt: int = 0

        self._running = False
        # Input channels from the radio's negotiated codec, resolved on
        # start(). Defaults to 1 (mono); becomes 2 when the radio sends a
        # stereo codec (PCM_2CH_16BIT, OPUS_2CH, …) in which case
        # ``_rx_loop`` downmixes L+R → mono before writing to the loopback
        # OutputStream (which is fixed at ``self._channels`` = 1 mono —
        # WSJT-X / JS8Call are mono-only). Issue #1381.
        self._input_channels: int = 1
        self._rx_stream: TxStream | None = None  # radio → device (playback)
        self._tx_stream: RxStream | None = None  # device → radio (capture)
        # Single full-duplex stream for the same-device CODEC case (MOR-531):
        # opening separate playback + capture streams on one C-Media device
        # fails with macOS CoreAudio AUHAL -50. When set, it serves BOTH the
        # radio→device playback (``write``) and device→radio capture (``start``
        # callback), replacing the separate ``_rx_stream`` + ``_tx_stream`` pair.
        self._duplex_stream: DuplexStream | None = None
        self._rx_task: asyncio.Task[None] | None = None
        self._tx_task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # Coalesced TX-capture handoff for this loop (MOR-4227); rebuilt if
        # the bridge restarts on a different loop.
        self._tx_capture_handoff: CoalescedLoopHandoff | None = None
        self._decoder: Any = None
        # Radio-side demand handles (MOR-577): the bridge declares RX demand
        # + a TX lease on the AudioSession (which wraps the radio's shared
        # AudioBus); the SESSION owns the bus-subscribe vs radio-TX-arm
        # ordering, read from the transport's ``audio_setup_order``
        # descriptor (MOR-575). The legacy ``*_audio_tx_pcm`` TX path (no
        # neutral surface) stays bridge-owned: ``_tx_lease`` is None there.
        self._session: AudioSession | None = None
        self._rx_sub: RxSubscription | None = None
        self._tx_lease: TxLease | None = None
        self._samples_per_frame = sample_rate * frame_ms // 1000
        self._tx_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=64)

        # Metrics
        self._rx_frames = 0
        self._tx_frames = 0
        self._rx_drops = 0
        self._rx_underruns = 0
        self._tx_overruns = 0
        self._tx_silence_suppressed = 0
        self._tx_gate_suppressed = 0
        self._capture_input_overflows = 0
        self._capture_input_underflows = 0
        self._capture_callback_status_flags: dict[str, int] = {}
        self._capture_health_stream: RxStream | DuplexStream | None = None
        self._capture_health_last = RxStreamHealth()
        self._rx_latency_samples: list[float] = []
        self._tx_latency_samples: list[float] = []
        self._last_rx_time: float = 0.0
        self._last_tx_time: float = 0.0
        self._start_time: float = 0.0
        self._last_rx_level_dbfs: float = -96.0
        self._last_tx_level_dbfs: float = -96.0
        self._on_metrics = on_metrics
        self._tx_gate = tx_gate
        self._tx_gate_was_closed = False
        # Bytes of captured audio still to drop after the last
        # closed-to-open gate edge; 0 when no edge is armed (MOR-4935).
        self._tx_gate_echo_budget_bytes = 0

        # Silence frame (raw PCM bytes)
        frame_bytes = self._samples_per_frame * channels * BYTES_PER_SAMPLE
        self._silence_bytes: bytes = b"\x00" * frame_bytes

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def label(self) -> str:
        return self._label

    @property
    def running(self) -> bool:
        return self._running

    @property
    def input_gain_db(self) -> float:
        return self._input_gain_db

    @property
    def output_gain_db(self) -> float:
        return self._output_gain_db

    def set_gains(
        self,
        *,
        input_gain_db: float | None = None,
        output_gain_db: float | None = None,
    ) -> None:
        """Update local bridge gains without changing shared Web UI audio."""
        for value in (input_gain_db, output_gain_db):
            if value is not None and not math.isfinite(value):
                raise ValueError("Audio gain must be a finite dB value")
        if input_gain_db is not None:
            self._input_gain_db = input_gain_db
        if output_gain_db is not None:
            self._output_gain_db = output_gain_db

    @property
    def bridge_state(self) -> BridgeState:
        return self._bridge_state

    @property
    def metrics(self) -> BridgeMetrics:
        """Structured bridge telemetry snapshot."""
        self._sync_capture_health_metrics()
        uptime = time.monotonic() - self._start_time if self._running else 0.0
        rx_avg = (
            sum(self._rx_latency_samples) / len(self._rx_latency_samples)
            if self._rx_latency_samples
            else 0.0
        )
        tx_avg = (
            sum(self._tx_latency_samples) / len(self._tx_latency_samples)
            if self._tx_latency_samples
            else 0.0
        )
        rx_jitter = (
            _std_dev(self._rx_latency_samples) * 1000
            if self._rx_latency_samples
            else 0.0
        )
        tx_jitter = (
            _std_dev(self._tx_latency_samples) * 1000
            if self._tx_latency_samples
            else 0.0
        )
        return BridgeMetrics(
            running=self._running,
            label=self._label,
            bridge_state=self._bridge_state.value,
            reconnect_attempt=self._reconnect_attempt,
            rx_frames=self._rx_frames,
            tx_frames=self._tx_frames,
            rx_drops=self._rx_drops,
            tx_silence_suppressed=self._tx_silence_suppressed,
            tx_gate_suppressed=self._tx_gate_suppressed,
            rx_underruns=self._rx_underruns,
            tx_overruns=self._tx_overruns,
            capture_input_overflows=self._capture_input_overflows,
            capture_input_underflows=self._capture_input_underflows,
            capture_callback_status_flags=dict(self._capture_callback_status_flags),
            uptime_seconds=round(uptime, 1),
            rx_interval_ms=round(rx_avg * 1000, 1),
            tx_interval_ms=round(tx_avg * 1000, 1),
            rx_jitter_ms=round(rx_jitter, 2),
            tx_jitter_ms=round(tx_jitter, 2),
            rx_level_dbfs=round(self._last_rx_level_dbfs, 1),
            tx_level_dbfs=round(self._last_tx_level_dbfs, 1),
            buffer_size=len(self._rx_latency_samples),
        )

    @property
    def direction(self) -> BridgeDirection:
        """Current audio bridge direction."""
        return "RX+TX" if self._tx_enabled else "RX only"

    @property
    def tx_refused(self) -> bool:
        """TX was requested but the provider has no TX path."""
        return self._tx_refused

    @property
    def stats(self) -> dict[str, Any]:
        """Bridge statistics as a dict (backward-compatible)."""
        return self.metrics.to_dict()

    # ------------------------------------------------------------------
    # State machine
    # ------------------------------------------------------------------

    def _set_state(self, new: BridgeState, reason: str, attempt: int = 0) -> None:
        prev = self._bridge_state
        if prev == new:
            return
        self._bridge_state = new
        logger.info(
            "%s: state %s → %s (reason=%s, attempt=%d)",
            self._label,
            prev.value,
            new.value,
            reason,
            attempt,
        )
        if self._on_state_changed is not None:
            try:
                self._on_state_changed(
                    BridgeStateChange(
                        previous=prev, current=new, reason=reason, attempt=attempt
                    )
                )
            except Exception:
                logger.debug(
                    "%s: on_state_changed callback error",
                    self._label,
                    exc_info=True,
                )

    # ------------------------------------------------------------------
    # Stream setup / teardown (extracted for reconnect reuse)
    # ------------------------------------------------------------------

    async def _resolve_cable_devices(
        self,
    ) -> tuple[AudioDeviceInfo, AudioDeviceId, AudioDeviceId]:
        """Resolve the cable's playback device and its TX-capture device id."""
        # The RigPlane cable is a single loop (Output → Input): resolve the
        # RX-playback (output) and TX-capture (input) devices separately —
        # they may be two ends of the same cable.
        dev = await _find_device_in_backend(
            self._backend,
            self._device_name,
            direction="playback",
            timeout=self._portaudio_timeout,
        )
        if dev is None:
            searched = (
                self._device_name or "RigPlane Virtual Cable/Loopback/VB-Cable/PipeWire"
            )
            raise LoopbackNotFoundError(
                f"Virtual audio device not found (searched: {searched}). "
                f"Install a loopback driver: "
                f"macOS → RigPlane Virtual Cable | "
                f"Linux → pw-loopback or pactl load-module module-null-sink | "
                f"Windows → vb-audio.com/Cable/"
            )

        dev_id = dev.id
        logger.info("%s: using device %r (id %d)", self._label, dev.name, int(dev_id))

        # Resolve the TX-capture device up front: an explicit TX device
        # name wins; otherwise the capture leg reuses the RX-playback
        # device when it serves input, or resolves the same name/
        # candidate list for the input direction (the cable's other end).
        tx_dev_id = dev_id
        if self._tx_device_name:
            explicit = await _find_device_in_backend(
                self._backend,
                self._tx_device_name,
                direction="capture",
                timeout=self._portaudio_timeout,
            )
            if explicit is None:
                logger.warning(
                    "%s: TX device %r not found, using RX device",
                    self._label,
                    self._tx_device_name,
                )
            else:
                tx_dev_id = explicit.id
        elif dev.input_channels <= 0:
            auto_tx = await _find_device_in_backend(
                self._backend,
                self._device_name,
                direction="capture",
                timeout=self._portaudio_timeout,
            )
            if auto_tx is not None:
                tx_dev_id = auto_tx.id

        # No device-name matching here (MOR-4935): the two resolved ids
        # are the two ends of one loop — e.g. the documented WSJT-X setup
        # `--bridge "RigPlane Virtual Cable Output" --bridge-tx-device
        # "RigPlane Virtual Cable Input"`. Without device-name matching
        # the two cases cannot be told apart, so every keyed state mutes
        # and drops the echo tail, whatever devices were configured.
        return dev, dev_id, tx_dev_id

    async def _setup_streams(self) -> None:
        """Find device, declare session demands, open streams, create tasks.

        Raises on failure (RuntimeError, ValueError, OSError, etc.).
        """
        scan = device_scan_generation()
        dev, dev_id, tx_dev_id = await self._resolve_cable_devices()

        # Codec detection
        from rigplane.core.types import AudioCodec

        _codec = getattr(self._radio, "audio_codec", None)
        self._is_opus = isinstance(_codec, AudioCodec) and _codec in (
            AudioCodec.OPUS_1CH,
            AudioCodec.OPUS_2CH,
        )

        # Resolve input channels from the negotiated codec (issue #1381).
        # The radio may have selected a stereo codec (PCM_2CH_16BIT default
        # since v0.17.0); the bridge output is mono so we downmix below.
        if isinstance(_codec, AudioCodec):
            self._input_channels = _AUDIO_CODEC_CHANNELS.get(_codec, 1)
        else:
            self._input_channels = 1

        logger.info(
            "%s: bridge codec=%s input_channels=%d output_channels=%d "
            "sample_rate=%d duplex_mode=%s",
            self._label,
            _codec.name if isinstance(_codec, AudioCodec) else _codec,
            self._input_channels,
            self._channels,
            self._sample_rate,
            # Diagnosis aid for --bridge-rx-only cases (MOR-545).
            getattr(self._radio, "audio_duplex_mode", "unknown"),
        )

        if self._is_opus:
            # Share the MOR-1782 discovery window: the platform
            # ``find_library("opus")`` does not see Homebrew prefixes on
            # macOS, so let the same fallback list resolve the import.
            with _opus_library_lookup():
                _require_opuslib()
                import opuslib

            self._decoder = opuslib.Decoder(self._sample_rate, self._channels)
        else:
            self._decoder = None

        # --- Radio-side RX/TX demand is DECLARED on the AudioSession
        # (MOR-577, ADR §3.3); the session owns the bus-subscribe vs
        # radio-TX-arm order, read from the transport's ``audio_setup_order``
        # descriptor (MOR-575):
        #
        # - "rx_first" (LAN, MOR-556): RX up, then arm TX — arming TX first
        #   puts the LAN stream in TRANSMITTING and the later RX start
        #   raises, leaving RX dead and the queue undrained (#1735).
        # - "atomic"/"tx_first" (same-device macOS USB CODEC, MOR-531/559):
        #   the TX leg comes up before RX joins the device — TX onto an
        #   already-running RX capture triggers CoreAudio AUHAL paramErr
        #   -50 and silently kills the capture.
        #
        # The TX lease is acquired BEFORE the RX subscription: at IDLE the
        # session defers arming to the RX-demand edge and then sequences
        # both legs in the declared order under its single lock.
        session = self._session
        if session is None:
            # Prefer the radio-owned session singleton (MOR-579): ONE
            # session per radio shared by all consumers, so TX refcounts
            # never split across independent sessions. The duck-typed
            # fallback keeps bare radio doubles (no ``audio_session``
            # property) working with a bridge-local session.
            session = getattr(self._radio, "audio_session", None) or AudioSession(
                self._radio
            )
            self._session = session

        if self._tx_enabled:
            start_tx = getattr(self._radio, "start_tx", None)
            tx_codec = getattr(self._radio, "audio_tx_codec", None)
            if start_tx is not None and tx_codec is not AudioCodec.PCM_1CH_16BIT:
                # Neutral surface with a non-PCM negotiated TX codec: the
                # bridge captures raw PCM s16le, so pushing it through
                # ``push_tx`` would impersonate the codec. No shipping
                # backend negotiates non-PCM TX here — degrade to RX-only
                # (MOR-545).
                self._tx_enabled = False
                self._tx_started = False
                logger.warning(
                    "%s: radio negotiated non-PCM TX codec (%s) but the "
                    "bridge produces raw PCM; running RX-only",
                    self._label,
                    getattr(tx_codec, "name", tx_codec),
                )
            elif start_tx is not None:
                try:
                    self._tx_lease = await session.acquire_tx("audio-bridge")
                except Exception as exc:
                    # MOR-6241: no playback device → RX-only, like below.
                    # A receive-only profile refuses TX the same way: the
                    # session carries the refusal, never the wire, so RX
                    # goes on. The reason is read off the exception (the
                    # audio tier may not import the runtime refusal type).
                    if (
                        classify_audio_start_failure(exc).missing_direction != "tx"
                        and getattr(exc, "reason_code", None) != "receive_only"
                    ):
                        raise
                    if getattr(exc, "reason_code", None) == "receive_only":
                        # The /audio status tells the user TX was refused.
                        self._tx_refused = True
                    self._tx_enabled = self._tx_started = False
                    logger.warning(
                        "%s: radio rejected TX start; running RX-only", self._label
                    )

        self._rx_sub = await session.subscribe_rx("audio-bridge")
        if device_scan_generation() != scan:
            # Arming the radio's audio restarted PortAudio to find a returned
            # radio (MOR-4338): device indices chosen above may have moved.
            dev, dev_id, tx_dev_id = await self._resolve_cable_devices()

        # The radio may reject TX (serial backend with no USB-audio TX
        # path): degrade to RX-only and use a plain output stream, never a
        # duplex one (MOR-242). Only when TX is armed AND the capture leg
        # targets the SAME device as the playback leg do we open ONE
        # full-duplex stream (MOR-531): separate playback + capture on one
        # C-Media CODEC fails with AUHAL -50.
        tx_armed = False
        if self._tx_lease is not None:
            if session.state is AudioSessionState.RX_TX:
                tx_armed = True
                self._tx_started = True
            else:
                # The session's deferred TX arm failed (radio rejected TX):
                # drop the lease and degrade to RX-only — RX stays live.
                await self._tx_lease.release()
                self._tx_lease = None
                self._tx_enabled = False
                self._tx_started = False
                logger.warning(
                    "%s: radio rejected TX start; running RX-only",
                    self._label,
                )
        elif self._tx_enabled:
            # Legacy ``*_audio_tx_pcm`` TX path (no neutral AudioTransport
            # surface) — armed directly, outside the session.
            try:
                await cast("AudioCapable", self._radio).start_audio_tx_pcm(
                    sample_rate=self._sample_rate,
                    channels=self._channels,
                    frame_ms=self._frame_ms,
                )
            except (RuntimeError, NotImplementedError) as exc:
                self._tx_enabled = False
                self._tx_started = False
                logger.warning(
                    "%s: radio rejected TX start (%s); running RX-only",
                    self._label,
                    exc,
                )
            else:
                tx_armed = True
                self._tx_started = True

        # Same-device duplex only for a REAL CODEC: a virtual loopback
        # (RigPlane cable/VB-Cable/PipeWire) has no AUHAL -50 limitation and stays on
        # the two-stream path (MOR-531 targets the C-Media same-device case).
        use_duplex = (
            tx_armed
            and int(tx_dev_id) == int(dev_id)
            and not _is_virtual_loopback_device(dev)
        )

        # Fresh echo-guard state per (re)connect (MOR-4935 rework):
        # neither an armed edge nor a leftover byte budget carries over.
        self._tx_gate_was_closed = False
        self._tx_gate_echo_budget_bytes = 0

        # --- RX path: radio → device output (playback) ---
        if use_duplex:
            logger.info(
                "%s: same-device RX+TX (id %d) — opening single full-duplex "
                "stream (MOR-531)",
                self._label,
                int(dev_id),
            )
            self._duplex_stream = self._backend.open_duplex(
                dev_id,
                sample_rate=self._sample_rate,
                channels=self._channels,
                frame_ms=self._frame_ms,
            )
        else:
            self._rx_stream = self._backend.open_tx(
                dev_id,
                sample_rate=self._sample_rate,
                channels=self._channels,
                frame_ms=self._frame_ms,
            )
            # Stream starts are blocking OS device opens on the real
            # backend — run them on the shared bounded pool (MOR-2892),
            # never on the loop.
            await bounded_portaudio_pool.open_stream_bounded(
                self._rx_stream,
                self._rx_stream.start(),
                direction="bridge",
                what="playback open",
                timeout=self._portaudio_timeout,
            )

        # --- TX path: device input → radio (capture) ---
        if tx_armed:
            self._tx_queue = asyncio.Queue(maxsize=64)
            if use_duplex:
                # The single duplex stream serves BOTH playback (write) and
                # capture (start callback). Starting it arms both directions.
                assert self._duplex_stream is not None
                await bounded_portaudio_pool.open_stream_bounded(
                    self._duplex_stream,
                    self._duplex_stream.start(self._on_tx_capture),
                    direction="bridge",
                    what="duplex open",
                    timeout=self._portaudio_timeout,
                )
            else:
                self._tx_stream = self._backend.open_rx(
                    tx_dev_id,
                    sample_rate=self._sample_rate,
                    channels=self._channels,
                    frame_ms=self._frame_ms,
                )
                await bounded_portaudio_pool.open_stream_bounded(
                    self._tx_stream,
                    self._tx_stream.start(self._on_tx_capture),
                    direction="bridge",
                    what="capture open",
                    timeout=self._portaudio_timeout,
                )
            self._tx_task = asyncio.create_task(self._tx_loop())

        # Start the RX playback loop last so the streams above are live.
        self._rx_task = asyncio.create_task(self._rx_loop())

    async def _teardown_streams(self) -> None:
        """Cancel tasks, release session demands, stop device streams.

        Radio-side teardown goes through the AudioSession: releasing the RX
        demand makes the session stop the radio TX leg BEFORE dropping RX
        (MOR-574) — RX is never stopped from a TRANSMITTING transport. The
        legacy ``*_audio_tx_pcm`` TX stop (no session lease) belongs in
        :meth:`stop` only.
        """
        if self._rx_task and not self._rx_task.done():
            self._rx_task.cancel()
            try:
                await self._rx_task
            except asyncio.CancelledError:
                pass
        self._rx_task = None

        # Cancel the TX loop BEFORE releasing the demands so it cannot push
        # a captured frame into a just-stopped radio TX path.
        if self._tx_task and not self._tx_task.done():
            self._tx_task.cancel()
            try:
                await self._tx_task
            except asyncio.CancelledError:
                pass
        self._tx_task = None

        # Release the RX demand with the TX lease still held: the session
        # sequences the legs in the transport's order (MOR-574), and the
        # lease release closes a transmit leg that stayed up (MOR-7119).
        # The lease goes also when the receive side fails to settle, and with
        # it the mark that this bridge keys the radio's TX leg: stop() reads
        # a mark without a lease as the legacy path and would stop the TX leg
        # of another owner.
        rx_sub, self._rx_sub = self._rx_sub, None
        tx_lease, self._tx_lease = self._tx_lease, None
        try:
            if rx_sub is not None:
                await rx_sub.release()
        finally:
            if tx_lease is not None:
                self._tx_started = False
                await tx_lease.release()

        # A real ``stream.stop()`` is a synchronous Pa_StopStream +
        # Pa_CloseStream pair — run every stop on the shared bounded pool
        # (MOR-2892), never on the loop. A stuck stop fails this leg's
        # teardown after the bound (one pool warning) while the rest of
        # the teardown still runs.
        if self._tx_stream is not None:
            self._sync_capture_health_metrics()
            try:
                await bounded_portaudio_pool.stop_stream_bounded(
                    self._tx_stream,
                    direction="bridge",
                    timeout=self._portaudio_timeout,
                )
            except Exception:
                logger.debug("%s: TX stream stop error", self._label, exc_info=True)
            self._tx_stream = None

        if self._rx_stream is not None:
            try:
                await bounded_portaudio_pool.stop_stream_bounded(
                    self._rx_stream,
                    direction="bridge",
                    timeout=self._portaudio_timeout,
                )
            except Exception:
                logger.debug("%s: RX stream stop error", self._label, exc_info=True)
            self._rx_stream = None

        # The single duplex stream serves both directions — stop it once.
        if self._duplex_stream is not None:
            self._sync_capture_health_metrics()
            try:
                await bounded_portaudio_pool.stop_stream_bounded(
                    self._duplex_stream,
                    direction="bridge",
                    timeout=self._portaudio_timeout,
                )
            except Exception:
                logger.debug("%s: duplex stream stop error", self._label, exc_info=True)
            self._duplex_stream = None

    # ------------------------------------------------------------------
    # Reconnect
    # ------------------------------------------------------------------

    def _on_stream_error(self, exc: Exception) -> None:
        """Called from _rx_loop/_tx_loop on stream failure.

        Idempotent — only the first call triggers reconnect.
        """
        if self._bridge_state != BridgeState.RUNNING:
            return
        logger.warning("%s: stream error, will reconnect: %s", self._label, exc)
        self._running = False
        self._set_state(BridgeState.RECONNECTING, "device_lost")
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = asyncio.create_task(
                self._reconnect_loop(), name="bridge-reconnect"
            )

    async def _reconnect_loop(self) -> None:
        self._reconnect_attempt = 0
        while self._max_retries == 0 or self._reconnect_attempt < self._max_retries:
            delay = min(
                self._retry_base_delay * (2**self._reconnect_attempt),
                self._retry_max_delay,
            )
            self._reconnect_attempt += 1
            logger.info(
                "%s: reconnect attempt %d (delay=%.1fs)",
                self._label,
                self._reconnect_attempt,
                delay,
            )
            await asyncio.sleep(delay)

            # If stop() was called while we were sleeping, bail out
            if self._bridge_state not in (
                BridgeState.RECONNECTING,
                BridgeState.CONNECTING,
            ):
                return

            try:
                await self._teardown_streams()
                self._set_state(
                    BridgeState.CONNECTING, "retry", self._reconnect_attempt
                )
                await self._setup_streams()
                self._running = True
                self._set_state(
                    BridgeState.RUNNING, "reconnected", self._reconnect_attempt
                )
                self._reconnect_attempt = 0
                return
            except Exception as exc:
                logger.warning(
                    "%s: reconnect attempt %d failed: %s",
                    self._label,
                    self._reconnect_attempt,
                    exc,
                )
                # A failed attempt keeps nothing (MOR-7119): a transmit lease
                # left behind, above all after the last attempt, would hold
                # the radio's sound device open for nobody.
                try:
                    await self._teardown_streams()
                except Exception:
                    logger.warning(
                        "%s: cleanup after a failed reconnect attempt failed",
                        self._label,
                        exc_info=True,
                    )
                if self._bridge_state is BridgeState.IDLE:
                    return  # stop() came during the cleanup
                self._set_state(
                    BridgeState.RECONNECTING, "retry_failed", self._reconnect_attempt
                )

        # Exhausted retries
        logger.error(
            "%s: max_retries=%d exhausted, giving up",
            self._label,
            self._max_retries,
        )
        self._set_state(BridgeState.FAILED, "max_retries", self._reconnect_attempt)

    # ------------------------------------------------------------------
    # Public start / stop
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start the audio bridge.

        Raises:
            ImportError: If sounddevice/numpy not installed.
            RuntimeError: If virtual audio device not found.
        """
        if self._running:
            logger.warning("%s: already running", self._label)
            return

        self._start_time = time.monotonic()
        self._loop = asyncio.get_running_loop()

        self._set_state(BridgeState.CONNECTING, "start")
        try:
            await self._setup_streams()
        except Exception:
            # _setup_streams may fail AFTER the session demands are declared
            # (device streams open after subscribe_rx). Tear down before
            # re-raising — stop() early-returns on IDLE, so a leaked
            # subscriber would keep radio RX running with no consumer
            # draining the queue (MOR-560).
            try:
                await self._teardown_streams()
            except Exception:
                logger.debug(
                    "%s: teardown after failed start error",
                    self._label,
                    exc_info=True,
                )
            self._set_state(BridgeState.IDLE, "start_failed")
            raise

        self._running = True
        self._set_state(BridgeState.RUNNING, "started")

        logger.info(
            "%s: started (%s, %dHz, %dch, %dms frames)",
            self._label,
            self.direction,
            self._sample_rate,
            self._channels,
            self._frame_ms,
        )

    async def stop(self) -> None:
        """Stop the audio bridge and release resources."""
        if self._bridge_state == BridgeState.IDLE:
            return

        self._running = False
        # Immediately leave RUNNING to prevent _on_stream_error from
        # scheduling new reconnect tasks while we tear down.
        self._set_state(BridgeState.IDLE, "stopped")

        # Cancel reconnect if in progress
        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except asyncio.CancelledError:
                pass
        self._reconnect_task = None

        # Cancel the bridge TX loop first so it cannot push a captured
        # frame into a just-stopped radio TX path.
        if self._tx_task and not self._tx_task.done():
            self._tx_task.cancel()
            try:
                await self._tx_task
            except asyncio.CancelledError:
                pass
        self._tx_task = None

        if self._tx_started:
            self._tx_started = False
            if self._tx_lease is None:
                # Legacy ``*_audio_tx_pcm`` TX path — armed outside the
                # session, stopped here BEFORE teardown drops the RX
                # demand (MOR-574). Session-managed TX needs no call:
                # _teardown_streams releases the demands and the session
                # stops radio TX before dropping RX — on LAN the reverse
                # order leaks a running RX stream (``stop_rx``
                # early-returns while TRANSMITTING).
                try:
                    await cast("AudioCapable", self._radio).stop_audio_tx_pcm()
                except Exception:
                    logger.debug("%s: stop TX error", self._label, exc_info=True)

        await self._teardown_streams()

        logger.info(
            "%s: stopped (rx=%d frames, tx=%d frames, drops=%d)",
            self._label,
            self._rx_frames,
            self._tx_frames,
            self._rx_drops,
        )

    # ------------------------------------------------------------------
    # Audio loops
    # ------------------------------------------------------------------

    def _emit_metrics(self) -> None:
        """Fire on_metrics callback with current telemetry."""
        if self._on_metrics is not None:
            try:
                self._on_metrics(self.metrics)
            except Exception:
                logger.debug(
                    "%s: on_metrics callback error", self._label, exc_info=True
                )

    def _on_tx_capture(self, frame: bytes) -> None:
        """Callback from RxStream — enqueue captured audio for TX processing.

        May be called from a worker thread (PortAudioBackend), so we hop to
        the event loop to avoid data races. The hop is coalesced (MOR-4227):
        while a drain is already scheduled, further frames only buffer, so
        one loop wake-up carries every frame that arrived meanwhile.
        """
        loop = self._loop
        if loop is not None and loop.is_running():
            handoff = self._tx_capture_handoff
            if handoff is None or handoff.loop is not loop:
                handoff = CoalescedLoopHandoff(loop, self._enqueue_tx)
                self._tx_capture_handoff = handoff
            handoff.submit(frame)

    async def _tx_gate_keyed(self) -> bool:
        """Whether the TX gate reports keyed right now (MOR-4935).

        The one helper that asks the gate: only an explicit ``True``
        counts as keyed. No gate, any other result, or an exception
        counts as not keyed — the TX side still fails closed through
        :meth:`_tx_gate_is_closed`.
        """
        gate = self._tx_gate
        if gate is None:
            return False
        try:
            return await gate() is True
        except Exception:
            logger.debug("%s: TX gate failed closed", self._label, exc_info=True)
            return False

    async def _tx_gate_is_closed(self) -> bool:
        """Fail-closed (MOR-2863): only an explicit ``True`` opens the gate."""
        if self._tx_gate is None:
            return False
        closed = not await self._tx_gate_keyed()
        if closed:
            # A frame evaluated with the gate closed re-arms the edge and
            # cancels any leftover echo budget (MOR-4935).
            self._tx_gate_was_closed = True
            self._tx_gate_echo_budget_bytes = 0
        return closed

    def _tx_echo_tail_budget_bytes(self) -> int:
        """Bytes of captured audio the post-key guard drops (MOR-4935)."""
        return (
            int(self._sample_rate * _TX_ECHO_TAIL_DROP_S)
            * self._channels
            * BYTES_PER_SAMPLE
        )

    def _drop_queued_tx(self) -> None:
        """Drop the echo tail captured while the gate was closed."""
        while True:
            try:
                self._tx_queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    def _enqueue_tx(self, frame: bytes) -> None:
        """Thread-safe target for _on_tx_capture — runs on the event loop."""
        try:
            self._tx_queue.put_nowait(frame)
        except asyncio.QueueFull:
            # Keep TX latency bounded: preserve live capture by evicting stale
            # queued audio rather than dropping the newest frame.
            self._tx_queue.get_nowait()
            self._tx_overruns += 1
            self._tx_queue.put_nowait(frame)

    @property
    def _capture_stream(self) -> RxStream | DuplexStream | None:
        """Active device→radio capture stream."""
        if self._duplex_stream is not None:
            return self._duplex_stream
        return self._tx_stream

    def _sync_capture_health_metrics(self) -> None:
        """Accumulate capture callback health into bridge-level counters."""
        stream = self._capture_stream
        if stream is None:
            self._capture_health_stream = None
            self._capture_health_last = RxStreamHealth()
            return

        health = getattr(stream, "capture_health", None)
        if not isinstance(health, RxStreamHealth):
            return

        if stream is not self._capture_health_stream:
            self._capture_health_stream = stream
            self._capture_health_last = RxStreamHealth()

        last = self._capture_health_last
        if health.input_overflow_events > last.input_overflow_events:
            self._capture_input_overflows += (
                health.input_overflow_events - last.input_overflow_events
            )
        if health.input_underflow_events > last.input_underflow_events:
            self._capture_input_underflows += (
                health.input_underflow_events - last.input_underflow_events
            )
        for flag, count in health.callback_status_flags.items():
            previous = last.callback_status_flags.get(flag, 0)
            if count > previous:
                self._capture_callback_status_flags[flag] = (
                    self._capture_callback_status_flags.get(flag, 0)
                    + (count - previous)
                )

        self._capture_health_last = health

    @property
    def _playback_stream(self) -> TxStream | DuplexStream | None:
        """Active radio→device playback stream.

        The single duplex stream (same-device RX+TX, MOR-531) supplies the
        ``write`` playback contract too, so the RX loop writes to it directly;
        otherwise the separate output stream (``_rx_stream``) is used. Both
        expose ``running`` and ``write``.
        """
        if self._duplex_stream is not None:
            return self._duplex_stream
        return self._rx_stream

    async def _rx_loop(self) -> None:
        """Read packets from the session RX subscription, decode, write to device."""
        sub = self._rx_sub
        if sub is None:  # pragma: no cover — task is created after subscribe_rx
            return
        try:
            async for packet in sub:
                if not self._running:
                    break
                if packet is None:
                    self._rx_drops += 1
                    if self._rx_drops <= 3:
                        logger.debug(
                            "%s: None packet (gap) #%d", self._label, self._rx_drops
                        )
                    playback = self._playback_stream
                    if playback and playback.running:
                        await playback.write(self._silence_bytes)
                    continue

                opus_data = getattr(packet, "data", None)
                if opus_data is None:
                    continue

                try:
                    if self._is_opus:
                        pcm_data = self._decoder.decode(
                            opus_data, self._samples_per_frame
                        )
                    else:
                        pcm_data = opus_data
                    now = time.monotonic()
                    if self._last_rx_time > 0:
                        delta = now - self._last_rx_time
                        self._rx_latency_samples.append(delta)
                        if len(self._rx_latency_samples) > 100:
                            self._rx_latency_samples.pop(0)
                    self._last_rx_time = now
                    out_data = pcm_data
                    if self._input_channels == 2:
                        out_data = _downmix_stereo_to_mono(out_data)
                    out_data = _apply_pcm_gain_db(out_data, self._output_gain_db)
                    self._rx_frames += 1
                    self._last_rx_level_dbfs = _rms_dbfs(out_data)
                    if self._rx_frames % 50 == 0:
                        self._emit_metrics()
                    keyed = self._tx_enabled and await self._tx_gate_keyed()
                    if keyed:
                        # Keyed while TX is armed (MOR-4935): received audio
                        # written now would be captured back and put on the
                        # air — write silence of the same length instead.
                        # The level above still describes what the radio
                        # sent.
                        out_data = b"\x00" * len(out_data)
                    playback = self._playback_stream
                    if playback and playback.running:
                        await playback.write(out_data)
                        if not keyed and self._tx_gate is not None and self._tx_enabled:
                            # Real received audio entered the cable while a
                            # TX gate exists (MOR-4935 rework): arm the edge
                            # even when no captured frame was ever evaluated
                            # while the gate was closed.
                            self._tx_gate_was_closed = True
                except OSError:
                    raise  # device-level error → outer handler → reconnect
                except Exception as exc:
                    self._rx_drops += 1
                    if self._rx_drops <= 5 or self._rx_drops % 1000 == 0:
                        logger.warning(
                            "%s: decode error #%d: %s (data=%d bytes)",
                            self._label,
                            self._rx_drops,
                            exc,
                            len(opus_data),
                        )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.error("%s: RX loop error", self._label, exc_info=True)
            self._on_stream_error(exc)

    async def _tx_loop(self) -> None:
        """Read captured audio from TX queue and push to the radio."""
        silence_threshold = 10  # ~-70dB for int16

        try:
            while self._running:
                # Check TX capture stream health periodically. In the same-device
                # duplex case (MOR-531) the capture rides the single duplex
                # stream; otherwise it is the dedicated capture stream.
                capture = self._duplex_stream or self._tx_stream
                if capture is not None and not capture.running:
                    raise OSError("TX capture stream stopped unexpectedly")

                try:
                    async with asyncio.timeout(1.0):
                        pcm_bytes = await self._tx_queue.get()
                except asyncio.TimeoutError:
                    continue

                if await self._tx_gate_is_closed():
                    self._tx_gate_suppressed += 1
                    continue
                if self._tx_gate_was_closed:
                    # Closed-to-open edge (MOR-4935): the cable may hold
                    # received audio written before the key — drop what is
                    # queued for playback and what was captured while
                    # closed, then drop the first 0.30 s of captured AUDIO
                    # after the edge however late it is processed (a byte
                    # budget, not wall clock, so an event-loop stall cannot
                    # reopen the guard early). Runs even when the radio
                    # sends no receive packets while transmitting.
                    self._drop_queued_tx()
                    playback = self._playback_stream
                    discard = getattr(playback, "discard_queued", None)
                    if discard is not None:
                        try:
                            await discard()
                        except Exception:
                            logger.debug(
                                "%s: playback discard_queued failed at gate edge",
                                self._label,
                                exc_info=True,
                            )
                    self._tx_gate_was_closed = False
                    self._tx_gate_echo_budget_bytes = self._tx_echo_tail_budget_bytes()
                if self._tx_gate_echo_budget_bytes > 0:
                    self._tx_gate_echo_budget_bytes -= len(pcm_bytes)
                    continue

                pcm_bytes = _apply_pcm_gain_db(pcm_bytes, self._input_gain_db)
                samples = _pcm16le_samples(pcm_bytes)
                peak = max((abs(sample) for sample in samples), default=0)
                if peak < silence_threshold:
                    self._tx_silence_suppressed += 1
                    continue

                now = time.monotonic()
                if self._last_tx_time > 0:
                    delta = now - self._last_tx_time
                    self._tx_latency_samples.append(delta)
                    if len(self._tx_latency_samples) > 100:
                        self._tx_latency_samples.pop(0)
                self._last_tx_time = now
                self._tx_frames += 1
                self._last_tx_level_dbfs = _rms_dbfs(pcm_bytes)

                if self._tx_frames <= 3 or self._tx_frames % 1000 == 0:
                    logger.info(
                        "%s: TX frame #%d, %d bytes, peak=%d",
                        self._label,
                        self._tx_frames,
                        len(pcm_bytes),
                        peak,
                    )

                try:
                    lease = self._tx_lease
                    if lease is not None:
                        # Session-managed TX lease (MOR-577); only acquired
                        # when the negotiated TX codec is raw PCM — see the
                        # guard in _setup_streams.
                        await lease.push(pcm_bytes)
                    else:
                        await cast("AudioCapable", self._radio).push_audio_tx_pcm(
                            pcm_bytes
                        )
                except (RuntimeError, NotImplementedError) as exc:
                    # The radio cannot accept PCM TX frames (TX path not armed).
                    # Degrade to RX-only and stop the loop instead of rejecting
                    # — and logging — every captured frame (MOR-242).
                    self._tx_enabled = False
                    logger.warning(
                        "%s: radio rejected TX frame (%s); switching to RX-only",
                        self._label,
                        exc,
                    )
                    return
                except Exception:
                    if self._tx_frames <= 5:
                        logger.warning("%s: TX push error", self._label, exc_info=True)
                    else:
                        logger.debug("%s: TX push error", self._label, exc_info=True)

        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.error("%s: TX loop error", self._label, exc_info=True)
            self._on_stream_error(exc)
