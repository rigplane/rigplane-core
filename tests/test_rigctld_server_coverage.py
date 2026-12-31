"""Extra coverage tests for rigctld/server.py.

Covers:
- circuit_breaker_state property: None and non-None (lines 92-96)
- start() auto-init when protocol/handler is None (lines 104-122)
- _accept_client wsjtx_compat prewarm first client (line 230)
- _wsjtx_compat_prewarm: all branches (lines 248-269)
- quit command in _handle_client (lines 343-345)
- ConnectionResetError in _handle_client (lines 422-425)
- _readline: LimitOverrunError (line 456) and too-long line (line 458)
- Rate-limited response (EIO) in _handle_client
- Command timeout in _handle_client
- parse_error raises generic Exception → EPROTO
"""

from __future__ import annotations

import asyncio
import gc
import os
import socket
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from rigplane.rigctld.contract import RigctldCommand, RigctldConfig, RigctldResponse
from rigplane.rigctld.server import RigctldServer
from rigplane.testing.timing import VirtualClock, await_until

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_FREQ_CMD = RigctldCommand(short_cmd="f", long_cmd="get_freq", is_set=False)
_QUIT_CMD = RigctldCommand(short_cmd="q", long_cmd="quit", is_set=False)
_FREQ_RESP = RigctldResponse(values=["14074000"], error=0)
_RESPONSE_BYTES = b"14074000\nRPRT 0\n"
_ERROR_BYTES_ENIMPL = b"RPRT -4\n"
_ERROR_BYTES_EIO = b"RPRT -6\n"
_ERROR_BYTES_EPROTO = b"RPRT -8\n"
_ERROR_BYTES_ETIMEOUT = b"RPRT -5\n"


def _addr(server: RigctldServer) -> tuple[str, int]:
    assert server._server is not None
    return server._server.sockets[0].getsockname()


