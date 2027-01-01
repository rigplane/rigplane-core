"""Audio WebSocket handlers — broadcaster + per-client handler."""

from __future__ import annotations
from ...runtime.controller_authority import (
    ControllerAuthority,
    ControllerError,
    ControllerTicket,
)

import asyncio
import contextlib
import inspect
import logging
import math
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Literal,
    NotRequired,
    Protocol,
    TypedDict,
    cast,
    runtime_checkable,
)

from rigplane.audio._codecs import decode_ulaw_to_pcm16
from rigplane.audio.backend import (
    AudioBusyFacts,
    AudioLibraryMissingError,
    TxOutputHealth,
)
from rigplane.audio._transcoder import PcmOpusTranscoder, create_pcm_opus_transcoder
from ...audio import route as audio_route
from ...audio.bus import STAGE_RX_POST_DSP
from ...audio.lan_stream import _opus_timing
from ...audio.media_clock import MediaSpan
from ...audio.media_wire import encode_timed_rx_frame
from ...audio.session import AudioSession, RxSubscription
from ...audio._usb_pairing import AudioCandidate, AudioCandidateList
from ...audio.usb_driver import (
    AudioAlreadyStartedError,
    AudioStartFailureDetail,
    AudioStartFailureReason,
    audio_candidate_name_class,
    audio_start_failure_access_code,
    audio_start_failure_holder,
    audio_start_failure_reason,
    classify_audio_start_failure,
)
from ...core.acquisition_scheduler import derive_active_receiver_value
from ...core.radio_protocol import serial_identity_hold
from ...core.state_pipeline_contracts import FieldPath
from ...core.state_store import FreshnessState, StateStore
from ...dsp.tap_registry import TapHandle, TapRegistry
from ...env_config import (
    get_audio_broadcaster_high_watermark,
)
from ...profiles import RadioProfile, is_digital_mode_name
from ...runtime.managed_tx_state import ManagedTxIntentKind
from ..channel_attach import AudioStartHook  # noqa: TID251
from ...types import AudioCodec
from ..api_contract import (  # noqa: TID251
    AudioBusyFactsRecord,
    AudioBusyHolderRecord,
    AudioBusyOsErrorRecord,
    AudioCandidatesRecord,
    AudioCandidateSummaryRecord,
    AudioDeviceCandidateRecord,
    AudioReceiveFailureRecord,
    AudioReceiveRecord,
    parse_audio_tx_source,
)
from ...runtime.computer_sound_data import VOICE_MODES
from ..protocol import (  # noqa: TID251
    AUDIO_CODEC_OPUS,
    AUDIO_CODEC_PCM16,
    AUDIO_HEADER_SIZE,
    MSG_TYPE_AUDIO_RX,
    MSG_TYPE_AUDIO_TX,
    decode_json,
    encode_audio_frame,
    encode_json,
)
from ..runtime_helpers import (  # noqa: TID251
    primary_receiver_snapshot_ids,
    runtime_capabilities,
)
from ..transport import Connection, MediaBudget  # noqa: TID251
from ...ws import WS_OP_BINARY, WS_OP_TEXT  # noqa: TID251

if TYPE_CHECKING:
    import numpy as np

    from ...audio.session import TxLease
    from ...diagnostics.contributor import TxInputFacts, TxStreamFacts
    from ...dsp.pipeline import DSPPipeline
    from ...radio_protocol import Radio
    from ...runtime.managed_tx_authority import ManagedTxAuthority

from ...capabilities import CAP_AUDIO, CAP_LAN_DUAL_RX_AUDIO_ROUTING
from ...capabilities import CAP_MOD_INPUT_ROUTING, CAP_TX

__all__ = [
    "AudioBroadcaster",
    "AudioHandler",
    "AudioRxFormat",
    "AudioTxFormat",
    "ConfigurableListeningPipelineFactory",
    "ListeningPipeline",
    "ListeningPipelineFactory",
    "RxNoiseSuppressionRequest",
    "RxNoiseSuppressionStatus",
    "RxPcmTapSource",
    "VoiceDemodStatus",
    "VoiceDemodulator",
    "VoiceDemodulatorFactory",
    "audio_tx_format_message",
    "parse_rx_noise_suppression_request",
    "parse_rx_digital_voice_request",
    "parse_tx_input_facts",
    "rx_noise_suppression_status",
]

logger = logging.getLogger(__name__)

_MAIN_DCD_PATHS = tuple(
    FieldPath.receiver(receiver, "operator_toggles", "dcd")
    for receiver in ("main", "0")
)
_MAIN_MODE_PATHS = tuple(
    FieldPath.active(receiver, "freq_mode", "mode") for receiver in ("main", "0")
)
_DUAL_WATCH_PATH = FieldPath.global_("tx_state", "dual_watch")
LISTENING_VOICE_MODES = VOICE_MODES | {"AM-N", "FM-N"}
_LISTENING_RECEIVER_IDS = {
    "MAIN": primary_receiver_snapshot_ids(),
    "SUB": ("1", "sub"),
}

_PLAYBACK_COUNTERS = {
    "receivedFrames",
    "validFrames",
    "decodedFrames",
    "scheduledFrames",
    "suspendedDrops",
}
_PLAYBACK_KEYS = _PLAYBACK_COUNTERS | {
    "schemaVersion",
    "contextState",
    "sampleRate",
    "pcmPeak",
    "resumeOutcome",
    "lastResumeError",
}
_RESUME_ERROR_NAMES = {
    "NotAllowedError",
    "InvalidStateError",
    "NotSupportedError",
    "AbortError",
    "SecurityError",
    "UnknownError",
}


_CAPTURE_ERROR_NAMES = frozenset(
    {
        "NotAllowedError",
        "NotFoundError",
        "NotReadableError",
        "OverconstrainedError",
        "AbortError",
        "SecurityError",
        "InvalidStateError",
        "TypeError",
        "unknown",
    }
)

# Consecutive TX frames dropped at the codec/push boundary before the
# operator's session gets its one-per-transmission toast (MOR-4602). At
# the nominal browser cadence (~50 frames/s) this is a few hundred
# milliseconds of dead carrier; a single lost frame never toasts.
TX_DROP_NOTIFY_AFTER = 10

# The plain no-frames toast text (MOR-4602). The catalog's
# ``core.toast.txAudioNoFrames`` is its localized form.
_TX_NO_FRAMES_MESSAGE = "TX stopped with no audio frames received from the browser"

# Digital-voice status sampling floor (MOR-3139): the ``digitalVoice``
# state object is pushed when it changes, at most twice a second.
_DIGITAL_VOICE_STATUS_INTERVAL_S = 0.5


class AudioTxFormat(TypedDict):
    """The ``audio_tx_format`` ack payload (MOR-1791) as ONE typed
    producer output: the handler sends it, and the api-channel golden
    documents commit the same bytes (key order is the wire order —
    :func:`audio_tx_format_message` builds it, nothing else)."""

    type: Literal["audio_tx_format"]
    codec: Literal["opus", "pcm16"]
    opus_decode: bool
    sample_rate: int


def audio_tx_format_message(opus_decode: bool, sample_rate: int) -> AudioTxFormat:
    """Build the ``audio_tx_format`` ack payload.

    ``opus_decode`` is whether this server can decode a browser Opus TX
    frame at all; ``codec`` restates it as the codec the client should
    send (Opus when decodable, else its existing PCM16 capture path).
    """
    return AudioTxFormat(
        type="audio_tx_format",
        codec="opus" if opus_decode else "pcm16",
        opus_decode=opus_decode,
        sample_rate=sample_rate,
    )


# Additive wire values. Receivers should tolerate new reasons.
RxNoiseSuppressionError = Literal[
    "unavailable",
    "provider_error",
    "codec_unsupported",
    "sample_rate_unsupported",
    "voice_mode_required",
]
ListeningFocus = Literal["main", "sub", "both"]


@dataclass(frozen=True)
class ListeningSettings:
    strength: int = 100
    pause_suppression: int = 0


class RxNoiseSuppressionRequest(TypedDict):
    """The listening opt-in and settings parsed from RX audio controls."""

    rx_noise_suppression: bool
    settings: NotRequired[ListeningSettings]


class RxNoiseSuppressionStatus(TypedDict):
    """The ``rx_noise_suppression`` acknowledgement nested in ``audio_format``.

    ``supported`` reports whether a listening-pipeline provider is
    configured; ``applied`` whether this client's RX stream currently owns
    live pipelines; ``error`` is the closed set
    :data:`RxNoiseSuppressionError` or ``None``."""

    supported: bool
    applied: bool
    error: RxNoiseSuppressionError | None


class AudioRxFormat(TypedDict):
    """The ``audio_format`` ack payload (MOR-584 + listening opt-in) as ONE
    typed producer output — the RX twin of :class:`AudioTxFormat`."""

    codec: Literal["opus", "pcm16"]
    sample_rate: int
    channels: int
    frame_ms: int
    rx_noise_suppression: RxNoiseSuppressionStatus


def parse_rx_noise_suppression_request(
    msg: dict[str, Any],
) -> RxNoiseSuppressionRequest | None:
    """Parse known fields and ignore additive settings from newer clients."""
    value = msg.get("rx_noise_suppression", False)
    if not isinstance(value, bool):
        return None
    request = RxNoiseSuppressionRequest(rx_noise_suppression=value)
    if "rx_noise_suppression_settings" in msg:
        settings = msg["rx_noise_suppression_settings"]
        if not isinstance(settings, dict):
            return None
        strength = settings.get("strength", 100)
        pause_suppression = settings.get("pause_suppression", 0)
        if (
            type(strength) is not int
            or not 0 <= strength <= 100
            or type(pause_suppression) is not int
            or not 0 <= pause_suppression <= 100
        ):
            return None
        request["settings"] = ListeningSettings(strength, pause_suppression)
    return request


def rx_noise_suppression_status(
    *, supported: bool, applied: bool, error: RxNoiseSuppressionError | None
) -> RxNoiseSuppressionStatus:
    """Build the ``rx_noise_suppression`` acknowledgement object."""
    return RxNoiseSuppressionStatus(supported=supported, applied=applied, error=error)


def _parse_listening_focus(msg: dict[str, Any]) -> ListeningFocus | None:
    focus = msg.get("focus")
    if focus in ("main", "sub", "both"):
        return cast(ListeningFocus, focus)
    return None


def audio_candidate_record(candidate: AudioCandidate) -> AudioDeviceCandidateRecord:
    """The one :class:`AudioCandidate` → wire-record mapper (MOR-3883).

    Serves both the ``audioReceive`` failure offer (MOR-4119) and the
    on-demand ``GET /api/v1/audio/candidates`` list.
    """
    return {
        "stableId": candidate.stable_id,
        "displayName": candidate.display_name,
        "direction": candidate.direction,
        "hostApi": candidate.hostapi,
        "portAudioIndex": candidate.portaudio_index,
        "nearRadio": candidate.near_radio,
    }


def audio_candidate_summary(candidate: AudioCandidate) -> AudioCandidateSummaryRecord:
    """The one :class:`AudioCandidate` → support-safe summary mapper (MOR-5389).

    Describes a listed device for the ``audioReceive`` failure ``detail``
    without its stable id, name or path: those identify a machine.
    """
    return {
        "direction": candidate.direction,
        "hostApi": candidate.hostapi,
        "nearRadio": candidate.near_radio,
        "nameClass": audio_candidate_name_class(candidate.display_name),
    }


def audio_busy_facts_record(facts: AudioBusyFacts) -> AudioBusyFactsRecord:
    """The one :class:`AudioBusyFacts` → wire-record mapper (MOR-5628).

    What an in-use refusal saw, merged into the ``audioReceive`` failure
    ``detail``: the endpoint that was opened, the modes, the raw error when
    the refusal carried one, and who holds the endpoint. Unlike the candidate
    summary, ``endpoint.name`` carries the device name on purpose: the Pro
    app shows it to the user (``api_contract``:
    ``AudioStartFailureDetailRecord``).
    """
    holder: AudioBusyHolderRecord = {"holderClass": facts.holder.holder_class}
    if facts.holder.exe:
        holder["exe"] = facts.holder.exe
    if facts.holder.pid is not None:
        holder["pid"] = facts.holder.pid
    record: AudioBusyFactsRecord = {
        "endpoint": {
            "name": facts.endpoint_name,
            "portAudioIndex": facts.endpoint_index,
        },
        "mode": {
            "requested": facts.requested_mode,
            "failed": facts.failed_mode,
        },
        "holderInfo": holder,
    }
    if facts.os_error is not None:
        os_error: AudioBusyOsErrorRecord = {"code": facts.os_error.code}
        if facts.os_error.text:
            os_error["text"] = facts.os_error.text
        record["osError"] = os_error
    return record


# Failure categories for which the OS is not asked what it lists after an RX
# start failed (MOR-5389): without the audio library there is nothing to
# list, and after an open ran out of its time bound the same audio stack
# would only be asked to answer again.
_CANDIDATES_NOT_LISTED = frozenset({"audio_library_missing", "open_timeout"})


def _bounded_audio_stats(message: dict[str, Any]) -> dict[str, Any]:
    stats: dict[str, Any] = {}
    category = message.get("microphoneCaptureError")
    if isinstance(category, str) and category in _CAPTURE_ERROR_NAMES:
        stats["microphoneCaptureError"] = category
    # MOR-4740: "frames arrive, playback silent" episode flag. Strict bool
    # only; absence (legacy clients) and any other type are tolerated.
    silent = message.get("rxSilentWhileFed")
    if type(silent) is bool:
        stats["rxSilentWhileFed"] = silent
    for key, maximum in (
        ("underruns", 0xFFFFFFFF),
        ("dropped_frames", 0xFFFFFFFF),
        ("buffer_depth_ms", 60000),
    ):
        value = message.get(key)
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and 0 <= value <= maximum
            and math.isfinite(value)
        ):
            stats[key] = value
    playback = message.get("playback")
    if not isinstance(playback, dict) or set(playback) != _PLAYBACK_KEYS:
        return stats
    if type(playback["schemaVersion"]) is not int or playback["schemaVersion"] != 1:
        return stats
    for key in _PLAYBACK_COUNTERS:
        if type(playback[key]) is not int or not 0 <= playback[key] <= 0xFFFFFFFF:
            return stats
    if playback["contextState"] not in (
        "unavailable",
        "running",
        "suspended",
        "closed",
        "interrupted",
        "unknown",
    ):
        return stats
    if playback["resumeOutcome"] not in (
        "not_attempted",
        "pending",
        "resolved",
        "rejected",
    ):
        return stats
    rate = playback["sampleRate"]
    if rate is not None and (
        not isinstance(rate, (int, float))
        or isinstance(rate, bool)
        or not 0 < rate <= 384000
        or not math.isfinite(rate)
    ):
        return stats
    peak = playback["pcmPeak"]
    if peak is not None and (type(peak) is not int or not 0 <= peak <= 100):
        return stats
    error = playback["lastResumeError"]
    if error is not None and (
        not isinstance(error, str) or error not in _RESUME_ERROR_NAMES
    ):
        return stats
    if (playback["resumeOutcome"] == "rejected") != (error is not None):
        return stats
    stats["playback"] = dict(playback)
    return stats


# Bounds of the ``audio_tx_input`` uplink (MOR-5829). Its facts reach a
# toast and a log line, so every string is cut and cleared of control
# characters (a label holding a newline would forge a log line), and a
# number outside its bound reads as not reported.
_TX_INPUT_TEXT_MAX = 128
_TX_INPUT_RATE_MAX = 384000
_TX_INPUT_CHANNELS_MAX = 64


def _tx_input_text(value: Any, maximum: int) -> str | None:
    """One bounded, control-free string fact; ``None`` when unusable.

    Whitespace controls (a newline) become a space so the words around them
    stay apart; every other control or format character is dropped.
    """
    if not isinstance(value, str):
        return None
    text = "".join(" " if c.isspace() else c if c.isprintable() else "" for c in value)
    return " ".join(text.split())[:maximum] or None


def _tx_input_count(value: Any, maximum: int) -> int | None:
    """One positive integer fact below ``maximum``; ``None`` when unusable."""
    if type(value) is not int or not 0 < value <= maximum:
        return None
    return value


def parse_tx_input_facts(msg: Mapping[str, Any]) -> TxInputFacts | None:
    """Parse the ``audio_tx_input`` uplink (MOR-5829).

    Tolerant like ``_bounded_audio_stats``: unknown fields are ignored, and
    a field that is absent or malformed reads as not reported. ``None`` when
    no fact survived, which leaves the caller with the plain no-frames
    message — the same as a client that never sends the uplink.
    """
    facts: TxInputFacts = {
        "label": _tx_input_text(msg.get("label"), _TX_INPUT_TEXT_MAX) or "",
        "device_id": _tx_input_text(msg.get("device_id"), _TX_INPUT_TEXT_MAX),
        "sample_rate": _tx_input_count(msg.get("sample_rate"), _TX_INPUT_RATE_MAX),
        "channels": _tx_input_count(msg.get("channels"), _TX_INPUT_CHANNELS_MAX),
        "context_state": _tx_input_text(msg.get("context_state"), _TX_INPUT_TEXT_MAX),
    }
    return facts if any(facts.values()) else None


_TX_CLEANUP_STOP_TIMEOUT_SECONDS = 2.0
_PCM_TAP_CODECS = frozenset(
    {
        AudioCodec.PCM_1CH_16BIT,
        AudioCodec.PCM_2CH_16BIT,
        AudioCodec.ULAW_1CH,
        AudioCodec.ULAW_2CH,
    }
)

# Adaptive egress codec controller windows (MOR-588, ADR §3.6).
# Degradation must be SUSTAINED for DEGRADE_WINDOW_S before PCM16→Opus
# engages; Opus→PCM16 requires a fully clean CLEAN_WINDOW_S; DWELL_S is
# the minimum hold after ANY switch (anti-flap). Per-instance copies on
# the broadcaster make them injectable for deterministic tests.
DEGRADE_WINDOW_S = 3.0
CLEAN_WINDOW_S = 30.0
DWELL_S = 10.0
DEGRADE_UNDERRUN_THRESHOLD = 3
DEGRADE_QUEUE_DROP_THRESHOLD = 5

# Fixed Opus egress frame duration (MOR-596).  Radio RX packets are not
# Opus-frame-aligned (IC-7610 LAN @48k stereo ≈1280 B ≈6.67 ms), while
# ``PcmOpusTranscoder`` accepts exactly one fixed frame per encode call —
# per-client PCM is therefore reframed into exact 20 ms frames before encode.
OPUS_EGRESS_FRAME_MS = 20

# Tells a client that the station process restarted (MOR-6858).
_RX_TIMELINE_INCARNATION = secrets.randbits(32)


@dataclass
class _AdaptiveEgressState:
    """Per-client adaptive egress controller state (MOR-588, ADR §3.6).

    Exists ONLY for browser WS clients that declared Opus decode
    capability (``preferred_rx_codec=opus``) on an adaptive-enabled
    broadcaster. The initial codec is always PCM16 — Opus is never the
    initial codec and engages only on sustained link degradation.
    """

    codec: int = AUDIO_CODEC_PCM16
    # time.monotonic() of the last codec switch (dwell anchor); None
    # until the first switch.
    last_switch: float | None = None
    # Start of the current continuous degradation episode; reset when
    # evidence stops for longer than the degrade window.
    degrade_since: float | None = None
    # Most recent degradation evidence (clean-window anchor).
    last_evidence: float | None = None
    # High-water marks of the cumulative MOR-585 counters; a counter
    # rising past its mark is one unit of degradation evidence.
    seen_underruns: int = 0
    seen_queue_drops: int = 0
    # Rolling degradation evidence samples: (monotonic time,
    # underrun delta, ws_queue_drops delta).
    degrade_samples: list[tuple[float, int, int]] = field(default_factory=list)
    degrade_threshold_met: bool = False


@dataclass(frozen=True, slots=True)
class RxPcmTapSource:
    """Validated source format for the broadcaster's decoded-PCM tap."""

    codec: AudioCodec
    sample_rate: int


@dataclass(frozen=True, slots=True)
class BrowserTxAudioFacts:
    available: bool
    route: str | None
    required_mod_input_source: int | None
    codec: AudioCodec | None = None
    path: str | None = None
    lifecycle: tuple[Any, ...] | None = None


def _count_or_na(value: int | float | None) -> str:
    """A count for the TX stop line, or ``n/a`` when it was not measured."""
    return "n/a" if value is None else str(value)


# One reading of the station's TX output underruns: ``(stream instance,
# events, audio ms, live)``.
_TxOutputReading = tuple[int, int, float, bool]

# The readings of one poll, oldest first.
_TxOutputReadings = tuple[_TxOutputReading, ...]


@dataclass
class _TxOutputUnderruns:
    """The station's TX output underruns over one transmission (MOR-5849).

    The underrun counters belong to the stream that carries TX, and that
    stream is not the transmission's to control: a TX-only session opens
    it on the first push, another handler's last RX listener leaving
    closes it before the transmission ends, and the driver can replace it
    midway — each new instance counting from zero. So the counters are
    read as often as the handler runs (every frame, before an RX
    teardown, at the end), each reading is placed against the instance it
    came from, and the transmission's total is the sum of per-instance
    deltas. A reading is final when its stream was torn down (``live`` is
    ``False``), and the driver keeps handing it out with the readings
    that follow, so a teardown ordered against the reads still leaves the
    stream's last underruns with the transmission.

    An instance counts from its reading at TX start when it was there
    then, and from zero when it appeared inside the transmission, so its
    whole life is the transmission's. When the TX start read told nothing
    (``None``), the first read that does is the baseline instead: what a
    stream underran before it is not charged to a transmission that could
    not see it. ``None`` when no TX-carrying stream ran inside the
    transmission — a stream torn down before it began is not measured.
    """

    # Per instance: the reading it counts from, and its latest reading.
    _first: dict[int, tuple[int, float]] = field(default_factory=dict)
    _last: dict[int, tuple[int, float]] = field(default_factory=dict)
    # The TX start read told nothing: the next read is the baseline.
    _awaiting_start: bool = False
    _measured: bool = False

    def reset(self, start: _TxOutputReadings | None) -> None:
        """Begin a transmission with the readings taken at TX start.

        Each instance in them counts from its reading there. With no
        stream then (empty), every stream seen later opened inside the
        transmission and counts from zero. With ``None`` the read told
        nothing, and the first read that does takes this place.
        """
        self._first = {}
        self._last = {}
        self._awaiting_start = start is None
        self._measured = False
        if start is not None:
            self._place(start, at_start=True)

    def observe(self, readings: _TxOutputReadings | None) -> None:
        """Place the readings of one poll; ``None`` (unreadable) keeps
        the latest ones."""
        if readings is None:
            return
        self._place(readings, at_start=self._awaiting_start)
        self._awaiting_start = False

    def total(self) -> tuple[int, float] | None:
        """The transmission's underruns ``(events, audio ms)``."""
        if not self._measured:
            return None
        events = 0
        audio_ms = 0.0
        for instance, first in self._first.items():
            last = self._last[instance]
            events += max(0, last[0] - first[0])
            audio_ms += max(0.0, last[1] - first[1])
        return events, round(audio_ms, 3)

    def _place(self, readings: _TxOutputReadings, *, at_start: bool) -> None:
        for instance, events, audio_ms, live in readings:
            if instance in self._first:
                last = self._last[instance]
                self._last[instance] = (
                    max(last[0], events),
                    max(last[1], audio_ms),
                )
            else:
                self._first[instance] = (events, audio_ms) if at_start else (0, 0.0)
                self._last[instance] = (events, audio_ms)
            # A live stream, or one that opened inside the transmission,
            # carried TX while it was measured.
            if live or not at_start:
                self._measured = True


