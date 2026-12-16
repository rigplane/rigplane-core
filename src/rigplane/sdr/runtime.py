"""SDR source construction and CLI configuration (MOR-3157).

Builds the production :class:`~rigplane.sdr.soapy_source.SoapyIqSource`
and validates the ``--sdr-*`` flags into an :class:`SdrConfig`. Shared
scope composition lives in :mod:`rigplane.sdr.scope_source`.

GPL boundary: SoapySDR loads every module library it finds at import
time, and distro builds ship GPL-licensed driver modules alongside the
BSD-licensed ``remote`` client. Before this process first imports
SoapySDR, :func:`default_source_factory` restricts the module search so
only the ``remote`` module can load when ``driver=remote`` is used:
``SOAPY_SDR_ROOT`` points at an empty directory and
``SOAPY_SDR_PLUGIN_PATH`` at the Debian ``modules0.8`` directory
holding ``libremoteSupport.so`` (``/usr/lib/<arch>/SoapySDR/``). An
existing ``SOAPY_SDR_PLUGIN_PATH`` is honoured untouched; when the
module is not found there, a warning is logged and no restriction is
applied.
"""

from __future__ import annotations

import asyncio
import glob
import logging
import math
import os
import sys
import tempfile
from collections.abc import (
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    MutableMapping,
    Sequence,
)
from dataclasses import asdict, dataclass, replace
from typing import Any
from urllib.parse import urlsplit

from rigplane.core.env_config import get_sdr_env_overrides

from .descriptors import (
    SOAPY_AGC,
    SOAPY_AGC_SETPOINT,
    SOAPY_ANTENNA,
    SOAPY_GAIN,
    IqDevicePath,
    IqDiscoveryResult,
    IqKnownPath,
    IqParameter,
    IqProviderDiscovery,
    IqSourceDescriptor,
    choose_device_paths,
)
from .protocol import IqSource
from .types import (
    IqSourceError,
    IqSourceSpec,
    SdrConfig,
    SoapySourceSpec,
    UdpIqSourceSpec,
)

__all__ = [
    "SPAN_LIMIT_RATIO",
    "apply_remote_only_env",
    "build_source",
    "default_source_factory",
    "discover_iq_sources",
    "list_iq_source_descriptors",
    "matches_soapy_device",
    "parse_iq_source_spec",
    "register_source_kind",
    "remote_only_env_updates",
    "resolve_legacy_sdr_options",
    "resolve_sdr_config",
]

logger = logging.getLogger(__name__)

#: Max display span / sample rate: the controller's per-edge guard band
#: cannot cover a wider span.
SPAN_LIMIT_RATIO = 3 / 5


def resolve_sdr_config(
    *,
    device_args: str | None = None,
    sample_rate_hz: int | None = None,
    gain: str | None = None,
    ppm: float | None = None,
    freq_offset_hz: int | None = None,
    span_hz: int | None = None,
    invert_spectrum: bool | None = None,
    settings: Sequence[str] | None = None,
) -> SdrConfig | None:
    """Validate the ``--sdr-*`` CLI values into an :class:`SdrConfig`
    (``None`` = flag not given; no device → ``None``; ``settings`` are
    repeatable ``KEY=VAL`` → ``extra_settings``). Raises
    :class:`ValueError` naming the flag for a bad value or an
    over-wide span."""
    if not device_args:
        return None

    values: dict[str, Any] = {"device_args": device_args}
    if sample_rate_hz is not None:
        values["sample_rate_hz"] = int(sample_rate_hz)
    if freq_offset_hz is not None:
        values["freq_offset_hz"] = int(freq_offset_hz)
    if span_hz is not None:
        values["span_hz"] = int(span_hz)
    if ppm is not None:
        values["ppm"] = float(ppm)
    if gain is not None and gain.strip().lower() != "auto":
        try:
            values["gain_db"] = float(gain)
        except ValueError:
            raise ValueError(
                f"--sdr-gain {gain!r} is neither a number nor 'auto'"
            ) from None
    if invert_spectrum is not None:
        values["invert_spectrum"] = invert_spectrum
    if settings:
        extra: dict[str, str] = {}
        for item in settings:
            key, sep, value = item.partition("=")
            if not sep or not key:
                raise ValueError(f"--sdr-setting {item!r} must be KEY=VAL")
            extra[key] = value
        values["extra_settings"] = extra
    config = SdrConfig.from_mapping(values)
    _validate_soapy_config(config)
    return config


