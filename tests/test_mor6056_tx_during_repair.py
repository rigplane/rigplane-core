"""MOR-6056 A2: a transmission must never pay for the receive repair.

One rule in the session for every radio: a failed or missing RECEIVE leg
never stops, delays or closes a transmit leg that can work by itself.
Each test names its defect (D1 transmit refused after a failed round,
D2 ``acquire_tx`` waits for a running round, D3 a Yaesu power cycle does
not renew a spent budget). The rig is the one of
``tests/test_mor6056_real_power_cycle.py``: a real serial radio, the real
USB driver, the real reconnect machinery, on a fake sound card whose
stream opens this file refuses by kind — the capture side of the radio
codec gone while its output side stays healthy.

The transmit demand is the session call the web ``audio_start`` (tx)
handler makes — ``audio_session.acquire_tx("web")`` — with its release.
"""

import asyncio
import contextlib
import functools
import json
import logging
import re
import struct
import sys
from types import SimpleNamespace

import pytest
from _audio_rx_heartbeat import advance_rx_silence
from _order_sensitive_radios import ExclusiveUsbRadio, LanLikeRadio
from test_audio import _make_audio_bytes
from test_audio_reconnect_rearm import _connect_fd_only, _reserve_audio_socket
from test_audio_session_health import _fast_session
from test_mor6056_real_power_cycle import (
    _CABLE,
    _TONE_AFTER,
    _TONE_FAILED,
    _block,
    _expect_block,
    _inject_newest,
    _newest_rx_capture,
    _newest_tx_stream,
    _open_gates,
    _power_cycle_rig,
    _power_off,
    _power_on,
    _start_rig,
    _teardown,
    _wait_capture_back,
    _wait_link_down,
    _wait_link_up,
    _wait_tone,
    _ws_audio_start,
)
from test_serial_link_health import _patch_serial_monotonic
from test_web_server import _ws_recv_frame, _ws_send_text

from rigplane.audio import AudioState
from rigplane.audio import session as session_module
from rigplane.audio.backend import FakeAudioBackend
from rigplane.audio.bridge import AudioBridge
from rigplane.audio.session import AudioSession, AudioSessionState, RxSubscription
from rigplane.audio.usb_driver import AudioCaptureOpenTimeoutError
from rigplane.core.state_store import StateStore
from rigplane.core.transport import IcomTransport
from rigplane.runtime.radio import IcomRadio
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.testing.timing import ManualClock, await_until, virtual_clock
from rigplane.web.protocol import (
    AUDIO_CODEC_PCM16,
    MSG_TYPE_AUDIO_TX,
)
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import attach_managed_tx_composition
from rigplane.ws import WS_OP_TEXT

_TX_START = json.dumps({"type": "audio_start", "direction": "tx"})
_TX_STOP = json.dumps({"type": "audio_stop", "direction": "tx"})

_MIC_FRAME = b"\x27\x10" * 960  # the microphone's block
_MIC_FRAME_2 = b"\x27\x11" * 960


def _refuse_opens(rig, monkeypatch) -> set[str]:
    """Refuse stream opens on the radio codec by kind.

    A kind in the returned set fails its open — that side of the device
    is gone; the other kinds open as usual, so the capture can die while
    the output stays healthy (the split Windows devices).
    """
    backend = rig.backend
    refused: set[str] = set()

    def wrap(kind, original):
        def open_(device, **kwargs):
            if kind in refused:
                backend.open_attempts += 1
                raise AudioCaptureOpenTimeoutError(
                    f"test: {kind} on the radio codec refused"
                )
            return original(device, **kwargs)

        return open_

    for kind in ("open_rx", "open_tx", "open_duplex"):
        monkeypatch.setattr(backend, kind, wrap(kind, getattr(backend, kind)))
    return refused


