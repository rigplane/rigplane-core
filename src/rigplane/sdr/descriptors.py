"""Typed IQ configuration and stream-free device discovery contracts."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from .types import IqSourceFacts

# The one spelling of the argument a frozen app re-runs itself with to probe
# SoapySDR. Core's launcher and CLI use it here; rigplane-pro forwards it
# through rigplane.cli.INTERNAL_SOAPY_DISCOVERY_FLAG.
INTERNAL_SOAPY_DISCOVERY_FLAG: Final = "--internal-soapy-discovery"

IqParameterType = Literal["string", "integer", "number", "boolean", "string_map"]
IqParameterValue = str | int | float | bool | Mapping[str, str] | None
IqProviderAvailability = Literal[
    "available", "binding_missing", "native_loader_failed", "module_missing", "unknown"
]
IqDiscoveryState = Literal["not_probed", "empty", "found", "busy", "timeout", "error"]
IqDiscoveryReason = Literal[
    "vendor_api_missing",
    "vendor_api_unavailable",
    "remote_connection_refused",
]


@dataclass(frozen=True, slots=True)
class IqParameter:
    name: str
    value_type: IqParameterType
    default: IqParameterValue = None
    required: bool = False
    nullable: bool = False
    minimum: int | None = None
    maximum: int | None = None

    def validate(
        self, value: object, *, choices: tuple[str, ...] | None = None
    ) -> None:
        if value is None and self.nullable:
            return
        match self.value_type:
            case "string":
                valid = isinstance(value, str) and bool(value.strip())
            case "integer":
                valid = isinstance(value, int) and not isinstance(value, bool)
            case "number":
                try:
                    valid = (
                        isinstance(value, (int, float))
                        and not isinstance(value, bool)
                        and math.isfinite(value)
                    )
                except OverflowError:
                    valid = False
            case "boolean":
                valid = isinstance(value, bool)
            case "string_map":
                valid = isinstance(value, Mapping) and all(
                    isinstance(key, str) and isinstance(item, str)
                    for key, item in value.items()
                )
        if not valid:
            raise ValueError(f"{self.name}: expected {self.value_type}")
        if choices is not None and value not in choices:
            raise ValueError(f"{self.name}: expected one of {choices!r}")
        if isinstance(value, (int, float)):
            if self.minimum is not None and value < self.minimum:
                raise ValueError(f"{self.name}: minimum is {self.minimum}")
            if self.maximum is not None and value > self.maximum:
                raise ValueError(f"{self.name}: maximum is {self.maximum}")


@dataclass(frozen=True, slots=True)
class IqSourceDescriptor:
    kind: str
    label: str
    parameters: tuple[IqParameter, ...] = ()
    profile_protocol: str | None = None

    def is_eligible(self, profile_protocol: str | None) -> bool:
        return (
            self.profile_protocol is None or self.profile_protocol == profile_protocol
        )


@dataclass(frozen=True, slots=True)
class IqDevicePath:
    """An observed path. Share physical_id only across verified aliases."""

    kind: str
    label: str
    params: Mapping[str, IqParameterValue]
    capabilities: IqSourceFacts = IqSourceFacts()
    sample_rate_hz: int | None = None
    physical_id: str | None = None
    hardware_name: str | None = None
    serial: str | None = None
    requires_identification: bool = False
    user_marked: bool = False
    busy: bool = False
    preference: int = 0


@dataclass(frozen=True, slots=True)
class SoapyDiscoveryRule:
    """Identity shared by a driver's aliases, and preference for its paths."""

    match: Mapping[str, str]
    hardware_name: str
    identity: str
    label: str
    preference: int
    preference_key: str
    preference_values: Mapping[str, int]
    required: tuple[str, ...] = ("serial",)


SOAPY_DISCOVERY_RULES = (
    SoapyDiscoveryRule(
        {"driver": "sdrplay"},
        "RSPduo",
        "sdrplay:rspduo",
        "SDRplay RSPduo",
        1,
        "mode",
        {"ST": 2},
    ),
    SoapyDiscoveryRule(
        {"driver": "remote", "remote:driver": "sdrplay"},
        "RSPduo",
        "sdrplay:rspduo",
        "Remote SDRplay RSPduo",
        0,
        "mode",
        {"ST": 2},
        required=("serial", "remote"),
    ),
)


SOAPY_ANTENNA = IqParameter("antenna", "string", nullable=True)
SOAPY_AGC = IqParameter("agc", "boolean", nullable=True)
SOAPY_GAIN = IqParameter("gain_db", "number", nullable=True)
SOAPY_AGC_SETPOINT = IqParameter("agc_setpoint_dbfs", "number", nullable=True)


