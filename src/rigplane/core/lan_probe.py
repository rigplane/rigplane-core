"""Shared LAN "Are You There" unicast probe: one mechanism for all callers.

Both :func:`rigplane.backends.discovery.probe_lan_radio` and
:meth:`rigplane.core.transport.IcomTransport.radio_answers` ask one known
radio whether it is answering, with the radio's own discovery handshake.
The exchange lives here, once — an unconnected UDP socket (so an answer
from the target address on another port is heard instead of being
filtered by the kernel, MOR-6716), retransmitted across the window, with
the target's "I Am Here" as the only answer that counts. Callers differ
only in how they run it (thread, timeout, goodbye); the response handling
and completion rules below are the probe's, unchanged.

Layering: this is :mod:`rigplane.core`, importable from both
:mod:`rigplane.backends.discovery` and :mod:`rigplane.core.transport`
(the runtime must not import the backends).
"""

from __future__ import annotations

import errno
import logging
import struct
import threading
from dataclasses import dataclass
from typing import Any

from rigplane.core.transport import build_control_packet
from rigplane.core.types import PacketType

__all__ = [
    "UnicastLanProbe",
    "run_unicast_lan_probe",
]

logger = logging.getLogger(__name__)

#: Re-send the LAN "Are You There" probe periodically across the listen
#: window so a single dropped UDP packet (or brief control-port contention)
#: does not hide a radio for the entire window; shared by the broadcast scan
#: and the unicast probe.
_LAN_RESEND_INTERVAL = 0.6
#: Per-socket receive poll. Polling N sockets costs up to N × 50 ms per
#: loop iteration, so a scan may overshoot its deadline by that much.
_LAN_RECV_POLL_INTERVAL = 0.05
#: Reads at most from each socket once a LAN probing call stops listening
#: (under ``holds_no_session``), so a reply that was already queued then
#: still gets its goodbye. Small and fixed: neither the scan nor the
#: unicast probe lingers on a busy socket.
_LAN_DRAIN_READS = 32


@dataclass(frozen=True, slots=True)
class UnicastLanProbe:
    """One "Are You There" liveness question to a known radio (MOR-3669).

    The typed contract between this layer and its callers: everything the
    shared exchange needs, nothing about how the caller runs it.

    Attributes:
        target: Resolved ``(host, port)`` the question is sent to.
        timeout: How long to keep probing, in seconds.
        holds_no_session: The caller holds no session with the radio:
            say goodbye to it at once when it answers, with a DISCONNECT
            from the same socket. Only an answer from the probed
            ``(host, port)`` gets one: a reply from anywhere else — another
            address, or the target address on another port — still counts
            the radio alive (MOR-6716) but is left alone, as it may belong
            to a radio this computer is connected to.
        local_host: Local interface to bind the socket to, or ``None`` for
            an unbound socket.
        caller: Name used in log lines (the calling probe).
    """

    target: tuple[str, int]
    timeout: float = 3.0
    holds_no_session: bool = False
    local_host: str | None = None
    caller: str = "lan_probe"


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


