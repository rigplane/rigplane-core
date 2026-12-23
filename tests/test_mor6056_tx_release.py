"""MOR-6056 rule 4: the transmit release never waits for audio work.

A power-cycle return runs the audio work (the dead capture's close and
re-open) in the session's own re-establish — the silence-repair task for
Yaesu, the reconnect tail for Icom — never ahead of the link's usability;
here every USB device-list read takes 6 virtual seconds, so the re-open
sits INSIDE the device open long enough to transmit against it. Pins, on
the real reconnect machinery over the fake cable (the ``YaesuCatPoller``
respectively the CI-V link watchdog), with the production
managed-transmit composition installed before the connect — the path a
browser's PTT press and release take
(``ControlHandler._enqueue_managed_ptt`` ->
``ManagedTxAuthority.submit_ptt``):

(a) the CAT "transmit off" goes out at once while the re-open is inside
    that open;
(b) transmit pressed during the open is keyed at once too — the transmit
    leg is neither closed nor delayed by the audio work, and the re-open
    ends without harm;
(c) a frequency command goes out at once as well.
"""

import asyncio
from test_mor6056_real_power_cycle import (
    _block,
    _expect_block,
    _inject,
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
from test_mor6056_recovering_truth import _newest_running_capture
from test_serial_link_health import _patch_serial_monotonic

import pytest

from rigplane.audio.session import AudioSessionState
from rigplane.core.state_store import StateStore
from rigplane.core.types import bcd_encode
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.testing.timing import virtual_clock
from rigplane.web.server import WebConfig, WebServer


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_tx_release_never_waits_for_audio_repair(
    clock, monkeypatch, tmp_path, personality
):
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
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
        if rig.poller is not None:
            await pump.finish(
                composition.transport_ready(radio._transport._writer),
                "the composition told the live transport",
            )
        # Icom: the connect armed the composition on the CI-V transport.

        # Every USB device-list read now takes 6 virtual seconds.
        pump.slow = True
        await _power_off(rig)
        await _wait_link_down(rig)
        await clock.elapse(30.0)
        await _power_on(rig)
        await _wait_link_up(rig)
        # The return's re-open is inside the device open: its USB list
        # read is blocked in the fake slow reader.
        await pump.wait_for(
            lambda: pump._live_record() is not None,
            description="the audio work inside the device open",
            timeout=60.0,
        )
        assert pump._live_record() is not None
        writes = rig.cable.writer.writes

        # (b) transmit is pressed while the re-open is inside the open:
        # the keying goes out at once — the audio work holds no lock the
        # command path needs, and the transmit leg is not the re-open's.
        # ``pump.finish`` drives the virtual clock for the effect lane.
        t0 = clock()
        on = await pump.finish(
            composition.authority.submit_ptt(True, "test-owner"), "PTT pressed"
        )
        await pump.finish(on.wait_settlement(), "PTT pressed settled")
        assert clock() - t0 < 1.0, "transmit on waited for the audio repair"
        if personality == "icom":
            assert any(w[4:-1] == b"\x1c\x00\x01" for w in writes), writes
        else:
            assert b"TX1;" in writes
        assert rig.driver.tx_running is False  # the re-open armed no TX leg

        # (a) the "transmit off" — the release — goes out at once too.
        t1 = clock()
        off = await pump.finish(
            composition.authority.submit_ptt(False, "test-owner"), "PTT released"
        )
        await pump.finish(off.wait_settlement(), "PTT release settled")
        assert clock() - t1 < 1.0, "transmit off waited for the audio repair"
        if personality == "icom":
            assert any(w[4:-1] == b"\x1c\x00\x00" for w in writes), writes
        else:
            assert b"TX0;" in writes

        # (c) a frequency command goes out at once too.
        t2 = clock()
        # On Icom the cable's fake peer answers no frequency SET, so there
        # the pin is the write itself: the CI-V frame that SETS the
        # frequency (command 0x05 with the BCD payload) on the wire in
        # under a second while the re-open still sits in its device open —
        # matching the frame, not just any write: a keepalive must not
        # pass this pin. The unanswered command is then dropped by the
        # caller.
        if personality == "icom":
            want = b"\x05" + bcd_encode(14_074_000)
            set_task = asyncio.ensure_future(radio.set_freq(14_074_000))
            try:
                await pump.wait_for(
                    lambda: any(w[4:-1] == want for w in writes) or None,
                    description="the frequency SET frame on the wire",
                    timeout=5.0,
                )
                assert clock() - t2 < 1.0, "the frequency command waited for the repair"
            finally:
                set_task.cancel()
                await asyncio.gather(set_task, return_exceptions=True)
        else:
            await pump.finish(radio.set_freq(14_074_000))
            assert clock() - t2 < 1.0, "the frequency command waited for the repair"
            assert b"FA014074000;" in writes

        # The re-open ends without harm: audio comes back by itself.
        await _wait_audio_back(rig)
    finally:
        try:
            await _teardown(rig, server, writers, stop, keepalive)
        finally:
            termination = asyncio.Event()
            termination.set()
            await pump.finish(composition.shutdown(termination), "composition shutdown")


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_second_listener_joining_mid_transmission_cuts_nothing(
    clock, monkeypatch, tmp_path, personality
):
    """A2, correction 2: a listener joining RECOVERING mid-transmission
    only joins the held demand.

    The bridge transmits (the TX lease held, PTT keyed through the
    production managed-transmit path) while the session sits in
    RECOVERING on a silent capture; a browser tab opens at that moment.
    The subscribe must not close the dead capture (both legs of the
    device on the shared codec), must not stop the transmit leg, must
    open nothing, raises nothing and emits no ``rx_reopened`` — the
    state stays RECOVERING and is reported so. The repair, offered on
    every watchdog tick, does the work once the release comes, and then
    BOTH listeners get the frames. Before the correction the subscribe
    ran the recover converge on the spot and the transmission went out
    without sound.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, backend, pump = rig.radio, rig.backend, rig.pump
    session = radio.audio_session
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    await composition.bind_state_store(StateStore())
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writers = []
    stop, keepalive = None, None
    events = []
    session.add_listener(events.append)
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer = await _ws_audio_start(server, pump)
        writers.append(writer)
        if rig.poller is not None:
            await pump.finish(
                composition.transport_ready(radio._transport._writer),
                "the composition told the live transport",
            )
        # Icom: the connect armed the composition on the CI-V transport.
        await _inject(backend, pump, 1)
        await _expect_block(reader, pump, 1)

        # The bridge transmits: the lease held, PTT keyed.
        lease = await pump.finish(session.acquire_tx("wsjt-x"), "the bridge lease")
        on = await pump.finish(
            composition.authority.submit_ptt(True, "test-owner"), "PTT pressed"
        )
        await pump.finish(on.wait_settlement(), "PTT pressed settled")
        await pump.wait_for(
            lambda: radio.rx_repair_transmitting() or None,
            description="the transmission seen",
            timeout=60.0,
        )

        # The capture goes silent: RECOVERING, the repair parked on the
        # transmission.
        await pump.wait_for(
            lambda: (session.state is AudioSessionState.RECOVERING) or None,
            description="the silence seen",
            timeout=60.0,
        )

        opens_before = backend.open_attempts
        stops: list[str] = []
        real_stop_tx = rig.driver.stop_tx
        real_stop_rx = rig.driver.stop_rx

        async def counted_stop_tx(*args, **kwargs):
            stops.append("tx")
            await real_stop_tx(*args, **kwargs)

        async def counted_stop_rx(*args, **kwargs):
            stops.append("rx")
            await real_stop_rx(*args, **kwargs)

        monkeypatch.setattr(rig.driver, "stop_tx", counted_stop_tx)
        monkeypatch.setattr(rig.driver, "stop_rx", counted_stop_rx)
        events_seen = len(events)

        # The browser tab opens: it only joins the held demand.
        sub2 = await pump.finish(session.subscribe_rx("browser"), "the second listener")

        assert session.rx_demand == 2
        assert stops == [], stops
        assert backend.open_attempts == opens_before, (
            f"{backend.open_attempts - opens_before} device opens by the join"
        )
        assert session.state is AudioSessionState.RECOVERING
        assert session.reported_state is AudioSessionState.RECOVERING
        assert not [e for e in events[events_seen:] if e.reason == "rx_reopened"]

        # The release comes: the parked repair does the work — the
        # joined listener was already started at the join (the bus still
        # had the stream; the capture itself never dropped in this
        # scenario: it was silent, not gone) and the repair re-opens the
        # dead capture — and then BOTH listeners get the frames fed after
        # it. The wait pins the repair's open: the join no longer marks
        # it, the join starts the listener by itself now.
        off = await pump.finish(
            composition.authority.submit_ptt(False, "test-owner"), "PTT released"
        )
        await pump.finish(off.wait_settlement(), "PTT release settled")
        await pump.wait_for(
            lambda: (not radio.rx_repair_transmitting()) or None,
            description="the transmission over",
            timeout=60.0,
        )
        await pump.wait_for(
            lambda: (backend.open_attempts > opens_before) or None,
            description="the repair's device open after the release",
            timeout=60.0,
        )
        assert sub2._inner.active
        assert backend.open_attempts > opens_before, "the repair opened nothing"
        _newest_running_capture(backend).inject_frame(_block(2))
        await pump.elapse(0.05, "block 2 delivery")
        await _expect_block(reader, pump, 2)
        packet = await pump.finish(sub2.get(), "the second listener's frame")
        assert packet is not None
        await pump.finish(sub2.release(), "the second listener leaves")
        await pump.finish(lease.release(), "the bridge lease released")
    finally:
        try:
            await _teardown(rig, server, writers, stop, keepalive)
        finally:
            termination = asyncio.Event()
            termination.set()
            await pump.finish(composition.shutdown(termination), "composition shutdown")


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_joined_listener_hears_the_stream_resuming_by_itself(
    clock, monkeypatch, tmp_path, personality
):
    """A2, completion 1: the join-only listener is STARTED on the spot
    when the bus still has a stream.

    The bridge transmits (the TX lease held, PTT keyed through the
    production managed-transmit path) while the session sits in
    RECOVERING on a silent capture; a browser tab opens at that moment
    and only joins the held demand. The capture then resumes BY ITSELF
    during the transmission — frames come back on the SAME stream,
    ``_check_liveness_locked`` ends the episode and no repair round
    runs. BOTH listeners must get the block: the joined listener's
    inner subscription was started at the join (the bus registration
    alone — no device open, no stop). Before the completion only a
    later repair round started it, so this listener stayed silent for
    ever while the first one heard the radio.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, backend, pump = rig.radio, rig.backend, rig.pump
    session = radio.audio_session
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
        if rig.poller is not None:
            await pump.finish(
                composition.transport_ready(radio._transport._writer),
                "the composition told the live transport",
            )
        await _inject(backend, pump, 1)
        await _expect_block(reader, pump, 1)

        # The bridge transmits: the lease held, PTT keyed.
        lease = await pump.finish(session.acquire_tx("wsjt-x"), "the bridge lease")
        on = await pump.finish(
            composition.authority.submit_ptt(True, "test-owner"), "PTT pressed"
        )
        await pump.finish(on.wait_settlement(), "PTT pressed settled")
        await pump.wait_for(
            lambda: radio.rx_repair_transmitting() or None,
            description="the transmission seen",
            timeout=60.0,
        )

        # The capture goes silent: RECOVERING, the repair parked on the
        # transmission. The stream itself is still there.
        await pump.wait_for(
            lambda: (session.state is AudioSessionState.RECOVERING) or None,
            description="the silence seen",
            timeout=60.0,
        )
        assert session.bus.rx_active

        opens_before = backend.open_attempts
        stops: list[str] = []
        real_stop_tx = rig.driver.stop_tx
        real_stop_rx = rig.driver.stop_rx

        async def counted_stop_tx(*args, **kwargs):
            stops.append("tx")
            await real_stop_tx(*args, **kwargs)

        async def counted_stop_rx(*args, **kwargs):
            stops.append("rx")
            await real_stop_rx(*args, **kwargs)

        monkeypatch.setattr(rig.driver, "stop_tx", counted_stop_tx)
        monkeypatch.setattr(rig.driver, "stop_rx", counted_stop_rx)

        # The browser tab opens: it only joins the held demand — and the
        # bus still having a stream, the join STARTS its inner
        # subscription (the bus registration alone: no open, no stop).
        sub2 = await pump.finish(session.subscribe_rx("browser"), "the second listener")
        assert session.rx_demand == 2
        assert session.state is AudioSessionState.RECOVERING
        assert sub2._inner.active
        assert stops == [], stops
        assert backend.open_attempts == opens_before, (
            f"{backend.open_attempts - opens_before} device opens by the join"
        )

        # The capture resumes BY ITSELF during the transmission: frames
        # come back on the SAME stream, the liveness check ends the
        # episode — still no repair round, no open, no stop.
        capture = _newest_running_capture(backend)
        capture.inject_frame(_block(2))
        await pump.elapse(0.05, "block 2 delivery")
        await pump.wait_for(
            lambda: (session.reported_state is AudioSessionState.RX_TX) or None,
            description="the episode over on the resumed frames",
            timeout=60.0,
        )
        assert stops == [], stops
        assert backend.open_attempts == opens_before, (
            f"{backend.open_attempts - opens_before} device opens by the resume"
        )

        # BOTH listeners get the block.
        await _expect_block(reader, pump, 2)
        packet = await pump.finish(sub2.get(), "the second listener's frame")
        assert packet is not None

        off = await pump.finish(
            composition.authority.submit_ptt(False, "test-owner"), "PTT released"
        )
        await pump.finish(off.wait_settlement(), "PTT release settled")
        await pump.finish(sub2.release(), "the second listener leaves")
        await pump.finish(lease.release(), "the bridge lease released")
    finally:
        try:
            await _teardown(rig, server, writers, stop, keepalive)
        finally:
            termination = asyncio.Event()
            termination.set()
            await pump.finish(composition.shutdown(termination), "composition shutdown")
