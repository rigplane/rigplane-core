"""Typed scope-source, subscription and v2 frame contracts."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar, Literal, Protocol, TypeAlias, runtime_checkable

SourceKind: TypeAlias = Literal["radio", "audio_fft", "iq_fft"]
Resolution: TypeAlias = Literal["fixed", "view"]
ViewMode: TypeAlias = Literal["center", "fixed", "free"]
NativeViewMode: TypeAlias = ViewMode | Literal["scroll-c", "scroll-f"]
RequestState: TypeAlias = Literal["pending", "settled"]
"""Whether the server still works on a subscription's request (MOR-4532)."""


def _number(value: object, name: str, minimum: float = 0) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < minimum
    ):
        raise ValueError(f"{name} must be a finite number >= {minimum}")


def _integer(value: object, name: str, maximum: int, minimum: int = 0) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer in [{minimum}, {maximum}]")


def _receiver(value: object) -> None:
    if value is not None:
        _integer(value, "receiver", 65534)


def _identity(value: object) -> None:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 255
        or not value.isascii()
        or any(ord(c) < 33 or ord(c) > 126 for c in value)
    ):
        raise ValueError(
            "source_id must contain 1..255 printable ASCII characters without spaces"
        )


@dataclass(frozen=True)
class ScopeDemand:
    subscribers: int
    active: int

    def __post_init__(self) -> None:
        if not 0 <= self.active <= self.subscribers:
            raise ValueError("scope demand requires 0 <= active <= subscribers")


@dataclass(frozen=True)
class View:
    start_hz: float
    end_hz: float

    def __post_init__(self) -> None:
        _number(self.start_hz, "start_hz")
        _number(self.end_hz, "end_hz")
        if self.end_hz <= self.start_hz:
            raise ValueError("end_hz must exceed start_hz")


@dataclass(frozen=True)
class Coverage(View):
    pass


def intersect_coverage(view: View, coverage: Coverage | None) -> Coverage | None:
    if coverage is None:
        return None
    start = max(view.start_hz, coverage.start_hz)
    end = min(view.end_hz, coverage.end_hz)
    return Coverage(start, end) if start < end else None


@dataclass(frozen=True)
class FollowView:
    follow: Literal["vfo"]
    span_hz: float

    def __post_init__(self) -> None:
        if self.follow != "vfo":
            raise ValueError("follow must be vfo")
        _number(self.span_hz, "span_hz")
        if self.span_hz == 0:
            raise ValueError("span_hz must be positive")


ViewRequest: TypeAlias = View | FollowView


@dataclass(frozen=True)
class RenderRequest:
    view: ViewRequest
    width: int

    def __post_init__(self) -> None:
        if not isinstance(self.view, (View, FollowView)):
            raise ValueError("view must be View or FollowView")
        _integer(self.width, "width", 65535, 1)


@dataclass(frozen=True)
class GrantedView:
    view: View
    coverage: Coverage | None

    def __post_init__(self) -> None:
        if not isinstance(self.view, View) or (
            self.coverage is not None and not isinstance(self.coverage, Coverage)
        ):
            raise ValueError("granted view and coverage must be typed geometry")


