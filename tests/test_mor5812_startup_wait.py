"""MOR-5812: server entry points tolerate a stale connect-time snapshot."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from rigplane.radio_state import RadioState
from rigplane.rigctld import server as rigctld_module
from rigplane.rigctld.contract import RigctldConfig
from rigplane.runtime import radio as radio_module
from rigplane.runtime import startup_checks
from rigplane.startup_abort import StartupAbortReason, parse_startup_abort_reason
from rigplane.testing.timing import VirtualClock
from rigplane.web import server as web_module
from rigplane.web import web_startup


class _StartupRadio(SimpleNamespace):
    radio_ready = radio_module.IcomRadio.radio_ready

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
    radio = _StartupRadio(
        connected=True,
        control_connected=True,
        capabilities=frozenset(),
        _civ_recovering=False,
        _civ_stream_ready=True,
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
