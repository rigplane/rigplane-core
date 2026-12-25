"""IQ zoom and managed passband exercised through HTTP and WS handlers.

tests/fixtures/scope-iq-replay/zoom-levels.{json,bin} are the shared
frontend/backend golden: the real server records them here (regenerate with
RIGPLANE_UPDATE_IQ_SCOPE_REPLAY=1) and SpectrumPanel.component.test.ts
replays the same documents through its mocked channel.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from rigplane.commands._frame import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.core.types import bcd_encode
from rigplane.runtime import _civ_rx
from rigplane.runtime.radio import IcomRadio
from rigplane.scope.models import FollowView, Subscription, View
from rigplane.sdr.fake import FakeIqSource
from rigplane.sdr.types import IqFailureReason, IqSourceFacts, SdrConfig
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web import server as server_module
from rigplane.web._delta_encoder import apply_delta
from rigplane.web.handlers.control import ControlHandler
from rigplane.web.handlers.scope import ScopeHandler
from rigplane.web.protocol import (
    decode_scope_frame_v2,
    encode_scope_subscription,
)
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.state_schema import SdrStatusPublic
from rigplane_testkit.scope_golden import scope_golden_document
from test_audio_scope_dispatch import _seed_audio_facts

from .test_iq_scope_wiring import make_server
from .test_s0_pipeline_endpoints import Channel, http

FIXTURES = Path(__file__).parents[1] / "fixtures" / "scope-iq-replay"
PASSBAND = FIXTURES / "g7250-passband.json"
DOCUMENT = FIXTURES / "zoom-levels.json"
FRAME = FIXTURES / "zoom-levels.bin"
TUNED_HZ = 14_100_000


def _subscribe(span_hz: int) -> dict:
    return json.loads(
        encode_scope_subscription(
            Subscription(
                "iq_fft",
                None,
                FollowView("vfo", span_hz),
                200,
                20,
                features=("ext",),
            )
        )
    )


@pytest.mark.timeout(10)
async def test_iq_zoom_levels_fixture_is_what_the_real_server_sends() -> None:
    provider = FakeIqSource(
        sample_rate_hz=50_402,
        tones=((15_000, -6),),
        noise_floor_dbfs=-100,
        block_size=8192,
    )
    server = make_server(provider, port=0)
    config = server._config.sdr_config
    assert config is not None
    server._config = replace(
        server._config,
        sdr_config=replace(config, sample_rate_hz=50_402, freq_offset_hz=0),
        iq_source=None,
    )
    server.scope_hub
    source = server._iq_scope_source
    assert source is not None
    source._start_worker = False
    initial_subscribe = _subscribe(100_000)
    subscribe = _subscribe(12_000)
    await server.start()
    try:
        port = server._server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        async with aiohttp.ClientSession() as client:
            async with client.get(f"{url}/api/v1/capabilities") as response:
                assert response.status == 200
                capabilities = await response.json()
            # Keep the actual endpoint's scope fragment, including negotiation.
            scope_capabilities = {
                key: capabilities[key]
                for key in (
                    "scopeSource",
                    "scopeSources",
                    "scopeDefaultSourceId",
                    "scopeFeatures",
                    "scopeSourceCaps",
                    "span_choices_hz",
                    "scopeConfig",
                    "sdrAvailable",
                )
            }
            assert scope_capabilities["scopeDefaultSourceId"] == "iq_fft"
            assert "ext" in scope_capabilities["scopeFeatures"]
            assert scope_capabilities["scopeSourceCaps"]["iq_fft"] == {
                "resolution": "view",
                "spanChoicesHz": [],
                "minSpanHz": 1_000,
                # 50_402 / 2 - 1201: half the capture, minus DC clearance.
                # The odd rate keeps the advertised maximum at exactly
                # 24_000 Hz, so one frontend zoom-in step halves it to the
                # recorded 12 kHz subscribe below.
                "maxSpanHz": 24_000,
                "maxFps": 30,
            }
            async with client.ws_connect(f"{url}/api/v1/scope") as ws:
                await ws.send_json(initial_subscribe)
                first = await ws.receive(timeout=5)
                assert first.type == aiohttp.WSMsgType.TEXT, first
                initial_grant = json.loads(first.data)
                assert initial_grant["type"] == "granted"
                # The 100 kHz follow demand clamps to the 24_000 Hz maximum
                # follow span around the 14_100_000 Hz VFO.
                assert initial_grant["view"] == {
                    "startHz": 14_088_000,
                    "endHz": 14_112_000,
                }
                # The capture still sits at the initial placement: the LO
                # half the 12 kHz default span plus the DC clearance below
                # the VFO (14_092_799), ± half the 50_402 Hz sample rate.
                assert initial_grant["coverage"] == {
                    "startHz": 14_067_598,
                    "endHz": 14_118_000,
                }
                # The widened demand retunes the capture: the LO moves to
                # half the maximum follow span plus the DC clearance behind
                # the VFO (14_100_000 - 12_000 - 1201). Wait for it so the
                # recorded frame is deterministic (a still-debounced retune
                # would be cancelled again by the narrowing subscribe below).
                await await_until(lambda: provider.center_freq_hz == 14_086_799)
                await ws.send_json(subscribe)
                reply = await ws.receive(timeout=5)
                assert reply.type == aiohttp.WSMsgType.TEXT, reply
                messages = [json.loads(reply.data)]
                assert messages[0]["type"] == "granted"
                assert messages[0]["view"] == {
                    "startHz": 14_094_000,
                    "endHz": 14_106_000,
                }
                assert messages[0]["width"] == 200
                provider.pump(1)
                source.producer.process_pending()
                while True:
                    message = await ws.receive(timeout=5)
                    if message.type == aiohttp.WSMsgType.BINARY:
                        wire = bytes(message.data)
                        decoded = decode_scope_frame_v2(wire)
                        # The first sequence belongs to the canonical fallback.
                        if decoded.seq > 1:
                            break
                        continue
                    assert message.type == aiohttp.WSMsgType.TEXT, message
                    messages.append(json.loads(message.data))
                assert decoded.source_id == "iq_fft"
                assert decoded.width == len(decoded.pixels) == 200
                assert decoded.levels is not None
                assert wire[2] & 0x08
                assert decoded.view_start_hz == decoded.coverage_start_hz == 14_094_000
                assert decoded.view_end_hz == decoded.coverage_end_hz == 14_106_000
                grant = messages[-1]
                assert grant["type"] == "granted"
                assert grant["view"] == {
                    "startHz": decoded.view_start_hz,
                    "endHz": decoded.view_end_hz,
                }
                document = {
                    "tunedHz": TUNED_HZ,
                    "capabilities": scope_capabilities,
                    "initialSubscribe": initial_subscribe,
                    "initialGrant": initial_grant,
                    "subscribe": subscribe,
                    "messages": messages,
                    "frame": scope_golden_document(decoded),
                }
    finally:
        await server.stop()
    assert not provider.is_open and not source.active
    if os.environ.get("RIGPLANE_UPDATE_IQ_SCOPE_REPLAY") == "1":
        FIXTURES.mkdir(parents=True, exist_ok=True)
        DOCUMENT.write_text(json.dumps(document, indent=2, allow_nan=False) + "\n")
        FRAME.write_bytes(wire)
        return
    assert document == json.loads(DOCUMENT.read_text())
    assert wire == FRAME.read_bytes()


PLACEMENT = FIXTURES / "placement-status.json"


class _FailableIqSource(FakeIqSource):
    """Fake provider that reports an asynchronous link failure, as a
    dropped SoapyRemote connection does through ``IqFailureSource``."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._failure: tuple[IqFailureReason, str] | None = None

    def fail(self, reason: IqFailureReason, detail: str) -> None:
        self._failure = (reason, detail)

    def recover(self) -> None:
        self._failure = None

    @property
    def failure_reason(self) -> IqFailureReason | None:
        return self._failure[0] if self._failure is not None else None

    @property
    def failure_detail(self) -> str | None:
        return self._failure[1] if self._failure is not None else None


