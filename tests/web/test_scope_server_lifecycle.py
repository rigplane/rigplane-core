"""Scope lifecycle failures must not take down unrelated web services."""

import asyncio
import json
import os
import socket
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import numpy as np
import pytest

from rigplane.audio.bus import STAGE_RX_POST_DSP
from rigplane.audio.scope_source import AudioFftSource
from rigplane.profiles import resolve_radio_profile
from rigplane.runtime.radio_scope_source import RadioScopeSource
from rigplane.runtime.scope_session import ScopeSession
from rigplane.scope import ScopeFrame
from rigplane.scope.models import FollowView, Subscription, View
from rigplane.sdr.descriptors import (
    IqDevicePath,
    IqDiscoveryResult,
    IqProviderDiscovery,
    choose_device_paths,
)
from rigplane.sdr.fake import FakeIqSource
from rigplane.sdr.runtime import parse_iq_source_spec
from rigplane.sdr.types import SdrConfig, SoapySourceSpec, UdpIqSourceSpec
from rigplane.sdr.xiegu_udp_source import XieguUdpIqSource
from rigplane.testing.timing import await_until
from rigplane.web import server as web_server
from rigplane.web.api_contract import IQ_DEVICES_PATH
from rigplane.web.handlers.audio import AudioBroadcaster
from rigplane.web.handlers.scope import ScopeHandler
from rigplane.web.protocol import decode_scope_frame_v2, encode_scope_subscription
from rigplane.web.scope_sources import WebScopePcmTap
from rigplane.web.radio_poller import RadioPoller
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.state_schema import SdrStatusPublic

from test_audio_scope_dispatch import _seed_audio_facts
from test_handlers_coverage import _RelayRadio
from tests.web.test_scope_hub_channel import Socket, Writer
from tests.web.test_sdr_scope_source import _run_cmd_web
from test_web_server import _addr
from test_web_server_coverage import _scope_radio


