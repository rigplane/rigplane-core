"""AudioSession — demand-driven RX×TX state machine (MOR-576, ADR §3.2/§3.3).

Skeleton of the desired-state component that will become the SOLE caller of
the radio's ``start_rx``/``stop_rx``/``start_tx``/``stop_tx`` (target audio
architecture ADR, ``docs/plans/2026-06-09-target-audio-architecture.md``).
Consumers declare *demand* instead of issuing transport calls:

- :meth:`AudioSession.subscribe_rx` → RX demand (delegated to the existing
  :class:`~rigplane.audio.bus.AudioBus` refcount — the bus subscription IS
  the session's RX demand; bus public API unchanged);
- :meth:`AudioSession.acquire_tx` → a refcounted :class:`TxLease`.

The session computes the desired state from ``(rx_demand>0, tx_demand>0)``
and reconciles under ONE asyncio lock, so concurrent/repeated consumer
actions can never interleave arming calls (deletes the double-start class
at the source — MOR-556/MOR-559).

State machine (ADR §3.3)::

    IDLE ⇄ RX_ONLY ⇄ RX_TX ⇄ RECOVERING        FAILED defined, not yet entered
    IDLE ⇄ TX_ONLY ⇄ RX_TX                      tx-only (lazy arm on push)

RECOVERING (MOR-581, ADR §3.4, tenet T3 "no silent audio death"): a ~1 s
watchdog task — decoupled from the keep-alives — reads the bus RX heartbeat
(MOR-564); ~3 s of silence ⇒ RECOVERING + a local
:class:`AudioSessionEvent`; frames resuming return the demand-derived
state. Step 14 only SURFACES the death; step 20 (MOR-586) adds
:meth:`AudioSession.reestablish` — the radio-side reconnect re-arms the
session's LIVE demand instead of replaying the legacy snapshot.

Arming order is transport-owned via the MOR-575 descriptor
``audio_setup_order`` (read with ``getattr(radio, ..., "rx_first")``):

- ``"rx_first"`` (LAN, separate-device USB): RX up, then arm TX.
- ``"tx_first"`` / ``"atomic"`` (same-device exclusive USB): the TX leg
  must be up before RX joins the device — entering RX_TX from RX_ONLY
  stops RX, arms TX, then re-arms RX through the bus (the MOR-559
  live-validated order). Step 11 (MOR-546, landed) moves the same-device
  duplex topology INTO ``UsbAudioDriver`` itself: its ``start_tx`` /
  ``stop_tx`` / ``start_rx`` / ``stop_rx`` own the RX ↔ duplex handoff
  (ADR §3.3 item 2), so every USB backend gets it through the plain
  pass-through calls; the session's sequencing here is that seam's
  caller.

Teardown always stops TX BEFORE dropping RX (the MOR-574 lesson): RX is
never stopped from a TRANSMITTING ``"rx_first"`` transport. TX MAY run
without RX on every transport: a client holding only a TX lease (the web
page with receive sound off, WSJT-X/FT8 over the companion) lazily arms the
TX leg on its first ``TxLease.push`` and enters the ``TX_ONLY`` state, so its
modulation actually reaches the radio. On a ``"tx_first"`` / ``"atomic"``
transport RX then joins and leaves the RUNNING TX leg, so the device is not
re-opened under a transmission (MOR-7119).
Leases held across an RX gap are re-armed when RX demand returns.

As-built, the session is consumed via the radio-owned singleton
``radio.audio_session`` (MOR-579) by the AudioBridge (MOR-577), the web
TX handler (MOR-580), and the reconnect/recovery path (MOR-586).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Literal, cast

from rigplane.audio.bus import AudioBus, AudioSubscription, DeadAudioCaptureClosable
from rigplane.audio.rx_repair import RxRepairRadio, RxSilenceRepair
from rigplane.audio.usb_driver import AudioAlreadyStartedError
from rigplane.core.radio_protocol import ReceiveOnlyCapable

if TYPE_CHECKING:
    from rigplane.audio import AudioPacket

logger = logging.getLogger(__name__)

__all__ = [
    "AudioSession",
    "AudioSessionEvent",
    "AudioSessionState",
    "RxSubscription",
    "TxLease",
]

_SetupOrder = Literal["rx_first", "tx_first", "atomic"]
_VALID_SETUP_ORDERS: frozenset[str] = frozenset({"rx_first", "tx_first", "atomic"})

# RX_TX → RX_ONLY re-arm policy seam (step 12, MOR-554): after dropping TX,
# re-arm RX via the bus for these setup orders. Defaults to ALL orders —
# today's MOR-506 unconditional post-TX re-arm semantics (the bus swallows
# the redundant re-arm on full-duplex transports, exactly like the poller
# path does). MOR-554 narrows this to {"tx_first", "atomic"} once skipping
# the re-arm on "rx_first" transports is hardware-validated.
_REARM_RX_AFTER_TX_DROP: frozenset[str] = _VALID_SETUP_ORDERS

# Health watchdog (MOR-581, ADR §3.4): cadence fully DECOUPLED from the keep-
# alive loops (~500 ms control / ~100 ms audio) — it only READS the bus
# heartbeat (MOR-564) and never touches the radio link.
WATCHDOG_INTERVAL_S: float = 1.0
#: Bus heartbeat older than this while RX should be live ⇒ RECOVERING.
RX_LIVENESS_TIMEOUT_S: float = 3.0


class AudioSessionState(Enum):
    """Session lifecycle states (ADR §3.3)."""

    IDLE = "idle"
    RX_ONLY = "rx_only"
    RX_TX = "rx_tx"
    #: TX armed with NO RX demand on the session. The web page with receive
    #: sound off, or a digital client (WSJT-X/FT8 over the companion), holds a
    #: TX lease without subscribing the session to RX; the radio still keys via
    #: CAT and the audio transport must be transitioned to TX so pushed
    #: frames are accepted instead of rejected with ``AudioNotStartedError``
    #: ("Cannot push TX in state receiving"). Excluded from the RX liveness
    #: watchdog (no RX frames are expected). A same-device USB codec enters
    #: it too: its driver opens the one duplex stream and drains the
    #: received frames until RX demand joins (MOR-7119).
    TX_ONLY = "tx_only"
    #: Watchdog-detected silent RX death (MOR-581). Surface-only as built:
    #: recovery currently rides the transport reconnect (MOR-586
    #: :meth:`AudioSession.reestablish`); a session-owned retry loop is a
    #: follow-up (MOR-609).
    RECOVERING = "recovering"
    #: Defined but never entered yet — no transitions target FAILED. The
    #: MOR-609 follow-up tracks adding a session-owned retry/FAILED path.
    FAILED = "failed"


#: States in which RX frames are supposed to be flowing (watchdog runs).
#: TX_ONLY is excluded: no RX subscription exists, so RX silence is expected
#: and must NOT false-positive the liveness watchdog into RECOVERING.
_WATCHED_STATES: frozenset[AudioSessionState] = frozenset(AudioSessionState) - {
    AudioSessionState.IDLE,
    AudioSessionState.TX_ONLY,
    AudioSessionState.FAILED,
}


@dataclass(frozen=True, slots=True)
class AudioSessionEvent:
    """Local liveness event (NO telemetry — open-core). ``timestamp`` comes
    from the session's monotonic clock (``time.monotonic`` by default) and is
    comparable to ``AudioBus.last_rx_frame_monotonic`` — see the
    ``AudioSession`` ``monotonic`` argument for the clock-injection caveat."""

    state: AudioSessionState
    reason: str
    leg: str
    timestamp: float


class RxSubscription:
    """Session-owned RX demand handle wrapping a bus subscription.

    Releasing goes through the session (NOT the underlying bus handle) so
    teardown ordering stays under the session lock.
    """

    def __init__(self, session: AudioSession, inner: AudioSubscription) -> None:
        self._session = session
        self._inner = inner

    @property
    def name(self) -> str:
        return self._inner.name

    @property
    def dropped(self) -> int:
        """Packets the bus evicted from this subscription's full queue."""
        return self._inner.dropped

    async def get(self, timeout: float | None = None) -> AudioPacket | None:
        """Get the next packet (blocks until available or timeout)."""
        return await self._inner.get(timeout=timeout)

    def get_nowait(self) -> AudioPacket | None:
        return self._inner.get_nowait()

    def __aiter__(self) -> AsyncIterator[AudioPacket | None]:
        return self._inner

    async def release(self) -> None:
        """Drop this RX demand (idempotent)."""
        await self._session._release_rx(self)


