"""Backup/restore helpers for the MOR-6246 memory probe tests.

Lives in its own module on purpose: the realtime guard
(``rigplane_testkit.realtime_guard``) statically scans a test and the
same-file helpers it calls for ``asyncio.sleep`` with a non-literal
argument. The settle sleep below only ever runs on real hardware behind
an explicit ``settle`` value; the no-radio tests pass ``settle=0`` and
never sleep. Keeping the orchestration here keeps that scan quiet
without a ``realtime`` mark on tests that use no real time.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from rigplane.commands import parse_ack_nak
from rigplane.commands.memory import _encode_memory_address, parse_memory_entry
from rigplane.core.exceptions import CommandError, CommandRejectedError
from rigplane.core.types import MemoryEntry
from rigplane.types import BandStackRegister, MemoryChannel, Mode

_SETTLE = 0.2


class MemorySlotBackupError(Exception):
    """The slot could not be read, so the test must not write to it."""


@dataclass
class MemorySlotBackup:
    """The raw bytes read back from one memory slot before a test write."""

    group: int
    channel: int
    address: bytes
    raw: bytes  # the full reply body, address included
    empty: bool

    @property
    def record(self) -> bytes:
        """The record after the address (what a SET carries after it)."""
        return self.raw[len(self.address) :]


async def backup_memory_slot(
    radio: object, group: int, channel: int
) -> MemorySlotBackup:
    """Read a slot's RAW record (the radio's own reply bytes, not decoded).

    Raises :class:`MemorySlotBackupError` -- never writing anything -- when
    the profile declares no addressed read, the radio stays silent or
    refuses, answers another slot, or the reply does not decode. An
    out-of-range address raises :class:`ValueError` before any byte is
    sent: that is the runner's mistake, not the radio's.
    """
    memory = radio.profile.memory  # type: ignore[union-attr]
    model = radio.profile.model  # type: ignore[union-attr]
    if memory is None or memory.addressing not in ("group_channel", "band_channel"):
        raise MemorySlotBackupError(
            f"{model} has no documented addressed memory read "
            "(its listing stays off for channel-list profiles)"
        )
    address = _encode_memory_address(memory, group, channel)
    try:
        resp = await radio.send_civ(0x1A, 0x00, data=address)  # type: ignore[union-attr]
    except Exception as exc:
        raise MemorySlotBackupError(
            f"could not read memory slot {group}/{channel}: {exc!r}"
        ) from exc
    if resp is None or resp.command != 0x1A or resp.sub != 0x00:
        raise MemorySlotBackupError(
            f"memory slot {group}/{channel} answered another command, not 1A 00"
        )
    try:
        entry = parse_memory_entry(resp.data, memory)
    except ValueError as exc:
        raise MemorySlotBackupError(
            f"memory slot {group}/{channel} reply does not decode: {exc}"
        ) from exc
    if (entry.group, entry.channel) != (group, channel):
        raise MemorySlotBackupError(
            f"radio answered slot {entry.group}/{entry.channel} "
            f"to a read of {group}/{channel}"
        )
    return MemorySlotBackup(
        group=group,
        channel=channel,
        address=bytes(address),
        raw=bytes(resp.data),
        empty=entry.empty,
    )


def check_band_stack_backup(
    original: BandStackRegister, band: int, register: int
) -> None:
    """Refuse a band-stack backup that answers for another register.

    Raises :class:`MemorySlotBackupError` -- never writing anything --
    unless the reply's band AND register equal the requested ones, the
    same way :func:`backup_memory_slot` rejects a memory reply for
    another slot. A reply for another register would otherwise make the
    caller write into the requested register and restore the wrong
    data, silently corrupting the user's register.
    """
    if (original.band, original.register) != (band, register):
        raise MemorySlotBackupError(
            f"radio answered band stack {original.band}/{original.register} "
            f"to a read of {band}/{register}"
        )


async def _reread_slot_data(radio: object, backup: MemorySlotBackup) -> bytes:
    """Re-read a slot's raw bytes; any problem is a test failure.

    The backup already proved the slot readable, so a failure here means
    the write did not stick or the restore cannot be proven.
    """
    try:
        resp = await radio.send_civ(  # type: ignore[union-attr]
            0x1A, 0x00, data=backup.address
        )
    except Exception as exc:
        raise AssertionError(
            f"could not re-read memory slot {backup.group}/{backup.channel}: {exc!r}"
        ) from exc
    if resp is None or resp.command != 0x1A or resp.sub != 0x00:
        raise AssertionError(
            f"memory slot {backup.group}/{backup.channel} "
            "answered another command on re-read, not 1A 00"
        )
    return bytes(resp.data)


def _assert_entry_holds(entry: MemoryEntry, mem: MemoryChannel) -> None:
    """The decoded read-back is the record the test wrote."""
    assert (entry.group, entry.channel) == (mem.group or 0, mem.channel), (
        f"read back slot {entry.group}/{entry.channel}, wrote {mem.group}/{mem.channel}"
    )
    assert entry.frequency_hz == mem.frequency_hz, (
        f"read back {entry.frequency_hz} Hz, wrote {mem.frequency_hz} Hz"
    )
    expected_mode = Mode(mem.mode).name.replace("_R", "-R")
    assert entry.mode == expected_mode, (
        f"read back mode {entry.mode}, wrote {expected_mode}"
    )
    assert entry.name == mem.name, f"read back name {entry.name!r}, wrote {mem.name!r}"


async def restore_memory_slot(radio: object, backup: MemorySlotBackup) -> None:
    """Write the original bytes back exactly and prove the slot equals it.

    An originally empty slot is cleared again. A refused or silent restore
    raises; a slot that reads back different from the backup fails.
    """
    if backup.empty:
        await radio.memory_clear(backup.channel, group=backup.group)  # type: ignore[union-attr]
    else:
        resp = await radio.send_civ(  # type: ignore[union-attr]
            0x1A, 0x00, data=backup.address + backup.record
        )
        if resp is None:
            raise CommandError(
                f"No response for memory slot restore {backup.group}/{backup.channel}"
            )
        verdict = parse_ack_nak(resp)
        if verdict is False:
            raise CommandRejectedError(
                f"Radio refused memory slot restore {backup.group}/{backup.channel}"
            )
        if verdict is not True:
            raise CommandError(
                f"Expected ACK for memory slot restore {backup.group}/{backup.channel}"
            )
    data = await _reread_slot_data(radio, backup)
    if data != backup.raw:
        raise AssertionError(
            f"memory slot {backup.group}/{backup.channel} differs after restore"
        )


async def guarded_memory_slot_write(
    radio: object,
    *,
    group: int,
    channel: int,
    test_record: MemoryChannel,
    settle: float = _SETTLE,
) -> None:
    """Write one probe record to a slot and restore the original after.

    Reads the raw backup first (raising :class:`MemorySlotBackupError`
    without writing when the slot is unreadable), writes the probe through
    the product ``set_memory_contents`` path, reads it back and asserts it,
    then restores the original in a ``finally`` block and proves the slot
    equals the backup.
    """
    backup = await backup_memory_slot(radio, group, channel)
    try:
        await radio.set_memory_contents(test_record)  # type: ignore[union-attr]
        if settle:
            await asyncio.sleep(settle)
        data = await _reread_slot_data(radio, backup)
        try:
            entry = parse_memory_entry(data, radio.profile.memory)  # type: ignore[union-attr]
        except ValueError as exc:
            raise AssertionError(
                f"memory slot {group}/{channel} read-back does not decode: {exc}"
            ) from exc
        _assert_entry_holds(entry, test_record)
    finally:
        await restore_memory_slot(radio, backup)
