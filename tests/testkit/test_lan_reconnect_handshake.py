"""A released LAN control session requires discovery before another login."""

from __future__ import annotations

import asyncio
from typing import TypeVar

import pytest

from rigplane.radio import IcomRadio
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.testing.timing import await_until

from rigplane_testkit.icom import MockIcomRadio

from _perf_helpers import fast_connect

pytestmark = pytest.mark.timeout(60)


_T = TypeVar("_T")


async def _await_socket_completion(
    task: asyncio.Task[_T],
    *,
    timeout: float,
    description: str,
) -> _T:
    """Await a real-socket task observed via the shared ``await_until``.

    The deadline (real time) only guards a hang; UDP delivery wakes the loop
    between polls. The task is awaited after it is done so its result (or
    error) surfaces; a task still unfinished on timeout is cancelled and
    reaped before the failure propagates.
    """
    try:
        await await_until(lambda: task.done(), timeout=timeout, description=description)
    except BaseException:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        raise
    return await task


@pytest.mark.parametrize("model, address", [("IC-7610", 0x98), ("IC-705", 0xA4)])
async def test_connect_disconnect_connect_repeats_full_handshake(
    model: str, address: int
) -> None:
    sim = MockIcomRadio(
        radio_addr=address,
        single_owner=True,
        keepalive_hold_s=5.0,
        require_control_discovery=True,
    )
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model=model,
        timeout=0.5,
    )
    try:
        with fast_connect():
            await asyncio.wait_for(radio.connect(), 10.0)
            assert await radio.get_freq() == 14_074_000
            assert sim.login_count == 1
            await radio.disconnect()
            assert radio.conn_state is RadioConnectionState.DISCONNECTED
            await asyncio.wait_for(radio.connect(), 10.0)
            assert radio.conn_state is RadioConnectionState.CONNECTED
            assert sim.login_count == 2
            assert sim.session_held
            assert await radio.get_freq() == 14_074_000
    finally:
        await radio.disconnect()
        await sim.stop()


async def test_cancelled_disconnect_after_civ_retirement_still_releases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling disconnect during the worker join skips no teardown step.

    Real socket delivery (connect, disconnect, the simulator observing the
    session release) is observed with the shared ``await_until`` helper on a
    real deadline; nothing here freezes the loop's timers, so the handshake's
    own receive timeouts still fire. The wedged worker join parks on an event
    (no timer), so cancellation still releases it and teardown runs in
    ``finally``.
    """
    sim = MockIcomRadio(
        single_owner=True, keepalive_hold_s=5.0, require_control_discovery=True
    )
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model="IC-7610",
        timeout=0.5,
    )
    try:
        with fast_connect():
            await _await_socket_completion(
                asyncio.create_task(radio.connect()),
                timeout=10.0,
                description="first connect completes",
            )
            commander = radio._commander
            assert commander is not None
            worker = commander._worker
            assert worker is not None
            civ_rx_task = radio._civ_rx_task
            assert civ_rx_task is not None
            ctrl = radio._ctrl_transport

            # CI-V transport already retired, as after managed-TX retirement.
            assert radio._civ_transport is not None
            await radio._civ_transport.disconnect()
            radio._civ_transport = None

            real_stop = type(commander).stop
            entered = asyncio.Event()

            async def slow_stop(self: object) -> None:
                entered.set()
                try:
                    # Park without a timer: cancellation releases it while
                    # every real handshake timer keeps running.
                    await asyncio.Event().wait()
                finally:
                    await real_stop(self)  # type: ignore[arg-type]

            monkeypatch.setattr(type(commander), "stop", slow_stop)
            task = asyncio.create_task(radio.disconnect())
            await await_until(
                lambda: entered.is_set(),
                timeout=5.0,
                description="disconnect reaches the wedged worker join",
            )
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 10.0)
            monkeypatch.undo()

            assert worker.done()
            assert civ_rx_task.done()
            assert ctrl._udp_transport is None
            # The token-remove is a datagram: wait for the simulator to
            # handle it rather than assuming next-iteration delivery.
            released = await _await_socket_completion(
                asyncio.create_task(sim.wait_session_released()),
                timeout=5.0,
                description="simulator observes the session release",
            )
            # A client end (never a hold expiry).
            assert released in MockIcomRadio.CLIENT_END_REASONS, released
            assert not sim.session_held
            assert radio.conn_state is RadioConnectionState.DISCONNECTED

            await _await_socket_completion(
                asyncio.create_task(radio.connect()),
                timeout=10.0,
                description="reconnect completes",
            )
            assert radio.conn_state is RadioConnectionState.CONNECTED
            assert await radio.get_freq() == 14_074_000
    finally:
        await radio.disconnect()
        await sim.stop()
