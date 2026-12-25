"""Unit tests for production SerialCivLink framing and guardrails."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from rigplane.backends.icom7610.drivers.serial_civ_link import (
    SerialCivLink,
    SerialFrameCodec,
    SerialFrameOverflowError,
    SerialFrameTimeoutError,
)
from rigplane.backends.icom7610.drivers import serial_civ_link as serial_link_module
from rigplane.backends.icom7610 import Icom7610SerialRadio
from rigplane.commands import parse_civ_frame
from rigplane.exceptions import CommandError
from rigplane.testing.timing import VirtualClock, await_until

_ON = b"\x98\xe0\x1c\x00\x01"
_OFF = b"\x98\xe0\x1c\x00\x00"
_QUERY = b"\x98\xe0\x03"


class _FakeReader:
    def __init__(self) -> None:
        self._chunks: asyncio.Queue[bytes | BaseException] = asyncio.Queue()

    async def read(self, _n: int) -> bytes:
        item = await self._chunks.get()
        if isinstance(item, BaseException):
            raise item
        return item

    def push(self, chunk: bytes) -> None:
        self._chunks.put_nowait(chunk)

    def push_error(self, exc: BaseException) -> None:
        self._chunks.put_nowait(exc)


class _FakeWriter:
    def __init__(
        self,
        *,
        drain_gate: asyncio.Event | None = None,
        write_error: OSError | None = None,
        drain_error: OSError | RuntimeError | None = None,
        resist_cancel: bool = False,
        close_gate: asyncio.Event | None = None,
        close_error: OSError | None = None,
    ) -> None:
        self.writes: list[bytes] = []
        self.closed = False
        self._drain_gate = drain_gate
        self._write_error = write_error
        self._drain_error = drain_error
        self._resist_cancel = resist_cancel
        self._close_gate = close_gate
        self._close_error = close_error
        self.write_started = asyncio.Event()
        self.drain_started = asyncio.Event()
        self.close_called = asyncio.Event()
        self.cancel_resisted = asyncio.Event()
        self.wait_closed_started = asyncio.Event()

    def write(self, data: bytes) -> None:
        self.write_started.set()
        if self.closed:
            raise ConnectionError("write on closed serial writer")
        if self._write_error is not None:
            raise self._write_error
        self.writes.append(bytes(data))

    async def drain(self) -> None:
        self.drain_started.set()
        if self._drain_gate is not None:
            try:
                await self._drain_gate.wait()
            except asyncio.CancelledError:
                if not self._resist_cancel:
                    raise
                self.cancel_resisted.set()
                await self._drain_gate.wait()
        if self._drain_error is not None:
            raise self._drain_error

    def close(self) -> None:
        self.close_called.set()
        if self._close_error is not None:
            raise self._close_error
        self.closed = True

    async def wait_closed(self) -> None:
        self.wait_closed_started.set()
        if self._close_gate is not None:
            await self._close_gate.wait()


async def _make_link(
    *,
    codec: SerialFrameCodec | None = None,
    queue_size: int = 8,
    reader: _FakeReader | None = None,
    writer: _FakeWriter | None = None,
) -> tuple[SerialCivLink, _FakeReader, _FakeWriter]:
    fake_reader = reader or _FakeReader()
    fake_writer = writer or _FakeWriter()

    async def _open() -> tuple[_FakeReader, _FakeWriter]:
        return fake_reader, fake_writer

    link = SerialCivLink(
        device="/dev/tty.usbmodem-IC7610",
        baudrate=19200,
        codec=codec,
        max_write_queue=queue_size,
        open_serial_connection=_open,
    )
    connecting = asyncio.create_task(link.connect())
    try:
        await await_until(connecting.done, description="fake serial link connects")
        await connecting
    finally:
        connecting.cancel()
    return link, fake_reader, fake_writer


def _wire(payload: bytes) -> bytes:
    return b"\xfe\xfe" + payload + b"\xfd"


async def _cleanup_writes(
    link: SerialCivLink,
    tasks: list[asyncio.Task],
    *writers: _FakeWriter,
    old_worker: asyncio.Task[None] | None = None,
) -> None:
    for writer in writers:
        if writer._drain_gate is not None:
            writer._drain_gate.set()
        if writer._close_gate is not None:
            writer._close_gate.set()
    # Release controlled drains before cancellation, including the fake which
    # deliberately resists cancellation. This helper is cleanup only.
    for task in tasks:
        if not task.done():
            task.cancel()
    try:
        await await_until(
            lambda: all(task.done() for task in tasks),
            description="released serial write tasks settle",
        )
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        try:
            if old_worker is not None and old_worker is not link._writer_task:
                old_worker.cancel()
                await await_until(
                    old_worker.done, description="retired serial writer stops"
                )
                await asyncio.gather(old_worker, return_exceptions=True)
        finally:
            stopping = asyncio.create_task(link.disconnect())
            try:
                await await_until(
                    stopping.done, description="serial link cleanup completes"
                )
                await stopping
            finally:
                stopping.cancel()


def _install_replacement(link: SerialCivLink, writer: _FakeWriter) -> None:
    # Controlled transport-identity replacement, without any authority callback.
    link._reader = _FakeReader()
    link._writer = writer
    link._write_queue = asyncio.Queue(maxsize=link._max_write_queue)
    link._connected = True
    link._healthy = True
    link._writer_task = asyncio.create_task(link._writer_loop())


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_send_written_waits_for_drain_and_preserves_raw_enqueue(
    virtual_clock: VirtualClock,
) -> None:
    gate = asyncio.Event()
    link, _, writer = await _make_link(writer=_FakeWriter(drain_gate=gate))
    tasks: list[asyncio.Task[None]] = []
    try:
        written = asyncio.create_task(link.send_written(_ON))
        tasks.append(written)
        await await_until(
            lambda: writer.drain_started.is_set(),
            description="writer takes the keyed write",
        )
        await link.send(_QUERY)
        assert writer.writes == [_wire(_ON)]
        assert not written.done(), "send_written completed before drain"
        gate.set()
        await await_until(
            lambda: written.done(), description="drain releases the keyed write"
        )
        await written
        off = asyncio.create_task(link.send_written(_OFF))
        tasks.append(off)
        await await_until(
            lambda: off.done(), description="fresh session drains the new write"
        )
        await off
        assert writer.writes == [_wire(_ON), _wire(_QUERY), _wire(_OFF)]
    finally:
        await _cleanup_writes(link, tasks, writer)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("guard_failure", ["false", "raises"])
async def test_send_written_rechecks_guard_at_writer(
    virtual_clock: VirtualClock, guard_failure: str
) -> None:
    gate = asyncio.Event()
    link, _, writer = await _make_link(writer=_FakeWriter(drain_gate=gate))
    current = True
    failure = RuntimeError("guard failed at final write")
    tasks: list[asyncio.Task[None]] = []

    def is_current() -> bool:
        if not current and guard_failure == "raises":
            raise failure
        return current

    try:
        await link.send(_QUERY)
        await await_until(
            lambda: writer.drain_started.is_set(),
            description="writer takes the blocking write",
        )
        pending = asyncio.create_task(link.send_written(_ON, is_current=is_current))
        tasks.append(pending)
        await asyncio.sleep(0)
        assert not pending.done()
        current = False
        gate.set()
        await await_until(
            lambda: pending.done(), description="retired guard fails the parked send"
        )
        result = await asyncio.gather(pending, return_exceptions=True)
        assert writer.writes == [_wire(_QUERY)], "stale ON reached serial writer"
        if guard_failure == "raises":
            assert result[0] is failure
        else:
            assert isinstance(result[0], CommandError)
        assert not writer.closed
        assert link.ready
        off = asyncio.create_task(link.send_written(_OFF))
        tasks.append(off)
        await await_until(
            lambda: off.done(), description="fresh session drains the new write"
        )
        await off
        assert writer.writes == [_wire(_QUERY), _wire(_OFF)]
    finally:
        await _cleanup_writes(link, tasks, writer)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("replacement", ["queue", "writer", "both"])
async def test_send_written_captures_session_before_backpressure(
    virtual_clock: VirtualClock,
    replacement: str,
) -> None:
    gate = asyncio.Event()
    link, _, writer = await _make_link(
        queue_size=1, writer=_FakeWriter(drain_gate=gate)
    )
    newer = _FakeWriter()
    tasks: list[asyncio.Task[None]] = []
    try:
        await link.send(_QUERY)
        await await_until(
            lambda: writer.drain_started.is_set(),
            description="writer takes the blocking write",
        )
        await link.send(_QUERY)
        pending = asyncio.create_task(link.send_written(_ON, is_current=lambda: True))
        tasks.append(pending)
        await asyncio.sleep(0)
        assert not pending.done()
        if replacement in {"queue", "both"}:
            link._write_queue = asyncio.Queue(maxsize=1)
        if replacement in {"writer", "both"}:
            link._writer = newer
        await await_until(
            lambda: pending.done(),
            description="replaced session fails the parked send",
        )
        result = await asyncio.gather(pending, return_exceptions=True)
        assert writer.writes == [_wire(_QUERY)]
        assert newer.writes == [], "old queued ON crossed serial session identity"
        assert isinstance(result[0], ConnectionError)
        assert not newer.closed
        assert link.connected
    finally:
        await _cleanup_writes(link, tasks, writer, newer)
        writer.close()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_admitted_write_rechecks_writer_identity_before_write(
    virtual_clock: VirtualClock,
) -> None:
    gate = asyncio.Event()
    link, _, writer = await _make_link(
        queue_size=1, writer=_FakeWriter(drain_gate=gate)
    )
    newer = _FakeWriter()
    tasks: list[asyncio.Task[None]] = []
    try:
        await link.send(_QUERY)
        await await_until(
            lambda: writer.drain_started.is_set(),
            description="writer takes the blocking write",
        )
        pending = asyncio.create_task(link.send_written(_ON, is_current=lambda: True))
        tasks.append(pending)
        await asyncio.sleep(0)
        assert link._write_queue.qsize() == 1
        assert not pending.done()
        link._writer = newer
        gate.set()
        await await_until(
            lambda: pending.done(),
            description="replaced writer fails the admitted send",
        )
        result = await asyncio.gather(pending, return_exceptions=True)
        assert writer.writes == [_wire(_QUERY)], "admitted ON used retired writer"
        assert newer.writes == [], "admitted ON crossed writer identity"
        assert isinstance(result[0], ConnectionError)
        assert not newer.closed
        assert link._writer is newer
    finally:
        await _cleanup_writes(link, tasks, writer, newer)
        writer.close()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("waiting_for_space", [False, True])
async def test_cancelled_queued_write_keeps_active_neighbor_and_successor(
    virtual_clock: VirtualClock,
    waiting_for_space: bool,
) -> None:
    gate = asyncio.Event()
    link, _, writer = await _make_link(
        queue_size=1, writer=_FakeWriter(drain_gate=gate)
    )
    tasks: list[asyncio.Task[None]] = []
    try:
        await link.send(_QUERY)
        await await_until(
            lambda: writer.drain_started.is_set(),
            description="writer takes the blocking write",
        )
        if waiting_for_space:
            await link.send(_QUERY)
        pending = asyncio.create_task(link.send_written(_ON))
        tasks.append(pending)
        await asyncio.sleep(0)
        assert not pending.done()
        pending.cancel()
        await await_until(pending.done, description="queued send cancellation settles")
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not writer.closed, "queued cancellation retired active neighbor"
        assert link.ready
        gate.set()
        off = asyncio.create_task(link.send_written(_OFF))
        tasks.append(off)
        await await_until(
            lambda: off.done(), description="fresh session drains the new write"
        )
        await off
        queries = [_wire(_QUERY)] * (2 if waiting_for_space else 1)
        assert writer.writes == [*queries, _wire(_OFF)]
    finally:
        await _cleanup_writes(link, tasks, writer)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_active_write_cancellation_closes_captured_not_replacement(
    virtual_clock: VirtualClock,
) -> None:
    gate = asyncio.Event()
    link, _, writer = await _make_link(writer=_FakeWriter(drain_gate=gate))
    newer = _FakeWriter()
    old_worker = link._writer_task
    tasks: list[asyncio.Task[None]] = []
    try:
        pending = asyncio.create_task(link.send_written(_ON))
        tasks.append(pending)
        await await_until(
            lambda: writer.drain_started.is_set(),
            description="writer takes the keyed write",
        )
        _install_replacement(link, newer)
        pending.cancel()
        await await_until(lambda: pending.done(), description="cancelled send settles")
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert writer.closed, "active cancellation left captured writer open"
        assert not newer.closed, "old cancellation closed replacement writer"
        assert link._writer is newer
        assert link.ready
        off = asyncio.create_task(link.send_written(_OFF))
        tasks.append(off)
        await await_until(
            lambda: off.done(), description="fresh session drains the new write"
        )
        await off
        assert writer.writes == [_wire(_ON)]
        assert newer.writes == [_wire(_OFF)]
    finally:
        await _cleanup_writes(link, tasks, writer, newer, old_worker=old_worker)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_replacement_off_follows_last_possible_old_session_on(
    virtual_clock: VirtualClock,
) -> None:
    gate = asyncio.Event()
    writer = _FakeWriter(drain_gate=gate, resist_cancel=True)
    link, _, _ = await _make_link(writer=writer)
    newer = _FakeWriter()
    old_worker = link._writer_task
    tasks: list[asyncio.Task[None]] = []
    try:
        pending = asyncio.create_task(link.send_written(_ON))
        tasks.append(pending)
        await await_until(
            lambda: writer.drain_started.is_set(),
            description="writer takes the keyed write",
        )
        await link.send(_ON)
        pending.cancel()
        await await_until(
            lambda: writer.close_called.is_set(),
            description="cancelled drain retires the captured writer",
        )
        _install_replacement(link, newer)
        off = asyncio.create_task(link.send_written(_OFF))
        tasks.append(off)
        await await_until(
            lambda: off.done(), description="replacement drains the OFF write"
        )
        await off
        assert writer.closed
        assert writer.writes == [_wire(_ON)]
        assert newer.writes == [_wire(_OFF)]
        gate.set()
        await await_until(lambda: pending.done(), description="cancelled send settles")
        with pytest.raises(asyncio.CancelledError):
            await pending
        # A further completed write puts the assertion after the released old
        # drain as well as after the replacement's receive command.
        query = asyncio.create_task(link.send_written(_QUERY))
        tasks.append(query)
        await await_until(
            lambda: query.done(), description="replacement drains the QUERY write"
        )
        await query
        assert writer.writes == [_wire(_ON)], "old queued ON escaped after new OFF"
        assert newer.writes == [_wire(_OFF), _wire(_QUERY)]
        assert not newer.closed
        assert link.ready
    finally:
        await _cleanup_writes(link, tasks, writer, newer, old_worker=old_worker)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("failure_type", [OSError, RuntimeError])
async def test_retired_worker_exits_after_cancel_resistant_drain_error(
    virtual_clock: VirtualClock,
    failure_type: type[Exception],
) -> None:
    gate = asyncio.Event()
    writer = _FakeWriter(
        drain_gate=gate,
        drain_error=failure_type("late retired drain error"),
        resist_cancel=True,
    )
    link, _, _ = await _make_link(writer=writer)
    old_worker = link._writer_task
    assert old_worker is not None
    newer = _FakeWriter()
    pending = asyncio.create_task(link.send_written(_ON))
    tasks = [pending]
    try:
        await writer.drain_started.wait()
        pending.cancel()
        await writer.cancel_resisted.wait()
        _install_replacement(link, newer)
        gate.set()
        await asyncio.gather(pending, old_worker, return_exceptions=True)
        assert pending.cancelled()
        assert writer.closed
        assert writer.writes == [_wire(_ON)]
        assert not newer.closed
        assert link.ready
        off = asyncio.create_task(link.send_written(_OFF))
        tasks.append(off)
        await off
        assert newer.writes == [_wire(_OFF)]
    finally:
        await _cleanup_writes(link, tasks, writer, newer, old_worker=old_worker)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_idle_disconnect_joins_worker_before_raising_close_error(
    virtual_clock: VirtualClock,
) -> None:
    close_gate = asyncio.Event()
    failure = OSError("serial close failed")
    writer = _FakeWriter(close_gate=close_gate, close_error=failure)
    link, _, _ = await _make_link(writer=writer)
    old_worker = link._writer_task
    assert old_worker is not None
    await virtual_clock.elapse(0)
    assert not old_worker.done()
    stopping = asyncio.create_task(link.disconnect())
    try:
        await await_until(
            lambda: writer.close_called.is_set(),
            description="disconnect closes the idle writer",
        )
        await virtual_clock.elapse(0.05)
        assert not stopping.done(), "close error escaped before idle writer retirement"
        await await_until(
            lambda: writer.wait_closed_started.is_set(),
            description="retirement reaches wait_closed",
        )
        assert old_worker.done()
        assert not stopping.done()
        assert not link.ready
        assert writer.writes == []
        close_gate.set()
        await await_until(
            lambda: stopping.done(), description="disconnect surfaces the close error"
        )
        result = await asyncio.gather(stopping, return_exceptions=True)
        assert result[0] is failure
        assert old_worker.done()
    finally:
        await _cleanup_writes(link, [stopping], writer, old_worker=old_worker)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("initiator", ["disconnect", "active-cancel"])
@pytest.mark.parametrize("close_raises", [False, True])
async def test_overlapping_disconnect_joins_drain_and_wait_closed(
    virtual_clock: VirtualClock,
    initiator: str,
    close_raises: bool,
) -> None:
    gate, close_gate = asyncio.Event(), asyncio.Event()
    failure = OSError("serial close failed") if close_raises else None
    writer = _FakeWriter(
        drain_gate=gate, resist_cancel=True, close_gate=close_gate, close_error=failure
    )
    link, _, _ = await _make_link(writer=writer)
    old_worker = link._writer_task
    assert old_worker is not None
    newer = _FakeWriter()
    pending = asyncio.create_task(link.send_written(_ON))
    tasks = [pending]
    try:
        await await_until(
            lambda: writer.drain_started.is_set(),
            description="writer takes the keyed write",
        )
        if initiator == "disconnect":
            first = asyncio.create_task(link.disconnect())
            tasks.append(first)
        else:
            pending.cancel()
            first = pending
        await await_until(
            lambda: writer.close_called.is_set(),
            description="retirement closes the captured writer",
        )
        second = asyncio.create_task(link.disconnect())
        tasks.append(second)
        await virtual_clock.elapse(0.05)
        assert not (first.done() or second.done()), (
            "overlapping disconnect skipped active drain retirement"
        )
        assert not old_worker.done()
        await await_until(
            lambda: writer.cancel_resisted.is_set(),
            description="drain resists the cancellation",
        )
        assert link._retirement is not None
        cleanup = link._retirement[1]
        assert not cleanup.done()
        _install_replacement(link, newer)
        gate.set()
        await await_until(
            lambda: writer.wait_closed_started.is_set(),
            description="retirement reaches wait_closed",
        )
        await virtual_clock.elapse(0.05)
        assert not (first.done() or second.done()), (
            "overlapping disconnect skipped captured wait_closed"
        )
        assert old_worker.done()
        assert not cleanup.done()
        assert not newer.closed
        assert link.ready
        close_gate.set()
        await await_until(
            lambda: all(task.done() for task in tasks),
            description="retirement callers did not settle after writer close",
        )
        results = await asyncio.gather(*tasks, return_exceptions=True)
        if initiator == "active-cancel":
            assert isinstance(results[0], asyncio.CancelledError)
        else:
            assert isinstance(results[0], ConnectionError)
            if close_raises:
                assert results[1] is failure
            else:
                assert results[1] is None
        if close_raises:
            assert results[-1] is failure
        else:
            assert results[-1] is None
        assert cleanup.done()
        assert not newer.closed
        assert link._writer is newer
        off = asyncio.create_task(link.send_written(_OFF))
        tasks.append(off)
        await await_until(off.done, description="replacement writer drains OFF")
        await off
        assert newer.writes == [_wire(_OFF)]
    finally:
        await _cleanup_writes(link, tasks, writer, newer, old_worker=old_worker)


@pytest.mark.asyncio
async def test_receive_complete_frame() -> None:
    link, reader, _ = await _make_link()
    try:
        reader.push(b"\xfe\xfe\x98\xe0\x03\xfd")
        assert await link.receive(timeout=0.05) == b"\xfe\xfe\x98\xe0\x03\xfd"
    finally:
        await link.disconnect()


@pytest.mark.asyncio
async def test_receive_split_frame_across_chunks() -> None:
    link, reader, _ = await _make_link()
    try:
        reader.push(b"\xfe\xfe\x98")
        reader.push(b"\xe0\x03")
        reader.push(b"\xfd")
        assert await link.receive(timeout=0.05) == b"\xfe\xfe\x98\xe0\x03\xfd"
    finally:
        await link.disconnect()


@pytest.mark.asyncio
async def test_receive_multiple_frames_in_single_chunk() -> None:
    link, reader, _ = await _make_link()
    try:
        reader.push(b"\xfe\xfe\x98\xe0\x03\xfd\xfe\xfe\x98\xe0\x04\xfd")
        assert await link.receive(timeout=0.05) == b"\xfe\xfe\x98\xe0\x03\xfd"
        assert await link.receive(timeout=0.05) == b"\xfe\xfe\x98\xe0\x04\xfd"
    finally:
        await link.disconnect()


@pytest.mark.asyncio
async def test_receive_ignores_garbage_before_sof() -> None:
    link, reader, _ = await _make_link()
    try:
        reader.push(b"garbage\x00\x01\xfe\xfe\x98\xe0\x03\xfd")
        assert await link.receive(timeout=0.05) == b"\xfe\xfe\x98\xe0\x03\xfd"
    finally:
        await link.disconnect()


@pytest.mark.asyncio
async def test_receive_recovers_from_malformed_partial_then_valid_frame() -> None:
    link, reader, _ = await _make_link()
    try:
        reader.push(b"\xfe\xfe\x98\xe0\x03\xfe\xfe\x98\xe0\x04\xfd")
        assert await link.receive(timeout=0.05) == b"\xfe\xfe\x98\xe0\x04\xfd"
    finally:
        await link.disconnect()


@pytest.mark.asyncio
async def test_receive_drops_collision_abort_pattern() -> None:
    link, reader, _ = await _make_link()
    try:
        reader.push(b"\xfe\xfe\x98\xe0\xfc\xfd\xfe\xfe\x98\xe0\x03\xfd")
        assert await link.receive(timeout=0.05) == b"\xfe\xfe\x98\xe0\x03\xfd"
    finally:
        await link.disconnect()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_partial_frame_timeout_raises(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    virtual_clock.scope_to(monkeypatch, serial_link_module)
    monkeypatch.setattr(serial_link_module, "asyncio", asyncio)
    codec = SerialFrameCodec(max_frame_len=64, frame_timeout_s=0.001)
    link, reader, _ = await _make_link(codec=codec)
    receiving = asyncio.create_task(link.receive(timeout=0.02))
    try:
        reader.push(b"\xfe\xfe\x98")
        await virtual_clock.elapse(0.02)
        assert receiving.done()
        with pytest.raises(SerialFrameTimeoutError):
            await receiving
    finally:
        receiving.cancel()
        await _cleanup_writes(link, [receiving])


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_receive_keeps_the_frame_read_as_its_deadline_fires(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOR-6489: a frame read in the loop turn the deadline fires is not lost.

    One slow callback is enough: the bytes arrive before the deadline, the
    deadline passes before the loop turns again, and the next turn runs the
    read to completion and then the timeout. The bytes have left the stream
    by then, so no later ``receive`` can return them.
    """
    virtual_clock.scope_to(monkeypatch, serial_link_module)
    monkeypatch.setattr(serial_link_module, "asyncio", asyncio)
    link, reader, _ = await _make_link()
    receiving = asyncio.create_task(link.receive(timeout=0.2))
    try:
        await virtual_clock.elapse(0.1)
        assert not receiving.done()

        def arrive_during_a_slow_callback() -> None:
            reader.push(b"\xfe\xfe\xe0\x98\xfb\xfd")
            virtual_clock.advance(0.2)

        asyncio.get_running_loop().call_soon(arrive_during_a_slow_callback)
        assert await receiving == b"\xfe\xfe\xe0\x98\xfb\xfd"
    finally:
        receiving.cancel()
        await _cleanup_writes(link, [receiving])


