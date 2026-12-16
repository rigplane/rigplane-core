from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from rigplane.sdr.fake import FakeIqSource, PacedFakeIqSource
from rigplane.sdr.iq_scope import IqFftScope
from rigplane.sdr.protocol import IqSource, IqSourceStats, IqStartupTiming
from rigplane.sdr.scope_source import IqFftSource
from rigplane.sdr.types import IqSourceFacts
from rigplane.testing.timing import VirtualClock, await_until, wait_until


def test_feed_does_not_wait_for_dsp() -> None:
    clock = VirtualClock()
    source = PacedFakeIqSource(
        center_freq_hz=10_000_000,
        sample_rate_hz=10_000_000,
        block_size=10_000,
        buffer_blocks=4,
        clock=clock,
        background=False,
    )
    scope = IqFftScope(start_worker=False)
    entered, release, fed = threading.Event(), threading.Event(), threading.Event()

    def blocked_frame(_frame: object) -> None:
        entered.set()
        wait_until(release.is_set)

    scope.on_frame(blocked_frame)
    source.on_block(scope.feed)
    source.open()
    clock.advance(0.0011)
    source.pump_due()
    tick = threading.Thread(target=scope.process_pending)
    tick.start()
    try:
        wait_until(entered.is_set)

        def read_during_tick() -> None:
            for _ in range(10):
                clock.advance(0.001)
                assert source.pump_due() == 1
            fed.set()

        reader = threading.Thread(target=read_during_tick)
        reader.start()
        try:
            wait_until(
                fed.is_set, description="feed finishes while the DSP tick is blocked"
            )
            assert not any(block.overflow for block in scope._queue)
        finally:
            release.set()
            wait_until(lambda: not reader.is_alive())
            reader.join()
    finally:
        release.set()
        wait_until(lambda: not tick.is_alive())
        tick.join()
        source.close()
        scope.close()


def test_paced_ring_reports_loss_only_when_reader_is_late() -> None:
    clock = VirtualClock()
    source = PacedFakeIqSource(
        sample_rate_hz=10_000_000,
        block_size=10_000,
        buffer_blocks=4,
        clock=clock,
        background=False,
    )
    blocks = []
    source.on_block(blocks.append)
    source.open()
    clock.advance(0.0000001)
    for _ in range(10):
        clock.advance(0.001)
        assert source.pump_due() == 1
    assert not any(block.overflow for block in blocks)
    clock.advance(0.010)
    assert source.pump_due() == 4
    assert blocks[-4].overflow
    assert not any(block.overflow for block in blocks[-3:])
    source.close()


@pytest.mark.asyncio
async def test_stop_yields_loop_while_provider_close_is_pending(virtual_clock) -> None:
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    class BlockingClose(FakeIqSource):
        def close(self) -> None:
            loop.call_soon_threadsafe(entered.set)
            wait_until(release.is_set)
            super().close()

    source = IqFftSource(BlockingClose(), start_worker=False)
    await source.start()
    task = asyncio.create_task(source.stop())
    try:
        await await_until(entered.is_set)
        assert not task.done()
    finally:
        release.set()
        await task


async def test_watchdog_uses_activation_and_measured_startup_grace(
    virtual_clock,
) -> None:
    from rigplane.web.server import WebConfig, WebServer

    class ActivatedFake(FakeIqSource):
        stream_activated_at: float | None = None
        startup_high_water_s = 0.0

    provider = ActivatedFake()
    source = IqFftSource(provider, start_worker=False)
    server = WebServer(None, WebConfig())
    server._iq_scope_source = source
    await source.start()
    try:
        await virtual_clock.elapse(19)
        assert server._sdr_status_payload()["state"] == "starting"
        await virtual_clock.elapse(2)
        assert server._sdr_status_payload()["state"] == "reconnecting"
        provider.stream_activated_at = virtual_clock()
        await virtual_clock.elapse(1)
        assert server._sdr_status_payload()["state"] == "reconnecting"
    finally:
        await source.stop()
    await source.start()
    try:
        provider.startup_high_water_s = 25.0
        provider.stream_activated_at = virtual_clock()
        await virtual_clock.elapse(26)
        assert server._sdr_status_payload()["state"] == "starting"
        await virtual_clock.elapse(2)
        assert server._sdr_status_payload()["state"] == "reconnecting"
    finally:
        await source.stop()


async def test_first_frame_grace_counts_from_an_activation_inside_the_start_window(
    virtual_clock,
) -> None:
    from rigplane.web.server import WebConfig, WebServer

    class ActivatedFake(FakeIqSource):
        stream_activated_at: float | None = None
        startup_high_water_s = 0.0

    provider = ActivatedFake()
    source = IqFftSource(provider, start_worker=False)
    server = WebServer(None, WebConfig())
    server._iq_scope_source = source
    await source.start()
    try:
        await virtual_clock.elapse(15)
        provider.stream_activated_at = virtual_clock()
        await virtual_clock.elapse(19)
        # 34 s after start, 19 s after activation: still inside the grace.
        assert server._sdr_status_payload()["state"] == "starting"
        await virtual_clock.elapse(2)
        assert server._sdr_status_payload()["state"] == "reconnecting"
    finally:
        await source.stop()


