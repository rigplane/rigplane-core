"""The hub IQ source composes existing RF-follow and TX policy."""

import asyncio
from dataclasses import dataclass

import pytest

from rigplane.core.tx_observation import OBSERVED_PTT_PATH
from rigplane.core.tx_observation import ObservedPtt
from rigplane.profiles import resolve_radio_profile
from rigplane.scope import ScopeFrame
from rigplane.scope.models import FollowView, Subscription, View
from rigplane.sdr import runtime as sdr_runtime
from rigplane.sdr.fake import FakeIqSource
from rigplane.sdr.runtime import register_source_kind
from rigplane.sdr.types import (
    IQ_FAILURE_MESSAGES,
    IqDisplayConfig,
    IqRetune,
    IqSourceFacts,
    SdrConfig,
    SoapySourceSpec,
)
from rigplane.testing.timing import await_until
from rigplane.web.protocol import decode_scope_frame_v2
from rigplane.web.server import WebConfig, WebServer
from test_audio_scope_dispatch import _seed_audio_facts
from test_web_server_coverage import _store_observation


@dataclass(frozen=True)
class _RegisteredSourceSpec:
    kind: str = "test-web"


def test_web_config_derives_soapy_source_spec() -> None:
    config = SdrConfig(device_args="driver=fake")

    assert WebConfig(sdr_config=config).iq_source == SoapySourceSpec(config)


def test_web_config_rejects_mismatched_soapy_source_config() -> None:
    with pytest.raises(ValueError, match="iq_source"):
        WebConfig(
            sdr_config=SdrConfig(device_args="driver=one"),
            iq_source=SoapySourceSpec(SdrConfig(device_args="driver=two")),
        )


async def test_registered_source_kind_builds_iq_scope_provider() -> None:
    provider = FakeIqSource(sample_rate_hz=48_000)
    spec = _RegisteredSourceSpec()
    register_source_kind(spec.kind, lambda received: provider)
    try:
        server = WebServer(
            None,
            WebConfig(
                radio_model="IC-7610",
                scope_source="sdr",
                iq_source=spec,  # type: ignore[arg-type]
            ),
        )

        subscription = await server.scope_hub.subscribe(
            Subscription("iq_fft", None, View(14_090_000, 14_110_000), 1024, 20)
        )
        try:
            assert server._iq_scope_source._provider is provider
            assert provider.is_open
        finally:
            await subscription.close()
    finally:
        sdr_runtime._SOURCE_KINDS.pop(spec.kind, None)


def make_server(provider, *, model="IC-705", invert=False, port=None):
    profile = resolve_radio_profile(model=model)
    profile_lan = profile.iq_lan
    spec = (
        sdr_runtime.parse_iq_source_spec(
            profile_lan.protocol, {"host": "127.0.0.1", **profile_lan.wire_params()}
        )
        if profile_lan
        else SoapySourceSpec(SdrConfig("driver=fake", sample_rate_hz=48_000))
    )
    server = WebServer(
        None,
        WebConfig(
            **({} if port is None else {"host": "127.0.0.1", "port": port}),
            radio_model=model,
            scope_source="sdr",
            iq_source=spec,
            iq_display=IqDisplayConfig(12_000, 0 if profile_lan else 1000, invert),
            iq_source_factory=lambda config: provider,
        ),
    )
    _seed_audio_facts(server, frequency=14_100_000)
    return server


@pytest.mark.parametrize("model", ["IC-705", "FT-991A", "G7250"])
async def test_iq_seed_precedes_open_and_updates_without_control_clients(
    virtual_clock, monkeypatch, model
):
    profile = resolve_radio_profile(model=model)
    lan = profile.iq_lan
    facts = (
        IqSourceFacts("slaved", lan.center_offset_hz, lan.usable_bandwidth_hz)
        if lan
        else None
    )
    provider = FakeIqSource(center_freq_hz=0, sample_rate_hz=48_000, facts=facts)
    server = make_server(provider, model=model)
    display_offset = 0 if lan else 1000
    server.command_state_store.apply_current(
        _store_observation(
            OBSERVED_PTT_PATH, ObservedPtt.ON, at=virtual_clock(), max_age=1
        )
    )
    opened = []
    original_open = provider.open

    def open_provider():
        opened.append((provider.center_freq_hz, server._iq_scope_source.tx_frozen))
        original_open()

    monkeypatch.setattr(provider, "open", open_provider)
    subscription = await server.scope_hub.subscribe(
        Subscription("iq_fft", None, View(14_090_000, 14_110_000), 1024, 20)
    )
    try:
        assert len(opened) == 1
        capture_center, tx_frozen_at_open = opened[0]
        assert capture_center > 0
        assert tx_frozen_at_open is True
        if lan is not None:
            assert capture_center == 14_100_000 + lan.center_offset_hz
        source = server._iq_scope_source
        assert source.active and source.tx_frozen
        target = source.resolve_view(FollowView("vfo", 20_000))
        assert (target.start_hz + target.end_hz) / 2 == 14_100_000 + display_offset
        assert provider.center_freq_hz != 14_100_000 + display_offset
        assert server._sdr_status_payload()["txFrozen"] is True
        assert server._sdr_status_payload()["state"] == "starting"
        server.command_state_store.apply_current(
            _store_observation(
                OBSERVED_PTT_PATH, ObservedPtt.OFF, at=virtual_clock(), max_age=1
            )
        )
        server._broadcast_state_update()
        assert not server._control_event_queues
        assert source.tx_frozen
        await virtual_clock.elapse(0.31)
        assert not source.tx_frozen
        _seed_audio_facts(server, frequency=14_101_000)
        server._last_state_broadcast = asyncio.get_running_loop().time()
        server._broadcast_state_update()
        shifted = source.resolve_view(FollowView("vfo", 20_000))
        assert (shifted.start_hz + shifted.end_hz) / 2 == 14_101_000 + display_offset
        if lan is not None:
            assert provider.center_freq_hz == 14_101_000 + lan.center_offset_hz
    finally:
        await subscription.close()
    assert not provider._is_open and not source.active
    assert source._timer is None


