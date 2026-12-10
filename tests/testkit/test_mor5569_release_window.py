"""MOR-5569: a command sent inside the watchdog recovery's release window must
not strand the session that recovery re-establishes.

The CI-V data watchdog recovers a silent LAN session drop in three steps
(``CivRuntime._watchdog_recover``): ``_force_cleanup_civ`` (the CI-V transport
is gone, the control session is still open), ``ControlPhaseRuntime.release``,
then ``host.soft_reconnect()``. A command sent between the first two steps
finds no CI-V transport, and ``_wait_for_civ_transport_recovery`` used to kick
a ``soft_reconnect()`` of its own: the lifecycle recovery then ran as a second
driver inside that release. It re-logged in and completed while the release
was still waiting for the old control socket to close, and the release's tail
(``conn_state = DISCONNECTED``) landed on the fresh session. The lifecycle
stayed CONNECTED, every watchdog was idle, and nothing ever reconnected.

Two seams put the one command at the point the field hit. The recovery lock
(``_civ_recovery_lock``, which that wait takes around its kick) holds it
between its decision to kick and the kick; the old control endpoint's
``close`` lets it through and then confirms the close only after the
transport's 1 s bound (in the field the concurrent connect replaced the event
the release was parked on).
"""

from __future__ import annotations

import asyncio
import contextlib
import time

import pytest

from rigplane.radio import IcomRadio
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.testing.timing import await_until

from rigplane_testkit.icom import MockIcomRadio

_CONNECTED = RadioConnectionState.CONNECTED
_FREQ_HZ = 14_074_000  # the simulator's default frequency

# Past ``IcomTransport.disconnect``'s close-confirmation bound (1 s).
_CLOSE_CONFIRM_S = 1.2
# The release starts this long after the window opens, so the command is
# parked on the lock first.
_RELEASE_DELAY_S = 0.3
_WINDOW_S = 15.0  # the drop is noticed inside this (watchdog stall + probe)
_RECOVERY_S = 20.0
_OBSERVE_S = 3.0


async def _poll(radio: IcomRadio) -> None:
    """Ask the frequency in a loop, standing in for the web layer's poller.

    Its unanswered queries are what tells the watchdog the stream stalled.
    """
    while True:
        try:
            await asyncio.wait_for(radio.get_freq(), 1.0)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        await asyncio.sleep(0.5)


def _report(radio: IcomRadio, sim: MockIcomRadio, command: list[str]) -> str:
    return "\n".join(
        [
            f"conn_state={radio._conn_state.value} connected={radio.connected} "
            f"ready={radio.radio_ready} control={radio.control_connected}",
            f"tokens: simulator={sim.token:#x} client={radio._token:#x}",
            f"lifecycle={radio._session_lifecycle._state.value} "
            f"recover_task={radio._session_lifecycle._recover_task!r}",
            f"data_watchdog_task={radio._civ_data_watchdog_task!r}",
            f"watchdog_recovery_task={radio._civ_runtime._reconnect_task!r}",
            f"logins={sim.login_count} opens={sim.openclose_open_count}",
            f"command={command}",
        ]
    )


@pytest.mark.realtime(reason="real UDP simulator, real recovery timing")
async def test_command_in_the_release_window_does_not_strand_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim = MockIcomRadio(single_owner=True, keepalive_hold_s=30.0)
    await sim.start()
    radio = IcomRadio(
        host="127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model="IC-7610",
        auto_reconnect=True,
        timeout=5.0,
        reconnect_delay=0.2,
        reconnect_max_delay=0.5,
    )
    states: list[RadioConnectionState] = []
    command: asyncio.Task[None] | None = None
    poller: asyncio.Task[None] | None = None
    trace: list[str] = []
    lock = radio._civ_recovery_lock
    try:
        await radio.connect()
        assert await radio.get_freq() == _FREQ_HZ
        poller = asyncio.create_task(_poll(radio))
        await asyncio.sleep(1.0)
        old_token = sim.token
        await lock.acquire()

        endpoint = radio._ctrl_transport._udp_transport
        assert endpoint is not None
        loop = asyncio.get_running_loop()
        real_close = endpoint.close

        def slow_close() -> None:
            # The watchdog recovery is closing the control transport: let the
            # parked command through, confirm the close after the bound.
            loop.call_later(_CLOSE_CONFIRM_S, real_close)
            lock.release()

        monkeypatch.setattr(endpoint, "close", slow_close)
        real_release = radio._control_phase.release

        async def delayed_release() -> None:
            await asyncio.sleep(_RELEASE_DELAY_S)
            await real_release()

        monkeypatch.setattr(radio._control_phase, "release", delayed_release)

        async def command_in_the_window() -> None:
            await await_until(
                lambda: radio._civ_transport is None,
                timeout=_WINDOW_S,
                interval=0.01,
                description="the watchdog recovery to tear the CI-V transport down",
            )
            trace.append(f"sent at {time.monotonic():.3f}")
            try:
                await radio.get_freq()
            except Exception as exc:  # the answer is not what this test pins
                trace.append(repr(exc))

        sim.drop_session(at=0.1, notice=False)
        command = asyncio.create_task(command_in_the_window())

        try:
            await await_until(
                lambda: (
                    sim.token != old_token
                    and radio.conn_state is _CONNECTED
                    and radio.connected
                    and radio._token == sim.token
                    and radio.radio_ready
                ),
                timeout=_WINDOW_S + _RECOVERY_S,
                interval=0.02,
                description="a usable session on the radio's new token",
            )
        except AssertionError:
            pytest.fail(_report(radio, sim, trace))

        # The recovered session holds: one login, CONNECTED from here on.
        assert sim.login_count == 2, _report(radio, sim, trace)
        end = time.monotonic() + _OBSERVE_S
        while time.monotonic() < end:
            states.append(radio.conn_state)
            await asyncio.sleep(0.02)
        assert set(states) == {_CONNECTED}, [s.value for s in states]
        assert await radio.get_freq() == _FREQ_HZ
        assert trace, "the command never reached the release window"
    finally:
        for task in (command, poller):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if lock.locked():
            lock.release()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(radio.disconnect(), 10.0)
        await sim.stop()
