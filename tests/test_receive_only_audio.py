"""Transmit-audio refusal for receive-only profiles (MOR-7010).

A radio whose profile carries ``[receive_only]`` never gets transmit audio,
over USB or network. Every other radio is unchanged.

Each start entry is driven through the public entry points with the existing
fakes — :class:`FakeAudioStream` (``tests/_audio_stream_fake.py``) on the
network side, :class:`_FakeUsbAudioDriver` (``tests/test_icom7610_serial_radio.py``)
on the USB side — and the receive-only rig fixtures of
``tests/test_receive_only_profile.py`` (shared by import, not copied).
Nothing here waits: frames are emitted synchronously and observed with the
repository's virtual clock.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from _audio_stream_fake import FakeAudioStream
from test_icom7610_serial_radio import _FakeSerialCivLink, _FakeUsbAudioDriver
from test_receive_only_profile import (
    _declared_read_bodies,
    _load_receive_only_profile,
)

from rigplane.audio.lan_stream import AudioPacket
from rigplane.audio.session import AudioSessionState
from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.core.transport import IcomTransport
from rigplane.radio import IcomRadio
from rigplane.runtime.tx_interlock import TxInterlockRefusal
from rigplane.testing.timing import VirtualClock, await_until, virtual_clock
from rigplane_testkit.leaked_radio_guard import fake_connected

_MODEL = "IC-7300"
_RX_PACKET = AudioPacket(ident=0x0080, send_seq=1, data=b"\x01\x00" * 160)
_RX_PCM_FRAME = b"\x00\x02" * 960


def _network_radio(
    tmp_path: Path, *, receive_only: bool
) -> tuple[IcomRadio, FakeAudioStream]:
    """A connected ``IcomRadio`` with a ``FakeAudioStream`` installed."""
    if receive_only:
        profile = _load_receive_only_profile(
            tmp_path, _MODEL, allowed=_declared_read_bodies(_MODEL)
        )
        radio = IcomRadio("192.168.1.100", profile=profile)
    else:
        radio = IcomRadio("192.168.1.100", model=_MODEL)
    fake_connected(radio)
    radio._civ_transport = MagicMock(spec=IcomTransport)  # noqa: SLF001
    stream = FakeAudioStream()
    radio._audio_stream = stream  # type: ignore[assignment]
    return radio, stream


async def _serial_radio(tmp_path: Path, *, receive_only: bool) -> Ic7300SerialRadio:
    """A connected ``Ic7300SerialRadio`` over the existing fakes."""
    kwargs: dict[str, Any] = {
        "device": "/dev/ttyUSB0",
        "civ_link": _FakeSerialCivLink(model_id=0x94),
        "audio_driver": _FakeUsbAudioDriver(),
    }
    if receive_only:
        kwargs["profile"] = _load_receive_only_profile(
            tmp_path, _MODEL, allowed=_declared_read_bodies(_MODEL)
        )
    radio = Ic7300SerialRadio(**kwargs)  # type: ignore[arg-type]
    await radio.connect()
    return radio


def _refusal_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if "receive_only_tx_refused" in record.getMessage()
    ]


async def test_network_start_tx_refuses_before_stream(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    radio, stream = _network_radio(tmp_path, receive_only=True)
    with caplog.at_level(logging.WARNING, logger="rigplane.runtime.radio"):
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio.start_tx()
    assert excinfo.value.reason_code == "receive_only"
    assert stream.start_tx_count == 0
    assert stream.tx_frames == []
    refused = _refusal_records(caplog)
    assert len(refused) == 1
    assert refused[0].levelno == logging.WARNING
    assert "start_tx" in refused[0].getMessage()


async def test_network_start_audio_tx_pcm_refuses_before_transcoder(
    tmp_path: Path,
) -> None:
    radio, stream = _network_radio(tmp_path, receive_only=True)
    with pytest.raises(TxInterlockRefusal) as excinfo:
        # A rate the format check rejects: the refusal must come before it.
        await radio.start_audio_tx_pcm(sample_rate=1)
    assert excinfo.value.reason_code == "receive_only"
    assert stream.start_tx_count == 0
    assert stream.tx_frames == []
    assert radio._pcm_tx_fmt is None  # noqa: SLF001


async def test_network_start_audio_tx_opus_refuses(tmp_path: Path) -> None:
    radio, stream = _network_radio(tmp_path, receive_only=True)
    with pytest.raises(TxInterlockRefusal) as excinfo:
        await radio.start_audio_tx_opus()
    assert excinfo.value.reason_code == "receive_only"
    assert stream.start_tx_count == 0
    assert stream.tx_frames == []
    assert radio._pcm_tx_fmt is None  # noqa: SLF001


async def test_network_full_duplex_start_refuses_before_receive(tmp_path: Path) -> None:
    radio, stream = _network_radio(tmp_path, receive_only=True)
    with pytest.raises(TxInterlockRefusal) as excinfo:
        await radio.start_audio_opus(lambda _packet: None)
    assert excinfo.value.reason_code == "receive_only"
    assert (stream.start_rx_count, stream.start_tx_count) == (0, 0)
    # The same entry without its transmit half still listens.
    await radio.start_audio_opus(lambda _packet: None, tx_enabled=False)
    assert (stream.start_rx_count, stream.start_tx_count) == (1, 0)
    await radio.stop_audio_opus()


@virtual_clock
async def test_network_acquire_tx_with_rx_demand_refuses_and_rx_flows(
    clock: VirtualClock, tmp_path: Path
) -> None:
    radio, stream = _network_radio(tmp_path, receive_only=True)
    session = radio.audio_session
    sub = await session.subscribe_rx("test")
    with pytest.raises(TxInterlockRefusal) as excinfo:
        await session.acquire_tx("ptt")
    assert excinfo.value.reason_code == "receive_only"
    assert session.tx_demand == 0
    stream.emit_rx(_RX_PACKET)
    assert (
        await await_until(
            lambda: sub.get_nowait(),
            timeout=5.0,
            description="rx frame delivery",
        )
        == _RX_PACKET
    )
    assert stream.start_tx_count == 0
    await sub.release()


@virtual_clock
async def test_network_acquire_tx_without_rx_demand_refuses_and_rx_flows(
    clock: VirtualClock, tmp_path: Path
) -> None:
    radio, stream = _network_radio(tmp_path, receive_only=True)
    session = radio.audio_session
    with pytest.raises(TxInterlockRefusal) as excinfo:
        await session.acquire_tx("ptt")
    assert excinfo.value.reason_code == "receive_only"
    assert session.tx_demand == 0
    sub = await session.subscribe_rx("test")
    stream.emit_rx(_RX_PACKET)
    assert (
        await await_until(
            lambda: sub.get_nowait(),
            timeout=5.0,
            description="rx frame delivery",
        )
        == _RX_PACKET
    )
    assert stream.start_tx_count == 0
    await sub.release()


@virtual_clock
async def test_network_acquire_tx_refuses_beside_a_held_repair(
    clock: VirtualClock, tmp_path: Path
) -> None:
    radio, stream = _network_radio(tmp_path, receive_only=True)
    session = radio.audio_session
    sub = await session.subscribe_rx("test")
    session._rx_restore_failed_at = clock.now  # noqa: SLF001 — a failed repair
    assert session._restoring()  # noqa: SLF001
    async with session._lock:  # noqa: SLF001 — the next repair round holds it
        with pytest.raises(TxInterlockRefusal):
            await session.acquire_tx("ptt")
        assert session.tx_demand == 0
    assert stream.start_tx_count == 0
    await sub.release()


@virtual_clock
async def test_network_recovery_round_restores_rx_without_tx(
    clock: VirtualClock, tmp_path: Path
) -> None:
    radio, stream = _network_radio(tmp_path, receive_only=True)
    session = radio.audio_session
    sub = await session.subscribe_rx("test")
    await session.reestablish()
    assert session.state is AudioSessionState.RX_ONLY
    stream.emit_rx(_RX_PACKET)
    assert (
        await await_until(
            lambda: sub.get_nowait(),
            timeout=5.0,
            description="rx frame delivery",
        )
        == _RX_PACKET
    )
    assert stream.start_tx_count == 0
    await sub.release()


async def test_network_stop_and_release_do_not_raise(tmp_path: Path) -> None:
    radio, stream = _network_radio(tmp_path, receive_only=True)
    session = radio.audio_session
    sub = await session.subscribe_rx("test")
    await radio.stop_tx()
    await radio.stop_audio_tx_opus()
    await radio.stop_audio_tx_pcm()
    # The stops never opened transmit and left the listener running.
    assert (stream.start_tx_count, stream.tx_frames) == (0, [])
    assert session.state is AudioSessionState.RX_ONLY
    await sub.release()
    assert session.state is AudioSessionState.IDLE


async def test_usb_start_tx_refuses_before_device(tmp_path: Path) -> None:
    radio = await _serial_radio(tmp_path, receive_only=True)
    try:
        driver = radio._serial_audio_driver  # noqa: SLF001
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio.start_tx()
        assert excinfo.value.reason_code == "receive_only"
        assert driver.tx_starts == 0
        assert driver.tx_frames == []
    finally:
        await radio.disconnect()


async def test_usb_start_audio_tx_pcm_refuses_before_device(tmp_path: Path) -> None:
    radio = await _serial_radio(tmp_path, receive_only=True)
    try:
        driver = radio._serial_audio_driver  # noqa: SLF001
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio.start_audio_tx_pcm()
        assert excinfo.value.reason_code == "receive_only"
        assert driver.tx_starts == 0
        assert driver.tx_frames == []
        assert radio._pcm_tx_fmt is None  # noqa: SLF001
    finally:
        await radio.disconnect()


async def test_usb_full_duplex_start_refuses_before_receive(tmp_path: Path) -> None:
    radio = await _serial_radio(tmp_path, receive_only=True)
    try:
        driver = radio._serial_audio_driver  # noqa: SLF001
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await radio.start_audio_opus(lambda _packet: None)
        assert excinfo.value.reason_code == "receive_only"
        assert (driver.rx_starts, driver.tx_starts) == (0, 0)
        await radio.start_audio_opus(lambda _packet: None, tx_enabled=False)
        assert (driver.rx_starts, driver.tx_starts) == (1, 0)
        await radio.stop_audio_opus()
    finally:
        await radio.disconnect()


@virtual_clock
async def test_usb_acquire_tx_refuses_and_rx_flows(
    clock: VirtualClock, tmp_path: Path
) -> None:
    radio = await _serial_radio(tmp_path, receive_only=True)
    try:
        session = radio.audio_session
        sub = await session.subscribe_rx("test")
        with pytest.raises(TxInterlockRefusal) as excinfo:
            await session.acquire_tx("ptt")
        assert excinfo.value.reason_code == "receive_only"
        assert session.tx_demand == 0
        driver = radio._serial_audio_driver  # noqa: SLF001
        driver.emit_rx_pcm(_RX_PCM_FRAME)
        packet = await await_until(
            lambda: sub.get_nowait(),
            timeout=5.0,
            description="rx frame delivery",
        )
        assert packet is not None
        assert packet.data == _RX_PCM_FRAME
        assert driver.tx_starts == 0
        await sub.release()
    finally:
        await radio.disconnect()


@virtual_clock
async def test_usb_recovery_round_restores_rx_without_tx(
    clock: VirtualClock, tmp_path: Path
) -> None:
    radio = await _serial_radio(tmp_path, receive_only=True)
    try:
        session = radio.audio_session
        sub = await session.subscribe_rx("test")
        # The drop: the capture leg is gone, the listener demand survives.
        await radio.stop_rx()
        await session.reestablish()
        driver = radio._serial_audio_driver  # noqa: SLF001
        driver.emit_rx_pcm(_RX_PCM_FRAME)
        packet = await await_until(
            lambda: sub.get_nowait(),
            timeout=5.0,
            description="rx frame delivery",
        )
        assert packet is not None
        assert packet.data == _RX_PCM_FRAME
        assert driver.tx_starts == 0
        await sub.release()
    finally:
        await radio.disconnect()


async def test_usb_stop_and_disconnect_do_not_raise(tmp_path: Path) -> None:
    radio = await _serial_radio(tmp_path, receive_only=True)
    session = radio.audio_session
    sub = await session.subscribe_rx("test")
    driver = radio._serial_audio_driver  # noqa: SLF001
    await radio.stop_tx()
    await radio.stop_audio_tx_pcm()
    assert (driver.tx_starts, driver.tx_frames) == (0, [])
    assert session.state is AudioSessionState.RX_ONLY
    await sub.release()
    await radio.disconnect()
    assert not radio.connected


async def test_ordinary_network_entries_start_tx(tmp_path: Path) -> None:
    radio, stream = _network_radio(tmp_path, receive_only=False)
    await radio.start_tx()
    assert stream.start_tx_count == 1
    await radio.stop_tx()

    session = radio.audio_session
    lease = await session.acquire_tx("ptt")
    assert session.tx_demand == 1
    await lease.release()
    assert session.tx_demand == 0


async def test_ordinary_serial_entries_start_tx(tmp_path: Path) -> None:
    radio = await _serial_radio(tmp_path, receive_only=False)
    try:
        driver = radio._serial_audio_driver  # noqa: SLF001
        await radio.start_tx()
        assert driver.tx_starts == 1
        await radio.stop_tx()
        await radio.start_audio_tx_pcm()
        assert driver.tx_starts == 2
        assert radio._pcm_tx_fmt is not None  # noqa: SLF001
        await radio.stop_audio_tx_pcm()
        assert radio._pcm_tx_fmt is None  # noqa: SLF001
    finally:
        await radio.disconnect()
