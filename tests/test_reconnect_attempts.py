"""MOR-5664: what each reopen of a serial link observed, recorded at the open."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any, get_type_hints

import pytest

from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.backends.yaesu_cat import transport as cat_transport
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core._bounded_queue import BoundedQueue
from rigplane.core.reconnect_attempts import (
    MAX_RECONNECT_ATTEMPTS,
    ReconnectAttempt,
    ReconnectAttemptLog,
    ReconnectAttemptRow,
    ReconnectAttemptsCapable,
)
from rigplane.core.serial_open import SerialOpenOsError
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.testing.timing import VirtualClock, await_until, virtual_clock
from rigplane.web import server as server_module
from rigplane.web._delta_encoder import apply_delta
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.state_schema import (
    ReconnectAttemptPublic,
    ServerStatePublic,
    StateUpdateEnvelope,
)

from test_icom7610_serial_radio import _FakeUsbAudioDriver
from test_serial_link_health import _Cable, _finish, _patch_serial_monotonic
from test_web_server import _ws_connect, _ws_recv_frame
from test_yaesu_audio import FakeAudioDriver

_DEVICE = "COM3"
_NOT_FOUND_OS_ERROR = SerialOpenOsError("posix", errno.ENOENT, "ENOENT")
#: Virtual seconds one wait of the server test may take. The production retries
#: back off to 10 s (CAT poll loops) and 5 s (web radio poller), so this is a
#: bound for a stuck run, never the expected wait.
_VIRTUAL_BUDGET_S = 60.0
#: Real seconds a frame released on the loopback may take to reach the socket.
#: It is read within a few loop turns; a longer wait means no push came.
_FRAME_ARRIVAL_S = 1.0


def _not_found() -> FileNotFoundError:
    return FileNotFoundError(errno.ENOENT, "No such file or directory", _DEVICE)


async def _raises(error: BaseException) -> tuple[Any, Any]:
    raise error


async def _opens() -> tuple[Any, Any]:
    return "reader", "writer"


# ---------------------------------------------------------------- the log


async def test_nothing_is_recorded_before_the_first_successful_open() -> None:
    log = ReconnectAttemptLog()
    with pytest.raises(FileNotFoundError):
        await log.open(_DEVICE, _raises(_not_found()))
    await log.open(_DEVICE, _opens())
    assert log.attempts == ()


async def test_each_open_after_the_first_success_is_one_attempt() -> None:
    log = ReconnectAttemptLog()
    await log.open(_DEVICE, _opens())
    with pytest.raises(FileNotFoundError):
        await log.open(_DEVICE, _raises(_not_found()))
    assert await log.open("/dev/ttyUSB1", _opens()) == ("reader", "writer")

    failed, opened = log.attempts
    assert failed == ReconnectAttempt(
        attempt=1,
        at_epoch_ms=failed.at_epoch_ms,
        device=_DEVICE,
        open_result="serial_not_found",
        os_error=_NOT_FOUND_OS_ERROR,
    )
    assert isinstance(failed.at_epoch_ms, int)
    assert opened == ReconnectAttempt(
        attempt=2,
        at_epoch_ms=opened.at_epoch_ms,
        device="/dev/ttyUSB1",
        open_result="opened",
        os_error=None,
    )


async def test_a_cancelled_open_is_not_an_outcome() -> None:
    log = ReconnectAttemptLog()
    await log.open(_DEVICE, _opens())
    with pytest.raises(asyncio.CancelledError):
        await log.open(_DEVICE, _raises(asyncio.CancelledError()))
    assert log.attempts == ()


async def test_history_is_bounded_and_attempt_numbers_keep_counting() -> None:
    log = ReconnectAttemptLog()
    # The first open is the link's first success and records nothing; the
    # MAX + 5 attempts after it are numbered past the retained window.
    for _ in range(MAX_RECONNECT_ATTEMPTS + 6):
        await log.open(_DEVICE, _opens())
    assert len(log.attempts) == MAX_RECONNECT_ATTEMPTS
    assert log.attempts[0].attempt == 6
    assert log.attempts[-1].attempt == MAX_RECONNECT_ATTEMPTS + 5


async def test_each_recorded_attempt_writes_one_log_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log = ReconnectAttemptLog()
    with caplog.at_level(logging.INFO, logger="rigplane.core.reconnect_attempts"):
        await log.open(_DEVICE, _opens())
        with pytest.raises(FileNotFoundError):
            await log.open(_DEVICE, _raises(_not_found()))
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "rigplane.core.reconnect_attempts"
    ]
    assert len(messages) == 1
    assert (
        f"serial link: reopen attempt 1 on {_DEVICE}: open=serial_not_found "
        "os_error=posix/2/ENOENT"
    ) in messages[0]


async def test_kept_records_reach_listeners_and_a_failing_one_cannot_fail_the_open(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A listener observes: what it raises is logged, and the open it reports
    is the open that happened."""
    log = ReconnectAttemptLog()
    told: list[ReconnectAttempt] = []

    def failing(_record: ReconnectAttempt) -> None:
        raise RuntimeError("listener broke")

    unsubscribe = log.subscribe(told.append)
    log.subscribe(failing)
    await log.open(_DEVICE, _opens())  # the first open is a connect, not an attempt
    with (
        caplog.at_level(logging.ERROR, logger="rigplane.core.reconnect_attempts"),
        pytest.raises(FileNotFoundError),
    ):
        await log.open(_DEVICE, _raises(_not_found()))
    assert "reopen-attempt listener failed on attempt 1" in caplog.text
    unsubscribe()
    assert await log.open(_DEVICE, _opens()) == ("reader", "writer")
    assert [record.attempt for record in told] == [1]
    assert [record.open_result for record in log.attempts] == [
        "serial_not_found",
        "opened",
    ]


