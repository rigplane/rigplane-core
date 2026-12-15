"""Typed snapshots of the scope pipeline; unavailable metrics are null."""

from __future__ import annotations

import threading
from dataclasses import dataclass


@dataclass(frozen=True)
class SourceStats:
    samples_per_second: float | None = None
    read_gap_max_s: float | None = None
    overflow_events: int = 0
    time_to_first_sample_s: float | None = None


@dataclass(frozen=True)
class EnginePlan:
    path: str
    fft_size: int


@dataclass(frozen=True)
class EngineStats:
    ring_fill: int = 0
    ring_capacity: int = 0
    dropped_blocks: int = 0
    tick_p50_s: float | None = None
    tick_p95_s: float | None = None
    tick_max_s: float | None = None
    late_ticks: int = 0
    frames_rendered: int = 0
    active_plans: tuple[EnginePlan, ...] = ()


@dataclass(frozen=True)
class LinkStats:
    # Delivery instrumentation belongs to the hub and transport owners.
    frames_encoded: int | None = None
    frames_offered: int | None = None
    frames_sent: int | None = None
    skipped_by_rate: int | None = None
    skipped_by_link: int | None = None
    bytes_per_second: float | None = None
    backlog: int | None = None


@dataclass(frozen=True)
class ScopePipelineStats:
    source: SourceStats | None = None
    engine: EngineStats | None = None
    link: LinkStats | None = None
    event_loop_lag_max_s: float | None = None


class SourceStatsRecorder:
    """Reader-owned measurements, independent of any IQ consumer."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._activation: float | None = None
        self._first: float | None = None
        self._last: float | None = None
        self._samples = 0
        self._first_samples = 0
        self._gap = 0.0
        self._overflows = 0

    def activate(self, now: float) -> None:
        with self._lock:
            self._activation = now
            self._first = self._last = None
            self._samples = 0
            self._first_samples = 0
            self._overflows = 0
            self._gap = 0.0

    def overflow(self) -> None:
        with self._lock:
            self._overflows += 1

    def read(self, now: float, samples: int) -> None:
        with self._lock:
            if self._first is None:
                self._first = now
                self._first_samples = samples
            if self._last is not None:
                self._gap = max(self._gap, now - self._last)
            self._last = now
            self._samples += samples

    def snapshot(self) -> SourceStats:
        with self._lock:
            duration = (
                self._last - self._first
                if self._last is not None and self._first is not None
                else 0
            )
            return SourceStats(
                samples_per_second=(
                    (self._samples - self._first_samples) / duration
                    if duration > 0
                    else None
                ),
                read_gap_max_s=self._gap if duration > 0 else None,
                overflow_events=self._overflows,
                time_to_first_sample_s=(self._first - self._activation)
                if self._first is not None and self._activation is not None
                else None,
            )
