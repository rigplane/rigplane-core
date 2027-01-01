"""One browser receives from a simulated IC-7110 over USB and Wi-Fi (MOR-7005, MOR-7006).

The real server and the real serial radio run on the simulator, which is
synthetic: no IC-7110 has been on the bench. While one browser holds the
audio and the panorama WebSocket open, the state document follows the dial
and the S-meter of MAIN (in dB over S9), the sound frames carry the simulated tone, and
nothing that could key the radio is on the wire.
"""

from __future__ import annotations

import asyncio
import json
import struct
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import aiohttp
import pytest

from rigplane.backends.config import LanBackendConfig
from rigplane.backends.factory import create_radio
from rigplane.scope.models import FollowView, Subscription
from rigplane.testing.timing import await_until
from rigplane.web.protocol import (
    AUDIO_CODEC_PCM16,
    AUDIO_HEADER_SIZE,
    MSG_TYPE_AUDIO_RX,
    decode_scope_frame_v2,
    encode_scope_subscription,
)
from rigplane_testkit.icom.scope_control import ScopeControlSimulator
from rigplane_testkit.usb_audio import SimulatedRadioUsbAudioBackend
from tests.runtime.test_scope_session_review import web
from tests.test_ic7110_usb_audio import (
    _FREQ_MAIN,
    _SIM_AUDIO_DEVICE,
    _profile_fake,
    _radio_for,
)

pytestmark = [
    pytest.mark.realtime(reason="real server, WebSocket and sound-thread seams"),
    pytest.mark.timeout(90),
    pytest.mark.usefixtures("no_web_scope_grace"),
]

# Ends a stuck run only; every wait is for a real event.
_STUCK_S = 25.0
_FREQ_LATER = 14_100_000


async def _state_when(
    client: aiohttp.ClientSession, base: str, ready: Callable[[dict[str, Any]], bool]
) -> dict[str, Any]:
    """The first ``/api/v1/state`` document that *ready* accepts."""
    state: dict[str, Any] = {}
    try:
        async with asyncio.timeout(_STUCK_S):
            while True:
                async with client.get(base + "/api/v1/state") as response:
                    state = await response.json()
                if ready(state):
                    return state
                await asyncio.sleep(0.05)
    except TimeoutError:
        raise AssertionError(f"state never got there: {state.get('main')}") from None


async def _next_binary(ws: aiohttp.ClientWebSocketResponse) -> bytes:
    """The next binary frame; text control messages must not be errors."""
    while True:
        message = await ws.receive(timeout=_STUCK_S)
        if message.type is aiohttp.WSMsgType.TEXT:
            assert json.loads(message.data).get("type") != "error", message.data
            continue
        assert message.type is aiohttp.WSMsgType.BINARY, message
        return bytes(message.data)


def _samples(frame: bytes) -> tuple[int, ...]:
    """One sound frame as the browser plays it: by the header, not by guess."""
    kind, codec, _, rate, channels, frame_ms = struct.unpack(
        "<BBHHBB", frame[:AUDIO_HEADER_SIZE]
    )
    assert (kind, codec) == (MSG_TYPE_AUDIO_RX, AUDIO_CODEC_PCM16)
    assert (rate, channels, frame_ms) == (480, 1, 20)
    pcm = frame[AUDIO_HEADER_SIZE:]
    assert len(pcm) == 1920  # 20 ms at 48 kHz, one channel
    return struct.unpack("<960h", pcm)


def _tone_hz(samples: tuple[int, ...]) -> float:
    """The pitch of a tone, from the distance between its rising edges."""
    edges = [i for i in range(1, len(samples)) if samples[i - 1] < 0 <= samples[i]]
    return 48_000 * (len(edges) - 1) / (edges[-1] - edges[0])


