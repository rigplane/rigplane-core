"""Tests for baseline security response headers (issue #951).

Verifies that every HTTP response from WebServer carries the four required
security headers: X-Content-Type-Options, X-Frame-Options, Referrer-Policy,
and Content-Security-Policy.
"""

from __future__ import annotations

import asyncio
import pathlib
import re
import sys
import threading
import traceback
from unittest.mock import AsyncMock, MagicMock

import pytest

from rigplane.rigctld.state_cache import StateCache
from rigplane.testing.timing import _spinning_task_stacks
from rigplane.web.server import WebConfig, WebServer


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Bound of a stuck run for a response, not a claim about the server: a loop-host
# run can stall for more than 5 s (MOR-5212).
_STUCK_S = 25.0


def _make_radio() -> MagicMock:
    radio = MagicMock(name="radio")
    # Python 3.11 runtime-checkable Protocol isinstance() uses hasattr(), which
    # a bare MagicMock always satisfies — start_web_server would then spawn the
    # auto-generated MagicMock poller.start() as a coroutine (TypeError).
    # Python 3.12+ uses inspect.getattr_static() (gh-102433) and is immune.
    # Deleting the factory attrs makes both interpreters take the RadioPoller
    # branch.
    del radio.create_observation_poller
    del radio.create_state_poller
    radio.connected = True
    radio.radio_ready = True
    radio.control_connected = True
    radio.model = "IC-7610"
    radio.capabilities = set()
    radio.state_cache = StateCache()
    radio.soft_disconnect = AsyncMock()
    radio.disconnect = AsyncMock()
    return radio


def _addr(server: WebServer) -> tuple[str, int]:
    assert server._server is not None
    return server._server.sockets[0].getsockname()


