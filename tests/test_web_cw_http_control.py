"""HTTP CW control endpoints for local app integrations."""

from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from rigplane.capabilities import CAP_CW
from rigplane.runtime.controller_authority import ControllerError
from rigplane.web.server import WebConfig, WebServer


class _FakeWriter:
    def __init__(self) -> None:
        self.buffer = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None

    def get_extra_info(self, name: str, default=None):
        if name == "peername":
            return ("127.0.0.1", 55555)
        return default

    @property
    def response_status(self) -> int:
        line = self.buffer.split(b"\r\n", 1)[0]
        return int(line.split(b" ")[1])

    @property
    def response_body(self) -> dict:
        body = self.buffer.split(b"\r\n\r\n", 1)[1]
        return json.loads(body) if body else {}


def _reader_for(payload: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(payload)
    reader.feed_eof()
    return reader


def _cw_radio() -> MagicMock:
    radio = MagicMock()
    radio.capabilities = {CAP_CW}
    radio.send_cw_text = AsyncMock()
    radio.stop_cw_text = AsyncMock()
    return radio


@pytest.mark.asyncio
async def test_http_cw_send_calls_radio_send_cw_text() -> None:
    radio = _cw_radio()
    srv = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    payload = json.dumps({"text": "CQ CQ DE KN4KYD"}).encode()
    writer = _FakeWriter()

    await srv._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/radio/cw/send",
        headers={"content-length": str(len(payload))},
        reader=_reader_for(payload),
    )

    assert writer.response_status == 200
    assert writer.response_body == {"text": "CQ CQ DE KN4KYD"}
    radio.send_cw_text.assert_awaited_once_with("CQ CQ DE KN4KYD")


@pytest.mark.asyncio
async def test_http_cw_stop_calls_radio_stop_cw_text() -> None:
    radio = _cw_radio()
    srv = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = _FakeWriter()

    await srv._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/radio/cw/stop",
        headers={"content-length": "0"},
        reader=_reader_for(b""),
    )

    assert writer.response_status == 200
    assert writer.response_body == {}
    radio.stop_cw_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_http_cw_send_respects_read_only_mode() -> None:
    radio = _cw_radio()
    srv = WebServer(radio, WebConfig(host="127.0.0.1", port=0, read_only=True))
    payload = json.dumps({"text": "CQ"}).encode()
    writer = _FakeWriter()

    await srv._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/radio/cw/send",
        headers={"content-length": str(len(payload))},
        reader=_reader_for(payload),
    )

    assert writer.response_status == 403
    assert writer.response_body["error"] == "read_only"
    radio.send_cw_text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("controller_tx_unsupported", 403),
        ("radio_tx_unowned", 409),
        ("controller_not_ready", 503),
    ],
)
async def test_http_cw_send_surfaces_controller_error_status_and_code(
    code: str, status: int
) -> None:
    radio = _cw_radio()
    radio.send_cw_text = AsyncMock(side_effect=ControllerError(code, status))
    srv = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    payload = json.dumps({"text": "CQ"}).encode()
    writer = _FakeWriter()

    await srv._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/radio/cw/send",
        headers={"content-length": str(len(payload))},
        reader=_reader_for(payload),
    )

    assert writer.response_status == status
    assert writer.response_body == {"error": code, "message": code}


