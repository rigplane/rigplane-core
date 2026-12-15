"""Standalone scope-v2 decoder; accepts one complete binary message."""

import math
import struct
from typing import Literal, NotRequired, TypedDict


class ReferenceLevels(TypedDict):
    level_max: int
    db_floor: float
    db_per_step: float


class ReferenceFrame(TypedDict):
    levels: NotRequired[ReferenceLevels]
    source: Literal["radio", "audio_fft", "iq_fft"]
    source_id: str
    device_id: NotRequired[str]
    receiver: int | None
    view_start_hz: float
    view_end_hz: float
    coverage_start_hz: float
    coverage_end_hz: float
    width: int
    pixels: list[int] | None
    out_of_range: bool
    epoch: int
    seq: int
    sent_at_ms: int | None


_HEADER = struct.Struct("<BBBBHHIIqdddd")
_KINDS: tuple[Literal["radio", "audio_fft", "iq_fft"], ...] = (
    "radio",
    "audio_fft",
    "iq_fft",
)


def decode(data: bytes) -> ReferenceFrame:
    if len(data) < _HEADER.size:
        raise ValueError("short header")
    (
        msg,
        kind,
        flags,
        length,
        receiver,
        width,
        epoch,
        seq,
        stamp,
        start,
        end,
        low,
        high,
    ) = _HEADER.unpack_from(data)
    if msg != 2 or kind >= len(_KINDS) or flags & ~15:
        raise ValueError("invalid message type, source or flags")
    offset = _HEADER.size + length
    identity = data[_HEADER.size : offset]
    device_id = None
    if flags & 4:
        if len(data) <= offset:
            raise ValueError("missing device identity")
        device_length = data[offset]
        start_identity = offset + 1
        offset = start_identity + device_length
        device = data[start_identity:offset]
        if not device or any(c < 33 or c > 126 for c in device):
            raise ValueError("invalid device identity")
        device_id = device.decode("ascii")
    levels = None
    if flags & 8:
        if offset + 2 > len(data):
            raise ValueError("missing extension length")
        size = struct.unpack_from("<H", data, offset)[0]
        offset += 2
        end_ext = offset + size
        if end_ext > len(data):
            raise ValueError("truncated extension")
        while offset < end_ext:
            if offset + 2 > end_ext:
                raise ValueError("truncated TLV header")
            tag, length = data[offset : offset + 2]
            offset += 2
            if offset + length > end_ext:
                raise ValueError("truncated TLV")
            if tag == 1:
                if length != 9 or levels is not None:
                    raise ValueError("invalid levels TLV")
                maximum, floor, step = struct.unpack_from("<Bff", data, offset)
                if not math.isfinite(floor) or not math.isfinite(step) or step <= 0:
                    raise ValueError("invalid levels")
                levels = ReferenceLevels(
                    level_max=maximum, db_floor=floor, db_per_step=step
                )
            offset += length
    if len(data) != offset + (width if flags & 2 else 0):
        raise ValueError("invalid message length")
    if not identity or any(c < 33 or c > 126 for c in identity):
        raise ValueError("invalid source ID")
    if (
        not all(math.isfinite(v) for v in (start, end, low, high))
        or not 0 <= start <= low <= high <= end
        or start == end
    ):
        raise ValueError("invalid frequency geometry")
    if width == 0 or not -1 <= stamp <= 2**53 - 1:
        raise ValueError("invalid width or timestamp")
    result = ReferenceFrame(
        source=_KINDS[kind],
        source_id=identity.decode("ascii"),
        receiver=None if receiver == 65535 else receiver,
        view_start_hz=start,
        view_end_hz=end,
        coverage_start_hz=low,
        coverage_end_hz=high,
        width=width,
        pixels=list(data[offset:]) if flags & 2 else None,
        out_of_range=bool(flags & 1),
        epoch=epoch,
        seq=seq,
        sent_at_ms=None if stamp == -1 else stamp,
    )
    if device_id is not None:
        result["device_id"] = device_id
    if levels is not None:
        result["levels"] = levels
    return result