@pytest.mark.timeout(15)
async def test_iq_device_switch_recovers_occupied_port_with_existing_subscription(
    monkeypatch, virtual_clock, caplog
):
    lan = resolve_radio_profile(model="G7250").iq_lan
    assert lan is not None
    initial = parse_iq_source_spec(
        lan.protocol, {"host": "127.0.0.1", **lan.wire_params()}
    )
    assert isinstance(initial, UdpIqSourceSpec)
    initial = replace(initial, receive_port=0)
    before = FakeIqSource(
        center_freq_hz=14_100_000,
        sample_rate_hz=initial.sample_rate_hz,
        resolved_spec=initial,
    )
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as occupied:
        occupied.bind(("0.0.0.0", 0))
        port = int(occupied.getsockname()[1])
        replacement = replace(initial, receive_port=port)
        udp = XieguUdpIqSource(replacement, clock=virtual_clock)
        paths = (
            IqDevicePath(
                lan.protocol,
                "Device A",
                {
                    "host": initial.host,
                    **lan.wire_params(),
                    "receive_port": initial.receive_port,
                },
            ),
            IqDevicePath(
                lan.protocol,
                "Device B",
                {"host": replacement.host, **lan.wire_params(), "receive_port": port},
            ),
        )
        monkeypatch.setattr(
            web_server,
            "discover_iq_sources",
            AsyncMock(
                return_value=IqDiscoveryResult({}, choose_device_paths(paths, ()))
            ),
        )
        server = WebServer(
            None,
            WebConfig(
                host="127.0.0.1",
                port=0,
                radio_model="G7250",
                scope_source="sdr",
                iq_source=initial,
                iq_source_factory=lambda spec: udp if spec == replacement else before,
            ),
        )
        await server.start()
        _seed_audio_facts(server, frequency=14_100_000)
        host, http_port = _addr(server)
        url = f"http://{host}:{http_port}{IQ_DEVICES_PATH}"
        subscription = await server.scope_hub.subscribe(
            Subscription("iq_fft", None, View(14_090_000, 14_110_000), 100, 20)
        )
        try:
            async with (
                aiohttp.ClientSession() as first,
                aiohttp.ClientSession() as second,
            ):
                async with first.get(url) as response:
                    assert response.status == 200
                    a, b = (await response.json())["devices"]
                async with first.post(url, json={"id": a["id"]}) as response:
                    assert response.status == 200
                status = SdrStatusPublic.model_validate(
                    server.build_public_state()["sdr"]
                )
                assert status.deviceId is None
                before.pump(4)
                await await_until(
                    lambda: server.scope_hub.health("iq_fft").last_pixels_at is not None
                )
                frame_a = decode_scope_frame_v2(await subscription.receive())
                status = SdrStatusPublic.model_validate(
                    server.build_public_state()["sdr"]
                )
                assert status.deviceId == frame_a.device_id == a["id"]
                assert status.deviceFrameSeq is not None
                assert status.deviceFrameSeq <= frame_a.seq
                async with second.post(url, json={"id": b["id"]}) as response:
                    assert response.status == 503
                    assert "free its receive port" in (await response.json())["message"]
                status = SdrStatusPublic.model_validate(
                    server.build_public_state()["sdr"]
                )
                assert status.deviceId is None and status.deviceFrameSeq is None
                assert status.reasonCode == "device_busy"
                assert not before.is_open and not udp.is_open
                assert "IQ device selection failed" in caplog.text
                assert server.scope_hub.health("iq_fft").last_pixels_at is None

                occupied.close()
                await virtual_clock.elapse(web_server._IQ_START_RETRY_S + 0.1)
                assert udp.bound_receive_port == port
                status = SdrStatusPublic.model_validate(
                    server.build_public_state()["sdr"]
                )
                assert status.deviceId is None and status.deviceFrameSeq is None
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as radio:
                    packet = bytes(replacement.samples_per_datagram * 4)
                    for _ in range(30):
                        radio.sendto(packet, ("127.0.0.1", port))
                    await await_until(
                        lambda: (
                            server.scope_hub.health("iq_fft").last_pixels_at is not None
                        )
                    )
                frame = decode_scope_frame_v2(await subscription.receive())
                assert (
                    frame.source == "iq_fft"
                    and frame.pixels
                    and frame.seq > frame_a.seq
                )
                async with first.get(url) as response:
                    assert (await response.json())["devices"][1]["id"] == b["id"]
                status = SdrStatusPublic.model_validate(
                    server.build_public_state()["sdr"]
                )
                assert (status.deviceId, status.state) == (b["id"], "streaming")
                assert frame.device_id == status.deviceId != frame_a.device_id
                assert status.deviceFrameSeq is not None
                assert frame_a.seq < status.deviceFrameSeq <= frame.seq
        finally:
            await subscription.close()
            await server.stop()
        assert not udp.is_open


@pytest.mark.parametrize(
    ("provider", "status", "message"),
    [
        (IqProviderDiscovery("unknown", "timeout"), 503, "timed out"),
        (IqProviderDiscovery("module_missing", "not_probed"), 503, "provider module"),
        (IqProviderDiscovery("available", "empty"), 200, None),
    ],
)
async def test_iq_inventory_preserves_provider_outcome(
    monkeypatch, caplog, provider, status, message
):
    monkeypatch.setattr(
        web_server,
        "discover_iq_sources",
        AsyncMock(return_value=IqDiscoveryResult({"soapy": provider}, ())),
    )
    server = WebServer(None, WebConfig(host="127.0.0.1", port=0))
    await server.start()
    try:
        host, port = _addr(server)
        async with aiohttp.ClientSession() as client:
            async with client.get(f"http://{host}:{port}{IQ_DEVICES_PATH}") as response:
                assert response.status == status
                inventory = await response.json()
        assert inventory["devices"] == []
        assert inventory["providers"]["soapy"] == {
            "availability": provider.availability,
            "state": provider.state,
            "reason": provider.reason,
        }
        if message is None:
            assert inventory["message"] is None
            assert "IQ discovery (soapy)" not in caplog.text
        else:
            assert message in inventory["message"]
            assert (
                f"IQ discovery (soapy): availability={provider.availability}"
                in caplog.text
            )
            assert f"state={provider.state}" in caplog.text
    finally:
        await server.stop()


