"""Deterministic shutdown races at the rigctld transport await boundary."""

import asyncio
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TypeVar

import pytest

from fake_rigctld import FakeRigctldServer
from rigplane import cli
from rigplane.backends.rigctld_client.radio import (
    RigctldClientObservationPoller,
    RigctldClientRadio,
)
from rigplane.runtime.managed_tx_authority import ShutdownResult
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.testing.timing import (
    VirtualClock,
    await_until,
    await_until_released,
)
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import (
    attach_managed_tx_composition,
    prepare_managed_tx_observation_generation,
)

pytestmark = pytest.mark.timeout(60)

T = TypeVar("T")

#: Every exchange first drains stray input for 1 ms of loop time, so real
#: socket I/O needs the clock to creep. Small enough to reach no poll timer.
_IO_STEP_S = 0.002


@pytest.mark.parametrize("reconnecting", [False, True])
@pytest.mark.parametrize("connection_error", [False, True])
async def test_stop_when_connection_completes(
    virtual_clock: VirtualClock, reconnecting, connection_error, monkeypatch
):
    radio = RigctldClientRadio(host="fake.invalid")
    poller = RigctldClientObservationPoller(
        radio,
        lambda _: None,
        medium_interval=3600,
        slow_interval=3600,
        clock=virtual_clock,
    )
    loop = asyncio.get_running_loop()
    stopping = loop.create_future()
    writer = SimpleNamespace(is_closing=lambda: False)
    connections = 0

    async def complete_connection():
        nonlocal connections
        connections += 1
        # Schedule stop before the test's completion callback. The inner
        # connection task is done when stop cancels the waiting poll task.
        if not stopping.done():
            stopping.set_result(loop.create_task(poller.stop()))
        if connection_error:
            raise OSError("fake connect failed")
        return asyncio.StreamReader(), writer

    def open_connection(*args, **kwargs):
        return loop.create_task(complete_connection())

    async def poll():
        if reconnecting:
            raise OSError("fake dropped connection")
        await radio._transport.connect()

    async def slow():
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    monkeypatch.setattr(poller, "_poll_medium", poll)
    monkeypatch.setattr(poller, "_poll_slow", slow)
    await poller.start()
    tasks = tuple(poller._tasks)
    stop_task = None
    try:
        await await_until(
            stopping.done,
            timeout=1,
            description="the completing connection to schedule the stop",
        )
        stop_task = stopping.result()
        await await_until(
            stop_task.done, timeout=1, description="the scheduled stop to finish"
        )
        await stop_task
        assert poller._tasks == []
        assert all(task.done() for task in tasks)
        assert connections == 1
    finally:
        # A failing baseline must not leave its sleeping poller in the loop.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if stop_task is not None:
            await stop_task