@dataclass(frozen=True)
class SourceCapabilities:
    receivers: tuple[int | None, ...]
    view_modes: tuple[ViewMode, ...]
    span_choices_hz: tuple[float, ...]
    native_width: int | None
    max_fps: float
    coverage_rule: str
    receiver_native_widths: tuple[tuple[int | None, int], ...] = ()
    resolution: Resolution = "fixed"
    min_span_hz: float | None = None
    max_span_hz: float | None = None
    native_fallback: bool = True

    def native_width_for(self, receiver: int | None) -> int | None:
        return dict(self.receiver_native_widths).get(receiver, self.native_width)

    def __post_init__(self) -> None:
        if self.resolution not in ("fixed", "view"):
            raise ValueError("invalid resolution")
        for span in (self.min_span_hz, self.max_span_hz):
            if span is not None:
                _number(span, "span")
                if span == 0:
                    raise ValueError("span must be positive")
        if (
            self.min_span_hz is not None
            and self.max_span_hz is not None
            and self.min_span_hz > self.max_span_hz
        ):
            raise ValueError("min_span_hz must not exceed max_span_hz")
        if not isinstance(self.receivers, tuple) or not self.receivers:
            raise ValueError("receivers must be a nonempty tuple")
        for receiver in self.receivers:
            _receiver(receiver)
        if (
            not isinstance(self.view_modes, tuple)
            or not self.view_modes
            or any(m not in ("center", "fixed", "free") for m in self.view_modes)
        ):
            raise ValueError("invalid view_modes")
        if not isinstance(self.span_choices_hz, tuple):
            raise ValueError("span_choices_hz must be a tuple")
        for span in self.span_choices_hz:
            _number(span, "span")
            if span == 0:
                raise ValueError("span must be positive")
        if self.native_width is not None:
            _integer(self.native_width, "native_width", 65535, 1)
        if not isinstance(self.receiver_native_widths, tuple):
            raise ValueError("receiver_native_widths must be a tuple")
        seen: set[int | None] = set()
        for entry in self.receiver_native_widths:
            if not isinstance(entry, tuple) or len(entry) != 2:
                raise ValueError("invalid receiver native width")
            receiver, width = entry
            _receiver(receiver)
            if receiver not in self.receivers or receiver in seen:
                raise ValueError("invalid receiver native width")
            _integer(width, "native_width", 65535, 1)
            seen.add(receiver)
        _number(self.max_fps, "max_fps")
        if (
            self.max_fps == 0
            or not isinstance(self.coverage_rule, str)
            or not self.coverage_rule
        ):
            raise ValueError("capabilities need positive max_fps and coverage_rule")


@dataclass(frozen=True)
class NativeFrame:
    receiver: int | None
    coverage: Coverage
    pixels: bytes | None
    out_of_range: bool = False
    epoch: int = 0
    native_width: int | None = None
    mode: NativeViewMode | None = None
    db_per_pixel: float | None = None
    db_floor: float = 0.0
    device_id: str | None = None
    level_max: int | None = None
    audio_axis: ScopeAudioAxis | None = None

    def __post_init__(self) -> None:
        if self.audio_axis is not None and not isinstance(
            self.audio_axis, ScopeAudioAxis
        ):
            raise ValueError("audio_axis must be ScopeAudioAxis")
        if self.level_max is not None:
            _integer(self.level_max, "level_max", 255)
        if self.device_id is not None:
            _identity(self.device_id)
        _receiver(self.receiver)
        if not isinstance(self.coverage, Coverage) or (
            self.pixels is not None and not isinstance(self.pixels, bytes)
        ):
            raise ValueError("native frame needs Coverage and bytes or None")
        if type(self.out_of_range) is not bool:
            raise ValueError("out_of_range must be bool")
        _integer(self.epoch, "epoch", 2**32 - 1)
        if self.native_width is not None:
            _integer(self.native_width, "native_width", 65535, 1)
        if self.db_per_pixel is not None:
            _number(self.db_per_pixel, "db_per_pixel")
            if self.db_per_pixel == 0:
                raise ValueError("db_per_pixel must be positive")
        _number(self.db_floor, "db_floor", -math.inf)


@dataclass(frozen=True)
class RenderedFrame:
    """A view render. A pixel-free frame may carry the native capture bounds."""

    request: RenderRequest
    view: View
    frame: NativeFrame

    def __post_init__(self) -> None:
        if (
            not isinstance(self.request, RenderRequest)
            or not isinstance(self.view, View)
            or not isinstance(self.frame, NativeFrame)
        ):
            raise ValueError("rendered frame needs a typed request, view and frame")
        if self.frame.pixels is None:
            return
        if not (
            self.view.start_hz
            <= self.frame.coverage.start_hz
            < self.frame.coverage.end_hz
            <= self.view.end_hz
        ):
            raise ValueError("rendered coverage must be inside view")
        if len(self.frame.pixels) != self.request.width:
            raise ValueError("rendered pixels must match requested width")

    @property
    def coverage(self) -> Coverage | None:
        """The covered part of the view, or None when the capture misses it."""
        if self.frame.pixels is not None:
            return self.frame.coverage
        return intersect_coverage(self.view, self.frame.coverage)


