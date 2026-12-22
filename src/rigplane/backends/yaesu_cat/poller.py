"""YaesuCatPoller — polling scheduler for YaesuCatRadio.

Three polling groups with different intervals share a single serial lock:

- **Fast  (75 ms):**  S-meter during RX; ALC/Power/COMP/SWR during TX.
- **Medium (200 ms):** Frequency, mode, PTT — changes at human speed.
- **Slow  (1000 ms):** AGC, AF/RF/squelch levels — rarely change.

Each group runs as an independent asyncio task.  The shared lock prevents
concurrent serial requests so the CAT bus is never overwhelmed.

Usage::

    poller = YaesuCatPoller(radio, callback=on_state_update)
    await poller.start()
    ...
    await poller.pause()
    await poller.resume()
    await poller.stop()
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Callable, Sequence

from rigplane.core.command_service import _is_yaesu_cat_readback, _yaesu_receiver_alias
from rigplane.core.command_dispatch import ManagedWriteAdmission, execute_command_intent
from rigplane.core.observation_adapter import ProviderObservationAdapter
from rigplane.core.state_acquisition_policy import RadioAcquisitionProfile
from rigplane.core.state_pipeline_contracts import CommandIntent, FieldPath
from rigplane.core.tx_observation import OBSERVED_PTT_PATH
from rigplane.core.tx_target import KnownTxTarget, UnknownTxTarget
from rigplane.runtime._poller_types import (
    canonicalize_level_command,
    execute_command_queue_entry,
    execute_positive_tx_queue_entry,
    validate_command_queue_entry_currency,
)
from rigplane.runtime.tx_interlock import (
    DeferredTxCommandLane,
    RfState,
    TxInterlockDeferredOutcome,
    TxInterlockDecision,
    TxInterlockDisposition,
    classify_tx_interlock,
    evaluate_tx_interlock,
)

from ...core.exceptions import TimeoutError as RigplaneTimeoutError
from ...exceptions import CommandError
from ...exceptions import ConnectionError as RadioConnectionError
from ...radio_state import YaesuStateExtension
from .transport import CatTimeoutError

if TYPE_CHECKING:
    from ..._poller_types import CommandQueue, CommandQueueEntry
    from ...radio_state import RadioState
    from ...core.state_pipeline_contracts import CommandSource, Observation
    from .radio import YaesuCatRadio
    from .transport import YaesuCatTransport

__all__ = ["YaesuCatPoller"]

logger = logging.getLogger(__name__)

_FAST_INTERVAL: float = 0.075  # 13.3 Hz
_MEDIUM_INTERVAL: float = 0.200  # 5 Hz
_SLOW_INTERVAL: float = 1.000  # 1 Hz
_EMA_ALPHA: float = 0.3
_TX_TARGET_PATH = FieldPath.global_("tx_state", "tx_target")
_ACTIVE_RECEIVER_PATH = FieldPath.global_("slow_state", "active")


def _exact_readback_value_matches(observed: Any, expected: Any) -> bool:
    kind = type(observed)
    if kind not in (bool, int, float, str) or kind is not type(expected):
        return False
    finite = kind is not float or observed - observed == expected - expected == 0
    return finite and bool(observed == expected)


class YaesuCatPoller:
    """Polling scheduler for :class:`~.radio.YaesuCatRadio`.

    Args:
        radio:           Connected :class:`YaesuCatRadio` instance.
        callback:        Called with the current :class:`RadioState` after
                         every successful poll.
        fast_interval:   Seconds between fast (S-meter) polls.
        medium_interval: Seconds between medium (freq/mode/PTT) polls.
        slow_interval:   Seconds between slow (AGC/levels) polls.
        ema_alpha:       EMA smoothing factor for S-meter (0 = disabled,
                         0.3 = moderate smoothing, 1.0 = no smoothing).
    """

    def __init__(
        self,
        radio: "YaesuCatRadio",
        callback: Callable[["RadioState"], None] | None = None,
        *,
        observation_callback: Callable[[Sequence["Observation"]], None] | None = None,
        command_queue: "CommandQueue | None" = None,
        fast_interval: float = _FAST_INTERVAL,
        medium_interval: float = _MEDIUM_INTERVAL,
        slow_interval: float = _SLOW_INTERVAL,
        ema_alpha: float = _EMA_ALPHA,
    ) -> None:
        self._radio = radio
        self._callback = callback
        self._observation_callback = observation_callback
        self._command_queue = command_queue
        self._connection_generation_capture = self._current_tx_target_generation
        self._connection_generation_bound = False
        self._bind_connection_generation()
        self._managed_tx_authority: ManagedWriteAdmission | None = None
        self._fast_interval = fast_interval
        self._medium_interval = medium_interval
        self._slow_interval = slow_interval
        self._ema_alpha = ema_alpha

        # Capability set from TOML — used to gate poll items.
        self._caps: set[str] = getattr(radio, "capabilities", set())

        # Shared serial access lock — one request in flight at a time.
        self._lock: asyncio.Lock = asyncio.Lock()
        # Clear = paused, set = running.
        self._paused: asyncio.Event = asyncio.Event()
        self._paused.set()
        self._reconnecting = False
        self._reopened_provider: tuple[YaesuCatTransport, object, int | None] | None = (
            None
        )
        # MOR-6056: the audio edges of the serial link. The loss only sets
        # the flag — a silent CAT says nothing about a healthy USB capture.
        # The return starts ONE owned task that lets the FRAMES decide
        # (``_run_audio_link_return``). All three poll loops reach
        # ``_try_reconnect`` ~25 times a minute while the port is missing;
        # the flag keeps that task at one per outage. A later PR (MOR-6111)
        # hooks the same two edges.
        self._audio_link_down = False
        self._audio_link_return_task: asyncio.Task[None] | None = None
        # A cancelled return task awaiting its settle (at the next start or
        # ``stop()``) — never awaited on the transmit-release path.
        self._audio_link_return_settling: asyncio.Task[None] | None = None

        self._tasks: list[asyncio.Task[None]] = []

        # EMA state per receiver (None until first sample).
        self._ema_s_main: float | None = None
        self._ema_s_sub: float | None = None
        self._ptt_observation: Observation | None = None
        self._ptt_connection_generation: tuple[str | None, int] | None = None
        self._tx_target_generation = self._current_tx_target_generation()
        self._tx_target_invalidation: tuple[str | None, int, int | None] | None = None
        self._tx_target_known_generation: tuple[str | None, int] | None = None
        self._capture_provider_generation: Callable[[], int] | None = None
        self._advance_provider_generation: Callable[[], int] | None = None
        self._pending_receiver_select: CommandQueueEntry | None = None
        self._pending_readbacks: dict[FieldPath, tuple[Any, ...]] = {}
        self._deferred_tx_lane = DeferredTxCommandLane()
        self._deferred_tx_entry: CommandQueueEntry | None = None
        self._deferred_tx_generation: (
            tuple[tuple[str | None, int], int | None] | None
        ) = None

    def bind_provider_generation(
        self,
        *,
        capture: Callable[[], int],
        advance: Callable[[], int] | None = None,
    ) -> None:
        if self._capture_provider_generation is not None:
            self._cancel_deferred_entry("provider binding replaced")
        self._capture_provider_generation = capture
        self._radio._bind_tuner_provider_generation(capture)
        self._advance_provider_generation = advance

    def bind_managed_tx_authority(self, authority: ManagedWriteAdmission) -> None:
        """Bind the composition-owned admission object before polling starts."""
        if self._managed_tx_authority is not None:
            raise RuntimeError("managed transmit authority is already bound")
        self._managed_tx_authority = authority

    def _captured_provider_generation(self) -> int | None:
        capture = self._capture_provider_generation
        return None if capture is None else capture()

    def _provider_generation_is_current(self, generation: int | None) -> bool:
        capture = self._capture_provider_generation
        return capture is None or generation == capture()

    def _invalidate_ptt_observation(self) -> None:
        self._ptt_observation = None
        self._ptt_connection_generation = None

    def _current_ptt_observation(
        self, *, now: float | None = None
    ) -> Observation | None:
        observation = self._ptt_observation
        if observation is None or type(observation.value) is not bool:
            self._invalidate_ptt_observation()
            return None
        provider_generation = self._captured_provider_generation()
        if provider_generation is not None and (
            observation.provider_generation != provider_generation
        ):
            self._invalidate_ptt_observation()
            return None
        if self._ptt_connection_generation != self._current_tx_target_generation():
            self._invalidate_ptt_observation()
            return None
        timestamp = time.monotonic() if now is None else now
        if (
            observation.max_age is None
            or timestamp < observation.timestamp_monotonic
            or timestamp >= observation.timestamp_monotonic + observation.max_age
        ):
            self._invalidate_ptt_observation()
            return None
        return observation

    def _current_rf_state(self) -> RfState:
        observation = self._current_ptt_observation()
        if observation is None:
            return RfState.UNKNOWN
        return RfState.TX if observation.value else RfState.RX

    def _stamp_provider_generation(
        self,
        observations: Sequence["Observation"],
        generation: int | None,
    ) -> tuple["Observation", ...]:
        if generation is None:
            return tuple(observations)
        return tuple(
            replace(observation, provider_generation=generation)
            for observation in observations
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start all three polling loops."""
        if self._tasks:
            return
        self._bind_connection_generation()
        self._paused.set()
        loop = asyncio.get_running_loop()
        self._tasks = [
            loop.create_task(self._fast_loop(), name="yaesu-poller-fast"),
            loop.create_task(self._medium_loop(), name="yaesu-poller-medium"),
            loop.create_task(self._slow_loop(), name="yaesu-poller-slow"),
        ]
        logger.info("YaesuCatPoller: started")

    async def stop(self) -> None:
        """Cancel all polling loops and wait for them to finish."""
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._cancel_deferred_entry("poller stopped")
        self._cancel_audio_link_return("poller stopped")
        await self._settle_audio_link_return(self._audio_link_return_settling)
        self._audio_link_return_settling = None
        if self._command_queue is not None and self._connection_generation_bound:
            self._command_queue.unbind_connection_generation(
                self._connection_generation_capture
            )
            self._connection_generation_bound = False
        logger.info("YaesuCatPoller: stopped")

    def _bind_connection_generation(self) -> None:
        if self._command_queue is None or self._connection_generation_bound:
            return
        self._command_queue.bind_connection_generation(
            self._connection_generation_capture
        )
        self._connection_generation_bound = True

    async def pause(self) -> None:
        """Suspend polling.  In-flight requests complete; new ones wait."""
        self._paused.clear()
        logger.debug("YaesuCatPoller: paused")

    async def resume(self) -> None:
        """Resume a paused poller."""
        self._paused.set()
        logger.debug("YaesuCatPoller: resumed")

    @property
    def running(self) -> bool:
        """True if any polling task is alive."""
        return bool(self._tasks) and any(not t.done() for t in self._tasks)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _apply_ema(self, raw: int, prev: float | None) -> float:
        """Apply exponential moving average smoothing to a meter sample."""
        if prev is None or self._ema_alpha <= 0:
            return float(raw)
        return self._ema_alpha * raw + (1.0 - self._ema_alpha) * prev

    def _emit_legacy_state(self) -> None:
        if self._callback is not None and self._observation_callback is None:
            self._callback(self._radio.radio_state)

    def _tx_target_profile(self) -> RadioAcquisitionProfile | None:
        profile = getattr(
            getattr(self._radio, "profile", None), "state_acquisition", None
        )
        if not isinstance(profile, RadioAcquisitionProfile):
            return None
        return profile if profile.capability_for(_TX_TARGET_PATH).can_poll else None

    def _current_tx_target_generation(self) -> tuple[str | None, int]:
        profile = self._tx_target_profile()
        stats = getattr(getattr(self._radio, "_transport", None), "stats", None)
        reconnects = getattr(stats, "reconnects", 0)
        if not isinstance(reconnects, int) or isinstance(reconnects, bool):
            reconnects = 0
        return (None if profile is None else profile.provider, reconnects)

    def _invalidate_tx_target(self, *, provider_generation: int | None = None) -> None:
        callback = self._observation_callback
        profile = self._tx_target_profile()
        generation = self._current_tx_target_generation()
        store_generation = provider_generation
        if store_generation is None:
            store_generation = self._captured_provider_generation()
        invalidation_generation = (*generation, store_generation)
        known = self._tx_target_known_generation == self._tx_target_generation
        if generation != self._tx_target_generation:
            self._tx_target_known_generation = None
        self._tx_target_generation = generation
        if (
            callback is None
            or profile is None
            or self._tx_target_invalidation == invalidation_generation
        ):
            return
        adapter = ProviderObservationAdapter(
            profile=profile,
            source="yaesu_poll_response",
            transport="serial",
        )
        observations: Sequence[Observation] = (
            adapter.observation(
                _TX_TARGET_PATH,
                UnknownTxTarget(reason="stale" if known else "not-observed"),
                native_id="connection_generation",
            ),
        )
        observations = self._stamp_provider_generation(observations, store_generation)
        self._tx_target_invalidation = invalidation_generation
        try:
            callback(observations)
        except (Exception, asyncio.CancelledError):
            logger.warning("YaesuCatPoller: TX target callback failed", exc_info=True)

    def _sync_tx_target_generation(self) -> tuple[str | None, int]:
        generation = self._current_tx_target_generation()
        if generation != self._tx_target_generation:
            self._cancel_deferred_entry("connection generation changed")
            self._invalidate_ptt_observation()
            self._invalidate_tx_target()
            self._publish_unknown_ptt(self._captured_provider_generation())
        return generation

    def _publish_unknown_ptt(self, provider_generation: int | None) -> None:
        callback = self._observation_callback
        profile = getattr(
            getattr(self._radio, "profile", None), "state_acquisition", None
        )
        if (
            callback is None
            or not isinstance(profile, RadioAcquisitionProfile)
            or not profile.capability_for(FieldPath.global_("tx_state", "ptt")).can_poll
        ):
            return
        from .observations import YaesuObservationAdapter

        observation = YaesuObservationAdapter.from_radio(
            self._radio
        ).observed_ptt_observation(None)
        if provider_generation is None:
            provider_generation = self._captured_provider_generation()
        observations = self._stamp_provider_generation(
            (observation,), provider_generation
        )
        try:
            callback(observations)
        except (Exception, asyncio.CancelledError):
            logger.warning("Yaesu PTT boundary callback failed", exc_info=True)

    async def _emit_medium_observations(self) -> bool:
        callback = self._observation_callback
        if callback is None:
            return False
        from .observations import YAESU_PTT_PATH, YaesuObservationAdapter

        provider_generation = self._captured_provider_generation()
        generation = self._sync_tx_target_generation()

        def publish_ptt(observation: Observation) -> None:
            if (
                self._provider_generation_is_current(provider_generation)
                and self._current_tx_target_generation() == generation
            ):
                callback(
                    self._stamp_provider_generation((observation,), provider_generation)
                )

        try:
            observations = await YaesuObservationAdapter.from_radio(
                self._radio
            ).poll_medium(ptt_callback=publish_ptt)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._invalidate_ptt_observation()
            if not self._provider_generation_is_current(provider_generation):
                return True
            self._invalidate_tx_target(provider_generation=provider_generation)
            raise
        if not self._provider_generation_is_current(provider_generation):
            self._invalidate_ptt_observation()
            return True
        if self._current_tx_target_generation() != generation:
            observations = tuple(
                item
                for item in observations
                if item.path not in (_TX_TARGET_PATH, YAESU_PTT_PATH, OBSERVED_PTT_PATH)
            )
            self._invalidate_ptt_observation()
            self._invalidate_tx_target(provider_generation=provider_generation)
        observations = self._stamp_provider_generation(
            observations, provider_generation
        )
        ptt_observation: Observation | None = None
        for observation in observations:
            if observation.path == YAESU_PTT_PATH:
                if type(observation.value) is bool:
                    ptt_observation = observation
            elif observation.path == _TX_TARGET_PATH:
                self._tx_target_invalidation = None
                if isinstance(observation.value, KnownTxTarget):
                    self._tx_target_known_generation = generation
        if ptt_observation is None:
            self._invalidate_ptt_observation()
        else:
            self._ptt_observation = ptt_observation
            self._ptt_connection_generation = generation
        self._observation_callback(self._annotate_yaesu_readbacks(observations))
        return True

    async def _emit_fast_observations(self) -> bool:
        if self._observation_callback is None:
            return False
        from .observations import YaesuObservationAdapter

        adapter = YaesuObservationAdapter.from_radio(self._radio)
        provider_generation = self._captured_provider_generation()
        ema_main, ema_sub = self._ema_s_main, self._ema_s_sub

        def _smooth(receiver: int, raw: int) -> int:
            nonlocal ema_main, ema_sub
            if receiver == 0:
                ema_main = self._apply_ema(raw, ema_main)
                return round(ema_main)
            ema_sub = self._apply_ema(raw, ema_sub)
            return round(ema_sub)

        ptt_observation = self._current_ptt_observation()
        if ptt_observation is not None and ptt_observation.value:
            observations = await adapter.poll_tx_meters()
        else:
            observations = await adapter.poll_rx_meters(smooth_s_meter=_smooth)
        if not self._provider_generation_is_current(provider_generation):
            return True
        self._ema_s_main, self._ema_s_sub = ema_main, ema_sub
        self._observation_callback(
            self._stamp_provider_generation(observations, provider_generation)
        )
        return True

    async def _emit_slow_control_observations(self) -> bool:
        if self._observation_callback is None:
            return False
        from .observations import YaesuObservationAdapter

        adapter = YaesuObservationAdapter.from_radio(self._radio)
        provider_generation = self._captured_provider_generation()
        observations = (
            await adapter.poll_slow_controls() + await adapter.poll_tx_controls()
        )
        if not self._provider_generation_is_current(provider_generation):
            return True
        self._observation_callback(
            self._annotate_yaesu_readbacks(
                self._stamp_provider_generation(observations, provider_generation)
            )
        )
        return True

    async def _post_write_freq_mode_readback(self) -> None:
        """Re-read both receivers' frequency and mode after a VFO exchange.

        Uses the existing medium poll lane (:meth:`_poll_medium`) — in
        observation mode that publishes through
        :meth:`_emit_medium_observations`, in legacy mode it refreshes
        ``radio_state`` — so there is no second readback path.  The write
        has already succeeded when this runs, so a failed re-read is
        logged and left to the next cadence poll rather than raised into
        the command's result.
        """
        try:
            await self._poll_medium()
        except Exception:
            logger.debug(
                "YaesuCatPoller: post-write freq/mode re-read failed",
                exc_info=True,
            )

    def _track_receiver_select_readback(self, entry: CommandQueueEntry) -> None:
        if (
            entry.command_service is None
            or entry.command_id is None
            or entry.source is None
        ):
            return
        expectations = entry.command_service.retain_readback_expectations_for_dispatch(
            source=entry.source,
            session_id=entry.session_id,
            command_id=entry.command_id,
        )
        generation = (
            self._current_tx_target_generation(),
            self._captured_provider_generation(),
        )
        for expectation in expectations or ():
            if expectation.path == _ACTIVE_RECEIVER_PATH:
                self._pending_receiver_select = entry
            self._pending_readbacks[_yaesu_receiver_alias(expectation.path)] = (
                expectation,
                entry,
                generation,
                time.monotonic(),
            )

    def _annotate_receiver_select_readback(
        self, observations: Sequence[Observation]
    ) -> tuple[Observation, ...]:
        entry = self._pending_receiver_select
        if (
            entry is None
            or entry.command_service is None
            or entry.command_id is None
            or entry.source is None
        ):
            return tuple(observations)
        expectations = entry.command_service.readback_expectations(
            source=entry.source,
            session_id=entry.session_id,
            command_id=entry.command_id,
        )
        expectation = next(
            (item for item in expectations if item.path == _ACTIVE_RECEIVER_PATH),
            None,
        )
        if expectation is None:
            self._pending_receiver_select = None
            return tuple(observations)
        result: list[Observation] = []
        for observation in observations:
            if (
                observation.path == expectation.path
                and observation.value == expectation.value
            ):
                observation = replace(
                    observation,
                    source=replace(
                        observation.source,
                        command_source=entry.source,
                        session_id=entry.session_id,
                    ),
                    correlation_id=entry.command_id,
                )
                self._pending_receiver_select = None
            result.append(observation)
        return tuple(result)

    def _annotate_yaesu_readbacks(
        self, observations: Sequence[Observation]
    ) -> tuple[Observation, ...]:
        result = list(observations)
        for index, observation in enumerate(result):
            pending = self._pending_readbacks.get(observation.path)
            if pending is None or observation.correlation_id is not None:
                continue
            expectation, entry, generation, dispatched_at = pending
            expectations = entry.command_service.readback_expectations(
                source=entry.source,
                session_id=entry.session_id,
                command_id=entry.command_id,
            )
            matches = (
                expectation in expectations
                and (
                    expectation.matches_any_value
                    or _exact_readback_value_matches(
                        observation.value, expectation.value
                    )
                )
                and observation.timestamp_monotonic >= dispatched_at
                and generation[0] == self._current_tx_target_generation()
                and generation[1] == self._captured_provider_generation()
                and observation.provider_generation == generation[1]
                and _is_yaesu_cat_readback(observation.source)
            )
            if matches:
                result[index] = replace(
                    observation,
                    source=replace(
                        observation.source,
                        command_source=entry.source,
                        session_id=entry.session_id,
                    ),
                    correlation_id=entry.command_id,
                )
                self._pending_readbacks.pop(observation.path, None)
            elif expectation not in expectations:
                self._pending_readbacks.pop(observation.path, None)
        return tuple(result)

    # ------------------------------------------------------------------
    # Polling loops
    # ------------------------------------------------------------------

    async def _try_reconnect(self) -> None:
        """Retry a missing port or a transport with link-loss evidence.

        Only one reconnect runs at a time.  Other loops sleep while
        reconnect is in progress.
        """
        transport = getattr(self._radio, "_transport", None)
        if transport is None:
            return
        waiting_for_port = isinstance(
            getattr(self._radio, "serial_open_error", None), str
        )
        if (
            not waiting_for_port
            and not getattr(transport, "_maybe_reconnect_needed", lambda: False)()
        ):
            await self._restore_reopened_provider()
            return
        if self._reconnecting:
            return  # Another loop is already reconnecting
        if getattr(transport, "no_reply", False) is True and (
            self._radio._identity_hold_owns_open_link()
            or transport._reconnect_on_cooldown(time.monotonic())
        ):
            return

        self._reconnecting = True
        self._reopened_provider = None
        self._cancel_deferred_entry("serial reconnect")
        transport.last_valid_frame_monotonic = None
        # MOR-6056: the loss does NOTHING to audio — a silent CAT says
        # nothing about a healthy USB capture (separate CAT and audio
        # interfaces, a wrong baud rate, a hiccup). The frames decide at
        # the RETURN (``_run_audio_link_return``). Only synchronous calls
        # stand here: no await may delay the provider-generation advance
        # and the transmit invalidation below. The cancelled return task
        # is NOT awaited here either — the transmit release never waits
        # for audio work, not even for a cancelled audio task; it is
        # settled where the next one starts, and in ``stop()``.
        self._audio_link_down = True
        self._cancel_audio_link_return("link lost")
        advance = self._advance_provider_generation
        provider_generation = None if advance is None else advance()
        reconnect_generation = self._captured_provider_generation()
        previous_writer = getattr(transport, "_writer", None)
        try:
            if not waiting_for_port:
                logger.warning("YaesuCatPoller: triggering auto-reconnect")
            self._invalidate_ptt_observation()
            self._invalidate_tx_target(provider_generation=provider_generation)
            self._publish_unknown_ptt(provider_generation)
            if waiting_for_port:
                # This is the first successful open. Run the radio's normal
                # identity gate and state seed before handing it to the poller.
                await self._radio.connect()
                # connect() owns the audio tail from here (its own
                # ``_reestablish_audio_after_connect``, deferred to the
                # identity hold's completion when the hold owns the link).
                # The tail's instant verdict can keep a capture whose last
                # frame is younger than the liveness window yet already
                # dead (a blink outage); the session's silence watchdog
                # finds it within the window and the repair round closes
                # and re-opens it — the same backstop Icom USB rides.
                self._audio_link_down = False
            else:
                await transport.reconnect()
            composition = getattr(self._radio, "_managed_tx_composition", None)
            writer = getattr(transport, "_writer", None)
            if (
                composition is not None
                and transport is getattr(self._radio, "_transport", None)
                and writer is not None
                and writer is not previous_writer
                and self._provider_generation_is_current(reconnect_generation)
            ):
                self._reopened_provider = (transport, writer, reconnect_generation)
                await self._restore_reopened_provider()
            if getattr(transport, "connected", False) is True:
                logger.info("YaesuCatPoller: reconnected successfully")
                await self._start_audio_link_return()
        except RadioConnectionError:
            if (
                not waiting_for_port
                or getattr(self._radio, "serial_open_error", None) is None
            ):
                logger.error("YaesuCatPoller: reconnect failed", exc_info=True)
        except Exception:
            logger.error("YaesuCatPoller: reconnect failed", exc_info=True)
        finally:
            generation = self._current_tx_target_generation()
            if generation != self._tx_target_generation:
                self._tx_target_known_generation = None
                self._tx_target_invalidation = None
            self._tx_target_generation = generation
            self._reconnecting = False

    async def _start_audio_link_return(self) -> None:
        """The once-per-return audio step of a CAT link return (MOR-6056).

        Starts ONE owned task and returns at once, so polling and commands
        go on while it waits for frames or for the USB device list. The
        task restarts held audio demand through the SAME entry point a
        completed ``connect()`` uses
        (``YaesuCatRadio._reestablish_audio_after_connect``). Callers offer
        the edge after the managed-TX provider restore, so the order stays:
        identity gate, "transport ready", then audio. The guard on the
        live link lets every caller offer it; it starts once per return,
        and only with demand held. A return task a new loss cancelled is
        settled HERE, where the next one starts — never in
        ``_try_reconnect``, whose transmit invalidation must not wait for
        audio work (MOR-6056 rule: the transmit release never waits).
        """
        if not self._audio_link_down:
            return
        transport = getattr(self._radio, "_transport", None)
        if transport is None or getattr(transport, "connected", False) is not True:
            return
        session = self._radio._audio_session
        if session is None or (session.rx_demand <= 0 and session.tx_demand <= 0):
            self._audio_link_down = False
            return
        task = self._audio_link_return_task
        if task is not None and not task.done():
            return
        await self._settle_audio_link_return(self._audio_link_return_settling)
        self._audio_link_return_settling = None
        self._audio_link_down = False
        self._audio_link_return_task = asyncio.get_running_loop().create_task(
            self._run_audio_link_return(
                self._radio._identity_generation,
                self._captured_provider_generation(),
            ),
            name="yaesu-audio-link-return",
        )

    async def _run_audio_link_return(
        self, generation: int, provider_generation: int | None
    ) -> None:
        """Let the FRAMES decide at the link return, then restart what is dead.

        Audio counts as flowing only if a NEW frame arrived after the link
        came back (MOR-6056):

        * a frame newer than the return: the stream lives, nothing is
          touched, no gap;
        * no newer frame and the last one is older than the session's
          liveness limit (``RX_LIVENESS_TIMEOUT_S``): dead at once;
        * no newer frame yet, the last one younger: wait for one until it
          is that old, then dead.

        The heartbeat is stamped when a frame reaches the bus fan-out, so
        one frame of the old stream that sat in a buffer can land after
        the return and look new. ONE newer frame therefore proves
        nothing: the stream has to keep going, and the SECOND frame newer
        than the return makes it live (the same distrust of a buffered
        pre-death frame as ``RxSilenceRepair._silence_repair_silence_over``,
        which measures from its teardown instead). No receive demand
        means no stream to vouch for the device: it is closed. A dead
        capture takes its TX leg and the USB tree read with it
        (``close_dead_audio_capture``) before the reopen. The wait runs
        here, in the owned task — never under the bus, session or poll
        lock. Never raises; cancellation propagates to the canceller.
        """
        try:
            from rigplane.audio.session import RX_LIVENESS_TIMEOUT_S

            session = self._radio._audio_session
            bus = session._bus
            # The bus's own clock: the heartbeat is stamped on it.
            now = bus._monotonic
            returned_at = now()
            last = bus.last_rx_frame_monotonic
            deadline = returned_at if last is None else last + RX_LIVENESS_TIMEOUT_S
            newer = 0
            if session.rx_demand > 0:
                while True:
                    if not self._audio_link_return_current(
                        generation, provider_generation
                    ):
                        return
                    heartbeat = bus.last_rx_frame_monotonic
                    if heartbeat is not None and heartbeat > returned_at:
                        if heartbeat != last:
                            newer += 1
                            last = heartbeat
                            deadline = heartbeat + RX_LIVENESS_TIMEOUT_S
                            if newer >= 2:
                                logger.info(
                                    "YaesuCatPoller: RX frames newer than the link "
                                    "return — the stream lives"
                                )
                                return
                    remaining = deadline - now()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(0.05, remaining))
            logger.info(
                "YaesuCatPoller: no new RX frame after the link return — "
                "closing the dead capture and restarting held audio"
            )
            if not self._audio_link_return_current(generation, provider_generation):
                return
            await self._radio.close_dead_audio_capture()
            if not self._audio_link_return_current(generation, provider_generation):
                return
            started = time.monotonic()
            await self._radio._reestablish_audio_after_connect(generation)
            logger.info(
                "YaesuCatPoller: audio restart after the link return finished in %.1f s",
                time.monotonic() - started,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "YaesuCatPoller: audio restart after the link return failed",
                exc_info=True,
            )

    def _audio_link_return_current(
        self, generation: int, provider_generation: int | None
    ) -> bool:
        """Whether the return task still speaks for the live link.

        False after a new loss (the flag, and the provider generation when
        bound), after ``disconnect()`` or a new ``connect()`` (the identity
        generation), and while the transport is down.
        """
        transport = getattr(self._radio, "_transport", None)
        return (
            not self._audio_link_down
            and self._radio._identity_generation == generation
            and self._provider_generation_is_current(provider_generation)
            and transport is not None
            and getattr(transport, "connected", False) is True
        )

    def _cancel_audio_link_return(self, reason: str) -> None:
        """Cancel the owned return task (synchronous) and park it for
        ``_settle_audio_link_return`` — awaited where the next one starts,
        and in ``stop()``, never on the transmit-release path."""
        task = self._audio_link_return_task
        self._audio_link_return_task = None
        if task is not None and not task.done():
            task.cancel()
            self._audio_link_return_settling = task
            logger.debug(
                "YaesuCatPoller: audio restart after the link return cancelled (%s)",
                reason,
            )

    @staticmethod
    async def _settle_audio_link_return(
        task: asyncio.Task[None] | None,
    ) -> None:
        """Await a cancelled return task: no orphan, no unretrieved result."""
        if task is None:
            return
        try:
            await task
        except asyncio.CancelledError:
            if not task.cancelled():
                raise  # the caller itself was cancelled while settling

    async def _restore_reopened_provider(self) -> None:
        pending = self._reopened_provider
        if pending is None:
            return
        transport, writer, generation = pending
        if (
            transport is not getattr(self._radio, "_transport", None)
            or writer is not getattr(transport, "_writer", None)
            or not self._provider_generation_is_current(generation)
        ):
            self._reopened_provider = None
            return
        if getattr(transport, "connected", False) is True:
            self._reopened_provider = None
            composition = getattr(self._radio, "_managed_tx_composition", None)
            if composition is not None:
                try:
                    await composition.transport_ready(writer)
                except Exception:
                    logger.error(
                        "YaesuCatPoller: provider restore failed", exc_info=True
                    )

    async def _run_poll_cycle(
        self,
        name: str,
        coro_fn: Callable[[], Awaitable[None]],
        interval: float,
    ) -> None:
        """Generic poll loop with auto-reconnect on persistent errors."""
        _conn_backoff = 0.0
        _MAX_CONN_BACKOFF = 10.0
        while True:
            await self._paused.wait()
            if self._reconnecting:
                await asyncio.sleep(interval)
                continue
            try:
                async with self._lock:
                    if isinstance(getattr(self._radio, "serial_open_error", None), str):
                        # One lane owns the existing reconnect backoff.
                        if name == "fast":
                            raise RadioConnectionError("Waiting for the serial port")
                    elif not self._reconnecting:
                        self._sync_tx_target_generation()
                        await coro_fn()
                        await self._restore_reopened_provider()
                        # A reopen leaves the link silent until the first
                        # accepted reply; that reply lands here, on the
                        # success path, so the return edge fires here too
                        # (a no-op unless an outage set the flag; the
                        # restart itself runs in the poller's owned task).
                        await self._start_audio_link_return()
                        _conn_backoff = 0.0  # reset on success
            except asyncio.CancelledError:
                raise
            except (RadioConnectionError, ConnectionError, OSError):
                # Radio off or connection lost — single-line log, backoff
                _conn_backoff = min(_conn_backoff + 1.0, _MAX_CONN_BACKOFF)
                if _conn_backoff <= 1.0:
                    logger.warning(
                        "YaesuCatPoller: %s — radio not connected, retrying in %.0fs",
                        name,
                        _conn_backoff,
                    )
                await self._try_reconnect()
                await asyncio.sleep(_conn_backoff)
                continue
            except Exception:
                logger.warning("YaesuCatPoller: %s poll error", name, exc_info=True)
                await self._try_reconnect()
            await asyncio.sleep(interval)

    async def _fast_loop(self) -> None:
        await self._run_poll_cycle("fast", self._poll_fast, self._fast_interval)

    async def _medium_loop(self) -> None:
        async def _medium() -> None:
            await self._drain_commands()
            await self._poll_medium()

        await self._run_poll_cycle("medium", _medium, self._medium_interval)

    async def _slow_loop(self) -> None:
        await self._run_poll_cycle("slow", self._poll_slow, self._slow_interval)

    # ------------------------------------------------------------------
    # Command queue drain
    # ------------------------------------------------------------------

    async def _drain_commands(self) -> None:
        """Process all pending commands from the web UI command queue."""
        if self._command_queue is None:
            return

        released: list[CommandQueueEntry] = []
        if self._managed_tx_authority is None:
            boundary = self._deferred_generation_change()
            if boundary is not None:
                self._cancel_deferred_entry(boundary)
            now = time.monotonic()
            transition = self._deferred_tx_lane.observe(
                rf_state=self._current_rf_state(), now=now
            )
            if (
                transition is not None
                and transition.outcome is not TxInterlockDeferredOutcome.HELD
            ):
                entry, self._deferred_tx_entry = self._deferred_tx_entry, None
                self._deferred_tx_generation = None
                if entry is not None:
                    if transition.outcome is TxInterlockDeferredOutcome.RELEASED:
                        if self._deferred_release_is_live(entry):
                            released.append(entry)
                    else:
                        self._finish_deferred_entry(entry, superseded=False)

        pending_count = self._command_queue.pending_count

        def stage_entry(
            entry: CommandQueueEntry,
        ) -> TxInterlockDecision | Exception | None:
            cmd = entry.command
            now = time.monotonic()
            rf_state = self._current_rf_state()
            transition = None
            try:
                decision = evaluate_tx_interlock(cmd, rf_state=rf_state)
                if (
                    decision.disposition is TxInterlockDisposition.DEFER
                    and not decision.allowed
                    and rf_state is RfState.TX
                ):
                    transition = self._deferred_tx_lane.defer(
                        cmd,
                        now=now,
                        rf_state=rf_state,
                    )
            except Exception as exc:
                return exc
            if transition is not None:
                held = self._deferred_tx_lane.observe(rf_state=RfState.TX, now=now)
                if held is None:
                    raise RuntimeError("deferred command lane lost its replacement")
                previous, self._deferred_tx_entry = self._deferred_tx_entry, entry
                if (
                    previous is None
                    or transition.outcome is TxInterlockDeferredOutcome.EXPIRED
                ):
                    self._deferred_tx_generation = (
                        self._current_tx_target_generation(),
                        self._captured_provider_generation(),
                    )
                if previous is not None:
                    self._finish_deferred_entry(
                        previous,
                        superseded=(
                            transition.outcome is TxInterlockDeferredOutcome.SUPERSEDED
                        ),
                    )
                self._emit_deferred_entry_held(entry, expires_at=held.expires_at)
                return None
            return decision

        async def finish_entry(
            entry: CommandQueueEntry,
            decision: TxInterlockDecision | Exception | None,
        ) -> None:
            cmd = entry.command
            try:
                if isinstance(decision, BaseException):
                    raise decision
                if decision is not None and (
                    decision.disposition is TxInterlockDisposition.DEFER
                    and not decision.allowed
                ):
                    raise CommandError(decision.reason)
                if cmd is None:
                    raise CommandError("queued command has no dispatch payload")
                if isinstance(cmd, CommandIntent):
                    await self._execute_command(
                        cmd, validate_currency=lambda: validate_currency(entry)
                    )
                else:
                    await self._execute_command(cmd)
                self._track_receiver_select_readback(entry)
            except Exception as exc:
                self._mark_queued_command_failed(entry, exc)
                raise

        async def process_entry(entry: CommandQueueEntry) -> None:
            cmd = entry.command
            if entry.future is not None and entry.future.cancelled():
                logger.debug(
                    "YaesuCatPoller: skipping cancelled queued command %s",
                    type(cmd).__name__,
                )
                return
            if entry.positive_tx_submission is not None:

                async def finish_positive(claimed: CommandQueueEntry) -> None:
                    validate_currency(claimed)
                    await execute_positive_tx_queue_entry(claimed)

                try:
                    await execute_command_queue_entry(entry, finish_positive)
                except Exception:
                    logger.warning(
                        "YaesuCatPoller: positive TX queue entry failed",
                        exc_info=True,
                    )
                return
            try:
                validate_currency(entry)
            except Exception as exc:
                self._mark_queued_command_failed(entry, exc)
                logger.warning(
                    "YaesuCatPoller: command %s failed currency validation",
                    type(cmd).__name__,
                    exc_info=True,
                )
                return
            bypass_legacy_policy = self._managed_tx_authority is not None
            decision = None if bypass_legacy_policy else stage_entry(entry)
            if decision is None and not bypass_legacy_policy:
                return
            policy_error = isinstance(decision, BaseException)
            try:
                await execute_command_queue_entry(
                    entry,
                    lambda claimed: finish_entry(claimed, decision),
                )
            except Exception:
                logger.warning(
                    "YaesuCatPoller: command %s failed%s",
                    type(cmd).__name__,
                    " policy validation" if policy_error else "",
                    exc_info=True,
                )

        def validate_currency(entry: CommandQueueEntry) -> None:
            assert self._command_queue is not None
            validate_command_queue_entry_currency(
                entry,
                now=time.monotonic(),
                provider_generation=self._captured_provider_generation(),
                connection_generation=self._current_tx_target_generation(),
                session_is_live=self._command_queue.session_is_live,
                require_connection_generation=(
                    self._managed_tx_authority is not None
                    and (
                        entry.positive_tx_submission is not None
                        or isinstance(entry.command, CommandIntent)
                    )
                ),
            )

        for entry in released:
            await process_entry(entry)
        for _ in range(pending_count):
            entry = self._command_queue.take_entry()
            if entry is None:
                break
            await process_entry(entry)

    def _deferred_release_is_live(self, entry: CommandQueueEntry) -> bool:
        reason = None
        if (
            entry.source == "websocket"
            and entry.session_id is not None
            and self._command_queue is not None
            and not self._command_queue.session_is_live(entry.session_id)
        ):
            reason = f"control session {entry.session_id} is gone"
        elif (
            entry.command_service is not None
            and entry.command_id is not None
            and entry.source is not None
            and entry.command_service.retain_readback_expectations_for_dispatch(
                source=entry.source,
                session_id=entry.session_id,
                command_id=entry.command_id,
            )
            is None
        ):
            reason = "deferred command no longer active"
        if reason is None:
            return True
        error = CommandError(reason)
        if "no longer active" not in reason:
            self._mark_queued_command_failed(entry, error)
        if entry.future is not None and not entry.future.done():
            entry.future.set_exception(error)
        return False

    def _deferred_generation_change(self) -> str | None:
        generation = self._deferred_tx_generation
        if generation is None:
            return None
        connection, provider = generation
        if connection != self._current_tx_target_generation():
            return "connection generation changed"
        if provider != self._captured_provider_generation():
            return "provider generation changed"
        return None

    def _cancel_deferred_entry(self, reason: str) -> None:
        entry = self._deferred_tx_entry
        (
            self._deferred_tx_entry,
            self._deferred_tx_generation,
            self._deferred_tx_lane,
        ) = (None, None, DeferredTxCommandLane())
        if entry is None:
            return
        error = CommandError(f"deferred command cancelled: {reason}")
        self._mark_queued_command_failed(entry, error)
        if entry.future is not None and not entry.future.done():
            entry.future.set_exception(error)

    @classmethod
    def _finish_deferred_entry(cls, entry: Any, *, superseded: bool) -> None:
        message = (
            "deferred command superseded" if superseded else "deferred command expired"
        )
        error: BaseException = (
            CommandError(message) if superseded else TimeoutError(message)
        )
        if superseded and entry.command_service is not None and entry.command_id:
            entry.command_service.expire_command(
                entry.command_id,
                source=entry.source,
                session_id=entry.session_id,
            )
            entry.command_service.emit_lifecycle(
                CommandIntent(
                    id=entry.command_id,
                    name="queued_completion",
                    params={}
                    if entry.session_id is None
                    else {"session_id": entry.session_id},
                    source=entry.source or "internal_policy",
                ),
                "superseded",
                message=message,
            )
        elif not superseded:
            cls._mark_queued_command_failed(entry, error)
        if entry.future is not None and not entry.future.done():
            entry.future.set_exception(error)

    @staticmethod
    def _emit_deferred_entry_held(
        entry: CommandQueueEntry, *, expires_at: float
    ) -> None:
        if entry.command_service is None or entry.command_id is None:
            return
        source: CommandSource = entry.source or "internal_policy"
        params = {} if entry.session_id is None else {"session_id": entry.session_id}
        target = None
        events = entry.command_service.lifecycle_events()
        if isinstance(events, Sequence):
            for event in reversed(events):
                if (
                    event.command_id == entry.command_id
                    and event.source == source
                    and (event.details or {}).get("session_id") == entry.session_id
                ):
                    target = event.target
                    break
        entry.command_service.emit_lifecycle(
            CommandIntent(
                id=entry.command_id,
                name="queued_completion",
                params=params,
                source=source,
                target=target,
            ),
            "queued",
            details={
                "heldBy": "tx_interlock",
                "reason": "tx_active",
                "expiresAt": expires_at,
            },
        )

    @staticmethod
    def _mark_queued_command_failed(entry: Any, exc: BaseException) -> None:
        if entry.command_service is None or entry.command_id is None:
            return
        params: dict[str, Any] = {
            "message": str(exc) or None,
            "timed_out": isinstance(
                exc, (TimeoutError, RigplaneTimeoutError, CatTimeoutError)
            ),
            "session_id": entry.session_id,
        }
        if entry.source is not None:
            params["source"] = entry.source
        entry.command_service.fail_command(entry.command_id, **params)

    # CI-V band codes → Yaesu BS band codes
    _CIV_TO_YAESU_BAND: dict[int, int] = {
        0x00: 0,  # 160m → 1.8M
        0x01: 1,  # 80m  → 3.5M
        0x02: 2,  # 60m  → 5M
        0x03: 3,  # 40m  → 7M
        0x04: 4,  # 30m  → 10M
        0x05: 5,  # 20m  → 14M
        0x06: 6,  # 17m  → 18M
        0x07: 7,  # 15m  → 21M
        0x08: 8,  # 12m  → 24M
        0x09: 9,  # 10m  → 28M
        0x0A: 10,  # 6m   → 50M
        0x0B: 11,  # 4m   → 70M/GEN
        0x0D: 13,  # 2m   → 144M
        0x0E: 14,  # 70cm → 430M
    }

    async def _execute_command(
        self,
        cmd: Any,
        *,
        validate_currency: Callable[[], None] | None = None,
    ) -> None:
        """Dispatch a single command to the radio.

        Commands come from the web UI CommandQueue.  The dispatcher handles
        all command types; unsupported commands fail truthfully.
        """
        cmd = canonicalize_level_command(cmd, self._radio)
        if isinstance(cmd, CommandIntent):
            await execute_command_intent(
                self._radio,
                cmd,
                managed_tx_authority=self._managed_tx_authority,
                validate_currency=validate_currency,
            )
            return
        if self._managed_tx_authority is None:
            decision = evaluate_tx_interlock(
                cmd,
                rf_state=self._current_rf_state(),
            )
            if not decision.allowed and (
                decision.disposition is TxInterlockDisposition.BLOCK
                or classify_tx_interlock(cmd) is TxInterlockDisposition.TX_SAFE
            ):
                raise CommandError(decision.reason)

        from ..._poller_types import (
            PttOff,
            ResetFilterWidth,
            SelectVfo,
            SetAgc,
            SetApf,
            SetAttenuator,
            SetAutoNotch,
            SetBand,
            SetBreakIn,
            SetCompressor,
            SetCompressorLevel,
            SetCwPitch,
            SetDataMode,
            SetDialLock,
            SetDigiSel,
            SetDriveGain,
            SetDualWatch,
            SetFilter,
            SetFilterShape,
            SetFilterWidth,
            SetFreq,
            SetIfShift,
            SetIpPlus,
            SetKeySpeed,
            SetManualNotch,
            SetMemoryMode,
            SetNarrow,
            SetMicGain,
            SetMode,
            SetMonitor,
            SetMonitorGain,
            SetNB,
            SetNBLevel,
            SetNR,
            SetNRLevel,
            SetNotchFilter,
            SetPbtInner,
            SetPbtOuter,
            SetPower,
            SetPowerstat,
            SetPreamp,
            SetRitFrequency,
            SetRitStatus,
            SetRitTxStatus,
            SetSplit,
            SetTwinPeak,
            SetVox,
            SetTunerStatus,
            VfoEqualize,
            VfoSwap,
        )

        radio = self._radio
        name = type(cmd).__name__

        match cmd:
            # ── Core: Frequency / Mode / Band ──
            case SetFreq(freq=freq, receiver=rx):
                await radio.set_freq(freq, receiver=rx)
            case SetMode(mode=mode, receiver=rx):
                await radio.set_mode(mode, receiver=rx)
            case SetBand(band=band):
                yaesu_band = self._CIV_TO_YAESU_BAND.get(band, band)
                await radio.set_band(yaesu_band)
            case SelectVfo(vfo=vfo):
                normalized = vfo.strip().upper()
                receiver_count = radio.receiver_count
                if receiver_count == 1 and normalized in ("A", "VFOA", "MAIN", "0"):
                    code = 0
                elif receiver_count == 1 and normalized in ("B", "VFOB"):
                    code = 1
                elif receiver_count > 1 and normalized in ("A", "VFOA", "MAIN", "0"):
                    code = 0
                elif receiver_count > 1 and normalized in ("B", "VFOB", "SUB", "1"):
                    code = 1
                else:
                    raise CommandError(
                        f"select_vfo({vfo!r}) is unsupported for "
                        f"receiver_count={receiver_count}"
                    )
                await radio.set_vfo_select(code)
            case VfoSwap():
                profile = getattr(radio, "profile", None)
                if (
                    profile is not None
                    and getattr(profile, "vfo_scheme", None) == "ab_shared"
                ):
                    # ab_shared rigs (FTX-1) have one VFO slot per receiver,
                    # so the swap is the receiver-level MAIN↔SUB operation:
                    # the native CAT command (SV;, OM 2508-C).
                    if not profile.supports_command("vfo_swap"):
                        raise NotImplementedError(
                            f"VfoSwap unsupported on {profile.model}: "
                            "profile declares no vfo_swap command"
                        )
                    await radio.swap_main_sub()
                else:
                    if profile is None or (
                        profile.swap_ab_code is None
                        and not profile.supports_command("vfo_swap")
                    ):
                        model = getattr(
                            profile, "model", getattr(radio, "model", "unknown")
                        )
                        raise NotImplementedError(
                            f"VfoSwap unsupported on {model}: "
                            "profile declares no swap_ab_code or vfo_swap command"
                        )
                    await radio.swap_vfo_ab(0)
                await self._post_write_freq_mode_readback()
            case VfoEqualize():
                profile = getattr(radio, "profile", None)
                if (
                    profile is not None
                    and getattr(profile, "vfo_scheme", None) == "ab_shared"
                ):
                    # Same split as VfoSwap: M=S is the receiver-level
                    # MAIN→SUB copy (AB;, OM 2508-C).
                    if not profile.supports_command("vfo_equalize"):
                        raise NotImplementedError(
                            f"VfoEqualize unsupported on {profile.model}: "
                            "profile declares no vfo_equalize command"
                        )
                    await radio.equalize_main_sub()
                else:
                    # MOR-4433 follow-up A: one shared admission rule --
                    # RadioProfile.supports_vfo_command -- so the poller
                    # cannot disagree with capability projection or command
                    # admission. Equalize is the declared vfo_a_to_b copy.
                    if profile is None or not profile.supports_vfo_command(
                        "vfo_equalize"
                    ):
                        model = getattr(
                            profile, "model", getattr(radio, "model", "unknown")
                        )
                        raise NotImplementedError(
                            f"VfoEqualize unsupported on {model}: "
                            "profile declares no equal_ab_code "
                            "or vfo_a_to_b copy primitive"
                        )
                    await radio.equalize_vfo_ab(0)
                await self._post_write_freq_mode_readback()

            # ── PTT ──
            case PttOff():
                await radio.set_ptt(False)
            case SetPowerstat(on=on):
                await radio.set_powerstat(on)

            # ── Audio / RF Levels ──
            case SetMicGain(level=level):
                await radio.set_mic_gain(level)
            case SetPower(level=level, unit=unit):
                if unit != "watts":
                    raise ValueError(
                        f"Yaesu backend expects SetPower unit='watts' "
                        f"(PC command); got unit={unit!r}"
                    )
                await radio.set_power(level)
            case SetDriveGain(level=level):
                await radio.set_drive_gain(level)

            # ── RF Front End ──
            case SetAttenuator(db=db):
                await radio.set_attenuator_level(db)
            case SetPreamp(level=level, receiver=receiver):
                await radio.set_preamp(level, receiver)

            # ── DSP / Noise ──
            # Receiver forwarded per-arm; pinned by
            # test_execute_command_forwards_the_receiver_to_the_radio.
            case SetAgc(mode=mode, receiver=rx):
                await radio.set_agc(mode, receiver=rx)
            case SetNB(on=on, receiver=rx):
                await radio.set_nb(on, receiver=rx)
            case SetNR(on=on, receiver=rx):
                await radio.set_nr(on, receiver=rx)
            case SetNBLevel(level=level, receiver=rx):
                await radio.set_nb_level(level, receiver=rx)
            case SetNRLevel(level=level, receiver=rx):
                await radio.set_nr_level(level, receiver=rx)
            case SetAutoNotch(on=on, receiver=rx):
                await radio.set_auto_notch(on, receiver=rx)
            case SetManualNotch(on=on, receiver=rx):
                await radio.set_manual_notch(on, receiver=rx)
            case SetNarrow(on=on, receiver=rx):
                await radio.set_narrow(on, receiver=rx)
            case SetNotchFilter(level=level, receiver=rx):
                await radio.set_manual_notch_freq(level, receiver=rx)

            # ── Filters ──
            case SetFilter(filter_num=_num):
                raise NotImplementedError(
                    "SetFilter unsupported by Yaesu CAT dispatcher"
                )
            case SetFilterWidth(width=width, receiver=rx):
                await radio.set_filter_width(width, receiver=rx)
            case ResetFilterWidth(receiver=rx):
                # MOR-2535: the radio resolves its own mode-dependent
                # default; the width field's post-write readback (the
                # command-service expectation tracked after dispatch plus
                # the ordinary poll) delivers the resolved Hz value.
                await radio.reset_filter_width(receiver=rx)
            case SetFilterShape(shape=_shape):
                raise NotImplementedError(
                    "SetFilterShape unsupported by Yaesu CAT dispatcher"
                )
            case SetPbtInner() | SetPbtOuter():
                raise NotImplementedError(f"{name} unsupported by Yaesu CAT dispatcher")

            # ── IF Shift ──
            case SetIfShift(offset=offset, receiver=rx):
                await radio.set_if_shift(offset, receiver=rx)

            # ── CW ──
            case SetKeySpeed(speed=speed):
                await radio.set_keyer_speed(speed)
            case SetCwPitch(value=value):
                await radio.set_cw_pitch(value)
            case SetBreakIn(mode=mode):
                await radio.set_break_in(mode)

            # ── TX Controls ──
            case SetCompressor(on=on):
                await radio.set_processor(on)
            case SetCompressorLevel(level=level):
                await radio.set_processor_level(level)
            case SetVox(on=on):
                await radio.set_vox(on)
            case SetTunerStatus(value=value):
                await radio.set_tuner_status(value)
            case SetMonitor(on=on):
                await radio.set_monitor_on(on)
            case SetMonitorGain(level=level):
                await radio.set_monitor_level(level)
            case SetSplit(on=on):
                await radio.set_split(on)

            # ── RIT / Clarifier ──
            case SetRitStatus(on=on):
                # Canonical name; read-modify-write preserves XIT bit.
                await radio.set_rit_status(on)
            case SetRitTxStatus(on=on):
                # Canonical name; read-modify-write preserves RIT bit.
                await radio.set_rit_tx_status(on)
            case SetRitFrequency(freq=freq):
                await radio.set_rit_frequency(freq)

            # ── Data Mode ──
            case SetDataMode(mode=mode):
                await radio.set_data_mode(mode)

            # ── Dial Lock ──
            case SetDialLock(on=on):
                await radio.set_lock(on)

            # ── Dual Watch ──
            case SetDualWatch(on=on):
                await radio.set_dual_watch(on)

            # ── APF (Audio Peak Filter) ──
            case SetApf(mode=mode, receiver=rx):
                await radio.set_audio_peak_filter(mode, receiver=rx)

            case SetMemoryMode(channel=channel, group=group):
                await radio.set_memory_mode(channel, group)

            # ── IC-7610-specific (not applicable) ──
            case SetIpPlus() | SetTwinPeak() | SetDigiSel():
                raise NotImplementedError(f"{name} unsupported by Yaesu CAT dispatcher")

            case _:
                raise NotImplementedError(f"{name} unsupported by Yaesu CAT dispatcher")

        logger.info("CMD: %s", name)

    # ------------------------------------------------------------------
    # Poll actions
    # ------------------------------------------------------------------

    async def _poll_fast(self) -> None:
        """Fast group: S-meter (RX) or ALC/Power/COMP/SWR meters (TX)."""
        if await self._emit_fast_observations():
            return

        state = self._radio.radio_state

        if state.ptt and "meters" in self._caps:
            # TX meters — poll ALC, Power, COMP, SWR during transmit
            try:
                state.alc_meter = await self._radio.get_alc_meter()
            except Exception:
                logger.debug("YaesuCatPoller: get_alc_meter failed", exc_info=True)
            try:
                state.power_meter = await self._radio.get_power_meter()
            except Exception:
                logger.debug("YaesuCatPoller: get_power_meter failed", exc_info=True)
            try:
                state.comp_meter = await self._radio.get_comp_meter()
            except Exception:
                logger.debug("YaesuCatPoller: get_comp_meter failed", exc_info=True)
            try:
                state.swr_meter = await self._radio.get_swr_meter()
            except Exception:
                logger.debug("YaesuCatPoller: get_swr failed", exc_info=True)
        else:
            # RX meters — S-meter for main and sub receivers
            raw_main = await self._radio.get_s_meter(0)
            self._ema_s_main = self._apply_ema(raw_main, self._ema_s_main)
            state.main.s_meter = int(round(self._ema_s_main))

            if "dual_rx" in self._caps:
                try:
                    raw_sub = await self._radio.get_s_meter(1)
                    self._ema_s_sub = self._apply_ema(raw_sub, self._ema_s_sub)
                    state.sub.s_meter = int(round(self._ema_s_sub))
                except NotImplementedError:
                    pass
                except Exception:
                    logger.debug(
                        "YaesuCatPoller: sub S-meter unavailable", exc_info=True
                    )

        self._emit_legacy_state()

    async def _poll_medium(self) -> None:
        """Medium group: frequency, mode, PTT."""
        if await self._emit_medium_observations():
            return

        await self._radio.get_freq(0)
        await self._radio.get_mode(0)

        if "dual_rx" in self._caps:
            await self._radio.get_freq(1)
            await self._radio.get_mode(1)

        await self._radio.get_ptt()

        # Filter width — in medium poll for responsive knob tracking
        if "filter_width" in self._caps:
            self._radio.radio_state.main.filter_width = (
                await self._radio.get_filter_width(0)
            )

        self._emit_legacy_state()

    async def _poll_slow(self) -> None:
        """Slow group: AGC, levels, DSP, TX settings.

        Only polls parameters declared in the rig's TOML capabilities.
        Core items (AGC, mic gain) are always polled; feature-specific
        items are gated by ``self._caps`` to avoid hitting methods
        that raise ``NotImplementedError``.
        """
        if await self._emit_slow_control_observations():
            return

        state = self._radio.radio_state
        radio = self._radio
        caps = self._caps

        # -- AGC (always) --
        try:
            state.main.agc = await radio.get_agc(0)
        except NotImplementedError:
            pass
        except Exception:
            logger.debug("YaesuCatPoller: get_agc failed", exc_info=True)

        # -- AF level --
        if "af_level" in caps:
            try:
                state.main.af_level = await radio.get_af_level(0)
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_af_level failed", exc_info=True)

        # -- RF gain --
        if "rf_gain" in caps:
            try:
                state.main.rf_gain = await radio.get_rf_gain(0)
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_rf_gain failed", exc_info=True)

        # -- Squelch --
        if "squelch" in caps:
            try:
                state.main.squelch = await radio.get_squelch(0)
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_squelch failed", exc_info=True)

        # -- SUB receiver levels --
        if "dual_rx" in caps:
            try:
                state.sub.af_level = await radio.get_af_level(1)
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_af_level(sub) failed", exc_info=True)
            try:
                state.sub.rf_gain = await radio.get_rf_gain(1)
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_rf_gain(sub) failed", exc_info=True)
            try:
                state.sub.squelch = await radio.get_squelch(1)
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_squelch(sub) failed", exc_info=True)

        # -- DSP: NB/NR levels, auto notch --
        if "nb" in caps:
            try:
                nb_level = await radio.get_nb_level(0)
                state.main.nb_level = nb_level
                state.main.nb = nb_level > 0
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_nb_level failed", exc_info=True)

        if "nr" in caps:
            try:
                nr_level = await radio.get_nr_level(0)
                state.main.nr_level = nr_level
                state.main.nr = nr_level > 0
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_nr_level failed", exc_info=True)

        if "notch" in caps:
            try:
                state.main.auto_notch = await radio.get_auto_notch(0)
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_auto_notch failed", exc_info=True)

        # -- TX power --
        if "tx" in caps:
            try:
                _, watts = await radio.get_power()
                state.power_level = watts
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_power failed", exc_info=True)

        # -- Mic gain (always) --
        try:
            state.mic_gain = await radio.get_mic_gain()
        except NotImplementedError:
            pass
        except Exception:
            logger.debug("YaesuCatPoller: get_mic_gain failed", exc_info=True)

        # -- Split --
        if "split" in caps:
            try:
                state.split = await radio.get_split()
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_split failed", exc_info=True)

        # -- VOX --
        if "vox" in caps:
            try:
                state.vox_on = await radio.get_vox()
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_vox failed", exc_info=True)

        # -- Dial lock --
        if "dial_lock" in caps:
            try:
                state.dial_lock = await radio.get_lock()
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_lock failed", exc_info=True)

        # -- Speech processor (COMP/PROC) --
        if "compressor" in caps:
            try:
                state.compressor_on = await radio.get_processor()
                state.compressor_level = await radio.get_processor_level()
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_processor failed", exc_info=True)

        # -- ATT / Preamp --
        if "attenuator" in caps:
            try:
                state.main.att = int(await radio.get_attenuator(0))
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_attenuator failed", exc_info=True)

        if "preamp" in caps:
            try:
                state.main.preamp = await radio.get_preamp(0)
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_preamp failed", exc_info=True)

        # -- Antenna tuner --
        if "tuner" in caps:
            try:
                state.tuner_status = await radio.get_tuner()
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_tuner failed", exc_info=True)

        # -- Contour / S-DX --
        if "contour" in caps:
            try:
                state.main.contour = await radio.get_contour(0)
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_contour failed", exc_info=True)

        # -- IF Shift --
        if "if_shift" in caps:
            try:
                state.main.if_shift = await radio.get_if_shift(0)
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_if_shift failed", exc_info=True)

        # -- Clarifier (RIT/XIT) --
        if "rit" in caps or "xit" in caps:
            try:
                rx_clar, tx_clar = await radio.get_clarifier()
                if "rit" in caps:
                    state.rit_on = rx_clar
                if "xit" in caps:
                    state.rit_tx = tx_clar
                state.rit_freq = await radio.get_clarifier_freq()
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_clarifier failed", exc_info=True)

        # -- Manual notch state + freq --
        if "notch" in caps:
            try:
                notch_on, notch_freq = await radio.get_manual_notch()
                state.main.manual_notch = notch_on
                state.main.manual_notch_freq = notch_freq
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_manual_notch failed", exc_info=True)

        # -- Narrow filter mode (always — lightweight query) --
        try:
            state.main.narrow = await radio.get_narrow()
        except NotImplementedError:
            pass
        except Exception:
            logger.debug("YaesuCatPoller: get_narrow failed", exc_info=True)

        # -- CW parameters --
        if "cw" in caps:
            try:
                state.key_speed = await radio.get_keyer_speed()
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_keyer_speed failed", exc_info=True)
            try:
                # state.cw_pitch is Hz; get_cw_pitch returns Hz (300-1050)
                state.cw_pitch = await radio.get_cw_pitch()
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_cw_pitch failed", exc_info=True)
            try:
                # FTX-1 CAT only has binary on/off — no semi/full distinction
                state.break_in = 1 if await radio.get_break_in() else 0
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_break_in failed", exc_info=True)
            try:
                state.break_in_delay = await radio.get_break_in_delay()
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_break_in_delay failed", exc_info=True)
            try:
                state.cw_spot = await radio.get_cw_spot()
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_cw_spot failed", exc_info=True)

        # -- RX/TX function mode (FR/FT) — Yaesu-specific extension --
        if "dual_rx" in caps:
            if state.yaesu is None:
                state.yaesu = YaesuStateExtension()
            try:
                state.yaesu.rx_func_mode = await radio.get_rx_func()
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_rx_func failed", exc_info=True)
            try:
                state.yaesu.tx_func_mode = await radio.get_tx_func()
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_tx_func failed", exc_info=True)

        # -- VFO select --
        if radio.supports_command("get_vfo_select"):
            try:
                state.vfo_select = await radio.get_vfo_select()
            except NotImplementedError:
                pass
            except Exception:
                logger.debug("YaesuCatPoller: get_vfo_select failed", exc_info=True)

        if self._callback is not None:
            self._callback(state)
