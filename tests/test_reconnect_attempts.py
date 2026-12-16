"""MOR-5664: per-attempt serial reconnect bookkeeping and health exposure."""

from __future__ import annotations

import errno
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from rigplane.backends.yaesu_cat import transport as cat_transport
from rigplane.backends.yaesu_cat.poller import YaesuCatPoller
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.reconnect_attempts import (
    MAX_RECONNECT_ATTEMPTS,
    ReconnectAttemptLog,
)
from rigplane.core.serial_open import SerialOpenOsError
from rigplane.exceptions import ConnectionError as RadioConnectionError
from rigplane.radio_protocol import RadioIdentity, RadioIdentityStatus
from rigplane.testing.timing import VirtualClock
from rigplane.web.runtime_helpers import _serial_reconnect_attempts
from rigplane.web.state_schema import RadioHealthPublic

from test_serial_link_health import _Cable, _finish, _patch_serial_monotonic
from test_yaesu_audio import FakeAudioDriver


@pytest.fixture
def serial_clock(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> VirtualClock:
    """The serial modules' ``time.monotonic`` on the test's virtual clock."""
    _patch_serial_monotonic(virtual_clock, monkeypatch)
    return virtual_clock


def _open_error() -> RadioConnectionError:
    cause = FileNotFoundError(errno.ENOENT, "No such file or directory")
    error = RadioConnectionError("serial_not_found: ENOENT")
    error.__cause__ = cause
    return error


def _open_error_without_class() -> cat_transport.CatTransportError:
    """The transport's own wrapper of an open failure that carries no errno."""
    error = cat_transport.CatTransportError(
        "Failed to open serial port /dev/null: could not open port"
    )
    error.__cause__ = OSError("could not open port /dev/null")
    return error


def test_log_records_open_failure_with_os_error() -> None:
    log = ReconnectAttemptLog()
    attempt = log.record_open_failure(device="/dev/ttyUSB0", error=_open_error())
    assert attempt.attempt == 1
    assert attempt.device == "/dev/ttyUSB0"
    assert attempt.open_result == "serial_not_found"
    assert attempt.probe is None
    assert attempt.os_error == SerialOpenOsError("posix", errno.ENOENT, "ENOENT")
    payload = attempt.as_payload()
    assert payload["open"] == "serial_not_found"
    assert payload["osError"] == {
        "kind": "posix",
        "code": errno.ENOENT,
        "name": "ENOENT",
    }
    assert payload["probe"] is None
    assert isinstance(payload["atMs"], int)


def test_log_records_opened_attempt_with_probe() -> None:
    log = ReconnectAttemptLog()
    attempt = log.record_opened(device="COM12", probe="silent")
    assert attempt.open_result == "opened"
    assert attempt.probe == "silent"
    assert "osError" not in attempt.as_payload()


def test_log_history_is_bounded_and_attempts_keep_counting() -> None:
    log = ReconnectAttemptLog(limit=3)
    for _ in range(5):
        log.record_opened(device="/dev/ttyUSB0", probe=None)
    assert len(log) == 3
    assert log.total == 5
    assert [item.attempt for item in log] == [3, 4, 5]
    assert len(log.snapshot()) == 3


def test_default_limit_matches_documented_bound() -> None:
    log = ReconnectAttemptLog()
    for _ in range(MAX_RECONNECT_ATTEMPTS + 5):
        log.record_opened(device=None, probe=None)
    assert len(log) == MAX_RECONNECT_ATTEMPTS


def _poller() -> tuple[YaesuCatRadio, YaesuCatPoller]:
    radio = YaesuCatRadio("/dev/null", profile="ftx1", audio_driver=MagicMock())
    return radio, YaesuCatPoller(radio)


def _reconnect_that_ran(transport: Any) -> AsyncMock:
    """A reconnect that counts the attempt, as the real one does when it
    closes and opens the port (a call its cooldown skips does not)."""

    async def reconnect() -> None:
        transport.stats.reconnects += 1

    return AsyncMock(side_effect=reconnect)


def _awaiting_port(radio: YaesuCatRadio) -> None:
    """The startup state after a missing port: the poller's next attempt is
    the radio's own connect, identity gate included."""
    radio.last_error = "serial_not_found: ENOENT"  # noqa: SLF001
    radio.start_reconnect_recovery()
    assert radio.serial_open_error is not None


@pytest.mark.asyncio
async def test_poller_records_failed_reconnect_attempt() -> None:
    radio, poller = _poller()
    transport = radio._transport  # noqa: SLF001
    transport._maybe_reconnect_needed = lambda: True  # noqa: SLF001
    transport.reconnect = AsyncMock(side_effect=_open_error())  # noqa: SLF001
    await poller._try_reconnect()  # noqa: SLF001
    log = poller._reconnect_attempt_log  # noqa: SLF001
    assert log.total == 1
    latest = log.latest
    assert latest is not None
    assert latest.open_result == "serial_not_found"
    assert latest.device == "/dev/null"
    assert latest.os_error is not None
    assert latest.os_error.name == "ENOENT"
    # The health facts read the same radio-attached log.
    assert _serial_reconnect_attempts(radio)[-1]["open"] == "serial_not_found"


@pytest.mark.asyncio
async def test_poller_failed_open_without_os_error_class_is_not_opened() -> None:
    # A bare transport reopen can fail only at its open, whatever the error.
    radio, poller = _poller()
    transport = radio._transport  # noqa: SLF001
    transport._maybe_reconnect_needed = lambda: True  # noqa: SLF001
    transport.reconnect = AsyncMock(  # noqa: SLF001
        side_effect=_open_error_without_class()
    )
    await poller._try_reconnect()  # noqa: SLF001
    latest = poller._reconnect_attempt_log.latest  # noqa: SLF001
    assert latest is not None
    assert latest.open_result == "serial_unknown"
    assert latest.os_error is None
    assert latest.probe is None


@pytest.mark.asyncio
async def test_poller_records_nothing_for_skipped_reconnect() -> None:
    # The transport returns before its close/open on a cooldown. Nothing
    # ran, so there is no attempt to record (MOR-5664).
    radio, poller = _poller()
    transport = radio._transport  # noqa: SLF001
    transport._maybe_reconnect_needed = lambda: True  # noqa: SLF001
    transport.reconnect = AsyncMock()  # noqa: SLF001
    radio._connection_identity = RadioIdentity(  # noqa: SLF001
        status=RadioIdentityStatus.VERIFIED,
        expected_model="ftx1",
    )
    await poller._try_reconnect()  # noqa: SLF001
    assert poller._reconnect_attempt_log.total == 0  # noqa: SLF001


class _OsErrorCable(_Cable):
    """A cable whose missing port fails the open the way a real one does."""

    async def open(self, *args: Any, **kwargs: Any) -> tuple[Any, Any]:
        if not self.present:
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", "COM3")
        return await super().open(*args, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("port_back", [False, True], ids=["port-missing", "port-back"])
async def test_poller_records_the_real_reconnect_and_not_its_cooldown_skip(
    serial_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    port_back: bool,
) -> None:
    # Seen on hardware (MOR-5664): inside its 2 s cooldown the transport
    # returns without closing or opening anything, and the poller wrote
    # ``open=opened probe=answered`` for a port that did not exist.
    cable = _OsErrorCable("yaesu")
    monkeypatch.setattr(cat_transport, "open_serial_port", cable.open)
    radio = YaesuCatRadio("COM3", profile="ftx1", audio_driver=FakeAudioDriver())
    poller = YaesuCatPoller(radio)
    await _finish(serial_clock, radio.connect())
    identity = radio.connection_identity
    assert identity is not None
    assert identity.status is RadioIdentityStatus.VERIFIED
    transport = radio._transport  # noqa: SLF001
    transport._maybe_reconnect_needed = lambda: True  # noqa: SLF001

    cable.present = port_back
    await _finish(serial_clock, poller._try_reconnect())  # noqa: SLF001
    log = poller._reconnect_attempt_log  # noqa: SLF001
    attempt = log.latest
    assert log.total == 1
    assert attempt is not None
    assert attempt.device == "COM3"
    # Nothing was asked on the reopened port yet: the connect-time identity
    # above is not evidence about it.
    assert attempt.probe is None
    if port_back:
        assert attempt.open_result == "opened"
        assert attempt.os_error is None
    else:
        assert attempt.open_result == "serial_not_found"
        assert attempt.os_error == SerialOpenOsError("posix", errno.ENOENT, "ENOENT")
    opens = cable.opens
    assert (opens, transport.stats.reconnects) == (2 if port_back else 1, 1)

    # The poll loop retries inside the cooldown.
    await _finish(serial_clock, poller._try_reconnect())  # noqa: SLF001
    assert (cable.opens, transport.stats.reconnects) == (opens, 1)
    assert log.total == 1
    assert log.latest is attempt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        RadioIdentityStatus.VERIFIED,
        RadioIdentityStatus.UNVERIFIED,
        RadioIdentityStatus.IDENTITY_MISMATCH,
        RadioIdentityStatus.NO_RESPONSE,
    ],
)
async def test_poller_bare_reopen_reports_no_earlier_identity(
    status: RadioIdentityStatus,
) -> None:
    # A bare transport reopen asks nothing on the new port, and the record
    # is written before any read can run on it. The identity an earlier
    # connect recorded is not this attempt's evidence, whichever way it went.
    radio, poller = _poller()
    transport = radio._transport  # noqa: SLF001
    transport._maybe_reconnect_needed = lambda: True  # noqa: SLF001
    transport.reconnect = _reconnect_that_ran(transport)  # noqa: SLF001
    radio._connection_identity = RadioIdentity(  # noqa: SLF001
        status=status,
        expected_model="ftx1",
    )
    await poller._try_reconnect()  # noqa: SLF001
    latest = poller._reconnect_attempt_log.latest  # noqa: SLF001
    assert latest is not None
    assert latest.open_result == "opened"
    assert latest.probe is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "probe"),
    [
        (RadioIdentityStatus.VERIFIED, "answered"),
        (RadioIdentityStatus.IDENTITY_MISMATCH, "refused"),
        (RadioIdentityStatus.NO_RESPONSE, "silent"),
    ],
    ids=["answered", "refused", "silent"],
)
async def test_poller_records_the_probe_of_the_gate_run_on_this_port(
    status: RadioIdentityStatus, probe: str
) -> None:
    # The port was missing. The retry that opens it is the radio's own
    # connect, whose identity gate runs on that port: its verdict is this
    # attempt's evidence.
    radio, poller = _poller()
    _awaiting_port(radio)

    async def connect() -> None:
        radio._connection_identity = RadioIdentity(  # noqa: SLF001
            status=status,
            expected_model="ftx1",
        )

    radio.connect = connect  # type: ignore[method-assign]
    await poller._try_reconnect()  # noqa: SLF001
    latest = poller._reconnect_attempt_log.latest  # noqa: SLF001
    assert latest is not None
    assert latest.open_result == "opened"
    assert latest.probe == probe