@runtime_checkable
class ViewRenderingSource(Protocol):
    """Optional plugin interface for rendering each demanded view."""

    def set_renders(self, requests: tuple[RenderRequest, ...]) -> None: ...
    def on_render(self, cb: Callable[[RenderedFrame], None]) -> Callable[[], None]: ...


@dataclass(frozen=True)
class ScopeSample:
    """A native frame and its receipt cursor in the hub."""

    frame: NativeFrame
    marker: int
    received_at: float


@dataclass(frozen=True)
class ScopeTarget:
    source_id: str
    receiver: int | None

    def __post_init__(self) -> None:
        _identity(self.source_id)
        _receiver(self.receiver)


@dataclass(frozen=True)
class Subscription:
    source_id: str
    receiver: int | None
    view: ViewRequest
    width: int
    max_fps: float
    # MOR-4532: the client's own number for this request, scoped to its
    # connection. The server only echoes and orders it, never interprets it.
    request_seq: int | None = None
    features: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.features, tuple) or any(
            not isinstance(feature, str) for feature in self.features
        ):
            raise ValueError("features must be a tuple of strings")
        _identity(self.source_id)
        _receiver(self.receiver)
        if not isinstance(self.view, (View, FollowView)):
            raise ValueError("view must be View or FollowView")
        _integer(self.width, "width", 65535, 1)
        _number(self.max_fps, "max_fps")
        if self.request_seq is not None:
            _integer(self.request_seq, "request_seq", 2**53 - 1)


@dataclass(frozen=True)
class GrantedSubscription:
    source_id: str
    receiver: int | None
    view: View
    coverage: Coverage | None
    width: int
    max_fps: float
    # MOR-4532: the highest request this grant accounts for (the server may
    # fold fast requests) and whether it is settled. Both or neither.
    request_seq: int | None = None
    request_state: RequestState | None = None

    def __post_init__(self) -> None:
        Subscription(
            self.source_id,
            self.receiver,
            self.view,
            self.width,
            self.max_fps,
            self.request_seq,
        )
        GrantedView(self.view, self.coverage)
        if (self.request_seq is None) != (self.request_state is None) or (
            self.request_state not in (None, "pending", "settled")
        ):
            raise ValueError("request_seq and request_state come together")


@dataclass(frozen=True)
class ScopeLevels:
    LEVEL_MAX_MIN: ClassVar[int] = 0
    LEVEL_MAX_MAX: ClassVar[int] = 255
    DB_PER_STEP_MIN_EXCLUSIVE: ClassVar[float] = 0.0
    FINITE_FIELDS: ClassVar[tuple[str, ...]] = ("db_floor", "db_per_step")

    level_max: int
    db_floor: float
    db_per_step: float

    def __post_init__(self) -> None:
        _integer(self.level_max, "level_max", self.LEVEL_MAX_MAX, self.LEVEL_MAX_MIN)
        for field in self.FINITE_FIELDS:
            _number(getattr(self, field), field, -math.inf)
        if self.db_per_step <= self.DB_PER_STEP_MIN_EXCLUSIVE:
            raise ValueError("db_per_step must be positive")


@dataclass(frozen=True)
class ScopeAudioAxis:
    """An `audio_fft` frame's own audio axis (extension TLV 0x02, MOR-5865).

    `carrier_hz` is the RF of audio 0 Hz and `lower` says the audio axis runs
    towards lower RF, both as they were when the frame's bins were produced:
    a browser projects a late frame with the axis it was made with, whatever
    the control state says when it arrives.
    """

    carrier_hz: float
    lower: bool

    def __post_init__(self) -> None:
        _number(self.carrier_hz, "carrier_hz")
        if type(self.lower) is not bool:
            raise ValueError("lower must be bool")


