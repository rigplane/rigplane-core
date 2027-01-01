"""Receive audio over USB for the IC-7110, on the simulator (MOR-7005, part C).

The IC-7110 has never been on the bench: everything here is synthetic and
says so. The USB CI-V fake plays the radio (``rigplane_testkit/sim/
profiles/ic7110.toml``) while :class:`SimulatedRadioUsbAudioBackend`
plays its sound device.

Every expected wire byte below is a hand-written literal (controller E0,
radio BA), never computed from ``rigs/ic7110.toml`` or built with the
product's own encoder. CI-V waits run on the repository's virtual clock;
the simulated tone arrives on a real thread, so frames are awaited with
``await_until`` on a real deadline.

The browser end (sound, panorama and state through the real server) is in
``tests/web/test_ic7110_web_receive.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import struct
from collections.abc import Coroutine, Iterator
from pathlib import Path
from typing import Any

import pytest

from rigplane import RadioConnectionState
from rigplane.audio.backend import AudioDeviceId, AudioDeviceInfo
from rigplane.audio.usb_driver import AudioDeviceConfig, UsbAudioDriver
from rigplane.backends import _icom_serial_base
from rigplane.backends.ic9700.serial import Ic9700SerialRadio
from rigplane.backends.icom7610.drivers import serial_civ_link
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.core import civ as civ_module
from rigplane.core.radio_protocol import RadioIdentityStatus
from rigplane.profiles import get_radio_profile
from rigplane.runtime import _civ_rx
from rigplane.runtime.tx_interlock import TxInterlockRefusal
from rigplane.testing.timing import (
    VirtualClock,
    await_until,
    await_until_released,
    virtual_clock,
)
from rigplane_testkit.serial import CivSerialFake, civ_serial
from rigplane_testkit.usb_audio import SimulatedRadioUsbAudioBackend

REPO_ROOT = Path(__file__).resolve().parents[1]
IC7110_PROFILE = REPO_ROOT / "rigplane_testkit" / "sim" / "profiles" / "ic7110.toml"

_ADDR = 0xBA
_FROM_CONTROLLER = 0xE0
_DEVICE = "civ-serial-fake"  # synthetic node name; no real path is opened

_FREQ_MAIN = 14_074_000

_SIM_AUDIO_DEVICE = AudioDeviceInfo(
    id=AudioDeviceId(7),
    name="IC-7110 Simulated USB Audio",
    input_channels=1,
    output_channels=1,
    default_samplerate=48_000,
)


def _profile_fake() -> CivSerialFake:
    """The fake built from the tier-C simulation profile."""
    return CivSerialFake.from_profile(REPO_ROOT, IC7110_PROFILE)


@contextlib.contextmanager
def _virtual_backend_time(
    monkeypatch: pytest.MonkeyPatch, clock: VirtualClock
) -> Iterator[None]:
    """Run the serial connect path on ``clock`` instead of the wall clock."""
    with monkeypatch.context() as scoped:
        for module in (
            _icom_serial_base,
            serial_civ_link,
            _civ_rx,
            civ_module,
            civ_serial,
        ):
            clock.scope_to(scoped, module)
            scoped.setattr(module, "asyncio", asyncio)
        yield


def _radio_for(
    fake: CivSerialFake, backend: SimulatedRadioUsbAudioBackend
) -> Ic9700SerialRadio:
    """The CLI's serial construction with the fakes behind both seams.

    The sound device is opened by explicit operator choice (both
    directions name the simulated device), so no USB topology is read —
    the hermetic path ``_select_devices_bounded`` takes when the profile
    declares no ``[usb]`` ids and the operator chose the devices.
    """
    driver = UsbAudioDriver(
        AudioDeviceConfig(
            rx_device=_SIM_AUDIO_DEVICE.name,
            tx_device=_SIM_AUDIO_DEVICE.name,
            sample_rate=48_000,
            channels=1,
            frame_ms=20,
        ),
        serial_port=_DEVICE,
        # rigs/ic7110.toml declares no [usb] section: no VID:PID proof.
        usb_identity=None,
        backend=backend,
    )
    link = SerialCivLink(
        device=_DEVICE, open_serial_connection=fake.open_serial_connection
    )
    radio = Ic9700SerialRadio(
        device=_DEVICE,
        model="IC-7110",
        civ_link=link,
        audio_driver=driver,
        _enumerate_serial_ports_fn=lambda: [],  # no real OS port enumeration
    )
    radio._civ_get_timeout = 0.2
    return radio


async def _connect(clock: VirtualClock, radio: Ic9700SerialRadio) -> None:
    """Connect on virtual time; the identity latches UNVERIFIED, never VERIFIED."""
    task = asyncio.create_task(radio.connect())
    await clock.elapse_until(task.done, limit=10.0, description="connect")
    await task
    assert radio.connected
    assert radio.conn_state is RadioConnectionState.CONNECTED
    identity = radio.connection_identity
    assert identity is not None
    assert identity.status is RadioIdentityStatus.UNVERIFIED


async def _start(clock: VirtualClock, start: Coroutine[Any, Any, Any]) -> Any:
    """Run one audio start: its waits are on virtual time, the device list on
    a real thread, so virtual time is released in small steps."""
    task = asyncio.create_task(start)
    await await_until_released(
        task.done, clock, timeout=20.0, step=0.02, description="audio start"
    )
    return await task


def _wire_bodies(fake: CivSerialFake) -> list[bytes]:
    """Every CI-V body Core put on the wire, whole."""
    bodies = []
    for raw in fake.wire_frames:
        assert raw[:4] == bytes([0xFE, 0xFE, _ADDR, _FROM_CONTROLLER]), raw.hex()
        assert raw[-1:] == b"\xfd", raw.hex()
        bodies.append(raw[4:-1])
    return bodies


async def _packets_until(packets: list[Any], count: int, description: str) -> list[Any]:
    """Real-thread frames until *count* arrived (virtual time stays put)."""
    return await await_until(
        lambda: packets if len(packets) >= count else None,
        timeout=5.0,
        description=description,
    )


# ---------------------------------------------------------------------------
# (a) receive audio flows, then the stop closes the stream
# ---------------------------------------------------------------------------


@virtual_clock
@pytest.mark.timeout(60)
async def test_rx_pcm_flows_then_stop_closes(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PCM frames arrive non-silent and the stop closes the capture."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        backend = SimulatedRadioUsbAudioBackend(_SIM_AUDIO_DEVICE)
        backend.bind_usb_presence(fake)
        radio = _radio_for(fake, backend)
        try:
            await _connect(clock, radio)
            frames: list[bytes] = []
            await _start(
                clock,
                radio.start_audio_rx_pcm(frames.append, sample_rate=48000, channels=1),
            )
            got = await _packets_until(frames, 3, "pcm frames")
            # 20 ms at 48 kHz, mono s16le: the exact wire size.
            assert all(len(frame) == 1920 for frame in got)
            # Real sample values: the 1 kHz tone, not silence and not flat.
            samples = struct.unpack(f"<{len(got[0]) // 2}h", got[0])
            assert max(abs(sample) for sample in samples) > 1000
            assert len(set(samples)) > 10
            await radio.stop_audio_rx_pcm()
            assert backend.rx_streams
            assert all(not stream.running for stream in backend.rx_streams)
        finally:
            await radio.disconnect()


# ---------------------------------------------------------------------------
# (b) transmit stays refused while receive runs
# ---------------------------------------------------------------------------


@virtual_clock
@pytest.mark.timeout(60)
async def test_tx_stays_refused_while_rx_runs(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every transmit start entry refuses before a device opens, the
    key-down refuses before a byte leaves, and every CI-V body on the
    wire is in the receive-only list."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        backend = SimulatedRadioUsbAudioBackend(_SIM_AUDIO_DEVICE)
        backend.bind_usb_presence(fake)
        radio = _radio_for(fake, backend)
        try:
            await _connect(clock, radio)
            packets: list[Any] = []
            await _start(clock, radio.start_rx(packets.append))
            await _packets_until(packets, 1, "packets before the tx attempts")
            driver = radio._serial_audio_driver
            with pytest.raises(TxInterlockRefusal) as excinfo:
                await radio.start_tx()
            assert excinfo.value.reason_code == "receive_only"
            with pytest.raises(TxInterlockRefusal):
                await radio.start_audio_tx_pcm()
            with pytest.raises(TxInterlockRefusal):
                await radio.start_audio_tx_opus()
            with pytest.raises(TxInterlockRefusal):
                await radio.start_audio_opus(packets.append, tx_enabled=True)
            before = len(fake.commands)
            with pytest.raises(TxInterlockRefusal):
                await radio.set_ptt(True)
            assert len(fake.commands) == before
            assert fake.ptt is False
            assert radio._pcm_tx_fmt is None
            assert backend.tx_streams == []
            assert backend.duplex_streams == []
            assert driver.tx_running is False
            # Whole bodies: nothing but the receive-only list ever left.
            allowed = get_radio_profile("IC-7110").receive_only_bodies
            assert allowed is not None
            for body in _wire_bodies(fake):
                assert body in allowed, body.hex()
            await radio.stop_rx()
        finally:
            await radio.disconnect()
