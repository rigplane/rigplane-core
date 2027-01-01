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

Events put the command in the recovery wait after watchdog CI-V cleanup and
before control teardown. On the old code the recovery lock holds the command
between its decision to kick and the kick. The old control endpoint's
``close`` releases the lock and delays close confirmation past the
transport's 1 s bound, giving the competing recovery time to start.
"""

from __future__ import annotations

import asyncio
import contextlib
import time

import pytest

from rigplane.core.exceptions import RadioNotReadyError, StaleBeforeWireError
from rigplane.radio import IcomRadio
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.testing.timing import await_until

from rigplane_testkit.icom import MockIcomRadio

_CONNECTED = RadioConnectionState.CONNECTED
_FREQ_HZ = 14_074_000  # the simulator's default frequency

# Past ``IcomTransport.disconnect``'s close-confirmation bound (1 s).
_CLOSE_CONFIRM_S = 1.2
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


def _report(radio: IcomRadio, sim: MockIcomRadio, command: asyncio.Task[int]) -> str:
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
            f"command={command!r}",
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
    command: asyncio.Task[int] | None = None
    poller: asyncio.Task[None] | None = None
    close_timer: asyncio.TimerHandle | None = None
    release_started = asyncio.Event()
    recovery_wait_entered = asyncio.Event()
    release_finished = asyncio.Event()
    competing_recovery_started = asyncio.Event()
    runtime = radio._civ_runtime
    lifecycle = radio._session_lifecycle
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
            nonlocal close_timer
            # The old command path takes this lock before starting recovery.
            close_timer = loop.call_later(_CLOSE_CONFIRM_S, real_close)
            lock.release()

        monkeypatch.setattr(endpoint, "close", slow_close)
        real_release = radio._control_phase.release

        async def observe_release() -> None:
            watchdog_release = asyncio.current_task() is runtime._reconnect_task
            if watchdog_release:
                assert radio._civ_transport is None
                assert radio._ctrl_transport._udp_transport is endpoint
                release_started.set()
                await recovery_wait_entered.wait()
            await real_release()
            if watchdog_release:
                release_finished.set()

        monkeypatch.setattr(radio._control_phase, "release", observe_release)
        real_wait = runtime._wait_for_civ_transport_recovery

        async def observe_recovery_wait(timeout: float | None = None) -> None:
            if asyncio.current_task() is command:
                recovery_wait_entered.set()
            # Enter the real wait in this task before yielding to release.
            await real_wait(timeout=timeout)

        monkeypatch.setattr(
            runtime, "_wait_for_civ_transport_recovery", observe_recovery_wait
        )
        real_recover = lifecycle._run_recover

        async def observe_lifecycle_recovery() -> None:
            if release_started.is_set() and not release_finished.is_set():
                competing_recovery_started.set()
            await real_recover()

        monkeypatch.setattr(lifecycle, "_run_recover", observe_lifecycle_recovery)

        async def command_in_the_window() -> int:
            await release_started.wait()
            return await radio.get_freq()

        sim.drop_session(at=0.1, notice=False)
        command = asyncio.create_task(command_in_the_window())

        try:
            await await_until(
                recovery_wait_entered.is_set,
                timeout=_WINDOW_S,
                description="the original command to enter CI-V recovery during watchdog release",
            )
            await await_until(
                lambda: (
                    competing_recovery_started.is_set()
                    or (
                        release_finished.is_set()
                        and command.done()
                        and sim.token != old_token
                        and radio.conn_state is _CONNECTED
                        and radio.connected
                        and radio._token == sim.token
                        and radio.radio_ready
                    )
                ),
                timeout=_RECOVERY_S,
                interval=0.02,
                description="the original command to finish and the new session to become usable",
            )
        except AssertionError as exc:
            pytest.fail(f"{exc}\n{_report(radio, sim, command)}")

        assert not competing_recovery_started.is_set(), (
            "lifecycle recovery started during watchdog release\n"
            + _report(radio, sim, command)
        )
        # MAIN's own-address read (MOR-7005) does not depend on the selection
        # the release clears: it reports the lost link itself, in the words of
        # a selection still known or already cleared when it started.
        with pytest.raises((RadioNotReadyError, StaleBeforeWireError)):
            command.result()

        # The recovered session holds: one login, CONNECTED from here on.
        assert sim.login_count == 2, _report(radio, sim, command)
        end = time.monotonic() + _OBSERVE_S
        while time.monotonic() < end:
            states.append(radio.conn_state)
            await asyncio.sleep(0.02)
        assert set(states) == {_CONNECTED}, [s.value for s in states]
        assert await radio.get_freq() == _FREQ_HZ
    finally:
        for task in (command, poller):
            if task is not None:
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if lock.locked():
            lock.release()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(radio.disconnect(), 10.0)
        if close_timer is not None:
            close_timer.cancel()
            real_close()
        await sim.stop()
