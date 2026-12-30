"""Real byte-stream endpoints for ``CivSerialFake``: TCP and PTY (MOR-3594).

:class:`TcpEndpoint` serves pyserial's ``socket://`` URL with one fake connection per accepted
client; :class:`PtyEndpoint` exposes a pseudo-terminal slave path (macOS/Linux). Only the fake's
public surface is used (``open_serial_connection()``, ``usb_vanish``/``usb_reappear``,
``silence``): a vanished fake raises ``OSError(ENODEV)`` from opens and fails live reads/writes.
The TCP endpoint maps a vanish to the wire the way an unplugged device behaves: its listener
closes, so a new open is refused by the kernel instead of being accepted and dropped, and the
same port listens again on ``usb_reappear`` (on Linux it stays bound meanwhile, see
:func:`hold_port`); live clients still drop. The PTY drops only the fake
connection, keeping the slave node for the process's lifetime (a node disappear would renumber
the path, like a USB replug).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from rigplane_testkit.serial.civ_serial import CivSerialFake

_CHUNK = 4096  # read size for both pump directions
_RESUME_MAX_ATTEMPTS = 100
_RESUME_RETRY_DELAY_S = 0.05


def pty_supported() -> bool:
    """Whether this platform can host :class:`PtyEndpoint` (macOS/Linux)."""
    return sys.platform == "darwin" or sys.platform.startswith("linux")


def hold_port(host: str, port: int) -> socket.socket | None:
    """Keep a listener's port number while nothing listens on it.

    A "vanished" device refuses new opens, yet its client keeps dialling the
    same number. A number left free can be handed to any other listener on the
    machine, and the client then connects to that stranger. A socket that is
    bound but not listening refuses opens and keeps the number;
    ``asyncio.start_server(sock=...)`` can listen on it again.

    Linux only: macOS leaves an open of such a socket unanswered instead of
    refusing it. Returns ``None`` there, and when the number is already taken.
    """
    if not sys.platform.startswith("linux"):
        return None
    holder = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    try:
        holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        holder.bind((host, port))
    except OSError:
        holder.close()
        return None
    return holder


class TcpEndpoint:
    """Serve a :class:`CivSerialFake` on a real TCP listener."""

    def __init__(self, fake: CivSerialFake, host: str = "127.0.0.1", port: int = 0):
        self._fake = fake
        self._host = host
        self._port = port
        self._server: asyncio.Server | None = None
        self._clients: dict[asyncio.Task[None], asyncio.StreamWriter] = {}
        self._stopping = False
        self._started = False
        self._bound_port: int | None = None
        self._held: socket.socket | None = None
        self._usb_present = True
        self._presence_task: asyncio.Task[None] | None = None
        add_listener = getattr(fake, "add_usb_presence_listener", None)
        if callable(add_listener):
            add_listener(self._on_usb_presence)

    async def start(self) -> None:
        """Bind the listener (idempotent)."""
        if self._started:
            return
        self._stopping = False
        self._server = await asyncio.start_server(
            self._handle_client, self._host, self._port
        )
        self._started = True
        if self._server.sockets:
            self._bound_port = int(self._server.sockets[0].getsockname()[1])
        if not self._usb_present:
            await self._close_listener()

    @property
    def port(self) -> int:
        """The bound TCP port (the paused listener's port while vanished)."""
        if self._server is not None and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        if self._started and self._bound_port is not None:
            return self._bound_port
        return 0

    @property
    def device_url(self) -> str:
        """The pyserial ``socket://`` URL (``start()`` must have run)."""
        if not self._started:
            raise RuntimeError("TcpEndpoint.start() must have run")
        # Bracket an IPv6 literal, or the colons read as port delimiters.
        host = f"[{self._host}]" if ":" in self._host else self._host
        return f"socket://{host}:{self.port}"

    def _on_usb_presence(self, present: bool) -> None:
        """The fake's USB went or returned: pause/resume the listener."""
        self._usb_present = present
        if not present:
            # Close the listening socket now, not after an await: a new open
            # must meet no acceptor, like a port whose device was unplugged.
            server, self._server = self._server, None
            if server is not None:
                server.close()
                self._hold_port()
                self._schedule_presence(self._await_closed(server))
            return
        self._schedule_presence(self._resume_listener())

    def _hold_port(self) -> None:
        """Keep the port number for the next ``usb_reappear``."""
        if self._held is None and self._bound_port is not None:
            self._held = hold_port(self._host, self._bound_port)

    def _release_port(self) -> None:
        held, self._held = self._held, None
        if held is not None:
            held.close()

    def _schedule_presence(self, coro: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return
        previous = self._presence_task

        async def run() -> None:
            if previous is not None and previous is not asyncio.current_task():
                await asyncio.gather(previous, return_exceptions=True)
            await coro

        self._presence_task = loop.create_task(run())

    @staticmethod
    async def _await_closed(server: asyncio.Server) -> None:
        await server.wait_closed()

    async def _close_listener(self) -> None:
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        self._hold_port()
        await server.wait_closed()

    async def _resume_listener(self) -> None:
        last_error: OSError | None = None
        for _attempt in range(_RESUME_MAX_ATTEMPTS):
            if (
                self._server is not None
                or not self._usb_present
                or not self._started
                or self._stopping
                or self._bound_port is None
            ):
                return
            held, self._held = self._held, None
            try:
                if held is not None:
                    server = await asyncio.start_server(self._handle_client, sock=held)
                else:
                    server = await asyncio.start_server(
                        self._handle_client, self._host, self._bound_port
                    )
            except OSError as exc:
                if held is not None:
                    held.close()
                last_error = exc
                await asyncio.sleep(
                    _RESUME_RETRY_DELAY_S
                )  # the old listener is still closing
                continue
            # A vanish (or a stop) can arrive while start_server is awaited:
            # the listener it just bound must not survive that state.
            if not self._usb_present or not self._started or self._stopping:
                server.close()
                if self._started and not self._stopping:
                    self._hold_port()
                await server.wait_closed()
                return
            self._server = server
            return
        if (
            self._server is None
            and self._usb_present
            and self._started
            and not self._stopping
            and self._bound_port is not None
        ):
            raise RuntimeError(
                f"TcpEndpoint could not resume listening on "
                f"{self._host}:{self._bound_port} after "
                f"{_RESUME_MAX_ATTEMPTS} attempts"
            ) from last_error

    async def stop(self) -> None:
        """Close every client and the listener (idempotent)."""
        self._stopping = True  # first: handlers admitted later close themselves
        self._started = False
        presence, self._presence_task = self._presence_task, None
        if presence is not None and presence is not asyncio.current_task():
            await asyncio.gather(presence, return_exceptions=True)
        server, self._server = self._server, None
        self._release_port()
        clients, self._clients = self._clients, {}
        for writer in clients.values():
            writer.close()
        for task in clients:
            task.cancel()
        if server is not None:
            server.close()
            await server.wait_closed()
        if clients:
            await asyncio.gather(*clients, return_exceptions=True)

    async def _handle_client(
        self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._clients[task] = client_writer  # register before any yield
        fake_writer: Any = None
        try:
            if self._stopping:
                return  # admitted mid-shutdown: close with no answer
            try:
                fake_reader, fake_writer = await self._fake.open_serial_connection()
            except OSError:
                return  # vanished: the fresh socket closes with no answer
            loop = asyncio.get_running_loop()
            to_fake = loop.create_task(self._pump(client_reader, fake_writer))
            to_client = loop.create_task(self._pump(fake_reader, client_writer))
            try:
                # Either side ending (client EOF, vanish error) ends both.
                await asyncio.wait(
                    {to_fake, to_client}, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                for pump in (to_fake, to_client):
                    pump.cancel()
                await asyncio.gather(to_fake, to_client, return_exceptions=True)
        finally:
            self._clients.pop(task, None)
            client_writer.close()
            with contextlib.suppress(Exception):
                await client_writer.wait_closed()
            if fake_writer is not None:
                fake_writer.close()

    async def _pump(self, reader: Any, writer: Any) -> None:
        """Pump bytes one way between a client socket and the fake wire."""
        try:
            while True:
                data = await reader.read(_CHUNK)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except (OSError, ConnectionError):
            pass  # usb_vanish (ENODEV) or a gone peer
        finally:
            writer.close()


class PtyEndpoint:
    """Serve a :class:`CivSerialFake` on a pseudo-terminal slave path.

    One fake connection serves the endpoint's lifetime: ``usb_vanish``
    closes it, and the first bytes after ``usb_reappear`` open a fresh
    one. macOS/Linux only; :meth:`start` raises
    :class:`NotImplementedError` elsewhere.
    """

    def __init__(self, fake: CivSerialFake) -> None:
        self._fake = fake
        self._master: int | None = None
        self._slave: int | None = None
        self._path: str | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: Any = None
        self._pump: asyncio.Task[None] | None = None
        self._reopen: asyncio.Task[None] | None = None
        self._inbox = bytearray()  # bytes seen while no connection is live

    @property
    def device(self) -> str:
        """The slave path (``start()`` must have run)."""
        if self._path is None:
            raise RuntimeError("PtyEndpoint.start() must have run")
        return self._path

    async def start(self) -> None:
        """Open the pty pair and the lifetime fake connection (idempotent)."""
        if self._master is not None:
            return
        if not pty_supported():
            raise NotImplementedError(
                "PTY serial simulation is available on macOS and Linux only; "
                "use TcpEndpoint (socket://) instead"
            )
        import tty

        # Transactional: open the fake first, publish only after all steps
        # succeed, so a failure leaves nothing behind.
        reader, writer = await self._fake.open_serial_connection()
        loop = asyncio.get_running_loop()
        master: int | None = None
        slave: int | None = None
        reader_added = False
        complete = False
        try:
            master, slave = os.openpty()
            tty.setraw(slave)
            os.set_blocking(master, False)
            path = os.ttyname(slave)
            loop.add_reader(master, self._on_master_readable)
            reader_added = True
            complete = True
        finally:
            if not complete:  # roll back only what exists, never masking
                with contextlib.suppress(Exception):
                    if reader_added:
                        loop.remove_reader(master)
                    for fd in (master, slave):
                        if fd is not None:
                            os.close(fd)
                with contextlib.suppress(Exception):
                    writer.close()
        self._master, self._slave = master, slave
        self._path = path
        self._reader, self._writer = reader, writer
        self._pump = loop.create_task(self._pump_fake_to_master())

    async def stop(self) -> None:
        """Close the pty pair and the fake connection (idempotent)."""
        master, self._master = self._master, None
        slave, self._slave = self._slave, None
        self._path = None
        if master is None:
            return
        loop = asyncio.get_running_loop()
        loop.remove_reader(master)
        pending = [task for task in (self._pump, self._reopen) if task is not None]
        for task in pending:
            task.cancel()
        self._pump = None
        self._reopen = None
        self._drop_fake_connection()
        self._inbox.clear()
        for fd in (master, slave):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
        for task in pending:
            with contextlib.suppress(asyncio.CancelledError, OSError):
                await task

    def _on_master_readable(self) -> None:
        """App bytes arrived on the master (loop reader callback)."""
        master = self._master
        if master is None:
            return
        try:
            data = os.read(master, _CHUNK)
        except OSError:
            return  # spurious wakeup or a pty hiccup; keep the endpoint up
        if not data:
            return
        writer = self._writer
        if writer is None:
            # No live connection: reopen for these bytes; while still
            # gone they die with the device.
            self._inbox += data
            if self._reopen is None:
                self._reopen = asyncio.get_running_loop().create_task(
                    self._reopen_and_feed()
                )
            return
        try:
            writer.write(data)
        except OSError:
            self._drop_fake_connection()  # vanish landed between reads

    async def _reopen_and_feed(self) -> None:
        try:
            reader, writer = await self._fake.open_serial_connection()
        except OSError:
            self._inbox.clear()  # still vanished: nothing answers
            return
        finally:
            self._reopen = None
        self._reader, self._writer = reader, writer
        self._pump = asyncio.get_running_loop().create_task(self._pump_fake_to_master())
        data = bytes(self._inbox)
        self._inbox.clear()
        try:
            writer.write(data)
        except OSError:
            self._drop_fake_connection()

    def _drop_fake_connection(self) -> None:
        self._reader = None
        writer, self._writer = self._writer, None
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()

    async def _pump_fake_to_master(self) -> None:
        """Fake replies to the master fd (non-blocking, tiny CI-V frames)."""
        reader = self._reader
        assert reader is not None
        try:
            while True:
                data = await reader.read(_CHUNK)
                if not data:
                    break
                master = self._master
                if master is not None:
                    try:
                        os.write(master, data)
                    except OSError:
                        pass  # an undrained pty drops bytes, like a full device
        except OSError:
            pass  # usb_vanish failed the reads; the reopen path takes over
        finally:
            if self._pump is asyncio.current_task():
                self._pump = None
                self._drop_fake_connection()


__all__ = ["PtyEndpoint", "TcpEndpoint", "pty_supported"]
