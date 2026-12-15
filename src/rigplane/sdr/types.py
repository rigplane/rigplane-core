"""Frozen data carriers for the ``rigplane.sdr`` IQ contract (MOR-3151)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    import numpy as np

__all__ = [
    "IqBlock",
    "IqDisplaySettings",
    "IqSourceFacts",
    "IqSourceSpec",
    "IqTuning",
    "SdrConfig",
    "SoapySourceSpec",
    "UdpIqSourceSpec",
]

IqTuning = Literal["independent", "slaved"]


class IqDisplaySettings(Protocol):
    """Display fields the SDR controller reads from its configuration."""

    @property
    def span_hz(self) -> int | None: ...

    @property
    def freq_offset_hz(self) -> int: ...


@dataclass(frozen=True, slots=True)
class IqDisplayConfig:
    span_hz: int | None = None
    freq_offset_hz: int = 0
    invert_spectrum: bool = False


@dataclass(frozen=True, slots=True)
class IqRetune:
    """Provider-reported external tuning, in IQ capture coordinates."""

    center_freq_hz: int
    mode: str | None = None


IqFailureReason = Literal[
    "binding_missing",
    "native_loader_failed",
    "module_missing",
    "vendor_api_missing",
    "vendor_api_unavailable",
    "remote_connection_refused",
    "no_device",
    "device_busy",
    "stream_stalled",
    "unknown",
]

IQ_FAILURE_MESSAGES: dict[IqFailureReason, str] = {
    "binding_missing": "Install NumPy and the IQ provider’s system Python bindings for this Python version.",
    "native_loader_failed": "Check that the IQ provider and its native libraries match this installation.",
    "module_missing": "Install the required IQ provider module and check its module search path.",
    "vendor_api_missing": "Install the device manufacturer's API from its support site.",
    "vendor_api_unavailable": "Start the device manufacturer's API service and retry.",
    "remote_connection_refused": "The SoapyRemote server refused the connection. Check its address and that it is running.",
    "no_device": "Connect the IQ device and check that the provider can discover it.",
    "device_busy": "Close the other application using the IQ device or free its receive port.",
    "stream_stalled": "Check the IQ device and its connection. Waiting for IQ samples.",
    "unknown": "The IQ provider did not identify the cause. Check the device and provider service.",
}


class IqSourceError(RuntimeError):
    def __init__(self, reason: IqFailureReason) -> None:
        self.reason = reason
        super().__init__(IQ_FAILURE_MESSAGES[reason])


@dataclass(frozen=True)
class IqSourceFacts:
    """Tuning ownership and usable-window facts declared by an IQ source."""

    tuning: IqTuning = "independent"
    center_offset_hz: int = 0
    usable_bandwidth_hz: int | None = None
    dc_blank_hz: int = 1200

    def __post_init__(self) -> None:
        if type(self.dc_blank_hz) is not int or self.dc_blank_hz < 0:
            raise ValueError("dc_blank_hz: must be a non-negative integer")
        if self.tuning not in ("independent", "slaved"):
            raise ValueError(f"tuning: unknown IQ source tuning {self.tuning!r}")
        if isinstance(self.center_offset_hz, bool) or not isinstance(
            self.center_offset_hz, int
        ):
            raise ValueError("center_offset_hz: must be an integer")
        if self.tuning == "independent" and self.center_offset_hz != 0:
            raise ValueError("center_offset_hz: must be 0 when tuning is 'independent'")
        if self.usable_bandwidth_hz is not None:
            if isinstance(self.usable_bandwidth_hz, bool) or not isinstance(
                self.usable_bandwidth_hz, int
            ):
                raise ValueError("usable_bandwidth_hz: must be an integer or None")
            if self.usable_bandwidth_hz <= 0:
                raise ValueError("usable_bandwidth_hz: must be positive")


def _is_set(data: Mapping[str, Any], name: str) -> bool:
    """Whether ``name`` is present in ``data`` with a non-``None`` value."""
    return data.get(name) is not None


@dataclass(frozen=True)
class IqBlock:
    """One block of complex baseband IQ samples from an IQ source.

    Attributes:
        samples: 1-D ``numpy.complex64`` baseband samples; positive
            frequency axis = +Hz from ``center_freq_hz``.
        center_freq_hz: Center (LO) frequency the samples are baseband to.
        sample_rate_hz: Complex sample rate in Hz.
        timestamp_s: ``time.monotonic()`` capture time of the first
            sample; ordering/latency only, never wall-clock.
        overflow: Samples were dropped by the source before this block.
    """

    samples: np.ndarray
    center_freq_hz: int
    sample_rate_hz: int
    timestamp_s: float
    overflow: bool = False


@dataclass(frozen=True)
class SdrConfig:
    """How to open a SoapySDR-backed IQ source.

    Attributes:
        device_args: SoapySDR kwargs string, e.g.
            ``"driver=remote,remote=127.0.0.1,remote:driver=rtlsdr"``.
        sample_rate_hz: Complex sample rate in Hz.
        gain_db: Hardware gain in dB; ``None`` = device AGC.
        ppm: Frequency error correction in ppm.
        freq_offset_hz: IF-tap offset in Hz; ``0`` = antenna tap.
        invert_spectrum: Flip the frequency axis (conjugate the samples).
        span_hz: Display span in Hz; ``None`` = full sample rate.
        extra_settings: Driver settings (e.g. ``direct_samp=2`` for
            RTL-SDR V3 HF); stored read-only.
    """

    device_args: str
    sample_rate_hz: int = 2_400_000
    gain_db: float | None = None
    ppm: float = 0.0
    freq_offset_hz: int = 0
    invert_spectrum: bool = False
    span_hz: int | None = None
    extra_settings: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType[str, str]({})
    )

    def __post_init__(self) -> None:
        # Wrap any plain mapping so every construction path stores a
        # read-only mapping, not just from_mapping().
        if not isinstance(self.extra_settings, MappingProxyType):
            object.__setattr__(
                self, "extra_settings", MappingProxyType(dict(self.extra_settings))
            )

    def __hash__(self) -> int:
        """Hash the field values (``extra_settings`` by sorted items).

        ``MappingProxyType`` delegates ``hash()`` to its wrapped ``dict``
        (unhashable), so the frozen-dataclass default hash would raise.
        """
        return hash(
            (
                self.device_args,
                self.sample_rate_hz,
                self.gain_db,
                self.ppm,
                self.freq_offset_hz,
                self.invert_spectrum,
                self.span_hz,
                tuple(sorted(self.extra_settings.items())),
            )
        )

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> SdrConfig:
        """Build an :class:`SdrConfig` from a plain mapping (TOML/JSON table).

        Args:
            data: Mapping of field name to value; only :class:`SdrConfig`
                field names are accepted.

        Raises:
            ValueError: ``device_args`` missing, an unknown key, or a
                wrong-typed/ranged value — the message names the field.
        """
        known = {f.name for f in fields(cls)}
        for key in data:
            if key not in known:
                raise ValueError(
                    f"SdrConfig field {key!r} is unknown; "
                    f"known fields: {', '.join(sorted(known))}"
                )

        if "device_args" not in data:
            raise ValueError(
                "device_args: required (SoapySDR kwargs string, "
                "e.g. 'driver=remote,remote=127.0.0.1,remote:driver=rtlsdr')"
            )
        device_args = data["device_args"]
        if not isinstance(device_args, str):
            raise ValueError(
                f"device_args: must be a string, got {type(device_args).__name__}"
            )

        # Only keys that carry a value are validated; the rest keep defaults.
        values: dict[str, Any] = {"device_args": device_args}

        if _is_set(data, "sample_rate_hz"):
            values["sample_rate_hz"] = cls._positive_int(data, "sample_rate_hz")

        if _is_set(data, "gain_db"):
            values["gain_db"] = cls._real_number(data, "gain_db")

        if _is_set(data, "ppm"):
            values["ppm"] = cls._real_number(data, "ppm")

        if _is_set(data, "freq_offset_hz"):
            values["freq_offset_hz"] = cls._plain_int(data, "freq_offset_hz")

        if _is_set(data, "invert_spectrum"):
            value = data["invert_spectrum"]
            if not isinstance(value, bool):
                raise ValueError(
                    f"invert_spectrum: must be a bool, got {type(value).__name__}"
                )
            values["invert_spectrum"] = value

        if _is_set(data, "span_hz"):
            values["span_hz"] = cls._positive_int(data, "span_hz")

        if _is_set(data, "extra_settings"):
            value = data["extra_settings"]
            if not isinstance(value, Mapping):
                raise ValueError(
                    f"extra_settings: must be a mapping of str to str, "
                    f"got {type(value).__name__}"
                )
            for key, item in value.items():
                if not isinstance(key, str) or not isinstance(item, str):
                    raise ValueError(
                        f"extra_settings: keys and values must be strings, "
                        f"got {key!r} -> {item!r}"
                    )
            values["extra_settings"] = MappingProxyType(dict(value))

        return cls(**values)

    @staticmethod
    def _plain_int(data: Mapping[str, Any], name: str) -> int:
        """Read ``name`` as an exact ``int`` (bool rejected)."""
        value = data[name]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name}: must be an integer, got {type(value).__name__}")
        return int(value)

    @staticmethod
    def _positive_int(data: Mapping[str, Any], name: str) -> int:
        """Read ``name`` as a strictly positive ``int`` (bool rejected)."""
        value = SdrConfig._plain_int(data, name)
        if value <= 0:
            raise ValueError(f"{name}: must be positive, got {value}")
        return value

    @staticmethod
    def _real_number(data: Mapping[str, Any], name: str) -> float:
        """Read ``name`` as an ``int`` or ``float`` (bool rejected)."""
        value = data[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name}: must be a number, got {type(value).__name__}")
        return float(value)


@dataclass(frozen=True)
class SoapySourceSpec:
    """Select a SoapySDR source and its device configuration."""

    config: SdrConfig
    kind: Literal["soapy"] = "soapy"


@dataclass(frozen=True)
class UdpIqSourceSpec:
    """Wire facts for a radio-owned UDP IQ stream; host is configuration.

    ``receive_port = 0`` means "the OS picks a free port when the source
    binds"; the bound port is then reported by the source (see
    :attr:`XieguUdpIqSource.bound_receive_port`). Radio profiles keep
    requiring an explicit 1..65535 port; 0 is a programmatic/test affordance.
    """

    host: str
    radio_port: int
    receive_port: int
    sample_rate_hz: int
    samples_per_datagram: int
    center_offset_hz: int
    usable_bandwidth_hz: int | None
    tune_min_hz: int
    tune_max_hz: int
    kind: Literal["xiegu_udp"] = "xiegu_udp"

    def __post_init__(self) -> None:
        if not isinstance(self.host, str) or not self.host.strip():
            raise ValueError("host: must be a non-empty string")
        integer_fields = (
            "radio_port",
            "receive_port",
            "sample_rate_hz",
            "samples_per_datagram",
            "center_offset_hz",
            "tune_min_hz",
            "tune_max_hz",
        )
        for name in integer_fields:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{name}: must be an integer")
        if self.usable_bandwidth_hz is not None and (
            isinstance(self.usable_bandwidth_hz, bool)
            or not isinstance(self.usable_bandwidth_hz, int)
        ):
            raise ValueError("usable_bandwidth_hz: must be an integer or None")
        if not 1 <= self.radio_port <= 65_535:
            raise ValueError("radio_port: must be in 1..65535")
        if not 0 <= self.receive_port <= 65_535:
            raise ValueError("receive_port: must be in 0..65535 (0 = OS picks)")
        if self.sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz: must be positive")
        if self.samples_per_datagram <= 0:
            raise ValueError("samples_per_datagram: must be positive")
        if self.samples_per_datagram * 4 > 65_507:
            raise ValueError(
                "samples_per_datagram: samples_per_datagram * 4 must be <= 65507"
            )
        if self.tune_min_hz < 0:
            raise ValueError("tune_min_hz must be non-negative")
        if self.tune_max_hz > 2**64 - 1:
            raise ValueError("tune_max_hz must fit an unsigned 64-bit integer")
        if self.tune_min_hz >= self.tune_max_hz:
            raise ValueError("tune_min_hz must be less than tune_max_hz")
        if self.usable_bandwidth_hz is not None and (
            self.usable_bandwidth_hz <= 0
            or self.usable_bandwidth_hz > self.sample_rate_hz
        ):
            raise ValueError(
                "usable_bandwidth_hz: must be positive and no greater than sample_rate_hz"
            )


@runtime_checkable
class IqSourceSpec(Protocol):
    """Typed configuration accepted by the factory for its registered kind."""

    @property
    def kind(self) -> str: ...
