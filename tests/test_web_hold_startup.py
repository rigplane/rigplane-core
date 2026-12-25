"""MOR-3363: ``rigplane web`` comes up when the first connect lands in the hold.

The recorded IC-7610 allocated its session but never answered the
``0x19 00`` identity read, so the radio sat at
``connected=False, radio_ready=False, control_connected=True`` with a
``NO_RESPONSE`` identity. The bundled rigctld's start-up check aborted
the whole process before the web listener ever bound.

The simulator (``rigplane_testkit/icom/simulator.py``) cannot stage
this: it always answers ``0x19 0x00`` with its model id and offers no
knob to withhold that answer, and the simulator is another lane's. So
these tests use a narrow fake carrying exactly the field state the
start-up check reads, started in the order ``cli: _cmd_web`` uses
(bundled rigctld first, web server second).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import pytest

from rigplane.core.exceptions import DiscoveryTimeout
from rigplane.core.radio_protocol import RadioIdentity, RadioIdentityStatus
from rigplane.radio_state import RadioState
from rigplane.rigctld.contract import RigctldConfig, RigctldResponse
from rigplane.rigctld.server import RigctldServer
from rigplane.runtime import session_lifecycle as session_lifecycle_module
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.runtime.session_lifecycle import (
    AttemptOutcome,
    AttemptResult,
    CoreRadioSessionLifecycle,
    LifecycleState,
)
from rigplane.web.state_schema import RadioHealthPublic
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.runtime.startup_checks import assert_radio_startup_ready
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web.web_startup import (
    attach_managed_tx_composition,
    prepare_managed_tx_observation_generation,
)
from rigplane.web.radio_poller import RadioPoller
from rigplane.web.server import WebConfig, WebServer


class _HoldRadio:
    """A LAN radio whose first connect landed in the identity hold.

    The session is allocated (control connected) but the identity read
    never answered, so the radio is neither connected nor ready while a
    real ``NO_RESPONSE`` identity owns the link — the state the web
    gate already serves through (``web_startup: _serve_with_identity_pending``).
    """

    backend_id = "rigplane"
    model = "FAKE-HOLD"
    capabilities: set[str] = set()

    def __init__(self) -> None:
        self.connected = False
        self.control_connected = True
        self.radio_ready = False
        self.connection_identity = RadioIdentity(
            status=RadioIdentityStatus.NO_RESPONSE,
            expected_model="IC-7610",
        )
        self.radio_state = RadioState()

    def supports_command(self, _command: str) -> bool:
        return False


class _HoldHandler:
    """Answers the way the held radio does: refused until ready."""

    def __init__(self, radio: _HoldRadio) -> None:
        self._radio = radio

    async def execute(self, _cmd: object, **_kwargs: object) -> RigctldResponse:
        if not self._radio.radio_ready:
            raise ConnectionError("radio is not ready")
        return RigctldResponse(values=["14074000"], error=0)


def _web_config() -> WebConfig:
    return WebConfig(
        host="127.0.0.1",
        port=0,
        discovery=False,
        await_initial_state=True,
    )


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    try:
        writer.close()
        await writer.wait_closed()
    except Exception:
        pass


async def _get_readyz(server: WebServer) -> tuple[int, dict[str, Any]]:
    """GET /readyz over a real socket: status code plus the JSON body."""

    assert server._server is not None
    host, port = server._server.sockets[0].getsockname()[:2]
    reader, writer = await asyncio.open_connection(host, port)
    try:
        writer.write(
            b"GET /readyz HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
        )
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(65536), timeout=5.0)
    finally:
        await _close_writer(writer)
    head, _, body = raw.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), json.loads(body.decode())


async def _rigctld_line(rig: RigctldServer, line: bytes) -> bytes:
    """Send one command line to the rigctld listener; return its answer."""

    assert rig._server is not None
    host, port = rig._server.sockets[0].getsockname()[:2]
    reader, writer = await asyncio.open_connection(host, port)
    try:
        writer.write(line)
        await writer.drain()
        return await asyncio.wait_for(reader.read(4096), timeout=5.0)
    finally:
        await _close_writer(writer)


@pytest.mark.asyncio
async def test_web_and_bundled_rigctld_come_up_against_identity_hold() -> None:
    """The MOR-3363 composition: hold-state radio, both servers listen."""

    radio = _HoldRadio()
    rig = RigctldServer(
        radio,
        RigctldConfig(host="127.0.0.1", port=0),
        _handler=_HoldHandler(radio),
        allow_not_ready=True,
    )
    # The bundled seat starts first, exactly as ``cli: _cmd_web`` does —
    # this is the call that aborted the whole process with
    # "rigctld startup aborted: radio is not ready ...".
    await rig.start()
    assert rig._server is not None

    server = WebServer(radio, _web_config())
    fake_poller = MagicMock(
        drain_tx_safety_commands=AsyncMock(),
        select_vfo_a_on_connect=AsyncMock(),
    )
    try:
        with patch("rigplane.web.web_startup.RadioPoller", return_value=fake_poller):
            await server.start()
        assert server._server is not None
        # The web gate released through the identity-pending branch, the
        # same branch a serial hold takes — not through the abort.
        assert server._served_with_silent_link is True

        status, payload = await _get_readyz(server)
        assert status == 503
        assert payload == {"status": "not_ready", "radioReady": False}

        # The bundled rigctld listens; the fake handler refuses `f` while
        # the radio is not ready, which the server maps to an error RPRT.
        assert await _rigctld_line(rig, b"f\n") == b"RPRT -6\n"

        # The hold resolves the way the LAN re-read does (an acceptable
        # identity answer reaches `radio.py: _finish_lan_identity_completion`;
        # staged here by hand): the exact check that aborted start-up now
        # passes, rigctld serves normally, and /readyz reports ready honestly.
        radio.connected = True
        radio.radio_ready = True
        assert_radio_startup_ready(radio, component="rigctld startup")
        assert await _rigctld_line(rig, b"f\n") == b"14074000\n"
        status, payload = await _get_readyz(server)
        assert status == 200
        assert payload == {"status": "ready", "radioReady": True}
    finally:
        await server.stop()
        await rig.stop()


class _BusyRadio:
    """A LAN radio whose first connect waits out a busy reject.

    Reports the start-up busy hold through the public CoreRadio surface
    (``startup_busy_hold_event`` / ``startup_busy_hold_retry_in_seconds``)
    until the test grants the session; ``__aenter__`` blocks the way the
    resident first connect does, so a managed session enter plus a web
    server can be staged around it exactly as ``cli: _cmd_web`` does.
    """

    backend_id = "rigplane"
    # Borrows the IC-7610 profile so /api/v1/state serves; the hold
    # behaviour itself is staged by hand below.
    model = "IC-7610"
    capabilities: set[str] = set()

    def __init__(self, *, retry_in_seconds: float | None = 30.0) -> None:
        self.connected = False
        self.control_connected = False
        self.radio_ready = False
        # Production ``CoreRadio.connect`` reports CHECKING before the
        # lifecycle's first attempt, so a busy hold always reads CHECKING
        # here until the grant lands.
        self.connection_identity: RadioIdentity | None = RadioIdentity(
            status=RadioIdentityStatus.CHECKING,
            expected_model="IC-7610",
        )
        self.radio_state = RadioState()
        self.startup_busy_hold_event = asyncio.Event()
        self.startup_busy_hold_event.set()
        self._retry_in_seconds: float | None = retry_in_seconds
        self._grant = asyncio.Event()
        self._give_up: BaseException | None = None
        self.enter_calls = 0
        self.exit_calls = 0
        self.fetch_initial_state_calls = 0

    @property
    def startup_busy_hold_retry_in_seconds(self) -> float | None:
        if not self.startup_busy_hold_event.is_set():
            return None
        return self._retry_in_seconds

    def supports_command(self, _command: str) -> bool:
        return False

    async def _fetch_initial_state(self) -> None:
        self.fetch_initial_state_calls += 1

    async def actuate(self, _token: Any, _operation: Any, *, is_current: Any) -> Any:
        """Minimal managed-TX actuator surface (mirrors the CLI busy fake)."""

        from rigplane.runtime.managed_tx_state import ActuationResult

        return ActuationResult.ACCEPTED if is_current() else ActuationResult.REJECTED

    async def set_ptt(self, _on: bool) -> None:
        raise AssertionError("raw PTT must be replaced before connect")

    def grant(self) -> None:
        """Grant the session: the hold clears and the radio becomes ready."""

        self._grant.set()

    def give_up(self, error: BaseException) -> None:
        """End the hold in the give-up error, the way the 600 s cap does."""

        self._give_up = error
        self._grant.set()

    async def __aenter__(self) -> "_BusyRadio":
        self.enter_calls += 1
        await self._grant.wait()
        self.startup_busy_hold_event.clear()
        if self._give_up is not None:
            raise self._give_up
        self.connected = True
        self.control_connected = True
        self.radio_ready = True
        # Models CoreRadio.connect() -> _complete_connect: the granted
        # connect completes in the radio layer, which owns the one initial
        # fetch; the web late completion (finish_startup_busy_hold) only
        # reacquires its web-epoch facts and never fetches (MOR-4382).
        await self._fetch_initial_state()
        self.connection_identity = RadioIdentity(
            status=RadioIdentityStatus.VERIFIED,
            expected_model="IC-7610",
            answered_model="IC-7610",
        )
        return self

    async def __aexit__(self, *exc: object) -> bool:
        self.exit_calls += 1
        return False

    async def disconnect(self) -> None:
        """Owner teardown: the link drops and the busy hold ends with it.

        Mirrors the lifecycle teardown, which clears the start-up hold
        on DISCONNECTED — an operator disconnect during the hold ends
        the hold.
        """

        self.startup_busy_hold_event.clear()
        self.connected = False
        self.control_connected = False
        self.radio_ready = False
        self.conn_state = RadioConnectionState.DISCONNECTED

    async def connect(self) -> None:
        """Owner connect: the hold ends and the ready station comes back."""

        self.startup_busy_hold_event.clear()
        self.connected = True
        self.control_connected = True
        self.radio_ready = True
        self.conn_state = RadioConnectionState.CONNECTED
        self.connection_identity = RadioIdentity(
            status=RadioIdentityStatus.VERIFIED,
            expected_model="IC-7610",
            answered_model="IC-7610",
        )


class _BusyHandler:
    """Answers the way the busy-held radio does: refused until ready."""

    def __init__(self, radio: _BusyRadio) -> None:
        self._radio = radio

    async def execute(self, _cmd: object, **_kwargs: object) -> RigctldResponse:
        if not self._radio.radio_ready:
            raise ConnectionError("radio is not ready")
        return RigctldResponse(values=["14074000"], error=0)


async def _get_json(server: WebServer, path: str) -> tuple[int, dict[str, Any]]:
    """GET a JSON route over a real socket: status code plus the body."""

    assert server._server is not None
    host, port = server._server.sockets[0].getsockname()[:2]
    reader, writer = await asyncio.open_connection(host, port)
    try:
        writer.write(
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode()
        )
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(-1), timeout=10.0)
    finally:
        await _close_writer(writer)
    head, _, body = raw.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), json.loads(body.decode())


def _busy_poller() -> MagicMock:
    """A poller double shaped like the real RadioPoller for the busy rows.

    A spec mock passes the ``isinstance`` checks the late-connect
    completion uses, so granting the hold exercises the same completion
    the production poller gets (initial-state fetch, VFO-A select).
    """

    poller = MagicMock(spec=RadioPoller)
    poller.drain_tx_safety_commands = AsyncMock()
    poller.select_vfo_a_on_connect = AsyncMock()
    poller.reset_vfo_session = MagicMock()
    poller._seed_scan_facts_at_connect = MagicMock()
    poller._initial_fetch_done = asyncio.Event()
    poller._initial_fetch_done.set()
    return poller


async def _start_busy_stack(
    radio: _BusyRadio, poller: MagicMock
) -> tuple[RigctldServer, WebServer, int]:
    """Start the bundled rigctld first, then the web server, like _cmd_web.

    Returns the rigctld server, the web server and the rigctld port, with
    ``_runtime_rigctld_addr`` recorded the way ``cli: _cmd_web`` records
    it right after the rigctld bind.
    """

    rig = RigctldServer(
        radio,
        RigctldConfig(host="127.0.0.1", port=0),
        _handler=_BusyHandler(radio),
        allow_not_ready=True,
    )
    await rig.start()
    assert rig._server is not None
    rig_port = int(rig._server.sockets[0].getsockname()[1])
    server = WebServer(radio, _web_config())
    with patch("rigplane.web.web_startup.RadioPoller", return_value=poller):
        await server.start()
    assert server._server is not None
    server._runtime_rigctld_addr = f"127.0.0.1:{rig_port}"
    return rig, server, rig_port


class _OperableRadio:
    """A LAN radio that is up and ready, with owner connect/disconnect.

    Stands in for a normal post-start station: connected, ready and
    VERIFIED, so the runtime serves the ready values until the test
    drives an operator disconnect (HTTP or WS) or a backend-side link
    loss (``lose_link``, which never touches the operator mark).
    """

    backend_id = "rigplane"
    model = "IC-7610"
    capabilities: set[str] = set()

    def __init__(self) -> None:
        self.connected = True
        self.control_connected = True
        self.radio_ready = True
        self.conn_state = RadioConnectionState.CONNECTED
        self.connection_identity: RadioIdentity | None = RadioIdentity(
            status=RadioIdentityStatus.VERIFIED,
            expected_model="IC-7610",
            answered_model="IC-7610",
        )
        self.radio_state = RadioState()

    def supports_command(self, _command: str) -> bool:
        return False

    async def disconnect(self) -> None:
        self.connected = False
        self.control_connected = False
        self.radio_ready = False
        self.conn_state = RadioConnectionState.DISCONNECTED

    async def connect(self) -> None:
        self.connected = True
        self.control_connected = True
        self.radio_ready = True
        self.conn_state = RadioConnectionState.CONNECTED

    def lose_link(self) -> None:
        """Drop the link the way the backend does — no operator action."""

        self.connected = False
        self.control_connected = False
        self.radio_ready = False
        self.conn_state = RadioConnectionState.DISCONNECTED


class _BlockingConnectRadio(_OperableRadio):
    """An operable radio whose next connect blocks until released (MOR-3452).

    Reports ``conn_state`` CONNECTING while parked, the way a resident
    ``CoreRadio.connect()`` looks during its retry/cooldown wait, so a
    test can read the runtime while an operator connect is in flight.
    """

    def __init__(self) -> None:
        super().__init__()
        self.connect_entered = asyncio.Event()
        self.release_connect = asyncio.Event()

    async def connect(self) -> None:
        self.connected = False
        self.control_connected = False
        self.radio_ready = False
        self.conn_state = RadioConnectionState.CONNECTING
        self.connect_entered.set()
        await self.release_connect.wait()
        await super().connect()


class _RefusingConnectRadio(_OperableRadio):
    """An operable radio whose connect always fails (MOR-3452 round 2).

    Stays down with ``conn_state`` DISCONNECTED, the way a refused login
    leaves the radio after ``CoreRadio.connect()`` raises.
    """

    async def connect(self) -> None:
        raise RuntimeError("login refused")


async def _start_operable_stack(
    radio: _OperableRadio,
) -> tuple[RigctldServer, WebServer, int]:
    """Start the bundled rigctld first, then the web server, like _cmd_web."""

    rig = RigctldServer(
        radio,
        RigctldConfig(host="127.0.0.1", port=0),
        _handler=_BusyHandler(radio),  # type: ignore[arg-type]
        allow_not_ready=True,
    )
    await rig.start()
    assert rig._server is not None
    rig_port = int(rig._server.sockets[0].getsockname()[1])
    # No initial-state wait: the poller is a double, so no radio field
    # ever arrives and the acquisition gate would idle until timeout.
    config = WebConfig(
        host="127.0.0.1",
        port=0,
        discovery=False,
        await_initial_state=False,
    )
    server = WebServer(radio, config)  # type: ignore[arg-type]
    with patch("rigplane.web.web_startup.RadioPoller", return_value=_busy_poller()):
        await server.start()
    assert server._server is not None
    server._runtime_rigctld_addr = f"127.0.0.1:{rig_port}"
    return rig, server, rig_port


async def _post_empty(server: WebServer, path: str) -> tuple[int, dict[str, Any]]:
    """POST with an empty body over a real socket: status plus JSON body."""

    assert server._server is not None
    host, port = server._server.sockets[0].getsockname()[:2]
    reader, writer = await asyncio.open_connection(host, port)
    try:
        writer.write(
            f"POST {path} HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            "Content-Length: 0\r\n"
            "Connection: close\r\n\r\n".encode()
        )
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(-1), timeout=10.0)
    finally:
        await _close_writer(writer)
    head, _, body = raw.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), json.loads(body.decode())


async def _post_json(
    server: WebServer, path: str, payload: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """POST a JSON body over a real socket: status plus JSON body."""

    assert server._server is not None
    data = json.dumps(payload).encode()
    host, port = server._server.sockets[0].getsockname()[:2]
    reader, writer = await asyncio.open_connection(host, port)
    try:
        writer.write(
            f"POST {path} HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(data)}\r\n"
            "Connection: close\r\n\r\n".encode()
            + data
        )
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(-1), timeout=10.0)
    finally:
        await _close_writer(writer)
    head, _, body = raw.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), json.loads(body.decode())


@pytest.mark.asyncio
async def test_web_serves_session_busy_during_startup_busy_hold() -> None:
    """MOR-3391 part 2: HTTP is up while the first connect waits out a busy.

    The bundled rigctld binds first (refusing commands while the radio is
    not ready), the web gate releases through the busy branch — without
    the silent-link mark, so health must not blame a powered-off radio —
    and the wire reports the busy session: /readyz 503 with the exact
    busy body, connection.session busy with a retry number, /api/v1/runtime
    with rigctld enabled at its bound address.
    """

    radio = _BusyRadio()
    poller = _busy_poller()
    rig, server, rig_port = await _start_busy_stack(radio, poller)
    try:
        assert server._served_with_silent_link is False
        assert poller.start.called

        assert await _rigctld_line(rig, b"f\n") == b"RPRT -6\n"

        status, payload = await _get_json(server, "/readyz")
        assert status == 503
        assert payload == {
            "status": "not_ready",
            "radioReady": False,
            "reason": "session_busy",
            "retryInSeconds": 30.0,
        }

        status, payload = await _get_json(server, "/api/v1/info")
        assert status == 200
        assert payload["proto"] == 1
        assert payload["connection"]["rigConnected"] is False
        assert payload["connection"]["session"] == {
            "busy": True,
            "retryInSeconds": 30.0,
            "operatorStop": None,
        }

        status, payload = await _get_json(server, "/api/v1/runtime")
        assert status == 200
        assert payload["rigctld"] == {
            "enabled": True,
            "address": f"127.0.0.1:{rig_port}",
        }

        status, payload = await _get_json(server, "/api/v1/state")
        assert status == 200
        assert payload["radioHealth"]["likelyCause"] != "radio_powered_off_likely"
    finally:
        await server.stop()
        await rig.stop()


@pytest.mark.asyncio
async def test_runtime_reports_busy_session_during_startup_busy_hold() -> None:
    """MOR-3450: /api/v1/runtime names the held session, not a missing radio.

    During the hold the runtime must report the held session honestly:
    ``station.readiness`` and the health ``likelyCause`` are
    ``radio_session_busy``, the health readiness is the bounded-wait
    literal (``recovering``, not ``stalled``), and the station message
    says the radio may still be closing the previous session and names
    the retry in seconds. /readyz and /api/v1/info stay exactly as
    #4176 left them.
    """

    radio = _BusyRadio()
    poller = _busy_poller()
    rig, server, _rig_port = await _start_busy_stack(radio, poller)
    try:
        status, payload = await _get_json(server, "/api/v1/runtime")
        assert status == 200
        station = payload["station"]
        assert station["readiness"] == "radio_session_busy"
        assert station["health"]["likelyCause"] == "radio_session_busy"
        assert station["health"]["readiness"] == "recovering"
        assert station["message"] == (
            "The radio may still be closing the previous session; reconnecting in 30 s."
        )

        status, payload = await _get_json(server, "/readyz")
        assert status == 503
        assert payload == {
            "status": "not_ready",
            "radioReady": False,
            "reason": "session_busy",
            "retryInSeconds": 30.0,
        }

        status, payload = await _get_json(server, "/api/v1/info")
        assert status == 200
        assert payload["connection"]["session"] == {
            "busy": True,
            "retryInSeconds": 30.0,
            "operatorStop": None,
        }
    finally:
        await server.stop()
        await rig.stop()


@pytest.mark.asyncio
async def test_a_silent_radio_is_not_reported_in_use() -> None:
    """MOR-6463: the hold without a retry number is unanswered discovery.

    Nothing answered "busy", so no surface may say the radio is in use;
    it is only not ready yet.
    """
    radio = _BusyRadio(retry_in_seconds=None)
    rig, server, _rig_port = await _start_busy_stack(radio, _busy_poller())
    try:
        status, payload = await _get_json(server, "/readyz")
        assert status == 503
        assert payload == {"status": "not_ready", "radioReady": False}

        _status, payload = await _get_json(server, "/api/v1/info")
        assert payload["connection"]["session"] == {
            "busy": False,
            "retryInSeconds": None,
            "operatorStop": None,
        }

        _status, payload = await _get_json(server, "/api/v1/runtime")
        station = payload["station"]
        assert station["readiness"] != "radio_session_busy"
        assert station["health"]["likelyCause"] != "radio_session_busy"
    finally:
        await server.stop()
        await rig.stop()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_runtime_returns_to_ready_after_busy_grant(
    virtual_clock: VirtualClock,
) -> None:
    """MOR-3450: the runtime returns to the normal ready values after the grant."""

    from rigplane.cli import _ManagedTxRadioSession

    radio = _BusyRadio()
    poller = _busy_poller()
    rig, server, _rig_port = await _start_busy_stack(radio, poller)
    composition = create_autospec(ManagedTxComposition, instance=True)
    session = _ManagedTxRadioSession(radio, composition)
    enter_task = asyncio.ensure_future(session.__aenter__())
    try:
        await await_until(
            lambda: radio.enter_calls > 0,
            description="managed session to enter the busy-held radio",
        )
        assert radio.enter_calls == 1

        radio.grant()
        await await_until(
            lambda: enter_task.done(),
            description="managed session enter to complete after the grant",
        )
        entered = await enter_task
        assert entered is radio
        await server.finish_startup_busy_hold()

        status, payload = await _get_json(server, "/api/v1/runtime")
        assert status == 200
        station = payload["station"]
        assert station["readiness"] == "ready_with_radio"
        assert station["health"]["readiness"] == "ready"
        assert station["health"]["likelyCause"] == "unknown"
    finally:
        if not enter_task.done():
            enter_task.cancel()
            try:
                await enter_task
            except asyncio.CancelledError:
                pass
        await session.shutdown()
        await radio.__aexit__(None, None, None)
        await server.stop()
        await rig.stop()


@pytest.mark.asyncio
async def test_runtime_after_operator_disconnect_during_hold() -> None:
    """MOR-3452: an operator disconnect during the hold reports the operator.

    Disconnecting during the hold ends the hold (the busy surface clears
    and the radio rests DISCONNECTED without ever having connected), so
    the runtime must report the operator disconnect — ``likelyCause``
    ``operator_disconnected``, health readiness ``idle`` and station
    readiness ``operator_disconnected`` — not the busy hold and not a
    network loss.
    """

    radio = _BusyRadio()
    poller = _busy_poller()
    rig, server, _rig_port = await _start_busy_stack(radio, poller)
    try:
        status, payload = await _get_json(server, "/api/v1/runtime")
        assert status == 200
        assert payload["station"]["readiness"] == "radio_session_busy"

        status, body = await _post_empty(server, "/api/v1/radio/disconnect")
        assert status == 200
        assert body == {"status": "disconnected"}

        status, payload = await _get_json(server, "/api/v1/runtime")
        assert status == 200
        station = payload["station"]
        health = station["health"]
        assert health["radioLink"] == "disconnected"
        assert health["likelyCause"] == "operator_disconnected"
        assert health["readiness"] == "idle"
        assert station["readiness"] == "operator_disconnected"
        assert station["message"] == "Disconnected by the operator."
        assert "severity" not in health
    finally:
        await server.stop()
        await rig.stop()


@pytest.mark.asyncio
async def test_runtime_reports_operator_disconnect_after_http_disconnect() -> None:
    """MOR-3452: an operator disconnect is not a network loss or a missing radio.

    After a normal start, ``POST /api/v1/radio/disconnect`` must move
    ``/api/v1/runtime`` to the operator values — ``likelyCause``
    ``operator_disconnected``, health readiness ``idle``, station
    readiness ``operator_disconnected`` with the exact operator message
    — and add no severity field. /readyz keeps its normal not-ready body.
    """

    radio = _OperableRadio()
    rig, server, _rig_port = await _start_operable_stack(radio)
    try:
        status, payload = await _get_json(server, "/api/v1/runtime")
        assert status == 200
        assert payload["station"]["readiness"] == "ready_with_radio"

        status, body = await _post_empty(server, "/api/v1/radio/disconnect")
        assert status == 200
        assert body == {"status": "disconnected"}

        status, payload = await _get_json(server, "/api/v1/runtime")
        assert status == 200
        station = payload["station"]
        health = station["health"]
        assert health["radioLink"] == "disconnected"
        assert health["likelyCause"] == "operator_disconnected"
        assert health["readiness"] == "idle"
        assert station["readiness"] == "operator_disconnected"
        assert station["message"] == "Disconnected by the operator."
        assert "severity" not in health

        status, payload = await _get_json(server, "/readyz")
        assert status == 503
        assert payload == {"status": "not_ready", "radioReady": False}
    finally:
        await server.stop()
        await rig.stop()


@pytest.mark.asyncio
async def test_operator_connect_restores_ready_values() -> None:
    """MOR-3452: an operator connect after the disconnect restores ready."""

    radio = _OperableRadio()
    rig, server, _rig_port = await _start_operable_stack(radio)
    try:
        status, body = await _post_empty(server, "/api/v1/radio/disconnect")
        assert status == 200

        status, payload = await _get_json(server, "/api/v1/runtime")
        assert payload["station"]["health"]["likelyCause"] == "operator_disconnected"

        status, body = await _post_empty(server, "/api/v1/radio/connect")
        assert status == 200
        assert body == {"status": "connecting"}

        status, payload = await _get_json(server, "/api/v1/runtime")
        assert status == 200
        station = payload["station"]
        assert station["readiness"] == "ready_with_radio"
        assert station["health"]["readiness"] == "ready"
        assert station["health"]["likelyCause"] == "unknown"
    finally:
        await server.stop()
        await rig.stop()


@pytest.mark.asyncio
async def test_operator_connect_in_flight_reports_connecting_not_operator() -> None:
    """MOR-3452 round 2: an operator connect in flight is not an operator idle.

    After an operator disconnect, an operator connect parked inside
    ``connect()`` with ``conn_state`` CONNECTING must read the ordinary
    connecting values — ``radioLink`` ``reconnecting``, readiness
    ``recovering`` — because the mark clears when the connect starts
    (``WebServer.note_operator_connect``), not when it returns.
    """

    radio = _BlockingConnectRadio()
    rig, server, _rig_port = await _start_operable_stack(radio)
    try:
        status, body = await _post_empty(server, "/api/v1/radio/disconnect")
        assert status == 200

        status, payload = await _get_json(server, "/api/v1/runtime")
        assert status == 200
        assert payload["station"]["health"]["likelyCause"] == "operator_disconnected"

        connect_task = asyncio.ensure_future(
            _post_empty(server, "/api/v1/radio/connect")
        )
        try:
            await asyncio.wait_for(radio.connect_entered.wait(), timeout=10.0)
            assert radio.conn_state is RadioConnectionState.CONNECTING

            status, payload = await _get_json(server, "/api/v1/runtime")
            assert status == 200
            station = payload["station"]
            health = station["health"]
            assert health["radioLink"] == "reconnecting"
            assert health["readiness"] == "recovering"
            assert health["likelyCause"] == "radio_network_lost"
            assert station["readiness"] == "lan_radio_unsupported_or_not_found"
            assert station["message"] != "Disconnected by the operator."
        finally:
            radio.release_connect.set()
            status, body = await asyncio.wait_for(connect_task, timeout=10.0)
            assert status == 200
            assert body == {"status": "connecting"}

        status, payload = await _get_json(server, "/api/v1/runtime")
        assert status == 200
        assert payload["station"]["readiness"] == "ready_with_radio"
    finally:
        await server.stop()
        await rig.stop()


@pytest.mark.asyncio
async def test_operator_connect_failure_reports_network_loss_not_operator() -> None:
    """MOR-3452 round 2: a failed operator connect leaves no operator mark.

    After an operator disconnect, an operator connect that raises must
    leave the runtime on the ordinary down values — ``likelyCause``
    ``radio_network_lost``, health readiness ``stalled``, station
    readiness ``lan_radio_unsupported_or_not_found`` — because the mark
    clears when the connect starts, so a later real fault is never
    misread as operator intent.
    """

    radio = _RefusingConnectRadio()
    rig, server, _rig_port = await _start_operable_stack(radio)
    try:
        status, body = await _post_empty(server, "/api/v1/radio/disconnect")
        assert status == 200

        status, payload = await _get_json(server, "/api/v1/runtime")
        assert status == 200
        assert payload["station"]["health"]["likelyCause"] == "operator_disconnected"

        status, _body = await _post_empty(server, "/api/v1/radio/connect")
        assert status == 500

        status, payload = await _get_json(server, "/api/v1/runtime")
        assert status == 200
        station = payload["station"]
        health = station["health"]
        assert health["radioLink"] == "disconnected"
        assert health["likelyCause"] == "radio_network_lost"
        assert health["readiness"] == "stalled"
        assert station["readiness"] == "lan_radio_unsupported_or_not_found"
        assert station["message"] != "Disconnected by the operator."
    finally:
        await server.stop()
        await rig.stop()


@pytest.mark.asyncio
async def test_operator_power_on_clears_disconnect_mark() -> None:
    """MOR-3452 round 2: a power-on reconnect is an operator connect.

    After an operator disconnect, ``POST /api/v1/radio/power
    {"state": "on"}`` reconnects the transport, so the disconnect mark
    must clear when that connect starts — read here while the connect
    is still in flight, where no heal-while-connected could have run
    yet. The power command itself is beyond this fake (no power-control
    capability), so the POST status is not pinned.
    """

    radio = _BlockingConnectRadio()
    rig, server, _rig_port = await _start_operable_stack(radio)
    try:
        status, body = await _post_empty(server, "/api/v1/radio/disconnect")
        assert status == 200
        assert server._operator_disconnected is True

        power_task = asyncio.ensure_future(
            _post_json(server, "/api/v1/radio/power", {"state": "on"})
        )
        try:
            await asyncio.wait_for(radio.connect_entered.wait(), timeout=10.0)
            assert server._operator_disconnected is False

            status, payload = await _get_json(server, "/api/v1/runtime")
            assert status == 200
            assert (
                payload["station"]["health"]["likelyCause"] != "operator_disconnected"
            )
        finally:
            radio.release_connect.set()
            await asyncio.wait_for(power_task, timeout=30.0)
    finally:
        await server.stop()
        await rig.stop()


@pytest.mark.asyncio
async def test_link_loss_without_operator_disconnect_keeps_network_lost() -> None:
    """MOR-3452: a real link loss with no operator action is unchanged."""

    radio = _OperableRadio()
    rig, server, _rig_port = await _start_operable_stack(radio)
    try:
        radio.lose_link()

        status, payload = await _get_json(server, "/api/v1/runtime")
        assert status == 200
        station = payload["station"]
        health = station["health"]
        assert health["radioLink"] == "disconnected"
        assert health["likelyCause"] == "radio_network_lost"
        assert health["readiness"] == "stalled"
        assert station["readiness"] == "lan_radio_unsupported_or_not_found"
    finally:
        await server.stop()
        await rig.stop()


def test_operator_disconnected_validates_in_radio_health_public() -> None:
    """MOR-3452: the new cause and readiness are members of the health schema."""

    health = RadioHealthPublic(
        serverReachable=True,
        radioLink="disconnected",
        readiness="idle",
        likelyCause="operator_disconnected",
        sinceMs=0,
        lastError=None,
    )
    assert health.likelyCause == "operator_disconnected"
    assert health.readiness == "idle"


def test_radio_session_busy_validates_in_radio_health_public() -> None:
    """MOR-3450: the new cause is a member of the public health schema."""

    health = RadioHealthPublic(
        serverReachable=True,
        radioLink="disconnected",
        readiness="recovering",
        likelyCause="radio_session_busy",
        sinceMs=0,
        lastError=None,
    )
    assert health.likelyCause == "radio_session_busy"


class _DiscoveryPassMechanism:
    """Scripted first-connect attempts: busy, then a gated discovery timeout.

    The first attempt busy-rejects; the second (discovery) waits until the
    test releases it, then times out, so the wire can be read while the
    loop is inside the discovery-timeout pass; the third waits for the
    grant. ``release`` mirrors the production release obligation.
    """

    def __init__(self) -> None:
        self.connect_calls = 0
        self.release_calls = 0
        self.claimed = False
        self.allow_discovery = asyncio.Event()
        self.grant = asyncio.Event()

    async def connect_attempt(self) -> AttemptResult:
        self.connect_calls += 1
        if self.connect_calls == 1:
            self.claimed = True
            return AttemptResult(AttemptOutcome.SESSION_BUSY_REJECT)
        if self.connect_calls == 2:
            await self.allow_discovery.wait()
            raise DiscoveryTimeout(
                "Radio did not respond to discovery after 10 attempts"
            )
        await self.grant.wait()
        self.claimed = True
        return AttemptResult(AttemptOutcome.CONNECTED)

    async def release(self) -> None:
        self.release_calls += 1
        self.claimed = False


class _DiscoveryPassRadio(_BusyRadio):
    """A busy-held radio whose hold state is a real lifecycle mid-loop.

    The public busy surface delegates to the lifecycle, so the wire reads
    exactly what the merged loop reports on each pass — including the
    discovery-timeout pass. The session enter is never used; the test
    drives ``lifecycle.connect()`` directly.
    """

    def __init__(
        self, lifecycle: CoreRadioSessionLifecycle, mech: _DiscoveryPassMechanism
    ) -> None:
        self._lifecycle = lifecycle
        self._mech = mech
        self.connected = False
        self.control_connected = False
        self.radio_ready = False
        self.connection_identity: RadioIdentity | None = RadioIdentity(
            status=RadioIdentityStatus.CHECKING,
            expected_model="IC-7610",
        )
        self.radio_state = RadioState()
        self.enter_calls = 0
        self.exit_calls = 0
        self.fetch_initial_state_calls = 0

    @property
    def startup_busy_hold_event(self) -> asyncio.Event:
        return self._lifecycle.startup_busy_hold_event

    @property
    def startup_busy_hold_retry_in_seconds(self) -> float | None:
        return self._lifecycle.startup_busy_hold_retry_in_seconds

    def grant(self) -> None:
        """Grant the session: the loop's third attempt connects."""

        self._mech.grant.set()

    async def __aenter__(self) -> "_DiscoveryPassRadio":
        raise AssertionError("the test drives lifecycle.connect() directly")


