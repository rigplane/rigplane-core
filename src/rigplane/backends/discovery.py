"""Serial port enumeration, candidate filtering, and multi-protocol radio discovery."""

from __future__ import annotations

import asyncio
import errno
import logging
import struct
import threading
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import Any, Literal, NotRequired, TypedDict, cast

from rigplane.core.serial_open import open_serial_port, serial_open_diagnostic
from rigplane.core.transport import build_control_packet
from rigplane.core.types import PacketType
from rigplane.core.usb_identity import UsbAudioIdentity
from rigplane.profiles import get_radio_profile, preferred_serial_bauds
from rigplane.usb_audio_resolve import AudioDeviceMapping, resolve_audio_for_serial_port

from .hamlib_models import HamlibModelCatalog
from .hamlib_probe import (
    AuditOperation,
    AuditStatus,
    SAFE_PROBE_OPERATIONS,
    DiscoveryCandidate,
    DiscoveryEvidence,
    HamlibProbeTarget,
    ProbeAuditRecord,
    ProbeOptions,
    ProbeResult,
    probe_hamlib_rigctld_targets,
    rank_hamlib_probe,
)

__all__ = [
    "LAN_DISCOVERY_PORT",
    "build_hamlib_discovery_payload",
    "build_setup_discovery_payload",
    "CivProbeResult",
    "CivProbeDiagnostic",
    "DiscoveryCandidate",
    "DiscoveryEvidence",
    "HamlibAuditPayload",
    "HamlibCandidatePayload",
    "HamlibCatalogPayload",
    "HamlibDiscoveryPayload",
    "HamlibEvidencePayload",
    "HamlibMessagePayload",
    "HamlibProbeTarget",
    "HamlibReportedModel",
    "HamlibSummaryPayload",
    "HamlibValidationPayload",
    "ProbeAuditRecord",
    "ProbeOptions",
    "ProbeResult",
    "RadioDiscoveryResult",
    "RadioDiscoveryResultDict",
    "GroupedRadio",
    "SerialPortCandidate",
    "SetupLanConnection",
    "SetupSerialConnection",
    "dedupe_radios",
    "discover_lan_radios",
    "discover_serial_radios",
    "enumerate_serial_ports",
    "probe_hamlib_rigctld_targets",
    "probe_lan_radio",
    "probe_serial_civ",
    "probe_serial_kenwood_cat",
    "probe_serial_yaesu_cat",
    "probe_xiegu_model_id",
    "rank_hamlib_probe",
    "resolve_civ_radio_identity",
]

#: UDP port the LAN "Are You There" probe is broadcast to: the Icom control
#: port. A radio found by :func:`discover_lan_radios` answered on it, so
#: ``discover`` pins it in the commands it prints (MOR-3859).
LAN_DISCOVERY_PORT = 50001

#: The "Are You There" of LAN scans and liveness probes leave from this local
#: port with one sender id (:func:`_lan_sender_id`), whichever process of this
#: computer asks (best effort, see below). An Icom radio keeps a sender whose question was
#: followed neither by a session nor by a goodbye for about 90 s. With a second
#: one it stops answering questions and connects until the first has expired.
#: Measured on an IC-705 (2026-12-31, MOR-6463, MOR-7093): a connect after a
#: scan took 84 s, and 2 s once port and id were the same; the same port or the
#: same id alone did not help. Connects need no such care: a session's own
#: question is followed by the session, and a start 5 s after quitting took 2 s.
#: A second sender can still appear, with the old wait: another process holds
#: the port (:func:`_bind_lan_sender`), the computer's address has changed, or
#: two of its addresses reach the same radio.
#: The port is below the usual ephemeral ranges. A reply to an earlier question
#: can reach the next one: it comes from a radio that was alive a moment ago.
_LAN_SENDER_PORT = 28613

#: Re-send the LAN "Are You There" probe periodically across the listen
#: window so a single dropped UDP packet (or brief control-port contention)
#: does not hide a radio for the entire window; shared by the broadcast scan
#: (:func:`discover_lan_radios`) and the unicast probe
#: (:func:`probe_lan_radio`).
_LAN_RESEND_INTERVAL = 0.6
#: Per-socket receive poll. Polling N sockets costs up to N × 50 ms per
#: loop iteration, so a scan may overshoot its deadline by that much.
_LAN_RECV_POLL_INTERVAL = 0.05
#: Reads at most from each socket once a LAN probing call stops listening
#: (under ``holds_no_session``), so a reply that was already queued then
#: still gets its goodbye. Small and fixed: neither the scan nor the
#: unicast probe lingers on a busy socket.
_LAN_DRAIN_READS = 32

#: OS errno values that mean "the probed host or network cannot be reached
#: at all": no route, host/link down, or the ICMP port unreachable. Windows
#: reports the same situations as WSA* errnos and as
#: ``ConnectionRefusedError`` / ``ConnectionResetError``, which
#: ``_is_unreachable_error`` matches by type.
_PROBE_UNREACHABLE_ERRNOS = frozenset(
    getattr(errno, name)
    for name in (
        "EHOSTDOWN",
        "EHOSTUNREACH",
        "ENETUNREACH",
        "ECONNREFUSED",
        "WSAEHOSTDOWN",
        "WSAEHOSTUNREACH",
        "WSAENETUNREACH",
        "WSAECONNREFUSED",
        "WSAECONNRESET",
    )
    if hasattr(errno, name)
)

_CIV_PROBE_CMD = bytes([0xFE, 0xFE, 0x00, 0xE0, 0x19, 0x00, 0xFD])
# Minimum valid response: FE FE E0 <addr> 19 00 <model_id_byte> FD = 8 bytes
_RESPONSE_MIN_LEN = 8

logger = logging.getLogger(__name__)

_VIRTUAL_KEYWORDS = ("debug", "wlan", "spi")
_BLUETOOTH_KEYWORDS = ("bluetooth",)


async def _finish_close(close: Awaitable[Any]) -> None:
    """Await a port-close step to completion even when this task is cancelled meanwhile.

    A cancelled scan (or a sibling probe failing) must not abandon a half-closed serial
    port: the close runs to its end, then the cancellation is re-raised.

    Also how a LAN probe under ``holds_no_session`` waits for its worker thread on
    cancellation (MOR-6784): the worker's goodbye must be out before the cancellation
    is.
    """
    closing = asyncio.ensure_future(close)
    cancelled = False
    while True:
        try:
            await asyncio.shield(closing)
            break
        except asyncio.CancelledError:
            if closing.cancelled():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError


@dataclass
class SerialPortCandidate:
    """A USB serial port that may be connected to an Icom radio.

    Attributes:
        device: OS device path, e.g. ``/dev/ttyUSB0``.
        description: Human-readable description from the OS.
        hwid: Hardware ID string (USB VID:PID), or ``None`` if unavailable.
    """

    device: str
    description: str
    hwid: str | None
    vid: int | None = None
    pid: int | None = None
    manufacturer: str | None = None
    product: str | None = None
    serial_number: str | None = None


@dataclass
class RadioDiscoveryResult:
    """Result of a successful multi-protocol serial radio probe.

    Attributes:
        port: OS device path, e.g. ``/dev/ttyUSB0``.
        protocol: Protocol detected: ``"civ"``, ``"yaesu_cat"``, or ``"kenwood_cat"``.
        model: Human-readable model name, e.g. ``"IC-7610"`` or ``"FTX-1"``.
        profile_id: Rig profile identifier, e.g. ``"icom_ic7610"`` or ``"yaesu_ftx1"``.
        baudrate: Baud rate at which the radio was detected.
        address: CI-V address (``int``) for Icom radios; CAT model ID string for others.
        description: Human-readable OS serial port description, if available.
        hwid: OS hardware ID string, if available.
        vid: USB vendor ID from pySerial, if available.
        pid: USB product ID from pySerial, if available.
        manufacturer: USB manufacturer string from pySerial, if available.
        product: USB product string from pySerial, if available.
        serial_number: USB serial number from pySerial, if available.
        usb_audio: Optional USB audio resolution metadata. Keys match
            :class:`rigplane.usb_audio_resolve.AudioDeviceMapping` field names
            when topology resolution is available.
        preferred_baudrate: The identified profile's ``default_baud``
            (``None`` without a known profile), MOR-4207.
        low_baud_hint: For a CI-V radio below its profile baud, what to set
            on the radio — the serial backend's own scope guidance.
        low_baud: Derived: the radio answered only below
            ``preferred_baudrate``. For an Icom CI-V radio the scope is then
            off; setup can show ``low_baud_hint``.
    """

    port: str
    protocol: str
    model: str
    profile_id: str
    baudrate: int
    address: int | str
    description: str | None = None
    hwid: str | None = None
    usb_audio: dict[str, Any] | None = None
    vid: int | None = None
    pid: int | None = None
    manufacturer: str | None = None
    product: str | None = None
    serial_number: str | None = None
    preferred_baudrate: int | None = None
    low_baud_hint: str | None = None
    low_baud: bool = field(init=False, default=False)

    def __post_init__(self) -> None:
        self.low_baud = (
            self.preferred_baudrate is not None
            and self.baudrate < self.preferred_baudrate
        )

    def to_dict(self) -> RadioDiscoveryResultDict:
        """The result's fields by name: the form discovery output is grouped in."""
        return cast(RadioDiscoveryResultDict, asdict(self))


class RadioDiscoveryResultDict(TypedDict, total=False):
    """:meth:`RadioDiscoveryResult.to_dict` — one key per result field (MOR-4207).

    The serialized serial result :func:`dedupe_radios` groups and
    :func:`build_setup_discovery_payload` reads. Keys never drift from the
    dataclass (``tests/test_discovery_probe_baud_order.py`` pins them).
    """

    port: str
    protocol: str
    model: str
    profile_id: str
    baudrate: int
    address: int | str
    description: str | None
    hwid: str | None
    usb_audio: dict[str, Any] | None
    vid: int | None
    pid: int | None
    manufacturer: str | None
    product: str | None
    serial_number: str | None
    preferred_baudrate: int | None
    low_baud_hint: str | None
    low_baud: bool


class GroupedRadio(TypedDict):
    """One radio of :func:`dedupe_radios`: its LAN and serial results."""

    model: object
    lan: list[dict[str, Any]]
    serial: list[RadioDiscoveryResultDict]


@dataclass
class CivProbeResult:
    """Result of a successful CI-V probe on a serial port.

    Attributes:
        port: OS device path, e.g. ``/dev/ttyUSB0``.
        baud: Baud rate at which the radio responded.
        address: CI-V address reported by the radio (e.g. ``0x98`` for IC-7610).
        model_id: Model ID bytes from the transceiver ID response.
    """

    port: str
    baud: int
    address: int
    model_id: bytes


_OpenSerial = Callable[..., Awaitable[tuple[Any, Any]]]


_ProbeCode = Literal[
    "serial_busy",
    "serial_permission_denied",
    "serial_not_found",
    "serial_timeout",
    "serial_unknown",
]


@dataclass
class CivProbeDiagnostic:
    """Caller-local CI-V probe status without device or exception contents."""

    status: Literal[
        "not_attempted",
        "response",
        "open_failed",
        "opened_no_response",
        "incomplete_reply",
        "malformed_reply",
        "probe_error",
    ] = "not_attempted"
    stage: Literal["open", "write", "read", "parse", "close"] | None = None
    code: _ProbeCode | None = None
    open_failure_codes: tuple[_ProbeCode, ...] = ()


