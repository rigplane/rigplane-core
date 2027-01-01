"""Playback of received audio at the position its source gave it (MOR-6858).

The output clock moves one cursor over the positions of :mod:`media_clock`. A
sample plays when the cursor reaches its position, a missing one is silence for
exactly as long as the gap, and a late one is dropped. So a lost, repeated or
reordered packet never moves the audio after it.

The cursor starts ``TARGET_S`` behind the newest audio and leaves the clock only
when the audio itself moved for good, or the device stood still; see
:meth:`MediaTimeline.write`.

Not thread-safe: the owning stream calls it under its own lock, and gives the
time of each call, so the rules can be tested without waiting.
"""

from __future__ import annotations

import math
from collections import deque
from typing import Any

from .media_clock import MediaSpan

__all__ = ["TARGET_S", "MediaTimeline"]

#: Delay between the arrival of audio and its playback.
TARGET_S = 0.300
#: Audio further ahead of the cursor than this is not stored.
_AHEAD_S = 1.500
_RING_S = 2
#: The path counts as slower when nine tenths of the audio of the last second came
#: too late at a steady lead (MOR-7124): late audio from the start of that second
#: on, for at least half of the time of each half, the best leads of the halves no
#: further apart than ``_STEADY_LEAD_S``. What an outage left behind mostly comes in
#: a burst or faster than it plays. No such test is perfect, so audio later than
#: ``_STEADY_LATE_MAX_S`` never counts here: a wrong guess then costs a delay that
#: the rule on spare delay takes back, and audio on time still fits in the ring.
#: Everything else counts after the long window: no queue on the way holds as much.
#: The new delay follows the least late audio of the last second.
_STEADY_WINDOW_S = 1.0
_STEADY_LEAD_S = 0.040
_STEADY_LATE_MAX_S = 0.800
_LATE_WINDOW_S = 10.0
_LATE_SHARE = 0.9
#: Packets further apart than this are an outage, and what comes after it can be a
#: burst of old audio: the watch for a slower path begins again.
_OUTAGE_S = 1.0
#: A device that asked for nothing this long stood still (sleep, a stalled driver).
#: The sound went on meanwhile, so the cursor moves on by the same time.
_STANDSTILL_S = 0.5
#: Whatever left more delay than needed (a shorter pause of the device, a path that
#: became faster): when even the latest packet of a whole window comes this much
#: earlier than the target asks, the cursor moves up to the target.
_SPARE_WINDOW_S = 2.0
_SPARE_S = 0.100
#: Clock correction: the best lead of each window against the one before.
_DRIFT_WINDOW_S = 5.0
_DRIFT_WINDOW_MIN_AUDIO_S = 3.0
_DRIFT_MAX = 600e-6
_DRIFT_SLOPE_GAIN = 0.3
_DRIFT_GAIN_PER_S = 2.5e-3
#: A larger jump of the lead is a change of the path, not of a clock.
_DRIFT_STEP_S = 0.008


