"""MOR-6689: the simulated radio USB sound device follows the radio's USB.

The backend is bound to a serial fake; the fake's own ``usb_vanish`` /
``usb_reappear`` then unlists the sound device and kills its open capture
the way a pulled USB sound card dies (no more frames, the stream object
still reads as running), and lists it again on return. While present the
capture delivers non-silent PCM on its own, so no test injects frames.
"""

from __future__ import annotations

import asyncio

import pytest

from rigplane.audio.backend import AudioDeviceId, AudioDeviceInfo
from rigplane_testkit.serial import CivSerialFake
from rigplane_testkit.usb_audio import SimulatedRadioUsbAudioBackend
from rigplane_testkit.yaesu import FakeCatRadio

pytestmark = pytest.mark.realtime(
    reason="the simulated sound device delivers frames on a real thread cadence"
)

_DEVICE = AudioDeviceInfo(
    id=AudioDeviceId(7),
    name="Simulated Radio USB Audio",
    input_channels=1,
    output_channels=1,
    default_samplerate=48_000,
)


def _backend() -> SimulatedRadioUsbAudioBackend:
    return SimulatedRadioUsbAudioBackend(_DEVICE)


async def _frames_until(stream_frames: list[bytes], count: int) -> None:
    await asyncio.wait_for(
        _wait_for_frames(stream_frames, count), timeout=5.0
    )


async def _wait_for_frames(frames: list[bytes], count: int) -> None:
    while len(frames) < count:
        await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_capture_delivers_non_silent_frames_while_present() -> None:
    backend = _backend()
    stream = backend.open_rx(_DEVICE.id, sample_rate=48_000, channels=1, frame_ms=20)
    frames: list[bytes] = []
    await stream.start(frames.append)
    try:
        await _frames_until(frames, 2)
        assert all(frame and any(frame) for frame in frames)
        assert all(len(frame) == 960 * 2 for frame in frames)
    finally:
        await stream.stop()


@pytest.mark.asyncio
async def test_vanish_unlists_device_and_kills_the_open_capture() -> None:
    backend = _backend()
    stream = backend.open_rx(_DEVICE.id, sample_rate=48_000, channels=1, frame_ms=20)
    frames: list[bytes] = []
    await stream.start(frames.append)
    await _frames_until(frames, 1)

    backend.usb_vanish()

    assert backend.list_devices() == []
    with pytest.raises(ValueError, match="Unknown device id"):
        backend.open_rx(_DEVICE.id, sample_rate=48_000, channels=1, frame_ms=20)
    # The pulled card's capture still reads as running but never delivers
    # again (the production silence path, not an error callback).
    assert stream.running
    delivered = len(frames)
    await asyncio.sleep(0.15)
    assert len(frames) == delivered
    await stream.stop()

    backend.usb_reappear()

    assert [device.id for device in backend.list_devices()] == [_DEVICE.id]
    fresh = backend.open_rx(_DEVICE.id, sample_rate=48_000, channels=1, frame_ms=20)
    fresh_frames: list[bytes] = []
    await fresh.start(fresh_frames.append)
    try:
        await _frames_until(fresh_frames, 1)
        assert any(fresh_frames[0])
    finally:
        await fresh.stop()


@pytest.mark.asyncio
async def test_serial_fake_vanish_drives_the_sound_device() -> None:
    backend = _backend()
    fake = CivSerialFake()
    backend.bind_usb_presence(fake)

    fake.usb_vanish(at=0.0)
    await asyncio.sleep(0.05)
    assert backend.list_devices() == []
    assert backend.usb_present is False

    fake.usb_reappear(after=0.0)
    await asyncio.sleep(0.05)
    assert [device.id for device in backend.list_devices()] == [_DEVICE.id]
    assert backend.usb_present is True


@pytest.mark.asyncio
async def test_cat_fake_vanish_drives_the_sound_device() -> None:
    backend = _backend()
    fake = FakeCatRadio()
    backend.bind_usb_presence(fake)
    await fake.start()
    try:
        fake.usb_vanish()
        assert fake.vanished is True
        assert backend.list_devices() == []

        fake.usb_reappear()
        assert fake.vanished is False
        assert [device.id for device in backend.list_devices()] == [_DEVICE.id]
    finally:
        await fake.stop()