@pytest.mark.parametrize(
    "model,invert",
    [
        ("IC-705", False),
        ("FT-991A", True),
        ("G7250", False),
    ],
)
async def test_iq_full_capture_follow_rf_and_configured_inversion(model, invert):
    lan = resolve_radio_profile(model=model).iq_lan
    facts = (
        IqSourceFacts("slaved", lan.center_offset_hz, lan.usable_bandwidth_hz)
        if lan
        else None
    )
    provider = FakeIqSource(
        center_freq_hz=0,
        sample_rate_hz=48_000,
        tones=((-lan.center_offset_hz if lan else 6000, -6),),
        noise_floor_dbfs=-100,
        facts=facts,
    )
    server = make_server(provider, model=model, invert=invert)
    server.scope_hub
    source = server._iq_scope_source
    assert source is not None
    frames = []
    detach = source.on_frame(frames.append)
    subscription = await server.scope_hub.subscribe(
        Subscription("iq_fft", None, FollowView("vfo", 20_000), 1024, 20)
    )
    try:
        assert provider.center_freq_hz > 0
        view = subscription.granted.view
        display_offset = 0 if lan else 1000
        assert (view.start_hz + view.end_hz) / 2 == 14_100_000 + display_offset
        if lan is not None:
            assert provider.center_freq_hz == 14_100_000 + lan.center_offset_hz
        provider.pump(8)
        await await_until(lambda: any(frame.pixels for frame in frames), timeout=2)
        frame = next(frame for frame in frames if frame.pixels)
        assert frame.coverage.end_hz - frame.coverage.start_hz == 48_000
        assert (frame.coverage.start_hz + frame.coverage.end_hz) / 2 == (
            provider.center_freq_hz
        )
        peak = max(range(len(frame.pixels)), key=frame.pixels.__getitem__)
        peak_hz = frame.coverage.start_hz + (peak + 0.5) * 48_000 / len(frame.pixels)
        tone_hz = -lan.center_offset_hz if lan else 6000
        expected = provider.center_freq_hz + (-tone_hz if invert else tone_hz)
        assert abs(peak_hz - expected) < 300
    finally:
        detach()
        await subscription.close()
    assert not provider._is_open


async def test_iq_status_tracks_current_session_frames_and_staleness(virtual_clock):
    provider = FakeIqSource(center_freq_hz=0, sample_rate_hz=48_000)
    server = make_server(provider)
    request = Subscription("iq_fft", None, View(14_090_000, 14_110_000), 1024, 20)
    subscription = await server.scope_hub.subscribe(request)
    source = server._iq_scope_source
    try:
        assert server._sdr_status_payload()["state"] == "starting"
        frame = ScopeFrame(0, 0, 14_080_000, 14_128_000, bytes(689), False)
        source._emit(frame)
        assert server._sdr_status_payload()["state"] == "streaming"
        await virtual_clock.elapse(2.01)
        assert server._sdr_status_payload()["state"] == "reconnecting"
        source._emit(frame)
        assert server._sdr_status_payload()["state"] == "streaming"
    finally:
        await subscription.close()
    assert server._sdr_status_payload()["state"] == "disabled"
    await virtual_clock.elapse(0.1)
    subscription = await server.scope_hub.subscribe(request)
    try:
        assert server._sdr_status_payload()["state"] == "starting"
    finally:
        await subscription.close()


async def test_iq_status_does_not_classify_cancelled_start_as_error(monkeypatch):
    provider = FakeIqSource(center_freq_hz=0, sample_rate_hz=48_000)
    server = make_server(provider)

    def cancel_open():
        raise asyncio.CancelledError

    monkeypatch.setattr(provider, "open", cancel_open)
    with pytest.raises(asyncio.CancelledError):
        await server.scope_hub.subscribe(
            Subscription("iq_fft", None, View(14_090_000, 14_110_000), 1024, 20)
        )
    assert server._sdr_status_payload()["state"] == "disabled"
    assert server._sdr_status_payload()["lastError"] is None


