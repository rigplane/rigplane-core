"""Universal USB audio driver for all serial-connected radios (macOS-first).

Supports automatic device resolution when multiple USB Audio devices
are present (e.g. IC-7300 + FTX-1 both connected via USB).
Works with any radio that exposes a standard USB Audio Class device:
Icom (IC-7300, IC-705, IC-9700), Yaesu (FTX-1, FT-710, FT-991A),
Kenwood (TS-890S, TS-590SG), etc.

See :mod:`rigplane.usb_audio_resolve` for the topology-based resolution logic.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import platform
import subprocess
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from itertools import count
from threading import Event, Lock
from typing import (
    Any,
    Callable,
    Coroutine,
    Iterator,
    Literal,
    Protocol,
    runtime_checkable,
)

from rigplane.core.usb_identity import UsbAudioIdentity

from ._portaudio_enum import PortAudioEnumeration, WASAPI_HOST_API
from ._usb_pairing import (
    AudioCandidate,
    AudioCandidateList,
    PairingCheckFailure,
    RefusalReason,
    WindowsAudioTopologyError,
    candidate_stable_id,
    candidates_for_serial_port,
    same_endpoint_records,
)
from . import _usb_raw_linux
from ._usb_names import endpoint_name_key
from ._usb_raw_linux import RawLinux
from ._usb_raw_macos import RawMacos
from ._usb_reader_failure import reader_overrun
from .loop_handoff import CoalescedLoopHandoff
from .media_clock import CaptureStream
from ._usb_raw_windows import RawWindows
from ._usb_snapshot import Flow, UsbSnapshot

from .backend import (
    AudioBackend,
    AudioBusyFacts,
    AudioDeviceBusyError,
    AudioDeviceConfig,
    AudioDeviceId,
    AudioDeviceInfo,
    AudioLibraryMissingError,
    DeviceRefreshingBackend,
    DuplexStream,
    PortAudioBackend,
    RxStream,
    TxStream,
    TxOutputHealth,
    _ACCESS_DENIED_CODES,
    _platform_uid_from_device_name,
    portaudio_native_access,
)

logger = logging.getLogger(__name__)
_retry_epoch: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "usb_audio_retry_epoch", default=None
)
"""The stop count a start that retries after a device re-scan began with.

Local to each start's task context, so overlapping RX/TX retries never clear
or inherit each other's value (MOR-4338)."""
_PORTAUDIO_OPERATION_IDS = count(1)
TreeOverrunCause = Literal["native_pending", "powershell_fallback", "pool_saturated"]
_USB_TREE_MAX_AGE_S = 600.0


@dataclass(frozen=True, slots=True)
class UsbTreeOverrun:
    cause: TreeOverrunCause
    duration_ms: int
    tree_source: Literal["last_good"] | None = None
    tree_age_ms: int | None = None


_SILENCE_WARN_SECONDS = 10
"""Consecutive bit-exact-zero RX seconds before the silence watchdog warns."""

_WINDOWS_ENHANCEMENTS_NOTICE = (
    "Windows is giving this app only silence from the radio's USB input. "
    'Turn off "Audio enhancements" for this input in Windows Sound settings.'
)
"""The one plain-words notice raised when a shared-mode Windows capture stays
digitally silent (MOR-4030). Windows' default AI noise suppression gates
non-speech audio such as a radio's receive audio. The frontend carries the same
sentence in ``core.overlay.rxSilence``."""

_DEPENDENCY_HINT = (
    "USB audio backend requires optional dependencies sounddevice and numpy. "
    "Install with: pip install rigplane[bridge]"
)


def _is_silent_frame(frame: bytes) -> bool:
    """Cheap bit-exact-zero check — one memcmp, no per-sample Python loop."""
    return bool(frame) and frame == bytes(len(frame))


# Ordered by selection preference (lower index = stronger match). The
# C-Media identity ranks the Xiegu X6200's audio codec ahead of an unknown
# commodity device on platforms without topology resolution (MOR-219). It is
# placed after the explicit "usb audio" names so a vendor CODEC still wins
# when both are present.
_USB_NAME_PATTERNS: tuple[str, ...] = (
    "usb audio codec",
    "usb audio",
    "icom",
    "yaesu",
    "kenwood",
    "c-media",
    "cmedia",
    "ftdi",
)

AudioDirection = Literal["rx", "tx"]
"""A receive (``rx``) or transmit (``tx``) audio direction."""


class AudioDeviceSelectionError(RuntimeError):
    """Raised when no suitable USB audio device can be selected.

    ``detail_reason`` is the internal reason :func:`classify_audio_start_failure`
    publishes for the refusal: a class default, or the value the raise site
    names. ``candidates`` are the devices the refusal offered for explicit
    choice. ``missing_direction`` is the direction whose device is missing
    behind the refusal when it is one direction's own (MOR-6241).
    """

    detail_reason: AudioStartFailureDetailReason = "unclassified"
    tree_overrun: UsbTreeOverrun | None = None
    missing_direction: AudioDirection | None = None

    def __init__(
        self,
        message: str,
        *,
        candidates: tuple[AudioCandidate, ...] = (),
        detail_reason: AudioStartFailureDetailReason | None = None,
        missing_direction: AudioDirection | None = None,
    ) -> None:
        super().__init__(message)
        self.candidates = candidates
        if detail_reason is not None:
            self.detail_reason = detail_reason
        self.missing_direction = missing_direction


class AudioDeviceAmbiguousError(AudioDeviceSelectionError):
    """Several audio devices match and none can be chosen safely."""

    detail_reason: AudioStartFailureDetailReason = "override_ambiguous"


class AudioTopologyUnavailableError(AudioDeviceSelectionError):
    """The USB topology was not read, so the radio's audio pair is unknown."""

    detail_reason: AudioStartFailureDetailReason = "unavailable"
    pairing_check: PairingCheckFailure | None = None


class AudioDeviceHeldCardError(AudioDeviceSelectionError):
    """The radio's Linux sound card is held, so PortAudio never listed it.

    MOR-6256: raised in place of the not-found refusal the held card caused
    (``no_codec``, ``override_not_found`` or one direction's), chained from
    it. Only the reason changes: ``missing_direction`` is the replaced
    refusal's own, and the re-scan and retry treat it like that refusal.
    """

    detail_reason: AudioStartFailureDetailReason = "card_held_not_listed"


class AudioDriverLifecycleError(RuntimeError):
    """Raised on invalid USB audio lifecycle operations."""


class AudioAlreadyStartedError(AudioDriverLifecycleError):
    """Raised when starting an audio stream that is already running.

    Shared by the USB driver and the Icom LAN stream (MOR-563) so
    consumers can match the benign double-start case by type instead of
    message text. Subclasses :class:`AudioDriverLifecycleError` (and thus
    ``RuntimeError``) so existing ``except`` clauses keep catching it.
    """


class AudioNotStartedError(AudioDriverLifecycleError):
    """Raised when using an audio stream that has not been started.

    Shared by the USB driver and the Icom LAN stream (MOR-563).
    Subclasses :class:`AudioDriverLifecycleError` (and thus
    ``RuntimeError``) so existing ``except`` clauses keep catching it.
    """


class AudioCaptureOpenTimeoutError(AudioDriverLifecycleError):
    """Raised when a bounded off-loop PortAudio operation did not finish.

    Bench-observed (2026-08-11, MOR-1438): a macOS TCC microphone-consent
    prompt that never renders leaves the blocking CoreAudio open call
    hanging forever. The open now runs off the event loop (see
    ``UsbAudioDriver._open_stream``) and is bounded by
    ``capture_open_timeout``; a stuck open raises this instead of hanging
    the caller (and, before this fix, the whole event loop). MOR-2892
    widened the same treatment to every other PortAudio call reachable
    from the web server — the format probe (``Pa_IsFormatSupported``, the
    2026-09-28 stand freeze), device enumeration, and stream stop/close —
    so this now also fires when one of those exceeds the bound. Subclasses
    :class:`AudioDriverLifecycleError` so it flows through the SAME
    honest-downgrade path other lifecycle failures already use (MOR-582,
    ADR Sec3.4): the exception propagates to :class:`~rigplane.audio.bus.AudioBus`,
    which keeps ``rx_active``/``tx_active`` false and surfaces the failure
    to WS clients — no bespoke availability flag. The next subscriber
    attempt opens a fresh stream from scratch.
    """

    reason: Literal["open_timeout"] = "open_timeout"
    """Typed failure category, mirroring :func:`audio_start_failure_reason`.

    The same ``.reason`` shape the sibling capture-open refusal
    (``WindowsAudioTopologyError``) carries. Every raise site is a
    bound/saturation expiry the classifier reports as ``"open_timeout"``,
    so the category is a class-level constant — no per-site value to get
    wrong, no ``getattr`` fallback at the reader.
    """


class AudioWorkerPoolSaturatedError(AudioCaptureOpenTimeoutError):
    """The bounded worker pool cannot accept another operation."""


class AudioFormatUnsupportedError(AudioDriverLifecycleError):
    """Raised when the device accepts none of the requested stream formats."""


AudioStartFailureReason = Literal[
    "audio_library_missing",
    "usb_topology_names",
    "usb_topology_unavailable",
    "usb_ambiguous",
    "open_timeout",
    "device_in_use",
    "device_access_denied",
    "format",
    "radio_not_connected",
    "other",
]

AudioStartFailureDetailReason = Literal[
    # The shared USB pairing rule's own refusal, defined once in
    # ``_usb_pairing.RefusalReason``.
    RefusalReason,
    # Device selection around the rule.
    "override_ambiguous",
    "override_not_found",
    "no_rx_device",
    "no_tx_device",
    "topology_mismatch",
    # The stream open.
    "audio_library_missing",
    "open_timeout",
    "device_in_use",
    # A ``device_in_use`` whose cause Core knows: on Linux the radio's sound
    # card is held by another program, so the OS never listed it (MOR-6256).
    "card_held_not_listed",
    "device_access_denied",
    "format",
    # Core has no typed reason for it.
    "unclassified",
]
"""Why an audio start failed behind its category (MOR-5389): the shared USB
pairing rule's own refusal, the device selection around it, the stream open,
or ``unclassified``. Receivers keep a value they do not know."""


@dataclass(frozen=True, slots=True, kw_only=True)
class AudioStartFailureDetail:
    """Why an audio start failed, as far as Core can say without exception text.

    ``reason`` is the publishable category and ``detail_reason`` the internal
    reason behind it. ``offered`` are the devices a selection refusal itself
    offered for explicit choice; ``listed`` is what the OS lists for the
    radio: that offered list, or one taken after the failure by
    ``AudioBroadcaster._start_relay``. Either is ``None`` when no list exists.
    ``holder`` is the program holding the device, on ``device_in_use`` only.
    ``busy`` (:class:`AudioBusyFacts`, MOR-5628) is what that in-use refusal
    saw — the endpoint, the modes, the raw error and who holds it — or
    ``None`` for every other category and a refusal raised without them. It
    carries the endpoint's PortAudio name and the refusal's PortAudio error
    text: the local API publishes them (MOR-5628), and nothing else may.
    ``missing_direction`` (MOR-6241) is the direction whose device is
    missing when the refusal is one direction's own; ``None`` otherwise.
    """

    reason: AudioStartFailureReason
    detail_reason: AudioStartFailureDetailReason
    offered: tuple[AudioCandidate, ...] | None = None
    listed: tuple[AudioCandidate, ...] | None = None
    holder: str | None = None
    pairing_check: PairingCheckFailure | None = None
    tree_overrun: UsbTreeOverrun | None = None
    busy: AudioBusyFacts | None = None
    missing_direction: AudioDirection | None = None


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in chain:
        chain.append(current)
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return chain


def audio_start_failure_holder(exc: BaseException) -> str | None:
    """The holding program's executable name for a ``device_in_use`` failure.

    ``None`` for every other category and when no name was found. The name is a
    bare file name (see ``_usb_holder``). The typed facts behind it — the
    holder's class and pid, with the endpoint, the modes and the raw error —
    are ``AudioStartFailureDetail.busy`` (MOR-5628).
    """
    return classify_audio_start_failure(exc).holder


def audio_start_failure_reason(exc: BaseException) -> AudioStartFailureReason:
    """Classify an audio start failure by the exception types it chains.

    The category is safe to publish: it never carries exception text.
    """
    return classify_audio_start_failure(exc).reason


def _error_codes(error: BaseException) -> list[int]:
    """The integer codes in an open error's args and ``errno`` (never text).

    PortAudio reports its failures as ``(message, code[, host error])``;
    an ``OSError`` carries the code in ``errno`` instead. Message text is
    deliberately not read: on a localized Windows it is not English.
    """
    codes: list[int] = []

    def walk(value: object) -> None:
        if isinstance(value, bool):
            return
        if isinstance(value, int):
            codes.append(value)
        elif isinstance(value, (tuple, list)):
            for item in value:
                walk(item)

    walk(error.args)
    errno = getattr(error, "errno", None)
    if isinstance(errno, int) and not isinstance(errno, bool):
        codes.append(errno)
    return codes


def audio_start_failure_access_code(exc: BaseException) -> int | None:
    """The E_ACCESSDENIED code in the failure chain, or ``None``.

    HRESULT 0x80070005 shows up signed (``-2147024891``) or unsigned
    (``2147942405``); both are the same refusal. Decided by codes only,
    never by the (possibly localized) message text or the device name,
    so every radio maps the same way.
    """
    for error in _exception_chain(exc):
        for code in _error_codes(error):
            if code in _ACCESS_DENIED_CODES:
                return code
    return None


def classify_audio_start_failure(exc: BaseException) -> AudioStartFailureDetail:
    """Classify an audio start failure for publication (MOR-5389).

    Nothing here decides by exception text: the category, the internal reason
    and the offered devices are types and closed vocabularies, so the result
    is safe to publish. The one exception text that is published is the
    in-use refusal's own (``busy``, MOR-5628): the open layer takes it from
    the PortAudio error's fixed message, see ``AudioBusyFacts``.
    """
    from ._usb_pairing import WindowsAudioTopologyError

    chain = _exception_chain(exc)
    # A privacy/permission refusal is its own actionable category (P22):
    # the OS refusal code decides, never the message text or device name.
    # Checked before the type mapping so wrapping never hides it; a chain
    # the in-use verdict accepted can never carry this code (the busy
    # classifier carves access-denied out first).
    if audio_start_failure_access_code(exc) is not None:
        return AudioStartFailureDetail(
            reason="device_access_denied", detail_reason="device_access_denied"
        )
    reasons: tuple[
        tuple[
            type[BaseException], AudioStartFailureReason, AudioStartFailureDetailReason
        ],
        ...,
    ] = (
        (AudioLibraryMissingError, "audio_library_missing", "audio_library_missing"),
        (AudioCaptureOpenTimeoutError, "open_timeout", "open_timeout"),
        (AudioDeviceBusyError, "device_in_use", "device_in_use"),
        # MOR-6256: the held-card refusal publishes as in-use with its known
        # cause; it has no holder, facts or candidates (the chain has no
        # busy error), and keeps the replaced refusal's missing_direction.
        (AudioDeviceHeldCardError, "device_in_use", "card_held_not_listed"),
        (AudioFormatUnsupportedError, "format", "format"),
    )
    # The outermost classified exception is the newest failure.
    for error in chain:
        if isinstance(error, WindowsAudioTopologyError):
            return AudioStartFailureDetail(
                reason=error.refusal.wire_reason,
                detail_reason=error.refusal.reason,
                offered=error.candidates,
                listed=error.candidates,
                pairing_check=error.refusal.pairing_check,
                tree_overrun=getattr(error, "tree_overrun", None),
            )
        if isinstance(error, AudioDeviceAmbiguousError):
            return AudioStartFailureDetail(
                reason="usb_ambiguous",
                detail_reason=error.detail_reason,
                tree_overrun=error.tree_overrun,
                missing_direction=error.missing_direction,
            )
        if isinstance(error, AudioTopologyUnavailableError):
            # The name fallback listed the devices when it refused.
            return AudioStartFailureDetail(
                reason="usb_topology_unavailable",
                detail_reason=error.detail_reason,
                offered=error.candidates,
                listed=error.candidates,
                pairing_check=error.pairing_check,
                tree_overrun=error.tree_overrun,
                missing_direction=error.missing_direction,
            )
        for types, category, detail_reason in reasons:
            if isinstance(error, types):
                return AudioStartFailureDetail(
                    reason=category,
                    detail_reason=detail_reason,
                    holder=(
                        _in_use_holder(chain) if category == "device_in_use" else None
                    ),
                    busy=_in_use_facts(chain) if category == "device_in_use" else None,
                    missing_direction=getattr(error, "missing_direction", None),
                )
    # Nothing typed before it: a selection refusal Core does not classify
    # still knows why it refused.
    for error in chain:
        if isinstance(error, AudioDeviceSelectionError):
            return AudioStartFailureDetail(
                reason="other",
                detail_reason=error.detail_reason,
                tree_overrun=error.tree_overrun,
                missing_direction=error.missing_direction,
            )
    return AudioStartFailureDetail(reason="other", detail_reason="unclassified")