# Documented serial baud rates per protocol: the fallbacks a port is swept at
# after the profile bauds, in this order (MOR-4207, see serial_probe_baud_rates).
_DOCUMENTED_PROBE_BAUDS: dict[str, tuple[int, ...]] = {
    "civ": (19200, 9600, 115200, 4800),
    "yaesu_cat": (38400, 9600, 115200),
}


def serial_probe_baud_rates(
    protocol_type: Literal["civ", "yaesu_cat"],
) -> tuple[int, ...]:
    """The order a serial port is probed at for *protocol_type* (MOR-4207).

    An Icom radio on ``CI-V USB Baud Rate = Auto`` keeps the baud of the first
    access to its port until it is restarted, so the first probe decides the
    speed the radio then runs at. The loaded profiles' ``default_baud`` values
    come first, highest first (115200 for the Icom CI-V profiles: the serial
    scope minimum), then the protocol's other documented rates in their
    documented order. A serial connect tries its own profile baud and the
    configured baud ahead of it (:func:`serial_connect_baud_rates`).
    """
    preferred = preferred_serial_bauds(protocol_type)
    return tuple(dict.fromkeys((*preferred, *_DOCUMENTED_PROBE_BAUDS[protocol_type])))


def serial_connect_baud_rates(
    protocol_type: Literal["civ", "yaesu_cat"], profile_baud: int, hint: int
) -> tuple[int, ...]:
    """The order a serial connect contacts its radio at (MOR-4207).

    The discovery rule for one known radio: its profile ``default_baud``
    first, so an Icom on ``CI-V USB Baud Rate = Auto`` locks there; then
    *hint*, the baud the caller passed (``--serial-baud``, a saved route),
    so a radio fixed at it answers after one miss; then the rest of
    :func:`serial_probe_baud_rates`.
    """
    return tuple(
        dict.fromkeys((profile_baud, hint, *serial_probe_baud_rates(protocol_type)))
    )


async def sweep_serial_bauds(
    bauds: tuple[int, ...],
    *,
    start: int,
    retune: Callable[[int], bool],
    heard_at: Callable[[int], Awaitable[bool]],
    usable: Callable[[], bool],
) -> int | None:
    """Ask the radio on an open link at each of *bauds* but *start* (MOR-3620).

    The one connect-time baud search of the serial backends (CI-V and Yaesu
    CAT). The link is retuned in place, never reopened. Stops as soon as
    *usable* is false (the attempt was retired or the link died); skips a
    baud the port refuses (*retune* false); returns the first baud
    *heard_at* reports heard, or ``None``. Putting *start* back after a miss
    is the caller's: only it knows whether the attempt is still current.
    """
    for baud in bauds:
        if baud == start:
            continue
        if not usable():
            return None
        if not retune(baud):
            continue
        if await heard_at(baud):
            return baud
    return None


def _profile_baud(profile_id: str) -> int | None:
    """The ``default_baud`` of *profile_id*, or ``None`` without a usable profile.

    Result metadata, like the USB audio lookup: a profile lookup failure
    never fails discovery.
    """
    if not profile_id:
        return None
    try:
        return get_radio_profile(profile_id).default_baud
    except Exception as exc:
        logger.debug("discover_serial_radios: profile baud lookup failed: %s", exc)
        return None


async def probe_serial_civ(
    port: str,
    baud_rates: list[int] | None = None,
    timeout: float = 1.0,
    *,
    _open_serial: _OpenSerial | None = None,
    diagnostics: CivProbeDiagnostic | None = None,
) -> CivProbeResult | None:
    """Probe a serial port for a CI-V radio, trying multiple baud rates.

    Sends a *Read Transceiver ID* broadcast (``FE FE 00 E0 19 00 FD``) at each
    baud rate and waits up to *timeout* seconds for a valid response.

    Args:
        port: Serial device path (e.g. ``/dev/ttyUSB0``).
        baud_rates: Baud rates to try, in order. Defaults to
            :func:`serial_probe_baud_rates` for ``"civ"``.
        timeout: Per-baud timeout in seconds.
        _open_serial: Overrides the open step of :func:`rigplane.core.serial_open.open_serial_port`;
            post-open control-line deassert still applies (used in tests).
        diagnostics: Optional caller-local status, reset before the baud sweep.

    Returns:
        :class:`CivProbeResult` on success, or ``None`` if no radio responded.
    """
    if baud_rates is None:
        baud_rates = list(serial_probe_baud_rates("civ"))

    if diagnostics is not None:
        diagnostics.status = "not_attempted"
        diagnostics.stage = None
        diagnostics.code = None
        diagnostics.open_failure_codes = ()

    for baud in baud_rates:
        if diagnostics is None:
            result = await _try_baud(port, baud, timeout, _open_serial=_open_serial)
        else:
            attempt = CivProbeDiagnostic()
            try:
                result = await _try_baud(
                    port, baud, timeout, _open_serial=_open_serial, diagnostics=attempt
                )
            finally:
                for code in attempt.open_failure_codes:
                    if code not in diagnostics.open_failure_codes:
                        diagnostics.open_failure_codes += (code,)
                priority = {
                    "not_attempted": 0,
                    "open_failed": 1,
                    "opened_no_response": 2,
                    "incomplete_reply": 3,
                    "malformed_reply": 3,
                    "response": 4,
                    "probe_error": 5,
                }
                if priority[attempt.status] >= priority[diagnostics.status]:
                    diagnostics.status = attempt.status
                    diagnostics.stage = attempt.stage
                    diagnostics.code = attempt.code
                if diagnostics.status == "open_failed":
                    diagnostics.code = (
                        diagnostics.open_failure_codes[0]
                        if len(diagnostics.open_failure_codes) == 1
                        else "serial_unknown"
                    )
        if result is not None:
            return result
    return None


async def _try_baud(
    port: str,
    baud: int,
    timeout: float,
    *,
    _open_serial: _OpenSerial | None = None,
    diagnostics: CivProbeDiagnostic | None = None,
) -> CivProbeResult | None:
    """Open *port* at *baud*, send CI-V probe, return result or None.

    Args:
        port: Serial device path.
        baud: Baud rate to attempt.
        timeout: Read timeout in seconds.
        _open_serial: Overrides the open step of :func:`rigplane.core.serial_open.open_serial_port`;
            post-open control-line deassert still applies.

    Returns:
        :class:`CivProbeResult` on success, or ``None`` on timeout / bad data.
    """
    logger.debug("probe_serial_civ: opening %s @ %d", port, baud)
    try:
        reader, writer = await open_serial_port(
            url=port, baudrate=baud, opener=_open_serial
        )
    except OSError as exc:
        # Expected during a scan: port busy, absent, or refusing the baud
        # rate. pyserial's SerialException subclasses OSError.
        logger.debug("probe_serial_civ: cannot open %s @ %d", port, baud)
        if diagnostics is not None:
            diagnostics.status = "open_failed"
            diagnostics.stage = "open"
            diagnostics.code = cast(
                _ProbeCode, serial_open_diagnostic(exc).split(":")[0]
            )
            diagnostics.open_failure_codes = (diagnostics.code,)
        return None
    except Exception as exc:
        # Unexpected: programming error or broken environment. Not a
        # "cannot open" — make it visible at default logging.
        logger.warning(
            "probe_serial_civ: unexpected %s opening %s @ %d: %s",
            type(exc).__name__,
            port,
            baud,
            exc,
            exc_info=True,
        )
        if diagnostics is not None:
            diagnostics.status = "open_failed"
            diagnostics.stage = "open"
            diagnostics.code = cast(
                _ProbeCode, serial_open_diagnostic(exc).split(":")[0]
            )
            diagnostics.open_failure_codes = (diagnostics.code,)
        return None

    operation: Literal["write", "read", "parse"] = "write"
    try:
        writer.write(_CIV_PROBE_CMD)
        await writer.drain()
        logger.debug("probe_serial_civ: sent probe to %s @ %d baud", port, baud)

        # Read in a loop: first read often returns only the echo of our
        # command; the actual radio response arrives a few ms later.
        buf = bytearray()
        response_preamble = bytes([0xFE, 0xFE, 0xE0])
        operation = "read"
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                break
            try:
                chunk = await asyncio.wait_for(reader.read(64), timeout=remaining)
                buf.extend(chunk)
            except asyncio.TimeoutError:
                break
            operation = "parse"
            result = _parse_probe_response(port, baud, bytes(buf))
            if result is not None:
                if diagnostics is not None:
                    diagnostics.status = "response"
                    diagnostics.stage = "parse"
                return result
            operation = "read"

        if not buf:
            logger.debug("probe_serial_civ: timeout at %s @ %d", port, baud)
            if diagnostics is not None:
                diagnostics.status = "opened_no_response"
                diagnostics.stage = "read"
            return None

        operation = "parse"
        result = _parse_probe_response(port, baud, bytes(buf))
        if diagnostics is not None:
            diagnostics.stage = "parse"
            if result is not None:
                diagnostics.status = "response"
            elif not bytes(buf).replace(_CIV_PROBE_CMD, b""):
                diagnostics.status = "opened_no_response"
                diagnostics.stage = "read"
            else:
                start = buf.rfind(response_preamble)
                frame = buf[start:] if start >= 0 else bytearray()
                diagnostics.status = (
                    "incomplete_reply"
                    if frame
                    and 0xFD not in frame[3:]
                    and (len(frame) < 6 or frame[4:6] == b"\x19\x00")
                    else "malformed_reply"
                )
        return result
    except BaseException:
        if diagnostics is not None:
            diagnostics.status = "probe_error"
            diagnostics.stage = operation
            diagnostics.code = None
        raise
    finally:
        logger.debug("probe_serial_civ: closing %s", port)
        try:
            writer.close()
            await _finish_close(writer.wait_closed())
        except BaseException:
            if diagnostics is not None:
                diagnostics.status = "probe_error"
                diagnostics.stage = "close"
                diagnostics.code = None
            raise
        logger.debug("probe_serial_civ: closed %s", port)


def _parse_probe_response(port: str, baud: int, data: bytes) -> CivProbeResult | None:
    """Parse raw bytes looking for a CI-V transceiver ID response.

    Expected frame: ``FE FE E0 <addr> 19 00 <model_id...> FD``

    Args:
        port: Serial device path (for building result).
        baud: Baud rate (for building result).
        data: Raw bytes received from the serial port.

    Returns:
        :class:`CivProbeResult` if a valid response is found, else ``None``.
    """
    search = bytes([0xFE, 0xFE, 0xE0])
    cursor = 0
    while True:
        idx = data.find(search, cursor)
        if idx == -1:
            return None
        cursor = idx + len(search)
        end_idx = data.find(0xFD, idx + 3)
        if end_idx == -1:
            continue
        next_preamble = data.find(b"\xfe\xfe", idx + 2)
        if next_preamble != -1 and next_preamble < end_idx:
            continue
        frame = data[idx : end_idx + 1]
        if len(frame) < _RESPONSE_MIN_LEN or frame[4:6] != b"\x19\x00":
            continue
        address = frame[3]
        model_id = bytes(frame[6:-1])
        logger.info(
            "probe_serial_civ: found radio at %s @ %d — addr=0x%02X model=%s",
            port,
            baud,
            address,
            model_id.hex(),
        )
        return CivProbeResult(port=port, baud=baud, address=address, model_id=model_id)


