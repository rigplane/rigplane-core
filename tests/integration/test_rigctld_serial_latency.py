"""Two polling rigctld clients on an IC-7300 PTY, with explicit F/f verification."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Callable

import pytest

from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610 import Icom7610SerialRadio
from rigplane.commands.commander import Priority
from rigplane.core.acquisition_scheduler import (
    AcquisitionPriority,
    AcquisitionQuery,
)
from rigplane.rigctld.contract import RigctldConfig
from rigplane.rigctld.server import RigctldServer
from rigplane.testing.timing import VirtualClock, await_until
from rigplane_testkit.serial.endpoints import PtyEndpoint, pty_supported
from testkit.ic7300_fakes import ic7300_profile_fake
from testkit.ic7610_fakes import ic7610_usb_fake

pytestmark = pytest.mark.mock_integration


async def _elapse_until(
    clock: VirtualClock,
    condition: Callable[[], bool],
    *,
    description: str,
    step_s: float,
    budget_s: float,
) -> None:
    """Advance virtual time in fixed steps until a real event lands.

    Only for waits where no latency is being measured (connect, the
    post-measurement replies, teardown cascades): every step moves the
    clock, so using this between a timer's start and a measurement would
    spend the very window under test. Where a bound is measured, observe
    real delivery first with the clock held fixed (shared ``await_until``)
    and drive only the known timers explicitly.

    Every timer the stack sleeps on (fake reply latency, CI-V pacing, the
    lost-answer window) fires via ``clock.elapse``; every real delivery
    (PTY pump bytes, TCP loopback) settles in the loop turns between those
    timers. Nothing is re-issued: a condition that never becomes true fails
    the closing ``await_until`` with an ``AssertionError`` naming it, never
    with a raised timeout.
    """
    steps = max(1, int(budget_s / step_s))
    for _ in range(steps):
        if condition():
            break
        await clock.elapse(step_s)
    await await_until(condition, timeout=5.0, description=description)


async def _finish_poll_tasks(tasks, cleanups):
    """Cancel polling tasks, run every cleanup, then re-raise a poll failure.

    A polling client that died during measurement must fail the test, but
    only after each cleanup has run so no server, radio, or PTY resource
    is left active after the error.
    """
    for task in tasks:
        task.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    failure = None
    for result in results:
        # Suppress only the cancellation requested above.
        if isinstance(result, asyncio.CancelledError):
            continue
        if isinstance(result, BaseException) and failure is None:
            failure = result
    for cleanup in cleanups:
        await cleanup()
    if failure is not None:
        raise failure


@pytest.mark.skipif(not pty_supported(), reason="requires a PTY")
async def test_acquisition_polls_yield_to_writes(monkeypatch) -> None:
    """MOR-3888: rigctld-seat background polls share no lane with writes.

    The seat's acquisition sender used to drop the scheduler priority, so
    background cadence polls went out at NORMAL — queuing ahead of
    interactive writes — and bypassed the commander's drop-newest cap for
    BACKGROUND fire-and-forget sends.
    """
    fake = ic7300_profile_fake()
    endpoint = PtyEndpoint(fake)
    await endpoint.start()
    radio = Ic7300SerialRadio(
        device=endpoint.device, _enumerate_serial_ports_fn=lambda: []
    )
    server = RigctldServer(radio, RigctldConfig(host="127.0.0.1", port=0))
    try:
        await asyncio.wait_for(radio.connect(), 30)
        seen: list[object] = []
        real_send_civ = radio.send_civ

        async def spy(command, sub=None, data=None, **kwargs):
            seen.append(kwargs.get("priority"))
            return await real_send_civ(command, sub=sub, data=data, **kwargs)

        monkeypatch.setattr(radio, "send_civ", spy)
        query = AcquisitionQuery(command=0x03)
        await server._send_one_state_query(query, AcquisitionPriority.BACKGROUND)
        await server._send_one_state_query(query, AcquisitionPriority.USER)
        assert seen == [Priority.BACKGROUND, Priority.NORMAL]
    finally:
        await radio.disconnect()
        await endpoint.stop()


@pytest.mark.skipif(not pty_supported(), reason="requires a PTY")
@pytest.mark.parametrize("silent", [False, True])
async def test_two_clients_frequency_readback_latency(silent: bool) -> None:
    fake = ic7300_profile_fake()
    endpoint = PtyEndpoint(fake)
    await endpoint.start()
    radio = Ic7300SerialRadio(
        device=endpoint.device, _enumerate_serial_ports_fn=lambda: []
    )
    server = RigctldServer(radio, RigctldConfig(host="127.0.0.1", port=0))
    writers = []
    tasks = []
    samples = []
    transcript = []
    stop = asyncio.Event()
    poll_cycles = 0

    async def exchange(client, reader, writer, command):
        start = time.monotonic()
        wall = time.time()
        writer.write((command + "\n").encode())
        await writer.drain()
        first = await asyncio.wait_for(reader.readline(), 5)
        assert first, "rigctld closed the client"
        lines = [first.decode().strip()]
        if command in ("m", "s") and not first.startswith(b"RPRT"):
            lines.append(
                (await asyncio.wait_for(reader.readline(), 5)).decode().strip()
            )
        transcript.append(
            dict(
                wall=wall,
                client=client,
                command=command,
                reply=lines,
                duration=time.monotonic() - start,
            )
        )
        return lines

    async def poll(reader, writer):
        nonlocal poll_cycles
        while not stop.is_set():
            started = time.monotonic()
            for cmd in ("f", "m", "t", "s", "\\get_powerstat"):
                await exchange(1, reader, writer, cmd)
            poll_cycles += 1
            try:
                await asyncio.wait_for(
                    stop.wait(), max(0.001, 1 - (time.monotonic() - started))
                )
            except TimeoutError:
                pass

    def _raise_if_poll_client_lost():
        for task in tasks:
            if task.done():
                # An unexpected polling-client failure (timeout, disconnect)
                # must fail the measurement, not be discarded by cleanup.
                task.result()

    try:
        await asyncio.wait_for(radio.connect(), 30)
        await server.start()
        port = server._server.sockets[0].getsockname()[1]
        reader1, writer1 = await asyncio.open_connection("127.0.0.1", port)
        reader2, writer2 = await asyncio.open_connection("127.0.0.1", port)
        writers.extend((writer1, writer2))
        tasks.append(asyncio.create_task(poll(reader1, writer1)))
        for index in range(20):
            _raise_if_poll_client_lost()
            await exchange(2, reader2, writer2, "f")
            await exchange(2, reader2, writer2, "m")
            if silent and index % 5 == 0:
                fake.silence(0.12)
                await asyncio.sleep(0.15)
            frequency = 14_074_000 + index * 100
            start = time.monotonic()
            reply = await exchange(2, reader2, writer2, f"F {frequency}")
            write_duration = time.monotonic() - start
            assert reply == ["RPRT 0"], reply
            while time.monotonic() - start < 15:
                observed = await exchange(2, reader2, writer2, "f")
                if observed == [str(frequency)]:
                    break
                await asyncio.sleep(0.05)
            duration = time.monotonic() - start
            samples.append(dict(write=write_duration, readback=duration))
            assert observed == [str(frequency)], observed
            assert fake.frequency_hz == frequency
            await asyncio.sleep(max(0, 1.25 - duration))
        assert not fake.ptt
        _raise_if_poll_client_lost()
        assert poll_cycles > 0, "client 1 produced no polling samples"
        values = sorted(sample["readback"] for sample in samples)
        assert values[math.ceil(0.95 * len(values)) - 1] <= 2
        assert max(values) <= 5
    finally:
        print(
            "LATENCY",
            json.dumps(dict(silent=silent, samples=samples, transcript=transcript)),
        )
        stop.set()

        async def _close_writers():
            for writer in writers:
                writer.close()
                await writer.wait_closed()

        await _finish_poll_tasks(
            tasks,
            [_close_writers, server.stop, radio.disconnect, endpoint.stop],
        )


_SERIAL_RADIOS = {
    "IC-7300": (ic7300_profile_fake, Ic7300SerialRadio),
    "IC-7610": (ic7610_usb_fake, Icom7610SerialRadio),
}


@pytest.mark.skipif(not pty_supported(), reason="requires a PTY")
@pytest.mark.parametrize("model", sorted(_SERIAL_RADIOS))
async def test_write_does_not_wait_out_a_lost_read_answer(
    model: str, virtual_clock: VirtualClock
) -> None:
    """MOR-3888: a client read whose answer is lost must not hold up a write.

    WSJT-X polls ``s`` every second and rigctld answers it with a live
    ``0F`` read on the serial link. When that answer was lost, the
    commander kept its single in-flight slot for the whole 2 s answer
    window, and a spot-click ``F`` from a second client queued behind it
    reached the radio only after ~1.9 s (bench harness, IC-7610 USB fake).

    Virtual time (MOR-4075): the ``< 1.0`` bound below reads virtual
    seconds. Real delivery (loop turns, PTY/TCP bytes) is observed with the
    clock held fixed via the shared ``await_until``; only the known timers
    move it — the profile's reply latency for the quiet-wire ping, small
    pacing steps while the F write applies, the 2 s command-timeout window
    for the replies. The lost read's window therefore still has its full
    budget when F is submitted, so on a regressed build the write parks
    behind the whole window and fails the bound exactly as the wall clock
    did.
    """
    make_fake, radio_cls = _SERIAL_RADIOS[model]
    fake = make_fake()
    endpoint = PtyEndpoint(fake)
    await endpoint.start()
    radio = radio_cls(device=endpoint.device, _enumerate_serial_ports_fn=lambda: [])
    server = RigctldServer(radio, RigctldConfig(host="127.0.0.1", port=0))
    writers = []
    retire = []
    try:
        connect_task = asyncio.create_task(radio.connect())
        retire.append(connect_task)
        await _elapse_until(
            virtual_clock,
            connect_task.done,
            description="the radio to connect",
            step_s=0.2,
            budget_s=30.0,
        )
        await connect_task
        await server.start()
        port = server._server.sockets[0].getsockname()[1]
        poll_reader, poll_writer = await asyncio.open_connection("127.0.0.1", port)
        set_reader, set_writer = await asyncio.open_connection("127.0.0.1", port)
        writers.extend((poll_writer, set_writer))
        # Stop the background producers and wait for the wire to go quiet, so
        # the only ``0F`` read left is the client's own ``s`` and the injected
        # loss cannot be eaten by an acquisition read.
        producers = [
            task
            for task in (
                server._state_acquisition_drain_task,
                server._state_store_freshness_task,
            )
            if task is not None
        ]
        for task in producers:
            task.cancel()
        await asyncio.gather(*producers, return_exceptions=True)
        # A cancelled producer may still have one frame in flight. Its reply
        # timer is virtual (the profile's ~30 ms reply latency runs on the
        # loop clock) while its bytes are real (PTY pump, TCP loopback), so
        # drive the known timer first and then prove the bytes landed with a
        # real-delivery barrier: a live ``f`` round trip, ordered on the
        # serial link behind any in-flight frame, whose reply can only arrive
        # after that frame reached the fake. Only then snapshot, so bytes
        # still in the kernel cannot slip past it.
        ping_task = asyncio.create_task(poll_reader.readline())
        retire.append(ping_task)
        poll_writer.write(b"f\n")
        await poll_writer.drain()
        await virtual_clock.elapse(0.1)
        await await_until(
            ping_task.done, timeout=5.0, description="the quiet-wire ping to return"
        )
        ping = await ping_task
        assert ping.decode().strip() == str(fake.frequency_hz), ping
        # The wire is proven settled: require the same 0.4 s of silence as
        # the old wall-clock wait, now in virtual seconds. No live sender
        # remains and no timer is due inside this span, so the closing
        # snapshot cannot miss kernel bytes — elapse settles every
        # same-loop pump turn.
        quiet_count = len(fake.commands)
        await virtual_clock.elapse(0.4)
        assert len(fake.commands) == quiet_count, "the wire never went quiet"

        fake.lose_next_answer(0x0F)
        seen = len(fake.commands)
        poll_writer.write(b"s\n")
        await poll_writer.drain()
        # Real-delivery barrier with virtual time HELD FIXED. The wire is
        # proven quiet above, so no pacing timer can hold this frame back:
        # loop turns and PTY bytes deliver it for free. This ordering is the
        # crux of the regression meaning — the lost read's 2 s answer window
        # starts at dispatch, so any virtual advance here would spend that
        # window before F is submitted and let a regressed commander satisfy
        # the < 1.0 bound with only the window's remainder.
        await await_until(
            lambda: any(frame.command == 0x0F for frame in fake.commands[seen:]),
            timeout=5.0,
            description="the client's s read to reach the wire",
        )

        target = fake.frequency_hz + 1_000
        start = virtual_clock.now
        set_writer.write(f"F {target}\n".encode())
        await set_writer.drain()
        set_reply_task = asyncio.create_task(set_reader.readline())
        retire.append(set_reply_task)
        poll_reply_task = asyncio.create_task(poll_reader.readline())
        retire.append(poll_reply_task)
        # The F write must jump ahead of the lost read: sample first, then
        # drive only the known timers step by step — CI-V pacing and, on a
        # regressed build, the 2 s command-timeout window the write parks
        # behind. Fixed code applies F within loop turns (applied_after is
        # ~0); regressed code applies it only as the window expires (~2 s),
        # and the bound below fails with the wait fully measured. Nothing is
        # re-issued; an unapplied write fails the closing assertion, never a
        # raised timeout.
        while fake.frequency_hz != target and virtual_clock.now - start < 5.0:
            await virtual_clock.elapse(0.01)
        assert fake.frequency_hz == target, "the F write never reached the radio"
        applied_after = virtual_clock.now - start
        # The lost read is still pending: its RPRT -11 arrives only after the
        # 2 s virtual window, which has barely started — F overtook it.
        assert not poll_reply_task.done(), "the lost read answered before F applied"
        await _elapse_until(
            virtual_clock,
            lambda: set_reply_task.done() and poll_reply_task.done(),
            description="both rigctld replies to arrive",
            step_s=0.1,
            budget_s=10.0,
        )
        reply = await set_reply_task
        poll_reply = await poll_reply_task

        # The client's own read must have been the one that lost its answer.
        assert poll_reply == b"RPRT -11\n", poll_reply
        assert fake.frequency_hz == target
        assert reply == b"RPRT 0\n", reply
        assert applied_after < 1.0, (
            f"F reached the radio {applied_after:.2f}s after it was sent"
        )
    finally:
        # Retire owned tasks first so a failed measurement cannot leave a
        # readline parked on a closing connection.
        for task in retire:
            if not task.done():
                task.cancel()
        if retire:
            await asyncio.gather(*retire, return_exceptions=True)
        # Attempt every teardown step even when an earlier one raises.
        for writer in writers:
            writer.close()
        teardown = asyncio.ensure_future(
            asyncio.gather(
                *(writer.wait_closed() for writer in writers),
                server.stop(),
                radio.disconnect(),
                return_exceptions=True,
            )
        )
        try:
            await _elapse_until(
                virtual_clock,
                teardown.done,
                description="teardown to finish",
                step_s=0.2,
                budget_s=30.0,
            )
            results = await teardown
            for result in results:
                if isinstance(result, BaseException) and not isinstance(
                    result, ConnectionError
                ):
                    raise result
        finally:
            # Unconditional: the endpoint keeps its reader callback, pump
            # task and PTY descriptors until stopped, and a stalled teardown
            # gather must not stay live past the test.
            if not teardown.done():
                teardown.cancel()
            await asyncio.gather(teardown, return_exceptions=True)
            await endpoint.stop()


async def test_failing_poll_still_runs_cleanup() -> None:
    """MOR-3888 round 2: a polling failure must fail and still clean up."""

    async def _boom():
        raise RuntimeError("poll boom")

    task = asyncio.create_task(_boom())
    await asyncio.sleep(0)  # let the poll fail before cleanup cancels it
    assert task.done()
    calls: list[str] = []

    async def _cleaner(name: str):
        calls.append(name)

    with pytest.raises(RuntimeError, match="poll boom"):
        await _finish_poll_tasks(
            [task],
            [
                lambda: _cleaner("writers"),
                lambda: _cleaner("server"),
                lambda: _cleaner("radio"),
                lambda: _cleaner("endpoint"),
            ],
        )
    assert calls == ["writers", "server", "radio", "endpoint"]
