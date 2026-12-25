"""MOR-6437: "Stop trying" / "Try again" while the radio is busy.

The stop is a fact of the server: ``POST /api/v1/radio/disconnect`` ends every
login loop, ``POST /api/v1/radio/connect`` makes one login, and
``connection.session.operatorStop`` tells every open page the same state.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from rigplane.core._bounded_queue import BoundedQueue
from rigplane.core.exceptions import DiscoveryTimeout
from rigplane.radio import IcomRadio
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.runtime._control_phase import ControlPhaseRuntime, _StatusBusyReject
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.state_schema import ConnectionSessionPublic

from rigplane_testkit.icom import MockIcomRadio

from _perf_helpers import fast_connect
from test_mor6111_outage_keeps_sockets import _attach, _radio_answers, _spy_revokes
from test_web_server_coverage import _FakeWriter, _response_json

_RETRY_PERIOD_S = ControlPhaseRuntime._STATUS_REJECT_COOLDOWN


def _session(operator_stop: str | None) -> dict[str, Any]:
    return {"busy": False, "retryInSeconds": None, "operatorStop": operator_stop}


async def _post(server: WebServer, action: str) -> tuple[int, dict[str, Any]]:
    writer = _FakeWriter()
    await server._handle_radio_control(f"/api/v1/radio/{action}", writer)  # type: ignore[arg-type]
    return _response_json(writer)


def _served_session(server: WebServer) -> dict[str, Any]:
    """``connection.session`` of the public state every page reads."""
    session = server._build_public_state_for_delivery()[1]["connection"]["session"]
    ConnectionSessionPublic.model_validate(session)
    return dict(session)


def _open_page(server: WebServer) -> tuple[BoundedQueue[dict[str, Any]], dict]:
    queue: BoundedQueue[dict[str, Any]] = BoundedQueue(maxsize=100)
    baseline = server.register_control_event_queue(queue)
    return queue, baseline["data"]["connection"]["session"]


def _pushed_stops(queue: BoundedQueue[dict[str, Any]]) -> list[str | None]:
    """Every ``operatorStop`` this page was sent, in order."""
    stops: list[str | None] = []
    while not queue.empty():
        message = queue.get_nowait()
        if message.get("type") != "state_update":
            continue
        frame = message["data"]
        body = frame.get("data") or frame.get("changed") or {}
        session = body.get("connection", {}).get("session")
        if session is not None:
            stops.append(session["operatorStop"])
    return stops


class _LanLogins:
    """A real ``IcomRadio`` whose single login attempt is scripted."""

    def __init__(self) -> None:
        self.radio = IcomRadio("127.0.0.1", model="IC-7610", auto_reconnect=True)
        self.attempts = 0
        self.answer: Callable[[], Awaitable[None]] = self.refuse
        self.radio._control_phase._connect_once = self._login  # type: ignore[method-assign]
        self.server = WebServer(self.radio, WebConfig(port=0))
        self.radio.set_state_change_callback(self.server._on_radio_state_change)

    async def _login(self) -> None:
        self.attempts += 1
        # The real ``_connect_once`` resets both before anything can raise.
        self.radio._last_status_error = 0
        self.radio._last_auth_error = 0
        self.radio._conn_state = RadioConnectionState.CONNECTING
        await self.answer()

    async def refuse(self) -> None:
        raise _StatusBusyReject("status busy reject")

    def start(self, loop: str) -> asyncio.Task[None]:
        """Start one of the three loops that wait out a busy radio."""
        radio = self.radio
        if loop == "first_connect":
            return asyncio.create_task(radio.connect())
        radio._has_connected_once = True
        radio._session_lifecycle._connected_once = True
        if loop == "data_path_recovery":
            return asyncio.create_task(radio.soft_reconnect())
        radio._conn_state = RadioConnectionState.RECONNECTING
        radio._reconnect_task = asyncio.create_task(radio._reconnect_loop())
        return radio._reconnect_task

    async def wait_busy(self) -> None:
        await await_until(
            lambda: (
                self.radio.startup_busy_hold_event.is_set()
                and (self.radio.startup_busy_hold_retry_in_seconds or 0) > 0
            ),
            description="the busy wait",
        )


@pytest.fixture
async def lan() -> AsyncGenerator[_LanLogins, None]:
    logins = _LanLogins()
    yield logins
    await logins.radio.disconnect()
    await logins.server.stop()


_LOOPS = ("first_connect", "reconnect_loop", "data_path_recovery")


@pytest.mark.timeout(30)
@pytest.mark.parametrize("loop", _LOOPS)
async def test_no_login_follows_a_stop(
    loop: str, lan: _LanLogins, virtual_clock: VirtualClock
) -> None:
    task = lan.start(loop)
    try:
        await lan.wait_busy()
        assert lan.attempts == 1
        waiting = _served_session(lan.server)
        assert waiting["busy"] is True
        assert waiting["operatorStop"] is None

        status, body = await _post(lan.server, "disconnect")

        assert (status, body) == (200, {"status": "disconnected"})
        assert _served_session(lan.server) == _session("stopped")
        await virtual_clock.elapse(4 * _RETRY_PERIOD_S)
        assert lan.attempts == 1
        assert lan.radio.conn_state is RadioConnectionState.DISCONNECTED
        assert _served_session(lan.server) == _session("stopped")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.timeout(30)
@pytest.mark.parametrize("loop", _LOOPS)
async def test_try_again_on_a_busy_radio_makes_one_login_and_stays_stopped(
    loop: str, lan: _LanLogins, virtual_clock: VirtualClock
) -> None:
    task = lan.start(loop)
    try:
        await lan.wait_busy()
        await _post(lan.server, "disconnect")
        during: list[dict[str, Any]] = []

        async def refuse_and_look() -> None:
            during.append(_served_session(lan.server))
            await lan.refuse()

        lan.answer = refuse_and_look

        status, body = await _post(lan.server, "connect")

        assert status == 409
        assert body["error"] == "radio_session_busy"
        assert during == [_session("connecting")]
        assert _served_session(lan.server) == _session("still_busy")
        health = lan.server._build_radio_health()
        assert health["likelyCause"] == "operator_disconnected"
        await virtual_clock.elapse(4 * _RETRY_PERIOD_S)
        assert lan.attempts == 2
        assert _served_session(lan.server) == _session("still_busy")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.timeout(30)
async def test_try_again_on_a_silent_radio_makes_one_attempt_and_stays_stopped(
    lan: _LanLogins, virtual_clock: VirtualClock
) -> None:
    task = lan.start("first_connect")
    try:
        await lan.wait_busy()
        await _post(lan.server, "disconnect")

        async def silent() -> None:
            raise DiscoveryTimeout("no answer")

        lan.answer = silent

        status, _body = await _post(lan.server, "connect")

        assert status == 500
        await virtual_clock.elapse(4 * _RETRY_PERIOD_S)
        assert lan.attempts == 2
        assert _served_session(lan.server) == _session("stopped")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.timeout(30)
async def test_every_page_sees_the_stop_and_the_retry(
    lan: _LanLogins, virtual_clock: VirtualClock
) -> None:
    """One page presses; an open one is pushed the state, a new one starts in it."""
    task = lan.start("first_connect")
    try:
        await lan.wait_busy()
        first, _ = _open_page(lan.server)
        second, session = _open_page(lan.server)
        assert session["operatorStop"] is None

        await _post(lan.server, "disconnect")
        await virtual_clock.elapse(1.0)
        assert _pushed_stops(first)[-1:] == ["stopped"]
        assert _pushed_stops(second)[-1:] == ["stopped"]
        _third, session = _open_page(lan.server)
        assert session == _session("stopped")
        _pushed_stops(second)

        async def slow_refusal() -> None:
            await asyncio.sleep(2.0)
            await lan.refuse()

        lan.answer = slow_refusal
        retry = asyncio.create_task(_post(lan.server, "connect"))
        await virtual_clock.elapse(1.0)
        assert _pushed_stops(second)[-1:] == ["connecting"]
        await virtual_clock.elapse(2.0)
        assert (await retry)[0] == 409
        await virtual_clock.elapse(1.0)
        assert _pushed_stops(second)[-1:] == ["still_busy"]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.timeout(30)
async def test_a_connect_without_a_stop_reports_no_operator_stop(
    lan: _LanLogins,
) -> None:
    async def lost() -> None:
        raise ConnectionError("no route")

    lan.answer = lost
    status, _body = await _post(lan.server, "connect")
    assert status == 500
    assert _served_session(lan.server) == _session(None)


@pytest.mark.timeout(30)
async def test_try_again_logs_in_once_the_radio_is_free() -> None:
    """Simulator, real client stack: stop during the hold, then try again."""
    sim = MockIcomRadio(single_owner=True, keepalive_hold_s=3600.0)
    await sim.start()
    sim._busy_until = float("inf")
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model="IC-7610",
        auto_reconnect=True,
    )
    server = WebServer(radio, WebConfig(port=0))
    try:
        with fast_connect():
            first = asyncio.create_task(radio.connect())
            await await_until(
                radio.startup_busy_hold_event.is_set, description="the busy wait"
            )
            await _post(server, "disconnect")
            await asyncio.gather(first, return_exceptions=True)
            assert sim.login_count == 1

            sim._busy_until = 0.0
            status, body = await _post(server, "connect")

            assert (status, body) == (200, {"status": "connecting"})
            assert sim.login_count == 2
            assert radio.connected
            assert _served_session(server) == _session(None)
    finally:
        await radio.disconnect()
        await server.stop()
        await sim.stop()


@pytest.mark.timeout(30)
async def test_try_again_after_a_startup_hold_runs_the_owed_startup_fetches() -> None:
    """The one-time fetches ran against the held radio; the late login owes them."""
    radio = MagicMock(spec=IcomRadio)
    radio.connected = False
    radio.radio_ready = False
    radio.conn_state = RadioConnectionState.DISCONNECTED
    radio.disconnect = AsyncMock()
    radio.connect = AsyncMock()
    server = WebServer(None, WebConfig(port=0))
    server._radio = radio
    server.finish_startup_busy_hold = AsyncMock()  # type: ignore[method-assign]
    server._served_with_startup_busy_hold = True
    await _post(server, "disconnect")
    status, _body = await _post(server, "connect")
    assert status == 200
    await asyncio.gather(*server._bg_tasks, return_exceptions=True)
    server.finish_startup_busy_hold.assert_awaited_once_with()


@pytest.mark.timeout(30)
@pytest.mark.parametrize("loop", _LOOPS)
async def test_stop_and_try_again_on_a_busy_radio_end_no_client_key(
    loop: str,
    lan: _LanLogins,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The radio told this generation nothing (MOR-6111), so no key ends."""
    store = lan.server.command_state_store
    lan.radio._state_store = store
    task = lan.start(loop)
    try:
        await lan.wait_busy()
        revokes = _spy_revokes(lan.server, monkeypatch)
        _, ticket = _attach(lan.server, "page")
        _open_page(lan.server)
        before = store.provider_generation

        for action in ("disconnect", "connect", "disconnect"):
            await _post(lan.server, action)
            await virtual_clock.elapse(1.0)
            lan.server._controller.validate(ticket)

        assert store.provider_generation > before
        assert revokes == []

        _radio_answers(store)
        await _post(lan.server, "disconnect")
        assert revokes == ["revoked"]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.timeout(30)
