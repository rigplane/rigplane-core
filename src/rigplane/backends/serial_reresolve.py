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
- a dual-port adapter's sibling nodes share the serial number, so a
  known ``location`` narrows the match to the interface the session
  used before;
- two matches that cannot be told apart are ambiguous: the old path is
  kept and the ambiguity is reported in one log line.

A session configured on a ``/dev/serial/by-id/*`` symlink needs nothing
here: the kernel re-points the symlink at the re-enumerated node, and
the enumerated identity behind it matches either way.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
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

    @property
    def usable(self) -> bool:
        """Whether this identity can anchor a match at all."""
        return bool(self.serial_number)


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
    device: str, candidates: Sequence[SerialPortCandidate]
) -> SerialPortIdentity | None:
    """The identity of the enumerated port at *device*, or ``None``.

    Called by a backend after every successful open, so the fingerprint
    is always fresh for the *current* adapter — the node just opened may
    itself be a re-resolved one. ``None`` when the node is not listed
    (synthetic test paths) rather than a stale earlier value.
    """
    for candidate in candidates:
        if candidate.device == device:
            return identity_from_candidate(candidate)
    return None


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

    Considers only enumerated nodes other than *current_device* (a
    current node still carrying the same identity is retried as-is by
    the caller). Exactly one identity match resolves to its node. A
    known ``location`` narrows several matches — same serial number,
    dual-port adapter — to the interface the session used before;
    matches that still cannot be told apart (or a location that
    resolves nothing) keep the old path and log one warning.
    """
    if identity is None or not identity.usable:
        return None
    matches = [
        candidate
        for candidate in candidates
        if candidate.device != current_device and _matches(identity, candidate)
    ]
    if not matches:
        return None
    if len(matches) > 1 and identity.location:
        narrowed = [
            candidate
            for candidate in matches
            if identity_from_candidate(candidate).location == identity.location
        ]
        if len(narrowed) == 1:
            matches = narrowed
    if len(matches) != 1:
        logger.warning(
            "serial re-resolve: %d nodes match the USB identity of %s and "
            "cannot be told apart (%s); keeping the old path",
            len(matches),
            current_device,
            ", ".join(sorted(candidate.device for candidate in matches)),
        )
        return None
    return matches[0].device
