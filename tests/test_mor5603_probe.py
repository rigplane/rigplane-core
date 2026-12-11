"""MOR-5603 probe (TEMPORARY - deleted before commit).

Forces the CI condition deterministically: the fake radio's answer is
already queued, but delivery stalls past the 50 ms CI-V answer window,
the way an oversubscribed CI host stalls the event loop.
"""

from __future__ import annotations

import asyncio

import pytest

from rigplane.radio import IcomRadio
from rigplane_testkit.leaked_radio_guard import fake_connected
from test_radio import MockTransport, _wrap_civ_in_udp

from _helpers import observe_selected_receiver

ACK_IC9700 = _wrap_civ_in_udp(b"\xfe\xfe\xe0\xa2\xfb\xfd")


def _make_radio(model: str, mock_transport: MockTransport) -> IcomRadio:
    r = IcomRadio("192.168.1.100", model=model, timeout=0.05)
    r._civ_transport = mock_transport
    r._ctrl_transport = mock_transport
    fake_connected(r)
    observe_selected_receiver(r, 0)
    return r


@pytest.mark.asyncio
async def test_forced_stall_times_out() -> None:
    mock_transport = MockTransport()
    radio = _make_radio("IC-9700", mock_transport)
    try:
        mock_transport.queue_response(ACK_IC9700)
        orig_receive = mock_transport.receive_packet

        async def stalled_receive(timeout: float = 5.0) -> bytes:
            # A loaded host parks the loop; the answer window (50 ms)
            # expires before the pump collects the queued ACK.
            await asyncio.sleep(0.06)
            return await orig_receive(timeout)

        mock_transport.receive_packet = stalled_receive  # type: ignore[method-assign]
        await radio.select_receiver(1)
    finally:
        radio._connected = False