@pytest.mark.parametrize(
    ("scenario", "args", "identified"),
    [
        ("found", "driver=remote,remote=127.0.0.1", False),
        ("found", "driver=remote,remote=127.0.0.1", True),
        ("found", "remote=127.0.0.1:55132,driver=remote,serial=A", True),
        ("empty", "driver=remote,remote=127.0.0.1", False),
        ("refused", "driver=remote,remote=127.0.0.1", False),
    ],
)
async def test_iq_inventory_probes_the_configured_soapy_remote(
    monkeypatch, tmp_path, caplog, scenario, args, identified
):
    monkeypatch.setenv("SOAPY_SDR_LOG_LEVEL", "INFO")
    (tmp_path / "SoapySDR.py").write_text(
        r"""
import os

def listModules():
    return ["/effective/modules/libremoteSupport.so"]

def loadModule(path):
    return ""

def getLoaderResult(path):
    return {"remote": ""}

class Kwargs(dict):
    pass

def KwargsFromString(args):
    return Kwargs(pair.split("=", 1) for pair in args.split(",") if pair)

def KwargsToString(args):
    if not isinstance(args, Kwargs):
        raise TypeError("in method 'KwargsToString', argument 1 of type 'SoapySDR::Kwargs const &'")
    return ",".join(f"{key}={value}" for key, value in args.items())

class Device:
    @staticmethod
    def enumerate(args):
        scenario = os.environ["TEST_SOAPY_REMOTE_SCENARIO"]
        assert args["driver"] == "remote"
        assert args["remote"] in ("127.0.0.1", "127.0.0.1:55132")
        if scenario == "refused" and os.environ.get("SOAPY_SDR_LOG_LEVEL") == "DEBUG":
            os.write(2, b"[DEBUG] SoapyRemote::findRemote(tcp://127.0.0.1:55132) "
                        b"-- connect failed: Connection refused\n")
        if scenario != "found":
            return []
        return [Kwargs(driver="remote", remote="tcp://127.0.0.1:55132",
                     serial=serial, mode=mode, label=f"RSPduo ({serial})",
                     **{"remote:driver": "sdrplay"})
                for serial in ("A", "B") if args.get("serial", serial) == serial
                for mode in ("DT", "ST")]
""",
        encoding="utf-8",
    )
    pythonpath = os.environ.get("PYTHONPATH")
    monkeypatch.setenv(
        "PYTHONPATH", str(tmp_path) + (os.pathsep + pythonpath if pythonpath else "")
    )
    monkeypatch.setenv("TEST_SOAPY_REMOTE_SCENARIO", scenario)
    resolved = (
        SoapySourceSpec(
            SdrConfig(
                "driver=remote,remote=tcp://127.0.0.1:55132,serial=A,mode=ST,"
                "label=RSPduo (A),remote:driver=sdrplay",
                sample_rate_hz=48_000,
            )
        )
        if identified
        else None
    )
    provider = FakeIqSource(
        center_freq_hz=14_100_000,
        sample_rate_hz=48_000,
        resolved_spec=resolved,
    )
    server = WebServer(
        None,
        WebConfig(
            host="127.0.0.1",
            port=0,
            radio_model="IC-705",
            sdr_config=SdrConfig(args, sample_rate_hz=48_000),
            sdr_source_factory=lambda _: provider,
        ),
    )
    await server.start()
    try:
        host, port = _addr(server)
        async with aiohttp.ClientSession() as client:
            async with client.get(f"http://{host}:{port}{IQ_DEVICES_PATH}") as response:
                assert response.status == (503 if scenario == "refused" else 200)
                inventory = await response.json()
        if scenario == "refused":
            assert inventory["devices"] == []
            assert (
                inventory["providers"]["soapy"]["reason"] == "remote_connection_refused"
            )
            assert "SoapyRemote server refused the connection" in inventory["message"]
            assert "state=error reason=remote_connection_refused" in caplog.text
        elif scenario == "empty":
            assert inventory["devices"] == []
            assert inventory["providers"]["soapy"]["state"] == "empty"
            assert inventory["message"] is None
        else:
            assert inventory["devices"][0]["label"] == "Remote SDRplay RSPduo (A)"
            # Inventory cannot identify which device an unresolved provider opened.
            assert server._iq_device is None
            _seed_audio_facts(server, frequency=14_100_000)
            lease = await server.scope_hub.subscribe(
                Subscription("iq_fft", None, View(14_090_000, 14_110_000), 100, 20)
            )
            try:
                provider.pump(4)
                frame = decode_scope_frame_v2(
                    await asyncio.wait_for(lease.receive(), 2)
                )
                status = SdrStatusPublic.model_validate(
                    server.build_public_state()["sdr"]
                )
                assert frame.pixels and frame.device_id is not None
                assert status.deviceId == (frame.device_id if identified else None)
                async with aiohttp.ClientSession() as refreshed_client:
                    async with refreshed_client.get(
                        f"http://{host}:{port}{IQ_DEVICES_PATH}"
                    ) as response:
                        refreshed = (await response.json())["devices"]
                if identified:
                    assert refreshed[0]["id"] == frame.device_id
                    assert (
                        server._sdr_status_payload()["device"] == refreshed[0]["label"]
                    )
                else:
                    assert server._iq_device is None
            finally:
                await lease.close()
    finally:
        await server.stop()


