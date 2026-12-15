"""Runtime measurement wire codec shared by the server and bench clients."""

from __future__ import annotations

import math
from typing import Any

from rigplane.scope.stats import (
    EnginePlan,
    EngineStats,
    ScopePipelineStats,
    SourceStats,
)
from .api_contract import (  # noqa: TID251
    RuntimeMeasurementsPayload,
    ScopePipelinePayload,
)


def encode_runtime_measurements(
    stats: ScopePipelineStats | None,
) -> RuntimeMeasurementsPayload:
    pipeline: ScopePipelinePayload | None = None
    if stats is not None:
        source, engine = stats.source, stats.engine
        pipeline = {
            "source": {
                "samples_per_second": source.samples_per_second,
                "read_gap_max_s": source.read_gap_max_s,
                "overflow_events": source.overflow_events,
                "time_to_first_sample_s": source.time_to_first_sample_s,
            }
            if source is not None
            else None,
            "engine": {
                "ring_fill": engine.ring_fill,
                "ring_capacity": engine.ring_capacity,
                "dropped_blocks": engine.dropped_blocks,
                "tick_p50_s": engine.tick_p50_s,
                "tick_p95_s": engine.tick_p95_s,
                "tick_max_s": engine.tick_max_s,
                "late_ticks": engine.late_ticks,
                "frames_rendered": engine.frames_rendered,
                "active_plans": [
                    {"path": plan.path, "fft_size": plan.fft_size}
                    for plan in engine.active_plans
                ],
            }
            if engine is not None
            else None,
            "event_loop_lag_max_s": stats.event_loop_lag_max_s,
        }
    return {"scopePipeline": pipeline}


def _record(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("runtime measurement must be an object")
    return value


def _duration(record: dict[str, Any], key: str) -> float | None:
    value = record[key]
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError(f"invalid runtime measurement: {key}")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"invalid runtime measurement: {key}") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"invalid runtime measurement: {key}")
    return number


def _count(record: dict[str, Any], key: str) -> int:
    value = record[key]
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"invalid runtime counter: {key}")
    return value


def decode_runtime_scope_pipeline(document: object) -> ScopePipelineStats | None:
    """Decode the additive field, accepting its absence on older servers."""
    value = _record(document).get("scopePipeline")
    if value is None:
        return None
    try:
        pipeline = _record(value)
        source = pipeline["source"]
        engine = pipeline["engine"]
        source_stats = None
        engine_stats = None
        if source is not None:
            source = _record(source)
            source_stats = SourceStats(
                samples_per_second=_duration(source, "samples_per_second"),
                read_gap_max_s=_duration(source, "read_gap_max_s"),
                overflow_events=_count(source, "overflow_events"),
                time_to_first_sample_s=_duration(source, "time_to_first_sample_s"),
            )
        if engine is not None:
            engine = _record(engine)
            plans = engine["active_plans"]
            if not isinstance(plans, list):
                raise ValueError("invalid runtime engine plans")
            decoded_plans = []
            for value in plans:
                plan = _record(value)
                if not isinstance(plan["path"], str):
                    raise ValueError("invalid runtime engine path")
                decoded_plans.append(EnginePlan(plan["path"], _count(plan, "fft_size")))
            engine_stats = EngineStats(
                ring_fill=_count(engine, "ring_fill"),
                ring_capacity=_count(engine, "ring_capacity"),
                dropped_blocks=_count(engine, "dropped_blocks"),
                tick_p50_s=_duration(engine, "tick_p50_s"),
                tick_p95_s=_duration(engine, "tick_p95_s"),
                tick_max_s=_duration(engine, "tick_max_s"),
                late_ticks=_count(engine, "late_ticks"),
                frames_rendered=_count(engine, "frames_rendered"),
                active_plans=tuple(decoded_plans),
            )
        return ScopePipelineStats(
            source=source_stats,
            engine=engine_stats,
            event_loop_lag_max_s=_duration(pipeline, "event_loop_lag_max_s"),
        )
    except KeyError as exc:
        raise ValueError(f"missing runtime measurement: {exc.args[0]}") from exc