# Frames a late TX frame may trail the newest one and still fill its place
# in the browser's sequence (MOR-5849). The WebRTC audio channel is
# unordered (``channel_attach.DATA_CHANNELS``), so a frame can arrive
# behind a newer one. A number the sequence skips waits for this many
# newer frames before it counts as a gap; it is one second at the
# browser's 20 ms frames.
TX_SEQ_REORDER_WINDOW = 50


@dataclass
class _TxFrameSequence:
    """Places the browser's 16-bit frame sequence inside one transmission
    (MOR-5849).

    The sequence wraps like the browser's counter. A frame at or behind
    the highest number seen is a reorder or a repeat: it fills a number
    the sequence skipped a moment ago, or it is behind one that was never
    skipped or already given up. Either way it counts once as reordered
    or duplicate, and never as a gap. A frame ahead moves the highest and
    leaves the numbers it skipped outstanding: one filled within
    :data:`TX_SEQ_REORDER_WINDOW` newer frames was only late, one the
    window passed is a gap.

    Numbering restarts only at a capture boundary, which is the
    ``audio_start`` that begins a transmission (:meth:`reset`); nothing
    in the numbers themselves is read as a restart.
    """

    highest: int | None = None
    gaps: int = 0
    reordered_or_duplicate: int = 0
    _outstanding: set[int] = field(default_factory=set)

    def reset(self) -> None:
        """Begin at the capture boundary: the next frame is the first."""
        self.highest = None
        self.gaps = 0
        self.reordered_or_duplicate = 0
        self._outstanding = set()

    def place(self, seq: int) -> None:
        """Place one received frame's sequence number."""
        highest = self.highest
        if highest is None:
            self.highest = seq
            return
        steps = (seq - highest) & 0xFFFF
        if steps == 0 or steps > 0x8000:
            self._outstanding.discard(seq)
            self.reordered_or_duplicate += 1
            return
        skipped = steps - 1
        self.highest = seq
        if skipped:
            # The newest of the skipped numbers wait; the rest are already
            # past the window and count now.
            waiting = min(skipped, TX_SEQ_REORDER_WINDOW)
            for offset in range(waiting):
                self._outstanding.add((seq - 1 - offset) & 0xFFFF)
            self.gaps += skipped - waiting
        if self._outstanding:
            self._give_up(seq)

    def finish(self) -> None:
        """The transmission ended: no frame fills an outstanding number."""
        self.gaps += len(self._outstanding)
        self._outstanding = set()

    def _give_up(self, highest: int) -> None:
        spent = {
            seq
            for seq in self._outstanding
            if (highest - seq) & 0xFFFF > TX_SEQ_REORDER_WINDOW
        }
        self.gaps += len(spent)
        self._outstanding -= spent


def _tx_codec_for_radio(radio: object) -> AudioCodec | None:
    codec = getattr(radio, "audio_tx_codec", None)
    if codec is None:
        codec = getattr(getattr(radio, "audio_stream_contract", None), "tx_codec", None)
    if codec is None:
        codec = getattr(radio, "audio_codec", None)
    supported = (AudioCodec.PCM_1CH_16BIT, AudioCodec.OPUS_1CH)
    return codec if isinstance(codec, AudioCodec) and codec in supported else None


def _concrete_async_method(owner: object, name: str, method: object) -> Any | None:
    if not callable(method) or not asyncio.iscoroutinefunction(method):
        return None
    if name in getattr(owner, "__dict__", {}):
        return None
    base = next((cls for cls in type(owner).__mro__ if name in cls.__dict__), None)
    if (
        base is None
        or getattr(base, "_is_protocol", False)
        or getattr(base.__dict__[name], "__isabstractmethod__", False)
    ):
        return None
    if getattr(method, "__self__", None) is not owner:
        return None
    args = (b"",) if "push" in name else ("web",) if name == "acquire_tx" else ()
    kwargs = {"sample_rate": 48_000} if name == "start_audio_tx_pcm" else {}
    try:
        inspect.signature(method).bind(*args, **kwargs)
    except (TypeError, ValueError):
        return None
    return method


def _lifecycle(
    owner: object, names: tuple[str, ...]
) -> tuple[tuple[Any, ...] | None, bool]:
    raw = tuple(getattr(owner, name, None) for name in names)
    methods = tuple(
        _concrete_async_method(owner, name, method)
        for name, method in zip(names, raw, strict=True)
    )
    return (methods if all(methods) else None), any(item is not None for item in raw)


def _tx_path(radio: object, codec: AudioCodec) -> tuple[str, tuple[Any, ...]] | None:
    neutral, has_neutral = _lifecycle(radio, ("start_tx", "push_tx", "stop_tx"))
    session = getattr(radio, "audio_session", None)
    if session is not None:
        acquire_raw = getattr(session, "acquire_tx", None)
        acquire = _concrete_async_method(session, "acquire_tx", acquire_raw)
        return ("session", (acquire, *neutral[1:])) if acquire and neutral else None
    if has_neutral:
        return ("neutral", neutral) if neutral is not None else None
    suffix = "pcm" if codec == AudioCodec.PCM_1CH_16BIT else "opus"
    lifecycle, _ = _lifecycle(
        radio, tuple(f"{op}_audio_tx_{suffix}" for op in ("start", "push", "stop"))
    )
    return (suffix, lifecycle) if lifecycle is not None else None


def browser_tx_audio_facts(radio: "Radio | None") -> BrowserTxAudioFacts:
    """Resolve the exact fail-closed structural snapshot for HTTP and audio WS."""
    unavailable = BrowserTxAudioFacts(False, None, None)
    caps = runtime_capabilities(radio)
    if radio is None or not {CAP_AUDIO, CAP_TX}.issubset(caps):
        return unavailable
    try:
        codec = _tx_codec_for_radio(radio)
        if codec is None:
            return unavailable
        if (path := _tx_path(radio, codec)) is None:
            return BrowserTxAudioFacts(False, None, None, codec)
        route = audio_route.resolve_audio_route(radio)
        source, policy = route.tx_audio_source, route.data_mode_policy
        if (source, policy) not in {
            (audio_route.TxAudioSource.LAN, audio_route.DataModePolicy.DATA2_LAN),
            (audio_route.TxAudioSource.LAN, audio_route.DataModePolicy.DATA1_LAN),
            (audio_route.TxAudioSource.LAN, audio_route.DataModePolicy.LEGACY),
            (audio_route.TxAudioSource.USB, audio_route.DataModePolicy.DATA1_USB),
            (audio_route.TxAudioSource.ACC, audio_route.DataModePolicy.LEGACY),
        }:
            return unavailable
        required = (
            audio_route.network_mod_input_source(getattr(radio, "profile", None))
            if source is audio_route.TxAudioSource.LAN and CAP_MOD_INPUT_ROUTING in caps
            else None
        )
        if required is not None and (
            source is not audio_route.TxAudioSource.LAN
            or not isinstance(required, int)
            or isinstance(required, bool)
            or not 0 <= required <= 9_007_199_254_740_991
        ):
            return unavailable
        return BrowserTxAudioFacts(
            True, source.value, required, codec, path[0], path[1]
        )
    except Exception:
        return unavailable


def _is_benign_tx_restart(exc: RuntimeError) -> bool:
    """True when TX start failed only because the stream is already open.

    The Icom LAN stream and the USB driver raise
    :class:`~rigplane.audio.usb_driver.AudioAlreadyStartedError` (a
    ``RuntimeError`` subclass, MOR-563), meaning the poller (or a prior
    client) already opened TX and the handler can simply reuse it —
    re-raising would close the audio WebSocket (MOR-541 review note,
    MOR-544). The substring fallback covers not-yet-migrated raisers that
    still signal the same condition with a bare ``RuntimeError``.
    """
    if isinstance(exc, AudioAlreadyStartedError):
        return True
    text = str(exc).lower()
    return "already transmitting" in text or "already started" in text


TX_DEVICE_REFUSAL_PREFIX = "audio_start: TX audio failed to start: "


def tx_device_refusal(exc: BaseException) -> dict[str, str] | None:
    """The error frame for a TX start refused for want of its own device.

    MOR-6241: a USB radio's transmit start needs only its playback device.
    When the device selection refused that direction alone — decided by
    type, ``classify_audio_start_failure(exc).missing_direction == "tx"``,
    never by text — the refusal is told to the client and the socket stays
    open, so the same client's receive goes on. ``message`` carries the
    publishable category and ``reason`` the typed detail reason behind it;
    no exception text, so no device name. ``None`` for every other failure.
    """
    detail = classify_audio_start_failure(exc)
    if detail.missing_direction != "tx":
        return None
    return {
        "type": "error",
        "message": TX_DEVICE_REFUSAL_PREFIX + detail.reason,
        "reason": detail.detail_reason,
    }


RxOpusProfile = Literal["auto", "digital"]


def _rx_opus_profile(msg: dict[str, Any]) -> RxOpusProfile | None:
    # Older servers only see the explicitly requested PCM fallback.
    if msg.get("preferred_rx_codec") != "pcm16":
        return None
    profile = msg.get("rx_opus_profile")
    if profile == "auto":
        return "auto"
    if profile == "digital":
        return "digital"
    return None


def _rx_timeline_enabled(msg: dict[str, Any]) -> bool:
    """Whether the client asks for positions (MOR-6858): exactly the integer 1."""
    return type(msg.get("rx_timeline")) is int and msg.get("rx_timeline") == 1


def _parse_preferred_rx_codec(msg: dict[str, Any]) -> int | None:
    value = msg.get("preferred_rx_codec")
    if value in ("pcm16", "pcm", "raw"):
        return AUDIO_CODEC_PCM16
    if value == "opus":
        return AUDIO_CODEC_OPUS
    return None


def _parse_client_identity(msg: dict[str, Any]) -> str | None:
    """Stable per-browser token from an ``audio_start`` (MOR-924).

    Used for reconnect coalescing: a browser sends the same ``client_id``
    on every (re)subscribe so the broadcaster can drop its prior, now-stale
    subscription. Absent/blank/non-string is treated as "no identity" — old
    clients that never send one keep the pre-MOR-924 behavior unchanged.
    """
    value = msg.get("client_id")
    if isinstance(value, str) and value:
        return value
    return None


class _AudioPacketLike(Protocol):
    data: bytes
    concealed: bool
    span: MediaSpan | None


class _AudioSubscription(Protocol):
    async def start(self) -> None: ...

    def stop(self) -> None: ...

    def __aiter__(self) -> AsyncIterator[_AudioPacketLike | None]: ...


class _AudioBus(Protocol):
    def subscribe(self, name: str = "") -> _AudioSubscription: ...


class ListeningPipeline(Protocol):
    """Per-channel PCM processor. Providers may declare a sample-rate limit."""

    # One channel of normalized float PCM. Return one sample per input sample.
    def process(self, samples: np.ndarray, sample_rate: int) -> np.ndarray: ...

    def reset(self) -> None: ...

    def close(self) -> None: ...


@runtime_checkable
class _ListeningSampleRate(Protocol):
    @property
    def required_sample_rate(self) -> int | None: ...


ListeningPipelineFactory = Callable[[], ListeningPipeline]


class ConfigurableListeningPipelineFactory(Protocol):
    """A zero-argument factory that also accepts the two integer percentages."""

    supports_settings: Literal[True]

    def __call__(
        self, *, strength: int = 100, pause_suppression: int = 0
    ) -> ListeningPipeline: ...


def listening_settings_factory(
    factory: ListeningPipelineFactory | None,
) -> ConfigurableListeningPipelineFactory | None:
    if inspect.getattr_static(factory, "supports_settings", None) is True:
        return cast(ConfigurableListeningPipelineFactory, factory)
    return None


class VoiceDemodStatus(TypedDict):
    """What a voice demodulator reports about the decoded signal (MOR-3139).

    ``sync`` says a signal is being decoded now; ``snr_db`` carries the
    signal quality only while in sync; ``tune_hint`` is +1 when the signal
    sits above the dial, -1 when below, 0 when there is none;
    ``overloaded`` says this computer cannot decode in real time.
    """

    sync: bool
    snr_db: int | None
    tune_hint: int
    overloaded: bool


class VoiceDemodulator(Protocol):
    """One channel of radio sound in, the same number of decoded speech
    samples out (MOR-3139). Core owns the contract; the modem lives
    outside Core and matches it structurally."""

    # One channel of normalized float PCM. Return one sample per input
    # sample: decoded speech where there is signal, silence where not.
    def process(self, samples: np.ndarray, sample_rate: int) -> np.ndarray: ...

    def status(self) -> VoiceDemodStatus: ...

    def reset(self) -> None: ...

    def close(self) -> None: ...


VoiceDemodulatorFactory = Callable[[], VoiceDemodulator]


def parse_rx_digital_voice_request(msg: dict[str, Any]) -> bool:
    """Whether an ``audio_start`` asks for decoded speech (MOR-3139).

    Strictly opt-in: only a boolean ``true`` in ``rx_digital_voice``
    requests it. Unknown or non-boolean values are ignored, so an older
    client (or a newer field) keeps today's radio sound.
    """
    return msg.get("rx_digital_voice") is True


@dataclass
class _ClientListeningState:
    requested: bool = False
    settings: ListeningSettings = field(default_factory=ListeningSettings)
    focus: ListeningFocus = "both"
    voice_channels: tuple[int, ...] = ()
    pipelines: dict[int, ListeningPipeline] = field(default_factory=dict)
    error: RxNoiseSuppressionError | None = None


