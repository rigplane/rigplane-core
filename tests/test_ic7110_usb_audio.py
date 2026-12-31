"""Receive audio over USB for the IC-7110, on the simulator (MOR-7005, part C).

The IC-7110 has never been on the bench: everything here is synthetic and
says so. The USB CI-V fake plays the radio (``rigplane_testkit/sim/
profiles/ic7110.toml``) while :class:`SimulatedRadioUsbAudioBackend`
plays its sound device, bound to the fake so ``usb_vanish`` /
``usb_reappear`` take the sound with the port the way a powered-off
radio takes both.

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
import json
import logging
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
from rigplane.diagnostics.contributor import BundleContext
from rigplane.diagnostics.contributors.audio import AudioContributor
from rigplane.profiles import get_radio_profile
from rigplane.runtime import _civ_rx
from rigplane.runtime.tx_interlock import TxInterlockRefusal
from rigplane.testing.timing import (
    VirtualClock,
    await_until,
    await_until_released,
    virtual_clock,
)
from rigplane.types import UsbAudioOutput
from rigplane_testkit.serial import CivSerialFake, civ_serial
from rigplane_testkit.usb_audio import SimulatedRadioUsbAudioBackend

REPO_ROOT = Path(__file__).resolve().parents[1]
IC7110_PROFILE = REPO_ROOT / "rigplane_testkit" / "sim" / "profiles" / "ic7110.toml"

_ADDR = 0xBA
_FROM_CONTROLLER = 0xE0
_DEVICE = "civ-serial-fake"  # synthetic node name; no real path is opened

_FREQ_MAIN = 14_074_000

# The whole 1A 05 01 11 command body, no data (G p.10).
_AF_READ_BODY = bytes.fromhex("1A050111")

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


class _SpyBackend(SimulatedRadioUsbAudioBackend):
    """The simulated sound device, recording the wire at each open.

    ``opens`` holds the CI-V bodies on the wire when each capture opened,
    so a test sees whether the AF/IF read left before the device did.
    """

    def __init__(self, fake: CivSerialFake, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._fake = fake
        self.opens: list[list[bytes]] = []

    def open_rx(self, device: Any, **kwargs: Any) -> Any:
        self.opens.append(_wire_bodies(self._fake))
        return super().open_rx(device, **kwargs)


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


async def _read(clock: VirtualClock, read: Coroutine[Any, Any, Any]) -> Any:
    """Run one radio read while virtual time passes (Core paces its frames)."""
    task = asyncio.create_task(read)
    await clock.elapse_until(task.done, limit=10.0, description="radio read")
    return await task


async def _start(clock: VirtualClock, start: Coroutine[Any, Any, Any]) -> Any:
    """Run one audio start: the AF/IF read waits on virtual time, the device
    list on a real thread, so virtual time is released in small steps."""
    task = asyncio.create_task(start)
    await await_until_released(
        task.done, clock, timeout=20.0, step=0.02, description="audio start"
    )
    return await task


def _next_packet(sub: Any) -> Any:
    """The next queued packet, or ``None`` while the queue is empty."""
    try:
        return sub.get_nowait()
    except asyncio.QueueEmpty:
        return None


def _wire_bodies(fake: CivSerialFake) -> list[bytes]:
    """Every CI-V body Core put on the wire, whole."""
    bodies = []
    for raw in fake.wire_frames:
        assert raw[:4] == bytes([0xFE, 0xFE, _ADDR, _FROM_CONTROLLER]), raw.hex()
        assert raw[-1:] == b"\xfd", raw.hex()
        bodies.append(raw[4:-1])
    return bodies


def _af_reads(bodies: list[bytes]) -> int:
    """How many of *bodies* are the USB AF/IF output read."""
    return sum(1 for body in bodies if body == _AF_READ_BODY)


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
    """AF held: PCM frames arrive non-silent, one AF/IF read left before
    the device opened, and the stop closes the capture."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        fake.hold(b"\x1a\x05\x01\x11", b"\x00")
        backend = _SpyBackend(fake, _SIM_AUDIO_DEVICE)
        backend.bind_usb_presence(fake)
        radio = _radio_for(fake, backend)
        try:
            await _connect(clock, radio)
            frames: list[bytes] = []
            await _start(
                clock,
                radio.start_audio_rx_pcm(frames.append, sample_rate=48000, channels=1),
            )
            assert radio.usb_audio_output is UsbAudioOutput.AF
            got = await _packets_until(frames, 3, "pcm frames")
            # 20 ms at 48 kHz, mono s16le: the exact wire size.
            assert all(len(frame) == 1920 for frame in got)
            # Real sample values: the 1 kHz tone, not silence and not flat.
            samples = struct.unpack(f"<{len(got[0]) // 2}h", got[0])
            assert max(abs(sample) for sample in samples) > 1000
            assert len(set(samples)) > 10
            assert _af_reads(_wire_bodies(fake)) == 1
            assert backend.opens
            assert all(_af_reads(seen) == 1 for seen in backend.opens)
            await radio.stop_audio_rx_pcm()
            assert backend.rx_streams
            assert all(not stream.running for stream in backend.rx_streams)
        finally:
            await radio.disconnect()