@pytest.mark.asyncio
async def test_overflow_guard_raises() -> None:
    codec = SerialFrameCodec(max_frame_len=6, frame_timeout_s=0.1)
    link, reader, _ = await _make_link(codec=codec)
    try:
        reader.push(b"\xfe\xfe\x98\xe0")
        reader.push(b"\x03\x99\x98")
        with pytest.raises(SerialFrameOverflowError):
            await link.receive(timeout=0.05)
    finally:
        await link.disconnect()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_writer_serialization_and_backpressure(
    virtual_clock: VirtualClock,
) -> None:
    drain_gate = asyncio.Event()
    writer = _FakeWriter(drain_gate=drain_gate)
    link, _reader, fake_writer = await _make_link(queue_size=1, writer=writer)
    tasks: list[asyncio.Task[None]] = []
    try:
        t1 = asyncio.create_task(link.send(b"\x98\xe0\x03"))
        tasks.append(t1)
        await await_until(
            fake_writer.drain_started.is_set, description="first write reaches drain"
        )
        t2 = asyncio.create_task(link.send(b"\x98\xe0\x04"))
        tasks.append(t2)
        await await_until(t2.done, description="second write fills the serial queue")
        t3 = asyncio.create_task(link.send(b"\x98\xe0\x05"))
        tasks.append(t3)
        await asyncio.sleep(0)

        assert t1.done()
        assert not t3.done()

        drain_gate.set()
        await await_until(
            lambda: (
                t1.done() and t2.done() and t3.done() and len(fake_writer.writes) == 3
            ),
            description="released drain serializes the queued writes",
        )
        await asyncio.gather(t1, t2, t3)
        assert fake_writer.writes == [
            b"\xfe\xfe\x98\xe0\x03\xfd",
            b"\xfe\xfe\x98\xe0\x04\xfd",
            b"\xfe\xfe\x98\xe0\x05\xfd",
        ]
    finally:
        await _cleanup_writes(link, tasks, fake_writer)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_receive_recoverable_io_error_returns_next_valid_frame(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    virtual_clock.scope_to(monkeypatch, serial_link_module)
    monkeypatch.setattr(serial_link_module, "asyncio", asyncio)
    link, reader, _ = await _make_link()
    radio = Icom7610SerialRadio(device="COM3", civ_link=link)
    receiving: asyncio.Task | None = None
    try:
        reader.push_error(OSError("temporary serial read failure"))
        response = b"\xfe\xfe\xe0\x98\x03\x00\x40\x07\x14\x00\xfd"
        reader.push(response)
        # Timeout must exceed backoff (0.5s in _read_once) to allow recovery
        receiving = asyncio.create_task(link.receive(timeout=1.0))
        await virtual_clock.elapse(0.5)
        await await_until(
            receiving.done, timeout=1.0, description="serial read recovers"
        )
        received = await receiving
        assert received == response
        record_response = getattr(received, "record_response", None)
        if record_response is not None:
            await radio._civ_runtime._route_civ_frame(
                parse_civ_frame(received),
                generation=radio._civ_epoch,
                record_response=record_response,
                record_refusal=received.record_refusal,
            )
        assert link.connected is True
        assert link.healthy is True
    finally:
        await _cleanup_writes(link, [receiving] if receiving is not None else [])


@pytest.mark.asyncio
async def test_dependency_missing_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _unexpected_open() -> tuple[_FakeReader, _FakeWriter]:
        raise AssertionError("open must not be called when deps are missing")

    link = SerialCivLink(
        device="/dev/tty.usbmodem-IC7610",
        open_serial_connection=_unexpected_open,
        require_optional_deps=True,
    )

    def _raise_missing() -> None:
        raise ImportError(
            "Serial backend requires optional dependencies pyserial and "
            "pyserial-asyncio. Install with: pip install rigplane[serial]"
        )

    monkeypatch.setattr(link, "_ensure_serial_dependencies", _raise_missing)
    with pytest.raises(ImportError, match="rigplane\\[serial\\]"):
        await link.connect()


@pytest.mark.asyncio
async def test_disconnect_closes_writer_and_marks_not_ready() -> None:
    link, _reader, writer = await _make_link()
    await link.disconnect()
    assert writer.closed is True
    assert link.connected is False
    assert link.healthy is False


@pytest.mark.asyncio
async def test_send_when_disconnected_raises() -> None:
    link, _reader, _writer = await _make_link()
    await link.disconnect()
    with pytest.raises(ConnectionError):
        await link.send(b"\x98\xe0\x03")


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_receive_returns_none_on_timeout_without_data(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    virtual_clock.scope_to(monkeypatch, serial_link_module)
    monkeypatch.setattr(serial_link_module, "asyncio", asyncio)
    link, _reader, _writer = await _make_link()
    receiving = asyncio.create_task(link.receive(timeout=0.005))
    try:
        await virtual_clock.elapse(0.005)
        assert receiving.done()
        assert await receiving is None
    finally:
        await _cleanup_writes(link, [receiving])


@pytest.mark.asyncio
async def test_receive_closed_stream_marks_unhealthy() -> None:
    link, reader, _writer = await _make_link()
    try:
        reader.push(b"")
        assert await link.receive(timeout=0.02) is None
        assert link.connected is False
        assert link.healthy is False
    finally:
        await link.disconnect()


@pytest.mark.asyncio
async def test_writer_worker_cancellation_does_not_leak_tasks() -> None:
    link, _reader, _writer = await _make_link()
    try:
        task = link._writer_task
        assert task is not None
    finally:
        await link.disconnect()

    assert task is not None
    assert task.done()
    with contextlib.suppress(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_disconnect_drops_stale_rx_frames_before_reconnect() -> None:
    reader1 = _FakeReader()
    reader2 = _FakeReader()
    writer1 = _FakeWriter()
    writer2 = _FakeWriter()
    session = 0

    async def _open() -> tuple[_FakeReader, _FakeWriter]:
        nonlocal session
        session += 1
        if session == 1:
            return reader1, writer1
        return reader2, writer2

    link = SerialCivLink(
        device="/dev/tty.usbmodem-IC7610",
        open_serial_connection=_open,
    )
    await link.connect()
    try:
        frame1 = b"\xfe\xfe\x98\xe0\x01\xfd"
        frame2 = b"\xfe\xfe\x98\xe0\x02\xfd"
        frame3 = b"\xfe\xfe\x98\xe0\x03\xfd"
        reader1.push(frame1 + frame2)
        assert await link.receive(timeout=0.05) == frame1

        await link.disconnect()
        await link.connect()
        reader2.push(frame3)
        assert await link.receive(timeout=0.05) == frame3
    finally:
        await link.disconnect()


@pytest.mark.asyncio
async def test_disconnect_drops_stale_tx_queue_before_reconnect() -> None:
    drain_gate = asyncio.Event()
    reader1 = _FakeReader()
    reader2 = _FakeReader()
    writer1 = _FakeWriter(drain_gate=drain_gate)
    writer2 = _FakeWriter()
    session = 0

    async def _open() -> tuple[_FakeReader, _FakeWriter]:
        nonlocal session
        session += 1
        if session == 1:
            return reader1, writer1
        return reader2, writer2

    link = SerialCivLink(
        device="/dev/tty.usbmodem-IC7610",
        max_write_queue=1,
        open_serial_connection=_open,
    )
    await link.connect()
    try:
        await link.send(b"\x98\xe0\x01")
        await asyncio.sleep(0)
        await link.send(b"\x98\xe0\x02")
        await asyncio.sleep(0)

        await link.disconnect()
        drain_gate.set()
        await link.connect()

        await link.send(b"\x98\xe0\x03")
        await asyncio.sleep(0)
        assert writer2.writes == [b"\xfe\xfe\x98\xe0\x03\xfd"]
    finally:
        await link.disconnect()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_send_backpressure_unblocks_on_disconnect(
    virtual_clock: VirtualClock,
) -> None:
    drain_gate = asyncio.Event()
    writer = _FakeWriter(drain_gate=drain_gate)
    link, _reader, _writer = await _make_link(queue_size=1, writer=writer)
    tasks: list[asyncio.Task[None]] = []
    try:
        await link.send(b"\x98\xe0\x01")
        await await_until(
            writer.drain_started.is_set, description="first write reaches serial drain"
        )
        await link.send(b"\x98\xe0\x02")

        blocked_send = asyncio.create_task(link.send(b"\x98\xe0\x03"))
        tasks.append(blocked_send)
        await asyncio.sleep(0)
        assert not blocked_send.done()

        stopping = asyncio.create_task(link.disconnect())
        tasks.append(stopping)
        await await_until(
            stopping.done, description="disconnect retires the serial writer"
        )
        await stopping
        await await_until(
            lambda: blocked_send.done(),
            description="disconnect fails the backpressured send",
        )
        with pytest.raises(ConnectionError):
            await blocked_send
    finally:
        await _cleanup_writes(link, tasks, writer)


def test_codec_encodes_unframed_payload() -> None:
    codec = SerialFrameCodec(max_frame_len=64, frame_timeout_s=0.01)
    assert codec.encode(b"\x98\xe0\x03") == b"\xfe\xfe\x98\xe0\x03\xfd"


def test_codec_keeps_already_framed_payload() -> None:
    codec = SerialFrameCodec(max_frame_len=64, frame_timeout_s=0.01)
    frame = b"\xfe\xfe\x98\xe0\x03\xfd"
    assert codec.encode(frame) == frame


def test_serial_civ_link_default_baudrate_is_115200() -> None:
    link = SerialCivLink(device="/dev/tty.usbmodem-IC7610")
    assert link._baudrate == 115200


def test_set_device_rebinds_path_while_disconnected() -> None:
    """MOR-1453: rediscovery rebinds the link to a renumbered device node."""
    link = SerialCivLink(device="/dev/cu.usbserial-1420")
    link.set_device("/dev/cu.usbserial-9931")
    assert link._device == "/dev/cu.usbserial-9931"


def test_set_device_rejects_empty_path() -> None:
    link = SerialCivLink(device="/dev/cu.usbserial-1420")
    with pytest.raises(ValueError, match="non-empty"):
        link.set_device("   ")


@pytest.mark.asyncio
async def test_set_device_rejects_while_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = SerialCivLink(device="/dev/cu.usbserial-1420")

    async def _open() -> tuple[_FakeReader, _FakeWriter]:
        return _FakeReader(), _FakeWriter()

    link._open_serial_connection = _open
    await link.connect()
    try:
        with pytest.raises(RuntimeError, match="Cannot change device"):
            link.set_device("/dev/cu.usbserial-9931")
    finally:
        await link.disconnect()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_stacked_retirement_joins_prior_before_current_close_error(
    virtual_clock: VirtualClock,
) -> None:
    close_a, drain_b, close_b = asyncio.Event(), asyncio.Event(), asyncio.Event()
    error_a, error_b = OSError("close A failed"), OSError("close B failed")
    writer_a = _FakeWriter(close_gate=close_a, close_error=error_a)
    writer_b = _FakeWriter(
        drain_gate=drain_b, resist_cancel=True, close_gate=close_b, close_error=error_b
    )
    newer = _FakeWriter()
    link, _, _ = await _make_link(writer=writer_a)
    worker_a = link._writer_task
    assert worker_a is not None
    first = asyncio.create_task(link.disconnect())
    tasks = [first, worker_a]
    try:
        await await_until(
            lambda: writer_a.wait_closed_started.is_set(),
            description="first retirement reaches wait_closed",
        )
        assert worker_a.done()
        assert link._retirement is not None
        cleanup_a = link._retirement[1]
        _install_replacement(link, writer_b)
        worker_b = link._writer_task
        assert worker_b is not None
        tasks.append(worker_b)
        await link.send(_ON)
        await await_until(
            lambda: writer_b.drain_started.is_set(),
            description="second writer takes the keyed write",
        )
        second = asyncio.create_task(link.disconnect())
        tasks.append(second)
        await await_until(
            lambda: writer_b.close_called.is_set(),
            description="second retirement closes its writer",
        )
        assert link._retirement is not None
        cleanup_b = link._retirement[1]
        assert cleanup_b is not cleanup_a
        assert not worker_b.done()
        assert not cleanup_b.done()
        joiner = asyncio.create_task(link.disconnect())
        tasks.append(joiner)
        drain_b.set()
        await await_until(
            lambda: writer_b.wait_closed_started.is_set(),
            description="second retirement reaches wait_closed",
        )
        assert worker_b.done()
        close_b.set()
        await virtual_clock.elapse(0)
        assert not cleanup_a.done()
        assert not cleanup_b.done(), "current retirement skipped its predecessor"
        assert not first.done()
        assert not second.done()
        assert not joiner.done()
        _install_replacement(link, newer)
        new_worker, new_queue = link._writer_task, link._write_queue
        close_a.set()
        await await_until(
            lambda: first.done() and second.done() and joiner.done(),
            description="stacked retirements settle after the prior close",
        )
        results = await asyncio.gather(first, second, joiner, return_exceptions=True)
        assert results[0] is error_a
        assert results[1] is error_b, "prior close error replaced current close error"
        assert results[2] is error_b
        assert cleanup_a.done()
        assert cleanup_b.done()
        assert link._writer is newer
        assert link._writer_task is new_worker
        assert link._write_queue is new_queue
        assert not newer.closed
        assert link.ready
        off = asyncio.create_task(link.send_written(_OFF))
        tasks.append(off)
        await await_until(
            lambda: off.done(), description="fresh session drains the new write"
        )
        await off
        assert writer_a.writes == []
        assert writer_b.writes == [_wire(_ON)]
        assert newer.writes == [_wire(_OFF)]
    finally:
        await _cleanup_writes(link, tasks, writer_a, writer_b, newer)


@pytest.mark.asyncio
async def test_queued_key_before_link_drop_is_never_delivered_after_reconnect() -> None:
    """A key queued before a link drop is never delivered after the reconnect.

    Pins the teardown contract: ``disconnect()`` fails the pending
    ``send_written`` future with ``ConnectionError`` and drops the old queue
    outright, so ``connect()`` starts from an empty queue and the replacement
    writer observes zero bytes from the pre-drop generation.
    """
    gate = asyncio.Event()
    old_writer = _FakeWriter(drain_gate=gate)
    current = {"writer": old_writer}

    async def _open() -> tuple[_FakeReader, _FakeWriter]:
        # The repluggable writer is what makes this a reconnect test: the
        # second ``connect()`` opens a fresh fake writer, like a new session.
        return _FakeReader(), current["writer"]

    link = SerialCivLink(
        device="/dev/tty.usbmodem-IC7610",
        baudrate=19200,
        max_write_queue=8,
        open_serial_connection=_open,
    )
    await link.connect()
    tasks: list[asyncio.Task[None]] = []
    try:
        written = asyncio.create_task(link.send_written(_ON))
        tasks.append(written)
        await await_until(
            lambda: old_writer.drain_started.is_set(),
            description="writer takes the keyed write",
        )
        # Plain ``send()`` has no future: it returns once enqueued. Its pin
        # is the zero-bytes assertion on the replacement writer below.
        await link.send(_QUERY)
        assert old_writer.writes == [_wire(_ON)]
        assert not written.done(), "send_written completed before drain"

        await link.disconnect()
        await await_until(
            lambda: written.done(), description="link drop fails the parked send"
        )
        # The link raises the builtin ConnectionError here, like every other
        # retirement failure this file pins.
        with pytest.raises(ConnectionError):
            await written
        # A fresh send during the outage is refused, never parked for later.
        with pytest.raises(ConnectionError):
            await link.send(_ON)
        assert old_writer.writes == [_wire(_ON)], "drop delivered queued bytes"

        current["writer"] = new_writer = _FakeWriter()
        await link.connect()
        assert link.ready
        assert new_writer.writes == [], "pre-drop bytes reached the fresh writer"
        # The new session is live: fresh intent still flows.
        revived = asyncio.create_task(link.send_written(_OFF))
        tasks.append(revived)
        await await_until(
            lambda: revived.done(), description="fresh session drains the new write"
        )
        await revived
        assert new_writer.writes == [_wire(_OFF)]
    finally:
        await _cleanup_writes(link, tasks, old_writer, current["writer"])
