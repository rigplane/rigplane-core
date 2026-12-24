"""Editing one stored memory record changes only the edited bytes (MOR-6206).

The richest starting record is the one a real IC-705 returned (an FM channel
with ``CQCQCQ`` call signs, ``tests/fixtures/ic705_memory_calibration.json``);
the others are built here with a select mark, split and differing halves.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rigplane.commands import build_memory_record_set, parse_civ_frame
from rigplane.commands._memory_edit import (
    decode_memory_record,
    edit_memory_record,
    editable_memory_fields,
)
from rigplane.commands._memory_layout import record_field_offset
from rigplane.core.memory_change import EMPTY_REVISION, MemoryEdit, record_revision
from rigplane.core.types import RepeaterShiftDirection, ToneSquelchType
from rigplane.profiles import get_radio_profile
from test_memory_write_layouts import _CASES, _build, _mem

_FIXTURE = Path(__file__).parent / "fixtures" / "ic705_memory_calibration.json"
_MODELS = ("IC-705", "IC-9700", "IC-7300", "IC-7300MK2")


def _real_ic705_record() -> bytes:
    frame = json.loads(_FIXTURE.read_text())["real_record_read"]["rx"]
    return bytes.fromhex(frame)[10:-1]  # past FE FE to from 1A 00 + 4 address bytes


def _record(model: str, **overrides: object) -> bytes:
    address_len = {"IC-705": 4, "IC-9700": 3}.get(model, 2)
    return _build(model, _mem(model, **overrides))[6 + address_len : -1]


def _edit(model: str, record: bytes, **changes: object) -> bytes:
    profile = get_radio_profile(model)
    return edit_memory_record(
        record,
        MemoryEdit(**changes),  # type: ignore[arg-type]
        profile.memory,
        *_CASES[model][1:],
        modes=profile.modes,
        ctcss_tones_centihz=profile.ctcss_tones_centihz,
        data_mode_count=profile.data_mode_count,
    )


def _decode(model: str, record: bytes):
    profile = get_radio_profile(model)
    return decode_memory_record(
        record,
        profile.memory,
        *_CASES[model][1:],
        data_mode_count=profile.data_mode_count,
    )


def _bytes_of(model: str, *names: str) -> tuple[set[int], int]:
    """The receive-block positions of named fields, and the TX copy's shift."""
    layout = get_radio_profile(model).memory.write_layout
    positions: set[int] = set()
    for field in layout.fields:
        if field.field in names:
            start = record_field_offset(layout, field)
            positions |= set(range(start, start + field.length))
    span = layout.data_block_span()
    return positions, span[1] - span[0]


def _changed(before: bytes, after: bytes) -> set[int]:
    assert len(before) == len(after)
    return {i for i, (a, b) in enumerate(zip(before, after, strict=True)) if a != b}


def test_renaming_the_real_ic705_channel_touches_only_the_name() -> None:
    record = _real_ic705_record()
    edited = _edit("IC-705", record, name="NEW NAME")
    assert edited[:-16] == record[:-16]  # call signs, digital fields, both halves
    assert edited[-16:] == b"NEW NAME".ljust(16)
    assert b"CQCQCQ" in edited


def test_an_edit_without_changes_returns_the_same_bytes() -> None:
    record = _real_ic705_record()
    assert _edit("IC-705", record) == record


@pytest.mark.parametrize("model", _MODELS)
def test_equal_halves_change_together(model: str) -> None:
    record = bytearray(_record(model))
    record[0] = 0x02  # select mark 2, split off
    frequency = {"IC-705": 145_500_000, "IC-9700": 435_000_000}.get(model, 7_074_000)
    edited = _edit(model, bytes(record), frequency_hz=frequency)

    positions, shift = _bytes_of(model, "frequency")
    assert _changed(bytes(record), edited) <= positions | {p + shift for p in positions}
    assert edited[0] == 0x02
    entry = _decode(model, edited)
    assert entry.frequency_hz == frequency
    assert edited[1:6] == edited[1 + shift : 6 + shift]


@pytest.mark.parametrize("model", ["IC-705", "IC-7300", "IC-7300MK2"])
def test_a_split_channels_transmit_half_stays(model: str) -> None:
    record = bytearray(_record(model))
    record[0] = 0x11  # split on, select mark 1; both halves still equal
    edited = _edit(model, bytes(record), filter=3)
    positions, _shift = _bytes_of(model, "filter")
    assert _changed(bytes(record), edited) == positions


@pytest.mark.parametrize("model", _MODELS)
def test_a_differing_transmit_half_is_never_overwritten(model: str) -> None:
    record = bytearray(_record(model))
    positions, shift = _bytes_of(model, "filter")
    [position] = positions
    record[position + shift] = 2  # the TX copy's own filter, split off
    edited = _edit(model, bytes(record), filter=3)
    assert _changed(bytes(record), edited) == positions


