"""No-radio coverage of the MOR-6246 memory restore logic.

Drives :mod:`_memory_slot_probe` against a fake that answers like the
radio: a stored slot, an empty slot, unreadable slots (garbage bytes, a
record for another address, silence, a reply to another command), a test
write failing half way, plus one round trip through the real
``IcomRadio`` read/write paths over an in-process transport. Also covers
the band-stack backup guard: a reply for another band/register writes
nothing.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from _memory_slot_probe import (
    MemorySlotBackupError,
    check_band_stack_backup,
    guarded_memory_slot_write,
)
from rigplane.commands.memory import _encode_memory_address, build_memory_contents_set
from rigplane.core.exceptions import CommandRejectedError
from rigplane.core.types import CivFrame
from rigplane.profiles import get_radio_profile
from rigplane.profiles.rig_loader import load_rig
from rigplane.types import BandStackRegister, MemoryChannel

_RIGS = Path(__file__).resolve().parents[1] / "rigs"
_IC705_ADDR = 0xA4


class _FakeMemoryRadio:
    """Duck-typed stand-in answering like a grouped radio (IC-705 shape).

    Slots hold the exact record bytes the product encoder builds, so the
    helpers parse real reply shapes. ``canned_get_frame`` answers the next
    GETs with fixed bytes (garbage, or a valid record for another slot);
    ``raise_on_get`` blows the GET up (a silent radio); ``fail_next_sets``
    NAKs that many ``set_memory_contents`` calls (a test write failing
    half way); ``drop_raw_sets`` swallows restore SETs (a restore that
    does not stick).
    """

    def __init__(self) -> None:
        self._profile = get_radio_profile("IC-705")
        self._cmd_map = load_rig(_RIGS / "ic705.toml").to_command_map()
        self._slots: dict[bytes, bytes] = {}
        self.canned_get_frame: CivFrame | None = None
        self.raise_on_get: BaseException | None = None
        self.fail_next_sets = 0
        self.drop_raw_sets = False
        self.set_calls = 0
        self.raw_set_calls = 0
        self.clears: list[tuple[int, int | None]] = []

    @property
    def profile(self):  # type: ignore[no-untyped-def]
        return self._profile

    def encode(self, mem: MemoryChannel) -> tuple[bytes, bytes]:
        """The (address, record) wire bytes the product builds for ``mem``."""
        frame = build_memory_contents_set(
            mem,
            self._profile.memory,
            to_addr=_IC705_ADDR,
            cmd_map=self._cmd_map,
            modes=self._profile.modes,
            ctcss_tones_centihz=self._profile.ctcss_tones_centihz,
            data_mode_count=self._profile.data_mode_count,
        )
        payload = frame[6:-1]  # past FE FE to from 1A 00, without FD
        return payload[:4], payload[4:]

    def seed(self, mem: MemoryChannel) -> tuple[bytes, bytes]:
        """Store ``mem`` as the slot already holds it. Returns (address, record)."""
        address, record = self.encode(mem)
        self._slots[address] = record
        return address, record

    def slot_bytes(self, group: int, channel: int) -> bytes | None:
        """The stored record for a slot, None when the slot is empty."""
        address = _encode_memory_address(self._profile.memory, group, channel)
        return self._slots.get(bytes(address))

    async def send_civ(
        self,
        command: int,
        sub: int | None = None,
        data: bytes | None = None,
        **_: object,
    ) -> CivFrame | None:
        assert (command, sub) == (0x1A, 0x00)
        assert data is not None
        address = bytes(data[:4])
        if len(data) == 4:  # GET: answer with the stored record, or empty
            if self.raise_on_get is not None:
                raise self.raise_on_get
            if self.canned_get_frame is not None:
                return self.canned_get_frame
            stored = self._slots.get(address)
            return CivFrame(
                0xE0,
                _IC705_ADDR,
                0x1A,
                0x00,
                address + (stored if stored is not None else b"\xff"),
            )
        self.raw_set_calls += 1  # SET (the restore path): store the raw bytes
        if not self.drop_raw_sets:
            self._slots[address] = bytes(data[4:])
        return CivFrame(0xE0, _IC705_ADDR, 0xFB, None, b"")

    async def set_memory_contents(self, mem: MemoryChannel) -> None:
        self.set_calls += 1
        if self.set_calls <= self.fail_next_sets:
            raise CommandRejectedError("simulated NAK to the test write")
        address, record = self.encode(mem)
        self._slots[address] = record

    async def memory_clear(self, channel: int, group: int | None = None) -> None:
        self.clears.append((channel, group))
        address = _encode_memory_address(
            self._profile.memory, group if group is not None else 0, channel
        )
        self._slots.pop(bytes(address), None)


def _stored_mem(**overrides: object) -> MemoryChannel:
    fields: dict = {
        "channel": 7,
        "group": 2,
        "frequency_hz": 146_940_000,
        "mode": 0x05,  # FM
        "filter": 1,
        "scan": 0,
        "datamode": 0,
        "tonemode": 1,
        "duplex": 2,
        "tone_centihz": 13_650,
        "name": "TEST RPT",
    }
    fields.update(overrides)
    return MemoryChannel(**fields)


@pytest.mark.asyncio
async def test_restore_keeps_a_stored_slot() -> None:
    """A written slot reads back the probe, then the original again."""
    fake = _FakeMemoryRadio()
    _, stored_record = fake.seed(_stored_mem())
    probe = _stored_mem(frequency_hz=146_520_000, name="PROBE")
    await guarded_memory_slot_write(
        fake, group=2, channel=7, test_record=probe, settle=0
    )
    assert fake.set_calls == 1  # the probe went out once
    assert fake.raw_set_calls == 1  # ... and the original came back once
    assert fake.clears == []
    assert fake.slot_bytes(2, 7) == stored_record


@pytest.mark.asyncio
async def test_restore_clears_a_previously_empty_slot() -> None:
    """An empty slot is writable and empty again after the round trip."""
    fake = _FakeMemoryRadio()
    probe = _stored_mem(frequency_hz=146_520_000, name="PROBE")
    await guarded_memory_slot_write(
        fake, group=2, channel=7, test_record=probe, settle=0
    )
    assert fake.slot_bytes(2, 7) is None
    assert fake.clears == [(7, 2)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "poison",
    ["garbage", "wrong-address", "silent", "wrong-command"],
)
async def test_unreadable_slot_is_never_written(poison: str) -> None:
    """No backup, no write: the slot is left exactly as it was."""
    fake = _FakeMemoryRadio()
    _, stored_record = fake.seed(_stored_mem())
    if poison == "garbage":
        address = _encode_memory_address(fake.profile.memory, 2, 7)
        fake.canned_get_frame = CivFrame(
            0xE0, _IC705_ADDR, 0x1A, 0x00, bytes(address) + b"\x00"
        )
    elif poison == "wrong-address":
        other_address, other_record = fake.encode(_stored_mem(channel=8, name="OTHER"))
        fake.canned_get_frame = CivFrame(
            0xE0, _IC705_ADDR, 0x1A, 0x00, other_address + other_record
        )
    elif poison == "silent":
        fake.raise_on_get = asyncio.TimeoutError("simulated radio silence")
    else:  # wrong-command: the reply answers a command nobody sent
        fake.canned_get_frame = CivFrame(0xE0, _IC705_ADDR, 0x1B, 0x00, b"\xff")
    with pytest.raises(MemorySlotBackupError):
        await guarded_memory_slot_write(
            fake, group=2, channel=7, test_record=_stored_mem(name="PROBE"), settle=0
        )
    assert fake.set_calls == 0
    assert fake.raw_set_calls == 0
    assert fake.clears == []
    assert fake.slot_bytes(2, 7) == stored_record


@pytest.mark.asyncio
async def test_failed_test_write_still_restores() -> None:
    """A NAKed probe write still runs the restore in ``finally``."""
    fake = _FakeMemoryRadio()
    _, stored_record = fake.seed(_stored_mem())
    fake.fail_next_sets = 1
    with pytest.raises(CommandRejectedError):
        await guarded_memory_slot_write(
            fake, group=2, channel=7, test_record=_stored_mem(name="PROBE"), settle=0
        )
    assert fake.raw_set_calls == 1
    assert fake.slot_bytes(2, 7) == stored_record


@pytest.mark.asyncio
async def test_restore_verify_catches_a_slot_that_did_not_stick() -> None:
    """A swallowed restore read back different and fails, loudly."""
    fake = _FakeMemoryRadio()
    fake.seed(_stored_mem())
    fake.drop_raw_sets = True
    with pytest.raises(AssertionError, match="differs after restore"):
        await guarded_memory_slot_write(
            fake, group=2, channel=7, test_record=_stored_mem(name="PROBE"), settle=0
        )


class _FakeBandStackRadio:
    """Duck-typed stand-in answering ``get_bsr`` with a canned reply.

    ``reply`` is what the next ``get_bsr`` returns, even for another
    band/register (a radio answering for the wrong register).
    ``set_calls`` counts ``set_bsr`` calls, so a test can prove nothing
    was written.
    """

    def __init__(self, reply: BandStackRegister) -> None:
        self._reply = reply
        self.set_calls = 0

    async def get_bsr(self, band: int, register: int) -> BandStackRegister:
        return self._reply

    async def set_bsr(self, bsr: BandStackRegister) -> None:
        self.set_calls += 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply_band,reply_register",
    [(15, 2), (14, 3)],  # another register, then another band
)
async def test_band_stack_backup_rejects_a_reply_for_another_register(
    reply_band: int, reply_register: int
) -> None:
    """A band-stack reply for another band/register writes nothing (MOR-6246).

    Drives the same backup guard the hardware band-stack test runs
    before its first write: the reply's band AND register must equal
    the requested ones, or the slot is left untouched. Fails on the
    old code, which read the original with ``get_bsr`` and never
    checked it against the requested band/register.
    """
    fake = _FakeBandStackRadio(
        BandStackRegister(
            band=reply_band,
            register=reply_register,
            frequency_hz=14_200_000,
            mode=1,
            filter=1,
        )
    )
    with pytest.raises(MemorySlotBackupError, match="answered band stack"):
        original = await fake.get_bsr(15, 3)
        check_band_stack_backup(original, 15, 3)
    assert fake.set_calls == 0


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_roundtrip_through_the_real_radio_object_restores(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: object
) -> None:
    """The helpers drive the real ``IcomRadio`` read/write paths, in-process."""
    from test_memory_write_layouts import (
        _MemoryStoreTransport,
        _mem,
        _memory,
        _scope_clock,
        _sim_radio,
    )

    _scope_clock(monkeypatch, virtual_clock)  # type: ignore[arg-type]
    transport = _MemoryStoreTransport(_memory("IC-705"), _IC705_ADDR)
    radio = _sim_radio("IC-705", transport, virtual_clock)  # type: ignore[arg-type]
    try:
        stored = _mem("IC-705")
        await radio.set_memory_contents(stored)
        probe = replace(stored, frequency_hz=146_520_000, name="PROBE")
        await guarded_memory_slot_write(
            radio,
            group=probe.group or 0,
            channel=probe.channel,
            test_record=probe,
            settle=0,
        )
        entries = await radio.read_memory_entries(probe.group or 0, [probe.channel])
        assert entries[0].frequency_hz == stored.frequency_hz
        assert entries[0].name == stored.name
    finally:
        radio._connected = False
