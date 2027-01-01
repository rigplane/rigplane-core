"""Simulator reboot / keepalive-silence events against the real client stack.

A production ``IcomRadio`` (control + CI-V ``IcomTransport`` over loopback
UDP, ``auto_reconnect=True``) is connected to a single-owner
``MockIcomRadio``; the events are scheduled on the simulator and the client's
reaction is read from its public ``conn_state`` (and, for the reboot, from
the session token it holds).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncGenerator, Callable
from typing import Any
from unittest.mock import patch

import pytest

from rigplane.radio import IcomRadio
from rigplane.runtime import _control_phase, radio_reconnect, reconnect_pause
from rigplane.runtime import session_lifecycle
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.types import AudioCodec
from rigplane.testing.timing import VirtualClock, await_until

from rigplane_testkit.icom import MockIcomRadio
from rigplane_testkit.icom import simulator

from _perf_helpers import fast_connect

_WATCHDOG_TIMEOUT_S = 1.5
# Keep the final disconnect phase clear of the simulator's hold timeout.
_FINAL_PHASE_HOLD_S = 3600.0


@pytest.fixture
async def sim() -> AsyncGenerator[MockIcomRadio]:
    server = MockIcomRadio(single_owner=True, keepalive_hold_s=0.5)
    await server.start()
    yield server
    await server.stop()


def _client(sim: MockIcomRadio, **overrides) -> IcomRadio:
    kwargs = dict(
        host="127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        timeout=5.0,
        model="IC-7610",
        auto_reconnect=True,
        reconnect_delay=0.2,
        reconnect_max_delay=0.5,
        watchdog_timeout=_WATCHDOG_TIMEOUT_S,
    )
    kwargs.update(overrides)
    return IcomRadio(**kwargs)


async def _states_until(
    radio: IcomRadio,
    deadline_s: float,
    done: Callable[[list[RadioConnectionState]], bool] = lambda _: False,
    *,
    clock: VirtualClock | None = None,
) -> list[RadioConnectionState]:
    seen: list[RadioConnectionState] = []
    now = clock if clock is not None else time.monotonic
    end = now() + deadline_s

    def sample() -> bool:
        state = radio.conn_state
        if not seen or seen[-1] is not state:
            seen.append(state)
        return done(seen) or now() >= end

    await await_until(
        sample,
        timeout=deadline_s,
        interval=0.02,
        description="the expected connection states",
    )
    return seen


async def _wait_usable(radio: IcomRadio, deadline_s: float) -> None:
    """Wait until ``radio.connected`` (transport healthy, identity accepted).

    ``conn_state`` turns CONNECTED before the reconnect's identity gate has
    answered, so a test that asserts right after the state flip races the
    gate; ``connected`` is false until the radio has answered its ``19 00``
    identification.
    """
    await await_until(
        lambda: radio.connected,
        timeout=deadline_s,
        description="the reconnect identity gate",
    )


async def test_states_until_observes_events_without_advancing_clock() -> None:
    radio = IcomRadio("127.0.0.1", model="IC-7610")
    try:
        clock = VirtualClock()
        loop = asyncio.get_running_loop()
        real_loop_time = loop.time
        loop.call_soon(setattr, radio, "_conn_state", RadioConnectionState.CONNECTED)

        seen = await _states_until(
            radio,
            1.0,
            lambda states: states[-1] is RadioConnectionState.CONNECTED,
            clock=clock,
        )

        assert seen == [
            RadioConnectionState.DISCONNECTED,
            RadioConnectionState.CONNECTED,
        ]
        assert clock() == 0.0
        assert loop.time == real_loop_time
    finally:
        await radio.disconnect()


@pytest.mark.timeout(30)
async def test_reboot_mid_session_client_reconnects_with_new_token(
    sim: MockIcomRadio,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not isinstance(asyncio.get_running_loop().time, VirtualClock)
    radio = _client(sim)
    clock = VirtualClock()
    statuses: list[dict[str, Any]] = []

    def on_status(status: dict[str, Any]) -> None:
        statuses.append(status)
        if status["state"] == "reconnecting":
            # Keep the simulator dark until the real watchdog reports the loss.
            clock.advance(max(0.0, sim._down_until - clock()))

    radio.set_reconnect_status_callback(on_status)
    with fast_connect():
        await radio.connect()
        try:
            old_token = radio._token
            assert old_token == sim.token

            busy_for = 0.5
            monkeypatch.setattr(
                _control_phase.ControlPhaseRuntime,
                "_STATUS_REJECT_COOLDOWN",
                busy_for,
            )

            real_sleep = asyncio.sleep

            async def reconnect_sleep(delay: float) -> None:
                if asyncio.current_task() is radio._reconnect_task:
                    await clock.sleep(delay)
                else:
                    await real_sleep(delay)

            async def control_sleep(delay: float) -> None:
                if delay == busy_for:
                    await clock.sleep(delay)
                else:
                    await real_sleep(delay)

            # Only simulator thresholds and retry pauses use virtual time.
            # Socket delivery, protocol timeouts and watchdog checks stay real.
            clock.scope_to(monkeypatch, simulator)
            monkeypatch.setattr(simulator, "asyncio", asyncio)
            for module, sleep in (
                (radio_reconnect, reconnect_sleep),
                (_control_phase, control_sleep),
                (session_lifecycle, control_sleep),
            ):
                clock.scope_to(monkeypatch, module)
                monkeypatch.setattr(module, "time", time)
                monkeypatch.setattr(module.asyncio, "sleep", sleep)
            # The busy cooldown is slept in ReconnectPause (MOR-6465).
            monkeypatch.setattr(reconnect_pause, "asyncio", session_lifecycle.asyncio)

            def reconnected(seen: list[RadioConnectionState]) -> bool:
                return (
                    seen[-1] is RadioConnectionState.CONNECTED
                    and bool(statuses)
                    and statuses[-1]["state"] == "connected"
                )

            sim.reboot(at=0.1, down_for=3.0, busy_for=busy_for)
            seen = await _states_until(radio, 20.0, reconnected, clock=clock)
            assert reconnected(seen), seen
            assert any(s["state"] == "reconnecting" for s in statuses), statuses
            assert statuses[-1]["state"] == "connected", statuses
            await _wait_usable(radio, 5.0)
            assert radio.connected
            assert sim.reboot_count == 1
            assert sim.busy_rejects > 0
            assert radio._token == sim.token
            assert radio._token != old_token
            assert await radio.get_freq() == 14_074_000
        finally:
            await radio.disconnect()


async def test_keepalive_silence_shorter_than_watchdog_keeps_session(
    sim: MockIcomRadio,
) -> None:
    radio = _client(sim)
    with fast_connect():
        await radio.connect()
        try:
            sim.keepalive_silence(at=0.1, for_seconds=0.3)
            seen = await _states_until(radio, _WATCHDOG_TIMEOUT_S + 1.5)
            assert seen == [RadioConnectionState.CONNECTED]
            assert radio.connected
        finally:
            await radio.disconnect()


@pytest.mark.timeout(30)
async def test_recovery_without_auto_reconnect_gives_up_on_a_busy_radio(
    sim: MockIcomRadio,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-6378: with no reconnect loop, three busy refusals end the session.

    The data-path recovery logs in afresh three times. Each refusal, the last
    one included, is followed by one busy cooldown; then the radio is given up
    although it is still busy.
    """
    radio = _client(sim, auto_reconnect=False)
    clock = VirtualClock()
    waits: list[float] = []
    cooldown = _control_phase.ControlPhaseRuntime._STATUS_REJECT_COOLDOWN
    with fast_connect():
        await radio.connect()
        try:
            logins_before = sim.login_count
            real_sleep = asyncio.sleep

            async def paced_sleep(delay: float) -> None:
                if delay == cooldown:
                    waits.append(delay)
                    await clock.sleep(delay)
                else:
                    await real_sleep(delay)

            # Only the simulator's busy window and the busy cooldown use
            # virtual time, and only a cooldown moves it. The reboot sends no
            # power-off notice: its 0.02 s window is timed on the same clock,
            # so it would never end and the simulator would ignore every login.
            clock.scope_to(monkeypatch, simulator)
            monkeypatch.setattr(simulator, "asyncio", asyncio)
            for module in (_control_phase, session_lifecycle):
                clock.scope_to(monkeypatch, module)
                monkeypatch.setattr(module, "time", time)
                monkeypatch.setattr(module.asyncio, "sleep", paced_sleep)
            # The busy cooldown is slept in ReconnectPause (MOR-6465).
            monkeypatch.setattr(reconnect_pause, "asyncio", session_lifecycle.asyncio)

            sim.reboot(at=0.1, down_for=0.0, busy_for=1000.0)

            def given_up() -> bool:
                # The recovery also passes DISCONNECTED before its first login.
                state = radio.conn_state
                return bool(waits) and state is RadioConnectionState.DISCONNECTED

            await await_until(
                given_up,
                timeout=20.0,
                interval=0.02,
                description="the recovery giving up",
            )
            assert waits == [cooldown] * 3
            assert sim.busy_rejects == 3
            assert sim.login_count - logins_before == 3
            assert clock() < sim._busy_until
            assert not radio.connected
        finally:
            await radio.disconnect()


