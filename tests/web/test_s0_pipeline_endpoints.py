"""S0 measurements through the scope, state, runtime and report handlers.

Regenerate the shared SDR documents with RIGPLANE_UPDATE_SDR_STATUS_DOCUMENTS=1
and test_sdr_status_fixture_is_what_the_real_handlers_send. The frontend companion
is semantic-scope-projection.component.test.ts.
"""

from __future__ import annotations

import asyncio
import errno
import io
import json
import os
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
from rigplane.sdr.types import (
    IQ_FAILURE_MESSAGES,
    IqFailureReason,
    IqSourceError,
    IqSourceFacts,
    SdrConfig,
)
from rigplane.scope.models import RenderRequest, Subscription, View
from rigplane.scope.stats import EnginePlan
from rigplane.sdr.iq_scope import RenderPlan
from rigplane.testing.timing import await_until
from rigplane.web import server as server_module
from rigplane.web import web_startup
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


SDR_STATUS_DOCUMENTS = (
    Path(__file__).parents[1] / "fixtures" / "sdr-status-documents.json"
)


@pytest.fixture
async def sdr_status_server(monkeypatch, virtual_clock):
    async def start_listener(_server):
        pass

    monkeypatch.setattr(web_startup, "start_web_server", start_listener)
    monkeypatch.setattr(server_module, "webrtc_available", lambda: False)
    monkeypatch.setattr(server_module, "time", SimpleNamespace(monotonic=virtual_clock))
    servers = []

    async def start(provider, *, factory=None):
        server = make_server(provider)
        if factory is not None:
            server._config.sdr_source_factory = factory
        servers.append(server)
        await server.start()
        if server._iq_scope_source is not None:
            server._iq_scope_source._start_worker = False
        await asyncio.sleep(0)
        return server

    yield start
    for server in reversed(servers):
        await server.stop()
        assert not server._bg_tasks


async def assert_status(server, control, expected):
    await await_until(
        lambda: ws_statuses(control) and ws_statuses(control)[-1]["state"] == expected
    )
    response = await http(server, "/api/v1/state")
    assert response.response_json["sdr"] == ws_statuses(control)[-1]
    return response.response_json["sdr"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["starting", "no_device", "reconnecting", "recovery", "binding_missing"]
)
async def test_sdr_status_fixture_is_what_the_real_handlers_send(
    name, sdr_status_server, virtual_clock
):
    class Source(FakeIqSource):
        fail = name in ("no_device", "recovery")

        def open(self):
            if self.fail:
                raise IqSourceError("no_device")
            super().open()

    def factory(_config):
        if name == "binding_missing":
            raise ImportError("IQ binding unavailable")
        return provider

    provider = Source(sample_rate_hz=48_000)
    server = await sdr_status_server(provider, factory=factory)
    control = Channel()
    handler = ControlHandler(control, None, "test", "IC-7610", server=server)
    task = asyncio.create_task(handler.run())
    subscription = None
    try:
        await await_until(lambda: ws_statuses(control))
        if name in ("no_device", "recovery"):
            with pytest.raises(IqSourceError):
                await server.scope_hub.subscribe(
                    Subscription("iq_fft", None, View(14_090_000, 14_110_000), 64, 20)
                )
        elif name != "binding_missing":
            subscription = await server.scope_hub.subscribe(
                Subscription("iq_fft", None, View(14_090_000, 14_110_000), 64, 20)
            )
        if name == "recovery":
            await virtual_clock.elapse(1.0)
            failed = await assert_status(server, control, "error")
            assert failed["reasonCode"] == "no_device"
            provider.fail = False
            subscription = await server.scope_hub.subscribe(
                Subscription("iq_fft", None, View(14_090_000, 14_110_000), 64, 20)
            )
            provider.pump(1)
            server._iq_scope_source.producer.process_pending()
            await await_until(
                lambda: server._iq_scope_source.last_live_frame_at is not None
            )
        await virtual_clock.elapse(21.0 if name == "reconnecting" else 1.0)
        expected = {
            "no_device": "error",
            "binding_missing": "error",
            "recovery": "streaming",
        }.get(name, name)
        document = await assert_status(server, control, expected)
        documents = json.loads(SDR_STATUS_DOCUMENTS.read_text())
        if os.environ.get("RIGPLANE_UPDATE_SDR_STATUS_DOCUMENTS") == "1":
            documents[name] = document
            SDR_STATUS_DOCUMENTS.write_text(
                json.dumps(documents, ensure_ascii=False, indent=2) + "\n"
            )
        else:
            assert document == documents[name]
    finally:
        if subscription is not None:
            await subscription.close()
        control.incoming.put_nowait(None)
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (IqSourceError("device_busy"), "device_busy"),
        (ImportError("IQ binding unavailable"), "binding_missing"),
        (RuntimeError("factory failed"), "unknown"),
    ],
)
async def test_construction_reason_is_published_and_cleared_after_retry(
    failure, reason, sdr_status_server, virtual_clock
):
    provider = FakeIqSource(sample_rate_hz=48_000)
    retry = False

    def factory(_config):
        if not retry:
            raise failure
        return provider

    server = await sdr_status_server(provider, factory=factory)
    control = Channel()
    handler = ControlHandler(control, None, "test", "IC-7610", server=server)
    task = asyncio.create_task(handler.run())
    try:
        document = await assert_status(server, control, "error")
        assert server._iq_scope_construction_reason == reason
        assert document["reasonCode"] == reason
        assert document["lastError"] == str(failure)
        retry = True
        server._register_iq_scope_source(server.scope_hub)
        await virtual_clock.elapse(1.0)
        document = await assert_status(server, control, "disabled")
        assert server._iq_scope_construction_reason is None
        assert server._iq_scope_construction_error is None
        assert document["reasonCode"] is None
        assert document["lastError"] is None
    finally:
        control.incoming.put_nowait(None)
        await task


