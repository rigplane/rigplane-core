"""MOR-6056, work A1 parts 3 and 4 (Yaesu only).

Part 3 — "Restoring" tells the truth:

1. After a restart out of RECOVERING the state that events, the web
   snapshot and the runtime payload show stays RECOVERING until a NEW
   frame of the new stream has arrived (``rx_resumed``); a successful
   open is no proof.
2. The last listener leaving while RECOVERING emits ONE event with
   state idle; the snapshot carries the session's CURRENT state, not
   the state inside the last event.
3. A transmit lease in RECOVERING still opens the transmit audio as
   before.

Part 4 — the dropped trigger (``audio/rx_repair.py``): a repair task of
an OLD connection generation ends without repairing, and nobody starts
the next one. The shared loop offers the trigger once for the current
generation: (1) ``disconnect()`` + ``connect()`` during the USB list
wait, (2) a power cycle during the list wait — audio comes back by
itself. An owner ``disconnect()`` still ends everything.
"""

import asyncio
import logging

from _order_sensitive_radios import LanLikeRadio
from test_audio_session_health import (
    _TIMEOUT,
    _ManualClock,
    _clocked_session,
    _stamp_heartbeat,
)
from test_mor6056_real_power_cycle import (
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
from test_serial_link_health import _patch_serial_monotonic
from test_web_server import _ws_send_text

from rigplane.audio import session as session_module
from rigplane.audio.session import AudioSessionState
from rigplane.testing.timing import await_until, virtual_clock
from rigplane.web.server import WebConfig, WebServer


async def _wait_state(rig, state, description):
    session = rig.radio.audio_session
    await rig.pump.wait_for(
        lambda: session.state is state or None,
        description=description,
        timeout=60.0,
    )


@virtual_clock(real_timeout_s=300)
async def test_recovering_reported_until_a_new_frame(clock, monkeypatch):
    """Part 3 rule 1: a successful open is no proof.

    The link returns, the repair round closes the dead capture and the
    open of the NEW stream succeeds — and still the session REPORTS
    RECOVERING (reported_state, web snapshot, runtime payload) until the
    first frame of the new stream lands; only then ``rx_resumed`` fires.
    The internal state machine is untouched: it settles at RX_ONLY.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig("yaesu", clock, monkeypatch)
    radio, backend, pump = rig.radio, rig.backend, rig.pump
    session = radio.audio_session
    events = []
    session.add_listener(events.append)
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
        old_stream = backend.rx_streams[-1]
        await _inject(backend, pump, 1)
        await _expect_block(reader, pump, 1)

        await _power_off(rig)
        await _wait_link_down(rig)
        await clock.elapse(30.0)
        await _wait_state(rig, AudioSessionState.RECOVERING, "the silence seen")

        await _power_on(rig)
        await _wait_link_up(rig)
        await _wait_audio_back(rig, old_stream)
        # The open succeeded — and yet: no frame of the new stream yet.
        # The REPORTED state stays RECOVERING until the first new frame
        # (display only, MOR-6056); the untouched internal machine sits in
        # an RX-bearing state.
        assert session.state in (
            AudioSessionState.RX_ONLY,
            AudioSessionState.RECOVERING,
        )
        assert session.reported_state is AudioSessionState.RECOVERING
        snapshot = server.current_audio_session_event_json()
        assert snapshot is not None and snapshot["state"] == "recovering"
        runtime = server._runtime_audio_session_payload()
        assert runtime["state"] == "recovering"

        # The first frame of the new stream: rx_resumed, and the report
        # tells the truth from then on (the internal machine may flap back
        # to RECOVERING on the next silence window — the EVENT is the
        # resume's proof).
        events.clear()
        await _inject(backend, pump, 2)
        await pump.wait_for(
            lambda: any(e.reason == "rx_resumed" for e in events) or None,
            description="rx_resumed after the new frame",
            timeout=60.0,
        )
        assert session.reported_state is AudioSessionState.RX_ONLY
        snapshot = server.current_audio_session_event_json()
        assert snapshot is not None and snapshot["state"] == "rx_only"
        await _expect_block(reader, pump, 2)
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
async def test_last_listener_leaving_recovering_emits_one_idle(clock, monkeypatch):
    """Part 3 rule 2: one idle event, and the snapshot tells the truth.

    The session sits in RECOVERING (the radio is off); the last listener
    leaves. ONE event with state idle goes out, and the connect-time
    snapshot carries the session's CURRENT state — no stale "recovering"
    replayed to a page that opens later.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig("yaesu", clock, monkeypatch)
    radio, backend, pump = rig.radio, rig.backend, rig.pump
    session = radio.audio_session
    events = []
    session.add_listener(events.append)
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
        await _inject(backend, pump, 1)
        await _expect_block(reader, pump, 1)

        await _power_off(rig)
        await _wait_link_down(rig)
        await _wait_state(rig, AudioSessionState.RECOVERING, "the silence seen")
        snapshot = server.current_audio_session_event_json()
        assert snapshot is not None and snapshot["state"] == "recovering"

        # The last listener leaves while RECOVERING: one idle event.
        await _ws_send_text(writer, '{"type": "audio_stop", "direction": "rx"}')
        await _wait_state(rig, AudioSessionState.IDLE, "idle after the last listener")
        idle_events = [e for e in events if e.reason == "rx_idle"]
        assert len(idle_events) == 1, events
        assert idle_events[0].state is AudioSessionState.IDLE
        snapshot = server.current_audio_session_event_json()
        assert snapshot is not None
        assert snapshot["state"] == "idle"
        # Once: time passing emits no further idle event.
        await clock.elapse(5.0)
        assert [e for e in events if e.reason == "rx_idle"] == idle_events
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
async def test_tx_lease_in_recovering_still_opens_tx_audio(clock, monkeypatch):
    """Part 3 rule 3: a transmit lease in RECOVERING opens the TX leg.

    The repair overlay changes what the session REPORTS, never what a
    held lease does: with the link up and the codec alive but the RX
    heartbeat stale (RECOVERING), acquiring the transmit lease arms the
    transmit audio exactly as before — the leg is up AND a pushed frame
    reaches the stream. A bare leg does not park the silence repair
    (only a transmission does, MOR-6056): the rounds go on and re-arm
    the leg with the capture.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig("yaesu", clock, monkeypatch)
    radio, backend, pump = rig.radio, rig.backend, rig.pump
    session = radio.audio_session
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
        await _inject(backend, pump, 1)
        await _expect_block(reader, pump, 1)

        # No more frames are fed: the heartbeat goes stale — RECOVERING
        # with the link up and the codec alive.
        await _wait_state(rig, AudioSessionState.RECOVERING, "the silence seen")

        lease = await pump.finish(session.acquire_tx("probe"))
        await pump.wait_for(
            lambda: rig.driver.tx_running or None,
            description="the TX leg opening while RECOVERING",
            timeout=60.0,
        )
        # The transmit leg is up: a pushed frame reaches the stream that
        # carries it (read right after the push — a repair round may
        # re-arm the leg, but not between two synchronous statements).
        frame = b"\x3c\xc3" * 960
        await pump.finish(lease.push(frame), "the pushed frame")
        assert rig.driver.tx_running
        assert frame in backend.capture_log[-1].written_frames
        await pump.finish(lease.release())
        await pump.wait_for(
            lambda: (not rig.driver.tx_running) or None,
            description="the TX leg released",
            timeout=60.0,
        )
        assert not rig.driver.tx_running
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


class _WarningLines(logging.Handler):
    """Every WARNING the given logger writes while attached."""

    def __init__(self, logger: logging.Logger) -> None:
        super().__init__(level=logging.WARNING)
        self.lines: list[str] = []
        logger.addHandler(self)

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())

    def detach(self, logger: logging.Logger) -> None:
        logger.removeHandler(self)


_LINE = (
    "event=tx_audio_while_restoring owner=wsjt-x transmit sound from this source "
    "arrived while the receive audio is being restored: the radio transmits "
    "without the sound from this source until the audio is back"
)


def _restoring(caught: _WarningLines) -> list[str]:
    """Only the transmit-while-restoring lines (the watchdog warns too)."""
    return [line for line in caught.lines if "event=tx_audio_while_restoring" in line]


async def test_transmit_sound_while_restoring_is_logged_once_per_episode() -> None:
    """The log trace of a transmission while the sound is being restored.

    Transmit sound pushed while the session REPORTS RECOVERING is never
    refused or delayed — it leaves ONE warning per episode in the log,
    naming the lease owner; the next episode logs again. Sound pushed
    outside an episode leaves nothing.
    """
    clock = _ManualClock()
    radio = LanLikeRadio()
    session = _clocked_session(radio, clock)
    caught = _WarningLines(session_module.logger)
    try:
        sub = await session.subscribe_rx("listener")
        lease = await session.acquire_tx("wsjt-x")
        assert session.reported_state is AudioSessionState.RX_TX
        await lease.push(b"\x01" * 8)
        assert caught.lines == []

        # First episode: two pushes, one line.
        clock.advance(2 * _TIMEOUT)
        assert await await_until(
            lambda: session.reported_state is AudioSessionState.RECOVERING
        )
        await lease.push(b"\x02" * 8)
        await lease.push(b"\x03" * 8)
        assert _restoring(caught) == [_LINE], caught.lines

        # The episode ends: a push leaves nothing; the next episode logs
        # again.
        _stamp_heartbeat(radio, session, clock)
        assert await await_until(
            lambda: session.reported_state is AudioSessionState.RX_TX
        )
        await lease.push(b"\x04" * 8)
        assert _restoring(caught) == [_LINE], caught.lines
        clock.advance(2 * _TIMEOUT)
        assert await await_until(
            lambda: session.reported_state is AudioSessionState.RECOVERING
        )
        await lease.push(b"\x05" * 8)
        assert _restoring(caught) == [_LINE, _LINE], caught.lines
        await lease.release()
        await sub.release()
    finally:
        caught.detach(session_module.logger)


@virtual_clock(real_timeout_s=300)
async def test_disconnect_connect_during_the_list_wait_repairs(clock, monkeypatch):
    """Part 4 (1): disconnect()+connect() during the USB list wait.

    The repair waits out a slow USB device-list read when the owner
    disconnects and reconnects. The old generation's trigger must not be
    dropped: audio comes back by itself on a NEW stream.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig("yaesu", clock, monkeypatch)
    radio, backend, pump = rig.radio, rig.backend, rig.pump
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
        old_stream = backend.rx_streams[-1]
        await _inject(backend, pump, 1)
        await _expect_block(reader, pump, 1)

        # The codec dies while CAT stays up: the silence repair starts.
        pump.slow = True
        backend.set_radio_present(False)
        await _wait_state(rig, AudioSessionState.RECOVERING, "the silence seen")
        # The repair is inside the device open: its USB list read is
        # blocked in the fake slow reader.
        await pump.wait_for(
            lambda: pump._live_record() is not None,
            description="the repair inside the list wait",
            timeout=60.0,
        )

        # The owner disconnects and reconnects during the wait.
        await pump.finish(radio.disconnect())
        await pump.finish(radio.connect())
        backend.set_radio_present(True)

        # Audio comes back by itself on a NEW stream.
        await _wait_audio_back(rig, old_stream)
        assert backend.rx_streams[-1] is not old_stream
        assert radio.audio_session.rx_demand == 1
        await _inject(backend, pump, 2)
        await _expect_block(reader, pump, 2)
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
async def test_power_cycle_during_the_list_wait_repairs(clock, monkeypatch):
    """Part 4 (2): a second power cycle during the USB list wait.

    The radio goes off and comes back; the repair round the watchdog
    offers sits down in the device open, its USB device-list read blocked
    in the fake slow reader. NOW the radio dies a second time: the
    reconnect moves the connection generation under the waiting task,
    which then ends without repairing. The shared loop offers the trigger
    once for the current generation — audio comes back by itself on a NEW
    stream.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig("yaesu", clock, monkeypatch)
    radio, backend, pump = rig.radio, rig.backend, rig.pump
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
        old_stream = backend.rx_streams[-1]
        await _inject(backend, pump, 1)
        await _expect_block(reader, pump, 1)

        # First cycle: the link returns and the repair round the watchdog
        # offers sits down in the device open (the list read is blocked in
        # the fake slow reader).
        pump.slow = True
        await _power_off(rig)
        await _wait_link_down(rig)
        await _power_on(rig)
        await _wait_link_up(rig)
        await pump.wait_for(
            lambda: pump._live_record() is not None,
            description="the repair inside the list wait",
            timeout=60.0,
        )
        assert pump._live_record() is not None

        # The radio dies again while the read is blocked, and returns.
        await _power_off(rig)
        await _wait_link_down(rig)
        await _power_on(rig)
        await _wait_link_up(rig)
        await _wait_audio_back(rig, old_stream)
        assert backend.rx_streams[-1] is not old_stream
        assert radio.audio_session.rx_demand == 1
        await _inject(backend, pump, 2)
        await _expect_block(reader, pump, 2)
    finally:
        await _teardown(rig, server, writers, stop, keepalive)