def _are_you_there_packet(sender_id: int) -> bytes:
    """Build the 16-byte Icom LAN "Are You There" (ptype 0x03) packet.

    Shared by the broadcast scan and the unicast probe. *sender_id* must
    be non-zero: the IC-7610 ignores packets with sender_id=0.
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


def _answer_remote_id(
    data: bytes, addr: tuple[str, int], target: tuple[str, int]
) -> int | None:
    """The radio's id when this is the target's "I Am Here", else ``None``."""
    if len(data) < 0x10 or struct.unpack_from("<H", data, 4)[0] != 0x04:
        return None
    # Only the target address counts (MOR-6784): a reply from any other
    # address may belong to a radio this computer is connected to, and
    # ending that session costs more than leaving it bound. The goodbye
    # needs the port too (see ``_is_probe_target``).
    if addr[0] != target[0]:
        return None
    return int(struct.unpack_from("<I", data, 8)[0])


def _is_probe_target(addr: tuple[str, int], target: tuple[str, int]) -> bool:
    """True when *addr* is the probed target: same address and port."""
    return addr[0] == target[0] and addr[1] == target[1]


def run_unicast_lan_probe(probe: UnicastLanProbe, *, stop: threading.Event) -> bool:
    """Ask the target's control port once; report whether it answered.

    Blocking: run in an executor, never on the event loop. Returns ``True``
    on the first "I Am Here" from the target address — on any port, since
    the socket is unconnected and the kernel filters nothing (MOR-6716) —
    ``False`` when the window ends with no answer or the OS reports the
    host unreachable. Never raises for an unreachable host; local socket
    construction errors propagate to the caller, whose own rule (raise vs.
    ``False``) applies.
    """
    import random
    import socket
    import time

    target = probe.target
    my_id = random.randint(1, 0xFFFFFFFF)
    pkt = _are_you_there_packet(my_id)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if probe.local_host is not None:
        try:
            sock.bind((probe.local_host, 0))
        except OSError as exc:
            logger.debug(
                "%s: bind to %s failed: %s", probe.caller, probe.local_host, exc
            )
            sock.close()
            return False
    said_goodbye = False

    def _goodbye(addr: tuple[str, int], remote_id: int) -> None:
        nonlocal said_goodbye
        said_goodbye = True
        _say_goodbye(
            sock,
            addr,
            sender_id=my_id,
            remote_id=remote_id,
            caller=probe.caller,
        )

    try:
        sock.settimeout(_LAN_RECV_POLL_INTERVAL)

        def _send() -> bool:
            """Send one probe; False when the host is unreachable."""
            try:
                sock.sendto(pkt, target)
            except OSError as exc:
                if _is_unreachable_error(exc):
                    logger.info(
                        "%s: %s reported unreachable: %s",
                        probe.caller,
                        target[0],
                        exc,
                    )
                    return False
                logger.debug("%s: send failed: %s", probe.caller, exc)
            return True

        # Cancelled before the worker started: nothing is sent.
        if stop.is_set():
            return False
        if not _send():
            return False

        start = time.monotonic()
        deadline = start + probe.timeout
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
                        "%s: %s reported unreachable: %s",
                        probe.caller,
                        target[0],
                        exc,
                    )
                    return False
                # Any other per-socket error just skips this poll; the
                # socket stays usable, so pace the loop (same tolerance
                # as the broadcast scan).
                logger.debug("%s: recvfrom failed: %s", probe.caller, exc)
                time.sleep(0.01)
                continue
            remote_id = _answer_remote_id(data, addr, target)
            if remote_id is None:
                continue
            # The same address on another port still counts as alive,
            # but only the probed (address, port) gets the goodbye.
            if probe.holds_no_session and _is_probe_target(addr, target):
                _goodbye(addr, remote_id)
            logger.info(
                "%s: %s answered (remote_id=0x%08X)",
                probe.caller,
                target[0],
                remote_id,
            )
            return True
        return False
    finally:
        try:
            # Cancelled or out of time, an answer may still be queued,
            # its radio bound to this host: read what is there, without
            # waiting, and say goodbye to it.
            if probe.holds_no_session and not said_goodbye:
                sock.settimeout(0.0)
                for _ in range(_LAN_DRAIN_READS):
                    try:
                        data, addr = sock.recvfrom(256)
                    except (socket.timeout, BlockingIOError):
                        break
                    except OSError as exc:
                        # More may be queued behind a failed read.
                        logger.debug("%s: recvfrom failed: %s", probe.caller, exc)
                        continue
                    remote_id = _answer_remote_id(data, addr, target)
                    if remote_id is None:
                        continue
                    if _is_probe_target(addr, target):
                        _goodbye(addr, remote_id)
                        break
        finally:
            sock.close()