async def test_a_radio_switch_reports_no_stop_until_the_new_radio_is_up() -> None:
    """Pro switches by ending this Core and starting one for the new radio.

    Only ``/api/v1/radio/disconnect`` is a stop; the link closed by a Core that
    is shutting down is not one, so no page is ever told "stopped".
    """
    served: list[dict[str, Any]] = []
    pushed: list[str | None] = []
    for _radio in ("old", "new"):
        sim = MockIcomRadio(single_owner=True, keepalive_hold_s=3600.0)
        await sim.start()
        radio = IcomRadio(
            "127.0.0.1",
            port=sim.control_port,
            username="testuser",
            password="testpass",
            model="IC-7610",
        )
        server = WebServer(radio, WebConfig(port=0))
        radio.set_state_change_callback(server._on_radio_state_change)
        page, session = _open_page(server)
        served.append(session)
        try:
            with fast_connect():
                login = asyncio.create_task(radio.connect())
                while not login.done():
                    served.append(_served_session(server))
                    await asyncio.sleep(0)
                await login
            assert radio.connected
            served.append(_served_session(server))
        finally:
            await radio.disconnect()
            served.append(_served_session(server))
            server._broadcast_state_update()
            pushed += _pushed_stops(page)
            await server.stop()
            await sim.stop()
    assert all(session == _session(None) for session in served)
    assert set(pushed) <= {None}