async def test_streamed_scope_mode_change_requests_the_passband_geometry_readback():
    """MOR-4451: the hub's radio source reports a frame-mode switch to the
    poller, which re-reads the receiver's passband geometry (the client
    re-proves its tuple from it) instead of leaving it to the 5 s PBT poll."""
    server = WebServer(
        _scope_radio(), WebConfig(host="127.0.0.1", port=0, radio_model="IC-7300")
    )
    server._radio_poller = MagicMock(spec=RadioPoller)
    server.scope_hub  # noqa: B018 - builds the hub and its radio source
    source = server._radio_scope_source
    assert source is not None
    source._active = True
    source.feed_frame(ScopeFrame(0, 0, 14_050_000, 14_150_000, bytes(475), False))
    server._radio_poller.request_scope_mode_geometry_readback.assert_not_called()
    source.feed_frame(ScopeFrame(0, 1, 14_000_000, 14_100_000, bytes(475), False))
    server._radio_poller.request_scope_mode_geometry_readback.assert_called_once_with(0)


@pytest.mark.parametrize(
    "configured,expected",
    [
        ("hardware", "radio"),
        ("audio_fft", "audio_fft"),
        ("sdr", "iq_fft"),
        ("auto", "iq_fft"),
    ],
)
async def test_cli_selection_is_separate_from_all_available_sources(
    monkeypatch, configured, expected
):
    _, config = await _run_cmd_web(
        monkeypatch, {}, "--scope-source", configured, "--sdr-device", "fake"
    )
    config.radio_model = "IC-7300"
    radio = _scope_radio()
    server = WebServer(radio, config)
    server._audio_broadcaster = AudioBroadcaster(_RelayRadio())
    tap = WebScopePcmTap(server)
    server._audio_scope_source = AudioFftSource(tap, tap.facts, fft_size=2048)
    chunks = []

    class Capture:
        def write(self, data):
            chunks.append(data)

        async def drain(self):
            pass

    _ = server.scope_hub
    await server._serve_capabilities(Capture())
    payload = json.loads(b"".join(chunks).split(b"\r\n\r\n", 1)[1])
    assert payload["scopeSources"] == ["radio", "audio_fft", "iq_fft"]
    assert payload["scopeDefaultSourceId"] == expected
    assert payload["scopeSource"] is None
    assert payload["span_choices_hz"] == list(
        server._radio_scope_source.capabilities().span_choices_hz
    )