class TxLease:
    """Refcounted TX demand handle; ``push`` forwards to the radio.

    ``never_waits`` is a public attribute, False by default: when True
    (the browser's lease) its frames are dropped instead of waiting
    while the session lock is held; with the lock free they converge.
    """

    def __init__(self, session: AudioSession, owner: str) -> None:
        self._session = session
        self.owner = owner
        self._released = False
        self._pending = False  # taken beside a held lock; leg unconfirmed
        self.never_waits: bool = False

    @property
    def released(self) -> bool:
        return self._released

    async def push(
        self,
        audio_data: bytes,
        *,
        submission_guard: Callable[[], Awaitable[bool]] | None = None,
        admission: (
            Callable[[], contextlib.AbstractAsyncContextManager[bool]] | None
        ) = None,
    ) -> None:
        """Push TX audio (encoded per the radio's ``audio_tx_codec``).

        ``admission`` is an owner-specific authorization such as
        ``ManagedTxAuthority.owned_tx_submission`` (MOR-3821): when given,
        the push runs INSIDE its critical section and only while it yields
        True. Mutually exclusive with ``submission_guard``.

        While the receive audio is being restored (MOR-6056) a frame that
        cannot reach the radio is DROPPED, never raised: a bridge must not
        switch itself to receive-only for good behind a transmission whose
        sound arrived a moment too early. The warning
        ``tx_audio_while_restoring`` is its trace. Outside a restoration
        such a push raises, as before. A USB capture (the typed
        ``DeadAudioCaptureClosable`` surface) converges once per episode;
        a network radio keeps converging on every push.
        """
        if submission_guard is not None and admission is not None:
            raise ValueError("TX lease push takes a guard or an admission, not both")
        if self._released:
            raise RuntimeError(f"TX lease {self.owner!r} already released")
        session = self._session
        try:
            # MOR-6056: while the sound is being restored, the FIRST push of
            # the episode leaves its trace in the log — written before
            # anything below can wait for the session lock (a repair round
            # holds it through its device open). On a USB capture it is
            # also the episode's one push that converges; every later push
            # of the episode reaches the radio only while the transmit leg
            # is live and is dropped on the spot otherwise, without the
            # session lock: a frame comes every 20 ms, and every attempt
            # holds the lock and can take seconds — the repair itself and
            # a leaving listener would wait behind it. A network radio
            # converges on every push, as before: its converge opens
            # nothing, and one blip must not silence the rest of the
            # transmission.
            restoring = session._restoring()
            first_of_episode = restoring and session._note_tx_audio_while_restoring(
                self.owner, self.never_waits
            )
            # A pending lease's frame never waits for the lock.
            drops = restoring and (
                (self.never_waits and session._lock.locked())
                or (not first_of_episode and session._dead_capture_closable())
            )
            if self._pending or drops:
                if not session._tx_leg_live():
                    return
            else:
                # A held lease IS TX demand: converge the session to its armed
                # state before forwarding. Idempotent — a no-op when the TX leg
                # is already live. Converges, never rejects: the digital-TX
                # (FT8/WSJT-X over the companion) path where only a TX lease is
                # held and the transport was rebuilt (so the LAN stream is
                # RECEIVING and ``push_tx`` would be rejected) is re-armed here
                # instead of failing. The converge stays OUTSIDE the admission
                # critical section.
                await session._converge_for_push()
                session._flush_tx_without_audio()
            if submission_guard is not None:
                try:
                    if await submission_guard() is not True:
                        return
                except Exception:
                    return
                if self._released:
                    return
            if admission is not None:
                async with admission() as admitted:
                    if admitted is not True or self._released:
                        return
                    await session._radio.push_tx(audio_data)
                return
            await session._radio.push_tx(audio_data)
        except asyncio.CancelledError:
            raise
        except Exception:
            # MOR-6056: outside a restoration the error reaches the caller
            # and the bridge degrades (MOR-242), as before.
            if not session._restoring():
                raise

    async def release(self) -> None:
        """Drop this TX demand (idempotent)."""
        await self._session._release_tx(self)


