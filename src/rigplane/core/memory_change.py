"""Contracts of a checked change to one stored memory channel (MOR-6206)."""

from __future__ import annotations

from dataclasses import dataclass, fields
from hashlib import sha256
from typing import Final, Literal

from .types import MemoryEntry, RepeaterShiftDirection, ToneSquelchType

__all__ = [
    "EMPTY_REVISION",
    "MemoryChange",
    "MemoryChangeOutcome",
    "MemoryChangeReason",
    "MemoryChangeResult",
    "MemoryClearSlot",
    "MemoryCopyFrom",
    "MemoryEdit",
    "MemoryRestore",
    "record_revision",
]

#: The revision of a slot the radio itself reported empty.
EMPTY_REVISION: Final = "empty"

#: ``done``: the slot was read back and holds the requested record.
#: ``changed``: it no longer held what the caller had seen; nothing was sent.
#: ``unreadable``: its record cannot be decoded; nothing was sent.
#: ``refused``: the request was not admitted, or the radio refused it and the
#: slot still holds the old record.
#: ``uncertain``: a write went out and its effect is not proven.
#: ``not_sent``: the change was given up before any write went out.
MemoryChangeOutcome = Literal[
    "done", "changed", "unreadable", "refused", "uncertain", "not_sent"
]

#: Why a change did not end ``done``; the client words it for the user.
MemoryChangeReason = Literal[
    "not_proven",  # record changes are switched off for this radio
    "no_connection",
    "control_lost",  # the caller no longer controls the radio
    "interrupted",  # other commands kept getting in between read and write
    "cannot_read",
    "cannot_keep_old",  # the old record could not be saved on disk
    "slot_changed",
    "unreadable",
    "not_storable",
    "radio_refused",
    "no_answer",
    "read_back_differs",
]


@dataclass(frozen=True, slots=True)
class MemoryEdit:
    """The fields to change in a stored record; ``None`` leaves one alone."""

    name: str | None = None
    frequency_hz: int | None = None
    mode: str | None = None
    filter: int | None = None
    data_mode: bool | None = None
    duplex: RepeaterShiftDirection | None = None
    offset_hz: int | None = None
    tone_mode: ToneSquelchType | None = None
    tone_centihz: int | None = None
    tsql_centihz: int | None = None
    dtcs_code: int | None = None

    def requested(self) -> dict[str, object]:
        """The named changes, keyed like :class:`MemoryEntry`."""
        return {
            field.name: value
            for field in fields(self)
            if (value := getattr(self, field.name)) is not None
        }


@dataclass(frozen=True, slots=True)
class MemoryCopyFrom:
    """Fill the slot with another slot's record, byte for byte."""

    group: int
    channel: int
    #: The source record the caller saw; a source that changed is not copied.
    revision: str


@dataclass(frozen=True, slots=True)
class MemoryRestore:
    """Put back a record RigPlane kept before it changed this same slot."""

    revision: str


@dataclass(frozen=True, slots=True)
class MemoryClearSlot:
    """Empty the slot."""


#: What to do with one slot. Every kind is the same operation: read the slot,
#: compare it with what the caller saw, keep the old record, write, read back.
MemoryChange = MemoryEdit | MemoryCopyFrom | MemoryRestore | MemoryClearSlot


@dataclass(frozen=True, slots=True)
class MemoryChangeResult:
    """How one change ended, with the slot as last read (if it was)."""

    outcome: MemoryChangeOutcome
    reason: MemoryChangeReason | None = None
    #: The underlying message, for logs and for a value that does not fit.
    detail: str | None = None
    entry: MemoryEntry | None = None
    #: The revision of the slot as last read; ``None`` when it was not read.
    revision: str | None = None
    #: The record this change replaced, kept for :class:`MemoryRestore`.
    kept_revision: str | None = None


def record_revision(record: bytes | None) -> str:
    """The fingerprint of one slot's record bytes; ``None`` is an empty slot."""
    return EMPTY_REVISION if record is None else sha256(record).hexdigest()
