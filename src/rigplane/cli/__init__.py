"""rigplane CLI — command-line interface for Icom LAN control.

Usage:
    rigplane status [--host HOST] [--user USER] [--pass PASS]
    rigplane freq [VALUE] [--host HOST] [--user USER] [--pass PASS]
    rigplane mode [VALUE] [--host HOST] [--user USER] [--pass PASS]
    rigplane power [VALUE] [--host HOST] [--user USER] [--pass PASS]
    rigplane meter [--host HOST] [--user USER] [--pass PASS]
    rigplane audio caps [--json] [--stats]
    rigplane audio rx --out rx.wav [--seconds 10]
    rigplane audio tx --in tx.wav
    rigplane audio loopback [--seconds 10]
    rigplane att [VALUE] [--host HOST] [--user USER] [--pass PASS]
    rigplane preamp [VALUE] [--host HOST] [--user USER] [--pass PASS]
    rigplane ptt [on|off] [--for SEC] [--host HOST] [--user USER] [--pass PASS]
    rigplane antenna [--ant1 on|off] [--ant2 on|off] [--rx-ant1 on|off] [--rx-ant2 on|off]
    rigplane date [YYYY-MM-DD]
    rigplane time [HH:MM]
    rigplane levels [--nr 0-255] [--nb 0-255] [--mic-gain 0-255] [--drive-gain 0-255] [--comp-level 0-255]
    rigplane discover
"""

__all__ = [
    "INTERNAL_SOAPY_DISCOVERY_FLAG",
    "main",
    "check_ports_available",
    "probe_main",
]

import argparse
import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import errno
import ipaddress
from inspect import isawaitable
import json
import logging
from logging.handlers import RotatingFileHandler
from math import isfinite
import os
import signal
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
import time
import uuid
import wave
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from rigplane.sdr.types import IqSourceSpec
    from rigplane.web.handlers.audio import (
        ListeningPipelineFactory,
        VoiceDemodulatorFactory,
    )

logger = logging.getLogger(__name__)

from rigplane import __version__  # noqa: E402
from rigplane.audio import AudioStats  # noqa: E402
from rigplane.audio.probe import (  # noqa: E402
    AudioProbeCandidate,
    AudioProbeResult,
    AudioProbeStatus,
    build_stock_radio_lan_probe_matrix,
    expected_pcm16_rx_payload_bytes,
)
from rigplane.audio.probe_profile import (  # noqa: E402
    AudioProfileProposalError,
    propose_audio_profile_patch,
)
from rigplane.audio.probe_runner import (  # noqa: E402
    build_probe_artifact,
    dry_run_probe_results,
    run_audio_probe,
)
from rigplane.audio.route import resolve_audio_route, rigctld_wsjtx_policy  # noqa: E402
from rigplane.backends.config import (  # noqa: E402
    BackendConfig,
    LanBackendConfig,
    RigctldBackendConfig,
    SerialBackendConfig,
    YaesuCatBackendConfig,
)
from rigplane.backends.factory import create_radio  # noqa: E402
from rigplane.sdr.descriptors import INTERNAL_SOAPY_DISCOVERY_FLAG  # noqa: E402
from rigplane.core.capabilities import (  # noqa: E402
    CAP_AF_LEVEL,
    CAP_ANTENNA,
    CAP_ATTENUATOR,
    CAP_AUDIO,
    CAP_DUAL_WATCH,
    CAP_METERS,
    CAP_POWER_CONTROL,
    CAP_PREAMP,
    CAP_SCOPE,
    CAP_SYSTEM_SETTINGS,
    CAP_TUNER,
)
from rigplane.cli._diagnose import (  # noqa: E402
    add_subparser as _add_diagnose_subparser,
    run as _run_diagnose,
)
from rigplane.cli._instance_guard import (  # noqa: E402
    RESIDENT_COMMANDS,
    ResidentAlreadyRunningError,
    ResidentLock,
    acquire_resident_lock,
    guards_backend,
    radio_lock_identity,
)
from rigplane.cli._validate import (  # noqa: E402
    add_subparser as _add_validate_subparser,
    run as _run_validate,
)
from rigplane.cli._radio_validate import (  # noqa: E402
    add_subparser as _add_radio_validate_subparser,
    run as _run_radio_validate,
)
from rigplane.cli._convert import (  # noqa: E402
    add_subparser as _add_convert_subparser,
    run as _run_convert,
)
from rigplane.cli._probe import (  # noqa: E402
    add_subparser as _add_probe_subparser,
    build_probe_parser as _build_probe_parser,
    run as _run_probe,
)
from rigplane.probe.render import DEFAULT_PROBE_PROG  # noqa: E402
from rigplane.cli._models import (  # noqa: E402
    add_subparser as _add_models_subparser,
    backend_for_protocol as _backend_for_protocol,
    connect_command as _connect_command,
    match_rig as _match_rig,
    run as _run_models,
    supported_models_text as _supported_models_text,
)
from rigplane.core.exceptions import (  # noqa: E402
    CommandError,
    ConnectionError as RigplaneConnectionError,
    RadioSessionHeldError,
)
from rigplane.core.radio_protocol import (  # noqa: E402
    ManagedTxApi,
    PrivilegedTxApi,
    Radio,
    RadioIdentityStatus,
    radio_audio_ready,
    serial_identity_hold,
)
from rigplane.core.tx_safety import TxOutcome, TxOwner, TxSource  # noqa: E402
from rigplane.core.types import Mode, get_audio_capabilities  # noqa: E402
from rigplane.profiles import resolve_radio_profile  # noqa: E402
from rigplane.runtime.managed_tx_authority import (  # noqa: E402
    ATTEMPT_TIMEOUT_S,
    RETRY_DELAY_S,
    ShutdownResult,
)
from rigplane.runtime.managed_tx_effect_lane import ManagedTxActuator  # noqa: E402
from rigplane.runtime.managed_tx_state import ActuationOperation  # noqa: E402
from rigplane.runtime.managed_tx_composition import (  # noqa: E402
    ManagedTxComposition,
    ManagedTxCompositionPort,
    install_managed_tx_composition,
)
from rigplane.runtime.startup_steps import (  # noqa: E402
    startup_event_output,
    startup_step,
)

_AUDIO_FRAME_MS = 20
_PCM_SAMPLE_WIDTH_BYTES = 2

# One TX identity for the whole CLI process (MOR-1170): the supervisor matches
# a release against the owner that took the lease, so a per-request owner would
# miss its own lease and could strand the rig keyed. One `rigplane` invocation
# is one TX session, hence minted here and not in the handler. `TxSource` has
# no CLI member; the CLI is an in-process consumer of the public SDK surface.
_CLI_TX_OWNER = TxOwner(TxSource.SDK, f"cli-{uuid.uuid4().hex}")
_TX_KEY_ACCEPTED = frozenset({TxOutcome.ACCEPTED, TxOutcome.IDEMPOTENT})


def _get_env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    """Read an integer from an environment variable; exit with a clear error if non-numeric."""
    val = os.environ.get(name, "")
    if not val:
        return default
    try:
        return int(val)
    except ValueError:
        print(f"Error: ${name} must be an integer (got {val!r})", file=sys.stderr)
        sys.exit(1)


# ---------------------------------------------------------------------------
# Auto-discovery helpers
# ---------------------------------------------------------------------------

_DISCOVER_TIMEOUT = 3.0

# Sentinel: host was NOT explicitly provided by user or env var.
_HOST_NOT_SET = ""


async def _auto_discover_lan(timeout: float = _DISCOVER_TIMEOUT) -> str:
    """Run LAN discovery and return the host IP of the found radio.

    Exits with an error message if zero or multiple radios are found
    (multiple radios print a list so the user can pick).
    """
    from rigplane.discovery import discover_lan_radios

    print(f"No --host specified, scanning LAN for radios ({timeout:.0f}s)...")
    try:
        radios = await discover_lan_radios(timeout=timeout)
    except OSError as exc:
        print(
            f"Error: LAN discovery failed: {exc}\n"
            "  Network may be unavailable. Specify --host <IP> explicitly.",
            file=sys.stderr,
        )
        sys.exit(1)
    if len(radios) == 1:
        host = str(radios[0]["host"])
        print(f"  Found radio at {host}")
        return host
    if len(radios) == 0:
        print(
            "Error: no radios found on LAN.\n"
            "  Check: radio powered on? LAN remote enabled? Same subnet?\n"
            "  Or specify --host <IP> explicitly.\n"
            "  Connected by USB instead? Use --serial-port <device> (or --backend serial to scan USB ports).",
            file=sys.stderr,
        )
        sys.exit(1)
    # Multiple radios
    print(f"  Found {len(radios)} radios — please specify one with --host:")
    for i, r in enumerate(radios, 1):
        print(f"    {i}. {r['host']}")
    sys.exit(1)


async def _auto_discover_serial(*, model: str | None) -> tuple[str, int | None]:
    """Run serial discovery and return (device_path, baudrate | None).

    Exits with an error message if zero or multiple radios are found.
    """
    from rigplane.discovery import discover_serial_radios

    print("No --serial-port specified, scanning serial ports...")
    radios = await discover_serial_radios()
    if len(radios) == 1:
        r = radios[0]
        name = r.model if model is None else "radio"
        print(f"  Found {name} on {r.port} ({r.baudrate} baud)")
        return r.port, r.baudrate
    if len(radios) == 0:
        print(
            "Error: no radios found on serial ports.\n"
            "  Check: radio connected via USB? Driver installed?\n"
            "  Or specify --serial-port <PATH> explicitly.",
            file=sys.stderr,
        )
        sys.exit(1)
    # Multiple
    print(f"  Found {len(radios)} radios — please specify one with --serial-port:")
    for i, r in enumerate(radios, 1):
        name = f"{r.model} on " if model is None else ""
        print(f"    {i}. {name}{r.port} ({r.baudrate} baud)")
    sys.exit(1)


# ---------------------------------------------------------------------------
# Presets — named flag combinations for common scenarios
# ---------------------------------------------------------------------------

_PRESETS: dict[str, dict[str, object]] = {
    "hamradio": {
        "web_bridge": "auto",
        "web_rigctld": True,
    },
    "digimode": {
        "web_bridge": "auto",
        "web_rigctld": True,
        "wsjtx_compat": True,
    },
    "serial": {
        "backend": "serial",
    },
    "headless": {
        "web_rigctld": True,
    },
}


_WEB_ONLY_PRESET_KEYS: frozenset[str] = frozenset({"web_bridge", "web_rigctld"})


def _apply_preset(args: argparse.Namespace, preset_name: str) -> None:
    """Apply a preset's defaults to args. User-explicit flags are NOT overridden.

    Web-only keys (web_bridge, web_rigctld) are silently skipped for non-web commands.
    """
    if preset_name not in _PRESETS:
        avail = ", ".join(sorted(_PRESETS))
        print(
            f"Error: unknown preset {preset_name!r}. Available: {avail}",
            file=sys.stderr,
        )
        sys.exit(1)
    command = getattr(args, "command", None)
    for key, value in _PRESETS[preset_name].items():
        # Skip web-specific preset keys when not running the web command.
        if key in _WEB_ONLY_PRESET_KEYS and command != "web":
            continue
        # Only set if the user did not explicitly provide the flag.
        # argparse sets defaults, so we can't distinguish perfectly —
        # but for store_true booleans the default is False, and for
        # optional args the default is None, so this heuristic works.
        current = getattr(args, key, None)
        if current is None or current is False:
            setattr(args, key, value)