async def test_iq_status_counts_actual_overflow_blocks_and_resets():
    provider = FakeIqSource(center_freq_hz=0, sample_rate_hz=48_000)
    server = make_server(provider)
    request = Subscription("iq_fft", None, View(14_090_000, 14_110_000), 1024, 20)
    subscription = await server.scope_hub.subscribe(request)
    try:
        provider.set_overflow(True)
        provider.pump(2)
        provider.set_overflow(False)
        provider.pump(1)
        assert server._sdr_status_payload()["overflowCount"] == 2
    finally:
        await subscription.close()
    subscription = await server.scope_hub.subscribe(request)
    try:
        assert server._sdr_status_payload()["overflowCount"] == 0
    finally:
        await subscription.close()


async def test_iq_status_retains_open_error_until_successful_retry(
    monkeypatch, virtual_clock
):
    provider = FakeIqSource(center_freq_hz=0, sample_rate_hz=48_000)
    server = make_server(provider)

    def fail_open():
        raise RuntimeError("device unavailable")

    monkeypatch.setattr(provider, "open", fail_open)
    subscription = await server.scope_hub.subscribe(
        Subscription("iq_fft", None, View(14_090_000, 14_110_000), 1024, 20)
    )
    try:
        status = server._sdr_status_payload()
        assert status["state"] == "error"
        assert status["reasonCode"] == "unknown"
        assert not server._iq_scope_source.active
        await virtual_clock.elapse(0)
        monkeypatch.undo()
        await virtual_clock.elapse(2.1)
        assert provider.is_open
        assert server._sdr_status_payload()["reasonCode"] == "unknown"
        server._iq_scope_source._emit(
            ScopeFrame(0, 0, 14_080_000, 14_128_000, bytes(689), False)
        )
        assert server._sdr_status_payload()["lastError"] is None
        assert decode_scope_frame_v2(await subscription.receive()).source == "iq_fft"
    finally:
        await subscription.close()
    assert server._sdr_status_payload()["lastError"] is None
    assert server._sdr_status_payload()["state"] == "disabled"


async def test_iq_status_exposes_provider_detail_and_preserves_typed_message():
    provider = FakeIqSource(center_freq_hz=0, sample_rate_hz=48_000)
    provider.failure_reason = "unknown"
    provider.failure_detail = "RuntimeError: sdrplay_api_Open failed: service offline"
    server = make_server(provider)
    subscription = await server.scope_hub.subscribe(
        Subscription("iq_fft", None, View(14_090_000, 14_110_000), 1024, 20)
    )
    try:
        status = server._sdr_status_payload()
        assert status["reasonCode"] == "unknown"
        assert status["failureDetail"] == provider.failure_detail
        assert status["message"] == provider.failure_detail
        assert status["lastError"] == provider.failure_detail
        provider.failure_reason = "device_busy"
        status = server._sdr_status_payload()
        assert status["message"] == IQ_FAILURE_MESSAGES["device_busy"]
        assert status["failureDetail"] == provider.failure_detail
        provider.failure_reason = None
        provider.failure_detail = None
        assert server._sdr_status_payload()["failureDetail"] is None
    finally:
        await subscription.close()


async def test_tagged_iq_fft_grant_is_settled_before_any_frame():
    """MOR-4532: a tagged iq_fft subscription through the real scope
    WebSocket, real IqFftSource over a fake IQ provider: the first message
    is the grant, echoing requestSeq and already settled."""
    import aiohttp

    from rigplane.web.protocol import decode_scope_granted, encode_scope_subscription

    server = make_server(FakeIqSource(sample_rate_hz=48_000), port=0)
    await server.start()
    port = server._server.sockets[0].getsockname()[1]
    try:
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(f"http://127.0.0.1:{port}/api/v1/scope") as ws:
                await ws.send_str(
                    encode_scope_subscription(
                        Subscription(
                            "iq_fft",
                            None,
                            View(14_090_000, 14_110_000),
                            1024,
                            20,
                            request_seq=7,
                        )
                    )
                )
                message = await ws.receive(timeout=5)
                assert message.type == aiohttp.WSMsgType.TEXT, message
                grant = decode_scope_granted(message.data)
                assert (grant.request_seq, grant.request_state) == (7, "settled")
    finally:
        await server.stop()


async def test_external_retune_moves_the_follow_view_without_writing_back():
    provider = FakeIqSource(sample_rate_hz=48_000)
    server = make_server(provider, model="FT-991A")
    follow = FollowView("vfo", 12_000)
    subscription = await server.scope_hub.subscribe(
        Subscription("iq_fft", None, follow, 1024, 20)
    )
    try:
        provider.retune_externally(IqRetune(14_200_000, "USB"))
        await await_until(lambda: server._sdr_status_payload()["externalMode"] == "USB")
        server._update_iq_radio_state()
        view = server._iq_scope_source.resolve_view(follow)
        assert (view.start_hz + view.end_hz) / 2 == 14_200_000
        assert provider.center_freq_hz == 14_200_000
        assert server._sdr_status_payload()["externalCenterHz"] == 14_200_000
    finally:
        await subscription.close()
