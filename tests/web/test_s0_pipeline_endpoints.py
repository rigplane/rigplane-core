"""S0 measurements through the scope, state, runtime and report handlers."""

from __future__ import annotations

import asyncio
import io
import json
import queue
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import pytest
from pydantic import ValidationError

from rigplane.sdr import fake, iq_scope, scope_source
from rigplane.sdr.fake import FakeIqSource
from rigplane.sdr.soapy_source import SoapyIqSource
from rigplane.sdr.types import IQ_FAILURE_MESSAGES, IqFailureReason, IqSourceError, SdrConfig
from rigplane.scope.models import Subscription, View
from rigplane.testing.timing import await_until
from rigplane.web.handlers.control import ControlHandler
from rigplane.web.handlers.scope import ScopeHandler
from rigplane.web.protocol import (
    decode_scope_frame_v2,
    decode_scope_granted,
    encode_scope_subscription,
)
from rigplane.web.runtime_contract import decode_runtime_scope_pipeline
from rigplane.web.state_schema import SdrStatusPublic, StateUpdateEnvelope
from rigplane.web.transport import Connection
from sdr.test_soapy_source import _FakeDevice, _FakeSoapyHarness, _soapy_module
from test_web_diagnostics import _FakeWriter, _make_reader, _post_headers, _stub_dirs

from .test_iq_scope_wiring import make_server
from .test_scope_hub_channel import Socket


class Channel(Socket):
    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.incoming.put_nowait(None)

    def abort(self) -> None:
        self.incoming.put_nowait(None)

    def is_alive(self) -> bool:
        return True


async def http(server, path, payload=None, **headers):
    writer = _FakeWriter()
    body = json.dumps(payload).encode() if payload is not None else None
    await server._handle_http(
        writer,
        "POST" if body is not None else "GET",
        path,
        headers={
            "host": "127.0.0.1",
            **(_post_headers(body) if body else {}),
            **headers,
        },
        reader=_make_reader(body) if body is not None else None,
    )
    assert writer.response_status == 200, writer.response_body
    return writer


async def subscribe(server):
    server.scope_hub
    server._iq_scope_source._start_worker = False
    socket = Channel()
    assert isinstance(socket, Connection)
    handler = ScopeHandler(socket, server)
    task = asyncio.create_task(handler.run())
    socket.incoming.put_nowait(
        encode_scope_subscription(
            Subscription("iq_fft", None, View(14_090_000, 14_110_000), 64, 20)
        )
    )
    await await_until(lambda: socket.text)
    grant = decode_scope_granted(socket.text[0])
    assert grant.source_id == "iq_fft"
    return socket, task


def ws_statuses(socket):
    statuses = []
    for text in socket.text:
        message = json.loads(text)
        if message["type"] != "state_update":
            continue
        envelope = StateUpdateEnvelope.model_validate(message["data"])
        if envelope.data is not None and envelope.data.sdr is not None:
            statuses.append(envelope.data.sdr.model_dump())
        elif envelope.changed is not None and "sdr" in envelope.changed:
            statuses.append(
                SdrStatusPublic.model_validate(envelope.changed["sdr"]).model_dump()
            )
    return statuses


async def assert_status(server, control, expected):
    response = await http(server, "/api/v1/state")
    assert response.response_json["sdr"]["state"] == expected
    before = len(control.text)
    server._broadcast_state_update(force=True)
    await await_until(lambda: len(control.text) > before)
    assert ws_statuses(control)[-1]["state"] == expected


@pytest.mark.asyncio
async def test_http_ws_sdr_failure_reason_and_recovery():
    class FailingSource(FakeIqSource):
        fail = True

        def open(self):
            if self.fail:
                raise IqSourceError("no_device")
            super().open()

    provider = FailingSource(sample_rate_hz=48_000)
    server = make_server(provider)
    hub = server.scope_hub
    server._iq_scope_source._start_worker = False
    control = Channel()
    handler = ControlHandler(control, None, "test", "IC-7610", server=server)
    task = asyncio.create_task(handler.run())
    subscription = None
    try:
        await await_until(lambda: ws_statuses(control))
        for failure in (False, True, False):
            if failure:
                with pytest.raises(IqSourceError):
                    await hub.subscribe(
                        Subscription("iq_fft", None, View(14_090_000, 14_110_000), 64, 20)
                    )
            elif provider.fail is False:
                subscription = await hub.subscribe(
                    Subscription("iq_fft", None, View(14_090_000, 14_110_000), 64, 20)
                )
            response = await http(server, "/api/v1/state")
            before = len(control.text)
            server._broadcast_state_update(force=True)
            await await_until(lambda: len(control.text) > before)
            for status in (response.response_json["sdr"], ws_statuses(control)[-1]):
                assert status["reasonCode"] == ("no_device" if failure else None)
                assert status["lastError"] == (
                    IQ_FAILURE_MESSAGES["no_device"] if failure else None
                )
            if failure:
                provider.fail = False
    finally:
        if subscription is not None:
            await subscription.close()
        control.incoming.put_nowait(None)
        await task


