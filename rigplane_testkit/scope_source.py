"""Deterministic scope producer for view-rendering contract tests."""

from collections.abc import Callable

from rigplane.scope.models import (
    Coverage,
    FollowView,
    GrantedView,
    NativeFrame,
    RenderedFrame,
    RenderRequest,
    Resolution,
    SourceCapabilities,
    SourceKind,
    View,
    ViewRequest,
    intersect_coverage,
)


class FakeViewRenderingSource:
    kind: SourceKind = "iq_fft"
    coverage = Coverage(0, 1000)

    def __init__(self, resolution: Resolution = "view") -> None:
        self.resolution = resolution
        self.requests: list[tuple[RenderRequest, ...]] = []
        self.fail_renders = False
        self.native_callbacks: list[Callable[[NativeFrame], None]] = []
        self.render_callbacks: list[Callable[[RenderedFrame], None]] = []

    def capabilities(self) -> SourceCapabilities:
        return SourceCapabilities(
            (None,),
            ("free",),
            (),
            4,
            30,
            "native",
            resolution=self.resolution,
            min_span_hz=10,
            max_span_hz=1000,
        )

    def resolve_view(self, view: ViewRequest, receiver: int | None = None) -> View:
        return View(200, 200 + view.span_hz) if isinstance(view, FollowView) else view

    def resolve_follow(
        self, view: FollowView, native: Coverage, receiver: int | None = None
    ) -> View:
        return self.resolve_view(view, receiver)

    def coverage_for(self, view: ViewRequest, receiver: int | None = None) -> Coverage:
        return self.coverage

    async def set_view(
        self,
        view: ViewRequest,
        receiver: int | None = None,
        *,
        apply_width: bool = True,
        resume: bool = False,
    ) -> GrantedView:
        return GrantedView(self.resolve_view(view, receiver), self.coverage)

    def view_settled(self, receiver: int | None = None) -> bool:
        return True

    async def start(self) -> None:
        pass

    async def stop(self, *, release: bool = True) -> None:
        pass

    def on_frame(self, callback: Callable[[NativeFrame], None]) -> Callable[[], None]:
        self.native_callbacks.append(callback)
        return lambda: self.native_callbacks.remove(callback)

    def on_render(self, cb: Callable[[RenderedFrame], None]) -> Callable[[], None]:
        self.render_callbacks.append(cb)
        return lambda: self.render_callbacks.remove(cb)

    def set_renders(self, requests: tuple[RenderRequest, ...]) -> None:
        if self.fail_renders:
            raise RuntimeError("render plans unavailable")
        self.requests.append(requests)

    def emit_native(self, width: int = 4) -> None:
        frame = NativeFrame(None, self.coverage, bytes([7]) * width, native_width=width)
        for callback in tuple(self.native_callbacks):
            callback(frame)

    def render(self, request: RenderRequest) -> RenderedFrame:
        resolved = self.resolve_view(request.view)
        view = View(resolved.start_hz + 1, resolved.end_hz + 1)
        coverage = intersect_coverage(view, self.coverage)
        pixels = (
            bytes((int(view.start_hz) + i) % 128 for i in range(request.width))
            if coverage is not None
            else None
        )
        frame = NativeFrame(
            None,
            coverage or self.coverage,
            pixels,
            db_per_pixel=0.5,
            db_floor=-100,
            level_max=128,
        )
        rendered = RenderedFrame(request, view, frame)
        for callback in tuple(self.render_callbacks):
            callback(rendered)
        return rendered
