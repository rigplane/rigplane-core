"""Demand-owned audio FFT with RF passband geometry."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal, Protocol

import numpy as np

from rigplane.audio.fft_scope import AudioFftScope
from rigplane.audio.zoom_fft import AudioZoomFft
from rigplane.scope import ScopeFrame
from rigplane.scope.levels import DEFAULT_PIXEL_MAX
from rigplane.scope.models import (
    Coverage,
    FollowView,
    GrantedView,
    NativeFrame,
    RenderRequest,
    RenderedFrame,
    ScopeAudioAxis,
    SourceCapabilities,
    View,
    ViewRequest,
    intersect_coverage,
)


@dataclass(frozen=True)
class AudioPassband:
    tuned_hz: float
    low_offset_hz: float
    high_offset_hz: float
    sideband: Literal["upper", "lower", "both"]
    carrier_offset_hz: float = 0
    # PCM Hz; None explicitly means that usable filter edges are unknown.
    usable_audio_hz: tuple[float, float] | None = None

    def __post_init__(self) -> None:
        Coverage(
            self.tuned_hz + self.low_offset_hz, self.tuned_hz + self.high_offset_hz
        )
        if self.sideband not in ("upper", "lower", "both") or not math.isfinite(
            self.carrier_offset_hz
        ):
            raise ValueError("invalid audio passband mapping")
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
        self._render_callbacks: list[Callable[[RenderedFrame], None]] = []
        self._renders: tuple[RenderRequest, ...] = ()
        self._active = False
        self._frame_facts: AudioPassband | None = None
        self._native_width: int | None = None
        self._zoom: AudioZoomFft | None = None
        self._zoom_input_samples = 0
        self.producer = self._make_producer()

    def _make_producer(self, facts: AudioPassband | None = None) -> AudioFftScope:
        # Windows start one frame interval of audio apart, so a window longer
        # than that overlaps and the source keeps its frame rate (MOR-4604).
        producer = AudioFftScope(
            fft_size=self._fft_size,
            sample_rate=self._sample_rate,
            fps=self._fps,
            hop_size=self._sample_rate // self._fps,
        )
        if facts is not None:
            lo = facts.low_offset_hz - facts.carrier_offset_hz
            hi = facts.high_offset_hz - facts.carrier_offset_hz
            if facts.sideband == "lower":
                lo, hi = -hi, -lo
            elif facts.sideband == "both":
                lo, hi = max(0.0, lo, -hi), max(abs(lo), abs(hi))
            producer.set_inband_range_hz((lo, hi))
        return producer

    def capabilities(self) -> SourceCapabilities:
        facts = self._frame_facts
        if facts is None:
            try:
                facts = self._facts()
            except ValueError:
                facts = None
        zoom = facts is not None and facts.usable_audio_hz is not None
        return SourceCapabilities(
            (None,),
            ("free",),
            (),
            self._native_width,
            self._fps,
            "tuned frequency + receiver passband",
            resolution="view" if zoom else "fixed",
            native_fallback=not zoom,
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
            # MOR-5865: a follow view is centred on the passband itself.
            # Nothing centres it on the profile's RTTY tones: they are
            # documented defaults, not observed settings.
            # MOR-5900: centred only while the passband fits the span. A
            # one-sided passband wider than the span (a full-range USB/LSB
            # sideband is 24 kHz) keeps the span on its audio-zero end: the
            # start of an upper and the end of a lower sideband. Centred, a
            # 5 kHz crop showed audio 9.5..14.5 kHz and none of the voice
            # band. A passband that fits and two-sided audio keep the
            # centre; without native coverage the view stays on the dial.
            facts = self._facts()
            passband = self._coverage(facts)
            if passband is None:
                center = facts.tuned_hz
            elif (
                facts.sideband != "both"
                and passband.end_hz - passband.start_hz > view.span_hz
            ):
                start = (
                    passband.start_hz
                    if facts.sideband == "upper"
                    else passband.end_hz - view.span_hz
                )
                return View(start, start + view.span_hz)
            else:
                center = (passband.start_hz + passband.end_hz) / 2
            return View(center - view.span_hz / 2, center + view.span_hz / 2)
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
        self.producer = self._make_producer(self._frame_facts)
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
        self._zoom = None
        self._frame_facts = None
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

    def set_renders(self, requests: tuple[RenderRequest, ...]) -> None:
        self._renders = requests

    def on_render(self, cb: Callable[[RenderedFrame], None]) -> Callable[[], None]:
        self._render_callbacks.append(cb)

        def unsubscribe() -> None:
            if cb in self._render_callbacks:
                self._render_callbacks.remove(cb)

        return unsubscribe

    @staticmethod
    def _native_frame(
        coverage: Coverage,
        pixels: bytes,
        db_per_pixel: float | None,
        db_floor: float,
        audio_axis: ScopeAudioAxis,
    ) -> NativeFrame:
        return NativeFrame(
            None,
            coverage,
            pixels,
            native_width=len(pixels),
            mode="free",
            db_per_pixel=db_per_pixel,
            db_floor=db_floor,
            level_max=DEFAULT_PIXEL_MAX,
            audio_axis=audio_axis,
        )

    def _render_spectrum(
        self, native: NativeFrame, frequencies: object, db: object
    ) -> None:
        """Interpolate centres, retaining measured peaks in each column."""
        assert native.db_per_pixel is not None
        x = np.asarray(frequencies, dtype=np.float64)
        y = np.maximum(np.asarray(db, dtype=np.float64), -280.0)
        for request in self._renders:
            view = (
                self.resolve_follow(request.view, native.coverage)
                if isinstance(request.view, FollowView)
                else request.view
            )
            coverage = intersect_coverage(view, native.coverage)
            if coverage is None:
                frame = replace(native, pixels=None)
            else:
                edges = np.linspace(view.start_hz, view.end_hz, request.width + 1)
                centers = (edges[:-1] + edges[1:]) / 2
                values = np.interp(centers, x, y)
                # Include each measured point in its column, including a peak
                # that falls between the centre interpolation samples.
                indices: np.ndarray = (
                    np.asarray(np.searchsorted(edges, x, side="right")) - 1
                )
                valid = (
                    (indices >= 0)
                    & (indices < request.width)
                    & (x >= coverage.start_hz)
                    & (x <= coverage.end_hz)
                )
                counts = np.bincount(indices[valid], minlength=request.width)
                peaks = np.full(request.width, -np.inf)
                np.maximum.at(peaks, indices[valid], y[valid])
                values = np.where(counts > 1, np.maximum(values, peaks), values)
                pixels = np.clip(
                    (values - native.db_floor) / native.db_per_pixel,
                    0,
                    DEFAULT_PIXEL_MAX,
                ).astype(np.uint8)
                pixels[
                    (edges[1:] <= coverage.start_hz) | (edges[:-1] >= coverage.end_hz)
                ] = 0
                frame = replace(native, coverage=coverage, pixels=pixels.tobytes())
            rendered = RenderedFrame(request, view, frame)
            for callback in tuple(self._render_callbacks):
                callback(rendered)

    def _feed(self, pcm: bytes) -> None:
        if self._active:
            try:
                facts = self._facts()
            except ValueError:
                if self._frame_facts is not None:
                    self.producer.stop()
                    self._frame_facts = None
                    self._zoom = None
                return
            if facts != self._frame_facts:
                self._native_width = None
                self.producer.stop()
                self.producer = self._make_producer(facts)
                self.producer.on_frame(self._emit)
                self._zoom = None
                if facts.usable_audio_hz is not None:
                    lo, hi = facts.usable_audio_hz
                    margin = (hi - lo) / 8
                    lo, hi = max(0.0, lo), min(self._sample_rate / 2, hi)
                    if lo < hi:
                        self._zoom_input_samples = 0
                        self._zoom = AudioZoomFft(
                            self._sample_rate,
                            max(0.0, lo - margin),
                            min(self._sample_rate / 2, hi + margin),
                            lo,
                            hi,
                            fps=self._fps,
                        )
            self._frame_facts = facts
            if self._zoom is not None:
                samples = np.frombuffer(pcm, dtype="<i2")
                self._zoom_input_samples += samples.size
                # All spectra from one chunk share its end time in input
                # sample time, as windows in one legacy feed share one clock.
                chunk_time = self._zoom_input_samples / self._sample_rate
                for spectrum in self._zoom.feed(samples):
                    db = np.maximum(spectrum.db, -280.0)
                    mapped = self.producer.emit_zoom(db, spectrum.inband_db, chunk_time)
                    if mapped is None:
                        continue
                    pixels = np.frombuffer(mapped.pixels, dtype=np.uint8)
                    frequencies = spectrum.frequencies_hz
                    if len(frequencies) < 2:
                        continue
                    sign = -1 if facts.sideband == "lower" else 1
                    if sign < 0:
                        pixels = pixels[::-1]
                        frequencies = frequencies[::-1]
                    coverage = self._coverage(facts)
                    if coverage is None:
                        continue
                    self._native_width = len(pixels)
                    native = self._native_frame(
                        coverage,
                        pixels.tobytes(),
                        mapped.db_per_pixel,
                        mapped.db_floor,
                        ScopeAudioAxis(
                            facts.tuned_hz + facts.carrier_offset_hz, sign < 0
                        ),
                    )
                    for callback in tuple(self._callbacks):
                        callback(native)
                    self._render_spectrum(
                        native,
                        facts.tuned_hz + facts.carrier_offset_hz + sign * frequencies,
                        db[::-1] if sign < 0 else db,
                    )
                return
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
        coverage = Coverage(
            facts.tuned_hz + facts.carrier_offset_hz + sign * selected[0] * step,
            facts.tuned_hz + facts.carrier_offset_hz + sign * selected[-1] * step,
        )
        native_width = len(selected)
        self._native_width = native_width
        # MOR-5865: the axis these bins were produced with rides the frame.
        native = self._native_frame(
            coverage,
            bytes(positive[i] for i in selected),
            frame.db_per_pixel,
            frame.db_floor,
            ScopeAudioAxis(
                facts.tuned_hz + facts.carrier_offset_hz, facts.sideband == "lower"
            ),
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
        native = self._native_frame(
            Coverage(facts.tuned_hz + low, facts.tuned_hz + high),
            bytes(selected),
            frame.db_per_pixel,
            frame.db_floor,
            ScopeAudioAxis(facts.tuned_hz, False),
        )
        for callback in tuple(self._callbacks):
            callback(native)
