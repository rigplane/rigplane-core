"""MOR-3678 (#4317 gate review): the profile's cwText alone decides CW text.

The ``cw`` capability tag drives the decoder, console and keyer controls;
it is not a second gate on ``send_cw_text``. A CI-V profile with a
``send_cw`` command but no ``cw`` tag publishes ``cwText.supported: true``
and sends over HTTP, the WebSocket and the CLI alike; the same profile with
``[cw_text] supported = false`` is refused by all three with the same text.
Transports are mocked: nothing reaches a port and nothing is keyed.
"""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.backends.yaesu_cat.transport import CatTransportError
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.commands.commander import Priority
from rigplane.core.capabilities import CAP_CW
from rigplane.core.exceptions import ConnectionError, TimeoutError
from rigplane.core.types import CivFrame
from rigplane.rig_loader import load_rig
from rigplane.runtime.callable_support import supports_callable
from rigplane.runtime.radio import IcomRadio
from rigplane.testing.timing import await_until
from rigplane.web.server import WebConfig, WebServer, _serialize_cw_text
from rigplane_testkit.yaesu import FakeCatRadio
from test_cw_text_admission import _cli, _http, _ws
from test_cw_text_capability import _MINIMAL_TOML
from test_web_cw_http_control import _FakeWriter, _reader_for
from test_yaesu_audio import FakeAudioDriver

UNSUPPORTED = "CW Text Test does not support sending CW text yet"


def _radio(tmp_path: Path, cw_text: str = "") -> IcomRadio:
    text = _MINIMAL_TOML.format(
        commands_extra="send_cw = [0x17]\nstop_cw = [0x17]", cw_text=cw_text
    )
    assert 'features = ["tx", "cw"]' in text
    text = text.replace('features = ["tx", "cw"]', 'features = ["tx"]')
    path = tmp_path / "cw_text_test.toml"
    path.write_text(text, encoding="utf-8")
    profile = load_rig(path).to_profile()
    assert CAP_CW not in profile.capabilities
    radio = IcomRadio("192.0.2.1", profile=profile)
    radio._check_connected = lambda: None  # type: ignore[method-assign]  # noqa: SLF001
    radio._send_civ_expect = AsyncMock(  # type: ignore[method-assign]  # noqa: SLF001
        return_value=CivFrame(CONTROLLER_ADDR, radio._radio_addr, 0xFB)
    )
    return radio


def _sent(radio: IcomRadio) -> int:
    return radio._send_civ_expect.await_count  # type: ignore[attr-defined]  # noqa: SLF001


def test_profile_without_cw_tag_publishes_cw_text_support(tmp_path: Path) -> None:
    radio = _radio(tmp_path)
    assert _serialize_cw_text(radio.profile, radio)["supported"] is True
    assert supports_callable(radio.profile, "send_cw_text") is True


@pytest.mark.asyncio
async def test_http_sends_without_cw_tag(tmp_path: Path) -> None:
    radio = _radio(tmp_path)
    writer = await _http(radio, "CQ")  # type: ignore[arg-type]
    assert (writer.response_status, writer.response_body) == (200, {"text": "CQ"})
    assert _sent(radio) == 1


@pytest.mark.asyncio
async def test_websocket_sends_without_cw_tag(tmp_path: Path) -> None:
    radio = _radio(tmp_path)
    response = await _ws(radio, "CQ")  # type: ignore[arg-type]
    assert response["ok"] is True, response
    assert _sent(radio) == 1


@pytest.mark.asyncio
async def test_cli_sends_without_cw_tag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    radio = _radio(tmp_path)
    assert await _cli(radio, "CQ") == 0  # type: ignore[arg-type]
    assert "CW: CQ" in capsys.readouterr().out
    assert _sent(radio) == 1


_DISABLED = "[cw_text]\nsupported = false"


@pytest.mark.asyncio
async def test_disabled_profile_refused_alike_over_http(tmp_path: Path) -> None:
    radio = _radio(tmp_path, _DISABLED)
    writer = await _http(radio, "CQ")  # type: ignore[arg-type]
    assert (writer.response_status, writer.response_body) == (
        409,
        {"error": "unsupported_command", "message": UNSUPPORTED},
    )
    assert _sent(radio) == 0


@pytest.mark.asyncio
async def test_disabled_profile_refused_alike_over_websocket(tmp_path: Path) -> None:
    radio = _radio(tmp_path, _DISABLED)
    response = await _ws(radio, "CQ")  # type: ignore[arg-type]
    assert (response["ok"], response["error"], response["message"]) == (
        False,
        "unsupported_command",
        UNSUPPORTED,
    )
    assert _sent(radio) == 0