@pytest.mark.parametrize("locale", ["en-US", "ja-JP", "ru-RU"])
def test_every_iq_failure_reason_has_an_overlay_translation(locale):
    root = Path(__file__).resolve().parents[2]
    catalog = json.loads(
        (root / f"frontend/src/lib/i18n/locales/{locale}.json").read_text()
    )
    prefix = "core.overlay.sdrReason."
    assert {
        key.removeprefix(prefix) for key in catalog if key.startswith(prefix)
    } == set(get_args(IqFailureReason))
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
@pytest.mark.parametrize(
    ("phase", "failure", "reason"),
    [
        ("read", IqSourceError("no_device"), "no_device"),
        ("open", OSError(errno.EBUSY, "device busy"), "device_busy"),
        ("read", OSError(errno.ENODEV, "device removed"), "no_device"),
        ("open", OSError(errno.ENXIO, "device absent"), "no_device"),
        (
            "open",
            ConnectionRefusedError(errno.ECONNREFUSED, "remote refused"),
            "remote_connection_refused",
        ),
        (
            "open",
            RuntimeError("sdrplay_api_Open failed: service unavailable"),
            "vendor_api_unavailable",
        ),
        ("read", RuntimeError("stream stopped"), "stream_stalled"),
        ("open", RuntimeError("unexpected open failure"), "unknown"),
    ],
)
async def test_http_ws_status_bounds_unactivated_start_loss_backoff_and_recovery(
    phase, failure, reason, virtual_clock, sdr_status_server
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
        if phase == "open" and not retry.is_set():
            raise failure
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
        server = await sdr_status_server(provider)
        scope, scope_task = await subscribe(server)
        source = server._iq_scope_source
        control = Channel()
        handler = ControlHandler(control, None, "test", "IC-7610", server=server)
        control_task = asyncio.create_task(handler.run())
        try:
            await await_until(lambda: ws_statuses(control))
            assert provider.stream_activated_at is None
            await assert_status(server, control, "starting")
            # Only the monitor's clock advances: no HTTP or radio event pushes this.
            await virtual_clock.elapse(21.0)
            await await_until(
                lambda: ws_statuses(control)[-1]["state"] == "reconnecting"
            )
            allow_device.set()
            if phase == "read":
                await await_until(lambda: provider.stream_activated_at is not None)
                reads.put(960)
                await await_until(lambda: source.producer.stats().ring_fill)
                source.producer.process_pending()
                await await_until(lambda: scope.binary)
                await virtual_clock.elapse(1.0)
                await assert_status(server, control, "streaming")
                reads.put(failure)
            await await_until(backoff_entered.is_set)
            assert provider.stream_activated_at is None
            assert provider.failure_reason == reason
            assert provider.failure_detail == str(failure)
            await virtual_clock.elapse(1.0)
            await await_until(lambda: ws_statuses(control)[-1]["reasonCode"] == reason)
            document = await assert_status(server, control, "reconnecting")
            assert document["reasonCode"] == reason
            assert document["lastError"] == str(failure)
            retry.set()
            await await_until(lambda: provider.stream_activated_at is not None)
            # A retry activation without live data cannot restart the loss grace.
            await virtual_clock.elapse(20.01)
            await assert_status(server, control, "reconnecting")
            before = len(scope.binary)
            reads.put(960)
            await await_until(lambda: source.producer.stats().ring_fill)
            source.producer.process_pending()
            await await_until(lambda: len(scope.binary) > before)
            assert provider.failure_reason is None
            assert provider.failure_detail is None
            await virtual_clock.elapse(1.0)
            await await_until(
                lambda: (
                    ws_statuses(control)[-1]["reasonCode"] is None
                    and ws_statuses(control)[-1]["state"] == "streaming"
                )
            )
            document = await assert_status(server, control, "streaming")
            assert document["reasonCode"] is None
            assert document["lastError"] is None
        finally:
            provider._stop.set()
            allow_device.set()
            retry.set()
            reads.put(-1)
            scope.incoming.put_nowait(None)
            control.incoming.put_nowait(None)
            await asyncio.gather(scope_task, control_task)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("driver_key", "options", "detail"),
    [
        ("SDRplay", {"antenna": "bad"}, IQ_FAILURE_MESSAGES["invalid_setting"]),
        ("SDRplay", {"agc_setpoint_dbfs": -30.5}, "whole dBFS"),
        (
            "SDRplay",
            {"agc_setpoint_dbfs": -61.0, "sample_rate_hz": 8_064_000},
            "minimum",
        ),
        ("other", {"agc_setpoint_dbfs": -30.0}, "no setpoint setting"),
    ],
)
async def test_invalid_typed_setting_reaches_http_and_ws_after_scope_subscription(
    driver_key, options, detail, virtual_clock, sdr_status_server
):
    harness = _FakeSoapyHarness()
    harness.driver_key = driver_key
    harness.antennas = ("Antenna A",)
    with _soapy_module(harness.install()):
        provider = SoapyIqSource(
            SdrConfig(device_args="driver=remote,remote:driver=sdrplay", **options),
            clock=virtual_clock,
        )
    server = await sdr_status_server(provider)
    control = Channel()
    handler = ControlHandler(control, None, "test", "IC-7610", server=server)
    control_task = asyncio.create_task(handler.run())
    try:
        await assert_status(server, control, "disabled")
        scope, scope_task = await subscribe(server)
        try:
            await await_until(lambda: provider.failure_reason == "invalid_setting")
            await virtual_clock.elapse(1.0)
            document = await assert_status(server, control, "error")
            assert document["reasonCode"] == "invalid_setting"
            assert detail in document["lastError"]
            assert not harness.named("setupStream")
            assert "usableBandwidthHz" not in document and "levels" not in document
        finally:
            scope.incoming.put_nowait(None)
            await scope_task
    finally:
        control.incoming.put_nowait(None)
        await control_task


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_after_live_frame", [False, True])
async def test_http_ws_start_grace_without_live_frames_in_current_lifecycle(
    restart_after_live_frame, virtual_clock, sdr_status_server
):
    provider = FakeIqSource(sample_rate_hz=48_000)
    server = await sdr_status_server(provider)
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
            await virtual_clock.elapse(1.0)
            await assert_status(server, control, "streaming")
            await source.stop()
            await source.start()
        assert source.last_live_frame_at is None
        await virtual_clock.elapse(1.0)
        await assert_status(server, control, "starting")
        await virtual_clock.elapse(
            source.started_at + source.start_grace_s - 0.01 - virtual_clock()
        )
        await assert_status(server, control, "starting")
        await virtual_clock.elapse(1.02)
        await assert_status(server, control, "reconnecting")
    finally:
        scope.incoming.put_nowait(None)
        control.incoming.put_nowait(None)
        await asyncio.gather(scope_task, control_task)