@pytest.mark.parametrize("model", ["IC-705", "FT-991A", "G7250"])
async def test_optional_sdr_failure_keeps_other_scope_sources_selectable(model):
    attempts = 0
    available = False
    provider = FakeIqSource(center_freq_hz=14_074_000, sample_rate_hz=48_000)

    def factory(config):
        nonlocal attempts
        attempts += 1
        if not available:
            raise ImportError("optional SDR binding unavailable")
        return provider

    server = WebServer(
        None,
        WebConfig(
            host="127.0.0.1",
            port=0,
            radio_model=model,
            sdr_config=SdrConfig("fake", sample_rate_hz=48_000),
            sdr_source_factory=factory,
        ),
    )
    radio = (
        RadioScopeSource(resolve_radio_profile(model=model), Writer())
        if model == "IC-705"
        else None
    )
    server._audio_broadcaster = AudioBroadcaster(_RelayRadio())
    _seed_audio_facts(server)
    tap = WebScopePcmTap(server)
    server._audio_scope_source = AudioFftSource(tap, tap.facts, fft_size=2048)
    await server.start()
    lease = await server.scope_hub.subscribe(
        Subscription("iq_fft", None, FollowView("vfo", 12_000), 100, 20)
    )
    assert lease.granted.coverage is None
    await lease.close()
    assert server._sdr_status_payload()["reasonCode"] == "binding_missing"
    targets = [("audio_fft", None)]
    if radio is not None:
        server.scope_hub.register("radio", radio)
        targets.insert(0, ("radio", 0))
    try:
        host, port = _addr(server)
        async with aiohttp.ClientSession() as client:
            async with client.get(
                f"http://{host}:{port}/api/v1/capabilities"
            ) as response:
                assert response.status == 200
            async with client.ws_connect(f"http://{host}:{port}/api/v1/scope") as ws:
                for source_id, receiver in targets:
                    await ws.send_str(
                        encode_scope_subscription(
                            Subscription(
                                source_id,
                                receiver,
                                View(14_074_000, 14_076_400),
                                100,
                                20,
                            )
                        )
                    )
                    assert (await ws.receive_json(timeout=2))["type"] == "granted"
                    if source_id == "radio" and radio is not None:
                        radio.feed_frame(
                            ScopeFrame(
                                0, 0, 14_074_000, 14_076_400, b"\x10" * 100, False
                            )
                        )
                    else:
                        server._audio_broadcaster.taps(STAGE_RX_POST_DSP).feed(
                            np.ones(8192, dtype=np.int16).tobytes()
                        )
                    message = await ws.receive(timeout=2)
                    assert decode_scope_frame_v2(message.data).source == source_id
                assert attempts == 1
                available = True
                await ws.send_str(
                    encode_scope_subscription(
                        Subscription(
                            "iq_fft", None, View(14_064_000, 14_084_000), 100, 20
                        )
                    )
                )
                assert (await ws.receive_json(timeout=2))["type"] == "granted"
                assert provider.is_open
                assert server._sdr_status_payload()["reasonCode"] == "binding_missing"
                provider.pump(4)
                await await_until(
                    lambda: server._sdr_status_payload()["lastError"] is None
                )
        await await_until(lambda: not provider.is_open)
    finally:
        await server.stop()


