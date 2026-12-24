"""Change single fields of a stored ``1A 00`` record in place (MOR-6206).

The record the radio returned is copied and only the bytes of the edited
fields are replaced, so everything RigPlane does not edit survives byte for
byte: the select mark, split, digital squelch, DV code, call signs, the DTCS
polarity, and the second (TX) block. Offsets and encodings come from the
profile's ``[memory.write_layout]``; nothing here knows a radio model.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from ..core.memory_change import MemoryEdit
from ..core.types import (
    MemoryEntry,
    MemoryProfile,
    MemoryWriteField,
    Mode,
    RepeaterShiftDirection,
    ToneSquelchType,
)
from ._memory_layout import (
    record_field_offset,
    require_write_layout,
)
from .memory import (
    _DUPLEX_BY_NIBBLE,
    _TONE_MODE_BY_NIBBLE,
    _check_record_frequency,
    _decode_record_mode,
    _encode_memory_address,
    _encode_record_dtcs,
    _encode_record_duplex_offset,
    _encode_record_frequency,
    _encode_record_name,
    _encode_record_tone,
    parse_memory_entry,
    parse_memory_layout_entry,
)

__all__ = [
    "check_record_fits",
    "decode_memory_record",
    "edit_memory_record",
    "editable_memory_fields",
]

_DUPLEX_NIBBLE = {value: nibble for nibble, value in _DUPLEX_BY_NIBBLE.items()}
_TONE_NIBBLE = {value: nibble for nibble, value in _TONE_MODE_BY_NIBBLE.items()}

#: The :class:`MemoryEdit` fields each record encoding can take. An encoding
#: that is absent (fixed bytes, the select byte, the legacy whole-Hz tones
#: and BCD mode of a record that is not proven) is never edited.
_EDITABLE: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "name": ("name",),
        "name_nul": ("name",),
        "frequency": ("frequency_hz",),
        "mode": ("mode",),
        "filter": ("filter",),
        "data_mode": ("data_mode",),
        "data_tone": ("data_mode", "tone_mode"),
        "duplex_tone": ("duplex", "tone_mode"),
        "duplex_offset": ("offset_hz",),
        "tone": ("tone_centihz",),
        "tsql": ("tsql_centihz",),
        "dtcs": ("dtcs_code",),
    }
)


def editable_memory_fields(memory: MemoryProfile) -> frozenset[str]:
    """The :class:`MemoryEdit` fields this profile's record can take."""
    if memory.write_layout is None:
        return frozenset()
    return frozenset(
        name
        for field in memory.write_layout.fields
        for name in _EDITABLE.get(field.encoding, ())
    )


def decode_memory_record(
    record: bytes,
    memory: MemoryProfile,
    group: int,
    channel: int,
    *,
    data_mode_count: int,
) -> MemoryEntry:
    """Decode one slot's record bytes the way a read of that slot does."""
    data = _encode_memory_address(memory, group, channel) + record
    if memory.addressing == "channel":
        return parse_memory_layout_entry(data, memory, data_mode_count=data_mode_count)
    return parse_memory_entry(data, memory)


def check_record_fits(
    record: bytes,
    memory: MemoryProfile,
    group: int,
    channel: int,
    *,
    data_mode_count: int,
) -> None:
    """Refuse a record that this slot cannot hold (``ValueError``).

    A record copied to another slot of the same radio can break a rule of
    the destination: on a band-addressed radio each group is one band.
    """
    entry = decode_memory_record(
        record, memory, group, channel, data_mode_count=data_mode_count
    )
    for block in (entry, entry.tx_block):
        if block is not None and block.frequency_hz is not None:
            _check_record_frequency(block.frequency_hz, memory, None, group)


