"""Synthetic Linux USB driver selection; not hardware-verified."""

from dataclasses import replace

import pytest
from test_usb_pairing_linux import LINUX_PORT, _inject_linux

from rigplane.audio.usb_driver import (
    AudioDeviceSelectionError,
    UsbAudioDriver,
    classify_audio_start_failure,
)


@pytest.mark.parametrize("direction", ["rx", "tx"])
@pytest.mark.parametrize("channels", [(0, 2), (2, 0), (0, 0)])
async def test_linux_serial_auto_starts_the_listed_direction_and_refuses_the_other(
    tmp_path, monkeypatch, direction, channels
):
    """Synthetic missing channel directions; not hardware-verified.

    MOR-6241: the direction the radio's card lists starts on its own and the
    other is refused alone with its own reason; a card listing neither
    direction refuses both.
    """
    backend, sd, identity, _ = _inject_linux(tmp_path, monkeypatch)
    row = sd.query_devices()[0]
    row["max_input_channels"], row["max_output_channels"] = channels
    backend._devices[0] = replace(
        backend._devices[0], input_channels=channels[0], output_channels=channels[1]
    )
    driver = UsbAudioDriver(
        backend=backend, serial_port=LINUX_PORT, usb_identity=identity
    )
    listed = {name for name, count in zip(("rx", "tx"), channels, strict=True) if count}
    other = "tx" if direction == "rx" else "rx"
    start = (
        (lambda: driver.start_rx(lambda _: None))
        if direction == "rx"
        else driver.start_tx
    )
    try:
        if direction not in listed:
            with pytest.raises(RuntimeError) as raised:
                await start()
            detail = classify_audio_start_failure(raised.value)
            if listed:
                assert (detail.detail_reason, detail.missing_direction) == (
                    f"no_{direction}_device",
                    direction,
                )
            else:
                assert (detail.detail_reason, detail.missing_direction) == (
                    "no_codec",
                    None,
                )
            assert not (
                backend.rx_streams or backend.tx_streams or backend.duplex_streams
            )
        else:
            await start()
            streams = backend.rx_streams if direction == "rx" else backend.tx_streams
            assert len(streams) == 1 and streams[0].running
            assert getattr(driver, f"selected_{direction}_device").index == 0
        # The cache says what was really found: only the listed direction.
        assert (getattr(driver, f"selected_{direction}_device") is not None) == (
            direction in listed
        )
        assert (getattr(driver, f"selected_{other}_device") is not None) == (
            other in listed
        )
    finally:
        await driver.stop_tx()
        await driver.stop_rx()


@pytest.mark.parametrize(
    "rx_device,tx_device", [("hw:2,0", None), (None, "hw:2,0"), ("hw:2,0", "hw:2,0")]
)
async def test_linux_serial_explicit_usb_selection_keeps_existing_contract(
    tmp_path, monkeypatch, rx_device, tx_device
):
    """Synthetic ALSA overrides; not hardware-verified."""
    backend, _, _, _ = _inject_linux(tmp_path, monkeypatch)
    driver = UsbAudioDriver(
        backend=backend,
        serial_port=LINUX_PORT,
        rx_device=rx_device,
        tx_device=tx_device,
    )
    try:
        await driver.start_rx(lambda _: None)
        await driver.start_tx()
        assert driver.selected_rx_device.index == driver.selected_tx_device.index == 0
        assert len(backend.rx_streams) == len(backend.tx_streams) == 1
    finally:
        await driver.stop_tx()
        await driver.stop_rx()


async def test_linux_without_serial_keeps_standalone_device_selection(
    tmp_path, monkeypatch
):
    """Synthetic standalone backend; not hardware-verified."""
    backend, _, _, _ = _inject_linux(tmp_path, monkeypatch)
    driver = UsbAudioDriver(backend=backend)
    try:
        await driver.start_rx(lambda _: None)
        assert driver.selected_rx_device.index == 0
    finally:
        await driver.stop_rx()


async def test_linux_missing_stable_id_refuses_without_falling_back(
    tmp_path, monkeypatch
):
    """Synthetic stale picker identity; not hardware-verified."""
    backend, _, _, _ = _inject_linux(tmp_path, monkeypatch)
    driver = UsbAudioDriver(
        backend=backend,
        serial_port=LINUX_PORT,
        rx_device="ALSA|missing",
        tx_device="ALSA|missing",
    )
    with pytest.raises(AudioDeviceSelectionError):
        await driver.start_rx(lambda _: None)
    assert not (backend.rx_streams or backend.tx_streams or backend.duplex_streams)
