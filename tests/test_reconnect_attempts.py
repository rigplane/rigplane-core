"""MOR-5664: what each reopen of a serial link observed, recorded at the open."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.backends.yaesu_cat import transport as cat_transport
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.reconnect_attempts import (
    MAX_RECONNECT_ATTEMPTS,
    ReconnectAttempt,
    ReconnectAttemptLog,
    ReconnectAttemptsCapable,
)
from rigplane.core.serial_open import SerialOpenOsError
from rigplane.testing.timing import VirtualClock, await_until, virtual_clock
from rigplane.web import server as web_server
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.state_schema import (
    ReconnectAttemptPublic,
    ServerStatePublic,
)

from test_icom7610_serial_radio import _FakeUsbAudioDriver
from test_serial_link_health import _Cable, _finish, _patch_serial_monotonic
from test_web_server import _ws_connect, _ws_recv_frame
from test_yaesu_audio import FakeAudioDriver

_DEVICE = "COM3"
_NOT_FOUND_OS_ERROR = SerialOpenOsError("posix", errno.ENOENT, "ENOENT")


def _not_found() -> FileNotFoundError:
    return FileNotFoundError(errno.ENOENT, "No such file or directory", _DEVICE)


async def _raises(error: BaseException) -> tuple[Any, Any]:
    raise error


async def _opens() -> tuple[Any, Any]:
    return "reader", "writer"


# ---------------------------------------------------------------- the log


async def test_nothing_is_recorded_before_the_first_successful_open() -> None:
    log = ReconnectAttemptLog()
    with pytest.raises(FileNotFoundError):
        await log.open(_DEVICE, _raises(_not_found()))
    await log.open(_DEVICE, _opens())
    assert log.attempts == ()


async def test_each_open_after_the_first_success_is_one_attempt() -> None:
    log = ReconnectAttemptLog()
    await log.open(_DEVICE, _opens())
    with pytest.raises(FileNotFoundError):
        await log.open(_DEVICE, _raises(_not_found()))
    assert await log.open("/dev/ttyUSB1", _opens()) == ("reader", "writer")

    failed, opened = log.attempts
    assert failed == ReconnectAttempt(
        attempt=1,
        at_epoch_ms=failed.at_epoch_ms,
        device=_DEVICE,
        open_result="serial_not_found",
        os_error=_NOT_FOUND_OS_ERROR,
    )
    assert isinstance(failed.at_epoch_ms, int)
    assert opened == ReconnectAttempt(
        attempt=2,
        at_epoch_ms=opened.at_epoch_ms,
        device="/dev/ttyUSB1",
        open_result="opened",
        os_error=None,
    )


async def test_a_cancelled_open_is_not_an_outcome() -> None:
    log = ReconnectAttemptLog()
    await log.open(_DEVICE, _opens())
    with pytest.raises(asyncio.CancelledError):
        await log.open(_DEVICE, _raises(asyncio.CancelledError()))
    assert log.attempts == ()


async def test_history_is_bounded_and_attempt_numbers_keep_counting() -> None:
    log = ReconnectAttemptLog()
    # The first open is the link's first success and records nothing; the
    # MAX + 5 attempts after it are numbered past the retained window.
    for _ in range(MAX_RECONNECT_ATTEMPTS + 6):
        await log.open(_DEVICE, _opens())
    assert len(log.attempts) == MAX_RECONNECT_ATTEMPTS
    assert log.attempts[0].attempt == 6
    assert log.attempts[-1].attempt == MAX_RECONNECT_ATTEMPTS + 5


async def test_each_recorded_attempt_writes_one_log_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log = ReconnectAttemptLog()
    with caplog.at_level(logging.INFO, logger="rigplane.core.reconnect_attempts"):
        await log.open(_DEVICE, _opens())
        with pytest.raises(FileNotFoundError):
            await log.open(_DEVICE, _raises(_not_found()))
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "rigplane.core.reconnect_attempts"
    ]
    assert len(messages) == 1
    assert (
        f"serial link: reopen attempt 1 on {_DEVICE}: open=serial_not_found "
        "os_error=posix/2/ENOENT"
    ) in messages[0]


# ------------------------------------------------- the two production links


class _NotFoundCable(_Cable):
    """The shared fake cable; a missing port fails the open like a removed device."""

    async def open(self, *args: Any, **kwargs: Any) -> tuple[Any, Any]:
        if not self.present:
            raise _not_found()
        return await super().open(*args, **kwargs)


def _cat_link(cable: _NotFoundCable, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(cat_transport, "open_serial_port", cable.open)
    return cat_transport.YaesuCatTransport(device=_DEVICE)


def _civ_link(cable: _NotFoundCable) -> SerialCivLink:
    return SerialCivLink(
        device=_DEVICE, open_serial_connection=cable.open, require_optional_deps=False
    )


@virtual_clock
@pytest.mark.parametrize("kind", ["cat", "civ"])
async def test_link_records_only_the_opens_after_its_first_success(
    clock: VirtualClock, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_serial_monotonic(clock, monkeypatch)
    cable = _NotFoundCable("yaesu" if kind == "cat" else "icom")
    failed_open = (
        cat_transport.CatTransportError if kind == "cat" else FileNotFoundError
    )
    link = _cat_link(cable, monkeypatch) if kind == "cat" else _civ_link(cable)
    try:
        # The first connect fails: the port was never open, so nothing is kept.
        cable.present = False
        with pytest.raises(failed_open):
            await _finish(clock, link.connect())
        assert link.reconnect_attempts() == ()

        # The first successful open is a connect, not a reconnect.
        cable.present = True
        await _finish(clock, link.connect())
        assert link.reconnect_attempts() == ()

        cable.present = False
        await _finish(clock, link.close() if kind == "cat" else link.disconnect())
        with pytest.raises(failed_open):
            await _finish(clock, link.connect())
        (failed,) = link.reconnect_attempts()
        assert failed == ReconnectAttempt(
            attempt=1,
            at_epoch_ms=failed.at_epoch_ms,
            device=_DEVICE,
            open_result="serial_not_found",
            os_error=_NOT_FOUND_OS_ERROR,
        )

        cable.present = True
        await _finish(clock, link.connect())
        assert [item.open_result for item in link.reconnect_attempts()] == [
            "serial_not_found",
            "opened",
        ]
        assert [item.attempt for item in link.reconnect_attempts()] == [1, 2]
    finally:
        await _finish(clock, link.close() if kind == "cat" else link.disconnect())


# ------------------------------------------- the production web server


async def _collect_state_updates(
    reader: asyncio.StreamReader, sink: list[dict[str, Any]]
) -> None:
    """Keep every control-WebSocket message as JSON in *sink*."""
    while True:
        try:
            _, payload = await _ws_recv_frame(reader, timeout=3600.0)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError):
            return
        try:
            sink.append(json.loads(payload))
        except ValueError:
            continue


def _socket_health(sink: list[dict[str, Any]]) -> dict[str, Any] | None:
    """``radioHealth`` from the newest state update that carries it, if any."""
    for message in reversed(sink):
        if message.get("type") != "state_update":
            continue
        data = message["data"]
        health = (
            data.get("changed", {}).get("radioHealth")
            if data.get("type") == "delta"
            else (data.get("data") or {}).get("radioHealth")
        )
        if health is not None:
            return health
    return None


async def _state_with_attempts(
    clock: VirtualClock, server: WebServer, count: int
) -> dict[str, Any]:
    """Elapse virtual time until the public state carries *count* attempts."""
    for _ in range(400):
        state = await _api_state(server)
        if len(state["radioHealth"].get("reconnectAttempts", ())) >= count:
            return state
        await clock.elapse(0.2)
    pytest.fail(f"the public state never carried {count} reopen attempts")


async def _socket_health_with_attempts(
    clock: VirtualClock, server: WebServer, sink: list[dict[str, Any]], count: int
) -> dict[str, Any]:
    for _ in range(100):
        health = _socket_health(sink)
        if health is not None and len(health.get("reconnectAttempts", ())) >= count:
            return health
        await clock.elapse(0.2)
    pytest.fail(f"the control WebSocket never carried {count} reopen attempts")


async def _api_state(server: WebServer) -> dict[str, Any]:
    """``GET /api/v1/state`` from the running production server."""

    async def request() -> dict[str, Any]:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            writer.write(
                "GET /api/v1/state HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                "Content-Length: 0\r\nConnection: close\r\n\r\n".encode("ascii")
            )
            await writer.drain()
            headers = await reader.readuntil(b"\r\n\r\n")
            assert headers.split(b"\r\n", 1)[0] == b"HTTP/1.1 200 OK"
            length = next(
                int(line.split(b":", 1)[1])
                for line in headers.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            return json.loads(await reader.readexactly(length))
        finally:
            writer.close()
            await writer.wait_closed()

    task = asyncio.create_task(request())
    try:
        await await_until(task.done, interval=0.001, description="state response")
        return task.result()
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _assert_radio_gone(state: dict[str, Any]) -> None:
    connection = state["connection"]
    assert connection["rigConnected"] is False
    assert connection["radioReady"] is False
    assert state["radioHealth"]["radioLink"] == "reconnecting"


@virtual_clock
@pytest.mark.usefixtures("isolated_eibi_cache")
@pytest.mark.parametrize("personality", ["icom", "yaesu"])
async def test_failed_reopen_reaches_http_and_control_socket_while_radio_is_gone(
    clock: VirtualClock, personality: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed reopen is public at once, over HTTP and the control socket.

    Both transports serve the same attempt while the radio is still gone,
    two identical failures advance the health revision but not the age of
    the unchanged verdict, and the response validates against the public
    schema.
    """
    _patch_serial_monotonic(clock, monkeypatch)
    # The server's broadcast throttle and the health age read their module's
    # own ``time.monotonic``. Keep those on the virtual clock too: on the real
    # one the 50 ms re-broadcast waits out real time the test never spends, so
    # only ``clock.elapse`` may decide when a deferred broadcast goes out.
    monkeypatch.setattr(web_server, "time", SimpleNamespace(monotonic=clock))
    cable = _NotFoundCable(personality)
    if personality == "icom":
        link = _civ_link(cable)
        radio = Ic7300SerialRadio(
            device=_DEVICE,
            civ_link=link,
            audio_driver=_FakeUsbAudioDriver(),
            _enumerate_serial_ports_fn=lambda: [],
        )
    else:
        monkeypatch.setattr(cat_transport, "open_serial_port", cable.open)
        radio = YaesuCatRadio(
            device=_DEVICE, profile="ftx1", audio_driver=FakeAudioDriver()
        )
    assert isinstance(radio, ReconnectAttemptsCapable)
    assert radio.reconnect_attempts() == ()

    server = WebServer(
        radio,
        WebConfig(host="127.0.0.1", port=0, discovery=False, read_only=True),
    )
    sink: list[dict[str, Any]] = []
    collector: asyncio.Task[None] | None = None
    socket_writer: asyncio.StreamWriter | None = None
    try:
        await _finish(clock, radio.connect())
        assert radio.reconnect_attempts() == ()
        await _finish(clock, server.start())
        connect = asyncio.create_task(
            _ws_connect("127.0.0.1", server.port, "/api/v1/ws")
        )
        await await_until(connect.done, interval=0.001, description="ws upgrade")
        socket_reader, socket_writer, _ = connect.result()
        collector = asyncio.create_task(_collect_state_updates(socket_reader, sink))

        # The cable is gone and the link drops: the production poller reopens.
        cable.present = False
        cable.reader.feed_eof()

        first = await _state_with_attempts(clock, server, count=1)
        _assert_radio_gone(first)
        first_health = first["radioHealth"]
        assert first_health["reconnectAttempts"] == [
            {
                "attempt": 1,
                "atMs": first_health["reconnectAttempts"][0]["atMs"],
                "device": _DEVICE,
                "open": "serial_not_found",
                "osError": {"kind": "posix", "code": errno.ENOENT, "name": "ENOENT"},
            }
        ]
        ServerStatePublic.model_validate(first)

        # The connected control socket carried the same attempt.
        socket_first = await _socket_health_with_attempts(clock, server, sink, count=1)
        assert socket_first["reconnectAttempts"] == first_health["reconnectAttempts"]

        # The next retry fails the same way: a new attempt, the same verdict.
        second = await _state_with_attempts(clock, server, count=2)
        _assert_radio_gone(second)
        second_health = second["radioHealth"]
        attempts = second_health["reconnectAttempts"]
        assert [item["open"] for item in attempts] == [
            "serial_not_found",
            "serial_not_found",
        ]
        assert [item["attempt"] for item in attempts] == [1, 2]
        for fact in ("radioLink", "readiness", "likelyCause", "lastError", "osError"):
            assert second_health[fact] == first_health[fact], fact
        assert second["healthRevision"] > first["healthRevision"]
        assert second_health["sinceMs"] > first_health["sinceMs"]
        ServerStatePublic.model_validate(second)

        # The cable is back: the successful reopen is the next attempt.
        cable.present = True
        for _ in range(100):
            state = await _api_state(server)
            if state["connection"]["radioReady"] is True:
                break
            await clock.elapse(0.2)
        else:
            pytest.fail("the radio never recovered")
        assert state["radioHealth"]["radioLink"] == "connected"
        reopened = state["radioHealth"]["reconnectAttempts"]
        assert reopened[-1]["open"] == "opened"
        assert reopened[-1]["attempt"] == attempts[-1]["attempt"] + 1
        assert "osError" not in reopened[-1]
        ServerStatePublic.model_validate(state)
    finally:
        if collector is not None:
            collector.cancel()
            await asyncio.gather(collector, return_exceptions=True)
        if socket_writer is not None:
            socket_writer.close()
            try:
                await socket_writer.wait_closed()
            except Exception:
                pass
        try:
            await _finish(clock, server.stop())
        finally:
            await _finish(clock, radio.disconnect())