@pytest.mark.realtime(reason="local simulator and real stopped radio poller")
@pytest.mark.parametrize("cancelled_close", [False, True])
@pytest.mark.timeout(20)
async def test_server_shutdown_retires_real_radio_subscription_after_poller_stop(
    cancelled_close, monkeypatch
):
    from rigplane.radio import IcomRadio
    from rigplane_testkit.icom.scope_control import (
        ScopeControlSimulator as MockIcomRadio,
    )

    sim = MockIcomRadio(scope_stream=True)
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model="IC-7610",
    )
    await radio.connect()
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    stopping = None
    closing = None
    await server.start()
    futures = []
    put_ordered = server.command_queue.put_ordered

    def record_command(command, **kwargs):
        if kwargs.get("future") is not None:
            futures.append(kwargs["future"])
        return put_ordered(command, **kwargs)

    monkeypatch.setattr(server.command_queue, "put_ordered", record_command)
    try:
        handler = ScopeHandler(Socket(), server)
        server.register_scope_handler(handler)
        await handler._handle_control(
            encode_scope_subscription(
                Subscription("radio", 0, View(14_090_000, 14_110_000), 100, 10)
            )
        )
        assert handler._streams
        provider = FakeIqSource(center_freq_hz=14_100_000, sample_rate_hz=48_000)
        from rigplane.sdr.scope_source import IqFftSource

        server.scope_hub.register("test-iq", IqFftSource(provider, start_worker=False))
        await handler._handle_control(
            encode_scope_subscription(
                Subscription("test-iq", None, View(14_090_000, 14_110_000), 100, 10)
            )
        )
        poller = server._radio_poller
        poll_task = poller._task
        poller.stop()
        await asyncio.gather(poll_task, return_exceptions=True)
        if cancelled_close:
            source = server.scope_hub._sources["radio"]
            await source.lock.acquire()
            closing = asyncio.create_task(handler._unsubscribe())
            await await_until(lambda: not handler._streams)
            closing.cancel()
            source.lock.release()
        restore = AsyncMock(wraps=poller.restore_scope_after_shutdown)
        monkeypatch.setattr(poller, "restore_scope_after_shutdown", restore)
        stopping = asyncio.create_task(server.stop())
        done, _ = await asyncio.wait({stopping}, timeout=3)
        assert stopping in done, (
            "shutdown waited forever on the stopped scope-command consumer"
        )
        await stopping
        if closing is not None:
            await await_until(closing.done, timeout=1)
            assert closing.done(), (
                "cancelled unsubscribe retained its shielded queue wait"
            )
            await asyncio.gather(closing, return_exceptions=True)
        assert not handler._streams
        assert not provider.is_open
        assert server._server is None
        assert not server._bg_tasks
        assert not server.command_queue.has_commands
        assert not server._radio_scope_source._active
        assert not radio.scope_session().active
        assert not server._radio_scope_session.enabled
    finally:
        # Recover the old implementation's blocked queue wait after the RED assertion.
        for future in futures:
            if not future.done():
                future.set_exception(RuntimeError("test shutdown recovery"))
        if stopping is not None:
            await asyncio.gather(stopping, return_exceptions=True)
        else:
            await server.stop()
        if closing is not None:
            await asyncio.gather(closing, return_exceptions=True)
        await radio.disconnect()
        await sim.stop()