class MediaTimeline:
    """A ring addressed by media position, read at the pace of the output clock."""

    def __init__(self, np: Any, sample_rate: int, channels: int) -> None:
        self._np = np
        self._rate = sample_rate
        self._size = _RING_S * sample_rate
        self._pcm = np.zeros((self._size, channels), np.int16)
        self._filled = np.zeros(self._size, bool)
        self._target = round(TARGET_S * sample_rate)
        self._ahead = round(_AHEAD_S * sample_rate)
        #: How often the cursor was set, the first time included.
        self.anchors = 0
        self.late_samples = 0
        self.early_samples = 0
        #: Output without audio at its position, after playback had started.
        self.silent_samples = 0
        self.gaps = 0
        self._generation: int | None = None
        self._start_over()

    def clear(self) -> int:
        """Forget the audio and the cursor; the next write starts anew.

        Returns how many samples were waiting to be played.
        """
        waiting = int(self._filled.sum()) + sum(map(len, self._waiting.values()))
        self._generation = None
        self._start_over()
        return waiting

    def _start_over(self) -> None:
        self._filled[:] = False
        self._cursor: float | None = None
        self._first_at = 0.0
        self._last_at = 0.0
        self._waiting: dict[int, Any] = {}
        self._newest = 0
        self._rendered_to = 0
        self._read_at = 0.0
        self._read_from = 0.0
        self._stands_still = False
        self._in_gap = False
        self._watch_path_anew(0.0)

    def _watch_path_anew(self, now: float) -> None:
        self._anchored_at = now
        self._arrivals: deque[tuple[float, int, bool]] = deque()
        self._late_leads: deque[tuple[float, float, float, int]] = deque()
        self._watch_spare_anew(now)
        self._window_at: float | None = None
        self._window_lead = 0.0
        self._window_samples = 0
        self._reference: float | None = None
        self._previous: float | None = None
        self._bias = 0.0
        self.ratio = 1.0

    def _watch_spare_anew(self, now: float) -> None:
        self._spare_window_at = now
        self._least_lead_s = math.inf

    @property
    def buffered(self) -> int:
        """Samples from the cursor to the newest stored audio, gaps included."""
        if self._cursor is None:
            return 0
        return max(0, self._newest - math.floor(self._cursor))

    # -- write side --------------------------------------------------------

    def write(self, now: float, span: MediaSpan, pcm: Any) -> None:
        """Store one packet; ``pcm`` has one row per sample, at the ring's rate.

        The cursor is set again in three cases only: a newer generation, a path
        that has become slower, and audio too far ahead once there is nothing
        left to play. It moves up after a standstill of the device and
        when more delay is left than needed. It never returns to audio already
        played.
        """
        if self._generation is None or span.generation > self._generation:
            self._start_over()
            self._generation = span.generation
            self._first_at = now
        elif span.generation < self._generation:
            self.late_samples += len(pcm)
            return
        if self._cursor is None:
            if now - self._last_at > _OUTAGE_S:
                self._waiting.clear()  # nobody played it in time
            if not self._waiting:
                self._first_at = now
            self._newest = max(self._newest, span.start + len(pcm))
            self._waiting[span.start] = pcm
            self._last_at = now
            # The cursor will start a target behind the newest: no use for the rest.
            oldest = self._newest - self._target
            self._waiting = {
                at: x for at, x in self._waiting.items() if at + len(x) > oldest
            }
            return
        self._pass_standstill(now)
        end = span.start + len(pcm)
        lead = end - self._cursor
        if lead > self._ahead:
            if self._filled.any():
                self.early_samples += len(pcm)
                return
            self._newest = end
            self._anchor(now)
        elif lead < len(pcm):  # some of it is late already
            self._note_arrival(now, len(pcm), late=True)
            self._watch_spare_anew(now)
            # The cursor moves in blocks; between them the clock moves on.
            clock = self._read_from + (now - self._read_at) * self._rate
            self._late_leads.append((now, lead, end - clock, len(pcm)))
            while now - self._late_leads[0][0] > _STEADY_WINDOW_S:
                self._late_leads.popleft()
            if not self._path_is_slower(now):
                self._store(span.start, pcm)
                return
            self._newest = round(
                self._cursor + max(late[1] for late in self._late_leads)
            )
            self._anchor(now)
        else:
            self._note_arrival(now, len(pcm), late=False)
            # The cursor moves in blocks; between them the clock moves on.
            played_s = now - self._read_at
            lead_s = (end - self._read_from) / self._rate - played_s
            self._watch_clock(now, lead_s, len(pcm))
            self._drop_spare_delay(now, lead_s)
        self._store(span.start, pcm)

    def _store(self, start: int, pcm: Any) -> None:
        assert self._cursor is not None
        # A cursor that went back waits in silence, it repeats nothing.
        first = max(start, math.ceil(self._cursor), self._rendered_to)
        self.late_samples += min(first - start, len(pcm))
        pcm = pcm[first - start :]
        if not len(pcm):
            return
        self._newest = max(self._newest, first + len(pcm))
        slots = self._np.arange(first, first + len(pcm)) % self._size
        self._pcm[slots] = pcm
        self._filled[slots] = True

    def _anchor(self, now: float) -> None:
        self._cursor = float(max(self._newest - self._target, 0))
        self._filled[:] = False
        self._read_at = now
        self._read_from = self._cursor
        self.anchors += 1
        self._watch_path_anew(now)

    def _pass_standstill(self, now: float) -> None:
        assert self._cursor is not None
        due = self._read_at + (self._cursor - self._read_from) / self._rate
        if now - due < (0.0 if self._stands_still else _STANDSTILL_S):
            return
        self._stands_still = True
        self._skip((now - due) * self._rate)
        self._read_at, self._read_from = now, self._cursor
        self._watch_spare_anew(now)

    def _skip(self, samples: float) -> None:
        assert self._cursor is not None
        start = math.floor(self._cursor)
        self._cursor += samples
        self._read_from += samples
        passed = min(math.floor(self._cursor) - start, self._size)
        self._filled[self._np.arange(start, start + passed) % self._size] = False

    def _drop_spare_delay(self, now: float, lead_s: float) -> None:
        self._least_lead_s = min(self._least_lead_s, lead_s)
        if now - self._spare_window_at < _SPARE_WINDOW_S:
            return
        spare_s = self._least_lead_s - TARGET_S
        self._watch_spare_anew(now)
        if spare_s > _SPARE_S:
            self._skip(spare_s * self._rate)

    def _note_arrival(self, now: float, samples: int, *, late: bool) -> None:
        if self._arrivals and now - self._arrivals[-1][0] > _OUTAGE_S:
            self._arrivals.clear()
            self._late_leads.clear()
            self._watch_spare_anew(now)
        self._arrivals.append((now, samples, late))
        while now - self._arrivals[0][0] > _LATE_WINDOW_S:
            self._arrivals.popleft()

    def _path_is_slower(self, now: float) -> bool:
        if self._is_steadily_late(now) and self._mostly_late(now - _STEADY_WINDOW_S):
            return True
        # Also when little arrives, as long as it is spread over the whole window.
        if now - max(self._anchored_at, self._arrivals[0][0]) < 0.95 * _LATE_WINDOW_S:
            return False
        return self._mostly_late(now - _LATE_WINDOW_S)

    def _is_steadily_late(self, now: float) -> bool:
        """Late audio all through the last second, neither catching up nor falling back."""
        if now - self._late_leads[0][0] < 0.95 * _STEADY_WINDOW_S:
            return False
        half_s = _STEADY_WINDOW_S / 2
        halves: tuple[list[float], list[float]] = ([], [])
        heard = [0, 0]
        for at, _, lead, samples in self._late_leads:
            newer = at >= now - half_s
            halves[newer].append(lead)
            heard[newer] += samples
        if min(heard) < half_s / 2 * self._rate:
            return False
        older, newest = map(max, halves)
        return (
            abs(newest - older) <= _STEADY_LEAD_S * self._rate
            and newest >= -_STEADY_LATE_MAX_S * self._rate
        )

    def _mostly_late(self, since: float) -> bool:
        heard = late = 0
        for at, samples, is_late in self._arrivals:
            if at >= since:
                heard += samples
                late += samples * is_late
        return late >= _LATE_SHARE * heard

    def _watch_clock(self, now: float, lead_s: float, samples: int) -> None:
        if self._window_at is None:
            self._window_at, self._window_lead, self._window_samples = now, lead_s, 0
        self._window_lead = max(self._window_lead, lead_s)
        self._window_samples += samples
        if now - self._window_at < _DRIFT_WINDOW_S:
            return
        # A window with a cut in it says nothing about the clocks.
        if self._window_samples >= _DRIFT_WINDOW_MIN_AUDIO_S * self._rate:
            self._steer(self._window_lead)
        self._window_at = None

    def _steer(self, lead_s: float) -> None:
        if self._previous is not None and abs(lead_s - self._previous) > _DRIFT_STEP_S:
            self._previous = self._reference = None
        if self._reference is None:
            self._reference = lead_s
        if self._previous is not None:
            slope = (lead_s - self._previous) / _DRIFT_WINDOW_S
            self._bias += _DRIFT_SLOPE_GAIN * slope
            self._bias = max(-_DRIFT_MAX, min(_DRIFT_MAX, self._bias))
        self._previous = lead_s
        wanted = self._bias + _DRIFT_GAIN_PER_S * (lead_s - self._reference)
        self.ratio = 1.0 + max(-_DRIFT_MAX, min(_DRIFT_MAX, wanted))

    # -- read side ---------------------------------------------------------

    def read(self, now: float, frames: int) -> Any | None:
        """The next output block, or ``None`` before playback has started."""
        np = self._np
        if self._cursor is None:
            # A first burst can be old, so the wait counts time, not audio.
            if (
                not self._waiting
                or now - self._first_at < TARGET_S - frames / self._rate
            ):
                return None
            if now - self._last_at > _OUTAGE_S:
                # Nobody played it in time. The wait starts again with the next audio.
                self._waiting.clear()
                return None
            self._anchor(now)
            waiting, self._waiting = self._waiting, {}
            for start, pcm in waiting.items():
                self._store(start, pcm)
        self._pass_standstill(now)
        self._stands_still = False
        cursor = self._cursor
        assert cursor is not None
        self._read_at, self._read_from = now, cursor
        positions = cursor + np.arange(frames) * self.ratio
        base = np.floor(positions).astype(np.int64)
        fraction = (positions - base).reshape(-1, 1)
        here, after = base % self._size, (base + 1) % self._size
        filled = self._filled[here]
        samples = self._pcm[here].astype(np.float64)
        # Next to a gap the received sample plays alone, never mixed with silence.
        mixed = samples + (self._pcm[after] - samples) * fraction
        both = (filled & self._filled[after]).reshape(-1, 1)
        block = np.where(both, mixed, samples) * filled.reshape(-1, 1)
        self._cursor = cursor + frames * self.ratio
        self._filled[
            np.arange(math.floor(cursor), math.floor(self._cursor)) % self._size
        ] = False
        self._count_silence(base, filled)
        return np.rint(block).astype(np.int16)

    def _count_silence(self, base: Any, filled: Any) -> None:
        heard = int(filled.sum())
        if heard:
            self._rendered_to = int(base[filled][-1]) + 1
        self.silent_samples += len(filled) - heard
        starts = int((filled[:-1] & ~filled[1:]).sum())
        starts += bool(not filled[0] and not self._in_gap)
        self.gaps += starts
        self._in_gap = not filled[-1]
