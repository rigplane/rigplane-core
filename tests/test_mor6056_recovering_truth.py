"""MOR-6056, work A1 parts 3 and 4 (A2: both USB families).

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

import pytest
from _order_sensitive_radios import ExclusiveUsbRadio, LanLikeRadio
from test_audio_session_health import (
    _TIMEOUT,
    _ManualClock,
    _clocked_session,
    _stamp_heartbeat,
)
from test_mor6056_real_power_cycle import (
    _block,
    _expect_block,
    _inject,
    _newest_tx_stream,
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

from rigplane.audio import AudioPacket
from rigplane.audio import session as session_module
from rigplane.audio.bus import AudioBus
from rigplane.audio.session import AudioSession, AudioSessionState
from rigplane.audio.usb_driver import AudioAlreadyStartedError, AudioNotStartedError
from rigplane.testing.timing import await_until, virtual_clock
from rigplane.web.server import WebConfig, WebServer

_PACKET = AudioPacket(ident=0x0080, send_seq=1, data=b"\x01\x00" * 160)


async def _wait_state(rig, state, description):
    session = rig.radio.audio_session
    await rig.pump.wait_for(
        lambda: session.state is state or None,
        description=description,
        timeout=60.0,
    )


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_recovering_reported_until_a_new_frame(clock, monkeypatch, personality):
    """Part 3 rule 1: a successful open is no proof.

    The link returns, the repair round closes the dead capture and the
    open of the NEW stream succeeds — and still the session REPORTS
    RECOVERING (reported_state, web snapshot, runtime payload) until the
    first frame of the new stream lands; only then ``rx_resumed`` fires.
    The internal state machine is untouched: it settles at RX_ONLY.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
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
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_last_listener_leaving_recovering_emits_one_idle(
    clock, monkeypatch, personality
):
    """Part 3 rule 2: one idle event, and the snapshot tells the truth.

    The session sits in RECOVERING (the radio is off); the last listener
    leaves. ONE event with state idle goes out, and the connect-time
    snapshot carries the session's CURRENT state — no stale "recovering"
    replayed to a page that opens later.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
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
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_tx_lease_in_recovering_still_opens_tx_audio(
    clock, monkeypatch, personality
):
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
    rig = _power_cycle_rig(personality, clock, monkeypatch)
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
        assert frame in _newest_tx_stream(rig).written_frames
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


class _LegDownWhileRestoring(ExclusiveUsbRadio):
    """A USB-capture radio whose transmit leg is down and whose arm fails
    while ``codec_gone`` stands — the sound has not been restored yet.

    ``close_dead_audio_capture`` is the typed ``DeadAudioCaptureClosable``
    surface that makes it a USB capture: the one-converge rule of a push
    while restoring is the USB rule. A LAN-shaped radio converges on every
    frame instead (``test_lan_pushes_converge_every_frame_while_restoring``).
    """

    def __init__(self) -> None:
        super().__init__()
        self.codec_gone = False
        self.pushed: list[bytes] = []

    async def close_dead_audio_capture(self) -> None:
        """DeadAudioCaptureClosable: both legs of the device go down."""
        self.rx_running = False
        self.tx_running = False

    async def start_tx(self) -> None:
        self.calls.append("start_tx")
        if self.codec_gone:
            raise RuntimeError("codec gone")
        await super().start_tx()

    async def push_tx(self, audio_data: bytes) -> None:
        await super().push_tx(audio_data)
        self.pushed.append(audio_data)


async def test_twenty_pushes_while_restoring_converge_once_then_wait_for_the_leg() -> (
    None
):
    """A push that cannot reach the radio while the sound is being
    restored is DROPPED, never raised (MOR-6056).

    A USB capture (the typed ``DeadAudioCaptureClosable`` surface): its
    leg is down and its arm fails. The FIRST push of the episode
    converges — ONE arm attempt — and is dropped; the nineteen that
    follow are dropped at once: no arm attempt, no wait for the session
    lock. A repair (here the re-establish edge) brings the leg back, and
    the next push of the same episode reaches the radio without a
    converge. The episode over, a push is the push of a healthy session.
    """
    radio = _LegDownWhileRestoring()
    clock = _ManualClock()
    session = _clocked_session(radio, clock)
    caught = _WarningLines(session_module.logger)
    try:
        sub = await session.subscribe_rx("listener")
        lease = await session.acquire_tx("wsjt-x")
        assert session.reported_state is AudioSessionState.RX_TX
        radio.tx_running = False  # the leg died; the stream still receives
        radio.codec_gone = True
        clock.advance(2 * _TIMEOUT)
        assert await await_until(
            lambda: session.reported_state is AudioSessionState.RECOVERING
        )

        arms = radio.calls.count("start_tx")
        for n in range(20):
            await lease.push(bytes([n]) * 8)
        assert radio.calls.count("start_tx") == arms + 1, radio.calls
        assert radio.pushed == []

        # The repair has the leg live again (the codec is back): the next
        # push of the episode reaches the radio, with no arm of its own.
        radio.codec_gone = False
        await session.reestablish()
        assert session.reported_state is AudioSessionState.RECOVERING
        arms = radio.calls.count("start_tx")
        await lease.push(b"\x2a" * 8)
        assert radio.pushed == [b"\x2a" * 8]
        assert radio.calls.count("start_tx") == arms, radio.calls

        # The episode over: a push is a healthy session's push.
        _stamp_heartbeat(radio, session, clock)
        assert await await_until(
            lambda: session.reported_state is AudioSessionState.RX_TX
        )
        await lease.push(b"\x2b" * 8)
        assert radio.pushed == [b"\x2a" * 8, b"\x2b" * 8]
        assert _restoring(caught) == [_LINE], caught.lines
        await lease.release()
        await sub.release()
    finally:
        caught.detach(session_module.logger)


class _LanBlipRadio(LanLikeRadio):
    """A LAN-shaped radio: no ``DeadAudioCaptureClosable`` surface, so no
    USB capture to repair and no stream a push could re-open. Its transmit
    arm and its push fail while ``arm_error`` / ``push_error`` stand; the
    frames that reached it are recorded."""

    def __init__(self) -> None:
        super().__init__()
        self.arm_error: Exception | None = None
        self.push_error: Exception | None = None
        self.pushed: list[bytes] = []

    async def start_tx(self) -> None:
        if self.arm_error is not None:
            self.calls.append("start_tx")
            raise self.arm_error
        await super().start_tx()

    async def push_tx(self, audio_data: bytes) -> None:
        if self.push_error is not None:
            raise self.push_error
        await super().push_tx(audio_data)
        self.pushed.append(audio_data)


async def test_lan_pushes_converge_every_frame_while_restoring() -> None:
    """A network radio keeps what it had: every push converges (MOR-6056).

    The one-converge rule (the later pushes of an episode only while the
    leg is live) is the USB capture's: its converge can re-open the
    device and take seconds. On a LAN-shaped radio, RECOVERING with the
    leg down, the FIRST frame's converge fails with a transient
    ``ConnectionError`` — dropped, never raised, the one warning written
    — and the SECOND frame converges again and reaches the radio: the
    same transmission. Under the USB rule the rest of it stayed silent.
    """
    radio = _LanBlipRadio()
    clock = _ManualClock()
    session = _clocked_session(radio, clock)
    caught = _WarningLines(session_module.logger)
    try:
        sub = await session.subscribe_rx("listener")
        lease = await session.acquire_tx("wsjt-x")
        assert session.reported_state is AudioSessionState.RX_TX
        radio.state = "receiving"  # the leg died; the stream still receives
        radio.arm_error = ConnectionError("link blip")
        clock.advance(2 * _TIMEOUT)
        assert await await_until(
            lambda: session.reported_state is AudioSessionState.RECOVERING
        )

        arms = radio.calls.count("start_tx")
        # The first frame: its converge meets the blip — dropped, never raised.
        await lease.push(b"\x01" * 8)
        assert radio.pushed == []
        assert radio.calls.count("start_tx") == arms + 1, radio.calls
        # The blip is over: the second frame converges AGAIN and reaches
        # the radio — the same transmission, the one warning.
        radio.arm_error = None
        await lease.push(b"\x02" * 8)
        assert radio.pushed == [b"\x02" * 8]
        assert radio.calls.count("start_tx") == arms + 2, radio.calls
        assert _restoring(caught) == [_LINE], caught.lines
        await lease.release()
        await sub.release()
    finally:
        caught.detach(session_module.logger)


async def test_lan_push_arming_only_the_transmit_leg_keeps_the_silence_reference() -> (
    None
):
    """A network radio keeps what it had: a push opens no stream (MOR-6056).

    The digital-TX path (FT8/WSJT-X over the companion): only a transmit
    lease is held, and its push arms the lone transmit leg. No stream was
    opened, so the receive silence reference stays where it was; moving
    it is the USB capture's rule, whose converge can re-open the duplex.
    """
    radio = LanLikeRadio()
    clock = _ManualClock()
    session = _clocked_session(radio, clock)
    lease = await session.acquire_tx("wsjt-x")
    assert session.state is AudioSessionState.IDLE  # a bare lease defers the arm
    armed_before = session._rx_armed_at
    try:
        await lease.push(b"\x07" * 8)
        assert session.state is AudioSessionState.TX_ONLY
        assert radio.state == "transmitting" and radio.calls == ["start_tx"]
        assert session._rx_armed_at == armed_before
    finally:
        await lease.release()


async def test_push_error_reaches_the_caller_once_no_listener_is_left() -> None:
    """No restoration without a listener (MOR-6056).

    The repair failed and the last receive listener left; the transmit
    lease stays. ``rx_restore_failed`` still stands (only frames clear
    it), but nothing is being restored for anyone — a transmit error is a
    transmit error again and reaches the caller (the bridge degrades,
    MOR-242) instead of being dropped for ever behind a failure nobody is
    left to see.
    """
    radio = _LanBlipRadio()
    clock = _ManualClock()
    session = _clocked_session(radio, clock)
    caught = _WarningLines(session_module.logger)
    sub = lease = None
    try:
        sub = await session.subscribe_rx("listener")
        lease = await session.acquire_tx("wsjt-x")
        session.mark_rx_restore_failed()
        assert session.rx_restore_failed

        # The last listener leaves; the lease stays, the failure stands.
        await sub.release()
        sub = None
        assert session.rx_demand == 0 and session.tx_demand == 1
        assert session.rx_restore_failed

        radio.push_error = ConnectionError("link blip")
        with pytest.raises(ConnectionError, match="link blip"):
            await lease.push(b"\x02" * 8)
        assert radio.pushed == []
        assert _restoring(caught) == [], caught.lines
    finally:
        caught.detach(session_module.logger)
        if lease is not None:
            await lease.release()
        if sub is not None:
            await sub.release()


class _DeadDuplexRadio:
    """An exclusive-codec radio with the typed dead-capture close
    (MOR-6056). Every stream open is counted, plain and duplex;
    ``stop_tx`` hands the device back to plain receive while an RX
    callback is wired (``UsbAudioDriver.stop_tx``, MOR-546)."""

    audio_setup_order = "atomic"

    def __init__(self) -> None:
        self.audio_bus = AudioBus(self)
        self.opens: list[str] = []
        self.closed = 0
        self.rx_open = False
        self.duplex_open = False
        self.rx_callback: object | None = None

    @property
    def tx_running(self) -> bool:
        return self.duplex_open

    def _open(self, kind: str) -> None:
        self.opens.append(kind)

    async def start_rx(
        self, callback: object, *, jitter_depth: int | None = None
    ) -> None:
        self.rx_callback = callback
        if self.duplex_open:
            return  # RX joins the running duplex stream
        if self.rx_open:
            raise AudioAlreadyStartedError("RX stream already started.")
        self._open("rx")
        self.rx_open = True

    async def stop_rx(self) -> None:
        self.rx_callback = None
        if not self.duplex_open:
            self.rx_open = False

    async def start_tx(self) -> None:
        if self.duplex_open:
            raise AudioAlreadyStartedError("TX stream already started.")
        self._open("duplex")
        self.rx_open = False  # a live plain stream yields the device
        self.duplex_open = True

    async def stop_tx(self) -> None:
        if not self.duplex_open:
            return
        self.duplex_open = False
        if self.rx_callback is not None:
            self._open("rx")
            self.rx_open = True

    async def close_dead_audio_capture(self) -> None:
        self.closed += 1
        self.rx_callback = None
        self.rx_open = False
        self.duplex_open = False

    async def push_tx(self, audio_data: bytes) -> None:
        if not self.duplex_open:
            raise AudioNotStartedError("TX not armed")


async def test_recover_edge_closes_the_dead_duplex_first_and_opens_one_stream() -> None:
    """One repair round, ONE stream (MOR-6056).

    A held lease, the duplex stream dead (its ``running`` flag is still
    up, no frame arrives). The re-establish edge closes it FIRST, both
    legs, then opens the duplex ONCE and receive joins it — not
    stop-transmit (a plain stream back), the re-arm closing that and
    opening another, and then the duplex: three opens, and a frame of a
    temporary stream reading as restored sound.
    """
    radio = _DeadDuplexRadio()
    session = AudioSession(radio)
    sub = await session.subscribe_rx("listener")
    lease = await session.acquire_tx("audio-bridge")
    assert radio.opens == ["rx", "duplex"] and radio.tx_running
    radio.opens.clear()

    await session.reestablish()

    assert radio.closed == 1
    assert radio.opens == ["duplex"], radio.opens
    assert radio.tx_running and session.bus.rx_active
    await lease.release()
    await sub.release()


async def test_recover_edge_opens_a_new_stream_for_a_lone_transmit_lease() -> None:
    """No listener, a held lease, the shared device gone and back (MOR-7119).

    The dead duplex stream still reads as running and still takes frames, so
    the recovery that trusted it would leave the transmission silent.
    """
    radio = _DeadDuplexRadio()
    session = AudioSession(radio)
    lease = await session.acquire_tx("web-tx")
    await lease.push(b"\x01" * 8)
    assert radio.opens == ["duplex"]
    radio.opens.clear()

    await session.reestablish()

    assert radio.closed == 1 and radio.opens == ["duplex"]
    assert session.state is AudioSessionState.TX_ONLY
    await lease.release()
    assert not radio.tx_running and session.state is AudioSessionState.IDLE


async def test_last_listener_leaving_a_dead_stream_closes_it_for_the_next_push() -> (
    None
):
    """RECOVERING, a held lease, the last listener leaves (MOR-7119): the dead
    duplex is closed, the page is told once that nothing is being restored,
    and the next frame opens a new stream."""
    now = [100.0]
    radio = _DeadDuplexRadio()
    session = AudioSession(radio, monotonic=lambda: now[0])
    events: list[tuple[str, AudioSessionState]] = []
    session.add_listener(lambda event: events.append((event.reason, event.state)))
    sub = await session.subscribe_rx("listener")
    lease = await session.acquire_tx("web-tx")
    now[0] += 10.0
    session._check_liveness_locked()
    assert session.reported_state is AudioSessionState.RECOVERING
    radio.opens.clear()

    await sub.release()

    assert radio.closed == 1 and radio.opens == []
    assert events[-1] == ("rx_idle", AudioSessionState.IDLE)
    await lease.push(b"\x01" * 8)
    assert radio.opens == ["duplex"]
    assert session.state is AudioSessionState.TX_ONLY
    await lease.release()


async def test_recover_edge_closes_nothing_while_frames_are_fresh() -> None:
    """Frames arriving: the stream is live and the typed close is not asked."""
    radio = _DeadDuplexRadio()
    session = AudioSession(radio)
    sub = await session.subscribe_rx("listener")
    lease = await session.acquire_tx("audio-bridge")
    radio.audio_bus._on_opus_packet(_PACKET)

    await session.reestablish()

    assert radio.closed == 0
    assert radio.tx_running and session.bus.rx_active
    await lease.release()
    await sub.release()


@pytest.mark.parametrize("lease", [False, True])
async def test_recover_edge_with_a_dead_stream_opens_exactly_one_stream(lease) -> None:
    """A dead stream with no transmit leg (the ``RX_ONLY`` target) or with
    the lease released during the outage: the re-establish edge asks for
    exactly ONE stream — a plain capture, since no transmit remains."""
    radio = _DeadDuplexRadio()
    session = AudioSession(radio)
    sub = await session.subscribe_rx("listener")
    held = await session.acquire_tx("audio-bridge") if lease else None
    if held is not None:
        # The lease is released before the radio comes back: the plain
        # stream that release leaves is the dead stream of this test.
        await held.release()
    radio.opens.clear()

    await session.reestablish()

    assert len(radio.opens) == 1, radio.opens
    assert session.bus.rx_active and not radio.tx_running
    await sub.release()


class _RepairableDeadDuplexRadio(_DeadDuplexRadio):
    """``_DeadDuplexRadio`` plus the ``RxRepairRadio`` surface, so the
    session owns a silence-repair loop whose rounds are counted."""

    def __init__(self) -> None:
        super().__init__()
        self.link_up = True
        self.transmitting = False
        self.teardowns = 0
        self.rebuilds = 0
        self.failed = 0
        self._admission = asyncio.Lock()

    def rx_repair_link_up(self) -> bool:
        return self.link_up

    def rx_repair_connection_generation(self) -> tuple[int, int]:
        return (0, 0)

    def rx_repair_transmitting(self) -> bool:
        return self.transmitting

    async def rx_repair_teardown_transport(self) -> None:
        self.teardowns += 1

    async def rx_repair_rebuild_transport(self) -> None:
        self.rebuilds += 1

    def rx_repair_tx_admission(self) -> asyncio.Lock:
        return self._admission

    def rx_repair_report_failed(self) -> None:
        self.failed += 1

    async def rx_repair_wait_device_list(self) -> None:
        return None


async def test_repair_round_yields_to_a_just_rearmed_session() -> None:
    """A2, correction 1 in the reverse order: the reconnect tail opened
    the stream FIRST, and the repair task that waited for the session
    lock must not close this just-opened stream.

    No frame of the new stream has come yet, so the frame verdict alone
    would call it dead; the facts that decide already exist — the session
    left RECOVERING and the arm is younger than the liveness window
    (``_state``, ``_rx_armed_at``). The round returns without a teardown
    and without a close; if frames still do not come, the watchdog
    declares the silence again and the repair runs — the yield parks
    nothing for good.
    """
    radio = _RepairableDeadDuplexRadio()
    radio.link_up = False  # the outage: every repair offer is refused
    clock = _ManualClock()
    session = _clocked_session(radio, clock)
    sub = await session.subscribe_rx("listener")
    lease = await session.acquire_tx("audio-bridge")
    assert radio.opens == ["rx", "duplex"]
    clock.advance(2 * _TIMEOUT)
    assert await await_until(lambda: session.state is AudioSessionState.RECOVERING)
    repair = session._rx_repair
    assert repair is not None

    # The link returns; the watchdog's per-tick offer starts the repair
    # task, and the reconnect tail wins the race for the session lock: it
    # re-arms the held demand (its own dead-stream close and ONE fresh
    # open), leaving the session in RX_TX inside the startup window.
    radio.link_up = True
    async with session._lock:
        repair.offer_repair()
        task = repair._audio_silence_repair_task
        assert task is not None
        await session._reestablish_locked()  # the reconnect tail
        assert session.state is AudioSessionState.RX_TX
        opens_after_tail = len(radio.opens)
        teardowns_after_tail = radio.teardowns

    await asyncio.wait_for(task, timeout=5.0)
    assert radio.teardowns == teardowns_after_tail
    assert len(radio.opens) == opens_after_tail
    assert session.state is AudioSessionState.RX_TX

    # No frame ever comes: the watchdog declares the silence again and
    # the repair really runs — the yield parked nothing. (The repair's
    # round flips the state back to RX_TX at once, so the re-declaration
    # is pinned on the rx_silent event and the round, not the state.)
    events: list[str] = []
    session.add_listener(lambda event: events.append(event.reason))
    clock.advance(2 * _TIMEOUT)
    assert await await_until(lambda: radio.teardowns > 0 or None)
    assert "rx_silent" in events
    await repair.cancel()
    await lease.release()
    await sub.release()


def _newest_running_capture(backend):
    """The capture that carries frames now: the duplex stream after a
    transmit arm on the shared macOS codec, the plain one elsewhere."""
    running = [
        stream
        for stream in (*backend.rx_streams, *backend.duplex_streams)
        if stream.running
    ]
    return running[-1] if running else None


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_reconnect_tail_keeps_the_healthy_duplex(clock, monkeypatch, personality):
    """A2, correction 1: a late reconnect tail must not tear down a
    stream that already lives.

    The radio is back, the repair has already opened the duplex and
    frames flow; NOW the backend's own reconnect tail gets the session
    lock (the recover edge, ``session.reestablish()``). Nothing was
    closed — the frames are fresh — and the transmit leg is live, so the
    healthy stream stays: no stop_tx, no stop_rx, no device open, the
    state is RX_TX. Before the correction the edge ran
    stop_tx / re-arm / start_tx on it: two device opens on the shared
    macOS codec, one on the Windows pair, and a cut transmission on the
    way.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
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

        lease = await pump.finish(session.acquire_tx("audio-bridge"), "the TX lease")
        await pump.wait_for(
            lambda: rig.driver.tx_running or None,
            description="the TX leg armed",
            timeout=60.0,
        )
        # A fresh frame of the stream the late tail is about to meet.
        _newest_running_capture(backend).inject_frame(_block(2))
        await pump.elapse(0.05, "block 2 delivery")
        await _expect_block(reader, pump, 2)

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

        # The backend's own reconnect tail, arriving after the repair.
        await pump.finish(session.reestablish(), "the late reconnect tail")

        assert stops == [], stops
        assert backend.open_attempts == opens_before, (
            f"{backend.open_attempts - opens_before} device opens by the tail"
        )
        assert rig.driver.tx_running and session.bus.rx_active
        assert session.state is AudioSessionState.RX_TX

        # The stream really lives on: the next block reaches the listener.
        _newest_running_capture(backend).inject_frame(_block(3))
        await pump.elapse(0.05, "block 3 delivery")
        await _expect_block(reader, pump, 3)
        await pump.finish(lease.release(), "the lease release")
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_disconnect_connect_during_the_list_wait_repairs(
    clock, monkeypatch, personality
):
    """Part 4 (1): disconnect()+connect() during the USB list wait.

    The repair waits out a slow USB device-list read when the owner
    disconnects and reconnects. The old generation's trigger must not be
    dropped: audio comes back by itself on a NEW stream.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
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

        # The owner disconnects and reconnects during the wait. The
        # connect's audio tail meets the dead codec: two device opens — the
        # second after the re-scan the real backend runs while no stream is
        # open — each outlasting its topology budget on the slow reader,
        # past the 10 virtual seconds ``finish`` allows one connect.
        await pump.finish(radio.disconnect())
        connect = asyncio.ensure_future(radio.connect())
        await pump.wait_for(
            lambda: connect.done() or None, description="the connect", timeout=60.0
        )
        connect.result()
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
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_power_cycle_during_the_list_wait_repairs(
    clock, monkeypatch, personality
):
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
    rig = _power_cycle_rig(personality, clock, monkeypatch)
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


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
@pytest.mark.parametrize("lease", [False, True], ids=["rx-only", "rx-tx"])
async def test_short_pause_of_the_sound_card_resumes_on_the_old_stream(
    clock, monkeypatch, personality, lease
):
    """The ordinary short pause of a USB sound card (work A2).

    Three seconds without a frame is RECOVERING and the repair is offered
    — but it WAITS (here for the end of a transmission; the USB list read
    is the other wait), and meanwhile the frames come back BY THEMSELVES
    on the OLD stream. The liveness check ends the episode; when the wait
    ends the repair finds the silence over and neither closes nor re-opens
    the healthy stream: no stop, no device open, no ``rx_restore_failed``.
    Exactly one ``rx_resumed``; the state is the demand's; the listener
    keeps getting blocks.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, backend, pump = rig.radio, rig.backend, rig.pump
    session = radio.audio_session
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writers = []
    stop, keepalive = None, None
    # The repair's wait: the radio transmits until the test says else.
    transmitting = [True]
    monkeypatch.setattr(radio, "rx_repair_transmitting", lambda: transmitting[0])
    expected = AudioSessionState.RX_TX if lease else AudioSessionState.RX_ONLY
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer = await _ws_audio_start(server, pump)
        writers.append(writer)
        await _inject(backend, pump, 1)
        await _expect_block(reader, pump, 1)
        held = (
            await pump.finish(session.acquire_tx("audio-bridge"), "the TX lease")
            if lease
            else None
        )
        old_stream = _newest_running_capture(backend)
        assert session.state is expected

        events: list[str] = []
        session.add_listener(lambda event: events.append(event.reason))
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
        # A repair ROUND is a transport teardown and rebuild (RxRepairRadio):
        # counted on the radio, as the stops are on the driver.
        rounds: list[str] = []
        real_teardown = radio.rx_repair_teardown_transport
        real_rebuild = radio.rx_repair_rebuild_transport

        async def counted_teardown(*args, **kwargs):
            rounds.append("teardown")
            await real_teardown(*args, **kwargs)

        async def counted_rebuild(*args, **kwargs):
            rounds.append("rebuild")
            await real_rebuild(*args, **kwargs)

        monkeypatch.setattr(radio, "rx_repair_teardown_transport", counted_teardown)
        monkeypatch.setattr(radio, "rx_repair_rebuild_transport", counted_rebuild)

        # The pause: RECOVERING is shown, the repair is offered and waits.
        await pump.wait_for(
            lambda: (session.state is AudioSessionState.RECOVERING) or None,
            description="the silence seen",
            timeout=60.0,
        )
        await pump.wait_for(
            lambda: session.rx_repair_running or None,
            description="the repair offered",
            timeout=60.0,
        )
        assert session.reported_state is AudioSessionState.RECOVERING
        assert events == ["rx_silent"], events
        assert session.bus.rx_active, "the waiting repair closed the stream"

        # The sound card catches up BY ITSELF: frames on the SAME stream.
        old_stream.inject_frame(_block(2))
        await pump.elapse(0.05, "block 2 delivery")
        await pump.wait_for(
            lambda: (session.reported_state is expected) or None,
            description="the episode over on the resumed frames",
            timeout=60.0,
        )
        # The wait ends: the repair finds the silence over and ends
        # without a round.
        transmitting[0] = False
        await pump.wait_for(
            lambda: (not session.rx_repair_running) or None,
            description="the waiting repair ended",
            timeout=60.0,
        )

        assert stops == [], stops
        assert rounds == [], rounds
        assert backend.open_attempts == opens_before, (
            f"{backend.open_attempts - opens_before} device opens by the repair"
        )
        assert _newest_running_capture(backend) is old_stream
        assert not session.rx_restore_failed
        assert "rx_restore_failed" not in events
        assert session.state is expected
        assert events.count("rx_resumed") == 1, events

        # The listener keeps getting blocks, on the same stream.
        await _expect_block(reader, pump, 2)
        old_stream.inject_frame(_block(3))
        await pump.elapse(0.05, "block 3 delivery")
        await _expect_block(reader, pump, 3)
        assert stops == [] and rounds == [] and backend.open_attempts == opens_before
        assert events.count("rx_resumed") == 1, events
        if held is not None:
            await pump.finish(held.release(), "the lease released")
    finally:
        await _teardown(rig, server, writers, stop, keepalive)