def _validate_soapy_config(config: SdrConfig) -> None:
    if config.sample_rate_hz > sys.float_info.max:
        raise ValueError("sample_rate_hz: must fit in a native double")
    if config.span_hz is not None and 5 * config.span_hz > 3 * config.sample_rate_hz:
        raise ValueError(
            f"--sdr-span-hz: span {config.span_hz} Hz exceeds "
            f"{SPAN_LIMIT_RATIO} × --sdr-sample-rate "
            f"({config.sample_rate_hz} Hz); reduce the span or raise the rate"
        )


def resolve_legacy_sdr_options(
    *, scope_source: str | None = None, **flags: Any
) -> tuple[str, SoapySourceSpec | None]:
    """Resolve legacy CLI values and environment into a typed Soapy spec."""
    env = asdict(get_sdr_env_overrides())
    env_scope = env.pop("scope_source")
    env.update({name: value for name, value in flags.items() if value is not None})
    config = resolve_sdr_config(**env)
    return scope_source or env_scope or "auto", (
        SoapySourceSpec(config) if config is not None else None
    )


# ---------------------------------------------------------------------------
# GPL boundary: restrict SoapySDR to the remote module
# ---------------------------------------------------------------------------

_DEBIAN_MODULES_GLOB = "/usr/lib/*/SoapySDR/modules0.8"
_REMOTE_MODULE_LIB = "libremoteSupport.so"
_SOAPY_REMOTE_PORT = 55132


def _soapy_device_pairs(device_args: str) -> Iterator[tuple[str, str]]:
    for part in device_args.split(","):
        key, sep, value = part.partition("=")
        if sep:
            yield key.strip(), value.strip()


def uses_remote_driver(device_args: str) -> bool:
    """Whether a SoapySDR kwargs string selects ``driver=remote``."""
    return ("driver", "remote") in _soapy_device_pairs(device_args)


def _soapy_remote_endpoint(value: str) -> tuple[str, str, int] | None:
    try:
        url = urlsplit(value if "://" in value else f"tcp://{value}")
        if url.hostname and not (url.username or url.path or url.query or url.fragment):
            port = url.port
            return (
                url.scheme,
                url.hostname,
                _SOAPY_REMOTE_PORT if port is None else port,
            )
    except ValueError:
        pass
    return None


def matches_soapy_device(configured: str, discovered: str) -> bool:
    """Match configured selectors against the expanded kwargs from enumeration."""
    required = dict(_soapy_device_pairs(configured))
    observed = dict(_soapy_device_pairs(discovered))
    if (
        required.get("driver") == "remote"
        and "remote" in required
        and "remote" in observed
    ):
        endpoint = _soapy_remote_endpoint(required["remote"])
        if endpoint is not None and endpoint == _soapy_remote_endpoint(
            observed["remote"]
        ):
            required.pop("remote")
    return bool(required) and required.items() <= observed.items()


def remote_only_env_updates(
    device_args: str,
    env: Mapping[str, str],
    remote_module_dir: str | None,
    *,
    empty_root: str,
) -> dict[str, str]:
    """Pure GPL-boundary decision: the env updates restricting SoapySDR.
    Empty (no restriction) unless ``driver=remote``, no operator-set
    ``SOAPY_SDR_PLUGIN_PATH``, and the module directory was found."""
    if not uses_remote_driver(device_args):
        return {}
    if env.get("SOAPY_SDR_PLUGIN_PATH"):
        return {}
    if remote_module_dir is None:
        return {}
    return {
        "SOAPY_SDR_ROOT": empty_root,
        "SOAPY_SDR_PLUGIN_PATH": remote_module_dir,
    }


def apply_remote_only_env(
    device_args: str,
    *,
    env: MutableMapping[str, str] | None = None,
    find_dir: Callable[[], str | None] | None = None,
    create_root: Callable[[], str] | None = None,
) -> bool:
    """Apply the remote-only restriction to ``env`` (default
    ``os.environ``). Returns whether the module search is restricted
    (already restricted counts); warns and leaves ``env`` untouched when
    the module is missing. ``find_dir``/``create_root`` are injectable
    for tests."""
    if env is None:
        env = os.environ
    if not uses_remote_driver(device_args) or env.get("SOAPY_SDR_PLUGIN_PATH"):
        return bool(env.get("SOAPY_SDR_PLUGIN_PATH"))
    if find_dir is None:

        def find_dir() -> str | None:
            for d in sorted(glob.glob(_DEBIAN_MODULES_GLOB)):
                if os.path.exists(os.path.join(d, _REMOTE_MODULE_LIB)):
                    return d
            return None

    module_dir = find_dir()
    if module_dir is None:
        logger.warning(
            "SoapySDR remote module not found under %s; cannot restrict the "
            "module search, GPL-licensed SoapySDR plugins may be imported",
            _DEBIAN_MODULES_GLOB,
        )
        return False
    empty_root = (
        tempfile.mkdtemp(prefix="rigplane-soapy-root-")
        if create_root is None
        else create_root()
    )
    env["SOAPY_SDR_ROOT"] = empty_root
    env["SOAPY_SDR_PLUGIN_PATH"] = module_dir
    logger.info(
        "SoapySDR module search restricted to the remote module (%s)", module_dir
    )
    return True


