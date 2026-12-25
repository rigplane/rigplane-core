"""MOR-5812: server entry points tolerate a stale connect-time snapshot."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from rigplane.audio.session import AudioSession
from rigplane.core.serial_health import SerialLinkHealth
from rigplane.radio_state import RadioState
from rigplane.rigctld import server as rigctld_module
from rigplane.rigctld.contract import RigctldConfig
from rigplane.runtime import radio as radio_module
from rigplane.runtime import startup_checks
from rigplane.startup_abort import StartupAbortReason, parse_startup_abort_reason
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web import server as web_module
from rigplane.web import web_startup


class _StartupRadio(SimpleNamespace):
    radio_ready = radio_module.IcomRadio.radio_ready
    _civ_link_ready = radio_module.IcomRadio._civ_link_ready

    @property
    def _last_civ_data_received(self) -> float:
        if self.receive_at is not None and self.clock() >= self.receive_at:
            return self.clock()
        return self.last_civ


@pytest.fixture
def startup_case(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    clock = VirtualClock(100.0)
    clock.scope_to(monkeypatch, startup_checks)
    clock.scope_to(monkeypatch, radio_module)
    reply_health = SerialLinkHealth()
    reply_health.record_reply(clock())
    radio = _StartupRadio(
        connected=True,
        control_connected=True,
        capabilities=frozenset(),
        _civ_recovering=False,
        _civ_stream_ready=True,
        _civ_runtime=SimpleNamespace(reply_health=reply_health),
        _civ_transport=None,
        clock=clock,
        receive_at=None,
        last_civ=94.0,
        _civ_ready_idle_timeout=5.0,
        radio_state=RadioState(),
        disconnect=AsyncMock(),
    )
    listener = MagicMock(sockets=[MagicMock()])
    listener.sockets[0].getsockname.return_value = ("127.0.0.1", 12345)
    listener.wait_closed = AsyncMock()
    bind = AsyncMock(return_value=listener)
    if request.param == "web":
        module = web_startup
        poller = MagicMock(
            select_vfo_a_on_connect=AsyncMock(),
            drain_tx_safety_commands=AsyncMock(),
        )
        monkeypatch.setattr(module, "RadioPoller", MagicMock(return_value=poller))
        monkeypatch.setattr(module, "_await_initial_state_acquisition", AsyncMock())
        monkeypatch.setattr(web_module, "webrtc_available", lambda: False)
        server = web_module.WebServer(
            radio, web_module.WebConfig(host="127.0.0.1", port=0, discovery=False)
        )
    else:
        module = rigctld_module
        server = rigctld_module.RigctldServer(
            radio,
            RigctldConfig(host="127.0.0.1", port=0),
            _protocol=MagicMock(),
            _handler=MagicMock(),
        )
    # Replace only this consumer's module reference, never asyncio.start_server.
    monkeypatch.setattr(
        module, "asyncio", SimpleNamespace(**{**vars(asyncio), "start_server": bind})
    )
    return SimpleNamespace(
        clock=clock, radio=radio, server=server, bind=bind, logger=module.__name__
    )


@pytest.fixture
def paused_startup(startup_case, monkeypatch: pytest.MonkeyPatch):
    case = startup_case
    waiting = asyncio.Event()
    resume = asyncio.Event()

    async def sleep(delay: float) -> None:
        waiting.set()
        await resume.wait()
        await case.clock.sleep(delay)

    monkeypatch.setattr(
        startup_checks,
        "asyncio",
        SimpleNamespace(**{**vars(asyncio), "sleep": sleep}),
    )
    case.radio.audio_session = AudioSession(case.radio)
    case.radio.set_reconnect_status_callback = MagicMock()
    return waiting, resume


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_case", ["web", "rigctld"], indirect=True)
async def test_stop_during_readiness_wait_prevents_bind(
    startup_case, paused_startup
) -> None:
    case = startup_case
    waiting, resume = paused_startup
    if isinstance(case.server, rigctld_module.RigctldServer):
        case.server._config.ts2000 = True
    task = asyncio.create_task(case.server.start())
    try:
        await waiting.wait()
        assert not case.radio.radio_ready
        assert not task.done()
        case.bind.assert_not_awaited()
        await case.server.stop()
        assert not task.done()
        case.radio.receive_at = case.clock()
        resume.set()
        await await_until(task.done, description="start task to finish")
        await task
        assert case.radio.radio_ready
        assert case.clock() == pytest.approx(100.1)
        case.bind.assert_not_awaited()
        assert case.server._server is None
        if isinstance(case.server, web_module.WebServer):
            assert case.server._watched_audio_session is None
            assert case.server._on_audio_session_event not in (
                case.radio.audio_session._listeners
            )
            case.radio.set_reconnect_status_callback.assert_called_with(None)
        else:
            assert case.server._ts2000_server is None
            assert not case.server._server_was_running
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await case.server.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_case", ["web"], indirect=True)
async def test_web_serve_forever_returns_when_stopped_during_readiness(
    startup_case, paused_startup, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = startup_case
    waiting, resume = paused_startup
    on_started = MagicMock()
    emit_startup = MagicMock()
    install_handlers = MagicMock()
    case.server._config.emit_startup_event = True
    monkeypatch.setattr(case.server, "emit_startup_event", emit_startup)
    monkeypatch.setattr(
        web_module, "_install_shutdown_signal_handlers", install_handlers
    )
    task = asyncio.create_task(case.server.serve_forever(on_started=on_started))
    try:
        await waiting.wait()
        assert not case.radio.radio_ready
        assert not task.done()
        await case.server.stop()
        assert not task.done()
        case.radio.receive_at = case.clock()
        resume.set()
        await await_until(task.done, description="web serve_forever task to finish")
        await task
        assert case.radio.radio_ready
        assert case.clock() == pytest.approx(100.1)
        case.bind.assert_not_awaited()
        assert case.server._server is None
        on_started.assert_not_called()
        emit_startup.assert_not_called()
        install_handlers.assert_not_called()
    finally:
        stop = case.server.stop
        if not task.done():
            monkeypatch.setattr(case.server, "stop", AsyncMock())
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_case", ["rigctld"], indirect=True)
async def test_rigctld_serve_forever_returns_when_stopped_during_readiness(
    startup_case, paused_startup, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = startup_case
    waiting, resume = paused_startup
    case.server._config.ts2000 = True
    task = asyncio.create_task(case.server.serve_forever())
    try:
        await waiting.wait()
        assert not case.radio.radio_ready
        assert not task.done()
        await case.server.stop()
        assert not task.done()
        case.radio.receive_at = case.clock()
        resume.set()
        await await_until(task.done, description="rigctld serve_forever task to finish")
        await task
        assert case.radio.radio_ready
        assert case.clock() == pytest.approx(100.1)
        case.bind.assert_not_awaited()
        assert case.server._server is None
        assert case.server._ts2000_server is None
        assert not case.server._server_was_running
    finally:
        stop = case.server.stop
        if not task.done():
            monkeypatch.setattr(case.server, "stop", AsyncMock())
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_case", ["web"], indirect=True)
async def test_cancel_during_readiness_wait_detaches_web_listeners(
    startup_case, paused_startup
) -> None:
    case = startup_case
    waiting, _resume = paused_startup
    other_listener = MagicMock()
    case.radio.audio_session.add_listener(other_listener)
    task = asyncio.create_task(case.server.start())
    try:
        await waiting.wait()
        assert not case.radio.radio_ready
        assert case.server._watched_audio_session is case.radio.audio_session
        assert case.radio.audio_session._listeners == [
            other_listener,
            case.server._on_audio_session_event,
        ]
        case.radio.set_reconnect_status_callback.assert_called_once_with(
            case.server._on_reconnect_status
        )
        task.cancel()
        await await_until(task.done, description="cancelled start task to finish")
        with pytest.raises(asyncio.CancelledError):
            await task
        assert case.clock() == 100.0
        case.bind.assert_not_awaited()
        assert case.server._server is None
        assert case.server._watched_audio_session is None
        assert case.radio.audio_session._listeners == [other_listener]
        assert case.radio.set_reconnect_status_callback.call_args_list == [
            call(case.server._on_reconnect_status),
            call(None),
        ]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await case.server.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_case", ["web", "rigctld"], indirect=True)
async def test_ready_after_instant_check_starts(startup_case) -> None:
    case = startup_case
    assert not case.radio.radio_ready

    case.radio.receive_at = 100.1
    try:
        await case.server.start()
        assert case.radio.radio_ready
        assert 0.0 < case.clock() - 100.0 < 5.0
        case.bind.assert_awaited_once()
        assert case.server._server is case.bind.return_value
    finally:
        await case.server.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_case", ["web", "rigctld"], indirect=True)
@pytest.mark.parametrize("recovering", [False, True])
async def test_never_ready_waits_then_logs_deciding_state(
    startup_case, recovering: bool, caplog: pytest.LogCaptureFixture
) -> None:
    case = startup_case
    case.radio._civ_recovering = recovering
    with caplog.at_level(logging.ERROR, logger=case.logger):
        with pytest.raises(RuntimeError, match="startup aborted") as caught:
            await case.server.start()

    elapsed = case.clock() - 100.0
    assert 5.0 <= elapsed <= 5.1 + 1e-9
    case.bind.assert_not_awaited()
    assert case.server._server is None
    if isinstance(case.server, rigctld_module.RigctldServer):
        assert not case.server._server_was_running
    message = str(caught.value)
    assert "not fully ready after 5.0s" in message
    assert (
        parse_startup_abort_reason(message) is StartupAbortReason.RADIO_NOT_FULLY_READY
    )
    assert "connected=True, radio_ready=False, control_connected=True" in message
    assert f"civ_data_age={case.clock() - 94.0:.3f}s" in message
    assert f"civ_recovering={recovering}" in message
    refusals = [record for record in caplog.records if record.name == case.logger]
    assert len(refusals) == 1
    assert refusals[0].getMessage() == message


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_case", ["rigctld"], indirect=True)
async def test_allow_not_ready_warns_and_binds_without_waiting(
    startup_case, caplog: pytest.LogCaptureFixture
) -> None:
    case = startup_case
    case.server._allow_not_ready = True
    try:
        with caplog.at_level(logging.WARNING, logger=case.logger):
            await case.server.start()
        assert case.clock() == 100.0
        assert not case.radio.radio_ready
        case.bind.assert_awaited_once()
        warnings = [record.getMessage() for record in caplog.records]
        assert warnings == [
            "rigctld starting while the radio is not ready "
            "(connected=True, radio_ready=False, control_connected=True)"
        ]
    finally:
        await case.server.stop()
