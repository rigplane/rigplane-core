"""Stable, dependency-free vocabulary for TX interlock policy metadata."""

from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    "RECEIVE_ONLY_STOP_BODIES",
    "TX_INTERLOCK_COMMAND_FAMILY_METADATA",
    "TxInterlockCommandFamily",
    "TxInterlockCommandFamilyMetadata",
    "TxInterlockDisposition",
    "civ_body_starts_or_arms_transmission",
]


class TxInterlockDisposition(StrEnum):
    """The fixed safety class assigned to a typed command."""

    ALWAYS_PASS = "always-pass"
    TX_SAFE = "tx-safe"
    DEFER = "defer"
    BLOCK = "block"


class TxInterlockCommandFamily(StrEnum):
    """Stable, generic families with an owner-ruled base disposition."""

    PTT_OFF = "ptt-off"
    POWER_OFF = "power-off"
    SCAN_STOP = "scan-stop"
    TUNER_OFF = "tuner-off"
    POWER_ON = "power-on"
    PTT_ON = "ptt-on"
    RAW_CIV = "raw-civ"
    SCAN_START = "scan-start"
    ANTENNA_SWITCH = "antenna-switch"
    TUNER_ENGAGE = "tuner-engage"
    FREQUENCY = "frequency"
    MODE = "mode"
    BAND = "band"
    VFO_SELECT = "vfo-select"
    VFO_CONTENTS = "vfo-contents"
    VFO_TOPOLOGY = "vfo-topology"
    MEMORY = "memory"
    RIT_XIT = "rit-xit"


@dataclass(frozen=True, slots=True)
class TxInterlockCommandFamilyMetadata:
    """One generic family and its non-negotiable typed-policy disposition."""

    family: TxInterlockCommandFamily
    base_disposition: TxInterlockDisposition


TX_INTERLOCK_COMMAND_FAMILY_METADATA = (
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.PTT_OFF, TxInterlockDisposition.ALWAYS_PASS
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.POWER_OFF, TxInterlockDisposition.ALWAYS_PASS
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.SCAN_STOP, TxInterlockDisposition.ALWAYS_PASS
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.TUNER_OFF, TxInterlockDisposition.ALWAYS_PASS
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.POWER_ON, TxInterlockDisposition.TX_SAFE
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.PTT_ON, TxInterlockDisposition.BLOCK
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.RAW_CIV, TxInterlockDisposition.BLOCK
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.SCAN_START, TxInterlockDisposition.BLOCK
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.ANTENNA_SWITCH, TxInterlockDisposition.BLOCK
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.TUNER_ENGAGE, TxInterlockDisposition.BLOCK
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.FREQUENCY, TxInterlockDisposition.TX_SAFE
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.MODE, TxInterlockDisposition.TX_SAFE
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.BAND, TxInterlockDisposition.TX_SAFE
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.VFO_SELECT, TxInterlockDisposition.TX_SAFE
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.VFO_CONTENTS, TxInterlockDisposition.TX_SAFE
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.VFO_TOPOLOGY, TxInterlockDisposition.DEFER
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.MEMORY, TxInterlockDisposition.DEFER
    ),
    TxInterlockCommandFamilyMetadata(
        TxInterlockCommandFamily.RIT_XIT, TxInterlockDisposition.TX_SAFE
    ),
)

#: Bare CI-V bodies a receive-only profile may still send (MOR-7002): the
#: PTT-off actuation (``1C 00 00``), the tuner-off actuation (``1C 01 00``),
#: the voice TX memory stop (``28 00 00``), and the CW stop (``17 FF``).
RECEIVE_ONLY_STOP_BODIES: tuple[bytes, ...] = (
    b"\x1c\x00\x00",
    b"\x1c\x01\x00",
    b"\x28\x00\x00",
    b"\x17\xff",
)


def civ_body_starts_or_arms_transmission(body: bytes) -> bool:
    """True when a bare CI-V body starts or arms a transmission (MOR-7002).

    The body is the frame payload after the ``to``/``from`` addresses and
    before the trailing ``FD``: command, optional sub, then data bytes.

    A ``1C 00`` (PTT) or ``1C 01`` (tuner) body counts only with data other
    than exactly ``00`` — a status read with no data starts nothing. A
    ``17`` (CW) body counts with anything but exactly ``FF``, the bare
    ``17`` included. A ``28 00`` (voice TX memory) body counts with data
    other than exactly ``00``, the bare ``28 00`` included. A ``22 00``
    (DV data) body counts with or without data. A ``16 46`` (VOX) or
    ``16 47`` (anti-VOX) body counts with data other than exactly ``00`` —
    a status read with no data starts nothing. Anything else never counts.
    """
    if not body:
        return False
    command = body[0]
    if command == 0x17:
        return bytes(body[1:]) != b"\xff"
    if len(body) < 2:
        return False
    sub = body[1]
    rest = bytes(body[2:])
    if command == 0x1C:
        if sub in (0x00, 0x01):
            return rest != b"" and rest != b"\x00"
        return False
    if command == 0x28:
        return sub == 0x00 and rest != b"\x00"
    if command == 0x22:
        return sub == 0x00
    if command == 0x16:
        return sub in (0x46, 0x47) and rest != b"" and rest != b"\x00"
    return False