@pytest.mark.parametrize("device_channels", [1, 2])
async def test_one_browser_gets_state_meter_panorama_and_sound(
    device_channels: int,
) -> None:
    fake = _profile_fake()
    fake.s_meter = 120
    # Whether the radio's sound device has one channel or two is unknown.
    backend = SimulatedRadioUsbAudioBackend(
        replace(_SIM_AUDIO_DEVICE, input_channels=device_channels)
    )
    backend.bind_usb_presence(fake)
    radio = _radio_for(fake, backend)
    await radio.connect()
    try:
        async with web(radio) as (_, client, base, protocols, _control):
            async with (
                client.ws_connect(base + "/api/v1/audio", protocols=protocols) as audio,
                client.ws_connect(base + "/api/v1/scope", protocols=protocols) as scope,
            ):
                await audio.send_json(
                    {
                        "type": "audio_start",
                        "direction": "rx",
                        "preferred_rx_codec": "pcm16",
                    }
                )
                await scope.send_str(
                    encode_scope_subscription(
                        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20, 1)
                    )
                )
                heard = _samples(await _next_binary(audio))
                assert max(abs(sample) for sample in heard) > 1000
                assert _tone_hz(heard) == pytest.approx(1000, rel=0.02)

                seen = decode_scope_frame_v2(await _next_binary(scope))
                assert seen.pixels
                assert seen.coverage_start_hz < _FREQ_MAIN < seen.coverage_end_hz

                await _state_when(
                    client,
                    base,
                    lambda state: (
                        state["main"]["freqHz"] == _FREQ_MAIN
                        and state["main"]["mode"] == "USB"
                        and state["main"]["sMeter"] == 0
                    ),
                )

                # The operator turns the dial and the signal drops.
                fake.frequency_hz = _FREQ_LATER
                fake.s_meter = 40
                await _state_when(
                    client,
                    base,
                    lambda state: (
                        state["main"]["freqHz"] == _FREQ_LATER
                        and state["main"]["sMeter"] == -36
                    ),
                )
                async with asyncio.timeout(_STUCK_S):
                    while True:
                        seen = decode_scope_frame_v2(await _next_binary(scope))
                        if seen.coverage_start_hz < _FREQ_LATER < seen.coverage_end_hz:
                            break
                assert any(_samples(await _next_binary(audio)))
        assert await await_until(
            lambda: not any(stream.running for stream in backend.rx_streams),
            timeout=_STUCK_S,
        )
    finally:
        await radio.disconnect()

    bodies = [raw[4:-1] for raw in fake.wire_frames]
    # 1C 00 is PTT: only the release (value 00) may ever be written.
    assert [
        body
        for body in bodies
        if body[:2] == b"\x1c\x00" and body[2:] not in (b"", b"\x00")
    ] == []
    assert not [body for body in bodies if body[:1] == b"\x17"]  # CW text
    assert fake.ptt is False


async def test_one_browser_gets_the_same_over_wifi() -> None:
    """State, S-meter, panorama and sound through the network backend.

    The waves are the simulator's recorded IC-7610 sweeps with this radio's
    address: they prove the one-part network framing, not this radio's picture.
    """
    sim = ScopeControlSimulator(
        radio_addr=0xBA,
        enable_audio=True,
        scope_stream=True,
        capture_civ_frames=True,
        capture_tx_audio=True,
    )
    sim._scope_13 = 0x00  # noqa: SLF001 - one panorama, MAIN (27 13, 27 12)
    await sim.start()
    radio = create_radio(
        LanBackendConfig(
            host="127.0.0.1",
            port=sim.control_port,
            username="ic7110",
            password="ic7110",
            model="IC-7110",
        )
    )
    await radio.connect()
    try:
        async with web(radio) as (_, client, base, protocols, _control):
            async with (
                client.ws_connect(base + "/api/v1/audio", protocols=protocols) as audio,
                client.ws_connect(base + "/api/v1/scope", protocols=protocols) as scope,
            ):
                await audio.send_json(
                    {
                        "type": "audio_start",
                        "direction": "rx",
                        "preferred_rx_codec": "pcm16",
                    }
                )
                await scope.send_str(
                    encode_scope_subscription(
                        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20, 1)
                    )
                )
                sound = await _next_binary(audio)
                assert sound[0] == MSG_TYPE_AUDIO_RX
                assert sound[4:7] == b"\xe0\x01\x01"  # 480 x 100 Hz, one channel
                seen = decode_scope_frame_v2(await _next_binary(scope))
                assert seen.pixels
                assert seen.coverage_start_hz < seen.coverage_end_hz
                await _state_when(
                    client,
                    base,
                    lambda state: (
                        state["main"]["freqHz"] == _FREQ_MAIN
                        and state["main"]["mode"] == "USB"
                        and state["main"]["sMeter"] == 0
                    ),
                )
                sim._frequency = _FREQ_LATER  # noqa: SLF001 - the dial moves
                await _state_when(
                    client, base, lambda state: state["main"]["freqHz"] == _FREQ_LATER
                )
            assert await await_until(
                lambda: not radio.scope_session().active, timeout=_STUCK_S
            )
    finally:
        await radio.disconnect()
        await sim.stop()

    bodies = {bytes(frame[4:-1]) for frame in sim.civ_frames_received}
    # 1C 00 is PTT: only the release (value 00) may ever be written.
    assert b"\x1c\x00\x01" not in bodies
    assert not [body for body in bodies if body[:1] == b"\x17"]  # CW text
    assert sim.audio_tx_frames == []