@pytest.mark.asyncio
async def test_http_cw_send_remote_controller_session_returns_controller_tx_unsupported() -> (
    None
):
    radio = _cw_radio()
    srv = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    radio._controller_authority = srv._controller  # noqa: SLF001
    srv._controller._is_ready = lambda: True  # type: ignore[method-assign]  # noqa: SLF001
    await srv._controller.set_mode("remote")  # noqa: SLF001
    lease = srv._controller.acquire("pro")  # noqa: SLF001
    primary = srv._controller.attach(str(lease["controller_key"]), "primary", "native")  # noqa: SLF001
    srv._controller.register_control(primary)  # noqa: SLF001
    payload = json.dumps({"text": "CQ"}).encode()
    writer = _FakeWriter()

    with srv._controller.bind(primary):  # noqa: SLF001
        await srv._handle_radio_control(  # noqa: SLF001
            "/api/v1/radio/cw/send",
            writer,  # type: ignore[arg-type]
            headers={"content-length": str(len(payload))},
            reader=_reader_for(payload),
        )

    assert writer.response_status == 403
    assert writer.response_body == {
        "error": "controller_tx_unsupported",
        "message": "controller_tx_unsupported",
    }
    radio.send_cw_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_http_cw_send_unexpected_failure_returns_typed_500_and_logs_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    radio = _cw_radio()
    radio.send_cw_text = AsyncMock(
        side_effect=OSError(
            "cannot open /Users/moroz/secret.key with token=mysecret123456"
        )
    )
    srv = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    payload = json.dumps({"text": "CQ"}).encode()
    writer = _FakeWriter()

    with caplog.at_level(logging.ERROR):
        await srv._handle_http(  # noqa: SLF001
            writer,  # type: ignore[arg-type]
            "POST",
            "/api/v1/radio/cw/send",
            headers={"content-length": str(len(payload))},
            reader=_reader_for(payload),
        )

    assert writer.response_status == 500
    body = writer.response_body
    assert body["error"] == "command_failed"
    assert "/Users/moroz" not in body["message"]
    assert "secret.key" not in body["message"]
    assert "mysecret123456" not in body["message"]
    assert "<path>" in body["message"]
    assert "<REDACTED>" in body["message"]
    assert any(
        rec.levelno == logging.ERROR and rec.exc_info is not None
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_http_cw_send_unexpected_runtime_error_returns_typed_500_and_logs_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    radio = _cw_radio()
    radio.send_cw_text = AsyncMock(side_effect=RuntimeError("boom at /tmp/cw.lock"))
    srv = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    payload = json.dumps({"text": "CQ"}).encode()
    writer = _FakeWriter()

    with caplog.at_level(logging.ERROR):
        await srv._handle_http(  # noqa: SLF001
            writer,  # type: ignore[arg-type]
            "POST",
            "/api/v1/radio/cw/send",
            headers={"content-length": str(len(payload))},
            reader=_reader_for(payload),
        )

    assert writer.response_status == 500
    body = writer.response_body
    assert body["error"] == "command_failed"
    assert "/tmp/cw.lock" not in body["message"]
    assert "<path>" in body["message"]
    assert any(
        rec.levelno == logging.ERROR and rec.exc_info is not None
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_http_cw_stop_surfaces_controller_error_and_typed_500(
    caplog: pytest.LogCaptureFixture,
) -> None:
    radio = _cw_radio()
    radio.stop_cw_text = AsyncMock(
        side_effect=ControllerError("controller_not_ready", 503)
    )
    srv = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = _FakeWriter()

    await srv._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/radio/cw/stop",
        headers={"content-length": "0"},
        reader=_reader_for(b""),
    )

    assert writer.response_status == 503
    assert writer.response_body == {
        "error": "controller_not_ready",
        "message": "controller_not_ready",
    }

    radio.stop_cw_text = AsyncMock(side_effect=OSError())
    writer2 = _FakeWriter()
    with caplog.at_level(logging.ERROR):
        await srv._handle_http(  # noqa: SLF001
            writer2,  # type: ignore[arg-type]
            "POST",
            "/api/v1/radio/cw/stop",
            headers={"content-length": "0"},
            reader=_reader_for(b""),
        )

    assert writer2.response_status == 500
    assert writer2.response_body == {"error": "command_failed", "message": "OSError"}
    assert any(
        rec.levelno == logging.ERROR and rec.exc_info is not None
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_http_commands_cw_send_surfaces_controller_error() -> None:
    radio = _cw_radio()
    radio.send_cw_text = AsyncMock(
        side_effect=ControllerError("radio_tx_unowned", 409)
    )
    srv = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    payload = json.dumps({"name": "send_cw_text", "params": {"text": "CQ"}}).encode()
    writer = _FakeWriter()

    await srv._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/commands",
        headers={"content-length": str(len(payload))},
        reader=_reader_for(payload),
    )

    assert writer.response_status == 409
    assert writer.response_body == {
        "error": "radio_tx_unowned",
        "message": "radio_tx_unowned",
    }
