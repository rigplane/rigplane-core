"""Observation adapters for the external rigctld client backend."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, TypeVar

from rigplane.core.acquisition_scheduler import (
    AcquisitionScheduler,
    DeclaredCommandDefect,
)
from rigplane.core.observation_adapter import ProviderObservationAdapter
from rigplane.core.state_acquisition_policy import (
    AcquisitionPolicy,
    FieldAvailability,
    FieldCapability,
    RadioAcquisitionProfile,
)
from rigplane.core.state_pipeline_contracts import (
    CommandIntent,
    FieldPath,
    FieldScope,
    Observation,
    startup_critical_path,
)
from rigplane.core.tx_observation import OBSERVED_PTT_PATH, normalize_observed_ptt
from rigplane.exceptions import CommandError
from rigplane.exceptions import ConnectionError as RadioConnectionError
from rigplane.exceptions import TimeoutError as RadioTimeoutError
from rigplane.startup_abort import StartupAbortReason

from .transport import RigctldCommandError, RigctldControlSupport, RigctldLevelSupport

Clock = Callable[[], float]
_T = TypeVar("_T")

#: MOR-2749 (owner decision, 2026-09-27 14:20 EDT) / MOR-2757: a
#: safety-critical path (:func:`startup_critical_path`) the radio has not
#: answered after this many consecutive reads ends startup through the
#: declared-command defect record — the same number the web gate's
#: ``_STARTUP_GATE_CRITICAL_ATTEMPTS`` (``web/web_startup.py``) carries for
#: the Icom sweep branch and the Yaesu CAT backend carries at its own read
#: sites (``backends/yaesu_cat/observations.py``); the backends cannot
#: import the web layer, so the owner's number is spelled out here with
#: this cross-reference.
_CRITICAL_READ_TIMEOUT_ATTEMPTS = 3

#: MOR-6327: ``RPRT`` codes that mean the radio never answered (``-5``:
#: timeout waiting for the radio, what rigctld 4.7.2 answers for a silent
#: serial FT-991; ``-6``: I/O error talking to it). They count as unanswered
#: reads of the path in the existing tally; every other code is an answer.
_UNANSWERED_RPRT_CODES = frozenset({-5, -6})

__all__ = [
    "RigctldClientObservationAdapter",
    "build_external_rigctld_acquisition_profile",
    "resolve_external_rigctld_poll_intervals",
]

_FREQ = FieldPath.active("main", "freq_mode", "freq_hz")
_MODE = FieldPath.active("main", "freq_mode", "mode")
_FILTER = FieldPath.active("main", "freq_mode", "filter_width")
_PTT = FieldPath.global_("tx_state", "ptt")
_ACTIVE_VFO = FieldPath.active_slot("main")
_RF_GAIN = FieldPath.receiver("main", "operator_controls", "rf_gain")
_AF_LEVEL = FieldPath.receiver("main", "operator_controls", "af_level")
_PREAMP = FieldPath.receiver("main", "operator_controls", "preamp")
_ATT = FieldPath.receiver("main", "operator_controls", "att")
_NB = FieldPath.receiver("main", "operator_toggles", "nb")
_NR = FieldPath.receiver("main", "operator_toggles", "nr")
_POWER = FieldPath.global_("tx_state", "power_on")
# MOR-6177: the meter paths and the output power setting. The S-meter is a
# receiver reading; the power and SWR meters are radio-global TX readings.
_S_METER = FieldPath.receiver("main", "meters", "s_meter")
_POWER_METER = FieldPath.global_("meters", "power")
_SWR_METER = FieldPath.global_("meters", "swr")
_POWER_LEVEL = FieldPath.global_("operator_controls", "power_level")
_NORMALIZED_LEVEL_PATHS = frozenset({_RF_GAIN, _AF_LEVEL})
_SLOW_CONTROL_POLICY = AcquisitionPolicy(
    cadence_seconds=30.0,
    freshness_ttl_seconds=120.0,
)
#: The medium read loop's interval. Declared per path (MOR-2576) so the
#: external-rigctld profile keeps its own contract: an unowned pollable
#: path resolves to its acquisition class since MOR-2574 step 2, and this
#: provider's medium loop — not the class table — sets its cadence.
_MEDIUM_READ_POLICY = AcquisitionPolicy(
    cadence_seconds=2.0,
    freshness_ttl_seconds=8.0,
)
#: MOR-6177: TX meters ride the medium tier, read only while transmitting;
#: ``tx_only`` keeps them out of the startup gate's unobserved-path set.
_TX_METER_POLICY = AcquisitionPolicy(
    cadence_seconds=2.0,
    freshness_ttl_seconds=8.0,
    tx_only=True,
)


class RigctldObservationRadio(Protocol):
    _vfo_supported: bool

    async def get_freq(self, receiver: int = 0) -> int: ...

    async def get_mode(self, receiver: int = 0) -> tuple[str, int | None]: ...

    async def get_ptt(self) -> bool: ...

    async def get_rf_gain(self, receiver: int = 0) -> int: ...

    async def get_af_level(self, receiver: int = 0) -> int: ...

    async def get_preamp(self, receiver: int = 0) -> int: ...

    async def get_attenuator_level(self, receiver: int = 0) -> int: ...

    async def get_nb(self) -> bool: ...

    async def get_nr(self) -> bool: ...

    async def get_vfo_slot(self, receiver: int = 0) -> str: ...

    async def get_s_meter(self, receiver: int = 0) -> int: ...

    async def get_power_meter(self) -> int: ...

    async def get_swr(self) -> float: ...

    async def get_rf_power(self) -> int: ...


def build_external_rigctld_acquisition_profile(
    *,
    vfo_supported: bool,
    control_support: RigctldControlSupport | None = None,
    level_support: RigctldLevelSupport | None = None,
) -> RadioAcquisitionProfile:
    """Describe the reads the external rigctld provider can perform.

    MOR-181: *control_support* carries the daemon's mask statement for
    the six gated controls (``None`` when no block parsed -- missing
    information must not remove controls, so every control stays
    declared as today). A control the statement does not list is
    declared UNSUPPORTED, so it is neither polled nor advertised -- nor
    required at startup, since a control the daemon cannot read can
    never be observed.

    MOR-6177: *level_support* is the same block's meter/power statement --
    a path exists ONLY once the daemon lists the level.
    """

    def _control_capability(
        path: FieldPath,
        *,
        supported: bool,
        supported_controls: tuple[str, ...],
    ) -> FieldCapability:
        if control_support is not None and not supported:
            return FieldCapability(
                path=path,
                availability=FieldAvailability.UNSUPPORTED,
                # MOR-181: a control the daemon does not list can never be
                # observed, so startup must not wait for it.
                startup_required=False,
                diagnostic=(
                    f"External rigctld does not expose {path.name.replace('_', ' ')}"
                ),
            )
        return FieldCapability(
            path=path,
            polling=True,
            command_response_observable=True,
            supported_controls=supported_controls,
        )

    def _level_capability(
        path: FieldPath,
        *,
        listed: bool,
        level: str,
        supported_controls: tuple[str, ...] = (),
    ) -> FieldCapability:
        if not listed:
            return FieldCapability(
                path=path,
                availability=FieldAvailability.UNSUPPORTED,
                # MOR-6177: a level the daemon does not list can never be
                # observed, so startup must not wait for it -- the same
                # rule MOR-181's ``_control_capability`` applies.
                startup_required=False,
                diagnostic=f"External rigctld does not list the {level} level",
            )
        return FieldCapability(
            path=path,
            polling=True,
            command_response_observable=False,
            supported_controls=supported_controls,
        )

    capabilities = [
        FieldCapability(
            path=_FREQ,
            polling=True,
            command_response_observable=True,
            supported_controls=("set_freq",),
        ),
        FieldCapability(
            path=_MODE,
            polling=True,
            command_response_observable=True,
            supported_controls=("set_mode",),
        ),
        FieldCapability(
            path=_FILTER,
            polling=True,
            command_response_observable=False,
            supported_controls=("set_mode",),
            diagnostic=(
                "External rigctld confirms filter width through get_mode polling "
                "readback, not a direct command response"
            ),
        ),
        FieldCapability(
            path=_PTT,
            polling=True,
            command_response_observable=True,
            supported_controls=("set_ptt",),
        ),
        FieldCapability(path=OBSERVED_PTT_PATH, polling=True),
        _control_capability(
            _RF_GAIN,
            supported=control_support is None or control_support.rf_gain,
            supported_controls=("set_rf_gain",),
        ),
        _control_capability(
            _AF_LEVEL,
            supported=control_support is None or control_support.af_level,
            supported_controls=("set_af_level",),
        ),
        _control_capability(
            _PREAMP,
            supported=control_support is None or control_support.preamp,
            supported_controls=("set_preamp",),
        ),
        _control_capability(
            _ATT,
            supported=control_support is None or control_support.attenuator,
            supported_controls=("set_attenuator", "set_attenuator_level"),
        ),
        _control_capability(
            _NB,
            supported=control_support is None or control_support.nb,
            supported_controls=("set_nb",),
        ),
        _control_capability(
            _NR,
            supported=control_support is None or control_support.nr,
            supported_controls=("set_nr",),
        ),
        FieldCapability(
            path=_ACTIVE_VFO,
            availability=(
                FieldAvailability.SUPPORTED
                if vfo_supported
                else FieldAvailability.UNSUPPORTED
            ),
            polling=vfo_supported,
            command_response_observable=vfo_supported,
            # MOR-181: without VFO slot commands the slot can never be
            # observed, so startup must not wait for it.
            startup_required=vfo_supported,
            supported_controls=("set_vfo_slot",) if vfo_supported else (),
            diagnostic=(
                ""
                if vfo_supported
                else "External rigctld does not expose VFO slot commands"
            ),
        ),
        FieldCapability(
            path=_POWER,
            availability=FieldAvailability.UNSUPPORTED,
            # MOR-181: no power-state read exists, so startup must not
            # wait for it.
            startup_required=False,
            diagnostic="External rigctld does not expose power state",
        ),
    ]
    if level_support is not None:
        capabilities.extend(
            (
                _level_capability(
                    _S_METER, listed=level_support.strength, level="STRENGTH"
                ),
                _level_capability(
                    _POWER_METER,
                    listed=level_support.power_meter,
                    level="RFPOWER_METER",
                ),
                _level_capability(_SWR_METER, listed=level_support.swr, level="SWR"),
                _level_capability(
                    _POWER_LEVEL,
                    # MOR-181: a control exists only when the daemon
                    # lists both reading and setting it -- a get-only
                    # RFPOWER publishes no powerLevel, so the web UI
                    # offers no slider whose write would fail.
                    listed=level_support.rfpower_get and level_support.rfpower_set,
                    level="RFPOWER",
                    supported_controls=("set_rf_power",),
                ),
            )
        )
    field_policies = {
        _FREQ: _MEDIUM_READ_POLICY,
        _MODE: _MEDIUM_READ_POLICY,
        _FILTER: _MEDIUM_READ_POLICY,
        _PTT: _MEDIUM_READ_POLICY,
        OBSERVED_PTT_PATH: _MEDIUM_READ_POLICY,
        _ACTIVE_VFO: _MEDIUM_READ_POLICY,
        _RF_GAIN: _SLOW_CONTROL_POLICY,
        _AF_LEVEL: _SLOW_CONTROL_POLICY,
        _PREAMP: _SLOW_CONTROL_POLICY,
        _ATT: _SLOW_CONTROL_POLICY,
        _NB: _SLOW_CONTROL_POLICY,
        _NR: _SLOW_CONTROL_POLICY,
    }
    # MOR-6177: a meter/power path gets a policy exactly when the daemon
    # listed the level (the same condition its capability carries).
    # ``AcquisitionScheduler.unobserved_startup_paths`` waits on every
    # ``field_policies`` key whose capability is startup-required, so a
    # policy without the daemon's listing would hold startup for a path
    # that can never be observed.
    if level_support is not None:
        if level_support.strength:
            field_policies[_S_METER] = _MEDIUM_READ_POLICY
        if level_support.power_meter:
            field_policies[_POWER_METER] = _TX_METER_POLICY
        if level_support.swr:
            field_policies[_SWR_METER] = _TX_METER_POLICY
        if level_support.rfpower_get and level_support.rfpower_set:
            field_policies[_POWER_LEVEL] = _SLOW_CONTROL_POLICY
    return RadioAcquisitionProfile(
        provider="external_rigctld",
        capabilities=tuple(capabilities),
        default_policy=AcquisitionPolicy(
            cadence_seconds=2.0,
            freshness_ttl_seconds=8.0,
        ),
        field_policies=field_policies,
    )


def resolve_external_rigctld_poll_intervals(
    profile: RadioAcquisitionProfile,
) -> tuple[float, float]:
    """Return the (medium, slow) poll periods ``profile`` declares, in seconds."""
    medium = _require_cadence(profile.default_policy, label="default policy")
    # Witness path for the slow loop: ``_RF_GAIN`` and ``_AF_LEVEL`` hold the
    # same policy but ``RigctldClientObservationAdapter.read_freq_mode_controls``
    # also reads them on the medium loop, so their cadence does not describe the
    # slow period. ``_PREAMP`` is read on a cadence only by ``read_slow_controls``.
    slow = _require_cadence(profile.policy_for(_PREAMP), label=str(_PREAMP))
    return medium, slow


def _require_cadence(policy: AcquisitionPolicy, *, label: str) -> float:
    cadence = policy.cadence_seconds
    if cadence is None:
        raise ValueError(
            f"{label}: cadence_seconds is required to derive a poll period"
        )
    return cadence


@dataclass(slots=True)
class RigctldClientObservationAdapter:
    """Collect backend-neutral observations from external rigctld reads."""

    radio: RigctldObservationRadio | None
    profile: RadioAcquisitionProfile
    clock: Clock = time.monotonic
    _frequency_reader: Callable[[], Awaitable[int]] | None = None
    _on_link_evidence_change: Callable[[], None] | None = None

    def __init__(
        self,
        radio: RigctldObservationRadio | None,
        *,
        profile: RadioAcquisitionProfile | None = None,
        clock: Clock = time.monotonic,
        frequency_reader: Callable[[], Awaitable[int]] | None = None,
        on_link_evidence_change: Callable[[], None] | None = None,
    ) -> None:
        self.radio = radio
        self._frequency_reader = frequency_reader
        self._on_link_evidence_change = on_link_evidence_change
        if profile is None:
            provider_profile = getattr(radio, "provider_acquisition_profile", None)
            if callable(provider_profile):
                # MOR-181: the radio's own contract -- it carries the
                # daemon's mask statement once connect() read the block,
                # so an undeclared control is not polled either.
                profile = provider_profile()
            else:
                profile = build_external_rigctld_acquisition_profile(
                    vfo_supported=bool(getattr(radio, "_vfo_supported", True))
                )
        self.profile = profile
        self.clock = clock

    async def read_freq_mode_controls(self) -> tuple[Observation, ...]:
        scheduler = getattr(self.radio, "_acquisition_scheduler", None)
        observations: list[Observation] = []
        for path, read in ((_FREQ, self.read_freq), (_MODE, self.read_mode)):
            if isinstance(
                scheduler, AcquisitionScheduler
            ) and scheduler.declared_read_deferred((path,), now=self.clock()):
                continue
            result = await read()
            if isinstance(result, tuple):
                observations.extend(result)
            else:
                observations.append(result)
        observations.extend(
            await self._optional_controls(
                (
                    (_RF_GAIN, "l RF", self.read_rf_gain),
                    (_AF_LEVEL, "l AF", self.read_af_level),
                )
            )
        )
        return tuple(observations)

    async def read_ptt(self) -> Observation:
        radio = self._require_radio()
        return self._observation(
            _PTT,
            await self._read_critical("ptt", radio.get_ptt, _PTT, command="t"),
            native_id="t",
        )

    def observed_ptt_observation(
        self,
        value: object,
        *,
        timestamp_monotonic: float | None = None,
    ) -> Observation:
        """Build canonical diagnostic evidence without another radio read."""
        return self._adapter().observation(
            OBSERVED_PTT_PATH,
            normalize_observed_ptt(value),
            native_id="t",
            timestamp_monotonic=timestamp_monotonic,
        )

    async def read_freq(self) -> Observation:
        radio = self._require_radio()
        read = self._frequency_reader or radio.get_freq
        return self._observation(
            _FREQ,
            await self._read_critical("freq", read, _FREQ, command="f"),
            native_id="f",
        )

    async def read_mode(self) -> tuple[Observation, Observation]:
        radio = self._require_radio()
        mode, filter_width = await self._read_critical(
            "mode", radio.get_mode, _MODE, command="m"
        )
        adapter = self._adapter()
        return (
            adapter.observation(_MODE, mode, native_id="m"),
            adapter.observation(_FILTER, filter_width, native_id="m"),
        )

    async def read_rf_gain(self) -> Observation:
        radio = self._require_radio()
        return self._observation(
            _RF_GAIN,
            await radio.get_rf_gain(),
            native_id="l RF",
        )

    async def read_af_level(self) -> Observation:
        radio = self._require_radio()
        return self._observation(
            _AF_LEVEL,
            await radio.get_af_level(),
            native_id="l AF",
        )

    async def read_preamp(self) -> Observation:
        radio = self._require_radio()
        return self._observation(
            _PREAMP,
            await radio.get_preamp(),
            native_id="l PREAMP",
        )

    async def read_attenuator(self) -> Observation:
        radio = self._require_radio()
        return self._observation(
            _ATT,
            await radio.get_attenuator_level(),
            native_id="l ATT",
        )

    async def read_nb(self) -> Observation:
        radio = self._require_radio()
        return self._observation(
            _NB,
            await radio.get_nb(),
            native_id="u NB",
        )

    async def read_nr(self) -> Observation:
        radio = self._require_radio()
        return self._observation(
            _NR,
            await radio.get_nr(),
            native_id="u NR",
        )

    async def read_s_meter(self) -> Observation:
        """STRENGTH in dB re S9 -- the state field's engineering unit."""
        radio = self._require_radio()
        return self._adapter().observation(
            _S_METER,
            await radio.get_s_meter(),
            native_id="l STRENGTH",
            quality=("confirmed", "calibrated"),
        )

    async def read_power_meter(self) -> Observation:
        """RFPOWER_METER is relative 0..1: the neutral raw domain, no watts."""
        radio = self._require_radio()
        return self._adapter().observation(
            _POWER_METER,
            await radio.get_power_meter(),
            native_id="l RFPOWER_METER",
            quality=("confirmed", "uncalibrated"),
        )

    async def read_swr_meter(self) -> Observation:
        """SWR is already a calibrated ratio in Hamlib's contract."""
        radio = self._require_radio()
        return self._adapter().observation(
            _SWR_METER,
            await radio.get_swr(),
            native_id="l SWR",
            quality=("confirmed", "calibrated"),
        )

    async def read_power_level(self) -> Observation:
        """The RFPOWER setting, normalized 0..1 like every backend's."""
        radio = self._require_radio()
        return self._adapter().observation(
            _POWER_LEVEL,
            _normalize_level_255(await radio.get_rf_power()),
            native_id="l RFPOWER",
        )

    async def read_meters(self, *, transmitting: bool) -> tuple[Observation, ...]:
        """Medium-tier meter reads for the current RF state (MOR-6177).

        S-meter in receive, power/SWR only while transmitting, all on the
        shared refusal ledger -- never the silent-radio tally.
        """
        reads: tuple[tuple[FieldPath, str, Callable[[], Awaitable[Observation]]], ...]
        if transmitting:
            reads = (
                (_POWER_METER, "l RFPOWER_METER", self.read_power_meter),
                (_SWR_METER, "l SWR", self.read_swr_meter),
            )
        else:
            reads = ((_S_METER, "l STRENGTH", self.read_s_meter),)
        return await self._optional_controls(reads)

    async def read_power_level_observations(self) -> tuple[Observation, ...]:
        """The slow-lane read of the output power setting (MOR-6177)."""
        return await self._optional_controls(
            ((_POWER_LEVEL, "l RFPOWER", self.read_power_level),)
        )

    async def read_slow_controls(self) -> tuple[Observation, ...]:
        return await self._optional_controls(
            (
                (_RF_GAIN, "l RF", self.read_rf_gain),
                (_AF_LEVEL, "l AF", self.read_af_level),
                (_PREAMP, "l PREAMP", self.read_preamp),
                (_ATT, "l ATT", self.read_attenuator),
                (_NB, "u NB", self.read_nb),
                (_NR, "u NR", self.read_nr),
            )
        )

    async def _optional_controls(
        self,
        reads: tuple[tuple[FieldPath, str, Callable[[], Awaitable[Observation]]], ...],
    ) -> tuple[Observation, ...]:
        """Keep optional failures in the shared acquisition refusal ledger."""
        radio = self._require_radio()
        scheduler = getattr(radio, "_acquisition_scheduler", None)
        if not isinstance(scheduler, AcquisitionScheduler):
            scheduler = AcquisitionScheduler(profile=self.profile)
            setattr(radio, "_acquisition_scheduler", scheduler)
        observations = []
        for path, command, read in reads:
            now = self.clock()
            if not self.profile.capability_for(path).can_poll:
                # MOR-181: a control the daemon does not list is not
                # polled either -- the existing capability path decides.
                continue
            if scheduler.declared_read_deferred((path,), now=now):
                continue
            try:
                observation = await read()
            except (CommandError, RadioTimeoutError, RadioConnectionError) as exc:
                frame = (
                    f"RPRT {exc.code}" if isinstance(exc, RigctldCommandError) else ""
                )
                failure = DeclaredCommandDefect(
                    label=path.name,
                    paths=(path,),
                    command=command,
                    frame=frame,
                    detail=str(exc),
                )
                scheduler.record_read_refusal(
                    (path,),
                    now=self.clock(),
                    failure=failure,
                    malformed=isinstance(exc, CommandError)
                    and not isinstance(exc, RigctldCommandError),
                )
                if isinstance(exc, (RadioTimeoutError, RadioConnectionError)):
                    # A dead transport cannot answer the remaining controls.
                    break
            else:
                scheduler.end_refusals((path,))
                observations.append(observation)
        return tuple(observations)

    async def read_active_vfo(self) -> Observation | None:
        if not self.profile.capability_for(_ACTIVE_VFO).can_poll:
            return None
        radio = self._require_radio()
        return self._observation(
            _ACTIVE_VFO,
            await radio.get_vfo_slot(),
            native_id="v",
        )

    def command_response(
        self,
        intent: CommandIntent,
        *,
        value: object = None,
    ) -> Observation:
        observation = self._command_response_observation(intent, value=value)
        normalized_path = _normalize_command_path(observation.path)
        if normalized_path == observation.path:
            return observation
        return Observation(
            path=normalized_path,
            value=observation.value,
            source=observation.source,
            timestamp_monotonic=observation.timestamp_monotonic,
            quality=observation.quality,
            correlation_id=observation.correlation_id,
            max_age=self.profile.policy_for(normalized_path).freshness_ttl_seconds,
        )

    def _adapter(self) -> ProviderObservationAdapter:
        return ProviderObservationAdapter(
            profile=self.profile,
            source="hamlib_response",
            transport="rigctld",
            clock=self.clock,
        )

    def _observation(
        self,
        path: FieldPath,
        value: object,
        *,
        native_id: str | None = None,
    ) -> Observation:
        adapter = self._adapter()
        if path in _NORMALIZED_LEVEL_PATHS:
            value = _normalize_level_255(value)
        observation: Observation = adapter.observation(
            path,
            value,
            native_id=native_id,
        )
        return observation

    def _command_response_observation(
        self,
        intent: CommandIntent,
        *,
        value: object = None,
    ) -> Observation:
        adapter = self._adapter()
        observation: Observation = adapter.command_response(intent, value=value)
        return observation

    def _require_radio(self) -> RigctldObservationRadio:
        if self.radio is None:
            raise ValueError("radio is required for backend read observations")
        return self.radio

    async def _read_critical(
        self,
        label: str,
        read: Callable[[], Awaitable[_T]],
        path: FieldPath,
        *,
        command: str,
    ) -> _T:
        """Read one safety-critical path, counting an unanswered attempt.

        MOR-2757: only the transport's unanswered-read timeout — a real
        query rigctld never answered — counts toward that path's
        consecutive-unread tally (any answer resets it), so the 3rd
        unanswered read records the declared-command defect that ends
        startup. MOR-6327: the daemon's own silence report counts the
        same way — ``RPRT -5``/``-6`` is the radio never answering, not
        an answer — and so does a frequency of 0 Hz (a SmartSDR radio
        with no open slice, raised as the same timeout by the
        frequency decoder before anything is written or published). A
        ``RadioConnectionError`` never counts: link quality — the
        connection a timeout closes, or a plain drop such as rigctld
        restarting — reaches the backend as a transport error and must not
        build a ``DeclaredCommandDefect``, the same line the Yaesu CAT
        backend holds (#3829 counts only ``CatTimeoutError``). The
        re-raise keeps the poller's cycle-failure path unchanged. A read
        the radio *answers* — even with a malformed line — is an answer,
        not an unanswered attempt, and does not count.
        """

        scheduler = getattr(self.radio, "_acquisition_scheduler", None)
        if isinstance(scheduler, AcquisitionScheduler):
            scheduler.record_declared_read_dispatch((path,))
        try:
            value = await read()
        except RigctldCommandError as exc:
            if exc.code in _UNANSWERED_RPRT_CODES:
                self._count_unanswered_critical_reads(label, exc, path, command=command)
                raise
            self._note_critical_read_answers(path)
            if isinstance(scheduler, AcquisitionScheduler) and startup_critical_path(
                path
            ):
                scheduler.record_declared_read_failure(
                    DeclaredCommandDefect(
                        label=label,
                        paths=(path,),
                        command=command,
                        frame=f"RPRT {exc.code}",
                        detail=str(exc),
                    ),
                    reason="refused",
                    now=self.clock(),
                )
            raise
        except RadioTimeoutError as exc:
            self._count_unanswered_critical_reads(label, exc, path, command=command)
            raise
        self._note_critical_read_answers(path)
        return value

    def _critical_read_timeout_counts(self) -> dict[FieldPath, int] | None:
        """Return the radio's unanswered-critical-read tally, if it has one.

        The tally lives on the radio (``_critical_read_timeouts``) because
        this adapter is rebuilt every poll cycle while the count must span
        cycles — the same ``_poll_warned_fields`` idiom the Yaesu backend
        uses. A radio object that carries no tally (test doubles) simply
        does not count: the pre-MOR-2757 behaviour.
        """

        counts = getattr(self.radio, "_critical_read_timeouts", None)
        if isinstance(counts, dict):
            return counts
        return None

    def _note_critical_read_answers(self, path: FieldPath) -> None:
        """Reset the unanswered tally of the *path* that just answered."""

        counts = self._critical_read_timeout_counts()
        if counts is None:
            return
        previous = counts.pop(path, 0)
        if (
            previous >= _CRITICAL_READ_TIMEOUT_ATTEMPTS
            and self._on_link_evidence_change is not None
        ):
            self._on_link_evidence_change()

    def _count_unanswered_critical_reads(
        self,
        label: str,
        exc: Exception,
        path: FieldPath,
        *,
        command: str,
    ) -> None:
        """Count one unanswered read of a safety-critical path (MOR-2757).

        The medium poll cycle re-issues every read each interval — the
        poller reopens the transport a timeout closed
        (``RigctldClientObservationPoller._reconnect_transport``) before
        the next cycle — so one unanswered read per cycle is one real
        unanswered read of the radio. Non-critical paths are not counted
        — the web gate's own 10 s deadline already stops them from
        blocking. On the attempt that reaches
        ``_CRITICAL_READ_TIMEOUT_ATTEMPTS`` a
        :class:`DeclaredCommandDefect` is recorded
        for that one path, naming the field and the rigctld command the
        radio never answered; the startup gate aborts on it. Later records
        keep only the first (``AcquisitionScheduler.record_startup_defect``).
        """

        counts = self._critical_read_timeout_counts()
        if counts is None or not startup_critical_path(path):
            return
        count = counts.get(path, 0) + 1
        counts[path] = count
        if count >= _CRITICAL_READ_TIMEOUT_ATTEMPTS:
            self._record_declared_defect(label, exc, path, command=command)
        if (
            count == _CRITICAL_READ_TIMEOUT_ATTEMPTS
            and self._on_link_evidence_change is not None
        ):
            self._on_link_evidence_change()

    def _record_declared_defect(
        self,
        label: str,
        exc: Exception,
        path: FieldPath,
        *,
        command: str,
    ) -> None:
        """Record the defect for a declared read the radio never answered.

        The recording is what the startup gate reads: it checks the
        scheduler's record before and during its wait, so the unanswered
        read that reaches the attempt limit refuses the bind; no second
        failure mechanism is added.
        """

        defect = DeclaredCommandDefect(
            label=label,
            paths=(path,),
            command=command,
            frame=f"RPRT {exc.code}" if isinstance(exc, RigctldCommandError) else "",
            detail=str(exc),
            # MOR-4972: an unanswered read is the "timeout" member of the
            # closed abort set (same mechanism ``record_declared_read_failure``
            # maps ``reason="timeout"`` to).
            reason_code=StartupAbortReason.DECLARED_READ_TIMEOUT,
        )
        scheduler = getattr(self.radio, "_acquisition_scheduler", None)
        if isinstance(scheduler, AcquisitionScheduler):
            scheduler.record_startup_defect(defect)


def _normalize_command_path(path: FieldPath) -> FieldPath:
    if path.scope is not FieldScope.RECEIVER or path.receiver_id != "0":
        return path
    if path.family.value == "freq_mode" and path.slot is None:
        return FieldPath.active("main", path.family.value, path.name)
    return FieldPath.receiver("main", path.family.value, path.name)


def _normalize_level_255(value: object) -> object:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value) / 255.0
    return value
