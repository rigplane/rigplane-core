"""MOR-5664: per-attempt serial reconnect bookkeeping and health exposure."""

from __future__ import annotations

import errno
from unittest.mock import AsyncMock, MagicMock

import pytest

from rigplane.backends.yaesu_cat.poller import YaesuCatPoller
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.reconnect_attempts import (
    MAX_RECONNECT_ATTEMPTS,
    ReconnectAttemptLog,
)
from rigplane.core.serial_open import SerialOpenOsError
from rigplane.exceptions import ConnectionError as RadioConnectionError
from rigplane.radio_protocol import RadioIdentity, RadioIdentityStatus
from rigplane.web.runtime_helpers import _serial_reconnect_attempts
from rigplane.web.state_schema import RadioHealthPublic


def _open_error() -> RadioConnectionError:
    cause = FileNotFoundError(errno.ENOENT, "No such file or directory")
    error = RadioConnectionError("serial_not_found: ENOENT")
    error.__cause__ = cause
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
    assert payload["osError"] == {"kind": "posix", "code": errno.ENOENT, "name": "ENOENT"}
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
async def test_poller_records_opened_silent_attempt() -> None:
    radio, poller = _poller()
    transport = radio._transport  # noqa: SLF001
    transport._maybe_reconnect_needed = lambda: True  # noqa: SLF001
    transport.reconnect = AsyncMock()  # noqa: SLF001
    transport._link_health.no_reply = True  # noqa: SLF001
    transport._last_reconnect = 0  # noqa: SLF001
    await poller._try_reconnect()  # noqa: SLF001
    latest = poller._reconnect_attempt_log.latest  # noqa: SLF001
    assert latest is not None
    assert latest.open_result == "opened"
    assert latest.probe == "silent"


@pytest.mark.asyncio
async def test_poller_records_refused_probe_on_identity_mismatch() -> None:
    radio, poller = _poller()
    transport = radio._transport  # noqa: SLF001
    transport._maybe_reconnect_needed = lambda: True  # noqa: SLF001
    transport.reconnect = AsyncMock()  # noqa: SLF001
    radio._connection_identity = RadioIdentity(  # noqa: SLF001
        status=RadioIdentityStatus.IDENTITY_MISMATCH,
        expected_model="ftx1",
    )
    await poller._try_reconnect()  # noqa: SLF001
    latest = poller._reconnect_attempt_log.latest  # noqa: SLF001
    assert latest is not None
    assert latest.open_result == "opened"
    assert latest.probe == "refused"


@pytest.mark.asyncio
async def test_poller_silence_outranks_stale_verified_identity() -> None:
    # A mid-session drop keeps the connect-time verified identity; the
    # attempt must still record the link's current silence (MOR-5664).
    radio, poller = _poller()
    transport = radio._transport  # noqa: SLF001
    transport._maybe_reconnect_needed = lambda: True  # noqa: SLF001
    transport.reconnect = AsyncMock()  # noqa: SLF001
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
