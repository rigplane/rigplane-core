"""Shared base class for Icom serial (USB CI-V) radio backends.

Consolidates the connection lifecycle, audio plumbing, scope guardrails,
CIV watchdog, and soft-reconnect logic that is identical across all
serial-backed radios (IC-705, IC-7300, IC-9700, IC-7610).
"""

from __future__ import annotations
from ..runtime.managed_tx_composition import release_managed_tx_before_retirement

import asyncio
import fnmatch
import logging
import math
import os
import re
import time
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Callable, Literal, Protocol, cast

from .._connection_state import RadioConnectionState
from ..audio import AudioPacket
from ..audio.lan_stream import SYNTHETIC_RX_IDENT
from ..core.radio_protocol import RadioIdentity, RadioIdentityStatus
from ..core.reconnect_attempts import (
    ReconnectAttempt,
    ReconnectAttemptListener,
    ReconnectAttemptsCapable,
)
from ..core.serial_health import SerialLinkHealth
from ..core.serial_open import SerialOpenOsError, serial_open_details
from ..exceptions import (
    AudioFormatError,
    CommandError,
    CommandRejectedError,
    ConnectionError,
    TimeoutError as RigplaneTimeoutError,
)
from ..radio import CoreRadio
from ..runtime.startup_steps import startup_step
from ..types import AudioCodec, ScopeCompletionPolicy, get_audio_capabilities

if TYPE_CHECKING:
    from ..audio.backend import CaptureMode, TxOutputHealth
    from ..audio.usb_driver import AudioCandidateList
    from ..runtime._audio_recovery import _AudioSnapshot
    from ..runtime.session_lifecycle import (
        AttemptResult,
        RadioPresence,
        SessionMechanism,
    )
    from .discovery import SerialPortCandidate
    from .icom7610.drivers.serial_civ_link import SerialCivLink
    from .icom7610.drivers.serial_session import SerialSessionDriver
    from ..profiles import RadioProfile

logger = logging.getLogger(__name__)
_AUDIO_CAPABILITIES = get_audio_capabilities()
_DEFAULT_AUDIO_CODEC = _AUDIO_CAPABILITIES.default_codec
_DEFAULT_AUDIO_SAMPLE_RATE = _AUDIO_CAPABILITIES.default_sample_rate_hz
_TWO_CHANNEL_CODECS = {
    AudioCodec.PCM_2CH_8BIT,
    AudioCodec.PCM_2CH_16BIT,
    AudioCodec.ULAW_2CH,
    AudioCodec.OPUS_2CH,
}
# MOR-2595: Icom serial gap, wfview's 25 ms send-to-send for these radios
# (IC-7300, IC-7610, IC-705, IC-9700; HasFDComms). Unmeasured until the
# IC-7300 is on the bench. A subclass that is not an Icom keeps 50 ms.
_ICOM_SERIAL_CIV_MIN_INTERVAL_MS = 25.0
_NON_ICOM_SERIAL_CIV_MIN_INTERVAL_MS = 50.0
_SERIAL_SCOPE_MIN_BAUD = 115200

# MOR-4964: CI-V wake-preamble table. A sleeping Icom answers nothing, so
# the controller first sends a run of FE bytes so the radio can wake and
# lock onto the baud rate before the power-on frame arrives (IC-7300 full
# manual p.160-161, IC-7610 CI-V reference p.10; the IC-7100 manual adds
# the two lowest rates). (baud, FE count) pairs, lowest baud first.
_ICOM_CIV_WAKE_FE_BY_BAUD: tuple[tuple[int, int], ...] = (
    (300, 2),
    (1200, 3),
    (4800, 7),
    (9600, 13),
    (19200, 25),
    (38400, 50),
    (57600, 75),
    (115200, 150),
)


def icom_civ_wake_preamble_fe_count(baud: int) -> int:
    """FE bytes a sleeping Icom needs ahead of the power-on frame (MOR-4964).

    The count comes from the Icom CI-V reference table keyed by the link's
    baud rate. A baud with no table entry rounds UP to the next higher
    listed rate's count — fewer FEs risk the radio never waking — so
    anything above the top listed rate takes the top count.
    """
    for listed_baud, count in _ICOM_CIV_WAKE_FE_BY_BAUD:
        if baud <= listed_baud:
            return count
    return _ICOM_CIV_WAKE_FE_BY_BAUD[-1][1]


def low_baud_scope_guidance() -> str:
    """What to do when a CI-V serial radio runs below the scope baud.

    One text for the backend's scope refusal and for serial discovery's
    low-baud result (MOR-4207), so setup shows the same advice.
    """
    return (
        f"The scope needs {_SERIAL_SCOPE_MIN_BAUD} baud and is off at a "
        f"lower speed: set CI-V USB Baud Rate to {_SERIAL_SCOPE_MIN_BAUD} "
        "in the radio's CI-V menu (or restart the radio and connect "
        "rigplane to it first), then connect again."
    )


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# MOR-1453: trailing device-node suffix that encodes the physical USB port
# (macOS ``/dev/cu.usbserial-1420``) or enumeration order (Linux
# ``/dev/ttyUSB0``). Stripped to derive a glob pattern that matches sibling
# nodes of the same USB-serial family after a replug renumbers the node.
# NOTE: the separator itself is eaten by the match, e.g.
# ``/dev/cu.usbserial-1420`` -> ``/dev/cu.usbserial*`` (no trailing ``-``),
# which also matches unhyphenated siblings like ``/dev/cu.usbserial9931``.
_TRAILING_NODE_SUFFIX_RE = re.compile(r"(-[0-9A-Za-z]+|[0-9]+)$")


def _derive_reconnect_glob(device: str) -> str:
    """Best-effort glob pattern matching sibling device nodes of *device*.

    ``/dev/cu.usbserial-1420`` -> ``/dev/cu.usbserial*``;
    ``/dev/ttyUSB0`` -> ``/dev/ttyUSB*``.
    """
    stripped = _TRAILING_NODE_SUFFIX_RE.sub("", device)
    if not stripped or stripped == device:
        return device + "*"
    return stripped + "*"


class _SerialAudioDriver(Protocol):
    async def start_rx(
        self,
        callback: Callable[[bytes], None] | None = None,
        *,
        sample_rate: int | None = None,
        channels: int | None = None,
        frame_ms: int | None = None,
    ) -> None: ...

    async def stop_rx(self) -> None: ...

    async def start_tx(
        self,
        *,
        sample_rate: int | None = None,
        channels: int | None = None,
        frame_ms: int | None = None,
    ) -> None: ...

    async def stop_tx(self) -> None: ...

    async def _push_tx_pcm(self, frame: bytes) -> None: ...

    @property
    def tx_running(self) -> bool: ...

    def set_serial_port(self, serial_port: str | None) -> None: ...


class _SerialSessionMechanism:
    """The serial link as the lifecycle's :class:`SessionMechanism` (MOR-6836).

    :meth:`soft_reconnect_once` — the port reopen followed by the identity
    gate — is the recovery attempt, and ``CoreRadioSessionLifecycle`` runs
    it under the one recovery slot every caller shares: the serial watchdog,
    a command waiter's fast reconnect, a direct caller.  A serial link has
    no login to attempt and no LAN presence to probe: ``connect()`` opens
    the port itself and the lifecycle's state stays DISCONNECTED, so the
    session half of the protocol is never driven.
    """

    def __init__(self, radio: "_IcomSerialRadioBase") -> None:
        self._radio = radio

    async def connect_attempt(self) -> AttemptResult:
        raise NotImplementedError(
            "a serial link has no login: connect() opens the port itself"
        )

    async def release(self) -> None:
        """Nothing is claimed through the lifecycle.

        ``disconnect()`` closes the port itself.
        """

    def last_control_packet_at(self) -> float | None:
        return None

    async def soft_reconnect_once(self) -> None:
        await self._radio._serial_reopen_once()

    async def scan(
        self, targets: list[str] | None, *, timeout: float
    ) -> list[RadioPresence]:
        raise NotImplementedError(
            "a serial link has no LAN presence probe: "
            "backends.discovery enumerates serial ports"
        )


class _SerialTeardownSteps:
    """Where one ``disconnect()``'s teardown is, for its caller's cancellation.

    MOR-6836: ``disconnect()`` runs the teardown as a task shielded from its
    caller's cancellation, so the close completes whatever became of that
    caller.  Two steps of the teardown are built to take a cancel and close
    anyway — the managed TX release
    (``release_managed_tx_before_retirement`` re-raises it once the body has
    run) and the teardown's own pump join (``defer_pump_cancellation``,
    MOR-2081) — and there, and only there, the cancel is handed to the
    teardown task.  ``cancel_step`` is resolved while the teardown is
    inside such a step and pending otherwise: a caller cancelled earlier
    waits on it and cancels the task exactly there.
    """

    def __init__(self) -> None:
        self.cancel_step: asyncio.Future[None] = (
            asyncio.get_running_loop().create_future()
        )

    def enter(self) -> None:
        self.cancel_step.set_result(None)

    def leave(self) -> None:
        self.cancel_step = asyncio.get_running_loop().create_future()


