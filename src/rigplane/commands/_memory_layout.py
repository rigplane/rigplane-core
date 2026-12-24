"""Shared CI-V memory address and record layout checks."""

from __future__ import annotations

from ..core.types import MemoryProfile, MemoryWriteField, MemoryWriteLayout

# Two BCD channel bytes, prefixed by a one-byte band or two-byte group.
_MEMORY_ADDRESS_LEN = {"channel": 2, "group_channel": 4, "band_channel": 3}


def memory_address_len(memory: MemoryProfile) -> int:
    """Return the ``1A 00`` address length for this profile's addressing."""
    try:
        return _MEMORY_ADDRESS_LEN[memory.addressing]
    except KeyError:
        raise ValueError(f"{memory.addressing} is not a CI-V memory layout") from None


def require_write_layout(memory: MemoryProfile) -> MemoryWriteLayout:
    """Return the profile's structurally valid write layout or raise ValueError.

    The runtime admission gate (:func:`rigplane.profiles.admit_memory_write`)
    checks policy. This check also applies to direct SDK calls.
    """
    layout = memory.write_layout
    if not isinstance(layout, MemoryWriteLayout) or layout.validation_errors():
        raise ValueError(
            "this profile declares no verified memory write layout "
            "([memory].write_layout)"
        )
    return layout


def layout_decode_available(memory: MemoryProfile) -> bool:
    """Check whether the profile declares a structurally valid write record."""
    try:
        require_write_layout(memory)
    except ValueError:
        return False
    return True


def record_field_offset(layout: MemoryWriteLayout, field: MemoryWriteField) -> int:
    """Where a declared field starts in the wire record, block copies included."""
    span = layout.data_block_span()
    if span is None or field.offset < span[1]:
        return field.offset
    return field.offset + (layout.copies - 1) * (span[1] - span[0])