# ---------------------------------------------------------------------------
# Xiegu model-ID probe (Xiegu-vs-Icom disambiguation; see resolve_civ_radio_identity)
# ---------------------------------------------------------------------------


def _xiegu_model_id_cmd(address: int) -> bytes:
    """CI-V *get Xiegu model ID* frame (``0x1D 0x19``) for a radio at
    *address*.

    Documented for the X6200 at 0xA4 (Radioddity *X6200 CI-V
    implementation V1.0.6*, PDF page 9); the G7250 answers the opcode at
    any address and echoes the asked address as its own (LIVE bench audit
    2026-11-09, MOR-4352), so the echo path asks at 0x00. Icom radios at
    the same address (IC-705) have no such opcode and answer with a NAK.
    """
    return bytes([0xFE, 0xFE, address, 0xE0, 0x1D, 0x19, 0xFD])


async def probe_xiegu_model_id(
    port: str,
    baud: int,
    address: int,
    timeout: float = 0.5,
    *,
    _open_serial: _OpenSerial | None = None,
) -> bytes | None:
    """Ask the Xiegu model-ID query (``0x1D 0x19``) at *address*; return the
    reply's model-id bytes.

    Disambiguates Xiegu radios from Icom at shared CI-V addresses: only the
    Xiegu firmware implements ``0x1D 0x19`` (Radioddity X6200 CI-V V1.0.6,
    PDF page 9; the G7250 answers it too, LIVE 2026-11-09). A valid
    (non-NAK) reply positively identifies a Xiegu regardless of the USB
    bridge it enumerates behind — so it survives USB-chip changes the hwid
    fingerprint misses (MOR-226). Safe to send to an IC-705: standard Icom
    CI-V NAKs unknown commands rather than wedging.

    Args:
        port: Serial device path.
        baud: Baud rate to use (the rate the CI-V probe already succeeded at).
        address: CI-V address to ask (0xA4 for the family default; 0x00 for
            a radio that echoed the broadcast address — the G7250 answers
            any address, LIVE G7250 2026-11-09, MOR-4352).
        timeout: Read timeout in seconds.
        _open_serial: Overrides the open step of :func:`rigplane.core.serial_open.open_serial_port`;
            post-open control-line deassert still applies (used in tests).

    Returns:
        The model-id payload bytes (e.g. ``b"\x72\x50"``) on a valid
        ``0x1D 0x19`` reply, ``None`` on NAK, timeout, unexpected data, or
        open failure.
    """
    logger.debug("probe_xiegu_model_id: opening %s @ %d", port, baud)
    try:
        reader, writer = await open_serial_port(
            url=port, baudrate=baud, opener=_open_serial
        )
    except OSError:
        # Expected during a scan: port busy, absent, or refusing the baud
        # rate. pyserial's SerialException subclasses OSError.
        logger.debug("probe_xiegu_model_id: cannot open %s @ %d", port, baud)
        return None
    except Exception as exc:
        # Unexpected: programming error or broken environment. Not a
        # "cannot open" — make it visible at default logging.
        logger.warning(
            "probe_xiegu_model_id: unexpected %s opening %s @ %d: %s",
            type(exc).__name__,
            port,
            baud,
            exc,
            exc_info=True,
        )
        return None

    try:
        writer.write(_xiegu_model_id_cmd(address))
        await writer.drain()

        buf = bytearray()
        response_preamble = bytes([0xFE, 0xFE, 0xE0])
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                break
            try:
                chunk = await asyncio.wait_for(reader.read(64), timeout=remaining)
                if not chunk:
                    break
                buf.extend(chunk)
            except asyncio.TimeoutError:
                break
            start = buf.find(response_preamble)
            if start != -1 and buf.find(0xFD, start + 3) != -1:
                break

        return _parse_xiegu_model_id_reply(port, bytes(buf))
    finally:
        logger.debug("probe_xiegu_model_id: closing %s", port)
        writer.close()
        await _finish_close(writer.wait_closed())
        logger.debug("probe_xiegu_model_id: closed %s", port)


def _parse_xiegu_model_id_reply(port: str, data: bytes) -> bytes | None:
    """Return the model-id payload of a valid CI-V ``0x1D 0x19`` reply in
    *data*, or ``None``.

    Expected frame: ``FE FE E0 <addr> 1D 19 <model...> FD``. A NAK collision
    (``FE FE E0 <addr> FA FD``) or any other command echo means the radio
    does not implement the Xiegu opcode (i.e. it is an IC-705, not a Xiegu).
    """
    search = bytes([0xFE, 0xFE, 0xE0])
    idx = data.find(search)
    if idx == -1:
        logger.debug("probe_xiegu_model_id: no reply from %s (not a Xiegu)", port)
        return None

    end_idx = data.find(0xFD, idx + 3)
    if end_idx == -1:
        logger.debug("probe_xiegu_model_id: incomplete reply from %s", port)
        return None
    frame = data[idx : end_idx + 1]
    if len(frame) < 6:
        logger.debug("probe_xiegu_model_id: malformed reply from %s", port)
        return None

    if frame[4] == 0xFA:
        logger.debug("probe_xiegu_model_id: %s NAKed 0x1D 0x19 (not a Xiegu)", port)
        return None
    if frame[4] != 0x1D or frame[5] != 0x19:
        logger.debug(
            "probe_xiegu_model_id: unexpected reply from %s: %s",
            port,
            frame[:8].hex(),
        )
        return None

    if len(frame) < 9 or b"\xfe" in frame[3:-1] or b"\xff" in frame[3:-1]:
        logger.debug("probe_xiegu_model_id: malformed reply from %s", port)
        return None
    model = bytes(frame[6:-1])
    logger.info("probe_xiegu_model_id: %s is a Xiegu (model id %s)", port, model.hex())
    return model


# ---------------------------------------------------------------------------
# Yaesu CAT probe
# ---------------------------------------------------------------------------

#: Mapping from 4-digit hex model ID string to (model_name, profile_id).
#: IDs are the `ID` CAT answer payload (FT-991A CAT manual, PDF p.11).
_YAESU_CAT_MODEL_MAP: dict[str, tuple[str, str]] = {
    "0840": ("FTX-1", "yaesu_ftx1"),
    "0670": ("FT-991A", "yaesu_ft991a"),
}

_YaesuTransportFactory = Callable[..., Any]


def _default_yaesu_transport_factory() -> _YaesuTransportFactory:
    """Return YaesuCatTransport class, or raise ImportError with hint."""
    from .yaesu_cat.transport import YaesuCatTransport

    return cast(_YaesuTransportFactory, YaesuCatTransport)


async def probe_serial_yaesu_cat(
    port: str,
    baud_rates: list[int] | None = None,
    timeout: float = 0.5,
    *,
    _transport_factory: _YaesuTransportFactory | None = None,
) -> RadioDiscoveryResult | None:
    """Probe a serial port for a Yaesu CAT radio, trying multiple baud rates.

    Sends ``ID;`` at each baud rate and parses the ``ID<model_id>;`` response.

    Args:
        port: Serial device path (e.g. ``/dev/ttyUSB0``).
        baud_rates: Baud rates to try, in order. Defaults to
            :func:`serial_probe_baud_rates` for ``"yaesu_cat"``.
        timeout: Per-baud timeout in seconds.
        _transport_factory: Override for ``YaesuCatTransport`` constructor
            (used in tests).

    Returns:
        :class:`RadioDiscoveryResult` on success, or ``None`` if no Yaesu radio responded.
    """
    if baud_rates is None:
        baud_rates = list(serial_probe_baud_rates("yaesu_cat"))

    try:
        factory = _transport_factory or _default_yaesu_transport_factory()
    except ImportError:
        logger.debug("probe_serial_yaesu_cat: Yaesu CAT backend not available")
        return None

    for baud in baud_rates:
        result = await _try_yaesu_baud(port, baud, timeout, factory)
        if result is not None:
            return result
    return None


async def _try_yaesu_baud(
    port: str,
    baud: int,
    timeout: float,
    factory: _YaesuTransportFactory,
) -> RadioDiscoveryResult | None:
    """Open *port* at *baud* via Yaesu CAT, send ``ID;``, return result or None."""
    logger.debug("probe_serial_yaesu_cat: opening %s @ %d", port, baud)
    transport = factory(
        device=port, baudrate=baud, timeout=timeout, echo_suppression=True
    )
    try:
        await transport.connect()
    except Exception:
        logger.debug("probe_serial_yaesu_cat: cannot open %s @ %d", port, baud)
        return None

    try:
        response = await transport.query("ID;", timeout=timeout)
        return _parse_yaesu_id_response(port, baud, response)
    except Exception:
        logger.debug("probe_serial_yaesu_cat: timeout/error at %s @ %d", port, baud)
        return None
    finally:
        logger.debug("probe_serial_yaesu_cat: closing %s", port)
        try:
            await _finish_close(transport.close())
        except Exception:
            pass
        logger.debug("probe_serial_yaesu_cat: closed %s", port)


def _parse_yaesu_id_response(
    port: str, baud: int, response: str
) -> RadioDiscoveryResult | None:
    """Parse Yaesu CAT ``ID;`` response into a :class:`RadioDiscoveryResult`.

    Expected response (semicolon already stripped by transport): ``ID0840``

    Args:
        port: Serial device path (for building result).
        baud: Baud rate (for building result).
        response: Response string with trailing ``;`` stripped.

    Returns:
        :class:`RadioDiscoveryResult` if response is valid, else ``None``.
    """
    if not response.startswith("ID") or len(response) != 6:
        logger.debug(
            "probe_serial_yaesu_cat: unexpected ID response %r from %s", response, port
        )
        return None

    model_id_str = response[2:]  # "0840"
    entry = _YAESU_CAT_MODEL_MAP.get(model_id_str)
    if entry is None:
        model_name = f"Yaesu ({model_id_str})"
        profile_id = ""
    else:
        model_name, profile_id = entry

    logger.info(
        "probe_serial_yaesu_cat: found radio at %s @ %d — model=%s id=%s",
        port,
        baud,
        model_name,
        model_id_str,
    )
    return RadioDiscoveryResult(
        port=port,
        protocol="yaesu_cat",
        model=model_name,
        profile_id=profile_id,
        baudrate=baud,
        address=model_id_str,
        preferred_baudrate=_profile_baud(profile_id),
    )


# ---------------------------------------------------------------------------
# Kenwood CAT probe (future use)
# ---------------------------------------------------------------------------


async def probe_serial_kenwood_cat(
    port: str,
    baud_rates: list[int] | None = None,
    timeout: float = 0.5,
    *,
    _transport_factory: Any | None = None,
) -> RadioDiscoveryResult | None:
    """Probe a serial port for a Kenwood CAT radio (reserved for future use).

    Args:
        port: Serial device path.
        baud_rates: Baud rates to try (currently unused).
        timeout: Per-baud timeout in seconds (currently unused).
        _transport_factory: Transport factory override (currently unused).

    Returns:
        Always ``None`` until Kenwood CAT transport is implemented.
    """
    return None


