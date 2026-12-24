"""Probes: a keyed transmission whose audio never carries modulation (MOR-5829).

They record what the server does TODAY, per case: how many frames reach the
fake radio, when the operator is told, and what the support report keeps. A
probe that pins a silent case is a map of the gap, not a wanted behaviour:
the fix for that gap is expected to change it.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from test_web_audio_tx_drop_notify import (
    _CapturingServer,
    _make_handler,
    _SessionLanRadio,
    _start_tx,
    _stop_tx,
    _tx_frame,
)
from test_web_audio_tx_drop_notify import (  # noqa: F401 - pytest fixture
    local_channels as local_channels,
)
from test_web_audio_tx_drop_notify import (  # noqa: F401 - pytest fixture
    remote_channels as remote_channels,
)

from rigplane.web.handlers.audio import AudioBroadcaster
from rigplane.web.protocol import AUDIO_CODEC_PCM16

_FRAME_BYTES = 960 * 2
_TONE = b"\x00\x20" * 960
_SILENCE = b"\x00" * _FRAME_BYTES


class _Case:
    def __init__(self, channels: Any, tx_gate: Any = None) -> None:
        self.radio = _SessionLanRadio()
        self.server = _CapturingServer()
        self.broadcaster = AudioBroadcaster(None)
        self.facts: list[Any] = []
        self.broadcaster.record_tx_stream = self.facts.append  # type: ignore[method-assign]
        self.handler, self.ws = _make_handler(
            self.radio,
            opus_to_pcm=lambda data: data,
            channels=channels,
            server=self.server,
            broadcaster=self.broadcaster,
            tx_gate=tx_gate,
        )
        # As the server gives every audio channel its own source object.
        self.handler._controller_audio_source = object()

    async def send(self, pcm: bytes, count: int) -> None:
        for _ in range(count):
            await self.handler._handle_tx_audio(_tx_frame(AUDIO_CODEC_PCM16, pcm))

    @property
    def codes(self) -> set[Any]:
        return {note["code"] for note in self.server.sent}


@pytest.fixture
def channels(local_channels: Any) -> Any:  # noqa: F811
    return local_channels


async def test_control_a_tone_reaches_the_radio(channels: Any) -> None:
    case = _Case(channels)
    await _start_tx(case.handler)
    await case.send(_TONE, 50)
    await _stop_tx(case.handler)

    assert case.radio.pushed == [_TONE] * 50
    assert case.codes == set()


async def test_no_frames_is_said_only_when_the_transmission_ends(channels: Any) -> None:
    case = _Case(channels)
    await _start_tx(case.handler)
    assert case.codes == set()
    await _stop_tx(case.handler)

    assert case.radio.pushed == []
    assert case.codes == {"txAudioNoFrames"}
    assert case.facts[0]["frames_received"] == 0


async def test_frames_of_silence_are_not_said_and_leave_no_mark(channels: Any) -> None:
    case = _Case(channels)
    await _start_tx(case.handler)
    await case.send(_SILENCE, 500)
    await _stop_tx(case.handler)

    assert case.radio.pushed == [_SILENCE] * 500
    assert case.codes == set()
    # The report counts the frames; nothing in it tells silence from speech.
    assert case.facts[0]["frames_received"] == case.facts[0]["frames_pushed"] == 500


async def test_frames_that_stop_in_the_middle_are_not_said(channels: Any) -> None:
    case = _Case(channels)
    await _start_tx(case.handler)
    await case.send(_TONE, 20)
    await _stop_tx(case.handler)

    assert len(case.radio.pushed) == 20
    assert case.codes == set()
    # No duration beside the count: 20 frames of a long key look like a short key.
    assert case.facts[0]["frames_received"] == 20
    assert not [key for key in case.facts[0] if "duration" in key]


async def test_frames_withheld_by_the_gate_are_not_said(channels: Any) -> None:
    async def closed() -> bool:
        return False

    case = _Case(channels, tx_gate=closed)
    await _start_tx(case.handler)
    await case.send(_TONE, 100)
    await _stop_tx(case.handler)

    assert case.radio.pushed == []
    assert case.codes == set()
    assert case.facts[0]["frames_received"] == 100
    assert case.facts[0]["frames_pushed"] == 0


async def test_an_armed_channel_that_never_transmits_blames_the_browser(
    channels: Any,
) -> None:
    """A digital-mode bridge opens TX once and sends frames only while keyed.

    Its channel closing without one frame raises the same toast on the page's
    control channels, although no browser microphone was involved.
    """
    case = _Case(channels)
    await _start_tx(case.handler)
    await case.handler._stop_tx(reason="handler exit", suppress_errors=True)

    assert case.codes == {"txAudioNoFrames"}
    assert {note["session_id"] for note in case.server.sent} == {
        "controller-test-native",
        "controller-test-browser",
    }


async def test_the_second_audio_channel_of_a_remote_session_is_refused(
    remote_channels: Any,  # noqa: F811
) -> None:
    """One audio channel per remote station may transmit: page or bridge.

    The refusal is a frame on the refused socket only. Its frames are then
    ignored without a count, a toast or a support-report entry.
    """
    page = _Case(remote_channels)
    await _start_tx(page.handler)

    second = remote_channels.ctrl.attach(
        remote_channels.key, "auxiliary", "controller-test-bridge"
    )
    bridge = _Case(replace(remote_channels, audio=second))
    await _start_tx(bridge.handler)
    await bridge.send(_TONE, 50)
    await bridge.handler._stop_tx(reason="handler exit", suppress_errors=True)

    assert [frame.get("message") for frame in bridge.ws.sent] == [
        "controller_audio_busy"
    ]
    assert bridge.radio.pushed == []
    assert bridge.codes == set()
    assert bridge.facts == []
    await _stop_tx(page.handler)
