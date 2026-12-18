"""Demand-owned audio FFT with RF passband geometry."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from rigplane.audio.fft_scope import AudioFftScope
from rigplane.scope import ScopeFrame
from rigplane.scope.levels import DEFAULT_PIXEL_MAX
from rigplane.scope.models import (
    Coverage,
    FollowView,
    GrantedView,
    NativeFrame,
    SourceCapabilities,
    View,
    ViewRequest,
)


@dataclass(frozen=True)
class AudioPassband:
    tuned_hz: float
    low_offset_hz: float
    high_offset_hz: float
    sideband: Literal["upper", "lower", "both"]
    carrier_offset_hz: float = 0
    # MOR-5865: the dial-relative RF a follow view is centred on while the
    # frame carries more audio than the window the browser zooms to (the
    # profile's RTTY tones). `None` centres it on the frame's own coverage.
    follow_offset_hz: float | None = None

    def __post_init__(self) -> None:
        Coverage(
            self.tuned_hz + self.low_offset_hz, self.tuned_hz + self.high_offset_hz
        )
        if self.sideband not in ("upper", "lower", "both") or not math.isfinite(
            self.carrier_offset_hz
        ):
            raise ValueError("invalid audio passband mapping")
        if self.follow_offset_hz is not None and not math.isfinite(
            self.follow_offset_hz
        ):
            raise ValueError("invalid audio passband follow anchor")
        if self.sideband == "both" and self.carrier_offset_hz != 0:
            raise ValueError("invalid audio passband mapping")


class PcmTap(Protocol):
    async def acquire(self, callback: Callable[[bytes], None]) -> None: ...
    async def release(self) -> None: ...


class AudioFftSource:
    kind: Literal["audio_fft"] = "audio_fft"

    def __init__(
        self,
        tap: PcmTap,
        facts: Callable[[], AudioPassband],
        *,
        fft_size: int = 4096,
        sample_rate: int = 48000,
        fps: int = 20,
    ) -> None:
        self._tap = tap
        self._facts = facts
        self._fft_size = fft_size
        self._sample_rate = sample_rate
        self._fps = fps
        self._callbacks: list[Callable[[NativeFrame], None]] = []
        self._active = False
        self._frame_facts: AudioPassband | None = None
        self._native_width: int | None = None
        self.producer = self._make_producer()

    def _make_producer(self) -> AudioFftScope:
        # Windows start one frame interval of audio apart, so a window longer
        # than that overlaps and the source keeps its frame rate (MOR-4604).
        return AudioFftScope(
            fft_size=self._fft_size,
            sample_rate=self._sample_rate,
            fps=self._fps,
            hop_size=self._sample_rate // self._fps,
        )

    def capabilities(self) -> SourceCapabilities:
        return SourceCapabilities(
            (None,),
            ("free",),
            (),
            self._native_width,
            self._fps,
            "tuned frequency + receiver passband",
        )

    def resolve_view(self, view: ViewRequest, receiver: int | None = None) -> View:
        if receiver is not None:
            raise ValueError("audio FFT has no receiver selector")
        if isinstance(view, FollowView):
            # MOR-4604: an audio follow view is anchored on the receiver
            # passband (its Nyquist-bounded RF coverage), not on the dial:
            # the source has no bins outside it, so a passband-sized span
            # keeps every granted pixel on real audio while the server, not
            # the client, moves the window with every retune, mode or shift.
            facts = self._facts()
            passband = self._coverage(facts)
            if facts.follow_offset_hz is None:
                center = (
                    (passband.start_hz + passband.end_hz) / 2
                    if passband is not None
                    else facts.tuned_hz
                )
                return View(center - view.span_hz / 2, center + view.span_hz / 2)
            # MOR-5865: the view centres on the follow anchor (the profile's
            # RTTY tones) and stays inside the coverage, so every granted
            # column is still real audio; a span as wide as the coverage is
            # the coverage itself.
            if passband is not None and view.span_hz >= (
                passband.end_hz - passband.start_hz
            ):
                return View(passband.start_hz, passband.end_hz)
            view_start = facts.tuned_hz + facts.follow_offset_hz - view.span_hz / 2
            if passband is not None:
                view_start = min(
                    max(view_start, passband.start_hz),
                    passband.end_hz - view.span_hz,
                )
            return View(view_start, view_start + view.span_hz)
        return view

    def resolve_follow(
        self, view: FollowView, native: Coverage, receiver: int | None = None
    ) -> View:
        """Granted view for a follow request: the requested crop.

        MOR-4385: the audio passband is fixed — following never moves
        it — so the grant keeps the requested width even when the
        native coverage is wider; the granted coverage carries the
        truthful native coverage (MOR-4392 gate round 1), while the
        binary frame's coverage stays the in-view intersection.
        """
        return self.resolve_view(view, receiver)

    def coverage_for(
        self, view: ViewRequest, receiver: int | None = None
    ) -> Coverage | None:
        self.resolve_view(view, receiver)
        return self._coverage(self._facts())

    def _coverage(self, facts: AudioPassband) -> Coverage | None:
        """The passband's RF coverage within the PCM Nyquist range."""
        if facts.sideband == "both":
            low = max(facts.low_offset_hz, -self._sample_rate / 2)
            high = min(facts.high_offset_hz, self._sample_rate / 2)
            return (
                Coverage(facts.tuned_hz + low, facts.tuned_hz + high)
                if low < high
                else None
            )
        sign = 1 if facts.sideband == "upper" else -1
        a = facts.carrier_offset_hz
        b = a + sign * self._sample_rate / 2
        lo = max(facts.low_offset_hz, min(a, b))
        hi = min(facts.high_offset_hz, max(a, b))
        return Coverage(facts.tuned_hz + lo, facts.tuned_hz + hi) if lo < hi else None

    async def set_view(
        self,
        view: ViewRequest,
        receiver: int | None = None,
        *,
        apply_width: bool = True,
    ) -> GrantedView:
        # The FFT crop writes nothing, so apply_width changes nothing here.
        resolved = self.resolve_view(view, receiver)
        return GrantedView(resolved, self.coverage_for(resolved, receiver))

    def view_settled(self, receiver: int | None = None) -> bool:
        # No radio write: the view is settled once set_view returns.
        return True

    async def start(self) -> None:
        if self._active:
            return
        self._native_width = None
        self.producer = self._make_producer()
        self.producer.on_frame(self._emit)
        self._active = True
        try:
            await self._tap.acquire(self._feed)
        except BaseException:
            await self.stop()
            raise

    async def stop(self, *, release: bool = True) -> None:
        if not self._active:
            return
        self._active = False
        try:
            self.producer.on_frame(None)
        finally:
            try:
                self.producer.stop()
            finally:
                await self._tap.release()

    def on_frame(self, callback: Callable[[NativeFrame], None]) -> Callable[[], None]:
        self._callbacks.append(callback)

        def unsubscribe() -> None:
            if callback in self._callbacks:
                self._callbacks.remove(callback)

        return unsubscribe

    def _feed(self, pcm: bytes) -> None:
        if self._active:
            try:
                facts = self._facts()
            except ValueError:
                if self._frame_facts is not None:
                    self.producer.stop()
                    self._frame_facts = None
                return
            if facts != self._frame_facts:
                self._native_width = None
                self.producer.stop()
                self.producer = self._make_producer()
                self.producer.on_frame(self._emit)
            self._frame_facts = facts
            self.producer.set_center_freq(int(self._frame_facts.tuned_hz))
            self.producer.feed_audio(pcm)

    def _emit(self, frame: ScopeFrame) -> None:
        if not self._active:
            return
        facts = self._frame_facts
        if facts is None:
            return
        if facts.sideband == "both":
            self._emit_symmetric(frame, facts)
            return
        positive = frame.pixels[len(frame.pixels) // 2 :]
        sign = 1 if facts.sideband == "upper" else -1
        step = self._sample_rate / self._fft_size
        # AudioFftScope emits a symmetric rFFT; only its positive half is independent.
        selected = [
            i
            for i in range(len(positive))
            if facts.low_offset_hz
            <= facts.carrier_offset_hz + sign * i * step
            <= facts.high_offset_hz
        ]
        if len(selected) < 2:
            return
        if sign < 0:
            selected.reverse()
        start = facts.tuned_hz + facts.carrier_offset_hz + sign * selected[0] * step
        end = facts.tuned_hz + facts.carrier_offset_hz + sign * selected[-1] * step
        native_width = len(selected)
        self._native_width = native_width
        native = NativeFrame(
            None,
            Coverage(start, end),
            bytes(positive[i] for i in selected),
            native_width=native_width,
            mode="free",
            db_per_pixel=frame.db_per_pixel,
            db_floor=frame.db_floor,
            level_max=DEFAULT_PIXEL_MAX,
        )
        for callback in tuple(self._callbacks):
            callback(native)

    def _emit_symmetric(self, frame: ScopeFrame, facts: AudioPassband) -> None:
        """Emit the observed passband crop within the PCM Nyquist range.

        Ambiguous mode polarity remains MOR-4288; a passband spanning the
        VFO retains both FFT sides.
        """
        full = frame.pixels
        center = len(full) // 2
        step = self._sample_rate / self._fft_size
        low = max(facts.low_offset_hz, -self._sample_rate / 2)
        high = min(facts.high_offset_hz, self._sample_rate / 2)
        if low >= high:
            return
        lo = max(0, center + math.ceil(low / step))
        hi = min(len(full), center + math.floor(high / step) + 1)
        selected = full[lo:hi]
        if len(selected) < 2:
            return
        native_width = len(selected)
        self._native_width = native_width
        native = NativeFrame(
            None,
            Coverage(
                facts.tuned_hz + low,
                facts.tuned_hz + high,
            ),
            bytes(selected),
            native_width=native_width,
            mode="free",
            db_per_pixel=frame.db_per_pixel,
            db_floor=frame.db_floor,
            level_max=DEFAULT_PIXEL_MAX,
        )
        for callback in tuple(self._callbacks):
            callback(native)