@pytest.mark.parametrize("in_poll", [False, True])
async def test_stop_and_restart(virtual_clock: VirtualClock, in_poll, monkeypatch):
    radio = RigctldClientRadio(host="fake.invalid")
    poller = RigctldClientObservationPoller(
        radio,
        lambda _: None,
        medium_interval=3600,
        slow_interval=3600,
        clock=virtual_clock,
    )
    entered = asyncio.Event()

    async def poll():
        entered.set()
        if in_poll:
            await asyncio.Event().wait()

    monkeypatch.setattr(poller, "_poll_medium", poll)
    monkeypatch.setattr(poller, "_poll_slow", poll)
    await poller.stop()
    for _ in range(2):
        entered.clear()
        await poller.start()
        tasks = tuple(poller._tasks)
        try:
            await await_until(
                entered.is_set,
                timeout=1,
                description="the restarted poller to enter its poll",
            )
            stopping_poll = asyncio.ensure_future(poller.stop())
            await await_until(
                stopping_poll.done,
                timeout=1,
                description="the restarted poller to stop",
            )
            await stopping_poll
            assert all(task.done() for task in tasks)
            assert poller._tasks == []
            await poller.stop()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def test_web_shutdown_during_real_tcp_reconnect(monkeypatch, caplog):
    from aiohttp import ClientSession
    from fake_rigctld import FakeRigctldServer

    from rigplane.web.server import WebConfig, WebServer

    async with FakeRigctldServer() as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        await radio.connect()
        server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        loop = asyncio.get_running_loop()
        stopping = loop.create_future()
        stop_entered = asyncio.Event()
        connection_complete = asyncio.Event()
        real_open = asyncio.open_connection
        poll_tasks = ()
        connection_tasks = []
        stop_task = None
        armed = False
        try:
            await asyncio.wait_for(server.start(), timeout=10)
            listener = server._server
            poller = server._state_poller
            assert isinstance(poller, RigctldClientObservationPoller)
            poll_tasks = tuple(poller._tasks)
            real_stop = poller.stop
            async with ClientSession() as client:
                async with client.get(
                    f"http://127.0.0.1:{server.port}/api/v1/info"
                ) as response:
                    assert response.status == 200
                    assert (await response.json())["model"] == "External rigctld"
            assert fake.commands_seen

            async def stop_at_completion():
                stop_entered.set()
                await connection_complete.wait()
                await real_stop()

            async def connect_at_shutdown(*args, **kwargs):
                reader, writer = await real_open(*args, **kwargs)
                await stop_entered.wait()
                connection_complete.set()
                return reader, writer

            def open_connection(*args, **kwargs):
                nonlocal armed
                if armed and args[:2] == (fake.host, fake.port):
                    armed = False
                    stopping.set_result(loop.create_task(server.stop()))
                    task = loop.create_task(connect_at_shutdown(*args, **kwargs))
                    connection_tasks.append(task)
                    return task
                return real_open(*args, **kwargs)

            monkeypatch.setattr(poller, "stop", stop_at_completion)
            monkeypatch.setattr(asyncio, "open_connection", open_connection)
            armed = True
            # Retire the real transport without the operator-disconnect flag:
            # the production poll loop must reopen it after its next read fails.
            await radio._transport.close()
            stop_task = await asyncio.wait_for(stopping, timeout=5)
            done, _ = await asyncio.wait({stop_task}, timeout=1)
            assert stop_task in done
            await stop_task
            assert connection_complete.is_set()
            assert len(connection_tasks) == 1
            assert all(task.done() for task in connection_tasks + list(poll_tasks))
            assert poller._tasks == []
            assert server._state_poller is None
            assert listener is not None and not listener.is_serving()
            assert not any(
                "state poller stop timed out" in r.message for r in caplog.records
            )
            assert "T 1" not in fake.commands_seen
            with pytest.raises(RuntimeError, match="not bound"):
                server.command_queue.capture_connection_generation()
            await radio.disconnect()
            assert not radio.connected
        finally:
            armed = False
            stop_entered.set()
            connection_complete.set()
            for task in poll_tasks:
                task.cancel()
            await asyncio.gather(*poll_tasks, return_exceptions=True)
            for task in connection_tasks:
                task.cancel()
            await asyncio.gather(*connection_tasks, return_exceptions=True)
            if stop_task is None and stopping.done() and not stopping.cancelled():
                stop_task = stopping.result()
            if stop_task is not None:
                await stop_task
            await server.stop()
            await radio.disconnect()
            for task in connection_tasks:
                if not task.cancelled() and task.exception() is None:
                    _, writer = task.result()
                    writer.close()
                    await asyncio.gather(writer.wait_closed(), return_exceptions=True)


async def _with_io(clock: VirtualClock, call: Awaitable[T], what: str) -> T:
    """Run one call that talks to the daemon, moving the clock by I/O steps."""
    task = asyncio.ensure_future(call)
    await await_until_released(task.done, clock, step=_IO_STEP_S, description=what)
    return await task


