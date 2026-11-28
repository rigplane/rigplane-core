"""Real TCP and PTY endpoints for ``CivSerialFake`` (MOR-3594).

The tests drive the endpoints the way an installed app would: raw TCP
clients, the production ``open_serial_port`` open over pyserial's
``socket://`` handler via an unmodified ``SerialCivLink``, and on
macOS/Linux a real pseudo-terminal slave, with vanish/reappear teardown
and the no-leak lifecycle pinned on the real streams.
"""

from __future__ import annotations

import asyncio
import errno
import os
import sys
from typing import TypeVar

import pytest
import serial

from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.types import CivFrame

from rigplane.testing.timing import VirtualClock, await_until

from rigplane_testkit.serial import CivSerialFake
from rigplane_testkit.serial.endpoints import PtyEndpoint, TcpEndpoint

T = TypeVar("T")


async def _await_task(task: asyncio.Task[T], timeout: float, description: str) -> T:
    """Wait for *task* with a real-time bound on a virtual loop.

    ``asyncio.wait_for`` deadlines run on the loop clock, which the shared
    ``virtual_clock`` fixture freezes; :func:`await_until` keeps a real
    deadline instead, so a missing event fails at *timeout*, not at the
    module's ``pytest.mark.timeout`` watchdog. Delegates the wait to the
    shared helper (no per-file clock or wait copy). Propagates the task's
    result or exception; on timeout the task is cancelled, joined, and
    :class:`asyncio.TimeoutError` is raised, matching the ``wait_for``
    contract these waits replace.
    """
    try:
        await await_until(
            lambda: task.done(),
            timeout=timeout,
            description=description,
        )
    except AssertionError as exc:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        raise asyncio.TimeoutError(
            f"timed out after {timeout}s waiting for {description}"
        ) from exc
    return task.result()


async def _read_frame(reader: asyncio.StreamReader, timeout: float = 3.0) -> bytes:
    """One ``FE FE ... FD`` frame off a raw byte stream."""
    read_task: asyncio.Task[bytes] = asyncio.ensure_future(reader.readuntil(b"\xfd"))
    return bytes(await _await_task(read_task, timeout, "a CI-V frame arriving"))


async def _read_reply(
    reader: asyncio.StreamReader, frame: bytes, timeout: float = 3.0
) -> CivFrame:
    """Skip the USB CI-V echo of *frame*; return the parsed reply behind it."""
    assert await _read_frame(reader, timeout) == frame
    return parse_civ_frame(await _read_frame(reader, timeout))


def _ident(fake: CivSerialFake) -> bytes:
    return build_civ_frame(fake.civ_addr, CONTROLLER_ADDR, 0x19, sub=0x00)


async def _link_reply(link: SerialCivLink, timeout: float = 2.0) -> CivFrame | None:
    """Receive until the radio's reply arrives, skipping the USB echo."""
    # The link's own ``receive`` bound runs on the loop clock (frozen by the
    # shared ``virtual_clock`` fixture), so bound each receive with a task
    # plus a real-deadline ``await_until`` instead of manual clock polling.
    # A quiet link returns None (as before); the task's result or exception
    # otherwise propagates to the caller.
    while True:
        receive_task = asyncio.ensure_future(link.receive(timeout=timeout))
        try:
            await await_until(
                lambda: receive_task.done(),
                timeout=timeout,
                description="the link delivering a frame",
            )
        except AssertionError:
            receive_task.cancel()
            try:
                await receive_task
            except (asyncio.CancelledError, Exception):
                pass
            return None
        raw = receive_task.result()
        if raw is None:
            return None
        frame = parse_civ_frame(raw)
        if frame.to_addr == CONTROLLER_ADDR:
            return frame


async def _pty_ident_reply(fake: CivSerialFake, device: str) -> None:
    port = await asyncio.to_thread(serial.Serial, device, 115200, timeout=3)
    try:
        await asyncio.to_thread(port.write, _ident(fake))
        for _ in range(2):  # the USB CI-V echo, then the radio's reply
            worker_task = asyncio.ensure_future(
                asyncio.to_thread(port.read_until, b"\xfd")
            )
            frame = await _await_task(
                worker_task, 5.0, "the PTY delivering a CI-V frame"
            )
        assert parse_civ_frame(bytes(frame)).data == fake.model_id
    finally:
        await asyncio.to_thread(port.close)