@pytest.mark.asyncio
async def test_poller_gated_connect_open_failure_is_not_opened() -> None:
    radio, poller = _poller()
    _awaiting_port(radio)
    radio.connect = AsyncMock(side_effect=_open_error())  # type: ignore[method-assign]
    await poller._try_reconnect()  # noqa: SLF001
    latest = poller._reconnect_attempt_log.latest  # noqa: SLF001
    assert latest is not None
    assert latest.open_result == "serial_not_found"
    assert latest.os_error is not None
    assert latest.os_error.name == "ENOENT"
    assert latest.probe is None


@pytest.mark.asyncio
async def test_poller_gated_connect_failure_after_open_is_opened() -> None:
    # The port opened and the identity read on it failed: an attempt that
    # opened, with nothing probed.
    radio, poller = _poller()
    _awaiting_port(radio)
    radio.connect = AsyncMock(  # type: ignore[method-assign]
        side_effect=RadioConnectionError(
            "Failed to read the ftx1 identity on /dev/null: boom"
        )
    )
    await poller._try_reconnect()  # noqa: SLF001
    latest = poller._reconnect_attempt_log.latest  # noqa: SLF001
    assert latest is not None
    assert latest.open_result == "opened"
    assert latest.probe is None


@pytest.mark.asyncio
async def test_poller_silence_outranks_stale_verified_identity() -> None:
    # A mid-session drop keeps the connect-time verified identity; the
    # attempt must still record the link's current silence (MOR-5664).
    radio, poller = _poller()
    transport = radio._transport  # noqa: SLF001
    transport._maybe_reconnect_needed = lambda: True  # noqa: SLF001
    transport.reconnect = _reconnect_that_ran(transport)  # noqa: SLF001
    transport._link_health.no_reply = True  # noqa: SLF001
    transport._last_reconnect = 0  # noqa: SLF001
    radio._connection_identity = RadioIdentity(  # noqa: SLF001
        status=RadioIdentityStatus.VERIFIED,
        expected_model="ftx1",
    )
    await poller._try_reconnect()  # noqa: SLF001
    latest = poller._reconnect_attempt_log.latest  # noqa: SLF001
    assert latest is not None
    assert latest.open_result == "opened"
    assert latest.probe == "silent"


