"""Extra coverage tests for proxy.py.

Covers:
- datagram_received() when transport is None (line 42)
- datagram_received() client address change log (line 53)
- error_received() (line 68)
- connection_lost() (line 71)
- _session_watchdog() timeout + cancel (lines 79-87)
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import rigplane.runtime.proxy as proxy_module
from rigplane.proxy import _RelayProtocol, _session_watchdog
from rigplane.runtime.proxy import SESSION_TIMEOUT
from rigplane.testing.timing import VirtualClock


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[bytes, tuple[str, int]]] = []

    def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
        self.sent.append((data, addr))

    def get_extra_info(self, key: str) -> tuple[str, int]:
        return ("0.0.0.0", 50001)


def _make_relay(radio_host: str = "192.168.1.100", port: int = 50001) -> _RelayProtocol:
    return _RelayProtocol(radio_host, port, "control")


def _scope_proxy_time(monkeypatch: pytest.MonkeyPatch, clock: VirtualClock) -> None:
    """Drive the proxy module's own ``time.monotonic`` from the virtual clock.

    Only the ``time`` view is installed: the watchdog's ``asyncio.sleep`` stays
    a real loop timer on the virtual loop, so ``await clock.elapse(...)`` fires
    it timer by timer. Scoping the module's ``asyncio`` too would turn each
    watchdog iteration into a bare clock jump plus a ``sleep(0)`` yield, and an
    infinite watchdog never lets ``elapse`` settle (same pattern as the
    ``state_store`` probe in ``test_radio_poller_coverage._scope_virtual_time``).
    """
    probe = SimpleNamespace(time=None, asyncio=None)
    clock.scope_to(monkeypatch, probe)
    monkeypatch.setattr(proxy_module, "time", probe.time)


# ---------------------------------------------------------------------------
# datagram_received — transport is None (line 42)
# ---------------------------------------------------------------------------


def test_datagram_received_before_connection_made_is_noop() -> None:
    """Should silently drop packets when transport has not been set yet."""
    relay = _make_relay()
    # transport is None → must not raise
    relay.datagram_received(b"hello", ("10.0.0.5", 12345))
    assert relay.client_addr is None


# ---------------------------------------------------------------------------
# datagram_received — client address change (line 53)
# ---------------------------------------------------------------------------


def test_datagram_received_logs_client_address_change(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A second client coming from a new address should log 'client changed'."""
    import logging

    relay = _make_relay()
    t = _FakeTransport()
    relay.connection_made(t)  # type: ignore[arg-type]

    with caplog.at_level(logging.INFO, logger="rigplane.runtime.proxy"):
        # First client registers
        relay.datagram_received(b"first", ("10.0.0.1", 11111))
        # Second client from different address
        relay.datagram_received(b"second", ("10.0.0.2", 22222))

    assert relay.client_addr == ("10.0.0.2", 22222)
    assert any("client changed" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# error_received() — line 68
# ---------------------------------------------------------------------------


def test_error_received_logs_warning(caplog: pytest.LogCaptureFixture) -> None:
    """error_received() should log a warning with the exception."""
    import logging

    relay = _make_relay()
    exc = OSError("network unreachable")

    with caplog.at_level(logging.WARNING, logger="rigplane.runtime.proxy"):
        relay.error_received(exc)

    assert any("UDP error" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# connection_lost() — line 71
# ---------------------------------------------------------------------------


def test_connection_lost_logs_info(caplog: pytest.LogCaptureFixture) -> None:
    """connection_lost() should log an info message."""
    import logging

    relay = _make_relay()

    with caplog.at_level(logging.INFO, logger="rigplane.runtime.proxy"):
        relay.connection_lost(None)

    assert any("connection lost" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# _session_watchdog() — lines 79-87
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_watchdog_clears_stale_client(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Watchdog resets client_addr when session timed out."""
    _scope_proxy_time(monkeypatch, virtual_clock)
    relay = _make_relay()
    t = _FakeTransport()
    relay.connection_made(t)  # type: ignore[arg-type]
    relay.datagram_received(b"hello", ("10.0.0.1", 11111))
    assert relay.client_addr is not None

    # Simulate long inactivity against the virtual clock.
    relay.last_activity = virtual_clock() - (SESSION_TIMEOUT + 1.0)

    task = asyncio.create_task(_session_watchdog([relay]))
    try:
        # Fires the watchdog's sleep timer once; the stale session is
        # forgotten on that first iteration, with no wall-clock wait.
        await virtual_clock.elapse(SESSION_TIMEOUT / 2 + 1.0)
        assert relay.client_addr is None
        # The watchdog survived its iteration: a watchdog that raised
        # instead of checking must not read as PASS.
        assert not task.done()
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_session_watchdog_does_not_clear_active_client(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Watchdog leaves client_addr intact when the session is still active."""
    _scope_proxy_time(monkeypatch, virtual_clock)
    relay = _make_relay()
    t = _FakeTransport()
    relay.connection_made(t)  # type: ignore[arg-type]
    relay.datagram_received(b"hello", ("10.0.0.1", 11111))
    # Recent activity: the activity stamp the datagram just wrote is virtual
    # time, so the session is fresh with no clock jump.
    stale = _make_relay()
    stale.connection_made(_FakeTransport())  # type: ignore[arg-type]
    stale.datagram_received(b"hello", ("10.0.0.9", 99999))
    stale.last_activity = virtual_clock() - (SESSION_TIMEOUT + 1.0)

    task = asyncio.create_task(_session_watchdog([relay, stale]))
    try:
        # A full watchdog period passes with no traffic; the session is still
        # within SESSION_TIMEOUT, so the client must survive it. The stale
        # witness proves the watchdog actually iterated on that same tick: a
        # watchdog that never checked would leave the stale client behind.
        await virtual_clock.elapse(SESSION_TIMEOUT / 2 + 1.0)
        assert stale.client_addr is None
        assert relay.client_addr == ("10.0.0.1", 11111)
        assert not task.done()
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def test_session_watchdog_cancellable() -> None:
    """_session_watchdog() exits cleanly on CancelledError."""
    relay = _make_relay()
    task = asyncio.create_task(_session_watchdog([relay]))
    await asyncio.sleep(0)
    task.cancel()
    # Should not raise
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert task.done()
