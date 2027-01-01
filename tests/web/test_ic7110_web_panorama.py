"""The IC-7110 panorama through the real server and WebSocket (MOR-7005).

A receive-only radio is watched as it is: the browser asks for a wider view,
gets the radio's own window, and the only writes on the wire are the two flag
writes the profile admits, put back when the last viewer leaves.
"""

from __future__ import annotations

import asyncio

import aiohttp
import pytest

from rigplane.scope.models import FollowView, Subscription
from rigplane.testing.timing import await_until
from rigplane.web.protocol import decode_scope_frame_v2, encode_scope_subscription
from tests.runtime.test_scope_session_review import web
from tests.test_ic7110_simulator import (
    _ALLOWED_SCOPE_BODIES,
    _FREQ_MAIN,
    _FREQ_SUB,
    _profile_fake,
    _radio_for,
)

pytestmark = [
    pytest.mark.realtime(reason="real server and WebSocket seams"),
    pytest.mark.timeout(60),
    pytest.mark.usefixtures("no_web_scope_grace"),
]

# Ends a stuck run only; every wait is for a real event.
_STUCK_S = 25.0
_PTT_OFF = bytes.fromhex("1C0000")


@pytest.mark.parametrize(
    ("receiver", "tuned"), [(0, _FREQ_MAIN), (1, _FREQ_SUB)], ids=["MAIN", "SUB"]
)
async def test_browser_sees_the_radios_own_window(receiver: int, tuned: int) -> None:
    fake = _profile_fake()
    fake.sub_frequency_hz = _FREQ_SUB
    fake.set_scope_shown_receiver(receiver)
    fake.set_scope_panel(False)
    radio = _radio_for(fake)
    await radio.connect()
    try:
        async with web(radio) as (_, client, base, protocols, _control):
            url = base + "/api/v1/scope"
            async with client.ws_connect(url, protocols=protocols) as ws:
                await ws.send_str(
                    encode_scope_subscription(
                        Subscription(
                            "radio",
                            receiver,
                            FollowView("vfo", 100_000),
                            475,
                            20,
                            request_seq=1,
                        )
                    )
                )
                frames = []
                while len(frames) < 2:
                    message = await ws.receive(timeout=_STUCK_S)
                    if message.type is aiohttp.WSMsgType.TEXT:
                        assert '"type":"error"' not in message.data
                        continue
                    assert message.type is aiohttp.WSMsgType.BINARY, message
                    frames.append(decode_scope_frame_v2(message.data))
                for frame in frames:
                    assert frame.pixels
                    assert (frame.coverage_start_hz, frame.coverage_end_hz) == (
                        tuned - 2_500,
                        tuned + 2_500,
                    )
            assert await await_until(
                lambda: not radio.scope_session().active, timeout=_STUCK_S
            )
            assert await radio.get_scope_session_state() == (False, False)
    finally:
        await radio.disconnect()

    sent = {raw[4:-1] for raw in fake.wire_frames}
    assert sent <= _ALLOWED_SCOPE_BODIES | {_PTT_OFF}, [
        body.hex() for body in sent - _ALLOWED_SCOPE_BODIES
    ]
    assert fake.ptt is False


async def test_browser_learns_that_sub_is_shown_in_fixed_mode() -> None:
    """The wave frame reaches the browser without its mode; the state document
    names it, so a fresh viewer does not centre a fixed window on the dial."""
    fake = _profile_fake()
    fake.sub_frequency_hz = _FREQ_SUB
    fake.set_scope_shown_receiver(1)
    window = (_FREQ_SUB - 20_000, _FREQ_SUB + 80_000)
    fake.set_scope_mode(1, 1, window_hz=window)
    radio = _radio_for(fake)
    await radio.connect()
    try:
        async with web(radio) as (_, client, base, protocols, _control):
            url = base + "/api/v1/scope"
            async with client.ws_connect(url, protocols=protocols) as ws:
                await ws.send_str(
                    encode_scope_subscription(
                        Subscription("radio", 1, FollowView("vfo", 100_000), 475, 20)
                    )
                )
                controls: dict[str, object] = {}
                async with asyncio.timeout(_STUCK_S):
                    while (controls.get("receiver"), controls.get("mode")) != (1, 1):
                        message = await ws.receive()
                        if message.type is not aiohttp.WSMsgType.BINARY:
                            assert message.type is aiohttp.WSMsgType.TEXT, message
                            continue
                        frame = decode_scope_frame_v2(message.data)
                        assert (
                            frame.coverage_start_hz,
                            frame.coverage_end_hz,
                        ) == window
                        async with client.get(base + "/api/v1/state") as response:
                            controls = (await response.json())["scopeControls"]
    finally:
        await radio.disconnect()
