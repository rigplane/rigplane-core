"""Scope lifecycle failures must not take down unrelated web services."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import numpy as np
import pytest

from rigplane.audio.bus import STAGE_RX_POST_DSP
from rigplane.audio.scope_source import AudioFftSource
from rigplane.backends.ic7300.serial import Ic7300SerialRadio
from rigplane.core.types import AudioCodec
from rigplane.profiles import resolve_radio_profile
from rigplane.runtime.radio_scope_source import RadioScopeSource
from rigplane.runtime.scope_session import ScopeSession
from rigplane.scope import ScopeFrame
from rigplane.scope.models import Subscription, View
from rigplane.sdr.fake import FakeIqSource
from rigplane.sdr.types import SdrConfig
from rigplane.testing.timing import await_until
from rigplane.web import server as web_server
from rigplane.web.handlers.audio import AudioBroadcaster
from rigplane.web.handlers.scope import ScopeHandler, scope_source_caps
from rigplane.web.protocol import decode_scope_frame_v2, encode_scope_subscription
from rigplane.web.scope_sources import WebScopePcmTap
from rigplane.web.radio_poller import RadioPoller
from rigplane.web.server import WebConfig, WebServer

from test_audio_scope_dispatch import _seed_audio_facts
from test_handlers_coverage import _RelayRadio
from test_web_capability_guards import _make_radio
from tests.web.test_scope_hub_channel import Socket, Writer
from tests.web.test_sdr_scope_source import _run_cmd_web
from test_web_server import _addr
from test_web_server_coverage import _scope_radio


@pytest.mark.parametrize("model", ["IC-705", "IC-7300", "IC-7610"])
def test_scope_capabilities_without_loop_or_scope_session(model):
    with pytest.raises(RuntimeError, match="no running event loop"):
        asyncio.get_running_loop()
    radio = _make_radio(model, caps={"scope"})
    assert not hasattr(radio, "scope_session")
    factory = MagicMock(side_effect=AssertionError("capabilities built an IQ provider"))
    server = WebServer(
        radio,
        WebConfig(
            radio_model=model,
            sdr_config=SdrConfig("fake"),
            sdr_source_factory=factory,
        ),
    )
    tap = WebScopePcmTap(server)
    server._audio_scope_source = AudioFftSource(tap, tap.facts, fps=13)
    fixture = Path(__file__).parents[1] / "fixtures/scope-span-capabilities.json"
    expected = json.loads(fixture.read_text())
    expected["scopeSources"] += ["audio_fft", "iq_fft"]
    expected["scopeDefaultSourceId"] = "iq_fft"
    for source_id, fps in (("audio_fft", 13), ("iq_fft", 30)):
        expected["scopeSourceCaps"][source_id] = {
            "resolution": "view" if source_id == "iq_fft" else "fixed",
            "spanChoicesHz": [],
            "minSpanHz": 1_000 if source_id == "iq_fft" else None,
            "maxSpanHz": None,
            "maxFps": fps,
        }

    assert server._scope_source_capabilities(server._get_profile()) == expected
    assert server._scope_hub is None
    assert server._radio_scope_source is None
    assert server._radio_scope_session is None
    assert server._iq_scope_source is None
    factory.assert_not_called()


@pytest.mark.parametrize("model", ["IC-705", "IC-7300", "IC-7610"])
async def test_scope_capabilities_match_sources_registered_later(model):
    radio = _scope_radio()
    factory = MagicMock(return_value=FakeIqSource(sample_rate_hz=48_000))
    server = WebServer(
        radio,
        WebConfig(
            radio_model=model,
            sdr_config=SdrConfig("fake", sample_rate_hz=48_000),
            sdr_source_factory=factory,
        ),
    )
    tap = WebScopePcmTap(server)
    server._audio_scope_source = AudioFftSource(tap, tap.facts, fps=13)
    before = server._scope_source_capabilities(server._get_profile())
    assert server._scope_hub is None
    radio.scope_session.assert_not_called()
    radio.on_scope_data.assert_not_called()
    factory.assert_not_called()

    hub = server.scope_hub
    assert hub.source_ids() == ("radio", "audio_fft", "iq_fft")
    iq_caps = before["scopeSourceCaps"]["iq_fft"]
    assert iq_caps["maxSpanHz"] is None
    iq_caps["maxSpanHz"] = (
        22_798  # 48 kS/s: half the band minus the LO spike and margin
    )
    assert before["scopeSourceCaps"] == scope_source_caps(hub)
    assert server._scope_source_capabilities(server._get_profile()) == before
    radio.scope_session.assert_called_once_with()
    radio.on_scope_data.assert_called_once_with(server._radio_scope_source.feed_frame)
    factory.assert_called_once_with(server._config.sdr_config)

    hub.register("extra_audio", AudioFftSource(tap, tap.facts, fps=7))
    assert server._scope_source_capabilities(server._get_profile())[
        "scopeSourceCaps"
    ] == scope_source_caps(hub)


@pytest.mark.parametrize("with_iq", [False, True], ids=["radio-only", "radio-and-iq"])
async def test_capabilities_publish_registered_scope_source_caps_over_http(with_iq):
    config = WebConfig(
        host="127.0.0.1",
        port=0,
        radio_model="IC-7300",
        sdr_config=SdrConfig("fake", sample_rate_hz=48_000) if with_iq else None,
        sdr_source_factory=lambda _: FakeIqSource(
            center_freq_hz=14_100_000, sample_rate_hz=48_000
        ),
    )
    server = WebServer(
        Ic7300SerialRadio(device="/dev/null", audio_codec=AudioCodec.OPUS_1CH), config
    )
    expected_sources = {"radio", "iq_fft"} if with_iq else {"radio"}
    assert set(server.scope_hub.source_ids()) == expected_sources
    server._server = await asyncio.start_server(server._accept_client, config.host, 0)
    try:
        host, port = _addr(server)
        async with aiohttp.ClientSession() as client:
            async with client.get(
                f"http://{host}:{port}/api/v1/capabilities"
            ) as response:
                assert response.status == 200
                payload = await response.json()
        assert isinstance(payload["scopeFeatures"], list)
        assert payload["scopeFeatures"] == ["ext"]
        assert isinstance(payload["scopeSourceCaps"], dict)
        assert set(payload["scopeSourceCaps"]) == expected_sources
        for source_id, caps in payload["scopeSourceCaps"].items():
            registered = server.scope_hub.capabilities(source_id)
            assert set(caps) == {
                "resolution",
                "spanChoicesHz",
                "minSpanHz",
                "maxSpanHz",
                "maxFps",
            }
            assert isinstance(caps["resolution"], str)
            assert caps["resolution"] in ("fixed", "view")
            assert isinstance(caps["spanChoicesHz"], list)
            assert all(type(span) in (int, float) for span in caps["spanChoicesHz"])
            assert caps["spanChoicesHz"] == list(registered.span_choices_hz)
            for key in ("minSpanHz", "maxSpanHz"):
                assert caps[key] is None or type(caps[key]) in (int, float)
            assert type(caps["maxFps"]) in (int, float)
            assert caps["maxFps"] == registered.max_fps
        assert payload["span_choices_hz"] == list(
            server.scope_hub.capabilities("radio").span_choices_hz
        )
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


async def _receive_grant(ws, earlier):
    """Await the grant; a queued frame of an earlier subscription may precede it."""
    while (message := await ws.receive(timeout=2)).type == aiohttp.WSMsgType.BINARY:
        assert decode_scope_frame_v2(message.data).source in earlier
    assert json.loads(message.data)["type"] == "granted"


async def test_optional_sdr_factory_failure_keeps_http_radio_audio_and_retries():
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
            radio_model="IC-7610",
            sdr_config=SdrConfig("fake", sample_rate_hz=48_000),
            sdr_source_factory=factory,
        ),
    )
    writer = Writer()
    radio = RadioScopeSource(resolve_radio_profile(model="ic7610"), writer)
    server._audio_broadcaster = AudioBroadcaster(_RelayRadio())
    _seed_audio_facts(server)
    # MOR-5865: the granted window runs to the PCM Nyquist, so a tap names
    # its sample rate, as the server's own tap does.
    tap = WebScopePcmTap(server, sample_rate=48000)
    server._audio_scope_source = AudioFftSource(tap, tap.facts, fft_size=2048)
    await server.start()
    assert (
        server._sdr_status_payload()["lastError"] == "optional SDR binding unavailable"
    )
    server.scope_hub.register("radio", radio)
    try:
        host, port = _addr(server)
        async with aiohttp.ClientSession() as client:
            async with client.get(
                f"http://{host}:{port}/api/v1/capabilities"
            ) as response:
                assert response.status == 200
            async with client.ws_connect(f"http://{host}:{port}/api/v1/scope") as ws:
                for source_id, receiver in [("radio", 0), ("audio_fft", None)]:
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
                    await _receive_grant(ws, {"radio"} - {source_id})
                    if source_id == "radio":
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
                await _receive_grant(ws, {"radio", "audio_fft"})
                assert provider.is_open
                assert server._sdr_status_payload()["lastError"] is None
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
        # The poller is stopped, so shutdown must not queue a command and wait for
        # its future: nobody would complete it. That is the verdict. The time
        # limit only ends a hung run: a stalled host is slow, not wrong.
        await await_until(
            lambda: stopping.done() or bool(futures),
            timeout=15,
            description="server shutdown to finish",
        )
        assert not futures, "shutdown queued a command for the stopped poller"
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
