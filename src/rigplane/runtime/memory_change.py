"""One checked change of one stored memory channel (MOR-6206, MOR-6207).

Edit, undo, copy and clear are the same operation under one hold of the
memory-slot lock: read the slot, compare it with what the caller saw, keep the
old record on disk, write by number, read back. Nothing is sent when the slot
changed or cannot be read, and an unproven write is reported ``uncertain`` and
never repeated. Moving a channel is a copy followed by a clear of the source,
two of these operations.

The shape of the operation (addressed read, compare, keep, write, read back,
inside the commander's interference scope) is taken from the parked branch
``codex/mor-6205-checked-memory-write``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, assert_never

from rigplane.commands import parse_ack_nak
from rigplane.commands._memory_edit import check_record_fits, edit_memory_record
from rigplane.core.exceptions import (
    ConnectionError,
    RigplaneError,
    StaleBeforeWireError,
)
from rigplane.core.memory_change import (
    EMPTY_REVISION,
    MemoryChange,
    MemoryChangeResult,
    MemoryClearSlot,
    MemoryCopyFrom,
    MemoryEdit,
    MemoryRestore,
    record_revision,
)
from rigplane.core.types import MemoryEntry, MemoryProfile

from .memory_kept_records import keep_record, kept_record
from .memory_slot_lock import memory_slot_operation

if TYPE_CHECKING:
    from .radio import CoreRadio

__all__ = ["change_memory_slot"]

_LINK_ERRORS = (RigplaneError, asyncio.TimeoutError, OSError)
#: A frame of another task between our read and our write makes the read
#: stale. The write is then refused before the wire and the whole operation
#: starts over, like the split-mode write (MOR-3743).
_ATTEMPTS = 3


class _Stop(Exception):
    """The change ends here, with nothing written."""

    def __init__(self, result: MemoryChangeResult) -> None:
        self.result = result


async def change_memory_slot(
    radio: CoreRadio,
    group: int,
    channel: int,
    expected: str,
    change: MemoryChange,
    *,
    is_current: Callable[[], bool] | None = None,
) -> MemoryChangeResult:
    """Apply ``change`` to one slot if it still holds revision ``expected``.

    ``is_current`` is the caller's own right to write (its control session);
    it is checked again at the moment of the write.
    """
    memory = radio._profile.memory
    if memory is None or not memory.record_changes_proven:
        return MemoryChangeResult("refused", "not_proven")
    try:
        radio._check_connected()
    except ConnectionError as exc:
        return MemoryChangeResult("not_sent", "no_connection", str(exc))
    radio._start_civ_worker()
    commander = radio._commander
    if commander is None:
        return MemoryChangeResult("not_sent", "no_connection")
    for _ in range(_ATTEMPTS):
        try:
            async with (
                memory_slot_operation(radio),
                commander.interference_scope() as scope,
            ):

                def current() -> bool:
                    return scope.is_current() and (is_current is None or is_current())

                return await _change_once(
                    radio, memory, group, channel, expected, change, current
                )
        except _Stop as stop:
            return stop.result
        except StaleBeforeWireError:
            if is_current is not None and not is_current():
                return MemoryChangeResult("not_sent", "control_lost")
    return MemoryChangeResult("not_sent", "interrupted")


async def _change_once(
    radio: CoreRadio,
    memory: MemoryProfile,
    group: int,
    channel: int,
    expected: str,
    change: MemoryChange,
    current: Callable[[], bool],
) -> MemoryChangeResult:
    old_entry, old = await _read_expected(radio, memory, group, channel, expected)
    new = await _new_record(radio, memory, group, channel, old, change)
    seen = MemoryChangeResult("done", entry=old_entry, revision=record_revision(old))
    if new == old:
        return seen
    if new is None:
        frame = radio._commands.build_memory_clear(
            memory, group, channel, to_addr=radio._radio_addr
        )
    else:
        frame = radio._commands.build_memory_record_set(
            new, memory, group, channel, to_addr=radio._radio_addr
        )
    kept: str | None = None
    if old is not None:
        try:
            kept = keep_record(radio._profile.model, group, channel, old)
        except OSError as exc:
            raise _Stop(
                replace(
                    seen,
                    outcome="not_sent",
                    reason="cannot_keep_old",
                    detail=str(exc),
                )
            ) from exc
    # From here on the radio may have applied the write.
    try:
        answer = await radio._send_civ_expect(
            frame, label=f"memory change {group}/{channel}", is_current=current
        )
        accepted = parse_ack_nak(answer)
        if accepted is None:
            # An echo of our own frame looks exactly like a read of the slot,
            # so a read-back now would prove nothing.
            return MemoryChangeResult("uncertain", "no_answer", kept_revision=kept)
        after_entry, after = await radio._read_memory_slot(memory, group, channel)
    except StaleBeforeWireError:
        raise
    except _LINK_ERRORS as exc:
        return MemoryChangeResult(
            "uncertain", "no_answer", str(exc), kept_revision=kept
        )
    result = MemoryChangeResult(
        "done",
        entry=after_entry,
        revision=record_revision(after),
        kept_revision=kept,
    )
    if after == new:
        return result
    if after == old and not accepted:
        return replace(result, outcome="refused", reason="radio_refused")
    return replace(result, outcome="uncertain", reason="read_back_differs")


async def _read_expected(
    radio: CoreRadio, memory: MemoryProfile, group: int, channel: int, expected: str
) -> tuple[MemoryEntry, bytes | None]:
    """The slot as it is now, or :class:`_Stop` when it is not ``expected``."""
    try:
        entry, record = await radio._read_memory_slot(memory, group, channel)
    except _LINK_ERRORS as exc:
        raise _Stop(MemoryChangeResult("not_sent", "cannot_read", str(exc))) from exc
    if entry.unreadable:
        raise _Stop(MemoryChangeResult("unreadable", "unreadable", entry=entry))
    revision = record_revision(record)
    if revision != expected:
        raise _Stop(
            MemoryChangeResult(
                "changed", "slot_changed", entry=entry, revision=revision
            )
        )
    return entry, record


async def _new_record(
    radio: CoreRadio,
    memory: MemoryProfile,
    group: int,
    channel: int,
    old: bytes | None,
    change: MemoryChange,
) -> bytes | None:
    """The bytes the slot should hold; ``None`` empties it."""
    data_mode_count = radio._profile.data_mode_count
    try:
        match change:
            case MemoryClearSlot():
                return None
            case MemoryEdit():
                if old is None:
                    raise ValueError("an empty channel cannot be edited")
                return edit_memory_record(
                    old,
                    change,
                    memory,
                    group,
                    channel,
                    modes=radio._profile.modes,
                    ctcss_tones_centihz=radio._profile.ctcss_tones_centihz,
                    data_mode_count=data_mode_count,
                )
            case MemoryRestore():
                if change.revision == EMPTY_REVISION:
                    return None
                record = kept_record(
                    radio._profile.model, group, channel, change.revision
                )
                if record is None:
                    raise ValueError("the old record is no longer kept")
            case MemoryCopyFrom():
                if old is not None:
                    raise ValueError("the destination channel is not empty")
                _entry, record = await _read_expected(
                    radio, memory, change.group, change.channel, change.revision
                )
                if record is None:
                    raise ValueError("the source channel is empty")
            case _:
                assert_never(change)
        check_record_fits(
            record, memory, group, channel, data_mode_count=data_mode_count
        )
        return record
    except ValueError as exc:
        raise _Stop(MemoryChangeResult("refused", "not_storable", str(exc))) from exc