# ---------------------------------------------------------------------------
# (b) reads and the panorama go on while sound runs
# ---------------------------------------------------------------------------


@virtual_clock
@pytest.mark.timeout(60)
async def test_reads_and_panorama_go_on_while_sound_runs(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Frequency, mode and S-meter reads plus the panorama flag and view
    reads all answer while the RX packets keep arriving."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        fake.hold(b"\x1a\x05\x01\x11", b"\x00")
        backend = _SpyBackend(fake, _SIM_AUDIO_DEVICE)
        backend.bind_usb_presence(fake)
        radio = _radio_for(fake, backend)
        try:
            await _connect(clock, radio)
            packets: list[Any] = []
            await _start(clock, radio.start_rx(packets.append))
            await _packets_until(packets, 1, "packets before the reads")
            assert await _read(clock, radio.get_freq()) == _FREQ_MAIN
            assert await _read(clock, radio.get_mode()) == ("USB", 1)
            assert await _read(clock, radio.get_s_meter()) == 120
            # The panorama path: panel flag, shown receiver, one MAIN view.
            panel = await _read(
                clock, radio.send_civ(0x27, sub=0x10, wait_response=True)
            )
            assert panel is not None and bytes(panel.data) == b"\x01"
            shown = await _read(
                clock, radio.send_civ(0x27, sub=0x12, wait_response=True)
            )
            assert shown is not None and bytes(shown.data) == b"\x00"
            mode_view = await _read(
                clock,
                radio.send_civ(0x27, sub=0x14, data=b"\x00", wait_response=True),
            )
            assert mode_view is not None and bytes(mode_view.data) == b"\x00\x00"
            # Sound never stopped for the reads above.
            before = len(packets)
            await _packets_until(packets, before + 2, "packets after the reads")
            await radio.stop_rx()
        finally:
            await radio.disconnect()


# ---------------------------------------------------------------------------
# (c) AF, IF, no answer, NAK and a cut answer
# ---------------------------------------------------------------------------


def _hold_answer(fake: CivSerialFake, shape: str) -> None:
    """Answer (or not) the USB AF/IF read the way *shape* names."""
    if shape == "af":
        fake.hold(b"\x1a\x05\x01\x11", b"\x00")
    elif shape == "if":
        fake.hold(b"\x1a\x05\x01\x11", b"\x01")
    elif shape == "cut":
        # The prefix with the value byte cut off.
        fake.hold(b"\x1a\x05\x01\x11", b"")
    elif shape == "timeout":
        # The radio hears the read but never answers it.
        fake.lose_next_answer(0x1A)
    elif shape == "nak":
        pass  # the fake NAKs every unheld read
    else:  # pragma: no cover - the parametrize list names every shape
        raise AssertionError(f"unknown answer shape {shape!r}")


def _support_report_audio(radio: Ic9700SerialRadio, tmp_path: Path) -> dict[str, Any]:
    """``audio/audio.json`` as the support report writes it."""
    AudioContributor().contribute(
        BundleContext(
            radio=radio,
            config_dir=tmp_path,
            log_dir=tmp_path,
            user_description=None,
            issue_ref=None,
            contact_email=None,
            contact_callsign=None,
            submission_id="test",
            generated_at_unix=0,
        ),
        tmp_path,
    )
    report: dict[str, Any] = json.loads(
        (tmp_path / "audio.json").read_text(encoding="utf-8")
    )
    return report


@virtual_clock
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ("shape", "expected"),
    [
        ("af", UsbAudioOutput.AF),
        ("if", UsbAudioOutput.IF),
        ("nak", None),
        ("timeout", None),
        ("cut", None),
    ],
    ids=["af", "if", "nak", "timeout", "cut"],
)
async def test_usb_audio_output_shapes(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    shape: str,
    expected: UsbAudioOutput | None,
) -> None:
    """Every AF/IF outcome starts sound; the value, the log, the support
    report and the single early read pin which one the radio gave."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        _hold_answer(fake, shape)
        backend = _SpyBackend(fake, _SIM_AUDIO_DEVICE)
        backend.bind_usb_presence(fake)
        radio = _radio_for(fake, backend)
        try:
            await _connect(clock, radio)
            packets: list[Any] = []
            with caplog.at_level(
                logging.DEBUG, logger="rigplane.backends._icom_serial_base"
            ):
                await _start(clock, radio.start_rx(packets.append))
            assert radio.usb_audio_output is expected
            report = _support_report_audio(radio, tmp_path)
            assert report["available"] is True
            # Named only when the radio answered; never a guess.
            if expected is None:
                assert "usb_audio_output" not in report
            else:
                assert report["usb_audio_output"] == shape
            await _packets_until(packets, 1, f"packets for {shape}")
            assert _af_reads(_wire_bodies(fake)) == 1
            assert backend.opens
            assert all(_af_reads(seen) == 1 for seen in backend.opens)
            if_records = [
                record
                for record in caplog.records
                if "event=usb_audio_if_output" in record.getMessage()
            ]
            if shape == "if":
                assert len(if_records) == 1
                assert if_records[0].levelno == logging.WARNING
            else:
                assert if_records == []
            if shape in ("nak", "timeout", "cut"):
                assert any(
                    "serial-audio" in record.getMessage()
                    for record in caplog.records
                    if record.levelno == logging.DEBUG
                ), shape
            await radio.stop_rx()
        finally:
            await radio.disconnect()


# ---------------------------------------------------------------------------
# (d) the sound device vanishes and comes back
# ---------------------------------------------------------------------------


@virtual_clock
@pytest.mark.timeout(60)
async def test_vanish_and_reappear_returns_sound(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The USB sound device goes and returns: the steps of the shared silence
    repair (close the dead capture, re-arm) open it again and packets flow,
    on a fresh stream object."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        fake.hold(b"\x1a\x05\x01\x11", b"\x00")
        backend = _SpyBackend(fake, _SIM_AUDIO_DEVICE)
        backend.bind_usb_presence(fake)
        radio = _radio_for(fake, backend)
        session = radio.audio_session
        try:
            await _connect(clock, radio)
            sub = await _start(clock, session.subscribe_rx("test"))
            first = await await_until(
                lambda: _next_packet(sub),
                timeout=5.0,
                description="first packets",
            )
            assert first is not None
            backend.usb_vanish()
            assert backend.list_devices() == []
            backend.usb_reappear()
            assert [device.id for device in backend.list_devices()] == [
                _SIM_AUDIO_DEVICE.id
            ]
            while _next_packet(sub) is not None:
                pass  # what the first stream had delivered
            # The repair round of a silent capture: the driver still believes
            # the dead stream runs, so it is closed before the re-arm.
            await _start(clock, radio.close_dead_audio_capture())
            await _start(clock, session.reestablish())
            again = await await_until(
                lambda: _next_packet(sub),
                timeout=5.0,
                description="packets after the return",
            )
            assert again is not None
            assert again.data
            # A new device open carried the return: the dead stream
            # object never delivers again.
            assert len(backend.rx_streams) >= 2
            assert radio.usb_audio_output is UsbAudioOutput.AF
            await sub.release()
        finally:
            await radio.disconnect()


# ---------------------------------------------------------------------------
# (e) transmit stays refused while receive runs
# ---------------------------------------------------------------------------


@virtual_clock
@pytest.mark.timeout(60)
async def test_tx_stays_refused_while_rx_runs(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every transmit start entry refuses before a device opens, the
    key-down refuses before a byte leaves, and every CI-V body on the
    wire — the AF/IF read included — is in the receive-only list."""
    with _virtual_backend_time(monkeypatch, clock):
        fake = _profile_fake()
        fake.hold(b"\x1a\x05\x01\x11", b"\x00")
        backend = _SpyBackend(fake, _SIM_AUDIO_DEVICE)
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
            assert _af_reads(_wire_bodies(fake)) == 1
            await radio.stop_rx()
        finally:
            await radio.disconnect()
