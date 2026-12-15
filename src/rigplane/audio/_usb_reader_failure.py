"""Typed failure records emitted by USB topology readers."""

from typing import Literal, TypedDict


class UsbReaderFailure(TypedDict):
    part: str
    reason: str


ReaderOverrun = Literal["timeout", "pool_saturated"]


def reader_overrun(failures: tuple[UsbReaderFailure, ...]) -> ReaderOverrun | None:
    """Interpret reader failure reasons, preferring worker pool saturation."""
    reasons = {failure["reason"] for failure in failures}
    if "AudioWorkerPoolSaturatedError" in reasons:
        return "pool_saturated"
    if reasons.intersection({"TimeoutError", "TimeoutExpired"}):
        return "timeout"
    return None
