"""Receive-audio silence repair loop (MOR-3401, MOR-6056).

Owns the bounded repair that rebuilds the audio transport when the
:class:`~rigplane.audio.session.AudioSession` liveness watchdog reports
``rx_silent`` while the radio link stays healthy. The loop used to live on
``CoreRadio``; it moved here so every radio class whose session supports it
shares the one implementation. The radio contributes only facts and actions
through :class:`RxRepairRadio`; every episode, budget and ordering decision
stays in :class:`RxSilenceRepair`. A radio that does not provide the
protocol members simply gets no repair loop on its session.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from rigplane.audio.session import AudioSession

logger = logging.getLogger(__name__)

__all__ = ["RxRepairRadio", "RxSilenceRepair"]


@runtime_checkable
class RxRepairRadio(Protocol):
    """Facts and actions the RX silence-repair loop needs from a radio.

    Carries facts, not decisions: the loop alone decides when an episode
    opens, when the budget is spent, and when preconditions hold.
    """

    def rx_repair_link_up(self) -> bool:
        """Whether the radio link is up (CONNECTED).

        A plain method, not a property: on Python 3.11 ``isinstance()``
        against this runtime-checkable protocol evaluates property getters,
        so a session created before the radio's connection fields exist
        (a radio built without ``__init__``) would be born with no repair
        loop. A method is never evaluated by ``isinstance`` (MOR-6056).
        """
        ...

    def rx_repair_connection_generation(self) -> tuple[int, int]:
        """The connection generation as a ``(civ_epoch, owner_stop_epoch)``
        pair.

        The loop compares the pair only for equality, except that a new
        episode's "epoch moved" check reads ``[0]`` (the CI-V epoch) alone.
        A plain method for the same ``isinstance`` reason as
        :meth:`rx_repair_link_up`.
        """
        ...

    def rx_repair_transmitting(self) -> bool:
        """Whether the radio is transmitting (PTT, managed TX intent, or
        recent TX frames)."""
        ...

    async def rx_repair_teardown_transport(self) -> None:
        """Tear down the audio transport."""
        ...

    async def rx_repair_rebuild_transport(self) -> None:
        """Rebuild the audio transport without re-establishing demand."""
        ...

    def rx_repair_tx_admission(self) -> AbstractAsyncContextManager[Any]:
        """The TX admission lock as an async context manager."""
        ...

    def rx_repair_report_failed(self) -> None:
        """Report a failed recovery (FAILED) to the radio's owner."""
        ...

    async def rx_repair_wait_device_list(self) -> None:
        """Wait out the USB device-list read the radio's audio driver runs.

        A driver still reading the OS device list fails every device open
        with "list not ready", so the loop waits the read out instead of
        burning an attempt against it. Bounded per joined read by the
        reader's own timeout; never starts a read, never raises. A radio
        without such a list (a network radio) returns at once.
        """
        ...


