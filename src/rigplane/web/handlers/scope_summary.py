"""Request parsing and collection for the numeric scope endpoint."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from rigplane.scope.hub import NativeScopeSubscription, ScopeHub
from rigplane.scope.models import NativeViewMode, ScopeSample, ScopeTarget
from rigplane.scope.summary import RENDER_DB_PER_PIXEL, summarize_scope_bins

from ..api_contract import ScopeSummaryPayload  # noqa: TID251


def _query_int(
    query: dict[str, list[str]], name: str, minimum: int, maximum: int
) -> int | None:
    values = query.get(name)
    if values is None:
        return None
    try:
        (raw,) = values
        value = int(raw, 10)
        if minimum <= value <= maximum:
            return value
    except ValueError:
        pass
    raise ValueError(f"{name} must be one integer from {minimum} to {maximum}")


@dataclass(frozen=True)
class ScopeSummaryQuery:
    receiver: int | None
    frames: int
    timeout_ms: int
    fresh_after: int

    @classmethod
    def parse(cls, query: dict[str, list[str]]) -> ScopeSummaryQuery:
        return cls(
            _query_int(query, "receiver", 0, 65534),
            _query_int(query, "frames", 1, 10) or 3,
            _query_int(query, "timeout_ms", 200, 5000) or 2000,
            _query_int(query, "fresh_after", 0, 2**53 - 1) or 0,
        )


async def collect_scope_summary(
    hub: ScopeHub, target: ScopeTarget, query: ScopeSummaryQuery
) -> ScopeSummaryPayload:
    loop = asyncio.get_running_loop()
    started_at = loop.time()
    frames: list[tuple[bytes, float]] = []
    latest: ScopeSample | None = None
    subscription: NativeScopeSubscription | None = None
    try:
        async with asyncio.timeout_at(started_at + query.timeout_ms / 1000):
            subscription = await hub.subscribe(target)
            while len(frames) < query.frames:
                sample: ScopeSample = await subscription.receive()
                if (
                    sample.marker <= query.fresh_after
                    or sample.received_at < started_at
                ):
                    continue
                frame = sample.frame
                if frame.out_of_range:
                    frames.clear()
                    latest = sample
                    break
                if not frame.pixels:
                    continue
                if latest is not None and (
                    frame.coverage != latest.frame.coverage
                    or frame.mode != latest.frame.mode
                    or frame.epoch != latest.frame.epoch
                    or len(frame.pixels) != len(frames[-1][0])
                ):
                    frames.clear()
                frames.append((frame.pixels, frame.db_per_pixel or RENDER_DB_PER_PIXEL))
                latest = sample
    except TimeoutError:
        if latest is None:
            raise
    finally:
        if subscription is not None:
            await subscription.close()

    assert latest is not None
    frame = latest.frame
    view = frame.coverage
    mode: NativeViewMode = (
        frame.mode or hub.capabilities(target.source_id).view_modes[0]
    )
    summary = summarize_scope_bins(frames, view, out_of_range=frame.out_of_range)
    return ScopeSummaryPayload(
        source_id=target.source_id,
        receiver=target.receiver,
        start_hz=view.start_hz,
        end_hz=view.end_hz,
        center_hz=(view.start_hz + view.end_hz) / 2,
        span_hz=view.end_hz - view.start_hz,
        mode=mode,
        frames=len(frames) or 1,
        age_ms=round((loop.time() - latest.received_at) * 1000),
        level_unit="relative",
        noise_floor=summary.noise_floor,
        signals_over_6db=summary.signals_over_6db,
        signals_over_12db=summary.signals_over_12db,
        peaks=[
            {
                "freq_hz": peak.freq_hz,
                "level_db_over_floor": peak.level_db_over_floor,
                "width_hz": peak.width_hz,
            }
            for peak in summary.peaks
        ],
        out_of_range=summary.out_of_range,
        marker=latest.marker,
    )


async def scope_summary_or_disconnect(
    hub: ScopeHub,
    target: ScopeTarget,
    query: ScopeSummaryQuery,
    reader: asyncio.StreamReader,
) -> ScopeSummaryPayload | None:
    """Watch the HTTP connection while its bodyless GET is waiting for frames."""
    collection = asyncio.create_task(collect_scope_summary(hub, target, query))
    disconnected = asyncio.create_task(reader.read(1))
    try:
        await asyncio.wait(
            (collection, disconnected), return_when=asyncio.FIRST_COMPLETED
        )
        if disconnected.done() and not disconnected.result():
            return None
        return await collection
    finally:
        disconnected.cancel()
        collection.cancel()
        await asyncio.gather(collection, disconnected, return_exceptions=True)