class _IcomSerialRadioBase(CoreRadio):
    """Base for all Icom serial-backend radios.

    Subclasses must set ``_DEFAULT_MODEL`` as a class variable.
    """

    _DEFAULT_MODEL: str = ""
    _serial_civ_min_interval_ms: float = _ICOM_SERIAL_CIV_MIN_INTERVAL_MS
    _SERIAL_WATCHDOG_INTERVAL_S = 0.2
    _SERIAL_WATCHDOG_RETRY_S = 0.5
    # Cap for the exponential backoff applied after repeated reconnect failures
    # (e.g. the USB serial device node briefly disappearing during macOS device
    # renumbering on a CH342 bridge — MOR-237). Without a backoff the watchdog
    # retried every _SERIAL_WATCHDOG_RETRY_S and flooded the log with full
    # tracebacks twice a second while the port was gone.
    _SERIAL_WATCHDOG_RETRY_MAX_S = 5.0
    # Consecutive CI-V command timeouts (no ACK/response within
    # ``_civ_get_timeout``) that force the connection state machine into
    # link-down. The raw serial health flag (``SerialCivLink.healthy``) only
    # flips when a read/write syscall raises; a USB-serial adapter that
    # vanishes without the OS surfacing an error leaves it stuck healthy
    # forever (MOR-1440 bench evidence). CI-V timeouts on the existing
    # keep-alive cadence are the reliable probe.
    _SERIAL_LINK_DOWN_TIMEOUT_THRESHOLD = SerialLinkHealth.TIMEOUT_THRESHOLD
    # Defence in depth for MOR-2081 (see ``_stop_civ_data_watchdog``): bounds
    # the await on the watchdog task during teardown so a future regression
    # of the same absorbed-cancellation shape is a loud, bounded failure
    # instead of a 300s pytest-timeout / hung disconnect().
    _SERIAL_CIV_WATCHDOG_TEARDOWN_TIMEOUT_S = 5.0
    # MOR-3071: backoff for the background identity re-read on the open
    # link — 1, 2, 4 and 8 s, then every 15 s. Class attributes so tests
    # can drive the cadence with virtual time (the same seam
    # ``_SERIAL_WATCHDOG_RETRY_S`` uses).
    _SERIAL_IDENTITY_REREAD_BACKOFF_S: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0)
    _SERIAL_IDENTITY_REREAD_STEADY_S: float = 15.0
    # MOR-4964: how long a power-on sent into an identity hold may take to
    # wake the radio before the hold reports it did not wake. Measured on
    # the existing clock seam (``_civ_silence_time_source``), so tests drive
    # it without a private clock.
    _SERIAL_WAKE_TIMEOUT_S: float = 30.0

    def __init__(
        self,
        *,
        device: str,
        baudrate: int = 115200,
        radio_addr: int | None = None,
        timeout: float = 5.0,
        audio_codec: AudioCodec | int = _DEFAULT_AUDIO_CODEC,
        audio_sample_rate: int = _DEFAULT_AUDIO_SAMPLE_RATE,
        rx_device: str | None = None,
        tx_device: str | None = None,
        capture_mode: CaptureMode = "shared",
        ptt_mode: str = "civ",
        profile: "RadioProfile | str | None" = None,
        model: str | None = None,
        allow_low_baud_scope: bool = False,
        civ_link: SerialCivLink | None = None,
        session_driver: SerialSessionDriver | None = None,
        audio_driver: _SerialAudioDriver | None = None,
        reconnect_glob: str | None = None,
        _civ_identity_probe: Callable[[str], Awaitable[int | None]] | None = None,
        _enumerate_serial_ports_fn: Callable[[], "list[SerialPortCandidate]"]
        | None = None,
    ) -> None:
        from .icom7610.drivers.serial_civ_link import SerialCivLink
        from .icom7610.drivers.serial_session import SerialSessionDriver
        from ..audio.usb_driver import AudioDeviceConfig, UsbAudioDriver

        if session_driver is not None and civ_link is not None:
            raise ValueError("Provide either civ_link or session_driver, not both.")
        super().__init__(
            host=device,
            port=0,
            username="",
            password="",
            radio_addr=radio_addr,
            timeout=timeout,
            audio_codec=audio_codec,
            audio_sample_rate=audio_sample_rate,
            profile=profile,
            model=model or self._DEFAULT_MODEL or None,
        )
        self._serial_device = device
        self._serial_baudrate = baudrate
        # MOR-3620: the baud the caller asked for (MOR-4207: a hint, tried
        # right after the profile baud the connect opens at), the bauds the connect-time
        # sweep tried in vain, and the plain-words note when the radio
        # answered at another rate than configured.
        self._serial_configured_baudrate = baudrate
        self._serial_bauds_tried: tuple[int, ...] = (baudrate,)
        self.serial_baud_notice: str | None = None
        self._serial_identity_read_refused = False
        # MOR-1453: rediscovery seams for a renumbered device node. Glob is
        # auto-derived unless overridden; identity is captured fresh after
        # each successful connect (see ``_capture_serial_identity``).
        self._serial_reconnect_glob = reconnect_glob or _derive_reconnect_glob(device)
        self._civ_identity_probe = (
            _civ_identity_probe or self._default_civ_identity_probe
        )
        self._enumerate_serial_ports_fn = (
            _enumerate_serial_ports_fn or self._default_enumerate_serial_ports
        )
        self._serial_hw_identity: tuple[str | None, int | None, int | None] | None = (
            None
        )
        if ptt_mode != "civ":
            raise ValueError(
                "Unsupported serial PTT mode. Only 'civ' is currently supported."
            )
        self._serial_ptt_mode = ptt_mode
        self._allow_low_baud_scope = allow_low_baud_scope or _env_bool(
            "ICOM_SERIAL_SCOPE_ALLOW_LOW_BAUD",
            default=False,
        )
        self._low_baud_scope_warned = False
        serial_min_interval_ms = float(
            os.environ.get(
                "ICOM_SERIAL_CIV_MIN_INTERVAL_MS",
                f"{self._serial_civ_min_interval_ms}",
            )
        )
        if serial_min_interval_ms <= 0:
            raise ValueError("ICOM_SERIAL_CIV_MIN_INTERVAL_MS must be > 0")
        self._civ_min_interval = serial_min_interval_ms / 1000.0
        # MOR-2595: serial round trip is unmeasured, so the estimate is the
        # gap itself until the IC-7300 is measured.
        self._civ_rtt_estimate = self._civ_min_interval
        serial_link = civ_link or SerialCivLink(device=device, baudrate=baudrate)
        # MOR-5664: the link's reopen record; a test double without one
        # reports no attempts.
        self._serial_reopen_log: ReconnectAttemptsCapable | None = (
            serial_link if isinstance(serial_link, ReconnectAttemptsCapable) else None
        )
        self._serial_link_health: SerialLinkHealth = getattr(
            serial_link, "_link_health", SerialLinkHealth()
        )
        self._civ_runtime.reply_health = self._serial_link_health
        self._serial_session = session_driver or SerialSessionDriver(
            serial_link, link_health=self._serial_link_health
        )
        # MOR-1453: raw link ref for rediscovery's set_device rebind. None
        # when a bespoke session_driver was supplied (its link is then
        # unreachable here -- currently unused in practice).
        self._serial_civ_link = serial_link if session_driver is None else None
        self._serial_audio_driver = audio_driver or UsbAudioDriver(
            AudioDeviceConfig(
                rx_device=rx_device,
                tx_device=tx_device,
                sample_rate=audio_sample_rate,
                channels=self._serial_audio_channels_for_codec(),
                frame_ms=20,
                capture_mode=capture_mode,
            ),
            serial_port=device,
            usb_identity=self._profile.usb_identity,
            backend=None,  # default PortAudioBackend
        )
        self._serial_audio_seq = 0
        # MOR-2465: identity of the active RX delivery callable. PCM frames
        # arriving on the PortAudio thread are marshalled onto the owning
        # event loop and re-check this identity there, so a frame scheduled
        # before stop_rx()/a restart cannot enter a new RX session. None
        # when no RX session is active.
        self._serial_rx_delivery: Callable[[bytes], None] | None = None
        # MOR-1440 link-down detection: consecutive-timeout evidence tracked
        # against the CI-V request tracker's lifetime counters (see
        # ``_serial_civ_timeout_evidence_crossed_threshold``).
        self._civ_consecutive_timeouts = 0
        self._civ_watchdog_last_seen_timeouts = 0
        self._civ_watchdog_last_seen_responses = 0
        # MOR-2861: second evidence path — a silent link (polls outstanding,
        # no qualified radio reply) longer than the silence limit
        # (``_serial_link_down_silence_limit_s``). The clock source is a
        # seam so tests can drive a fake clock.
        self._civ_silence_started_monotonic: float | None = None
        self._civ_silence_time_source: Callable[[], float] = time.monotonic
        # MOR-4964: wake pending after a power-on write into the identity
        # hold. A deadline on the clock seam above (``None`` while no wake
        # is pending) and a latch for the fired failure sentence.
        self._serial_wake_deadline_monotonic: float | None = None
        self._serial_wake_failed = False
        self._civ_link_down_note = ""
        # Transport changes rebaseline the watchdog's lifetime counters.
        self._civ_watchdog_last_transport: object | None = None
        # MOR-2841: durable record that the link-down detector has fired at
        # least once. The RECONNECTING state it announces is transient — the
        # watchdog's soft_reconnect can reopen a present-but-silent port
        # within seconds and return to CONNECTED (stand evidence,
        # 2026-09-28) — while the fact that the radio answered nothing
        # survives for the web startup gate to read.
        self._civ_link_down_ever_declared = False
        # Link-loss episodes (CONNECTED -> RECONNECTING edges), served as
        # ``serial_reconnects_total``. Retries inside one episode do not
        # recount; user connects from DISCONNECTED are no episode.
        self._serial_reconnects_total = 0
        # MOR-2876: text of the latest failed port open; None once an open
        # succeeds.
        self.last_error: str | None = None
        self.serial_open_error: str | None = None
        self.serial_open_os_error: SerialOpenOsError | None = None
        # MOR-2876: set once a port open succeeds; no sibling-port search
        # before that (``_maybe_rediscover_serial_device``).
        self._has_connected_once = False
        # MOR-3071: typed identity of the radio on the open link. None until
        # a connect attempt opens the session (a port that never opened has
        # no identity — the #3902 path is unchanged); reset to ``checking``
        # by every connect attempt; cleared by ``disconnect``.
        self._connection_identity: RadioIdentity | None = None
        # MOR-3071: the background re-read task that owns the open link
        # while identity is ``no_response``.
        self._serial_identity_reread_task: asyncio.Task[None] | None = None
        # MOR-3071 round 4: the CI-V generation whose identity gate
        # produced the recorded answer (set by ``_latch_serial_connected``).
        # CONNECTED may latch only while this matches ``_civ_epoch``:
        # every new link — a connect attempt or a soft_reconnect —
        # advances the generation before its gate runs, so an answer can
        # never be credited to a transport it was not recorded on.
        # Cleared at the start of every connect attempt, in
        # ``soft_reconnect``, ``disconnect`` and whenever the link the
        # answer belonged to is declared dead or the hold is abandoned.
        self._serial_identity_answer_epoch: int | None = None
        # MOR-3071 round 4: True while a connect()/soft_reconnect()
        # identity gate is awaiting its answer — one of the two states
        # in which a task actively owns the open link for the identity
        # phase (the other is a live re-read task).
        self._serial_identity_gate_running = False
        # MOR-6836: the one teardown task ``disconnect()`` callers share,
        # with the steps that say where it may take a caller's cancel.
        # Cleared when that task ends, whoever awaits it.
        self._serial_teardown_task: asyncio.Task[None] | None = None
        self._serial_teardown_steps: _SerialTeardownSteps | None = None
        # MOR-3078: True while the identity hold in progress was entered
        # by soft_reconnect (managed TX parked, reconnect tail owed). The
        # background re-read consumes it when a late answer completes the
        # connect: it must finish the soft_reconnect — the re-arm plus
        # the ``_on_reconnect`` callback — rather than the plain connect
        # tail. Cleared everywhere a new attempt, a teardown or an
        # abandonment retires the hold it was recorded for.
        self._serial_identity_hold_reconnect_origin = False
        # MOR-3436: (audio snapshot, CI-V epoch, owner-stop epoch) — audio
        # recovery deferred while the identity hold owned the open link (a
        # connect or soft_reconnect that returned into the hold); the
        # hold's completion (``_serial_identity_reread_loop``) consumes it.
        self._serial_deferred_audio: tuple[_AudioSnapshot, int, int] | None = None

    # ------------------------------------------------------------------
    # Backend identity
    # ------------------------------------------------------------------

    @property
    def serial_baudrate(self) -> int:
        """The baud currently selected for the link: the configured one,
        or the one kept by the connect-time sweep.
        """
        return self._serial_baudrate

    @property
    def backend_id(self) -> str:
        """Stable backend family identifier — ``"icom_serial"`` for serial CI-V."""
        return "icom_serial"

    @property
    def usb_audio_contract(self) -> object | None:
        """Effective OS audio contract reported by the USB audio driver."""

        return getattr(self._serial_audio_driver, "usb_audio_contract", None)

    @property
    def tx_output_health(self) -> tuple[TxOutputHealth, ...] | None:
        """Readings of the station's TX-carrying streams, oldest first
        (MOR-5849).

        Delegates to the USB audio driver via ``getattr``, like
        :attr:`usb_audio_contract`; ``None`` when the radio has no driver
        that reports them.
        """
        return cast(
            "tuple[TxOutputHealth, ...] | None",
            getattr(self._serial_audio_driver, "tx_write_health", None),
        )

    def audio_candidates(self) -> Awaitable[AudioCandidateList] | None:
        """On-demand USB audio device candidates (MOR-3883).

        Delegates to the USB audio driver via ``getattr`` so the internal
        ``_SerialAudioDriver`` protocol stays narrow, like
        :attr:`usb_audio_contract`; ``None`` when the driver does not offer
        the list (test doubles), which the web surface reports as
        unavailable.
        """
        getter = getattr(self._serial_audio_driver, "audio_candidates", None)
        return getter() if callable(getter) else None

    def warm_usb_audio_tree(self) -> None:
        from ..audio.usb_driver import UsbAudioTreeDriver

        driver = self._serial_audio_driver
        if isinstance(driver, UsbAudioTreeDriver):
            driver.warm_usb_tree()

    def _invalidate_serial_audio_tree(self) -> None:
        from ..audio.usb_driver import UsbAudioTreeDriver

        driver = self._serial_audio_driver
        if isinstance(driver, UsbAudioTreeDriver):
            driver.invalidate_usb_tree()

    @property
    def audio_tx_codec(self) -> AudioCodec:
        """Effective TX codec (MOR-532 codec descriptor surface).

        The serial USB CODEC mic input is mono-only by hardware:
        ``start_audio_tx_pcm`` clamps the PortAudio output stream to one
        channel (GH#1382), so the TX payload is always mono 16-bit PCM
        regardless of the configured RX codec. Consumed by later MOR-532
        epic steps.
        """
        return AudioCodec.PCM_1CH_16BIT

    @property
    def audio_duplex_mode(self) -> str:
        """Duplex capability (MOR-532 duplex descriptor surface).

        Delegates to the USB audio driver's ``duplex_mode`` policy (MOR-534)
        via ``getattr`` so the internal ``_SerialAudioDriver`` protocol stays
        narrow. Falls back to ``"full"`` when the driver does not expose the
        property or when resolving it raises (device enumeration may fail on
        offline hosts and test doubles). Single source of duplex policy for
        later MOR-532 epic steps.
        """
        try:
            mode = getattr(self._serial_audio_driver, "duplex_mode", None)
        except Exception:
            return "full"
        return mode if isinstance(mode, str) else "full"

    @property
    def audio_setup_order(self) -> Literal["rx_first", "tx_first", "atomic"]:
        """Setup ordering descriptor (MOR-575, ADR §3.3).

        Derived from :attr:`audio_duplex_mode` — single source of truth,
        so the two descriptors never drift: ``"exclusive"`` (same-device
        macOS: one duplex stream, setup does not decompose into
        rx/tx-first) → ``"atomic"``; ``"full"`` (separate RX/TX devices,
        order-indifferent) → ``"rx_first"``; ``"half"`` or any
        unexpected/raising duplex mode degrades to the ``"rx_first"``
        safe default — the same robustness ``audio_duplex_mode`` has
        toward the driver. Nothing consumes this yet — the AudioSession
        (MOR-562 step 8) and bridge (step 9) will read it.
        """
        try:
            mode = self.audio_duplex_mode
        except Exception:
            return "rx_first"
        if mode == "exclusive":
            return "atomic"
        # "full", "half", and anything unexpected → rx_first (safe default).
        return "rx_first"

    # ------------------------------------------------------------------
    # Connection properties
    # ------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        if self._conn_state != RadioConnectionState.CONNECTED:
            return False
        if self._civ_transport is None:
            return False
        return self._serial_session.connected

    @property
    def control_connected(self) -> bool:
        return self._serial_session.connected

    @property
    def serial_no_reply(self) -> bool:
        return self._serial_link_health.no_reply

    @property
    def serial_link_responding(self) -> bool:
        return self._serial_link_health.responding

    @property
    def serial_reconnects_total(self) -> int:
        """Link-loss episodes since this radio was created."""
        return self._serial_reconnects_total

    def reconnect_attempts(self) -> tuple[ReconnectAttempt, ...]:
        """What each reopen of the serial CI-V port observed (MOR-5664)."""
        log = self._serial_reopen_log
        return log.reconnect_attempts() if log is not None else ()

    def on_reconnect_attempt(
        self, listener: ReconnectAttemptListener
    ) -> Callable[[], None]:
        """Told of each record of :meth:`reconnect_attempts` as it is kept."""
        log = self._serial_reopen_log
        return log.on_reconnect_attempt(listener) if log is not None else (lambda: None)

    def _count_serial_link_episode(self) -> None:
        """Count one link-loss episode (a CONNECTED -> RECONNECTING edge).

        Both link-down paths funnel through here:
        ``_declare_serial_link_down`` and ``soft_reconnect``. Retries
        inside the same episode (already RECONNECTING) and user connects
        from DISCONNECTED do not count.
        """
        if self._conn_state == RadioConnectionState.CONNECTED:
            self._serial_reconnects_total += 1

    @property
    def radio_ready(self) -> bool:
        if not self.connected:
            return False
        if self._civ_recovering or not self._civ_stream_ready:
            return False
        return self._serial_session.ready and self._serial_link_health.responding

    @property
    def connection_identity(self) -> RadioIdentity | None:
        """Typed identity of the radio on the open link (MOR-3071).

        ``None`` while no connect attempt has opened the session (and after
        ``disconnect``); ``status`` is ``checking``/``no_response`` while the
        identity phase owns the open link, and ``connected`` stays false
        until a well-formed identity answer completes the connect.
        """
        return self._connection_identity

    # ------------------------------------------------------------------
    # Connect / disconnect / reconnect
    # ------------------------------------------------------------------

    def _make_session_mechanism(self) -> SessionMechanism:
        """Hand the lifecycle this link's recovery: the port reopen + identity
        gate (MOR-6836), so recovery is single-flight for every serial radio
        on this base.

        Built in ``CoreRadio.__init__``, before ``_serial_session`` exists;
        the mechanism reads the radio only when a recovery runs.
        """
        return _SerialSessionMechanism(self)

    async def connect(self) -> None:
        if self.connected or (
            self._conn_state == RadioConnectionState.CONNECTED
            and self._serial_identity_answered_for_current_link()
            and self._serial_io_available()
        ):
            return
        if self._identity_phase_owns_open_link():
            # MOR-3071: the identity read (or its re-read) already owns
            # the open link — the web power-on path would reopen it (and
            # toggle DTR/RTS) for nothing. Round 5: ONE predicate, shared
            # with the watchdog's guard.
            return
        if self.wake_recovery():
            # MOR-6836: a recovery owns the port under the lifecycle's one
            # recovery slot. A connect beside it would open the port a
            # second time and retire the recovery's link, so this only
            # wakes the owner — it ends the watchdog's retry pause — and
            # returns, as ``CoreRadio.connect`` does on LAN.
            return

        # MOR-3071 round 4: a committed attempt opens a NEW link. The
        # answer recorded for the old link no longer applies, and a live
        # re-read task from an earlier hold must be cancelled before the
        # reopen — it would otherwise wake up on the new transport,
        # where the new gate's read is already the one reader of
        # ``19 00``.
        self._cancel_serial_identity_reread()
        self._serial_identity_answer_epoch = None
        self._serial_identity_hold_reconnect_origin = False
        self._serial_deferred_audio = None
        # MOR-4207: an owner connect opens at the head of the connect order —
        # the profile baud, not the configured one (a hint, tried next) — so
        # a restarted Auto radio locks there rather than to a past fallback
        # or a stale saved rate (MOR-3620).
        self.serial_baud_notice = None
        first_baud = self._serial_connect_bauds()[0]
        if self._retune_serial_link(first_baud):
            self._serial_baudrate = first_baud
        self._conn_state = RadioConnectionState.CONNECTING
        self._civ_stream_ready = False
        self._civ_recovering = False
        self._last_status_error = 0
        self._advance_civ_generation("serial-connect")
        self._invalidate_serial_audio_tree()
        attempt_epoch = self._civ_epoch
        # MOR-3436: per-attempt owner-stop epoch, captured before any
        # await — the audio tail below skips recovery when the owner tore
        # the radio down mid-connect (``disconnect`` moves it on every
        # teardown branch).
        owner_stop_epoch = self._owner_stop_epoch
        try:
            with startup_step("transport-open"):
                await self._serial_session.connect()
        except Exception as exc:
            diagnostic, os_error = serial_open_details(exc)
            message = (
                f"Failed to connect serial session on {self._serial_device}: {exc}"
            )
            if self._civ_epoch == attempt_epoch:
                self._conn_state = RadioConnectionState.DISCONNECTED
                self._civ_stream_ready = False
                self._civ_recovering = False
                self.last_error = f"Failed to connect serial session: {diagnostic}"
                self.serial_open_error = diagnostic
                self.serial_open_os_error = os_error
            failure = ConnectionError(message)
            failure.serial_open_os_error = os_error
            raise failure from exc
        if self._civ_epoch != attempt_epoch:
            return
        self.last_error = None
        self.serial_open_error = None
        self.serial_open_os_error = None
        self._has_connected_once = True

        # A connect() over a runtime whose CI-V worker and RX pump still
        # run (the web power-on route reconnects after a link-down
        # declaration that deliberately leaves them alive) must not leave
        # them bound to the retired generation: the stale pump would
        # consume and drop every answer to the new epoch — the identity
        # read first of all. The same discipline soft_reconnect applies
        # before its reopen; no-ops on a first connect.
        await self._stop_civ_worker()
        await self._stop_civ_rx_pump()

        self._ctrl_transport = self._serial_session.control_transport  # type: ignore[assignment]
        self._civ_transport = self._serial_session.civ_transport  # type: ignore[assignment]
        self._civ_last_waiter_gc_monotonic = time.monotonic()
        self._last_civ_data_received = time.monotonic()
        self._start_civ_rx_pump()
        self._start_civ_data_watchdog()
        self._start_civ_worker()

        # MOR-3071: hold the connect until the radio answers the identity
        # read. The RX pump and CI-V worker above must already run for the
        # read to get its reply, but CONNECTED must not latch before the
        # answer. On silence connect() returns without raising: the link
        # stays open, the re-read task keeps asking, and the web serves in
        # the radio-not-answering state.
        self._serial_identity_gate_running = True
        try:
            with startup_step("identity-probe"):
                identity_answered = await self._gate_serial_identity(sweep_bauds=True)
        except Exception as exc:
            # MOR-3071 round 5: what the gate does not translate itself
            # (a write OSError on an opened-but-wrong port, CI-V runtime
            # errors) follows the session-open failure contract above.
            # MOR-3078: the crashed gate owns no hold — the ``checking``
            # it recorded dies with it, or the web would publish a hold
            # nobody drives forever.
            message = (
                f"Failed to read the radio identity on {self._serial_device}: {exc}"
            )
            if self._civ_epoch == attempt_epoch:
                self._connection_identity = None
                self._serial_identity_hold_reconnect_origin = False
                self._conn_state = RadioConnectionState.DISCONNECTED
                self._civ_stream_ready = False
                self._civ_recovering = False
                self.last_error = message
                self._civ_runtime._notify_change("connection_facts_changed", {})
            raise ConnectionError(message) from exc
        finally:
            if self._civ_epoch == attempt_epoch:
                self._serial_identity_gate_running = False
        # Capture demand before CONNECTED lets the first subscriber start audio.
        # The resident reconnect loop owns its own audio recovery.
        audio_snapshot = None
        if self._auto_recover_audio and asyncio.current_task() is not getattr(
            self, "_reconnect_task", None
        ):
            audio_snapshot = self._audio_runtime.capture_snapshot()
        if identity_answered:
            self._latch_serial_connected()
            if (
                self._managed_tx_composition is not None
                and self._serial_session.ready
                and self._civ_transport is not None
            ):
                await self._arm_managed_tx()
            await self._scope_session_ready()
        await self._recover_serial_audio_after_connect(
            audio_snapshot, owner_stop_epoch, attempt_epoch
        )

    async def soft_disconnect(self) -> None:
        await self.disconnect()

    async def disconnect(self) -> None:
        """Close the link, as one teardown every caller awaits.

        MOR-6836: overlapping calls share the one teardown task, so no
        caller's completion can clear the way for a second teardown while
        the first still runs.  Recovery is not banned while it runs: a
        managed TX release that is still owed — its shutdown already
        started, the web server still accepting this disconnect — must be
        able to get the port back through the watchdog when USB returns,
        and a lost TX OFF is worse than a reopen this teardown then
        closes.  A cancellation of this call never skips the physical
        close either: the teardown runs to the closed port first, then
        the cancel goes on.  It reaches the teardown only where the
        teardown is built to take it and close anyway
        (:class:`_SerialTeardownSteps`), and a second cancellation of the
        caller does not abandon that wait before
        ``SerialSessionDriver.disconnect()`` has run.  ``connect()`` works
        normally afterwards.
        """
        teardown = self._serial_teardown_task
        steps = self._serial_teardown_steps
        if teardown is None or teardown.done() or steps is None:
            steps = _SerialTeardownSteps()
            teardown = asyncio.ensure_future(self._teardown_serial_link(steps))
            self._serial_teardown_task = teardown
            self._serial_teardown_steps = steps
            teardown.add_done_callback(self._serial_link_torn_down)
        try:
            await asyncio.shield(teardown)
        except asyncio.CancelledError:
            # Not a reason to leave the port open: the teardown ends first.
            await self._await_teardown_of_cancelled_disconnect(teardown, steps)
            raise

    @staticmethod
    async def _await_teardown_of_cancelled_disconnect(
        teardown: asyncio.Task[None], steps: _SerialTeardownSteps
    ) -> None:
        """Wait out the teardown of a cancelled ``disconnect()``.

        The caller's cancel is held back everywhere except in the teardown's
        steps that are built to take it and close anyway: once the teardown
        is inside one, the task is cancelled there.  Without that, a pump
        which swallowed its own cancellation held the join — and with it
        the close — for good, and a managed TX release waited on another
        retirement to the end of its budget first.  Everywhere else (the
        watchdog stop, the recovery drain, the audio cleanup, the close
        itself) the teardown runs on untouched, and the caller raises its
        cancel once it has ended.  Further cancellations of the caller are
        absorbed the same way, so the wait only ends with the teardown:
        ``SerialSessionDriver.disconnect()`` has then run.  The teardown's
        own failure is read here, not raised — the caller raises its cancel.
        """
        while not teardown.done():
            step = steps.cancel_step
            if step.done():
                teardown.cancel()
                break
            waiter = asyncio.ensure_future(
                asyncio.wait(
                    {teardown, step}, return_when=asyncio.FIRST_COMPLETED
                )
            )
            while not waiter.done():
                try:
                    await asyncio.shield(waiter)
                except asyncio.CancelledError:
                    if waiter.done() or teardown.done():
                        break
        while not teardown.done():
            try:
                await asyncio.shield(teardown)
            except asyncio.CancelledError:
                if teardown.done():
                    break
            except Exception:
                break
        if teardown.done() and not teardown.cancelled():
            teardown.exception()

    def _serial_link_torn_down(self, teardown: asyncio.Task[None]) -> None:
        """The teardown ended, whatever became of its ``disconnect()`` callers."""
        if not teardown.cancelled():
            # Read its outcome here too: a caller cancelled twice stops
            # awaiting it, and a failure must not surface as an unread one.
            teardown.exception()
        if self._serial_teardown_task is teardown:
            self._serial_teardown_task = None
            self._serial_teardown_steps = None

    async def _teardown_serial_link(self, steps: _SerialTeardownSteps) -> None:
        # The managed TX release takes the caller's cancel and closes anyway:
        # it re-raises that cancel once the body below has run.
        steps.enter()
        async with release_managed_tx_before_retirement(
            self, self._civ_transport, eligible=self._serial_io_available()
        ):
            steps.leave()
            self._invalidate_serial_audio_tree()
            if self._conn_state != RadioConnectionState.CONNECTED:
                self._advance_civ_generation("serial-disconnect")
            self.serial_open_error = None
            self.serial_open_os_error = None
            # MOR-3436: move the owner-stop counter on EVERY teardown branch.
            # The two early returns below never reach ``CoreRadio.disconnect``
            # (which increments it itself), and the connect/soft_reconnect
            # audio tails read it to skip recovery against a torn-down radio.
            self._owner_stop_epoch += 1
            self.serial_baud_notice = None
            # Always stop watchdog first to avoid orphan retry loops on failed reconnects.
            self._cancel_serial_identity_reread()
            self._connection_identity = None
            self._serial_identity_gate_running = False
            self._serial_identity_answer_epoch = None
            self._serial_identity_hold_reconnect_origin = False
            self._serial_deferred_audio = None
            self._civ_runtime._notify_change("connection_facts_changed", {})
            await self._stop_civ_data_watchdog()
            # MOR-6836: a recovery is shared, and stopping the watchdog does
            # not stop it — the watchdog only joined it, and a command
            # waiter's kick is not stopped here at all. End the run and wait
            # until it has unwound, before the port is torn down: a run still
            # waiting for the port to open would install its writer after
            # this teardown, and its retired-attempt epoch check throws that
            # writer away without closing it.  A recovery that starts
            # after this drain is admitted (see ``disconnect()``: a still
            # owed TX release may need the restored port); the teardown's
            # own session close below is what ends the link afterwards.
            await self._session_lifecycle.stop_recovery()
            await self._stop_serial_audio_driver()
            if self._conn_state != RadioConnectionState.CONNECTED:
                await self._stop_civ_worker()
                # The pump join takes the caller's cancel and closes anyway
                # (MOR-2081): cancelled here, ``stop_pump`` gives up waiting
                # for a pump that swallowed its own cancellation.
                steps.enter()
                try:
                    pump_cancelled = await self._civ_runtime.defer_pump_cancellation(
                        self._stop_civ_rx_pump()
                    )
                finally:
                    steps.leave()
                await self._serial_session.disconnect()
                self._ctrl_transport = self._serial_session.control_transport  # type: ignore[assignment]
                self._civ_transport = None
                self._conn_state = RadioConnectionState.DISCONNECTED
                self._civ_stream_ready = False
                self._civ_recovering = False
                self._serial_link_health.end_session()
                if pump_cancelled:
                    raise asyncio.CancelledError
                return
            # The LAN-style close runs as one shielded step: a cancel landing
            # in its audio or token awaits would cut it short and leave its
            # state half-written; it ends, then the caller's cancel goes on.
            pump_cancelled = await self._civ_runtime.defer_pump_cancellation(
                super().disconnect()
            )
            await self._serial_session.disconnect()
            self._ctrl_transport = self._serial_session.control_transport  # type: ignore[assignment]
            self._serial_link_health.end_session()
            if pump_cancelled:
                raise asyncio.CancelledError

    def _serial_link_needs_no_recovery(self) -> bool:
        """Whether a recovery call has nothing to do on this link right now.

        A ready link whose identity gate answered on this CI-V generation
        is already recovered (MOR-3071 round 4: a ready session without an
        answer — an abandoned hold, a crashed gate — must fall through and
        re-gate).  A link the identity phase owns — its gate or re-read is
        asking ``19 00`` on the open, ready stream — keeps it (MOR-3064
        single-flight ownership): a duplicate recovery here (the CI-V
        recovery kick in ``_civ_rx._wait_for_civ_transport_recovery``, the
        web ``/api/v1/radio/connect`` route) would retire the in-flight
        gate's CI-V generation and reopen the port: its pending read dies
        as silence, the epoch fence discards the reply, and the retired
        gate's tail leaves a hold nobody drives (the MOR-3078 Linux quick
        failure).  A real replacement — a link that stopped being ready,
        ``disconnect`` — does not own it and recovers as before.
        """
        return (
            self._serial_session.ready
            and self._civ_transport is not None
            and self._serial_identity_answered_for_current_link()
        ) or self._identity_phase_owns_open_link()

    async def soft_reconnect(self) -> None:
        """Recover the link: one port reopen + identity gate, one at a time.

        MOR-6836: the reopen + gate is the session lifecycle's recovery
        mechanism and runs under the one recovery slot
        ``CoreRadioSessionLifecycle`` owns.  Every caller — the serial
        watchdog, a command waiter's fast reconnect
        (``_civ_rx._wait_for_civ_transport_recovery``), a direct one —
        that finds a recovery in flight joins it and gets its outcome; the
        port is opened once per recovery.  Before, each caller reopened on
        its own and retired the other's link: a vanished-and-returned USB
        port was opened six times in half a second.  A caller that finds a
        recovery in flight joins it and gets its outcome, that recovery's
        identity gate included; a link that needs no recovery at all
        answers at once rather than wait for a run it has no business with
        (``connect()``'s own gate, a re-read task).  One call is still one
        attempt that raises the attempt's own error: the watchdog owns the
        retry cadence and never gives up.  A teardown in progress
        (``disconnect``) does not refuse a caller either: while a managed
        TX shutdown still owes its release, this recovery is how the
        watchdog gets the port back for the TX OFF.
        """
        if (
            not self._session_lifecycle.recovery_in_flight()
            and self._serial_link_needs_no_recovery()
        ):
            return
        await self._session_lifecycle.soft_reconnect_once()

    async def _serial_reopen_once(self) -> None:
        """One recovery attempt: reopen the port, then run the identity gate.

        The lifecycle's mechanism (``_SerialSessionMechanism``): the only
        place recovery reopens the port, and it runs only under the
        lifecycle's recovery slot.  Raises the attempt's own error; whoever
        called for the recovery owns the retries.
        """
        if self._serial_link_needs_no_recovery():
            return

        # MOR-3436: per-attempt owner-stop epoch, captured before the
        # first await, for the audio tail at this reconnect's completion.
        owner_stop_epoch = self._owner_stop_epoch
        if self._managed_tx_composition is not None:
            await self._park_managed_tx()
        self._count_serial_link_episode()
        self.serial_baud_notice = None
        self._conn_state = RadioConnectionState.RECONNECTING
        self._civ_stream_ready = False
        self._civ_recovering = True
        # MOR-3071 round 4: same discipline as connect() — the new link
        # starts with no recorded answer and no old re-read task that
        # could read on the new transport.
        self._cancel_serial_identity_reread()
        self._serial_identity_answer_epoch = None
        self._serial_identity_hold_reconnect_origin = True
        self._serial_deferred_audio = None
        self._advance_civ_generation("serial-soft-reconnect")
        self._invalidate_serial_audio_tree()
        # MOR-3064: the generation this attempt committed to. A gate or
        # open that comes back retired (a ``disconnect`` or teardown ran
        # underneath this attempt) owns no state to write — the tails
        # below check against it.
        attempt_epoch = self._civ_epoch
        await self._stop_civ_worker()
        await self._stop_civ_rx_pump()
        await self._serial_session.disconnect()
        await self._maybe_rediscover_serial_device()

        try:
            await self._serial_session.connect()
        except Exception as exc:
            # Keep recovery state so watchdog can continue retries.
            # MOR-3064: a retired attempt (its generation was replaced
            # underneath it) writes no state — whoever replaced the link
            # owns the connection state now.
            diagnostic, os_error = serial_open_details(exc)
            message = (
                f"Failed to reconnect serial session on {self._serial_device}: {exc}"
            )
            if self._civ_epoch == attempt_epoch:
                self._conn_state = RadioConnectionState.RECONNECTING
                self._civ_stream_ready = False
                self._civ_recovering = True
                self.last_error = f"Failed to reconnect serial session: {diagnostic}"
                self.serial_open_error = diagnostic
                self.serial_open_os_error = os_error
            failure = ConnectionError(message)
            failure.serial_open_os_error = os_error
            raise failure from exc
        if self._civ_epoch != attempt_epoch:
            return
        self.last_error = None
        self.serial_open_error = None
        self.serial_open_os_error = None
        self._has_connected_once = True

        self._ctrl_transport = self._serial_session.control_transport  # type: ignore[assignment]
        self._civ_transport = self._serial_session.civ_transport  # type: ignore[assignment]
        self._civ_last_waiter_gc_monotonic = time.monotonic()
        self._last_civ_data_received = time.monotonic()
        self._start_civ_rx_pump()
        self._start_civ_worker()

        # MOR-3071: same identity gate as connect() — a replugged radio must
        # answer before CONNECTED latches again. On silence the re-read task
        # takes over the open link; the state stays CONNECTING (not
        # RECONNECTING) so the watchdog's ready-branch cannot latch
        # CONNECTED without an identity.
        self._serial_identity_gate_running = True
        try:
            identity_answered = await self._gate_serial_identity()
        except Exception as exc:
            # MOR-3071 round 5: same contract as the reconnect-open
            # failure above — keep the state the watchdog retries from.
            # MOR-3078: same crash contract as connect() — the checking
            # the gate recorded dies with it.
            # MOR-3064: a retired gate writes no state — the attempt
            # that still owns the current generation does.
            message = (
                f"Failed to read the radio identity on {self._serial_device}: {exc}"
            )
            if (
                self._civ_epoch == attempt_epoch
                and self._owner_stop_epoch == owner_stop_epoch
            ):
                self._connection_identity = None
                self._serial_identity_hold_reconnect_origin = False
                self._conn_state = RadioConnectionState.RECONNECTING
                self._civ_stream_ready = False
                self._civ_recovering = True
                self.last_error = message
                self._civ_runtime._notify_change("connection_facts_changed", {})
            raise ConnectionError(message) from exc
        finally:
            if self._civ_epoch == attempt_epoch:
                self._serial_identity_gate_running = False
        if (
            self._civ_epoch != attempt_epoch
            or self._owner_stop_epoch != owner_stop_epoch
        ):
            return
        audio_snapshot = (
            self._audio_runtime.capture_snapshot() if self._auto_recover_audio else None
        )
        if not identity_answered:
            self._conn_state = RadioConnectionState.CONNECTING
            await self._recover_serial_audio_after_connect(
                audio_snapshot, owner_stop_epoch, attempt_epoch
            )
            return
        self._latch_serial_connected()
        # MOR-1440 review round 2 (B1 item 2): this is the RECONNECTING ->
        # CONNECTED transition. Re-baseline the link-death detector here,
        # explicitly, rather than waiting for the next watchdog tick's
        # transport-identity check to notice: any CI-V command timeouts
        # banked while the evidence check was short-circuited during
        # RECONNECTING (see ``_serial_civ_watchdog_loop``) must not be
        # credited against the link that just recovered.
        self._civ_watchdog_rebaseline()
        if (
            self._managed_tx_composition is not None
            and self._serial_session.ready
            and self._civ_transport is not None
        ):
            await self.rearm_managed_tx()
        await self._scope_session_ready()
        if self._on_reconnect is not None:
            try:
                self._on_reconnect()
            except Exception:
                logger.debug(
                    "serial soft_reconnect: _on_reconnect callback failed",
                    exc_info=True,
                )
        # MOR-3436: the backend's own reconnect path re-establishes the
        # session audio demand that survived the link-down teardown (the
        # watchdog's ``_declare_serial_link_down`` stopped the driver).
        await self._recover_serial_audio_after_connect(
            audio_snapshot, owner_stop_epoch, attempt_epoch
        )

    def start_reconnect_recovery(self) -> None:
        """Keep retrying the port after :meth:`connect` failed to open it.

        Enters the state the serial watchdog recovers from — ``RECONNECTING``
        with the watchdog running — so its ``soft_reconnect`` retries the
        port with the existing backoff; :meth:`disconnect` stops it.
        ``connect`` never starts this itself; the web/station session in
        ``cli: _ManagedTxRadioSession`` does (MOR-2876).
        """
        self._conn_state = RadioConnectionState.RECONNECTING
        self._civ_stream_ready = False
        self._civ_recovering = True
        self._start_civ_data_watchdog()

    # ------------------------------------------------------------------
    # Connect-time identity gate (MOR-3071)
    # ------------------------------------------------------------------

    def _identity_hold_status_active(self) -> bool:
        identity = self._connection_identity
        return identity is not None and identity.status in (
            RadioIdentityStatus.CHECKING,
            RadioIdentityStatus.NO_RESPONSE,
            RadioIdentityStatus.IDENTITY_MISMATCH,
        )

    def _serial_io_available(self) -> bool:
        link = self._serial_civ_link
        if link is None:
            return self._serial_session.ready
        return bool(getattr(link, "io_available", self._serial_session.ready))

    def _identity_phase_owns_open_link(self) -> bool:
        """Whether an active identity phase owns the open stream."""
        return (
            self._identity_hold_status_active()
            and self._serial_io_available()
            and not self._serial_link_health.io_failed
            and self._serial_identity_hold_has_owner()
        )

    def _serial_identity_hold_has_owner(self) -> bool:
        """Whether a gate or re-read task actively drives the identity hold.

        MOR-3071 round 4: ``checking``/``no_response`` alone must not
        block recovery — a gate that crashed mid-read or an abandoned
        hold leaves the status behind with nobody driving it. The hold
        owns the open link only while its gate is awaiting an answer or
        its re-read task is alive.
        """
        if self._serial_identity_gate_running:
            return True
        task = self._serial_identity_reread_task
        return task is not None and not task.done()

    def _serial_identity_answered_for_current_link(self) -> bool:
        """Whether the identity gate answered for the CURRENT link.

        MOR-3071 round 4 invariant: the answer is recorded with the CI-V
        generation it was answered at (``_civ_epoch``, set in
        ``_latch_serial_connected`` — reusing the same generation
        mechanism as ``_advance_civ_generation``/``_managed_tx_armed_epoch``),
        and every new link — a connect attempt or a soft_reconnect —
        advances the generation before its gate runs. The session driver
        itself is fixed per radio instance and installs a brand-new
        transport on every connect, each such swap advancing the
        generation, so an answer can never be credited to a transport it
        was not recorded on — no matter which path swapped the link.
        """
        epoch = self._serial_identity_answer_epoch
        return epoch is not None and epoch == self._civ_epoch

    def _power_on_allowed_in_no_response(self) -> bool:
        """Allow POWER ON while a no-response identity hold owns the stream."""
        identity = self._connection_identity
        return (
            identity is not None
            and identity.status is RadioIdentityStatus.NO_RESPONSE
            and self._identity_phase_owns_open_link()
        )

    async def set_powerstat(self, on: bool) -> None:
        """Power on/off with the MOR-3071 ``no_response`` POWER ON allowance.

        POWER ON in ``no_response`` goes out on the open link through the
        direct request-tracker path: ``_send_civ_raw`` would enter
        ``_wait_for_civ_transport_recovery`` (``_connected`` is false while
        the connect is held) and kick a fast ``soft_reconnect`` — a port
        reopen that toggles DTR/RTS and that this phase must never do. The
        frame goes out behind the MOR-4964 baud-keyed FE wake run in one
        contiguous write, and the hold then tracks the wake (waking until
        the radio answers, a visible failure past the bound) while the
        re-read task picks the radio up once it boots.
        """
        if on and self._power_on_allowed_in_no_response():
            civ = self._commands.power_on(to_addr=self._radio_addr)
            # MOR-4964: one shared serial mechanism for all CI-V radios —
            # the wake run for the link's baud rate, then the power-on
            # frame, in a single write. An identity read from the re-read
            # task slipping between the run and the frame would leave the
            # sleeping radio with nothing to lock onto. (The tracker parses
            # the leading FEs as an unknown command, which is benign here:
            # NAKs still settle on the oldest sent entry whatever its key,
            # and a silent radio sends no echo to match.)
            wake = (
                b"\xfe" * icom_civ_wake_preamble_fe_count(self._serial_baudrate) + civ
            )
            try:
                await self._execute_civ_raw(wake, wait_response=False)
            except OSError as exc:
                # MOR-3078: a dead writer (the unplugged-cable shape,
                # where ``connected``/``ready`` linger while writes fail)
                # follows the gate's own contract — rigplane's
                # ConnectionError with the OSError as its cause.
                self.last_error = (
                    f"POWER ON could not be sent on {self._serial_device}: {exc}"
                )
                raise ConnectionError(self.last_error) from exc
            self._note_serial_wake_started()
            return
        await super().set_powerstat(on)

    def _serial_waking_message(self) -> str:
        """The hold's waking sentence while a sent power-on is pending."""
        return (
            f"Power-on sent to the {self.model} on {self._serial_device}; "
            "waiting for the radio to wake up and answer."
        )

    def _note_serial_wake_started(self) -> None:
        """Mark the hold waking after a power-on write (MOR-4964).

        Arms the wake bound on the existing clock seam and reports the
        waking state through the existing contract — ``last_error`` (what
        the UI already shows as ``radioHealth.lastError``) beside the
        unchanged ``no_response`` identity status. Restarts the re-read
        cadence so the first identity poll after the write goes out
        promptly instead of up to one steady interval later.
        """
        self._cancel_serial_identity_reread()
        self._start_serial_identity_reread()
        self._serial_wake_failed = False
        self._serial_wake_deadline_monotonic = (
            self._civ_silence_time_source() + self._SERIAL_WAKE_TIMEOUT_S
        )
        self.last_error = self._serial_waking_message()
        self._civ_runtime._notify_change("connection_facts_changed", {})

    def _serial_wake_failure_message(self) -> str:
        """The hold's visible failure sentence once the wake bound passes."""
        return (
            f"The {self.model} on {self._serial_device} did not wake up: "
            f"power-on was sent, but the radio never answered within "
            f"{self._SERIAL_WAKE_TIMEOUT_S:g} s. Check that the radio "
            "allows power-on by CI-V and that the CI-V address and the "
            "USB cable are right."
        )

    def _refresh_serial_wake_state(self) -> None:
        """Fold a silent identity poll into the pending wake (MOR-4964).

        Runs in the re-read loop after a poll with no answer. Before the
        bound the hold keeps reporting waking; past the bound it reports,
        visibly, that the radio did not wake. Both sentences are
        re-asserted on every silent poll — the poll's generic no-answer
        record would otherwise overwrite them — but only the transitions
        (the power-on announcement, the bound expiry) notify, so the bus
        is not spammed once per poll.

        A poll that answered with another radio's identity is not silent:
        the mismatch sentence owns ``last_error`` and the wake is over
        (something on this port heard us), so this leaves the message
        alone and retires the pending wake instead (MOR-4964 round 2).
        """
        if (
            self._connection_identity is not None
            and self._connection_identity.status
            is RadioIdentityStatus.IDENTITY_MISMATCH
        ):
            self._serial_wake_deadline_monotonic = None
            self._serial_wake_failed = False
            return
        if self._serial_wake_failed:
            self.last_error = self._serial_wake_failure_message()
            return
        deadline = self._serial_wake_deadline_monotonic
        if deadline is None:
            return
        if self._civ_silence_time_source() >= deadline:
            self._serial_wake_failed = True
            self._serial_wake_deadline_monotonic = None
            self.last_error = self._serial_wake_failure_message()
            self._civ_runtime._notify_change("connection_facts_changed", {})
        else:
            self.last_error = self._serial_waking_message()

    async def _read_serial_identity_payload(self) -> bytes | None:
        """Send the profile's ``get_transceiver_id`` read; ``None`` = silence.

        Runs on the direct request-tracker path (``_execute_civ_raw``), not
        ``_send_civ_raw``: the latter's recovery wait would soft_reconnect
        and reopen the port while CONNECTED is deliberately not latched.
        The answer window is the existing CI-V answer timeout
        (``_civ_get_timeout``). Returns ``b""`` when the profile declares
        no identity read (connects as today, MOR-3064 part 4), the raw
        payload bytes after the ``19 00`` echo when the addressed radio
        answers, and ``None`` when nothing answered.
        """
        self._serial_identity_read_refused = False
        builder = getattr(self._commands, "get_transceiver_id", None)
        if not callable(builder):
            return b""
        try:
            request = builder(to_addr=self._radio_addr)
        except CommandError:
            # This profile's command map declares no identity read
            # (shipped Icom profiles all do): connects as today.
            return b""
        try:
            resp = await self._execute_civ_raw(request, wait_response=True)
        except CommandRejectedError:
            self._serial_identity_read_refused = True  # heard, not silent
            return None
        except (RigplaneTimeoutError, asyncio.TimeoutError):
            # ``_execute_civ_raw`` raises rigplane's TimeoutError (not
            # asyncio's) when the answer window runs out — both are caught
            # so a silent link reads as silence, never as a connect crash.
            # A refused 19 00 read counts as no answer the same way: a
            # ``CommandRejectedError`` escaping here would become "Failed
            # to read the radio identity" out of ``connect`` and abandon
            # the hold in ``_serial_identity_reread_loop`` (its edge
            # catches only ``Exception``), handing the link to the
            # watchdog's port reopen.
            return None
        except ConnectionError:
            return None
        if resp is None:
            return None
        # Only a well-formed reply from the addressed radio counts: the
        # request tracker keys the answer to our own ``19 00`` request, and
        # the source address must be the configured CI-V address (never
        # compared the other way — the payload is not the address).
        if resp.from_addr != self._radio_addr or not resp.data:
            return None
        return resp.data

    def _record_serial_identity_payload(self, payload: bytes | None) -> bool:
        """Compare this link's native ID with the selected profile only."""
        previous_identity = self._connection_identity
        answered_id = payload.hex().upper() if payload else None
        expected_ids = self._profile.expected_identity_ids
        if payload is None or (expected_ids and not answered_id):
            status = RadioIdentityStatus.NO_RESPONSE
        elif not expected_ids:
            status = RadioIdentityStatus.UNVERIFIED
        elif answered_id in expected_ids:
            status = RadioIdentityStatus.VERIFIED
        else:
            status = RadioIdentityStatus.IDENTITY_MISMATCH
        self._connection_identity = RadioIdentity(
            status=status,
            expected_model=self.model,
            answered_model=self.model
            if status is RadioIdentityStatus.VERIFIED
            else None,
            answered_id=answered_id,
        )
        if status is RadioIdentityStatus.IDENTITY_MISMATCH:
            self.last_error = (
                f"The radio on {self._serial_device} does not match "
                f"the selected {self.model} profile."
            )
        elif status is RadioIdentityStatus.NO_RESPONSE:
            self.last_error = self._serial_no_answer_message()
        else:
            self.last_error = None
        if self._connection_identity != previous_identity:
            self._civ_runtime._notify_change("connection_facts_changed", {})
        return status in (RadioIdentityStatus.VERIFIED, RadioIdentityStatus.UNVERIFIED)

    def _serial_connect_bauds(self) -> tuple[int, ...]:
        """This radio's connect order: profile baud, configured baud, the rest."""
        from .discovery import serial_connect_baud_rates

        return serial_connect_baud_rates(
            "civ", self._profile.default_baud, self._serial_configured_baudrate
        )

    def _retune_serial_link(self, baud: int) -> bool:
        """Retune the open link; False for links that cannot (bespoke doubles)."""
        retune = getattr(self._serial_civ_link, "set_baudrate", None)
        return bool(retune(baud)) if callable(retune) else False

    def _serial_no_answer_message(self) -> str:
        """Plain-words "no answer" text naming the likely causes (MOR-3620)."""
        bauds = ", ".join(str(b) for b in self._serial_bauds_tried)
        return (
            f"No answer from the radio on {self._serial_device} "
            f"({self.model} profile, {bauds} baud). Likely causes: the radio "
            "is switched off or unplugged, another radio is on this port, "
            "another program connected to the radio first at a different "
            "speed (CI-V USB Baud Rate = Auto keeps the first speed until "
            "the radio is restarted), or the radio's CI-V USB Baud Rate is "
            "fixed at a speed this profile does not use. If the port is "
            "listed but the radio never answers — especially after it "
            "worked before — suspect the USB cable: RF on the cable can "
            "silence the radio's USB (a ferrite on the cable and routing it "
            "away from the antenna feedline help), or restart the radio. "
            "Restart the radio and connect rigplane to it first, or set "
            "CI-V USB Baud Rate to Auto or 115200 in its CI-V menu."
        )

    def _serial_baud_found_notice(self, found: int) -> str:
        """Note for a radio that answered at *found*, not the configured baud."""
        text = (
            f"The radio answered at {found} baud, not the configured "
            f"{self._serial_configured_baudrate}; connected at {found}. Use "
            f"{found} baud for this radio."
        )
        if found < _SERIAL_SCOPE_MIN_BAUD:
            text += " " + self._low_baud_scope_hint()
        return text

    def _low_baud_scope_hint(self) -> str:
        if self._allow_low_baud_scope:
            return (
                f"The scope needs {_SERIAL_SCOPE_MIN_BAUD} baud; the low-baud "
                "override is on, so it is attempted at this speed but may "
                "time out."
            )
        return low_baud_scope_guidance()

    async def _sweep_serial_baud(
        self, epoch: int, owner_stop_epoch: int
    ) -> bytes | None:
        """Retry the identity read at the rest of the connect order, once each.

        MOR-3620: an Icom radio on ``CI-V USB Baud Rate = Auto`` keeps the
        speed of the first host that talks to it, so silence at the current
        baud is often the radio answering at another one. Runs on the open
        link (the port is retuned in place, never reopened), reads only
        ``19 00`` and stops at the first answer, keeping that baud. The order
        is :meth:`_serial_connect_bauds` (MOR-4207): the configured baud
        right after the profile baud the link opened at. Without
        an answer — also on cancellation or an error — the starting baud is
        put back unless the port refuses the return (then it stays where it
        is and warns), unless the attempt was retired meanwhile (its link then
        belongs to the successor). Returns the answered payload, or ``None``.
        """
        from .discovery import sweep_serial_bauds

        def retired() -> bool:
            return (
                epoch != self._civ_epoch or owner_stop_epoch != self._owner_stop_epoch
            )

        link = self._serial_civ_link
        if (
            link is None
            or retired()
            or not callable(getattr(link, "set_baudrate", None))
        ):
            return None
        start = self._serial_baudrate
        payload: bytes | None = None

        async def heard_at(baud: int) -> bool:
            nonlocal payload
            self._serial_baudrate = baud
            self._serial_bauds_tried += (baud,)
            payload = await self._read_serial_identity_payload()
            # A retired attempt stops here too; a NAK keeps this baud for the
            # hold (heard, not silent).
            return (
                retired() or payload is not None or self._serial_identity_read_refused
            )

        try:
            await sweep_serial_bauds(
                self._serial_connect_bauds(),
                start=start,
                retune=self._retune_serial_link,
                heard_at=heard_at,
                usable=lambda: (
                    not retired()
                    and self._serial_io_available()
                    and not self._serial_link_health.io_failed
                ),
            )
            return None if retired() else payload
        finally:
            if (
                payload is None
                and not self._serial_identity_read_refused
                and self._serial_baudrate != start
                and not retired()
            ):
                if self._retune_serial_link(start):
                    self._serial_baudrate = start
                else:
                    logger.warning(
                        "rigplane (%s): %s refused going back to %d baud; "
                        "staying at %d",
                        self.model,
                        self._serial_device,
                        start,
                        self._serial_baudrate,
                    )

    async def _gate_serial_identity(self, *, sweep_bauds: bool = False) -> bool:
        """Run the identity read gate; True when the connect may proceed.

        Resets the identity to ``checking``, sends the read once, and on a
        well-formed answer compares the native ID with profile metadata;
        profiles without expected IDs remain ``unverified``. The CI-V
        address is not compared — it is user-settable.
        On silence or mismatch leaves the link open with a
        plain ``last_error`` sentence, hands the link to the background
        re-read task, and returns False — CONNECTED must not latch.
        """
        self.serial_baud_notice = None
        self._serial_bauds_tried = (self._serial_baudrate,)
        self._connection_identity = RadioIdentity(
            status=RadioIdentityStatus.CHECKING,
            expected_model=self.model,
        )
        self._civ_runtime._notify_change("connection_facts_changed", {})
        probe_identity = self._connection_identity
        epoch = self._civ_epoch
        owner_stop_epoch = self._owner_stop_epoch
        payload = await self._read_serial_identity_payload()
        if payload is None and sweep_bauds and not self._serial_identity_read_refused:
            payload = await self._sweep_serial_baud(epoch, owner_stop_epoch)
        if epoch != self._civ_epoch or owner_stop_epoch != self._owner_stop_epoch:
            if self._connection_identity is probe_identity:
                self._connection_identity = None
                self._civ_runtime._notify_change("connection_facts_changed", {})
            return False
        if self._record_serial_identity_payload(payload):
            return True
        # MOR-6836: why the link went silent, as numbers and booleans only —
        # the CI-V generation the gate read on, the one the RX pump was
        # started on (a pump older than the link drops every answer, which
        # is exactly a silent hold; -1: no pump was started), and whether
        # the port's own I/O failed.
        pump_generation = self._civ_runtime._pump_source_generation
        if pump_generation is None:
            pump_generation = -1
        logger.warning(
            "rigplane (%s): identity not accepted on %s "
            "(%d baud); holding the connect — the re-read task keeps "
            "asking on the open link (civ_gen=%d pump_gen=%d io_failed=%s)",
            self.model,
            self._serial_device,
            self._serial_baudrate,
            self._civ_epoch,
            pump_generation,
            self._serial_link_health.io_failed,
        )
        self._start_serial_identity_reread()
        return False

    def _latch_serial_connected(self) -> None:
        """Latch CONNECTED after the identity gate passed (MOR-3071).

        The same tail ``connect`` always ran, plus the reset of the MOR-1440
        link-down evidence: identity-read timeouts banked while the connect
        was held must not count against the link once CONNECTED latches.
        Round 4 also records the CI-V generation the answer belongs to —
        the one fact every later CONNECTED transition checks against.
        """
        self._cancel_serial_identity_reread()
        self._serial_identity_answer_epoch = self._civ_epoch
        self._conn_state = RadioConnectionState.CONNECTED
        self._civ_stream_ready = self._serial_session.ready
        self._civ_recovering = not self._civ_stream_ready
        self._capture_serial_identity()
        self._civ_watchdog_rebaseline()
        if self._serial_baudrate != self._serial_configured_baudrate:
            self.serial_baud_notice = self._serial_baud_found_notice(
                self._serial_baudrate
            )
            logger.warning("rigplane (%s): %s", self.model, self.serial_baud_notice)
        logger.info(
            "Connected to %s over serial (%s @ %d baud)",
            self.model,
            self._serial_device,
            self._serial_baudrate,
        )

    def _start_serial_identity_reread(self) -> None:
        """Start the background identity re-read unless one already runs."""
        task = self._serial_identity_reread_task
        if task is not None and not task.done():
            return
        self._serial_identity_reread_task = asyncio.create_task(
            self._serial_identity_reread_loop(),
            name="serial-identity-reread",
        )

    def _cancel_serial_identity_reread(self) -> None:
        task = self._serial_identity_reread_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        self._serial_identity_reread_task = None
        # MOR-4964: every retirement of the hold's live poll — a latch, a
        # disconnect, a fresh attempt, the wake restart — also retires the
        # pending wake beside it.
        self._serial_wake_deadline_monotonic = None
        self._serial_wake_failed = False

    def _abandon_serial_identity_hold(
        self, reason: str, *, exc: BaseException | None = None
    ) -> None:
        """Leave an identity hold whose link died (MOR-3071 round 2).

        ``SerialCivLink`` keeps ``connected`` set on a dead link, so the
        hold would never trigger MOR-1440 detection (CONNECTED-only) or
        ``soft_reconnect``; drop it into the watchdog's recovery state.

        Round 4: the recorded identity answer dies with the hold — the
        recovery link must re-answer before anything latches again. The
        identity itself stays ``None`` (not the last hold status): the
        hold's link is gone, ``last_error`` below carries the story of
        what happened, and the watchdog's very next ``soft_reconnect``
        re-runs the gate, which restores ``checking`` and then the real
        status within one recovery cycle. A kept ``checking``/
        ``no_response`` would instead describe a hold nobody drives
        (its re-read task is cancelled below) — the round-2 null
        semantics, now stated explicitly.
        """
        self._cancel_serial_identity_reread()
        self._connection_identity = None
        self._serial_identity_answer_epoch = None
        self._serial_identity_hold_reconnect_origin = False
        self._serial_deferred_audio = None
        self._conn_state = RadioConnectionState.RECONNECTING
        self._civ_stream_ready = False
        self._civ_recovering = True
        self.last_error = (
            f"The serial link on {self._serial_device} failed while waiting "
            f"for the {self.model} identity answer; reconnecting."
        )
        self._civ_runtime._notify_change("connection_facts_changed", {})
        logger.warning(
            "rigplane (%s): abandoning the identity hold on %s: %s",
            self.model,
            self._serial_device,
            reason,
            exc_info=exc,
        )

    async def _serial_identity_reread_loop(self) -> None:
        """Re-read ``19 00`` on the open link until the radio answers.

        Backoff 1, 2, 4 and 8 s, then every 15 s. Never reopens the port —
        every serial open toggles DTR/RTS (``core/serial_open.py``) — and
        leaves the loop to ``_latch_serial_connected`` as soon as the
        identity phase stops owning the link (answer, disconnect, or a
        link that died mid-hold — MOR-3071 round 2 hands the link to the
        watchdog's recovery instead).
        """
        attempts = 0
        try:
            while True:
                backoff = self._SERIAL_IDENTITY_REREAD_BACKOFF_S
                delay = (
                    backoff[attempts]
                    if attempts < len(backoff)
                    else self._SERIAL_IDENTITY_REREAD_STEADY_S
                )
                attempts += 1
                await asyncio.sleep(delay)
                if not self._identity_phase_owns_open_link():
                    if self._identity_hold_status_active():
                        # Still in the hold, but the link died under it:
                        # hand it to the watchdog's recovery (round 2).
                        self._abandon_serial_identity_hold(
                            "the serial link stopped being ready"
                        )
                    return
                epoch = self._civ_epoch
                payload = await self._read_serial_identity_payload()
                if epoch != self._civ_epoch:
                    return
                if not self._identity_phase_owns_open_link():
                    if self._identity_hold_status_active():
                        self._abandon_serial_identity_hold(
                            "the serial link stopped being ready during the identity read"
                        )
                    return
                if not self._record_serial_identity_payload(payload):
                    self._refresh_serial_wake_state()
                    continue
                self.last_error = None
                # MOR-3078: consume the origin once, before anything can
                # observe it again — exactly one tail may run for this
                # hold, whichever path completed it.
                reconnect_origin = self._serial_identity_hold_reconnect_origin
                self._serial_identity_hold_reconnect_origin = False
                self._latch_serial_connected()
                if reconnect_origin:
                    # MOR-3078: the hold was entered by soft_reconnect,
                    # which parked managed TX and owes its success tail.
                    # ``rearm_managed_tx`` never propagates failures, so
                    # the latch cannot be undone by a re-arm problem; the
                    # callback is isolated exactly as soft_reconnect's
                    # own tail isolates it.
                    if (
                        self._managed_tx_composition is not None
                        and self._serial_session.ready
                        and self._civ_transport is not None
                    ):
                        await self.rearm_managed_tx()
                    if self._on_reconnect is not None:
                        try:
                            self._on_reconnect()
                        except Exception:
                            logger.debug(
                                "serial identity re-read: _on_reconnect "
                                "callback failed",
                                exc_info=True,
                            )
                elif (
                    self._managed_tx_composition is not None
                    and self._serial_session.ready
                    and self._civ_transport is not None
                ):
                    try:
                        await self._arm_managed_tx()
                    except Exception:
                        # MOR-3071 round 4: ``connect()`` lets an
                        # ``_arm_managed_tx`` failure propagate to its
                        # caller only AFTER the latch — CONNECTED, the
                        # stream flags and the identity survive it. The
                        # re-read has no caller to raise to: the same
                        # failure is logged with its traceback and the
                        # latch stands (the link has already answered).
                        logger.error(
                            "rigplane (%s): managed TX arming failed after "
                            "the identity answer on %s; the connection "
                            "stays up",
                            self.model,
                            self._serial_device,
                            exc_info=True,
                        )
                await self._scope_session_ready()
                # MOR-3436: the hold completed — run the audio recovery a
                # connect/soft_reconnect deferred here, once, if the link
                # and the owner are unchanged.
                await self._run_serial_deferred_audio()
                return
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            # An OSError from a dead writer (or any other non-cancel
            # error, ``_arm_managed_tx`` above included) must not kill
            # the re-read with an unretrieved task exception — hand the
            # link to the watchdog's recovery, which reopens and re-gates.
            self._abandon_serial_identity_hold(
                f"the identity re-read failed: {exc}", exc=exc
            )

    # ------------------------------------------------------------------
    # Audio tail of a completed (re)connect (MOR-3436)
    # ------------------------------------------------------------------

    async def _recover_serial_audio_after_connect(
        self, snapshot: _AudioSnapshot | None, owner_stop_epoch: int, attempt_epoch: int
    ) -> None:
        """Re-establish audio demand an owner teardown left held (MOR-3436).

        ``disconnect()`` stops the USB audio driver while ``AudioSession``
        demand survives it, and before this tail neither ``connect()`` nor
        ``soft_reconnect()`` re-armed it. Runs the same recovery the LAN
        tail of ``CoreRadio.connect`` runs — ``_audio_runtime.recover``
        with a live-demand snapshot, which reports through
        ``on_audio_recovery`` — and, when the identity hold owns the open
        link, defers it to the hold's completion exactly like
        ``CoreRadio._recover_audio_after_connect``: recovering into the
        hold would run ``start_rx`` into ``_check_connected``'s hold
        refusal and report FAILED. Skipped when the attempt was retired
        (a new CI-V generation owns the link) or the owner stopped the
        radio mid-attempt (the owner-stop counter moved).
        """
        if snapshot is None:
            return
        if (
            self._civ_epoch != attempt_epoch
            or self._owner_stop_epoch != owner_stop_epoch
        ):
            return
        if self._identity_phase_owns_open_link():
            self._serial_deferred_audio = (
                snapshot,
                self._civ_epoch,
                owner_stop_epoch,
            )
            return
        await self._audio_runtime.recover(snapshot)

    async def _run_serial_deferred_audio(self) -> None:
        """Recover audio a connect/soft_reconnect deferred, exactly once.

        They stashed it because they returned while the identity hold
        owned the open link; the hold's completion (the re-read loop)
        runs it. Dropped — never run — when the link moved on (a new
        CI-V generation) or the owner stopped the radio. ``recover``
        reports its own failures through ``on_audio_recovery``; the guard
        below only keeps a raising callback from failing the hold
        completion it runs inside.
        """
        tail = self._serial_deferred_audio
        if tail is None:
            return
        self._serial_deferred_audio = None
        snapshot, tail_epoch, owner_stop_epoch = tail
        if tail_epoch != self._civ_epoch or self._owner_stop_epoch != owner_stop_epoch:
            return
        try:
            await self._audio_runtime.recover(snapshot)
        except Exception:
            logger.warning("serial deferred audio recovery failed", exc_info=True)

    # ------------------------------------------------------------------
    # Renumbered-node rediscovery (MOR-1453)
    # ------------------------------------------------------------------

    def _default_enumerate_serial_ports(self) -> "list[SerialPortCandidate]":
        """Real OS port enumeration -- read-only, never opens a device."""
        from .discovery import enumerate_serial_ports

        return enumerate_serial_ports()

    def _capture_serial_identity(self) -> None:
        """Snapshot the connected adapter's hw identity for rediscovery.

        Called after every successful connect/soft_reconnect so a
        fingerprint (USB ``serial_number``, else vid/pid) is always fresh
        for the *current* adapter, not assumed stable across the very
        first connect (itself possibly post-replug). Resets to ``None``
        when enumeration fails or the path isn't found (synthetic paths
        in tests), rather than keeping a stale value.
        """
        self._serial_hw_identity = None
        try:
            enumerated = self._enumerate_serial_ports_fn()
        except Exception:
            logger.debug("serial identity capture failed", exc_info=True)
            return
        for candidate in enumerated:
            if candidate.device == self._serial_device:
                self._serial_hw_identity = (
                    candidate.serial_number,
                    candidate.vid,
                    candidate.pid,
                )
                return

    async def _maybe_rediscover_serial_device(self) -> None:
        """Rediscover a renumbered device node before retrying connect.

        macOS encodes the physical USB port in the device path
        (``/dev/cu.usbserial-1420``), so a replug renames the node and
        leaves ``soft_reconnect`` retrying a vanished path forever
        (follow-up from MOR-1440). No-op while the configured path exists,
        and before the first successful port open (MOR-2876).

        Identity model (review round 2 design ruling): a CI-V address
        probe as *primary* signal was rejected -- a different radio can
        answer it (the documented IC-705/X6200 shared 0xA4 collision),
        hijacking a neighbor's port and repeatedly writing CI-V frames
        into that neighbor's live link. Instead:

        - PRIMARY: match candidates (OS-enumerated, filtered by
          ``_serial_reconnect_glob``) against our own USB ``serial_number``
          captured at the last connect -- no port is ever opened for this.
          An empty string (pyserial surfaces ``""``, not ``None``, for a
          stripped-descriptor adapter on some Linux/Windows hosts) is
          treated as "no fingerprint", not a wildcard -- falls through to
          FALLBACK instead of matching any other empty-serial candidate.
          A candidate is also rejected when its enumerated vid/pid is
          *known* to differ from ours, closing coincidental cross-vendor
          serial-string collisions.
        - FALLBACK (adapter exposed no usable serial_number): the CI-V
          probe, but skip -- never open -- a candidate whose vid/pid is
          *known* to differ from ours. When our own identity is entirely
          unknown (enumeration failed or never found our path), FALLBACK
          runs with zero vid/pid filtering. Narrows, does not eliminate,
          the collision risk when neither side exposes a serial number
          and both share (or lack) vid/pid -- documented residual gap.
          Ports rejected by ``discovery._is_candidate`` (e.g. non-USB or
          virtual ports) are never enumerated and so never rediscoverable
          -- silent by design, matching initial discovery's own filter.
        """
        if os.path.exists(self._serial_device):
            return
        if not self._has_connected_once:
            # No identity was ever captured to match, and FALLBACK would
            # probe other enumerated ports matching the glob.
            return
        try:
            enumerated = self._enumerate_serial_ports_fn()
        except Exception:
            logger.debug("serial rediscovery: port enumeration failed", exc_info=True)
            return
        candidates = sorted(
            (
                c
                for c in enumerated
                if c.device != self._serial_device
                and fnmatch.fnmatch(c.device, self._serial_reconnect_glob)
            ),
            key=lambda c: c.device,
        )
        if not candidates:
            return

        target_serial, target_vid, target_pid = self._serial_hw_identity or (
            None,
            None,
            None,
        )
        adopted: str | None = None
        if target_serial:
            for candidate in candidates:
                if candidate.serial_number != target_serial:
                    continue
                if target_vid is not None and candidate.vid not in (None, target_vid):
                    continue
                if target_pid is not None and candidate.pid not in (None, target_pid):
                    continue
                adopted = candidate.device
                break
        else:
            for candidate in candidates:
                if target_vid is not None and candidate.vid not in (None, target_vid):
                    continue
                if target_pid is not None and candidate.pid not in (None, target_pid):
                    continue
                try:
                    address = await self._civ_identity_probe(candidate.device)
                except Exception:
                    logger.debug(
                        "serial rediscovery: identity probe failed for %s",
                        candidate.device,
                        exc_info=True,
                    )
                    continue
                if address is not None and address == self._radio_addr:
                    adopted = candidate.device
                    break

        if adopted is None:
            return
        logger.warning(
            "rigplane (%s): serial node %s vanished; rediscovered radio at %s",
            self.model,
            self._serial_device,
            adopted,
        )
        self._serial_device = adopted
        if self._serial_civ_link is not None:
            self._serial_civ_link.set_device(adopted)
        self._serial_audio_driver.set_serial_port(adopted)

    async def _default_civ_identity_probe(self, port: str) -> int | None:
        """Probe *port* for a CI-V radio and return its address, or ``None``.

        FALLBACK only (see ``_maybe_rediscover_serial_device``) -- opens
        the port and writes a real CI-V frame.
        """
        from .discovery import probe_serial_civ

        result = await probe_serial_civ(port, baud_rates=[self._serial_baudrate])
        return result.address if result is not None else None

    # ------------------------------------------------------------------
    # Scope
    # ------------------------------------------------------------------

    async def get_scope_session_state(self) -> tuple[bool, bool]:
        """Reject unsupported serial scope sessions before any CI-V mutation."""
        self._check_connected()
        self._ensure_scope_baud_guardrail()
        return await super().get_scope_session_state()

    async def enable_scope(
        self,
        *,
        output: bool = True,
        policy: ScopeCompletionPolicy | str = ScopeCompletionPolicy.VERIFY,
        timeout: float = 5.0,
    ) -> None:
        self._check_connected()
        self._ensure_scope_baud_guardrail()
        await super().enable_scope(output=output, policy=policy, timeout=timeout)

    # ------------------------------------------------------------------
    # Neutral AudioTransport surface (MOR-532 epic, MOR-540)
    # ------------------------------------------------------------------

    async def start_rx(
        self,
        callback: Callable[[AudioPacket | None], None],
        *,
        jitter_depth: int = 5,
    ) -> None:
        """Start RX capture from the USB CODEC (``AudioTransport.start_rx``).

        ``jitter_depth`` is accepted for ``AudioRuntimeMixin.start_rx`` signature
        compatibility but unused: this is a locally captured CODEC stream with no
        network wire, so there is no inter-packet jitter to buffer against.

        Locally captured PCM (transcoded to Opus when the negotiated codec
        is an Opus variant) is framed into synthetic :class:`AudioPacket`
        instances marked with ``SYNTHETIC_RX_IDENT`` — there is no LAN wire
        header on this path.
        """
        if not callable(callback):
            raise TypeError("callback must be callable and accept AudioPacket | None.")
        self._check_connected()

        owner_loop = asyncio.get_running_loop()

        sample_rate = self.audio_sample_rate
        channels = self._serial_audio_channels_for_codec()
        frame_ms = 20
        transcoder = (
            self._get_pcm_transcoder(
                sample_rate=sample_rate,
                channels=channels,
                frame_ms=frame_ms,
            )
            if self._serial_codec_is_opus()
            else None
        )

        def _deliver_rx_frame(pcm_frame: bytes) -> None:
            if self._serial_rx_delivery is not _deliver_rx_frame:
                return
            payload = pcm_frame
            if transcoder is not None:
                try:
                    payload = transcoder.pcm_to_opus(pcm_frame)
                except Exception:
                    logger.warning(
                        "serial-audio: failed to encode PCM frame to Opus",
                        exc_info=True,
                    )
                    return
            packet = AudioPacket(
                ident=SYNTHETIC_RX_IDENT,
                send_seq=self._serial_audio_seq,
                data=payload,
            )
            self._serial_audio_seq = (self._serial_audio_seq + 1) & 0xFFFF
            callback(packet)

        def _on_pcm_frame(pcm_frame: bytes) -> None:
            # PortAudio thread: schedule delivery; packet work runs on the
            # owner loop (MOR-2465). Already on the owner loop (fake
            # backends, the UsbAudioDriver's coalesced drain): deliver
            # inline — call_soon_threadsafe from the loop itself still pays
            # the self-pipe write, which is the per-frame wake-up MOR-4227
            # removes.
            try:
                on_owner_loop = asyncio.get_running_loop() is owner_loop
            except RuntimeError:
                on_owner_loop = False
            if on_owner_loop:
                _deliver_rx_frame(pcm_frame)
                return
            owner_loop.call_soon_threadsafe(_deliver_rx_frame, pcm_frame)

        # Arm delivery identity and the user callback before the await:
        # the driver may invoke the callback before start_rx returns. If
        # the start fails, roll both back so a still-running previous
        # session keeps delivering instead of being orphaned (MOR-2465).
        previous_delivery = self._serial_rx_delivery
        previous_callback = self._opus_rx_user_callback
        self._opus_rx_user_callback = callback
        self._serial_rx_delivery = _deliver_rx_frame
        try:
            await self._serial_audio_driver.start_rx(
                _on_pcm_frame,
                sample_rate=sample_rate,
                channels=channels,
                frame_ms=frame_ms,
            )
        except BaseException:
            self._serial_rx_delivery = previous_delivery
            self._opus_rx_user_callback = previous_callback
            raise

    async def stop_rx(self) -> None:
        """Stop RX capture (``AudioTransport.stop_rx``)."""
        self._serial_rx_delivery = None
        self._opus_rx_user_callback = None
        await self._serial_audio_driver.stop_rx()

    async def start_tx(self) -> None:
        """Arm the USB CODEC TX path (``AudioTransport.start_tx``)."""
        self._check_connected()
        await self._serial_audio_driver.start_tx(
            sample_rate=self.audio_sample_rate,
            channels=self._serial_audio_channels_for_codec(),
            frame_ms=20,
        )

    async def push_tx(self, data: bytes) -> None:
        """Push one TX frame (``AudioTransport.push_tx``).

        Opus input is transcoded to PCM when the negotiated codec is an
        Opus variant; the USB CODEC driver always consumes PCM.
        """
        self._check_connected()
        if not self._serial_audio_driver.tx_running:
            raise RuntimeError("Audio TX not started")
        payload = bytes(data)
        if self._serial_codec_is_opus():
            transcoder = self._get_pcm_transcoder(
                sample_rate=self.audio_sample_rate,
                channels=self._serial_audio_channels_for_codec(),
                frame_ms=20,
            )
            payload = transcoder.opus_to_pcm(payload)
        await self._serial_audio_driver._push_tx_pcm(payload)

    async def stop_tx(self) -> None:
        """Close the TX path (``AudioTransport.stop_tx``)."""
        await self._serial_audio_driver.stop_tx()
        self._pcm_tx_fmt = None

    # ------------------------------------------------------------------
    # Audio RX (legacy opus-family shims -> neutral AudioTransport)
    # ------------------------------------------------------------------

    async def start_audio_rx_opus(
        self,
        callback: Callable[[AudioPacket | None], None],
        *,
        jitter_depth: int = 5,
    ) -> None:
        if isinstance(jitter_depth, bool) or not isinstance(jitter_depth, int):
            raise TypeError(
                f"jitter_depth must be an int, got {type(jitter_depth).__name__}."
            )
        if jitter_depth < 0:
            raise ValueError(f"jitter_depth must be >= 0, got {jitter_depth}.")
        self._opus_rx_jitter_depth = jitter_depth
        await self.start_rx(callback)

    async def stop_audio_rx_opus(self) -> None:
        await self.stop_rx()

    async def start_audio_rx_pcm(
        self,
        callback: Callable[[bytes | None], None],
        *,
        sample_rate: int = 48000,
        channels: int = 1,
        frame_ms: int = 20,
        jitter_depth: int = 5,
    ) -> None:
        if not callable(callback):
            raise TypeError("callback must be callable and accept bytes | None.")
        for name, value in (
            ("sample_rate", sample_rate),
            ("channels", channels),
            ("frame_ms", frame_ms),
            ("jitter_depth", jitter_depth),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an int, got {type(value).__name__}.")
        if jitter_depth < 0:
            raise ValueError(f"jitter_depth must be >= 0, got {jitter_depth}.")
        if (sample_rate * frame_ms) % 1000 != 0:
            raise AudioFormatError(
                "sample_rate * frame_ms must produce an integer frame size."
            )

        self._check_connected()
        self._pcm_rx_user_callback = callback
        self._pcm_rx_jitter_depth = jitter_depth

        def _on_pcm_frame(pcm_frame: bytes) -> None:
            callback(pcm_frame)

        await self._serial_audio_driver.start_rx(
            _on_pcm_frame,
            sample_rate=sample_rate,
            channels=channels,
            frame_ms=frame_ms,
        )

    async def stop_audio_rx_pcm(self) -> None:
        self._pcm_rx_user_callback = None
        await self._serial_audio_driver.stop_rx()

    # ------------------------------------------------------------------
    # Audio TX (legacy opus-family shims -> neutral AudioTransport)
    # ------------------------------------------------------------------

    async def start_audio_tx_opus(self) -> None:
        await self.start_tx()

    async def push_audio_tx_opus(self, opus_data: bytes) -> None:
        await self.push_tx(opus_data)

    async def stop_audio_tx_opus(self) -> None:
        await self.stop_tx()

    # ------------------------------------------------------------------
    # Audio TX (PCM) — arms ``_pcm_tx_fmt`` so ``push_audio_tx_pcm`` works
    # over the serial USB CODEC path (MOR-242).
    # ------------------------------------------------------------------

    async def start_audio_tx_pcm(
        self,
        *,
        sample_rate: int | None = None,
        channels: int | None = None,
        frame_ms: int | None = None,
    ) -> None:
        # Signature mirrors the base ``AudioRuntimeMixin`` contract (``int |
        # None``) so subclassing does not violate the Liskov substitution
        # principle; ``None`` resolves to the serial-path defaults.
        if sample_rate is None:
            sample_rate = 48000
        if channels is None:
            channels = 1
        if frame_ms is None:
            frame_ms = 20
        for name, value in (
            ("sample_rate", sample_rate),
            ("channels", channels),
            ("frame_ms", frame_ms),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an int, got {type(value).__name__}.")
        if (sample_rate * frame_ms) % 1000 != 0:
            raise AudioFormatError(
                "sample_rate * frame_ms must produce an integer frame size."
            )

        # Icom USB CODEC mic input is mono-only by hardware; the LAN path
        # enforces this by forcing txcodec to a mono value in _send_conninfo
        # (issue #794).  For the serial path we clamp channels to 1 here so
        # that PortAudio always opens the USB CODEC as a mono output stream.
        # Opening with channels=2 causes the radio ALC to behave erratically
        # for the first 5-10 seconds of TX (GH#1382 regression; consistent with
        # the MOR-238 RX clamp).
        tx_channels = 1

        self._check_connected()
        await self._serial_audio_driver.start_tx(
            sample_rate=sample_rate,
            channels=tx_channels,
            frame_ms=frame_ms,
        )
        self._pcm_tx_fmt = (sample_rate, tx_channels, frame_ms)

    async def push_audio_tx_pcm(
        self,
        pcm_bytes: bytes | bytearray | memoryview,
    ) -> None:
        self._check_connected()
        if self._pcm_tx_fmt is None:
            raise RuntimeError(
                "PCM TX not started; call start_audio_tx_pcm() before push_audio_tx_pcm()."
            )
        if not isinstance(pcm_bytes, (bytes, bytearray, memoryview)):
            raise AudioFormatError("PCM input must be bytes-like.")
        sample_rate, channels, frame_ms = self._pcm_tx_fmt
        if (sample_rate * frame_ms) % 1000 != 0:
            raise AudioFormatError(
                "sample_rate * frame_ms must produce an integer frame size."
            )
        frame_samples = (sample_rate * frame_ms) // 1000
        expected = frame_samples * channels * 2
        frame = bytes(pcm_bytes)
        if len(frame) != expected:
            raise AudioFormatError(
                f"PCM frame size mismatch: expected {expected} bytes "
                f"({frame_ms}ms at {sample_rate}Hz, {channels}ch s16le), got {len(frame)}."
            )
        await self._serial_audio_driver._push_tx_pcm(frame)

    async def stop_audio_tx_pcm(self) -> None:
        await self.stop_audio_tx_opus()

    async def _push_pcm_tx(self, frame: bytes) -> None:
        if not isinstance(frame, bytes):
            raise TypeError(f"frame must be bytes, got {type(frame).__name__}.")
        if len(frame) == 0:
            raise ValueError("frame must not be empty.")

        self._check_connected()
        await self._serial_audio_driver._push_tx_pcm(frame)

    # ------------------------------------------------------------------
    # Serial stubs (no-ops for serial transport)
    # ------------------------------------------------------------------

    async def _send_open_close(self, *, open_stream: bool) -> None:
        _ = open_stream
        return None

    async def _send_token(self, magic: int) -> None:
        _ = magic
        return None

    # ------------------------------------------------------------------
    # CIV data watchdog
    # ------------------------------------------------------------------

    def _start_civ_data_watchdog(self) -> None:
        _existing_watchdog = getattr(self, "_civ_data_watchdog_task", None)
        if _existing_watchdog is not None and not _existing_watchdog.done():
            return
        self._civ_data_watchdog_task = asyncio.create_task(
            self._serial_civ_watchdog_loop(),
            name="serial-civ-watchdog",
        )

    async def _stop_civ_data_watchdog(self) -> None:
        task = getattr(self, "_civ_data_watchdog_task", None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(
                    task, timeout=self._SERIAL_CIV_WATCHDOG_TEARDOWN_TIMEOUT_S
                )
            except asyncio.CancelledError:
                pass
            except asyncio.TimeoutError:
                # MOR-2081 defence in depth: the primary fix (the two
                # discriminators in CivRuntime.stop_pump / IcomCommander.stop)
                # makes this branch unreachable for the traced mechanism;
                # this bounds any future regression of the same shape to a
                # loud, diagnosable failure instead of a hung disconnect().
                logger.error(
                    "civ-data-watchdog: teardown await exceeded %.1fs bound "
                    "(task cancelled=%s, %r); continuing disconnect",
                    self._SERIAL_CIV_WATCHDOG_TEARDOWN_TIMEOUT_S,
                    task.cancelled(),
                    task,
                )
        self._civ_data_watchdog_task = None

    async def _serial_civ_watchdog_loop(self) -> None:
        # Number of consecutive failed soft-reconnect attempts. Drives a capped
        # exponential backoff and demotes repeated, identical failures from a
        # WARNING-with-traceback to a quiet DEBUG so a transient/vanished port
        # does not flood the log (MOR-237).
        consecutive_failures = 0
        try:
            while True:
                await asyncio.sleep(self._SERIAL_WATCHDOG_INTERVAL_S)
                if self._conn_state not in (
                    RadioConnectionState.CONNECTED,
                    RadioConnectionState.RECONNECTING,
                ):
                    continue
                if self._identity_phase_owns_open_link():
                    # MOR-3071: the identity phase owns the open link and
                    # its re-read task retries ``19 00`` in place — the
                    # watchdog must neither soft_reconnect nor reopen
                    # here (every open toggles DTR/RTS), and its
                    # ready-branch must not latch CONNECTED without an
                    # identity answer.
                    continue
                if (
                    self._conn_state == RadioConnectionState.CONNECTED
                    and self._serial_civ_timeout_evidence_crossed_threshold()
                ):
                    await self._declare_serial_link_down()
                    continue
                if (
                    self._serial_session.ready
                    and self._serial_identity_answered_for_current_link()
                ):
                    # MOR-3071 round 4: the ready-branch latches CONNECTED
                    # only when the identity gate answered for the CURRENT
                    # CI-V generation. A ready session without an answer
                    # (an abandoned hold, a crashed gate, any RECONNECTING
                    # leftover) falls through to soft_reconnect below,
                    # which re-opens and runs the identity gate — it must
                    # never latch here.
                    self._civ_stream_ready = True
                    self._civ_recovering = False
                    self._conn_state = RadioConnectionState.CONNECTED
                    # MOR-2861: do NOT re-stamp ``_last_civ_data_received``
                    # here — a session that merely reads ready provides no
                    # liveness evidence; only a CI-V frame the RX pump
                    # actually parsed may stamp it (``_civ_rx.py``).
                    consecutive_failures = 0
                    continue

                self._civ_stream_ready = False
                self._civ_recovering = True
                try:
                    await self.soft_reconnect()
                    consecutive_failures = 0
                except Exception as exc:
                    consecutive_failures += 1
                    if consecutive_failures == 1:
                        # First failure of a run: surface it once, with the
                        # full traceback for diagnosis.
                        logger.warning(
                            "serial-civ-watchdog: soft reconnect failed (%s); "
                            "retrying with backoff",
                            exc,
                            exc_info=True,
                        )
                    else:
                        # Subsequent identical failures (e.g. port still gone):
                        # keep the log quiet, just note the count.
                        logger.debug(
                            "serial-civ-watchdog: soft reconnect still failing "
                            "(attempt %d): %s",
                            consecutive_failures,
                            exc,
                        )
                    await self._session_lifecycle.reconnect_pause.wait(
                        self._serial_watchdog_retry_delay(consecutive_failures)
                    )
        except asyncio.CancelledError:
            pass

    def _serial_watchdog_retry_delay(self, consecutive_failures: int) -> float:
        """Capped exponential backoff for repeated reconnect failures.

        The first retry uses ``_SERIAL_WATCHDOG_RETRY_S``; each subsequent
        failure doubles the delay up to ``_SERIAL_WATCHDOG_RETRY_MAX_S`` so a
        long-absent port is retried slowly and quietly instead of twice a
        second with a full traceback (MOR-237).
        """
        exponent = max(0, consecutive_failures - 1)
        delay: float = float(self._SERIAL_WATCHDOG_RETRY_S)
        cap: float = float(self._SERIAL_WATCHDOG_RETRY_MAX_S)
        if delay >= cap:
            return cap
        if delay <= 0.0:
            return delay
        saturation_exponent = math.ceil(math.log2(cap / delay))
        if exponent >= saturation_exponent:
            return cap
        return math.ldexp(delay, exponent)

    def _civ_watchdog_rebaseline(self) -> None:
        """Rebaseline timeout and qualified-response counters on reconnect."""
        self._civ_watchdog_last_seen_responses = self._serial_link_health.response_count
        self._civ_watchdog_last_seen_timeouts = self._civ_request_tracker.timeout_count
        self._civ_consecutive_timeouts = 0
        # MOR-2861: the silence evidence clock resets here too — a swapped-in
        # transport must not inherit an accrued silent interval.
        self._civ_silence_started_monotonic = None
        self._civ_watchdog_last_transport = self._civ_transport

    def _serial_link_down_silence_limit_s(self) -> float:
        """Serial link-down silence limit N (MOR-2861): the longest
        believable "polls outstanding, no qualified radio reply" interval a healthy
        link can show.

        N = two answer windows (``_civ_get_timeout``) + one watchdog tick
        (``_SERIAL_WATCHDOG_INTERVAL_S``) — about 4.2 s at the 2.0 s answer
        window. No cadence term: the silence clock only runs while a waiter
        younger than one answer window is outstanding (nothing outstanding
        clears it; ``CivRequestTracker.response_pending_count`` ignores
        older waiters), so a slow poll cadence — with idle gaps between
        polls — can never run the clock. Two full windows of continuously
        fresh polls outstanding without a qualified radio reply means the
        link is down; the extra tick covers watchdog-tick phase against the
        asynchronous RX pump.
        """
        return SerialLinkHealth.silence_limit_s(
            self._civ_get_timeout, float(self._SERIAL_WATCHDOG_INTERVAL_S)
        )

    @property
    def _civ_consecutive_timeouts(self) -> int:
        return self._serial_link_health.consecutive_timeouts

    @_civ_consecutive_timeouts.setter
    def _civ_consecutive_timeouts(self, value: int) -> None:
        self._serial_link_health.consecutive_timeouts = value

    @property
    def _civ_silence_started_monotonic(self) -> float | None:
        return self._serial_link_health.silence_started

    @_civ_silence_started_monotonic.setter
    def _civ_silence_started_monotonic(self, value: float | None) -> None:
        self._serial_link_health.silence_started = value

    def _serial_civ_timeout_evidence_crossed_threshold(self) -> bool:
        """Feed timeout/qualified-response deltas into the serial no-reply rule."""
        if self._civ_transport is not self._civ_watchdog_last_transport:
            self._civ_watchdog_rebaseline()
            return False

        tracker = self._civ_request_tracker
        total = tracker.timeout_count
        response_count = self._serial_link_health.response_count
        received = response_count > self._civ_watchdog_last_seen_responses
        now = self._civ_silence_time_source()
        pending = tracker.response_pending_count(
            now_monotonic=now,
            max_age_s=self._civ_get_timeout,
        )
        crossed = self._serial_link_health.observe_poll(
            now=now,
            pending=pending > 0,
            timeout_delta=max(0, total - self._civ_watchdog_last_seen_timeouts),
            received=received,
            answer_window=self._civ_get_timeout,
            watchdog_interval=float(self._SERIAL_WATCHDOG_INTERVAL_S),
            timeout_threshold=self._SERIAL_LINK_DOWN_TIMEOUT_THRESHOLD,
        )

        self._civ_watchdog_last_seen_timeouts = total
        self._civ_watchdog_last_seen_responses = response_count
        if crossed:
            self._civ_link_down_note = self._serial_link_health.no_reply_note
        return crossed

    async def _declare_serial_link_down(self) -> None:
        """Force the state machine to link-down on consecutive CI-V timeouts.

        Orders the *safety-critical* part of ``soft_disconnect``'s teardown
        the same way it does: park managed TX first (a WRITE_ON granted on
        the strength of a provider still marked ready must not land on a
        dead wire), then stop audio, then tear down the raw serial link so
        the next watchdog tick's ``ready`` check reads honest state instead
        of a stale healthy flag that would otherwise undo this transition.

        Deliberately does *not* mirror the rest of ``soft_disconnect``: it
        leaves the CI-V worker and RX pump running and does not advance the
        CI-V generation. The watchdog needs both alive to drive recovery
        (``soft_reconnect`` — called from ``_serial_civ_watchdog_loop`` right
        after this — is what tears them down and rebuilds them for the new
        transport); a full disconnect-style teardown here would leave
        nothing to restart the recovery loop.
        """
        logger.error(
            "rigplane (%s): serial link-down on %s — %s; marking connection reconnecting",
            self.model,
            self._serial_device,
            self._civ_link_down_note,
        )
        self._count_serial_link_episode()
        self._conn_state = RadioConnectionState.RECONNECTING
        self._civ_link_down_ever_declared = True
        self._civ_stream_ready = False
        self._civ_recovering = True
        self._civ_consecutive_timeouts = 0
        # MOR-3071 round 4: the identity answer belonged to the link that
        # just died — the recovery soft_reconnect re-answers before
        # CONNECTED may latch again.
        self._serial_identity_answer_epoch = None
        self._invalidate_serial_audio_tree()
        await self._park_managed_tx()
        await self._stop_serial_audio_driver()
        await self._serial_session.disconnect()

    async def close_dead_audio_capture(self) -> None:
        """Close the audio capture the frames proved dead (MOR-6056).

        Called by the bus's frame-verdict re-arm
        (``AudioBus.restart_rx(frames_decide=True)``) when an "already
        started" answer meets no fresh frames — the repair round the
        session's silence watchdog offers while RECOVERING, under the
        session lock, never at a link edge by itself: a silent CI-V says
        nothing about a healthy capture. A powered-off radio takes its USB
        audio codec with it; the driver still believes the stream runs, so
        the restart would meet ``AudioAlreadyStartedError`` on a dead
        stream and the PortAudio device re-scan would decline while that
        stream stays open. The close is the same teardown
        ``_declare_serial_link_down`` runs at the loss
        (``_stop_serial_audio_driver``, RX before TX like the Yaesu
        teardown: ``UsbAudioDriver.stop_tx`` hands the device back to
        plain receive while an RX callback is still wired) plus the cached
        USB-tree drop a PortAudio re-scan needs before the returned device
        becomes visible to the reopen.
        """
        driver = self._serial_audio_driver
        had_rx = bool(getattr(driver, "rx_running", False))
        self._invalidate_serial_audio_tree()
        await self._stop_serial_audio_driver()
        if had_rx:
            logger.info(
                "rigplane (%s): no new RX frame after the link return — "
                "receive-audio capture closed",
                self.model,
            )

    async def rx_repair_teardown_transport(self) -> None:
        """RxRepairRadio: a serial radio has no LAN audio transport —
        nothing to tear down. The dead USB capture is the re-arm's to
        close (``close_dead_audio_capture``, MOR-6056)."""

    async def rx_repair_rebuild_transport(self) -> None:
        """RxRepairRadio: nothing to rebuild; the re-arm goes through
        ``bus.restart_rx`` in ``AudioSession._reestablish_locked``."""

    async def rx_repair_wait_device_list(self) -> None:
        """RxRepairRadio: join the USB device-list read the driver runs
        (``UsbAudioDriver.wait_usb_tree_read_idle``) — a serial USB radio
        opens its codec against that list (MOR-6056)."""
        from ..audio.usb_driver import UsbAudioTreeDriver

        driver = self._serial_audio_driver
        if isinstance(driver, UsbAudioTreeDriver):
            await driver.wait_usb_tree_read_idle()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _stop_serial_audio_driver(self) -> None:
        """Stop the serial audio legs, receive first (MOR-6056).

        ``UsbAudioDriver.stop_tx`` hands the device back to plain receive
        while a receive callback is still wired (``stop_rx`` unwires it),
        so TX first reopened plain receive on a dead device — a wasted
        device open, and a frame of such a temporary stream could read as
        sound. The same order as ``YaesuCatRadio.close_dead_audio_capture``.
        """
        self._pcm_tx_fmt = None
        self._pcm_rx_user_callback = None
        self._opus_rx_user_callback = None
        self._serial_rx_delivery = None
        try:
            await self._serial_audio_driver.stop_rx()
        except Exception:
            logger.debug("serial-audio: failed to stop RX path", exc_info=True)
        try:
            await self._serial_audio_driver.stop_tx()
        except Exception:
            logger.debug("serial-audio: failed to stop TX path", exc_info=True)

    def _ensure_scope_baud_guardrail(self) -> None:
        if self._serial_baudrate >= _SERIAL_SCOPE_MIN_BAUD:
            return
        if not self._allow_low_baud_scope:
            if not self._low_baud_scope_warned:
                logger.warning(
                    "Scope disabled at low baud rate (%d < %d). "
                    "Set allow_low_baud_scope=True to override or set "
                    "ICOM_SERIAL_SCOPE_ALLOW_LOW_BAUD=1.",
                    self._serial_baudrate,
                    _SERIAL_SCOPE_MIN_BAUD,
                )
                self._low_baud_scope_warned = True
            raise ConnectionError(
                f"Scope unavailable at {self._serial_baudrate} baud "
                f"(minimum {_SERIAL_SCOPE_MIN_BAUD}). "
                f"{self._low_baud_scope_hint()} "
                f"Or set allow_low_baud_scope=True to override."
            )

    def _serial_audio_channels_for_codec(self) -> int:
        return 2 if self._audio_codec in _TWO_CHANNEL_CODECS else 1

    def _serial_codec_is_opus(self) -> bool:
        return self._audio_codec in {
            AudioCodec.OPUS_1CH,
            AudioCodec.OPUS_2CH,
        }


__all__ = [
    "_IcomSerialRadioBase",
    "_SerialAudioDriver",
    "_env_bool",
    "_SERIAL_SCOPE_MIN_BAUD",
]