def enumerate_serial_ports() -> list[SerialPortCandidate]:
    """Enumerate candidate USB serial ports for Icom radios.

    Returns:
        List of :class:`SerialPortCandidate` objects for ports that pass the
        candidate filter (USB, non-Bluetooth, non-virtual).
    """
    from serial.tools import list_ports

    candidates = []
    for port in list_ports.comports():
        if _is_candidate(port):
            candidates.append(
                SerialPortCandidate(
                    device=port.device,
                    description=port.description,
                    hwid=port.hwid,
                    vid=getattr(port, "vid", None),
                    pid=getattr(port, "pid", None),
                    manufacturer=getattr(port, "manufacturer", None),
                    product=getattr(port, "product", None),
                    serial_number=getattr(port, "serial_number", None),
                )
            )
            logger.debug("Serial candidate: %s (%s)", port.device, port.description)
        else:
            logger.debug("Skipping port: %s (%s)", port.device, port.description)
    return candidates


#: TEST-NET-1 (RFC 5737, documentation only): no real host is behind it.
_DEFAULT_ROUTE_PROBE = ("192.0.2.1", 9)


def _source_address(destination: tuple[str, int]) -> str | None:
    """The local IPv4 address the OS sends from to *destination*.

    Sends nothing: a UDP ``connect`` only records the routing decision, which
    ``getsockname()`` then reports. ``None`` when there is no such route.
    """
    import socket

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.connect(destination)
            address = str(sock.getsockname()[0])
        finally:
            sock.close()
    except OSError:
        return None
    return None if address.startswith("127.") or address == "0.0.0.0" else address


def _local_ipv4_addresses() -> list[str]:
    """Return a best-effort subset of the host's local IPv4 addresses.

    Combines the default-route address — a UDP ``connect`` sends no packet,
    it only makes the OS pick the outbound interface — with, on Windows,
    the IPv4 addresses the hostname resolves to. Loopback and unspecified
    addresses are dropped; duplicates are removed with a stable order.
    """
    import socket
    import sys

    addresses: list[str] = []

    default = _source_address(_DEFAULT_ROUTE_PROBE)
    if default is not None:
        addresses.append(default)

    # Windows-only: there the hostname resolves locally to every adapter's
    # address, and Windows is where the single-adapter broadcast problem is;
    # elsewhere getaddrinfo(gethostname()) can stall for seconds on a name
    # that does not resolve locally (e.g. .local) before the scan's clock
    # even starts. The default-route lookup above runs on every platform.
    if sys.platform == "win32":
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                addresses.append(info[4][0])
        except OSError:
            pass

    unique: list[str] = []
    for address in addresses:
        if address.startswith("127.") or address == "0.0.0.0" or address in unique:
            continue
        unique.append(address)
    return unique


def _lan_scan_addresses() -> list[str | None]:
    """The addresses a LAN scan asks from, one socket each.

    First the one the OS broadcasts from, or ``None`` (an unbound socket) when
    it does not say; then every other local address. Asking from an unbound
    socket and from that same address as well would make two senders of one.
    """
    addresses = [_source_address(("255.255.255.255", LAN_DISCOVERY_PORT))]
    return addresses + [a for a in _local_ipv4_addresses() if a != addresses[0]]


def _lan_sender_id() -> int:
    """This computer's sender id in every LAN "Are You There", never zero.

    Made from the host name and the default-route address, so that two
    computers do not share it, and the same in every process.
    """
    import socket

    name = f"{socket.gethostname()} {_source_address(_DEFAULT_ROUTE_PROBE)}"
    return zlib.crc32(name.encode()) or 1


def _bind_lan_sender(sock: Any, address: str | None = None) -> None:
    """Make *sock* ask from :data:`_LAN_SENDER_PORT`, on *address* if given.

    Another process may be asking at this moment and hold the port: then any
    port serves, as an answer matters more than the radio's list of senders.
    Raises ``OSError`` when *address* itself cannot be bound.
    """
    try:
        sock.bind((address or "", _LAN_SENDER_PORT))
    except OSError as exc:
        logger.debug("LAN probe: port %d not used: %s", _LAN_SENDER_PORT, exc)
        if address is not None:
            sock.bind((address, 0))


def _are_you_there_packet(sender_id: int) -> bytes:
    """Build the 16-byte Icom LAN "Are You There" (ptype 0x03) packet.

    Shared by the :func:`discover_lan_radios` broadcast scan and the
    :func:`probe_lan_radio` unicast probe. *sender_id* must be non-zero:
    the IC-7610 ignores packets with sender_id=0.
    """
    return build_control_packet(
        ptype=PacketType.ARE_YOU_THERE, seq=0, sender_id=sender_id, remote_id=0
    )


def _disconnect_packet(sender_id: int, remote_id: int) -> bytes:
    """Build the 16-byte Icom LAN DISCONNECT (ptype 0x05) packet of a probe.

    Built the way :meth:`rigplane.core.transport.IcomTransport.disconnect`
    builds a session's own goodbye, with the ids of the exchange it ends:
    our *sender_id* — the one the radio saw in the "Are You There" it
    answered — and the radio's *remote_id* from its "I Am Here". The ids
    are what a session's goodbye carries, not what releases: the radio
    takes a DISCONNECT from a host as the end of that host's session,
    whatever sender id the packet carries (measured on the radio,
    2026-12-27, MOR-6784). See :func:`_say_goodbye`.
    """
    return build_control_packet(
        ptype=PacketType.DISCONNECT, seq=0, sender_id=sender_id, remote_id=remote_id
    )


def _say_goodbye(
    sock: Any,
    addr: tuple[str, int],
    *,
    sender_id: int,
    remote_id: int,
    caller: str,
) -> None:
    """Send DISCONNECT to a radio that answered our "Are You There" (MOR-6784).

    Measured on the radio (2026-12-27):

    - Some Icom-protocol LAN radios keep serving only the host whose "Are
      You There" they answered last, until a DISCONNECT from that host
      arrives. Ping and USB keep working there, so the radio only looks
      deaf to every other computer: a probe that never says goodbye leaves
      it bound to this one.
    - The radio takes a DISCONNECT from a host as the end of that host's
      session with it, whatever sender id the packet carries. A probe's
      goodbye sent from this computer would therefore end a session this
      computer holds with the radio in another process.

    So only a caller that holds no session with the radio asks for the
    goodbye (``holds_no_session=True``); by default the probes send none
    and leave a radio they answered bound, because ending a live session
    costs more.

    The goodbye leaves from *sock*, the socket whose probe *addr* answered,
    so it has the same source address as that probe.

    Best effort: a failed send is logged and changes nothing else — not the
    probe's result, not the goodbyes still due to other radios, not the
    socket close that follows.
    """
    try:
        sock.sendto(_disconnect_packet(sender_id, remote_id), addr)
    except OSError as exc:
        logger.warning(
            "%s: goodbye (DISCONNECT) to %s:%d failed: %s",
            caller,
            addr[0],
            addr[1],
            exc,
        )
        return
    logger.debug("%s: said goodbye (DISCONNECT) to %s:%d", caller, addr[0], addr[1])


def _is_unreachable_error(exc: BaseException) -> bool:
    """True when *exc* reports the probed host or network unreachable.

    Covers the no-route / host-down errnos, the ICMP port unreachable
    (as ``ConnectionRefusedError`` / ``ConnectionResetError``) and the
    unresolvable-name ``socket.gaierror``.
    """
    import socket

    if isinstance(exc, (ConnectionRefusedError, ConnectionResetError, socket.gaierror)):
        return True
    return isinstance(exc, OSError) and exc.errno in _PROBE_UNREACHABLE_ERRNOS


