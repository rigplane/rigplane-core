from __future__ import annotations

import asyncio
import threading

import pytest

from rigplane.sdr.fake import FakeIqSource, PacedFakeIqSource
from rigplane.sdr.iq_scope import IqFftScope
from rigplane.sdr.scope_source import IqFftSource


def test_feed_does_not_wait_for_dsp() -> None:
    now = [0.0]
    source = PacedFakeIqSource(
        center_freq_hz=10_000_000,
        sample_rate_hz=10_000_000,
        block_size=10_000,
        buffer_blocks=4,
        clock=lambda: now[0],
        background=False,
    )
    scope = IqFftScope(start_worker=False)
    entered, release, fed = threading.Event(), threading.Event(), threading.Event()

    def blocked_frame(_frame: object) -> None:
        entered.set()
        assert release.wait(5)

    scope.on_frame(blocked_frame)
    source.on_block(scope.feed)
    source.open()
    now[0] = 0.0011
    source.pump_due()
    tick = threading.Thread(target=scope.process_pending)
    tick.start()
    try:
        assert entered.wait(5)

        def read_during_tick() -> None:
            for i in range(2, 12):
                now[0] = i * 0.001 + 0.0001
                assert source.pump_due() == 1
            fed.set()

        reader = threading.Thread(target=read_during_tick)
        reader.start()
        try:
            assert fed.wait(5), "feed waited for the blocked DSP tick"
            assert not any(block.overflow for block in scope._queue)
        finally:
            release.set()
            reader.join(5)
    finally:
        release.set()
        tick.join(5)
        source.close()
        scope.close()


def test_paced_ring_reports_loss_only_when_reader_is_late() -> None:
    now = [0.0]
    source = PacedFakeIqSource(
        sample_rate_hz=10_000_000,
        block_size=10_000,
        buffer_blocks=4,
        clock=lambda: now[0],
        background=False,
    )
    blocks = []
    source.on_block(blocks.append)
    source.open()
    for i in range(1, 11):
        now[0] = i * 0.001 + 0.0000001
        assert source.pump_due() == 1
    assert not any(block.overflow for block in blocks)
    now[0] += 0.010
    assert source.pump_due() == 4
    assert blocks[-4].overflow
    assert not any(block.overflow for block in blocks[-3:])
    source.close()


@pytest.mark.asyncio
async def test_stop_yields_loop_while_provider_close_is_pending() -> None:
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    class BlockingClose(FakeIqSource):
        def close(self) -> None:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            super().close()

    source = IqFftSource(BlockingClose(), start_worker=False)
    await source.start()
    task = asyncio.create_task(source.stop())
    try:
        await asyncio.wait_for(entered.wait(), 5)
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
        await virtual_clock.elapse(30)
        assert server._sdr_status_payload()["state"] == "starting"
        provider.stream_activated_at = virtual_clock()
        await virtual_clock.elapse(19)
        assert server._sdr_status_payload()["state"] == "starting"
        await virtual_clock.elapse(2)
        assert server._sdr_status_payload()["state"] == "reconnecting"
        provider.startup_high_water_s = 25.0
        provider.stream_activated_at = virtual_clock()
        await virtual_clock.elapse(26)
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


def test_support_report_records_typed_pipeline(tmp_path) -> None:
    import json
    import zipfile
    from dataclasses import asdict

    from rigplane.scope.stats import ScopePipelineStats, SourceStats
    from rigplane.web.handlers.diagnostics import _add_scope_pipeline

    path = tmp_path / "report.zip"
    with zipfile.ZipFile(path, "w") as bundle:
        bundle.writestr("manifest.json", '{"contributors": []}')
        bundle.writestr("existing/data.txt", "retained")
    stats = ScopePipelineStats(source=SourceStats(overflow_events=3))
    _add_scope_pipeline(path, stats)
    with zipfile.ZipFile(path) as bundle:
        assert json.loads(bundle.read("scope_pipeline/stats.json")) == asdict(stats)
        assert bundle.read("existing/data.txt") == b"retained"
        record = json.loads(bundle.read("manifest.json"))["contributors"][0]
        assert record["files"] == ["stats.json"]
        assert record["size_bytes"] == len(bundle.read("scope_pipeline/stats.json"))
