"""WebRTC capability-exposure tests (MOR-308 / A2.4).

The throwaway ``POST /api/v1/rtc/offer`` signaling scaffold and its
``web/rtc.py`` module were removed in A2.4. The real WebRTC offer path is the
gated stateless SDP-exchange entrypoint covered by
``tests/test_webrtc_sdp_entrypoint.py``.

What remains here is the *capability advertising* surface that survives the
scaffold removal: the ``hasWebrtc`` flag in ``/api/v1/info`` and the ``webrtc``
block in ``/api/v1/capabilities`` (a stable API-contract field). Both source
their availability from the canonical ``webrtc_available()`` in
``rigplane.web.transport.webrtc``, re-exported into ``server`` so it can be
patched here without installing the ``[webrtc]`` extra.
"""

from __future__ import annotations

import asyncio
import builtins
import json
import threading
from types import ModuleType
from unittest.mock import AsyncMock, Mock, patch

import pytest

from rigplane.web.server import WebConfig, WebServer
from rigplane.web.transport.webrtc import webrtc_available
from rigplane.web.transport.webrtc_contract import WebRtcTransportStatus


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeWriter:
    """Minimal asyncio.StreamWriter stand-in that captures bytes."""

    def __init__(self) -> None:
        self.buffer = bytearray()

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        pass


def _parse_response(writer: _FakeWriter) -> tuple[int, dict]:
    """Extract HTTP status code and JSON body from captured response."""
    text = writer.buffer.decode("ascii", errors="replace")
    status_line = text.split("\r\n", 1)[0]
    status_code = int(status_line.split(" ", 2)[1])
    body_start = text.index("\r\n\r\n") + 4
    body = json.loads(text[body_start:]) if text[body_start:] else {}
    return status_code, body


def _make_radio(*, audio: bool = True, caps: set[str] | None = None):
    """Build a fake radio, optionally implementing AudioCapable."""
    from rigplane.radio_protocol import AudioCapable, ScopeCapable

    bases: list[type] = [ScopeCapable]
    if audio:
        bases.append(AudioCapable)

    class _FakeRadio(*bases):  # type: ignore[misc]
        pass

    radio = _FakeRadio()
    radio.model = "IC-7610"
    radio.connected = True
    radio.control_connected = False
    radio.radio_ready = True
    radio.capabilities = caps if caps is not None else {"audio", "scope"}
    return radio


# ---------------------------------------------------------------------------
# /api/v1/info — hasWebrtc flag
# ---------------------------------------------------------------------------


class TestInfoHasWebrtc:
    """The ``hasWebrtc`` capability flag in /api/v1/info."""

    @pytest.mark.asyncio
    async def test_false_when_aiortc_unavailable(self):
        srv = WebServer(radio=None)
        writer = _FakeWriter()

        with patch("rigplane.web.server.webrtc_available", return_value=False):
            await srv._serve_info(writer)  # noqa: SLF001

        _, body = _parse_response(writer)
        assert body["capabilities"]["hasWebrtc"] is False

    @pytest.mark.asyncio
    async def test_true_when_available_with_audio(self):
        radio = _make_radio()
        srv = WebServer(radio=radio)
        writer = _FakeWriter()

        with patch("rigplane.web.server.webrtc_available", return_value=True):
            await srv._serve_info(writer)  # noqa: SLF001

        _, body = _parse_response(writer)
        assert body["capabilities"]["hasWebrtc"] is True

    @pytest.mark.asyncio
    async def test_false_when_no_audio_cap(self):
        radio = _make_radio(audio=False, caps={"scope"})
        srv = WebServer(radio=radio)
        writer = _FakeWriter()

        # aiortc present, but the radio lacks the audio capability.
        with patch("rigplane.web.server.webrtc_available", return_value=True):
            await srv._serve_info(writer)  # noqa: SLF001

        _, body = _parse_response(writer)
        assert body["capabilities"]["hasWebrtc"] is False


# ---------------------------------------------------------------------------
# /api/v1/capabilities — webrtc block (stable API-contract field)
# ---------------------------------------------------------------------------