# ------------------------------------------------------------- the wire row


def test_wire_row_carries_the_record_and_tolerates_unknown_open_classes() -> None:
    payload = ReconnectAttemptPublic.from_record(
        ReconnectAttempt(7, 1_700_000_000_000, "/dev/ttyUSB0", "serial_hot_plugged")
    )
    assert payload.model_dump(exclude_unset=True) == {
        "attempt": 7,
        "atMs": 1_700_000_000_000,
        "device": "/dev/ttyUSB0",
        "open": "serial_hot_plugged",
    }
    failed = ReconnectAttemptPublic.from_record(
        ReconnectAttempt(
            8, 1_700_000_000_001, "/dev/ttyUSB0", "serial_busy", _NOT_FOUND_OS_ERROR
        )
    )
    assert failed.model_dump(exclude_unset=True)["osError"] == {
        "kind": "posix",
        "code": errno.ENOENT,
        "name": "ENOENT",
    }
    with pytest.raises(ValueError):
        ReconnectAttemptPublic.model_validate({"attempt": 9, "atMs": 1, "device": None})


def test_radios_without_a_serial_link_report_no_attempts() -> None:
    read = WebServer._reconnect_attempt_payloads
    assert read(SimpleNamespace(_radio=None)) == []
    assert read(SimpleNamespace(_radio=object())) == []
    serial = SimpleNamespace(
        reconnect_attempts=lambda: (
            ReconnectAttempt(3, 4000, "/dev/ttyUSB0", "serial_busy"),
        )
    )
    assert read(SimpleNamespace(_radio=serial)) == [
        {"attempt": 3, "atMs": 4000, "device": "/dev/ttyUSB0", "open": "serial_busy"}
    ]