def _edited_bytes(
    field: MemoryWriteField,
    old: bytes,
    edit: MemoryEdit,
    memory: MemoryProfile,
    group: int,
    modes: tuple[str, ...],
    tones: tuple[int, ...] | None,
) -> bytes:
    """One field's bytes after ``edit``; a value it does not name stays."""
    match field.encoding:
        case "name" | "name_nul" if edit.name is not None:
            pad = b"\x20" if field.encoding == "name" else b"\x00"
            return _encode_record_name(edit.name, field.length, pad)
        case "frequency" if edit.frequency_hz is not None:
            return _encode_record_frequency(
                edit.frequency_hz, memory, field.max_hz, group, field.length
            )
        case "mode" if edit.mode is not None:
            if edit.mode == _decode_record_mode(old[0], memory, group):
                return old
            if edit.mode not in modes:
                raise ValueError(f"mode {edit.mode} is not declared by this radio")
            return bytes([Mode[edit.mode.replace("-", "_")]])
        case "filter" if edit.filter is not None:
            if type(edit.filter) is not int or not 1 <= edit.filter <= 3:
                raise ValueError(f"filter must be 1-3, got {edit.filter!r}")
            return bytes([edit.filter])
        case "data_mode" if edit.data_mode is not None:
            # DATA2/DATA3 stay what they are while DATA stays on.
            return old if edit.data_mode == bool(old[0]) else bytes([edit.data_mode])
        case "data_tone" | "duplex_tone":
            high, low = old[0] >> 4, old[0] & 0x0F
            if field.encoding == "data_tone":
                if edit.data_mode is not None and edit.data_mode != bool(high):
                    high = int(edit.data_mode)
            elif edit.duplex is not None:
                high = _duplex_nibble(edit.duplex)
            if edit.tone_mode is not None:
                low = _tone_nibble(edit.tone_mode, memory)
            return bytes([high << 4 | low])
        case "duplex_offset" if edit.offset_hz is not None:
            return _encode_record_duplex_offset(edit.offset_hz, memory, group)
        case "tone" if edit.tone_centihz is not None:
            return _encode_record_tone(edit.tone_centihz, None, tones)
        case "tsql" if edit.tsql_centihz is not None:
            return _encode_record_tone(edit.tsql_centihz, None, tones)
        case "dtcs" if edit.dtcs_code is not None:
            return _encode_record_dtcs(edit.dtcs_code, old[0])
    return old


def _duplex_nibble(duplex: RepeaterShiftDirection) -> int:
    try:
        return _DUPLEX_NIBBLE[duplex]
    except KeyError:
        raise ValueError(f"shift {duplex!r} cannot be stored") from None


def _tone_nibble(tone_mode: ToneSquelchType, memory: MemoryProfile) -> int:
    nibble = _TONE_NIBBLE.get(tone_mode)
    if nibble is None or nibble > require_write_layout(memory).tone_max:
        raise ValueError(f"tone mode {tone_mode} cannot be stored by this radio")
    return nibble


def edit_memory_record(
    record: bytes,
    edit: MemoryEdit,
    memory: MemoryProfile,
    group: int,
    channel: int,
    *,
    modes: tuple[str, ...],
    ctcss_tones_centihz: tuple[int, ...] | None,
    data_mode_count: int,
) -> bytes:
    """``record`` with only the fields ``edit`` names changed.

    The edit is about the receive block. The TX copy follows only while
    split is off and its field held the same bytes as the receive block --
    the manuals ask for equal copies then; a copy that differs, and any copy
    used by a split channel, is the user's own TX setting and stays. A
    record that does not decode, a field this radio's record does not carry
    and a value it cannot hold all raise ``ValueError``.
    """
    before = decode_memory_record(
        record, memory, group, channel, data_mode_count=data_mode_count
    )
    requested = edit.requested()
    if unsupported := requested.keys() - editable_memory_fields(memory):
        raise ValueError(
            f"this radio's memory cannot store: {', '.join(sorted(unsupported))}"
        )
    layout = require_write_layout(memory)
    span = layout.data_block_span()
    edited = bytearray(record)
    for field in layout.fields:
        start = record_field_offset(layout, field)
        old = record[start : start + field.length]
        new = _edited_bytes(
            field, old, edit, memory, group, modes, ctcss_tones_centihz
        )
        if len(new) != field.length:
            raise ValueError(f"memory {field.field} is {len(new)} bytes")
        if new == old:
            continue
        edited[start : start + field.length] = new
        if before.split or span is None or not span[0] <= field.offset < span[1]:
            continue
        for copy in range(1, layout.copies):
            at = start + copy * (span[1] - span[0])
            if record[at : at + field.length] == old:
                edited[at : at + field.length] = new
    result = bytes(edited)
    # The radio must be able to give back what the user asked for.
    after = decode_memory_record(
        result, memory, group, channel, data_mode_count=data_mode_count
    )
    for name, value in requested.items():
        stored = getattr(after, name)
        if stored != (value.rstrip() if isinstance(value, str) else value):
            raise ValueError(f"{name} {value!r} does not fit this memory record")
    if requested.keys() & {"tone_mode", "tone_centihz", "tsql_centihz"}:
        _check_active_tone(after, ctcss_tones_centihz)
    return result


def _check_active_tone(entry: MemoryEntry, tones: tuple[int, ...] | None) -> None:
    """Turning a tone on must not activate a value the radio does not have."""
    active: int | None = None
    if entry.tone_mode is ToneSquelchType.TONE:
        active = entry.tone_centihz
    elif entry.tone_mode is ToneSquelchType.TSQL:
        active = entry.tsql_centihz
    if active is not None and active not in (tones or ()):
        raise ValueError(f"tone {active} is not declared by this radio")