async def _connect(
    server: RigctldServer,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    host, port = _addr(server)
    return await asyncio.open_connection(host, port)


async def _close(writer: asyncio.StreamWriter) -> None:
    try:
        writer.close()
        await writer.wait_closed()
    except Exception:
        pass


def _eof_pending(reader: asyncio.StreamReader) -> str:
    """Has the kernel delivered EOF on the client socket (MOR-5544)?

    ``yes`` (EOF queued), ``no`` (nothing queued at this instant), ``bytes`` (data
    queued), ``unavailable`` (the transport or its socket is already gone, as after a
    reset), or the error name. Read-only: ``MSG_PEEK``. A diagnostic must never replace
    the timeout it explains, so it raises nothing.
    """
    sock = getattr(getattr(reader, "_transport", None), "_sock", None)
    if sock is None:
        return "unavailable"
    try:
        waiting = sock.recv(1, socket.MSG_PEEK)
    except BlockingIOError:
        return "no"
    except OSError as exc:
        return type(exc).__name__
    return "yes" if waiting == b"" else "bytes"


_TCP_STATES = {
    "01": "ESTABLISHED",
    "04": "FIN_WAIT1",
    "05": "FIN_WAIT2",
    "06": "TIME_WAIT",
    "08": "CLOSE_WAIT",
    "0A": "LISTEN",
}


def _server_end_holders(reader: asyncio.StreamReader) -> str:
    """:func:`_holders_of_server_end`, which can never raise: it only explains a failure."""
    try:
        return _holders_of_server_end(reader)
    except Exception as exc:  # noqa: BLE001 - a diagnostic must not replace the timeout
        return f"n/a ({type(exc).__name__}: {exc})"


def _holders_of_server_end(reader: asyncio.StreamReader) -> str:
    """Who still holds the server end of this client socket's connection?

    Linux only (``/proc``), read-only: the kernel rows of both ends, the
    descriptors of this process that still refer to them, and the state of
    every socket transport owning one of those descriptors. ``n/a`` where
    ``/proc`` is absent.
    """
    sock = reader._transport.get_extra_info("socket")
    if sock is None:
        return "n/a (client socket already detached)"
    try:
        _, client_port = sock.getsockname()[:2]
        _, server_port = sock.getpeername()[:2]
        with open("/proc/net/tcp") as f:
            next(f)
            rows = [line.split() for line in f]
    except OSError as exc:
        return f"n/a ({exc})"
    ends = [
        r
        for r in rows
        if {int(r[1].split(":")[1], 16), int(r[2].split(":")[1], 16)}
        == {client_port, server_port}
    ]
    if not ends:
        return "no kernel row: the connection is gone from this host"
    inodes = {r[9] for r in ends}
    holders: dict[int, str] = {}
    try:
        names = os.listdir("/proc/self/fd")
    except OSError:
        names = []
    for name in names:
        try:
            target = os.readlink(f"/proc/self/fd/{name}")
        except OSError:
            continue
        if target[8:-1] in inodes:
            holders[int(name)] = target
    transports = [
        f"fd={obj._sock.fileno()} closing={obj._closing} conn_lost={obj._conn_lost}"
        for obj in gc.get_objects()
        if isinstance(obj, asyncio.transports.WriteTransport)
        and getattr(obj, "_sock", None) is not None
        and obj._sock.fileno() in holders
    ]
    kernel = "; ".join(
        f"{r[1]}->{r[2]} {_TCP_STATES.get(r[3], r[3])} inode={r[9]}" for r in ends
    )
    return (
        f"kernel rows: {kernel}; descriptors here: {holders}; transports: {transports}"
    )


async def _read_bounded(
    reader: asyncio.StreamReader, nbytes: int, description: str
) -> bytes:
    """Read a server response, failing (not hanging) when none arrives.

    The response is a real socket event, so the wait uses a real deadline
    via :func:`await_until`: a suppressed response fails the test within the
    bound instead of parking it until an external watchdog fires.
    """
    task = asyncio.ensure_future(reader.read(nbytes))
    try:
        assert await await_until(
            lambda: task.done(), timeout=5.0, description=description
        )
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait({task})


def _make_proto(
    parse_return: RigctldCommand | None = _FREQ_CMD,
    parse_raises: Exception | None = None,
) -> MagicMock:
    m = MagicMock(name="protocol")
    if parse_raises is not None:
        m.parse_line.side_effect = parse_raises
    else:
        m.parse_line.return_value = parse_return
    m.format_response.return_value = _RESPONSE_BYTES
    m.format_error.side_effect = lambda err: f"RPRT {err}\n".encode()
    return m


def _make_handler(response: RigctldResponse | None = None) -> MagicMock:
    m = MagicMock(name="handler")
    m.execute = AsyncMock(return_value=response or _FREQ_RESP)
    return m


@pytest.fixture
def cfg() -> RigctldConfig:
    return RigctldConfig(
        host="127.0.0.1",
        port=0,
        max_clients=5,
        client_timeout=0.5,
        command_timeout=0.3,
    )


@pytest.fixture
def mock_radio() -> MagicMock:
    radio = MagicMock(name="radio")
    radio.connected = True
    radio.radio_ready = True
    radio.control_connected = True
    # On Python 3.11 a bare mock passes for every runtime protocol, and the
    # WSJT-X prewarm then awaits this answer.
    radio.confirm_main_selected = AsyncMock(return_value=None)
    return radio


@pytest.fixture
async def server(mock_radio: MagicMock, cfg: RigctldConfig) -> RigctldServer:  # type: ignore[misc]
    proto = _make_proto()
    handler = _make_handler()
    srv = RigctldServer(mock_radio, cfg, _protocol=proto, _handler=handler)
    await srv.start()
    yield srv  # type: ignore[misc]
    await srv.stop()


@pytest.mark.asyncio
async def test_start_aborts_before_listening_when_radio_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rigplane.runtime import startup_checks

    clock = VirtualClock()
    clock.scope_to(monkeypatch, startup_checks)
    radio = MagicMock(name="radio")
    radio.connected = False
    radio.radio_ready = False
    radio.control_connected = False
    cfg = RigctldConfig(host="127.0.0.1", port=0)
    srv = RigctldServer(radio, cfg, _protocol=_make_proto(), _handler=_make_handler())

    with patch(
        "rigplane.rigctld.server.asyncio.start_server", new=AsyncMock()
    ) as start_server:
        with pytest.raises(RuntimeError, match="startup aborted"):
            await srv.start()
    start_server.assert_not_awaited()
    assert 5.0 <= clock() <= 5.1 + 1e-9


# ---------------------------------------------------------------------------
# circuit_breaker_state property — lines 92-96
# ---------------------------------------------------------------------------


class TestCircuitBreakerState:
    def test_returns_none_when_no_circuit_breaker(
        self, mock_radio: MagicMock, cfg: RigctldConfig
    ) -> None:
        srv = RigctldServer(mock_radio, cfg)
        # Before start() circuit_breaker is None
        assert srv.circuit_breaker_state is None

    async def test_returns_state_after_start(
        self, mock_radio: MagicMock, cfg: RigctldConfig
    ) -> None:
        from rigplane.rigctld.circuit_breaker import CircuitBreaker

        proto = _make_proto()
        handler = _make_handler()
        cb = CircuitBreaker()
        srv = RigctldServer(
            mock_radio, cfg, _protocol=proto, _handler=handler, _circuit_breaker=cb
        )
        await srv.start()
        try:
            # CircuitBreaker injected; state should be CLOSED
            state = srv.circuit_breaker_state
            assert state is not None
            assert state.value == "CLOSED"
        finally:
            await srv.stop()


# ---------------------------------------------------------------------------
# start() with pre-set protocol and nil handler (lines 104-122)
# ---------------------------------------------------------------------------


async def test_start_creates_protocol_and_handler_when_none(
    mock_radio: MagicMock,
    cfg: RigctldConfig,
) -> None:
    """If _protocol/_handler are None, start() should auto-create them."""
    srv = RigctldServer(mock_radio, cfg)
    await srv.start()
    try:
        assert srv._protocol is not None
        assert srv._rig_handler is not None
    finally:
        await srv.stop()


# ---------------------------------------------------------------------------
# quit command (line 343-345)
# ---------------------------------------------------------------------------


async def test_quit_command_closes_connection(
    server: RigctldServer, virtual_clock: VirtualClock
) -> None:
    """Sending 'q\\n' must close the connection cleanly."""
    # The shared fixture's parser answers every line as a frequency read;
    # route this test's line to the real quit branch instead.
    server._protocol.parse_line.return_value = _QUIT_CMD
    reader, writer = await _connect(server)
    try:
        writer.write(b"q\n")
        await writer.drain()
        # The server answers nothing and closes the socket: the read ends at EOF.
        closed = asyncio.ensure_future(reader.read(1024))
        assert await await_until(
            lambda: closed.done(), timeout=5.0, description="the quit close"
        )
        assert closed.result() == b""
    finally:
        await _close(writer)


# ---------------------------------------------------------------------------
# Rate limiting (EIO) — line 354-356
# ---------------------------------------------------------------------------


async def test_rate_limited_client_receives_eio(
    mock_radio: MagicMock, virtual_clock: VirtualClock
) -> None:
    """Rate-limited commands should return RPRT -6 (EIO)."""
    cfg = RigctldConfig(
        host="127.0.0.1",
        port=0,
        client_timeout=1.0,
        command_timeout=0.3,
        command_rate_limit=1,  # max 1 cmd/sec
    )
    proto = _make_proto()
    handler = _make_handler()
    # Drive the server's 1-second rate-limit window with the virtual clock:
    # with time frozen, the second command lands inside the first one's window.
    srv = RigctldServer(
        mock_radio, cfg, _protocol=proto, _handler=handler, clock=virtual_clock
    )
    await srv.start()
    try:
        reader, writer = await _connect(srv)
        # First command — allowed
        writer.write(b"f\n")
        await writer.drain()
        assert b"RPRT 0" in await _read_bounded(
            reader, 256, "the allowed command response"
        )
        # Second command immediately — rate limited
        writer.write(b"f\n")
        await writer.drain()
        assert b"RPRT -6" in await _read_bounded(
            reader, 256, "the rate-limited response"
        )
    finally:
        await _close(writer)
        await srv.stop()


# ---------------------------------------------------------------------------
# Command timeout (ETIMEOUT) — lines 368-376
# ---------------------------------------------------------------------------


async def test_command_timeout_returns_etimeout(
    mock_radio: MagicMock, virtual_clock: VirtualClock
) -> None:
    """When handler.execute times out, RPRT -5 (ETIMEOUT) should be returned."""
    cfg = RigctldConfig(
        host="127.0.0.1",
        port=0,
        client_timeout=1.0,
        command_timeout=0.05,  # very short
    )
    proto = _make_proto()
    handler = _make_handler()

    started = asyncio.Event()

    async def slow_execute(cmd: RigctldCommand) -> RigctldResponse:
        started.set()
        await asyncio.sleep(10.0)  # runs on the virtual clock; never reaches it
        return _FREQ_RESP

    handler.execute = slow_execute
    srv = RigctldServer(mock_radio, cfg, _protocol=proto, _handler=handler)
    await srv.start()
    try:
        reader, writer = await _connect(srv)
        writer.write(b"f\n")
        await writer.drain()
        # The slow command starting is a real worker event; the 0.05 s
        # command timeout is a virtual timer, so elapse past it explicitly.
        assert await await_until(
            lambda: started.is_set(), timeout=5.0, description="the slow command start"
        )
        await virtual_clock.elapse(0.2)
        assert b"RPRT -5" in await _read_bounded(
            reader, 256, "the command-timeout response"
        )
    finally:
        await _close(writer)
        await srv.stop()


# ---------------------------------------------------------------------------
# parse_line raises generic Exception → EPROTO (lines 334-340)
# ---------------------------------------------------------------------------


async def test_generic_parse_error_returns_eproto(
    mock_radio: MagicMock, cfg: RigctldConfig, virtual_clock: VirtualClock
) -> None:
    """A non-ValueError exception from parse_line must return EPROTO."""
    proto = _make_proto(parse_raises=RuntimeError("internal error"))
    handler = _make_handler()
    srv = RigctldServer(mock_radio, cfg, _protocol=proto, _handler=handler)
    await srv.start()
    try:
        reader, writer = await _connect(srv)
        writer.write(b"f\n")
        await writer.drain()
        assert b"RPRT -8" in await _read_bounded(  # EPROTO
            reader, 256, "the parse-error response"
        )
    finally:
        await _close(writer)
        await srv.stop()


# ---------------------------------------------------------------------------
# handler.execute raises generic Exception → EIO (lines 377-383)
# ---------------------------------------------------------------------------


async def test_handler_exception_returns_eio(
    mock_radio: MagicMock, cfg: RigctldConfig, virtual_clock: VirtualClock
) -> None:
    """If handler.execute raises an unexpected error, RPRT -6 (EIO) is returned."""
    proto = _make_proto()
    handler = _make_handler()
    handler.execute = AsyncMock(side_effect=RuntimeError("radio exploded"))
    srv = RigctldServer(mock_radio, cfg, _protocol=proto, _handler=handler)
    await srv.start()
    try:
        reader, writer = await _connect(srv)
        writer.write(b"f\n")
        await writer.drain()
        assert b"RPRT -6" in await _read_bounded(  # EIO
            reader, 256, "the handler-error response"
        )
    finally:
        await _close(writer)
        await srv.stop()


# ---------------------------------------------------------------------------
# _readline: line too long (line 458)
# ---------------------------------------------------------------------------


async def test_readline_line_too_long_closes_connection(
    mock_radio: MagicMock, virtual_clock: VirtualClock
) -> None:
    """A command line that exceeds max_line_length should close the connection."""
    cfg = RigctldConfig(
        host="127.0.0.1",
        port=0,
        client_timeout=0.5,
        max_line_length=10,  # only 10 chars allowed
    )
    proto = _make_proto()
    handler = _make_handler()
    srv = RigctldServer(mock_radio, cfg, _protocol=proto, _handler=handler)
    await srv.start()
    try:
        reader, writer = await _connect(srv)
        # Send a line that's longer than max_line_length
        writer.write(b"x" * 50 + b"\n")
        await writer.drain()
        # The server answers nothing and closes the socket: the read ends at EOF.
        closed = asyncio.ensure_future(reader.read(1024))
        assert await await_until(
            lambda: closed.done(), timeout=5.0, description="the framing-error close"
        )
        assert closed.result() == b""
    finally:
        await _close(writer)
        await srv.stop()


# ---------------------------------------------------------------------------
# Max clients enforcement (line 206-215)
# ---------------------------------------------------------------------------


async def test_max_clients_rejected(
    mock_radio: MagicMock, virtual_clock: VirtualClock
) -> None:
    """Connections beyond max_clients must be rejected immediately."""
    cfg = RigctldConfig(host="127.0.0.1", port=0, max_clients=1, client_timeout=2.0)
    proto = _make_proto()
    handler = _make_handler()

    async def slow_execute(cmd: RigctldCommand) -> RigctldResponse:
        await asyncio.sleep(0.05)  # runs on the virtual clock; holds the slot
        return _FREQ_RESP

    handler.execute = slow_execute
    srv = RigctldServer(mock_radio, cfg, _protocol=proto, _handler=handler)
    await srv.start()
    try:
        r1, w1 = await _connect(srv)
        w1.write(b"f\n")
        await w1.drain()
        # The first client holds the only slot, so the second connection is
        # refused at accept time and its socket closes without an answer.
        r2, w2 = await _connect(srv)
        refused = asyncio.ensure_future(r2.read(1024))
        polls = 0

        def refused_closed() -> bool:
            nonlocal polls
            polls += 1
            return refused.done()

        try:
            assert await await_until(
                refused_closed, timeout=5.0, description="the refused connection close"
            )
        except AssertionError as exc:
            # MOR-5544: reproduced on a WSL2 test host (about 1 in 100
            # connections, in bursts). The server logged the rejection and
            # closed the transport, the loop kept polling (~490 polls in 5 s),
            # yet the client socket never saw EOF: the kernel still listed the
            # server end of the connection as open, owned by this process.
            # Why that descriptor survives is not established, so no fix is
            # guessed; these two facts name the layer of the next failure.
            raise AssertionError(
                f"{exc}; loop polls={polls} (about 500 means the loop kept "
                f"running, a handful means this process or one callback "
                f"stalled); client EOF pending={_eof_pending(r2)} (no means "
                "no FIN or data had reached this socket at that instant); server end: "
                f"{_server_end_holders(r2)} (several descriptors for one "
                "inode means a duplicate kept it open; a transport with "
                "closing=True means its close never ran to the end)"
            ) from exc
        assert refused.result() == b""
    finally:
        for w in [w1, w2]:
            try:
                await _close(w)
            except Exception:
                pass
        await srv.stop()


# ---------------------------------------------------------------------------
# WSJTX compat prewarm (line 229-230)
# ---------------------------------------------------------------------------


async def test_wsjtx_compat_prewarm_triggers_on_first_client(
    mock_radio: MagicMock,
    virtual_clock: VirtualClock,
) -> None:
    """With wsjtx_compat=True, prewarm coroutine should be scheduled on first connect."""
    from rigplane.types import Mode

    cfg = RigctldConfig(
        host="127.0.0.1",
        port=0,
        client_timeout=0.5,
        wsjtx_compat=True,
    )
    proto = _make_proto()
    handler = _make_handler()

    mock_radio.get_mode_info = AsyncMock(return_value=(Mode.USB, 1))
    mock_radio.get_data_mode = AsyncMock(return_value=False)
    mock_radio.set_data_mode = AsyncMock(return_value=None)

    srv = RigctldServer(mock_radio, cfg, _protocol=proto, _handler=handler)
    await srv.start()
    try:
        reader, writer = await _connect(srv)
        # Prewarm runs as a background task on first connect: wait for its
        # first radio read instead of sleeping a fixed wall-time delay.
        assert await await_until(
            lambda: mock_radio.get_mode_info.await_count > 0,
            timeout=5.0,
            description="the WSJT-X compat prewarm",
        )
        mock_radio.get_mode_info.assert_awaited()
        await _close(writer)
    finally:
        await srv.stop()


async def test_wsjtx_compat_prewarm_applies_configured_data2_lan(
    mock_radio: MagicMock,
    virtual_clock: VirtualClock,
) -> None:
    """Route-derived config should steer WSJT-X packet mode to DATA2/LAN."""
    from rigplane.types import Mode

    cfg = RigctldConfig(
        host="127.0.0.1",
        port=0,
        client_timeout=0.5,
        wsjtx_compat=True,
        wsjtx_data_mode=2,
        wsjtx_data_mod_input=5,
    )
    proto = _make_proto()
    handler = _make_handler()

    mock_radio.profile = MagicMock(data_mode_count=3)
    mock_radio.get_mode_info = AsyncMock(return_value=(Mode.USB, 1))
    mock_radio.get_data_mode = AsyncMock(return_value=True)
    mock_radio.set_data_mode = AsyncMock(return_value=None)
    mock_radio.set_data2_mod_input = AsyncMock(return_value=None)

    srv = RigctldServer(mock_radio, cfg, _protocol=proto, _handler=handler)
    await srv.start()
    try:
        _reader, writer = await _connect(srv)
        # Prewarm runs as a background task on first connect: wait for its
        # final radio write instead of sleeping a fixed wall-time delay.
        assert await await_until(
            lambda: mock_radio.set_data_mode.await_count > 0,
            timeout=5.0,
            description="the WSJT-X compat DATA2 prewarm",
        )
        mock_radio.set_data2_mod_input.assert_awaited_once_with(5)
        mock_radio.set_data_mode.assert_awaited_once_with(2)
        mock_radio.set_data1_mod_input.assert_not_called()
        await _close(writer)
    finally:
        await srv.stop()
