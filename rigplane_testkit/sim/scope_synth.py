"""Synthetic CI-V scope sweeps for a profile without a recording (MOR-7005).

No IC-7110 has ever been on the bench, so there is no recorded ``27 00``
sweep to replay. This module builds whole sweeps in the USB form the
maker's guide describes (G p.33): 11 parts, 475 points — part 1 carries
the mode, the frequency information and the out-of-range flag and no
points, parts 2-10 carry 50 points each and part 11 carries 25.

A sweep is built from the receiver byte the radio sent, the scope mode,
the centre frequency and the span half-width, and a list of ``(frequency,
level)`` signals over a flat noise floor. In centre mode (00) part 1
carries the centre frequency and the span value; in the other modes it
carries the lower and upper edge. When the out-of-range flag is set only
part 1 goes out: the guide says a flagged sweep carries no points, and
the Core assembler returns the frame on part 1 alone.

Pixel ``i`` (0-based, of 475) shows the bin centred on
``start + (i + 0.5) * width / 475``: a signal exactly on a bin centre
lands on one pixel — the tuned frequency in centre mode is pixel 237 —
and everywhere else the floor shows.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from rigplane.commands import CONTROLLER_ADDR, build_civ_frame
from rigplane.types import bcd_encode

_SCOPE_CMD = 0x27
_SCOPE_WAVE = 0x00
_SEQ_MAX = 11
_MID_PART_PIXELS = 50
_LAST_PART_PIXELS = 25
_PIXEL_MAX = 160

_DEFAULT_NOISE_FLOOR = 20

#: The point count every shipped Icom scope carries; the part layout below
#: (part 1 metadata only, parts 2-10 fifty points, part 11 twenty-five)
#: only adds up for this value.
SYNTHETIC_BINS = 475


def _bcd_seq(number: int) -> int:
    """The 1-11 part number as one BCD byte on the wire."""
    return ((number // 10) << 4) | (number % 10)


@dataclass
class SyntheticScopeState:
    """Live panel-side scope state for a synthetic source (MOR-7005).

    The panel owns every field: tests move them the way an operator's
    hand on the radio would. The shown receiver selects the receiver byte
    on the wire and whose tuned frequency centres the window; the span is
    the ``27 15`` half-width in Hz (the profile preset value).
    """

    rate_hz: float
    shown_receiver: int = 0
    modes: dict[int, int] = field(default_factory=lambda: {0: 0, 1: 0})
    spans_hz: dict[int, int] = field(default_factory=lambda: {0: 2500, 1: 2500})
    edges: dict[int, int] = field(default_factory=lambda: {0: 1, 1: 1})
    #: The lower and upper edge shown in the modes other than centre.
    windows_hz: dict[int, tuple[int, int]] = field(default_factory=dict)
    out_of_range: bool = False
    signals: tuple[tuple[int, int], ...] = ()
    noise_floor: int = _DEFAULT_NOISE_FLOOR


def build_scope_sweep(
    *,
    civ_addr: int,
    receiver: int,
    mode: int,
    center_hz: int,
    span_hz: int,
    signals: tuple[tuple[int, int], ...] = (),
    noise_floor: int = _DEFAULT_NOISE_FLOOR,
    out_of_range: bool = False,
    window_hz: tuple[int, int] | None = None,
    bins: int = SYNTHETIC_BINS,
) -> tuple[bytes, ...]:
    """Build one whole synthetic scope sweep as complete CI-V frames.

    Args:
        civ_addr: The radio's CI-V address (the frames' source).
        receiver: 0 for MAIN, 1 for SUB — the byte the radio sent.
        mode: The scope mode part 1 carries (0 centre, 1 fixed, 2
            scroll-C, 3 scroll-F).
        center_hz: The tuned frequency the window is centred on.
        span_hz: The half-width the ``27 15`` span table selects.
        signals: ``(frequency_hz, level)`` peaks over the floor.
        noise_floor: The flat floor every other pixel shows (0-160).
        window_hz: The lower and upper edge in every mode but centre; the
            dial does not move them.
        out_of_range: When true only the flagged part 1 is returned.
        bins: The point count (475 on every shipped Icom scope).

    Returns:
        Eleven frames, or one flagged frame when out of range.
    """
    if receiver not in (0, 1):
        raise ValueError(f"scope receiver must be 0 or 1, got {receiver}")
    if mode not in (0, 1, 2, 3):
        raise ValueError(f"scope mode must be 0-3, got {mode}")
    if center_hz <= 0:
        raise ValueError(f"centre must be positive, got {center_hz}")
    if span_hz <= 0:
        raise ValueError(f"span half-width must be positive, got {span_hz}")
    if not 0 <= noise_floor <= _PIXEL_MAX:
        raise ValueError(f"noise floor must be 0-160, got {noise_floor}")
    for frequency_hz, level in signals:
        if frequency_hz <= 0:
            raise ValueError(f"signal frequency must be positive, got {frequency_hz}")
        if not 0 <= level <= _PIXEL_MAX:
            raise ValueError(f"signal level must be 0-160, got {level}")

    if (mode == 0) != (window_hz is None):
        raise ValueError("centre mode takes no window, every other mode needs one")
    if window_hz is None:
        start_hz, end_hz = center_hz - span_hz, center_hz + span_hz
        field_a, field_b = center_hz, span_hz
    else:
        start_hz, end_hz = field_a, field_b = window_hz
        if not 0 <= start_hz < end_hz:
            raise ValueError(f"window must be ascending from 0 Hz, got {window_hz}")

    head = (
        bytes([receiver, _bcd_seq(1), _bcd_seq(_SEQ_MAX), mode])
        + bcd_encode(field_a)
        + bcd_encode(field_b)
        + bytes([int(out_of_range)])
    )
    first = build_civ_frame(
        CONTROLLER_ADDR, civ_addr, _SCOPE_CMD, sub=_SCOPE_WAVE, data=head
    )
    if out_of_range:
        return (first,)

    width_hz = end_hz - start_hz
    pixels = bytearray([noise_floor]) * bins
    for frequency_hz, level in signals:
        if not start_hz <= frequency_hz < end_hz:
            continue
        index = (frequency_hz - start_hz) * bins // width_hz
        if level > pixels[index]:
            pixels[index] = level

    frames = [first]
    offset = 0
    for part in range(2, _SEQ_MAX + 1):
        count = _LAST_PART_PIXELS if part == _SEQ_MAX else _MID_PART_PIXELS
        chunk = bytes(pixels[offset : offset + count])
        frames.append(
            build_civ_frame(
                CONTROLLER_ADDR,
                civ_addr,
                _SCOPE_CMD,
                sub=_SCOPE_WAVE,
                data=bytes([receiver, _bcd_seq(part), _bcd_seq(_SEQ_MAX)]) + chunk,
            )
        )
        offset += count
    assert offset == bins
    return tuple(frames)