class TestCapabilitiesWebrtcBlock:
    """The ``webrtc`` block in /api/v1/capabilities."""

    @pytest.mark.asyncio
    async def test_present_and_unavailable_by_default(self):
        srv = WebServer(radio=None, config=WebConfig(radio_model="IC-7610"))
        writer = _FakeWriter()

        with patch("rigplane.web.server.webrtc_available", return_value=False):
            await srv._serve_capabilities(writer)  # noqa: SLF001

        _, body = _parse_response(writer)
        assert "webrtc" in body
        assert body["webrtc"]["available"] is False
        # Transport gate defaults OFF.
        assert body["webrtc"]["enabled"] is False

    @pytest.mark.asyncio
    async def test_reflects_available_and_enabled_gate(self):
        srv = WebServer(
            radio=None,
            config=WebConfig(webrtc_enabled=True, radio_model="IC-7610"),
        )
        writer = _FakeWriter()

        with patch("rigplane.web.server.webrtc_available", return_value=True):
            await srv._serve_capabilities(writer)  # noqa: SLF001

        _, body = _parse_response(writer)
        assert body["webrtc"]["available"] is True
        assert body["webrtc"]["enabled"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "aiortc_available", [True, False], ids=["installed", "missing"]
)
async def test_first_capabilities_uses_startup_webrtc_probe(
    monkeypatch: pytest.MonkeyPatch, aiortc_available: bool
) -> None:
    server = WebServer(
        None,
        WebConfig(host="127.0.0.1", port=0, discovery=False, radio_model="IC-7610"),
    )
    loop_thread = threading.get_ident()
    real_import = builtins.__import__
    real_start_server = asyncio.start_server
    expected_imports = ["aiortc", "av"] if aiortc_available else ["aiortc"]
    imports: list[str] = []

    async def start_listener(*args, **kwargs) -> asyncio.Server:
        assert imports == expected_imports
        assert webrtc_available.cache_info().currsize == 1
        return await real_start_server(*args, **kwargs)

    def track_import(name: str, *args, **kwargs):
        if name in {"aiortc", "av"}:
            imports.append(name)
            assert threading.get_ident() != loop_thread
            if not aiortc_available:
                raise ModuleNotFoundError(name=name)
            if name == "aiortc":
                builtins.__import__("av")
            return ModuleType(name)
        return real_import(name, *args, **kwargs)

    webrtc_available.cache_clear()
    monkeypatch.setattr(builtins, "__import__", track_import)
    monkeypatch.setattr(asyncio, "start_server", start_listener)
    try:
        await server.start()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            writer.write(
                b"GET /api/v1/capabilities HTTP/1.1\r\n"
                + f"Host: 127.0.0.1:{server.port}\r\n".encode()
                + b"Connection: close\r\n\r\n"
            )
            await writer.drain()
            response = await asyncio.wait_for(reader.read(), timeout=3)
        finally:
            writer.close()
            await writer.wait_closed()

        headers, _, payload = response.partition(b"\r\n\r\n")
        assert headers.split(b"\r\n", 1)[0].split()[1] == b"200"
        status = WebRtcTransportStatus.from_json(json.loads(payload)["webrtc"])
        assert status.available is aiortc_available
        assert imports == expected_imports
    finally:
        try:
            await server.stop()
        finally:
            webrtc_available.cache_clear()


@pytest.mark.asyncio
async def test_station_probes_webrtc_before_bundled_rigctld_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rigplane.cli import _build_parser, _cmd_web
    from rigplane.core.radio_protocol import Radio

    probe = Mock(return_value=False)

    async def start_rigctld() -> None:
        probe.assert_called_once_with()

    monkeypatch.setattr("rigplane.web.transport.webrtc.webrtc_available", probe)
    monkeypatch.setattr("rigplane.cli._detect_loopback_hint", lambda: None)
    with (
        patch("rigplane.web.server.WebServer", autospec=True),
        patch("rigplane.rigctld.server.RigctldServer") as rigctld,
    ):
        rigctld.return_value.start = AsyncMock(side_effect=start_rigctld)
        rigctld.return_value.stop = AsyncMock()
        args = _build_parser().parse_args(["station", "--no-tci"])
        assert await _cmd_web(AsyncMock(spec=Radio), args) == 0
        rigctld.return_value.start.assert_awaited_once()