@asynccontextmanager
async def _managed_rig(
    clock: VirtualClock, tmp_path, monkeypatch
) -> AsyncIterator[SimpleNamespace]:
    """The production managed-TX graph and poller on a fake daemon.

    ``failed_connects`` counts the transport opens the poller lost.
    """
    fake = FakeRigctldServer()
    await fake.start()
    radio = RigctldClientRadio(host=fake.host, port=fake.port)
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    await _with_io(clock, radio.connect(), "the first connect")
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
    prepare_managed_tx_observation_generation(server)
    await _with_io(
        clock,
        composition.bind_state_store(server.command_state_store),
        "the managed-TX provider",
    )
    attach_managed_tx_composition(server, composition)
    store = server.command_state_store
    poller = radio.create_observation_poller(callback=lambda _: None)
    poller.bind_provider_generation(
        capture=lambda: store.provider_generation,
        advance=store.begin_provider_generation,
    )
    rig = SimpleNamespace(
        fake=fake,
        host=fake.host,
        port=fake.port,
        composition=composition,
        failed_connects=0,
        shutting=None,
    )
    connect = radio._transport.connect

    async def counted_connect() -> None:
        try:
            await connect()
        except Exception:
            rig.failed_connects += 1
            raise

    monkeypatch.setattr(radio._transport, "connect", counted_connect)
    await poller.start()
    try:
        yield rig
    finally:
        if rig.shutting is None:
            rig.shutting = asyncio.create_task(
                cli._shutdown_managed_tx_composition(composition)
            )
        # Bounded by the drain and settle times, also when the release is lost.
        await await_until_released(
            rig.shutting.done, clock, step=0.5, description="the shutdown to end"
        )
        await rig.shutting
        await _with_io(clock, poller.stop(), "the poller to stop")
        await _with_io(clock, radio.disconnect(), "the disconnect")
        await _with_io(clock, rig.fake.stop(), "the daemon to stop")


async def _lose_link(rig: SimpleNamespace, clock: VirtualClock) -> None:
    """Stop the daemon and stop the clock at the first failed reconnect."""
    await _with_io(clock, rig.fake.stop(), "the daemon to stop")
    await await_until_released(
        lambda: (
            rig.failed_connects
            and rig.composition.authority.snapshot_nowait().provider_generation is None
        ),
        clock,
        timeout=30,
        description="the first reconnect to fail",
    )


async def test_link_returning_between_polls_carries_the_owed_release(
    virtual_clock: VirtualClock, tmp_path, monkeypatch
):
    """MOR-6465: keyed, link lost, quit, link back 2 s into the 3 s drain.

    The poll cadence is 2 s, so the poll-driven reconnect tries 1.5 s and
    3.5 s after the signal and misses this link.
    """
    async with _managed_rig(virtual_clock, tmp_path, monkeypatch) as rig:
        await _with_io(
            virtual_clock, rig.composition.authority.transmit_on(), "the key"
        )
        assert rig.fake.state.ptt == 1
        await _lose_link(rig, virtual_clock)
        await virtual_clock.elapse(0.5)
        rig.shutting = asyncio.create_task(
            cli._shutdown_managed_tx_composition(rig.composition)
        )
        await virtual_clock.elapse(2.0)
        assert not rig.shutting.done()
        assert rig.composition.release_required

        # The same radio, still keyed, behind a daemon that is back.
        rig.fake = FakeRigctldServer(host=rig.host, port=rig.port, state=rig.fake.state)
        await rig.fake.start()
        assert rig.fake.state.ptt == 1
        await virtual_clock.elapse(0.3)
        await await_until_released(
            lambda: rig.fake.state.ptt == 0,
            virtual_clock,
            step=_IO_STEP_S,
            description="the owed release to reach the radio inside the drain",
        )
        await await_until_released(
            rig.shutting.done,
            virtual_clock,
            step=_IO_STEP_S,
            description="the drain to finish",
        )
        result = await rig.composition.shutdown(asyncio.Event())
        assert result is ShutdownResult.DRAINED
        assert "T 1" not in rig.fake.commands_seen


async def test_lost_link_without_an_owed_release_keeps_the_poll_cadence(
    virtual_clock: VirtualClock, tmp_path, monkeypatch
):
    async with _managed_rig(virtual_clock, tmp_path, monkeypatch) as rig:
        await _lose_link(rig, virtual_clock)
        assert not rig.composition.release_required
        failed = rig.failed_connects
        await virtual_clock.elapse(1.5)
        assert rig.failed_connects == failed
