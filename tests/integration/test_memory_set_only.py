"""Memory and band-stack SET integration tests with backup and restore (MOR-6246).

The memory SET writes a record into one stored slot of the real radio the
integration variables point at, and the band-stack SET rewrites one
band-stack register. Both tests back the slot up first, write a probe
record, read it back, and restore the original in a ``finally`` block --
an originally empty memory slot is cleared again. Without an explicit
channel (and, on grouped radios, group) the memory test SKIPS; without
an explicit band and register the band-stack test SKIPS. If the original
cannot be read back -- or the band-stack reply answers for another
band/register -- the test writes nothing.

The restore logic itself is covered without a radio in
``tests/test_memory_slot_restore.py``.
"""

from __future__ import annotations

import asyncio
import os

import pytest
from _memory_slot_probe import (
    _SETTLE,
    MemorySlotBackupError,
    check_band_stack_backup,
    guarded_memory_slot_write,
)
from rigplane.radio import IcomRadio  # noqa: TID251
from rigplane.types import BandStackRegister, MemoryChannel


def _optional_env_int(name: str) -> int | None:
    """An explicitly set integer variable; missing, blank or garbage is None."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return None
    try:
        return int(raw.strip(), 0)
    except ValueError:
        return None


def _scratch_memory_target(radio: IcomRadio) -> tuple[int, int]:
    """The (group, channel) the runner explicitly lent the memory test."""
    channel = _optional_env_int("ICOM_MEMORY_CHANNEL")
    if channel is None:
        pytest.skip(
            "Set ICOM_MEMORY_CHANNEL to a scratch memory channel to run "
            "the memory write test (it writes that slot and restores it)"
        )
    group = _optional_env_int("ICOM_MEMORY_GROUP")
    memory = radio.profile.memory
    if memory is not None and memory.addressing != "channel" and group is None:
        pytest.skip(
            "Set ICOM_MEMORY_GROUP to the scratch memory group: this radio "
            "addresses memory by group and channel"
        )
    return (group if group is not None else 0), channel


@pytest.mark.integration
@pytest.mark.asyncio
async def test_memory_contents_set_only(radio: IcomRadio) -> None:
    """Memory contents SET writes one lent slot and restores it (MOR-6246)."""
    group, channel = _scratch_memory_target(radio)
    mem = MemoryChannel(
        channel=channel,
        group=group,
        frequency_hz=14074000,
        mode=1,  # USB
        filter=1,
        scan=0,
        datamode=0,
        tonemode=0,
        name="SETONLY",
    )
    try:
        await guarded_memory_slot_write(
            radio, group=group, channel=channel, test_record=mem
        )
    except MemorySlotBackupError as exc:
        pytest.skip(f"Not touching memory slot {group}/{channel}: {exc}")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_band_stack_set_only(radio: IcomRadio) -> None:
    """Band stack SET writes one lent register and restores it (MOR-6246)."""
    band = _optional_env_int("ICOM_BAND_STACK_BAND")
    register = _optional_env_int("ICOM_BAND_STACK_REGISTER")
    if band is None or register is None:
        pytest.skip(
            "Set ICOM_BAND_STACK_BAND and ICOM_BAND_STACK_REGISTER to a scratch "
            "band-stack register to run the band-stack write test "
            "(it writes that register and restores it)"
        )
    try:
        original = await radio.get_bsr(band, register)
        check_band_stack_backup(original, band, register)
    except ValueError:
        raise  # out-of-range band/register is the runner's mistake, before any write
    except MemorySlotBackupError as exc:
        pytest.skip(f"Not touching band stack {band}/{register}: {exc}")
    except Exception as exc:
        pytest.skip(f"Not touching band stack {band}/{register}: {exc!r}")
    probe = BandStackRegister(
        band=band, register=register, frequency_hz=14200000, mode=1, filter=1
    )
    try:
        await radio.set_bsr(probe)
        await asyncio.sleep(_SETTLE)
        back = await radio.get_bsr(band, register)
        assert (
            back.band,
            back.register,
            back.frequency_hz,
            back.mode,
            back.filter,
        ) == (
            band,
            register,
            probe.frequency_hz,
            probe.mode,
            probe.filter,
        ), f"band stack {band}/{register} did not hold the probe record"
    finally:
        await radio.set_bsr(original)
        await asyncio.sleep(_SETTLE)
        restored = await radio.get_bsr(band, register)
        assert (
            restored.band,
            restored.register,
            restored.frequency_hz,
            restored.mode,
            restored.filter,
        ) == (
            original.band,
            original.register,
            original.frequency_hz,
            original.mode,
            original.filter,
        ), f"band stack {band}/{register} differs after restore"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_memory_mode_set_only(radio: IcomRadio) -> None:
    """Test memory mode SET (0x08 SET)."""
    # Fire-and-forget
    await radio.set_memory_mode(42)
    await asyncio.sleep(_SETTLE)
    # Success if no exception