@dataclass(frozen=True, slots=True)
class SoapyDeviceRule:
    matches: tuple[Mapping[str, str], ...]
    dc_correction: bool
    dc_blank_hz_by_rate: Mapping[int, int]
    agc_setpoint: IqParameter | None = None
    # Minimum sample rate for each tighter lower bound on the setpoint.
    agc_min_by_rate: tuple[tuple[int, int], ...] = ()


SOAPY_DEVICE_RULES = (
    SoapyDeviceRule(
        matches=(
            {"driver": "sdrplay"},
            {"driver": "remote", "remote:driver": "sdrplay"},
        ),
        dc_correction=True,
        # RSPdx, SoapySDRPlay3 0.5.2 over SoapyRemote, 2026-12-15.
        # Other rates were not measured and use the engine default.
        dc_blank_hz_by_rate={2_000_000: 500, 6_000_000: 2000},
        # SoapySDRPlay3 writes an integer; SDRplay API v3.07 §2.5.3.
        agc_setpoint=IqParameter("agc_setpoint", "integer", minimum=-72, maximum=-20),
        agc_min_by_rate=((8_064_000, -60), (9_216_001, -48)),
    ),
)


@dataclass(frozen=True, slots=True)
class IqKnownPath:
    """Rank and optional rate for an exact (kind, hardware name) match."""

    kind: str
    hardware_name: str
    preference: int
    reason: str
    sample_rate_hz: int | None = None
    model: str | None = None


@dataclass(frozen=True, slots=True)
class IqDiscoveredSource:
    kind: str
    label: str
    path: Mapping[str, IqParameterValue]
    capabilities: IqSourceFacts
    sample_rate_hz: int | None
    reason: str
    busy: bool


@dataclass(frozen=True, slots=True)
class IqProviderDiscovery:
    availability: IqProviderAvailability
    state: IqDiscoveryState
    paths: tuple[IqDevicePath, ...] = ()
    reason: IqDiscoveryReason | None = None


@dataclass(frozen=True, slots=True)
class IqDiscoveryResult:
    providers: Mapping[str, IqProviderDiscovery]
    sources: tuple[IqDiscoveredSource, ...]


def choose_device_paths(
    paths: Sequence[IqDevicePath], known_paths: Sequence[IqKnownPath]
) -> tuple[IqDiscoveredSource, ...]:
    rules = {(rule.kind, rule.hardware_name.casefold()): rule for rule in known_paths}
    candidates = []
    serial_counts: Counter[tuple[str, str, str]] = Counter()
    physical_ids: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
    for path in paths:
        rule = rules.get(
            (path.kind, (path.hardware_name or "").casefold())
        ) or rules.get((path.kind, path.label.casefold()))
        if path.requires_identification and not (rule or path.user_marked):
            continue
        identity = (
            (rule.model, path.serial) if rule and rule.model and path.serial else None
        )
        if identity is not None:
            serial_counts[(*identity, path.kind)] += 1
            if path.physical_id is not None:
                physical_ids[identity].add(path.physical_id)
        candidates.append((path, rule, identity))

    ambiguous = {key[:2] for key, count in serial_counts.items() if count > 1}
    chosen: dict[
        str | int | tuple[str, str], tuple[tuple[bool, int, int], IqDiscoveredSource]
    ] = {}
    for ordinal, (path, rule, identity) in enumerate(candidates):
        key: str | int | tuple[str, str] = ordinal
        if path.physical_id is not None:
            key = path.physical_id
        elif identity is not None and identity not in ambiguous:
            ids = physical_ids[identity]
            if len(ids) <= 1:
                key = next(iter(ids), identity)
        rank = (not path.busy, rule.preference if rule else 0, path.preference)
        if key in chosen and chosen[key][0] >= rank:
            continue
        configured_rate = path.params.get("sample_rate_hz")
        rate = (
            configured_rate
            if type(configured_rate) is int
            else path.sample_rate_hz or (rule.sample_rate_hz if rule else None)
        )
        reason = "Discovered by the provider"
        if path.user_marked:
            reason = "Marked as I/Q by the user"
        elif rule:
            reason = rule.reason
        chosen[key] = (
            rank,
            IqDiscoveredSource(
                kind=path.kind,
                label=" ".join(
                    "".join(char for char in path.label if char.isprintable()).split()
                ),
                path=dict(path.params),
                capabilities=path.capabilities,
                sample_rate_hz=rate,
                reason=reason,
                busy=path.busy,
            ),
        )
    return tuple(source for _, source in chosen.values())