async def discover_lan_radios(
    timeout: float = 3.0, *, holds_no_session: bool = False
) -> list[dict[str, object]]:
    """Discover Icom radios on LAN via UDP broadcast ("Are You There").

    The probe is sent from the local IPv4 address the OS broadcasts from and
    from each other enumerated one, a socket each (best-effort). On Windows
    the limited broadcast (255.255.255.255) leaves through a single interface
    unless the socket is bound to another adapter's address. Every socket uses
    the one port and sender id of all LAN probes of this computer
    (:data:`_LAN_SENDER_PORT`). Per-socket receive errors (including the
    WSAECONNRESET Windows raises after an ICMP port-unreachable) are
    tolerated.

    Args:
        timeout: How long to listen for responses, in seconds.
        holds_no_session: The caller states that it holds no session with
            any radio on the network. ``True`` says goodbye to every radio
            that answered, with a DISCONNECT sent from the socket that
            heard it after the last probe of the window: some radios serve
            only the host whose "Are You There" they answered last until it
            says goodbye (:func:`_say_goodbye`, MOR-6784).

            ``False`` (the default) sends no DISCONNECT at all. The radio
            takes a goodbye as the end of this computer's whole session
            with it, whatever sender id the packet carries, and a scan
            cannot know whether a RigPlane server or another program on
            this computer is connected: a radio left answering only this
            computer costs less than a live session ended.

            Residual with ``True``: the radio cannot tell programs apart,
            so a session another program on this computer holds is ended
            just the same. Pass ``True`` only when nothing else on this
            computer is connected to any of these radios.

            ``True`` has to hold for the whole call, not only when it
            starts: do not connect to any of these radios while the scan
            runs. The goodbyes leave during the call, and a cancelled scan
            still sends them, waiting for them before the cancellation is
            raised, so a session opened meanwhile is ended by them.

    Returns:
        List of dicts with keys ``host`` and ``remote_id``.
    """
    import socket
    import time

    # Set from the cancelled or finished awaiting coroutine so the worker
    # thread sends no further probe: it says its goodbyes and closes its
    # sockets instead of listening out the window.
    stop = threading.Event()

    def _scan() -> list[dict[str, object]]:
        # Cancelled before the worker started: nothing is sent.
        if stop.is_set():
            return []

        my_id = _lan_sender_id()
        pkt = _are_you_there_packet(my_id)

        # Enumeration is best-effort: any exception (a chroot without routing,
        # exotic resolver errors) falls back to the unbound socket alone.
        local_addresses: list[str | None]
        try:
            local_addresses = _lan_scan_addresses()
        except Exception:
            local_addresses = [None]

        def _open_probe_socket(address: str | None) -> socket.socket:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                _bind_lan_sender(sock, address)
                sock.settimeout(_LAN_RECV_POLL_INTERVAL)
            except BaseException:
                sock.close()
                raise
            return sock

        found: dict[str, dict[str, object]] = {}
        # Every radio that answered, by the (socket, address) pair it answered
        # on, holding its id: the goodbye is sent from the socket whose probe
        # the radio answered, so it has that probe's source address too
        # (MOR-6784). Insertion order keeps the goodbyes in answer order.
        # Read only under ``holds_no_session``; recorded always, so the two
        # paths differ in nothing but the goodbye.
        answered: dict[tuple[socket.socket, tuple[str, int]], int] = {}
        sockets: list[socket.socket] = []
        # Bound address per socket ("unbound" for the unbound socket), for
        # send-failure log lines.
        labels: dict[socket.socket, str] = {}

        def _listen(sock: socket.socket) -> bool:
            """Read one datagram of *sock* and record the reply in it.

            Returns ``False`` when nothing is queued or the poll timed out.
            A failed read returns ``True``: more may be queued behind it.
            """
            try:
                data, addr = sock.recvfrom(256)
            except (socket.timeout, BlockingIOError):
                return False
            except OSError as exc:
                # Windows surfaces the ICMP port-unreachable for a
                # previous broadcast as ConnectionResetError from
                # recvfrom; any other per-socket error also just
                # skips this poll. A socket in a permanent error
                # state returns immediately, so pace the loop.
                logger.debug("discover: recvfrom failed: %s", exc)
                time.sleep(0.01)
                return True
            if len(data) >= 0x10:
                ptype = struct.unpack_from("<H", data, 4)[0]
                if ptype == 0x04:  # I_AM_HERE
                    remote_id = struct.unpack_from("<I", data, 8)[0]
                    answered[(sock, addr)] = remote_id
                    if addr[0] not in found:
                        logger.info(
                            "discover_lan_radios: found %s id=0x%08X",
                            addr[0],
                            remote_id,
                        )
                    # Dedup by host: a radio answering multiple probes
                    # is recorded once, whichever socket heard it.
                    found[addr[0]] = {"host": addr[0], "remote_id": remote_id}
            return True

        try:
            # A socket that fails to create/bind (address vanished, adapter
            # removed) is logged and skipped; the remaining adapters still get
            # probed, and when none of them opens the unbound socket is used.
            for address in (*local_addresses, None):
                if address is None and sockets:
                    continue
                try:
                    sock = _open_probe_socket(address)
                except OSError as exc:
                    logger.debug("discover: could not bind %s: %s", address, exc)
                else:
                    sockets.append(sock)
                    labels[sock] = address or "unbound"

            # Broadcast on the Icom discovery port. Returns False only if
            # the very first send fails on every socket (no usable socket);
            # a send failure on one socket is logged — the first failure at
            # WARNING with the bound address, repeats at DEBUG — and
            # tolerated so listening continues.
            send_failed: set[socket.socket] = set()

            def _broadcast(*, first: bool) -> bool:
                sent_any = False
                for sock in sockets:
                    try:
                        sock.sendto(bytes(pkt), ("255.255.255.255", LAN_DISCOVERY_PORT))
                        sent_any = True
                    except OSError as exc:
                        if sock in send_failed:
                            logger.debug(
                                "discover: broadcast failed again on %s: %s",
                                labels[sock],
                                exc,
                            )
                        else:
                            send_failed.add(sock)
                            logger.warning(
                                "discover: broadcast failed on %s: %s",
                                labels[sock],
                                exc,
                            )
                return sent_any or not first

            if not _broadcast(first=True):
                return []

            start = time.monotonic()
            deadline = start + timeout
            next_resend = start + _LAN_RESEND_INTERVAL
            while time.monotonic() < deadline:
                if stop.is_set():
                    break
                # Spread retransmits across the window; keep within `timeout`.
                now = time.monotonic()
                if now >= next_resend:
                    _broadcast(first=False)
                    next_resend = now + _LAN_RESEND_INTERVAL
                for sock in sockets:
                    _listen(sock)

            if holds_no_session:
                # One datagram per socket per pass above, so a reply that
                # was already queued when the window ended was never read.
                # Read what is queued now, without waiting: those radios
                # get their goodbye like the others.
                for sock in sockets:
                    sock.settimeout(0.0)
                    for _ in range(_LAN_DRAIN_READS):
                        if not _listen(sock):
                            break
        finally:
            try:
                # Goodbye only here, once the window is over: the scan
                # re-sends its probe across the window, and no "Are You
                # There" may follow a DISCONNECT — it would bind the radio
                # to this host again. Runs on every exit, a failed scan
                # included, for every radio that answered at any time —
                # and only when the caller holds no session: the goodbye
                # ends this computer's session with the radio.
                if holds_no_session:
                    for (sock, addr), remote_id in answered.items():
                        _say_goodbye(
                            sock,
                            addr,
                            sender_id=my_id,
                            remote_id=remote_id,
                            caller="discover_lan_radios",
                        )
            finally:
                for sock in sockets:
                    sock.close()

        return list(found.values())

    future = asyncio.get_running_loop().run_in_executor(None, _scan)
    if not holds_no_session:
        try:
            return await future
        finally:
            stop.set()

    # Shielded: a cancelled caller leaves the worker running, to be waited
    # for below.
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        # A goodbye leaving after the caller has moved on and connected
        # would end that new session. So stop the worker and wait for it,
        # goodbye included, before the cancellation goes out; a further
        # cancel while waiting is held back the same way.
        stop.set()
        await _finish_close(future)
        raise
    finally:
        stop.set()


async def probe_lan_radio(
    host: str,
    port: int = LAN_DISCOVERY_PORT,
    *,
    timeout: float = 3.0,
    holds_no_session: bool = False,
) -> bool:
    """Unicast "Are You There" liveness probe for one Icom LAN radio.

    Asks a known (remembered) radio's control port whether it is
    answering, with the radio's own discovery handshake — the same
    packet :func:`discover_lan_radios` broadcasts — retransmitted every
    0.6 s inside the window. Prefer this over connecting to the control
    port with TCP: the port is UDP, and a real radio may silently drop a
    TCP SYN, making a reachable radio look unreachable.

    Args:
        host: Hostname or IPv4 address of the radio.
        port: UDP control port of the radio.
        timeout: How long to keep probing, in seconds.
        holds_no_session: The caller states that it holds no session with
            the radio. ``True`` says goodbye to the radio at once when it
            answers, with a DISCONNECT from the same socket: some radios
            serve only the host whose "Are You There" they answered last
            until it says goodbye, and this probe never logs in
            (:func:`_say_goodbye`, MOR-6784). A probe that stops without
            having read an answer says goodbye to one already queued on the
            socket; that does not change its result. Only an answer from the
            probed (host, port) gets it: a reply from anywhere else — another
            address, or the target address on another port — is left alone, as
            it may belong to a radio this computer is connected to. No
            further "Are You There" follows the goodbye: the probe returns
            on the target's answer, and its retransmits go to the target
            only.

            ``False`` (the default) sends no DISCONNECT at all. The radio
            takes a goodbye as the end of this computer's whole session
            with it, whatever sender id the packet carries, and a probe
            cannot know whether a RigPlane server or another program on
            this computer is connected: a radio left answering only this
            computer costs less than a live session ended.

            Residual with ``True``: the radio cannot tell programs apart,
            so a session another program on this computer holds is ended
            just the same. Pass ``True`` only when nothing else on this
            computer is connected to the radio.

            ``True`` has to hold for the whole call, not only when it
            starts: do not connect to the radio while the probe runs. The
            goodbye leaves during the call, and a cancelled probe still
            sends it for an answer that has already arrived, waiting for
            that before the cancellation is raised, so a session opened
            meanwhile is ended by it.

    Returns:
        ``True`` on the first "I Am Here" from *host*; ``False`` when the
        window ends with no answer or the OS reports the host unreachable
        (no route, host down, ICMP port unreachable, unresolvable name).
        Never raises for an unreachable host; programming errors raise.
    """
    import socket
    import time

    # Set from the cancelled/finished awaiting coroutine so the worker
    # thread closes its socket promptly instead of holding it until the
    # window ends.
    stop = threading.Event()

    # Resolved before the worker starts, off the event loop: nothing is sent
    # yet, so a cancel during a stalled lookup need not wait for it.
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, family=socket.AF_INET, type=socket.SOCK_DGRAM
        )
    except OSError:  # includes socket.gaierror (unresolvable name)
        return False
    target = infos[0][4]

    def _probe() -> bool:
        my_id = _lan_sender_id()
        pkt = _are_you_there_packet(my_id)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        said_goodbye = False

        def _answer_id(data: bytes, addr: tuple[str, int]) -> int | None:
            """The radio's id when this is the target's "I Am Here"."""
            if len(data) < 0x10 or struct.unpack_from("<H", data, 4)[0] != 0x04:
                return None
            # Only the target address counts (MOR-6784): a reply from any
            # other address may belong to a radio this computer is connected
            # to, and ending that session costs more than leaving it bound.
            # The goodbye needs the port too (see ``_is_probe_target``).
            if addr[0] != target[0]:
                return None
            return int(struct.unpack_from("<I", data, 8)[0])

        def _is_probe_target(addr: tuple[str, int]) -> bool:
            """True when *addr* is the probed target: same address and port."""
            return addr[0] == target[0] and addr[1] == target[1]

        def _goodbye(addr: tuple[str, int], remote_id: int) -> None:
            nonlocal said_goodbye
            said_goodbye = True
            _say_goodbye(
                sock,
                addr,
                sender_id=my_id,
                remote_id=remote_id,
                caller="probe_lan_radio",
            )

        try:
            _bind_lan_sender(sock)
            sock.settimeout(_LAN_RECV_POLL_INTERVAL)

            def _send() -> bool:
                """Send one probe; False when the host is unreachable."""
                try:
                    sock.sendto(pkt, target)
                except OSError as exc:
                    if _is_unreachable_error(exc):
                        logger.info(
                            "probe_lan_radio: %s reported unreachable: %s",
                            host,
                            exc,
                        )
                        return False
                    logger.debug("probe_lan_radio: send failed: %s", exc)
                return True

            # Cancelled before the worker started: nothing is sent.
            if stop.is_set():
                return False
            if not _send():
                return False

            start = time.monotonic()
            deadline = start + timeout
            next_resend = start + _LAN_RESEND_INTERVAL
            # The `now < deadline` loop form (like the scan) also ends a
            # non-positive or NaN window immediately instead of spinning.
            while time.monotonic() < deadline:
                if stop.is_set():
                    return False
                # Spread retransmits across the window; keep within
                # `timeout`.
                now = time.monotonic()
                if now >= next_resend:
                    if not _send():
                        return False
                    next_resend = now + _LAN_RESEND_INTERVAL
                try:
                    data, addr = sock.recvfrom(256)
                except socket.timeout:
                    continue
                except OSError as exc:
                    if _is_unreachable_error(exc):
                        logger.info(
                            "probe_lan_radio: %s reported unreachable: %s",
                            host,
                            exc,
                        )
                        return False
                    # Any other per-socket error just skips this poll; the
                    # socket stays usable, so pace the loop (same tolerance
                    # as the broadcast scan).
                    logger.debug("probe_lan_radio: recvfrom failed: %s", exc)
                    time.sleep(0.01)
                    continue
                remote_id = _answer_id(data, addr)
                if remote_id is None:
                    continue
                # The same address on another port still counts as alive,
                # but only the probed (address, port) gets the goodbye.
                if holds_no_session and _is_probe_target(addr):
                    _goodbye(addr, remote_id)
                logger.info(
                    "probe_lan_radio: %s answered (remote_id=0x%08X)",
                    host,
                    remote_id,
                )
                return True
            return False
        finally:
            try:
                # Cancelled or out of time, an answer may still be queued,
                # its radio bound to this host: read what is there, without
                # waiting, and say goodbye to it.
                if holds_no_session and not said_goodbye:
                    sock.settimeout(0.0)
                    for _ in range(_LAN_DRAIN_READS):
                        try:
                            data, addr = sock.recvfrom(256)
                        except (socket.timeout, BlockingIOError):
                            break
                        except OSError as exc:
                            # More may be queued behind a failed read.
                            logger.debug("probe_lan_radio: recvfrom failed: %s", exc)
                            continue
                        remote_id = _answer_id(data, addr)
                        if remote_id is None:
                            continue
                        if _is_probe_target(addr):
                            _goodbye(addr, remote_id)
                            break
            finally:
                sock.close()

    # Same executor approach as discover_lan_radios: this module's LAN
    # probing already runs its blocking-socket loop in the default
    # executor, so the event loop stays free; the stop event above adds
    # the prompt socket close on cancellation the one-shot probe needs.
    future = asyncio.get_running_loop().run_in_executor(None, _probe)
    if not holds_no_session:
        try:
            return await future
        finally:
            stop.set()

    # Shielded: a cancelled caller leaves the worker running, to be waited
    # for below.
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        # A goodbye leaving after the caller has moved on and connected
        # would end that new session. So stop the worker and wait for it,
        # goodbye included, before the cancellation goes out; a further
        # cancel while waiting is held back the same way.
        stop.set()
        await _finish_close(future)
        raise
    finally:
        stop.set()