async def test_keepalive_silence_longer_than_watchdog_fires_link_down() -> None:
    """Silence longer than the watchdog trips it and the client recovers.

    The simulator here holds a session for ``keepalive_hold_s=2.0`` rather
    than the shared fixture's 0.5 s: that equals the client's control ping
    period (``transport.py: PING_PERIOD``), so during the silence window
    the simulator's own keepalive timer races every ping and can release
    the session on its own (reason ``keepalive_timeout``), overwriting the
    ``token_remove`` record this test asserts.  With the longer hold the
    client's release is the only release.

    The RECONNECTING window can be shorter than the 20 ms sampling step,
    so the reconnect evidence is the status callback, not the sampled
    states.
    """
    server = MockIcomRadio(single_owner=True, keepalive_hold_s=2.0)
    await server.start()
    try:
        radio = _client(server)
        statuses: list[dict] = []
        radio.set_reconnect_status_callback(statuses.append)
        with fast_connect():
            await radio.connect()
            try:
                server.keepalive_silence(at=0.1, for_seconds=_WATCHDOG_TIMEOUT_S + 1.5)

                def recovered(seen: list[RadioConnectionState]) -> bool:
                    return (
                        seen[-1] is RadioConnectionState.CONNECTED
                        and bool(statuses)
                        and statuses[-1]["state"] == "connected"
                    )

                seen = await _states_until(radio, 12.0, recovered)
                assert seen[0] is RadioConnectionState.CONNECTED
                assert recovered(seen), seen
                assert any(s["state"] == "reconnecting" for s in statuses), statuses
                assert statuses[-1]["state"] == "connected", statuses
                await _wait_usable(radio, 5.0)
                assert radio.connected
                assert server.last_release_reason == "token_remove"
                assert radio._token == server.token
                assert await radio.get_freq() == 14_074_000
            finally:
                await radio.disconnect()
    finally:
        await server.stop()