class RxSilenceRepair:
    """The bounded receive-audio silence repair loop (MOR-3401).

    One instance per :class:`~rigplane.audio.session.AudioSession`; the
    session owns it and supplies the lock, the RX demand, the bus heartbeat
    and the re-establish step. The radio is reached only through
    :class:`RxRepairRadio`.
    """

    # Audio-only silence repair (MOR-3401): rebuild the audio transport when
    # the ``rx_silent`` liveness signal fires while the link stays healthy.
    # Bounded per silence episode, with these backoff delays between the
    # attempts (1 s before attempt 2, 2 s before attempt 3).
    _LAN_AUDIO_SILENCE_REPAIR_ATTEMPTS: int = 3
    _LAN_AUDIO_SILENCE_REPAIR_BACKOFF_S: tuple[float, ...] = (1.0, 2.0)

    def __init__(self, session: AudioSession, radio: RxRepairRadio) -> None:
        self._session = session
        self._radio = radio
        # Single-flight audio-silence repair task (MOR-3401); None when idle.
        self._audio_silence_repair_task: asyncio.Task[None] | None = None
        # Spent silence-repair attempts in the current episode (MOR-3401):
        # EVERY round consumes one, failed or successful — only real RX
        # frames (or a new CI-V epoch) close the episode. Reset on
        # ``rx_resumed`` and on a new connect.
        self._audio_silence_repair_attempts: int = 0
        # Silence-episode markers (MOR-3401 r3): the CI-V epoch the episode
        # began in, the bus RX heartbeat then, and the heartbeat as of the
        # last settled point (episode open or last task end). A later
        # ``rx_silent`` opens a new episode only if frames arrived since
        # the baseline settled or the epoch moved; a successful round never
        # touches these. Measuring from the settled baseline (not from each
        # attempt start) absorbs one buffered pre-death frame landing
        # mid-task: it must neither stop the task nor reopen the episode.
        self._audio_silence_repair_episode_epoch: int | None = None
        self._audio_silence_repair_episode_start_heartbeat: float | None = None
        self._audio_silence_repair_baseline_heartbeat: float | None = None
        # Monotonic time the last repair-round teardown completed (MOR-3401
        # r3): the teardown itself flushes jitter-buffered pre-death frames
        # into the bus, so only heartbeats NEWER than this prove audio
        # really flows again.
        self._audio_silence_repair_teardown_completed: float | None = None
        # Why the last offer was refused (MOR-6056): the watchdog offers the
        # repair on every tick while RECOVERING, so the "not started" line
        # logs only when the reason CHANGES, never on every tick.
        self._offer_refusal_reason: str | None = None

    @property
    def running(self) -> bool:
        """Whether a repair task is in flight: it exists and is not done."""
        task = self._audio_silence_repair_task
        return task is not None and not task.done()

    def handle_session_event(self, reason: str) -> None:
        """React to an :class:`AudioSession` liveness event (MOR-3401).

        Schedules ONE bounded repair task per ``rx_silent`` episode, where
        an episode is defined by REAL RX frames — not by call success. The
        observable is the bus RX heartbeat
        (``AudioBus.last_rx_frame_monotonic``, the same timestamp
        ``AudioSession._check_liveness_locked`` reads): a later
        ``rx_silent`` opens a NEW episode with a fresh budget only if an RX
        frame arrived since the baseline settled (episode open or last task
        end), or the CI-V epoch moved since the episode began; otherwise
        it is the SAME episode and the attempt count continues. Measuring
        from the settled baseline absorbs one buffered pre-death frame
        landing mid-task. A round whose ``reestablish()`` succeeds
        therefore never resets the budget, so a leg that re-arms but stays
        frameless still caps
        at 3 attempts with one FAILED instead of looping forever. A second
        ``rx_silent`` while the task runs schedules nothing.
        An explicit client ``rx_reopened`` starts a fresh episode too.
        ``rx_resumed`` is itself frame-based so it still ends the episode,
        but only once its repair task is done: a stray resumed edge (e.g. a
        buffered frame landing mid-repair) must not fund an extra round.
        """
        if reason in ("rx_resumed", "rx_reopened"):
            task = self._audio_silence_repair_task
            if task is None or task.done():
                self._reset_audio_silence_repair_episode()
            return
        if reason != "rx_silent":
            return
        self.offer_repair()

    def offer_repair(self) -> None:
        """Admit automatic repair against the existing episode and demand.

        The one entry point for every automatic trigger (MOR-6056): the
        ``rx_silent`` edge AND the session watchdog's per-tick offer while
        RECOVERING. Every refusal lives here — a task already running, the
        episode budget spent, the link down, a newer connection owning the
        radio — so an offer is always safe and nothing can be forgotten.

        A spent budget is refused once the episode's failure is on
        record, and while the radio transmits (the release never waits
        for audio work; the per-tick offer comes again after it). When
        neither holds — the last task ended without a verdict because
        the link went silent or the demand dropped in its wait for
        frames after the last attempt — the task is started again for
        the same episode: its loop is skipped on the spent budget and
        its last part reports the failure once (MOR-6056). Without this
        the offer refused for ever: no audio, no failure, "restoring"
        without end.
        """
        task = self._audio_silence_repair_task
        if task is not None and not task.done():
            return
        heartbeat = self._silence_repair_rx_heartbeat()
        frames_since_settled = (
            heartbeat is not None
            and heartbeat != self._audio_silence_repair_baseline_heartbeat
        )
        civ_epoch, owner_stop_epoch = self._radio.rx_repair_connection_generation()
        epoch_moved = civ_epoch != self._audio_silence_repair_episode_epoch
        if (
            self._audio_silence_repair_attempts == 0
            or frames_since_settled
            or epoch_moved
        ):
            self._audio_silence_repair_attempts = 0
            self._audio_silence_repair_episode_epoch = civ_epoch
            self._audio_silence_repair_episode_start_heartbeat = heartbeat
            self._audio_silence_repair_baseline_heartbeat = heartbeat
        if self._silence_repair_budget_spent():
            if (
                not self._session.rx_restore_failed
                and not self._radio.rx_repair_transmitting()
                and self._silence_repair_episode_current(civ_epoch, owner_stop_epoch)
            ):
                self._offer_refusal_reason = None
                self._start_audio_silence_repair()
            else:
                self._log_offer_refusal("the episode's attempt budget is spent")
            return
        if not self._silence_repair_episode_current(civ_epoch, owner_stop_epoch):
            self._log_offer_refusal(
                "no held RX demand, the link is down, or a newer connection "
                "owns the radio"
            )
            return
        self._offer_refusal_reason = None
        self._start_audio_silence_repair()

    def _log_offer_refusal(self, reason: str) -> None:
        """Log why an offer was refused — once per reason change (MOR-6056).

        The watchdog offers on every tick while RECOVERING; a refused offer
        must not log every tick.
        """
        if reason == self._offer_refusal_reason:
            return
        self._offer_refusal_reason = reason
        logger.info("audio-silence repair not started: %s", reason)

    async def retry(self, *, wait: bool = True) -> bool:
        """Start or join the bounded repair (the ``retry_audio`` body)."""
        civ_epoch, owner_stop_epoch = self._radio.rx_repair_connection_generation()
        if not self._silence_repair_preconditions_ok(civ_epoch, owner_stop_epoch):
            return False
        task = self._audio_silence_repair_task
        if task is None or task.done():
            self._reset_audio_silence_repair_episode()
            task = self._start_audio_silence_repair()
        if wait:
            await asyncio.shield(task)
        return True

    def on_new_connection(self) -> None:
        """A new connect starts a fresh audio-silence episode (MOR-3401):
        a repair budget exhausted on the old connection is forgotten."""
        self._audio_silence_repair_attempts = 0
        self._audio_silence_repair_episode_epoch = None
        self._audio_silence_repair_episode_start_heartbeat = None
        self._audio_silence_repair_baseline_heartbeat = None
        self._audio_silence_repair_teardown_completed = None

    async def cancel(self) -> None:
        """Cancel a repair task still in flight (owner ``disconnect()``)."""
        repair_task = self._audio_silence_repair_task
        self._audio_silence_repair_task = None
        if repair_task is not None and not repair_task.done():
            repair_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await repair_task

    def _reset_audio_silence_repair_episode(self) -> None:
        self._audio_silence_repair_attempts = 0
        self._audio_silence_repair_episode_epoch = (
            self._radio.rx_repair_connection_generation()[0]
        )
        heartbeat = self._silence_repair_rx_heartbeat()
        self._audio_silence_repair_episode_start_heartbeat = heartbeat
        self._audio_silence_repair_baseline_heartbeat = heartbeat
        self._audio_silence_repair_teardown_completed = None

    def _start_audio_silence_repair(self) -> asyncio.Task[None]:
        civ_epoch, owner_stop_epoch = self._radio.rx_repair_connection_generation()
        task = asyncio.get_running_loop().create_task(
            self._run_audio_silence_repair(
                civ_epoch=civ_epoch,
                owner_stop_epoch=owner_stop_epoch,
            ),
            name="audio-silence-repair",
        )
        self._audio_silence_repair_task = task
        return task

    def _silence_repair_rx_heartbeat(self) -> float | None:
        """Bus RX heartbeat: monotonic stamp of the last arrived RX frame.

        The same observable ``AudioSession._check_liveness_locked`` reads
        (``AudioBus.last_rx_frame_monotonic``); None when no frame ever
        arrived.
        """
        return self._session._bus.last_rx_frame_monotonic

    def radio_transmitting(self) -> bool:
        """The transmitting fact the repair itself waits on (MOR-6056) —
        the radio's ``rx_repair_transmitting``, read by the session for
        the join-only subscribe of a listener arriving mid-transmission."""
        return self._radio.rx_repair_transmitting()

    def _silence_repair_silence_over(self) -> bool:
        """RX frames resumed and are still flowing: stop without teardown.

        Newer than the episode start is not enough — one buffered
        pre-death frame landing mid-task must not stop the repair. Only a heartbeat
        that is both newer than the last teardown completion and fresher
        than the session's own silence definition
        (``RX_LIVENESS_TIMEOUT_S``, the same threshold
        ``AudioSession._check_liveness_locked`` applies) proves audio
        really flows again.
        """
        from rigplane.audio.session import RX_LIVENESS_TIMEOUT_S

        heartbeat = self._silence_repair_rx_heartbeat()
        if heartbeat is None:
            return False
        reference = self._audio_silence_repair_episode_start_heartbeat
        completed = self._audio_silence_repair_teardown_completed
        if completed is not None and (reference is None or completed > reference):
            reference = completed
        if reference is None or heartbeat <= reference:
            return False
        return asyncio.get_running_loop().time() - heartbeat < RX_LIVENESS_TIMEOUT_S

    def _silence_repair_preconditions_ok(
        self, civ_epoch: int, owner_stop_epoch: int
    ) -> bool:
        return (
            self._silence_repair_episode_current(civ_epoch, owner_stop_epoch)
            and not self._radio.rx_repair_transmitting()
        )

    def _silence_repair_episode_current(
        self, civ_epoch: int, owner_stop_epoch: int
    ) -> bool:
        """Whether the silence repair may (still) run for a trigger episode.

        RX demand must still be held.
        The radio must be CONNECTED (not RECONNECTING or mid soft-reconnect),
        and the CI-V / owner-stop epochs must still name the trigger
        generation — any reconnect or owner stop since then aborts.
        """
        return bool(
            self._session.rx_demand > 0
            and self._radio.rx_repair_link_up()
            and self._radio.rx_repair_connection_generation()
            == (civ_epoch, owner_stop_epoch)
        )

    def _silence_repair_budget_spent(self) -> bool:
        """This silence episode already used every repair attempt."""
        attempts = self._audio_silence_repair_attempts
        return attempts >= self._LAN_AUDIO_SILENCE_REPAIR_ATTEMPTS

    def _silence_repair_backoff_s(self) -> float:
        """Backoff before the next retry (1 s, then 2 s)."""
        backoff = self._LAN_AUDIO_SILENCE_REPAIR_BACKOFF_S
        step = min(self._audio_silence_repair_attempts - 1, len(backoff) - 1)
        return backoff[step]

    async def _run_audio_silence_repair(
        self, *, civ_epoch: int, owner_stop_epoch: int
    ) -> None:
        """Rebuild the audio transport for one ``rx_silent`` episode.

        Up to ``_LAN_AUDIO_SILENCE_REPAIR_ATTEMPTS`` teardown → ensure →
        reestablish rounds (the phase-1 positive-control path, serialized on
        ``_audio_ensure_lock`` inside ``_ensure_audio_transport``), with the
        ``_LAN_AUDIO_SILENCE_REPAIR_BACKOFF_S`` sleeps between rounds. Every
        precondition is re-checked after each await. Every round consumes
        one attempt. Re-establishing demand does NOT reset the budget:
        only real RX frames (or a new CI-V epoch) close the episode, so a
        leg that re-arms yet stays frameless
        consumes the shared budget and retains the session's RX restoration
        failure, also reporting FAILED through ``rx_repair_report_failed``,
        instead of looping with a fresh budget per
        task. A successful final round observes frames for at most
        ``RX_LIVENESS_TIMEOUT_S`` before reporting FAILED. Before every
        round (after the backoff sleep) the task stops quietly when frames
        have resumed and are still flowing: the
        silence is over, nothing to tear down. Never raises — cancellation
        from owner ``disconnect()`` propagates so the stop takes effect.
        """
        try:
            own_rounds = 0
            while not self._silence_repair_budget_spent():
                if self._audio_silence_repair_attempts:
                    await asyncio.sleep(self._silence_repair_backoff_s())
                while self._silence_repair_episode_current(civ_epoch, owner_stop_epoch):
                    if self._silence_repair_silence_over():
                        return
                    if not self._radio.rx_repair_transmitting():
                        break
                    await asyncio.sleep(0.05)
                else:
                    return
                if self._silence_repair_silence_over():
                    return
                if not self._silence_repair_preconditions_ok(
                    civ_epoch,
                    owner_stop_epoch,
                ):
                    return
                # A USB driver still reading the OS device list fails every
                # device open with "list not ready": wait the read out
                # instead of burning an attempt against it (MOR-6056). The
                # wait is bounded per joined read by the reader's own
                # timeout and stays OUTSIDE the session lock and the TX
                # admission lock — a leaving listener must release at once
                # and a transmission must never queue behind the OS
                # enumeration. The radio owns the wait
                # (:meth:`RxRepairRadio.rx_repair_wait_device_list`); a
                # network radio answers at once.
                while True:
                    await self._radio.rx_repair_wait_device_list()
                    if not self._silence_repair_episode_current(
                        civ_epoch, owner_stop_epoch
                    ):
                        return
                    if self._silence_repair_silence_over():
                        return
                    if not self._radio.rx_repair_transmitting():
                        break
                    await asyncio.sleep(0.05)
                try:
                    async with self._session._exclusive():
                        # MOR-6056: a reconnect tail that won the lock race
                        # has just re-armed the session itself — the state
                        # left RECOVERING and the arm is still inside the
                        # liveness window, so the stream it opened has had
                        # no time to prove itself with a frame. Tearing it
                        # down here would burn an attempt closing a healthy
                        # stream; the watchdog re-offers the repair if
                        # frames still do not come. Only the FIRST round of
                        # this task yields — a later fresh arm is this
                        # task's own re-establish, and the backoff between
                        # its rounds is unchanged.
                        if own_rounds == 0 and self._session._rx_arm_in_startup_grace():
                            return
                        async with self._radio.rx_repair_tx_admission():
                            if not self._silence_repair_preconditions_ok(
                                civ_epoch,
                                owner_stop_epoch,
                            ):
                                continue
                            await self._radio.rx_repair_teardown_transport()
                            self._audio_silence_repair_teardown_completed = (
                                asyncio.get_running_loop().time()
                            )
                            if not self._silence_repair_preconditions_ok(
                                civ_epoch,
                                owner_stop_epoch,
                            ):
                                continue
                            await self._radio.rx_repair_rebuild_transport()
                            if not self._silence_repair_preconditions_ok(
                                civ_epoch,
                                owner_stop_epoch,
                            ):
                                continue
                            await self._session._reestablish_locked()
                            own_rounds += 1
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning(
                        "audio-silence repair attempt %d failed",
                        self._audio_silence_repair_attempts + 1,
                        exc_info=True,
                    )
                    self._audio_silence_repair_attempts += 1
                    continue
                self._audio_silence_repair_attempts += 1
                logger.info(
                    "audio-silence repair attempt %d finished",
                    self._audio_silence_repair_attempts,
                )
                if self._silence_repair_budget_spent():
                    from rigplane.audio.session import RX_LIVENESS_TIMEOUT_S

                    deadline = asyncio.get_running_loop().time() + RX_LIVENESS_TIMEOUT_S
                    while self._silence_repair_episode_current(
                        civ_epoch, owner_stop_epoch
                    ):
                        if self._silence_repair_silence_over():
                            return
                        if self._radio.rx_repair_transmitting():
                            await asyncio.sleep(0.05)
                            continue
                        remaining = deadline - asyncio.get_running_loop().time()
                        if remaining <= 0:
                            break
                        await asyncio.sleep(min(0.05, remaining))
                    else:
                        return
                break
            if self._silence_repair_budget_spent():
                while self._silence_repair_episode_current(civ_epoch, owner_stop_epoch):
                    if self._silence_repair_silence_over():
                        return
                    if not self._radio.rx_repair_transmitting():
                        break
                    await asyncio.sleep(0.05)
                else:
                    return
                if (
                    not self._silence_repair_preconditions_ok(
                        civ_epoch, owner_stop_epoch
                    )
                    or self._silence_repair_silence_over()
                ):
                    return
                self._session.mark_rx_restore_failed()
                self._radio.rx_repair_report_failed()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("audio-silence repair task failed", exc_info=True)
        finally:
            # Settle the episode baseline: frames that arrived while this
            # task ran (e.g. one buffered pre-death frame) must not reopen
            # the episode later — only post-task frames do.
            self._audio_silence_repair_baseline_heartbeat = (
                self._silence_repair_rx_heartbeat()
            )
            if self._audio_silence_repair_task is asyncio.current_task():
                self._audio_silence_repair_task = None
                if (
                    self._radio.rx_repair_connection_generation()
                    == (civ_epoch, owner_stop_epoch)
                    and self._silence_repair_silence_over()
                ):
                    self._reset_audio_silence_repair_episode()