@pytest.mark.asyncio
async def test_poller_log_survives_poller_recreation() -> None:
    radio, poller = _poller()
    second = YaesuCatPoller(radio)
    assert second._reconnect_attempt_log is poller._reconnect_attempt_log  # noqa: SLF001


def test_health_schema_accepts_reconnect_attempts() -> None:
    log = ReconnectAttemptLog()
    log.record_open_failure(device="/dev/ttyUSB0", error=_open_error())
    log.record_opened(device="/dev/ttyUSB0", probe="silent")
    health = RadioHealthPublic(
        serverReachable=True,
        radioLink="reconnecting",
        readiness="recovering",
        likelyCause="radio_not_responding",
        sinceMs=0,
        reconnectAttempts=log.snapshot(),
    )
    attempts = health.reconnectAttempts
    assert attempts is not None
    assert [item.attempt for item in attempts] == [1, 2]
    assert attempts[0].open == "serial_not_found"
    assert attempts[0].osError is not None
    assert attempts[0].osError.code == errno.ENOENT
    assert attempts[1].probe == "silent"


def test_health_attempts_absent_without_log() -> None:
    radio = YaesuCatRadio("/dev/null", profile="ftx1", audio_driver=MagicMock())
    assert _serial_reconnect_attempts(radio) == []