class _DeprecatedPortAction(argparse.Action):
    """Deprecated --port alias — prints a warning and stores to control_port."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        print(
            "Warning: --port is deprecated, use --control-port instead",
            file=sys.stderr,
        )
        setattr(namespace, self.dest, values)


class _DeprecatedPassAction(argparse.Action):
    """Deprecated --pass flag — warns about leakage via `ps aux` / shell history.

    Prefer $ICOM_PASS or the command's file-based replacement instead.
    """

    def __init__(
        self,
        option_strings: list[str],
        dest: str,
        replacement: str = "--pass-file PATH",
        **kwargs: Any,
    ) -> None:
        super().__init__(option_strings, dest, **kwargs)
        self.replacement = replacement

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        flag = option_string or "--pass"
        print(
            f"DeprecationWarning: {flag} exposes the password on the process "
            "command line (visible in `ps aux` and shell history). "
            f"Use $ICOM_PASS or {self.replacement} instead.",
            file=sys.stderr,
        )
        setattr(namespace, self.dest, values)


def _resolve_password(args: argparse.Namespace) -> str:
    """Resolve password with precedence: --pass (CLI) > --pass-file > $ICOM_PASS.

    --pass takes precedence when explicitly supplied (it emits a deprecation
    warning at parse time via _DeprecatedPassAction). Otherwise, read from the
    file at --pass-file if given (stripping trailing newline), else fall back
    to the $ICOM_PASS environment variable.
    """
    cli_pass = getattr(args, "password_cli", None)
    if cli_pass is not None:
        return str(cli_pass)
    pass_file = getattr(args, "pass_file", None)
    if pass_file:
        try:
            lines = Path(pass_file).read_text(encoding="utf-8").splitlines()
            return lines[0] if lines else ""
        except OSError as e:
            print(
                f"Error: cannot read --pass-file {pass_file!r}: {e}",
                file=sys.stderr,
            )
            raise SystemExit(2) from e
    return _get_env("ICOM_PASS", "")


_COMMAND_NAMES = {
    "status",
    "freq",
    "mode",
    "power",
    "meter",
    "audio",
    "ptt",
    "cw",
    "power-on",
    "power-off",
    "att",
    "preamp",
    "antenna",
    "date",
    "time",
    "dualwatch",
    "tuner",
    "levels",
    "discover",
    "serve",
    "web",
    "station",
    "proxy",
    "scope",
    "diagnose",
    "validate",
    "radio-validate",
    "convert",
    "models",
    "probe",
}

_GLOBAL_CONNECTION_OPTIONS = {
    "--host",
    "--control-port",
    "--port",
    "--user",
    "--pass",
    "--password",
    "--pass-file",
    "--timeout",
    "--backend",
    "--serial-port",
    "--serial-baud",
    "--serial-ptt-mode",
    "--rx-device",
    "--tx-device",
    "--model",
    "--radio-addr",
}


def _argv_tokens(args: Sequence[str] | None) -> list[str]:
    return list(sys.argv[1:] if args is None else args)


def _token_matches_option(token: str, options: set[str]) -> bool:
    name = token.split("=", 1)[0]
    return name in options


def _first_command_index(argv: list[str]) -> int | None:
    for index, token in enumerate(argv):
        if token in _COMMAND_NAMES:
            return index
    return None


def _has_global_connection_options_after_command(argv: list[str]) -> bool:
    command_index = _first_command_index(argv)
    if command_index is None:
        return False
    return any(
        _token_matches_option(token, _GLOBAL_CONNECTION_OPTIONS)
        for token in argv[command_index + 1 :]
    )


def _has_explicit_radio_control_port(argv: list[str]) -> bool:
    command_index = _first_command_index(argv)
    global_tokens = argv if command_index is None else argv[:command_index]
    if any(
        _token_matches_option(token, {"--control-port", "--port"})
        for token in global_tokens
    ):
        return True
    if command_index is not None and argv[command_index] == "web":
        return any(
            _token_matches_option(token, {"--radio-control-port"})
            for token in argv[command_index + 1 :]
        )
    return False


def _print_common_cli_hint(argv: list[str]) -> None:
    if "discover" in argv and "web" in argv:
        print(
            "\nHint: do not combine 'discover' and 'web'. "
            "'web' can discover the radio's IP, but the model must be named; "
            "you can also pass the radio explicitly:\n"
            "  rigplane --model IC-7610 web\n"
            "  rigplane --model IC-7610 web --radio-host 192.168.1.50 "
            "--radio-user USER --radio-pass-file /path/to/password\n",
            file=sys.stderr,
        )
        return

    if _has_global_connection_options_after_command(argv):
        print(
            "\nHint: radio connection options normally go before the command:\n"
            "  rigplane --model IC-7610 --backend lan --host 192.168.1.50 "
            "--user USER --pass-file /path/to/password web\n\n"
            "For the web UI, the more readable form is also supported:\n"
            "  rigplane --model IC-7610 web --radio-host 192.168.1.50 "
            "--radio-user USER --radio-pass-file /path/to/password\n",
            file=sys.stderr,
        )


def _looks_like_explicit_radio_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return not (address.is_loopback or address.is_unspecified)


def _resolve_deprecated_listen_host(args: argparse.Namespace) -> None:
    """Fold the deprecated subcommand --host into --listen (MOR-2954).

    web/serve/station take --listen for the listen address; their --host
    stays as a deprecated alias that warns once on stderr. --listen wins
    when both are given, regardless of order — hence separate argparse
    dests resolved here rather than one shared dest (which would be
    last-flag-wins).
    """
    command = getattr(args, "command", None)
    if command in ("web", "station"):
        primary, legacy = "web_host", "web_host_legacy"
    elif command == "serve":
        primary, legacy = "serve_host", "serve_host_legacy"
    else:
        return
    if hasattr(args, legacy):
        legacy_value = getattr(args, legacy)
        delattr(args, legacy)
        if hasattr(args, primary):
            print(
                "Warning: --host is deprecated, use --listen instead "
                "(both given; --listen wins)",
                file=sys.stderr,
            )
        else:
            print(
                "Warning: --host is deprecated, use --listen instead",
                file=sys.stderr,
            )
            setattr(args, primary, legacy_value)
    elif not hasattr(args, primary):
        setattr(args, primary, "0.0.0.0")


def _warn_web_host_ambiguity(args: argparse.Namespace) -> None:
    if getattr(args, "command", None) != "web":
        return
    if getattr(args, "host", _HOST_NOT_SET) != _HOST_NOT_SET:
        return
    web_host = getattr(args, "web_host", "")
    if not web_host or not _looks_like_explicit_radio_ip(web_host):
        return
    print(
        "Warning: 'rigplane web --host ...' sets the web server listen address, "
        "not the radio IP. If you meant the radio, use "
        "'rigplane web --radio-host ...' or 'rigplane --host ... web'.",
        file=sys.stderr,
    )


class _RigplaneArgumentParser(argparse.ArgumentParser):
    # The supertype is overloaded to support a custom ``Namespace`` subclass
    # (returning that subclass's type via a ``_N`` TypeVar); this subclass
    # only ever uses ``argparse.Namespace`` and therefore can't replicate
    # the overload set with a single signature.
    def parse_args(  # type: ignore[override]
        self,
        args: Sequence[str] | None = None,
        namespace: argparse.Namespace | None = None,
    ) -> argparse.Namespace:
        argv = _argv_tokens(args)
        try:
            parsed = super().parse_args(args, namespace)
            _validate_usb_capture_args(self, parsed)
            _validate_iq_source_args(self, parsed)
        except SystemExit as exc:
            if exc.code != 0:
                _print_common_cli_hint(argv)
            raise
        parsed._explicit_control_port = _has_explicit_radio_control_port(argv)  # noqa: SLF001
        _resolve_deprecated_listen_host(parsed)
        _apply_managed_runtime_defaults(parsed)
        _warn_web_host_ambiguity(parsed)
        return parsed


def _iq_source_arg(value: str) -> "IqSourceSpec":
    from rigplane.sdr.runtime import parse_iq_source_spec

    try:
        selection = json.loads(value)
        if not isinstance(selection, dict):
            raise ValueError("expected an object with kind and params")
        if set(selection) != {"kind", "params"}:
            raise ValueError("expected exactly kind and params")
        kind = selection["kind"]
        params = selection["params"]
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("kind must be a non-empty string")
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        return parse_iq_source_spec(kind, params)
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise argparse.ArgumentTypeError(f"invalid IQ selection: {exc}") from None


def _validate_iq_source_args(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    if getattr(args, "iq_source", None) is None:
        return
    for name in vars(args):
        if name == "scope_source" or name.startswith("sdr_"):
            flag = "--" + name.replace("_", "-")
            parser.error(f"--iq-source cannot be combined with {flag}")


def _validate_usb_capture_args(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    if (
        getattr(args, "command", None) != "audio"
        or getattr(args, "audio_command", None) != "usb-capture"
    ):
        return
    radios = []
    for value in args.radio:
        profile, separator, port = value.partition("=")
        if not separator:
            parser.error("--radio requires PROFILE=PORT")
        radios.append({"profile": profile, "serial_port": port})
    from rigplane.audio._usb_capture import _validate_session

    try:
        _validate_session("connected", None, radios)
    except ValueError as exc:
        parser.error(str(exc))
    args.radio = radios


def _apply_managed_runtime_defaults(args: argparse.Namespace) -> None:
    if getattr(args, "command", None) == "station":
        args.managed_runtime = True

    if not getattr(args, "managed_runtime", False):
        if (
            getattr(args, "command", None) == "web"
            and getattr(args, "web_rigctld", None) is None
        ):
            args.web_rigctld = True
        return

    if getattr(args, "command", None) not in {"web", "station"}:
        return

    if getattr(args, "web_host", "0.0.0.0") == "0.0.0.0":
        args.web_host = "127.0.0.1"
    if getattr(args, "web_rigctld", None) is None:
        args.web_rigctld = True


def _is_loopback_host(host: str) -> bool:
    """Whether a listener bind host is loopback (no LAN exposure)."""
    return host in ("127.0.0.1", "::1", "localhost")


def _resolve_ingress_hosts(
    args: argparse.Namespace, *, managed_runtime: bool
) -> tuple[str, str]:
    """Bind hosts for the ``rigctld`` and TCI listeners (design 9).

    Both read the ONE shared ``--ingress-host`` setting. When it is
    absent each keeps its own default: ``rigctld`` stays exactly as
    before (``127.0.0.1`` managed, else ``0.0.0.0``) and TCI stays on
    loopback. Returns ``(rigctld_host, tci_host)``.
    """
    explicit = getattr(args, "ingress_host", None)
    if explicit:
        return str(explicit), str(explicit)
    if managed_runtime:
        return "127.0.0.1", "127.0.0.1"
    return "0.0.0.0", "127.0.0.1"


def _bridge_gain_db(raw: str) -> float:
    try:
        gain = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{raw!r} is not a dB value") from None
    if not isfinite(gain):
        raise argparse.ArgumentTypeError(f"{raw!r} must be a finite dB value")
    return gain


def _ptt_hold_seconds(raw: str) -> float:
    """Parse ``--for``: a finite, positive number of seconds and nothing else.

    Zero and negatives would key the rig for a hot-switch transient or not at
    all; ``inf`` and ``nan`` would turn a bounded flag into an unbounded hold.
    There is deliberately no upper bound: the 180 s key-down watchdog belongs
    to ``TxSafetySupervisor`` and is configurable there, but does not exist at
    all on the unmanaged path a legacy serial/USB Icom, Yaesu CAT, or
    rigctld-client radio still takes (pending MOR-1219/MOR-1190) — a second
    limit invented here would imply a guarantee the CLI cannot make. What
    bounds this hold is the process, and interrupting it always unkeys.
    """
    try:
        seconds = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{raw!r} is not a number of seconds"
        ) from None
    if not isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError(
            f"{raw!r} must be a positive, finite number of seconds"
        )
    return seconds


def _finalize_ptt_args(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    """Settle the ``ptt`` argv shapes a declarative parser cannot express.

    ``ptt --for 5`` implies ``on``; a bare ``ptt`` stays an error so that a
    truncated command line can never key the rig; and ``ptt off --for 5`` is
    refused rather than quietly ignored, because ``ptt off`` is the recovery
    path for a rig some other build left transmitting and must stay immediate.
    """
    if getattr(args, "command", None) != "ptt":
        return
    if args.state == "off" and args.hold_seconds is not None:
        parser.error("--for applies to 'ptt on'; 'ptt off' unkeys immediately")
    if args.state is None:
        if args.hold_seconds is None:
            parser.error("ptt needs 'on' or 'off', or --for SEC (which implies 'on')")
        args.state = "on"


def _reject_retired_auth_option(_value: str) -> str:
    raise argparse.ArgumentTypeError(
        "Application authentication was removed; remove --auth-token and --auth-token-file."
    )


def _trusted_origin_arg(value: str) -> str:
    """argparse type for ``web --trusted-origin`` (MOR-3108 b11).

    One serialized http(s) origin only, rejected at parse time so an
    invalid configuration never reaches the server (the same rule
    ``WebConfig.__post_init__`` enforces for embedders).
    """
    from rigplane.core.host_guard import validate_trusted_origins

    try:
        validate_trusted_origins((value,))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return value


def _build_parser() -> argparse.ArgumentParser:
    p = _RigplaneArgumentParser(
        prog="rigplane",
        description="Control Icom transceivers over LAN",
        # Abbreviation matching makes the discover subparser's --serial alias
        # ambiguous against the global --serial-port/--serial-baud/
        # --serial-ptt-mode options on Python 3.11 (ArgumentError, exit 2).
        allow_abbrev=False,
        epilog=(
            "examples:\n"
            "  rigplane --model IC-7610 web                    # discover radio IP, start web UI\n"
            "  rigplane --model IC-7610 web --radio-host 192.168.1.50  # explicit radio IP\n"
            "  rigplane --model IC-7610 web --preset digimode  # bridge + rigctld + WSJT-X compat\n"
            "  rigplane --model IC-7610 web --bridge           # web UI + audio bridge\n"
            "  rigplane --model IC-7610 serve                  # rigctld server only\n"
            "  rigplane discover                               # find radios on the network\n"
            "  rigplane models                                 # list supported models and --model values\n"
            "exit codes (web, station, serve and the radio commands):\n"
            "  0  success\n"
            "  1  runtime error (connection, auth, command failure)\n"
            "  2  usage error (argument parsing)\n"
            "  3  radio session held by a live owner (a deliberate stop, not a crash)\n"
            "validate, radio-validate, convert and diagnose use their own exit codes.\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help="Show version and exit",
    )
    p.add_argument(
        "--host",
        default=_get_env("ICOM_HOST", _HOST_NOT_SET),
        help="Radio IP (default: $ICOM_HOST, or auto-discover if not set)",
    )
    p.add_argument(
        "--control-port",
        type=int,
        default=_env_int("ICOM_PORT", 50001),
        dest="control_port",
        help="Radio control port (default: $ICOM_PORT or 50001)",
    )
    p.add_argument(
        "--port",
        type=int,
        dest="control_port",
        default=argparse.SUPPRESS,
        action=_DeprecatedPortAction,
        help="Deprecated: use --control-port instead",
    )
    p.add_argument(
        "--user",
        default=_get_env("ICOM_USER", ""),
        help="Username (default: $ICOM_USER)",
    )
    p.add_argument(
        "--pass",
        dest="password_cli",
        default=None,
        action=_DeprecatedPassAction,
        help=(
            "Deprecated: exposes password in `ps aux`/shell history. "
            "Prefer $ICOM_PASS or --pass-file PATH."
        ),
    )
    p.add_argument(
        "--password",
        dest="password_cli",
        default=None,
        action=_DeprecatedPassAction,
        help=(
            "Alias for --pass. Deprecated: exposes password in process list "
            "and shell history. Prefer $ICOM_PASS or --pass-file PATH."
        ),
    )
    p.add_argument(
        "--pass-file",
        dest="pass_file",
        default=None,
        metavar="PATH",
        help="Read password from file (first line, trailing newline stripped)",
    )
    p.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        help="Connection and auto-discovery timeout in seconds (default: 5)",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Output as JSON when supported by the selected command",
    )
    p.add_argument(
        "--backend",
        choices=["lan", "serial", "yaesu-cat", "rigctld"],
        default=None,
        help=(
            "Backend type: lan, serial, yaesu-cat, or rigctld. "
            "Inferred from the model when omitted "
            "(civ: serial with --serial-port, lan with --host or when the "
            "profile has a LAN interface, else serial; "
            "yaesu_cat: yaesu-cat); without --model, "
            "inferred from --serial-port."
        ),
    )
    p.add_argument(
        "--serial-port",
        dest="serial_port",
        default=_get_env("ICOM_SERIAL_DEVICE", ""),
        metavar="PATH",
        help="Serial device path for --backend serial (default: $ICOM_SERIAL_DEVICE)",
    )
    p.add_argument(
        "--serial-baud",
        dest="serial_baud",
        type=int,
        default=_env_int("ICOM_SERIAL_BAUDRATE", 0) or None,
        metavar="BAUD",
        help="Serial baud rate (default: $ICOM_SERIAL_BAUDRATE, or 115200 for serial / 38400 for yaesu-cat)",
    )
    p.add_argument(
        "--serial-ptt-mode",
        dest="serial_ptt_mode",
        choices=["civ"],
        default=_get_env("ICOM_SERIAL_PTT_MODE", "civ").lower(),
        metavar="MODE",
        help="Serial PTT mode for --backend serial (currently supported: civ)",
    )
    p.add_argument(
        "--rx-device",
        dest="rx_device",
        default=_get_env("ICOM_USB_RX_DEVICE") or None,
        metavar="NAME",
        help="USB audio RX device name, index or stable id HOSTAPI|endpoint-id / HOSTAPI|name:device-name for --backend serial (default: $ICOM_USB_RX_DEVICE or auto)",
    )
    p.add_argument(
        "--tx-device",
        dest="tx_device",
        default=_get_env("ICOM_USB_TX_DEVICE") or None,
        metavar="NAME",
        help="USB audio TX device name, index or stable id HOSTAPI|endpoint-id / HOSTAPI|name:device-name for --backend serial (default: $ICOM_USB_TX_DEVICE or auto)",
    )
    p.add_argument(
        "--usb-capture-mode",
        dest="usb_capture_mode",
        choices=["shared", "exclusive-preferred"],
        default=_get_env("ICOM_USB_CAPTURE_MODE", "shared"),
        metavar="MODE",
        help="Windows capture mode of the radio's USB audio codec for --backend serial/yaesu-cat: shared (default; other programs can use the codec too, but Windows audio enhancements can silence radio audio) or exclusive-preferred (WASAPI exclusive, bypasses the enhancements, falls back to shared; other programs lose the codec while it runs) (default: $ICOM_USB_CAPTURE_MODE or shared)",
    )
    p.add_argument(
        "--list-audio-devices",
        dest="list_audio_devices",
        action="store_true",
        help="List available USB audio devices and exit (requires rigplane[bridge])",
    )
    p.add_argument(
        "--model",
        type=str,
        default=None,
        help="Radio model (e.g. IC-7300). Resolves settings from rigs/*.toml",
    )
    p.add_argument(
        "--radio-addr",
        type=lambda x: int(x, 0),
        default=None,
        dest="radio_addr",
        help="CI-V radio address override (hex: 0x94, or decimal: 148)",
    )
    sub = p.add_subparsers(dest="command", help="Command")

    def _add_json(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--json", action="store_true", help="Output as JSON")

    def _add_stats(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--stats",
            action="store_true",
            help="Probe runtime audio stream stats (1 second RX sample)",
        )

    def _add_webrtc_flags(sp: argparse.ArgumentParser) -> None:
        """The WebRTC answerer flags, one definition for `web` and `station`."""
        sp.add_argument(
            "--webrtc",
            dest="webrtc_enabled",
            action="store_true",
            default=False,
            help="Enable the gated WebRTC transport entrypoint (requires the [webrtc] extra)",
        )
        sp.add_argument(
            "--webrtc-include-vpn",
            dest="webrtc_include_vpn",
            action="store_true",
            default=False,
            help="Admit VPN/tunnel interfaces as WebRTC ICE host candidates (default host-only excludes them)",
        )

    # status
    status_p = sub.add_parser("status", help="Show radio status (freq, mode, meters)")
    _add_json(status_p)

    # freq
    freq_p = sub.add_parser("freq", help="Get or set frequency")
    _add_json(freq_p)
    freq_p.add_argument(
        "value",
        nargs="?",
        type=str,
        help="Frequency in Hz, kHz (with 'k'), or MHz (with 'm')",
    )

    # mode
    mode_p = sub.add_parser("mode", help="Get or set mode")
    _add_json(mode_p)
    mode_p.add_argument(
        "value",
        nargs="?",
        type=str,
        choices=[m.name for m in Mode],
        help="Mode name (USB, LSB, CW, AM, FM, etc.)",
    )

    # power
    power_p = sub.add_parser("power", help="Get or set RF power level")
    _add_json(power_p)
    power_p.add_argument(
        "value",
        nargs="?",
        type=int,
        help="Power level (0-255)",
    )

    # meter
    meter_p = sub.add_parser("meter", help="Read all meters")
    _add_json(meter_p)

    # audio
    audio_p = sub.add_parser("audio", help="Audio helper commands")
    audio_sub = audio_p.add_subparsers(dest="audio_command", help="Audio command")
    audio_sub.required = True
    audio_caps_p = audio_sub.add_parser(
        "caps",
        help="Show rigplane audio capabilities and defaults",
    )
    _add_json(audio_caps_p)
    _add_stats(audio_caps_p)

    audio_caps = get_audio_capabilities()

    def _add_audio_common_flags(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--sample-rate",
            type=int,
            default=audio_caps.default_sample_rate_hz,
            help=(
                f"PCM sample rate in Hz (default: {audio_caps.default_sample_rate_hz})"
            ),
        )
        sp.add_argument(
            "--channels",
            type=int,
            default=audio_caps.default_channels,
            help=f"PCM channels (default: {audio_caps.default_channels})",
        )
        sp.add_argument("--json", action="store_true", help="Output as JSON")
        sp.add_argument(
            "--stats",
            action="store_true",
            help="Print transfer statistics (ignored when --json is set)",
        )

    audio_rx_p = audio_sub.add_parser(
        "rx",
        help="Capture RX audio to a WAV file",
        description=(
            "Capture PCM audio from the radio and write a 16-bit PCM WAV file.\n"
            "Example: rigplane audio rx --out rx.wav --seconds 10"
        ),
    )
    _add_audio_common_flags(audio_rx_p)
    audio_rx_p.add_argument(
        "--out",
        dest="output_file",
        required=True,
        help="Output WAV file path",
    )
    audio_rx_p.add_argument(
        "--seconds",
        type=float,
        default=10.0,
        help="Capture duration in seconds (default: 10)",
    )

    audio_tx_p = audio_sub.add_parser(
        "tx",
        help="Transmit audio from a WAV file",
        description=(
            "Read a 16-bit PCM WAV file and transmit it over LAN audio.\n"
            "Example: rigplane audio tx --in tx.wav"
        ),
    )
    _add_audio_common_flags(audio_tx_p)
    audio_tx_p.add_argument(
        "--in",
        dest="input_file",
        required=True,
        help="Input WAV file path",
    )

    audio_loopback_p = audio_sub.add_parser(
        "loopback",
        help="RX->TX PCM loopback for quick audio path checks",
        description=(
            "Receive PCM audio and immediately feed it back to TX.\n"
            "Example: rigplane audio loopback --seconds 10"
        ),
    )
    _add_audio_common_flags(audio_loopback_p)
    audio_loopback_p.add_argument(
        "--seconds",
        type=float,
        default=10.0,
        help="Loopback duration in seconds (default: 10)",
    )

    audio_probe_p = audio_sub.add_parser(
        "probe",
        help="Probe safe RX-only LAN audio stream candidates",
        description=(
            "Try radio-native LAN RX audio codec/sample-rate candidates and "
            "emit a machine-readable evidence artifact. TX is intentionally "
            "out of scope for this safe probe."
        ),
    )
    audio_probe_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Emit the candidate matrix without connecting to the radio",
    )
    audio_probe_p.add_argument("--json", action="store_true", help="Output as JSON")
    audio_probe_p.add_argument(
        "--output",
        help="Write the JSON artifact to this path",
    )
    audio_probe_p.add_argument(
        "--duration",
        type=float,
        default=1.0,
        help="RX observation duration per candidate in seconds (default: 1)",
    )
    audio_probe_p.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limit candidates for smoke tests and staged hardware validation",
    )
    audio_probe_p.add_argument(
        "--candidate-cooldown",
        type=float,
        default=0.0,
        metavar="SEC",
        help=(
            "Cooldown between candidates in seconds (default: 0). "
            "Use 35 for full IC-7610-class hardware validation."
        ),
    )
    audio_probe_p.add_argument(
        "--retry-rejected",
        type=int,
        default=0,
        metavar="N",
        help="Retry conninfo-rejected candidates after cooldown (default: 0)",
    )

    audio_probe_profile_p = audio_sub.add_parser(
        "probe-profile",
        help="Propose a guarded profile [audio] patch from a probe artifact",
    )
    audio_probe_profile_p.add_argument(
        "--artifact",
        required=True,
        help="Path to a JSON artifact emitted by `rigplane audio probe`",
    )

    audio_usb_capture_p = audio_sub.add_parser(
        "usb-capture",
        help="Record Windows, macOS and Linux USB topology without opening radio devices",
    )
    audio_usb_capture_p.add_argument(
        "--radio", action="append", required=True, metavar="PROFILE=PORT"
    )
    audio_usb_capture_p.add_argument("--out", required=True, metavar="FILE")
    audio_usb_capture_p.add_argument("--no-unplug", action="store_true")

    # bridge
    audio_bridge_p = audio_sub.add_parser(
        "bridge",
        help="Bridge radio audio to a virtual audio device (e.g. RigPlane Virtual Cable)",
        description=(
            "Bidirectional PCM audio bridge between the radio and a system\n"
            "audio device. Allows WSJT-X, fldigi, JS8Call etc. to use the\n"
            "radio by selecting the virtual device as their sound card.\n\n"
            "Requires: pip install rigplane[bridge]\n"
            "Virtual device: RigPlane Virtual Cable\n\n"
            "Example: rigplane audio bridge --device 'RigPlane Virtual Cable Output'"
        ),
    )
    audio_bridge_p.add_argument(
        "--device",
        type=str,
        default=None,
        help="Audio device name (default: auto-detect RigPlane Virtual Cable/Loopback)",
    )
    audio_bridge_p.add_argument(
        "--tx-device",
        type=str,
        default=None,
        help="Separate TX capture device name (default: same as --device)",
    )
    audio_bridge_p.add_argument(
        "--rx-only",
        action="store_true",
        help="RX only (don't bridge TX from device to radio)",
    )
    audio_bridge_p.add_argument(
        "--input-gain-db",
        type=_bridge_gain_db,
        default=0.0,
        metavar="DB",
        help="Gain for device-to-radio audio in dB (default: 0.0)",
    )
    audio_bridge_p.add_argument(
        "--output-gain-db",
        type=_bridge_gain_db,
        default=0.0,
        metavar="DB",
        help="Gain for radio-to-device audio in dB (default: 0.0)",
    )
    audio_bridge_p.add_argument(
        "--list-devices",
        action="store_true",
        help="List available audio devices and exit",
    )
    audio_bridge_p.add_argument(
        "--label",
        dest="bridge_label",
        default=None,
        metavar="LABEL",
        help="Descriptive label for log messages (default: auto from radio model)",
    )
    audio_bridge_p.add_argument(
        "--max-retries",
        type=int,
        default=5,
        metavar="N",
        help="Max reconnect attempts on device loss (0=infinite, default: 5)",
    )
    audio_bridge_p.add_argument(
        "--retry-delay",
        type=float,
        default=1.0,
        metavar="SEC",
        help="Initial reconnect backoff delay in seconds (default: 1.0)",
    )

    # ptt
    ptt_p = sub.add_parser(
        "ptt",
        help="PTT control ('on' holds until interrupted; 'off' is immediate)",
    )
    ptt_p.add_argument(
        "state",
        nargs="?",
        choices=["on", "off"],
        help=(
            "'on' keys the rig and holds until Ctrl-C/SIGTERM/SIGHUP or --for "
            "expires; 'off' unkeys immediately and recovers a rig left keyed "
            "('on' is implied by --for)"
        ),
    )
    ptt_p.add_argument(
        "--for",
        dest="hold_seconds",
        type=_ptt_hold_seconds,
        default=None,
        metavar="SEC",
        help="Transmit for SEC seconds, then unkey (default: until interrupted)",
    )

    # cw
    cw_p = sub.add_parser("cw", help="Send CW text")
    cw_p.add_argument("text", type=str, help="CW text to send")

    # power-on / power-off
    sub.add_parser("power-on", help="Power on the radio")
    sub.add_parser("power-off", help="Power off the radio")

    # att
    att_p = sub.add_parser("att", help="Get or set attenuator level")
    _add_json(att_p)
    att_p.add_argument(
        "value",
        nargs="?",
        type=str,
        help="Attenuation in dB (0, 3, 6, ..., 45) or 'on'/'off'",
    )

    # preamp
    preamp_p = sub.add_parser("preamp", help="Get or set preamp level")
    _add_json(preamp_p)
    preamp_p.add_argument(
        "value",
        nargs="?",
        type=str,
        help="Preamp levels from radio profile (0, 1, 2, or 'off' if undeclared)",
    )

    # antenna
    antenna_p = sub.add_parser("antenna", help="Antenna selection control")
    antenna_p.add_argument("--ant1", choices=["on", "off"], help="Set ANT1")
    antenna_p.add_argument("--ant2", choices=["on", "off"], help="Set ANT2")
    antenna_p.add_argument(
        "--rx-ant1",
        dest="rx_ant1",
        choices=["on", "off"],
        help="Set RX antenna on ANT1",
    )
    antenna_p.add_argument(
        "--rx-ant2",
        dest="rx_ant2",
        choices=["on", "off"],
        help="Set RX antenna on ANT2",
    )

    # date
    date_p = sub.add_parser("date", help="Get or set system date (YYYY-MM-DD)")
    date_p.add_argument("date", nargs="?", help="Date to set (get if omitted)")

    # time
    time_p = sub.add_parser("time", help="Get or set system time (HH:MM)")
    time_p.add_argument("time", nargs="?", help="Time to set (get if omitted)")

    # dualwatch
    dualwatch_p = sub.add_parser("dualwatch", help="Get or set dual-watch state")
    dualwatch_p.add_argument(
        "state",
        nargs="?",
        choices=["on", "off"],
        help="Set dual watch on or off (get if omitted)",
    )

    # tuner
    tuner_p = sub.add_parser("tuner", help="Get or set antenna tuner (ATU) state")
    tuner_p.add_argument(
        "action",
        nargs="?",
        choices=["on", "off", "tune"],
        help="on=enable, off=disable, tune=start tune cycle (get if omitted)",
    )
    _add_json(tuner_p)

    # levels (M4 dsp_levels family)
    levels_p = sub.add_parser("levels", help="Get or set M4 DSP/audio levels")
    levels_p.add_argument(
        "--nr", type=int, metavar="0-255", help="Noise reduction level"
    )
    levels_p.add_argument("--nb", type=int, metavar="0-255", help="Noise blanker level")
    levels_p.add_argument(
        "--mic-gain", type=int, metavar="0-255", help="Microphone gain"
    )
    levels_p.add_argument(
        "--drive-gain", type=int, metavar="0-255", help="Drive gain / TX power adjust"
    )
    levels_p.add_argument(
        "--comp-level", type=int, metavar="0-255", help="Speech compressor level"
    )
    levels_p.add_argument(
        "--receiver",
        type=int,
        default=0,
        choices=[0, 1],
        help="Receiver (0=main, 1=sub)",
    )
    _add_json(levels_p)

    # discover
    discover_p = sub.add_parser(
        "discover", help="Discover radios on LAN and serial ports"
    )
    discover_scope = discover_p.add_mutually_exclusive_group()
    discover_scope.add_argument(
        "--serial-only",
        "--serial",
        dest="serial_only",
        action="store_true",
        default=False,
        help="Only scan serial (USB) ports; skip LAN broadcast",
    )
    discover_scope.add_argument(
        "--lan-only",
        action="store_true",
        default=False,
        help="Only scan LAN via UDP broadcast; skip serial ports",
    )
    discover_p.add_argument(
        "--timeout",
        type=float,
        default=3.0,
        metavar="SECONDS",
        help="LAN broadcast listen timeout in seconds (default: 3.0)",
    )
    discover_p.add_argument(
        "--hamlib-candidates",
        action="store_true",
        default=False,
        help="Include explicit Hamlib setup candidates in discovery output",
    )
    discover_p.add_argument(
        "--hamlib-validate",
        action="store_true",
        default=False,
        help="Run read-only rigctld validation using safe Hamlib probe commands",
    )
    discover_p.add_argument(
        "--rigctld-host",
        default="127.0.0.1",
        metavar="HOST",
        help="rigctld host for --hamlib-validate (default: 127.0.0.1)",
    )
    discover_p.add_argument(
        "--rigctld-port",
        type=int,
        default=4532,
        metavar="PORT",
        help="rigctld port for --hamlib-validate (default: 4532)",
    )
    discover_p.add_argument(
        "--hamlib-model-id",
        type=int,
        default=None,
        metavar="ID",
        help="Optional Hamlib model ID hint for read-only validation",
    )

    # serve
    serve_p = sub.add_parser("serve", help="Start rigctld-compatible TCP server")
    serve_p.add_argument(
        "--preset",
        choices=list(_PRESETS),
        default=None,
        metavar="NAME",
        help=f"Apply a named preset ({', '.join(_PRESETS)}). User flags override preset values.",
    )
    serve_p.add_argument(
        "--listen",
        dest="serve_host",
        default=argparse.SUPPRESS,
        help="Listen address (default: 0.0.0.0)",
    )
    serve_p.add_argument(
        "--host",
        dest="serve_host_legacy",
        default=argparse.SUPPRESS,
        metavar="HOST",
        help="Deprecated: use --listen instead",
    )
    serve_p.add_argument(
        "--port",
        dest="serve_port",
        type=int,
        default=4532,
        help="Server TCP port (default: 4532)",
    )
    serve_p.add_argument(
        "--read-only",
        action="store_true",
        default=False,
        help="Disallow set commands (read-only mode)",
    )
    serve_p.add_argument(
        "--max-clients",
        dest="max_clients",
        type=int,
        default=10,
        help="Maximum concurrent clients (default: 10)",
    )
    serve_p.add_argument(
        "--cache-ttl",
        dest="cache_ttl",
        type=float,
        default=0.2,
        help="Cache TTL in seconds (default: 0.2)",
    )
    serve_p.add_argument(
        "--wsjtx-compat",
        action="store_true",
        default=False,
        help="Enable WSJT-X compatibility pre-warm (auto-enable DATA mode on first client)",
    )
    serve_p.add_argument(
        "--log-level",
        dest="log_level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Logging level for the rigctld server (default: INFO)",
    )
    serve_p.add_argument(
        "--audit-log",
        dest="audit_log",
        default=None,
        metavar="PATH",
        help="Path to write JSON audit log (one line per command; default: disabled)",
    )
    serve_p.add_argument(
        "--rate-limit",
        dest="rate_limit",
        type=float,
        default=None,
        metavar="N",
        help="Max commands per second per client (default: unlimited)",
    )

    # web
    web_p = sub.add_parser("web", help="Start built-in HTTP + WebSocket web UI server")
    web_p.add_argument(
        "--preset",
        choices=list(_PRESETS),
        default=None,
        metavar="NAME",
        help=f"Apply a named preset ({', '.join(_PRESETS)}). User flags override preset values.",
    )
    web_radio = web_p.add_argument_group("radio connection")
    web_radio.add_argument(
        "--radio-host",
        dest="host",
        default=argparse.SUPPRESS,
        metavar="HOST",
        help="Radio IP/hostname for the web UI backend",
    )
    web_radio.add_argument(
        "--radio-user",
        dest="user",
        default=argparse.SUPPRESS,
        metavar="USER",
        help="Radio username for the web UI backend",
    )
    web_radio.add_argument(
        "--radio-pass-file",
        dest="pass_file",
        default=argparse.SUPPRESS,
        metavar="PATH",
        help="Read radio password from file",
    )
    web_radio.add_argument(
        "--radio-password",
        "--password",
        dest="password_cli",
        default=argparse.SUPPRESS,
        action=_DeprecatedPassAction,
        replacement="--radio-pass-file PATH",
        metavar="PASSWORD",
        help=(
            "Radio password. Deprecated: exposes password in process list "
            "and shell history. Prefer --radio-pass-file."
        ),
    )
    web_radio.add_argument(
        "--radio-control-port",
        dest="control_port",
        type=int,
        default=argparse.SUPPRESS,
        metavar="PORT",
        help="Radio control port (default: $ICOM_PORT or 50001)",
    )
    web_radio.add_argument(
        "--radio-backend",
        dest="backend",
        choices=["lan", "serial", "yaesu-cat", "rigctld"],
        default=argparse.SUPPRESS,
        metavar="TYPE",
        help="Radio backend type for the web UI backend",
    )
    web_p.add_argument(
        "--listen",
        dest="web_host",
        default=argparse.SUPPRESS,
        help="Listen address (default: 0.0.0.0)",
    )
    web_p.add_argument(
        "--host",
        dest="web_host_legacy",
        default=argparse.SUPPRESS,
        metavar="HOST",
        help="Deprecated: use --listen instead",
    )
    web_p.add_argument(
        "--managed",
        dest="managed_runtime",
        action="store_true",
        default=False,
        help="Run with managed local runtime defaults for a supervising desktop app",
    )
    web_p.add_argument(
        "--port",
        dest="web_port",
        type=int,
        default=8080,
        help="Server HTTP/WS port (default: 8080)",
    )
    web_p.add_argument(
        "--static-dir",
        dest="web_static_dir",
        default=None,
        metavar="PATH",
        help="Directory to serve static files from (default: built-in)",
    )
    web_p.add_argument(
        "--bridge",
        dest="web_bridge",
        default="auto",
        nargs="?",
        const="auto",
        metavar="DEVICE",
        help=(
            "Start audio bridge to virtual device (e.g. 'RigPlane Virtual Cable Output'). "
            "Default: auto-detect; if no loopback is found, the bridge is "
            "skipped with a warning. Pass an explicit DEVICE to fail hard "
            "when missing."
        ),
    )
    web_p.add_argument(
        "--bridge-tx-device",
        dest="web_bridge_tx_device",
        default=None,
        metavar="DEVICE",
        help="Separate TX device for bridge (e.g. 'RigPlane Virtual Cable Input'). Required for bidirectional audio.",
    )
    web_p.add_argument(
        "--bridge-rx-only",
        dest="web_bridge_rx_only",
        action="store_true",
        help="Bridge RX only (no TX from virtual device to radio)",
    )
    web_p.add_argument(
        "--bridge-input-gain-db",
        dest="web_bridge_input_gain_db",
        type=_bridge_gain_db,
        default=0.0,
        metavar="DB",
        help="Bridge gain for device-to-radio audio in dB (default: 0.0)",
    )
    web_p.add_argument(
        "--bridge-output-gain-db",
        dest="web_bridge_output_gain_db",
        type=_bridge_gain_db,
        default=0.0,
        metavar="DB",
        help="Bridge gain for radio-to-device audio in dB (default: 0.0)",
    )
    web_p.add_argument(
        "--bridge-label",
        dest="web_bridge_label",
        default=None,
        metavar="LABEL",
        help="Descriptive label for audio bridge log messages (default: auto from radio model)",
    )
    web_p.add_argument(
        "--bridge-max-retries",
        dest="web_bridge_max_retries",
        type=int,
        default=5,
        metavar="N",
        help="Bridge max reconnect attempts on device loss (0=infinite, default: 5)",
    )
    web_p.add_argument(
        "--bridge-retry-delay",
        dest="web_bridge_retry_delay",
        type=float,
        default=1.0,
        metavar="SEC",
        help="Bridge initial reconnect backoff delay in seconds (default: 1.0)",
    )
    web_p.add_argument(
        "--dx-cluster",
        dest="dx_cluster",
        default=None,
        metavar="HOST:PORT",
        help="Connect to DX cluster server (e.g. dxc.nc7j.com:7373). Feature is opt-in.",
    )
    web_p.add_argument(
        "--callsign",
        dest="callsign",
        default=None,
        metavar="CALL",
        help="Your callsign for DX cluster login (required with --dx-cluster)",
    )
    web_p.add_argument(
        "--no-rigctld",
        dest="web_rigctld",
        action="store_false",
        default=None,
        help="Disable the rigctld-compatible TCP server (enabled by default)",
    )
    web_p.add_argument(
        "--rigctld",
        dest="web_rigctld",
        action="store_true",
        help="Enable the embedded rigctld server when managed mode would disable it",
    )
    web_p.add_argument(
        "--rigctld-port",
        dest="web_rigctld_port",
        type=int,
        default=4532,
        help="rigctld TCP port (default: 4532)",
    )
    web_p.add_argument(
        "--tci",
        dest="web_tci",
        action="store_true",
        default=False,
        help="Enable the TCI server (phase control; default: off)",
    )
    web_p.add_argument(
        "--no-tci",
        dest="web_tci",
        action="store_false",
        help="Disable the TCI server",
    )
    web_p.add_argument(
        "--tci-port",
        dest="web_tci_port",
        type=int,
        default=50001,
        help="TCI TCP port (default: 50001)",
    )
    web_p.add_argument(
        "--ingress-host",
        dest="ingress_host",
        default=None,
        metavar="HOST",
        help=(
            "Bind host shared by the rigctld, TCI and TS-2000 listeners "
            "(default: loopback for TCI; rigctld keeps 127.0.0.1 managed, "
            "else 0.0.0.0, when the flag is absent)"
        ),
    )
    web_p.add_argument(
        "--wsjtx-compat",
        action="store_true",
        default=False,
        help="Enable WSJT-X compatibility pre-warm on embedded rigctld",
    )
    web_p.add_argument(
        "--log-level",
        dest="log_level",
        default=None,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Logging level for the web UI server (default: unset, ICOM_DEBUG applies)",
    )
    web_p.add_argument(
        "--auth-token",
        dest="auth_token",
        type=_reject_retired_auth_option,
        default=None,
        metavar="TOKEN",
        help=argparse.SUPPRESS,
    )
    web_p.add_argument(
        "--auth-token-file",
        dest="auth_token_file",
        type=_reject_retired_auth_option,
        default=None,
        metavar="PATH",
        help=argparse.SUPPRESS,
    )
    web_p.add_argument(
        "--tls-cert",
        dest="tls_cert",
        default="",
        metavar="PATH",
        help="Path to TLS certificate PEM file (empty = auto self-signed)",
    )
    web_p.add_argument(
        "--tls-key",
        dest="tls_key",
        default="",
        metavar="PATH",
        help="Path to TLS private key PEM file (empty = auto self-signed)",
    )
    web_p.add_argument(
        "--tls",
        dest="tls",
        action="store_true",
        default=False,
        help="Enable HTTPS with auto-generated self-signed certificate (needed for LAN TX audio)",
    )
    web_p.add_argument(
        "--no-discovery",
        dest="web_discovery",
        action="store_false",
        default=True,
        help="Disable UDP discovery responder (enabled by default on port 8470)",
    )
    _add_webrtc_flags(web_p)
    web_p.add_argument(
        "--allowed-host",
        dest="allowed_hosts",
        action="append",
        default=None,
        metavar="NAME",
        help=(
            "Admit this Host header name in addition to the local allowlist "
            "(repeatable, e.g. host.example.net)"
        ),
    )
    web_p.add_argument(
        "--trusted-origin",
        dest="trusted_origins",
        action="append",
        type=_trusted_origin_arg,
        default=None,
        metavar="ORIGIN",
        help=(
            "Admit this public http(s) Origin behind your own HTTPS reverse "
            "proxy (repeatable, serialized origin only, e.g. "
            "https://station.example)"
        ),
    )

    def _add_sdr_flags(sp: argparse.ArgumentParser) -> None:
        sdr_group = sp.add_argument_group("SDR panadapter scope")
        sdr_group.add_argument(
            "--iq-source",
            type=_iq_source_arg,
            default=None,
            metavar="JSON",
            help="Typed IQ selection: an object with kind and params; "
            "cannot be combined with --scope-source or --sdr-*",
        )
        sdr_group.add_argument(
            "--scope-source",
            choices=["auto", "hardware", "sdr", "audio_fft"],
            default=argparse.SUPPRESS,
            metavar="SOURCE",
            help="Scope source for /api/v1/scope (default: auto = SDR when "
            "--sdr-device given, else hardware, else audio FFT)",
        )
        sdr_group.add_argument(
            "--sdr-device",
            default=argparse.SUPPRESS,
            metavar="ARGS",
            help="SoapySDR device args, e.g. driver=remote,remote=127.0.0.1",
        )
        sdr_group.add_argument(
            "--sdr-sample-rate",
            type=int,
            default=argparse.SUPPRESS,
            metavar="HZ",
            help="SDR complex sample rate in Hz (default: 2.4 Msps)",
        )
        sdr_group.add_argument(
            "--sdr-gain",
            default=argparse.SUPPRESS,
            metavar="DB|auto",
            help="SDR hardware gain in dB or auto (default: auto)",
        )
        sdr_group.add_argument(
            "--sdr-span-hz",
            type=int,
            default=argparse.SUPPRESS,
            metavar="HZ",
            help="SDR display span in Hz (default: rate/4; must be <= 0.6 x rate)",
        )
        sdr_group.add_argument(
            "--sdr-ppm",
            type=float,
            default=argparse.SUPPRESS,
            metavar="PPM",
            help="SDR frequency error correction in ppm",
        )
        sdr_group.add_argument(
            "--sdr-offset-hz",
            type=int,
            default=argparse.SUPPRESS,
            metavar="HZ",
            help="Shift the SDR tuning to VFO + HZ (default 0 = antenna tap; "
            "not a working IF-tap setting yet)",
        )
        sdr_group.add_argument(
            "--sdr-invert",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Flip the SDR frequency axis (IF taps are not supported yet)",
        )
        sdr_group.add_argument(
            "--sdr-setting",
            action="append",
            default=argparse.SUPPRESS,
            metavar="KEY=VAL",
            help="SoapySDR driver setting, repeatable (e.g. direct_samp=2)",
        )

    _add_sdr_flags(web_p)

    station_p = sub.add_parser(
        "station",
        help="Start managed local station runtime (loopback web server)",
    )
    station_p.add_argument(
        "--listen",
        dest="web_host",
        default=argparse.SUPPRESS,
        help="Listen address (managed default: 127.0.0.1)",
    )
    station_p.add_argument(
        "--host",
        dest="web_host_legacy",
        default=argparse.SUPPRESS,
        metavar="HOST",
        help="Deprecated: use --listen instead",
    )
    station_p.add_argument(
        "--port",
        dest="web_port",
        type=int,
        default=8080,
        help="Server HTTP/WS port (default: 8080; use 0 for dynamic)",
    )
    station_p.add_argument(
        "--static-dir",
        dest="web_static_dir",
        default=None,
        metavar="PATH",
        help="Directory to serve static files from (default: built-in)",
    )
    station_p.add_argument(
        "--rigctld",
        dest="web_rigctld",
        action="store_true",
        default=None,
        help="Enable the embedded rigctld-compatible TCP server",
    )
    station_p.add_argument(
        "--rigctld-port",
        dest="web_rigctld_port",
        type=int,
        default=4532,
        help="rigctld TCP port (default: 4532)",
    )
    station_p.add_argument(
        "--tci",
        dest="web_tci",
        action="store_true",
        default=False,
        help="Enable the TCI server (phase control; default: off)",
    )
    station_p.add_argument(
        "--no-tci",
        dest="web_tci",
        action="store_false",
        help="Disable the TCI server",
    )
    station_p.add_argument(
        "--tci-port",
        dest="web_tci_port",
        type=int,
        default=50001,
        help="TCI TCP port (default: 50001)",
    )
    station_p.add_argument(
        "--ingress-host",
        dest="ingress_host",
        default=None,
        metavar="HOST",
        help=(
            "Bind host shared by the rigctld, TCI and TS-2000 listeners "
            "(default: loopback for TCI; rigctld keeps 127.0.0.1 managed, "
            "else 0.0.0.0, when the flag is absent)"
        ),
    )
    station_p.add_argument(
        "--auth-token",
        dest="auth_token",
        type=_reject_retired_auth_option,
        default=None,
        metavar="TOKEN",
        help=argparse.SUPPRESS,
    )
    station_p.add_argument(
        "--auth-token-file",
        dest="auth_token_file",
        type=_reject_retired_auth_option,
        default=None,
        metavar="PATH",
        help=argparse.SUPPRESS,
    )
    station_p.add_argument(
        "--no-discovery",
        dest="web_discovery",
        action="store_false",
        default=True,
        help="Disable UDP discovery responder (enabled by default on port 8470)",
    )
    _add_webrtc_flags(station_p)
    _add_sdr_flags(station_p)
    station_p.set_defaults(
        managed_runtime=True,
        web_bridge=None,
        web_bridge_tx_device=None,
        web_bridge_rx_only=False,
        web_bridge_label=None,
        web_bridge_max_retries=5,
        web_bridge_retry_delay=1.0,
        dx_cluster=None,
        callsign=None,
        wsjtx_compat=False,
        tls=False,
        tls_cert="",
        tls_key="",
    )

    # proxy
    proxy_p = sub.add_parser(
        "proxy", help="Transparent UDP relay for remote access via VPN"
    )
    proxy_p.add_argument(
        "--radio",
        required=True,
        help="Radio IP address (e.g. 192.168.1.50)",
    )
    proxy_p.add_argument(
        "--listen",
        default="0.0.0.0",
        help="Listen address (default: 0.0.0.0)",
    )
    proxy_p.add_argument(
        "--port",
        type=int,
        default=50001,
        help="Base port (default: 50001, uses +0/+1/+2)",
    )

    # scope
    scope_p = sub.add_parser("scope", help="Capture scope/waterfall and render image")
    scope_p.add_argument(
        "--output",
        "-o",
        default="scope.png",
        help="Output file path (default: scope.png)",
    )
    scope_p.add_argument(
        "--frames",
        "-n",
        type=int,
        default=50,
        help="Number of frames to capture for waterfall (default: 50)",
    )
    scope_p.add_argument(
        "--theme",
        choices=["classic", "grayscale"],
        default="classic",
        help="Color theme (default: classic)",
    )
    scope_p.add_argument(
        "--spectrum-only",
        action="store_true",
        help="Capture 1 frame and render spectrum only",
    )
    scope_p.add_argument(
        "--width",
        type=int,
        default=800,
        help="Image width in pixels (default: 800)",
    )
    scope_p.add_argument(
        "--json",
        action="store_true",
        help="Output raw frame data as JSON instead of image",
    )
    scope_p.add_argument(
        "--capture-timeout",
        type=float,
        default=None,
        help="Capture timeout in seconds (default: 10 for spectrum-only, 15 for waterfall)",
    )

    # diagnose — build (and optionally upload) a diagnostic report bundle
    _add_diagnose_subparser(sub)

    # validate — run the real-radio validation matrix (dry-run by default)
    _add_validate_subparser(sub)

    # radio-validate — profile-driven entrypoint; thin wrapper over validate
    _add_radio_validate_subparser(sub)

    # convert — bootstrap a draft TOML from Hamlib dump_caps + cross-check
    _add_convert_subparser(sub)

    # models — list supported radio profiles and exact --model values
    _add_models_subparser(sub)

    # probe — record how your radio answers, into one file you can send to us
    _add_probe_subparser(sub)

    for cat_parser in (web_p, station_p):
        cat_parser.add_argument(
            "--ts2000",
            action="store_true",
            default=False,
            help="Enable the receive-only TS-2000 TCP facade",
        )
        cat_parser.add_argument(
            "--ts2000-port",
            type=int,
            default=4533,
            help="TS-2000 TCP port (default: 4533)",
        )
    return p


def _parse_frequency(value: str) -> int:
    """Parse frequency from string with optional k/m suffix."""
    orig = value
    value = value.strip().lower()
    try:
        if value.endswith("m") or value.endswith("mhz"):
            num = value.rstrip("mhz").strip()
            return int(float(num) * 1_000_000)
        elif value.endswith("k") or value.endswith("khz"):
            num = value.rstrip("khz").strip()
            return int(float(num) * 1_000)
        else:
            return int(float(value))
    except (ValueError, ArithmeticError):
        raise ValueError(
            f"invalid frequency {orig!r} — use Hz (14074000), kHz (14074k), or MHz (14.074m)"
        )


def _rigs_dir() -> Path:
    """Return the path to the rigs/ directory shipped with the package."""
    # Installed layout: rigplane/rigs/ next to the package directory
    # (this file is rigplane/cli/__init__.py, so go up TWO levels to rigplane/)
    pkg_rigs = Path(__file__).resolve().parent.parent / "rigs"
    if pkg_rigs.is_dir():
        return pkg_rigs
    # Development layout: repo_root/rigs/
    # (parents[3] from src/rigplane/cli/__init__.py = repo root)
    return Path(__file__).resolve().parents[3] / "rigs"


def _resolve_model(
    args: argparse.Namespace,
) -> tuple[int | None, str | None, int | None, str | None, bool]:
    """Resolve radio_addr and model name from --model / --radio-addr flags.

    Returns:
        (radio_addr, model_name, default_baud, protocol_type, has_lan) — all
        but ``has_lan`` may be None; ``has_lan`` is False without a model.
    """
    from rigplane.rig_loader import discover_available_rigs

    model_name: str | None = getattr(args, "model", None)
    radio_addr: int | None = getattr(args, "radio_addr", None)

    if model_name is None:
        return radio_addr, None, None, None, False

    rigs = discover_available_rigs(_rigs_dir())

    matched = _match_rig(rigs, model_name)

    if matched is None:
        available = _supported_models_text(rigs)
        raise ValueError(
            f"Unknown model {model_name!r}. Available: {available}. "
            "Run `rigplane models` for the list with the exact values."
        )

    # --radio-addr overrides profile civ_addr
    if radio_addr is None:
        radio_addr = matched.civ_addr

    return (
        radio_addr,
        matched.model,
        matched.default_baud,
        getattr(matched, "protocol_type", None),
        matched.has_lan,
    )


def _find_port_pid(port: int) -> str | None:
    """Return PID string using *port*, or None if not determinable."""
    try:
        import subprocess

        result = subprocess.run(
            ["lsof", "-ti", f":{port}"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        pid = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
        return pid if pid else None
    except Exception:
        return None


def check_ports_available(bindings: list[tuple[str, int]]) -> None:
    """Check that each (host, port) binding can be bound; raise RuntimeError if not.

    Args:
        bindings: List of (host, port) pairs to probe. The probed host MUST
            match the host the real listener will bind to — on some
            platforms a wildcard ("0.0.0.0") probe with SO_REUSEADDR can
            false-negative (bind succeeds) against an orphan already bound
            to a specific interface such as "127.0.0.1", and vice versa
            (MOR-1437 review, measured on macOS). When a listener's real
            bind host can vary by mode, probe every host it could use — a
            hit on any one aborts.

    Raises:
        RuntimeError: If any binding is already in use, with PID info when
            available.
    """
    import socket as _sock

    for host, port in bindings:
        with _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM) as s:
            # Allow binding even if port is in TIME_WAIT from a recent shutdown.
            # Only fail if another process is actively listening.
            s.setsockopt(_sock.SOL_SOCKET, _sock.SO_REUSEADDR, 1)
            if hasattr(_sock, "SO_REUSEPORT"):
                s.setsockopt(_sock.SOL_SOCKET, _sock.SO_REUSEPORT, 1)
            try:
                s.bind((host, port))
            except OSError:
                pid = _find_port_pid(port)
                pid_info = f" (PID {pid})" if pid else ""
                host_label = host or "0.0.0.0"
                raise RuntimeError(
                    f"Port {port} already in use{pid_info} (bind host {host_label}). "
                    f"Run `lsof -i :{port}` to find the process holding it."
                )


async def _build_backend_config(
    args: argparse.Namespace,
) -> (
    LanBackendConfig
    | SerialBackendConfig
    | YaesuCatBackendConfig
    | RigctldBackendConfig
):
    """Build typed backend config from parsed CLI args.

    Runs auto-discovery when host / serial-port is not provided.
    Infers backend type from the model's protocol when --backend is not set.
    """
    radio_addr, model_name, model_default_baud, protocol_type, has_lan = _resolve_model(
        args
    )

    # Infer backend from context when not explicitly set.
    backend = getattr(args, "backend", None)
    serial_port = getattr(args, "serial_port", "")
    if backend is None:
        if model_name is None:
            backend = "serial" if serial_port else "lan"
        else:
            given_host = getattr(args, "host", _HOST_NOT_SET)
            inferred = _backend_for_protocol(
                protocol_type,
                serial_port=bool(serial_port),
                host=bool(given_host) and given_host != _HOST_NOT_SET,
                has_lan=has_lan,
            )
            if inferred is None:
                raise ValueError(
                    f"Model {model_name!r} uses protocol {protocol_type!r}, "
                    "which no backend supports"
                )
            backend = inferred

    if model_name is None and backend in ("lan", "serial"):
        try:
            resolve_radio_profile(radio_addr=radio_addr)
        except ValueError:
            from rigplane.rig_loader import discover_available_rigs

            supported = _supported_models_text(discover_available_rigs(_rigs_dir()))
            raise ValueError(
                "Specify the radio model with --model. "
                f"Supported: {supported}. "
                "Run `rigplane discover` to see the radios connected now."
            ) from None

    if backend == "yaesu-cat":
        host = getattr(args, "host", _HOST_NOT_SET)
        if host and host != _HOST_NOT_SET:
            print(
                "Warning: --host is ignored when --backend yaesu-cat is used.",
                file=sys.stderr,
            )
        device = serial_port
        if not device:
            device, discovered_baud = await _auto_discover_serial(model=model_name)
            if discovered_baud and not getattr(args, "serial_baud", None):
                args.serial_baud = discovered_baud
        return YaesuCatBackendConfig(
            device=device,
            baudrate=getattr(args, "serial_baud", None) or 38400,
            model=model_name,
            rx_device=getattr(args, "rx_device", None) or None,
            tx_device=getattr(args, "tx_device", None) or None,
            capture_mode=getattr(args, "usb_capture_mode", "shared"),
        )
    if backend == "rigctld":
        if serial_port:
            print(
                "Warning: --serial-port is ignored when --backend rigctld is used.",
                file=sys.stderr,
            )
        host = getattr(args, "host", _HOST_NOT_SET)
        if not host or host == _HOST_NOT_SET:
            raise ValueError("rigctld backend requires --host.")
        explicit_port = bool(getattr(args, "_explicit_control_port", False))
        env_port = bool(_get_env("ICOM_PORT", ""))
        port = args.control_port if explicit_port or env_port else 4532
        return RigctldBackendConfig(
            host=host,
            port=port,
            timeout=args.timeout,
            model=model_name,
        )
    if backend == "serial":
        host = getattr(args, "host", _HOST_NOT_SET)
        if host and host != _HOST_NOT_SET:
            print(
                "Warning: --host is ignored when --backend serial is used.",
                file=sys.stderr,
            )
        device = serial_port
        if not device:
            device, discovered_baud = await _auto_discover_serial(model=model_name)
            if discovered_baud and not getattr(args, "serial_baud", None):
                args.serial_baud = discovered_baud
        return SerialBackendConfig(
            device=device,
            baudrate=getattr(args, "serial_baud", None) or model_default_baud or 115200,
            timeout=args.timeout,
            radio_addr=radio_addr,
            model=model_name,
            rx_device=getattr(args, "rx_device", None) or None,
            tx_device=getattr(args, "tx_device", None) or None,
            capture_mode=getattr(args, "usb_capture_mode", "shared"),
            ptt_mode=getattr(args, "serial_ptt_mode", "civ"),
        )
    # LAN backend — auto-discover if host not set.
    if serial_port:
        print(
            "Warning: --serial-port is ignored when --backend lan is used.",
            file=sys.stderr,
        )
    host = getattr(args, "host", _HOST_NOT_SET)
    if not host or host == _HOST_NOT_SET:
        host = await _auto_discover_lan(timeout=args.timeout)
    return LanBackendConfig(
        host=host,
        port=args.control_port,
        username=args.user,
        password=_resolve_password(args),
        timeout=args.timeout,
        radio_addr=radio_addr,
        model=model_name,
    )


async def _cmd_list_audio_devices(args: argparse.Namespace) -> int:
    """List available USB audio devices."""
    try:
        import sounddevice as _sd  # noqa: F401
    except ImportError:
        print(
            "Error: --list-audio-devices requires the sounddevice package.\n"
            "  Install with: pip install rigplane[bridge]",
            file=sys.stderr,
        )
        return 1
    from rigplane.audio.usb_driver import list_usb_audio_devices

    devices = list_usb_audio_devices(_sd)
    if getattr(args, "json", False):
        print(
            json.dumps(
                [
                    {
                        "index": d.index,
                        "name": d.name,
                        "input_channels": d.input_channels,
                        "output_channels": d.output_channels,
                        "default_samplerate": d.default_samplerate,
                        "is_default_input": d.is_default_input,
                        "is_default_output": d.is_default_output,
                        "platform_uid": d.platform_uid,
                    }
                    for d in devices
                ]
            )
        )
    else:
        if not devices:
            print("No audio devices found.")
        else:
            print(f"{len(devices)} audio device(s):")
            for d in devices:
                tags: list[str] = []
                if d.is_default_input:
                    tags.append("default-in")
                if d.is_default_output:
                    tags.append("default-out")
                tag_str = f"  [{', '.join(tags)}]" if tags else ""
                print(
                    f"  [{d.index}] {d.name}"
                    f"  (in={d.input_channels}, out={d.output_channels}){tag_str}"
                )
    return 0


# MOR-2875: _ShutdownBackstop's bound on a `web`/`station` shutdown after its
# first SIGTERM/SIGINT is _first_signal_shutdown_bound_s(): the timed waits of
# the shutdown's steps plus a margin.
_MANAGED_TX_SHUTDOWN_DRAIN_S: float = ATTEMPT_TIMEOUT_S
_MANAGED_TX_SHUTDOWN_LINK_TRY_S: float = 1.0
_MANAGED_TX_SHUTDOWN_SETTLE_S: float = ATTEMPT_TIMEOUT_S + RETRY_DELAY_S
_MANAGED_TX_SHUTDOWN_S: float = (
    _MANAGED_TX_SHUTDOWN_DRAIN_S
    + _MANAGED_TX_SHUTDOWN_LINK_TRY_S
    + _MANAGED_TX_SHUTDOWN_SETTLE_S
)
_SHUTDOWN_MARGIN_S: float = 2.0
_SHUTDOWN_FORCED_EXIT_GRACE_S: float = 3.0


def _first_signal_shutdown_bound_s() -> float:
    from rigplane.backends._icom_serial_base import _IcomSerialRadioBase
    from rigplane.rigctld.server import STOP_TIMEOUT_S as RIGCTLD_STOP_TIMEOUT_S
    from rigplane.web.web_startup import WEB_STOP_TIMEOUT_S

    # radio.__aexit__: the serial Icom disconnect's watchdog teardown.
    radio_exit_s: float = _IcomSerialRadioBase._SERIAL_CIV_WATCHDOG_TEARDOWN_TIMEOUT_S
    return (
        WEB_STOP_TIMEOUT_S
        + RIGCTLD_STOP_TIMEOUT_S
        + _MANAGED_TX_SHUTDOWN_S
        + radio_exit_s
        + _SHUTDOWN_MARGIN_S
    )


def _describe_pending_task(task: asyncio.Task[Any]) -> str:
    """A pending task's name and the await chain it is suspended in."""
    frames: list[str] = []
    awaited: Any = task.get_coro()
    while (frame := getattr(awaited, "cr_frame", None)) is not None:
        code = frame.f_code
        frames.append(
            f"{Path(code.co_filename).name}:{frame.f_lineno} {code.co_qualname}"
        )
        awaited = getattr(awaited, "cr_await", None)
    return f"{task.get_name()}: {' -> '.join(frames)}"