def _in_use_holder(chain: list[BaseException]) -> str | None:
    """The holder name of the first busy refusal in *chain*, if any."""
    for error in chain:
        if isinstance(error, AudioDeviceBusyError):
            return error.holder
    return None


def _in_use_facts(chain: list[BaseException]) -> AudioBusyFacts | None:
    """What the first busy refusal in *chain* saw, if it saw anything."""
    for error in chain:
        if isinstance(error, AudioDeviceBusyError):
            return error.facts
    return None


def audio_start_failure_details(
    exc: BaseException,
) -> tuple[AudioStartFailureReason, tuple[AudioCandidate, ...]]:
    """The category and the devices a selection refusal offered for it.

    The offer is ``()`` for every failure that carried none (MOR-4119).
    """
    detail = classify_audio_start_failure(exc)
    return detail.reason, detail.offered or ()


_DEFAULT_SAMPLE_RATE_CANDIDATES: tuple[int, ...] = (48_000, 24_000, 16_000, 8_000)

_CAPTURE_OPEN_TIMEOUT_S = 8.0
"""Default bound (seconds) on an RX/TX stream open, see ``_open_stream``."""

TX_HEALTH_RETIRED = 4
"""Torn-down TX-carrying streams whose last reading ``tx_write_health``
keeps (MOR-5849). A reading is handed out with every read until this many
newer streams have been torn down after it."""

_USB_TOPOLOGY_TIMEOUT_S = 5.0
# A caller can leave before a slow OS reader finishes. Bound the readers
# that accept a timeout (including the Windows PowerShell subprocess).
_USB_TOPOLOGY_READER_TIMEOUT_S = 30.0
_USB_SELECTION_RESERVE_S = 0.25

_CAPTURE_OPEN_MAX_WORKERS = 8
"""Size of the driver-owned open/close thread pool (MOR-1438, F3).

A DEDICATED pool, not ``loop.run_in_executor(None, ...)``'s process-wide
default executor: that pool is shared with the web server, eibi lookups,
diagnostics, and discovery, so a single wedged capture open would
permanently eat one of its threads and, given enough stuck opens, starve
those unrelated subsystems too. Sized for a couple of concurrent RX/TX
opens plus a couple of abandoned-handle closes running at once.

``_rx_lock``/``_tx_lock`` serialize CONCURRENT opens, NOT the pool's worker
budget (MOR-1573 correction of an earlier, wrong claim here): a wedged
open is abandoned (see ``_open_stream``) so the NEXT sequential open can
start while the stuck one's worker keeps running unattended in the
background. Enough sequential wedged opens against an otherwise-healthy
device still exhausts this pool one worker at a time. The saturation
check in ``_open_stream`` catches that case and fails fast with an honest
"pool saturated" error instead of letting the new open queue behind the
stuck ones and burn the full ``capture_open_timeout`` for an unrelated
reason.
"""


