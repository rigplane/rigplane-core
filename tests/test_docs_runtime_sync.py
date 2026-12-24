from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from rigplane.radio import IcomRadio
from rigplane.runtime import radio as runtime_radio_module
from rigplane.testing.timing import VirtualClock
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.leaked_radio_guard import fake_connected


ROOT = Path(__file__).resolve().parents[1]


def _read(rel_path: str) -> str:
    return (ROOT / rel_path).read_text(encoding="utf-8")


def _assert_doc_patterns(rel_path: str, patterns: list[str]) -> None:
    text = _read(rel_path)
    missing = [p for p in patterns if re.search(p, text, flags=re.IGNORECASE) is None]
    if missing:
        formatted = "\n".join(f"- {pat}" for pat in missing)
        raise AssertionError(
            f"docs/runtime drift: {rel_path} is missing runtime invariant(s):\n{formatted}"
        )


def test_runtime_invariant_radio_ready_tracks_civ_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # MOR-4075: the CI-V idle window is driven by the shared virtual clock, never
    # the real wall clock. Only this module's own ``time`` name sees the clock.
    clock = VirtualClock(start=1_000.0)
    clock.scope_to(monkeypatch, runtime_radio_module)
    radio = IcomRadio("127.0.0.1", model="IC-7610")
    fake_connected(radio)
    radio._civ_transport = SimpleNamespace(_udp_error_count=0)
    radio._civ_stream_ready = True
    radio._civ_recovering = False
    radio._last_civ_data_received = clock()

    assert radio.radio_ready is True

    radio._civ_recovering = True
    assert radio.radio_ready is False

    radio._civ_recovering = False
    clock.advance(radio._civ_ready_idle_timeout + 0.1)
    assert radio.radio_ready is False


@pytest.mark.asyncio
async def test_runtime_invariant_control_joins_backend_recovery_on_manual_connect() -> (
    None
):
    # MOR-3777: manual connect is REST-only (``POST /api/v1/radio/connect``).
    from test_web_server_coverage import _FakeWriter, _response_json

    radio = SimpleNamespace(
        capabilities=set(),
        connected=True,
        radio_ready=False,
        conn_state=SimpleNamespace(value="reconnecting"),
        connect=AsyncMock(),
        soft_reconnect=AsyncMock(),
    )
    server = WebServer(radio, WebConfig(port=0))  # type: ignore[arg-type]
    writer = _FakeWriter()

    await server._handle_radio_control("/api/v1/radio/connect", writer)  # type: ignore[arg-type]

    status, body = _response_json(writer)
    assert (status, body) == (200, {"status": "reconnecting"})
    radio.connect.assert_not_awaited()
    radio.soft_reconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_invariant_connect_names_a_busy_radio() -> None:
    """MOR-6440: a radio in use has its own code, not ``command_failed``."""
    from rigplane.core.exceptions import RadioSessionBusyError
    from test_web_server_coverage import _FakeWriter, _response_json

    radio = SimpleNamespace(
        capabilities=set(),
        connected=False,
        radio_ready=False,
        conn_state=SimpleNamespace(value="disconnected"),
        connect=AsyncMock(side_effect=RadioSessionBusyError("in use")),
    )
    server = WebServer(radio, WebConfig(port=0))  # type: ignore[arg-type]
    writer = _FakeWriter()

    await server._handle_radio_control("/api/v1/radio/connect", writer)  # type: ignore[arg-type]

    assert _response_json(writer) == (
        409,
        {"error": "radio_session_busy", "message": "in use"},
    )


def test_docs_sync_radio_contract_invariants() -> None:
    _assert_doc_patterns(
        "docs/api/radio.md",
        [
            r"radio_ready",
            r"backend[- ]managed",
            r"connected.*radio_ready",
            r"radio_addr:\s*int\s*\|\s*None\s*=\s*None|Optional CI-V address override",
        ],
    )


def test_docs_sync_connection_recovery_invariants() -> None:
    _assert_doc_patterns(
        "docs/guide/connection.md",
        [
            r"radio_ready",
            r"partial connectivity|connected\s*=\s*true[^\n]*radio_ready\s*=\s*false",
            r"readiness gate|gated by radio_ready|defer",
        ],
    )


def test_docs_sync_web_ui_invariants() -> None:
    _assert_doc_patterns(
        "docs/guide/web-ui.md",
        [
            r'"status":"reconnecting"',
            r"radio_session_busy",
            r"backend (manages|owns) (reconnect|recovery)",
            r"scope.*(defer|deferred).*radio_ready",
        ],
    )


def test_docs_sync_audio_capture_health_invariants() -> None:
    _assert_doc_patterns(
        "docs/api/audio.md",
        [
            r"RxStreamHealth",
            r"capture_input_overflows",
            r"capture_input_underflows",
            r"capture_callback_status_flags",
            r"tx_silence_suppressed",
            r"tx_overruns",
            r"Bridge TX queue drops",
            r"TxStreamHealth",
            r"overrun_events",
            r"overrun_audio_ms",
            r"frames_dropped",
        ],
    )
    _assert_doc_patterns(
        "docs/guide/audio-recipes.md",
        [
            r"TX reverse-path health",
            r"capture_input_overflows",
            r"tx_overruns",
            r"tx_silence_suppressed",
        ],
    )
    _assert_doc_patterns(
        "docs/guide/diagnostic-reports.md",
        [
            r"audio/audio\.json",
            r"contract and device metadata",
            r"live bridge[- ]health",
            r"capture_input_overflows",
            r"tx_overruns",
        ],
    )
    _assert_doc_patterns(
        "docs/internals/audio-capture-health.md",
        [
            r"Deterministic triage order",
            r"fake PortAudio",
            r"status flags",
            r"tx_silence_suppressed",
            r"write_failures",
        ],
    )