class _ShutdownBackstop:
    """End a `web`/`station` shutdown that overruns its bound (MOR-2875).

    ``arm`` (the first SIGTERM/SIGINT) starts the clock. At the bound, if the
    shutdown task is still running, every pending task but the backstop's
    own is logged by name and await chain, and the shutdown task is
    cancelled; if it is still running a grace period later, the process
    exits. Neither step is taken while a task passed to ``protect`` is
    running inside its own bound. ``disarm`` stops the clock.
    """

    def __init__(self, shutdown_task: asyncio.Task[Any], bound_s: float) -> None:
        self._shutdown_task = shutdown_task
        self._bound_s = bound_s
        self._releases: list[tuple[asyncio.Future[Any], str, float]] = []
        self._clock: asyncio.Task[None] | None = None
        self._on_first_signal: Callable[[], asyncio.Task[None]] | None = None

    def set_first_signal_release(
        self, release: Callable[[], asyncio.Task[None]]
    ) -> None:
        self._on_first_signal = release

    def arm(self) -> None:
        if self._clock is None:
            try:
                if self._on_first_signal is not None:
                    self._on_first_signal()
            except Exception:
                logger.exception("could not start managed TX shutdown on first signal")
            self._clock = asyncio.get_running_loop().create_task(
                self._enforce(), name="shutdown-backstop"
            )

    def disarm(self) -> None:
        if self._clock is not None:
            self._clock.cancel()

    def protect(self, release: asyncio.Future[Any], what: str, bound_s: float) -> None:
        deadline = asyncio.get_running_loop().time() + bound_s
        self._releases.append((release, what, deadline))

    async def wait_for_releases(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            now = loop.time()
            live = [(r, w, d) for r, w, d in self._releases if not r.done() and d > now]
            if not live:
                return
            deadline = max(d for _r, _w, d in live)
            logger.warning(
                "shutdown bound: letting %s finish, up to %.1fs",
                ", ".join(w for _r, w, _d in live),
                deadline - now,
            )
            await asyncio.wait([r for r, _w, _d in live], timeout=deadline - now)

    async def _enforce(self) -> None:
        await asyncio.sleep(self._bound_s)
        await self.wait_for_releases()
        if self._shutdown_task.done():
            return
        me = asyncio.current_task()
        logger.error(
            "shutdown still running %.1fs after the first signal; cancelling it."
            " Pending tasks:\n%s",
            self._bound_s,
            "\n".join(
                _describe_pending_task(task)
                for task in asyncio.all_tasks()
                if task is not me
            ),
        )
        self._shutdown_task.cancel()
        await asyncio.sleep(_SHUTDOWN_FORCED_EXIT_GRACE_S)
        await self.wait_for_releases()
        if self._shutdown_task.done():
            return
        logger.error(
            "shutdown still running %.1fs after it was cancelled; forced exit",
            _SHUTDOWN_FORCED_EXIT_GRACE_S,
        )
        # No stdio flush here: _enforce runs on the event-loop thread, and a
        # flush can block forever (full pipe with a stalled reader, or another
        # thread holding the BufferedWriter lock), keeping the backstop from
        # exiting (MOR-2875) and making later-signal escapes unreachable.
        os._exit(130)


def _unconfirmed_unkey(
    composition: ManagedTxCompositionPort, session: str | None
) -> str:
    """The session, provider generation and release attempt a managed-TX
    shutdown left unconfirmed, for its ERROR line (MOR-2875)."""
    projection = composition.authority.snapshot_nowait()
    effect = projection.state.pending_effect
    last = projection.state.last_actuation
    generation = projection.provider_generation
    if effect is not None:
        generation = effect.token.provider_generation
        attempt = f"attempt {effect.token.attempt_id} {effect.operation} unanswered"
    elif last is not None and last.operation is ActuationOperation.FORCE_RECEIVE:
        attempt = f"attempt {last.attempt_id} {last.operation} {last.result}"
    else:
        attempt = "no release attempt"
    error = projection.state.last_error
    return (
        f"session {session or 'none'}, provider generation {generation}, {attempt}"
        + ("" if error is None else f" ({error})")
    )


async def _shutdown_managed_tx_composition(
    composition: ManagedTxCompositionPort,
) -> bool:
    """Shut managed TX down; whether it ended with no release of ours owed.

    A link that is back before the drain deadline is released, unless the
    backend's own open try is still stuck at that moment (a serial port open
    has its own 5 s limit and is not interrupted): when the drain expires
    with our release still owed, the composition tries the link now and the
    shutdown gets one more bounded link-try window before it is terminated
    as before. A link that returns inside that window is best effort. Worst
    case the drain runs 4.0 s before termination; the settle window after it
    is unchanged.
    """
    session = composition.authority.snapshot_nowait().state.intent.owner_token
    termination = asyncio.Event()
    shutdown = asyncio.create_task(composition.shutdown(termination))
    waited_s = _MANAGED_TX_SHUTDOWN_DRAIN_S
    try:
        result = await asyncio.wait_for(
            asyncio.shield(shutdown), timeout=_MANAGED_TX_SHUTDOWN_DRAIN_S
        )
    except TimeoutError:
        # The drain expired with the shutdown still running. When our release
        # is still owed, the link may have returned after the last restore
        # try, so try the link now and wait out one bounded link-try window
        # before terminating as before. Nothing owed: terminate at once, no
        # extra wait. The retry runs as its own task and is awaited shielded,
        # so the window bounds the wait, not the retry: on expiry the wait
        # ends at once and a still-running retry is cancelled after the block.
        if composition.release_required:
            waited_s += _MANAGED_TX_SHUTDOWN_LINK_TRY_S
            retry = asyncio.create_task(composition.retry_release_link_now())
            try:
                async with asyncio.timeout(_MANAGED_TX_SHUTDOWN_LINK_TRY_S):
                    await asyncio.shield(retry)
                    result = await asyncio.shield(shutdown)
            except TimeoutError:
                pass
            except Exception as exc:
                logger.debug("managed TX shutdown: link retry failed: %r", exc)
            finally:
                if not retry.done():
                    retry.cancel()
        termination.set()
        try:
            result = await asyncio.wait_for(
                asyncio.shield(shutdown), timeout=_MANAGED_TX_SHUTDOWN_SETTLE_S
            )
        except TimeoutError:
            logger.error(
                "managed TX shutdown: unkey not confirmed, the rig may still be"
                " keyed: %s; still running %.1fs after it was terminated",
                _unconfirmed_unkey(composition, session),
                _MANAGED_TX_SHUTDOWN_SETTLE_S,
            )
            composition.authority.note_unconfirmed_retirement()
            return False
    if result is ShutdownResult.TERMINATED:
        logger.error(
            "managed TX shutdown: unkey not confirmed within %.1fs, the rig may"
            " still be keyed: %s",
            waited_s,
            _unconfirmed_unkey(composition, session),
        )
        # For the open pages and the support report; the server still runs.
        composition.authority.note_unconfirmed_retirement()
    return result is ShutdownResult.DRAINED


class _ManagedTxRadioSession:
    def __init__(
        self,
        radio: Any,
        composition: ManagedTxCompositionPort,
        backstop: _ShutdownBackstop | None = None,
        on_clean_exit: Callable[[], None] | None = None,
    ) -> None:
        self._on_clean_exit = on_clean_exit
        self._radio = radio
        self._composition = composition
        self._backstop = backstop
        self._shutdown_task: asyncio.Task[bool] | None = None
        if backstop is not None:
            backstop.set_first_signal_release(self.begin_shutdown)

    async def __aenter__(self) -> Any:
        try:
            entered = await self._radio.__aenter__()
        except RigplaneConnectionError as exc:
            # MOR-2876: a serial port that cannot be opened (pyserial's
            # SerialException is an OSError) does not end web/station, and
            # neither does an open that times out (TimeoutError is an OSError
            # on Python 3.11+): the backend's watchdog retries the port from
            # its next tick. No transport is marked ready here.
            recover = getattr(self._radio, "start_reconnect_recovery", None)
            if not isinstance(exc.__cause__, OSError) or not callable(recover):
                raise
            recover()
            return self._radio
        if not bool(
            getattr(entered, "managed_tx_transport_lifecycle_owned", False)
        ) or (
            self._composition.command_path_identity is None
            and bool(getattr(entered, "connected", False))
        ):
            await self._composition.transport_ready(entered)
        return entered

    def begin_shutdown(self) -> asyncio.Task[bool]:
        task = self._shutdown_task
        if task is None:
            self._composition.authority.close_ingress_for_shutdown()
            task = asyncio.create_task(
                _shutdown_managed_tx_composition(self._composition)
            )
            self._shutdown_task = task
            if self._backstop is not None:
                self._backstop.protect(
                    task, "managed TX shutdown", _MANAGED_TX_SHUTDOWN_S
                )
        return task

    async def shutdown(self) -> bool:
        return await asyncio.shield(self.begin_shutdown())

    async def __aexit__(self, *exc: object) -> bool:
        result = False
        try:
            clean = await self.shutdown()
        finally:
            result = bool(await self._radio.__aexit__(*exc))
        if clean and self._on_clean_exit is not None:
            self._on_clean_exit()
        return result


def _startup_busy_hold_event_of(session: Any) -> asyncio.Event | None:
    """The radio's start-up busy signal, if it publishes one (MOR-3391)."""
    radio = session._radio if isinstance(session, _ManagedTxRadioSession) else session
    event = getattr(radio, "startup_busy_hold_event", None)
    return event if isinstance(event, asyncio.Event) else None


async def _cancel_task_quietly(task: asyncio.Task[Any]) -> None:
    """Cancel a task and retrieve it, swallowing the expected cancel."""
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def _settle_background_enter(enter_task: asyncio.Task[Any]) -> None:
    """Leave no background session enter unretrieved after serving ends.

    A still-pending enter is cancelled (shutdown during the hold); an
    enter that failed while serving was already ending is logged — the
    serve outcome wins that race — so its exception is still retrieved
    and never surfaces as "Task exception was never retrieved".
    """
    if not enter_task.done():
        await _cancel_task_quietly(enter_task)
        return
    if enter_task.cancelled():
        return
    failure = enter_task.exception()
    if failure is not None:
        logger.warning("background start-up connect failed: %s", failure)


async def _serve_while_startup_connect_pending(
    server: Any,
    startup_enter: asyncio.Task[Any],
    serve: Any,
) -> None:
    """Serve while the start-up connect keeps running (MOR-3391 part 2).

    ``serve`` (the blocking ``serve_forever``) runs as a child task raced
    against the pending session enter:
    * the enter finishes first and succeeds — the late completion runs,
      then serving continues until shutdown;
    * the enter finishes first and fails (budget out, refused) — serving
      is torn down and the connect error propagates, so the process ends
      with the same ``Error:`` text and return code 3 for a live-owner
      hold, 1 otherwise;
    * the enter is cancelled by an operator disconnect during the hold —
      serving continues until shutdown, the same as a disconnect after a
      normal start (a later operator connect re-primes through the radio
      control handler);
    * serving ends first (shutdown) — the pending enter is left for the
      caller, which cancels it and still runs the radio's exit.
    """
    serve_task: asyncio.Task[None] = asyncio.ensure_future(serve())
    try:
        done, _pending = await asyncio.wait(
            {startup_enter, serve_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if startup_enter in done:
            current = asyncio.current_task()
            if startup_enter.cancelled() and (
                current is None or current.cancelling() == 0
            ):
                # An operator disconnect during the hold cancels the
                # background enter without cancelling this task (awaiting
                # a cancelled task raises here but leaves this task
                # uncancelled): keep serving below. A genuine shutdown
                # cancels this task too, so it still falls through to
                # the re-raise and ends cleanly.
                pass
            else:
                # The hold cleared (or gave up) before shutdown: success
                # runs the late completion and serving continues; failure
                # tears serving down by raising through the finally below.
                await startup_enter
                await server.finish_startup_busy_hold()
        await serve_task
    finally:
        if not serve_task.done():
            serve_task.cancel()
            try:
                await serve_task
            except (asyncio.CancelledError, Exception):
                pass
        elif not serve_task.cancelled():
            # Retrieve a terminal serve error without masking the
            # in-flight one (a re-raise of the same instance is harmless).
            serve_task.exception()


async def _run_web_station_with_busy_hold(
    session: Any,
    args: argparse.Namespace,
    *,
    managed_tx_composition: ManagedTxCompositionPort | None,
    shutdown_backstop: _ShutdownBackstop | None,
    listening_pipeline_factory: "ListeningPipelineFactory | None" = None,
    voice_demodulator_factory: "VoiceDemodulatorFactory | None" = None,
) -> int:
    """Run web/station when the radio publishes a start-up busy signal.

    Behaviour is unchanged unless the first connect enters the busy
    cooldown: the enter is raced against the hold signal, and only when
    the hold wins does start-up stop waiting — ``_cmd_web`` serves
    not-ready while THE SAME connect keeps running in the background (no
    second connect is started). A radio without the signal never reaches
    here; ``serve`` and every other command keep awaiting the connect.
    """
    event = _startup_busy_hold_event_of(session)
    assert event is not None
    # The voice demodulator factory travels only when set, so callers
    # without the feature see the pre-feature ``_cmd_web`` signature.
    voice_kwargs: dict[str, Any] = (
        {}
        if voice_demodulator_factory is None
        else {"voice_demodulator_factory": voice_demodulator_factory}
    )
    radio = session._radio if isinstance(session, _ManagedTxRadioSession) else session
    enter_task: asyncio.Task[Any] = asyncio.ensure_future(session.__aenter__())
    busy_waiter: asyncio.Task[bool] = asyncio.ensure_future(event.wait())
    try:
        done, _pending = await asyncio.wait(
            {enter_task, busy_waiter}, return_when=asyncio.FIRST_COMPLETED
        )
    except BaseException:
        await _cancel_task_quietly(busy_waiter)
        await _cancel_task_quietly(enter_task)
        raise
    if not busy_waiter.done():
        await _cancel_task_quietly(busy_waiter)
    if enter_task in done:
        # The first connect finished before any busy cooldown: exactly
        # today's start-up, with manual enter/exit standing in for
        # ``async with`` (a failed enter propagates with no exit, as the
        # context manager would).
        await enter_task
        try:
            result = await _cmd_web(
                radio,
                args,
                managed_tx_composition=managed_tx_composition,
                shutdown_backstop=shutdown_backstop,
                listening_pipeline_factory=listening_pipeline_factory,
                **voice_kwargs,
            )
        except BaseException as exc:
            await session.__aexit__(type(exc), exc, exc.__traceback__)
            raise
        await session.__aexit__(None, None, None)
        return result
    # The busy hold won: serve now while the same connect keeps running.
    # Its post-enter continuation (transport_ready) runs inside the
    # background ``__aenter__`` itself when the grant lands.
    try:
        result = await _cmd_web(
            radio,
            args,
            managed_tx_composition=managed_tx_composition,
            shutdown_backstop=shutdown_backstop,
            startup_enter=enter_task,
            listening_pipeline_factory=listening_pipeline_factory,
            **voice_kwargs,
        )
    except BaseException as exc:
        await _settle_background_enter(enter_task)
        await session.__aexit__(type(exc), exc, exc.__traceback__)
        raise
    await _settle_background_enter(enter_task)
    await session.__aexit__(None, None, None)
    return result


def _cmd_audio_usb_capture(args: argparse.Namespace) -> int:
    import platform

    from rigplane.audio._usb_capture import capture_bundle

    if platform.system() not in {"Windows", "Darwin", "Linux"}:
        print("usb-capture supports Windows, macOS and Linux", file=sys.stderr)
        return 2
    try:
        path = capture_bundle(
            args.out,
            radios=args.radio,
            tool_version=__version__,
            no_unplug=args.no_unplug,
        )
    except KeyboardInterrupt:
        print("USB capture cancelled; no output written.", file=sys.stderr)
        return 130
    except EOFError:
        print("USB capture input ended; no output written.", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {path}")
    radio_count = len(args.radio)
    session_count = 1 if args.no_unplug else 1 + 2 * radio_count
    print(
        f"Captured {session_count} sessions for {radio_count} radios; serials redacted."
    )
    return 0


async def _run(
    args: argparse.Namespace,
    *,
    listening_pipeline_factory: "ListeningPipelineFactory | None" = None,
    voice_demodulator_factory: "VoiceDemodulatorFactory | None" = None,
) -> int:
    with startup_event_output(
        args.command in ("web", "station")
        and bool(getattr(args, "managed_runtime", False))
    ):
        return await _run_with_startup_output(
            args,
            listening_pipeline_factory=listening_pipeline_factory,
            voice_demodulator_factory=voice_demodulator_factory,
        )


async def _run_with_startup_output(
    args: argparse.Namespace,
    *,
    listening_pipeline_factory: "ListeningPipelineFactory | None" = None,
    voice_demodulator_factory: "VoiceDemodulatorFactory | None" = None,
) -> int:
    wants_stats = bool(getattr(args, "stats", False))
    if args.command == "audio" and args.audio_command == "caps" and not wants_stats:
        return await _cmd_audio_caps(args)
    if args.command == "audio" and args.audio_command == "probe-profile":
        return await _cmd_audio_probe_profile(args)
    if args.command == "audio" and args.audio_command == "usb-capture":
        return _cmd_audio_usb_capture(args)

    # Apply preset before building config (so discovery sees preset-applied backend).
    preset = getattr(args, "preset", None)
    if preset:
        _apply_preset(args, preset)

    from rigplane.rig_loader import RigLoadError

    try:
        config = await _build_backend_config(args)
    except (ValueError, RigLoadError) as exc:
        # --model resolves through the rig profiles; one that does not load
        # (MOR-3678: e.g. an incomplete [cw_text] enable) is a readable
        # error naming the file and key, like the create_radio() path.
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    # web, serve and station run for the life of the process on one radio, so
    # a LAN radio gets the resident reconnect loop.
    if isinstance(config, LanBackendConfig) and args.command in (
        "web",
        "serve",
        "station",
    ):
        config = replace(config, auto_reconnect=True)
    # MOR-3391: one process per radio per computer. The guard is taken
    # before the radio is opened and before any listener binds; the
    # acquired lock is held for the process lifetime (the OS releases it on
    # exit, including SIGKILL). Re-entering _run in the same process reuses
    # the held lock — only another process is refused. Only backends holding
    # an exclusive radio session are guarded (LAN, local serial); the
    # rigctld backend talks to an external rigctld and is never guarded.
    # MOR-3431: one-shot commands take the same lock and hold it for the
    # run. A second login from this computer makes the radio drop the
    # resident holder's live session about 90 s later, and releasing the
    # second token does not prevent it — so a refused one-shot never
    # reaches the radio. A resident start refused while a one-shot holds
    # the lock keeps the resident message (accepted cost).
    lock: ResidentLock | None = None
    if guards_backend(config):
        try:
            lock = acquire_resident_lock(radio_lock_identity(config))
        except ResidentAlreadyRunningError as exc:
            if args.command in RESIDENT_COMMANDS:
                print(f"Error: {exc}", file=sys.stderr)
            else:
                pid_hint = (
                    f" (pid {exc.holder_pid})" if exc.holder_pid is not None else ""
                )
                # The same-computer drop rule is a property of the Icom
                # LAN session; serial radios have no login, so they name
                # the unshareable port instead.
                if isinstance(config, LanBackendConfig):
                    reason = (
                        "a second login from this computer makes "
                        "the radio drop that process's session"
                    )
                else:
                    reason = (
                        "the radio's serial port cannot be shared "
                        "safely between two processes"
                    )
                print(
                    "Error: another rigplane process"
                    f"{pid_hint} is already using this radio on this "
                    f"computer; {reason}. Send commands "
                    "to the running server instead (its HTTP API or "
                    "rigctld; for a readiness check, GET /readyz), or stop "
                    "it first.",
                    file=sys.stderr,
                )
            return 1
    if args.command == "audio" and args.audio_command == "probe":
        return await _cmd_audio_probe(config, args)
    try:
        radio = create_radio(config)
    except (ValueError, RigLoadError) as exc:
        # A profile that does not load (MOR-3678: e.g. an incomplete
        # [cw_text] enable) is a readable error naming the file and key.
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.command in ("web", "station"):
        # Declared listeners are checked before the radio connects (MOR-1437):
        # a bind failure here must abort before any serial/LAN session or
        # poller starts. Each probe binds the SAME host the real listener
        # will use — a host-mismatched probe can false-negative on some
        # platforms and let an orphan slip through undetected (see
        # check_ports_available docstring). rigctld is included whenever it
        # is enabled (the default) — `--no-rigctld` is the explicit opt-out
        # for `web` that skips its port entirely (station has no such flag —
        # rigctld is always on there; see _cmd_web). rigctld's real bind
        # host depends on managed_runtime ("127.0.0.1" vs "0.0.0.0",
        # mirroring _cmd_web's `rigctld_host`) — but an orphan could be
        # squatting on either host regardless of this run's mode, so both
        # are probed and a hit on either aborts.
        bindings: list[tuple[str, int]] = [(args.web_host, args.web_port)]
        if getattr(args, "web_rigctld", False):
            rigctld_port = getattr(args, "web_rigctld_port", 4532)
            bindings.append(("0.0.0.0", rigctld_port))
            bindings.append(("127.0.0.1", rigctld_port))
        if getattr(args, "web_tci", False):
            # TCI resolves one bind host (loopback unless --ingress-host),
            # but an orphan on either host blocks it, so both are probed
            # exactly like rigctld above.
            tci_port = getattr(args, "web_tci_port", 50001)
            bindings.append(("0.0.0.0", tci_port))
            bindings.append(("127.0.0.1", tci_port))
        if getattr(args, "ts2000", False):
            bindings.append(
                (getattr(args, "ingress_host", None) or "127.0.0.1", args.ts2000_port)
            )
        try:
            check_ports_available(bindings)
        except RuntimeError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    elif args.command == "serve":
        try:
            check_ports_available([(args.serve_host, args.serve_port)])
        except RuntimeError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    managed_tx_composition: ManagedTxCompositionPort | None = None
    candidate_composition: ManagedTxComposition | None = None
    if args.command in ("web", "station"):
        try:
            import platformdirs

            from rigplane._platformdirs_migration import migrate_legacy_platformdirs

            migrate_legacy_platformdirs()
            candidate_composition = ManagedTxComposition(
                cast(ManagedTxActuator, radio),
                config_path=(
                    Path(platformdirs.user_config_path("rigplane")) / "managed-tx.json"
                ),
                # rigctld has no lock, so no record of the last exit. Its
                # PTT reading proves no fresh read either, so a start that
                # finds it transmitting only warns.
                previous_exit_clean=lock is not None and lock.previous_exit_clean,
            )
            install_managed_tx_composition(radio, candidate_composition)
            managed_tx_composition = candidate_composition
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            if candidate_composition is not None:
                await _shutdown_managed_tx_composition(candidate_composition)
            print(f"Error: managed TX composition unavailable: {exc}", file=sys.stderr)
            return 1

    backstop: _ShutdownBackstop | None = None
    shutdown_task = asyncio.current_task()
    if args.command in ("web", "station") and shutdown_task is not None:
        backstop = _ShutdownBackstop(shutdown_task, _first_signal_shutdown_bound_s())

    def mark_clean_exit() -> None:
        # Not by a run that never learned whether the last one left a key.
        if (
            lock is not None
            and candidate_composition is not None
            and candidate_composition.startup_settled
        ):
            lock.mark_clean_exit()

    session = (
        radio
        if managed_tx_composition is None
        else _ManagedTxRadioSession(
            radio, managed_tx_composition, backstop, mark_clean_exit
        )
    )
    try:
        if args.command in ("web", "station") and (
            _startup_busy_hold_event_of(session) is not None
        ):
            # MOR-3391 part 2: this radio reports a first-connect busy
            # hold through a public signal; start-up stops waiting only
            # when that hold is entered, and serves not-ready meanwhile.
            return await _run_web_station_with_busy_hold(
                session,
                args,
                managed_tx_composition=managed_tx_composition,
                shutdown_backstop=backstop,
                listening_pipeline_factory=listening_pipeline_factory,
                voice_demodulator_factory=voice_demodulator_factory,
            )
        async with session:
            if args.command == "audio" and args.audio_command == "caps":
                if CAP_AUDIO not in radio.capabilities:
                    print(
                        "Error: audio caps with --stats requires a radio that supports audio (e.g. LAN or serial with audio).",
                        file=sys.stderr,
                    )
                    return 1
                runtime_stats: dict[str, bool | int | float | str] = (
                    AudioStats.inactive().to_dict()
                )

                def _noop_pkt(_pkt: Any) -> None:
                    pass

                await radio.start_audio_rx_opus(_noop_pkt)
                try:
                    await asyncio.sleep(1.0)
                    stats = radio.get_audio_stats()
                    runtime_stats = await stats if isawaitable(stats) else stats
                finally:
                    await radio.stop_audio_rx_opus()
                return await _cmd_audio_caps(args, runtime_stats=runtime_stats)
            elif args.command == "status":
                return await _cmd_status(radio, args)
            elif args.command == "freq":
                return await _cmd_freq(radio, args)
            elif args.command == "mode":
                return await _cmd_mode(radio, args)
            elif args.command == "power":
                return await _cmd_power(radio, args)
            elif args.command == "meter":
                return await _cmd_meter(radio, args)
            elif args.command == "ptt":
                return await _cmd_ptt(radio, args)
            elif args.command == "cw":
                # MOR-3678: send_cw_text's own admission (the profile's
                # cw_text) decides, the same check HTTP and WebSocket use;
                # the cw tag is not a second gate.
                return await _cmd_cw(radio, args)
            elif args.command == "att":
                if CAP_ATTENUATOR not in radio.capabilities:
                    print(
                        "Error: this radio does not support attenuator control.",
                        file=sys.stderr,
                    )
                    return 1
                return await _cmd_att(radio, args)
            elif args.command == "preamp":
                if CAP_PREAMP not in radio.capabilities:
                    print(
                        "Error: this radio does not support preamp control.",
                        file=sys.stderr,
                    )
                    return 1
                return await _cmd_preamp(radio, args)
            elif args.command == "antenna":
                if CAP_ANTENNA not in radio.capabilities:
                    print(
                        "Error: this radio does not support antenna control.",
                        file=sys.stderr,
                    )
                    return 1
                return await _cmd_antenna(radio, args)
            elif args.command == "date":
                if CAP_SYSTEM_SETTINGS not in radio.capabilities:
                    print(
                        "Error: this radio does not support date control.",
                        file=sys.stderr,
                    )
                    return 1
                return await _cmd_date(radio, args)
            elif args.command == "time":
                if CAP_SYSTEM_SETTINGS not in radio.capabilities:
                    print(
                        "Error: this radio does not support time control.",
                        file=sys.stderr,
                    )
                    return 1
                return await _cmd_time(radio, args)
            elif args.command == "dualwatch":
                if CAP_DUAL_WATCH not in radio.capabilities:
                    print(
                        "Error: this radio does not support dual watch.",
                        file=sys.stderr,
                    )
                    return 1
                return await _cmd_dualwatch(radio, args)
            elif args.command == "tuner":
                if CAP_TUNER not in radio.capabilities:
                    print(
                        "Error: this radio does not support tuner control.",
                        file=sys.stderr,
                    )
                    return 1
                return await _cmd_tuner(radio, args)
            elif args.command == "levels":
                if CAP_AF_LEVEL not in radio.capabilities:
                    print(
                        "Error: this radio does not support level controls.",
                        file=sys.stderr,
                    )
                    return 1
                return await _cmd_levels(radio, args)
            elif args.command in ("web", "station"):
                # The voice demodulator factory travels only when set:
                # fakes of the web command that predate the feature take
                # no such keyword.
                web_voice_kwargs: dict[str, Any] = (
                    {}
                    if voice_demodulator_factory is None
                    else {"voice_demodulator_factory": voice_demodulator_factory}
                )
                return await _cmd_web(
                    radio,
                    args,
                    managed_tx_composition=managed_tx_composition,
                    shutdown_backstop=backstop,
                    listening_pipeline_factory=listening_pipeline_factory,
                    **web_voice_kwargs,
                )
            elif args.command == "scope":
                return await _cmd_scope(radio, args)
            elif args.command == "serve":
                return await _cmd_serve(radio, args)
            elif args.command == "audio":
                if args.audio_command == "rx":
                    return await _cmd_audio_rx(radio, args)
                elif args.audio_command == "tx":
                    return await _cmd_audio_tx(radio, args)
                elif args.audio_command == "loopback":
                    return await _cmd_audio_loopback(radio, args)
                elif args.audio_command == "bridge":
                    return await _cmd_audio_bridge(radio, args)
                print("Error: unknown audio command", file=sys.stderr)
                return 1
            elif args.command == "power-on":
                if CAP_POWER_CONTROL not in radio.capabilities:
                    print(
                        "Error: this radio does not support power on/off.",
                        file=sys.stderr,
                    )
                    return 1
                await radio.set_powerstat(True)
                print("Power ON")
                return 0
            elif args.command == "power-off":
                if CAP_POWER_CONTROL not in radio.capabilities:
                    print(
                        "Error: this radio does not support power on/off.",
                        file=sys.stderr,
                    )
                    return 1
                await radio.set_powerstat(False)
                print("Power OFF")
                return 0
            else:
                return await _cmd_status(radio, args)
    except Exception as exc:
        from rigplane.startup_abort import (
            StartupAborted,
            StartupExitEvent,
            startup_os_error_token,
        )

        if (
            isinstance(exc, StartupAborted)
            and exc.critical_read is not None
            and bool(getattr(args, "managed_runtime", False))
        ):
            message = (
                "The radio refused a required safety read."
                if exc.critical_read.outcome == "refused"
                else "The radio did not answer a required safety read."
            )
            print(
                StartupExitEvent(
                    critical_read=exc.critical_read, message=message
                ).to_json(),
                file=sys.stdout,
                flush=True,
            )
        token = startup_os_error_token(getattr(exc, "serial_open_os_error", None))
        print(f"Error: {exc}{token}", file=sys.stderr)
        logger.debug("Traceback:", exc_info=True)
        # A live owner holds the radio session: a deliberate stop, not a
        # crash — exit 3 so a supervisor does not relaunch into it.
        if isinstance(exc, RadioSessionHeldError):
            return 3
        return 1
    finally:
        if isinstance(session, _ManagedTxRadioSession):
            await session.shutdown()
        if backstop is not None:
            backstop.disarm()


def _audio_frame_bytes(
    sample_rate: int, channels: int, frame_ms: int = _AUDIO_FRAME_MS
) -> int:
    return sample_rate * channels * _PCM_SAMPLE_WIDTH_BYTES * frame_ms // 1000


def _validate_audio_format_args(sample_rate: int, channels: int) -> str | None:
    if sample_rate <= 0:
        return "--sample-rate must be > 0."
    if channels <= 0:
        return "--channels must be > 0."

    caps = get_audio_capabilities()
    if sample_rate not in caps.supported_sample_rates_hz:
        supported = ", ".join(str(rate) for rate in caps.supported_sample_rates_hz)
        return (
            f"Unsupported --sample-rate {sample_rate}. Supported values: {supported}."
        )
    if channels not in caps.supported_channels:
        supported = ", ".join(str(ch) for ch in caps.supported_channels)
        return f"Unsupported --channels {channels}. Supported values: {supported}."
    return None


def _validate_positive_seconds(seconds: float) -> str | None:
    if seconds <= 0:
        return "--seconds must be > 0."
    return None


def _emit_audio_result(
    args: argparse.Namespace,
    *,
    message: str,
    payload: dict[str, Any],
) -> None:
    if args.json:
        print(json.dumps(payload))
        return

    print(message)
    if args.stats:
        for key, value in payload.items():
            print(f"{key}: {value}")


def _print_audio_stats(stats: dict[str, bool | int | float | str]) -> None:
    print("Runtime stats:")
    print(f"  active: {stats['active']}")
    print(f"  state: {stats['state']}")
    print(f"  rx_packets_received: {stats['rx_packets_received']}")
    print(f"  rx_packets_delivered: {stats['rx_packets_delivered']}")
    print(f"  tx_packets_sent: {stats['tx_packets_sent']}")
    print(f"  packets_lost: {stats['packets_lost']}")
    print(f"  packet_loss_percent: {float(stats['packet_loss_percent']):.3f}")
    print(f"  reorder_depth_ema_ms: {float(stats['reorder_depth_ema_ms']):.3f}")
    print(f"  jitter_max_ms: {float(stats['jitter_max_ms']):.3f}")
    print(f"  underrun_count: {stats['underrun_count']}")
    print(f"  overrun_count: {stats['overrun_count']}")
    print(f"  estimated_latency_ms: {float(stats['estimated_latency_ms']):.3f}")
    for key in ("playout_delay_ms", "playout_target_ms"):
        if key in stats:
            print(f"  {key}: {float(stats[key]):.3f}")
    print(f"  jitter_buffer_depth_packets: {stats['jitter_buffer_depth_packets']}")
    print(f"  jitter_buffer_pending_packets: {stats['jitter_buffer_pending_packets']}")
    print(f"  duplicates_dropped: {stats['duplicates_dropped']}")
    print(f"  stale_packets_dropped: {stats['stale_packets_dropped']}")
    if "late_playout_packets_dropped" in stats:
        print(
            f"  late_playout_packets_dropped: {stats['late_playout_packets_dropped']}"
        )
    print(f"  out_of_order_packets: {stats['out_of_order_packets']}")


async def _cmd_status(radio: Radio, args: argparse.Namespace) -> int:
    freq = await radio.get_freq()
    mode_name, _filt = await radio.get_mode()
    s_meter: int | str = 0
    power: int | str = 0
    if CAP_METERS in radio.capabilities:
        s_meter = await radio.get_s_meter()
        try:
            power = await radio.get_rf_power()
        except CommandError:
            power = "n/a"
    else:
        s_meter = "n/a"
        power = "n/a"

    if args.json:
        import json

        print(
            json.dumps(
                {
                    "frequency_hz": freq,
                    "frequency_mhz": round(freq / 1e6, 6),
                    "mode": mode_name,
                    "s_meter": s_meter,
                    "power": power,
                }
            )
        )
    else:
        print(f"Frequency: {freq:>12,} Hz  ({freq / 1e6:.6f} MHz)")
        print(f"Mode:      {mode_name}")
        print(f"S-meter:   {s_meter}")
        print(f"Power:     {power}")
    return 0


async def _cmd_audio_caps(
    args: argparse.Namespace,
    *,
    runtime_stats: dict[str, bool | int | float | str] | None = None,
) -> int:
    caps = get_audio_capabilities()
    wants_stats = bool(getattr(args, "stats", False))

    if args.json:
        import json

        payload = caps.to_dict()
        if wants_stats:
            payload["runtime_stats"] = (
                runtime_stats
                if runtime_stats is not None
                else AudioStats.inactive().to_dict()
            )
        print(json.dumps(payload))
    else:
        print("Supported codecs:")
        for codec in caps.supported_codecs:
            print(f"  - {codec.name} (0x{int(codec):02X})")
        print(
            "Supported sample rates (Hz): "
            + ", ".join(str(rate) for rate in caps.supported_sample_rates_hz)
        )
        print(
            "Supported channels: "
            + ", ".join(str(channels) for channels in caps.supported_channels)
        )
        print("Defaults:")
        print(f"  codec: {caps.default_codec.name} (0x{int(caps.default_codec):02X})")
        print(f"  sample_rate_hz: {caps.default_sample_rate_hz}")
        print(f"  channels: {caps.default_channels}")
        print("Selection rules:")
        print("  codec: first supported codec in preference order")
        print("  sample_rate_hz: highest supported rate")
        print("  channels: from default codec (fallback to minimum)")
        if wants_stats:
            _print_audio_stats(
                runtime_stats
                if runtime_stats is not None
                else AudioStats.inactive().to_dict()
            )
    return 0


async def _cmd_audio_probe(config: BackendConfig, args: argparse.Namespace) -> int:
    """Run a safe RX-only LAN audio capability probe."""
    from rigplane.rig_loader import RigLoadError

    if not isinstance(config, LanBackendConfig):
        print("Error: audio probe requires a LAN backend.", file=sys.stderr)
        return 1
    try:
        resolve_radio_profile(
            profile=config.profile,
            model=config.model,
            radio_addr=config.radio_addr,
        )
    except (ValueError, RigLoadError) as exc:
        # MOR-3678: an unloadable rig profile is a readable error here too.
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    duration_s = float(getattr(args, "duration", 1.0))
    if duration_s <= 0:
        print("Error: --duration must be > 0.", file=sys.stderr)
        return 1
    limit = getattr(args, "limit", None)
    if limit is not None and int(limit) <= 0:
        print("Error: --limit must be > 0.", file=sys.stderr)
        return 1
    candidate_cooldown_s = float(getattr(args, "candidate_cooldown", 0.0))
    if candidate_cooldown_s < 0:
        print("Error: --candidate-cooldown must be >= 0.", file=sys.stderr)
        return 1
    retry_rejected = int(getattr(args, "retry_rejected", 0))
    if retry_rejected < 0:
        print("Error: --retry-rejected must be >= 0.", file=sys.stderr)
        return 1

    candidates = build_stock_radio_lan_probe_matrix()
    if limit is not None:
        candidates = candidates[: int(limit)]

    if getattr(args, "dry_run", False):
        results = dry_run_probe_results(candidates)
    else:
        results = await run_audio_probe(
            candidates,
            lambda candidate: _attempt_stock_radio_lan_audio_probe(
                config,
                candidate,
                duration_s=duration_s,
            ),
            candidate_cooldown_s=candidate_cooldown_s,
            retry_rejected=retry_rejected,
        )

    model = config.model or "unknown"
    artifact = build_probe_artifact(
        model=model,
        profile_id=model,
        transport="stock_radio_lan",
        results=results,
        metadata={
            "duration_s": duration_s,
            "candidate_count": len(candidates),
            "dry_run": bool(getattr(args, "dry_run", False)),
            "candidate_cooldown_s": candidate_cooldown_s,
            "retry_rejected": retry_rejected,
        },
    )
    payload: dict[str, Any] = artifact.to_dict()
    output_path = getattr(args, "output", None)
    if output_path:
        Path(output_path).write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        summary = payload["metadata"]["summary"]
        print(
            f"{len(candidates)} candidates: "
            f"pass={summary['pass']} rejected={summary['rejected']} "
            f"failed={summary['failed']} skipped={summary['skipped']}"
        )
        if output_path:
            print(f"Wrote {output_path}")
    sys.stdout.flush()
    return 0


async def _attempt_stock_radio_lan_audio_probe(
    config: LanBackendConfig,
    candidate: AudioProbeCandidate,
    *,
    duration_s: float,
) -> AudioProbeResult:
    """Attempt one RX-only candidate against a fresh radio session."""

    probe_config = replace(
        config,
        audio_codec=candidate.rx_codec,
        audio_sample_rate=candidate.sample_rate_hz,
        audio_codec_explicit=True,
        audio_sample_rate_explicit=True,
        auto_recover_audio=False,
    )
    packets = 0
    payload_bytes: int | None = None

    def _on_packet(packet: Any) -> None:
        nonlocal packets, payload_bytes
        if packet is None:
            return
        packets += 1
        data = getattr(packet, "data", b"") or b""
        payload_bytes = len(data)

    radio = create_radio(probe_config)
    async with radio:
        await radio.start_audio_rx_opus(_on_packet)
        try:
            await asyncio.sleep(duration_s)
        finally:
            await radio.stop_audio_rx_opus()

    if packets > 0:
        expected_payload_bytes = expected_pcm16_rx_payload_bytes(candidate)
        if (
            expected_payload_bytes is not None
            and payload_bytes != expected_payload_bytes
        ):
            return AudioProbeResult(
                candidate=candidate,
                status=AudioProbeStatus.FAILED,
                phase="rx",
                reason="pcm-payload-size-mismatch",
                rx_payload_bytes=payload_bytes,
                expected_rx_payload_bytes=expected_payload_bytes,
                observed_packets=packets,
            )
        return AudioProbeResult(
            candidate=candidate,
            status=AudioProbeStatus.PASS,
            phase="rx",
            reason="rx-payload-stable",
            rx_payload_bytes=payload_bytes,
            expected_rx_payload_bytes=expected_payload_bytes,
            observed_packets=packets,
        )
    return AudioProbeResult(
        candidate=candidate,
        status=AudioProbeStatus.FAILED,
        phase="rx",
        reason="no-rx-packets",
        observed_packets=0,
    )


async def _cmd_audio_probe_profile(args: argparse.Namespace) -> int:
    """Print a guarded profile patch from a probe artifact."""

    try:
        artifact = json.loads(Path(args.artifact).read_text(encoding="utf-8"))
        proposal = propose_audio_profile_patch(artifact)
    except OSError as exc:
        print(f"Error: cannot read artifact: {exc}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as exc:
        print(f"Error: artifact is not valid JSON: {exc}", file=sys.stderr)
        return 1
    except AudioProfileProposalError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    for warning in proposal.warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    print(proposal.toml, end="")
    sys.stdout.flush()
    return 0


async def _cmd_audio_rx(radio: Radio, args: argparse.Namespace) -> int:
    if CAP_AUDIO not in radio.capabilities:
        print(
            "Error: this command requires a radio that supports audio (e.g. LAN or serial with audio).",
            file=sys.stderr,
        )
        return 1
    fmt_error = _validate_audio_format_args(args.sample_rate, args.channels)
    if fmt_error is not None:
        print(f"Error: {fmt_error}", file=sys.stderr)
        return 1

    seconds_error = _validate_positive_seconds(args.seconds)
    if seconds_error is not None:
        print(f"Error: {seconds_error}", file=sys.stderr)
        return 1

    # Validate output path is writable before starting capture
    out_path = Path(args.output_file)
    if not out_path.parent.exists():
        print(
            f"Error: output directory does not exist: {out_path.parent}",
            file=sys.stderr,
        )
        return 1
    try:
        out_path.touch()
        out_path.unlink()
    except OSError as exc:
        print(f"Error: cannot write to {out_path}: {exc}", file=sys.stderr)
        return 1

    frame_bytes = _audio_frame_bytes(args.sample_rate, args.channels)
    silence_frame = b"\x00" * frame_bytes
    frames: list[bytes] = []
    rx_frames = 0
    gap_frames = 0
    started = False
    start_time = time.monotonic()

    def on_pcm(frame: bytes | None) -> None:
        nonlocal rx_frames, gap_frames
        if frame is None:
            gap_frames += 1
            frames.append(silence_frame)
            return
        rx_frames += 1
        frames.append(frame)

    try:
        await radio.start_audio_rx_pcm(
            on_pcm,
            sample_rate=args.sample_rate,
            channels=args.channels,
            frame_ms=_AUDIO_FRAME_MS,
        )
        started = True
        await asyncio.sleep(args.seconds)
    finally:
        if started:
            try:
                await radio.stop_audio_rx_pcm()
            except Exception:
                logger.debug("audio-rx: stop_audio_rx_pcm failed", exc_info=True)

    pcm_bytes = b"".join(frames)
    try:
        with wave.open(args.output_file, "wb") as wf:
            wf.setnchannels(args.channels)
            wf.setsampwidth(_PCM_SAMPLE_WIDTH_BYTES)
            wf.setframerate(args.sample_rate)
            wf.writeframes(pcm_bytes)
    except Exception as exc:
        print(
            f"Error: failed to write WAV file '{args.output_file}': {exc}",
            file=sys.stderr,
        )
        return 1

    elapsed = round(time.monotonic() - start_time, 3)
    payload = {
        "command": "audio-rx",
        "output_file": args.output_file,
        "seconds_requested": args.seconds,
        "seconds_elapsed": elapsed,
        "sample_rate": args.sample_rate,
        "channels": args.channels,
        "rx_frames": rx_frames,
        "gap_frames": gap_frames,
        "bytes_written": len(pcm_bytes),
    }
    _emit_audio_result(
        args,
        message=f"Saved RX audio to {args.output_file}",
        payload=payload,
    )
    return 0


def _load_wav_pcm(input_file: str) -> tuple[int, int, int, bytes]:
    with wave.open(input_file, "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        pcm = wf.readframes(wf.getnframes())
    return sample_rate, channels, sample_width, pcm


async def _cmd_audio_tx(radio: Radio, args: argparse.Namespace) -> int:
    if CAP_AUDIO not in radio.capabilities:
        print(
            "Error: this command requires a radio that supports audio (e.g. LAN or serial with audio).",
            file=sys.stderr,
        )
        return 1
    fmt_error = _validate_audio_format_args(args.sample_rate, args.channels)
    if fmt_error is not None:
        print(f"Error: {fmt_error}", file=sys.stderr)
        return 1

    try:
        file_sample_rate, file_channels, sample_width, pcm = _load_wav_pcm(
            args.input_file
        )
    except FileNotFoundError:
        print(f"Error: input file not found: {args.input_file}", file=sys.stderr)
        return 1
    except wave.Error as exc:
        print(f"Error: invalid WAV file '{args.input_file}': {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Error: failed to read '{args.input_file}': {exc}", file=sys.stderr)
        return 1

    if sample_width != _PCM_SAMPLE_WIDTH_BYTES:
        print(
            (f"Error: input WAV must be 16-bit PCM (got {sample_width * 8}-bit)."),
            file=sys.stderr,
        )
        return 1
    if file_sample_rate != args.sample_rate:
        print(
            (
                f"Error: input WAV sample rate is {file_sample_rate} Hz, "
                f"but --sample-rate is {args.sample_rate}. "
                "Use a matching WAV or pass the file's sample rate."
            ),
            file=sys.stderr,
        )
        return 1
    if file_channels != args.channels:
        print(
            (
                f"Error: input WAV has {file_channels} channel(s), "
                f"but --channels is {args.channels}. "
                "Use a matching WAV or pass the file's channel count."
            ),
            file=sys.stderr,
        )
        return 1
    if not pcm:
        print("Error: input WAV contains no PCM frames.", file=sys.stderr)
        return 1

    frame_bytes = _audio_frame_bytes(args.sample_rate, args.channels)
    frame_interval = _AUDIO_FRAME_MS / 1000.0
    start_time = time.monotonic()
    tx_frames = 0
    started = False

    try:
        await radio.start_audio_tx_pcm(
            sample_rate=args.sample_rate,
            channels=args.channels,
            frame_ms=_AUDIO_FRAME_MS,
        )
        started = True
        for i in range(0, len(pcm), frame_bytes):
            chunk = pcm[i : i + frame_bytes]
            if not chunk:
                break
            if len(chunk) < frame_bytes:
                chunk = chunk + (b"\x00" * (frame_bytes - len(chunk)))
            await radio.push_audio_tx_pcm(chunk)
            tx_frames += 1
            await asyncio.sleep(frame_interval)
    finally:
        if started:
            try:
                await radio.stop_audio_tx_pcm()
            except Exception:
                logger.debug("audio-tx: stop_audio_tx_pcm failed", exc_info=True)

    elapsed = round(time.monotonic() - start_time, 3)
    payload = {
        "command": "audio-tx",
        "input_file": args.input_file,
        "seconds_elapsed": elapsed,
        "sample_rate": args.sample_rate,
        "channels": args.channels,
        "tx_frames": tx_frames,
        "bytes_read": len(pcm),
    }
    _emit_audio_result(
        args,
        message=f"Transmitted WAV audio from {args.input_file}",
        payload=payload,
    )
    return 0


async def _cmd_audio_loopback(radio: Radio, args: argparse.Namespace) -> int:
    if CAP_AUDIO not in radio.capabilities:
        print(
            "Error: this command requires a radio that supports audio (e.g. LAN or serial with audio).",
            file=sys.stderr,
        )
        return 1
    fmt_error = _validate_audio_format_args(args.sample_rate, args.channels)
    if fmt_error is not None:
        print(f"Error: {fmt_error}", file=sys.stderr)
        return 1

    seconds_error = _validate_positive_seconds(args.seconds)
    if seconds_error is not None:
        print(f"Error: {seconds_error}", file=sys.stderr)
        return 1

    frame_bytes = _audio_frame_bytes(args.sample_rate, args.channels)
    silence_frame = b"\x00" * frame_bytes
    frame_interval = _AUDIO_FRAME_MS / 1000.0
    queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=256)
    stop_event = asyncio.Event()

    rx_frames = 0
    gap_frames = 0
    tx_frames = 0
    dropped_frames = 0

    def on_pcm(frame: bytes | None) -> None:
        nonlocal rx_frames, gap_frames, dropped_frames
        if frame is None:
            gap_frames += 1
            out = silence_frame
        else:
            rx_frames += 1
            out = frame
        try:
            queue.put_nowait(out)
        except asyncio.QueueFull:
            dropped_frames += 1

    async def tx_worker() -> None:
        nonlocal tx_frames
        while not (stop_event.is_set() and queue.empty()):
            try:
                frame = await asyncio.wait_for(queue.get(), timeout=0.1)
            except asyncio.TimeoutError:
                continue
            await radio.push_audio_tx_pcm(frame)
            tx_frames += 1
            await asyncio.sleep(frame_interval)

    rx_started = False
    tx_started = False
    worker_task: asyncio.Task[None] | None = None
    worker_error: Exception | None = None
    start_time = time.monotonic()

    try:
        await radio.start_audio_tx_pcm(
            sample_rate=args.sample_rate,
            channels=args.channels,
            frame_ms=_AUDIO_FRAME_MS,
        )
        tx_started = True
        worker_task = asyncio.create_task(tx_worker())
        await radio.start_audio_rx_pcm(
            on_pcm,
            sample_rate=args.sample_rate,
            channels=args.channels,
            frame_ms=_AUDIO_FRAME_MS,
        )
        rx_started = True
        await asyncio.sleep(args.seconds)
    finally:
        if rx_started:
            try:
                await radio.stop_audio_rx_pcm()
            except Exception:
                logger.debug("audio-loopback: stop_audio_rx_pcm failed", exc_info=True)
        stop_event.set()
        if worker_task is not None:
            try:
                await worker_task
            except Exception as exc:
                worker_error = exc
        if tx_started:
            try:
                await radio.stop_audio_tx_pcm()
            except Exception:
                logger.debug("audio-loopback: stop_audio_tx_pcm failed", exc_info=True)

    if worker_error is not None:
        raise worker_error

    elapsed = round(time.monotonic() - start_time, 3)
    payload = {
        "command": "audio-loopback",
        "seconds_requested": args.seconds,
        "seconds_elapsed": elapsed,
        "sample_rate": args.sample_rate,
        "channels": args.channels,
        "rx_frames": rx_frames,
        "gap_frames": gap_frames,
        "tx_frames": tx_frames,
        "dropped_frames": dropped_frames,
    }
    _emit_audio_result(
        args,
        message="Audio loopback completed",
        payload=payload,
    )
    return 0


async def _cmd_freq(radio: Radio, args: argparse.Namespace) -> int:
    if args.value is not None:
        freq_hz = _parse_frequency(args.value)
        await radio.set_freq(freq_hz)
        print(f"Set: {freq_hz:,} Hz ({freq_hz / 1e6:.6f} MHz)")
    else:
        freq = await radio.get_freq()
        if args.json:
            import json

            print(
                json.dumps(
                    {"frequency_hz": freq, "frequency_mhz": round(freq / 1e6, 6)}
                )
            )
        else:
            print(f"{freq:,} Hz ({freq / 1e6:.6f} MHz)")
    return 0


async def _cmd_mode(radio: Radio, args: argparse.Namespace) -> int:
    if args.value is not None:
        await radio.set_mode(args.value)
        print(f"Set: {args.value}")
    else:
        mode_name, _ = await radio.get_mode()
        if args.json:
            import json

            print(json.dumps({"mode": mode_name}))
        else:
            print(mode_name)
    return 0


async def _cmd_power(radio: Radio, args: argparse.Namespace) -> int:
    if args.value is not None:
        if CAP_POWER_CONTROL not in radio.capabilities:
            print(
                "Error: this radio does not support setting power level.",
                file=sys.stderr,
            )
            return 1
        if not 0 <= args.value <= 255:
            print(
                f"Error: power level must be 0-255 (got {args.value})", file=sys.stderr
            )
            return 1
        await radio.set_rf_power(args.value)
        print(f"Set: {args.value}")
    else:
        if CAP_METERS not in radio.capabilities:
            print(
                "Error: this radio does not support reading power level.",
                file=sys.stderr,
            )
            return 1
        try:
            power = await radio.get_rf_power()
        except CommandError:
            print(
                "Error: this radio does not support reading power level.",
                file=sys.stderr,
            )
            return 1
        if args.json:
            import json

            print(json.dumps({"power": power}))
        else:
            print(power)
    return 0


async def _cmd_meter(radio: Radio, args: argparse.Namespace) -> int:
    from rigplane.exceptions import TimeoutError as IcomTimeout

    if CAP_METERS not in radio.capabilities:
        print(
            "Error: this radio does not support meters (S-meter, SWR, power).",
            file=sys.stderr,
        )
        return 1
    results: dict[str, int | float | str] = {}
    meter_getters: list[tuple[str, Any]] = [
        ("s_meter", radio.get_s_meter),
        ("power", radio.get_rf_power),
        ("swr", radio.get_swr),
    ]
    if hasattr(radio, "get_alc_meter"):
        meter_getters.append(("alc", radio.get_alc_meter))
    for name, getter in meter_getters:
        try:
            results[name] = await getter()
        except IcomTimeout:
            results[name] = "n/a"  # Not available (e.g. SWR/ALC in RX mode)
        except CommandError:
            if name != "power":
                raise
            results[name] = "n/a"

    if args.json:
        import json

        print(json.dumps(results))
    else:
        for name, val in results.items():
            label = name.replace("_", "-").upper().ljust(8)
            print(f"{label} {val}")
    return 0


# SIGHUP is the one an operator reaches by accident: closing the terminal on a
# held transmission is likelier than any ``kill``, and its default action would
# end the process with the rig still keyed. It is POSIX only, hence the guard.
_PTT_HOLD_SIGNALS: tuple[signal.Signals, ...] = tuple(
    sig
    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None))
    if sig is not None
)


# The hold keeps these signals across the unkey — a second Ctrl-C must not walk
# away from a transmitting rig — so a release that never returns would leave
# SIGKILL as the only way out, and SIGKILL unkeys nothing. Five seconds is far
# longer than a CI-V or managed-TX write takes and still an answer.
_PTT_RELEASE_TIMEOUT = 5.0


@dataclass
class _PttArm:
    """What a held transmission is armed with, before it keys (MOR-1199)."""

    stop: asyncio.Event = field(default_factory=asyncio.Event)
    signum: int | None = None

    @property
    def exit_code(self) -> int:
        """128 + the signal that ended the hold — what a shell reports itself."""
        return 0 if self.signum is None else 128 + self.signum


@contextmanager
def _armed_for_ptt_hold() -> Iterator[_PttArm]:
    """Own the hold's signals from before the key until after the release.

    Arming ahead of the key is what makes the gap between them survivable: a
    signal landing in it finds either a rig that never transmitted (the key is
    skipped) or a hold already in place to unkey it. Restoring only after the
    release keeps the same guarantee over the unkey.
    """
    loop = asyncio.get_running_loop()
    arm = _PttArm()

    def _wake(signum: int, frame: Any) -> None:
        # Recorded synchronously: ``stop`` is only set on the loop's next pass,
        # which is already too late for the check ahead of the key.
        arm.signum = signum
        loop.call_soon_threadsafe(arm.stop.set)

    restore = [(sig, signal.getsignal(sig)) for sig in _PTT_HOLD_SIGNALS]
    for sig in _PTT_HOLD_SIGNALS:
        signal.signal(sig, _wake)
    try:
        yield arm
    finally:
        for sig, handler in restore:
            signal.signal(sig, handler)


async def _ptt_hold(arm: _PttArm, seconds: float | None) -> bool:
    """Wait out the hold; ``True`` when a signal ended it rather than the clock."""
    if seconds is None:
        await arm.stop.wait()
        return True
    try:
        await asyncio.wait_for(arm.stop.wait(), timeout=seconds)
    except TimeoutError:
        return False
    return True


async def _ptt_release(radio: Radio, managed: ManagedTxApi | None) -> str | None:
    """Unkey; return an operator-facing reason when the rig may still be keyed."""
    try:
        if managed is None:
            await radio.set_ptt(False)
            return None
        transition = await managed.set_ptt(False)
    except Exception as exc:  # noqa: BLE001 — a failed unkey is reported, not raised
        return f"unkey failed ({exc!r})"
    if transition.outcome in _TX_KEY_ACCEPTED:
        return None
    # A bare ``ptt off`` may legitimately find nothing to release, and escalates
    # to a forced unkey (``_ptt_force_unkey``). This path must never escalate.
    # This session is known to have taken the lease, so a refusal here means the
    # lease was taken from under the hold — and forcing would let one process's
    # teardown adopt, and unkey, whatever took it. Preempting a live foreign
    # transmission is MOR-1179 territory, never a side effect of ``ptt on``
    # exiting. So the rig may still be transmitting, and this reports it.
    return f"managed TX refused this session's release ({transition.outcome})"


async def _ptt_force_unkey(radio: Radio, ordinary_outcome: TxOutcome) -> int:
    """Escalate a ``ptt off`` the ordinary managed release refused (MOR-1182).

    Reached only from the bare ``ptt off``, and only once the ordinary release
    has found no lease of this session's to release — which is exactly what a
    rig keyed by a process that has since died looks like from a freshly
    started one. Before the managed runtime, ``ptt off`` simply wrote OFF;
    without this escalation the recovery path the command exists for stops at a
    warning while the rig keeps transmitting.

    The escalation stays narrow: a live foreign lease is refused rather than
    preempted (preemption is MOR-1179's), and the exit code now answers the one
    question worth asking — did an unkey reach the wire?
    """
    privileged = PrivilegedTxApi.bind(radio, _CLI_TX_OWNER)
    if privileged is None:
        print(
            f"Error: managed TX released no lease for this session "
            f"({ordinary_outcome}) and publishes no privileged unkey; "
            "the rig may still be transmitting.",
            file=sys.stderr,
        )
        return 1
    try:
        # Bounded like every other unkey here (see ``_PTT_RELEASE_TIMEOUT``): a
        # force that never returns tells the operator no more than a rig that
        # never stops.
        transition = await asyncio.wait_for(
            privileged.force_unkey(), timeout=_PTT_RELEASE_TIMEOUT
        )
    except TimeoutError:
        print(
            f"Error: forced unkey timed out after {_PTT_RELEASE_TIMEOUT:g} s; "
            "the radio may still be transmitting.",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:  # noqa: BLE001 — a failed unkey is reported, not raised
        print(
            f"Error: forced unkey failed ({exc!r}); "
            "the radio may still be transmitting.",
            file=sys.stderr,
        )
        return 1
    outcome = transition.outcome
    if outcome is TxOutcome.ACCEPTED:
        print(
            "Note: no TX lease for this session; forced an unkey of a rig "
            "keyed elsewhere.",
            file=sys.stderr,
        )
        return 0
    if outcome is TxOutcome.IDEMPOTENT:
        print(
            "Note: an unkey is already in progress; nothing further sent.",
            file=sys.stderr,
        )
        return 0
    if outcome is TxOutcome.BUSY:
        print(
            f"Error: another TX session holds this radio ({outcome}); refusing "
            "to preempt a live transmission. Stop that session and retry, or "
            "wait for the max-key-down watchdog.",
            file=sys.stderr,
        )
        return 1
    if outcome is TxOutcome.NOT_READY:
        print(
            f"Error: the radio link is not ready ({outcome}); no unkey was "
            "attempted and the rig may still be transmitting.",
            file=sys.stderr,
        )
        return 1
    # No other outcome is reachable from ``force_unkey`` today; a new one must
    # fail closed rather than report an unkey nobody saw.
    print(
        f"Error: forced unkey was refused ({outcome}); "
        "the radio may still be transmitting.",
        file=sys.stderr,
    )
    return 1


async def _hold_ptt(
    radio: Radio, managed: ManagedTxApi | None, seconds: float | None, arm: _PttArm
) -> int:
    """Key, hold for as long as this command runs, then unkey (MOR-1184).

    Runs inside ``_armed_for_ptt_hold``, which owns the signals rather than
    leaving them to ``main()``: its ``KeyboardInterrupt`` path force-exits
    through ``os._exit`` about a second later, which truncates any unkey still
    in flight, and it has already fixed the exit code by then, so a failed
    unkey could be neither awaited nor reported. Arming outside this call is
    what lets the key be skipped when the signal beat it here.
    """
    if arm.signum is not None:
        # Signalled between the arming and the key. A rig that never
        # transmitted needs no unkey, and keying on the way out of the process
        # is the one outcome the ordering exists to prevent.
        return arm.exit_code
    if managed is None:
        await radio.set_ptt(True)
    else:
        transition = await managed.set_ptt(True)
        if transition.outcome not in _TX_KEY_ACCEPTED:
            # Announcing a transmission here would tell the operator the rig
            # is keyed when the supervisor refused the key.
            print(
                f"Error: managed TX refused PTT on ({transition.outcome}).",
                file=sys.stderr,
            )
            return 1
    # Ordering invariant: both lines announce a rig that is keyed AND a process
    # that already owns its signals, so neither may move above the arming or
    # the key. The signal tests use the hint as their handshake — printed
    # early, it invites a signal the process cannot yet answer with an unkey.
    print("PTT ON")
    print(
        "Transmitting — press Ctrl-C to unkey."
        if seconds is None
        else f"Transmitting for {seconds:g} s — press Ctrl-C to unkey early.",
        file=sys.stderr,
    )
    try:
        interrupted = await _ptt_hold(arm, seconds)
    finally:
        # Every exit path, including an exception out of the hold, and bounded
        # (see ``_PTT_RELEASE_TIMEOUT``) so a stuck release is an answer.
        try:
            failure = await asyncio.wait_for(
                _ptt_release(radio, managed), timeout=_PTT_RELEASE_TIMEOUT
            )
        except TimeoutError:
            failure = f"unkey timed out after {_PTT_RELEASE_TIMEOUT:g} s"
    if failure is not None:
        print(
            f"Error: {failure}; the radio may still be transmitting.", file=sys.stderr
        )
        return 1
    print("PTT OFF")
    # 130 / 143 / 129 for the signal that ended it, 0 for a duration that ran
    # out — a caller cannot tell a Ctrl-C from a SIGTERM if both report 130.
    return arm.exit_code if interrupted else 0


async def _cmd_ptt(radio: Radio, args: argparse.Namespace) -> int:
    """Key or unkey the radio, through the managed supervisor when there is one.

    Radios without a managed runtime keep the legacy direct provider write; the
    supervisor reports refusal by return value, so both directions inspect it.
    ``ptt on`` arms its signals, keys, then holds until it is interrupted or
    ``--for`` runs out, so the process that took the lease is the process that
    releases it. ``ptt off`` owns no signals and stays immediate: it is the
    recovery path for a rig some other process left transmitting, and the only
    caller allowed to escalate to a forced unkey when no lease matches.
    """
    managed = ManagedTxApi.bind(radio, _CLI_TX_OWNER)
    if args.state == "on":
        with _armed_for_ptt_hold() as arm:
            return await _hold_ptt(radio, managed, args.hold_seconds, arm)
    if managed is None:
        await radio.set_ptt(False)
    else:
        transition = await managed.set_ptt(False)
        if transition.outcome not in _TX_KEY_ACCEPTED:
            # A refused release answers STALE: nothing of this session's was
            # there to release. On the recovery path that is the normal case,
            # not a dead end — a rig left keyed by a dead process has a lease
            # nobody can match — so escalate rather than warn and exit 0.
            if rc := await _ptt_force_unkey(radio, transition.outcome):
                return rc
    print("PTT OFF")
    return 0


async def _cmd_cw(radio: Radio, args: argparse.Namespace) -> int:
    # MOR-3678: same refusal text as HTTP/WebSocket for a backend with no
    # send_cw_text (external rigctld); the profile admission decides otherwise.
    from rigplane.profiles import cw_text_sender

    send_cw_text = cw_text_sender(radio)
    if send_cw_text is None:
        print("Error: radio does not support this command", file=sys.stderr)
        return 1
    await send_cw_text(args.text)
    print(f"CW: {args.text}")
    return 0


async def _cmd_att(radio: Radio, args: argparse.Namespace) -> int:
    if args.value is not None:
        val = args.value.strip().lower()
        if val == "on":
            profile = getattr(radio, "profile", None)
            if profile is None:
                await radio.set_attenuator(True)
                print("Attenuator: ON")
            else:
                db = profile.attenuator_on_db()
                if db is None:
                    declared = ", ".join(
                        str(step) for step in (profile.att_values or ())
                    )
                    print(
                        "Error: attenuator 'on' is ambiguous for this "
                        f"radio (declared values: {declared}); pass a dB "
                        "value (`rigplane att <dB>`).",
                        file=sys.stderr,
                    )
                    return 1
                await radio.set_attenuator_level(db)
                att_labels = getattr(profile, "att_labels", None) or {}
                if str(db) in att_labels:
                    print("Attenuator: ON")
                else:
                    print(f"Attenuator: ON ({db} dB)")
        elif val == "off":
            await radio.set_attenuator_level(0)
            print("Attenuator: OFF (0 dB)")
        else:
            try:
                db = int(val)
            except ValueError:
                profile = getattr(radio, "profile", None)
                att_labels = (
                    getattr(profile, "att_labels", None)
                    if profile is not None
                    else None
                )
                att_values = (
                    getattr(profile, "att_values", None)
                    if profile is not None
                    else None
                )
                if att_labels:
                    hint = "Use 'on' or 'off'."
                elif isinstance(att_values, (tuple, list)) and att_values:
                    declared = ", ".join(str(step) for step in att_values)
                    hint = f"Use 'on', 'off', or a declared dB value: {declared}."
                else:
                    hint = "Use 'on', 'off', or a dB value."
                print(
                    f"Error: invalid attenuator value {val!r}. {hint}",
                    file=sys.stderr,
                )
                return 1
            await radio.set_attenuator_level(db)
            print(f"Attenuator: {db} dB")
    else:
        db = await radio.get_attenuator_level()
        if args.json:
            import json

            print(json.dumps({"attenuator_db": db, "attenuator_on": db > 0}))
        else:
            if db == 0:
                print("Attenuator: OFF (0 dB)")
            else:
                print(f"Attenuator: {db} dB")
    return 0


_PREAMP_NAMES = {0: "OFF", 1: "PRE1", 2: "PRE2"}


async def _cmd_preamp(radio: Radio, args: argparse.Namespace) -> int:
    profile = getattr(radio, "profile", None)
    values = (profile.pre_values or ()) if profile is not None else ()
    labels = (profile.pre_labels or {}) if profile is not None else {}
    declared_values = ", ".join(str(value) for value in values)
    allowed_values = values or (0, 1, 2)
    if args.value is not None:
        val = args.value.strip().lower()
        if val == "off":
            level = 0
        else:
            try:
                level = int(val)
            except ValueError:
                if values:
                    message = (
                        f"Error: invalid preamp value {val!r}. "
                        f"Use a declared level: {declared_values} ('off' means 0)."
                    )
                else:
                    message = (
                        f"Error: invalid preamp value {val!r}. Use 'off', 0, 1, or 2."
                    )
                print(message, file=sys.stderr)
                return 1
        if level not in allowed_values:
            if values:
                message = (
                    f"Error: preamp level must be one of {declared_values} "
                    f"(got {level})."
                )
            else:
                message = f"Error: preamp level must be 0, 1, or 2 (got {level})."
            print(
                message,
                file=sys.stderr,
            )
            return 1
        await radio.set_preamp(level)
        print(f"Preamp: {labels.get(str(level), _PREAMP_NAMES.get(level, str(level)))}")
    else:
        level = await radio.get_preamp()
        if args.json:
            import json

            print(
                json.dumps(
                    {
                        "preamp_level": level,
                        "preamp_name": labels.get(
                            str(level), _PREAMP_NAMES.get(level, str(level))
                        ),
                    }
                )
            )
        else:
            print(
                "Preamp: "
                f"{labels.get(str(level), _PREAMP_NAMES.get(level, str(level)))}"
            )
    return 0


async def _cmd_antenna(radio: Radio, args: argparse.Namespace) -> int:
    acted = False
    if args.ant1 is not None:
        on = args.ant1 == "on"
        await radio.set_antenna_1(on)
        print(f"ANT1: {'ON' if on else 'OFF'}")
        acted = True
    if args.ant2 is not None:
        on = args.ant2 == "on"
        await radio.set_antenna_2(on)
        print(f"ANT2: {'ON' if on else 'OFF'}")
        acted = True
    if args.rx_ant1 is not None:
        on = args.rx_ant1 == "on"
        await radio.set_rx_antenna_ant1(on)
        print(f"RX ANT1: {'ON' if on else 'OFF'}")
        acted = True
    if args.rx_ant2 is not None:
        on = args.rx_ant2 == "on"
        await radio.set_rx_antenna_ant2(on)
        print(f"RX ANT2: {'ON' if on else 'OFF'}")
        acted = True
    if not acted:
        ant1 = await radio.get_antenna_1()
        ant2 = await radio.get_antenna_2()
        rx_ant1 = await radio.get_rx_antenna_ant1()
        rx_ant2 = await radio.get_rx_antenna_ant2()
        print(f"ANT1: {'ON' if ant1 else 'OFF'}")
        print(f"ANT2: {'ON' if ant2 else 'OFF'}")
        print(f"RX ANT1: {'ON' if rx_ant1 else 'OFF'}")
        print(f"RX ANT2: {'ON' if rx_ant2 else 'OFF'}")
    return 0


async def _cmd_date(radio: Radio, args: argparse.Namespace) -> int:
    if args.date is not None:
        try:
            parts = args.date.split("-")
            if len(parts) != 3:
                raise ValueError("expected 3 parts")
            year, month, day = map(int, parts)
        except ValueError:
            print(
                f"Error: invalid date format '{args.date}' — expected YYYY-MM-DD (e.g. 2024-04-15)",
                file=sys.stderr,
            )
            return 1
        await radio.set_system_date(year, month, day)
        print(f"Date set: {year}-{month:02d}-{day:02d}")
    else:
        year, month, day = await radio.get_system_date()
        print(f"{year}-{month:02d}-{day:02d}")
    return 0


async def _cmd_time(radio: Radio, args: argparse.Namespace) -> int:
    if args.time is not None:
        try:
            parts = args.time.split(":")
            if len(parts) != 2:
                raise ValueError("expected 2 parts")
            hour, minute = map(int, parts)
        except ValueError:
            print(
                f"Error: invalid time format '{args.time}' — expected HH:MM (e.g. 14:30)",
                file=sys.stderr,
            )
            return 1
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            print(
                f"Error: invalid time '{args.time}' — hour must be 0-23, minute 0-59",
                file=sys.stderr,
            )
            return 1
        await radio.set_system_time(hour, minute)
        print(f"Time set: {hour:02d}:{minute:02d}")
    else:
        hour, minute = await radio.get_system_time()
        print(f"{hour:02d}:{minute:02d}")
    return 0


async def _cmd_dualwatch(radio: Radio, args: argparse.Namespace) -> int:
    if args.state is not None:
        on = args.state == "on"
        await radio.set_dual_watch(on)
        print(f"Dual watch: {'ON' if on else 'OFF'}")
    else:
        on = await radio.get_dual_watch()
        print(f"Dual watch: {'ON' if on else 'OFF'}")
    return 0


async def _cmd_tuner(radio: Radio, args: argparse.Namespace) -> int:
    if args.action is not None:
        value = {"on": 1, "off": 0, "tune": 2}[args.action]
        await radio.set_tuner_status(value)
        label = {0: "OFF", 1: "ON", 2: "TUNING"}[value]
        if getattr(args, "json", False):
            print(json.dumps({"tuner_status": value, "label": label}))
        else:
            print(f"Tuner: {label}")
    else:
        status = await radio.get_tuner_status()
        label = {0: "OFF", 1: "ON", 2: "TUNING"}.get(status, f"UNKNOWN({status})")
        if getattr(args, "json", False):
            print(json.dumps({"tuner_status": status, "label": label}))
        else:
            print(f"Tuner: {label}")
    return 0


async def _cmd_levels(radio: Radio, args: argparse.Namespace) -> int:
    """Get or set M4 DSP/audio levels (NR, NB, mic gain, drive, compressor)."""
    receiver = args.receiver
    result = {}

    # Validate ranges
    for name, val in [
        ("--nr", args.nr),
        ("--nb", args.nb),
        ("--mic-gain", args.mic_gain),
        ("--drive-gain", args.drive_gain),
        ("--comp-level", args.comp_level),
    ]:
        if val is not None and not 0 <= val <= 255:
            print(f"Error: {name} must be 0-255 (got {val})", file=sys.stderr)
            return 1

    # Set levels if provided
    if args.nr is not None:
        await radio.set_nr_level(args.nr, receiver)
        result["nr_level"] = args.nr
    if args.nb is not None:
        await radio.set_nb_level(args.nb, receiver)
        result["nb_level"] = args.nb
    if args.mic_gain is not None:
        await radio.set_mic_gain(args.mic_gain)
        result["mic_gain"] = args.mic_gain
    if args.drive_gain is not None:
        await radio.set_drive_gain(args.drive_gain)
        result["drive_gain"] = args.drive_gain
    if args.comp_level is not None:
        await radio.set_compressor_level(args.comp_level)
        result["compressor_level"] = args.comp_level

    # Get current levels (always show current state)
    result["nr_level"] = await radio.get_nr_level(receiver)
    result["nb_level"] = await radio.get_nb_level(receiver)
    result["mic_gain"] = await radio.get_mic_gain()
    result["drive_gain"] = await radio.get_drive_gain()
    result["compressor_level"] = await radio.get_compressor_level()

    if getattr(args, "json", False):
        print(json.dumps(result))
    else:
        print(f"NR Level: {result['nr_level']}")
        print(f"NB Level: {result['nb_level']}")
        print(f"Mic Gain: {result['mic_gain']}")
        print(f"Drive Gain: {result['drive_gain']}")
        print(f"Compressor Level: {result['compressor_level']}")

    return 0


async def _cmd_scope(radio: Radio, args: argparse.Namespace) -> int:
    if CAP_SCOPE not in radio.capabilities:
        print(
            "Error: scope requires a radio that supports scope/waterfall (e.g. LAN or serial).",
            file=sys.stderr,
        )
        return 1
    if args.frames < 1:
        print("Error: --frames must be >= 1", file=sys.stderr)
        return 1
    if args.width < 64:
        print("Error: --width must be >= 64", file=sys.stderr)
        return 1
    if args.capture_timeout is not None and args.capture_timeout <= 0:
        print("Error: --capture-timeout must be > 0", file=sys.stderr)
        return 1

    if not args.json:
        try:
            from rigplane.scope_render import render_scope_image, render_spectrum
        except ImportError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        # Validate output path before the expensive capture operation.
        # Use os.access() instead of touch()/unlink() to avoid destroying an
        # existing file when the user re-runs with the same output path.
        out_path = Path(args.output)
        if not out_path.parent.exists():
            print(
                f"Error: output directory does not exist: {out_path.parent}",
                file=sys.stderr,
            )
            return 1
        if not os.access(out_path.parent, os.W_OK):
            print(
                f"Error: output directory is not writable: {out_path.parent}",
                file=sys.stderr,
            )
            return 1

    try:
        if args.spectrum_only:
            timeout = args.capture_timeout if args.capture_timeout is not None else 10.0
            print("Capturing 1 scope frame...", file=sys.stderr)
            frame = await radio.capture_scope_frame(timeout=timeout)

            if args.json:
                import json

                print(
                    json.dumps(
                        {
                            "receiver": frame.receiver,
                            "mode": frame.mode,
                            "start_freq_hz": frame.start_freq_hz,
                            "end_freq_hz": frame.end_freq_hz,
                            "out_of_range": frame.out_of_range,
                            "pixels": list(frame.pixels),
                        }
                    )
                )
            else:
                img = render_spectrum(frame, width=args.width, theme=args.theme)
                img.save(args.output, "PNG")
                print(f"Saved spectrum to {args.output}")
        else:
            n = args.frames
            timeout = args.capture_timeout if args.capture_timeout is not None else 15.0
            print(f"Capturing {n} scope frames...", file=sys.stderr)
            frames = await radio.capture_scope_frames(count=n, timeout=timeout)

            if args.json:
                import json

                data = [
                    {
                        "receiver": f.receiver,
                        "mode": f.mode,
                        "start_freq_hz": f.start_freq_hz,
                        "end_freq_hz": f.end_freq_hz,
                        "out_of_range": f.out_of_range,
                        "pixels": list(f.pixels),
                    }
                    for f in frames
                ]
                print(json.dumps(data))
            else:
                render_scope_image(
                    frames,
                    width=args.width,
                    theme=args.theme,
                    output=args.output,
                )
                print(f"Saved scope image to {args.output}")
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        logger.debug("Traceback:", exc_info=True)
        return 1
    finally:
        # Always disable scope data output when CLI is done
        try:
            await radio.disable_scope()
        except Exception:
            logger.debug("scope: disable_scope failed", exc_info=True)

    return 0


async def _cmd_audio_bridge(radio: Radio, args: argparse.Namespace) -> int:
    """Bridge radio audio to a virtual audio device."""
    try:
        from rigplane.audio.bridge import (
            AudioBridge,
            derive_bridge_label,
            list_audio_devices,
        )
    except ImportError:
        print(
            "Error: audio bridge requires rigplane[bridge].\n"
            "  Install: pip install 'rigplane[bridge]'",
            file=sys.stderr,
        )
        return 1

    if not args.list_devices and CAP_AUDIO not in radio.capabilities:
        print(
            "Error: audio bridge requires a radio that supports audio (e.g. LAN or serial with audio).",
            file=sys.stderr,
        )
        return 1
    if args.list_devices:
        try:
            devices = list_audio_devices()
        except ImportError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print("Available audio devices:")
        for dev in devices:
            marker = ""
            name = dev.get("name", "?")
            idx = dev.get("index", "?")
            max_in = dev.get("max_input_channels", 0)
            max_out = dev.get("max_output_channels", 0)
            # Mark likely virtual devices
            for hint in ("RigPlane Virtual Cable", "Loopback", "VB-Audio", "Virtual"):
                if hint.lower() in name.lower():
                    marker = " ← virtual"
                    break
            print(f"  [{idx}] {name}  (in={max_in}, out={max_out}){marker}")
        return 0

    bridge_label = derive_bridge_label(radio, getattr(args, "bridge_label", None))

    try:
        bridge = AudioBridge(
            radio,
            device_name=args.device,
            tx_device_name=getattr(args, "tx_device", None),
            input_gain_db=getattr(args, "input_gain_db", 0.0),
            output_gain_db=getattr(args, "output_gain_db", 0.0),
            tx_enabled=not args.rx_only,
            label=bridge_label,
            max_retries=getattr(args, "max_retries", 5),
            retry_base_delay=getattr(args, "retry_delay", 1.0),
        )
        await bridge.start()
    except ImportError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if bridge.tx_refused:
        print("TX was not enabled for this RX-only provider.", file=sys.stderr)
    print(f"Audio bridge running ({bridge.direction}). Press Ctrl+C to stop.")

    try:
        while True:
            await asyncio.sleep(10)
            s = bridge.stats
            logger.info(
                "audio-bridge: rx=%d tx=%d drops=%d",
                s["rx_frames"],
                s["tx_frames"],
                s["rx_drops"],
            )
    except asyncio.CancelledError:
        pass
    finally:
        await bridge.stop()
        s = bridge.stats
        print(
            f"\nBridge stopped. RX: {s['rx_frames']} frames, "
            f"TX: {s['tx_frames']} frames, drops: {s['rx_drops']}"
        )

    return 0


# ---------------------------------------------------------------------------
# Startup banner & hints
# ---------------------------------------------------------------------------


def _detect_loopback_hint() -> str | None:
    """Try to detect a loopback audio device; return a hint string or None."""
    try:
        from rigplane.audio.bridge import find_loopback_device

        dev = find_loopback_device()
        if dev:
            name = dev.get("name", dev) if isinstance(dev, dict) else str(dev)
            return f"{name} detected — use --bridge to enable audio bridge"
    except Exception:
        pass
    return None


def _print_startup_banner(
    *,
    radio: Radio,
    web_url: str | None = None,
    rigctld_addr: str | None = None,
    tci_addr: str | None = None,
    bridge_info: str | None = None,
    loopback_hint: str | None = None,
    dx_cluster: str | None = None,
) -> None:
    """Print a structured startup summary."""
    model = getattr(radio, "model", "Unknown")
    # LAN radios have _host; serial radios have _transport._device
    host = getattr(radio, "_host", None) or getattr(radio, "host", None)
    if not host:
        transport = getattr(radio, "_transport", None)
        from rigplane.backends.rigctld_client.transport import RigctldTransport

        if isinstance(transport, RigctldTransport):
            address = transport.host
            if ":" in address and not address.startswith("["):
                address = f"[{address}]"
            host = f"{address}:{transport.port}"
        else:
            host = getattr(transport, "_device", None) or "?"

    lines = [
        f"--- rigplane v{__version__} ---",
        f"  Radio:    {model} at {host}",
    ]
    if web_url:
        lines.append(f"  Web UI:   {web_url}")
    if rigctld_addr:
        lines.append(f"  rigctld:  {rigctld_addr}")
    if tci_addr:
        lines.append(f"  tci:      {tci_addr}")
    if bridge_info:
        lines.append(f"  Bridge:   {bridge_info}")
    elif loopback_hint:
        lines.append(f"  Bridge:   {loopback_hint}")
    if dx_cluster:
        lines.append(f"  DX:       {dx_cluster}")
    lines.append("---")

    print("\n".join(lines))


def _apply_log_level(args: argparse.Namespace) -> None:
    """Apply --log-level to the rigplane logger hierarchy (serve/web).

    Only an explicitly requested level is applied: a missing (e.g.
    station) or None (web default) value leaves the loggers untouched
    so the root ICOM_DEBUG configuration stays effective.
    """
    import logging as _logging

    log_level = getattr(args, "log_level", None)
    if log_level is None:
        return
    _logging.getLogger("rigplane").setLevel(getattr(_logging, log_level))


async def _cmd_serve(radio: Radio, args: argparse.Namespace) -> int:
    import logging as _logging

    from rigplane.rigctld.audit import AUDIT_LOGGER_NAME, RigctldAuditFormatter
    from rigplane.rigctld.contract import RigctldConfig
    from rigplane.rigctld.server import RigctldServer

    _apply_log_level(args)

    # Configure JSON audit log if a path was provided.
    audit_log_path: str | None = getattr(args, "audit_log", None)
    if audit_log_path:
        parent = Path(audit_log_path).parent
        if not parent.is_dir():
            print(
                f"Error: audit log directory does not exist: {parent}",
                file=sys.stderr,
            )
            return 1
        fh = _logging.FileHandler(audit_log_path)
        fh.setFormatter(RigctldAuditFormatter())
        audit_logger = _logging.getLogger(AUDIT_LOGGER_NAME)
        audit_logger.addHandler(fh)
        audit_logger.setLevel(_logging.INFO)
        audit_logger.propagate = False

    config = RigctldConfig(
        host=args.serve_host,
        port=args.serve_port,
        read_only=args.read_only,
        max_clients=args.max_clients,
        cache_ttl=args.cache_ttl,
        wsjtx_compat=args.wsjtx_compat,
        command_rate_limit=getattr(args, "rate_limit", None),
    )
    _print_startup_banner(
        radio=radio,
        rigctld_addr=f"{args.serve_host}:{args.serve_port}",
    )
    try:
        await RigctldServer(radio, config).serve_forever()
    except asyncio.CancelledError:
        pass
    return 0


def _print_serial_identity_no_response(radio: Radio) -> None:
    """One plain line at web/station startup in identity ``no_response`` (MOR-3071).

    The connect already returned by the time web/station starts, so a radio
    that never answered the identity read is reported once, plainly, with
    the port, the profile model, the bauds tried and the likely causes
    (the radio's own ``last_error``, MOR-3620); the background re-read is
    the "Waiting for it to answer." part.
    """
    if serial_identity_hold(radio) is not RadioIdentityStatus.NO_RESPONSE:
        return
    reason = getattr(radio, "last_error", None)
    if not isinstance(reason, str) or not reason:
        device = getattr(radio, "_serial_device", None) or "the configured port"
        model = getattr(radio, "model", None) or "this"
        reason = f"No answer from the radio on {device} ({model} profile)."
    print(f"{reason} Waiting for it to answer.")


def _print_serial_baud_notice(radio: Radio) -> None:
    """One plain line when a serial radio answered at another baud (MOR-3620)."""
    notice = getattr(radio, "serial_baud_notice", None)
    if isinstance(notice, str) and notice:
        print(notice)


async def _cmd_web(
    radio: Radio,
    args: argparse.Namespace,
    *,
    managed_tx_composition: ManagedTxCompositionPort | None = None,
    shutdown_backstop: _ShutdownBackstop | None = None,
    startup_enter: asyncio.Task[Any] | None = None,
    listening_pipeline_factory: "ListeningPipelineFactory | None" = None,
    voice_demodulator_factory: "VoiceDemodulatorFactory | None" = None,
) -> int:
    import pathlib

    from rigplane.web.server import WebConfig, WebServer
    from rigplane.web.transport.webrtc import webrtc_available

    _apply_log_level(args)

    static_dir = pathlib.Path(args.web_static_dir) if args.web_static_dir else None
    if static_dir is not None and not static_dir.is_dir():
        print(
            f"Error: --static-dir does not exist or is not a directory: {static_dir}",
            file=sys.stderr,
        )
        return 1
    config_kwargs: dict[str, Any] = {
        "host": args.web_host,
        "port": args.web_port,
    }
    if static_dir is not None:
        config_kwargs["static_dir"] = static_dir

    dx_cluster = getattr(args, "dx_cluster", None)
    if dx_cluster:
        host_part, sep, port_str = dx_cluster.rpartition(":")
        if not host_part or not sep or not port_str.isdigit():
            print(
                f"Error: --dx-cluster must be HOST:PORT (got {dx_cluster!r})",
                file=sys.stderr,
            )
            return 1
        config_kwargs["dx_cluster_host"] = host_part
        config_kwargs["dx_cluster_port"] = int(port_str)
        callsign = getattr(args, "callsign", None) or ""
        if not callsign:
            print(
                "Error: --dx-cluster requires --callsign to log in to the cluster.",
                file=sys.stderr,
            )
            return 1
        config_kwargs["dx_callsign"] = callsign

    managed_runtime = getattr(args, "managed_runtime", False)
    if managed_runtime:
        config_kwargs["emit_startup_event"] = True

    tls_cert = getattr(args, "tls_cert", "")
    tls_key = getattr(args, "tls_key", "")
    use_tls = getattr(args, "tls", False)
    if bool(tls_cert) != bool(tls_key):
        print(
            "Error: --tls-cert and --tls-key must both be provided.",
            file=sys.stderr,
        )
        return 1
    if tls_cert and not Path(tls_cert).is_file():
        print(f"Error: --tls-cert file not found: {tls_cert}", file=sys.stderr)
        return 1
    if tls_key and not Path(tls_key).is_file():
        print(f"Error: --tls-key file not found: {tls_key}", file=sys.stderr)
        return 1
    if tls_cert:
        config_kwargs["tls_cert"] = tls_cert
    if tls_key:
        config_kwargs["tls_key"] = tls_key
    if use_tls or tls_cert:
        config_kwargs["tls"] = True

    config_kwargs["discovery"] = getattr(args, "web_discovery", True)
    config_kwargs["webrtc_enabled"] = getattr(args, "webrtc_enabled", False)
    config_kwargs["webrtc_include_vpn"] = getattr(args, "webrtc_include_vpn", False)
    allowed_hosts = getattr(args, "allowed_hosts", None)
    if allowed_hosts:
        config_kwargs["allowed_hosts"] = tuple(allowed_hosts)
    # MOR-3108 b11: repeatable --trusted-origin; the parser already
    # validated each entry (WebConfig.__post_init__ re-checks).
    trusted_origins = getattr(args, "trusted_origins", None)
    if trusted_origins:
        config_kwargs["trusted_origins"] = tuple(trusted_origins)
    from rigplane.sdr.runtime import resolve_legacy_sdr_options

    iq_source = getattr(args, "iq_source", None)
    if iq_source is not None:
        config_kwargs["iq_source"] = iq_source
    else:
        try:
            scope_source, legacy_spec = resolve_legacy_sdr_options(
                scope_source=getattr(args, "scope_source", None),
                device_args=getattr(args, "sdr_device", None),
                sample_rate_hz=getattr(args, "sdr_sample_rate", None),
                gain=getattr(args, "sdr_gain", None),
                span_hz=getattr(args, "sdr_span_hz", None),
                ppm=getattr(args, "sdr_ppm", None),
                freq_offset_hz=getattr(args, "sdr_offset_hz", None),
                invert_spectrum=getattr(args, "sdr_invert", None),
                settings=getattr(args, "sdr_setting", None),
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        if scope_source == "sdr" and legacy_spec is None:
            msg = "--scope-source sdr requires --sdr-device (or RIGPLANE_SDR_DEVICE)."
            print(f"Error: {msg}", file=sys.stderr)
            return 1
        config_kwargs["scope_source"] = scope_source
        if legacy_spec is not None:
            config_kwargs["sdr_config"] = legacy_spec.config
    # R59/MOR-2425: a radio that cannot name itself is left unnamed. Omitting
    # the key keeps WebConfig's ``_RADIO_MODEL_UNSPECIFIED`` sentinel, which
    # the server already treats as "nothing identifies the radio"
    # (server.py: WebServer._resolve_profile_if_identified).
    _radio_model = getattr(radio, "model", None)
    if isinstance(_radio_model, str) and _radio_model:
        config_kwargs["radio_model"] = _radio_model
    config_kwargs["await_initial_state"] = True
    config_kwargs["listening_pipeline_factory"] = listening_pipeline_factory
    if voice_demodulator_factory is not None:
        config_kwargs["voice_demodulator_factory"] = voice_demodulator_factory
    config = WebConfig(**config_kwargs)
    _print_serial_identity_no_response(radio)
    _print_serial_baud_notice(radio)
    server = WebServer(radio, config)
    if managed_tx_composition is not None:
        from rigplane.web.web_startup import (
            attach_managed_tx_composition,
            prepare_managed_tx_observation_generation,
        )

        prepare_managed_tx_observation_generation(server)
        await managed_tx_composition.bind_state_store(server.command_state_store)
        attach_managed_tx_composition(server, managed_tx_composition)
    runtime_log_path = getattr(args, "runtime_log_path", None)
    if isinstance(runtime_log_path, str) and runtime_log_path:
        server._runtime_log_path = runtime_log_path
    else:
        log_file = os.environ.get("ICOM_LOG_FILE", "").strip()
        if log_file and log_file.lower() not in ("off", "none", "-"):
            server._runtime_log_path = str(Path(log_file).expanduser().resolve())

    # Start audio bridge.
    #
    # Default behaviour (issue #1088): `--bridge` is auto-enabled. When a
    # virtual loopback device is auto-detected, the bridge starts; if not,
    # we log a warning and continue serving the web UI without it. Only an
    # explicit `--bridge=<DEVICE>` (a concrete device name) preserves the
    # previous fail-hard behaviour.
    bridge_device = getattr(args, "web_bridge", None)
    bridge_info: str | None = None
    if bridge_device == "auto" and not radio_audio_ready(radio):
        # MOR-2922: the radio cannot serve the bridge's first demand yet
        # — its port never opened (the MOR-2876 no-port start) or the
        # identity gate holds the open link (MOR-3081) — so a radio-RX
        # start now would be refused. Skip the auto-start; MOR-3078 arms
        # ONE deferred attempt on the web application's lifetime that
        # starts the bridge once the radio is connected and the hold
        # clears. An explicit --bridge=<DEVICE> keeps its fail-hard
        # behaviour below.
        logger.warning(
            "audio bridge auto-start deferred: the radio is not connected "
            "or has not answered its identity read — the bridge starts "
            "once the radio is ready"
        )
        bridge_info = "deferred: radio not ready"
        server.defer_audio_bridge_start(
            device_name=None,
            tx_device_name=getattr(args, "web_bridge_tx_device", None),
            tx_enabled=not getattr(args, "web_bridge_rx_only", False),
            input_gain_db=getattr(args, "web_bridge_input_gain_db", 0.0),
            output_gain_db=getattr(args, "web_bridge_output_gain_db", 0.0),
            label=getattr(args, "web_bridge_label", None),
            max_retries=getattr(args, "web_bridge_max_retries", 5),
            retry_base_delay=getattr(args, "web_bridge_retry_delay", 1.0),
        )
        bridge_device = None
    if bridge_device is not None:
        is_auto = bridge_device == "auto"
        device_name = None if is_auto else bridge_device
        tx_device_name = getattr(args, "web_bridge_tx_device", None)
        rx_only = getattr(args, "web_bridge_rx_only", False)
        bridge_label = getattr(args, "web_bridge_label", None)
        from rigplane.audio.bridge import LoopbackNotFoundError

        try:
            with (
                startup_event_output(config.emit_startup_event),
                startup_step("audio-bridge"),
            ):
                direction = await server.start_audio_bridge(
                    device_name=device_name,
                    tx_device_name=tx_device_name,
                    tx_enabled=not rx_only,
                    input_gain_db=getattr(args, "web_bridge_input_gain_db", 0.0),
                    output_gain_db=getattr(args, "web_bridge_output_gain_db", 0.0),
                    label=bridge_label,
                    max_retries=getattr(args, "web_bridge_max_retries", 5),
                    retry_base_delay=getattr(args, "web_bridge_retry_delay", 1.0),
                )
            bridge_info = (
                f"auto-enabled ({direction})" if is_auto else f"active ({direction})"
            )
        except LoopbackNotFoundError as exc:
            if is_auto:
                # Graceful degrade — keep serving web UI without the bridge.
                logger.warning("Audio bridge auto-start failed: %s", exc)
                bridge_info = "loopback not found, bridge disabled"
            else:
                print(f"Error: audio bridge failed: {exc}", file=sys.stderr)
                print(
                    "The --bridge flag was explicitly requested with a device. "
                    "Fix the device configuration or remove --bridge to start without it.",
                    file=sys.stderr,
                )
                return 1
        except Exception as exc:
            # Non-loopback failure (unsupported radio audio, missing backend,
            # runtime error). Surface the actual cause — do NOT mask as a
            # missing loopback driver.
            if is_auto:
                logger.error("Audio bridge auto-start failed (non-loopback): %s", exc)
                bridge_info = f"disabled: {exc}"
            else:
                print(f"Error: audio bridge failed: {exc}", file=sys.stderr)
                print(
                    "The --bridge flag was explicitly requested with a device. "
                    "Fix the device configuration or remove --bridge to start without it.",
                    file=sys.stderr,
                )
                return 1

    # Detect loopback device availability for hint (only when bridge not
    # requested — i.e. when web_bridge was explicitly set to None, e.g. by
    # tests). Never on the managed path: station has no --bridge flag, so
    # the hint names an option that does not exist there, and the
    # synchronous PortAudio enumeration below has no timeout — it must not
    # run before rigplane.runtime.started (MOR-5617).
    loopback_hint: str | None = None
    if bridge_device is None and not managed_runtime:
        loopback_hint = _detect_loopback_hint()

    # Complete the WebRTC import before any bundled listener can accept requests.
    await asyncio.to_thread(webrtc_available)

    # Start rigctld if requested. MOR-1437: any bind failure (including a
    # busy port — the common orphaned-instance case) aborts startup rather
    # than degrading silently, since starting anyway risks serial
    # multiple-access with whatever already holds the port. `web` has the
    # explicit `--no-rigctld` opt-out; `station` does not — it always runs
    # rigctld (see `_apply_managed_runtime_defaults`), so its only lever is
    # relocating the port with `--rigctld-port` or stopping the other
    # process (a `--no-rigctld` for `station` is a scope decision for a
    # follow-up, not added here).
    rigctld_opt_out_hint = (
        "station has no --no-rigctld opt-out; relocate the port with "
        "--rigctld-port, or stop the other process"
        if getattr(args, "command", None) == "station"
        else "pass --no-rigctld to disable the embedded server"
    )
    rigctld_server = None
    rigctld_addr: str | None = None
    tci_server = None
    tci_addr: str | None = None
    # One shared setting for both keying ingresses (design 9): each keeps
    # its own default when the flag is absent, so rigctld behaviour is
    # unchanged and TCI stays on loopback.
    rigctld_host, tci_host = _resolve_ingress_hosts(
        args, managed_runtime=managed_runtime
    )
    if getattr(args, "ingress_host", None) and not _is_loopback_host(tci_host):
        logger.warning(
            "ingress host %s is non-loopback: the rigctld and TCI "
            "listeners are reachable from the LAN (remote PTT has "
            "rigctld parity; TCI has no authentication)",
            tci_host,
        )
    if getattr(args, "web_rigctld", False) or getattr(args, "ts2000", False):
        from rigplane.rigctld.contract import RigctldConfig
        from rigplane.rigctld.server import RigctldServer

        rigctld_port = getattr(args, "web_rigctld_port", 4532)
        wsjtx_compat = getattr(args, "wsjtx_compat", False)
        wsjtx_data_mode = None
        wsjtx_data_mod_input = None
        if wsjtx_compat:
            audio_route = resolve_audio_route(radio)
            wsjtx_data_mode, wsjtx_data_mod_input = rigctld_wsjtx_policy(audio_route)
        rigctld_config = RigctldConfig(
            host=rigctld_host,
            port=rigctld_port,
            wsjtx_compat=wsjtx_compat,
            wsjtx_data_mode=wsjtx_data_mode,
            wsjtx_data_mod_input=wsjtx_data_mod_input,
            rigctld_enabled=getattr(args, "web_rigctld", False),
            ts2000=getattr(args, "ts2000", False),
            ts2000_host=getattr(args, "ingress_host", None) or "127.0.0.1",
            ts2000_port=getattr(args, "ts2000_port", 4533),
        )
        # The bundled seat shared by `web` and `station` tolerates a radio
        # that is still in its connect-time identity hold: a failed start-up
        # readiness check is logged as a warning instead of aborting, so the
        # bundled listener binds while the radio is not ready, mirroring the
        # web start-up gate.
        # Standalone `serve` keeps the fail-hard check.
        if managed_tx_composition is None:
            candidate = RigctldServer(radio, rigctld_config, allow_not_ready=True)
        else:
            candidate = RigctldServer(
                radio,
                rigctld_config,
                allow_not_ready=True,
                managed_tx_authority=managed_tx_composition.authority,
                command_queue=server.command_queue,
                command_service=server.command_service,
            )
        try:
            await candidate.start()
        except OSError as exc:
            # MOR-1437: every declared-listener bind failure aborts startup —
            # a busy port most often means an orphaned rigplane instance is
            # already holding the radio session, and starting anyway risks
            # serial multiple-access. EACCES (privileged ports), EMFILE (fd
            # exhaustion), etc. are equally a misconfigured environment that
            # must surface, not be masked.
            if rigctld_config.ts2000:
                server._runtime_last_error = f"CAT listener bind failed: {exc}"
                logger.error(
                    "CAT listener startup failed (rigctld enabled=%s, TS-2000 %s:%d): %s",
                    rigctld_config.rigctld_enabled,
                    rigctld_config.ts2000_host,
                    rigctld_config.ts2000_port,
                    exc,
                )
                raise
            server._runtime_last_error = f"rigctld bind failed: {exc}"
            if exc.errno == errno.EADDRINUSE:
                logger.error(
                    "rigctld failed to bind %s:%d: %s "
                    "(another rigctld — likely an orphaned rigplane instance — "
                    "is probably already running; run `lsof -i :%d` to find it, "
                    "or %s). Startup aborted.",
                    rigctld_host,
                    rigctld_port,
                    exc,
                    rigctld_port,
                    rigctld_opt_out_hint,
                )
            else:
                logger.error(
                    "rigctld failed to start on port %d: %s (errno=%s)",
                    rigctld_port,
                    exc,
                    exc.errno,
                )
            raise
        else:
            rigctld_server = candidate
            if rigctld_config.rigctld_enabled:
                rigctld_addr = f"{rigctld_host}:{rigctld_port}"
                server._runtime_rigctld_addr = rigctld_addr
            if rigctld_config.ts2000:
                logger.info(
                    "TS-2000 facade on %s:%d",
                    rigctld_config.ts2000_host,
                    rigctld_config.ts2000_port,
                )
            if managed_tx_composition is not None and rigctld_config.rigctld_enabled:
                # MOR-3536: /api/v1/rigctl keys as the client's session, which
                # only the managed authority enforces; unmanaged, it stays off.
                server.attach_rigctl_channel(candidate.open_channel)

    # Start the TCI listener if requested (design 9). No `serve` support:
    # TCI starts only inside `web` and `station`, next to the bundled
    # rigctld above, and receives the same managed composition. Bind
    # failures abort startup the same way (MOR-1437).
    if getattr(args, "web_tci", False):
        from rigplane.tci_adapter.commands import TCI_DEFAULT_PORT
        from rigplane.tci_adapter.server import TciAdapterServer, tci_allow_predicate

        tci_port = getattr(args, "web_tci_port", TCI_DEFAULT_PORT)
        tci_kwargs: dict[str, Any] = {
            "radio": radio,
            "state_store": server.command_state_store,
            "host": tci_host,
            "port": tci_port,
            "controller_authority": getattr(radio, "_controller_authority", None),
            # Same allowed-hosts source as the web predicate (pre-review
            # P2): with --allowed-host X a native TCI connection on X is
            # admitted exactly like a web one.
            "allow": tci_allow_predicate(allowed_hosts=tuple(allowed_hosts or ())),
        }
        if managed_tx_composition is not None:
            tci_kwargs["managed_tx_authority"] = managed_tx_composition.authority
            tci_kwargs["command_queue"] = server.command_queue
            tci_kwargs["command_service"] = server.command_service
        candidate_tci = TciAdapterServer(**tci_kwargs)
        try:
            await candidate_tci.start()
        except OSError as exc:
            server._runtime_last_error = f"tci bind failed: {exc}"
            if exc.errno == errno.EADDRINUSE:
                logger.error(
                    "tci failed to bind %s:%d: %s "
                    "(another TCI listener — likely an orphaned rigplane "
                    "instance — is probably already running; run `lsof -i :%d` "
                    "to find it, or relocate the port with --tci-port). "
                    "Startup aborted.",
                    tci_host,
                    tci_port,
                    exc,
                    tci_port,
                )
            else:
                logger.error(
                    "tci failed to start on port %d: %s (errno=%s)",
                    tci_port,
                    exc,
                    exc.errno,
                )
            if rigctld_server is not None:
                # The TCI bind failed after rigctld bound: release the
                # earlier listener before aborting startup, or it keeps
                # the radio session with no web server in front of it.
                try:
                    await rigctld_server.stop()
                except Exception:
                    logger.debug(
                        "rigctld stop after tci bind failure failed",
                        exc_info=True,
                    )
            raise
        else:
            tci_server = candidate_tci
            tci_addr = f"{tci_host}:{tci_port}"

    scheme = "https" if config_kwargs.get("tls") else "http"
    web_url = f"{scheme}://{args.web_host}:{args.web_port}/"
    dx_info = dx_cluster if dx_cluster else None

    def _banner() -> None:
        # Printed from serve_forever's started callback, not here: the
        # listener does not exist until WebServer.start() returns, and
        # startup now waits for the initial state acquisition before it
        # binds. Printing the URL earlier advertises a port nothing accepts.
        _print_startup_banner(
            radio=radio,
            web_url=web_url,
            rigctld_addr=rigctld_addr,
            tci_addr=tci_addr,
            bridge_info=bridge_info,
            loopback_hint=loopback_hint,
            dx_cluster=dx_info,
        )

    async def _serve() -> None:
        if shutdown_backstop is None:
            await server.serve_forever(on_started=_banner)
        else:
            await server.serve_forever(
                on_started=_banner,
                on_shutdown_signal=shutdown_backstop.arm,
                on_tx_release=shutdown_backstop.protect,
                before_cancel_all=shutdown_backstop.wait_for_releases,
            )

    try:
        if startup_enter is None:
            await _serve()
        else:
            # MOR-3391 part 2: the first connect is waiting out a busy
            # reject; serve not-ready now (the bundled rigctld above is
            # already bound) while the same connect keeps running.
            await _serve_while_startup_connect_pending(server, startup_enter, _serve)
    except asyncio.CancelledError:
        pass
    finally:
        # Each acquired listener is torn down independently: a failing
        # rigctld stop must not skip the TCI shutdown (and vice versa).
        # The first teardown error is re-raised after both have run.
        teardown_errors: list[BaseException] = []
        if rigctld_server is not None:
            from rigplane.rigctld.server import STOP_TIMEOUT_S

            stop = asyncio.ensure_future(rigctld_server.stop())
            if shutdown_backstop is not None:
                shutdown_backstop.protect(stop, "rigctld stop", STOP_TIMEOUT_S)
            try:
                await stop
            except BaseException as exc:
                teardown_errors.append(exc)
        if tci_server is not None:
            from rigplane.tci.server import STOP_TIMEOUT_S as _TciStopTimeout

            stop_tci = asyncio.ensure_future(tci_server.stop())
            if shutdown_backstop is not None:
                shutdown_backstop.protect(stop_tci, "tci stop", _TciStopTimeout)
            try:
                await stop_tci
            except BaseException as exc:
                teardown_errors.append(exc)
        if teardown_errors:
            raise teardown_errors[0]
    return 0


async def _cmd_discover(_radio: Radio | None, args: argparse.Namespace) -> int:
    """Discover radios on LAN and/or serial ports."""
    from rigplane.discovery import (
        RadioDiscoveryResult,
        RadioDiscoveryResultDict,
        build_setup_discovery_payload,
        dedupe_radios,
        discover_lan_radios,
        discover_serial_radios,
        HamlibDiscoveryPayload,
        HamlibProbeTarget,
        LAN_DISCOVERY_PORT,
        ProbeOptions,
        ProbeResult,
        probe_hamlib_rigctld_targets,
    )

    serial_only: bool = getattr(args, "serial_only", False)
    lan_only: bool = getattr(args, "lan_only", False)
    timeout: float = getattr(args, "timeout", 3.0)
    hamlib_candidates: bool = getattr(args, "hamlib_candidates", False)
    hamlib_validate: bool = getattr(args, "hamlib_validate", False)

    if serial_only and lan_only:
        print(
            "Error: --serial-only and --lan-only are mutually exclusive.\n"
            "  Use one filter, or omit both to scan everything.",
            file=sys.stderr,
        )
        return 1

    tasks: list[Any] = []
    if not serial_only:
        tasks.append(discover_lan_radios(timeout=timeout))
    if not lan_only:
        tasks.append(discover_serial_radios())

    json_output = getattr(args, "json", False)

    if json_output:
        pass
    elif not serial_only and not lan_only:
        print(f"Scanning for radios ({timeout:.0f}s LAN + serial)...")
    elif serial_only:
        print("Scanning serial ports for radios...")
    else:
        print(f"Scanning LAN for radios ({timeout:.0f}s)...")

    results = await asyncio.gather(*tasks, return_exceptions=True)

    if not serial_only and not lan_only:
        lan_result, serial_result = results[0], results[1]
    elif serial_only:
        lan_result, serial_result = [], results[0]
    else:
        lan_result, serial_result = results[0], []

    lan_radios: list[dict[str, Any]] = (
        lan_result if not isinstance(lan_result, BaseException) else []
    )
    _serial_raw = serial_result if not isinstance(serial_result, BaseException) else []
    serial_radios: list[RadioDiscoveryResultDict] = [
        r.to_dict() if isinstance(r, RadioDiscoveryResult) else r for r in _serial_raw
    ]

    scan_failed = False
    if isinstance(lan_result, BaseException):
        print(f"  Error: LAN discovery failed — {lan_result}", file=sys.stderr)
        scan_failed = True
    if isinstance(serial_result, BaseException):
        print(f"  Error: Serial discovery failed — {serial_result}", file=sys.stderr)
        scan_failed = True

    grouped = dedupe_radios(lan_radios, serial_radios)
    hamlib_payload: HamlibDiscoveryPayload | None = None
    if hamlib_candidates or hamlib_validate:
        from rigplane.backends.hamlib_models import load_hamlib_model_catalog
        from rigplane.cli._discover_hamlib import (
            build_hamlib_discovery_payload,
            print_hamlib_human,
        )

        catalog = load_hamlib_model_catalog()
        validation_results: list[ProbeResult] = []
        if hamlib_validate:
            target = HamlibProbeTarget(
                host=str(getattr(args, "rigctld_host", "127.0.0.1")),
                port=int(getattr(args, "rigctld_port", 4532)),
                model_id=getattr(args, "hamlib_model_id", None),
            )
            validation_results = await probe_hamlib_rigctld_targets(
                [target],
                options=ProbeOptions(enabled=True),
                catalog=catalog,
            )
        hamlib_payload = build_hamlib_discovery_payload(
            catalog=catalog,
            serial_radios=serial_radios,
            serial_scan_enabled=not lan_only,
            candidates_requested=hamlib_candidates,
            validation_results=validation_results,
        )

    if json_output:
        payload = build_setup_discovery_payload(grouped)
        if hamlib_payload is not None:
            payload["hamlib"] = hamlib_payload
        print(json.dumps(payload))
        return 1 if scan_failed else 0

    if not grouped:
        print("No radios found.")
        if hamlib_payload is not None:
            print_hamlib_human(hamlib_payload)
        return 1 if scan_failed else 0

    total_connections = sum(len(r["lan"]) + len(r["serial"]) for r in grouped)
    n_radios = len(grouped)
    n_methods = total_connections

    from rigplane.rig_loader import RigLoadError, discover_available_rigs

    try:
        rigs = discover_available_rigs(_rigs_dir())
    except RigLoadError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(
        f"\nFound {n_radios} radio{'s' if n_radios != 1 else ''}"
        f" with {n_methods} connection method{'s' if n_methods != 1 else ''}:\n"
    )
    used_placeholder = False
    for radio in grouped:
        print(f"{radio['model']}:")
        rig = _match_rig(rigs, radio["model"])
        model_arg = rig.model if rig is not None else "<MODEL>"
        if model_arg == "<MODEL>":
            used_placeholder = True
        for lan in radio["lan"]:
            print(f"  \u2022 LAN: {lan['host']}")
            command = _connect_command(
                model_arg,
                host=lan["host"],
                backend="lan",
                control_port=LAN_DISCOVERY_PORT,
            )
            print(f"    {command}")
        for serial in radio["serial"]:
            baud = serial.get("baudrate") or serial.get("baud", "?")
            print(f"  \u2022 Serial: {serial['port']} ({baud} baud)")
            # Repeat the observed connection settings on every printed
            # command — independent of profile matching and of defaults
            # and environment variables — so the line replays as-is.
            detected_baud = serial.get("baudrate") or serial.get("baud")
            serial_baud = detected_baud if isinstance(detected_baud, int) else None
            detected_addr = serial.get("address")
            radio_addr = detected_addr if isinstance(detected_addr, int) else None
            command = _connect_command(
                model_arg,
                serial_port=serial["port"],
                serial_baud=serial_baud,
                radio_addr=radio_addr,
            )
            print(f"    {command}")
    if hamlib_payload is not None:
        print_hamlib_human(hamlib_payload)
    if used_placeholder:
        print(
            "Not sure of the model? Run `rigplane models` for the exact --model values."
        )
    return 0


def _default_daemon_log_file(*, managed_runtime: bool) -> Path:
    filename = "rigplane-managed.log" if managed_runtime else "rigplane.log"
    from rigplane._platformdirs_migration import migrate_legacy_platformdirs
    from rigplane.diagnostics._log_paths import resolve_core_log_dir

    migrate_legacy_platformdirs()
    return cast(Path, resolve_core_log_dir() / filename)


def _flush_stdio_before_forced_exit() -> None:
    """Flush stdout/stderr right before ``os._exit`` (MOR-3010).

    ``os._exit`` skips interpreter shutdown, so a block-buffered piped
    stdout would silently drop everything the command printed. A closed
    stream raises ``ValueError``/``OSError``; at forced-exit time there is
    nothing useful to do about it.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (ValueError, OSError):
            pass


def probe_main(
    argv: Sequence[str] | None = None, *, prog: str = DEFAULT_PROBE_PROG
) -> int:
    """Run the radio probe under the caller's command name.

    The Pro sidecar hand-over calls this instead of spawning ``rigplane``:
    ``argv`` holds the probe arguments (``None`` means ``sys.argv[1:]``),
    and every hint, the usage line, and ``--help`` show ``prog``. Returns
    the process exit code (0, 2, or 3); never raises ``SystemExit``.
    """
    parser = _build_probe_parser(prog=prog)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        return 2
    return _run_probe(args, prog=prog)


def main(
    *,
    listening_pipeline_factory: "ListeningPipelineFactory | None" = None,
    voice_demodulator_factory: "VoiceDemodulatorFactory | None" = None,
) -> None:
    import logging

    if _argv_tokens(None) == [INTERNAL_SOAPY_DISCOVERY_FLAG]:
        from rigplane.sdr.soapy_source import _discovery_main

        _discovery_main()
        return

    parser = _build_parser()
    args = parser.parse_args()
    _finalize_ptt_args(parser, args)

    # Enable debug logging with ICOM_DEBUG=1 or any truthy value
    # ICOM_LOG_FILE=/path/to/file.log — log to file (default: platform cache logs)
    # ICOM_LOG_MAX_BYTES=50000000 — rotate when file reaches this size (default: 50 MB)
    # ICOM_LOG_BACKUP_COUNT=5 — keep N rotated backups (default: 5; 0 disables rotation)
    # Set ICOM_LOG_FILE=off to disable file logging entirely (the default
    # daemon file log and the always-on diagnostic rigplane.log).
    debug_mode = os.environ.get("ICOM_DEBUG", "").strip() not in (
        "",
        "0",
        "false",
        "no",
    )
    log_file = os.environ.get("ICOM_LOG_FILE", "")
    log_file_disabled = log_file.strip().lower() in ("off", "none", "-")
    if log_file_disabled:
        log_file = ""

    handlers: list[logging.Handler] = []

    # Console handler (always present)
    console_handler = logging.StreamHandler()
    if debug_mode:
        console_handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(name)s %(levelname)s %(message)s", datefmt="%H:%M:%S"
            )
        )
    else:
        console_handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S"
            )
        )
    handlers.append(console_handler)

    # Default to a rotating file log for long-running daemon commands so we
    # have a forensic trail for bug reports (EPIPE storms, reconnect loops,
    # etc.) that are easy to lose from stdout alone.
    is_daemon = getattr(args, "command", None) in ("web", "serve", "station")

    # File handler (if log_file specified, debug mode, or daemon command)
    if (debug_mode or is_daemon) and not log_file and not log_file_disabled:
        log_file = str(
            _default_daemon_log_file(
                managed_runtime=bool(getattr(args, "managed_runtime", False))
            )
        )

    # One writer per log file (MOR-3777). ``import rigplane`` already attached
    # the always-on diagnostic handler to ``rigplane.log``; the root file
    # handler below would receive the same ``rigplane.*`` records again.
    # ``ICOM_LOG_FILE=off`` means no file logging at all, so the diagnostic
    # writer goes too. With no CLI file (short commands) it stays the sole
    # writer, so ``rigplane diagnose`` still has a trail to bundle.
    from rigplane.diagnostics._logging import detach_diagnostic_logging

    if log_file_disabled:
        detach_diagnostic_logging()

    if log_file:
        from rigplane.diagnostics._logging import diagnostic_log_path_for

        log_path = Path(log_file).expanduser().resolve()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        max_bytes = _env_int("ICOM_LOG_MAX_BYTES", 50_000_000)
        backup_count = _env_int("ICOM_LOG_BACKUP_COUNT", 5)

        def _open_cli_log(path: Path) -> logging.Handler:
            handler = RotatingFileHandler(
                path,
                mode="a",
                maxBytes=max_bytes if backup_count > 0 else 0,
                backupCount=backup_count,
                encoding="utf-8",
            )
            handler.setFormatter(
                logging.Formatter(
                    "%(asctime)s %(name)s [%(levelname)s] %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S",
                )
            )
            return handler

        # Order matters: open (create) the CLI file first, so the identity
        # check sees it even when ICOM_LOG_FILE is a hard link or case alias
        # of rigplane.log; then detach the matching diagnostic writer; the
        # CLI handler is attached last (basicConfig below).
        file_handler = _open_cli_log(log_path)
        diagnostic_path = diagnostic_log_path_for(log_path)
        if diagnostic_path is not None and str(diagnostic_path) != str(log_path):
            # An alias of rigplane.log: write and rotate the canonical name,
            # or the first rollover would strand rigplane.log (what
            # diagnostic bundles collect) on the old inode with no writer.
            file_handler.close()
            log_path = diagnostic_path
            file_handler = _open_cli_log(log_path)
        detach_diagnostic_logging(log_path)
        setattr(args, "runtime_log_path", str(log_path))
        handlers.append(file_handler)
        print(
            f"Logging to {log_path} (rotate at {max_bytes} bytes, keep {backup_count} backups)",
            file=sys.stderr,
        )

    logging.basicConfig(
        level=logging.DEBUG if debug_mode else logging.INFO,
        handlers=handlers,
        force=True,  # Override any existing config
    )

    if getattr(args, "list_audio_devices", False):
        sys.exit(asyncio.run(_cmd_list_audio_devices(args)))
    elif args.command == "discover":
        sys.exit(asyncio.run(_cmd_discover(None, args)))
    elif args.command == "proxy":
        from rigplane.proxy import run_proxy

        try:
            asyncio.run(run_proxy(args.radio, args.listen, args.port))
        except Exception as exc:
            print(f"Error: proxy failed: {exc}", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
    elif args.command == "diagnose":
        sys.exit(_run_diagnose(args))
    elif args.command == "validate":
        sys.exit(_run_validate(args))
    elif args.command == "radio-validate":
        sys.exit(_run_radio_validate(args))
    elif args.command == "convert":
        sys.exit(_run_convert(args))
    elif args.command == "models":
        sys.exit(_run_models(args))
    elif args.command == "probe":
        sys.exit(_run_probe(args))
    elif args.command is None:
        parser.print_help()
        sys.exit(0)
    else:
        # Convert SIGTERM to KeyboardInterrupt so the event loop unwinds the
        # ``async with radio:`` context manager, whose ``__aexit__`` runs the
        # unified session lifecycle's graceful close (``radio.disconnect()`` →
        # ``CoreRadioSessionLifecycle.disconnect`` → mechanism release).  The
        # release sends the load-bearing token-remove under ``asyncio.shield``
        # (Note 2), so the radio's session is freed BEFORE the ``os._exit``
        # below — even though a cancel is already in flight from the SIGTERM.
        # This is the SIGTERM graceful-close path (design 2.6 / Hole 3): the
        # process does not hard-exit before the token-remove has gone out.
        def _sigterm_handler(signum: int, frame: Any) -> None:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            raise KeyboardInterrupt()

        signal.signal(signal.SIGTERM, _sigterm_handler)

        # Optional PID file only for daemon-like commands (web, serve).
        # Set ICOM_PID_FILE to a path to enable; no default path to avoid multi-instance conflicts.
        pid_path = os.environ.get("ICOM_PID_FILE", "").strip()
        pid_file: Path | None = None
        if pid_path and args.command in ("web", "serve", "station"):
            pid_file = Path(pid_path)
            try:
                pid_file.write_text(str(os.getpid()))
            except OSError as e:
                logger.warning("Could not write PID file %s: %s", pid_path, e)
                pid_file = None

        try:
            loop = asyncio.new_event_loop()
            try:
                # The voice demodulator factory travels only when set: fakes
                # of ``_run`` that predate the feature take no such keyword.
                run_kwargs: dict[str, Any] = (
                    {}
                    if voice_demodulator_factory is None
                    else {"voice_demodulator_factory": voice_demodulator_factory}
                )
                exit_code = loop.run_until_complete(
                    _run(
                        args,
                        listening_pipeline_factory=listening_pipeline_factory,
                        **run_kwargs,
                    )
                )
            except (KeyboardInterrupt, asyncio.CancelledError):
                # MOR-2875: a cancelled shutdown ends with the signal exit
                # code, not a CancelledError traceback.
                exit_code = 130
            finally:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                signal.signal(signal.SIGINT, signal.SIG_IGN)
                # Cancel remaining tasks
                for task in asyncio.all_tasks(loop):
                    task.cancel()
                # Best-effort executor shutdown — don't let it hang
                try:
                    loop.run_until_complete(
                        asyncio.wait_for(loop.shutdown_default_executor(), timeout=1.0)
                    )
                except Exception:
                    pass
                loop.close()
            # Clean up PID file before force exit
            if pid_file is not None:
                try:
                    pid_file.unlink(missing_ok=True)
                except OSError:
                    pass
            # Force exit — prevents hang on orphaned executor threads
            # (PortAudio stream.read/write blocked in thread pool)
            _flush_stdio_before_forced_exit()
            os._exit(exit_code)
        except KeyboardInterrupt:
            _flush_stdio_before_forced_exit()
            os._exit(130)
        finally:
            if pid_file is not None:
                try:
                    pid_file.unlink(missing_ok=True)
                except OSError:
                    pass


if __name__ == "__main__":
    main()