@pytest.mark.parametrize("locale", ["en-US", "ja-JP", "ru-RU"])
def test_every_iq_failure_reason_has_an_overlay_translation(locale):
    root = Path(__file__).resolve().parents[2]
    catalog = json.loads(
        (root / f"frontend/src/lib/i18n/locales/{locale}.json").read_text()
    )
    prefix = "core.overlay.sdrReason."
    assert {key.removeprefix(prefix) for key in catalog if key.startswith(prefix)} == set(
        get_args(IqFailureReason)
    )
    for reason in get_args(IqFailureReason):
        assert catalog[f"{prefix}{reason}"].strip()


def test_sdr_reason_producer_contract_is_closed():
    status = {
        "state": "error",
        "device": "driver=fake",
        "sampleRateHz": 48_000,
        "spanHz": 12_000,
        "txFrozen": False,
        "overflowCount": 0,
        "overflowPerMin": 0,
        "reasonCode": "future_failure",
        "lastError": "support detail",
    }
    with pytest.raises(ValidationError):
        SdrStatusPublic.model_validate(status)


@pytest.mark.asyncio
async def test_http_ws_status_bounds_unactivated_start_loss_backoff_and_recovery(
    virtual_clock,
):
    harness = _FakeSoapyHarness()
    harness.frequency_ranges = [(100_000.0, 54_000_000.0)]
    reads = queue.Queue()
    allow_device = threading.Event()
    backoff_entered = threading.Event()
    retry = threading.Event()

    class Device(_FakeDevice):
        def readStream(self, stream, buffs, num_elems, timeoutUs):
            item = reads.get()
            with harness.lock:
                harness.read_script.append(item)
            return super().readStream(stream, buffs, num_elems, timeoutUs)

    def device(args):
        allow_device.wait()
        return Device(harness, args)

    def backoff(_seconds):
        backoff_entered.set()
        retry.wait()

    module = harness.install()
    module.Device = device
    with _soapy_module(module):
        provider = SoapyIqSource(
            SdrConfig(device_args="driver=fake", sample_rate_hz=48_000),
            clock=virtual_clock,
            sleep=backoff,
        )
        server = make_server(provider)
        scope, scope_task = await subscribe(server)
        control = Channel()
        handler = ControlHandler(control, None, "test", "IC-7610", server=server)
        control_task = asyncio.create_task(handler.run())
        try:
            await await_until(lambda: ws_statuses(control))
            assert provider.stream_activated_at is None
            await assert_status(server, control, "starting")
            await virtual_clock.elapse(20.01)
            await assert_status(server, control, "reconnecting")
            allow_device.set()
            await await_until(lambda: provider.stream_activated_at is not None)
            # The first-frame grace restarts from stream activation, not process start.
            await assert_status(server, control, "starting")
            source = server._iq_scope_source
            reads.put(960)
            await await_until(lambda: source.producer.stats().ring_fill)
            source.producer.process_pending()
            await await_until(lambda: scope.binary)
            await assert_status(server, control, "streaming")
            await virtual_clock.elapse(0.01)
            reads.put(IqSourceError("no_device"))
            await await_until(backoff_entered.is_set)
            assert provider.stream_activated_at is None
            # Force a push after the failure: the last pushed status may predate it.
            pushed = len(control.text)
            server._broadcast_state_update(force=True)
            await await_until(lambda: len(control.text) > pushed)
            for status in (
                (await http(server, "/api/v1/state")).response_json["sdr"],
                ws_statuses(control)[-1],
            ):
                assert status["reasonCode"] == "no_device"
                assert status["lastError"] == IQ_FAILURE_MESSAGES["no_device"]
            await assert_status(server, control, "reconnecting")
            retry.set()
            await await_until(lambda: provider.stream_activated_at is not None)
            # A retry activation without live data cannot restart the loss grace.
            await assert_status(server, control, "reconnecting")
            await virtual_clock.elapse(20.01)
            await assert_status(server, control, "reconnecting")
            before = len(scope.binary)
            reads.put(960)
            await await_until(lambda: source.producer.stats().ring_fill)
            source.producer.process_pending()
            await await_until(lambda: len(scope.binary) > before)
            await assert_status(server, control, "streaming")
            for status in (
                (await http(server, "/api/v1/state")).response_json["sdr"],
                ws_statuses(control)[-1],
            ):
                assert status["reasonCode"] is None
                assert status["lastError"] is None
        finally:
            provider._stop.set()
            allow_device.set()
            retry.set()
            reads.put(-1)
            scope.incoming.put_nowait(None)
            control.incoming.put_nowait(None)
            await asyncio.gather(scope_task, control_task)


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_after_live_frame", [False, True])
async def test_http_ws_start_grace_without_live_frames_in_current_lifecycle(
    restart_after_live_frame, virtual_clock
):
    provider = FakeIqSource(sample_rate_hz=48_000)
    server = make_server(provider)
    scope, scope_task = await subscribe(server)
    source = server._iq_scope_source
    control = Channel()
    handler = ControlHandler(control, None, "test", "IC-7610", server=server)
    control_task = asyncio.create_task(handler.run())
    try:
        await await_until(lambda: ws_statuses(control))
        if restart_after_live_frame:
            provider.pump(1)
            source.producer.process_pending()
            await await_until(lambda: scope.binary)
            assert source.last_live_frame_at is not None
            await assert_status(server, control, "streaming")
            await source.stop()
            await source.start()
        assert source.last_live_frame_at is None
        await assert_status(server, control, "starting")
        await virtual_clock.elapse(source.start_grace_s - 0.01)
        await assert_status(server, control, "starting")
        await virtual_clock.elapse(0.02)
        await assert_status(server, control, "reconnecting")
    finally:
        scope.incoming.put_nowait(None)
        control.incoming.put_nowait(None)
        await asyncio.gather(scope_task, control_task)


