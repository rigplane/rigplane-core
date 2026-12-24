"""The checked change of one stored channel (MOR-6206, MOR-6207).

A byte-level simulated radio, seeded with the record a real IC-705 returned.
No radio is involved, and no shipped profile switches the operation on: every
test turns ``record_changes_proven`` on in its own copy of the profile.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from _helpers import CIV_HEADER_SIZE, wrap_civ_in_udp
from rigplane.commands import CONTROLLER_ADDR
from rigplane.commands._frame import build_civ_frame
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
from rigplane.profiles import get_radio_profile
from rigplane.profiles.rig_loader import discover_rigs
from rigplane.runtime import memory_kept_records
from rigplane.runtime.memory_change import change_memory_slot
from rigplane.testing.timing import VirtualClock
from test_memory_write_gate import _drive_store
from test_memory_write_layouts import _MemoryStoreTransport, _scope_clock, _sim_radio

_FIXTURE = Path(__file__).parent / "fixtures" / "ic705_memory_calibration.json"
_RIGS = Path(__file__).resolve().parents[1] / "rigs"
_RECORD = bytes.fromhex(json.loads(_FIXTURE.read_text())["real_record_read"]["rx"])[
    10:-1
]
_REVISION = record_revision(_RECORD)
_SOURCE = b"\x00\x01\x00\x07"  # group 1, channel 7
_FREE = b"\x00\x02\x00\x08"  # group 2, channel 8


class _Radio(_MemoryStoreTransport):
    """The store, with a chosen answer to the next write."""

    def __init__(self) -> None:
        super().__init__(get_radio_profile("IC-705").memory, 0xA4)
        self._slots[_SOURCE] = _RECORD
        self.write_answer = "ack"
        self.before_write: Callable[[], None] | None = None
        self.silent_reads_after = 1_000
        self.reads = 0
        self.writes: list[bytes] = []

    async def send_tracked(self, data: bytes, **_: Any) -> None:
        body = data[CIV_HEADER_SIZE:][6:-1]
        if len(body) == 4:
            self.reads += 1
            if self.reads > self.silent_reads_after:
                self.sent_packets.append(data)
                return
            await super().send_tracked(data)
            return
        self.writes.append(body)
        slots = dict(self._slots)
        self.reply_command = {"ack": 0xFB, "ignored": 0xFB}.get(self.write_answer, 0xFA)
        if self.write_answer in ("silent", "echo"):
            self.reply_command = None
        await super().send_tracked(data)
        if self.write_answer in ("refused", "ignored"):
            self._slots = slots
        if self.write_answer == "echo":
            self.queue_response(
                wrap_civ_in_udp(
                    build_civ_frame(CONTROLLER_ADDR, 0xA4, 0x1A, sub=0x00, data=body)
                )
            )



@pytest.fixture
async def sim(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock, tmp_path: Path
):
    _scope_clock(monkeypatch, virtual_clock)
    monkeypatch.setattr(memory_kept_records, "_directory", lambda: tmp_path / "records")
    peer = _Radio()
    radio = _sim_radio("IC-705", peer, virtual_clock)
    memory = replace(radio._profile.memory, record_changes_proven=True)
    radio._profile = replace(radio._profile, memory=memory)

    async def change(
        address: bytes, expected: str, what: MemoryChange, **options: Any
    ) -> MemoryChangeResult:
        task = asyncio.create_task(
            change_memory_slot(
                radio, address[1], address[3], expected, what, **options
            )
        )
        return await _drive_store(task, virtual_clock, "the memory change")

    try:
        yield radio, peer, change
    finally:
        radio._connected = False
        await radio._stop_civ_worker()
        await radio._civ_runtime.stop_pump()


def test_no_shipped_profile_switches_record_changes_on() -> None:
    for name, rig in discover_rigs(_RIGS).items():
        memory = rig.to_profile().memory
        assert memory is None or memory.record_changes_proven is False, name


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_switched_off_means_nothing_is_sent(sim) -> None:
    radio, peer, change = sim
    memory = replace(radio._profile.memory, record_changes_proven=False)
    radio._profile = replace(radio._profile, memory=memory)
    result = await change(_SOURCE, _REVISION, MemoryClearSlot())
    assert (result.outcome, result.reason) == ("refused", "not_proven")
    assert peer.sent_packets == []


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_edit_and_undo_restore_the_exact_bytes(sim) -> None:
    _radio, peer, change = sim
    edited = await change(_SOURCE, _REVISION, MemoryEdit(name="NEW"))
    assert edited.outcome == "done" and edited.entry.name == "NEW"
    assert peer._slots[_SOURCE][:-16] == _RECORD[:-16]
    assert edited.kept_revision == _REVISION

    undone = await change(_SOURCE, edited.revision, MemoryRestore(_REVISION))
    assert undone.outcome == "done"
    assert peer._slots[_SOURCE] == _RECORD
    # Written by number: nothing was selected, tuned or switched.
    assert {packet[CIV_HEADER_SIZE + 4] for packet in peer.sent_packets} == {0x1A}


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_cleared_channel_can_be_put_back(sim) -> None:
    _radio, peer, change = sim
    cleared = await change(_SOURCE, _REVISION, MemoryClearSlot())
    assert (cleared.outcome, cleared.revision) == ("done", EMPTY_REVISION)
    assert _SOURCE not in peer._slots
    undone = await change(_SOURCE, EMPTY_REVISION, MemoryRestore(cleared.kept_revision))
    assert undone.outcome == "done" and peer._slots[_SOURCE] == _RECORD


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_copy_moves_the_bytes_and_leaves_the_source(sim) -> None:
    _radio, peer, change = sim
    result = await change(_FREE, EMPTY_REVISION, MemoryCopyFrom(1, 7, _REVISION))
    assert result.outcome == "done" and result.kept_revision is None
    assert peer._slots == {_SOURCE: _RECORD, _FREE: _RECORD}


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    ("address", "expected", "what", "outcome", "reason"),
    [
        (_SOURCE, "0" * 64, MemoryClearSlot(), "changed", "slot_changed"),
        (_SOURCE, EMPTY_REVISION, MemoryClearSlot(), "changed", "slot_changed"),
        (_FREE, _REVISION, MemoryEdit(name="X"), "changed", "slot_changed"),
        (_FREE, EMPTY_REVISION, MemoryEdit(name="X"), "refused", "not_storable"),
        (_FREE, EMPTY_REVISION, MemoryRestore("ab"), "refused", "not_storable"),
        (_FREE, EMPTY_REVISION, MemoryRestore(_REVISION), "refused", "not_storable"),
        (_FREE, EMPTY_REVISION, MemoryCopyFrom(1, 7, "0"), "changed", "slot_changed"),
        (
            _SOURCE,
            _REVISION,
            MemoryCopyFrom(1, 7, _REVISION),
            "refused",
            "not_storable",
        ),
        (_SOURCE, _REVISION, MemoryEdit(mode="LSD"), "refused", "not_storable"),
    ],
)
async def test_what_does_not_match_is_never_written(
    sim, address: bytes, expected: str, what: MemoryChange, outcome: str, reason: str
) -> None:
    _radio, peer, change = sim
    result = await change(address, expected, what)
    assert (result.outcome, result.reason) == (outcome, reason)
    assert peer.writes == []


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_an_unreadable_channel_is_never_written(sim) -> None:
    _radio, peer, change = sim
    broken = _RECORD[:-1] + b"\xe9"
    peer._slots[_SOURCE] = broken
    result = await change(_SOURCE, record_revision(broken), MemoryClearSlot())
    assert result.outcome == "unreadable"
    assert peer.writes == []


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_silent_read_writes_nothing(sim) -> None:
    _radio, peer, change = sim
    peer.silent_reads_after = 0
    result = await change(_SOURCE, _REVISION, MemoryClearSlot())
    assert (result.outcome, result.reason) == ("not_sent", "cannot_read")
    assert peer.writes == []


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_an_old_record_that_cannot_be_kept_stops_the_change(
    sim, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _radio, peer, change = sim
    blocked = tmp_path / "a file, not a folder"
    blocked.write_text("")
    monkeypatch.setattr(memory_kept_records, "_directory", lambda: blocked)
    result = await change(_SOURCE, _REVISION, MemoryClearSlot())
    assert (result.outcome, result.reason) == ("not_sent", "cannot_keep_old")
    assert peer.writes == [] and peer._slots[_SOURCE] == _RECORD


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    ("answer", "outcome", "reason"),
    [
        ("refused", "refused", "radio_refused"),
        ("ignored", "uncertain", "read_back_differs"),
        ("silent", "uncertain", "no_answer"),
        ("echo", "uncertain", "no_answer"),
        # The refusal was another command's: the read-back decides.
        ("stray refusal", "done", None),
    ],
)
async def test_only_a_read_back_proves_a_write(
    sim, answer: str, outcome: str, reason: str | None
) -> None:
    _radio, peer, change = sim
    peer.write_answer = answer
    result = await change(_SOURCE, _REVISION, MemoryEdit(name="NEW"))
    assert (result.outcome, result.reason) == (outcome, reason)
    assert len(peer.writes) == 1  # never repeated
    assert result.kept_revision == _REVISION


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_silent_read_back_is_uncertain(sim) -> None:
    _radio, peer, change = sim
    peer.silent_reads_after = 1
    result = await change(_SOURCE, _REVISION, MemoryClearSlot())
    assert (result.outcome, result.reason) == ("uncertain", "no_answer")
    assert len(peer.writes) == 1


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_lost_control_stops_the_write(sim) -> None:
    _radio, peer, change = sim
    result = await change(
        _SOURCE, _REVISION, MemoryClearSlot(), is_current=lambda: False
    )
    assert (result.outcome, result.reason) == ("not_sent", "control_lost")
    assert peer.writes == []


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("interruptions", [1, 100])
async def test_a_command_in_between_starts_the_operation_over(
    sim, monkeypatch: pytest.MonkeyPatch, interruptions: int
) -> None:
    radio, peer, change = sim
    keep = memory_kept_records.keep_record
    left = interruptions

    def keep_and_interrupt(*args: Any) -> str:
        nonlocal left
        if left > 0:
            left -= 1
            for scope in radio._commander._interference_scopes:
                scope.interfered = True
        return keep(*args)

    monkeypatch.setattr(
        "rigplane.runtime.memory_change.keep_record", keep_and_interrupt
    )
    result = await change(_SOURCE, _REVISION, MemoryClearSlot())
    if interruptions == 1:
        assert result.outcome == "done" and len(peer.writes) == 1
    else:
        assert (result.outcome, result.reason) == ("not_sent", "interrupted")
        assert peer.writes == []


def test_a_kept_record_is_found_by_slot_and_revision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(memory_kept_records, "_directory", lambda: tmp_path)
    revision = memory_kept_records.keep_record("IC-705", 1, 7, _RECORD)
    find = memory_kept_records.kept_record
    assert find("IC-705", 1, 7, revision) == _RECORD
    assert find("IC-705", 1, 8, revision) is None
    assert find("IC-9700", 1, 7, revision) is None
    assert find("IC-705", 1, 7, "../../etc/passwd") is None
    [path] = tmp_path.iterdir()  # no temporary file is left behind
    path.write_text(path.read_text().replace(_RECORD.hex(), "00"))
    assert find("IC-705", 1, 7, revision) is None