async def _read_http_response(
    reader: asyncio.StreamReader,
) -> tuple[int, dict[str, str], bytes]:
    """Read one complete HTTP response from ``reader``.

    A single ``reader.read(n)`` returns whatever one TCP segment happened to
    carry, so bodies larger than a segment (``/api/v1/state`` is ~32 KiB) were
    silently truncated mid-JSON. Read the headers up to the blank line, then
    take either ``Content-Length`` body bytes or everything until EOF (callers
    send ``Connection: close``, and the server always sets ``Content-Length``).
    """
    header_bytes = (await reader.readuntil(b"\r\n\r\n"))[:-4]

    lines = header_bytes.decode("ascii", errors="replace").split("\r\n")
    status_code = int(lines[0].split(" ", 2)[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, _, v = line.partition(":")
            headers[k.strip().lower()] = v.strip()

    raw_length = headers.get("content-length")
    if raw_length is None:
        body = await reader.read()  # until EOF
    else:
        body = await reader.readexactly(int(raw_length))

    return status_code, headers, body


def _other_thread_stacks() -> str:
    """Stacks of every thread but this one, for a timed-out read's diagnostics."""
    current = threading.current_thread().ident
    frames = sys._current_frames()
    lines: list[str] = []
    for thread in threading.enumerate():
        ident = thread.ident
        if ident is None or ident == current:
            continue
        frame = frames.get(ident)
        if frame is None:
            continue
        lines.append(f"--- thread {thread.name!r}:")
        lines.extend(f"    {line}" for line in traceback.format_stack(frame, limit=8))
    return "\n".join(lines)


def _timed_out_read_diagnostics(reader: asyncio.StreamReader, path: str) -> str:
    """What was pending when a response read hit _http_get's wait_for bound.

    test_content_security_policy once failed in a long full run with a bare
    TimeoutError from that wait_for, with no way to tell a slow server from an
    event loop blocked for the whole bound by some other task. The raised
    failure now names the pending asyncio tasks (the stack walker from
    rigplane.testing.timing), the other threads, and how many response bytes
    had already arrived but not been consumed. These are observations taken
    after the timeout, not proof of what held the read up.
    """
    return (
        f"GET {path}: response read timed out, {len(reader._buffer)} response "
        f"bytes received but unconsumed (EOF seen: {reader._eof}); "
        f"pending asyncio tasks:\n"
        f"{_spinning_task_stacks()}\n"
        f"other threads:\n{_other_thread_stacks()}"
    )


async def _http_get(
    host: str, port: int, path: str
) -> tuple[int, dict[str, str], bytes]:
    """Minimal HTTP/1.1 GET over asyncio.  Returns (status, headers, body)."""
    reader, writer = await asyncio.open_connection(host, port)
    try:
        request = (
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n"
        )
        writer.write(request.encode())
        await writer.drain()
        try:
            return await asyncio.wait_for(_read_http_response(reader), timeout=_STUCK_S)
        except asyncio.TimeoutError as exc:
            # Diagnostics only: the failure says what was pending when the
            # read ran out of time.
            raise asyncio.TimeoutError(
                _timed_out_read_diagnostics(reader, path)
            ) from exc
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def sec_server() -> WebServer:  # type: ignore[misc]
    config = WebConfig(host="127.0.0.1", port=0, keepalive_interval=9999.0)
    srv = WebServer(_make_radio(), config)
    await srv.start()
    yield srv  # type: ignore[misc]
    await srv.stop()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestSecurityHeaders:
    """Each security header must be present on a plain HTTP GET response."""

    async def test_x_content_type_options(self, sec_server: WebServer) -> None:
        host, port = _addr(sec_server)
        _, headers, _ = await _http_get(host, port, "/api/v1/state")
        assert headers.get("x-content-type-options") == "nosniff"

    async def test_x_frame_options(self, sec_server: WebServer) -> None:
        host, port = _addr(sec_server)
        _, headers, _ = await _http_get(host, port, "/api/v1/state")
        assert headers.get("x-frame-options") == "DENY"

    async def test_referrer_policy(self, sec_server: WebServer) -> None:
        host, port = _addr(sec_server)
        _, headers, _ = await _http_get(host, port, "/api/v1/state")
        assert headers.get("referrer-policy") == "no-referrer"

    async def test_content_security_policy(self, sec_server: WebServer) -> None:
        host, port = _addr(sec_server)
        _, headers, _ = await _http_get(host, port, "/api/v1/state")
        csp = headers.get("content-security-policy", "")
        assert "default-src" in csp

    async def test_csp_font_origins(self, sec_server: WebServer) -> None:
        """CSP must permit the external font origins used by frontend/src/components-v2/theme/*.css.

        fonts.googleapis.com serves Google Fonts CSS stylesheets.
        fonts.gstatic.com serves the actual woff2 font binaries from Google.
        cdn.jsdelivr.net serves DSEG woff2 binaries used by digital VFO skins.
        """
        host, port = _addr(sec_server)
        _, headers, _ = await _http_get(host, port, "/api/v1/state")
        csp = headers.get("content-security-policy", "")
        assert "fonts.googleapis.com" in csp, "style-src must allow Google Fonts CSS"
        assert "fonts.gstatic.com" in csp, "font-src must allow Google Fonts binaries"
        assert "cdn.jsdelivr.net" in csp, "font-src must allow jsDelivr (DSEG fonts)"

    async def test_all_headers_on_404(self, sec_server: WebServer) -> None:
        """Security headers must also appear on error responses (e.g. 404)."""
        host, port = _addr(sec_server)
        status, headers, _ = await _http_get(host, port, "/nonexistent")
        assert status == 404
        assert headers.get("x-content-type-options") == "nosniff"
        assert headers.get("x-frame-options") == "DENY"
        assert headers.get("referrer-policy") == "no-referrer"
        assert "default-src" in headers.get("content-security-policy", "")

    async def _csp(self, sec_server: WebServer) -> str:
        host, port = _addr(sec_server)
        _, headers, _ = await _http_get(host, port, "/api/v1/state")
        return headers.get("content-security-policy", "")

    async def test_index_html_has_no_inline_script(self) -> None:
        """MOR-2242 residual — index.html must not carry an inline <script>.

        The browser hashes the exact bytes between the <script> tags of the
        page the server actually serves, so a CSP hash pinned in the source
        drifts whenever the computed byte range differs from the served one:
        the PR #3718 hash covered ``body + b"\\n"`` while the page carried
        ``b"\\n" + body + b"\\n    "`` — same script, different hash, and
        the cleanup was silently blocked. The cleanup now runs from the
        bundle (frontend/src/lib/unregister-stale-service-workers.ts), so
        the CSP needs no inline allowance; this pin keeps a future inline
        script from being reintroduced and silently blocked.
        """
        index_html = (
            pathlib.Path(__file__).resolve().parents[1] / "frontend" / "index.html"
        ).read_text()
        inline = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", index_html)
        assert not inline, (
            "inline <script> in frontend/index.html is blocked by the CSP "
            f"on the built page: {inline}"
        )

    async def test_csp_script_src_has_no_inline_allowance(
        self, sec_server: WebServer
    ) -> None:
        """MOR-2242 residual — script-src must not carry an inline hash.

        An inline-script hash cannot be pinned reliably against the built
        page (see test_index_html_has_no_inline_script), so the policy
        relies on 'self' alone.
        """
        csp = await self._csp(sec_server)
        script_src = next((part for part in csp.split(";") if "script-src" in part), "")
        assert "'self'" in script_src
        assert "sha256-" not in csp

    async def test_csp_allows_data_media(self, sec_server: WebServer) -> None:
        """MOR-2242 — media-src must allow data: for the no-sleep video.

        ``MobileRadioLayout.svelte`` keeps iOS Safari awake with a
        ``data:video/mp4`` source; without an explicit ``media-src`` the
        ``default-src 'self'`` policy blocks it and the browser logs a
        console error on every wake-lock attempt.
        """
        csp = await self._csp(sec_server)
        assert "media-src 'self' data:" in csp