@contextmanager
def _portaudio_worker_com() -> Iterator[None]:
    """Scope COM to the Windows thread performing native stream operations.

    PortAudio initialization on another thread does not initialize this
    worker. WASAPI callback start marshals COM interfaces here. Never change
    an existing apartment or uninitialize an initialization owned by someone
    else; S_OK and S_FALSE both acquire one count that this scope releases.
    """
    if sys.platform != "win32":
        yield
        return

    import ctypes

    ole32 = ctypes.WinDLL("ole32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    ole32.CoInitializeEx.restype = ctypes.c_int32
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    hresult = int(ole32.CoInitializeEx(None, 0)) & 0xFFFFFFFF
    owned = hresult in (0, 1)
    if not owned and hresult != 0x80010106:  # RPC_E_CHANGED_MODE: already initialized.
        raise RuntimeError(
            f"Windows audio worker COM initialization failed: 0x{hresult:08x}"
        )
    try:
        yield
    finally:
        if owned:
            ole32.CoUninitialize()


def _drive_stream_open(coro: "Coroutine[Any, Any, None]") -> None:
    """Run a stream's ``start()``/``stop()`` coroutine to completion here.

    ``RxStream``/``TxStream`` implementations (PortAudio, Fake) perform no
    genuine async I/O inside ``start()``/``stop()`` — the real device open
    and close are synchronous CoreAudio/PortAudio calls made from an
    ``async def`` only for Protocol conformance — so driving the coroutine
    via a private event loop on a worker thread (MOR-1438) safely moves
    any blocking work off the caller's loop without changing the
    ``RxStream``/``TxStream`` contract. Reused for BOTH the initial open
    (:meth:`_BoundedPortAudioPool.open_stream_bounded`) and a late/abandoned
    handle's close (:meth:`_BoundedPortAudioPool.close_late_stream`, F2): a
    wedged device can block its ``stop()`` exactly as it blocked its ``start()``.
    """
    try:
        with _portaudio_worker_com():
            asyncio.run(coro)
    finally:
        # COM refusal precedes asyncio.run: do not leak that unawaited start.
        coro.close()


class _BoundedPortAudioPool:
    """ONE process-wide bounded off-loop submission path for PortAudio work.

    Stand incident (2026-09-28): a pending macOS microphone-permission
    prompt (TCC) blocked ``Pa_IsFormatSupported`` on the event-loop
    thread and froze the whole server (MOR-2892). Every web-reachable
    PortAudio call now runs here — the :class:`UsbAudioDriver` (probes,
    enumeration, opens/stops) AND the :class:`AudioBridge`
    (enumeration, starts/stops) — awaited no longer than the caller's
    bound. ONE pool and ONE saturation counter is the point: a second
    executor would let the two subsystems wedge each other's blind
    spot. Past the bound the request fails with one operator-readable
    warning while the server keeps answering; the abandoned work item
    keeps running unattended on its worker. ``inflight`` counts
    submitted-but-unfinished operations (MOR-1573): an abandoned call
    stays counted until its future resolves, so the fail-fast tracks
    REAL worker-pool pressure.
    """

    def __init__(self) -> None:
        # DEDICATED pool, not the process-wide default executor
        # (MOR-1438, F3; bound: ``_CAPTURE_OPEN_MAX_WORKERS``).
        # Non-daemon threads: a wedged-open thread delays ``atexit`` —
        # the same failure mode the frozen loop already had pre-fix.
        self._executor = ThreadPoolExecutor(
            max_workers=_CAPTURE_OPEN_MAX_WORKERS,
            thread_name_prefix="rigplane-audio-open",
        )
        self._inflight_lock = Lock()
        self.inflight = 0
        # A timed-out close still owns its worker and must not be run twice
        # concurrently. Cleanup retains the stream until success, even when
        # its caller (e.g. AudioBridge) drops the slot after logging an error.
        self._stops: dict[int, asyncio.Future[Any]] = {}
        self._cleanup_streams: dict[
            int, tuple[RxStream | TxStream | DuplexStream, str]
        ] = {}
        self._opens: dict[int, asyncio.Future[Any]] = {}
        self._stream_resources: dict[int, frozenset[tuple[int, str]]] = {}

    def submit_tracked(self, fn: Callable[[], Any]) -> "asyncio.Future[Any]":
        """Submit *fn* to the pool; ``inflight`` uncounts only on settle.

        Abandoned (timed-out) calls stay counted, keeping saturation honest.
        """
        loop = asyncio.get_running_loop()
        counter_lock = self._inflight_lock
        with counter_lock:
            if self.inflight >= _CAPTURE_OPEN_MAX_WORKERS:
                raise AudioWorkerPoolSaturatedError("PortAudio worker pool saturated.")
            self.inflight += 1
        try:
            future = loop.run_in_executor(self._executor, fn)
        except BaseException:
            with counter_lock:
                if self._inflight_lock is counter_lock:
                    self.inflight -= 1
            raise

        def _on_settled(_future: "asyncio.Future[Any]") -> None:
            with counter_lock:
                if self._inflight_lock is counter_lock:
                    self.inflight -= 1

        future.add_done_callback(_on_settled)
        return future

    def submit_tracked_sync(
        self, fn: Callable[[], Any], *, reserve_workers: int = 0
    ) -> Future[Any]:
        """Submit work without an event loop, sharing the same worker budget."""
        counter_lock = self._inflight_lock
        with counter_lock:
            if self.inflight >= _CAPTURE_OPEN_MAX_WORKERS - reserve_workers:
                raise AudioWorkerPoolSaturatedError("PortAudio worker pool saturated.")
            self.inflight += 1
        try:
            future = self._executor.submit(fn)
        except BaseException:
            with counter_lock:
                if self._inflight_lock is counter_lock:
                    self.inflight -= 1
            raise

        def settled(_future: object) -> None:
            with counter_lock:
                if self._inflight_lock is counter_lock:
                    self.inflight -= 1

        future.add_done_callback(settled)
        return future

    def run_bounded_sync(self, fn: Callable[[], Any], *, timeout: float) -> Any:
        """Bound synchronous readers with the same executor and worker budget."""
        deadline = time.monotonic() + timeout
        future = self.submit_tracked_sync(fn)
        result = future.result(timeout=max(0.0, deadline - time.monotonic()))
        if time.monotonic() > deadline:
            raise TimeoutError("Audio reader deadline expired.")
        return result

    async def run_bounded(
        self,
        fn: Callable[[], Any],
        *,
        what: str,
        direction: str,
        timeout: float,
        warn_on_timeout: bool = True,
    ) -> Any:
        """Run a blocking call off the loop, bounded.

        An abandoned item has no stream handle to late-close and remains
        counted until its worker settles.
        """

        def log_safe(level: int, message: str, *args: Any) -> None:
            try:
                logger.log(level, message, *args)
            except Exception:
                pass

        if self.inflight >= _CAPTURE_OPEN_MAX_WORKERS:
            log_safe(
                logging.WARNING,
                "usb-audio: PortAudio worker pool saturated by %d stuck "
                "operation(s) — failing fast instead of queuing behind them",
                self.inflight,
            )
            raise AudioWorkerPoolSaturatedError(
                f"PortAudio worker pool saturated by "
                f"{self.inflight} stuck operation(s)."
            )

        operation_id = next(_PORTAUDIO_OPERATION_IDS)
        state_lock = Lock()
        caller_state: str | None = None
        native_state = "pending"

        def log_state() -> None:
            log_safe(
                logging.INFO,
                "usb-audio: PortAudio operation %d caller=%s native=%s",
                operation_id,
                caller_state,
                native_state,
            )

        def record_terminal(outcome: str) -> None:
            nonlocal native_state
            with state_lock:
                native_state = outcome
                if caller_state is not None:
                    log_state()

        def run() -> Any:
            outcome = "failed"
            try:
                result = fn()
                outcome = "completed"
                return result
            finally:
                record_terminal(outcome)

        future = self.submit_tracked(run)
        future.add_done_callback(
            lambda done: None if done.cancelled() else done.exception()
        )
        try:
            _done, pending = await asyncio.wait({future}, timeout=timeout)
            if future not in pending:
                return future.result()
        except asyncio.CancelledError:
            with state_lock:
                caller_state = "cancelled"
                log_state()
            raise
        with state_lock:
            caller_state = "timed_out"
            log_state()
        if warn_on_timeout:
            log_safe(
                logging.WARNING,
                "usb-audio: PortAudio operation %d did not finish within %.1fs "
                "— an OS audio "
                "device call is stuck; a microphone permission prompt may "
                "be pending on the computer running RigPlane (macOS: grant "
                "Microphone access to the app that launched the server, "
                "e.g. Terminal); failing this audio request",
                operation_id,
                timeout,
            )
        raise AudioCaptureOpenTimeoutError(
            f"{direction.upper()} {what} timed out after {timeout}s."
        )

    async def open_stream_bounded(
        self,
        stream: "RxStream | TxStream | DuplexStream",
        start_coro: "Coroutine[Any, Any, None]",
        *,
        direction: str,
        timeout: float,
        what: str = "capture open",
        resources: frozenset[tuple[int, str]] | None = None,
    ) -> None:
        """Start a stream off the loop, bounded, with late-close cleanup.

        Saturation fail-fast (MOR-1573), the bounded await, and the
        abandoned-open cleanup (MOR-1438 F1/F2). The fail-fast path
        closes the pre-constructed *start_coro* explicitly (else Python
        warns "coroutine was never awaited"). *what* names the
        operation in warnings (bridge legs open through here too).
        """
        if self.inflight >= _CAPTURE_OPEN_MAX_WORKERS:
            logger.warning(
                "usb-audio: %s %s worker pool saturated by %d "
                "stuck open(s) — failing fast instead of queuing behind "
                "them",
                direction.upper(),
                what,
                self.inflight,
            )
            start_coro.close()
            raise AudioCaptureOpenTimeoutError(
                f"{direction.upper()} {what} worker pool saturated "
                f"by {self.inflight} stuck open(s)."
            )

        deadline = asyncio.get_running_loop().time() + timeout
        try:
            for old_stream, old_direction in list(self._cleanup_streams.values()):
                key = id(old_stream)
                if key not in self._cleanup_streams:
                    continue
                old_resources = self._stream_resources.get(key)
                if (
                    resources is not None
                    and old_resources is not None
                    and resources.isdisjoint(old_resources)
                ):
                    continue
                await self.stop_stream_bounded(
                    old_stream,
                    direction=old_direction,
                    timeout=max(0.0, deadline - asyncio.get_running_loop().time()),
                )
        except BaseException:
            start_coro.close()
            raise
        if asyncio.get_running_loop().time() >= deadline:
            start_coro.close()
            raise AudioCaptureOpenTimeoutError(
                f"{direction.upper()} cleanup exhausted the open timeout."
            )
        if self.inflight >= _CAPTURE_OPEN_MAX_WORKERS:
            start_coro.close()
            raise AudioCaptureOpenTimeoutError(
                "PortAudio worker pool saturated after cleanup."
            )
        for key, opening in self._opens.items():
            old_resources = self._stream_resources.get(key)
            if (
                not opening.done()
                and resources is not None
                and old_resources is not None
                and not resources.isdisjoint(old_resources)
            ):
                start_coro.close()
                raise AudioCaptureOpenTimeoutError(
                    f"{direction.upper()} endpoint still has a pending open."
                )
        key = id(stream)
        previous_resources = self._stream_resources.get(key)
        if resources is not None:
            self._stream_resources[key] = resources
        try:
            future = self.submit_tracked(lambda: _drive_stream_open(start_coro))
        except BaseException:
            if resources is not None:
                if previous_resources is None:
                    self._stream_resources.pop(key, None)
                else:
                    self._stream_resources[key] = previous_resources
            start_coro.close()
            raise
        self._opens[key] = future

        def settled(done: asyncio.Future[Any]) -> None:
            if self._opens.get(key) is done:
                del self._opens[key]
            if not done.cancelled() and done.exception() is not None:
                self._cleanup_streams[key] = stream, direction

        future.add_done_callback(settled)
        try:
            _done, pending = await asyncio.wait(
                {future},
                timeout=max(0.0, deadline - asyncio.get_running_loop().time()),
            )
        except asyncio.CancelledError:
            self.abandon_open(future, stream, direction, what)
            raise
        if future in pending:
            self.abandon_open(future, stream, direction, what)
            logger.warning(
                "usb-audio: %s %s timed out after %.1fs — likely "
                "blocked on OS capture-permission consent (macOS TCC "
                "microphone-consent prompt that never rendered, see "
                "MOR-1420); marking %s audio unavailable for this session, "
                "will retry on the next subscriber",
                direction.upper(),
                what,
                timeout,
                direction,
            )
            raise AudioCaptureOpenTimeoutError(
                f"{direction.upper()} {what} timed out after {timeout}s."
            )
        future.result()  # re-raise the open's own exception, if any

    def abandon_open(
        self,
        future: "asyncio.Future[None]",
        stream: "RxStream | TxStream | DuplexStream",
        direction: str,
        what: str = "capture open",
    ) -> None:
        """Detach from a still-running background open (MOR-1438, F1).

        Nobody awaits *future* any more, so :meth:`close_late_stream`
        closes the handle when it settles (else a late open flips
        ``running`` True with no consumer). An already-settled future
        closes immediately.
        """
        self._cleanup_streams[id(stream)] = stream, direction
        if future.done():
            self.close_late_stream(future, stream, direction, what)
            return

        def _on_late_open(late_future: "asyncio.Future[None]") -> None:
            self.close_late_stream(late_future, stream, direction, what)

        future.add_done_callback(_on_late_open)

    def close_late_stream(
        self,
        future: "asyncio.Future[None]",
        stream: "RxStream | TxStream | DuplexStream",
        direction: str,
        what: str = "capture open",
    ) -> None:
        """Close a stream handle that finished opening after abandonment.

        Fires as a done-callback ON THE EVENT-LOOP THREAD, but the close
        itself runs on this pool via :func:`_drive_stream_open`
        (MOR-1438, F2) — a wedged device blocks ``stop()`` exactly as
        it blocked ``start()`` — and is COUNTED via
        :meth:`submit_tracked` (MOR-2892). An unclosed late handle
        would hold the OS device open forever. Even a late open exception can
        retain a native handle when its own cleanup failed.
        """
        if future.cancelled():
            return
        exc = future.exception()
        if exc is not None:
            logger.warning(
                "usb-audio: %s %s abandoned and later failed: %s",
                direction.upper(),
                what,
                exc,
                exc_info=exc,
            )
        else:
            logger.warning(
                "usb-audio: %s %s completed after it was abandoned "
                "— closing the late handle instead of leaking it",
                direction.upper(),
                what,
            )
        self._cleanup_streams[id(stream)] = stream, direction
        try:
            close_future = self._submit_stop(stream)
        except AudioCaptureOpenTimeoutError:
            logger.warning("usb-audio: retaining late %s handle for cleanup", direction)
            return

        def _on_close_done(done_future: "asyncio.Future[None]") -> None:
            if done_future.cancelled():
                return
            exc = done_future.exception()
            if exc is not None:
                logger.debug(
                    "usb-audio: failed to close late %s handle",
                    direction,
                    exc_info=exc,
                )

        close_future.add_done_callback(_on_close_done)

    def _submit_stop(
        self, stream: "RxStream | TxStream | DuplexStream"
    ) -> "asyncio.Future[Any]":
        key = id(stream)
        opening = self._opens.get(key)
        if opening is not None and not opening.done():
            raise AudioCaptureOpenTimeoutError("Stream start has not settled.")
        pending = self._stops.get(key)
        if pending is not None:
            return pending
        if self.inflight >= _CAPTURE_OPEN_MAX_WORKERS:
            logger.warning(
                "usb-audio: PortAudio worker pool saturated during stream stop"
            )
            raise AudioCaptureOpenTimeoutError(
                "PortAudio worker pool saturated during cleanup."
            )
        future = self.submit_tracked(lambda: _drive_stream_open(stream.stop()))
        self._stops[key] = future

        def settled(done: "asyncio.Future[Any]") -> None:
            if self._stops.get(key) is done:
                del self._stops[key]
            if not done.cancelled() and done.exception() is None:
                self._cleanup_streams.pop(key, None)
                self._stream_resources.pop(key, None)

        future.add_done_callback(settled)
        return future

    async def stop_stream_bounded(
        self,
        stream: "RxStream | TxStream | DuplexStream",
        *,
        direction: str,
        timeout: float,
    ) -> None:
        """Stop/close *stream* off the loop, bounded.

        A real ``stream.stop()`` is a synchronous Pa_StopStream +
        Pa_CloseStream pair — the same blocking call class kept off the
        loop. ``close_late_stream`` already drives the ABANDONED-handle
        close; this covers every ordinary stop path.
        """
        # The pool is the cleanup owner if a caller logs/refuses this error
        # and discards its slot. Explicit opens retry retained cleanup before
        # constructing native streams; no automatic retry is scheduled.
        key = id(stream)
        self._cleanup_streams[key] = stream, direction
        deadline = asyncio.get_running_loop().time() + timeout
        opening = self._opens.get(key)
        if opening is not None:
            _done, pending = await asyncio.wait({opening}, timeout=timeout)
            if opening in pending:
                raise AudioCaptureOpenTimeoutError(
                    f"{direction.upper()} stream start has not settled."
                )
            if key not in self._cleanup_streams:
                return
        future = self._submit_stop(stream)
        _done, pending = await asyncio.wait(
            {future},
            timeout=max(0.0, deadline - asyncio.get_running_loop().time()),
        )
        if future in pending:
            logger.warning(
                "usb-audio: %s stream stop did not finish within %.1fs — retaining "
                "the handle until native cleanup succeeds",
                direction.upper(),
                timeout,
            )
            raise AudioCaptureOpenTimeoutError(
                f"{direction.upper()} stream stop timed out after {timeout}s."
            )
        future.result()


bounded_portaudio_pool = _BoundedPortAudioPool()
"""Module singleton shared by ``UsbAudioDriver`` and ``AudioBridge``.

One executor, one bound, one counter — deliberately NOT per-instance
(MOR-2892 review round 1)."""


@dataclass(frozen=True, slots=True)
class UsbAudioDevice:
    """Normalized USB audio device descriptor."""

    index: int
    name: str
    input_channels: int
    output_channels: int
    default_samplerate: int = 48_000
    is_default_input: bool = False
    is_default_output: bool = False
    platform_uid: str = ""

    @property
    def supports_rx(self) -> bool:
        """Whether the device can capture RX audio from radio (input channels)."""
        return self.input_channels > 0

    @property
    def supports_tx(self) -> bool:
        """Whether the device can play TX audio to radio (output channels)."""
        return self.output_channels > 0

    @property
    def duplex(self) -> bool:
        """Whether the device supports both capture and playback."""
        return self.supports_rx and self.supports_tx

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-friendly device descriptor for diagnostics."""

        return {
            "index": self.index,
            "name": self.name,
            "input_channels": self.input_channels,
            "output_channels": self.output_channels,
            "default_samplerate": self.default_samplerate,
            "platform_uid": self.platform_uid,
        }


@dataclass(frozen=True, slots=True)
class UsbAudioStreamContract:
    """Effective OS audio-device stream contract for one direction."""

    direction: str
    device: UsbAudioDevice
    sample_rate_hz: int
    channels: int
    frame_ms: int
    sample_rate_source: str
    channel_source: str = "requested"
    fallback_reason: str | None = None
    open_channels: int | None = None
    """Device-native channel count the OS stream is opened at.

    ``None`` means the stream opens at ``channels`` (open == deliver). It is set
    only when the device is opened at MORE channels than downstream consumes —
    i.e. a 1- or 2-channel deliver request on an N-channel device (PipeWire
    ``pulse`` = 32 ch, BlackHole = 16 ch, any 4/6/8-channel interface,
    MOR-4029): the stream opens at the native count and software-downmixes back
    to ``channels`` (MOR-504 generalized beyond open=2). ``channels`` always
    stays the DELIVERED count (downstream DSP is 48 kHz), so diagnostics and
    the fixed-frame contract see the delivered layout.
    """

    @property
    def effective_open_channels(self) -> int:
        """Channel count to open the OS stream at (defaults to ``channels``)."""
        return self.channels if self.open_channels is None else self.open_channels

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "direction": self.direction,
            "device": self.device.to_dict(),
            "sample_rate_hz": self.sample_rate_hz,
            "channels": self.channels,
            "frame_ms": self.frame_ms,
            "sample_rate_source": self.sample_rate_source,
            "channel_source": self.channel_source,
        }
        if self.fallback_reason:
            payload["fallback_reason"] = self.fallback_reason
        if self.open_channels is not None:
            payload["open_channels"] = self.open_channels
        return payload


@dataclass(frozen=True, slots=True)
class UsbAudioContract:
    """Effective RX/TX OS audio contract for a USB-audio radio path."""

    rx: UsbAudioStreamContract | None = None
    tx: UsbAudioStreamContract | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "rx": self.rx.to_dict() if self.rx is not None else None,
            "tx": self.tx.to_dict() if self.tx is not None else None,
        }


def _safe_int(value: object, default: int = 0) -> int:
    try:
        if isinstance(value, (int, float, str, bytes, bytearray)):
            return int(value)
        return default
    except (TypeError, ValueError):
        return default


def _name_score(name: str) -> int:
    lowered = name.lower()
    for idx, pattern in enumerate(_USB_NAME_PATTERNS):
        if pattern in lowered:
            return idx
    return 99


_NAME_CLASSES = tuple(
    pattern.replace(" ", "_").replace("-", "_") for pattern in _USB_NAME_PATTERNS
)


def audio_candidate_name_class(name: str) -> str:
    """The radio-name heuristic's class of a device *name* (MOR-5389).

    The ``_USB_NAME_PATTERNS`` entry ``_name_score`` matched, or ``"other"``:
    a closed vocabulary, so a candidate can be described without publishing
    the name itself.
    """
    score = _name_score(name)
    return _NAME_CLASSES[score] if score < len(_NAME_CLASSES) else "other"


def _format_device_choices(devices: list[UsbAudioDevice]) -> str:
    choices: list[str] = []
    for dev in sorted(devices, key=lambda item: (item.index, item.name.lower())):
        label = f"[{dev.index}] {dev.name}"
        if dev.platform_uid:
            label = f"{label} ({dev.platform_uid})"
        choices.append(label)
    return ", ".join(choices) or "<none>"


def _unique_override_match(
    matches: list[UsbAudioDevice],
    *,
    override: str,
    direction: str,
) -> UsbAudioDevice | None:
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        available = _format_device_choices(matches)
        raise AudioDeviceAmbiguousError(
            f"Ambiguous {direction.upper()} device override {override!r}. "
            f"Matching {direction.upper()} devices: {available}"
        )
    return None


def _find_by_override(
    devices: list[UsbAudioDevice],
    *,
    override: str,
    direction: str,
    snapshot: UsbSnapshot | None = None,
    prefer_hostapi: str | None = None,
) -> UsbAudioDevice:
    selector = override.strip()
    if not selector:
        raise AudioDeviceSelectionError(
            f"{direction.upper()} device override must be a non-empty string.",
            detail_reason="override_not_found",
        )

    index_matches = [
        dev
        for dev in devices
        if selector in {str(dev.index), f"[{dev.index}]", f"index:{dev.index}"}
    ]
    match = _unique_override_match(
        index_matches,
        override=selector,
        direction=direction,
    )
    if match is not None:
        return match

    api_name, separator, identity = override.partition("|")
    stable_selector = bool(separator) and (
        identity.lower().startswith(("name:", "swd\\"))
        or (
            snapshot is not None
            and any(
                api.name.casefold() == api_name.casefold()
                for api in snapshot.portaudio.hostapis
            )
        )
    )
    if stable_selector:
        selector = override
        stable_matches = []
        if snapshot is not None:
            flow: Flow = "capture" if direction == "rx" else "render"
            apis = {api.index: api for api in snapshot.portaudio.hostapis}
            records = {record.index: record for record in snapshot.portaudio.devices}
            for dev in devices:
                record = records.get(dev.index)
                if record is None or record.name != dev.name:
                    continue
                api = apis.get(record.hostapi)
                if api is not None and (
                    (
                        identity.casefold().startswith("name:")
                        and api.name == api_name
                        and record.name == identity[len("name:") :]
                    )
                    or candidate_stable_id(snapshot, record, api, flow) == selector
                ):
                    stable_matches.append(dev)
            # MOR-4030: with a preferred host API the saved host-API prefix is
            # advisory: the same endpoint on the preferred host API wins, so a
            # selector saved as ``MME|...`` keeps working when WASAPI is
            # preferred. No unique twin there keeps the saved choice.
            if prefer_hostapi is not None:
                twins = [
                    dev
                    for record, api in same_endpoint_records(snapshot, selector, flow)
                    if api.name == prefer_hostapi
                    for dev in devices
                    if dev.index == record.index and dev.name == record.name
                ]
                if len(twins) == 1:
                    return twins[0]
        match = _unique_override_match(
            stable_matches, override=selector, direction=direction
        )
        if match is not None:
            return match

    exact = [
        dev
        for dev in devices
        if not stable_selector
        and (
            dev.name == selector or (dev.platform_uid and dev.platform_uid == selector)
        )
    ]
    match = _unique_override_match(
        exact,
        override=selector,
        direction=direction,
    )
    if match is not None:
        return match

    selector_ci = selector.lower()
    exact_ci = [
        dev
        for dev in devices
        if not stable_selector
        and (
            dev.name.lower() == selector_ci
            or (dev.platform_uid and dev.platform_uid.lower() == selector_ci)
        )
    ]
    match = _unique_override_match(
        exact_ci,
        override=selector,
        direction=direction,
    )
    if match is not None:
        return match

    partial = [
        dev
        for dev in devices
        if not stable_selector
        and (
            selector_ci in dev.name.lower()
            or (dev.platform_uid and selector_ci in dev.platform_uid.lower())
        )
    ]
    match = _unique_override_match(
        partial,
        override=selector,
        direction=direction,
    )
    if match is not None:
        return match

    available = _format_device_choices(devices)
    raise AudioDeviceSelectionError(
        f"Unknown {direction.upper()} device override {selector!r}. "
        f"Available {direction.upper()} devices: {available}",
        detail_reason="override_not_found",
    )


def _auto_pick(
    devices: list[UsbAudioDevice],
    *,
    direction: str,
) -> UsbAudioDevice:
    if direction == "rx":
        default_attr = "is_default_input"
    else:
        default_attr = "is_default_output"
    ranked = sorted(
        devices,
        key=lambda dev: (
            _name_score(dev.name),
            0 if getattr(dev, default_attr) else 1,
            dev.index,
            dev.name.lower(),
        ),
    )
    return ranked[0]


def _no_device(direction: AudioDirection) -> AudioDeviceSelectionError:
    """A direction's own refusal: nothing is listed for it."""
    return AudioDeviceSelectionError(
        f"No suitable {direction.upper()} USB audio device was found.",
        detail_reason="no_rx_device" if direction == "rx" else "no_tx_device",
        missing_direction=direction,
    )


SelectionRefusal = AudioDeviceSelectionError | WindowsAudioTopologyError
"""What a direction's selection refused with; its start raises it."""


def _held_card_selection(
    selection: UsbAudioSelection,
    records: RawWindows | RawMacos | RawLinux,
    card: str | None,
    saved: tuple[str | None, str | None],
) -> UsbAudioSelection:
    """The selection with a held Linux card's refusals named in-use (MOR-6256).

    PortAudio opens each ALSA card to read its capabilities and silently
    drops one another program holds, so the radio's held card fails as "not
    found" (``no_codec``, ``override_not_found`` or a missing direction).
    Where the pairing proves the card is the radio's — its ``unlisted_card``
    or the paired ``codec_node`` — each refused side whose own direction of
    the card reads held right now is replaced by the held-card refusal,
    chained from it and keeping its ``missing_direction``: the reason
    changes, nothing else. A saved selector counts only when it means this
    card (the stable path form or the card's name); a side without one that
    inherited the other side's refusal is judged with the other side's
    selector, so a saved external card that is gone never turns into "the
    radio's card is held". No device, program or person name in the error.
    """
    if not (isinstance(records, RawLinux) and card):
        return selection
    row = next((r for r in records.audio_devices if r.get("usb_device") == card), {})
    card_num = str(row.get("device", ""))[4:]
    name = endpoint_name_key(f"{row.get('name', '')} (hw:{card_num},0)")
    sides: list[UsbAudioDevice | SelectionRefusal] = []
    plans = zip((selection.rx, selection.tx), ("capture", "render"), strict=True)
    for index, (side, flow) in enumerate(plans):
        selector = saved[index] if saved[index] is not None else saved[1 - index]
        reason = getattr(side, "detail_reason", None) or getattr(side, "reason", None)
        target = (selector or "").partition("|")[2]
        means_card = (card + ":pcm0").casefold() == target.casefold() or (
            endpoint_name_key(target.removeprefix("name:")) == name
        )
        if (
            reason in ("no_codec", "override_not_found", "no_rx_device", "no_tx_device")
            and (selector is None or means_card)
            and _usb_raw_linux.alsa_direction_held(row, flow) is True
        ):
            held = AudioDeviceHeldCardError(
                "The radio's sound card is in use and was not listed.",
                missing_direction=getattr(side, "missing_direction", None),
            )
            held.__cause__ = side
            side = held
        sides.append(side)
    return UsbAudioSelection(sides[0], sides[1])


@dataclass(frozen=True, slots=True)
class UsbAudioSelection:
    """What device selection found for each direction (MOR-6241).

    Each side is the device, or the refusal a start of that direction
    raises. A start raises only the refusal of the direction it needs;
    duplex needs both devices. Every selection path fills this one result:
    saved or automatic devices without a topology, saved selectors against
    a snapshot, and USB pairing.
    """

    rx: UsbAudioDevice | SelectionRefusal
    tx: UsbAudioDevice | SelectionRefusal

    def device(self, direction: AudioDirection) -> UsbAudioDevice:
        """The device for *direction*, or that direction's own refusal raised."""
        side = self.rx if direction == "rx" else self.tx
        if isinstance(side, Exception):
            raise side
        return side

    @property
    def found(self) -> tuple[UsbAudioDevice | None, UsbAudioDevice | None]:
        """Both sides as the selection cache keeps them: ``None`` where refused."""
        rx, tx = self.rx, self.tx
        return (
            None if isinstance(rx, Exception) else rx,
            None if isinstance(tx, Exception) else tx,
        )

    def __iter__(self) -> Iterator[UsbAudioDevice]:
        """The strict pair: both devices, or the first missing side's refusal."""
        yield self.device("rx")
        yield self.device("tx")


def _select_usb_audio_devices(
    devices: list[UsbAudioDevice],
    *,
    rx_device: str | None,
    tx_device: str | None,
    snapshot: UsbSnapshot | None = None,
    prefer_hostapi: str | None = None,
) -> UsbAudioSelection:
    """Select RX/TX devices, each direction on its own (MOR-6241).

    A saved device that is listed is used whatever became of the other
    direction. A saved device that is not listed refuses its own direction
    with ``override_not_found`` and is never replaced by another. A
    direction nothing is saved for takes the device saved for the other
    direction and, when that one is not listed, refuses with it: no
    stranger is picked in its place. A direction nothing is listed for
    refuses with its own reason. Without saved devices, a device carrying
    both directions is preferred.
    """
    rx_candidates = [dev for dev in devices if dev.supports_rx]
    tx_candidates = [dev for dev in devices if dev.supports_tx]
    duplex_candidates = [dev for dev in devices if dev.duplex]
    plans: tuple[
        tuple[
            AudioDirection,
            str | None,
            list[UsbAudioDevice],
            Callable[[UsbAudioDevice], bool],
        ],
        ...,
    ] = (
        ("rx", rx_device, rx_candidates, lambda dev: dev.supports_rx),
        ("tx", tx_device, tx_candidates, lambda dev: dev.supports_tx),
    )
    found: dict[str, UsbAudioDevice] = {}
    refusals: dict[str, AudioDeviceSelectionError] = {}

    for direction, override, candidates, _ in plans:
        if override is None:
            continue
        try:
            found[direction] = _find_by_override(
                candidates,
                override=override,
                direction=direction,
                snapshot=snapshot,
                prefer_hostapi=prefer_hostapi,
            )
        except AudioDeviceSelectionError as exc:
            if exc.detail_reason == "override_not_found":
                exc.missing_direction = direction
            refusals[direction] = exc
    for direction, _, candidates, _ in plans:
        if not candidates and direction not in refusals:
            refusals[direction] = _no_device(direction)
    pick = _auto_pick(duplex_candidates, direction="rx") if duplex_candidates else None
    for index, (direction, override, candidates, supports) in enumerate(plans):
        other, other_override, _, _ = plans[1 - index]
        if override is not None or direction in found or direction in refusals:
            continue
        if other_override is None:
            found[direction] = pick or _auto_pick(candidates, direction=direction)
        elif other in found and supports(found[other]):
            found[direction] = found[other]
        elif other in found:
            found[direction] = _auto_pick(candidates, direction=direction)
        else:
            refusals[direction] = refusals[other]

    def side(direction: str) -> UsbAudioDevice | AudioDeviceSelectionError:
        return found[direction] if direction in found else refusals[direction]

    return UsbAudioSelection(side("rx"), side("tx"))


def select_usb_audio_devices(
    devices: list[UsbAudioDevice],
    *,
    rx_device: str | None = None,
    tx_device: str | None = None,
    snapshot: UsbSnapshot | None = None,
    prefer_hostapi: str | None = None,
) -> tuple[UsbAudioDevice, UsbAudioDevice]:
    """Select RX/TX devices deterministically with override precedence.

    Strict: a direction without a device raises its refusal, RX before TX.
    The per-direction result is :func:`_select_usb_audio_devices`.

    *prefer_hostapi* (MOR-4030) names the host API a stable ``<host API>|...``
    selector moves to when the same endpoint is listed there.
    """
    selection = _select_usb_audio_devices(
        devices,
        rx_device=rx_device,
        tx_device=tx_device,
        snapshot=snapshot,
        prefer_hostapi=prefer_hostapi,
    )
    return selection.device("rx"), selection.device("tx")


def _mapped_device(
    devices: list[UsbAudioDevice], index: int | None, direction: AudioDirection
) -> UsbAudioDevice | AudioDeviceSelectionError:
    """The enumerated device a pairing index names, or the direction's refusal.

    A pairing without an index for the direction (the OS lists only the
    codec's other direction) is that direction's own refusal (MOR-6241). An
    index naming no enumerated device with that direction is the topology
    mismatch it always was — refused for that direction alone, so the other
    one still starts.
    """
    if index is None:
        return _no_device(direction)
    device = next((dev for dev in devices if dev.index == index), None)
    if device is None or not getattr(device, "supports_" + direction):
        return AudioDeviceSelectionError(
            "USB topology does not match enumerated audio devices.",
            detail_reason="topology_mismatch",
            missing_direction=direction,
        )
    return device


def _get_uid_map() -> dict[str, str]:
    """Return CoreAudio name→UID map on macOS, empty dict elsewhere."""
    if sys.platform != "darwin":
        return {}
    try:
        from rigplane.audio._macos_uid import get_device_uid_map

        return get_device_uid_map()
    except Exception:
        logger.debug("CoreAudio UID lookup unavailable", exc_info=True)
        return {}


def _device_info_to_usb(
    info: AudioDeviceInfo,
    uid_map: dict[str, str],
) -> UsbAudioDevice:
    """Convert an :class:`AudioDeviceInfo` to a :class:`UsbAudioDevice`."""
    return UsbAudioDevice(
        index=int(info.id),
        name=info.name,
        input_channels=info.input_channels,
        output_channels=info.output_channels,
        default_samplerate=info.default_samplerate,
        is_default_input=info.is_default_input,
        is_default_output=info.is_default_output,
        platform_uid=(
            info.platform_uid
            or uid_map.get(info.name, "")
            or _platform_uid_from_device_name(info.name)
        ),
    )


def _devices_from_backend(backend: AudioBackend) -> list[UsbAudioDevice]:
    """List devices from a backend, enriching with platform UIDs."""
    uid_map = _get_uid_map()
    return [_device_info_to_usb(info, uid_map) for info in backend.list_devices()]


def _read_portaudio_enumeration(
    sd_module: Any | None,
) -> PortAudioEnumeration | None:
    """Read the PortAudio enumeration under the native-access guard."""
    from ._portaudio_enum import read_portaudio_enumeration

    with portaudio_native_access():
        return read_portaudio_enumeration(sd_module) if sd_module is not None else None


def _snapshot_from_records(
    records: RawWindows | RawMacos | RawLinux,
    enumeration: PortAudioEnumeration | None,
) -> UsbSnapshot:
    """Adapt raw OS topology plus a PortAudio enumeration into one snapshot."""
    from ._usb_adapt_linux import adapt_linux
    from ._usb_adapt_macos import adapt_macos
    from ._usb_adapt_windows import adapt_windows

    if isinstance(records, (RawMacos, RawLinux)):
        if enumeration is None:
            from ._portaudio_enum import PortAudioEnumeration

            enumeration = PortAudioEnumeration((), (), 0, False)
        return (
            adapt_linux(records, enumeration)
            if isinstance(records, RawLinux)
            else adapt_macos(records, enumeration)
        )
    session: dict[str, Any] = {
        "raw": {
            "windows": records.to_json_dict(),
            "serial_ports": [],
        }
    }
    if enumeration is not None:
        session["raw"]["portaudio"] = enumeration.to_json_dict()
    return adapt_windows(session)


def list_usb_audio_devices(sounddevice_module: Any) -> list[UsbAudioDevice]:
    """Return normalized system audio devices.

    .. deprecated::
        Prefer :func:`_devices_from_backend` with an :class:`AudioBackend`.
        This function is kept for backward compatibility with CLI code.
    """
    with portaudio_native_access():
        raw_devices = list(sounddevice_module.query_devices())
    default_input_idx: int | None = None
    default_output_idx: int | None = None
    default_raw = getattr(getattr(sounddevice_module, "default", None), "device", None)
    if isinstance(default_raw, (list, tuple)) and len(default_raw) >= 2:
        default_input_idx = _safe_int(default_raw[0], default=-1)
        default_output_idx = _safe_int(default_raw[1], default=-1)

    uid_map = _get_uid_map()

    normalized: list[UsbAudioDevice] = []
    for idx, raw in enumerate(raw_devices):
        index = _safe_int(raw.get("index", idx), default=idx)
        name = str(raw.get("name", f"device-{index}"))
        normalized.append(
            UsbAudioDevice(
                index=index,
                name=name,
                input_channels=_safe_int(raw.get("max_input_channels")),
                output_channels=_safe_int(raw.get("max_output_channels")),
                default_samplerate=_safe_int(
                    raw.get("default_samplerate"), default=48_000
                ),
                is_default_input=(
                    default_input_idx is not None and index == default_input_idx
                ),
                is_default_output=(
                    default_output_idx is not None and index == default_output_idx
                ),
                platform_uid=uid_map.get(name, "")
                or _platform_uid_from_device_name(name),
            )
        )
    return normalized


def _extract_sounddevice_module(backend: AudioBackend) -> Any | None:
    """Extract the underlying sounddevice module from a PortAudioBackend."""
    if isinstance(backend, PortAudioBackend):
        return backend.sounddevice_module
    return None


def resolve_usb_duplex_mode(
    rx_dev: UsbAudioDevice,
    tx_dev: UsbAudioDevice,
) -> Literal["full", "exclusive"]:
    """Resolve the USB duplex policy for a selected RX/TX device pair.

    Returns ``"exclusive"`` iff the platform is macOS AND RX and TX resolve
    to the same device index AND the device is a real CODEC (not a virtual
    loopback such as the RigPlane Virtual Cable/VB-Cable/PipeWire). On macOS CoreAudio, two separate
    streams on one real C-Media USB CODEC fail with AUHAL -50 (MOR-531), so
    such a device must be owned exclusively by ONE full-duplex stream.
    Everything else — separate devices, virtual loopbacks, non-macOS
    platforms — supports the two-stream path: ``"full"``.

    The platform identity is read through ``platform.system()`` on this
    module's ``platform`` attribute — the same seam
    ``UsbAudioDriver._ensure_selected_devices`` and
    ``UsbAudioDriver._select_devices_bounded`` already consult — so one
    monkeypatch on ``usb_driver.platform.system`` steers the selection
    branches and this policy together.

    Pure read-only policy (MOR-534, AudioTransport 1/12). Consumed via
    :attr:`UsbAudioDriver.duplex_mode`, which the backends expose as
    ``audio_duplex_mode`` for the AudioSession's setup-order sequencing.
    """
    if platform.system() != "Darwin":
        return "full"
    if rx_dev.index != tx_dev.index:
        return "full"
    # Single source of truth with the bridge path: reuse (not move) the
    # virtual-loopback predicate. Imported lazily and called via the module
    # attribute so existing monkeypatch targets on ``rigplane.audio.bridge``
    # keep steering both consumers.
    from rigplane.audio import bridge

    info = AudioDeviceInfo(
        id=AudioDeviceId(rx_dev.index),
        name=rx_dev.name,
        input_channels=rx_dev.input_channels,
        output_channels=rx_dev.output_channels,
    )
    if bridge._is_virtual_loopback_device(info):
        return "full"
    return "exclusive"


_UsbTree = RawWindows | RawMacos | RawLinux
_CachedUsbTree = tuple[tuple[str, str | None, int], AudioDeviceConfig, float, _UsbTree]


@runtime_checkable
class UsbAudioTreeDriver(Protocol):
    """Optional serial driver support for topology prefetch and invalidation."""

    def warm_usb_tree(self) -> None: ...

    def invalidate_usb_tree(self) -> None: ...

    async def wait_usb_tree_read_idle(self) -> None: ...


@dataclass(slots=True)
class _UsbTreeRead:
    key: tuple[str, str | None, int]
    config: AudioDeviceConfig
    future: Future[_UsbTree | None]
    fallback_started: Event
    warm: bool
    waiter: asyncio.Future[_UsbTree | None] | None = None

    async def wait(self, timeout: float) -> _UsbTree | None:
        # Reuse one wrapper across retries so a stuck worker cannot collect
        # an unbounded number of callbacks from timed-out callers.
        if self.future.done():
            return self.future.result()
        loop = asyncio.get_running_loop()
        waiter = self.waiter
        if waiter is None or waiter.get_loop() is not loop:
            waiter = asyncio.wrap_future(self.future)
            waiter.add_done_callback(
                lambda done: None if done.cancelled() else done.exception()
            )
            self.waiter = waiter
        done, _ = await asyncio.wait({waiter}, timeout=timeout)
        if waiter not in done:
            raise AudioCaptureOpenTimeoutError("USB topology reader timed out")
        return waiter.result()


def _empty_usb_tree(system: str) -> _UsbTree:
    if system == "Linux":
        return RawLinux(
            unavailable=({"part": "linux", "reason": "reader unavailable"},)
        )
    if system == "Darwin":
        return RawMacos(
            unavailable=({"part": "macos", "reason": "reader unavailable"},)
        )
    return RawWindows("cfgmgr32", ())


class UsbAudioDriver:
    """Stateful USB audio driver with deterministic device selection.

    Delegates stream I/O to an :class:`AudioBackend` while retaining
    the USB-specific device selection heuristics and topology resolution.
    """

    _BYTES_PER_SAMPLE = 2  # s16le
    # MOR-5849: the stream ``tx_write_health`` last reported and the
    # instance number it goes by; the number moves to the next one
    # whenever another stream object carries TX. ``_tx_health_retired``
    # keeps the last reading of each torn-down TX-carrying stream, oldest
    # first, up to ``TX_HEALTH_RETIRED`` of them. Class-level so a driver
    # built without ``__init__`` (test doubles) answers the property too.
    _tx_health_stream: TxStream | DuplexStream | None = None
    _tx_health_instance = 0
    _tx_health_retired: tuple[TxOutputHealth, ...] = ()

    def __init__(
        self,
        config: AudioDeviceConfig | None = None,
        *,
        rx_device: str | None = None,
        tx_device: str | None = None,
        serial_port: str | None = None,
        usb_identity: UsbAudioIdentity | None = None,
        sample_rate: int = 48_000,
        channels: int = 1,
        frame_ms: int = 20,
        backend: AudioBackend | None = None,
        rx_audio_channel: str = "mix",
        capture_open_timeout: float = _CAPTURE_OPEN_TIMEOUT_S,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        # ONE per-device config carrier (MOR-578). Callers either hand a
        # ready-made :class:`AudioDeviceConfig` or use the historical keyword
        # parameters, from which an identical carrier is built (back-compat:
        # when ``config`` is provided it is authoritative and the per-keyword
        # equivalents are ignored). ``serial_port`` (topology-resolution hint)
        # and ``backend`` (stream implementation) are not device config and
        # stay separate keywords.
        #
        # ``rx_audio_channel`` — stereo→mono downmix selection (MOR-508):
        # "mix" = (L+R)//2 (default, unchanged for every rig), "left"/"right"
        # = that channel at full level. Only consulted when a mono request
        # opens a stereo-native device (MOR-504 under-request downmix). The
        # FTX-1 sets "left" because its USB RX audio is on the LEFT channel
        # only.
        self._config = (
            config
            if config is not None
            else AudioDeviceConfig(
                rx_device=rx_device,
                tx_device=tx_device,
                sample_rate=sample_rate,
                channels=channels,
                frame_ms=frame_ms,
                rx_audio_channel=rx_audio_channel,
            )
        )
        self._serial_port = serial_port
        self._usb_identity = usb_identity
        # MOR-4030: the default backend learns a non-default capture mode; the
        # shared default builds it exactly as before.
        self._backend: AudioBackend = backend or (
            PortAudioBackend()
            if self._config.capture_mode == "shared"
            else PortAudioBackend(capture_mode=self._config.capture_mode)
        )
        # MOR-1438: bound on how long an RX/TX stream open may block before
        # it is treated as stuck (see ``_open_stream``). Overridable so
        # tests can shrink it well below ``_CAPTURE_OPEN_TIMEOUT_S`` without
        # a real multi-second wait.
        self._capture_open_timeout = capture_open_timeout
        self._monotonic = monotonic
        self._usb_tree_lock = Lock()
        self._usb_tree_read: _UsbTreeRead | None = None
        self._last_good_tree: _CachedUsbTree | None = None
        # MOR-2892: every bounded off-loop PortAudio operation submits to
        # the module-wide ``bounded_portaudio_pool`` (ONE executor, ONE
        # saturation counter — shared with ``AudioBridge``; see the pool
        # docstring and ``_CAPTURE_OPEN_MAX_WORKERS``). No per-instance
        # executor exists any more.

        self._selected_rx: UsbAudioDevice | None = None
        self._selection_generation = 0
        # Counts stop_* calls so a start retrying after a device re-scan can
        # see that teardown ran meanwhile (MOR-4338).
        self._stop_epoch = 0
        self._selected_tx: UsbAudioDevice | None = None

        self._rx_stream: RxStream | None = None
        self._tx_stream: TxStream | None = None
        self._stream_cleanup: set[str] = set()
        # Single full-duplex stream for the same-device RX+TX case (MOR-531):
        # opening separate InputStream + OutputStream on one C-Media CODEC fails
        # with macOS CoreAudio AUHAL -50. When set, it drives BOTH directions.
        self._duplex_stream: DuplexStream | None = None
        # MOR-546: the driver owns the RX callback across the exclusive
        # same-device handoff (plain RX <-> the one duplex stream). Every
        # stream is started on the stable ``_deliver_rx`` entry point;
        # ``_rx_callback`` is the CURRENT consumer callback (None = RX demand
        # unwired — frames drain and drop). The backends clear their OWN
        # copies before the session calls start_tx, so the callback must
        # live here for the handoff to keep frames flowing.
        self._rx_callback: Callable[[bytes], None] | None = None
        self._rx_generation = 0
        self._rx_capture: CaptureStream | None = None
        # MOR-2792: readable silent-now flag owned by ``_silence_watchdog``.
        self._rx_silent = False
        self._usb_audio_contract = UsbAudioContract()

        self._rx_lock = asyncio.Lock()
        self._tx_lock = asyncio.Lock()

    @property
    def rx_silent(self) -> bool:
        """True while RX capture has delivered only bit-exact zeros for the
        watchdog window (see ``_SILENCE_WARN_SECONDS``). Cleared by the next
        non-zero frame."""
        return self._rx_silent

    @property
    def rx_capture(self) -> CaptureStream | None:
        """The stream that delivers the RX callback's current frame."""
        return self._rx_capture

    @property
    def rx_running(self) -> bool:
        if self._duplex_stream is not None:
            return (
                "_duplex_stream" not in self._stream_cleanup
                and self._duplex_stream.running
            )
        return (
            "_rx_stream" not in self._stream_cleanup
            and self._rx_stream is not None
            and self._rx_stream.running
        )

    @property
    def tx_running(self) -> bool:
        if self._duplex_stream is not None:
            return (
                "_duplex_stream" not in self._stream_cleanup
                and self._duplex_stream.running
            )
        return (
            "_tx_stream" not in self._stream_cleanup
            and self._tx_stream is not None
            and self._tx_stream.running
        )

    def set_serial_port(self, serial_port: str | None) -> None:
        """Rebind topology-based audio resolution to a new serial port.

        Used after serial-node rediscovery (MOR-1453) so the next audio
        resolution re-resolves RX/TX device indices against the radio's
        new (renumbered) device node instead of the one captured at
        construction. ``start_rx``/``start_tx`` resolve devices afresh, but
        ``duplex_mode`` and ``selected_rx_device``/``selected_tx_device``
        read the ``_selected_rx``/``_selected_tx`` cache directly without
        forcing a fresh resolution, so it is cleared here to avoid
        reporting a stale device from the old port between rediscovery
        and the next start call.
        """
        with self._usb_tree_lock:
            self._serial_port = serial_port
            self._invalidate_usb_tree_locked()

    def invalidate_usb_tree(self) -> None:
        """Retire selections for the old serial link, even at the same path."""
        with self._usb_tree_lock:
            self._invalidate_usb_tree_locked()

    def _invalidate_usb_tree_locked(self) -> None:
        # The retired read keeps its worker slot until it settles.
        self._selection_generation += 1
        self._last_good_tree = None
        self._selected_rx = None
        self._selected_tx = None

    @property
    def selected_rx_device(self) -> UsbAudioDevice | None:
        return self._selected_rx

    @property
    def selected_tx_device(self) -> UsbAudioDevice | None:
        return self._selected_tx

    @property
    def duplex_mode(self) -> Literal["full", "exclusive"]:
        """USB duplex policy for the resolved RX/TX pair (pure cache read).

        MOR-2892: resolving devices is PortAudio enumeration and must
        stay off the event loop, so the property never resolves — it
        only reads the selection cache warmed by the bounded start paths
        (:meth:`start_rx`/:meth:`start_tx`/:meth:`start_duplex`). A cold
        cache (before the first start, or right after
        :meth:`set_serial_port`) returns ``"full"`` — the same safe
        default the backend's ``audio_duplex_mode`` already degrades to.
        The exclusive topology is still enforced on every start: the
        bounded resolution there re-checks the resolved pair, and the
        RX → duplex handoff (:meth:`_start_tx_exclusive`) keeps an
        rx-first sequence safe on an exclusive device.

        An open duplex stream IS the exclusive topology, whatever the cache
        says: a link reconnect retires the cached selection while the stream
        goes on (MOR-7119).
        """
        if self._duplex_stream is not None:
            return "exclusive"
        rx, tx = self._selected_rx, self._selected_tx
        if rx is None or tx is None:
            return "full"
        return resolve_usb_duplex_mode(rx, tx)

    @property
    def usb_audio_contract(self) -> UsbAudioContract | None:
        if self._usb_audio_contract.rx is None and self._usb_audio_contract.tx is None:
            return None
        return self._usb_audio_contract

    @property
    def tx_write_health(self) -> tuple[TxOutputHealth, ...]:
        """Readings of the streams that carry TX, oldest first (MOR-5849).

        The TX leg is its own stream, or the single duplex stream where
        the codec is opened duplex. The last reading is off the open
        stream, when one exists (``live``); before it stand the final
        readings of the last :data:`TX_HEALTH_RETIRED` streams the driver
        tore down, in the order they closed. ``instance`` of a reading
        names its stream: it moves to a new number whenever another stream
        object takes over, so a caller measuring one transmission keeps a
        baseline per instance and never subtracts across two. Empty while
        no TX-carrying stream exists and none was torn down yet.
        """
        stream = (
            self._duplex_stream if self._duplex_stream is not None else self._tx_stream
        )
        retired = self._tx_health_retired
        if stream is None:
            return retired
        if stream is not self._tx_health_stream:
            self._tx_health_stream = stream
            self._tx_health_instance += 1
        live = TxOutputHealth(self._tx_health_instance, stream.write_health, True)
        return (*retired, live)

    def _retire_tx_health(self, stream: TxStream | DuplexStream) -> None:
        """Keep the last reading of a TX-carrying stream at its teardown
        (MOR-5849).

        Read before the stop, so the counters are the stream's own from
        the time it ran. A reader that comes after the teardown — the
        transmission's end, or a frame pushed onto the stream that
        replaced this one — finds the reading here. Telemetry: a read
        that fails is logged and the stream is stopped all the same.
        """
        try:
            health = stream.write_health
        except Exception:
            logger.debug(
                "usb-audio: TX stream health unreadable at close", exc_info=True
            )
            return
        if stream is self._tx_health_stream:
            instance = self._tx_health_instance
        else:
            # Never reported while open: it takes its number here.
            self._tx_health_instance += 1
            instance = self._tx_health_instance
        reading = TxOutputHealth(instance, health, False)
        self._tx_health_retired = (self._tx_health_retired + (reading,))[
            -TX_HEALTH_RETIRED:
        ]

    def _ensure_selected_devices(self) -> UsbAudioSelection:
        selection = _select_usb_audio_devices(
            _devices_from_backend(self._backend),
            rx_device=self._config.rx_device,
            tx_device=self._config.tx_device,
        )
        self._selected_rx, self._selected_tx = selection.found
        return selection

    def _uses_usb_topology(self, system: str) -> bool:
        rx, tx = self._config.rx_device, self._config.tx_device
        return system in {"Windows", "Darwin", "Linux"} and (
            (bool(self._serial_port) and rx is None and tx is None)
            or any("|" in selector for selector in (rx, tx) if selector is not None)
        )

    def _usb_tree_context_matches(
        self, key: tuple[str, str | None, int], config: AudioDeviceConfig
    ) -> bool:
        return (
            key == (platform.system(), self._serial_port, self._selection_generation)
            and config is self._config
        )

    def _start_usb_tree_read(
        self,
        key: tuple[str, str | None, int],
        config: AudioDeviceConfig,
        *,
        warm: bool = False,
    ) -> _UsbTreeRead:
        """Submit a read while holding the driver tree lock."""
        from ._usb_raw_linux import read_raw_linux
        from ._usb_raw_macos import read_raw_macos
        from ._usb_raw_windows import _fallback_started, read_raw_windows

        system, serial_port, _ = key
        fallback_started = Event()

        def query() -> _UsbTree | None:
            token = _fallback_started.set(fallback_started.set)
            try:
                if system == "Linux":
                    records: _UsbTree = read_raw_linux(
                        timeout_s=_USB_TOPOLOGY_READER_TIMEOUT_S
                    )
                    if not isinstance(records, RawLinux):
                        return None
                elif system == "Darwin":
                    records = read_raw_macos(
                        _USB_TOPOLOGY_READER_TIMEOUT_S, on_tracked_worker=True
                    )
                    if not isinstance(records, RawMacos):
                        return None
                else:
                    records = read_raw_windows(_USB_TOPOLOGY_READER_TIMEOUT_S)
                    if not isinstance(records, RawWindows):
                        return None
            except subprocess.TimeoutExpired as exc:
                raise AudioCaptureOpenTimeoutError(
                    "USB topology fallback timed out"
                ) from exc
            except Exception:  # noqa: BLE001 — optional metadata only
                logger.warning(
                    "usb-audio: optional USB topology unavailable", exc_info=True
                )
                return None
            finally:
                _fallback_started.reset(token)
            good = (
                bool(records.devnodes)
                if isinstance(records, RawWindows)
                else bool(records.usb_devices) and not records.unavailable
            )
            if good and serial_port:
                with self._usb_tree_lock:
                    if self._usb_tree_context_matches(key, config):
                        self._last_good_tree = key, config, self._monotonic(), records
            return records

        # Leave room for foreground work when warming.
        future = bounded_portaudio_pool.submit_tracked_sync(
            query, reserve_workers=2 if warm else 0
        )
        self._usb_tree_read = _UsbTreeRead(key, config, future, fallback_started, warm)
        return self._usb_tree_read

    def warm_usb_tree(self) -> None:
        """Prefetch topology when an audio route is preparing to start."""
        with self._usb_tree_lock:
            system = platform.system()
            if not self._serial_port or not self._uses_usb_topology(system):
                return
            if (
                self._usb_tree_read is not None
                and not self._usb_tree_read.future.done()
            ):
                return
            key = (system, self._serial_port, self._selection_generation)
            if (
                self._usable_usb_tree(self._last_good_tree, key, self._config)
                is not None
            ):
                return
            try:
                self._start_usb_tree_read(key, self._config, warm=True)
            except AudioWorkerPoolSaturatedError:
                pass

    async def wait_usb_tree_read_idle(self) -> None:
        """Wait until no USB topology read is running (MOR-6056).

        Joins the one shared read the driver already runs: it never starts
        a read and never raises a read's error to the waiter. The join is
        bounded by the reader's own limit
        (``_USB_TOPOLOGY_READER_TIMEOUT_S``, the timeout every read is
        started with): a read that outlives it — a worker that never comes
        back — is left behind instead of re-joined, so the wait cannot
        park the repair loop forever; the caller's next attempt then meets
        the still-unready list on its own budget. A read that starts
        after this returns is not waited on; the caller re-checks before
        it acts. The join never cancels the shared read: the waiting task
        timing out or being cancelled leaves the read running for the
        other waiters.
        """
        while True:
            with self._usb_tree_lock:
                read = self._usb_tree_read
                if read is None or read.future.done():
                    return
            try:
                # Join through the read's own reused waiter (asyncio.wait,
                # no cancel propagation): wait_for(wrap_future(...)) would
                # cancel the shared pool future on timeout or when this
                # waiting task is cancelled, killing the read for everyone.
                await read.wait(_USB_TOPOLOGY_READER_TIMEOUT_S)
            except Exception:
                # The joined read failed (its error stays with the read)
                # or outlived the reader's own limit: either way the wait
                # is over — the caller re-checks and acts. A cancel of this
                # waiting task itself (CancelledError, not caught) still
                # propagates.
                return

    def _usable_usb_tree(
        self,
        cached: _CachedUsbTree | None,
        key: tuple[str, str | None, int],
        config: AudioDeviceConfig,
    ) -> tuple[_UsbTree, int] | None:
        if cached is not None and cached[0] == key and cached[1] is config:
            age = self._monotonic() - cached[2]
            if 0 <= age <= _USB_TREE_MAX_AGE_S:
                return cached[3], int(age * 1000)
        return None

    async def _read_usb_tree_bounded(
        self,
        key: tuple[str, str | None, int],
        config: AudioDeviceConfig,
        timeout: float,
        *,
        for_candidates: bool = False,
    ) -> tuple[_UsbTree, PairingCheckFailure, UsbTreeOverrun | None]:
        empty = _empty_usb_tree(key[0])
        if timeout <= 0:
            return empty, "device_tree_read_skipped", None

        started = self._monotonic()
        with self._usb_tree_lock:
            # A result that arrives after this caller's deadline is for a
            # later attempt. This caller can fall back to an earlier tree.
            cached = None if for_candidates else self._last_good_tree
        read = None
        try:
            while True:
                remaining = timeout - (self._monotonic() - started)
                if remaining <= 0:
                    raise AudioCaptureOpenTimeoutError("USB topology reader timed out")
                with self._usb_tree_lock:
                    if not self._usb_tree_context_matches(key, config):
                        raise AudioDriverLifecycleError(
                            "USB audio selection context changed."
                        )
                    read = self._usb_tree_read
                    matches = (
                        read is not None and read.key == key and read.config is config
                    )
                    if read is not None and read.future.done():
                        if (
                            matches
                            and not read.future.cancelled()
                            and read.future.exception() is None
                        ):
                            current = self._usable_usb_tree(
                                self._last_good_tree, key, config
                            )
                            result = read.future.result()
                            if current is not None and current[0] is result:
                                # A warm or late read has yet to be used.
                                self._usb_tree_read = None
                                records, age_ms = current
                                logger.info(
                                    "usb-audio: using USB topology source=last_good age_ms=%s",
                                    age_ms,
                                )
                                return records, "device_tree_empty", None
                            stored = self._last_good_tree
                            if stored is not None and result is stored[3]:
                                # The unread result is beyond the cache age.
                                matches = False
                        if not matches or read.warm:
                            # A completed prefetch is only reusable through
                            # the cache above. Existing waiters still own read.
                            read = None
                    if read is None:
                        read = self._start_usb_tree_read(key, config)
                        matches = True
                if not matches:
                    # A rebind cannot use the old result or start another
                    # worker while the old one still owns its slot.
                    try:
                        await read.wait(remaining)
                    except AudioCaptureOpenTimeoutError:
                        if not read.future.done():
                            raise
                    continue
                records = await read.wait(remaining)
                if self._monotonic() - started >= timeout:
                    raise AudioCaptureOpenTimeoutError("USB topology reader timed out")
                with self._usb_tree_lock:
                    if self._usb_tree_read is read:
                        self._usb_tree_read = None
                    if not self._usb_tree_context_matches(key, config):
                        raise AudioDriverLifecycleError(
                            "USB audio selection context changed."
                        )
                if not for_candidates and isinstance(records, (RawLinux, RawMacos)):
                    failure = reader_overrun(records.unavailable)
                    if failure == "pool_saturated":
                        raise AudioWorkerPoolSaturatedError(
                            "USB topology pool saturated"
                        )
                    if failure == "timeout":
                        raise AudioCaptureOpenTimeoutError(
                            "USB topology reader timed out"
                        )
                if records is None:
                    return empty, "device_tree_read_failed", None
                return records, "device_tree_empty", None
        except AudioCaptureOpenTimeoutError as exc:
            cause: TreeOverrunCause = "native_pending"
            if isinstance(exc, AudioWorkerPoolSaturatedError):
                cause = "pool_saturated"
            elif read is not None and read.fallback_started.is_set():
                cause = "powershell_fallback"
            records, age_ms = empty, None
            source: Literal["last_good"] | None = None
            with self._usb_tree_lock:
                if not self._usb_tree_context_matches(key, config):
                    raise AudioDriverLifecycleError(
                        "USB audio selection context changed."
                    ) from exc
                if (
                    read is not None
                    and self._usb_tree_read is read
                    and read.future.done()
                    and read.future.exception() is not None
                ):
                    self._usb_tree_read = None
                fallback = self._usable_usb_tree(cached, key, config)
                if fallback is not None:
                    records, age_ms = fallback
                    source = "last_good"
            overrun = UsbTreeOverrun(
                cause, int((self._monotonic() - started) * 1000), source, age_ms
            )
            logger.warning(
                "usb-audio: optional USB topology did not settle after %.3fs; "
                "cause=%s source=%s age_ms=%s",
                overrun.duration_ms / 1000,
                overrun.cause,
                source or "none",
                age_ms,
            )
            return records, "device_tree_read_budget_exceeded", overrun

    async def _select_devices_bounded(self, *, direction: str) -> UsbAudioSelection:
        """Resolve both directions off the event loop; a start raises only its own side (MOR-6241)."""

        from ._usb_pairing import WindowsAudioTopologyError

        serial_port = self._serial_port
        system = platform.system()
        if not self._uses_usb_topology(system):
            return await self._run_portaudio_bounded(
                self._ensure_selected_devices,
                what="device enumeration",
                direction=direction,
            )

        config = self._config
        generation = self._selection_generation
        deadline = self._monotonic() + self._capture_open_timeout
        self._selected_rx = None
        self._selected_tx = None

        def remaining() -> float:
            timeout = deadline - self._monotonic()
            if timeout <= 0:
                raise AudioCaptureOpenTimeoutError(
                    f"{direction.upper()} device enumeration exceeded "
                    "selection deadline."
                )
            return timeout

        devices = await bounded_portaudio_pool.run_bounded(
            lambda: _devices_from_backend(self._backend),
            what="device enumeration",
            direction=direction,
            timeout=remaining(),
        )
        reserve = min(_USB_SELECTION_RESERVE_S, self._capture_open_timeout / 4)
        topology_timeout = min(_USB_TOPOLOGY_TIMEOUT_S, remaining() - reserve)
        records, read_check, overrun = await self._read_usb_tree_bounded(
            (system, serial_port, generation), config, topology_timeout
        )

        def describe(exc: Exception) -> None:
            """Attach what is known about the tree read to a selection refusal."""
            if isinstance(exc, AudioTopologyUnavailableError):
                exc.pairing_check = read_check
            elif (
                isinstance(exc, WindowsAudioTopologyError)
                and overrun is not None
                and overrun.tree_source is None
                and exc.refusal.pairing_check == "device_tree_unavailable"
            ):
                exc.refusal = replace(exc.refusal, pairing_check=read_check)
            setattr(exc, "tree_overrun", overrun)

        try:
            selected = await bounded_portaudio_pool.run_bounded(
                lambda: self._select_topology_devices(
                    devices, records, serial_port or ""
                ),
                what="device enumeration",
                direction=direction,
                timeout=remaining(),
            )
        except (AudioDeviceSelectionError, WindowsAudioTopologyError) as exc:
            describe(exc)
            raise
        except AudioWorkerPoolSaturatedError as exc:
            if overrun is None:
                raise
            failure = AudioTopologyUnavailableError(
                "USB topology pairing could not run because the audio worker "
                "pool is saturated."
            )
            failure.pairing_check = read_check
            failure.tree_overrun = UsbTreeOverrun(overrun.cause, overrun.duration_ms)
            raise failure from exc
        remaining()
        if (
            generation != self._selection_generation
            or serial_port != self._serial_port
            or config is not self._config
        ):
            raise AudioDriverLifecycleError("USB audio selection context changed.")
        # A refusal kept as one direction's side (MOR-6241) is raised later by
        # that direction's start, outside this method: it carries the same
        # facts a refusal raised here does.
        for side in (selected.rx, selected.tx):
            if isinstance(side, Exception):
                describe(side)
        self._selected_rx, self._selected_tx = selected.found
        # The direction this start needs raises its own refusal here; the
        # other direction's stays a side and never stops it.
        if direction == "duplex":
            # Both sides are needed: the strict pair raises the first missing one.
            return UsbAudioSelection(*selected)
        selected.device("tx" if direction == "tx" else "rx")
        return selected

    def _select_topology_devices(
        self,
        devices: list[UsbAudioDevice],
        records: RawWindows | RawMacos | RawLinux,
        serial_port: str,
    ) -> UsbAudioSelection:
        from ._usb_pairing import PairRefused, pair, pairing_refusal_error

        sd_module = _extract_sounddevice_module(self._backend)
        if (
            isinstance(records, (RawMacos, RawLinux))
            or records.devnodes
            or self._config.rx_device is not None
            or self._config.tx_device is not None
        ):
            snapshot = _snapshot_from_records(
                records, _read_portaudio_enumeration(sd_module)
            )
            # MOR-4030: exclusive-preferred pairs and resolves saved selectors on
            # WASAPI for both directions; shared keeps the first host API.
            prefer = (
                {"prefer_hostapi": WASAPI_HOST_API}
                if self._config.capture_mode == "exclusive-preferred"
                and snapshot.os == "windows"
                else {}
            )
            refusal: WindowsAudioTopologyError | None = None
            if self._config.rx_device is not None or self._config.tx_device is not None:
                selection = _select_usb_audio_devices(
                    devices,
                    rx_device=self._config.rx_device,
                    tx_device=self._config.tx_device,
                    snapshot=snapshot,
                    **prefer,
                )
                mapping = None
                if isinstance(records, RawLinux) and "override_not_found" in {
                    getattr(s, "detail_reason", None)
                    for s in (selection.rx, selection.tx)
                }:
                    mapping = pair(snapshot, serial_port, self._usb_identity, **prefer)
            else:
                mapping = pair(snapshot, serial_port, self._usb_identity, **prefer)
                if isinstance(mapping, PairRefused):
                    refusal = pairing_refusal_error(mapping)
                    selection = UsbAudioSelection(refusal, refusal)
                else:
                    selection = UsbAudioSelection(
                        _mapped_device(devices, mapping.rx_index, "rx"),
                        _mapped_device(devices, mapping.tx_index, "tx"),
                    )
            card = getattr(mapping, "codec_node", None) or getattr(
                mapping, "unlisted_card", None
            )
            saved = (self._config.rx_device, self._config.tx_device)
            selection = _held_card_selection(selection, records, card, saved)
            if refusal is not None and selection.rx is selection.tx is refusal:
                raise refusal
            return selection
        candidates = [d for d in devices if _name_score(d.name) < 99]
        for direction in ("rx", "tx"):
            identities = {
                ("uid", d.platform_uid) if d.platform_uid else ("index", d.index)
                for d in candidates
                if (d.supports_rx if direction == "rx" else d.supports_tx)
            }
            if len(identities) != 1:
                from ._usb_pairing import _candidates

                snapshot = _snapshot_from_records(
                    records, _read_portaudio_enumeration(sd_module)
                )
                raise AudioTopologyUnavailableError(
                    "Windows USB audio selection is ambiguous or unavailable; "
                    "select explicit RX/TX devices for the serial radio.",
                    candidates=_candidates(snapshot, None, {}, include_unmatched=True),
                )
        return _select_usb_audio_devices(candidates, rx_device=None, tx_device=None)

    def list_devices(self) -> list[UsbAudioDevice]:
        """List normalized devices from the active audio backend."""
        return _devices_from_backend(self._backend)

    async def audio_candidates(self) -> AudioCandidateList:
        """On-demand candidate devices for this radio (MOR-3883).

        The same ``_candidates()`` list an RX-start refusal offers
        (MOR-4119), without starting RX: the serial radio's hub ranks its
        codec endpoints first (``near_radio``). A missing or late Windows
        topology returns the English name fallback's list with source
        ``"name_heuristic"`` — the same offer that path's refusal makes.
        Both the topology read and the enumeration run on the bounded
        PortAudio pool under the selection deadline.
        """
        system = platform.system()
        if system not in {"Windows", "Darwin", "Linux"}:
            return AudioCandidateList("name_heuristic", ())
        serial_port = self._serial_port
        generation = self._selection_generation
        config = self._config
        deadline = self._monotonic() + self._capture_open_timeout
        reserve = min(_USB_SELECTION_RESERVE_S, self._capture_open_timeout / 4)
        topology_timeout = min(
            _USB_TOPOLOGY_TIMEOUT_S, deadline - self._monotonic() - reserve
        )
        records, _, _ = await self._read_usb_tree_bounded(
            (system, serial_port, generation),
            config,
            topology_timeout,
            for_candidates=True,
        )

        def remaining() -> float:
            timeout = deadline - self._monotonic()
            if timeout <= 0:
                raise AudioCaptureOpenTimeoutError(
                    "candidate enumeration exceeded selection deadline."
                )
            return timeout

        return await bounded_portaudio_pool.run_bounded(
            lambda: self._candidates_from_records(records, serial_port or ""),
            what="device enumeration",
            direction="rx",
            timeout=remaining(),
        )

    def _candidates_from_records(
        self,
        records: RawWindows | RawMacos | RawLinux,
        serial_port: str,
    ) -> AudioCandidateList:
        """Candidate devices for *serial_port*'s radio from raw OS *records*."""
        from ._usb_pairing import _candidates

        sd_module = _extract_sounddevice_module(self._backend)
        enumeration = _read_portaudio_enumeration(sd_module)
        snapshot = _snapshot_from_records(records, enumeration)
        if isinstance(records, (RawMacos, RawLinux)) or records.devnodes:
            # MOR-4030: the exclusive capture mode ranks the same list on
            # WASAPI first, exactly like pairing.
            prefer = (
                {"prefer_hostapi": WASAPI_HOST_API}
                if self._config.capture_mode == "exclusive-preferred"
                and snapshot.os == "windows"
                else {}
            )
            return AudioCandidateList(
                "usb_topology",
                candidates_for_serial_port(
                    snapshot, serial_port, identity=self._usb_identity, **prefer
                ),
            )
        # Windows topology empty or late: the English-substring fallback's
        # offer (every candidate far), with the source recorded.
        return AudioCandidateList(
            "name_heuristic",
            _candidates(snapshot, None, {}, include_unmatched=True),
        )

    def _sample_rate_candidates(self, requested: int) -> tuple[int, ...]:
        return tuple(dict.fromkeys((requested, *_DEFAULT_SAMPLE_RATE_CANDIDATES)))

    def _clamp_channels(
        self,
        *,
        direction: str,
        device: UsbAudioDevice,
        requested_channels: int,
    ) -> tuple[int, int, str, str | None]:
        """Reconcile requested channels with the device's real capability.

        Returns ``(deliver_channels, open_channels, channel_source,
        fallback_reason)``:

        - ``deliver_channels`` — the count delivered downstream (the broadcaster
          / FFT scope contract is 48 kHz mono).
        - ``open_channels`` — the count the OS stream is opened at.

        Two reconciliation directions, both healing a codec/device mismatch that
        PortAudio otherwise rejects with PaErrorCode -9998 ("Invalid number of
        channels") on Windows, or AUHAL -10863 on macOS CoreAudio:

        - **Over-request (MOR-238)** — a profile / codec asks for MORE channels
          than the device exposes (stereo request on a mono capture endpoint).
          Both open and deliver clamp DOWN to ``device_max``; downstream is mono,
          so a 1-channel capture feeds the broadcaster cleanly.
        - **Under-request (MOR-504, generalized by MOR-4029)** — a 1- or 2-channel
          deliver request on an N-channel device (a mono request on a
          stereo-native device, or any deliver count on PipeWire ``pulse`` = 32 ch,
          BlackHole = 16 ch, a 4/6/8-channel interface). macOS AUHAL refuses to
          open a 2-channel device at 1 channel (err -10863), so the stream opens
          at the device-native count and the RX stream software-downmixes back to
          the delivered layout before delivery (the first two device channels are
          L/R). RX path only (TX never up-opens — there is no mix-up direction
          for playback).
        """

        device_max = (
            device.input_channels if direction == "rx" else device.output_channels
        )
        # A device advertising zero channels for this direction is a selection
        # bug, not a reconcile target — leave the request untouched and let the
        # open surface the real error.
        if device_max < 1:
            return requested_channels, requested_channels, "requested", None
        if requested_channels > device_max:
            reason = f"channels-{requested_channels}-clamped-to-device-{device_max}"
            return device_max, device_max, "device-clamp", reason
        if direction == "rx" and requested_channels < device_max:
            # Open native, deliver the (mono) request via software downmix.
            reason = (
                f"channels-{requested_channels}-opened-as-device-{device_max}-downmix"
            )
            return requested_channels, device_max, "device-native", reason
        return requested_channels, requested_channels, "requested", None

    async def _resolve_stream_contract(
        self,
        *,
        direction: str,
        device: UsbAudioDevice,
        requested_sample_rate: int,
        channels: int,
        frame_ms: int,
        allow_sample_rate_fallback: bool,
    ) -> UsbAudioStreamContract:
        """Resolve the stream contract, probing formats off the loop.

        ``check_sample_rate`` is the ``Pa_IsFormatSupported`` format probe —
        the exact call a pending macOS microphone-permission prompt froze
        the whole stand server with (MOR-2892) — so every probe goes
        through ``_run_portaudio_bounded``.
        """
        device_id = AudioDeviceId(device.index)
        (
            deliver_channels,
            open_channels,
            channel_source,
            channel_reason,
        ) = self._clamp_channels(
            direction=direction,
            device=device,
            requested_channels=channels,
        )
        # Only carry ``open_channels`` when it differs from the delivered count
        # (under-request downmix); otherwise the OS stream opens at ``channels``.
        open_field = open_channels if open_channels != deliver_channels else None
        if await self._run_portaudio_bounded(
            lambda: self._backend.check_sample_rate(
                device_id,
                requested_sample_rate,
                direction=direction,
            ),
            what="format probe",
            direction=direction,
        ):
            source = "default" if allow_sample_rate_fallback else "explicit"
            return UsbAudioStreamContract(
                direction=direction,
                device=device,
                sample_rate_hz=requested_sample_rate,
                channels=deliver_channels,
                frame_ms=frame_ms,
                sample_rate_source=source,
                channel_source=channel_source,
                fallback_reason=channel_reason,
                open_channels=open_field,
            )

        if not allow_sample_rate_fallback:
            raise AudioFormatUnsupportedError(
                f"Explicit {direction.upper()} sample rate "
                f"{requested_sample_rate} Hz is not supported by [{device.index}] "
                f"{device.name}."
            )

        for candidate in self._sample_rate_candidates(requested_sample_rate):
            if candidate == requested_sample_rate:
                continue
            if await self._run_portaudio_bounded(
                lambda candidate=candidate: self._backend.check_sample_rate(
                    device_id,
                    candidate,
                    direction=direction,
                ),
                what="format probe",
                direction=direction,
            ):
                sample_reason = f"sample-rate-{requested_sample_rate}-unsupported"
                fallback_reason = (
                    f"{sample_reason}; {channel_reason}"
                    if channel_reason
                    else sample_reason
                )
                return UsbAudioStreamContract(
                    direction=direction,
                    device=device,
                    sample_rate_hz=candidate,
                    channels=deliver_channels,
                    frame_ms=frame_ms,
                    sample_rate_source="fallback",
                    channel_source=channel_source,
                    fallback_reason=fallback_reason,
                    open_channels=open_field,
                )

        raise AudioFormatUnsupportedError(
            f"No supported {direction.upper()} sample rate found for [{device.index}] "
            f"{device.name}; tried {list(self._sample_rate_candidates(requested_sample_rate))}."
        )

    def _rx_exclusive(self) -> bool:
        """Whether the RX capture opened in WASAPI exclusive mode (MOR-4030)."""
        stream = self._duplex_stream or self._rx_stream
        return bool(getattr(stream, "exclusive", False))

    def _silence_watchdog(
        self, callback: Callable[[bytes], None], frame_ms: int
    ) -> Callable[[bytes], None]:
        """Wrap *callback* to warn once on sustained bit-exact RX silence.

        macOS silently hands microphone-unpermissioned capture contexts
        (e.g. ssh-spawned processes) all-zero CoreAudio frames: the stream
        opens fine and frames keep flowing, but every sample is exactly 0 —
        indistinguishable from a live capture of true silence without this
        check. Tracks consecutive all-zero frames with a plain counter (no
        new timer); warns once after ``_SILENCE_WARN_SECONDS``, then logs
        one INFO on recovery and re-arms for the next silent stretch.
        """
        threshold = max(1, -(-(_SILENCE_WARN_SECONDS * 1000) // max(1, frame_ms)))
        state = {"silent_frames": 0, "warned": False}
        self._rx_silent = False

        def _watchdog(frame: bytes) -> None:
            if _is_silent_frame(frame):
                state["silent_frames"] += 1
                if state["silent_frames"] == threshold and not state["warned"]:
                    state["warned"] = True
                    self._rx_silent = True
                    if platform.system() == "Windows" and not self._rx_exclusive():
                        # MOR-4030: a shared-mode capture runs through the
                        # Windows audio engine, whose input effects gate it.
                        logger.warning("usb-audio: %s", _WINDOWS_ENHANCEMENTS_NOTICE)
                    else:
                        logger.warning(
                            "usb-audio: RX capture has delivered only digital "
                            "silence for ~%ds — the input may lack OS capture "
                            "permission (macOS: grant Microphone to the "
                            "launching app/context) or the radio's USB audio "
                            "output may be off",
                            _SILENCE_WARN_SECONDS,
                        )
            else:
                if state["warned"]:
                    logger.info("RX audio signal detected")
                state["silent_frames"] = 0
                state["warned"] = False
                self._rx_silent = False
            callback(frame)

        return _watchdog

    @property
    def _inflight_opens(self) -> int:
        """Read-only alias for the shared pool's pressure (MOR-2892)."""
        return bounded_portaudio_pool.inflight

    async def _open_stream(
        self,
        stream: RxStream | TxStream | DuplexStream,
        start_coro: "Coroutine[Any, Any, None]",
        *,
        direction: str,
        resources: frozenset[tuple[int, str]],
    ) -> None:
        """Open *stream* off the event loop, bounded by ``_capture_open_timeout``.

        Moves the stream's ``start()`` — a genuinely blocking OS-level
        device open on the real PortAudio backend — to a worker thread
        so a stuck open (bench-observed: a macOS TCC microphone-consent
        prompt that never renders, MOR-1420) cannot freeze the caller's
        event loop (MOR-1438). On timeout: logs one actionable warning
        and raises :class:`AudioCaptureOpenTimeoutError`; the background
        open keeps running and its late-arriving handle is closed (see
        ``bounded_portaudio_pool.open_stream_bounded`` / ``abandon_open``
        / ``close_late_stream`` for the mechanics, including the MOR-1573
        pool-saturation fail-fast and the MOR-1438 F1 cancellation
        handling).
        """
        retry_epoch = _retry_epoch.get()
        if retry_epoch is not None and self._stop_epoch != retry_epoch:
            start_coro.close()
            raise AudioDriverLifecycleError(
                "Audio start was cancelled by a stop during the device re-scan."
            )
        await bounded_portaudio_pool.open_stream_bounded(
            stream,
            start_coro,
            direction=direction,
            timeout=self._capture_open_timeout,
            resources=resources,
        )

    async def _run_portaudio_bounded(
        self,
        fn: Callable[[], Any],
        *,
        what: str,
        direction: str,
    ) -> Any:
        """Run a PortAudio-touching call off the loop, bounded (MOR-2892).

        Stand incident (2026-09-28): a pending macOS microphone-permission
        prompt (TCC) blocked ``Pa_IsFormatSupported`` — the RX relay's
        format probe — ON the event-loop thread, freezing the whole server
        until SIGKILL. Every PortAudio call reachable from the web server
        now goes through here (or through ``_open_stream`` for stream
        opens): executed on the shared bounded worker pool and awaited no
        longer than ``capture_open_timeout``. See
        ``bounded_portaudio_pool.run_bounded`` for the full contract
        (saturation fail-fast, operator-readable timeout warning, honest
        failure while the server keeps answering HTTP and WebSockets).
        """
        return await bounded_portaudio_pool.run_bounded(
            fn,
            what=what,
            direction=direction,
            timeout=self._capture_open_timeout,
        )

    async def _stop_stream_bounded(
        self,
        stream: RxStream | TxStream | DuplexStream,
        *,
        direction: str,
    ) -> None:
        """Stop/close *stream* off the loop, bounded (MOR-2892).

        A real ``stream.stop()`` is a synchronous Pa_StopStream +
        Pa_CloseStream pair — the same blocking call class this ticket
        keeps off the loop. ``close_late_stream`` already drives the
        ABANDONED-handle close off-loop (MOR-1438 F2); this covers every
        ordinary stop path (``stop_rx``/``stop_tx``/``stop_duplex`` and
        the exclusive-handoff yield).
        """
        await bounded_portaudio_pool.stop_stream_bounded(
            stream,
            direction=direction,
            timeout=self._capture_open_timeout,
        )

    async def _close_owned_stream(
        self,
        slot: Literal["_rx_stream", "_tx_stream", "_duplex_stream"],
        *,
        direction: str,
    ) -> None:
        """Caller holds the direction lock; ownership ends only after close.

        ``running`` can already be false after a refused native close. That
        does not mean the native handle or its MTA lease was released.
        """
        stream = getattr(self, slot)
        if stream is not None:
            if slot in {"_rx_stream", "_duplex_stream"}:
                self._rx_generation += 1
            if slot != "_rx_stream":
                self._retire_tx_health(stream)
            # Keep ownership without advertising a close-pending handle as
            # available, even while its native stop is still blocked.
            self._stream_cleanup.add(slot)
            await self._stop_stream_bounded(stream, direction=direction)
            if getattr(self, slot) is stream:
                setattr(self, slot, None)
                self._stream_cleanup.discard(slot)

    def _store_stream_contract(self, contract: UsbAudioStreamContract) -> None:
        if contract.direction == "rx":
            self._usb_audio_contract = UsbAudioContract(
                rx=contract,
                tx=self._usb_audio_contract.tx,
            )
        else:
            self._usb_audio_contract = UsbAudioContract(
                rx=self._usb_audio_contract.rx,
                tx=contract,
            )

    def _deliver_rx(self, frame: bytes) -> None:
        """Stable stream-facing RX entry point (MOR-546).

        Registered (watchdog-wrapped) with whichever stream currently
        carries RX — the plain input stream or the exclusive same-device
        duplex stream — so the RX ↔ duplex handoff never re-wires the
        stream side. Reads the CURRENT user callback each frame: while
        none is wired (TX armed before its RX leg joined, or after
        ``stop_rx`` during duplex) frames are drained and dropped.
        """
        callback = self._rx_callback
        if callback is not None:
            callback(frame)

    def _stream_rx_callback(self, frame_ms: int) -> Callable[[bytes], None]:
        self._rx_generation += 1
        generation = self._rx_generation
        self._rx_capture = CaptureStream(generation, frame_ms)
        loop = asyncio.get_running_loop()
        watchdog = self._silence_watchdog(self._deliver_rx, frame_ms)

        def deliver(frame: bytes) -> None:
            if generation == self._rx_generation:
                watchdog(frame)

        # MOR-4227: a plain per-frame call_soon_threadsafe wakes the loop
        # once per frame; the coalesced handoff keeps the idle-case latency
        # but collapses bursts into one drain.
        handoff = CoalescedLoopHandoff(loop, deliver)

        def receive(frame: bytes) -> None:
            try:
                on_owner_loop = asyncio.get_running_loop() is loop
            except RuntimeError:
                on_owner_loop = False
            if on_owner_loop:
                deliver(frame)
                return
            try:
                handoff.submit(frame)
            except RuntimeError:
                if not loop.is_closed():
                    raise

        return receive

    async def _retry_with_fresh_devices(
        self, start: Callable[[], Coroutine[Any, Any, None]], *, direction: str
    ) -> None:
        """Run a start; on a device failure re-scan the OS devices and retry once.

        PortAudio lists devices only when it starts. A USB radio that was
        powered off and on (or replugged) while the server kept running is
        absent from, or at a stale position in, that list, so the start that
        follows its return fails until PortAudio is restarted (MOR-4338). The
        re-scan only runs when no stream is open anywhere in the process; a
        failure that is not about devices (already started, busy device,
        timeout) is raised unchanged. A stop that arrives while the re-scan
        runs ends the start: teardown must not be followed by a reopen.
        """
        epoch = self._stop_epoch
        try:
            await start()
            return
        except (
            asyncio.CancelledError,
            AudioAlreadyStartedError,
            AudioCaptureOpenTimeoutError,
            AudioDeviceBusyError,
            AudioLibraryMissingError,
        ):
            raise
        except Exception as first:
            backend = self._backend
            if not isinstance(backend, DeviceRefreshingBackend):
                raise
            try:
                refreshed = await bounded_portaudio_pool.run_bounded(
                    backend.refresh_devices,
                    what="device refresh",
                    direction=direction,
                    timeout=self._capture_open_timeout,
                )
            except Exception:
                logger.warning("usb-audio: device refresh failed", exc_info=True)
                raise first from None
            if not refreshed or self._stop_epoch != epoch:
                if not refreshed and self._stop_epoch == epoch:
                    logger.info(
                        "usb-audio: %s start failed (%s); the device re-scan "
                        "was declined — a stream is open in the process",
                        direction.upper(),
                        first,
                    )
                raise first
            logger.info(
                "usb-audio: %s start failed (%s); retrying after a device re-scan",
                direction.upper(),
                first,
            )
        token = _retry_epoch.set(epoch)
        try:
            await start()
        finally:
            _retry_epoch.reset(token)

    async def start_rx(
        self,
        callback: Callable[[bytes], None] | None = None,
        *,
        sample_rate: int | None = None,
        channels: int | None = None,
        frame_ms: int | None = None,
        allow_sample_rate_fallback: bool = True,
    ) -> None:
        """Start capture and deliver PCM frames to *callback* (see ``_start_rx_once``)."""
        await self._retry_with_fresh_devices(
            lambda: self._start_rx_once(
                callback,
                sample_rate=sample_rate,
                channels=channels,
                frame_ms=frame_ms,
                allow_sample_rate_fallback=allow_sample_rate_fallback,
            ),
            direction="rx",
        )

    async def start_tx(
        self,
        *,
        sample_rate: int | None = None,
        channels: int | None = None,
        frame_ms: int | None = None,
        allow_sample_rate_fallback: bool = True,
    ) -> None:
        """Start playback for outgoing PCM frames (see ``_start_tx_once``)."""
        await self._retry_with_fresh_devices(
            lambda: self._start_tx_once(
                sample_rate=sample_rate,
                channels=channels,
                frame_ms=frame_ms,
                allow_sample_rate_fallback=allow_sample_rate_fallback,
            ),
            direction="tx",
        )

    async def start_duplex(
        self,
        callback: Callable[[bytes], None] | None = None,
        *,
        sample_rate: int | None = None,
        channels: int | None = None,
        frame_ms: int | None = None,
        allow_sample_rate_fallback: bool = True,
    ) -> None:
        """Start one full-duplex stream (see ``_start_duplex_once``)."""
        await self._retry_with_fresh_devices(
            lambda: self._start_duplex_once(
                callback,
                sample_rate=sample_rate,
                channels=channels,
                frame_ms=frame_ms,
                allow_sample_rate_fallback=allow_sample_rate_fallback,
            ),
            direction="duplex",
        )

    async def _start_rx_once(
        self,
        callback: Callable[[bytes], None] | None = None,
        *,
        sample_rate: int | None = None,
        channels: int | None = None,
        frame_ms: int | None = None,
        allow_sample_rate_fallback: bool = True,
    ) -> None:
        """Start capture loop and deliver PCM frames to callback.

        MOR-546: while the exclusive same-device duplex stream carries the
        TX leg, RX JOINS that stream — only the driver-owned RX callback
        (:attr:`_rx_callback`) is re-pointed; no second input stream is
        opened on the device (a second stream on one macOS USB CODEC fails
        with AUHAL -50).
        """
        if callback is None:
            raise AudioDriverLifecycleError("Audio RX callback is required.")
        if not callable(callback):
            raise TypeError("Audio RX callback must be callable.")

        async with self._rx_lock:
            if self._duplex_stream is not None and not self.tx_running:
                await self._close_owned_stream("_duplex_stream", direction="duplex")
            if self._duplex_stream is not None:
                # Exclusive same-device: the duplex stream already carries
                # the RX leg — joining re-points the driver-owned callback.
                if self._rx_callback is not None:
                    raise AudioAlreadyStartedError("RX stream already started.")
                self._rx_callback = callback
                logger.info("usb-audio: RX joined the running duplex stream")
                return
            if self.rx_running:
                raise AudioAlreadyStartedError("RX stream already started.")
            self._rx_callback = callback
            try:
                await self._open_rx_stream_locked(
                    sample_rate=sample_rate,
                    channels=channels,
                    frame_ms=frame_ms,
                    allow_sample_rate_fallback=allow_sample_rate_fallback,
                )
            except BaseException:
                self._rx_callback = None
                raise

    async def _open_rx_stream_locked(
        self,
        *,
        sample_rate: int | None,
        channels: int | None,
        frame_ms: int | None,
        allow_sample_rate_fallback: bool,
    ) -> None:
        """Open the plain RX input stream; caller holds ``_rx_lock``.

        ``_rx_callback`` must already be wired: the stream starts on the
        stable :meth:`_deliver_rx` entry point so a later exclusive duplex
        handoff (MOR-546) keeps delivering to it.
        """
        await self._close_owned_stream("_rx_stream", direction="rx")
        if self._duplex_stream is not None and not self.tx_running:
            await self._close_owned_stream("_duplex_stream", direction="duplex")
        selected_rx = (await self._select_devices_bounded(direction="rx")).device("rx")
        sr = self._config.sample_rate if sample_rate is None else sample_rate
        ch = self._config.channels if channels is None else channels
        fm = self._config.frame_ms if frame_ms is None else frame_ms
        if (sr * fm) % 1000 != 0:
            raise AudioDriverLifecycleError(
                "Invalid RX frame format: sample_rate * frame_ms must be divisible by 1000."
            )
        contract = await self._resolve_stream_contract(
            direction="rx",
            device=selected_rx,
            requested_sample_rate=sr,
            channels=ch,
            frame_ms=fm,
            allow_sample_rate_fallback=allow_sample_rate_fallback,
        )
        # Log the effective capture request before opening the
        # InputStream. ``input_channels`` is included because a codec /
        # device channel-count mismatch is the failure mode behind
        # MOR-236: requesting more channels than the mono USB CODEC
        # exposes makes PortAudio reject the stream with "Invalid number
        # of channels" (PaErrorCode -9998), which previously surfaced
        # only as an opaque "audio-bus: failed to start RX" with zero
        # RX frames reaching the browser.
        logger.info(
            "usb-audio: opening RX capture — device=[%d] %s, %d Hz, "
            "open %d ch / deliver %d ch (requested %d, source=%s), %d ms "
            "(device input_channels=%d)",
            selected_rx.index,
            selected_rx.name,
            contract.sample_rate_hz,
            contract.effective_open_channels,
            contract.channels,
            ch,
            contract.channel_source,
            fm,
            selected_rx.input_channels,
        )
        stream = self._backend.open_rx(
            AudioDeviceId(selected_rx.index),
            sample_rate=contract.sample_rate_hz,
            channels=contract.effective_open_channels,
            frame_ms=fm,
            deliver_channels=contract.channels,
            rx_audio_channel=self._config.rx_audio_channel,
        )
        self._rx_stream = stream
        try:
            await self._open_stream(
                stream,
                stream.start(self._stream_rx_callback(fm)),
                direction="rx",
                resources=frozenset({(selected_rx.index, "rx")}),
            )
        except (AudioCaptureOpenTimeoutError, asyncio.CancelledError):
            # Never leave a stuck-open handle wired up as "the" RX
            # stream (MOR-1438): the next start_rx() must create a
            # fresh one rather than observe this abandoned attempt
            # flip ``running`` True behind its back. Cancellation
            # (F1) gets the same treatment as a timeout — both leave
            # the background open running unattended.
            self._rx_stream = None
            self._rx_generation += 1
            raise
        except BaseException:
            self._rx_generation += 1
            raise
        self._store_stream_contract(contract)
        logger.info(
            "usb-audio: RX capture running — device=[%d] %s",
            selected_rx.index,
            selected_rx.name,
        )

    async def _reopen_plain_rx_locked(self, *, reason: str) -> None:
        """Best-effort return to plain RX; caller holds ``_rx_lock``.

        Shared by the two duplex → plain-RX transitions — ``stop_tx``
        after a duplex teardown and ``_start_tx_exclusive`` after a
        failed duplex open: the still-wired ``_rx_callback`` gets a
        fresh plain stream when possible. An ordinary failure is
        logged, never raised (the RX demand stays armed for the next
        ``start_rx`` — the honest-downgrade retry path, MOR-582); a
        cancellation propagates.
        """
        if self._rx_callback is None or self.rx_running:
            return
        try:
            await self._open_rx_stream_locked(
                sample_rate=None,
                channels=None,
                frame_ms=None,
                allow_sample_rate_fallback=True,
            )
        except Exception:
            logger.warning(
                "usb-audio: failed to return to plain RX after %s — RX "
                "demand stays armed for the next start_rx",
                reason,
                exc_info=True,
            )

    async def stop_rx(self) -> None:
        """Stop capture loop and close RX stream.

        MOR-546: while the exclusive same-device duplex stream runs, the
        TX leg owns the device — ``stop_rx`` only unwires the driver-owned
        RX callback (frames drain); :meth:`stop_tx` owns the duplex
        teardown.
        """
        self._stop_epoch += 1
        async with self._rx_lock:
            self._rx_callback = None
            if self._duplex_stream is not None and self.tx_running:
                return
            await self._close_owned_stream("_duplex_stream", direction="duplex")
            await self._close_owned_stream("_rx_stream", direction="rx")

    async def _start_tx_once(
        self,
        *,
        sample_rate: int | None = None,
        channels: int | None = None,
        frame_ms: int | None = None,
        allow_sample_rate_fallback: bool = True,
    ) -> None:
        """Start playback loop for outgoing PCM frames.

        MOR-546: when the duplex policy is ``exclusive`` (macOS, RX and TX
        resolved to the same physical USB CODEC) the TX arm moves BOTH
        legs to ONE duplex stream via :meth:`_start_tx_exclusive` instead
        of opening a second OutputStream on that device. Separate-device
        (``full``) behaviour below is unchanged.

        MOR-2892: ``duplex_mode`` is a pure cache read, so the devices
        are resolved through the bounded off-loop path BEFORE the policy
        is consulted — the decision never triggers on-loop enumeration,
        and a cold cache cannot silently take the two-stream path on an
        exclusive device.

        MOR-6241: only the playback device is needed. With no capture
        device there is no shared device, so the plain output stream is
        right; with both, the exclusive policy below is unchanged.
        """
        selection = await self._select_devices_bounded(direction="tx")
        selected_tx = selection.device("tx")
        selected_rx = selection.found[0]
        if (
            selected_rx is not None
            and resolve_usb_duplex_mode(selected_rx, selected_tx) == "exclusive"
        ):
            await self._start_tx_exclusive(
                sample_rate=sample_rate,
                channels=channels,
                frame_ms=frame_ms,
                allow_sample_rate_fallback=allow_sample_rate_fallback,
                selected=(selected_rx, selected_tx),
            )
            return
        async with self._tx_lock:
            if self.tx_running:
                raise AudioAlreadyStartedError("TX stream already started.")
            await self._close_owned_stream("_tx_stream", direction="tx")
            if self._duplex_stream is not None and not self.tx_running:
                await self._close_owned_stream("_duplex_stream", direction="duplex")

            sr = self._config.sample_rate if sample_rate is None else sample_rate
            ch = self._config.channels if channels is None else channels
            fm = self._config.frame_ms if frame_ms is None else frame_ms
            if (sr * fm) % 1000 != 0:
                raise AudioDriverLifecycleError(
                    "Invalid TX frame format: sample_rate * frame_ms must be divisible by 1000."
                )
            contract = await self._resolve_stream_contract(
                direction="tx",
                device=selected_tx,
                requested_sample_rate=sr,
                channels=ch,
                frame_ms=fm,
                allow_sample_rate_fallback=allow_sample_rate_fallback,
            )
            stream = self._backend.open_tx(
                AudioDeviceId(selected_tx.index),
                sample_rate=contract.sample_rate_hz,
                channels=contract.channels,
                frame_ms=fm,
                # MOR-4013: host-to-radio TX keeps the free-running ring so
                # a freshly written frame plays on the very next callback.
                playout="immediate",
            )
            self._tx_stream = stream
            try:
                # TX opens share the RX blocking-open shape (a synchronous
                # OutputStream construct + .start() on the real backend) so
                # they get the same off-loop + bounded-timeout treatment
                # (MOR-1438), even though the specific bench trigger — a
                # macOS TCC microphone-consent prompt — is RX/input-only.
                await self._open_stream(
                    stream,
                    stream.start(),
                    direction="tx",
                    resources=frozenset({(selected_tx.index, "tx")}),
                )
            except (AudioCaptureOpenTimeoutError, asyncio.CancelledError):
                self._tx_stream = None
                raise
            self._store_stream_contract(contract)

    async def _start_duplex_once(
        self,
        callback: Callable[[bytes], None] | None = None,
        *,
        sample_rate: int | None = None,
        channels: int | None = None,
        frame_ms: int | None = None,
        allow_sample_rate_fallback: bool = True,
    ) -> None:
        """Start a single full-duplex RX+TX stream on the SAME USB CODEC.

        Opens ONE ``sd.Stream`` via :meth:`AudioBackend.open_duplex` when RX and
        TX resolve to the same device, so a USB-CODEC radio can transmit while RX
        capture keeps running — avoiding the macOS CoreAudio AUHAL -50 that two
        separate streams cause on one C-Media device (MOR-531). RX frames go to
        *callback*; TX frames are pushed via :meth:`_push_tx_pcm` (routed through
        the duplex stream's TX queue). The two-stream :meth:`start_rx` /
        :meth:`start_tx` path is unchanged for separate-device use.

        MOR-546: *callback* is kept by the driver (:attr:`_rx_callback`)
        and reached through the stable :meth:`_deliver_rx` entry point, so
        the exclusive :meth:`start_tx` arm and this method share the same
        stream core (:meth:`_open_duplex_stream_locked`).
        """
        if callback is None:
            raise AudioDriverLifecycleError("Audio RX callback is required.")
        if not callable(callback):
            raise TypeError("Audio RX callback must be callable.")

        async with self._rx_lock, self._tx_lock:
            if self.rx_running or self.tx_running:
                raise AudioDriverLifecycleError(
                    "Duplex stream requires both RX and TX idle."
                )
            await self._close_owned_stream("_rx_stream", direction="rx")
            await self._close_owned_stream("_tx_stream", direction="tx")
            previous_callback = self._rx_callback
            self._rx_callback = callback
            try:
                await self._open_duplex_stream_locked(
                    sample_rate=sample_rate,
                    channels=channels,
                    frame_ms=frame_ms,
                    allow_sample_rate_fallback=allow_sample_rate_fallback,
                )
            except BaseException:
                self._rx_callback = previous_callback
                raise

    async def _start_tx_exclusive(
        self,
        *,
        sample_rate: int | None,
        channels: int | None,
        frame_ms: int | None,
        allow_sample_rate_fallback: bool,
        selected: tuple[UsbAudioDevice, UsbAudioDevice],
    ) -> None:
        """Arm TX on an exclusive same-device CODEC as ONE duplex stream (MOR-546).

        A second OutputStream on the same USB CODEC kills the running
        capture (macOS CoreAudio AUHAL -50 — the live MOR-546 FTX-1
        defect), so the TX leg opens as a single full-duplex stream. A
        live plain RX stream yields the device first; RX delivery resumes
        on the SAME driver-owned callback (:attr:`_rx_callback`), so
        consumers keep their wiring and frames keep flowing. When the
        duplex open fails, a still-wired RX demand gets its plain stream
        back on a best-effort basis (:meth:`_reopen_plain_rx_locked` —
        logged, never raised; a cancel propagates) before the original
        TX failure reaches the caller. Audio only — no PTT/TX command is
        involved here.

        *selected* is the already-resolved device pair from
        :meth:`start_tx`'s bounded enumeration (MOR-2892) — reusing it
        keeps the exclusive arm at exactly ONE enumeration per start.
        """
        async with self._rx_lock, self._tx_lock:
            if self.tx_running:
                raise AudioAlreadyStartedError("TX stream already started.")
            # A live plain RX stream yields the device; its callback is
            # kept in ``_rx_callback`` and resumes on the duplex stream.
            await self._close_owned_stream("_rx_stream", direction="rx")
            await self._close_owned_stream("_tx_stream", direction="tx")
            try:
                await self._open_duplex_stream_locked(
                    sample_rate=sample_rate,
                    channels=channels,
                    frame_ms=frame_ms,
                    allow_sample_rate_fallback=allow_sample_rate_fallback,
                    selected=selected,
                )
            except BaseException:
                # The failed arm already stopped plain RX — hand a
                # still-wired RX demand its plain stream back (the same
                # best-effort contract as ``stop_tx``) before the caller
                # sees TX fail.
                await self._reopen_plain_rx_locked(reason="the failed duplex open")
                raise

    async def _open_duplex_stream_locked(
        self,
        *,
        sample_rate: int | None,
        channels: int | None,
        frame_ms: int | None,
        allow_sample_rate_fallback: bool,
        selected: tuple[UsbAudioDevice, UsbAudioDevice] | None = None,
    ) -> None:
        """Open the single full-duplex stream; caller holds BOTH locks.

        RX frames are delivered through the stable :meth:`_deliver_rx`
        entry point, so the driver-owned :attr:`_rx_callback` (None = TX
        armed without RX demand — frames drain) survives every later
        handoff (MOR-546).

        *selected* carries an already-resolved device pair when the
        caller just ran the bounded enumeration (the exclusive
        :meth:`start_tx` arm, MOR-2892); ``None`` resolves here as
        before (e.g. :meth:`start_duplex`).
        """
        await self._close_owned_stream("_duplex_stream", direction="duplex")
        if selected is None:
            # The strict pair: both devices, or the first missing side's refusal.
            selected_rx, selected_tx = await self._select_devices_bounded(
                direction="duplex"
            )
        else:
            selected_rx, selected_tx = selected
        if selected_rx.index != selected_tx.index:
            raise AudioDriverLifecycleError(
                "Duplex stream requires RX and TX on the SAME device "
                f"(got RX=[{selected_rx.index}] {selected_rx.name}, "
                f"TX=[{selected_tx.index}] {selected_tx.name}); "
                "use start_rx/start_tx for separate devices."
            )

        sr = self._config.sample_rate if sample_rate is None else sample_rate
        ch = self._config.channels if channels is None else channels
        fm = self._config.frame_ms if frame_ms is None else frame_ms
        if (sr * fm) % 1000 != 0:
            raise AudioDriverLifecycleError(
                "Invalid duplex frame format: sample_rate * frame_ms must "
                "be divisible by 1000."
            )

        rx_contract = await self._resolve_stream_contract(
            direction="rx",
            device=selected_rx,
            requested_sample_rate=sr,
            channels=ch,
            frame_ms=fm,
            allow_sample_rate_fallback=allow_sample_rate_fallback,
        )
        tx_contract = await self._resolve_stream_contract(
            direction="tx",
            device=selected_tx,
            requested_sample_rate=rx_contract.sample_rate_hz,
            channels=ch,
            frame_ms=fm,
            allow_sample_rate_fallback=False,
        )
        logger.info(
            "usb-audio: opening DUPLEX — device=[%d] %s, %d Hz, RX open %d ch "
            "/ deliver %d ch, TX %d ch, %d ms",
            selected_rx.index,
            selected_rx.name,
            rx_contract.sample_rate_hz,
            rx_contract.effective_open_channels,
            rx_contract.channels,
            tx_contract.channels,
            fm,
        )
        stream = self._backend.open_duplex(
            AudioDeviceId(selected_rx.index),
            sample_rate=rx_contract.sample_rate_hz,
            channels=rx_contract.effective_open_channels,
            frame_ms=fm,
            deliver_channels=rx_contract.channels,
            rx_audio_channel=self._config.rx_audio_channel,
            tx_channels=tx_contract.channels,
            # MOR-4013: the TX leg is host-to-radio audio — the
            # free-running ring, never the RX fill target.
            tx_playout="immediate",
        )
        self._duplex_stream = stream
        try:
            # MOR-1573: duplex opens get the SAME off-loop + bounded-
            # timeout treatment as RX/TX (MOR-1438) — a stuck duplex
            # open is the same blocking OS-level device open as either
            # single-direction stream, just on the shared CODEC.
            await self._open_stream(
                stream,
                stream.start(self._stream_rx_callback(fm)),
                direction="duplex",
                resources=frozenset(
                    {(selected_rx.index, "rx"), (selected_tx.index, "tx")}
                ),
            )
        except (AudioCaptureOpenTimeoutError, asyncio.CancelledError):
            # The pool owns abandoned opens and their late cleanup. Ordinary
            # failures retain this slot until successful native close.
            self._duplex_stream = None
            self._rx_generation += 1
            raise
        except BaseException:
            self._rx_generation += 1
            raise
        self._store_stream_contract(rx_contract)
        self._store_stream_contract(tx_contract)
        logger.info(
            "usb-audio: DUPLEX running — device=[%d] %s",
            selected_rx.index,
            selected_rx.name,
        )

    async def stop_duplex(self) -> None:
        """Stop and close the full-duplex stream."""
        self._stop_epoch += 1
        async with self._rx_lock, self._tx_lock:
            await self._close_owned_stream("_duplex_stream", direction="duplex")

    async def _push_tx_pcm(self, frame: bytes) -> None:
        """Queue one PCM frame for playback."""
        if not self.tx_running:
            raise AudioNotStartedError("Audio TX stream is not started.")
        if not isinstance(frame, (bytes, bytearray, memoryview)):
            raise TypeError("PCM TX frame must be bytes-like.")
        # Same-device duplex: TX rides the single stream's TX queue.
        if self._duplex_stream is not None:
            await self._duplex_stream.write(bytes(frame))
            return
        assert self._tx_stream is not None
        await self._tx_stream.write(bytes(frame))

    async def stop_tx(self) -> None:
        """Stop playback loop and close TX stream.

        MOR-546: in exclusive same-device mode the TX leg IS the duplex
        stream — closing it returns the device to plain RX capture when an
        RX callback is still wired (:meth:`stop_rx` unwires it first).
        Separate-device (``full``) behaviour is unchanged.
        """
        self._stop_epoch += 1
        async with self._rx_lock, self._tx_lock:
            duplex_stream = self._duplex_stream
            if duplex_stream is None:
                await self._close_owned_stream("_tx_stream", direction="tx")
                return
            await self._close_owned_stream("_duplex_stream", direction="duplex")
            await self._reopen_plain_rx_locked(reason="the duplex teardown")


__all__ = [
    "AudioAlreadyStartedError",
    "AudioCaptureOpenTimeoutError",
    "AudioDeviceConfig",
    "AudioDeviceSelectionError",
    "AudioDriverLifecycleError",
    "AudioNotStartedError",
    "UsbAudioDevice",
    "UsbAudioContract",
    "UsbAudioDriver",
    "UsbAudioStreamContract",
    "AudioCandidateList",
    "list_usb_audio_devices",
    "resolve_usb_duplex_mode",
    "select_usb_audio_devices",
]