@pytest.mark.timeout(20)
async def test_iq_placement_status_documents_are_what_the_real_server_sends() -> None:
    """MOR-5509: placement statuses through the real control channel.

    One real journey — real WebServer, real /api/v1/ws control channel
    negotiated with the browser's ``?state_delta=2`` and decoded through
    the producer's own :func:`apply_delta` parser, the ``sdr`` leaf
    validated against :class:`SdrStatusPublic`, only the IQ hardware
    faked — covering an
    out-of-range frequency, a retune, the frame timeout, a provider
    failure reported on top of the still-stuck timeout, and the recovery
    on a fresh frame. The recorded ``sdr`` status documents are the
    shared replay for SpectrumPanel.component.test.ts (regenerate with
    RIGPLANE_UPDATE_IQ_SCOPE_REPLAY=1).
    """
    provider = _FailableIqSource(
        sample_rate_hz=48_000,
        block_size=8192,
        frequency_range=(1_000_000, 60_000_000),
    )
    server = make_server(provider, port=0)
    server.scope_hub
    source = server._iq_scope_source
    assert source is not None
    source._start_worker = False
    await server.start()
    documents = {}
    try:
        port = server._server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        async with aiohttp.ClientSession() as client:
            # The received state snapshot, maintained through the producer's
            # own delta parser — never rebuilt from wire keys by hand.
            snapshot: dict = {}

            async def next_status(control, predicate, timeout=6.0):
                nonlocal snapshot
                loop = asyncio.get_running_loop()
                deadline = loop.time() + timeout
                while True:
                    message = await control.receive(
                        timeout=max(0.1, deadline - loop.time())
                    )
                    assert message.type == aiohttp.WSMsgType.TEXT, message
                    document = json.loads(message.data)
                    if document.get("type") != "state_update":
                        continue
                    snapshot = apply_delta(snapshot, document["data"])
                    sdr = snapshot.get("sdr")
                    if sdr is not None and predicate(sdr):
                        # The replayed leaf is the producer's contract, not
                        # whatever happened to arrive on the wire.
                        return SdrStatusPublic.model_validate(sdr).model_dump()

            async with client.ws_connect(f"{url}/api/v1/ws?state_delta=2") as control:
                async with client.ws_connect(f"{url}/api/v1/scope") as scope:
                    await scope.send_json(_subscribe(12_000))
                    reply = await scope.receive(timeout=5)
                    assert reply.type == aiohttp.WSMsgType.TEXT, reply
                    assert json.loads(reply.data)["type"] == "granted"
                    # The initial placement parks the LO half the 12 kHz
                    # span plus the DC clearance below the follow target
                    # (the VFO plus the 1 kHz configured offset).
                    assert provider.center_freq_hz == 14_093_799

                    # The VFO leaves the provider's tunable range.
                    _seed_audio_facts(server, frequency=500_000)
                    server._update_iq_radio_state()
                    documents["out_of_range"] = await next_status(
                        control, lambda sdr: sdr["frequencyInRange"] is False
                    )
                    assert documents["out_of_range"]["retuneStatus"] is None

                    # Back in range, far enough that the capture must
                    # retune: the LO moves behind the new follow target
                    # and the placement waits for a frame at that centre.
                    _seed_audio_facts(server, frequency=14_113_000)
                    server._update_iq_radio_state()
                    documents["retuning"] = await next_status(
                        control, lambda sdr: sdr["retuneStatus"] == "retuning"
                    )
                    assert provider.center_freq_hz == 14_106_799

                    # No fresh frame at the requested centre: the waiting
                    # frame turns into the timeout.
                    documents["timeout"] = await next_status(
                        control, lambda sdr: sdr["retuneStatus"] == "timeout"
                    )

                    # The provider's link drops while the retune is still
                    # stuck: the failure reason rides the same sdr leaf
                    # next to the timeout, and the panel gives it
                    # precedence (MOR-5509).
                    provider.fail(
                        "remote_connection_refused",
                        "the SoapyRemote server refused the connection",
                    )
                    documents["provider_failure"] = await next_status(
                        control,
                        lambda sdr: sdr["reasonCode"] == "remote_connection_refused",
                    )
                    assert documents["provider_failure"]["retuneStatus"] == "timeout"

                    # The link recovers; a fresh frame at the requested
                    # centre clears both the reason and the retune wait.
                    provider.recover()
                    provider.pump(1)
                    source.producer.process_pending()
                    documents["recovery"] = await next_status(
                        control,
                        lambda sdr: (
                            sdr["retuneStatus"] is None
                            and sdr["reasonCode"] is None
                            and sdr["frequencyInRange"] is True
                        ),
                    )
    finally:
        await server.stop()
    assert not provider.is_open and not source.active
    if os.environ.get("RIGPLANE_UPDATE_IQ_SCOPE_REPLAY") == "1":
        PLACEMENT.write_text(json.dumps(documents, indent=2, allow_nan=False) + "\n")
        return
    assert documents == json.loads(PLACEMENT.read_text())


