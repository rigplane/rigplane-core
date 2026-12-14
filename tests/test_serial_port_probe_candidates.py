from unittest.mock import AsyncMock

import pytest

from rigplane.audio._portaudio_enum import PortAudioEnumeration
from rigplane.audio._usb_snapshot import SerialPortRef, UsbNode, UsbSnapshot
from rigplane.backends import discovery
from rigplane.backends.discovery import CivProbeResult, SerialPortCandidate


def snapshot() -> UsbSnapshot:
    return UsbSnapshot(
        os="macos",
        usb=(
            UsbNode("hub", None, "hub", None, None),
            UsbNode("first", "hub", "device", None, None),
            UsbNode("second", "hub", "device", None, None),
            UsbNode("other", None, "device", None, None),
        ),
        serial_ports=(
            SerialPortRef("/dev/first", "first"),
            SerialPortRef("/dev/second", "second"),
            SerialPortRef("/dev/other", "other"),
        ),
        endpoints=(),
        portaudio=PortAudioEnumeration((), (), 0, False),
        unavailable=(),
    )


def test_candidates_follow_hub_and_fall_back_when_unknown():
    candidates = [
        SerialPortCandidate(p, "", None)
        for p in ("/dev/first", "/dev/second", "/dev/other")
    ]
    assert discovery.serial_ports_on_radio_hub(
        snapshot(), "/dev/first", candidates
    ) == ["/dev/first", "/dev/second"]
    assert (
        len(discovery.serial_ports_on_radio_hub(snapshot(), "unknown", candidates)) == 3
    )


@pytest.mark.asyncio
async def test_probe_requires_address_and_profile_identity(monkeypatch):
    async def probe(port, baud_rates, timeout, *, _open_serial, diagnostics):
        if port == "/dev/first":
            diagnostics.status = "opened_no_response"
            return None
        diagnostics.status = "response"
        return CivProbeResult(
            port, baud_rates[0], 0xA2 if port == "/dev/second" else 1, b"\xa2"
        )

    monkeypatch.setattr(discovery, "probe_serial_civ", AsyncMock(side_effect=probe))
    attempts = await discovery.probe_serial_civ_candidates(
        ["/dev/first", "/dev/second", "/dev/wrong"], (19200, 9600), 0xA2, ("A2",)
    )
    assert [attempt.outcome for attempt in attempts] == [
        "no_response",
        "match",
        "identity_mismatch",
    ]
    assert attempts[0].bauds_tried == (19200, 9600)
    assert attempts[0].diagnostic.status == "opened_no_response"
    assert attempts[1].bauds_tried == (19200,)


@pytest.mark.asyncio
async def test_silent_ports_and_wrong_model_are_retained(monkeypatch):
    async def probe(port, baud_rates, timeout, *, _open_serial, diagnostics):
        if port != "/dev/wrong-model":
            diagnostics.status = "opened_no_response"
            return None
        diagnostics.status = "response"
        return CivProbeResult(port, baud_rates[0], 0xA2, b"\x01")

    monkeypatch.setattr(discovery, "probe_serial_civ", AsyncMock(side_effect=probe))
    attempts = await discovery.probe_serial_civ_candidates(
        ["/dev/first", "/dev/second", "/dev/wrong-model"], (19200,), 0xA2, ("A2",)
    )
    assert [attempt.outcome for attempt in attempts] == [
        "no_response",
        "no_response",
        "identity_mismatch",
    ]