def default_source_factory(config: SdrConfig) -> IqSource:
    """Build the production :class:`SoapyIqSource`; the GPL module-search
    restriction is applied before SoapySDR is first imported here."""
    apply_remote_only_env(config.device_args)
    from .soapy_source import SoapyIqSource

    try:
        return SoapyIqSource(config)
    except ImportError as exc:
        cause = exc.__cause__ or exc
        if isinstance(cause, ModuleNotFoundError) and cause.name in (
            "SoapySDR",
            "numpy",
        ):
            raise IqSourceError("binding_missing") from exc
        raise IqSourceError("native_loader_failed") from exc
    except (OSError, RuntimeError) as exc:
        raise IqSourceError("native_loader_failed") from exc


_ParseSpec = Callable[[Mapping[str, Any]], IqSourceSpec]
_Discover = Callable[[Mapping[str, object]], Awaitable[IqProviderDiscovery]]


@dataclass(frozen=True, slots=True)
class _SourceKind:
    factory: Callable[[Any], IqSource]
    descriptor: IqSourceDescriptor | None
    parse: _ParseSpec | None
    discover: _Discover | None


_SOURCE_KINDS: dict[str, _SourceKind] = {}


def register_source_kind(
    kind: str,
    factory: Callable[[Any], IqSource],
    *,
    descriptor: IqSourceDescriptor | None = None,
    parse: _ParseSpec | None = None,
    discover: _Discover | None = None,
) -> None:
    """Register a factory and optional typed parser and async metadata probe."""
    if kind in _SOURCE_KINDS:
        raise ValueError(f"IQ source kind {kind!r} is already registered")
    if descriptor is not None and kind != descriptor.kind:
        raise ValueError("IQ source kind must match the descriptor")
    if (descriptor is None) != (parse is None):
        raise ValueError("IQ source parser and descriptor must be registered together")
    _SOURCE_KINDS[kind] = _SourceKind(factory, descriptor, parse, discover)


def _get_source_kind(kind: str) -> _SourceKind:
    try:
        return _SOURCE_KINDS[kind]
    except KeyError:
        known = ", ".join(sorted(_SOURCE_KINDS))
        raise ValueError(
            f"Unknown IQ source kind {kind!r}; known kinds: {known}"
        ) from None


def build_source(spec: IqSourceSpec) -> IqSource:
    """Build an IQ source through the factory registered for ``spec.kind``."""
    return _get_source_kind(spec.kind).factory(spec)


def list_iq_source_descriptors(
    profile_protocol: str | None = None,
) -> tuple[IqSourceDescriptor, ...]:
    """List schemas eligible for the profile's declared IQ protocol."""
    return tuple(
        item.descriptor
        for item in _SOURCE_KINDS.values()
        if item.descriptor is not None and item.descriptor.is_eligible(profile_protocol)
    )


def parse_iq_source_spec(kind: str, params: Mapping[str, object]) -> IqSourceSpec:
    """Validate a saved kind and typed parameters without probing hardware."""
    entry = _get_source_kind(kind)
    if entry.parse is None or entry.descriptor is None:
        raise ValueError(f"IQ source kind {kind!r} has no typed configuration")
    if not isinstance(params, Mapping):
        raise ValueError("IQ source params must be a mapping")
    schema = {parameter.name: parameter for parameter in entry.descriptor.parameters}
    for name in params:
        if name not in schema:
            raise ValueError(f"{kind}: unknown IQ parameter {name!r}")
    values: dict[str, Any] = {}
    for name, parameter in schema.items():
        if name not in params and parameter.required:
            raise ValueError(f"{name}: required")
        value = params.get(name, parameter.default)
        parameter.validate(value)
        values[name] = value
    return entry.parse(values)