def _resolve_xiegu_x6200_override(
    address: int, port: SerialPortCandidate
) -> tuple[str, str] | None:
    """Disambiguate Xiegu X6200 from Icom IC-705 at the shared CI-V address 0xA4.

    Both rigs default to CI-V address 0xA4 (Hamlib ``rigs/icom/xiegu.c``
    ``x6100_priv_caps``; Radioddity *X6200 CI-V implementation V1.0.6*
    PDF page 4). The address probe alone cannot distinguish them, so this
    helper looks at the USB hardware fingerprint instead:

    - X6200 enumerates over a Nanjing QinHeng / WCH CH342 chip
      (``VID:PID = 1A86:55D2``) as a composite dual-ACM device with
      product name ``"USB Dual_Serial"``. IC-705 uses an Icom-made USB
      controller and never matches that fingerprint.
    - Either signal alone is sufficient. VID/PID is the strong match;
      the product-name fallback covers OS-level enumerations where
      ``vid``/``pid`` were not surfaced by pyserial.

    Returns ``(model_name, profile_id)`` when the fingerprint matches;
    otherwise ``None`` (the caller falls back to the address-based
    mapping, which keeps the existing IC-705 behaviour intact). MOR-170.
    """
    if address != 0xA4:
        return None
    if port.vid == 0x1A86 and port.pid == 0x55D2:
        return ("X6200", "xiegu_x6200")
    if port.product and "USB Dual_Serial" in port.product:
        return ("X6200", "xiegu_x6200")
    return None


async def resolve_civ_radio_identity(
    civ: CivProbeResult,
    port: SerialPortCandidate | None = None,
    *,
    _open_serial: _OpenSerial | None = None,
) -> tuple[str, str]:
    """Resolve a CI-V probe hit to ``(model, profile_id)``.

    Single owner of the serial identity rules (MOR-3777), shared by
    :func:`discover_serial_radios` and by setup consumers that probe one
    operator-chosen port:

    1. the CI-V address/model-ID table
       (:func:`rigplane.radios.identify_radio`, ``CIV_PROFILE_MAP``);
    2. the Xiegu-only ``0x1D 0x19`` model-ID opcode at 0xA4 (MOR-226) and
       at 0x00 for a radio that answered the broadcast probe by echoing
       the broadcast address (MOR-4352) — the one extra probe, sent to no
       other address, with *port*/*baud* taken from *civ* and the same
       ``_open_serial`` injection as the CI-V probe. The reply is mapped
       to a profile through the profiles' ``[radio].xiegu_model_id`` data
       and outranks the fingerprint below: the opcode answer comes from
       the radio itself, while a USB VID/PID describes the bridge chip,
       which custom firmware (or a re-cabled port) can present for any
       radio. MOR-4801.
    3. the X6200 USB-hardware fingerprint at the shared 0xA4 address
       (MOR-170), when *port* metadata is supplied — now a fallback for
       radios that stay silent on the opcode (NAK/timeout), never a
       short-circuit that suppresses the radio's own answer.

    Callers own the address/model *match* decision; this helper only
    names what answered.
    """
    from rigplane.profiles import profile_by_xiegu_model_id
    from rigplane.radios import CIV_PROFILE_MAP, identify_radio

    model = identify_radio(civ.address, civ.model_id)
    profile_id = CIV_PROFILE_MAP.get(civ.address, "")
    # Hardware-fingerprint fallback for the IC-705 / X6200 CI-V
    # address collision (both default to 0xA4). MOR-170.
    fingerprint = (
        _resolve_xiegu_x6200_override(civ.address, port) if port is not None else None
    )
    xiegu_override = None
    if civ.address in (0xA4, 0x00):
        # Always ask the radio itself at the shared 0xA4 address: the
        # opcode survives USB-chip changes the hwid fingerprint misses and
        # never mislabels an IC-705 (which NAKs the opcode). MOR-226.
        # MOR-4352 also asks at 0x00: a Xiegu that answered the broadcast
        # probe by echoing the broadcast address (address 0x00 in *civ*,
        # LIVE G7250 2026-11-09) is otherwise "Unknown (0x00)" — the address
        # table cannot name it, but its 0x1D 0x19 reply can.
        # MOR-4801: this probe used to be skipped on a fingerprint match,
        # so any non-X6200 Xiegu behind a CH342 bridge (e.g. an X6100 with
        # custom firmware answering at 0xA4) was silently labeled X6200.
        model_id = await probe_xiegu_model_id(
            civ.port, civ.baud, civ.address, _open_serial=_open_serial
        )
        if model_id is not None:
            # Data-driven mapping through the profiles' [radio]
            # .xiegu_model_id (0x6200 -> X6200, 0x7250 -> G7250): no
            # per-model branch here, and an unlisted Xiegu is named as
            # what it is instead of being mislabeled X6200 (MOR-4352).
            profile = profile_by_xiegu_model_id(model_id)
            if profile is not None:
                xiegu_override = (profile.model, profile.id)
            else:
                xiegu_override = (
                    f"Unknown Xiegu (model id {model_id.hex()})",
                    "",
                )
    if xiegu_override is None:
        # No opcode answer (NAK, timeout, or an address the probe is never
        # sent to): fall back to the fingerprint, then to the address table.
        xiegu_override = fingerprint
    if xiegu_override is not None:
        model, profile_id = xiegu_override
    return model, profile_id


async def _discover_one_port(
    port: SerialPortCandidate,
    *,
    _open_serial: _OpenSerial | None = None,
    _yaesu_transport_factory: _YaesuTransportFactory | None = None,
) -> RadioDiscoveryResult | None:
    """Probe a single candidate port: CI-V → Yaesu CAT → Kenwood CAT.

    Stops after the first successful match for the port.

    Args:
        port: The candidate port to probe.
        _open_serial: Overrides the open step of :func:`rigplane.core.serial_open.open_serial_port`,
            passed through to :func:`probe_serial_civ` (used in tests).
        _yaesu_transport_factory: Override for ``YaesuCatTransport`` constructor
            passed through to :func:`probe_serial_yaesu_cat` (used in tests).

    Returns:
        :class:`RadioDiscoveryResult` on success, or ``None`` if no radio answered.
    """
    # --- CI-V probe ---
    civ = await probe_serial_civ(port.device, _open_serial=_open_serial)
    if civ:
        model, profile_id = await resolve_civ_radio_identity(
            civ, port, _open_serial=_open_serial
        )
        result = RadioDiscoveryResult(
            port=civ.port,
            protocol="civ",
            model=model,
            profile_id=profile_id,
            baudrate=civ.baud,
            address=civ.address,
            description=port.description,
            hwid=port.hwid,
            vid=port.vid,
            pid=port.pid,
            manufacturer=port.manufacturer,
            product=port.product,
            serial_number=port.serial_number,
            usb_audio=await _resolve_profile_usb_audio_metadata(civ.port, profile_id),
            preferred_baudrate=_profile_baud(profile_id),
        )
        if result.low_baud:
            # Below the profile baud a CI-V radio has no scope: hand setup the
            # serial backend's own advice (MOR-4207).
            from ._icom_serial_base import low_baud_scope_guidance

            result.low_baud_hint = low_baud_scope_guidance()
        return result

    # --- Yaesu CAT probe ---
    yaesu = await probe_serial_yaesu_cat(
        port.device,
        _transport_factory=_yaesu_transport_factory,
    )
    if yaesu:
        yaesu.description = port.description
        yaesu.hwid = port.hwid
        yaesu.vid = port.vid
        yaesu.pid = port.pid
        yaesu.manufacturer = port.manufacturer
        yaesu.product = port.product
        yaesu.serial_number = port.serial_number
        yaesu.usb_audio = await _resolve_profile_usb_audio_metadata(
            yaesu.port, yaesu.profile_id
        )
        return yaesu

    # --- Kenwood CAT probe ---
    kenwood = await probe_serial_kenwood_cat(port.device)
    if kenwood:
        kenwood.description = port.description
        kenwood.hwid = port.hwid
        kenwood.vid = port.vid
        kenwood.pid = port.pid
        kenwood.manufacturer = port.manufacturer
        kenwood.product = port.product
        kenwood.serial_number = port.serial_number
        kenwood.usb_audio = await _resolve_profile_usb_audio_metadata(
            kenwood.port, kenwood.profile_id
        )
        return kenwood

    return None


async def discover_serial_radios(
    *,
    _open_serial: _OpenSerial | None = None,
    _yaesu_transport_factory: _YaesuTransportFactory | None = None,
) -> list[RadioDiscoveryResult]:
    """Discover radios connected via USB serial (CI-V, Yaesu CAT, Kenwood CAT).

    Probes all candidate ports concurrently, so the wall time is that of the
    slowest single port rather than the sum. Each port is probed in order:
    CI-V → Yaesu CAT → Kenwood CAT, stopping after the first match.

    Args:
        _open_serial: Overrides the open step of :func:`rigplane.core.serial_open.open_serial_port`,
            passed through to :func:`probe_serial_civ` (used in tests).
        _yaesu_transport_factory: Override for ``YaesuCatTransport`` constructor
            passed through to :func:`probe_serial_yaesu_cat` (used in tests).

    Returns:
        List of :class:`RadioDiscoveryResult` for all detected radios, in
        candidate enumeration order.
    """
    candidates = enumerate_serial_ports()
    tasks = [
        asyncio.ensure_future(
            _discover_one_port(
                port,
                _open_serial=_open_serial,
                _yaesu_transport_factory=_yaesu_transport_factory,
            )
        )
        for port in candidates
    ]
    try:
        probed = await asyncio.gather(*tasks)
    except BaseException:
        # A failed or cancelled scan must not leave sibling probes holding serial ports.
        for task in tasks:
            # A task already cancelling (scan cancellation reached it through gather) is
            # finishing its port close; a second cancel would interrupt that.
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    return [result for result in probed if result is not None]


async def _resolve_profile_usb_audio_metadata(
    port: str, profile_id: str
) -> dict[str, object] | None:
    try:
        identity = get_radio_profile(profile_id).usb_identity if profile_id else None
    except Exception as exc:
        logger.debug("discover_serial_radios: USB audio resolve failed: %s", exc)
        return None
    return await asyncio.to_thread(_resolve_usb_audio_metadata, port, identity)