async def test_tcp_echo_identity_and_frequency_over_raw_sockets() -> None:
    fake = CivSerialFake(frequency_hz=14_074_000)
    endpoint = TcpEndpoint(fake)
    await endpoint.start()
    try:
        assert endpoint.device_url == f"socket://127.0.0.1:{endpoint.port}"

        reader, writer = await asyncio.open_connection("127.0.0.1", endpoint.port)
        ident = _ident(fake)
        writer.write(ident)
        await writer.drain()
        reply = await _read_reply(reader, ident)
        assert (reply.command, reply.sub) == (0x19, 0x00)
        assert reply.from_addr == fake.civ_addr
        assert reply.data == fake.model_id

        set_freq = build_civ_frame(
            fake.civ_addr, CONTROLLER_ADDR, 0x05, data=b"\x00\x50\x13\x07\x00"
        )
        writer.write(set_freq)
        await writer.drain()
        assert (await _read_reply(reader, set_freq)).command == 0xFB
        assert fake.frequency_hz == 7_135_000

        get_freq = build_civ_frame(fake.civ_addr, CONTROLLER_ADDR, 0x03)
        writer.write(get_freq)
        await writer.drain()
        freq = await _read_reply(reader, get_freq)
        assert (freq.command, freq.data) == (0x03, b"\x00\x50\x13\x07\x00")
        writer.close()
    finally:
        port = endpoint.port
        await endpoint.stop()

    # The stopped listener accepts nothing, and stop() is idempotent.
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)
    await endpoint.stop()


async def test_tcp_device_url_brackets_ipv6_literal() -> None:
    # An IPv6 bind must advertise the bracketed authority.
    endpoint = TcpEndpoint(CivSerialFake(), host="::1")
    await endpoint.start()
    try:
        assert endpoint.device_url == f"socket://[::1]:{endpoint.port}"
    finally:
        await endpoint.stop()


@pytest.mark.timeout(60)
async def test_production_open_and_link_identity_through_socket_url(
    virtual_clock: VirtualClock,
) -> None:
    _ = virtual_clock  # loop timers stay virtual; the reply wait keeps a real deadline
    fake = CivSerialFake()
    endpoint = TcpEndpoint(fake)
    await endpoint.start()
    # No open_serial_connection seam: the production open_serial_port runs
    # on the socket:// URL against the endpoint's real TCP listener.
    link = SerialCivLink(device=endpoint.device_url, baudrate=115200)
    try:
        await link.connect()
        await link.send_written(_ident(fake))
        reply = await _link_reply(link)
        assert reply is not None
        assert reply.data == fake.model_id
        # The reply proves the server side opened its fake connection.
        assert fake.open_count == 1  # one TCP client, its own fake connection
    finally:
        await link.disconnect()
        await endpoint.stop()


@pytest.mark.timeout(60)
async def test_tcp_vanish_drops_clients_and_closes_new_opens_until_reappear(
    virtual_clock: VirtualClock,
) -> None:
    fake = CivSerialFake()
    endpoint = TcpEndpoint(fake)
    await endpoint.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", endpoint.port)
        fake.usb_vanish()  # at=0: fires on the next loop tick
        # The live connection drops: EOF, never data, never a hang.
        eof_task = asyncio.ensure_future(reader.read())
        assert await _await_task(eof_task, 5.0, "the dropped client seeing EOF") == b""
        writer.close()

        # While vanished, a new client is accepted then closed at once.
        gone_reader, gone_writer = await asyncio.open_connection(
            "127.0.0.1", endpoint.port
        )
        gone_eof_task = asyncio.ensure_future(gone_reader.read())
        assert (
            await _await_task(gone_eof_task, 5.0, "the refused client seeing EOF")
            == b""
        )
        gone_writer.close()

        fake.usb_reappear(after=0.05)
        # The reappear is a loop timer: drive it on the virtual clock, then
        # observe the real consequence (the flag flip).
        await virtual_clock.elapse(0.1)
        await await_until(
            lambda: not fake._vanished, timeout=5.0, description="the reappear landing"
        )
        reader2, writer2 = await asyncio.open_connection("127.0.0.1", endpoint.port)
        ident = _ident(fake)
        writer2.write(ident)
        await writer2.drain()
        assert (await _read_reply(reader2, ident)).data == fake.model_id
        writer2.close()
    finally:
        await endpoint.stop()