async def discover_iq_sources(
    *,
    profile_protocol: str | None = None,
    params_by_kind: Mapping[str, Mapping[str, object]] | None = None,
    extra_paths: Sequence[IqDevicePath] = (),
    known_paths: Sequence[IqKnownPath] = (),
    timeout_s: float = 3.0,
) -> IqDiscoveryResult:
    """Run eligible metadata probes concurrently under a deadline.

    Providers must yield during I/O and release probe resources on cancellation.
    """
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("timeout_s: must be finite and positive")
    params_by_kind = params_by_kind or {}

    def is_selectable(path: IqDevicePath) -> bool:
        if path.kind not in eligible:
            return False
        try:
            return parse_iq_source_spec(path.kind, path.params).kind == path.kind
        except ValueError:
            return False

    async def probe(kind: str, entry: _SourceKind) -> IqProviderDiscovery:
        if entry.discover is None:
            return IqProviderDiscovery("unknown", "not_probed")
        try:
            async with asyncio.timeout(timeout_s):
                result = await entry.discover(params_by_kind.get(kind, {}))
                paths = tuple(
                    path
                    for path in result.paths
                    if path.kind == kind and is_selectable(path)
                )
                if result.paths and not paths and result.state == "found":
                    return replace(result, state="error", paths=paths)
                return replace(result, paths=paths)
        except TimeoutError:
            return IqProviderDiscovery("unknown", "timeout")
        except Exception:  # noqa: BLE001 - isolate unhealthy providers
            logger.debug("IQ discovery failed for source kind %s", kind)
            return IqProviderDiscovery("unknown", "error")

    eligible = {
        kind: entry
        for kind, entry in _SOURCE_KINDS.items()
        if entry.descriptor is None or entry.descriptor.is_eligible(profile_protocol)
    }
    results = await asyncio.gather(
        *(probe(kind, entry) for kind, entry in eligible.items())
    )
    providers = dict(zip(eligible, results, strict=True))
    paths = [path for result in results for path in result.paths]
    paths.extend(path for path in extra_paths if is_selectable(path))
    return IqDiscoveryResult(providers, choose_device_paths(paths, known_paths))


def _udp_source_factory(spec: UdpIqSourceSpec) -> IqSource:
    from .xiegu_udp_source import XieguUdpIqSource

    return XieguUdpIqSource(spec)


def _parse_soapy(params: Mapping[str, Any]) -> SoapySourceSpec:
    config = SdrConfig.from_mapping(params)
    _validate_soapy_config(config)
    return SoapySourceSpec(config)


async def _discover_soapy(params: Mapping[str, object]) -> IqProviderDiscovery:
    from .soapy_source import discover_soapy

    return await discover_soapy(params)


register_source_kind(
    "soapy",
    lambda spec: default_source_factory(spec.config),
    descriptor=IqSourceDescriptor(
        "soapy",
        "SoapySDR",
        (
            IqParameter("device_args", "string", required=True),
            IqParameter(
                "sample_rate_hz", "integer", default=SdrConfig.sample_rate_hz, minimum=1
            ),
            SOAPY_GAIN,
            SOAPY_AGC,
            SOAPY_AGC_SETPOINT,
            SOAPY_ANTENNA,
            IqParameter("ppm", "number", default=SdrConfig.ppm),
            IqParameter("freq_offset_hz", "integer", default=SdrConfig.freq_offset_hz),
            IqParameter(
                "invert_spectrum", "boolean", default=SdrConfig.invert_spectrum
            ),
            IqParameter("span_hz", "integer", nullable=True, minimum=1),
            IqParameter("extra_settings", "string_map", nullable=True),
        ),
    ),
    parse=_parse_soapy,
    discover=_discover_soapy,
)
register_source_kind(
    "xiegu_udp",
    _udp_source_factory,
    descriptor=IqSourceDescriptor(
        "xiegu_udp",
        "Radio LAN I/Q",
        (
            IqParameter("host", "string", required=True),
            IqParameter(
                "radio_port", "integer", required=True, minimum=1, maximum=65_535
            ),
            IqParameter(
                "receive_port", "integer", required=True, minimum=0, maximum=65_535
            ),
            IqParameter("sample_rate_hz", "integer", required=True, minimum=1),
            IqParameter(
                "samples_per_datagram",
                "integer",
                required=True,
                minimum=1,
                maximum=65_507 // 4,
            ),
            IqParameter("center_offset_hz", "integer", required=True),
            IqParameter("usable_bandwidth_hz", "integer", nullable=True, minimum=1),
            IqParameter("tune_min_hz", "integer", required=True, minimum=0),
            IqParameter("tune_max_hz", "integer", required=True, maximum=2**64 - 1),
        ),
        profile_protocol="xiegu_udp",
    ),
    parse=lambda params: UdpIqSourceSpec(**params),
)
