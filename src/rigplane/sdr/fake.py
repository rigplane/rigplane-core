"""Deterministic fake IQ source for tests (MOR-3151).

Phase-continuous complex64 blocks — configured tones over a seeded
noise floor — via :meth:`FakeIqSource.pump` or an optional background
reader thread.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any, Callable, Sequence

from rigplane.scope.stats import SourceStats, SourceStatsRecorder

from .types import (
    IqBlock,
    IqLevelMeter,
    IqRetune,
    IqSourceFacts,
    IqSourceSpec,
    IqSourceStatsSnapshot,
)

__all__ = ["FakeIqSource", "PacedFakeIqSource"]


def _import_numpy() -> Any:
    """Lazy-import numpy to avoid a hard dependency at module level."""
    from rigplane.core._optional_deps import _require_numpy

    _require_numpy()
    import numpy as np

    return np


class FakeIqSource:
    """Deterministic in-process :class:`~rigplane.sdr.protocol.IqSource`.

    Emits ``block_size`` complex64 blocks: the configured ``tones``
    (``(offset_hz, dbfs)`` relative to center) over a white-noise floor
    at ``noise_floor_dbfs``; generation is seeded and phase-continuous,
    so equal settings and seeds produce identical streams.

    Args:
        center_freq_hz: Initial center frequency in Hz.
        sample_rate_hz: Complex sample rate in Hz.
        block_size: Samples per emitted :class:`IqBlock`.
        tones: ``(offset_hz, dbfs)`` pairs to inject; full scale = 0 dBFS.
        noise_floor_dbfs: White-noise floor level in dBFS.
        frequency_range: ``(low, high)`` reported by
            :meth:`frequency_range_hz`.
        seed: Noise RNG seed.
        background_interval_s: When not ``None``, ``open()`` starts a
            daemon reader thread that emits one block per interval.
        facts: Source tuning facts; default is independent tuning.
        facts_by_rate: Optional per-rate overrides for usable bandwidth, DC and antennas.
        gains: Reported gain elements; enables the IQ meter when supplied.
    """

    def __init__(
        self,
        *,
        center_freq_hz: int = 0,
        sample_rate_hz: int = 2_400_000,
        block_size: int = 4096,
        tones: Sequence[tuple[float, float]] = (),
        noise_floor_dbfs: float = -90.0,
        frequency_range: tuple[int, int] = (0, 6_000_000_000),
        seed: int = 0,
        background_interval_s: float | None = None,
        facts: IqSourceFacts | None = None,
        resolved_spec: IqSourceSpec | None = None,
        facts_by_rate: Mapping[int, IqSourceFacts] | None = None,
        gains: Mapping[str, float] | None = None,
    ) -> None:
        np = _import_numpy()
        self._np = np
        self._rng = np.random.default_rng(seed)

        self._facts = facts if facts is not None else IqSourceFacts()
        self._facts_by_rate = dict(facts_by_rate or {})
        self._gains = None if gains is None else dict(gains)
        self._levels = IqLevelMeter()
        self._resolved_spec = resolved_spec
        self._center_freq = int(center_freq_hz)
        self._sample_rate = int(sample_rate_hz)
        self._block_size = int(block_size)
        self._tones = tuple(
            (float(offset_hz), float(dbfs)) for offset_hz, dbfs in tones
        )
        self._noise_floor_dbfs = float(noise_floor_dbfs)
        self._frequency_range = (
            int(frequency_range[0]),
            int(frequency_range[1]),
        )
        self._background_interval_s = background_interval_s

        self._gain_db: float | None = None
        self._callback: Callable[[IqBlock], None] | None = None
        self._retune_callback: Callable[[IqRetune], None] | None = None
        self._is_open = False
        self._reader_stats = SourceStatsRecorder()
        self._overflow = False
        self._sample_index = 0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    # -- IqSource lifecycle ---------------------------------------------------

    @property
    def resolved_spec(self) -> IqSourceSpec | None:
        return self._resolved_spec

    def source_stats(self) -> SourceStats:
        stats = self._reader_stats.snapshot()
        if self._gains is None and not self._facts_by_rate:
            return stats
        return IqSourceStatsSnapshot(
            **asdict(stats),
            usable_bandwidth_hz=self.facts.usable_bandwidth_hz
            if self._is_open
            else None,
            levels=self._levels.snapshot(time.monotonic(), self._gains)
            if self._is_open and self._gains is not None
            else None,
        )

    def open(self) -> None:
        """Open the source; starts the background thread when configured."""
        if self._is_open:
            return
        self._levels = IqLevelMeter()
        self._is_open = True
        self._reader_stats.activate(time.monotonic())
        if self._background_interval_s is not None:
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._background_loop,
                name="FakeIqSource-reader",
                daemon=True,
            )
            self._thread.start()

    def close(self) -> None:
        """Stop the background thread (if any) and mark the source closed."""
        self._is_open = False
        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)
            self._thread = None

    @property
    def is_open(self) -> bool:
        """Whether the source is open."""
        return self._is_open

    @property
    def facts(self) -> IqSourceFacts:
        """Return the configured facts for the current rate."""
        return self._facts_by_rate.get(self._sample_rate, self._facts)

    # -- IqSource configuration ----------------------------------------------

    def set_center_freq(self, hz: int) -> None:
        """Set the center frequency reported by emitted blocks."""
        self._center_freq = int(hz)

    @property
    def center_freq_hz(self) -> int:
        """Current center frequency in Hz."""
        return self._center_freq

    def set_sample_rate(self, hz: int) -> None:
        """Set the sample rate reported by emitted blocks."""
        if hz != self._sample_rate:
            self._levels = IqLevelMeter()
        self._sample_rate = int(hz)

    @property
    def sample_rate_hz(self) -> int:
        """Current sample rate in Hz."""
        return self._sample_rate

    def set_gain(self, db: float | None) -> None:
        """Record a gain request; ``None`` means AGC."""
        self._gain_db = None if db is None else float(db)

    def frequency_range_hz(self) -> tuple[int, int]:
        """Return the configured ``(low, high)`` tunable range in Hz."""
        return self._frequency_range

    # -- IqSource streaming ---------------------------------------------------

    def on_block(self, callback: Callable[[IqBlock], None] | None) -> None:
        """Set (or clear with ``None``) the single block callback."""
        self._callback = callback

    def on_retune(self, callback: Callable[[IqRetune], None] | None) -> None:
        self._retune_callback = callback

    def retune_externally(self, event: IqRetune) -> None:
        self.set_center_freq(event.center_freq_hz)
        callback = self._retune_callback
        if callback is not None:
            callback(event)

    def pump(self, n_blocks: int) -> None:
        """Generate and deliver ``n_blocks`` blocks synchronously.

        Mirrors the reader thread on the caller's thread (for tests).

        Args:
            n_blocks: Number of blocks to emit.

        Raises:
            RuntimeError: When the source is not open.
        """
        if not self._is_open:
            raise RuntimeError("FakeIqSource.pump() requires an open source")
        for _ in range(n_blocks):
            self._emit_block()

    def set_overflow(self, active: bool) -> None:
        """Flag all subsequently emitted blocks (never drops samples).

        Args:
            active: ``True`` to mark subsequent blocks as overflowed.
        """
        self._overflow = bool(active)

    # -- internals ------------------------------------------------------------

    def _background_loop(self) -> None:
        interval = self._background_interval_s
        while self._is_open and not self._stop_event.is_set():
            self._emit_block()
            self._stop_event.wait(interval)

    def _emit_block(self) -> None:
        callback = self._callback
        center_freq_hz = self._center_freq
        # A slaved source with centre 0 has an unknown frequency (see
        # IqSource.set_center_freq); drop the block instead of publishing
        # a bogus 0 Hz centre.
        if self.facts.tuning == "slaved" and center_freq_hz == 0:
            return
        block = IqBlock(
            samples=self._generate_samples(),
            center_freq_hz=center_freq_hz,
            sample_rate_hz=self._sample_rate,
            timestamp_s=time.monotonic(),
            overflow=self._overflow,
        )
        self._reader_stats.read(block.timestamp_s, len(block.samples))
        if block.overflow:
            self._reader_stats.overflow()
        if self._gains is not None:
            self._levels.read(block)
        if callback is not None:
            callback(block)

    def _generate_samples(self) -> Any:
        """Generate one block_size complex64 sample array."""
        np = self._np
        count = self._block_size
        indices = np.arange(self._sample_index, self._sample_index + count)
        self._sample_index += count

        acc = np.zeros(count, dtype=np.complex128)
        for offset_hz, dbfs in self._tones:
            amplitude = 10.0 ** (dbfs / 20.0)
            acc += amplitude * np.exp(
                2j * np.pi * offset_hz * indices / self._sample_rate
            )

        noise_amplitude = 10.0 ** (self._noise_floor_dbfs / 20.0)
        if noise_amplitude > 0.0:
            # Complex noise: split power evenly between I and Q so the
            # total (I²+Q²) RMS sits at noise_floor_dbfs.
            per_component = noise_amplitude / math.sqrt(2.0)
            acc += self._rng.standard_normal(count) * per_component
            acc += 1j * self._rng.standard_normal(count) * per_component

        return acc.astype(np.complex64)


class PacedFakeIqSource(FakeIqSource):
    """Model a device ring whose samples arrive independently of the reader.

    ``pump_due`` also permits deterministic tests with an injected clock.
    The reader loses the oldest blocks when the finite device ring fills.
    """

    def __init__(
        self,
        *,
        buffer_blocks: int = 16,
        clock: Callable[[], float] = time.monotonic,
        background: bool = True,
        **kwargs: Any,
    ) -> None:
        if type(buffer_blocks) is not int or buffer_blocks <= 0:
            raise ValueError("buffer_blocks must be a positive integer")
        if "background_interval_s" in kwargs:
            raise ValueError("paced source controls its own reader interval")
        super().__init__(**kwargs)
        if self._sample_rate <= 0 or self._block_size <= 0:
            raise ValueError("sample rate and block size must be positive")
        self._capacity = buffer_blocks
        self._clock = clock
        self._background = background
        self._next_block_at = 0.0

    def open(self) -> None:
        if self._is_open:
            return
        self._next_block_at = self._clock() + self._block_size / self._sample_rate
        super().open()
        if self._background:
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._paced_loop, daemon=True)
            self._thread.start()

    def pump_due(self) -> int:
        if not self._is_open:
            raise RuntimeError("paced source is not open")
        now = self._clock()
        interval = self._block_size / self._sample_rate
        if now < self._next_block_at:
            return 0
        due = int((now - self._next_block_at) / interval) + 1
        self._next_block_at += due * interval
        lost = max(0, due - self._capacity)
        self._sample_index += lost * self._block_size
        self._overflow = lost > 0
        for _ in range(min(due, self._capacity)):
            self._emit_block()
            self._overflow = False
        return min(due, self._capacity)

    def _paced_loop(self) -> None:
        while not self._stop_event.is_set():
            self.pump_due()
            self._stop_event.wait(max(0.0, self._next_block_at - self._clock()))
