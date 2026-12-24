"""A transmit sound that does not open in time is named to the client (MOR-6408).

The real USB driver on a fake audio backend whose output open never returns;
not hardware-verified. The frame only names the cause: the start still fails
and the socket still ends the way it did before.
"""

import asyncio
import threading

import pytest

from _portaudio_pool_helpers import drain_pool
from test_web_audio_tx_codec_negotiation import (
    _make_handler,
    _SessionLanRadio,
    _start_tx,
    _tx_frame,
)

from rigplane.audio import usb_driver
from rigplane.audio.backend import AudioDeviceId, AudioDeviceInfo, FakeAudioBackend
from rigplane.audio.usb_driver import (
    AudioCaptureOpenTimeoutError,
    AudioDeviceSelectionError,
    UsbAudioDriver,
)
from rigplane.web.handlers.audio import tx_open_timeout
from rigplane.web.protocol import AUDIO_CODEC_PCM16

TIMED_OUT = {
    "type": "error",
    "message": "audio_start: TX audio did not open in time",
    "direction": "tx",
    "reason": "open_timeout",
}


@pytest.fixture(autouse=True)
def _no_coreaudio_lookup(monkeypatch):
    monkeypatch.setattr(usb_driver, "_get_uid_map", lambda: {})


def _stuck_driver(gate: threading.Event) -> UsbAudioDriver:
    def device(index: int, name: str, inputs: int, outputs: int) -> AudioDeviceInfo:
        return AudioDeviceInfo(
            id=AudioDeviceId(index),
            name=name,
            input_channels=inputs,
            output_channels=outputs,
        )

    backend = FakeAudioBackend(
        [device(1, "USB Audio In", 1, 0), device(2, "USB Audio Out", 0, 1)]
    )
    backend.block_tx_open = gate.wait
    return UsbAudioDriver(
        backend=backend,
        rx_device="USB Audio In",
        tx_device="USB Audio Out",
        capture_open_timeout=0.05,
    )


@pytest.mark.realtime(reason="a worker thread blocked in the fake output open")
async def test_a_stuck_open_is_named_and_the_start_still_fails(caplog):
    gate = threading.Event()
    driver = _stuck_driver(gate)

    class Radio(_SessionLanRadio):
        async def start_tx(self) -> None:
            await driver.start_tx()

    radio = Radio()
    handler, ws = _make_handler(radio, opus_decode=True)
    subscription = await radio.audio_session.subscribe_rx("listener")
    try:
        with pytest.raises(AudioCaptureOpenTimeoutError):
            await _start_tx(handler)
        assert ws.sent == [TIMED_OUT]
        assert "did not open in time" in caplog.text
        assert handler._tx_active is False
        assert radio.audio_session.tx_demand == 0
    finally:
        gate.set()
        await subscription.release()
        await drain_pool()


async def test_the_first_frame_that_opens_the_sound_names_the_timeout_once():
    """Nobody listens, so the start is acknowledged before the sound opens."""

    class Radio(_SessionLanRadio):
        async def push_tx(self, audio_data: bytes) -> None:
            raise AudioCaptureOpenTimeoutError("TX capture open timed out")

    radio = Radio()
    handler, ws = _make_handler(radio, opus_decode=True)
    await _start_tx(handler)
    assert ws.messages("error") == []

    for _ in range(3):
        await handler._handle_tx_audio(_tx_frame(AUDIO_CODEC_PCM16, b"voice"))

    assert ws.messages("error") == [TIMED_OUT]
    # The transmission itself is untouched.
    assert handler._tx_active is True
    assert radio.audio_session.tx_demand == 1
    await handler._handle_control({"type": "audio_stop", "direction": "tx"})


@pytest.mark.parametrize(
    "exc",
    [
        AudioDeviceSelectionError(
            "x", detail_reason="no_tx_device", missing_direction="tx"
        ),
        RuntimeError("open timed out"),
        asyncio.TimeoutError(),
    ],
)
def test_only_the_typed_open_timeout_gets_the_frame(exc):
    assert tx_open_timeout(exc) is None
