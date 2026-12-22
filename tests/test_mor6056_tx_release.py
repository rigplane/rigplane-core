"""MOR-6056 rule 4: the transmit release never waits for audio work.

A power-cycle return runs the audio restart (the dead capture's close and
re-open) in the poller's owned task; here every USB device-list read takes
6 virtual seconds, so the restart sits INSIDE the device open long enough
to press and release transmit against it. Pins, on the real
``YaesuCatPoller`` over the fake cable:

(a) the CAT "transmit off" goes out at once while the repair is inside
    that open;
(b) transmit pressed during the open is keyed at once too — the transmit
    leg is neither closed nor delayed by the repair, and the repair ends
    without harm;
(c) releasing the transmit audio (``stop_tx``) does not wait for the open.
"""

import asyncio
from test_mor6056_real_power_cycle import (
    _power_cycle_rig,
    _power_off,
    _power_on,
    _start_rig,
    _teardown,
    _wait_audio_back,
    _wait_link_down,
    _wait_link_up,
    _ws_audio_start,
)
from test_serial_link_health import _patch_serial_monotonic

from rigplane.testing.timing import virtual_clock
from rigplane.web.server import WebConfig, WebServer


@virtual_clock(real_timeout_s=300)
async def test_tx_release_never_waits_for_audio_repair(clock, monkeypatch):
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig("yaesu", clock, monkeypatch)
    radio, pump = rig.radio, rig.pump
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writers = []
    stop, keepalive = None, None
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer = await _ws_audio_start(server, pump)
        writers.append(writer)
        assert rig.driver.rx_running

        # Every USB device-list read now takes 6 virtual seconds.
        pump.slow = True
        await _power_off(rig)
        await _wait_link_down(rig)
        await clock.elapse(30.0)
        await _power_on(rig)
        await _wait_link_up(rig)
        # The link-return repair is inside the device open: its USB list
        # read is blocked in the fake slow reader.
        await pump.wait_for(
            lambda: pump._live_record() is not None,
            description="the audio repair inside the device open",
            timeout=60.0,
        )
        assert pump._live_record() is not None

        # (b) transmit is pressed while the repair is inside the open: the
        # CAT keying goes out at once — the repair holds no lock the
        # command path needs, and the transmit leg is not the repair's.
        # ``pump.finish`` drives the virtual clock for the command queue.
        t0 = clock()
        await pump.finish(radio.set_ptt(True))
        assert clock() - t0 < 1.0, "transmit on waited for the audio repair"
        assert rig.cable.writer is not None
        assert b"TX1;" in rig.cable.writer.writes
        assert rig.driver.tx_running is False  # the repair armed no TX leg

        # (a) the CAT "transmit off" goes out at once too.
        t1 = clock()
        await pump.finish(radio.set_ptt(False))
        assert clock() - t1 < 1.0, "transmit off waited for the audio repair"
        assert b"TX0;" in rig.cable.writer.writes

        # (c) releasing the transmit audio does not wait for the open.
        t2 = clock()
        await pump.finish(radio.stop_tx())
        assert clock() - t2 < 1.0, "stop_tx waited for the audio repair"

        # The repair ends without harm: audio comes back by itself.
        await _wait_audio_back(rig)
    finally:
        await _teardown(rig, server, writers, stop, keepalive)