async def test_user_disconnect_during_reconnect_ends_loop(
    sim: MockIcomRadio,
) -> None:
    """A user ``disconnect()`` during RECONNECTING ends the reconnect loop.

    The disconnect lands during the backoff sleep that follows a failed
    attempt: by then the lifecycle is already released and unclaimed and
    ``conn_state`` is RECONNECTING, so neither the lifecycle disconnect
    nor the CONNECTED-gated control-phase teardown stops the loop —
    ``disconnect()`` must stop it explicitly, or the client logs back in
    after the user has disconnected.
    """
    radio = _client(sim, reconnect_delay=3.0, reconnect_max_delay=3.0)
    statuses: list[dict] = []
    radio.set_reconnect_status_callback(statuses.append)
    with fast_connect():
        await radio.connect()
        try:
            # Long outage: the attempt fails against a radio that is
            # off, so the failure is a discovery timeout, not a busy
            # reject.
            sim.reboot(at=0.1, down_for=22.0, busy_for=0.0)
            radio_back_at = time.monotonic() + 0.1 + 22.0

            attempt_failed = asyncio.Event()

            class _FailureHandler(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    msg = record.getMessage()
                    if "Reconnect attempt" in msg and "failed" in msg:
                        attempt_failed.set()

            failure_handler = _FailureHandler(level=logging.WARNING)
            radio_reconnect.logger.addHandler(failure_handler)
            try:
                await asyncio.wait_for(attempt_failed.wait(), timeout=40.0)
            finally:
                radio_reconnect.logger.removeHandler(failure_handler)

            await radio.disconnect()  # the user's disconnect, mid-backoff

            n_status = len(statuses)
            # Watch past the radio's return: a loop that survived the
            # user's disconnect logs back in as soon as the radio answers
            # again, so the window must cover it.
            await asyncio.sleep(max(0.0, radio_back_at - time.monotonic()) + 5.0)
            assert statuses[n_status:] == [], statuses[n_status:]
            assert radio.conn_state is RadioConnectionState.DISCONNECTED
            assert radio._reconnect_task is None or radio._reconnect_task.done()
            # No new login claimed the simulator's session.
            assert sim.session_held is False
        finally:
            await radio.disconnect()


async def _assert_user_disconnect_ends_loop(inject_at: str) -> None:
    """Start the user's ``disconnect()`` from inside the reconnect loop task
    the first time the loop calls ``inject_at`` (a ``CivRuntime`` method, or
    ``connect`` on the radio), then assert the loop ends with no new login.
    """
    server = MockIcomRadio(single_owner=True, keepalive_hold_s=2.0)
    await server.start()
    try:
        radio = _client(server)
        statuses: list[dict] = []
        radio.set_reconnect_status_callback(statuses.append)
        user_task: asyncio.Task[None] | None = None
        loop_task: asyncio.Task[None] | None = None
        logins_at_stop = -1
        with fast_connect():
            await radio.connect()
            target: object = radio if inject_at == "connect" else radio._civ_runtime
            original = getattr(target, inject_at)

            async def spy(*args: object, **kwargs: object) -> object:
                nonlocal user_task, loop_task, logins_at_stop
                current = asyncio.current_task()
                if user_task is None and current is radio._reconnect_task:
                    loop_task = current
                    logins_at_stop = server.login_count
                    user_task = asyncio.ensure_future(radio.disconnect())
                return await original(*args, **kwargs)

            try:
                with patch.object(target, inject_at, spy):
                    server.keepalive_silence(at=0.1, for_seconds=3.0)
                    deadline = time.monotonic() + 15.0
                    while user_task is None and time.monotonic() < deadline:
                        await asyncio.sleep(0.02)
                    assert user_task is not None, (
                        f"disconnect never injected at the loop's {inject_at}",
                        statuses,
                    )
                    await asyncio.wait_for(user_task, timeout=10.0)
                    n_status = len(statuses)
                    # Watch past the silence window: a loop that survived
                    # the user's disconnect logs back in as soon as the
                    # radio answers again, so the window must cover it.
                    await asyncio.sleep(7.0)
                assert statuses[n_status:] == [], statuses[n_status:]
                assert radio.conn_state is RadioConnectionState.DISCONNECTED
                assert loop_task is not None
                assert loop_task.done()
                # No new login after the user's stop, and none holds the
                # simulator's session.
                assert server.login_count == logins_at_stop
                assert server.session_held is False
            finally:
                if loop_task is not None and not loop_task.done():
                    loop_task.cancel()
                    with contextlib.suppress(BaseException):
                        await loop_task
                with contextlib.suppress(Exception):
                    await radio.disconnect()
    finally:
        await server.stop()


@pytest.mark.parametrize("helper", ["stop_data_watchdog", "stop_pump"])
async def test_user_disconnect_inside_loop_release_ends_loop(helper: str) -> None:
    """A user ``disconnect()`` landing inside the loop's own release ends it.

    The reconnect loop awaits ``CoreRadioSessionLifecycle.disconnect()`` at
    the start of every round.  Inside that release the CI-V helper stops
    cancel their helper tasks and await them; ``stop_data_watchdog``
    swallows the ``CancelledError`` of that await, which is also how the
    ``CoreRadio.disconnect`` cancel aimed at the loop task arrives there.
    The owner stop still reaches the loop through
    ``CoreRadio._owner_stop_epoch``, which the loop re-reads when the
    release returns.
    """
    await _assert_user_disconnect_ends_loop(helper)


async def test_user_disconnect_at_loop_connect_entry_ends_loop() -> None:
    """A user ``disconnect()`` started as the loop enters ``connect()``
    ends the loop with no new login."""
    await _assert_user_disconnect_ends_loop("connect")


@pytest.mark.parametrize("failure_point", ["startup_readiness"])
async def test_failed_attempt_inside_loop_connect_keeps_the_loop(
    failure_point: str,
) -> None:
    """A failure inside the loop's own connect attempt is one failed round.

    The attempt's teardown runs inside the lifecycle connect task the loop
    awaits.  It must not stop the loop: the loop retries, logs in, and the
    handle still names the same, never-cancelled task.  The identity of the
    failed attempt is retired before the next round.
    """
    server = MockIcomRadio(single_owner=True, keepalive_hold_s=2.0)
    await server.start()
    try:
        radio = _client(server)
        statuses: list[dict] = []
        radio.set_reconnect_status_callback(statuses.append)
        failed_in: list[asyncio.Task[None]] = []
        identity_after_failure: list[object] = []

        def take_injection() -> bool:
            loop = radio._reconnect_task
            if failed_in or loop is None or loop.done():
                return False
            if asyncio.current_task() is not radio._session_lifecycle._connect_task:
                return False
            failed_in.append(loop)
            return True

        class _FailedRound(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                msg = record.getMessage()
                if (
                    failed_in
                    and not identity_after_failure
                    and "Reconnect attempt" in msg
                    and "failed" in msg
                ):
                    identity_after_failure.append(radio.connection_identity)

        handler = _FailedRound(level=logging.WARNING)
        with fast_connect():
            await radio.connect()

            async def readiness(*args: object, **kwargs: object) -> None:
                if failure_point == "startup_readiness" and take_injection():
                    raise RuntimeError("injected startup-readiness failure")

            radio_reconnect.logger.addHandler(handler)
            try:
                with (
                    patch(
                        "rigplane.runtime._control_phase.wait_for_radio_startup_ready",
                        readiness,
                    ),
                ):
                    server.keepalive_silence(at=0.1, for_seconds=3.0)
                    deadline = time.monotonic() + 15.0
                    while not failed_in and time.monotonic() < deadline:
                        await asyncio.sleep(0.02)
                    assert failed_in, ("no failure injected in the loop", statuses)
                    loop_task = failed_in[0]

                    def recovered(seen: list[RadioConnectionState]) -> bool:
                        return (
                            seen[-1] is RadioConnectionState.CONNECTED
                            and bool(statuses)
                            and statuses[-1]["state"] == "connected"
                        )

                    seen = await _states_until(radio, 10.0, recovered)
                    assert recovered(seen), (seen, statuses)
                    assert radio._reconnect_task is loop_task
                    await asyncio.wait_for(loop_task, timeout=5.0)
                    assert not loop_task.cancelled()
                    assert loop_task.cancelling() == 0
                    assert identity_after_failure == [None]
                    await _wait_usable(radio, 5.0)
                    assert radio.connected
                    assert server.session_held is True
                    assert radio._token == server.token
                # From here only the client may end this session. The 2.0 s hold exists for
                # the take-over above; leaving it armed lets a slow runner end the session
                # as a hold expiry before disconnect()'s token-remove arrives.
                server.keepalive_hold_s = _FINAL_PHASE_HOLD_S
                server._arm_keepalive()
                await radio.disconnect()
                # The token-remove is a datagram: wait for the simulator to
                # handle it rather than assuming next-iteration delivery.
                released = await asyncio.wait_for(server.wait_session_released(), 5.0)
                # A client end (never a hold expiry).
                assert released in MockIcomRadio.CLIENT_END_REASONS, released
                assert server.session_held is False
            finally:
                radio_reconnect.logger.removeHandler(handler)
                for task in failed_in:
                    if not task.done():
                        task.cancel()
                        with contextlib.suppress(BaseException):
                            await task
                with contextlib.suppress(Exception):
                    await radio.disconnect()
    finally:
        await server.stop()


async def test_reboot_busy_window_longer_than_reconnect_rounds_recovers(
    sim: MockIcomRadio, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A busy window spanning several refused logins still recovers.

    The reconnect task is pinned to be the SAME task object across the
    busy window: a per-attempt release that stopped the loop would end
    reconnecting inside the window instead of recovering after it.

    ``down_for`` is 3.0 s, not the bench's 0.5 s: the simulator answers
    control pings from any client outside the down window, so a 0.5 s outage
    (0.5 s of ping silence) never trips the 1.5 s packet watchdog and no
    reconnect happens at all.

    The rx codec is operator-forced: it connected once, so a busy answer is
    a held session for it too (MOR-6438). Each refused login is released and
    followed by a fresh one after the busy cooldown, shortened here from 30 s
    to fit several into the window, and the codec stays.
    """
    radio = _client(
        sim,
        audio_codec=AudioCodec.PCM_2CH_16BIT,
        audio_codec_explicit=True,
    )
    monkeypatch.setattr(
        _control_phase.ControlPhaseRuntime, "_STATUS_REJECT_COOLDOWN", 1.0
    )
    statuses: list[dict] = []
    radio.set_reconnect_status_callback(statuses.append)
    with fast_connect():
        await radio.connect()
        try:
            old_token = radio._token
            assert old_token == sim.token
            logins = sim.login_count

            sim.reboot(at=0.1, down_for=3.0, busy_for=4.0)

            # Capture the resident loop's task at the second refusal: the
            # release of the first refused login has already run by then, so
            # the handle is only non-None if that release preserved it.
            await await_until(
                lambda: sim.busy_rejects >= 2,
                timeout=20.0,
                description="a second refused login",
            )
            assert any(s["state"] == "reconnecting" for s in statuses), statuses
            loop_task = radio._reconnect_task
            assert loop_task is not None
            assert not loop_task.done()

            def recovered(seen: list[RadioConnectionState]) -> bool:
                return (
                    seen[-1] is RadioConnectionState.CONNECTED
                    and bool(statuses)
                    and statuses[-1]["state"] == "connected"
                )

            seen = await _states_until(radio, 20.0, recovered)
            assert recovered(seen), seen
            assert radio._reconnect_task is loop_task
            await asyncio.wait_for(loop_task, timeout=5.0)
            assert sim.busy_rejects >= 2, sim.busy_rejects
            assert sim.login_count == logins + sim.busy_rejects + 1
            assert radio.audio_stream_contract.rx_codec is AudioCodec.PCM_2CH_16BIT
            assert statuses[-1]["state"] == "connected", statuses
            await _wait_usable(radio, 5.0)
            assert radio.connected
            assert sim.reboot_count == 1
            assert radio._token == sim.token
            assert radio._token != old_token
            assert await radio.get_freq() == 14_074_000
        finally:
            await radio.disconnect()


@pytest.mark.realtime(reason="real UDP: what arrives at a port the client has left")
@pytest.mark.parametrize("civ_goodbye_lost", [False, True], ids=["civ", "control"])
async def test_unsolicited_civ_stops_when_the_client_disconnects(
    monkeypatch: pytest.MonkeyPatch, civ_goodbye_lost: bool
) -> None:
    """MOR-7078: a radio stops sending once the client has disconnected.

    The simulator went on streaming to the closed client's port, which another
    session on the host may be given next; its reader then saw a sequence jump
    and dropped its own answers.
    """
    mock = MockIcomRadio(unsolicited_civ=True, unsolicited_interval_s=0.02)
    if civ_goodbye_lost:  # only the control session says goodbye
        handle = mock._handle_civ  # noqa: SLF001

        def lose_goodbye(data: bytes, *args: Any) -> None:
            disconnect = len(data) == 0x10 and data[4] == 0x05
            close = len(data) == 0x16 and data[0x15] == 0x00
            if not (disconnect or close):
                handle(data, *args)

        monkeypatch.setattr(mock, "_handle_civ", lose_goodbye)
    await mock.start()
    radio = IcomRadio(
        host="127.0.0.1",
        port=mock.control_port,
        username="testuser",
        password="testpass",
        model="IC-7610",
    )
    try:
        with fast_connect():
            await radio.connect()
        await await_until(
            lambda: mock.unsolicited_sent > 0, description="the stream is running"
        )
        await radio.disconnect()
        sent = mock.unsolicited_sent
        await asyncio.sleep(0.2)  # ten cadences
        assert mock.unsolicited_sent == sent
    finally:
        await mock.stop()


@pytest.mark.realtime(reason="real UDP: a marker still due when the client leaves")
async def test_a_delayed_open_marker_is_not_sent_after_the_client_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock = MockIcomRadio(open_marker_delay_s=1.0)
    await mock.start()
    radio = IcomRadio(
        host="127.0.0.1",
        port=mock.control_port,
        username="testuser",
        password="testpass",
        model="IC-7610",
    )
    sent_to_civ: list[bytes] = []
    send = mock._send  # noqa: SLF001

    def spy(proto: Any, packet: bytes, addr: tuple[str, int], port: str) -> None:
        if port == "civ":
            sent_to_civ.append(packet)
        send(proto, packet, addr, port)

    try:
        with fast_connect():
            await radio.connect()
        await radio.disconnect()
        monkeypatch.setattr(mock, "_send", spy)
        await asyncio.sleep(1.2)  # past the marker's due time
        assert sent_to_civ == []
    finally:
        await mock.stop()