@pytest.mark.timeout(10)
async def test_scope_restore_cannot_restart_state_broadcasts_during_shutdown(
    virtual_clock, monkeypatch
):
    server = WebServer(None)
    server._radio_scope_session = MagicMock(spec=ScopeSession, active=True)
    poller = MagicMock(spec=RadioPoller)
    server._radio_poller = poller

    monkeypatch.setattr(web_server, "time", SimpleNamespace(monotonic=virtual_clock))
    server._last_state_broadcast = virtual_clock()

    async def restore():
        # CI-V replies can still trigger a state update during scope restore.
        server._on_radio_state_change("freq_changed", {"freq": 14_100_000})

    poller.restore_scope_after_shutdown.side_effect = restore
    try:
        server._on_radio_state_change("freq_changed", {"freq": 14_000_000})
        pending_broadcast = server._pending_state_broadcast_task
        assert pending_broadcast is not None
        await virtual_clock.elapse(0)
        assert not pending_broadcast.done()

        await server.stop()

        poller.restore_scope_after_shutdown.assert_awaited_once()
        assert pending_broadcast.done()
        assert not server._bg_tasks
    finally:
        # Reap the leaked timer when running the regression on the old code.
        pending = tuple(server._bg_tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.parametrize("pending_stage", [0, 1, 2])
@pytest.mark.timeout(10)
async def test_shutdown_cancels_pending_replacement_view_at_each_command_stage(
    pending_stage, virtual_clock, monkeypatch
):
    from rigplane.web.radio_poller import PttOff
    from rigplane.runtime.scope_session import ScopeState
    from rigplane.scope.models import FollowView
    from rigplane.profiles import resolve_radio_profile
    from _scope_session_fake import attach_scope_session

    radio = _scope_radio()
    radio.profile = resolve_radio_profile(model="IC-7610")
    session = attach_scope_session(radio, initial=ScopeState(False, False, 0, 0, 2))
    server = WebServer(radio, WebConfig(radio_model="IC-7610"))
    source = server.scope_hub._sources["radio"].plugin
    listener = MagicMock()
    listener.wait_closed = AsyncMock()
    server._server = listener
    events = []
    futures = []
    replacement_commands = []
    replacing = False
    restoring = False

    async def step(name):
        if replacing and not restoring:
            replacement_commands.append(name)
            future = asyncio.get_running_loop().create_future()
            futures.append(future)
            if len(replacement_commands) <= pending_stage:
                future.set_result(None)
            await future

    async def fixed(**kwargs):
        await step("fixed_edge")

    async def edge(value):
        await step("edge")

    async def mode(value):
        await step("mode")

    radio.set_scope_fixed_edge.side_effect = fixed
    radio.set_scope_edge.side_effect = edge
    radio.set_scope_mode.side_effect = mode
    poller = MagicMock()
    poller.stop.side_effect = lambda: events.append("poller-stopped")

    async def drain(*, timeout):
        assert events[-1] == "client-teardown"
        entries = server.command_queue.drain_entries()
        assert any(isinstance(entry.command, PttOff) for entry in entries)
        events.append("tx-drain")

    async def restore():
        nonlocal restoring
        assert events[-1] == "tx-drain"
        restoring = True
        await session.set_inputs(ready=True, tx=False)
        await session.flush_pending_restore()  # as the real poller does
        assert not session.restoring
        events.append("scope-restored")

    poller.drain_tx_safety_commands = AsyncMock(side_effect=drain)
    poller.restore_scope_after_shutdown = AsyncMock(side_effect=restore)
    server._radio_poller = poller
    handler = ScopeHandler(Socket(), server)
    server.register_scope_handler(handler)
    request = encode_scope_subscription(
        Subscription("radio", 0, FollowView("vfo", 25000), 100, 10)
    )
    await handler._handle_control(request)
    assert handler._streams, handler._ws.text
    server.command_queue.drain_entries()
    poller.stop()
    replacing = True
    request = encode_scope_subscription(
        Subscription("radio", 0, View(14_200_000, 14_300_000), 100, 10)
    )
    replacement = asyncio.create_task(handler._handle_control(request))

    async def client():
        try:
            await replacement
            await asyncio.Event().wait()
        finally:
            server.command_queue.put_ordered(PttOff())
            events.append("client-teardown")

    client_task = asyncio.create_task(client())
    server._client_tasks.add(client_task)
    stopping = None
    try:
        await virtual_clock.elapse(0)
        assert not replacement.done()
        assert (
            replacement_commands == ["fixed_edge", "edge", "mode"][: pending_stage + 1]
        )
        pending = futures[-1]
        assert not pending.done()
        stopping = asyncio.create_task(server.stop())
        await virtual_clock.elapse(0.5)
        assert stopping.done(), "pending replacement view prevented shutdown drain"
        await stopping
        assert pending.cancelled()
        assert replacement.done()
        assert client_task.done()
        assert len(replacement_commands) == pending_stage + 1
        assert all(future.done() for future in futures)
        assert not server.command_queue.has_commands
        assert not handler._streams
        assert not source._active
        assert not source._callbacks
        assert not server._radio_scope_session.enabled
        assert server._server is None
        listener.close.assert_called_once()
        listener.wait_closed.assert_awaited_once()
        assert events[-3:] == ["client-teardown", "tx-drain", "scope-restored"]
    finally:
        for future in futures:
            if not future.done():
                future.set_exception(RuntimeError("test shutdown recovery"))
        if stopping is None:
            stopping = asyncio.create_task(server.stop())
        await virtual_clock.elapse(0)
        await asyncio.gather(stopping, client_task, replacement, return_exceptions=True)
