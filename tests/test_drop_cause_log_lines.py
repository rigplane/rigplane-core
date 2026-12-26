"""The log lines that tell why a LAN session was lost (MOR-6735)."""

from __future__ import annotations

import asyncio
import logging
import re
import struct
import time
from types import SimpleNamespace

import pytest

from rigplane.core.transport import CONTROL_SIZE, IcomTransport
from rigplane.core.types import PacketType
from rigplane.radio import IcomRadio
from rigplane.runtime import _civ_rx
from rigplane.runtime._control_phase import ControlPhaseRuntime
from rigplane.testing.timing import await_until

_TOKEN = 0x12345678


def _token_answer(result: int) -> bytes:
    pkt = bytearray(0x40)
    pkt[0x14] = 0x02
    pkt[0x15] = 0x05
    struct.pack_into("<I", pkt, 0x1C, _TOKEN)
    struct.pack_into("<I", pkt, ControlPhaseRuntime._RENEWAL_RESPONSE_OFFSET, result)
    return bytes(pkt)


@pytest.mark.parametrize(
    ("result", "line"),
    [
        (ControlPhaseRuntime._RENEWAL_OK, "token renewal answered: accepted"),
        (ControlPhaseRuntime._RENEWAL_REJECT, "token renewal answered: rejected"),
        (0x1234, "token renewal answered: unknown result 0x00001234"),
    ],
)
async def test_token_renewal_answer_is_logged(
    result: int, line: str, caplog: pytest.LogCaptureFixture
) -> None:
    radio = IcomRadio("192.168.1.100", model="IC-7610")
    radio._token = _TOKEN
    phase = radio._control_phase
    phase._renewal_waiter = asyncio.get_running_loop().create_future()
    caplog.set_level(logging.INFO, logger="rigplane")

    phase._on_token_reply(_token_answer(result))

    assert [r.getMessage() for r in caplog.records] == [line]


def test_disconnect_from_the_radio_is_logged_without_its_address(
    caplog: pytest.LogCaptureFixture,
) -> None:
    transport = IcomTransport()
    transport._udp_peer_addr = ("192.0.2.7", 50001)
    packet = bytearray(CONTROL_SIZE)
    struct.pack_into("<IH", packet, 0, CONTROL_SIZE, PacketType.DISCONNECT)
    caplog.set_level(logging.INFO, logger="rigplane")

    transport._handle_packet(bytes(packet))

    lines = [r.getMessage() for r in caplog.records]
    assert lines == ["radio sent DISCONNECT (radio port 50001)"]
    # Logging it changed nothing about where the packet goes.
    assert transport._packet_queue.qsize() == 1


@pytest.mark.realtime(reason="the watchdog loop runs on shortened wall-clock periods")
async def test_stall_warning_says_how_long_each_port_was_silent(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_civ_rx, "_CIV_DATA_WATCHDOG_TIMEOUT", 0.02)
    radio = IcomRadio("192.168.1.100", model="IC-7610")
    now = time.monotonic()
    radio._ctrl_transport = SimpleNamespace(
        last_rx_monotonic=now - 100.0, _udp_transport=None
    )
    radio._civ_transport = SimpleNamespace(
        last_rx_monotonic=now - 400.0, _packet_queue=asyncio.Queue()
    )
    radio._audio_transport = None
    radio._last_civ_data_received = now - 10.0
    radio._last_civ_send_monotonic = now - 5.0

    async def no_open_close(*, open_stream: bool) -> None:
        return None

    monkeypatch.setattr(radio, "_send_open_close", no_open_close)
    caplog.set_level(logging.WARNING, logger="rigplane")

    def stall_lines() -> list[str]:
        return [r.getMessage() for r in caplog.records if "no CI-V" in r.getMessage()]

    watchdog = asyncio.create_task(radio._civ_runtime._civ_data_watchdog_loop())
    try:
        await await_until(
            lambda: bool(stall_lines()), timeout=2.0, description="the stall warning"
        )
    finally:
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)

    ages = r"control 10\d\.\ds, CI-V 40\d\.\ds, audio none ago$"
    assert re.search("last packet from the radio: " + ages, stall_lines()[0])