async def _elapse_until(
    clock: VirtualClock,
    condition: Callable[[], object],
    *,
    budget: float,
    step: float,
    description: str,
) -> None:
    """Advance ``clock`` until ``condition`` holds (MOR-4075 virtual wait).

    The virtual-clock analogue of :func:`await_until` for code parked on
    loop timers (the lifecycle cooldowns between connect attempts): check
    first, then advance timer by timer so every woken task runs to
    quiescence before the next timer fires. ``budget`` is a bound for a
    stuck run, never the expected wait — elapse is deterministic, so a
    condition the code will ever meet is met long before the budget.
    """
    elapsed = 0.0
    while not condition():
        if elapsed >= budget:
            pytest.fail(
                f"{description} not met after {budget}s of virtual time; "
                "something awaits an event only a further elapse or a "
                "real event could deliver"
            )
        await clock.elapse(step)
        elapsed += step


async def _wait_for_lifecycle(
    clock: VirtualClock,
    lifecycle: CoreRadioSessionLifecycle,
    mech: _DiscoveryPassMechanism,
    *,
    connect_calls: int,
    state: LifecycleState,
) -> None:
    """Advance virtual time until the loop reaches an attempt count in a cooldown."""

    await _elapse_until(
        clock,
        lambda: mech.connect_calls >= connect_calls and lifecycle.state is state,
        budget=30.0,
        step=0.05,
        description=(f"lifecycle to reach {connect_calls} attempts in {state.name}"),
    )


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_wire_reports_the_busy_hold_during_a_discovery_timeout_pass(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-3391 part 2 round 3: a discovery pass serves the busy hold.

    The loop's second attempt is a discovery timeout: while it waits out
    the pass cooldown, /readyz is the 503 busy body and
    connection.session is busy with a retry number — exactly like a
    busy-reject pass — and the grant afterwards clears the hold.
    """

    # Round-2 review: the virtual_clock fixture replaces only loop.time,
    # so the lifecycle's own time.monotonic() reads (cooldown deadline at
    # session_lifecycle:1158, remainder at :799) would decay in real time
    # while socket I/O runs — a >=1 s real delay during the frozen
    # discovery cooldown reads retryInSeconds == 0.0. Scope the module's
    # `time` view to this clock (probe pattern shared with
    # test_radio_poller_coverage._scope_virtual_time). Only `time` is
    # installed: `asyncio.sleep` stays the real one on the virtual loop,
    # so the cooldowns remain explicitly driven by clock.elapse() below.
    probe = SimpleNamespace(time=None, asyncio=None)
    virtual_clock.scope_to(monkeypatch, probe)
    monkeypatch.setattr(session_lifecycle_module, "time", probe.time)

    busy_cooldown = 1.0
    mech = _DiscoveryPassMechanism()
    lifecycle = CoreRadioSessionLifecycle(
        mech,
        reject_cooldown_s=busy_cooldown,
        not_ready_cooldown_s=busy_cooldown,
        max_connect_attempts=5,
        first_connect_busy_cooldown_s=busy_cooldown,
        first_connect_busy_budget_s=600.0,
        first_connect_busy_live_holder_after_s=None,
    )
    radio = _DiscoveryPassRadio(lifecycle, mech)
    poller = _busy_poller()
    rig, server, _rig_port = await _start_busy_stack(radio, poller)
    connect_task = asyncio.ensure_future(lifecycle.connect())
    try:
        # First pass (busy reject): the exact busy bodies.
        await _wait_for_lifecycle(
            virtual_clock,
            lifecycle,
            mech,
            connect_calls=1,
            state=LifecycleState.COOLDOWN,
        )
        status, payload = await _get_json(server, "/readyz")
        assert status == 503
        assert payload["reason"] == "session_busy"
        assert isinstance(payload["retryInSeconds"], (int, float))
        status, payload = await _get_json(server, "/api/v1/info")
        session = payload["connection"]["session"]
        assert session["busy"] is True
        assert isinstance(session["retryInSeconds"], (int, float))

        # Second attempt (discovery) in flight: the hold keeps serving
        # the cooldown total between the passes.
        await _wait_for_lifecycle(
            virtual_clock,
            lifecycle,
            mech,
            connect_calls=2,
            state=LifecycleState.CONNECTING,
        )
        assert radio.startup_busy_hold_retry_in_seconds == busy_cooldown

        # Inside the discovery-timeout pass: the same busy hold as above.
        mech.allow_discovery.set()
        await _wait_for_lifecycle(
            virtual_clock,
            lifecycle,
            mech,
            connect_calls=2,
            state=LifecycleState.COOLDOWN,
        )
        status, payload = await _get_json(server, "/readyz")
        assert status == 503
        assert payload["reason"] == "session_busy"
        assert isinstance(payload["retryInSeconds"], (int, float))
        assert payload["retryInSeconds"] > 0
        status, payload = await _get_json(server, "/api/v1/info")
        session = payload["connection"]["session"]
        assert session["busy"] is True
        assert isinstance(session["retryInSeconds"], (int, float))
        assert session["retryInSeconds"] > 0

        radio.grant()
        await _elapse_until(
            virtual_clock,
            lambda: connect_task.done(),
            budget=30.0,
            step=0.05,
            description="the loop to connect after the grant",
        )
        await connect_task
        assert lifecycle.state is LifecycleState.CONNECTED
        assert radio.startup_busy_hold_event.is_set() is False
        assert radio.startup_busy_hold_retry_in_seconds is None
    finally:
        if not connect_task.done():
            connect_task.cancel()
            try:
                await connect_task
            except (asyncio.CancelledError, Exception):
                pass
        await server.stop()
        await rig.stop()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_granted_busy_hold_becomes_ready_and_marks_transport_once(
    virtual_clock: VirtualClock,
) -> None:
    """After the grant the hold clears and the late completion runs.

    The background managed-session enter runs ``transport_ready`` exactly
    once, the busy signal clears, the granted connect fetches state once
    in the radio layer while the late completion selects VFO A, and /readyz
    reports ready honestly with ``connection.session`` back to not-busy.
    """

    from rigplane.cli import _ManagedTxRadioSession

    radio = _BusyRadio()
    poller = _busy_poller()
    rig, server, _rig_port = await _start_busy_stack(radio, poller)
    poller.select_vfo_a_on_connect.reset_mock()
    composition = create_autospec(ManagedTxComposition, instance=True)
    session = _ManagedTxRadioSession(radio, composition)
    enter_task = asyncio.ensure_future(session.__aenter__())
    try:
        await await_until(
            lambda: radio.enter_calls > 0,
            description="managed session to enter the busy-held radio",
        )
        assert radio.enter_calls == 1

        radio.grant()
        await await_until(
            lambda: enter_task.done(),
            description="managed session enter to complete after the grant",
        )
        entered = await enter_task
        assert entered is radio
        composition.transport_ready.assert_awaited_once_with(radio)
        assert radio.startup_busy_hold_event.is_set() is False

        await server.finish_startup_busy_hold()
        assert radio.fetch_initial_state_calls == 1
        poller.select_vfo_a_on_connect.assert_awaited_once()

        status, payload = await _get_json(server, "/readyz")
        assert status == 200
        assert payload == {"status": "ready", "radioReady": True}

        status, payload = await _get_json(server, "/api/v1/info")
        assert status == 200
        assert payload["connection"]["rigConnected"] is True
        assert payload["connection"]["session"] == {
            "busy": False,
            "retryInSeconds": None,
            "operatorStop": None,
        }

        assert await _rigctld_line(rig, b"f\n") == b"14074000\n"
    finally:
        if not enter_task.done():
            enter_task.cancel()
            try:
                await enter_task
            except asyncio.CancelledError:
                pass
        await session.shutdown()
        await radio.__aexit__(None, None, None)
        await server.stop()
        await rig.stop()
    assert radio.exit_calls == 1


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_busy_grant_identity_hold_and_answer_walk(
    virtual_clock: VirtualClock,
) -> None:
    """Busy and identity holds stay distinguishable across both documents.

    One walk asserting ``/readyz`` and ``/api/v1/info`` at every step:
    busy → the busy body with a busy session and ``checking`` identity;
    granted → ready with a quiet session; identity hold (``no_response``)
    → exactly the reason-less not-ready body with a quiet session and
    ``no_response`` identity; answered → ready again.
    """

    from rigplane.cli import _ManagedTxRadioSession

    radio = _BusyRadio()
    poller = _busy_poller()
    rig, server, _rig_port = await _start_busy_stack(radio, poller)
    composition = create_autospec(ManagedTxComposition, instance=True)
    session = _ManagedTxRadioSession(radio, composition)
    enter_task = asyncio.ensure_future(session.__aenter__())
    try:
        await await_until(
            lambda: radio.enter_calls > 0,
            description="managed session to enter the busy-held radio",
        )
        assert radio.enter_calls == 1

        status, payload = await _get_json(server, "/readyz")
        assert status == 503
        assert payload == {
            "status": "not_ready",
            "radioReady": False,
            "reason": "session_busy",
            "retryInSeconds": 30.0,
        }
        status, payload = await _get_json(server, "/api/v1/info")
        assert status == 200
        assert payload["connection"]["session"] == {
            "busy": True,
            "retryInSeconds": 30.0,
            "operatorStop": None,
        }
        assert payload["connection"]["identity"]["status"] == "checking"

        radio.grant()
        await await_until(
            lambda: enter_task.done(),
            description="managed session enter to complete after the grant",
        )
        entered = await enter_task
        assert entered is radio
        composition.transport_ready.assert_awaited_once_with(radio)
        await server.finish_startup_busy_hold()
        status, payload = await _get_json(server, "/readyz")
        assert status == 200
        assert payload == {"status": "ready", "radioReady": True}
        status, payload = await _get_json(server, "/api/v1/info")
        assert status == 200
        assert payload["connection"]["session"] == {
            "busy": False,
            "retryInSeconds": None,
            "operatorStop": None,
        }

        radio.connected = False
        radio.radio_ready = False
        radio.connection_identity = RadioIdentity(
            status=RadioIdentityStatus.NO_RESPONSE,
            expected_model="IC-7610",
        )
        status, payload = await _get_json(server, "/readyz")
        assert status == 503
        assert payload == {"status": "not_ready", "radioReady": False}
        status, payload = await _get_json(server, "/api/v1/info")
        assert status == 200
        assert payload["connection"]["session"] == {
            "busy": False,
            "retryInSeconds": None,
            "operatorStop": None,
        }
        assert payload["connection"]["identity"]["status"] == "no_response"

        radio.connected = True
        radio.radio_ready = True
        radio.connection_identity = RadioIdentity(
            status=RadioIdentityStatus.VERIFIED,
            expected_model="IC-7610",
            answered_model="IC-7610",
        )
        status, payload = await _get_json(server, "/readyz")
        assert status == 200
        assert payload == {"status": "ready", "radioReady": True}
        status, payload = await _get_json(server, "/api/v1/info")
        assert status == 200
        assert payload["connection"]["identity"]["status"] == "verified"
    finally:
        if not enter_task.done():
            enter_task.cancel()
            try:
                await enter_task
            except asyncio.CancelledError:
                pass
        await session.shutdown()
        await radio.__aexit__(None, None, None)
        await server.stop()
        await rig.stop()
    assert radio.exit_calls == 1


@pytest.mark.asyncio
async def test_busy_hold_with_managed_tx_composition_starts_without_provider(
    tmp_path: Path,
) -> None:
    """A busy-held radio with managed TX attached starts through the hold.

    The composition binds the web store but has no current provider — no
    transport exists for one to stand on yet — so ``web_startup:
    _validate_managed_tx`` must take the transport-pending path (the busy
    predicate names the hold the way the serial predicates name theirs)
    instead of failing start-up with "managed TX provider is not
    current". The negative probe below proves the row is not vacuous:
    without the pending path the same composition raises.
    """

    radio = _BusyRadio()
    poller = _busy_poller()
    composition = ManagedTxComposition(radio, config_path=tmp_path / "managed-tx.json")
    install_managed_tx_composition(radio, composition)
    server = WebServer(radio, _web_config())
    prepare_managed_tx_observation_generation(server)
    await composition.bind_state_store(server.command_state_store)
    attach_managed_tx_composition(server, composition)
    with pytest.raises(RuntimeError, match="managed TX provider is not current"):
        composition.validate_state_store(server.command_state_store)
    try:
        with patch("rigplane.web.web_startup.RadioPoller", return_value=poller):
            await server.start()
        assert server._served_with_silent_link is False
        status, payload = await _get_json(server, "/readyz")
        assert status == 503
        assert payload["reason"] == "session_busy"
    finally:
        await server.stop()
        await composition.shutdown(asyncio.Event())


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_late_busy_completion_runs_the_one_time_fetches_after_grant(
    virtual_clock: VirtualClock,
) -> None:
    """The granted hold reaches the same ready state as a normal start.

    The poller's one-time start-up fetches ran against the disconnected
    radio when the server started during the hold; the late completion
    runs them once after the grant, against the connected radio.
    """

    from rigplane.cli import _ManagedTxRadioSession

    radio = _BusyRadio()
    poller = _busy_poller()
    rig, server, _rig_port = await _start_busy_stack(radio, poller)
    composition = create_autospec(ManagedTxComposition, instance=True)
    session = _ManagedTxRadioSession(radio, composition)
    enter_task = asyncio.ensure_future(session.__aenter__())
    try:
        await await_until(
            lambda: radio.enter_calls > 0,
            description="managed session to enter the busy-held radio",
        )
        assert radio.enter_calls == 1

        radio.grant()
        await await_until(
            lambda: enter_task.done(),
            description="managed session enter to complete after the grant",
        )
        entered = await enter_task
        assert entered is radio
        assert radio.connected is True
        await server.finish_startup_busy_hold()
        assert radio.connected is True
        poller._fetch_nb_controls.assert_awaited_once()
        poller._fetch_mod_inputs.assert_awaited_once()
        status, payload = await _get_json(server, "/readyz")
        assert status == 200
        assert payload == {"status": "ready", "radioReady": True}
    finally:
        if not enter_task.done():
            enter_task.cancel()
            try:
                await enter_task
            except asyncio.CancelledError:
                pass
        await session.shutdown()
        await radio.__aexit__(None, None, None)
        await server.stop()
        await rig.stop()
    assert radio.exit_calls == 1


@pytest.mark.asyncio
async def test_standalone_rigctld_still_aborts_against_identity_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default seat keeps the fail-hard check; only web mode opts out."""

    from rigplane.runtime import startup_checks

    clock = VirtualClock()
    clock.scope_to(monkeypatch, startup_checks)
    radio = _HoldRadio()
    rig = RigctldServer(
        radio,
        RigctldConfig(host="127.0.0.1", port=0),
        _handler=_HoldHandler(radio),
    )
    with pytest.raises(RuntimeError, match="rigctld startup aborted"):
        await rig.start()
    assert 5.0 <= clock() <= 5.1 + 1e-9


class _RecoveringRadio(_OperableRadio):
    def __init__(self) -> None:
        super().__init__()
        self.connect_calls = 0

    def park_recovery(self, state: RadioConnectionState) -> None:
        self.connected = False
        self.control_connected = False
        self.radio_ready = False
        self.conn_state = state

    async def connect(self) -> None:
        self.connect_calls += 1
        await super().connect()


@pytest.mark.asyncio
async def test_http_radio_connect_joins_a_backend_connecting() -> None:
    """MOR-6378: a Connect during recovery is answered, never refused."""
    radio = _RecoveringRadio()
    rig, server, _rig_port = await _start_operable_stack(radio)
    try:
        radio.park_recovery(RadioConnectionState.CONNECTING)
        server.note_operator_disconnect()
        assert radio.conn_state is RadioConnectionState.CONNECTING

        status, body = await _post_empty(server, "/api/v1/radio/connect")

        assert (status, body) == (200, {"status": "reconnecting"})
        assert server._operator_disconnected is False
        assert radio.connect_calls == 0
        assert radio.conn_state is RadioConnectionState.CONNECTING
    finally:
        await server.stop()
        await rig.stop()


@pytest.mark.asyncio
async def test_http_radio_connect_joins_a_backend_reconnecting() -> None:
    """MOR-6378: a Connect during recovery is answered, never refused."""
    radio = _RecoveringRadio()
    rig, server, _rig_port = await _start_operable_stack(radio)
    try:
        radio.park_recovery(RadioConnectionState.RECONNECTING)
        server.note_operator_disconnect()
        assert radio.conn_state is RadioConnectionState.RECONNECTING

        status, body = await _post_empty(server, "/api/v1/radio/connect")

        assert (status, body) == (200, {"status": "reconnecting"})
        assert server._operator_disconnected is False
        assert radio.connect_calls == 0
        assert radio.conn_state is RadioConnectionState.RECONNECTING
    finally:
        await server.stop()
        await rig.stop()