@pytest.mark.asyncio
async def test_disabled_profile_refused_alike_over_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    radio = _radio(tmp_path, _DISABLED)
    assert await _cli(radio, "CQ") == 1  # type: ignore[arg-type]
    captured = capsys.readouterr()
    assert f"Error: {UNSUPPORTED}" in captured.err
    assert "CW:" not in captured.out
    assert _sent(radio) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [None, "IC-7300"])
@pytest.mark.parametrize("outcome", ["ack", "ng", "timeout", "transport"])
async def test_http_stop_works_where_cw_text_can_be_sent(
    tmp_path: Path,
    model: str | None,
    outcome: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A radio that sends CW text must also stop it over the same endpoint
    # set, cw tag or not (#4317 gate review).
    radio = _radio(tmp_path) if model is None else IcomRadio("", model=model)
    radio._check_connected = lambda: None
    reply = parse_civ_frame(
        build_civ_frame(
            CONTROLLER_ADDR, radio._radio_addr, 0xFA if outcome == "ng" else 0xFB
        )
    )
    error = {
        "timeout": TimeoutError("CI-V response timed out"),
        "transport": ConnectionError("Radio disconnected"),
    }.get(outcome)
    radio._send_civ_raw = AsyncMock(  # type: ignore[method-assign]  # noqa: SLF001
        return_value=reply,
        side_effect=error,
    )
    with caplog.at_level(logging.DEBUG, logger="rigplane.runtime.radio"):
        writer = await _http_stop(radio)
    assert writer.response_status == (500 if error else 200), writer.response_body
    if error:
        assert writer.response_body == {
            "error": "command_failed",
            "message": str(error),
        }
    else:
        assert writer.response_body == {}
        assert not any(record.levelno >= logging.WARNING for record in caplog.records)
    radio._send_civ_raw.assert_awaited_once_with(
        radio._commands.stop_cw(to_addr=radio._radio_addr), priority=Priority.IMMEDIATE
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["ftx1", "g7250"])
async def test_http_stop_respects_real_profile_commands(model: str) -> None:
    if model == "ftx1":
        radio = YaesuCatRadio("/dev/null", profile=model)
        radio._transport._connected = True
        radio._transport.write = AsyncMock()
        assert not radio.supports_command("stop_cw")
        assert radio.supports_command("send_cw")
        writer = await _http_stop(radio)
        assert writer.response_status == 200, writer.response_body
        assert writer.response_body == {}
        radio._transport.write.assert_awaited_once_with("KY00;")
    else:
        radio = IcomRadio("", model="G7250")
        radio._check_connected = lambda: None
        radio._send_civ_raw = AsyncMock()
        assert "stop_cw" in radio.profile.absent_command_names
        writer = await _http_stop(radio)
        assert writer.response_status == 409, writer.response_body
        assert writer.response_body["error"] == "unsupported_command"
        radio._send_civ_raw.assert_not_awaited()


@pytest.mark.asyncio
async def test_http_ftx1_stop_with_idle_keyer_succeeds() -> None:
    """MOR-5656: an idle FTX-1 answers "?;" to KY00; -- nothing to stop.

    Real ``YaesuCatRadio`` over the TCP ``FakeCatRadio`` refusing ``KY``;
    RED on ea36aca14c (HTTP 500 command_failed).
    """
    fake = FakeCatRadio()
    fake.reject("KY")
    await fake.start()
    try:
        radio = YaesuCatRadio(
            device=fake.device_url,
            profile="ftx1",
            audio_driver=FakeAudioDriver(),  # type: ignore[arg-type]
        )
        try:
            await radio.connect()
            assert await await_until(lambda: radio.connected, timeout=5.0)
            writer = await _http_stop(radio)
            assert await await_until(lambda: "KY00;" in fake.commands, timeout=5.0)
        finally:
            await radio.disconnect()
    finally:
        await fake.stop()
    assert writer.response_status == 200, writer.response_body
    assert writer.response_body == {}


@pytest.mark.asyncio
async def test_http_ftx1_stop_transport_error_stays_an_error() -> None:
    radio = YaesuCatRadio("/dev/null", profile="ftx1")
    radio._transport._connected = True
    radio._transport.write = AsyncMock(side_effect=CatTransportError("port closed"))
    writer = await _http_stop(radio)
    assert writer.response_status == 500, writer.response_body
    radio._transport.write.assert_awaited_once_with("KY00;")


async def _http_stop(radio: IcomRadio | YaesuCatRadio) -> _FakeWriter:
    srv = WebServer(radio, WebConfig(host="127.0.0.1", port=0))  # type: ignore[arg-type]
    writer = _FakeWriter()
    await srv._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/radio/cw/stop",
        headers={"content-length": "0"},
        reader=_reader_for(b""),
    )
    return writer