class AudioBroadcaster:
    """Single-instance RX audio broadcaster shared by all AudioHandler clients.

    Uses :class:`~rigplane.audio_bus.AudioBus` to subscribe to the radio-native
    RX stream.  Browser WebSocket clients may receive a consumer-specific
    transport codec, while PCM taps continue to see decoded radio audio.
    """

    HIGH_WATERMARK: int = 10

    def __init__(
        self,
        radio: "Radio | None",
        *,
        state_store: StateStore | None = None,
        on_client_count_change: Callable[[], None] | None = None,
        on_rx_start_status_change: Callable[[], None] | None = None,
        adaptive_egress: bool = False,
        listening_pipeline_factory: ListeningPipelineFactory | None = None,
        voice_demodulator_factory: VoiceDemodulatorFactory | None = None,
        on_digital_voice_change: Callable[[], None] | None = None,
        on_digital_voice_notice: Callable[[str], None] | None = None,
    ) -> None:
        self.HIGH_WATERMARK = get_audio_broadcaster_high_watermark()
        self._radio = radio
        self._state_store = state_store
        self._on_client_count_change = on_client_count_change
        # MOR-4279: fired when a relay/RX start sets or drops the retained
        # failure, so the web server re-delivers the ``audioReceive`` state
        # leaf even when no audio client (and thus no client-count change)
        # accompanied the attempt (tap-only relays: audio scope, CW tune).
        self._on_rx_start_status_change = on_rx_start_status_change
        self._clients: dict[int, asyncio.Queue[bytes]] = {}
        self._client_ws: dict[int, Connection] = {}
        self._client_rx_codec: dict[int, int] = {}
        self._rx_profiles: dict[int, RxOpusProfile] = {}
        # Clients that asked for positions (MOR-6858): the generation and the
        # position where the sound given to their encoder ends.
        self._rx_timeline: dict[int, tuple[int, int]] = {}
        # A radio packet can yield zero or several 20 ms Opus packets.
        self._rx_wire_seq: dict[int, int] = {}
        self._listening_pipeline_factory = listening_pipeline_factory
        self._client_listening: dict[int, _ClientListeningState] = {}
        # Digital-voice (FreeDV) seam (MOR-3139): one demodulator per
        # station, created when switched on and fed the enabled receiver's
        # channel while the relay runs. Only listeners whose
        # ``audio_start`` carried ``rx_digital_voice: true`` hear the
        # speech; everyone else keeps today's bytes.
        self._voice_demodulator_factory = voice_demodulator_factory
        self._on_digital_voice_change = on_digital_voice_change
        self._on_digital_voice_notice = on_digital_voice_notice
        self._digital_voice_enabled = False
        self._digital_voice_receiver = 0
        self._voice_demodulator: VoiceDemodulator | None = None
        # What the demodulator is currently decoding: the audio source
        # format, the decoded receiver, and the source generation of the
        # packet it last decoded. A change in any of the three resets the
        # decoder and the published status (MAIN to SUB with the same
        # format, a reconnect with a kept subscription); the first packet
        # after enabling only records the key.
        self._voice_decode_key: tuple[tuple[object, int], int, int | None] | None = None
        self._voice_status_last: VoiceDemodStatus = {
            "sync": False,
            "snr_db": None,
            "tune_hint": 0,
            "overloaded": False,
        }
        self._voice_status_at = 0.0
        self._voice_failure_logged = False
        # The operator notice already delivered for this enable episode
        # (provider failure, receiver not in the stream): status polls and
        # later packets must not re-toast it.
        self._voice_notice_sent: str | None = None
        self._client_digital_voice: dict[int, bool] = {}
        # Stable per-browser identity supplied by the client on audio_start
        # (MOR-924 reconnect coalescing). When a browser's audio WS drops on
        # a soft_reconnect / audio re-arm and the client reconnects, the new
        # subscribe carries the same identity; the prior (now-zombie)
        # subscription is dropped synchronously so subscribers converge to
        # exactly one per browser instead of waiting up to the 60 s pong
        # timeout for ``reap_dead_clients`` to notice the half-open socket.
        self._client_identity: dict[int, str] = {}
        # RX source handle: a session-routed RxSubscription when the radio
        # owns an AudioSession (MOR-608 — registers RX demand so the
        # MOR-581 watchdog covers browser-only listeners), or a legacy
        # bus AudioSubscription for radios without one. Both yield the
        # same AudioPacket|None stream via ``async for``.
        self._subscription: _AudioSubscription | RxSubscription | None = None
        self._relay_task: asyncio.Task[None] | None = None
        self._passive_tap_handle: TapHandle | None = None
        self._rx_start_attempt = 0
        # The retained RX-start failure: the radio and RX source it belongs
        # to, and the classified detail of the failure (MOR-5389).
        self._rx_start_failure: (
            tuple[object, object, AudioStartFailureDetail] | None
        ) = None
        self._seq: int = 0
        self._web_codec: int = AUDIO_CODEC_PCM16
        self._radio_codec: AudioCodec | None = None
        self._sample_rate: int = 48000
        self._listening_source_codec: AudioCodec | None = None
        self._channels: int = 1
        # Per-client egress encoder pool (MOR-584, ADR §3.6): each Opus
        # WS client owns a dedicated transcoder (Opus encoders are
        # stateful), keyed by client id and torn down on disconnect.
        # Value: (transcoder, (sample_rate, channels, frame_ms)).
        self._client_opus_transcoders: dict[
            int, tuple[PcmOpusTranscoder, tuple[int, int, int]]
        ] = {}
        # Per-client PCM reframing accumulators for Opus egress (MOR-596):
        # s16le bytes buffered until a full 20 ms frame is available.
        # Cleared on unsubscribe/reap, adaptive switch to PCM16, and a
        # real format change (sample rate / channel moves); a refresh
        # that finds the format unchanged keeps every buffer.
        self._client_opus_pcm_buffers: dict[int, bytearray] = {}
        # Per-client link-quality state (MOR-585, ADR §3.6): the latest
        # client-reported ``audio_stats`` snapshot plus the server-side
        # drop-oldest eviction counter for the bounded WS queue.  Stats
        # collection only — read by the step-19 adaptive egress codec
        # controller; nothing here changes codec selection or behavior.
        self._client_link_quality: dict[int, dict[str, Any]] = {}
        # One anonymous, allowlisted failure retained for this process lifetime.
        # A client report is not proof of an OS permission denial or freshness.
        self._last_capture_failure_category: str | None = None
        # MOR-5829: the browser input of the last transmission that ended
        # with no frame, kept for the support report only. It names a
        # device, so it is never part of ``capture_diagnostics``: the
        # runtime endpoint serves that to every client.
        self._last_tx_no_frames_input: TxInputFacts | None = None
        # MOR-5849: how the last transmission went (client sequence gaps,
        # station TX output underruns), kept for the support report only.
        self._last_tx_stream: TxStreamFacts | None = None
        # MOR-4740: process-lifetime latch — any subscribed client ever
        # reported "frames arrive, playback silent". Like the capture
        # category above, a client self-report retained for diagnostics,
        # not a verdict on audible output.
        self._rx_silent_while_fed = False
        self._client_queue_drops: dict[int, int] = {}
        # Adaptive egress codec controller (MOR-588, ADR §3.6): per-client
        # PCM16↔Opus switching driven by the MOR-585 link-quality signals.
        # INERT when ``adaptive_egress`` is off (the default) — egress
        # stays the static MOR-584 per-connection choice and a client's
        # codec never changes mid-stream. Windows/dwell and the clock are
        # per-instance so tests can drive them deterministically.
        self._adaptive_egress = adaptive_egress
        self._adaptive_degrade_window_s: float = DEGRADE_WINDOW_S
        self._adaptive_clean_window_s: float = CLEAN_WINDOW_S
        self._adaptive_dwell_s: float = DWELL_S
        self._adaptive_monotonic: Callable[[], float] = time.monotonic
        self._client_adaptive: dict[int, _AdaptiveEgressState] = {}
        self._ack_tasks: set[asyncio.Task[None]] = set()
        self._browser_opus_warned: bool = False
        self._lock = asyncio.Lock()
        # Optional DSP pipeline (inserted between codec decode and tap/distribute).
        # NOTE: the DSP pipeline and the tap registry both operate on decoded
        # PCM16.  When the radio's native codec is Opus (IC-705 and future
        # Opus-only models) we pass the frame through un-decoded to preserve
        # wire quality, so neither DSP nor taps run.  See ``_refresh_codec_state``
        # for the one-shot warning that fires when this combination is detected,
        # and ``docs/internals/rfc-audio-v1-mini.md`` for the user-facing note.
        # Issue #762.
        self._dsp_pipeline: DSPPipeline | None = None
        # One-shot flag so the Opus-DSP warning log fires at most once per
        # broadcaster lifetime, regardless of whether DSP or codec is set first.
        self._dsp_opus_warned: bool = False
        # Named RX tap stages (MOR-565): the broadcaster hosts ``rx.post_dsp``
        # — decoded PCM16 after the optional DSP pipeline. This is the
        # pre-existing multi-consumer tap registry, renamed into the
        # stage scheme; ``_tap_registry`` stays as a compat alias for
        # existing consumers (CW auto-tuner, tests). The pre-DSP ``rx.pcm``
        # stage lives on AudioBus (see ``rigplane.audio.bus``).
        self._stage_taps: dict[str, TapRegistry] = {STAGE_RX_POST_DSP: TapRegistry()}
        self._tap_registry = self._stage_taps[STAGE_RX_POST_DSP]
        self._legacy_tap_handle: TapHandle | None = None
        # Flag raised by invalidate_codec_state(); checked at top of each
        # _relay_loop iteration to pick up mid-stream mono↔stereo switches
        # driven by the audio_config WS handler (issue #766, unblocks #721).
        self._codec_stale: bool = False

    async def subscribe(
        self,
        ws: Connection | None = None,
        *,
        preferred_rx_codec: int | None = None,
        rx_opus_profile: RxOpusProfile | None = None,
        rx_timeline: bool = False,
        identity: str | None = None,
        retry_start: bool = False,
        rx_noise_suppression: bool = False,
        listening_settings: ListeningSettings = ListeningSettings(),
        listening_focus: ListeningFocus = "both",
        rx_digital_voice: bool = False,
    ) -> asyncio.Queue[bytes]:
        """Register a new WebSocket client and start relaying if first.

        ``identity`` is a stable per-browser token (MOR-924). When set, any
        EXISTING client carrying the same identity — a stale subscription
        left behind by the same browser's previous WS before its half-open
        socket is reaped — is dropped and its WS closed before the new
        client is registered, so subscribers converge to exactly one per
        browser on reconnect instead of leaking a zombie fan-out target.

        ``retry_start`` is set by the client's ``audio_start`` action;
        background tap demand leaves a missing-library failure latched.
        """
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=self.HIGH_WATERMARK)
        client_id = id(queue)
        stale_ws: list[Connection] = []
        async with self._lock:
            if retry_start:
                bus = getattr(self._radio, "audio_bus", None)
                reset = getattr(bus, "reset_rx_start_failure", None)
                if callable(reset):
                    await reset()
                if (
                    self._rx_start_failure is not None
                    and self._rx_start_failure[2].reason == "audio_library_missing"
                ):
                    self.invalidate_rx_start_status()
            wire_seq = self._seq
            if ws is not None:
                # Wire frame numbers go on over a repeated request on one socket.
                for old_id, old in self._client_ws.items():
                    if old is ws:
                        wire_seq = self._rx_wire_seq.get(old_id, wire_seq)
            if identity is not None:
                for old_id in [
                    cid
                    for cid, ident in self._client_identity.items()
                    if ident == identity
                ]:
                    # Wire frame numbers go on where the client left them.
                    wire_seq = self._rx_wire_seq.get(old_id, wire_seq)
                    # Same-socket re-arm (MOR-4676: RX re-arm subscribes the
                    # new queue BEFORE unsubscribing the old one) is not a
                    # reconnect: never close our own socket here — the old
                    # queue is unsubscribed explicitly right after.
                    if self._client_ws.get(old_id) is ws:
                        continue
                    old_ws = self._drop_client(old_id)
                    if old_ws is not None:
                        stale_ws.append(old_ws)
            self._clients[client_id] = queue
            self._client_listening[client_id] = _ClientListeningState()
            self._client_digital_voice[client_id] = rx_digital_voice is True
            if ws is not None:
                self._client_ws[client_id] = ws
            if identity is not None:
                self._client_identity[client_id] = identity
            if rx_opus_profile is not None:
                self._rx_profiles[client_id] = rx_opus_profile
                self._rx_wire_seq[client_id] = wire_seq
                self._client_rx_codec[client_id] = AUDIO_CODEC_OPUS
            elif preferred_rx_codec is not None:
                self._client_rx_codec[client_id] = preferred_rx_codec
            if rx_timeline:
                self._rx_timeline[client_id] = (0, 0)
            if (
                rx_opus_profile is None
                and self._adaptive_egress
                and preferred_rx_codec == AUDIO_CODEC_OPUS
            ):
                # Adaptive eligibility (MOR-588): only clients that
                # DECLARED Opus decode capability adapt; explicit-PCM16
                # and no-preference clients keep the static MOR-584
                # choice (clients without Opus decode are pinned PCM16,
                # ADR §3.6). Initial state is always PCM16.
                self._client_adaptive[client_id] = _AdaptiveEgressState()
            # Start relay if no active subscription, or if relay task died
            relay_alive = self._relay_task is not None and not self._relay_task.done()
            if self._subscription is None or not relay_alive:
                # Clean up stale subscription/task if needed
                if self._subscription is not None and not relay_alive:
                    logger.info("audio-broadcaster: relay task dead, restarting")
                    if self._relay_task is not None:
                        self._relay_task.cancel()
                        self._relay_task = None
                    await self._release_subscription()
                if self._radio:
                    previous_failure = self._rx_start_failure
                    await self._start_relay()
                    if (
                        ws is not None
                        and previous_failure is not None
                        and self._rx_start_failure is previous_failure
                        and previous_failure[2].reason == "audio_library_missing"
                    ):
                        await self._notify_relay_start_failure(
                            AudioLibraryMissingError(), client=ws
                        )
            listening = self._client_listening[client_id]
            listening.requested = rx_noise_suppression
            listening.settings = listening_settings
            listening.focus = listening_focus
            self._configure_listening(listening)
        # Close any superseded sockets OUTSIDE the lock — the close awaits a
        # drain and must never block subscribe under the broadcaster lock.
        for old_ws in stale_ws:
            try:
                await old_ws.close(1001, "superseded by reconnect")
            except Exception:
                logger.debug(
                    "audio-broadcaster: superseded ws close failed", exc_info=True
                )
        if stale_ws:
            logger.info(
                "audio-broadcaster: dropped %d superseded client(s) on reconnect "
                "(identity=%s)",
                len(stale_ws),
                identity,
            )
        self._notify_client_count_change()
        logger.info("audio-broadcaster: client added (total=%d)", len(self._clients))
        return queue

    def _drop_client(self, client_id: int) -> Connection | None:
        """Remove ALL per-client state for ``client_id``. Returns its ws (if any).

        Single source of truth for per-client teardown — used by the
        reconnect-coalescing path in :meth:`subscribe`, :meth:`unsubscribe`,
        :meth:`reap_dead_clients`, and the relay loop's mid-stream dead-client
        sweep, so a new per-client dict can never be forgotten in one of them.

        Callers that mutate the client maps concurrently
        (subscribe/unsubscribe/reap_dead_clients) hold ``self._lock``; the
        relay loop calls this WITHOUT the lock, which is safe because every
        map mutation here is an idempotent ``.pop(id, None)`` (this mirrors
        the prior inline sweep, which was also lock-free). Closing the
        returned ws is the caller's job and must happen outside the lock.
        """
        ws = self._client_ws.pop(client_id, None)
        self._clients.pop(client_id, None)
        self._client_identity.pop(client_id, None)
        self._client_rx_codec.pop(client_id, None)
        self._rx_profiles.pop(client_id, None)
        self._rx_timeline.pop(client_id, None)
        self._rx_wire_seq.pop(client_id, None)
        listening = self._client_listening.pop(client_id, None)
        if listening is not None:
            self._close_listening_pipelines(listening)
        self._client_digital_voice.pop(client_id, None)
        self._client_opus_transcoders.pop(client_id, None)
        self._client_opus_pcm_buffers.pop(client_id, None)
        self._client_link_quality.pop(client_id, None)
        self._client_queue_drops.pop(client_id, None)
        self._client_adaptive.pop(client_id, None)
        return ws

    async def unsubscribe(self, queue: asyncio.Queue[bytes]) -> None:
        """Unregister a client and stop relay if last (unless PCM tap is active)."""
        client_id = id(queue)
        removed = False
        async with self._lock:
            removed = client_id in self._clients
            self._drop_client(client_id)
            if (
                not self._clients
                and self._subscription is not None
                and not self._tap_registry.demand
            ):
                await self._stop_relay()
        if removed:
            self._notify_client_count_change()
        logger.info("audio-broadcaster: client removed (total=%d)", len(self._clients))

    def _notify_client_count_change(self) -> None:
        if self._on_client_count_change is None:
            return
        try:
            self._on_client_count_change()
        except Exception:
            logger.debug(
                "audio-broadcaster: client count callback failed", exc_info=True
            )

    def taps(self, stage: str) -> TapRegistry:
        """Return the :class:`TapRegistry` for a named RX stage (MOR-565).

        Only ``STAGE_RX_POST_DSP`` is hosted on the broadcaster; reserved
        stage names raise ``KeyError``. Same accessor shape as
        :meth:`rigplane.audio.bus.AudioBus.taps`.
        """
        return self._stage_taps[stage]

    def _resolve_rx_route(self) -> tuple[str, Any] | None:
        """Resolve the exact session-first RX source used by the relay."""
        radio = self._radio
        if radio is None or CAP_AUDIO not in runtime_capabilities(radio):
            return None
        session = getattr(radio, "audio_session", None)
        if session is not None:
            if not callable(getattr(session, "subscribe_rx", None)):
                raise TypeError("audio_session.subscribe_rx must be callable")
            return ("session", session)
        bus = getattr(radio, "audio_bus", None)
        if bus is None:
            raise TypeError("audio_bus is required for runtime audio")
        if not callable(getattr(bus, "subscribe", None)):
            raise TypeError("audio_bus.subscribe must be callable")
        return ("bus", bus)

    def invalidate_rx_start_status(self) -> None:
        had_failure = self._rx_start_failure is not None
        self._rx_start_attempt += 1
        self._rx_start_failure = None
        if had_failure:
            self._notify_rx_start_status_change()

    def _notify_rx_start_status_change(self) -> None:
        if self._on_rx_start_status_change is None:
            return
        try:
            self._on_rx_start_status_change()
        except Exception:
            logger.debug(
                "audio-broadcaster: RX start status callback failed", exc_info=True
            )

    def rx_start_status(self) -> AudioReceiveRecord:
        session = getattr(self._radio, "_audio_session", None)
        if isinstance(session, AudioSession) and session.rx_restore_failed:
            return {
                "schemaVersion": 1,
                "failure": {
                    "stage": "rx_recovery",
                    "code": "core_rx_restore_failed",
                    "reason": "retries_exhausted",
                },
            }
        failure = self._rx_start_failure
        if failure is not None:
            try:
                route = self._resolve_rx_route()
            except Exception:
                route = None
            if (
                self._radio is not failure[0]
                or route is None
                or route[1] is not failure[1]
            ):
                self._rx_start_failure = None
        payload: AudioReceiveFailureRecord | None = None
        if self._rx_start_failure is not None:
            detail = self._rx_start_failure[2]
            payload = {
                "stage": "rx_start",
                "code": "core_rx_start_failed",
                "reason": detail.reason,
            }
            if detail.holder:
                payload["holder"] = detail.holder
            if detail.reason == "audio_library_missing":
                payload["message"] = AudioLibraryMissingError.MESSAGE
            if detail.offered:
                payload["candidates"] = [
                    audio_candidate_record(candidate) for candidate in detail.offered
                ]
            # MOR-5389: the internal reason and what the OS lists, none of
            # it exception text or anything that identifies a machine. The
            # in-use facts below are the one deliberate exception (MOR-5628).
            payload["detail"] = {
                "reason": detail.detail_reason,
                "candidates": (
                    None
                    if detail.listed is None
                    else [
                        audio_candidate_summary(candidate)
                        for candidate in detail.listed
                    ]
                ),
            }
            if detail.pairing_check is not None:
                payload["detail"]["pairingCheck"] = detail.pairing_check
            if detail.missing_direction is not None:
                payload["detail"]["missingDirection"] = detail.missing_direction
            if detail.tree_overrun is not None:
                tree = detail.tree_overrun
                payload["detail"]["treeReadCause"] = tree.cause
                payload["detail"]["treeReadDurationMs"] = tree.duration_ms
                if tree.tree_source is not None:
                    payload["detail"]["treeSource"] = tree.tree_source
                if tree.tree_age_ms is not None:
                    payload["detail"]["treeAgeMs"] = tree.tree_age_ms
            if detail.busy is not None:
                # MOR-5628: what the in-use refusal saw. The one part of
                # the detail that carries a device name, on purpose.
                busy = audio_busy_facts_record(detail.busy)
                payload["detail"]["endpoint"] = busy["endpoint"]
                payload["detail"]["mode"] = busy["mode"]
                payload["detail"]["holderInfo"] = busy["holderInfo"]
                if "osError" in busy:
                    payload["detail"]["osError"] = busy["osError"]
        return {"schemaVersion": 1, "failure": payload}

    async def _radio_audio_candidates(self) -> AudioCandidateList | None:
        """The radio's on-demand candidate list, ``None`` when it offers none
        (a LAN radio, a test double)."""
        radio = self._radio
        if radio is None:
            return None
        getter = getattr(radio, "audio_candidates", None)
        if not callable(getter):
            return None
        listed = getter()
        if not inspect.isawaitable(listed):
            return None
        return await listed

    async def _listed_audio_candidates(self) -> tuple[AudioCandidate, ...] | None:
        """What the OS lists for the radio after an RX start failure.

        ``None`` when no list was taken: the radio offers none, or listing
        it failed. The start failure stays the failure to report; the failed
        listing is logged beside it.
        """
        try:
            listed = await self._radio_audio_candidates()
        except Exception:
            logger.warning(
                "audio-broadcaster: listing candidates after an RX start "
                "failure failed",
                exc_info=True,
            )
            return None
        return None if listed is None else listed.candidates

    async def audio_candidates(self) -> AudioCandidatesRecord | None:
        """On-demand audio device candidates for the configured radio (MOR-3883).

        ``None`` when the active radio exposes no USB audio driver surface
        (a LAN radio, a test double), which the endpoint reports as
        unavailable.
        """
        result = await self._radio_audio_candidates()
        if result is None:
            return None
        return {
            "schemaVersion": 1,
            "source": result.source,
            "candidates": [
                audio_candidate_record(candidate) for candidate in result.candidates
            ],
        }

    def _rx_start_current(self, attempt: int, radio: object, source: object) -> bool:
        if attempt != self._rx_start_attempt or radio is not self._radio:
            return False
        try:
            route = self._resolve_rx_route()
        except Exception:
            return False
        return route is not None and route[1] is source

    @property
    def rx_pcm_tap_source(self) -> RxPcmTapSource | None:
        """Return a descriptor only when the selected route yields PCM16."""
        radio = self._radio
        if radio is None:
            return None
        try:
            if self._resolve_rx_route() is None:
                return None
            codec = radio.audio_codec  # type: ignore[attr-defined]
            sample_rate = radio.audio_sample_rate  # type: ignore[attr-defined]
        except Exception:
            return None
        if (
            not isinstance(codec, AudioCodec)
            or codec not in _PCM_TAP_CODECS
            or not isinstance(sample_rate, int)
            or isinstance(sample_rate, bool)
            or sample_rate <= 0
        ):
            return None
        return RxPcmTapSource(codec=codec, sample_rate=sample_rate)

    def set_pcm_tap(self, callback: "Callable[[bytes], None] | None") -> None:
        """Register a tap that receives decoded PCM16 audio data.

        Compatibility wrapper around :class:`TapRegistry` (Pro-stable
        surface). Manages a single "legacy" tap slot on the
        ``rx.post_dsp`` stage. For new consumers prefer
        ``taps(STAGE_RX_POST_DSP).register()`` directly.

        Args:
            callback: Function receiving PCM16 bytes, or None to unregister.
        """
        # Unregister previous legacy tap if any
        if self._legacy_tap_handle is not None:
            self._tap_registry.unregister(self._legacy_tap_handle)
            self._legacy_tap_handle = None
        if callback is not None:
            self._legacy_tap_handle = self._tap_registry.register("legacy", callback)

    def set_dsp_pipeline(self, pipeline: "DSPPipeline | None") -> None:
        """Attach or detach a DSP processing pipeline.

        When set, every decoded PCM16 frame is passed through
        :meth:`DSPPipeline.process_bytes` before tap distribution and
        client encoding.  Pass ``None`` to remove the pipeline.

        NOTE: DSP (and the PCM tap registry used by the FFT scope) are
        silently skipped when the radio's native codec is Opus.  Issue
        #762 — a one-shot WARNING is logged the first time this
        combination is observed; see :meth:`_maybe_warn_dsp_opus_gate`.
        """
        self._dsp_pipeline = pipeline
        if pipeline is not None:
            self._maybe_warn_dsp_opus_gate()

    def _maybe_warn_dsp_opus_gate(self) -> None:
        """Fire a one-shot WARNING if DSP is active on an Opus-native radio.

        Safe to call from either order: ``set_dsp_pipeline`` call site,
        or from codec refresh when the codec flips to Opus mid-stream.
        Issue #762.
        """
        if self._dsp_opus_warned:
            return
        if self._dsp_pipeline is None:
            return
        if self._radio_codec not in (AudioCodec.OPUS_1CH, AudioCodec.OPUS_2CH):
            return
        logger.warning(
            "audio-broadcaster: DSP pipeline is configured but the radio's "
            "native codec is Opus — DSP and FFT-scope tap dispatch are "
            "skipped to preserve wire quality.  See issue #762 / "
            "docs/internals/rfc-audio-v1-mini.md."
        )
        self._dsp_opus_warned = True

    def set_passive_pcm_tap(self, callback: Callable[[bytes], None] | None) -> None:
        """Observe active RX without keeping the relay alive.

        MOR-5865: the analyzer reads the bytes as mono, so it names MAIN's
        channel. On a stereo stream (L=MAIN / R=SUB) the stream as it comes
        is interleaved, and read as mono every peak lands at half its
        frequency.
        """
        if self._passive_tap_handle is not None:
            self._tap_registry.unregister(self._passive_tap_handle)
            self._passive_tap_handle = None
        if callback is not None:
            self._passive_tap_handle = self._tap_registry.register(
                "passive-analyzer", callback, passive=True, channel="left"
            )

    async def release_relay_if_idle(self) -> None:
        """Release scope-only RX demand after its tap is removed."""
        async with self._lock:
            if not self._clients and not self._tap_registry.demand:
                await self._stop_relay()

    async def ensure_relay(self) -> None:
        """Ensure the relay loop is running (for PCM tap consumers like FFT scope).

        Unlike :meth:`subscribe`, this does not create a client queue —
        it just guarantees that audio packets flow through the relay so
        that the PCM tap callback fires.
        """
        async with self._lock:
            relay_alive = self._relay_task is not None and not self._relay_task.done()
            if not relay_alive and self._radio:
                # A dead relay may leave a stale handle behind — release it
                # so session RX demand never leaks across a restart.
                await self._release_subscription()
                await self._start_relay()
                if self._subscription is not None:
                    logger.info("audio-broadcaster: relay started for PCM tap")

    async def reap_dead_clients(self) -> int:
        """Remove clients whose WebSocket is no longer alive. Returns count removed."""
        async with self._lock:
            dead_ids = [
                cid for cid, ws in list(self._client_ws.items()) if not ws.is_alive()
            ]
            for cid in dead_ids:
                self._drop_client(cid)
            # Stop relay if no clients remain (and no PCM tap active)
            if (
                not self._clients
                and self._subscription is not None
                and not self._tap_registry.demand
            ):
                await self._stop_relay()
            remaining = len(self._clients)
        if dead_ids:
            self._notify_client_count_change()
            logger.info(
                "audio-broadcaster: reaped %d dead clients (total=%d)",
                len(dead_ids),
                remaining,
            )
        return len(dead_ids)

    def invalidate_codec_state(self) -> None:
        """Mark broadcaster's cached codec state as stale.

        The next ``_relay_loop`` iteration will call ``_refresh_codec_state``
        to pick up any radio-side codec / channel / sample-rate changes.
        Called by ``AudioHandler._handle_audio_config`` after a successful
        CI-V Phones L/R Mix set, since that can flip the radio from mono
        to stereo output (issue #766, unblocks #721).
        """
        self._codec_stale = True

    def _refresh_codec_state(self, *, first: bool = False) -> None:
        """Read radio's current codec / channels / sample rate into cache.

        Called from ``_start_relay`` (``first=True``) and from ``_relay_loop``
        whenever ``invalidate_codec_state`` has been called since the last
        refresh. Behavior-preserving extraction of the block previously
        inlined in ``_start_relay``.
        """
        # Resolve browser transport from the radio-native codec plus profile
        # consumer policy; this must not feed back into the radio conninfo codec.
        old_format = (
            self._listening_source_codec,
            self._radio_codec,
            self._sample_rate,
            self._channels,
        )
        _codec = getattr(self._radio, "audio_codec", None)
        if isinstance(_codec, AudioCodec):
            self._radio_codec = _codec
            self._channels = (
                2
                if _codec
                in (
                    AudioCodec.PCM_2CH_16BIT,
                    AudioCodec.ULAW_2CH,
                    AudioCodec.OPUS_2CH,
                )
                else 1
            )
            self._web_codec = self._resolve_web_rx_codec(_codec)
            logger.info(
                "audio-broadcaster: radio codec=%s (0x%02x) → web_codec=0x%02x",
                _codec.name,
                int(_codec),
                self._web_codec,
            )
        elif first:
            logger.warning(
                "audio-broadcaster: no radio codec info, defaulting to PCM16"
            )
        _sr = getattr(self._radio, "audio_sample_rate", None)
        rate_known = isinstance(_sr, int) and not isinstance(_sr, bool) and _sr > 0
        if rate_known and isinstance(_sr, int):
            self._sample_rate = _sr
        self._listening_source_codec = (
            _codec if isinstance(_codec, AudioCodec) and rate_known else None
        )
        logger.info(
            "audio-broadcaster: %s codec=0x%02x sr=%d ch=%d",
            "starting relay" if first else "codec state refreshed",
            self._web_codec,
            self._sample_rate,
            self._channels,
        )
        # A real format change drops partial reframing buffers so no
        # stale PCM concatenates across a codec/format switch (MOR-596).
        # Anything else — e.g. one subscriber's listening or focus change
        # that only invalidated the cache — keeps every subscriber's
        # partial input, encoder and noise reduction; the changed
        # subscriber alone is reset through its own listening path. The one
        # exception is noise reduction that failed to START: it never ran,
        # so retrying it touches nothing that hears audio.
        if old_format != (
            self._listening_source_codec,
            self._radio_codec,
            self._sample_rate,
            self._channels,
        ):
            self._client_opus_pcm_buffers.clear()
            if not first:
                self._refresh_listening_clients()
        elif not first:
            self._refresh_listening_clients(only_failed=True)
        # Re-check DSP-on-Opus after the codec may have just flipped.
        # Issue #762.
        self._maybe_warn_dsp_opus_gate()

    def _refresh_listening_clients(
        self, *, first: bool = False, only_failed: bool = False
    ) -> None:
        """Set up noise reduction again; ``only_failed``: where it did not start."""
        for client_id, listening in self._client_listening.items():
            previous_error = listening.error
            if only_failed and not (
                listening.requested and previous_error == "provider_error"
            ):
                continue
            self._configure_listening(listening)
            if listening.requested:
                self._clear_listening_egress(client_id)
            if listening.requested or (not first and previous_error != listening.error):
                self._send_format_ack(client_id, requested_only=listening.requested)

    def _resolve_web_rx_codec(self, radio_codec: AudioCodec) -> int:
        """Resolve the DEFAULT browser RX transport from profile policy.

        Applies to clients that sent no ``preferred_rx_codec``; clients
        with an explicit preference are resolved per-connection in
        :meth:`_client_egress_codec` (MOR-584).
        """
        if radio_codec in (AudioCodec.OPUS_1CH, AudioCodec.OPUS_2CH):
            return AUDIO_CODEC_OPUS

        default_codec = {
            AudioCodec.PCM_1CH_16BIT: AUDIO_CODEC_PCM16,
            AudioCodec.PCM_2CH_16BIT: AUDIO_CODEC_PCM16,
            AudioCodec.ULAW_1CH: AUDIO_CODEC_PCM16,
            AudioCodec.ULAW_2CH: AUDIO_CODEC_PCM16,
        }.get(radio_codec, AUDIO_CODEC_PCM16)

        backend_id = getattr(self._radio, "backend_id", None)
        if isinstance(backend_id, str) and backend_id != "rigplane":
            return default_codec

        profile = getattr(self._radio, "profile", None)
        transport = getattr(profile, "browser_rx_transport", None)
        transcode_to_opus = getattr(profile, "browser_rx_transcode_to_opus", None)
        if transport == "pcm":
            return AUDIO_CODEC_PCM16
        if transport == "opus":
            return AUDIO_CODEC_OPUS if transcode_to_opus is not False else default_codec
        if transport == "auto" and transcode_to_opus is True:
            return AUDIO_CODEC_OPUS
        return default_codec

    def _client_egress_codec(self, client_id: int) -> int:
        """Resolve one client's egress codec (MOR-584, static per connection).

        Ladder: adaptive controller state (MOR-588, flag-gated; PCM16
        initial, Opus only on sustained degradation) → client-requested
        (``preferred_rx_codec`` at negotiation) → profile policy default
        (``_resolve_web_rx_codec`` cached in ``_web_codec``) → PCM16.
        Opus-native radios pass through un-decoded for every client —
        there is no PCM to re-encode (issue #762).
        """
        if self._radio_codec in (AudioCodec.OPUS_1CH, AudioCodec.OPUS_2CH):
            return AUDIO_CODEC_OPUS
        adaptive = self._client_adaptive.get(client_id)
        if adaptive is not None:
            return adaptive.codec
        return self._client_rx_codec.get(client_id, self._web_codec)

    def negotiated_rx_format(self, queue: asyncio.Queue[bytes]) -> AudioRxFormat:
        """Describe the egress format a subscribed client will receive.

        Backs the ``audio_format`` ack sent after ``audio_start``
        (MOR-584).  ``frame_ms`` is the 20 ms nominal — advisory like
        the wire header; consumers must size buffers from actual
        payloads (#765).
        """
        codec = self._client_egress_codec(id(queue))
        listening = self._client_listening.get(id(queue))
        supported = self._listening_pipeline_factory is not None
        source_active = self._subscription is not None
        return AudioRxFormat(
            codec="opus" if codec == AUDIO_CODEC_OPUS else "pcm16",
            sample_rate=self._sample_rate,
            channels=self._channels,
            frame_ms=20,
            rx_noise_suppression=rx_noise_suppression_status(
                supported=supported,
                applied=bool(source_active and listening and listening.pipelines),
                error=(
                    "unavailable"
                    if not supported or not source_active
                    else listening.error
                    if listening
                    else None
                ),
            ),
        )

    @staticmethod
    def _close_listening_pipelines(state: _ClientListeningState) -> None:
        pipelines, state.pipelines = state.pipelines, {}
        for pipeline in pipelines.values():
            try:
                pipeline.close()
            except Exception:
                logger.debug("audio: listening pipeline close failed", exc_info=True)

    def _listening_voice_channels(self, focus: ListeningFocus) -> tuple[int, ...]:
        store = self._state_store
        if store is None:
            return ()
        profile = getattr(self._radio, "profile", None)

        def is_voice(receiver: str) -> bool:
            for receiver_id in _LISTENING_RECEIVER_IDS.get(receiver, ()):
                mode = self._fresh_monitor_value(
                    FieldPath.active(receiver_id, "freq_mode", "mode")
                )
                if not isinstance(mode, str):
                    continue
                data_mode = self._fresh_monitor_value(
                    FieldPath.active(receiver_id, "freq_mode", "data_mode")
                )
                return mode in LISTENING_VOICE_MODES and (
                    data_mode == 0
                    or (
                        data_mode is None
                        and (
                            not isinstance(profile, RadioProfile)
                            or profile.data_mode_count == 0
                        )
                    )
                )
            return False

        if (
            self._channels == 2
            and self._radio is not None
            and CAP_LAN_DUAL_RX_AUDIO_ROUTING in self._radio.capabilities
        ):
            return tuple(
                channel
                for channel, receiver in enumerate(("MAIN", "SUB"))
                if focus in ("both", receiver.lower()) and is_voice(receiver)
            )
        active = (
            "MAIN"
            if isinstance(profile, RadioProfile) and profile.receiver_count == 1
            else derive_active_receiver_value(store)
        )
        return tuple(range(self._channels)) if active and is_voice(active) else ()

    def _configure_listening(
        self,
        state: _ClientListeningState,
        voice_channels: tuple[int, ...] | None = None,
    ) -> None:
        self._close_listening_pipelines(state)
        state.error = None
        state.voice_channels = ()
        factory = self._listening_pipeline_factory
        if factory is None or self._subscription is None:
            state.error = "unavailable"
            return
        codec = self._listening_source_codec
        if codec in (AudioCodec.OPUS_1CH, AudioCodec.OPUS_2CH):
            state.error = "codec_unsupported"
        elif codec not in _PCM_TAP_CODECS:
            state.error = "unavailable"
        if state.error is not None:
            if state.requested:
                logger.info("audio: listening noise reduction: %s", state.error)
            return
        if not state.requested:
            return
        state.voice_channels = (
            self._listening_voice_channels(state.focus)
            if voice_channels is None
            else voice_channels
        )
        if not state.voice_channels:
            state.error = "voice_mode_required"
            return
        configurable = listening_settings_factory(factory)
        try:
            for channel in state.voice_channels:
                pipeline = (
                    factory()
                    if configurable is None
                    else configurable(
                        strength=state.settings.strength,
                        pause_suppression=state.settings.pause_suppression,
                    )
                )
                state.pipelines[channel] = pipeline
                required_rate = (
                    pipeline.required_sample_rate
                    if isinstance(pipeline, _ListeningSampleRate)
                    else None
                )
                if required_rate is not None and required_rate != self._sample_rate:
                    self._close_listening_pipelines(state)
                    state.error = "sample_rate_unsupported"
                    logger.info(
                        "audio: listening noise reduction: %s (source=%d Hz, required=%d Hz)",
                        state.error,
                        self._sample_rate,
                        required_rate,
                    )
                    return
                pipeline.reset()
        except Exception:
            self._close_listening_pipelines(state)
            state.error = "provider_error"
            logger.warning(
                "audio: listening noise reduction: provider_error during initialization"
            )

    def _clear_listening_egress(self, client_id: int) -> None:
        self._client_opus_pcm_buffers.pop(client_id, None)
        self._client_opus_transcoders.pop(client_id, None)
        queue = self._clients[client_id]
        while not queue.empty():
            queue.get_nowait()

    def configure_client_listening(
        self,
        queue: asyncio.Queue[bytes],
        requested: bool,
        settings: ListeningSettings | None = None,
        focus: ListeningFocus | None = None,
    ) -> None:
        state = self._client_listening.get(id(queue))
        if state is None:
            return
        settings = state.settings if settings is None else settings
        focus = state.focus if focus is None else focus
        if (state.requested, state.settings, state.focus) != (
            requested,
            settings,
            focus,
        ):
            state.requested, state.settings, state.focus = requested, settings, focus
            self._configure_listening(state)
            self._clear_listening_egress(id(queue))

    def _process_client_listening(self, client_id: int, pcm_data: bytes) -> bytes:
        state = self._client_listening[client_id]
        if state.requested and (
            state.pipelines or state.error == "voice_mode_required"
        ):
            channels = self._listening_voice_channels(state.focus)
            if channels != state.voice_channels:
                self._configure_listening(state, channels)
                self._clear_listening_egress(client_id)
                self._send_format_ack(client_id, requested_only=True)
        if not state.pipelines:
            return pcm_data

        import numpy as np

        try:
            source: np.ndarray[Any, np.dtype[np.int16]] = np.frombuffer(
                pcm_data, dtype="<i2"
            ).reshape(-1, self._channels)
            output = source.copy()
            for channel, pipeline in state.pipelines.items():
                samples = source[:, channel].astype(np.float32) / 32768.0
                processed = pipeline.process(samples, self._sample_rate)
                if processed.shape != samples.shape or not np.isfinite(processed).all():
                    raise ValueError("invalid listening PCM output")
                output[:, channel] = np.clip(processed * 32768.0, -32768, 32767)
            return bytes(output.tobytes())
        except Exception:
            self._close_listening_pipelines(state)
            state.error = "provider_error"
            self._clear_listening_egress(client_id)
            self._send_format_ack(client_id, requested_only=True)
            logger.warning(
                "audio: listening noise reduction: provider_error during PCM processing"
            )
            return pcm_data

    @property
    def digital_voice_enabled(self) -> bool:
        """Whether FreeDV routing is on AND its demodulator is still alive."""
        return self._digital_voice_enabled and self._voice_demodulator is not None

    def set_digital_voice(self, enabled: bool, receiver: int) -> None:
        """Switch FreeDV routing on or off for one receiver (MOR-3139).

        Enabling creates the station demodulator at once (so a missing or
        broken provider fails the command, not the first packet); disabling
        closes and drops it. With no factory an enable is refused.
        """
        if enabled:
            if self._voice_demodulator_factory is None:
                raise ValueError(
                    "set_digital_voice is not available: "
                    "this station has no voice demodulator"
                )
            if self._voice_demodulator is None:
                try:
                    self._voice_demodulator = self._voice_demodulator_factory()
                except Exception as exc:
                    logger.warning(
                        "audio: digital voice demodulator factory failed",
                        exc_info=exc,
                    )
                    raise
                self._voice_decode_key = None
                self._voice_failure_logged = False
                self._voice_notice_sent = None
                self._voice_status_at = 0.0
                self._voice_status_last = {
                    "sync": False,
                    "snr_db": None,
                    "tune_hint": 0,
                    "overloaded": False,
                }
            self._digital_voice_receiver = receiver
            self._digital_voice_enabled = True
            # Speech must never share a 20 ms egress frame with the radio
            # audio it replaces: drop every client's half-filled Opus/PCM
            # accumulator when the switch toggles (queues keep flowing).
            self._clear_digital_voice_egress()
        else:
            self.shutdown_digital_voice()
            self._clear_digital_voice_egress()

    def shutdown_digital_voice(self) -> None:
        """Final FreeDV switch-off for server shutdown (MOR-3139).

        Idempotent: closes and drops the demodulator, clears the flag and
        the published status. A temporary relay stop stays restartable —
        it only resets — so the shutdown path calls this even when
        stopping the relay already failed.
        """
        demodulator, self._voice_demodulator = self._voice_demodulator, None
        was_on = self._digital_voice_enabled
        self._digital_voice_enabled = False
        if demodulator is not None:
            try:
                demodulator.close()
            except Exception as exc:
                logger.warning(
                    "audio: digital voice demodulator close failed",
                    exc_info=exc,
                )
        self._voice_decode_key = None
        self._voice_status_last = self._voice_status_off()
        if was_on or demodulator is not None:
            self._notify_digital_voice_change()

    def _clear_digital_voice_egress(self) -> None:
        """Drop half-filled Opus/PCM accumulators of opted-in listeners only.

        A listener that never asked for digital voice keeps its own
        accumulator: the toggle must not disturb the radio sound it
        hears.
        """
        for client_id, opted_in in self._client_digital_voice.items():
            if opted_in:
                self._client_opus_pcm_buffers.pop(client_id, None)

    def _digital_voice_stream_channel(self) -> int | None:
        """Which stream channel carries the decoded receiver, if any.

        Reuses the dual-RX routing rules (``CAP_LAN_DUAL_RX_AUDIO_ROUTING``
        with stereo: channel per receiver, MAIN on 0 and SUB on 1). Any
        other stream carries one receiver — MAIN on a single-receiver
        profile, otherwise the observed selected receiver — on channel 0;
        stereo without dual routing is never assumed MAIN/SUB. ``None``
        when the requested receiver is not in the stream, and also when
        dual watch mixes both receivers into one mono stream (the
        selection is not isolated there).
        """
        channels = max(1, self._channels)
        if (
            channels == 2
            and self._radio is not None
            and CAP_LAN_DUAL_RX_AUDIO_ROUTING in self._radio.capabilities
        ):
            if 0 <= self._digital_voice_receiver < channels:
                return self._digital_voice_receiver
            return None
        profile = getattr(self._radio, "profile", None)
        if isinstance(profile, RadioProfile) and profile.receiver_count == 1:
            carried: int | None = 0
        elif isinstance(profile, RadioProfile):
            if self._dual_watch_mixes_mono_stream():
                # Dual watch mixes both receivers into the one mono
                # stream: the selected receiver is not isolated, so keep
                # ordinary audio with the same notice.
                return None
            active = (
                derive_active_receiver_value(self._state_store)
                if self._state_store is not None
                else None
            )
            carried = 0 if active == "MAIN" else (1 if active == "SUB" else None)
        else:
            carried = 0
        if carried is None or self._digital_voice_receiver != carried:
            return None
        return 0

    def _dual_watch_mixes_mono_stream(self) -> bool:
        """Whether dual watch is freshly on under a mono stream (MOR-7150).

        Only a fresh ``True`` counts: off, stale or unobserved leaves
        today's routing — an unobserved flag must not silence decoding
        where the stream is really isolated.
        """
        if self._state_store is None or max(1, self._channels) != 1:
            return False
        return self._fresh_monitor_value(_DUAL_WATCH_PATH) is True

    def digital_voice_status(self) -> VoiceDemodStatus:
        """The current demodulator status, or the off-state record."""
        if not self.digital_voice_enabled:
            return self._voice_status_off()
        assert self._voice_demodulator is not None
        try:
            return self._read_voice_status(self._voice_demodulator)
        except Exception as exc:
            self._voice_provider_failed("status read", exc)
            return self._voice_status_off()

    @staticmethod
    def _voice_status_off() -> VoiceDemodStatus:
        return {"sync": False, "snr_db": None, "tune_hint": 0, "overloaded": False}

    @staticmethod
    def _read_voice_status(demodulator: VoiceDemodulator) -> VoiceDemodStatus:
        status = demodulator.status()
        return VoiceDemodStatus(
            sync=bool(status.get("sync", False)),
            snr_db=status.get("snr_db"),
            tune_hint=int(status.get("tune_hint", 0)),
            overloaded=bool(status.get("overloaded", False)),
        )

    def _voice_provider_failed(self, where: str, exc: Exception | None = None) -> None:
        """Drop FreeDV after a demodulator failure; the relay goes on.

        The relay never stops for a provider exception: FreeDV switches
        off, the failure is logged once per episode (at warning level,
        with the exception), the operator is told once through the
        notice callback, the state is published, and every client hears
        radio sound again.
        """
        demodulator, self._voice_demodulator = self._voice_demodulator, None
        if demodulator is not None:
            try:
                demodulator.close()
            except Exception as close_exc:
                logger.warning(
                    "audio: digital voice demodulator close failed",
                    exc_info=close_exc,
                )
        self._digital_voice_enabled = False
        self._voice_decode_key = None
        self._voice_status_last = self._voice_status_off()
        if not self._voice_failure_logged:
            self._voice_failure_logged = True
            logger.warning(
                "audio: digital voice provider failed (%s); "
                "FreeDV switched off, clients hear radio sound again",
                where,
                exc_info=exc,
            )
        self._notify_digital_voice_notice("provider_error")
        self._notify_digital_voice_change()

    def _notify_digital_voice_change(self) -> None:
        if self._on_digital_voice_change is None:
            return
        try:
            self._on_digital_voice_change()
        except Exception:
            logger.debug("audio: digital voice change callback failed", exc_info=True)

    def _notify_digital_voice_notice(self, key: str) -> None:
        """Tell the operator once per enable episode (MOR-3139).

        ``key`` names the episode (``provider_error``,
        ``receiver_not_in_stream``); repeats while the same instance
        stays switched on are silent.
        """
        if self._on_digital_voice_notice is None:
            return
        if self._voice_notice_sent == key:
            return
        self._voice_notice_sent = key
        try:
            self._on_digital_voice_notice(key)
        except Exception:
            logger.debug("audio: digital voice notice callback failed", exc_info=True)

    def _sample_voice_status(self) -> None:
        """Poll the demodulator status at most twice a second (MOR-3139).

        Called from the relay loop; a changed status publishes through the
        server callback, whose own broadcast throttle carries it to pages.
        """
        demodulator = self._voice_demodulator
        if demodulator is None:
            return
        now = time.monotonic()
        if now - self._voice_status_at < _DIGITAL_VOICE_STATUS_INTERVAL_S:
            return
        self._voice_status_at = now
        try:
            status = self._read_voice_status(demodulator)
        except Exception as exc:
            self._voice_provider_failed("status poll", exc)
            return
        if status != self._voice_status_last:
            self._voice_status_last = status
            self._notify_digital_voice_change()

    def _run_voice_demodulator(
        self, pcm_data: bytes, *, source_generation: int | None = None
    ) -> bytes | None:
        """Decode one relay packet's channel to speech (MOR-3139).

        Runs the enabled receiver's channel through the demodulator once
        per packet and returns the full interleaved frame with only that
        channel replaced. ``None`` when there is nothing to decode
        (switched off, Opus-native radio, or the requested receiver is
        not in the stream) — the caller then serves today's bytes. A
        format, decoded-receiver or source-generation change resets the
        decoder and the published status first.
        """
        demodulator = self._voice_demodulator
        if demodulator is None or not self._digital_voice_enabled:
            return None
        if self._radio_codec in (AudioCodec.OPUS_1CH, AudioCodec.OPUS_2CH):
            return None
        channel = self._digital_voice_stream_channel()
        if channel is None:
            # The wrong receiver must never be decoded: keep ordinary
            # audio and say so once per enable episode.
            self._notify_digital_voice_notice("receiver_not_in_stream")
            return None

        import numpy as np

        try:
            decode_key = (
                (self._radio_codec, self._sample_rate),
                self._digital_voice_receiver,
                source_generation,
            )
            if self._voice_decode_key != decode_key:
                # A fresh demodulator has nothing to reset.
                if self._voice_decode_key is not None:
                    demodulator.reset()
                    self._voice_status_last = self._voice_status_off()
                    self._notify_digital_voice_change()
                    if (
                        self._voice_demodulator is not demodulator
                        or not self._digital_voice_enabled
                    ):
                        # The synchronous state publish above re-read the
                        # demodulator: a status failure there already
                        # closed this instance, so there is nothing left
                        # to process.
                        return None
                self._voice_decode_key = decode_key
            channels = max(1, self._channels)
            source: np.ndarray[Any, np.dtype[np.int16]] = np.frombuffer(
                pcm_data, dtype="<i2"
            ).reshape(-1, channels)
            samples = source[:, channel].astype(np.float32) / 32768.0
            processed = demodulator.process(samples, self._sample_rate)
            if processed.shape != samples.shape or not np.isfinite(processed).all():
                raise ValueError("invalid digital voice PCM output")
            frame = source.copy()
            frame[:, channel] = np.clip(processed * 32768.0, -32768, 32767).astype(
                np.int16
            )
            return bytes(frame.tobytes())
        except Exception as exc:
            self._voice_provider_failed("PCM processing", exc)
            return None

    def record_client_stats(
        self,
        queue: asyncio.Queue[bytes],
        stats: dict[str, Any],
    ) -> None:
        """Record one client's latest self-reported link-quality (MOR-585).

        Latest-wins snapshot from the periodic ``audio_stats`` uplink
        (underruns, buffer depth, client-side drops).  Ignored for
        queues not (or no longer) subscribed, so a stats message racing
        a disconnect cannot leak per-client state.
        """
        client_id = id(queue)
        if client_id not in self._clients:
            return
        bounded = _bounded_audio_stats(stats)
        self._client_link_quality[client_id] = bounded
        category = bounded.get("microphoneCaptureError")
        if category is not None:
            self._last_capture_failure_category = category
        if bounded.get("rxSilentWhileFed") is True:
            self._rx_silent_while_fed = True
        self._adaptive_evaluate(client_id)

    def client_link_quality(self, queue: asyncio.Queue[bytes]) -> dict[str, Any]:
        """One client's link-quality snapshot (MOR-585, ADR §3.6).

        The latest client-reported ``audio_stats`` fields merged with the
        server-side ``ws_queue_drops`` counter (drop-oldest evictions of
        the bounded per-client WS queue).  This is the signal surface the
        step-19 adaptive egress codec controller and the ``rx.egress``
        taps read; nothing in this step consumes it.
        """
        client_id = id(queue)
        snapshot: dict[str, Any] = dict(self._client_link_quality.get(client_id, {}))
        if "playback" in snapshot:
            snapshot["playback"] = dict(snapshot["playback"])
        snapshot["ws_queue_drops"] = self._client_queue_drops.get(client_id, 0)
        return snapshot

    def capture_diagnostics(self) -> dict[str, Any]:
        """Last safe browser-reported failure, not a hardware or permission verdict."""
        return {
            "schemaVersion": 1,
            "lastFailureCategory": self._last_capture_failure_category,
        }

    def record_tx_no_frames(self, facts: TxInputFacts) -> None:
        """Retain the browser input of a transmission that ended with no
        frame (MOR-5829). Latest wins; kept for the process lifetime, like
        the capture failure category."""
        self._last_tx_no_frames_input = facts

    def tx_no_frames_input(self) -> TxInputFacts | None:
        """The retained no-frame transmission's browser input (MOR-5829).

        For the support report (``audio/audio.json``). Unlike
        :meth:`capture_diagnostics` it carries a device label and id, so it
        has no other reader.
        """
        return self._last_tx_no_frames_input

    def record_tx_stream(self, facts: TxStreamFacts) -> None:
        """Retain how a transmission went (MOR-5849). Latest wins; kept
        for the process lifetime, like the no-frame input above."""
        self._last_tx_stream = facts

    def last_tx_stream(self) -> TxStreamFacts | None:
        """The retained facts of the last ended transmission (MOR-5849).

        For the support report (``audio/audio.json``): counts only.
        """
        return self._last_tx_stream

    def playback_diagnostics(self) -> dict[str, Any]:
        """Anonymous, bounded latest self-reports from current subscriptions.

        Read synchronously on the server event loop. Revalidate retained data
        at this public boundary; legacy clients have no playback report. These
        counters do not establish freshness or audible speaker output.
        """
        clients: list[dict[str, Any]] = []
        reported = 0
        for client_id in self._clients:
            retained = self._client_link_quality.get(client_id)
            if not isinstance(retained, dict):
                continue
            playback = _bounded_audio_stats(retained).get("playback")
            if playback is None:
                continue
            reported += 1
            if len(clients) < 8:
                clients.append(playback)
        active = len(self._clients)
        return {
            "schemaVersion": 1,
            "rxSilentWhileFed": self._rx_silent_while_fed,
            "state": (
                "available"
                if reported
                else "no_playback_reports"
                if active
                else "no_clients"
            ),
            "activeClients": min(active, 0xFFFFFFFF),
            "reportedClients": min(reported, 0xFFFFFFFF),
            "omittedClients": min(max(reported - len(clients), 0), 0xFFFFFFFF),
            "clients": clients,
        }

    def count_send_skip(self, queue: asyncio.Queue[bytes]) -> None:
        """Count a frame its sender skipped because the link is congested.

        The same congestion signal as an eviction from the client queue.
        """
        client_id = id(queue)
        if client_id in self._clients:
            self._client_queue_drops[client_id] = (
                self._client_queue_drops.get(client_id, 0) + 1
            )

    def _adaptive_evaluate(self, client_id: int) -> None:
        """Run one adaptive controller step for one client (MOR-588).

        Called per ``audio_stats`` uplink and per relay-loop frame (the
        latter covers the server-side ``ws_queue_drops`` signal for
        clients whose stats uplink is absent or stalled). No-op for
        non-adaptive clients, so the flag-off path stays MOR-584 static.

        Evidence = either MOR-585 cumulative counter rising (client
        playback ``underruns``, server ``ws_queue_drops``). A degradation
        episode is continuous evidence with gaps shorter than the degrade
        window; PCM16→Opus fires once the rolling window contains the ADR
        §3.6 threshold (>= 3 underruns OR >= 5 queue drops), Opus→PCM16
        once no evidence arrives for the clean window — both gated by the
        dwell since the previous switch.
        """
        state = self._client_adaptive.get(client_id)
        if state is None:
            return
        if self._radio_codec in (AudioCodec.OPUS_1CH, AudioCodec.OPUS_2CH):
            return  # pass-through for everyone — nothing to adapt (#762)
        now = self._adaptive_monotonic()
        stats = self._client_link_quality.get(client_id, {})
        underruns = int(stats.get("underruns", 0))
        queue_drops = self._client_queue_drops.get(client_id, 0)
        underrun_delta = max(0, underruns - state.seen_underruns)
        queue_drop_delta = max(0, queue_drops - state.seen_queue_drops)
        evidence = underrun_delta > 0 or queue_drop_delta > 0
        state.seen_underruns = max(state.seen_underruns, underruns)
        state.seen_queue_drops = max(state.seen_queue_drops, queue_drops)
        if evidence:
            state.last_evidence = now
            if state.degrade_since is None:
                state.degrade_since = now
            state.degrade_samples.append((now, underrun_delta, queue_drop_delta))
            threshold_cutoff = now - self._adaptive_degrade_window_s
            threshold_samples = [
                sample
                for sample in state.degrade_samples
                if sample[0] >= threshold_cutoff
            ]
            rolling_underruns = sum(sample[1] for sample in threshold_samples)
            rolling_queue_drops = sum(sample[2] for sample in threshold_samples)
            if (
                rolling_underruns >= DEGRADE_UNDERRUN_THRESHOLD
                or rolling_queue_drops >= DEGRADE_QUEUE_DROP_THRESHOLD
            ):
                state.degrade_threshold_met = True
        elif (
            state.degrade_since is not None
            and state.last_evidence is not None
            and now - state.last_evidence > self._adaptive_degrade_window_s
        ):
            state.degrade_since = None  # episode over — evidence stopped
            state.degrade_samples.clear()
            state.degrade_threshold_met = False

        cutoff = now - self._adaptive_degrade_window_s
        state.degrade_samples = [
            sample for sample in state.degrade_samples if sample[0] >= cutoff
        ]
        if (
            not state.degrade_samples
            and state.degrade_since is not None
            and (
                state.last_evidence is None
                or now - state.last_evidence > self._adaptive_degrade_window_s
            )
        ):
            state.degrade_since = None

        dwell_ok = (
            state.last_switch is None
            or now - state.last_switch >= self._adaptive_dwell_s
        )
        if (
            state.codec == AUDIO_CODEC_PCM16
            and dwell_ok
            and state.degrade_since is not None
            and now - state.degrade_since >= self._adaptive_degrade_window_s
            and state.degrade_threshold_met
        ):
            self._adaptive_switch(client_id, state, AUDIO_CODEC_OPUS, now)
        elif (
            state.codec == AUDIO_CODEC_OPUS
            and dwell_ok
            and (
                state.last_evidence is None
                or now - state.last_evidence >= self._adaptive_clean_window_s
            )
        ):
            self._adaptive_switch(client_id, state, AUDIO_CODEC_PCM16, now)

    def _adaptive_switch(
        self, client_id: int, state: _AdaptiveEgressState, codec: int, now: float
    ) -> None:
        """Apply one adaptive codec switch (MOR-588).

        Changing ``state.codec`` re-routes ``_client_egress_codec`` and
        thereby the MOR-584 encoder pool: the next Opus frame lazily
        constructs a FRESH per-client transcoder; switching back to
        PCM16 tears the encoder down here. A fresh ``audio_format`` ack
        mirrors the new codec to the client.
        """
        state.codec = codec
        state.last_switch = now
        state.degrade_since = None
        state.degrade_samples.clear()
        state.degrade_threshold_met = False
        if codec != AUDIO_CODEC_OPUS:
            self._client_opus_transcoders.pop(client_id, None)
            self._client_opus_pcm_buffers.pop(client_id, None)
        logger.info(
            "audio-broadcaster: adaptive egress switch → %s (client=%d)",
            "opus" if codec == AUDIO_CODEC_OPUS else "pcm16",
            client_id,
        )
        self._send_format_ack(client_id)

    def _send_format_ack(self, client_id: int, *, requested_only: bool = False) -> None:
        """Send a fresh ``audio_format`` ack.

        Advisory and fire-and-forget, like the ``audio_start`` ack
        (MOR-584): the browser decodes from the per-frame header codec
        byte regardless; this only refreshes its negotiated-format view.
        Never blocks the relay loop — whole WS frames are written
        atomically, so a text send may interleave with the sender loop's
        binary frames but never corrupt them.
        """
        queue = self._clients.get(client_id)
        if queue is None or client_id not in self._client_ws:
            return

        async def _send() -> None:
            # A config or detach can run before this task gets its turn (MOR-5626).
            ws = self._client_ws.get(client_id)
            if ws is None or self._clients.get(client_id) is not queue:
                return
            if requested_only and not self._client_listening[client_id].requested:
                return
            payload = encode_json(
                {"type": "audio_format", **self.negotiated_rx_format(queue)}
            )
            try:
                await ws.send_text(payload)
            except Exception:
                logger.debug(
                    "audio-broadcaster: audio_format ack failed",
                    exc_info=True,
                )

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no running loop (sync test context) — ack is advisory
        task = loop.create_task(_send())
        self._ack_tasks.add(task)
        task.add_done_callback(self._ack_tasks.discard)

    def _digital_rx(self) -> bool:
        """Whether the listened receiver currently carries digital audio.

        Receiver routing mirrors ``_listening_voice_channels``: both
        receivers only on dual-RX routing, the single receiver alone on
        single-receiver profiles, otherwise the observed selected
        receiver — never an assumed one. A numeric data indication
        counts only as a real int above 0.
        """
        store = self._state_store
        if store is None:
            return False
        profile = getattr(self._radio, "profile", None)
        if (
            self._channels == 2
            and self._radio is not None
            and CAP_LAN_DUAL_RX_AUDIO_ROUTING in self._radio.capabilities
        ):
            receivers: tuple[str, ...] = ("MAIN", "SUB")
        elif isinstance(profile, RadioProfile) and profile.receiver_count == 1:
            receivers = ("MAIN",)
        else:
            active = derive_active_receiver_value(store)
            if active not in _LISTENING_RECEIVER_IDS:
                return False
            receivers = (active,)
        for receiver in receivers:
            for key in _LISTENING_RECEIVER_IDS.get(receiver, ()):
                mode = self._fresh_monitor_value(
                    FieldPath.active(key, "freq_mode", "mode")
                )
                data = self._fresh_monitor_value(
                    FieldPath.active(key, "freq_mode", "data_mode")
                )
                if type(data) is int and data > 0:
                    return True
                if isinstance(mode, str) and is_digital_mode_name(mode):
                    return True
        return False

    def _encode_client_rx_frame(
        self,
        client_id: int,
        pcm_data: bytes,
        frame_ms: int,
    ) -> list[tuple[int, int, bytes]]:
        """Apply ONE client's RX transport encoding after PCM consumers run.

        Sits downstream of the PCM spine (decode → DSP → tap fan-out):
        only network subscribers reach here. Local bus subscribers and
        taps consume PCM upstream and never touch these encoders.

        Returns 0..N ``(codec, frame_ms, payload)`` frames.  PCM16 and
        Opus-native pass-through stay strictly 1:1; Opus egress on PCM
        radios buffers s16le per client and emits exact 20 ms Opus
        frames (MOR-596) — radio packets are not Opus-frame-aligned, so
        per-packet encode raised ``AudioFormatError`` on every frame and
        silently fell back to PCM16.
        """
        if self._client_egress_codec(client_id) != AUDIO_CODEC_OPUS:
            return [(AUDIO_CODEC_PCM16, frame_ms, pcm_data)]
        if self._radio_codec in (AudioCodec.OPUS_1CH, AudioCodec.OPUS_2CH):
            # Opus-native passthrough: the radio's own packets go out
            # unchanged. ``frame_ms`` comes from a PCM length and is wrong for
            # them; only clients that use a profile or positions get the real
            # duration, so the bytes stay the same for all others.
            if client_id in self._rx_profiles or client_id in self._rx_timeline:
                duration_s, _ = _opus_timing(pcm_data) if pcm_data else (0.0, b"")
                header_ms = (
                    max(1, min(round(duration_s * 1000), 255))
                    if duration_s > 0
                    else frame_ms
                )
                return [(AUDIO_CODEC_OPUS, header_ms, pcm_data)]
            return [(AUDIO_CODEC_OPUS, frame_ms, pcm_data)]

        key = (self._sample_rate, self._channels, OPUS_EGRESS_FRAME_MS)
        frame_bytes = (
            self._sample_rate * OPUS_EGRESS_FRAME_MS // 1000 * self._channels * 2
        )
        pending = self._client_opus_pcm_buffers.setdefault(client_id, bytearray())
        # Keep uncommitted input until the entire batch succeeds. A failed
        # bitrate change must not discard a partial frame from the previous call.
        try:
            entry = self._client_opus_transcoders.get(client_id)
            if entry is None or entry[1] != key:
                entry = (
                    create_pcm_opus_transcoder(
                        sample_rate=self._sample_rate,
                        channels=self._channels,
                        frame_ms=OPUS_EGRESS_FRAME_MS,
                    ),
                    key,
                )
                self._client_opus_transcoders[client_id] = entry
            profile = self._rx_profiles.get(client_id)
            if profile is not None:
                # Opus-native radios never reach here — their packets
                # pass through unchanged above. The profile only picks
                # the PCM→Opus encoder bitrate below.
                digital = profile == "digital" or self._digital_rx()
                entry[0].set_opus_bitrate(128000 if digital else 64000)
            data = bytes(pending) + pcm_data
            complete = len(data) - len(data) % frame_bytes
            frames: list[tuple[int, int, bytes]] = []
            for start in range(0, complete, frame_bytes):
                opus = entry[0].pcm_to_opus(data[start : start + frame_bytes])
                frames.append((AUDIO_CODEC_OPUS, OPUS_EGRESS_FRAME_MS, opus))
            pending[:] = data[complete:]
            return frames
        except Exception as exc:
            if not self._browser_opus_warned:
                logger.warning(
                    "audio: browser Opus transcode unavailable, emitting PCM16: %s",
                    exc,
                )
                self._browser_opus_warned = True
            self._client_opus_transcoders.pop(client_id, None)
            self._client_opus_pcm_buffers.pop(client_id, None)
            if self._rx_profiles.pop(client_id, None) is not None:
                self._client_rx_codec[client_id] = AUDIO_CODEC_PCM16
                self._send_format_ack(client_id)
                if pending:
                    duration = max(
                        1,
                        len(pending) * 1000 // (2 * self._sample_rate * self._channels),
                    )
                    return [
                        (AUDIO_CODEC_PCM16, duration, bytes(pending)),
                        (AUDIO_CODEC_PCM16, frame_ms, pcm_data),
                    ]
            return [(AUDIO_CODEC_PCM16, frame_ms, pcm_data)]

    def _position_of(self, packet: _AudioPacketLike, sound: bytes) -> MediaSpan | None:
        """Where ``sound`` belongs, or ``None`` when that is not certain.

        It must still be the samples that the source stamped. Processing can
        return another number of them, and 8 bit codecs are counted wrongly
        here. The header holds the sample rate in hundreds of Hz.
        """
        span = packet.span
        if span is None or self._sample_rate % 100:
            return None
        if self._radio_codec in (AudioCodec.OPUS_1CH, AudioCodec.OPUS_2CH):
            return span
        if self._radio_codec in (AudioCodec.PCM_1CH_8BIT, AudioCodec.PCM_2CH_8BIT):
            return None
        spare = len(sound) - span.samples * 2 * self._channels
        # Only silence comes in units that can be longer than their place.
        return span if spare == 0 or (packet.concealed and spare > 0) else None

    def _encode_timed_rx_frames(
        self,
        client_id: int,
        pcm_data: bytes,
        frame_ms: int,
        span: MediaSpan,
    ) -> list[tuple[int, int, bytes, int]]:
        """:meth:`_encode_client_rx_frame`, with the position of each frame.

        A partial Opus input that the packet does not continue is dropped, so
        no frame holds sound from both sides of a gap.
        """
        if self._radio_codec in (AudioCodec.OPUS_1CH, AudioCodec.OPUS_2CH):
            return [
                (*frame, span.start)
                for frame in self._encode_client_rx_frame(client_id, pcm_data, frame_ms)
            ]
        sample_bytes = 2 * self._channels
        # A concealed unit can reach into the next one.
        pcm_data = pcm_data[: span.samples * sample_bytes]
        pending = self._client_opus_pcm_buffers.get(client_id)
        if self._rx_timeline[client_id] != (span.generation, span.start):
            # The encoder holds a few milliseconds of the old side as well.
            self._client_opus_transcoders.pop(client_id, None)
            if pending:
                pending.clear()
        start = span.start - len(pending or b"") // sample_bytes
        self._rx_timeline[client_id] = (span.generation, span.start + span.samples)
        frames = self._encode_client_rx_frame(client_id, pcm_data, frame_ms)
        if frames and frames[0][0] == AUDIO_CODEC_PCM16:
            # After a failure of the encoder the partial input may be gone.
            held = sum(len(frame[2]) for frame in frames) - len(pcm_data)
            start = span.start - held // sample_bytes
        timed: list[tuple[int, int, bytes, int]] = []
        for codec, header_ms, payload in frames:
            timed.append((codec, header_ms, payload, start))
            start += (
                self._sample_rate * header_ms // 1000
                if codec == AUDIO_CODEC_OPUS
                else len(payload) // sample_bytes
            )
        return timed

    async def _apply_phones_mix_off(self) -> None:
        """Force Phones L/R Mix = OFF so the LAN stream is separated stereo.

        Dual-RX routing contract (#792, epic #787): the frontend recovers
        ``focus`` × ``split_stereo`` by gating the splitter's L=MAIN /
        R=SUB outputs.  If the radio was left in Mix ON from a prior
        session or from the physical menu, it pre-sums the receivers
        before LAN transmission and the frontend can no longer isolate
        a single receiver.  Send 0x1A 05 00 72 00 once per relay start
        so new sessions always begin in a predictable state.

        Gated on the ``lan_dual_rx_audio_routing`` capability.  Declared
        only on IC-7610 — IC-9700 also has ``receiver_count=2`` but its
        menu layout does not include ``0x1A 05 00 72``, and FTX-1 runs
        on Yaesu CAT which has no ``send_civ`` at all.  Sending this
        CI-V on either would silent-NAK (IC-9700) or raise AttributeError
        (FTX-1).  Issue #799.
        """
        if not self._radio:
            return
        if CAP_LAN_DUAL_RX_AUDIO_ROUTING not in self._radio.capabilities:
            return
        try:
            await self._radio.send_civ(  # type: ignore[attr-defined]
                0x1A,
                sub=0x05,
                data=bytes([0x00, 0x72, 0x00]),
                wait_response=False,
            )
            logger.info("audio-broadcaster: Phones L/R Mix = OFF sent (1A 05 00 72 00)")
        except Exception:
            logger.warning(
                "audio-broadcaster: Phones L/R Mix init failed", exc_info=True
            )

    async def _start_relay(self) -> None:
        if self._radio is None:
            return
        radio = self._radio
        self._rx_start_attempt += 1
        attempt = self._rx_start_attempt
        source: object | None = None
        try:
            route = self._resolve_rx_route()
            if route is None:
                return
            route_kind, source = route
            failure = self._rx_start_failure
            if (
                failure is not None
                and failure[0] is radio
                and failure[1] is source
                and failure[2].reason == "audio_library_missing"
            ):
                return
            await self._apply_phones_mix_off()
            if route_kind == "session":
                # Session-routed RX demand (MOR-608, ADR §3.2 option a):
                # subscribing through the radio-owned AudioSession registers
                # this relay's demand (session leaves IDLE → RX_ONLY), so
                # the MOR-581 health watchdog covers browser-only listeners
                # and reconnects go through ``AudioSession.reestablish()``.
                # Mirrors the MOR-580 TX-lease pattern in AudioHandler.
                subscription = await route[1].subscribe_rx("web-audio")
            else:
                # Legacy bus path for radios without a session (bare test
                # doubles, not-yet-migrated backends).
                subscription = cast(_AudioBus, source).subscribe(name="web-audio")
                await subscription.start()
            if not self._rx_start_current(attempt, radio, source):
                if isinstance(subscription, RxSubscription):
                    await subscription.release()
                else:
                    subscription.stop()
                return
            self._subscription = subscription
            # Starting RX can settle the native format. Read it from the active
            # route before acknowledging or building any listening pipelines.
            self._refresh_codec_state(first=True)
            self._codec_stale = False
            self._refresh_listening_clients(first=True)
            if self._rx_start_failure is not None:
                # A retry succeeded where the previous attempt failed
                # (MOR-4279): the retained failure is dropped and control
                # clients learn the record recovered — a tap-only relay
                # has no client-count change that would carry the news.
                self._rx_start_failure = None
                self._notify_rx_start_status_change()
            self._relay_task = asyncio.create_task(self._relay_loop())
        except Exception as exc:
            if source is not None and not self._rx_start_current(
                attempt, radio, source
            ):
                return
            if audio_start_failure_reason(exc) != "audio_library_missing":
                logger.exception("audio-broadcaster: failed to start relay")
            await self._release_subscription()
            if source is not None:
                detail = classify_audio_start_failure(exc)
                if detail.reason == "device_access_denied":
                    # P22: the refusal code is the one actionable detail the
                    # frame must not carry (MOR-3823), so it goes to the
                    # server log, which the support report bundles.
                    logger.warning(
                        "audio-broadcaster: RX start refused: radio audio "
                        "device access denied (code %s); another program is "
                        "using it or Windows privacy settings block it",
                        audio_start_failure_access_code(exc),
                    )
                if detail.reason == "other" and serial_identity_hold(radio) is not None:
                    # MOR-4858: connection-state precedence. The
                    # connect-time identity hold owns the radio (a
                    # powered-off rig whose serial port is open but whose
                    # identity read never answered), so an unclassified
                    # failure is reported as the known not-connected
                    # state rather than an unknown audio problem. That
                    # also covers an unrelated unclassified failure that
                    # lands during the hold: the hold is the only
                    # connection evidence Core has. Classified reasons
                    # keep their own (more specific) category.
                    detail = replace(detail, reason="radio_not_connected")
                if (
                    detail.listed is None
                    and detail.reason not in _CANDIDATES_NOT_LISTED
                ):
                    # MOR-5389: the failure carried no offer, so the OS is
                    # asked what it lists now. The radio or source may have
                    # been replaced while it answered: a retired attempt
                    # records nothing.
                    listed = await self._listed_audio_candidates()
                    if not self._rx_start_current(attempt, radio, source):
                        return
                    detail = replace(detail, listed=listed)
                self._rx_start_failure = (radio, source, detail)
                self._notify_rx_start_status_change()
                await self._notify_relay_start_failure(
                    exc, reason=detail.reason, holder=detail.holder
                )
            else:
                await self._notify_relay_start_failure(exc)

    async def _notify_relay_start_failure(
        self,
        exc: Exception,
        *,
        reason: AudioStartFailureReason | None = None,
        holder: str | None = None,
        client: Connection | None = None,
    ) -> None:
        """Surface a relay/RX start failure to connected WS clients (MOR-582).

        Without this the browser was told nothing and waited on dead air
        forever (ADR §3.4 problem P2: "subscribed" with zero frames). Reuses
        the handler's error envelope shape: ``{"type": "error", "message"}``.

        MOR-3823: the frame never carries exception text — host-side refusal
        detail ("select explicit RX/TX devices") is meaningless to a remote
        client. ``message`` keeps the fixed prefix the frontend matches on
        and appends the category token or fixed library-install guidance;
        the category token rides in
        ``reason`` so clients can branch without parsing the message. The one
        extra detail is ``holder``, the executable file name of the program
        holding the device, on the ``device_in_use`` category only (MOR-4030).
        """
        if not self._client_ws:
            return
        # MOR-4858: the caller passes the admission's effective category so
        # the frame and the retained ``audioReceive`` fact agree (the
        # radio-not-connected override is known only where the radio is).
        # Without an override the frame classifies the exception itself,
        # exactly as before.
        if reason is None:
            reason = audio_start_failure_reason(exc)
        if holder is None:
            holder = audio_start_failure_holder(exc)
        detail_reason = classify_audio_start_failure(exc).detail_reason
        known_cause = reason == "device_in_use" and detail_reason != "device_in_use"
        payload = encode_json(
            {
                "type": "error",
                "message": "audio_start: RX audio failed to start: "
                + (
                    AudioLibraryMissingError.MESSAGE
                    if reason == "audio_library_missing"
                    else reason
                ),
                "reason": reason,
                # The holding program's file name for the in-use category only.
                **({"holder": holder} if holder else {}),
                # MOR-6256: the cause behind the in-use category when it says
                # more than "in use"; a plain in-use frame stays as before.
                **({"detailReason": detail_reason} if known_cause else {}),
            }
        )
        for ws in [client] if client is not None else list(self._client_ws.values()):
            try:
                await ws.send_text(payload)
            except Exception:
                logger.debug(
                    "audio-broadcaster: failed to notify client of RX start failure",
                    exc_info=True,
                )

    def _monitor_squelch_closed(self) -> bool:
        store = self._state_store
        profile = getattr(self._radio, "profile", None)
        if store is None or not isinstance(profile, RadioProfile):
            return False
        acquisition = profile.state_acquisition
        if (
            acquisition is None
            or not acquisition.capability_for(_MAIN_DCD_PATHS[0]).can_poll
        ):
            return False

        if profile.receiver_count > 1:
            # A mixed or ambiguous stream cannot use MAIN's status for SUB.
            if self._channels != 1 or derive_active_receiver_value(store) != "MAIN":
                return False
            if self._fresh_monitor_value(_DUAL_WATCH_PATH) is not False:
                return False

        if self._fresh_monitor_value(*_MAIN_DCD_PATHS) is not False:
            return False
        # FM's reported squelch also governs LIVE when DATA is enabled.
        return self._fresh_monitor_value(*_MAIN_MODE_PATHS) in ("FM", "FM-N")

    def _fresh_monitor_value(self, *paths: FieldPath) -> object:
        store = self._state_store
        assert store is not None
        for path in paths:
            try:
                field = store.field(path)
            except KeyError:
                continue
            if field.freshness is FreshnessState.FRESH:
                return field.value
        return None

    async def _relay_loop(self) -> None:
        """Read packets from AudioBus subscription and fan out to WS clients."""
        if self._subscription is None:
            return
        try:
            async for pkt in self._subscription:
                if pkt is None:
                    continue
                if self._codec_stale:
                    self._refresh_codec_state()
                    self._codec_stale = False
                if self._seq < 3 or self._seq % 500 == 0:
                    logger.info(
                        "audio: rx packet #%d, web_codec=0x%02x, data=%d bytes",
                        self._seq,
                        self._web_codec,
                        len(pkt.data),
                    )

                # Decode audio data if needed
                audio_data = pkt.data
                if self._radio_codec in (AudioCodec.ULAW_1CH, AudioCodec.ULAW_2CH):
                    try:
                        audio_data = decode_ulaw_to_pcm16(audio_data)
                    except Exception as e:
                        logger.warning("audio: failed to decode ulaw data: %s", e)
                        # Fall back to original data
                        audio_data = pkt.data

                # Apply DSP pipeline if configured (operates on s16le PCM).
                # Opus-native radios bypass DSP to avoid decode + re-encode
                # quality loss on the wire; see issue #762 for the design
                # note and ``_maybe_warn_dsp_opus_gate`` for the one-shot
                # warning that surfaces this asymmetry to the operator.
                if self._dsp_pipeline is not None and self._radio_codec not in (
                    AudioCodec.OPUS_1CH,
                    AudioCodec.OPUS_2CH,
                ):
                    try:
                        audio_data = self._dsp_pipeline.process_bytes(
                            audio_data, self._sample_rate
                        )
                    except Exception:
                        logger.debug("audio: dsp pipeline error", exc_info=True)

                # Fan out PCM data to all registered taps (FFT scope, analyzers, etc.).
                # Opus-native radios do not feed taps — consumers get silence.
                # Same rationale as the DSP gate above.  Issue #762.
                if self._tap_registry.active and self._radio_codec not in (
                    AudioCodec.OPUS_1CH,
                    AudioCodec.OPUS_2CH,
                ):
                    # MOR-5865: a PCM tap that reads the bytes as mono names
                    # its channel. On a two-channel stream the left channel is
                    # MAIN and the right one is SUB (the LAN contract above
                    # keeps Phones Mix OFF, L=MAIN / R=SUB): the scope reads
                    # MAIN, the CW tuner the receiver it corrects, and a tap
                    # that names none gets the stream as it comes. Interleaved
                    # samples read as mono land every peak at half its
                    # frequency.
                    self._tap_registry.feed(audio_data, self._channels)

                # Digital voice (MOR-3139): decode the enabled receiver's
                # channel once per packet, on the shared PCM after DSP and
                # tap fan-out and BEFORE the monitor squelch (an SSB squelch
                # would cut a weak digital signal). The demodulator is fed
                # whenever FreeDV is on and the relay runs — even with no
                # flagged listener yet — so the panel keeps showing live
                # state ("Hear radio" clears ``rx_digital_voice`` while
                # FreeDV stays on). Only listeners whose ``audio_start``
                # carried ``rx_digital_voice: true`` hear the speech;
                # everyone else keeps today's bytes.
                voice_frame: bytes | None = None
                if self.digital_voice_enabled:
                    span = pkt.span
                    voice_frame = self._run_voice_demodulator(
                        audio_data,
                        source_generation=(
                            getattr(span, "generation", None)
                            if span is not None
                            else None
                        ),
                    )

                if (
                    self._clients
                    and self._radio_codec
                    not in (AudioCodec.OPUS_1CH, AudioCodec.OPUS_2CH)
                    and self._monitor_squelch_closed()
                ):
                    audio_data = bytes(len(audio_data))

                # frame_ms is derived from the actual payload size (issue #765).
                # The hardcoded 20 ms here was the root cause of the 2026-04-16
                # companion crash (epic #764): IC-7610 dispatches 1364-byte PCM16
                # mono packets ~= 14.2 ms, not 20 ms, and downstream consumers
                # trusted the label.  Browser ignores frame_ms (rx-player.ts
                # sizes buffers from payload); companion + native clients need
                # the header to match reality.  See protocol.py docstring.
                _bytes_per_sample = 2
                _denom = max(1, self._sample_rate * self._channels * _bytes_per_sample)
                _frame_ms = max(1, min((len(audio_data) * 1000) // _denom, 255))
                # Per-client egress encode (MOR-584): the PCM spine above
                # (decode → DSP → taps) is shared; from here each browser
                # WS client gets its own negotiated wire codec.  Pass-
                # through payloads (PCM16, Opus-native) reuse one cached
                # frame per codec and header duration and stay strictly 1:1; Opus transcodes
                # are per-client and N:M — the reframing accumulator may
                # emit 0..N exact 20 ms frames per radio packet (MOR-596),
                # legacy clients use the source seq, profiled clients count wire frames.
                shared_frames: dict[tuple[int, int], bytes] = {}
                dead_ids: list[int] = []
                for client_id, q in list(self._clients.items()):
                    ws = self._client_ws.get(client_id)
                    if ws is not None and not ws.is_alive():
                        dead_ids.append(client_id)
                        continue
                    # Adaptive controller step (MOR-588): no-op unless the
                    # client opted into adaptation on a flag-on broadcaster.
                    if self._client_adaptive:
                        self._adaptive_evaluate(client_id)
                    # Listening providers preserve sample count, so frame
                    # duration still describes the processed PCM payload.
                    if voice_frame is not None and self._client_digital_voice.get(
                        client_id, False
                    ):
                        # A digital-voice listener hears the speech with no
                        # listening noise suppression on top, and the monitor
                        # squelch (applied to ``audio_data`` above) does not
                        # mute it.
                        processed = voice_frame
                    else:
                        processed = self._process_client_listening(
                            client_id, audio_data
                        )
                    span = None
                    if client_id in self._rx_timeline:
                        span = self._position_of(pkt, processed)
                        if span is None:  # nothing with a position continues this
                            self._rx_timeline[client_id] = (0, 0)
                        elif pkt.concealed and self._radio_codec in (
                            AudioCodec.OPUS_1CH,
                            AudioCodec.OPUS_2CH,
                        ):
                            # An Opus packet put in for a lost one decodes to its
                            # own length, not to that of the gap. The positions
                            # show the gap.
                            continue
                    out_frames: Sequence[tuple[int, int, bytes, int | None]] = (
                        [
                            (*plain, None)
                            for plain in self._encode_client_rx_frame(
                                client_id, processed, _frame_ms
                            )
                        ]
                        if span is None
                        else self._encode_timed_rx_frames(
                            client_id, processed, _frame_ms, span
                        )
                    )
                    for codec, hdr_frame_ms, payload, start in out_frames:
                        sequence = self._rx_wire_seq.get(client_id)
                        shared = (
                            sequence is None and start is None and payload is audio_data
                        )
                        if sequence is None:
                            sequence = self._seq
                        else:
                            self._rx_wire_seq[client_id] = (sequence + 1) & 0xFFFF
                        frame = (
                            shared_frames.get((codec, hdr_frame_ms)) if shared else None
                        )
                        if span is not None and start is not None:
                            frame = encode_timed_rx_frame(
                                codec,
                                sequence,
                                self._sample_rate,
                                self._channels,
                                hdr_frame_ms,
                                payload,
                                incarnation=_RX_TIMELINE_INCARNATION,
                                generation=span.generation,
                                start=start,
                            )
                        elif frame is None:
                            frame = encode_audio_frame(
                                MSG_TYPE_AUDIO_RX,
                                codec,
                                sequence,
                                self._sample_rate // 100,
                                self._channels,
                                hdr_frame_ms,
                                payload,
                            )
                            if shared:
                                shared_frames[codec, hdr_frame_ms] = frame
                        try:
                            q.put_nowait(frame)
                        except asyncio.QueueFull:
                            # Drop-oldest eviction: count it per client —
                            # this is the server-side WS congestion signal
                            # for the adaptive egress codec controller
                            # (MOR-585, ADR §3.6 detection-signals table).
                            self._client_queue_drops[client_id] = (
                                self._client_queue_drops.get(client_id, 0) + 1
                            )
                            try:
                                q.get_nowait()
                            except asyncio.QueueEmpty:
                                pass
                            try:
                                q.put_nowait(frame)
                            except asyncio.QueueFull:
                                pass
                self._seq = (self._seq + 1) & 0xFFFF
                if self.digital_voice_enabled:
                    self._sample_voice_status()
                for client_id in dead_ids:
                    self._drop_client(client_id)
                    logger.info("audio-broadcaster: removed dead client during relay")
                if dead_ids:
                    self._notify_client_count_change()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("audio-broadcaster: relay loop error")

    async def _release_subscription(self) -> None:
        """Release the RX source handle, whichever path owns it (MOR-608).

        Session-routed handles drop their RX demand via the ASYNC
        ``RxSubscription.release()`` (serialized by the session lock);
        legacy bus handles keep the sync ``stop()``. Awaiting the release
        while holding the broadcaster ``_lock`` is safe: the session lock
        and ``_lock`` are distinct and the session never calls back into
        the broadcaster, so there is no inverse acquisition order.

        The handle is cleared only AFTER the release completes (MOR-4676):
        a cancel landing while the release waits on the session lock
        leaves the handle registered — ``release()`` is idempotent, so the
        retry finishes the drop instead of leaking a demand no handle can
        release.
        """
        subscription = self._subscription
        if subscription is None:
            return
        if isinstance(subscription, RxSubscription):
            await subscription.release()
        else:
            subscription.stop()
        self._subscription = None

    async def _stop_relay(self) -> None:
        self._rx_start_attempt += 1
        if self._relay_task is not None:
            self._relay_task.cancel()
            try:
                await self._relay_task
            except asyncio.CancelledError:
                pass
            self._relay_task = None
        await self._release_subscription()
        # Digital voice (MOR-3139): the relay fed the demodulator, so a
        # stopped relay leaves stale decoder state behind and the published
        # status would keep its last values (for example sync true). Reset
        # the demodulator and publish the off-signal status; the FreeDV
        # switch itself stays as the operator left it, so a temporary
        # stop stays restartable. A demodulator whose reset fails is
        # faulty: switch that instance off instead of keeping it.
        if self._voice_demodulator is not None:
            try:
                self._voice_demodulator.reset()
            except Exception as exc:
                self._voice_provider_failed("relay stop reset", exc)
            else:
                self._voice_status_last = self._voice_status_off()
                self._notify_digital_voice_change()
        logger.info("audio-broadcaster: relay stopped")


class AudioHandler:
    """Handler for the /api/v1/audio WebSocket channel.

    Streams RX audio from the radio to the browser as binary audio frames,
    and accepts TX audio frames from the browser to push to the radio.

    Control flow:
        Client sends JSON text: ``audio_start`` / ``audio_stop``
        Server sends binary audio frames continuously while RX is active.
        Client sends binary Opus frames while TX is active (after PTT on).

    Args:
        ws: Established WebSocket connection.
        radio: Radio protocol instance (may be None).
        broadcaster: Optional RX audio broadcaster.
        tx_gate: Optional async predicate — ``True`` means a browser TX
            frame may reach the radio. The server passes its managed TX
            predicate (``rigplane.runtime.tx_gate.tx_gate_open``, MOR-2863),
            so mic audio flows only while RigPlane holds the key: managed
            intent keyed or a fresh ``ObservedPtt.ON`` (MOR-2870). ``None``
            leaves the handler ungated (direct-construction test doubles).
        server: Optional WebServer owning the session notification bus;
            with the controller ticket it carries the MOR-4602 TX operator
            toasts to this channel's session control channel.
    """

    def __init__(
        self,
        ws: Connection,
        radio: "Radio | None",
        broadcaster: "AudioBroadcaster | None" = None,
        tx_gate: Callable[[], Awaitable[bool]] | None = None,
        controller: ControllerAuthority | None = None,
        controller_ticket: ControllerTicket | None = None,
        controller_audio_source: object | None = None,
        controller_audio_loss: Callable[[ControllerTicket, object], Awaitable[None]]
        | None = None,
        controller_track_stop: Callable[[Awaitable[None]], Awaitable[None]]
        | None = None,
        managed_tx_authority: ManagedTxAuthority | None = None,
        server: Any = None,
        on_audio_start: AudioStartHook | None = None,
    ) -> None:
        self._ws = ws
        self._radio = radio
        self._broadcaster = broadcaster
        self._tx_gate = tx_gate
        self._server = server
        self._controller = controller
        self._controller_ticket = controller_ticket
        self._controller_audio_source = controller_audio_source
        self._controller_audio_loss = controller_audio_loss
        self._controller_track_stop = controller_track_stop
        self._managed_tx_authority = managed_tx_authority
        self._on_audio_start = on_audio_start
        self._controller_claimed = False
        self._rx_active = False
        self._tx_active = False
        # Page microphone stream (MOR-7091): False is the legacy stream.
        self._tx_from_mic: bool = False
        # TX lease on the radio-owned AudioSession singleton (MOR-580,
        # ADR §3.3). None when the radio lacks a session (legacy direct
        # path) or when TX is not active.
        self._tx_lease: TxLease | None = None
        self._tx_facts: BrowserTxAudioFacts | None = None
        # Per-key counters for once-per-frame TX warnings (MOR-1788), applied
        # by ``_warn_tx_throttled``; cleared at every TX session start.
        self._tx_warn_counts: dict[str, int] = {}
        # Per-transmission TX frame accounting (MOR-4602): reset at every
        # TX start by ``_reset_tx_frame_accounting``.
        self._tx_frames_received = 0
        self._tx_frames_pushed = 0
        self._tx_drop_streak = 0
        self._tx_drop_notified = False
        # What the browser opened as its TX input (MOR-5829): the
        # ``audio_tx_input`` uplink, sent right after ``audio_start`` and
        # kept for the transmission so a zero-frame stop can name it.
        self._tx_input_facts: TxInputFacts | None = None
        # MOR-5849: the browser's 16-bit frame sequence, read from the
        # frame header; reset at every TX start by
        # ``_reset_tx_frame_accounting``.
        self._tx_seq = _TxFrameSequence()
        # MOR-5849: the station's TX output underruns over the
        # transmission, read per TX-carrying stream instance; reset at
        # every TX start by ``_reset_tx_frame_accounting``.
        self._tx_output_underruns = _TxOutputUnderruns()
        self._tx_stop_lock = asyncio.Lock()
        self._seq: int = 0
        self._last_logged_capture_category: str | None = None
        # MOR-4740: the "playback silent while fed" diagnostic log fires at
        # most once per session (connection), like the capture category.
        self._rx_silent_logged = False
        self._frame_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._done = asyncio.Event()
        # Opus decoder for TX when radio uses PCM codec.
        # Created lazily on TX start so we pass the radio's negotiated sample rate
        # (otherwise a 24 kHz radio silently drops TX audio decoded at 48 kHz — #691).
        self._transcoder: PcmOpusTranscoder | None = None
        self._transcoder_rate: int = 0

    async def run(self) -> None:
        """Run the audio channel lifecycle.

        Reader and sender run as concurrent tasks. When EITHER exits
        (WS close, send timeout, error), the other is cancelled and
        cleanup (unsubscribe from broadcaster) runs unconditionally.
        """
        reader = asyncio.create_task(self._reader_loop(), name="audio-reader")
        sender = asyncio.create_task(self._sender_loop(), name="audio-sender")
        try:
            # Wait for the first task to finish — then cancel the other
            done, pending = await asyncio.wait(
                {reader, sender}, return_when=asyncio.FIRST_COMPLETED
            )
            await self._fence_controller_audio()
            # Log which task exited first
            for task in done:
                exc = task.exception() if not task.cancelled() else None
                if exc:
                    logger.warning(
                        "audio: %s exited with error: %s", task.get_name(), exc
                    )
                else:
                    logger.debug("audio: %s exited normally", task.get_name())
            # Cancel the remaining task and close WS to unblock any stuck recv()
            for task in pending:
                task.cancel()
            # Close WS to ensure recv() in reader raises EOF. Bounded: an
            # unbounded close() awaits drain(), which can wedge against a
            # saturated buffer and a peer that stopped reading (MOR-1429
            # review); fall back to a hard abort() (never blocks).
            try:
                await asyncio.wait_for(
                    self._ws.close(1001, "peer task exited"), timeout=1.0
                )
            except Exception:
                self._ws.abort()
            for task in pending:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        except asyncio.CancelledError:
            logger.info("audio: handler cancelled")
            reader.cancel()
            sender.cancel()
            raise
        except Exception:
            logger.exception("audio: handler error")
            reader.cancel()
            sender.cancel()
        finally:
            self._done.set()
            await self._fence_controller_audio()
            for task in (reader, sender):
                if not task.done():
                    task.cancel()
            await asyncio.gather(reader, sender, return_exceptions=True)
            await self._stop_rx()
            await self._stop_tx(
                reason="handler exit",
                timeout=_TX_CLEANUP_STOP_TIMEOUT_SECONDS,
                suppress_errors=True,
            )
            logger.info("audio: handler finished")

    async def _reader_loop(self) -> None:
        """Read control messages and TX audio from client."""
        try:
            while True:
                opcode, payload = await self._ws.recv()
                if opcode == WS_OP_TEXT:
                    try:
                        msg = decode_json(payload.decode("utf-8"))
                    except ValueError:
                        continue
                    await self._handle_control(msg)
                elif opcode == WS_OP_BINARY:
                    # TX audio frame from browser
                    await self._handle_tx_audio(payload)
        except EOFError as exc:
            logger.info("audio: reader EOF: %s", exc)
        except asyncio.IncompleteReadError as exc:
            logger.info("audio: reader incomplete: %s", exc)

    async def _handle_control(self, msg: dict[str, Any]) -> None:
        """Handle audio_start / audio_stop messages."""
        msg_type = msg.get("type", "")
        # Browser self-reports stay at DEBUG: the periodic audio_stats
        # (~1.5 s per client, MOR-585) and the audio_tx_input facts with
        # their device label (MOR-5829). Their content reaches the support
        # report through their own structured lines; everything else keeps
        # the established INFO trace.
        self_report = msg_type in ("audio_stats", "audio_tx_input")
        logger.log(
            logging.DEBUG if self_report else logging.INFO,
            "audio: control msg: %s",
            _bounded_audio_stats(msg) if msg_type == "audio_stats" else msg,
        )
        direction = msg.get("direction", "rx")

        if msg_type == "audio_start":
            if direction == "rx":
                suppression = parse_rx_noise_suppression_request(msg)
                if suppression is None:
                    await self._send_rx_noise_suppression_type_error(msg)
                    return
                identity = _parse_client_identity(msg)
                if self._on_audio_start is not None:
                    await self._on_audio_start("rx", identity)
                await self._start_rx(
                    preferred_rx_codec=_parse_preferred_rx_codec(msg),
                    rx_opus_profile=_rx_opus_profile(msg),
                    rx_timeline=_rx_timeline_enabled(msg),
                    identity=identity,
                    rx_noise_suppression=suppression["rx_noise_suppression"],
                    listening_settings=suppression.get("settings", ListeningSettings()),
                    listening_focus=_parse_listening_focus(msg) or "both",
                    rx_digital_voice=parse_rx_digital_voice_request(msg),
                )
            elif direction == "tx":
                if self._on_audio_start is not None:
                    await self._on_audio_start("tx", None)
                if self._controller is not None and self._controller_ticket is not None:
                    try:
                        self._controller.validate(self._controller_ticket)
                        if self._controller_ticket.remote:
                            self._controller.claim_audio(
                                self._controller_ticket, self._controller_audio_source
                            )
                            self._controller_claimed = True
                    except ControllerError as exc:
                        await self._send_error(exc.code)
                        return
                was_active = self._tx_active or self._tx_lease is not None
                previous_facts = self._tx_facts
                from_mic = parse_audio_tx_source(msg) is not None
                try:
                    facts = browser_tx_audio_facts(self._radio)
                    transcoder_ready = facts.codec != AudioCodec.PCM_1CH_16BIT or (
                        self._ensure_tx_transcoder()
                    )
                except BaseException:
                    await self._abort_tx_start(previous_facts, was_active)
                    raise
                if not facts.available:
                    await self._abort_tx_start(previous_facts, was_active)
                    logger.warning("audio: TX start refused — TX audio unavailable")
                    await self._send_error("audio_start: TX audio unavailable")
                    return
                if not transcoder_ready:
                    # MOR-1173: a missing Opus→PCM transcoder must not deny the
                    # whole session.  ``audio_start`` cannot know which codec the
                    # browser will actually send, and browser PCM16 → radio PCM16
                    # is forwarded in ``_handle_tx_audio`` with no transcoder at
                    # all — ``tx-mic.ts`` deliberately falls back to PCM16 where
                    # WebCodecs is unreliable.  The real hazard, a browser Opus
                    # frame with no decoder, is already dropped fail-closed per
                    # frame (``action=dropped_no_transcoder``, #1569), so arm the
                    # session and let that guard do its job.  Warn loudly so an
                    # operator can still diagnose a missing native opus codec.
                    logger.warning(
                        "audio: TX Opus decoder unavailable at %d Hz "
                        "(native opus codec missing?) — browser PCM16 TX still "
                        "works, browser Opus TX frames will be dropped",
                        self._tx_sample_rate(),
                    )
                assert facts.lifecycle is not None
                start = facts.lifecycle[0]
                try:
                    if facts.path == "session":
                        if self._tx_lease is None or self._tx_lease.released:
                            self._tx_lease = await start("web")
                            self._tx_lease.never_waits = True
                    elif facts.path == "pcm":
                        await start(sample_rate=self._tx_sample_rate())
                    else:
                        await start()
                except RuntimeError as exc:
                    if _is_benign_tx_restart(exc):
                        logger.info("audio: TX already started by poller, reusing")
                    else:
                        await self._abort_tx_start(previous_facts, was_active)
                        refusal = tx_device_refusal(exc)
                        if refusal is not None:
                            # MOR-6241: the station lists no playback device
                            # for the radio. Said on the open socket; receive
                            # on it goes on. The reason is typed, never a
                            # device name.
                            logger.warning(
                                "audio: TX start refused — the radio's "
                                "transmit audio device was not found "
                                "(reason=%s)",
                                refusal["reason"],
                            )
                            await self._send_json(refusal)
                            return
                        raise
                except BaseException:
                    await self._abort_tx_start(previous_facts, was_active)
                    raise
                self._tx_facts = facts
                # Clear the MOR-1788 warning counters so a recurrence is
                # never hidden by an earlier session's backlog.
                self._tx_warn_counts.clear()
                if not was_active:
                    # A genuinely new transmission zeroes the frame
                    # accounting (MOR-4602); a duplicate ``audio_start``
                    # on a live transmission keeps its totals — it is the
                    # same transmission, not a new one.
                    self._reset_tx_frame_accounting()
                self._tx_active = True
                self._tx_from_mic = from_mic
                logger.info("audio: TX active")
                await self._send_tx_format(transcoder_ready)
        elif msg_type == "audio_stop":
            if direction == "rx":
                await self._stop_rx()
            elif direction == "tx":
                await self._stop_tx(reason="client request", force=True)
        elif msg_type == "audio_config":
            suppression = parse_rx_noise_suppression_request(msg)
            if suppression is None:
                await self._send_rx_noise_suppression_type_error(msg)
                return
            if self._rx_active and self._broadcaster is not None:
                self._broadcaster.configure_client_listening(
                    self._frame_queue,
                    suppression["rx_noise_suppression"],
                    suppression.get("settings"),
                    _parse_listening_focus(msg),
                )
                await self._send_json(
                    {
                        "type": "audio_format",
                        **self._broadcaster.negotiated_rx_format(self._frame_queue),
                    }
                )
            if "focus" not in msg and "split_stereo" not in msg:
                return
            await self._handle_audio_config(msg)
        elif msg_type == "audio_stats":
            self._handle_audio_stats(msg)
        elif msg_type == "audio_tx_input":
            # MOR-5829: the facts of the input the browser opened, sent
            # right after ``audio_start``. The latest usable report wins;
            # one with no usable fact is ignored.
            tx_input = parse_tx_input_facts(msg)
            if tx_input is not None:
                self._tx_input_facts = tx_input

    async def _send_rx_noise_suppression_type_error(self, msg: dict[str, Any]) -> None:
        field = "rx_noise_suppression"
        message = "rx_noise_suppression must be a boolean"
        if isinstance(msg.get(field, False), bool):
            field = "rx_noise_suppression_settings"
            message = "strength and pause_suppression must be integers from 0 to 100"
        await self._send_json(
            {
                "type": "error",
                "code": "invalid_type",
                "field": field,
                "message": message,
            }
        )

    def _handle_audio_stats(self, msg: dict[str, Any]) -> None:
        """Record the client's periodic link-quality report (MOR-585).

        Legacy link metrics and the additive playback object are filtered
        by ``_bounded_audio_stats`` before retention.
        """
        stats = _bounded_audio_stats(msg)
        if self._rx_active and self._broadcaster is not None:
            self._broadcaster.record_client_stats(self._frame_queue, stats)
            category = stats.get("microphoneCaptureError")
            if category is not None and category != self._last_logged_capture_category:
                # This existing diagnostic log is collected in Support bundles.
                # Never log the inbound message, labels, identifiers or raw error.
                logger.info(
                    "browser microphone capture rejected: category=%s", category
                )
                self._last_logged_capture_category = category
            if stats.get("rxSilentWhileFed") is True and not self._rx_silent_logged:
                # MOR-4740: same support-bundle path as the capture line
                # above — one allowlisted, identity-free diagnostic event per
                # session. The client already counts and warns; this is the
                # copy that reaches support.
                logger.info(
                    "browser RX playback silent while frames arrive (rxSilentWhileFed)"
                )
                self._rx_silent_logged = True

    async def _abort_tx_start(
        self, previous_facts: BrowserTxAudioFacts | None, was_active: bool
    ) -> None:
        self._tx_facts = previous_facts if was_active else None
        if was_active:
            await self._stop_tx(reason="failed TX audio restart", force=True)
        elif self._controller_claimed:
            await self._fence_controller_audio()
            self._release_controller_audio()

    async def _fence_controller_audio(self) -> None:
        if (
            self._controller_claimed
            and self._controller_audio_loss is not None
            and self._controller_ticket is not None
        ):
            await self._controller_audio_loss(
                self._controller_ticket, self._controller_audio_source
            )

    def _release_controller_audio(self) -> None:
        if (
            self._controller is not None
            and self._controller_ticket is not None
            and self._controller_claimed
        ):
            self._controller.release_audio(
                self._controller_ticket, self._controller_audio_source
            )
            self._controller_claimed = False

    async def _stop_tx(
        self,
        *,
        reason: str,
        timeout: float | None = None,
        suppress_errors: bool = False,
        force: bool = False,
    ) -> None:
        """Release this handler's active TX ownership, optionally bounded."""
        async with self._tx_stop_lock:
            await self._fence_controller_audio()
            if not self._tx_active and self._tx_lease is None:
                if not force or self._tx_facts is None:
                    self._release_controller_audio()
                    return
            was_active = self._tx_active
            self._tx_active = False
            facts, self._tx_facts = self._tx_facts, None
            # Frames stop being counted the moment ``_tx_active`` drops;
            # close the transmission's accounting whatever happens to the
            # radio stop below (MOR-4602). The accounting is telemetry:
            # a failure in it is logged and the release below runs anyway,
            # so a diagnostics read can never keep TX held (MOR-5849).
            tx_stream_facts = None
            if was_active:
                try:
                    tx_stream_facts = self._close_tx_frame_accounting()
                except Exception:
                    logger.warning(
                        "audio: TX accounting failed during %s", reason, exc_info=True
                    )

            try:
                lease = self._tx_lease
                if lease is not None:
                    # Session path (MOR-580): drop this handler's TX demand;
                    # the session disarms radio TX only when the lease
                    # refcount reaches zero (release is idempotent).
                    self._tx_lease = None
                    stop_tx: Awaitable[None] = lease.release()
                elif facts is not None and facts.path == "session":
                    # Session radio with no held lease: this handler owns no
                    # TX demand — never direct-stop the radio out from under
                    # other lease holders (bridge, poller PTT). MOR-580.
                    logger.info(
                        "audio: TX stop skipped (%s, no session lease held)", reason
                    )
                    return
                elif facts is not None and facts.lifecycle is not None:
                    stop_tx = facts.lifecycle[2]()
                else:
                    if (
                        not was_active
                        or not self._radio
                        or CAP_AUDIO not in getattr(self._radio, "capabilities", ())
                    ):
                        logger.info(
                            "audio: TX cleanup skipped (%s, no active snapshot)",
                            reason,
                        )
                        return
                    stop_tx_method = getattr(self._radio, "stop_tx", None)
                    if stop_tx_method is not None:
                        # Neutral AudioTransport surface (MOR-544).
                        stop_tx = stop_tx_method()
                    else:
                        stop_tx = self._legacy_tx_lifecycle("stop")
                if self._controller_track_stop is not None:
                    owned_stop = asyncio.ensure_future(
                        self._controller_track_stop(stop_tx)
                    )

                    def settled(done: asyncio.Future[None]) -> None:
                        if (
                            not done.cancelled()
                            and done.exception() is None
                            and (done.result() is None or done.result() is True)
                        ):
                            self._release_controller_audio()

                    owned_stop.add_done_callback(settled)
                    stop_tx = asyncio.shield(owned_stop)
                if timeout is None:
                    await stop_tx
                else:
                    await self._await_bounded_tx_stop(stop_tx, timeout=timeout)
            except TimeoutError:
                if timeout is None:
                    logger.warning(
                        "audio: TX stop timed out during %s", reason, exc_info=True
                    )
                else:
                    logger.warning(
                        "audio: TX stop timed out during %s after %.1fs",
                        reason,
                        timeout,
                    )
                if not suppress_errors:
                    raise
            except Exception:
                logger.warning("audio: TX stop failed during %s", reason, exc_info=True)
                if not suppress_errors:
                    raise
            else:
                if self._controller_track_stop is None:
                    self._release_controller_audio()
                if tx_stream_facts is None:
                    logger.info("audio: TX stopped (%s)", reason)
                else:
                    # One line per transmission with what tells a crackle
                    # apart (MOR-5849): frames that never reached the
                    # handler (``seq_gaps``), frames that came late or
                    # twice, and blocks the station's TX output could not
                    # fill (``out_underruns``). ``n/a``: this radio reports
                    # no TX output health.
                    logger.info(
                        "audio: TX stopped (%s) frames=%d pushed=%d seq_gaps=%d "
                        "seq_reordered_or_duplicate=%d out_underruns=%s "
                        "out_underrun_ms=%s",
                        reason,
                        tx_stream_facts["frames_received"],
                        tx_stream_facts["frames_pushed"],
                        tx_stream_facts["seq_gaps"],
                        tx_stream_facts["seq_reordered_or_duplicate"],
                        _count_or_na(tx_stream_facts["output_underruns"]),
                        _count_or_na(tx_stream_facts["output_underrun_audio_ms"]),
                    )

    async def _await_bounded_tx_stop(
        self,
        stop_tx: Awaitable[None],
        *,
        timeout: float,
    ) -> None:
        task = asyncio.ensure_future(stop_tx)
        done, pending = await asyncio.wait({task}, timeout=timeout)
        if pending:
            task.cancel()
            task.add_done_callback(self._consume_late_tx_stop)
            raise TimeoutError
        await next(iter(done))

    @staticmethod
    def _consume_late_tx_stop(task: asyncio.Future[None]) -> None:
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug("audio: late TX stop failed after timeout", exc_info=True)

    # --------------------------------------------------------------
    # audio_config — MAIN/SUB focus + stereo split (issue #752, revised in #788)
    # --------------------------------------------------------------
    #
    # IC-7610 CI-V ``0x1A 05 00 72`` "Connectors > Phones > L/R Mix" —
    # per official CI-V reference p. 5: **data is 00 or 01 only**.
    #
    #   0x00 = Mix OFF → L=MAIN, R=SUB separated in the LAN stream.
    #   0x01 = Mix ON  → radio pre-sums MAIN + SUB to both channels
    #                    before transmission (LAN output becomes mono).
    #
    # Contract for dual-RX routing (epic #787, #792): the backend must
    # **always** keep Mix OFF while a 2-channel codec is active.  The
    # frontend recovers ``focus`` × ``split_stereo`` purely via WebAudio
    # gain/pan on the separated L=MAIN / R=SUB pair (#789).  If Mix is
    # ON the radio has already mixed the receivers, so ``focus=main`` /
    # ``focus=sub`` can no longer isolate a single receiver — the
    # frontend would play the summed signal instead.
    #
    # Both ``focus`` and ``split_stereo`` stay on the wire so the client
    # can persist + echo them, but neither round-trips to CI-V anymore.
    # Broadcaster start-up also forces Mix OFF once per session via
    # :meth:`AudioBroadcaster._apply_phones_mix_off` so the LAN stream
    # is separated from the first packet, independent of prior radio
    # state.
    _VALID_AUDIO_FOCUS: frozenset[str] = frozenset({"main", "sub", "both"})

    async def _handle_audio_config(self, msg: dict[str, Any]) -> None:
        """Apply MAIN/SUB audio focus + stereo split via CI-V Phones L/R Mix.

        Fire-and-forget on radios declaring the
        ``lan_dual_rx_audio_routing`` capability (IC-7610 only today —
        see ``capabilities.CAP_LAN_DUAL_RX_AUDIO_ROUTING``).  Echoes the
        applied config back on the WS so the client can confirm
        persistence.  Silent no-op on radios that don't declare the
        capability — e.g. IC-9700 (dual-RX but different menu layout)
        and FTX-1 (Yaesu CAT, no ``send_civ`` at all).  Issue #799.
        """
        if self._controller is not None and self._controller_ticket is not None:
            try:
                self._controller.validate(self._controller_ticket)
            except ControllerError as exc:
                await self._send_error(exc.code)
                return
        focus = msg.get("focus", "")
        split_stereo = bool(msg.get("split_stereo", False))

        if focus not in self._VALID_AUDIO_FOCUS:
            await self._send_error(
                f"audio_config: invalid focus {focus!r}; "
                f"expected one of {sorted(self._VALID_AUDIO_FOCUS)}"
            )
            return

        if not self._radio:
            return  # no radio attached — cannot apply
        if CAP_LAN_DUAL_RX_AUDIO_ROUTING not in self._radio.capabilities:
            logger.debug(
                "audio_config: ignored — radio lacks lan_dual_rx_audio_routing"
            )
            return

        # Phones L/R Mix is always kept OFF (0x00) on dual-RX radios; see
        # class-level comment above and #792.  ``focus`` / ``split_stereo``
        # echo back for client-side persistence but don't drive CI-V.
        phones_byte = 0x00
        try:
            await self._radio.send_civ(  # type: ignore[attr-defined]
                0x1A,
                sub=0x05,
                data=bytes([0x00, 0x72, phones_byte]),
                wait_response=False,
            )
        except Exception:
            logger.warning("audio_config: CI-V send failed", exc_info=True)
            await self._send_error("audio_config: CI-V send failed")
            return

        logger.info(
            "audio_config: focus=%s split_stereo=%s → phones=0x%02X",
            focus,
            split_stereo,
            phones_byte,
        )
        # Radio may switch mono↔stereo output after this CI-V; broadcaster's
        # cached codec/channels must be refreshed on the next relay iteration
        # (issue #766, unblocks #721 stereo toggle).
        if self._broadcaster is not None:
            self._broadcaster.invalidate_codec_state()
        await self._send_json(
            {
                "type": "audio_config",
                "focus": focus,
                "split_stereo": split_stereo,
                "applied": True,
            }
        )

    async def _send_json(self, obj: Mapping[str, Any]) -> None:
        """Send a JSON message to the WS client."""
        try:
            await self._ws.send_text(encode_json(obj))
        except Exception:
            logger.debug("audio: _send_json failed", exc_info=True)

    async def _send_error(self, message: str) -> None:
        """Send an error message envelope to the WS client."""
        await self._send_json({"type": "error", "message": message})

    async def _send_tx_format(self, opus_decode: bool) -> None:
        """Advertise the TX codec this server can accept (MOR-1791).

        The TX mirror of the RX-side ``audio_format`` ack (MOR-584), sent
        once per armed ``audio_start direction=tx``.  Purely additive: no
        field is removed and no version is bumped, so a client that ignores
        audio-WS text frames is affected in no way.

        ``opus_decode`` is the same fact the server already logs — whether a
        browser Opus TX frame can be decoded at all on the radio's PCM TX
        leg.  ``codec`` restates it as the codec the client should send, so
        a browser facing a missing native opus codec can switch to its
        existing PCM16 capture path instead of keying the radio while every
        frame is dropped fail-closed.  When Opus IS decodable the ack names
        Opus and the client keeps its own choice, exactly as before.
        """
        await self._send_json(
            audio_tx_format_message(opus_decode, self._tx_sample_rate())
        )

    def _ensure_tx_transcoder(self) -> bool:
        """Create (or recreate) the TX Opus→PCM transcoder at the radio's rate.

        TX-side fix for issue #691: previously the transcoder was constructed
        in ``__init__`` before the radio's negotiated ``audio_sample_rate`` was
        known, so the browser's 24 kHz Opus stream was decoded to 48 kHz PCM
        and the radio silently dropped TX audio. Called on ``audio_start
        direction=tx``, when the rate is guaranteed available.
        """
        rate = self._tx_sample_rate()
        if self._transcoder is not None and self._transcoder_rate == rate:
            return True
        try:
            self._transcoder = create_pcm_opus_transcoder(sample_rate=rate)
            self._transcoder_rate = rate
            logger.info("audio: TX transcoder ready at %d Hz", rate)
        except Exception:
            logger.debug("audio: TX transcoder unavailable (opus codec missing?)")
            self._transcoder = None
            self._transcoder_rate = 0
            return False
        return True

    def _tx_codec(self) -> AudioCodec | None:
        # Under the ``rigplane.web.*`` strict override with
        # ``follow_imports = "skip"``, ``AudioCodec`` resolves to ``Any`` in
        # this module's view, so the function effectively returns
        # ``Any | None`` and the ``getattr`` results below are also ``Any``.
        # That triggers ``no-any-return``; suppress it locally rather than
        # carrying a runtime-redundant ``cast``.  ``warn_unused_ignores`` is
        # off for ``rigplane.web.*``, so the ignore stays safe in any future
        # non-strict context.
        #
        # Preference order (MOR-544): first-class ``audio_tx_codec``
        # (AudioTransport) → contract ``tx_codec`` → RX ``audio_codec``.
        tx_codec = getattr(self._radio, "audio_tx_codec", None)
        if tx_codec is not None:
            return tx_codec  # type: ignore[no-any-return]
        contract = getattr(self._radio, "audio_stream_contract", None)
        tx_codec = getattr(contract, "tx_codec", None)
        if tx_codec is not None:
            return tx_codec  # type: ignore[no-any-return]
        return getattr(self._radio, "audio_codec", None)  # type: ignore[no-any-return]

    def _tx_sample_rate(self) -> int:
        """Resolve the TX sample rate: contract → radio property → 48000.

        Single source for both the legacy ``start_audio_tx_pcm`` call and
        the TX transcoder (the two used to carry half-duplicated fallback
        chains; unified in MOR-544)."""
        contract = getattr(self._radio, "audio_stream_contract", None)
        sr = getattr(contract, "tx_sample_rate_hz", None)
        if not isinstance(sr, int) or isinstance(sr, bool) or sr <= 0:
            sr = getattr(self._radio, "audio_sample_rate", None)
        if isinstance(sr, int) and not isinstance(sr, bool) and sr > 0:
            return sr
        return 48000

    async def _legacy_tx_lifecycle(self, op: str) -> None:
        """Per-codec TX ``"start"``/``"stop"`` fallback for radios without
        the neutral ``AudioTransport`` surface (MOR-544)."""
        if self._tx_codec() == AudioCodec.PCM_1CH_16BIT:
            if op == "start":
                await self._radio.start_audio_tx_pcm(  # type: ignore[union-attr]
                    sample_rate=self._tx_sample_rate()
                )
            else:
                await self._radio.stop_audio_tx_pcm()  # type: ignore[union-attr]
        elif op == "start":
            await self._radio.start_audio_tx_opus()  # type: ignore[union-attr]
        else:
            await self._radio.stop_audio_tx_opus()  # type: ignore[union-attr]

    def _remote_tx_currency(self) -> tuple[int, int, str] | None:
        authority = self._managed_tx_authority
        controller = self._controller
        ticket = self._controller_ticket
        source = self._controller_audio_source
        if (
            authority is None
            or controller is None
            or ticket is None
            or not ticket.remote
            or source is None
        ):
            return None
        try:
            controller.validate(ticket)
            projection = authority.snapshot_nowait()
            generation = projection.provider_generation
            intent = projection.state.intent
            if (
                generation is None
                or intent.kind is not ManagedTxIntentKind.PTT
                or not intent.owner_token
                or not controller.audio_matches(ticket, source, intent.owner_token)
            ):
                return None
            return generation, projection.state.effect_epoch, intent.owner_token
        except Exception:
            return None

    def _mic_may_feed(self) -> bool:
        """Whether the page microphone may feed the held station transmission."""
        if not self._tx_from_mic:
            return True
        authority = self._managed_tx_authority
        if authority is None:
            return True
        return authority.microphone_may_feed_nowait() is True

    def _mic_drop_is_cat_tx(self) -> bool:
        """Whether a withheld mic frame fell under a CAT transmission."""
        authority = self._managed_tx_authority
        if authority is None:
            return False
        try:
            return (
                authority.snapshot_nowait().state.intent.kind is ManagedTxIntentKind.PTT
            )
        except Exception:
            return False

    async def _push_tx(
        self,
        data: bytes,
        *,
        legacy_method: str,
        tx_currency: tuple[int, int, str] | None = None,
    ) -> bool:
        """Push TX bytes via the held session lease (MOR-580); without one,
        via neutral ``push_tx``, falling back to the named legacy per-codec
        push method (MOR-544).

        Returns whether the bytes were submitted toward the radio:
        ``False`` when the admission guard closed between the caller's
        gate check and submission (withheld fail-closed — the caller
        neither counts a push nor a drop for it)."""
        ticket = self._controller_ticket
        remote = ticket is not None and ticket.remote

        async def submission_guard() -> bool:
            if not self._mic_may_feed():
                if self._mic_drop_is_cat_tx():
                    self._warn_tx_throttled(
                        "mic_may_not_feed",
                        "audio: TX frame dropped action=mic_may_not_feed size=%d",
                        len(data),
                    )
                else:
                    logger.debug(
                        "audio: TX frame dropped action=mic_may_not_feed size=%d",
                        len(data),
                    )
                return False
            if self._tx_gate is None:
                return not remote
            if await self._tx_gate() is not True:
                return False
            return not remote or (
                tx_currency is not None and self._remote_tx_currency() == tx_currency
            )

        if self._tx_gate is not None or remote:
            try:
                if await submission_guard() is not True:
                    return False
            except Exception:
                return False
        lease = self._tx_lease
        if lease is not None and not lease.released:
            if self._tx_gate is None and not remote:
                await lease.push(data)
            else:
                await lease.push(data, submission_guard=submission_guard)
            return True
        facts = self._tx_facts
        if facts is not None and facts.lifecycle is not None:
            if facts.path == "session":
                raise RuntimeError("browser TX audio session lease is unavailable")
            await facts.lifecycle[1](data)
            return True
        push_tx = getattr(self._radio, "push_tx", None)
        if push_tx is not None:
            await push_tx(data)
        else:
            await getattr(self._radio, legacy_method)(data)
        return True

    async def _start_rx(
        self,
        *,
        preferred_rx_codec: int | None = None,
        rx_opus_profile: RxOpusProfile | None = None,
        rx_timeline: bool = False,
        identity: str | None = None,
        rx_noise_suppression: bool = False,
        listening_settings: ListeningSettings = ListeningSettings(),
        listening_focus: ListeningFocus = "both",
        rx_digital_voice: bool = False,
    ) -> None:
        """Subscribe to audio broadcaster for RX frames (idempotent re-arm).

        A second ``audio_start`` with no ``audio_stop`` replaces this
        attachment's queue THROUGH the running relay: the new queue is
        subscribed before the old one is unsubscribed, so the client set
        never empties and the shared ``web-audio`` RX demand — and any TX
        armed on top of it — never drops mid-transmission (MOR-4676). An
        orphaned queue would instead keep the relay and its ``web-audio``
        bus subscription alive past this session's own teardown, which
        only unsubscribes the latest queue.
        """
        if not self._broadcaster:
            return
        previous_queue = self._frame_queue
        was_active = self._rx_active
        self._rx_active = True
        self._frame_queue = await self._broadcaster.subscribe(
            ws=self._ws,
            preferred_rx_codec=preferred_rx_codec,
            rx_opus_profile=rx_opus_profile,
            rx_timeline=rx_timeline,
            identity=identity,
            retry_start=True,
            rx_noise_suppression=rx_noise_suppression,
            listening_settings=listening_settings,
            listening_focus=listening_focus,
            rx_digital_voice=rx_digital_voice,
        )
        if self._frame_queue is not previous_queue:
            # Wake a sender parked in get() on the replaced queue: it drops
            # whatever that queue holds and takes from the new one at once.
            # A full queue needs no wakeup — its get() returns at once.
            with contextlib.suppress(asyncio.QueueFull):
                previous_queue.put_nowait(b"")
        if was_active:
            await self._broadcaster.unsubscribe(previous_queue)
        # Per-connection negotiation ack (MOR-584): tell the client which
        # wire codec/format it will receive.  Advisory and fire-and-forget
        # — legacy clients ignore text frames on the audio WS and keep
        # decoding from the per-frame binary header.
        await self._send_json(
            {
                "type": "audio_format",
                **self._broadcaster.negotiated_rx_format(self._frame_queue),
            }
        )
        logger.info("audio: subscribed to RX broadcast")

    async def _stop_rx(self) -> None:
        """Unsubscribe from audio broadcaster.

        The unsubscribe is pinned to completion (MOR-4676): a peer
        teardown cancelled while the release waits on the audio-session
        lock must still drop the ``web-audio`` demand instead of
        stranding it with no handle left to retry.
        """
        if not self._rx_active or not self._broadcaster:
            return
        # The last RX listener taking the duplex stream with it must not
        # take the transmission's readings ahead of the final one: keep
        # the stream's latest underruns before the teardown (MOR-5849).
        if self._tx_active:
            self._tx_output_underruns.observe(self._tx_output_readings())
        self._rx_active = False
        queue, self._frame_queue = self._frame_queue, asyncio.Queue()
        # Suppress pending listening acks before the shielded unsubscribe runs.
        # With noise reduction on this empties the queue, so the wake-up follows.
        self._broadcaster.configure_client_listening(queue, requested=False)
        # Wake a sender parked in get() on the stopped queue, as in _start_rx.
        # A full queue needs no wakeup — its get() returns at once.
        with contextlib.suppress(asyncio.QueueFull):
            queue.put_nowait(b"")
        await asyncio.shield(self._broadcaster.unsubscribe(queue))
        logger.info("audio: unsubscribed from RX broadcast")

    def _warn_tx_throttled(
        self, key: str, message: str, *args: Any, exc_info: bool = False
    ) -> None:
        """Log a once-per-frame TX warning with repeat throttling (MOR-1788).

        TX warnings fire once per inbound frame (~50/s) and would otherwise
        bury the single diagnostic line that explains the cause.  Same policy
        as the UDP error site in ``rigplane.core.transport``: the first three
        occurrences are logged in full, then every hundredth is logged along
        with the number of occurrences suppressed since the last emitted
        line, so no information is lost.  Counters are kept per site key in
        ``self._tx_warn_counts`` and cleared at TX session start.
        """
        n = self._tx_warn_counts.get(key, 0) + 1
        self._tx_warn_counts[key] = n
        if n <= 3:
            logger.warning(message + " (#%d)", *args, n, exc_info=exc_info)
        elif n % 100 == 0:
            prev_logged = 3 if n == 100 else n - 100
            logger.warning(
                message + " (#%d, suppressed %d)",
                *args,
                n,
                n - prev_logged - 1,
                exc_info=exc_info,
            )

    def _reset_tx_frame_accounting(self) -> None:
        """Zero the per-transmission TX frame counters (MOR-4602).

        The browser's TX input facts go with them (MOR-5829): a new
        transmission reports its own, so the previous one must not be
        named by its toast.
        """
        self._tx_frames_received = 0
        self._tx_frames_pushed = 0
        self._tx_drop_streak = 0
        self._tx_drop_notified = False
        self._tx_input_facts = None
        self._tx_seq.reset()
        self._tx_output_underruns.reset(self._tx_output_readings())

    def _tx_output_readings(self) -> _TxOutputReadings | None:
        """Readings of the station's TX output underruns (MOR-5849),
        oldest first: ``(stream instance, events, audio ms, live)`` each.

        Empty when nothing carries TX: no stream is open and none was
        torn down lately. ``None`` when the read told nothing: the radio
        reports no TX output health, answered something else, or the read
        failed. The reading is telemetry: a failure is logged and reads as
        not measured, so it can never stop the transmission's cleanup.
        """
        try:
            health = getattr(self._radio, "tx_output_health", None)
        except Exception:
            logger.debug("audio: TX output health unreadable", exc_info=True)
            return None
        if not isinstance(health, tuple) or not all(
            isinstance(item, TxOutputHealth) for item in health
        ):
            return None
        return tuple(
            (
                item.instance,
                item.health.callback_underrun_events,
                item.health.callback_underrun_audio_ms,
                item.live,
            )
            for item in health
        )

    def _close_tx_frame_accounting(self) -> TxStreamFacts:
        """Close the counters of a transmission that just ended (MOR-4602).

        Returns the transmission's facts for the stop log line and the
        support report (MOR-5849). The TX output underruns are read here,
        before the radio's TX stream is stopped; a stream that closed
        earlier counts to the last reading its driver kept of it. A
        transmission that ends with zero frames received — the 44.1 kHz
        encoder class, where the browser opens TX and never sends a frame
        (MOR-4594) — is surfaced to the operator's session as one toast.
        """
        totals = (self._tx_frames_received, self._tx_frames_pushed)
        if self._tx_frames_received == 0:
            self._notify_tx_no_frames()
        self._tx_output_underruns.observe(self._tx_output_readings())
        underruns = self._tx_output_underruns.total()
        # Numbers still outstanding at the end of the transmission are
        # never filled.
        self._tx_seq.finish()
        facts: TxStreamFacts = {
            "frames_received": totals[0],
            "frames_pushed": totals[1],
            "seq_gaps": self._tx_seq.gaps,
            "seq_reordered_or_duplicate": self._tx_seq.reordered_or_duplicate,
            "output_underruns": None if underruns is None else underruns[0],
            "output_underrun_audio_ms": None if underruns is None else underruns[1],
        }
        if self._broadcaster is not None:
            self._broadcaster.record_tx_stream(facts)
        return facts

    def _notify_tx_no_frames(self) -> None:
        """One log line and one toast for a transmission that carried no frame (MOR-5829).

        The line always carries the browser's TX input facts when it
        reported them, and ``None`` for each fact it did not (an older
        client). With a device label the toast names the input and says
        what to do; without one the toast is the plain no-frames message.
        The report also goes to the broadcaster for the support report.
        """
        facts = self._tx_input_facts
        fields = (
            (
                facts["label"],
                facts["device_id"],
                facts["sample_rate"],
                facts["channels"],
                facts["context_state"],
            )
            if facts is not None
            else (None, None, None, None, None)
        )
        logger.warning(
            "audio.tx.no_frames: label=%r device_id=%s sample_rate=%s "
            "channels=%s context_state=%s",
            *fields,
        )
        if facts is None:
            self._notify_tx_session(
                code="txAudioNoFrames", message=_TX_NO_FRAMES_MESSAGE
            )
            return
        if self._broadcaster is not None:
            self._broadcaster.record_tx_no_frames(facts)
        if not facts["label"]:
            self._notify_tx_session(
                code="txAudioNoFrames", message=_TX_NO_FRAMES_MESSAGE
            )
            return
        # The localized line has a place for each value; "?" fills one the
        # browser did not report.
        rate = facts["sample_rate"]
        channels = facts["channels"]
        values = {
            "label": facts["label"],
            "rate": rate if rate is not None else "?",
            "channels": channels if channels is not None else "?",
        }
        self._notify_tx_session(
            code="txAudioNoFramesInput",
            message=(
                f"{_TX_NO_FRAMES_MESSAGE} — input: {values['label']} "
                f"({values['rate']} Hz, {values['channels']} ch). Choose the "
                "audio source JTDX/WSJT-X sends to as the default recording "
                "device in Windows, or close the other program using it."
            ),
            params=values,
        )

    def _account_tx_drop(self, site: str) -> None:
        """Account one TX frame dropped at the codec/push boundary (MOR-4602).

        A single dropped frame is routine; a sustained run means the
        operator transmits a dead carrier while the browser keeps
        sending. After ``TX_DROP_NOTIFY_AFTER`` consecutive dropped
        frames, one toast per transmission tells that operator's session.
        """
        self._tx_drop_streak += 1
        if self._tx_drop_streak < TX_DROP_NOTIFY_AFTER or self._tx_drop_notified:
            return
        self._tx_drop_notified = True
        self._notify_tx_session(
            code="txAudioDropped",
            message=(
                "TX audio frames were dropped; microphone audio is not "
                "reaching the radio"
            ),
            params={"reason": site},
        )

    def _tx_control_session_ids(self) -> list[str]:
        """Registration ids of this channel's session control channels.

        Resolved at send time, so a control-channel reconnect stays
        targetable for the life of the audio channel. Empty
        (direct-construction doubles, sessionless channels, expired
        sessions) leaves the toast undelivered.
        """
        if self._controller is None or self._controller_ticket is None:
            return []
        try:
            # Annotated: controller_authority is outside mypy's analyzed
            # set (follow_imports=skip), so the call's type is Any here.
            ids: list[str] = self._controller.control_session_ids(
                self._controller_ticket
            )
        except ControllerError:
            return []
        return ids

    def _notify_tx_session(
        self,
        *,
        code: str,
        message: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        """Send one operator toast to this channel's session (MOR-4602).

        Uses the WebServer session-notification path — the same wire and
        toast surface every other notification uses, never a second
        channel — fanned out to the session's registered control
        channels (the browser can be an auxiliary while a native
        controller holds the primary). Without ``server``, or with no
        resolvable control channel, the toast is not sent and only the
        log lines remain, which is the pre-MOR-4602 behavior.
        """
        if self._server is None:
            return
        session_ids = self._tx_control_session_ids()
        if not session_ids:
            return
        delivered = 0
        for session_id in session_ids:
            if self._server.send_notification_to_session(
                session_id,
                "error",
                message,
                "audio",
                code=code,
                params=params,
            ):
                delivered += 1
        logger.info(
            "audio: TX operator toast code=%s targets=%d delivered=%d",
            code,
            len(session_ids),
            delivered,
        )

    async def _handle_tx_audio(self, payload: bytes) -> None:
        """Forward TX audio from browser to radio."""
        if not self._tx_active:
            logger.debug(
                "audio: TX frame ignored (tx_active=False), size=%d", len(payload)
            )
            return
        # Per-transmission accounting (MOR-4602): every frame the browser
        # sent while TX was active counts as received, wherever it dies.
        self._tx_frames_received += 1
        # MOR-5849: the header is placed at ingress, before any admission
        # check. A frame that the gate, the controller or a missing radio
        # turns away did arrive: left out of the sequence it would read as
        # a frame the browser never sent. The push guards below are
        # unchanged — nothing disabled reaches the radio.
        if len(payload) < AUDIO_HEADER_SIZE:
            self._warn_tx_throttled(
                "frame_too_small",
                "audio: TX frame too small (%d < %d), ignoring",
                len(payload),
                AUDIO_HEADER_SIZE,
            )
            return
        # Anything but 0x11 is dropped, including the retired 0x12 frame
        # (MOR-3921): fail-closed, never pushed.
        if payload[0] != MSG_TYPE_AUDIO_TX:
            self._warn_tx_throttled(
                "wrong_type",
                "audio: TX frame wrong type 0x%02x, ignoring",
                payload[0],
            )
            return
        # The frame's 16-bit sequence number, header bytes 2-3 (MOR-5849).
        self._tx_seq.place(payload[2] | (payload[3] << 8))
        # The station's underruns are read as often as the handler runs,
        # so the reading outlives the stream (MOR-5849).
        self._tx_output_underruns.observe(self._tx_output_readings())
        browser_codec = payload[1]
        audio_data = payload[AUDIO_HEADER_SIZE:]
        tx_currency = None
        ticket = self._controller_ticket
        if ticket is not None and ticket.remote:
            tx_currency = self._remote_tx_currency()
            if tx_currency is None:
                return
        if not self._mic_may_feed():
            if self._mic_drop_is_cat_tx():
                self._warn_tx_throttled(
                    "mic_may_not_feed",
                    "audio: TX frame dropped action=mic_may_not_feed size=%d",
                    len(payload),
                )
            else:
                logger.debug(
                    "audio: TX frame dropped action=mic_may_not_feed size=%d",
                    len(payload),
                )
            return
        # MOR-2870: the web path gets the bridge's fail-closed rule — a
        # frame reaches the rig only while the managed intent is keyed or a
        # fresh ObservedPtt.ON says the radio transmits, whoever keyed it
        # (MOR-3921). ``_tx_active`` merely says the client started its
        # stream; a late or lost ``audio_stop`` must never keep mic audio
        # flowing on RF.
        if self._tx_gate is not None:
            try:
                gate_open = await self._tx_gate() is True
            except Exception:
                logger.debug("audio: TX gate check failed closed", exc_info=True)
                gate_open = False
            if not gate_open:
                self._warn_tx_throttled(
                    "tx_gate_closed",
                    "audio: TX frame dropped action=dropped_tx_gate_closed size=%d",
                    len(payload),
                )
                return
        facts = self._tx_facts
        if facts is None and not self._radio:
            self._warn_tx_throttled(
                "no_radio", "audio: TX frame ignored (no radio), size=%d", len(payload)
            )
            return
        if facts is None and CAP_AUDIO not in self._radio.capabilities:  # type: ignore[union-attr]
            self._warn_tx_throttled(
                "no_capability",
                "audio: TX frame ignored (radio missing audio capability), size=%d",
                len(payload),
            )
            return
        if audio_data:
            try:
                tx_codec = facts.codec if facts is not None else self._tx_codec()
                if (
                    browser_codec == AUDIO_CODEC_PCM16
                    and tx_codec == AudioCodec.PCM_1CH_16BIT
                ):
                    submitted = await self._push_tx(
                        audio_data,
                        legacy_method="push_audio_tx_pcm",
                        tx_currency=tx_currency,
                    )
                    tx_data_desc = f"{len(audio_data)} bytes pcm"
                elif (
                    browser_codec == AUDIO_CODEC_OPUS
                    and tx_codec == AudioCodec.PCM_1CH_16BIT
                ):
                    if self._transcoder is None:
                        self._warn_tx_throttled(
                            "dropped_no_transcoder",
                            "audio: TX frame dropped incoming_codec=opus "
                            "radio_tx_codec=%s sample_rate=%d "
                            "action=dropped_no_transcoder",
                            tx_codec.name,
                            self._tx_sample_rate(),
                        )
                        self._account_tx_drop("dropped_no_transcoder")
                        return
                    try:
                        # Decode Opus → PCM16
                        pcm_data = self._transcoder.opus_to_pcm(audio_data)
                    except Exception as e:
                        self._warn_tx_throttled(
                            "dropped_transcode_failed",
                            "audio: TX frame dropped incoming_codec=opus "
                            "radio_tx_codec=%s sample_rate=%d "
                            "action=dropped_transcode_failed error=%s",
                            tx_codec.name,
                            self._tx_sample_rate(),
                            e,
                        )
                        self._account_tx_drop("dropped_transcode_failed")
                        return
                    # A native playback refusal belongs to the outer push
                    # error boundary, not the successfully completed decoder.
                    submitted = await self._push_tx(
                        pcm_data,
                        legacy_method="push_audio_tx_pcm",
                        tx_currency=tx_currency,
                    )
                    tx_data_desc = f"{len(pcm_data)} bytes pcm"
                elif browser_codec == AUDIO_CODEC_OPUS:
                    # Radio uses Opus or PCM_1CH_8BIT/etc → send Opus as-is
                    submitted = await self._push_tx(
                        audio_data,
                        legacy_method="push_audio_tx_opus",
                        tx_currency=tx_currency,
                    )
                    tx_data_desc = f"{len(audio_data)} bytes opus"
                else:
                    self._warn_tx_throttled(
                        "unsupported_codec",
                        "audio: unsupported browser TX codec 0x%02x, dropping frame",
                        browser_codec,
                    )
                    self._account_tx_drop("unsupported_codec")
                    return

                if not submitted:
                    # Withheld by the admission guard between the outer
                    # gate check and submission: neither pushed nor
                    # dropped — the outer gate site logs its own warning
                    # when it is the one that closes. (The lease re-checks
                    # the guard internally, fail-closed; a frame withheld
                    # there is not distinguishable here — see MOR-4602
                    # follow-up on propagating the lease push outcome.)
                    return
                self._tx_frames_pushed += 1
                self._tx_drop_streak = 0
                # Log every 50th frame to avoid spam
                if not hasattr(self, "_tx_frame_count"):
                    self._tx_frame_count = 0
                self._tx_frame_count += 1
                if self._tx_frame_count <= 3 or self._tx_frame_count % 50 == 0:
                    logger.info(
                        "audio: TX frame #%d pushed to radio (%s)",
                        self._tx_frame_count,
                        tx_data_desc,
                    )
            except Exception as exc:
                refusal = tx_device_refusal(exc)
                if refusal is not None:
                    # MOR-6241: the lease was granted without opening the
                    # device because nobody listens, so the first frame finds
                    # it missing. Same ending as a refused start: clean up
                    # first (lease, facts), then tell the client, so the
                    # refusal meets a clean state. A cleanup failure is
                    # logged — the refusal still reaches the client.
                    try:
                        await self._abort_tx_start(self._tx_facts, True)
                    except Exception:
                        logger.warning(
                            "audio: TX cleanup failed during push refusal",
                            exc_info=True,
                        )
                    await self._send_json(refusal)
                    return
                self._warn_tx_throttled(
                    "push_tx_error", "audio: push TX error", exc_info=True
                )
                self._account_tx_drop("push_tx_error")

    async def _sender_loop(self) -> None:
        """Send queued audio frames to the WebSocket client."""
        sent = 0
        skipped = 0
        budget = self._ws if isinstance(self._ws, MediaBudget) else None
        try:
            while not self._done.is_set():
                try:
                    async with asyncio.timeout(0.5):
                        queue = self._frame_queue
                        frame = await queue.get()
                    if queue is not self._frame_queue:
                        # Re-armed (or stopped) while parked in get(): the
                        # replaced queue's leftovers belong to the old
                        # attachment and are never sent.
                        continue
                    # A data channel takes every frame at once, so the bounded
                    # client queue never fills and a slow link would queue audio
                    # without limit in the SCTP association it shares with the
                    # control channel (MOR-6858). Skip fresh audio instead.
                    if budget is not None and not budget.admits_media(len(frame)):
                        skipped += 1
                        if self._broadcaster is not None:
                            self._broadcaster.count_send_skip(queue)
                        if skipped == 1 or skipped % 500 == 0:
                            logger.warning(
                                "audio: slow link, skipped frame #%d instead of "
                                "queueing it",
                                skipped,
                            )
                        continue
                    # Wrap send in timeout to detect dead WebSocket connections
                    # If send blocks >5s, connection is likely dead (half-open TCP)
                    try:
                        async with asyncio.timeout(5.0):
                            await self._ws.send_binary(frame)
                    except TimeoutError:
                        logger.warning(
                            "audio: send timeout after %d frames (dead connection), exiting",
                            sent,
                        )
                        break  # Exit loop, trigger cleanup in finally
                    sent += 1
                    if sent <= 3 or sent % 500 == 0:
                        logger.info(
                            "audio: sent frame #%d (%d bytes)", sent, len(frame)
                        )
                except TimeoutError:
                    continue
        except asyncio.CancelledError:
            logger.info("audio: sender cancelled after %d frames", sent)
        except (EOFError, OSError) as exc:
            logger.info("audio: sender stopped after %d frames: %s", sent, exc)
        except Exception:
            logger.exception("audio: sender error after %d frames", sent)