@dataclass(frozen=True)
class ScopeWireFrame:
    source: SourceKind
    source_id: str
    receiver: int | None
    view_start_hz: float
    view_end_hz: float
    coverage_start_hz: float
    coverage_end_hz: float
    width: int
    pixels: bytes | None
    out_of_range: bool
    epoch: int
    seq: int
    sent_at_ms: int | None
    device_id: str | None = None
    levels: ScopeLevels | None = None
    audio_axis: ScopeAudioAxis | None = None

    def __post_init__(self) -> None:
        if self.levels is not None and not isinstance(self.levels, ScopeLevels):
            raise ValueError("levels must be ScopeLevels")
        if self.audio_axis is not None and not isinstance(
            self.audio_axis, ScopeAudioAxis
        ):
            raise ValueError("audio_axis must be ScopeAudioAxis")
        if self.device_id is not None:
            _identity(self.device_id)
        if self.source not in ("radio", "audio_fft", "iq_fft"):
            raise ValueError("invalid source")
        _identity(self.source_id)
        _receiver(self.receiver)
        View(self.view_start_hz, self.view_end_hz)
        _number(self.coverage_start_hz, "coverage_start_hz")
        _number(self.coverage_end_hz, "coverage_end_hz")
        if (
            not self.view_start_hz
            <= self.coverage_start_hz
            <= self.coverage_end_hz
            <= self.view_end_hz
        ):
            raise ValueError(
                "coverage must be inside view (equal edges mean no coverage)"
            )
        _integer(self.width, "width", 65535, 1)
        if self.pixels is not None and (
            not isinstance(self.pixels, bytes) or len(self.pixels) != self.width
        ):
            raise ValueError("pixels must be None or exactly width bytes")
        if type(self.out_of_range) is not bool:
            raise ValueError("out_of_range must be bool")
        _integer(self.epoch, "epoch", 2**32 - 1)
        _integer(self.seq, "seq", 2**32 - 1)
        if self.sent_at_ms is not None:
            _integer(self.sent_at_ms, "sent_at_ms", 2**53 - 1)


class ScopeSourcePlugin(Protocol):
    @property
    def kind(self) -> SourceKind: ...

    def capabilities(self) -> SourceCapabilities: ...
    def resolve_view(self, view: ViewRequest, receiver: int | None = None) -> View: ...
    def resolve_follow(
        self, view: FollowView, native: Coverage, receiver: int | None = None
    ) -> View:
        """Granted view for a follow request against live native coverage.

        Each source defines what following means when the streamed
        native coverage and the requested width disagree: a source
        that drives its own coverage from the request (the radio, via
        scope writes) adopts the native coverage, while a source with
        a fixed native passband (FFT) keeps the requested crop.
        """

    def coverage_for(
        self, view: ViewRequest, receiver: int | None = None
    ) -> Coverage | None: ...
    async def set_view(
        self,
        view: ViewRequest,
        receiver: int | None = None,
        *,
        apply_width: bool = True,
    ) -> GrantedView:
        """Act on a view request; ``apply_width=False`` (MOR-4532) means a
        follow width is context only and must cause no width write."""
        ...

    def view_settled(self, receiver: int | None = None) -> bool:
        """Whether the source finished acting on the last view request.

        MOR-4532: the hub asks after ``set_view`` and on every frame while a
        grant's request is pending. A source that never writes to a radio
        is settled once ``set_view`` returns.
        """
        ...

    async def start(self) -> None: ...
    async def stop(self, *, release: bool = True) -> None: ...
    def on_frame(
        self, callback: Callable[[NativeFrame], None]
    ) -> Callable[[], None]: ...


@runtime_checkable
class ResumableScopeSource(Protocol):
    async def resume_view(self, view: ViewRequest, receiver: int | None = None) -> None:
        """Re-apply a remembered span for a returning web follow
        subscription; a source with nothing remembered does nothing."""
        ...