class _RepairableLanRadio(LanLikeRadio):
    """``LanLikeRadio`` plus the ``RxRepairRadio`` surface — and WITHOUT
    the typed ``DeadAudioCaptureClosable`` close (a network radio): the
    repair's first-round yield to a just re-armed session must not act
    on it; its path stays as it was."""

    def __init__(self) -> None:
        super().__init__()
        self.link_up = True
        self.transmitting = False
        self.teardowns = 0
        self.rebuilds = 0
        self.failed = 0
        self._admission = asyncio.Lock()

    def rx_repair_link_up(self) -> bool:
        return self.link_up

    def rx_repair_connection_generation(self) -> tuple[int, int]:
        return (0, 0)

    def rx_repair_transmitting(self) -> bool:
        return self.transmitting

    async def rx_repair_teardown_transport(self) -> None:
        self.teardowns += 1

    async def rx_repair_rebuild_transport(self) -> None:
        self.rebuilds += 1

    def rx_repair_tx_admission(self) -> asyncio.Lock:
        return self._admission

    def rx_repair_report_failed(self) -> None:
        self.failed += 1

    async def rx_repair_wait_device_list(self) -> None:
        return None


async def test_repair_round_does_not_yield_without_the_typed_close() -> None:
    """A2, completion 2: the first-round yield is the USB capture's.

    The same race as ``test_repair_round_yields_to_a_just_rearmed_session``
    — the reconnect tail won the lock, re-armed the held demand and left
    the session in RX_ONLY inside the startup window — but on a radio
    WITHOUT the typed dead-capture surface (a network radio). The round
    does NOT yield to the fresh arm: it runs its teardown, the path it
    always had. Without the typed gate the yield acted on every radio.
    """
    radio = _RepairableLanRadio()
    radio.link_up = False  # the outage: every repair offer is refused
    clock = _ManualClock()
    session = _clocked_session(radio, clock)
    sub = await session.subscribe_rx("listener")
    clock.advance(2 * _TIMEOUT)
    assert await await_until(lambda: session.state is AudioSessionState.RECOVERING)
    repair = session._rx_repair
    assert repair is not None

    # The link returns; the watchdog's per-tick offer starts the repair
    # task, and the reconnect tail wins the race for the session lock: it
    # re-arms the held demand, leaving the session in RX_ONLY inside the
    # startup window, still REPORTING RECOVERING.
    radio.link_up = True
    async with session._lock:
        repair.offer_repair()
        task = repair._audio_silence_repair_task
        assert task is not None
        await session._reestablish_locked()  # the reconnect tail
        assert session.state is AudioSessionState.RX_ONLY
        assert session.reported_state is AudioSessionState.RECOVERING

    # No typed surface: the round does not yield — it runs its teardown.
    assert await await_until(lambda: radio.teardowns > 0 or None)
    await repair.cancel()
    await sub.release()