@pytest.mark.parametrize("model", _MODELS)
def test_a_shared_byte_keeps_its_other_half(model: str) -> None:
    grouped = model in ("IC-705", "IC-9700")
    record = _record(model, **({} if grouped else {"datamode": 1}))
    before = _decode(model, record)
    after = _decode(model, _edit(model, record, tone_mode=ToneSquelchType.OFF))
    assert after.tone_mode is ToneSquelchType.OFF
    assert (after.duplex, after.data_mode) == (before.duplex, before.data_mode)
    assert after.tone_centihz == before.tone_centihz
    if not grouped:
        assert after.data_mode is True


def test_dtcs_code_keeps_the_stored_polarity() -> None:
    record = _record("IC-705", tonemode=3, dtcs_code=23, dtcs_polarity=2)
    after = _decode("IC-705", _edit("IC-705", record, dtcs_code=754))
    assert (after.dtcs_code, after.dtcs_polarity) == (754, 2)


def test_every_repeater_field_reads_back() -> None:
    edited = _edit(
        "IC-705",
        _real_ic705_record(),
        mode="FM",
        data_mode=False,
        duplex=RepeaterShiftDirection.PLUS,
        offset_hz=5_000_000,
        tone_mode=ToneSquelchType.TSQL,
        tsql_centihz=10_000,
    )
    entry = _decode("IC-705", edited)
    assert entry.duplex is RepeaterShiftDirection.PLUS
    assert (entry.offset_hz, entry.tsql_centihz) == (5_000_000, 10_000)
    assert entry.tone_mode is ToneSquelchType.TSQL
    assert b"CQCQCQ" in edited


@pytest.mark.parametrize(
    ("model", "changes", "match"),
    [
        ("IC-7300", {"offset_hz": 600_000}, "cannot store"),
        ("IC-7300", {"dtcs_code": 23}, "cannot store"),
        ("IC-7300", {"tone_mode": ToneSquelchType.DTCS}, "tone mode"),
        ("IC-7300", {"frequency_hz": 145_000_000}, "limit"),
        ("IC-7300", {"name": "ELEVEN CHAR"}, "limit is 10"),
        ("IC-7300", {"name": "ЯПОНИЯ"}, "ASCII"),
        ("IC-7300", {"mode": "DV"}, "not declared"),
        ("IC-7300", {"filter": 4}, "filter"),
        ("IC-7300", {"tone_centihz": 8_851}, "not declared"),
        ("IC-9700", {"frequency_hz": 146_000_000}, "ranges"),
    ],
)
def test_a_value_the_record_cannot_hold_is_refused(
    model: str, changes: dict[str, object], match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        _edit(model, _record(model), **changes)


def test_a_record_that_does_not_decode_is_not_edited() -> None:
    record = bytearray(_real_ic705_record())
    record[-1] = 0xE9  # a name byte RigPlane cannot show
    with pytest.raises(ValueError, match="printable"):
        _edit("IC-705", bytes(record), frequency_hz=145_500_000)


def test_the_profile_decides_which_fields_can_be_edited() -> None:
    assert "offset_hz" in editable_memory_fields(get_radio_profile("IC-705").memory)
    icom_hf = editable_memory_fields(get_radio_profile("IC-7300").memory)
    assert icom_hf.isdisjoint({"offset_hz", "duplex", "dtcs_code"})
    assert editable_memory_fields(get_radio_profile("FTX-1").memory) == frozenset()


def test_the_raw_writer_replays_the_recorded_write() -> None:
    recorded = json.loads(_FIXTURE.read_text())["replayed_write"]["tx"]
    profile = get_radio_profile("IC-705")
    frame = build_memory_record_set(
        bytes.fromhex(recorded)[10:-1],
        profile.memory,
        1,
        99,
        to_addr=0xA4,
        cmd_map=profile.command_map,
    )
    # The recording addresses group 0001, channel 0099.
    assert frame == bytes.fromhex(recorded)
    assert parse_civ_frame(frame).command == 0x1A


@pytest.mark.parametrize("record", [b"", b"\x00" * 110, b"\x00" * 110 + b"\xfd"])
def test_the_raw_writer_refuses_a_foreign_record(record: bytes) -> None:
    profile = get_radio_profile("IC-705")
    with pytest.raises(ValueError):
        build_memory_record_set(
            record, profile.memory, 1, 99, to_addr=0xA4, cmd_map=profile.command_map
        )


def test_a_revision_names_the_exact_bytes() -> None:
    record = _real_ic705_record()
    assert record_revision(None) == EMPTY_REVISION
    assert record_revision(record) != record_revision(record[:-1] + b"!")