class AudioSession:
    """Per-radio demand-driven audio session (skeleton — ADR §3.2).

    Args:
        radio: AudioTransport-shaped duck type (same contract as
            :class:`AudioBus` — no import-matrix change).
        bus: Existing bus to wrap; defaults to ``radio.audio_bus`` or a
            fresh :class:`AudioBus`.
        monotonic: Monotonic clock used for the liveness watchdog and the
            :class:`AudioSessionEvent` timestamps; defaults to
            :func:`time.monotonic` — production behavior is unchanged.
            Test-only seam (MOR-607): liveness compares this clock against
            ``AudioBus.last_rx_frame_monotonic``, and the bus stamps real
            ``time.monotonic()`` on its own — callers injecting a fake
            clock MUST also feed the bus heartbeat from that SAME clock.
    """

    def __init__(
        self,
        radio: Any,
        *,
        bus: AudioBus | None = None,
        watchdog_interval: float = WATCHDOG_INTERVAL_S,
        rx_liveness_timeout: float = RX_LIVENESS_TIMEOUT_S,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._radio = radio
        self._bus: AudioBus = (
            bus if bus is not None else getattr(radio, "audio_bus", None)
        ) or AudioBus(radio)
        self._lock = asyncio.Lock()
        self._tx_unsettled = False
        self._tx_without_audio_since, self._tx_without_audio_until = None, None
        self._state = AudioSessionState.IDLE
        self._rx_subs: list[RxSubscription] = []
        self._tx_leases: list[TxLease] = []
        self._watchdog_interval = watchdog_interval
        self._rx_liveness_timeout = rx_liveness_timeout
        self._monotonic: Callable[[], float] = monotonic
        self._watchdog_task: asyncio.Task[None] | None = None
        self._rx_armed_at: float = 0.0
        self._recovering_from: AudioSessionState | None = None
        self._listeners: list[Callable[[AudioSessionEvent], None]] = []
        self._last_event: AudioSessionEvent | None = None
        self._rx_silent_reported = False
        self._rx_restore_failed_at: float | None = None
        self._rx_resume_pending = False
        # MOR-6056: a push of this RECOVERING episode is already noted —
        # its "transmit sound while the receive audio is being restored"
        # warning is in the log, and it was the episode's one push that
        # converges on a USB capture (the later ones wait for the transmit
        # leg).
        self._tx_audio_while_restoring_noted = False
        # The receive-audio silence repair loop (MOR-3401, MOR-6056): only a
        # radio implementing RxRepairRadio gets one; any other radio keeps
        # having no repair, exactly as before the loop moved here.
        self._rx_repair: RxSilenceRepair | None = (
            RxSilenceRepair(self, radio) if isinstance(radio, RxRepairRadio) else None
        )

    @property
    def state(self) -> AudioSessionState:
        return self._state

    @property
    def rx_repair_running(self) -> bool:
        """Whether the session's receive-audio repair task is in flight
        (MOR-6056). False on a radio without the repair loop (no
        :class:`~rigplane.audio.rx_repair.RxRepairRadio`)."""
        repair = self._rx_repair
        return repair is not None and repair.running

    @property
    def reported_state(self) -> AudioSessionState:
        """The state events, snapshots and the runtime payload show (MOR-6056).

        Read-only display view: the internal state machine is unchanged,
        except that RX_ONLY / RX_TX is reported as RECOVERING while
        ``_rx_resume_pending`` is set and the last event reported
        RECOVERING — a re-arm settled, but no NEW frame of the new stream
        has arrived yet, and a successful open is no proof. The first new
        frame clears ``_rx_resume_pending`` and emits ``rx_resumed``.
        """
        if (
            self._state in (AudioSessionState.RX_ONLY, AudioSessionState.RX_TX)
            and self._rx_resume_pending
            and self._last_event is not None
            and self._last_event.state is AudioSessionState.RECOVERING
        ):
            return AudioSessionState.RECOVERING
        return self._state

    @property
    def rx_demand(self) -> int:
        return len(self._rx_subs)

    @property
    def tx_demand(self) -> int:
        return len(self._tx_leases)

    @property
    def bus(self) -> AudioBus:
        """The wrapped AudioBus (fan-out; public API unchanged)."""
        return self._bus

    @property
    def last_event(self) -> AudioSessionEvent | None:
        """Most recent liveness event, or None (MOR-581)."""
        return self._last_event

    @property
    def rx_restore_failed(self) -> bool:
        """RX repair exhausted its budget without restored frames (MOR-4920)."""
        return self._rx_restore_failed_at is not None

    def mark_rx_restore_failed(self) -> None:
        """Retain the repair failure independently of embedder callbacks."""
        self._rx_restore_failed_at = self._monotonic()
        logger.warning("event=rx_audio_restore_failed RX audio could not be restored")
        self._emit("rx_restore_failed")

    def _rx_silence_detector(self) -> Any | None:
        """The RX source that owns the bit-exact-zero watchdog, or ``None``.

        Only the USB audio driver defines ``rx_silent`` (MOR-2792); LAN
        transports carry audio over the network and have no such detector.
        """
        radio = self._radio
        for candidate in (
            radio,
            getattr(radio, "_serial_audio_driver", None),
            getattr(radio, "_audio_driver", None),
        ):
            if getattr(candidate, "rx_silent", None) is not None:
                return candidate
        return None

    @property
    def rx_silent(self) -> bool:
        """True while the RX capture path reports only digital silence
        (bit-exact zeros for the watchdog window — MOR-2792).

        Delegates to the transport/driver's own silence flag when present
        (``UsbAudioDriver.rx_silent``); LAN transports with no such detector
        report False.
        """
        detector = self._rx_silence_detector()
        return bool(detector.rx_silent) if detector is not None else False

    @property
    def rx_local_device(self) -> bool:
        """True when RX audio is captured from a local OS audio device.

        That is the USB audio driver, the one RX source carrying the
        bit-exact-zero watchdog behind :attr:`rx_silent`. A LAN transport
        delivers audio over the network and reports False.
        """
        return self._rx_silence_detector() is not None

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "state": self._state.value,
            "rx_demand": len(self._rx_subs),
            "tx_demand": len(self._tx_leases),
            "setup_order": self._setup_order(),
            "bus": self._bus.stats,
        }

    # ── Liveness events (local listeners only — no telemetry) ───────────

    def add_listener(self, listener: Callable[[AudioSessionEvent], None]) -> None:
        """Register a local :class:`AudioSessionEvent` listener (idempotent)."""
        if listener not in self._listeners:
            self._listeners.append(listener)

    def remove_listener(self, listener: Callable[[AudioSessionEvent], None]) -> None:
        """Unregister a listener. No-op if not registered."""
        with contextlib.suppress(ValueError):
            self._listeners.remove(listener)

    def _emit(self, reason: str, leg: str = "rx") -> None:
        event = AudioSessionEvent(
            state=self.reported_state,
            reason=reason,
            leg=leg,
            timestamp=self._monotonic(),
        )
        self._last_event = event
        # MOR-6056: the RECOVERING episode ended (this event no longer
        # reports it) or a new one began — the transmit-while-restoring
        # push may be noted (and its warning written) once again.
        if event.state is not AudioSessionState.RECOVERING or reason == "rx_silent":
            self._tx_audio_while_restoring_noted = False
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:
                logger.warning("audio-session: event listener error", exc_info=True)

    # ── Demand API ───────────────────────────────────────────────────────

    async def subscribe_rx(self, name: str = "") -> RxSubscription:
        """Add RX demand; first subscriber arms RX (via the bus refcount).

        Raises if the radio RX leg fails to start — with the failed
        subscription fully unwound (no leaked demand, no leaked bus
        subscription).
        """
        async with self._exclusive():
            recover = self._state in (
                AudioSessionState.RECOVERING,
                AudioSessionState.FAILED,
            )
            sub = RxSubscription(self, self._bus.subscribe(name=name))
            self._rx_subs.append(sub)
            # MOR-6056: RECOVERING while the radio TRANSMITS and the bus
            # still HAS a stream — the new listener only joins the held
            # demand: the recover converge would close the dead capture
            # (both legs of the device on a shared codec) and cut the
            # transmission. The inner subscription is started on the spot;
            # the repair re-opens the dead capture once the release comes.
            # A bus WITHOUT a stream (a failed re-open) has nothing to
            # join: the ordinary path runs, as in the released version.
            holds_demand_only = (
                recover
                and self._rx_repair is not None
                and self._dead_capture_closable()
                and self._rx_repair.radio_transmitting()
                and self._bus.rx_active
            )
            try:
                if holds_demand_only:
                    await sub._inner.start()
                else:
                    await self._apply(recover=recover)
            except BaseException:
                self._rx_subs.remove(sub)
                await sub._inner.aclose()
                raise
            if recover and not holds_demand_only:
                self._emit("rx_reopened")
            return sub

    async def acquire_tx(self, owner: str = "") -> TxLease:
        """Add TX demand; arms TX in the transport-declared order.

        A held lease IS TX demand. With no RX demand the TX leg arm is
        DEFERRED at the bare-acquire edge (intent-gated; see ``_desired()``);
        it arms on the push / reestablish edges when TX intent is active. With
        RX demand present the lease converges to RX_TX in the
        transport-declared order.
        A TX start failure unwinds the lease and re-raises. A press beside
        a repair round never waits for it: it registers and returns.
        """
        radio = self._radio
        if isinstance(radio, ReceiveOnlyCapable):
            # A receive-only radio refuses transmit audio at once and holds
            # no lease; receive audio is unaffected. A radio without the
            # protocol behaves as today.
            radio.refuse_tx_if_receive_only("acquire_tx")
        lease = TxLease(self, owner)
        if self._restoring() and self._lock.locked():
            self._tx_leases.append(lease)
            lease._pending = self._tx_unsettled = True
            return lease
        async with self._exclusive():
            self._tx_leases.append(lease)
            try:
                await self._apply()
            except BaseException:
                self._tx_leases.remove(lease)
                lease._released = True
                raise
            return lease

    @contextlib.asynccontextmanager
    async def _exclusive(self) -> AsyncIterator[None]:
        """The one way to take the session lock. Transmit demand changed
        beside the holder is applied before the lock frees, after a failed
        holder too. A press whose leg cannot open loses its lease, so its
        next frame raises; a cancelled holder opens nothing — the next
        holder, at the latest the watchdog tick, applies the demand."""
        async with self._lock:
            try:
                yield
            finally:
                while self._tx_unsettled and not asyncio.current_task().cancelling():
                    self._tx_unsettled = False
                    try:
                        try:
                            await self._apply()
                        except Exception:
                            logger.warning(
                                "audio-session: transmit demand not applied",
                                exc_info=True,
                            )
                            with contextlib.suppress(Exception):
                                if self._tx_leases:
                                    await self._ensure_tx_live()
                                else:
                                    await self._disarm_tx()
                            if not self._tx_leg_live():
                                for lease in [x for x in self._tx_leases if x._pending]:
                                    self._tx_leases.remove(lease)
                                    lease._released = True
                        for lease in self._tx_leases:
                            lease._pending = False
                    except BaseException:
                        self._tx_unsettled = True
                        raise

    def _restoring(self) -> bool:
        """Whether the receive audio is being restored (MOR-6056): a
        receive listener is held, and the session reports RECOVERING or
        the repair of the episode failed and no Retry has brought the
        sound back yet.

        Without a listener nothing is being restored: ``rx_restore_failed``
        stands on for ever once the last listener left (only frames clear
        it), and read as "restoring" it swallowed for good the transmit
        error of a transmit-only client.
        """
        return bool(self._rx_subs) and (
            self.reported_state is AudioSessionState.RECOVERING
            or self._rx_restore_failed_at is not None
        )

    def _dead_capture_closable(self) -> bool:
        """The radio offers the typed ``DeadAudioCaptureClosable`` surface
        (a USB capture): the one the silence repair is offered to and the
        one whose stream a push can re-open. A network radio does not, and
        keeps its path of before MOR-6056."""
        return isinstance(self._radio, DeadAudioCaptureClosable)

    def _rx_arm_in_startup_grace(self) -> bool:
        """A recovery episode was declared, the receive leg has just been
        re-armed — the state machine left RECOVERING but still REPORTS it
        (``_rx_resume_pending``, no frame of the new stream yet) — and the
        arm is younger than the liveness window (MOR-6056).

        That is the reconnect tail that won the lock race against a waiting
        repair round: its stream has had no time to prove itself with a
        frame, and tearing it down now would burn a repair attempt closing
        a healthy stream. If frames still do not come, the watchdog
        declares the silence again once the window has passed and the
        repair is offered once more, the episode budget intact. A session
        that never declared the silence (a fresh subscribe, a hand-emitted
        ``rx_silent``) does not report RECOVERING and is never yielded to.
        Only a radio with the typed dead-capture surface (a USB capture)
        is yielded to — a network radio keeps its repair path of before.
        """
        return (
            self._dead_capture_closable()
            and self._state in (AudioSessionState.RX_ONLY, AudioSessionState.RX_TX)
            and self.reported_state is AudioSessionState.RECOVERING
            and self._monotonic() - self._rx_armed_at < self._rx_liveness_timeout
        )

    def _note_tx_audio_while_restoring(
        self, owner: str, never_waits: bool = False
    ) -> bool:
        """Note a :meth:`TxLease.push` while the sound is being restored;
        True when it is the FIRST push of the episode (MOR-6056).

        The first push of an episode writes the one warning — transmit
        sound arrived while the receive audio is being restored — on every
        radio, and is the one that converges on a USB capture; every later
        push of the episode is dropped there unless the transmit leg is
        live. A network radio converges on every push. The press is never
        refused or delayed for it: the warning is only the trace. One flag
        carries both facts of the episode, cleared in :meth:`_emit` where an
        episode ends (an event that no longer reports RECOVERING) or a new
        one begins (``rx_silent``).
        """
        self._mark_tx_without_audio()
        if self._tx_audio_while_restoring_noted:
            return False
        self._tx_audio_while_restoring_noted = True
        # A first frame dropped beside the held lock leaves the demand
        # unsettled, so the holder applies it once on its way out.
        self._tx_unsettled |= never_waits and self._lock.locked()
        logger.warning(
            "event=tx_audio_while_restoring owner=%s transmit sound from this "
            "source arrived while the receive audio is being restored: the "
            "radio transmits without the sound from this source until the "
            "audio is back",
            owner,
        )
        return True

    def _mark_tx_without_audio(self) -> None:
        if self._rx_repair is None or not self._restoring() or self._tx_leg_live():
            return
        if not self._rx_repair.radio_transmitting():
            return
        self._tx_without_audio_since = self._tx_without_audio_since or self._monotonic()
        self._tx_without_audio_until = self._monotonic()

    def _flush_tx_without_audio(self) -> None:
        since, repair = self._tx_without_audio_since, self._rx_repair
        if since is None or repair is None:
            return
        until = self._tx_without_audio_until
        if repair.radio_transmitting():
            until = self._monotonic()
        if until is None or (self._tx_leases and not self._tx_leg_live()):
            return
        self._tx_without_audio_since = self._tx_without_audio_until = None
        logger.warning(
            "event=tx_without_audio_during_rx_repair seconds=%.1f", until - since
        )

    async def _converge_for_push(self) -> None:
        """Converge the TX leg for a held-lease :meth:`TxLease.push`.

        A held lease IS TX demand: if the observed transport TX leg is not
        live, drive convergence (which arms TX) so the frame is accepted —
        converges, never rejects. Guarded on a held lease so a push from a
        fully-released session still hits the transport's own
        ``AudioNotStartedError`` rather than silently arming.
        """
        async with self._exclusive():
            if self._tx_leases and not self._tx_leg_live():
                await self._converge(tx_active=True)
                # MOR-6056: the converge may have opened a new stream (an
                # exclusive codec re-opens its duplex, receive included) —
                # silence is measured from THIS arm, not from the round
                # before it, or the watchdog declares a fresh stream silent
                # and the repair closes it again. A network radio's converge
                # opens no stream: its reference stays.
                if self._dead_capture_closable():
                    self._rx_armed_at = self._monotonic()
                await self._sync_watchdog()

    async def _release_rx(self, sub: RxSubscription) -> None:
        async with self._exclusive():
            if sub not in self._rx_subs:
                return
            self._rx_subs.remove(sub)
            # Hand the just-removed subscription to reconcile so its bus
            # ``aclose`` (which stops radio RX when it is the last subscriber)
            # is ordered relative to TX disarm/arm — never closing RX from a
            # TRANSMITTING transport (MOR-574), including the RX_TX → TX_ONLY
            # edge where TX is briefly re-armed.
            try:
                # Orders TX-down-before-RX when demand hits zero (MOR-574).
                await self._apply(closing_rx=sub)
            finally:
                # Idempotent: reconcile already closed it at the correct
                # point for TX-held transitions; this covers every other path.
                await sub._inner.aclose()

    async def _release_tx(self, lease: TxLease) -> None:
        if lease._released:
            return
        if self._restoring() and self._lock.locked():
            self._tx_leases.remove(lease)
            lease._released = True
            self._tx_unsettled = True
            return
        async with self._exclusive():
            if lease not in self._tx_leases:
                lease._released = True
                return
            self._tx_leases.remove(lease)
            lease._released = True
            await self._apply()

    # ── Desired-state reconciliation (single lock holder) ────────────────

    def _desired(self, *, tx_active: bool = False) -> AudioSessionState:
        """Desired session state — a PURE function of declared demand.

        Reads ONLY the demand counters and the OBSERVED TX leg; NEVER
        ``self._state`` (so it cannot lie after a transport rebuild). A held ``TxLease`` IS TX demand.

        | rx | tx | TX intent* | desired  |
        |----|----|------------|----------|
        |  0 |  0 |  any       | IDLE     |
        | >0 |  0 |  any       | RX_ONLY  |
        | >0 | >0 |  any       | RX_TX    |
        |  0 | >0 |  active    | TX_ONLY  |
        |  0 | >0 |  inactive  | IDLE     |  (bare lease: the arm is deferred)

        \\*TX-only is a lease with no RX (the web page with receive sound off,
        FT8/WSJT-X over the companion), the same for every transport. Its arm
        is intent-gated by ``tx_active`` — the observed TX leg liveness, OR forced True on the push / reestablish
        edges (a held lease that has pushed / survived an outage IS active
        intent). This preserves the bridge/poller "TX-lease-first, then RX"
        order (MOR-556): a bare ``acquire_tx`` with no RX yet does not arm a
        lone TX leg (``tx_active`` False), so RX arriving next converges
        straight to RX_TX without a TX flap. It is still PURE — a function of
        the demand counters and the OBSERVED TX leg (never ``self._state``) —
        so it cannot lie after a rebuild.

        RECOVERING / FAILED are transient transport-owned overlays and are
        never returned here.
        """
        rx = bool(self._rx_subs)
        tx = bool(self._tx_leases)
        if rx and tx:
            return AudioSessionState.RX_TX
        if rx:
            return AudioSessionState.RX_ONLY
        active = tx_active or self._tx_leg_live()
        if tx and active:
            return AudioSessionState.TX_ONLY
        return AudioSessionState.IDLE

    def _tx_leg_live(self) -> bool:
        """Observed transport TX state — NEVER ``self._state``.

        Reads the transport's coarse TX state, never ``self._state``. The
        production radio wraps the stream, so the observed state lives on
        ``radio._audio_stream.state`` (``AudioState.TRANSMITTING``); the test
        doubles expose it directly (``LanLikeRadio.state == "transmitting"``,
        ``ExclusiveUsbRadio.tx_running``, ``_StrictExclusiveRadio.tx_live``).
        This is what makes ``_converge`` recovery-safe: after a transport
        rebuild the leg reads down even when ``self._state`` still says
        TX_ONLY.
        """
        st = getattr(self._radio, "state", None)
        if st is None:
            stream = getattr(self._radio, "_audio_stream", None)
            st = getattr(stream, "state", None)
        if st is not None:
            return str(getattr(st, "value", st)).lower() == "transmitting"
        if hasattr(self._radio, "tx_live"):
            return bool(self._radio.tx_live)
        if hasattr(self._radio, "tx_running"):
            return bool(self._radio.tx_running)
        # Serial / USB backends route audio through a UsbAudioDriver that owns
        # the coarse TX-leg state; the radio itself exposes no stream. Observe
        # the driver's tx_running directly (read-only).
        for attr in ("_serial_audio_driver", "_audio_driver"):
            driver = getattr(self._radio, attr, None)
            if driver is not None:
                return bool(getattr(driver, "tx_running", False))
        return False

    def _setup_order(self) -> _SetupOrder:
        order = getattr(self._radio, "audio_setup_order", "rx_first")
        if order not in _VALID_SETUP_ORDERS:
            logger.warning(
                "audio-session: unknown audio_setup_order %r — using rx_first",
                order,
            )
            return "rx_first"
        return cast(_SetupOrder, order)

    async def _apply(
        self, *, closing_rx: RxSubscription | None = None, recover: bool = False
    ) -> None:
        try:
            await self._converge(closing_rx=closing_rx, recover=recover)
            if recover:
                self._rx_armed_at = self._monotonic()
        finally:
            if self._state is not AudioSessionState.RECOVERING:
                self._recovering_from = None
            self._flush_tx_without_audio()
            await self._sync_watchdog()

    async def _converge(
        self,
        *,
        closing_rx: RxSubscription | None = None,
        recover: bool = False,
        tx_active: bool = False,
    ) -> None:
        """Drive the transport to ``_desired()``. Idempotent; the SOLE arming
        site for every edge (acquire, release, subscribe, push, mode-change,
        reestablish, recovery).

        Reconciles against OBSERVED transport leg liveness — ``bus.rx_active``
        and ``_tx_leg_live()`` — never ``self._state``, so it is correct after
        a transport rebuild (reestablish) and after any prior partial
        transition. Preserves the MOR-556/559/574 ordering by delegating
        RX_TX entry to ``_enter_rx_tx`` and stopping TX before RX on teardown.

        ``tx_active=True`` (push / reestablish edges): a held lease that has
        pushed or survived an outage IS active TX intent, so the lone TX leg
        is (re-)armed into TX_ONLY. Demand edges leave it False, deferring a
        bare-lease tx-only arm so the bridge's lease-then-RX order does not
        flap TX (MOR-556).

        ``recover=True`` (the reestablish edge): the transport was rebuilt
        underneath the bus, so its ``rx_active`` flag is stale — force a fresh
        RX re-attach via ``bus.restart_rx`` instead of the join-if-live
        ``_arm_rx``, surfacing a dead-RX re-arm to the caller.
        """
        order = self._setup_order()
        # MOR-6056: the last listener leaving while RECOVERING was REPORTED
        # emits one event with the state it leaves behind, so no later
        # snapshot replays a stale "recovering" line.
        was_reported_recovering = self.reported_state is AudioSessionState.RECOVERING
        if (
            order != "rx_first"
            and self._tx_leases
            and not self._rx_subs
            and (recover or was_reported_recovering)
        ):
            # MOR-7119: with no listener left nothing watches the shared
            # stream, and a dead one still reads as a live TX leg that takes
            # frames. Closed here on the frames' verdict, it is opened anew
            # by the recovery or by the next push.
            await self._bus.close_dead_rx()
        desired = self._desired(tx_active=tx_active or recover)
        # Teardown disarm hint: the TX leg is down only when OBSERVED down AND
        # the session never recorded a TX-bearing state. ``self._state`` is a
        # reliable record of what WE armed (never read for ARMING decisions —
        # that stays pure/observed — only to drive an idempotent stop_tx on
        # transports whose TX leg cannot be observed, e.g. a bare mock radio).
        tx_up = self._tx_leg_live() or self._state in (
            AudioSessionState.RX_TX,
            AudioSessionState.TX_ONLY,
        )

        if desired is AudioSessionState.IDLE:
            if tx_up:
                await self._disarm_tx()  # MOR-574: TX down BEFORE RX drops
            await self._drop_rx(closing_rx)
            self._state = AudioSessionState.IDLE
            self._rx_resume_pending = False
            if was_reported_recovering:
                self._emit("rx_idle")
        elif desired is AudioSessionState.TX_ONLY:
            # TX demand, no RX. Shed any RX first (TX-down then RX-drop if a
            # TX leg is up — MOR-574), then arm TX alone. Where RX rides the
            # running TX leg it just leaves: stopping TX there would re-open
            # the device in the middle of a transmission (MOR-7119).
            if self._rx_subs or closing_rx is not None:
                if tx_up and order == "rx_first":
                    await self._disarm_tx()
                await self._drop_rx(closing_rx)
            await self._ensure_tx_live()
            self._state = AudioSessionState.TX_ONLY
            self._rx_resume_pending = False
            if was_reported_recovering:
                self._emit("rx_idle")
        elif desired is AudioSessionState.RX_ONLY:
            if tx_up:
                await self._disarm_tx()  # MOR-574: TX down before RX work
                if order in _REARM_RX_AFTER_TX_DROP:
                    await self._bus.restart_rx()
            elif recover:
                await self._rearm_rx()  # forced re-attach after a rebuild
            else:
                await self._arm_rx()  # may raise → caller unwinds
            self._state = AudioSessionState.RX_ONLY
        else:  # RX_TX
            # _enter_rx_tx owns its terminal state: it settles at RX_ONLY on a
            # deferred-arm TX failure (no demanding caller), else RX_TX.
            await self._enter_rx_tx(order, recover=recover)

    async def _ensure_tx_live(self) -> None:
        """Idempotent ``start_tx`` against the OBSERVED transport TX leg."""
        if self._tx_leg_live():
            return
        try:
            await self._radio.start_tx()
        except AudioAlreadyStartedError:
            logger.debug("audio-session: TX already live on converge", exc_info=True)

    async def _enter_rx_tx(self, order: _SetupOrder, *, recover: bool = False) -> None:
        # On the recover edge the bus rx_active flag is stale (transport was
        # rebuilt underneath it): treat RX as down and force a fresh re-arm,
        # so RX_TX recovery runs the clean from-scratch ordering.
        rx_live = self._bus.rx_active and not recover
        arm_rx = self._rearm_rx if recover else self._arm_rx
        restoring = self._restoring()
        newcomer = any(not sub._inner.active for sub in self._rx_subs)
        # A failed or missing receive leg never stops, delays or closes a
        # transmit leg that can work by itself — one rule for every radio.
        if restoring and not (recover or rx_live or newcomer):
            await self._ensure_tx_live()
            return
        if recover:
            # MOR-6056: the FRAMES say whether the stream is live. A dead
            # duplex still reads as a live TX leg; closed FIRST, both legs,
            # the round takes the from-scratch branch below — the TX leg up
            # once and receive joining it — instead of stop-TX (a plain
            # stream back), the re-arm closing that and opening another,
            # then the duplex: three device opens, and a frame of a
            # temporary stream reading as restored sound. Nothing is closed
            # while frames are fresh; a radio without the typed close keeps
            # the path of today.
            # A late listener closes nothing then: only the TX leg is up.
            tx_alone = self._tx_leg_live() and not self._bus.rx_active
            # Known limitation (MOR-6267): a round may close a held output.
            closed = not (newcomer and tx_alone) and await self._bus.close_dead_rx()
            self._mark_tx_without_audio()
            if not closed and self._dead_capture_closable() and self._tx_leg_live():
                # MOR-6056: nothing was closed because the frames are
                # fresh, and the transmit leg is live — the stream under
                # them is healthy (the silence repair already opened it;
                # this is the backend's own reconnect tail, late to the
                # lock). The stop_tx / re-arm / start_tx of the branch
                # below would close and re-open that stream — twice on a
                # shared codec — and cut the transmission on the way. The
                # frames-decide re-arm alone asks the driver itself: an
                # already-started driver with fresh frames is left as it
                # is (nothing opens), a driver STOPPED by the link loss is
                # started (one open) — ``bus.rx_active`` is stale then, so
                # it cannot be the test.
                await self._rearm_rx()
                self._state = AudioSessionState.RX_TX
                return
        else:
            closed = False
        # Derive the entry sub-case from OBSERVED liveness (not self._state),
        # so the preserved MOR-556/559/574 call sequences are correct after a
        # transport rebuild. The actual start_*/stop_* sequences below are
        # copied verbatim from the pre-reconciler _enter_rx_tx.
        tx_live = self._tx_leg_live()
        if tx_live and rx_live:
            # Already RX_TX: a repeat demand edge (a second sub/lease) joins
            # the live legs idempotently — no re-arm, no double-start.
            await self._arm_rx()  # new subscribers join the live RX leg
            self._state = AudioSessionState.RX_TX
            return
        if tx_live and not rx_live:
            # TX_ONLY: the TX leg is already up and RX demand just arrived.
            # The LAN ``start_rx`` requires the stream's IDLE baseline, so RX cannot join while the
            # stream is TRANSMITTING — drop TX, arm RX, then re-arm TX (the
            # same clean rx_first ordering used from IDLE). RX is brief-gap
            # free for the operator since no RX subscriber existed yet anyway.
            # The disarm is skipped only where receive joins the running
            # transmit stream: the transports whose declared order is "TX leg
            # up before RX joins" (MOR-7119), and the typed USB capture
            # surface during a repair. A LAN stream cannot, so it keeps the
            # released down-up-up order.
            joins_tx = (order != "rx_first" and not recover) or (
                restoring and self._dead_capture_closable()
            )
            if not joins_tx:
                await self._disarm_tx()
            await arm_rx()
            if joins_tx:
                self._rx_armed_at = self._monotonic()
            else:
                await self._radio.start_tx()
            self._state = AudioSessionState.RX_TX
            return
        if not tx_live and not rx_live:
            # Reached only via subscribe_rx (TX demand was deferred at
            # IDLE), so a TX arm failure here has no demanding caller to
            # raise to: log, settle at RX_ONLY, keep the leases — the next
            # demand edge retries (the step-20 recovery loop owns more).
            # MOR-6056: after the close of a dead USB capture the TX leg
            # goes up first whatever the descriptor says — the close retired
            # the driver's device selection, and the descriptor derives
            # ``rx_first`` from that cold cache until the next device open,
            # while ``start_tx`` itself opens the one duplex stream.
            if order == "rx_first" and not closed:
                await arm_rx()
                try:
                    await self._radio.start_tx()
                except Exception:
                    logger.warning(
                        "audio-session: deferred TX arm failed — RX_ONLY",
                        exc_info=True,
                    )
                    self._state = AudioSessionState.RX_ONLY
                    return
            else:  # "tx_first" / "atomic": TX leg up before RX joins
                try:
                    await self._radio.start_tx()
                except Exception:
                    logger.warning(
                        "audio-session: deferred TX arm failed — RX_ONLY",
                        exc_info=True,
                    )
                    await arm_rx()
                    self._state = AudioSessionState.RX_ONLY
                    return
                try:
                    await arm_rx()
                except BaseException:
                    if not restoring:
                        await self._disarm_tx()  # never leave TX without RX
                    raise
        elif order == "rx_first":  # RX_ONLY → RX_TX, RX already up
            await self._radio.start_tx()
        else:
            # RX_ONLY → RX_TX on an exclusive/tx-first transport: tear the
            # RX leg down, arm TX, re-arm RX onto the running TX leg (the
            # MOR-559 live-validated order). The bus keeps its subscribers
            # throughout; ``restart_rx`` re-arms with the bus's own
            # callback — also on TX-arm failure, so RX demand never
            # strands (the failure propagates to the acquiring caller).
            await self._radio.stop_rx()
            try:
                await self._radio.start_tx()
            finally:
                await self._bus.restart_rx()
        self._state = AudioSessionState.RX_TX

    async def _arm_rx(self) -> None:
        """Start any not-yet-active bus subscriptions; verify RX is live.

        The bus swallows radio RX-start failures (``rx_active`` stays
        False) — surface them to the demanding subscriber instead.
        """
        for sub in self._rx_subs:
            if not sub._inner.active:
                await sub._inner.start()
        if self._rx_subs and not self._bus.rx_active:
            raise RuntimeError(
                "radio RX failed to start for the session subscription "
                "(AudioBus.rx_active is False after subscribe); see "
                "'audio-bus: failed to start RX' in the log"
            )

    async def _rearm_rx(self) -> None:
        """Force a fresh RX re-attach after a transport rebuild (recover edge).

        Unlike :meth:`_arm_rx` (which joins an already-live leg), this drives
        ``bus.restart_rx`` so the bus callback is re-wired onto the rebuilt
        transport regardless of the bus's stale ``rx_active`` flag. Surfaces a
        dead-RX re-arm to the caller so recovery can report FAILED. This is
        the repair-round re-arm: the frames decide whether a stream the
        transport still calls started is live (MOR-6056).
        """
        await self._bus.restart_rx(frames_decide=True)
        if self._rx_subs and not self._bus.rx_active:
            raise RuntimeError(
                "radio RX failed to re-establish after reconnect "
                "(AudioBus.rx_active is False after re-arm); see "
                "'audio-bus: failed to re-arm RX' in the log"
            )
        await self._arm_rx()

    async def _disarm_tx(self) -> None:
        try:
            await self._radio.stop_tx()
        except Exception:
            logger.debug("audio-session: stop TX error", exc_info=True)

    async def _drop_rx(self, closing_rx: RxSubscription | None = None) -> None:
        # Close any still-registered subs AND the subscription handed in by
        # ``_release_rx`` (already removed from ``_rx_subs``), so the bus
        # ``stop_rx`` is ordered after TX disarm on TX-held transitions
        # rather than firing later from ``_release_rx``'s finally while the
        # transport is TRANSMITTING (MOR-574).
        for sub in list(self._rx_subs):
            await sub._inner.aclose()
        self._rx_subs.clear()
        if closing_rx is not None:
            await closing_rx._inner.aclose()

    # ── Reconnect re-establishment (MOR-586, ADR §3.4 rule 4) ────────────

    async def reestablish(
        self, *, is_current: Callable[[], bool] | None = None
    ) -> None:
        """Re-arm the radio RX/TX legs from LIVE demand after a reconnect.

        The radio-side reconnect (``runtime/_audio_recovery.py``) rebuilds
        the audio transport underneath the session: demand handles (bus
        subscriptions, TX leases) survive the outage, but the radio's RX
        callback and TX leg do not. The target state is derived from the
        CURRENT demand counters — never from a pre-disconnect snapshot —
        so demand dropped during the outage stays dropped, and the re-arm
        runs in the transport-declared order under the session lock.
        Idempotent: already-live legs are benign typed no-ops. A reconnect
        can supply an ownership check to skip work queued on a retired link.

        Raises:
            RuntimeError: when demanded RX fails to come back live, so the
                recovery caller can surface FAILED. Demand is preserved —
                the next reconnect or demand edge retries.
        """
        async with self._exclusive():
            if is_current is None or is_current():
                await self._reestablish_locked()

    async def _reestablish_locked(self) -> None:
        self._recovering_from = None
        self._rx_resume_pending = bool(self._rx_subs)
        await self._apply(recover=True)

    # ── Health watchdog (MOR-581 — surface only, recovery is step 20) ────

    async def _sync_watchdog(self) -> None:
        """Run the watchdog while RX should flow; on return to IDLE the task
        is cancelled AND awaited — no leaked task (MOR-567 conformance)."""
        task = self._watchdog_task
        if self._state in _WATCHED_STATES:
            if task is None or task.done():
                # Silence is measured from this arm point until the first
                # heartbeat ("starting" — the MOR-559 verified-start idea).
                self._rx_armed_at = self._monotonic()
                self._watchdog_task = asyncio.get_running_loop().create_task(
                    self._watchdog_loop(), name="audio-session-watchdog"
                )
        elif task is not None:
            self._watchdog_task = None
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _watchdog_loop(self) -> None:
        """Liveness loop — reads ONLY the bus heartbeat (MOR-564)."""
        while True:
            await asyncio.sleep(self._watchdog_interval)
            async with self._exclusive():
                self._check_liveness_locked()

    def _check_liveness_locked(self) -> None:
        now = self._monotonic()
        last = self._bus.last_rx_frame_monotonic
        failed_at = self._rx_restore_failed_at
        if (
            (self._state is AudioSessionState.RECOVERING or failed_at is not None)
            and last is not None
            and now - last < self._rx_liveness_timeout
            # A heartbeat buffered before the FAILED verdict cannot clear it.
            and (failed_at is None or last > failed_at)
        ):
            self._rx_restore_failed_at = None
            self._rx_resume_pending = False
            self._recovering_from = None
            self._state = self._desired()
            logger.info("audio-session: RX frames resumed — %s", self._state.value)
            self._emit("rx_resumed")
        elif self._state in (AudioSessionState.RX_ONLY, AudioSessionState.RX_TX):
            # Reference = the later of the last heartbeat and the arm point, so
            # a stale stamp from a previous run never false-positives a freshly
            # armed (still "starting") RX leg.
            ref = self._rx_armed_at if last is None else max(last, self._rx_armed_at)
            if now - ref >= self._rx_liveness_timeout:
                self._rx_resume_pending = True
                self._recovering_from = self._state
                self._state = AudioSessionState.RECOVERING
                logger.warning("audio-session: RX silent %.1fs — RECOVERING", now - ref)
                self._emit("rx_silent")
            elif (
                self._rx_resume_pending
                and last is not None
                and last >= self._rx_armed_at
            ):
                self._rx_resume_pending = False
                self._emit("rx_resumed")
        # MOR-6056, one rule: while the session is RECOVERING the watchdog
        # offers the silence repair on every tick. ``offer_repair`` itself
        # refuses while a task runs, the budget is spent, the link is down
        # or a newer connection owns the radio, so the offer is harmless
        # and nothing can be forgotten: silence seen during a loss, a
        # failed restart, a task of an old connection, the end of a
        # transmission. Only the typed USB-capture surface qualifies (the
        # same gate ``AudioBus.restart_rx`` applies to the dead-stream
        # close); network radios keep their edge-triggered path exactly as
        # before.
        if (
            self._state is AudioSessionState.RECOVERING
            and self._rx_subs
            and self._rx_repair is not None
            and self._dead_capture_closable()
        ):
            self._rx_repair.offer_repair()
        # MOR-2792: surface digital-silence edges on the same loop (the USB
        # driver's frame watchdog owns detection; this only publishes edges).
        silent = self.rx_silent
        if silent != self._rx_silent_reported:
            self._rx_silent_reported = silent
            self._emit("rx_digital_silence" if silent else "rx_audio_signal")