def _resolve_usb_audio_metadata(
    port: str, usb_identity: UsbAudioIdentity | None
) -> dict[str, object] | None:
    """Return optional USB audio mapping metadata without failing discovery."""
    mapping: AudioDeviceMapping | None
    try:
        mapping = resolve_audio_for_serial_port(port, usb_identity=usb_identity)
    except Exception as exc:
        logger.debug("discover_serial_radios: USB audio resolve failed: %s", exc)
        return None
    if mapping is None:
        return None
    return {
        "rx_device_index": mapping.rx_device_index,
        "tx_device_index": mapping.tx_device_index,
        "serial_port": mapping.serial_port,
        "location_prefix": mapping.location_prefix,
    }


def dedupe_radios(
    lan_radios: list[dict[str, Any]], serial_radios: list[RadioDiscoveryResultDict]
) -> list[GroupedRadio]:
    """Group LAN and serial discovery results by radio identity.

    Two entries are considered the same radio when their ``model`` **and**
    ``address`` (CI-V address) fields match.  Entries that lack either field
    are treated as distinct radios and are never merged.

    Args:
        lan_radios: Dicts from :func:`discover_lan_radios`.
        serial_radios: :meth:`RadioDiscoveryResult.to_dict` of the
            :func:`discover_serial_radios` results.

    Returns:
        List of dicts, each with keys ``model``, ``lan`` (list), ``serial``
        (list).  ``model`` is the display name of the radio.
    """
    radios: dict[tuple[object, ...], GroupedRadio] = {}
    _counter = 0

    for lan in lan_radios:
        model = lan.get("model")
        address = lan.get("address")
        if model is not None and address is not None:
            key: tuple[object, ...] = (model, address)
        else:
            _counter += 1
            key = (f"__unid_lan_{_counter}",)
        if key not in radios:
            radios[key] = {
                "model": model or lan.get("host", "Unknown"),
                "lan": [],
                "serial": [],
            }
        radios[key]["lan"].append(lan)

    for serial in serial_radios:
        model = serial.get("model")
        address = serial.get("address")
        if model is not None and address is not None:
            key = (model, address)
        else:
            _counter += 1
            key = (f"__unid_serial_{_counter}",)
        if key not in radios:
            radios[key] = {"model": model or "Unknown", "lan": [], "serial": []}
        radios[key]["serial"].append(serial)

    return list(radios.values())


class SetupLanConnection(TypedDict):
    """A LAN connection in the ``rigplane.discovery.v1`` setup JSON."""

    type: Literal["lan"]
    backend: Literal["lan"]
    label: str
    host: str
    remoteId: object
    requiresCredentials: bool


class SetupSerialConnection(TypedDict):
    """A USB serial connection in the ``rigplane.discovery.v1`` setup JSON.

    ``baudrate`` is the rate the radio answered at. ``preferredBaudrate``,
    ``lowBaud`` and ``lowBaudHint`` carry :class:`RadioDiscoveryResult`'s
    ``preferred_baudrate`` / ``low_baud`` / ``low_baud_hint`` (MOR-4207), so
    setup can show the scope-baud guidance.
    """

    type: Literal["serial"]
    backend: Literal["serial", "yaesu-cat"]
    label: str
    port: str
    protocol: object
    profileId: object
    baudrate: object
    preferredBaudrate: int | None
    lowBaud: bool
    lowBaudHint: str | None
    address: object
    description: object
    hwid: object
    vid: object
    pid: object
    manufacturer: object
    product: object
    serialNumber: object
    requiresCredentials: bool
    usbAudio: NotRequired[dict[str, object]]


def build_setup_discovery_payload(
    grouped_radios: list[GroupedRadio],
) -> dict[str, Any]:
    """Build stable discovery JSON for setup wizards and managed supervisors.

    Serial entries are :class:`RadioDiscoveryResultDict`; each connection is a
    :class:`SetupLanConnection` or :class:`SetupSerialConnection`.
    """
    radios: list[dict[str, Any]] = []
    for index, radio in enumerate(grouped_radios, start=1):
        connections: list[SetupLanConnection | SetupSerialConnection] = []
        for lan in radio.get("lan", []):
            host = str(lan.get("host", ""))
            remote_id = lan.get("remote_id")
            lan_connection: SetupLanConnection = {
                "type": "lan",
                "backend": "lan",
                "label": f"LAN {host}" if host else "LAN",
                "host": host,
                "remoteId": remote_id,
                "requiresCredentials": True,
            }
            connections.append(lan_connection)

        for serial in radio.get("serial", []):
            port = str(serial.get("port", ""))
            baudrate = serial.get("baudrate")
            protocol = serial.get("protocol", "civ")
            backend: Literal["serial", "yaesu-cat"] = (
                "yaesu-cat" if protocol == "yaesu_cat" else "serial"
            )
            connection: SetupSerialConnection = {
                "type": "serial",
                "backend": backend,
                "label": f"USB serial {port}" if port else "USB serial",
                "port": port,
                "protocol": protocol,
                "profileId": serial.get("profile_id"),
                "baudrate": baudrate,
                "preferredBaudrate": serial.get("preferred_baudrate"),
                "lowBaud": serial.get("low_baud") is True,
                "lowBaudHint": serial.get("low_baud_hint"),
                "address": serial.get("address"),
                "description": serial.get("description"),
                "hwid": serial.get("hwid"),
                "vid": serial.get("vid"),
                "pid": serial.get("pid"),
                "manufacturer": serial.get("manufacturer"),
                "product": serial.get("product"),
                "serialNumber": serial.get("serial_number"),
                "requiresCredentials": False,
            }
            usb_audio = _normalize_usb_audio_metadata(serial.get("usb_audio"))
            if usb_audio is not None:
                connection["usbAudio"] = usb_audio
            connections.append(connection)

        radios.append(
            {
                "id": f"radio-{index}",
                "model": radio.get("model", "Unknown"),
                "connections": connections,
            }
        )

    return {
        "schema": "rigplane.discovery.v1",
        "radios": radios,
        "limitations": {
            "macosUsbAudio": "coreaudio-device-selection",
            "windowsUsbAudio": "manual-device-selection",
            "linuxUsbAudio": "pipewire-or-pulseaudio-device-selection",
        },
    }


def _normalize_usb_audio_metadata(value: object) -> dict[str, object] | None:
    """Convert internal USB audio metadata into stable discovery JSON."""
    if value is None:
        return None
    if not isinstance(value, dict):
        return None

    result: dict[str, object] = {}
    field_map = {
        "rx_device_index": "rxDeviceIndex",
        "tx_device_index": "txDeviceIndex",
        "serial_port": "serialPort",
        "location_prefix": "locationPrefix",
    }
    for source, target in field_map.items():
        if source in value:
            result[target] = value[source]
    return result or None


# ---------------------------------------------------------------------------
# Hamlib-assisted discovery payload builders (MOR-911 — promoted to public API)
# ---------------------------------------------------------------------------


def _camelize_discovery_key(key: str) -> str:
    parts = key.split("_")
    return parts[0] + "".join(part[:1].upper() + part[1:] for part in parts[1:])


def _camelize_discovery_value(value: object) -> object:
    if isinstance(value, dict):
        return {
            _camelize_discovery_key(str(key)): _camelize_discovery_value(item)
            for key, item in value.items()
            if item is not None
        }
    if isinstance(value, list):
        return [_camelize_discovery_value(item) for item in value]
    return value


def _hamlib_catalog_payload(catalog: HamlibModelCatalog) -> HamlibCatalogPayload:
    return {
        "available": catalog.degraded_reason is None and bool(catalog.models),
        "sourceTool": catalog.source_tool,
        "modelCount": len(catalog.models),
        "degradedReason": catalog.degraded_reason,
    }


def _hamlib_evidence_payload(evidence: DiscoveryEvidence) -> HamlibEvidencePayload:
    payload: HamlibEvidencePayload = {
        "source": evidence.source,
        "kind": evidence.kind,
        "status": evidence.status,
    }
    if evidence.detail is not None:
        payload["detail"] = evidence.detail
    return payload


def _hamlib_candidate_payload(
    candidate: DiscoveryCandidate,
    *,
    candidate_id: str,
    auto_selectable: bool,
) -> HamlibCandidatePayload:
    return {
        "id": candidate_id,
        "transport": candidate.transport,
        "address": candidate.address,
        "observedIdentity": cast(
            "dict[str, object]",
            _camelize_discovery_value(candidate.observed_identity),
        ),
        "suggestedBackend": candidate.suggested_backend,
        "suggestedModel": candidate.suggested_model,
        "confidence": candidate.confidence,
        "evidence": [_hamlib_evidence_payload(item) for item in candidate.evidence],
        "safeNextAction": candidate.safe_next_action,
        "autoSelectable": auto_selectable,
    }


def _match_hamlib_catalog_model(
    serial: dict[str, object], catalog: HamlibModelCatalog
) -> Any | None:
    if catalog.degraded_reason is not None:
        return None
    serial_model = str(serial.get("model") or "").lower()
    if not serial_model:
        return None
    serial_tokens = {
        token
        for token in serial_model.replace("-", " ").replace("_", " ").split()
        if token
    }
    for model in sorted(catalog.models.values(), key=lambda item: item.model_id):
        catalog_name = model.name.lower()
        catalog_tokens = {
            token
            for token in catalog_name.replace("-", " ").replace("_", " ").split()
            if token
        }
        if serial_model in catalog_name or serial_tokens <= catalog_tokens:
            return model
    return None


def _build_hamlib_serial_candidate(
    serial: dict[str, object],
    *,
    catalog: HamlibModelCatalog,
    candidate_id: str,
) -> HamlibCandidatePayload:
    catalog_match = _match_hamlib_catalog_model(serial, catalog)
    evidence = [
        DiscoveryEvidence(
            source="serial_discovery",
            kind="identity",
            status="detected",
            detail=str(serial.get("model") or serial.get("protocol") or "serial"),
        )
    ]
    if catalog.degraded_reason is not None:
        evidence.append(
            DiscoveryEvidence(
                source="hamlib_catalog",
                kind="catalog",
                status="degraded",
                detail=catalog.degraded_reason,
            )
        )
    elif catalog_match is not None:
        evidence.append(
            DiscoveryEvidence(
                source="hamlib_catalog",
                kind="model",
                status="catalog_match",
                detail=f"{catalog_match.model_id} {catalog_match.name}",
            )
        )
    else:
        evidence.append(
            DiscoveryEvidence(
                source="hamlib_catalog",
                kind="model",
                status="no_match",
            )
        )

    confidence: Literal["high", "medium", "low"] = (
        "medium" if catalog_match is not None else "low"
    )
    if catalog_match is not None:
        safe_next_action = "run_read_only_validation"
        suggested_model = f"{catalog_match.model_id} {catalog_match.name}"
    elif catalog.degraded_reason is not None:
        safe_next_action = "install_hamlib_then_validate"
        suggested_model = None
    else:
        safe_next_action = "manual_configuration_required"
        suggested_model = None

    candidate = DiscoveryCandidate(
        transport="serial",
        address=str(serial.get("port") or ""),
        observed_identity={
            "model": serial.get("model"),
            "protocol": serial.get("protocol"),
            "profile_id": serial.get("profile_id"),
            "baudrate": serial.get("baudrate", serial.get("baud")),
            "radio_address": serial.get("address"),
            "description": serial.get("description"),
            "hwid": serial.get("hwid"),
            "vid": serial.get("vid"),
            "pid": serial.get("pid"),
            "manufacturer": serial.get("manufacturer"),
            "product": serial.get("product"),
        },
        suggested_backend="hamlib",
        suggested_model=suggested_model,
        confidence=confidence,
        evidence=evidence,
        safe_next_action=safe_next_action,
    )
    return _hamlib_candidate_payload(
        candidate,
        candidate_id=candidate_id,
        auto_selectable=False,
    )


