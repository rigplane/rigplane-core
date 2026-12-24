"""Contracts of a checked change to one stored memory channel (MOR-6206)."""

from __future__ import annotations

from dataclasses import dataclass, fields
from hashlib import sha256
from typing import Final, Literal

from .types import MemoryEntry, RepeaterShiftDirection, ToneSquelchType

__all__ = [
    "EMPTY_REVISION",
    "MemoryChangeOutcome",
    "MemoryChangeResult",
    "MemoryEdit",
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
class MemoryChangeResult:
    """How one change ended, with the slot as last read (if it was)."""

    outcome: MemoryChangeOutcome
    reason: str | None = None
    entry: MemoryEntry | None = None
    revision: str | None = None


def record_revision(record: bytes | None) -> str:
    """The fingerprint of one slot's record bytes; ``None`` is an empty slot."""
    return EMPTY_REVISION if record is None else sha256(record).hexdigest()