def test_reader_stats_are_produced_by_source() -> None:
    provider = FakeIqSource(center_freq_hz=14_000_000)
    provider.open()
    try:
        provider.set_overflow(True)
        provider.pump(1)
        snapshot = provider.source_stats()
        assert snapshot.overflow_events == 1
        assert snapshot.time_to_first_sample_s is not None
    finally:
        provider.close()


@pytest.mark.asyncio
async def test_optional_instrumentation_preserves_uninstrumented_provider(
    virtual_clock,
) -> None:
    provider = Mock(spec_set=IqSource, wraps=FakeIqSource())
    # wraps delegates calls, not attribute reads; give the mock the real
    # facts property value the wrapped provider reports.
    provider.facts = IqSourceFacts()
    assert isinstance(provider, IqSource)
    assert not isinstance(provider, IqStartupTiming)
    assert not isinstance(provider, IqSourceStats)
    source = IqFftSource(provider, start_worker=False)
    await source.start()
    try:
        assert source.stream_activated_at == source.started_at
        assert source.start_grace_s == 20
        assert source.pipeline_stats().source is None
    finally:
        await source.stop()


@pytest.mark.asyncio
async def test_optional_instrumentation_reads_declared_provider_contract(
    virtual_clock, monkeypatch
) -> None:
    from rigplane.sdr import fake

    class Instrumented(FakeIqSource):
        stream_activated_at: float | None = None
        startup_high_water_s = 25.0

    monkeypatch.setattr(fake, "time", SimpleNamespace(monotonic=virtual_clock))
    provider = Instrumented(center_freq_hz=14_100_000)
    assert isinstance(provider, IqStartupTiming)
    assert isinstance(provider, IqSourceStats)
    source = IqFftSource(provider, start_worker=False)
    await source.start()
    try:
        assert source.stream_activated_at is None
        provider.stream_activated_at = virtual_clock()
        await virtual_clock.elapse(0.25)
        provider.set_overflow(True)
        provider.pump(1)
        assert source.stream_activated_at == provider.stream_activated_at
        assert source.start_grace_s == 27
        stats = source.pipeline_stats().source
        assert stats == provider.source_stats()
        assert stats is not None and stats.overflow_events == 1
        assert stats.time_to_first_sample_s == pytest.approx(0.25)
    finally:
        await source.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_stop_cleans_up_when_synchronous_revocation_raises(
    error, virtual_clock
) -> None:
    failure = error("revocation failed")

    class FailingGuard(FakeIqSource):
        def set_start_allowed_until(self, deadline_s: float | None) -> None:
            raise failure

    provider = FailingGuard()
    source = IqFftSource(provider, start_worker=False)
    await source.start()
    producer = source.producer
    provider.on_retune(lambda _event: None)
    with pytest.raises(error, match="revocation failed") as raised:
        await source.stop()
    assert type(raised.value) is error
    assert raised.value.args == failure.args
    assert raised.value.args == ("revocation failed",)
    assert raised.value is failure
    assert not provider.is_open
    assert provider._callback is None
    assert provider._retune_callback is None
    assert producer._callback is None
    assert producer._closed
    assert not source._close_pending
    assert source._close_task is None


def test_support_report_records_typed_pipeline(tmp_path) -> None:
    import json
    import zipfile
    from dataclasses import asdict

    from rigplane.diagnostics import BundleContext, build_bundle
    from rigplane.scope.stats import ScopePipelineStats, SourceStats

    path = tmp_path / "report.zip"
    stats = ScopePipelineStats(source=SourceStats(overflow_events=3))
    ctx = BundleContext(
        radio=None,
        config_dir=tmp_path / "config",
        log_dir=tmp_path / "logs",
        user_description=None,
        issue_ref=None,
        contact_email=None,
        contact_callsign=None,
        submission_id="s0-test",
        generated_at_unix=0,
        scope_pipeline=stats,
    )
    build_bundle(ctx, path)
    with zipfile.ZipFile(path) as bundle:
        assert json.loads(bundle.read("scope_pipeline/stats.json")) == asdict(stats)
        assert "state/state.json" in bundle.namelist()
        manifest = json.loads(bundle.read("manifest.json"))
        record = next(
            item
            for item in manifest["contributors"]
            if item["name"] == "scope_pipeline"
        )
        assert "link" not in json.loads(bundle.read("scope_pipeline/stats.json"))
        assert record["files"] == ["stats.json"]
        assert record["size_bytes"] == len(bundle.read("scope_pipeline/stats.json"))