@pytest.mark.asyncio
async def test_scope_measurements_reach_state_runtime_and_downloaded_support_zip(
    virtual_clock, monkeypatch, tmp_path, sdr_status_server
):
    monkeypatch.setattr(fake, "time", SimpleNamespace(monotonic=virtual_clock))
    monkeypatch.setattr(iq_scope, "time", SimpleNamespace(monotonic=virtual_clock))
    virtual_clock.scope_to(monkeypatch, scope_source)
    _stub_dirs(monkeypatch, tmp_path)
    provider = FakeIqSource(
        sample_rate_hz=48_000,
        tones=((0, 0),),
        noise_floor_dbfs=-float("inf"),
        gains={"IFGR": 30},
        facts_by_rate={48_000: IqSourceFacts(usable_bandwidth_hz=40_000)},
    )
    server = await sdr_status_server(provider)
    scope, scope_task = await subscribe(server)
    control = Channel()
    handler = ControlHandler(control, None, "test", "IC-7610", server=server)
    control_task = asyncio.create_task(handler.run())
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
        source.producer.on_canonical(lambda _line: None)
        source.producer.on_render(lambda _plan, _line: None)
        view = View(provider.center_freq_hz - 6000, provider.center_freq_hz + 6000)
        source.producer.set_plans((RenderPlan(RenderRequest(view, 256), view, 256),))
        source.producer.process_pending()
        await await_until(lambda: scope.binary)
        frame = decode_scope_frame_v2(scope.binary[-1])
        assert frame.source_id == "iq_fft" and frame.pixels
        state = (await http(server, "/api/v1/state")).response_json
        assert state["sdr"]["overflowPerMin"] == state["sdr"]["overflowCount"] == 3
        assert state["sdr"]["engineDegraded"] is None

        # Skip over the already scheduled probe deadline, then dispatch it.
        virtual_clock.advance(1.5)
        provider.pump(1)
        await virtual_clock.elapse(0)
        await await_until(
            lambda: ws_statuses(control) and "levels" in ws_statuses(control)[-1]
        )
        document = await assert_status(server, control, "streaming")
        assert document["usableBandwidthHz"] == 40_000
        assert document["levels"] == {
            "gains": {"IFGR": 30.0},
            "clipPct": 100.0,
            "rmsDbfs": 0.0,
        }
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
        assert measured.engine.active_plans[-2:] == (
            EnginePlan("canonical", 4096),
            EnginePlan("direct", 1024),
        )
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
            assert report["source"]["usable_bandwidth_hz"] == 40_000
            assert report["source"]["levels"] == {
                "gains": {"IFGR": 30.0},
                "clip_pct": 100.0,
                "rms_dbfs": 0.0,
            }
            assert report["engine"]["frames_rendered"] > 0
            assert report["engine"]["tick_max_s"] is not None
            assert report["engine"]["active_plans"][-1] == {
                "path": "direct",
                "fft_size": 1024,
            }
            assert report["engine"]["degraded"] is None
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
        control.incoming.put_nowait(None)
        await asyncio.gather(scope_task, control_task)
        await server._diagnostics.stop()


@pytest.mark.asyncio
async def test_cpu_backpressure_reaches_public_sdr_status(virtual_clock, monkeypatch):
    # the engine reads only `time`; scope_to also patches an `asyncio` name
    monkeypatch.setattr(iq_scope, "asyncio", asyncio, raising=False)
    virtual_clock.scope_to(monkeypatch, iq_scope)
    provider = FakeIqSource(sample_rate_hz=48_000)
    server = make_server(provider)
    scope, scope_task = await subscribe(server)
    try:
        producer = server._iq_scope_source.producer
        view = View(provider.center_freq_hz - 6000, provider.center_freq_hz + 6000)
        plan = RenderPlan(RenderRequest(view, 256), view, 256)
        producer.on_render(lambda _plan, _line: virtual_clock.advance(0.12))
        producer.set_plans((plan,))
        for _ in range(10):
            provider.pump(1)
            producer.process_pending()
        state = (await http(server, "/api/v1/state")).response_json
        assert SdrStatusPublic.model_validate(state["sdr"]).engineDegraded == "cpu"
    finally:
        scope.incoming.put_nowait(None)
        await scope_task
