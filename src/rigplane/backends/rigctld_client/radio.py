"""RigPlane Radio adapter for an external Hamlib ``rigctld`` server."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Sequence

from ...exceptions import CommandError, CommandRejectedError
from ...exceptions import ConnectionError as RadioConnectionError
from ...exceptions import TimeoutError as RadioTimeoutError
from ...core.capabilities import CAP_FILTER_WIDTH_READBACK
from ...core.command_dispatch import ManagedWriteAdmission, execute_command_intent
from ...core.command_service import FrequencyRefusal
from ...core.priority_exchange import ExchangeTier
from ...core.radio_protocol import (
    PhysicalWriteReadbackResult,
    PhysicalWriteReadbackStatus,
)
from ...core.state_pipeline_contracts import (
    CommandIntent,
    CommandSource,
    FieldPath,
    Observation,
    SourceMetadata,
)
from ...core.tx_observation import TxStateReading
from ...core.types import MeterCalibrationPoint
from ...profiles import attenuator_on_step
from ...radio_state import RadioState
from ...runtime._poller_types import (
    canonicalize_level_command,
    execute_command_queue_entry,
    execute_positive_tx_queue_entry,
    validate_command_queue_entry_currency,
)
from ...runtime.callable_support import supports_explicit_callable
from ...runtime.managed_tx_effect_lane import (
    ReleaseLinkTiming,
    attempt_cancellation,
    note_written,
    written_notice,
)
from ...runtime.managed_tx_state import (
    AbortOperation,
    ActuationOperation,
    ActuationResult,
    EffectToken,
)
from .transport import (
    _MODE_NAME,
    RigctldCommandError,
    RigctldControlSupport,
    RigctldLevelSupport,
    RigctldTransport,
    parse_dump_state_attenuator_values,
    parse_dump_state_control_support,
    parse_dump_state_level_support,
    parse_dump_state_preamp_values,
)
from ...runtime.startup_steps import startup_step
from ...runtime.managed_tx_composition import release_managed_tx_before_retirement

if TYPE_CHECKING:
    from ..._poller_types import CommandQueue, CommandQueueEntry
    from ...core.command_service import CommandService
    from ...core.state_acquisition_policy import RadioAcquisitionProfile
    from .observations import RigctldClientObservationAdapter

logger = logging.getLogger(__name__)

_SUPPORTED_COMMANDS = {
    "get_freq",
    "set_freq",
    "get_mode",
    "set_mode",
    "get_ptt",
    "set_ptt",
    "get_rf_gain",
    "set_rf_gain",
    "get_af_level",
    "set_af_level",
    "get_preamp",
    "set_preamp",
    "get_attenuator",
    "set_attenuator",
    "get_attenuator_level",
    "set_attenuator_level",
    "get_nb",
    "set_nb",
    "get_nr",
    "set_nr",
    "get_s_meter",
    "get_power_meter",
    "get_swr",
    "get_rf_power",
    "set_rf_power",
}

#: MOR-6177: the level statement each meter/power command needs; a command
#: whose level the daemon does not list is not supported.
_LEVEL_COMMAND_REQUIREMENTS = {
    "get_s_meter": "strength",
    "get_power_meter": "power_meter",
    "get_swr": "swr",
    "get_rf_power": "rfpower_get",
    "set_rf_power": "rfpower_set",
}

#: MOR-6175/MOR-6176. The largest value ``set_mode``'s ``filter_width``
#: carries as a filter NUMBER: the :class:`Radio` protocol says "1-3 on
#: Icom, varies by vendor", and the senders on that meaning -- the web
#: ``set_mode`` with a recalled filter, the presets, the bundled rigctld
#: server's own conversion -- all send 1-3. This daemon's ``M`` takes a
#: width in Hz, and no passband is 1..3 Hz wide.
_FILTER_NUMBER_MAX = 3

#: MOR-6250: rigctld can echo an ``F`` from its cache before reading the radio.
_FREQUENCY_ECHO_WINDOW_S = 1.0

#: MOR-6177: Hamlib's ``STRENGTH`` unit is dB relative to S9, 6 dB per
#: S-unit -- the same table serves every Hamlib radio. ``raw`` is display
#: geometry only; the state value is already the ``actual`` dB.
_HAMLIB_S_METER_CALIBRATION: list[MeterCalibrationPoint] = [
    *(
        {"raw": 6 * unit, "actual": float(6 * unit - 54), "label": f"S{unit}"}
        for unit in range(10)
    ),
    *(
        {"raw": 54 + over, "actual": float(over), "label": f"S9+{over}"}
        for over in range(10, 61, 10)
    ),
]

#: MOR-6177: SWR scale geometry for a meter that already answers a true
#: ratio. The knots only set the bar's span and its top label.
_HAMLIB_SWR_CALIBRATION: list[MeterCalibrationPoint] = [
    {"raw": 0, "actual": 1.0, "label": "1.0"},
    {"raw": 64, "actual": 1.5, "label": "1.5"},
    {"raw": 96, "actual": 2.0, "label": "2.0"},
    {"raw": 160, "actual": 3.0, "label": "3.0"},
    {"raw": 255, "actual": 5.0, "label": "5.0+"},
]


@dataclass(frozen=True, slots=True)
class _ReadbackCorrelation:
    command_id: str
    source: CommandSource
    session_id: str | None
    path: FieldPath
    value: Any
    command_service: "CommandService"
    provider_generation: int | None
    readback_after_monotonic: float
    expires_at_monotonic: float


@dataclass(frozen=True, slots=True)
class _FrequencyCheck:
    """One accepted ``F`` whose effect the radio still has to show (MOR-6250).

    ``kept`` holds the frequencies the radio may have stood on when the
    write went out: the last one read, and the earlier writes no read has
    confirmed yet.
    """

    # MOR-6471: no radio we serve resolves coarser than 10 Hz in any mode,
    # so a requested change smaller than that — a 1 Hz move on a radio
    # that tunes in 10 Hz steps — leaves the radio where it stood and is
    # never reported as a refusal.
    SUB_STEP_THRESHOLD_HZ = 10

    entry: "CommandQueueEntry"
    requested: int
    kept: frozenset[int]
    written_at_monotonic: float
    seen_unchanged: bool = False


class RigctldClientObservationPoller:
    """Production observation poller for external Hamlib rigctld reads."""

    def __init__(
        self,
        radio: "RigctldClientRadio",
        callback: Callable[[Sequence["Observation"]], None],
        *,
        medium_interval: float,
        slow_interval: float,
        command_queue: "CommandQueue | None" = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._radio = radio
        self._callback = callback
        self._command_queue = command_queue
        self._medium_interval = medium_interval
        self._slow_interval = slow_interval
        self._tasks: list[asyncio.Task[None]] = []
        self._stop_requested = False
        self._draining_commands = False
        self._slow_readback_commands: set[type] = set()
        self._pending_readback_entries: list[_ReadbackCorrelation] = []
        self._frequency_check: _FrequencyCheck | None = None
        self._capture_provider_generation: Callable[[], int] | None = None
        self._clock = clock
        self._managed_tx_authority: ManagedWriteAdmission | None = None
        self._connection_generation_capture = self._current_connection_generation
        self._connection_generation_bound = False
        self._bind_connection_generation()

    def bind_managed_tx_authority(self, authority: ManagedWriteAdmission) -> None:
        if self._managed_tx_authority is not None:
            raise RuntimeError("managed transmit authority is already bound")
        self._managed_tx_authority = authority

    def _current_connection_generation(self) -> object | None:
        transport = self._radio._transport
        return transport._writer if transport.connected else None

    def _bind_connection_generation(self) -> None:
        if self._command_queue is None or self._connection_generation_bound:
            return
        self._command_queue.bind_connection_generation(
            self._connection_generation_capture
        )
        self._connection_generation_bound = True

    def bind_provider_generation(
        self,
        *,
        capture: Callable[[], int],
        advance: Callable[[], int] | None = None,
    ) -> None:
        self._capture_provider_generation = capture
        if advance is None:
            self._radio.bind_provider_generation()
            return

        def retire_and_advance() -> int:
            self._finish_readbacks(self._pending_readback_entries, "provider_lost")
            self._slow_readback_commands.clear()
            self._frequency_check = None
            return advance()

        self._radio.bind_provider_generation(advance=retire_and_advance)

    def _stamp_provider_generation(
        self, observations: Sequence[Observation], generation: int | None
    ) -> tuple[Observation, ...]:
        if generation is None:
            return tuple(observations)
        return tuple(
            replace(observation, provider_generation=generation)
            for observation in observations
        )

    def _provider_generation_is_current(self, generation: int | None) -> bool:
        capture = self._capture_provider_generation
        return capture is None or generation == capture()

    async def start(self) -> None:
        if self._tasks:
            return
        self._bind_connection_generation()
        self._stop_requested = False
        loop = asyncio.get_running_loop()
        self._tasks = [
            loop.create_task(self._run_loop(self._poll_medium, self._medium_interval)),
            loop.create_task(self._run_loop(self._poll_slow, self._slow_interval)),
        ]
        queue = self._command_queue
        if queue is not None:
            self._tasks.append(loop.create_task(self._run_commands(queue)))

    async def stop(self) -> None:
        self._stop_requested = True
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self._command_queue is not None and self._connection_generation_bound:
            self._command_queue.unbind_connection_generation(
                self._connection_generation_capture
            )
            self._connection_generation_bound = False
        self._finish_readbacks(self._pending_readback_entries, "cancelled")
        self._slow_readback_commands.clear()
        self._frequency_check = None

    async def _run_commands(self, queue: CommandQueue) -> None:
        while not self._stop_requested:
            try:
                await queue.wait()
                if self._stop_requested:
                    return
                self._draining_commands = True
                await self._drain_commands()
            except Exception:
                logger.exception("rigctld-client command consumer failed")
            else:
                continue
            finally:
                self._draining_commands = False
            if not self._stop_requested:
                await asyncio.sleep(self._medium_interval)

    async def _run_loop(
        self,
        poll: Callable[[], Awaitable[float | None]],
        interval: float,
    ) -> None:
        while not self._stop_requested:
            next_poll_at = None
            try:
                next_poll_at = await poll()
            except asyncio.CancelledError:
                raise
            except Exception:
                if self._stop_requested:
                    return
                logger.warning("rigctld-client observation poll failed", exc_info=True)
                await self._reconnect_transport()
            if self._stop_requested:
                return
            delay = interval
            if next_poll_at is not None:
                delay = min(delay, max(0.0, next_poll_at - self._clock()))
            await asyncio.sleep(delay)

    async def _reconnect_transport(self) -> None:
        """Reopen the transport a failed poll cycle left closed (MOR-2757).

        A read timeout retires the connection
        (``RigctldTransport._read_line`` → ``_close_connection``), and
        nothing else in production reopens it — the reconnect loops in
        ``runtime/radio_reconnect.py`` are Icom-only and the HTTP
        ``/api/v1/radio/connect`` endpoint is operator-triggered — so
        without this the next cycle would fail in ``_write_line`` without
        ever querying rigctld again: one timeout ended polling for good.
        Reuse the transport's own ``connect()`` — the same open path
        startup uses — rather than a second reconnect mechanism; both
        loops may race here, and its lifecycle lock plus the ``connected``
        short-circuit make that safe. A reopened socket then re-arms the
        managed-TX provider through the same shared step ``connect()``
        ends with (MOR-6174). An *intentional* disconnect
        (``RigctldClientRadio.disconnect``, e.g. the operator's
        ``/api/v1/radio/disconnect``) is never undone here: the radio's
        ``_intentional_disconnect`` flag — the IcomRadio idiom — makes
        this return without reopening; the next ``connect()`` clears the
        flag and polling resumes.
        """

        if self._radio._intentional_disconnect:
            return
        transport = self._radio._transport
        if transport.connected:
            return
        try:
            await transport.connect()
        except Exception:
            logger.warning("rigctld-client transport reconnect failed", exc_info=True)
            return
        # MOR-6174: a reconnected socket is a new command path, so it
        # re-arms the managed-TX provider exactly like ``connect()``
        # does — no second mechanism. Without this the authority stays
        # provider-less and every ``transmit_on`` is refused with
        # ``authority_unavailable`` until the operator reconnects, while
        # a release (``force_off``) never needs the provider and keeps
        # working throughout.
        # MOR-6232 review: a new connection also means a new preamp
        # statement -- forget the previous daemon's values and read them
        # again through the same shared step ``connect()`` uses (a
        # release that is owed still goes first, and a read that retires
        # the link reopens once without asking again instead of re-asking
        # on every poll cycle). The mode list keeps the MOR-6175 rule:
        # the same address is the same daemon, so this reconnect neither
        # forgets it nor asks ``M ?`` again.
        try:
            await self._radio._publish_managed_tx_command_path()
        except Exception:
            logger.warning("rigctld-client managed TX re-arm failed", exc_info=True)
        if self._stop_requested:
            # Python 3.11's ``wait_for`` drops a cancellation that meets a
            # finished connect, so ``stop()`` would wait for these reads.
            return
        await self._radio._forget_and_read_daemon_statement()  # noqa: SLF001

    async def _poll_medium(self) -> float | None:
        from .observations import RigctldClientObservationAdapter

        capture = self._capture_provider_generation
        provider_generation = None if capture is None else capture()
        if not self._tasks:
            # A manually driven cycle has no separate queue consumer.
            await self._drain_commands()

        frequency_check_at_read: _FrequencyCheck | None = None
        echo_until: float | None = None

        async def read_frequency() -> int:
            nonlocal frequency_check_at_read, echo_until
            value = await self._radio._query_frequency()  # noqa: SLF001
            check = self._frequency_check
            frequency_check_at_read = check
            if self._provider_generation_is_current(provider_generation):
                if (
                    check is not None
                    and value == check.requested
                    and self._clock()
                    < check.written_at_monotonic + _FREQUENCY_ECHO_WINDOW_S
                ):
                    echo_until = check.written_at_monotonic + _FREQUENCY_ECHO_WINDOW_S
                else:
                    # A queued write can run between this read and publication.
                    self._radio.radio_state.main.freq = value
            return value

        adapter = RigctldClientObservationAdapter(
            self._radio,
            clock=self._clock,
            frequency_reader=read_frequency,
            on_link_evidence_change=lambda: self._callback(()),
        )
        observations: list["Observation"] = list(
            await adapter.read_freq_mode_controls()
        )
        next_poll_at = None
        # MOR-4456: publish the answered critical reads BEFORE asking `t` —
        # a `t` timeout retires the transport and the raise below would
        # discard these unpublished observations, starving the startup
        # gate of the freq/mode answers it still blocks on. The batch
        # below then carries only what is read after `t`.
        if self._provider_generation_is_current(provider_generation):
            early_echo: tuple[Observation, ...] = ()
            frequency = next(
                (item for item in observations if item.path.name == "freq_hz"), None
            )
            if frequency is not None and echo_until is not None:
                # A cached target is display evidence only. Read again after
                # the echo window, before the command's correlation expires.
                observations.remove(frequency)
                early_echo = self._stamp_provider_generation(
                    (frequency,), provider_generation
                )
                frequency = None
                next_poll_at = echo_until
            readbacks = self._annotate_readback_observations(
                self._stamp_provider_generation(observations, provider_generation)
            )
            self._callback((*early_echo, *readbacks))
            if (
                frequency is not None
                and frequency_check_at_read is self._frequency_check
            ):
                self._check_frequency_was_accepted(frequency)
        observations = []

        def _publish_unknown_ptt() -> None:
            if not self._provider_generation_is_current(provider_generation):
                return
            unknown = adapter.observed_ptt_observation(None)
            try:
                self._callback(
                    self._stamp_provider_generation((unknown,), provider_generation)
                )
            except Exception:
                logger.warning(
                    "rigctld-client PTT error observation publication failed",
                    exc_info=True,
                )

        ptt: Observation | None = None
        if self._radio._ptt_read_demoted:  # noqa: SLF001
            # MOR-4456: the transmit-state read demoted itself after its
            # first timeout — publish unknown without asking ``t``, so a
            # silent ``t`` reconnects exactly once for the life of this
            # radio object. A refused ``t`` never demotes (below).
            _publish_unknown_ptt()
        else:
            try:
                ptt = await adapter.read_ptt()
            except (asyncio.TimeoutError, RadioTimeoutError):
                self._radio._demote_ptt_read_after_timeout()  # noqa: SLF001
                _publish_unknown_ptt()
                raise
            except RadioConnectionError:
                _publish_unknown_ptt()
                raise
            except CommandError:
                # MOR-4456: a refused (or malformed) `t` is an answer, not a
                # link failure — publish unknown for this cycle and keep the
                # cycle: the VFO and web-command readbacks still run and
                # publish below. Only timeouts and transport errors raise, as
                # before (a `t` timeout still closes the connection and still
                # reconnects; PTT left the critical set, so it no longer
                # counts in `_critical_read_timeouts`).
                _publish_unknown_ptt()
        if ptt is not None and self._provider_generation_is_current(
            provider_generation
        ):
            observed_ptt = adapter.observed_ptt_observation(
                ptt.value, timestamp_monotonic=ptt.timestamp_monotonic
            )
            self._callback(
                self._stamp_provider_generation((observed_ptt,), provider_generation)
            )
        if ptt is not None:
            observations.append(ptt)
        # MOR-6177: meters ride the medium tier BEHIND the critical reads
        # and the transmit-state read, so they never delay PTT or
        # frequency. The just-read PTT picks the side: STRENGTH in
        # receive, the power and SWR meters only while transmitting.
        observations.extend(
            await adapter.read_meters(transmitting=bool(ptt and ptt.value))
        )
        active_vfo = await adapter.read_active_vfo()
        if active_vfo is not None:
            observations.append(active_vfo)
        while self._slow_readback_commands and self._provider_generation_is_current(
            provider_generation
        ):
            slow_readbacks = self._slow_readback_commands
            self._slow_readback_commands = set()
            observations.extend(
                await _read_drained_slow_control_readbacks(adapter, slow_readbacks)
            )
        if not self._provider_generation_is_current(provider_generation):
            self._finish_retired_readbacks(provider_generation)
            return None
        self._callback(
            self._annotate_readback_observations(
                self._stamp_provider_generation(observations, provider_generation)
            )
        )
        # MOR-6175: the mode list, if connect() has not read it: one
        # ordinary read, made when the link is up and nothing is owed --
        # never ahead of a queued command. MOR-6232 reads the preamp
        # values the same way, in the same gap.
        if self._can_read_daemon_metadata():
            await self._radio._read_modes_once()  # noqa: SLF001
        if self._can_read_daemon_metadata():
            await self._radio._read_preamp_lists_once()  # noqa: SLF001
        return next_poll_at

    def _can_read_daemon_metadata(self) -> bool:
        queue = self._command_queue
        return not (
            self._stop_requested
            or self._draining_commands
            or (queue is not None and queue.has_commands)
        )

    async def _poll_slow(self) -> None:
        from .observations import RigctldClientObservationAdapter

        capture = self._capture_provider_generation
        provider_generation = None if capture is None else capture()
        adapter = RigctldClientObservationAdapter(self._radio, clock=self._clock)
        observations = list(await adapter.read_slow_controls())
        # MOR-6177: the output power setting is a setting-class read; it
        # rides the slow lane with the other operator controls.
        observations.extend(await adapter.read_power_level_observations())
        if not self._provider_generation_is_current(provider_generation):
            self._finish_retired_readbacks(provider_generation)
            return
        self._callback(
            self._annotate_readback_observations(
                self._stamp_provider_generation(observations, provider_generation)
            )
        )

    async def _drain_commands(self) -> None:
        """Process one ordered turn of the shared command queue."""
        if self._command_queue is None or not self._command_queue.has_commands:
            return

        def validate_currency(entry: "CommandQueueEntry") -> None:
            assert self._command_queue is not None
            capture = self._capture_provider_generation
            validate_command_queue_entry_currency(
                entry,
                now=self._clock(),
                provider_generation=None if capture is None else capture(),
                connection_generation=self._current_connection_generation(),
                session_is_live=self._command_queue.session_is_live,
                require_connection_generation=(
                    self._managed_tx_authority is not None
                    and (
                        entry.positive_tx_submission is not None
                        or isinstance(entry.command, CommandIntent)
                    )
                ),
            )

        async def execute_entry(entry: "CommandQueueEntry") -> None:
            cmd = entry.command
            capture = self._capture_provider_generation
            generation = None if capture is None else capture()
            correlation = _readback_correlation_for_entry(
                entry,
                dispatched_at=self._clock(),
                provider_generation=generation,
            )
            try:
                validate_currency(entry)
                if entry.positive_tx_submission is not None:
                    await execute_positive_tx_queue_entry(entry)
                    return
                await self._execute_command(
                    cmd, validate_currency=lambda: validate_currency(entry)
                )
            except Exception as exc:
                if correlation is not None:
                    self._finish_readbacks((correlation,), "rejected")
                self._mark_queued_command_failed(entry, exc)
                raise
            if self._provider_generation_is_current(generation):
                if correlation is not None:
                    # An earlier read can finish while this write waits for
                    # the wire. Only evidence after the write ACK can settle it.
                    correlation = replace(
                        correlation, readback_after_monotonic=self._clock()
                    )
                self._track_readback_entry(cmd, correlation)
                self._track_frequency_write(entry)
                self._slow_readback_commands.add(type(cmd))
            elif correlation is not None:
                self._finish_readbacks((correlation,), "provider_lost")

        for _ in range(self._command_queue.pending_count):
            entry = self._command_queue.take_entry()
            if entry is None:
                break
            cmd = entry.command
            if entry.future is not None and entry.future.cancelled():
                logger.debug(
                    "rigctld-client observation poller: skipping cancelled command %s",
                    type(cmd).__name__,
                )
                continue
            try:
                await execute_command_queue_entry(entry, execute_entry)
            except Exception:
                logger.warning(
                    "rigctld-client observation poller: command %s failed",
                    type(cmd).__name__,
                    exc_info=True,
                )

    def _track_frequency_write(self, entry: "CommandQueueEntry") -> None:
        """Remember an accepted ``F`` until a read shows what it did."""
        from ..._poller_types import SelectVfo, SetFreq

        if isinstance(entry.command, SelectVfo):
            # The next read answers for the other VFO.
            self._frequency_check = None
        if not isinstance(entry.command, SetFreq):
            return
        kept = {self._radio.radio_state.main.freq}
        previous = self._frequency_check
        if previous is not None:
            kept |= {previous.requested, *previous.kept}
        self._frequency_check = _FrequencyCheck(
            entry=entry,
            requested=entry.command.freq,
            kept=frozenset(kept),
            written_at_monotonic=self._clock(),
        )

    def _check_frequency_was_accepted(self, frequency: Observation) -> None:
        """Report a frequency the daemon accepted and the radio refused.

        MOR-6250. rigctld answers ``RPRT 0`` when the radio rejects the
        frequency (FTX-1 outside its bands), so only the readback tells.
        Refused means the radio still stands where it stood before the
        write; a value rounded to the radio's own step is not a refusal.
        Two polls in a row must say so, because a radio may answer the
        first read before it has finished moving. MOR-6471: a requested
        change below every served radio's tuning resolution is not a
        refusal either — the radio cannot move it.
        """
        check = self._frequency_check
        if check is None or frequency.value is None:
            return
        observed = frequency.value
        if observed == check.requested or observed not in check.kept:
            self._frequency_check = None
            return
        if abs(check.requested - observed) < check.SUB_STEP_THRESHOLD_HZ:
            # MOR-6471: a change smaller than the threshold leaves the
            # radio standing where it was — the 1 Hz scroll — and is not
            # a refusal. The threshold itself or larger still reports: a
            # radio that cannot move 10 Hz is genuinely stuck.
            self._frequency_check = None
            return
        if not check.seen_unchanged:
            self._frequency_check = replace(check, seen_unchanged=True)
            return
        self._frequency_check = None
        refusal = FrequencyRefusal(requested_hz=check.requested, kept_hz=observed)
        logger.warning("rigctld-client frequency refused: %s", refusal)
        self._mark_queued_command_failed(
            check.entry, CommandError(str(refusal)), details=refusal.to_details()
        )

    def _track_readback_entry(
        self, command: Any, correlation: _ReadbackCorrelation | None
    ) -> None:
        replaced = [
            entry
            for entry in self._pending_readback_entries
            if _physical_command_targets_path(command, entry.path)
        ]
        self._finish_readbacks(replaced, "superseded")
        if correlation is not None:
            self._pending_readback_entries.append(correlation)

    def _finish_readbacks(
        self,
        entries: Sequence[_ReadbackCorrelation],
        status: PhysicalWriteReadbackStatus,
        observation: Observation | None = None,
    ) -> None:
        self._pending_readback_entries = [
            entry for entry in self._pending_readback_entries if entry not in entries
        ]
        if status != "reconciled":
            _discard_readback_correlations(entries)
        for entry in entries:
            self._radio._publish_physical_write_result(  # noqa: SLF001
                PhysicalWriteReadbackResult(
                    status=status,
                    command_id=entry.command_id,
                    source=entry.source,
                    session_id=entry.session_id,
                    path=entry.path,
                    expected_value=entry.value,
                    observed_value=None if observation is None else observation.value,
                    provider_generation=entry.provider_generation,
                )
            )

    def _finish_retired_readbacks(self, generation: int | None) -> None:
        self._finish_readbacks(
            [
                entry
                for entry in self._pending_readback_entries
                if entry.provider_generation == generation
            ],
            "provider_lost",
        )

    def _annotate_readback_observations(
        self,
        observations: Sequence[Observation],
    ) -> tuple[Observation, ...]:
        if not self._pending_readback_entries:
            return tuple(observations)

        unmatched = list(self._pending_readback_entries)
        annotated: list[Observation] = []
        for observation in observations:
            match_index = _matching_readback_entry_index(
                observation, unmatched, now=self._clock()
            )
            if match_index is None:
                annotated.append(observation)
                continue
            entry = unmatched.pop(match_index)
            self._finish_readbacks((entry,), "reconciled", observation)
            annotated.append(_with_command_metadata(observation, entry))
        now = self._clock()
        for entry in unmatched:
            if not _correlation_is_live(entry, now, entry.provider_generation):
                self._finish_readbacks(
                    (entry,),
                    "timed_out" if now >= entry.expires_at_monotonic else "cancelled",
                )
                continue
            mismatch = next(
                (
                    item
                    for item in observations
                    if _is_external_rigctld_readback(item.source)
                    and _correlation_is_live(entry, now, item.provider_generation)
                    and entry.readback_after_monotonic
                    < item.timestamp_monotonic
                    < entry.expires_at_monotonic
                    and _readback_paths_match(item.path, entry.path)
                ),
                None,
            )
            if mismatch is not None:
                self._finish_readbacks((entry,), "mismatched", mismatch)
        return tuple(annotated)

    async def _execute_command(
        self, cmd: Any, *, validate_currency: Callable[[], None] | None = None
    ) -> None:
        cmd = canonicalize_level_command(cmd, self._radio)
        if isinstance(cmd, CommandIntent):
            await execute_command_intent(
                self._radio,
                cmd,
                managed_tx_authority=self._managed_tx_authority,
                validate_currency=validate_currency,
            )
            return
        from ..._poller_types import (
            PttOff,
            PttOn,
            SelectVfo,
            SetAttenuator,
            SetFreq,
            SetMode,
            SetNB,
            SetNR,
            SetPower,
            SetPreamp,
        )

        match cmd:
            case SetFreq(freq=freq, receiver=rx):
                await self._radio.set_freq(freq, receiver=rx)
            case SetMode(mode=mode, filter_width=filter_width, receiver=rx):
                await self._radio.set_mode(
                    mode,
                    filter_width=filter_width,
                    receiver=rx,
                )
            case PttOn():
                if self._managed_tx_authority is not None:
                    raise CommandError(
                        "managed PTT ON requires a positive TX queue submission"
                    )
                await self._radio.set_ptt(True)
            case PttOff():
                await self._radio.set_ptt(False)
            case SelectVfo(vfo=vfo):
                await self._radio.set_vfo_slot(vfo)
            case SetPower(level=level, unit=unit):
                # MOR-6177: the wire takes the 0.0..1.0 fraction; a
                # watts-tagged write is a unit error, never reinterpreted.
                if unit != "raw_255":
                    raise CommandError(
                        f"external rigctld takes raw_255 power levels, got {unit!r}"
                    )
                await self._radio.set_rf_power(level)
            case SetPreamp(level=level, receiver=rx):
                await self._radio.set_preamp(level, receiver=rx)
            case SetAttenuator(db=db, receiver=rx):
                await self._radio.set_attenuator_level(db, receiver=rx)
            case SetNB(on=on, receiver=rx):
                await self._radio.set_nb(on, receiver=rx)
            case SetNR(on=on, receiver=rx):
                await self._radio.set_nr(on, receiver=rx)
            case _:
                raise CommandError(
                    f"{type(cmd).__name__} is not supported by external rigctld"
                )

    @staticmethod
    def _mark_queued_command_failed(
        entry: "CommandQueueEntry",
        exc: BaseException,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if entry.command_service is None or entry.command_id is None:
            return
        params: dict[str, Any] = {
            "message": str(exc) or None,
            "session_id": entry.session_id,
            "details": details,
        }
        if entry.source is not None:
            params["source"] = entry.source
        entry.command_service.fail_command(entry.command_id, **params)


async def _read_drained_slow_control_readbacks(
    adapter: "RigctldClientObservationAdapter",
    commands: set[type],
) -> tuple[Observation, ...]:
    from ..._poller_types import SetAttenuator, SetNB, SetNR, SetPower, SetPreamp

    reads = []
    if any(issubclass(command, SetPower) for command in commands):
        # MOR-6177: the power set readback answers on the slow-lane path.
        reads.append(
            (
                FieldPath.global_("operator_controls", "power_level"),
                "l RFPOWER",
                adapter.read_power_level,
            )
        )
    if any(issubclass(command, SetPreamp) for command in commands):
        reads.append(
            (
                FieldPath.receiver("main", "operator_controls", "preamp"),
                "l PREAMP",
                adapter.read_preamp,
            )
        )
    if any(issubclass(command, SetAttenuator) for command in commands):
        reads.append(
            (
                FieldPath.receiver("main", "operator_controls", "att"),
                "l ATT",
                adapter.read_attenuator,
            )
        )
    if any(issubclass(command, SetNB) for command in commands):
        reads.append(
            (
                FieldPath.receiver("main", "operator_toggles", "nb"),
                "u NB",
                adapter.read_nb,
            )
        )
    if any(issubclass(command, SetNR) for command in commands):
        reads.append(
            (
                FieldPath.receiver("main", "operator_toggles", "nr"),
                "u NR",
                adapter.read_nr,
            )
        )
    return await adapter._optional_controls(tuple(reads))  # noqa: SLF001


def _readback_correlation_for_entry(
    entry: "CommandQueueEntry",
    *,
    dispatched_at: float,
    provider_generation: int | None,
) -> _ReadbackCorrelation | None:
    if (
        entry.command_service is None
        or entry.command_id is None
        or entry.source is None
    ):
        return None
    expectations = entry.command_service.retain_readback_expectations_for_dispatch(
        source=entry.source,
        session_id=entry.session_id,
        command_id=entry.command_id,
    )
    if not expectations:
        return None
    expectation = expectations[0]
    return _ReadbackCorrelation(
        command_id=entry.command_id,
        source=entry.source,
        session_id=entry.session_id,
        path=expectation.path,
        value=expectation.value,
        command_service=entry.command_service,
        provider_generation=provider_generation,
        readback_after_monotonic=dispatched_at,
        expires_at_monotonic=expectation.expires_at_monotonic,
    )


def _discard_readback_correlations(entries: Sequence[_ReadbackCorrelation]) -> None:
    for entry in entries:
        entry.command_service.discard_readback_expectations(
            source=entry.source,
            session_id=entry.session_id,
            command_id=entry.command_id,
            path=entry.path,
        )


def _matching_readback_entry_index(
    observation: Observation,
    entries: Sequence[_ReadbackCorrelation],
    *,
    now: float,
) -> int | None:
    for index, entry in enumerate(entries):
        if _entry_matches_observation(entry, observation, now=now):
            return index
    return None


def _entry_matches_observation(
    entry: _ReadbackCorrelation,
    observation: Observation,
    *,
    now: float,
) -> bool:
    if not _is_external_rigctld_readback(
        observation.source
    ) or not _correlation_is_live(entry, now, observation.provider_generation):
        return False
    return (
        entry.readback_after_monotonic
        < observation.timestamp_monotonic
        < entry.expires_at_monotonic
        and type(entry.value) is type(observation.value)
        and entry.value == observation.value
        and _readback_paths_match(observation.path, entry.path)
    )


def _correlation_is_live(
    entry: _ReadbackCorrelation, now: float, provider_generation: int | None
) -> bool:
    if (
        now >= entry.expires_at_monotonic
        or entry.provider_generation is not None
        and provider_generation != entry.provider_generation
    ):
        return False
    return any(
        item.path == entry.path
        and item.expires_at_monotonic == entry.expires_at_monotonic
        and type(item.value) is type(entry.value)
        and item.value == entry.value
        for item in entry.command_service.readback_expectations(
            source=entry.source,
            session_id=entry.session_id,
            command_id=entry.command_id,
        )
    )


def _with_command_metadata(
    observation: Observation,
    entry: _ReadbackCorrelation,
) -> Observation:
    source = observation.source
    return Observation(
        path=observation.path,
        value=observation.value,
        source=SourceMetadata(
            source=source.source,
            provider=source.provider,
            transport=source.transport,
            native_id=source.native_id,
            capability_id=source.capability_id,
            command_source=entry.source,
            session_id=entry.session_id,
        ),
        timestamp_monotonic=observation.timestamp_monotonic,
        quality=observation.quality,
        correlation_id=entry.command_id,
        max_age=observation.max_age,
        provider_generation=observation.provider_generation,
        clock_domain=observation.clock_domain,
    )


def _readback_paths_match(readback_path: FieldPath, overlay_path: FieldPath) -> bool:
    if readback_path == overlay_path:
        return True
    return _external_rigctld_main_alias(readback_path) == (
        _external_rigctld_main_alias(overlay_path)
    )


def _physical_command_targets_path(command: Any, path: FieldPath) -> bool:
    if isinstance(command, CommandIntent):
        return command.target is not None and _readback_paths_match(
            command.target, path
        )
    command_name = type(command).__name__.lower()
    target_name = path.name.replace("_", "")
    return target_name in command_name or (target_name, command_name) in (
        ("freqhz", "setfreq"),
        ("activeslot", "selectvfo"),
    )


def _external_rigctld_main_alias(path: FieldPath) -> FieldPath:
    if path.scope.value != "receiver" or path.receiver_id != "0":
        return path
    if path.family.value == "freq_mode" and path.slot is None:
        return FieldPath.active("main", path.family.value, path.name)
    return FieldPath.receiver("main", path.family.value, path.name)


def _is_external_rigctld_readback(source: SourceMetadata) -> bool:
    return (
        source.source == "hamlib_response"
        and source.provider == "external_rigctld"
        and source.transport == "rigctld"
    )


def _declared_read_side_tags(profile: RadioAcquisitionProfile) -> frozenset[str]:
    """Read-side capability tags that exist because a declared reading can arrive.

    MOR-5718. The profile loader never hand-lists ``filter_width_readback``:
    it derives the tag for every profile-backed radio from the facts
    "``get_filter_width`` is declared and a width table exists", so the tag
    and the readback cannot drift apart (MOR-5172). This backend has no
    profile; its acquisition contract IS the declaration, and it declares
    the ``freq_mode.filter_width`` reading (the ``m`` answer carries the
    passband width beside the mode). The tag therefore exists here exactly
    when that contract says the reading can arrive.

    Frequency and mode need no tag: the vocabulary has none and no consumer
    reads one. Both are basic readings every backend reports through the
    state itself. The TX-state readback is deliberately NOT derived: whether
    ``t`` is answerable is a runtime fact of this backend (MOR-4456), not a
    static one, so advertising it here would be a claim the contract alone
    does not make.
    """
    tags: set[str] = set()
    if profile.capability_for(
        FieldPath.active("main", "freq_mode", "filter_width")
    ).can_poll:
        tags.add(CAP_FILTER_WIDTH_READBACK)
    return frozenset(tags)


class RigctldClientRadio:
    """Minimal Radio implementation backed by external Hamlib ``rigctld``."""

    managed_tx_transport_lifecycle_owned = True

    #: MOR-6177: ``L RFPOWER`` takes the 0.0..1.0 fraction of the 0-255 scale.
    native_power_unit = "raw_255"

    # Provider-owned state contract (MOR-2901): this backend reports its
    # capabilities and every observed value itself, so the web layer may
    # serve it with no RigPlane profile. Backends without this marker keep
    # the MOR-2012 resolve-or-refuse path for unidentified radios.
    has_provider_owned_state: bool = True

    def __init__(
        self,
        *,
        host: str,
        port: int = 4532,
        timeout: float = 5.0,
        model: str | None = None,
        transport: RigctldTransport | None = None,
    ) -> None:
        self._transport = transport or RigctldTransport(
            host=host,
            port=port,
            timeout=timeout,
        )
        self._model = model or "External rigctld"
        self._state = RadioState()
        self._vfo_supported = False
        # MOR-2757: consecutive unanswered reads per safety-critical path,
        # kept by the observation adapter (rebuilt every poll cycle) across
        # cycles — the same "state lives on the radio" idiom as the Yaesu
        # backend's tally. On the 3rd unanswered read the adapter records
        # the declared-command defect that ends startup.
        self._critical_read_timeouts: dict[FieldPath, int] = {}
        # MOR-4456: the medium-lane transmit-state read demotes itself
        # after its first timeout — a radio that never answers ``t`` must
        # not take the receive state down with it every cycle. The flag
        # lives here (not on the per-cycle adapter or poller) so it
        # survives the reconnect the first timeout causes; only a fresh
        # radio object (server restart, explicit reconnect/reconfigure)
        # asks ``t`` again. A refused ``t`` never demotes: ``RPRT``
        # answers keep being asked every cycle — the refusal is tracked
        # separately below (``_ptt_read_refused``), and the single
        # ``_ptt_read_answerable`` property is the one concept both
        # facts feed.
        self._ptt_read_demoted = False
        # MOR-4456 #4607: the most recent ``t`` was REFUSED (an ``RPRT``
        # error answer, not silence). Unlike the timeout demotion this is
        # not sticky: any answered ``t`` clears it, so the managed unkey
        # verification returns to the read as soon as the rig answers.
        self._ptt_read_refused = False
        # MOR-6175: the modes the daemon named with ``M ?``, and whether it
        # was asked since the last explicit ``connect()``. The client's own
        # reconnect neither asks again nor forgets the list: the same
        # address is the same daemon.
        self._modes: tuple[str, ...] = ()
        self._modes_asked = False
        # MOR-6232: the daemon's preamp values in daemon order, read with
        # ``+\dump_state`` next to the mode list. RigPlane level ``i``
        # selects ``values[i - 1]``; level 0 is off. Empty until the
        # daemon answered, and forgotten on every new connection
        # (explicit or automatic): the same address may serve another
        # radio now. Kept while disconnected.
        self._preamp_db_values: tuple[int, ...] = ()
        # MOR-3879: the daemon's attenuator values, same block, same life.
        self._attenuator_db_values: tuple[int, ...] = ()
        # MOR-181: which of the six gated controls the daemon's mask
        # lines list for both directions, read from the same block.
        # ``None`` until a block parsed: missing information must not
        # remove controls, so nothing is withdrawn on it.
        self._control_support: RigctldControlSupport | None = None
        # MOR-6177: the same block's meter/power level statement. A meter
        # exists ONLY when listed: ``None`` declares none.
        self._level_support: RigctldLevelSupport | None = None
        self._preamp_lists_asked = False
        # The same intentional-disconnect idiom as IcomRadio: set by
        # disconnect(), cleared by connect(), checked by the poller's
        # reconnect so an operator's disconnect is never undone.
        self._intentional_disconnect = False
        self._physical_write_result_callback: (
            Callable[[PhysicalWriteReadbackResult], None] | None
        ) = None

    def set_physical_write_result_callback(
        self, callback: Callable[[PhysicalWriteReadbackResult], None] | None
    ) -> None:
        self._physical_write_result_callback = callback

    def _publish_physical_write_result(
        self, result: PhysicalWriteReadbackResult
    ) -> None:
        try:
            if self._physical_write_result_callback is not None:
                self._physical_write_result_callback(result)
        except Exception:
            logger.warning("rigctld-client write-result callback failed", exc_info=True)

    def bind_provider_generation(
        self, *, advance: Callable[[], int] | None = None
    ) -> None:
        """Let the Web fallback Store fence transport lifecycle edges."""

        self._transport.bind_provider_generation(advance=advance)

    async def connect(self) -> None:
        with startup_step("transport-open"):
            await self._transport.connect()
        self._intentional_disconnect = False
        # MOR-4456 P2: an explicit (re)connect — the operator's HTTP
        # disconnect/connect, power-on, or a fresh ``__aenter__`` — retires
        # the transmit-state demotion, so the next poll cycle asks ``t``
        # again. The client's own recovery (``_reconnect_transport``) and
        # the probe-timeout reopen (``read_transmit_state``) reuse
        # ``transport.connect()`` and never touch this latch.
        # MOR-4456 #4607: the refusal latch resets with it — one
        # answerability, one reset.
        self._ptt_read_demoted = False
        self._ptt_read_refused = False
        # MOR-6175: the operator asked back in, so the daemon is asked for
        # its mode list again.
        self._modes_asked = False
        await self._probe_vfo_support()
        await self._publish_managed_tx_command_path()
        # A page fetches the capabilities once per connection epoch, so the
        # lists must be there before connect() returns, not one poll later.
        await self._forget_and_read_daemon_statement()

    def _forget_daemon_statements(self) -> None:
        """Forget the daemon's capability statement, before reading it again.

        MOR-6232 review. Every new connection -- the explicit
        ``connect()`` and the poller's own ``_reconnect_transport`` --
        starts from no preamp values, so a daemon that now serves
        another radio never offers the previous radio's levels. MOR-181:
        the control masks are forgotten with them -- a daemon that
        refuses ``+\\dump_state`` after a reconnect leaves support
        unknown (``None``), so all six tags stay declared, instead of
        keeping the previous radio's answer. The attenuator list and
        meter/power masks are also connection-scoped. The mode list is
        deliberately not forgotten (MOR-6175): the client's own
        reconnect is the same address and the same daemon, so it keeps
        the list and never asks ``M ?`` again -- only an explicit
        ``connect()`` resets ``_modes_asked`` itself. A release that is
        owed still goes first: the once-reads below keep their own
        ``release_required`` guard.
        """
        self._preamp_db_values = ()
        self._attenuator_db_values = ()
        self._preamp_lists_asked = False
        self._control_support = None
        self._level_support = None

    async def _forget_and_read_daemon_statement(self) -> None:
        """Forget the daemon's preamp statement and read the lists on this connection.

        MOR-6232 review. The one path the explicit ``connect()`` and the
        poller's own ``_reconnect_transport`` share: the preamp values
        are forgotten and read again on every new connection, so a
        daemon that now serves another radio never offers the previous
        radio's levels. The mode list keeps the MOR-6175 rule instead:
        only an explicit ``connect()`` re-arms ``_modes_asked``, so the
        poller's own reconnect keeps the list and the once-read below
        short-circuits without asking ``M ?`` again. A capability read
        that retired the link (a silent ``+\\dump_state``) is followed
        by exactly one reopen that asks nothing again on the new
        connection (the asked flags are already set) -- web startup
        waits for readiness before it creates the poller that could
        reconnect, so a daemon that served ``f``, ``m`` and ``t`` must
        still connect. No retry loop: if the reopen fails the link
        stays down and the next poll cycle tries again through this same
        path. After a reopen the managed-TX command path is published
        for the live connection; the callers publish it before the
        reads.
        """
        self._forget_daemon_statements()
        await self._read_modes_once()
        await self._read_preamp_lists_once()
        if not self._intentional_disconnect and not self._transport.connected:
            try:
                await self._transport.connect()
            except (CommandError, RadioConnectionError, RadioTimeoutError) as exc:
                logger.info(
                    "rigctld-client reopen after capability read failed: %s", exc
                )
                return
            await self._publish_managed_tx_command_path()

    async def _publish_managed_tx_command_path(self) -> None:
        """Publish the live command path to the managed-TX composition.

        The one post-connect step shared by the explicit ``connect()``
        and the poller's own ``_reconnect_transport``: the authority
        admits a key only for a published provider standing on this
        writer, so a reconnected socket without this call leaves
        ``transmit_on`` refused with ``authority_unavailable`` while
        receive already works. The writer is re-read after the call —
        a racing reconnect may have replaced it meanwhile.
        """
        composition = getattr(self, "_managed_tx_composition", None)
        writer = getattr(self._transport, "_writer", None)
        if composition is None or writer is None or not self.connected:
            return
        await composition.transport_ready(writer)
        current_writer = getattr(self._transport, "_writer", None)
        if (
            current_writer is not None
            and current_writer is not writer
            and self.connected
        ):
            await composition.transport_ready(current_writer)

    release_link_timing = ReleaseLinkTiming(retry_s=0.25, attempt_s=1.0)

    @property
    def release_link_up(self) -> bool:
        return self._transport.connected

    async def reopen_release_link(self) -> None:
        """One try at the lost link, for a release owed at shutdown (MOR-6465)."""
        if not self._intentional_disconnect:
            await self._transport.connect()
            await self._publish_managed_tx_command_path()

    async def disconnect(self) -> None:
        async with release_managed_tx_before_retirement(
            self, eligible=self._transport.connected
        ):
            self._intentional_disconnect = True
            await self._transport.close()

    async def __aenter__(self) -> "RigctldClientRadio":
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.disconnect()

    @property
    def connected(self) -> bool:
        return self._transport.connected

    @property
    def control_connected(self) -> bool:
        """The link to rigctld is up; a silent radio shows in ``radio_ready``."""
        return self._transport.connected

    @property
    def serial_no_reply(self) -> bool:
        """Whether a safety-critical read went unanswered past the attempt limit.

        MOR-6327: the shared serial-family marker the web health branch
        reads — any critical path (frequency, mode) whose consecutive
        unanswered tally reached ``_CRITICAL_READ_TIMEOUT_ATTEMPTS``
        (transport timeouts or the daemon's own ``RPRT -5``/``-6``). The first
        real answer on that path clears it.
        """

        from .observations import _CRITICAL_READ_TIMEOUT_ATTEMPTS

        return any(
            count >= _CRITICAL_READ_TIMEOUT_ATTEMPTS
            for count in self._critical_read_timeouts.values()
        )

    @property
    def radio_ready(self) -> bool:
        return self.connected and not self.serial_no_reply

    @property
    def radio_state(self) -> RadioState:
        return self._state

    @property
    def model(self) -> str:
        return self._model

    @property
    def backend_id(self) -> str:
        return "rigctld"

    #: MOR-3845: liveness source label for the ``connection.liveness`` web
    #: field — evidence comes through the daemon, so daemon reachability is
    #: never shown as radio liveness.
    liveness_source = "daemon"

    def provider_acquisition_profile(self) -> RadioAcquisitionProfile:
        """Describe the reads this provider can actually perform."""
        from .observations import build_external_rigctld_acquisition_profile

        return build_external_rigctld_acquisition_profile(
            vfo_supported=self._vfo_supported,
            control_support=self._control_support,
            level_support=self._level_support,
        )

    @property
    def provider_modes(self) -> tuple[str, ...]:
        """The modes the daemon named.

        MOR-6175. Read with ``M ?`` and kept exactly as the daemon named
        them: the tokens ``m`` answers and ``M <token> -1`` accepts back.
        Empty until the daemon answered; kept while disconnected.
        """
        return self._modes

    @property
    def provider_preamp_values(self) -> tuple[int, ...]:
        """The daemon's preamp values in daemon order.

        MOR-6232. Read with ``+\\dump_state`` and kept exactly as the
        daemon listed them: the values ``l PREAMP`` answers and
        ``L PREAMP <value>`` accepts back. Empty until the daemon
        answered; kept while disconnected.
        """
        return self._preamp_db_values

    @property
    def provider_meter_calibrations(self) -> dict[str, list[MeterCalibrationPoint]]:
        """Scale geometry of the Hamlib value domain (MOR-6177).

        ``STRENGTH`` is dB re S9 and ``SWR`` a true ratio for every Hamlib
        radio, so the provider publishes the standard tables through the
        existing ``meterCalibrations`` document. Unlisted level, no table.
        """
        support = self._level_support
        if support is None:
            return {}
        tables: dict[str, list[MeterCalibrationPoint]] = {}
        if support.strength:
            tables["s_meter"] = [
                MeterCalibrationPoint(
                    raw=point["raw"], actual=point["actual"], label=point["label"]
                )
                for point in _HAMLIB_S_METER_CALIBRATION
            ]
        if support.swr:
            tables["swr"] = [
                MeterCalibrationPoint(
                    raw=point["raw"], actual=point["actual"], label=point["label"]
                )
                for point in _HAMLIB_SWR_CALIBRATION
            ]
        return tables

    @property
    def provider_vfo_scheme(self) -> str:
        """This backend reports ONE receiver-level, unslotted readout.

        The ``f`` and ``m`` answers describe the radio's currently selected
        VFO (``receiver.main.active.freq_mode.*``), never A and B as two
        separate readings -- so the state this backend serves is ``single``.
        The ``vfo`` capability tag says something else: that the A/B
        SELECTION can be read and switched (``v`` / ``V``), which does not
        change the shape of what is reported.
        """
        return "single"

    @property
    def last_valid_frame_monotonic(self) -> float | None:
        """Physical freshness only with an optional trusted provenance provider."""
        return self._transport.last_valid_frame_monotonic

    @property
    def liveness_stale_after_ms(self) -> int:
        """The medium observation cadence plus one request timeout, in ms."""
        from .observations import (
            build_external_rigctld_acquisition_profile,
            resolve_external_rigctld_poll_intervals,
        )

        medium_interval, _slow = resolve_external_rigctld_poll_intervals(
            build_external_rigctld_acquisition_profile(
                vfo_supported=self._vfo_supported
            )
        )
        return int((medium_interval + self._transport.timeout) * 1000)

    @property
    def capabilities(self) -> set[str]:
        # ``"tx"`` here advertises PTT key/un-key only (``get_ptt`` /
        # ``set_ptt``). It deliberately does NOT imply power control:
        # external rigctld exposes no power-state read/set surface, so
        # ``"power_control"`` is omitted and this backend does not
        # implement ``PowerControlCapable``. The acquisition profile
        # mirrors the gap by declaring ``power_on`` UNSUPPORTED rather
        # than synthesizing a default value (MOR-433).
        #
        # MOR-5718: the hand-listed tags are this backend's command surface.
        # The read-side tags are not listed: they are derived from the
        # acquisition contract (``_declared_read_side_tags``), the rule the
        # profile loader applies to a profile-backed radio, so a reading and
        # the tag that announces it cannot drift apart.
        # MOR-181: the six control tags are declared only when the
        # daemon's mask lines list the control for both directions
        # (``_control_support``); with no block parsed the set stays as
        # today, since missing information must not remove controls.
        # MOR-6177: the ``meters`` tag is the inverse rule -- it exists
        # ONLY once the daemon lists a meter level, so an unread or
        # level-less block declares none.
        caps = {"tx", "rf_gain", "af_level", "preamp", "attenuator", "nb", "nr"}
        support = self._control_support
        if support is not None:
            if not support.preamp:
                caps.discard("preamp")
            if not support.attenuator:
                caps.discard("attenuator")
            if not support.rf_gain:
                caps.discard("rf_gain")
            if not support.af_level:
                caps.discard("af_level")
            if not support.nb:
                caps.discard("nb")
            if not support.nr:
                caps.discard("nr")
        level_support = self._level_support
        if level_support is not None:
            if level_support.strength or level_support.power_meter or level_support.swr:
                caps.add("meters")
        # MOR-6177: no ``power_control`` -- that tag is the power ON/OFF
        # button, which an external daemon cannot do. The RF power *level*
        # still works through ``PowerControlCapable``.
        if self._vfo_supported:
            caps.add("vfo")
        caps |= _declared_read_side_tags(self.provider_acquisition_profile())
        return caps

    def supports_command(self, command: str, *, receiver: int | None = None) -> bool:
        if receiver is not None and (
            command
            not in {
                "set_af_level",
                "set_rf_gain",
                "set_squelch",
                "set_attenuator_level",
            }
            or isinstance(receiver, bool)
            or not isinstance(receiver, int)
            or receiver != 0
        ):
            return False
        supported = set(_SUPPORTED_COMMANDS)
        if self._vfo_supported:
            supported.update({"get_vfo_slot", "set_vfo_slot"})
        level_requirement = _LEVEL_COMMAND_REQUIREMENTS.get(command)
        if level_requirement is not None:
            level_support = self._level_support
            if level_support is None or not getattr(level_support, level_requirement):
                return False
        return supports_explicit_callable(
            command,
            supported,
            lambda name: callable(getattr(self, name, None)),
        )

    def create_observation_poller(
        self,
        *,
        callback: Callable[[Sequence["Observation"]], None],
        command_queue: "CommandQueue | None" = None,
    ) -> RigctldClientObservationPoller:
        """Construct a backend-neutral observation poller for Web startup."""
        from .observations import (
            build_external_rigctld_acquisition_profile,
            resolve_external_rigctld_poll_intervals,
        )

        medium_interval, slow_interval = resolve_external_rigctld_poll_intervals(
            build_external_rigctld_acquisition_profile(
                vfo_supported=self._vfo_supported
            )
        )
        return RigctldClientObservationPoller(
            self,
            callback=callback,
            command_queue=command_queue,
            medium_interval=medium_interval,
            slow_interval=slow_interval,
        )

    async def get_freq(self, receiver: int = 0) -> int:
        self._require_main_receiver(receiver, "get_freq")
        freq = await self._query_frequency()
        self._state.main.freq = freq
        return freq

    async def _query_frequency(self) -> int:
        return await self._transport.query_decoded(
            "f", response_lines=1, decode=_decode_frequency
        )

    async def set_freq(self, freq: int, receiver: int = 0) -> None:
        self._require_main_receiver(receiver, "set_freq")
        if freq <= 0:
            raise ValueError("freq must be > 0 Hz")
        await self._transport.command(f"F {int(freq)}")

    async def get_mode(self, receiver: int = 0) -> tuple[str, int | None]:
        self._require_main_receiver(receiver, "get_mode")
        mode, passband_hz = await self._transport.query_decoded(
            "m", response_lines=2, decode=_decode_mode
        )
        self._state.main.mode = mode
        self._state.main.filter_width = passband_hz
        return mode, passband_hz

    async def set_mode(
        self,
        mode: str,
        filter_width: int | None = None,
        receiver: int = 0,
    ) -> None:
        self._require_main_receiver(receiver, "set_mode")
        normalized = mode.strip().upper()
        if not normalized:
            raise ValueError("mode must be non-empty")
        if filter_width is not None and 1 <= filter_width <= _FILTER_NUMBER_MAX:
            # MOR-6175/MOR-6176: a filter NUMBER -- the meaning the Radio
            # protocol gives ``filter_width`` ("1-3 on Icom") and every
            # command path carries: the web ``set_mode`` with its recalled
            # filter and the presets, the command queue, the bundled
            # rigctld server's own passband-to-filter conversion. This
            # daemon takes a width in Hz here, and no passband is 1..3 Hz
            # wide, so the number never goes on the wire as one. The mode
            # changes and the passband is kept, exactly as with no width.
            logger.debug(
                "rigctld-client: filter number %d is not a passband in Hz; "
                "keeping the width for %s",
                filter_width,
                normalized,
            )
            filter_width = None
        if filter_width is None:
            # Hamlib's `M` takes the passband as a required second
            # argument: a bare `M <MODE>` makes rigctld wait for the
            # passband, so the next command is swallowed as the
            # passband and every later answer shifts. -1 is
            # RIG_PASSBAND_NOCHANGE ("keep the passband").
            command = f"M {normalized} -1"
        else:
            if filter_width < 0:
                raise ValueError("filter_width must be >= 0")
            command = f"M {normalized} {int(filter_width)}"
        await self._transport.command(command)

    async def get_data_mode(self) -> bool:
        # Flat unavailable value — external rigctld has no data-mode read.
        # Deliberately does NOT synthesize or mutate ``self._state``: the
        # consumer pipeline is fed by ``RigctldClientObservationAdapter``,
        # and the private ``_state`` mirror is legacy compat only (MOR-434).
        return False

    async def set_data_mode(self, on: int | bool, receiver: int = 0) -> None:
        self._require_main_receiver(receiver, "set_data_mode")
        if on:
            raise CommandError(
                "External rigctld backend does not support RigPlane data mode."
            )

    @property
    def _ptt_read_answerable(self) -> bool:
        """One transmit-state answerability (MOR-4456 #4607).

        False while the read is demoted after a TIMEOUT (sticky until an
        explicit connect) OR while the most recent ``t`` was REFUSED (an
        ``RPRT`` error — an answer, not silence). A refused ``t`` keeps
        being asked every poll cycle, so the first answered ``t`` flips
        this back with no reconnect. Malformed ``t`` values, transport
        errors and stale reads leave the refusal fact untouched: only an
        ``RPRT`` refusal sets it, only an answered ``t`` clears it.
        """
        return not self._ptt_read_demoted and not self._ptt_read_refused

    def _demote_ptt_read_after_timeout(self, cause: str = "timed out") -> None:
        """Latch the transmit-state read off (MOR-4456).

        Called once, on the first ``t`` that went unanswered: further
        medium cycles publish PTT as unknown without sending ``t``.
        Idempotent, so the single named warning below fires exactly once
        per radio object. Two readers stop asking while demoted — the
        managed-TX unkey verification read (:meth:`actuate`, B3/#4607)
        settles from the ``T 0`` answer instead, and the provider
        publication's probe (:meth:`read_transmit_state`, MOR-6174)
        returns its failure form. :meth:`get_ptt` still asks.

        *cause* names how the answer failed to come: ``"timed out"`` for a
        read that ran out the transport timeout, ``"attempt cancelled"``
        for one the managed-TX effect lane cancelled at its own deadline
        before that (MOR-6174: the lane's deadline is shorter than the
        transport timeout, so on a rigctld silent on ``t`` the cancellation
        is the only outcome the verification read ever gets).
        """
        if self._ptt_read_demoted:
            return
        self._ptt_read_demoted = True
        logger.warning(
            "rigctld-client transmit-state read demoted: field %s command %s "
            "cause %s; further 't' reads are skipped for the life of this client",
            FieldPath.global_("tx_state", "ptt"),
            "t",
            cause,
        )

    async def get_ptt(self) -> bool:
        ptt = await self._read_ptt()
        self._state.ptt = ptt
        return ptt

    async def _read_ptt(
        self,
        *,
        is_current: Callable[[], bool] | None = None,
        urgent: bool = False,
        unanswered_cancel_demotes: bool = False,
    ) -> bool:
        # MOR-4456 #4607: every ``t`` outcome lands here — the poll-cycle
        # read (via ``get_ptt``), the solicited probes and the managed
        # unkey verification below — so the single answerability tracks
        # the latest outcome wherever it was observed.
        try:
            value = await self._transport.query_decoded(
                "t",
                response_lines=1,
                decode=_decode_ptt,
                is_current=is_current,
                urgent=urgent,
            )
        except asyncio.CancelledError:
            # MOR-6174: a cancelled read has no timeout of its own to
            # demote on. The transport says whether ``t`` was actually
            # sent and left unanswered; the fact is consumed here whatever
            # this caller decides, so it never outlives the read that made
            # it. Only the unkey verification read (the lane cancels it at
            # its attempt deadline, before the transport timeout) treats
            # that silence as a timeout. A cancellation that found no
            # ``t`` in flight — a shutdown, a read cancelled before it was
            # sent, the poll cycle stopped mid-read — demotes nothing.
            unanswered = self._transport.take_unanswered_read("t")
            cancellation = attempt_cancellation.get()
            if (
                unanswered
                and unanswered_cancel_demotes
                and cancellation is not None
                and cancellation.deadline_expired
            ):
                self._demote_ptt_read_after_timeout(cause="attempt cancelled")
            raise
        except RigctldCommandError:
            # An ``RPRT`` refusal: an answer, not silence — polling keeps
            # asking every cycle, but the unkey verification skips the
            # read while refused. Narrow: a malformed ``t`` (plain
            # ``CommandError`` from the decode) or a stale read leaves
            # the refusal fact untouched.
            self._ptt_read_refused = True
            raise
        except (asyncio.TimeoutError, RadioTimeoutError):
            self._demote_ptt_read_after_timeout()
            raise
        self._ptt_read_refused = False
        return value

    async def set_ptt(self, on: bool) -> None:
        await self._set_ptt(on)

    async def _set_ptt(
        self,
        on: bool,
        *,
        is_current: Callable[[], bool] | None = None,
    ) -> None:
        tier = ExchangeTier.URGENT if on else ExchangeTier.FORCE_RELEASE
        on_written = written_notice(is_current)
        notice = {} if on_written is None else {"on_written": on_written}
        await self._transport.command(
            f"T {1 if on else 0}", is_current=is_current, tier=tier, **notice
        )

    def abort_applicable(self, operation: AbortOperation) -> bool:
        """No rigctld abort primitive exists (MOR-4352).

        ``actuate`` answers every :class:`AbortOperation` with REJECTED
        without emitting a command -- the daemon protocol has no CW-keying
        or tuner abort form -- so no abort operation is applicable and
        the managed-release lane never schedules one.
        """
        del operation
        return False

    async def actuate(
        self,
        token: EffectToken,
        operation: ActuationOperation | AbortOperation,
        *,
        is_current: Callable[[], bool],
    ) -> ActuationResult:
        if operation in (ActuationOperation.PTT_ON, ActuationOperation.TRANSMIT_ON):
            await self._set_ptt(True, is_current=is_current)
            return ActuationResult.ACCEPTED
        if operation is not ActuationOperation.FORCE_RECEIVE:
            return ActuationResult.REJECTED
        # MOR-2862: ``RPRT 0`` answers from the daemon, not from the
        # radio, so ACCEPTED after the write alone would mean only
        # "written". The same actuation reads ``t`` back once, on the
        # unkey's own urgency and currency; only a read that says
        # receive confirms the unkey. TX, silence, a malformed answer,
        # or a raised read is UNCERTAIN, which keeps the release owed
        # (``managed_tx_state.py: _settle``). A refused write keeps
        # propagating for the lane to normalize, as today.
        # MOR-4456 B3 + #4607: while the transmit-state read is not
        # answerable — demoted after its first unanswered ``t``, or with
        # the most recent ``t`` REFUSED (``_ptt_read_answerable`` is the
        # one concept) — this solicited verification read is NOT sent.
        # On a rigctld whose ``t`` is silent it would time out, retire
        # the transport, advance the provider generation and strand the
        # owed release; on one refusing ``t`` it would settle
        # ``UNCERTAIN`` and strand the release the same way. The release
        # settles from the radio's own answer to the unkey command
        # instead: the ``RPRT 0`` above already confirmed the unkey
        # reached the daemon. A refused ``t`` keeps being asked by the
        # poll cycle, so verification returns to the read as soon as the
        # rig answers. A failed or unanswered ``T 0`` keeps today's path
        # (the write raises before this line, the lane normalizes to
        # UNCERTAIN, the release stays owed) — never a silent success.
        # MOR-6174: this read is cancelled, not timed out, on a rigctld
        # silent on ``t`` — the lane's attempt deadline is the shorter
        # bound — and the cancelled exchange retires the socket. That
        # cancellation is this read's "unanswered", so it latches the
        # demotion (``_read_ptt``): the retry that follows the reconnect
        # sends ``T 0`` and settles on ``RPRT 0`` instead of asking the
        # same silent ``t`` and retiring socket after socket.
        try:
            await self._set_ptt(False, is_current=is_current)
        except RigctldCommandError as exc:
            if exc.refused:
                raise CommandRejectedError(str(exc)) from exc
            note_written(is_current, False)  # e.g. an I/O error behind the daemon
            raise
        if not self._ptt_read_answerable:
            return ActuationResult.ACCEPTED
        try:
            transmitting = await self._read_ptt(
                is_current=is_current,
                urgent=True,
                unanswered_cancel_demotes=True,
            )
        except Exception:
            return ActuationResult.UNCERTAIN
        return (
            ActuationResult.ACCEPTED if not transmitting else ActuationResult.UNCERTAIN
        )

    async def read_transmit_state(self) -> TxStateReading:
        """One solicited transmit-state observation.

        It adapts :meth:`get_ptt`; ``verified_readback`` remains ``False``
        because the rigctld ``t`` reply carries no proof that the value came
        from a fresh physical-radio read. Errors return a ``failure`` tag.

        MOR-6174: once the read is demoted, this probe honours it like the
        poll cycle and the unkey verification do — it returns the timeout
        failure form without sending ``t``. Every provider publication
        (``connect()`` and the poller's reconnect both end in
        ``_publish_managed_tx_command_path``) runs this probe, so asking
        again there retired writer after writer on a rigctld silent on
        ``t`` and left ``transmit_on`` refused. Only an explicit
        ``connect()`` retires the demotion (MOR-4456), before this runs.
        """
        if self._ptt_read_demoted:
            return TxStateReading(value=None, failure="timeout")
        try:
            value = await self.get_ptt()
        except (asyncio.TimeoutError, RadioTimeoutError):
            # Both are real outcomes here: ``asyncio.TimeoutError`` is the
            # builtin/stdlib one; ``RadioTimeoutError`` is this module's own
            # ``core.exceptions.TimeoutError`` (MRO: TimeoutError ->
            # RigplaneError -> Exception -- it does NOT subclass the
            # builtin), and it is exactly what the rigctld-client transport
            # raises on a read timeout (``transport.py:64-66,214-216,233-235``).
            # A narrower catch here silently reported every real timeout as
            # ``failure="read-error"`` instead -- the same pattern already
            # caught and fixed in ``runtime/radio.py``'s Icom primitive.
            # MOR-4456: the timeout retired the transport and nothing reopens it
            # before the web/station readiness check (managed startup probes
            # PTT in ``bind_state_store``): heal the link with the poller's own
            # ``_reconnect_transport`` idiom; PTT stays unobserved.
            # The probe timeout also latches the medium-lane demotion, so
            # the first poll cycle does not ask ``t`` again (a second
            # unanswered request whose timeout would retire the provider
            # the probe just published). From then on this probe honours
            # the demotion too (MOR-6174, see the docstring); only the
            # poll cycle and (B3/#4607) the managed-TX unkey verification
            # also stop asking while the most recent ``t`` was refused.
            if not self._intentional_disconnect and not self._transport.connected:
                try:
                    await self._transport.connect()
                except Exception:
                    logger.warning(
                        "rigctld-client transport reconnect failed", exc_info=True
                    )
            self._demote_ptt_read_after_timeout()
            return TxStateReading(value=None, failure="timeout")
        except Exception:
            return TxStateReading(value=None, failure="read-error")
        return TxStateReading(
            value=value,
            attributed=None,
            source="hamlib_response",
            verified_readback=False,
        )

    async def get_vfo_slot(self, receiver: int = 0) -> str:
        self._require_main_receiver(receiver, "get_vfo_slot")
        slot = await self._transport.query_decoded(
            "v", response_lines=1, decode=lambda lines: _normalize_vfo_slot(lines[0])
        )
        self._state.main.active_slot = slot
        return slot

    async def set_vfo_slot(self, slot: str, receiver: int = 0) -> None:
        self._require_main_receiver(receiver, "set_vfo_slot")
        normalized = _normalize_vfo_slot(slot)
        await self._transport.command(f"V VFO{normalized}")

    async def get_rf_gain(self, receiver: int = 0) -> int:
        self._require_main_receiver(receiver, "get_rf_gain")
        return await self._transport.query_decoded(
            "l RF",
            response_lines=1,
            decode=lambda lines: _parse_level_255(lines[0], "RF gain"),
        )

    async def set_rf_gain(self, level: int, receiver: int = 0) -> None:
        self._require_main_receiver(receiver, "set_rf_gain")
        await self._transport.command(f"L RF {_level_255_to_float(level)}")

    async def get_af_level(self, receiver: int = 0) -> int:
        self._require_main_receiver(receiver, "get_af_level")
        return await self._transport.query_decoded(
            "l AF",
            response_lines=1,
            decode=lambda lines: _parse_level_255(lines[0], "AF level"),
        )

    async def set_af_level(self, level: int, receiver: int = 0) -> None:
        self._require_main_receiver(receiver, "set_af_level")
        await self._transport.command(f"L AF {_level_255_to_float(level)}")

    async def get_preamp(self, receiver: int = 0) -> int:
        self._require_main_receiver(receiver, "get_preamp")
        return await self._transport.query_decoded(
            "l PREAMP",
            response_lines=1,
            decode=lambda lines: _preamp_db_to_level(
                _parse_int_level(lines[0], "preamp"), self._preamp_db_values
            ),
        )

    async def set_preamp(self, level: int, receiver: int = 0) -> None:
        self._require_main_receiver(receiver, "set_preamp")
        await self._transport.command(
            f"L PREAMP {_preamp_level_to_db(level, self._preamp_db_values)}"
        )

    async def get_attenuator(self, receiver: int = 0) -> bool:
        self._require_main_receiver(receiver, "get_attenuator")
        return await self.get_attenuator_level(receiver) > 0

    async def set_attenuator(self, on: bool, receiver: int = 0) -> None:
        """Switch the attenuator; "on" is the daemon's only step.

        The profile-backed rule (``IcomRadio.set_attenuator``) on the
        daemon's list: with several steps, or none named, "on" has no one
        meaning and is refused before anything is written.
        """
        self._require_main_receiver(receiver, "set_attenuator")
        db = attenuator_on_step(self._attenuator_db_values) if on else 0
        if db is None:
            raise CommandError(
                "set_attenuator(on=True) is ambiguous for this external rigctld: "
                f"it lists the attenuator values {list(self._attenuator_db_values)}; "
                "call set_attenuator_level with the desired dB value instead"
            )
        await self.set_attenuator_level(db, receiver)

    async def get_attenuator_level(self, receiver: int = 0) -> int:
        self._require_main_receiver(receiver, "get_attenuator_level")
        return await self._transport.query_decoded(
            "l ATT",
            response_lines=1,
            decode=lambda lines: _parse_int_level(lines[0], "attenuator"),
        )

    def attenuator_db_steps(self) -> tuple[int, ...]:
        """The daemon's attenuator dB values behind 0 (off).

        MOR-3879. Read with ``+\\dump_state`` like the preamp values; only
        off until the daemon answered.
        """
        return (0, *self._attenuator_db_values)

    def project_attenuator_observation_value(self, db: int) -> int:
        return db

    async def set_attenuator_level(self, db: int, receiver: int = 0) -> None:
        self._require_main_receiver(receiver, "set_attenuator_level")
        await self._transport.command(f"L ATT {int(db)}")

    async def get_nb(self) -> bool:
        return await self._transport.query_decoded(
            "u NB",
            response_lines=1,
            decode=lambda lines: _parse_func(lines[0], "noise blanker"),
        )

    async def set_nb(self, on: bool, receiver: int = 0) -> None:
        self._require_main_receiver(receiver, "set_nb")
        await self._transport.command(f"U NB {1 if on else 0}")

    async def get_nr(self) -> bool:
        return await self._transport.query_decoded(
            "u NR",
            response_lines=1,
            decode=lambda lines: _parse_func(lines[0], "noise reduction"),
        )

    async def set_nr(self, on: bool, receiver: int = 0) -> None:
        self._require_main_receiver(receiver, "set_nr")
        await self._transport.command(f"U NR {1 if on else 0}")

    def _require_level(self, field: str, command: str) -> None:
        """Refuse a level the daemon never listed, before anything is written."""
        support = self._level_support
        if support is None or not getattr(support, field):
            raise CommandError(
                f"External rigctld does not list the level for {command!r}."
            )

    async def get_s_meter(self, receiver: int = 0) -> int:
        """S-meter in dB relative to S9 (Hamlib's STRENGTH unit)."""
        self._require_main_receiver(receiver, "get_s_meter")
        self._require_level("strength", "l STRENGTH")
        return await self._transport.query_decoded(
            "l STRENGTH",
            response_lines=1,
            decode=lambda lines: _parse_int_level(lines[0], "S-meter"),
        )

    async def get_power_meter(self) -> int:
        """TX power meter, raw 0-255 (RFPOWER_METER is a 0..1 deflection)."""
        self._require_level("power_meter", "l RFPOWER_METER")
        return await self._transport.query_decoded(
            "l RFPOWER_METER",
            response_lines=1,
            decode=lambda lines: _parse_level_255(lines[0], "power meter"),
        )

    async def get_swr(self) -> float:
        """SWR as a calibrated ratio (>= 1.0), Hamlib's own unit (MOR-6177)."""
        self._require_level("swr", "l SWR")
        return await self._transport.query_decoded(
            "l SWR",
            response_lines=1,
            decode=lambda lines: _parse_swr(lines[0]),
        )

    async def get_rf_power(self) -> int:
        """TX power setting, 0-255 (``l RFPOWER`` 0.0..1.0, MOR-6177)."""
        self._require_level("rfpower_get", "l RFPOWER")
        return await self._transport.query_decoded(
            "l RFPOWER",
            response_lines=1,
            decode=lambda lines: _parse_level_255(lines[0], "RF power"),
        )

    async def set_rf_power(self, level: int) -> None:
        self._require_level("rfpower_set", "L RFPOWER")
        await self._transport.command(f"L RFPOWER {_level_255_to_float(level)}")

    async def get_powerstat(self) -> bool:
        # MOR-433 stands: this daemon exposes no power-STATE surface.
        raise CommandError(
            "External rigctld backend does not support power state reads."
        )

    async def set_powerstat(self, on: bool) -> None:
        del on
        raise CommandError(
            "External rigctld backend does not support power state control."
        )

    async def _probe_vfo_support(self) -> None:
        try:
            await self.get_vfo_slot()
        except CommandError:
            self._vfo_supported = False
        else:
            self._vfo_supported = True

    async def _read_modes_once(self) -> None:
        """Ask the daemon for its mode list, once per explicit connect.

        MOR-6175. ``M ?`` is read-only: rigctld answers it from its own
        mode table and touches nothing on the radio. It waits while a
        transmit release is owed. No answer or a refusal leaves the list as
        it was; a lost connection is healed by the ordinary reconnect.
        """
        composition = getattr(self, "_managed_tx_composition", None)
        if (
            self._modes_asked
            or self._intentional_disconnect
            or not self._transport.connected
            or (composition is not None and composition.release_required)
        ):
            return
        self._modes_asked = True
        try:
            self._modes = _decode_mode_list(await self._transport.query_choices("M ?"))
        except (CommandError, RadioConnectionError, RadioTimeoutError) as exc:
            logger.info("rigctld-client mode list unavailable: %s", exc)

    async def _read_preamp_lists_once(self) -> None:
        """Ask the daemon for its preamp values, once per connection.

        MOR-6232. ``+\\dump_state`` is read-only: rigctld answers it from
        its own capability block and touches nothing on the radio. Like
        the mode list it waits while a transmit release is owed, and the
        wait is bounded by the transport's own read timeout. A refusal,
        an unsupported command or an unparsable block leaves the
        forgotten values empty (an empty list then allows only level 0);
        a truncated reply retires the connection like any other failed
        read and the reconnect heals it. Transports without the
        capability read (test doubles) are simply skipped.

        MOR-181 reads the six control mask lines from the same block:
        an unparsable tail leaves the support unknown (``None``), so the
        six tags stay declared as today.
        """
        composition = getattr(self, "_managed_tx_composition", None)
        if (
            self._preamp_lists_asked
            or self._intentional_disconnect
            or not self._transport.connected
            or (composition is not None and composition.release_required)
        ):
            return
        self._preamp_lists_asked = True
        query_dump_state = getattr(self._transport, "query_dump_state", None)
        if query_dump_state is None:
            return
        try:
            block = await query_dump_state()
            values = parse_dump_state_preamp_values(block)
            attenuator_values = parse_dump_state_attenuator_values(block)
            support = parse_dump_state_control_support(block)
            level_support = parse_dump_state_level_support(block)
        except (CommandError, RadioConnectionError, RadioTimeoutError) as exc:
            logger.info("rigctld-client preamp list unavailable: %s", exc)
            return
        if values is not None:
            self._preamp_db_values = values
        if attenuator_values is not None:
            self._attenuator_db_values = attenuator_values
        if support is not None:
            self._control_support = support
        if level_support is not None:
            # Hamlib #2240: reading RFPOWER can leave TX power at minimum.
            # Restore the setting's read/write support when Hamlib fixes it.
            self._level_support = replace(
                level_support, rfpower_get=False, rfpower_set=False
            )

    @staticmethod
    def _require_main_receiver(receiver: int, operation: str) -> None:
        if receiver != 0:
            raise ValueError(
                f"{operation}: external rigctld backend only supports receiver 0"
            )


def _decode_frequency(lines: list[str]) -> int:
    line = lines[0]
    try:
        freq = int(line)
    except ValueError as exc:
        raise CommandError(
            f"External rigctld returned malformed frequency: {line!r}."
        ) from exc
    if freq < 0:
        raise CommandError(
            f"External rigctld returned invalid negative frequency: {freq}."
        )
    # MOR-6327: a frequency of 0 Hz is no reading -- a SmartSDR radio
    # with no open slice answers ``f`` with ``0``. It raises the
    # transport's own unanswered-read timeout (never ``CommandError``),
    # so it counts in the existing tally, is never written to state and
    # is never published; the first real frequency clears the tally.
    if freq == 0:
        raise RadioTimeoutError(
            "External rigctld returned frequency 0: the radio has no open slice."
        )
    return freq


def _decode_mode(lines: list[str]) -> tuple[str, int]:
    mode, passband = lines
    mode = mode.strip().upper()
    if not mode:
        raise CommandError("External rigctld returned an empty mode.")
    try:
        passband_hz = int(passband)
    except ValueError as exc:
        raise CommandError(
            f"External rigctld returned malformed passband: {passband!r}."
        ) from exc
    return mode, passband_hz


def _decode_mode_list(lines: list[str]) -> tuple[str, ...]:
    """The tokens of a ``M ?`` reply, kept exactly as the daemon named them.

    MOR-6175. They are what ``m`` answers and what ``M <token> -1`` accepts
    back, so nothing is mapped or re-cased. A token that is not a plain
    name is not a mode: the daemon's answer is not a mode list (Hamlib's
    names are letters and digits, e.g. ``CWR``, ``PKTLSB``, ``P25``), and
    it must not become a button that sends that token to the radio.
    """
    modes = tuple(token for line in lines for token in line.split())
    if not all(_MODE_NAME.fullmatch(token) for token in modes):
        raise CommandError(
            f"External rigctld returned a malformed mode list: {lines!r}."
        )
    return modes


def _decode_ptt(lines: list[str]) -> bool:
    line = lines[0]
    if line not in {"0", "1"}:
        raise CommandError(f"External rigctld returned malformed PTT: {line!r}.")
    return line == "1"


def _normalize_vfo_slot(value: str) -> str:
    normalized = value.strip().upper()
    if normalized in {"A", "VFOA"}:
        return "A"
    if normalized in {"B", "VFOB"}:
        return "B"
    raise CommandError(f"External rigctld returned unsupported VFO: {value!r}.")


def _level_255_to_float(level: int) -> str:
    """Format a RigPlane 0..255 level as a rigctl 0.0..1.0 string (3 decimals)."""
    clamped = max(0, min(255, int(level)))
    return f"{clamped / 255:.3f}"


def _float_to_level_255(value: float) -> int:
    """Convert a rigctl 0.0..1.0 level to a clamped RigPlane 0..255 integer."""
    return max(0, min(255, round(value * 255)))


def _parse_level_255(line: str, name: str) -> int:
    try:
        value = float(line)
        return _float_to_level_255(value)
    except (ValueError, OverflowError) as exc:
        raise CommandError(
            f"External rigctld returned malformed {name}: {line!r}."
        ) from exc


def _parse_int_level(line: str, name: str) -> int:
    try:
        return int(float(line))
    except (ValueError, OverflowError) as exc:
        raise CommandError(
            f"External rigctld returned malformed {name}: {line!r}."
        ) from exc


def _parse_func(line: str, name: str) -> bool:
    stripped = line.strip()
    if stripped not in {"0", "1"}:
        raise CommandError(f"External rigctld returned malformed {name}: {line!r}.")
    return stripped == "1"


def _parse_swr(line: str) -> float:
    try:
        value = float(line)
    except ValueError as exc:
        raise CommandError(
            f"External rigctld returned malformed SWR: {line!r}."
        ) from exc
    if not math.isfinite(value) or value < 1.0:
        raise CommandError(
            f"External rigctld returned invalid SWR: {value} (expected 1.0 or more)."
        )
    return value


def _preamp_level_to_db(level: int, values: Sequence[int]) -> str:
    """Map a RigPlane preamp level to the daemon value it selects.

    Level 0 is off; level ``i`` sends ``values[i - 1]`` -- the daemon's
    own ``+\\dump_state`` list in daemon order, never a hardcoded dB
    number (MOR-6232: an IC-7300 daemon rejects the old ``10``/``20``
    with ``RPRT -1`` and accepts ``1``/``2``).

    Raises ``ValueError`` for any level the daemon does not list, before
    anything is written. This backend talks to an already-running
    external rigctld daemon and has no ``RigProfile`` to validate
    against (unlike ``IcomRadio``/``YaesuCatRadio``, MOR-1522/MOR-1523)
    — an unrecognized level must fail loud, not be silently
    misrepresented on the wire as "preamp off" (MOR-1529).
    """
    allowed = list(range(len(values) + 1))
    if int(level) not in allowed:
        raise ValueError(f"preamp level must be one of {allowed}, got {level}")
    if int(level) == 0:
        return "0"
    return str(values[int(level) - 1])


def _preamp_db_to_level(db: int, values: Sequence[int]) -> int:
    """Map a rigctl preamp reading to a RigPlane preamp level.

    The inverse of :func:`_preamp_level_to_db`: a listed value maps back
    to its position, anything else off the list is a malformed reading.
    """
    if db <= 0:
        return 0
    try:
        return list(values).index(db) + 1
    except ValueError as exc:
        raise CommandError(
            f"External rigctld returned unknown preamp value: {db}."
        ) from exc
