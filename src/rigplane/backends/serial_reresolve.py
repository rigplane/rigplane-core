"""Re-resolve a serial device node by its stable USB identity (MOR-5664).

After a mid-session USB serial drop, a re-enumerated adapter can come
back as another node (Linux hands it the next free ``/dev/ttyUSB*``).
A reconnect loop that keeps opening the stored node then never
recovers. This module is the one rule every serial backend shares for
finding the radio again — no per-radio or per-model branch:

- the backend captures the adapter's USB identity at every successful
  open (:func:`capture_serial_port_identity`): ``vid``/``pid``/
  ``serial_number`` and the pyserial ``location``, whose interface
  suffix (``1-2:1.0`` vs ``1-2:1.1``) tells the nodes of a dual-port
  adapter apart;
- when the stored node cannot be opened, or stays silent across
  several reopens, the backend re-enumerates and re-resolves through
  :func:`resolve_serial_port_by_identity`, then opens the result.

Safety rules, shared by all callers:

- a candidate whose *known* identity fields differ is never adopted —
  a session never lands on another radio's port;
- a match needs the non-empty ``serial_number``: ``vid``/``pid`` alone
  describe the adapter model, not the instance (two identical
  adapters), and an empty string is no fingerprint;
- a dual-port adapter (CP2105) exposes two nodes with the SAME serial
  number, so the serial alone would move a session to the other
  interface. The session therefore never leaves its node while that
  node is still enumerated with the same identity, and a candidate is
  adopted only when its USB interface — the part of ``location`` after
  the last ``:`` (``1-2:1.0`` vs ``1-2:1.1``) — is the captured one;
- where ``location`` carries no interface suffix (macOS) two sibling
  nodes cannot be told apart at all: when more than one enumerated
  node carried the serial number at capture time, the session never
  switches, even to the only match;
- matches that still cannot be told apart are ambiguous: the old path
  is kept and the ambiguity is reported in one log line.

A session configured on a ``/dev/serial/by-id/*`` symlink needs nothing
here: the kernel re-points the symlink at the re-enumerated node, and
the enumerated identity behind it matches either way.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Sequence

if TYPE_CHECKING:
    from .discovery import SerialPortCandidate

__all__ = [
    "SerialPortIdentity",
    "capture_serial_port_identity",
    "identity_from_candidate",
    "resolve_serial_port_by_identity",
]

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SerialPortIdentity:
    """The stable USB identity of the adapter behind one serial node.

    ``serial_number`` of ``None`` (or the empty string pyserial surfaces
    for a stripped-descriptor adapter) is "no fingerprint" — such an
    identity never matches, on any field, for a switch.
    """

    serial_number: str | None = None
    vid: int | None = None
    pid: int | None = None
    location: str | None = None
    # Set at capture time when another enumerated node carried the same
    # serial number and no interface suffix could tell the nodes apart
    # (macOS): a switch could land on the sibling interface, so there is
    # none.
    sibling_indistinguishable: bool = False

    @property
    def usable(self) -> bool:
        """Whether this identity can anchor a match at all."""
        return bool(self.serial_number)

    @property
    def interface(self) -> str | None:
        """The USB interface of the captured node, or ``None`` (unknown)."""
        return _interface_of(self.location)


def _interface_of(location: str | None) -> str | None:
    """The USB interface in a pyserial ``location``, or ``None``.

    Linux and Windows end the location in the interface suffix
    (``1-2:1.0``, ``1-2:x.1``): the part after the last ``:``. macOS
    reports no interface, and a host that surfaces no location at all
    gives ``None`` — the nodes of a dual-port adapter are then
    indistinguishable.
    """
    if not location:
        return None
    _, separator, suffix = location.rpartition(":")
    return suffix if separator and suffix else None


def _serial_of(value: str | None) -> str | None:
    """Normalize the fingerprint: an empty string is no fingerprint."""
    return value or None


def identity_from_candidate(candidate: SerialPortCandidate) -> SerialPortIdentity:
    """The identity of one enumerated port."""
    return SerialPortIdentity(
        serial_number=_serial_of(candidate.serial_number),
        vid=candidate.vid,
        pid=candidate.pid,
        location=getattr(candidate, "location", None),
    )


def capture_serial_port_identity(
    device: str,
    candidates: Sequence[SerialPortCandidate],
    previous: SerialPortIdentity | None = None,
) -> SerialPortIdentity | None:
    """The identity of the enumerated port at *device*, or ``None``.

    Called by a backend after every successful open, so the fingerprint
    is always fresh for the *current* adapter — the node just opened may
    itself be a re-resolved one. ``None`` when the node is not listed
    (synthetic test paths) rather than a stale earlier value.

    *previous* is the identity captured before this open. A node known
    to be another adapter's (another adapter took the old node's name)
    never replaces it: the fingerprint must stay the radio's own, or a
    later re-resolve would look for the wrong adapter.

    Records (``sibling_indistinguishable``) whether another enumerated
    node already shared this serial number while no interface suffix
    tells the nodes apart.
    """
    for candidate in candidates:
        if candidate.device != device:
            continue
        identity = identity_from_candidate(candidate)
        if (
            previous is not None
            and previous.usable
            and not _matches(previous, candidate)
        ):
            logger.warning(
                "serial identity: node %s now carries another adapter's USB "
                "identity (%s); keeping the one captured before",
                device,
                identity.serial_number,
            )
            return previous
        if (
            identity.interface is None
            and _shared_serial_count(identity, candidates) > 1
        ):
            identity = replace(identity, sibling_indistinguishable=True)
        return identity
    return None


def _shared_serial_count(
    identity: SerialPortIdentity, candidates: Sequence[SerialPortCandidate]
) -> int:
    """How many enumerated nodes carry *identity*'s serial number."""
    return sum(
        1
        for candidate in candidates
        if _serial_of(candidate.serial_number) == identity.serial_number
    )