class HamlibAuditPayload(TypedDict):
    """Serialized ``validation.audit`` entry, owned by the probe producer."""

    targetRef: str
    operation: AuditOperation
    status: AuditStatus
    durationMs: int
    detail: NotRequired[str]


class HamlibReportedModel(TypedDict):
    """The model number the endpoint gave, reported as is.

    ``name`` is the local catalog's name for ``modelId``, or ``None`` when the
    number is not in the catalog or no catalog was loaded; the number is
    reported either way, because it travels from the probe and not from the
    ranking.
    """

    modelId: int
    name: str | None


class HamlibValidationPayload(TypedDict):
    """Serialized ``validation`` block of the Hamlib discovery payload.

    What the read-only probe observed, and nothing decided on top of it. Core
    does not reconcile ``reportedModel`` with the model the operator selected
    and does not say whether such a model may be saved: that is the
    consumer's call.

    ``reportedModel`` is ``None`` when the endpoint gave no usable number
    (with several probed endpoints: the first that reported one). ``answered``
    is ``True`` when at least one read (info, frequency, mode, model) came
    back ``ok``, and ``False`` when nothing is listening or nothing answered.
    """

    status: str
    readOnly: bool
    safeOperations: list[AuditOperation]
    targetRefs: list[str]
    frequencyReadable: bool
    modeReadable: bool
    identityEvidence: str
    audit: list[HamlibAuditPayload]
    reportedModel: HamlibReportedModel | None
    answered: bool


class HamlibCatalogPayload(TypedDict):
    """Serialized ``catalog`` block of the Hamlib discovery payload."""

    available: bool
    sourceTool: str | None
    modelCount: int
    degradedReason: str | None


class HamlibMessagePayload(TypedDict):
    """One entry of the Hamlib discovery payload ``messages`` list."""

    severity: str
    code: str
    message: str


class HamlibEvidencePayload(TypedDict):
    """One entry of a Hamlib candidate ``evidence`` list."""

    source: str
    kind: str
    status: str
    detail: NotRequired[str]


class HamlibCandidatePayload(TypedDict):
    """One entry of the Hamlib discovery payload ``candidates`` list."""

    id: str
    transport: str
    address: str
    observedIdentity: dict[str, object]
    suggestedBackend: str
    suggestedModel: str | None
    confidence: str
    evidence: list[HamlibEvidencePayload]
    safeNextAction: str
    autoSelectable: bool


class HamlibSummaryPayload(TypedDict):
    """Serialized ``summary`` block of the Hamlib discovery payload."""

    candidateCount: int
    highConfidenceCount: int
    autoSelectableCount: int


class HamlibDiscoveryPayload(TypedDict):
    """Top level of the ``rigplane.discovery.hamlib.v1`` payload.

    Built by :func:`build_hamlib_discovery_payload` and carried through the
    CLI to :func:`rigplane.cli._discover_hamlib.print_hamlib_human`.
    ``validation`` is present only when endpoints were probed.
    """

    schema: str
    catalog: HamlibCatalogPayload
    candidates: list[HamlibCandidatePayload]
    messages: list[HamlibMessagePayload]
    summary: HamlibSummaryPayload
    validation: NotRequired[HamlibValidationPayload]


def _hamlib_audit_payload(audit: ProbeAuditRecord) -> HamlibAuditPayload:
    payload: HamlibAuditPayload = {
        "targetRef": audit.target_ref,
        "operation": audit.operation,
        "status": audit.status,
        "durationMs": audit.duration_ms,
    }
    if audit.detail is not None:
        payload["detail"] = audit.detail
    return payload


def _hamlib_validation_payload(
    results: list[ProbeResult],
    catalog: HamlibModelCatalog,
) -> HamlibValidationPayload:
    audit_records = [record for result in results for record in result.audit]

    def read_succeeded(operation: AuditOperation) -> bool:
        return any(
            record.operation == operation and record.status == "ok"
            for record in audit_records
        )

    frequency_readable = read_succeeded("read_frequency")
    mode_readable = read_succeeded("read_mode")
    # A parsed model number is identity evidence too: an endpoint may refuse
    # ``\get_info`` and still report its model.
    identity_readable = read_succeeded("read_info") or read_succeeded("read_model")
    high_confidence = any(
        candidate.confidence == "high"
        for result in results
        for candidate in result.candidates
    )
    if high_confidence and frequency_readable and mode_readable:
        status = "confirmed"
    elif frequency_readable or mode_readable or identity_readable:
        status = "partial"
    else:
        status = "unconfirmed"

    # The number is the endpoint's own statement: it is reported even when
    # the catalog cannot name it, and never reconciled with a selection.
    reported_model_id: int | None = None
    for result in results:
        if result.reported_model_id is not None:
            reported_model_id = result.reported_model_id
            break
    reported_model: HamlibReportedModel | None = None
    if reported_model_id is not None:
        catalog_model = catalog.models.get(reported_model_id)
        reported_model = {
            "modelId": reported_model_id,
            "name": catalog_model.name if catalog_model is not None else None,
        }

    payload: HamlibValidationPayload = {
        "status": status,
        "readOnly": True,
        "safeOperations": list(SAFE_PROBE_OPERATIONS),
        "targetRefs": [result.target_ref for result in results],
        "frequencyReadable": frequency_readable,
        "modeReadable": mode_readable,
        "identityEvidence": "available" if identity_readable else "unconfirmed",
        "audit": [_hamlib_audit_payload(record) for record in audit_records],
        "reportedModel": reported_model,
        # Identity evidence already covers the info and model reads, so this
        # is every read the probe attempted: nothing answered at all reads
        # ``False``.
        "answered": frequency_readable or mode_readable or identity_readable,
    }
    return payload


def build_hamlib_discovery_payload(
    *,
    catalog: HamlibModelCatalog,
    serial_radios: list[dict[str, object]],
    serial_scan_enabled: bool,
    candidates_requested: bool,
    validation_results: list[ProbeResult],
) -> HamlibDiscoveryPayload:
    """Build the stable Hamlib-assisted discovery JSON payload.

    Promoted to the public ``rigplane.backends.discovery`` surface (MOR-911)
    so that rigplane-pro and other consumers can import from a stable path
    instead of reaching into ``rigplane.cli._discover_hamlib``.

    Args:
        catalog: A Hamlib model catalog object (with ``degraded_reason`` and
            ``models`` attributes).
        serial_radios: List of serial radio dicts from discovery.
        serial_scan_enabled: Whether serial scanning was active.
        candidates_requested: Whether to include candidate entries in the payload.
        validation_results: Typed probe result objects.

    Returns:
        A dict conforming to the ``rigplane.discovery.hamlib.v1`` schema; its
        ``validation`` entry, when present, is a :class:`HamlibValidationPayload`.
    """
    messages: list[HamlibMessagePayload] = []
    candidates: list[HamlibCandidatePayload] = []

    if catalog.degraded_reason is not None:
        messages.append(
            {
                "severity": "warning",
                "code": "hamlibCatalogUnavailable",
                "message": catalog.degraded_reason,
            }
        )

    if candidates_requested:
        if serial_scan_enabled and not serial_radios:
            messages.append(
                {
                    "severity": "info",
                    "code": "noSerialCandidates",
                    "message": "No serial radio candidates were found.",
                }
            )
        elif not serial_scan_enabled:
            messages.append(
                {
                    "severity": "info",
                    "code": "serialScanSkipped",
                    "message": "Serial scanning was skipped by --lan-only.",
                }
            )
        for index, serial in enumerate(serial_radios, start=1):
            candidates.append(
                _build_hamlib_serial_candidate(
                    serial,
                    catalog=catalog,
                    candidate_id=f"hamlib-serial-{index}",
                )
            )

    for result_index, result in enumerate(validation_results, start=1):
        for candidate_index, candidate in enumerate(result.candidates, start=1):
            candidates.append(
                _hamlib_candidate_payload(
                    candidate,
                    candidate_id=f"hamlib-validation-{result_index}-{candidate_index}",
                    auto_selectable=False,
                )
            )

    high_candidate_ids = [
        str(entry["id"]) for entry in candidates if entry.get("confidence") == "high"
    ]
    if len(high_candidate_ids) == 1:
        for entry in candidates:
            entry["autoSelectable"] = entry["id"] == high_candidate_ids[0]

    payload: HamlibDiscoveryPayload = {
        "schema": "rigplane.discovery.hamlib.v1",
        "catalog": _hamlib_catalog_payload(catalog),
        "candidates": candidates,
        "messages": messages,
        "summary": {
            "candidateCount": len(candidates),
            "highConfidenceCount": len(high_candidate_ids),
            "autoSelectableCount": 1 if len(high_candidate_ids) == 1 else 0,
        },
    }
    if validation_results:
        payload["validation"] = _hamlib_validation_payload(validation_results, catalog)
    return payload


def _is_candidate(port: object) -> bool:
    """Return True if *port* is a plausible USB-connected radio serial port.

    Inclusion criteria (any one is sufficient):
    - The OS reports a USB vendor id for the port (``port.vid`` is set), or
    - The hardware id string contains ``"usb"`` (e.g. ``USB VID:PID=...``), or
    - The device path contains ``"usb"`` (case-insensitive).

    Exclusion criteria (checked first, take precedence):
    - Device path contains ``"bluetooth"`` (case-insensitive)
    - Device path contains ``"debug"``, ``"wlan"``, or ``"spi"`` (virtual ports)

    Anchoring on the USB *identity* rather than only the device-path substring
    matters cross-platform: USB serial radios do not all carry ``"usb"`` in
    their OS device name. macOS uses ``/dev/cu.usbserial-*`` / ``usbmodem*``
    (has ``"usb"``) and Linux ``/dev/ttyUSB*`` for FTDI/CP210x bridges, but
    CDC-ACM composite bridges enumerate as ``/dev/ttyACM*`` on Linux and
    ``COMx`` on Windows — neither contains ``"usb"``. The Xiegu X6200's WCH
    CH342 is exactly such a CDC-ACM device, so the old device-name-only filter
    hard-skipped it on Linux/Windows before any CI-V probe could run (MOR-224).

    Args:
        port: A ``serial.tools.list_ports_common.ListPortInfo`` object.

    Returns:
        ``True`` if the port should be offered as a candidate.
    """
    device: str = getattr(port, "device", "")
    device_lower = device.lower()

    for kw in _BLUETOOTH_KEYWORDS:
        if kw in device_lower:
            return False

    for kw in _VIRTUAL_KEYWORDS:
        if kw in device_lower:
            return False

    if getattr(port, "vid", None) is not None:
        return True
    hwid_lower = str(getattr(port, "hwid", "") or "").lower()
    if "usb" in hwid_lower:
        return True
    return "usb" in device_lower