# ------------------------------------------------- the two production links


class _NotFoundCable(_Cable):
    """The shared fake cable; a missing port fails the open like a removed device."""

    async def open(self, *args: Any, **kwargs: Any) -> tuple[Any, Any]:
        if not self.present:
            raise _not_found()
        return await super().open(*args, **kwargs)


def _cat_link(cable: _NotFoundCable, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(cat_transport, "open_serial_port", cable.open)
    return cat_transport.YaesuCatTransport(device=_DEVICE)


def _civ_link(cable: _NotFoundCable) -> SerialCivLink:
    return SerialCivLink(
        device=_DEVICE, open_serial_connection=cable.open, require_optional_deps=False
    )


@virtual_clock
@pytest.mark.parametrize("kind", ["cat", "civ"])
async def test_link_records_only_the_opens_after_its_first_success(
    clock: VirtualClock, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_serial_monotonic(clock, monkeypatch)
    cable = _NotFoundCable("yaesu" if kind == "cat" else "icom")
    failed_open = (
        cat_transport.CatTransportError if kind == "cat" else FileNotFoundError
    )
    link = _cat_link(cable, monkeypatch) if kind == "cat" else _civ_link(cable)
    try:
        # The first connect fails: the port was never open, so nothing is kept.
        cable.present = False
        with pytest.raises(failed_open):
            await _finish(clock, link.connect())
        assert link.reconnect_attempts() == ()

        # The first successful open is a connect, not a reconnect.
        cable.present = True
        await _finish(clock, link.connect())
        assert link.reconnect_attempts() == ()

        cable.present = False
        await _finish(clock, link.close() if kind == "cat" else link.disconnect())
        with pytest.raises(failed_open):
            await _finish(clock, link.connect())
        (failed,) = link.reconnect_attempts()
        assert failed == ReconnectAttempt(
            attempt=1,
            at_epoch_ms=failed.at_epoch_ms,
            device=_DEVICE,
            open_result="serial_not_found",
            os_error=_NOT_FOUND_OS_ERROR,
        )

        cable.present = True
        await _finish(clock, link.connect())
        assert [item.open_result for item in link.reconnect_attempts()] == [
            "serial_not_found",
            "opened",
        ]
        assert [item.attempt for item in link.reconnect_attempts()] == [1, 2]
    finally:
        await _finish(clock, link.close() if kind == "cat" else link.disconnect())


# ------------------------------------------- the production web server


class _ControlSocket:
    """What one control socket carried, read through the public wire contract.

    Every ``state_update`` message is decoded with :class:`StateUpdateEnvelope`
    and folded into the running state by the server's own ``apply_delta``;
    :attr:`states` keeps each folded state as a validated
    :class:`ServerStatePublic`, one entry per frame, oldest first. A queue a
    test registered starts from that queue's baseline; a real socket gets
    its baseline as its first frame.
    """

    def __init__(self, baseline: Mapping[str, Any] | None = None) -> None:
        self._state: dict[str, Any] = dict(baseline or {})
        self.states: list[ServerStatePublic] = []

    def feed(self, message: dict[str, Any]) -> None:
        """Keep one control-socket message.

        A frame may be a delta or a full state: a client the server caught
        up after its queue overflowed is sent full frames.
        """
        if message.get("type") != "state_update":
            return
        StateUpdateEnvelope.model_validate(message["data"])
        self._state = apply_delta(self._state, message["data"])
        self.states.append(ServerStatePublic.model_validate(self._state))

    async def read(self, reader: asyncio.StreamReader) -> None:
        """Collect from the real socket until it closes or this is cancelled."""
        while True:
            try:
                _, payload = await _ws_recv_frame(reader, timeout=3600.0)
            except (asyncio.TimeoutError, asyncio.IncompleteReadError):
                return
            try:
                message = json.loads(payload)
            except ValueError:
                continue
            self.feed(message)


def _attempts(state: ServerStatePublic) -> list[ReconnectAttemptPublic]:
    """The reopen records a validated state carries (none before the first)."""
    return state.radioHealth.reconnectAttempts or []


async def _state_with_attempts(
    clock: VirtualClock,
    server: WebServer,
    radio: ReconnectAttemptsCapable,
    count: int,
) -> ServerStatePublic:
    """``GET /api/v1/state``, validated, once the radio's log holds *count*
    attempts.

    The clock advances one timer at a time and stops at the retry that
    recorded the attempt, so no later retry has run; the request is real I/O
    and is answered with the clock held. The public state is exactly the log
    as it stood at that retry.
    """
    await clock.elapse_until(
        lambda: len(radio.reconnect_attempts()) >= count,
        limit=_VIRTUAL_BUDGET_S,
        description=f"reopen attempt {count}",
    )
    return await _api_state(server)


async def _socket_state_with_attempts(
    clock: VirtualClock,
    socket: _ControlSocket,
    radio: ReconnectAttemptsCapable,
    count: int,
) -> ServerStatePublic:
    """The first state the socket carried once the log held attempt ``count``.

    Three steps, so the frame is built after attempt ``count`` and read
    before any later retry:

    (a) the clock advances one timer at a time and stops at the retry that
        recorded attempt ``count``: virtual time only, nothing real happened;
    (b) the clock moves by the server's broadcast gap. A push the server
        held back is a loop timer inside that gap, so it fires there and is
        built from exactly the log on record. No retry delay fits in the
        gap, so no later attempt exists (asserted);
    (c) the frame is real I/O: it is awaited with the clock held, so the log
        does not grow while the frame is on its way and what the socket
        carries is the whole log.
    """

    def carried() -> ServerStatePublic | None:
        for state in socket.states:
            if len(_attempts(state)) >= count:
                return state
        return None

    await clock.elapse_until(
        lambda: len(radio.reconnect_attempts()) >= count,
        limit=_VIRTUAL_BUDGET_S,
        description=f"reopen attempt {count}",
    )
    gap = server_module.STATE_BROADCAST_MIN_INTERVAL_S
    await clock.elapse(gap)
    assert len(radio.reconnect_attempts()) == count, (
        f"a retry ran inside the {gap}s broadcast gap: it must stay shorter "
        "than the shortest retry delay"
    )
    return await await_until(
        carried,
        timeout=_FRAME_ARRIVAL_S,
        interval=0.001,
        description=f"attempt {count} on the socket",
    )


async def _api_state(server: WebServer) -> ServerStatePublic:
    """``GET /api/v1/state`` from the running production server, validated
    against the public schema.

    The request is real I/O: it is awaited with the virtual clock held, so no
    retry can run while the answer is on its way.
    """

    async def request() -> dict[str, Any]:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            writer.write(
                "GET /api/v1/state HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                "Content-Length: 0\r\nConnection: close\r\n\r\n".encode("ascii")
            )
            await writer.drain()
            headers = await reader.readuntil(b"\r\n\r\n")
            assert headers.split(b"\r\n", 1)[0] == b"HTTP/1.1 200 OK"
            length = next(
                int(line.split(b":", 1)[1])
                for line in headers.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            return json.loads(await reader.readexactly(length))
        finally:
            writer.close()
            await writer.wait_closed()

    task = asyncio.create_task(request())
    try:
        await await_until(task.done, interval=0.001, description="state response")
        return ServerStatePublic.model_validate(task.result())
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _assert_radio_gone(state: ServerStatePublic) -> None:
    assert state.connection.rigConnected is False
    assert state.connection.radioReady is False
    assert state.radioHealth.radioLink == "reconnecting"


def _assert_opens_of_the_missing_port(rows: list[ReconnectAttemptPublic]) -> None:
    """Numbered from 1, every row is the same failed open of the missing port."""
    assert [row.attempt for row in rows] == list(range(1, len(rows) + 1)), rows
    for row in rows:
        assert isinstance(row.atMs, int)
        assert row.device == _DEVICE
        assert row.open == "serial_not_found", rows
        assert row.osError == _NOT_FOUND_OS_ERROR, rows


def _health_facts(state: ServerStatePublic) -> tuple[Any, ...]:
    """The classified health facts a state carries."""
    health = state.radioHealth
    return (
        health.radioLink,
        health.readiness,
        health.likelyCause,
        health.lastError,
        health.osError,
    )


def _assert_failed_open_facts(state: ServerStatePublic) -> None:
    """A state whose newest attempt is a failed open carries its OS error.

    ``radioHealth.osError`` mirrors the link's ``serial_open_os_error``,
    which its handler writes after the open returned (MOR-5847 round 2).
    """
    attempt = _attempts(state)[-1]
    assert attempt.open == "serial_not_found"
    assert state.radioHealth.osError == attempt.osError == _NOT_FOUND_OS_ERROR


def _serial_radio(
    personality: str, cable: _NotFoundCable, monkeypatch: pytest.MonkeyPatch
) -> tuple[Ic7300SerialRadio | YaesuCatRadio, Any]:
    """A production serial radio of either family, and the link that opens
    its port (the CI-V link itself; the CAT radio's own transport)."""
    if personality == "icom":
        link = _civ_link(cable)
        return (
            Ic7300SerialRadio(
                device=_DEVICE,
                civ_link=link,
                audio_driver=_FakeUsbAudioDriver(),
                _enumerate_serial_ports_fn=lambda: [],
            ),
            link,
        )
    monkeypatch.setattr(cat_transport, "open_serial_port", cable.open)
    radio = YaesuCatRadio(
        device=_DEVICE, profile="ftx1", audio_driver=FakeAudioDriver()
    )
    return radio, radio._transport


async def _failed_reopen(
    clock: VirtualClock, personality: str, cable: _NotFoundCable, link: Any
) -> None:
    """Open the port once, remove the cable, let the next open fail."""
    cat = personality == "yaesu"
    await _finish(clock, link.connect())
    cable.present = False
    await _finish(clock, link.close() if cat else link.disconnect())
    with pytest.raises(cat_transport.CatTransportError if cat else FileNotFoundError):
        await _finish(clock, link.connect())


def _drain(queue: BoundedQueue[dict[str, Any]]) -> list[dict[str, Any]]:
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return events


@virtual_clock
@pytest.mark.parametrize("personality", ["icom", "yaesu"])
async def test_a_recorded_attempt_reaches_control_clients_with_no_poller_tick(
    clock: VirtualClock, personality: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record alone puts the state update in a control client's queue.

    The server is never started, so no poller exists: whichever family's
    link records the reopen, the server is told and pushes the state that
    carries it (MOR-5847). The push is made on the loop's next turn, once
    the link wrote what the open returned; the record lands after the
    broadcast gap, so it goes out at once: no server task ever ran.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    # The server measures its broadcast gap with ``time.monotonic`` and sleeps
    # it on the loop: both must read this clock (MOR-3920: one clock).
    monkeypatch.setattr(server_module, "time", SimpleNamespace(monotonic=clock))
    cable = _NotFoundCable(personality)
    radio, link = _serial_radio(personality, cable, monkeypatch)
    server = WebServer(
        radio,
        WebConfig(host="127.0.0.1", port=0, discovery=False, read_only=True),
    )
    queue: BoundedQueue[dict[str, Any]] = BoundedQueue(maxsize=64)
    baseline = server.register_control_event_queue(queue)["data"]
    try:
        await _finish(clock, link.connect())
        await clock.elapse(server_module.STATE_BROADCAST_MIN_INTERVAL_S)
        await _failed_reopen(clock, personality, cable, link)
        events = _drain(queue)
        assert len(events) == 1, events
        socket = _ControlSocket(baseline)
        socket.feed(events[0])
        _assert_opens_of_the_missing_port(_attempts(socket.states[0]))
        assert not server._bg_tasks
    finally:
        await _finish(
            clock, link.close() if personality == "yaesu" else link.disconnect()
        )


@virtual_clock
@pytest.mark.parametrize("personality", ["icom", "yaesu"])
async def test_a_held_back_push_that_wakes_inside_its_gap_is_still_delivered(
    clock: VirtualClock, personality: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The broadcast throttle never loses the push it held back.

    The record lands inside the gap, so the server holds the push back for
    the rest of it. Woken a rounding error short of that — a loop may take a
    timer as due inside its clock resolution — the push used to find itself
    still pending, re-arm nothing and end with nothing sent. The clock is
    virtual: no real sleep is involved.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    # The server measures its broadcast gap with ``time.monotonic`` and sleeps
    # it on the loop: both must read this clock (MOR-3920: one clock).
    monkeypatch.setattr(server_module, "time", SimpleNamespace(monotonic=clock))
    cable = _NotFoundCable(personality)
    radio, link = _serial_radio(personality, cable, monkeypatch)
    server = WebServer(
        radio,
        WebConfig(host="127.0.0.1", port=0, discovery=False, read_only=True),
    )
    queue: BoundedQueue[dict[str, Any]] = BoundedQueue(maxsize=64)
    baseline = server.register_control_event_queue(queue)["data"]
    try:
        await _finish(clock, link.connect())
        # A registered queue gets its baseline from its own WebSocket handler,
        # so the queue is still empty here.
        server._last_state_broadcast = clock.now  # noqa: SLF001  the record lands inside the gap
        await _failed_reopen(clock, personality, cable, link)
        assert _drain(queue) == []  # held back
        held = server._pending_state_broadcast_task  # noqa: SLF001
        assert held is not None and not held.done()
        # The loop wakes the held-back push one nanosecond short of its gap.
        server._last_state_broadcast += 1e-9  # noqa: SLF001
        await clock.elapse(server_module.STATE_BROADCAST_MIN_INTERVAL_S)
        events = _drain(queue)
        assert len(events) == 1, events
        socket = _ControlSocket(baseline)
        socket.feed(events[0])
        assert [row.attempt for row in _attempts(socket.states[0])] == [1]
        await clock.elapse(server_module.STATE_BROADCAST_MIN_INTERVAL_S)
        assert _drain(queue) == []  # and nothing is sent twice
    finally:
        await _finish(
            clock, link.close() if personality == "yaesu" else link.disconnect()
        )


@virtual_clock
async def test_a_push_a_plain_loop_callback_makes_inside_the_gap_is_held_back(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The throttle holds back a push that no task makes, and sends it once.

    The SDR placement notifier reports a change through ``loop.call_soon``,
    where ``asyncio.current_task()`` is ``None``. With nothing held back the
    pending task is ``None`` as well, and the early-wake bypass — meant for
    the held-back push that woke a rounding error short of its window —
    took those two for "another push is pending" and sent at once, inside
    the gap.
    """
    monkeypatch.setattr(server_module, "time", SimpleNamespace(monotonic=clock))
    server = WebServer(
        None,
        WebConfig(
            radio_model="IC-7610",
            host="127.0.0.1",
            port=0,
            discovery=False,
            read_only=True,
        ),
    )
    queue: BoundedQueue[dict[str, Any]] = BoundedQueue(maxsize=64)
    baseline = server.register_control_event_queue(queue)["data"]
    server.command_state_store.apply(
        Observation(
            path=FieldPath.active("0", "freq_mode", "freq_hz"),
            value=14_074_000,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=clock.now,
            max_age=None,
        )
    )
    server._last_state_broadcast = clock.now  # noqa: SLF001  the change lands inside the gap
    asyncio.get_running_loop().call_soon(server._broadcast_state_update)
    await clock.elapse(0)
    assert _drain(queue) == []  # held back
    held = server._pending_state_broadcast_task  # noqa: SLF001
    assert held is not None and not held.done()

    await clock.elapse(server_module.STATE_BROADCAST_MIN_INTERVAL_S)
    [deferred] = _drain(queue)
    await clock.elapse(server_module.STATE_BROADCAST_MIN_INTERVAL_S)
    assert _drain(queue) == []  # and nothing is sent twice
    # The one deferred update is the change that was held back.
    StateUpdateEnvelope.model_validate(deferred["data"])
    view = ServerStatePublic.model_validate(apply_delta(baseline, deferred["data"]))
    assert view.main.freqHz == 14_074_000


@virtual_clock
@pytest.mark.usefixtures("isolated_eibi_cache")
@pytest.mark.parametrize("personality", ["icom", "yaesu"])
async def test_failed_reopen_reaches_http_and_control_socket_while_radio_is_gone(
    clock: VirtualClock, personality: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed reopen is public at once, over the control socket and HTTP.

    One control socket stays open for the whole journey, asking for leaf
    deltas the way the browser does (``?state_delta=2``). Each of the three
    reopens — the first failure, the second identical failure and the
    successful reopen — arrives on it as its own update, inside the
    broadcast gap after the retry that recorded it, so the record's own
    push carried it and no later retry, poll or request did; HTTP serves
    the same attempts while the radio is still gone. Two identical failures
    advance the health revision but not the age of the unchanged verdict,
    the successful reopen is exactly the next attempt, and every frame and
    body validates against the public schema.

    The clock moves only between retries, one timer at a time, and across
    the server's broadcast gap, and is held while a request or a push is on
    its way, so the state a read returns is the log as it stood at the
    retry that produced it.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    # The server measures its broadcast gap with ``time.monotonic`` and sleeps
    # it on the loop: both must read this clock, or a push held back for the
    # gap never fires while the virtual clock is held.
    monkeypatch.setattr(server_module, "time", SimpleNamespace(monotonic=clock))
    cable = _NotFoundCable(personality)
    radio, _link = _serial_radio(personality, cable, monkeypatch)
    assert isinstance(radio, ReconnectAttemptsCapable)
    assert radio.reconnect_attempts() == ()

    server = WebServer(
        radio,
        WebConfig(host="127.0.0.1", port=0, discovery=False, read_only=True),
    )
    socket = _ControlSocket()
    collector: asyncio.Task[None] | None = None
    socket_writer: asyncio.StreamWriter | None = None
    try:
        # A connect and a server start wait on timers; the WebSocket upgrade
        # is real I/O and is awaited with the clock held.
        await _finish(clock, radio.connect())
        assert radio.reconnect_attempts() == ()
        await _finish(clock, server.start())
        connect = asyncio.create_task(
            _ws_connect("127.0.0.1", server.port, "/api/v1/ws?state_delta=2")
        )
        await await_until(connect.done, interval=0.001, description="ws upgrade")
        socket_reader, socket_writer, _ = connect.result()
        collector = asyncio.create_task(socket.read(socket_reader))

        def update_of(state: ServerStatePublic) -> int:
            """Which frame of this socket carried *state*."""
            return next(i for i, kept in enumerate(socket.states) if kept is state)

        # The cable is gone and the link drops: the production poller reopens.
        cable.present = False
        cable.reader.feed_eof()

        first = await _state_with_attempts(clock, server, radio, count=1)
        _assert_radio_gone(first)
        _assert_opens_of_the_missing_port(_attempts(first))

        # The connected control socket carried the same attempts, with the
        # health facts the link wrote after the open returned: the ones the
        # server serves over HTTP at that moment.
        socket_first = await _socket_state_with_attempts(
            clock, socket, radio, count=len(_attempts(first))
        )
        _assert_failed_open_facts(socket_first)
        served_again = await _api_state(server)
        assert _attempts(socket_first) == _attempts(served_again)
        assert _health_facts(socket_first) == _health_facts(served_again)

        # The next retry fails the same way: a new attempt, the same verdict.
        # Its update is the record's own: the same socket carries attempt 2
        # inside the broadcast gap after the retry, with nothing later in it.
        seen = len(_attempts(first))
        socket_second = await _socket_state_with_attempts(
            clock, socket, radio, count=seen + 1
        )
        assert len(_attempts(socket_second)) == seen + 1  # its own update
        assert update_of(socket_first) < update_of(socket_second)
        _assert_failed_open_facts(socket_second)
        second = await _state_with_attempts(clock, server, radio, count=seen + 1)
        _assert_radio_gone(second)
        assert _attempts(socket_second) == _attempts(second)
        assert _health_facts(socket_second) == _health_facts(second)
        _assert_opens_of_the_missing_port(_attempts(second))
        assert _health_facts(second) == _health_facts(first)
        assert second.healthRevision > first.healthRevision
        assert second.radioHealth.sinceMs > first.radioHealth.sinceMs

        # The cable is back: the successful reopen is exactly the next
        # attempt, the same socket carries it the same way, and it is public
        # before the radio reports ready.
        cable.present = True
        seen = len(_attempts(second))
        socket_reopened = await _socket_state_with_attempts(
            clock, socket, radio, count=seen + 1
        )
        reopened = _attempts(socket_reopened)
        assert len(reopened) == seen + 1  # its own update
        assert update_of(socket_second) < update_of(socket_reopened)
        state = await _state_with_attempts(clock, server, radio, count=seen + 1)
        assert reopened == _attempts(state)
        _assert_opens_of_the_missing_port(reopened[:seen])
        assert reopened[seen].attempt == reopened[seen - 1].attempt + 1, reopened
        assert reopened[seen].open == "opened"
        assert "osError" not in reopened[seen].model_fields_set

        # The radio recovers on the reopened port. With the port back every
        # later open succeeds too: the CAT poll loops each reopen from their
        # own backoff, so more ``opened`` rows may follow before the radio is
        # ready. They are numbered on from the successful reopen.
        def recovered() -> bool:
            return radio.radio_ready is True and radio.control_connected is True

        await clock.elapse_until(
            recovered, limit=_VIRTUAL_BUDGET_S, description="the radio to recover"
        )
        recovered_state = await _api_state(server)
        assert recovered_state.connection.radioReady is True
        assert recovered_state.radioHealth.radioLink == "connected"
        final = _attempts(recovered_state)
        assert final[: len(reopened)] == reopened
        assert [row.attempt for row in final] == list(range(1, len(final) + 1))
        assert all(row.open == "opened" for row in final[seen:]), final
        assert all("osError" not in row.model_fields_set for row in final[seen:]), final
    finally:
        # Close the socket first: the EOF ends the collector's read wherever
        # that read is. A bare cancel() parks it forever on Python 3.11 when
        # the request lands while the collector is between two ``wait_for``
        # reads, so ``gather`` never returns (the same teardown as
        # ``tests/test_memory_recall.py``). The cancel stays as the backstop.
        if socket_writer is not None:
            socket_writer.close()
        if collector is not None:
            try:
                await await_until(collector.done, description="the collector to finish")
            finally:
                collector.cancel()
                await asyncio.gather(collector, return_exceptions=True)
        if socket_writer is not None:
            try:
                await socket_writer.wait_closed()
            except Exception:
                pass
        try:
            await _finish(clock, server.stop())
        finally:
            await _finish(clock, radio.disconnect())


# ------------------------------------------------------------- the wire row


def test_wire_row_carries_the_record_and_tolerates_unknown_open_classes() -> None:
    row = ReconnectAttempt(
        7, 1_700_000_000_000, "/dev/ttyUSB0", "serial_hot_plugged"
    ).wire_row()
    assert row == {
        "attempt": 7,
        "atMs": 1_700_000_000_000,
        "device": "/dev/ttyUSB0",
        "open": "serial_hot_plugged",
    }
    failed = ReconnectAttempt(
        8, 1_700_000_000_001, "/dev/ttyUSB0", "serial_busy", _NOT_FOUND_OS_ERROR
    ).wire_row()
    assert failed["osError"] == {
        "kind": "posix",
        "code": errno.ENOENT,
        "name": "ENOENT",
    }
    with pytest.raises(ValueError):
        ReconnectAttemptPublic.model_validate({"attempt": 9, "atMs": 1, "device": None})


def test_wire_rows_validate_against_the_public_schema() -> None:
    """The typed row is what ``ReconnectAttemptPublic`` accepts, key for key.

    The server serves the rows as they are; the public schema, a dev-only
    dependency, stays on the test bench as their contract. A field added
    to one and not the other fails here.
    """
    assert set(get_type_hints(ReconnectAttemptRow)) == set(
        ReconnectAttemptPublic.model_fields
    )
    opened = ReconnectAttempt(7, 1_700_000_000_000, "/dev/ttyUSB0", "opened")
    failed = ReconnectAttempt(
        8, 1_700_000_000_001, "/dev/ttyUSB0", "serial_busy", _NOT_FOUND_OS_ERROR
    )
    # A record always carries the path the link tried; an empty one is a
    # row without a device.
    without_device = ReconnectAttempt(9, 1_700_000_000_002, "", "opened")
    for record in (opened, failed, without_device):
        row = record.wire_row()
        parsed = ReconnectAttemptPublic.model_validate(row)
        assert parsed.attempt == record.attempt
        assert parsed.atMs == record.at_epoch_ms
        assert parsed.device == record.device
        assert parsed.open == record.open_result
        assert parsed.osError == record.os_error
        assert ("osError" in row) == (record.os_error is not None)


def test_radios_without_a_serial_link_report_no_attempts() -> None:
    read = WebServer._reconnect_attempt_rows
    assert read(SimpleNamespace(_radio=None)) == []
    assert read(SimpleNamespace(_radio=object())) == []
    serial = SimpleNamespace(
        reconnect_attempts=lambda: (
            ReconnectAttempt(3, 4000, "/dev/ttyUSB0", "serial_busy"),
        ),
        on_reconnect_attempt=ReconnectAttemptLog().subscribe,
    )
    assert read(SimpleNamespace(_radio=serial)) == [
        {"attempt": 3, "atMs": 4000, "device": "/dev/ttyUSB0", "open": "serial_busy"}
    ]