@pytest.mark.asyncio
async def test_scope_measurements_reach_state_runtime_and_downloaded_support_zip(
    virtual_clock, monkeypatch, tmp_path
):
    monkeypatch.setattr(fake, "time", SimpleNamespace(monotonic=virtual_clock))
    monkeypatch.setattr(iq_scope, "time", SimpleNamespace(monotonic=virtual_clock))
    virtual_clock.scope_to(monkeypatch, scope_source)
    _stub_dirs(monkeypatch, tmp_path)
    provider = FakeIqSource(sample_rate_hz=48_000)
    server = make_server(provider)
    scope, scope_task = await subscribe(server)
    source = server._iq_scope_source
    detach = source.on_frame(lambda _frame: virtual_clock.advance(0.004))
    try:
        await virtual_clock.elapse(0.25)
        overflow_at = virtual_clock()
        provider.set_overflow(True)
        provider.pump(3)
        provider.set_overflow(False)
        await virtual_clock.elapse(0.25)
        provider.pump(5)
        source.producer.process_pending()
        await await_until(lambda: scope.binary)
        frame = decode_scope_frame_v2(scope.binary[-1])
        assert frame.source_id == "iq_fft" and frame.pixels
        state = (await http(server, "/api/v1/state")).response_json
        assert state["sdr"]["overflowPerMin"] == state["sdr"]["overflowCount"] == 3

        # Skip over the already scheduled probe deadline, then dispatch it.
        virtual_clock.advance(1.5)
        await virtual_clock.elapse(0)
        runtime = (await http(server, "/api/v1/runtime")).response_json
        assert "scopePipeline" in runtime
        assert "link" not in runtime["scopePipeline"]
        measured = decode_runtime_scope_pipeline(runtime)
        assert measured is not None and measured.source is not None
        assert measured.source.time_to_first_sample_s == pytest.approx(0.25)
        assert measured.source.samples_per_second is not None
        assert measured.source.samples_per_second > 0
        assert measured.source.overflow_events == 3
        assert measured.engine is not None and measured.engine.frames_rendered > 0
        assert measured.engine.tick_p50_s == pytest.approx(0.004)
        assert measured.engine.tick_p95_s == pytest.approx(0.004)
        assert measured.engine.tick_max_s == pytest.approx(0.004)
        assert measured.engine.active_plans
        assert measured.event_loop_lag_max_s is not None
        assert measured.event_loop_lag_max_s >= 0.5

        preview = (await http(server, "/api/v1/diagnose/preview", {})).response_json
        saved = await http(
            server,
            "/api/v1/diagnose/save",
            {"preview_id": preview["preview_id"]},
            **{"x-diagnostic-csrf": preview["csrf_token"]},
        )
        with zipfile.ZipFile(io.BytesIO(saved.response_body)) as bundle:
            stats_bytes = bundle.read("scope_pipeline/stats.json")
            report = json.loads(stats_bytes)
            assert report["source"]["overflow_events"] == 3
            assert report["source"]["time_to_first_sample_s"] == pytest.approx(0.25)
            assert report["engine"]["frames_rendered"] > 0
            assert report["engine"]["tick_max_s"] is not None
            assert report["event_loop_lag_max_s"] >= 0.5
            assert "link" not in report
            manifest = json.loads(bundle.read("manifest.json"))
            record = next(
                item
                for item in manifest["contributors"]
                if item["name"] == "scope_pipeline"
            )
            assert record["files"] == ["stats.json"]
            assert record["size_bytes"] == len(stats_bytes)
        await virtual_clock.elapse(overflow_at + 59.99 - virtual_clock())
        state = (await http(server, "/api/v1/state")).response_json
        assert state["sdr"]["overflowPerMin"] == 3
        await virtual_clock.elapse(0.02)
        state = (await http(server, "/api/v1/state")).response_json
        assert state["sdr"]["overflowPerMin"] == 0
        assert state["sdr"]["overflowCount"] == 3
    finally:
        detach()
        scope.incoming.put_nowait(None)
        await scope_task
        await server._diagnostics.stop()