def _matches(identity: SerialPortIdentity, candidate: SerialPortCandidate) -> bool:
    """Whether *candidate* can be the same adapter node as *identity*.

    Requires the non-empty serial number; a vid/pid *known* to differ
    (reported on both sides, unequal) rejects, closing coincidental
    cross-vendor serial-string collisions. An unreported vid/pid
    (``None``) neither matches nor rejects.
    """
    other = identity_from_candidate(candidate)
    if not identity.serial_number or other.serial_number != identity.serial_number:
        return False
    if identity.vid is not None and other.vid not in (None, identity.vid):
        return False
    if identity.pid is not None and other.pid not in (None, identity.pid):
        return False
    return True


def resolve_serial_port_by_identity(
    identity: SerialPortIdentity | None,
    current_device: str,
    candidates: Sequence[SerialPortCandidate],
) -> str | None:
    """The node the session should reopen instead, or ``None``.

    ``None`` means "keep the current path":

    - the current node is still enumerated with the same identity —
      nothing re-enumerated, whatever is wrong with it (it fails to
      open, or the radio is silent) is not a reason to leave it, and on
      a dual-port adapter the only other node is the sibling interface;
    - the captured node could not be told from its sibling (macOS);
    - no candidate carries the identity on the captured interface.

    A candidate is the same adapter node only when its serial number
    matches, its vid/pid are not known to differ, and its USB interface
    is the captured one — a candidate is never adopted on the serial
    number alone. Matches that still cannot be told apart keep the old
    path and log one warning.
    """
    if identity is None or not identity.usable:
        return None
    current = next(
        (candidate for candidate in candidates if candidate.device == current_device),
        None,
    )
    if current is not None and _matches(identity, current):
        return None
    if identity.sibling_indistinguishable:
        return None
    interface = identity.interface
    matches = [
        candidate
        for candidate in candidates
        if candidate.device != current_device
        and _matches(identity, candidate)
        and _interface_of(candidate.location) == interface
    ]
    if len(matches) != 1:
        if matches:
            logger.warning(
                "serial re-resolve: %d nodes match the USB identity of %s and "
                "cannot be told apart (%s); keeping the old path",
                len(matches),
                current_device,
                ", ".join(sorted(candidate.device for candidate in matches)),
            )
        return None
    return matches[0].device