async def _listening(
    clock, monkeypatch, personality, *, managed=False, tmp_path=None
) -> SimpleNamespace:
    """The rig connected, one web listener, block 1 heard.

    ``managed`` installs the production managed-transmit composition
    before the connect — the path a browser's PTT press and release take
    (``tests/test_mor6056_tx_release.py``); the web TX gate opens only
    while it is keyed.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio = rig.radio
    rig.composition = None
    if managed:
        composition = ManagedTxComposition(
            radio,
            config_path=tmp_path / "tx.json",  # type: ignore[operator]
        )
        install_managed_tx_composition(radio, composition)
        await rig.pump.finish(composition.bind_state_store(StateStore()), "bind")
        rig.composition = composition
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    rig.server, rig.writers = server, []
    if managed:
        # What ``web_startup`` does in ``server.start()``, which this rig
        # does not run: without it the TX gate has no authority and every
        # microphone frame is turned away (``dropped_tx_gate_closed``).
        attach_managed_tx_composition(server, rig.composition)
    rig.stop, rig.keepalive = None, None
    try:
        rig.stop, rig.keepalive = await _start_rig(rig, monkeypatch)
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        rig.reader, rig.writer = await _ws_audio_start(server, rig.pump)
        rig.writers.append(rig.writer)
        rig.session = radio.audio_session
        rig.old_capture = _newest_rx_capture(rig)
        await _inject_newest(rig, rig.pump, 1)
        await _expect_block(rig.reader, rig.pump, 1)
    except BaseException:
        await _teardown(rig, server, rig.writers, rig.stop, rig.keepalive)
        raise
    return rig


async def _close(rig) -> None:
    """The teardown, the managed composition included."""
    await _teardown(rig, rig.server, rig.writers, rig.stop, rig.keepalive)
    if rig.composition is not None:
        termination = asyncio.Event()
        termination.set()
        await rig.pump.finish(
            rig.composition.shutdown(termination), "composition shutdown"
        )


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_teardown_with_a_held_gate_ends_and_frees_the_lock(
    clock, monkeypatch, personality
):
    """Repair 2: a teardown with a gate still closed ends normally.

    The holder parks the product on its gate and the body never opens
    it: the teardown opens every gate the rig owns first, so it ends
    within seconds and leaves the session lock free — instead of
    ``server.stop()`` waiting for the lock until the watchdog, with
    the next test then reporting a leaked radio.
    """
    rig = await _listening(clock, monkeypatch, personality)
    session, pump = rig.session, rig.pump
    holder, entered, gate = _lock_holder(session, rig=rig)
    try:
        await pump.wait_for(lambda: entered.is_set() or None, "the holder in")
        assert session._lock.locked()
        await _close(rig)
        await asyncio.gather(holder, return_exceptions=True)
        assert gate.is_set(), "teardown left a rig gate closed"
        assert not session._lock.locked(), "teardown left the session lock held"
    finally:
        gate.set()
        await asyncio.gather(holder, return_exceptions=True)


async def _dead_capture(rig, rounds: str) -> None:
    """The capture dies (CAT up) and the repair spends ``rounds``."""
    rig.refused.add("open_rx")
    if rounds == "all":
        await rig.pump.wait_for(
            lambda: rig.session.rx_restore_failed or None,
            description="the ONE rx_restore_failed",
            timeout=120.0,
        )
    else:
        repair = rig.session._rx_repair
        assert repair is not None
        await rig.pump.wait_for(
            lambda: repair._audio_silence_repair_attempts == 1 or None,
            description="the first round spent",
            timeout=120.0,
        )


async def _mic_on_the_output(rig, lease, frame: bytes) -> None:
    await rig.pump.finish(lease.push(frame), "the microphone frame")
    await _on_the_output(rig, frame)


async def _released(rig) -> None:
    await rig.pump.wait_for(
        lambda: (not rig.session.tx_demand and not rig.driver.tx_running) or None,
        description="the release — no lease, no leg",
        timeout=30.0,
    )
    assert rig.session._tx_leases == []


async def _on_the_output(rig, frame: bytes) -> None:
    """*frame* is written to a stream of the radio codec (any kind)."""
    streams = rig.backend.capture_log

    def carried():
        return (
            any(frame in getattr(stream, "written_frames", ()) for stream in streams)
            or None
        )

    await rig.pump.wait_for(
        carried,
        description="the microphone on the radio's output",
        timeout=30.0,
    )
    assert rig.driver.tx_running, "the transmit leg is not up"


async def _next_text(reader, pump, what):
    """The next text message on *reader*, the pump running while it waits."""

    async def collect():
        while True:
            opcode, payload = await _ws_recv_frame(reader, timeout=3600.0)
            if opcode == WS_OP_TEXT:
                return json.loads(payload)

    task = asyncio.create_task(collect())
    try:
        await pump.wait_for(lambda: task.done() or None, description=what)
        return task.result()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _ws_tx_start(reader, writer, pump):
    """``audio_start`` (tx) over the real socket and its ``audio_tx_format``."""
    await _ws_send_text(writer, _TX_START)
    message = await _next_text(reader, pump, "the answer to audio_start tx")
    assert message["type"] == "audio_tx_format", message
    return message


def _ws_tx_frame(writer, seq: int, data: bytes) -> None:
    """A masked binary PCM16 microphone frame from the browser."""
    payload = (
        bytes([MSG_TYPE_AUDIO_TX, AUDIO_CODEC_PCM16, seq & 0xFF, seq >> 8]) + b"\0" * 4
    ) + data
    mask = b"\xde\xad\xbe\xef"
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    header = struct.pack("!BBH", 0x82, 0x80 | 126, len(payload)) + mask
    writer.write(header + masked)


async def _round_in_its_open(rig, read: float = 20.0) -> None:
    """A repair round holds the session lock inside a slow device open."""
    rig.pump.read_duration = read
    rig.pump.slow = True
    await rig.pump.wait_for(
        lambda: (
            (rig.session._lock.locked() and rig.pump._live_record() is not None) or None
        ),
        description="the round inside its device open, lock held",
        timeout=120.0,
    )


async def _no_lock(rig) -> None:
    await rig.pump.wait_for(
        lambda: (not rig.session._lock.locked()) or None,
        description="no round holding the lock",
        timeout=60.0,
    )


def _long_backoff(monkeypatch, repair, seconds: float) -> None:
    monkeypatch.setattr(type(repair), "_silence_repair_backoff_s", lambda self: seconds)


async def _press(rig, owner="test-owner") -> None:
    on = await rig.pump.finish(
        rig.composition.authority.submit_ptt(True, owner), "PTT pressed"
    )
    await rig.pump.finish(on.wait_settlement(), "PTT pressed settled")


async def _unpress(rig, owner="test-owner") -> None:
    off = await rig.pump.finish(
        rig.composition.authority.submit_ptt(False, owner), "PTT released"
    )
    await rig.pump.finish(off.wait_settlement(), "PTT release settled")


def _spy_renewal(monkeypatch, repair) -> list[str]:
    """Every renewal of the episode budget, with the name of the function
    that asked for it (``connect`` — the full connect of
    ``runtime/radio.py``; ``_try_reconnect`` — the poller's)."""
    callers: list[str] = []
    original = repair.on_new_connection

    def spy():
        callers.append(sys._getframe(1).f_code.co_name)
        original()

    monkeypatch.setattr(repair, "on_new_connection", spy)
    return callers


def _spies(monkeypatch, repair, session, facts) -> None:
    """Who opened a new episode, who started a repair task, how often the
    session was re-established by a reconnect tail."""
    events = facts.setdefault("events", [])
    original_event = repair.handle_session_event

    def handle_session_event(reason, *args, **kwargs):
        events.append(reason)
        return original_event(reason, *args, **kwargs)

    monkeypatch.setattr(repair, "handle_session_event", handle_session_event)
    for name in ("_reset_audio_silence_repair_episode", "_start_audio_silence_repair"):
        original = getattr(repair, name)

        def wrapped(*args, _name=name, _original=original, **kwargs):
            facts.setdefault(_name, []).append(sys._getframe(1).f_code.co_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(repair, name, wrapped)
    original = session.reestablish

    async def reestablish(*args, **kwargs):
        facts["reestablish"] = facts.get("reestablish", 0) + 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(session, "reestablish", reestablish)


def radio_writer(rig):
    return rig.radio._transport._writer


def _gated(
    monkeypatch, target, name, *, rig=None
) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold ``target.name`` until the gate opens; ``(entered, gate)``.

    With ``rig`` the gate belongs to the rig: the teardown opens it
    first, so a body that failed before opening it still ends with its
    own AssertionError instead of hanging the teardown (MOR-6056).
    """
    entered, gate = asyncio.Event(), asyncio.Event()
    original = getattr(target, name)

    @functools.wraps(original)
    async def held(*args, **kwargs):
        entered.set()
        await gate.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(target, name, held)
    if rig is not None:
        rig.gates.append(gate)
    return entered, gate


def _lock_holder(session, *, rig=None):
    """A task holding the session lock until its gate opens.

    Returns ``(task, entered, gate)``. With ``rig`` the gate belongs
    to the rig (see ``_gated``)."""

    entered, gate = asyncio.Event(), asyncio.Event()

    async def hold():
        async with session._exclusive():
            entered.set()
            await gate.wait()

    if rig is not None:
        rig.gates.append(gate)
    return asyncio.create_task(hold()), entered, gate


async def _lan_recovering():
    """A ``LanLikeRadio`` session in RECOVERING with one listener."""
    radio = LanLikeRadio()
    session = _fast_session(radio)
    sub = await session.subscribe_rx("web")
    assert await await_until(lambda: session.state is AudioSessionState.RECOVERING)
    return radio, session, sub


def _late_sub(session) -> RxSubscription:
    """A listener registered with the session but not yet started."""
    late = RxSubscription(session, session.bus.subscribe(name="late"))
    session._rx_subs.append(late)
    return late


class _ClosableUsbRadio(ExclusiveUsbRadio):
    """Exclusive USB radio whose dead-capture close is counted."""

    def __init__(self) -> None:
        super().__init__()
        self.close_calls = 0

    async def close_dead_audio_capture(self) -> None:
        self.close_calls += 1
        self.rx_running = False
        self.tx_running = False


class _WarningLines(logging.Handler):
    """Every WARNING the session logger writes while attached."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.lines: list[str] = []
        session_module.logger.addHandler(self)

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())

    def detach(self) -> None:
        session_module.logger.removeHandler(self)


async def _real_lan_radio(monkeypatch):
    """The real runtime ``IcomRadio`` and its reconnect machinery, on an
    FD-only fake audio transport (the ``demanded_radio`` build of
    ``tests/test_audio_rebuild_demand.py``)."""

    async def connect(transport, host, port, **kwargs):
        sock, _ = _reserve_audio_socket()
        await _connect_fd_only(transport, host, port, sock=sock)

    async def open_close(*, open_stream: bool) -> None:
        return None

    radio = IcomRadio("127.0.0.1", model="IC-7610")
    radio._connected = True
    radio._civ_transport = IcomTransport()
    radio._audio_port = 50001
    clock = ManualClock(start=asyncio.get_running_loop().time())
    session = AudioSession(radio, monotonic=clock)
    radio._audio_session = session
    session.bus._monotonic = clock
    session.bus._jitter_depth = 0
    session.add_listener(radio._on_audio_session_event)
    monkeypatch.setattr(session, "_watchdog_loop", asyncio.Event().wait)
    monkeypatch.setattr(IcomTransport, "connect", connect)
    monkeypatch.setattr(radio, "_send_audio_open_close", open_close)
    monkeypatch.setattr(radio, "_start_audio_watchdog", lambda: None)
    return radio, session, clock


async def _close_lan_radio(radio, session) -> None:
    repair = session._rx_repair
    task = repair._audio_silence_repair_task if repair is not None else None
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    for lease in list(session._tx_leases):
        with contextlib.suppress(Exception):
            await lease.release()
    for sub in list(session._rx_subs):
        with contextlib.suppress(Exception):
            await sub.release()
    with contextlib.suppress(Exception):
        await radio._teardown_audio_transport()
    with contextlib.suppress(Exception):
        await radio.disconnect()


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
@pytest.mark.parametrize("rounds", ["one", "all"])
async def test_d1_transmit_demand_after_a_failed_round_goes_up_on_its_own(
    clock, monkeypatch, personality, rounds
):
    """D1: after a failed receive round (one, and all three) the transmit
    demand of the web handler raises nothing and goes up on its own —
    the microphone frames reach the radio's output, receive is reported
    exactly as before, and the release leaves nothing behind."""
    rig = await _listening(clock, monkeypatch, personality)
    rig.refused = _refuse_opens(rig, monkeypatch)
    session = rig.session
    try:
        await _dead_capture(rig, rounds)
        assert not session._lock.locked()
        assert not session.bus.rx_active, "the capture reads live: not D1"

        lease = await rig.pump.finish(session.acquire_tx("web"), "the TX demand")
        assert session.tx_demand == 1
        await _mic_on_the_output(rig, lease, _MIC_FRAME)
        # Receive is reported exactly as before the demand.
        assert session.reported_state is AudioSessionState.RECOVERING
        assert session.rx_restore_failed is (rounds == "all")
        await _mic_on_the_output(rig, lease, _MIC_FRAME_2)

        await rig.pump.finish(lease.release(), "the release")
        await _released(rig)
        assert session.reported_state is AudioSessionState.RECOVERING

        if rounds == "one":
            # The capture returns while the budget still has rounds: the
            # next one is paid for and receive comes back by itself.
            rig.refused.clear()
            await _wait_capture_back(rig, rig.old_capture, "receive back by itself")
            await _inject_newest(rig, rig.pump, 2)
            await _expect_block(rig.reader, rig.pump, 2)
            assert not session.rx_restore_failed, "a failure was reported"
    finally:
        await _teardown(rig, rig.server, rig.writers, rig.stop, rig.keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_d1_the_bridge_keeps_its_own_output(clock, monkeypatch, personality):
    """D1 on the atomic order / after a close: a real ``AudioBridge``
    holds its lease, only the capture dies — the failed rounds must not
    close the working output, and the cable's tones keep reaching the
    radio; the capture's return carries the next tone."""
    _patch_serial_monotonic(clock, monkeypatch)
    rig = _power_cycle_rig(personality, clock, monkeypatch)
    radio, driver, pump = rig.radio, rig.driver, rig.pump
    session = radio.audio_session
    rig.refused = _refuse_opens(rig, monkeypatch)
    cable = FakeAudioBackend([_CABLE])
    bridge = AudioBridge(
        radio,
        device_name="RigPlane Virtual Cable",
        label="test-bridge",
        backend=cable,
    )
    stop, keepalive = None, None
    try:
        stop, keepalive = await _start_rig(rig, monkeypatch)
        await pump.finish(bridge.start(), "the bridge start")
        assert bridge._tx_enabled, "the bridge came up RX-only"
        assert driver.tx_running and driver.rx_running
        first = _newest_rx_capture(rig)
        await _inject_newest(rig, pump, 1)
        await pump.wait_for(
            lambda: (_block(1) in cable.tx_streams[0].written_frames) or None,
            description="receive sound on the cable",
        )

        # Only the capture dies; the repair spends its budget.
        rig.refused.add("open_rx")
        await pump.wait_for(
            lambda: session.rx_restore_failed or None,
            description="the ONE rx_restore_failed",
            timeout=120.0,
        )
        assert not session._lock.locked()
        cable.rx_streams[0].inject_frame(_TONE_FAILED)
        await _wait_tone(rig, _TONE_FAILED, "the tone on the radio's output")
        assert driver.tx_running, "the failed rounds closed the working output"
        assert bridge._tx_enabled, "the bridge switched itself to RX-only"

        # The capture returns; Retry carries the next tone.
        rig.refused.clear()
        assert await pump.finish(radio.retry_audio(), "retry_audio")
        await _wait_capture_back(rig, first)
        cable.rx_streams[0].inject_frame(_TONE_AFTER)
        await _wait_tone(rig, _TONE_AFTER, "the tone on the new stream")
        assert bridge._tx_enabled
    finally:
        _open_gates(rig)
        rig.pump.slow = False
        try:
            await pump.finish(bridge.stop(), "bridge stop")
        finally:
            if stop is not None:
                stop.set()
            if rig.poller is not None:
                await rig.poller.stop()
            await pump.finish(radio.disconnect())


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_d2_acquire_tx_inside_a_slow_round_returns_at_once(
    clock, monkeypatch, personality
):
    """D2: a round sits in its device open behind a 6 s USB device-list
    read, holding the session lock; ``acquire_tx`` returns with no
    virtual time passing — the lease is demand at once — and the
    microphone reaches the output once the round is done."""
    rig = await _listening(clock, monkeypatch, personality)
    rig.refused = _refuse_opens(rig, monkeypatch)
    pump, session = rig.pump, rig.session
    try:
        pump.slow = True
        rig.refused.add("open_rx")
        await pump.wait_for(
            lambda: (
                (session._lock.locked() and pump._live_record() is not None) or None
            ),
            description="the round inside its device open, lock held",
            timeout=120.0,
        )

        t0 = clock()
        lease = await pump.finish(session.acquire_tx("web"), "the TX demand")
        assert clock() - t0 < 1.0, "the transmit demand waited for the repair round"
        assert session.tx_demand == 1 and lease in session._tx_leases

        await pump.wait_for(
            lambda: (not session._lock.locked()) or None,
            description="the round done",
            timeout=60.0,
        )
        await _mic_on_the_output(rig, lease, _MIC_FRAME)
        await pump.finish(lease.release(), "the release")
        await _released(rig)
    finally:
        await _teardown(rig, rig.server, rig.writers, rig.stop, rig.keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_a_missing_transmit_device_is_still_refused(
    clock, monkeypatch, personality
):
    """The transmit device itself gone (the whole codec): the transmit
    demand is refused as before — its error reaches the caller, no lease
    stays, no leg opens."""
    rig = await _listening(clock, monkeypatch, personality)
    rig.refused = _refuse_opens(rig, monkeypatch)
    try:
        rig.refused.update(("open_rx", "open_tx", "open_duplex"))
        await rig.pump.wait_for(
            lambda: rig.session.rx_restore_failed or None,
            description="the ONE rx_restore_failed",
            timeout=120.0,
        )
        with pytest.raises(RuntimeError):
            await rig.pump.finish(
                rig.session.acquire_tx("web"), "the refused TX demand"
            )
        assert rig.session.tx_demand == 0
        assert not rig.driver.tx_running
    finally:
        await _teardown(rig, rig.server, rig.writers, rig.stop, rig.keepalive)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_d3_power_cycle_renews_the_spent_budget(clock, monkeypatch, personality):
    """D3: three rounds spent with the link up, then the radio is
    switched off and on with a healthy sound card — receive comes back by
    itself, no Retry."""
    rig = await _listening(clock, monkeypatch, personality)
    backend, pump = rig.backend, rig.pump
    retries: list[str] = []
    original_retry_audio = rig.radio.retry_audio

    async def counted_retry_audio(*args, **kwargs):
        retries.append("retry_audio")
        return await original_retry_audio(*args, **kwargs)

    monkeypatch.setattr(rig.radio, "retry_audio", counted_retry_audio)
    try:
        backend.set_radio_present(False)
        await pump.wait_for(
            lambda: rig.session.rx_restore_failed or None,
            description="the ONE rx_restore_failed",
            timeout=120.0,
        )
        assert rig.session.rx_restore_failed, (
            "the repair budget was not spent before the power cycle"
        )

        await _power_off(rig)
        await _wait_link_down(rig)
        await pump.elapse(10.0)
        await _power_on(rig)
        await _wait_link_up(rig)
        await _wait_capture_back(rig, rig.old_capture)
        await _inject_newest(rig, pump, 2)
        await _expect_block(rig.reader, pump, 2)
        await pump.wait_for(
            lambda: (not rig.session.rx_restore_failed) or None,
            description="the failure cleared by the resumed frames",
            timeout=60.0,
        )
        assert not rig.session.rx_restore_failed, (
            "the spent budget is still reported after the power cycle"
        )
        assert rig.driver.rx_running, "receive is not back after the power cycle"
        assert _newest_rx_capture(rig) is not rig.old_capture, (
            "receive came back on the old capture, not a new one"
        )
        assert retries == [], "receive came back only after a Retry"
    finally:
        await _teardown(rig, rig.server, rig.writers, rig.stop, rig.keepalive)


# -- Second round -----------------------------------------------------------


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
@pytest.mark.parametrize("device", ["healthy", "gone"])
async def test_a_press_between_two_rounds_takes_the_ordinary_path(
    clock, monkeypatch, personality, device
):
    """Point 1: the repair task also runs through its backoff, with the
    lock free. There the press takes the ordinary path: the transmit leg
    goes up at once, and a transmit device that is gone is refused."""
    rig = await _listening(clock, monkeypatch, personality)
    rig.refused = _refuse_opens(rig, monkeypatch)
    session, pump = rig.session, rig.pump
    repair = session._rx_repair
    assert repair is not None
    _long_backoff(monkeypatch, repair, 30.0)
    try:
        rig.refused.add("open_rx")
        if device == "gone":
            rig.refused.update(("open_tx", "open_duplex"))
        await _dead_capture(rig, "one")
        assert repair.running and not session._lock.locked(), "not between rounds"
        t0 = clock()
        if device == "gone":
            with pytest.raises(RuntimeError):
                await pump.finish(session.acquire_tx("web"), "the refused TX demand")
            assert session.tx_demand == 0 and not rig.driver.tx_running
        else:
            lease = await pump.finish(session.acquire_tx("web"), "the TX demand")
            assert clock() - t0 < 1.0, "the transmit demand waited"
            assert rig.driver.tx_running, "the press between two rounds armed no leg"
            await pump.finish(lease.push(_MIC_FRAME), "the microphone frame")
            await _on_the_output(rig, _MIC_FRAME)
            await pump.finish(lease.release(), "the release")
            await _released(rig)
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
@pytest.mark.parametrize("round", ["fails", "succeeds"])
async def test_a_second_press_of_the_episode_has_sound_after_the_round(
    clock, monkeypatch, personality, round
):
    """Point 2: press 1 spends the episode's one converge; release; a round
    starts and computes its state before press 2, which comes in beside
    it. Press 2 has its transmit leg as soon as the round is over — also
    when that round fails."""
    rig = await _listening(clock, monkeypatch, personality)
    rig.refused = _refuse_opens(rig, monkeypatch)
    session, pump = rig.session, rig.pump
    repair = session._rx_repair
    assert repair is not None
    _long_backoff(monkeypatch, repair, 5.0)
    try:
        rig.refused.add("open_rx")
        await _dead_capture(rig, "one")
        await _no_lock(rig)
        first = await pump.finish(session.acquire_tx("web"), "press 1")
        await pump.finish(first.push(_MIC_FRAME), "the first sound")
        assert rig.driver.tx_running
        await pump.finish(first.release(), "release 1")
        assert not rig.driver.tx_running
        if round == "succeeds":
            rig.refused.clear()
        # Round 2 is held inside its re-establish — AFTER the state it
        # builds was computed — and press 2 comes in beside it. The
        # gate belongs to the rig, so the teardown opens it first.
        entered, gate = asyncio.Event(), asyncio.Event()
        rig.gates.append(gate)
        original = session._rearm_rx

        async def gated_rearm():
            entered.set()
            await gate.wait()
            return await original()

        monkeypatch.setattr(session, "_rearm_rx", gated_rearm)
        await pump.wait_for(
            lambda: entered.is_set() or None,
            description="round 2 inside its re-establish, lock held",
            timeout=120.0,
        )
        assert session._lock.locked() and not rig.driver.tx_running
        second = await pump.finish(session.acquire_tx("web"), "press 2")
        assert session.tx_demand == 1 and not rig.driver.tx_running
        gate.set()
        await _no_lock(rig)
        assert rig.driver.tx_running, "the round built receive only: press 2 has no leg"
        await pump.finish(second.push(_MIC_FRAME_2), "the second sound")
        await _on_the_output(rig, _MIC_FRAME_2)
        await pump.finish(second.release(), "release 2")
        await _released(rig)
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_a_release_during_a_round_returns_at_once(
    clock, monkeypatch, personality
):
    """Point 3: the release during a round returns at once; the leg goes
    down when the round is over."""
    rig = await _listening(clock, monkeypatch, personality)
    rig.refused = _refuse_opens(rig, monkeypatch)
    session, pump = rig.session, rig.pump
    try:
        lease = await pump.finish(session.acquire_tx("web"), "the TX demand")
        assert rig.driver.tx_running
        rig.refused.add("open_rx")
        await _round_in_its_open(rig)
        t0 = clock()
        await pump.finish(lease.release(), "the release")
        assert clock() - t0 < 1.0, "the release waited for the repair round"
        assert session.tx_demand == 0 and lease.released
        await _no_lock(rig)
        await _released(rig)
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_a_release_and_press_over_the_socket_waits_for_no_round(
    clock, monkeypatch, personality
):
    """Point 3 over the real socket: the handler's reader waits inside the
    release, so the next ``audio_start`` of a fast release-and-press
    waits too. Expected: ``audio_tx_format`` answers at once."""
    rig = await _listening(clock, monkeypatch, personality)
    rig.refused = _refuse_opens(rig, monkeypatch)
    session, pump = rig.session, rig.pump
    try:
        await _ws_tx_start(rig.reader, rig.writer, pump)
        assert rig.driver.tx_running
        rig.refused.add("open_rx")
        await _round_in_its_open(rig)
        t0 = clock()
        await _ws_send_text(rig.writer, _TX_STOP)
        await _ws_tx_start(rig.reader, rig.writer, pump)
        assert clock() - t0 < 1.0, "the release-and-press waited for the repair round"
        assert session.tx_demand == 1
        await _no_lock(rig)
        await _ws_send_text(rig.writer, _TX_STOP)
        await _released(rig)
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_browser_stop_and_next_press_beside_a_queued_round(
    clock, monkeypatch, tmp_path, personality
):
    """The browser's press queues the repair round behind its own device
    open, then keys inside the round. Its first frame must not hold the
    socket reader: the stop and the next press are read at once, not
    after the round's 2 s device-list reads."""
    rig = await _listening(
        clock, monkeypatch, personality, managed=True, tmp_path=tmp_path
    )
    rig.refused = _refuse_opens(rig, monkeypatch)
    pump, session = rig.pump, rig.session
    try:
        if rig.poller is not None:
            await pump.finish(
                rig.composition.transport_ready(radio_writer(rig)), "live transport"
            )
        _long_backoff(monkeypatch, session._rx_repair, 3.0)
        await _dead_capture(rig, "one")
        await _no_lock(rig)
        entered, gate = _gated(monkeypatch, rig.driver, "start_tx", rig=rig)
        await _ws_send_text(rig.writer, _TX_START)
        await pump.wait_for(lambda: entered.is_set() or None, "leg opening")
        await pump.wait_for(
            lambda: len(session._lock._waiters or ()) >= 2 or None,
            "watchdog and round queued",
        )
        pump.read_duration = 2.0
        pump.slow = True
        gate.set()
        ack = await _next_text(rig.reader, pump, "the ack")
        assert ack["type"] == "audio_tx_format", ack
        await _press(rig)
        t0 = clock()
        _ws_tx_frame(rig.writer, 0, _MIC_FRAME)
        await _ws_send_text(rig.writer, _TX_STOP)
        await _ws_tx_start(rig.reader, rig.writer, pump)
        waited = clock() - t0
        await _unpress(rig)
        assert waited < 1.0, f"stop and next press waited {waited:.1f}s"
    finally:
        _open_gates(rig)
        with contextlib.suppress(Exception):
            await _no_lock(rig)
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize(
    ("personality", "who"),
    [
        ("yaesu", "second_owner"),
        ("icom", "second_owner"),
        ("yaesu", "listener"),
        ("icom", "listener"),
    ],
)
async def test_a_working_transmit_leg_is_not_closed_for_receive(
    clock, monkeypatch, personality, who
):
    """Point 4: "transmit up, receive down" is normal during a
    restoration. A second transmit owner, or a listener, must not close
    the working leg for a receive arm that has nothing to open; the
    listener gets today's answer (an error) or joins the demand."""
    rig = await _listening(clock, monkeypatch, personality)
    rig.refused = _refuse_opens(rig, monkeypatch)
    session, pump = rig.session, rig.pump
    try:
        rig.refused.add("open_rx")
        await _dead_capture(rig, "one")
        await _no_lock(rig)
        lease = await pump.finish(session.acquire_tx("web"), "press 1")
        await pump.finish(lease.push(_MIC_FRAME), "the first sound")
        assert rig.driver.tx_running and not session.bus.rx_active, (
            "not transmit up, receive down"
        )
        if who == "second_owner":
            second = await pump.finish(session.acquire_tx("bridge"), "the second owner")
            assert rig.driver.tx_running, (
                "the second transmit owner closed the working leg"
            )
            await pump.finish(lease.push(_MIC_FRAME_2), "the second sound")
            await _on_the_output(rig, _MIC_FRAME_2)
            await pump.finish(second.release(), "the second owner left")
            assert rig.driver.tx_running
            await pump.finish(lease.release(), "release 1")
        else:
            working = _newest_tx_stream(rig)
            with contextlib.suppress(RuntimeError):
                await pump.finish(session.subscribe_rx("late"), "the late listener")
            # The SAME stream: closed and opened again is a cut transmission.
            assert working.running, "a listener closed the working leg"
            await pump.finish(lease.push(_MIC_FRAME_2), "the second sound")
            assert _MIC_FRAME_2 in working.written_frames
            await pump.finish(lease.release(), "release 1")
        await _released(rig)
    finally:
        await _close(rig)


async def test_lan_transmit_has_sound_while_receive_is_down():
    """Point 5: the LAN stream (``rx_first``, ``start_rx`` needs the idle
    baseline) with the session restoring and ``rx_active`` False: the
    transmit demand goes up on its own, sound is accepted, a second
    transmit owner closes nothing, and receive is back after the release.
    Before the first round the demand was refused here (D1)."""
    radio = LanLikeRadio()
    session = _fast_session(radio)
    sub = await session.subscribe_rx("web")
    assert await await_until(lambda: session.state is AudioSessionState.RECOVERING)
    session.bus._rx_active = False  # noqa: SLF001 — the last re-arm was refused
    assert session._restoring() and not session.bus.rx_active  # noqa: SLF001
    lease = await session.acquire_tx("web")
    assert radio.state == "transmitting", "the transmit leg did not go up on its own"
    await lease.push(b"\x27\x10" * 960)
    assert session.reported_state is AudioSessionState.RECOVERING
    second = await session.acquire_tx("bridge")
    assert radio.state == "transmitting", (
        "the second transmit owner closed the working leg"
    )
    await second.release()
    assert radio.state == "transmitting", "one of two leases released: the leg stays"
    await lease.release()
    assert radio.state == "receiving" and session.bus.rx_active, (
        "receive did not come back"
    )
    await sub.release()


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_d3_a_power_cycle_return_still_renews_the_budget(
    clock, monkeypatch, personality
):
    """D3, the power-cycle return: receive comes back by itself on this
    way too, and the spent budget does not block it — on Yaesu the
    poller's returned-link renewal starts a new episode, on Icom the
    soft_reconnect moves the CI-V epoch, which the repair reads as one."""
    rig = await _listening(clock, monkeypatch, personality)
    backend, pump, session = rig.backend, rig.pump, rig.session
    repair = session._rx_repair
    assert repair is not None
    callers = _spy_renewal(monkeypatch, repair)
    try:
        backend.set_radio_present(False)
        await pump.wait_for(
            lambda: session.rx_restore_failed or None,
            description="the ONE rx_restore_failed",
            timeout=120.0,
        )
        assert callers == []
        await _power_off(rig)
        await _wait_link_down(rig)
        await pump.elapse(10.0)
        await _power_on(rig)
        await _wait_link_up(rig)
        await _wait_capture_back(rig, rig.old_capture)
        await _inject_newest(rig, pump, 2)
        await _expect_block(rig.reader, pump, 2)
        # The budget renews on this return — on Yaesu through the
        # poller's returned-link renewal, on Icom through the epoch.
        assert set(callers) <= {"_try_reconnect"}, callers
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
async def test_d3_a_silent_link_back_on_the_same_port_is_renewed_by_the_poller(
    clock, monkeypatch
):
    """D3, the other real way: the budget is spent with the link up; then
    the radio goes silent while the serial port STAYS, and the poller
    reconnects it with ``transport.reconnect()`` — no full ``connect()``
    runs. The sound card is back at the same moment as the link, so this
    way alone would not show a spent budget; the returned link itself
    starts a new episode through ``on_new_connection`` from the poller,
    the way a full ``connect()`` renews a LAN radio."""
    rig = await _listening(clock, monkeypatch, "yaesu")
    radio, backend, pump, session = rig.radio, rig.backend, rig.pump, rig.session
    repair = session._rx_repair
    assert repair is not None
    callers = _spy_renewal(monkeypatch, repair)
    facts: dict[str, object] = {}
    _spies(monkeypatch, repair, session, facts)
    connects = []
    original = radio.connect

    async def counted_connect():
        connects.append(1)
        return await original()

    monkeypatch.setattr(radio, "connect", counted_connect)
    try:
        backend.set_radio_present(False)
        await pump.wait_for(
            lambda: session.rx_restore_failed or None,
            description="the ONE rx_restore_failed",
            timeout=120.0,
        )
        # The port stays and answers nothing; the poller reconnects it.
        rig.cable.respond = False
        monkeypatch.setattr(
            radio._transport, "_maybe_reconnect_needed", lambda: True, raising=False
        )
        await _wait_link_down(rig)
        await pump.elapse(10.0)
        rig.cable.respond = True
        backend.set_radio_present(True)
        await _wait_link_up(rig)
        assert not connects, "the return ran the full connect(): not this way"
        assert rig.cable.opens >= 2, "the poller did not reconnect the port"
        await _wait_capture_back(rig, rig.old_capture)
        await _inject_newest(rig, pump, 2)
        await _expect_block(rig.reader, pump, 2)
        await pump.wait_for(
            lambda: (not session.rx_restore_failed) or None,
            description="the failure cleared by the resumed frames",
            timeout=60.0,
        )
        assert callers and set(callers) == {"_try_reconnect"}, callers
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_d3_late_sound_card_after_the_link_returns(
    clock, monkeypatch, personality
):
    """D3, late card: the budget is spent; the link returns on the same
    port (Yaesu ``transport.reconnect()``, Icom ``soft_reconnect``); the
    sound card appears 5 s AFTER the link, so the reconnect tail finds
    nothing. Receive comes back by the repair, without Retry. Yaesu
    renews through the poller's ``on_new_connection``; the serial Icom
    needs no change — its reconnect moves the CI-V epoch, which
    ``offer_repair`` already reads as a new episode."""
    rig = await _listening(clock, monkeypatch, personality)
    radio, backend, pump, session = rig.radio, rig.backend, rig.pump, rig.session
    repair = session._rx_repair
    assert repair is not None
    callers = _spy_renewal(monkeypatch, repair)
    connects = []
    original = radio.connect

    async def counted_connect():
        connects.append(1)
        return await original()

    monkeypatch.setattr(radio, "connect", counted_connect)
    try:
        backend.set_radio_present(False)
        await pump.wait_for(
            lambda: session.rx_restore_failed or None,
            description="the ONE rx_restore_failed",
            timeout=120.0,
        )
        rig.cable.respond = False
        if personality == "yaesu":
            monkeypatch.setattr(
                radio._transport, "_maybe_reconnect_needed", lambda: True, raising=False
            )
        await _wait_link_down(rig)
        await pump.elapse(10.0)
        if personality == "icom":
            # A real device-list read takes seconds, so a repair round
            # spans the card's arrival instead of burning its budget on
            # instant failures before the card is there.
            pump.slow = True
            pump.read_duration = 2.0
        rig.cable.respond = True
        await _wait_link_up(rig)
        await pump.elapse(5.0)
        backend.set_radio_present(True)
        await _wait_capture_back(rig, rig.old_capture)
        await _inject_newest(rig, pump, 2)
        await _expect_block(rig.reader, pump, 2)
        await pump.wait_for(
            lambda: (not session.rx_restore_failed) or None,
            description="the failure cleared by the resumed frames",
            timeout=60.0,
        )
        if personality == "yaesu":
            assert not connects, "the return ran the full connect(): not this way"
            assert rig.cable.opens >= 2, "the poller did not reconnect the port"
            assert callers and set(callers) == {"_try_reconnect"}, callers
        else:
            assert callers == [], callers
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
@pytest.mark.parametrize("rounds", ["one", "all"])
async def test_d1_over_the_real_socket(
    clock, monkeypatch, tmp_path, personality, rounds
):
    """Point 7, D1 over the socket: after a failed receive round the
    browser's ``audio_start`` (tx) is answered with ``audio_tx_format``,
    the transmit leg is up, and the release leaves nothing behind. (The
    microphone frames over this managed rig are
    ``test_microphone_frames_over_the_real_socket_reach_the_output``.)"""
    rig = await _listening(
        clock, monkeypatch, personality, managed=True, tmp_path=tmp_path
    )
    rig.refused = _refuse_opens(rig, monkeypatch)
    pump, session = rig.pump, rig.session
    try:
        await _dead_capture(rig, rounds)
        await _no_lock(rig)
        t0 = clock()
        await _ws_tx_start(rig.reader, rig.writer, pump)
        assert clock() - t0 < 5.0, "audio_tx_format waited"
        assert session.tx_demand == 1 and rig.driver.tx_running
        assert session.reported_state is AudioSessionState.RECOVERING
        await _ws_send_text(rig.writer, _TX_STOP)
        await _released(rig)
        assert session.reported_state is AudioSessionState.RECOVERING
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_d2_over_the_real_socket(clock, monkeypatch, personality):
    """Point 7, D2 over the socket: a round holds the lock in its slow
    device open; ``audio_start`` (tx) is answered with ``audio_tx_format``
    at once, and the transmit leg is up once the round is over."""
    rig = await _listening(clock, monkeypatch, personality)
    rig.refused = _refuse_opens(rig, monkeypatch)
    pump, session = rig.pump, rig.session
    try:
        rig.refused.add("open_rx")
        # A 20 s list read is longer than the driver's own 10 s open
        # deadline: no transmit device could open behind it.
        await _round_in_its_open(rig, read=6.0)
        t0 = clock()
        await _ws_tx_start(rig.reader, rig.writer, pump)
        assert clock() - t0 < 1.0, "audio_tx_format waited for the repair round"
        assert session.tx_demand == 1 and not rig.driver.tx_running
        await _no_lock(rig)
        assert rig.driver.tx_running, "the round was over and the leg still down"
        await _ws_send_text(rig.writer, _TX_STOP)
        await _released(rig)
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_microphone_frames_over_the_real_socket_reach_the_output(
    clock, monkeypatch, tmp_path, personality
):
    """Point 7, the microphone over the socket: PTT keyed through the
    production managed-transmit path, PCM16 frames from the browser,
    each one on the radio's output."""
    rig = await _listening(
        clock, monkeypatch, personality, managed=True, tmp_path=tmp_path
    )
    rig.refused = _refuse_opens(rig, monkeypatch)
    pump, session = rig.pump, rig.session
    try:
        if rig.poller is not None:
            await pump.finish(
                rig.composition.transport_ready(radio_writer(rig)),
                "the composition told the live transport",
            )
        await _dead_capture(rig, "one")
        await _press(rig)
        await _no_lock(rig)
        await _ws_tx_start(rig.reader, rig.writer, pump)
        assert session.tx_demand == 1 and rig.driver.tx_running
        for seq, frame in enumerate((_MIC_FRAME, _MIC_FRAME_2)):
            _ws_tx_frame(rig.writer, seq, frame)
            await _on_the_output(rig, frame)
        await _ws_send_text(rig.writer, _TX_STOP)
        await _released(rig)
        await _unpress(rig)
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_the_ptt_release_reaches_the_radio_during_a_round(
    clock, monkeypatch, tmp_path, personality
):
    """Point 8: with a round holding the session lock, the "transmit off"
    command reaches the radio (CAT and CI-V) with no virtual time
    passing."""
    rig = await _listening(
        clock, monkeypatch, personality, managed=True, tmp_path=tmp_path
    )
    rig.refused = _refuse_opens(rig, monkeypatch)
    pump, session = rig.pump, rig.session
    try:
        if rig.poller is not None:
            await pump.finish(
                rig.composition.transport_ready(radio_writer(rig)),
                "the composition told the live transport",
            )
        rig.refused.add("open_rx")
        await _round_in_its_open(rig)
        await _press(rig)
        assert session._lock.locked(), "the round ended before the release"
        writes = rig.cable.writer.writes
        t1 = clock()
        await _unpress(rig)
        assert clock() - t1 < 1.0, "transmit off waited for the repair round"
        assert session._lock.locked(), "the round ended: the release was not beside it"
        if personality == "icom":
            assert any(w[4:-1] == b"\x1c\x00\x00" for w in writes), writes
        else:
            assert b"TX0;" in writes
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_a_press_with_sound_beside_a_round(
    clock, monkeypatch, tmp_path, personality
):
    """The whole press of a real user beside a round: PTT, ``audio_start``,
    microphone frames at once, ``audio_stop``, the next press. A frame must
    not hold the socket's reader behind the round, or the stop and the next
    press wait with it; the sound is there once the round is over."""
    rig = await _listening(
        clock, monkeypatch, personality, managed=True, tmp_path=tmp_path
    )
    rig.refused = _refuse_opens(rig, monkeypatch)
    pump, session = rig.pump, rig.session
    try:
        if rig.poller is not None:
            await pump.finish(
                rig.composition.transport_ready(radio_writer(rig)),
                "the composition told the live transport",
            )
        rig.refused.add("open_rx")
        await _round_in_its_open(rig, read=6.0)
        await _press(rig)
        t0 = clock()
        await _ws_tx_start(rig.reader, rig.writer, pump)
        _ws_tx_frame(rig.writer, 0, _MIC_FRAME)
        await _ws_send_text(rig.writer, _TX_STOP)
        await _ws_tx_start(rig.reader, rig.writer, pump)
        assert clock() - t0 < 1.0, "a frame held the reader behind the round"
        assert session._lock.locked(), "the round ended: not beside it"
        _ws_tx_frame(rig.writer, 0, _MIC_FRAME)
        await _no_lock(rig)
        assert rig.driver.tx_running, "the round was over and the leg still down"
        _ws_tx_frame(rig.writer, 1, _MIC_FRAME_2)
        await _on_the_output(rig, _MIC_FRAME_2)
        await _ws_send_text(rig.writer, _TX_STOP)
        await _released(rig)
        await _unpress(rig)
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
@pytest.mark.parametrize("edge", ["press", "release"])
async def test_an_edge_beside_a_listener_is_applied(
    clock, monkeypatch, personality, edge
):
    """The lock is not always a round's. A press, or a release, beside a
    listener's subscribe that holds it: no lease without a leg, no leg
    without a lease."""
    rig = await _listening(clock, monkeypatch, personality)
    rig.refused = _refuse_opens(rig, monkeypatch)
    session, pump = rig.session, rig.pump
    _long_backoff(monkeypatch, session._rx_repair, 60.0)
    try:
        rig.refused.add("open_rx")
        await _dead_capture(rig, "one")
        await _no_lock(rig)
        lease = None
        if edge == "release":
            lease = await pump.finish(session.acquire_tx("web"), "the press")
        rig.refused.clear()
        entered, gate = _gated(monkeypatch, session._radio, "start_rx", rig=rig)
        late = asyncio.create_task(session.subscribe_rx("late"))
        await pump.wait_for(lambda: entered.is_set() or None, "the listener's open")
        assert session._lock.locked()
        if lease is None:
            lease = await pump.finish(session.acquire_tx("web"), "the press")
        else:
            await pump.finish(lease.release(), "the release")
        gate.set()
        await pump.wait_for(lambda: late.done() or None, "the listener served")
        await _no_lock(rig)
        late.result()
        assert rig.driver.tx_running is (edge == "press")
        await pump.finish(lease.release(), "the last release")
        await _released(rig)
    finally:
        await _close(rig)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
@pytest.mark.parametrize("ends", ["released", "refused"])
async def test_a_press_beside_a_round_ends_while_its_leg_opens(
    clock, monkeypatch, personality, ends
):
    """The round is over and the leg of the press beside it is being opened,
    still under the lock. Released now: the leg goes down again. Refused by
    the device: the press loses its lease, so its next frame raises and the
    operator is told (``TX audio frames were dropped``)."""
    rig = await _listening(clock, monkeypatch, personality)
    rig.refused = _refuse_opens(rig, monkeypatch)
    session, pump = rig.session, rig.pump
    _long_backoff(monkeypatch, session._rx_repair, 60.0)
    try:
        rig.refused.add("open_rx")
        in_round, end_round = _gated(monkeypatch, session, "_rearm_rx", rig=rig)
        await pump.wait_for(lambda: in_round.is_set() or None, "the round", 120.0)
        lease = await pump.finish(session.acquire_tx("web"), "the press")
        entered, gate = _gated(monkeypatch, session._radio, "start_tx", rig=rig)
        end_round.set()
        await pump.wait_for(lambda: entered.is_set() or None, "the leg opening")
        assert session._lock.locked()
        if ends == "released":
            await pump.finish(lease.release(), "the release")
        else:
            rig.refused.update(("open_tx", "open_duplex"))
        gate.set()
        await _no_lock(rig)
        assert lease.released and not session.tx_demand
        assert not rig.driver.tx_running, "a leg without a lease"
        if ends == "refused":
            # Pt 1: the failed settling already dropped this lease; its
            # release now must not raise on the missing list entry.
            await pump.finish(lease.release(), "the release after the refusal")
        with pytest.raises(RuntimeError):
            await pump.finish(lease.push(_MIC_FRAME), "a frame after the end")
    finally:
        await _close(rig)


async def test_two_presses_beside_a_holder_survive_a_receive_only_failure(
    monkeypatch,
):
    """Pt 2: the settling after a holder fails on RECEIVE alone (a late
    listener's arm is refused). Both pending presses keep their leases:
    their own leg opens by itself and frames reach the radio."""
    radio, session, sub = await _lan_recovering()
    late = _late_sub(session)
    session.bus._rx_active = False
    radio.state = "idle"

    async def fail_rx(callback, *, jitter_depth=None):
        raise RuntimeError("receive gone")

    monkeypatch.setattr(radio, "start_rx", fail_rx)
    holder, entered, gate = _lock_holder(session)
    try:
        await entered.wait()
        first = await session.acquire_tx("web")
        second = await session.acquire_tx("bridge")
        assert session.tx_demand == 2 and radio.state == "idle"
        gate.set()
        await asyncio.gather(holder)
        assert not first.released and not second.released
        assert session.tx_demand == 2, "a receive failure dropped a TX lease"
        assert radio.state == "transmitting", "the TX leg did not open alone"
        await first.push(_MIC_FRAME)
        # subscribe_rx unwinds a listener whose arm failed before releasing the lock, so
        # unwind this hand-registered one the same way or the next settling fails again.
        session._rx_subs.remove(late)
        await late._inner.aclose()
        await second.release()
        assert radio.state == "transmitting"
        pushed: list[bytes] = []
        push_tx = radio.push_tx

        async def recording_push_tx(audio_data: bytes) -> None:
            pushed.append(audio_data)
            await push_tx(audio_data)

        monkeypatch.setattr(radio, "push_tx", recording_push_tx)
        await first.push(_MIC_FRAME_2)
        assert pushed == [_MIC_FRAME_2]
    finally:
        gate.set()
        await asyncio.gather(holder, return_exceptions=True)
        for handle in list(session._tx_leases):
            with contextlib.suppress(Exception):
                await handle.release()
        with contextlib.suppress(Exception):
            await late.release()
        with contextlib.suppress(Exception):
            await sub.release()


@pytest.mark.parametrize("edge", ["press", "release"])
async def test_an_edge_beside_a_cancelled_holder_is_applied_on_the_next_tick(edge):
    """Pt 3: a press, and a release, beside a lock holder that is then
    cancelled. The cancelled task opens no device; the demand is applied
    by the next holder — here the watchdog's next tick."""
    radio, session, sub = await _lan_recovering()
    lease = None
    if edge == "release":
        lease = await session.acquire_tx("web")
        assert radio.state == "transmitting"
    watchdog = session._watchdog_task
    assert watchdog is not None
    watchdog.cancel()
    await asyncio.gather(watchdog, return_exceptions=True)
    session._watchdog_task = None
    holder, entered, gate = _lock_holder(session)
    tick = None
    try:
        await entered.wait()
        if edge == "press":
            lease = await session.acquire_tx("web")
            assert radio.state == "receiving"
        else:
            assert lease is not None
            await lease.release()
            assert radio.state == "transmitting", "the leg closed at once"
        calls_before = list(radio.calls)
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        assert radio.calls == calls_before, "the cancelled holder opened a device"
        assert radio.state == ("receiving" if edge == "press" else "transmitting")
        tick = asyncio.create_task(session._watchdog_loop())
        expected = "transmitting" if edge == "press" else "receiving"
        assert await await_until(lambda: radio.state == expected)
        if edge == "press":
            assert lease is not None and not lease.released
            await lease.push(_MIC_FRAME)
    finally:
        gate.set()
        await asyncio.gather(holder, return_exceptions=True)
        if tick is not None:
            tick.cancel()
            await asyncio.gather(tick, return_exceptions=True)
        if lease is not None and not lease.released:
            await lease.release()
        await sub.release()


async def test_recover_closes_nothing_when_only_the_tx_leg_is_up():
    """Pt 6: the recover branch with a late listener and only the TX leg
    up — the dead-capture close is skipped and the leg stays."""
    radio = _ClosableUsbRadio()
    session = _fast_session(radio)
    sub = await session.subscribe_rx("web")
    lease = await session.acquire_tx("web")
    assert radio.tx_running and radio.rx_running
    radio.rx_running = False
    session.bus._rx_active = False
    late = _late_sub(session)
    try:
        await session.reestablish()
        assert radio.close_calls == 0, "the working TX leg was closed"
        assert radio.tx_running and radio.rx_running
        assert session.state is AudioSessionState.RX_TX
    finally:
        with contextlib.suppress(Exception):
            await lease.release()
        with contextlib.suppress(Exception):
            await late.release()
        with contextlib.suppress(Exception):
            await sub.release()


async def test_a_failed_receive_arm_during_restoration_keeps_the_tx_leg(
    monkeypatch,
):
    """Pt 6: both legs down while restoring, on an atomic radio — TX goes
    up first, the receive arm fails, and the leg is not disarmed."""
    radio = _ClosableUsbRadio()
    session = _fast_session(radio)
    sub = await session.subscribe_rx("web")
    lease = await session.acquire_tx("web")
    assert await await_until(lambda: session.state is AudioSessionState.RECOVERING)
    radio.tx_running = False
    radio.rx_running = False
    session.bus._rx_active = False
    late = _late_sub(session)

    async def fail_rx(callback, *, jitter_depth=None):
        raise RuntimeError("receive gone")

    monkeypatch.setattr(radio, "start_rx", fail_rx)
    try:
        with pytest.raises(RuntimeError):
            await session.acquire_tx("second")
        assert radio.tx_running, "the failed receive arm disarmed TX"
        assert session.tx_demand == 1 and not lease.released
    finally:
        with contextlib.suppress(Exception):
            await lease.release()
        with contextlib.suppress(Exception):
            await late.release()
        with contextlib.suppress(Exception):
            await sub.release()


async def _lan_tail_setup(monkeypatch, *, teardown=True):
    """A real LAN session in RECOVERING, its transport torn down, with
    the start counters installed. Returns the pieces the tail tests use."""
    radio, session, clock = await _real_lan_radio(monkeypatch)
    sub = await session.subscribe_rx("web")
    assert radio._audio_stream is not None
    radio._audio_transport._handle_packet(_make_audio_bytes(b"before-cut", send_seq=1))
    packet = await sub.get(timeout=2.0)
    assert packet is not None and packet.data == b"before-cut"
    advance_rx_silence(clock)
    session._check_liveness_locked()
    assert session.state is AudioSessionState.RECOVERING
    repair = session._rx_repair
    repair_task = repair._audio_silence_repair_task if repair else None
    if repair_task is not None:
        repair_task.cancel()
        await asyncio.gather(repair_task, return_exceptions=True)
    if teardown:
        await radio._teardown_audio_transport()
    starts = {"rx": 0, "tx": 0}
    for name in ("start_rx", "start_tx"):
        original = getattr(radio, name)

        async def counted(*args, _name=name, _original=original, **kwargs):
            starts[_name.removeprefix("start_")] += 1
            return await _original(*args, **kwargs)

        monkeypatch.setattr(radio, name, counted)
    return radio, session, sub, starts


async def test_lan_press_held_through_a_real_reconnect_tail(monkeypatch):
    """Pt 4a: a press held through the REAL reconnect tail of the network
    radio. Transmit is up after the tail, receive is back, and no leg is
    opened twice."""
    radio, session, sub, starts = await _lan_tail_setup(monkeypatch)
    tail = None
    gate = None
    try:
        entered, gate = _gated(monkeypatch, session, "_rearm_rx")
        tail = asyncio.create_task(radio._ensure_audio_transport())
        await await_until(lambda: entered.is_set())
        assert session._lock.locked()
        lease = await session.acquire_tx("web")
        gate.set()
        await asyncio.wait_for(tail, timeout=5.0)
        stream = radio._audio_stream
        assert stream is not None and stream.state is AudioState.TRANSMITTING
        assert starts["tx"] == 1, starts
        radio._audio_transport._handle_packet(
            _make_audio_bytes(b"after-tail", send_seq=2)
        )
        packet = await sub.get(timeout=2.0)
        assert packet is not None and packet.data == b"after-tail"
        await lease.push(b"\x00" * 1920)
        await lease.release()
        assert stream.state is AudioState.RECEIVING
        assert radio._audio_stream is stream, "a leg was opened twice"
        await sub.release()
    finally:
        if gate is not None:
            gate.set()
        if tail is not None:
            tail.cancel()
            await asyncio.gather(tail, return_exceptions=True)
        await _close_lan_radio(radio, session)


async def test_lan_lease_released_beside_a_real_reconnect_tail(monkeypatch):
    """Pt 4b: a lease held before the REAL reconnect tail and released
    beside it. Transmit is down after the tail and receive is back."""
    radio, session, sub, starts = await _lan_tail_setup(monkeypatch, teardown=False)
    tail = None
    gate = None
    try:
        lease = await session.acquire_tx("web")
        held_stream = radio._audio_stream
        assert held_stream is not None and held_stream.state is AudioState.TRANSMITTING
        await radio._teardown_audio_transport()
        entered, gate = _gated(monkeypatch, session, "_rearm_rx")
        tail = asyncio.create_task(radio._ensure_audio_transport())
        await await_until(lambda: entered.is_set())
        assert session._lock.locked()
        await lease.release()
        assert session.tx_demand == 0
        gate.set()
        await asyncio.wait_for(tail, timeout=5.0)
        stream = radio._audio_stream
        assert stream is not None and stream.state is AudioState.RECEIVING
        assert session.bus.rx_active
        radio._audio_transport._handle_packet(
            _make_audio_bytes(b"after-tail", send_seq=2)
        )
        packet = await sub.get(timeout=2.0)
        assert packet is not None and packet.data == b"after-tail"
        await sub.release()
    finally:
        if gate is not None:
            gate.set()
        if tail is not None:
            tail.cancel()
            await asyncio.gather(tail, return_exceptions=True)
        await _close_lan_radio(radio, session)


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_a_transmission_inside_a_round_without_its_output_is_logged(
    clock, monkeypatch, tmp_path, personality
):
    """Pt 5b: a round already running closes the held output; a
    transmission that begins inside it (PTT beside the round's slow 6 s
    device-list read) has no sound until the round ends. One warning
    line names the time: ``tx_without_audio_during_rx_repair``."""
    rig = await _listening(
        clock, monkeypatch, personality, managed=True, tmp_path=tmp_path
    )
    rig.refused = _refuse_opens(rig, monkeypatch)
    pump, session = rig.pump, rig.session
    caught = _WarningLines()
    try:
        if rig.poller is not None:
            await pump.finish(
                rig.composition.transport_ready(radio_writer(rig)),
                "the composition told the live transport",
            )
        lease = await pump.finish(session.acquire_tx("web"), "the TX demand")
        assert rig.driver.tx_running
        rig.refused.add("open_rx")
        await _round_in_its_open(rig, read=6.0)
        assert not rig.driver.tx_running, "the round did not close the output"
        await _press(rig)
        assert rig.radio.rx_repair_transmitting()
        pressed_at = clock()
        frame = asyncio.create_task(lease.push(_MIC_FRAME))
        await _no_lock(rig)
        await pump.wait_for(
            lambda: frame.done() or None, "the waited frame delivered", timeout=60.0
        )
        frame.result()
        back_at = clock()
        assert rig.driver.tx_running, "the leg did not come back with the round"
        lines = [
            line
            for line in caught.lines
            if "event=tx_without_audio_during_rx_repair" in line
        ]
        assert len(lines) == 1, caught.lines
        match = re.search(r"seconds=(\d+\.\d)", lines[0])
        assert match is not None, lines
        reported = float(match.group(1))
        # Only the transmission counts: from the press, not from the close
        # of the output at the start of the round.
        assert back_at - pressed_at - 0.3 <= reported <= back_at - pressed_at + 0.1, (
            lines,
            pressed_at,
            back_at,
        )
        await _unpress(rig)
        await pump.finish(lease.release(), "the release")
        await _released(rig)
    finally:
        caught.detach()
        await _close(rig)