class _FactsAtOpenSource(FakeIqSource):
    """Publishes its measured facts only once opened, as Soapy does."""

    @property
    def facts(self) -> IqSourceFacts:
        return super().facts if self.is_open else IqSourceFacts()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("dc_blank_hz", "tone_offset_hz", "source_type"),
    [
        (500, 1_001, FakeIqSource),
        (500, 1_001, _FactsAtOpenSource),
        (None, 1_701, FakeIqSource),
    ],
)
async def test_iq_narrow_follow_tone_survives_the_effective_dc_blank(
    dc_blank_hz: int | None, tone_offset_hz: int, source_type: type[FakeIqSource]
) -> None:
    """Placement and FFT blanking consume the same effective DC blank.

    A retune parks the LO half the 1 kHz follow span plus the DC
    clearance behind the follow target. With the measured 500 Hz fact
    that is only 1,001 Hz away, so a renderer still blanking the default
    ±1,200 Hz would replace the tuned tone itself with the median; the
    default 1,200 Hz blank parks the LO 1,701 Hz away and stays visible
    either way. The tone sits at the follow target (the VFO plus the 1
    kHz configured offset), at the centre of the narrow follow view.
    """
    provider = source_type(
        sample_rate_hz=48_000,
        tones=((tone_offset_hz, -6),),
        noise_floor_dbfs=-100,
        block_size=8192,
        facts=None if dc_blank_hz is None else IqSourceFacts(dc_blank_hz=dc_blank_hz),
    )
    server = make_server(provider, port=0)
    server.scope_hub
    source = server._iq_scope_source
    assert source is not None
    source._start_worker = False
    subscribe = json.loads(
        encode_scope_subscription(
            Subscription(
                "iq_fft", None, FollowView("vfo", 1_000), 200, 20, features=("ext",)
            )
        )
    )
    await server.start()
    try:
        port = server._server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(f"{url}/api/v1/scope") as ws:
                await ws.send_json(subscribe)
                reply = await ws.receive(timeout=5)
                assert reply.type == aiohttp.WSMsgType.TEXT, reply
                grant = json.loads(reply.data)
                assert grant["type"] == "granted"
                # Follow target: VFO 14_100_000 + the 1 kHz offset.
                assert grant["view"] == {
                    "startHz": 14_100_500,
                    "endHz": 14_101_500,
                }
                # A 13 kHz VFO move can no longer fit the guarded capture
                # window, so the controller retunes the LO to half the
                # span plus the effective DC clearance behind the new
                # follow target (14_114_000).
                _seed_audio_facts(server, frequency=14_113_000)
                server._update_iq_radio_state()
                retuned_lo_hz = 14_114_000 - tone_offset_hz
                await await_until(
                    lambda: provider.center_freq_hz == retuned_lo_hz, timeout=2
                )
                provider.pump(3)
                source.producer.process_pending()
                view = {"startHz": 14_113_500, "endHz": 14_114_500}
                while True:
                    message = await ws.receive(timeout=5)
                    if message.type == aiohttp.WSMsgType.BINARY:
                        decoded = decode_scope_frame_v2(bytes(message.data))
                        # The first sequence belongs to the canonical fallback.
                        if (
                            decoded.seq > 1
                            and decoded.levels is not None
                            and (
                                decoded.view_start_hz,
                                decoded.view_end_hz,
                            )
                            == (view["startHz"], view["endHz"])
                        ):
                            break
                        continue
                    assert message.type == aiohttp.WSMsgType.TEXT, message
                assert decoded.source_id == "iq_fft"
                assert decoded.width == len(decoded.pixels) == 200
                # The tone at the follow target is the view's centre
                # column, far above the noise floor — not blanked as DC.
                top = max(decoded.pixels)
                plateau = [i for i, value in enumerate(decoded.pixels) if value == top]
                assert abs((plateau[0] + plateau[-1]) / 2 - 100) <= 6
                floor = sorted(decoded.pixels)[len(decoded.pixels) // 2]
                assert top - floor > 60
    finally:
        await server.stop()
    assert not provider.is_open and not source.active


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("sample_rate_hz", "max_span_hz"),
    [(48_000, 22_798), (50_402, 24_000)],
)
async def test_iq_zoom_and_levels_through_real_server(
    sample_rate_hz: int, max_span_hz: int
) -> None:
    vfo_hz = 14_100_000
    dc_clearance_hz = 1_201
    initial_lo_hz = vfo_hz - (6_000 + dc_clearance_hz)
    wide_lo_hz = vfo_hz - (max_span_hz // 2 + dc_clearance_hz)
    wide_view = {
        "startHz": vfo_hz - max_span_hz // 2,
        "endHz": vfo_hz + max_span_hz // 2,
    }
    provider = FakeIqSource(
        sample_rate_hz=sample_rate_hz,
        tones=((15_000, -6),),
        noise_floor_dbfs=-100,
        block_size=8192,
    )
    server = make_server(provider, port=0)
    config = server._config.sdr_config
    assert config is not None
    server._config = replace(
        server._config,
        sdr_config=replace(config, sample_rate_hz=sample_rate_hz, freq_offset_hz=0),
        iq_source=None,
    )
    server.scope_hub
    source = server._iq_scope_source
    assert source is not None
    source._start_worker = False
    initial_subscribe = _subscribe(100_000)
    subscribe = _subscribe(12_000)
    await server.start()
    try:
        port = server._server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        async with aiohttp.ClientSession() as client:
            async with client.get(f"{url}/api/v1/capabilities") as response:
                assert response.status == 200
                capabilities = await response.json()
            assert capabilities["scopeDefaultSourceId"] == "iq_fft"
            assert "ext" in capabilities["scopeFeatures"]
            assert capabilities["scopeSourceCaps"]["iq_fft"] == {
                "resolution": "view",
                "spanChoicesHz": [],
                "minSpanHz": 1_000,
                "maxSpanHz": max_span_hz,
                "maxFps": 30,
            }
            async with client.ws_connect(f"{url}/api/v1/scope") as ws:
                await ws.send_json(initial_subscribe)
                first = await ws.receive(timeout=5)
                assert first.type == aiohttp.WSMsgType.TEXT, first
                initial_grant = json.loads(first.data)
                assert initial_grant["type"] == "granted"
                assert initial_grant["view"] == wide_view
                assert initial_grant["coverage"] == {
                    "startHz": initial_lo_hz - sample_rate_hz // 2,
                    "endHz": initial_lo_hz + sample_rate_hz // 2,
                }
                await await_until(lambda: provider.center_freq_hz == wide_lo_hz)
                provider.pump(1)
                source.producer.process_pending()
                while True:
                    wide = await ws.receive(timeout=5)
                    if wide.type == aiohttp.WSMsgType.BINARY:
                        wide_frame = decode_scope_frame_v2(bytes(wide.data))
                        if wide_frame.levels is not None:
                            break
                    else:
                        assert wide.type == aiohttp.WSMsgType.TEXT, wide
                assert wide_frame.view_start_hz == wide_view["startHz"]
                assert wide_frame.view_end_hz == wide_view["endHz"]
                assert wide_frame.coverage_start_hz == wide_lo_hz + dc_clearance_hz
                assert wide_frame.coverage_end_hz == wide_view["endHz"]
                assert wide_frame.coverage_end_hz <= wide_lo_hz + sample_rate_hz // 2
                await ws.send_json(subscribe)
                zoom_view = {"startHz": 14_094_000, "endHz": 14_106_000}
                while True:
                    reply = await ws.receive(timeout=5)
                    assert reply.type == aiohttp.WSMsgType.TEXT, reply
                    grant = json.loads(reply.data)
                    assert grant["type"] == "granted"
                    if grant["view"] == zoom_view:
                        break
                assert grant["width"] == 200
                provider.pump(1)
                source.producer.process_pending()
                while True:
                    message = await ws.receive(timeout=5)
                    if message.type == aiohttp.WSMsgType.BINARY:
                        wire = bytes(message.data)
                        decoded = decode_scope_frame_v2(wire)
                        if decoded.levels is not None and (
                            decoded.view_start_hz,
                            decoded.view_end_hz,
                        ) == (zoom_view["startHz"], zoom_view["endHz"]):
                            break
                        continue
                    assert message.type == aiohttp.WSMsgType.TEXT, message
                assert decoded.source_id == "iq_fft"
                assert decoded.width == len(decoded.pixels) == 200
                assert decoded.levels is not None
                assert wire[2] & 0x08
                assert decoded.view_start_hz == decoded.coverage_start_hz == 14_094_000
                assert decoded.view_end_hz == decoded.coverage_end_hz == 14_106_000
    finally:
        await server.stop()
    assert not provider.is_open and not source.active


@pytest.mark.timeout(10)
async def test_iq_follow_demand_widening_retunes_the_provider() -> None:
    """MOR-5509 S2b: a follow-demand change re-evaluates the capture fit and
    retunes the provider, through the real /api/v1/scope WebSocket. The 1 kHz
    VFO move alone keeps the narrow demand inside the guard-banded capture
    window (a view shift, no retune); widening the follow demand past that
    boundary makes the same capture stop fitting, so the controller retunes
    the SDR and the streamed frames' coverage moves with it."""
    provider = FakeIqSource(
        sample_rate_hz=48_000,
        tones=((15_000, -6),),
        noise_floor_dbfs=-100,
        block_size=8192,
    )
    server = make_server(provider, port=0)
    server.scope_hub
    source = server._iq_scope_source
    assert source is not None
    source._start_worker = False
    await server.start()
    try:
        port = server._server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(f"{url}/api/v1/scope") as ws:
                await ws.send_json(_subscribe(12_000))
                reply = await ws.receive(timeout=5)
                assert reply.type == aiohttp.WSMsgType.TEXT, reply
                grant = json.loads(reply.data)
                assert grant["type"] == "granted"
                # Follow target: VFO 14_100_000 + the 1 kHz offset.
                assert grant["view"] == {
                    "startHz": 14_095_000,
                    "endHz": 14_107_000,
                }
                # Placement parks the LO half the 12 kHz span plus the
                # 1201 Hz DC clearance behind the follow target.
                assert provider.center_freq_hz == 14_093_799
                # A 1 kHz VFO move still fits the narrow demand inside the
                # capture window: a view shift, no retune.
                _seed_audio_facts(server, frequency=14_101_000)
                server._update_iq_radio_state()
                assert provider.center_freq_hz == 14_093_799
                # Widening the follow demand past the fit boundary retunes.
                # The widest follow span clamps to the maximum follow span:
                # half the 48 kHz capture minus the DC clearance, 22_798 Hz
                # around the 14_102_000 Hz follow target...
                await ws.send_json(_subscribe(24_000))
                reply = await ws.receive(timeout=5)
                assert reply.type == aiohttp.WSMsgType.TEXT, reply
                grant = json.loads(reply.data)
                assert grant["type"] == "granted"
                assert grant["view"] == {
                    "startHz": 14_090_601,
                    "endHz": 14_113_399,
                }
                # ...while the grant still reports the capture placed for
                # the narrow demand (LO 14_093_799 ± half the sample rate).
                assert grant["coverage"] == {
                    "startHz": 14_069_799,
                    "endHz": 14_117_799,
                }
                # The retune moves the LO to half the widened span plus the
                # DC clearance behind the follow target.
                await await_until(
                    lambda: provider.center_freq_hz == 14_089_400, timeout=2
                )
                provider.pump(1)
                source.producer.process_pending()
                while True:
                    message = await ws.receive(timeout=5)
                    if message.type == aiohttp.WSMsgType.BINARY:
                        decoded = decode_scope_frame_v2(bytes(message.data))
                        # The first sequence belongs to the canonical fallback.
                        if decoded.seq > 1:
                            break
                        continue
                    assert message.type == aiohttp.WSMsgType.TEXT, message
                assert decoded.source_id == "iq_fft"
                assert decoded.width == len(decoded.pixels) == 200
                # ...so the retuned capture now covers the whole widened
                # span: the rendered view itself widened by the retune.
                assert (decoded.view_start_hz, decoded.view_end_hz) == (
                    14_090_601,
                    14_113_399,
                )
                assert (decoded.coverage_start_hz, decoded.coverage_end_hz) == (
                    14_090_601,
                    14_113_399,
                )
    finally:
        await server.stop()
    assert not provider.is_open and not source.active


@pytest.mark.timeout(10)
async def test_iq_partial_pinned_view_render_spans_full_view() -> None:
    """A render covering only part of the pinned view is reprojected onto
    the complete requested view before publishing: pixels span the view,
    the intersection stays as coverage, uncovered columns stay zero."""
    provider = FakeIqSource(
        sample_rate_hz=48_000,
        tones=((18_000, -6),),
        noise_floor_dbfs=-100,
        block_size=8192,
    )
    server = make_server(provider, port=0)
    server.scope_hub
    source = server._iq_scope_source
    assert source is not None
    source._start_worker = False
    subscribe = json.loads(
        encode_scope_subscription(
            Subscription(
                "iq_fft",
                None,
                View(14_101_000, 14_121_000),
                200,
                20,
                features=("ext",),
            )
        )
    )
    await server.start()
    try:
        port = server._server.sockets[0].getsockname()[1]
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(f"http://127.0.0.1:{port}/api/v1/scope") as ws:
                await ws.send_json(subscribe)
                reply = await ws.receive(timeout=5)
                assert reply.type == aiohttp.WSMsgType.TEXT, reply
                grant = json.loads(reply.data)
                assert grant["type"] == "granted"
                assert grant["view"] == {
                    "startHz": 14_101_000,
                    "endHz": 14_121_000,
                }
                # The capture sits at the default placement: the LO half
                # the 12 kHz span plus the DC clearance below the VFO
                # (14_093_799), so it reaches 14_117_799 — still short of
                # the pinned view end.
                assert grant["coverage"] == {
                    "startHz": 14_101_000,
                    "endHz": 14_117_799,
                }
                provider.pump(1)
                source.producer.process_pending()
                while True:
                    message = await ws.receive(timeout=5)
                    if message.type == aiohttp.WSMsgType.BINARY:
                        decoded = decode_scope_frame_v2(bytes(message.data))
                        # The first sequence belongs to the canonical fallback.
                        if decoded.seq > 1:
                            break
                        continue
                    assert message.type == aiohttp.WSMsgType.TEXT, message
                assert decoded.source_id == "iq_fft"
                assert decoded.width == len(decoded.pixels) == 200
                assert decoded.levels is not None
                assert (decoded.view_start_hz, decoded.view_end_hz) == (
                    14_101_000,
                    14_121_000,
                )
                # Only [14_101_000, 14_117_799] is inside the capture.
                assert (decoded.coverage_start_hz, decoded.coverage_end_hz) == (
                    14_101_000,
                    14_117_799,
                )
                # The tone at 14_111_799 Hz (the placed LO 14_093_799 plus
                # the 18 kHz offset) belongs near pixel 108 of the requested
                # 20 kHz view (100 Hz per column), not near pixel 129 of the
                # covered 16_799 Hz interval.
                peak = max(range(len(decoded.pixels)), key=decoded.pixels.__getitem__)
                assert abs(peak - 108) <= 2
                # Coverage ends 1 Hz into column 167: column 168 onward is
                # outside the capture and stays zero.
                assert not any(decoded.pixels[168:])
    finally:
        await server.stop()
    assert not provider.is_open and not source.active


async def _capture_g7250_passband() -> dict:
    provider = FakeIqSource(sample_rate_hz=48_000, tones=((6000, -6),), block_size=8192)
    radio = IcomRadio("127.0.0.1", model="G7250")
    server = WebServer(
        radio,
        WebConfig(
            radio_model="G7250",
            scope_source="sdr",
            sdr_config=SdrConfig(device_args="driver=fake", sample_rate_hz=48_000),
            sdr_source_factory=lambda _config: provider,
        ),
    )
    clock = VirtualClock(start=1000.0)

    def receive(command: int, sub: int | None, data: bytes) -> None:
        radio._update_state_cache_from_frame(
            parse_civ_frame(
                build_civ_frame(
                    CONTROLLER_ADDR, radio._radio_addr, command, sub=sub, data=data
                )
            )
        )

    scope, control = Channel(), Channel()
    request = encode_scope_subscription(
        Subscription(
            "iq_fft", None, View(1_775_000, 1_900_000), 300, 20, features=("ext",)
        )
    )

    def states() -> list[dict]:
        return [
            document
            for text in control.text
            if (document := json.loads(text))["type"] == "state_update"
        ]

    with pytest.MonkeyPatch.context() as patch:
        clock.scope_to(patch, _civ_rx)
        clock.scope_to(patch, server_module)
        liveness = server_module.connection_liveness_payload
        patch.setattr(
            server_module,
            "connection_liveness_payload",
            lambda attached: liveness(attached, now=clock()),
        )
        patch.setattr(server_module, "webrtc_available", lambda: False)
        receive(0x07, None, bytes([0xD2, 0]))  # MAIN selected
        receive(0x03, None, bcd_encode(1_825_000))
        receive(0x04, None, bytes([1, 2]))  # USB, FIL2
        receive(0x1A, 0x06, bytes([0, 0]))  # DATA off (LIVE reply 2026-12-24)
        receive(0x1A, 0x03, bytes([28]))  # G7250 LAN width index for 2400 Hz
        server.scope_hub
        source = server._iq_scope_source
        assert source is not None
        source._start_worker = False
        caps = (await http(server, "/api/v1/capabilities")).response_json
        assert caps["scopeDefaultSourceId"] == "iq_fft"
        assert "filter_width_readback" in caps["capabilities"]

        scope_task = asyncio.create_task(ScopeHandler(scope, server).run())
        control_task = None
        try:
            scope.incoming.put_nowait(request)
            await await_until(lambda: scope.text)
            provider.pump(1)
            source.producer.process_pending()
            await await_until(lambda: scope.binary)
            wire = scope.binary[0]
            decoded = decode_scope_frame_v2(wire)
            assert decoded.source_id == "iq_fft" and decoded.receiver is None
            assert decoded.pixels and decoded.levels is not None
            messages = [json.loads(text) for text in scope.text]
            assert all(message["type"] == "granted" for message in messages)
            assert messages[-1]["view"] == {"startHz": 1_775_000, "endHz": 1_900_000}
            assert (decoded.view_start_hz, decoded.view_end_hz) == (
                1_775_000,
                1_900_000,
            )

            # Capture the control baseline with the IQ producer already streaming.
            control_task = asyncio.create_task(
                ControlHandler(
                    control,
                    None,
                    "test",
                    "G7250",
                    server=server,
                    leaf_state_deltas=True,
                ).run()
            )
            connected = (await await_until(states))[0]
            clock.advance(1.0)
            receive(0x03, None, bcd_encode(1_826_000))
            receive(0x1A, 0x03, bytes([28]))
            server._broadcast_state_update(force=True)
            confirmation = (await await_until(lambda: states()[1:]))[-1]
        finally:
            control.incoming.put_nowait(None)
            scope.incoming.put_nowait(None)
            try:
                await asyncio.gather(
                    scope_task, *([control_task] if control_task else [])
                )
            finally:
                await server.stop()

    assert not provider.is_open and not source.active
    baseline = connected["data"]["data"]
    confirmed = apply_delta(baseline, confirmation["data"])
    for state, frequency in ((baseline, 1_825_000), (confirmed, 1_826_000)):
        assert state["main"]["freqHz"] == frequency
        assert state["main"]["filterWidth"] == 2400
        assert state["fieldStatus"]["main.filterWidth"]["freshness"] == "fresh"
    # Keep the wire documents reproducible across recording runs.
    baseline["updatedAt"] = "2026-01-01T00:00:00+00:00"
    for change in confirmation["data"]["set"]:
        if change[0] == ["updatedAt"]:
            change[1] = "2026-01-01T00:00:01+00:00"
    return {
        "capabilities": caps,
        "connected": connected,
        "confirmation": confirmation,
        "subscribe": json.loads(request),
        "messages": messages,
        "wireHex": wire.hex(),
    }


@pytest.mark.timeout(10)
async def test_g7250_passband_fixture_is_what_the_real_iq_handlers_send() -> None:
    document = await _capture_g7250_passband()
    if os.environ.get("RIGPLANE_UPDATE_IQ_SCOPE_REPLAY") == "1":
        entries = [
            f"  {json.dumps(key)}: {json.dumps(value, allow_nan=False)}"
            for key, value in document.items()
        ]
        PASSBAND.write_text("{\n" + ",\n".join(entries) + "\n}\n")
        return
    assert document == json.loads(PASSBAND.read_text())
