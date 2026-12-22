"""MOR-6056 rule 4: the transmit release never waits for audio work.

A power-cycle return runs the audio repair (the dead capture's close and
re-open) in the session's silence-repair task, never in the poller's
reconnect path; here every USB device-list read takes 6 virtual seconds,
so the repair sits INSIDE the device open long enough to transmit against
it. Pins, on the real ``YaesuCatPoller`` over the fake cable, with the
production managed-transmit composition installed before the connect —
the path a browser's PTT press and release take
(``ControlHandler._enqueue_managed_ptt`` ->
``ManagedTxAuthority.submit_ptt``):

(a) the CAT "transmit off" goes out at once while the repair is inside
    that open;
(b) transmit pressed during the open is keyed at once too — the transmit
    leg is neither closed nor delayed by the repair, and the repair ends
    without harm;
(c) a frequency command goes out at once as well.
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

from rigplane.core.state_store import StateStore
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.testing.timing import virtual_clock
from rigplane.web.server import WebConfig, WebServer


@virtual_clock(real_timeout_s=300)
async def test_tx_release_never_waits_for_audio_repair(clock, monkeypatch, tmp_path):
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig("yaesu", clock, monkeypatch)
    radio, pump = rig.radio, rig.pump
    # The production managed-transmit path, installed before the connect.
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    await composition.bind_state_store(StateStore())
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
        await pump.finish(
            composition.transport_ready(radio._transport._writer),
            "the composition told the live transport",
        )

        # Every USB device-list read now takes 6 virtual seconds.
        pump.slow = True
        await _power_off(rig)
        await _wait_link_down(rig)
        await clock.elapse(30.0)
        await _power_on(rig)
        await _wait_link_up(rig)
        # The repair is inside the device open: its USB list read is
        # blocked in the fake slow reader.
        await pump.wait_for(
            lambda: pump._live_record() is not None,
            description="the audio repair inside the device open",
            timeout=60.0,
        )
        assert pump._live_record() is not None
        writes = rig.cable.writer.writes

        # (b) transmit is pressed while the repair is inside the open: the
        # CAT keying goes out at once — the repair holds no lock the
        # command path needs, and the transmit leg is not the repair's.
        # ``pump.finish`` drives the virtual clock for the effect lane.
        t0 = clock()
        on = await pump.finish(
            composition.authority.submit_ptt(True, "test-owner"), "PTT pressed"
        )
        await pump.finish(on.wait_settlement(), "PTT pressed settled")
        assert clock() - t0 < 1.0, "transmit on waited for the audio repair"
        assert b"TX1;" in writes
        assert rig.driver.tx_running is False  # the repair armed no TX leg

        # (a) the CAT "transmit off" — the release — goes out at once too.
        t1 = clock()
        off = await pump.finish(
            composition.authority.submit_ptt(False, "test-owner"), "PTT released"
        )
        await pump.finish(off.wait_settlement(), "PTT release settled")
        assert clock() - t1 < 1.0, "transmit off waited for the audio repair"
        assert b"TX0;" in writes

        # (c) a frequency command goes out at once too.
        t2 = clock()
        await pump.finish(radio.set_freq(14_074_000))
        assert clock() - t2 < 1.0, "the frequency command waited for the repair"
        assert b"FA014074000;" in writes

        # The repair ends without harm: audio comes back by itself.
        await _wait_audio_back(rig)
    finally:
        try:
            await _teardown(rig, server, writers, stop, keepalive)
        finally:
            termination = asyncio.Event()
            termination.set()
            await pump.finish(composition.shutdown(termination), "composition shutdown")