@pytest.mark.timeout(60)
async def test_tcp_stop_admits_no_handler_queued_before_shutdown(
    virtual_clock: VirtualClock,
) -> None:
    _ = virtual_clock  # virtual loop; the event waits below keep real deadlines
    # A handler accepted before stop() but first run after it began must
    # end clean: EOF, no registered client, no leftover TcpEndpoint task.
    # The queued state is held by an event, not left to scheduling: a
    # client's connect returns at the server's SYN-ACK, before the server
    # has accepted (a slow loopback such as WSL2 mirrored delivers the final
    # ACK later), so "stop right after the connect" was not that case.
    endpoint = TcpEndpoint(CivSerialFake())
    accepted = asyncio.Event()
    handlers: list[asyncio.Task] = []
    handle_client = endpoint._handle_client

    async def queued_until_stop(reader, writer) -> None:
        handlers.append(asyncio.current_task())
        accepted.set()  # asyncio accepted and attached the socket
        await await_until(
            lambda: endpoint._stopping,
            timeout=5.0,
            description="the endpoint entering stopping",
        )
        await handle_client(reader, writer)

    endpoint._handle_client = queued_until_stop  # type: ignore[method-assign]
    await endpoint.start()
    reader, _writer = await asyncio.open_connection("127.0.0.1", endpoint.port)
    accepted_task = asyncio.ensure_future(accepted.wait())
    await _await_task(accepted_task, 5.0, "the server accepting the client")
    stop_task = asyncio.ensure_future(endpoint.stop())
    await _await_task(stop_task, 5.0, "the endpoint stopping")
    stop_eof_task = asyncio.ensure_future(reader.read())
    assert (
        await _await_task(stop_eof_task, 3.0, "the stopped endpoint closing") == b""
    )  # EOF, no hang
    assert endpoint._clients == {}
    assert [task.done() for task in handlers] == [True]
    assert not any(
        "TcpEndpoint" in getattr(t.get_coro(), "__qualname__", "")
        for t in asyncio.all_tasks()
    )


@pytest.mark.skipif(sys.platform == "win32", reason="no os.openpty on Windows")
@pytest.mark.timeout(60)
async def test_pty_start_is_transactional_while_fake_vanished(
    virtual_clock: VirtualClock,
) -> None:
    _ = virtual_clock  # vanish/reappear land on loop turns; frame waits keep real deadlines
    fake = CivSerialFake()
    endpoint = PtyEndpoint(fake)
    fake.usb_vanish()
    await await_until(
        lambda: fake._vanished, timeout=5.0, description="the vanish landing"
    )  # the vanish must land before start()
    with pytest.raises(OSError):
        await endpoint.start()
    with pytest.raises(RuntimeError):
        _ = endpoint.device  # nothing published: no path, fd or reader
    fake.usb_reappear()
    await await_until(
        lambda: not fake._vanished, timeout=5.0, description="the reappear landing"
    )
    await endpoint.start()
    await _pty_ident_reply(fake, endpoint.device)
    await endpoint.stop()
    assert fake.open_count == 1  # the failed start never opened the fake


@pytest.mark.skipif(sys.platform == "win32", reason="no os.openpty on Windows")
async def test_pty_openpty_failure_never_masks_or_leaks(monkeypatch) -> None:
    fake = CivSerialFake()
    endpoint = PtyEndpoint(fake)
    opened: list = []
    real_open = fake.open_serial_connection

    async def _record():
        pair = await real_open()
        opened.append(pair[1])
        return pair

    def _emfile():
        raise OSError(errno.EMFILE, "descriptor table full")

    monkeypatch.setattr(fake, "open_serial_connection", _record)
    monkeypatch.setattr(os, "openpty", _emfile)
    with pytest.raises(OSError) as exc:
        await endpoint.start()
    assert exc.value.errno == errno.EMFILE
    assert opened[0].closed  # the connection start() opened was closed
    with pytest.raises(RuntimeError):
        _ = endpoint.device  # nothing was published
    monkeypatch.undo()
    await endpoint.start()
    await _pty_ident_reply(fake, endpoint.device)
    await endpoint.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="no os.openpty on Windows")
@pytest.mark.parametrize("platform_name", ["linux", "darwin", "win32", "freebsd14"])
async def test_pty_guard_platform_matrix(monkeypatch, platform_name: str) -> None:
    monkeypatch.setattr(sys, "platform", platform_name)
    endpoint = PtyEndpoint(CivSerialFake())
    if platform_name in ("darwin", "linux"):
        await endpoint.start()  # the only two platforms that may start
        await endpoint.stop()
        return
    with pytest.raises(NotImplementedError):
        await endpoint.start()


@pytest.mark.skipif(sys.platform == "win32", reason="no os.openpty on Windows")
@pytest.mark.timeout(60)
async def test_pty_identity_and_reappear_through_pyserial(
    virtual_clock: VirtualClock,
) -> None:
    fake = CivSerialFake()
    endpoint = PtyEndpoint(fake)
    await endpoint.start()
    try:
        await _pty_ident_reply(fake, endpoint.device)
        opens = fake.open_count
        fake.usb_vanish()
        await await_until(
            lambda: fake._vanished, timeout=5.0, description="the vanish landing"
        )
        fake.usb_reappear(after=0.05)
        # The reappear is a loop timer: drive it on the virtual clock, then
        # observe the real consequence (the flag flip).
        await virtual_clock.elapse(0.1)
        await await_until(
            lambda: not fake._vanished,
            timeout=5.0,
            description="the reappear landing",
        )
        await _pty_ident_reply(fake, endpoint.device)
        assert fake.open_count == opens + 1
    finally:
        await endpoint.stop()
    with pytest.raises(RuntimeError):
        _ = endpoint.device
